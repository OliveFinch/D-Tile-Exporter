"""The Download tab: pick a park, a version, a zoom range and a folder."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from tilearc.config import ParkConfig, VersionEntry
from tilearc.downloader import CONCURRENCY_WARN_THRESHOLD, DownloadOptions
from tilearc.errors import QuotaError, TilearcError
from tilearc.job import JobRequest
from tilearc.library import archive_version
from tilearc.plan import (
    DEFAULT_BYTES_PER_TILE,
    build_plan,
    load_coverage,
    rehosted_origin,
)
from tilearc.state import JobState
from tilearc.tdr import (
    WORKER_TILE_CAP,
    build_tdr_source,
    check_worker_quota,
    load_credentials,
)
from tilearc.urls import build_source
from tilearc.workspace import Workspace

from .context import AppContext
from .library_source import LibrarySource, holds_catalogue, open_library, work_folder
from .formatting import human_bytes, human_duration
from .pickers import choose_directory, choose_file, dropped_directory
from .workers import ChainWorker, DownloadWorker, run_async

FORMAT_CHOICES = [
    ("library", "Library  —  {park}/{version}/{z}/{x}/{y}.jpg, shared across versions"),
    ("dir", "Folder of tiles  —  {park}_{version}/{z}/{x}/{y}.jpg"),
    ("zip", "Zip archive"),
    ("mbtiles", "MBTiles database"),
]

MODE_CHOICES = [
    ("daytime", "Daytime"),
    ("nighttime", "Nighttime"),
    ("both", "Both  —  two full sets of tiles"),
]

ROUTE_CHOICES = [
    (False, "Through the viewer's Worker  —  shared daily quota"),
    (True, "Direct from the origin  —  needs CloudFront cookies"),
]

#: Above this the UI says something; the library caps hard elsewhere.
LARGE_JOB_TILES = 100_000

#: How long with no tile completing before the window says so, and how often
#: it says it again. Anything that blocks the download's thread stops it dead
#: without an error, and the only way anyone found out was by coming back
#: hours later -- so the watching is done here, on the window's own thread,
#: which keeps running even when the download's has stopped.
STALL_AFTER = 120.0
STALL_REPEAT = 300.0


class DownloadTab(QWidget):
    #: A library root that has just been written to, so the Library tab can
    #: show what the run actually put there.
    library_written = Signal(object)

    def __init__(self, context: AppContext, library=None) -> None:
        super().__init__()
        self.context = context
        # The one chosen library. The destination is that folder: picking it
        # here, on the Library tab or in the bar above is all the same choice.
        self.library = library if library is not None else LibrarySource()
        self.park: ParkConfig | None = None
        self.versions: list[VersionEntry] = []
        self.plan = None
        self.destination: Path | None = None
        self.coverage_path: Path | None = None
        #: Set when the coverage describes a different version from the one
        #: about to be downloaded, which changes what the whole job means.
        self.measured_against: dict | None = None

        #: True once a stop has been asked for, so a second press escalates.
        self._stopping = False
        #: When a tile last completed, and when a stall was last reported.
        self._last_progress = 0.0
        self._stall_said = 0.0
        self._stall_timer = QTimer(self)
        self._stall_timer.setInterval(15_000)
        self._stall_timer.timeout.connect(self._check_stall)
        self._thread: QThread | None = None
        self._worker: DownloadWorker | None = None
        # Bumped on every load so a slow reply from a source the user has
        # already switched away from is discarded instead of overwriting the
        # newer one.
        self._generation = 0

        self._build()
        self.setAcceptDrops(True)
        self.context.changed.connect(self.reload_parks)
        self.library.changed.connect(self._library_changed)
        if self.library.root is not None:
            self._set_destination(self.library.root)

    # ------------------------------------------------------------------ UI

    def _build(self) -> None:
        outer = QVBoxLayout(self)

        # -- source -------------------------------------------------------
        source_box = QGroupBox("Map version")
        form = QFormLayout(source_box)

        self.park_combo = QComboBox()
        self.park_combo.currentIndexChanged.connect(self._park_changed)
        form.addRow("Park", self.park_combo)

        version_row = QHBoxLayout()
        self.version_combo = QComboBox()
        self.version_combo.setMinimumWidth(260)
        self.version_combo.currentIndexChanged.connect(self._rebuild_plan)
        version_row.addWidget(self.version_combo, 1)
        self.inactive_check = QCheckBox("Show retired")
        self.inactive_check.setToolTip(
            "Versions the viewer no longer lists. They usually still work — "
            "preserving them is the point of archiving."
        )
        self.inactive_check.toggled.connect(self._reload_versions)
        version_row.addWidget(self.inactive_check)
        form.addRow("Version", version_row)

        zoom_row = QHBoxLayout()
        self.min_zoom = QSpinBox()
        self.max_zoom = QSpinBox()
        for box in (self.min_zoom, self.max_zoom):
            box.setRange(0, 24)
            box.valueChanged.connect(self._rebuild_plan)
        zoom_row.addWidget(QLabel("from"))
        zoom_row.addWidget(self.min_zoom)
        zoom_row.addWidget(QLabel("to"))
        zoom_row.addWidget(self.max_zoom)
        self.zoom_hint = QLabel("")
        self.zoom_hint.setStyleSheet("color: gray;")
        zoom_row.addWidget(self.zoom_hint)
        zoom_row.addStretch(1)
        form.addRow("Zoom levels", zoom_row)

        # Measured coverage. Without this the job is planned from the declared
        # boundsByZoom, which is wrong in both directions on every park that has
        # been measured -- asking for tiles that were never drawn, and skipping
        # some that were.
        coverage_row = QHBoxLayout()
        self.use_coverage = QCheckBox("Only fetch tiles measured to exist")
        self.use_coverage.setToolTip(
            "Plans from a measured-coverage file instead of the declared bounds.\n"
            "Across the six parks the declared bounds ask for about 37% more tiles\n"
            "than exist, and miss around 1,700 that do."
        )
        self.use_coverage.toggled.connect(self._rebuild_plan)
        coverage_row.addWidget(self.use_coverage)
        self.coverage_label = QLabel("")
        self.coverage_label.setStyleSheet("color: gray;")
        coverage_row.addWidget(self.coverage_label, 1)
        self.coverage_button = QPushButton("Choose…")
        self.coverage_button.clicked.connect(self._choose_coverage)
        coverage_row.addWidget(self.coverage_button)
        form.addRow("Coverage", coverage_row)

        outer.addWidget(source_box)

        # -- Tokyo Disney Resort ------------------------------------------
        # Hidden for every other park. TDR has no public tile URL: it needs a
        # mode (the map is drawn twice, day and night), a route, and signed
        # credentials that expire, so none of this belongs in the common path.
        self.tdr_box = QGroupBox("Tokyo Disney Resort")
        tdr_form = QFormLayout(self.tdr_box)

        self.tdr_mode = QComboBox()
        for value, label in MODE_CHOICES:
            self.tdr_mode.addItem(label, value)
        self.tdr_mode.currentIndexChanged.connect(self._rebuild_plan)
        tdr_form.addRow("Map", self.tdr_mode)

        self.tdr_route = QComboBox()
        for value, label in ROUTE_CHOICES:
            self.tdr_route.addItem(label, value)
        self.tdr_route.currentIndexChanged.connect(self._tdr_settings_changed)
        tdr_form.addRow("Fetch via", self.tdr_route)

        creds_row = QHBoxLayout()
        self.tdr_credentials = QLineEdit()
        self.tdr_credentials.setPlaceholderText(
            "tdr_credentials.json (leave blank to look in the usual places)"
        )
        self.tdr_credentials.editingFinished.connect(self._tdr_settings_changed)
        creds_row.addWidget(self.tdr_credentials, 1)
        self.tdr_browse = QPushButton("Choose…")
        self.tdr_browse.clicked.connect(self._choose_credentials)
        creds_row.addWidget(self.tdr_browse)
        tdr_form.addRow("Credentials", creds_row)

        self.tdr_status = QLabel("")
        self.tdr_status.setWordWrap(True)
        self.tdr_status.setStyleSheet("color: gray;")
        tdr_form.addRow("", self.tdr_status)

        self.tdr_box.setVisible(False)
        outer.addWidget(self.tdr_box)

        # -- estimate -----------------------------------------------------
        self.estimate_label = QLabel("—")
        self.estimate_label.setTextFormat(Qt.RichText)
        self.estimate_label.setWordWrap(True)
        self.estimate_label.setStyleSheet(
            "QLabel { background: palette(alternate-base); padding: 8px; "
            "border-radius: 4px; }"
        )
        outer.addWidget(self.estimate_label)

        # -- destination --------------------------------------------------
        dest_box = QGroupBox("Save to")
        dest_layout = QVBoxLayout(dest_box)

        picker_row = QHBoxLayout()
        self.format_combo = QComboBox()
        for value, label in FORMAT_CHOICES:
            self.format_combo.addItem(label, value)
        self.format_combo.currentIndexChanged.connect(self._update_destination_label)
        picker_row.addWidget(self.format_combo, 1)
        self.browse_button = QPushButton("Choose folder…")
        self.browse_button.clicked.connect(self._choose_folder)
        picker_row.addWidget(self.browse_button)
        dest_layout.addLayout(picker_row)

        # Typed as well as browsed. The system's folder panel is a separate
        # process that can wedge; a folder you can paste or drop keeps the app
        # usable when it does.
        folder_row = QHBoxLayout()
        folder_row.addWidget(QLabel("Folder"))
        self.destination_edit = QLineEdit()
        self.destination_edit.setPlaceholderText(
            "type or paste a folder, or drop one onto this window"
        )
        self.destination_edit.editingFinished.connect(self._destination_typed)
        folder_row.addWidget(self.destination_edit, 1)
        dest_layout.addLayout(folder_row)

        self.destination_label = QLabel("No folder chosen")
        self.destination_label.setStyleSheet("color: gray;")
        self.destination_label.setWordWrap(True)
        dest_layout.addWidget(self.destination_label)

        polite_row = QHBoxLayout()
        polite_row.addWidget(QLabel("Parallel requests"))
        self.concurrency = QSpinBox()
        self.concurrency.setRange(1, 32)
        self.concurrency.setValue(5)
        self.concurrency.valueChanged.connect(self._check_politeness)
        polite_row.addWidget(self.concurrency)
        polite_row.addSpacing(12)
        polite_row.addWidget(QLabel("Max requests/second"))
        self.rps = QSpinBox()
        self.rps.setRange(0, 100)
        self.rps.setValue(10)
        self.rps.setSpecialValueText("no limit")
        polite_row.addWidget(self.rps)
        polite_row.addStretch(1)
        dest_layout.addLayout(polite_row)

        self.retry_missing = QCheckBox("Re-check tiles previously found to have no imagery")
        self.retry_missing.setToolTip(
            "'No imagery' is normally permanent. Tick this if a previous run was "
            "rate-limited: a server refusing requests looks identical to one "
            "reporting empty space, and those refusals were recorded as final. "
            "Tiles already downloaded are kept."
        )
        dest_layout.addWidget(self.retry_missing)

        self.conditional = QCheckBox(
            "Trust the server when it says a tile has not changed"
        )
        self.conditional.setChecked(True)
        self.conditional.setToolTip(
            "Sends the previous version's validator with each request, so a tile\n"
            "that has not changed comes back empty instead of being downloaded\n"
            "again.\n\n"
            "It is the same number of requests either way — only the bytes are\n"
            "saved — so it speeds a job up only where the connection, not the\n"
            "rate limit, is what is holding it back. A server that ignores the\n"
            "question simply sends the tile as before.\n\n"
            "Every 200th such reply is checked against the real tile."
        )
        dest_layout.addWidget(self.conditional)

        self.recheck_unchanged = QCheckBox(
            "Re-check tiles the server called unchanged"
        )
        self.recheck_unchanged.setToolTip(
            "Drops every tile recorded on the server's word alone and asks for "
            "it properly.\nThe way back if a server's 'not modified' turns out "
            "to be wrong. Tiles actually downloaded are kept."
        )
        dest_layout.addWidget(self.recheck_unchanged)

        self.adaptive = QCheckBox("Slow down automatically if the server pushes back")
        self.adaptive.setChecked(True)
        self.adaptive.setToolTip(
            "Treats the rate above as a maximum. On HTTP 429 or 503 the job halves "
            "its rate and creeps back up once the server settles, so a hopeful "
            "setting costs you time rather than a block."
        )
        dest_layout.addWidget(self.adaptive)

        self.politeness_warning = QLabel("")
        self.politeness_warning.setStyleSheet("color: #b36b00;")
        self.politeness_warning.setWordWrap(True)
        dest_layout.addWidget(self.politeness_warning)

        outer.addWidget(dest_box)

        # -- progress -----------------------------------------------------
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        outer.addWidget(self.progress_bar)

        self.progress_label = QLabel("Ready.")
        outer.addWidget(self.progress_label)

        self.counts_label = QLabel("")
        self.counts_label.setStyleSheet("color: gray;")
        outer.addWidget(self.counts_label)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        self.log.setMinimumHeight(90)
        self.log.setPlaceholderText(
            "Missing tiles are normal — park bounds are rectangles, the drawn map is not."
        )
        outer.addWidget(self.log, 1)

        button_row = QHBoxLayout()
        self.chain_button = QPushButton("Initial copy — every version…")
        self.chain_button.setEnabled(False)
        self.chain_button.setToolTip(
            "Archives every version of this park in one run, walking each tile "
            "position through the versions oldest first and keeping only what "
            "changed.\n\n"
            "It is not fewer requests than doing them one at a time — it is the "
            "same number in one job instead of ninety."
        )
        self.chain_button.clicked.connect(self._start_chain)
        button_row.addWidget(self.chain_button)
        button_row.addStretch(1)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop)
        button_row.addWidget(self.stop_button)
        self.download_button = QPushButton("Download")
        self.download_button.setDefault(True)
        self.download_button.setEnabled(False)
        self.download_button.clicked.connect(self._start)
        button_row.addWidget(self.download_button)
        outer.addLayout(button_row)

        # Last, and it has to be last: it ticks a checkbox whose signal rebuilds
        # the plan, which reads widgets built above. Anywhere earlier and the
        # tab dies on construction.
        self._find_coverage()

    # -------------------------------------------------------------- loading

    @Slot()
    def reload_parks(self) -> None:
        self._generation += 1
        generation = self._generation

        self.park_combo.blockSignals(True)
        self.park_combo.clear()
        self.park_combo.addItem("Loading…", None)
        self.park_combo.blockSignals(False)
        self.park_combo.setEnabled(False)

        run_async(
            self.context.downloadable_park_ids,
            lambda parks, g=generation: self._parks_loaded(parks, g),
            lambda message, g=generation: self._load_failed(message, g),
        )

    def _parks_loaded(self, parks: list[tuple[str, str]], generation: int) -> None:
        if generation != self._generation:
            return
        self.park_combo.setEnabled(True)
        self.park_combo.blockSignals(True)
        self.park_combo.clear()
        for park_id, label in parks:
            self.park_combo.addItem(f"{label}  ({park_id})", park_id)
        self.park_combo.blockSignals(False)

        if parks:
            self._park_changed()
        else:
            self._note("No parks could be loaded. Check the park data source.")

    def _load_failed(self, message: str, generation: int | None = None) -> None:
        if generation is not None and generation != self._generation:
            return
        self.park_combo.setEnabled(True)
        self._note(f"Could not load park data: {message}")

    @Slot()
    def _park_changed(self) -> None:
        park_id = self.park_combo.currentData()
        if not park_id:
            return
        generation = self._generation

        def load():
            repository = self.context.repository()
            return repository.park(park_id), repository.versions(park_id)

        run_async(
            load,
            lambda payload, g=generation: self._park_loaded(payload, g),
            lambda message, g=generation: self._load_failed(message, g),
        )

    def _park_loaded(self, payload, generation: int) -> None:
        if generation != self._generation:
            return
        park, versions = payload
        self.park = park
        self._all_versions = versions

        for box in (self.min_zoom, self.max_zoom):
            box.blockSignals(True)
            box.setRange(park.min_zoom, park.max_zoom)
        # The whole server. A shallower default was the cautious choice while
        # this was a thing you ran once; for archiving a park it is the wrong
        # one, because the zooms it leaves off are most of the map and nothing
        # in a finished job says they are missing. The estimate still warns
        # before a very large run.
        self.min_zoom.setValue(park.min_zoom)
        self.max_zoom.setValue(park.max_zoom)
        for box in (self.min_zoom, self.max_zoom):
            box.blockSignals(False)

        self.zoom_hint.setText(f"(this park has {park.min_zoom}–{park.max_zoom})")
        self.tdr_box.setVisible(park.requires_credentials)
        if park.requires_credentials:
            self._refresh_tdr_status()
        self._reload_versions()

    @Slot()
    def _reload_versions(self) -> None:
        if self.park is None:
            return
        show_all = self.inactive_check.isChecked()
        self.versions = [v for v in self._all_versions if show_all or v.active]

        self.version_combo.blockSignals(True)
        self.version_combo.clear()
        for version in self.versions:
            label = version.label or version.code
            suffix = "" if version.active else "  · retired"
            self.version_combo.addItem(f"{label}  —  {version.code}{suffix}", version.code)
        self.version_combo.blockSignals(False)
        self._rebuild_plan()

    # ----------------------------------------------------------------- plan

    @Slot()
    def _rebuild_plan(self) -> None:
        code = self.version_combo.currentData()
        version = next((v for v in self.versions if v.code == code), None)

        if self.park is None or version is None or self.min_zoom.value() > self.max_zoom.value():
            self.plan = None
            self.estimate_label.setText("—")
            self._update_destination_label()
            return

        coverage, coverage_version = self._coverage_for(self.park.park_id)
        measured = (coverage_version or {}).get("version") if coverage else None
        self.measured_against = (
            coverage_version if measured and str(measured) != str(version.code) else None
        )
        self.plan = build_plan(
            self.park,
            version,
            min_zoom=self.min_zoom.value(),
            max_zoom=self.max_zoom.value(),
            modes=self._modes(),
            coverage=coverage,
            coverage_version=coverage_version,
        )
        # Planning from declared bounds is never silent. It is the wrong answer
        # on every park that has been measured, so if a job is about to do it,
        # the estimate says why.
        if coverage is None:
            if not self.use_coverage.isChecked() and self.coverage_path is None:
                reason = "no measured-coverage file was found"
            elif not self.use_coverage.isChecked():
                reason = f"measured coverage is switched off ({self.coverage_path.name})"
            else:
                reason = (
                    f"{self.coverage_path.name if self.coverage_path else 'the file'} "
                    f"has no measurements for {self.park.park_id}"
                )
            self.plan.notes.append(
                f"planning from the declared bounds — {reason}. Those ask for "
                f"tiles that do not exist and miss some that do"
            )
        self._show_estimate()
        self._update_destination_label()

    def _find_coverage(self) -> None:
        """Look for a coverage file in the obvious places, and use it if found.

        On by default when one exists: planning from declared bounds is the
        wrong answer everywhere it has been checked, so it is a poor thing to
        have to remember to turn on.
        """
        candidates = []
        config_dir = getattr(self.context, "config_dir", None)
        if config_dir:
            candidates += [
                Path(config_dir) / "measured-coverage.json",
                Path(config_dir).parent / "measured-coverage.json",
                Path(config_dir).parent / "tools" / "measured-coverage.json",
            ]
        # Inside a bundle there is no repo to look up from, so the file has to
        # be carried along; the spec puts it here.
        bundled = getattr(sys, "_MEIPASS", None)
        if bundled:
            candidates.append(Path(bundled) / "tools" / "measured-coverage.json")
        here = Path(__file__).resolve()
        candidates += [
            here.parents[2] / "tools" / "measured-coverage.json",
            here.parents[3] / "tools" / "measured-coverage.json",
        ]
        for candidate in candidates:
            try:
                if candidate.is_file():
                    self._set_coverage(candidate, enable=True)
                    return
            except OSError:
                continue
        self._set_coverage(None, enable=False)

    def _set_coverage(self, path: Path | None, *, enable: bool) -> None:
        self.coverage_path = Path(path) if path else None
        self.use_coverage.setEnabled(self.coverage_path is not None)
        self.use_coverage.setChecked(bool(enable and self.coverage_path))
        if self.coverage_path:
            self.coverage_label.setStyleSheet("color: gray;")
            self.coverage_label.setText(self.coverage_path.name)
            self.coverage_label.setToolTip(str(self.coverage_path))
        else:
            # Not a detail. Without it the job plans from rectangles that are
            # wrong on every park measured.
            self.coverage_label.setStyleSheet("color: #b36b00;")
            self.coverage_label.setText("none found — press Choose…")
            self.coverage_label.setToolTip(
                "measured-coverage.json was not where the app looked. Without "
                "it, downloads are planned from the declared bounds."
            )
        # Not left to the checkbox's toggled signal: pointing at a different
        # file without changing the tick emits nothing, and the plan would go
        # on being built from the file that was replaced.
        self._rebuild_plan()

    @Slot()
    def _choose_coverage(self) -> None:
        chosen = choose_file(self, "Measured coverage file", "JSON (*.json)")
        if chosen:
            self._set_coverage(chosen, enable=True)

    def _coverage_for(self, park_id: str):
        """This park's measured footprints, or (None, None) if unavailable."""
        if not self.use_coverage.isChecked() or self.coverage_path is None:
            return None, None
        try:
            return load_coverage(self.coverage_path, park_id)
        except TilearcError:
            # A file covering five parks is normal; the sixth simply plans from
            # its declared bounds, and the note below says so.
            return None, None

    def _modes(self) -> list[str] | None:
        """The TDR modes to fetch, or None for every other park."""
        if self.park is None or not self.park.requires_credentials:
            return None
        choice = self.tdr_mode.currentData()
        return ["daytime", "nighttime"] if choice == "both" else [choice]

    def _show_estimate(self) -> None:
        plan = self.plan
        if plan is None or not plan.zooms:
            self.estimate_label.setText(
                "<b>Nothing to download</b> at these zoom levels."
            )
            return

        size = human_bytes(plan.estimated_bytes(DEFAULT_BYTES_PER_TILE))
        lines = [f"<b>{plan.total_tiles:,} tiles</b> &nbsp; ≈ {size}"]

        if plan.total_tiles > LARGE_JOB_TILES:
            lines.append(
                "<span style='color:#b36b00;'>That is a very large job — "
                "consider lowering the maximum zoom.</span>"
            )
        for note in plan.notes:
            # The version-mismatch note is not a detail: it says the footprint
            # being used describes a different map. Grey was how it got past
            # someone starting a 575,490-tile job.
            colour = "#b36b00" if note.startswith("the coverage was measured") else "gray"
            lines.append(f"<span style='color:{colour};'>{note}</span>")

        origin = rehosted_origin(plan)
        if origin is not None:
            other_host, park_host = origin
            lines.append(
                f"<span style='color:#c0392b;'>This version is served from "
                f"{other_host}, not {park_host}. That is usually a re-host of "
                f"tiles someone already downloaded — archiving it copies a copy."
                f"</span>"
            )

        try:
            sources = self._build_sources()
            first = next(iter(sources.values()))
            example = first.url(plan.zooms[0].zoom, plan.zooms[0].bounds.min_x,
                                plan.zooms[0].bounds.min_y)
            lines.append(f"<span style='color:gray; font-family:monospace;'>{example}</span>")
            if any(s.uses_shared_proxy for s in sources.values()):
                lines.append(self._worker_quota_note(plan.total_tiles))
        except Exception as exc:
            lines.append(f"<span style='color:#c0392b;'>{exc}</span>")

        self.estimate_label.setText("<br>".join(lines))

    @staticmethod
    def _worker_quota_note(total_tiles: int) -> str:
        """Say what a proxied job costs before it is started, not after."""
        if total_tiles > WORKER_TILE_CAP:
            return (
                f"<span style='color:#c0392b;'>{total_tiles:,} tiles through the shared "
                f"Worker is over the {WORKER_TILE_CAP:,}-tile cap. The Worker also serves "
                f"live viewer traffic — narrow the zoom range, or fetch directly.</span>"
            )
        return (
            f"<span style='color:gray;'>{total_tiles:,} requests against the shared "
            f"Worker's daily quota.</span>"
        )

    # ------------------------------------------------------------------ TDR

    def _credentials_path(self) -> str | None:
        text = self.tdr_credentials.text().strip()
        return text or None

    def _build_sources(self) -> dict:
        """The tile source per mode, mirroring what the CLI builds."""
        plan = self.plan
        if plan is None:
            raise RuntimeError("no plan")
        if not plan.park.requires_credentials:
            return {"": build_source(plan.park, plan.version)}

        credentials = load_credentials(plan.park, self._credentials_path())
        direct = bool(self.tdr_route.currentData())
        return {
            mode: build_tdr_source(
                plan.park, plan.version.code, mode, credentials, direct=direct
            )
            for mode in plan.modes
        }

    @Slot()
    def _choose_credentials(self) -> None:
        chosen = choose_file(
            self, "Choose the TDR credentials file",
            "JSON files (*.json);;All files (*)",
        )
        if chosen:
            self.tdr_credentials.setText(str(chosen))
            self._tdr_settings_changed()

    @Slot()
    def _tdr_settings_changed(self) -> None:
        self._refresh_tdr_status()
        self._rebuild_plan()

    def _refresh_tdr_status(self) -> None:
        """Report where the credentials came from and whether they still work.

        Doing this up front matters more here than elsewhere: the failure mode
        for stale CloudFront cookies routed through the Worker is 204-with-no-
        body, which is indistinguishable from a genuinely absent tile, so a job
        with dead credentials looks like a successful download of nothing.
        """
        if self.park is None or not self.park.requires_credentials:
            return
        try:
            credentials = load_credentials(self.park, self._credentials_path())
        except Exception as exc:
            self.tdr_status.setStyleSheet("color: #c0392b;")
            self.tdr_status.setText(str(exc))
            return

        parts = [f"credentials from {credentials.origin}"]
        colour = "gray"

        expiry = credentials.expiry_warning()
        if expiry:
            parts.append(expiry)
            colour = "#b36b00"
        try:
            credentials.check_not_expired()
        except Exception as exc:
            parts = [str(exc)]
            colour = "#c0392b"

        if bool(self.tdr_route.currentData()):
            try:
                credentials.require_direct_fields()
            except Exception as exc:
                parts.append(str(exc))
                colour = "#c0392b"
        elif not credentials.proxy_url:
            parts.append(
                "no Worker URL configured — set proxy_url in the credentials file, "
                "or fetch directly instead"
            )
            colour = "#c0392b"

        self.tdr_status.setStyleSheet(f"color: {colour};")
        self.tdr_status.setText("  ·  ".join(parts))

    # ---------------------------------------------------------- destination

    @Slot()
    def _choose_folder(self) -> None:
        chosen = choose_directory(self, "Choose where to save the tiles", self.destination)
        if chosen:
            self._set_destination(chosen)

    @Slot()
    def _destination_typed(self) -> None:
        text = self.destination_edit.text().strip()
        self._set_destination(Path(text).expanduser() if text else None, echo=False)

    def _set_destination(self, folder: Path | None, *, echo: bool = True) -> None:
        self.destination = folder
        if echo:
            self.destination_edit.setText(str(folder) if folder else "")
        self._update_destination_label()
        # Chosen here is chosen everywhere: the Library and Preview tabs read
        # the same folder, and nobody should have to point three things at it.
        if folder is not None and folder != self.library.root:
            self.library.set_root(folder)

    @Slot(object)
    def _library_changed(self, root) -> None:
        if root is not None and root != self.destination:
            self._set_destination(Path(root))

    # -- drag and drop ------------------------------------------------------
    # The gesture someone reaches for when a folder picker will not open.

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if dropped_directory(event.mimeData()) is not None:
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt's name
        folder = dropped_directory(event.mimeData())
        if folder is None:
            return
        self._set_destination(folder)
        event.acceptProposedAction()

    def _job_output(self) -> Path | None:
        """What the writer is handed.

        For a library that is the root of the whole tree, not this job's corner
        of it: the writer appends {park}/{version} itself, so handing it the
        full path would bury the tiles under wdw/47/wdw/47.
        """
        if self.destination is None or self.plan is None:
            return None
        fmt = self.format_combo.currentData()
        stem = self.plan.slug
        if fmt == "zip":
            return self.destination / f"{stem}.zip"
        if fmt == "mbtiles":
            return self.destination / f"{stem}.mbtiles"
        if fmt == "library":
            return self.destination
        return self.destination / stem

    def _output_path(self) -> Path | None:
        """Where the tiles will land, for showing someone."""
        job = self._job_output()
        if job is None:
            return None
        if self.format_combo.currentData() == "library":
            # Not always the version code: a park with no selectable versions
            # (DLP is always "current") is filed under today's date instead, so
            # downloading it again later captures the change rather than
            # overwriting the earlier snapshot.
            return job / self.plan.park.park_id / archive_version(self.plan)
        return job

    @Slot()
    def _update_destination_label(self) -> None:
        path = self._output_path()
        if path is None:
            self.destination_label.setText(
                "No folder chosen" if self.destination is None else str(self.destination)
            )
        elif self.destination is not None and not self.destination.is_dir():
            # A typed path with a typo in it would otherwise quietly become a
            # new tree somewhere nobody meant.
            self.destination_label.setText(
                f"{path}   —   {self.destination} does not exist yet; it will be created"
            )
        else:
            self.destination_label.setText(str(path))
        self._refresh_buttons()

    @Slot()
    def _check_politeness(self) -> None:
        if self.concurrency.value() > CONCURRENCY_WARN_THRESHOLD:
            self.politeness_warning.setText(
                f"{self.concurrency.value()} parallel requests is a lot for someone "
                f"else's production CDN. Please keep this near 5 unless you have a reason."
            )
        else:
            self.politeness_warning.setText("")

    def _refresh_buttons(self) -> None:
        running = self._thread is not None
        ready = (
            not running
            and self.plan is not None
            and self.plan.total_tiles > 0
            and self.destination is not None
        )
        self.download_button.setEnabled(ready)
        # A chain needs versions and a folder, but not a single chosen version.
        self.chain_button.setEnabled(
            not running and bool(getattr(self, "_all_versions", None))
            and self.plan is not None and self.plan.total_tiles > 0
            and self.destination is not None
        )
        self.stop_button.setEnabled(running)
        for widget in (
            self.park_combo, self.version_combo, self.inactive_check,
            self.min_zoom, self.max_zoom, self.format_combo, self.adaptive,
            self.retry_missing,
            self.tdr_mode, self.tdr_route, self.tdr_credentials, self.tdr_browse,
            self.browse_button, self.destination_edit, self.concurrency, self.rps,
            self.conditional, self.recheck_unchanged,
        ):
            widget.setEnabled(not running)

    # ------------------------------------------------------------- download

    @Slot()
    def _start(self) -> None:
        plan, output = self.plan, self._job_output()
        if plan is None or output is None:
            return

        if not self._confirm_rehosted():
            return
        if not self._confirm_coverage_version():
            return
        if not self._confirm_no_gap():
            return

        try:
            sources = self._build_sources()
        except Exception as exc:
            QMessageBox.critical(self, "Cannot build tile URLs", str(exc))
            return

        # The Worker is on a free-tier daily quota and also serves live viewer
        # traffic, so an oversized proxied run breaks TDR for everyone using the
        # map today. Same cap the CLI enforces, same escape hatch.
        if any(s.uses_shared_proxy for s in sources.values()):
            try:
                for warning in check_worker_quota(plan.total_tiles, forced=False):
                    self._note(warning)
            except QuotaError as exc:
                proceed = QMessageBox.warning(
                    self,
                    "This job would use the shared Worker quota",
                    f"{exc}\n\nDownload anyway?",
                    QMessageBox.Yes | QMessageBox.Cancel,
                    QMessageBox.Cancel,
                )
                if proceed != QMessageBox.Yes:
                    return

        request = JobRequest(
            plan=plan,
            sources=sources,
            fmt=self.format_combo.currentData(),
            output=output,
            options=DownloadOptions(
                concurrency=self.concurrency.value(),
                rps=float(self.rps.value()),
                adaptive=self.adaptive.isChecked(),
                conditional=self.conditional.isChecked(),
            ),
            retry_missing=self.retry_missing.isChecked(),
            workspace=work_folder(),
        )

        if not self._settle_state(request):
            return

        self.log.clear()
        dropped = self._drop_believed_tiles()
        if dropped:
            self._note(
                f"Dropped {dropped:,} tiles that were recorded on the server's "
                f"word; they will be asked for properly."
            )
        self._note(f"Downloading {plan.total_tiles:,} tiles to {self._output_path()}")
        self.progress_bar.setValue(0)

        self._worker = DownloadWorker(request)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)

        self._thread.started.connect(self._worker.run)
        self._worker.progressed.connect(self._on_progress)
        self._worker.logged.connect(self._note)
        self._worker.resumed.connect(self._on_resumed)
        self._worker.busy.connect(self._on_busy)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)

        self._thread.start()
        self._watch_for_stalls()
        self.library.busy = True
        self._refresh_buttons()

    def _confirm_rehosted(self) -> bool:
        """Ask before archiving a version served from somewhere else.

        Refusing outright is what the command line does, but it can offer a flag
        to override; here the question itself is the flag.
        """
        origin = rehosted_origin(self.plan)
        if origin is None:
            return True
        other_host, park_host = origin
        answer = QMessageBox.warning(
            self,
            "This version is not served by the park",
            f"Version '{self.plan.version.code}' of {self.plan.park.park_id} is "
            f"served from {other_host}, not the park's own {park_host}.\n\n"
            f"A version with its own URL is usually a re-host of tiles someone "
            f"already downloaded, so archiving it copies a copy rather than the "
            f"map.\n\nDownload it anyway?",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        return answer == QMessageBox.Yes

    # ---------------------------------------------------------------- chain

    def _chain_versions(self) -> list[VersionEntry]:
        """Every version of this park, oldest first.

        In the order the viewer lists them, which is the order they were
        published. Deliberately not sorted by the dates parsed out of the
        labels: Hong Kong's nine oldest servers are labelled only "Unknown N",
        and a date sort would file them after everything that does have one.
        """
        return list(self._all_versions)

    def _build_chain_sources(self, plan) -> dict:
        """A tile source per (mode, version), mirroring the single-version one."""
        from tilearc.chain import build_chain_sources

        if plan.park.requires_credentials:
            credentials = load_credentials(plan.park, self._credentials_path())
            direct = bool(self.tdr_route.currentData())

            def make(entry, mode):
                return build_tdr_source(
                    plan.park, entry.code, mode, credentials, direct=direct
                )
        else:
            def make(entry, mode):
                return build_source(plan.park, entry)

        return build_chain_sources(plan, make)

    def _chain_plan(self):
        """A chain over this park's whole history at the chosen zooms."""
        from tilearc.chain import ChainPlan

        if self.plan is None or self.park is None:
            return None
        versions = self._chain_versions()
        if not versions:
            return None
        return ChainPlan(
            park=self.park,
            versions=versions,
            coordinates=self.plan,
            modes=self.plan.modes,
        )

    def _confirm_chain(self, plan) -> bool:
        """State the size of it before a month-long job starts.

        Every number here is one someone should see before committing: the
        request count, because it is the same as doing the versions one at a
        time and nobody should start this expecting otherwise; and the time,
        because at a polite rate it is measured in weeks.
        """
        rate = float(self.rps.value()) or float(self.concurrency.value())
        seconds = plan.total_requests / max(rate, 0.1)
        older = len(plan.versions) - 1
        answer = QMessageBox.question(
            self,
            "Archive every version of this park",
            f"{len(plan.versions)} versions × {plan.tiles_per_version:,} tiles "
            f"= <b>{plan.total_requests:,} requests</b>, about "
            f"{human_duration(seconds)} at {rate:g} requests/second."
            f"<br><br>"
            f"Each tile position is walked through every version oldest first, "
            f"and a tile is stored only where its bytes differ from what an "
            f"earlier version already holds.<br><br>"
            f"<b>This is not fewer requests</b> than archiving the versions one "
            f"at a time — it is the same number in one job. What it saves is "
            f"the babysitting.<br><br>"
            f"Two things worth knowing:<br>"
            f"• Stopping half way leaves <i>every</i> version part-archived, "
            f"not the oldest ones finished.<br>"
            f"• The measured footprint describes one version, so the other "
            f"{older} will report tiles they never had as “no imagery”. That is "
            f"the map's history, and it is recorded rather than lost.<br><br>"
            f"Start it?",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        return answer == QMessageBox.Yes

    @Slot()
    def _start_chain(self) -> None:
        from tilearc.chain import ChainRequest

        if self.destination is None:
            return
        plan = self._chain_plan()
        if plan is None or plan.tiles_per_version == 0:
            QMessageBox.information(
                self, "Nothing to archive",
                "No versions or no tiles at these zoom levels.",
            )
            return

        try:
            sources = self._build_chain_sources(plan)
        except Exception as exc:
            QMessageBox.critical(self, "Cannot build tile URLs", str(exc))
            return

        if not self._confirm_chain(plan):
            return

        request = ChainRequest(
            plan=plan,
            sources=sources,
            root=self.destination,
            workspace=work_folder(),
            options=DownloadOptions(
                concurrency=self.concurrency.value(),
                rps=float(self.rps.value()),
                adaptive=self.adaptive.isChecked(),
                conditional=self.conditional.isChecked(),
            ),
        )

        self.log.clear()
        dropped = self._drop_believed_tiles()
        if dropped:
            self._note(
                f"Dropped {dropped:,} tiles that were recorded on the server's "
                f"word; they will be asked for properly."
            )
        self._note(
            f"Archiving {len(plan.versions)} versions of {plan.park.park_id} as a "
            f"library — {plan.total_requests:,} requests to {self.destination}"
        )
        self.progress_bar.setValue(0)

        self._worker = ChainWorker(request)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progressed.connect(self._on_progress)
        self._worker.logged.connect(self._note)
        self._worker.resumed.connect(self._on_resumed)
        self._worker.busy.connect(self._on_busy)
        self._worker.finished.connect(self._on_chain_finished)
        self._worker.failed.connect(self._on_failed)
        self._thread.start()
        self._watch_for_stalls()
        self.library.busy = True
        self._refresh_buttons()

    @Slot(object)
    def _on_chain_finished(self, outcome) -> None:
        saved = outcome.manifest.get("bytesSavedBySharing", 0)
        if outcome.stopped_early:
            # Say why. A chain that stops without a reason is the same silent
            # failure this whole archive has been fighting.
            if outcome.error is not None:
                self._note(f"Stopped: {outcome.error}")
            self._note(
                f"{outcome.coordinates_done:,} tile positions finished across "
                f"all versions; the rest resume where they left off."
            )
        elif outcome.result.failed:
            self._note(
                f"Finished with {outcome.result.failed:,} failed request(s). "
                f"Press the button again to retry just those."
            )
        else:
            self._note(
                f"Done. {outcome.result.fetched:,} tiles fetched, "
                f"{outcome.result.missing:,} absent from the versions that "
                f"never had them. Written to {outcome.root}"
            )
        self._note_unchanged(outcome.result)
        self._note_settled(getattr(outcome, "settled", None))
        if saved:
            self._note(f"Not storing unchanged tiles twice saved {human_bytes(saved)}.")
        self._teardown()
        self.library_written.emit(Path(self.destination))

    def _drop_believed_tiles(self) -> int:
        """Forget tiles recorded on the server's word, so they are asked again.

        Only touches rows established by a 304: whatever was genuinely
        downloaded, and every file on disk, stays exactly as it is.
        """
        if not self.recheck_unchanged.isChecked():
            return 0
        if self.format_combo.currentData() != "library" or self.destination is None:
            return 0
        root = Path(self.destination)
        if not holds_catalogue(root):
            return 0
        try:
            catalogue = open_library(root, to_change=True)
        except Exception:
            return 0
        try:
            park = self.park.park_id if self.park else None
            return catalogue.forget_conditional(park)
        finally:
            catalogue.close()

    def _note_unchanged(self, result) -> None:
        """Say whether asking 'still these bytes?' actually bought anything.

        Worth reporting either way: a server that ignores the question leaves
        this at zero, and without the number there is no way to tell that from
        the feature not being on.
        """
        if not self.conditional.isChecked():
            return
        if result.unchanged:
            self._note(
                f"{result.unchanged:,} tiles were confirmed unchanged without "
                f"being downloaded — {human_bytes(result.unchanged_bytes)} not "
                f"transferred."
            )
        else:
            self._note(
                "No tile was confirmed unchanged without downloading; this "
                "server does not answer conditional requests."
            )

    def _archived_versions(self) -> set[str] | None:
        """Which versions of this park the chosen library already holds.

        None when there is nothing to compare against: not a library job, or
        no folder picked yet.
        """
        if self.format_combo.currentData() != "library":
            return None
        if self.destination is None or self.park is None:
            return None
        root = Path(self.destination)
        if not holds_catalogue(root):
            return set()  # a library with nothing in it yet
        try:
            catalogue = open_library(root)
        except Exception:
            return None
        try:
            return {row["version"] for row in catalogue.versions(self.park.park_id)}
        finally:
            catalogue.close()

    def _confirm_no_gap(self) -> bool:
        """Ask before archiving a version whose predecessors are not here.

        A library stores a tile only where its bytes differ from what it
        already holds, so a version's folder reads as "what this update
        changed". That sentence is only true if the update before it is here.
        Skip the ones in between and the folder still holds no duplicate
        bytes -- the saving survives -- but it is now the difference from
        whichever version happens to be present, which is not a thing anyone
        asked for and not visible once the run has finished.
        """
        archived = self._archived_versions()
        if archived is None or self.plan is None:
            return True

        code = self.plan.version.code
        order = [v.code for v in getattr(self, "_all_versions", [])]
        if code not in order:
            return True
        earlier = order[: order.index(code)]
        missing = [v for v in earlier if v not in archived]
        if not missing:
            return True

        labels = {v.code: (v.label or v.code) for v in self._all_versions}
        previous = earlier[-1]
        if previous in missing:
            lead = (
                f"The version published just before this one — "
                f"{labels[previous]} ({previous}) — is not in this library."
            )
        else:
            lead = (
                f"{labels[previous]} ({previous}), the one just before this, is "
                f"here, but {len(missing)} older one(s) are not."
            )

        # Named, not just counted: a count sends you diffing the Library tab
        # against a ninety-eight entry dropdown by eye.
        retired = {v.code for v in self._all_versions if not v.active}
        hidden = [v for v in missing if v in retired]
        # Retired ones first. When the list has to be cut short, those are the
        # ones worth keeping: they are the ones the Version list will not show,
        # so they are the ones that send you hunting for something that is not
        # there. Each group stays in publication order.
        ordered = hidden + [v for v in missing if v not in retired]
        shown = ", ".join(
            f"{labels[v]} ({v})" + ("  · retired" if v in retired else "")
            for v in ordered[:10]
        )
        if len(missing) > 10:
            shown += f", and {len(missing) - 10} more"

        # The gap check looks at every version the park has ever published,
        # because a retired one is exactly what archiving exists to preserve.
        # The Version list hides them, so naming one without saying this sends
        # you hunting for something that is not on screen.
        aside = ""
        if hidden and not self.inactive_check.isChecked():
            aside = (
                f"\n\n{len(hidden)} of the missing versions are retired, and "
                f"the Version list hides those — tick “Show retired” to pick "
                f"them."
            )

        answer = QMessageBox.question(
            self,
            "Earlier versions are missing from this library",
            f"{lead}\n\n"
            f"{len(missing)} of the {len(earlier)} versions published before "
            f"{labels.get(code, code)} ({code}) have not been archived here:\n\n"
            f"    {shown}{aside}\n\n"
            f"A library keeps a tile only where it differs from what it already "
            f"holds, so a version's folder reads as what that update changed. "
            f"With the ones in between missing, this version is compared against "
            f"whatever is here instead — no bytes are stored twice either way, "
            f"but the folders stop reading as a history.\n\n"
            f"Downloading the missing versions later still works and still "
            f"stores only their differences.\n\n"
            f"Archive {code} now anyway?",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        return answer == QMessageBox.Yes

    def _confirm_coverage_version(self) -> bool:
        """Ask before archiving one version using another version's footprint.

        A park's map is redrawn between versions, so a footprint measured on the
        current one describes the current one. Pointed at an older version it
        asks for tiles that version never had -- which arrive as "no imagery",
        in numbers that look exactly like something being broken.
        """
        if self.measured_against is None or self.plan is None:
            return True
        code = self.measured_against.get("version")
        label = self.measured_against.get("label") or code
        answer = QMessageBox.warning(
            self,
            "The coverage describes a different version",
            f"The measured footprint is of version {code} ({label}). You are "
            f"downloading {self.plan.version.code}.\n\n"
            f"A park's map is redrawn between versions, so this job will ask for "
            f"tiles {self.plan.version.code} never had — they come back as "
            f"\"no imagery\" — and will not ask for ground that version covered "
            f"and the newer map dropped.\n\n"
            f"To archive it exactly, trace {self.plan.version.code} first. To "
            f"archive what the two maps have in common, carry on.\n\n"
            f"Download anyway?",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        return answer == QMessageBox.Yes

    def _settle_state(self, request: JobRequest) -> bool:
        """Deal with a resume file belonging to a different job.

        The job would otherwise refuse to start, and the only cure the library
        offers is to discard that file — which is exactly the sort of thing to
        ask about rather than to do quietly.
        """
        path = request.resolved_state_path()
        if request.fmt == "library":
            workspace = Workspace.find(request.resolved_output(), work_folder())
            if workspace is not None and workspace.local_state(path).is_file():
                path = workspace.local_state(path)
        if not path.is_file():
            return True
        try:
            state = JobState(path)
            try:
                stored = state.get_meta("fingerprint")
            finally:
                state.close()
        except Exception:
            # Unreadable is the job's problem to report, with its own message.
            return True
        if not stored or stored == request.plan.fingerprint():
            return True

        answer = QMessageBox.question(
            self,
            "There is unfinished work here for a different job",
            f"{path.name} tracks a different set of tiles — a different zoom "
            f"range, park or version.\n\nStarting over discards what it "
            f"remembers, so tiles already on disk will be checked again. "
            f"Nothing downloaded is deleted.\n\nStart over?",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return False
        request.restart = True
        return True

    @Slot()
    def _stop(self) -> None:
        """First press asks; second press takes.

        A worker only notices a stop between tiles, and the request it is
        already on has to time out — thirty seconds, with retries behind it.
        Disabling the button after one press left no way to say "no, now",
        and nothing to press while waiting.
        """
        if self._worker is None:
            return
        if self._stopping:
            self.stop_button.setEnabled(False)
            self._note("Stopping now — abandoning the requests still in flight.")
        else:
            self._stopping = True
            self.stop_button.setText("Force stop")
            self._note(
                "Stopping — finishing the tiles already in flight. "
                "Press again to abandon them."
            )
        self._worker.stop()

    def _watch_for_stalls(self) -> None:
        self._last_progress = time.monotonic()
        self._stall_said = 0.0
        self._stall_timer.start()

    @Slot()
    def _check_stall(self) -> None:
        """Say when nothing has completed for a while.

        Deliberately on the UI thread rather than in the download itself:
        whatever wedges a job -- a slow query, a drive that has stopped
        answering -- does it by blocking the download's whole event loop, and
        a watchdog living there would be just as stuck.
        """
        if self._thread is None or not self._last_progress:
            return
        quiet = time.monotonic() - self._last_progress
        if quiet < STALL_AFTER:
            return
        if self._stall_said and time.monotonic() - self._stall_said < STALL_REPEAT:
            return
        self._stall_said = time.monotonic()
        self.progress_label.setText(
            f"Nothing has completed for {human_duration(quiet)} — the job may be "
            f"stuck rather than slow."
        )
        self._note(
            f"No tile has completed for {human_duration(quiet)}. That is a stall "
            f"rather than slow going. If the library is on an external or "
            f"network drive, check it has not gone to sleep or dropped off. "
            f"Press Stop twice, and quit the app if that does nothing: "
            f"everything already downloaded is kept and the job resumes."
        )

    @Slot(dict)
    def _on_progress(self, snapshot: dict) -> None:
        self._last_progress = time.monotonic()
        self._stall_said = 0.0
        total = snapshot["total"] or 1
        done = snapshot["done"]
        self.progress_bar.setValue(int(done / total * 100))

        # Rate and time remaining count only tiles actually fetched; tiles
        # skipped on resume are free and would otherwise distort both.
        fetched = snapshot["ok"] + snapshot["missing"] + snapshot["failed"]
        elapsed = max(snapshot["elapsed"], 1e-6)
        rate = fetched / elapsed
        remaining = max(0, total - done)
        eta = human_duration(remaining / rate) if rate > 0.01 else "—"

        self.progress_label.setText(
            f"{done:,} of {snapshot['total']:,} tiles  ·  "
            f"{human_bytes(snapshot['bytes'])}  ·  "
            f"{rate:.0f} tiles/s  ·  {eta} left"
        )
        self.counts_label.setText(
            f"downloaded {snapshot['ok']:,}   ·   "
            f"already there {snapshot['skipped']:,}   ·   "
            f"no imagery {snapshot['missing']:,}   ·   "
            f"failed {snapshot['failed']:,}"
        )

    @Slot(str)
    def _on_busy(self, message: str) -> None:
        self._last_progress = time.monotonic()
        self._stall_said = 0.0
        self.progress_label.setText(message)

    def _note_settled(self, settled) -> None:
        """Say so when the job is over but the library does not have all of it."""
        if settled is None:
            return
        if settled.saved:
            self.progress_label.setText("Everything is saved to the library.")
            return
        held = (
            f"{settled.waiting:,} tiles and the catalogue are"
            if settled.waiting else "The tiles are there, but the catalogue is"
        )
        self._note(
            f"Not everything is on the library's drive yet ({settled.reason}). "
            f"{held} still on this computer, and safe. The next download takes "
            f"it along, or press Save to library at the top of the window."
        )

    @Slot(dict)
    def _on_resumed(self, counts: dict) -> None:
        self._note(
            f"Resuming: {counts.get('done', 0):,} already downloaded, "
            f"{counts.get('missing', 0):,} known to have no imagery, "
            f"{counts.get('failed', 0):,} to retry."
        )

    @Slot(object)
    def _on_finished(self, outcome) -> None:
        if outcome.stopped_early:
            if outcome.error is not None:
                self._note(f"Stopped: {outcome.error}")
            else:
                self._note("Stopped.")
            if self.format_combo.currentData() == "zip":
                self._note(
                    f"Staged in {outcome.artefact} — not packed, because the job "
                    f"is unfinished. Press Download again to carry on."
                )
            else:
                self._note(f"Partial archive at {outcome.artefact}.")
        elif outcome.failed:
            self._note(
                f"Finished with {outcome.failed:,} failed tile(s). "
                f"Press Download again to retry just those."
            )
        else:
            self._note(
                f"Done. {outcome.downloaded:,} tiles, "
                f"{outcome.missing:,} with no imagery. Written to {outcome.artefact}"
            )
        self._note_unchanged(outcome.result)
        self._note_settled(getattr(outcome, "settled", None))
        self._teardown()
        if self.format_combo.currentData() == "library" and self.destination:
            self.library_written.emit(Path(self.destination))

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        if self._stopping:
            # Stopped before there was a download to stop. Not a failure.
            self._note(message)
        else:
            self._note(f"Failed: {message}")
            QMessageBox.warning(self, "Download failed", message)
        self._teardown()

    def _teardown(self) -> None:
        self._stall_timer.stop()
        self._last_progress = 0.0
        self._stopping = False
        self.library.busy = False
        self.stop_button.setText("Stop")
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(5000)
            self._thread.deleteLater()
        self._thread = None
        self._worker = None
        self._refresh_buttons()

    def _note(self, message: str) -> None:
        self.log.appendPlainText(message.strip())

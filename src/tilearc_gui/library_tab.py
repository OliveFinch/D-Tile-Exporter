"""The Library tab: what the archive holds, and where each tile actually is.

A library stores a tile only where it differs from an earlier version, so most
version folders on disk are mostly empty. That is the point of it, and it is
also why looking at the folders tells you very little: the answer to "do I have
this version" is in the catalogue, not the filesystem.

So this reads the catalogue. It is the only window onto an archive that is
deliberately not self-describing on disk.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tilearc.library import (
    CATALOGUE_NAME,
    audit_library,
    human_saving,
    tidy_library,
)
from tilearc.versiondate import version_date, version_sort_key

from .formatting import human_bytes
from .library_source import holds_catalogue, open_library
from .pickers import dropped_directory
from .workers import run_async

COLUMNS = (
    "Park", "Version", "Date", "Tiles", "Stored here", "Reused", "On disk", "Done",
)
#: Right-aligned, because they are quantities and reading them off a column
#: means lining up the digits.
_NUMERIC = (3, 4, 5, 6)
_DONE_COLUMN = 7


class _Cell(QTableWidgetItem):
    """A cell that sorts by what it means, not by how it reads.

    As text, "1,000" sorts before "999", "2 GB" before "900 MB", and a version
    date nowhere useful at all. Every cell therefore carries a sort key
    alongside its label; within a column the keys are all the same shape.
    """

    def __init__(self, text: str, key=None) -> None:
        super().__init__(text)
        self.key = text if key is None else key

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _Cell):
            return self.key < other.key
        return super().__lt__(other)


class LibraryTab(QWidget):
    def __init__(self, library) -> None:
        super().__init__()
        self.library = library
        self._generation = 0
        self._build()
        self.setAcceptDrops(True)
        self.library.changed.connect(self._library_changed)

    @property
    def root(self) -> Path | None:
        return self.library.root

    def _build(self) -> None:
        outer = QVBoxLayout(self)

        outer.addWidget(
            QLabel(
                "A library keeps one copy of each tile and records which version "
                "folder holds it, so a newer version stores only what changed. "
                "Most of its folders are meant to look sparse — this is where the "
                "archive actually describes itself."
            )
        )

        picker = QHBoxLayout()
        picker.addStretch(1)
        self.check_button = QPushButton("Check files…")
        self.check_button.setToolTip(
            "Walks the tree and sets it against the catalogue: tile files "
            "nothing points at, half-written ones from an interrupted run, "
            "and rows whose file has gone.\n\n"
            "Downloading versions out of order wastes nothing — dedup is by "
            "content, so order cannot duplicate anything — but a run cut off "
            "between commits can leave litter."
        )
        self.check_button.clicked.connect(self._check_files)
        self.check_button.setEnabled(False)
        picker.addWidget(self.check_button)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.reload)
        self.refresh_button.setEnabled(False)
        picker.addWidget(self.refresh_button)
        outer.addLayout(picker)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        outer.addWidget(self.table, 1)

        self.summary = QLabel("—")
        self.summary.setTextFormat(Qt.RichText)
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet(
            "QLabel { background: palette(alternate-base); padding: 8px; "
            "border-radius: 4px; }"
        )
        outer.addWidget(self.summary)

        # -- find one tile -------------------------------------------------
        # The question the tree cannot answer on its own: a version's folder
        # will not contain a tile it did not change, and nothing on disk says
        # which folder does.
        finder = QHBoxLayout()
        finder.addWidget(QLabel("Where is"))
        self.q_park = QLineEdit(); self.q_park.setPlaceholderText("park")
        self.q_version = QLineEdit(); self.q_version.setPlaceholderText("version")
        self.q_z = QLineEdit(); self.q_z.setPlaceholderText("z")
        self.q_x = QLineEdit(); self.q_x.setPlaceholderText("x")
        self.q_y = QLineEdit(); self.q_y.setPlaceholderText("y")
        # Only TDR has these; everything else is stored under the empty mode.
        self.q_mode = QLineEdit(); self.q_mode.setPlaceholderText("mode")
        self.q_mode.setToolTip("Only Tokyo needs this — daytime or nighttime.")
        for box, width in (
            (self.q_park, 70), (self.q_version, 110),
            (self.q_z, 45), (self.q_x, 80), (self.q_y, 80),
            (self.q_mode, 90),
        ):
            box.setMaximumWidth(width)
            box.returnPressed.connect(self._resolve)
            finder.addWidget(box)
        self.find_button = QPushButton("Find")
        self.find_button.clicked.connect(self._resolve)
        finder.addWidget(self.find_button)
        finder.addStretch(1)
        outer.addLayout(finder)

        self.found = QLabel("")
        self.found.setWordWrap(True)
        self.found.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.found.setStyleSheet("font-family: monospace;")
        outer.addWidget(self.found)

    # ------------------------------------------------------------------ use

    def set_root(self, root: Path) -> None:
        """Point the whole app at this library, not just this tab."""
        self.library.set_root(root)

    @Slot(object)
    def _library_changed(self, root) -> None:
        self.refresh_button.setEnabled(root is not None)
        self.check_button.setEnabled(root is not None)
        self.reload()

    @Slot()
    def _check_files(self) -> None:
        """Walk the tree against the catalogue, then offer to clear the litter."""
        if self.root is None:
            return
        if self.library.busy:
            # A tile being written is indistinguishable from one left behind.
            self.summary.setText(
                "A download is writing to this library. Check it once that has finished."
            )
            return
        self.check_button.setEnabled(False)
        self.summary.setText("Checking every file against the catalogue…")
        root = self.root

        def check():
            catalogue = open_library(root)
            try:
                return audit_library(root, catalogue)
            finally:
                catalogue.close()

        run_async(
            check,
            self._checked,
            self._check_failed,
        )

    def _check_failed(self, message: str) -> None:
        self.check_button.setEnabled(True)
        self.summary.setText(f"<b>Could not check the files.</b> {message}")

    def _checked(self, audit) -> None:
        self.check_button.setEnabled(True)
        held = f"{audit.files:,} files, {human_bytes(audit.bytes)}"

        if audit.tidy:
            self.summary.setText(
                f"<b>Nothing to tidy.</b> {held}, every one of them accounted "
                f"for by the catalogue."
            )
            return

        lines = [f"{held}."]
        if audit.orphans:
            lines.append(
                f"{len(audit.orphans):,} tile file(s) nothing points at "
                f"({human_bytes(audit.orphan_bytes)})."
            )
        if audit.partial:
            lines.append(
                f"{len(audit.partial):,} half-written file(s) "
                f"({human_bytes(audit.partial_bytes)})."
            )
        if audit.missing:
            # Not litter and not deletable: the archive is short of these.
            lines.append(
                f"{len(audit.missing):,} tile(s) the catalogue holds are not on "
                f"disk — re-download that version to replace them. First: "
                f"{audit.missing[0]}"
            )
        self.summary.setText("<br>".join(lines))

        if not audit.removable or self.library.busy:
            return
        answer = QMessageBox.question(
            self,
            "Clear what nothing points at?",
            f"{audit.removable:,} file(s) totalling "
            f"{human_bytes(audit.reclaimable)} are not referenced by the "
            f"catalogue — left behind by a run that stopped before it could "
            f"record them.\n\n"
            f"Every tile the catalogue knows about is left exactly where it "
            f"is. Delete the rest?",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes or self.library.busy:
            return
        # Files only. Nothing leaves the catalogue here, so there is nothing
        # for compacting it to give back.
        freed = tidy_library(audit)
        # No reload: everything removed was unreferenced, so not one number in
        # the table above can have changed. Re-reading would only wipe this.
        self.summary.setText(
            f"<b>Tidied.</b> {human_bytes(freed)} given back from "
            f"{audit.removable:,} file(s)."
        )

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if dropped_directory(event.mimeData()) is not None:
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt's name
        folder = dropped_directory(event.mimeData())
        if folder is None:
            return
        self.library.set_root(folder)
        event.acceptProposedAction()

    @Slot()
    def reload(self) -> None:
        """Read the catalogue on a worker thread and fill the table after.

        Counting every tile of every version is one pass over the whole table,
        which on a real archive is millions of rows. Doing it here froze the
        window for as long as it took, which is most of what "slow to open"
        meant.
        """
        self.table.setRowCount(0)
        if self.root is None:
            self.summary.setText("—")
            return
        if not self.library.has_catalogue:
            self.summary.setText(
                f"<b>No catalogue here.</b> {CATALOGUE_NAME} is written by a "
                f"download whose format is Library — this folder has not had one."
            )
            return

        self._generation += 1
        generation = self._generation
        self.summary.setText("Counting what this library holds…")
        library = self.library

        def read():
            catalogue = library.open_catalogue()
            if catalogue is None:
                return [], {}
            try:
                return catalogue.stats(), {
                    (row["park"], row["version"]): dict(row)
                    for row in catalogue.versions()
                }
            finally:
                catalogue.close()

        run_async(
            read,
            lambda payload, g=generation: self._fill(payload, g),
            lambda message, g=generation: self._failed(message, g),
        )

    def _failed(self, message: str, generation: int) -> None:
        if generation != self._generation:
            return
        self.summary.setText(f"<b>Could not read the catalogue.</b> {message}")

    def _fill(self, payload, generation: int) -> None:
        # A library picked and then changed again before the first read came
        # back must not overwrite the second one's answer.
        if generation != self._generation:
            return
        stats, recorded = payload

        if not stats:
            self.summary.setText("<b>The library is empty.</b>")
            return

        # Off while filling, or every insertion re-sorts the rows underneath
        # the loop and the cells land in the wrong ones.
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(stats))
        for index, row in enumerate(stats):
            reused = row["tiles"] - row["stored"]
            version_row = recorded.get((row["park"], row["version"]))
            finished = version_row["complete"] if version_row else 0
            # The label is what the viewer called this map when it was
            # archived, and the only place its date is written down.
            label = version_row["label"] if version_row else None
            date = version_date(row["version"], label)

            cells = (
                _Cell(row["park"]),
                _Cell(row["version"]),
                # Shown as the server words it -- "Jul '26 (Late)" -- because
                # a month can carry two or three maps and Early/Mid/Late is
                # the only thing that tells them apart. Sorted by the date
                # parsed out of it, which that text cannot do for itself.
                _Cell(label or date or "—", version_sort_key(row["version"], label)),
                _Cell(f"{row['tiles']:,}", row["tiles"]),
                _Cell(f"{row['stored']:,}", row["stored"]),
                _Cell(f"{reused:,}", reused),
                _Cell(human_bytes(row["stored_bytes"] or 0), row["stored_bytes"] or 0),
                _Cell("yes" if finished else "unfinished", bool(finished)),
            )
            if date:
                cells[2].setToolTip(f"{date}  ·  version {row['version']}")
            else:
                # Saying which label was read matters more here than anywhere:
                # it is the difference between "nobody knows" and "the parser
                # missed one".
                cells[2].setToolTip(
                    f"Nothing in {label!r} says when this map is from."
                    if label else
                    f"Version {row['version']} was archived without a label, "
                    f"so nothing records when its map is from."
                )
            for column, item in enumerate(cells):
                if column in _NUMERIC:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if column == _DONE_COLUMN and not finished:
                    item.setForeground(QColor("#b36b00"))
                self.table.setItem(index, column, item)

        self.table.setSortingEnabled(True)
        # Oldest first: an archive of ninety maps is a chronology, and the
        # codes are not one.
        self.table.sortItems(2, Qt.AscendingOrder)

        totals = human_saving(stats)
        saved = (
            totals["savedBytes"] / totals["logicalBytes"] * 100
            if totals["logicalBytes"] else 0
        )
        self.summary.setText(
            f"<b>{len(stats)} version(s)</b> &nbsp; "
            f"{human_bytes(totals['storedBytes'])} on disk<br>"
            f"<span style='color:gray;'>Archiving each version separately would "
            f"take {human_bytes(totals['logicalBytes'])}; not storing unchanged "
            f"tiles twice saves {human_bytes(totals['savedBytes'])} "
            f"({saved:.0f}%).</span>"
        )

    @Slot()
    def _resolve(self) -> None:
        if self.root is None:
            self.found.setText("Choose a library folder first.")
            return
        # Opening a catalogue creates one, so a mistyped folder would otherwise
        # leave an empty database behind and answer "not in this library".
        if not holds_catalogue(self.root):
            self.found.setText(f"No {CATALOGUE_NAME} in {self.root}.")
            return
        try:
            park = self.q_park.text().strip()
            version = self.q_version.text().strip()
            z, x, y = (int(b.text()) for b in (self.q_z, self.q_x, self.q_y))
        except ValueError:
            self.found.setText("z, x and y must be whole numbers.")
            return
        if not park or not version:
            self.found.setText("Park and version are both needed.")
            return
        mode = self.q_mode.text().strip()

        catalogue = open_library(self.root)
        try:
            path = catalogue.resolve(park, version, z, x, y, mode)
        finally:
            catalogue.close()

        if path is None:
            self.found.setText(
                f"{park} {version} {z}/{x}/{y} is not in this library."
            )
            return
        # Saying which version stores it is the useful part: for most tiles it
        # is not the one asked about.
        parts = path.relative_to(self.root).parts
        holder = parts[1] if len(parts) > 1 else version
        note = "" if holder == version else f"   (stored under version {holder})"
        self.found.setText(f"{path}{note}")

"""Headless tests for the desktop front-end.

These construct the real widgets under Qt's ``offscreen`` platform, so the
window is built, populated and interrogated exactly as it would be on screen —
no display and no network required.
"""

from __future__ import annotations

import os

import pytest

# Must be set before Qt is imported.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="the GUI extra is not installed")

from PySide6.QtCore import Qt, QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tilearc_gui.download_tab import DownloadTab  # noqa: E402
from tilearc_gui.doctor_tab import DoctorTab  # noqa: E402
from tilearc_gui.context import AppContext  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _throwaway_settings(tmp_path_factory, monkeypatch):
    """Keep the remembered library out of the real settings file."""
    from PySide6.QtCore import QSettings

    folder = tmp_path_factory.mktemp("settings")
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(folder))
    yield


def _library_tab(qapp, root=None):
    """A Library tab on a throwaway shared source, filled and settled."""
    from tilearc_gui.library_source import LibrarySource
    from tilearc_gui.library_tab import LibraryTab

    tab = LibraryTab(LibrarySource())
    if root is not None:
        tab.set_root(root)
        drain(qapp)
    return tab


def _preview_tab(root=None):
    from tilearc_gui.library_source import LibrarySource
    from tilearc_gui.preview_tab import PreviewTab

    tab = PreviewTab(LibrarySource())
    if root is not None:
        tab.set_root(root)
    return tab


def _shown(qapp, tab, width=700, height=560):
    """Lay the tab out for real.

    An unshown widget has no settled viewport size, and `render` polishing it
    mid-test moves the map under the very pixels being sampled.
    """
    tab.resize(width, height)
    tab.show()
    qapp.processEvents()
    return tab


@pytest.fixture
def context(fixtures_dir):
    ctx = AppContext()
    ctx.use_directory(fixtures_dir)
    return ctx


def drain(qapp, timeout_s: float = 20.0) -> None:
    """Let background tasks finish and their queued signals be delivered."""
    import time

    pool = QThreadPool.globalInstance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pool.activeThreadCount() == 0:
            break
        time.sleep(0.02)
    # One more pass so queued signals from the last task are delivered.
    for _ in range(5):
        qapp.processEvents()
        time.sleep(0.02)
    qapp.processEvents()


def select(combo, value) -> None:
    index = combo.findData(value)
    assert index >= 0, f"{value!r} not in {[combo.itemData(i) for i in range(combo.count())]}"
    combo.setCurrentIndex(index)


# ---------------------------------------------------------------------------
# park + version loading
# ---------------------------------------------------------------------------


def test_download_tab_lists_parks(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)

    ids = {tab.park_combo.itemData(i) for i in range(tab.park_combo.count())}
    assert {"wdw", "dlr", "hkdl", "shdr", "dlp"} <= ids


def test_tdr_is_offered_for_download(qapp, context):
    """TDR is credential-gated, but the Download tab now knows how to ask."""
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)

    ids = {tab.park_combo.itemData(i) for i in range(tab.park_combo.count())}
    assert "tdr" in ids


# ---------------------------------------------------------------------------
# TDR
# ---------------------------------------------------------------------------


def _tdr_tab(qapp, context) -> DownloadTab:
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "tdr")
    drain(qapp)
    return tab


def test_tdr_panel_is_shown_only_for_tdr(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)

    select(tab.park_combo, "wdw")
    drain(qapp)
    assert not tab.tdr_box.isVisibleTo(tab)

    select(tab.park_combo, "tdr")
    drain(qapp)
    assert tab.tdr_box.isVisibleTo(tab)


def test_tdr_both_modes_doubles_the_job(qapp, context):
    tab = _tdr_tab(qapp, context)

    select(tab.tdr_mode, "daytime")
    drain(qapp)
    assert tab.plan.modes == ["daytime"]
    single = tab.plan.total_tiles

    select(tab.tdr_mode, "both")
    drain(qapp)
    assert tab.plan.modes == ["daytime", "nighttime"]
    assert tab.plan.total_tiles == single * 2


def test_tdr_sources_are_built_per_mode(qapp, context):
    tab = _tdr_tab(qapp, context)
    select(tab.tdr_mode, "both")
    drain(qapp)

    sources = tab._build_sources()
    assert set(sources) == {"daytime", "nighttime"}
    # Worker route by default, and the worker's "missing" marker is 204.
    assert all(s.uses_shared_proxy for s in sources.values())
    assert all(204 in s.missing_statuses for s in sources.values())
    assert "daytime" in sources["daytime"].template


def test_tdr_direct_route_uses_origin_and_treats_403_as_auth(qapp, context):
    """403 direct from the origin is a bad signature, not an absent tile."""
    tab = _tdr_tab(qapp, context)
    select(tab.tdr_route, True)
    drain(qapp)

    source = tab._build_sources()["daytime"]
    assert not source.uses_shared_proxy
    assert "tokyodisneyresort.jp" in source.template
    assert 403 in source.auth_statuses
    assert 403 not in source.missing_statuses
    assert source.cookies["CloudFront-Policy"] == "FIXTURE-POLICY"


def test_tdr_status_reports_where_credentials_came_from(qapp, context):
    tab = _tdr_tab(qapp, context)
    assert "tdr_config.json" in tab.tdr_status.text()


def test_tdr_missing_credentials_file_is_reported_not_raised(qapp, context):
    tab = _tdr_tab(qapp, context)
    tab.tdr_credentials.setText("/nonexistent/tdr_credentials.json")
    tab._tdr_settings_changed()
    drain(qapp)

    assert "not found" in tab.tdr_status.text().lower()


def test_worker_quota_note_flags_oversized_jobs(qapp, context):
    from tilearc.tdr import WORKER_TILE_CAP

    assert "over the" in DownloadTab._worker_quota_note(WORKER_TILE_CAP + 1)
    assert "over the" not in DownloadTab._worker_quota_note(WORKER_TILE_CAP - 1)


def test_retired_versions_are_hidden_until_asked_for(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "shdr")
    drain(qapp)

    active_only = tab.version_combo.count()
    assert all(v.active for v in tab.versions)

    tab.inactive_check.setChecked(True)
    drain(qapp)
    assert tab.version_combo.count() > active_only


# ---------------------------------------------------------------------------
# the estimate must agree with the library
# ---------------------------------------------------------------------------


def test_estimate_matches_the_published_scale_reference(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    select(tab.version_combo, "801755166")

    # The published reference counts the declared rectangles.
    tab.use_coverage.setChecked(False)
    tab.min_zoom.setValue(11)
    tab.max_zoom.setValue(17)
    assert tab.plan.total_tiles == 37_850
    assert "37,850 tiles" in tab.estimate_label.text()

    tab.max_zoom.setValue(20)
    assert tab.plan.total_tiles == 575_450
    assert "very large job" in tab.estimate_label.text()


def test_the_zoom_range_defaults_to_the_whole_server(qapp, context):
    """Archiving wants the whole map.

    A shallower default quietly left off most of the tiles -- z18 to z20 are
    98% of WDW -- and nothing in a finished job said they were missing.
    """
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    assert (tab.min_zoom.value(), tab.max_zoom.value()) == (11, 20)

    select(tab.park_combo, "hkdl")
    drain(qapp)
    assert (tab.min_zoom.value(), tab.max_zoom.value()) == (14, 20)


def test_measured_coverage_is_on_without_being_asked_for(qapp, context):
    """It has to be on by default or it is not on at all.

    The find ran only when loading park data *failed*, so on every working
    launch the box was unticked and every job planned from the declared
    rectangles -- which is the bug this whole feature exists to fix.
    """
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)

    assert tab.coverage_path is not None, "no coverage file found at all"
    assert tab.coverage_path.name == "measured-coverage.json"
    assert tab.use_coverage.isChecked()

    select(tab.park_combo, "wdw")
    drain(qapp)
    select(tab.version_combo, "801755166")

    # 40 more than the declared bounds: z12's imagery starts four columns west
    # of where the config says it does, and those were never being asked for.
    assert tab.plan.total_tiles == 575_490
    tab.use_coverage.setChecked(False)
    assert tab.plan.total_tiles == 575_450


def test_zoom_spinboxes_are_clamped_to_the_park_range(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "hkdl")
    drain(qapp)

    assert (tab.min_zoom.minimum(), tab.min_zoom.maximum()) == (14, 20)
    tab.max_zoom.setValue(99)          # a spin box clamps rather than accepting
    assert tab.max_zoom.value() == 20

    # Hong Kong is L-shaped; the declared rectangle is 21,852 and more than half
    # of it was never drawn.
    assert tab.plan.total_tiles == 9_332
    tab.use_coverage.setChecked(False)
    assert tab.plan.total_tiles == 21_852


# ---------------------------------------------------------------------------
# the two traps, surfaced in the UI
# ---------------------------------------------------------------------------


def test_dlp_jan2026_shows_the_r2_url_not_the_disney_cdn(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "dlp")
    drain(qapp)

    select(tab.version_combo, "jan2026")
    text = tab.estimate_label.text()
    assert "pub-" in text
    assert "own tile server" in text or "overrides" in text
    # The example URL is the one that says where tiles would come from. The
    # re-host warning names the Disney host too, so look at that line alone.
    example = [line for line in text.split("<br>") if "monospace" in line]
    assert example and "media.disneylandparis.com" not in example[0]

    select(tab.version_combo, "current")
    assert "media.disneylandparis.com" in tab.estimate_label.text()


def test_shdr_example_url_uses_the_bounds_y_verbatim(qapp, context):
    """A TMS flip here would request y=124051 instead of y=7084."""
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "shdr")
    drain(qapp)
    tab.min_zoom.setValue(17)
    tab.max_zoom.setValue(17)

    text = tab.estimate_label.text()
    assert "/17/26447/7084.jpg" in text
    assert "124051" not in text


def test_zooms_without_bounds_are_reported(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "shdr")
    drain(qapp)
    tab.max_zoom.setValue(21)          # SHDR declares z21 but has no z21 bounds

    assert "no boundsByZoom entry" in tab.estimate_label.text()


# ---------------------------------------------------------------------------
# output paths
# ---------------------------------------------------------------------------


def test_output_path_per_format(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "hkdl")
    drain(qapp)
    select(tab.version_combo, "19")
    tab.destination = tmp_path

    for fmt, expected in [
        ("dir", tmp_path / "hkdl_19"),
        ("zip", tmp_path / "hkdl_19.zip"),
        ("mbtiles", tmp_path / "hkdl_19.mbtiles"),
    ]:
        select(tab.format_combo, fmt)
        assert tab._output_path() == expected

    # The directory must not gain a second copy of the job name.
    select(tab.format_combo, "dir")
    assert tab._output_path().name == "hkdl_19"
    assert tab._output_path().parent == tmp_path


def test_download_button_needs_a_destination(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "hkdl")
    drain(qapp)

    assert tab.download_button.isEnabled() is False
    tab.destination = tmp_path
    tab._update_destination_label()
    assert tab.download_button.isEnabled() is True


def test_high_concurrency_warns(qapp, context):
    tab = DownloadTab(context)
    tab.concurrency.setValue(24)
    assert "is a lot" in tab.politeness_warning.text()
    tab.concurrency.setValue(5)
    assert tab.politeness_warning.text() == ""


# ---------------------------------------------------------------------------
# doctor tab
# ---------------------------------------------------------------------------


def test_doctor_tab_reports_the_wdw_anomalies(qapp, context):
    tab = DoctorTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")

    tab._run()
    drain(qapp)

    rows = tab.table.rowCount()
    assert rows > 0
    cells = [
        [tab.table.item(r, c).text() for c in range(tab.table.columnCount())]
        for r in range(rows)
    ]
    assert any(row[1] == "z19" and row[2] == "aspect" for row in cells)
    assert any(row[1] == "z12" and row[2] == "span" for row in cells)
    assert "not corrected" in tab.summary_label.text()


def test_doctor_tab_covers_every_park(qapp, context):
    tab = DoctorTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, None)       # "All parks"

    tab._run()
    drain(qapp)

    parks = {tab.table.item(r, 0).text() for r in range(tab.table.rowCount())}
    assert {"wdw", "dlr", "hkdl", "shdr", "dlp", "tdr"} <= parks


# ---------------------------------------------------------------------------
# source switching
# ---------------------------------------------------------------------------


def test_switching_source_mid_load_is_not_ignored(qapp, context, fixtures_dir):
    """A stale reply must not overwrite the newer source's results."""
    tab = DownloadTab(context)
    tab.reload_parks()          # first load, deliberately not awaited
    tab.reload_parks()          # user switches source immediately
    drain(qapp)

    ids = {tab.park_combo.itemData(i) for i in range(tab.park_combo.count())}
    assert "wdw" in ids
    assert None not in ids, "the 'Loading…' placeholder was left behind"


# ---------------------------------------------------------------------------
# packaging invariants
# ---------------------------------------------------------------------------


def test_self_test_flag_builds_a_window_and_exits():
    """`build-app.sh` relies on this to prove a bundle can actually start.

    Run in a subprocess: `main` creates its own QApplication, and a second one
    in this process is an error.
    """
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "tilearc_gui", "--self-test"],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "self-test ok" in result.stdout


def test_packaged_entry_point_avoids_relative_imports():
    """PyInstaller runs its entry script with no parent package.

    Pointing it at `tilearc_gui/__main__.py` makes `from .app import main` an
    illegal relative import -- and the same failure during analysis means Qt is
    silently left out of the bundle, so the app dies instantly on launch.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    launcher = (root / "packaging" / "launcher.py").read_text()
    assert "from tilearc_gui.app import main" in launcher
    # Check the code, not the docstring that explains why.
    code = [
        line for line in launcher.splitlines()
        if line.startswith(("import ", "from "))
    ]
    assert code and not any(line.startswith("from .") for line in code)

    spec = (root / "packaging" / "ParkTileArchiver.spec").read_text()
    assert 'ENTRY = os.path.join(HERE, "launcher.py")' in spec
    assert "__main__.py" not in spec
    # Paths must not be relative to the invoking directory.
    assert '"../src' not in spec


def test_spec_keeps_the_qt_modules_plugins_may_need():
    from pathlib import Path

    spec = (Path(__file__).resolve().parent.parent / "packaging" / "ParkTileArchiver.spec")
    text = spec.read_text()
    for module in ("QtSvg", "QtOpenGL", "QtNetwork", "QtDBus"):
        assert f'"PySide6.{module}"' not in text, f"{module} must not be excluded"


# ---------------------------------------------------------------------------
# measuring bounds from the server
# ---------------------------------------------------------------------------


def test_measure_button_reports_differences_and_offers_json(qapp, context, monkeypatch):
    """The GUI wiring around discovery; the search itself is tested elsewhere."""
    from PySide6.QtWidgets import QMessageBox

    from tilearc.config import TileBounds
    from tilearc.discover import ZoomMeasurement
    import tilearc_gui.doctor_tab as module

    tab = DoctorTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")

    fake = [
        ZoomMeasurement(11, TileBounds(555, 564, 851, 859), TileBounds(555, 564, 851, 859)),
        ZoomMeasurement(12, TileBounds(1118, 1125, 1706, 1715),
                        TileBounds(1114, 1125, 1706, 1715), requests=40),
    ]
    async def fake_discover(*args, **kwargs):
        return fake

    monkeypatch.setattr(module, "discover", fake_discover)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)

    shown: list[str] = []
    monkeypatch.setattr(module.DoctorTab, "_show_result", lambda self, text: shown.append(text))

    tab._measure()
    drain(qapp)

    assert shown, "no result was shown"
    text = shown[0]
    assert "1114-1125" in text
    assert "minX" in text
    assert '"12": { "minX": 1114' in text          # pasteable block
    assert "1 zoom(s) differ" in tab.summary_label.text()
    assert tab.measure_button.isEnabled()


def test_measure_button_says_nothing_to_do_when_the_config_is_right(
    qapp, context, monkeypatch
):
    from PySide6.QtWidgets import QMessageBox

    from tilearc.config import TileBounds
    from tilearc.discover import ZoomMeasurement
    import tilearc_gui.doctor_tab as module

    tab = DoctorTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "hkdl")

    same = TileBounds(13380, 13383, 7148, 7150)
    async def fake_discover(*args, **kwargs):
        return [ZoomMeasurement(14, same, same)]

    monkeypatch.setattr(module, "discover", fake_discover)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    monkeypatch.setattr(module.DoctorTab, "_show_result", lambda self, text: None)

    tab._measure()
    drain(qapp)
    assert "matches the server exactly" in tab.summary_label.text()


def test_measure_refuses_a_park_with_no_public_template(qapp, context, monkeypatch):
    """TDR cannot be probed -- it needs credentials and a proxy."""
    from PySide6.QtWidgets import QMessageBox

    import tilearc_gui.doctor_tab as module

    tab = DoctorTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "tdr")

    told: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "information", lambda parent, title, text, *a, **k: told.append(text)
    )
    called = []

    async def fake_discover(*args, **kwargs):
        called.append(1)
        return []

    monkeypatch.setattr(module, "discover", fake_discover)

    tab._measure()
    drain(qapp)

    assert called == [], "must not probe a credential-gated park"
    assert told and "no public tile template" in told[0]


def test_measure_asks_before_spending_requests(qapp, context, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    import tilearc_gui.doctor_tab as module

    tab = DoctorTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "hkdl")

    asked: list[str] = []

    def question(parent, title, text, *args, **kwargs):
        asked.append(text)
        return QMessageBox.Cancel

    monkeypatch.setattr(QMessageBox, "question", question)
    called = []

    async def fake_discover(*args, **kwargs):
        called.append(1)
        return []

    monkeypatch.setattr(module, "discover", fake_discover)

    tab._measure()
    drain(qapp)

    assert called == [], "cancelling must not send any requests"
    assert asked and "requests" in asked[0]


# ---------------------------------------------------------------------------
# the library format's two different paths
# ---------------------------------------------------------------------------


def _plan(*, park_id: str, version: str, supports_history: bool = True):
    from tilearc.config import ParkConfig, TileBounds, VersionEntry
    from tilearc.plan import JobPlan, ZoomPlan

    park = ParkConfig(
        park_id=park_id, label=park_id.upper(), tile_template="t",
        min_zoom=11, max_zoom=11, y_scheme="xyz",
        bounds_by_zoom={11: TileBounds(0, 1, 0, 1)},
        supports_history=supports_history,
    )
    return JobPlan(park=park, version=VersionEntry(code=version),
                   zooms=[ZoomPlan(11, TileBounds(0, 1, 0, 1))], modes=[])


def _select_format(tab, value):
    index = tab.format_combo.findData(value)
    assert index >= 0, f"no {value!r} in the format picker"
    tab.format_combo.setCurrentIndex(index)


def test_library_format_hands_the_writer_the_root_not_the_version_folder(qapp, context, tmp_path):
    """The writer appends {park}/{version} itself.

    Handing it the displayed path would bury the tiles under wdw/47/wdw/47 --
    the shape of mistake that only shows up once a download has been running
    for an hour.
    """
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    tab.destination = tmp_path
    _select_format(tab, "library")

    assert tab._job_output() == tmp_path
    assert tab._output_path() == tmp_path / "wdw" / "47"


def test_the_other_formats_are_unchanged_by_that(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    tab.destination = tmp_path

    _select_format(tab, "dir")
    assert tab._job_output() == tab._output_path() == tmp_path / "wdw_47"

    _select_format(tab, "zip")
    assert tab._job_output() == tab._output_path() == tmp_path / "wdw_47.zip"

    _select_format(tab, "mbtiles")
    assert tab._job_output() == tab._output_path() == tmp_path / "wdw_47.mbtiles"


# ---------------------------------------------------------------------------
# measured coverage
# ---------------------------------------------------------------------------


def test_the_app_finds_and_uses_a_coverage_file(qapp, context, tmp_path, monkeypatch):
    """Everything measured was reachable only from the CLI, which is not the
    thing being used. A DLR v52 download planned from declared bounds asked for
    380,800 tiles at z20 where 349,312 exist."""
    import json
    from pathlib import Path
    from tilearc_gui import download_tab as module

    coverage = tmp_path / "measured-coverage.json"
    coverage.write_text(json.dumps({"maps": {"dlr": {
        "measuredAgainst": {"version": "840388841", "label": "Jul '26 (Late)"},
        "zooms": {"20": {
            "box": {"minX": 180352, "maxX": 181247, "minY": 419328, "maxY": 419752},
            "tiles": 349312, "shape": "irregular",
            "runs": [[419328, 419711, 180352, 181247],
                     [419712, 419752, 180736, 180863]]}}}}}))

    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "dlr")
    drain(qapp)
    tab._set_coverage(coverage, enable=True)
    idx = tab.version_combo.findData("52")
    assert idx >= 0
    tab.version_combo.setCurrentIndex(idx)
    tab.min_zoom.setValue(20)
    tab.max_zoom.setValue(20)
    drain(qapp)

    assert tab.plan is not None
    assert tab.plan.total_tiles == 349_312, (
        f"planned {tab.plan.total_tiles:,}; the declared box is 380,800"
    )
    assert tab.plan.zooms[0].runs is not None

    # and turning it off goes back to the declared rectangle
    tab.use_coverage.setChecked(False)
    assert tab.plan.total_tiles != 349_312


def test_a_park_missing_from_the_coverage_file_says_so(qapp, context, tmp_path):
    import json
    coverage = tmp_path / "measured-coverage.json"
    coverage.write_text(json.dumps({"maps": {"dlr": {"zooms": {}}}}))

    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    tab._set_coverage(coverage, enable=True)
    drain(qapp)

    assert tab.plan is not None
    assert any(
        "has no measurements for wdw" in note for note in tab.plan.notes
    ), tab.plan.notes


# ---------------------------------------------------------------------------
# a park with no version history is filed by date
# ---------------------------------------------------------------------------


def test_a_park_without_versions_is_filed_under_the_date(qapp, context, tmp_path):
    """DLP has no selectable servers -- it is always 'current'.

    Filing every download of it under 'current' would have each one overwrite
    the last, which is the opposite of an archive. The path shown has to be the
    one the writer will actually use, or the two disagree silently.
    """
    from datetime import datetime, timezone

    tab = DownloadTab(context)
    tab.plan = _plan(park_id="dlp", version="current", supports_history=False)
    tab.destination = tmp_path
    _select_format(tab, "library")

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert tab._job_output() == tmp_path
    assert tab._output_path() == tmp_path / "dlp" / today


# ---------------------------------------------------------------------------
# re-hosted versions
# ---------------------------------------------------------------------------


def test_a_rehosted_version_is_flagged_in_the_estimate(qapp, context):
    """jan2026 is a copy of DLP already downloaded and re-hosted.

    The CLI refuses it outright. The app said nothing at all, so the one park
    that must not be archived from its listed URL was the easiest to archive.
    """
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "dlp")
    drain(qapp)

    select(tab.version_combo, "jan2026")
    assert "not" in tab.estimate_label.text()
    assert "copies a copy" in tab.estimate_label.text()

    select(tab.version_combo, "current")
    assert "copies a copy" not in tab.estimate_label.text()


def test_starting_a_rehosted_version_asks_first(qapp, context, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "dlp")
    drain(qapp)
    select(tab.version_combo, "jan2026")
    tab.destination = tmp_path

    asked = []
    monkeypatch.setattr(
        QMessageBox, "warning",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Cancel)[1],
    )
    tab._start()
    drain(qapp)

    assert asked, "a re-hosted version must not start silently"
    assert "pub-" in asked[0] or "not the park's own" in asked[0]
    assert tab._thread is None, "cancelling must not start the job"


def test_a_normal_version_is_not_asked_about(qapp, context):
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    assert tab._confirm_rehosted() is True


# ---------------------------------------------------------------------------
# resume state left behind by a different job
# ---------------------------------------------------------------------------


def _request_for(tab, tmp_path):
    from tilearc.downloader import DownloadOptions
    from tilearc.job import JobRequest
    from tilearc.urls import TileSource

    return JobRequest(
        plan=tab.plan,
        sources={"": TileSource("test", "https://example.test/{z}/{x}/{y}.jpg")},
        fmt="library",
        output=tmp_path,
        options=DownloadOptions(),
    )


def test_state_from_another_job_offers_to_start_over(qapp, context, monkeypatch, tmp_path):
    """The error told the user to pass --restart, which the app cannot do.

    So the job simply failed, every time, with an instruction for a program
    they do not run.
    """
    from PySide6.QtWidgets import QMessageBox
    from tilearc.state import JobState

    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    request = _request_for(tab, tmp_path)

    state = JobState(request.resolved_state_path())
    state.bind_job("a-different-job", {"park": "dlr"})
    state.close()

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    assert tab._settle_state(request) is True
    assert request.restart is True


def test_declining_to_start_over_does_not_start(qapp, context, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox
    from tilearc.state import JobState

    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    request = _request_for(tab, tmp_path)

    state = JobState(request.resolved_state_path())
    state.bind_job("a-different-job", {"park": "dlr"})
    state.close()

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Cancel)
    assert tab._settle_state(request) is False
    assert request.restart is False


def test_resuming_the_same_job_asks_nothing(qapp, context, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox
    from tilearc.state import JobState

    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    request = _request_for(tab, tmp_path)

    state = JobState(request.resolved_state_path())
    state.bind_job(tab.plan.fingerprint(), {"park": "wdw"})
    state.close()

    def refuse(*args, **kwargs):
        raise AssertionError("resuming its own work must not ask anything")

    monkeypatch.setattr(QMessageBox, "question", refuse)
    assert tab._settle_state(request) is True
    assert request.restart is False


def test_a_fresh_job_asks_nothing(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    request = _request_for(tab, tmp_path)
    assert not request.resolved_state_path().is_file()
    assert tab._settle_state(request) is True


# ---------------------------------------------------------------------------
# the Library tab
# ---------------------------------------------------------------------------


def _library(root):
    """Two versions of one park, the second changing one tile of two."""
    from tilearc.config import ParkConfig, TileBounds, VersionEntry
    from tilearc.library import LibraryWriter
    from tilearc.plan import JobPlan, ZoomPlan

    park = ParkConfig(
        park_id="wdw", label="WDW", tile_template="https://cdn/{z}/{x}/{y}.jpg",
        min_zoom=11, max_zoom=11, y_scheme="xyz",
        bounds_by_zoom={11: TileBounds(0, 1, 0, 1)},
    )

    def archive(version, tiles, complete=True, label=None):
        plan = JobPlan(park=park, version=VersionEntry(code=version, label=label),
                       zooms=[ZoomPlan(11, TileBounds(0, 1, 0, 1))], modes=[])
        writer = LibraryWriter(root, plan)
        writer.open()
        for (z, x, y), data in tiles.items():
            writer.write_tile(z, x, y, "", data)
        writer.finalize({"park": {"id": "wdw"}}, complete=complete)
        writer.catalogue.close()

    # The labels are what the viewer really calls these two servers, and the
    # only record of when their maps are from.
    archive("47", {(11, 0, 0): b"aaaa", (11, 0, 1): b"bbbb"}, label="May '17")
    archive("105", {(11, 0, 0): b"aaaa", (11, 0, 1): b"CHANGED"},
            complete=False, label="Jun '18")


def test_library_tab_lists_what_the_archive_holds(qapp, tmp_path):
    _library(tmp_path)
    tab = _library_tab(qapp, tmp_path)

    assert tab.table.rowCount() == 2
    rows = {
        tab.table.item(r, 1).text(): [
            tab.table.item(r, c).text() for c in range(tab.table.columnCount())
        ]
        for r in range(tab.table.rowCount())
    }
    assert rows["47"][0] == "wdw"
    assert rows["47"][3] == "2" and rows["47"][4] == "2"   # both stored here
    assert rows["105"][3] == "2" and rows["105"][4] == "1"  # one reused
    assert rows["105"][5] == "1"
    assert rows["47"][7] == "yes"
    assert rows["105"][7] == "unfinished"
    assert "saves" in tab.summary.text()


def test_library_tab_finds_the_version_that_actually_stores_a_tile(qapp, tmp_path):
    """The question no amount of looking at the folders can answer.

    wdw/105/11/0/0.jpg does not exist -- it did not change -- but version 105
    does have that tile, and it is in 47.
    """
    _library(tmp_path)
    assert not (tmp_path / "wdw" / "105" / "11" / "0" / "0.jpg").exists()

    tab = _library_tab(qapp, tmp_path)
    tab.q_park.setText("wdw")
    tab.q_version.setText("105")
    tab.q_z.setText("11")
    tab.q_x.setText("0")
    tab.q_y.setText("0")
    tab._resolve()

    assert "wdw/47/11/0/0.jpg" in tab.found.text().replace("\\", "/")
    assert "stored under version 47" in tab.found.text()


def test_library_tab_says_when_a_tile_is_simply_not_there(qapp, tmp_path):
    _library(tmp_path)
    tab = _library_tab(qapp, tmp_path)
    for box, value in ((tab.q_park, "wdw"), (tab.q_version, "105"),
                       (tab.q_z, "11"), (tab.q_x, "9"), (tab.q_y, "9")):
        box.setText(value)
    tab._resolve()
    assert "not in this library" in tab.found.text()


def test_library_tab_does_not_create_a_catalogue_in_a_stray_folder(qapp, tmp_path):
    """Opening a Catalogue makes one, so a wrong folder would gain a database."""
    from tilearc.library import CATALOGUE_NAME
    tab = _library_tab(qapp, tmp_path)
    assert "No catalogue here" in tab.summary.text()
    assert tab.table.rowCount() == 0

    for box, value in ((tab.q_park, "wdw"), (tab.q_version, "47"),
                       (tab.q_z, "11"), (tab.q_x, "0"), (tab.q_y, "0")):
        box.setText(value)
    tab._resolve()

    assert "No catalogue" in tab.found.text()
    assert not (tmp_path / CATALOGUE_NAME).exists()


def test_library_tab_rejects_coordinates_that_are_not_numbers(qapp, tmp_path):
    _library(tmp_path)
    tab = _library_tab(qapp, tmp_path)
    for box, value in ((tab.q_park, "wdw"), (tab.q_version, "47"),
                       (tab.q_z, "eleven"), (tab.q_x, "0"), (tab.q_y, "0")):
        box.setText(value)
    tab._resolve()
    assert "whole numbers" in tab.found.text()


def test_the_window_has_a_library_tab_wired_to_the_download(
    qapp, context, monkeypatch, tmp_path
):
    from tilearc_gui.main_window import MainWindow

    window = MainWindow()
    drain(qapp)
    titles = [window.tabs.tabText(i) for i in range(window.tabs.count())]
    assert "Library" in titles

    reloaded = []
    monkeypatch.setattr(window.library_tab, "reload", lambda: reloaded.append(1))
    window.download_tab.library_written.emit(str(tmp_path))
    assert window.library.root == tmp_path, "the one shared library moves"
    assert reloaded, "and the tab re-reads it"


# ---------------------------------------------------------------------------
# choosing a folder without the system's folder panel
# ---------------------------------------------------------------------------


def _drop(widget, path):
    """Deliver a real drag of `path` onto `widget`."""
    from PySide6.QtCore import QMimeData, QPointF, QUrl, Qt
    from PySide6.QtGui import QDragEnterEvent, QDropEvent

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    enter = QDragEnterEvent(
        QPointF(1, 1).toPoint(), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
    )
    widget.dragEnterEvent(enter)
    drop = QDropEvent(
        QPointF(1, 1), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
    )
    widget.dropEvent(drop)
    return enter, drop


def test_qt_dialogs_can_be_asked_for(monkeypatch):
    """macOS draws its panel in another process, which can wedge.

    Qt's own dialog is drawn here and cannot hang on a service it never
    contacts, so there has to be a way to ask for it.
    """
    from PySide6.QtWidgets import QFileDialog
    from tilearc_gui import pickers

    monkeypatch.delenv(pickers.ENV_QT_DIALOGS, raising=False)
    assert pickers.prefers_qt_dialogs() is False
    assert pickers._options() == QFileDialog.Option(0)

    for off in ("0", "no", "false", ""):
        monkeypatch.setenv(pickers.ENV_QT_DIALOGS, off)
        assert pickers.prefers_qt_dialogs() is False

    monkeypatch.setenv(pickers.ENV_QT_DIALOGS, "1")
    assert pickers.prefers_qt_dialogs() is True
    assert pickers._options() == QFileDialog.Option.DontUseNativeDialog


def test_a_dropped_file_means_the_folder_holding_it(qapp, tmp_path):
    from PySide6.QtCore import QMimeData, QUrl
    from tilearc_gui.pickers import dropped_directory

    tile = tmp_path / "851.jpg"
    tile.write_bytes(b"x")

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(tile))])
    assert dropped_directory(mime) == tmp_path

    mime.setUrls([QUrl.fromLocalFile(str(tmp_path))])
    assert dropped_directory(mime) == tmp_path

    assert dropped_directory(QMimeData()) is None


def test_a_destination_can_be_typed_instead_of_browsed(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    _select_format(tab, "library")

    tab.destination_edit.setText(str(tmp_path))
    tab.destination_edit.editingFinished.emit()

    assert tab.destination == tmp_path
    assert tab._job_output() == tmp_path
    assert str(tmp_path / "wdw" / "47") in tab.destination_label.text()


def test_a_typed_folder_that_is_not_there_says_so(qapp, context, tmp_path):
    """Silently creating a tree at a mistyped path is the worse failure."""
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    _select_format(tab, "library")

    tab.destination_edit.setText(str(tmp_path / "tpyo"))
    tab.destination_edit.editingFinished.emit()

    assert "does not exist yet" in tab.destination_label.text()


def test_clearing_the_typed_folder_disables_download(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    tab.destination_edit.setText(str(tmp_path))
    tab.destination_edit.editingFinished.emit()
    assert tab.download_button.isEnabled()

    tab.destination_edit.setText("")
    tab.destination_edit.editingFinished.emit()
    assert tab.destination is None
    assert not tab.download_button.isEnabled()


def test_a_folder_dropped_on_the_download_tab_becomes_the_destination(
    qapp, context, tmp_path
):
    tab = DownloadTab(context)
    tab.plan = _plan(park_id="wdw", version="47")
    enter, drop = _drop(tab, tmp_path)

    assert enter.isAccepted() and drop.isAccepted()
    assert tab.destination == tmp_path
    assert tab.destination_edit.text() == str(tmp_path)


def test_a_folder_dropped_on_the_library_tab_opens_it(qapp, tmp_path):
    _library(tmp_path)
    tab = _library_tab(qapp)
    _drop(tab, tmp_path)
    drain(qapp)

    assert tab.root == tmp_path
    assert tab.table.rowCount() == 2


def test_choosing_the_library_once_points_every_tab_at_it(qapp, context, tmp_path):
    """The whole point of the shared source: one choice, not three."""
    from tilearc_gui.library_source import LibrarySource
    from tilearc_gui.library_tab import LibraryTab
    from tilearc_gui.preview_tab import PreviewTab

    _library(tmp_path)
    shared = LibrarySource()
    download = DownloadTab(context, shared)
    library = LibraryTab(shared)
    preview = PreviewTab(shared)

    # Typed into the one place it is still typed: the download destination.
    download.destination_edit.setText(str(tmp_path))
    download.destination_edit.editingFinished.emit()
    drain(qapp)

    assert shared.root == tmp_path
    assert library.root == tmp_path
    assert preview.root == tmp_path
    assert library.table.rowCount() == 2
    assert preview.park_combo.currentText() == "wdw"


def test_the_library_is_remembered_next_launch(qapp, tmp_path):
    """Chosen once means once, not once per launch."""
    from tilearc_gui.library_source import LibrarySource

    _library(tmp_path)
    LibrarySource().set_root(tmp_path)

    fresh = LibrarySource()
    assert fresh.root is None
    fresh.restore()
    assert fresh.root == tmp_path


def test_a_library_that_has_gone_away_is_not_restored(qapp, tmp_path):
    """An external drive left at home must not leave the app stuck."""
    from tilearc_gui.library_source import LibrarySource

    LibrarySource().set_root(tmp_path / "not-here")
    fresh = LibrarySource()
    fresh.restore()
    assert fresh.root is None


def test_the_pickers_are_the_only_route_to_a_file_dialog(qapp):
    """A call site that reaches past pickers.py keeps the old hang."""
    import pathlib

    import tilearc_gui

    gui = pathlib.Path(tilearc_gui.__file__).parent
    offenders = [
        path.name
        for path in gui.glob("*.py")
        if path.name != "pickers.py" and "QFileDialog" in path.read_text()
    ]
    assert offenders == []


# ---------------------------------------------------------------------------
# the coverage file has to survive being packaged
# ---------------------------------------------------------------------------


def test_the_bundle_carries_the_coverage_file():
    """A packaged app has no repo above it to find the file in.

    Without it in `datas` the built app plans every download from the declared
    bounds -- the exact failure the measurements were taken to prevent, and
    invisible unless you count the tiles.
    """
    from pathlib import Path

    spec = Path(__file__).resolve().parent.parent / "packaging" / "ParkTileArchiver.spec"
    text = spec.read_text()
    assert "measured-coverage.json" in text
    assert '(COVERAGE, "tools")' in text, "must land at tools/ inside the bundle"


def test_the_app_looks_inside_the_bundle_for_it(qapp, context, monkeypatch, tmp_path):
    """PyInstaller unpacks to sys._MEIPASS, which is where the spec puts it."""
    import json

    bundled = tmp_path / "tools"
    bundled.mkdir()
    (bundled / "measured-coverage.json").write_text(json.dumps({"maps": {}}))
    monkeypatch.setattr("sys._MEIPASS", str(tmp_path), raising=False)

    tab = DownloadTab(context)
    assert tab.coverage_path == bundled / "measured-coverage.json"


def test_no_coverage_file_is_said_out_loud(qapp, context, monkeypatch):
    """Falling back to declared bounds silently is how the DLR run lost 31,684."""
    from tilearc_gui import download_tab as module

    monkeypatch.setattr(module.Path, "is_file", lambda self: False)
    tab = DownloadTab(context)
    monkeypatch.undo()

    assert tab.coverage_path is None
    assert not tab.use_coverage.isEnabled()
    assert "none found" in tab.coverage_label.text()

    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    assert any(
        "no measured-coverage file was found" in note for note in tab.plan.notes
    ), tab.plan.notes


def test_switching_coverage_off_says_so_too(qapp, context):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    # "extends past its declared bounds" is a coverage note, not a fallback.
    assert not any("planning from the declared" in n for n in tab.plan.notes)

    tab.use_coverage.setChecked(False)
    assert any("switched off" in note for note in tab.plan.notes), tab.plan.notes


def test_pointing_at_another_file_replans_without_the_tick_changing(qapp, context, tmp_path):
    """Same tick, different file: nothing is emitted, so nothing rebuilt."""
    import json

    other = tmp_path / "measured-coverage.json"
    other.write_text(json.dumps({"maps": {"wdw": {"zooms": {
        "11": {"box": {"minX": 0, "maxX": 1, "minY": 0, "maxY": 1}, "tiles": 4}}}}}))

    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    tab.min_zoom.setValue(11)
    tab.max_zoom.setValue(11)
    assert tab.use_coverage.isChecked()
    assert tab.plan.total_tiles == 90

    tab._set_coverage(other, enable=True)
    assert tab.use_coverage.isChecked()
    assert tab.plan.total_tiles == 4


# ---------------------------------------------------------------------------
# a footprint measured on one version, used on another
# ---------------------------------------------------------------------------


def _coverage_measured_against(tmp_path, version, label="Jul '26 (Late)"):
    import json

    path = tmp_path / "measured-coverage.json"
    path.write_text(json.dumps({"maps": {"wdw": {
        "measuredAgainst": {"version": version, "label": label},
        "zooms": {"11": {
            "box": {"minX": 555, "maxX": 564, "minY": 851, "maxY": 859},
            "tiles": 90}}}}}))
    return path


def test_a_footprint_from_another_version_is_flagged_in_amber(qapp, context, tmp_path):
    """Grey is how a 575,490-tile job started against the wrong footprint."""
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    tab._set_coverage(_coverage_measured_against(tmp_path, "900014458"), enable=True)
    select(tab.version_combo, "47")
    drain(qapp)

    assert tab.measured_against == {
        "version": "900014458", "label": "Jul '26 (Late)"
    }
    text = tab.estimate_label.text()
    assert "measured against version 900014458" in text
    mismatch = [line for line in text.split("<br>") if "measured against" in line]
    assert mismatch and "#b36b00" in mismatch[0], "must not be grey"


def test_the_same_version_is_not_flagged(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    tab._set_coverage(_coverage_measured_against(tmp_path, "47"), enable=True)
    select(tab.version_combo, "47")
    drain(qapp)

    assert tab.measured_against is None
    assert tab._confirm_coverage_version() is True


def test_starting_against_another_versions_footprint_asks_first(
    qapp, context, tmp_path, monkeypatch
):
    from PySide6.QtWidgets import QMessageBox

    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    tab._set_coverage(_coverage_measured_against(tmp_path, "900014458"), enable=True)
    select(tab.version_combo, "47")
    drain(qapp)
    tab.destination = tmp_path

    asked = []
    monkeypatch.setattr(
        QMessageBox, "warning",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Cancel)[1],
    )
    tab._start()
    drain(qapp)

    assert asked, "the mismatch must stop the job, not colour a label"
    assert "900014458" in asked[0] and "no imagery" in asked[0]
    assert tab._thread is None


def test_switching_coverage_off_clears_the_mismatch(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    tab._set_coverage(_coverage_measured_against(tmp_path, "900014458"), enable=True)
    select(tab.version_combo, "47")
    drain(qapp)
    assert tab.measured_against is not None

    tab.use_coverage.setChecked(False)
    assert tab.measured_against is None, "no coverage in use, nothing to mismatch"


# ---------------------------------------------------------------------------
# dating the versions, so ninety of them read as a chronology
# ---------------------------------------------------------------------------


def test_the_library_dates_each_version_from_its_label(qapp, tmp_path):
    """The codes are not ordered; 47 and 105 are May '17 and Jun '18."""
    _library(tmp_path)
    tab = _library_tab(qapp, tmp_path)

    dates = {
        tab.table.item(r, 1).text(): tab.table.item(r, 2).text()
        for r in range(tab.table.rowCount())
    }
    # The server's own wording, because a month can hold two or three maps
    # and Early/Mid/Late is the only thing that separates them.
    assert dates == {"47": "May \'17", "105": "Jun \'18"}
    # ...still ordered by the date parsed out of that text.
    assert [tab.table.item(r, 1).text() for r in range(2)] == ["47", "105"]


def test_the_library_opens_sorted_oldest_first(qapp, tmp_path):
    _library(tmp_path)
    tab = _library_tab(qapp, tmp_path)

    order = [tab.table.item(r, 1).text() for r in range(tab.table.rowCount())]
    assert order == ["47", "105"], "by code alone 105 would come first"


def test_clicking_a_column_sorts_by_what_it_means(qapp, tmp_path):
    """As text "1,000" sorts before "999", which would make the counts lie."""
    from PySide6.QtCore import Qt
    _library(tmp_path)
    tab = _library_tab(qapp, tmp_path)
    assert tab.table.isSortingEnabled()

    # Reverse the date order and back again; the rows must follow.
    tab.table.sortItems(2, Qt.DescendingOrder)
    assert [tab.table.item(r, 1).text() for r in range(2)] == ["105", "47"]
    tab.table.sortItems(2, Qt.AscendingOrder)
    assert [tab.table.item(r, 1).text() for r in range(2)] == ["47", "105"]


def test_a_version_number_sorts_as_a_number(qapp, tmp_path):
    from tilearc_gui.library_tab import _Cell

    cells = [_Cell("999", 999), _Cell("1,000", 1000)]
    assert cells[0] < cells[1], "1,000 must not sort below 999"
    assert sorted(cells)[0].text() == "999"


def test_an_undated_version_says_so_rather_than_guessing(qapp, tmp_path):
    """Hong Kong lists nine servers labelled only "Unknown N"."""
    from tilearc.config import ParkConfig, TileBounds, VersionEntry
    from tilearc.library import LibraryWriter
    from tilearc.plan import JobPlan, ZoomPlan

    park = ParkConfig(
        park_id="hkdl", label="HKDL", tile_template="https://cdn/{z}/{x}/{y}.jpg",
        min_zoom=11, max_zoom=11, y_scheme="xyz",
        bounds_by_zoom={11: TileBounds(0, 1, 0, 1)},
    )
    plan = JobPlan(park=park, version=VersionEntry(code="19", label="Unknown 1"),
                   zooms=[ZoomPlan(11, TileBounds(0, 1, 0, 1))], modes=[])
    writer = LibraryWriter(tmp_path, plan)
    writer.open()
    writer.write_tile(11, 0, 0, "", b"aaaa")
    writer.finalize({"park": {"id": "hkdl"}}, complete=True)
    writer.catalogue.close()

    tab = _library_tab(qapp, tmp_path)
    assert tab.table.item(0, 2).text() == "Unknown 1", "show what the server says"
    tip = tab.table.item(0, 2).toolTip()
    assert "when this map is from" in tip
    assert "Unknown 1" in tip, "say which label was read, not just that it failed"


# ---------------------------------------------------------------------------
# the initial copy: every version in one run
# ---------------------------------------------------------------------------


def _chain_ready(qapp, context, tmp_path, park="wdw"):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, park)
    drain(qapp)
    tab._set_destination(tmp_path)
    return tab


def test_the_chain_button_needs_a_folder_and_a_park(qapp, context, tmp_path):
    tab = DownloadTab(context)
    assert not tab.chain_button.isEnabled()

    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    assert not tab.chain_button.isEnabled(), "no folder yet"

    tab._set_destination(tmp_path)
    assert tab.chain_button.isEnabled()


def test_a_chain_covers_every_version_oldest_first(qapp, context, tmp_path):
    """Hong Kong's oldest nine are labelled "Unknown N", so a date sort would
    file the start of its history after the end of it."""
    tab = _chain_ready(qapp, context, tmp_path, park="hkdl")
    plan = tab._chain_plan()

    listed = [tab._all_versions[i].code for i in range(len(tab._all_versions))]
    assert [v.code for v in plan.versions] == listed
    assert plan.versions[0].code == "19"


def test_a_chain_multiplies_out_to_the_same_requests(qapp, context, tmp_path):
    tab = _chain_ready(qapp, context, tmp_path)
    tab.min_zoom.setValue(11)
    tab.max_zoom.setValue(12)
    drain(qapp)

    plan = tab._chain_plan()
    assert plan.tiles_per_version == tab.plan.total_tiles
    assert plan.total_requests == plan.tiles_per_version * len(plan.versions)


def test_the_chain_says_how_big_it_is_before_starting(qapp, context, tmp_path, monkeypatch):
    """53 million requests should not begin because someone clicked a button."""
    from PySide6.QtWidgets import QMessageBox

    tab = _chain_ready(qapp, context, tmp_path)
    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Cancel)[1],
    )
    tab._start_chain()
    drain(qapp)

    assert asked, "a month-long job must be confirmed"
    text = asked[0]
    assert "requests" in text
    assert "not fewer requests" in text, "say plainly that it saves no fetching"
    assert "Stopping half way" in text
    assert tab._thread is None, "cancelling must not start it"


def test_a_chain_builds_a_source_for_every_version(qapp, context, tmp_path):
    tab = _chain_ready(qapp, context, tmp_path)
    plan = tab._chain_plan()
    sources = tab._build_chain_sources(plan)

    assert len(sources) == len(plan.versions)
    for entry in plan.versions:
        source = sources[("", entry.code)]
        assert entry.code in source.template, f"{entry.code} not in its own URL"


def test_a_tdr_chain_builds_one_source_per_version_and_mode(qapp, context, tmp_path):
    tab = _chain_ready(qapp, context, tmp_path, park="tdr")
    select(tab.tdr_mode, "both")
    drain(qapp)

    plan = tab._chain_plan()
    sources = tab._build_chain_sources(plan)
    assert set(plan.modes) == {"daytime", "nighttime"}
    assert len(sources) == len(plan.versions) * 2
    assert all((mode, plan.versions[0].code) in sources for mode in plan.modes)


def test_a_chain_built_by_the_tab_runs_end_to_end(qapp, context, tmp_path):
    """The tab's plan and sources, through the real chain, onto disk.

    The engine and the button are tested apart; this is the join between them.
    """
    import asyncio
    from contextlib import contextmanager

    import httpx
    from tilearc.chain import ChainRequest, run_chain
    from tilearc.downloader import DownloadOptions
    from tilearc.library import Catalogue
    from tilearc.progress import Progress

    tab = _chain_ready(qapp, context, tmp_path)
    tab.min_zoom.setValue(11)
    tab.max_zoom.setValue(11)
    drain(qapp)
    plan = tab._chain_plan()
    # Keep it small: the first three versions of one zoom.
    plan.versions = plan.versions[:3]

    bodies = {}

    def handle(request: httpx.Request) -> httpx.Response:
        # Every version serves the same bytes but the newest, which differs.
        code = [p for p in request.url.path.split("/") if p][-4]
        bodies.setdefault(code, 0)
        bodies[code] += 1
        content = b"NEWER" if code == plan.versions[-1].code else b"same!"
        return httpx.Response(200, content=content)

    @contextmanager
    def faked():
        import tilearc.downloader as module
        transport = httpx.MockTransport(handle)
        real = module.httpx.AsyncClient

        class Patched(real):
            def __init__(self, **kw):
                kw.pop("limits", None)
                kw["transport"] = transport
                super().__init__(**kw)

        module.httpx.AsyncClient = Patched
        try:
            yield
        finally:
            module.httpx.AsyncClient = real

    request = ChainRequest(
        plan=plan,
        sources=tab._build_chain_sources(plan),
        root=tmp_path,
        options=DownloadOptions(concurrency=2, rps=0, retries=1, backoff_base=0.001),
    )
    with faked():
        outcome = asyncio.run(run_chain(request, Progress(plan.total_requests, enabled=False)))

    assert outcome.complete
    assert outcome.result.fetched == plan.total_requests

    catalogue = Catalogue(tmp_path)
    try:
        held = {row["version"] for row in catalogue.versions("wdw")}
        stored = catalogue.stats()
    finally:
        catalogue.close()

    assert held == {v.code for v in plan.versions}
    by_version = {row["version"]: row for row in stored}
    oldest, newest = plan.versions[0].code, plan.versions[-1].code
    assert by_version[oldest]["stored"] == by_version[oldest]["tiles"]
    assert by_version[plan.versions[1].code]["stored"] == 0, "unchanged, all shared"
    assert by_version[newest]["stored"] == by_version[newest]["tiles"], "all changed"


def test_a_stopped_chain_says_why(qapp, context, tmp_path):
    """"Stopped." on its own is the silent failure this archive keeps hitting.

    The chain's own finish handler dropped outcome.error, so a job halted by
    the circuit breaker reported only that it had halted.
    """
    from types import SimpleNamespace

    from tilearc.errors import TilearcError

    tab = _chain_ready(qapp, context, tmp_path)
    outcome = SimpleNamespace(
        stopped_early=True,
        error=TilearcError("25 tile positions in a row were absent from all "
                           "67 versions. Open this: https://cdn.test/1/2/3.jpg"),
        coordinates_done=0,
        result=SimpleNamespace(fetched=0, missing=219, failed=0,
                               unchanged=0, unchanged_bytes=0),
        manifest={"bytesSavedBySharing": 0},
        root=tmp_path,
    )
    tab._on_chain_finished(outcome)

    log = tab.log.toPlainText()
    assert "absent from all 67 versions" in log, log
    assert "https://cdn.test/1/2/3.jpg" in log, "the URL to check must survive"


# ---------------------------------------------------------------------------
# archiving a version whose predecessors are missing
# ---------------------------------------------------------------------------


def _gap_tab(qapp, context, tmp_path, version):
    """A library holding wdw 47 and 105, set up to archive `version`."""
    _library(tmp_path)
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    _select_format(tab, "library")
    tab._set_destination(tmp_path)
    select(tab.version_combo, version)
    drain(qapp)
    return tab


def test_the_next_version_in_sequence_is_not_a_gap(qapp, context, tmp_path):
    """47 and 105 are archived; 106 is the one that follows them."""
    tab = _gap_tab(qapp, context, tmp_path, "106")
    assert tab._archived_versions() == {"47", "105"}
    assert tab._confirm_no_gap() is True


def test_the_oldest_version_is_never_a_gap(qapp, context, tmp_path):
    tab = _gap_tab(qapp, context, tmp_path, "47")
    assert tab._confirm_no_gap() is True


def test_skipping_versions_asks_first_and_names_the_one_before(
    qapp, context, tmp_path, monkeypatch
):
    """The library diffs against what it holds, so a gap changes the meaning."""
    from PySide6.QtWidgets import QMessageBox

    tab = _gap_tab(qapp, context, tmp_path, "108")
    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Cancel)[1],
    )
    assert tab._confirm_no_gap() is False

    assert asked, "a gap must be raised before the job, not after"
    text = asked[0]
    assert "107" in text, "name the version published just before this one"
    assert "just before" in text


def test_a_gap_cancelled_does_not_start_the_job(qapp, context, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    tab = _gap_tab(qapp, context, tmp_path, "108")
    # _start walks every pre-flight check; stub them all or the first one that
    # really opens blocks the test for ever.
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Cancel)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.Yes)
    tab._start()
    drain(qapp)
    assert tab._thread is None


def test_an_empty_library_counts_every_earlier_version_as_missing(
    qapp, context, tmp_path, monkeypatch
):
    from PySide6.QtWidgets import QMessageBox

    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    _select_format(tab, "library")
    tab._set_destination(tmp_path)          # nothing archived here at all
    select(tab.version_combo, "106")
    drain(qapp)

    assert tab._archived_versions() == set()
    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Cancel)[1],
    )
    assert tab._confirm_no_gap() is False
    assert "105" in asked[0]


def test_the_other_formats_have_no_history_to_gap(qapp, context, tmp_path):
    """Only a library diffs against earlier versions, so only it can gap."""
    tab = _gap_tab(qapp, context, tmp_path, "108")
    for fmt in ("dir", "zip", "mbtiles"):
        _select_format(tab, fmt)
        assert tab._archived_versions() is None
        assert tab._confirm_no_gap() is True


# ---------------------------------------------------------------------------
# the Preview tab: looking at the archive
# ---------------------------------------------------------------------------


def _tile_bytes(colour: str) -> bytes:
    """A real 256x256 JPEG, so the whole read-decode-draw path is exercised."""
    from PySide6.QtCore import QBuffer, QByteArray
    from PySide6.QtGui import QColor, QImage

    image = QImage(256, 256, QImage.Format_RGB32)
    image.fill(QColor(colour))
    # The QByteArray has to outlive the QBuffer that writes into it; a
    # temporary here is collected underneath Qt and takes the process with it.
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QBuffer.WriteOnly)
    image.save(buffer, "JPEG", 100)
    buffer.close()
    return bytes(data)


def _picture_library(root, versions=("47", "105")):
    """A 3x2 map at z11, red in the first version and blue in the second."""
    from tilearc.config import ParkConfig, TileBounds, VersionEntry
    from tilearc.library import LibraryWriter
    from tilearc.plan import JobPlan, ZoomPlan

    park = ParkConfig(
        park_id="wdw", label="WDW", tile_template="https://cdn/{z}/{x}/{y}.jpg",
        min_zoom=11, max_zoom=11, y_scheme="xyz",
        bounds_by_zoom={11: TileBounds(0, 2, 0, 1)},
    )
    colours = {"47": "#ff0000", "105": "#0000ff"}
    labels = {"47": "May '17", "105": "Jun '18"}
    for version in versions:
        plan = JobPlan(park=park,
                       version=VersionEntry(code=version, label=labels[version]),
                       zooms=[ZoomPlan(11, TileBounds(0, 2, 0, 1))], modes=[])
        writer = LibraryWriter(root, plan)
        writer.open()
        for x in range(3):
            for y in range(2):
                # (0,0) never changes, so in 105 it still lives in 47's folder.
                shade = "47" if (x, y) == (0, 0) else version
                writer.write_tile(11, x, y, "", _tile_bytes(colours[shade]))
        writer.finalize({"park": {"id": "wdw"}}, complete=True)
        writer.catalogue.close()


def test_the_preview_finds_the_parks_versions_and_zooms(qapp, tmp_path):
    _picture_library(tmp_path)
    tab = _preview_tab(tmp_path)

    assert [tab.park_combo.itemText(i) for i in range(tab.park_combo.count())] == ["wdw"]
    versions = [tab.version_combo.itemText(i) for i in range(tab.version_combo.count())]
    assert versions == ["47", "105"]
    assert tab.version_combo.currentText() == "105", "open on the newest"
    assert [tab.zoom_combo.itemData(i) for i in range(tab.zoom_combo.count())] == [11]
    assert tab.canvas.extent == (0, 2, 0, 1)
    assert "6 tiles over 3 x 2" in tab.status.text()


def test_the_preview_draws_the_archived_tiles(qapp, tmp_path):
    """Reads the JPEGs off disk and paints them; the pixels prove the path."""
    from PySide6.QtGui import QPixmap
    _picture_library(tmp_path)
    tab = _shown(qapp, _preview_tab(tmp_path))
    canvas = tab.canvas

    shot = QPixmap(canvas.viewport().size())
    canvas.viewport().render(shot)
    image = shot.toImage()

    # Sample the middle of each tile as the canvas itself lays them out: a map
    # narrower than the window is centred, so a fixed pixel is not a tile.
    ox, oy = canvas._origin()
    span = int(canvas._span())

    def middle_of(tx, ty):
        return image.pixelColor(ox + tx * span + span // 2,
                                oy + ty * span + span // 2)

    # The picture of version 105 is composed from two folders at once: the
    # tile that changed is 105's own blue, and the one that never changed is
    # still the red file sitting in 47's folder. Drawing both is the point.
    changed = middle_of(1, 0)
    assert changed.blue() > 200 and changed.red() < 60, changed.name()
    unchanged = middle_of(0, 0)
    assert unchanged.red() > 200 and unchanged.blue() < 60, unchanged.name()


def test_the_preview_shows_a_version_its_unchanged_tiles_too(qapp, tmp_path):
    """wdw/105/11/0/0.jpg does not exist; 105 still has that tile."""
    _picture_library(tmp_path)
    assert not (tmp_path / "wdw" / "105" / "11" / "0" / "0.jpg").exists()

    tab = _preview_tab(tmp_path)
    assert tab.version_combo.currentText() == "105"

    where = tab.canvas.describe(0, 0)
    assert "stored in version 47" in where, where
    assert tab.canvas.describe(1, 0).endswith("11/1/0"), "changed, so it is 105's own"


def test_the_preview_says_when_a_tile_is_not_in_this_version(qapp, tmp_path):
    _picture_library(tmp_path)
    tab = _preview_tab(tmp_path)
    assert "not in this version" in tab.canvas.describe(9, 9)


def test_the_preview_only_asks_for_the_tiles_on_screen(qapp, tmp_path):
    """A z20 layer is 344,064 tiles. The window must bound the query."""
    _picture_library(tmp_path)
    tab = _preview_tab(tmp_path)
    tab.canvas.resize(300, 300)      # about one tile across
    qapp.processEvents()

    window = tab.canvas.visible_tiles()
    assert window is not None
    x_from, x_to, y_from, y_to = window
    assert (x_from, y_from) == (0, 0)
    assert x_to <= 2 and y_to <= 1, "clamped to the extent, not the whole world"


def test_tms_rows_can_be_turned_the_right_way_up(qapp, tmp_path):
    """Shanghai counts rows up from the south, so its archive draws inverted."""
    _picture_library(tmp_path)
    tab = _preview_tab(tmp_path)

    assert tab.canvas.tile_at(10, 10) == (0, 0)
    tab.flip.setChecked(True)
    assert tab.canvas.flip_rows
    assert tab.canvas.tile_at(10, 10) == (0, 1), "top row is now the far y"


def test_the_preview_on_a_folder_with_no_catalogue(qapp, tmp_path):
    from tilearc.library import CATALOGUE_NAME
    tab = _preview_tab(tmp_path)
    assert CATALOGUE_NAME in tab.status.text()
    assert not (tmp_path / CATALOGUE_NAME).exists(), "must not create one"


def test_a_finished_download_opens_in_the_preview_too(
    qapp, context, monkeypatch, tmp_path
):
    from tilearc_gui.main_window import MainWindow

    window = MainWindow()
    drain(qapp)
    assert "Preview" in [window.tabs.tabText(i) for i in range(window.tabs.count())]

    reloaded = []
    monkeypatch.setattr(window.preview_tab, "reload", lambda: reloaded.append(1))
    window.download_tab.library_written.emit(str(tmp_path))
    assert window.library.root == tmp_path
    assert reloaded


# ---------------------------------------------------------------------------
# asking the server whether a tile changed, instead of downloading it
# ---------------------------------------------------------------------------


def test_conditional_requests_are_on_and_reach_the_job(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)

    assert tab.conditional.isChecked(), "a saving with no downside should be on"
    assert not tab.recheck_unchanged.isChecked(), "recovery is not the default"


def test_the_saving_is_reported_either_way(qapp, context, tmp_path):
    """A server that ignores the question leaves this at zero, and without
    the number there is no telling that from the feature being off."""
    from types import SimpleNamespace

    tab = DownloadTab(context)
    tab.conditional.setChecked(True)

    tab._note_unchanged(SimpleNamespace(unchanged=1200, unchanged_bytes=30_000_000))
    assert "1,200 tiles were confirmed unchanged" in tab.log.toPlainText()
    assert "MB not transferred" in tab.log.toPlainText()

    tab.log.clear()
    tab._note_unchanged(SimpleNamespace(unchanged=0, unchanged_bytes=0))
    assert "does not answer conditional requests" in tab.log.toPlainText()

    tab.log.clear()
    tab.conditional.setChecked(False)
    tab._note_unchanged(SimpleNamespace(unchanged=0, unchanged_bytes=0))
    assert tab.log.toPlainText() == "", "say nothing when it was never asked"


def test_rechecking_drops_only_the_believed_tiles(qapp, context, tmp_path):
    """The way back from a server whose 304 cannot be trusted."""
    from tilearc.library import Catalogue, TileRecord

    _library(tmp_path)
    catalogue = Catalogue(tmp_path)
    try:
        catalogue.record(TileRecord(
            "wdw", "106", "", 11, 0, 0, "deadbeef", 99, "47",
            "wdw/47/11/0/0.jpg", '"tag"', True))
        catalogue.commit()
    finally:
        catalogue.close()

    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    _select_format(tab, "library")
    tab._set_destination(tmp_path)

    assert tab._drop_believed_tiles() == 0, "not until it is asked for"
    tab.recheck_unchanged.setChecked(True)
    assert tab._drop_believed_tiles() == 1

    catalogue = Catalogue(tmp_path)
    try:
        left = catalogue.db.execute(
            "SELECT COUNT(*) AS n FROM tiles WHERE conditional = 1").fetchone()["n"]
        downloaded = catalogue.db.execute(
            "SELECT COUNT(*) AS n FROM tiles WHERE conditional = 0").fetchone()["n"]
    finally:
        catalogue.close()
    assert left == 0
    assert downloaded == 4, "the real tiles of 47 and 105 are untouched"


def test_rechecking_does_nothing_without_a_library(qapp, context, tmp_path):
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    tab.recheck_unchanged.setChecked(True)
    _select_format(tab, "zip")
    tab._set_destination(tmp_path)
    assert tab._drop_believed_tiles() == 0


# ---------------------------------------------------------------------------
# the preview as a map: drag to pan, wheel to zoom
# ---------------------------------------------------------------------------


def _pyramid_library(root, versions=("47",)):
    """Two zoom levels, z12 being z11 doubled.

    With more than one version, each later one changes a single tile, so
    "what changed here" has an answer worth looking at.
    """
    from tilearc.config import ParkConfig, TileBounds, VersionEntry
    from tilearc.library import LibraryWriter
    from tilearc.plan import JobPlan, ZoomPlan

    park = ParkConfig(
        park_id="wdw", label="WDW", tile_template="https://cdn/{z}/{x}/{y}.jpg",
        min_zoom=11, max_zoom=12, y_scheme="xyz",
        bounds_by_zoom={11: TileBounds(0, 3, 0, 3)},
    )
    labels = {"47": "May '17", "105": "Jun '18", "106": "Jul '18"}
    for index, version in enumerate(versions):
        plan = JobPlan(
            park=park,
            version=VersionEntry(code=version, label=labels.get(version, version)),
            zooms=[ZoomPlan(11, TileBounds(0, 3, 0, 3))], modes=[],
        )
        writer = LibraryWriter(root, plan)
        writer.open()
        for z, side in ((11, 4), (12, 8)):
            for x in range(side):
                for y in range(side):
                    # Tile (1,1) is repainted by each version after the first.
                    colour = ("#208040" if (x, y) == (1, 1) and index
                              else "#204080")
                    body = _tile_bytes(colour)
                    if (x, y) == (1, 1) and index:
                        body += bytes([index])   # make each version differ
                    writer.write_tile(z, x, y, "", body)
        writer.finalize({"park": {"id": "wdw"}}, complete=True)
        writer.catalogue.close()


def _map_tab(qapp, tmp_path, width=420, height=360):
    _pyramid_library(tmp_path)
    return _shown(qapp, _preview_tab(tmp_path), width, height)


def test_the_map_has_no_scrollbars_to_aim_at(qapp, tmp_path):
    tab = _map_tab(qapp, tmp_path)
    assert tab.canvas.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
    assert tab.canvas.verticalScrollBarPolicy() == Qt.ScrollBarAlwaysOff


def test_dragging_moves_the_map_under_the_hand(qapp, tmp_path):
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent

    tab = _map_tab(qapp, tmp_path)
    canvas = tab.canvas
    canvas.horizontalScrollBar().setValue(200)
    canvas.verticalScrollBar().setValue(150)
    # Read back: the range depends on the laid-out viewport, so the value set
    # may have been clamped. What matters is how far the drag moves it.
    start_h = canvas.horizontalScrollBar().value()
    start_v = canvas.verticalScrollBar().value()

    def press(x, y, kind):
        event = QMouseEvent(kind, QPointF(x, y), Qt.LeftButton,
                            Qt.LeftButton, Qt.NoModifier)
        return event

    canvas.mousePressEvent(press(100, 100, QMouseEvent.Type.MouseButtonPress))
    assert canvas.viewport().cursor().shape() == Qt.ClosedHandCursor
    canvas.mouseMoveEvent(press(130, 120, QMouseEvent.Type.MouseMove))

    # Dragged 30 right and 20 down, so the view moved 30 left and 20 up.
    assert canvas.horizontalScrollBar().value() == start_h - 30
    assert canvas.verticalScrollBar().value() == start_v - 20

    canvas.mouseReleaseEvent(press(130, 120, QMouseEvent.Type.MouseButtonRelease))
    assert canvas.viewport().cursor().shape() == Qt.OpenHandCursor


def test_dragging_does_not_report_tiles_underneath(qapp, tmp_path):
    """Hovering is for reading; dragging is for moving."""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent

    tab = _map_tab(qapp, tmp_path)
    seen = []
    tab.canvas.hovered.connect(seen.append)

    def at(x, y, kind):
        return QMouseEvent(kind, QPointF(x, y), Qt.LeftButton,
                           Qt.LeftButton, Qt.NoModifier)

    tab.canvas.mouseMoveEvent(at(50, 50, QMouseEvent.Type.MouseMove))
    assert seen, "a plain move still says what is under it"

    seen.clear()
    tab.canvas.mousePressEvent(at(50, 50, QMouseEvent.Type.MouseButtonPress))
    tab.canvas.mouseMoveEvent(at(90, 90, QMouseEvent.Type.MouseMove))
    assert seen == []


def _wheel(dy, x=150, y=100):
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent

    return QWheelEvent(
        QPointF(x, y), QPointF(x, y), QPoint(0, 0), QPoint(0, dy),
        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
    )


def test_one_notch_of_the_wheel_is_not_a_whole_level(qapp, tmp_path):
    """A level per notch made the map leap. Three notches is a level."""
    tab = _map_tab(qapp, tmp_path)
    assert [tab.zoom_combo.itemData(i) for i in range(tab.zoom_combo.count())] == [11, 12]
    assert tab.zoom_combo.currentData() == 11
    assert tab.canvas.scale == 1.0

    tab.canvas.wheelEvent(_wheel(120))
    assert tab.zoom_combo.currentData() == 11, "still the same level"
    assert tab.canvas.scale == pytest.approx(2 ** (1 / 3), abs=0.01), "drawn bigger"

    tab.canvas.wheelEvent(_wheel(120))
    assert tab.zoom_combo.currentData() == 11
    tab.canvas.wheelEvent(_wheel(120))
    assert tab.zoom_combo.currentData() == 12, "three notches hands over"
    assert tab.canvas.scale == pytest.approx(1.0, abs=0.01), "and starts again at 1"


def test_zooming_back_out_hands_the_level_back(qapp, tmp_path):
    tab = _map_tab(qapp, tmp_path)
    for _ in range(3):
        tab.canvas.wheelEvent(_wheel(120))
    assert tab.zoom_combo.currentData() == 12

    for _ in range(3):
        tab.canvas.wheelEvent(_wheel(-120))
    assert tab.zoom_combo.currentData() == 11
    assert tab.canvas.scale == pytest.approx(1.0, abs=0.01)


def test_the_wheel_stops_at_the_ends(qapp, tmp_path):
    from PySide6.QtCore import QPoint

    tab = _map_tab(qapp, tmp_path)
    for _ in range(20):
        tab.canvas.zoom_requested.emit(0.5, QPoint(150, 100))
    assert tab.zoom_combo.currentData() == 11, "no shallower level exists"
    assert tab.canvas.scale >= 0.25

    for _ in range(40):
        tab.canvas.zoom_requested.emit(2.0, QPoint(150, 100))
    assert tab.zoom_combo.currentData() == 12, "and no deeper one"
    assert tab.canvas.scale <= 4.0


def test_zooming_keeps_what_is_under_the_pointer_under_it(qapp, tmp_path):
    """Anchor on the window corner instead and the map slides away every turn."""
    from PySide6.QtCore import QPoint

    tab = _map_tab(qapp, tmp_path)
    canvas = tab.canvas
    canvas.horizontalScrollBar().setValue(180)
    canvas.verticalScrollBar().setValue(140)

    point = QPoint(170, 90)
    before = canvas.tile_point_at(point.x(), point.y())
    assert before is not None

    canvas.zoom_requested.emit(2.0, point)
    after = canvas.tile_point_at(point.x(), point.y())

    # One tile at z11 is four at z12, so the same ground is twice the number.
    assert after == pytest.approx((before[0] * 2, before[1] * 2), abs=0.05)


def test_zooming_within_a_level_also_holds_the_point(qapp, tmp_path):
    """Between levels nothing reloads, but the anchor still has to hold."""
    from PySide6.QtCore import QPoint

    tab = _map_tab(qapp, tmp_path)
    canvas = tab.canvas
    canvas.horizontalScrollBar().setValue(180)
    canvas.verticalScrollBar().setValue(140)

    point = QPoint(170, 90)
    before = canvas.tile_point_at(point.x(), point.y())
    canvas.zoom_requested.emit(1.25, point)

    assert tab.zoom_combo.currentData() == 11, "no handover at this factor"
    assert canvas.scale == pytest.approx(1.25)
    assert canvas.tile_point_at(point.x(), point.y()) == pytest.approx(before, abs=0.05)


def test_double_click_zooms_in(qapp, tmp_path):
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent

    tab = _map_tab(qapp, tmp_path)
    tab.canvas.mouseDoubleClickEvent(QMouseEvent(
        QMouseEvent.Type.MouseButtonDblClick, QPointF(100, 80),
        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    assert tab.zoom_combo.currentData() == 12


def test_a_map_smaller_than_the_window_is_centred(qapp, tmp_path):
    tab = _map_tab(qapp, tmp_path, width=2000, height=2000)
    ox, oy = tab.canvas._origin()
    assert ox > 0 and oy > 0, "not jammed into the top-left corner"
    assert tab.canvas.tile_at(ox + 10, oy + 10) == (0, 0)


# ---------------------------------------------------------------------------
# stepping through versions to see what moved
# ---------------------------------------------------------------------------


def test_changing_version_keeps_where_you_were_looking(qapp, tmp_path):
    """Comparing versions is the point; being thrown back to the whole map
    every time you step one is the opposite of it."""
    _pyramid_library(tmp_path, versions=("47", "105"))
    tab = _shown(qapp, _preview_tab(tmp_path))
    canvas = tab.canvas

    select(tab.zoom_combo, 12)
    canvas.horizontalScrollBar().setValue(300)
    canvas.verticalScrollBar().setValue(220)
    view = canvas.viewport()
    before = canvas.tile_point_at(view.width() // 2, view.height() // 2)
    assert before is not None

    assert tab.version_combo.currentText() == "105"
    tab.version_combo.setCurrentText("47")
    qapp.processEvents()

    assert tab.zoom_combo.currentData() == 12, "the zoom level is kept"
    after = canvas.tile_point_at(view.width() // 2, view.height() // 2)
    assert after == pytest.approx(before, abs=0.05), "and so is the view"


def test_changing_park_starts_afresh(qapp, tmp_path):
    """A different map; there is nothing to come back to."""
    _pyramid_library(tmp_path)
    tab = _shown(qapp, _preview_tab(tmp_path))
    tab._keep_centre = (99.0, 99.0)
    tab._park_changed()
    assert tab._keep_centre is None


def test_the_changed_tiles_can_be_picked_out(qapp, tmp_path):
    _pyramid_library(tmp_path, versions=("47", "105"))
    tab = _shown(qapp, _preview_tab(tmp_path))
    assert tab.version_combo.currentText() == "105"
    assert not tab.canvas.highlight_changed

    tab.show_changed.setChecked(True)
    assert tab.canvas.highlight_changed
    # 105 repainted exactly one tile per zoom level.
    assert "1 changed in this version" in tab.status.text(), tab.status.text()

    tab.version_combo.setCurrentText("47")
    qapp.processEvents()
    # The oldest has nothing behind it, so all sixteen of z11 count.
    assert "16 changed in this version" in tab.status.text(), tab.status.text()


def test_the_changed_tiles_are_drawn_in_red(qapp, tmp_path):
    from PySide6.QtGui import QPixmap

    _pyramid_library(tmp_path, versions=("47", "105"))
    tab = _shown(qapp, _preview_tab(tmp_path))
    canvas = tab.canvas
    select(tab.zoom_combo, 11)
    qapp.processEvents()

    def colour_of(tx, ty):
        shot = QPixmap(canvas.viewport().size())
        canvas.viewport().render(shot)
        ox, oy = canvas._origin()
        span = int(canvas._span())
        return shot.toImage().pixelColor(
            ox + tx * span + span // 2, oy + ty * span + span // 2)

    plain_changed = colour_of(1, 1)
    plain_same = colour_of(0, 0)
    tab.show_changed.setChecked(True)
    qapp.processEvents()
    marked_changed = colour_of(1, 1)
    marked_same = colour_of(0, 0)

    assert marked_changed.red() > plain_changed.red() + 20, "the changed tile reddens"
    assert marked_same.red() == pytest.approx(plain_same.red(), abs=2), (
        "and an unchanged one is left alone")


# ---------------------------------------------------------------------------
# recording that a version's footprint has been checked
# ---------------------------------------------------------------------------


def _coverage_file(tmp_path, park, version, shapes=("rectangle",)):
    import json

    zooms = {
        str(11 + i): {"box": {"minX": 0, "maxX": 1, "minY": 0, "maxY": 1},
                      "tiles": 4, "shape": shape}
        for i, shape in enumerate(shapes)
    }
    path = tmp_path / "measured-coverage.json"
    path.write_text(json.dumps({"maps": {park: {
        "measuredAgainst": {"version": version, "label": "Jul '26 (Late)"},
        "zooms": zooms,
    }}}))
    return path


def test_only_a_rectangular_footprint_is_confirmed_by_its_edges(qapp, tmp_path):
    """Measuring four edges per zoom IS the footprint — but only for a park
    that is boxes all the way down."""
    from tilearc_gui.coverage import is_all_rectangles

    plain = _coverage_file(tmp_path, "wdw", "900014458", ("rectangle", "rectangle"))
    assert is_all_rectangles(plain, "wdw")

    notched = _coverage_file(tmp_path, "wdw", "900014458", ("rectangle", "irregular"))
    assert not is_all_rectangles(notched, "wdw")

    import json
    payload = json.loads(notched.read_text())
    payload["maps"]["wdw"]["zooms"]["12"] = {
        "box": {"minX": 0, "maxX": 1, "minY": 0, "maxY": 1},
        "tiles": 3, "runs": [[0, 0, 0, 1]]}
    notched.write_text(json.dumps(payload))
    assert not is_all_rectangles(notched, "wdw"), "runs mean the inside can move"


def test_recording_a_check_rewrites_only_that_field(qapp, tmp_path):
    import json

    from tilearc_gui.coverage import measured_against, stamp_measured_against

    path = _coverage_file(tmp_path, "wdw", "900014458")
    before = json.loads(path.read_text())["maps"]["wdw"]["zooms"]

    stamp_measured_against(path, "wdw", "979147807", "Nov '26")
    after = json.loads(path.read_text())

    assert measured_against(path, "wdw") == {
        "version": "979147807", "label": "Nov '26"}
    assert after["maps"]["wdw"]["zooms"] == before, "the footprints are untouched"
    assert after["maps"]["wdw"]["confirmedBy"] == "bounds check"


def test_a_clean_measurement_offers_to_record_itself(qapp, context, tmp_path, monkeypatch):
    """The Download tab warned every time because nothing wrote this down."""
    from PySide6.QtWidgets import QMessageBox

    from tilearc_gui import doctor_tab as module
    from tilearc_gui.coverage import measured_against

    path = _coverage_file(tmp_path, "wdw", "900014458")
    monkeypatch.setattr(module, "find_coverage_file", lambda *_a, **_k: path)

    tab = DoctorTab(context)
    tab.reload_parks()
    drain(qapp)

    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Yes)[1],
    )

    park = type("P", (), {"park_id": "wdw", "label": "Walt Disney World"})()
    version = type("V", (), {
        "code": "979147807", "label": "Nov '26", "display_label": "Nov '26"})()
    tab._offer_to_record(park, version)

    assert asked and "979147807" in asked[0]
    assert measured_against(path, "wdw")["version"] == "979147807"


def test_nothing_is_offered_for_a_park_whose_shape_is_not_a_box(
    qapp, context, tmp_path, monkeypatch
):
    from PySide6.QtWidgets import QMessageBox

    from tilearc_gui import doctor_tab as module

    path = _coverage_file(tmp_path, "hkdl", "51", ("irregular",))
    monkeypatch.setattr(module, "find_coverage_file", lambda *_a, **_k: path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not ask: the edges do not prove the inside")))

    tab = DoctorTab(context)
    park = type("P", (), {"park_id": "hkdl", "label": "Hong Kong"})()
    version = type("V", (), {"code": "52", "label": "Dec", "display_label": "Dec"})()
    tab._offer_to_record(park, version)


def test_the_same_version_is_not_offered_twice(qapp, context, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from tilearc_gui import doctor_tab as module

    path = _coverage_file(tmp_path, "wdw", "979147807")
    monkeypatch.setattr(module, "find_coverage_file", lambda *_a, **_k: path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("already recorded against this version")))

    tab = DoctorTab(context)
    park = type("P", (), {"park_id": "wdw", "label": "WDW"})()
    version = type("V", (), {
        "code": "979147807", "label": "Nov '26", "display_label": "Nov '26"})()
    tab._offer_to_record(park, version)


def test_the_missing_versions_are_named_not_just_counted(
    qapp, context, tmp_path, monkeypatch
):
    """A count sends you diffing a ninety-eight entry dropdown by eye."""
    from PySide6.QtWidgets import QMessageBox

    tab = _gap_tab(qapp, context, tmp_path, "108")
    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Cancel)[1],
    )
    tab._confirm_no_gap()

    assert asked
    # 47 and 105 are archived; 106 and 107 are the gap.
    assert "106" in asked[0] and "107" in asked[0]
    assert "Jul '18" in asked[0], "with the dates, so they can be found"


def test_the_library_check_reports_and_offers_to_tidy(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    _library(tmp_path)
    stray = tmp_path / "wdw" / "47" / "11" / "9" / "9.jpg"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"z" * 1024)

    tab = _library_tab(qapp, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    tab._check_files()
    drain(qapp)

    assert "Tidied" in tab.summary.text(), tab.summary.text()
    assert not stray.exists()
    assert (tmp_path / "wdw" / "47" / "11" / "0" / "0.jpg").exists()


def test_a_clean_library_check_says_so(qapp, tmp_path):
    _library(tmp_path)
    tab = _library_tab(qapp, tmp_path)
    tab._check_files()
    drain(qapp)
    assert "Nothing to tidy" in tab.summary.text(), tab.summary.text()


def test_a_retired_version_in_the_gap_says_where_to_find_it(
    qapp, context, tmp_path, monkeypatch
):
    """136 and 146 are retired, so the Version list hides them. Naming one
    without saying so sends you hunting for something not on screen."""
    from PySide6.QtWidgets import QMessageBox

    _library(tmp_path)
    tab = DownloadTab(context)
    tab.reload_parks()
    drain(qapp)
    select(tab.park_combo, "wdw")
    drain(qapp)
    _select_format(tab, "library")
    tab._set_destination(tmp_path)
    select(tab.version_combo, "147")         # retired hidden, as by default
    drain(qapp)

    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.Cancel)[1],
    )
    tab._confirm_no_gap()

    assert asked, "a gap of ninety versions must be raised"
    assert "146" in asked[0], "the retired one just before 147"
    assert "· retired" in asked[0], "marked, so it is not hunted for in vain"
    assert "2 of the missing versions are retired" in asked[0], (
        "counted across all of them, not just the ten shown")
    assert "Show retired" in asked[0], "and say how to reach them"

    # Ticking the box rebuilds the list, so the version has to be picked again.
    asked.clear()
    tab.inactive_check.setChecked(True)
    drain(qapp)
    select(tab.version_combo, "147")
    tab._confirm_no_gap()
    assert asked and "Show retired" not in asked[0], (
        "no need to say it once they are on screen")


def test_the_stop_button_escalates_on_a_second_press(qapp, context, tmp_path):
    """Disabling it after one press left nothing to press while waiting."""
    tab = DownloadTab(context)
    calls = []
    tab._worker = type("W", (), {"stop": lambda self: calls.append(1)})()
    tab.stop_button.setEnabled(True)         # as a running job leaves it

    tab._stop()
    assert tab._stopping
    assert tab.stop_button.text() == "Force stop"
    assert tab.stop_button.isEnabled(), "there has to be something left to press"
    assert "Press again" in tab.log.toPlainText()

    tab._stop()
    assert not tab.stop_button.isEnabled()
    assert "abandoning" in tab.log.toPlainText()
    assert len(calls) == 2, "both presses reach the downloader"


def test_the_stop_button_resets_for_the_next_job(qapp, context):
    tab = DownloadTab(context)
    tab._worker = type("W", (), {"stop": lambda self: None})()
    tab._stop()
    assert tab.stop_button.text() == "Force stop"

    tab._worker = None
    tab._teardown()
    assert tab.stop_button.text() == "Stop"
    assert not tab._stopping


# ---------------------------------------------------------------------------
# noticing a job that has stopped dead
# ---------------------------------------------------------------------------


def test_a_stalled_job_is_called_out(qapp, context):
    """Ten hours and thirty tiles, with no error anywhere, is what this is for."""
    import time

    from tilearc_gui import download_tab as module

    tab = DownloadTab(context)
    tab._thread = object()                      # as a running job leaves it
    tab._last_progress = time.monotonic() - (module.STALL_AFTER + 5)

    tab._check_stall()
    log = tab.log.toPlainText()
    assert "No tile has completed" in log
    assert "stuck rather than slow" in tab.progress_label.text()
    assert "gone to sleep" in log, "name the usual cause"
    assert "resumes" in log, "and say nothing is lost"


def test_a_job_that_is_merely_slow_is_left_alone(qapp, context):
    import time

    from tilearc_gui import download_tab as module

    tab = DownloadTab(context)
    tab._thread = object()
    tab._last_progress = time.monotonic() - (module.STALL_AFTER - 10)
    tab._check_stall()
    assert tab.log.toPlainText() == ""


def test_the_stall_is_not_repeated_every_fifteen_seconds(qapp, context):
    import time

    from tilearc_gui import download_tab as module

    tab = DownloadTab(context)
    tab._thread = object()
    tab._last_progress = time.monotonic() - (module.STALL_AFTER + 5)

    tab._check_stall()
    first = tab.log.toPlainText()
    tab._check_stall()
    assert tab.log.toPlainText() == first, "once, then not again for a while"


def test_progress_clears_the_stall(qapp, context):
    import time

    from tilearc_gui import download_tab as module

    tab = DownloadTab(context)
    tab._thread = object()
    tab._last_progress = time.monotonic() - (module.STALL_AFTER + 5)
    tab._check_stall()
    tab.log.clear()

    tab._on_progress({"total": 10, "done": 1, "ok": 1, "missing": 0, "failed": 0,
                      "skipped": 0, "bytes": 100, "elapsed": 1.0})
    tab._check_stall()
    assert tab.log.toPlainText() == "", "a tile arrived; nothing is wrong"


def test_nothing_is_watched_once_the_job_is_over(qapp, context):
    import time

    from tilearc_gui import download_tab as module

    tab = DownloadTab(context)
    tab._thread = None
    tab._last_progress = time.monotonic() - (module.STALL_AFTER + 600)
    tab._check_stall()
    assert tab.log.toPlainText() == ""


# ---------------------------------------------------------------------------
# working on this computer, keeping results on the library's drive
# ---------------------------------------------------------------------------


def _unsaved_library(root, work):
    """A library whose newest version has not left this computer yet."""
    from tilearc.library import LibraryWriter
    from tilearc.workspace import Delivery, Workspace
    from test_library import plan_for

    workspace = Workspace.prepare(root, work)
    writer = LibraryWriter(
        root, plan_for("47"), catalogue=workspace.open_catalogue(),
        delivery=Delivery(workspace),  # never started, so nothing is moved
    )
    writer.open()
    writer.write_tile(11, 0, 0, "", _solid_jpeg())
    writer.finalize({}, complete=True)
    writer.catalogue.close()
    return workspace


def _solid_jpeg() -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QColor, QImage

    image = QImage(256, 256, QImage.Format_RGB32)
    image.fill(QColor(200, 30, 30))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.WriteOnly)
    image.save(buffer, "JPG")
    return bytes(data)


def test_a_tile_still_on_this_computer_can_be_previewed(qapp, tmp_path, work_folder):
    from tilearc_gui.preview_tab import TileCanvas

    root = tmp_path / "library"
    _unsaved_library(root, work_folder)
    assert not list(root.rglob("*.jpg"))

    canvas = TileCanvas()
    canvas.show_layer(root, "wdw", "47", "", 11, (0, 0, 0, 0))
    assert canvas._pixmap(0, 0, "wdw/47/11/0/0.jpg") is not None


def test_saving_is_offered_only_while_something_is_unsaved(qapp, tmp_path, work_folder, monkeypatch):
    from tilearc.library import audit_library
    from tilearc_gui.main_window import MainWindow

    root = tmp_path / "library"
    _unsaved_library(root, work_folder)
    monkeypatch.setattr("tilearc_gui.main_window.LibrarySource.restore", lambda self: None)
    window = MainWindow()
    window.library.set_root(root, remember=False)
    assert not window.save_button.isHidden()

    window.save_button.click()
    assert window.library.busy
    drain(qapp)
    assert not window.library.busy
    assert window.save_button.isHidden()
    assert window.library_label.text() == str(root)
    assert len(list(root.rglob("*.jpg"))) == 1
    assert audit_library(root).tidy
    window.close()


def test_the_file_check_waits_for_a_download(qapp, tmp_path, work_folder):
    """Mid-download, a tile just delivered looks exactly like an orphan."""
    from tilearc_gui.library_source import LibrarySource
    from tilearc_gui.library_tab import LibraryTab

    source = LibrarySource()
    tab = LibraryTab(source)
    source.set_root(tmp_path, remember=False)
    source.busy = True
    tab._check_files()
    assert "once that has finished" in tab.summary.text()


def test_copying_the_catalogue_is_not_mistaken_for_a_stall(qapp, context):
    import time

    from tilearc_gui import download_tab as module

    tab = DownloadTab(context)
    tab._thread = object()
    tab._last_progress = time.monotonic() - (module.STALL_AFTER + 5)
    tab._on_busy("Saving the catalogue to the library — 40%")
    tab._check_stall()
    assert tab.log.toPlainText() == ""
    assert "40%" in tab.progress_label.text()
    tab._thread = None


def test_an_unfinished_save_says_where_things_are(qapp, context):
    from tilearc.workspace import Settled

    tab = DownloadTab(context)
    tab._note_settled(Settled(False, 1234, "the library's drive is not answering"))
    text = tab.log.toPlainText()
    assert "1,234 tiles" in text and "safe" in text and "Save to library" in text

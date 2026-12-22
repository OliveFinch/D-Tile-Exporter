"""Working on this computer and keeping results on the library's drive.

The happy path is short. Most of what is here is the ways a drive can let you
down -- absent, swapped, hung, changed by another computer -- and the promise
that none of them loses a tile or leaves a catalogue naming one that is not
there.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from tilearc import workspace as module
from tilearc.config import VersionEntry
from tilearc.downloader import DownloadOptions
from tilearc.job import JobRequest, run_job
from tilearc.library import CATALOGUE_NAME, Catalogue, audit_library
from tilearc.progress import Progress
from tilearc.state import JobState
from tilearc.urls import Outcome
from tilearc.workspace import (
    MARKER_NAME, Delivery, Workspace, WorkspaceUnavailable, save_now, settle,
)
from test_library import plan_for, write


@pytest.fixture
def cdn(monkeypatch):
    """Tile bytes depend on version and position, except where `same` says."""
    state = {"asked": [], "same": True, "hook": None}
    real = httpx.AsyncClient

    def handler(request):
        state["asked"].append(request.url.path)
        if state["hook"]:
            state["hook"](request)
        version, z, x, y = request.url.path.strip("/").split("/")
        unchanged = state["same"] and (x, y) != ("0", "0.jpg")
        body = f"{'any' if unchanged else version}/{z}/{x}/{y}".encode() * 40
        return httpx.Response(200, content=body)

    monkeypatch.setattr(
        "tilearc.downloader.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler)),
    )
    return state


class Source:
    name = "fake"
    uses_shared_proxy = False
    template = "http://cdn/{z}/{x}/{y}"

    def __init__(self, version):
        self.version = version

    def url(self, z, x, y):
        return f"http://cdn/{self.version}/{z}/{x}/{y}.jpg"

    def request_headers(self):
        return {}

    def classify(self, status, size):
        return Outcome.OK if status == 200 else Outcome.MISSING


def run(root, work, version="47", *, log=None, options=None, **kwargs):
    lines = log if log is not None else []
    hooks = {k: kwargs.pop(k) for k in ("on_downloader",) if k in kwargs}
    request = JobRequest(
        plan=plan_for(version), sources={"": Source(version)}, fmt="library",
        output=root, workspace=work,
        options=options or DownloadOptions(rps=0, conditional=False), **kwargs,
    )
    return asyncio.run(run_job(
        request, Progress(4, enabled=False), log=lines.append, **hooks))


def tiles_on(root):
    return sorted(p.relative_to(root).as_posix() for p in Path(root).rglob("*.jpg"))


def assert_whole(root):
    """The library stands on its own: every tile it names is on its drive."""
    audit = audit_library(root)
    assert audit.missing == [] and audit.orphans == [] and audit.partial == []
    db = sqlite3.connect(Path(root) / CATALOGUE_NAME)
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


# -- the ordinary case -------------------------------------------------------


def test_the_library_ends_up_complete_and_only_changes_are_sent(tmp_path, work_folder, cdn):
    root = tmp_path / "drive"
    assert run(root, work_folder, "47").settled.saved
    assert len(tiles_on(root)) == 4

    outcome = run(root, work_folder, "105")
    assert outcome.settled.saved and outcome.downloaded == 4
    assert [t for t in tiles_on(root) if t.startswith("wdw/105")] == ["wdw/105/11/0/0.jpg"]
    assert_whole(root)
    assert Workspace.find(root, work_folder).waiting() == []
    assert (root / "wdw" / "105" / "manifest.json").is_file()


def test_nothing_touches_the_librarys_database_until_the_end(tmp_path, work_folder, cdn):
    root = tmp_path / "drive"
    run(root, work_folder, "47")
    before = (root / CATALOGUE_NAME).read_bytes()
    seen = []
    cdn["hook"] = lambda _r: seen.append(
        ((root / CATALOGUE_NAME).read_bytes() == before,
         [p.name for p in root.glob(f"{CATALOGUE_NAME}-*")]))
    run(root, work_folder, "105")
    assert seen and all(same and not extra for same, extra in seen)
    assert (root / CATALOGUE_NAME).read_bytes() != before


def test_an_existing_library_is_taken_up_as_it_is(tmp_path, work_folder, cdn):
    root = tmp_path / "drive"
    write(root, "12", {(11, 1, 1): b"any/11/1/1.jpg" * 40})
    run(root, work_folder, "47")
    catalogue = Catalogue(root)
    assert {v["version"] for v in catalogue.versions("wdw")} == {"12", "47"}
    assert catalogue.resolve("wdw", "47", 11, 1, 1) == root / "wdw/12/11/1/1.jpg"
    catalogue.close()
    assert_whole(root)


def test_changes_stranded_in_the_log_are_not_lost(tmp_path, work_folder, cdn):
    """What a force-quit on the previous build leaves behind."""
    live = tmp_path / "live"
    write(live, "12", {(11, 1, 1): b"x"})
    catalogue = Catalogue(live)
    catalogue.begin_version("wdw", "13", "only in the log")
    root = tmp_path / "drive"
    shutil.copytree(live, root)  # as if killed here
    catalogue.close()
    assert (root / f"{CATALOGUE_NAME}-wal").stat().st_size

    run(root, work_folder, "47")
    after = Catalogue(root)
    assert {v["version"] for v in after.versions("wdw")} == {"12", "13", "47"}
    after.close()


def test_resume_records_move_here_and_back(tmp_path, work_folder, cdn):
    root = tmp_path / "drive"
    run(root, None, "47")  # directly, as every earlier build did
    asked = len(cdn["asked"])
    outcome = run(root, work_folder, "47")
    assert outcome.resumed and len(cdn["asked"]) == asked
    assert work_folder in outcome.state_path.parents

    shutil.rmtree(work_folder)  # a different computer
    assert run(root, work_folder, "47").resumed and len(cdn["asked"]) == asked


# -- a drive that lets you down ----------------------------------------------


def test_the_drive_vanishing_mid_job_loses_nothing(tmp_path, work_folder, cdn, monkeypatch):
    monkeypatch.setattr(module, "PATIENCE", 0.5)
    monkeypatch.setitem(settle.__kwdefaults__, "patience", 0.5)
    root, away, log = tmp_path / "drive", tmp_path / "away", []
    run(root, work_folder, "47")
    cdn["same"] = False

    def unplug(_request):
        if not away.exists():
            root.rename(away)
            root.mkdir()  # the empty folder a missing mount leaves behind

    cdn["hook"] = unplug
    outcome = run(root, work_folder, "105", log=log)
    assert outcome.downloaded == 4 and outcome.complete, "the download carried on"
    assert not outcome.settled.saved and outcome.settled.waiting
    assert any("Cannot write to the library" in line for line in log)
    assert list(root.iterdir()) == [], "nothing written to whatever is there instead"

    root.rmdir()
    away.rename(root)
    assert_whole(root)  # still the previous catalogue, still true
    assert Workspace.find(root, work_folder).unsaved
    assert save_now(root, work_folder).saved
    assert len([t for t in tiles_on(root) if "/105/" in t]) == 4
    assert_whole(root)


def test_a_drive_that_hangs_holds_up_neither_the_download_nor_stop(
    tmp_path, work_folder, cdn, monkeypatch
):
    """Not an error: a write that never returns, which nothing can interrupt."""
    wedge = threading.Event()
    monkeypatch.setattr(Delivery, "_move", lambda self, relpath: wedge.wait(30))
    held = {}
    started = time.monotonic()

    def capture(downloader):
        held["d"] = downloader
        loop = asyncio.get_running_loop()
        loop.call_later(0.8, downloader.request_stop)
        loop.call_later(1.0, downloader.request_stop)

    outcome = run(tmp_path / "drive", work_folder, on_downloader=capture)
    wedge.set()
    assert outcome.downloaded == 4
    assert not outcome.settled.saved
    assert time.monotonic() - started < 5


def test_downloading_pauses_when_enough_is_waiting(tmp_path, work_folder, cdn, monkeypatch):
    monkeypatch.setattr(Delivery, "congested", property(lambda self: self.files > 0))
    slow = Delivery._move

    def crawl(self, relpath):
        time.sleep(0.1)
        slow(self, relpath)

    monkeypatch.setattr(Delivery, "_move", crawl)
    log, peak = [], []
    cdn["same"] = False
    cdn["hook"] = lambda _r: peak.append(
        len(list(work_folder.rglob("tiles/**/*.jpg"))))
    outcome = run(tmp_path / "drive", work_folder, log=log,
                  options=DownloadOptions(rps=0, concurrency=1, conditional=False))
    assert outcome.settled.saved and max(peak) == 0
    assert sum("Pausing" in line for line in log) >= 1


def test_a_save_cut_off_leaves_the_library_as_it_was(tmp_path, work_folder, cdn, monkeypatch):
    root = tmp_path / "drive"
    run(root, work_folder, "47")
    before = (root / CATALOGUE_NAME).read_bytes()

    def fail(_source, target):
        raise OSError("drive went away")

    with monkeypatch.context() as patch:
        real = module.os.replace
        patch.setattr(module.os, "replace", lambda a, b: (
            fail(a, b) if Path(b) == root / CATALOGUE_NAME else real(a, b)))
        outcome = run(root, work_folder, "105")
    assert not outcome.settled.saved
    assert (root / CATALOGUE_NAME).read_bytes() == before
    assert Workspace.find(root, work_folder).unsaved
    assert save_now(root, work_folder).saved
    assert_whole(root)


def test_cut_off_between_the_swap_and_the_note(tmp_path, work_folder, cdn, monkeypatch):
    """The library has our catalogue; the note here does not know it yet."""
    root = tmp_path / "drive"
    run(root, work_folder, "47")
    ident = module.library_id(root)
    workspace = Workspace.prepare(root, work_folder)
    note = Workspace._write_note
    monkeypatch.setattr(Workspace, "_write_note", lambda self, **c: (
        None if c.get("dirty") is False else note(self, **c)))
    workspace.publish()
    monkeypatch.undo()
    monkeypatch.setattr(Workspace, "_import", lambda *a: pytest.fail("copied for nothing"))
    assert Workspace(root, work_folder, ident)._matches_library()
    Workspace.prepare(root, work_folder)


# -- the library changing underneath -----------------------------------------


def test_two_computers_work_is_combined(tmp_path, work_folder, cdn, monkeypatch):
    root, other = tmp_path / "drive", tmp_path / "other computer"
    run(root, work_folder, "47")

    with monkeypatch.context() as patch:  # this one never gets to save
        patch.setattr(Workspace, "publish", lambda *a, **k: (_ for _ in ()).throw(OSError("off")))
        assert not run(root, work_folder, "105").settled.saved
    assert run(root, other, "200").settled.saved

    assert save_now(root, work_folder).saved
    catalogue = Catalogue(root)
    assert {v["version"] for v in catalogue.versions("wdw")} == {"47", "105", "200"}
    assert all(catalogue.count_tiles("wdw", v, "", 11) == 4 for v in ("47", "105", "200"))
    catalogue.close()
    assert_whole(root)


def test_a_copy_that_is_out_of_date_is_not_read(tmp_path, work_folder, cdn):
    root = tmp_path / "drive"
    run(root, work_folder, "47")
    assert Workspace.find(root, work_folder) is not None
    run(root, tmp_path / "other computer", "105")
    assert Workspace.find(root, work_folder) is None


def test_emptying_the_library_does_not_leave_a_memory_of_it(tmp_path, work_folder, cdn):
    """Or the next download would find every tile 'already held' and keep none."""
    root = tmp_path / "drive"
    run(root, work_folder, "47")
    shutil.rmtree(root / "wdw")
    (root / CATALOGUE_NAME).unlink()
    assert (root / MARKER_NAME).is_file(), "hidden, so it survives being emptied"

    assert run(root, work_folder, "47").downloaded == 4
    assert len(tiles_on(root)) == 4
    assert_whole(root)


def test_deleting_only_the_catalogue_brings_it_back(tmp_path, work_folder, cdn):
    root = tmp_path / "drive"
    run(root, work_folder, "47")
    (root / CATALOGUE_NAME).unlink()
    run(root, work_folder, "105")
    catalogue = Catalogue(root)
    assert {v["version"] for v in catalogue.versions("wdw")} == {"47", "105"}
    catalogue.close()
    assert_whole(root)


# -- this computer -----------------------------------------------------------


def test_too_little_room_here_means_working_there(tmp_path, work_folder, cdn, monkeypatch):
    root, log = tmp_path / "drive", []
    write(root, "12", {(11, 1, 1): b"x"})
    monkeypatch.setattr(module, "KEEP_FREE_BYTES", 2**62)
    with pytest.raises(WorkspaceUnavailable):
        Workspace.prepare(root, work_folder)
    outcome = run(root, work_folder, "47", log=log)
    assert outcome.settled is None and outcome.downloaded == 4
    assert any("Working directly" in line for line in log)
    assert_whole(root)


def test_killed_mid_job_carries_on_from_here(tmp_path, work_folder, cdn, monkeypatch):
    """The process dies: no tidy ending, tiles still waiting, nothing published."""
    root = tmp_path / "drive"
    monkeypatch.setattr(Delivery, "_run", lambda self: None)
    monkeypatch.setitem(settle.__kwdefaults__, "patience", 0.1)
    run(root, work_folder, "47")
    assert tiles_on(root) == []
    monkeypatch.undo()
    # undo() also dropped the CDN; nothing should be asked of one anyway.
    assert save_now(root, work_folder).saved
    assert len(tiles_on(root)) == 4
    assert_whole(root)


def test_a_tile_is_catalogued_before_it_is_called_finished(tmp_path, cdn, monkeypatch):
    """Killed between the two, it must be asked for again, not lost."""
    root = tmp_path / "drive"
    order = []
    flush, commit = JobState.flush, Catalogue.commit

    def watched(self):
        pending = bool(self._pending)
        hook = self.before_flush
        if pending and hook:
            flush(self)
            order.append("finished")
        else:
            flush(self)

    monkeypatch.setattr(JobState, "flush", watched)
    monkeypatch.setattr(Catalogue, "commit", lambda self: (order.append("catalogued"), commit(self))[1])
    run(root, None, "47")
    assert order[order.index("finished") - 1] == "catalogued"


def test_tiles_finished_but_never_catalogued_are_asked_for_again(tmp_path, work_folder, cdn):
    """Which is what a force-quit on an earlier build could leave."""
    root, log = tmp_path / "drive", []
    run(root, None, "47")
    db = sqlite3.connect(root / CATALOGUE_NAME)
    db.execute("DELETE FROM tiles WHERE x = 1")
    db.commit()
    db.close()
    cdn["asked"].clear()

    run(root, work_folder, "47", log=log)
    assert len(cdn["asked"]) == 2
    assert any("asked for again" in line for line in log)
    assert_whole(root)


def test_a_chain_works_here_too(tmp_path, work_folder, cdn):
    from tilearc.chain import ChainPlan, ChainRequest, run_chain

    root = tmp_path / "drive"
    plan = ChainPlan(
        park=plan_for("47").park, coordinates=plan_for("47"),
        versions=[VersionEntry(code=v, label=v) for v in ("47", "105")],
    )
    request = ChainRequest(
        plan=plan, sources={("", v): Source(v) for v in ("47", "105")},
        root=root, workspace=work_folder,
        options=DownloadOptions(rps=0, conditional=False),
    )
    outcome = asyncio.run(run_chain(request, Progress(8, enabled=False)))
    assert outcome.settled.saved and outcome.complete
    assert len(tiles_on(root)) == 5, "four, and the one that differs"
    assert_whole(root)

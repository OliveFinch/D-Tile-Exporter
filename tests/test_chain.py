"""Archiving every version of a park in one pass, coordinate by coordinate.

The chain walks one tile position through all of a park's versions before
moving to the next position. These run it against a fake CDN that serves a
small park with a real shape of history: tiles that never change, a tile that
changes once, a tile that changes and reverts, and an area the early versions
did not cover at all.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager

import httpx
import pytest

from tilearc.chain import (
    ChainDownloader,
    ChainPlan,
    ChainRequest,
    ChainWriter,
    build_chain_sources,
    run_chain,
)
from tilearc.config import ParkConfig, TileBounds, VersionEntry
from tilearc.downloader import DownloadOptions
from tilearc.library import Catalogue
from tilearc.plan import JobPlan, ZoomPlan
from tilearc.progress import Progress
from tilearc.urls import TileSource

TEMPLATE = "https://cdn.test/{code}/{z}/{x}/{y}.jpg"

#: Four coordinates over three versions. Between them they cover every case
#: the chain has to get right.
WORLD = {
    # unchanged throughout: stored once, shared twice
    (11, 0, 0): {"1": b"steady", "2": b"steady", "3": b"steady"},
    # changes once: two stored, one shared
    (11, 0, 1): {"1": b"early", "2": b"early", "3": b"LATER"},
    # changes and reverts: the third must match the first, not be stored again
    (11, 1, 0): {"1": b"there", "2": b"GONE!", "3": b"there"},
    # the park grew: absent from the oldest version
    (11, 1, 1): {"2": b"new-ar", "3": b"new-ar"},
}
VERSIONS = ["1", "2", "3"]


def _park() -> ParkConfig:
    return ParkConfig(
        park_id="test", label="Test Park", tile_template=TEMPLATE,
        min_zoom=11, max_zoom=11, y_scheme="xyz",
        bounds_by_zoom={11: TileBounds(0, 1, 0, 1)},
    )


def _plan(versions=VERSIONS) -> ChainPlan:
    park = _park()
    coordinates = JobPlan(
        park=park, version=VersionEntry(code=versions[-1]),
        zooms=[ZoomPlan(11, TileBounds(0, 1, 0, 1))], modes=[],
    )
    return ChainPlan(
        park=park,
        versions=[VersionEntry(code=v, label=f"v{v}") for v in versions],
        coordinates=coordinates,
    )


def _sources(plan):
    """A source per version, each pointing at that version's path."""
    def make(entry, mode):
        return TileSource(
            name=f"test {entry.code}",
            template=TEMPLATE.replace("{code}", entry.code),
        )

    return build_chain_sources(plan, make)


@contextmanager
def _faked_cdn(handler):
    """Serve every request from `handler`, as the downloader tests do."""
    import tilearc.downloader as module

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    class Patched(real_client):
        def __init__(self, **kw):
            kw.pop("limits", None)
            kw["transport"] = transport
            super().__init__(**kw)

    module.httpx.AsyncClient = Patched
    try:
        yield
    finally:
        module.httpx.AsyncClient = real_client


def _handler(served: list | None = None, fail: set | None = None):
    def handle(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        code, z, x, y = parts[0], int(parts[1]), int(parts[2]), int(parts[3].split(".")[0])
        if served is not None:
            served.append((code, z, x, y))
        if fail and (code, z, x, y) in fail:
            return httpx.Response(500)
        body = WORLD.get((z, x, y), {}).get(code)
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, content=body)

    return handle


def _run(tmp_path, plan=None, handler=None, served=None, options=None, **kwargs):
    plan = plan or _plan()
    request = ChainRequest(
        plan=plan,
        sources=_sources(plan),
        root=tmp_path,
        options=options or DownloadOptions(
            concurrency=2, rps=0, retries=1, backoff_base=0.001, conditional=False),
        **kwargs,
    )
    progress = Progress(plan.total_requests, enabled=False)
    with _faked_cdn(handler or _handler(served)):
        return asyncio.run(run_chain(request, progress))


# ---------------------------------------------------------------------------
# what it fetches
# ---------------------------------------------------------------------------


def test_every_version_of_every_coordinate_is_asked_for(tmp_path):
    served = []
    outcome = _run(tmp_path, served=served)

    assert outcome.complete
    assert len(served) == 4 * 3, "four coordinates, three versions"
    assert outcome.result.fetched == 11   # one is absent from v1
    assert outcome.result.missing == 1


def test_a_coordinate_is_walked_through_its_versions_in_order(tmp_path):
    """The whole point: 1/... then 2/... then 3/... before the next tile."""
    served = []
    _run(tmp_path, served=served, plan=_plan())

    # With concurrency the coordinates interleave, so check the order within
    # each one rather than across the run.
    per_coordinate: dict[tuple, list[str]] = {}
    for code, z, x, y in served:
        per_coordinate.setdefault((z, x, y), []).append(code)
    for coordinate, codes in per_coordinate.items():
        assert codes == VERSIONS, f"{coordinate} was not walked oldest first: {codes}"


def test_requests_are_the_same_count_either_way_round(tmp_path):
    """A chain is not fewer requests, and the plan says so up front."""
    plan = _plan()
    assert plan.total_requests == plan.tiles_per_version * len(plan.versions)
    served = []
    _run(tmp_path, served=served, plan=plan)
    assert len(served) == plan.total_requests


# ---------------------------------------------------------------------------
# what it stores
# ---------------------------------------------------------------------------


def test_an_unchanged_tile_is_stored_once_and_shared(tmp_path):
    _run(tmp_path)
    catalogue = Catalogue(tmp_path)
    try:
        rows = {
            v: catalogue.resolve("test", v, 11, 0, 0)
            for v in VERSIONS
        }
    finally:
        catalogue.close()

    assert all(path is not None for path in rows.values()), "every version has it"
    assert len({str(p) for p in rows.values()}) == 1, "and they all point at one file"
    assert "test/1/" in str(rows["3"]).replace("\\", "/"), "stored under the oldest"


def test_a_changed_tile_is_stored_again(tmp_path):
    _run(tmp_path)
    catalogue = Catalogue(tmp_path)
    try:
        early = catalogue.resolve("test", "2", 11, 0, 1)
        later = catalogue.resolve("test", "3", 11, 0, 1)
    finally:
        catalogue.close()

    assert early != later
    assert later.read_bytes() == b"LATER"
    assert early.read_bytes() == b"early"


def test_a_tile_that_reverts_points_back_at_the_first_copy(tmp_path):
    """v3 matches v1 again; storing a third copy would be the bug."""
    _run(tmp_path)
    catalogue = Catalogue(tmp_path)
    try:
        first = catalogue.resolve("test", "1", 11, 1, 0)
        third = catalogue.resolve("test", "3", 11, 1, 0)
        stored = list(catalogue.db.execute(
            "SELECT DISTINCT stored_in FROM tiles "
            "WHERE park='test' AND z=11 AND x=1 AND y=0 ORDER BY stored_in"))
    finally:
        catalogue.close()

    assert first == third
    assert [row["stored_in"] for row in stored] == ["1", "2"]


def test_a_version_that_never_had_the_tile_is_recorded_as_absent(tmp_path):
    _run(tmp_path)
    catalogue = Catalogue(tmp_path)
    try:
        assert catalogue.is_absent("test", "1", "", 11, 1, 1)
        assert not catalogue.is_absent("test", "2", "", 11, 1, 1)
        assert catalogue.resolve("test", "1", 11, 1, 1) is None
        assert catalogue.resolve("test", "2", 11, 1, 1) is not None
    finally:
        catalogue.close()


def test_when_a_corner_of_the_park_first_appeared(tmp_path):
    """What the absences are for, beyond resuming."""
    _run(tmp_path)
    catalogue = Catalogue(tmp_path)
    try:
        assert catalogue.first_seen("test", "", 11, 1, 1) == "2"
        assert catalogue.first_seen("test", "", 11, 0, 0) == "1"
    finally:
        catalogue.close()


def test_each_touched_version_gets_its_own_manifest(tmp_path):
    _run(tmp_path)
    for version in VERSIONS:
        assert (tmp_path / "test" / version / "manifest.json").is_file()


# ---------------------------------------------------------------------------
# resuming
# ---------------------------------------------------------------------------


def test_a_second_run_asks_for_nothing(tmp_path):
    _run(tmp_path)
    served = []
    outcome = _run(tmp_path, served=served)

    assert served == [], "everything was already held or known absent"
    assert outcome.resumed
    assert outcome.result.skipped == 4 * 3


def test_an_absence_is_not_asked_for_again(tmp_path):
    """Without the absent table this is the request that repeats forever."""
    _run(tmp_path)
    served = []
    _run(tmp_path, served=served)
    assert ("1", 11, 1, 1) not in served


def test_a_coordinate_interrupted_mid_chain_resumes_within_itself(tmp_path):
    """Stopping inside a coordinate must not restart that coordinate.

    The state DB only knows about whole coordinates; it is the catalogue that
    remembers the versions already done inside one.
    """
    plan = _plan()
    writer = ChainWriter(tmp_path, plan)
    writer.open()
    writer.write("1", 11, 0, 0, "", b"steady")   # as if the run stopped here
    writer.finalize({"tool": "test"}, complete=False)
    writer.close()

    served = []
    _run(tmp_path, served=served, plan=plan)
    assert ("1", 11, 0, 0) not in served, "v1 of this tile was already held"
    assert ("2", 11, 0, 0) in served


def test_adding_a_version_is_a_different_chain(tmp_path):
    """Resuming across a changed version list would leave the new one empty."""
    assert _plan(["1", "2", "3"]).fingerprint() != _plan(["1", "2", "3", "4"]).fingerprint()


def test_a_failed_version_leaves_the_coordinate_pending(tmp_path):
    """A coordinate is only finished when every version of it is settled."""
    served = []
    outcome = _run(
        tmp_path,
        handler=_handler(served, fail={("2", 11, 0, 0)}),
    )
    assert outcome.result.failed >= 1
    assert not outcome.complete

    # The coordinate must come round again next run, and the versions that did
    # succeed must not.
    again = []
    _run(tmp_path, served=again)
    assert ("2", 11, 0, 0) in again, "the failure is retried"
    assert ("1", 11, 0, 0) not in again, "the success is not"


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


def test_the_plan_counts_the_whole_job(tmp_path):
    plan = _plan()
    assert plan.tiles_per_version == 4
    assert plan.total_requests == 12


@pytest.mark.parametrize("versions", [["1"], ["1", "2"], VERSIONS])
def test_a_chain_of_any_length_archives_every_version_it_names(tmp_path, versions):
    outcome = _run(tmp_path, plan=_plan(versions))
    catalogue = Catalogue(tmp_path)
    try:
        archived = {row["version"] for row in catalogue.versions("test")}
    finally:
        catalogue.close()
    assert archived == set(versions)
    assert outcome.complete


# ---------------------------------------------------------------------------
# when nothing comes back at all
# ---------------------------------------------------------------------------


def _many_versions(count=20, side=8):
    """A park of `side` x `side` positions over `count` versions.

    Big enough to exercise the run-of-absent-positions threshold, which a
    four-tile world never reaches.
    """
    park = _park()
    bounds = TileBounds(0, side - 1, 0, side - 1)
    versions = [str(n) for n in range(1, count + 1)]
    coordinates = JobPlan(
        park=park, version=VersionEntry(code=versions[-1]),
        zooms=[ZoomPlan(11, bounds)], modes=[],
    )
    return ChainPlan(
        park=park,
        versions=[VersionEntry(code=v, label=f"v{v}") for v in versions],
        coordinates=coordinates,
    )


def _empty_handler(served=None, present=()):
    """A CDN where only `present` coordinates exist, in every version."""
    def handle(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        code, z, x, y = parts[0], int(parts[1]), int(parts[2]), int(parts[3].split(".")[0])
        if served is not None:
            served.append((code, z, x, y))
        if (z, x, y) in present:
            return httpx.Response(200, content=b"here-" + code.encode())
        return httpx.Response(404)

    return handle


def test_a_few_dead_coordinates_do_not_kill_the_job(tmp_path):
    """The bug that stopped a 31-million-request DLR chain after 438 tiles.

    The inherited check aborts after 200 "missing" responses with nothing
    downloaded. A chain asks each position of every version, so with 67
    versions that is three bad positions — nowhere near enough to condemn a
    month-long job, and it stopped one dead.
    """
    plan = _many_versions(20)
    served = []
    # Three of the four positions are empty everywhere; one is fine.
    outcome = _run(
        tmp_path, plan=plan,
        handler=_empty_handler(served, present={(11, 0, 3)}),
    )

    assert outcome.complete, "a live position exists; the job must reach it"
    assert outcome.result.fetched == 20, "all 20 versions of the live position"
    # >= because a long run of absences after a success triggers one re-probe
    # to check the server is not simply refusing us.
    assert len(served) >= plan.total_requests, "and it asked for everything"


def test_a_wholly_empty_job_still_stops_early(tmp_path):
    """The safety net has to survive the fix, or 31 million requests follow."""
    plan = _many_versions(20)
    served = []
    outcome = _run(tmp_path, plan=plan, handler=_empty_handler(served))

    assert outcome.stopped_early
    assert not outcome.complete
    assert outcome.result.fetched == 0
    assert len(served) < plan.total_requests, "it must not ask for everything"


def test_stopping_early_says_why_and_names_a_url(tmp_path):
    """"Stopped." with no reason is the failure this archive keeps hitting."""
    plan = _many_versions(20)
    outcome = _run(tmp_path, plan=plan, handler=_empty_handler())

    assert outcome.error is not None
    message = str(outcome.error)
    assert "absent from all 20 versions" in message
    assert "nothing has downloaded" in message
    # The ten-second check that settles it, rather than more reasoning.
    assert "https://cdn.test/" in message
    assert ".jpg" in message


def test_the_absent_run_resets_when_something_downloads(tmp_path):
    """Positions absent in a row is the signal; scattered ones are not."""
    plan = _many_versions(20)
    # Alternating live and dead positions: never 25 dead in a row.
    outcome = _run(
        tmp_path, plan=plan,
        handler=_empty_handler(present={(11, x, y) for x in range(8) for y in (0, 4)}),
    )
    assert outcome.complete
    assert outcome.result.fetched == 8 * 2 * 20


def test_a_library_that_already_holds_some_versions_does_not_look_empty(tmp_path):
    """The DLR run that stopped after 438 tiles with 0 downloaded.

    Three versions were already archived. For each position the chain skipped
    those (already held, so no *fetch* is recorded) and asked the older ones,
    which legitimately 404 because the older maps are smaller. Nothing
    downloaded, hundreds missing — indistinguishable, to a check counting
    responses, from a job asking for coordinates that do not exist.

    It is entirely distinguishable: the archive already holds the position.
    """
    plan = _many_versions(20)
    newest = [v.code for v in plan.versions[-3:]]

    # Pre-archive the three newest versions, as a per-version download would.
    writer = ChainWriter(tmp_path, plan)
    writer.open()
    for z, x, y, mode in plan.iter_coordinates():
        for code in newest:
            writer.write(code, z, x, y, mode, b"held-" + code.encode())
    writer.finalize({"tool": "test"}, complete=True)
    writer.close()

    # Only the three newest ever had these tiles; the older ones 404.
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    served = []

    def counting(request):
        served.append(request)
        return handle(request)

    outcome = _run(tmp_path, plan=plan, handler=counting)

    assert not outcome.stopped_early, f"stopped: {outcome.error}"
    assert outcome.complete
    # Every older version of every position was asked, and none aborted it.
    assert len(served) == plan.tiles_per_version * (len(plan.versions) - 3)
    assert outcome.result.skipped == plan.tiles_per_version * 3


# ---------------------------------------------------------------------------
# asking "still these bytes?" instead of downloading them again
# ---------------------------------------------------------------------------


def _etag(body: bytes) -> str:
    """A content hash, which is what S3 and CloudFront serve for a plain
    object -- and the reason this works across versions at all: two different
    URLs holding identical bytes carry identical validators."""
    import hashlib

    return '"' + hashlib.md5(body).hexdigest() + '"'


def _conditional_options(**kwargs):
    base = dict(concurrency=1, rps=0, retries=1, backoff_base=0.001,
                conditional=True, conditional_probe=0)
    base.update(kwargs)
    return DownloadOptions(**base)


def _validating_cdn(served=None, lie=False, ignore=False):
    """A CDN that honours If-None-Match. `lie` makes it answer 304 wrongly."""
    def handle(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        code, z, x, y = parts[0], int(parts[1]), int(parts[2]), int(parts[3].split(".")[0])
        asked = request.headers.get("if-none-match")
        if served is not None:
            served.append((code, z, x, y, asked))
        body = WORLD.get((z, x, y), {}).get(code)
        if body is None:
            return httpx.Response(404)
        tag = _etag(body)
        if asked and not ignore and (lie or asked == tag):
            return httpx.Response(304, headers={"ETag": tag})
        return httpx.Response(200, content=body, headers={"ETag": tag})

    return handle


def test_an_unchanged_tile_is_confirmed_without_being_downloaded(tmp_path):
    served = []
    outcome = _run(
        tmp_path, handler=_validating_cdn(served), options=_conditional_options()
    )

    assert outcome.complete
    # (11,0,0) is the same in all three versions: fetched once, then confirmed.
    assert outcome.result.unchanged > 0
    assert outcome.result.unchanged_bytes > 0
    # The validator went out, carrying what an earlier version was given.
    conditional = [row for row in served if row[4]]
    assert conditional, "no If-None-Match was ever sent"


def test_a_confirmed_tile_still_resolves_to_real_bytes(tmp_path):
    """The saving is the transfer, not the archive: every version still has
    every tile, pointing at the one copy on disk."""
    _run(tmp_path, handler=_validating_cdn(), options=_conditional_options())

    catalogue = Catalogue(tmp_path)
    try:
        paths = {v: catalogue.resolve("test", v, 11, 0, 0) for v in VERSIONS}
    finally:
        catalogue.close()

    assert all(p is not None for p in paths.values())
    assert len({str(p) for p in paths.values()}) == 1
    assert paths["3"].read_bytes() == b"steady"


def test_a_changed_tile_is_still_downloaded(tmp_path):
    """304 only for what matches; a real change must come down the wire."""
    _run(tmp_path, handler=_validating_cdn(), options=_conditional_options())

    catalogue = Catalogue(tmp_path)
    try:
        later = catalogue.resolve("test", "3", 11, 0, 1)
        row = catalogue.db.execute(
            "SELECT conditional FROM tiles WHERE park='test' AND version='3' "
            "AND z=11 AND x=0 AND y=1").fetchone()
    finally:
        catalogue.close()

    assert later.read_bytes() == b"LATER"
    assert row["conditional"] == 0, "a changed tile was never confirmed by 304"


def test_a_server_that_ignores_the_question_still_works(tmp_path):
    """Most of the value here is that it cannot make anything worse."""
    outcome = _run(
        tmp_path, handler=_validating_cdn(ignore=True), options=_conditional_options()
    )

    assert outcome.complete
    assert outcome.result.unchanged == 0
    catalogue = Catalogue(tmp_path)
    try:
        assert catalogue.resolve("test", "3", 11, 0, 0).read_bytes() == b"steady"
        believed = catalogue.db.execute(
            "SELECT COUNT(*) AS n FROM tiles WHERE conditional = 1").fetchone()
    finally:
        catalogue.close()
    assert believed["n"] == 0


def test_nothing_is_asked_conditionally_when_switched_off(tmp_path):
    served = []
    _run(tmp_path, handler=_validating_cdn(served),
         options=_conditional_options(conditional=False))
    assert all(asked is None for *_rest, asked in served)


def test_a_server_that_lies_about_not_modified_is_caught(tmp_path):
    """The whole reason the check exists.

    A wrong 304 files a tile that was never on the server, with a hash nobody
    computed, pointing at a file that opens perfectly. Nothing downstream
    would ever notice, so this has to be caught here.
    """
    outcome = _run(
        tmp_path,
        handler=_validating_cdn(lie=True),
        options=_conditional_options(conditional_probe=1),
    )

    assert outcome.stopped_early
    assert outcome.error is not None
    message = str(outcome.error)
    assert "not modified" in message
    assert "different bytes" in message
    assert "suspect" in message


def test_the_believed_tiles_can_be_dropped_and_asked_for_again(tmp_path):
    """The way back, once a server's word turns out to be worthless."""
    _run(tmp_path, handler=_validating_cdn(), options=_conditional_options())

    catalogue = Catalogue(tmp_path)
    try:
        before = catalogue.db.execute(
            "SELECT COUNT(*) AS n FROM tiles WHERE conditional = 1").fetchone()["n"]
        downloaded = catalogue.db.execute(
            "SELECT COUNT(*) AS n FROM tiles WHERE conditional = 0").fetchone()["n"]
        dropped = catalogue.forget_conditional("test")
        after = catalogue.db.execute(
            "SELECT COUNT(*) AS n FROM tiles WHERE conditional = 1").fetchone()["n"]
        kept = catalogue.db.execute(
            "SELECT COUNT(*) AS n FROM tiles WHERE conditional = 0").fetchone()["n"]
    finally:
        catalogue.close()

    assert before > 0 and dropped == before and after == 0
    assert kept == downloaded, "tiles actually downloaded are untouched"

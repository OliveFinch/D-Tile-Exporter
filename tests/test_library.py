"""The multi-version library: store what changed, index all of it.

The archive is built oldest version first, and each later version keeps only
the tiles whose bytes differ from what an earlier one already holds. That makes
a version's directory an incomplete thing on its own, so these tests care about
two properties equally: the bytes on disk are not duplicated, and every tile of
every version can still be found.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from tilearc.config import ParkConfig, TileBounds, VersionEntry
from tilearc.library import Catalogue, LibraryWriter, human_saving, iter_tiles
from tilearc.plan import JobPlan, ZoomPlan


def park(park_id: str = "wdw", modes: bool = False) -> ParkConfig:
    return ParkConfig(
        park_id=park_id, label="Walt Disney World",
        tile_template="https://cdn/{code}/{z}/{x}/{y}.jpg",
        min_zoom=11, max_zoom=12, y_scheme="xyz",
        bounds_by_zoom={11: TileBounds(0, 1, 0, 1)},
    )


def plan_for(version: str, *, park_id: str = "wdw", modes: list[str] | None = None) -> JobPlan:
    return JobPlan(
        park=park(park_id), version=VersionEntry(code=version, label=f"v{version}"),
        zooms=[ZoomPlan(11, TileBounds(0, 1, 0, 1))], modes=modes or [],
    )


def write(root, version, tiles, *, park_id="wdw", mode=""):
    """Archive one version, `tiles` mapping (z, x, y) -> bytes."""
    writer = LibraryWriter(root, plan_for(version, park_id=park_id))
    writer.open()
    for (z, x, y), data in tiles.items():
        writer.write_tile(z, x, y, mode, data)
    writer.finalize({"park": {"id": park_id}}, complete=True)
    writer.catalogue.close()
    return writer


# ---------------------------------------------------------------------------
# storing only what changed
# ---------------------------------------------------------------------------


def test_an_unchanged_tile_is_not_written_twice(tmp_path):
    old = {(11, 0, 0): b"aaa", (11, 0, 1): b"bbb"}
    new = {(11, 0, 0): b"aaa", (11, 0, 1): b"CHANGED"}

    write(tmp_path, "47", old)
    second = write(tmp_path, "105", new)

    assert second.stored == 1          # only the changed tile
    assert second.shared == 1
    # The unchanged tile has no file under the newer version.
    assert not (tmp_path / "wdw" / "105" / "11" / "0" / "0.jpg").exists()
    assert (tmp_path / "wdw" / "105" / "11" / "0" / "1.jpg").read_bytes() == b"CHANGED"
    assert (tmp_path / "wdw" / "47" / "11" / "0" / "0.jpg").read_bytes() == b"aaa"


def test_every_tile_of_every_version_is_still_findable(tmp_path):
    """A sparse folder is only acceptable if the catalogue closes the gap."""
    write(tmp_path, "47", {(11, 0, 0): b"aaa", (11, 0, 1): b"bbb"})
    write(tmp_path, "105", {(11, 0, 0): b"aaa", (11, 0, 1): b"CHANGED"})

    catalogue = Catalogue(tmp_path)
    try:
        # v105's unchanged tile resolves to the file under v47.
        path = catalogue.resolve("wdw", "105", 11, 0, 0)
        assert path is not None
        assert path.read_bytes() == b"aaa"
        assert "47" in path.parts

        # and its changed tile to its own.
        path = catalogue.resolve("wdw", "105", 11, 0, 1)
        assert path.read_bytes() == b"CHANGED"
        assert "105" in path.parts

        # v47 is unaffected by anything that came later.
        assert catalogue.resolve("wdw", "47", 11, 0, 1).read_bytes() == b"bbb"
        assert catalogue.resolve("wdw", "47", 11, 9, 9) is None
    finally:
        catalogue.close()


def test_a_tile_reverting_to_older_bytes_reuses_the_original(tmp_path):
    """Content, not chronology: v3 matching v1 should not store a third copy."""
    write(tmp_path, "1", {(11, 0, 0): b"original"})
    write(tmp_path, "2", {(11, 0, 0): b"changed"})
    third = write(tmp_path, "3", {(11, 0, 0): b"original"})

    assert third.stored == 0
    assert third.shared == 1
    catalogue = Catalogue(tmp_path)
    try:
        path = catalogue.resolve("wdw", "3", 11, 0, 0)
        assert path.read_bytes() == b"original"
        assert "1" in path.parts       # the first copy, not a new one
    finally:
        catalogue.close()


def test_identical_bytes_at_a_different_position_are_stored_separately(tmp_path):
    """Dedup is per tile position. Two blank sea tiles are still two tiles.

    Sharing them would be a bigger saving and a worse archive: the tree would
    stop mirroring the server's layout, and a reader walking the directory
    would find tiles missing with no local explanation.
    """
    first = write(tmp_path, "47", {(11, 0, 0): b"same", (11, 1, 1): b"same"})

    assert first.stored == 2
    assert first.shared == 0
    assert (tmp_path / "wdw" / "47" / "11" / "0" / "0.jpg").exists()
    assert (tmp_path / "wdw" / "47" / "11" / "1" / "1.jpg").exists()


def test_parks_do_not_share_tiles_with_each_other(tmp_path):
    write(tmp_path, "47", {(11, 0, 0): b"same"}, park_id="wdw")
    other = write(tmp_path, "47", {(11, 0, 0): b"same"}, park_id="dlr")

    assert other.stored == 1
    assert (tmp_path / "dlr" / "47" / "11" / "0" / "0.jpg").exists()


def test_modes_do_not_share_tiles_with_each_other(tmp_path):
    """TDR's daytime and nighttime are different pictures of the same place."""
    writer = LibraryWriter(tmp_path, plan_for("2026", park_id="tdr"))
    writer.open()
    writer.write_tile(11, 0, 0, "daytime", b"same")
    writer.write_tile(11, 0, 0, "nighttime", b"same")
    writer.finalize({}, complete=True)
    writer.catalogue.close()

    assert writer.stored == 2
    assert (tmp_path / "tdr" / "2026" / "daytime" / "11" / "0" / "0.jpg").exists()
    assert (tmp_path / "tdr" / "2026" / "nighttime" / "11" / "0" / "0.jpg").exists()


# ---------------------------------------------------------------------------
# the layout the archive is meant to have
# ---------------------------------------------------------------------------


def test_the_tree_is_park_then_server_id_then_the_tile_path(tmp_path):
    write(tmp_path, "900014458", {(18, 71424, 109376): b"tile"})

    expected = tmp_path / "wdw" / "900014458" / "18" / "71424" / "109376.jpg"
    assert expected.is_file()


def test_resume_knows_a_tile_is_held_even_when_another_version_stores_it(tmp_path):
    write(tmp_path, "47", {(11, 0, 0): b"aaa"})

    writer = LibraryWriter(tmp_path, plan_for("105"))
    writer.open()
    writer.write_tile(11, 0, 0, "", b"aaa")
    assert writer.has_tile(11, 0, 0, "")     # recorded, though stored under 47
    assert not writer.has_tile(11, 0, 1, "")
    writer.catalogue.close()


# ---------------------------------------------------------------------------
# the log a future reader needs
# ---------------------------------------------------------------------------


def test_the_catalogue_records_the_hash_of_every_tile(tmp_path):
    write(tmp_path, "47", {(11, 0, 0): b"aaa"})

    catalogue = Catalogue(tmp_path)
    try:
        record = next(iter_tiles(catalogue, "wdw", "47"))
        assert record.sha256 == hashlib.sha256(b"aaa").hexdigest()
        assert record.bytes == 3
        assert not record.shared
    finally:
        catalogue.close()


def test_the_saving_is_reported_honestly(tmp_path):
    write(tmp_path, "47", {(11, 0, 0): b"x" * 100, (11, 0, 1): b"y" * 100})
    write(tmp_path, "105", {(11, 0, 0): b"x" * 100, (11, 0, 1): b"y" * 100})

    catalogue = Catalogue(tmp_path)
    try:
        totals = human_saving(catalogue.stats())
        # Two versions of 200 bytes each, one copy on disk.
        assert totals["logicalBytes"] == 400
        assert totals["storedBytes"] == 200
        assert totals["savedBytes"] == 200
    finally:
        catalogue.close()


def test_the_exported_index_lists_where_each_tile_lives(tmp_path):
    write(tmp_path, "47", {(11, 0, 0): b"aaa", (11, 0, 1): b"bbb"})
    write(tmp_path, "105", {(11, 0, 0): b"aaa"})

    catalogue = Catalogue(tmp_path)
    try:
        index = catalogue.export_index("wdw")
    finally:
        catalogue.close()

    tiles = index["parks"]["wdw"]["105"]["default"]["11"]
    assert tiles == [[0, 0, "wdw/47/11/0/0.jpg"]]
    assert json.dumps(index)            # must survive a round trip to a file


def test_an_interrupted_version_is_marked_incomplete(tmp_path):
    writer = LibraryWriter(tmp_path, plan_for("47"))
    writer.open()
    writer.write_tile(11, 0, 0, "", b"aaa")
    writer.finalize({}, complete=False)
    catalogue = writer.catalogue
    try:
        row = catalogue.versions("wdw")[0]
        assert row["complete"] == 0
        assert row["finished_at"]
    finally:
        catalogue.close()


def test_a_reopened_catalogue_sees_what_an_earlier_run_wrote(tmp_path):
    """The library is built over many runs, so nothing may live only in memory."""
    write(tmp_path, "47", {(11, 0, 0): b"aaa"})

    reopened = Catalogue(tmp_path)
    try:
        assert reopened.resolve("wdw", "47", 11, 0, 0).read_bytes() == b"aaa"
        assert reopened.find_existing(
            "wdw", "", 11, 0, 0, hashlib.sha256(b"aaa").hexdigest()
        ) is not None
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# a park with no version history
# ---------------------------------------------------------------------------


def dlp_plan(version: str = "current") -> JobPlan:
    """Disneyland Paris: one live map, no selectable servers."""
    park = ParkConfig(
        park_id="dlp", label="Disneyland Paris",
        tile_template="https://media.disneylandparis.com/mapTiles/images/{z}/{x}/{y}.jpg",
        min_zoom=13, max_zoom=13, y_scheme="xyz",
        bounds_by_zoom={13: TileBounds(0, 1, 0, 1)},
        supports_history=False,
    )
    return JobPlan(park=park, version=VersionEntry(code=version),
                   zooms=[ZoomPlan(13, TileBounds(0, 1, 0, 1))], modes=[])


def test_a_park_with_no_history_is_filed_by_date(tmp_path):
    """'current' is not an identity. Two downloads of it are two snapshots."""
    from tilearc.library import archive_version

    assert archive_version(dlp_plan(), snapshot_date="2026-07-26") == "2026-07-26"
    # A park that does keep versions still uses the code.
    assert archive_version(plan_for("47")) == "47"


def test_two_snapshots_of_the_same_live_map_do_not_collide(tmp_path):
    for date, tiles in [
        ("2026-07-26", {(13, 0, 0): b"before", (13, 0, 1): b"unchanged"}),
        ("2026-08-15", {(13, 0, 0): b"AFTER", (13, 0, 1): b"unchanged"}),
    ]:
        writer = LibraryWriter(tmp_path, dlp_plan(), snapshot_date=date)
        writer.open()
        for (z, x, y), data in tiles.items():
            writer.write_tile(z, x, y, "", data)
        writer.finalize({}, complete=True)
        writer.catalogue.close()

    assert (tmp_path / "dlp" / "2026-07-26" / "13" / "0" / "0.jpg").read_bytes() == b"before"
    assert (tmp_path / "dlp" / "2026-08-15" / "13" / "0" / "0.jpg").read_bytes() == b"AFTER"
    # The tile that did not change is stored once, under the first snapshot.
    assert not (tmp_path / "dlp" / "2026-08-15" / "13" / "0" / "1.jpg").exists()

    catalogue = Catalogue(tmp_path)
    try:
        path = catalogue.resolve("dlp", "2026-08-15", 13, 0, 1)
        assert path.read_bytes() == b"unchanged"
        assert "2026-07-26" in path.parts
    finally:
        catalogue.close()


def test_each_library_job_gets_its_own_resume_state(tmp_path):
    """The library root is shared, so the state path cannot come from it alone.

    It did, and the second job of any library found the first job's state in
    the file and refused to start.
    """
    from tilearc.job import JobRequest

    wdw = JobRequest(plan=plan_for("47"), sources={}, fmt="library", output=tmp_path)
    dlp = JobRequest(plan=dlp_plan(), sources={}, fmt="library", output=tmp_path,
                     snapshot_date="2026-07-26")
    other = JobRequest(plan=plan_for("105"), sources={}, fmt="library", output=tmp_path)

    paths = {wdw.resolved_state_path(), dlp.resolved_state_path(), other.resolved_state_path()}
    assert len(paths) == 3, f"jobs share a state file: {paths}"
    assert "wdw" in str(wdw.resolved_state_path())
    assert "2026-07-26" in str(dlp.resolved_state_path())


# ---------------------------------------------------------------------------
# browsing what is held, for the preview
# ---------------------------------------------------------------------------


def test_the_catalogue_can_list_what_it_holds(tmp_path):
    write(tmp_path, "47", {(11, 0, 0): b"a", (11, 1, 0): b"b", (12, 4, 4): b"c"})
    write(tmp_path, "105", {(11, 0, 0): b"a", (11, 1, 0): b"CHANGED"})
    write(tmp_path, "9", {(11, 0, 0): b"x"}, park_id="dlr")

    catalogue = Catalogue(tmp_path)
    try:
        assert catalogue.parks() == ["dlr", "wdw"]
        assert catalogue.zoom_levels("wdw", "47") == [11, 12]
        assert catalogue.zoom_levels("wdw", "105") == [11]
        assert catalogue.modes("wdw", "47") == [""]
    finally:
        catalogue.close()


def test_the_extent_of_a_zoom_bounds_the_view(tmp_path):
    write(tmp_path, "47", {
        (11, 5, 9): b"a", (11, 7, 9): b"b", (11, 5, 12): b"c",
    })
    catalogue = Catalogue(tmp_path)
    try:
        assert catalogue.extent("wdw", "47", "", 11) == (5, 7, 9, 12)
        assert catalogue.extent("wdw", "47", "", 19) is None
        assert catalogue.extent("wdw", "nope", "", 11) is None
    finally:
        catalogue.close()


def test_only_the_tiles_in_the_window_come_back(tmp_path):
    """A zoom can hold 344,064 tiles; a preview must never ask for them all."""
    tiles = {(11, x, y): f"{x}-{y}".encode() for x in range(10) for y in range(10)}
    write(tmp_path, "47", tiles)

    catalogue = Catalogue(tmp_path)
    try:
        window = catalogue.tiles_in("wdw", "47", "", 11, 2, 3, 5, 6)
        assert {(x, y) for x, y, _ in window} == {(2, 5), (2, 6), (3, 5), (3, 6)}
        assert len(catalogue.tiles_in("wdw", "47", "", 11, 0, 9, 0, 9)) == 100
    finally:
        catalogue.close()


def test_a_window_gives_the_path_the_bytes_are_really_at(tmp_path):
    """The whole point of the library: 105's tile lives in 47's folder."""
    write(tmp_path, "47", {(11, 0, 0): b"same"})
    write(tmp_path, "105", {(11, 0, 0): b"same"})

    catalogue = Catalogue(tmp_path)
    try:
        (_x, _y, relpath), = catalogue.tiles_in("wdw", "105", "", 11, 0, 0, 0, 0)
    finally:
        catalogue.close()

    assert relpath.replace("\\", "/").startswith("wdw/47/")
    assert (tmp_path / relpath).read_bytes() == b"same"


def test_tokyos_two_maps_are_listed_separately(tmp_path):
    write(tmp_path, "2026", {(11, 0, 0): b"day"}, park_id="tdr", mode="daytime")
    write(tmp_path, "2026", {(11, 0, 0): b"night"}, park_id="tdr", mode="nighttime")

    catalogue = Catalogue(tmp_path)
    try:
        assert catalogue.modes("tdr", "2026") == ["daytime", "nighttime"]
        assert catalogue.zoom_levels("tdr", "2026", "nighttime") == [11]
    finally:
        catalogue.close()


def test_what_a_version_changed_is_what_it_stores_itself(tmp_path):
    """`stored_in = version` is the same test the writer used to decide
    whether to write a file at all."""
    write(tmp_path, "47", {(11, 0, 0): b"a", (11, 1, 0): b"b", (11, 2, 0): b"c"})
    write(tmp_path, "105", {(11, 0, 0): b"a", (11, 1, 0): b"CHANGED", (11, 2, 0): b"c"})

    catalogue = Catalogue(tmp_path)
    try:
        window = (0, 9, 0, 9)
        assert catalogue.changed_in("wdw", "105", "", 11, *window) == {(1, 0)}
        assert catalogue.count_changed("wdw", "105", "", 11) == 1
        # The oldest has nothing behind it, so all of it counts as changed.
        assert catalogue.changed_in("wdw", "47", "", 11, *window) == {
            (0, 0), (1, 0), (2, 0)}
        assert catalogue.count_changed("wdw", "47", "", 11) == 3
    finally:
        catalogue.close()


def test_changed_tiles_are_looked_up_a_window_at_a_time(tmp_path):
    tiles = {(11, x, 0): f"{x}".encode() for x in range(10)}
    write(tmp_path, "47", tiles)
    catalogue = Catalogue(tmp_path)
    try:
        assert catalogue.changed_in("wdw", "47", "", 11, 2, 4, 0, 0) == {
            (2, 0), (3, 0), (4, 0)}
    finally:
        catalogue.close()


def test_a_tile_taken_on_the_servers_word_did_not_change(tmp_path):
    """A 304 means the bytes are an earlier version's, so it is not a change."""
    from tilearc.library import TileRecord

    write(tmp_path, "47", {(11, 0, 0): b"a"})
    catalogue = Catalogue(tmp_path)
    try:
        catalogue.record(TileRecord(
            "wdw", "105", "", 11, 0, 0, "sha-of-a", 1, "47",
            "wdw/47/11/0/0.jpg", '"tag"', True))
        catalogue.commit()
        assert catalogue.changed_in("wdw", "105", "", 11, 0, 9, 0, 9) == set()
    finally:
        catalogue.close()


# ---------------------------------------------------------------------------
# checking the tree against the catalogue
# ---------------------------------------------------------------------------


def test_a_clean_library_has_nothing_to_tidy(tmp_path):
    from tilearc.library import audit_library

    write(tmp_path, "47", {(11, 0, 0): b"aaa", (11, 0, 1): b"bbb"})
    audit = audit_library(tmp_path)

    assert audit.tidy
    assert audit.files == 2, "the manifest and the catalogue are not tiles"
    assert audit.orphans == [] and audit.partial == [] and audit.missing == []


def test_files_nothing_points_at_are_found_and_cleared(tmp_path):
    """A run cut off between commits leaves tiles the catalogue never heard of."""
    from tilearc.library import audit_library, tidy_library

    write(tmp_path, "47", {(11, 0, 0): b"aaa"})
    stray = tmp_path / "wdw" / "47" / "11" / "9" / "9.jpg"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"x" * 500)
    half = tmp_path / "wdw" / "47" / "11" / "0" / "1.jpg.part"
    half.write_bytes(b"y" * 300)

    audit = audit_library(tmp_path)
    assert not audit.tidy
    assert audit.orphans == [stray] and audit.orphan_bytes == 500
    assert audit.partial == [half] and audit.partial_bytes == 300
    assert audit.reclaimable == 800 and audit.removable == 2

    assert tidy_library(audit) == 800
    assert not stray.exists() and not half.exists()
    # The tile the catalogue knows about is untouched.
    assert (tmp_path / "wdw" / "47" / "11" / "0" / "0.jpg").read_bytes() == b"aaa"
    assert audit_library(tmp_path).tidy


def test_a_shared_tile_is_not_an_orphan_for_the_version_that_shares_it(tmp_path):
    """105 stores nothing of its own; its folder is meant to be empty."""
    from tilearc.library import audit_library

    write(tmp_path, "47", {(11, 0, 0): b"same"})
    write(tmp_path, "105", {(11, 0, 0): b"same"})
    assert audit_library(tmp_path).tidy


def test_a_tile_gone_from_disk_is_reported_not_deleted(tmp_path):
    from tilearc.library import audit_library

    write(tmp_path, "47", {(11, 0, 0): b"aaa", (11, 0, 1): b"bbb"})
    (tmp_path / "wdw" / "47" / "11" / "0" / "0.jpg").unlink()

    audit = audit_library(tmp_path)
    assert audit.missing == ["wdw/47/11/0/0.jpg"]
    assert audit.removable == 0, "there is nothing to delete; the archive is short"
    assert not audit.tidy


def test_vacuum_hands_back_what_deleting_rows_left_behind(tmp_path):
    from tilearc.library import compact_catalogue

    write(tmp_path, "47", {(11, x, 0): f"{x}".encode() * 200 for x in range(400)})
    catalogue = Catalogue(tmp_path)
    try:
        catalogue.db.execute("DELETE FROM tiles")
        catalogue.db.commit()
    finally:
        catalogue.close()

    assert compact_catalogue(tmp_path) > 0


def test_no_per_tile_lookup_reads_the_whole_park(tmp_path):
    """Each of these runs once per tile, on the thread that is downloading.

    Asked about a position without a version, SQLite picks the primary key and
    can only use its first column, so it reads every row the park has. With 96
    versions archived that is tens of millions of rows before every request,
    and a job that managed thirty tiles overnight.
    """
    catalogue = Catalogue(tmp_path)
    asked = []
    catalogue.db.set_trace_callback(asked.append)
    catalogue.unchanged_candidate("wdw", "", 11, 555, 853)
    catalogue.find_existing("wdw", "", 11, 555, 853, "ab" * 32)
    catalogue.first_seen("wdw", "", 11, 555, 853)
    catalogue.settled("wdw", "1", "", 11, 555, 853)
    catalogue.db.set_trace_callback(None)

    lookups = [sql for sql in asked if sql.lstrip().startswith("SELECT")]
    assert len(lookups) == 5
    for sql in lookups:
        for row in catalogue.db.execute(f"EXPLAIN QUERY PLAN {sql}"):
            if row["detail"].startswith(("SEARCH", "SCAN")):
                assert "y=?" in row["detail"], f"{row['detail']}\n{sql}"
    catalogue.close()


def test_a_jobs_resume_record_is_not_litter(tmp_path):
    """It sits next to the version's folder, and tidying used to delete it."""
    from tilearc.library import audit_library
    from tilearc.state import default_state_path

    write(tmp_path, "47", {(11, 0, 0): b"a"})
    record = default_state_path(tmp_path / "wdw" / "47")
    for path in (record, record.with_name(record.name + "-wal")):
        path.write_bytes(b"resume")

    audit = audit_library(tmp_path)
    assert audit.orphans == [] and audit.partial == []

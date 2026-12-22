"""A multi-version tile library: one tree, one catalogue, no duplicate bytes.

Archiving every version of a park separately stores the same tile once per
version. Most tiles do not change between versions -- a new map usually redraws
a corner of one park -- so the great majority of that is copies. WDW alone is
575,490 tiles a version across some ninety versions; at 25 kB a tile that is
1.3 TB of mostly the same JPEG.

So: download oldest first, and store a tile only when its bytes differ from
what an earlier version already holds. A newer version's directory then
contains exactly what changed, which is both the storage saving and, read
directly, the answer to "what did this update actually alter?".

::

    library/
      catalogue.sqlite
      wdw/
        47/        <- oldest version archived: the full map
          11/555/851.jpg
        105/       <- only the tiles that differ from 47
          17/35712/54688.jpg

The catalogue is what makes that tree readable. On disk, a version's folder is
missing most of its tiles; the catalogue says, for every tile of every version,
which folder actually holds the bytes. Without it the tree is not an archive of
ninety versions, it is ninety partial folders and a puzzle.

Deduplication is by content hash, computed on the bytes as they arrive. Not by
timestamp or ETag, which describe the transfer rather than the image: a
re-uploaded but unchanged tile gets a new ETag, and would be stored again.

What this does not do is avoid *fetching* the tile. Knowing the bytes are
unchanged means having the bytes. Saving the request as well needs the origin
to answer a conditional one, which is a separate thing worth trying against a
CDN that supports it -- ``sha256`` is recorded per tile so that day is
straightforward.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from .manifest import MANIFEST_NAME, utcnow
from .plan import JobPlan
from .state import STATE_SUFFIX
from .writers.base import TileWriter

CATALOGUE_NAME = "catalogue.sqlite"


def archive_version(plan: JobPlan, snapshot_date: str | None = None) -> str:
    """What this job's tiles are filed under.

    Normally the version code, because that is what identifies the map. For a
    park that keeps no history it cannot be: DLP serves one live map with no
    selectable servers, so every download of it is the same "current" and would
    overwrite the last. Such a park is filed by the date it was taken, which
    makes repeated downloads a series of dated snapshots -- and, since the
    library only stores what changed, each later one holds exactly what DLP
    altered since the previous.
    """
    if plan.park.supports_history:
        return plan.version.code
    return snapshot_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")


SCHEMA_VERSION = 1

#: Named in any query that asks about one tile position without saying which
#: version. Left to itself SQLite prefers the primary key, which starts
#: (park, version, ...), so with no version to give it reads every row the park
#: has -- once per tile, on the thread doing the downloading.
_BY_POSITION = "tiles_by_content"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One row per tile per version, including tiles whose bytes live elsewhere.
-- `stored_in` is the version whose directory actually holds the file, which is
-- this version for a tile that changed and an earlier one for a tile that did
-- not. A reader never has to guess: every (park, version, mode, z, x, y) it
-- might ask about has a row, and the row says where to look.
CREATE TABLE IF NOT EXISTS tiles (
    park       TEXT    NOT NULL,
    version    TEXT    NOT NULL,
    mode       TEXT    NOT NULL,   -- '' where the park has no modes
    z          INTEGER NOT NULL,
    x          INTEGER NOT NULL,
    y          INTEGER NOT NULL,
    sha256     TEXT    NOT NULL,
    bytes      INTEGER NOT NULL,
    stored_in  TEXT    NOT NULL,
    relpath    TEXT    NOT NULL,   -- from the library root
    fetched_at TEXT    NOT NULL,
    -- The server's validator for this tile, kept so the NEXT version can ask
    -- "still these bytes?" instead of downloading them again.
    etag       TEXT,
    -- 1 where the server answered 304 and we never saw the bytes: the sha256
    -- above is the earlier version's, believed rather than computed. Worth
    -- distinguishing, because believing a bad 304 is how an archive quietly
    -- fills with wrong tiles.
    conditional INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (park, version, mode, z, x, y)
) WITHOUT ROWID;

-- The dedup lookup: has any earlier version of this park held these exact
-- bytes for this exact tile position?
CREATE INDEX IF NOT EXISTS tiles_by_content
    ON tiles (park, mode, z, x, y, sha256);

-- Where a version had no tile. A park's map grows and shrinks between
-- versions, so this is ordinary rather than exceptional -- the 2017 map simply
-- does not reach as far as the 2026 one.
--
-- Recorded because otherwise a resumed chain has no way to tell "never asked"
-- from "asked, and there is nothing there", and would re-request every absence
-- on every run. It is also the answer to a question the tiles table cannot
-- reach: when did this corner of the park first appear?
CREATE TABLE IF NOT EXISTS absent (
    park    TEXT    NOT NULL,
    version TEXT    NOT NULL,
    mode    TEXT    NOT NULL,
    z       INTEGER NOT NULL,
    x       INTEGER NOT NULL,
    y       INTEGER NOT NULL,
    seen_at TEXT    NOT NULL,
    PRIMARY KEY (park, version, mode, z, x, y)
) WITHOUT ROWID;

-- Which versions of a park have been archived, and how completely.
CREATE TABLE IF NOT EXISTS versions (
    park        TEXT NOT NULL,
    version     TEXT NOT NULL,
    label       TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    complete    INTEGER NOT NULL DEFAULT 0,
    manifest    TEXT,
    PRIMARY KEY (park, version)
);
"""


@dataclass(frozen=True)
class TileRecord:
    park: str
    version: str
    mode: str
    z: int
    x: int
    y: int
    sha256: str
    bytes: int
    stored_in: str
    relpath: str
    etag: str | None = None
    conditional: bool = False

    @property
    def shared(self) -> bool:
        """True when the bytes came from an earlier version."""
        return self.stored_in != self.version


class Catalogue:
    """The index over a library tree."""

    def __init__(
        self, root: Path, *, path: Path | None = None, waiting: Path | None = None
    ) -> None:
        self.root = Path(root)
        #: The database itself, which while a job runs is a working copy on
        #: this computer rather than the one in the library.
        self.path = Path(path) if path else self.root / CATALOGUE_NAME
        #: Tiles downloaded but not yet moved into the library.
        self.waiting = Path(waiting) if waiting else None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        # A tile archive is written once and read many times, in long runs that
        # can be interrupted. WAL survives that better than the default journal
        # and lets a reader look at the catalogue while a download continues.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(_SCHEMA)
        self._migrate()
        self.db.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schemaVersion', ?)",
            (str(SCHEMA_VERSION),),
        )
        self.db.commit()

    def _migrate(self) -> None:
        """Add columns a library made by an earlier build does not have.

        CREATE TABLE IF NOT EXISTS leaves an existing table exactly as it is,
        so a column added to the schema above never reaches an archive that
        already exists -- and the archives that matter here are the ones that
        took weeks. Adding a nullable column is safe to repeat and safe to
        skip, so this needs no version to hang itself on.
        """
        held = {row["name"] for row in self.db.execute("PRAGMA table_info(tiles)")}
        if "etag" not in held:
            self.db.execute("ALTER TABLE tiles ADD COLUMN etag TEXT")
        if "conditional" not in held:
            self.db.execute(
                "ALTER TABLE tiles ADD COLUMN conditional INTEGER NOT NULL DEFAULT 0"
            )

    def locate(self, relpath: str) -> Path:
        """The file holding a tile, wherever it has got to."""
        if self.waiting is not None:
            local = self.waiting / relpath
            if local.is_file():
                return local
        return self.root / relpath

    # -- writing -----------------------------------------------------------

    def begin_version(self, park: str, version: str, label: str | None) -> None:
        self.db.execute(
            "INSERT INTO versions (park, version, label, started_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (park, version) DO UPDATE SET started_at = excluded.started_at",
            (park, version, label, utcnow()),
        )
        self.db.commit()

    def finish_version(self, park: str, version: str, manifest: dict, complete: bool) -> None:
        self.db.execute(
            "UPDATE versions SET finished_at = ?, complete = ?, manifest = ? "
            "WHERE park = ? AND version = ?",
            (utcnow(), 1 if complete else 0, json.dumps(manifest, default=str), park, version),
        )
        self.db.commit()

    def find_existing(
        self, park: str, mode: str, z: int, x: int, y: int, sha256: str
    ) -> sqlite3.Row | None:
        """An earlier row holding these exact bytes for this exact tile."""
        return self.db.execute(
            "SELECT version, stored_in, relpath FROM tiles "
            "WHERE park = ? AND mode = ? AND z = ? AND x = ? AND y = ? AND sha256 = ? "
            "ORDER BY stored_in LIMIT 1",
            (park, mode, z, x, y, sha256),
        ).fetchone()

    def unchanged_candidate(
        self, park: str, mode: str, z: int, x: int, y: int
    ) -> sqlite3.Row | None:
        """What to ask the next version with, and what a 304 would then mean.

        Returns a row holding this tile's position in some version we have
        already archived, with the validator the server gave for it. Sending
        that validator and getting 304 back means "the same bytes", which can
        be recorded without ever transferring them.

        Prefers a row whose bytes are genuinely on disk over one that was
        itself established by a 304, so that trust does not compound across a
        chain of versions.
        """
        return self.db.execute(
            "SELECT version, etag, sha256, bytes, stored_in, relpath FROM tiles "
            f"INDEXED BY {_BY_POSITION} "
            "WHERE park=? AND mode=? AND z=? AND x=? AND y=? AND etag IS NOT NULL "
            "ORDER BY conditional ASC, fetched_at DESC LIMIT 1",
            (park, mode, z, x, y),
        ).fetchone()

    def record(self, record: TileRecord) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO tiles "
            "(park, version, mode, z, x, y, sha256, bytes, stored_in, relpath, "
            " fetched_at, etag, conditional) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (record.park, record.version, record.mode, record.z, record.x, record.y,
             record.sha256, record.bytes, record.stored_in, record.relpath, utcnow(),
             record.etag, 1 if record.conditional else 0),
        )

    def commit(self) -> None:
        self.db.commit()

    # -- reading -----------------------------------------------------------

    def has(self, park: str, version: str, mode: str, z: int, x: int, y: int) -> bool:
        return self.db.execute(
            "SELECT 1 FROM tiles WHERE park=? AND version=? AND mode=? AND z=? AND x=? AND y=?",
            (park, version, mode, z, x, y),
        ).fetchone() is not None

    def record_absent(self, park: str, version: str, mode: str, z: int, x: int, y: int) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO absent "
            "(park, version, mode, z, x, y, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (park, version, mode, z, x, y, utcnow()),
        )

    def is_absent(self, park: str, version: str, mode: str, z: int, x: int, y: int) -> bool:
        return self.db.execute(
            "SELECT 1 FROM absent "
            "WHERE park=? AND version=? AND mode=? AND z=? AND x=? AND y=?",
            (park, version, mode, z, x, y),
        ).fetchone() is not None

    def settled(self, park: str, version: str, mode: str, z: int, x: int, y: int) -> bool:
        """True when this version of this tile needs no further asking.

        Either we hold it or we have been told there is nothing there. The
        distinction matters to a reader; to a resume they are the same.
        """
        return self.has(park, version, mode, z, x, y) or self.is_absent(
            park, version, mode, z, x, y
        )

    def first_seen(self, park: str, mode: str, z: int, x: int, y: int) -> str | None:
        """The earliest archived version holding this tile, by archive order."""
        row = self.db.execute(
            f"SELECT version FROM tiles INDEXED BY {_BY_POSITION} "
            "WHERE park=? AND mode=? AND z=? AND x=? AND y=? "
            "ORDER BY fetched_at LIMIT 1",
            (park, mode, z, x, y),
        ).fetchone()
        return row["version"] if row else None

    def resolve(
        self, park: str, version: str, z: int, x: int, y: int, mode: str = ""
    ) -> Path | None:
        """Where a given tile's bytes actually live, or None if not archived."""
        row = self.db.execute(
            "SELECT relpath FROM tiles "
            "WHERE park=? AND version=? AND mode=? AND z=? AND x=? AND y=?",
            (park, version, mode, z, x, y),
        ).fetchone()
        return self.root / row["relpath"] if row else None

    def versions(self, park: str | None = None) -> list[sqlite3.Row]:
        if park:
            return list(self.db.execute(
                "SELECT * FROM versions WHERE park = ? ORDER BY started_at", (park,)))
        return list(self.db.execute("SELECT * FROM versions ORDER BY park, started_at"))

    def stats(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT park, version,"
            "       COUNT(*) AS tiles,"
            "       SUM(CASE WHEN stored_in = version THEN 1 ELSE 0 END) AS stored,"
            "       SUM(CASE WHEN stored_in = version THEN bytes ELSE 0 END) AS stored_bytes,"
            "       SUM(bytes) AS logical_bytes "
            "FROM tiles GROUP BY park, version ORDER BY park, version"
        )
        return [dict(row) for row in rows]

    # -- browsing what is held ---------------------------------------------
    # Enough to draw the archive as a map without loading it. A zoom level can
    # hold 344,064 tiles, so nothing here returns a whole one: the extent sets
    # the scroll range and `tiles_in` fetches only what is on screen.

    def parks(self) -> list[str]:
        """Which parks this library holds.

        From the versions table, which has one row per archived version, and
        not from the tiles -- DISTINCT over tens of millions of rows to learn
        half a dozen names is a scan nobody needs.
        """
        parks = [r["park"] for r in self.db.execute(
            "SELECT DISTINCT park FROM versions ORDER BY park")]
        if parks:
            return parks
        # Only for a library whose tiles were recorded without a version row.
        return [r["park"] for r in self.db.execute(
            "SELECT DISTINCT park FROM tiles ORDER BY park")]

    def modes(self, park: str, version: str) -> list[str]:
        """The modes archived for this version. Tokyo has two; everything else
        has the one empty mode."""
        return [r["mode"] for r in self.db.execute(
            "SELECT DISTINCT mode FROM tiles WHERE park=? AND version=? ORDER BY mode",
            (park, version))]

    def zoom_levels(self, park: str, version: str, mode: str = "") -> list[int]:
        return [r["z"] for r in self.db.execute(
            "SELECT DISTINCT z FROM tiles WHERE park=? AND version=? AND mode=? "
            "ORDER BY z", (park, version, mode))]

    def changed_in(
        self, park: str, version: str, mode: str, z: int,
        x_from: int, x_to: int, y_from: int, y_to: int,
    ) -> set[tuple[int, int]]:
        """The tiles this version holds in its own folder: what it changed.

        `stored_in = version` is exactly the test, and it is the same one the
        library uses to decide whether to write a file at all: a tile whose
        bytes matched an earlier version was recorded against that version's
        copy instead. The oldest version archived therefore "changed"
        everything, having nothing behind it to differ from.
        """
        return {
            (r["x"], r["y"])
            for r in self.db.execute(
                "SELECT x, y FROM tiles "
                "WHERE park=? AND version=? AND mode=? AND z=? AND stored_in = version "
                "AND x BETWEEN ? AND ? AND y BETWEEN ? AND ?",
                (park, version, mode, z, x_from, x_to, y_from, y_to),
            )
        }

    def count_changed(self, park: str, version: str, mode: str, z: int) -> int:
        row = self.db.execute(
            "SELECT COUNT(*) AS n FROM tiles "
            "WHERE park=? AND version=? AND mode=? AND z=? AND stored_in = version",
            (park, version, mode, z),
        ).fetchone()
        return row["n"] if row else 0

    def count_tiles(self, park: str, version: str, mode: str, z: int) -> int:
        """How many tiles this zoom holds. Counted by the database, which does
        not have to build a row object per tile to do it."""
        row = self.db.execute(
            "SELECT COUNT(*) AS n FROM tiles "
            "WHERE park=? AND version=? AND mode=? AND z=?",
            (park, version, mode, z),
        ).fetchone()
        return row["n"] if row else 0

    def extent(
        self, park: str, version: str, mode: str, z: int
    ) -> tuple[int, int, int, int] | None:
        """``(minX, maxX, minY, maxY)`` of this zoom, or None if it holds none."""
        row = self.db.execute(
            "SELECT MIN(x) AS min_x, MAX(x) AS max_x, MIN(y) AS min_y, MAX(y) AS max_y "
            "FROM tiles WHERE park=? AND version=? AND mode=? AND z=?",
            (park, version, mode, z),
        ).fetchone()
        if row is None or row["min_x"] is None:
            return None
        return row["min_x"], row["max_x"], row["min_y"], row["max_y"]

    def tiles_in(
        self, park: str, version: str, mode: str, z: int,
        x_from: int, x_to: int, y_from: int, y_to: int,
    ) -> list[tuple[int, int, str]]:
        """``(x, y, relpath)`` for the tiles in a rectangle of one zoom.

        relpath is where the bytes actually are, which for most tiles is some
        earlier version's folder -- that is the whole point of the library,
        and it means a reader never has to know which.
        """
        return [
            (r["x"], r["y"], r["relpath"])
            for r in self.db.execute(
                "SELECT x, y, relpath FROM tiles "
                "WHERE park=? AND version=? AND mode=? AND z=? "
                "AND x BETWEEN ? AND ? AND y BETWEEN ? AND ?",
                (park, version, mode, z, x_from, x_to, y_from, y_to),
            )
        ]

    def forget_conditional(self, park: str | None = None) -> int:
        """Drop every tile that was recorded on a server's word alone.

        The way back from a server whose "not modified" cannot be trusted.
        Only those rows go: tiles actually downloaded, and the files on disk,
        are untouched, so re-running asks for exactly what is in doubt.
        """
        if park:
            cursor = self.db.execute(
                "DELETE FROM tiles WHERE conditional = 1 AND park = ?", (park,))
        else:
            cursor = self.db.execute("DELETE FROM tiles WHERE conditional = 1")
        self.db.commit()
        return cursor.rowcount

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    # -- handing the tree to something else --------------------------------

    def export_index(self, park: str | None = None) -> dict[str, Any]:
        """A JSON view of where everything is, for a reader that is not SQLite.

        Grouped by park, version and zoom, with tiles as ``[x, y, relpath]``.
        Fine for one park's worth; the catalogue itself is the right thing to
        query for a whole library.
        """
        where, params = ("WHERE park = ?", (park,)) if park else ("", ())
        out: dict[str, Any] = {"root": str(self.root), "generated": utcnow(), "parks": {}}
        for row in self.db.execute(
            f"SELECT park, version, mode, z, x, y, relpath FROM tiles {where} "
            "ORDER BY park, version, mode, z, x, y", params
        ):
            park_entry = out["parks"].setdefault(row["park"], {})
            version_entry = park_entry.setdefault(row["version"], {})
            mode_entry = version_entry.setdefault(row["mode"] or "default", {})
            mode_entry.setdefault(str(row["z"]), []).append(
                [row["x"], row["y"], row["relpath"]]
            )
        return out


class LibraryWriter(TileWriter):
    """Writes into a shared library tree, storing only what is new.

    Layout is ``{root}/{park}/{version}/{z}/{x}/{y}.jpg`` -- the park, then the
    server id, then the tile path as the server lays it out.
    """

    #: The catalogue knows what is held, including tiles stored under another
    #: version, which the filesystem alone cannot tell you.
    verifies_existing = True

    def __init__(
        self,
        output: Path,
        plan: JobPlan,
        catalogue: Catalogue | None = None,
        snapshot_date: str | None = None,
        delivery: Any = None,
    ) -> None:
        super().__init__(output, plan)
        #: Set when working on this computer: files are written here and it
        #: moves them to the library.
        self.delivery = delivery
        # `output` is the library root, shared by every park and version.
        self.catalogue = catalogue or Catalogue(self.output)
        self.park = plan.park.park_id
        self.version = archive_version(plan, snapshot_date)
        self.root = self.catalogue.root / self.park / self.version
        self._made: set[Path] = set()
        self._pending = 0
        self.stored = 0
        self.shared = 0
        self.shared_bytes = 0
        #: Tiles the server confirmed unchanged without sending them.
        self.unchanged = 0
        self.unchanged_bytes = 0

    @property
    def congested(self) -> bool:
        return self.delivery is not None and self.delivery.congested

    def _put(self, relpath: str, data: bytes) -> None:
        """Write a file into the library, by way of this computer if we can."""
        base = self.delivery.workspace.spool if self.delivery else self.catalogue.root
        path = base / relpath
        if path.parent not in self._made:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._made.add(path.parent)
        # Written via a temporary and renamed, so an interrupt can never leave
        # a half-written JPEG that a later run treats as valid.
        tmp = path.with_name(path.name + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)
        if self.delivery:
            self.delivery.add(relpath, len(data))

    def commit(self) -> None:
        self.catalogue.commit()
        self._pending = 0

    def open(self) -> None:
        if self.delivery is None:
            self.root.mkdir(parents=True, exist_ok=True)
        self.catalogue.begin_version(self.park, self.version, self.plan.version.label)

    def _relpath(self, z: int, x: int, y: int, mode: str, version: str) -> str:
        return f"{self.park}/{version}/{self.tile_relpath(z, x, y, mode)}"

    def write_tile(
        self, z: int, x: int, y: int, mode: str, data: bytes,
        etag: str | None = None,
    ) -> None:
        digest = hashlib.sha256(data).hexdigest()
        existing = self.catalogue.find_existing(self.park, mode, z, x, y, digest)

        if existing is not None:
            # Identical bytes are already on disk under an earlier version. Point
            # at them rather than writing a second copy -- that is the whole
            # point of the tree, and it is also why this version's folder is
            # allowed to look sparse.
            self.catalogue.record(TileRecord(
                self.park, self.version, mode, z, x, y, digest, len(data),
                existing["stored_in"], existing["relpath"], etag,
            ))
            self.shared += 1
            self.shared_bytes += len(data)
        else:
            relpath = self._relpath(z, x, y, mode, self.version)
            self._put(relpath, data)
            self.catalogue.record(TileRecord(
                self.park, self.version, mode, z, x, y, digest, len(data),
                self.version, relpath, etag,
            ))
            self.stored += 1

        # Batched, because committing per tile turns a download into a
        # fsync benchmark.
        self._pending += 1
        if self._pending >= 500:
            self.catalogue.commit()
            self._pending = 0

    def unchanged_candidate(self, z: int, x: int, y: int, mode: str):
        """The row to ask the server about, or None if nothing holds this tile."""
        return self.catalogue.unchanged_candidate(self.park, mode, z, x, y)

    def write_unchanged(
        self, z: int, x: int, y: int, mode: str, candidate, etag: str | None = None
    ) -> int:
        """Record a tile the server said has not changed, without fetching it.

        `candidate` is the row whose validator was sent. A 304 against it
        means these bytes are those bytes, so the tile is filed exactly as the
        dedup path would have filed it -- same hash, same file -- except that
        nothing came down the wire. Returns the bytes not transferred.

        Marked `conditional`, because the hash here is believed rather than
        computed, and the difference matters if a server ever lies.
        """
        self.catalogue.record(TileRecord(
            self.park, self.version, mode, z, x, y,
            candidate["sha256"], candidate["bytes"],
            candidate["stored_in"], candidate["relpath"],
            etag or candidate["etag"], True,
        ))
        self.shared += 1
        self.shared_bytes += candidate["bytes"]
        self.unchanged += 1
        self.unchanged_bytes += candidate["bytes"]

        self._pending += 1
        if self._pending >= 500:
            self.catalogue.commit()
            self._pending = 0
        return candidate["bytes"]

    def held(self, mode: str) -> set[tuple[int, int, int]]:
        """Every position of this version the catalogue has a tile for."""
        return {
            (row["z"], row["x"], row["y"])
            for row in self.catalogue.db.execute(
                "SELECT z, x, y FROM tiles WHERE park=? AND version=? AND mode=?",
                (self.park, self.version, mode),
            )
        }

    def has_tile(self, z: int, x: int, y: int, mode: str) -> bool:
        return self.catalogue.has(self.park, self.version, mode, z, x, y)

    def finalize(self, manifest: dict[str, Any], *, complete: bool = True) -> Path:
        from .writers import dump_manifest

        self.catalogue.commit()
        manifest = dict(manifest)
        manifest["library"] = {
            "root": str(self.catalogue.root),
            "catalogue": CATALOGUE_NAME,
            "tilesStored": self.stored,
            "tilesSharedWithEarlierVersions": self.shared,
            "bytesSavedBySharing": self.shared_bytes,
        }
        self._put(f"{self.park}/{self.version}/{MANIFEST_NAME}", dump_manifest(manifest))
        self.catalogue.finish_version(self.park, self.version, manifest, complete)
        return self.root

    def abort(self) -> None:
        self.catalogue.commit()


def iter_tiles(catalogue: Catalogue, park: str, version: str) -> Iterator[TileRecord]:
    for row in catalogue.db.execute(
        "SELECT * FROM tiles WHERE park = ? AND version = ? ORDER BY z, x, y",
        (park, version),
    ):
        yield TileRecord(
            row["park"], row["version"], row["mode"], row["z"], row["x"], row["y"],
            row["sha256"], row["bytes"], row["stored_in"], row["relpath"],
        )


def human_saving(stats: Iterable[dict[str, Any]]) -> dict[str, int]:
    total_logical = sum(row["logical_bytes"] or 0 for row in stats)
    total_stored = sum(row["stored_bytes"] or 0 for row in stats)
    return {
        "logicalBytes": total_logical,
        "storedBytes": total_stored,
        "savedBytes": total_logical - total_stored,
    }


# ---------------------------------------------------------------------------
# checking the tree against the catalogue
# ---------------------------------------------------------------------------


@dataclass
class LibraryAudit:
    """What is on disk, set against what the catalogue says should be.

    Downloading versions out of order wastes nothing -- dedup is by content
    hash, so each distinct (position, bytes) is stored once whatever the order
    -- but an interrupted run can still leave litter. Catalogue rows are
    committed in batches, so a run cut off between commits leaves tile files
    nothing points at, and a write cut off mid-rename leaves a `.part`.
    """

    root: Path
    files: int = 0
    bytes: int = 0
    #: On disk, with no catalogue row pointing at them.
    orphans: list[Path] = field(default_factory=list)
    orphan_bytes: int = 0
    #: Half-written tiles from a run that stopped mid-rename.
    partial: list[Path] = field(default_factory=list)
    partial_bytes: int = 0
    #: Catalogue rows whose file is not there. Nothing to delete; a warning.
    missing: list[str] = field(default_factory=list)

    @property
    def reclaimable(self) -> int:
        return self.orphan_bytes + self.partial_bytes

    @property
    def removable(self) -> int:
        return len(self.orphans) + len(self.partial)

    @property
    def tidy(self) -> bool:
        return not self.removable and not self.missing


def _is_ours(name: str) -> bool:
    """A file in a library tree that is not a tile and must never be swept up.

    A job's resume record sits beside the version it belongs to, so it looks
    like litter to anything that only knows about tiles.
    """
    return (
        name == MANIFEST_NAME
        or name.startswith(CATALOGUE_NAME)
        or STATE_SUFFIX in name
        or name == ".park-tile-library"
    )


def audit_library(root: Path, catalogue: Catalogue | None = None) -> LibraryAudit:
    """Walk the tree and compare it with the catalogue.

    Reads every filename but no tile contents, so the cost is one directory
    walk rather than one of the archive.
    """
    import os

    root = Path(root)
    audit = LibraryAudit(root=root)
    owned = catalogue is None
    catalogue = catalogue or Catalogue(root)
    waiting = catalogue.waiting
    try:
        referenced = {
            row["relpath"]
            for row in catalogue.db.execute("SELECT DISTINCT relpath FROM tiles")
        }
    finally:
        if owned:
            catalogue.close()

    seen: set[str] = set()
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if _is_ours(name):
                continue
            path = Path(folder) / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            audit.files += 1
            audit.bytes += size
            if name.endswith(".part"):
                audit.partial.append(path)
                audit.partial_bytes += size
                continue
            relpath = path.relative_to(root).as_posix()
            if relpath in referenced:
                seen.add(relpath)
            else:
                audit.orphans.append(path)
                audit.orphan_bytes += size

    # One still waiting on this computer is late, not lost.
    audit.missing = sorted(
        relpath for relpath in referenced - seen
        if waiting is None or not (waiting / relpath).is_file()
    )
    return audit


def tidy_library(audit: LibraryAudit) -> int:
    """Delete the litter the audit found. Returns the bytes freed.

    Only files nothing points at: every tile the catalogue knows about, and
    every manifest, is left exactly where it is.
    """
    freed = 0
    for path in list(audit.orphans) + list(audit.partial):
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError:
            continue
        freed += size
    return freed


def compact_catalogue(root: Path, database: Path | None = None) -> int:
    """VACUUM the catalogue, returning the bytes it gave back.

    Deleting rows leaves the file the size it was; this is what hands the
    space back after a tidy-up or a dropped set of conditional records.
    """
    path = Path(database) if database else Path(root) / CATALOGUE_NAME
    before = path.stat().st_size if path.is_file() else 0
    catalogue = Catalogue(root, path=path)
    try:
        catalogue.db.commit()
        catalogue.db.execute("VACUUM")
    finally:
        catalogue.close()
    after = path.stat().st_size if path.is_file() else 0
    return max(0, before - after)

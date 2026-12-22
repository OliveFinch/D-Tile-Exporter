"""Working on this computer's own drive, and keeping only results on the library's.

A library usually lives on an external or a network drive, which is the right
place to keep it and a poor place to work. The catalogue is a database that is
read and written for every tile; SQLite's write-ahead log is not supported on
network filesystems at all; and a drive that stops answering used to take the
whole download with it, because the tile was written by the thread doing the
downloading.

So a job works in a folder on the computer's own drive:

    <work folder>/<library id>/
      workspace.json          what this copy was made from, and whether it has
                              anything the library does not
      catalogue-<n>.sqlite    the working copy of the catalogue
      tiles/wdw/105/...       new tiles waiting to be moved to the library
      state/wdw/105...        resume records

New tiles go to the library in the background, a few at a time, on threads that
are allowed to block. The catalogue goes back whole when the job ends, written
beside the old one and swapped in, so the library never holds half of one. It
goes last: a published catalogue only ever names tiles that are already there.

This is a work folder and not a temporary one on purpose. Until the catalogue
has been published it is the only record of what was downloaded, so it must not
be somewhere the system feels free to empty.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import shutil
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .errors import TilearcError
from .library import CATALOGUE_NAME, Catalogue

#: Identifies a library wherever it is mounted, and proves the drive that is
#: there now is the one the work belongs to.
MARKER_NAME = ".park-tile-library"
NOTE_NAME = "workspace.json"

#: How much may wait on this computer before downloading pauses, and how much
#: of its disk is never touched.
MAX_WAITING_BYTES = 4 * 1024**3
KEEP_FREE_BYTES = 2 * 1024**3
#: Tiles are small, so moving them is mostly waiting for the drive to say yes.
MOVERS = 4
#: How long the library may make no progress at all before the end of a job
#: stops waiting for it.
PATIENCE = 60.0

_CHUNK = 4 * 1024 * 1024
#: Filesystems round modification times, some to two seconds.
_MTIME_SLACK = 3.0


class WorkspaceUnavailable(TilearcError):
    """There is no working locally here; the caller may work directly instead."""


class WorkStopped(TilearcError):
    """Someone pressed stop while a file was being copied."""


Busy = Callable[[str], None]


def _quiet(_message: str) -> None:
    pass


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _wal(path: Path) -> Path:
    return path.with_name(path.name + "-wal")


def _remove_database(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _copy(source: Path, target: Path, tick: Callable[[int], None]) -> None:
    with open(source, "rb") as src, open(target, "wb") as dst:
        while chunk := src.read(_CHUNK):
            dst.write(chunk)
            tick(len(chunk))
        dst.flush()
        os.fsync(dst.fileno())


def library_id(root: Path) -> str | None:
    try:
        value = json.loads((Path(root) / MARKER_NAME).read_text("utf-8"))["id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    # It becomes a folder name, and the file came off a drive.
    try:
        return uuid.UUID(str(value)).hex
    except ValueError:
        return None


def _stamp(path: Path) -> dict[str, Any] | None:
    """What identifies the catalogue on the library right now."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    generation = None
    try:
        # immutable: no locks and no -shm file, which a network drive may refuse.
        db = sqlite3.connect(f"{path.resolve().as_uri()}?immutable=1", uri=True)
        try:
            row = db.execute("SELECT value FROM meta WHERE key='generation'").fetchone()
            generation = row[0] if row else None
        finally:
            db.close()
    except sqlite3.Error:
        pass
    return {"generation": generation, "size": info.st_size, "mtime": info.st_mtime}


class Workspace:
    """The local working copy of one library."""

    def __init__(self, root: Path, base: Path, ident: str) -> None:
        self.root = Path(root)
        self.home = Path(base) / ident
        self.id = ident
        self.spool = self.home / "tiles"
        self.states = self.home / "state"
        self._note = self._read_note()

    # -- the note ----------------------------------------------------------

    def _read_note(self) -> dict[str, Any]:
        try:
            note = json.loads((self.home / NOTE_NAME).read_text("utf-8"))
            return note if isinstance(note, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_note(self, **changes: Any) -> None:
        self._note = {**self._read_note(), **changes, "root": str(self.root)}
        self.home.mkdir(parents=True, exist_ok=True)
        target = self.home / NOTE_NAME
        part = target.with_name(NOTE_NAME + ".part")
        with open(part, "w", encoding="utf-8") as handle:
            json.dump(self._note, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, target)

    @property
    def database(self) -> Path | None:
        name = self._note.get("catalogue")
        path = self.home / name if name else None
        return path if path is not None and path.is_file() else None

    @property
    def unsaved(self) -> bool:
        """True while this computer holds something the library does not."""
        return bool(self._note.get("dirty")) and self.database is not None

    def mark_unsaved(self) -> None:
        if not self._note.get("dirty"):
            self._write_note(dirty=True)

    def _matches_library(self) -> bool:
        published = self.root / CATALOGUE_NAME
        # A log left beside it holds changes this copy has never seen.
        if _size(_wal(published)):
            return False
        now = _stamp(published)
        if now is None:
            return False
        # A publish cut off between the swap and the note left this behind.
        if now["generation"] and now["generation"] == self._note.get("publishing"):
            return True
        then = self._note.get("base")
        return bool(
            then
            and now["generation"] == then["generation"]
            and now["size"] == then["size"]
            and abs(now["mtime"] - then["mtime"]) <= _MTIME_SLACK
        )

    # -- finding one -------------------------------------------------------

    @classmethod
    def find(cls, root: Path, base: Path) -> "Workspace | None":
        """The working copy to read from, if there is one worth reading.

        None means the library's own catalogue is the better answer: nothing
        has been copied here, or it has been changed since by something else.
        """
        ident = library_id(root)
        if ident is None:
            return None
        workspace = cls(root, base, ident)
        if workspace.database is None:
            return None
        if workspace.unsaved or workspace._matches_library():
            return workspace
        return None

    @classmethod
    def prepare(
        cls, root: Path, base: Path, *,
        busy: Busy = _quiet, stopped: Callable[[], bool] = lambda: False,
        log: Busy = _quiet,
    ) -> "Workspace":
        """Get a working copy ready to be written to, copying if need be."""
        root, base = Path(root), Path(base)
        root.mkdir(parents=True, exist_ok=True)
        ident = library_id(root)
        if ident is None:
            ident = uuid.uuid4().hex
            (root / MARKER_NAME).write_text(json.dumps({
                "id": ident,
                "about": "Identifies this tile library to Park Tile Archiver. "
                         "Leave it here.",
            }), "utf-8")

        workspace = cls(root, base, ident)
        published = root / CATALOGUE_NAME
        try:
            workspace.home.mkdir(parents=True, exist_ok=True)
            if not published.is_file():
                if not workspace._still_describes_library():
                    workspace._clear()
                    workspace._adopt_empty()
            elif workspace.database is None or not workspace._matches_library():
                workspace._import(published, busy, stopped, log)
            workspace._drop_old_copies()
            workspace.mark_unsaved()
        except (OSError, sqlite3.Error) as exc:
            raise WorkspaceUnavailable(str(exc)) from exc
        return workspace

    def _still_describes_library(self) -> bool:
        """The library has no catalogue. Is ours still about what is there?

        Either it has never been published, or it was deleted -- on its own, in
        which case this copy is what saves it, or along with every tile, in
        which case this copy would have new downloads "already held".
        """
        if self.database is None:
            return False
        catalogue = Catalogue(self.root, path=self.database, waiting=self.spool)
        try:
            for row in catalogue.versions():
                tile = catalogue.db.execute(
                    "SELECT relpath FROM tiles WHERE park=? AND version=? LIMIT 1",
                    (row["park"], row["version"]),
                ).fetchone()
                if tile and catalogue.locate(tile["relpath"]).is_file():
                    return True
        finally:
            catalogue.close()
        return False

    def _clear(self) -> None:
        for folder in (self.spool, self.states):
            shutil.rmtree(folder, ignore_errors=True)

    def _new_name(self) -> Path:
        # A new name every time rather than replacing the file: another tab may
        # have the old one open, and SQLite cannot survive its database being
        # swapped underneath it.
        return self.home / f"catalogue-{time.time_ns()}.sqlite"

    def _adopt_empty(self) -> None:
        fresh = self._new_name()
        Catalogue(self.root, path=fresh).close()
        self._write_note(catalogue=fresh.name, base=None, publishing=None, dirty=True)

    def _drop_old_copies(self) -> None:
        keep = self._note.get("catalogue")
        for path in self.home.glob("catalogue-*.sqlite"):
            if path.name != keep:
                try:
                    _remove_database(path)
                except OSError:
                    pass  # still open somewhere; next time

    def _import(
        self, published: Path, busy: Busy, stopped: Callable[[], bool], log: Busy
    ) -> None:
        ours = self.database if self.unsaved else None
        total = _size(published) + _size(_wal(published))
        free = shutil.disk_usage(self.home).free
        if free < total + KEEP_FREE_BYTES:
            raise WorkspaceUnavailable(
                f"the catalogue is {total / 1024**3:.1f} GB and this computer's "
                f"drive has {free / 1024**3:.1f} GB free"
            )

        stamp = _stamp(published)
        fresh = self._new_name()
        done = 0

        def tick(count: int) -> None:
            nonlocal done
            if stopped():
                raise WorkStopped("Stopped while copying the catalogue to this computer.")
            done += count
            busy(f"Copying the catalogue to this computer — "
                 f"{done / max(total, 1) * 100:.0f}% of {total / 1024**2:,.0f} MB")

        try:
            _copy(published, fresh, tick)
            # A run that was killed leaves its last changes in the log, and
            # SQLite folds them in when the copy is opened.
            if _size(_wal(published)):
                _copy(_wal(published), _wal(fresh), tick)
            catalogue = Catalogue(self.root, path=fresh)
            try:
                if ours is not None:
                    log("This library was changed elsewhere while this computer "
                        "held unsaved work; combining the two.")
                    _merge(catalogue, ours, self.root)
            finally:
                catalogue.close()
        except BaseException:
            _remove_database(fresh)
            raise

        if ours is None:
            # Resume records belong to the copy they were made with.
            shutil.rmtree(self.states, ignore_errors=True)
        self._write_note(
            catalogue=fresh.name, base=stamp, publishing=None, dirty=ours is not None
        )

    # -- using it ----------------------------------------------------------

    def open_catalogue(self) -> Catalogue:
        if self.database is None:
            raise WorkspaceUnavailable("there is no working copy of the catalogue")
        return Catalogue(self.root, path=self.database, waiting=self.spool)

    def local_state(self, path: Path) -> Path:
        """Where a resume record that belongs at `path` is kept while working."""
        try:
            return self.states / Path(path).relative_to(self.root)
        except ValueError:
            return Path(path)  # somewhere the user chose; leave it there

    def bring_state(self, path: Path) -> Path:
        """`local_state`, fetched from the library if it is only there."""
        local = self.local_state(path)
        if local != Path(path) and not local.is_file() and Path(path).is_file():
            local.parent.mkdir(parents=True, exist_ok=True)
            if _size(_wal(Path(path))):
                shutil.copyfile(_wal(Path(path)), _wal(local))
            shutil.copyfile(path, local)
        return local

    def reachable(self) -> bool:
        """The library's drive is there, and it is the right one."""
        return library_id(self.root) == self.id

    def waiting(self) -> list[tuple[str, int]]:
        """``(relpath, bytes)`` for tiles not yet moved to the library."""
        found = []
        for folder, _dirs, names in os.walk(self.spool):
            for name in names:
                path = Path(folder) / name
                if name.endswith(".part"):
                    path.unlink(missing_ok=True)  # cut off mid-write
                    continue
                found.append((path.relative_to(self.spool).as_posix(), _size(path)))
        return found

    # -- giving it back ----------------------------------------------------

    def publish(
        self, *, busy: Busy = _quiet, stopped: Callable[[], bool] = lambda: False
    ) -> None:
        """Put the catalogue and the resume records on the library's drive.

        Only once every tile it names is there. Written alongside and swapped
        in, so being cut off leaves the library with its previous one.
        """
        if not self.reachable():
            raise OSError(f"{self.root} is not there")
        database = self.database
        if database is None:
            return
        generation = uuid.uuid4().hex
        published = self.root / CATALOGUE_NAME
        fresh = self.root / f"{CATALOGUE_NAME}.new"
        fresh.unlink(missing_ok=True)

        def tick(_status: int, remaining: int, total: int) -> None:
            if stopped():
                raise WorkStopped("Stopped while saving the catalogue to the library.")
            busy(f"Saving the catalogue to the library — "
                 f"{(total - remaining) / max(total, 1) * 100:.0f}%")

        source = sqlite3.connect(database)
        try:
            source.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('generation', ?)",
                (generation,),
            )
            source.commit()
            self._write_note(publishing=generation)
            # No locking and no journal: nobody else knows this name yet, a
            # network drive may offer neither, and a failure throws it away.
            vfs = "win32-none" if os.name == "nt" else "unix-none"
            target = sqlite3.connect(
                f"file:{_uri_path(fresh)}?vfs={vfs}", uri=True
            )
            try:
                target.execute("PRAGMA journal_mode=OFF")
                target.execute("PRAGMA synchronous=OFF")
                source.backup(target, pages=2048, progress=tick, sleep=0)
            finally:
                target.close()
        except BaseException:
            try:
                _remove_database(fresh)
            except OSError:
                pass
            raise
        finally:
            source.close()

        with open(fresh, "rb+") as handle:
            os.fsync(handle.fileno())
        # Before the swap, never after: a log from the old catalogue would be
        # replayed into the new one. What it held is in this copy already.
        for suffix in ("-wal", "-shm"):
            published.with_name(published.name + suffix).unlink(missing_ok=True)
        os.replace(fresh, published)

        for local in self.states.rglob("*.sqlite"):
            target_path = self.root / local.relative_to(self.states)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            part = target_path.with_name(target_path.name + ".part")
            shutil.copyfile(local, part)
            _wal(target_path).unlink(missing_ok=True)
            os.replace(part, target_path)

        self._write_note(base=_stamp(published), publishing=None, dirty=False)


def _uri_path(path: Path) -> str:
    return path.resolve().as_uri().removeprefix("file:")


def _merge(catalogue: Catalogue, ours: Path, root: Path) -> None:
    """Add what `ours` recorded and the library's own catalogue does not have."""
    Catalogue(root, path=ours).close()  # bring its columns up to date
    catalogue.db.execute("ATTACH DATABASE ? AS ours", (str(ours),))
    try:
        for table in ("versions", "tiles", "absent"):
            columns = ", ".join(
                row["name"] for row in catalogue.db.execute(f"PRAGMA table_info({table})")
            )
            catalogue.db.execute(
                f"INSERT OR IGNORE INTO main.{table} ({columns}) "
                f"SELECT {columns} FROM ours.{table}"
            )
        catalogue.db.commit()
    finally:
        catalogue.db.rollback()
        catalogue.db.execute("DETACH DATABASE ours")


# ---------------------------------------------------------------------------
# moving tiles to the library while the download carries on
# ---------------------------------------------------------------------------


class Delivery:
    """Moves finished tiles from this computer to the library's drive.

    On threads of its own, because writing to a drive that has gone away blocks
    for as long as it likes and cannot be interrupted. They are daemon threads
    for the same reason: a wedged one must not keep the app from closing.
    """

    def __init__(
        self, workspace: Workspace, *, log: Busy = _quiet,
        movers: int = MOVERS, max_waiting: int = MAX_WAITING_BYTES,
        retry_after: float = 5.0,
    ) -> None:
        self.workspace = workspace
        self.log = log
        self.max_waiting = max_waiting
        self.retry_after = retry_after
        self._movers = movers
        self._queue: queue.Queue[tuple[str, int]] = queue.Queue()
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._files = 0
        self._bytes = 0
        self._moved = 0
        self._trouble = False
        self._seen_at = 0.0
        self._space_checked = 0.0
        self._short_of_space = False

    def start(self) -> None:
        left = self.workspace.waiting()
        for relpath, size in left:
            self.add(relpath, size)
        if left:
            self.log(f"Moving {len(left):,} tiles left over from last time to the library.")
        for number in range(self._movers):
            threading.Thread(
                target=self._run, name=f"tile-mover-{number}", daemon=True
            ).start()

    def stop(self) -> None:
        self._closing.set()

    def add(self, relpath: str, size: int) -> None:
        with self._lock:
            self._files += 1
            self._bytes += size
        self._queue.put((relpath, size))

    @property
    def files(self) -> int:
        return self._files

    @property
    def moved(self) -> int:
        return self._moved

    @property
    def congested(self) -> bool:
        """True when downloading should wait for the library to catch up."""
        now = time.monotonic()
        if now - self._space_checked > 2.0:
            self._space_checked = now
            try:
                free = shutil.disk_usage(self.workspace.home).free
                self._short_of_space = free < KEEP_FREE_BYTES
            except OSError:
                pass
        return self._files > 0 and (
            self._bytes >= self.max_waiting or self._short_of_space
        )

    def _run(self) -> None:
        while not self._closing.is_set():
            try:
                relpath, size = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._move(relpath)
            except OSError as exc:
                self._queue.put((relpath, size))
                self._seen_at = 0.0
                with self._lock:
                    first, self._trouble = not self._trouble, True
                if first:
                    self.log(
                        f"Cannot write to the library ({exc}). Tiles are being "
                        f"kept on this computer and will be moved when it is back."
                    )
                self._closing.wait(self.retry_after)
                continue
            with self._lock:
                self._files -= 1
                self._bytes -= size
                self._moved += 1
                recovered, self._trouble = self._trouble, False
            if recovered:
                self.log("The library is answering again.")

    def _move(self, relpath: str) -> None:
        source = self.workspace.spool / relpath
        try:
            before = source.stat()
            data = source.read_bytes()
        except FileNotFoundError:
            return  # already moved
        # Asked again every couple of seconds, not once: with the drive gone its
        # path can be an ordinary empty folder on this one.
        if time.monotonic() - self._seen_at > 2.0:
            if not self.workspace.reachable():
                raise OSError(f"{self.workspace.root} is not there")
            self._seen_at = time.monotonic()

        target = self.workspace.root / relpath
        part = target.with_name(target.name + ".part")
        try:
            part.write_bytes(data)
        except FileNotFoundError:
            if not self.workspace.reachable():
                raise
            target.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(data)
        os.replace(part, target)

        try:
            after = source.stat()
            if (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns):
                source.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# the end of a job
# ---------------------------------------------------------------------------


async def off_loop(fn: Callable[[], Any], *, abandon: Callable[[], bool] = lambda: False):
    """Run something that may block for ever, without letting it block us.

    Not the loop's own executor: that one is joined at shutdown, which would
    wait for precisely the thread this exists not to wait for.
    """
    outcome: dict[str, Any] = {}
    finished = threading.Event()

    def run() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            finished.set()

    threading.Thread(target=run, name="library-io", daemon=True).start()
    while not finished.is_set():
        if abandon():
            raise WorkStopped("The library's drive is not answering.")
        await asyncio.sleep(0.02)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


async def open_workspace(
    root: Path, base: Path | None, *,
    log: Busy = _quiet, busy: Busy = _quiet,
    stopped: Callable[[], bool] = lambda: False,
) -> tuple[Workspace, Delivery] | None:
    """A working copy with its movers running, or None to work directly."""
    if base is None:
        return None
    try:
        workspace = await off_loop(
            lambda: Workspace.prepare(root, base, busy=busy, stopped=stopped, log=log)
        )
        delivery = Delivery(workspace, log=log)
        await off_loop(delivery.start)
    except WorkspaceUnavailable as exc:
        log(f"Working directly on the library's drive: {exc}.")
        return None
    return workspace, delivery


@dataclass
class Settled:
    saved: bool
    #: Tiles still on this computer.
    waiting: int = 0
    reason: str = ""


async def settle(
    workspace: Workspace, delivery: Delivery, *,
    hurry: Callable[[], bool] = lambda: False,
    busy: Busy = _quiet, patience: float = PATIENCE,
) -> Settled:
    """Finish moving tiles, then publish the catalogue that names them.

    Giving up loses nothing: whatever has not gone stays here, marked unsaved,
    and goes with the next job or when asked to.
    """
    moved, since = delivery.moved, time.monotonic()
    while delivery.files:
        if hurry():
            return Settled(False, delivery.files, "stopped")
        if delivery.moved != moved:
            moved, since = delivery.moved, time.monotonic()
            busy(f"Moving tiles to the library — {delivery.files:,} to go")
        elif time.monotonic() - since > patience:
            return Settled(False, delivery.files, "the library's drive is not answering")
        await asyncio.sleep(0.05)

    last = time.monotonic()
    given_up = False

    def report(message: str) -> None:
        nonlocal last
        last = time.monotonic()
        busy(message)

    def abandon() -> bool:
        nonlocal given_up
        given_up = given_up or time.monotonic() - last > patience
        return given_up

    try:
        await off_loop(
            # Told to stop as well as left behind, so a drive that wakes up
            # later does not finish a save the app has moved on from.
            lambda: workspace.publish(busy=report, stopped=lambda: hurry() or given_up),
            abandon=abandon,
        )
    except (OSError, sqlite3.Error, WorkStopped) as exc:
        return Settled(False, 0, str(exc))
    return Settled(True)


def save_now(root: Path, base: Path, *, busy: Busy = _quiet, log: Busy = _quiet) -> Settled:
    """Send whatever is waiting on this computer to the library, without a job."""
    ident = library_id(root)
    workspace = Workspace(root, base, ident) if ident else None
    if workspace is None or not workspace.unsaved:
        return Settled(True)

    async def run() -> Settled:
        # Another computer may have published since; this folds that in.
        ready = await off_loop(lambda: Workspace.prepare(root, base, busy=busy, log=log))
        delivery = Delivery(ready, log=log)
        delivery.start()
        try:
            return await settle(ready, delivery, busy=busy)
        finally:
            delivery.stop()

    return asyncio.run(run())

"""The one chosen tile library, shared by every tab that reads it.

Three tabs want the same folder: the one that downloads into it, the one that
lists what it holds, and the one that draws it. Picking it three times was
three chances to point them at different places, and the folder is the slowest
thing in the app to open, so it was also three times the waiting.

So it is chosen once, here, and remembered between launches. Everything else
listens.

Nothing in this class touches the database. It owns a path and tells people
when it changes; opening a catalogue is left to whoever is going to read it,
on whatever thread they are reading from -- a sqlite connection belongs to the
thread that made it, and the whole point of moving these reads off the UI
thread is lost if they share one.
"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, QStandardPaths, Signal

from tilearc.library import CATALOGUE_NAME, Catalogue
from tilearc.workspace import Workspace

#: Where the chosen folder is remembered. Qt puts this somewhere sensible per
#: platform from the organisation and application names set in `app`.
SETTINGS_KEY = "library/root"


def work_folder() -> Path:
    """Where jobs work: this app's own folder, on the computer's own drive.

    Application Support on a Mac, and deliberately not a caches folder. Between
    a download and its catalogue reaching the library, this is the only record
    of it, and the system empties caches when it wants the space.
    """
    override = os.environ.get("TILEARC_WORK_FOLDER")
    if override:
        return Path(override)
    return Path(
        QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)
    ) / "Working files"


class LibrarySource(QObject):
    """The current library folder, and word when it changes."""

    changed = Signal(object)  # Path, or None when there is no library

    def __init__(self) -> None:
        super().__init__()
        self._root: Path | None = None
        #: True while a job is writing to the library.
        self.busy = False

    @property
    def root(self) -> Path | None:
        return self._root

    @property
    def has_catalogue(self) -> bool:
        return self._root is not None and holds_catalogue(self._root)

    def set_root(self, root: Path | str | None, *, remember: bool = True) -> None:
        resolved = Path(root).expanduser() if root else None
        if resolved == self._root:
            return
        self._root = resolved
        if remember:
            settings = QSettings()
            if resolved is None:
                settings.remove(SETTINGS_KEY)
            else:
                settings.setValue(SETTINGS_KEY, str(resolved))
        self.changed.emit(resolved)

    def restore(self) -> None:
        """Pick up the folder chosen last time, if it is still there.

        Silently ignores one that has gone -- an external drive left at home
        should leave the app usable, not stuck pointing at nothing.
        """
        stored = QSettings().value(SETTINGS_KEY)
        if not stored:
            return
        path = Path(str(stored))
        try:
            if not path.is_dir():
                return
        except OSError:
            return
        self.set_root(path, remember=False)

    def open_catalogue(self) -> Catalogue | None:
        """A connection for the caller's own thread, or None if there is none
        to open. The caller closes it."""
        if not self.has_catalogue:
            return None
        try:
            return open_library(self._root)
        except Exception:
            return None

    @property
    def unsaved(self) -> bool:
        """This computer has work the library's drive has not been given."""
        if self._root is None:
            return False
        workspace = Workspace.find(self._root, work_folder())
        return workspace is not None and workspace.unsaved


def holds_catalogue(root: Path) -> bool:
    return (
        (Path(root) / CATALOGUE_NAME).is_file()
        or Workspace.find(root, work_folder()) is not None
    )


def open_library(root: Path, *, to_change: bool = False) -> Catalogue:
    """The catalogue to use for this library: this computer's copy of it if
    that is current, and the library's own if not."""
    workspace = Workspace.find(root, work_folder())
    if workspace is None:
        return Catalogue(root)
    if to_change:
        workspace.mark_unsaved()
    return workspace.open_catalogue()

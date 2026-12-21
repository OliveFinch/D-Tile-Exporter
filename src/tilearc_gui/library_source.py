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

from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Signal

from tilearc.library import CATALOGUE_NAME, Catalogue

#: Where the chosen folder is remembered. Qt puts this somewhere sensible per
#: platform from the organisation and application names set in `app`.
SETTINGS_KEY = "library/root"


class LibrarySource(QObject):
    """The current library folder, and word when it changes."""

    changed = Signal(object)  # Path, or None when there is no library

    def __init__(self) -> None:
        super().__init__()
        self._root: Path | None = None

    @property
    def root(self) -> Path | None:
        return self._root

    @property
    def has_catalogue(self) -> bool:
        return self._root is not None and (self._root / CATALOGUE_NAME).is_file()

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
            return Catalogue(self._root)
        except Exception:
            return None

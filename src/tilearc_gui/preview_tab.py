"""The Preview tab: look at the map you have archived.

An archive you cannot look at is a folder of JPEGs you are taking on trust.
This draws them back into a map, reading the catalogue rather than the tree,
so a version shows its whole map and not just the tiles that changed in it --
which on disk is most of them missing.

Nothing here is loaded in bulk. A zoom level can hold 344,064 tiles, so the
canvas asks the catalogue only for the rectangle on screen and keeps a small
cache of decoded images; panning across z20 costs the same as panning across
z11.
"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, Qt, Signal, Slot
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from tilearc.library import CATALOGUE_NAME, Catalogue
from tilearc.versiondate import version_sort_key

from .pickers import dropped_directory

#: Disney's tiles are 256px. The canvas draws them at their own size: this is
#: an archive viewer, so a tile should look exactly like the file it came from.
TILE = 256

#: Decoded tiles kept in memory. A 2560x1440 viewport shows about 60, so this
#: is a few screens' worth of panning before anything is re-read.
CACHE_TILES = 400


class TileCanvas(QAbstractScrollArea):
    """A map of the archived tiles: drag to pan, wheel to zoom.

    A scroll area rather than a QGraphicsScene because the scene would want an
    item per tile, and there can be a third of a million of them. The
    scrollbars are hidden and do the bookkeeping only -- what you get is a map
    that moves under the hand, which is how anyone who has used a map expects
    it to work.
    """

    hovered = Signal(str)
    #: Wheel or double-click: how many levels, and the point to keep still.
    zoom_requested = Signal(int, object)

    def __init__(self) -> None:
        super().__init__()
        self.root: Path | None = None
        self.park = self.version = self.mode = ""
        self.zoom = 0
        self.extent: tuple[int, int, int, int] | None = None
        self.flip_rows = False
        self._cache: OrderedDict[tuple[int, int], QPixmap | None] = OrderedDict()
        # Held open rather than reopened per paint and per mouse-move. Each
        # open is only a millisecond, but at sixty repaints a second against a
        # library on an external disk that millisecond is the frame.
        self._catalogue: Catalogue | None = None
        #: Where a drag started, and the scroll offsets it started from.
        self._drag_from: QPoint | None = None
        self._drag_scroll = (0, 0)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.viewport().setBackgroundRole(self.backgroundRole())
        self.viewport().setCursor(Qt.OpenHandCursor)
        # The map is dragged, not scrolled. The bars still carry the offsets,
        # they are simply not something to aim at.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

    # -- what is being shown ------------------------------------------------

    def show_layer(
        self, root: Path | None, park: str, version: str, mode: str, zoom: int,
        extent: tuple[int, int, int, int] | None,
    ) -> None:
        if root != self.root:
            self._close_catalogue()
        self.root = root
        self.park, self.version, self.mode, self.zoom = park, version, mode, zoom
        self.extent = extent
        self._cache.clear()
        self._resize_scrollbars()
        self.viewport().update()

    def _close_catalogue(self) -> None:
        if self._catalogue is not None:
            try:
                self._catalogue.close()
            except Exception:
                pass
            self._catalogue = None

    def _open(self) -> Catalogue | None:
        if self._catalogue is None and self.root is not None:
            try:
                self._catalogue = Catalogue(self.root)
            except Exception:
                return None
        return self._catalogue

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        self._close_catalogue()
        super().closeEvent(event)

    def set_flip_rows(self, flip: bool) -> None:
        """Shanghai counts its rows up from the south (TMS), so its archive
        draws upside down unless the rows are reversed."""
        self.flip_rows = flip
        self._cache.clear()
        self.viewport().update()

    def _resize_scrollbars(self) -> None:
        if self.extent is None:
            self.horizontalScrollBar().setRange(0, 0)
            self.verticalScrollBar().setRange(0, 0)
            return
        min_x, max_x, min_y, max_y = self.extent
        width = (max_x - min_x + 1) * TILE
        height = (max_y - min_y + 1) * TILE
        self.horizontalScrollBar().setRange(0, max(0, width - self.viewport().width()))
        self.horizontalScrollBar().setPageStep(self.viewport().width())
        self.verticalScrollBar().setRange(0, max(0, height - self.viewport().height()))
        self.verticalScrollBar().setPageStep(self.viewport().height())

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        self._resize_scrollbars()

    def _origin(self) -> tuple[int, int]:
        """Where the map's top-left corner sits in the viewport.

        Every conversion between pixels and tiles goes through this, so a map
        smaller than the window can be centred in one place rather than in
        four that have to agree.
        """
        if self.extent is None:
            return 0, 0
        min_x, max_x, min_y, max_y = self.extent
        width = (max_x - min_x + 1) * TILE
        height = (max_y - min_y + 1) * TILE
        view = self.viewport()
        x = ((view.width() - width) // 2 if width < view.width()
             else -self.horizontalScrollBar().value())
        y = ((view.height() - height) // 2 if height < view.height()
             else -self.verticalScrollBar().value())
        return x, y

    # -- reading tiles ------------------------------------------------------

    def _pixmap(self, x: int, y: int, relpath: str) -> QPixmap | None:
        key = (x, y)
        hit = self._cache.get(key)
        if hit is not None or key in self._cache:
            self._cache.move_to_end(key)
            return hit
        pixmap = QPixmap(str(self.root / relpath)) if self.root else QPixmap()
        value = None if pixmap.isNull() else pixmap
        self._cache[key] = value
        while len(self._cache) > CACHE_TILES:
            self._cache.popitem(last=False)
        return value

    def visible_tiles(self) -> tuple[int, int, int, int] | None:
        """The tile rectangle currently on screen, in server coordinates."""
        if self.extent is None:
            return None
        min_x, max_x, min_y, max_y = self.extent
        ox, oy = self._origin()
        x_from = min_x + (-ox) // TILE
        y_from = min_y + (-oy) // TILE
        x_to = min_x + (self.viewport().width() - ox) // TILE
        y_to = min_y + (self.viewport().height() - oy) // TILE
        rows = (max(min_y, y_from), min(max_y, y_to))
        if self.flip_rows:
            # Reading bottom-up: the rows on screen are mirrored in the extent.
            rows = (max(min_y, min_y + max_y - y_to), min(max_y, min_y + max_y - y_from))
        return max(min_x, x_from), min(max_x, x_to), rows[0], rows[1]

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt's name
        painter = QPainter(self.viewport())
        painter.fillRect(self.viewport().rect(), self.palette().base())
        window = self.visible_tiles()
        if window is None or self.root is None:
            painter.setPen(QColor("#888888"))
            painter.drawText(
                self.viewport().rect(), Qt.AlignCenter,
                "Choose a library, a park and a version.",
            )
            return

        min_x, max_x, min_y, max_y = self.extent
        ox, oy = self._origin()
        catalogue = self._open()
        if catalogue is None:
            return
        found = catalogue.tiles_in(
            self.park, self.version, self.mode, self.zoom, *window
        )

        for x, y, relpath in found:
            pixmap = self._pixmap(x, y, relpath)
            if pixmap is None:
                continue
            row = (min_y + max_y - y) if self.flip_rows else y
            px = ox + (x - min_x) * TILE
            py = oy + (row - min_y) * TILE
            painter.drawPixmap(QRect(px, py, TILE, TILE), pixmap)

    # -- telling you what you are looking at --------------------------------

    def tile_at(self, px: int, py: int) -> tuple[int, int] | None:
        if self.extent is None:
            return None
        min_x, max_x, min_y, max_y = self.extent
        ox, oy = self._origin()
        x = min_x + (px - ox) // TILE
        row = min_y + (py - oy) // TILE
        y = (min_y + max_y - row) if self.flip_rows else row
        if not (min_x <= x <= max_x and min_y <= y <= max_y):
            return None
        return x, y

    # -- moving about -------------------------------------------------------
    # Zooming works in tile coordinates rather than pixels, because a tile at
    # z covers exactly four at z+1 whatever the extents are. Pixel space does
    # not scale so tidily: each zoom's extent is measured separately and its
    # top-left corner is wherever the map happens to start.

    def tile_point_at(self, px: int, py: int) -> tuple[float, float] | None:
        """The fractional tile coordinate under a point in the viewport."""
        if self.extent is None:
            return None
        min_x, max_x, min_y, max_y = self.extent
        ox, oy = self._origin()
        fx = min_x + (px - ox) / TILE
        row = min_y + (py - oy) / TILE
        fy = (min_y + max_y + 1 - row) if self.flip_rows else row
        return fx, fy

    def focus_on_tile(self, fx: float, fy: float, px: int, py: int) -> None:
        """Scroll so that tile coordinate lands under that point."""
        if self.extent is None:
            return
        min_x, max_x, min_y, max_y = self.extent
        row = (min_y + max_y + 1 - fy) if self.flip_rows else fy
        self.horizontalScrollBar().setValue(int((fx - min_x) * TILE) - px)
        self.verticalScrollBar().setValue(int((row - min_y) * TILE) - py)
        self.viewport().update()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if event.button() == Qt.LeftButton:
            self._drag_from = event.position().toPoint()
            self._drag_scroll = (
                self.horizontalScrollBar().value(),
                self.verticalScrollBar().value(),
            )
            self.viewport().setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt's name
        position = event.position().toPoint()
        if self._drag_from is not None:
            # The map follows the hand: drag right, the view moves left.
            start_h, start_v = self._drag_scroll
            self.horizontalScrollBar().setValue(
                start_h - (position.x() - self._drag_from.x()))
            self.verticalScrollBar().setValue(
                start_v - (position.y() - self._drag_from.y()))
            self.viewport().update()
            return

        where = self.tile_at(position.x(), position.y())
        if where is None or self.root is None:
            self.hovered.emit("")
            return
        x, y = where
        self.hovered.emit(self.describe(x, y))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if event.button() == Qt.LeftButton:
            self._drag_from = None
            self.viewport().setCursor(Qt.OpenHandCursor)

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt's name
        """Zoom, rather than scroll. A map zooms under the wheel."""
        steps = event.angleDelta().y()
        if not steps:
            return
        self.zoom_requested.emit(1 if steps > 0 else -1, event.position().toPoint())
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if event.button() == Qt.LeftButton:
            self.zoom_requested.emit(1, event.position().toPoint())

    def describe(self, x: int, y: int) -> str:
        """Where this tile's bytes actually are, which is the useful part."""
        catalogue = self._open()
        if catalogue is None:
            return ""
        path = catalogue.resolve(self.park, self.version, self.zoom, x, y, self.mode)
        if path is None:
            return f"{self.zoom}/{x}/{y}  —  not in this version"
        # relpath is {park}/{storing version}/..., and for most tiles that
        # version is an older one than the one being viewed.
        parts = path.relative_to(self.root).parts
        holder = parts[1] if len(parts) > 1 else self.version
        suffix = "" if holder == self.version else f"   (stored in version {holder})"
        return f"{self.zoom}/{x}/{y}{suffix}"


class PreviewTab(QWidget):
    """Pick a park, a version and a zoom, and look at the archive."""

    def __init__(self, library) -> None:
        super().__init__()
        self.library = library
        self._loading = False
        self._build()
        self.setAcceptDrops(True)
        self.library.changed.connect(lambda _root: self.reload())

    @property
    def root(self) -> Path | None:
        return self.library.root

    def _build(self) -> None:
        outer = QVBoxLayout(self)

        blurb = QLabel(
            "The archive drawn as a map: drag to move, scroll to zoom. A "
            "version shows its whole map, not only the tiles that changed in "
            "it — on disk most of them belong to an earlier version, and the "
            "catalogue is what knows which."
        )
        blurb.setWordWrap(True)
        outer.addWidget(blurb)

        chooser = QHBoxLayout()
        self.park_combo = QComboBox()
        self.park_combo.currentIndexChanged.connect(self._park_changed)
        self.version_combo = QComboBox()
        self.version_combo.setMinimumWidth(160)
        self.version_combo.currentIndexChanged.connect(self._version_changed)
        self.mode_combo = QComboBox()
        self.mode_combo.currentIndexChanged.connect(self._reload_zooms)
        self.zoom_combo = QComboBox()
        self.zoom_combo.currentIndexChanged.connect(self._show)
        for label, widget in (
            ("Park", self.park_combo), ("Version", self.version_combo),
            ("Map", self.mode_combo), ("Zoom", self.zoom_combo),
        ):
            chooser.addWidget(QLabel(label))
            chooser.addWidget(widget)
        self.flip = QCheckBox("Rows count up from the south (TMS)")
        self.flip.setToolTip(
            "Shanghai numbers its tile rows from the bottom, so its archive "
            "draws upside down until this is ticked."
        )
        self.flip.toggled.connect(self._flip_changed)
        chooser.addWidget(self.flip)
        chooser.addStretch(1)
        outer.addLayout(chooser)

        self.canvas = TileCanvas()
        self.canvas.hovered.connect(self._on_hover)
        self.canvas.zoom_requested.connect(self._zoom_by)
        outer.addWidget(self.canvas, 1)

        self.status = QLabel("")
        self.status.setStyleSheet("font-family: monospace; color: gray;")
        outer.addWidget(self.status)

    # ------------------------------------------------------------------ use

    def set_root(self, root: Path) -> None:
        """Point the whole app at this library, not just this tab."""
        self.library.set_root(root)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if dropped_directory(event.mimeData()) is not None:
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt's name
        folder = dropped_directory(event.mimeData())
        if folder is None:
            return
        self.library.set_root(folder)
        event.acceptProposedAction()

    def _catalogue(self) -> Catalogue | None:
        return self.library.open_catalogue()

    @Slot()
    def reload(self) -> None:
        catalogue = self._catalogue()
        if catalogue is None:
            self.status.setText(f"No {CATALOGUE_NAME} in this folder.")
            self.park_combo.clear()
            self.canvas.show_layer(None, "", "", "", 0, None)
            return
        try:
            parks = catalogue.parks()
        finally:
            catalogue.close()

        self._loading = True
        self.park_combo.clear()
        self.park_combo.addItems(parks)
        self._loading = False
        if parks:
            self._park_changed()
        else:
            self.status.setText("The library holds no tiles yet.")

    @Slot()
    def _park_changed(self) -> None:
        if self._loading:
            return
        park = self.park_combo.currentText()
        catalogue = self._catalogue()
        if catalogue is None or not park:
            return
        try:
            # Oldest first by the date in each version's label, not by when it
            # was archived: versions can be archived in any order, and two
            # archived in the same second tie on the recorded time.
            rows = [(row["version"], row["label"]) for row in catalogue.versions(park)]
        finally:
            catalogue.close()
        rows.sort(key=lambda vl: version_sort_key(*vl))
        versions = [version for version, _label in rows]

        self._loading = True
        self.version_combo.clear()
        self.version_combo.addItems(versions)
        if versions:
            self.version_combo.setCurrentIndex(len(versions) - 1)
        self._loading = False
        self._version_changed()

    @Slot()
    def _version_changed(self) -> None:
        if self._loading:
            return
        park, version = self.park_combo.currentText(), self.version_combo.currentText()
        catalogue = self._catalogue()
        if catalogue is None or not version:
            return
        try:
            modes = catalogue.modes(park, version)
        finally:
            catalogue.close()

        self._loading = True
        self.mode_combo.clear()
        for mode in modes:
            self.mode_combo.addItem(mode or "default", mode)
        # One nameless mode is every park but Tokyo; no point offering a choice.
        self.mode_combo.setVisible(len(modes) > 1)
        self._loading = False
        self._reload_zooms()

    @Slot()
    def _reload_zooms(self) -> None:
        if self._loading:
            return
        catalogue = self._catalogue()
        if catalogue is None:
            return
        park = self.park_combo.currentText()
        version = self.version_combo.currentText()
        mode = self.mode_combo.currentData() or ""
        try:
            zooms = catalogue.zoom_levels(park, version, mode)
        finally:
            catalogue.close()

        self._loading = True
        self.zoom_combo.clear()
        for z in zooms:
            self.zoom_combo.addItem(str(z), z)
        self._loading = False
        self._show()

    @Slot()
    def _show(self) -> None:
        if self._loading:
            return
        catalogue = self._catalogue()
        if catalogue is None:
            return
        park = self.park_combo.currentText()
        version = self.version_combo.currentText()
        mode = self.mode_combo.currentData() or ""
        zoom = self.zoom_combo.currentData()
        if zoom is None:
            self.canvas.show_layer(None, "", "", "", 0, None)
            self.status.setText("This version holds no tiles.")
            return
        try:
            extent = catalogue.extent(park, version, mode, zoom)
            held = catalogue.count_tiles(park, version, mode, zoom)
        finally:
            catalogue.close()

        self.canvas.show_layer(self.root, park, version, mode, zoom, extent)
        if extent is None:
            self.status.setText(f"z{zoom} holds no tiles in {version}.")
            return
        min_x, max_x, min_y, max_y = extent
        across, down = max_x - min_x + 1, max_y - min_y + 1
        self.status.setText(
            f"z{zoom}: {held:,} tiles over {across} x {down}  "
            f"(x {min_x}-{max_x}, y {min_y}-{max_y})"
        )

    @Slot(int, object)
    def _zoom_by(self, steps: int, at) -> None:
        """Zoom a level, keeping whatever is under the pointer under it.

        The tile coordinate below the cursor is read before the level
        changes, scaled by the factor between the two levels -- a tile at z
        is four at z+1 -- and put back under the same pixel afterwards. Zoom
        anchored on the window's corner instead, and the thing you were
        looking at slides away every time you turn the wheel.
        """
        count = self.zoom_combo.count()
        if count == 0:
            return
        index = self.zoom_combo.currentIndex()
        target = max(0, min(count - 1, index + steps))
        if target == index:
            return

        before = self.canvas.tile_point_at(at.x(), at.y())
        factor = 2 ** (self.zoom_combo.itemData(target) - self.zoom_combo.itemData(index))
        self.zoom_combo.setCurrentIndex(target)   # redraws at the new level
        if before is not None:
            self.canvas.focus_on_tile(
                before[0] * factor, before[1] * factor, at.x(), at.y()
            )

    @Slot(bool)
    def _flip_changed(self, flip: bool) -> None:
        self.canvas.set_flip_rows(flip)

    @Slot(str)
    def _on_hover(self, text: str) -> None:
        if text:
            self.status.setText(text)

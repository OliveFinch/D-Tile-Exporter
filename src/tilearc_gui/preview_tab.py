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

from PySide6.QtCore import QPoint, QRectF, Qt, Signal, Slot
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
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

from .library_source import open_library
from .pickers import dropped_directory

#: Disney's tiles are 256px. The canvas draws them at their own size: this is
#: an archive viewer, so a tile should look exactly like the file it came from.
TILE = 256

#: Decoded tiles kept in memory. A 2560x1440 viewport shows about 60, so this
#: is a few screens' worth of panning before anything is re-read.
CACHE_TILES = 400

#: Wheel units for one doubling. A notch is 120, so three notches take you a
#: whole zoom level -- and because the zoom in between is drawn scaled rather
#: than snapped, each notch is a small step rather than a jump.
WHEEL_UNITS_PER_LEVEL = 360.0

#: How far a level may be stretched before the next one should take over. The
#: band is [1, 2): below it the level above has finer tiles for the same
#: ground, above it the level below does. Past the ends of the pyramid there
#: is nothing to hand over to, so it stretches further instead of stopping.
SCALE_FLOOR, SCALE_CEILING = 0.25, 4.0


class TileCanvas(QAbstractScrollArea):
    """A map of the archived tiles: drag to pan, wheel to zoom.

    A scroll area rather than a QGraphicsScene because the scene would want an
    item per tile, and there can be a third of a million of them. The
    scrollbars are hidden and do the bookkeeping only -- what you get is a map
    that moves under the hand, which is how anyone who has used a map expects
    it to work.
    """

    hovered = Signal(str)
    #: Wheel or double-click: the factor to zoom by, and the point to keep
    #: still under the pointer. A factor, not a level, so the wheel moves the
    #: map by as much as it was actually turned.
    zoom_requested = Signal(float, object)

    def __init__(self) -> None:
        super().__init__()
        self.root: Path | None = None
        self.park = self.version = self.mode = ""
        self.zoom = 0
        self.extent: tuple[int, int, int, int] | None = None
        self.flip_rows = False
        #: How large this level's tiles are drawn, relative to their own 256px.
        #: Zooming moves this smoothly and hands over to the next level when it
        #: leaves [1, 2), which is what makes the wheel feel continuous.
        self.scale = 1.0
        self.highlight_changed = False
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
        # The scale is deliberately not reset: switching level mid-zoom has
        # already set it to whatever keeps the ground the same size.
        self._cache.clear()
        self._resize_scrollbars()
        self.viewport().update()

    def _span(self) -> float:
        """A tile's size on screen. Everything laid out is measured in these."""
        return TILE * self.scale

    def set_scale(self, scale: float) -> None:
        self.scale = max(SCALE_FLOOR, min(SCALE_CEILING, scale))
        self._resize_scrollbars()
        self.viewport().update()

    def set_highlight_changed(self, on: bool) -> None:
        self.highlight_changed = on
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
                self._catalogue = open_library(self.root)
            except Exception:
                return None
        return self._catalogue

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        self._close_catalogue()
        super().closeEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt's name
        # Let go when out of sight. A job started from another tab may move to
        # a newer copy of the catalogue, and this would go on showing the old.
        self._close_catalogue()
        super().hideEvent(event)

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
        span = self._span()
        width = int((max_x - min_x + 1) * span)
        height = int((max_y - min_y + 1) * span)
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
        catalogue = self._open()
        pixmap = QPixmap(str(catalogue.locate(relpath))) if catalogue else QPixmap()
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
        span = self._span()
        x_from = min_x + int((-ox) // span)
        y_from = min_y + int((-oy) // span)
        x_to = min_x + int((self.viewport().width() - ox) // span)
        y_to = min_y + int((self.viewport().height() - oy) // span)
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

        # Tiles are drawn at whatever the current scale is, so between levels
        # they are resampled rather than snapped.
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        span = self._span()
        changed = (
            catalogue.changed_in(
                self.park, self.version, self.mode, self.zoom, *window)
            if self.highlight_changed else set()
        )

        def place(x: int, y: int) -> QRectF:
            row = (min_y + max_y - y) if self.flip_rows else y
            return QRectF(
                ox + (x - min_x) * span, oy + (row - min_y) * span, span, span
            )

        for x, y, relpath in found:
            pixmap = self._pixmap(x, y, relpath)
            if pixmap is None:
                continue
            painter.drawPixmap(place(x, y), pixmap, QRectF(pixmap.rect()))

        if changed:
            # Over the top, so the tile is still readable underneath: what
            # changed matters less than being able to see what it changed to.
            painter.setPen(QPen(QColor(220, 40, 40, 220), 1))
            painter.setBrush(QColor(220, 40, 40, 60))
            for x, y in changed:
                painter.drawRect(place(x, y).adjusted(0.5, 0.5, -0.5, -0.5))

    # -- telling you what you are looking at --------------------------------

    def tile_at(self, px: int, py: int) -> tuple[int, int] | None:
        if self.extent is None:
            return None
        min_x, max_x, min_y, max_y = self.extent
        ox, oy = self._origin()
        span = self._span()
        x = min_x + int((px - ox) // span)
        row = min_y + int((py - oy) // span)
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
        span = self._span()
        fx = min_x + (px - ox) / span
        row = min_y + (py - oy) / span
        fy = (min_y + max_y + 1 - row) if self.flip_rows else row
        return fx, fy

    def focus_on_tile(self, fx: float, fy: float, px: int, py: int) -> None:
        """Scroll so that tile coordinate lands under that point."""
        if self.extent is None:
            return
        min_x, max_x, min_y, max_y = self.extent
        row = (min_y + max_y + 1 - fy) if self.flip_rows else fy
        span = self._span()
        self.horizontalScrollBar().setValue(int((fx - min_x) * span) - px)
        self.verticalScrollBar().setValue(int((row - min_y) * span) - py)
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
        """Zoom by as much as the wheel was turned, not a level per notch.

        A trackpad sends a stream of small deltas and a mouse sends notches of
        120. Treating either as "one level" made the map leap; this turns the
        delta into a factor, so a notch is a third of a level and a trackpad
        flick is proportional to the flick.
        """
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if not delta:
            return
        self.zoom_requested.emit(2 ** (delta / WHEEL_UNITS_PER_LEVEL),
                                 event.position().toPoint())
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if event.button() == Qt.LeftButton:
            self.zoom_requested.emit(2.0, event.position().toPoint())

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
        #: Where the view was before a version change, to put it back.
        self._keep_centre = None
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
        self.show_changed = QCheckBox("Highlight what changed in this version")
        self.show_changed.setToolTip(
            "Outlines in red the tiles this version holds in its own folder — "
            "the ones whose\nimagery differs from every version archived before "
            "it. The oldest version\narchived has nothing behind it, so all of "
            "it counts as changed."
        )
        self.show_changed.toggled.connect(self._changed_toggled)
        chooser.addWidget(self.show_changed)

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
        self.canvas._close_catalogue()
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
        self._keep_centre = None  # a different map; nothing to come back to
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

    def _remember_view(self):
        """The tile under the middle of the window, to come back to."""
        view = self.canvas.viewport()
        return self.canvas.tile_point_at(view.width() // 2, view.height() // 2)

    def _restore_view(self, centre) -> None:
        if centre is None:
            return
        view = self.canvas.viewport()
        self.canvas.focus_on_tile(
            centre[0], centre[1], view.width() // 2, view.height() // 2
        )

    @Slot()
    def _version_changed(self) -> None:
        if self._loading:
            return
        # Stepping through versions to see what moved is the point of having
        # them side by side; being thrown back to the whole map each time is
        # the opposite of that.
        self._keep_centre = self._remember_view()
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

        # The level the eye was on, kept if the new version has it. Rebuilding
        # the list otherwise drops back to the shallowest, which is the whole
        # map again every time you step a version.
        wanted = self.zoom_combo.currentData()
        self._loading = True
        self.zoom_combo.clear()
        for z in zooms:
            self.zoom_combo.addItem(str(z), z)
        if wanted is not None:
            found = self.zoom_combo.findData(wanted)
            if found >= 0:
                self.zoom_combo.setCurrentIndex(found)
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
            changed = (catalogue.count_changed(park, version, mode, zoom)
                       if self.show_changed.isChecked() else None)
        finally:
            catalogue.close()

        self.canvas.show_layer(self.root, park, version, mode, zoom, extent)
        keep, self._keep_centre = getattr(self, "_keep_centre", None), None
        self._restore_view(keep)
        if extent is None:
            self.status.setText(f"z{zoom} holds no tiles in {version}.")
            return
        min_x, max_x, min_y, max_y = extent
        across, down = max_x - min_x + 1, max_y - min_y + 1
        line = (f"z{zoom}: {held:,} tiles over {across} x {down}  "
                f"(x {min_x}-{max_x}, y {min_y}-{max_y})")
        if changed is not None:
            share = f" ({changed / held:.0%})" if held else ""
            line += f"  ·  {changed:,} changed in this version{share}"
        self.status.setText(line)

    @Slot(float, object)
    def _zoom_by(self, factor: float, at) -> None:
        """Zoom by a factor, keeping whatever is under the pointer under it.

        The level only changes when stretching the current one stops being
        the best way to draw the ground: below scale 1 the level above has
        finer tiles for it, at scale 2 the level below does. In between, the
        same tiles are simply drawn larger, which is what makes the wheel feel
        like a map rather than a slide projector.

        The anchoring is done in tile coordinates. A tile at z is exactly four
        at z+1 whatever the extents are, where pixel space does not scale
        tidily -- each zoom is measured separately and starts wherever its map
        happens to start.
        """
        canvas = self.canvas
        count = self.zoom_combo.count()
        if count == 0:
            return

        before = canvas.tile_point_at(at.x(), at.y())
        index = self.zoom_combo.currentIndex()
        scale = canvas.scale * factor

        while scale >= 2.0 and index + 1 < count:
            step = self.zoom_combo.itemData(index + 1) - self.zoom_combo.itemData(index)
            scale /= 2 ** step
            index += 1
            if before is not None:
                before = (before[0] * 2 ** step, before[1] * 2 ** step)
        while scale < 1.0 and index > 0:
            step = self.zoom_combo.itemData(index) - self.zoom_combo.itemData(index - 1)
            scale *= 2 ** step
            index -= 1
            if before is not None:
                before = (before[0] / 2 ** step, before[1] / 2 ** step)

        scale = max(SCALE_FLOOR, min(SCALE_CEILING, scale))
        if index != self.zoom_combo.currentIndex():
            # Set first: changing the level repaints, and it should repaint at
            # the size that keeps the ground where it was.
            canvas.scale = scale
            self.zoom_combo.setCurrentIndex(index)
        else:
            canvas.set_scale(scale)

        if before is not None:
            canvas.focus_on_tile(before[0], before[1], at.x(), at.y())

    @Slot(bool)
    def _changed_toggled(self, on: bool) -> None:
        self.canvas.set_highlight_changed(on)
        self._show()

    @Slot(bool)
    def _flip_changed(self, flip: bool) -> None:
        self.canvas.set_flip_rows(flip)

    @Slot(str)
    def _on_hover(self, text: str) -> None:
        if text:
            self.status.setText(text)

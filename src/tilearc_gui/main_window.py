from __future__ import annotations

from PySide6.QtCore import Signal, Slot
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from tilearc.workspace import save_now

from . import APP_NAME, DEFAULT_CONFIG_URL
from .context import AppContext
from .doctor_tab import DoctorTab
from .download_tab import DownloadTab
from .library_source import LibrarySource, work_folder
from .library_tab import LibraryTab
from .pickers import choose_directory
from .preview_tab import PreviewTab
from .verify_tab import VerifyTab
from .workers import run_async


class MainWindow(QMainWindow):
    save_progress = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(780, 660)

        self.context = AppContext()
        self.library = LibrarySource()

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.addWidget(self._build_source_bar())
        layout.addWidget(self._build_library_bar())

        self.tabs = QTabWidget()
        self.download_tab = DownloadTab(self.context, self.library)
        self.library_tab = LibraryTab(self.library)
        self.preview_tab = PreviewTab(self.library)
        self.verify_tab = VerifyTab()
        self.doctor_tab = DoctorTab(self.context)
        self.tabs.addTab(self.download_tab, "Download")
        self.tabs.addTab(self.library_tab, "Library")
        self.tabs.addTab(self.preview_tab, "Preview")
        self.tabs.addTab(self.verify_tab, "Verify")
        self.tabs.addTab(self.doctor_tab, "Bounds check")
        layout.addWidget(self.tabs, 1)

        # A download writes into the library everything else is already
        # pointed at, so there is nothing to re-aim; it only wants re-reading.
        self.download_tab.library_written.connect(self._library_written)

        self.setCentralWidget(central)

        self.download_tab.reload_parks()
        self.doctor_tab.reload_parks()
        # Last: it emits, and every tab above has to exist to hear it.
        self.library.restore()

    def _build_library_bar(self) -> QWidget:
        """One folder, chosen once. Download, Library and Preview all use it."""
        bar = QWidget()
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)

        row.addWidget(QLabel("Tile library"))
        self.library_label = QLabel("none chosen")
        self.library_label.setStyleSheet("color: gray;")
        self.library_label.setToolTip(
            "Where archived tiles are kept, and where downloads go. Chosen "
            "once here rather than per tab, and remembered next time."
        )
        row.addWidget(self.library_label, 1)

        self.save_button = QPushButton("Save to library")
        self.save_button.setToolTip(
            "Some of this library is still only on this computer. Moves it to "
            "the library's own drive."
        )
        self.save_button.clicked.connect(self._save_to_library)
        self.save_button.hide()
        row.addWidget(self.save_button)
        self.save_progress.connect(self.library_label.setText)

        choose = QPushButton("Choose library…")
        choose.clicked.connect(self._choose_library)
        row.addWidget(choose)

        self.library.changed.connect(self._library_changed)
        return bar

    @Slot()
    def _choose_library(self) -> None:
        chosen = choose_directory(self, "Tile library folder", self.library.root)
        if chosen:
            self.library.set_root(chosen)

    @Slot(object)
    def _library_changed(self, root) -> None:
        self.library_label.setText(str(root) if root else "none chosen")
        self._offer_save()

    def _offer_save(self) -> None:
        self.save_button.setVisible(self.library.unsaved)

    @Slot()
    def _save_to_library(self) -> None:
        if self.library.busy or self.library.root is None:
            return
        root, base = self.library.root, work_folder()
        self.library.busy = True
        self.save_button.setEnabled(False)
        self.download_tab.setEnabled(False)

        def finish(message: str) -> None:
            self.library.busy = False
            self.save_button.setEnabled(True)
            self.download_tab.setEnabled(True)
            self.library_label.setText(message)
            self._offer_save()

        run_async(
            lambda: save_now(root, base, busy=self.save_progress.emit),
            lambda settled: finish(
                str(root) if settled.saved else
                f"{root} — not saved: {settled.reason}"),
            lambda error: finish(f"{root} — not saved: {error}"),
        )

    @Slot(object)
    def _library_written(self, root) -> None:
        self.library.set_root(root)
        self._offer_save()
        self.library_tab.reload()
        self.preview_tab.reload()

    def _build_source_bar(self) -> QWidget:
        bar = QWidget()
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)

        row.addWidget(QLabel("Park data"))
        self.source_label = QLabel(DEFAULT_CONFIG_URL)
        self.source_label.setStyleSheet("color: gray;")
        self.source_label.setToolTip(
            "Park configs and version lists are read from here. Nothing about "
            "the parks is built into this app."
        )
        row.addWidget(self.source_label, 1)

        use_live = QPushButton("Use GitHub")
        use_live.clicked.connect(self._use_live)
        row.addWidget(use_live)

        use_local = QPushButton("Use local folder…")
        use_local.clicked.connect(self._use_local)
        row.addWidget(use_local)

        return bar

    @Slot()
    def _use_live(self) -> None:
        self.context.use_live()
        self.source_label.setText(self.context.description)

    @Slot()
    def _use_local(self) -> None:
        chosen = choose_directory(
            self, "Choose a checkout of the viewer repo (or its parks folder)"
        )
        if chosen:
            self.context.use_directory(chosen)
            self.source_label.setText(self.context.description)

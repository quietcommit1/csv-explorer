"""Main application window: file explorer, data tabs, SQL editor, status bar."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from csv_explorer import __version__
from csv_explorer.ingestion.reader import DuckDBCatalog, OpenOptions, TableRef
from csv_explorer.ui.data_view import DataView
from csv_explorer.ui.file_explorer import FileExplorer
from csv_explorer.ui.jobs import Jobs
from csv_explorer.ui.sql_editor import SqlEditorTab


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"CSV Explorer v{__version__}")
        self.resize(1280, 800)

        self._catalog = DuckDBCatalog()
        self._jobs = Jobs(self)
        self._refs: list[TableRef] = []

        # ---- toolbar --------------------------------------------------
        toolbar = QToolBar("Main")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        open_act = QAction("Open file…", self)
        open_act.setShortcut(QKeySequence.StandardKey.Open)
        open_act.triggered.connect(lambda: self._open_file())
        toolbar.addAction(open_act)

        new_sql_act = QAction("New SQL query", self)
        new_sql_act.setShortcut(QKeySequence.StandardKey.New)
        new_sql_act.triggered.connect(self._add_sql_tab)
        toolbar.addAction(new_sql_act)

        # ---- centre splitter: explorer | tabs -------------------------
        splitter = QSplitter(Qt.Orientation.Horizontal)

        self.file_explorer = FileExplorer(self._catalog)
        self.file_explorer.open_requested.connect(self._open_file)
        self.file_explorer.file_opened.connect(self._show_file)
        splitter.addWidget(self.file_explorer)

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        splitter.addWidget(self.tabs)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([240, 1040])

        container = QWidget()
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.addWidget(splitter)
        self.setCentralWidget(container)

        # ---- status bar ----------------------------------------------
        self._status = self.statusBar()
        self._status.showMessage("Ready")
        self._progress = QProgressBar()
        self._progress.setFixedWidth(160)
        self._progress.hide()
        self._status.addPermanentWidget(self._progress)
        self._jobs.progress.connect(self._show_progress)
        self._jobs.idle.connect(self._show_ready)

        # ---- menu bar ------------------------------------------------
        menu = self.menuBar()
        file_menu = menu.addMenu("&File")
        file_menu.addAction(open_act)
        options_act = QAction("Open with options…", self)
        options_act.triggered.connect(self._open_with_options)
        file_menu.addAction(options_act)
        exit_act = QAction("E&xit", self)
        exit_act.setShortcut(QKeySequence.StandardKey.Quit)
        exit_act.triggered.connect(self.close)
        file_menu.addAction(exit_act)

        # seed one SQL tab
        self._add_sql_tab()

    # -- file handling --------------------------------------------------
    def _open_file(self, options=None) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open CSV / delimited file",
            "",
            "Delimited text (*.csv *.tsv *.txt *.psv *.dat);;All files (*)",
        )
        if not path:
            return
        self._load_file(path, options)

    def _open_with_options(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("CSV format")
        form = QFormLayout(dialog)
        delimiter = QComboBox()
        for label, value in (
            ("Automatic", None), ("Comma", ","), ("Tab", "\t"), ("Semicolon", ";"),
            ("Pipe", "|"), ("Double pipe", "||"), ("Pipe tilde pipe", "|~|"),
        ):
            delimiter.addItem(label, value)
        encoding = QComboBox()
        encoding.addItem("Automatic", None)
        encoding.addItem("UTF-8", "utf-8")
        encoding.addItem("Windows-1252", "windows-1252")
        header = QCheckBox("First row contains column names")
        header.setChecked(True)
        form.addRow("Separator", delimiter)
        form.addRow("Encoding", encoding)
        form.addRow(header)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec():
            self._open_file(OpenOptions(
                encoding=encoding.currentData(),
                delimiter=delimiter.currentData(),
                has_header=header.isChecked(),
            ))
        dialog.deleteLater()

    def _load_file(self, path: str, options: OpenOptions | None = None) -> None:
        def done(ref, error):
            if error:
                self._status.showMessage("Open failed")
                QMessageBox.critical(self, "Open failed", str(error))
                return
            if not any(known is ref for known in self._refs):
                self._refs.append(ref)
                self.file_explorer.add_file(ref)
                for index in range(self.tabs.count()):
                    tab = self.tabs.widget(index)
                    if isinstance(tab, SqlEditorTab):
                        tab.add_source(ref)
            self._show_file(ref)
            self._show_source_query(ref)

        self._jobs.submit(
            f"Opening {Path(path).name}",
            lambda progress: self._catalog.open(path, options=options, progress=progress),
            done,
        )

    def _show_progress(self, label, percent):
        self._status.showMessage(label)
        self._progress.setRange(0, 0 if percent < 0 else 100)
        self._progress.setValue(percent)
        self._progress.show()

    def _show_ready(self):
        self._progress.hide()
        self._status.showMessage("Ready")

    def _show_file(self, ref: TableRef) -> None:
        for index in range(self.tabs.count()):
            widget = self.tabs.widget(index)
            if widget.property("table_ref") is ref:
                self.tabs.setCurrentIndex(index)
                return
        view = DataView(self._catalog, ref, self._jobs)
        view.setProperty("table_ref", ref)
        label = Path(ref.source_path).name
        index = self.tabs.addTab(view, label)
        self.tabs.setTabToolTip(index, ref.source_path)
        self.tabs.setCurrentIndex(index)

    def _close_tab(self, index: int) -> None:
        if self._jobs.busy:
            self._status.showMessage("Finish the current operation before closing.")
            return
        widget = self.tabs.widget(index)
        if widget is not None:
            self.tabs.removeTab(index)
            widget.deleteLater()

    # -- SQL ------------------------------------------------------------
    def _add_sql_tab(self) -> None:
        active = self.tabs.currentWidget()
        source = active.source if isinstance(active, SqlEditorTab) else (
            active.property("table_ref") if active is not None else None
        )
        self._create_sql_tab(source or (self._refs[-1] if self._refs else None))

    def _create_sql_tab(self, source):
        tab = SqlEditorTab(self._catalog, self._jobs, self._refs, source=source)
        tab.source_updated.connect(self._refresh_source)
        index = self.tabs.addTab(tab, f"SQL · {source.name}" if source else "SQL")
        self.tabs.setCurrentIndex(index)
        tab.setFocus()
        return tab

    def _show_source_query(self, ref):
        blank = None
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, SqlEditorTab):
                if tab.source is ref:
                    self.tabs.setCurrentIndex(index)
                    tab.setFocus()
                    return
                if blank is None and tab.is_blank():
                    blank = tab
        if blank is None:
            self._create_sql_tab(ref)
        else:
            blank.prepare_source(ref)
            self.tabs.setTabText(self.tabs.indexOf(blank), f"SQL · {ref.name}")
            self.tabs.setCurrentWidget(blank)
            blank.setFocus()

    def _refresh_source(self, ref: TableRef) -> None:
        for index in range(self.tabs.count()):
            view = self.tabs.widget(index)
            if isinstance(view, DataView) and view.property("table_ref") is ref:
                view.refresh()

    # -- window events --------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: ANN001
        if self._jobs.busy:
            self._status.showMessage("Finish the current operation before exiting.")
            event.ignore()
            return
        self._jobs.close()
        self._catalog.close()
        super().closeEvent(event)

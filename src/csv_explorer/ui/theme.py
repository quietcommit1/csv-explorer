"""Dark theme for CSV Explorer."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication

DARK_STYLESHEET = """
QWidget {
    background-color: #1e1e1e;
    color: #d4d4d4;
    selection-background-color: #243f62;
    selection-color: #ffffff;
    font-size: 13px;
}
QMainWindow {
    background-color: #1e1e1e;
}
QToolBar {
    background-color: #2d2d2d;
    border: none;
    border-bottom: 1px solid #3c3c3c;
    spacing: 4px;
    padding: 4px;
}
QToolButton {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    padding: 4px 10px;
    min-width: 70px;
}
QToolButton:hover {
    background-color: #3c3c3c;
    border-color: #569cd6;
}
QStatusBar {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border-top: 1px solid #3c3c3c;
}
QSplitter::handle {
    background-color: #3c3c3c;
}
QSplitter::handle:horizontal {
    width: 4px;
}
QSplitter::handle:vertical {
    height: 6px;
}
QSplitter::handle:hover {
    background-color: #4e80bc;
}
QMenuBar {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border-bottom: 1px solid #3c3c3c;
    padding: 2px;
}
QMenuBar::item:selected {
    background-color: #37373d;
}
QMenu {
    background-color: #252526;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
}
QMenu::item:selected {
    background-color: #37373d;
}
QTreeView {
    background-color: #252526;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    outline: none;
}
QTreeView::item {
    padding: 4px;
}
QTreeView::item:selected {
    background-color: #37373d;
}
QTreeView::branch {
    background-color: #252526;
}
QTabWidget::pane {
    border: 1px solid #3c3c3c;
    background-color: #252526;
}
QTabBar::tab {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    border-bottom: none;
    padding: 6px 14px;
    min-width: 80px;
}
QTabBar::tab:selected {
    background-color: #252526;
    border-bottom: 2px solid #569cd6;
}
QTableView {
    background-color: #252526;
    alternate-background-color: #20242b;
    color: #d4d4d4;
    gridline-color: #3c3c3c;
    border: 1px solid #3c3c3c;
    outline: none;
    selection-background-color: #37373d;
    selection-color: #ffffff;
}
QTableView::item {
    padding: 3px;
}
QTableView::item:selected {
    background-color: #37373d;
}
QHeaderView::section {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    border-right: none;
    border-bottom: none;
    padding: 5px;
    font-weight: bold;
}
QPlainTextEdit, QLineEdit {
    background-color: #1e1e1e;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    selection-background-color: #365d90;
    padding: 5px;
}
QPushButton {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    padding: 4px 14px;
    min-width: 80px;
}
QPushButton:hover {
    background-color: #3c3c3c;
    border-color: #569cd6;
}
QPushButton:pressed {
    background-color: #1f1f1f;
}
QPushButton#primaryButton:enabled {
    background-color: #2a5386;
    border-color: #4e80bc;
    color: #ffffff;
}
QPushButton#primaryButton:hover:enabled {
    background-color: #3769a2;
}
QComboBox {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    padding: 3px 8px;
    min-width: 80px;
}
QComboBox QAbstractItemView {
    background-color: #252526;
    color: #d4d4d4;
    selection-background-color: #37373d;
}
QAbstractItemView#sqlSuggestions {
    background-color: #252b35;
    border: 1px solid #465366;
    selection-background-color: #365d90;
    padding: 3px;
}
QPushButton:disabled, QToolButton:disabled {
    color: #858b96;
    background: #22242a;
}
QPushButton:focus, QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus {
    border: 1px solid #77aeea;
}
QProgressBar {
    background: #20242b;
    border: 1px solid #465366;
    border-radius: 4px;
    text-align: center;
    min-height: 14px;
}
QProgressBar::chunk {
    background: #416fac;
    border-radius: 3px;
}
QLabel#datasetTitle {
    font-size: 19px;
    font-weight: bold;
}
QMessageBox {
    background-color: #252526;
    color: #d4d4d4;
}
QFileDialog {
    background-color: #252526;
    color: #d4d4d4;
}
QLabel {
    color: #d4d4d4;
    background-color: transparent;
}
"""


def apply_dark_theme(app: QApplication) -> None:
    """Apply the dark theme to the given QApplication."""
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_STYLESHEET)

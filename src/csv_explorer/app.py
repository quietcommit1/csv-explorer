"""Application entry point for CSV Explorer."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

import csv_explorer
from csv_explorer import __version__
from csv_explorer.ui.main_window import MainWindow
from csv_explorer.ui.theme import apply_dark_theme


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("CSV Explorer")
    app.setApplicationVersion(__version__)
    icon_path = Path(csv_explorer.__file__).with_name("assets") / "csv_explorer.ico"
    app.setWindowIcon(QIcon(str(icon_path)))
    apply_dark_theme(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

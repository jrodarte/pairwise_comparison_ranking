"""Native Linux workbench for ThinkTUI. Run with the optional desktop extra."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from . import __version__

try:
    from PySide6.QtWidgets import QApplication, QMessageBox
except ImportError:
    QApplication = None


def main():
    parser = argparse.ArgumentParser(prog="thinktui-desktop", description="ThinkTUI native desktop workbench")
    parser.add_argument("--version", action="version", version=f"ThinkTUI Desktop {__version__}")
    parser.add_argument("--database", type=Path, help="Use an alternate workspace database")
    args = parser.parse_args()
    if QApplication is None:
        parser.exit(1, "Desktop dependencies are missing. Run `uv run --extra desktop thinktui-desktop`.\n")
    if sys.platform.startswith("linux"):
        import os

        if not any(os.environ.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM")):
            parser.exit(1, "Run ThinkTUI Desktop inside a graphical Linux session.\n")
    from .desktop_window import DesktopWindow
    from .storage import Store

    app = QApplication([sys.argv[0]])
    app.setApplicationName("ThinkTUI Desktop")
    app.setOrganizationName("ThinkTUI")
    app.setStyle("Fusion")

    # No tracebacks from Qt callbacks: they can include local data or provider configuration.
    def safe_exception(_kind, _value, _traceback):
        QMessageBox.warning(
            None, "ThinkTUI", "An unexpected error occurred. Details were withheld to protect local data."
        )

    sys.excepthook = safe_exception
    try:
        store = Store(args.database)
    except (OSError, sqlite3.Error, ValueError):
        QMessageBox.critical(
            None, "ThinkTUI", "Could not open this workspace database. Check permissions or run thinktui doctor."
        )
        return
    try:
        window = DesktopWindow(store)
        window.show()
        sys.exit(app.exec())
    finally:
        store.close()


if __name__ == "__main__":
    main()

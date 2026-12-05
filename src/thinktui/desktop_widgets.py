"""Small, native Qt building blocks for the desktop client."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .themes import THEMES


def label(text, role="muted"):
    widget = QLabel(str(text))
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    widget.setWordWrap(True)
    widget.setProperty("role", role)
    return widget


def button(text, callback, *, primary=False):
    widget = QPushButton(text)
    widget.setProperty("primary", primary)
    widget.clicked.connect(lambda: callback())
    return widget


def entry(value="", *, hint="", multiline=False):
    text = str(value) if value is not None else ""
    widget = QPlainTextEdit(text) if multiline else QLineEdit(text)
    widget.setPlaceholderText(hint)
    if multiline:
        widget.setMinimumHeight(84)
        widget.setMaximumHeight(140)
    return widget


def value_of(widget):
    if isinstance(widget, QComboBox):
        return widget.currentData()
    return widget.toPlainText() if isinstance(widget, QPlainTextEdit) else widget.text()


def set_value(widget, value):
    if isinstance(widget, QPlainTextEdit):
        widget.setPlainText(value)
    else:
        widget.setText(value)


def combo(items, value=None):
    widget = QComboBox()
    for text, data in items:
        widget.addItem(text, data)
    index = widget.findData(value)
    if index >= 0:
        widget.setCurrentIndex(index)
    return widget


def column(widget=None, *, margin=0, spacing=12):
    layout = QVBoxLayout() if widget is None else QVBoxLayout(widget)
    layout.setContentsMargins(margin, margin, margin, margin)
    layout.setSpacing(spacing)
    return layout


def row(*widgets):
    layout = QHBoxLayout()
    layout.setSpacing(8)
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


def card():
    widget = QFrame()
    widget.setProperty("surface", "card")
    return widget, column(widget, margin=16)


def scroll(widget):
    view = QScrollArea()
    view.setWidgetResizable(True)
    view.setFrameShape(QFrame.Shape.NoFrame)
    view.setWidget(widget)
    return view


def disclosure(layout, title, *, opened=True):
    toggle = QToolButton()
    toggle.setText(title)
    toggle.setCheckable(True)
    toggle.setChecked(opened)
    toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    body = QWidget()
    content = column(body, margin=5)

    def expand(show):
        body.setVisible(show)
        toggle.setArrowType(Qt.ArrowType.DownArrow if show else Qt.ArrowType.RightArrow)

    toggle.toggled.connect(expand)
    expand(opened)
    layout.addWidget(toggle)
    layout.addWidget(body)
    return toggle, content


def stylesheet(name):
    theme = THEMES.get(name, THEMES["thinktui"])
    primary, bg, surface, panel, fg, muted, border = (
        theme.primary,
        theme.background,
        theme.surface,
        theme.panel,
        theme.foreground,
        theme.secondary,
        theme.panel,
    )
    if name == "thinktui" or name not in THEMES:
        primary, bg, surface, panel, fg, muted, border = (
            "#a4a2ff",
            "#111320",
            "#1b1e2d",
            "#25283c",
            "#f1f1f8",
            "#a5acc6",
            "#393e57",
        )
    ink = "#171529" if theme.dark else "#ffffff"
    return f"""
    QWidget {{ background: {bg}; color: {fg}; font-size: 14px; }}
    QLabel {{ background: transparent; }}
    QLabel[role='muted'] {{ color: {muted}; }}
    QLabel[role='hero'] {{ font-size: 34px; font-weight: 750; }}
    QLabel[role='heading'] {{ font-size: 19px; font-weight: 700; }}
    QLabel[role='eyebrow'] {{ font-size: 12px; font-weight: 700; color: {primary}; }}
    QLabel[role='error'] {{ color: {theme.error}; }}
    QFrame[surface='card'] {{ background: {surface}; border: 1px solid {border}; border-radius: 14px; }}
    QWidget[surface='rail'] {{ background: {surface}; }}
    QPushButton, QToolButton {{ background: {panel}; border: 1px solid {border}; border-radius: 8px;
        padding: 7px 11px; min-height: 17px; }}
    QPushButton[primary='true'] {{ background: {primary}; color: {ink}; font-weight: 700; }}
    QPushButton:hover, QToolButton:hover, QPushButton:focus, QToolButton:focus {{ border-color: {primary}; }}
    QPushButton:disabled, QToolButton:disabled {{ color: {muted}; background: {surface}; }}
    QLineEdit, QPlainTextEdit, QComboBox, QListWidget, QTreeWidget, QTableWidget {{ background: {surface};
        border: 1px solid {border}; border-radius: 8px; padding: 5px; selection-background-color: {primary};
        selection-color: {ink}; }}
    QLineEdit, QComboBox {{ min-height: 22px; }}
    QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QListWidget:focus, QTreeWidget:focus {{
        border: 1px solid {primary}; }}
    QHeaderView::section {{ background: {panel}; padding: 5px; border: 0; }}
    QTabBar::tab {{ padding: 8px 14px; color: {muted}; }}
    QTabBar::tab:selected {{ color: {fg}; border-bottom: 2px solid {primary}; }}
    QTabWidget::pane {{ border: 0; }}
    QSplitter::handle {{ background: {border}; width: 3px; }}
    QListWidget::item {{ padding: 5px; border-radius: 4px; }}
    QDockWidget {{ border-left: 1px solid {border}; }}
    QDockWidget::title {{ background: {panel}; padding: 8px; }}
    QMenuBar::item:selected, QMenu::item:selected {{ background: {panel}; }}
    """

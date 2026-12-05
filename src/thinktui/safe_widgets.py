"""Shared widget adapters for literal text and safe screen transitions."""

from rich.text import Text
from textual.css.query import NoMatches
from textual.dom import NoScreen
from textual.events import Mount
from textual.widgets import DataTable as _DataTable
from textual.widgets import Header as _Header
from textual.widgets import Label as _Label
from textual.widgets import Select as _Select
from textual.widgets import Static as _Static


class Header(_Header):
    """Refresh the title only if the header is still present during a screen swap."""

    def _on_mount(self, event: Mount) -> None:
        # Textual 6's deferred title watcher can run after its children are pruned.
        event.prevent_default()

        def refresh_title() -> None:
            try:
                self.query_one("HeaderTitle").update(self.format_title())
            except (NoMatches, NoScreen):
                pass

        for owner in (self.app, self.screen):
            self.watch(owner, "title", refresh_title)
            self.watch(owner, "sub_title", refresh_title)


class Static(_Static):
    def __init__(self, content="", *, markup=False, **kwargs):
        super().__init__(content, markup=markup, **kwargs)


class Label(_Label):
    def __init__(self, content="", *, markup=False, **kwargs):
        super().__init__(content, markup=markup, **kwargs)


class Select(_Select):
    """Textual's internal SelectCurrent otherwise interprets option strings as markup."""

    def __init__(self, options, **kwargs):
        super().__init__(self._literal_options(options), **kwargs)

    @staticmethod
    def _literal_options(options):
        return [(Text(label) if isinstance(label, str) else label, value) for label, value in options]

    def set_options(self, options):
        super().set_options(self._literal_options(options))


class DataTable(_DataTable):
    def add_row(self, *cells, height=1, key=None, label=None):
        return super().add_row(
            *(Text(cell) if isinstance(cell, str) else cell for cell in cells),
            height=height,
            key=key,
            label=Text(label) if isinstance(label, str) else label,
        )

    def add_column(self, label, *, width=None, key=None, default=None):
        return super().add_column(
            Text(label) if isinstance(label, str) else label, width=width, key=key, default=default
        )

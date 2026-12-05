"""Schema worksheets rendered as native, editable sections and repeatable rows."""

from copy import deepcopy
from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QListWidget, QListWidgetItem, QPlainTextEdit

from .core import assumption_status_label
from .desktop_model import ranked_risk_entries
from .desktop_widgets import button, card, combo, disclosure, entry, label, row, set_value, value_of
from .field_ai import can_draft_path
from .form_model import ENUM_CHOICES, blank, conditional_node_fields, normalize_ids, parse, rename_grid_label


def lookup(data, path, default=None):
    try:
        for part in path:
            data = data[part]
    except (KeyError, IndexError, TypeError):
        return default
    return data


def put(data, path, value):
    parent = data
    for i, part in enumerate(path[:-1]):
        empty = [] if isinstance(path[i + 1], int) else {}
        if isinstance(parent, list):
            while len(parent) <= part:
                parent.append(deepcopy(empty))
            parent = parent[part]
        else:
            parent = parent.setdefault(part, empty)
    if isinstance(parent, list):
        while len(parent) <= path[-1]:
            parent.append("")
    parent[path[-1]] = value


class Form:
    def __init__(self, editor):
        self.editor = editor
        self.state = editor.session.method_state
        self.method = editor.session.method_id
        self.fields = {}
        self.sections = []
        self.row_disclosures = {}

    def focus_entry(self, index):
        path = ("entries", index)
        self.row_disclosures[("entries",)].setChecked(True)
        self.row_disclosures[path].setChecked(True)
        _spec, widget, _initial = self.fields[(*path, "statement")]
        widget.setFocus()
        self.editor.viewport.ensureWidgetVisible(widget)

    def toggles(self, layout):
        def display(opened):
            for toggle in self.sections:
                toggle.setChecked(opened)

        layout.addLayout(
            row(
                button("Expand sections", lambda: display(True)),
                button("Collapse sections", lambda: display(False)),
                button("Refresh linked labels", self.editor.refresh_form),
                None,
            )
        )

    def field(self, layout, spec, path=None, *, parent_kind="", depth=0):
        path = path or (spec.key,)
        value = lookup(self.state, path)
        if depth > 38:
            layout.addWidget(label("This branch is too deep for the form. Use Advanced JSON to work with it."))
            return
        if spec.kind == "generated":
            return
        if spec.kind in {"object", "conditional_node"}:
            toggle, inner = disclosure(layout, spec.label, opened=self.editor.folded.get(path, True))
            self.sections.append(toggle)
            toggle.toggled.connect(lambda opened: self.editor.folded.update({path: opened}))
            kind = value.get("type", "") if isinstance(value, dict) else ""
            for child in spec.children or conditional_node_fields(self.method):
                if not child.show_for or kind in child.show_for:
                    self.field(inner, child, (*path, child.key), parent_kind=kind, depth=depth + 1)
            return
        if spec.kind == "rows":
            if self.method == "sensitivity" and (path == ("range",) or path[-1] == "scores"):
                self.sensitivity_values(layout, spec, path, value, depth)
            else:
                self.list_fields(layout, spec, path, value, parent_kind, depth)
            return
        if spec.kind == "keyed_grid":
            layout.addWidget(label(spec.label, "field"))
            labels = self.references(spec.reference)
            existing = value if isinstance(value, dict) else {}
            if not labels and not existing:
                layout.addWidget(label(f"Name the {spec.reference}, then choose Refresh linked labels."))
            for heading in dict.fromkeys([*labels, *existing]):
                self.field(
                    layout,
                    replace(spec.children[0], label=heading if heading in labels else f"{heading} · previous label"),
                    (*path, heading),
                    depth=depth + 1,
                )
                if heading not in labels:
                    layout.addWidget(
                        button(
                            "Remove previous judgment",
                            lambda key=heading: self.editor.edit_form(lambda data: lookup(data, path, {}).pop(key)),
                        )
                    )
            return
        text = "" if value is None else str(value)
        if spec.choices == ENUM_CHOICES[("forecasting", "outcome")]:
            text = {None: "Unresolved", 0: "No", 1: "Yes"}.get(value, text)
        if spec.choices == ENUM_CHOICES[("causal_loop", "polarity")]:
            text = {1: "Reinforcing (+1)", -1: "Balancing (-1)"}.get(value, text)
        if type(value) is bool:
            text = "Yes" if value else "No"
        if spec.kind in {"choice", "reference"}:
            choices = {key: key for key in spec.choices} | self.references(spec.reference, path)
            if spec.key == "status" and self.method in {"assumptions", "assumption_mapping"}:
                choices = {key: assumption_status_label(key) for key in choices}
            if text and text not in choices:
                choices[text] = text
            widget = combo([("— Choose —", ""), *((name, key) for key, name in choices.items())], text)
        else:
            widget = entry(text, multiline=spec.multiline)
        widget.setAccessibleName(spec.label)
        widget.setToolTip(spec.help + " " + spec.why)
        widget.setAccessibleDescription(spec.help + " " + spec.why)
        caption = label(spec.label, "field")
        caption.setBuddy(widget)
        layout.addWidget(caption)
        self.editor.track(widget)
        self.fields[path] = spec, widget, value_of(widget)
        if isinstance(widget, QComboBox) and spec.key in {"type", "distribution", "kind"}:
            widget.currentIndexChanged.connect(self.editor.refresh_form)
        if (
            spec.kind in ("text", "long_text")
            and spec.key not in {"chosen", "actual_outcome", "basis", "lessons"}
            and can_draft_path(self.method, path)
        ):
            layout.addLayout(row(widget, button("✦ Draft", lambda: self.editor.draft_field(path, spec.label, widget))))
        else:
            layout.addWidget(widget)

    def sensitivity_values(self, layout, spec, path, value, depth):
        if path == ("range",):
            labels = ["Minimum weight (0–1)", "Maximum weight (0–1)"]
        else:
            labels = [f"{r.get('name') or 'Unnamed criterion'} · score (0–10)" for r in self.state.get("criteria", [])]
        for i, heading in enumerate(labels):
            self.field(layout, replace(spec.children[0], label=heading), (*path, i), depth=depth + 1)
        if not labels:
            layout.addWidget(label("Add criteria before entering scores."))
        if isinstance(value, list) and len(value) > len(labels):
            layout.addWidget(
                label("There are more saved values than labeled inputs. Review them in Advanced JSON.", "error")
            )

    def references(self, source, path=()):
        if not source:
            return {}
        rows = self.state.get(source, [])
        if source == "nodes":
            current = lookup(self.state, path[:-1] + ("id",))
            return {
                node["id"]: str(node.get("label", node["id"]))
                for node in rows
                if node.get("id") and node["id"] != current
            }
        return {
            name: name for row in rows if (name := str(row.get("name", "") if isinstance(row, dict) else row).strip())
        }

    def list_fields(self, layout, spec, path, value, parent_kind, depth):
        rows = value if isinstance(value, list) else []
        singular = spec.item_label or (spec.label[:-1] if spec.label.endswith("s") else spec.label)
        toggle, area = disclosure(layout, f"{spec.label}  ·  {len(rows)}", opened=self.editor.folded.get(path, True))
        self.row_disclosures[path] = toggle
        toggle.toggled.connect(lambda opened: self.editor.folded.update({path: opened}))
        self.sections.append(toggle)
        if not rows:
            area.addWidget(label(spec.help))
        single = len(spec.children) == 1 and spec.children[0].key == "value"
        noun = singular.lower()
        for i, data in enumerate(rows):
            box, tile = card()
            area.addWidget(box)
            name = (
                next(
                    (str(data[k]) for k in ("name", "label", "statement", "title", "question", "mode") if data.get(k)),
                    "",
                )
                if isinstance(data, dict)
                else str(data)
            )
            item_path = (*path, i)
            header, inner = disclosure(
                tile,
                f"{i + 1:02d}  {name[:70] or singular.capitalize()}",
                opened=self.editor.folded.get(item_path, True),
            )
            self.sections.append(header)
            self.row_disclosures[item_path] = header
            header.toggled.connect(lambda opened, p=item_path: self.editor.folded.update({p: opened}))
            kind = parent_kind or (data.get("distribution") or data.get("kind") if isinstance(data, dict) else "")
            if single:
                self.field(inner, spec.children[0], item_path, depth=depth + 1)
            else:
                children = spec.children
                if self.method == "ach" and path == ("evidence",) and all(f.key != "source" for f in children):
                    from .desktop_model import text_field

                    children += (text_field("source", "Source (optional)", long=False),)
                for child in children:
                    if not child.show_for or kind in child.show_for:
                        self.field(inner, child, (*item_path, child.key), depth=depth + 1)
            up = button("↑ Move up", lambda i=i: self.editor.move_row(path, i, -1))
            down = button("↓ Move down", lambda i=i: self.editor.move_row(path, i, 1))
            up.setEnabled(i > 0)
            down.setEnabled(i + 1 < len(rows))
            inner.addLayout(row(up, down, None, button("Remove", lambda i=i: self.editor.remove_row(path, i))))
        text_spec = next(
            (
                f
                for f in spec.children
                if f.kind in ("text", "long_text") and can_draft_path(self.method, (*path, f.key))
            ),
            None,
        )
        add = button(f"+ Add {noun}", lambda: self.add_rows(path, spec, [""], None), primary=not rows)
        draft = (
            button(
                "✦ Suggest rows",
                lambda: self.editor.window.copilot.draft(
                    spec.label,
                    lambda answer: self.add_rows(path, spec, answer.splitlines(), text_spec, ai=True),
                    rows=True,
                ),
            )
            if text_spec and can_draft_path(self.method, path)
            else None
        )
        area.addLayout(row(*(w for w in [add, draft] if w), None))

    def add_rows(self, path, spec, texts, target, *, ai=False):
        def edit(state):
            rows = list(lookup(state, path, []))
            before = len(rows)
            for text in texts:
                if len(spec.children) == 1 and spec.children[0].key == "value":
                    rows.append(text if target else blank(spec.children[0]))
                else:
                    item = {f.key: blank(f) for f in spec.children if f.kind != "generated" and not f.show_for}
                    if target:
                        item[target.key] = text
                    if self.method in {"assumptions", "premortem"}:
                        item["source"] = "AI_ACCEPTED" if ai else "USER"
                    rows.append(item)
            put(state, path, rows)
            if self.method == "sensitivity" and path == ("criteria",):
                for option in state.get("alternatives", []):
                    scores = option.setdefault("scores", [])
                    for i in range(before, len(rows)):
                        while len(scores) < i:
                            scores.append("")
                        scores.insert(i, "")

        if self.editor.form is not self:
            raise ValueError("This suggestion belongs to an earlier view. Request a new draft.")
        return self.editor.edit_form(edit)

    def collect(self):
        state = deepcopy(self.editor.session.method_state)
        renames = []
        for path, (spec, widget, initial) in self.fields.items():
            raw = value_of(widget)
            if raw == initial:
                continue
            value = parse(spec, raw)
            if self.method == "journal" and spec.kind == "date" and value is None:
                value = ""
            if path and len(path) in (2, 3) and isinstance(path[1], int) and (len(path) == 2 or path[2] == "name"):
                old = lookup(state, path)
                if isinstance(old, str) and isinstance(value, str):
                    renames.append((path[0], old, value))
            put(state, path, value)
        for key, old, new in renames:
            new_rows = state.get(key, [])
            if all((item.get("name") if isinstance(item, dict) else item) != old for item in new_rows):
                rename_grid_label(state, self.method, key, old, new)
        return normalize_ids(state)

    def apply_text(self, path, widget, text):
        if self.editor.form is not self or not widget.isVisible():
            raise ValueError("This suggestion belongs to an earlier field. Request a new draft.")
        set_value(widget, text if isinstance(widget, QPlainTextEdit) else " ".join(text.splitlines()))
        if self.method in {"assumptions", "premortem"} and path[-1] == "statement":
            candidate = self.collect()
            put(candidate, (*path[:-1], "source"), "AI_ACCEPTED")
            self.editor.save_state(candidate, "Accepted AI text draft")
        return self.editor.flush()


class RiskNavigator:
    """Risk-sorted view whose actions address source rows, not their display ranks."""

    def __init__(self, form, layout):
        self.form = form
        self.entries = []
        self.expanded = False
        layout.addWidget(label("Risk-ranked entries", "heading"))
        layout.addWidget(label("Ranked from your saved ratings. Unrated drafts appear below the ranked entries."))
        self.listing = QListWidget()
        self.listing.setAccessibleName("Risk-ranked entries")
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.listing.setMinimumHeight(112)
        self.listing.setMaximumHeight(188)
        layout.addWidget(self.listing)
        self.edit = button("Edit selected", self.edit_selected)
        self.remove = button("Remove selected", self.remove_selected)
        self.show = button("Show full text", self.toggle_full_text)
        layout.addLayout(row(self.edit, self.remove, self.show, None))
        self.preview = label("", "field")
        layout.addWidget(self.preview)
        self.listing.currentItemChanged.connect(self.update_selection)
        self.listing.itemActivated.connect(self.edit_selected)
        self.refresh(form.state.get("entries", []))

    def selected_index(self):
        item = self.listing.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def refresh(self, entries):
        selected = self.selected_index()
        self.entries = entries
        self.listing.clear()
        next_row = 0
        for position, (index, rated) in enumerate(ranked_risk_entries(self.form.method, entries)):
            statement = " ".join((entries[index].get("statement") or "").split()) or "Untitled entry"
            prefix = f"{position + 1}.  " if rated else "Unrated · "
            item = QListWidgetItem(prefix + statement)
            item.setData(Qt.ItemDataRole.UserRole, index)
            self.listing.addItem(item)
            if index == selected:
                next_row = position
        if entries:
            self.listing.setCurrentRow(next_row)
        self.update_selection()

    def update_selection(self, *_items):
        index = self.selected_index()
        for action in (self.edit, self.remove, self.show):
            action.setEnabled(index is not None)
        self.preview.setVisible(self.expanded and index is not None)
        if self.expanded and index is not None:
            entry = self.entries[index]
            fields = [entry.get("statement") or "Untitled entry"]
            for key, title in (
                ("basis", "Basis"),
                ("change_mind", "Disproved if"),
                ("category", "Cause cluster"),
                ("owner", "Owner"),
                ("warning_sign", "Early warning sign"),
                ("action", "Validation test" if self.form.method == "assumptions" else "Preventive action"),
            ):
                if text := entry.get(key):
                    fields.append(f"{title}: {text}")
            self.preview.setText("\n\n".join(fields))

    def toggle_full_text(self):
        self.expanded = not self.expanded
        self.show.setText("Hide full text" if self.expanded else "Show full text")
        self.update_selection()

    def edit_selected(self, *_items):
        if (index := self.selected_index()) is not None:
            self.form.focus_entry(index)

    def remove_selected(self):
        if (index := self.selected_index()) is not None:
            self.form.editor.remove_row(("entries",), index)

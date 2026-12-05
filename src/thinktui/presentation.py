"""Choose touch instructions without changing desktop bindings or user-authored text."""


def touch_ui(owner) -> bool:
    return bool(getattr(owner.app, "mobile_layout", False))


def command_label(owner, label: str, shortcut: str) -> str:
    return label if touch_ui(owner) else f"{label}  {shortcut}"


def instructions(owner, desktop: str, touch: str) -> str:
    return touch if touch_ui(owner) else desktop

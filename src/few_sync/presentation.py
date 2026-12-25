import os
from typing import TextIO

_STYLES = {
    "success": ("✅", 32),
    "push": ("📤", 36),
    "pull": ("📥", 36),
    "backup": ("📦", 36),
    "warning": ("⚠️", 33),
    "error": ("❌", 31),
    "dry-run": ("🔍", 36),
    "cleanup": ("🧹", 36),
    "info": ("📝", 36),
    "preview": ("📋", 36),
}


def message(state: str, text: str, stream: TextIO, *, interactive_only: bool = False) -> None:
    if not stream.isatty() or os.getenv("TERM") == "dumb":
        if not interactive_only:
            print(text, file=stream)
        return

    icon, color = _STYLES[state]
    try:
        icon.encode(stream.encoding or "ascii")
    except UnicodeEncodeError:
        pass
    else:
        text = f"{icon} {text}"
    if not os.getenv("NO_COLOR"):
        text = f"\033[{color}m{text}\033[0m"
    print(text, file=stream)

import os
import sys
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


def colorize(text: str, color: int, stream: TextIO) -> str:
    if stream.isatty() and os.getenv("TERM") != "dumb" and not os.getenv("NO_COLOR"):
        return f"\033[{color}m{text}\033[0m"
    return text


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
    print(colorize(text, color, stream), file=stream)


def write_stderr(data: bytes) -> None:
    if hasattr(sys.stderr, "buffer"):
        sys.stderr.flush()
        sys.stderr.buffer.write(data)
        sys.stderr.buffer.flush()
    else:
        sys.stderr.write(data.decode("utf-8", errors="surrogateescape"))


def resolve_context(target: str, directory: str, stream: TextIO) -> None:
    print(file=stream)
    for label, value in (("Remote target:", target), ("Remote directory:", directory)):
        print(colorize(label, 90, stream), value, file=stream)
    print(file=stream)
    hint = "Hint: Check SSH access to the remote target and verify that the remote parent directory exists."
    print(colorize(hint, 33, stream), file=stream)

import os
import re
import stat
import sys
from pathlib import Path

from .config import _exclude
from .manifest import PROTECTED
from .presentation import message


def convert(contents: str, global_exclude: tuple[str, ...] = (), *, native: tuple[str, ...] = PROTECTED) -> tuple[str, ...]:
    lines = [
        (number, line)
        for number, line in enumerate(contents.split("\n"), 1)
        if line.strip(" ") and not line.startswith("#")
    ]
    # A later exception can depend on which parent directories were excluded.
    negated = any(line.startswith("!") for _, line in lines)
    seen = set(native + global_exclude)
    redundant = 0
    accepted = []
    rejected = []
    for number, line in lines:
        if line.startswith("!"):
            reason = "unsupported negation"
        elif negated:
            reason = "possible interaction with a negation"
        elif not re.fullmatch(r"/?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+/?", line):
            reason = "only simple literal paths are supported"
        elif {".", ".."}.intersection(line.split("/")):
            reason = "invalid path component"
        else:
            # Git anchors internal slashes at the root. A trailing slash alone
            # restricts the match to directories at any depth in both tools.
            pattern = line
            if "/" in line.removesuffix("/") and not line.startswith("/"):
                pattern = "/" + line
            try:
                _exclude([pattern])
            except ValueError as error:
                reason = str(error)
            else:
                if pattern in seen:
                    redundant += 1
                else:
                    seen.add(pattern)
                    accepted.append(pattern)
                continue
        rejected.append(f"  Line {number} {line!r}: {reason}")

    message("preview", "PROPOSED exclusions:", sys.stdout)
    for pattern in accepted:
        print(f"  - {pattern}")
    if redundant:
        print(f"Redundant rules: {redundant}")
    if rejected:
        message("warning", "Rejected rules:", sys.stdout)
        print("\n".join(rejected))
        print("Configure rejected rules manually in .few-sync.jsonc.")
    return tuple(accepted)


def offer_import(root: Path, global_exclude: tuple[str, ...], *, native: tuple[str, ...] = PROTECTED) -> tuple[str, ...]:
    path = root / ".gitignore"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ()
    if not stat.S_ISREG(info.st_mode):
        message("warning", "Skipping .gitignore: expected a regular file without symbolic links.", sys.stdout)
        return ()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), encoding="utf-8", newline="") as file:
        if os.fstat(file.fileno()) != info:
            raise ValueError(".gitignore changed during opening")
        proposed = convert(file.read().replace("\r\n", "\n"), global_exclude, native=native)
    while proposed:
        answer = input("Import these exclusions? [Y/n] ").strip().lower()
        if answer in ("n", "no"):
            return ()
        if answer in ("", "y", "yes"):
            return proposed
    return ()

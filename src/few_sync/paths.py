import stat
from dataclasses import dataclass
from pathlib import Path

from .manifest import validate_root

MARKER = ".few-sync.jsonc"


@dataclass(frozen=True)
class Paths:
    root: Path
    project: Path | None

    @property
    def config(self) -> Path:
        return self.root / "conf/config.jsonc"

    @property
    def backups(self) -> Path:
        return self.root / "data/backups"

    @property
    def marker(self) -> Path | None:
        return self.project / MARKER if self.project else None


def exists(path: Path, *, directory: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise ValueError(f"Unsafe path: {path}")
    return True


def resolve_paths(start: Path | None = None, *, project: Path | None = None, candidate=False) -> Paths:
    if not Path.home().is_absolute():
        raise ValueError("Invalid home directory")
    home = Path.home().resolve(strict=True)
    if not home.is_dir() or home == home.parent:
        raise ValueError(f"Unsafe home directory: {home}")
    paths = Paths(home / "few-sync", None)
    for directory in (paths.root, paths.config.parent, paths.backups.parent, paths.backups):
        exists(directory, directory=True)
    exists(paths.config)

    if project is not None:
        current = project.absolute()
        if ".." in current.parts or current.resolve() != current:
            raise ValueError(f"Unsafe project path: {current}")
    else:
        current = (start or Path.cwd()).resolve(strict=True)
    for parent in (current, *current.parents):
        if not exists(parent / MARKER):
            continue
        if project is not None and parent != current:
            raise ValueError(f"Project overlaps existing project: {parent}")
        current = parent
        break
    else:
        if project is None and not candidate:
            return paths

    validate_root(current, home)
    return Paths(paths.root, current)

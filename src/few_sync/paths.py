import json
import stat
from dataclasses import dataclass
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .manifest import validate_root

MARKER = ".few-sync.jsonc"


@dataclass(frozen=True)
class Paths:
    root: Path
    project: Path | None
    editable: bool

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


def application_root(home: Path) -> tuple[Path, bool]:
    metadata = distribution("few-sync").read_text("direct_url.json")
    origin = json.loads(metadata) if metadata else {}
    if not isinstance(origin, dict) or not isinstance(origin.get("dir_info", {}), dict):
        raise ValueError("Invalid installation metadata")
    if not origin.get("dir_info", {}).get("editable"):
        exists(home / ".config", directory=True)
        return home / ".config/few-sync", False

    if not isinstance(origin.get("url"), str):
        raise ValueError("Invalid editable installation origin")
    url = urlsplit(origin["url"])
    root = Path(unquote(url.path))
    if (
        url.scheme != "file"
        or url.netloc not in ("", "localhost")
        or url.query
        or url.fragment
        or not root.is_absolute()
        or root.resolve(strict=True) != root
        or root / "src/few_sync/paths.py" != Path(__file__).resolve(strict=True)
    ):
        raise ValueError("Invalid editable installation origin")
    validate_root(root, home)
    return root, True


def resolve_paths(start: Path | None = None, *, project: Path | None = None, candidate=False, discover=True) -> Paths:
    if not Path.home().is_absolute():
        raise ValueError("Invalid home directory")
    home = Path.home().resolve(strict=True)
    if not home.is_dir() or home == home.parent:
        raise ValueError(f"Unsafe home directory: {home}")
    root, editable = application_root(home)
    paths = Paths(root, None, editable)
    for directory in (paths.root, paths.config.parent, paths.backups.parent, paths.backups):
        exists(directory, directory=True)
    exists(paths.config)

    if not discover:
        return paths

    cwd = (start or Path.cwd()).resolve(strict=True)
    if project is not None:
        current = project.absolute()
        if ".." in current.parts or current.resolve() != current:
            raise ValueError(f"Unsafe project path: {current}")
    else:
        if candidate and cwd == home:
            return paths
        current = cwd
        for parent in (current, *current.parents):
            if exists(parent / MARKER):
                current = parent
                break
        else:
            if not candidate:
                return paths

    paths = Paths(root, current, editable)
    validate_root(current, home)
    return paths

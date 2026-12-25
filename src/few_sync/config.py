import json
import re
from dataclasses import dataclass
from typing import Any

from .manifest import project_path
from .paths import Paths, exists

_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*.*?\*/', re.DOTALL)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key: {key}")
        result[key] = value
    return result


def parse_jsonc(source: str) -> Any:
    def mask(match: re.Match[str]) -> str:
        token = match.group()
        return token if token.startswith('"') else re.sub(r"[^\r\n]", " ", token)

    clean = _TOKEN.sub(mask, source)
    # Keep offsets intact for JSON decoder diagnostics.
    tokens = re.compile(r'"(?:\\.|[^"\\])*"|[^ \t\r\n]')
    chars = list(clean)
    previous = ""
    trailing_comma = None
    for token in tokens.finditer(clean):
        current = token.group()
        if current in ("}", "]") and trailing_comma is not None:
            chars[trailing_comma] = " "
        trailing_comma = None
        if current == "," and previous not in ("", "[", "{", ","):
            trailing_comma = token.start()
        previous = current

    def invalid_constant(value: str) -> None:
        raise ValueError(f"Invalid JSON constant: {value}")

    return json.loads("".join(chars), object_pairs_hook=_unique, parse_constant=invalid_constant)


def _object(value: Any, name: str, *allowed: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    for key in value:
        if key not in allowed:
            raise ValueError(f"Unknown key in {name}: {key}")
    return value


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"{name} must be a nonempty printable string")
    return value


def _exclude(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError("exclude must be a list")
    patterns = []
    for item in value:
        pattern = _string(item, "exclude pattern")
        if (
            pattern != pattern.strip()
            or pattern.startswith(("!", "+", "-", ":"))
            or re.match(r"^[.HSPR](?:,[^/ ]*)? ", pattern)
            or pattern.startswith(("s ", "r ", "f "))
            or len(pattern.encode()) >= 4096
            or ".." in pattern.split("/")
        ):
            raise ValueError(f"Unsafe exclude pattern: {pattern}")
        patterns.append(pattern)
    return tuple(patterns)


@dataclass(frozen=True)
class GlobalConfig:
    rsync: str = "rsync"
    ssh: str = "ssh"
    exclude: tuple[str, ...] = ()
    enabled: bool = True
    retention: int = 10


@dataclass(frozen=True)
class ProjectConfig:
    host: str
    path: str
    exclude: tuple[str, ...]


def _global(value: Any) -> GlobalConfig:
    config = _object(value, "global", "rsync", "ssh", "exclude", "backups")
    backups = _object(config.get("backups", {}), "backups", "enabled", "retention")
    enabled = backups.get("enabled", True)
    retention = backups.get("retention", 10)
    if type(enabled) is not bool:
        raise ValueError("backups.enabled must be a boolean")
    if type(retention) is not int or retention <= 0:
        raise ValueError("backups.retention must be a positive integer")
    return GlobalConfig(
        _string(config.get("rsync", "rsync"), "rsync"),
        _string(config.get("ssh", "ssh"), "ssh"),
        _exclude(config.get("exclude", [])),
        enabled,
        retention,
    )


def _project(value: Any) -> ProjectConfig:
    config = _object(value, "project", "remote", "exclude")
    remote = _object(config.get("remote"), "remote", "host", "path")
    host = _string(remote.get("host"), "remote.host")
    path = _string(remote.get("path"), "remote.path")
    validate_host(host)
    return ProjectConfig(host, project_path(path, absolute=True), _exclude(config.get("exclude", [])))


def validate_host(host: str) -> None:
    if not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*", host):
        raise ValueError("Unsafe remote.host")


def load_config(paths: Paths) -> tuple[GlobalConfig, ProjectConfig | None]:
    file = paths.config
    try:
        global_config = _global(parse_jsonc(file.read_text(encoding="utf-8"))) if exists(file) else GlobalConfig()
        file = paths.marker
        project = _project(parse_jsonc(file.read_text(encoding="utf-8"))) if file and exists(file) else None
        return global_config, project
    except (ValueError, OSError, RecursionError) as error:
        raise ValueError(f"{file}: {error}") from error

import json
import posixpath
import re
from dataclasses import dataclass
from typing import Any

from .manifest import PROTECTED, project_path, validate_host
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
    host: str | None = None
    root: str = "~/"
    unsafe: bool = False

    @property
    def native_exclusions(self) -> tuple[str, ...]:
        return () if self.unsafe else PROTECTED


@dataclass(frozen=True)
class ProjectConfig:
    host: str | None = None
    path: str | None = None
    exclude: tuple[str, ...] = ()

    def effective(self, settings: GlobalConfig, basename: str) -> tuple[str, str]:
        host = self.host or settings.host
        if not host:
            raise ValueError("Set remote.host in the global configuration or run few-sync setup")
        return host, self.path or posixpath.join(settings.root, basename)

    def marker_data(self) -> dict:
        remote = {}
        if self.host:
            remote["host"] = self.host
        if self.path:
            remote["path"] = self.path
        data: dict = {"remote": remote} if remote else {}
        if self.exclude:
            data["exclude"] = self.exclude
        return data


@dataclass(frozen=True)
class Endpoint:
    host: str
    path: str
    exclude: tuple[str, ...]


def _global(value: Any) -> GlobalConfig:
    config = _object(value, "global", "rsync", "ssh", "exclude", "backups", "remote", "unsafe")
    remote = _object(config.get("remote", {}), "remote", "host", "root")
    if "host" not in remote:
        raise ValueError("Set remote.host in the global configuration")
    host = _host(remote)
    root = _string(remote.get("root", "~/"), "remote.root")
    if root not in ("~", "~/", "/"):
        root = project_path(root)
    backups = _object(config.get("backups", {}), "backups", "enabled", "retention")
    enabled = backups.get("enabled", True)
    retention = backups.get("retention", 10)
    if type(enabled) is not bool:
        raise ValueError("backups.enabled must be a boolean")
    if type(retention) is not int or retention <= 0:
        raise ValueError("backups.retention must be a positive integer")
    unsafe = config.get("unsafe", False)
    if type(unsafe) is not bool:
        raise ValueError("unsafe must be a boolean")
    return GlobalConfig(
        _string(config.get("rsync", "rsync"), "rsync"),
        _string(config.get("ssh", "ssh"), "ssh"),
        _exclude(config.get("exclude", [])),
        enabled,
        retention,
        host,
        root,
        unsafe,
    )


def _host(remote: dict[str, Any]) -> str:
    host = _string(remote.get("host"), "remote.host")
    validate_host(host)
    return host


def _project(value: Any) -> ProjectConfig:
    config = _object(value, "project", "remote", "exclude")
    remote = _object(config.get("remote", {}), "remote", "host", "path")
    host = _host(remote) if "host" in remote else None
    path = project_path(_string(remote["path"], "remote.path")) if "path" in remote else None
    return ProjectConfig(host, path, _exclude(config.get("exclude", [])))


def _declared_keys(value: dict[str, Any]) -> frozenset[str]:
    return frozenset(
        f"{key}.{child}" if isinstance(item, dict) else key
        for key, item in value.items()
        for child in (item if isinstance(item, dict) else ("",))
    )


def load_config_with_sources(
    paths: Paths,
) -> tuple[GlobalConfig, ProjectConfig | None, frozenset[str], frozenset[str]]:
    file = paths.config
    try:
        global_present = exists(file)
        global_data = parse_jsonc(file.read_text(encoding="utf-8")) if global_present else {}
        global_config = _global(global_data) if global_present else GlobalConfig()
        file = paths.marker
        project_present = file is not None and exists(file)
        project_data = parse_jsonc(file.read_text(encoding="utf-8")) if file and project_present else {}
        project = _project(project_data) if project_present else None
        return global_config, project, _declared_keys(global_data or {}), _declared_keys(project_data or {})
    except (ValueError, OSError, RecursionError) as error:
        raise ValueError(f"{file}: {error}") from error


def load_config(paths: Paths) -> tuple[GlobalConfig, ProjectConfig | None]:
    settings, project, _, _ = load_config_with_sources(paths)
    return settings, project

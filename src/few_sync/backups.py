import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .config import _project, _unique
from .manifest import backup_name, inventory, probe_storage, stage_path
from .paths import exists
from .presentation import colorize, message


@contextmanager
def lock(store: Path, destination: dict[str, str] | None = None, *, create=True):
    if os.name != "posix":
        raise ValueError("Backup locking requires POSIX")
    import fcntl

    if create:
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
    if store.resolve(strict=True) != store:
        raise ValueError(f"Unsafe storage: {store}")
    directory = os.open(store, os.O_DIRECTORY | os.O_NOFOLLOW)
    handle = None
    try:
        try:
            mode = fcntl.LOCK_SH if destination else fcntl.LOCK_EX
            fcntl.flock(directory, mode | fcntl.LOCK_NB)
            if destination:
                key = hashlib.sha256(json.dumps(destination, sort_keys=True).encode()).hexdigest()
                handle = os.open(
                    f".lock-{key}", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory
                )
                if not stat.S_ISREG(os.fstat(handle).st_mode):
                    raise ValueError("Unsafe destination lock")
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(
                "Backup storage or destination is busy. Wait for the other operation to finish and retry."
            ) from error
        if not os.path.samestat(os.fstat(directory), store.lstat()):
            raise ValueError("Backup storage changed")
        yield
    finally:
        if handle is not None:
            os.close(handle)
        os.close(directory)


def write(folder: Path, record: dict, state: str) -> None:
    temporary = folder / f".{uuid.uuid4().hex}.tmp"
    with temporary.open("x", encoding="utf-8") as file:
        json.dump({**record, "state": state}, file)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(folder / "metadata.json")
    descriptor = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def begin(store: Path, source: dict, destination: dict, push: bool, uid: int | None = None) -> tuple[Path, dict]:
    identifier = uuid.uuid4().hex
    record = {
        "version": 2,
        "id": identifier,
        "date": datetime.now(UTC).isoformat(),
        "direction": "push" if push else "pull",
        "source": source,
        "destination": destination,
    }
    folder = store / backup_name(record)
    folder.mkdir(mode=0o700)
    if push:
        record["uid"] = uid
        record["stage"] = str(stage_path(record))
    write(folder, record, "pending")
    message("backup", f"Backup local: {folder}", sys.stderr)
    try:
        (folder / "files").mkdir(mode=0o700)
        probe_storage(folder / "files")
    except BaseException:
        write(folder, record, "incomplete")
        raise
    return folder, record


def has_files(entries: dict) -> bool:
    return any(value != "directory" for value in entries.values())


def validate_manifest(entries: object) -> None:
    if not isinstance(entries, dict):
        raise ValueError("Invalid manifest")
    for name, value in entries.items():
        if (
            not name
            or name.startswith("/")
            or any(part in ("", ".", "..") for part in name.split("/"))
            or "\0" in name
            or not isinstance(value, str)
            or "\0" in value
            or not (
                value == "directory"
                or re.fullmatch("file:[0-9a-f]{64}", value)
                or (value.startswith("link:") and len(value) > 5)
            )
        ):
            raise ValueError("Invalid manifest entry")


def read(folder: Path) -> dict:
    if not stat.S_ISDIR(folder.lstat().st_mode):
        raise ValueError("Unknown backup")
    if folder.resolve(strict=True) != folder or folder.stat().st_dev != folder.parent.stat().st_dev:
        raise ValueError("Unsafe backup directory")
    path = folder / "metadata.json"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != folder.stat().st_dev:
        raise ValueError("Invalid metadata")
    record = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if (
        not isinstance(record, dict)
        or type(record.get("version")) is not int
        or record["version"] != 2
        or not isinstance(record.get("id"), str)
        or not re.fullmatch("[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", record["id"])
        or record.get("direction") not in ("push", "pull")
        or record.get("state") not in ("pending", "complete", "incomplete")
        or not isinstance(record.get("date"), str)
        or datetime.fromisoformat(record["date"]).utcoffset() != UTC.utcoffset(None)
        or datetime.fromisoformat(record["date"]).isoformat() != record["date"]
    ):
        raise ValueError("Invalid metadata")
    for field in ("source", "destination"):
        endpoint = record.get(field)
        if (
            not isinstance(endpoint, dict)
            or set(endpoint) != {"host", "path"}
            or not isinstance(endpoint["host"], str)
            or not endpoint["host"]
            or not isinstance(endpoint["path"], str)
            or not Path(endpoint["path"]).is_absolute()
            or os.path.normpath(endpoint["path"]) != endpoint["path"]
            or ".." in Path(endpoint["path"]).parts
        ):
            raise ValueError("Invalid endpoint")
    fields = {"version", "id", "date", "direction", "source", "destination", "state"}
    push = record["direction"] == "push"
    local = record["source" if push else "destination"]
    remote = record["destination" if push else "source"]
    if (
        local["host"] != "local"
        or Path(local["path"]).parent == Path(local["path"])
        or "\0" in local["path"]
        or local["path"].startswith("//")
    ):
        raise ValueError("Invalid local endpoint")
    _project({"remote": remote})
    if folder.name != backup_name(record):
        raise ValueError("Invalid backup name")
    if push:
        fields.update(("stage", "uid"))
        if record.get("stage") != str(stage_path(record)):
            raise ValueError("Invalid stage")
    if "manifest" in record:
        fields.add("manifest")
        validate_manifest(record["manifest"])
    if set(record) != fields:
        raise ValueError("Unknown metadata fields")
    if record["state"] == "complete":
        if not has_files(record.get("manifest", {})):
            raise ValueError("Empty or missing manifest")
        if {path.name for path in folder.iterdir()} != {"metadata.json", "files"}:
            raise ValueError("Unexpected backup contents")
        if (folder / "files").lstat().st_dev != folder.stat().st_dev:
            raise ValueError("Unsafe filesystem boundary")
        entries = inventory(folder / "files")
        if entries != record["manifest"]:
            raise ValueError("Unverified backup")
    return record


def local_path(record: dict) -> Path:
    return Path(record["source" if record["direction"] == "push" else "destination"]["path"])


def records(store: Path, *, warn=True) -> dict[Path, dict]:
    if store.resolve() != store:
        raise ValueError(f"Unsafe storage: {store}")
    result = {}
    if not exists(store, directory=True):
        return result
    for folder in sorted(store.iterdir()):
        if folder.name.startswith(".lock-"):
            continue
        try:
            result[folder] = read(folder)
        except (ValueError, OSError, RecursionError):
            if warn:
                message("warning", f"Unrecognized: {folder}", sys.stderr)
    return result


def newest(record: dict) -> tuple[datetime, str]:
    return datetime.fromisoformat(record["date"]), record["id"]


def select_project(selector: str, projects: set[Path]) -> Path:
    if selector in (".", "..") or os.sep in selector or (os.altsep and os.altsep in selector):
        target = Path(selector).resolve()
        matches = [target] if target in projects else []
    else:
        matches = sorted(path for path in projects if path.name == selector)
    if not matches:
        raise ValueError(f"No backups found for project {selector!r}.")
    if len(matches) > 1:
        choices = "\n".join(str(path) for path in matches)
        raise ValueError(f"Ambiguous project {selector!r}. Use --project with one of these paths:\n{choices}")
    return matches[0]


def age(date: datetime, now: datetime, *, compact=False) -> str:
    seconds = (now - date).total_seconds()
    if seconds < 0:
        return "in the future"
    for unit, duration in (
        ("year", 365 * 86400),
        ("month", 30 * 86400),
        ("week", 7 * 86400),
        ("day", 86400),
        ("hour", 3600),
        ("minute", 60),
        ("second", 1),
    ):
        if seconds >= duration or duration == 1:
            count = int(seconds // duration)
            if compact and unit in ("minute", "second"):
                return f"{count} {unit[:3]} ago"
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    raise ValueError("Invalid backup date")


def count_label(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def page(lines: list[str]) -> None:
    output = "\n".join(lines) + "\n"
    if sys.stdout.isatty() and os.getenv("TERM") != "dumb":
        try:
            explicit = shlex.split(os.getenv("PAGER", ""))
        except ValueError:
            explicit = []
        for pager in (explicit, ["less", "-R", "-F", "-X"]):
            if not pager:
                continue
            try:
                sys.stdout.flush()
                subprocess.run(pager, input=output, text=True, check=False)
                return
            except OSError:
                continue
    try:
        sys.stdout.write(output)
        sys.stdout.flush()
    except BrokenPipeError:
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())


def show(entries: dict[Path, dict], project: Path | None, *, catalog: bool) -> None:
    now = datetime.now(UTC)
    lines = []
    ordered = sorted(entries, key=lambda folder: newest(entries[folder]), reverse=True)
    if catalog:
        projects: dict[Path, list[datetime]] = {}
        for folder in ordered:
            record = entries[folder]
            projects.setdefault(local_path(record), []).append(newest(record)[0])
        if not projects:
            lines.append("No projects with backups.")
        paths = sorted(projects)
        paths.sort(key=lambda path: projects[path][0], reverse=True)
        for path in paths:
            dates = projects[path]
            name = colorize(path.name, 34, sys.stdout)
            lines.append(f"{name}  {age(dates[0], now)}  {count_label(len(dates), 'backup')}")
            lines.append("  " + colorize(str(path), 90, sys.stdout))
    else:
        folders = [folder for folder in ordered if project is None or local_path(entries[folder]) == project]
        if not folders:
            lines.append(f"No backups found for {project.name if project else 'any project'}.")
            if project and any(local_path(record).name == project.name for record in entries.values()):
                lines.append("  " + colorize(str(project), 90, sys.stdout))
        icons = {"complete": "✅", "incomplete": "❌", "pending": "⏳"}
        interactive = sys.stdout.isatty() and os.getenv("TERM") != "dumb"
        try:
            "✅❌⏳—".encode(sys.stdout.encoding or "ascii")
        except UnicodeEncodeError:
            interactive = False
        names = Counter(path.name for path in {local_path(entries[f]) for f in folders})
        for folder in folders:
            record = entries[folder]
            direction = record["direction"].upper()
            if interactive:
                direction = colorize(direction, 36, sys.stdout)
            state = icons[record["state"]] if interactive else record["state"]
            fields = [direction, state, age(newest(record)[0], now, compact=True)]
            if project is None:
                path = local_path(record)
                fields.append(str(path) if names[path.name] > 1 else path.name)
            files = "—" if interactive else "unknown files"
            if "manifest" in record:
                files = count_label(sum(v.startswith("file:") for v in record["manifest"].values()), "file")
            lines.append("  ".join([*fields, files]))
            lines.append("  " + (colorize(str(folder), 90, sys.stdout) if interactive else str(folder)))
    page(lines)


def excess(entries: dict[Path, dict], retention: int, project: Path | None, destination=None):
    groups: dict[tuple[str, str], list[Path]] = {}
    for folder, record in entries.items():
        target = record["destination"]
        if record["state"] == "complete" and (destination is None or target == destination):
            groups.setdefault((target["host"], target["path"]), []).append(folder)
    for group in groups.values():
        for folder in sorted(group, key=lambda path: newest(entries[path]), reverse=True)[retention:]:
            if project is None or local_path(entries[folder]) == project:
                yield folder


def manage(store: Path, retention: int, *, destination: dict) -> None:
    entries = records(store, warn=False)
    for folder in excess(entries, retention, None, destination):
        record = entries[folder]
        message("cleanup", f"Removing: {folder}", sys.stderr)
        try:
            if not shutil.rmtree.avoids_symlink_attacks or read(folder) != record:
                raise ValueError("Unsafe cleanup")
            write(folder, record, "incomplete")
            shutil.rmtree(folder)
        except (ValueError, OSError, RecursionError) as error:
            raise ValueError(f"{folder}: {error}") from error


def scoped(store: Path, project: Path | None, selector: str | None, *, warn=True):
    entries = records(store, warn=warn)
    if selector is not None:
        project = select_project(selector, {local_path(record) for record in entries.values()})
    return entries, project


def history(store: Path, action: str, project: Path | None, selector: str | None) -> None:
    entries, project = scoped(store, project, selector)
    show(entries, project, catalog=action == "projects")

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .config import _project, _unique
from .manifest import inventory, probe_storage


@contextmanager
def lock(store: Path, destination: dict[str, str] | None = None):
    if os.name != "posix":
        raise ValueError("Backup locking requires POSIX")
    import fcntl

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
            raise RuntimeError("Backup storage or destination is busy") from error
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


def backup_name(record: dict) -> str:
    direction = record["direction"]
    local = record["source" if direction == "push" else "destination"]
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", Path(local["path"]).name)
    slug = slug.strip("._-")[:64].rstrip("._-") or "project"
    date = datetime.fromisoformat(record["date"])
    stamp = f"{date.year:04d}{date:%m%d-%H%M%S}"
    return f"{stamp}-{slug}-{direction}-{record['id'][:8]}"


def begin(store: Path, source: dict, destination: dict, push: bool) -> tuple[Path, dict]:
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
        record["stage"] = str(Path(destination["path"]).with_name(f".few-sync-{identifier}"))
    write(folder, record, "pending")
    print(f"Backup: {folder}", file=sys.stderr)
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
        fields.add("stage")
        if record.get("stage") != str(Path(remote["path"]).with_name(f".few-sync-{record['id']}")):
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


def manage(store: Path, retention: int, *, listing=False, apply=False, destination=None) -> None:
    if not store.exists():
        return
    groups = {}
    for folder in sorted(store.iterdir()):
        if folder.name.startswith(".lock-"):
            continue
        try:
            record = read(folder)
        except (ValueError, OSError, RecursionError):
            if listing or destination is None:
                print(f"Unrecognized: {folder}", file=sys.stderr)
            continue
        if listing:
            print(f"{folder} {json.dumps(record, sort_keys=True)}")
        elif record["state"] == "complete" and (destination is None or record["destination"] == destination):
            key = tuple(sorted(record["destination"].items()))
            groups.setdefault(key, []).append((datetime.fromisoformat(record["date"]), record["id"], folder, record))
    for group in groups.values():
        for _, _, folder, record in sorted(group, reverse=True)[retention:]:
            print(f"{'Removing' if apply else 'Would remove'}: {folder}", file=sys.stderr)
            if apply:
                if not shutil.rmtree.avoids_symlink_attacks or read(folder) != record:
                    raise ValueError(f"Unsafe cleanup: {folder}")
                write(folder, record, "incomplete")
                shutil.rmtree(folder)

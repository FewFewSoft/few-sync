"""Shared local and remote inventory. Remote execution uses python3 over SSH."""

import hashlib
import json
import os
import re
import shutil
import stat
import sys
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

PROTECTED = (".git", ".few-sync.jsonc")


def validate_host(host: str) -> None:
    if not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*", host):
        raise ValueError("Unsafe remote.host")


def project_path(value: str, *, absolute: bool = False) -> str:
    path = value if absolute else value.removeprefix("~/")
    if (
        (absolute and not path.startswith("/"))
        or (value.startswith("~/") and path.startswith("/"))
        or not re.fullmatch(r"/?[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*/?", path)
        or {".", ".."}.intersection(path.split("/"))
    ):
        raise ValueError("Expected safe POSIX remote project path")
    return value.rstrip("/")


def validate_root(root: Path, home: Path | None = None) -> None:
    system = {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "run", "sbin", "sys", "usr"}
    if (
        not root.is_absolute()
        or not str(root).isprintable()
        or root.anchor != "/"
        or root == root.parent
        or root.parts[1] in system
        or str(root) in {"/home", "/opt", "/root", "/srv", "/tmp", "/var"}
        or any(part in PROTECTED or part.startswith(".few-sync-") for part in root.parts)
    ):
        raise ValueError(f"Unsafe project root: {root}")
    if root == home:
        raise ValueError(f"Unsafe project root: {root}")


def trusted_staging_ancestor(parent: os.stat_result) -> None:
    if parent.st_uid not in (0, os.getuid()) or (parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX):
        raise ValueError("Unsafe staging ancestor")


class RootState(NamedTuple):
    parent: list[int]
    identity: list[int] | None
    content: bool
    empty: bool
    writable: bool


class MissingParent(ValueError):
    pass


def root_state(root: Path, *, remote=False, removal=False) -> RootState:
    if remote and not Path(os.getenv("HOME", "")).is_absolute():
        raise ValueError("Invalid remote HOME")
    home = Path.home().resolve(strict=True)
    if not home.is_dir() or home == home.parent:
        raise ValueError("Invalid home directory")
    validate_root(root, home)
    if removal and (home.is_relative_to(root) or root.is_relative_to(BASE) or BASE.is_relative_to(root)):
        raise ValueError(f"Unsafe removal target: {root}")
    try:
        parent = root.parent.stat()
    except FileNotFoundError as error:
        if removal:
            # Distinguish a missing ancestor from a dangling link or inaccessible path.
            for ancestor in reversed(root.parents):
                try:
                    info = ancestor.lstat()
                except FileNotFoundError:
                    return RootState([info.st_dev, info.st_ino], None, False, True, True)
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError(f"Unsafe project parent: {ancestor}") from error
        raise MissingParent(f"Prepare the parent directory first: {root.parent}") from error
    if not stat.S_ISDIR(parent.st_mode) or root.parent.resolve(strict=True) != root.parent:
        raise ValueError(f"Unsafe project parent: {root.parent}")
    identity = [parent.st_dev, parent.st_ino]
    try:
        info = root.lstat()
    except FileNotFoundError:
        if not removal and not os.access(root.parent, os.W_OK | os.X_OK):
            raise PermissionError(f"Cannot create project under {root.parent}") from None
        return RootState(identity, None, False, True, True)
    if not stat.S_ISDIR(info.st_mode) or root.samefile(home):
        raise ValueError(f"Unsafe project directory: {root}")
    if not os.access(root, os.R_OK | os.X_OK):
        raise PermissionError(f"Cannot access {root}")
    if removal:
        return RootState(identity, [info.st_dev, info.st_ino], False, False, os.access(root, os.W_OK | os.X_OK))
    entries = {item.name for item in root.iterdir()}
    return RootState(
        identity,
        [info.st_dev, info.st_ino],
        bool(entries.difference(PROTECTED)),
        not entries,
        os.access(root, os.W_OK | os.X_OK),
    )


def inventory(root: Path, protected=()) -> dict[str, str]:
    entries = {}
    device = root.lstat().st_dev

    def visit(directory: Path) -> None:
        for path in directory.iterdir():
            if path.name in protected:
                continue
            info = path.lstat()
            if info.st_dev != device:
                raise ValueError(f"Filesystem boundary: {path}")
            key = path.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                entries[key] = "directory"
                visit(path)
            elif stat.S_ISLNK(info.st_mode):
                entries[key] = "link:" + os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                with path.open("rb") as stream:
                    digest = hashlib.sha256()
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                entries[key] = "file:" + digest.hexdigest()
            else:
                raise ValueError(f"Special file: {path}")

    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError(f"Unsafe directory: {root}")
    visit(root)
    return entries


def probe_storage(directory: Path) -> None:
    with (directory / ".probe").open("xb") as file:
        file.write(b"test")
        file.flush()
        os.fsync(file.fileno())
    (directory / ".probe").unlink()


def backup_name(record: dict) -> str:
    direction = record["direction"]
    local = record["source" if direction == "push" else "destination"]
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", Path(local["path"]).name)
    slug = slug.strip("._-")[:64].rstrip("._-") or "project"
    date = datetime.fromisoformat(record["date"])
    stamp = f"{date.year:04d}{date:%m%d-%H%M%S}"
    return f"{stamp}-{slug}-{direction}-{record['id'][:8]}"


BASE = Path("/tmp/few-sync-snapshots")


def stage_path(record: dict) -> Path:
    uid = record.get("uid")
    if type(uid) is not int or not 0 <= uid < 2**32:
        raise ValueError("Invalid stage UID")
    return BASE / str(uid) / backup_name(record)


def resolve_project(value: str) -> Path:
    value = project_path(value)
    root = Path(value)
    if not root.is_absolute():
        home = Path(os.getenv("HOME", ""))
        if not home.is_absolute() or home.resolve(strict=True) != home:
            raise ValueError("Invalid remote HOME")
        root = home / value.removeprefix("~/")
    project_path(str(root), absolute=True)
    return root


def mount_id(fd: int) -> str:
    # A bind mount can share st_dev with its parent.
    with open(f"/proc/self/fdinfo/{fd}") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return line.split()[1]
    raise ValueError("Cannot verify filesystem boundary")


def remove_project(root: Path, state: RootState) -> None:
    if sys.platform != "linux" or not hasattr(os, "O_PATH"):
        raise ValueError("Removal requires Linux mount IDs and O_PATH")
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root.parent, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(parent)
        if [info.st_dev, info.st_ino] != state.parent:
            raise ValueError("Remote parent changed")
        mount = mount_id(parent)

        def visit(base: int, name: str, delete: bool) -> None:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=base)
            try:
                entry = os.fstat(fd)
                if base == parent and [entry.st_dev, entry.st_ino] != state.identity:
                    raise ValueError("Remote project changed")
                if entry.st_dev != info.st_dev or mount_id(fd) != mount:
                    raise ValueError(f"Filesystem boundary: {name}")
                if stat.S_ISDIR(entry.st_mode):
                    child = os.open(".", directory, dir_fd=fd)
                    try:
                        for item in os.listdir(child):
                            visit(child, item, delete)
                    finally:
                        os.close(child)
                if delete:
                    if not os.path.samestat(entry, os.stat(name, dir_fd=base, follow_symlinks=False)):
                        raise ValueError(f"Entry changed: {name}")
                    if stat.S_ISDIR(entry.st_mode):
                        os.rmdir(name, dir_fd=base)
                    else:
                        os.unlink(name, dir_fd=base)
            finally:
                os.close(fd)

        # Detect existing mount boundaries before deleting anything. Check again during deletion.
        visit(parent, root.name, False)
        visit(parent, root.name, True)
    finally:
        os.close(parent)


def remote() -> None:
    action, name = sys.argv[1:3]
    stage = Path(name)
    if action == "uid":
        print(os.getuid())
        return
    if action == "resolve":
        root = resolve_project(json.load(sys.stdin))
        try:
            root_state(root, remote=True)
        except MissingParent:
            print(json.dumps({"missing_parent": str(root.parent)}))
            sys.exit(1)
        print(json.dumps(str(root)))
        return
    if action in ("resolve-removal", "remove-project"):
        request = json.load(sys.stdin)
        value = request if action == "resolve-removal" else request[0]
        root = resolve_project(value)
        state = root_state(root, remote=True, removal=True)
        if action == "resolve-removal":
            print(json.dumps([str(root), state]))
            return
        if root != stage or state.identity is None or list(state) != request[1]:
            raise ValueError("Remote project or parent changed before removal")
        remove_project(root, state)
        print("removed")
        return
    if action in ("state", "mkdir", "serve"):
        state = root_state(stage, remote=True)
        if action == "mkdir":
            if list(state) != json.load(sys.stdin) or state.identity is not None:
                raise ValueError("Remote project changed before creation")
            stage.mkdir(mode=0o700)
            state = root_state(stage, remote=True)
        if action == "serve":
            expected = json.loads(sys.argv[3])
            if list(state) != expected:
                raise ValueError("Remote project changed before rsync")
            if len(sys.argv) > 4 and sys.argv[4] == "staged":
                with stage_lock(Path(sys.argv[5]), sys.argv[6]) as record:
                    if record["destination"]["path"] != name:
                        raise ValueError("Wrong staging destination")
                    os.execvp("rsync", ["rsync", *sys.argv[7:]])
            os.execvp("rsync", ["rsync", *sys.argv[4:]])
        print(json.dumps(state))
        return
    staging(action, stage)


def private(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError(f"Unsafe private directory: {path}")


def space(project: Path, create=False) -> Path:
    validate_root(project)
    if project.resolve() != project or project.is_relative_to(BASE) or BASE.is_relative_to(project):
        raise ValueError("Remote staging overlaps project")
    return user_space(create)


def user_space(create=False) -> Path:
    for parent in reversed(BASE.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Unsafe staging ancestor: {parent}")
        trusted_staging_ancestor(info)
    user = BASE / str(os.getuid())
    for directory in (BASE, user):
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if (
            directory == BASE
            and info.st_uid == 0
            and stat.S_ISDIR(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o1777
        ):
            continue
        private(directory)
    return user


def seal(record: dict) -> bytes:
    data = json.dumps(record, sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest().encode() + b"\n" + data


def write_marker(stage: Path, record: dict) -> None:
    temporary = stage / ".pending"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(seal(record))
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(stage / "metadata.json")


def marker(stage: Path) -> dict:
    if {item.name for item in stage.iterdir()} != {"metadata.json", "files"}:
        raise ValueError("Unexpected stage contents")
    private(stage / "files")
    if (stage / "files").stat().st_dev != stage.stat().st_dev:
        raise ValueError("Unsafe filesystem boundary")
    path = stage / "metadata.json"
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_dev != stage.stat().st_dev
        or info.st_mode & 0o022
    ):
        raise ValueError("Unsafe marker")
    data = path.read_bytes()
    record = json.loads(data.split(b"\n", 1)[1])
    if not isinstance(record, dict) or data != seal(record):
        raise ValueError("Corrupt marker")
    identity = stage.stat()
    fields = {"version", "id", "date", "direction", "source", "destination", "uid", "stage", "identity", "state"}
    if record["state"] == "idle":
        fields.add("manifest")
    date = datetime.fromisoformat(record["date"])
    validate_host(record["destination"]["host"])
    if (
        set(record) != fields
        or record["version"] != 2
        or record["direction"] != "push"
        or record["state"] not in ("active", "idle")
        or record["uid"] != os.getuid()
        or record["identity"] != [identity.st_dev, identity.st_ino]
        or not re.fullmatch("[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", record["id"])
        or date.tzinfo != UTC
        or date.isoformat() != record["date"]
        or set(record["source"]) != {"host", "path"}
        or set(record["destination"]) != {"host", "path"}
        or record["source"]["host"] != "local"
        or os.path.normpath(record["source"]["path"]) != record["source"]["path"]
        or record["source"]["path"].startswith("//")
        or "\0" in record["source"]["path"]
        or not Path(record["source"]["path"]).is_absolute()
        or record["stage"] != str(stage)
        or stage_path(record) != stage
        or space(Path(project_path(record["destination"]["path"], absolute=True))) != stage.parent
    ):
        raise ValueError("Invalid stage identity")
    return record


@contextmanager
def stage_lock(stage: Path, identifier: str | None = None):
    import fcntl

    if stage.parent != user_space():
        raise ValueError("Wrong stage owner")
    private(stage)
    fd = os.open(stage, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(fd), stage.lstat()):
            raise ValueError("Stage changed")
        record = marker(stage)
        # A dropped SSH session can outlive the client. Only an explicit release
        # after retrieval can make a stage eligible for transient cleanup.
        if identifier is not None:
            if record["id"] != identifier or record["state"] != "active":
                raise ValueError("Wrong or inactive stage")
            os.set_inheritable(fd, True)
        yield record
    finally:
        os.close(fd)


def discard(stage: Path, expected: dict) -> None:
    if not shutil.rmtree.avoids_symlink_attacks or inventory(stage / "files") != expected:
        raise ValueError("Unsafe or changed staging directory")
    shutil.rmtree(stage / "files")
    (stage / "metadata.json").unlink()
    stage.rmdir()


def cleanup_tree(folder: Path, *, allow_links: bool, delete=False, expected: str | None = None) -> str:
    """Check mount IDs and pin each directory while visiting its children."""
    if sys.platform != "linux" or not hasattr(os, "O_PATH"):
        raise ValueError("Cleanup requires Linux mount IDs and O_PATH")
    parent = os.open(folder.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    digest = hashlib.sha256()
    try:
        mount = mount_id(parent)
        parent_info = os.fstat(parent)
        # Reject a bind mount of the entire store or private stage directory too.
        ancestor = os.open(folder.parent.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if mount_id(ancestor) != mount:
                raise ValueError(f"Filesystem boundary: {folder.parent}")
        finally:
            os.close(ancestor)
        digest.update(str((parent_info.st_dev, parent_info.st_ino, mount)).encode())

        identities = {}

        def visit(base: int, name: str, parts: tuple[str, ...], removing: bool) -> None:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=base)
            try:
                info = os.fstat(fd)
                if mount_id(fd) != mount or info.st_dev != parent_info.st_dev:
                    raise ValueError(f"Filesystem boundary: {name}")
                if info.st_uid != os.getuid():
                    raise ValueError(f"Wrong owner: {name}")
                directory = stat.S_ISDIR(info.st_mode)
                if not directory and (
                    info.st_nlink != 1
                    or not (stat.S_ISREG(info.st_mode) or (allow_links and stat.S_ISLNK(info.st_mode)))
                ):
                    raise ValueError(f"Unsafe entry: {name}")
                identity = (info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns)
                if removing:
                    if identities.get(parts) != identity:
                        raise ValueError(f"Entry changed: {name}")
                else:
                    identities[parts] = identity
                    digest.update(repr((parts, identity)).encode())
                if directory:
                    child = os.open(".", os.O_DIRECTORY, dir_fd=fd)
                    try:
                        # Keep the marker until all payload entries have been removed.
                        for item in sorted(os.listdir(child), key=lambda item: (item == "metadata.json", item)):
                            visit(child, item, (*parts, item), removing)
                    finally:
                        os.close(child)
                if removing:
                    if not os.path.samestat(info, os.stat(name, dir_fd=base, follow_symlinks=False)):
                        raise ValueError(f"Entry changed: {name}")
                    if directory:
                        os.rmdir(name, dir_fd=base)
                    else:
                        os.unlink(name, dir_fd=base)
            finally:
                os.close(fd)

        visit(parent, folder.name, (folder.name,), False)
        if expected is not None and digest.hexdigest() != expected:
            raise ValueError(f"Tree changed: {folder}")
        if delete:
            visit(parent, folder.name, (folder.name,), True)
        return digest.hexdigest()
    finally:
        os.close(parent)


def stage_token(stage: Path, record: dict) -> tuple[str, str]:
    if record["state"] != "idle":
        raise ValueError("Active or uncertain stage")
    tree = cleanup_tree(stage, allow_links=True)
    if inventory(stage / "files") != record["manifest"]:
        raise ValueError("Changed stage")
    return hashlib.sha256(seal(record) + tree.encode()).hexdigest(), tree


def clean(project: Path, approved: dict | None) -> None:
    result: dict = {"candidates": {}, "preserved": {}, "removed": []}
    try:
        user = space(project)
    except FileNotFoundError:
        if approved:
            raise ValueError("Remote staging disappeared") from None
        print(json.dumps(result))
        return
    if approved is not None and (not isinstance(approved, dict) or not approved):
        raise ValueError("Missing approved stages")
    if approved is not None and any(
        not isinstance(token, str)
        or not re.fullmatch("[0-9a-f]{64}", token)
        or str(Path(name)) != name
        or Path(name).parent != user
        for name, token in approved.items()
    ):
        raise ValueError("Invalid approved stages")
    stages = sorted(user.iterdir()) if approved is None else [Path(name) for name in approved]
    with ExitStack() as locks:
        for stage in stages:
            try:
                with ExitStack() as pending:
                    record = pending.enter_context(stage_lock(stage))
                    token, _ = stage_token(stage, record)
                    if approved is not None:
                        if token != approved[str(stage)]:
                            raise ValueError("Stage changed after preview")
                        locks.enter_context(pending.pop_all())
                    result["candidates"][str(stage)] = token
            except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError) as error:
                result["preserved"][str(stage)] = str(error)
        if approved is not None and not result["preserved"]:
            for stage in stages:
                try:
                    token, tree = stage_token(stage, marker(stage))
                    if token != approved[str(stage)]:
                        raise ValueError("Stage changed before removal")
                    cleanup_tree(stage, allow_links=True, delete=True, expected=tree)
                    result["removed"].append(str(stage))
                except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError) as error:
                    result["preserved"][str(stage)] = str(error)
                    break
    print(json.dumps(result))


def staging(action: str, stage: Path) -> None:
    if action in ("clean", "preview"):
        clean(stage, None if action == "preview" else json.load(sys.stdin))
        return
    if action == "create":
        record = json.load(sys.stdin)
        project = Path(record["destination"]["path"])
        root_state(project, remote=True)
        if stage != stage_path(record) or stage.parent != space(project, create=True):
            raise ValueError("Invalid stage")
        stage.mkdir(mode=0o700)
        private(stage)
        files = stage / "files"
        files.mkdir(mode=0o700)
        private(files)
        probe_storage(files)
        info = stage.stat()
        write_marker(stage, {**record, "identity": [info.st_dev, info.st_ino], "state": "active"})
        marker(stage)
        print("ready")
        return
    with stage_lock(stage, sys.argv[3]) as record:
        if action == "retrieve":
            os.execvp("rsync", ["rsync", *sys.argv[4:]])
        elif action == "inventory":
            print(json.dumps(inventory(stage / "files")))
        elif action == "release":
            expected = json.load(sys.stdin)
            if inventory(stage / "files") != expected:
                raise ValueError("Changed stage")
            write_marker(stage, {**record, "state": "idle", "manifest": expected})
        elif action == "remove":
            discard(stage, json.load(sys.stdin))
            print("removed")
        else:
            raise ValueError("Unknown staging action")


if __name__ == "__main__":
    try:
        remote()
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))

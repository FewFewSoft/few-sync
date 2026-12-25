"""Shared local and remote inventory. Remote execution uses python3 over SSH."""

import hashlib
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import NamedTuple

PROTECTED = (".git", ".ssh", ".few-sync.jsonc")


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
    if home is not None:
        storage = home / "few-sync"
        if root.is_relative_to(storage) or storage.is_relative_to(root):
            raise ValueError(f"Project overlaps storage: {root}")


def trusted_parent(parent: os.stat_result) -> None:
    if parent.st_uid not in (0, os.getuid()) or (parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX):
        raise ValueError("Unsafe project parent")


class RootState(NamedTuple):
    parent: list[int]
    identity: list[int] | None
    content: bool
    empty: bool
    writable: bool


def root_state(root: Path, *, remote=False) -> RootState:
    if remote and not Path(os.getenv("HOME", "")).is_absolute():
        raise ValueError("Invalid remote HOME")
    home = Path.home().resolve(strict=True)
    if not home.is_dir() or home == home.parent:
        raise ValueError("Invalid home directory")
    validate_root(root, home)
    try:
        parent = root.parent.stat()
    except FileNotFoundError as error:
        raise ValueError(f"Prepare the parent directory first: {root.parent}") from error
    if not stat.S_ISDIR(parent.st_mode) or root.parent.resolve(strict=True) != root.parent:
        raise ValueError(f"Unsafe project parent: {root.parent}")
    if remote:
        for ancestor in root.parents:
            try:
                (ancestor / ".few-sync.jsonc").lstat()
            except FileNotFoundError:
                continue
            raise ValueError(f"Remote path overlaps a project: {ancestor}")
    identity = [parent.st_dev, parent.st_ino]
    try:
        info = root.lstat()
    except FileNotFoundError:
        trusted_parent(parent)
        if not os.access(root.parent, os.W_OK | os.X_OK):
            raise PermissionError(f"Cannot create project under {root.parent}") from None
        return RootState(identity, None, False, True, True)
    if not stat.S_ISDIR(info.st_mode) or root.samefile(home):
        raise ValueError(f"Unsafe project directory: {root}")
    if not os.access(root, os.R_OK | os.X_OK):
        raise PermissionError(f"Cannot access {root}")
    entries = {item.name for item in root.iterdir()}
    inventory(root, PROTECTED, check_only=True)
    return RootState(
        identity,
        [info.st_dev, info.st_ino],
        bool(entries.difference(PROTECTED)),
        not entries,
        os.access(root, os.W_OK | os.X_OK),
    )


def inventory(root: Path, protected=(), *, check_only=False) -> dict[str, str]:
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
                if not check_only:
                    entries[key] = "directory"
                visit(path)
            elif stat.S_ISLNK(info.st_mode):
                if not check_only:
                    entries[key] = "link:" + os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                if check_only:
                    continue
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


def remote() -> None:
    action, name = sys.argv[1:3]
    stage = Path(name)
    if action == "resolve":
        value = project_path(json.load(sys.stdin))
        root = Path(value)
        if not root.is_absolute():
            home = Path(os.getenv("HOME", ""))
            if not home.is_absolute() or home.resolve(strict=True) != home:
                raise ValueError("Invalid remote HOME")
            root = home / value.removeprefix("~/")
        path = project_path(str(root), absolute=True)
        root_state(root, remote=True)
        print(json.dumps(path))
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
            os.execvp("rsync", ["rsync", *sys.argv[4:]])
        print(json.dumps(state))
        return
    if action in ("check", "destination"):
        if stage.resolve(strict=True) != stage or stage == stage.parent:
            raise ValueError("Unsafe destination")
        entries = inventory(stage, PROTECTED, check_only=action == "check")
        if action == "destination":
            print(json.dumps(entries))
        return
    if not re.fullmatch(r"\.few-sync-[0-9a-f]{32}", stage.name) or stage.parent.resolve(strict=True) != stage.parent:
        raise ValueError("Unsafe staging parent")
    parent = stage.parent.stat()
    trusted_parent(parent)
    if action == "create":
        destination = Path(json.load(sys.stdin))
        if (
            destination.parent != stage.parent
            or destination.resolve(strict=True) != destination
            or destination.samefile(Path.home())
            or destination.stat().st_dev != parent.st_dev
        ):
            raise ValueError("Unsafe staging destination")
        stage.mkdir(mode=0o700)
    info = stage.lstat()
    if (
        info.st_dev != parent.st_dev
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("Unsafe staging directory")
    if action == "create":
        probe_storage(stage)
        print("ready")
    elif action == "retrieve":
        os.execvp("rsync", ["rsync", *sys.argv[3:]])
    elif action == "inventory":
        print(json.dumps(inventory(stage)))
    elif action == "remove":
        if not shutil.rmtree.avoids_symlink_attacks or inventory(stage) != json.load(sys.stdin):
            raise ValueError("Unsafe or changed staging directory")
        shutil.rmtree(stage)
        print("removed")
    else:
        raise ValueError("Unknown staging action")


if __name__ == "__main__":
    remote()

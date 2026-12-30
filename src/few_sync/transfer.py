import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import backups, manifest
from .config import Endpoint, GlobalConfig
from .presentation import message, write_stderr


def executable(name: str) -> str:
    location = shutil.which(name)
    if not location:
        raise ValueError(f"Executable not found: {name}")
    return os.path.abspath(location)


def connection(host: str, settings: GlobalConfig) -> list[str]:
    if os.name != "posix":
        raise ValueError("Transfers require a POSIX platform")
    return [
        executable(settings.ssh),
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UpdateHostKeys=no",
        "--",
        host,
    ]


def plan(
    root: Path,
    settings: GlobalConfig,
    project: Endpoint,
    ssh: list[str],
    rsync: str,
    remote_state: manifest.RootState,
    *,
    push: bool,
    dry_run: bool,
    bootstrap: bool,
    force: bool,
) -> list[str]:
    guard = remote_script("serve", project.path, json.dumps(remote_state))
    # rsync parses its remote-shell argument with its own quote rules.
    quoted_ssh = '"' + ssh[0].replace('"', '""') + '"'
    remote_shell = " ".join([quoted_ssh, *ssh[1:-2]])
    command = [
        rsync,
        "--recursive",
        "--links",
        "--times",
        "--itemize-changes",
        "--secluded-args",
        "--one-file-system",
        "--no-devices",
        "--no-specials",
        f"--rsh={remote_shell}",
        f"--rsync-path={guard}",
    ]
    if dry_run:
        command.append("--dry-run")
    command.append("--ignore-existing" if bootstrap else "--delete")
    if not force:
        command.append("--update")
    for pattern in settings.native_exclusions + settings.exclude + project.exclude:
        command.append(f"--exclude={pattern}")
    local = f"{root}/"
    remote = f"{project.host}:{project.path}/"
    command.extend(["--", local, remote] if push else ["--", remote, local])
    return command


def has_content(command: list[str], endpoint: str) -> bool:
    # Let rsync apply its own filter grammar, including anchored and directory rules.
    listing = [arg for arg in command[:-3] if arg not in ("--delete", "--dry-run", "--itemize-changes", "--update")]
    result = subprocess.run([*listing, "--list-only", "--", endpoint], stdout=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(f"Cannot check content of {endpoint} (rsync exit {result.returncode})")
    lines = result.stdout.splitlines()
    if not lines or not lines[0].endswith(b" ."):
        raise ValueError("Unexpected rsync listing")
    # --list-only also reports specials and devices skipped by the transfer.
    return any(line.startswith((b"-", b"d", b"l")) for line in lines[1:])


def transfer(
    store: Path,
    root: Path,
    settings: GlobalConfig,
    project: Endpoint,
    ssh: list[str],
    command: list[str],
    verify: Callable[[], None],
    *,
    push: bool,
    dry_run: bool,
    bootstrap: bool,
) -> int:
    if dry_run:
        verify()
        return run(command)
    local = {"host": "local", "path": str(root)}
    remote = {"host": project.host, "path": project.path}
    source, destination = (local, remote) if push else (remote, local)
    with ExitStack() as locks:
        # A pull can delete a lock file inside the mirror. Hold the stable root instead.
        local_store = not push and store.is_relative_to(root)
        if local_store:
            locks.enter_context(backups.lock(root))
        if not local_store or (settings.enabled and not bootstrap):
            locks.enter_context(backups.lock(store, destination))
        verify()
        if not settings.enabled or bootstrap:
            return run(command)
        uid = json.loads(stage_command(ssh, project.path, "uid")) if push else None
        folder, record = backups.begin(store, source, destination, push, uid)
        warning = f"Incomplete backup: {folder}. Inspect the backup and destination before retrying."
        if push:
            warning += f" Check {project.host}:{record['stage']} for files to recover before cleanup."
        try:
            status = backed_up(root, ssh, command, folder, record, verify)
            if status:
                backups.write(folder, record, "incomplete")
                message("warning", warning, sys.stderr)
                return status
        except BaseException:
            message("warning", warning, sys.stderr)
            backups.write(folder, record, "incomplete")
            raise
        if backups.has_files(record["manifest"]):
            backups.manage(store, settings.retention, destination=destination)
        else:
            print("No files backed up.", file=sys.stderr)
            for name in reversed(record["manifest"]):
                (folder / "files" / name).rmdir()
            (folder / "files").rmdir()
            (folder / "metadata.json").unlink()
            folder.rmdir()
        return 0


def run(command: list[str]) -> int:
    status = subprocess.run(command, check=False).returncode
    return 128 - status if status < 0 else status


def remote_script(action: str, stage: str, *args: str) -> str:
    script = Path(manifest.__file__).read_text(encoding="utf-8")
    script = script.replace('BASE = Path("/tmp/few-sync-snapshots")', f"BASE = Path({str(manifest.BASE)!r})")
    return shlex.join(["python3", "-I", "-c", script, action, stage, *args])


class ResolveError(RuntimeError):
    def __init__(self, status: int, target: str, directory: str, stderr: bytes):
        super().__init__(f"Remote resolve failed (SSH exit {status})")
        self.target = target
        self.directory = directory
        self.stderr = stderr


def resolve_directory(requested: str, output: bytes) -> str:
    try:
        data = json.loads(output)
        if isinstance(data, dict) and isinstance(parent := data.get("missing_parent"), str):
            if manifest.project_path(parent, absolute=True) == parent:
                return parent
    except (ValueError, RecursionError):
        pass
    return requested


def stage_command(ssh: list[str], stage: str, action: str, entries=None, *, identifier=None) -> bytes:
    remote = remote_script(action, stage, *([identifier] if identifier else []))
    result = subprocess.run(
        [*ssh, remote],
        input=json.dumps(entries).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if action == "resolve" else None,
        check=False,
    )
    if action == "resolve":
        if not isinstance(entries, str):
            raise ValueError("Expected remote project path")
        if result.returncode:
            directory = resolve_directory(entries, result.stdout)
            raise ResolveError(result.returncode, ssh[-1], directory, result.stderr or b"")
        if result.stderr:
            write_stderr(result.stderr)
    if result.returncode:
        raise RuntimeError(f"Remote {action} failed (SSH exit {result.returncode}): {stage}")
    return result.stdout


def check_backup_target(command: list[str], root: Path, folder: Path) -> None:
    # Ask rsync about actual changes, respecting all user filters. A backup
    # cannot safely be written into a directory being deleted or replaced.
    result = subprocess.run(
        [command[0], "--dry-run", "--out-format=%i %n", *command[1:]],
        stdout=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Cannot verify backup target: {folder}")
    relative = os.fsencode(folder.relative_to(root))
    for line in result.stdout.splitlines():
        name = line[12:].rstrip(b"/")
        if name == relative or name.startswith(relative + b"/") or relative.startswith(name + b"/"):
            if line.startswith(b".d"):
                continue
            raise ValueError(f"Mirror would modify the active backup: {folder}")


def backed_up(
    root: Path,
    ssh: list[str],
    command: list[str],
    folder: Path,
    record: dict,
    verify: Callable[[], None],
) -> int:
    files = folder / "files"
    stage = record.get("stage")
    destination = Path(record["destination"]["path"])

    if stage:
        if Path(stage).is_relative_to(destination) or destination.is_relative_to(stage):
            raise ValueError("Remote staging overlaps project")
        if stage_command(ssh, stage, "create", record) != b"ready\n":
            raise ValueError("Remote staging not confirmed")
        guard = next(i for i, arg in enumerate(command) if arg.startswith("--rsync-path="))
        command[guard] += " " + shlex.join(["staged", stage, record["id"]])
    elif files.stat().st_dev != root.stat().st_dev:
        raise ValueError("Local backups must share the destination filesystem")
    elif folder.is_relative_to(root):
        check_backup_target(command, root, folder)
    target = Path(stage) / "files" if stage else files
    command[1:1] = ["--backup", f"--backup-dir={target}"]
    verify()
    status = run(command)
    if status:
        return status
    if stage:
        expected = json.loads(stage_command(ssh, stage, "inventory", identifier=record["id"]))
        retrieval = [
            command[0],
            "--recursive",
            "--links",
            "--times",
            "--secluded-args",
            "--one-file-system",
            "--no-devices",
            "--no-specials",
            "--fsync",
            next(arg for arg in command if arg.startswith("--rsh=")),
            f"--rsync-path={remote_script('retrieve', stage, record['id'])}",
            "--",
            f"{record['destination']['host']}:{stage}/files/",
            f"{files}/",
        ]
        status = run(retrieval)
        if status:
            return status
    try:
        entries = manifest.inventory(files)
        if stage and entries != expected:
            raise ValueError("Remote backup verification failed")
        record["manifest"] = entries
        if stage:
            backups.write(folder, record, "pending")
    except (ValueError, OSError):
        if stage:
            stage_command(ssh, stage, "release", expected, identifier=record["id"])
        raise
    if stage:
        if stage_command(ssh, stage, "remove", entries, identifier=record["id"]) != b"removed\n":
            raise ValueError("Remote cleanup not confirmed")
    if backups.has_files(entries):
        backups.write(folder, record, "complete")
    return 0

import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from . import backups, manifest
from .config import GlobalConfig, ProjectConfig

PROTECTED = manifest.PROTECTED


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
    project: ProjectConfig,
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
    for pattern in PROTECTED + settings.exclude + project.exclude:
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
    return len(lines) > 1


def transfer(
    store: Path,
    root: Path,
    settings: GlobalConfig,
    project: ProjectConfig,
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
    print("Destination lock applies only to this local installation. Other clients can still write.", file=sys.stderr)
    with backups.lock(store, destination):
        verify()
        if not settings.enabled or bootstrap:
            return run(command)
        folder, record = backups.begin(store, source, destination, push)
        try:
            status = backed_up(root, ssh, command, folder, record, verify)
            if status:
                backups.write(folder, record, "incomplete")
                print(f"Incomplete backup: {folder}", file=sys.stderr)
                return status
        except BaseException:
            print(f"Incomplete backup: {folder}", file=sys.stderr)
            backups.write(folder, record, "incomplete")
            raise
        if backups.has_files(record["manifest"]):
            backups.manage(store, settings.retention, apply=True, destination=destination)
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
    return shlex.join(["python3", "-I", "-c", script, action, stage, *args])


def stage_command(ssh: list[str], stage: str, action: str, entries=None) -> bytes:
    remote = remote_script(action, stage)
    result = subprocess.run([*ssh, remote], input=json.dumps(entries).encode(), stdout=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(f"Remote {action} failed (SSH exit {result.returncode}): {stage}")
    return result.stdout


def backed_up(
    root: Path, ssh: list[str], command: list[str], folder: Path, record: dict, verify: Callable[[], None]
) -> int:
    files = folder / "files"
    stage = record.get("stage")
    destination = Path(record["destination"]["path"])

    def current():
        if stage:
            return json.loads(stage_command(ssh, str(destination), "destination"))
        return manifest.inventory(root, PROTECTED)

    if stage:
        if Path(stage).is_relative_to(destination) or destination.is_relative_to(stage):
            raise ValueError("Remote staging overlaps project")
        print(f"Remote staging: {record['destination']['host']}:{stage}", file=sys.stderr)
        if stage_command(ssh, stage, "create", str(destination)) != b"ready\n":
            raise ValueError("Remote staging not confirmed")
    elif files.stat().st_dev != root.stat().st_dev:
        raise ValueError("Local backups must share the destination filesystem")
    before = current()
    command[1:1] = ["--backup", f"--backup-dir={stage or files}"]
    verify()
    status = run(command)
    if status:
        return status
    after = current()
    if stage:
        expected = json.loads(stage_command(ssh, stage, "inventory"))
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
            f"--rsync-path={remote_script('retrieve', stage)}",
            "--",
            f"{record['destination']['host']}:{stage}/",
            f"{files}/",
        ]
        status = run(retrieval)
        if status:
            return status
    entries = manifest.inventory(files)
    for name, value in before.items():
        if value != "directory" and after.get(name) != value and entries.get(name) != value:
            raise ValueError(f"Missing or changed backup: {name}")
    record["manifest"] = entries
    if stage:
        if entries != expected:
            raise ValueError("Remote backup verification failed")
        backups.write(folder, record, "pending")
        if stage_command(ssh, stage, "remove", entries) != b"removed\n":
            raise ValueError("Remote cleanup not confirmed")
    if backups.has_files(entries):
        backups.write(folder, record, "complete")
    return 0

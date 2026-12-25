import json
import os
import shlex
import sys
from pathlib import Path

from . import manifest, transfer
from .config import GlobalConfig, ProjectConfig, load_config, validate_host
from .paths import MARKER, Paths, exists, resolve_paths


def confirm(prompt: str) -> None:
    if input(f"{prompt} [y/N] ").strip().lower() not in ("y", "yes"):
        raise ValueError("Cancelled")


def defaults(paths: Paths, non_interactive: bool = False) -> GlobalConfig:
    if non_interactive:
        return GlobalConfig()
    confirm(f"Create global configuration at {paths.config}?")
    while True:
        answer = input("Enable backups? [Y/n] ").strip().lower()
        if answer in ("", "y", "yes", "n", "no"):
            return GlobalConfig(enabled=answer not in ("n", "no"))


def write_config(path: Path, data: dict) -> None:
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, indent=2)
        file.write("\n")


def initialize(paths: Paths, settings: GlobalConfig) -> None:
    paths.config.parent.mkdir(parents=True, exist_ok=True)
    write_config(paths.config, {"exclude": [], "backups": {"enabled": settings.enabled, "retention": 10}})


def setup(paths: Paths, non_interactive: bool) -> None:
    settings, project = load_config(paths)
    if not exists(paths.config):
        settings = defaults(paths, non_interactive)
        if resolve_paths() != paths or load_config(paths) != (GlobalConfig(), project):
            raise ValueError("Configuration changed during setup")
        initialize(paths, settings)
    paths.backups.mkdir(parents=True, exist_ok=True)
    print(f"Global exclusions: {list(settings.exclude)}")
    print(f"Project exclusions: {list(project.exclude) if project else []}")
    print(f"Global configuration: {paths.config}")
    editor = os.getenv("VISUAL") or os.getenv("EDITOR")
    if editor:
        print(f"Edit: {editor} {shlex.quote(str(paths.config))}")


def remote_state(ssh: list[str], path: str, expected: manifest.RootState | None = None) -> manifest.RootState:
    action = "state" if expected is None else "mkdir"
    state = json.loads(transfer.stage_command(ssh, path, action, expected))

    def valid_identity(value: object) -> bool:
        return isinstance(value, list) and len(value) == 2 and all(type(n) is int and n >= 0 for n in value)

    if (
        not isinstance(state, list)
        or len(state) != 5
        or not valid_identity(state[0])
        or (state[1] is not None and not valid_identity(state[1]))
        or any(type(flag) is not bool for flag in state[2:])
        or (state[1] is None and state[2:] != [False, True, True])
        or (state[2] and state[3])
    ):
        raise ValueError("Invalid remote project state")
    return manifest.RootState(*state)


def check_nested(root: Path) -> None:
    for directory, children, files in os.walk(root, onerror=raise_error):
        if Path(directory) != root and MARKER in children + files:
            raise ValueError(f"Project overlaps existing project: {directory}")
        children[:] = [child for child in children if child not in manifest.PROTECTED]


def raise_error(error: OSError) -> None:
    raise error


def resolve_remote(ssh: list[str], value: str) -> str:
    value = manifest.project_path(value)
    result = json.loads(transfer.stage_command(ssh, "", "resolve", value))
    if not isinstance(result, str) or manifest.project_path(result, absolute=True) != result:
        raise ValueError("Invalid remote project response")
    if value.startswith("/"):
        matches = result == value
    else:
        matches = result.endswith("/" + value.removeprefix("~/"))
    if not matches:
        raise ValueError("Remote project path mismatch")
    return result


def sync(paths: Paths, *, explicit: str | None = None, requested: str, dry_run: bool, force: bool) -> int:
    if explicit is not None:
        explicit = manifest.project_path(explicit)
        if paths.project is None:
            paths = resolve_paths(project=Path.cwd() / Path(explicit).name)
    root, marker = paths.project, paths.marker
    assert root is not None and marker is not None
    settings, project = load_config(paths)
    global_missing = not exists(paths.config)
    marker_missing = project is None
    if dry_run and (global_missing or marker_missing):
        missing = [str(path) for path in (paths.config, marker) if not exists(path)]
        if marker_missing:
            missing.append("SSH host")
        raise ValueError(f"Dry-run requires configuration: {', '.join(missing)}")
    if global_missing:
        settings = defaults(paths)
    value = explicit
    if project is None:
        print(f"Missing local marker: {marker}")
        host = input("SSH host: ")
        validate_host(host)
        if value is None:
            value = input("Remote path (absolute or relative to SSH home): ")
    else:
        host = project.host
    ssh = transfer.connection(host, settings)
    if value is not None:
        resolved = resolve_remote(ssh, value)
        if project is None:
            project = ProjectConfig(host, resolved, ())
        elif project.path != resolved:
            raise ValueError(f"Remote project conflicts with marker: {host}:{project.path}")
    assert project is not None

    remote = Path(project.path)
    manifest.validate_root(remote)
    for local in (root, paths.root):
        if remote.is_relative_to(local) or local.is_relative_to(remote):
            raise ValueError(f"Remote path overlaps local project or storage: {remote}")
    left = manifest.root_state(root)
    if marker_missing and left.identity is not None:
        check_nested(root)
    right = remote_state(ssh, project.path)
    local_missing, remote_missing = left.identity is None, right.identity is None
    bootstrap = local_missing or remote_missing
    both_missing = local_missing and remote_missing
    push = remote_missing if bootstrap else requested == "push"
    if not (right if push else left).writable or (marker_missing and not left.writable):
        raise PermissionError("Cannot write destination or local marker")
    if marker_missing and not local_missing:
        manifest.trusted_parent(root.stat())
    direction = "push" if push else "pull"
    label = f"{root} <-> {project.host}:{project.path}"
    rsync = transfer.executable(settings.rsync) if not both_missing else ""
    print(f"Local: {root}\nRemote: {project.host}:{project.path}\nDirection: {direction}")
    if bootstrap or marker_missing:
        if local_missing:
            print(f"Create local directory: {root}")
        if remote_missing:
            print(f"Create remote directory: {project.path}")
        if marker_missing:
            print(f"Create local marker: {marker}")
        if both_missing:
            print("Create both projects without transfer or deletion.")
        elif bootstrap:
            print(f"Initial {direction} from the existing project without deletion.")
            if direction != requested:
                print(f"Reversing requested {requested} to {direction} for this operation only.")
        else:
            print(f"Mirror {direction}: delete destination-only entries except exclusions and protected paths.")
        if dry_run:
            return 0
        confirm("Proceed with this plan?")

    def verify() -> None:
        if resolve_paths(project=root) != paths or exists(paths.config) == global_missing:
            raise ValueError("Configuration changed during synchronization")
        if load_config(paths) != (GlobalConfig() if global_missing else settings, None if marker_missing else project):
            raise ValueError("Configuration changed during synchronization")
        if value is not None and resolve_remote(ssh, value) != project.path:
            raise ValueError("Remote project changed during synchronization")
        if remote_state(ssh, project.path) != right or manifest.root_state(root) != left:
            raise ValueError("Project changed during synchronization")
        if local_missing and not marker_missing and {entry.name for entry in root.iterdir()} != {MARKER}:
            raise ValueError("New local directory contains unexpected entries")
        if marker_missing and left.identity is not None:
            manifest.trusted_parent(root.stat())
            check_nested(root)

    if not dry_run and (global_missing or marker_missing or bootstrap):
        verify()
        if global_missing:
            initialize(paths, settings)
            global_missing = False
            if bootstrap:
                verify()
        if bootstrap:
            if local_missing:
                root.mkdir(mode=0o700)
                new = manifest.root_state(root)
                if new.parent != left.parent or new.identity is None or not new.empty:
                    raise ValueError("New local directory changed or is not empty")
                left = new
            if remote_missing:
                if local_missing:
                    verify()
                new = remote_state(ssh, project.path, right)
                if new.parent != right.parent or new.identity is None or not new.empty:
                    raise ValueError("New remote directory changed or is not empty")
                right = new
        if marker_missing:
            verify()
            write_config(marker, {"remote": {"host": project.host, "path": project.path}, "exclude": []})
            marker_missing = False
            left = left._replace(empty=False)
        if both_missing:
            verify()
            return 0

    command = transfer.plan(
        root, settings, project, ssh, rsync, right, push=push, dry_run=dry_run, bootstrap=bootstrap, force=force
    )
    print(
        "Warning: timestamps cannot detect all conflicts. --update skips newer regular files of the same "
        "type only. Links and type changes can still replace newer entries.",
        file=sys.stderr,
    )

    def needs_confirmation() -> bool:
        source, destination = (left, right) if push else (right, left)
        if not destination.content:
            return False
        filtered = settings.exclude or project.exclude
        if source.content and (not filtered or transfer.has_content(command, command[-2])):
            return False
        return not filtered or transfer.has_content(command, command[-1])

    dangerous = not dry_run and not bootstrap and needs_confirmation()
    if dangerous:
        confirm(f"Empty source. Delete all synchronizable destination content by {direction} ({label})?")
        verify()

    def verify_transfer() -> None:
        if not dry_run and not bootstrap and needs_confirmation() != dangerous:
            raise ValueError("Synchronizable content changed during synchronization")
        verify()

    try:
        status = transfer.transfer(
            paths.backups,
            root,
            settings,
            project,
            ssh,
            command,
            verify_transfer,
            push=push,
            dry_run=dry_run,
            bootstrap=bootstrap,
        )
    except BaseException:
        if bootstrap:
            print(f"Initial {direction} failed. Partial project retained: {label}", file=sys.stderr)
        raise
    if status and bootstrap:
        print(f"Initial {direction} failed. Partial project retained: {label}", file=sys.stderr)
    return status

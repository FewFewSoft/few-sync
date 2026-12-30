import json
import os
import posixpath
import shlex
import sys
import tempfile
from pathlib import Path

from . import exclusions, manifest, transfer
from .config import Endpoint, GlobalConfig, ProjectConfig, load_config, validate_host
from .paths import MARKER, Paths, exists, resolve_paths
from .presentation import message


def confirm(prompt: str, *, default_yes: bool = False) -> None:
    choice = "[Y/n]" if default_yes else "[y/N]"
    answer = input(f"{prompt} {choice} ").strip().lower()
    if answer not in ("y", "yes") and not (default_yes and not answer):
        raise ValueError("Cancelled")


def defaults(paths: Paths, non_interactive: bool = False, *, setup: bool = False) -> GlobalConfig:
    if non_interactive:
        raise ValueError(f"Run few-sync setup interactively or set remote.host in {paths.config}")
    if setup:
        confirm(f"Create global configuration at {paths.config}?")
    while True:
        answer = input("Enable backups? [Y/n] ").strip().lower()
        if answer in ("", "y", "yes", "n", "no"):
            break
    host = input("Default SSH host (required): " if setup else "SSH host: ")
    validate_host(host)
    return GlobalConfig(enabled=answer not in ("n", "no"), host=host)


def write_config(path: Path, data: dict) -> os.stat_result:
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, indent=2)
        file.write("\n")
        file.flush()
        return os.fstat(file.fileno())


def import_after_pull(paths: Paths, created: os.stat_result, data: dict, identity: list[int]) -> None:
    marker = paths.marker
    assert marker is not None
    root = marker.parent
    expected = (json.dumps(data, indent=2) + "\n").encode()

    def check(path: Path, *, moved=False) -> None:
        parent = root.lstat()
        info = path.lstat()
        if (
            [parent.st_dev, parent.st_ino] != identity
            or not os.path.samestat(info, created)
            or info.st_nlink != 1
            or info.st_mode != created.st_mode
            or (not moved and info.st_ctime_ns != created.st_ctime_ns)
        ):
            raise ValueError("Local marker changed")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            if not os.path.samestat(os.fstat(file.fileno()), created) or file.read(len(expected) + 1) != expected:
                raise ValueError("Local marker changed")

    try:
        check(marker)
        settings, _ = load_config(paths)
        patterns = exclusions.offer_import(root, settings.exclude, native=settings.native_exclusions)
        if not patterns:
            return
        # Publish without replacing a file created concurrently at the marker path.
        directory = Path(tempfile.mkdtemp(dir=root))
        original, updated = directory / "original", directory / "updated"
        try:
            write_config(updated, {**data, "exclude": patterns})
            check(marker)
            try:
                marker.rename(original)
                check(original, moved=True)
                os.link(updated, marker)
            except BaseException:
                if not os.path.lexists(original):
                    raise
                try:
                    os.link(original, marker, follow_symlinks=False)
                except OSError as error:
                    raise ValueError(f"Marker conflict. Previous file retained at {original}") from error
                original.unlink()
                raise
            original.unlink()
        finally:
            updated.unlink(missing_ok=True)
            if not os.path.lexists(original):
                directory.rmdir()
    except (EOFError, KeyboardInterrupt, OSError, ValueError) as error:
        message("warning", f"Post-pull .gitignore import skipped: {error or 'cancelled'}", sys.stderr)


def initialize(paths: Paths, settings: GlobalConfig) -> None:
    paths.config.parent.mkdir(parents=True, exist_ok=True)
    data = {"exclude": [], "backups": {"enabled": settings.enabled, "retention": 10}}
    data["remote"] = {"host": settings.host}
    write_config(paths.config, data)


def setup(paths: Paths, non_interactive: bool) -> None:
    settings, project = load_config(paths)
    if not exists(paths.config):
        settings = defaults(paths, non_interactive, setup=True)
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
    shell = Path(os.getenv("SHELL", "")).name
    if shell == "fish":
        print("Optional aliases for configured shell (fish):")
        print("alias --save fpull 'few-sync pull'")
        print("alias --save fpush 'few-sync push'")
    elif shell in ("bash", "zsh"):
        print(f"Optional aliases for configured shell ({shell}). Add to your shell configuration for persistence:")
        print("alias fpull='few-sync pull'")
        print("alias fpush='few-sync push'")
    message("success", "Configuration ready.", sys.stdout)


def remote_state(ssh: list[str], path: str, expected: manifest.RootState | None = None) -> manifest.RootState:
    action = "state" if expected is None else "mkdir"
    state = json.loads(transfer.stage_command(ssh, path, action, expected))

    return parse_state(state)


def parse_state(state: list) -> manifest.RootState:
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


def resolve_remote(ssh: list[str], value: str) -> str:
    value = manifest.project_path(value)
    if value.startswith("/"):
        manifest.validate_root(Path(value))
    result = json.loads(transfer.stage_command(ssh, "", "resolve", value))
    return checked_path(value, result)


def checked_path(value: str, result: object) -> str:
    if not isinstance(result, str) or manifest.project_path(result, absolute=True) != result:
        raise ValueError("Invalid remote project response")
    if value.startswith("/"):
        matches = result == value
    else:
        matches = result.endswith("/" + value.removeprefix("~/"))
    if not matches:
        raise ValueError("Remote project path mismatch")
    manifest.validate_root(Path(result))
    return result


def remove_project(paths: Paths, *, dry_run: bool) -> None:
    if not paths.project or not paths.marker or not exists(paths.config):
        raise ValueError("Removal requires existing global configuration and a local project marker")
    settings, project = load_config(paths)
    if project is None:
        raise ValueError("Missing local project marker")
    host, value = project.effective(settings, paths.project.name)
    ssh = transfer.connection(host, settings)
    response = json.loads(transfer.stage_command(ssh, "", "resolve-removal", value))
    if not isinstance(response, list) or len(response) != 2:
        raise ValueError("Invalid remote removal response")
    resolved = checked_path(value, response[0])
    state = parse_state(response[1])
    target = f"{host}:{resolved}"
    style = "dry-run" if dry_run else "cleanup"
    if state.identity is None:
        message(style, f"Remote project already absent: {target}", sys.stdout)
        return
    message(style, f"Remote project: {target}", sys.stdout)
    message("warning", "Deletion is irreversible. No backup will be created.", sys.stdout)
    if dry_run:
        return
    confirm("Delete remote project?")
    if resolve_paths() != paths or not exists(paths.config) or load_config(paths) != (settings, project):
        raise ValueError("Configuration changed during confirmation")
    try:
        if transfer.stage_command(ssh, resolved, "remove-project", [value, state]) != b"removed\n":
            raise ValueError("Missing removal confirmation")
    except (OSError, ValueError, RuntimeError) as error:
        raise RuntimeError(f"Removal may be partial: {target}: {error}") from error
    message("success", "Remote project removed.", sys.stdout)


def import_target() -> Paths:
    name = input("Remote project name: ")
    if not name or "/" in name:
        raise ValueError("Expected a single remote project name without a path")
    manifest.project_path(name)
    target = Path.home().resolve(strict=True) / name
    try:
        target.lstat()
    except FileNotFoundError:
        return resolve_paths(project=target)
    raise ValueError(f"Local entry already exists: {target}. Change to the existing project directory if applicable.")


def sync(paths: Paths, *, requested: str, dry_run: bool, force: bool) -> int:
    importing = paths.project is None
    if importing and dry_run:
        raise ValueError("Change to a configured local project directory to preview a pull.")
    root, marker = paths.project, paths.marker
    settings, project = load_config(paths)
    global_missing = not exists(paths.config)
    marker_missing = project is None
    if dry_run and (global_missing or marker_missing):
        assert marker is not None
        missing = [str(path) for path in (paths.config, marker) if not exists(path)]
        if global_missing:
            missing.append("remote.host")
        raise ValueError(f"Dry-run requires configuration: {', '.join(missing)}")
    if global_missing:
        message("info", f"Missing global configuration: {paths.config}", sys.stdout)
    if marker_missing and not importing:
        message("info", f"Missing local marker: {marker}", sys.stdout)
    if global_missing and not marker_missing:
        confirm(f"Create global configuration at {paths.config}?")
    if global_missing:
        settings = defaults(paths)
    if project is None:
        assert settings.host
        host = settings.host
        if importing or not global_missing:
            host = input(f"SSH host [{host}]: ") or host
            validate_host(host)
        if importing:
            paths = import_target()
            root, marker = paths.project, paths.marker
        assert root is not None
        default = posixpath.join(settings.root, root.name)
        value = default
        if not importing:
            value = input(f"Remote path (absolute or relative to SSH home) [{default}]: ") or default
    else:
        assert root is not None
        host, value = project.effective(settings, root.name)
    assert marker is not None
    left = manifest.root_state(root)
    if importing and left.identity is not None:
        raise ValueError(f"Local entry already exists: {root}")
    ssh = transfer.connection(host, settings)
    resolved = resolve_remote(ssh, value)
    if project is None:
        override = None
        if value.rstrip("/").removeprefix("~/") != default.removeprefix("~/"):
            # Only a home-relative default can match a differently spelled absolute path.
            if default.startswith("/") or not resolved.endswith("/" + default.removeprefix("~/")):
                override = resolved
            elif resolve_remote(ssh, default) != resolved:
                override = resolved
        raw = ProjectConfig(host if host != settings.host else None, override)
        value = raw.path or default
    else:
        raw = project
    project = Endpoint(host, resolved, raw.exclude)
    right = remote_state(ssh, project.path)
    if importing and right.identity is None:
        raise ValueError(f"Remote project does not exist: {host}:{resolved}")
    local_missing, remote_missing = left.identity is None, right.identity is None
    bootstrap = local_missing or remote_missing
    both_missing = local_missing and remote_missing
    push = remote_missing if bootstrap else requested == "push"
    if not (right if push else left).writable or (marker_missing and not left.writable):
        raise PermissionError("Cannot write destination or local marker")
    direction = "push" if push else "pull"
    label = f"{root} <-> {project.host}:{project.path}"
    rsync = transfer.executable(settings.rsync) if not both_missing else ""
    if dry_run:
        message("dry-run", "Dry run", sys.stdout, interactive_only=True)
    print(f"Local: {root}\nRemote: {project.host}:{project.path}")
    message(direction, f"Direction: {direction}", sys.stdout)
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
                message(
                    "warning", f"Reversing requested {requested} to {direction} for this operation only.", sys.stdout
                )
        if dry_run:
            return 0
        if marker_missing:
            if bootstrap:
                confirm("Initialize project?", default_yes=True)
            else:
                message(
                    "warning",
                    "Both projects already exist. Destination-only entries will be deleted, "
                    "except excluded and protected paths.",
                    sys.stdout,
                )
                confirm("Initialize project and synchronize?")
        if bootstrap and not both_missing and direction != requested:
            confirm(f"Reverse {requested} to {direction}?")
        elif not marker_missing:
            confirm("Create missing directories?", default_yes=True)

    if marker_missing and not local_missing:
        imported = exclusions.offer_import(root, settings.exclude, native=settings.native_exclusions)
        raw = ProjectConfig(raw.host, raw.path, imported)
        project = Endpoint(host, resolved, raw.exclude)

    def verify() -> None:
        if resolve_paths(project=root) != paths or exists(paths.config) == global_missing:
            raise ValueError("Configuration changed during synchronization")
        if load_config(paths) != (GlobalConfig() if global_missing else settings, None if marker_missing else raw):
            raise ValueError("Configuration changed during synchronization")
        if resolve_remote(ssh, value) != project.path:
            raise ValueError("Remote project changed during synchronization")
        if remote_state(ssh, project.path) != right or manifest.root_state(root) != left:
            raise ValueError("Project changed during synchronization")
        if local_missing and not marker_missing and {entry.name for entry in root.iterdir()} != {MARKER}:
            raise ValueError("New local directory contains unexpected entries")

    created = None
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
            data = raw.marker_data()
            created = write_config(marker, data)
            marker_missing = False
            left = left._replace(empty=False)
        if both_missing:
            verify()
            return 0

    command = transfer.plan(
        root,
        settings,
        project,
        ssh,
        rsync,
        right,
        push=push,
        dry_run=dry_run,
        bootstrap=bootstrap,
        force=force,
    )

    def has_content(state: manifest.RootState, endpoint: str) -> bool:
        # The root shortcut excludes native patterns only in normal mode.
        possible = not state.empty if settings.unsafe else state.content
        return possible and transfer.has_content(command, endpoint)

    def needs_confirmation() -> bool:
        source, destination = (left, right) if push else (right, left)
        return not has_content(source, command[-2]) and has_content(destination, command[-1])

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
            message("warning", f"Initial {direction} failed. Partial project retained: {label}", sys.stderr)
        raise
    if status and bootstrap:
        message("warning", f"Initial {direction} failed. Partial project retained: {label}", sys.stderr)
    if not status and local_missing and not push and created is not None:
        assert left.identity is not None
        import_after_pull(paths, created, data, left.identity)
    return status

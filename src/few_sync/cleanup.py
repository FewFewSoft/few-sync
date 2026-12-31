import json
import re
import sys
from contextlib import nullcontext
from pathlib import Path

from . import backups, bootstrap, manifest, transfer
from .config import GlobalConfig, ProjectConfig, _unique, load_config
from .paths import Paths, exists, resolve_paths
from .presentation import colorize, message


def candidates(paths: Paths, selector: str | None, keep: int, transient: bool, *, warn: bool):
    entries, project = backups.scoped(paths.backups, paths.project, selector, warn=warn)
    if transient:
        folders = (
            folder
            for folder, record in entries.items()
            if record["state"] == "incomplete" and backups.local_path(record) == project
        )
    else:
        folders = backups.excess(entries, keep, project)
    selected = {}
    for folder in folders:
        record = entries[folder]
        try:
            if backups.local_path(record).is_relative_to(paths.backups):
                raise ValueError("Project inside backup storage")
            tree = manifest.cleanup_tree(folder, allow_links=not transient)
            if transient:
                if {item.name for item in folder.iterdir()} != {"metadata.json", "files"}:
                    raise ValueError("Unexpected incomplete backup layout")
                files = manifest.inventory(folder / "files")
                if "manifest" in record and files != record["manifest"]:
                    raise ValueError("Incomplete backup differs from manifest")
            if backups.read(folder) != record:
                raise ValueError("Backup changed")
            selected[folder] = (record, tree)
        except (OSError, ValueError, RecursionError) as error:
            if warn:
                message("warning", f"Preserved: {folder} ({error})", sys.stderr)
    return project, selected


def stages(ssh: list[str], resolved: str, approved: dict | None = None):
    action = "preview" if approved is None else "clean"
    report = json.loads(transfer.stage_command(ssh, resolved, action, approved), object_pairs_hook=_unique)
    if not isinstance(report, dict) or set(report) != {"candidates", "preserved", "removed"}:
        raise ValueError("Invalid remote cleanup report")
    found, preserved, removed = (report[key] for key in ("candidates", "preserved", "removed"))
    if (
        not isinstance(found, dict)
        or not isinstance(preserved, dict)
        or not isinstance(removed, list)
        or any(
            not Path(path).is_absolute() or not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)
            for path, token in found.items()
        )
        or any(not isinstance(error, str) for error in preserved.values())
        or any(not isinstance(path, str) or path not in found for path in removed)
        or len(set(removed)) != len(removed)
        or set(removed).intersection(preserved)
        or (approved is None and (removed or found.keys() & preserved.keys()))
        or (approved is not None and any(approved.get(path) != token for path, token in found.items()))
    ):
        raise ValueError("Invalid remote cleanup report")
    for path, error in preserved.items():
        message("warning", f"Preserved: {path} ({error})", sys.stdout)
    if approved is not None and (preserved or set(removed) != set(approved)):
        for path in approved.keys() - set(removed) - preserved.keys():
            message("warning", f"Preserved: {path}", sys.stdout)
        count = backups.count_label(len(removed), "remote stage")
        raise ValueError(f"Remote cleanup incomplete. Removed 0 incomplete backups and {count}.")
    return found


def run(
    paths: Paths,
    settings: GlobalConfig,
    project: ProjectConfig | None,
    selector: str | None,
    keep: int,
    *,
    transient: bool,
    dry_run: bool,
) -> None:
    store = paths.backups
    scope, local = candidates(paths, selector, keep, transient, warn=True)
    remote = {}
    if transient:
        assert paths.project and project
        host, value = project.effective(settings, paths.project.name)
        ssh = transfer.connection(host, settings)
        resolved = bootstrap.resolve_remote(ssh, value)
        remote = stages(ssh, resolved)
    if not local and not remote:
        print(
            "Removed 0 incomplete backups and 0 remote stages." if transient else "No backups eligible for removal.",
            file=sys.stderr,
        )
        return
    count = backups.count_label(len(local), "incomplete backup" if transient else "backup")
    if transient:
        count += " and " + backups.count_label(len(remote), "remote stage")
    if dry_run:
        for folder in local:
            print(f"Would remove: {folder}", file=sys.stderr)
        for stage in remote:
            message("dry-run", f"Would remove: {stage}", sys.stdout)
        print(f"Would remove {count}.", file=sys.stderr)
        return

    prompt = f"Remove {count} for all projects? "
    if transient:
        assert scope
        path = colorize(str(scope), 90, sys.stdout)
        prompt = (
            f"Remove {count}?\n"
            f"Local project: {path}\n"
            f"Remote stages for the SSH user on {host} across all remote projects.\n"
        )
    elif scope:
        path = colorize(str(scope), 90, sys.stdout)
        prompt = f"Remove {count} for {scope.name}?\n  {path}\n"
    prompt += "Deletion is irreversible."
    if transient:
        prompt += " Recoverable or unretrieved files may be lost."
    bootstrap.confirm(f"{prompt} Continue?")
    lock = backups.lock(store, create=False) if exists(store, directory=True) else nullcontext()
    with lock:
        if resolve_paths(discover=paths.project is not None) != paths or load_config(paths) != (settings, project):
            raise ValueError("Configuration changed during cleanup")
        if candidates(paths, selector, keep, transient, warn=False) != (scope, local):
            raise ValueError("Backup candidates changed during cleanup")
        if transient:
            if bootstrap.resolve_remote(ssh, value) != resolved:
                raise ValueError("Remote project changed during cleanup")
            if remote:
                stages(ssh, resolved, remote)
        removed = 0
        for folder, (record, tree) in local.items():
            try:
                if manifest.cleanup_tree(folder, allow_links=not transient) != tree or backups.read(folder) != record:
                    raise ValueError("Backup changed")
                if not transient:
                    backups.write(folder, record, "incomplete")
                    if backups.read(folder) != {**record, "state": "incomplete"}:
                        raise ValueError("Backup changed")
                    if manifest.inventory(folder / "files") != record["manifest"]:
                        raise ValueError("Backup contents changed")
                manifest.cleanup_tree(
                    folder, allow_links=not transient, delete=True, expected=tree if transient else None
                )
            except (OSError, ValueError, RecursionError) as error:
                detail = "Removed " + backups.count_label(removed, "incomplete backup" if transient else "backup")
                if transient:
                    detail += " and " + backups.count_label(len(remote), "remote stage")
                raise ValueError(f"{folder}: {error}. {detail}.") from error
            removed += 1
    message("success", f"Removed {count}.", sys.stderr)

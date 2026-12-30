import argparse
import shutil
import sys
from pathlib import Path

from few_sync import __version__, backups, bootstrap, transfer
from few_sync.config import load_config
from few_sync.paths import exists, resolve_paths
from few_sync.presentation import message, resolve_context, write_stderr


def print_cleanup(report: str, *, dry_run: bool) -> None:
    style = "dry-run" if dry_run else "cleanup"
    for line in report.splitlines(keepends=True):
        if line.startswith("Preserved: "):
            message("warning", line.rstrip("\n"), sys.stdout)
        elif line.startswith(("Remote staging: ", "Would remove: ", "Removing: ")) or line == "No remote stages\n":
            message(style, line.rstrip("\n"), sys.stdout)
        else:
            print(line, end="")


def main() -> int:
    parser = argparse.ArgumentParser(prog="few-sync", description="Orchestrate rsync over SSH.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    init = commands.add_parser("setup", help="Initialize global configuration")
    init.add_argument("--non-interactive", action="store_true", help="Require existing global configuration")
    commands.add_parser("inspect", help="Show effective configuration")
    actions = commands.add_parser(
        "backups", help="List backups or clean local backups and remote stages"
    ).add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    clean = actions.add_parser("clean", allow_abbrev=False)
    clean.add_argument("--dry-run", action="store_true", help="Preview cleanup")
    clean.add_argument("--transient", action="store_true", help="Clean only inactive remote stages for the SSH user")
    for direction in ("push", "pull"):
        sync = commands.add_parser(direction, help=f"{direction.capitalize()} project over SSH", allow_abbrev=False)
        sync.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
        sync.add_argument("--force", action="store_true", help="Allow overwriting newer destination files")
        if direction == "push":
            sync.add_argument(
                "--remove", action="store_true", help="Permanently delete the remote project without backup"
            )
    args = parser.parse_args()
    if args.command == "push" and args.remove and args.force:
        parser.error("--remove is incompatible with --force")
    try:
        if args.command in ("push", "pull"):
            if args.command == "push" and Path.cwd().resolve() == Path.home().resolve(strict=True):
                raise ValueError("Change to a local project directory before running push.")
            if args.command == "push" and args.remove:
                bootstrap.remove_project(resolve_paths(), dry_run=args.dry_run)
                return 0
            paths = resolve_paths(candidate=True)
            status = bootstrap.sync(paths, requested=args.command, dry_run=args.dry_run, force=args.force)
            if status == 0 and not args.dry_run:
                message("success", "Synchronization completed.", sys.stderr, interactive_only=True)
            return status
        paths = resolve_paths()
        if args.command == "setup":
            bootstrap.setup(paths, args.non_interactive)
            return 0
        settings, project = load_config(paths)
        if args.command == "backups":
            if args.action == "list":
                backups.manage(paths.backups, settings.retention, listing=True)
            elif args.transient:
                if project is None:
                    raise ValueError("A configured project is required")
                assert paths.project
                host, value = project.effective(settings, paths.project.name)
                ssh = transfer.connection(host, settings)
                resolved = bootstrap.resolve_remote(ssh, value)
                message("dry-run" if args.dry_run else "cleanup", f"Remote host: {host} ({resolved})", sys.stderr)
                if not args.dry_run:
                    bootstrap.confirm(
                        "Remote stages may contain unretrieved files. Deletion is irreversible. Continue?"
                    )
                    if resolve_paths() != paths or load_config(paths) != (settings, project):
                        raise ValueError("Configuration changed during cleanup")
                    if bootstrap.resolve_remote(ssh, value) != resolved:
                        raise ValueError("Remote project changed during cleanup")
                action = "preview" if args.dry_run else "clean"
                report = transfer.stage_command(ssh, resolved, action).decode()
                print_cleanup(report, dry_run=args.dry_run)
            else:
                eligible = False
                if args.dry_run:
                    message("dry-run", "Dry run", sys.stderr, interactive_only=True)
                    eligible = backups.manage(paths.backups, settings.retention, dry_run=True)
                elif exists(paths.backups, directory=True):
                    with backups.lock(paths.backups):
                        eligible = backups.manage(paths.backups, settings.retention)
                if not eligible:
                    message("dry-run" if args.dry_run else "cleanup", "No backups eligible for removal.", sys.stderr)
            return 0
        print(f"Global configuration: {paths.config} ({'present' if exists(paths.config) else 'missing'})")
        print(f"Project root: {paths.project or 'none'}")
        if args.command == "inspect":
            print(f"Backups: {settings.enabled}, retention: {settings.retention}, location: {paths.backups}")
            print(f"Default SSH host: {settings.host or 'none'}")
            print(f"Global exclusions: {list(settings.exclude)}")
            print(f"Remote root: {settings.root}")
            if project and paths.project:
                host, path = project.effective(settings, paths.project.name)
                print(f"Remote: {host}:{path}")
            print(f"Project exclusions: {list(project.exclude) if project else []}")
            print(f"Unsafe: {settings.unsafe}")
            print(f"Protected: {', '.join(settings.native_exclusions) or 'none'}")
        for name, executable in (("rsync", settings.rsync), ("ssh", settings.ssh)):
            if shutil.which(executable):
                print(f"{name}: {executable} (available)")
            else:
                message("error", f"{name}: {executable} (not found)", sys.stdout)
    except EOFError:
        message("warning", "Cancelled: end of input", sys.stderr)
        return 1
    except KeyboardInterrupt:
        message("warning", "Interrupted", sys.stderr)
        return 130
    except transfer.ResolveError as error:
        message("error", f"Error: {error}", sys.stderr)
        if error.stderr:
            write_stderr(error.stderr)
            if not error.stderr.endswith(b"\n"):
                print(file=sys.stderr)
        resolve_context(error.target, error.directory, sys.stderr)
        return 1
    except (ValueError, OSError, RuntimeError) as error:
        message("error", f"Error: {error}", sys.stderr)
        return 1
    return 0

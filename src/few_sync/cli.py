import argparse
import shutil
import sys

from few_sync import __version__, backups, bootstrap
from few_sync.config import load_config
from few_sync.paths import exists, resolve_paths
from few_sync.transfer import PROTECTED


def main() -> int:
    parser = argparse.ArgumentParser(prog="few-sync", description="Orchestrate rsync over SSH.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    init = commands.add_parser("setup", help="Initialize global configuration")
    init.add_argument("--non-interactive", action="store_true", help="Use defaults (backups enabled, retention 10)")
    commands.add_parser("inspect", help="Show effective configuration")
    actions = commands.add_parser("backups", help="List or clean local backups").add_subparsers(
        dest="action", required=True
    )
    actions.add_parser("list")
    actions.add_parser("clean").add_argument(
        "--apply", action="store_true", help="Remove complete backups beyond retention"
    )
    for direction in ("push", "pull"):
        sync = commands.add_parser(direction, help=f"{direction.capitalize()} project over SSH", allow_abbrev=False)
        sync.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
        sync.add_argument("--project", help="Remote project path, absolute or relative to the SSH home (including ~/)")
        sync.add_argument("--force", action="store_true", help="Allow overwriting newer destination files")
    args = parser.parse_args()
    try:
        if args.command in ("push", "pull"):
            paths = resolve_paths(candidate=args.project is None)
            return bootstrap.sync(
                paths, explicit=args.project, requested=args.command, dry_run=args.dry_run, force=args.force
            )
        paths = resolve_paths()
        if args.command == "setup":
            bootstrap.setup(paths, args.non_interactive)
            return 0
        settings, project = load_config(paths)
        if args.command == "backups":
            if args.action == "list":
                backups.manage(paths.backups, settings.retention, listing=True)
            elif args.apply and exists(paths.backups, directory=True):
                with backups.lock(paths.backups):
                    backups.manage(paths.backups, settings.retention, apply=True)
            else:
                backups.manage(paths.backups, settings.retention)
            return 0
        print(f"Global configuration: {paths.config} ({'present' if exists(paths.config) else 'defaults'})")
        print(f"Project root: {paths.project or 'none'}")
        if args.command == "inspect":
            print(f"Backups: {settings.enabled}, retention: {settings.retention}, location: {paths.backups}")
            print(f"Global exclusions: {list(settings.exclude)}")
            if project:
                print(f"Remote: {project.host}:{project.path}")
            print(f"Project exclusions: {list(project.exclude) if project else []}")
            print(f"Protected: {', '.join(PROTECTED)}")
        for name, executable in (("rsync", settings.rsync), ("ssh", settings.ssh)):
            status = "available" if shutil.which(executable) else "not found"
            print(f"{name}: {executable} ({status})")
    except EOFError:
        print("Cancelled: end of input", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except (ValueError, OSError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0

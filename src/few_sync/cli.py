import argparse
import sys
from pathlib import Path

from few_sync import __version__, backups, bootstrap, cleanup, inspection, transfer
from few_sync.config import load_config
from few_sync.paths import resolve_paths
from few_sync.presentation import message, resolve_context, write_stderr


def nonnegative(value: str) -> int:
    if not value.isascii() or not value.isdecimal():
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return int(value)


_DESCRIPTION = "Synchronize projects over SSH with rsync and optional local recovery backups."
_TAGLINE = "rsync for sandboxed development, with a seat belt included."
_COMMANDS = {
    "setup": "Initialize global configuration",
    "inspect": "Show effective project configuration",
    "backups": "Manage recovery backups and remote stages",
    "push": "Synchronize a local project to a remote host",
    "pull": "Synchronize a remote project to the local host",
}


class MainParser(argparse.ArgumentParser):
    def format_help(self) -> str:
        commands = "\n".join(f"  {name:<11}{description}" for name, description in _COMMANDS.items())
        return (
            f"usage: {self.prog} [-h] [--version] COMMAND ...\n\n"
            f"{_DESCRIPTION}\n\nCommands:\n{commands}\n\n"
            "Options:\n"
            "  -h, --help     Show this help message and exit\n"
            "  --version      Show program version and exit\n\n"
            f"{_TAGLINE}\n"
        )


def backup_scope(command: argparse.ArgumentParser, *, implicit=False) -> None:
    scope = command.add_mutually_exclusive_group()
    prefix = "implicit_" if implicit else ""
    scope.add_argument("--all", dest=prefix + "all", action="store_true", help="Select all projects")
    scope.add_argument("--project", dest=prefix + "project", metavar="NAME_OR_PATH", help="Select a specific project")


def main() -> int:
    parser = MainParser(prog="few-sync", description=_DESCRIPTION, epilog=_TAGLINE)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", parser_class=argparse.ArgumentParser)
    init = commands.add_parser("setup", help=_COMMANDS["setup"])
    init.add_argument("--non-interactive", action="store_true", help="Require existing global configuration")
    commands.add_parser("inspect", help=_COMMANDS["inspect"])
    history = commands.add_parser(
        "backups",
        help=_COMMANDS["backups"],
        allow_abbrev=False,
        description="Manage local recovery backups.",
        epilog=(
            "backups defaults to list. List and clean default to the current project. "
            "Outside a project, --all or --project is required. Place selectors after list or clean, "
            "or directly after backups for implicit list. Transient cleanup requires the current project."
        ),
    )
    backup_scope(history, implicit=True)
    actions = history.add_subparsers(dest="action")
    actions.add_parser("projects", help="List projects with backups", allow_abbrev=False)
    listing = actions.add_parser("list", help="List backups (default)", allow_abbrev=False)
    backup_scope(listing)
    clean = actions.add_parser("clean", help="Clean backups after confirmation", allow_abbrev=False)
    backup_scope(clean)
    clean.add_argument("--dry-run", action="store_true", help="Preview cleanup")
    clean.add_argument(
        "--keep", type=nonnegative, metavar="N", help="Keep N newest complete backups per destination (default 0)"
    )
    clean.add_argument(
        "--transient", action="store_true", help="Clean current incomplete backups and inactive stages for the SSH user"
    )
    for direction in ("push", "pull"):
        sync = commands.add_parser(direction, help=_COMMANDS[direction], allow_abbrev=False)
        sync.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
        sync.add_argument("--force", action="store_true", help="Allow overwriting newer destination files")
        if direction == "push":
            sync.add_argument(
                "--remove", action="store_true", help="Permanently delete the remote project without backup"
            )
    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "push" and args.remove and args.force:
        parser.error("--remove is incompatible with --force")
    discover = True
    transient = False
    if args.command == "backups":
        if args.action is None:
            args.action = "list"
            args.all, args.project = args.implicit_all, args.implicit_project
        elif args.implicit_all or args.implicit_project is not None:
            history.error("Place --all or --project after list or clean.")
        if args.action == "projects":
            discover = False
        else:
            discover = not args.all and args.project is None
            transient = args.action == "clean" and args.transient
            if transient and (not discover or args.keep is not None):
                clean.error("--transient is incompatible with --all, --project and --keep")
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
        paths = resolve_paths(discover=discover)
        if args.command == "setup":
            bootstrap.setup(paths, args.non_interactive)
            return 0
        if args.command == "inspect":
            inspection.show(paths)
            return 0
        if args.command == "backups" and discover and paths.project is None:
            raise ValueError("No project configuration found. Use --all or --project <name>.")
        settings, project = load_config(paths)
        if args.command == "backups":
            if discover and project is None:
                raise ValueError("No project configuration found. Use --all or --project <name>.")
            selector = args.project if args.action != "projects" else None
            if args.action == "clean":
                cleanup.run(
                    paths, settings, project, selector, args.keep or 0, transient=transient, dry_run=args.dry_run
                )
            else:
                backups.history(paths.backups, args.action, paths.project, selector)
            return 0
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

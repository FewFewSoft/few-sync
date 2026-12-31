import os
import shutil
import sys
import textwrap

from .config import load_config_with_sources
from .manifest import PROTECTED
from .paths import Paths, exists
from .presentation import colorize

_ORIGIN_COLORS = {"Default": 90, "Global": 36, "Project": 35}
_LABEL_WIDTH = len("Project configuration")


def show(paths: Paths) -> None:
    settings, project, global_keys, project_keys = load_config_with_sources(paths)
    interactive = sys.stdout.isatty() and os.getenv("TERM") != "dumb"
    colored = interactive and not os.getenv("NO_COLOR")

    def paint(value: str, color: int) -> str:
        return colorize(value, color, sys.stdout)

    def origin_value(value: str, origin: str) -> str:
        return paint(value, _ORIGIN_COLORS[origin])

    def status(ok: bool) -> str:
        if interactive:
            icon = "✅" if ok else "❌"
            try:
                icon.encode(sys.stdout.encoding or "ascii")
            except UnicodeEncodeError:
                pass
            else:
                return paint(icon, 32 if ok else 31)
        return paint("Available" if ok else "Missing", 32 if ok else 31)

    def heading(title: str, *, first: bool = False) -> None:
        if not first:
            print()
        print(paint(title, 1))

    def line(label: str, value: str) -> None:
        print(f"  {label:<{_LABEL_WIDTH}}  {value}")

    def source(key: str, *, scope: str = "Global") -> str:
        keys = global_keys if scope == "Global" else project_keys
        return scope if key in keys else "Default"

    def summary(patterns: tuple[str, ...]) -> str:
        return f"Custom ({len(patterns)})" if patterns else "[]"

    def boolean(value: bool) -> str:
        return str(value).lower()

    host = project.host if project and project.host else settings.host
    host_origin = "Project" if "remote.host" in project_keys else source("remote.host")
    path_origin = "Project" if "remote.path" in project_keys else source("remote.root")
    project_path_value = (
        project.path if project and project.path is not None else (paths.project.name if paths.project else "None")
    )
    if project and paths.project and host:
        host, remote_path = project.effective(settings, paths.project.name)
        destination = f"{origin_value(host, host_origin)}:{origin_value(remote_path, path_origin)}"
    else:
        destination = paint("Not resolved", 31)
    project_exclude = project.exclude if project else ()

    heading("Paths", first=True)
    line(
        "Global configuration",
        origin_value(str(paths.config), "Global") if exists(paths.config) else paint("Not found", 31),
    )
    line("Backup directory", origin_value(str(paths.backups), "Global"))
    line(
        "Project configuration",
        origin_value(str(paths.marker), "Project") if project is not None else paint("Not found", 31),
    )
    line("Project root", origin_value(str(paths.project), "Project") if paths.project else paint("Not resolved", 31))
    line("Remote destination", destination)

    global_rows = (
        ("rsync", settings.rsync, source("rsync")),
        ("ssh", settings.ssh, source("ssh")),
        ("backups.enabled", boolean(settings.enabled), source("backups.enabled")),
        ("backups.retention", str(settings.retention), source("backups.retention")),
        ("remote.host", settings.host or "None", source("remote.host")),
        ("remote.root", settings.root, source("remote.root")),
        ("unsafe", boolean(settings.unsafe), source("unsafe")),
        ("exclude", summary(settings.exclude), source("exclude")),
    )
    project_rows = (
        ("remote.host", host or "None", host_origin),
        ("remote.path", project_path_value, source("remote.path", scope="Project")),
        ("exclude", summary(project_exclude), source("exclude", scope="Project")),
    )
    dependencies = {
        name: status(shutil.which(executable) is not None)
        for name, executable in (("rsync", settings.rsync), ("ssh", settings.ssh))
    }
    value_width = max(
        len("Value"),
        *(
            len(value) + (len(" Available") if key in dependencies else 0)
            for key, value, _ in (*global_rows, *project_rows)
        ),
    )

    for title, rows in (("Global configuration", global_rows), ("Project configuration", project_rows)):
        heading(title)
        if not colored:
            line("JSON key", f"{'Value':<{value_width}}  Source")
        for key, value, origin in rows:
            rendered = origin_value(value, origin)
            if key in dependencies:
                rendered += " " + dependencies[key]
            if not colored:
                # The check and cross emoji occupy two terminal columns.
                display_width = len(rendered) + rendered.endswith(("✅", "❌"))
                rendered += " " * (value_width - display_width) + "  " + origin
            line(key, rendered)

    heading("Exclusions")
    for label, patterns in (("Default", PROTECTED), ("Global", settings.exclude), ("Project", project_exclude)):
        value = ", ".join(patterns) or "None"
        if label == "Default" and settings.unsafe and not colored:
            value += " (disabled)"
        if interactive:
            width = max(20, shutil.get_terminal_size().columns - 11)
            value = "\n           ".join(textwrap.wrap(value, width, break_long_words=False, break_on_hyphens=False))
        value_origin = label if label == "Default" else source("exclude", scope=label)
        value = origin_value(value, value_origin)
        if label == "Default" and settings.unsafe and colored:
            value = "\033[9m" + value
        print(f"  {origin_value(f'{label:<7}', label)}  {value}")

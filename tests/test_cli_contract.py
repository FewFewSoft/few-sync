import json
import re
import shutil
import sys
from pathlib import Path

import pytest

from few_sync import cli
from few_sync.config import parse_jsonc
from few_sync.paths import MARKER, resolve_paths

FIXTURES = Path(__file__).parent / "fixtures"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def profile(tmp_path, monkeypatch):
    shutil.copytree(FIXTURES / "inspect/profile", tmp_path, dirs_exist_ok=True)
    monkeypatch.chdir(tmp_path / "user-profile/src")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLUMNS", "120")
    return tmp_path


@pytest.mark.parametrize("args", [[], ["-h"], ["--help"]])
def test_help_contract(monkeypatch, capsys, args):
    def forbidden(*args, **kwargs):
        pytest.fail("Help must not resolve or read configuration")

    monkeypatch.setattr(cli, "resolve_paths", forbidden)
    monkeypatch.setattr(cli, "load_config", forbidden)
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setattr(sys, "argv", ["few-sync", *args])
    if args:
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == 0
    else:
        assert cli.main() == 0
    assert capsys.readouterr() == ((FIXTURES / "help.txt").read_text(), "")


def inspect(monkeypatch, capsys, *, tty=False):
    monkeypatch.setattr(sys, "argv", ["few-sync", "inspect"])
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    assert cli.main() == 0
    report = capsys.readouterr()
    assert report.err == ""
    return report.out


def colored_reference(profile):
    expected = (FIXTURES / "inspect/expected-color.txt").read_text().replace("<HOME>", str(profile))
    for label, code in {"bold": 1, "green": 32, "cyan": 36, "magenta": 35, "gray": 90}.items():
        expected = expected.replace(f"<{label}>", f"\033[{code}m").replace(f"</{label}>", "\033[0m")
    return expected


@pytest.mark.parametrize("tty", [False, True])
def test_inspect_contract(profile, monkeypatch, capsys, tty):
    expected = (
        colored_reference(profile)
        if tty
        else (FIXTURES / "inspect/expected.txt").read_text().replace("<HOME>", str(profile))
    )
    assert inspect(monkeypatch, capsys, tty=tty) == expected
    assert resolve_paths().project == profile / "user-profile"


def test_inspect_missing_prerequisites(profile, monkeypatch, capsys):
    (profile / "user-profile" / MARKER).unlink()
    resolve_paths().config.unlink()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    actual = inspect(monkeypatch, capsys, tty=True)
    assert actual.count("\033[31m❌\033[0m") == 2
    assert actual.count("\033[31mNot found\033[0m") == 2
    assert actual.count("\033[31mNot resolved\033[0m") == 2
    plain = ANSI.sub("", actual)
    assert "Project configuration  Not found" in plain
    assert "Global configuration\n" in plain
    assert "Project configuration\n" in plain
    assert "Dependencies" not in plain
    assert "Remote destination     Not resolved" in plain


def test_inspect_explicit_defaults_and_project_override(profile, monkeypatch, capsys):
    paths = resolve_paths()
    config = parse_jsonc(paths.config.read_text())
    config.update({"unsafe": True, "backups": {"enabled": False, "retention": 10}, "ssh": "ssh", "exclude": []})
    paths.config.write_text(json.dumps(config))
    assert paths.marker
    paths.marker.write_text('{"remote":{"host":"sandbox","path":"~/user-profile"},"exclude":[]}')
    actual = inspect(monkeypatch, capsys, tty=True)
    for key, value, code in (
        ("ssh", "ssh", 36),
        ("unsafe", "true", 36),
        ("backups.enabled", "false", 36),
        ("backups.retention", "10", 36),
        ("remote.host", "sandbox", 35),
        ("remote.path", "~/user-profile", 35),
        ("exclude", "[]", 36),
        ("exclude", "[]", 35),
        ("remote.root", "~/", 90),
        ("remote.host", "fixture-worker", 36),
    ):
        suffix = " \033[32m✅\033[0m" if key == "ssh" else ""
        assert f"  {key:21}  \033[{code}m{value}\033[0m{suffix}\n" in actual
    assert "  \033[90mDefault\033[0m  \033[9m\033[90m.git, .few-sync.jsonc\033[0m" in actual
    assert "\033[35msandbox\033[0m:\033[35m~/user-profile\033[0m" in actual
    plain = inspect(monkeypatch, capsys)
    assert "Default  .git, .few-sync.jsonc (disabled)" in plain
    assert re.search(r"exclude\s+\[\]\s+Project", plain)


@pytest.mark.parametrize(
    ("global_remote", "project_remote", "host", "path", "host_color", "path_color", "key"),
    [
        ({"host": "global-host"}, {}, "global-host", "~/user-profile", 36, 90, "remote.root"),
        (
            {"host": "global-host", "root": "~/"},
            {"host": "project-host"},
            "project-host",
            "~/user-profile",
            35,
            36,
            "remote.root",
        ),
        ({"host": "global-host"}, {"path": "/srv/example"}, "global-host", "/srv/example", 36, 35, "remote.path"),
        (
            {"host": "global-host", "root": "/work"},
            {"host": "project-host", "path": "/srv/example"},
            "project-host",
            "/srv/example",
            35,
            35,
            "remote.path",
        ),
    ],
)
def test_inspect_mixed_destination(
    profile, monkeypatch, capsys, global_remote, project_remote, host, path, host_color, path_color, key
):
    paths = resolve_paths()
    paths.config.write_text(json.dumps({"remote": global_remote}))
    assert paths.marker
    paths.marker.write_text(json.dumps({"remote": project_remote}))
    actual = inspect(monkeypatch, capsys, tty=True)
    assert f"\033[{host_color}m{host}\033[0m:\033[{path_color}m{path}\033[0m" in actual
    assert re.search(rf"^  {re.escape(key)}\s+", actual, re.MULTILINE)
    assert re.search(r"^  remote.root\s+", actual, re.MULTILINE)
    assert re.search(r"^  remote.path\s+", actual, re.MULTILINE)


def test_inspect_no_color(profile, monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")
    actual = inspect(monkeypatch, capsys, tty=True)
    expected = (FIXTURES / "inspect/expected-no-color.txt").read_text().replace("<HOME>", str(profile))
    assert actual == expected


def test_inspect_nearest_parent_with_custom_exclusions(profile, monkeypatch, capsys):
    nested = profile / "user-profile/src"
    (nested / MARKER).write_text('{"exclude":["build/","*.tmp"]}')
    child = nested / "nested"
    child.mkdir()
    monkeypatch.chdir(child)
    actual = inspect(monkeypatch, capsys)
    assert str(nested / MARKER) in actual
    assert f"  {'Project root':21}  {nested}" in actual
    assert "fixture-worker:~/src" in actual
    assert re.search(r"exclude\s+Custom \(2\)\s+Project", actual)
    assert "Project  build/, *.tmp" in actual


def test_inspect_dumb_terminal(profile, monkeypatch, capsys):
    monkeypatch.setenv("TERM", "dumb")
    actual = inspect(monkeypatch, capsys, tty=True)
    expected = (FIXTURES / "inspect/expected.txt").read_text().replace("<HOME>", str(profile))
    assert actual == expected


def test_inspect_dependency_status_on_configured_executables(profile, monkeypatch, capsys):
    paths = resolve_paths()
    config = parse_jsonc(paths.config.read_text())
    config.update({"rsync": "/opt/bin/custom-rsync", "ssh": "/opt/bin/custom-ssh"})
    paths.config.write_text(json.dumps(config))
    calls = []

    def which(name):
        calls.append(name)
        return name if name.endswith("custom-rsync") else None

    monkeypatch.setattr(shutil, "which", which)
    actual = inspect(monkeypatch, capsys, tty=True)
    assert calls == ["/opt/bin/custom-rsync", "/opt/bin/custom-ssh"]
    assert "\033[36m/opt/bin/custom-rsync\033[0m \033[32m✅\033[0m" in actual
    assert "\033[36m/opt/bin/custom-ssh\033[0m \033[31m❌\033[0m" in actual
    assert "Dependencies" not in actual


def test_inspect_inherited_project_path_uses_basename_not_root(profile, monkeypatch, capsys):
    paths = resolve_paths()
    paths.config.write_text('{"remote":{"host":"global-host","root":"/srv/projects"}}')
    actual = inspect(monkeypatch, capsys, tty=True)
    assert f"  {'remote.root':21}  \033[36m/srv/projects\033[0m\n" in actual
    assert f"  {'remote.path':21}  \033[90muser-profile\033[0m\n" in actual
    assert "\033[36mglobal-host\033[0m:\033[36m/srv/projects/user-profile\033[0m" in actual

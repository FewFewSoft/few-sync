import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from few_sync.config import GlobalConfig, load_config, parse_jsonc
from few_sync.paths import resolve_paths

MARKER = ".few-sync.jsonc"
PROJECT = '{"remote":{"host":"alias","path":"/srv/project"}}'


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FEW_SYNC_HOME", raising=False)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def test_jsonc():
    assert parse_jsonc(r'{"x":["//", "/*", "a\",}", /* note */], // line' + "\n}") == {"x": ["//", "/*", 'a",}']}


@pytest.mark.parametrize("source", ["[,]", "{ , }", "[1,,]", "/*", "NaN", '{"x":1,"x":2}', "[1/*x*/2]"])
def test_invalid_jsonc(source):
    with pytest.raises(ValueError):
        parse_jsonc(source)


def test_examples_and_discovery(workspace):
    samples = Path(__file__).resolve().parents[1] / "conf.samples"
    paths = resolve_paths()
    assert paths.root == workspace.parent / ".config/few-sync"
    assert paths.backups == paths.root / "data/backups"
    assert load_config(paths) == (GlobalConfig(), None)
    paths.config.parent.mkdir(parents=True)
    shutil.copy(samples / "config.jsonc", paths.config)
    nested = workspace / "nested"
    nested.mkdir()
    (workspace / MARKER).write_text(PROJECT)
    shutil.copy(samples / MARKER, nested / MARKER)
    alias = workspace.parent / "alias"
    alias.symlink_to(nested, target_is_directory=True)
    paths = resolve_paths(alias)
    assert paths.project == nested
    settings, project = load_config(paths)
    assert settings == GlobalConfig(host="user@sync.example.org")
    assert project and project.marker_data() == {}
    assert project.effective(settings, nested.name) == ("user@sync.example.org", "~/nested")


@pytest.mark.parametrize(
    "source",
    [
        "{}",
        '{"remote":{"root":"work"}}',
        '{"remote":{"host":"a","root":"../work"}}',
        '{"remote":{"host":"a","path":"work"}}',
        "[]",
        '{"other":1}',
        '{"remote":{"host":null}}',
        '{"remote":{"host":"-bad"}}',
        '{"remote":{"host":"a;cmd"}}',
        '{"remote":{"path":"/srv"}}',
        '{"ssh":null}',
        '{"rsync":false}',
        '{"exclude":"x"}',
        '{"exclude":[1]}',
        '{"exclude":["!"]}',
        '{"exclude":["+ .git"]}',
        '{"backups":{"enabled":1}}',
        '{"backups":{"retention":true}}',
        '{"backups":{"retention":0}}',
        '{"backups":{"retention":1.5}}',
        '{"backups":{"extra":0}}',
    ],
)
def test_invalid_global(workspace, source):
    paths = resolve_paths()
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(source)
    with pytest.raises(ValueError, match="config.jsonc"):
        load_config(paths)


@pytest.mark.parametrize(
    "source",
    [
        '{"remote":{"root":"work"}}',
        '{"remote":{"host":null}}',
        '{"remote":{"host":"-x","path":"/srv"}}',
        '{"remote":{"host":"a;cmd","path":"/srv"}}',
        '{"remote":{"host":"a","path":"/srv/../x"}}',
        '{"remote":{"host":"a","path":"/"}}',
        '{"remote":{"host":"a","path":"/srv","extra":1}}',
    ],
)
def test_invalid_project(workspace, source):
    (workspace / MARKER).write_text(source)
    with pytest.raises(ValueError, match=MARKER):
        load_config(resolve_paths())


def test_unsafe_paths(workspace, monkeypatch):
    (workspace / MARKER).write_text(PROJECT)
    monkeypatch.setenv("FEW_SYNC_HOME", str(workspace))
    assert resolve_paths().root == workspace.parent / ".config/few-sync"
    for root in (Path("/"), workspace.parent):
        with pytest.raises(ValueError):
            resolve_paths(project=root)
    for root in (workspace / "state", workspace.parent / ".config/few-sync"):
        assert resolve_paths(project=root).project == root
    (workspace.parent / MARKER).write_text(PROJECT)
    with pytest.raises(ValueError):
        resolve_paths(workspace.parent)
    paths = resolve_paths()
    paths.root.mkdir(parents=True)
    paths.config.parent.symlink_to(workspace, target_is_directory=True)
    with pytest.raises(ValueError):
        resolve_paths()


def test_symlinked_config_parent(workspace):
    (workspace.parent / ".config").symlink_to(workspace, target_is_directory=True)
    result = subprocess.run(["few-sync", "setup", "--non-interactive"], capture_output=True, text=True)
    assert result.returncode == 1 and "Unsafe path" in result.stderr
    assert not (workspace / "few-sync").exists()


def test_setup(workspace, monkeypatch):
    monkeypatch.setenv("FEW_SYNC_HOME", str(workspace.parent / "state dir"))
    monkeypatch.setenv("VISUAL", "example-editor")
    paths = resolve_paths()
    for args in ([], ["inspect"]):
        result = subprocess.run(["few-sync", *args], capture_output=True, text=True, check=True)
        assert not paths.root.exists()
        if args:
            assert f"{'Global configuration':21}  Not found" in result.stdout
        else:
            assert result.stdout.startswith("usage: few-sync ")
            assert str(paths.config) not in result.stdout
    command = ["few-sync", "setup", "--non-interactive"]
    missing = subprocess.run(command, capture_output=True, text=True)
    assert missing.returncode == 1 and "remote.host" in missing.stderr
    assert not paths.root.exists()
    subprocess.run(["few-sync", "setup"], input="y\n\nalias\n", text=True, check=True)
    assert paths.backups.is_dir()
    assert load_config(paths) == (GlobalConfig(host="alias"), None)
    assert not (workspace / MARKER).exists()
    source = '{"remote":{"host":"alias"},"exclude":["*.tmp"]}'
    paths.config.write_text(source)
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert "example-editor" in result.stdout and "*.tmp" in result.stdout
    assert paths.config.read_text() == source
    paths.config.write_text("{")
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 1 and "config.jsonc" in result.stderr


@pytest.mark.parametrize(("answer", "enabled", "host"), [("", True, "alias"), ("n", False, "user@alias")])
def test_interactive_setup(workspace, answer, enabled, host):
    (workspace / MARKER).write_text('{"remote":{"host":"alias","path":"/srv/project"},"exclude":["tmp/"]}')
    result = subprocess.run(
        ["few-sync", "setup"], input=f"y\n{answer}\n{host}\n", text=True, capture_output=True, check=True
    )
    assert result.stdout.startswith(f"Create global configuration at {resolve_paths().config}? [y/N] ")
    assert "Enable backups? [Y/n] Default SSH host" in result.stdout and "tmp/" in result.stdout
    settings, project = load_config(resolve_paths())
    assert settings.enabled is enabled and settings.host == (host or None)
    assert project and project.host == "alias"


def test_setup_repeat_and_editor_hint(workspace, monkeypatch):
    paths = resolve_paths()
    editor = workspace / "editor"
    editor.write_text("#!/bin/sh\ntouch launched\n")
    editor.chmod(0o755)
    monkeypatch.setenv("VISUAL", str(editor))
    monkeypatch.setenv("EDITOR", "fallback")
    command = ["few-sync", "setup", "--non-interactive"]
    subprocess.run(["few-sync", "setup"], input="y\n\nalias\n", text=True, check=True)
    first = subprocess.run(command, capture_output=True, text=True, check=True)
    before = paths.config.stat()
    second = subprocess.run(["few-sync", "setup"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
    assert first.stdout == second.stdout
    assert f"Edit: {editor} {shlex.quote(str(paths.config))}" in first.stdout
    assert paths.config.stat().st_mtime_ns == before.st_mtime_ns
    assert not (workspace / "launched").exists()


@pytest.mark.parametrize("args", [[], ["inspect"]])
@pytest.mark.parametrize("configured", [False, True])
def test_local_read_only(workspace, monkeypatch, capsys, args, configured):
    import socket

    from few_sync.cli import main

    paths = resolve_paths()
    (workspace / MARKER).write_text('{"remote":{"host":"alias","path":"/srv/project"},"exclude":["tmp/"]}')
    if configured:
        paths.config.parent.mkdir(parents=True)
        paths.config.write_text(
            '{"remote":{"host":"alias"},"exclude":["*.log"],"backups":{"enabled":false,"retention":3}}'
        )

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network or process invocation")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(sys, "argv", ["few-sync", *args])

    def snapshot():
        return {p: p.stat().st_mtime_ns for p in workspace.parent.rglob("*")}

    before = snapshot()
    assert main() == 0
    assert snapshot() == before
    output = capsys.readouterr().out
    if args:
        assert str(workspace) in output
        assert "rsync" in output and "ssh" in output
        assert "alias:/srv/project" in output and "tmp/" in output
        assert any(
            line.split()[:2] == ["backups.retention", str(3 if configured else 10)] for line in output.splitlines()
        )
        assert ("*.log" in output) == configured
    else:
        assert output.startswith("usage: few-sync ")
        assert str(workspace) not in output


@pytest.mark.parametrize("answers", ["", "n\n", "y\n", "y\n\n\n"])
def test_setup_refusal_or_eof(workspace, answers):
    result = subprocess.run(["few-sync", "setup"], input=answers, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert not (workspace.parent / ".config/few-sync").exists()


@pytest.mark.parametrize("source", ["{}", '{"remote":{}}', '{"remote":{"root":"work"}}'])
def test_missing_global_host(workspace, source):
    paths = resolve_paths()
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(source)
    result = subprocess.run(["few-sync", "setup"], capture_output=True, text=True)
    assert result.returncode == 1 and "remote.host" in result.stderr
    assert paths.config.read_text() == source
    assert not paths.backups.exists()


@pytest.mark.parametrize(
    ("marker", "first", "second"),
    [
        ("{}", "alpha:~/project", "beta:work/renamed"),
        ('{"remote":{}}', "alpha:~/project", "beta:work/renamed"),
        ('{"remote":{"host":"fixed"}}', "fixed:~/project", "fixed:work/renamed"),
        ('{"remote":{"path":"~/exact"}}', "alpha:~/exact", "beta:~/exact"),
        ('{"remote":{"path":"relative"}}', "alpha:relative", "beta:relative"),
        (PROJECT, "alias:/srv/project", "alias:/srv/project"),
    ],
)
def test_dynamic_inspect(workspace, monkeypatch, marker, first, second):
    paths = resolve_paths()
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text('{"remote":{"host":"alpha"}}')
    (workspace / MARKER).write_text(marker)

    def inspect():
        return subprocess.check_output(["few-sync", "inspect"], text=True)

    assert f"{'Remote destination':21}  {first}\n" in inspect()
    paths.config.write_text('{"remote":{"host":"beta","root":"work/"}}')
    renamed = workspace.rename(workspace.parent / "renamed")
    monkeypatch.chdir(renamed)
    assert f"{'Remote destination':21}  {second}\n" in inspect()
    assert (renamed / MARKER).read_text() == marker


@pytest.mark.parametrize("value", ["false", "true", "0", "1", "null", '"true"', "[]", "{}"])
def test_global_unsafe_boolean_only(workspace, value):
    paths = resolve_paths()
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text('{"remote":{"host":"alias"},"unsafe":' + value + "}")
    if value not in ("true", "false"):
        with pytest.raises(ValueError, match="unsafe must be a boolean"):
            load_config(paths)
        return
    assert load_config(paths)[0].unsafe is (value == "true")
    (workspace / MARKER).write_text('{"unsafe":' + value + "}")
    with pytest.raises(ValueError, match="unsafe"):
        load_config(resolve_paths())

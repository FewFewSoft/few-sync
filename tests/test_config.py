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
    assert paths.root == workspace.parent / "few-sync"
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
    assert project and project.host == "user@sync.example.org"
    assert settings.exclude + project.exclude == ("__pycache__/", "*.tmp", "build/")


@pytest.mark.parametrize(
    "source",
    [
        "[]",
        '{"other":1}',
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
        "{}",
        '{"remote":{}}',
        '{"remote":{"host":"-x","path":"/srv"}}',
        '{"remote":{"host":"a;cmd","path":"/srv"}}',
        '{"remote":{"host":"a","path":"relative"}}',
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
    assert resolve_paths().root == workspace.parent / "few-sync"
    for root in (Path("/"), workspace.parent, workspace / "state", workspace.parent / "few-sync"):
        with pytest.raises(ValueError):
            resolve_paths(project=root)
    (workspace.parent / MARKER).write_text(PROJECT)
    with pytest.raises(ValueError):
        resolve_paths(workspace.parent)
    paths = resolve_paths()
    paths.root.mkdir()
    paths.config.parent.symlink_to(workspace, target_is_directory=True)
    with pytest.raises(ValueError):
        resolve_paths()


def test_setup(workspace, monkeypatch):
    monkeypatch.setenv("FEW_SYNC_HOME", str(workspace.parent / "state dir"))
    monkeypatch.setenv("VISUAL", "example-editor")
    paths = resolve_paths()
    for args in ([], ["inspect"]):
        result = subprocess.run(["few-sync", *args], capture_output=True, text=True, check=True)
        assert not paths.root.exists()
        assert str(paths.config) in result.stdout
    command = ["few-sync", "setup", "--non-interactive"]
    subprocess.run(command, check=True)
    assert paths.backups.is_dir()
    assert load_config(paths) == (GlobalConfig(), None)
    assert not (workspace / MARKER).exists()
    source = '{"exclude":["*.tmp"]}'
    paths.config.write_text(source)
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert "example-editor" in result.stdout and "*.tmp" in result.stdout
    assert paths.config.read_text() == source
    paths.config.write_text("{")
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 1 and "config.jsonc" in result.stderr


@pytest.mark.parametrize(("answer", "enabled"), [("", True), ("n", False)])
def test_interactive_setup(workspace, answer, enabled):
    (workspace / MARKER).write_text('{"remote":{"host":"alias","path":"/srv/project"},"exclude":["tmp/"]}')
    result = subprocess.run(
        ["few-sync", "setup"], input="y\n" + answer + "\n", text=True, capture_output=True, check=True
    )
    assert "[Y/n]" in result.stdout and "tmp/" in result.stdout
    assert load_config(resolve_paths())[0].enabled is enabled


def test_setup_repeat_and_editor_hint(workspace, monkeypatch):
    paths = resolve_paths()
    editor = workspace / "editor"
    editor.write_text("#!/bin/sh\ntouch launched\n")
    editor.chmod(0o755)
    monkeypatch.setenv("VISUAL", str(editor))
    monkeypatch.setenv("EDITOR", "fallback")
    command = ["few-sync", "setup", "--non-interactive"]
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
        paths.config.write_text('{"exclude":["*.log"],"backups":{"enabled":false,"retention":3}}')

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
    assert str(workspace) in output
    assert "rsync:" in output and "ssh:" in output
    if args:
        assert "alias:/srv/project" in output and "tmp/" in output
        assert f"retention: {3 if configured else 10}" in output
        assert ("*.log" in output) == configured


@pytest.mark.parametrize("answers", ["", "n\n", "y\n"])
def test_setup_refusal_or_eof(workspace, answers):
    result = subprocess.run(["few-sync", "setup"], input=answers, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert not (workspace.parent / "few-sync").exists()

import io
import json
import subprocess
import sys

import pytest

from few_sync import bootstrap, cli, manifest, transfer


@pytest.fixture(autouse=True)
def isolated_cli(monkeypatch, tmp_path):
    # These unit tests need no installed CLI or distribution metadata.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(sys, "argv", ["few-sync", "pull"])
    monkeypatch.setattr(cli, "resolve_paths", lambda **kwargs: None)


def resolve(monkeypatch, host, path):
    monkeypatch.setattr(bootstrap, "sync", lambda *args, **kwargs: bootstrap.resolve_remote(["ssh", host], path))
    assert cli.main() == 1


HINT = "Hint: Check SSH access to the remote target and verify that the remote parent directory exists."


@pytest.mark.parametrize(
    ("tty", "term", "no_color", "expected"),
    [
        (False, "xterm", "", "plain"),
        (True, "dumb", "", "plain"),
        (True, "xterm", "1", "icon"),
        (True, "xterm", "", "color"),
    ],
)
def test_missing_remote_parent(monkeypatch, capsys, tty, term, no_color, expected):
    monkeypatch.setenv("TERM", term)
    monkeypatch.setenv("NO_COLOR", no_color)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)

    def ssh(command, **kwargs):
        assert command[1] == "ai-worker"
        assert json.loads(kwargs["input"]) == "/home/codex/project"
        return subprocess.CompletedProcess(command, 1, b'{"missing_parent":"/home/codex"}', b"")

    monkeypatch.setattr(transfer.subprocess, "run", ssh)
    resolve(monkeypatch, "ai-worker", "/home/codex/project")
    output = capsys.readouterr()
    assert output.out == ""
    plain = (
        "Error: Remote resolve failed (SSH exit 1)\n\n"
        "Remote target: ai-worker\n"
        "Remote directory: /home/codex\n\n"
        "Hint: Check SSH access to the remote target and verify that the remote parent directory exists.\n"
    )
    if expected == "color":
        assert output.err == (
            "\033[31m❌ Error: Remote resolve failed (SSH exit 1)\033[0m\n\n"
            "\033[90mRemote target:\033[0m ai-worker\n"
            "\033[90mRemote directory:\033[0m /home/codex\n\n"
            f"\033[33m{HINT}\033[0m\n"
        )
    else:
        assert output.err == ("❌ " if expected == "icon" else "") + plain


@pytest.mark.parametrize(
    ("host", "path", "status", "reply", "directory"),
    [
        ("builder", "~/jobs/demo", 255, b"", "~/jobs/demo"),
        ("edge", "work/app", 7, b"invalid", "work/app"),
        ("node", "/srv/tasks/app", 1, b'{"missing_parent":"/srv/tasks"}', "/srv/tasks"),
    ],
)
def test_ssh_diagnostics(monkeypatch, capfdbinary, host, path, status, reply, directory):
    raw = b"ssh: first line \r\n\nPrepare the parent directory first: native \xff\n"
    monkeypatch.setattr(
        transfer.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, status, reply, raw)
    )
    resolve(monkeypatch, host, path)
    output = capfdbinary.readouterr()
    assert output.out == b""
    assert output.err == (
        f"Error: Remote resolve failed (SSH exit {status})\n".encode()
        + raw
        + f"\nRemote target: {host}\nRemote directory: {directory}\n\n{HINT}\n".encode()
    )


@pytest.mark.parametrize("path", ["~/jobs/demo", "jobs/demo"])
def test_remote_home(monkeypatch, tmp_path, capsys, path):
    home = tmp_path / "remote"
    home.mkdir()

    def ssh(command, **kwargs):
        with monkeypatch.context() as remote:
            remote.setenv("HOME", str(home))
            remote.setattr(sys, "argv", ["manifest", "resolve", ""])
            remote.setattr(sys, "stdin", io.StringIO(kwargs["input"].decode()))
            if (home / "jobs").exists():
                manifest.remote()
                output = capsys.readouterr()
                return subprocess.CompletedProcess(command, 0, output.out.encode(), output.err.encode())
            with pytest.raises(SystemExit) as failure:
                manifest.remote()
            assert failure.value.code == 1
            output = capsys.readouterr()
            assert output.err == ""
            assert json.loads(output.out) == {"missing_parent": str(home / "jobs")}
            return subprocess.CompletedProcess(command, 1, output.out.encode(), output.err.encode())

    monkeypatch.setattr(transfer.subprocess, "run", ssh)
    resolve(monkeypatch, "worker", path)
    assert capsys.readouterr().err == (
        "Error: Remote resolve failed (SSH exit 1)\n\n"
        f"Remote target: worker\nRemote directory: {home / 'jobs'}\n\n{HINT}\n"
    )
    (home / "jobs").mkdir()
    assert bootstrap.resolve_remote(["ssh", "worker"], path) == str(home / "jobs/demo")
    assert not (home / "jobs/demo").exists()


def test_local_missing_parent_and_unsafe_link(tmp_path):
    parent = tmp_path / "missing"
    with pytest.raises(manifest.MissingParent) as failure:
        manifest.root_state(parent / "project")
    assert str(failure.value) == f"Prepare the parent directory first: {parent}"
    parent.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="Unsafe project parent"):
        manifest.root_state(parent / "project", remote=True)

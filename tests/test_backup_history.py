import io
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from few_sync import backups, cli, manifest
from few_sync.paths import MARKER, resolve_paths

NOW = datetime(2026, 12, 31, 12, tzinfo=UTC)


def add(store, project, state="complete", *, age=35, push=False, count=1):
    store.mkdir(parents=True, exist_ok=True)
    local = {"host": "local", "path": str(project)}
    remote = {"host": "worker", "path": "/shared"}
    source, dest = (local, remote) if push else (remote, local)
    folder, record = backups.begin(store, source, dest, push, os.getuid() if push else None)
    record["date"] = (NOW - timedelta(seconds=age)).isoformat()
    if push:
        record["stage"] = str(manifest.stage_path(record))
    folder = folder.rename(store / backups.backup_name(record))
    for index in range(count):
        (folder / "files" / str(index)).touch()
    if state != "incomplete":
        record["manifest"] = manifest.inventory(folder / "files")
    backups.write(folder, record, state)
    return folder


@pytest.fixture
def history(tmp_path, monkeypatch, capsys):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(backups, "datetime", Clock)
    monkeypatch.setattr(manifest, "BASE", tmp_path / "stages")
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    project = tmp_path / "alpha"
    child = project / "src"
    child.mkdir(parents=True)
    (project / MARKER).write_text("{}")
    monkeypatch.chdir(child)
    paths = resolve_paths()
    first = add(paths.backups, project)
    second = add(paths.backups, project, "incomplete", age=240, push=True)
    third = add(paths.backups, tmp_path / "beta", "pending", age=86400, count=6)
    capsys.readouterr()
    return paths, (first, second, third)


def invoke(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["few-sync", "backups", *args])
    return cli.main()


@pytest.mark.parametrize("mode", ["plain", "color", "no_color", "dumb", "ascii"])
@pytest.mark.parametrize("args", [[], ["list"], ["--all"], ["list", "--all"]])
def test_list_contract(history, monkeypatch, mode, args):
    _, folders = history

    class Output(io.StringIO):
        encoding = "ascii" if mode == "ascii" else "utf-8"

    out = Output()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(out, "isatty", lambda: mode != "plain")
    if mode == "dumb":
        monkeypatch.setenv("TERM", "dumb")
    if mode == "no_color":
        monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("PAGER", "pager --test")
    paged = []

    def pager(command, **kwargs):
        assert command == ["pager", "--test"]
        paged.append(kwargs["input"])

    monkeypatch.setattr(subprocess, "run", pager)
    assert invoke(monkeypatch, *args) == 0
    icons = mode in ("color", "no_color")
    states = ["✅", "❌", "⏳"] if icons else ["complete", "incomplete", "pending"]
    names = ["alpha  ", "alpha  ", "beta  "] if "--all" in args else ["", ""]
    counts = ["1 file", "—" if icons else "unknown files", "6 files"]
    rows = []
    for index, name in enumerate(names):
        direction = ["PULL", "PUSH", "PULL"][index]
        path = str(folders[index])
        if mode == "color":
            direction = f"\033[36m{direction}\033[0m"
            path = f"\033[90m{path}\033[0m"
        age = ["35 sec ago", "4 min ago", "1 day ago"][index]
        rows.append(f"{direction}  {states[index]}  {age}  {name}{counts[index]}\n  {path}\n")
    expected = "".join(rows)
    if mode in ("plain", "dumb"):
        assert not paged and out.getvalue() == expected
    else:
        assert paged == [expected] and out.getvalue() == ""


def test_selectors_and_catalog(history, monkeypatch, capsys, tmp_path):
    paths, folders = history
    assert invoke(monkeypatch) == 0
    scoped = capsys.readouterr().out
    for selector in ("alpha", "..", str(paths.project)):
        assert invoke(monkeypatch, "--project", selector) == 0
        assert capsys.readouterr().out == scoped
    other = tmp_path / "archive/alpha"
    add(paths.backups, other)
    assert invoke(monkeypatch, "clean", "--project", "alpha") == 1
    error = capsys.readouterr().err
    assert "Ambiguous" in error and str(paths.project) in error and str(other) in error
    assert invoke(monkeypatch, "--all") == 0
    output = capsys.readouterr().out
    assert str(other) in output and str(paths.project) in output
    monkeypatch.chdir(tmp_path)
    for args in ([], ["clean"], ["clean", "--transient"]):
        assert invoke(monkeypatch, *args) == 1
        assert "No project configuration found" in capsys.readouterr().err
    assert invoke(monkeypatch, "projects") == 0
    assert capsys.readouterr().out == (
        f"alpha  35 seconds ago  2 backups\n  {paths.project}\n"
        f"alpha  35 seconds ago  1 backup\n  {other}\n"
        f"beta  1 day ago  1 backup\n  {tmp_path / 'beta'}\n"
    )
    assert invoke(monkeypatch, "list", "--project", "beta") == 0
    assert str(folders[2]) in capsys.readouterr().out


def test_backup_help(monkeypatch, capsys):
    with pytest.raises(SystemExit) as result:
        invoke(monkeypatch, "-h")
    assert result.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    for phrase in (
        "Manage local recovery backups.",
        "projects List projects with backups",
        "list List backups (default)",
        "clean Clean backups after confirmation",
        "--project NAME_OR_PATH Select a specific project",
        "backups defaults to list.",
        "List and clean default to the current project.",
        "Outside a project, --all or --project is required.",
        "Place selectors after list or clean, or directly after backups for implicit list.",
        "Transient cleanup requires the current project.",
    ):
        assert phrase in help_text
    for args in (("--all", "list"), ("--project", "alpha", "clean"), ("projects", "--all")):
        with pytest.raises(SystemExit) as result:
            invoke(monkeypatch, *args)
        assert result.value.code == 2


def test_empty_context(history, monkeypatch, capsys, tmp_path):
    project = tmp_path / "empty"
    project.mkdir()
    (project / MARKER).write_text("{}")
    monkeypatch.chdir(project)
    assert invoke(monkeypatch) == 0
    assert capsys.readouterr().out == "No backups found for empty.\n"
    assert invoke(monkeypatch, "--project", "empty") == 1
    assert "No backups found for project 'empty'." in capsys.readouterr().err
    other = tmp_path / "archive/alpha"
    other.mkdir(parents=True)
    (other / MARKER).write_text("{}")
    monkeypatch.chdir(other)
    assert invoke(monkeypatch) == 0
    assert capsys.readouterr().out == f"No backups found for alpha.\n  {other}\n"


def test_catalog_color_and_order(history, monkeypatch, tmp_path):
    paths, _ = history
    newest = tmp_path / "zeta"
    add(paths.backups, newest, age=1)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    paged = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: paged.append(kwargs["input"]))
    assert invoke(monkeypatch, "projects") == 0
    assert paged == [
        f"\033[34mzeta\033[0m  1 second ago  1 backup\n  \033[90m{newest}\033[0m\n"
        f"\033[34malpha\033[0m  35 seconds ago  2 backups\n  \033[90m{paths.project}\033[0m\n"
        f"\033[34mbeta\033[0m  1 day ago  1 backup\n  \033[90m{tmp_path / 'beta'}\033[0m\n"
    ]


def test_pager_fallback(history, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("PAGER", "absent")
    attempts = []

    def fail(command, **kwargs):
        attempts.append(command[0])
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", fail)
    assert invoke(monkeypatch, "projects") == 0
    assert attempts == ["absent", "less"] and "2 backups" in capsys.readouterr().out
    assert invoke(monkeypatch, "clean", "--dry-run") == 0
    assert attempts == ["absent", "less"]


@pytest.mark.parametrize(
    "flags",
    [
        ["--keep", "-1"],
        ["--keep", "x"],
        ["--keep", "0", "--transient"],
        ["--transient", "--all"],
        ["--transient", "--project", "alpha"],
    ],
)
def test_invalid_clean(monkeypatch, flags):
    with pytest.raises(SystemExit) as error:
        invoke(monkeypatch, "clean", *flags)
    assert error.value.code == 2


@pytest.mark.parametrize("answer", ["", "n", EOFError, KeyboardInterrupt])
def test_refusal(history, monkeypatch, answer):
    paths, _ = history
    before = manifest.inventory(paths.backups)

    def refuse(prompt):
        assert "1 backup" in prompt and "all projects" in prompt and prompt.endswith("[y/N] ")
        if isinstance(answer, str):
            return answer
        raise answer

    monkeypatch.setattr("builtins.input", refuse)
    assert invoke(monkeypatch, "clean", "--all") == (130 if answer is KeyboardInterrupt else 1)
    assert manifest.inventory(paths.backups) == before


@pytest.mark.parametrize("global_scope", [True, False])
def test_clean_interaction(history, monkeypatch, capsys, tmp_path, global_scope):
    paths, _ = history
    for index in range(9):
        add(paths.backups, paths.project, age=index)
    for index in range(10):
        add(paths.backups, tmp_path / "beta", age=index)
    capsys.readouterr()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")
    if global_scope:
        args = ["--all"]
        prompt = "Remove 20 backups for all projects? "
    else:
        args = ["--project", "alpha"]
        monkeypatch.delenv("NO_COLOR")
        prompt = f"Remove 10 backups for alpha?\n  \033[90m{paths.project}\033[0m\n"
    prompts = []
    monkeypatch.setattr("builtins.input", lambda text: prompts.append(text) or "y")
    assert invoke(monkeypatch, "clean", *args) == 0
    assert prompts == [prompt + "Deletion is irreversible. Continue? [y/N] "]
    expected = "✅ Removed 20 backups.\n" if global_scope else "\033[32m✅ Removed 10 backups.\033[0m\n"
    assert capsys.readouterr().err == expected


def test_default_keep(history, monkeypatch, capsys):
    paths, (first, incomplete, pending) = history
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    assert invoke(monkeypatch, "clean", "--dry-run") == 0
    assert capsys.readouterr().err == f"Would remove: {first}\nWould remove 1 backup.\n"
    assert first.exists()

    def approve(prompt):
        assert prompt == f"Remove 1 backup for alpha?\n  {paths.project}\nDeletion is irreversible. Continue? [y/N] "
        return "y"

    monkeypatch.setattr("builtins.input", approve)
    assert invoke(monkeypatch, "clean") == 0
    assert capsys.readouterr().err == "Removed 1 backup.\n"
    assert not first.exists() and incomplete.exists() and pending.exists()
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    assert invoke(monkeypatch, "clean") == 0
    assert invoke(monkeypatch) == 0
    assert str(incomplete) in capsys.readouterr().out
    assert invoke(monkeypatch, "list", "--project", "beta") == 0
    assert str(pending) in capsys.readouterr().out


def test_shared_destination(history, monkeypatch, tmp_path):
    paths, _ = history
    old = add(paths.backups, paths.project, push=True, age=100)
    new = add(paths.backups, tmp_path / "beta", push=True, age=1)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    assert invoke(monkeypatch, "clean", "--keep", "1") == 0
    assert not old.exists() and new.exists()


@pytest.mark.parametrize("change", ["new", "replace", "settings", "marker"])
def test_stale_approval(history, monkeypatch, change):
    paths, (first, _, _) = history

    def change_after_preview(prompt):
        if change == "new":
            add(paths.backups, paths.project)
        elif change == "replace":
            (first / "files/0").unlink()
            (first / "files/0").touch()
        elif change == "settings":
            paths.config.parent.mkdir()
            paths.config.write_text('{"remote":{"host":"worker"}}')
        else:
            paths.marker.unlink()
        return "y"

    monkeypatch.setattr("builtins.input", change_after_preview)
    assert invoke(monkeypatch, "clean") == 1
    assert first.exists() and backups.read(first)["state"] == "complete"


def test_empty_list(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    assert invoke(monkeypatch, "--all") == 0
    assert capsys.readouterr().out == "No backups found for any project.\n"
    assert invoke(monkeypatch, "projects") == 0
    assert capsys.readouterr().out == "No projects with backups.\n"
    assert not resolve_paths().backups.exists()


@pytest.fixture
def transient(history, monkeypatch, tmp_path):
    from few_sync import bootstrap, transfer

    paths, folders = history
    paths.config.parent.mkdir()
    paths.config.write_text('{"remote":{"host":"worker","root":"/tmp"}}')
    monkeypatch.setattr(transfer, "connection", lambda host, settings: [host])
    monkeypatch.setattr(bootstrap, "resolve_remote", lambda ssh, value: str(tmp_path / "remote"))

    def command(ssh, resolved, action, approved):
        assert ssh == ["worker"] and action in ("preview", "clean")
        output = io.StringIO()
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", output)
            manifest.clean(Path(resolved), approved)
        return output.getvalue().encode()

    monkeypatch.setattr(transfer, "stage_command", command)
    return paths, folders


def idle_stage(folder):
    record = backups.read(folder)
    stage = Path(record["stage"])
    manifest.user_space(create=True)
    stage.mkdir(mode=0o700)
    (stage / "files").mkdir(mode=0o700)
    (stage / "files/data").touch()
    stat = stage.stat()
    manifest.write_marker(
        stage,
        {
            **record,
            "identity": [stat.st_dev, stat.st_ino],
            "state": "idle",
            "manifest": manifest.inventory(stage / "files"),
        },
    )
    return stage


def test_transient_local_safety(transient, monkeypatch, tmp_path, capsys):
    paths, (first, incomplete, pending) = transient
    other = add(paths.backups, tmp_path / "beta", "incomplete")
    unsafe = [add(paths.backups, paths.project, "incomplete") for _ in range(5)]
    (unsafe[0] / "extra").touch()
    (unsafe[1] / "files/link").symlink_to(tmp_path)
    (unsafe[2] / "metadata.json").write_text("{}")
    (unsafe[3] / "files/0").unlink()
    (tmp_path / "outside").touch()
    os.link(tmp_path / "outside", unsafe[3] / "files/0")
    os.mkfifo(unsafe[4] / "files/fifo")
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert invoke(monkeypatch, "clean", "--transient") == 0
    assert not incomplete.exists() and backups.read(first)["state"] == "complete"
    assert all(path.exists() for path in [first, pending, other, *unsafe])
    assert "Removed 1 incomplete backup and 0 remote stages." in capsys.readouterr().err
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    assert invoke(monkeypatch, "clean", "--transient") == 0
    assert "Removed 0 incomplete backups and 0 remote stages." in capsys.readouterr().err
    assert not manifest.BASE.exists()


def test_mount_boundary(transient, monkeypatch, capsys):
    _, (_, folder, _) = transient
    original = manifest.mount_id

    def mount(fd):
        return "other" if os.fstat(fd).st_ino == (folder / "files").stat().st_ino else original(fd)

    monkeypatch.setattr(manifest, "mount_id", mount)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    assert invoke(monkeypatch, "clean", "--transient") == 0
    assert folder.exists() and "Filesystem boundary" in capsys.readouterr().err


def test_transient_busy(transient, monkeypatch, capsys):
    paths, (_, folder, _) = transient
    stage = idle_stage(folder)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    with backups.lock(paths.backups, {"host": "worker", "path": "/shared"}):
        assert invoke(monkeypatch, "clean", "--transient") == 1
    assert "busy" in capsys.readouterr().err and folder.exists() and stage.exists()


@pytest.mark.parametrize("change", ["new", "changed", "locked", "replaced"])
def test_remote_approval(transient, monkeypatch, capsys, tmp_path, change):
    paths, (_, folder, _) = transient
    stage = idle_stage(folder)
    other = add(paths.backups, tmp_path / "beta", "incomplete", push=True)
    lock = manifest.stage_lock(stage)
    capsys.readouterr()

    def approve(prompt):
        assert prompt == (
            "Remove 1 incomplete backup and 1 remote stage?\n"
            f"Local project: {paths.project}\n"
            "Remote stages for the SSH user on worker across all remote projects.\n"
            "Deletion is irreversible. Recoverable or unretrieved files may be lost. Continue? [y/N] "
        )
        if change == "new":
            idle_stage(other)
        elif change == "changed":
            (stage / "files/data").write_text("new")
        elif change == "replaced":
            (stage / "files/data").unlink()
            (stage / "files/data").touch()
        else:
            lock.__enter__()
        return "y"

    monkeypatch.setattr("builtins.input", approve)
    try:
        assert invoke(monkeypatch, "clean", "--transient") == (0 if change == "new" else 1)
    finally:
        if change == "locked":
            lock.__exit__(None, None, None)
    if change == "new":
        assert not stage.exists() and not folder.exists()
        assert Path(backups.read(other)["stage"]).exists()
        assert capsys.readouterr().err == "Removed 1 incomplete backup and 1 remote stage.\n"
    else:
        assert stage.exists() and folder.exists()
        assert str(stage) in capsys.readouterr().out


def test_partial_stage_failure(transient, monkeypatch, capsys, tmp_path):
    paths, (_, folder, _) = transient
    other = add(paths.backups, tmp_path / "beta", "incomplete", push=True)
    first, second = sorted([idle_stage(folder), idle_stage(other)])
    original = manifest.cleanup_tree

    def failure(path, **kwargs):
        if path == second and kwargs.get("delete"):
            raise OSError("permission denied")
        return original(path, **kwargs)

    monkeypatch.setattr(manifest, "cleanup_tree", failure)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert invoke(monkeypatch, "clean", "--transient") == 1
    report = capsys.readouterr()
    assert str(second) in report.out and "permission denied" in report.out
    assert "Removed 0 incomplete backups and 1 remote stage." in report.err
    assert not first.exists() and second.exists() and folder.exists()


def test_transient_dry_run_and_refusal(transient, monkeypatch, capsys):
    paths, (_, folder, _) = transient
    stage = idle_stage(folder)
    before = manifest.inventory(paths.backups), manifest.inventory(manifest.BASE)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    assert invoke(monkeypatch, "clean", "--transient", "--dry-run") == 0
    report = capsys.readouterr()
    assert f"Would remove: {stage}" in report.out and f"Would remove: {folder}" in report.err
    assert "Would remove 1 incomplete backup and 1 remote stage." in report.err
    assert "Remote host:" not in report.err
    for answer in ("", "no"):
        monkeypatch.setattr("builtins.input", lambda prompt, answer=answer: answer)
        assert invoke(monkeypatch, "clean", "--transient") == 1
        assert (manifest.inventory(paths.backups), manifest.inventory(manifest.BASE)) == before


def test_local_failure_after_remote(transient, monkeypatch, capsys):
    _, (_, folder, _) = transient
    stage = idle_stage(folder)
    original = manifest.cleanup_tree

    def failure(path, **kwargs):
        if path == folder and kwargs.get("delete"):
            raise OSError("permission denied")
        return original(path, **kwargs)

    monkeypatch.setattr(manifest, "cleanup_tree", failure)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert invoke(monkeypatch, "clean", "--transient") == 1
    error = capsys.readouterr().err
    assert str(folder) in error and "Removed 0 incomplete backups and 1 remote stage." in error
    assert folder.exists() and not stage.exists()


def test_remote_only_without_store(transient, monkeypatch, capsys):
    paths, (_, folder, _) = transient
    stage = idle_stage(folder)
    paths.backups.rename(paths.root / "archive")
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert invoke(monkeypatch, "clean", "--transient") == 0
    assert "Removed 0 incomplete backups and 1 remote stage." in capsys.readouterr().err
    assert not paths.backups.exists() and not stage.exists()

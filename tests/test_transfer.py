import json
import os
import shutil
import socket
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from few_sync import backups, cli, manifest, transfer


@pytest.fixture
def trees(tmp_path, monkeypatch, standard):
    base = tmp_path / "snapshots"
    monkeypatch.setattr(manifest, "BASE", base)
    launcher = tmp_path / "bin/few-sync"
    launcher.parent.mkdir(mode=0o700)
    interpreter = (standard[1] / "few-sync").read_text().splitlines()[0]
    launcher.write_text(
        f"{interpreter}\nfrom few_sync import manifest, cli\n"
        f"manifest.BASE = manifest.Path({str(base)!r})\nraise SystemExit(cli.main())\n"
    )
    launcher.chmod(0o700)
    monkeypatch.setenv("PATH", f"{launcher.parent}:{os.environ['PATH']}")
    local = tmp_path / "local ; $(touch injected)"
    remote = tmp_path / "remote"
    local.mkdir(mode=0o700)
    remote.mkdir(mode=0o700)
    monkeypatch.chdir(local)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config = tmp_path / "home/.config/few-sync/conf/config.jsonc"
    config.parent.mkdir(parents=True)
    ssh = tmp_path / 'mock "ssh" ; false'
    ssh.write_text("""#!/bin/sh
while [ "$1" = -o ]; do shift 2; done
if [ "$1" = -- ]; then shift; fi
if [ "$1" = -l ]; then shift 2; fi
case "$1" in alias|user@alias) ;; *) exit 99 ;; esac
shift
exec /bin/sh -c "$*"
""")
    ssh.chmod(0o700)
    config.write_text(
        json.dumps(
            {"remote": {"host": "user@alias"}, "ssh": str(ssh), "exclude": ["*.tmp"], "backups": {"enabled": False}}
        )
    )
    (local / ".few-sync.jsonc").write_text(
        json.dumps({"remote": {"host": "user@alias", "path": str(remote)}, "exclude": ["build/"]})
    )
    return local, remote, config


def older_copy(folder, state="complete"):
    record = backups.read(folder)
    record.update(id=uuid.uuid4().hex, date="2020-01-01T00:00:00+00:00")
    if "stage" in record:
        record["stage"] = str(manifest.stage_path(record))
    copy = folder.parent / backups.backup_name(record)
    shutil.copytree(folder, copy)
    backups.write(copy, record, state)
    return copy


def run(*args):
    return subprocess.run(["few-sync", *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_unsafe_remote_root(enabled, direction):
    local, remote, store = enabled
    ssh = Path(json.loads((store.parent.parent / "conf/config.jsonc").read_text())["ssh"])
    ssh.write_text(ssh.read_text().replace("exec /bin/sh", f'export HOME="{remote}"\nexec /bin/sh'))
    (local / ".few-sync.jsonc").write_text(json.dumps({"remote": {"host": "alias", "path": str(remote)}}))
    for flags in (["--dry-run"], []):
        result = run(direction, *flags)
        assert result.returncode != 0
        assert not list(local.parent.glob(".few-sync-*"))
        assert (store.parent.parent / "conf/config.jsonc").is_file()


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_excluded_ancestor_with_backups(enabled, direction):
    local, remote, store = enabled
    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "folder").write_text("replacement")
    (dest / "folder").mkdir()
    protected = dest / "folder/keep.tmp"
    protected.write_text("keep")
    result = run(direction, "--force")
    assert result.returncode != 0
    assert protected.read_text() == "keep"
    (folder,) = store.glob("[0-9a-f]*")
    assert json.loads((folder / "metadata.json").read_text())["state"] == "incomplete"


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.skipif(not shutil.which("rsync"), reason="rsync unavailable")
def test_transfer(trees, direction):
    local, remote, _ = trees
    source, dest = (local, remote) if direction == "push" else (remote, local)
    for tree in (source, dest):
        (tree / "nested").mkdir()
        (tree / "nested/.ssh").mkdir()
        for name in ("nested/.git", "nested/.ssh/key", "nested/.few-sync.jsonc", "a.tmp"):
            (tree / name).write_text(str(tree))
    (dest / "build").mkdir()
    (dest / "build/old").touch()
    (dest / "only").touch()
    (dest / "newer").write_text("newer")
    (source / "newer").write_text("old")
    os.utime(source / "newer", (100, 100))
    (source / "link").symlink_to("../outside")
    (source / "file").write_text("data")
    (dest / "file").mkdir()
    preview = run(direction, "--dry-run")
    assert preview.returncode == 0, preview.stderr
    assert "deleting" in preview.stdout
    assert (dest / "only").exists() and (dest / "file").is_dir()
    assert "timestamps" not in preview.stderr
    result = run(direction)
    assert result.returncode == 0, result.stderr
    assert "Destination lock applies" not in result.stderr and "timestamps" not in result.stderr
    assert not (dest / "only").exists()
    assert (dest / "newer").read_text() == "newer"
    assert (dest / "file").read_text() == "data"
    assert (dest / "link").readlink() == Path("../outside")
    assert run(direction, "--force").returncode == 0
    assert (dest / "newer").read_text() == "old"
    assert not (dest / "only").exists()
    assert (dest / "build/old").exists()
    assert (dest / "nested/.ssh/key").read_text() == str(source)
    for name in ("nested/.git", "nested/.few-sync.jsonc", "a.tmp"):
        assert (dest / name).read_text() == str(dest)
    assert not (local / "injected").exists()


def test_fail_closed(enabled, monkeypatch):
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])

    def unavailable(directory):
        raise OSError("Backup storage unavailable")

    monkeypatch.setattr(backups, "probe_storage", unavailable)
    monkeypatch.setattr("few_sync.transfer.run", lambda *a, **kw: pytest.fail("unexpected transfer"))
    assert cli.main() == 1
    (folder,) = enabled[2].glob("[0-9a-f]*")
    assert json.loads((folder / "metadata.json").read_text())["state"] == "incomplete"


def test_preflight(trees):
    local, remote, _ = trees
    remote.rmdir()
    assert run("push").returncode != 0
    assert not remote.exists()
    (local / ".few-sync.jsonc").write_text('{"remote":{"host":"-bad","path":"/tmp/x"}}')
    assert "Unsafe remote.host" in run("push").stderr


def test_interruption(trees, monkeypatch):
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", interrupt)
    assert cli.main() == 130


@pytest.mark.parametrize("path", ["/srv/../data", "/srv/x;touch", "/srv/$(id)", "/srv/.git"])
def test_unsafe_remote(trees, path, monkeypatch):
    local, _, _ = trees
    (local / ".few-sync.jsonc").write_text(json.dumps({"remote": {"host": "alias", "path": path}}))
    monkeypatch.setattr("sys.argv", ["few-sync", "push"])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    assert cli.main() == 1


def test_rsync_error(trees):
    local, _, config = trees
    failed = local.parent / "failed"
    failed.write_text("#!/bin/sh\nexit 23\n")
    failed.chmod(0o700)
    config.write_text(
        json.dumps(
            {
                "remote": {"host": "alias"},
                "backups": {"enabled": False},
                "ssh": str(local.parent / 'mock "ssh" ; false'),
                "rsync": str(failed),
            }
        )
    )
    assert run("push").returncode == 23


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.skipif(not shutil.which("rsync"), reason="rsync unavailable")
def test_backup_enabled_preview(trees, direction):
    local, remote, config = trees
    settings = json.loads(config.read_text())
    del settings["backups"]
    config.write_text(json.dumps(settings))
    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "new").touch()
    (dest / "only").touch()
    (source / "changed").write_text("old")
    (dest / "changed").write_text("newer")
    os.utime(source / "changed", (100, 100))

    def snapshot():
        return {
            path: (path.lstat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in local.parent.rglob("*")
        }

    before = snapshot()
    preview = run(direction, "--dry-run")
    assert preview.returncode == 0, preview.stderr
    assert "+++++++ new" in preview.stdout and "*deleting" in preview.stdout
    assert "changed" not in preview.stdout
    forced = run(direction, "--dry-run", "--force")
    assert forced.returncode == 0, forced.stderr
    assert "changed" in forced.stdout and "deleting" in forced.stdout
    assert snapshot() == before
    result = run(direction, "--force")
    assert result.returncode == 0, result.stderr
    (folder,) = (local.parent / "home/.config/few-sync/data/backups").glob("[0-9a-f]*")
    assert (folder / "files/changed").read_text() == "newer"
    assert (folder / "files/only").exists()
    assert json.loads((folder / "metadata.json").read_text())["state"] == "complete"


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.skipif(not shutil.which("rsync"), reason="rsync unavailable")
def test_protected_type_conflicts(trees, direction):
    local, remote, _ = trees
    source, dest = (local, remote) if direction == "push" else (remote, local)
    for name in (".git", ".few-sync.jsonc", "private.tmp"):
        (source / "folder").write_text("replacement")
        folder = dest / "folder"
        folder.mkdir()
        protected = folder / name
        protected.write_text("keep")
        result = run(direction, "--force")
        assert result.returncode != 0
        assert protected.read_text() == "keep"
        protected.unlink()
        folder.rmdir()


@pytest.mark.parametrize("pattern", ["!", "-! *", "P,rs .git", ": merge", "a/../b", "x\n!"])
def test_unsafe_exclusions(trees, pattern):
    _, _, config = trees
    config.write_text(json.dumps({"remote": {"host": "alias"}, "exclude": [pattern]}))
    result = run("inspect")
    assert result.returncode == 1
    assert "exclude pattern" in result.stderr


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.skipif(not shutil.which("rsync"), reason="rsync unavailable")
def test_protected_symlinks_and_directories(trees, direction):
    local, remote, _ = trees
    source, dest = (local, remote) if direction == "push" else (remote, local)
    outside = local.parent / "outside"
    outside.mkdir()
    for name in (".git", ".few-sync.jsonc"):
        path = Path("nested") / name
        (source / path).mkdir(parents=True)
        (source / path / "secret").touch()
        (dest / path).parent.mkdir(exist_ok=True)
        (dest / path).symlink_to(outside, target_is_directory=True)
        (source / "other" / path).mkdir(parents=True)
        (source / "other" / path / "secret").touch()
    result = run(direction, "--force")
    assert result.returncode == 0, result.stderr
    assert not list(outside.iterdir())
    for name in (".git", ".few-sync.jsonc"):
        assert (dest / "nested" / name).readlink() == outside
        assert not (dest / "other/nested" / name).exists()


@pytest.fixture
def enabled(trees):
    local, remote, config = trees
    settings = json.loads(config.read_text())
    settings["backups"] = {"enabled": True, "retention": 1}
    config.write_text(json.dumps(settings))
    return local, remote, local.parent / "home/.config/few-sync/data/backups"


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_backup_types(enabled, direction):
    local, remote, store = enabled
    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "file").mkdir()
    (source / "file/new").touch()
    (dest / "file").write_text("previous")
    (source / "link").write_text("new")
    (dest / "link").symlink_to("../outside")
    (source / "directory").mkdir()
    (source / "directory/new").touch()
    (dest / "directory").symlink_to("../outside")
    (dest / "replaced").mkdir()
    (dest / "replaced/old").write_text("before")
    (source / "replaced").write_text("after")
    (dest / "nested").mkdir()
    (dest / "nested/old").write_text("deleted")
    result = run(direction, "--force")
    assert result.returncode == 0, result.stderr
    (folder,) = store.glob("[0-9a-f]*")
    record = backups.read(folder)
    stamp = datetime.fromisoformat(record["date"]).strftime("%Y%m%d-%H%M%S")
    assert folder.name == f"{stamp}-local-----touch-injected-{direction}-{record['id'][:8]}"
    assert record["version"] == 2 and uuid.UUID(record["id"]).version == 4
    assert str(folder) in run("backups", "list").stdout
    assert (folder / "files/file").read_text() == "previous"
    assert (folder / "files/link").readlink() == Path("../outside")
    assert (folder / "files/directory").readlink() == Path("../outside")
    assert (dest / "directory/new").is_file()
    assert not (local.parent / "outside").exists()
    assert (folder / "files/nested/old").read_text() == "deleted"
    assert (folder / "files/replaced/old").read_text() == "before"
    assert run(direction, "--force").returncode == 0
    assert list(store.glob("[0-9a-f]*")) == [folder]


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("._-Été /X", "X"),
        (".._A.b_C-É !Z._", "A.b_C----Z"),
        (".._💫-..", "project"),
        ("a" * 63 + ".b", "a" * 63),
        ("b" * 70, "b" * 64),
    ],
)
def test_backup_slug(name, slug):
    record = {
        "source": {"path": "/local/" + name},
        "direction": "push",
        "date": "2026-12-25T12:05:30.123456+00:00",
        "id": "a3f812c9000040008000000000000000",
    }
    assert backups.backup_name(record) == f"20261225-120530-{slug}-push-a3f812c9"


def test_backup_collision_before_transfer(enabled, monkeypatch):
    local, remote, store = enabled
    (local / "a").write_text("new")
    (remote / "a").write_text("old")
    store.mkdir(parents=True)
    source = {"host": "local", "path": str(local)}
    destination = {"host": "user@alias", "path": str(remote)}
    folder, record = backups.begin(store, source, destination, True, os.getuid())
    (folder / "files/a").write_text("preserved")
    metadata = (folder / "metadata.json").read_bytes()
    collision = uuid.UUID(record["id"][:8] + "000040008000000000000000")
    monkeypatch.setattr(backups.uuid, "uuid4", lambda: collision)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(record["date"])

    monkeypatch.setattr(backups, "datetime", Clock)
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
    assert cli.main() == 1
    assert (remote / "a").read_text() == "old"
    assert (folder / "files/a").read_text() == "preserved"
    assert (folder / "metadata.json").read_bytes() == metadata
    assert not list(remote.parent.glob(".few-sync-*"))


def test_backup_integrity_and_retention(enabled):
    local, remote, store = enabled
    store.mkdir(parents=True)
    destination = {"host": "alias", "path": str(remote)}
    folders = []
    for slug, fraction, prefix in [("z", "100", "f"), ("y", "200", "a"), ("a", "200", "b")]:
        source = {"host": "local", "path": str(local.parent / slug)}
        folder, record = backups.begin(store, source, destination, True, os.getuid())
        record["date"] = f"2026-12-25T12:05:30.{fraction}000+00:00"
        record["id"] = prefix * 8 + record["id"][8:]
        record["stage"] = str(manifest.stage_path(record))
        folder = folder.rename(store / backups.backup_name(record))
        (folder / "files/a").touch()
        record["manifest"] = manifest.inventory(folder / "files")
        backups.write(folder, record, "complete")
        folders.append(folder)

    invalid = []
    for changes in [
        {"version": 1},
        {"id": record["id"].upper()},
        {"id": record["id"][:12] + "1" + record["id"][13:]},
        {"id": record["id"][:16] + "0" + record["id"][17:]},
        {"stage": str(remote.parent / f".few-sync-{record['id'][:8]}")},
        {"date": "2026-12-25T12:05:31+00:00"},
        {"source": {"host": "local", "path": str(local)}},
    ]:
        backups.write(folder, {**record, **changes}, "complete")
        with pytest.raises(ValueError):
            backups.read(folder)
    backups.write(folder, record, "complete")
    for name in (folder.name.replace("-push-", "-pull-"), folder.name + "-extra", record["id"]):
        copy = store / name
        shutil.copytree(folder, copy)
        if name == record["id"]:
            backups.write(copy, {**record, "version": 1}, "complete")
        invalid.append(copy)
    result = assisted("backups", "clean", "--all", "--keep", "1", answers="y\n")
    assert result.returncode == 0
    assert all(str(path) in result.stderr and path.exists() for path in invalid)
    assert all(not path.exists() for path in folders[:2])
    assert folders[2].exists()


def test_rotation_and_clean(enabled):
    local, remote, store = enabled
    (local / "a").write_text("one")
    for value in ("second", "three"):
        (remote / "a").write_text(value)
        assert run("pull", "--force").returncode == 0
    (first,) = store.glob("[0-9a-f]*")
    assert (first / "files/a").read_text() == "second"
    (remote / "a").write_text("four")
    assert run("pull", "--force").returncode == 0
    assert not first.exists()
    (latest,) = store.glob("[0-9a-f]*")
    assert "complete" in run("backups", "list").stdout
    for name in ("incomplete", "complete", "pending"):
        copy = older_copy(latest, name)
        if name == "complete":
            old = copy
    outside = local / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    (store / ("a" * 32)).symlink_to(outside)
    assert "Would remove" in run("backups", "clean", "--dry-run").stderr
    assert old.exists()
    assert assisted("backups", "clean", "--keep", "1", answers="y\n").returncode == 0
    assert not old.exists() and latest.exists()
    assert (outside / "keep").exists()
    assert len(list(store.glob("[0-9a-f]*"))) == 4


def test_lock(enabled):
    from few_sync.backups import lock

    local, _, store = enabled
    store.mkdir(parents=True)
    folder, record = backups.begin(
        store, {"host": "alias", "path": "/remote"}, {"host": "local", "path": str(local)}, False
    )
    (folder / "files/a").touch()
    record["manifest"] = manifest.inventory(folder / "files")
    backups.write(folder, record, "complete")
    with lock(store, {"host": "local", "path": str(local)}):
        assert "busy" in run("pull").stderr
        assert "busy" in assisted("backups", "clean", answers="y\n").stderr


@pytest.mark.parametrize("failure, status", [(KeyboardInterrupt, 130), (ValueError, 1)])
def test_stage_creation_failure(enabled, monkeypatch, capsys, failure, status):
    local, remote, store = enabled
    (local / "a").write_text("new")
    (remote / "a").write_text("old")
    original = transfer.stage_command

    def fail(ssh, stage, action, *args, **kwargs):
        if action == "create":
            raise failure("create failed")
        return original(ssh, stage, action, *args, **kwargs)

    monkeypatch.setattr(transfer, "stage_command", fail)
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
    assert cli.main() == status
    (folder,) = store.glob("[0-9a-f]*")
    record = json.loads((folder / "metadata.json").read_text())
    assert record["state"] == "incomplete"
    assert f"user@alias:{record['stage']}" in capsys.readouterr().err
    assert (remote / "a").read_text() == "old"


@pytest.mark.parametrize("failure", ["corrupt", "interrupt", "error"])
def test_preservation(enabled, monkeypatch, failure, capsys):
    from few_sync import transfer

    local, remote, store = enabled
    (local / "a").write_text("new")
    (remote / "a").write_text("original")
    original = transfer.run

    def fail(command):
        status = original(command)
        if "--fsync" in command:
            if failure == "interrupt":
                raise KeyboardInterrupt
            if failure == "error":
                return 23
            (Path(command[-1]) / "a").write_text("corrupt")
        return status

    monkeypatch.setattr(transfer, "run", fail)
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
    assert cli.main() == {"interrupt": 130, "error": 23, "corrupt": 1}[failure]
    (folder,) = store.glob("[0-9a-f]*")
    record = json.loads((folder / "metadata.json").read_text())
    assert record["state"] == "incomplete"
    stage = Path(record["stage"])
    assert stage == manifest.BASE / str(os.getuid()) / folder.name
    assert f"user@alias:{stage} for files to recover" in capsys.readouterr().err
    assert (stage / "files/a").read_text() == "original"
    shutil.rmtree(stage)


def test_pending_manifest_failure(enabled, monkeypatch):
    local, remote, store = enabled
    (local / "a").write_text("new")
    (remote / "a").write_text("original")
    write = backups.write

    def fail(folder, record, state):
        if state == "pending" and "manifest" in record:
            raise OSError("No space left")
        write(folder, record, state)

    monkeypatch.setattr(backups, "write", fail)
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
    assert cli.main() == 1
    (folder,) = store.glob("[0-9a-f]*")
    record = json.loads((folder / "metadata.json").read_text())
    assert record["state"] == "incomplete"
    assert (Path(record["stage"]) / "files/a").read_text() == "original"
    assert (folder / "files/a").read_text() == "original"


def test_cleanup_rejects_changed_backups(enabled):
    local, remote, store = enabled
    (local / "a").write_text("first")
    (remote / "a").write_text("second")
    assert run("pull", "--force").returncode == 0
    (folder,) = store.glob("[0-9a-f]*")
    for mode in ("unknown", "changed", "symlink"):
        copy = older_copy(folder)
        metadata = copy / "metadata.json"
        record = json.loads(metadata.read_text())
        if mode == "unknown":
            record["extra"] = True
        elif mode == "changed":
            (copy / "files/a").write_text("altered")
        else:
            shutil.rmtree(copy / "files")
            (copy / "files").symlink_to(local)
        metadata.write_text(json.dumps(record))
    assert assisted("backups", "clean", answers="y\n").returncode == 0
    assert not folder.exists()
    assert len(list(store.glob("[0-9a-f]*"))) == 3
    assert (local / "a").read_text() == "second"


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("interrupted", [True, False])
def test_transfer_failure_preserves_backup(enabled, monkeypatch, direction, interrupted):
    from few_sync import transfer

    local, remote, store = enabled
    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "a").write_text("replacement")
    (dest / "a").write_text("old")
    original = transfer.run

    def fail(command):
        assert "--backup" in command
        assert original(command) == 0
        if interrupted:
            raise KeyboardInterrupt
        return 23

    monkeypatch.setattr(transfer, "run", fail)
    monkeypatch.setattr("sys.argv", ["few-sync", direction, "--force"])
    assert cli.main() == (130 if interrupted else 23)
    (folder,) = store.glob("[0-9a-f]*")
    record = json.loads((folder / "metadata.json").read_text())
    assert record["state"] == "incomplete"
    retained = Path(record["stage"]) / "files" if direction == "push" else folder / "files"
    assert (retained / "a").read_text() == "old"


def test_disable_preserves_history(enabled):
    local, remote, store = enabled
    (local / "a").write_text("first")
    (remote / "a").write_text("second")
    result = run("push", "--force")
    assert result.returncode == 0
    assert "Backup local:" in result.stderr
    assert "Remote staging:" not in result.stderr
    assert "No backups eligible" not in result.stderr
    (folder,) = store.glob("[0-9a-f]*")
    record = json.loads((folder / "metadata.json").read_text())
    assert record["state"] == "complete"
    assert not Path(record["stage"]).exists()
    assert record["stage"] not in result.stderr
    for flags in ([], ["--dry-run"]):
        clean = run("backups", "clean", "--keep", "1", *flags)
        assert clean.returncode == 0 and "No backups eligible" in clean.stderr
    assert "No backups eligible" not in run("backups", "list").stderr
    config = store.parent.parent / "conf/config.jsonc"
    settings = json.loads(config.read_text())
    settings["backups"]["enabled"] = False
    config.write_text(json.dumps(settings))
    (local / "a").write_text("third version")
    assert run("push", "--force").returncode == 0
    assert (remote / "a").read_text() == "third version"
    assert (folder / "files/a").read_text() == "second"
    assert list(store.glob("[0-9a-f]*")) == [folder]


def test_retention_by_destination(enabled):
    local, remote, store = enabled
    store.mkdir(parents=True)
    source = {"host": "local", "path": str(local)}
    histories = [("alias", str(remote)), ("user@alias", "/two"), ("user@alias", str(remote))]
    old, latest = [], []
    for host, path in histories:
        destination = {"host": host, "path": path}
        for year, group in [(2020, old), (2021, latest)]:
            folder, record = backups.begin(store, source, destination, True, os.getuid())
            (folder / "files/link").symlink_to(local, target_is_directory=True)
            record["manifest"] = manifest.inventory(folder / "files")
            record["date"] = f"{year}-01-01T00:00:00+00:00"
            record["stage"] = str(manifest.stage_path(record))
            folder = folder.rename(store / backups.backup_name(record))
            backups.write(folder, record, "complete")
            group.append(folder)
    (remote / "a").write_text("before")
    (local / "a").write_text("after")
    assert run("push", "--force").returncode == 0
    assert not old[-1].exists()
    assert not latest[-1].exists()
    old = old[:-1]
    latest = latest[:-1]
    assert len(list(store.glob("[0-9a-f]*"))) == 5
    preview = run("backups", "clean", "--keep", "1", "--dry-run")
    assert preview.returncode == 0
    assert all(str(folder) in preview.stderr and folder.exists() for folder in old)
    assert all(str(folder) not in preview.stderr for folder in latest)
    assert assisted("backups", "clean", "--keep", "1", answers="y\n").returncode == 0
    assert all(not folder.exists() for folder in old)
    assert all(folder.exists() for folder in latest)
    assert (local / "a").read_text() == "after"


def test_noop_does_not_rotate(enabled):
    local, remote, store = enabled
    (local / "a").write_text("before")
    (remote / "a").write_text("after")
    assert run("pull", "--force").returncode == 0
    (folder,) = store.glob("[0-9a-f]*")
    older = older_copy(folder)
    assert run("pull", "--force").returncode == 0
    assert set(store.glob("[0-9a-f]*")) == {older, folder}


def test_malformed_and_unfinished_inventory(enabled):
    local, remote, store = enabled
    store.mkdir(parents=True)
    source = {"host": "alias", "path": str(remote)}
    destination = {"host": "local", "path": str(local)}
    folder, record = backups.begin(store, source, destination, False)
    backups.write(folder, record, "incomplete")
    pending, _ = backups.begin(store, source, destination, False)
    invalid = []
    for text in ("{", "[]", '{"id":1,"id":2}', '{"version":true}'):
        bad, _ = backups.begin(store, source, destination, False)
        (bad / "metadata.json").write_text(text)
        invalid.append(bad)
    for changes in ({"manifest": []}, {"manifest": {"../file": "directory"}}, {"date": "invalid"}):
        bad, data = backups.begin(store, source, destination, False)
        backups.write(bad, {**data, **changes}, "pending")
        invalid.append(bad)
    linked, data = backups.begin(store, source, destination, False)
    outside = local / "metadata.json"
    metadata = linked / "metadata.json"
    metadata.rename(outside)
    metadata.symlink_to(outside)
    invalid.append(linked)
    result = run("backups", "list")
    assert result.returncode == 0
    assert str(folder) in result.stdout and "incomplete" in result.stdout
    assert str(pending) in result.stdout and "pending" in result.stdout
    assert all(str(path) in result.stderr and str(path) not in result.stdout for path in invalid)
    assert run("backups", "clean").returncode == 0
    assert all(path.exists() for path in [folder, pending, *invalid])
    assert json.loads(outside.read_text())["id"] == data["id"]


def assisted(*args, answers=""):
    return subprocess.run(["few-sync", *args], input=answers, capture_output=True, text=True, check=False)


@pytest.mark.parametrize("requested", ["push", "pull"])
def test_assisted_bootstrap(trees, requested):
    local, remote, _ = trees
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    remote.rmdir()
    (local / "data").write_text("original")
    preferences = f"alias\n{remote}\n"
    for refusal in ("", "n\n"):
        result = assisted(requested, answers=preferences + refusal)
        assert result.returncode == 1
        assert result.stdout.endswith("Initialize project? [Y/n] ")
        assert result.stdout.index("Create remote directory:") < result.stdout.index("Initialize project?")
        assert "Both projects already exist" not in result.stdout
        assert not marker.exists() and not remote.exists()
    answers = preferences + "\n"
    if requested == "pull":
        for refusal in ("", "n\n", "\n"):
            result = assisted(requested, answers=answers + refusal)
            assert result.returncode == 1
            assert result.stdout.index("Direction:") < result.stdout.index("[y/N]")
            assert not marker.exists() and not remote.exists()
        answers += "y\n"
    result = assisted(requested, answers=answers)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("[Y/n]") == 1
    assert "Initial push" in result.stdout
    assert (remote / "data").read_text() == "original"
    assert not (remote / marker.name).exists()


def test_both_missing(trees, monkeypatch):
    from few_sync import bootstrap, paths

    local, remote, _ = trees
    monkeypatch.chdir(local.parent)
    (local / paths.MARKER).unlink()
    local.rmdir()
    remote.rmdir()
    project = paths.resolve_paths(project=local)
    answers = iter(["alias", str(remote), ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(transfer, "transfer", lambda *args, **kwargs: pytest.fail("Unexpected transfer"))
    assert bootstrap.sync(project, requested="pull", dry_run=False, force=False) == 0
    assert (local / paths.MARKER).is_file()
    assert remote.is_dir() and not list(remote.iterdir())


def test_first_sync_global_and_marker(trees, monkeypatch):
    local, remote, config = trees
    ssh = Path(json.loads(config.read_text())["ssh"])
    ssh.rename(local.parent / "ssh")
    monkeypatch.setenv("PATH", f"{local.parent}:{os.environ['PATH']}")
    config.unlink()
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    (local / "file").touch()
    (remote / "old").touch()
    assert run("push", "--dry-run").returncode == 1
    preferences = f"\nalias\n{remote}\n"
    warning = (
        "Both projects already exist. Destination-only entries will be deleted, except excluded and protected paths."
    )
    prompt = "Initialize project and synchronize? [y/N] "
    for refusal in ("", "n\n", "\n"):
        result = assisted("push", answers=preferences + refusal)
        assert result.returncode == 1
        assert result.stdout.endswith(f"{warning}\n{prompt}")
        assert str(config) in result.stdout and str(marker) in result.stdout
        assert result.stdout.count(warning) == 1 and "mirror" not in result.stdout.lower()
        assert not config.exists() and not marker.exists() and (remote / "old").exists()
    for answers in ("", "\n", "\n-bad\n/path\n"):
        assert assisted("push", answers=answers).returncode == 1
        assert not config.exists() and not marker.exists()
    result = assisted("push", answers=preferences + "y\n")
    assert result.returncode == 0, result.stderr
    prompts = ["Enable backups? [Y/n]", "SSH host:", "Remote path", "Local:", "Remote:", "Direction:", warning, prompt]
    assert [result.stdout.index(p) for p in prompts] == sorted(result.stdout.index(p) for p in prompts)
    assert result.stdout.count("?") == 2
    assert json.loads(config.read_text())["backups"] == {"enabled": True, "retention": 10}
    assert json.loads(config.read_text())["remote"] == {"host": "alias"}
    assert json.loads(marker.read_text()) == {"remote": {"path": str(remote)}}
    assert (remote / "file").exists() and not (remote / "old").exists()
    assert list(config.parent.parent.glob("data/backups/*/files/old"))


def test_interactive_initialization_warning(trees, monkeypatch, capsys):
    local, remote, _ = trees
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    (local / ".gitignore").write_text("skip\n")
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("sys.argv", ["few-sync", "pull", "--force"])
    answers = iter(["alias", str(remote), ""])
    prompts = []

    def answer(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", answer)
    assert cli.main() == 1
    assert prompts[-1] == "Initialize project and synchronize? [y/N] "
    assert capsys.readouterr().out.splitlines()[-1] == (
        "⚠️ Both projects already exist. Destination-only entries will be deleted, except excluded and protected paths."
    )
    assert not marker.exists() and not list(remote.iterdir())


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_empty_source_confirmation(trees, direction):
    local, remote, _ = trees
    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "excluded.tmp").touch()
    (dest / "keep.tmp").touch()
    (dest / "only").touch()
    assert "deleting" in run(direction, "--dry-run").stdout
    for answers in ("", "n\n"):
        result = assisted(direction, "--force", answers=answers)
        assert result.returncode == 1 and "Empty source" in result.stdout
        assert (dest / "only").exists()
    assert assisted(direction, answers="yes\n").returncode == 0
    assert not (dest / "only").exists() and (dest / "keep.tmp").exists()
    assert run(direction).returncode == 0


@pytest.mark.parametrize("requested", ["push", "pull"])
def test_missing_remote_with_marker(trees, requested):
    local, remote, _ = trees
    remote.rmdir()
    (local / "file").touch()
    inverted = requested == "pull"
    prompt = "Reverse pull to push? [y/N]" if inverted else "Create missing directories? [Y/n]"
    for refusal in ("", "n\n"):
        result = assisted(requested, answers=refusal)
        assert result.returncode == 1 and not remote.exists()
        assert result.stdout.endswith(prompt + " ")
        assert result.stdout.index("Direction: push") < result.stdout.index(prompt)
        assert result.stdout.count("?") == 1
    result = assisted(requested, answers="y\n" if inverted else "\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("?") == 1 and (remote / "file").exists()


def test_missing_configuration_is_informational(trees, monkeypatch, capsys):
    local, _, config = trees
    config.unlink()
    (local / ".few-sync.jsonc").unlink()
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("sys.argv", ["few-sync", "push"])
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert cli.main() == 1
    report = capsys.readouterr().out
    assert "\033[36m📝 Missing global configuration:" in report
    assert "\033[36m📝 Missing local marker:" in report
    assert "⚠️" not in report


def test_bootstrap_dry_run(trees):
    local, remote, config = trees
    remote.rmdir()
    result = run("pull", "--dry-run")
    assert result.returncode == 0 and "Initial push" in result.stdout and "?" not in result.stdout
    assert not remote.exists() and not (config.parent.parent / "data").exists()
    (local / ".few-sync.jsonc").unlink()
    result = run("push", "--dry-run")
    assert result.returncode == 1 and ".few-sync.jsonc" in result.stderr
    assert not remote.exists()


@pytest.mark.parametrize("kind", ["file", "link", "missing-parent", "ssh", "invalid-reply"])
def test_failed_probe_is_not_absence(trees, kind):
    local, remote, config = trees
    remote.rmdir()
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    if kind == "file":
        remote.touch()
    elif kind == "link":
        remote.symlink_to(local.parent / "absent")
    elif kind == "missing-parent":
        remote = remote / "child"
    else:
        ssh = Path(json.loads(config.read_text())["ssh"])
        ssh.write_text("#!/bin/sh\n" + ("exit 255\n" if kind == "ssh" else "echo absent\n"))
    result = assisted("push", answers=f"alias\n{remote}\n")
    assert result.returncode == 1 and "[y/N]" not in result.stdout
    assert "Traceback" not in result.stderr
    assert not marker.exists() and not remote.is_dir()


def test_permission_error_is_not_absence(trees, monkeypatch):
    from few_sync import manifest

    _, remote, _ = trees
    original = Path.lstat

    def denied(path):
        if path == remote:
            raise PermissionError("denied")
        return original(path)

    monkeypatch.setattr(Path, "lstat", denied)
    with pytest.raises(PermissionError):
        manifest.root_state(remote, remote=True)


@pytest.mark.parametrize("change", ["appeared", "replaced", "marker"])
def test_change_during_confirmation(trees, monkeypatch, change):
    local, remote, _ = trees
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    remote.rmdir()
    answers = iter(["alias", str(remote), "y"])

    def answer(prompt):
        if "[y/N]" not in prompt:
            return next(answers)
        if change == "replaced":
            local.rename(local.with_name("old"))
            local.mkdir()
        if change == "marker":
            marker.write_text("concurrent")
        elif change == "appeared":
            remote.mkdir()
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    assert cli.main() == 1
    assert marker.exists() == (change == "marker")
    assert remote.exists() == (change == "appeared")


def test_initial_failure_and_retry(trees, monkeypatch, capsys):
    from few_sync import transfer

    local, remote, _ = trees
    remote.rmdir()
    (local / "valuable").touch()
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    def fail(command):
        assert "--delete" not in command and "--ignore-existing" in command
        assert command[-2] == f"{local}/"
        return 23

    monkeypatch.setattr(transfer, "run", fail)
    assert cli.main() == 23
    error = capsys.readouterr().err
    assert "Initial push failed" in error and str(remote) in error and str(local) in error
    assert remote.is_dir()
    assert run("pull").returncode == 1
    assert (local / "valuable").exists()


def test_filtered_source_changes_before_transfer(enabled, monkeypatch):
    local, remote, _ = enabled
    (local / "ignored.tmp").touch()
    (local / "file").touch()
    (remote / "old").touch()
    original = backups.begin

    def change(*args):
        result = original(*args)
        (local / "file").unlink()
        return result

    monkeypatch.setattr(backups, "begin", change)
    monkeypatch.setattr("sys.argv", ["few-sync", "push"])
    assert cli.main() == 1
    assert (remote / "old").exists()


def test_bootstrap_with_nested_projects(trees, monkeypatch):
    local, remote, _ = trees
    remote = remote / "project"
    remote.mkdir()
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    samples = local / "conf.samples"
    samples.mkdir()
    example = samples / marker.name
    shutil.copy(Path(__file__).resolve().parents[1] / "conf.samples" / marker.name, example)
    nested = local / "nested"
    nested.mkdir()
    (nested / marker.name).write_text(json.dumps({"remote": {"host": "alias", "path": str(remote / "nested")}}))
    (nested / "file").write_text("content")
    shutil.copy(example, remote.parent / marker.name)
    result = assisted("push", answers=f"alias\n{remote}\ny\n")
    assert result.returncode == 0, result.stderr
    assert (remote / "nested/file").read_text() == "content"
    assert example.is_file() and (nested / marker.name).is_file()
    assert not list(remote.rglob(marker.name))

    monkeypatch.chdir(nested)
    (nested / "preview").touch()
    result = run("push", "--dry-run")
    assert result.returncode == 0 and "preview" in result.stdout
    assert f"Local: {nested}" in result.stdout
    assert not (remote / "nested/preview").exists()


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_project_option_removed(direction):
    assert "--project" not in run(direction, "--help").stdout
    assert run(direction, "--project", "demo").returncode == 2
    assert run(direction, "--delete").returncode == 2


@pytest.mark.parametrize("remote", [False, True])
def test_creation_requires_effective_parent_access(trees, monkeypatch, remote):
    local, _, _ = trees
    parent = local.parent / "shared"
    parent.mkdir()
    parent.chmod(0o2775)
    monkeypatch.setattr(os, "access", lambda path, mode: False)
    with pytest.raises(PermissionError, match="Cannot create project"):
        manifest.root_state(parent / "project", remote=remote)


def test_unsafe_staging_ancestor(trees, monkeypatch):
    local, _, _ = trees
    parent = local.parent / "shared"
    parent.mkdir()
    parent.chmod(0o2775)
    monkeypatch.setattr(manifest, "BASE", parent / "snapshots")
    with pytest.raises(ValueError, match="Unsafe staging ancestor"):
        manifest.user_space(create=True)
    assert not manifest.BASE.exists()


def test_initialization_rejects_concurrent_destination_file(trees, monkeypatch):
    from few_sync import bootstrap

    local, remote, _ = trees
    remote.rmdir()
    (local / "data").write_text("source")
    original = bootstrap.remote_state

    def add_file(ssh, path, expected=None):
        state = original(ssh, path, expected)
        if expected is not None:
            (remote / "data").write_text("other")
        return state

    monkeypatch.setattr(bootstrap, "remote_state", add_file)
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert cli.main() == 1
    assert (remote / "data").read_text() == "other"
    assert (local / "data").read_text() == "source"


def test_empty_source_prompt_is_separate_from_marker(trees):
    local, remote, _ = trees
    (local / ".few-sync.jsonc").unlink()
    (remote / "valuable").touch()
    result = assisted("push", answers=f"alias\n{remote}\ny\nn\n")
    assert result.returncode == 1 and result.stdout.count("[y/N]") == 2 and "Empty source" in result.stdout
    assert (local / ".few-sync.jsonc").exists()
    assert (remote / "valuable").exists()


@pytest.mark.parametrize("value", ["work/demo", "~/work/demo", "absolute"])
def test_remote_project_resolution(trees, monkeypatch, value):
    local, remote, config = trees
    (local / ".few-sync.jsonc").unlink()
    home = local.parent / "ssh-home"
    target = home / "work/demo"
    target.parent.mkdir(parents=True)
    remote.rename(target)
    (target / "data").touch()
    ssh = Path(json.loads(config.read_text())["ssh"])
    ssh.write_text(ssh.read_text().replace("exec /bin/sh", f'export HOME="{home}"\nexec /bin/sh'))
    if value == "absolute":
        value = str(target)
    args = ["pull"]
    root = local
    marker = root / ".few-sync.jsonc"
    preview = run(*args, "--dry-run")
    assert preview.returncode == 1 and str(marker) in preview.stderr
    assert not marker.exists() and not (local / "demo").exists()
    answers = f"alias\n{value}\ny\n"
    result = assisted(*args, answers=answers)
    assert result.returncode == 0, result.stderr
    assert "Direction: pull" in result.stdout
    assert json.loads(marker.read_text())["remote"] == {"host": "alias", "path": str(target)}
    assert (root / "data").exists()
    child = root / "child"
    child.mkdir()
    monkeypatch.chdir(child)
    assert run("pull", "--dry-run").returncode == 0
    assert not (child / "demo").exists()


@pytest.mark.parametrize("value", ["~", "~alice/test", "/", "a//b", "~//b", "a/../b", "./b", "x;id", "$(id)", ".git"])
def test_invalid_remote_project(trees, value):
    local, remote, _ = trees
    (local / ".few-sync.jsonc").unlink()
    assert assisted("pull", answers=f"alias\n{value}\n").returncode == 1
    assert not list(local.iterdir()) and not list(remote.iterdir())


def test_remote_default(trees, monkeypatch):
    local, remote, config = trees
    local.rename(local.parent / "few-sync")
    local = local.parent / "few-sync"
    monkeypatch.chdir(local)
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    home = local.parent / "ssh-home"
    home.mkdir()
    target = home / local.name
    remote.rename(target)
    (target / "file").touch()
    ssh = Path(json.loads(config.read_text())["ssh"])
    ssh.write_text(ssh.read_text().replace("exec /bin/sh", f'export HOME="{home}"\nexec /bin/sh'))
    result = assisted("pull", answers="alias\n\ny\n")
    assert result.returncode == 0, result.stderr
    assert "[~/few-sync]" in result.stdout
    assert json.loads(marker.read_text()) == {"remote": {"host": "alias"}}
    assert (local / "file").exists()


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_first_transfer_with_import(trees, direction):
    local, remote, _ = trees
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    source, dest = (local, remote) if direction == "push" else (remote, local)
    rules = "# root rules\r\n\r\nitem\n/build/\ncache/log\nlogs/\n*.bak\n"
    for tree in (local, remote):
        (tree / ".gitignore").write_text(rules)
        tree.chmod(0o2775)
        (tree / ".gitignore").chmod(0o664)
        (tree / ".git").write_text(str(tree))
        (tree / ".ssh").mkdir()
        (tree / ".ssh/key").write_text(str(tree))

    # Expected Git matches for a root ignore file, checked against actual rsync results.
    excluded = ["item", "nested/item", "build/file", "cache/log", "nested/logs/file", "a.tmp"]
    included = ["nested/build/file", "nested/cache/log", "logs", "file.bak", ".env", "data/file"]
    for name in excluded + included:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (dest / "item").write_text("keep")
    result = assisted(direction, answers=f"alias\n{remote}\ny\n\n")
    assert result.returncode == 0, result.stderr
    assert "Proceed with this plan?" not in result.stdout
    preview, _ = result.stdout.split("Import these exclusions? [Y/n]")
    assert "PROPOSED exclusions:\n  - item\n  - /build/\n  - /cache/log\n  - logs/" in preview
    assert "Line 7 '*.bak'" in preview and "manually" in preview
    assert json.loads(marker.read_text())["exclude"] == ["item", "/build/", "/cache/log", "logs/"]
    assert (dest / "item").read_text() == "keep"
    assert all(not (dest / name).exists() for name in excluded[1:])
    assert all((dest / name).is_file() for name in included)
    assert (dest / ".git").read_text() == str(dest)
    assert (dest / ".ssh/key").read_text() == str(source)
    assert not (remote / marker.name).exists()
    (local / ".gitignore").write_text("changed")
    preview = run(direction, "--dry-run")
    assert preview.returncode == 0 and "Import these exclusions" not in preview.stdout
    assert json.loads(marker.read_text())["exclude"] == ["item", "/build/", "/cache/log", "logs/"]


def test_import_cancel_and_decline(trees):
    local, remote, _ = trees
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    (local / ".gitignore").write_text("file\n")
    (local / ".gitignore").chmod(0o600)
    (local / "file").touch()
    answers = f"alias\n{remote}\ny\n"
    assert run("push", "--dry-run").returncode == 1
    cancelled = assisted("push", answers=answers)
    assert cancelled.returncode == 1 and "PROPOSED exclusions" in cancelled.stdout
    assert not marker.exists() and not list(remote.iterdir())
    refused = assisted("push", answers=answers + "n\n")
    assert refused.returncode == 0, refused.stderr
    assert "PROPOSED exclusions" in refused.stdout and "Imported" not in refused.stdout
    assert "exclude" not in json.loads(marker.read_text())
    assert (remote / "file").exists()


@pytest.mark.parametrize("kind", ["link", "fifo", "invalid"])
def test_unsafe_ignore(trees, kind):
    local, remote, _ = trees
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    path = local / ".gitignore"
    if kind == "link":
        path.symlink_to(local / "file")
        (local / "file").write_text("secret")
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.write_bytes(b"\xff")
        path.chmod(0o600)
    result = assisted("push", answers=f"alias\n{remote}\ny\n")
    if kind in ("link", "fifo"):
        assert result.returncode == 0 and "Skipping .gitignore" in result.stdout
        assert "exclude" not in json.loads(marker.read_text())
        if kind == "fifo":
            assert not (remote / ".gitignore").exists()
    else:
        assert result.returncode == 1 and not marker.exists() and not list(remote.iterdir())
    assert "Import these exclusions" not in result.stdout


def test_cross_filesystem_backup(enabled, monkeypatch):
    import tempfile

    local, remote, store = enabled
    if not Path("/dev/shm").is_dir() or Path("/dev/shm").stat().st_dev == remote.stat().st_dev:
        pytest.skip("No distinct fixture filesystem")
    with tempfile.TemporaryDirectory(dir="/dev/shm") as directory:
        monkeypatch.setattr(manifest, "BASE", Path(directory) / "snapshots")
        (remote / "replaced").write_bytes(b"old content")
        (remote / "deleted").write_bytes(b"deleted content")
        (local / "replaced").write_bytes(b"new")
        monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
        assert cli.main() == 0
        (folder,) = store.glob("[0-9]*")
        record = backups.read(folder)
        assert not Path(record["stage"]).exists()
        assert (folder / "files/replaced").read_bytes() == b"old content"
        assert (folder / "files/deleted").read_bytes() == b"deleted content"
        assert (remote / "replaced").read_bytes() == b"new"
        assert not (remote / "deleted").exists()


def test_transient_cleanup(enabled, monkeypatch):
    from few_sync import transfer

    local, remote, store = enabled
    assert run("backups", "clean", "--apply").returncode == 2
    assert run("backups", "clean", "--transient", "--dry-run").returncode == 0
    assert not manifest.BASE.exists() and not store.exists()
    (local / "a").write_text("new")
    (remote / "a").write_text("original")
    original = transfer.run

    def corrupt(command):
        status = original(command)
        if "--fsync" in command:
            (Path(command[-1]) / "a").write_text("corrupt")
        return status

    monkeypatch.setattr(transfer, "run", corrupt)
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
    assert cli.main() == 1
    (folder,) = store.glob("[0-9]*")
    stage = Path(backups.read(folder)["stage"])
    other = manifest.BASE / str(os.getuid() + 1)
    other.mkdir()
    unknown = stage.parent / "unknown"
    unknown.symlink_to(local)
    before = manifest.inventory(store)
    args = ("backups", "clean", "--transient")
    preview = run(*args, "--dry-run")
    assert f"Would remove: {stage}" in preview.stdout
    assert stage.exists()
    for answer in ("n\n", ""):
        result = assisted(*args, answers=answer)
        assert result.returncode == 1 and "irreversible" in result.stdout
        assert stage.exists() and manifest.inventory(store) == before
    with manifest.stage_lock(stage):
        assert "Preserved" in assisted(*args, answers="n\n").stdout
        assert stage.exists()
    result = assisted(*args, answers="y\n")
    assert result.returncode == 0 and not stage.exists()
    assert not folder.exists() and "Removed 1 incomplete backup and 1 remote stage." in result.stderr
    assert other.exists() and unknown.is_symlink() and (local / "a").read_text() == "new"


def test_transient_concurrent_client(enabled, monkeypatch):
    from few_sync import transfer

    local, remote, store = enabled
    (local / "a").write_text("new")
    (remote / "a").write_text("original")
    original = transfer.run

    def interrupted(command):
        assert original(command) == 0
        result = assisted("backups", "clean", "--transient", answers="y\n")
        assert "Preserved" in result.stdout
        raise KeyboardInterrupt

    monkeypatch.setattr(transfer, "run", interrupted)
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
    assert cli.main() == 130
    (folder,) = store.glob("[0-9]*")
    stage = Path(backups.read(folder)["stage"])
    assert "Preserved" in assisted("backups", "clean", "--transient", answers="y\n").stdout
    assert (stage / "files/a").read_text() == "original"


@pytest.mark.parametrize("kind", ["link", "public", "overlap"])
def test_unsafe_stage_base(enabled, kind):
    local, remote, _ = enabled
    (local / "a").write_text("new")
    (remote / "a").write_text("old")
    if kind == "link":
        manifest.BASE.symlink_to(remote)
    elif kind == "public":
        manifest.BASE.mkdir()
        manifest.BASE.chmod(0o777)
    else:
        manifest.BASE.mkdir(mode=0o700)
        marker = local / ".few-sync.jsonc"
        marker.write_text(json.dumps({"remote": {"host": "alias", "path": str(manifest.BASE)}}))
    assert run("push", "--force").returncode == 1
    assert (remote / "a").read_text() == "old"
    if kind == "public":
        assert manifest.BASE.stat().st_mode & 0o777 == 0o777


def test_cleanup_during_receiver(enabled, monkeypatch):
    local, remote, store = enabled
    (local / "a").write_text("new")
    (remote / "a").write_text("original")
    receiver = local.parent / "rsync"
    report = local.parent / "cleanup"
    receiver.write_text(f"""#!/bin/sh
if [ "$1" = --server ] && [ "$2" != --sender ]; then
    echo y | few-sync backups clean --transient > "{report}" || exit 1
fi
exec "{shutil.which("rsync")}" "$@"
""")
    receiver.chmod(0o700)
    monkeypatch.setenv("PATH", f"{local.parent}:{os.environ['PATH']}")
    result = run("push", "--force")
    assert result.returncode == 0, result.stderr
    (folder,) = store.glob("[0-9]*")
    stage = backups.read(folder)["stage"]
    assert f"Preserved: {stage}" in report.read_text()
    assert (folder / "files/a").read_text() == "original"


def test_transient_rejects_tampering(enabled):
    from few_sync import transfer

    local, remote, store = enabled
    store.mkdir(parents=True)
    source = {"host": "local", "path": str(local)}
    destination = {"host": "user@alias", "path": str(remote)}
    folder, record = backups.begin(store, source, destination, True, os.getuid())
    config = json.loads((store.parent.parent / "conf/config.jsonc").read_text())
    ssh = transfer.connection(destination["host"], transfer.GlobalConfig(ssh=config["ssh"]))
    stage = Path(record["stage"])
    assert transfer.stage_command(ssh, str(stage), "create", record) == b"ready\n"
    transfer.stage_command(ssh, str(stage), "release", {}, identifier=record["id"])
    marker = stage / "metadata.json"
    original = marker.read_bytes()
    marker.write_bytes(original.replace(b"id", b"xx"))
    args = ("backups", "clean", "--transient")
    assert "Preserved" in assisted(*args, answers="y\n").stdout
    marker.write_bytes(original)
    (stage / "files").rmdir()
    (stage / "files").symlink_to(local)
    assert "Preserved" in assisted(*args, answers="y\n").stdout
    assert (local / ".few-sync.jsonc").exists()
    assert stage.exists()
    record.pop("uid")
    record["stage"] = str(remote.parent / f".few-sync-{record['id']}")
    backups.write(folder, record, "pending")
    assert "Unrecognized" in run("backups", "clean").stderr
    assert folder.exists()


@pytest.mark.parametrize("direction, icon", [("push", "📤"), ("pull", "📥")])
@pytest.mark.parametrize("dry_run, status", [(False, 0), (False, 23), (True, 0)])
def test_interactive_transfer(trees, monkeypatch, capfd, direction, icon, dry_run, status):
    import sys

    local, _, config = trees
    adapter = local.parent / "rsync"
    adapter.write_text(f"#!/bin/sh\necho native-out\necho native-err >&2\nexit {status}\n")
    adapter.chmod(0o700)
    config.write_text(json.dumps({**json.loads(config.read_text()), "rsync": str(adapter)}))
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    for stream in (sys.stdout, sys.stderr):
        monkeypatch.setattr(stream, "isatty", lambda: True)
    args = ["few-sync", direction]
    if dry_run:
        args.append("--dry-run")
    monkeypatch.setattr(sys, "argv", args)
    assert cli.main() == status
    out, err = capfd.readouterr()
    assert f"\033[36m{icon} Direction: {direction}\033[0m" in out
    assert ("🔍 Dry run" in out) == dry_run
    assert err.count("✅") == int(not dry_run and status == 0)
    assert "⚠️" not in err
    assert "native-out" in out.splitlines()
    assert "native-err" in err.splitlines()


def test_interactive_remote_json(trees, monkeypatch):
    import sys

    from few_sync import transfer

    _, remote, config = trees
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    ssh = transfer.connection("user@alias", transfer.GlobalConfig(ssh=json.loads(config.read_text())["ssh"]))
    result = transfer.stage_command(ssh, str(remote), "resolve", str(remote))
    assert result == (json.dumps(str(remote)) + "\n").encode()


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("remote_type", ["directory", "file", "link"])
def test_editable_checkout_mirror(trees, monkeypatch, direction, enabled, remote_type):
    from few_sync import paths

    local, remote, config = trees
    monkeypatch.setattr(paths, "application_root", lambda home: (local, True))
    settings = {
        "remote": {"host": "alias"},
        "ssh": json.loads(config.read_text())["ssh"],
        "backups": {"enabled": enabled},
        "exclude": ["/conf", "/data"],
    }
    config = local / "conf/config.jsonc"
    config.parent.mkdir()
    config.write_text(json.dumps(settings))
    marker = local / ".few-sync.jsonc"
    marker.write_text(json.dumps({"remote": {"host": "alias", "path": str(remote)}}))
    for name in ("conf", "data"):
        (local / name).mkdir(exist_ok=True)
        (local / name / "keep").write_text("local")
        protected = remote / name
        if remote_type == "directory":
            protected.mkdir()
            (protected / "keep").write_text("remote")
        elif remote_type == "file":
            protected.write_text("remote")
        else:
            protected.symlink_to("missing")

    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "nested").mkdir()
    (source / "nested/conf").write_text("sync")
    (source / "nested/data").symlink_to("conf")
    (dest / "obsolete").write_text("old")
    (dest / ".git").write_text("protected")
    before = manifest.inventory(local), manifest.inventory(remote)
    monkeypatch.setattr("sys.argv", ["few-sync", direction, "--dry-run"])
    assert cli.main() == 0
    assert (manifest.inventory(local), manifest.inventory(remote)) == before

    monkeypatch.setattr("sys.argv", ["few-sync", direction, "--force"])
    assert cli.main() == 0
    assert not (dest / "obsolete").exists()
    assert (dest / "nested/conf").read_text() == "sync"
    assert (dest / "nested/data").readlink() == Path("conf")
    assert (dest / ".git").read_text() == "protected"
    assert config.read_text() == json.dumps(settings)
    for name in ("conf", "data"):
        assert (local / name / "keep").read_text() == "local"
    protected_before = {key: value for key, value in before[1].items() if key.split("/")[0] in ("conf", "data")}
    assert manifest.inventory(remote, ("nested", "obsolete", ".git")) == protected_before
    store = local / "data/backups"
    folders = list(store.glob("[0-9]*"))
    if enabled:
        (folder,) = folders
        assert set(backups.read(folder)["manifest"]) == {"obsolete"}
    else:
        assert not folders

    shutil.rmtree(source / "nested")
    monkeypatch.setattr("builtins.input", lambda prompt: "n" if "Empty source" in prompt else pytest.fail(prompt))
    assert cli.main() == 1
    assert (dest / "nested/conf").is_file()
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert cli.main() == 0
    assert not (dest / "nested").exists()
    assert config.is_file()
    assert (local / "data/keep").read_text() == "local"
    assert manifest.inventory(remote, ("nested", "obsolete", ".git")) == protected_before
    if enabled:
        for folder in store.glob("[0-9]*"):
            assert all(name.split("/")[0] not in ("conf", "data") for name in backups.read(folder)["manifest"])


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_checkout_import_and_new_storage(trees, monkeypatch, direction):
    from few_sync import paths

    local, remote, config = trees
    monkeypatch.setattr(paths, "application_root", lambda home: (local, True))
    monkeypatch.setattr("sys.argv", ["few-sync", direction, "--force"])
    (local / "conf").mkdir()
    (local / "conf/config.jsonc").write_text(
        json.dumps({"remote": {"host": "alias"}, "ssh": json.loads(config.read_text())["ssh"]})
    )
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    (local / ".gitignore").write_text("skip\n.gitignore\n/conf\n/data\n")
    (local / ".gitignore").chmod(0o600)
    (remote / "data").write_text("remote")
    (remote / "conf").symlink_to("missing")
    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "skip").touch()
    (source / "keep").touch()
    (dest / "obsolete").touch()
    answers = iter(["alias", str(remote), "y", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.main() == 0
    assert json.loads(marker.read_text())["exclude"] == ["skip", ".gitignore", "/conf", "/data"]
    assert (dest / "keep").is_file()
    assert not (dest / "skip").exists()
    assert not (dest / "obsolete").exists()
    assert (remote / "data").read_text() == "remote"
    assert (remote / "conf").readlink() == Path("missing")
    (folder,) = (local / "data/backups").glob("[0-9]*")
    assert set(backups.read(folder)["manifest"]) == {"obsolete"}
    (source / "keep").unlink()
    monkeypatch.setattr("builtins.input", lambda prompt: "n" if "Empty source" in prompt else pytest.fail(prompt))
    assert cli.main() == 1
    assert (dest / "keep").is_file()


def test_checkout_accepts_storage_targets(trees, monkeypatch, capsys):
    from few_sync import paths

    local, remote, config = trees
    local = local.rename(local.parent / "checkout")
    monkeypatch.chdir(local)
    monkeypatch.setattr(paths, "application_root", lambda home: (local, True))
    (local / "conf").mkdir()
    (local / "conf/config.jsonc").write_text(config.read_text())
    (local / "data/backups").mkdir(parents=True)
    marker = local / ".few-sync.jsonc"

    def remote_probe(ssh, path, action, entries=None):
        if action == "resolve":
            assert entries == str(target)
            return json.dumps(entries).encode()
        assert action == "state"
        assert path == str(target)
        return json.dumps(manifest.root_state(remote, remote=True)).encode()

    def preview(command):
        assert "--dry-run" in command
        assert command[-2:] == [f"alias:{target}/", f"{local}/"]
        return 0

    monkeypatch.setattr(transfer, "stage_command", remote_probe)
    monkeypatch.setattr(transfer, "run", preview)
    for target in (local, local.parent, local / "conf", local / "data/backups"):
        marker.write_text(json.dumps({"remote": {"host": "alias", "path": str(target)}}))
        monkeypatch.setattr("sys.argv", ["few-sync", "pull", "--dry-run"])
        assert cli.main() == 0
        assert f"Remote: alias:{target}" in capsys.readouterr().out
        assert paths.resolve_paths(project=target).project == target
    assert not list(remote.iterdir())


@pytest.mark.parametrize("answer", ["y", "", "n", None])
def test_initial_pull_import(trees, monkeypatch, capsys, answer):
    local, remote, config = trees
    parent = Path.home()
    settings = json.loads(config.read_text())
    settings["remote"]["root"] = str(remote.parent)
    config.write_text(json.dumps(settings))
    monkeypatch.chdir(parent)
    (remote / ".gitignore").write_text("skip\n*.bak\n.git\nskip\ncache/log\n")
    (remote / ".gitignore").chmod(0o600)
    for name in ("skip", "hidden.tmp", ".git", ".few-sync.jsonc"):
        (remote / name).touch()
    target = parent / remote.name
    marker = target / ".few-sync.jsonc"
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    answers = iter(["alias", remote.name, "y"])

    def prompt(question):
        if "Import these exclusions" in question:
            assert (target / "skip").is_file()
            if answer is None:
                raise EOFError
            return answer
        return next(answers)

    monkeypatch.setattr("builtins.input", prompt)
    calls = []
    original = transfer.run

    def counted(command):
        calls.append(command)
        status = original(command)
        settings = json.loads(config.read_text())
        settings["exclude"].append("/cache/log")
        config.write_text(json.dumps(settings))
        return status

    monkeypatch.setattr(transfer, "run", counted)
    assert cli.main() == 0
    assert len(calls) == 1
    assert "--delete" not in calls[0] and "--ignore-existing" in calls[0]
    assert Path.cwd() == parent
    assert not (target / "hidden.tmp").exists()
    assert not (target / ".git").exists()
    assert json.loads(marker.read_text()) == {
        "remote": {"host": "alias"},
        **({"exclude": ["skip"]} if answer in ("y", "") else {}),
    }
    if answer in ("y", ""):
        output = capsys.readouterr().out
        assert "Redundant rules: 3" in output
        assert "Line 2 '*.bak'" in output and "manually" in output


@pytest.mark.parametrize(
    "case", ["absent", "failure", "dry-run", "interrupt", "changed", "replaced", "before", "publish", "unreadable"]
)
def test_initial_pull_import_guards(trees, monkeypatch, case):
    local, remote, config = trees
    parent = Path.home()
    settings = json.loads(config.read_text())
    settings["remote"]["root"] = str(remote.parent)
    config.write_text(json.dumps(settings))
    monkeypatch.chdir(parent)
    marker = parent / remote.name / ".few-sync.jsonc"
    if case != "absent":
        (remote / ".gitignore").write_text("skip\n")
        (remote / ".gitignore").chmod(0o600)
    if case == "unreadable":
        (remote / ".gitignore").write_bytes(b"\xff")
    args = ["few-sync", "pull"]
    if case == "dry-run":
        args.append("--dry-run")
    monkeypatch.setattr("sys.argv", args)
    original = transfer.run
    concurrent = '{"remote":{"host":"other","path":"/srv/other"}}'
    if case == "publish":
        link = os.link

        def create_concurrent(source, destination, **kwargs):
            if source.name == "updated":
                marker.write_text(concurrent)
            return link(source, destination, **kwargs)

        monkeypatch.setattr(os, "link", create_concurrent)

    def run_once(command):
        if case == "failure":
            return 23
        status = original(command)
        if case == "before":
            marker.write_text(concurrent)
        return status

    def prompt(question):
        if "SSH host" in question:
            return "alias"
        if "Remote project name" in question:
            return remote.name
        if "Initialize project" in question or "Reverse" in question:
            return "y"
        assert "Import these exclusions" in question
        if case == "interrupt":
            raise KeyboardInterrupt
        if case in ("publish", "unreadable"):
            return "y"
        if case == "replaced":
            replacement = marker.with_suffix(".new")
            replacement.write_bytes(marker.read_bytes())
            replacement.replace(marker)
        elif case == "changed":
            marker.write_text(concurrent)
        else:
            pytest.fail(question)
        return "y"

    monkeypatch.setattr(transfer, "run", run_once)
    monkeypatch.setattr("builtins.input", prompt)
    assert cli.main() == {"failure": 23, "dry-run": 1}.get(case, 0)
    if case == "dry-run":
        assert not marker.exists()
    elif case in ("changed", "before", "publish"):
        assert marker.read_text() == concurrent
    else:
        assert "exclude" not in json.loads(marker.read_text())


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("editable", [False, True])
def test_unexcluded_storage(trees, monkeypatch, capsys, direction, editable):
    from few_sync import paths

    local, remote, config = trees
    if editable:
        monkeypatch.setattr(paths, "application_root", lambda home: (local, True))
        (local / "conf").mkdir()
        shutil.copy(config, local / "conf/config.jsonc")
    source, dest = (local, remote) if direction == "push" else (remote, local)
    for name in (".ssh", "conf", "data"):
        (source / name).mkdir(exist_ok=True)
        (source / name / "file").write_text("new")
        (dest / name).mkdir(exist_ok=True)
        (dest / name / "old").touch()
    monkeypatch.setattr("sys.argv", ["few-sync", "inspect"])
    assert cli.main() == 0
    assert "Default  .git, .few-sync.jsonc\n" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["few-sync", direction, "--force"])
    assert cli.main() == 0
    for name in (".ssh", "conf", "data"):
        assert (dest / name / "file").read_text() == "new"
        assert not (dest / name / "old").exists()
    if editable:
        assert (dest / "conf/config.jsonc").exists() == (direction == "push")


def test_active_backup_collision(trees, monkeypatch, capsys):
    from few_sync import paths

    local, remote, config = trees
    monkeypatch.setattr(paths, "application_root", lambda home: (local, True))
    (local / "conf").mkdir()
    (local / "conf/config.jsonc").write_text(
        json.dumps({"remote": {"host": "alias"}, "ssh": json.loads(config.read_text())["ssh"]})
    )
    (remote / "new").touch()
    (local / "old").write_text("keep")
    monkeypatch.setattr("sys.argv", ["few-sync", "pull", "--force"])
    assert cli.main() == 1
    assert "active backup" in capsys.readouterr().err
    assert (local / "old").read_text() == "keep"
    assert not (local / "new").exists()


def test_unexcluded_checkout_push_with_backup(trees, monkeypatch):
    from few_sync import paths

    local, remote, config = trees
    monkeypatch.setattr(paths, "application_root", lambda home: (local, True))
    (local / "conf").mkdir()
    (local / "conf/config.jsonc").write_text(
        json.dumps({"remote": {"host": "alias"}, "ssh": json.loads(config.read_text())["ssh"]})
    )
    (local / "data").mkdir()
    (local / "data/file").write_text("new")
    (remote / "data").mkdir()
    (remote / "data/file").write_text("original")
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--force"])
    assert cli.main() == 0
    assert (remote / "data/file").read_text() == "new"
    assert (remote / "conf/config.jsonc").is_file()
    (folder,) = (local / "data/backups").glob("[0-9]*")
    assert set(backups.read(folder)["manifest"]) == {"data", "data/file"}
    assert (folder / "files/data/file").read_text() == "original"


@pytest.mark.parametrize(("answer", "expected"), [("", "user@alias"), ("alias", "alias")])
def test_dynamic_host_for_new_marker(trees, answer, expected):
    local, remote, config = trees
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    settings = json.loads(config.read_text())
    settings["remote"] = {"host": "user@alias"}
    settings["exclude"].append("/cache/log")
    config.write_text(json.dumps(settings))
    (local / ".gitignore").write_text("cache/log\n.git\n.few-sync.jsonc\n*.bak\n")
    (local / ".gitignore").chmod(0o600)
    result = assisted("push", answers=f"{answer}\n{remote}\ny\n")
    assert result.returncode == 0, result.stderr
    assert "SSH host [user@alias]" in result.stdout
    assert "Redundant rules: 3" in result.stdout and "Line 4" in result.stdout
    assert "Import these exclusions?" not in result.stdout
    overrides = {"path": str(remote)}
    if expected != "user@alias":
        overrides["host"] = expected
    assert json.loads(marker.read_text()) == {"remote": overrides}
    settings["remote"]["host"] = "other"
    config.write_text(json.dumps(settings))
    original = marker.read_bytes()
    assert run("push", "--dry-run").returncode == (0 if answer else 1)
    assert marker.read_bytes() == original


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("backup", [False, True])
def test_special_files_and_excluded_tree(trees, direction, backup):
    local, remote, config = trees
    settings = json.loads(config.read_text())
    settings["backups"]["enabled"] = backup
    config.write_text(json.dumps(settings))
    store = config.parent.parent / "data/backups"
    source, dest = (local, remote) if direction == "push" else (remote, local)
    for tree in (local, remote):
        for directory in (tree / ".generated", tree / "build"):
            directory.mkdir()
            os.mkfifo(directory / "pipe")
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(directory / "socket"))
        (tree / "build").chmod(0)
    (source / "file").write_text("new")
    (dest / "file").write_text("original")
    (dest / "obsolete").write_text("removed")
    try:
        preview = run(direction, "--force", "--dry-run")
        assert preview.returncode == 0 and "deleting" in preview.stdout
        assert (dest / "file").read_text() == "original" and (dest / "obsolete").exists()
        assert not store.exists() and not manifest.BASE.exists()
        result = run(direction, "--force")
        assert result.returncode == 0, result.stderr
        assert (dest / "file").read_text() == "new" and not (dest / "obsolete").exists()
        for tree in (local, remote):
            assert (tree / ".generated/pipe").is_fifo()
            assert (tree / ".generated/socket").is_socket()
        if backup:
            (folder,) = store.glob("[0-9]*")
            assert backups.read(folder)["state"] == "complete"
            assert (folder / "files/file").read_text() == "original"
            assert (folder / "files/obsolete").read_text() == "removed"
        else:
            assert not list(store.glob("[0-9]*"))
    finally:
        for tree in (local, remote):
            (tree / "build").chmod(0o700)


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_special_only_source_requires_confirmation(trees, direction):
    local, remote, config = trees
    settings = json.loads(config.read_text())
    settings["exclude"] = []
    config.write_text(json.dumps(settings))
    marker = local / ".few-sync.jsonc"
    project = json.loads(marker.read_text())
    project["exclude"] = []
    marker.write_text(json.dumps(project))
    source, dest = (local, remote) if direction == "push" else (remote, local)
    os.mkfifo(source / "pipe")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(source / "socket"))
        (dest / "only").touch()
        result = assisted(direction, answers="n\n")
        assert result.returncode == 1 and "Empty source" in result.stdout
        assert (dest / "only").exists()


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_specials_moved_into_backup_are_preserved(enabled, direction):
    local, remote, store = enabled
    source, dest = (local, remote) if direction == "push" else (remote, local)
    (source / "file").touch()
    (dest / "obsolete").write_text("old")
    os.mkfifo(dest / "pipe")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(dest / "socket"))
        result = run(direction)
    assert result.returncode != 0 and "Special file" in result.stderr
    assert "Traceback" not in result.stderr
    (folder,) = store.glob("[0-9]*")
    record = json.loads((folder / "metadata.json").read_text())
    assert record["state"] == "incomplete"
    files = (Path(record["stage"]) if direction == "push" else folder) / "files"
    assert (files / "pipe").is_fifo() and (files / "socket").is_socket()
    assert (files / "obsolete").read_text() == "old"


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_project_filesystem_boundary(trees, direction):
    local, remote, _ = trees
    source, dest = (local, remote) if direction == "push" else (remote, local)
    mount = source / "mount"
    mount.mkdir()
    (source / "file").touch()
    if not shutil.which("unshare") or not shutil.which("mount"):
        pytest.skip("No isolated mount support")
    result = subprocess.run(
        [
            "unshare",
            "-Ur",
            "-m",
            "sh",
            "-c",
            'mount -t tmpfs tmpfs "$1" || exit 77; touch "$1/hidden" && few-sync "$2"',
            "sh",
            str(mount),
            direction,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 77 or result.stderr.startswith("unshare:"):
        pytest.skip("Cannot mount tmpfs in a private namespace")
    assert result.returncode == 0, result.stderr
    assert (dest / "file").exists() and not (dest / "mount/hidden").exists()


@pytest.mark.parametrize("choice", ["", "remote/", "~/remote", "absolute"])
def test_inherited_bootstrap(trees, monkeypatch, choice):
    local, remote, config = trees
    parent = local.parent / "parent"
    parent.mkdir()
    local = local.rename(parent / remote.name)
    monkeypatch.chdir(local)
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    ssh = Path(json.loads(config.read_text())["ssh"])
    ssh.write_text(ssh.read_text().replace("exec /bin/sh", f'export HOME="{remote.parent}"\nexec /bin/sh'))
    if choice == "absolute":
        choice = str(remote)
    (remote / "file").touch()
    result = assisted("pull", answers=f"\n{choice}\ny\n")
    assert result.returncode == 0, result.stderr
    assert json.loads(marker.read_text()) == {}
    assert (local / "file").exists()
    assert run("push", "--dry-run").returncode == 0


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_inherited_backup_and_cleanup(enabled, monkeypatch, direction):
    local, remote, store = enabled
    parent = local.parent / "parent"
    parent.mkdir()
    local = local.rename(parent / "demo")
    monkeypatch.chdir(local)
    target = remote.parent / local.name
    target.mkdir()
    config = store.parent.parent / "conf/config.jsonc"
    settings = json.loads(config.read_text())
    settings["remote"] = {"host": "alias", "root": str(target.parent)}
    config.write_text(json.dumps(settings))
    marker = local / ".few-sync.jsonc"
    marker.write_text("{}")
    (target / "file").write_text("remote")
    (local / "file").write_text("local")
    result = run(direction, "--force", "--dry-run")
    assert result.returncode == 0 and f"alias:{target}" in result.stdout
    assert not store.exists()
    result = run(direction, "--force")
    assert result.returncode == 0, result.stderr
    (folder,) = store.glob("[0-9]*")
    record = backups.read(folder)
    assert record["destination" if direction == "push" else "source"] == {"host": "alias", "path": str(target)}
    assert marker.read_text() == "{}"
    cleanup = run("backups", "clean", "--transient", "--dry-run")
    assert cleanup.returncode == 0 and f"alias ({target})" in cleanup.stderr


@pytest.mark.parametrize("change", ["global", "marker"])
def test_revalidate_inheritance(trees, monkeypatch, change, capsys):
    local, remote, config = trees
    marker = local / ".few-sync.jsonc"
    marker.write_text("{}")
    parent = local.parent / "parent"
    parent.mkdir()
    local = local.rename(parent / "demo")
    monkeypatch.chdir(local)
    marker = local / marker.name
    target = remote.parent / local.name
    target.mkdir()
    settings = json.loads(config.read_text())
    settings["remote"]["root"] = str(target.parent)
    config.write_text(json.dumps(settings))
    (target / "keep").touch()

    def confirm(prompt):
        assert "Empty source" in prompt
        if change == "global":
            settings["remote"]["host"] = "alias"
            config.write_text(json.dumps(settings))
        else:
            marker.write_text(json.dumps({"remote": {"path": str(target)}}))
        return "y"

    monkeypatch.setattr("builtins.input", confirm)
    monkeypatch.setattr("sys.argv", ["few-sync", "push"])
    assert cli.main() == 1
    assert "Configuration changed" in capsys.readouterr().err
    assert (target / "keep").is_file()


@pytest.mark.parametrize("host", ["", "alias"])
def test_initial_pull_import_inherited_path(trees, monkeypatch, host):
    local, remote, config = trees
    settings = json.loads(config.read_text())
    settings["remote"]["root"] = str(remote.parent)
    config.write_text(json.dumps(settings))
    (remote / ".gitignore").write_text("skip\n")
    (remote / "skip").touch()
    monkeypatch.chdir(Path.home())
    result = assisted("pull", answers=f"{host}\n{remote.name}\n\n\n")
    assert result.returncode == 0, result.stderr
    target = Path.home() / remote.name
    assert (target / "skip").is_file()
    expected = {"exclude": ["skip"]}
    if host:
        expected["remote"] = {"host": host}
    assert json.loads((target / ".few-sync.jsonc").read_text()) == expected


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("unsafe", [False, True])
def test_native_exclusions_and_backups(enabled, direction, unsafe):
    local, remote, store = enabled
    config = store.parent.parent / "conf/config.jsonc"
    config.write_text(json.dumps({**json.loads(config.read_text()), "unsafe": unsafe}))
    source, dest = (local, remote) if direction == "push" else (remote, local)
    marker = ".few-sync.jsonc"
    old_marker = (dest / marker).read_bytes() if direction == "pull" else b"old"
    (dest / marker).write_bytes(old_marker)
    (source / ".git").write_text("gitdir: updated")
    (dest / ".git").write_text("gitdir: old")
    (dest / "nested/.git").mkdir(parents=True)
    (dest / "nested/.git/data").write_text("deleted")
    (dest / "nested" / marker).write_text("deleted")
    (source / "nested").mkdir()
    (source / "file").touch()
    preview = run(direction, "--force", "--dry-run")
    assert preview.returncode == 0, preview.stderr
    assert (dest / marker).read_bytes() == old_marker
    assert (dest / ".git").read_text() == "gitdir: old"
    assert (".git" in preview.stdout) == unsafe
    result = run(direction, "--force")
    assert result.returncode == 0, result.stderr
    assert (dest / "file").is_file()
    if not unsafe:
        assert (dest / marker).read_bytes() == old_marker
        assert (dest / ".git").read_text() == "gitdir: old"
        assert (dest / "nested/.git/data").is_file()
        assert (dest / "nested" / marker).is_file()
        assert not list(store.glob("[0-9a-f]*"))
        return
    assert (dest / ".git").read_text() == "gitdir: updated"
    assert not (dest / "nested/.git").exists()
    assert not (dest / "nested" / marker).exists()
    if direction == "pull":
        assert not (local / marker).exists()
    else:
        assert (dest / marker).read_bytes() == (source / marker).read_bytes()
    (folder,) = store.glob("[0-9a-f]*")
    assert (folder / "files" / marker).read_bytes() == old_marker
    assert (folder / "files/.git").read_text() == "gitdir: old"
    assert (folder / "files/nested/.git/data").read_text() == "deleted"
    assert (folder / "files/nested" / marker).read_text() == "deleted"


@pytest.mark.parametrize("entry", [".git", ".few-sync.jsonc"])
def test_unsafe_only_native_source(trees, entry):
    local, remote, config = trees
    config.write_text(json.dumps({**json.loads(config.read_text()), "unsafe": True}))
    (remote / entry).write_text("{}")
    (local / "extra").touch()
    result = run("pull", "--force")
    assert result.returncode == 0, result.stderr
    assert (local / entry).read_text() == "{}"
    assert not (local / "extra").exists()


def test_unsafe_user_exclusions(trees):
    local, remote, config = trees
    config.write_text(json.dumps({**json.loads(config.read_text()), "unsafe": True, "exclude": [".git"]}))
    marker = local / ".few-sync.jsonc"
    marker.write_text(json.dumps({**json.loads(marker.read_text()), "exclude": [marker.name]}))
    (remote / ".git").mkdir()
    (remote / marker.name).write_text("{}")
    (local / ".git").write_text("keep")
    (local / "extra").touch()
    result = run("pull", "--force")
    assert result.returncode != 0 and "Empty source" in result.stdout
    (remote / "file").touch()
    result = run("pull", "--force")
    assert result.returncode == 0, result.stderr
    assert (local / ".git").read_text() == "keep"
    assert json.loads(marker.read_text())["exclude"] == [marker.name]
    assert not (local / "extra").exists()
    assert "Default  .git, .few-sync.jsonc (disabled)" in run("inspect").stdout


@pytest.mark.parametrize("change", ["none", "replace", "delete"])
def test_unsafe_initial_pull_import(trees, monkeypatch, change):
    local, remote, config = trees
    config.write_text(json.dumps({**json.loads(config.read_text()), "unsafe": True}))
    parent = Path.home()
    settings = json.loads(config.read_text())
    settings["remote"]["root"] = str(remote.parent)
    config.write_text(json.dumps(settings))
    monkeypatch.chdir(parent)
    (remote / ".gitignore").write_text(".git\n.few-sync.jsonc\n*.tmp\n")
    marker = parent / remote.name / ".few-sync.jsonc"
    original = transfer.run

    def change_after_pull(command):
        status = original(command)
        if change != "none":
            marker.unlink()
            if change == "replace":
                marker.write_text("{}")
        return status

    monkeypatch.setattr(transfer, "run", change_after_pull)
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    answers = iter(["alias", remote.name, "y", "y"])
    monkeypatch.setattr("builtins.input", lambda question: next(answers))
    assert cli.main() == 0
    if change == "delete":
        assert not marker.exists()
    elif change == "replace":
        assert marker.read_text() == "{}"
    else:
        assert json.loads(marker.read_text())["exclude"] == [".git", ".few-sync.jsonc"]


def test_unsafe_empty_source_protects_marker_only_destination(trees):
    local, remote, config = trees
    config.write_text(json.dumps({**json.loads(config.read_text()), "unsafe": True}))
    marker = local / ".few-sync.jsonc"
    result = run("pull")
    assert result.returncode != 0 and "Empty source" in result.stdout
    assert marker.is_file()


def test_unsafe_import_before_push(trees, monkeypatch):
    local, remote, config = trees
    config.write_text(json.dumps({**json.loads(config.read_text()), "unsafe": True}))
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    (local / ".gitignore").write_text(".git\n.few-sync.jsonc\n.git\n")
    (local / ".git").mkdir()
    (local / ".git/data").touch()
    monkeypatch.setattr("sys.argv", ["few-sync", "push"])
    answers = iter(["alias", str(remote), "y", "y"])
    monkeypatch.setattr("builtins.input", lambda question: next(answers))
    assert cli.main() == 0
    assert json.loads(marker.read_text())["exclude"] == [".git", marker.name]
    assert not (remote / ".git").exists()
    assert not (remote / marker.name).exists()


@pytest.mark.parametrize(
    "args",
    [
        ["pull", "--remove"],
        ["push", "--remove", "--force"],
        ["push", "--project", "other", "--remove"],
    ],
)
def test_remove_incompatible(trees, args):
    assert run(*args).returncode == 2
    assert trees[1].is_dir()


@pytest.mark.parametrize("answer", ["", "\n", "n\n", "no\n", "y\n"])
def test_remove_confirmation(enabled, answer):
    local, remote, store = enabled
    marker = local / ".few-sync.jsonc"
    original = marker.read_bytes()
    (local / "keep").write_text("local")
    (remote / ".git").mkdir()
    (remote / ".git/hidden").touch()
    (remote / ".few-sync.jsonc").touch()
    (remote / "excluded.tmp").touch()
    (remote / "link").symlink_to(local)
    manifest.BASE.mkdir()
    (manifest.BASE / "stage").touch()
    preview = run("push", "--remove", "--dry-run")
    assert preview.returncode == 0 and "[y/N]" not in preview.stdout
    assert (remote / ".git/hidden").exists() and not store.exists()
    result = subprocess.run(["few-sync", "push", "--remove"], input=answer, text=True, capture_output=True)
    assert f"user@alias:{remote}" in result.stdout
    assert "irreversible" in result.stdout and "No backup" in result.stdout and "[y/N]" in result.stdout
    assert result.returncode == (0 if answer == "y\n" else 1), result.stderr
    assert remote.exists() == (answer != "y\n")
    assert marker.read_bytes() == original and (local / "keep").read_text() == "local"
    assert not store.exists() and (manifest.BASE / "stage").exists()
    if not remote.exists():
        absent = run("push", "--remove")
        assert absent.returncode == 0 and "absent" in absent.stdout and "[y/N]" not in absent.stdout
        assert not remote.exists()


def test_remove_interactive_presentation(enabled, monkeypatch, capsys):
    import sys

    _, remote, _ = enabled
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    monkeypatch.setattr(sys, "argv", ["few-sync", "push", "--remove"])
    assert cli.main() == 0
    assert capsys.readouterr().out == (
        f"\033[36m🧹 Remote project: user@alias:{remote}\033[0m\n"
        "\033[33m⚠️ Deletion is irreversible. No backup will be created.\033[0m\n"
        "\033[32m✅ Remote project removed.\033[0m\n"
    )
    assert not remote.exists()


@pytest.mark.parametrize("change", ["marker", "config", "parent", "target"])
def test_remove_changed(trees, monkeypatch, change):
    local, remote, config = trees
    parent = local.parent / "folder"
    parent.mkdir()
    remote = remote.rename(parent / "remote")
    marker = local / ".few-sync.jsonc"
    marker.write_text(json.dumps({"remote": {"path": str(remote)}}))

    def answer(prompt):
        if change == "marker":
            marker.write_text("{}")
        elif change == "config":
            config.write_text("{}")
        elif change == "parent":
            old = parent.rename(parent.with_name("old"))
            parent.mkdir()
            (old / remote.name).rename(remote)
        else:
            remote.rename(remote.with_name("old"))
            remote.mkdir()
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--remove"])
    assert cli.main() == 1
    assert remote.is_dir()


@pytest.mark.parametrize("missing", ["config", "marker"])
def test_remove_requires_configuration(trees, missing):
    local, remote, config = trees
    (config if missing == "config" else local / ".few-sync.jsonc").unlink()
    result = run("push", "--remove")
    assert result.returncode == 1 and "[y/N]" not in result.stdout
    assert remote.exists()


@pytest.mark.parametrize("target", ["/", "/usr", "home", "stage", "link", ".git", ".few-sync-internal"])
def test_remove_unsafe(trees, target):
    local, remote, _ = trees
    (remote / "link").symlink_to(local)
    paths = {"home": Path.home(), "stage": manifest.BASE}
    path = paths.get(target, remote / target)
    (local / ".few-sync.jsonc").write_text(json.dumps({"remote": {"path": str(path)}}))
    result = run("push", "--remove", "--dry-run")
    assert result.returncode == 1 and "absent" not in result.stdout


def test_remove_mount_boundary(trees, monkeypatch):
    _, remote, _ = trees
    (remote / "keep").touch()
    mount = remote / "mounted"
    mount.mkdir()
    state = manifest.root_state(remote, remote=True, removal=True)
    monkeypatch.setattr(manifest, "mount_id", lambda fd: str(os.fstat(fd).st_ino == mount.stat().st_ino))
    with pytest.raises(ValueError, match="Filesystem boundary"):
        manifest.remove_project(remote, state)
    assert (remote / "keep").exists() and mount.exists()


def test_remove_ssh_error(trees):
    _, remote, config = trees
    Path(json.loads(config.read_text())["ssh"]).write_text("#!/bin/sh\nexit 255\n")
    result = run("push", "--remove")
    assert result.returncode == 1 and "SSH exit 255" in result.stderr and remote.exists()


def test_remove_inherited_path(trees):
    local, remote, config = trees
    settings = json.loads(config.read_text())
    settings["remote"] = {"host": "alias", "root": "~/projects"}
    settings["unsafe"] = True
    config.write_text(json.dumps(settings))
    project = local.rename(local.parent / "project")
    os.chdir(project)
    (project / ".few-sync.jsonc").write_text("{}")
    target = Path.home() / "projects/project"
    result = run("push", "--remove")
    assert result.returncode == 0 and "absent" in result.stdout
    assert not target.parent.exists()
    target.parent.mkdir()
    remote.rename(target)
    result = run("push", "--remove", "--dry-run")
    assert result.returncode == 0 and f"alias:{target}" in result.stdout and target.exists()


def test_remove_permission_failure(trees, monkeypatch, capsys):
    _, remote, _ = trees
    (remote / "keep").touch()
    original = transfer.remote_script

    def denied(action, stage, *args):
        script = original(action, stage, *args)
        if action == "remove-project":
            return script.replace("os.unlink(name, dir_fd=base)", "raise PermissionError('denied')")
        return script

    monkeypatch.setattr(transfer, "remote_script", denied)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr("sys.argv", ["few-sync", "push", "--remove"])
    assert cli.main() == 1
    assert "partial" in capsys.readouterr().err and (remote / "keep").exists()


@pytest.mark.parametrize("args", [["push"], ["push", "--remove"], ["pull", "--dry-run"]])
def test_home_requires_project(trees, monkeypatch, args):
    monkeypatch.chdir(Path.home())
    result = run(*args)
    assert result.returncode == 1 and "project directory" in result.stderr
    assert not result.stdout
    assert not (Path.home() / ".few-sync.jsonc").exists()


@pytest.mark.parametrize(
    "answers", ["", "\n", "\n\n", "\n.", "\n..", "\n.git", "\n/a", "\na/b", "\na/", "\n~/a", "\na;id", "\na\\b"]
)
def test_home_import_rejected(trees, monkeypatch, answers):
    _, _, config = trees
    monkeypatch.chdir(Path.home())
    before = config.read_bytes()
    result = assisted("pull", answers=answers)
    assert result.returncode == 1
    assert config.read_bytes() == before
    assert list(Path.home().iterdir()) == [Path.home() / ".config"]


@pytest.mark.parametrize("kind", ["file", "directory", "marker", "symlink", "dangling"])
def test_home_import_existing(trees, monkeypatch, kind):
    local, remote, config = trees
    monkeypatch.chdir(Path.home())
    target = Path.home() / remote.name
    if kind == "file":
        target.touch()
    elif kind in ("directory", "marker"):
        target.mkdir()
        if kind == "marker":
            (target / ".few-sync.jsonc").write_text("invalid")
    else:
        target.symlink_to(local if kind == "symlink" else target.parent / "missing")
    config.unlink()
    monkeypatch.setenv("PATH", str(local.parent / "bin"))
    result = assisted("pull", answers=f"\nalias\n\n{remote.name}\n")
    assert result.returncode == 1 and "already exists" in result.stderr
    assert not config.exists()
    assert os.path.lexists(target)


def test_home_import_missing_remote(trees, monkeypatch):
    _, remote, config = trees
    monkeypatch.chdir(Path.home())
    remote.rmdir()
    ssh = Path(json.loads(config.read_text())["ssh"])
    ssh.rename(remote.parent / "ssh")
    monkeypatch.setenv("PATH", f"{remote.parent}:{os.environ['PATH']}")
    config.unlink()
    result = assisted("pull", answers="\nalias\n\nmissing\n")
    assert result.returncode == 1 and "does not exist" in result.stderr
    assert "Initialize project" not in result.stdout
    assert not config.exists() and not (Path.home() / "missing").exists()


def test_home_import_default_root(trees, monkeypatch):
    _, remote, config = trees
    monkeypatch.chdir(Path.home())
    ssh = Path(json.loads(config.read_text())["ssh"])
    ssh.write_text(ssh.read_text().replace("exec /bin/sh", f'export HOME="{remote.parent}"\nexec /bin/sh'))
    ssh.rename(remote.parent / "ssh")
    monkeypatch.setenv("PATH", f"{remote.parent}:{os.environ['PATH']}")
    config.unlink()
    (remote / "file").touch()
    preferences = f"n\nalias\n\n{remote.name}\n"
    target = Path.home() / remote.name
    for refusal in ("", "n\n"):
        result = assisted("pull", answers=preferences + refusal)
        assert result.returncode == 1 and result.stdout.endswith("Initialize project? [Y/n] ")
        assert str(target) in result.stdout and str(remote) in result.stdout
        assert not target.exists() and not config.exists()
    result = assisted("pull", answers=preferences + "\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("[Y/n]") == 2 and "[y/N]" not in result.stdout
    assert "Remote project name:" in result.stdout
    assert str(target) in result.stdout and str(remote) in result.stdout
    assert (target / "file").exists()
    assert json.loads((target / ".few-sync.jsonc").read_text()) == {}
    assert json.loads(config.read_text())["remote"] == {"host": "alias"}


def test_home_import_exclusive_creation(trees, monkeypatch):
    _, remote, config = trees
    monkeypatch.chdir(Path.home())
    settings = json.loads(config.read_text())
    settings["remote"]["root"] = str(remote.parent)
    config.write_text(json.dumps(settings))
    target = Path.home() / remote.name
    mkdir = Path.mkdir

    def race(path, *args, **kwargs):
        if path == target:
            mkdir(path)
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", race)
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    answers = iter(["", remote.name, "y"])
    monkeypatch.setattr("builtins.input", lambda question: next(answers))
    assert cli.main() == 1
    assert list(target.iterdir()) == []


def test_home_import_inaccessible_target(trees, monkeypatch, capsys):
    _, remote, _ = trees
    monkeypatch.chdir(Path.home())
    target = Path.home() / remote.name
    lstat = Path.lstat

    def inaccessible(path):
        if path == target:
            raise PermissionError("Cannot inspect target")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", inaccessible)
    monkeypatch.setattr(transfer, "connection", lambda *args: pytest.fail("Unexpected SSH connection"))
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    answers = iter(["", remote.name, "y"])
    monkeypatch.setattr("builtins.input", lambda question: next(answers))
    assert cli.main() == 1
    assert "Cannot inspect target" in capsys.readouterr().err

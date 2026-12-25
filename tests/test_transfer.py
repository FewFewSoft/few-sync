import json
import os
import shutil
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from few_sync import backups, cli, manifest


@pytest.fixture
def trees(tmp_path, monkeypatch):
    local = tmp_path / "local ; $(touch injected)"
    remote = tmp_path / "remote"
    local.mkdir(mode=0o700)
    remote.mkdir(mode=0o700)
    monkeypatch.chdir(local)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config = tmp_path / "home/few-sync/conf/config.jsonc"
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
    config.write_text(json.dumps({"ssh": str(ssh), "exclude": ["*.tmp"], "backups": {"enabled": False}}))
    (local / ".few-sync.jsonc").write_text(
        json.dumps({"remote": {"host": "user@alias", "path": str(remote)}, "exclude": ["build/"]})
    )
    return local, remote, config


def older_copy(folder, state="complete"):
    record = backups.read(folder)
    record.update(id=uuid.uuid4().hex, date="2020-01-01T00:00:00+00:00")
    copy = folder.parent / backups.backup_name(record)
    shutil.copytree(folder, copy)
    backups.write(copy, record, state)
    return copy


def run(*args):
    return subprocess.run(["few-sync", *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("target", ["home", "storage", "ancestor"])
def test_unsafe_remote_root(enabled, monkeypatch, direction, target):
    local, remote, store = enabled
    monkeypatch.setenv("HOME", str(remote))
    path = {"home": remote, "storage": store.parent.parent, "ancestor": local.parent}[target]
    (local / ".few-sync.jsonc").write_text(json.dumps({"remote": {"host": "alias", "path": str(path)}}))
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
    assert "timestamps" in preview.stderr
    result = run(direction)
    assert result.returncode == 0, result.stderr
    assert not (dest / "only").exists()
    assert (dest / "newer").read_text() == "newer"
    assert (dest / "file").read_text() == "data"
    assert (dest / "link").readlink() == Path("../outside")
    assert run(direction, "--force").returncode == 0
    assert (dest / "newer").read_text() == "old"
    assert not (dest / "only").exists()
    assert (dest / "build/old").exists()
    for name in ("nested/.git", "nested/.ssh/key", "nested/.few-sync.jsonc", "a.tmp"):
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


def test_remote_device_boundary(trees, monkeypatch):
    from few_sync import manifest

    _, remote, _ = trees
    mount = remote / "mount"
    mount.mkdir()
    original = Path.lstat

    def device_boundary(path):
        info = original(path)
        if path == mount:
            values = list(info)
            values[2] += 1
            return os.stat_result(values)
        return info

    monkeypatch.setattr(Path, "lstat", device_boundary)
    monkeypatch.setattr("sys.argv", ["python3", "check", str(remote)])
    with pytest.raises(ValueError, match="Filesystem boundary"):
        manifest.remote()


def test_preflight(trees):
    local, remote, _ = trees
    for tree in (local, remote):
        fifo = tree / "pipe"
        os.mkfifo(fifo)
        assert "pecial file" in run("pull").stderr
        fifo.unlink()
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


@pytest.mark.parametrize("path", ["/srv/../data", "/srv/x;touch", "/srv/$(id)", "/srv/.ssh"])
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
            {"backups": {"enabled": False}, "ssh": str(local.parent / 'mock "ssh" ; false'), "rsync": str(failed)}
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
    (folder,) = (local.parent / "home/few-sync/data/backups").glob("[0-9a-f]*")
    assert (folder / "files/changed").read_text() == "newer"
    assert (folder / "files/only").exists()
    assert json.loads((folder / "metadata.json").read_text())["state"] == "complete"


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.skipif(not shutil.which("rsync"), reason="rsync unavailable")
def test_protected_type_conflicts(trees, direction):
    local, remote, _ = trees
    source, dest = (local, remote) if direction == "push" else (remote, local)
    for name in (".git", ".ssh", ".few-sync.jsonc", "private.tmp"):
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
    config.write_text(json.dumps({"exclude": [pattern]}))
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
    for name in (".git", ".ssh", ".few-sync.jsonc"):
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
    for name in (".git", ".ssh", ".few-sync.jsonc"):
        assert (dest / "nested" / name).readlink() == outside
        assert not (dest / "other/nested" / name).exists()


@pytest.fixture
def enabled(trees):
    local, remote, config = trees
    settings = json.loads(config.read_text())
    settings["backups"] = {"enabled": True, "retention": 1}
    config.write_text(json.dumps(settings))
    return local, remote, local.parent / "home/few-sync/data/backups"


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
    folder, record = backups.begin(store, source, destination, True)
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
        folder, record = backups.begin(store, source, destination, True)
        record["date"] = f"2026-12-25T12:05:30.{fraction}000+00:00"
        record["id"] = prefix * 8 + record["id"][8:]
        record["stage"] = str(remote.parent / f".few-sync-{record['id']}")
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
    result = run("backups", "clean", "--apply")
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
    assert "Would remove" in run("backups", "clean").stderr
    assert old.exists()
    assert run("backups", "clean", "--apply").returncode == 0
    assert not old.exists() and latest.exists()
    assert (outside / "keep").exists()
    assert len(list(store.glob("[0-9a-f]*"))) == 4


def test_lock(enabled):
    from few_sync.backups import lock

    local, _, store = enabled
    with lock(store, {"host": "local", "path": str(local)}):
        assert "busy" in run("pull").stderr
        assert "busy" in run("backups", "clean", "--apply").stderr


@pytest.mark.parametrize("failure", ["corrupt", "interrupt", "error"])
def test_preservation(enabled, monkeypatch, failure):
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
    assert stage == remote.parent / f".few-sync-{record['id']}"
    assert (stage / "a").read_text() == "original"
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
    assert (Path(record["stage"]) / "a").read_text() == "original"
    assert (folder / "files/a").read_text() == "original"


def test_missing_backup_detected(enabled, monkeypatch):
    from few_sync import transfer

    local, remote, store = enabled
    (local / "a").write_text("original")
    (remote / "a").write_text("new")
    original = transfer.run

    def omit(command):
        status = original(command)
        (next(store.glob("[0-9a-f]*")) / "files/a").unlink()
        return status

    monkeypatch.setattr(transfer, "run", omit)
    monkeypatch.setattr("sys.argv", ["few-sync", "pull", "--force"])
    assert cli.main() == 1
    (folder,) = store.glob("[0-9a-f]*")
    assert json.loads((folder / "metadata.json").read_text())["state"] == "incomplete"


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
    assert run("backups", "clean", "--apply").returncode == 0
    assert len(list(store.glob("[0-9a-f]*"))) == 4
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
    retained = Path(record["stage"]) if direction == "push" else folder / "files"
    assert (retained / "a").read_text() == "old"


def test_disable_preserves_history(enabled):
    local, remote, store = enabled
    (local / "a").write_text("first")
    (remote / "a").write_text("second")
    assert run("push", "--force").returncode == 0
    (folder,) = store.glob("[0-9a-f]*")
    record = json.loads((folder / "metadata.json").read_text())
    assert record["state"] == "complete"
    assert not Path(record["stage"]).exists()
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
            folder, record = backups.begin(store, source, destination, True)
            (folder / "files/link").symlink_to(local, target_is_directory=True)
            record["manifest"] = manifest.inventory(folder / "files")
            record["date"] = f"{year}-01-01T00:00:00+00:00"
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
    preview = run("backups", "clean")
    assert preview.returncode == 0
    assert all(str(folder) in preview.stderr and folder.exists() for folder in old)
    assert all(str(folder) not in preview.stderr for folder in latest)
    assert run("backups", "clean", "--apply").returncode == 0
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
    assert str(folder) in result.stdout and '"incomplete"' in result.stdout
    assert str(pending) in result.stdout and '"pending"' in result.stdout
    assert all(str(path) in result.stderr and str(path) not in result.stdout for path in invalid)
    assert run("backups", "clean", "--apply").returncode == 0
    assert all(path.exists() for path in [folder, pending, *invalid])
    assert json.loads(outside.read_text())["id"] == data["id"]


def assisted(*args, answers=""):
    return subprocess.run(["few-sync", *args], input=answers, capture_output=True, text=True, check=False)


@pytest.mark.parametrize("requested", ["push", "pull"])
@pytest.mark.parametrize("missing", ["local", "remote", "both"])
def test_assisted_bootstrap(trees, monkeypatch, requested, missing):
    local, remote, config = trees
    parent = local.parent / "parent"
    parent.mkdir()
    monkeypatch.chdir(parent)
    local.rename(parent / remote.name)
    local = parent / remote.name
    marker = local / ".few-sync.jsonc"
    marker.unlink()
    if missing != "remote":
        local.rmdir()
    if missing != "local":
        remote.rmdir()
    if missing != "both":
        source, destination = (remote, local) if missing == "local" else (local, remote)
        (source / "data").write_text("original")
        (source / ".git").write_text("private")
        (source / "hidden.tmp").touch()
    ssh = Path(json.loads(config.read_text())["ssh"])
    ssh.write_text(ssh.read_text().replace("exec /bin/sh", f'export HOME="{remote.parent}"\nexec /bin/sh'))
    args = [requested, "--project", "~/remote"]
    answers = "alias\n"
    for refusal in ("", "n\n"):
        result = assisted(*args, answers=answers + refusal)
        assert result.returncode == 1
        assert str(local) in result.stdout and str(remote) in result.stdout
        assert not marker.exists()
        assert local.exists() == (missing == "remote")
        assert remote.exists() == (missing == "local")
    result = assisted(*args, answers=answers + "y\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("[y/N]") == 1
    assert json.loads(marker.read_text())["remote"] == {"host": "alias", "path": str(remote)}
    assert not (remote / marker.name).exists()
    if missing == "both":
        assert "without transfer" in result.stdout
        assert list(local.iterdir()) == [marker] and not list(remote.iterdir())
        return
    direction = "pull" if missing == "local" else "push"
    assert f"Initial {direction}" in result.stdout
    assert ("Reversing" in result.stdout) == (direction != requested)
    assert (source / "data").read_text() == (destination / "data").read_text() == "original"
    assert not (destination / ".git").exists() and not (destination / "hidden.tmp").exists()
    assert (source / ".git").read_text() == "private"
    (destination / "data").write_text("next call")
    assert run("push" if direction == "pull" else "pull", "--project", str(remote), "--force").returncode == 0
    assert (source / "data").read_text() == "next call"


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
    for answers in ("n\n", "y\n", "y\n\n-bad\n/path\n", f"y\n\nalias\n{remote}\nn\n"):
        assert assisted("push", answers=answers).returncode == 1
        assert not config.exists() and not marker.exists()
    result = assisted("push", answers=f"y\n\nalias\n{remote}\ny\n")
    assert result.returncode == 0, result.stderr
    assert "Mirror push" in result.stdout
    assert json.loads(config.read_text())["backups"] == {"enabled": True, "retention": 10}
    assert (remote / "file").exists() and not (remote / "old").exists()
    assert list(config.parent.parent.glob("data/backups/*/files/old"))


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


def test_bootstrap_dry_run(trees):
    local, remote, config = trees
    remote.rmdir()
    result = run("pull", "--dry-run")
    assert result.returncode == 0 and "Initial push" in result.stdout and "[y/N]" not in result.stdout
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
    result = assisted("push", answers=f"alias\n{remote}\ny\n")
    assert result.returncode == 1 and "[y/N]" not in result.stdout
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
    if change == "appeared":
        remote.rmdir()
    answers = iter(["alias", str(remote)])

    def answer(prompt):
        if "[y/N]" not in prompt:
            return next(answers)
        if change == "replaced":
            remote.rename(remote.with_name("old"))
        if change == "marker":
            marker.write_text("concurrent")
        else:
            remote.mkdir()
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr("sys.argv", ["few-sync", "pull"])
    assert cli.main() == 1
    assert marker.exists() == (change == "marker")
    assert not list(remote.iterdir())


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


def test_project_option_checks_ancestor_marker(trees):
    local, remote, _ = trees
    nested = local / "child"
    nested.mkdir()
    (local / "file").touch()
    assert run("push", "--project", str(nested)).returncode == 1
    assert not list(remote.iterdir())
    assert run("push", "--delete").returncode == 2
    assert not list(remote.iterdir())
    assert run("push", "--project", str(remote)).returncode == 0
    assert (remote / "file").exists()


@pytest.mark.parametrize("kind", ["file", "link", "missing-parent", "nested", "storage", "unsafe-parent"])
def test_invalid_local_candidate(trees, kind, monkeypatch, tmp_path):
    local, remote, config = trees
    candidate = local.parent / "candidate"
    if kind == "file":
        candidate.touch()
    elif kind == "link":
        candidate.symlink_to(local)
    elif kind == "missing-parent":
        candidate /= "child"
    elif kind == "nested":
        candidate.mkdir()
        local.rename(candidate / "nested")
    elif kind == "storage":
        candidate = config.parent / "project"
    else:
        candidate.mkdir()
        candidate.chmod(0o777)
        candidate /= "child"
    target = tmp_path / "remote-parent" / candidate.name
    target.parent.mkdir(exist_ok=True)
    if kind == "missing-parent":
        candidate.parent.mkdir()
    monkeypatch.chdir(candidate.parent)
    if kind == "missing-parent":
        candidate.parent.rmdir()
    result = assisted("pull", "--project", str(target), answers="alias\ny\n")
    assert result.returncode == 1
    assert not (candidate / ".few-sync.jsonc").is_file() or kind == "link"
    assert not list(remote.iterdir())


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
    assert result.returncode == 1 and result.stdout.count("[y/N]") == 2
    assert (local / ".few-sync.jsonc").exists()
    assert (remote / "valuable").exists()


@pytest.mark.parametrize("value", ["work/demo", "~/work/demo", "absolute"])
@pytest.mark.parametrize("interactive", [False, True])
def test_remote_project_resolution(trees, monkeypatch, value, interactive):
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
    args = ["pull"] if interactive else ["push", "--project", value]
    root = local if interactive else local / "demo"
    marker = root / ".few-sync.jsonc"
    preview = run(*args, "--dry-run")
    assert preview.returncode == 1 and "SSH host" in preview.stderr
    assert not marker.exists() and not (local / "demo").exists()
    answers = f"alias\n{value}\ny\n" if interactive else "alias\ny\n"
    result = assisted(*args, answers=answers)
    assert result.returncode == 0, result.stderr
    assert ("Mirror pull" if interactive else "Initial pull") in result.stdout
    assert json.loads(marker.read_text())["remote"] == {"host": "alias", "path": str(target)}
    assert (root / "data").exists()
    assert run("pull", "--project", "~/work/demo", "--dry-run").returncode == 0
    other = home / "other/demo"
    other.parent.mkdir()
    other.mkdir()
    original = marker.read_bytes()
    assert run("push", "--project", "other/demo").returncode == 1
    assert marker.read_bytes() == original and not list(other.iterdir())
    child = root / "child"
    child.mkdir()
    monkeypatch.chdir(child)
    assert run("push", "--project", "other/demo").returncode == 1
    assert not (child / "demo").exists()
    assert run("pull", "--project", "work/demo", "--dry-run").returncode == 0


@pytest.mark.parametrize(
    "value", ["", "~", "~alice/test", "/", "a//b", "~//b", "a/../b", "./b", "x;id", "$(id)", ".ssh"]
)
def test_invalid_remote_project(trees, value):
    local, remote, _ = trees
    (local / ".few-sync.jsonc").unlink()
    for args, answers in [
        (["--project", value], "alias\ny\n"),
        ([], f"alias\n{value}\ny\n"),
    ]:
        assert assisted("pull", *args, answers=answers).returncode == 1
        assert not list(local.iterdir()) and not list(remote.iterdir())

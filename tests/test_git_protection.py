import subprocess
from pathlib import Path

import pytest

from few_sync import manifest, transfer
from few_sync.config import Endpoint, GlobalConfig


@pytest.fixture(autouse=True)
def isolated_cli(tmp_path, monkeypatch):
    # Exercise the transfer plan directly without the CLI installation fixture.
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture(params=["push", "pull"])
def mirror(tmp_path, request):
    local = tmp_path / "local"
    remote = tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    push = request.param == "push"
    source, dest = (local, remote) if push else (remote, local)

    def sync():
        command = transfer.plan(
            local,
            GlobalConfig(exclude=("*.tmp",)),
            Endpoint("alias", str(remote), ("build/",)),
            ["mock-ssh", "--", "alias"],
            "rsync",
            manifest.root_state(remote),
            push=push,
            dry_run=False,
            bootstrap=False,
            force=True,
        )
        # Replace only the SSH transport and its remote endpoint with a local path.
        remote_index = -1 if push else -2
        assert command[remote_index] == f"alias:{remote}/"
        command[remote_index] = f"{remote}/"
        command = [arg for arg in command if not arg.startswith(("--rsh=", "--rsync-path="))]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr

    return source, dest, sync


def test_source_git_links_are_neither_copied_nor_overwrite_metadata(mirror):
    source, dest, sync = mirror
    outside = source.parent / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("external")
    dangling = outside / "missing"
    (source / ".git").symlink_to(outside)
    (source / "nested").mkdir()
    (source / "nested/.git").symlink_to(dangling)
    (source / "external").mkdir()
    (source / "external/.git").symlink_to(outside)
    (source / "module").mkdir()
    pointer = "gitdir: ../.git/modules/module\n"
    (source / "module/.git").write_text(pointer)
    (source / "visible").touch()
    worktree = "gitdir: ../main/.git/worktrees/checkout\n"
    (dest / ".git").write_text(worktree)

    sync()

    assert (dest / "visible").is_file()
    assert (dest / ".git").read_text() == worktree
    for folder in ("nested", "external", "module"):
        assert (dest / folder).is_dir()
        assert not (dest / folder / ".git").exists(follow_symlinks=False)
    assert (source / ".git").readlink() == outside
    assert (source / "nested/.git").readlink() == dangling
    assert (source / "external/.git").readlink() == outside
    assert (source / "module/.git").read_text() == pointer
    assert (outside / "sentinel").read_text() == "external"


def test_destination_only_ancestor_retains_nested_git_metadata(mirror):
    source, dest, sync = mirror
    (source / "visible").touch()
    ancestor = dest / "obsolete"
    directory = ancestor / "repo/.git"
    directory.mkdir(parents=True)
    (directory / "sentinel").write_text("private")
    pointer = ancestor / "module/.git"
    pointer.parent.mkdir()
    pointer.write_text("gitdir: ../../.git/modules/module\n")
    link = ancestor / "linked/.git"
    link.parent.mkdir()
    target = Path("../../missing")
    link.symlink_to(target)
    (ancestor / "repo/stale").touch()
    (dest / "stale").touch()
    (dest / "keep.tmp").touch()
    (dest / "build").mkdir()

    sync()

    assert (directory / "sentinel").read_text() == "private"
    assert pointer.read_text() == "gitdir: ../../.git/modules/module\n"
    assert link.readlink() == target
    assert not (ancestor / "repo/stale").exists()
    assert not (dest / "stale").exists()
    assert (dest / "keep.tmp").is_file()
    assert (dest / "build").is_dir()

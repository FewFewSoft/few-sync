import json
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("editable", [False, True])
def test_installation_roots(install, editable):
    source, bin_dir, env = install(editable)
    home = Path(env["HOME"])
    cwd = source.parent / "other"
    cwd.mkdir()
    root = source if editable else home / ".config/few-sync"
    config = root / "conf/config.jsonc"
    backups = root / "data/backups"
    old = home / "few-sync"
    old.mkdir()
    (old / "keep").touch()

    def run(*args, answers="", directory=cwd):
        return subprocess.run(
            [bin_dir / "few-sync", *args], cwd=directory, env=env, input=answers, text=True, capture_output=True
        )

    for directory in (source, home / ".config/few-sync"):
        assert not (directory / "conf").exists()
        assert not (directory / "data").exists()
    refused = run("setup", answers="n\n")
    assert refused.returncode == 1 and str(config) in refused.stdout
    assert not config.parent.exists() and not backups.parent.exists()
    result = run("setup", answers="y\n\nalias\n")
    assert result.returncode == 0 and str(config) in result.stdout
    assert config.is_file() and backups.is_dir()
    assert str(backups) in run("inspect").stdout
    if editable:
        result = run("push", "--dry-run", directory=root)
        assert result.returncode == 1 and "Dry-run requires configuration" in result.stderr
        (root / ".few-sync.jsonc").write_text(json.dumps({"remote": {"host": "alias", "path": "/tmp/project"}}))
        assert f"{'Project root':21}  {root}" in run("inspect", directory=root / "src").stdout
    for directory in (root.parent, config.parent, backups, root / "data"):
        result = run("inspect", directory=directory)
        assert result.returncode == 0
        if editable and directory.is_relative_to(root):
            assert f"{'Project root':21}  {root}" in result.stdout
    if not editable:
        assert "Dry-run requires configuration" in run("push", "--dry-run", directory=root).stderr
    subprocess.run(["uv", "tool", "uninstall", "few-sync"], cwd=cwd, env=env, check=True)
    assert config.is_file() and backups.is_dir() and (old / "keep").is_file()


def test_inconsistent_editable_origin(install):
    source, bin_dir, env = install(True)
    tools = Path(env["UV_TOOL_DIR"])
    (metadata,) = tools.glob("few-sync/lib/python*/site-packages/few_sync-*.dist-info/direct_url.json")
    origin = json.loads(metadata.read_text())
    origin["url"] = source.parent.as_uri()
    metadata.write_text(json.dumps(origin))
    result = subprocess.run(
        [bin_dir / "few-sync", "setup", "--non-interactive"], cwd=source.parent, env=env, capture_output=True, text=True
    )
    assert result.returncode == 1 and "Invalid editable installation origin" in result.stderr
    assert not (source.parent / "conf").exists() and not (source / "conf").exists()

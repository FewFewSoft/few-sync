"""Opt in with FEW_SYNC_TEST_HOST=codex-playground. Remote fixtures are retained."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from few_sync.manifest import inventory


@pytest.mark.skipif(os.getenv("FEW_SYNC_TEST_HOST") != "codex-playground", reason="No explicit playground")
@pytest.mark.parametrize("direction", ["push", "pull"])
def test_live_ssh(tmp_path, direction, standard):
    host = os.environ["FEW_SYNC_TEST_HOST"]
    ssh = tmp_path / "ssh"
    ssh.write_text('#!/bin/sh\nexec ssh -o StrictHostKeyChecking=yes -o UpdateHostKeys=no -o BatchMode=yes "$@"\n')
    ssh.chmod(0o700)

    def remote(script):
        return subprocess.check_output([ssh, host, "python3 -I -"], input=script, text=True).strip()

    root = remote(
        "import tempfile\nfrom pathlib import Path\n"
        "root = Path(tempfile.mkdtemp(prefix='few-sync-', dir='/tmp'))\n"
        "print(root)\n"
        "root = root / 'project'\nroot.mkdir()\n"
        "(root / 'file').write_bytes(b'remote')\n"
        "(root / '.git').write_bytes(b'protected')\n"
    )
    print(f"Retained fixture: {host}:{root}")
    launcher = tmp_path / "few-sync"
    interpreter = (standard[1] / "few-sync").read_text().splitlines()[0]
    launcher.write_text(
        f"{interpreter}\nfrom few_sync import manifest, cli\n"
        f"manifest.BASE = manifest.Path({root!r}) / 'snapshots'\nraise SystemExit(cli.main())\n"
    )
    launcher.chmod(0o700)
    local = tmp_path / "project"
    local.mkdir()
    (local / "file").write_bytes(b"local")
    (local / ".git").mkdir()
    (local / ".git/marker").write_bytes(b"protected")
    (local / ".few-sync.jsonc").write_text(json.dumps({"remote": {"host": host, "path": str(Path(root) / "project")}}))
    home = tmp_path / "home/.config/few-sync"
    (home / "conf").mkdir(parents=True)
    (home / "conf/config.jsonc").write_text(json.dumps({"remote": {"host": host}, "ssh": str(ssh)}))

    def run(*options):
        result = subprocess.run(
            [launcher, direction, "--force", *options],
            env=dict(os.environ, HOME=str(tmp_path / "home")),
            cwd=local,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    def remote_snapshot():
        return remote(
            f"from pathlib import Path\nroot = Path({root!r}) / 'project'\n"
            "print(sorted((p.name, p.read_bytes()) for p in root.iterdir()))"
        )

    before = inventory(tmp_path), remote_snapshot()
    assert "file" in run("--dry-run")
    assert (inventory(tmp_path), remote_snapshot()) == before
    run()
    new, old = (b"local", b"remote") if direction == "push" else (b"remote", b"local")
    assert (local / "file").read_bytes() == new
    assert (local / ".git/marker").read_bytes() == b"protected"
    assert remote_snapshot() == repr([(".git", b"protected"), ("file", new)])
    (metadata,) = (home / "data/backups").glob("*/metadata.json")
    record = json.loads(metadata.read_text())
    assert record["state"] == "complete"
    assert (metadata.parent / "files/file").read_bytes() == old
    if direction == "push":
        assert remote(f"from pathlib import Path\nprint(Path({record['stage']!r}).exists())") == "False"

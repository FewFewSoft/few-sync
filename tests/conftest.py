import os
import shutil
import subprocess
import sys
from pathlib import Path
from importlib.metadata import PathDistribution

import pytest

from few_sync import paths


@pytest.fixture(scope="session")
def install(tmp_path_factory):
    def create(editable):
        base = tmp_path_factory.mktemp("installation")
        source = base / "source checkout"
        source.mkdir()
        project = Path(__file__).resolve().parents[1]
        for name in ("pyproject.toml", "LICENSE", "README.md"):
            shutil.copy(project / name, source)
        shutil.copytree(project / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__"))
        home = base / "home"
        home.mkdir()
        bin_dir = base / "bin"
        env = dict(
            os.environ,
            HOME=str(home),
            UV_TOOL_DIR=str(base / "tools"),
            UV_TOOL_BIN_DIR=str(bin_dir),
            UV_CACHE_DIR=str(base / "cache"),
            UV_PYTHON=sys.executable,
            XDG_CONFIG_HOME=str(home / ".config"),
            XDG_DATA_HOME=str(home / ".local/share"),
        )
        for name in ("VIRTUAL_ENV", "PYTHONPATH", "UV_PROJECT_ENVIRONMENT"):
            env.pop(name, None)
        flags = ["--editable"] if editable else []
        subprocess.run(["uv", "tool", "install", *flags, "."], cwd=source, env=env, check=True)
        return source, bin_dir, env

    return create


@pytest.fixture(scope="session")
def standard(install):
    return install(False)


@pytest.fixture(autouse=True)
def isolated_cli(monkeypatch, standard, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{standard[1]}:{os.environ['PATH']}")
    tools = Path(standard[2]["UV_TOOL_DIR"])
    (metadata,) = tools.glob("few-sync/lib/python*/site-packages/few_sync-*.dist-info")
    monkeypatch.setattr(paths, "distribution", lambda name: PathDistribution(metadata))

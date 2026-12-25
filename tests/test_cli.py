import subprocess
from importlib.metadata import version

import pytest


@pytest.mark.parametrize("args", [["--help"], ["--version"], ["--unknown"]])
def test_cli(args: list[str]) -> None:
    result = subprocess.run(["few-sync", *args], capture_output=True, text=True, check=False)

    if args == ["--unknown"]:
        assert result.returncode == 2
        assert result.stdout == ""
        assert "--unknown" in result.stderr
        return

    assert result.returncode == 0
    assert result.stderr == ""
    if args == ["--version"]:
        assert result.stdout == f"few-sync {version('few-sync')}\n"
    else:
        assert "usage: few-sync" in result.stdout
        assert "--version" in result.stdout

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


def test_exclusion_redundancy_count(capsys):
    from few_sync.exclusions import convert

    rules = "cache/log\n/cache/log\ncache/\ncache\n/cache/\n.git\n.git/\n.few-sync.jsonc\n"
    assert convert(rules, ("/cache/log",)) == ("cache",)
    assert "Redundant rules: 7" in capsys.readouterr().out


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("rules", "retained"),
    [
        (["/conf/", "keep", "conf/settings.json", "conf", "other", "conf/"], ["keep", "conf", "other"]),
        (["conf/", "/conf/", "/conf", "src/conf/file", "config/file"], ["conf/", "/conf", "/config/file"]),
        (["/conf/", "conf/", "/conf/file"], ["conf/"]),
        (
            ["/conf", "conf/", "src/conf", "/config", "/conf.old", "/conf/file"],
            ["/conf", "conf/", "/src/conf", "/config", "/conf.old"],
        ),
        (["a/b/", "/a/b/file", "x/a/b/file", "a/bc"], ["/a/b/", "/x/a/b/file", "/a/bc"]),
    ],
)
def test_literal_exclusion_coverage(rules, retained, reverse, capsys):
    from few_sync.exclusions import convert

    if reverse:
        rules.reverse()
        retained.reverse()
    assert convert("\n".join(rules)) == tuple(retained)
    assert f"Redundant rules: {len(rules) - len(retained)}" in capsys.readouterr().out


def test_global_rsync_coverage(capsys):
    from few_sync.exclusions import convert

    existing = ("a/b/", "/root", "logs*", "tmp/**", "x//y")
    rules = "src/a/b/file\nsrc/a/b\nsrc/a/b/\n/root/file\nroot\nlogs\ntmp/file\nx/y/file\n"
    assert convert(rules, existing) == ("/src/a/b", "root", "logs", "/tmp/file", "/x/y/file")
    assert "Redundant rules: 3" in capsys.readouterr().out


def test_native_coverage_when_unsafe():
    from few_sync.config import GlobalConfig
    from few_sync.exclusions import convert

    rules = "/.git/\nsub/.git/config\n/.few-sync.jsonc\n"
    assert convert(rules) == ()
    settings = GlobalConfig(host="alias", unsafe=True)
    assert convert(rules, native=settings.native_exclusions) == ("/.git/", "/sub/.git/config", "/.few-sync.jsonc")
    assert convert(rules, (".git",), native=settings.native_exclusions) == ("/.few-sync.jsonc",)


def test_conservative_conversion(capsys):
    from few_sync.exclusions import convert

    assert convert("# comment\n\ncache/\n!cache/keep\nother\n") == ("other",)
    report = capsys.readouterr().out
    assert "Line 3 'cache/'" in report and "Line 4 '!cache/keep'" in report and "Line 5 'other'" not in report
    assert convert("ok\n\\!literal\n**/logs\nname \n../dir\n-bad\n") == ("ok",)
    report = capsys.readouterr().out
    assert "Unsafe exclude pattern: -bad" in report
    assert all(f"Line {number}" in report for number in range(2, 7))


def test_negation_disjoint_paths(capsys):
    from few_sync.exclusions import convert

    rules = "__pycache__/\n.venv/\n/conf/config.json\nsamples/\n/samples/\n!/samples/*.pdf\n.venv/\n"
    assert convert(rules) == ("__pycache__/", ".venv/", "/conf/config.json")
    report = capsys.readouterr().out
    assert report.count("possible interaction with a negation") == 2
    assert "Line 6 '!/samples/*.pdf': unsupported negation" in report
    assert "Redundant rules: 1" in report


def test_multiple_negations():
    from few_sync.exclusions import convert

    rules = "!/src/cache/keep\n!/samples/*.pdf\n/src/\ncache/\nkeep\nfile.pdf\n/samples/file.pdf/sub\n"
    rules += "/cache/\n/file.pdf\n/src/cache2/\n/samples-old/\nsamples/notes\n*.txt\n-bad\n"
    assert convert(rules) == ("/cache/", "/file.pdf", "/src/cache2/", "/samples-old/", "/samples/notes")


@pytest.mark.parametrize("negation", ["!keep", "!*.pdf", "!/a/**/keep", "!/a*/keep", "!/a/[ab]", r"!/a/keep\ "])
def test_uncertain_negation(negation):
    from few_sync.exclusions import convert

    assert convert(f"other/\n{negation}\n/conf/config.json\n") == ()


@pytest.mark.parametrize("shell", ["fish", "bash", "zsh", "unknown"])
def test_setup_aliases(tmp_path, monkeypatch, shell):
    monkeypatch.setenv("SHELL", f"/bin/{shell}")
    config = tmp_path / ".bashrc"
    config.write_text("original")
    result = subprocess.run(["few-sync", "setup"], input="y\n\nalias\n", capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("Configuration ready.\n")
    assert config.read_text() == "original"
    assert not (tmp_path / ".zshrc").exists() and not (tmp_path / ".config/fish").exists()
    if shell == "unknown":
        assert "fpull" not in result.stdout and "fpush" not in result.stdout
        return
    assert f"configured shell ({shell})" in result.stdout
    for direction in ("pull", "push"):
        prefix = f"alias --save f{direction} " if shell == "fish" else f"alias f{direction}="
        assert f"{prefix}'few-sync {direction}'" in result.stdout


@pytest.mark.parametrize(
    "tty, term, no_color, encoding, expected",
    [
        (False, "xterm", "", "utf-8", "Backup"),
        (True, "dumb", "", "utf-8", "Backup"),
        (True, "xterm", "1", "utf-8", "📦 Backup"),
        (True, "xterm", "", "ascii", "\033[36mBackup\033[0m"),
        (True, "xterm", "", "utf-8", "\033[36m📦 Backup\033[0m"),
    ],
)
def test_presentation(monkeypatch, tty, term, no_color, encoding, expected):
    from io import BytesIO, TextIOWrapper

    from few_sync.presentation import message

    monkeypatch.setenv("TERM", term)
    monkeypatch.setenv("NO_COLOR", no_color)
    with TextIOWrapper(BytesIO(), encoding=encoding) as stream:
        monkeypatch.setattr(stream, "isatty", lambda: tty)
        message("backup", "Backup", stream)
        stream.seek(0)
        assert stream.read() == expected + "\n"


def test_interactive_error_and_plain_protocol(monkeypatch, capsys, tmp_path):
    import sys

    from few_sync import cli

    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["few-sync", "backups", "clean", "--transient", "--dry-run"])
    assert cli.main() == 1
    assert capsys.readouterr() == (
        "",
        "\033[31m❌ Error: No project configuration found. Use --all or --project <name>.\033[0m\n",
    )

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys, "argv", ["few-sync", "--version"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0
    assert capsys.readouterr() == (f"few-sync {version('few-sync')}\n", "")


def test_interactive_output(monkeypatch, capsys, tmp_path):
    import sys

    from few_sync import cli, exclusions

    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["few-sync", "inspect"])
    monkeypatch.setattr("shutil.which", lambda name: None if name == "rsync" else name)
    assert cli.main() == 0
    report = capsys.readouterr().out
    assert "\033[90mrsync\033[0m \033[31m❌\033[0m" in report
    assert "\033[90mssh\033[0m \033[32m✅\033[0m\n" in report
    assert f"{'Project root':21}  \033[31mNot resolved\033[0m" in report

    assert exclusions.convert("cache/") == ("cache/",)
    assert capsys.readouterr().out == "\033[36m📋 PROPOSED exclusions:\033[0m\n  - cache/\n"
    exclusions.convert("*.log")
    assert "\033[33m⚠️ Rejected rules:" in capsys.readouterr().out

    from few_sync import cleanup, transfer

    raw = b'{"candidates": {}, "preserved": {"/b": "active"}, "removed": []}'
    monkeypatch.setattr(transfer, "stage_command", lambda *args: raw)
    cleanup.stages([], "/project")
    assert capsys.readouterr().out == "\033[33m⚠️ Preserved: /b (active)\033[0m\n"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    cleanup.stages([], "/project")
    assert capsys.readouterr().out == "Preserved: /b (active)\n"


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_clean_empty_store(flags):
    result = subprocess.run(["few-sync", "backups", "clean", "--all", *flags], capture_output=True, text=True)
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == "No backups eligible for removal.\n"

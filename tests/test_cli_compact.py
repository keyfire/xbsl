"""CLI --compact flag: JSON parity with MCP lint_paths(compact=True) and short text output."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from xbsl import cli, i18n, report


_NO_PAIR = ["--ignore", "structure/xbsl-pair"]
_WARNING = "метод Ф(): Число\n    возврат 1  \n;\n"
_ERROR = "метод Г()\n    Ф((1)\n;\n"
_INFO = "метод Инфо()\n   \n;\n"  # blank line with trailing spaces is always Severity.INFO


def test_cli_parser_accepts_compact_and_localizes_help():
    """The main check parser accepts --compact and exposes localized help in RU and EN."""
    args = cli.build_parser().parse_args(["src", "--compact"])
    assert args.compact is True and args.paths == ["src"]

    i18n.set_lang("en")
    try:
        en_help = cli.build_parser().format_help()
    finally:
        i18n.set_lang("ru")
    ru_help = cli.build_parser().format_help()

    assert "--compact" in en_help
    assert "--compact" in ru_help
    assert en_help != ru_help


@pytest.mark.needs_data
def test_cli_compact_json_matches_mcp_compact_shape(tmp_path, capsys):
    (tmp_path / "First.xbsl").write_text(_WARNING, encoding="utf-8")
    (tmp_path / "Second.xbsl").write_text(_ERROR, encoding="utf-8")
    (tmp_path / "Third.xbsl").write_text(_INFO, encoding="utf-8")

    code = cli.main([
        str(tmp_path), *_NO_PAIR, "--format", "json", "--compact",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert code == 1
    assert "diagnostics" not in payload
    assert "by_file" not in payload["summary"]
    assert payload["summary"]["errors"] >= 1
    assert len(payload["errors"]) == payload["summary"]["errors"]
    assert payload["findings"]
    assert "info_hint" in payload


@pytest.mark.needs_data
def test_cli_compact_json_caps_findings_past_limit(tmp_path, capsys):
    lines = "\n".join(f"    пер Х{n} = {n}  " for n in range(report.COMPACT_FINDINGS_LIMIT + 4))
    (tmp_path / "Many.xbsl").write_text(f"метод Ф()\n{lines}\n;\n", encoding="utf-8")

    code = cli.main([
        str(tmp_path), "--select", "whitespace/trailing", "--format", "json", "--compact",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert "findings" not in payload
    assert "findings_hint" in payload
    assert payload["summary"]["diagnostics"] == report.COMPACT_FINDINGS_LIMIT + 4


@pytest.mark.needs_data
def test_cli_compact_text_lists_short_findings_and_counts_info(tmp_path, capsys):
    (tmp_path / "First.xbsl").write_text(_WARNING, encoding="utf-8")
    (tmp_path / "Third.xbsl").write_text(_INFO, encoding="utf-8")

    code = cli.main([
        str(tmp_path), "--select", "whitespace/trailing", "--compact",
    ])
    cap = capsys.readouterr()

    assert code == 0
    assert "First.xbsl:2:" in cap.out
    assert "Third.xbsl:2:" not in cap.out
    assert "whitespace/trailing" in cap.out
    assert "info" in cap.out.lower()
    assert "Проверено файлов" in cap.err


@pytest.mark.needs_data
def test_cli_compact_text_over_limit_prints_errors_and_rule_table(tmp_path, capsys):
    lines = "\n".join(f"    пер Х{n} = {n}  " for n in range(report.COMPACT_FINDINGS_LIMIT + 5))
    (tmp_path / "Many.xbsl").write_text(f"метод Ф()\n{lines}\n;\n", encoding="utf-8")
    (tmp_path / "Broken.xbsl").write_text(_ERROR, encoding="utf-8")
    out_file = tmp_path / "compact.txt"

    code = cli.main([
        str(tmp_path), "--select", "whitespace/trailing,code/brackets",
        "--compact", "--out", str(out_file),
    ])
    cap = capsys.readouterr()
    text = out_file.read_text(encoding="utf-8")

    assert code == 1
    assert cap.out == ""
    assert not out_file.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "Broken.xbsl" in text and "code/brackets" in text
    assert "Many.xbsl:" not in text  # individual warnings omitted past the limit
    assert "whitespace/trailing" in text  # present in the per-rule table
    assert "--compact" in text


@pytest.mark.needs_data
def test_cli_compact_rejects_codeclimate(tmp_path, capsys):
    sample = tmp_path / "Sample.xbsl"
    sample.write_text(_WARNING, encoding="utf-8")

    code = cli.main([str(sample), "--format", "codeclimate", "--compact"])
    err = capsys.readouterr().err

    assert code == 2
    assert "--format codeclimate" in err


@pytest.mark.needs_data
def test_cli_compact_works_with_as_ci(tmp_path, capsys):
    project = tmp_path / "project"
    project.mkdir()
    (project / "Sample.xbsl").write_text(_WARNING, encoding="utf-8")
    (tmp_path / ".gitlab-ci.yml").write_text(
        "xbsl-lint:\n  script:\n    - xbsl project --select whitespace/trailing\n",
        encoding="utf-8",
    )

    code = cli.main([str(project), "--as-ci", "--format", "json", "--compact"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert set(payload["summary"]["as_ci"]) == {"adopted", "brief"}
    assert "xbsl-lint" in payload["summary"]["as_ci"]["brief"]
    assert payload["summary"]["diagnostics"] == 1

    code_text = cli.main([str(project), "--as-ci", "--compact"])
    cap = capsys.readouterr()
    assert code_text == 0
    assert "whitespace/trailing" in cap.out


def _git(repo: Path, *args: str) -> None:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True,
        capture_output=True, stdin=subprocess.DEVNULL,
    )


@pytest.mark.needs_data
def test_cli_compact_works_with_since(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    (repo / "Base.xbsl").write_text(_WARNING, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    (repo / "Changed.xbsl").write_text(_WARNING, encoding="utf-8")

    code = cli.main([
        str(repo), "--select", "whitespace/trailing",
        "--since", "HEAD", "--format", "json", "--compact",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["summary"]["diagnostics"] == 1
    assert payload["summary"]["since"]["other_diagnostics"] == 1
    assert len(payload["findings"]) == 1 and "Changed.xbsl" in payload["findings"][0]

    code_text = cli.main([
        str(repo), "--select", "whitespace/trailing", "--since", "HEAD", "--compact",
    ])
    cap = capsys.readouterr()
    assert code_text == 0
    assert "Changed.xbsl" in cap.out and "Base.xbsl" not in cap.out

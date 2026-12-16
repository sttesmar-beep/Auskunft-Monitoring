"""Projektregeln als Test (siehe CLAUDE.md)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = sorted((ROOT / "src").rglob("*.py"))


def test_no_print_in_src() -> None:
    offenders = [p.name for p in SRC if re.search(r"^\s*print\(", p.read_text("utf-8"), re.M)]
    assert offenders == []


def test_sql_only_with_parameters() -> None:
    """Keine Werte in SQL-Text kleben: execute() nie mit f-String, % oder .format()."""
    bad = re.compile(r"execute(many|script)?\(\s*(f\"|f'|\"[^\"]*\"\s*%|'[^']*'\s*%|\"[^\"]*\"\.format)")
    offenders = [
        f"{p.name}: {line.strip()}"
        for p in SRC
        for line in p.read_text("utf-8").splitlines()
        if bad.search(line) and "# sql-ok:" not in line
    ]
    assert offenders == []


def test_only_https_urls() -> None:
    files = [*SRC, ROOT / "config" / "monitor.beispiel.toml"]
    offenders = [
        p.name for p in files if re.search(r"http://(?!localhost|127\.0\.0\.1)", p.read_text("utf-8"))
    ]
    assert offenders == []


def test_env_example_has_no_values_for_secrets() -> None:
    for line in (ROOT / ".env.beispiel").read_text("utf-8").splitlines():
        if line.startswith(("SMTP_PASSWORD", "SMTP_USER", "MAIL_", "TEAMS_", "HEALTHCHECK_")):
            assert line.endswith("="), line


def test_playwright_version_matches_image() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text("utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text("utf-8")
    m = re.search(r'"playwright==([\d.]+)"', pyproject)
    assert m and f"playwright/python:v{m.group(1)}-" in dockerfile


def test_cookie_dialog_never_accepts_all() -> None:
    """Entscheidung: nur erforderliche Cookies. Kein „Alle …“-Knopf darf je geklickt werden."""
    from rmv_monitor.collector import CONSENT_BUTTON, CONSENT_FALLBACKS

    labels = [CONSENT_BUTTON, *CONSENT_FALLBACKS]
    assert CONSENT_BUTTON == "Auswahl bestätigen"
    assert not [x for x in labels if "alle" in x.casefold() or "akzept" in x.casefold()]


def test_no_password_hashes_in_repo() -> None:
    """Passwort-Hashes (bcrypt/apr1) gehören nach /etc/rmv-monitor, nie ins Repository."""
    pattern = re.compile(r"\$\$?2[aby]\$\$?\d\d\$\$?[./A-Za-z0-9]{20,}|\$apr1\$")
    skip = {".git", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache", "daten"}
    offenders = [
        str(p.relative_to(ROOT))
        for p in ROOT.rglob("*")
        if p.is_file()
        and not skip & set(p.relative_to(ROOT).parts)
        and p.suffix in {".py", ".sh", ".yaml", ".yml", ".toml", ".md", ".env", ".beispiel", ""}
        and pattern.search(p.read_text("utf-8", errors="ignore"))
    ]
    assert offenders == []

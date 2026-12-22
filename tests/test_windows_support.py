from __future__ import annotations

import sys

import duckdb
import pytest

from cockpit import cli, db, macos


@pytest.fixture
def windows(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.startfile", lambda p: calls.append(("startfile", str(p))), raising=False)
    monkeypatch.setattr("webbrowser.open", lambda u, **kw: calls.append(("browser", u)))
    monkeypatch.setattr("subprocess.run", lambda cmd, **kw: calls.append((cmd[0], kw.get("input"))))
    return calls


def test_links_open_in_chrome_not_in_the_app_registered_for_the_site(windows, monkeypatch):
    launched: list[list[str]] = []
    monkeypatch.setattr(macos, "_chrome_path", lambda: "chrome.exe")
    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: launched.append(cmd))
    macos.open_url("https://www.linkedin.com/jobs/view/1")
    macos.open_url("--not-a-url")  # never handed to Chrome, where it would be read as a flag
    assert launched == [["chrome.exe", "https://www.linkedin.com/jobs/view/1"]]
    assert windows == [("browser", "--not-a-url")]


def test_open_and_preview_use_the_windows_shell(windows, monkeypatch, tmp_path):
    monkeypatch.setattr(macos, "_chrome_path", lambda: None)  # without Chrome, the default browser
    macos.open_url("https://example.com/job", background=True)
    macos.open_file(tmp_path)
    macos.quicklook(str(tmp_path / "resume.pdf"))
    assert windows == [
        ("browser", "https://example.com/job"),
        ("startfile", str(tmp_path)),
        ("startfile", str((tmp_path / "resume.pdf").resolve())),
    ]


def test_clipboard_uses_clip_with_utf16(windows):
    macos.copy_to_clipboard("résumé ✓")
    assert windows == [("clip", "résumé ✓".encode("utf-16"))]


def test_connect_retries_when_windows_reports_the_file_in_use(monkeypatch, tmp_path):
    real, attempts = duckdb.connect, []

    def busy_once(path):
        attempts.append(path)
        if len(attempts) == 1:
            raise duckdb.IOException(
                "IO Error: Cannot open file: The process cannot access the file because it is being used by another process."
            )
        return real(path)

    monkeypatch.setattr(db.duckdb, "connect", busy_once)
    monkeypatch.setattr(db, "LOCK_WAIT_S", 0)
    db.connect(tmp_path / "funnel.duckdb").close()
    assert len(attempts) == 2


def test_tmux_cache_directory_exists():
    assert db.TMUX_CACHE.parent.is_dir()


def test_bare_ingest_reads_inbox_without_prompting_when_nothing_was_scraped(monkeypatch, tmp_path):
    inbox = tmp_path / "data" / "inbox"
    inbox.mkdir(parents=True)
    (inbox / "Job_Report.xlsx").touch()
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DEFAULT_INBOX_DIR", inbox)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_interactive_fuzzy_select_dir", lambda: pytest.fail("prompted"))
    assert cli._expand_inputs(None) == [inbox / "Job_Report.xlsx"]

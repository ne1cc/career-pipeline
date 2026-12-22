from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

KEYCHAIN_SERVICE = "jobcockpit-gmail"


def posix_path(path: str) -> str:
    return str(Path(path).expanduser().resolve())


def copy_to_clipboard(text: str) -> None:
    if sys.platform == "win32":
        # clip.exe reads UTF-16; UTF-8 input would be decoded with the ANSI code page.
        subprocess.run(["clip"], input=text.encode("utf-16"), check=False)
        return
    data = text.encode("utf-8")
    try:
        subprocess.run(["/usr/bin/pbcopy"], input=data, check=True)
        return
    except (FileNotFoundError, OSError, subprocess.CalledProcessError):
        pass
    for fallback in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        try:
            subprocess.run(fallback, input=data, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except (FileNotFoundError, OSError, subprocess.CalledProcessError):
            continue


def copy_resume_path(resume_path: str) -> str:
    """Put the absolute POSIX path on the clipboard, ready for Cmd+Shift+G in a file dialog."""
    path = posix_path(resume_path)
    copy_to_clipboard(path)
    return path


def _chrome_path() -> str | None:
    """Installed chrome.exe from the Windows App Paths registry (per-user install first)."""
    import winreg

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            return winreg.QueryValue(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe")
        except OSError:
            continue
    return None


def open_url(url: str, background: bool = False) -> None:
    if sys.platform == "win32":
        # Launch Chrome itself: the shell would hand e.g. LinkedIn links to the app registered for that site.
        if url.startswith(("https://", "http://")) and (chrome := _chrome_path()):
            try:
                subprocess.Popen([chrome, url])
                return
            except OSError:
                pass
        webbrowser.open(url)
        return
    cmd = ["/usr/bin/open", "-g", url] if background else ["/usr/bin/open", url]
    try:
        subprocess.run(cmd, check=True)
        return
    except (FileNotFoundError, OSError, subprocess.CalledProcessError):
        pass
    try:
        subprocess.Popen(
            ["xdg-open", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (FileNotFoundError, OSError):
        pass


def quicklook(resume_path: str) -> subprocess.Popen[bytes] | None:
    """Preview a resume with QuickLook on macOS, the default app on Windows, or xdg-open on Linux."""
    target = posix_path(resume_path)
    if sys.platform == "win32":
        open_file(target)
        return None
    cmd = ["/usr/bin/qlmanage", "-p", target] if sys.platform == "darwin" else ["xdg-open", target]
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def notify_macos(title: str, message: str) -> None:
    """Send a native macOS notification via osascript. Safe no-op on non-macOS or failure."""
    if sys.platform != "darwin":
        return
    try:
        def esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')

        script = f'display notification "{esc(message)}" with title "{esc(title)}"'
        subprocess.run(["/usr/bin/osascript", "-e", script], check=False, capture_output=True)
    except Exception:
        pass


def notify(message: str, title: str = "JobCockpit") -> None:
    notify_macos(title=title, message=message)


KEYCHAIN_GEMINI_SERVICE = "jobcockpit-gemini"


def open_file(path: str | Path, app: str | None = None) -> None:
    if sys.platform == "win32":
        try:
            os.startfile(path)
        except OSError:
            pass
        return
    try:
        cmd = ["/usr/bin/open"]
        if app:
            cmd.extend(["-a", app])
        cmd.append(str(path))
        subprocess.run(cmd, check=True)
        return
    except (FileNotFoundError, OSError, subprocess.CalledProcessError):
        pass
    try:
        subprocess.Popen(
            ["xdg-open", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (FileNotFoundError, OSError):
        pass


def keychain_password(service: str = KEYCHAIN_SERVICE, env_var: str = "GMAIL_APP_PASSWORD") -> str | None:
    """Password from login Keychain, falling back to an environment variable."""
    if sys.platform == "darwin":
        try:
            r = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                capture_output=True,
                text=True,
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except (FileNotFoundError, OSError):
            pass
    return os.getenv(env_var) or None


def gemini_api_key() -> str | None:
    return keychain_password(KEYCHAIN_GEMINI_SERVICE, "GEMINI_API_KEY")


def resolve_editor() -> str:
    """Return the user's preferred terminal editor ($EDITOR, nvim including Homebrew paths, or vim)."""
    if env := os.environ.get("EDITOR"):
        return env
    if found := shutil.which("nvim"):
        return found
    for candidate in (
        "/home/linuxbrew/.linuxbrew/bin/nvim",
        "/opt/homebrew/bin/nvim",
        "/usr/local/bin/nvim",
        "/usr/bin/nvim",
    ):
        if Path(candidate).is_file():
            return candidate
    return shutil.which("vim") or "nvim"


def open_markdown(path: str | Path, background: bool = True) -> None:
    """Open a Markdown file in One Markdown (macOS), MarkText (Linux/fallback), or the OS default app.

    Contract: on macOS tries One Markdown then MarkText; on Linux tries MarkText
    (`marktext` on PATH or `~/.local/bin/marktext`) detached, falling back to `xdg-open`.
    """
    target = str(path)
    if sys.platform == "darwin":
        g_flag = ["-g"] if background else []
        for app in ("One Markdown", "MarkText"):
            try:
                subprocess.run(["/usr/bin/open", *g_flag, "-a", app, target], check=True)
                return
            except (subprocess.CalledProcessError, FileNotFoundError, OSError):
                continue
        open_file(path)
        return

    marktext = shutil.which("marktext") or str(Path.home() / ".local" / "bin" / "marktext")
    if Path(marktext).is_file():
        try:
            subprocess.Popen(
                [marktext, target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        except OSError:
            pass
    open_file(path)

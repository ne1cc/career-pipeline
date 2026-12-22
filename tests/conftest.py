"""Suite-wide guards: no test may reach a real LLM CLI or pop open a Markdown viewer."""
from __future__ import annotations

import os
import sys

import pytest

from cockpit import intel, macos


@pytest.fixture(autouse=True)
def _no_real_dossier_side_effects(monkeypatch):
    def unavailable(*args, **kwargs):
        raise intel.IntelUnavailable("LLM client disabled in tests")

    monkeypatch.setattr(intel, "create_llm_client", unavailable)
    monkeypatch.setattr(macos, "open_markdown", lambda path, background=True: None)


class _PosixSys:
    """`cockpit.macos.sys` stand-in: Windows reads as macOS unless a test sets a platform."""

    override: str | None = None

    @property
    def platform(self) -> str:
        if self.override:
            return self.override
        return "darwin" if sys.platform == "win32" else sys.platform

    @platform.setter
    def platform(self, value: str) -> None:
        self.override = value


@pytest.fixture(autouse=True)
def _no_real_desktop_calls(monkeypatch, request):
    """The suite mocks macOS binaries; on a Windows host keep it away from the real shell and clipboard."""
    if os.name == "nt" and request.module.__name__.rsplit(".", 1)[-1] != "test_windows_support":
        monkeypatch.setattr(macos, "sys", _PosixSys())

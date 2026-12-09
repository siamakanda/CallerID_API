"""Settings loading behaviour that is easy to get dangerously wrong."""

from __future__ import annotations

import os

from callerid import settings as settings_module


def test_cdr_sync_requires_credentials_for_the_selected_auth_mode(make_settings):
    base = {"switchportal_url": "https://portal.test", "cdr_path_wireless": "/cdr"}
    assert not make_settings(**base, switchportal_auth="session").cdr_sync_configured
    assert make_settings(
        **base,
        switchportal_auth="session",
        switchportal_username="u",
        switchportal_password="p",
    ).cdr_sync_configured
    assert make_settings(
        **base, switchportal_auth="token", switchportal_token="t"
    ).cdr_sync_configured
    assert make_settings(
        **base,
        switchportal_auth="basic",
        switchportal_username="u",
        switchportal_password="p",
    ).cdr_sync_configured


def test_dotenv_requires_explicit_opt_in(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("CID_DOTENV_TEST=1\n", encoding="utf-8")
    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("CID_DOTENV_TEST", raising=False)
    monkeypatch.delenv("CID_LOAD_DOTENV", raising=False)

    settings_module._load_dotenv()
    assert "CID_DOTENV_TEST" not in os.environ

    monkeypatch.setenv("CID_LOAD_DOTENV", "1")
    settings_module._load_dotenv()
    assert os.environ["CID_DOTENV_TEST"] == "1"

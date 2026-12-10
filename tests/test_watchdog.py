"""Systemd watchdog heartbeat configuration."""

from __future__ import annotations

from callerid.watchdog import SystemdWatchdog


def test_disabled_without_systemd_environment(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)

    assert not SystemdWatchdog().enabled


def test_interval_is_a_third_of_watchdog_usec(monkeypatch):
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")
    monkeypatch.setenv("WATCHDOG_USEC", "90000000")

    watchdog = SystemdWatchdog()

    assert watchdog.enabled
    assert watchdog.interval == 30.0

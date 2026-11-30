"""F-09 poll profiles: saver / standard / live, including the AC gate.

The scale is applied when an interval is read. ``poll`` in config.json stays
the base cadence, so switching back to standard (or rolling back to a build
that ignores ``poll_profile``) restores the previous behavior.
"""
from __future__ import annotations

import pytest

from collector.providers.wgi import WgiController, refresh_seconds
from collector.settings import Settings


def _settings(tmp_path) -> Settings:
    settings = Settings(str(tmp_path / "data"))
    settings.ensure_dirs()
    return settings


def test_standard_is_the_default_and_does_not_scale(tmp_path, monkeypatch):
    monkeypatch.delenv("PB_ON_AC", raising=False)
    settings = _settings(tmp_path)
    assert settings.requested_profile() == "standard"
    assert settings.active_profile() == "standard"
    assert settings.poll_scale() == 1.0
    assert settings.provider_interval("razer") == 5.0       # mouse
    assert settings.provider_interval("keychron") == 15.0   # keyboard
    assert settings.provider_interval("xinput") == 10.0     # gamepad
    assert settings.tick_interval == 30.0


def test_saver_doubles_intervals_and_sets_tick_to_60(tmp_path, monkeypatch):
    monkeypatch.delenv("PB_ON_AC", raising=False)
    settings = _settings(tmp_path)
    assert settings.apply_set("", "poll_profile", "saver") is True
    assert settings.provider_interval("razer") == 10.0
    assert settings.provider_interval("keychron") == 30.0
    assert settings.provider_interval("xinput") == 20.0
    assert settings.tick_interval == 60.0
    assert settings.ttl_for("razer") == 10.0
    # the stored poll table is still the base, so standard can come back exactly
    assert settings.get("poll")["mouse"] == 5
    reloaded = Settings(settings.data_dir)
    assert reloaded.requested_profile() == "saver"
    assert reloaded.provider_interval("razer") == 10.0


def test_live_halves_intervals_only_while_on_ac(tmp_path, monkeypatch):
    monkeypatch.setenv("PB_ON_AC", "1")
    settings = _settings(tmp_path)
    assert settings.apply_set("", "poll_profile", "live") is True
    assert settings.provider_interval("razer") == 2.5
    assert settings.tick_interval == 15.0
    # unplugged: the choice is kept, the schedule falls back to standard
    monkeypatch.setenv("PB_ON_AC", "0")
    assert settings.requested_profile() == "live"
    assert settings.active_profile() == "standard"
    assert settings.poll_scale() == 1.0
    assert settings.provider_interval("razer") == 5.0
    assert settings.tick_interval == 30.0
    # plugged back in, the stored choice resumes without another set
    monkeypatch.setenv("PB_ON_AC", "1")
    assert settings.active_profile() == "live"
    assert settings.provider_interval("razer") == 2.5


def test_live_is_rejected_while_on_battery_and_does_not_persist(tmp_path, monkeypatch):
    monkeypatch.setenv("PB_ON_AC", "0")
    settings = _settings(tmp_path)
    assert settings.apply_set("", "poll_profile", "live") is False
    assert settings.requested_profile() == "standard"
    assert settings.get("poll_profile") == "standard"


def test_unknown_profile_is_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv("PB_ON_AC", raising=False)
    settings = _settings(tmp_path)
    for bad in ("turbo", "", 1, None, True):
        assert settings.apply_set("", "poll_profile", bad) is False, bad
    assert settings.requested_profile() == "standard"


def test_profile_floor_is_one_second(tmp_path, monkeypatch):
    monkeypatch.setenv("PB_ON_AC", "1")
    settings = _settings(tmp_path)
    settings.set("poll", {"mouse": 1, "keyboard": 15, "headset": 15,
                          "gamepad": 10, "steam": 30, "bluetooth": 10})
    settings.set("poll_profile", "live")
    assert settings.provider_interval("razer") == 1.0


def test_hello_reports_effective_profile_without_rewriting_base_poll(tmp_path, monkeypatch):
    monkeypatch.delenv("PB_ON_AC", raising=False)
    from conftest import Harness
    harness = Harness(tmp_path)
    harness.settings.apply_set("", "poll_profile", "saver")
    payload = harness.state.settings_payload()
    assert payload["poll"]["mouse"] == 5
    assert payload["poll_profile"] == "saver"
    assert payload["poll_active"] == "saver"
    assert payload["poll_scale"] == 2.0
    assert payload["tick_interval"] == 60.0
    assert payload["on_ac"] is True
    monkeypatch.setenv("PB_ON_AC", "0")
    harness.settings.set("poll_profile", "live")   # stored while we pretend it was chosen on AC
    # set() does not apply the AC gate; active_profile does
    payload = harness.state.settings_payload()
    assert payload["poll_profile"] == "live"
    assert payload["poll_active"] == "standard"
    assert payload["poll_scale"] == 1.0
    assert payload["tick_interval"] == 30.0
    assert payload["on_ac"] is False


def test_wgi_refresh_slows_down_once_a_steady_report_exists():
    """A connected pad used to spawn PowerShell every 8 s. Idle reports wait 30 s;
    charging and 'no report yet' keep 8 s so a new charge is not hidden for half a minute.
    """
    idle = WgiController({"name": "Xbox", "vid": 0x045E, "pid": 0x02FF,
                          "status": "discharging", "remain": 40, "full": 100})
    charging = WgiController({"name": "Xbox", "vid": 0x045E, "pid": 0x02FF,
                              "status": "charging", "remain": 40, "full": 100})
    assert refresh_seconds(None) == 8.0
    assert refresh_seconds([]) == 8.0
    assert refresh_seconds([idle]) == 30.0
    assert refresh_seconds([charging]) == 8.0
    # 8 s → 30 s is 3.75× fewer process starts while a pad sits in the tray
    assert 8.0 / 30.0 == pytest.approx(refresh_seconds([charging]) / refresh_seconds([idle]))

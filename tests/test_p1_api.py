"""P1: drive the v2 boards from the UI, without the Arduino Serial Monitor."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from backend.api import Runtime, create_app
from backend.config import load_config
from backend.lines import HelloLine


class _StubReader:
    """Stands in for the serial reader: no port is opened in a test."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, int | None]] = []

    def v2_set_source(self, mode, bssid=None, channel=None):
        self.calls.append((mode, bssid, channel))
        return {
            "desired": mode,
            "desired_bssid": bssid,
            "desired_channel": channel,
            "confirmed": False,
            "warning": None,
            "error": None,
        }

    def v2_source_snapshot(self):
        return {"desired": "AP", "reported": "AP", "confirmed": True}


@pytest.fixture()
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRTRACE_DB", str(tmp_path / "p1.db"))
    instance = Runtime(load_config(), simulate=False)
    instance.reader = _StubReader()
    yield instance
    instance.store.close()


def test_source_choice_is_saved_and_turns_on_router_mode(runtime):
    result = runtime._apply_v2_source(
        {"mode": "AP", "bssid": "58:2A:BD:6F:C5:14", "channel": 6}
    )
    assert result["measure_mode"] == "router"
    assert runtime.state.measure_mode == "router"
    assert runtime.reader.calls == [("AP", "58:2a:bd:6f:c5:14", 6)]
    assert runtime.store.get_setting("v2_source")["channel"] == 6

    runtime._apply_v2_source({"mode": "ESPNOW"})
    assert runtime.state.measure_mode == "link"


def test_bad_source_is_refused_plainly(runtime):
    with pytest.raises(ValueError):
        runtime._apply_v2_source({"mode": "SOMETHING"})
    with pytest.raises(ValueError):
        runtime._apply_v2_source({"mode": "AP", "bssid": "nope", "channel": 6})


def test_router_mode_never_asks_for_a_transmitter(runtime):
    now = time.monotonic()
    hello = HelloLine(
        role="RX",
        identifier="rx",
        mac="8c:94:df:6d:a2:20",
        channel=6,
        baud=115200,
        firmware="2.1",
    )
    runtime.state.devices.observe_hello(hello, now, "COM3")
    runtime.state.devices.observe_rx_activity("COM3", now)
    runtime.state.set_measure_mode("router")
    runtime.state.survey.tx_placed = False
    assert runtime.state.can_record(now) is None

    runtime.state.set_measure_mode("link")
    reason = runtime.state.can_record(now)
    assert reason is not None
    assert "TX" in reason


def test_router_windows_make_a_point_with_both_bases(make_survey):
    now = 0.0
    survey = make_survey
    survey.start_recording(now, 1.0, 1.0, source_type="router_beacon")
    for index in range(4):
        survey.add(now + 2.1 + index * 0.1, -61.0 - index, None, count=30, lost=1)
    result = survey.finish(now + 3.0, 0, 0, alive={"tx": True, "rx": True})
    assert result["accepted"] is True
    assert result["samples"] == 120
    assert result["value_basis"] == "median of window means"
    assert result["loss_basis"] == "receiver beacon count"
    assert result["loss_pct"] == pytest.approx(100.0 * 4 / 124, abs=0.01)
    payload = survey.points[0]
    assert payload["quality"] in {"strong", "fair", "weak"}


def test_version_endpoint_names_the_build(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRTRACE_DB", str(tmp_path / "version.db"))
    app = create_app(load_config(), simulate=True)
    with TestClient(app) as client:
        payload = client.get("/api/version").json()
    assert payload["name"] == "AirTrace"
    assert payload["app_version"]
    assert "git_commit" in payload
    assert payload["schema_version"] == 8
    assert set(payload["firmware"]) == {"rx", "tx"}

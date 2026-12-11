"""Step 4 automated pipeline tests (T1, T2, T3, T5, T6) for AirTrace v8."""

from backend.lines import ApScanLine, LineParser
from backend.v2 import V2Driver


def test_t1_t2_newest_overwrites_and_case_insensitive_bssid() -> None:
    drv = V2Driver()
    drv.observe("$STATUS,RX,2.1,AP,13,B4:3D:08:66:18:38,1,-32,5,5000,0,0")

    # Simulate moving from 1 m (-32) -> 3 m (-49) -> 6 m (-58) -> 10 m (-67) -> 15 m (-74) -> 20 m (-78)
    expected = [-32, -49, -58, -67, -74, -78]
    for idx, rssi in enumerate(expected, start=1):
        drv.observe("$SCAN_BEGIN")
        drv.observe(f"$AP,Ganeshkrupa,B4:3D:08:66:18:38,{rssi},13,4")
        drv.observe("$SCAN_END,1,3500")

        # T2: query with lowercase BSSID
        pipe = drv.pipeline_snapshot("b4:3d:08:66:18:38")
        assert pipe["matched"] is True
        assert pipe["selected_bssid"] == "B4:3D:08:66:18:38"
        assert pipe["selected_record"]["rssi"] == rssi
        assert pipe["selected_record"]["seq"] == idx

        snap = drv.scan_snapshot()
        assert snap["rows"][0]["rssi"] == rssi
        assert snap["rows"][0]["bssid"] == "B4:3D:08:66:18:38"


def test_t3_chunked_crlf_and_comma_ssid() -> None:
    lp = LineParser()
    # Line split across two chunks + two lines in one chunk + CRLF + comma in SSID
    out1 = lp.feed(b"$AP,Ganesh, Krupa,B4:3D:08:66:18:")
    assert out1 == []
    out2 = lp.feed(b"38,-67,13,4\r\n$AP,SecondNet,AA:BB:CC:DD:EE:FF,-78,6,3\r\n")
    assert len(out2) == 2
    assert isinstance(out2[0], ApScanLine)
    assert out2[0].ssid == "Ganesh, Krupa"
    assert out2[0].rssi == -67
    assert isinstance(out2[1], ApScanLine)
    assert out2[1].rssi == -78


def test_t6_two_track_bursts_do_not_inherit_first_value() -> None:
    drv = V2Driver()
    drv.observe("$STATUS,RX,2.1,AP,13,B4:3D:08:66:18:38,1,-32,5,5000,0,0")

    # Place 1: ~1 m (-32 dBm)
    assert drv.start_track("b4:3d:08:66:18:38", 13, 8)["started"] is True
    for seq in range(1, 9):
        drv.observe(f"$RSSI,B4:3D:08:66:18:38,-32,13,{1000 + seq * 120},{seq}")
    drv.observe("$TRACK_END,8,0,1000")
    s1 = drv.track_snapshot()
    assert [x["rssi"] for x in s1["samples"]] == [-32] * 8

    # Place 2: ~20 m (-78 dBm)
    assert drv.start_track("B4:3D:08:66:18:38", 13, 8)["started"] is True
    for seq in range(1, 9):
        drv.observe(f"$RSSI,B4:3D:08:66:18:38,-78,13,{5000 + seq * 120},{seq}")
    drv.observe("$TRACK_END,8,0,1000")
    s2 = drv.track_snapshot()
    assert [x["rssi"] for x in s2["samples"]] == [-78] * 8
    assert drv.pipeline_snapshot("b4:3d:08:66:18:38")["selected_record"]["rssi"] == -78

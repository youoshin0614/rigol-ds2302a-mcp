"""Offline unit tests using a local Mock TCP Server mimicking a Rigol DS2302A."""

from __future__ import annotations

import csv
import io
import socketserver
import threading
import unittest.mock
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from rigol_mcp import RigolDS2302AClient, is_query_command, validate_channel
from rigol_mcp.analysis import analyze_ripple_waveform, summarize_series
from rigol_mcp import server


def _make_ieee_block(payload: bytes, trailing: bytes = b"\n") -> bytes:
    header = f"#{len(str(len(payload)))}{len(payload)}".encode("ascii")
    return header + payload + trailing


def _make_test_bmp(width: int = 16, height: int = 12) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=(10, 120, 220))
    img.save(buf, format="BMP")
    return buf.getvalue()


class MockRigolState:
    def __init__(self) -> None:
        self.idn = "RIGOL TECHNOLOGIES,DS2302A,DS2A0000000001,00.03.05"
        self.commands: list[str] = []
        self.drop_next_once = False
        self.wav_mode = "NORM"
        self.wav_start = 1
        self.wav_stop = 1400
        self.bmp_bytes = _make_test_bmp()
        self.measurements: dict[str, str] = {
            "VPP": "0.042",
            "VRMS": "0.014",
            "FREQ": "5.000000E+05",
            "OVER": "9.9E37",
        }
        self.channel_state: dict[str, str] = {
            "DISP": "1",
            "PROB": "1.000000",
            "COUP": "DC",
            "BWL": "OFF",
            "SCAL": "1.000000",
            "OFFS": "0.000000",
            "TIM_SCAL": "1.000000E-06",
            "TIM_OFFS": "0.000000",
        }
        # 600,000-point synthetic RAW buffer (values wrap 0..255 deterministically).
        self.raw_total = 600_000
        self.raw_data = np.arange(self.raw_total, dtype=np.uint8)
        self.raw_ranges: list[tuple[int, int]] = []
        self.preamble_raw = (
            "0,2,600000,1,1.0E-08,0.0,0.0,1.0E-03,128.0,0.0"
        )
        # 1400-point NORM synthetic switching ripple: 500 kHz (15 mVpk) + 1 MHz (5 mVpk)
        dt = 20e-9  # 50 MSa/s -> 28 us window across 1400 pts
        t = np.arange(1400, dtype=np.float64) * dt
        v = 0.015 * np.sin(2.0 * np.pi * 500_000.0 * t) + 0.005 * np.sin(
            2.0 * np.pi * 1_000_000.0 * t
        )
        self.norm_yinc = 0.0005  # 0.5 mV/LSB
        self.norm_yorg = 128.0
        self.norm_yref = 0.0
        self.norm_dt = dt
        self.norm_data = np.clip(
            np.round(v / self.norm_yinc + self.norm_yorg), 0, 255
        ).astype(np.uint8)
        self.norm_preamble = (
            f"0,0,{self.norm_data.size},1,{dt:.12e},0.0,0.0,"
            f"{self.norm_yinc:.12e},{self.norm_yorg:.6f},{self.norm_yref:.6f}"
        )


class _ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_cls, state: MockRigolState):
        super().__init__(server_address, handler_cls)
        self.state = state


class _MockRigolHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        state: MockRigolState = self.server.state  # type: ignore[attr-defined]
        while True:
            raw_line = self.rfile.readline()
            if not raw_line:
                break
            cmd = raw_line.decode("ascii", errors="replace").strip()
            if not cmd:
                continue
            state.commands.append(cmd)

            if state.drop_next_once:
                state.drop_next_once = False
                return

            upper = cmd.upper()
            if upper == "*IDN?":
                self.wfile.write((state.idn + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper == "*OPC?":
                self.wfile.write(b"1\n")
                self.wfile.flush()
            elif upper == ":DISP:DATA?":
                self.wfile.write(_make_ieee_block(state.bmp_bytes, trailing=b"\n"))
                self.wfile.flush()
            elif upper.startswith(":MEAS:") and "?" in upper:
                item = upper.split(":MEAS:", 1)[1].split("?", 1)[0].strip()
                val = state.measurements.get(item, "9.9E37")
                self.wfile.write((val + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper.startswith(":WAV:MODE "):
                state.wav_mode = upper.split(None, 1)[1].strip()
            elif upper.startswith(":WAV:STAR "):
                state.wav_start = int(upper.split(None, 1)[1].strip())
            elif upper.startswith(":WAV:STOP "):
                state.wav_stop = int(upper.split(None, 1)[1].strip())
            elif upper == ":WAV:PRE?":
                pre = state.norm_preamble if state.wav_mode == "NORM" else state.preamble_raw
                self.wfile.write((pre + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper == ":WAV:DATA?":
                if state.wav_mode == "NORM":
                    payload = state.norm_data.tobytes()
                else:
                    s_idx = state.wav_start - 1
                    e_idx = state.wav_stop
                    state.raw_ranges.append((state.wav_start, state.wav_stop))
                    payload = state.raw_data[s_idx:e_idx].tobytes()
                self.wfile.write(_make_ieee_block(payload, trailing=b"\n"))
                self.wfile.flush()
            elif upper == ":ACQ:MDEP?":
                self.wfile.write((str(state.raw_total) + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper.endswith(":DISP?"):
                self.wfile.write((state.channel_state["DISP"] + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper.endswith(":PROB?"):
                self.wfile.write((state.channel_state["PROB"] + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper.endswith(":COUP?"):
                self.wfile.write((state.channel_state["COUP"] + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper.endswith(":BWL?"):
                self.wfile.write((state.channel_state["BWL"] + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper == ":TIM:MAIN:SCAL?":
                self.wfile.write((state.channel_state["TIM_SCAL"] + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper == ":TIM:MAIN:OFFS?":
                self.wfile.write((state.channel_state["TIM_OFFS"] + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper.endswith(":SCAL?"):
                self.wfile.write((state.channel_state["SCAL"] + "\n").encode("ascii"))
                self.wfile.flush()
            elif upper.endswith(":OFFS?"):
                self.wfile.write((state.channel_state["OFFS"] + "\n").encode("ascii"))
                self.wfile.flush()
            # All other setter commands produce no output.


@pytest.fixture()
def mock_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = MockRigolState()
    srv = _ReusableTCPServer(("127.0.0.1", 0), _MockRigolHandler, state)
    host, port = srv.server_address
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    client = RigolDS2302AClient(host=host, port=port, timeout=2.0)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setenv("RIGOL_OUTPUT_DIR", str(tmp_path / "captures"))
    monkeypatch.delenv("RIGOL_BATCH", raising=False)

    try:
        yield client, state, tmp_path
    finally:
        client.close()
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def test_validate_channel():
    assert validate_channel(1) == "CHAN1"
    assert validate_channel(2) == "CHAN2"
    for bad in (0, 3, -1, True, False, "1", 1.0):
        with pytest.raises(ValueError):
            validate_channel(bad)  # type: ignore[arg-type]


def test_is_query_command():
    assert is_query_command("*IDN?") is True
    assert is_query_command(":DISP:DATA?") is True
    assert is_query_command(":MEAS:VPP? CHAN1") is True
    assert is_query_command(":MEAS:ITEM? VPP,CHAN1") is True
    assert is_query_command(":RUN") is False
    assert is_query_command(":CHAN1:SCAL 0.02") is False


def test_binary_block_trailing_newline_cleanup_and_reconnect(mock_scope):
    client, state, _ = mock_scope
    bmp = client.capture_bmp()
    assert bmp == state.bmp_bytes
    # Immediately follow with ASCII query to confirm trailing '\n' did not pollute stream.
    idn = client.query("*IDN?")
    assert idn == state.idn

    # Simulate abrupt server disconnect and verify auto-reconnect succeeds.
    state.drop_next_once = True
    assert client.query("*IDN?") == state.idn


def test_raw_chunked_waveform_read_and_scaling(mock_scope):
    client, state, _ = mock_scope
    time_s, voltage_v, preamble = client.read_waveform(channel=1, mode="RAW")

    assert ":STOP" in state.commands
    assert state.raw_ranges == [
        (1, 250_000),
        (250_001, 500_000),
        (500_001, 600_000),
    ]
    assert preamble.points == 600_000
    assert time_s.size == 600_000
    assert voltage_v.size == 600_000
    assert np.isclose(time_s[0], 0.0)
    assert np.isclose(time_s[10], 10 * 1.0e-8)
    expected_v0 = (0 - 128.0 - 0.0) * 1.0e-3
    expected_v128 = (128 - 128.0 - 0.0) * 1.0e-3
    assert np.isclose(voltage_v[0], expected_v0)
    assert np.isclose(voltage_v[128], expected_v128)


def test_measure_items_and_invalid_sentinel(mock_scope):
    _client, _state, _ = mock_scope
    res = server.measure_items(1, ["vpp", "vrms", "freq", "over"])
    assert res["channel"] == 1
    assert res["measurements"]["VPP"] == pytest.approx(0.042)
    assert res["measurements"]["VRMS"] == pytest.approx(0.014)
    assert res["measurements"]["FREQ"] == pytest.approx(500_000.0)
    assert res["measurements"]["OVER"] is None


def test_analyze_ripple_waveform_fft_accuracy():
    fs = 20_000_000.0
    n = 20_000  # 1 ms -> 1 kHz bin spacing
    t = np.arange(n, dtype=np.float64) / fs
    v = (
        1.2
        + 0.020 * np.sin(2.0 * np.pi * 500_000.0 * t)
        + 0.008 * np.sin(2.0 * np.pi * 1_000_000.0 * t)
        + 0.003 * np.sin(2.0 * np.pi * 1_500_000.0 * t)
    )
    report = analyze_ripple_waveform(t, v, top_k=3)
    assert report["v_mean_v"] == pytest.approx(1.2, abs=1e-3)
    expected_vrms = np.sqrt((0.020**2 + 0.008**2 + 0.003**2) / 2.0)
    assert report["vrms_v"] == pytest.approx(expected_vrms, rel=0.02)
    assert report["vpp_v"] == pytest.approx(np.max(v) - np.min(v), rel=1e-6)

    peaks = report["dominant_peaks"]
    assert len(peaks) == 3
    assert peaks[0]["freq_hz"] == pytest.approx(500_000.0, rel=0.01)
    assert peaks[0]["amplitude_v_peak"] == pytest.approx(0.020, rel=0.05)
    assert peaks[1]["freq_hz"] == pytest.approx(1_000_000.0, rel=0.01)
    assert peaks[2]["freq_hz"] == pytest.approx(1_500_000.0, rel=0.01)


def test_capture_screenshot_and_dump_waveform(mock_scope):
    _client, state, _tmp_path = mock_scope
    shot = server.capture_screenshot("check_screen", batch="batchA")
    png_path = Path(shot["path"])
    assert png_path.exists()
    assert png_path.parent.name == "batchA"
    with Image.open(png_path) as img:
        assert img.format == "PNG"
        assert img.size == (16, 12)

    csv_res = server.dump_waveform(1, "wave_norm", mode="NORM", format="csv")
    csv_path = Path(csv_res["path"])
    assert csv_path.exists()
    assert csv_res["points"] == state.norm_data.size
    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["time_s", "voltage_v"]
    assert len(rows) == state.norm_data.size + 1

    npz_res = server.dump_waveform(2, "wave_raw", mode="RAW", format="npz")
    npz_path = Path(npz_res["path"])
    assert npz_path.exists()
    assert npz_res["points"] == state.raw_total
    data = np.load(npz_path)
    assert data["time_s"].size == state.raw_total
    assert data["voltage_v"].size == state.raw_total


def test_configure_channel_order_and_ripple_tool(mock_scope):
    _client, state, _ = mock_scope
    with unittest.mock.patch("rigol_mcp.server.time.sleep"):
        report = server.analyze_power_ripple(
            channel=1,
            probe_ratio=1.0,
            timebase_s=2e-6,
            scale_v=0.02,
            save_artifacts=True,
            restore_state=True,
        )

    assert report["settings"]["coupling"] == "AC"
    assert report["settings"]["bw_limit_20m"] is True
    assert report["restored_state"] is True
    assert Path(report["artifacts"]["screenshot_png"]).exists()
    assert Path(report["artifacts"]["waveform_csv"]).exists()
    assert report["analysis"]["dominant_peaks"][0]["freq_hz"] == pytest.approx(500_000.0, rel=0.05)

    # Confirm safe configuration order: DISP -> PROB -> COUP -> BWL -> SCAL -> OFFS.
    ch_cmds = [c for c in state.commands if c.startswith(":CHAN1:") and "?" not in c]
    assert ch_cmds[:6] == [
        ":CHAN1:DISP ON",
        ":CHAN1:PROB 1.0",
        ":CHAN1:COUP AC",
        ":CHAN1:BWL 20M",
        ":CHAN1:SCAL 0.02",
        ":CHAN1:OFFS 0.0",
    ]


def test_poll_measurements_and_check_thresholds(mock_scope):
    _client, _state, _ = mock_scope
    poll_res = server.poll_measurements(
        channel=1,
        items=["VPP", "OVER"],
        interval_s=0.0,
        count=3,
        csv_filename="poll_test.csv",
    )
    assert Path(poll_res["csv_path"]).exists()
    assert poll_res["summary"]["VPP"]["valid_count"] == 3
    assert poll_res["summary"]["VPP"]["avg"] == pytest.approx(0.042)
    assert poll_res["summary"]["OVER"]["valid_count"] == 0
    assert poll_res["summary"]["OVER"]["invalid_count"] == 3
    assert poll_res["summary"]["OVER"]["avg"] is None

    pass_res = server.check_thresholds(
        1,
        {
            "VPP": {"max": 0.05},
            "FREQ": {"min": 490_000, "max": 510_000},
        },
    )
    assert pass_res["overall_pass"] is True
    assert pass_res["overall_status"] == "PASS"

    fail_res = server.check_thresholds(
        1,
        {
            "VPP": {"max": 0.03},
            "OVER": {"max": 10.0},
        },
    )
    assert fail_res["overall_pass"] is False
    assert fail_res["checks"]["VPP"]["status"] == "FAIL"
    assert fail_res["checks"]["OVER"]["status"] == "FAIL"
    assert "None" in fail_res["checks"]["OVER"]["reason"]


def test_summarize_series():
    s = summarize_series([1.0, None, 3.0, 5.0])
    assert s["valid_count"] == 3
    assert s["invalid_count"] == 1
    assert s["min"] == pytest.approx(1.0)
    assert s["max"] == pytest.approx(5.0)
    assert s["avg"] == pytest.approx(3.0)

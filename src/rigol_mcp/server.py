"""FastMCP server exposing Rigol DS2302A oscilloscope tools over raw TCP SCPI."""

from __future__ import annotations

import csv
import io
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - compatibility with mcp<2
    from mcp.server.fastmcp import FastMCP  # type: ignore[assignment]

from .analysis import analyze_ripple_waveform, summarize_series
from .client import RigolDS2302AClient, is_query_command, validate_channel

mcp = FastMCP("rigol-ds2302a-mcp")

_client: RigolDS2302AClient | None = None


def get_client() -> RigolDS2302AClient:
    """Return the shared lazy-initialized RigolDS2302AClient instance."""
    global _client
    if _client is None:
        _client = RigolDS2302AClient()
    return _client


def resolve_output_path(filename: str, batch: str | None = None) -> Path:
    """Resolve an output artifact path under `<RIGOL_OUTPUT_DIR>/YYYY-MM-DD/[batch]/`.

    Absolute paths are respected directly (parent directories are created as needed).
    """
    raw_path = Path(filename)
    if raw_path.is_absolute():
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        return raw_path

    base_dir = Path(os.getenv("RIGOL_OUTPUT_DIR", "./captures"))
    date_dir = datetime.now().strftime("%Y-%m-%d")
    effective_batch = batch if batch is not None else os.getenv("RIGOL_BATCH")
    target_dir = base_dir / date_dir
    if effective_batch:
        target_dir = target_dir / effective_batch.strip()

    full_path = (target_dir / raw_path).resolve()
    full_path.parent.mkdir(parents=True, exist_ok=True)
    return full_path


def _save_bmp_as_png(bmp_bytes: bytes, output_path: Path) -> Path:
    """Convert raw BMP bytes from `:DISP:DATA?` to a PNG file via Pillow."""
    with Image.open(io.BytesIO(bmp_bytes)) as img:
        img.save(output_path, format="PNG")
    return output_path


def _save_waveform_file(
    time_s: np.ndarray,
    voltage_v: np.ndarray,
    output_path: Path,
    fmt: Literal["csv", "npz"],
    channel: int,
    mode: str,
) -> Path:
    """Persist waveform arrays as CSV or compressed NPZ."""
    fmt_l = fmt.lower()
    if fmt_l == "csv":
        with output_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["time_s", "voltage_v"])
            for t_val, v_val in zip(time_s.tolist(), voltage_v.tolist()):
                writer.writerow([f"{t_val:.12e}", f"{v_val:.12e}"])
    elif fmt_l == "npz":
        np.savez_compressed(
            output_path,
            time_s=time_s,
            voltage_v=voltage_v,
            channel=np.array(channel, dtype=np.int32),
            mode=np.array(mode),
        )
    else:
        raise ValueError(f"Unsupported waveform format {fmt!r}; expected 'csv' or 'npz'")
    return output_path


# ---------------------------------------------------------------------------
# 1. Basic connection and SCPI passthrough
# ---------------------------------------------------------------------------


@mcp.tool()
def scope_info() -> dict[str, Any]:
    """Query `*IDN?` and return current TCP connection metadata."""
    client = get_client()
    idn = client.query("*IDN?")
    return {
        "idn": idn,
        "host": client.host,
        "port": client.port,
        "timeout_s": client.timeout,
        "connected": client.is_connected,
    }


@mcp.tool()
def scpi_command(command: str, wait_opc: bool = True) -> dict[str, Any]:
    """Send a single SCPI command. Queries (containing '?' in the header) return the response."""
    client = get_client()
    query_flag = is_query_command(command)
    result = client.execute(command, wait_opc=wait_opc)
    return {
        "command": command.strip(),
        "is_query": query_flag,
        "response": result,
    }


@mcp.tool()
def scpi_batch(commands: list[str]) -> list[dict[str, Any]]:
    """Execute a list of SCPI commands sequentially and return each result."""
    client = get_client()
    results: list[dict[str, Any]] = []
    for cmd in commands:
        query_flag = is_query_command(cmd)
        response = client.execute(cmd, wait_opc=not query_flag)
        results.append(
            {
                "command": cmd.strip(),
                "is_query": query_flag,
                "response": response,
            }
        )
    return results


@mcp.tool()
def scope_run_control(action: Literal["RUN", "STOP", "SINGLE", "AUTO"]) -> dict[str, str]:
    """Control acquisition state: RUN, STOP, SINGLE, or AUTO setup."""
    cmd_map = {
        "RUN": ":RUN",
        "STOP": ":STOP",
        "SINGLE": ":SING",
        "AUTO": ":AUT",
    }
    action_u = action.upper()
    if action_u not in cmd_map:
        raise ValueError(f"Unsupported action {action!r}; expected RUN/STOP/SINGLE/AUTO")
    client = get_client()
    scpi = cmd_map[action_u]
    timeout_override = max(client.timeout, 15.0) if action_u == "AUTO" else None
    client.write(scpi, wait_opc=True, timeout_override=timeout_override)
    return {"action": action_u, "scpi": scpi, "status": "OK"}


# ---------------------------------------------------------------------------
# 2. Channel, timebase, and trigger configuration
# ---------------------------------------------------------------------------


@mcp.tool()
def configure_channel(
    channel: int,
    scale_v: float,
    offset_v: float = 0.0,
    coupling: Literal["DC", "AC", "GND"] = "DC",
    bw_limit_20m: bool = False,
    probe_ratio: float = 1.0,
    display: bool = True,
) -> dict[str, Any]:
    """Configure channel scale, offset, coupling, 20MHz BW limit, probe ratio, and display."""
    ch = validate_channel(channel)
    coup_u = coupling.upper()
    if coup_u not in ("DC", "AC", "GND"):
        raise ValueError(f"Invalid coupling {coupling!r}; expected DC/AC/GND")
    if scale_v <= 0:
        raise ValueError(f"scale_v must be positive, got {scale_v}")
    if probe_ratio <= 0:
        raise ValueError(f"probe_ratio must be positive, got {probe_ratio}")

    client = get_client()
    bwl_str = "20M" if bw_limit_20m else "OFF"
    disp_str = "ON" if display else "OFF"

    # Configure in safe order: DISP -> PROB -> COUP -> BWL -> SCAL -> OFFS
    # so probe ratio changes never rescale/overwrite the requested V/div setting.
    client.write(f":{ch}:DISP {disp_str}", wait_opc=False)
    client.write(f":{ch}:PROB {probe_ratio}", wait_opc=False)
    client.write(f":{ch}:COUP {coup_u}", wait_opc=False)
    client.write(f":{ch}:BWL {bwl_str}", wait_opc=False)
    client.write(f":{ch}:SCAL {scale_v}", wait_opc=False)
    client.write(f":{ch}:OFFS {offset_v}", wait_opc=True)

    return {
        "channel": channel,
        "display": display,
        "probe_ratio": probe_ratio,
        "coupling": coup_u,
        "bw_limit_20m": bw_limit_20m,
        "scale_v": scale_v,
        "offset_v": offset_v,
    }


@mcp.tool()
def configure_timebase(scale_s: float, offset_s: float = 0.0) -> dict[str, float]:
    """Configure horizontal timebase scale (s/div) and trigger offset (s)."""
    if scale_s <= 0:
        raise ValueError(f"scale_s must be positive, got {scale_s}")
    client = get_client()
    client.write(f":TIM:MAIN:SCAL {scale_s}", wait_opc=False)
    client.write(f":TIM:MAIN:OFFS {offset_s}", wait_opc=True)
    return {"scale_s": scale_s, "offset_s": offset_s}


@mcp.tool()
def configure_edge_trigger(
    source: Literal["CHAN1", "CHAN2", "EXT"],
    level_v: float,
    slope: Literal["POS", "NEG", "RFAL"] = "POS",
    sweep: Literal["AUTO", "NORM", "SING"] = "AUTO",
) -> dict[str, Any]:
    """Configure edge trigger source, level, slope, and sweep mode."""
    src_u = source.upper()
    slope_u = slope.upper()
    sweep_u = sweep.upper()
    if src_u not in ("CHAN1", "CHAN2", "EXT"):
        raise ValueError(f"Invalid trigger source {source!r}; expected CHAN1/CHAN2/EXT")
    if slope_u not in ("POS", "NEG", "RFAL"):
        raise ValueError(f"Invalid trigger slope {slope!r}; expected POS/NEG/RFAL")
    if sweep_u not in ("AUTO", "NORM", "SING"):
        raise ValueError(f"Invalid trigger sweep {sweep!r}; expected AUTO/NORM/SING")

    client = get_client()
    client.write(":TRIG:MODE EDGE", wait_opc=False)
    client.write(f":TRIG:EDG:SOUR {src_u}", wait_opc=False)
    client.write(f":TRIG:EDG:SLOP {slope_u}", wait_opc=False)
    client.write(f":TRIG:EDG:LEV {level_v}", wait_opc=False)
    client.write(f":TRIG:SWE {sweep_u}", wait_opc=True)
    return {
        "mode": "EDGE",
        "source": src_u,
        "level_v": level_v,
        "slope": slope_u,
        "sweep": sweep_u,
    }


# ---------------------------------------------------------------------------
# 3. Automated measurements and power ripple analysis
# ---------------------------------------------------------------------------


@mcp.tool()
def measure_items(channel: int, items: list[str]) -> dict[str, Any]:
    """Batch-read measurement items; Rigol invalid values (>1e36, e.g. 9.9E37) map to None."""
    validate_channel(channel)
    client = get_client()
    measurements: dict[str, float | None] = {}
    for item in items:
        key = item.strip().upper()
        measurements[key] = client.measure_item(channel, key)
    return {
        "channel": channel,
        "measurements": measurements,
    }


@mcp.tool()
def analyze_power_ripple(
    channel: int = 1,
    probe_ratio: float = 1.0,
    timebase_s: float = 2e-6,
    scale_v: float = 0.02,
    save_artifacts: bool = True,
    mode: Literal["NORM", "RAW"] = "NORM",
    restore_state: bool = False,
    batch: str | None = None,
) -> dict[str, Any]:
    """Switch to AC-coupled 20MHz-BW ripple mode, capture waveform, compute Vpp/Vrms/FFT peaks."""
    validate_channel(channel)
    mode_u = mode.upper()
    if mode_u not in ("NORM", "RAW"):
        raise ValueError(f"mode must be 'NORM' or 'RAW', got {mode!r}")

    client = get_client()
    previous_state = client.snapshot_channel_state(channel) if restore_state else None
    artifacts: dict[str, str] = {}

    try:
        configure_channel(
            channel=channel,
            scale_v=scale_v,
            offset_v=0.0,
            coupling="AC",
            bw_limit_20m=True,
            probe_ratio=probe_ratio,
            display=True,
        )
        configure_timebase(scale_s=timebase_s, offset_s=0.0)
        # Allow input coupling relay / 20 MHz filter to settle.
        time.sleep(0.4)

        time_s, voltage_v, preamble = client.read_waveform(channel=channel, mode=mode_u)
        analysis = analyze_ripple_waveform(time_s, voltage_v, top_k=3)

        if save_artifacts:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            png_path = resolve_output_path(f"ripple_ch{channel}_{stamp}.png", batch=batch)
            csv_path = resolve_output_path(f"ripple_ch{channel}_{stamp}.csv", batch=batch)

            bmp_bytes = client.capture_bmp()
            _save_bmp_as_png(bmp_bytes, png_path)
            _save_waveform_file(time_s, voltage_v, csv_path, "csv", channel, mode_u)
            artifacts = {
                "screenshot_png": str(png_path),
                "waveform_csv": str(csv_path),
            }

        return {
            "channel": channel,
            "mode": mode_u,
            "settings": {
                "coupling": "AC",
                "bw_limit_20m": True,
                "probe_ratio": probe_ratio,
                "scale_v": scale_v,
                "timebase_s": timebase_s,
            },
            "preamble": {
                "points": preamble.points,
                "xincrement": preamble.xincrement,
                "xorigin": preamble.xorigin,
                "yincrement": preamble.yincrement,
                "yorigin": preamble.yorigin,
                "yreference": preamble.yreference,
            },
            "analysis": analysis,
            "artifacts": artifacts,
            "restored_state": restore_state,
        }
    finally:
        if previous_state is not None:
            client.restore_channel_state(channel, previous_state)


# ---------------------------------------------------------------------------
# 4. Screenshot and waveform storage
# ---------------------------------------------------------------------------


@mcp.tool()
def capture_screenshot(filename: str, batch: str | None = None) -> dict[str, Any]:
    """Capture screen BMP via `:DISP:DATA?`, convert to PNG with Pillow, and return absolute path."""
    if not filename.strip():
        raise ValueError("filename must not be empty")
    name = filename if filename.lower().endswith(".png") else f"{filename}.png"
    output_path = resolve_output_path(name, batch=batch)
    client = get_client()
    bmp_bytes = client.capture_bmp()
    _save_bmp_as_png(bmp_bytes, output_path)
    return {
        "path": str(output_path),
        "bmp_bytes": len(bmp_bytes),
        "png_bytes": output_path.stat().st_size,
    }


@mcp.tool()
def dump_waveform(
    channel: int,
    filename: str,
    mode: Literal["NORM", "RAW"] = "NORM",
    format: Literal["csv", "npz"] = "csv",
    batch: str | None = None,
) -> dict[str, Any]:
    """Read waveform (NORM or chunked RAW <=250k pts/chunk) and save scaled time_s/voltage_v."""
    validate_channel(channel)
    mode_u = mode.upper()
    fmt_l = format.lower()
    if mode_u not in ("NORM", "RAW"):
        raise ValueError(f"mode must be 'NORM' or 'RAW', got {mode!r}")
    if fmt_l not in ("csv", "npz"):
        raise ValueError(f"format must be 'csv' or 'npz', got {format!r}")

    suffix = f".{fmt_l}"
    name = filename if filename.lower().endswith(suffix) else f"{filename}{suffix}"
    output_path = resolve_output_path(name, batch=batch)

    client = get_client()
    time_s, voltage_v, preamble = client.read_waveform(channel=channel, mode=mode_u)
    _save_waveform_file(time_s, voltage_v, output_path, fmt_l, channel, mode_u)  # type: ignore[arg-type]

    return {
        "channel": channel,
        "mode": mode_u,
        "format": fmt_l,
        "path": str(output_path),
        "points": int(voltage_v.size),
        "preamble_points": preamble.points,
        "xincrement_s": preamble.xincrement,
        "yincrement_v": preamble.yincrement,
    }


# ---------------------------------------------------------------------------
# 5. Automated test helpers
# ---------------------------------------------------------------------------


@mcp.tool()
def poll_measurements(
    channel: int,
    items: list[str],
    interval_s: float = 1.0,
    count: int = 10,
    csv_filename: str = "poll_log.csv",
    batch: str | None = None,
) -> dict[str, Any]:
    """Poll measurement items at a fixed interval, stream rows to CSV, and return stats summary."""
    validate_channel(channel)
    if not items:
        raise ValueError("items must not be empty")
    if count <= 0:
        raise ValueError(f"count must be positive, got {count}")
    if interval_s < 0:
        raise ValueError(f"interval_s must be non-negative, got {interval_s}")

    keys = [item.strip().upper() for item in items]
    output_path = resolve_output_path(csv_filename, batch=batch)
    client = get_client()

    series: dict[str, list[float | None]] = {k: [] for k in keys}
    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["index", "timestamp", *keys])
        for idx in range(1, count + 1):
            ts = datetime.now().isoformat(timespec="milliseconds")
            row_vals: list[float | None] = []
            for key in keys:
                val = client.measure_item(channel, key)
                series[key].append(val)
                row_vals.append(val)
            writer.writerow(
                [idx, ts, *["" if v is None else f"{v:.12g}" for v in row_vals]]
            )
            f.flush()
            if idx < count and interval_s > 0:
                time.sleep(interval_s)

    summary = {key: summarize_series(vals) for key, vals in series.items()}
    return {
        "channel": channel,
        "count": count,
        "interval_s": interval_s,
        "csv_path": str(output_path),
        "summary": summary,
    }


@mcp.tool()
def check_thresholds(
    channel: int,
    rules: dict[str, dict[str, float]],
) -> dict[str, Any]:
    """Sample measurements and evaluate min/max threshold rules, returning a PASS/FAIL report."""
    validate_channel(channel)
    if not rules:
        raise ValueError("rules must not be empty")

    client = get_client()
    results: dict[str, dict[str, Any]] = {}
    overall_pass = True

    for raw_item, bounds in rules.items():
        key = raw_item.strip().upper()
        measured = client.measure_item(channel, key)
        min_limit = bounds.get("min")
        max_limit = bounds.get("max")

        reasons: list[str] = []
        if measured is None:
            passed = False
            reasons.append("measurement invalid (None / 9.9E37)")
        else:
            passed = True
            if min_limit is not None and measured < min_limit:
                passed = False
                reasons.append(f"{measured:.6g} < min {min_limit:.6g}")
            if max_limit is not None and measured > max_limit:
                passed = False
                reasons.append(f"{measured:.6g} > max {max_limit:.6g}")

        if not passed:
            overall_pass = False

        results[key] = {
            "measured": measured,
            "min": min_limit,
            "max": max_limit,
            "status": "PASS" if passed else "FAIL",
            "reason": "; ".join(reasons) if reasons else "within limits",
        }

    return {
        "channel": channel,
        "overall_status": "PASS" if overall_pass else "FAIL",
        "overall_pass": overall_pass,
        "checks": results,
    }


def main() -> None:
    """Entry point for running the FastMCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

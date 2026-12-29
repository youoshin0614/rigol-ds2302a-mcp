"""Raw TCP Socket SCPI client for the Rigol DS2302A oscilloscope."""

from __future__ import annotations

import math
import os
import select
import socket
import threading
from dataclasses import dataclass
from typing import Callable, Literal, TypeVar

import numpy as np

DEFAULT_HOST = "192.168.1.100"
DEFAULT_PORT = 5555
DEFAULT_TIMEOUT = 5.0
INVALID_MEASUREMENT_THRESHOLD = 1e36
RAW_CHUNK_SIZE = 250_000
MAX_RECV_CHUNK = 65536

_T = TypeVar("_T")


def validate_channel(channel: int) -> str:
    """Validate that channel is strictly integer 1 or 2 for Rigol DS2302A."""
    if isinstance(channel, bool) or not isinstance(channel, int) or channel not in (1, 2):
        raise ValueError(f"DS2302A only supports channel 1 or 2, got {channel!r}")
    return f"CHAN{channel}"


def is_query_command(command: str) -> bool:
    """Return True if the SCPI command is a query (handles arguments after '?')."""
    text = command.strip()
    if not text:
        return False
    last_segment = text.split(";")[-1].strip()
    if not last_segment:
        return False
    first_token = last_segment.split(None, 1)[0]
    return first_token.endswith("?")


def parse_measurement_value(raw: str) -> float | None:
    """Parse Rigol SCPI measurement string; map invalid sentinels (>1e36, NaN, Inf) to None."""
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if math.isnan(value) or math.isinf(value) or abs(value) > INVALID_MEASUREMENT_THRESHOLD:
        return None
    return value


@dataclass(frozen=True)
class WaveformPreamble:
    """Parsed response of `:WAV:PRE?` on Rigol DS2000A series."""

    format: int
    type: int
    points: int
    count: int
    xincrement: float
    xorigin: float
    xreference: float
    yincrement: float
    yorigin: float
    yreference: float

    @classmethod
    def parse(cls, raw: str) -> "WaveformPreamble":
        parts = [p.strip() for p in raw.strip().split(",") if p.strip() != ""]
        if len(parts) < 10:
            raise ValueError(f"Invalid :WAV:PRE? response (expected 10 fields): {raw!r}")
        return cls(
            format=int(float(parts[0])),
            type=int(float(parts[1])),
            points=int(float(parts[2])),
            count=int(float(parts[3])),
            xincrement=float(parts[4]),
            xorigin=float(parts[5]),
            xreference=float(parts[6]),
            yincrement=float(parts[7]),
            yorigin=float(parts[8]),
            yreference=float(parts[9]),
        )


class RigolDS2302AClient:
    """Thread-safe raw TCP SCPI client with auto-reconnect and IEEE 488.2 block parsing."""

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        timeout: float | None = None,
    ) -> None:
        self.host = host if host is not None else os.getenv("RIGOL_HOST", DEFAULT_HOST)
        self.port = int(port if port is not None else os.getenv("RIGOL_PORT", str(DEFAULT_PORT)))
        self.timeout = float(
            timeout if timeout is not None else os.getenv("RIGOL_TIMEOUT", str(DEFAULT_TIMEOUT))
        )
        self._sock: socket.socket | None = None
        self._lock = threading.RLock()

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        """Open a TCP connection to the oscilloscope."""
        with self._lock:
            self._close_unlocked()
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = sock

    def close(self) -> None:
        """Close the active TCP connection."""
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            finally:
                self._sock = None

    def _ensure_connected_unlocked(self) -> socket.socket:
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        return self._sock

    def _with_reconnect(self, fn: Callable[[], _T]) -> _T:
        with self._lock:
            last_error: BaseException | None = None
            for attempt in range(2):
                try:
                    self._ensure_connected_unlocked()
                    return fn()
                except (socket.timeout, ConnectionError, BrokenPipeError, OSError) as exc:
                    last_error = exc
                    self._close_unlocked()
                    if attempt == 0:
                        continue
            assert last_error is not None
            raise last_error

    def _send_line_unlocked(self, command: str) -> None:
        sock = self._ensure_connected_unlocked()
        payload = (command.strip() + "\n").encode("ascii")
        sock.sendall(payload)

    def _recv_exact_unlocked(self, n: int) -> bytes:
        sock = self._ensure_connected_unlocked()
        if n <= 0:
            return b""
        buf = bytearray()
        while len(buf) < n:
            remaining = n - len(buf)
            chunk = sock.recv(min(remaining, MAX_RECV_CHUNK))
            if not chunk:
                raise ConnectionError(
                    f"Connection closed by oscilloscope after {len(buf)}/{n} bytes"
                )
            buf.extend(chunk)
        return bytes(buf)

    def _recv_line_unlocked(self) -> str:
        sock = self._ensure_connected_unlocked()
        buf = bytearray()
        while True:
            ch = sock.recv(1)
            if not ch:
                if not buf:
                    raise ConnectionError("Connection closed by oscilloscope while reading line")
                break
            if ch == b"\n":
                break
            buf.extend(ch)
        return buf.rstrip(b"\r").decode("ascii", errors="replace").strip()

    def _drain_trailing_newline_unlocked(self, timeout_s: float = 0.05) -> None:
        """Consume any trailing CR/LF left after an IEEE 488.2 binary block without dropping data."""
        sock = self._sock
        if sock is None:
            return
        wait = timeout_s
        while True:
            readable, _, _ = select.select([sock], [], [], wait)
            if not readable:
                break
            peeked = sock.recv(1, socket.MSG_PEEK)
            if not peeked:
                # Peer closed the socket cleanly; let the next call reconnect.
                self._close_unlocked()
                break
            if peeked in (b"\r", b"\n"):
                sock.recv(1)
                wait = 0.01
            else:
                break

    def _apply_timeout_unlocked(self, timeout_override: float | None) -> float:
        sock = self._ensure_connected_unlocked()
        old_timeout = sock.gettimeout()
        if timeout_override is not None:
            sock.settimeout(timeout_override)
        return self.timeout if old_timeout is None else old_timeout

    def _restore_timeout_unlocked(self, old_timeout: float) -> None:
        if self._sock is not None:
            try:
                self._sock.settimeout(old_timeout)
            except OSError:
                pass

    def write(
        self,
        command: str,
        wait_opc: bool = True,
        timeout_override: float | None = None,
    ) -> None:
        """Send a non-query SCPI command, optionally synchronizing via `*OPC?`."""
        cmd = command.strip()
        if not cmd:
            raise ValueError("SCPI command must not be empty")
        effective_timeout = timeout_override
        if effective_timeout is None and cmd.upper().startswith(":AUT"):
            effective_timeout = max(self.timeout, 15.0)

        def _op() -> None:
            old = self._apply_timeout_unlocked(effective_timeout)
            try:
                self._send_line_unlocked(cmd)
                if wait_opc:
                    self._send_line_unlocked("*OPC?")
                    self._recv_line_unlocked()
            finally:
                self._restore_timeout_unlocked(old)

        self._with_reconnect(_op)

    def query(self, command: str, timeout_override: float | None = None) -> str:
        """Send a query SCPI command and return the trimmed ASCII line response."""
        cmd = command.strip()
        if not cmd:
            raise ValueError("SCPI query command must not be empty")

        def _op() -> str:
            old = self._apply_timeout_unlocked(timeout_override)
            try:
                self._send_line_unlocked(cmd)
                return self._recv_line_unlocked()
            finally:
                self._restore_timeout_unlocked(old)

        return self._with_reconnect(_op)

    def query_binary_block(
        self,
        command: str,
        timeout_override: float | None = None,
    ) -> bytes:
        """Query an IEEE 488.2 definite-length binary block (`#<n><len><data>`)."""
        cmd = command.strip()
        if not cmd:
            raise ValueError("SCPI binary query command must not be empty")

        def _op() -> bytes:
            old = self._apply_timeout_unlocked(timeout_override)
            try:
                self._send_line_unlocked(cmd)
                # Find '#' marker, skipping any stray CR/LF bytes.
                while True:
                    marker = self._recv_exact_unlocked(1)
                    if marker in (b"\r", b"\n"):
                        continue
                    if marker != b"#":
                        raise ValueError(
                            f"Expected IEEE 488.2 '#' header for {cmd!r}, got {marker!r}"
                        )
                    break

                ndigits_raw = self._recv_exact_unlocked(1)
                if not ndigits_raw.isdigit():
                    raise ValueError(
                        f"Invalid IEEE 488.2 header digit count for {cmd!r}: {ndigits_raw!r}"
                    )
                ndigits = int(ndigits_raw)
                if ndigits <= 0 or ndigits > 9:
                    raise ValueError(
                        f"Unsupported IEEE 488.2 indefinite/invalid block header: #{ndigits}"
                    )
                length_raw = self._recv_exact_unlocked(ndigits)
                if not length_raw.isdigit():
                    raise ValueError(
                        f"Invalid IEEE 488.2 byte count for {cmd!r}: {length_raw!r}"
                    )
                length = int(length_raw)
                payload = self._recv_exact_unlocked(length)
                self._drain_trailing_newline_unlocked()
                return payload
            finally:
                self._restore_timeout_unlocked(old)

        return self._with_reconnect(_op)

    def execute(self, command: str, wait_opc: bool = True) -> str:
        """Execute a single SCPI command; returns response for queries or 'OK' for writes."""
        if is_query_command(command):
            return self.query(command)
        self.write(command, wait_opc=wait_opc)
        return "OK"

    def measure_item(self, channel: int, item: str) -> float | None:
        """Read a single automated measurement item for channel 1 or 2."""
        ch_name = validate_channel(channel)
        item_name = item.strip().upper()
        if not item_name:
            raise ValueError("Measurement item name must not be empty")
        raw = self.query(f":MEAS:{item_name}? {ch_name}")
        return parse_measurement_value(raw)

    def capture_bmp(self) -> bytes:
        """Capture the oscilloscope display as raw BMP bytes via `:DISP:DATA?`."""
        return self.query_binary_block(":DISP:DATA?", timeout_override=max(self.timeout, 15.0))

    def snapshot_channel_state(self, channel: int) -> dict[str, str]:
        """Snapshot channel and timebase settings so ripple tests can optionally restore them."""
        ch = validate_channel(channel)
        return {
            "display": self.query(f":{ch}:DISP?"),
            "probe": self.query(f":{ch}:PROB?"),
            "coupling": self.query(f":{ch}:COUP?"),
            "bwlimit": self.query(f":{ch}:BWL?"),
            "scale": self.query(f":{ch}:SCAL?"),
            "offset": self.query(f":{ch}:OFFS?"),
            "timebase_scale": self.query(":TIM:MAIN:SCAL?"),
            "timebase_offset": self.query(":TIM:MAIN:OFFS?"),
        }

    def restore_channel_state(self, channel: int, state: dict[str, str]) -> None:
        """Restore channel and timebase settings captured by `snapshot_channel_state`."""
        ch = validate_channel(channel)
        with self._lock:
            self.write(f":{ch}:DISP {state['display']}", wait_opc=False)
            self.write(f":{ch}:PROB {state['probe']}", wait_opc=False)
            self.write(f":{ch}:COUP {state['coupling']}", wait_opc=False)
            self.write(f":{ch}:BWL {state['bwlimit']}", wait_opc=False)
            self.write(f":{ch}:SCAL {state['scale']}", wait_opc=False)
            self.write(f":{ch}:OFFS {state['offset']}", wait_opc=False)
            self.write(f":TIM:MAIN:SCAL {state['timebase_scale']}", wait_opc=False)
            self.write(f":TIM:MAIN:OFFS {state['timebase_offset']}", wait_opc=True)

    def read_waveform(
        self,
        channel: int,
        mode: Literal["NORM", "RAW"] = "NORM",
        chunk_size: int = RAW_CHUNK_SIZE,
    ) -> tuple[np.ndarray, np.ndarray, WaveformPreamble]:
        """Read waveform data and convert raw uint8 samples to `(time_s, voltage_v, preamble)`."""
        ch_name = validate_channel(channel)
        mode_u = mode.upper()
        if mode_u not in ("NORM", "RAW"):
            raise ValueError(f"Waveform mode must be 'NORM' or 'RAW', got {mode!r}")
        eff_chunk = min(max(1, int(chunk_size)), RAW_CHUNK_SIZE)

        with self._lock:
            if mode_u == "RAW":
                # DS2000A requires acquisition to be stopped before reading deep RAW memory.
                self.write(":STOP", wait_opc=True)

            self.write(f":WAV:SOUR {ch_name}", wait_opc=False)
            self.write(f":WAV:MODE {mode_u}", wait_opc=False)
            self.write(":WAV:FORM BYTE", wait_opc=True)

            preamble = WaveformPreamble.parse(self.query(":WAV:PRE?"))

            if mode_u == "NORM":
                raw_bytes = self.query_binary_block(
                    ":WAV:DATA?",
                    timeout_override=max(self.timeout, 15.0),
                )
            else:
                total_points = preamble.points
                if total_points <= 0:
                    mdep_raw = self.query(":ACQ:MDEP?").strip()
                    try:
                        total_points = int(float(mdep_raw))
                    except ValueError as exc:
                        raise RuntimeError(
                            f"Could not determine RAW waveform depth from preamble or :ACQ:MDEP? ({mdep_raw!r})"
                        ) from exc

                chunks: list[bytes] = []
                for start in range(1, total_points + 1, eff_chunk):
                    stop = min(start + eff_chunk - 1, total_points)
                    self.write(f":WAV:STAR {start}", wait_opc=False)
                    self.write(f":WAV:STOP {stop}", wait_opc=False)
                    chunk = self.query_binary_block(
                        ":WAV:DATA?",
                        timeout_override=max(self.timeout, 20.0),
                    )
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)

        raw_arr = np.frombuffer(raw_bytes, dtype=np.uint8).astype(np.float64)
        voltage_v = (raw_arr - preamble.yorigin - preamble.yreference) * preamble.yincrement
        indices = np.arange(raw_arr.size, dtype=np.float64)
        time_s = (indices - preamble.xreference) * preamble.xincrement + preamble.xorigin
        return time_s, voltage_v, preamble

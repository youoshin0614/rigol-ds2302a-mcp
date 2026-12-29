"""Live smoke test connecting directly to Rigol DS2302A over raw TCP SCPI."""

from __future__ import annotations

import os
import sys

from rigol_mcp import server
from rigol_mcp.client import DEFAULT_HOST, DEFAULT_PORT, RigolDS2302AClient


def main() -> int:
    host = os.getenv("RIGOL_HOST", DEFAULT_HOST)
    port = int(os.getenv("RIGOL_PORT", str(DEFAULT_PORT)))
    print(f"[smoke_test] Connecting to Rigol DS2302A at {host}:{port} ...")

    client = RigolDS2302AClient(host=host, port=port)
    server._client = client

    try:
        info = server.scope_info()
        print(f"[smoke_test] *IDN? => {info['idn']}")

        meas = server.measure_items(1, ["VPP", "VRMS", "FREQ"])
        print(f"[smoke_test] CHAN1 measurements => {meas['measurements']}")

        shot = server.capture_screenshot("smoke_test_ch1.png")
        print(f"[smoke_test] Screenshot saved => {shot['path']} ({shot['png_bytes']} bytes)")
        return 0
    except (TimeoutError, OSError, ConnectionError) as exc:
        print(
            f"[smoke_test] Oscilloscope at {host}:{port} is unreachable or offline: {exc}",
            file=sys.stderr,
        )
        return 2
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())

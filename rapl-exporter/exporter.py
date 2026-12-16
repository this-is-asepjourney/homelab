import os
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

RAPL_PATH = Path(os.getenv("RAPL_PATH", "/host-sys/class/powercap"))
SAMPLE_INTERVAL_SEC = float(os.getenv("RAPL_SAMPLE_INTERVAL_SEC", "2.0"))

_lock = threading.Lock()
_states = {}


def read_int(path: Path) -> int:
    return int(path.read_text().strip())


def sample_once() -> None:
    now = time.monotonic()
    for energy_file in RAPL_PATH.glob("intel-rapl:*/energy_uj"):
        domain_path = energy_file.parent
        try:
            name = (domain_path / "name").read_text().strip()
            current = read_int(energy_file)
            maximum = read_int(domain_path / "max_energy_range_uj")
        except (OSError, ValueError):
            continue

        key = str(domain_path)
        with _lock:
            if key not in _states:
                _states[key] = {
                    "name": name,
                    "previous": current,
                    "total": current / 1_000_000.0,
                    "time": now,
                    "power": 0.0,
                }
            else:
                state = _states[key]
                elapsed = now - state["time"]
                delta = current - state["previous"]

                if delta < 0:
                    if state["previous"] > maximum * 0.9 and current < maximum * 0.1:
                        delta = maximum - state["previous"] + current
                    else:
                        delta = current

                if elapsed > 0.05:
                    inst_w = max(delta, 0) / 1_000_000.0 / elapsed
                    # Light EMA smoothing (70% new, 30% previous) to avoid spike noise
                    prev_w = state["power"]
                    state["power"] = inst_w if prev_w <= 0 else (0.7 * inst_w + 0.3 * prev_w)

                state["name"] = name
                state["total"] += max(delta, 0) / 1_000_000.0
                state["previous"] = current
                state["time"] = now


def _sampler_loop() -> None:
    while True:
        try:
            sample_once()
        except Exception:
            pass
        time.sleep(max(0.5, SAMPLE_INTERVAL_SEC))


def render_metrics() -> str:
    output = [
        "# HELP rapl_energy_joules_total Energy consumed by RAPL domain since exporter start.",
        "# TYPE rapl_energy_joules_total counter",
        "# HELP rapl_power_watts Estimated instantaneous power from RAPL (2s background sampler).",
        "# TYPE rapl_power_watts gauge",
    ]
    with _lock:
        snapshot = list(_states.values())

    for state in snapshot:
        label = state["name"].replace("\\", "\\\\").replace('"', '\\"')
        output.append(f'rapl_energy_joules_total{{domain="{label}"}} {state["total"]:.6f}')
        output.append(f'rapl_power_watts{{domain="{label}"}} {state["power"]:.4f}')

    return "\n".join(output) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            data = render_metrics().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    sample_once()
    threading.Thread(target=_sampler_loop, daemon=True).start()
    print(f"RAPL exporter listening on :9112 (interval={SAMPLE_INTERVAL_SEC}s)", flush=True)
    HTTPServer(("0.0.0.0", 9112), Handler).serve_forever()

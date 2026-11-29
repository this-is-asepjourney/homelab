import glob
import os
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

RAPL_PATH = Path(os.getenv(
    "RAPL_PATH", "/host-sys/class/powercap"
))

states = {}

def read_int(path):
    return int(path.read_text().strip())

def collect():
    output = [
        "# HELP rapl_energy_joules_total Energy consumed by RAPL domain since exporter start.",
        "# TYPE rapl_energy_joules_total counter",
        "# HELP rapl_power_watts Estimated instantaneous power from RAPL.",
        "# TYPE rapl_power_watts gauge",
    ]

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

        if key not in states:
            states[key] = {
                "previous": current,
                "total": current / 1_000_000,
                "time": now,
                "power": 0.0,
            }
        else:
            state = states[key]
            elapsed = now - state["time"]
            delta = current - state["previous"]

            if delta < 0:
                if state["previous"] > maximum * 0.9 and current < maximum * 0.1:
                    delta = maximum - state["previous"] + current
                else:
                    delta = current

            if elapsed > 0:
                state["power"] = (delta / 1_000_000) / elapsed

            state["total"] += max(delta, 0) / 1_000_000
            state["previous"] = current
            state["time"] = now

        state = states[key]
        label = name.replace("\\", "\\\\").replace('"', '\\"')

        output.append(
            f'rapl_energy_joules_total{{domain="{label}"}} {state["total"]}'
        )
        output.append(
            f'rapl_power_watts{{domain="{label}"}} {state["power"]}'
        )

    return "\n".join(output) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            data = collect().encode()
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


print("RAPL exporter listening on :9112", flush=True)
HTTPServer(("0.0.0.0", 9112), Handler).serve_forever()

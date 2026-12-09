"""Run exporter.py against dev/mock_octopus.py and check its output.

    python3 dev/smoke_test.py

It starts the mock, starts the exporter on a spare port, waits for both polling
tiers to finish, then checks that every metric family defined in exporter.py
has at least one sample and that a few values match the mock's data. A second
check points the exporter at a server that redirects to another host and fails
if the API key reaches that host. It exits non-zero and prints what is wrong if
anything fails.
"""

import http.server
import os
import re
import socket
# Only ever runs exporter.py with a fixed argument list.
import subprocess  # nosec B404
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "dev"))
import mock_octopus  # noqa: E402

# Values the mock's data set should produce.
EXPECTED = {
    "octopus_up": 1,
    "octopus_inventory_up": 1,
    "octopus_spaces": 2,
    'octopus_tasks{state="Queued"}': 2,
    "octopus_tasks_waiting_for_intervention": 1,
    "octopus_task_cap": 5,
    'octopus_license_usage{limit="Projects"}': 92,
    'octopus_deployment_freezes{status="active"}': 1,
    'octopus_deployment_recovery_seconds_count{environment="Production",space="Default"}': 1,
}


# Families that only get samples after a change between two polls, which one run can't produce.
NEEDS_TWO_POLLS = {
    "octopus_interruption_wait_seconds",  # recorded when a pending interruption disappears
}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def families():
    source = (ROOT / "exporter.py").read_text()
    return sorted(set(re.findall(r'(?:Gauge|Counter|Histogram)\(\s*"(octopus_[a-z_]+)"', source)))


def samples(text):
    found = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.rpartition(" ")
            found[key] = float(value)
    return found


def run_exporter(octopus_url, done, extra_env=None, wait=60):
    """Start exporter.py against octopus_url and return (samples, log) once done(samples) is true."""
    port = free_port()
    env = dict(os.environ, OCTOPUS_URL=octopus_url, OCTOPUS_API_KEY=mock_octopus.API_KEY,
               LISTEN_PORT=str(port), PYTHONUNBUFFERED="1", **(extra_env or {}))
    exporter = subprocess.Popen([sys.executable, str(ROOT / "exporter.py")], env=env,  # nosec B603
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    values = {}
    try:
        deadline = time.time() + wait
        while time.time() < deadline and exporter.poll() is None:
            time.sleep(1)
            try:
                # A fixed http://127.0.0.1 URL, so B310's file:// concern doesn't apply.
                url = f"http://127.0.0.1:{port}/metrics"
                values = samples(urllib.request.urlopen(url, timeout=5).read().decode())  # nosec B310
            except OSError:
                continue
            if done(values):
                break
    finally:
        exporter.terminate()
        log = exporter.communicate(timeout=10)[0]
    return values, log


def check_metrics():
    """Every metric family has samples and known values match the mock's data."""
    mock_port = free_port()
    threading.Thread(target=mock_octopus.serve, args=(mock_port,), daemon=True).start()
    values, log = run_exporter(f"http://127.0.0.1:{mock_port}",
                               lambda v: v.get("octopus_up") == 1 and v.get("octopus_inventory_up") == 1)
    problems = []
    for name in families():
        if name in NEEDS_TWO_POLLS:
            continue
        if not any(re.match(rf"{name}(_total|_bucket|_count|_sum)?(\{{|$)", k) for k in values):
            problems.append(f"no samples for {name}")
    for key, want in EXPECTED.items():
        got = next((v for k, v in values.items() if k == key or _same_labels(k, key)), None)
        if got != want:
            problems.append(f"{key}: expected {want}, got {got}")
    return problems, log


def check_redirect_keeps_key():
    """A redirect to another host must not receive the API key (requests would resend custom headers)."""
    received = []

    class Capture(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append(self.headers.get("X-Octopus-ApiKey"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    capture = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture)
    target = f"http://127.0.0.1:{capture.server_address[1]}"

    class Redirect(Capture):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", target + self.path)
            self.end_headers()

    redirect = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    for server in (capture, redirect):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    values, log = run_exporter(f"http://127.0.0.1:{redirect.server_address[1]}",
                               lambda v: "octopus_up" in v, wait=20)
    problems = []
    if any(received):
        problems.append("the API key was sent to the redirect target")
    if values.get("octopus_up") != 0:
        problems.append(f"octopus_up should be 0 behind a redirect, got {values.get('octopus_up')}")
    if "redirect" not in log:
        problems.append("the log doesn't explain the redirect")
    return problems, log


def main():
    failed = False
    for check in (check_metrics, check_redirect_keeps_key):
        problems, log = check()
        if problems:
            failed = True
            print(f"FAIL {check.__name__}\n  " + "\n  ".join(problems) + "\n\nExporter log:\n" + log)
        else:
            print(f"OK   {check.__name__}")
    if not failed:
        print(f"All checks passed: {len(families())} metric families, {len(EXPECTED)} value checks, redirect safety")
    return 1 if failed else 0


def _same_labels(actual, wanted):
    """Match a sample whose labels include all of the wanted ones, in any order."""
    name, _, labels = wanted.partition("{")
    if not actual.startswith(name + "{") or not labels:
        return False
    return all(pair in actual for pair in labels.rstrip("}").split(","))


if __name__ == "__main__":
    sys.exit(main())

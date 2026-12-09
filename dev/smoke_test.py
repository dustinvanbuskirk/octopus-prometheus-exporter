"""Run exporter.py against dev/mock_octopus.py and check its output.

    python3 dev/smoke_test.py

It starts the mock, starts the exporter on a spare port, waits for both polling
tiers to finish, then checks that every metric family defined in exporter.py
has at least one sample and that a few values match the mock's data. A second
check points the exporter at a server that redirects to another host and fails
if the API key reaches that host. A third runs the mock as a key with too few
permissions, and checks that check_permissions.py names each problem and that
the exporter logs what to change rather than working around it. It exits non-zero and prints what is wrong if
anything fails.
"""

import http.server
import os
import re
import socket
# Only ever runs exporter.py, check_permissions.py and the mock with fixed argument lists.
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


def start_mock(**env):
    """Run the mock in its own process, because its permission modes are read at start-up."""
    port = free_port()
    mock = subprocess.Popen([sys.executable, str(ROOT / "dev" / "mock_octopus.py"), str(port)],  # nosec B603
                            env=dict(os.environ, **env), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    return mock, f"http://127.0.0.1:{port}"


def run_checker(url, key=mock_octopus.API_KEY):
    env = dict(os.environ, OCTOPUS_URL=url, OCTOPUS_API_KEY=key)
    done = subprocess.run([sys.executable, str(ROOT / "check_permissions.py")], env=env,  # nosec B603
                          capture_output=True, text=True, timeout=60, check=False)
    return done.returncode, done.stdout + done.stderr


def check_permission_checker():
    """check_permissions.py passes a full key, names each gap in a restricted one, and rejects a bad key."""
    problems, logs = [], []
    mock, url = start_mock()
    try:
        code, out = run_checker(url)
        logs.append(out)
        if code != 0:
            problems.append(f"full-access key: expected exit 0, got {code}")
        code, out = run_checker(url, key="API-WRONG")
        if code != 2 or "key was rejected" not in out:
            problems.append(f"bad key: expected exit 2 and 'key was rejected', got {code}")
    finally:
        mock.terminate()
    mock, url = start_mock(MOCK_DENY="licenses,teams/all", MOCK_SPACE_MEMBER_ONLY="1")
    try:
        code, out = run_checker(url)
        logs.append(out)
        if code != 1:
            problems.append(f"restricted key: expected exit 1, got {code}")
        for wanted in ("Spaces missing from /api/spaces/all", "every metric for Platform", "License usage",
                       "License status", "Teams (Default)", "grant TeamView in Default"):
            if wanted not in out:
                problems.append(f"restricted key: report doesn't mention {wanted!r}")
        values, log = run_exporter(url, lambda v: v.get("octopus_inventory_up") == 1)
        logs.append(log)
        if values.get("octopus_spaces") != 1:
            problems.append(f"exporter with a member-only key: expected 1 space, got {values.get('octopus_spaces')}")
        for wanted in ("ACTION NEEDED: the service account is a member of Platform",
                       "ACTION NEEDED: Octopus refused /api/licenses/licenses-current-usage (HTTP 403)",
                       "ACTION NEEDED: Octopus refused /api/Spaces-n/teams/all (HTTP 403) in Default"):
            if wanted not in log:
                problems.append(f"exporter log doesn't say {wanted!r}")
    finally:
        mock.terminate()
    return problems, "\n".join(logs)


def main():
    failed = False
    for check in (check_metrics, check_redirect_keeps_key, check_permission_checker):
        problems, log = check()
        if problems:
            failed = True
            print(f"FAIL {check.__name__}\n  " + "\n  ".join(problems) + "\n\nExporter log:\n" + log)
        else:
            print(f"OK   {check.__name__}")
    if not failed:
        print(f"All checks passed: {len(families())} metric families, {len(EXPECTED)} value checks, redirect safety, permission checker")
    return 1 if failed else 0


def _same_labels(actual, wanted):
    """Match a sample whose labels include all of the wanted ones, in any order."""
    name, _, labels = wanted.partition("{")
    if not actual.startswith(name + "{") or not labels:
        return False
    return all(pair in actual for pair in labels.rstrip("}").split(","))


if __name__ == "__main__":
    sys.exit(main())

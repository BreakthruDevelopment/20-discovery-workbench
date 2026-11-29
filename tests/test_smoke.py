"""`scripts/smoke.sh` runs the replay demo, and `--url` checks the HTTP surface.

The `--url` tests here are mostly about what makes it **fail**. Before #22 it could not:
`version:` is a constant across every commit and `GET /` was checked by grepping statement
ids, so a server answering with an old revision and a hand-staled map exited 0. Each stub
below is a server that must be rejected, and the one that must be accepted.
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from workbench.cli import http as http_mod
from workbench.cli.coverage import map_path

ROOT = Path(__file__).resolve().parents[1]
SMOKE = ROOT / "scripts" / "smoke.sh"


def _env() -> dict[str, str]:
    env = os.environ.copy()
    venv_bin = ROOT / ".venv" / "bin"
    env["PATH"] = str(venv_bin) + os.pathsep + env.get("PATH", "")
    # Dropped, not inherited: `--url` falls back to `WB_EXPECT_BUILD` when `--build` is not
    # given, so a value in the ambient environment would decide what these tests assert --
    # the "not checked" test would see a check, and the two that pass no `--build` would
    # compare against whatever the shell happened to export.
    env.pop("WB_EXPECT_BUILD", None)
    return env


def _tail(text: str, lines: int = 40) -> str:
    return "\n".join(text.splitlines()[-lines:])


def test_smoke_script_replays_twice_and_ignores_its_configured_database() -> None:
    # S603: the smoke script is a shell program. Running it is the test.
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", str(SMOKE)],
        check=False,
        cwd=ROOT,
        env=_env(),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, _tail(result.stdout) + "\n" + _tail(result.stderr)


def test_smoke_url_checks_health_and_the_map() -> None:
    bound = http_mod.bind("127.0.0.1", 0)
    thread = threading.Thread(target=bound.serve_forever, daemon=True)
    thread.start()
    address = bound.server_address
    host, port = str(address[0]), int(address[1])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.02)
    else:
        bound.shutdown()
        bound.server_close()
        raise AssertionError("the server did not accept a connection")
    try:
        # S603: the smoke script is a shell program. Running it is the test.
        result = subprocess.run(  # noqa: S603
            ["/bin/bash", str(SMOKE), "--url", f"http://{host}:{port}"],
            check=False,
            cwd=ROOT,
            env=_env(),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, _tail(result.stdout) + "\n" + _tail(result.stderr)
    finally:
        bound.shutdown()
        bound.server_close()
        thread.join(timeout=5)


def _wait_for(host: str, port: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.02)
    raise AssertionError("the server did not accept a connection")


def _run_smoke(host: str, port: int, *extra: str) -> subprocess.CompletedProcess[str]:
    # S603: the smoke script is a shell program. Running it is the test.
    return subprocess.run(  # noqa: S603
        ["/bin/bash", str(SMOKE), "--url", f"http://{host}:{port}", *extra],
        check=False,
        cwd=ROOT,
        env=_env(),
        capture_output=True,
        text=True,
    )


class _Stub(BaseHTTPRequestHandler):
    """A server that answers with whatever two bodies a test sets on it.

    This is how a stale revision is reproduced: the real handler always serves the
    committed map and the running package's version, so nothing in-process can act like an
    older deploy still answering.
    """

    health = ""
    coverage = ""
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        body = (
            type(self).health if self.path in ("/healthz", "/api/health") else type(self).coverage
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def _stub(health: str, coverage: str) -> Iterator[tuple[str, int]]:
    handler = type("_OneStub", (_Stub,), {"health": health, "coverage": coverage})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = str(server.server_address[0]), int(server.server_address[1])
    _wait_for(host, port)
    try:
        yield host, port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_GOOD_HEALTH = "version: 0.1.0\nbuild: sha-d5358ad\nreplay: ok\nstop_reason: end_turn\n"


def test_smoke_url_accepts_the_expected_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real server, told which build it is, checked against that build."""
    monkeypatch.setenv("WB_BUILD", "sha-expected")
    bound = http_mod.bind("127.0.0.1", 0)
    thread = threading.Thread(target=bound.serve_forever, daemon=True)
    thread.start()
    host, port = str(bound.server_address[0]), int(bound.server_address[1])
    _wait_for(host, port)
    try:
        ok = _run_smoke(host, port, "--build", "sha-expected")
        assert ok.returncode == 0, _tail(ok.stdout) + "\n" + _tail(ok.stderr)
        # The same server, a different expected build: this is the stale-revision case.
        stale = _run_smoke(host, port, "--build", "sha-somethingelse")
        assert stale.returncode != 0
        assert "not the expected" in stale.stderr
    finally:
        bound.shutdown()
        bound.server_close()
        thread.join(timeout=5)


def test_smoke_url_rejects_a_server_serving_a_stale_map() -> None:
    """The case that exited 0 before #22: statement 5.3 pointed at line 1.

    The ids and the file names are the part of the map that does not move, so grepping for
    them says nothing about whether the map is current. The line numbers are the whole
    point of the map and the only part that goes stale.
    """
    committed = map_path().read_text(encoding="utf-8")
    staled = (
        "\n".join(
            line.split(":")[0] + ":1" if line.startswith("5.3\t") else line
            for line in committed.splitlines()
        )
        + "\n"
    )
    assert staled != committed
    for host, port in _stub(_GOOD_HEALTH, staled):
        result = _run_smoke(host, port)
        assert result.returncode != 0
        assert "committed coverage map" in result.stderr


def test_smoke_url_rejects_a_revision_with_no_build_line() -> None:
    """An older image than #22 answers without a build line, and cannot be identified."""
    old = "version: 0.1.0\nreplay: ok\nstop_reason: end_turn\n"
    for host, port in _stub(old, map_path().read_text(encoding="utf-8")):
        result = _run_smoke(host, port, "--build", "sha-d5358ad")
        assert result.returncode != 0
        assert "no build line" in result.stderr


def test_smoke_url_rejects_a_second_build_line() -> None:
    """Two build lines are not this server, which emits exactly one sanitised value."""
    two = (
        "version: 0.1.0\nbuild: sha-d5358ad\nbuild: sha-other\nreplay: ok\nstop_reason: end_turn\n"
    )
    for host, port in _stub(two, map_path().read_text(encoding="utf-8")):
        result = _run_smoke(host, port, "--build", "sha-d5358ad")
        assert result.returncode != 0
        assert "more than one build" in result.stderr


def test_smoke_url_says_so_when_the_build_is_not_checked() -> None:
    """Omitting `--build` reports which build answered rather than passing in silence."""
    for host, port in _stub(_GOOD_HEALTH, map_path().read_text(encoding="utf-8")):
        result = _run_smoke(host, port)
        assert result.returncode == 0, _tail(result.stdout) + "\n" + _tail(result.stderr)
        assert "sha-d5358ad answered" in result.stderr
        assert "pass --build" in result.stderr


def test_smoke_url_rejects_an_unparseable_argument_list() -> None:
    for host, port in _stub(_GOOD_HEALTH, map_path().read_text(encoding="utf-8")):
        assert _run_smoke(host, port, "--build").returncode == 2
        assert _run_smoke(host, port, "--nonsense", "x").returncode == 2

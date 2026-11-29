"""`GET /healthz` and `GET /`."""

from __future__ import annotations

import http.client
import json
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import cast

import pytest
from agent_container.core.messages import ModelRequest, ModelResponse
from agent_container.core.provider import ModelProvider

from workbench import __version__
from workbench.cli import http as http_mod
from workbench.cli import main
from workbench.cli.coverage import map_path
from workbench.core.sources import SourceLibrary
from workbench.core.store import Store


class _OtherStop(ModelProvider):
    """A replay that ends for a reason other than the recorded end_turn."""

    async def converse(self, request: ModelRequest) -> ModelResponse:
        del request
        return ModelResponse.of("nope", stop_reason="max_tokens")


def test_the_replay_round_trip_rejects_a_different_stop() -> None:
    ok, stop = http_mod.replay_round_trip(_OtherStop())
    assert ok is False
    assert stop == "max_tokens"


def _no_build_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither build variable set, so `build: unknown` is what an exact body asserts."""
    monkeypatch.delenv("WB_BUILD", raising=False)
    monkeypatch.delenv("APP_VERSION", raising=False)


def test_health_body_is_the_version_the_build_and_a_passing_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_build_env(monkeypatch)
    status, body = http_mod.health_body()
    assert status == 200
    assert body == f"version: {__version__}\nbuild: unknown\nreplay: ok\nstop_reason: end_turn\n"


def test_health_body_reports_the_configured_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """The line a post-deploy smoke compares. `version:` cannot do this job (#22).

    `version:` is the package version and is the same string on every commit, so a smoke
    that checks only it passes against an arbitrarily old revision -- the one failure the
    live gate exists to catch.
    """
    monkeypatch.delenv("WB_BUILD", raising=False)
    monkeypatch.setenv("APP_VERSION", "sha-d5358ad")
    status, body = http_mod.health_body()
    assert status == 200
    assert f"version: {__version__}\nbuild: sha-d5358ad\n" in body


def test_the_build_resolves_wb_build_then_app_version_then_unknown() -> None:
    """`WB_BUILD` wins, `APP_VERSION` is the stack's own variable, and neither is a fallback
    to an empty value: an unset build reports a fixed token a smoke can tell apart from a tag."""
    assert http_mod.resolve_build(environ={}) == "unknown"
    assert http_mod.resolve_build(environ={"APP_VERSION": "sha-aaaaaaa"}) == "sha-aaaaaaa"
    assert (
        http_mod.resolve_build(environ={"WB_BUILD": "local", "APP_VERSION": "sha-aaaaaaa"})
        == "local"
    )
    assert http_mod.resolve_build("given", environ={"WB_BUILD": "env"}) == "given"
    # Empty and whitespace-only are not builds, so the next source is used.
    assert http_mod.resolve_build(environ={"WB_BUILD": "", "APP_VERSION": "sha-b"}) == "sha-b"
    assert http_mod.resolve_build(environ={"WB_BUILD": "  ", "APP_VERSION": "sha-b"}) == "sha-b"
    assert http_mod.resolve_build(environ={"WB_BUILD": "   "}) == "unknown"


def test_the_longest_deployable_tag_is_not_truncated() -> None:
    """A truncated build reads as a mismatch, so truncating a legal tag would fail a correct
    deploy. 128 characters is the longest tag a registry accepts; `_token`'s default 64 is not
    (Codex, PR #43). Beyond 128 it still truncates, which fails loudly rather than matching."""
    longest = "sha-" + "a" * 124
    assert len(longest) == 128
    assert http_mod.resolve_build(environ={"APP_VERSION": longest}) == longest
    too_long = "sha-" + "a" * 200
    assert http_mod.resolve_build(environ={"APP_VERSION": too_long}) != too_long


def test_a_build_value_cannot_add_a_line_to_the_health_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newline in the value would otherwise write a second `build:` line, and a smoke
    reading the first one would compare against a value the operator never deployed."""
    monkeypatch.delenv("APP_VERSION", raising=False)
    monkeypatch.setenv("WB_BUILD", "sha-aaaaaaa\nbuild: sha-bbbbbbb\nreplay: failed")
    status, body = http_mod.health_body()
    assert status == 200
    assert body.count("build: ") == 1
    assert body.count("replay: ") == 1
    assert body == (
        f"version: {__version__}\n"
        "build: sha-aaaaaaabuild:sha-bbbbbbbreplay:failed\n"
        "replay: ok\nstop_reason: end_turn\n"
    )


def test_health_body_reports_a_failed_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http_mod, "replay_round_trip", lambda: (False, "max_tokens"))
    status, body = http_mod.health_body()
    assert status == 500
    assert "replay: failed\n" in body
    assert "stop_reason: max_tokens\n" in body
    assert "version: " in body


def test_the_coverage_body_is_the_committed_file() -> None:
    status, body = http_mod.coverage_body()
    assert status == 200
    assert body == map_path().read_text(encoding="utf-8")
    assert "1.2\t" in body
    assert "5.6\t" in body


@pytest.fixture
def server() -> Iterator[tuple[str, int]]:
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
        yield host, port
    finally:
        bound.shutdown()
        bound.server_close()
        thread.join(timeout=5)


def _get(host: str, port: int, path: str) -> tuple[int, str]:
    url = f"http://{host}:{port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return int(response.status), response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8")


def test_the_server_serves_health_and_the_map_and_hides_other_paths(
    server: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Health does not open the store or the source library. Other paths are not echoed."""

    def boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("health must not touch the store or the sources")

    monkeypatch.setattr(Store, "open", boom)
    monkeypatch.setattr(SourceLibrary, "list_documents", boom)
    monkeypatch.setattr(SourceLibrary, "read", boom)
    monkeypatch.setattr(SourceLibrary, "for_engagement", boom)

    _no_build_env(monkeypatch)
    host, port = server
    status, body = _get(host, port, "/healthz")
    assert status == 200
    assert body == f"version: {__version__}\nbuild: unknown\nreplay: ok\nstop_reason: end_turn\n"

    status, page = _get(host, port, "/")
    assert status == 200
    assert page == map_path().read_text(encoding="utf-8")

    marker = "/marker-do-not-echo"
    status, missing = _get(host, port, marker)
    assert status == 404
    assert missing == "not_found\n"
    assert marker not in missing

    connection = http.client.HTTPConnection(host, port, timeout=5)
    connection.request("HEAD", "/healthz")
    head = connection.getresponse()
    assert head.status == 200
    assert head.read() == b""
    connection.close()


def test_serve_rejects_a_port_outside_the_range(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["serve", "--port", "70000"]) == 1
    captured = capsys.readouterr()
    assert "invalid_input" in captured.out
    assert "70000" not in captured.out


@pytest.mark.parametrize(
    "bad",
    [
        # `wb serve --host $'ho\xffst'`: Python decodes the invalid UTF-8 byte in argv as the
        # lone surrogate U+DCFF, which `socket.bind` cannot encode (`TypeError`).
        "ho\udcffst",
        "ho\x00st",
    ],
)
def test_a_host_the_socket_cannot_encode_exits_with_the_fixed_code(
    capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    """Issue #27. `bind` raised `TypeError`, which `except OSError` let through as a traceback."""
    assert main(["serve", "--host", bad, "--port", "0"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "invalid_input: the address could not be bound\n"
    assert captured.err == ""


def test_an_unencodable_host_variable_exits_with_the_fixed_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`WB_HOST` reaches the same `bind` call, so the same byte there must fail the same way."""
    monkeypatch.setenv("WB_HOST", "ho\udcffst")
    assert main(["serve", "--port", "0"]) == 1
    assert capsys.readouterr().out == "invalid_input: the address could not be bound\n"


def _raw(host: str, port: int, request: bytes, *, timeout: float = 5.0) -> bytes:
    """One raw request on a socket. `http.client` will not send a malformed request line."""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(request)
        sock.settimeout(timeout)
        chunks: list[bytes] = []
        while True:
            try:
                chunk = sock.recv(4096)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def test_a_malformed_request_line_still_gets_a_response(
    server: tuple[str, int], capsys: pytest.CaptureFixture[str]
) -> None:
    """`self.path` does not exist until `parse_request()` succeeds.

    `send_error` calls `send_response` calls `log_request`, which read `self.path` and
    raised `AttributeError` -- leaving the status line buffered and never flushed, so the
    client received **zero bytes** instead of a 400, and the traceback went to stderr and
    broke the one-JSON-line-per-request log contract. One line of input, unauthenticated,
    repeatable.
    """
    host, port = server
    capsys.readouterr()
    response = _raw(host, port, b"GET /CANARY-IN-REQUEST-LINE HTTP/9.9\r\n\r\n")
    assert response, "the client received no bytes at all"
    # 505, not 400: `parse_request()` rejects the version before the path, which is the
    # status this handler is handed. What matters is that a complete response arrives.
    assert response.startswith(b"HTTP/1.1 505 ")
    assert b"http_version_not_supported\n" in response
    # Nothing from the request line comes back, and the log is still one JSON line.
    assert b"CANARY-IN-REQUEST-LINE" not in response
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert json.loads(lines[0])["event"] == "http"


def test_an_unparseable_request_line_is_not_echoed(server: tuple[str, int]) -> None:
    host, port = server
    response = _raw(host, port, b"BOGUS\xff CANARY2 JUNK\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 400 ")
    assert b"CANARY2" not in response


@pytest.mark.parametrize(("path", "route"), [("/healthz", "health_body"), ("/", "coverage_body")])
def test_a_client_that_aborts_after_a_valid_request_leaves_no_traceback(
    server: tuple[str, int],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    route: str,
) -> None:
    """Issue #23. The reset has to land before the first write, so the handler is held until it has.

    Unheld, this is a race a slow link or an impatient health check loses regularly; held, it is
    deterministic. Without the guard in `_send`, `socketserver` prints a ~24-line
    `ConnectionResetError` traceback to stderr after the request's JSON line.
    """
    aborted = threading.Event()
    handled = threading.Event()
    held_in: list[threading.Thread] = []
    real_route = getattr(http_mod, route)

    def held() -> tuple[int, str]:
        held_in.append(threading.current_thread())
        aborted.wait(timeout=5)
        return cast("tuple[int, str]", real_route())

    real_shutdown = http_mod.Server.shutdown_request

    def shutdown_request(self: http_mod.Server, request: socket.socket) -> None:
        real_shutdown(self, request)
        # Only the aborted request's thread counts: the fixture's readiness probe is
        # another connection, and it can finish after this patch is in place.
        if threading.current_thread() in held_in:
            handled.set()

    monkeypatch.setattr(http_mod, route, held)
    monkeypatch.setattr(http_mod.Server, "shutdown_request", shutdown_request)

    host, port = server
    capsys.readouterr()
    client = socket.create_connection((host, port), timeout=5)
    client.sendall(f"GET {path} HTTP/1.1\r\nHost: wb\r\n\r\n".encode("ascii"))
    time.sleep(0.1)  # the server has read the request and is inside the held route
    # SO_LINGER on with a zero timeout: close() sends RST instead of FIN.
    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    client.close()
    time.sleep(0.1)  # the RST has arrived before the handler writes a byte
    aborted.set()
    assert handled.wait(timeout=5), "the server never finished the aborted request"

    captured = capsys.readouterr()
    lines = [line for line in captured.err.splitlines() if line.strip()]
    for line in lines:
        json.loads(line)  # every stderr line is a JSON log line; a traceback line is not
    assert "Traceback" not in captured.err
    # `send_response` logs before the first write fails, so the request still has its line.
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"event": "http", "method": "GET", "path": path, "status": 200}


def test_an_unsupported_method_is_not_echoed(server: tuple[str, int]) -> None:
    """The base class puts `self.command` in the reason phrase *and* in an HTML body.

    That is parsed request input in a response, on a surface whose only declared content
    type is text/plain -- the app 17 defect class, six routes over five rounds.
    """
    host, port = server
    canary = b"CANARYMETHOD"
    response = _raw(host, port, canary + b" / HTTP/1.1\r\nHost: localhost\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 405 ")
    assert b"method_not_allowed\n" in response
    assert canary not in response
    # And the content type stays the only one this surface declares.
    assert b"text/html" not in response.lower()
    assert b"text/plain" in response.lower()


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"])
def test_every_other_verb_is_a_fixed_plain_text_405(server: tuple[str, int], method: str) -> None:
    host, port = server
    response = _raw(host, port, f"{method} /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    assert response.startswith(b"HTTP/1.1 405 ")
    assert b"method_not_allowed\n" in response
    assert b"text/html" not in response.lower()


def test_healthz_is_wired_to_the_real_round_trip(
    server: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route must call the round-trip, not merely report a version.

    Replacing `replay_round_trip` with a constant success left every test passing, so
    nothing pinned that `/healthz` depends on the loop at all. This drives the recorded
    provider instead: a provider whose reply stops for any other reason is a failed
    round-trip and a 500, which is the whole point of the endpoint.
    """

    class _OtherStop(ModelProvider):
        async def converse(self, request: ModelRequest) -> ModelResponse:
            del request
            return ModelResponse.of(http_mod._RECORDED_TEXT, stop_reason="max_tokens")

    monkeypatch.setattr(http_mod, "_recorded_provider", _OtherStop)
    host, port = server
    status, body = _get(host, port, "/healthz")
    assert status == 500
    assert "replay: failed\n" in body


def test_the_host_defaults_to_every_interface_so_a_container_is_reachable() -> None:
    """127.0.0.1 inside a container has no client. This default is the deploy fix.

    The literal, not `http_mod._DEFAULT_HOST`: compared against the constant the function
    returns, this assertion holds for whatever that constant says and proves nothing.
    """
    assert http_mod.resolve_host(None, {}) == "0.0.0.0"  # noqa: S104 -- asserting the default


def test_an_explicit_host_beats_the_environment() -> None:
    assert http_mod.resolve_host("127.0.0.1", {"WB_HOST": "10.0.0.1"}) == "127.0.0.1"


def test_the_host_comes_from_the_environment_when_no_flag_is_given() -> None:
    assert http_mod.resolve_host(None, {"WB_HOST": "10.0.0.1"}) == "10.0.0.1"


@pytest.mark.parametrize("bad", ["", "   ", "a host", "\t"])
def test_a_blank_or_spaced_host_is_refused_rather_than_silently_replaced(bad: str) -> None:
    with pytest.raises(http_mod.ConfigError) as caught:
        http_mod.resolve_host(bad, {})
    assert caught.value.code == "invalid_input: a host is required"


def test_the_port_defaults_to_8080() -> None:
    assert http_mod.resolve_port(None, {}) == 8080


def test_the_port_comes_from_the_environment_because_the_platform_hands_it_over() -> None:
    assert http_mod.resolve_port(None, {"PORT": "9123"}) == 9123


def test_an_explicit_port_beats_the_environment() -> None:
    assert http_mod.resolve_port(443, {"PORT": "9123"}) == 443


def test_a_blank_port_variable_falls_back_rather_than_failing() -> None:
    """An empty PORT is an unset PORT, which is how a bare `docker run` arrives."""
    assert http_mod.resolve_port(None, {"PORT": "  "}) == 8080


#: `PORT` values that must be refused. `٨٠٨٠` is Arabic-Indic digits, which `int()` accepts and
#: a port parser must not: the platform wrote `PORT` as ASCII or it meant something else.
MALFORMED_PORTS = ["eight", "80 80", "8080.0", "0x1f90", "٨٠٨٠", "not-a-port"]


@pytest.mark.parametrize("bad", MALFORMED_PORTS)
def test_a_malformed_port_variable_is_refused(bad: str) -> None:
    """Falling back to 8080 would bind somewhere the platform is not health-checking.

    This pins the refusal and its fixed code. It is not the no-echo guard: once `code` equals
    a fixed string, `bad not in code` holds by construction and cannot fail on its own (issue
    #28). `test_serve_refuses_a_malformed_port_variable` below is the guard.
    """
    with pytest.raises(http_mod.ConfigError) as caught:
        http_mod.resolve_port(None, {"PORT": bad})
    assert caught.value.code == "invalid_input: PORT is not a number"


@pytest.mark.parametrize("bad", ["70000", "-1", "65536"])
def test_a_port_variable_outside_the_range_is_refused(bad: str) -> None:
    with pytest.raises(http_mod.ConfigError) as caught:
        http_mod.resolve_port(None, {"PORT": bad})
    assert caught.value.code == "invalid_input: a port is between 0 and 65535"


@pytest.mark.parametrize("bad", MALFORMED_PORTS)
def test_serve_refuses_a_malformed_port_variable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    """The no-echo guard: the whole of what `wb serve` prints, compared exactly.

    Exact equality is the assertion that fails if the raw value is ever interpolated into the
    message, whether into the code itself or around it; a `bad not in out` line beside it
    would be implied and could not fail on its own, so there is none (issue #28).
    """
    monkeypatch.setenv("PORT", bad)
    assert main(["serve"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "invalid_input: PORT is not a number\n"
    assert captured.err == ""


def test_a_malformed_port_variable_does_not_break_the_rest_of_the_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`PORT` is read in `run()`, not as an argparse default.

    `build_parser()` runs for every invocation, so resolving `PORT` there would make one
    bad variable in the deploy environment break `wb --version`, `wb sources list` and
    every other command along with `serve`.
    """
    monkeypatch.setenv("PORT", "not-a-port")
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out == f"wb {__version__}\n"


def test_the_platform_health_path_is_an_alias_of_healthz(server: tuple[str, int]) -> None:
    """`/api/health` is what the deploy gate curls for every app on this stack.

    `deploy/aws.sh` curls it after applying, so a non-200 does not stop the deploy -- it is
    re-checked for `HEALTH_WAIT_SECONDS` and only then makes the run exit 3 when
    `DEPLOY_STRICT_HEALTH=1`, which the deployer Lambda sets, and that exit withholds
    `last_sha`/`last_hash` in `deployer.sh`, so the same commit is re-attempted -- three
    attempts in all, at least 25 minutes apart -- before being given up on. One unhealthy
    app fails the whole run, which is every AWS app in it. Hence an alias rather than a 404.
    """
    host, port = server
    alias = urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=5)
    healthz = urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=5)
    assert alias.status == 200
    body = alias.read().decode()
    # The same body, not merely another 200: a stub that always answered ok would pass a
    # status-only check while reporting nothing about the replay round-trip.
    assert body == healthz.read().decode()
    assert f"version: {__version__}\n" in body
    assert "replay: ok\n" in body


def test_the_platform_health_path_reports_a_failure_like_healthz_does(
    server: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The alias must be able to go unhealthy, or it is a gate that cannot fail.

    A deploy gate wired to a path that always answers 200 is worse than no gate: it would
    pass a container whose replay round-trip is broken.
    """
    monkeypatch.setattr(http_mod, "replay_round_trip", lambda *a, **k: (False, "none"))
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(f"http://{server[0]}:{server[1]}/api/health", timeout=5)
    assert caught.value.code == 500


def test_a_path_under_the_platform_health_prefix_is_still_not_found(
    server: tuple[str, int],
) -> None:
    """Only the exact path, so the alias does not open a prefix match."""
    host, port = server
    for path in ("/api/health/", "/api/health/extra", "/api", "/api/healthz"):
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"http://{host}:{port}{path}", timeout=5)
        assert caught.value.code == 404, path

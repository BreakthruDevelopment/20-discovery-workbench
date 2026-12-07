"""`live-smoke.yml` is **run**, against a fixture `apps.yaml` and a stub server, not grepped.

The workflow exists because the live smoke is the last item between app 20 and `status: done`
(#81) and no agent working this queue can run it: the container's egress proxy refuses
`app20.breakthruventures.ai` with `CONNECT tunnel failed, response 403`. A GitHub runner can
reach it. So the workflow is the gate, and this file is the guard on the gate.

It executes the committed `run:` blocks because the two things that make the job worth anything
both grep identically when broken:

* **The parse.** `smoke.sh` treats an absent `--build` as "report which build answered" and
  exits 0. So an `apps.yaml` parse that silently returns nothing -- an entry renamed, the file
  reindented, `awk`'s range condition inverted -- hands the real run an empty `--build`, and the
  job goes green having checked the one thing it was built to check: nothing.
* **The negative control.** `smoke.sh` exits non-zero for an unreachable host exactly as it does
  for a stale build. A control that counts any non-zero exit as proof therefore passes when the
  app is simply down, and the job then reports a pass on the real tag moments later. That is this
  repo's recurring defect -- ten found so far (#28, #39, #56, #83, #92's two parse sites, the four
  in the 2026-12-02 audit) -- in the one place built to refuse it.

Both are driven here by asking for an answer rather than by mocking: `APPS_YAML_URL` points at a
`file://` fixture, so real `curl` runs against real YAML, and the smoke runs against a real HTTP
server scripted to be a healthy deploy, a stale one, or nothing at all.

What this does **not** cover, so nobody reads more into a green than is there:

* The `Check out the revision the tag names` step is not executed. It would `git checkout` a
  detached head in the working tree the test suite is running from. Its failure modes are loud
  by construction (a missing commit aborts, and `test -f` follows), and the property that matters
  -- that the map compared against is the deployed revision's -- is asserted below by serving the
  committed map and nothing else.
* The real domain is never contacted, by design: a runner that could reach it would be testing
  the deployment rather than this logic, and that is the workflow's own job.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from workbench.cli.coverage import map_path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/live-smoke.yml"

#: The two executable steps, by a token from their `name:`.
RESOLVE = "Resolve the deployed pin"
SMOKE = "negative control first"

#: What the stub serves on `/healthz`, parameterised by the build it claims to be. The other
#: three lines are what `smoke.sh` requires of a healthy server.
HEALTH = "version: 0.1.0\nbuild: {build}\nreplay: ok\nstop_reason: end_turn\n"

#: A fixture `apps.yaml`. The neighbours are not decoration: every app's keys sit at the same
#: indentation, so they are what a `grep tag:` would wrongly match, and they carry tags that
#: must never be chosen for app 20.
APPS_YAML = """\
apps:
  - name: cost-scaler
    clouds: [aws]
    image: ghcr.io/breakthrudevelopment/31-cost-scaler
    tag: sha-1111111
    domain: app31.breakthruventures.ai
    ai: gemini
  - name: discovery-workbench
    title: Discovery Workbench
    clouds: [aws]
    image: ghcr.io/breakthrudevelopment/20-discovery-workbench
    tag: sha-{tag}
    domain: {domain}
    ai: demo
  - name: enablement-kit
    clouds: [aws]
    image: ghcr.io/breakthrudevelopment/19-enablement-kit
    tag: sha-2222222
    domain: app19.breakthruventures.ai
    ai: demo
"""


def _step_script(name_token: str) -> str:
    """The `run:` block of the one step whose name holds `name_token`, dedented.

    A hand-written reader rather than a YAML parser, following `test_verify_image_workflow.py`
    and `test_image.py`: the dev group is mypy, pytest, pytest-timeout and ruff, and a workflow
    test is not worth a dependency plus its stubs. The cost is that a reformatting of the file
    could silently return nothing, so this fails on anything but exactly one match.
    """
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    found: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not re.fullmatch(rf"\s+- name: .*{re.escape(name_token)}.*", line):
            continue
        while index < len(lines) and not lines[index].strip().startswith("run:"):
            index += 1
        assert index < len(lines), f"the {name_token!r} step has no `run:` block"
        run_line = lines[index]
        assert run_line.strip() == "run: |", f"the {name_token!r} step's `run:` is not a block"
        indent = len(run_line) - len(run_line.lstrip()) + 2
        index += 1
        body: list[str] = []
        while index < len(lines) and (
            not lines[index].strip() or len(lines[index]) - len(lines[index].lstrip()) >= indent
        ):
            body.append(lines[index][indent:])
            index += 1
        found.append("\n".join(body).strip("\n") + "\n")
    assert len(found) == 1, f"expected exactly one step whose name holds {name_token!r}"
    return found[0]


def _run(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a step's script the way Actions does: `bash -e`, from the checkout root.

    `-e` is passed rather than left to each step's own `set -euo pipefail`, because that is
    what Actions does with a `run:` block and because relying on the step to set it is what
    let "drop `set -e` from the resolve step" survive the suite when review ran it.
    """
    full = os.environ.copy()
    # Dropped for the same reason `smoke.sh`'s own tests drop it: `--build` falls back to it,
    # so an ambient value would decide what these assertions mean.
    full.pop("WB_EXPECT_BUILD", None)
    full.update(env)
    # S603: the step is a shell program. Running it is the test.
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-e", "-c", script],
        check=False,
        cwd=ROOT,
        env=full,
        capture_output=True,
        text=True,
    )


def _resolve(
    tmp_path: Path,
    *,
    yaml: str | None = None,
    url: str = "",
    build: str = "",
    app: str = "discovery-workbench",
    source: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run the resolve step on a `file://` fixture; return it and the `$GITHUB_ENV` it wrote."""
    fixture = tmp_path / "apps.yaml"
    fixture.write_text(
        APPS_YAML.format(tag="0b3892c", domain="app20.breakthruventures.ai")
        if yaml is None
        else yaml,
        encoding="utf-8",
    )
    github_env = tmp_path / "github_env"
    github_env.write_text("", encoding="utf-8")
    done = _run(
        _step_script(RESOLVE),
        {
            "APPS_YAML_URL": source if source is not None else f"file://{fixture}",
            "APPS_YAML_APP": app,
            "INPUT_URL": url,
            "INPUT_BUILD": build,
            "GITHUB_ENV": str(github_env),
        },
    )
    written: dict[str, str] = {}
    for line in github_env.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            written[key] = value
    return done, written


class _Stub(BaseHTTPRequestHandler):
    """A deploy that answers with whatever a test sets on it.

    The real server always serves the committed map and the running package's build, so nothing
    in-process can act like an older revision still answering -- which is the single failure a
    post-deploy smoke exists to catch (#22).
    """

    health = ""
    coverage = ""
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        cls = type(self)
        chosen = cls.health if self.path in {"/healthz", "/api/health"} else cls.coverage
        body = chosen.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def _serving(build: str, coverage: str | None = None) -> Iterator[str]:
    """A stub deploy claiming to be `build`, serving the committed map unless told otherwise."""
    handler = type(
        "_OneStub",
        (_Stub,),
        {
            "health": HEALTH.format(build=build),
            "coverage": map_path().read_text(encoding="utf-8") if coverage is None else coverage,
        },
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def _serving_health(health: str) -> Iterator[str]:
    """A stub deploy whose `/healthz` body is given verbatim, serving the committed map."""
    handler = type(
        "_HealthStub",
        (_Stub,),
        {"health": health, "coverage": map_path().read_text(encoding="utf-8")},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _smoke(url: str, build: str, summary: Path | None = None) -> subprocess.CompletedProcess[str]:
    return _run(
        _step_script(SMOKE),
        {
            "SMOKE_URL": url,
            "SMOKE_BUILD": build,
            "GITHUB_STEP_SUMMARY": str(summary) if summary is not None else "/dev/null",
        },
    )


def _tail(done: subprocess.CompletedProcess[str]) -> str:
    return f"rc={done.returncode}\n--- stdout\n{done.stdout}\n--- stderr\n{done.stderr}"


# --------------------------------------------------------------------------------------------
# The parse: what the job will require of the live app comes from apps.yaml, or the job stops.
# --------------------------------------------------------------------------------------------


def test_the_pin_the_url_and_the_ref_come_from_apps_yaml(tmp_path: Path) -> None:
    """And a neighbouring entry's tag is never chosen: the keys are identically indented."""
    done, written = _resolve(tmp_path)
    assert done.returncode == 0, _tail(done)
    assert written["SMOKE_BUILD"] == "sha-0b3892c"
    assert written["SMOKE_URL"] == "https://app20.breakthruventures.ai"
    # The checkout ref, so `GET /` is compared against the deployed revision's committed map.
    assert written["SMOKE_REF"] == "0b3892c"
    assert "1111111" not in done.stdout and "2222222" not in done.stdout


def test_a_renamed_entry_stops_the_job_instead_of_smoking_nothing(tmp_path: Path) -> None:
    """The inert-check case, one layer up from `smoke.sh`.

    An empty parse would reach the real run as an empty `--build`, which `smoke.sh` reports
    rather than refuses -- so the job would go green having checked no build at all.
    """
    done, written = _resolve(tmp_path, app="discovery-workbench-renamed")
    assert done.returncode != 0, _tail(done)
    assert "SMOKE_BUILD" not in written
    assert "read an empty parse as a healthy app" in done.stdout


def test_inputs_rescue_a_renamed_entry(tmp_path: Path) -> None:
    """The guard must not refuse the recovery its own error message instructs.

    The first version of this workflow ran both parse guards *above* the input overrides, so a
    renamed entry was refused even when the operator passed the very inputs the error told them
    to pass -- leaving no way to run the live smoke, which is the one item between app 20 and
    `status: done`. Found by review and by Codex independently on #101.
    """
    done, written = _resolve(
        tmp_path,
        app="discovery-workbench-renamed",
        url="https://app20.breakthruventures.ai",
        build="sha-0b3892c",
    )
    assert done.returncode == 0, _tail(done)
    assert written["SMOKE_URL"] == "https://app20.breakthruventures.ai"
    assert written["SMOKE_BUILD"] == "sha-0b3892c"
    assert written["SMOKE_REF"] == "0b3892c"


def test_a_url_input_rescues_a_null_domain(tmp_path: Path) -> None:
    """The other half of the same defect: `domain: null` with a `url` input must proceed."""
    done, written = _resolve(
        tmp_path,
        yaml=APPS_YAML.format(tag="0b3892c", domain="null"),
        url="https://app20.breakthruventures.ai",
    )
    assert done.returncode == 0, _tail(done)
    assert written["SMOKE_URL"] == "https://app20.breakthruventures.ai"
    # The tag still comes from the parse: only the URL was overridden.
    assert written["SMOKE_BUILD"] == "sha-0b3892c"


def test_a_build_input_alone_still_requires_a_url(tmp_path: Path) -> None:
    """Rescuing one half must not silently leave the other empty."""
    done, written = _resolve(tmp_path, app="discovery-workbench-renamed", build="sha-0b3892c")
    assert done.returncode != 0, _tail(done)
    assert written == {}
    assert "no 'domain' for an app named" in done.stdout


def test_an_unreadable_apps_yaml_stops_the_job(tmp_path: Path) -> None:
    """Failing to ask is not a statement about the deployment, and must not read as one."""
    done, written = _resolve(tmp_path, source=f"file://{tmp_path}/absent.yaml")
    assert done.returncode != 0, _tail(done)
    assert written == {}
    assert "failing to ask" in done.stdout


def test_a_tag_that_names_no_revision_stops_the_job(tmp_path: Path) -> None:
    """`latest` would leave the map check comparing against whatever the tip happens to be."""
    done, _ = _resolve(
        tmp_path,
        yaml=APPS_YAML.format(tag="0b3892c", domain="app20.breakthruventures.ai").replace(
            "tag: sha-0b3892c", "tag: latest"
        ),
    )
    assert done.returncode != 0, _tail(done)
    assert "is not a sha-<commit> tag" in done.stdout


def test_a_non_hex_or_short_sha_stops_the_job(tmp_path: Path) -> None:
    for tag, expected in (("0b3892z", "is not sha-<hex>"), ("0b389", "fewer than 7 hex digits")):
        done, _ = _resolve(
            tmp_path, yaml=APPS_YAML.format(tag=tag, domain="app20.breakthruventures.ai")
        )
        assert done.returncode != 0, _tail(done)
        assert expected in done.stdout


def test_a_null_domain_asks_for_a_url_rather_than_guessing(tmp_path: Path) -> None:
    done, _ = _resolve(tmp_path, yaml=APPS_YAML.format(tag="0b3892c", domain="null"))
    assert done.returncode != 0, _tail(done)
    assert "Dispatch again with 'url' set" in done.stdout


def test_dispatch_inputs_override_apps_yaml(tmp_path: Path) -> None:
    done, written = _resolve(tmp_path, url="https://staging.example.com", build="sha-abcdef1")
    assert done.returncode == 0, _tail(done)
    assert written["SMOKE_URL"] == "https://staging.example.com"
    assert written["SMOKE_BUILD"] == "sha-abcdef1"
    assert written["SMOKE_REF"] == "abcdef1"


@pytest.mark.parametrize(
    "bad",
    [
        "ftp://app20.example.com",
        "https://app20.example.com/$(id)",
        "https://app20.example.com`id`",
        "https://app20.example.com;id",
        # The injection the character check exists for: a newline writes an environment line of
        # someone else's choosing for every step after this one.
        "https://app20.example.com\nEVIL=pwned",
        "https://app20.example.com\rEVIL=pwned",
    ],
)
def test_a_malformed_url_input_is_refused(tmp_path: Path, bad: str) -> None:
    """These reach `$GITHUB_ENV` and then a shell, so the character set is checked, not trusted."""
    done, written = _resolve(tmp_path, url=bad)
    assert done.returncode != 0, _tail(done)
    assert written == {}, written


@pytest.mark.parametrize("bad", ["sha-0b3892c\nEVIL=pwned", "sha-0b3892c;id", "sha-$(id)"])
def test_a_malformed_build_input_is_refused(tmp_path: Path, bad: str) -> None:
    """The same door, the other input: `build` also reaches `$GITHUB_ENV` and a shell."""
    done, written = _resolve(tmp_path, build=bad)
    assert done.returncode != 0, _tail(done)
    assert written == {}, written


# --------------------------------------------------------------------------------------------
# The control: the job proves it can fail before it reports a pass.
# --------------------------------------------------------------------------------------------


def test_a_healthy_deploy_passes_and_records_what_it_smoked(tmp_path: Path) -> None:
    """Named for what it asserts: that a pass happened and what the pass was *about*.

    The step summary is the only place a run says which URL it reached, and a green citing
    #81 has to be a green against production rather than against a dispatched `url` input --
    so the line exists to be cited, and this pins it. The ordering the control depends on is
    asserted by the two tests below, which fail if the control stops running first.
    """
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    with _serving("sha-0b3892c") as url:
        done = _smoke(url, "sha-0b3892c", summary=summary)
    assert done.returncode == 0, _tail(done)
    assert "a build that cannot be deployed is refused" in done.stdout
    recorded = summary.read_text(encoding="utf-8")
    assert url in recorded and "sha-0b3892c" in recorded, recorded


def test_a_stale_revision_still_answering_fails() -> None:
    """What the whole gate is for (#22): the old build answering a new pin."""
    with _serving("sha-84001d2") as url:
        done = _smoke(url, "sha-0b3892c")
    assert done.returncode != 0, _tail(done)
    assert "not the expected sha-0b3892c" in done.stdout + done.stderr


def test_a_deploy_that_accepts_the_sentinel_fails_instead_of_passing() -> None:
    """If a build nothing published is accepted, the identity check is inert.

    This is the control's own reason to exist: the server below would pass the real run a
    moment later, and that pass would mean nothing.
    """
    with _serving("sha-0000000") as url:
        done = _smoke(url, "sha-0b3892c")
    assert done.returncode != 0, _tail(done)
    assert "The build check is inert" in done.stdout


def test_an_unreachable_app_is_not_mistaken_for_a_refusal() -> None:
    """A control that counts any non-zero exit as proof passes when the app is merely down."""
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{probe.getsockname()[1]}"
    done = _smoke(dead, "sha-0b3892c")
    assert done.returncode != 0, _tail(done)
    assert "did not reach the build comparison" in done.stdout
    assert "a build that cannot be deployed is refused" not in done.stdout


def test_the_sentinel_cannot_be_the_expected_build() -> None:
    """Dispatching the sentinel itself would leave the control unable to tell a match from a no."""
    with _serving("sha-0000000") as url:
        done = _smoke(url, "sha-0000000")
    assert done.returncode != 0, _tail(done)
    assert "the control's own sentinel" in done.stdout


def test_a_stale_map_fails_even_when_the_build_matches() -> None:
    """The second half of `smoke.sh`'s live gate, reached only once the build agrees."""
    stale = map_path().read_text(encoding="utf-8").replace("\t", "\tSTALE", 1)
    with _serving("sha-0b3892c", coverage=stale) as url:
        done = _smoke(url, "sha-0b3892c")
    assert done.returncode != 0, _tail(done)
    assert "not this revision's committed coverage map" in done.stdout + done.stderr


def test_a_revision_with_no_build_line_is_not_mistaken_for_a_refusal() -> None:
    """The control must match the refusal it needs, not merely a word from `smoke.sh`'s output.

    Review found this gap in the first version of these tests: loosening the control's
    `grep -q 'not the expected '` to `'build'` passed all fifteen of them, because the only
    negative-control case was an unreachable app, whose curl text holds no such word. A
    revision older than #22 answers *without* a `build:` line, and `smoke.sh` says so in a
    message that does contain "build" -- so with a loosened pattern the control would report
    hearing a refusal that never happened. It reaches no wrong green (the real run fails on
    the same server), but a guard that cannot tell an answer from an attempt is this repo's
    recurring defect, and the log would assert something untrue.
    """
    no_build = "version: 0.1.0\nreplay: ok\nstop_reason: end_turn\n"
    with _serving_health(no_build) as url:
        done = _smoke(url, "sha-0b3892c")
    assert done.returncode != 0, _tail(done)
    assert "did not reach the build comparison" in done.stdout
    assert "a build that cannot be deployed is refused" not in done.stdout


def _directives() -> str:
    """The workflow with its full-line comments removed.

    Kept as insurance, not because it is load-bearing today: measured 2026-12-06, an unstripped
    `_directives()` passes every test in this module. This workflow's header does discuss
    credentials and the dispatched ref, but no assertion here searches the whole file for them --
    the credential check below reads this function's output and the trigger check reads only the
    `on:` slice of it, which ends before the header. The sibling `test_verify_image_workflow.py`
    is where the same stripping genuinely carries weight: `verify-image.yml`'s header names
    `GITHUB_TOKEN` and `docker/login-action` outright, so a whole-file search there matches the
    prose that says the job has none -- a test failing on its own documentation, which trains the
    next reader to delete the documentation.

    This file is one comment away from that, and the two modules are read and edited side by
    side, so the stripping stays and this docstring says why it is kept rather than asserting a
    match that does not currently happen (#102).

    Full-line comments only, so a directive smuggled onto a line with a trailing comment is
    still matched.
    """
    return "\n".join(
        line
        for line in WORKFLOW.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )


def test_the_workflow_asks_for_only_what_the_checkout_needs() -> None:
    """The directives are not covered by running the steps, so they are pinned here.

    Review found this gap: flipping `permissions:` to `write-all` passed all nineteen tests,
    because every other test executes a `run:` block and none of them reads the YAML around it.
    The sibling workflow has the same assertion for the same reason, and its single-key half
    exists because the #94 review got a job-level override past the first version of it.
    """
    directives = _directives()
    assert re.search(r"^permissions:\n  contents: read$", directives, re.MULTILINE), (
        "the job needs `contents: read` for the checkout and nothing else"
    )
    # One `permissions:` key in the file: a job-level block overrides the workflow default, so
    # the workflow-level grant above can stay exactly as written while the job is handed more.
    # Quote-tolerant, because `"permissions":` is the same key.
    keys = re.findall(r'^\s*"?permissions"?\s*:', directives, re.MULTILINE)
    assert len(keys) == 1, (
        f"a second `permissions:` key can re-grant what the first gives up: {keys}"
    )
    folded = directives.lower()
    for credential in ("secrets.", "github_token", "github.token", "docker/login-action"):
        assert credential not in folded, (
            f"{credential!r} would hand this job a credential it has no use for, and the step "
            "below executes a script from a dispatcher-chosen revision"
        )


def test_the_checkout_keeps_no_token_and_can_reach_the_pinned_commit() -> None:
    """Both halves survived the suite until review pointed at them.

    `fetch-depth: 0` is load-bearing: the deployed revision is almost never the tip, and a
    shallow clone of the default branch would not contain it -- the job would then fail at the
    checkout step rather than smoke the wrong revision, but it would never run.
    `persist-credentials: false` is the one that matters for safety: the next step checks out a
    revision the dispatcher chose and this job then executes that revision's `scripts/smoke.sh`.
    """
    directives = _directives()
    assert re.search(r"^          fetch-depth: 0$", directives, re.MULTILINE)
    assert re.search(r"^          persist-credentials: false$", directives, re.MULTILINE)


#: The only trigger this job may carry: `workflow_dispatch` *is* the person asking, which is why
#: it is the one name here and the one name absent from `UNASKED_TRIGGERS` below.
ALLOWED_TRIGGERS = frozenset({"workflow_dispatch"})

#: Triggers worth naming in the sabotages below. Not the guard's input, deliberately (#102):
#: an earlier version of this fix enumerated the forbidden names and asked whether each appeared
#: in the `on:` block, which left the guard only as good as the tuple -- measured, dropping
#: `workflow_call` from it passed 34 tests and misspelling `repository_dispatch` passed 35,
#: because a name the workflow will never contain cannot fail an absence check and, with the
#: sabotages parameterised over the same tuple, the dropped name took its own sabotage with it.
#: So the guard reads the `on:` keys and refuses everything it does not expect, and these are
#: examples rather than the definition. `workflow_call` is the one with teeth: a push-triggered
#: workflow in this repo could `uses:` this one, and production would then be smoked on every
#: push without any trigger being named here at all. `repository_dispatch` is that shape from
#: outside the repo.
UNASKED_TRIGGERS = (
    "schedule",
    "push",
    "pull_request",
    "workflow_run",
    "workflow_call",
    "repository_dispatch",
    # Not a trigger GitHub has: the guard must refuse a key on its own terms, not by recognising
    # a name from a list someone has to keep up to date.
    "some_event_github_invents_next_year",
)


def _triggers(directives: str) -> list[str]:
    r"""The keys of the workflow's `on:` block that name an event, in file order.

    Not quite "every key", which is what this said until #104: only two-space keys count, so
    `inputs:` and the input names nested under `workflow_dispatch:` are not triggers and a word
    in the header's prose or a step's `if:` further down is not one either -- and the name must
    be unquoted or *evenly* quoted. A key with a quote on one side, `  push":`, is valid YAML
    whose key is literally `push"`, and this omits it. That costs nothing, because `push"` is
    not an event GitHub fires on, but the docstring says so rather than claiming a completeness
    it does not have: a comment that says what is not so is what #102 was filed about, and this
    is one of the two modules that finding landed in.

    Quote-tolerant in both styles, because YAML quoting a key does not change it and GitHub
    fires on `'push':` exactly as on `push:`. The #103 review measured that as the one route
    left to a vacuous guard: with only `"` tolerated, `  "push":` failed the guard and
    `  'push':` passed it. The backreference requires the same quote on both sides.

    The slice runs from `on:` to the next line at column zero, whatever key that is. It named
    `permissions:` until #104, which coupled the guard to the order of three unrelated blocks:
    move `permissions:` after `concurrency:` -- the same mapping, reordered -- and the slice ran
    on through `concurrency:`, whose `group:` sits at a trigger's indent. Measured on the shipped
    file: `['workflow_dispatch', 'group']`. That direction fails loudly rather than passing, but
    it fails an honest edit.

    A column-zero line is only the *next key* if the block is a block-style mapping. Any other
    shape that puts a line at column zero ends this slice early, and every trigger below it is
    then invisible here.

    **The property, not a list of shapes.** Three consecutive rounds of review each found a new
    shape that ends the slice early and stays valid YAML -- #105 twice, then #106 -- and twice
    the set this docstring had named was falsified by the next one. (Twice, not three times: the
    first round's slice was bounded by `permissions:` and named no set, and the third round's set
    is what #106 falsified and this change removes.) So what is stated here is the property
    rather than the membership:

        This slice is trustworthy only when it ends at a top-level key.

    What catches anything that ends it earlier is the **end probe** in
    `test_the_on_block_ends_at_the_next_top_level_key_whatever_it_is`: it adds a `push:` at the
    *end* of the shipped block and requires this function to see it. The probe does not care
    which shape did the truncating, which is why it also holds for shapes nobody has measured
    yet -- and why the two mechanisms below are *named cases* of the property rather than its
    boundary. Each is pinned because it is load-bearing in its own way:

    * **A flow mapping whose line break lands at column zero.** Measured by the #105 review as a
      silent pass: `yaml.safe_load` said `['workflow_dispatch', 'push']` while this returned
      `['workflow_dispatch']` and all 41 tests passed. The permissions-bounded slice had caught
      it, so the `^\S` bound traded a loud false positive for a silent false negative -- this
      repo's recurring defect inside the guard built to refuse it. The flow-indicator assertion
      **below** closes it (it is below this docstring, in the body; this said "above" until
      #106). It refuses a `[` or a `{` and nothing else: every other shape reaching this slice
      is read, not refused, which is the other half of what #106 corrected here.
    * **A zero-indent block sequence**, `on:` followed by `- workflow_dispatch` / `- push`.
      Valid YAML, no flow indicator, and the slice is cut to a newline -- so this returns `[]`
      and the *absence* check is vacuous against it. The guard's **positive half**
      (`_triggers(...) == ["workflow_dispatch"]`) refuses it, which is why that half is not
      redundant beside the absence check, and
      `test_a_zero_indent_sequence_is_refused_by_the_guards_positive_half` pins it.

    The third shape, found by #106, is recorded as an **example of the property** and gets no
    mechanism of its own, because the end probe already fails on it: a *quoted multi-line scalar
    continued at column zero*, as in

        description: "Expected build tag, e.g. sha-0b3892c. Default: the tag
    apps.yaml pins."

    which in either quote style is valid YAML, folds to the right string, leaves the job intact,
    and makes **both** halves of the guard pass -- a silent pass here, caught by the end probe
    named above. (The plain unquoted form of the same shape is a `ScannerError`.) Adding a
    fourth shape test would rebuild the closed set that has now been wrong twice, so it is
    deliberately not here -- and the #107 review gave a second reason: this is a *family*, not
    a line. A single-quoted
    continuation spliced into the `url:` input does it too, as does one whose column-zero tail
    merely looks like a key (`"something\npermissions: read"`). A fixture would pin one instance
    and imply the set had closed again. The other two shapes are pinned because each has a
    *mechanism* -- a refusal, a positive half -- and this one has none; the probe is the guard.

    Other shapes have been measured invalid YAML, and so cannot be a workflow at all: `---`,
    `...`, a bare word, block scalars `|` and `>`, a `!!str` tag, and a `}` closing a flow opened
    above `on:`. That list is offered as evidence of what has been tried, not as a set to reason
    from -- quoted multi-line scalars sat in it until #106 measured otherwise. A column-zero
    comment never reaches here, because `_directives()` strips it.
    """
    _, found, rest = directives.partition("\non:")
    # Asserted, not indexed: `[1]` on a failed split raises `IndexError` from inside a helper
    # two frames below the test, which says nothing about what is wrong with the file (#104).
    # Reachable by quoting the mapping key as `"on":`, which GitHub honours.
    assert found, "the workflow has no top-level `on:` key, so no trigger can be read from it"
    next_top_level = re.search(r"^\S", rest, re.MULTILINE)
    on_block = rest[: next_top_level.start()] if next_top_level else rest
    # The flow indicator has to be looked for inside the slice as cut, not in the whole file:
    # the `{` that opens a flow mapping always precedes the continuation line that ends the
    # slice early, so it is inside this text whenever the truncation it causes is (#105).
    flow = re.search(r"[\[{]", on_block)
    assert flow is None, (
        "a flow indicator in the `on:` block, which this reader cannot follow: a flow line "
        "break at column zero would end the block early and hide every trigger below it. "
        "It refuses a `[` or `{` in a quoted description too, which is not flow style at all "
        "-- the cheap side to be wrong on. Rewrite the block in block style, or read it with "
        "a YAML parser (see #104)."
    )
    return [
        match.group(2)
        for match in re.finditer(
            r"""^  (['"]?)([A-Za-z_][A-Za-z_0-9]*)\1\s*:""", on_block, re.MULTILINE
        )
    ]


def _unasked_triggers(directives: str) -> list[str]:
    """The `on:` keys that are not `workflow_dispatch` -- every way the job could fire unasked.

    Returns rather than asserts so the guard below and its sabotages run this one function,
    instead of a sabotage proving something about a second copy of the logic.
    """
    return [trigger for trigger in _triggers(directives) if trigger not in ALLOWED_TRIGGERS]


def test_the_job_never_fires_on_its_own() -> None:
    """Four GETs against production per run, so the only trigger is a person asking for them.

    The run itself makes three -- `/healthz`, `/api/health` and `/` -- and the negative control
    makes one: `smoke.sh` GETs `/healthz` and then `fail`s on the build comparison, before the
    other two. Four is what `live-smoke.yml`'s header says. (This docstring said "three" and
    "two requests of its own", which is five and neither count; #102 caught it one commit after
    the #101 review had corrected the same arithmetic in the header.)

    A `schedule:` or a `push:` added here would spend those four on every commit, and a
    `workflow_call:` would let a push-triggered workflow spend them without naming a trigger
    here at all. So the assertion is the whole key set and not a list of names to keep up to
    date: anything but `workflow_dispatch` fails, including a trigger that does not exist yet.
    """
    directives = _directives()
    unasked = _unasked_triggers(directives)
    assert unasked == [], f"these `on:` keys would smoke production unasked: {unasked}"
    # Positive half: without it, a parse that silently returned nothing -- the `on:` block
    # reindented, the key regex broken -- would satisfy the line above having read no keys.
    assert _triggers(directives) == ["workflow_dispatch"]


@pytest.mark.parametrize("trigger", UNASKED_TRIGGERS)
def test_a_second_trigger_is_caught_whatever_it_is_called(trigger: str) -> None:
    """The sabotage for the guard above, through the function the guard itself calls.

    One case per name in `UNASKED_TRIGGERS`, the invented one included: dropping or misspelling
    an entry can now only cost a sabotage case, never weaken the guard, which is the point of
    reading the keys instead of the list (#102).
    """
    sabotaged = _directives().replace("\non:\n", f"\non:\n  {trigger}:\n", 1)
    assert sabotaged != _directives(), "the sabotage did not apply, so it proves nothing"
    assert _unasked_triggers(sabotaged) == [trigger]
    assert _triggers(sabotaged) == [trigger, "workflow_dispatch"]


@pytest.mark.parametrize("key", ("push:", '"push":', "'push':"))
def test_quoting_a_trigger_key_does_not_hide_it(key: str) -> None:
    """A trigger must not be smuggled past the guard by quoting its key.

    The #103 review measured this as the one route left to a vacuous guard: the key pattern
    tolerated `"` and not `'`, so `  "push":` in the `on:` block failed the guard while
    `  'push':` **passed** it -- and `yaml.safe_load` reads both as the key `push`, so GitHub
    would have smoked production on every push with the suite green. Three cases rather than
    one, so the bare form cannot regress while the quoted ones are watched.
    """
    sabotaged = _directives().replace("\non:\n", f"\non:\n  {key}\n", 1)
    assert sabotaged != _directives(), "the sabotage did not apply, so it proves nothing"
    assert _unasked_triggers(sabotaged) == ["push"]
    assert _triggers(sabotaged) == ["push", "workflow_dispatch"]


def test_the_on_block_ends_at_the_next_top_level_key_whatever_it_is() -> None:
    """The slice must not depend on `permissions:` being the block that follows `on:`.

    Moving `permissions:` after `concurrency:` reorders a mapping's top-level keys, which YAML
    treats as the same mapping and GitHub as the same workflow. The old slice ran on through
    `concurrency:`, whose `group:` sits at a trigger's two-space indent: measured against the
    shipped file, `_triggers` returned `['workflow_dispatch', 'group']`, so the guard failed an
    honest edit (#104).

    (The first version of this test moved `permissions:` below the `jobs:` line, reparenting the
    job under it and leaves `jobs:` null -- it parses, but it is not the same workflow, and the
    #105 review was right to call that a false equivalence in a PR about false claims. The
    measurement was unaffected; the claim was not true.)
    """
    directives = _directives()
    permissions = "permissions:\n  contents: read\n"
    assert permissions in directives, "the workflow's permissions block is not where expected"
    moved = directives.replace(permissions, "", 1).replace(
        "\njobs:\n", f"\n{permissions}\njobs:\n", 1
    )
    assert moved != directives, "the sabotage did not apply, so it proves nothing"
    assert _triggers(moved) == ["workflow_dispatch"]
    assert _unasked_triggers(moved) == []

    # The slice ending sooner must not be a hole dressed as tolerance, so the probe goes in at
    # both ends of the block. The #105 review measured why the top alone is not enough: with
    # the slice cut to its first three lines, a `push:` added at the *end* of the block was
    # invisible and all 41 tests still passed while the workflow genuinely fired on push.
    at_the_top = moved.replace("\non:\n", "\non:\n  push:\n", 1)
    # In `moved`, `concurrency:` is what follows the block, so that is where its end is.
    at_the_end = moved.replace("\nconcurrency:\n", "\n  push:\nconcurrency:\n", 1)
    for probe, where in ((at_the_top, "top"), (at_the_end, "end")):
        assert probe != moved, f"the {where} probe did not apply, so it proves nothing"
        assert _unasked_triggers(probe) == ["push"], f"a trigger at the {where} went unseen"


def test_a_flow_style_on_block_is_refused_rather_than_half_read() -> None:
    r"""The silent-pass mode the `^\S` bound would otherwise have introduced (#105 review).

    An input written as a flow mapping whose line break lands at column zero ends the slice
    there, so every trigger below it is invisible: measured on the shipped file, `yaml.safe_load`
    read `['workflow_dispatch', 'push']` while `_triggers` read `['workflow_dispatch']` and the
    whole module passed. A guard that cannot see the trigger it exists to refuse is this repo's
    recurring defect, so flow style in the block is now a diagnosis rather than a parse.

    It is one shape among several, and not a closed set: a zero-indent block sequence ends the
    slice early too (refused by the guard's positive half -- see
    `test_a_zero_indent_sequence_is_refused_by_the_guards_positive_half`), and a quoted
    multi-line scalar continued at column zero does it while passing *both* halves (#106, caught
    by the end probe). This docstring named a closed set until #106 and was wrong, as the same
    sentence in `_triggers` was wrong three rounds running; `_triggers`' docstring now states the
    property the end probe enforces, and this test is one named case of it.
    """
    flow = '      url: {description: "Base URL to smoke.", required: false,\ntype: string}\n'
    sabotaged = _directives().replace(
        '      url:\n        description: "Base URL to smoke. Default: the domain apps.yaml '
        'gives app 20."\n        required: false\n        type: string\n',
        flow,
        1,
    )
    assert sabotaged != _directives(), "the sabotage did not apply, so it proves nothing"
    with_trigger = sabotaged.replace("type: string}\n", "type: string}\n  push:\n", 1)
    assert with_trigger != sabotaged, "the trigger was not added, so this proves nothing"
    for shape in (sabotaged, with_trigger):
        with pytest.raises(AssertionError, match="a flow indicator in the `on:` block"):
            _triggers(shape)


def test_a_zero_indent_sequence_is_refused_by_the_guards_positive_half() -> None:
    """Why `_triggers(...) == ["workflow_dispatch"]` is not redundant beside the absence check.

    `on:` written as a block sequence -- `- workflow_dispatch` / `- push` at column zero -- is
    valid YAML that really fires on push (`yaml.safe_load` reads `['workflow_dispatch',
    'push']`, the job intact), carries no flow indicator, and cuts the slice to a newline. So
    `_unasked_triggers` returns `[]` and **passes**, and only the positive half fails.

    Found by the second #105 review, after this module's docstrings had claimed flow style was
    the only shape that could end the slice early while staying valid YAML. The shape is pinned
    here rather than described so that nobody trims the positive half believing the absence
    check already covers it.

    What trimming it would *not* do is reopen a silent pass, which this docstring and the
    comment below both claimed until #106. Measured: with this shape committed to the real
    workflow, `test_the_on_block_ends_at_the_next_top_level_key_whatever_it_is` fails on its own
    `_triggers(moved) == ["workflow_dispatch"]` whether or not the guard's positive half is
    there. So this shape is the reason to keep the guard's positive half, but that half is not
    the last line of defence -- a claim written in the very round that added the end probe which
    refutes it.
    """
    directives = _directives()
    head, found, rest = directives.partition("\non:\n")
    assert found, "the workflow's `on:` block is not where this test expects it"
    next_top_level = re.search(r"^\S", rest, re.MULTILINE)
    assert next_top_level is not None, "nothing follows the `on:` block to cut it at"
    sequence = f"{head}\non:\n- workflow_dispatch\n- push\n\n{rest[next_top_level.start() :]}"
    # The usual `sequence != directives` stood here and provably could not fire, which is this
    # repo's recurring defect in a line written to prevent it (#106). The impossibility is total,
    # and the proof is a contradiction rather than a length argument: `directives` is
    # `head + "\non:\n" + rest` and `sequence` is `head + "\non:\n" + BLOCK + rest[start:]`,
    # where `BLOCK` is this f-string's 28 literal characters and `start` is the `^\S` offset
    # above. Equality needs `BLOCK + rest[start:] == rest`, so `rest` must begin with `BLOCK`
    # -- which puts `-` at offset 0, and `-` is itself non-space, so `start == 0` and the kept
    # slice is the whole of `rest`, leaving `BLOCK + rest == rest` for a non-empty `BLOCK`.
    # Contradiction, for every input.
    #
    # (The first version of this comment argued it from length -- "strictly longer in every
    # case". The #107 review measured that false and backwards for the only input the test
    # actually uses: against the shipped workflow `sequence` is 300 characters *shorter*, since
    # the slice drops the real `on:` block. The delta is `28 - start`, negative whenever the
    # next top-level key is more than 28 characters into `rest`, which is every realistic
    # workflow. `+28` holds exactly when `start == 0` -- true of the adversarial file whose
    # `on:` block already *is* this sequence, and of no realistic workflow. A false lemma under
    # a true conclusion, in the line replacing a check that could not fail, is the same defect
    # one layer up. Round two of that review then caught the correction itself: dropping the
    # word "adversarial" from this sentence left "that file" pointing at the shipped workflow,
    # three lines up, whose `start` is 328 -- a true scope with a false referent, in the same
    # parenthetical, for the third time. The file is now named rather than pointed at.)
    #
    # What can fail, and is what the sabotage actually has to get right, is the shape it
    # produced:
    assert sequence.partition("\non:\n")[2].startswith("- workflow_dispatch\n- push\n"), (
        "the sabotage did not produce a zero-indent block sequence, so it proves nothing"
    )
    # No flow indicator, so the refusal above does not fire and the slice is simply empty.
    # `== []` is the whole statement: the absence check is satisfied by it, and the positive
    # half's `== ["workflow_dispatch"]` cannot be. (A third assertion spelling that out was here
    # and was vacuous -- neutering it changed nothing, since `== []` already implies it.)
    assert _triggers(sequence) == []
    assert _unasked_triggers(sequence) == [], "the absence check is vacuous here, by shape"


def test_a_workflow_with_no_readable_on_key_is_named_rather_than_crashed_on() -> None:
    """`"on":` is a key GitHub honours and this slice cannot find, so it says so (#104).

    An `IndexError` from two frames inside a helper is loud enough to be safe but says nothing
    about the file; the message does. The assertion is what makes this a diagnosis rather than
    a traceback, so it is worth a case of its own.
    """
    quoted = _directives().replace("\non:\n", '\n"on":\n', 1)
    assert quoted != _directives(), "the sabotage did not apply, so it proves nothing"
    with pytest.raises(AssertionError, match="no top-level `on:` key"):
        _triggers(quoted)

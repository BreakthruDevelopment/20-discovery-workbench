"""`verify-image.yml` is **run**, against a stub registry, rather than grepped for.

The workflow exists because nothing proved app 20's image is *anonymously* pullable, which is
exactly how the deployer pulls it: in `30-apps-infra/deploy/aws.sh`, `crane auth login`
authenticates to ECR, the copy's destination (line 317), so the GHCR *source* pull carries no
credential, and `crane copy --platform linux/arm64` (line 320) runs before the untargeted
`guarded_apply` (line 324) under `set -euo pipefail`. A private, missing or wrong-architecture
image therefore stalls **every** AWS app before the apply (issue #90).

So the workflow is the guard. This file is the guard on the guard, and the reason it executes the
steps instead of asserting their text is the lesson #90 states in its own words: "a verify step
that cannot fail is worse than none, because the next pin bump would cite it." A neutered control
greps identically to a working one -- `if served=$(fetch ...)` with the body deleted, a `fetch`
that always returns non-zero, an `arm64` case arm turned into a catch-all -- and this repo has now
found nine checks that could not fail (#28, #39, #56, #83, #92's two parse sites, and the four in
the 2026-12-02 audit).

What this cannot do is reach the real registry: the agent container's egress proxy refuses
`ghcr.io` with `CONNECT tunnel failed, response 403`, and a CI runner that could reach it would be
testing GHCR's answers rather than this logic. So `curl` is stubbed and every answer the registry
can give is scripted, including the one the negative control exists for -- a registry that serves
everything. The live half is the workflow's own `workflow_run` run after `Publish image`, and a
`workflow_dispatch` with a tag that does not exist.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/verify-image.yml"

#: The two steps, by a token from their `name:`. Order matters: Actions runs them in this order and
#: the second reads what the first wrote to `$GITHUB_ENV`.
RESOLVE = "Resolve the repository"
PULL = "Anonymous pull, negative control first"


def _step_script(name_token: str) -> str:
    """The `run:` block of the one step whose name contains `name_token`, dedented.

    A hand-written reader rather than a YAML parser, following `test_image.py`'s `_directive`:
    this repo's dev group is `mypy`, `pytest`, `pytest-timeout`, `ruff`, and a workflow test is
    not worth a dependency plus its stubs. The cost is that a reformatting of the file could
    silently return nothing, so this fails on anything but exactly one match, and the callers
    assert an anchor from the body they expect.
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


#: A stub `ghcr.io`. Every branch the real registry can take is an env var, so a test asks for an
#: answer rather than for a mock. Written to disk and put first on `PATH`, which is what makes the
#: committed script run unmodified -- no `sed` of the thing under test.
#: `AUTH_ENDPOINT_DOWN` rather than the obvious `TOKEN_DEAD`: ruff's `S106` flags an argument whose
#: name holds "token" and whose value is a literal, and it is right to -- this file passes no
#: credential anywhere, and a name that needs a `noqa` to say so is the wrong name.
STUB_CURL = """#!/bin/bash
# A stub `ghcr.io`, driven entirely by the environment so a test asks for an answer rather than
# for a mock. It emulates the two shapes the workflow uses: `-fsS ... | jq` for the token, and
# `-sS -o <file> -w '%{http_code}'` for the manifest.
#
#   REAL_TAG            the one tag whose manifest answers REAL_STATUS (default 200)
#   REAL_STATUS         what REAL_TAG answers, for an outage that starts after the control
#   SERVE_ALL=1         every tag is 2xx (what the negative control exists to catch)
#   REAL_PLATFORMS      the index's entries, or "none" for a plain manifest
#   MISSING_STATUS      what an unknown tag answers (default 404; 503 to test a bad day)
#   NO_REPLY_FOR        a ref the manifest leg cannot reach at all (curl exit 28)
#   NO_REPLY_MANIFEST=1 the manifest leg never gets a reply, for any ref
#   BLANK_BEARER=1      the token endpoint answers 200 with an empty token string (named this
#                       way, not `EMPTY_TOKEN`, for the `S106` reason given above)
#   GARBAGE_BODY=1      a 200 whose body is not a manifest at all
#   AUTH_ENDPOINT_DOWN  the token endpoint is down for every call
#   AUTH_FAILS_FIRST/AUTH_FAILS_AFTER   ...for the first N calls, or from the Nth on
#   REQUIRE_ACCEPT      the `Accept` the manifest leg must carry (default: the four media types
#                       crane sends). Set it to something the workflow does not send to prove
#                       this enforcement is live rather than inert.
#   REQUIRE_BEARER      likewise for the whole `Authorization` header value.
#
# The manifest leg's two headers are **enforced**, not ignored, which is what makes the shipped
# request's correctness a behavioural fact rather than a text assertion a comment could satisfy
# (#95). Real GHCR behaves this way too: a manifest request with no bearer is a 401, and an
# `Accept` that does not name the index media types cannot be answered with an index.
DEFAULT_ACCEPT=\
'application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json'
out=""
ref=""
want_code=""
accept_sent=""
authz_sent=""
args=("$@")
for index in "${!args[@]}"; do
  case "${args[index]}" in
    -o) out="${args[index+1]}" ;;
    -w) want_code="${args[index+1]}" ;;
    # `-H` only: curl's `--header` would read as an unknown argument and leave both headers
    # empty, which fails closed (406 and 401) rather than passing. Worth knowing before someone
    # "tidies" the workflow into long options and reads the result as a private package.
    -H)
      header="${args[index+1]}"
      case "$header" in
        "Accept: "*) accept_sent="${header#Accept: }" ;;
        "Authorization: "*) authz_sent="${header#Authorization: }" ;;
      esac
      ;;
    https://*) ref="${args[index]}" ;;
  esac
done
if [[ "$ref" == *"/token?"* ]]; then
  [[ "${AUTH_ENDPOINT_DOWN:-}" == 1 ]] && exit 22
  if [[ -n "${AUTH_FAILS_FIRST:-}${AUTH_FAILS_AFTER:-}" && -n "${COUNTER_FILE:-}" ]]; then
    seen=$(cat "$COUNTER_FILE" 2>/dev/null || echo 0)
    echo $((seen + 1)) > "$COUNTER_FILE"
    [[ -n "${AUTH_FAILS_FIRST:-}" && $seen -lt ${AUTH_FAILS_FIRST} ]] && exit 22
    [[ -n "${AUTH_FAILS_AFTER:-}" && $seen -ge ${AUTH_FAILS_AFTER} ]] && exit 22
  fi
  if [[ "${BLANK_BEARER:-}" == 1 ]]; then
    # `jq -er` exits 0 on an empty string -- only null or absent exits 1 -- so this is what
    # `[ -n "$token" ]` in the workflow exists to catch.
    echo '{"token":""}'
  else
    echo '{"token":"anon-xyz"}'
  fi
exit 0
fi
tag="${ref##*/manifests/}"
# No reply at all: curl exit 28 (operation timed out), nothing written, no status printed. This is
# the case that used to read as a refusal.
blind=""
[[ "${NO_REPLY_MANIFEST:-}" == 1 ]] && blind=1
[[ -n "${NO_REPLY_FOR:-}" && "$tag" == "${NO_REPLY_FOR}" ]] && blind=1
if [[ -n "$blind" ]]; then
  echo "curl: (28) Operation timed out" >&2
  exit 28
fi
body() {
  if [[ "${GARBAGE_BODY:-}" == 1 ]]; then
    echo 'this is not a manifest'
    return
  fi
  if [[ "${REAL_PLATFORMS:-linux/amd64 linux/arm64}" == none ]]; then
    echo '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json"}'
    return
  fi
  printf '{"schemaVersion":2,"manifests":['
  first=1
  for platform in ${REAL_PLATFORMS:-linux/amd64 linux/arm64}; do
    [[ $first == 1 ]] || printf ','
    first=0
    printf '{"platform":{"os":"%s","architecture":"%s"}}' "${platform%%/*}" "${platform##*/}"
  done
  printf ',{"platform":{"os":"unknown","architecture":"unknown"}}]}'
}
# Header enforcement. The token leg returned above, so this is the manifest leg alone -- the
# only request that carries either header.
header_status=""
if [[ "$accept_sent" != "${REQUIRE_ACCEPT:-$DEFAULT_ACCEPT}" ]]; then
  # A registry cannot serve an index to a request that did not ask for one.
  header_status=406
elif [[ -n "${REQUIRE_BEARER:-}" ]]; then
  [[ "$authz_sent" != "${REQUIRE_BEARER}" ]] && header_status=401
elif [[ -z "${authz_sent#Bearer }" ]]; then
  # No `Authorization` at all, or a `Bearer` with nothing after it.
  header_status=401
fi
if [[ -n "$header_status" ]]; then
  status="$header_status"
elif [[ "${SERVE_ALL:-}" == 1 ]]; then
  status=200
elif [[ "$tag" == "${REAL_TAG:-}" ]]; then
  status="${REAL_STATUS:-200}"
else
  status="${MISSING_STATUS:-404}"
fi
if [[ -n "$out" ]]; then
  if [[ "$status" == 200 ]]; then
    body > "$out"
  else
    echo '{"errors":[{"code":"MANIFEST_UNKNOWN"}]}' > "$out"
  fi
else
  [[ "$status" == 200 ]] && body
fi
# The format string is honoured rather than assumed: a `-w` the workflow changed to something
# else must not come back as a status. Real curl prints `0` for these on success, so the workflow
# would write `answered-0` and fail closed -- but a stub that ignored the format would hide that a
# later edit had stopped asking for the status at all (#94 review).
case "${want_code:-}" in
  "") ;;
  '%{http_code}') printf '%s' "$status" ;;
  *) printf '0' ;;
esac
# `-f` (the token leg) turns an error status into exit 22; without it (the manifest leg) curl
# exits 0 because it got a reply, which is exactly the distinction the workflow now reads.
if [[ "$status" != 200 && " ${args[*]} " == *" -fsS "* ]]; then
  echo "curl: (22) The requested URL returned error: $status" >&2
  exit 22
fi
exit 0
"""

#: Commands a two-step registry check has no business running. The steps are executed here, so
#: this is the fence `test_image.py` puts round its extracted `RUN` block, for the same reason: a
#: future edit that folded something else into these steps would hand this file those commands.
FORBIDDEN = ("apt-get", "apk", "pip", "useradd", "rm", "mv", "dd", "chmod", "ssh", "git")


def _fence(script: str) -> None:
    assert script.startswith("set -euo pipefail"), "the step no longer starts by failing closed"
    for command in FORBIDDEN:
        assert not re.search(rf"\b{re.escape(command)}\b", script), (
            f"the extracted step would run {command!r}: it is no longer the registry check alone"
        )


def _run(tmp_path: Path, *, tag: str = "", **registry: str) -> subprocess.CompletedProcess[str]:
    """Both steps, the way Actions runs them: resolve writes `$GITHUB_ENV`, the pull reads it."""
    # A knob the stub does not read makes its test vacuous, and silently, because `**registry`
    # accepts any keyword: `REQUIRE_ACCEPTT` for `REQUIRE_ACCEPT` left the whole file green with
    # the enforcement that test exists to exercise switched off, and that typo plus a gutted
    # default comparison put #95 item 1 back with nothing red (re-review of #96, measured).
    # The knobs that assert a *failure* are self-checking -- a typo makes the job pass and the
    # assertion fire -- but `right_accept` and `right_bearer` assert a *pass*, so for those a
    # typo is indistinguishable from the thing they prove.
    #
    # Matched as a shell *expansion*, not as a substring (#97). `knob in STUB_CURL` is satisfied
    # by any prefix of a real knob, and every knob has one: `REQUIRE_ACCEP` passed while doing
    # nothing, so the check caught an added letter but not a dropped one -- and with the default
    # comparison gutted and a junk media type in the workflow's chain, that was #95 item 1 back
    # at 23 passed. `${KNOB:-...}` or `${KNOB}` is how the stub actually reads one, so requiring
    # the `${` and the delimiter admits neither a prefix nor a name that appears only in the
    # stub's comment block (where `EMPTY_TOKEN` and `TOKEN_DEAD` are named as rejected spellings).
    for knob in registry:
        assert re.search(rf"\$\{{{re.escape(knob)}[:}}]", STUB_CURL), (
            f"{knob!r} is not a knob the stub reads, so the test asking for it proves nothing"
        )

    resolve, pull = _step_script(RESOLVE), _step_script(PULL)
    _fence(resolve)
    _fence(pull)
    assert "GITHUB_ENV" in resolve, "the resolve step no longer hands the tag on"
    assert "ghcr.io/token" in pull, "the pull step no longer asks for an anonymous token"

    binaries = tmp_path / "bin"
    binaries.mkdir(exist_ok=True)
    stub = binaries / "curl"
    stub.write_text(STUB_CURL, encoding="utf-8")
    stub.chmod(0o755)

    counter = tmp_path / "auth_calls"
    counter.write_text("0", encoding="utf-8")
    env_file = tmp_path / "github_env"
    env_file.write_text("", encoding="utf-8")
    summary = tmp_path / "summary"
    summary.write_text("", encoding="utf-8")
    env = {
        "PATH": f"{binaries}:{os.environ.get('PATH', '')}",
        "GITHUB_REPOSITORY": "BreakthruDevelopment/20-discovery-workbench",
        "GITHUB_SHA": "abc1234000000000000000000000000000000000",
        "GITHUB_ENV": str(env_file),
        "GITHUB_STEP_SUMMARY": str(summary),
        "INPUT_TAG": tag,
        "COUNTER_FILE": str(counter),
        **registry,
    }

    # S603: executing the committed workflow step is the test, and nothing from a test argument
    # reaches the script except through the environment, exactly as Actions passes it.
    first = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", resolve], check=False, env=env, capture_output=True, text=True
    )
    if first.returncode != 0:
        return first
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            env[key] = value
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", pull], check=False, env=env, capture_output=True, text=True
    )


def test_a_published_multi_arch_tag_is_the_only_thing_that_passes(tmp_path: Path) -> None:
    """The positive case, first, so a check that refuses everything is not read as one that works.

    `REAL_PLATFORMS` defaults to what `publish.yml` creates: an index with `linux/amd64`,
    `linux/arm64` and the `unknown/unknown` attestation entry `jq` is asked to drop.
    """
    passed = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "negative control: a nonexistent tag is refused" in passed.stdout
    # The **whole** line, not a substring of it. Found by mutating the workflow while writing
    # this file: deleting `select(.platform.os != "unknown")` adds `unknown/unknown` to the list,
    # and `"platforms: linux/amd64 linux/arm64" in stdout` still matched -- an assertion a
    # superset satisfies, which is this repo's own recurring defect wearing a different hat. The
    # attestation entry matters because `publish.yml` sets `provenance: false` and `sbom: false`
    # precisely so Lambda and Cloud Run do not meet one; a list that grew one would mean that
    # changed.
    platforms = [line for line in passed.stdout.splitlines() if line.startswith("platforms:")]
    assert platforms == ["platforms: linux/amd64 linux/arm64"], platforms
    assert "::error" not in passed.stdout + passed.stderr
    # The summary is the artifact a pin bump would quote, and nothing asserted it: moving the `OK`
    # line above the arm64 gate passed everything (#94 review). Asserted on both sides -- written
    # on a pass, and *not* written when the gate refuses, which is what makes the placement matter.
    assert "Anonymous pull of" in (tmp_path / "summary").read_text(encoding="utf-8")


def test_the_negative_control_catches_a_registry_that_serves_everything(tmp_path: Path) -> None:
    """The control's whole purpose, and the only way to prove the pull below means anything.

    With `SERVE_ALL`, `sha-0000000` reads as published. A job without this control would report a
    green anonymous pull, and the next pin bump would cite it.
    """
    served = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", SERVE_ALL="1")
    assert served.returncode != 0
    assert "a tag that cannot exist was served, so this job proves nothing" in served.stdout
    # And it ran *before* the real pull, so no green pull is printed alongside the error.
    assert "platforms:" not in served.stdout


def test_a_private_or_missing_image_fails_with_the_visibility_remedy(tmp_path: Path) -> None:
    """The failure the workflow exists for: the deployer's pull would abort the whole deploy.

    The **status is in the message**, and that is not decoration. Dropping `-f` from the manifest
    leg is what lets a 404 be told from a timeout, and it also means curl prints nothing on a 4xx:
    `/tmp/pull.err` is empty, so without the status printed from the phase, 401, 403 and 404 read
    alike in the log (#94 review measured exactly that regression). A private package and a
    mistyped tag have different remedies, and 401 vs 404 is how you tell them apart.
    """
    refused = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-somethingelse")
    assert refused.returncode != 0
    assert "could not be read without credentials" in refused.stderr
    assert "Change visibility" in refused.stderr
    assert "every app in apps.yaml and not only this one" in refused.stderr
    assert "answered 404" in refused.stderr, "the log must say which 4xx the registry gave"

    # A 401 is the shape a private package actually returns, and it must not print as a 404.
    unauthorised = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_STATUS="401")
    assert unauthorised.returncode != 0
    assert "answered 401" in unauthorised.stderr
    assert "404" not in unauthorised.stderr


def test_a_dead_token_endpoint_does_not_blame_the_package(tmp_path: Path) -> None:
    """The two refusals are different facts, and app 18's port told both to change visibility.

    Measured there before this port: a dead token endpoint and a genuinely private package
    produced identical output, and the token case showed no `curl` error at all, because
    `jq -er` swallows it. Sending someone to Package settings to fix a network outage is the kind
    of wrong answer a green-looking check produces, so the phase is recorded.

    **Two cases, because the phase is read twice and both readings must be honest.** A *sustained*
    outage is caught by the control's phase check, before the real tag is ever asked for; an
    outage that begins *after* the control succeeded reaches the real pull's own token branch.
    Before the phase check existed only the second was reachable, and asserting the second alone
    would now be asserting a branch the first case never enters -- which is how a message rots.
    Neither may mention visibility.
    """
    sustained = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", AUTH_ENDPOINT_DOWN="1")
    assert sustained.returncode != 0
    assert "did not hear a refusal" in sustained.stdout
    assert "'token'" in sustained.stdout, "the error should name how far the control got"
    assert "Change visibility" not in sustained.stdout + sustained.stderr

    after_the_control = _run(
        tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", AUTH_FAILS_AFTER="1"
    )
    assert after_the_control.returncode != 0
    assert "no anonymous pull token could be obtained" in after_the_control.stderr
    assert "Change visibility" not in after_the_control.stderr, (
        "a token outage must not be reported as a package-visibility problem"
    )
    assert "Do NOT change the package's visibility" in after_the_control.stderr


def test_an_image_without_arm64_fails_even_though_it_pulls(tmp_path: Path) -> None:
    """`crane copy --platform linux/arm64` is what Lambda runs; amd64 alone aborts the deploy."""
    amd64_only = _run(
        tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_PLATFORMS="linux/amd64"
    )
    assert amd64_only.returncode != 0
    assert "no linux/arm64 manifest" in amd64_only.stdout
    assert "found: linux/amd64" in amd64_only.stdout


def test_a_single_manifest_with_no_index_fails_rather_than_reading_as_empty(
    tmp_path: Path,
) -> None:
    """A plain manifest has no `.manifests`, so `jq` yields nothing -- and nothing has to fail.

    `crane copy --platform linux/arm64` needs an index to choose from, so "no platforms listed"
    is a deploy that aborts, not a detail. `.manifests[]?` makes this empty rather than an error,
    which is precisely why the `case` below it must treat empty as a failure.
    """
    plain = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_PLATFORMS="none")
    assert plain.returncode != 0
    assert "found: none" in plain.stdout


def test_the_dispatch_tag_input_is_validated_before_it_reaches_the_environment(
    tmp_path: Path,
) -> None:
    """A `workflow_dispatch` input reaches `$GITHUB_ENV`, where a newline writes someone else's
    environment line for every later step. Only write-access accounts can dispatch, so this is a
    lock on a door inside the house -- the kind that turns a mistake into an error.
    """
    for hostile in ("sha-ok\nEVIL=1", "sha-x;rm -rf /", "sha ok", "sha-$(id)"):
        refused = _run(tmp_path, tag=hostile, REAL_TAG="sha-abc1234")
        assert refused.returncode != 0, f"{hostile!r} was accepted as a tag"
        assert "is not a plain tag" in refused.stdout
        written = (tmp_path / "github_env").read_text(encoding="utf-8")
        assert "EVIL" not in written, "a hostile tag reached $GITHUB_ENV"

    # And the fallback: no input means the commit that published, as `sha-<short>`.
    fallback = _run(tmp_path, REAL_TAG="sha-abc1234")
    assert fallback.returncode == 0, fallback.stdout + fallback.stderr


def _directives() -> str:
    """The workflow with its comment lines removed.

    Needed because this file's assertions are about what the job *does*, and the workflow's own
    header explains the hole it fills by naming `GITHUB_TOKEN` and `docker/login-action` -- so a
    whole-file substring search for a credential matches the prose that says the job has none.
    That is a test failing on its own documentation, which would train the next reader to delete
    the documentation. Full-line comments only: a credential smuggled onto a line with a trailing
    comment is still matched.
    """
    return "\n".join(
        line
        for line in WORKFLOW.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )


def _step_directives(name_token: str) -> str:
    """`_step_script`, with full-line comments removed.

    `_step_script` keeps the step's comments, and this step's comments are extensive -- they quote
    the very literals the counting assertions count. So an `Accept` line or a `--max-time` could be
    deleted from the request and left behind in a comment with every count still satisfied (#95,
    measured: all four gates green). Mirrors `_directives()`, which strips the whole file for the
    same reason; full-line comments only, so a literal smuggled onto a line with a trailing
    comment is still counted.
    """
    return "\n".join(
        line for line in _step_script(name_token).splitlines() if not line.lstrip().startswith("#")
    )


def test_the_workflow_asks_for_no_permissions_and_carries_no_credential() -> None:
    """What makes this test the deployer's path rather than `publish.yml`'s.

    `publish.yml`'s `imagetools inspect` (line 102) runs in the job that authenticated at lines
    90-94, so a private package inspects perfectly there -- which is the hole this workflow fills.
    A later edit that handed this job a `packages: read` token would quietly turn it back into
    that same non-check, so the absence is asserted rather than left to the comment.
    """
    directives = _directives()
    assert re.search(r"^permissions: \{\}$", directives, re.MULTILINE), (
        "the job must request no permissions, or it is not testing the deployer's path"
    )
    # **One** `permissions:` key in the file. The #94 review showed the two halves of a silent
    # regression: a job-level `permissions:` block overrides the workflow default, so the
    # workflow-level `permissions: {}` above can stay exactly as written while the job is handed
    # `packages: read`. That plus a `-u` on the token curl restores `publish.yml`'s authenticated
    # non-check -- the precise hole this workflow exists to fill -- and neither half was caught.
    # Quote-tolerant, because `"permissions":` is the same key and `count("permissions:")` did
    # not see it -- the #94 re-review got a job-level override past this with quoted keys.
    keys = re.findall(r'^\s*"?permissions"?\s*:', directives, re.MULTILINE)
    assert len(keys) == 1, (
        "a second `permissions:` key means a job-level override, which can re-grant what the "
        f"workflow-level `permissions: {{}}` gives up: {keys}"
    )
    # Case-folded, because `${{ github.TOKEN }}` is the same expression, and the search is for a
    # shape rather than a spelling: `github['token']` got past a substring list in the #94
    # re-review. Those spellings are inert while `permissions: {}` holds -- the token has no
    # `packages` scope -- but the pair of them is what restores the authenticated pull, and a
    # credential list that only catches the common spelling is the kind of guard this file exists
    # to refuse.
    folded = directives.lower()
    for credential in ("secrets.", "github_token", "github.actor", "docker/login-action"):
        assert credential not in folded, (
            f"{credential!r} would make this an authenticated pull, which is the hole this "
            "workflow exists to fill rather than repeat"
        )
    for pattern in (
        # `github.token`, `github['token']`, `github[ "token" ]`.
        r"github\s*[.\[]\s*['\"]?token",
        # A credential handed to curl directly rather than through an action.
        r"(^|\s)(-u|--user)(\s|=)",
        r"netrc",
        # Any `packages` scope, however spaced or quoted.
        r'"?packages"?\s*:\s*"?(read|write)',
        # A hand-built credential header that is not the anonymous bearer from ghcr.io/token.
        r"Authorization:\s*Basic",
    ):
        assert not re.search(pattern, directives, re.IGNORECASE | re.MULTILINE), (
            f"a credential matching {pattern!r} would authenticate the pull this job exists to "
            "make anonymously"
        )
    # The comment stripper has to be the reason, not an empty string: a `_directives()` that
    # returned nothing would satisfy every assertion above it.
    assert "jobs:" in directives and "ghcr.io/token" in directives


def test_the_control_runs_before_the_pull_in_the_shipped_script() -> None:
    """Order is the property, and it is one line apart from being decoration.

    If the real pull ran first, a registry that serves everything would print a green pull and
    then fail -- the error would be there, but so would a `platforms:` line that someone could
    quote. The control is first so that a job which cannot fail never reports a pass at all.
    """
    pull = _step_script(PULL)
    control = pull.index("a tag that cannot exist was served")
    real = pull.index('fetch "${TAG}"')
    assert control < real, "the negative control must run before the real pull"


def test_a_control_that_never_reached_the_registry_is_not_a_refusal(tmp_path: Path) -> None:
    """A *transient* token outage used to let the job go green (#94 review).

    `fetch` returns non-zero both when the registry refuses a tag and when it could not be asked
    at all, and only the first says anything about this package. A sustained outage fails the real
    pull too, so the job could not go green on one -- but down for the control's call and up for
    the next, the control passed vacuously and the real tag then read fine. The phase check after
    the control closes it: only `answered-4*` means the registry was asked and said no.

    Mutation: deleting that check returns this to 0, a green job on a control that proved nothing.
    """
    transient = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", AUTH_FAILS_FIRST="1")
    assert transient.returncode != 0, transient.stdout + transient.stderr
    assert "did not hear a refusal" in transient.stdout
    # And the real pull is not reported: the job stopped at the control.
    assert "platforms:" not in transient.stdout


def test_the_arm64_requirement_is_the_whole_platform_not_the_substring(tmp_path: Path) -> None:
    """`windows/arm64` is an arm64 the deploy cannot use, and `*"arm64"*` would accept it.

    From the #94 review: the shipped `*" linux/arm64 "*)` is correct, but only the `arm64` half of
    it was pinned -- loosening it to `*"arm64"*)` passed everything. `crane copy --platform
    linux/arm64` wants that exact platform, so the test now asks for a wrong-OS arm64.
    """
    wrong_os = _run(
        tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_PLATFORMS="windows/arm64"
    )
    assert wrong_os.returncode != 0
    assert "no linux/arm64 manifest" in wrong_os.stdout
    assert "found: windows/arm64" in wrong_os.stdout
    assert (tmp_path / "summary").read_text(encoding="utf-8") == "", (
        "a refused image must not leave an `OK` line in the step summary for someone to quote"
    )


def test_the_helpers_this_file_leans_on_cannot_be_quietly_gutted(tmp_path: Path) -> None:
    """Second-order, and the #94 review was right that it is worth a few lines.

    Every behavioural test above runs through `_fence` and `FORBIDDEN`, and the no-credential test
    reads `_directives()`. An empty `FORBIDDEN`, a `_fence` that returns at once, or a
    `_directives()` whose comment filter became `"#" in line` would all leave the file green while
    removing what it checks. The first two are pinned by their own emptiness; the third by the
    property its docstring claims -- full-line comments only. `_run`'s knob check is the fourth,
    and it is here for the same reason: deleting it leaves the file green, because what it
    catches is a knob nobody has mistyped *yet*.
    """
    assert len(FORBIDDEN) >= 8, "the fence's denylist has been emptied"
    for command in ("rm", "chmod", "apt-get"):
        assert command in FORBIDDEN

    # Both of `_fence`'s halves have to refuse something, or each is a no-op every caller passes
    # through. The #94 re-review found the denylist loop unexercised: the old probe started with
    # `echo`, so the `startswith` assert fired first and the loop was never reached -- deleting
    # the loop entirely left this file green. One probe per half now.
    for probe, half in (
        ("echo hello\n", "the shape assertion"),
        ("set -euo pipefail\nrm -rf /\n", "the denylist"),
    ):
        try:
            _fence(probe)
        except AssertionError:
            continue
        raise AssertionError(f"_fence no longer refuses anything through {half}")

    # A full-line comment goes; a line carrying a trailing comment stays, credential and all.
    # `"#" in line` would drop the second, which is how a smuggled credential would hide.
    stripped = _directives()
    assert "# The one thing `publish.yml` cannot tell us" not in stripped
    assert "ghcr.io/token?scope=repository:${REPO}:pull&service=ghcr.io" in stripped
    assert "fetch() { # $1 = tag or digest" in stripped, (
        "a line with a trailing comment was dropped, so a credential could hide behind one"
    )

    # And the same property for the one-step reader the request assertions count through. A
    # `_step_directives` that returned `_step_script` unchanged would put those counts back where
    # #95 found them: satisfiable by a comment. The pull step's comments quote both literals, so
    # they are the probe -- `--max-time 30` appears in the directives twice and in the comments
    # as prose, and `linux/arm64` likewise.
    step = _step_directives(PULL)
    assert "# Exactly what `crane` does without credentials" not in step, (
        "the step's comments were not stripped, so the counts below are back to counting prose"
    )
    assert "fetch() { # $1 = tag or digest" in step, "a trailing-comment line was dropped"
    assert "https://ghcr.io/v2/${REPO}/manifests/$1" in step

    # And `_run` refuses a knob the stub does not read, which is what makes a mistyped knob a
    # failure rather than a vacuous test. The assertion fires before any subprocess starts, so
    # these probes run nothing.
    #
    # Two of them, because the two ways of writing the check differ on the second. `REQUIRE_ACCEP`
    # is a *prefix* of a real knob, so the substring form this replaced (`knob in STUB_CURL`)
    # accepts it -- which is #97: a dropped letter passed while doing nothing. Probing with an
    # unrelated name alone cannot tell the two forms apart, so reverting to the weaker one was
    # green. Probing with a prefix pins the form itself.
    #
    # ...but only while that value is a *strict* prefix of a knob the stub really reads, which is
    # a property of a spelling held somewhere else, so this asks the stub rather than trusting it
    # (#99). Rename `REQUIRE_ACCEPT` and the probe becomes a prefix of nothing: both values
    # collapse to "an unrelated name", and the form stops being pinned with nothing red. Measured:
    # the rename alone is 23 passed (correct, the knob check still works), and the rename *plus* a
    # revert to `knob in STUB_CURL` is also 23 passed -- the pin silently gone. Deriving the knobs
    # here turns that into a failure whose message says what to do.
    prefix_probe = "REQUIRE_ACCEP"
    knobs = re.findall(r"\$\{([A-Z_]+)[:}]", STUB_CURL)
    assert any(knob.startswith(prefix_probe) and knob != prefix_probe for knob in knobs), (
        f"{prefix_probe!r} is no longer a strict prefix of any knob the stub reads, so it no "
        f"longer pins `_run`'s check to the expansion form -- point it at a knob that exists"
    )
    for absent in ("NOT_A_KNOB_THE_STUB_READS", prefix_probe):
        try:
            _run(tmp_path, tag="sha-abc1234", **{absent: "1"})
        except AssertionError:
            continue
        raise AssertionError(f"_run no longer refuses {absent!r}, a knob the stub does not read")


def test_a_control_that_got_no_reply_is_not_a_refusal(tmp_path: Path) -> None:
    """The defect two reviewers found in this PR's first version, and the reason for `%{http_code}`.

    The phase used to be set to `manifest` *before* the request, so a manifest-leg timeout read
    exactly like a 404: the control "refused" a tag it never heard about and the job went green on
    the real tag moments later. Measured then, against a stub that timed out only for
    `sha-0000000`: returncode 0, "a nonexistent tag is refused", `platforms: linux/amd64
    linux/arm64`. A guard that cannot tell an answer from an attempt cannot fail.

    Two shapes here, because they reach the two readings of the phase:

    - no reply for **the control's ref only**, which is the transient case that went green;
    - no reply for **anything**, which must fail *and* must not blame the package's visibility.
    """
    control_only = _run(
        tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", NO_REPLY_FOR="sha-0000000"
    )
    assert control_only.returncode != 0, control_only.stdout + control_only.stderr
    assert "did not hear a refusal" in control_only.stdout
    assert "'manifest-sent'" in control_only.stdout
    assert "platforms:" not in control_only.stdout, "the job reported a pull after a blind control"

    everything = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", NO_REPLY_MANIFEST="1")
    assert everything.returncode != 0
    assert "Change visibility" not in everything.stdout + everything.stderr, (
        "no reply from the registry must not be reported as a private package"
    )


def test_a_registry_having_a_bad_day_is_not_a_refusal_either(tmp_path: Path) -> None:
    """`answered-503` is the registry failing, not this package being private.

    With `-f` and an exit-code test, a 5xx was indistinguishable from a 404, so the control would
    have accepted a 503 as "refused" and the real pull would have sent someone to Package
    settings over it. Reading `%{http_code}` makes both cases say what actually happened.
    """
    control_got_503 = _run(
        tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", MISSING_STATUS="503"
    )
    assert control_got_503.returncode != 0
    assert "did not hear a refusal" in control_got_503.stdout
    assert "'answered-503'" in control_got_503.stdout


def test_an_outage_that_starts_after_the_control_reaches_the_pulls_own_branches(
    tmp_path: Path,
) -> None:
    """The two error branches after the control, and the reason this test exists at all.

    Written because they were **unreachable**. Measured while verifying this change: deleting the
    `manifest-sent` branch and deleting the `answered-5*` branch each left the file green at 15
    passed, because every case that produced those phases was caught by the control first -- the
    control asks for `sha-0000000` through the same `fetch`, so a registry down for everything
    never gets as far as the real tag. A branch no test can reach is a branch that cannot fail,
    which is the whole subject of this file.

    What reaches them is an outage that begins **after** the control heard its 404: the control
    passes on `sha-0000000`, and the real tag then times out, or 503s. Neither may mention
    visibility -- that is the wrong-remedy defect this PR fixed for the token leg, and these are
    the same defect two legs over.
    """
    no_reply = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", NO_REPLY_FOR="sha-abc1234")
    assert no_reply.returncode != 0
    assert "answered nothing" in no_reply.stderr
    assert "Change visibility" not in no_reply.stderr
    assert "negative control: a nonexistent tag is refused" in no_reply.stdout

    bad_day = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_STATUS="503")
    assert bad_day.returncode != 0
    assert "returned 503" in bad_day.stderr
    assert "Change visibility" not in bad_day.stderr, (
        "a 5xx is the registry failing, not a private package"
    )
    assert "negative control: a nonexistent tag is refused" in bad_day.stdout

    # And a 404 on the real tag *is* the private-or-missing case, which must still say so.
    missing = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_STATUS="404")
    assert missing.returncode != 0
    assert "Change visibility" in missing.stderr


def test_the_arm64_match_is_fenced_by_spaces_not_just_the_whole_platform(tmp_path: Path) -> None:
    """`linux/arm64x` is not `linux/arm64`, and `*"linux/arm64"*` would accept it.

    From the #94 re-review: the `windows/arm64` case pins the `linux/` half, but dropping the
    spaces from `*" linux/arm64 "*)` still passed, because no fixture offered a platform that
    *starts* with `linux/arm64`. `crane copy --platform linux/arm64` wants the exact string.
    """
    suffixed = _run(
        tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_PLATFORMS="linux/arm64x"
    )
    assert suffixed.returncode != 0
    assert "no linux/arm64 manifest" in suffixed.stdout
    assert "found: linux/arm64x" in suffixed.stdout


def test_the_arm64_fence_holds_on_both_sides(tmp_path: Path) -> None:
    """`xlinux/arm64` and `linux/arm64x` are both arm64s the deploy cannot use.

    Third time this shape has come up on this PR, which is the reason it gets its own test rather
    than another assertion in an existing one. `*" linux/arm64 "*)` has a space at each end and
    each was pinned separately: `windows/arm64` pins the `linux/` prefix, `linux/arm64x` pins the
    trailing space, and dropping the **leading** space still passed 16/16 until this case -- the
    #94 review measured `linux/amd64 xlinux/arm64` giving returncode 0 and an `OK` summary, a
    false green in the shipped check.
    """
    for platform in ("xlinux/arm64", "linux/arm64x", "windows/arm64", "linux/arm64-v8"):
        refused = _run(
            tmp_path,
            tag="sha-abc1234",
            REAL_TAG="sha-abc1234",
            REAL_PLATFORMS=f"linux/amd64 {platform}",
        )
        assert refused.returncode != 0, f"{platform!r} was accepted as linux/arm64"
        assert "no linux/arm64 manifest" in refused.stdout
        assert (tmp_path / "summary").read_text(encoding="utf-8") == ""


def test_an_empty_bearer_never_reaches_the_manifest_request(tmp_path: Path) -> None:
    """`[ -n "$token" ] || return 1` is load-bearing, and was held by nothing.

    `jq -er` exits **0** on `{"token":""}` -- only `null` or an absent key exits 1 -- so without
    that line an empty `Authorization: Bearer` header would go out, and the refusal that came back
    would be reported as a private package. Measured in the #94 review: deleting the line passed
    16/16.

    The phase is the tell. An empty token means the manifest request was never sent, so the
    control must report `'token'`, not a refusal.
    """
    empty = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", BLANK_BEARER="1")
    assert empty.returncode != 0
    assert "did not hear a refusal" in empty.stdout
    assert "'token'" in empty.stdout, "an empty token must not count as a manifest request"
    assert "Change visibility" not in empty.stdout + empty.stderr


def test_a_reply_that_is_not_a_manifest_is_named_as_such(tmp_path: Path) -> None:
    """The `jq` failure branch, which no fixture reached: the repo's stub always wrote valid JSON.

    A 200 carrying something that is not a manifest is a different fact from a 404 and from an
    index without arm64, and it had its own message and no test. Deleting the branch passed 16/16.
    """
    garbage = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", GARBAGE_BODY="1")
    assert garbage.returncode != 0
    assert "answered something that is not a manifest" in garbage.stdout
    assert (tmp_path / "summary").read_text(encoding="utf-8") == ""


def test_the_shipped_accept_and_bearer_are_enforced_rather_than_asserted(tmp_path: Path) -> None:
    """The stub refuses a request that is not the one `crane` sends -- and that refusal is live.

    #95's point: the three properties in the test below are asserted against the shipped *text*,
    and `_step_script` kept comments, so each could be satisfied while the request changed. The
    better fix, which this is, moves them into the stub: it answers 406 unless the manifest leg
    carries exactly the four comma-joined media types, and 401 unless it carries a bearer. A
    comment cannot change what `curl` is handed, so every behavioural test in this file now also
    asserts that the request is the right one -- `test_a_published_multi_arch_tag_is_the_only_
    thing_that_passes` goes red if the `Accept` list is cut or the bearer dropped.

    This test is the proof that the enforcement is not inert, which is the thing this repo keeps
    finding: `REQUIRE_ACCEPT` and `REQUIRE_BEARER` demand something the workflow does not send,
    and the job must fail. Without them, a stub whose comparison always matched would read
    exactly like this one.
    """
    # A wrong `Accept` is a 406 -- and making that reachable turned up a third instance of
    # #95's wrong-remedy defect, which is why the workflow changed too. Measured before the fix:
    # 406 is a 4xx, so `answered-4*` accepted it as the control's refusal and the real tag then
    # drew the "make the package public" message. A 406 is this job's own request being
    # unserveable; re-running cannot fix it and neither can the package's visibility.
    wrong_accept = _run(
        tmp_path,
        tag="sha-abc1234",
        REAL_TAG="sha-abc1234",
        REQUIRE_ACCEPT="application/vnd.oci.image.index.v1+json",
    )
    assert wrong_accept.returncode != 0, "a request the registry cannot serve must not pass"
    assert "rejected the negative control's own request" in wrong_accept.stdout
    assert "'answered-406'" in wrong_accept.stdout
    assert "a nonexistent tag is refused" not in wrong_accept.stdout, (
        "a 406 was accepted as the control's refusal, so the pull below proved nothing"
    )
    assert "Change visibility" not in wrong_accept.stdout + wrong_accept.stderr, (
        "a 406 is this job's own request being wrong, not the package being private"
    )

    # ...and demanding exactly the four media types must *pass*. This is the half the first
    # review of this PR found missing, and it is the one that pins the shipped list: the two
    # assertions above exercise the knob, so gutting the stub's *default* comparison -- which is
    # what the file's other twenty tests lean on -- left them green. Measured: both
    # `[[ -n "${REQUIRE_ACCEPT:-}" && ... ]]` and `"${REQUIRE_ACCEPT:-$accept_sent}"`, each with
    # a junk media type in the workflow's chain, passed 22/22 before this case existed.
    right_accept = _run(
        tmp_path,
        tag="sha-abc1234",
        REAL_TAG="sha-abc1234",
        REQUIRE_ACCEPT=(
            "application/vnd.oci.image.index.v1+json,"
            "application/vnd.docker.distribution.manifest.list.v2+json,"
            "application/vnd.oci.image.manifest.v1+json,"
            "application/vnd.docker.distribution.manifest.v2+json"
        ),
    )
    assert right_accept.returncode == 0, (
        "the shipped Accept is not the four comma-joined media types crane sends: "
        + right_accept.stdout
        + right_accept.stderr
    )

    # The bearer: demanding the exact token the stub's own token endpoint issued must *pass*,
    # which is what shows the workflow forwards that token and not something else...
    right_bearer = _run(
        tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REQUIRE_BEARER="Bearer anon-xyz"
    )
    assert right_bearer.returncode == 0, right_bearer.stdout + right_bearer.stderr
    # ...and demanding any other value must fail, which is what shows the check is live. A 401 on
    # the real tag *is* the private-package case, so here the visibility remedy is the right one.
    wrong_bearer = _run(
        tmp_path,
        tag="sha-abc1234",
        REAL_TAG="sha-abc1234",
        REQUIRE_BEARER="Bearer not-the-anonymous-one",
    )
    assert wrong_bearer.returncode != 0, "an unauthorised manifest request must not pass"
    assert "Change visibility" in wrong_bearer.stderr


def test_a_throttled_registry_is_neither_a_refusal_nor_a_visibility_problem(
    tmp_path: Path,
) -> None:
    """408 and 429 are 4xx that say nothing about this package, and #95's wrong-remedy item.

    GHCR rate-limits anonymous pulls and this job makes two of them, so a 429 is a realistic
    answer rather than a hypothetical. Before this change `answered-4*` accepted it as the
    control's refusal, and the real pull's `else` branch told the operator to make the package
    public -- the same wrong-remedy defect #94 fixed for the token leg and the 5xx leg, one status
    over. A 408 is the same case. Neither is a false green (the job fails either way, and since
    #94 the status is in the message), so what is wrong is only the suggested fix -- which is
    enough, because an operator who follows it makes a private-by-nobody package public for
    nothing and still has a throttled runner.
    """
    for status in ("429", "408"):
        # The control: it must refuse to treat a throttle as the refusal it exists to hear.
        # (The same loop shape covers 400/406 in the test below.)
        control = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", MISSING_STATUS=status)
        assert control.returncode != 0, f"a {status} control must not pass"
        assert f"'answered-{status}'" in control.stdout
        assert "throttled or timed out" in control.stdout
        assert "a nonexistent tag is refused" not in control.stdout, (
            f"a {status} was accepted as the control's refusal"
        )
        assert "Change visibility" not in control.stdout + control.stderr

        # The real tag, after a control that heard its 404: the re-run branch, not the visibility
        # branch. This is the leg that reaches the wrong remedy, so it is the one that matters.
        real = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_STATUS=status)
        assert real.returncode != 0
        assert "a nonexistent tag is refused" in real.stdout, "the control should have passed"
        assert f"returned {status}" in real.stderr
        assert "re-run the job" in real.stderr
        assert "Change visibility" not in real.stderr, (
            f"a {status} is the registry declining to answer, not a private package"
        )


def test_a_request_the_registry_rejects_blames_the_request_and_not_the_package(
    tmp_path: Path,
) -> None:
    """The real pull's own `answered-400|answered-406` arm, which the first review found dead.

    Deleting the arm, or moving it below the `*)` catch-all, left the suite at 22 passed while a
    real-tag 406 drew `could not be read without credentials ... Change visibility` -- the exact
    wrong remedy the arm was added to prevent. That is the negative-control-shadowing shape that
    made the `manifest-sent` and `answered-5*` branches unreachable in #94, one leg over: the
    control asks for `sha-0000000` through the same `fetch`, so anything that answers for every
    ref is caught there and never reaches this leg. What reaches it is a status the *real tag*
    alone returns, which is what `REAL_STATUS` is for.

    400 is in the arm because it is reachable, which the first review established against this
    PR's own claim that it was not: the resolve step validates the tag's **character set**
    (`*[!A-Za-z0-9._-]*`), not the OCI tag grammar, so a dispatched `-x`, `.x` or 200-character
    tag is accepted and the registry answers `TAG_INVALID`. Write access only, like the rest of
    the dispatch input's reach, and a wrong remedy rather than a false green -- but live.
    """
    for status in ("406", "400"):
        # The control first, as the throttle test does: a status that says the request was
        # rejected is not the refusal the control exists to hear, so it must stop the job rather
        # than pass it on. Pinning this half was the re-review's second finding -- folding the
        # `400` out of the control's arm left the file green, because only the 406 half was
        # reached. (A control 400 is not reachable from this workflow's own request, whose ref is
        # the hard-coded `sha-0000000`; it is the arm's symmetry that is worth holding.)
        control = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", MISSING_STATUS=status)
        assert control.returncode != 0, f"a {status} control must not pass"
        assert f"'answered-{status}'" in control.stdout
        assert "rejected the negative control's own request" in control.stdout
        assert "a nonexistent tag is refused" not in control.stdout, (
            f"a {status} was accepted as the control's refusal"
        )
        assert "Change visibility" not in control.stdout + control.stderr

        rejected = _run(tmp_path, tag="sha-abc1234", REAL_TAG="sha-abc1234", REAL_STATUS=status)
        assert rejected.returncode != 0, f"a {status} must not pass"
        assert "a nonexistent tag is refused" in rejected.stdout, "the control should have passed"
        assert "rejected this job's own request" in rejected.stderr
        assert f"({status})" in rejected.stderr, "the status must be in the message"
        assert "Change visibility" not in rejected.stderr, (
            f"a {status} is this job's request being wrong, not the package being private"
        )
        assert "do not re-run unchanged" in rejected.stderr, (
            f"re-running cannot fix a {status}, unlike a throttle or a 5xx"
        )
        # The arm has to be the one that answered, not the catch-all reached by fall-through.
        assert "could not be read without credentials" not in rejected.stderr
        # And the step must stop here rather than carrying on into the platform check, whose
        # message ("no linux/arm64 manifest") would be the last line of the log and a lie.
        assert "no linux/arm64 manifest" not in rejected.stdout + rejected.stderr


def test_the_request_the_workflow_sends_is_the_one_crane_sends() -> None:
    """Three properties of the request that only the shipped text can show.

    The stub cannot hold these: it ignores headers, so dropping the `Accept` list or `--max-time`
    is invisible behaviourally (#94 review). The `Accept` list is load-bearing by the file's own
    comment -- four separate header lines leave which one a registry honours up to the registry,
    and a wrong choice there reads here as "private" and sends someone to Package settings for
    nothing. `--max-time` is what turns a hung registry into a failure rather than a job that sits
    until the 10-minute timeout with no diagnosis.
    """
    pull = _step_directives(PULL)
    assert "-w '%{http_code}'" in pull, (
        "the status is what tells a refusal from silence; without it the phase cannot be written"
    )
    # The *numbers* are read and compared, rather than a literal counted: `count("--max-time
    # 30") == 2` admitted `--max-time 3000`, because the longer literal contains the shorter one,
    # and 50 minutes against a 10-minute job timeout makes the timeout decorative (#95). A
    # negative lookahead would also work, but it is one token whose deletion nothing would catch;
    # this cannot admit a longer number in the first place, and it also pins the count.
    assert re.findall(r"--max-time (\d+)", pull) == ["30", "30"], (
        "both requests must time out, and in 30 seconds each"
    )
    assert 'accept="${accept},' in pull and pull.count('accept="${accept},') == 3, (
        "the four media types must be sent as one comma-joined Accept header, as crane sends them"
    )
    assert '-H "Accept: ${accept}"' in pull
    # And the bearer is the anonymous one from the token endpoint, not something else.
    assert '-H "Authorization: Bearer ${token}"' in pull

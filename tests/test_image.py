"""What the built image does by default, asserted against the Dockerfile.

The deployed container is `wb serve`. Six slices of this app were built, reviewed and
merged while the image's command was `--version`, which prints one line and exits, so
nothing deployable existed and no test or workflow step said so (issue #24).

`ci.yml`'s `Container image` job proves the real thing: it builds the image, runs it with
no arguments and curls both routes. These assertions are the cheap half -- they run in
`pytest`, need no Docker, and fail on the one-line edit that would put the image back to
printing a version.

The same applies to the Lambda Web Adapter (issue #29). `stacks/aws/main.tf` deploys this
app as a `package_type = "Image"` Lambda, which cannot initialise without the adapter, and
forwards to `AWS_LWA_PORT=3000` while setting no `PORT`. Neither fact is visible from inside
the app, and neither is checkable without AWS -- so what is pinned here is the Dockerfile
contract that those two facts require. These are the cheapest tests in the repo and they
guard the most expensive failure: a deploy that fails init on every invoke.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def _directive(name: str) -> str:
    """The last `name` instruction in the Dockerfile, as written."""
    found: list[str] = []
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith(f"{name} "):
            found.append(stripped[len(name) + 1 :].strip())
    assert found, f"the Dockerfile has no {name} instruction"
    return found[-1]


def _exec_form(name: str) -> list[str]:
    """A JSON exec-form instruction as its argument list.

    Exec form and not shell form on purpose: shell form wraps the process in `/bin/sh -c`,
    which does not forward SIGTERM, so the platform's stop signal would be swallowed and
    every deploy would wait out the kill timeout.
    """
    raw = _directive(name)
    assert raw.startswith("["), f"{name} must be exec form, so signals reach the process"
    parsed = json.loads(raw)
    assert isinstance(parsed, list) and all(isinstance(item, str) for item in parsed)
    return parsed


def _run_block_containing(token: str) -> str:
    """The one `RUN` instruction whose body contains `token`, as a runnable shell script.

    Line continuations are folded, so the result is what `/bin/sh -c` would be handed. This
    exists so a test can **execute** a build step instead of grepping for it: a step whose
    comparison has been neutered greps identically to one that works.
    """
    lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if current is None:
            if not stripped.startswith("RUN "):
                continue
            current = [stripped.removeprefix("RUN ")]
        else:
            current.append(stripped)
        if not current[-1].endswith("\\"):
            blocks.append(current)
            current = None
    if current is not None:
        blocks.append(current)
    matching = [
        "\n".join(part.removesuffix("\\").rstrip() for part in block)
        for block in blocks
        if any(token in part for part in block)
    ]
    assert len(matching) == 1, f"expected exactly one RUN block containing {token!r}"
    return matching[0]


def _elf(e_machine: int) -> bytes:
    """A minimal ELF header carrying `e_machine` where the build step reads it: offset 18, LE."""
    return b"\x7fELF" + b"\0" * 14 + e_machine.to_bytes(2, "little") + b"\0" * 4


def test_the_image_entry_point_is_the_cli_by_absolute_path() -> None:
    """AWS requires an absolute path for a container image's entry point.

    `wb` is at /opt/venv/bin/wb, reachable only via this image's own PATH. Lambda's documented
    default PATH does not include it, so a bare `wb` depends on whether Lambda's init resolves
    the command against the merged environment -- unobservable from here, and a failed init in
    production if it does not. The template's bare `node` is not precedent: /usr/local/bin is
    already on Lambda's default PATH.
    """
    entry = _exec_form("ENTRYPOINT")
    assert entry == ["/opt/venv/bin/wb"]
    # The property, not just the value: a future rename must stay absolute.
    assert entry[0].startswith("/"), "the entry point must be an absolute path"


def test_the_image_serves_by_default_rather_than_printing_a_version() -> None:
    """The regression that made the app undeployable. `--version` here is the bug."""
    assert _exec_form("CMD") == ["serve"]


def test_the_build_validates_the_lock() -> None:
    """`--frozen` installs from the lock without checking it matches pyproject.toml."""
    body = DOCKERFILE.read_text(encoding="utf-8")
    sync = [
        line for line in body.splitlines() if "uv sync" in line and not line.strip().startswith("#")
    ]
    assert sync, "the build stage no longer runs uv sync"
    for line in sync:
        words = shlex.split(line.removeprefix("RUN "))
        assert "--locked" in words, "uv sync must validate the lock"
        assert "--frozen" not in words, "--frozen does not validate the lock; --locked does"


#: The port `stacks/aws/main.tf` sets as AWS_LWA_PORT for every app, with no PORT alongside it.
LWA_FORWARD_PORT = "3000"

#: The pinned adapter image 30-apps-template uses. Same version on purpose.
ADAPTER = "public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1"


def _env() -> dict[str, str]:
    """The runner stage's ENV assignments, as a dict. Only `KEY=value` words are read."""
    body = DOCKERFILE.read_text(encoding="utf-8")
    runner = body[body.index("AS runner") :]
    found: dict[str, str] = {}
    for line in runner.splitlines():
        stripped = line.strip()
        if not stripped.startswith("ENV "):
            continue
        for word in shlex.split(stripped.removeprefix("ENV ")):
            key, sep, value = word.partition("=")
            if sep:
                found[key] = value
    return found


def test_the_image_sets_the_port_the_lambda_adapter_forwards_to() -> None:
    """The deploy stack sets AWS_LWA_PORT=3000 and no PORT, so the image must supply it.

    Without this the adapter forwards to 3000, `wb serve` binds its own default of 8080,
    and the function answers nothing it is asked.
    """
    assert _env().get("PORT") == LWA_FORWARD_PORT


def test_the_image_carries_the_lambda_web_adapter() -> None:
    """A package_type="Image" Lambda cannot initialise without it. Issue #29."""
    body = DOCKERFILE.read_text(encoding="utf-8")
    copies = [
        line.strip()
        for line in body.splitlines()
        if line.strip().startswith("COPY ") and "lambda-adapter" in line
    ]
    assert len(copies) == 1, "exactly one adapter COPY is expected"
    assert f"--from={ADAPTER}" in copies[0], f"the adapter must come from {ADAPTER}"
    assert copies[0].endswith("/opt/extensions/lambda-adapter"), (
        "the adapter must land in /opt/extensions/, where Lambda runs extensions from"
    )


def test_the_build_proves_the_adapter_matches_the_target_architecture() -> None:
    """`COPY --from` an external image is the one step that could yield a wrong-arch binary.

    The deployed image is arm64 (`stacks/aws/main.tf`: architectures = ["arm64"]) while ci.yml's
    runtime check runs on amd64, so only a step inside the build itself covers the image that
    actually ships. Pinned here because deleting it would be silent.
    """
    # Comment lines are dropped first. Grepping the raw file would let the check be
    # COMMENTED OUT rather than deleted and still pass -- and the build would stay green
    # too, because a missing check breaks nothing, so this test is the only thing standing
    # between the check and quiet removal. Commenting a step out to get past a confusing
    # build failure is the realistic way it would go. Same idiom as
    # `test_the_build_validates_the_lock` above.
    live = "\n".join(
        line
        for line in DOCKERFILE.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("#")
    )
    assert "ARG TARGETARCH" in live, "the check needs the target platform"
    assert "e_machine" in live, "the architecture check is gone"
    # The two values the check compares against, so a half-deleted case statement fails.
    assert "want=62" in live and "want=183" in live


#: ELF `e_machine` values the build step compares against. 62 = x86-64, 183 = AArch64.
E_MACHINE = {"amd64": 62, "arm64": 183}


def test_the_architecture_check_rejects_a_wrong_arch_adapter(tmp_path: Path) -> None:
    """The step is **run**, against a fixture header, rather than grepped for.

    The test above proves the check is present; presence is not the invariant. Both of these
    survived it and the whole suite (issue #56):

        -    if [ "$got" != "$want" ]; then
        +    if false; then

        -    got=$(od -An -tu2 -j18 -N2 /opt/extensions/lambda-adapter | tr -d ' \\n'); \\
        +    got=$want; \\

    Neither CI job catches them either: `ci.yml`'s image job builds amd64, where a
    cross-arch adapter would not be noticed because the adapter it gets is amd64, and
    `publish.yml` builds arm64 with a correctly-architected one. So before this test the
    architecture check was the one invariant in the repo with no live guard anywhere, and
    its failure mode is the expensive one: a Lambda that fails init on every invoke (#29).
    """
    script = _run_block_containing("e_machine")
    # The extractor selects by a token, so a future Dockerfile that folded this step into a
    # larger `RUN` would hand this test somebody else's commands to execute as root. Fenced
    # here rather than in the helper, because it is this test that runs what comes back.
    assert script.startswith("set -eu"), "the architecture check is no longer its own RUN step"
    # Whole words, because a substring match is its own spurious failure: `"rm "` is inside
    # `"platform "`, so rewording the unsupported-platform message would have failed this
    # for no reason. A denylist is a smoke alarm rather than a seal -- the `set -eu` check
    # above is the real shape assertion -- so it names the commands a build step of this
    # kind would plausibly carry, not every way to touch a disk.
    for forbidden in ("apt-get", "apk", "pip", "useradd", "rm", "mv", "dd", "curl", "chmod"):
        assert not re.search(rf"\b{re.escape(forbidden)}\b", script), (
            f"the extracted step would run {forbidden!r}: it is no longer the arch check alone"
        )
    adapter = tmp_path / "lambda-adapter"
    adapter.write_bytes(_elf(E_MACHINE["amd64"]))
    scripted = script.replace("/opt/extensions/lambda-adapter", str(adapter))
    assert str(adapter) in scripted, "the step no longer names the adapter path"

    def run(target: str) -> subprocess.CompletedProcess[str]:
        # S603: running the build step is the test. The script comes from the committed
        # Dockerfile and the only interpolated value is a tmp_path.
        return subprocess.run(  # noqa: S603
            ["/bin/sh", "-c", scripted],
            check=False,
            env={"TARGETARCH": target, "PATH": os.environ.get("PATH", "")},
            capture_output=True,
            text=True,
        )

    # The matching case passes, so a check that refuses everything is not mistaken for one
    # that works.
    assert run("amd64").returncode == 0, "an amd64 adapter must satisfy an amd64 build"
    # The mismatch the step exists for: an amd64 binary in the arm64 image that deploys.
    mismatch = run("arm64")
    assert mismatch.returncode != 0, "a wrong-architecture adapter must fail the build"
    assert "e_machine" in mismatch.stderr
    # And a platform neither case names fails rather than skipping the check. The message is
    # asserted, not just the exit code: with the catch-all arm neutered to `*) ;;` the step
    # still exits non-zero, because `set -u` trips on the unset `want` -- so an exit code
    # alone would let the arm's own diagnostic be deleted undetected, which is the very
    # shape of defect this change exists to close.
    unsupported = run("riscv64")
    assert unsupported.returncode != 0
    assert "unsupported TARGETARCH" in unsupported.stderr


def test_the_architecture_fixture_is_the_shape_od_reads() -> None:
    """If `_elf` were wrong, the test above would pass for the wrong reason.

    `od -An -tu2 -j18 -N2` is what the step runs, so the fixture is checked against the real
    reader rather than against this file's own idea of the offset.
    """
    od = shutil.which("od")
    assert od is not None, "od is coreutils; the build step reads the header with it"
    for target, want in E_MACHINE.items():
        # S603: a fixed argument list, no shell, and an absolute interpreter path.
        probe = subprocess.run(  # noqa: S603
            [od, "-An", "-tu2", "-j18", "-N2", "/dev/stdin"],
            check=True,
            input=_elf(want),
            capture_output=True,
        )
        assert probe.stdout.decode().strip() == str(want), target


def test_the_adapter_is_copied_before_the_image_drops_privileges() -> None:
    """COPY after USER lands it unreadable-to-root-only paths and can lose the exec bit."""
    lines = [line.strip() for line in DOCKERFILE.read_text(encoding="utf-8").splitlines()]
    adapter = next(
        i for i, line in enumerate(lines) if "lambda-adapter" in line and line.startswith("COPY ")
    )
    user = next(i for i, line in enumerate(lines) if line.startswith("USER "))
    assert adapter < user


def test_the_documented_port_is_the_port_the_image_actually_serves() -> None:
    """EXPOSE is documentation, so the thing worth asserting is that it has not drifted."""
    assert _directive("EXPOSE") == _env().get("PORT")

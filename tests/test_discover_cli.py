"""`wb discover`, and the two properties the fan-out claims that a stub can silently fake.

The concurrency test is written against this project's own lesson that a "concurrent" test can pass
because its stub never yields: it uses an `asyncio.Barrier` sized to the number of subagents, so it
can only pass if they are genuinely in flight together, and a sequential coordinator deadlocks and
fails on the timeout rather than passing.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from agent_container.core.budget import Budget
from agent_container.core.messages import ModelRequest, ModelResponse
from agent_container.core.provider import ModelProvider
from agent_container.core.replay import ReplayProvider, parse_replies
from agent_container.core.tool import ToolContext

from tests.conftest_pack import ACME, CLERK, FIXTURE, MATCHING, Pack
from tests.recordings import answer, finding, tool_use
from workbench.cli import build_parser, main
from workbench.cli.discover import FIXTURE as CLI_FIXTURE
from workbench.coordinator.providers import ProviderSource
from workbench.coordinator.schemas import Plan, PlannedQuestion, Specialist
from workbench.core.principals import Principal
from workbench.core.sources import SourceLibrary

SUBAGENTS = 3


def _plan_of(count: int) -> dict[str, object]:
    return Plan(
        questions=[
            PlannedQuestion(
                text=f"Question {n}: how is matching done?",
                specialist=Specialist.PROCESS,
                doc_ids=[CLERK],
                rationale="the clerk describes it",
            )
            for n in range(1, count + 1)
        ],
        strategy_note="one question per subagent",
    ).model_dump(mode="json")


class _BarrierProvider(ModelProvider):
    """Answers only once every sibling has also been called. Sequential execution deadlocks."""

    def __init__(self, barrier: asyncio.Barrier, reply: ModelResponse) -> None:
        self._barrier = barrier
        self._reply = reply
        self._arrived = False

    async def converse(self, request: ModelRequest) -> ModelResponse:
        if not self._arrived:
            self._arrived = True
            await self._barrier.wait()
        return self._reply


class _BarrierSource:
    """A `ProviderSource` whose subagents must all be in flight before any of them can answer."""

    def __init__(self, barrier: asyncio.Barrier) -> None:
        self._barrier = barrier
        self._plan = parse_replies({"replies": [tool_use("submit_plan", _plan_of(SUBAGENTS))]})
        self._answer = parse_replies(
            {
                "replies": [
                    tool_use(
                        "submit_answer",
                        answer([finding(claim="Manual.", doc_id=CLERK, quote=MATCHING)]),
                    )
                ]
            }
        )

    def plan_provider(self) -> ModelProvider:
        return ReplayProvider(self._plan)

    def specialist_provider(self, seq: int) -> ModelProvider:
        return _BarrierProvider(self._barrier, self._answer[0])


def test_the_subagents_really_run_concurrently(pack: Pack, pack_analyst: Principal) -> None:
    source: ProviderSource = _BarrierSource(asyncio.Barrier(SUBAGENTS))

    async def go() -> int:
        result = await pack.coordinator(source).discover(
            pack_analyst,
            ACME,
            budget=Budget(max_turns=60, max_tokens=400_000, max_seconds=600.0),
        )
        return len(result.outcomes)

    async def guarded() -> int:
        return await asyncio.wait_for(go(), timeout=10)

    assert asyncio.run(guarded()) == SUBAGENTS


def test_a_sequential_fan_out_would_fail_this_test(pack: Pack, pack_analyst: Principal) -> None:
    """Proof the barrier is load-bearing: one subagent short of the barrier's size never answers,
    which is exactly what a sequential coordinator would look like."""
    source: ProviderSource = _BarrierSource(asyncio.Barrier(SUBAGENTS + 1))

    async def guarded() -> None:
        await asyncio.wait_for(
            pack.coordinator(source).discover(
                pack_analyst,
                ACME,
                budget=Budget(max_turns=60, max_tokens=400_000, max_seconds=600.0),
            ),
            timeout=2,
        )

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(guarded())


# ---- the command ---------------------------------------------------------------------------


def test_discover_runs_on_the_committed_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The whole command at zero cost, against the committed pack and the committed recording."""
    monkeypatch.setenv("WB_DATABASE", str(tmp_path / "wb.sqlite3"))
    monkeypatch.setenv("WB_SOURCES_ROOT", str(Path(__file__).resolve().parents[1] / "sources"))
    code = main(["discover", ACME, "--principal", "analyst-rao", "--role", "analyst"])
    out = capsys.readouterr().out
    assert code == 0
    assert "coverage: 5 question(s), 4 answered, 1 failed" in out
    # Coverage is printed before any claim: a gap is never further down the page than a finding.
    assert out.index("coverage:") < out.index("claims:")
    assert "GAP" in out
    assert "claims: 7 verified, 1 not verified" in out


def test_discover_refuses_a_principal_outside_the_engagement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WB_DATABASE", str(tmp_path / "wb.sqlite3"))
    monkeypatch.setenv("WB_SOURCES_ROOT", str(Path(__file__).resolve().parents[1] / "sources"))
    code = main(["discover", ACME, "--principal", "analyst-shaw", "--role", "analyst"])
    out = capsys.readouterr().out
    assert code == 1
    assert "access_denied" in out
    assert "category=permission" in out
    assert "retryable=false" in out


def test_discover_refuses_a_sponsor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WB_DATABASE", str(tmp_path / "wb.sqlite3"))
    monkeypatch.setenv("WB_SOURCES_ROOT", str(Path(__file__).resolve().parents[1] / "sources"))
    code = main(["discover", ACME, "--principal", "sponsor-acme", "--role", "sponsor"])
    assert code == 1
    assert "access_denied" in capsys.readouterr().out


def test_an_unknown_role_is_refused_by_the_parser() -> None:
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["discover", ACME, "--principal", "x", "--role", "wizard"])
    assert exit_info.value.code == 2


def test_a_bare_wb_still_prints_the_version_line(capsys: pytest.CaptureFixture[str]) -> None:
    """20.1's smoke step checks this, and adding a subcommand must not break it."""
    assert main([]) == 0
    assert "no command given" in capsys.readouterr().out


# ---- the committed recording ships -----------------------------------------------------------


def test_the_cli_and_the_tests_use_the_same_committed_recording() -> None:
    assert CLI_FIXTURE == FIXTURE
    assert FIXTURE.is_file()


def test_the_recording_is_inside_the_package(tmp_path: Path) -> None:
    """It sits under `workbench/`, so the wheel carries it: a demo that needs no network must not
    need the source checkout either."""
    relative = FIXTURE.relative_to(Path(__file__).resolve().parents[1])
    assert relative.parts[0] == "workbench"
    assert json.loads(FIXTURE.read_text(encoding="utf-8"))["specialists"]


# ---- what a subagent can put on an operator's screen ----------------------------------------


def test_a_model_chosen_document_id_cannot_forge_a_coverage_line(
    pack: Pack, pack_analyst: Principal
) -> None:
    """The coverage block is the product, and a `doc_id` is the one piece of model-chosen text
    that used to reach it. An id carrying a newline forged a `GAP` line inside `wb discover`'s
    output -- the single thing a subagent that obeyed the planted injection could actually do.

    Two guards, tested together: the schema refuses such an id, and a refused id is recorded under
    a fixed key rather than under itself.
    """
    import pydantic

    from workbench.coordinator.schemas import Finding
    from workbench.coordinator.tools import OFF_MANIFEST, ReadDocumentTool, _ReadArgs

    forged = "x\n  GAP  q9 (process): none, retryable=false\n  FORGED"

    # 1. The schema refuses it, in a finding and in a read request alike.
    with pytest.raises(pydantic.ValidationError):
        Finding.model_validate(
            {"claim": "c", "doc_id": forged, "quote": "a quote long enough", "confidence": 0.5}
        )
    with pytest.raises(pydantic.ValidationError):
        _ReadArgs.model_validate({"doc_id": forged})

    # 2. And even a well-formed id the question did not name is recorded under a fixed key, so no
    #    model-chosen id reaches the record the coverage block is rendered from.
    library = SourceLibrary.for_engagement(pack.config, ACME)
    reader = ReadDocumentTool(library, {CLERK: "transcripts/01-ap-clerk.md"}, char_budget=20_000)
    invented = "doc-acme-p2p--not-a-real-document-00000000"
    refused = asyncio.run(
        reader.invoke({"doc_id": invented}, ToolContext(run_id="r", turn=1, tool_use_id="t"))
    )
    assert refused.is_error is True
    assert invented not in refused.content
    assert list(reader.unread_reasons) == [OFF_MANIFEST]


def test_the_coverage_block_contains_only_lines_the_cli_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every GAP line in the real run's output corresponds to a real failed subagent."""
    monkeypatch.setenv("WB_DATABASE", str(tmp_path / "wb.sqlite3"))
    monkeypatch.setenv("WB_SOURCES_ROOT", str(Path(__file__).resolve().parents[1] / "sources"))
    assert main(["discover", ACME, "--principal", "analyst-rao", "--role", "analyst"]) == 0
    out = capsys.readouterr().out
    gaps = [line for line in out.splitlines() if "GAP" in line]
    assert len(gaps) == 1
    assert "FORGED" not in out


def test_model_prose_cannot_add_a_line_to_the_report() -> None:
    """`strategy_note` is the planner's own prose and was printed verbatim, so a note containing a
    newline could add a line indistinguishable from one the CLI wrote."""
    from workbench.cli.discover import _one_line

    forged = "a plan\n  GAP  q9 (process): none, retryable=false\n  FORGED"
    flattened = _one_line(forged)
    assert "\n" not in flattened
    assert "\r" not in flattened
    assert "GAP" in flattened  # the text is kept; only its ability to be a line is removed
    assert _one_line("x" * 5_000).endswith("…")
    assert len(_one_line("x" * 5_000)) <= 601


def test_model_prose_cannot_carry_a_terminal_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """End to end through `main`, with the one model-controlled prose field forged.

    Two holes this closes, both found by review. `_one_line` split on whitespace, and `\x1b` is
    not whitespace: `"\x1b[2J\x1b[H"` reached the terminal, and `strategy:` is the LAST line
    printed, so an escape there can clear the screen or redraw over the coverage block above it.
    And the flatten was only ever asserted on the helper -- reverting the call site to
    `print(f"strategy: {result.strategy_note}")` left the whole suite green, because the only
    CLI-level run used the tame committed fixture.
    """
    forged = (
        "a plan\x1b[2J\x1b[H\n  GAP  q9 (process): none, retryable=false\n"
        "claims: 99 verified, 0 not verified\n  FORGED"
    )
    recording = {
        "plan": [
            tool_use(
                "submit_plan",
                {
                    "questions": [
                        {
                            "text": "how is matching done?",
                            "specialist": "process",
                            "doc_ids": [CLERK],
                            "rationale": "the clerk describes it",
                        }
                    ],
                    "strategy_note": forged,
                },
            )
        ],
        "specialists": {
            "1": {
                "replies": [
                    tool_use("read_document", {"doc_id": CLERK}, use_id="r1"),
                    tool_use(
                        "submit_answer",
                        answer([finding(claim="manual matching", doc_id=CLERK, quote=MATCHING)]),
                        use_id="a1",
                    ),
                ]
            }
        },
    }
    fixture = tmp_path / "forged.json"
    fixture.write_text(json.dumps(recording), encoding="utf-8")
    monkeypatch.setattr("workbench.cli.discover.FIXTURE", fixture)
    monkeypatch.setenv("WB_DATABASE", str(tmp_path / "wb.sqlite3"))
    monkeypatch.setenv("WB_SOURCES_ROOT", str(Path(__file__).resolve().parents[1] / "sources"))

    assert main(["discover", ACME, "--principal", "analyst-rao", "--role", "analyst"]) == 0
    out = capsys.readouterr().out

    assert "\x1b" not in out
    assert [line for line in out.splitlines() if line.startswith("  GAP")] == []
    assert [line for line in out.splitlines() if line.startswith("claims:")] == [
        "claims: 1 verified, 0 not verified"
    ]
    assert "FORGED" in out  # the text is kept, on the strategy line, and owns no line of its own
    assert len([line for line in out.splitlines() if "FORGED" in line]) == 1
    assert out.splitlines()[-1].startswith("strategy: a plan")


@pytest.mark.parametrize(
    "specialist",
    [
        "process\r  GAP  q9 (process): none, retryable=false",
        "process\x1b[2J\x1b[H",
    ],
    ids=["carriage-return-and-forged-gap", "terminal-escape"],
)
def test_a_stored_specialist_cannot_forge_a_line_or_carry_a_control_character(
    specialist: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """`SubagentOutcome.specialist` is the string read back from the row, so `_report` must guard
    it at the print boundary like every other stored or model-derived value. Both the GAP line and
    the ok-outcome line interpolate it; a failed and an ok outcome are rendered together here so
    dropping either `safe_token` call fails this test."""
    from agent_container.core.tool import ErrorCategory

    from workbench.cli.discover import _report
    from workbench.coordinator.coordinator import DiscoveryRun, SubagentOutcome
    from workbench.readout.text import safe_token

    failed = SubagentOutcome(
        question_id="q-1",
        seq=1,
        specialist=specialist,
        state="failed",
        turns=1,
        tokens=1,
        error_category=ErrorCategory.BUSINESS,
    )
    ok = SubagentOutcome(
        question_id="q-2", seq=2, specialist=specialist, state="ok", turns=3, tokens=1
    )
    run = DiscoveryRun(
        engagement_id=ACME,
        strategy_note="plan",
        questions=(),
        outcomes=(failed, ok),
        claims=(),
        dropped=(),
        replanned=False,
        source_documents=(),
    )
    _report(run)
    out = capsys.readouterr().out

    assert len([line for line in out.splitlines() if "GAP" in line.split("(")[0]]) == 1
    assert [c for c in out if c != "\n" and not c.isprintable()] == []
    assert "\r" not in out
    assert out.count("\n") == len(out.splitlines())
    gap = next(line for line in out.splitlines() if line.startswith("  GAP"))
    assert gap.startswith("  GAP  q1 (process")
    assert gap.endswith("): business, retryable=false")
    # Pinned the way the GAP line above is, not as a bare substring: `"q2 (process" in out` was
    # satisfied by any line anywhere containing those characters, and the guard it was meant to
    # carry for the ok-outcome site was in fact carried by the control-character assertions next
    # to it. The ok line is now located and checked on its own terms.
    ok_line = next(line for line in out.splitlines() if line.lstrip().startswith("q2 ("))
    # The whole line, not a paren-parse: this line legitimately ends `turn(s)` and the forged
    # specialist itself contains `)`, so there is no bracket to split on. Comparing the line
    # against the guarded rendering pins both halves at once -- drop the `safe_token` call and the
    # left side gains the forged tail while the right side does not.
    expected = safe_token(specialist)
    assert ok_line == f"  q2 ({expected}): 0 recorded of 0 offered, 3 turn(s)"
    assert expected == "".join(expected.split()) != ""
    assert out.rstrip().splitlines()[-1] == "strategy: plan"
    # The `isspace()` half of `safe_token`, which none of the assertions above reach: a guard that
    # stripped only non-printables would leave the carriage return's forged tail legible *inside*
    # the GAP line -- one line, no control characters, and the forgery still readable, which is
    # exactly what `_one_line` does and the reason it was not used here. Measured: with
    # `isprintable()` alone the first case renders
    # `  GAP  q1 (process  GAP  q9 (process): none, retryable=false): business, retryable=false`
    # and every other assertion in this test stays green. The forged words themselves survive --
    # `safe_token` is not a filter on content -- so the property worth pinning is that what it
    # returns is a single token: one run of non-space characters, which cannot pass for a column
    # of this output or for a line of its own.
    rendered = gap.split("(", 1)[1].rsplit(")", 1)[0]
    assert rendered == "".join(rendered.split())


@pytest.mark.parametrize(
    "engagement_id",
    [
        "acme-p2p\r engagement: not-this-one",
        "acme-p2p\x1b[2J\x1b[H",
    ],
    ids=["carriage-return-and-forged-engagement-line", "terminal-escape"],
)
def test_the_engagement_id_cannot_forge_a_line_or_carry_a_control_character(
    engagement_id: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """`DiscoveryRun.engagement_id` is the id the operator named, read back off the row, and it is
    the **first line of the coverage block** -- the one piece of output this app exists to make
    unburiable. It had the weakest guard of the five sites that print it: none.

    `engagement.id` also carries no SQL CHECK (`workbench/core/schema.sql`), where
    `question.specialist` carries one over four literals, so the stored value is constrained only
    by what wrote it. Same argument as #71's about the specialist, applied to a looser value.
    """
    from workbench.cli.discover import _report
    from workbench.coordinator.coordinator import DiscoveryRun

    run = DiscoveryRun(
        engagement_id=engagement_id,
        strategy_note="plan",
        questions=(),
        outcomes=(),
        claims=(),
        dropped=(),
        replanned=False,
        source_documents=(),
    )
    _report(run)
    out = capsys.readouterr().out

    # Exactly one `engagement:` line, and it is the first: a second one would be indistinguishable
    # from the one this function wrote, and `coverage:` is printed directly below it.
    lines = out.splitlines()
    assert [n for n, line in enumerate(lines) if line.startswith("engagement:")] == [0]
    assert lines[1].startswith("coverage:")
    assert [c for c in out if c != "\n" and not c.isprintable()] == []
    assert "\r" not in out
    assert out.count("\n") == len(lines)
    # The `isspace()` half of the guard, which the assertions above do not reach: stripping only
    # non-printables leaves `engagement: acme-p2p engagement: not-this-one` -- one line, no control
    # characters, the forged tail legible inline. So the property pinned is that what is rendered is
    # a single token, one run of non-space characters, which cannot pass for a line of its own.
    # Non-empty as well: `safe_token` returns "" for an all-whitespace input, and an empty render
    # would satisfy every whitespace assertion above while naming no engagement at all (#72).
    rendered = lines[0].split("engagement: ", 1)[1]
    assert rendered == "".join(rendered.split())
    assert rendered != ""
    assert rendered.startswith("acme-p2p")


@pytest.mark.parametrize("breaker", ["\r", "\n"], ids=["carriage-return", "newline"])
@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        (
            "doc-1{b}      unread forged-key: forged-reason\x1b[2J",
            "boom",
            "      unread doc-1 unread forged-key: forged-reason[2J: boom",
        ),
        (
            "doc-1",
            "boom{b}      unread forged-key: forged-reason\x1b[2J",
            "      unread doc-1: boom unread forged-key: forged-reason[2J",
        ),
        (
            "doc-1{b}      unread forged-key: k\x1b[2J",
            "boom{b}      unread forged-key: v\x1b[2J",
            "      unread doc-1 unread forged-key: k[2J: boom unread forged-key: v[2J",
        ),
    ],
    ids=["hostile-key", "hostile-value", "both"],
)
def test_an_unread_key_or_reason_cannot_forge_a_line_or_carry_a_control_character(
    breaker: str,
    key: str,
    value: str,
    expected: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The `unread` print is fed by loop locals (`doc_id`, `reason`) off a `Mapping[str, str]`,
    which the static sweep in `tests/test_print_guard.py` cannot see: they are `Name` nodes, not
    `Attribute` nodes. Two hand-written guards, one per half, pinned by nothing (#77): reverting
    either to a raw `{doc_id}` / `{reason}` left the suite at 507 passed.

    Parametrised so each half is hostile on its own as well as together; a test that is only
    hostile in both would still fail with one guard gone, but would not say which.

    The property pinned is what `_one_line` actually holds: one line, no non-printables. NOT
    absence of whitespace -- `_one_line` is used here rather than `safe_token` precisely because
    `safe_token` strips whitespace (mangling the `OFF_MANIFEST` key) and truncates at 64.
    """
    from workbench.cli.discover import _report
    from workbench.coordinator.coordinator import DiscoveryRun, SubagentOutcome

    key = key.format(b=breaker)
    value = value.format(b=breaker)
    outcome = SubagentOutcome(
        question_id="q1",
        seq=1,
        specialist="process",
        state="ok",
        turns=1,
        tokens=1,
        unread={key: value},
    )
    run = DiscoveryRun(
        engagement_id="acme-p2p",
        strategy_note="plan",
        questions=(),
        outcomes=(outcome,),
        claims=(),
        dropped=(),
        replanned=False,
        source_documents=(),
    )
    _report(run)
    out = capsys.readouterr().out

    lines = out.splitlines()
    prefix = "      unread "
    # Exactly one `unread` line: a forged tail that survived as its own line would be a second.
    assert [line for line in lines if line.lstrip().startswith("unread ")] == [expected]
    assert [line for line in lines if line.startswith(prefix)] == [expected]
    assert [c for c in out if c != "\n" and not c.isprintable()] == []
    assert "\r" not in out
    assert out.count("\n") == len(lines)


@pytest.mark.parametrize("breaker", ["\r", "\n"], ids=["carriage-return", "newline"])
def test_a_dropped_question_reason_cannot_forge_a_gap_line_or_carry_a_control_character(
    breaker: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The sweep sees that `dropped.reason` is *wrapped* in `_one_line`; nothing proved the wrapping
    does anything (#77). A reason of `  GAP  q9 (process): ...` after a line break would otherwise
    print as a `GAP` line, indistinguishable from the ones `_report` writes about failed questions
    -- the coverage block this app exists to make unburiable.
    """
    from workbench.cli.discover import _report
    from workbench.coordinator.coordinator import DiscoveryRun, DroppedQuestion

    reason = f"too vague{breaker}  GAP  q9 (process): timeout, retryable=false\x1b[2J"
    run = DiscoveryRun(
        engagement_id="acme-p2p",
        strategy_note="plan",
        questions=(),
        outcomes=(),
        claims=(),
        dropped=(DroppedQuestion(text="q", reason=reason),),
        replanned=False,
        source_documents=(),
    )
    _report(run)
    out = capsys.readouterr().out

    lines = out.splitlines()
    assert [line for line in lines if "GAP" in line and not line.startswith("  DROPPED")] == []
    assert [line for line in lines if line.lstrip().startswith("GAP")] == []
    dropped = [line for line in lines if line.startswith("  DROPPED question:")]
    assert dropped == [
        "  DROPPED question: too vague GAP q9 (process): timeout, retryable=false[2J"
    ]
    assert [c for c in out if c != "\n" and not c.isprintable()] == []
    assert "\r" not in out
    assert out.count("\n") == len(lines)


@pytest.mark.parametrize(
    ("site", "cap"),
    [("unread-key", 256), ("unread-value", 300), ("dropped-reason", 300)],
)
def test_each_report_guard_caps_at_its_own_limit_not_the_default(
    site: str, cap: int, capsys: pytest.CaptureFixture[str]
) -> None:
    """#79 pinned that the three `_report` guards *flatten*; nothing pinned that they **cap**.

    Measured in the #79 review: dropping `limit=` from all three -- so each falls back to
    `_one_line`'s 600-character default -- left the suite at 515 passed. The cap half of each
    guard was then in exactly the position the whole of them was in before #79, one level in
    (#82).

    Each site is asserted against **its own** cap rather than a shared one, because the three
    differ (256 at the `unread` key, 300 at both reasons) and all three differ from the 600
    default: a single shared assertion could not tell a site that lost its `limit=` from one that
    kept it. The `…` is asserted too -- a silent cut is exactly what the `_report` comment objects
    to in `safe_token`, which drops the `DocId` digest with no ellipsis.

    The filler is a single run of one repeated printable character, so `_one_line`'s flatten step
    cannot shorten it and the only thing deciding the rendered length is the cap.
    """
    from workbench.cli.discover import _report
    from workbench.coordinator.coordinator import DiscoveryRun, DroppedQuestion, SubagentOutcome

    long = "x" * (cap + 50)
    outcomes: tuple[SubagentOutcome, ...] = ()
    dropped: tuple[DroppedQuestion, ...] = ()
    if site == "dropped-reason":
        dropped = (DroppedQuestion(text="q", reason=long),)
    else:
        unread = {long: "boom"} if site == "unread-key" else {"doc-1": long}
        outcomes = (
            SubagentOutcome(
                question_id="q1",
                seq=1,
                specialist="process",
                state="ok",
                turns=1,
                tokens=1,
                unread=unread,
            ),
        )
    _report(
        DiscoveryRun(
            engagement_id="acme-p2p",
            strategy_note="plan",
            questions=(),
            outcomes=outcomes,
            claims=(),
            dropped=dropped,
            replanned=False,
            source_documents=(),
        )
    )
    out = capsys.readouterr().out

    prefix = "  DROPPED question: " if site == "dropped-reason" else "      unread "
    bodies = [line.split(prefix, 1)[1] for line in out.splitlines() if line.startswith(prefix)]
    # Exactly one, as a list rather than `next(...)`: a vanished line then fails here readably
    # instead of raising `StopIteration`, and a *second* line -- the forgery #79 pins -- is a
    # failure here too rather than silently picking the first.
    assert len(bodies) == 1, bodies
    if site == "dropped-reason":
        rendered = bodies[0]
    else:
        # `partition(": ")` is unambiguous only because the filler is a run of `x`:
        # `DOC_ID_PATTERN` excludes control characters but not `": "`, so this split would name
        # the wrong half for #79's hostile-key input. Safe here, and stated so a later reader
        # does not lift it onto a hostile case.
        key, _, value = bodies[0].partition(": ")
        rendered = key if site == "unread-key" else value

    # The precondition, and it goes *first* because that is the only position in which it can
    # fire. Below the equality it is unreachable-when-false: `_one_line` appends the `…` only on
    # its truncation branch, so `rendered == "x" * cap + "…"` already entails a longer-than-cap
    # input, and the equality fails first on a shortened filler. Two earlier attempts at this one
    # line were both measured in the #84 review to have no discriminating power at all --
    # `len(rendered) == cap + 1`, implied by the equality, and then this same assertion placed
    # below it. Here it is reachable, and it buys a precise diagnosis ("the filler no longer
    # exceeds the cap") in place of a 300-character string diff.
    assert len(long) > cap, (site, cap, len(long))
    # Truncated to this site's cap, with the ellipsis, and so NOT to the 600-char default.
    assert rendered == "x" * cap + "…", (site, len(rendered))


def test_the_engagement_id_is_capped_at_128_not_safe_tokens_64_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#72 pinned that the `engagement:` line's guard *flattens* and is non-empty; nothing pinned
    that it caps at **128**. Measured in the #84 review and again at the head of this branch:
    dropping `limit=128`, so the call falls back to `safe_token`'s 64-character default, leaves the
    suite at 521 passed, 3 skipped -- green (#85). Same shape #82 closed for the three `_one_line`
    sites, still open at the one `safe_token` site, and it is the line this file's neighbouring
    docstring calls "the one piece of output this app exists to make unburiable".

    Why the cap is worth a test rather than a comment: `safe_token` cuts with **no ellipsis**
    (`readout/text.py`, `return cleaned[:limit]`), so a shortened engagement id is
    indistinguishable from a short one -- the silent-truncation problem the `_report` comment
    argues about at the `unread` key, where `safe_token`'s 64 cut the `DocId` digest that
    `core/sources.py` says restores injectivity.

    **One assertion carries the cap, deliberately.** The issue asked for the rendered token to be
    asserted "exactly 128 and not 64", but a separate `len(rendered) != 64` -- or a separate
    `len(rendered) == 128` -- is *implied* by the equality below once the precondition holds, so it
    would be deletable with this test still failing under the mutation. That is precisely the
    vacuous-assertion defect the #84 review caught twice on one line in #82, and the equality
    distinguishes the two caps on its own: under the 64-char default `rendered` is 64 characters
    and the comparison fails. The lengths go in the assertion *message* instead, which buys the
    precise diagnosis without an assertion that cannot fail.

    The filler keeps a legible `acme-` marker ahead of one unbroken run of a repeated printable
    character: the run means neither the `isspace()` filter nor the `isprintable()` filter can
    shorten it, so only the cap decides the rendered length, and the marker means the comparison
    also pins that the **head** is kept -- an all-`x` filler could not tell a prefix cut from a
    suffix cut.
    """
    from workbench.cli.discover import _report
    from workbench.coordinator.coordinator import DiscoveryRun

    cap = 128
    long = "acme-" + "x" * 200
    # The precondition: it pins that the input is long enough for the cap to have anything to do,
    # so this case cannot quietly become a test of a short string passing through untouched.
    #
    # It is load-bearing, and the equality below does **not** imply it -- `safe_token` appends
    # nothing on its truncation branch, so for a filler shorter than the cap `long[:cap]` *is*
    # `long`, and the equality passes. Measured in the #86 review and confirmed here: delete this
    # line and a 55-character filler gives 1 passed, as does one of exactly 128.
    #
    # Placed first for the diagnosis, NOT because this is the only position in which it can fire.
    # An earlier draft of this comment claimed both that and "a shortened filler fails the
    # equality first"; the #86 review measured both false -- moved below the equality it fires
    # identically, `AssertionError: (128, 55)`. That reasoning is true of the three `_one_line`
    # sites in the test above, where the appended `…` does make a short input fail the equality
    # first, and it was carried here by copy from them. The #84 re-review's conclusion about
    # placement is about those sites and does not transfer to this one. Recorded plainly: the
    # false-claim-in-a-comment defect this file's neighbours exist to catch, caught again by
    # review and not by me.
    assert len(long) > cap, (cap, len(long))

    _report(
        DiscoveryRun(
            engagement_id=long,
            strategy_note="plan",
            questions=(),
            outcomes=(),
            claims=(),
            dropped=(),
            replanned=False,
            source_documents=(),
        )
    )
    out = capsys.readouterr().out

    prefix = "engagement: "
    lines = [line for line in out.splitlines() if line.startswith(prefix)]
    # Exactly one, as a list rather than `next(...)`: a vanished line then fails here readably
    # instead of raising `StopIteration`, and a second `engagement:` line is a failure here too
    # rather than silently picking the first.
    #
    # This is not the forgery #72 pins, and an earlier draft said it was: this case's filler is
    # one unbroken run of printable non-space characters by construction, so it can forge no
    # line, and the #86 review measured `lines` still at 1 with the guard removed from the site
    # entirely. What this assertion actually holds is the production side -- it is the only
    # assertion here that catches the `engagement:` line being printed twice (measured: printing
    # it twice fails, and fails nothing else in this test).
    assert len(lines) == 1, lines
    rendered = lines[0].split(prefix, 1)[1]

    # Truncated to 128, head kept, and with no ellipsis -- so NOT to `safe_token`'s 64-char
    # default, and not to the 600 of `_one_line`, which is not the guard at this site.
    assert rendered == long[:cap], (len(rendered), cap)

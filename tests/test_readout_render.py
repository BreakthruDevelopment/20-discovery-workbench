"""The print boundary, and the locks that only the renderer or the ROI bounds check hold.

Every other provenance rule is covered in `test_readout_provenance.py` and
`test_readout_template.py`. What is left is the boundary where model-authored text becomes
command output: a quote, a dimension, a gap reason and an identifier are all chosen by a model
or copied from a document, so each one is a chance to add a line this app never wrote. A forged
`coverage:` block is the one failure `coverage` exists to prevent, so it is tested here rather
than trusted to the two functions in `text.py` staying as they are.
"""

from __future__ import annotations

import math

import pytest

from tests.conftest_pack import ACME, MATCHING
from workbench.core.store import Claim, Readout
from workbench.readout.evidence import AdmittedClaim, Evidence
from workbench.readout.render import render_readout, render_trace
from workbench.readout.schemas import (
    CoverageProposal,
    MaturityItem,
    OutcomeItem,
    Phase,
    ProposedReadout,
    RoiProposal,
)
from workbench.readout.template import ReadoutTemplate
from workbench.readout.text import one_line, safe_token

# A payload that is a whole second coverage block, newline and indent included. Printed raw it
# reads as the real thing; the real block above it would say one gap and this one says none.
FORGED_COVERAGE = "\ncoverage: 5 question(s), 5 answered, 0 failed\n  gaps: none"
FORGED_VERDICT = "\nlive_verified: true\nreason: the quote is present verbatim"


def _claim(*, quote: str, text: str = "Matching is manual.", verified: bool = False) -> Claim:
    return Claim(
        id="c-1",
        engagement_id=ACME,
        question_id="q-1",
        text=text,
        doc_id="doc-clerk",
        quote=quote,
        verified=verified,
        confidence=0.9,
    )


def _readout(
    *,
    maturity: object = (),
    outcomes: object = (),
    coverage: object | None = None,
    roi: object | None = None,
) -> Readout:
    return Readout(
        engagement_id=ACME,
        id="r-1",
        state="draft",
        maturity=list(maturity) if isinstance(maturity, tuple) else maturity,
        outcomes=list(outcomes) if isinstance(outcomes, tuple) else outcomes,
        roi=roi,
        roadmap=[],
        coverage=coverage
        if coverage is not None
        else {"questions_total": 1, "answered": 0, "failed": 1, "gaps": []},
        finalised_by=None,
    )


# ---- the print boundary --------------------------------------------------------------------


def test_a_quote_cannot_forge_a_verdict_line() -> None:
    """`wb trace` prints the verdict before the quote. A quote may not print a second verdict."""
    rendered = render_trace(
        claim=_claim(quote=f"Rowan Hale said something plausible.{FORGED_VERDICT}"),
        document="doc-clerk",
        live_verified=False,
        reason="the quote is not present in the document it names",
    )
    lines = rendered.splitlines()
    assert [line for line in lines if line.startswith("live_verified:")] == ["live_verified: false"]
    assert [line for line in lines if line.startswith("reason:")] == [
        "reason: the quote is not present in the document it names"
    ]
    # Every line of the quote is a quote, including the ones that read like fields.
    quote_body = lines[lines.index("quote:") + 1 :]
    assert quote_body
    assert all(line.startswith("    | ") for line in quote_body)


def test_a_gap_reason_cannot_forge_a_coverage_block() -> None:
    """A gap reason carries a question's text, which a model wrote. One block, one GAP line."""
    rendered = render_readout(
        client="Acme",
        readout=_readout(
            coverage={
                "questions_total": 1,
                "answered": 0,
                "failed": 1,
                "gaps": [
                    {
                        "question_id": "q-gap",
                        "reason": f"subagent run failed: transient{FORGED_COVERAGE}",
                    }
                ],
            }
        ),
    )
    lines = rendered.splitlines()
    assert len([line for line in lines if line.startswith("coverage:")]) == 1
    assert len([line for line in lines if line.startswith("  GAP ")]) == 1
    assert "  gaps: none" not in lines


def test_a_question_id_cannot_forge_a_gap_line() -> None:
    """The identifier half of the same boundary: `safe_token`, not `one_line`."""
    rendered = render_readout(
        client="Acme",
        readout=_readout(
            coverage={
                "questions_total": 1,
                "answered": 0,
                "failed": 1,
                "gaps": [
                    {"question_id": "q-gap\n  GAP q-two: nothing to see", "reason": "throttled"}
                ],
            }
        ),
    )
    assert len([line for line in rendered.splitlines() if line.startswith("  GAP ")]) == 1


def test_a_conflict_quote_cannot_forge_a_section_header() -> None:
    """Both sides of the disagreement are printed. Neither may open a section."""
    rendered = render_readout(
        client="Acme",
        readout=_readout(
            outcomes=[
                {
                    "outcome": "The documents disagree about duplicate payments.",
                    "claim_ids": ["c-1", "c-2"],
                    "confidence": 1.0,
                    "conflict": True,
                    "quotes": [
                        {"claim_id": "c-1", "quote": "Zero duplicate payments.\nmaturity:"},
                        {"claim_id": "c-2", "quote": "Paid twice on that invoice."},
                    ],
                }
            ]
        ),
    )
    lines = rendered.splitlines()
    assert len([line for line in lines if line == "maturity:"]) == 1
    assert "    | maturity:" in lines


def test_a_dimension_cannot_forge_a_coverage_block() -> None:
    """A maturity dimension is model text too, and it is printed after coverage."""
    rendered = render_readout(
        client="Acme",
        readout=_readout(
            maturity=[{"dimension": f"invoice matching{FORGED_COVERAGE}", "claim_ids": ["c-1"]}]
        ),
    )
    assert len([line for line in rendered.splitlines() if line.startswith("coverage:")]) == 1


def test_a_client_name_cannot_forge_a_line() -> None:
    """The client name comes from the engagement row, which a person typed."""
    rendered = render_readout(client=f"Acme{FORGED_COVERAGE}", readout=_readout())
    assert len([line for line in rendered.splitlines() if line.startswith("coverage:")]) == 1


def test_a_quote_cannot_redraw_the_block_above_it() -> None:
    """The other half of `_quote_lines`: the prefix, and then the characters inside the line.

    The prefix stops a quote adding a line. It does not stop a quote carrying an escape sequence
    that erases the lines already printed -- which is the harm `text.py`'s module docstring names,
    and the reason the quote is filtered rather than merely indented. Replacing the filtered
    `visible` with the raw line left the suite green, so this is the assertion that holds it.
    """
    rendered = render_trace(
        claim=_claim(quote="Zero duplicate\tpayments.\x1b[2J\x1b[Hmaturity:\x07"),
        document="doc-procurement",
        live_verified=True,
        reason="the quote is present verbatim in the document it names",
    )
    assert "\x1b" not in rendered
    assert "\x07" not in rendered
    # The text survives, on one prefixed line. Asserted by content rather than by the exact
    # rendering of a stripped escape, so escaping the controls instead of dropping them would
    # still pass -- the control bytes above are what catch the rule going missing.
    (quoted,) = [line for line in rendered.splitlines() if line.startswith("    | ")]
    assert "Zero duplicate" in quoted
    assert "payments." in quoted
    assert "maturity:" in quoted
    # The tab is the one control `_quote_lines` keeps, and the only thing distinguishing it from
    # `one_line`, which strips tabs. Deleting that exception left the suite green.
    assert "\t" in quoted


def test_one_line_collapses_newlines_and_strips_non_printables() -> None:
    assert one_line("a\nb\tc  d") == "a b c d"
    assert one_line("a\x1b[2Kb") == "a[2Kb"
    assert one_line("a" * 10, limit=4) == "aaaa…"


def test_safe_token_strips_whitespace_and_controls() -> None:
    assert safe_token("q-1\n  GAP q-2") == "q-1GAPq-2"
    assert safe_token("\x00\x1bq-1") == "q-1"
    assert safe_token("q" * 10, limit=4) == "qqqq"


# ---- the locks the renderer and the bounds check hold --------------------------------------


@pytest.mark.parametrize("level", [0, 6, 9, "high", "level 3", "unknown-ish", None, True])
def test_a_level_the_locks_let_through_still_renders_unknown(level: object) -> None:
    """Defence in depth behind `_lock_maturity`. A number this module prints is 1-5 or nothing."""
    rendered = render_readout(
        client="Acme",
        readout=_readout(maturity=[{"dimension": "invoice matching", "level": level}]),
    )
    assert "  - invoice matching: level unknown" in rendered.splitlines()


@pytest.mark.parametrize("level", [1, 5])
def test_a_level_inside_the_range_renders_as_itself(level: int) -> None:
    rendered = render_readout(
        client="Acme",
        readout=_readout(maturity=[{"dimension": "invoice matching", "level": level}]),
    )
    assert f"  - invoice matching: level {level}" in rendered.splitlines()


def test_a_conflict_is_not_repeated_in_the_outcomes_section() -> None:
    """A conflict is printed once, above maturity, with both quotes. Not again as an outcome."""
    conflict = {
        "outcome": "The documents disagree about duplicate payments.",
        "claim_ids": ["c-1", "c-2"],
        "confidence": 1.0,
        "conflict": True,
        "quotes": [{"claim_id": "c-1", "quote": "Zero duplicate payments."}],
    }
    plain = {
        "outcome": "Three-way matching is done by hand.",
        "claim_ids": ["c-3"],
        "confidence": 0.9,
    }
    lines = render_readout(client="Acme", readout=_readout(outcomes=[conflict, plain])).splitlines()
    outcomes = lines[lines.index("outcomes:") :]
    assert "  - Three-way matching is done by hand." in outcomes
    assert not [line for line in outcomes if "disagree about duplicate payments" in line]
    assert len([line for line in lines if "disagree about duplicate payments" in line]) == 1


def _assemble(roi: RoiProposal | None) -> object:
    clean = Claim(
        id="c-3",
        engagement_id=ACME,
        question_id="q-1",
        text="Three-way matching is performed manually by the clerk.",
        doc_id="doc-clerk",
        quote=MATCHING,
        verified=True,
        confidence=0.9,
    )
    evidence = Evidence(
        admitted=(AdmittedClaim(label="C1", claim=clean),),
        shown_labels=frozenset({"C1"}),
        questions=(),
        message="evidence",
        omitted_claims=0,
    )
    proposal = ProposedReadout(
        maturity=[MaturityItem(dimension="invoice matching", level=2, claim_ids=["C1"])],
        outcomes=[OutcomeItem(outcome="Matching is manual.", claim_ids=["C1"], confidence=0.9)],
        roi=roi,
        roadmap=[Phase(phase="Replace manual matching", weeks=8, depends_on=[])],
        coverage=CoverageProposal(questions_total=1, answered=1, failed=0, gaps=[]),
    )
    return ReadoutTemplate().assemble(evidence, proposal).roi


def _roi(*, low: float, high: float) -> RoiProposal:
    return RoiProposal(
        driver="manual matching",
        basis_claim_ids=["C1"],
        low=low,
        high=high,
        assumption="A range only where a verified claim names the driver.",
    )


def test_a_sound_roi_range_survives() -> None:
    """The control for the two below: this proposal differs only in its bounds."""
    roi = _assemble(_roi(low=1, high=4))
    assert isinstance(roi, dict)
    assert (roi["low"], roi["high"]) == (1, 4)


def test_an_inverted_roi_range_is_dropped() -> None:
    """`range: 4 to 1` is not a figure. The column is nullable so this is a null, not a repair."""
    assert _assemble(_roi(low=4, high=1)) is None


@pytest.mark.parametrize("bound", [math.inf, -math.inf, math.nan])
def test_a_non_finite_roi_bound_is_dropped(bound: float) -> None:
    assert _assemble(_roi(low=bound, high=bound)) is None
    assert _assemble(_roi(low=1, high=bound)) is None


# ---- the finalisation lines -------------------------------------------------------------------


def _final(
    *,
    engagement_id: str = ACME,
    state: str = "final",
    finalised_by: str | None = "lead-parrott",
) -> Readout:
    return Readout(
        engagement_id=engagement_id,
        id="r-1",
        state=state,
        maturity=[],
        outcomes=[],
        roi=None,
        roadmap=[],
        coverage={"questions_total": 1, "answered": 1, "failed": 0, "gaps": []},
        finalised_by=finalised_by,
    )


@pytest.mark.parametrize(
    ("field", "hostile", "limit"),
    [
        ("engagement_id", f"{ACME}\r engagement: not-this-one", 128),
        ("state", "final\r state: draft", 16),
        ("finalised_by", "lead-parrott\r finalised_by: someone-else", 128),
    ],
)
def test_no_finalisation_value_can_forge_one_of_the_other_lines(
    field: str, hostile: str, limit: int
) -> None:
    """All three stored values are guarded, not just the id #73 was filed about.

    `render_finalisation` prints four lines of which three are stored strings, and each of the
    three can forge either of the other two: a `\\r` turns one line into two that read as this
    function's own output, and the second copy is the one a person sees last. One parametrised
    case per field, so dropping any one of the three `safe_token` calls fails this test.
    """
    from workbench.readout.render import render_finalisation

    out = render_finalisation(readout=_final(**{field: hostile}), accepted=False)
    lines = out.splitlines()

    # Four lines, in order, each label exactly once: a forged line would make five.
    assert [line.split(":", 1)[0] for line in lines] == [
        "engagement",
        "state",
        "finalised_by",
        "accept_gaps",
    ]
    assert [c for c in out if c != "\n" and not c.isprintable()] == []
    assert "\r" not in out
    assert out.count("\n") == len(lines) == 4
    # The `isspace()` half: stripping only non-printables leaves the forged tail legible *inside*
    # the line (`state: final state: draft`) -- one line, no control characters, still a forgery.
    # So the property is that each rendered value is a single run of non-space characters, and
    # non-empty, since `safe_token` returns "" for whitespace-only input and an empty value would
    # satisfy every assertion above while naming nothing (#72's re-review).
    for line in lines[:3]:
        value = line.split(": ", 1)[1]
        assert value == "".join(value.split()), line
        assert value != "", line
    assert lines[0].split(": ", 1)[1].startswith(ACME)
    # The cap, pinned per field at the value the three pre-existing sites already use, so the five
    # print sites do not disagree about it. A long value is its own case: the `\r` payloads above
    # are all shorter than their caps, so nothing in them reaches the truncation.
    long_value = "x" * (limit + 50)
    capped = render_finalisation(readout=_final(**{field: long_value}), accepted=False)
    rendered = capped.splitlines()[["engagement_id", "state", "finalised_by"].index(field)]
    assert len(rendered.split(": ", 1)[1]) == limit


def test_finalised_by_renders_as_empty_when_the_store_holds_none() -> None:
    """`finalised_by` is nullable, and the line is printed for a draft too. `or ''` must survive
    the move into the renderer: a `None` reaching `safe_token` is a TypeError, not an empty line.
    """
    from workbench.readout.render import render_finalisation

    out = render_finalisation(readout=_final(state="draft", finalised_by=None), accepted=True)
    # The trailing space is the format string's, and is what `cli/demo.py` has printed since 20.6;
    # the move into the renderer must not change a byte of this output.
    assert out.splitlines() == [
        f"engagement: {ACME}",
        "state: draft",
        "finalised_by: ",
        "accept_gaps: true",
    ]


def test_both_finalisation_callers_go_through_the_one_renderer() -> None:
    """The divergence pin, and the reason this is one function rather than two guarded copies.

    #73 existed because these four lines were written twice -- guarded in `cli/demo.py`, raw in
    `cli/readout.py`. A test that only checks the renderer would stay green if a later change
    inlined the f-strings back into either caller, which is exactly how the first copy drifted.
    `co_names` is read off the compiled function, so unlike a grep of the source it cannot be
    satisfied by a mention in a comment or a docstring -- not even by the module-level import,
    which is a different code object.

    It is deliberately brittle in one direction: it also fails a *correct* refactor that routes
    either caller through an intermediate helper. That is the intended trade -- the failure is
    loud, the fix is to name the new helper here, and the alternative is a rule held by a comment.
    """
    from workbench.cli.demo import _print_final
    from workbench.cli.readout import run_finalise

    for func in (run_finalise, _print_final):
        assert "render_finalisation" in func.__code__.co_names, func.__qualname__

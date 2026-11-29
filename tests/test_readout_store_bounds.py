"""The store-to-evidence path at the cap, with the questions six `wb discover` runs leave behind.

`tests/test_readout_bounds.py` passes `QuestionView` and `AdmittedClaim` objects straight to
`build_message`, so the bound is proven for the evidence builder but not for the path that feeds
it: `store.questions` and `store.subagent_runs` have no `LIMIT`, and `question` is append-only
across runs. This file runs the real accessors (#42, finding 4).

Why it is worth the rows: before #41 the serialised `readout.coverage` grew with the question
count and crossed the store's 20,000-character section limit at roughly 64 questions, so
`store.save_readout` would have raised `InvalidInput` and `wb readout` would simply have stopped
working on an engagement that had been discovered often enough. A test at the cap is what turns
that into a red suite instead of an aside in a review.
"""

from __future__ import annotations

import json

from agent_container.core.loop import MAX_USER_MESSAGE_CHARS
from agent_container.core.tool import ErrorCategory

from tests.conftest import ACME, Fixture
from workbench.core.config import SYNTHESIS_INPUT_CAP
from workbench.core.principals import Principal
from workbench.core.store import MAX_SECTION_CHARS, NewQuestion
from workbench.readout.evidence import collect_evidence
from workbench.readout.schemas import MAX_GAPS
from workbench.readout.template import ReadoutTemplate

CAP = min(SYNTHESIS_INPUT_CAP, MAX_USER_MESSAGE_CHARS)
#: `MAX_QUESTIONS` per plan, and six plans: six `wb discover` runs on one engagement, which is
#: what it takes to pass `MAX_GAPS` through the real store.
RUNS = 6
PER_RUN = 6


def _discover_rounds(fixture: Fixture, principal: Principal, runs: int = RUNS) -> int:
    """`runs` plans' worth of questions, every run failed, through the store's own accessors."""
    refs = fixture.store.index_sources(principal, ACME, fixture.acme_library)
    doc_id = refs[0].doc_id
    total = 0
    for run in range(runs):
        questions = fixture.store.record_questions(
            principal,
            ACME,
            [
                NewQuestion(
                    # Long text on purpose: a short question would make the state blocks small
                    # enough to all fit, and the cap would never be reached.
                    text=f"run {run} question {index} " + "procure to pay detail " * 40,
                    specialist="process",
                    doc_ids=(doc_id,),
                    rationale="asked because the brief names it",
                )
                for index in range(PER_RUN)
            ],
        )
        for question in questions:
            fixture.store.record_subagent_run(
                principal,
                ACME,
                question_id=question.id,
                state="failed",
                turns=1,
                tokens=10,
                error_category=ErrorCategory.TRANSIENT,
                is_retryable=True,
            )
            total += 1
    return total


def test_six_discovery_runs_stay_inside_every_bound_the_store_enforces(
    fixture: Fixture, analyst: Principal
) -> None:
    total = _discover_rounds(fixture, analyst)
    assert total == RUNS * PER_RUN
    assert total > MAX_GAPS  # or the gap cap is never exercised

    evidence = collect_evidence(fixture.store, fixture.config, analyst, ACME)
    assert len(evidence.questions) == total
    # The message is bounded, and says what it left out rather than dropping it quietly.
    assert len(evidence.message) <= CAP
    listed = evidence.message.count("- seq=")
    assert 0 < listed < total
    assert f"[RUN STATES TRUNCATED: {total - listed} further question(s)" in evidence.message
    # Every state here is `failed`, so nothing else can have taken their room.
    assert evidence.message.count("state=failed") == listed

    locked = ReadoutTemplate()._lock_coverage({}, evidence)
    gaps = locked["gaps"]
    assert isinstance(gaps, list)
    assert len(gaps) == MAX_GAPS
    assert locked["gaps_omitted"] == total - MAX_GAPS
    assert locked["questions_total"] == total
    assert locked["failed"] == total

    # The regression #41 fixed: this is the call that raised `InvalidInput` once the serialised
    # coverage crossed the store's section limit as questions accumulated.
    saved = fixture.store.save_readout(
        analyst,
        ACME,
        maturity=[],
        outcomes=[],
        roadmap=[],
        coverage=locked,
    )
    assert saved.coverage == locked
    assert len(json.dumps(locked)) < MAX_SECTION_CHARS


def test_the_serialised_coverage_does_not_grow_with_the_question_count(
    fixture: Fixture, analyst: Principal
) -> None:
    """The bound #41 established, stated so that losing it is a failure (#44 review).

    `len(json.dumps(locked)) < MAX_SECTION_CHARS` alone cannot fail here: capped coverage
    serialises to about 10.8 kB against a 20,000-character limit and stays there, and even the
    *uncapped* shape is only ~12 kB at 36 questions -- it crosses the limit at roughly 60.
    Asserting a constant under a distant ceiling is the shape of a test that cannot fail.

    What actually has to hold is that the size does not depend on how many times an engagement
    has been discovered. Measured: 10,833 characters at 36 questions and 10,837 at 108, four
    apart. Remove the gap cap and the same two points are 12,177 and 67,283 -- which is what
    `wb readout` dying at roughly 60 questions looked like before #41.
    """
    first_total = _discover_rounds(fixture, analyst, RUNS)
    small_cov = _locked_coverage(fixture, analyst)
    small = len(json.dumps(small_cov))
    assert small_cov["questions_total"] == first_total

    third_total = first_total + _discover_rounds(fixture, analyst, RUNS * 2)
    assert third_total == 3 * first_total
    large_cov = _locked_coverage(fixture, analyst)
    large = len(json.dumps(large_cov))
    # Every question came back: without this the test is blind to a `LIMIT` on `store.questions`
    # at or above 36, which the first test in this file only catches below its own count.
    assert large_cov["questions_total"] == third_total
    assert large_cov["failed"] == third_total

    # Flat, not merely "under the ceiling": three times the questions, the same bytes.
    assert abs(large - small) < 64, (small, large)
    assert large < MAX_SECTION_CHARS
    # And the same gaps: the cap keeps the first ranked 32, so the bytes staying flat is not a
    # coincidence of two different sets of gaps happening to serialise to a similar length.
    assert large_cov["gaps"] == small_cov["gaps"]

    # And the store still takes it, which is the call that raised before #41.
    fixture.store.save_readout(
        analyst,
        ACME,
        maturity=[],
        outcomes=[],
        roadmap=[],
        coverage=_locked_coverage(fixture, analyst),
    )


def _locked_coverage(fixture: Fixture, principal: Principal) -> dict[str, object]:
    evidence = collect_evidence(fixture.store, fixture.config, principal, ACME)
    return ReadoutTemplate()._lock_coverage({}, evidence)

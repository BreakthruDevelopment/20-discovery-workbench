"""The synthesis input is bounded in both its unbounded quantities, and says what it left out.

`question` is append-only across `wb discover` runs, so an engagement that has been discovered
repeatedly accumulates questions. Each question adds a run state to the message and a gap to the
recomputed coverage. Neither may grow without bound, and run states may not crowd claims out of
the message.
"""

from __future__ import annotations

from dataclasses import replace

from agent_container.core.loop import MAX_USER_MESSAGE_CHARS

from workbench.core.config import SYNTHESIS_INPUT_CAP
from workbench.core.store import Claim
from workbench.readout.evidence import (
    _NOTE_ROOM,
    _STATES_NOTE_ROOM,
    AdmittedClaim,
    Evidence,
    QuestionView,
    build_message,
    coverage_document,
)
from workbench.readout.render import _coverage_lines
from workbench.readout.schemas import MAX_GAPS
from workbench.readout.template import ReadoutTemplate

CAP = min(SYNTHESIS_INPUT_CAP, MAX_USER_MESSAGE_CHARS)


def _question(
    seq: int, state: str | None = "ok", *, claims: int = 1, text: str | None = None
) -> QuestionView:
    return QuestionView(
        question_id=f"q{seq}",
        seq=seq,
        text=(f"question {seq} " + "word " * 80) if text is None else text,
        state=state,
        verified_claims=claims,
        error_category="throttled" if state == "failed" else None,
        is_retryable=state == "failed",
    )


def _admitted(count: int) -> tuple[AdmittedClaim, ...]:
    return tuple(
        AdmittedClaim(
            label=f"C{index}",
            claim=Claim(
                id=f"id-{index}",
                engagement_id="acme",
                question_id="q1",
                text=f"claim {index}",
                doc_id="doc",
                quote="a quote",
                verified=True,
                confidence=0.9,
            ),
        )
        for index in range(1, count + 1)
    )


def test_many_questions_do_not_crowd_the_claims_out_and_the_message_says_so() -> None:
    questions = tuple(_question(seq) for seq in range(1, 61))
    message, shown, omitted = build_message(questions, _admitted(5), cap=CAP)
    assert len(message) <= CAP
    # The claims are listed, not squeezed out by sixty run states.
    assert shown == frozenset({"C1", "C2", "C3", "C4", "C5"})
    assert omitted == 0
    assert "id=C1 " in message
    # The states that were left out are named, with a count, and not described as succeeded.
    left_out = 60 - message.count("- seq=")
    assert left_out > 0
    assert f"[RUN STATES TRUNCATED: {left_out} further question(s)" in message
    assert "not a statement that they succeeded" in message


def test_a_failed_run_is_kept_when_states_overflow_their_share() -> None:
    questions = [*(_question(seq) for seq in range(1, 61)), _question(61, "failed")]
    message, _shown, _omitted = build_message(questions, _admitted(2), cap=CAP)
    assert "seq=61 state=failed error=throttled retryable=true" in message
    assert "seq=60 state=ok" not in message


def test_states_that_fit_are_all_listed_with_no_truncation_line() -> None:
    questions = tuple(_question(seq) for seq in range(1, 6))
    message, _shown, _omitted = build_message(questions, _admitted(2), cap=CAP)
    assert message.count("- seq=") == 5
    assert "RUN STATES TRUNCATED" not in message


def test_the_recomputed_gap_list_is_capped_and_the_overflow_is_counted() -> None:
    questions = tuple(_question(seq, None, claims=0) for seq in range(1, 101))
    document = coverage_document(questions)
    gaps = document["gaps"]
    assert isinstance(gaps, list)
    assert len(gaps) == MAX_GAPS
    assert document["gaps_omitted"] == 100 - MAX_GAPS


def test_a_failed_run_outranks_the_other_kinds_when_the_gap_list_is_full() -> None:
    questions = [
        *(_question(seq, "ok", claims=0) for seq in range(1, 41)),
        _question(41, "failed", claims=0),
    ]
    document = coverage_document(questions)
    gaps = document["gaps"]
    assert isinstance(gaps, list)
    assert gaps[0]["question_id"] == "q41"
    assert document["gaps_omitted"] == 41 - MAX_GAPS


def test_the_lock_and_the_render_carry_the_overflow() -> None:
    questions = tuple(_question(seq, None, claims=0) for seq in range(1, 51))
    evidence = Evidence(
        admitted=(),
        shown_labels=frozenset(),
        questions=questions,
        message="evidence",
        omitted_claims=0,
    )
    locked = ReadoutTemplate()._lock_coverage({}, evidence)
    gaps = locked["gaps"]
    assert isinstance(gaps, list)
    assert len(gaps) == MAX_GAPS
    assert locked["gaps_omitted"] == 50 - MAX_GAPS
    lines = _coverage_lines(locked)
    assert f"  {50 - MAX_GAPS} further gap(s) not listed here" in lines
    assert sum(1 for line in lines if line.startswith("  GAP ")) == MAX_GAPS


def test_a_list_within_the_cap_says_nothing_was_left_out() -> None:
    document = coverage_document((_question(1, None, claims=0),))
    assert document["gaps_omitted"] == 0
    assert not any("further gap" in line for line in _coverage_lines(document))


def test_a_small_ok_state_never_takes_room_a_failed_state_was_refused() -> None:
    """The finding this file's ordering exists to prevent (#42, finding 1).

    Nine failed runs with long question text and ten `ok` runs with short text. The failed
    blocks are ~460 characters and do not all fit; the `ok` blocks are ~60 and would. Before
    the fix, the loop skipped the failed block that did not fit and kept going, so **two `ok`
    runs were listed while a failed run sat behind a count** -- the inverse of "a failed run is
    the thing synthesis must not lose".
    """
    failed = [_question(seq, "failed") for seq in range(1, 10)]
    short = [_question(seq, "ok", text=f"short {seq}") for seq in range(10, 20)]
    questions = [*failed, *short]
    message, _shown, _omitted = build_message(questions, _admitted(2), cap=CAP)

    listed_failed = message.count("state=failed")
    # The room is genuinely too small for all nine, or this test proves nothing.
    assert 0 < listed_failed < 9
    # And not one `ok` run was listed in the room the ninth failure could not use.
    assert "state=ok" not in message
    left_out = len(questions) - message.count("- seq=")
    assert left_out == 9 - listed_failed + len(short)
    assert f"[RUN STATES TRUNCATED: {left_out} further question(s)" in message
    assert "not a statement that they succeeded" in message


def test_the_truncation_note_has_room_reserved_and_is_never_itself_cut() -> None:
    """`_STATES_NOTE_ROOM` is what keeps the note inside the cap. At 0 the note is the thing
    the cap cuts, so the message would truncate states without saying it had (#42, finding 2).
    """
    assert _STATES_NOTE_ROOM >= 160
    questions = tuple(_question(seq) for seq in range(1, 61))
    message, _shown, _omitted = build_message(questions, _admitted(40), cap=CAP)
    assert len(message) <= CAP
    note = f"[RUN STATES TRUNCATED: {60 - message.count('- seq=')} further question(s)"
    assert note in message
    # The whole sentence survives, not a prefix of it: the states note, the claims note and
    # the final newline all have to fit after the last block that was admitted.
    assert "this is not a statement that they succeeded.]\n" in message
    assert message.endswith("\n")


def test_listed_states_keep_question_order_even_when_failed_runs_come_last() -> None:
    """`sorted(chosen)` in `build_message` is what makes the listing read in question order
    while the *choosing* is failed-first. Without it the blocks come out in packing order,
    so a reader cannot line the states up against the gaps (#42, finding 2).
    """
    questions = [
        _question(1, "ok", text="first"),
        _question(2, "failed", text="second"),
        _question(3, "ok", text="third"),
        _question(4, "failed", text="fourth"),
    ]
    message, _shown, _omitted = build_message(questions, _admitted(1), cap=CAP)
    assert message.count("- seq=") == 4
    seqs = [int(part[0]) for part in message.split("- seq=")[1:]]
    assert seqs == [1, 2, 3, 4]


def test_no_questions_at_all_says_none_recorded() -> None:
    """The `- none recorded` arm. Without it the RUN STATES section is empty, which reads as
    "no runs failed" rather than "nothing has been discovered yet" (#42, finding 2)."""
    message, shown, omitted = build_message((), _admitted(1), cap=CAP)
    assert "RUN STATES:\n- none recorded\n" in message
    assert "RUN STATES TRUNCATED" not in message
    # The claims section still works beside it.
    assert shown == frozenset({"C1"})
    assert omitted == 0


def test_a_gap_the_sanitiser_drops_is_still_counted_as_omitted() -> None:
    """`_lock_coverage` sanitises after the cap, so a dropped gap was missing from both the
    list and the count -- a readout reporting fewer gaps than were recorded (#42, finding 3).
    """
    questions = tuple(_question(seq, None, claims=0) for seq in range(1, 41))
    # A question id the sanitiser refuses (`safe_token` returns empty), which store-generated
    # ids never are -- hence the lock, not the store, is where this is held.
    broken = replace(questions[0], question_id="  ")
    questions = (broken, *questions[1:])
    evidence = Evidence(
        admitted=(),
        shown_labels=frozenset(),
        questions=questions,
        message="evidence",
        omitted_claims=0,
    )
    locked = ReadoutTemplate()._lock_coverage({}, evidence)
    gaps = locked["gaps"]
    assert isinstance(gaps, list)
    assert len(gaps) == MAX_GAPS - 1
    assert "" not in {gap["question_id"] for gap in gaps}
    # 40 recorded, 32 within the cap, one of those dropped by the sanitiser: 8 beyond the cap
    # plus the dropped one. Nothing is reported as covered that was not.
    assert locked["gaps_omitted"] == (40 - MAX_GAPS) + 1
    assert f"  {(40 - MAX_GAPS) + 1} further gap(s) not listed here" in _coverage_lines(locked)


def test_a_short_failed_state_still_fits_behind_a_long_one_that_did_not() -> None:
    """Inside one kind every block that fits is taken (#44 review).

    Stopping at the first refused failure would leave the tail of the room empty while
    further failures sit behind a count -- information lost for no promise kept, since two
    failed runs are equally important. Between kinds the rule is the opposite, and the test
    below is the one that holds it.
    """
    long_failed = [_question(seq, "failed") for seq in range(1, 10)]
    short_failed = [_question(50, "failed", text="the short one")]
    message, _shown, _omitted = build_message([*long_failed, *short_failed], _admitted(2), cap=CAP)
    listed = message.count("state=failed")
    # A long block was refused, or this test is not about the case it names.
    assert listed < 10
    assert "the short one" in message
    # The short block is extra, not a replacement: the long ones that fit are all still there.
    assert listed == message.count("text: question ") + 1


def test_a_question_with_no_run_never_takes_room_a_failed_run_was_refused() -> None:
    """`None` ranks below `failed` in `coverage_document`, so it ranks below it here too.

    Before the three-group split, `state=None` shared the non-`ok` group with `failed`: eight
    long no-run questions ahead of a long failure and ten short ones listed the eight no-run
    questions and **no failure at all** (#44 review).
    """
    questions = [
        *(_question(seq, None) for seq in range(1, 9)),
        _question(20, "failed"),
        *(_question(seq, "failed", text=f"short {seq}") for seq in range(21, 31)),
        # Short `ok` blocks, which would fit in the leftover if the kinds were not ranked: this
        # is what makes the last assertion able to fail, and it pins the second boundary (a no-run
        # question outranks an `ok` one) as well as the first.
        *(_question(seq, "ok", text=f"fine {seq}") for seq in range(31, 41)),
    ]
    message, _shown, _omitted = build_message(questions, _admitted(2), cap=CAP)
    # Every failure is listed -- they are what the room is for.
    assert message.count("state=failed") == 11
    # And the no-run questions take only what is left.
    assert 0 < message.count("state=missing") < 8
    assert "state=ok" not in message
    assert "fine 31" not in message


def test_the_claims_truncation_note_has_room_reserved_and_is_never_cut() -> None:
    """`_NOTE_ROOM` on the claims side, the sibling of `_STATES_NOTE_ROOM` (#44 review).

    **Many small claims, not a few large ones.** The shape decides whether this test can fail
    at all: with 40 claims of 300-character text and quote the message lands at 7,285 against
    the 8,000 cap and the note is complete whether the reservation is 200 or 0, so the earlier
    version of this test was pinned only by its own `assert _NOTE_ROOM >= 200` -- a constant
    asserting itself. Two hundred small claims fill the cap instead: 7,863 with the reservation,
    and with it at 0 the body reaches exactly 8,000 and `body[:limit]` cuts the note mid-word --
    `[CLAIMS TRUNCATED: 79 further verified clai` -- a message that truncated its claims and
    could not say so, which is the defect the states side already pinned.
    """
    assert _NOTE_ROOM >= 200
    claims = _admitted(200)
    message, shown, omitted = build_message((_question(1),), claims, cap=CAP)
    assert len(message) <= CAP
    # Deep enough into the cap that the note is the next thing that would be cut.
    assert len(message) > CAP - _NOTE_ROOM
    assert omitted > 0
    assert len(shown) == 200 - omitted
    # The whole sentence, not a prefix of it.
    assert f"[CLAIMS TRUNCATED: {omitted} further verified claim(s) are not listed here " in message
    assert "and must not be cited.]\n" in message
    assert message.endswith("\n")


def test_a_claim_the_cap_omitted_is_not_citable() -> None:
    """The module's provenance promise: a claim the cap left out cannot be cited (#44 review).

    `shown` is what `Evidence.resolve` trusts, so a label reaching it without reaching the
    message would let the model cite a claim it was never given.
    """
    claims = _admitted(40)
    message, shown, omitted = build_message((_question(1),), claims, cap=400)
    assert omitted > 0
    for item in claims:
        listed = f"id={item.label} " in message
        assert listed is (item.label in shown), item.label
    evidence = Evidence(
        admitted=claims,
        shown_labels=shown,
        questions=(),
        message=message,
        omitted_claims=omitted,
    )
    omitted_labels = [item.label for item in claims if item.label not in shown]
    assert omitted_labels
    for label in omitted_labels:
        assert evidence.resolve(label) is None


def test_no_claims_at_all_says_none() -> None:
    """The `- none` arm, sibling of `- none recorded`: an empty section reads as "no claims
    were verified", which is a different statement from "the cap dropped them"."""
    message, shown, omitted = build_message((_question(1),), (), cap=CAP)
    assert "VERIFIED CLAIMS:\n- none\n" in message
    assert "CLAIMS TRUNCATED" not in message
    assert shown == frozenset()
    assert omitted == 0


def test_a_state_the_store_cannot_write_is_ranked_with_the_unrun_questions() -> None:
    """`schema.sql` has a CHECK and `record_subagent_run` refuses anything but `ok`/`failed`, so
    this is unreachable through the store -- but `QuestionView.state` is `str | None`, and the
    choice of group for a third value is a decision, not an accident. It belongs where
    `coverage_document`'s own `else` branch puts it: with the no-run questions, above `ok`, so an
    unexpected state is not the first thing dropped and is never silently left out of the kinds.
    """
    # Last in question order and behind more `ok` runs than the room holds, which is what makes
    # this discriminating: grouped with the `ok` runs it is simply never reached.
    questions = [
        *(_question(seq, "ok") for seq in range(1, 20)),
        _question(99, "interrupted"),
    ]
    message, _shown, _omitted = build_message(questions, _admitted(2), cap=CAP)
    listed = message.count("- seq=")
    assert listed < 20  # the room is genuinely too small for all of them
    assert "state=interrupted" in message
    # Listed ahead of the `ok` runs, so it cannot be crowded out by them.
    assert message.count("state=ok") == listed - 1


def test_a_failed_run_outranks_an_unrun_question_in_the_gap_list() -> None:
    """The rank `_choose_states` now takes as normative: `failed` is 0 and a question with no
    run is 1, so a full gap list keeps the failures. Only the zero-claim `ok` boundary was
    pinned before (#44 review)."""
    questions = [
        *(_question(seq, None, claims=0) for seq in range(1, MAX_GAPS + 1)),
        _question(99, "failed", claims=0),
    ]
    document = coverage_document(questions)
    gaps = document["gaps"]
    assert isinstance(gaps, list)
    assert len(gaps) == MAX_GAPS
    assert gaps[0]["question_id"] == "q99"
    assert gaps[0]["reason"].startswith("subagent run failed")
    assert document["gaps_omitted"] == 1

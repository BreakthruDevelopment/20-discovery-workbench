"""The store's own rules: the owner filter inside every query, and `verified` set only in code."""

from __future__ import annotations

import sqlite3

import pytest
from agent_container.core.tool import ErrorCategory

from tests.conftest import ACME, ACME_QUOTE, NORTHWIND, Fixture
from workbench.core.errors import (
    AccessDenied,
    CoverageGapsPresent,
    InvalidInput,
    NotFound,
    SourceUnreadable,
)
from workbench.core.principals import Principal, Role
from workbench.core.sources import MIN_QUOTE_CHARS, SourceRef
from workbench.core.store import NewClaim, NewQuestion, Store

CLERK = "interviews/ap-clerk.md"

#: The clerk file's second sentence, so a question can carry two distinct verified claims.
CLERK_SECOND = "There is no exception queue, so a mismatch sits in a shared mailbox."


def _index_refs(
    fixture: Fixture, principal: Principal, engagement_id: str
) -> tuple[SourceRef, ...]:
    return fixture.store.index_sources(principal, engagement_id, fixture.library(engagement_id))


def _index(fixture: Fixture, principal: Principal, engagement_id: str) -> dict[str, str]:
    return {ref.path: ref.doc_id for ref in _index_refs(fixture, principal, engagement_id)}


def _one_question(fixture: Fixture, analyst: Principal, doc_id: str) -> str:
    (question,) = fixture.store.record_questions(
        analyst,
        ACME,
        [NewQuestion("How is three-way matching done?", "process", [doc_id], "planted fact 1")],
    )
    return question.id


# ---- the schema and the seed --------------------------------------------------------------


def test_the_seed_is_idempotent_and_deterministic(fixture: Fixture, analyst: Principal) -> None:
    fixture.store.seed()
    fixture.store.seed()
    assert fixture.store.engagement(analyst, ACME).brief.startswith("We spend too much")


def test_the_seed_holds_two_engagements_with_disjoint_principals(
    analyst: Principal, other_analyst: Principal
) -> None:
    assert analyst.engagements.isdisjoint(other_analyst.engagements)


def test_every_table_in_the_data_model_exists(fixture: Fixture) -> None:
    """Wave 1 creates every table, so no later slice needs a schema change."""
    expected = {
        "engagement",
        "engagement_principal",
        "source_document",
        "question",
        "subagent_run",
        "claim",
        "readout",
        "finalisation",
    }
    rows = fixture.store._connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    assert expected <= {str(row["name"]) for row in rows}


def test_the_schema_refuses_a_specialist_outside_the_closed_set(fixture: Fixture) -> None:
    """Belt as well as braces: the accessor validates, and the database refuses too."""
    with pytest.raises(sqlite3.IntegrityError):
        fixture.store._connection.execute(
            "INSERT INTO question (id, engagement_id, seq, text, specialist, doc_ids, rationale) "
            "VALUES ('q', 'acme-p2p', 1, 't', 'vibes', '[]', 'r')"
        )


def test_the_schema_refuses_an_ok_run_that_claims_an_error(fixture: Fixture) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        fixture.store._connection.execute(
            "INSERT INTO subagent_run "
            "(id, question_id, state, error_category, is_retryable, turns, tokens) "
            "VALUES ('r', 'q', 'ok', 'transient', 1, 1, 1)"
        )


# ---- the source index -----------------------------------------------------------------------


def test_the_index_is_scoped_to_one_engagement(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    _index(fixture, analyst, ACME)
    _index(fixture, other_analyst, NORTHWIND)
    acme_paths = {ref.path for ref in fixture.store.source_documents(analyst, ACME)}
    northwind_paths = {ref.path for ref in fixture.store.source_documents(other_analyst, NORTHWIND)}
    assert acme_paths == {CLERK, "systems-inventory.csv"}
    assert northwind_paths == {"ar-notes.md"}


def test_reindexing_an_unchanged_tree_writes_the_same_rows(
    fixture: Fixture, analyst: Principal
) -> None:
    first = _index(fixture, analyst, ACME)
    assert _index(fixture, analyst, ACME) == first


def test_a_document_id_from_another_engagement_is_not_found(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """The re-check every model-returned `doc_id` goes through: the query filters on the owner."""
    _index(fixture, analyst, ACME)
    northwind = _index(fixture, other_analyst, NORTHWIND)
    with pytest.raises(NotFound):
        fixture.store.document_path(analyst, ACME, northwind["ar-notes.md"])


def test_a_document_path_resolves_for_its_own_engagement(
    fixture: Fixture, analyst: Principal
) -> None:
    index = _index(fixture, analyst, ACME)
    assert fixture.store.document_path(analyst, ACME, index[CLERK]) == CLERK


# ---- questions ------------------------------------------------------------------------------


def test_a_question_naming_another_engagements_document_is_refused(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    _index(fixture, analyst, ACME)
    northwind = _index(fixture, other_analyst, NORTHWIND)
    with pytest.raises(InvalidInput):
        fixture.store.record_questions(
            analyst,
            ACME,
            [
                NewQuestion(
                    "What does the other client do?",
                    "process",
                    [northwind["ar-notes.md"]],
                    "out of scope",
                )
            ],
        )
    assert fixture.store.questions(analyst, ACME) == ()


def test_questions_are_numbered_in_plan_order(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    recorded = fixture.store.record_questions(
        analyst,
        ACME,
        [
            NewQuestion("first", "process", [index[CLERK]], "r1"),
            NewQuestion("second", "systems", [index["systems-inventory.csv"]], "r2"),
        ],
    )
    assert [question.seq for question in recorded] == [1, 2]
    assert [question.seq for question in fixture.store.questions(analyst, ACME)] == [1, 2]


def test_a_question_with_no_document_is_refused(fixture: Fixture, analyst: Principal) -> None:
    _index(fixture, analyst, ACME)
    with pytest.raises(InvalidInput):
        fixture.store.record_questions(analyst, ACME, [NewQuestion("vague", "process", [], "none")])


def test_a_specialist_outside_the_closed_set_is_refused(
    fixture: Fixture, analyst: Principal
) -> None:
    index = _index(fixture, analyst, ACME)
    with pytest.raises(InvalidInput):
        fixture.store.record_questions(
            analyst, ACME, [NewQuestion("q", "vibes", [index[CLERK]], "r")]
        )


# ---- subagent runs --------------------------------------------------------------------------


def test_a_failed_run_is_recorded_with_its_category_and_retry_flag(
    fixture: Fixture, analyst: Principal
) -> None:
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    run = fixture.store.record_subagent_run(
        analyst,
        ACME,
        question_id=question_id,
        state="failed",
        turns=2,
        tokens=900,
        error_category=ErrorCategory.TRANSIENT,
        is_retryable=True,
    )
    assert run.state == "failed"
    assert run.error_category == "transient"
    assert run.is_retryable is True
    assert fixture.store.failed_run_question_ids(analyst, ACME) == (question_id,)


def test_a_retried_question_is_no_longer_a_gap(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    fixture.store.record_subagent_run(
        analyst,
        ACME,
        question_id=question_id,
        state="failed",
        turns=1,
        tokens=10,
        error_category=ErrorCategory.TRANSIENT,
        is_retryable=True,
    )
    fixture.store.record_subagent_run(
        analyst, ACME, question_id=question_id, state="ok", turns=3, tokens=400
    )
    assert fixture.store.failed_run_question_ids(analyst, ACME) == ()


def test_a_failed_run_with_no_category_is_refused(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_subagent_run(
            analyst, ACME, question_id=question_id, state="failed", turns=1, tokens=1
        )


def test_a_run_cannot_be_attached_to_another_engagements_question(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    northwind = _index(fixture, other_analyst, NORTHWIND)
    (their_question,) = fixture.store.record_questions(
        other_analyst,
        NORTHWIND,
        [NewQuestion("their question", "data", [northwind["ar-notes.md"]], "theirs")],
    )
    _index(fixture, analyst, ACME)
    with pytest.raises(InvalidInput):
        fixture.store.record_subagent_run(
            analyst, ACME, question_id=their_question.id, state="ok", turns=1, tokens=1
        )


# ---- claims and provenance ------------------------------------------------------------------


def test_a_verbatim_quote_is_recorded_verified(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    (claim,) = fixture.store.record_claims(
        analyst,
        ACME,
        [NewClaim(question_id, "Matching is manual.", index[CLERK], ACME_QUOTE, 0.9)],
        fixture.acme_library,
    )
    assert claim.verified is True
    assert fixture.store.claims(analyst, ACME, verified_only=True) == (claim,)


def test_a_fabricated_quote_is_recorded_unverified_and_excluded(
    fixture: Fixture, analyst: Principal
) -> None:
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    (claim,) = fixture.store.record_claims(
        analyst,
        ACME,
        [
            NewClaim(
                question_id,
                "Matching is automated.",
                index[CLERK],
                "Matching has been automated since 2019 across every supplier.",
                0.8,
            )
        ],
        fixture.acme_library,
    )
    assert claim.verified is False
    assert fixture.store.claims(analyst, ACME, verified_only=True) == ()
    # Still traceable, with its quote, so `wb trace` can show why it was excluded.
    assert fixture.store.claim(analyst, claim.id).verified is False


def test_a_claim_cannot_assert_its_own_verification(fixture: Fixture, analyst: Principal) -> None:
    """`NewClaim` carries no `verified` field at all: the store computes it from the document."""
    assert "verified" not in NewClaim.__dataclass_fields__


def test_a_quote_the_library_refuses_to_check_is_recorded_unverified(
    fixture: Fixture, analyst: Principal
) -> None:
    """`_quote_checks_out` folds `verify_quote`'s refusals into `False`, and that is the point.

    Every other unverified-claim test here uses a quote that is long enough and genuinely
    absent, so `verify_quote` **returns** `False` and the `except WorkbenchError` branch is
    never entered: mutating that branch to `return True` survived the whole suite (issue #56).
    A refusal is not a verification. The stored flag is this app's provenance evidence --
    `wb trace` prints it, `wb demo` counts it, and zero-claim gap detection reads it -- so a
    refusal recorded as `verified: true` is a corrupted record, not a cosmetic one.

    Three of `verify_quote`'s four refusals are reachable from a caller -- a quote under
    the floor, a document gone from disk, and a document that is no longer decodable -- and
    there is a test for each. The fourth is **not** reachable: a quote above
    `MAX_QUOTE_CHARS` meets `MAX_TEXT_CHARS`, which equals it, so `_text` refuses the claim
    outright before the library is asked.

    Both exception classes the branch folds are covered: this one raises `InvalidInput`, and
    the two file-level tests below raise `SourceUnreadable` -- including the missing file,
    because `_read_bytes` maps every `OSError` to it.
    """
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    # Under MIN_QUOTE_CHARS: the floor that stops a model provenancing anything by quoting
    # a stopword. `InvalidInput`, not `False`.
    (short,) = fixture.store.record_claims(
        analyst,
        ACME,
        [NewClaim(question_id, "Matching is manual.", index[CLERK], "by hand", 0.9)],
        fixture.acme_library,
    )
    assert len(short.quote) < MIN_QUOTE_CHARS
    assert short.verified is False
    assert fixture.store.claims(analyst, ACME, verified_only=True) == ()


def test_a_claim_whose_document_has_gone_from_disk_is_recorded_unverified(
    fixture: Fixture, analyst: Principal
) -> None:
    """The second route into the same branch: the index holds the row, the file does not.

    The quote here is verbatim in the fixture text, so this claim would be `verified: true`
    if the file were still readable -- which is what makes it the counter-example rather than
    a restatement of the fabricated-quote test.
    """
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    (fixture.config.engagement_sources_root(ACME) / CLERK).unlink()
    (claim,) = fixture.store.record_claims(
        analyst,
        ACME,
        [NewClaim(question_id, "Matching is manual.", index[CLERK], ACME_QUOTE, 0.9)],
        fixture.acme_library,
    )
    assert claim.verified is False
    assert fixture.store.claim(analyst, claim.id).verified is False


def test_a_claim_whose_document_no_longer_decodes_is_recorded_unverified(
    fixture: Fixture, analyst: Principal
) -> None:
    """The third reachable route: the file is there and readable, and is not UTF-8.

    The realistic one, because a pack regenerated with the wrong encoding leaves every row
    in place. Overwriting the file also removes the quote from it, so `verified is False`
    would hold even if `verify_quote` merely returned `False` -- the refusal is therefore
    asserted directly on the library as well, so this test is pinned to the branch it is
    about rather than to the absence of the text.
    """
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    (fixture.config.engagement_sources_root(ACME) / CLERK).write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(SourceUnreadable):
        fixture.acme_library.verify_quote(CLERK, ACME_QUOTE)
    (claim,) = fixture.store.record_claims(
        analyst,
        ACME,
        [NewClaim(question_id, "Matching is manual.", index[CLERK], ACME_QUOTE, 0.9)],
        fixture.acme_library,
    )
    assert claim.verified is False
    assert fixture.store.claim(analyst, claim.id).verified is False


def test_a_claim_naming_another_engagements_document_is_refused(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    index = _index(fixture, analyst, ACME)
    northwind = _index(fixture, other_analyst, NORTHWIND)
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_claims(
            analyst,
            ACME,
            [NewClaim(question_id, "theirs", northwind["ar-notes.md"], ACME_QUOTE, 0.5)],
            fixture.acme_library,
        )
    assert fixture.store.claims(analyst, ACME) == ()


def test_confidence_outside_zero_to_one_is_refused(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_claims(
            analyst,
            ACME,
            [NewClaim(question_id, "claim", index[CLERK], ACME_QUOTE, 1.5)],
            fixture.acme_library,
        )


def test_tracing_another_engagements_claim_is_refused(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    from tests.conftest import NORTHWIND_QUOTE

    northwind = _index(fixture, other_analyst, NORTHWIND)
    (their_question,) = fixture.store.record_questions(
        other_analyst,
        NORTHWIND,
        [NewQuestion("their question", "data", [northwind["ar-notes.md"]], "theirs")],
    )
    (their_claim,) = fixture.store.record_claims(
        other_analyst,
        NORTHWIND,
        [
            NewClaim(
                their_question.id,
                "Remittance is retyped.",
                northwind["ar-notes.md"],
                NORTHWIND_QUOTE,
                0.7,
            )
        ],
        fixture.northwind_library,
    )
    assert their_claim.verified is True
    with pytest.raises(AccessDenied):
        fixture.store.claim(analyst, their_claim.id)


def test_tracing_a_claim_that_exists_nowhere_is_not_found(
    fixture: Fixture, analyst: Principal
) -> None:
    with pytest.raises(NotFound):
        fixture.store.claim(analyst, "id-does-not-exist")


# ---- the readout ----------------------------------------------------------------------------


def test_a_draft_readout_is_seeded_with_zeroed_coverage(
    fixture: Fixture, analyst: Principal
) -> None:
    readout = fixture.store.readout(analyst, ACME)
    assert readout.state == "draft"
    assert readout.coverage == {"questions_total": 0, "answered": 0, "failed": 0, "gaps": []}
    assert readout.roi is None


def test_a_saved_readout_round_trips_and_roi_may_stay_null(
    fixture: Fixture, analyst: Principal
) -> None:
    """The ROI cut is a null in a nullable column, not a migration."""
    saved = fixture.store.save_readout(
        analyst,
        ACME,
        maturity=[{"dimension": "process", "level": "unknown", "claim_ids": []}],
        outcomes=[],
        roadmap=[{"phase": "discover", "weeks": 2, "depends_on": []}],
        coverage={"questions_total": 1, "answered": 0, "failed": 1, "gaps": [{"reason": "x"}]},
    )
    assert saved.roi is None
    assert fixture.store.readout(analyst, ACME).maturity == saved.maturity


# ---- regressions from the first review round --------------------------------------------------


def test_reindexing_after_a_claim_exists_does_not_raise(
    fixture: Fixture, analyst: Principal
) -> None:
    """`claim.doc_id` has a foreign key to `source_document`, so the first version's
    delete-and-reinsert raised a raw `sqlite3.IntegrityError` -- outside `errors.py` entirely --
    the moment a second `wb discover` ran after any claim existed."""
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    fixture.store.record_claims(
        analyst,
        ACME,
        [NewClaim(question_id, "Matching is manual.", index[CLERK], ACME_QUOTE, 0.9)],
        fixture.acme_library,
    )
    assert _index(fixture, analyst, ACME) == index


def test_reindexing_keeps_a_row_a_claim_still_cites(fixture: Fixture, analyst: Principal) -> None:
    """A document that leaves the tree while a claim cites it keeps its row, so `wb trace` can
    still resolve what the claim named; reading it then fails honestly instead."""
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    fixture.store.record_claims(
        analyst,
        ACME,
        [NewClaim(question_id, "Matching is manual.", index[CLERK], ACME_QUOTE, 0.9)],
        fixture.acme_library,
    )
    (fixture.config.engagement_sources_root(ACME) / CLERK).unlink()
    refs = fixture.store.index_sources(analyst, ACME, fixture.acme_library)
    assert CLERK not in {ref.path for ref in refs}
    # Still recorded, because a claim cites it.
    assert fixture.store.document_path(analyst, ACME, index[CLERK]) == CLERK


def test_reindexing_drops_a_row_nothing_cites(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    (fixture.config.engagement_sources_root(ACME) / CLERK).unlink()
    _index(fixture, analyst, ACME)
    with pytest.raises(NotFound):
        fixture.store.document_path(analyst, ACME, index[CLERK])


def test_reindexing_an_emptied_tree_does_not_raise(fixture: Fixture, analyst: Principal) -> None:
    """The empty case: `id NOT IN ()` is a syntax error in SQLite, so it has its own branch."""
    _index(fixture, analyst, ACME)
    root = fixture.config.engagement_sources_root(ACME)
    for path in sorted(root.rglob("*")):
        if path.is_file():
            path.unlink()
    assert fixture.store.index_sources(analyst, ACME, fixture.acme_library) == ()


def test_two_engagements_may_hold_the_same_filename(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """`source_document.id` is a database-wide primary key, so an id derived from the path alone
    collided the moment both engagements held a `systems-inventory.csv` -- which the spec's own
    pack filename makes likely."""
    northwind_root = fixture.config.engagement_sources_root(NORTHWIND)
    (northwind_root / "systems-inventory.csv").write_text(
        "system,owner,notes\nAS400,IT,remittance import\n", encoding="utf-8"
    )
    acme = _index(fixture, analyst, ACME)
    northwind = _index(fixture, other_analyst, NORTHWIND)
    assert acme["systems-inventory.csv"] != northwind["systems-inventory.csv"]
    assert len(fixture.store.source_documents(analyst, ACME)) == 2
    assert len(fixture.store.source_documents(other_analyst, NORTHWIND)) == 2


def test_the_wrong_library_cannot_index_an_engagement(fixture: Fixture, analyst: Principal) -> None:
    """The last piece of the owner filter that could have lived in a caller."""
    with pytest.raises(InvalidInput):
        fixture.store.index_sources(analyst, ACME, fixture.northwind_library)
    assert fixture.store.source_documents(analyst, ACME) == ()


def test_the_wrong_library_cannot_verify_a_claim(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_claims(
            analyst,
            ACME,
            [NewClaim(question_id, "t", index[CLERK], ACME_QUOTE, 0.5)],
            fixture.northwind_library,
        )


def test_a_claim_may_not_cite_a_document_its_question_did_not_name(
    fixture: Fixture, analyst: Principal
) -> None:
    """Scoped context passing is a boundary per subagent, not only per engagement: a finding
    citing a document its question never named did not come from what that subagent was shown."""
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_claims(
            analyst,
            ACME,
            [
                NewClaim(
                    question_id,
                    "from a document this question never named",
                    index["systems-inventory.csv"],
                    ACME_QUOTE,
                    0.5,
                )
            ],
            fixture.acme_library,
        )
    assert fixture.store.claims(analyst, ACME) == ()


def test_free_text_is_length_capped(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    with pytest.raises(InvalidInput):
        fixture.store.record_questions(
            analyst, ACME, [NewQuestion("q" * 5_000, "process", [index[CLERK]], "r")]
        )
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_claims(
            analyst,
            ACME,
            [NewClaim(question_id, "c" * 5_000, index[CLERK], ACME_QUOTE, 0.5)],
            fixture.acme_library,
        )


def test_a_nul_byte_in_free_text_is_refused(fixture: Fixture, analyst: Principal) -> None:
    """SQLite stores a NUL; Postgres cannot, and these fields feed 20.5's synthesis prompt."""
    index = _index(fixture, analyst, ACME)
    with pytest.raises(InvalidInput):
        fixture.store.record_questions(
            analyst, ACME, [NewQuestion("q\x00uestion", "process", [index[CLERK]], "r")]
        )
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_claims(
            analyst,
            ACME,
            [NewClaim(question_id, "cl\x00aim", index[CLERK], ACME_QUOTE, 0.5)],
            fixture.acme_library,
        )


def test_free_text_is_trimmed(fixture: Fixture, analyst: Principal) -> None:
    index = _index(fixture, analyst, ACME)
    (question,) = fixture.store.record_questions(
        analyst, ACME, [NewQuestion("  padded  ", "process", [index[CLERK]], "  why  ")]
    )
    assert (question.text, question.rationale) == ("padded", "why")


def test_the_recorded_index_reports_what_is_unreadable(
    fixture: Fixture, analyst: Principal
) -> None:
    """`source_documents` returned `readable=True` for every row, so `wb sources list` -- "the
    source index, with sizes and what is unreadable" -- would have called an undecodable document
    fine, and 20.6 would have had nothing to reveal it."""
    (fixture.config.engagement_sources_root(ACME) / "broken.txt").write_bytes(b"\xff\xfe nope")
    live = {ref.path: ref for ref in _index_refs(fixture, analyst, ACME)}
    assert live["broken.txt"].readable is False
    recorded = {ref.path: ref for ref in fixture.store.source_documents(analyst, ACME)}
    assert recorded["broken.txt"].readable is False
    assert recorded["broken.txt"].unread_reason == live["broken.txt"].unread_reason
    assert recorded[CLERK].readable is True
    assert recorded[CLERK].unread_reason is None


def test_a_readout_section_is_length_capped(fixture: Fixture, analyst: Principal) -> None:
    """`save_readout` was the one boundary with no bound at all."""
    with pytest.raises(InvalidInput):
        fixture.store.save_readout(
            analyst,
            ACME,
            maturity=["x" * 500_000],
            outcomes=[],
            roadmap=[],
            coverage={"gaps": []},
        )


def test_a_nul_byte_in_a_readout_section_is_refused(fixture: Fixture, analyst: Principal) -> None:
    with pytest.raises(InvalidInput):
        fixture.store.save_readout(
            analyst,
            ACME,
            maturity=[],
            outcomes=[],
            roadmap=[],
            coverage={"gaps": [{"reason": "pro\x00blem"}]},
        )


def test_a_library_whose_label_and_root_disagree_is_refused(
    fixture: Fixture, analyst: Principal
) -> None:
    """Checking the label alone let a library rooted at the other engagement's tree through, and
    it then verified a quote against that engagement's file."""
    from tests.conftest import NORTHWIND_QUOTE
    from workbench.core.sources import SourceLibrary

    mislabelled = SourceLibrary(
        fixture.config.engagement_sources_root(NORTHWIND),
        engagement_id=ACME,
        max_file_bytes=fixture.config.max_source_file_bytes,
        max_run_bytes=fixture.config.max_source_run_bytes,
    )
    assert mislabelled.verify_quote("ar-notes.md", NORTHWIND_QUOTE) is True
    with pytest.raises(InvalidInput):
        fixture.store.index_sources(analyst, ACME, mislabelled)
    index = _index(fixture, analyst, ACME)
    question_id = _one_question(fixture, analyst, index[CLERK])
    with pytest.raises(InvalidInput):
        fixture.store.record_claims(
            analyst,
            ACME,
            [NewClaim(question_id, "theirs", index[CLERK], NORTHWIND_QUOTE, 0.9)],
            mislabelled,
        )


def test_an_unserialisable_readout_section_is_refused(fixture: Fixture, analyst: Principal) -> None:
    """A `datetime` or a `Decimal` is the near miss 20.5 will make; a raw `TypeError` out of the
    store carries no error category and no field name."""
    from datetime import date

    with pytest.raises(InvalidInput) as refusal:
        fixture.store.save_readout(
            analyst,
            ACME,
            maturity=[],
            outcomes=[],
            roadmap=[{"phase": "discover", "starts": date(2026, 11, 21)}],
            coverage={"gaps": []},
        )
    assert "readout.roadmap" in str(refusal.value)


def test_a_database_from_another_schema_version_is_refused(fixture: Fixture) -> None:
    """Otherwise a stale scratch database fails one column at a time as
    `sqlite3.OperationalError`, outside `errors.py` and with no category."""
    from dataclasses import replace

    from workbench.core.errors import StoreCorrupt

    other = fixture.config.database_path.with_name("other.sqlite3")
    with Store.open(replace(fixture.config, database_path=other)) as store:
        store.build()
        store._connection.execute("PRAGMA user_version = 99")
    with pytest.raises(StoreCorrupt):
        Store.open(replace(fixture.config, database_path=other))


def test_the_schema_stamp_matches_the_constant(fixture: Fixture) -> None:
    from workbench.core.store import SCHEMA_VERSION

    stamped = fixture.store._connection.execute("PRAGMA user_version").fetchone()[0]
    assert int(stamped) == SCHEMA_VERSION


# ---- the owner filter inside the list queries ----------------------------------------------
#
# `assert_can` gates which engagement a principal may *name*, and that is covered above and in
# `test_access_rules.py`. These cover the other half: which rows come back once it is named.
#
# Every test below needs data in BOTH engagements, because that is what the suite lacked. With
# rows in one engagement only, `WHERE engagement_id = ?` and a query with no filter at all return
# the same tuple, so the assertion cannot tell them apart -- which is why neutering the filter in
# `claims`, `questions`, `subagent_runs` and `readout` left all 447 tests green (issue #53).

AR_NOTES = "ar-notes.md"


def _in_both_engagements(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> tuple[str, str]:
    """A question, a subagent run and two verified claims in each engagement.

    Returns the two question ids. The seed's assignments are disjoint, so `analyst` reaches only
    Acme and `other_analyst` only Northwind -- the rows exist, and neither principal may name the
    other's engagement.
    """
    from tests.conftest import NORTHWIND_QUOTE

    acme = _index(fixture, analyst, ACME)
    northwind = _index(fixture, other_analyst, NORTHWIND)
    (ours,) = fixture.store.record_questions(
        analyst,
        ACME,
        [NewQuestion("How is three-way matching done?", "process", [acme[CLERK]], "ours")],
    )
    (theirs,) = fixture.store.record_questions(
        other_analyst,
        NORTHWIND,
        [
            NewQuestion(
                "How does remittance advice arrive?", "data", [northwind[AR_NOTES]], "theirs"
            )
        ],
    )
    fixture.store.record_subagent_run(
        analyst, ACME, question_id=ours.id, state="ok", turns=1, tokens=10
    )
    fixture.store.record_subagent_run(
        other_analyst,
        NORTHWIND,
        question_id=theirs.id,
        state="failed",
        turns=2,
        tokens=20,
        error_category=ErrorCategory.TRANSIENT,
    )
    fixture.store.record_claims(
        analyst,
        ACME,
        [
            NewClaim(ours.id, "Matching is manual.", acme[CLERK], ACME_QUOTE, 0.9),
            NewClaim(ours.id, "Mismatches sit in a mailbox.", acme[CLERK], CLERK_SECOND, 0.6),
        ],
        fixture.acme_library,
    )
    fixture.store.record_claims(
        other_analyst,
        NORTHWIND,
        [
            NewClaim(
                theirs.id, "Remittance is retyped.", northwind[AR_NOTES], NORTHWIND_QUOTE, 0.9
            ),
            NewClaim(theirs.id, "It arrives as a PDF.", northwind[AR_NOTES], NORTHWIND_QUOTE, 0.5),
        ],
        fixture.northwind_library,
    )
    return ours.id, theirs.id


def test_claims_returns_only_the_named_engagements_rows(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """Both branches, both directions. Unfiltered, this is the leak that reaches synthesis:
    `collect_evidence` calls `claims(verified_only=True)` and the quotes go into the prompt."""
    ours, theirs = _in_both_engagements(fixture, analyst, other_analyst)

    for verified_only in (False, True):
        acme = fixture.store.claims(analyst, ACME, verified_only=verified_only)
        assert {claim.engagement_id for claim in acme} == {ACME}
        assert {claim.question_id for claim in acme} == {ours}
        # In plan order, which is what `ORDER BY rowid` promises. Two claims per engagement
        # make a reversed or dropped ORDER BY observable; with one each it is invisible.
        assert [claim.text for claim in acme] == [
            "Matching is manual.",
            "Mismatches sit in a mailbox.",
        ]

        northwind = fixture.store.claims(other_analyst, NORTHWIND, verified_only=verified_only)
        assert {claim.engagement_id for claim in northwind} == {NORTHWIND}
        assert {claim.question_id for claim in northwind} == {theirs}
        assert [claim.text for claim in northwind] == [
            "Remittance is retyped.",
            "It arrives as a PDF.",
        ]


def test_questions_returns_only_the_named_engagements_rows(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    ours, theirs = _in_both_engagements(fixture, analyst, other_analyst)

    acme = fixture.store.questions(analyst, ACME)
    assert {question.engagement_id for question in acme} == {ACME}
    assert [question.id for question in acme] == [ours]

    northwind = fixture.store.questions(other_analyst, NORTHWIND)
    assert {question.engagement_id for question in northwind} == {NORTHWIND}
    assert [question.id for question in northwind] == [theirs]


def test_subagent_runs_returns_only_the_named_engagements_rows(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """`subagent_runs` joins through `question` for its owner filter, so the leak would carry the
    other engagement's failure record into this engagement's coverage block."""
    ours, theirs = _in_both_engagements(fixture, analyst, other_analyst)

    acme = fixture.store.subagent_runs(analyst, ACME)
    assert [run.question_id for run in acme] == [ours]
    assert [run.state for run in acme] == ["ok"]

    northwind = fixture.store.subagent_runs(other_analyst, NORTHWIND)
    assert [run.question_id for run in northwind] == [theirs]
    assert [run.state for run in northwind] == ["failed"]


def test_a_library_rooted_here_but_labelled_for_the_other_engagement_is_refused(
    fixture: Fixture, analyst: Principal
) -> None:
    """The mirror of `test_a_library_whose_label_and_root_disagree_is_refused`.

    That test moves the *root* and leaves the label, which the resolved-root check catches. This
    one moves the *label* and leaves the root, which only the label check catches -- so without
    it, dropping `library.engagement_id != engagement_id` left the suite green (issue #53).
    Accepted, `document_id()` would namespace every id to the wrong engagement.
    """
    from workbench.core.sources import SourceLibrary

    mislabelled = SourceLibrary(
        fixture.config.engagement_sources_root(ACME),
        engagement_id=NORTHWIND,
        max_file_bytes=fixture.config.max_source_file_bytes,
        max_run_bytes=fixture.config.max_source_run_bytes,
    )
    with pytest.raises(InvalidInput) as refusal:
        fixture.store.index_sources(analyst, ACME, mislabelled)
    assert refusal.value.category.value == "validation"


# ---- the owner filter in the gap check and the finalisation record -------------------------
#
# The last of the class #57 and #59 closed. `_in_both_engagements` already records an `ok` run in
# Acme and a `failed` one in Northwind, which is exactly the shape these need: unfiltered, Acme
# inherits Northwind's failure (issue #60).


def test_failed_run_question_ids_names_only_the_named_engagements_questions(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """Acme's run succeeded and Northwind's failed, so an unfiltered query hands Acme a gap that
    belongs to another engagement -- and leaks that engagement's question id doing it."""
    _ours, theirs = _in_both_engagements(fixture, analyst, other_analyst)

    assert fixture.store.failed_run_question_ids(analyst, ACME) == ()
    assert fixture.store.failed_run_question_ids(other_analyst, NORTHWIND) == (theirs,)


def test_another_engagements_failed_run_does_not_block_finalising_this_one(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """`finalise`'s gap check runs `_failed_question_ids` inside its own transaction.

    Unfiltered it is not only a leak but a refusal that should never happen: a lead could not
    finalise clean work, and `--accept-gaps` would be the only way through, recording an
    acceptance of gaps that do not exist.
    """
    _in_both_engagements(fixture, analyst, other_analyst)
    lead = fixture.store.load_principal("lead-parrott", Role.LEAD)

    assert fixture.store.finalise(lead, ACME).state == "final"
    assert fixture.store.finalisation_accepted_gaps(lead, ACME) is False

    # And the converse still holds: Northwind's own failed run does block its own finalise.
    northwind_lead = fixture.store.load_principal("lead-okafor", Role.LEAD)
    with pytest.raises(CoverageGapsPresent):
        fixture.store.finalise(northwind_lead, NORTHWIND)


def test_finalisation_accepted_gaps_answers_only_for_the_named_engagement(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """Two engagements finalised with different flags, plus the `NotFound` the docstring promises.

    Acme's `finalisation` row is inserted first, so an unfiltered `fetchone()` answers with Acme's
    flag for both -- and answers at all for an engagement that was never finalised.
    """
    _in_both_engagements(fixture, analyst, other_analyst)
    lead = fixture.store.load_principal("lead-parrott", Role.LEAD)
    northwind_lead = fixture.store.load_principal("lead-okafor", Role.LEAD)

    fixture.store.finalise(lead, ACME)
    # Northwind is not finalised yet: an open engagement has no answer, it is not `False`.
    with pytest.raises(NotFound):
        fixture.store.finalisation_accepted_gaps(northwind_lead, NORTHWIND)

    fixture.store.finalise(northwind_lead, NORTHWIND, accept_gaps=True)
    assert fixture.store.finalisation_accepted_gaps(lead, ACME) is False
    assert fixture.store.finalisation_accepted_gaps(northwind_lead, NORTHWIND) is True


def test_finalisation_records_which_lead_closed_each_engagement(
    fixture: Fixture, analyst: Principal, other_analyst: Principal
) -> None:
    """`finalisation.finalised_by` is the row that answers "who closed this".

    Nothing asserted that column: the assertion that looks like it does --
    `readout.finalised_by` in `test_sponsor_reads_a_final_readout` -- is on a different table,
    written by the sibling `UPDATE readout` statement. So the value could be constant or wrong.
    """
    _in_both_engagements(fixture, analyst, other_analyst)
    lead = fixture.store.load_principal("lead-parrott", Role.LEAD)
    northwind_lead = fixture.store.load_principal("lead-okafor", Role.LEAD)
    fixture.store.finalise(lead, ACME)
    fixture.store.finalise(northwind_lead, NORTHWIND, accept_gaps=True)

    recorded = dict(
        fixture.store._connection.execute(
            "SELECT engagement_id, finalised_by FROM finalisation"
        ).fetchall()
    )
    assert recorded == {ACME: "lead-parrott", NORTHWIND: "lead-okafor"}

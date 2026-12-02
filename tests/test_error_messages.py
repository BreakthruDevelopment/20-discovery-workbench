"""Every refusal's message is built from fixed codes and schema-derived names, never from input.

This is the project's own scar tissue: an error message built from parsed input leaks that input,
and it took five review rounds and six distinct routes to close in app 17. The test is written as a
sweep rather than as one assertion per call site, so a new accessor that echoes its argument is
caught without anyone remembering to add a case: every refusal below is fed a marker value in the
place a caller's value goes, and the marker must not appear in the message.

**There are two sweeps, and one rule.** The first walks `Store`, `SourceLibrary` and
`ReadDocumentTool` and catches `WorkbenchError`. The second walks the `field`-named helpers that
sit outside that owner set -- the two pydantic validators and the two render shape checks -- which
raise `ValueError` and `InvalidInput` rather than only `WorkbenchError`, and which a caller meets
in different shapes: a model meets a validator's message as a **tool result**, not as an
exception. Widening the first sweep to cover them would have meant one loop catching
`(WorkbenchError, ValueError)` and asserting on two unrelated kinds of object, which hides what is
actually being checked. So the decision made once, rather than per call site (issue #65): two
sweeps, each poisoning what its own callers pass and asserting the same thing about what comes
back, plus `test_every_field_named_helper_is_swept`, which reads the source and fails if a helper
is added to either group without a case.

The model-facing half is swept **through the tool result**, which is what the model actually reads
back. App 17's `Tool.invoke` renders a `ValidationError` as its errors' `loc` and `msg` and does
not include pydantic's own `input_value`, so `msg` -- the string these validators build -- is
precisely the part that reaches the model. Asserting on `str(ValidationError)` instead would have
been vacuous in the other direction: pydantic puts the input in that rendering itself, so the
assertion would fail whatever our own messages said.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.conftest import ACME, ACME_QUOTE, Fixture
from workbench.core.errors import (
    AccessDenied,
    AlreadyFinal,
    CoverageGapsPresent,
    InvalidInput,
    NotFound,
    ProviderFailed,
    SourceOutsideRoot,
    SourceRefused,
    SourceUnreadable,
    StoreCorrupt,
    Throttled,
    WorkbenchError,
    classify,
)
from workbench.core.principals import (
    Action,
    EngagementState,
    Principal,
    Resource,
    Role,
    assert_can,
)
from workbench.core.sources import SourceLibrary
from workbench.core.store import NewClaim, NewQuestion

#: Distinctive enough that a substring match cannot be a coincidence.
MARKER = "zzmarkerzz-leaked-value"

#: 15 characters: under `MIN_QUOTE_CHARS` (16), so it reaches the short-quote refusal while
#: staying long enough to find in a message. The old case passed `MARKER[:4]`, truncated to
#: satisfy the precondition -- and the detectability went with it, so `MARKER not in message`
#: was vacuous for exactly the refusal that case existed to cover.
SHORT_MARKER = "zzshortzzleakzz"


def _refusals(fixture: Fixture, analyst: Principal) -> list[tuple[str, Callable[[], object]]]:
    """One callable per refusal that takes caller-supplied input, each poisoned with MARKER."""
    store = fixture.store
    library = fixture.acme_library
    refs = store.index_sources(analyst, ACME, library)
    doc_id = refs[0].doc_id
    (question,) = store.record_questions(
        analyst, ACME, [NewQuestion("How is matching done?", "process", [doc_id], "planted")]
    )
    return [
        ("engagement out of scope", lambda: store.engagement(analyst, MARKER)),
        ("source index out of scope", lambda: store.source_documents(analyst, MARKER)),
        ("unknown document id", lambda: store.document_path(analyst, ACME, MARKER)),
        ("unknown claim id", lambda: store.claim(analyst, MARKER)),
        (
            "bad specialist",
            lambda: store.record_questions(
                analyst, ACME, [NewQuestion("q", MARKER, [doc_id], "r")]
            ),
        ),
        (
            "document outside the engagement",
            lambda: store.record_questions(
                analyst, ACME, [NewQuestion("q", "process", [MARKER], "r")]
            ),
        ),
        (
            "question outside the engagement",
            lambda: store.record_subagent_run(
                analyst, ACME, question_id=MARKER, state="ok", turns=1, tokens=1
            ),
        ),
        (
            "bad run state",
            lambda: store.record_subagent_run(
                analyst, ACME, question_id=question.id, state=MARKER, turns=1, tokens=1
            ),
        ),
        (
            "claim document outside the engagement",
            lambda: store.record_claims(
                analyst,
                ACME,
                [NewClaim(question.id, "text", MARKER, ACME_QUOTE, 0.5)],
                library,
            ),
        ),
        (
            "overlong question text",
            lambda: store.record_questions(
                analyst, ACME, [NewQuestion(MARKER * 200, "process", [doc_id], "r")]
            ),
        ),
        (
            "overlong claim text",
            lambda: store.record_claims(
                analyst,
                ACME,
                [NewClaim(question.id, MARKER * 200, doc_id, ACME_QUOTE, 0.5)],
                library,
            ),
        ),
        (
            "overlong readout section",
            lambda: store.save_readout(
                analyst, ACME, maturity=[MARKER] * 2_000, outcomes=[], roadmap=[], coverage={}
            ),
        ),
        # `_text`'s and `_json_section`'s NUL branches, and `_json_section`'s
        # not-serialisable branch. #64 reached only the length branch of each helper, and all
        # three siblings survived being mutated to echo their value (issue #65).
        (
            "NUL question text",
            lambda: store.record_questions(
                analyst, ACME, [NewQuestion(f"{MARKER}\x00", "process", [doc_id], "r")]
            ),
        ),
        (
            "NUL claim quote",
            lambda: store.record_claims(
                analyst,
                ACME,
                [NewClaim(question.id, "text", doc_id, f"{MARKER}\x00{ACME_QUOTE}", 0.5)],
                library,
            ),
        ),
        (
            "NUL readout section",
            lambda: store.save_readout(
                analyst,
                ACME,
                maturity=[],
                outcomes=[],
                roadmap=[],
                coverage={"note": f"{MARKER}\x00"},
            ),
        ),
        # Each of these poisons a DIFFERENT section. The four sections share one
        # `_json_section`, so one case covers the line but not a leak conditioned on the
        # field name (`if field.startswith("readout.outcomes")`). Between these and the
        # overlong case above, every section the store serialises is poisoned by some case.
        #
        # Field x BRANCH is not exhaustive, deliberately, and this is the honest statement
        # of what is covered: each field reaches `_json_section` through one of its three
        # branches here, not all three, so a leak gated on both a field and a branch (say
        # `readout.maturity` in the not-serialisable branch alone) would still survive.
        # Closing that is 20-odd cases for one more conjunct an attacker would have to
        # guess; the per-field and per-branch halves are each closed, which is where the
        # value is. Stated so the next reader does not rediscover it as a gap.
        (
            "not-serialisable readout outcomes",
            lambda: store.save_readout(
                analyst,
                ACME,
                maturity=[],
                outcomes=[{"outcome": datetime(2026, 12, 1, tzinfo=UTC), "note": MARKER}],
                roadmap=[],
                coverage={},
            ),
        ),
        (
            "not-serialisable readout roadmap",
            lambda: store.save_readout(
                analyst,
                ACME,
                maturity=[],
                outcomes=[],
                roadmap=[{"phase": datetime(2026, 12, 1, tzinfo=UTC), "note": MARKER}],
                coverage={},
            ),
        ),
        (
            "not-serialisable readout roi",
            lambda: store.save_readout(
                analyst,
                ACME,
                maturity=[],
                outcomes=[],
                roi={"driver": datetime(2026, 12, 1, tzinfo=UTC), "note": MARKER},
                roadmap=[],
                coverage={},
            ),
        ),
        ("path outside the root", lambda: library.read(f"../{MARKER}/notes.md")),
        ("absolute path", lambda: library.read(f"/{MARKER}")),
        ("refused extension", lambda: library.read(f"{MARKER}.json")),
        ("refused manifest", lambda: library.read("manifest.json")),
        ("missing document", lambda: library.read(f"{MARKER}.md")),
        ("padded path", lambda: library.read(f" {MARKER}.md")),
        ("short quote", lambda: library.verify_quote(refs[0].path, SHORT_MARKER)),
        ("overlong quote", lambda: library.verify_quote(refs[0].path, MARKER * 500)),
        ("empty principal id", lambda: store.load_principal("   ", Role.ANALYST)),
    ]


#: Members of `Store` and `SourceLibrary` that take no caller-supplied value to leak, so there is
#: nothing for the sweep to poison. Everything else must appear in `_COVERED` below.
_NOTHING_TO_LEAK = {
    "Store.open",
    "Store.close",
    "Store.create_schema",
    "Store.seed",
    "Store.build",
    "Store.engagement_ids",
    "Store.engagement_summary",
    "Store.questions",
    "Store.subagent_runs",
    "Store.claims",
    "Store.readout",
    "Store.failed_run_question_ids",
    "Store.finalise",
    "Store.finalisation_accepted_gaps",
    "Store.index_sources",
    "SourceLibrary.list_documents",
    # Derives a root and a label from a config; the only refusal is the constructor's blank-label
    # check, which names no caller value.
    "SourceLibrary.for_engagement",
    # Returns a `ToolResult` rather than raising, so it has no message for this sweep to poison.
    # Covered instead by `test_a_read_refusal_echoes_no_document_id` below, which asserts on the
    # result's content and on what lands in `unread_reasons`.
    "ReadDocumentTool.run",
}

#: Which member each sweep case exercises. The sweep is hand-written -- a generic fuzzer cannot
#: know what a valid call looks like -- but `test_every_member_that_takes_input_is_swept` makes the
#: COVERAGE automatic: a new public member is either listed here, or declared as having nothing to
#: leak, or the suite fails. That is the part the first version of this file only claimed.
_COVERED = {
    "engagement out of scope": "Store.engagement",
    "source index out of scope": "Store.source_documents",
    "unknown document id": "Store.document_path",
    "unknown claim id": "Store.claim",
    "bad specialist": "Store.record_questions",
    "document outside the engagement": "Store.record_questions",
    "question outside the engagement": "Store.record_subagent_run",
    "bad run state": "Store.record_subagent_run",
    "overlong question text": "Store.record_questions",
    "overlong claim text": "Store.record_claims",
    "overlong readout section": "Store.save_readout",
    "NUL question text": "Store.record_questions",
    "NUL claim quote": "Store.record_claims",
    "NUL readout section": "Store.save_readout",
    "not-serialisable readout outcomes": "Store.save_readout",
    "not-serialisable readout roadmap": "Store.save_readout",
    "not-serialisable readout roi": "Store.save_readout",
    "claim document outside the engagement": "Store.record_claims",
    "path outside the root": "SourceLibrary.read",
    "absolute path": "SourceLibrary.read",
    "refused extension": "SourceLibrary.read",
    "refused manifest": "SourceLibrary.read",
    "missing document": "SourceLibrary.read",
    "padded path": "SourceLibrary.read",
    "short quote": "SourceLibrary.verify_quote",
    "overlong quote": "SourceLibrary.verify_quote",
    "empty principal id": "Store.load_principal",
}


def test_no_refusal_echoes_its_input(fixture: Fixture, analyst: Principal) -> None:
    cases = _refusals(fixture, analyst)
    for label, call in cases:
        with pytest.raises(WorkbenchError) as refusal:
            call()
        message = str(refusal.value)
        assert MARKER not in message, f"{label} leaked its input: {message}"
        assert SHORT_MARKER not in message, f"{label} leaked its input: {message}"
    assert {label for label, _ in cases} == set(_COVERED)


def test_every_member_that_takes_input_is_swept() -> None:
    """The guard that makes the sweep's coverage automatic.

    Shares `_public_callables` with the sponsor sweep so both see classmethods: built on
    `inspect.isfunction`, both missed a deliberately leaky classmethod without a failure.
    """
    from tests.test_sponsor_surface import _public_callables
    from workbench.coordinator.tools import ReadDocumentTool
    from workbench.core.sources import SourceLibrary as Library
    from workbench.core.store import Store

    # `ReadDocumentTool` is in the sweep's scope because it is the one place a MODEL's own text
    # reaches a message: it was missing, and that is how a `doc_id` carrying a newline got as far
    # as forging a line in `wb discover`'s coverage block.
    members = {
        f"{owner.__name__}.{name}"
        for owner in (Store, Library, ReadDocumentTool)
        for name in _public_callables(owner)
    }
    uncovered = members - set(_COVERED.values()) - _NOTHING_TO_LEAK
    assert not uncovered, (
        "these public members are not covered by the message sweep: "
        f"{sorted(uncovered)}. Add a case to _refusals/_COVERED, or list it in "
        "_NOTHING_TO_LEAK with the reason it has no caller value to echo."
    )


#: Every helper that builds a refusal message from a `field` name, by module and function. The
#: guard below reads the source and fails if this list and the code disagree, so a new helper
#: cannot be added without a sweep case -- which is how these five went unswept (issue #65).
_FIELD_HELPERS = {
    "workbench/core/store.py": {"_json_section", "_text"},
    "workbench/coordinator/schemas.py": {"_clean_text"},
    "workbench/readout/schemas.py": {"_clean"},
    "workbench/readout/render.py": {"_list", "_mapping"},
}


def test_every_field_named_helper_is_swept() -> None:
    """The `field` parameter is the tell, so it is what the guard looks for.

    A helper that takes a schema-derived `field` name exists precisely to build a message
    without the value. Finding them by reading the source means the next one is caught by
    this test rather than by a reviewer noticing.
    """
    import ast

    root = Path(__file__).resolve().parents[1]
    found: dict[str, set[str]] = {}
    # EVERY module under `workbench/`, not just the ones already listed. Iterating the
    # declared keys would make this a list that agrees with itself: a third schema module
    # with its own `_clean` -- the way this would actually happen -- would be invisible.
    for path in sorted((root / "workbench").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        named = set()
        for node in ast.walk(tree):
            # `AsyncFunctionDef` is not a subclass of `FunctionDef`, so both are named. A
            # tool's `run` is `async def`, and this repo's helpers could be.
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            args = node.args
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
            if any(param.arg == "field" for param in params):
                named.add(node.name)
        if named:
            found[path.relative_to(root).as_posix()] = named
    assert found == _FIELD_HELPERS, (
        "the field-named helpers have changed. Add a case to the sweep for each new one "
        f"(or remove it here if it is gone): {found}"
    )


def test_no_model_facing_validator_echoes_the_model_s_text(fixture: Fixture) -> None:
    """The three submit tools, poisoned where a model's own text goes.

    This is the place the rule matters most and the one the first sweep cannot reach: these
    validators are where model output is checked, and their message travels back to the model
    inside the tool result it reads next. Each of these survived being mutated to interpolate
    its value, because nothing asserted on it (issue #65).
    """
    import asyncio

    from agent_container.core.tool import AnyTool, ToolContext
    from pydantic import JsonValue

    from workbench.coordinator.tools import SubmitAnswerTool, SubmitPlanTool
    from workbench.readout.agent import SubmitReadoutTool

    refs = fixture.store.index_sources(
        fixture.store.load_principal("analyst-rao", Role.ANALYST), ACME, fixture.acme_library
    )
    doc_id = refs[0].doc_id
    # The NUL branch, not the blank one. Both helpers also refuse blank text, but a value
    # that strips to nothing has nothing to leak -- there is no case to write for it.
    poisoned = f"{MARKER}\x00"
    cases: list[tuple[str, AnyTool, dict[str, JsonValue]]] = [
        (
            "a planned question's text",
            SubmitPlanTool(),
            {
                "questions": [
                    {
                        "text": poisoned,
                        "specialist": "process",
                        "doc_ids": [doc_id],
                        "rationale": "r",
                    }
                ],
                "strategy_note": "n",
            },
        ),
        (
            "a finding's text",
            SubmitAnswerTool(),
            {
                "findings": [
                    {
                        "claim": poisoned,
                        "doc_id": doc_id,
                        "quote": ACME_QUOTE,
                        "confidence": 0.5,
                        "uncertainty": "",
                    }
                ],
                "insufficient_evidence": False,
                "unread": [],
            },
        ),
        (
            "a readout dimension",
            SubmitReadoutTool(),
            {
                "maturity": [{"dimension": poisoned, "level": 1, "claim_ids": []}],
                "outcomes": [],
                "roi": None,
                "roadmap": [],
                "coverage": {"questions_total": 1, "answered": 1, "failed": 0, "gaps": []},
            },
        ),
    ]
    for label, tool, payload in cases:
        result = asyncio.run(tool.invoke(payload, ToolContext(run_id="r", turn=1, tool_use_id="t")))
        assert result.is_error is True, f"{label} was accepted"
        assert MARKER not in result.content, f"{label} leaked the model's text: {result.content}"
        # The refusal must still SAY which field, or it is unactionable and the assertion
        # above would pass on an empty message.
        assert "NUL" in result.content, f"{label} did not name the reason: {result.content}"


def test_no_render_shape_refusal_echoes_the_recorded_value(fixture: Fixture) -> None:
    """`render.py`'s two shape checks: `InvalidInput`, but outside the first sweep's owners.

    A stored section of the wrong shape is a corrupt or hand-edited row, and the refusal is
    rendered where an operator reads it. Both survived being mutated to echo the value.

    **Each case asserts which function raised it**, which is the lesson of two mistakes made
    writing this test. First the base used `coverage: {}`, which `_coverage_lines` refuses
    for want of a `gaps` list, so every case died on coverage and both mutations survived.
    Then the `readout.outcomes` case was added to close a field-gated leak and raised from
    `_conflict_items` instead -- an inline refusal with the same wording, one frame earlier --
    so it too passed while the leak lived. Both were invisible because the assertions held
    for the wrong reason. Naming the expected frame is what makes a case honest here, and it
    is cheap.
    """
    import traceback

    from workbench.core.store import Readout
    from workbench.readout.render import render_readout

    def readout(**sections: object) -> Readout:
        # A base that renders cleanly, so each case fails on the section it poisons and not
        # on an invalid base. `coverage: {}` is NOT clean: `_coverage_lines` requires a
        # `gaps` list and refuses without one.
        base: dict[str, object] = {
            "maturity": [],
            "outcomes": [],
            "roi": None,
            "roadmap": [],
            "coverage": {"questions_total": 1, "answered": 1, "failed": 0, "gaps": []},
        }
        base.update(sections)
        return Readout(
            engagement_id=ACME,
            id="r-1",
            state="draft",
            finalised_by=None,
            **base,
        )

    # Proof that the base is clean: without a poisoned section it renders, so a case that
    # raises below raises for its own reason.
    assert "coverage: 1 question(s)" in render_readout(client="Acme", readout=readout())
    cases = [
        # A mapping where a list belongs, and a list where a mapping belongs, with the
        # function each one must come from. `readout.outcomes` is guarded by
        # `_conflict_items` before `_list` ever sees it, so that is the frame named for it;
        # `_list`'s own outcomes call site is unreachable through `render_readout` and is
        # swept directly by the test below instead.
        ("maturity not a list", readout(maturity={"dimension": MARKER}), "_list"),
        ("roadmap not a list", readout(roadmap={"phase": MARKER}), "_list"),
        ("coverage not a mapping", readout(coverage=[MARKER]), "_mapping"),
        ("roi not a mapping", readout(roi=[MARKER]), "_mapping"),
        ("outcomes not a list", readout(outcomes={"outcome": MARKER}), "_conflict_items"),
    ]
    for label, row, expected_frame in cases:
        with pytest.raises(WorkbenchError) as refusal:
            render_readout(client="Acme", readout=row)
        message = str(refusal.value)
        assert MARKER not in message, f"{label} leaked the recorded value: {message}"
        assert "recorded shape" in message, f"{label} did not name the reason: {message}"
        frame = traceback.extract_tb(refusal.tb)[-1].name
        assert frame == expected_frame, (
            f"{label} raised from {frame}, not {expected_frame}: the case no longer covers "
            "what it says it covers"
        )


def test_no_shape_helper_leaks_for_any_field_it_is_called_with(fixture: Fixture) -> None:
    """Every `(helper, field)` pair in `render.py`, read from the source and poisoned.

    The end-to-end test above can only reach the call sites `render_readout` actually
    reaches, and `_list(outcomes, ...)` is pre-guarded by `_conflict_items`, so a leak gated
    on `field.startswith("readout.outcomes")` inside `_list` is invisible from there (found
    in review, after a case written to catch it did not). Scraping the call sites closes
    every pair, reachable or not, and picks up a new field name without anyone adding a case.
    """
    import ast

    from workbench.readout import render as render_mod

    source = Path(render_mod.__file__).read_text(encoding="utf-8")
    sites: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id not in {"_list", "_mapping"} or len(node.args) < 2:
            continue
        field = node.args[1]
        assert isinstance(field, ast.Constant) and isinstance(field.value, str), (
            f"{node.func.id} is called with a non-literal field name at line {node.lineno}; "
            "this sweep can only poison a literal"
        )
        sites.add((node.func.id, field.value))
    # The five call sites as they stand: three `_list` fields and two `_mapping` fields. The
    # count is asserted so an accidentally-emptied scrape is not a passing sweep.
    assert len(sites) == 5, f"expected five shape call sites, found {sorted(sites)}"

    helpers = {"_list": render_mod._list, "_mapping": render_mod._mapping}
    # The wrong type for each: a dict where a list belongs, and a list where a mapping does.
    wrong: dict[str, object] = {"_list": {"poisoned": MARKER}, "_mapping": [MARKER]}
    for helper, field_name in sorted(sites):
        with pytest.raises(WorkbenchError) as refusal:
            helpers[helper](wrong[helper], field_name)
        message = str(refusal.value)
        assert MARKER not in message, f"{helper}({field_name}) leaked its value: {message}"
        assert field_name in message, f"{helper}({field_name}) does not name it: {message}"


def test_an_access_refusal_names_no_engagement(analyst: Principal) -> None:
    with pytest.raises(WorkbenchError) as refusal:
        assert_can(analyst, Action.READ_READOUT, Resource(MARKER, EngagementState.FINAL))
    assert MARKER not in str(refusal.value)


def test_a_role_refusal_names_the_closed_sets_only(fixture: Fixture, analyst: Principal) -> None:
    with pytest.raises(WorkbenchError) as refusal:
        fixture.store.finalise(analyst, ACME)
    message = str(refusal.value)
    assert Role.ANALYST.value in message
    assert Action.FINALISE_READOUT.value in message
    assert ACME not in message


# ---- the category mapping ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "category", "retryable"),
    [
        (AccessDenied(), "permission", False),
        (NotFound(), "business", False),
        (InvalidInput(), "validation", False),
        (SourceOutsideRoot(), "permission", False),
        (SourceRefused(), "permission", False),
        (SourceUnreadable(), "business", False),
        (AlreadyFinal(), "business", False),
        (CoverageGapsPresent(), "business", False),
        (StoreCorrupt(), "internal", False),
        (Throttled(), "transient", True),
        (ProviderFailed(), "internal", False),
    ],
)
def test_each_error_maps_to_an_app_17_category(
    error: WorkbenchError, category: str, retryable: bool
) -> None:
    assert error.category.value == category
    assert error.retryable is retryable
    result = error.as_tool_result()
    assert result.is_error is True
    assert result.error_category is not None
    assert result.error_category.value == category
    assert result.is_retryable is retryable


def test_an_unclassified_failure_is_internal_and_not_retried() -> None:
    """A failure nobody classified is not one to try again."""
    category, retryable = classify(RuntimeError("something broke"))
    assert category.value == "internal"
    assert retryable is False


def test_a_timeout_is_transient_and_retryable() -> None:
    category, retryable = classify(TimeoutError())
    assert category.value == "transient"
    assert retryable is True


def test_a_workbench_error_answers_for_itself(tmp_path: Path) -> None:
    library = SourceLibrary(tmp_path, engagement_id=ACME, max_file_bytes=10, max_run_bytes=10)
    try:
        library.read("../escape.md")
    except WorkbenchError as exc:
        assert classify(exc) == (exc.category, exc.retryable)
    else:  # pragma: no cover - the read above always refuses
        pytest.fail("the escape was not refused")


def test_a_read_refusal_echoes_no_document_id(fixture: Fixture) -> None:
    """`ReadDocumentTool.run` answers with a `ToolResult`, not an exception, so the sweep above
    cannot poison it -- but it is the one place a model's own text reaches a message, and that is
    how an id carrying a newline reached `wb discover`'s coverage block. Asserted directly."""
    import asyncio

    from agent_container.core.tool import ToolContext

    from workbench.coordinator.tools import OFF_MANIFEST, ReadDocumentTool

    refs = fixture.store.index_sources(
        fixture.store.load_principal("analyst-rao", Role.ANALYST), ACME, fixture.acme_library
    )
    reader = ReadDocumentTool(
        fixture.acme_library, {refs[0].doc_id: refs[0].path}, char_budget=20_000
    )
    invented = f"doc-{MARKER}-00000000".replace("_", "-")
    refused = asyncio.run(
        reader.invoke({"doc_id": invented}, ToolContext(run_id="r", turn=1, tool_use_id="t"))
    )
    assert refused.is_error is True
    assert MARKER not in refused.content
    assert list(reader.unread_reasons) == [OFF_MANIFEST]
    assert MARKER not in reader.unread_reasons[OFF_MANIFEST]

"""Stored and model-derived strings reach output through a guard, enforced rather than reviewed.

#71, #72 and #73 were one shape found three times: a value printed at several sites, guarded at
some and not others, with nothing enumerating the sites. Each was caught by a human reading a
diff. This module is the check that was missing -- a sweep over the f-strings in the modules that
build output, asserting that every interpolation of a string field of a store or coordinator model
is wrapped in `safe_token` or `one_line`.

**Why a static sweep and not a rule in `AGENTS.md`.** A rule in a document is held by whoever
remembers to read it, and this project's own record is that those drift: that is what #71 and #73
*are*. `tests/test_image.py` is the precedent for the shape -- a static check over source, with a
comment-stripping step added once the #30 review found the first version could be passed by
commenting the thing out.

**What it cannot see**, stated so a reader does not over-trust it:

- **A value laundered through a local.** `category = outcome.error_category.value` and then
  `f"{category}"` interpolates a `Name`, not an `Attribute`, so the sweep does not reach it.
  `cli/discover.py` does exactly this, legitimately (an enum's `.value` is a closed set).
- **`sys.stderr`.** The sweep does not distinguish streams.
- **A new model class.** `MODELS` is explicit, so a model added later contributes no field
  names until it is listed here. That is the one piece of upkeep this check needs, and
  `test_models_are_all_listed` below is what makes forgetting it fail.
- **Non-f-string interpolation.** `test_f_strings_are_the_only_interpolation_idiom` holds the
  assumption that makes the sweep complete.
"""

from __future__ import annotations

import ast
import dataclasses
import typing
from pathlib import Path

import pytest

from workbench.coordinator.coordinator import DiscoveryRun, DroppedQuestion, SubagentOutcome
from workbench.core.sources import SourceRef, SourceText
from workbench.core.store import (
    Claim,
    Engagement,
    NewClaim,
    NewQuestion,
    Question,
    Readout,
    SubagentRun,
)

#: The store, coordinator and source models whose string fields carry stored, document or
#: model-authored text. Config is deliberately absent: its fields are environment settings, not
#: data any model or document can reach.
MODELS = (
    Engagement,
    Question,
    SubagentRun,
    Claim,
    Readout,
    NewQuestion,
    NewClaim,
    DroppedQuestion,
    SubagentOutcome,
    DiscoveryRun,
    SourceRef,
    SourceText,
)

#: The two guards in `readout/text.py`, plus `cli/discover.py`'s module-local `_one_line`.
GUARDS = frozenset({"safe_token", "one_line", "_one_line"})

#: Interpolations that are deliberately unguarded, each with the reason. Keyed by the module path
#: and the expression as `ast.unparse` writes it, not by line number, so the table does not churn.
#:
#: **Adding a row here is the point.** It cannot be done without editing this file, so a new
#: exception arrives as a test diff with a reason in it rather than as an unguarded print nobody
#: notices. `test_every_allowance_is_still_used` fails if a row stops matching, so the table
#: cannot quietly outlive the code it excuses.
ALLOWED: dict[tuple[str, str], str] = {
    (
        "workbench/cli/coverage.py",
        "item.id",
    ): "`STATEMENTS` is a hand-written tuple of literals in this module: not store, document or "
    "model data. `id` and `path` collide with model field names by coincidence. It also renders a "
    "checked-in artifact rather than terminal output.",
    (
        "workbench/cli/coverage.py",
        "item.path",
    ): "`Statement.path` is a repository path written as a literal in `STATEMENTS`, in this "
    "module. Same reason as `item.id`: a field-name collision, not model or store data.",
    (
        "workbench/readout/conflicts.py",
        "claim.text",
    ): "Not output: this f-string is tokenised by `_WORD.findall` to detect negation, and never "
    "printed or returned. Guarding it would change the analysis -- `safe_token` and `one_line` "
    "drop characters, which would alter which words are found.",
    (
        "workbench/readout/conflicts.py",
        "claim.quote",
    ): "The other half of the same `_negated` f-string as `claim.text`: tokenised, never printed, "
    "and guarding it would change which words `_WORD.findall` returns.",
}

ROOT = Path(__file__).resolve().parent.parent


def _targets() -> list[Path]:
    """The modules that build output: the CLI surface and the readout renderers."""
    return sorted(ROOT.glob("workbench/cli/*.py")) + sorted(ROOT.glob("workbench/readout/*.py"))


def _string_fields() -> frozenset[str]:
    """Every `str` or `str | None` field name across `MODELS`, read off the dataclasses.

    Read rather than listed, so a field added to a model is covered the day it is added and a
    field retyped away from `str` stops being swept without anyone editing this file.
    """
    names: set[str] = set()
    for cls in MODELS:
        hints = typing.get_type_hints(cls)
        for field in dataclasses.fields(cls):
            if hints.get(field.name) in (str, str | None):
                names.add(field.name)
    return frozenset(names)


def _is_guarded(node: ast.expr) -> bool:
    """True when the whole interpolated expression is a call to one of `GUARDS`.

    The *whole* expression on purpose: `f"{safe_token(a)} {b.text}"` is two interpolations and the
    second is judged on its own, and `f"{x.text + safe_token(y.id)}"` is not guarded -- the guard
    has to be the outermost call, or it is guarding only part of what is printed.
    """
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in GUARDS


def _interpolations() -> list[tuple[str, int, str, tuple[str, ...]]]:
    """Every f-string interpolation in the targets that names a model string field.

    Returns `(relative path, line, expression, matched field names)`.
    """
    fields = _string_fields()
    found: list[tuple[str, int, str, tuple[str, ...]]] = []
    for path in _targets():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        relative = path.relative_to(ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.JoinedStr):
                continue
            for part in node.values:
                if not isinstance(part, ast.FormattedValue):
                    continue
                matched = tuple(
                    sorted(
                        {
                            inner.attr
                            for inner in ast.walk(part.value)
                            if isinstance(inner, ast.Attribute) and inner.attr in fields
                        }
                    )
                )
                if not matched:
                    continue
                if _is_guarded(part.value):
                    continue
                found.append((relative, part.value.lineno, ast.unparse(part.value), matched))
    return found


def test_every_model_string_reaches_an_f_string_through_a_guard() -> None:
    """The sweep. An unguarded interpolation fails here with its file, line and expression."""
    unexplained = [
        (path, line, expression, matched)
        for path, line, expression, matched in _interpolations()
        if (path, expression) not in ALLOWED
    ]
    assert not unexplained, "unguarded model text in an f-string:\n" + "\n".join(
        f"  {path}:{line}  {expression}  (fields: {', '.join(matched)})\n"
        f"      wrap it in safe_token() or one_line(), or add it to ALLOWED with a reason"
        for path, line, expression, matched in unexplained
    )


def test_every_allowance_is_still_used() -> None:
    """An `ALLOWED` row whose code is gone or has since been guarded must be deleted.

    Without this, the table becomes a list of excuses for code that no longer exists, and the next
    reader cannot tell which rows still mean anything.
    """
    live = {(path, expression) for path, _, expression, _ in _interpolations()}
    stale = sorted(key for key in ALLOWED if key not in live)
    assert not stale, (
        f"ALLOWED rows that no longer match any unguarded interpolation -- delete them: {stale}"
    )


def test_the_sweep_names_a_new_unguarded_interpolation() -> None:
    """The sabotage, run in-process: the sweep must fail on an unguarded print it has not seen.

    Without this, every assertion above is satisfied by a sweep that finds nothing -- a sweep with
    a typo'd glob, an empty `MODELS`, or a `_is_guarded` that returns `True` for everything would
    pass the two tests above and report a clean repo. Four of this project's defects were checks
    that could not fail; this is the one that holds this check.
    """
    fields = _string_fields()
    assert "engagement_id" in fields and "quote" in fields

    source = 'def show(readout):\n    print(f"engagement: {readout.engagement_id}")\n'
    tree = ast.parse(source)
    hits = [
        ast.unparse(part.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for part in node.values
        if isinstance(part, ast.FormattedValue)
        and not _is_guarded(part.value)
        and any(
            isinstance(inner, ast.Attribute) and inner.attr in fields
            for inner in ast.walk(part.value)
        )
    ]
    assert hits == ["readout.engagement_id"]

    # And the guarded form of the same line is not flagged, so the sweep is not simply flagging
    # everything -- which would make `test_every_model_string_reaches_an_f_string_through_a_guard`
    # unpassable rather than meaningful.
    guarded = ast.parse('print(f"engagement: {safe_token(readout.engagement_id, limit=128)}")')
    assert [
        ast.unparse(part.value)
        for node in ast.walk(guarded)
        if isinstance(node, ast.JoinedStr)
        for part in node.values
        if isinstance(part, ast.FormattedValue) and not _is_guarded(part.value)
    ] == []


def test_the_sweep_actually_reads_the_repo() -> None:
    """The other way the sweep could be vacuous: finding no files, or no guarded sites either.

    `_targets()` must resolve to real modules, and the sweep must *see* the guarded interpolations
    it is meant to be checking -- otherwise a broken glob or a renamed package leaves every
    assertion above green against nothing at all.
    """
    targets = _targets()
    assert len(targets) >= 8, [path.name for path in targets]
    assert all(path.is_file() for path in targets)
    names = {path.relative_to(ROOT).as_posix() for path in targets}
    assert {"workbench/cli/discover.py", "workbench/readout/render.py"} <= names

    fields = _string_fields()
    guarded = 0
    for path in targets:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.JoinedStr):
                continue
            for part in node.values:
                if (
                    isinstance(part, ast.FormattedValue)
                    and _is_guarded(part.value)
                    and any(
                        isinstance(inner, ast.Attribute) and inner.attr in fields
                        for inner in ast.walk(part.value)
                    )
                ):
                    guarded += 1
    # 20 at the time of writing. A floor, not an equality, so adding a guarded print is not a
    # test failure -- but losing most of them is.
    assert guarded >= 15, guarded


def test_f_strings_are_the_only_interpolation_idiom() -> None:
    """The assumption that makes the sweep complete.

    An f-string sweep says nothing about `"%s" % value` or `"{}".format(value)`. Neither appears
    in these modules today; this fails if one arrives, so the sweep is extended rather than
    silently bypassed.
    """
    offenders = []
    for path in _targets():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "format"
                and isinstance(node.func.value, ast.Constant)
                and isinstance(node.func.value.value, str)
            ):
                offenders.append(f"{path.name}:{node.lineno} str.format")
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Mod)
                and isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, str)
            ):
                offenders.append(f"{path.name}:{node.lineno} %-format")
    assert not offenders, (
        "printf-style interpolation in a module the f-string sweep covers; extend the sweep: "
        f"{offenders}"
    )


def test_models_are_all_listed() -> None:
    """`MODELS` is explicit, so a model added to the store or the coordinator is invisible to the
    sweep until someone lists it. This is what makes forgetting that fail.

    It compares against the dataclasses actually defined in those two modules, so a new one has to
    be either listed above or named here as deliberately out of scope.
    """
    from workbench.coordinator import coordinator as coordinator_module
    from workbench.core import store as store_module

    #: Out of scope, with the reason. `Store` is not a dataclass; these are.
    not_data = {
        "_Attempt": "coordinator-internal bookkeeping for one subagent attempt; never rendered",
    }
    defined = set()
    for module in (store_module, coordinator_module):
        for name in dir(module):
            value = getattr(module, name)
            if (
                dataclasses.is_dataclass(value)
                and isinstance(value, type)
                and value.__module__ == module.__name__
            ):
                defined.add(name)
    listed = {cls.__name__ for cls in MODELS}
    missing = sorted(defined - listed - set(not_data))
    assert not missing, (
        "dataclasses in the store or coordinator that MODELS does not cover -- add them to MODELS, "
        f"or to `not_data` with a reason: {missing}"
    )


@pytest.mark.parametrize("key", sorted(ALLOWED))
def test_every_allowance_carries_a_reason(key: tuple[str, str]) -> None:
    """A row with an empty or throwaway reason is the table failing at its only job."""
    reason = ALLOWED[key]
    assert len(reason) >= 40, (key, reason)
    assert reason.strip().endswith("."), (key, reason)
    # Each row has to read on its own. A bare "as above" is how a table of reasons becomes a table
    # of pointers, and the row a later reader lands on is whichever one the sweep names.
    assert not reason.strip().lower().startswith("as "), (key, reason)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("safe_token(readout.engagement_id, limit=128)", True),
        ("one_line(claim.text, limit=600)", True),
        ("_one_line(result.strategy_note)", True),
        ("readout.engagement_id", False),
        # `str()` of a `str` does nothing, and `.upper()` keeps every newline and escape: both are
        # calls, so a `_is_guarded` that merely asked "is this a call?" would pass them.
        ("str(claim.text)", False),
        ("claim.text.upper()", False),
        ("repr(claim.quote)", False),
        ("len(claim.text)", False),
        # The guard has to be the outermost call. Here the printed value is a concatenation, and
        # only half of it went through a guard.
        ("claim.text + safe_token(claim.id)", False),
        ('f"{claim.text}" if claim.verified else safe_token(claim.id)', False),
    ],
)
def test_is_guarded_discriminates(expression: str, expected: bool) -> None:
    """`_is_guarded` is the sweep's whole judgement, so it is pinned rather than trusted.

    Measured while writing this file: with `_is_guarded` weakened to `isinstance(node, ast.Call)`
    the entire module still passed, because no site in the repo today interpolates a model field
    inside a non-guard call. The sweep was therefore correct by accident, and a later
    `f"{str(claim.text)}"` would have satisfied it. That is the same failure mode as the four
    checks-that-could-not-fail this project has already found, one level up: the check worked, but
    nothing held the check's own definition of passing.
    """
    assert _is_guarded(ast.parse(expression, mode="eval").body) is expected


def test_guards_are_exactly_the_real_guards() -> None:
    """`GUARDS` names real functions, and only them.

    Measured: widening `GUARDS` to include `str`, `len` and `repr` left every other test in this
    module green. A guard set is only meaningful if something holds what may be in it, so the set
    is pinned to three names and each is resolved to a callable -- a rename in `readout/text.py`
    fails here instead of silently emptying the sweep.
    """
    from workbench.cli import discover as discover_module
    from workbench.readout import text as text_module

    assert frozenset({"safe_token", "one_line", "_one_line"}) == GUARDS
    assert callable(text_module.safe_token)
    assert callable(text_module.one_line)
    assert callable(discover_module._one_line)
    # And each really does strip: a "guard" that returned its input unchanged would make the whole
    # sweep decorative. One newline and one escape through each.
    hostile = "a\r\x1b[2Jb"
    for guard in (text_module.safe_token, text_module.one_line, discover_module._one_line):
        cleaned = guard(hostile)
        assert "\r" not in cleaned and "\x1b" not in cleaned, guard.__name__
        assert "\n" not in cleaned, guard.__name__

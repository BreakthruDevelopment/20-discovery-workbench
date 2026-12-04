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
from collections.abc import Mapping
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

#: The two guards in `readout/text.py`, plus the module-local ones: `cli/discover.py`'s
#: `_one_line` and `cli/http.py`'s `_token`, which is that module's own identifier guard.
#:
#: Matching is **by name**, which is the sweep's sharpest limitation: a module-local function
#: named `_one_line` that returned its input unchanged would be read as a guard.
#: `test_guards_are_exactly_the_real_guards` closes that for the four real ones by resolving each
#: and making it strip; it cannot close it for a shadow defined somewhere else.
GUARDS = frozenset({"safe_token", "one_line", "_one_line", "_token"})

#: Interpolations that are deliberately unguarded, each with the reason. Keyed by the module path
#: and the expression as `ast.unparse` writes it, not by line number, so the table does not churn.
#:
#: **Adding a row here is the point.** It cannot be done without editing this file, so a new
#: exception arrives as a test diff with a reason in it rather than as an unguarded print nobody
#: notices. `test_the_unguarded_set_is_exactly_the_allowed_table` fails if a row stops matching,
#: so the table cannot quietly outlive the code it excuses.
ALLOWED: dict[tuple[str, str, str], str] = {
    (
        "workbench/cli/coverage.py",
        "render",
        "item.id",
    ): "`STATEMENTS` is a hand-written tuple of literals in this module: not store, document or "
    "model data. `id` and `path` collide with model field names by coincidence. It also renders a "
    "checked-in artifact rather than terminal output.",
    (
        "workbench/cli/coverage.py",
        "render",
        "item.path",
    ): "`Statement.path` is a repository path written as a literal in `STATEMENTS`, in this "
    "module. Same reason as `item.id`: a field-name collision, not model or store data.",
    (
        "workbench/readout/conflicts.py",
        "_negated",
        "claim.text",
    ): "Not output: this f-string is tokenised by `_WORD.findall` to detect negation, and never "
    "printed or returned. Guarding it would change the analysis -- `safe_token` and `one_line` "
    "drop characters, which would alter which words are found.",
    (
        "workbench/readout/conflicts.py",
        "_negated",
        "claim.quote",
    ): "The other half of the same `_negated` f-string as `claim.text`: tokenised, never printed, "
    "and guarding it would change which words `_WORD.findall` returns.",
}

#: A bound, because #75 asked that the exceptions be "asserted to be rare". Four rows across two
#: sites today. A table that grows without anyone noticing is the document-held rule this check
#: replaced, so raising this number is a deliberate act with a diff.
ALLOWED_MAX = 6

ROOT = Path(__file__).resolve().parent.parent


def _targets(root: Path) -> list[Path]:
    """The modules that build output: the CLI surface and the readout renderers.

    **One function, taking the root as an argument**, for the reason `_scan`'s and `_writers`'
    docstrings give: the sabotage tests call it against a temp tree and production calls
    `_targets(ROOT)`, so a crippled walk fails a sabotage instead of leaving a second copy of the
    traversal green. It took a root for the first time in #83, which is what made the subset
    relation below testable.

    A recursive `**` so a module in a *subpackage* of either (`workbench/cli/views/`) is swept
    too. That is a partial fix for **one** of two gaps, and must not be mistaken for the fix: it
    does nothing for a new top-level package (`workbench/exporter/`), which is still unswept. What
    closes that is `test_every_writer_is_swept`, which finds writers anywhere under `workbench/`
    and fails until each is in this list or in `WRITERS_OUT_OF_SCOPE` with a reason (#78). Both
    halves are pinned against a tree now: the subpackage half by
    `test_the_target_walk_reaches_subpackages_and_skips_caches` (#88), the top-level half by
    `_sweep_gaps`' sabotages (#83). (This said "`rglob`" until #88. The calls are `glob` with an
    explicit `**` -- the same walk under a different name, but the name was wrong.)

    `*.py` keeps `exam_coverage.txt` out -- a real non-`.py` file in a swept package. Four
    existing tests fail if it stops doing so, but **incidentally**, and that has not changed: they
    fail because the file does not parse, not because anything asserts the extension rule. What
    #92 changed is only the diagnosis -- all four now fail with `_parse`'s `AssertionError` naming
    `workbench/cli/exam_coverage.txt` (with the `SyntaxError` chained) instead of a bare
    `SyntaxError` out of `ast.py`. #88's `notes.txt` plant is still the only thing that *asserts*
    the rule, and it is what holds when no target happens to be unparseable.

    **Both of the filters below are defensive**, and neither removes anything from the real tree
    (17 paths before and after each):
    a real `__pycache__` holds `.pyc` and never `.py`, so nothing CPython produces reaches the
    `__pycache__` filter, and `glob` only yields a *directory* matching `*.py` if someone creates
    one. The asymmetry is plausibility, not power: a directory named `foo.py` is a human artifact
    one can imagine, a `.py` inside `__pycache__` is not. Until #88 this paragraph named only
    `*.py` -- true as far as it went, but it **omitted** the other two mechanisms, and #88 plants
    against both.
    """
    found = sorted(root.glob("workbench/cli/**/*.py")) + sorted(
        root.glob("workbench/readout/**/*.py")
    )
    return [path for path in found if path.is_file() and "__pycache__" not in path.parts]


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


def _parse(source: str, relative: str) -> ast.Module:
    """`ast.parse` for one swept file, with a diagnosis instead of a bare `SyntaxError` (#92).

    **One parse site, by design.** Before this, three places read a target and parsed it --
    `_scan`, `_writers` and `test_f_strings_are_the_only_interpolation_idiom` -- and none of them
    said what a parse failure *meant*. What that bought was accidental: `*.py` keeps
    `workbench/cli/exam_coverage.txt` out of `_targets()`, and the only thing that happened if it
    stopped doing so was that the sweep **crashed**. Measured on `main` before this change, with
    both globs widened to `**/*`: 4 pre-existing tests failed and all 4 were
    `SyntaxError: invalid syntax` out of `ast.py`, not one assertion among them; and because the
    sites were independent, making `_scan` tolerant did not even leave one survivor: re-measured
    for the #93 review, **2 failed, 32 passed** -- the f-string test, which runs its own
    `ast.parse`, *and* #88's `notes.txt` plant, which fails under any `_scan` tolerance because it
    asserts the target list rather than the parse. (The #91 review had corrected this number once
    already, from "all four green" to "1 failed, 32 passed"; it was still one short. Two
    corrections to the same sentence is the reason the rule below is a test and not a note.) A
    maintainer who fixed the obvious place got a confusing partial result. Now there is one place
    to fix and one message to read.

    **This is a diagnosis, not the rule.** A crash is a poor detector of a non-Python target and
    this does not make it a good one: `workbench/readout/fixtures/acme-readout.json` happens to be
    a valid Python literal, so with `exam_coverage.txt` deleted and the globs widened it is swept
    in silence (measured: 1 failed, 33 passed -- the survivor is the plant below, not a parse).
    What asserts the extension rule is the `notes.txt` plant in
    `test_the_target_walk_reaches_subpackages_and_skips_caches` (#88), which holds regardless of
    any file's contents. This only makes the failure, when it comes, name the file.

    The message is built from the **path** and the line number, never from `exc.text` or
    `exc.msg`: a message assembled out of parsed input is how this repo's five rounds of leak
    findings started, and a swept file is input here even though it is our own source.
    `test_a_target_that_is_not_python_is_named_not_crashed` pins both halves.
    """
    try:
        return ast.parse(source)
    except SyntaxError as exc:
        raise AssertionError(
            f"{relative} is a target of the sweep but is not valid Python "
            f"(parse failed at line {exc.lineno}). Either it should not be a target -- "
            "`_targets()` globs `*.py`, and the extension rule is asserted by the `notes.txt` "
            "plant in test_the_target_walk_reaches_subpackages_and_skips_caches -- or the sweep "
            "needs to handle it. The parse error's own text is deliberately not repeated here."
        ) from exc


def _is_guarded(node: ast.expr) -> bool:
    """True when the whole interpolated expression is a call to one of `GUARDS`.

    The *whole* expression on purpose: `f"{safe_token(a)} {b.text}"` is two interpolations and the
    second is judged on its own, and `f"{x.text + safe_token(y.id)}"` is not guarded -- the guard
    has to be the outermost call, or it is guarding only part of what is printed.
    """
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in GUARDS


def _function_at(tree: ast.AST) -> dict[int, str]:
    """Line number -> enclosing function name, for keying `ALLOWED` by function as well as file.

    Innermost wins: a nested def overwrites its parent's lines, which is what the key should name.
    """
    spans: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.end_lineno:
            spans.append((node.lineno, node.end_lineno, node.name))
    spans.sort(key=lambda span: span[1] - span[0], reverse=True)
    lines: dict[int, str] = {}
    for start, end, name in spans:
        for line in range(start, end + 1):
            lines[line] = name
    return lines


@dataclasses.dataclass(frozen=True)
class Scan:
    """What one pass over one module found. `unguarded` keys match `ALLOWED`."""

    unguarded: tuple[tuple[tuple[str, str, str], int, tuple[str, ...]], ...]
    guarded: int


def _scan(source: str, relative: str) -> Scan:
    """The sweep itself: **one** traversal, used by the sweep and by every test of the sweep.

    This takes its source as an argument for one reason. The first version of this module had the
    production walk in `_interpolations()` and a *second copy* of the same traversal inlined in
    each test that was supposed to prove the sweep works -- so `_interpolations()` returning `[]`
    left every one of those tests green, and the only failure was a complaint that the `ALLOWED`
    rows no longer matched anything, whose own message said to delete them. Follow that advice and
    the module goes green with nothing watching. Found by the review of #76, and it is the exact
    defect class this file exists to catch, one level up.

    So there is one traversal and the tests call it. A crippled walk now takes the guarded-site
    floor and the `ALLOWED` equality down with it.
    """
    fields = _string_fields()
    tree = _parse(source, relative)
    where = _function_at(tree)
    unguarded: list[tuple[tuple[str, str, str], int, tuple[str, ...]]] = []
    guarded = 0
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
                guarded += 1
                continue
            key = (relative, where.get(part.value.lineno, "<module>"), ast.unparse(part.value))
            unguarded.append((key, part.value.lineno, matched))
    return Scan(unguarded=tuple(unguarded), guarded=guarded)


def _scan_repo() -> Scan:
    """`_scan` over every target, folded into one result."""
    unguarded: list[tuple[tuple[str, str, str], int, tuple[str, ...]]] = []
    guarded = 0
    for path in _targets(ROOT):
        one = _scan(path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix())
        unguarded.extend(one.unguarded)
        guarded += one.guarded
    return Scan(unguarded=tuple(unguarded), guarded=guarded)


#: Modules under `workbench/` that write to stdout/stderr or are named `render*` but are
#: deliberately not swept, each with the reason. Held to the same bar as `ALLOWED` and `not_data`.
#:
#: **Empty today, on purpose.** Every writer is already in `_targets()`. `coordinator.py`'s prompt
#: boundary (out of scope per #75) is not a row because it has no `print` or stream writer, so the
#: detector never reaches it; a row there would be invented. Adding a row is the point: it arrives
#: as a diff with a reason.
#:
#: An empty table used to make four guarantees of `test_every_writer_is_swept` latent -- the
#: reason bar, the bound, the liveness (`stale`) check, and the headline `missing` relation, each
#: deletable with the module at 25 passed. **Closed in #83**: the relations now take the table and
#: the root as arguments, and the sabotage tests below exercise each against a synthetic table and
#: a temp tree, so none of the four depends on this table having rows.
WRITERS_OUT_OF_SCOPE: dict[str, str] = {}

#: A bound, the `ALLOWED_MAX` treatment #75 asked for on the other opt-out table. Zero rows today,
#: so this caps growth rather than describing it: raising it is a deliberate act with a diff.
WRITERS_OUT_OF_SCOPE_MAX = 3


def _writers(root: Path) -> list[str]:
    """Every module under `root/workbench` that writes to stdout or stderr, or is named `render*`.

    **One function, taking the root as an argument**, for the reason `_scan`'s docstring gives: the
    sabotage test calls this against a temp tree and production calls `_writers(ROOT)`, so a
    crippled walk fails the sabotage instead of leaving a second copy of the traversal green.

    Static, via `ast`: a `print(...)` call, a `sys.stdout` / `sys.stderr` attribute access in any
    position (`.write(...)`, `file=sys.stderr`, a bare read such as `.isatty()`), or
    `from sys import stdout, stderr`. Paths are relative to `root`, posix style, sorted.

    **A bare read counts**, deliberately over-inclusively: `sys.stdout.isatty()` writes nothing,
    but a module that asks about the stream is a module that is about to use it, and
    `WRITERS_OUT_OF_SCOPE` is the escape hatch for a real exception -- with a reason, in a diff.

    **What it cannot see**, stated rather than implied: the module name `sys` is matched
    literally, so `import sys as s` and then `s.stdout` is missed, as is
    `from sys import stdout as out` used through `out` -- though *that* module is still caught,
    by its `ImportFrom`. `os.write(1, ...)`, a logger configured onto a stream, and a writer
    reached through an object passed in as an argument are all missed too. This is the same
    limitation `GUARDS` has one level up, where matching is by name: narrower than it reads, and
    worth knowing before trusting it as a completeness proof.
    """
    found: list[str] = []
    for path in sorted((root / "workbench").rglob("*.py")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        tree = _parse(path.read_text(encoding="utf-8"), path.relative_to(root).as_posix())
        writes = path.stem.startswith("render")
        for node in ast.walk(tree):
            if (
                (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "print"
                )
                or (
                    isinstance(node, ast.Attribute)
                    and node.attr in ("stdout", "stderr")
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "sys"
                )
                or (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "sys"
                    and any(alias.name in ("stdout", "stderr") for alias in node.names)
                )
            ):
                writes = True
                break
        if writes:
            found.append(path.relative_to(root).as_posix())
    return found


def test_every_model_string_reaches_an_f_string_through_a_guard() -> None:
    """The sweep. An unguarded interpolation fails here with its file, line and expression."""
    unexplained = [
        (key, line, matched) for key, line, matched in _scan_repo().unguarded if key not in ALLOWED
    ]
    assert not unexplained, "unguarded model text in an f-string:\n" + "\n".join(
        f"  {key[0]}:{line} in {key[2]} ({key[1]})  (fields: {', '.join(matched)})\n"
        f"      wrap it in safe_token() or one_line(), or add it to ALLOWED with a reason"
        for key, line, matched in unexplained
    )


def test_the_unguarded_set_is_exactly_the_allowed_table() -> None:
    """Equality, not containment, and with duplicates kept.

    The sweep on its own only says "nothing unexplained". That is also true of a sweep that finds
    nothing, as long as `ALLOWED` is empty too -- which the review of #76 measured: crippling the
    walk *and* emptying the table left the whole module green. Exact equality ties the two
    together, so emptying one without the other fails.

    Duplicates are kept (a sorted list, not a set) so a second interpolation that happens to
    unparse identically to an excused one, in the same function, is not silently covered by its row.
    **That duplicate-keeping is load-bearing, not tidiness**: the #76 review measured that a leak
    inside a lambda, a comprehension, a nested `def` shadowing the outer name, or a same-named
    method on another class all resolve to a key *identical* to the `ALLOWED` row, and this
    equality is the only thing that catches them. Relaxed to containment, four leak paths re-open.

    The residual, recorded because keying on text cannot close it: if one diff both deletes an
    excused site and adds a different one in the same file, with the same enclosing-function name
    and an identical unparse, the row excuses a site its reason does not describe. That needs four
    things to coincide in one diff, where round one needed only the same file.
    """
    live = sorted(key for key, _, _ in _scan_repo().unguarded)
    assert live == sorted(ALLOWED)


def test_the_allowed_table_is_small() -> None:
    """#75 asked the opt-out be rare and listed. `ALLOWED_MAX` is the "rare" half."""
    assert len(ALLOWED) <= ALLOWED_MAX, sorted(ALLOWED)


def test_the_sweep_names_a_new_unguarded_interpolation() -> None:
    """The sabotage, run in-process **through `_scan`** -- the function production uses.

    Without this, every assertion above is satisfied by a sweep that finds nothing: a typo'd glob,
    an empty `MODELS`, a `_is_guarded` that returns `True` for everything, or an `ast.walk` that
    never reaches a `JoinedStr`. Four of this project's defects were checks that could not fail;
    this is the one that holds this check. The earlier version of this test re-implemented the
    traversal inline, which meant it proved a *copy* of the sweep worked -- see `_scan`'s docstring.
    """
    fields = _string_fields()
    assert "engagement_id" in fields and "quote" in fields

    leaky = _scan(
        'def show(readout):\n    print(f"engagement: {readout.engagement_id}")\n', "fake.py"
    )
    assert [key[2] for key, _, _ in leaky.unguarded] == ["readout.engagement_id"]
    # Keyed by enclosing function, so a row cannot excuse a same-file site elsewhere.
    assert [key[1] for key, _, _ in leaky.unguarded] == ["show"]
    assert leaky.guarded == 0

    # The guarded form of the same line is not flagged, and *is* counted -- so the sweep is not
    # simply flagging everything, which would make the sweep above unpassable rather than
    # meaningful, nor silently counting nothing.
    clean = _scan(
        "def show(readout):\n"
        '    print(f"engagement: {safe_token(readout.engagement_id, limit=128)}")\n',
        "fake.py",
    )
    assert clean.unguarded == ()
    assert clean.guarded == 1

    # And a module-level interpolation is keyed `<module>` rather than crashing.
    top = _scan('X = f"{readout.quote}"\n', "fake.py")
    assert [key[1] for key, _, _ in top.unguarded] == ["<module>"]


def test_the_sweep_actually_reads_the_repo() -> None:
    """The other way the sweep could be vacuous: finding no files, or no guarded sites either.

    The guarded count comes from `_scan_repo`, the same traversal the sweep runs, so a walk that
    never reaches a `JoinedStr` fails here regardless of what `ALLOWED` holds.
    """
    targets = _targets(ROOT)
    assert len(targets) >= 8, [path.name for path in targets]
    assert all(path.is_file() for path in targets)
    names = {path.relative_to(ROOT).as_posix() for path in targets}
    assert {"workbench/cli/discover.py", "workbench/readout/render.py"} <= names

    # 21 at the time of writing. A floor, not an equality, so adding a guarded print is not a test
    # failure -- but losing most of them, or losing the walk, is.
    assert _scan_repo().guarded >= 15, _scan_repo().guarded

    # And a floor on the field set, which was the last way left to make this module green while
    # sweeping almost nothing: `_string_fields()` narrowed to the six names the four ALLOWED rows
    # and the guarded floor happen to need left all 22 tests passing, with `reason`,
    # `strategy_note`, `rationale`, `brief`, `client` and `sponsor_principal` silently no longer
    # swept. 19 fields across the twelve models today. Found by the review of #76.
    assert len(_string_fields()) >= 15, sorted(_string_fields())


def test_f_strings_are_the_only_interpolation_idiom() -> None:
    """The assumption the sweep rests on, and the three ways round it that are refused.

    An f-string sweep says nothing about `"%s" % value`, `"{}".format(value)` or
    `"prefix: " + value`. None appears in these modules today; this fails if one arrives, so the
    sweep is extended rather than silently bypassed.

    It is **not** a completeness proof, and the review of #76 was right to say the earlier
    docstring overclaimed. A template held in a module constant and interpolated through either
    idiom still passes, as does `" ".join([...])` over model text. Those are reachable and
    unreached; what this test buys is that the *common* ways to build a line without an f-string
    cannot be used in a swept module without someone noticing.
    """
    fields = _string_fields()
    offenders = []
    for path in _targets(ROOT):
        tree = _parse(path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix())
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
            # Concatenation of a string literal with a model field: `"x: " + dropped.reason`
            # builds a line exactly as an f-string would, and the sweep does not see it.
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                sides = (node.left, node.right)
                literal = any(
                    isinstance(side, ast.Constant) and isinstance(side.value, str) for side in sides
                )
                model = any(
                    isinstance(inner, ast.Attribute) and inner.attr in fields
                    for side in sides
                    for inner in ast.walk(side)
                )
                if literal and model:
                    offenders.append(f"{path.name}:{node.lineno} str concatenation")
    assert not offenders, (
        "a line built without an f-string in a module the sweep covers; extend the sweep: "
        f"{offenders}"
    )


def test_models_are_all_listed() -> None:
    """`MODELS` is explicit, so a model added to the store, the coordinator or the source library
    is invisible to the sweep until someone lists it. This is what makes forgetting that fail.

    All three modules, not two: `MODELS` imports `SourceRef` and `SourceText` from
    `core/sources.py`, and the first version of this test scanned only the store and the
    coordinator -- so a new dataclass in `sources.py` was green. Found by the review of #76.
    """
    from workbench.coordinator import coordinator as coordinator_module
    from workbench.core import sources as sources_module
    from workbench.core import store as store_module

    #: Out of scope, with the reason. Held to the same bar as `ALLOWED`: a one-word excuse here
    #: would let a real model be waved past by moving its name into this dict.
    not_data = {
        "_Attempt": "Coordinator-internal bookkeeping for one subagent attempt. Never rendered, "
        "never stored, and not reachable from any output path.",
    }
    for name, reason in not_data.items():
        assert len(reason) >= 40, (name, reason)
        assert reason.strip().endswith("."), (name, reason)

    defined = set()
    for module in (store_module, coordinator_module, sources_module):
        for name in dir(module):
            value = getattr(module, name)
            if (
                dataclasses.is_dataclass(value)
                and isinstance(value, type)
                and value.__module__ == module.__name__
            ):
                defined.add(name)
    listed = {cls.__name__ for cls in MODELS}
    # The scan has to actually find the models, or this test passes against an empty set.
    assert listed <= defined, sorted(listed - defined)
    assert len(defined) >= len(MODELS)
    missing = sorted(defined - listed - set(not_data))
    assert not missing, (
        "dataclasses in the store, coordinator or source library that MODELS does not cover -- add "
        f"them to MODELS, or to `not_data` with a reason: {missing}"
    )


@pytest.mark.parametrize("key", sorted(ALLOWED))
def test_every_allowance_carries_a_reason(key: tuple[str, str, str]) -> None:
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
    is pinned to its four names, each resolved to a callable and each shown to strip -- a rename in
    `readout/text.py` fails here instead of silently emptying the sweep.
    """
    from workbench.cli import discover as discover_module
    from workbench.cli import http as http_module
    from workbench.readout import text as text_module

    assert frozenset({"safe_token", "one_line", "_one_line", "_token"}) == GUARDS
    guards = (
        text_module.safe_token,
        text_module.one_line,
        discover_module._one_line,
        http_module._token,
    )
    assert all(callable(guard) for guard in guards)
    assert {guard.__name__ for guard in guards} == GUARDS
    # And each really does strip: a "guard" that returned its input unchanged would make the whole
    # sweep decorative. A carriage return and an escape sequence through each.
    hostile = "a\r\x1b[2Jb"
    for guard in guards:
        cleaned = guard(hostile)
        assert "\r" not in cleaned and "\x1b" not in cleaned, guard.__name__
        assert "\n" not in cleaned, guard.__name__


def _sweep_gaps(root: Path, excused: Mapping[str, str]) -> tuple[list[str], list[str]]:
    """`(missing, stale)` for a tree: writers the sweep does not cover, and rows that excuse none.

    **Taking the root and the table as arguments is the point of #83.** Before it, this relation
    was inline in `test_every_writer_is_swept` against `ROOT` and `WRITERS_OUT_OF_SCOPE`, and both
    halves were vacuous: `_targets()` already covers every writer in the repo, so `excusable` was
    empty, and the table was empty too. Measured in the #80 round-3 review and again at the head
    of #83: deleting the `missing` assertion left the module at **25 passed**, and so did deleting
    the `stale` one. The check worked; nothing held the check's own definition of passing, which is
    the shape `_scan`'s and `_writers`' docstrings were written about. Now production calls
    `_sweep_gaps(ROOT, WRITERS_OUT_OF_SCOPE)` and the sabotage tests call it against a temp tree.

    `missing` is the writers that are neither swept nor excused -- a new top-level package
    (`workbench/exporter/`) is the realistic arrival, since `_targets()`' `rglob` reaches a new
    *subpackage* of `cli` or `readout` but nothing outside them.

    `stale` is rows that excuse nothing. The excusable set subtracts the **swept** writers rather
    than only the detected ones, which keeps the drift path closed: a row added for a new package,
    `_targets()` later extended to cover it, and the row living on excusing a module that is swept
    anyway. Measured in the #80 re-review -- a row for `cli/demo.py`, a live writer already inside
    `_targets()`, left the module at 25 passed.
    """
    swept = {path.relative_to(root).as_posix() for path in _targets(root)}
    excusable = set(_writers(root)) - swept
    return sorted(excusable - set(excused)), sorted(set(excused) - excusable)


def _table_complaints(excused: Mapping[str, str], *, bound: int) -> list[str]:
    """Why a `WRITERS_OUT_OF_SCOPE`-shaped table fails its bar, one complaint per fault.

    The same #83 treatment as `_sweep_gaps`, for the same reason: held against the module's own
    empty table, the reason bar never ran a loop iteration and the bound could not fail at one to
    three rows. Measured at the head of #83: deleting the reason loop left the module at 25 passed,
    and so did lowering the bound to 1. The bound was not *entirely* inert -- a bound of `-1` does
    fail against zero rows -- but that is not a mutation anyone makes, which is why the comment on
    the table called it doubly latent rather than live.

    Returns a list rather than asserting, so a caller can assert emptiness and a sabotage test can
    assert *which* fault was named. The reasons are literals in this module, never parsed input, so
    building a message from one is not the leak shape `core/errors.py` is written against.
    """
    complaints: list[str] = []
    if len(excused) > bound:
        complaints.append(f"table of {len(excused)} row(s) is over its bound of {bound}")
    for name in sorted(excused):
        reason = excused[name]
        stripped = reason.strip()
        if len(reason) < 40:
            complaints.append(f"{name}: reason is shorter than 40 characters")
        if not stripped.endswith("."):
            complaints.append(f"{name}: reason does not end in a full stop")
        # The "as above" clause too, or "the same bar as `ALLOWED`" is one assertion short.
        if stripped.lower().startswith("as "):
            complaints.append(f"{name}: reason defers with an 'as ...' clause")
    return complaints


def test_every_writer_is_swept() -> None:
    """The `MODELS` treatment for `_targets()`: a new writer fails until swept or excused (#78).

    Every module under `workbench/` that prints, touches `sys.stdout`/`sys.stderr` or is named
    `render*` must be in `_targets()` or in `WRITERS_OUT_OF_SCOPE` with a reason -- a reason that
    meets the bar, on a row that still excuses an unswept writer, in a table under its bound.

    **A thin caller, since #83.** Every guarantee it states lives in `_sweep_gaps` or
    `_table_complaints`, and each is exercised against a temp tree and a synthetic table by the
    sabotage tests below. Before that, all four were assertions that could only fail if someone
    changed the repo: this test's own definition of passing was held by nothing, which is what the
    #80 round-3 review measured and #83 closed.

    The relation refuses one arguably-legitimate row: a documentary one for a writer `_writers`
    cannot see (`import sys as s`). That row is inert either way, and its home is `_writers`' own
    "what it cannot see" docstring, not a table of sweep exemptions.
    """
    missing, stale = _sweep_gaps(ROOT, WRITERS_OUT_OF_SCOPE)
    assert not stale, (
        "WRITERS_OUT_OF_SCOPE rows that excuse nothing -- the module no longer writes output, no "
        f"longer exists, or is already swept by `_targets()`; drop the row: {stale}"
    )
    assert not missing, (
        "modules that write output but are not swept by test_print_guard -- they are outside "
        "`_targets()`; extend it, or add them to WRITERS_OUT_OF_SCOPE with a reason: "
        f"{missing}"
    )
    complaints = _table_complaints(WRITERS_OUT_OF_SCOPE, bound=WRITERS_OUT_OF_SCOPE_MAX)
    assert not complaints, complaints


#: The tree the `_sweep_gaps` sabotages are measured against: one writer `_targets()` sweeps
#: (under `cli/`), one it does not (a new top-level package, the arrival `rglob` cannot reach),
#: and one non-writer, so a relation that simply returned every module would fail too.
_SABOTAGE_TREE = {
    "workbench/cli/shown.py": 'def f(x):\n    print(f"{x}")\n',
    "workbench/exporter/dump.py": 'def f(x):\n    print(f"{x}")\n',
    "workbench/exporter/quiet.py": "def f(x):\n    return x\n",
}

_GOOD_REASON = "A reason long enough to clear the forty-character bar, ending in a full stop."


def _plant(root: Path, files: Mapping[str, str]) -> None:
    for relative, source in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")


def test_the_sweep_gap_relation_names_a_writer_outside_the_sweep(tmp_path: Path) -> None:
    """The sabotage #83 asked for: a writer in a new top-level package, and it must be **named**.

    This is what `test_every_writer_is_swept`'s headline assertion could not do. Planting a module
    under `workbench/` and observing the failure is how #78 was verified by hand, and by the
    reviewer twice, but no test did it -- so deleting the assertion left the module at 25 passed.
    Now the relation is exercised directly and the assertion above is a thin caller of it.

    `quiet.py` is in the tree so that a relation returning every module, rather than every
    *writer*, fails here instead of passing.
    """
    _plant(tmp_path, _SABOTAGE_TREE)

    missing, stale = _sweep_gaps(tmp_path, {})

    assert missing == ["workbench/exporter/dump.py"], missing
    assert stale == [], stale


def test_the_sweep_gap_relation_accepts_an_excusing_row_and_names_a_dead_one(
    tmp_path: Path,
) -> None:
    """The other three states of the same relation, each against the same planted tree.

    The `cli/shown.py` case is the #80 re-review's drift path, which is the reason `excusable`
    subtracts the swept writers and not merely the detected ones: a row for a module that is
    already inside `_targets()` excuses nothing, and before #83 it left the module at 25 passed.
    """
    _plant(tmp_path, _SABOTAGE_TREE)

    # A row that does excuse the unswept writer: nothing missing, nothing stale.
    missing, stale = _sweep_gaps(tmp_path, {"workbench/exporter/dump.py": _GOOD_REASON})
    assert (missing, stale) == ([], []), (missing, stale)

    # A row for a writer that IS swept -- excuses nothing, so it is stale.
    missing, stale = _sweep_gaps(tmp_path, {"workbench/cli/shown.py": _GOOD_REASON})
    assert stale == ["workbench/cli/shown.py"], stale
    assert missing == ["workbench/exporter/dump.py"], missing

    # A row for a module that does not exist at all -- likewise stale.
    _, stale = _sweep_gaps(tmp_path, {"workbench/gone.py": _GOOD_REASON})
    assert stale == ["workbench/gone.py"], stale


@pytest.mark.parametrize(
    ("table", "bound", "expected"),
    [
        ({}, 3, []),
        ({"a.py": _GOOD_REASON}, 3, []),
        (
            {"a.py": "Too short, but ends in a full stop."},
            3,
            ["a.py: reason is shorter than 40 characters"],
        ),
        (
            {"a.py": "A reason long enough to clear the forty-character bar but unpunctuated"},
            3,
            ["a.py: reason does not end in a full stop"],
        ),
        (
            {"a.py": "As above, which defers instead of giving a reason of its very own here."},
            3,
            ["a.py: reason defers with an 'as ...' clause"],
        ),
        (
            {"a.py": _GOOD_REASON, "b.py": _GOOD_REASON},
            1,
            ["table of 2 row(s) is over its bound of 1"],
        ),
    ],
    ids=["empty", "good", "short", "unpunctuated", "defers", "over-bound"],
)
def test_the_reason_bar_and_the_bound_judge_a_synthetic_table(
    table: dict[str, str], bound: int, expected: list[str]
) -> None:
    """The three table guarantees, no longer latent on an empty table (#83).

    Measured at the head of #83, against the module's own empty `WRITERS_OUT_OF_SCOPE`: deleting
    the reason loop left the module at 25 passed, and so did lowering the bound to 1. A loop over
    an empty table runs no iterations and `0 <= 1` holds, so neither could fail on a real
    mutation. Fed a table with rows, both do.

    The `empty` and `good` cases hold the inverse: a bar that complains when **nothing** is wrong.
    `if not complaints: complaints.append(...)` fails `[empty]`, `[good]` and the caller -- and with
    those two cases removed it fails the caller alone, so inside this test they are the only thing
    holding it.

    They are **not** what catches a bar that complains about everything, which an earlier draft of
    this docstring and of #83's PR body both claimed. Measured: seeding a constant complaint fails
    7, and still fails 5 with `[empty]` and `[good]` removed, because the assertion compares the
    complaint list by **equality** rather than emptiness -- so each fault case rejects a spurious
    extra complaint on its own. Recorded rather than quietly corrected, since the claim was wrong
    in the module whose whole purpose is to hold claims to the assertion bar.
    """
    assert _table_complaints(table, bound=bound) == expected


def test_the_writer_detector_names_new_modules(tmp_path: Path) -> None:
    """The sabotage, run through `_writers` -- the function production uses.

    Gap 1 (a subpackage) and gap 2 (a new top-level package) are different holes, and `rglob` over
    `cli` and `readout` covers only the first, so both are planted. A `render*` module with no
    print, a `sys.stderr` writer and a clean module cover the other branches.
    """
    files = {
        "workbench/cli/views/show.py": 'def show(x):\n    print(f"{x}")\n',
        "workbench/exporter/dump.py": 'def dump(x):\n    print(f"{x}")\n',
        "workbench/exporter/render_html.py": "def build() -> str:\n    return ''\n",
        "workbench/other/err.py": "import sys\n\ndef f(x):\n    sys.stderr.write(x)\n",
        "workbench/other/alias.py": "from sys import stdout\n",
        "workbench/other/clean.py": "def f(x):\n    return x\n",
    }
    for relative, source in files.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
    cache = tmp_path / "workbench/cli/__pycache__/junk.py"
    cache.parent.mkdir(parents=True)
    cache.write_text("print(1)\n", encoding="utf-8")

    assert _writers(tmp_path) == [
        "workbench/cli/views/show.py",
        "workbench/exporter/dump.py",
        "workbench/exporter/render_html.py",
        "workbench/other/alias.py",
        "workbench/other/err.py",
    ]


def test_the_writer_detector_reads_the_repo() -> None:
    """A floor, so the subset test cannot pass while the detector finds nothing.

    Seven at the time of writing: the six writers under `workbench/cli/` (`__init__`, `demo`,
    `discover`, `http`, `readout`, `sources`) and `workbench/readout/render.py`.
    """
    found = _writers(ROOT)
    assert "workbench/cli/discover.py" in found
    assert "workbench/readout/render.py" in found
    assert len(found) >= 7, found


def test_the_target_walk_reaches_subpackages_and_skips_caches(tmp_path: Path) -> None:
    """`_targets`' own walk, against a tree -- the subpackage half of its docstring (#88).

    That docstring promises that "a module in a *subpackage* of either (`workbench/cli/views/`) is
    swept too", and names it a partial fix for one of two gaps. (It said "`rglob`" where the calls
    are `glob` with an explicit `**`; #88 corrected that wording in the same change, so this
    paragraph no longer quotes it.) #83 closed the other gap (a new
    top-level package) with `_sweep_gaps` and its sabotages. **This half was held by nothing.**
    Measured on `main`, before this test existed -- *not* at this branch's head, where the same
    mutation fails: narrowing both globs from `**/*.py` to `*.py`, so no subpackage is swept at
    all, left the module at 33 passed and the suite at 530 passed, 3 skipped -- green, because no
    subpackage exists under `cli/` or `readout/` today. A future
    `workbench/cli/views/show.py` would have been silently unswept with the docstring still
    promising otherwise.

    `test_the_sweep_actually_reads_the_repo` cannot hold it either: its floors (>= 8 targets, the
    two named files) are all satisfied by the top-level modules alone.

    Both packages get a subpackage, since the two globs are separate expressions and one could
    lose its `**` while the other kept it. The other three things the walk does are pinned here
    too, and they divide: **the two filters were held by nothing at all**, the scoping was already
    held elsewhere.

    - `__pycache__` is excluded, and `is_file()` drops a path matching `*.py` that is a
      **directory** -- which `glob` alone does not do. Measured on `main`: dropping either leaves
      the module at 33 passed, because on the real tree neither removes anything (17 paths before
      and after each). So these two were held by nothing, anywhere.
      The planted cache sits inside the subpackage, but that placement is **not** pinned: the #91
      review measured all six mutations caught identically with it at the top level, since the
      filter tests the whole path's `parts`. Recorded because an earlier draft gave the placement
      a reason it does not have.
    - A non-`.py` file is not a target, and neither is a module outside `cli/` and `readout/`.
      **Neither was unheld**, and a previous draft of this docstring said both were. But the two
      halves are held *differently*, which is the distinction that matters in this module, and the
      #91 review had to read the failure messages rather than the counts to see it:

      The **outside-package** half is held deliberately -- widening both globs to
      `workbench/**/*.py` fails **5** pre-existing tests, and both `_sweep_gaps` sabotages fail by
      assertion (`AssertionError: [] == ['workbench/exporter/dump.py']`) against a planted tree.

      The **extension** half is held only incidentally, and `notes.txt` is what makes this test
      the thing that holds it. Widening both globs to `**/*` fails **4** pre-existing tests plus
      this one, and the 4 fail because `workbench/cli/exam_coverage.txt` does not parse -- not
      because anything asserts the rule. **Delete that data file and all 4 go green** (measured
      post-#92: 1 failed, 35 passed, the survivor being this test), because
      `workbench/readout/fixtures/acme-readout.json` is a valid Python literal and is then swept
      in silence. So the extension rule rests on the *contents* of files nobody has connected to
      this guard -- which is why `notes.txt`, which asserts it directly and depends on no file's
      contents, is the hold.

      #92 changed the failure, not the hold. Those 4 used to be bare `SyntaxError: invalid syntax`
      out of `ast.py` from **two independent parse sites**: making `_scan` tolerant left
      `test_f_strings_are_the_only_interpolation_idiom` failing anyway, since it ran its own
      `ast.parse` (re-measured on `main` for the #93 review: 2 failed, 32 passed -- that test and
      #88's plant, which fails under any `_scan` tolerance). There is now one site, `_parse`, and
      all 4 fail with an `AssertionError` naming the file, the `SyntaxError` chained;
      `test_every_parse_of_a_swept_file_goes_through_the_parse_helper` asserts that the site count
      stays at one. "Held" everywhere else in this module means a test asserts it, and a guard
      that fires only because something unrelated fails to parse is the nearest cousin of one that
      cannot fire -- so this is still the half most worth pinning here, and it is `notes.txt` that
      pins it.

      Both plants are load-bearing **within this test**, per the #91 review: `notes.txt` is the
      only plant making this test catch a glob widened to `**/*`, and `coordinator/outside.py` the
      only one making it catch a glob widened to `workbench/**/*.py`. (That first mutation was
      called "narrowed to `*`" in the #91 review and in an earlier draft here. It is a
      widening -- `*` matches more than `*.py`, not less.)

    The exact sorted list rather than a set, so the order `_scan_repo` walks in is pinned as well.
    """
    files = {
        "workbench/cli/top.py": 'def f(x):\n    print(f"{x}")\n',
        "workbench/cli/views/show.py": 'def f(x):\n    print(f"{x}")\n',
        "workbench/cli/views/__pycache__/junk.py": "print(1)\n",
        "workbench/cli/notes.txt": "not python\n",
        "workbench/readout/top.py": "def f(x):\n    return x\n",
        "workbench/readout/parts/bit.py": "def f(x):\n    return x\n",
        "workbench/coordinator/outside.py": 'def f(x):\n    print(f"{x}")\n',
    }
    _plant(tmp_path, files)
    # A *directory* whose name matches `*.py`: `glob` yields it, and only `is_file()` drops it.
    (tmp_path / "workbench/cli/adirectory.py").mkdir()

    assert [path.relative_to(tmp_path).as_posix() for path in _targets(tmp_path)] == [
        "workbench/cli/top.py",
        "workbench/cli/views/show.py",
        "workbench/readout/parts/bit.py",
        "workbench/readout/top.py",
    ]


def _syntax_error_for(source: str) -> SyntaxError:
    """The `SyntaxError` that `source` raises, reached **through `_parse`** and its chain.

    Through `_parse` rather than `ast.parse` for one reason: a helper that parsed directly would
    itself be the second parse site that
    `test_every_parse_of_a_swept_file_goes_through_the_parse_helper` exists to forbid, and would
    fail it. Which is the rule working.

    Nothing about `source` reaches the message below -- it is parsed input, and the test that uses
    this helper is about exactly that habit.
    """
    try:
        _parse(source, "workbench/cli/notes.txt")
    except AssertionError as exc:
        cause = exc.__cause__
        assert isinstance(cause, SyntaxError), "`_parse` should chain the SyntaxError it caught"
        return cause
    raise AssertionError("a source expected not to parse parsed cleanly")


def test_a_target_that_is_not_python_is_named_not_crashed() -> None:
    """`_parse` turns a parse failure into a diagnosis that names the file (#92).

    Two halves, and the second is the one this repo keeps relearning:

    - It **names the file** and raises `AssertionError`, so a widened glob reads as a finding
      rather than as a `SyntaxError` from `ast.py:52` with no path in it. Mutation: returning
      `ast.parse(source)` without the `try` fails this on the exception type.
    - It **does not repeat anything the parse error carries**. `SyntaxError` has `.text`, the
      offending source line, and `.msg`; an error message assembled out of parsed input is the
      defect this repo has now found on six routes, and a swept file is input even though we wrote
      it. Nothing secret is in our own source today -- the point is that the habit is what fails
      safely when the input is someone else's.

      **Two cases, because one fixture cannot see both leaks.** The #93 review found this: with
      only the `def {marker}(:` source, `exc.msg` is the constant `"invalid syntax"` and carries
      no token, so `marker not in message` was blind to an `exc.msg` leak -- appending `{exc.msg}`
      left this test green while the docstring claimed it pinned "both halves". It really can
      carry parsed input: `f"{x!<token>}"` gives
      `msg == "f-string: invalid conversion character '<token>': ..."`, the whole token verbatim.
      So the second case parses that, and the mutations now both bite: appending `{exc.text}`
      fails on case one, appending `{exc.msg}` fails on case two.

    And the helper has to still parse real Python, or every sweep assertion above it would be
    satisfied by a function that always raises.
    """
    marker = "zzUNPARSEABLEMARKERzz"
    #: Each source puts the marker somewhere a different `SyntaxError` attribute would carry it:
    #: the first only in `.text` (`.msg` is the bare "invalid syntax"), the second in `.msg` too,
    #: as an invalid f-string conversion character. Asserted here rather than in a comment, since
    #: a fixture whose leak is unreachable is a guard that cannot fail.
    leaky_sources = (f"def {marker}(:\n", f'f"{{x!{marker}}}"\n')
    for source in leaky_sources:
        with pytest.raises(AssertionError) as caught:
            _parse(source, "workbench/cli/notes.txt")
        message = str(caught.value)

        assert "workbench/cli/notes.txt" in message
        assert "not valid Python" in message
        assert marker not in message, (
            f"the diagnosis repeats what the parse error carries, which is parsed input: {message}"
        )
        assert isinstance(caught.value.__cause__, SyntaxError), (
            "the SyntaxError should be chained, so -v still shows where the parse failed"
        )

    #: The fixtures have to differ in the way the paragraph above says, or the second case is a
    #: copy of the first and the `exc.msg` mutation goes back to being invisible. Both halves are
    #: asserted, because the #93 re-review found the `msg` half alone is not enough: a fixture one
    #: degraded to `f"# {marker}\ndef g(:\n"` keeps `carried == [False, True]` and leaves it inert
    #: for the `.text` leak it exists to cover, with this comment still claiming otherwise.
    errors = [_syntax_error_for(source) for source in leaky_sources]
    carried_in_msg = [marker in (error.msg or "") for error in errors]
    carried_in_text = [marker in (error.text or "") for error in errors]
    assert carried_in_msg == [False, True], (
        "the two sources must differ in whether `SyntaxError.msg` carries the marker, or this "
        f"test cannot see both leaks: {carried_in_msg}"
    )
    assert carried_in_text == [True, True], (
        "both sources must carry the marker in `SyntaxError.text`, or the case whose `.text` lost "
        f"it is inert for the leak it is named for: {carried_in_text}"
    )

    parsed = _parse("x = 1\n", "workbench/cli/top.py")
    assert isinstance(parsed, ast.Module)
    assert len(parsed.body) == 1


def test_every_parse_of_a_swept_file_goes_through_the_parse_helper() -> None:
    """One parse site, asserted -- the half of #92 that a docstring cannot hold.

    `_parse`'s value is that there is nowhere else to fix. Before #92 there were three sites and a
    tolerance added at one left two others failing (re-measured: 2 failed, 32 passed). Nothing
    stopped a fourth from being added, and a reader had no way to know the sites were supposed to
    agree.

    So this reads *this module's own source* and asserts where `ast.parse` is called from. The one
    excused site is `test_is_guarded_discriminates`, which parses an **expression string from its
    own parameters** (`mode="eval"`) and never touches a file -- it has no path to name and no
    input but its own table.

    A list, not a set: a second bare call inside an already-listed function would be invisible in a
    set, and the #93 review confirmed that choice catches a parse hidden in a *nested* `def
    _parse`. Mutations that fail this: restoring `ast.parse` in `_scan`, `_writers` or
    `test_f_strings_are_the_only_interpolation_idiom`; adding a new file-parsing helper that parses
    directly. A detector that found nothing fails it too -- the expected list is non-empty.

    **What it cannot see**, stated rather than implied -- four spellings, each measured in a #93
    review with every gate still green: `compile(source, relative, "exec", ast.PyCF_ONLY_AST)`,
    which is the same parse under another name; `import ast as astmod` then `astmod.parse`; and
    `from ast import parse` then a bare `parse(...)` -- that last only when the import sits in
    isort order, since otherwise ruff's `I001` catches it, which is luck rather than a guard. A
    fourth, from the re-review: a module-level or local alias, `_p = ast.parse` then `_p(source)`.
    (`getattr(ast, "parse")(source)` is *not* a gap, but only because ruff's `B009` refuses it.) The
    detector matches `ast.parse` by name, exactly the limitation `GUARDS` and `_writers` have one
    level up. Widening it to every plausible spelling would trade a readable rule for a
    not-quite-complete one; what holds here is that a reviewer who sees any of those four in a
    diff knows this test is the thing being routed around. A fifth, `_n = "parse"` then
    `getattr(ast, _n)(source)`, is the same alias gap wearing `getattr`: `B009` fires only on a
    constant attribute.
    """
    source = Path(__file__).read_text(encoding="utf-8")
    tree = _parse(source, Path(__file__).name)
    where = _function_at(tree)
    sites = [
        where.get(node.lineno, "<module>")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "parse"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "ast"
    ]

    assert sorted(sites) == ["_parse", "test_is_guarded_discriminates"], (
        "every parse of a swept file must go through `_parse`, so there is one place to fix and "
        f"one message to read (#92); found calls to ast.parse in: {sorted(sites)}"
    )

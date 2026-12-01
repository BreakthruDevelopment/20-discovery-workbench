"""One test per source-library rule, including the manifest refusal and a symlink out of the root.

The symlink fixture is built here, at test time: the committed pack contains no symlinks (spec,
20.3), so the escape case has no fixture to inherit and must be constructed.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.conftest import ACME, ACME_QUOTE, Fixture
from workbench.core.errors import (
    InvalidInput,
    SourceOutsideRoot,
    SourceRefused,
    SourceUnreadable,
)
from workbench.core.sources import ALLOWED_SUFFIXES, MIN_QUOTE_CHARS, SourceLibrary

CLERK = "interviews/ap-clerk.md"


def _library(
    root: Path, *, engagement_id: str = ACME, file_cap: int = 4_096, run_cap: int = 16_384
) -> SourceLibrary:
    return SourceLibrary(
        root, engagement_id=engagement_id, max_file_bytes=file_cap, max_run_bytes=run_cap
    )


# ---- the index ----------------------------------------------------------------------------


def test_the_index_lists_only_text_documents(fixture: Fixture) -> None:
    paths = [ref.path for ref in fixture.acme_library.list_documents()]
    assert paths == ["interviews/ap-clerk.md", "systems-inventory.csv"]


def test_the_index_is_sorted_and_deterministic(fixture: Fixture) -> None:
    first = fixture.acme_library.list_documents()
    second = _library(fixture.config.engagement_sources_root(ACME)).list_documents()
    assert first == second
    assert [ref.path for ref in first] == sorted(ref.path for ref in first)


def test_the_index_carries_sizes_and_digests(fixture: Fixture) -> None:
    (clerk,) = [r for r in fixture.acme_library.list_documents() if r.path == CLERK]
    body = (fixture.config.engagement_sources_root(ACME) / CLERK).read_bytes()
    assert clerk.bytes == len(body)
    assert len(clerk.sha256) == 64
    assert clerk.readable is True


def test_a_missing_tree_is_an_empty_library(tmp_path: Path) -> None:
    """The second seeded engagement has no committed pack; an empty index is the honest answer."""
    assert _library(tmp_path / "absent").list_documents() == []


def test_an_undecodable_file_is_listed_as_unreadable(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "broken.txt").write_bytes(b"\xff\xfe not utf-8")
    (ref,) = _library(root).list_documents()
    assert ref.readable is False
    assert ref.unread_reason is not None


# ---- the manifest and the extension allowlist ---------------------------------------------


def test_the_manifest_is_refused(fixture: Fixture) -> None:
    with pytest.raises(SourceRefused):
        fixture.acme_library.read("manifest.json")


def test_the_manifest_is_absent_from_the_index(fixture: Fixture) -> None:
    assert all("manifest" not in ref.path for ref in fixture.acme_library.list_documents())


def test_a_manifest_with_a_served_extension_is_still_refused(tmp_path: Path) -> None:
    """The stem refusal is the second of two independent guards: `.md` passes the allowlist."""
    root = tmp_path / "pack"
    root.mkdir()
    (root / "manifest.md").write_text("the answer key\n", encoding="utf-8")
    library = _library(root)
    with pytest.raises(SourceRefused):
        library.read("manifest.md")
    assert library.list_documents() == []


def test_the_generator_script_is_refused(fixture: Fixture) -> None:
    with pytest.raises(SourceRefused):
        fixture.acme_library.read("generate.py")


def test_an_answer_key_under_another_name_is_refused(tmp_path: Path) -> None:
    """The allowlist, tested through a name `REFUSED_STEMS` does not cover.

    `manifest.json` is refused twice over -- by its stem and by its extension -- so neither
    of the manifest tests above can say which rule did it, and `.json` could be added to
    `ALLOWED_SUFFIXES` with the whole suite still green (issue #56). The exposure is a
    future pack carrying `facts.json` or `answers.json` beside the evidence: the answer key
    under a name the stem rule has never heard of.
    """
    # The whole set, not just `.json`: a positive allowlist is only as good as its
    # narrowness, and naming one suffix left `.yml` a survivor. Widening it should be a
    # decision somebody makes here, in this test, and not a line in a constant.
    assert frozenset({".md", ".txt", ".csv"}) == ALLOWED_SUFFIXES
    root = tmp_path / "pack"
    root.mkdir()
    # Two structured formats, so the behavioural half of this test is not specific to the one
    # the constant check above already names.
    (root / "facts.json").write_text('{"planted": ["manual matching"]}\n', encoding="utf-8")
    (root / "facts.yaml").write_text("planted:\n  - manual matching\n", encoding="utf-8")
    (root / "evidence.md").write_text("# evidence\n\nSomething said once.\n", encoding="utf-8")
    library = _library(root)
    assert [ref.path for ref in library.list_documents()] == ["evidence.md"]
    for key in ("facts.json", "facts.yaml"):
        with pytest.raises(SourceRefused):
            library.read(key)


# ---- the root -----------------------------------------------------------------------------


def test_a_parent_traversal_is_refused(fixture: Fixture) -> None:
    with pytest.raises(SourceOutsideRoot):
        fixture.acme_library.read("../northwind-ar/ar-notes.md")


def test_an_absolute_path_is_refused(fixture: Fixture) -> None:
    with pytest.raises(SourceOutsideRoot):
        fixture.acme_library.read("/etc/hostname")


def test_a_symlink_out_of_the_root_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("a document that is not this engagement's evidence\n", encoding="utf-8")
    root = tmp_path / "pack"
    root.mkdir()
    (root / "escape.md").symlink_to(outside)
    with pytest.raises(SourceOutsideRoot):
        _library(root).read("escape.md")


def test_a_symlink_out_of_the_root_is_absent_from_the_index(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("not this engagement's evidence\n", encoding="utf-8")
    root = tmp_path / "pack"
    root.mkdir()
    (root / "escape.md").symlink_to(outside)
    (root / "real.md").write_text("evidence\n", encoding="utf-8")
    assert [ref.path for ref in _library(root).list_documents()] == ["real.md"]


def test_a_symlink_inside_the_root_is_served(tmp_path: Path) -> None:
    """The check is on where a path lands, not on whether a link was involved."""
    root = tmp_path / "pack"
    root.mkdir()
    (root / "real.md").write_text("evidence inside the root\n", encoding="utf-8")
    (root / "alias.md").symlink_to(root / "real.md")
    assert _library(root).read("alias.md").text == "evidence inside the root\n"


def test_an_empty_or_padded_path_is_refused(fixture: Fixture) -> None:
    for candidate in ("", " ", f" {CLERK}", f"{CLERK} "):
        with pytest.raises(InvalidInput):
            fixture.acme_library.read(candidate)


def test_a_nul_byte_in_a_path_is_refused(fixture: Fixture) -> None:
    with pytest.raises(InvalidInput):
        fixture.acme_library.read("interviews/ap\x00-clerk.md")


def test_a_missing_document_inside_the_root_is_unreadable(fixture: Fixture) -> None:
    with pytest.raises(SourceUnreadable):
        fixture.acme_library.read("interviews/absent.md")


def test_a_directory_is_refused(fixture: Fixture) -> None:
    with pytest.raises(SourceRefused):
        fixture.acme_library.read("interviews")


# ---- the byte caps ------------------------------------------------------------------------


def test_a_whole_document_is_served_untrimmed(fixture: Fixture) -> None:
    served = fixture.acme_library.read(CLERK)
    assert served.truncated is False
    assert served.unread_reason is None
    assert ACME_QUOTE in served.text


def test_the_per_file_cap_trims_and_states_why(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "long.md").write_text("x" * 500, encoding="utf-8")
    served = _library(root, file_cap=100).read("long.md")
    assert len(served.text) == 100
    assert served.truncated is True
    assert served.unread_reason is not None
    assert "per-file" in served.unread_reason


def test_the_per_run_cap_trims_and_states_why(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "a.md").write_text("a" * 100, encoding="utf-8")
    (root / "b.md").write_text("b" * 100, encoding="utf-8")
    library = _library(root, file_cap=1_000, run_cap=150)
    assert library.read("a.md").truncated is False
    second = library.read("b.md")
    assert len(second.text) == 50
    assert second.truncated is True
    assert second.unread_reason is not None
    assert "per-run" in second.unread_reason


def test_an_exhausted_per_run_cap_serves_nothing_and_says_so(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "a.md").write_text("a" * 100, encoding="utf-8")
    (root / "b.md").write_text("b" * 100, encoding="utf-8")
    library = _library(root, file_cap=1_000, run_cap=100)
    library.read("a.md")
    third = library.read("b.md")
    assert third.text == ""
    assert third.truncated is True
    assert third.unread_reason is not None


def test_a_trim_inside_a_multibyte_character_does_not_fail(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "accents.md").write_text("éééééé", encoding="utf-8")
    served = _library(root, file_cap=5).read("accents.md")
    assert served.text == "éé"
    assert served.truncated is True


def test_a_nonpositive_cap_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InvalidInput):
        SourceLibrary(tmp_path, engagement_id=ACME, max_file_bytes=0, max_run_bytes=10)


def test_a_library_is_rooted_at_one_named_engagement(tmp_path: Path) -> None:
    with pytest.raises(InvalidInput):
        SourceLibrary(tmp_path, engagement_id="  ", max_file_bytes=10, max_run_bytes=10)


# ---- verify_quote -------------------------------------------------------------------------


def test_a_verbatim_quote_verifies(fixture: Fixture) -> None:
    assert fixture.acme_library.verify_quote(CLERK, ACME_QUOTE) is True


def test_a_fabricated_quote_does_not_verify(fixture: Fixture) -> None:
    assert (
        fixture.acme_library.verify_quote(
            CLERK, "Matching is fully automated and has been since 2019."
        )
        is False
    )


def test_a_reworded_quote_does_not_verify(fixture: Fixture) -> None:
    """Whitespace is not collapsed and case is not folded: rewording is not quoting."""
    assert fixture.acme_library.verify_quote(CLERK, ACME_QUOTE.replace(" ", "  ")) is False
    assert fixture.acme_library.verify_quote(CLERK, ACME_QUOTE.upper()) is False


def test_a_quote_shorter_than_the_floor_is_refused(fixture: Fixture) -> None:
    with pytest.raises(InvalidInput):
        fixture.acme_library.verify_quote(CLERK, "the")
    assert MIN_QUOTE_CHARS > 3


def test_an_overlong_quote_is_refused(fixture: Fixture) -> None:
    with pytest.raises(InvalidInput):
        fixture.acme_library.verify_quote(CLERK, "x" * 5_000)


def test_verify_quote_ignores_the_byte_caps(tmp_path: Path) -> None:
    """A quote is checked against the document, not against what a subagent was shown."""
    root = tmp_path / "pack"
    root.mkdir()
    tail = "The exception queue was decommissioned in March and never replaced."
    (root / "long.md").write_text(("x" * 500) + "\n" + tail + "\n", encoding="utf-8")
    library = _library(root, file_cap=50, run_cap=50)
    assert library.read("long.md").truncated is True
    assert library.verify_quote("long.md", tail) is True


def test_verify_quote_refuses_a_path_outside_the_root(fixture: Fixture) -> None:
    with pytest.raises(SourceOutsideRoot):
        fixture.acme_library.verify_quote("../northwind-ar/ar-notes.md", ACME_QUOTE)


def test_verify_quote_refuses_the_manifest(fixture: Fixture) -> None:
    with pytest.raises(SourceRefused):
        fixture.acme_library.verify_quote("manifest.json", "planted_facts manual three-way")


def test_crlf_line_endings_do_not_defeat_a_quote(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "dos.md").write_bytes(b"A sentence split\r\nover two lines of evidence.\r\n")
    assert _library(root).verify_quote("dos.md", "A sentence split\nover two lines") is True


# ---- regressions from the first review round ------------------------------------------------


def test_a_document_id_carries_its_engagement(fixture: Fixture) -> None:
    from workbench.core.sources import document_id

    assert document_id("acme-p2p", "a.md") != document_id("northwind-ar", "a.md")


def test_a_document_id_is_injective_over_separators() -> None:
    """Collapsing `/` and `.` into `-` made `a/b.md` and `a--b.md` the same id."""
    from workbench.core.sources import document_id

    paths = ["a/b.md", "a--b.md", "x.y.md", "x-y.md", "a/b/c.md", "a--b--c.md"]
    ids = [document_id(ACME, path) for path in paths]
    assert len(set(ids)) == len(paths)


def test_a_symlink_named_like_a_document_cannot_surface_the_manifest(tmp_path: Path) -> None:
    """`_entries` screened the link's own name, `_resolve` the resolved one: a link named
    `notes.md` pointing at `manifest.json` was listed with the manifest's real size and digest."""
    root = tmp_path / "pack"
    root.mkdir()
    (root / "manifest.json").write_text('{"planted_facts": ["the answer key"]}\n', encoding="utf-8")
    (root / "notes.md").symlink_to(root / "manifest.json")
    library = _library(root)
    assert library.list_documents() == []
    with pytest.raises(SourceRefused):
        library.read("notes.md")


def test_a_symlinked_directory_component_out_of_the_root_is_refused(tmp_path: Path) -> None:
    """The variant people get wrong: the escape is a directory, not the file."""
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "notes.md").write_text("another engagement's evidence entirely\n", encoding="utf-8")
    root = tmp_path / "pack"
    root.mkdir()
    (root / "linked").symlink_to(outside, target_is_directory=True)
    library = _library(root)
    with pytest.raises(SourceOutsideRoot):
        library.read("linked/notes.md")
    assert library.list_documents() == []


# ---- regressions from the second review round -----------------------------------------------


def _make_unreadable(path: Path) -> bool:
    """Make `path` unreadable to this process, or report that it cannot be done here."""
    import os

    path.chmod(0o000)
    return not os.access(path, os.R_OK)


def test_an_unreadable_file_is_listed_not_raised(tmp_path: Path) -> None:
    """A raw `OSError` out of `list_documents` killed `wb sources list` and `wb discover` at step
    one, as a traceback, and its message carries the absolute filesystem path."""
    root = tmp_path / "pack"
    root.mkdir()
    (root / "locked.md").write_text("evidence nobody can read\n", encoding="utf-8")
    (root / "fine.md").write_text("evidence anyone can read\n", encoding="utf-8")
    if not _make_unreadable(root / "locked.md"):
        pytest.skip("this process can read a mode-000 file (running as root)")
    refs = {ref.path: ref for ref in _library(root).list_documents()}
    assert refs["locked.md"].readable is False
    assert refs["locked.md"].unread_reason is not None
    assert refs["fine.md"].readable is True


def test_reading_an_unreadable_file_raises_a_workbench_error(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    secret = root / "locked.md"
    secret.write_text("evidence nobody can read\n", encoding="utf-8")
    if not _make_unreadable(secret):
        pytest.skip("this process can read a mode-000 file (running as root)")
    library = _library(root)
    for call in (
        lambda: library.read("locked.md"),
        lambda: library.verify_quote("locked.md", "x" * 20),
    ):
        with pytest.raises(SourceUnreadable) as refusal:
            call()
        assert refusal.value.category.value == "business"
        # The message must not carry the absolute path: errors.py states refusals never do.
        assert str(root) not in str(refusal.value)


def test_an_unreadable_root_is_an_empty_index(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "fine.md").write_text("evidence\n", encoding="utf-8")
    root.chmod(0o000)
    try:
        import os

        if os.access(root, os.R_OK):
            pytest.skip("this process can read a mode-000 directory (running as root)")
        assert _library(root).list_documents() == []
    finally:
        root.chmod(0o755)


def test_a_read_reports_the_requested_documents_id_not_its_targets(tmp_path: Path) -> None:
    """`read()` returned the symlink *target*'s id, so it disagreed with the index and a claim
    built from a subagent's own read was refused by the per-question citation check."""
    from workbench.core.sources import document_id

    root = tmp_path / "pack"
    root.mkdir()
    (root / "notes.md").write_text("evidence inside the root\n", encoding="utf-8")
    (root / "alias.md").symlink_to(root / "notes.md")
    served = _library(root).read("alias.md")
    assert served.path == "alias.md"
    assert served.doc_id == document_id(ACME, "alias.md")


def test_a_normalised_path_reports_the_normalised_id(tmp_path: Path) -> None:
    from workbench.core.sources import document_id

    root = tmp_path / "pack"
    (root / "interviews").mkdir(parents=True)
    (root / "interviews" / "a.md").write_text("evidence\n", encoding="utf-8")
    served = _library(root).read("interviews/./a.md")
    assert served.path == "interviews/a.md"
    assert served.doc_id == document_id(ACME, "interviews/a.md")


def test_a_served_name_pointing_at_a_refused_target_is_refused(tmp_path: Path) -> None:
    """Both names are screened on a read, not only on a listing."""
    root = tmp_path / "pack"
    root.mkdir()
    (root / "manifest.json").write_text('{"planted_facts": []}\n', encoding="utf-8")
    (root / "notes.md").symlink_to(root / "manifest.json")
    with pytest.raises(SourceRefused):
        _library(root).read("notes.md")


def test_an_os_error_on_a_read_becomes_a_workbench_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deterministic form of the two tests above, which skip when the process is root: the
    `OSError` is injected, so the mapping is proved on every machine and in CI either way."""

    def deny(self: Path) -> bytes:
        raise OSError(13, "Permission denied", str(self))

    root = tmp_path / "pack"
    root.mkdir()
    (root / "notes.md").write_text("evidence\n", encoding="utf-8")
    library = _library(root)
    monkeypatch.setattr(Path, "read_bytes", deny)
    with pytest.raises(SourceUnreadable) as refusal:
        library.read("notes.md")
    assert str(root) not in str(refusal.value)
    with pytest.raises(SourceUnreadable):
        library.verify_quote("notes.md", "a quote long enough to pass the floor")
    # And a listing degrades to "unreadable" rather than raising.
    (ref,) = library.list_documents()
    assert ref.readable is False
    assert ref.unread_reason is not None
    assert str(root) not in ref.unread_reason


# ---- regressions from the third review round ------------------------------------------------


def test_a_symlink_loop_is_a_workbench_error_not_a_runtime_error(tmp_path: Path) -> None:
    """`Path.resolve(strict=False)` converts ELOOP to `RuntimeError`, not `OSError`, so catching
    `OSError` alone left the whole hole open: a raw escape, the absolute path in the message, and
    a lost batch of claims (`_quote_checks_out` catches only `WorkbenchError`)."""
    root = tmp_path / "pack"
    root.mkdir()
    (root / "loop.md").symlink_to(root / "loop.md")
    library = _library(root)
    for call in (
        lambda: library.read("loop.md"),
        lambda: library.verify_quote("loop.md", "a quote long enough to pass the floor"),
    ):
        with pytest.raises(SourceUnreadable) as refusal:
            call()
        assert str(root) not in str(refusal.value)
        assert "loop.md" not in str(refusal.value)


def test_a_symlink_loop_does_not_break_the_index(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    (root / "loop.md").symlink_to(root / "loop.md")
    (root / "real.md").write_text("evidence\n", encoding="utf-8")
    assert [ref.path for ref in _library(root).list_documents()] == ["real.md"]


def test_a_looping_root_is_a_workbench_error(tmp_path: Path) -> None:
    looping = tmp_path / "looping"
    looping.symlink_to(looping)
    with pytest.raises(SourceUnreadable):
        SourceLibrary(looping, engagement_id=ACME, max_file_bytes=100, max_run_bytes=100)


def test_the_factory_derives_the_root_and_the_label_together(fixture: Fixture) -> None:
    from workbench.core.sources import SourceLibrary as Library

    library = Library.for_engagement(fixture.config, ACME)
    assert library.engagement_id == ACME
    assert library.root == fixture.config.engagement_sources_root(ACME).resolve()


def test_verify_quote_has_no_caller_outside_the_two_rules() -> None:
    """Pin `verify_quote`'s call sites, which are its real access control.

    Its docstring says the bool return is not the defence: the defence is that no caller lets a
    requester choose the document or ask about a quote of its own, and each of the three below
    keeps that for a reason specific to it. A fourth caller is not necessarily wrong, but it is a
    decision about an oracle and must not arrive as a side effect of some other change -- which is
    what this test exists to prevent. #19 was filed because the docstring had drifted to naming one
    caller when there were three; a count in prose is what drifts, so the count lives here.

    Read from source rather than by patching the method: a monkeypatched counter would see only the
    call sites some test happens to exercise, and the ones that matter are the ones nobody ran.
    Parsed rather than grepped, because `.verify_quote(` appears in prose too -- this test's own
    docstring is one -- and a phantom caller is as bad as a missed one. It collects every
    `verify_quote` **attribute**, not only a call, so binding the method and calling it later
    (`checker = library.verify_quote`) counts as the call site it is.

    **What it does and does not catch**, measured by sabotage rather than assumed:

    * A fourth shipped caller: **caught**.
    * A *removed* caller: **caught**, which is the direction worth having -- deleting
      `evidence.py`'s re-check, 20.5's central provenance rule, drops the module out of the set.
      Two tests in `test_readout_provenance.py` catch that sabotage as well, so this test is a
      second line there rather than the only one.
    * A caller added as `getattr(library, "verify" + "_quote")(...)`: **not caught**. The name
      exists only as a string, so no `verify_quote` attribute appears in the syntax tree. A
      deliberate limit -- catching it needs an import graph, and nobody writes that line by
      accident, which is all this test claims to stop. Note the asymmetry: hiding an *existing*
      call that way is still caught, because its module drops out of the expected set.

    It reads only `workbench/`. The two other non-test modules in the tree
    (`scripts/coverage_map.py`, `sources/acme-p2p/generate.py`) hold neither a store nor a library,
    so a call from either could not resolve a path under `assert_can` in the first place.
    """
    package = Path(__file__).resolve().parent.parent / "workbench"
    modules = sorted(package.rglob("*.py"))
    assert modules, "no modules found: the test would pass by finding nothing"
    callers = set()
    for module in modules:
        tree = ast.parse(module.read_text(encoding="utf-8"), filename=str(module))
        for node in ast.walk(tree):
            # Any attribute access, not just a call: `checker = library.verify_quote` reaches the
            # method as surely as calling it on the spot. The definition in `core/sources.py` is a
            # `FunctionDef`, not an attribute, so the method's own module does not self-register.
            if isinstance(node, ast.Attribute) and node.attr == "verify_quote":
                callers.add(module.relative_to(package).as_posix())
    assert callers == {
        # Writes the `verified` flag; the only caller that sees a model's proposed quote, bounded
        # at MAX_FINDINGS per question by the coordinator's tool surface, not by the store.
        "core/store.py",
        # Re-checks a stored quote before synthesis reads it (20.5's provenance rule).
        "readout/evidence.py",
        # `wb trace`, re-checking a stored quote for a human.
        "cli/readout.py",
    }


def test_a_bounded_read_charges_the_run_cap_for_what_it_served(tmp_path: Path) -> None:
    """The run cap is spent by delivered characters, not by the prefix the byte caps allowed.

    #12, from Codex's finding on #4: `read()` charged for every byte it served, and
    `ReadDocumentTool` then trimmed that text again to the subagent's share, so the shared run cap
    paid for text no specialist ever saw. Codex's own example is the second half of this test.
    """
    root = tmp_path / "pack"
    root.mkdir()
    (root / "big.md").write_text("x" * 3_000, encoding="utf-8")
    library = _library(root, file_cap=3_000, run_cap=3_000)

    served = library.read("big.md", max_chars=500)
    assert len(served.text) == 500
    # The charge, which is the whole point: 500, not the 3,000 the byte caps would have allowed.
    assert library.bytes_served == 500
    assert library.run_bytes_remaining == 2_500
    # And the trim is stated rather than silent, and attributed to the caller's allowance.
    assert served.truncated is True
    assert served.allowance_trimmed is True
    assert served.unread_reason is not None
    assert "read allowance" in served.unread_reason


def test_six_bounded_readers_do_not_exhaust_a_run_cap_they_cannot_spend(tmp_path: Path) -> None:
    """Codex's arithmetic, as a test: six specialists, a 120,000-byte document each, a 400,000-byte
    run cap, and at most 20,000 characters delivered to any of them.

    Before #12 the fourth read exhausted the cap (3 x 120,000 = 360,000 charged, 40,000 left) and
    the fifth and sixth specialists were served nothing at all, although the six together could
    receive at most 120,000 characters. Now the charge is 6 x 20,000.
    """
    root = tmp_path / "pack"
    root.mkdir()
    for n in range(6):
        (root / f"doc-{n}.md").write_text("x" * 120_000, encoding="utf-8")
    library = _library(root, file_cap=120_000, run_cap=400_000)

    delivered = [library.read(f"doc-{n}.md", max_chars=20_000) for n in range(6)]

    assert [len(one.text) for one in delivered] == [20_000] * 6
    assert all(one.allowance_trimmed for one in delivered)
    assert library.bytes_served == 120_000
    assert library.run_bytes_remaining == 280_000


def test_a_read_allowance_below_one_character_is_refused(tmp_path: Path) -> None:
    """A caller with nothing left to spend must answer from its own budget, not read the file.

    Zero would otherwise serve nothing, charge nothing and still read from disk -- a request that
    cannot be honoured looking like one that was.
    """
    root = tmp_path / "pack"
    root.mkdir()
    (root / "a.md").write_text("evidence\n", encoding="utf-8")
    library = _library(root)
    for refused in (0, -1):
        with pytest.raises(InvalidInput):
            library.read("a.md", max_chars=refused)
    assert library.bytes_served == 0


def test_an_unbounded_read_charges_only_the_text_it_returns(tmp_path: Path) -> None:
    """No `max_chars`, and the charge is still the delivered text rather than the bytes read.

    A CRLF document loses one byte per line to newline normalisation. Charging for the bytes on
    disk would spend the run cap on carriage returns that were never handed to anyone.
    """
    root = tmp_path / "pack"
    root.mkdir()
    (root / "crlf.md").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    library = _library(root)
    served = library.read("crlf.md")
    assert served.text == "one\ntwo\nthree\n"
    assert served.allowance_trimmed is False
    assert library.bytes_served == len("one\ntwo\nthree\n")  # 14, not the 17 bytes on disk


def test_a_multibyte_document_is_charged_in_bytes_not_characters(tmp_path: Path) -> None:
    """The run cap is a **byte** cap under a **character** allowance, and the charge respects that.

    Counting the allowance in characters while charging in bytes is the deliberate asymmetry in
    `read()`: a caller's budget is what it will put in front of a model, which is characters, but
    the run cap bounds bytes. With an ASCII fixture the two are the same number, so an ASCII-only
    suite cannot tell them apart -- a charge of `len(text)` instead of `len(text.encode())` passed
    every other test here. A CJK document is where it shows: three bytes a character.

    It also records the consequence, which is real and conservative: a CJK pack buys about a third
    the delivered text per byte of run cap. That is unchanged by #12 and is the safe direction.
    """
    root = tmp_path / "pack"
    root.mkdir()
    (root / "cjk.md").write_text("中" * 40_000, encoding="utf-8")  # 40,000 chars, 120,000 bytes
    # A visible margin on the per-file cap, so the allowance is plainly what trims: at exactly
    # 120,000 the test would be non-binding only by the strictness of one `>`.
    library = _library(root, file_cap=200_000, run_cap=400_000)

    served = library.read("cjk.md", max_chars=20_000)

    assert len(served.text) == 20_000  # characters, as the caller asked
    assert library.bytes_served == 60_000  # bytes, as the cap counts
    assert library.run_bytes_remaining == 340_000
    # And it is the allowance that trimmed, not a byte cap -- the neighbours assert this too.
    assert served.allowance_trimmed is True
    assert served.unread_reason == (
        "trimmed to the first 20000 characters by the caller's read allowance"
    )


def test_the_allowance_counts_characters_the_caller_is_actually_handed(tmp_path: Path) -> None:
    """Normalise newlines *before* the allowance trim, not after.

    The other order looks equivalent and is not: it would count CR bytes that are about to
    disappear against the caller's allowance, so a CRLF document would hand back fewer characters
    than were asked for -- about one fewer per line. Reversing the two lines passed every other
    test here, because the CRLF fixture passes no `max_chars` and the bounded fixtures hold no
    CRLF; this is the intersection.
    """
    root = tmp_path / "pack"
    root.mkdir()
    (root / "crlf.md").write_bytes(b"line\r\n" * 500)  # 3,000 bytes, 2,500 characters once LF
    library = _library(root, file_cap=120_000, run_cap=400_000)

    served = library.read("crlf.md", max_chars=1_000)

    assert len(served.text) == 1_000  # exactly the allowance, not 1,000 less one CR per line
    assert "\r" not in served.text
    assert library.bytes_served == 1_000
    assert served.allowance_trimmed is True
    assert served.unread_reason == (
        "trimmed to the first 1000 characters by the caller's read allowance"
    )

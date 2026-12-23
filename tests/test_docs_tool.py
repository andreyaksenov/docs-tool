"""Unit and fixture-based integration tests for docs_tool.py.

Run with:
    python3 -m unittest discover -s tests
or a single case:
    python3 -m unittest tests.test_docs_tool.ImagesOrphanedTests

Integration tests build a throwaway Antora tree under a tempdir and point
docs_tool's module-level EN_MODULES_ROOT/RU_MODULES_ROOT at it (the same
technique used ad hoc against scratch fixtures throughout development),
instead of running against this repo's real content -- that keeps them
independent of whatever docs currently exist here.
"""
import contextlib
import http.server
import io
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import docs_tool as dt


class FixtureTestCase(unittest.TestCase):
    """Base class: a fresh empty Antora tree per test, with docs_tool's
    roots pointed at it. Restores real state in tearDown so tests can run
    in any order without leaking into each other or into a real repo."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_test_")
        self.root = Path(self._tmpdir)
        self._orig_en = dt.EN_MODULES_ROOT
        self._orig_ru = dt.RU_MODULES_ROOT
        self._orig_external = dt.EXTERNAL_COMPONENTS
        self._orig_external_warning = dt._EXTERNAL_ROOT_WARNING_SHOWN
        self._orig_page_filter = dt._PAGE_FILTER
        self._orig_glossary = dt.GLOSSARY
        self._orig_links = (dt.LINK_TIMEOUT, dt.LINK_OFFLINE, dt.LINK_ALLOW_DOMAINS,
                            dt.LINK_CACHE_PATH, dt._probe_url,
                            dt.LINK_INSECURE, dt.LINK_SHOW_UNVERIFIED)
        dt.EN_MODULES_ROOT = self.root / "en" / "modules"
        dt.RU_MODULES_ROOT = self.root / "ru" / "modules"
        dt.EXTERNAL_COMPONENTS = {}
        dt._EXTERNAL_ROOT_WARNING_SHOWN = False
        dt._PAGE_FILTER = None
        dt._L10N_PAIR_ISSUES_REPORTED.clear()
        dt.GLOSSARY = {}
        dt.LINK_OFFLINE = False
        dt.LINK_ALLOW_DOMAINS = set()
        dt.NOFOLLOW_EXEMPT_HOSTS = set(dt.DEFAULT_NOFOLLOW_EXEMPT_HOSTS)
        dt.LINK_INSECURE = False
        dt.LINK_SHOW_UNVERIFIED = False
        dt.LINK_CACHE_PATH = None
        dt._OWN_COMPONENT_NAME_CACHE.clear()

    def tearDown(self):
        dt.EN_MODULES_ROOT = self._orig_en
        dt.RU_MODULES_ROOT = self._orig_ru
        dt.EXTERNAL_COMPONENTS = self._orig_external
        dt._EXTERNAL_ROOT_WARNING_SHOWN = self._orig_external_warning
        dt._PAGE_FILTER = self._orig_page_filter
        dt._L10N_PAIR_ISSUES_REPORTED.clear()
        dt.GLOSSARY = self._orig_glossary
        (dt.LINK_TIMEOUT, dt.LINK_OFFLINE, dt.LINK_ALLOW_DOMAINS,
         dt.LINK_CACHE_PATH, dt._probe_url,
         dt.LINK_INSECURE, dt.LINK_SHOW_UNVERIFIED) = self._orig_links
        dt._OWN_COMPONENT_NAME_CACHE.clear()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def write(self, rel_path: str, content: str = "") -> Path:
        """Write a file relative to the fixture root (e.g.
        "en/modules/ROOT/pages/index.adoc"), creating parent dirs."""
        p = self.root / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def antora_yml(self, lang: str, name: str, version: str = "1.0"):
        self.write(f"{lang}/antora.yml", f"name: {name}\nversion: '{version}'\n")

    @staticmethod
    def run_check(check_fn, *args, **kwargs):
        """Runs a check_*() function with stdout and stderr captured,
        returning (ok, output_text) instead of letting findings print to
        the real terminal. Both streams are merged: some advisory output
        (the unchecked-component note, the glossary fallback) goes to
        stderr, and a test asserting on it shouldn't have to care which."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            ok = check_fn(*args, **kwargs)
        return ok, buf.getvalue()


class PathFormattingTests(unittest.TestCase):
    def test_default_output_preserves_relative_locations(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            location = dt._format_location(Path("ru/modules/ROOT/pages/page.adoc"), 43, 7)
        self.assertEqual(location, "ru/modules/ROOT/pages/page.adoc:43:7")

    def test_jetbrains_python_run_uses_absolute_file_urls(self):
        path = Path("ru/modules/ROOT/pages/page.adoc")
        with mock.patch.dict(os.environ, {"PYCHARM_HOSTED": "1"}, clear=True):
            location = dt._format_location(path, 43, 7)
        self.assertEqual(location, f"{path.resolve().as_uri()}:43:7")

    def test_explicit_override_enables_file_urls(self):
        path = Path("ru/modules/ROOT/pages/page.adoc")
        with mock.patch.dict(os.environ, {"DOCS_TOOL_IDE_LINKS": "1"}, clear=True):
            location = dt._format_location(path, 43)
        self.assertEqual(location, f"{path.resolve().as_uri()}:43")


class ResolveModuleRefTests(unittest.TestCase):
    """Unit tests for _resolve_module_ref -- no filesystem needed."""

    def setUp(self):
        self.roots = {"ROOT": Path("en/modules/ROOT"), "how-to": Path("en/modules/how-to")}

    def test_sibling_module_resolves(self):
        result = dt._resolve_module_ref("how-to", "page.adoc", self.roots, "en")
        self.assertEqual(result, (Path("en/modules/how-to"), "page.adoc"))

    def test_unregistered_external_component_is_none(self):
        result = dt._resolve_module_ref("ADCM", "ROOT:page.adoc", self.roots, "en")
        self.assertIsNone(result)

    def test_registered_external_component_resolves_its_module(self):
        external = {"en": {"ROOT": Path("/tmp/adcm/en/modules/ROOT")}}
        try:
            dt.EXTERNAL_COMPONENTS = {"ADCM": external}
            result = dt._resolve_module_ref("ADCM", "ROOT:page.adoc", self.roots, "en")
            self.assertEqual(result, (Path("/tmp/adcm/en/modules/ROOT"), "page.adoc"))
        finally:
            dt.EXTERNAL_COMPONENTS = {}

    def test_registered_external_component_defaults_to_root_module(self):
        external = {"en": {"ROOT": Path("/tmp/adcm/en/modules/ROOT")}}
        try:
            dt.EXTERNAL_COMPONENTS = {"ADCM": external}
            result = dt._resolve_module_ref("ADCM", "page.adoc", self.roots, "en")
            self.assertEqual(result, (Path("/tmp/adcm/en/modules/ROOT"), "page.adoc"))
        finally:
            dt.EXTERNAL_COMPONENTS = {}

    def test_self_qualified_own_name_resolves_like_unqualified(self):
        """image::ADB:how-to:page.adoc[] written inside this repo's own
        content (docs-adcm's real-world image::ADCM:ROOT:...[] pattern)
        must resolve the same as the unqualified how-to:page.adoc form."""
        result = dt._resolve_module_ref("ADB", "how-to:page.adoc", self.roots, "en", own_name="ADB")
        self.assertEqual(result, (Path("en/modules/how-to"), "page.adoc"))

    def test_own_name_mismatch_is_still_unresolved(self):
        result = dt._resolve_module_ref("ADCM", "ROOT:page.adoc", self.roots, "en", own_name="ADB")
        self.assertIsNone(result)


class ParseIncludeAttrsTests(unittest.TestCase):
    def test_no_attrs_means_whole_file(self):
        tags, negated, whole_file = dt._parse_include_attrs("")
        self.assertEqual((tags, negated, whole_file), (set(), set(), True))

    def test_leveloffset_only_is_still_whole_file(self):
        tags, negated, whole_file = dt._parse_include_attrs("leveloffset=+1")
        self.assertTrue(whole_file)
        self.assertEqual(tags, set())

    def test_single_tag(self):
        tags, negated, whole_file = dt._parse_include_attrs("tag=intro")
        self.assertEqual(tags, {"intro"})
        self.assertFalse(whole_file)

    def test_tags_list_with_negation(self):
        tags, negated, whole_file = dt._parse_include_attrs("tags=parent;!child")
        self.assertEqual(tags, {"parent"})
        self.assertEqual(negated, {"child"})
        self.assertFalse(whole_file)

    def test_wildcard_tags_means_whole_file(self):
        tags, negated, whole_file = dt._parse_include_attrs("tags=**")
        self.assertTrue(whole_file)

    def test_double_quoted_tag_value_drops_the_quotes(self):
        """Asciidoctor accepts tag="x" like tag=x; the quotes are not part
        of the name (docs-adh writes ~250 includes this way)."""
        tags, negated, whole_file = dt._parse_include_attrs('tag="external-zookeeper"')
        self.assertEqual(tags, {"external-zookeeper"})
        self.assertFalse(whole_file)

    def test_single_quoted_tag_value_drops_the_quotes(self):
        tags, _, _ = dt._parse_include_attrs("tag='intro'")
        self.assertEqual(tags, {"intro"})

    def test_quoted_tags_list_is_split_on_semicolons(self):
        tags, negated, _ = dt._parse_include_attrs('tags="a;b;!c"')
        self.assertEqual(tags, {"a", "b"})
        self.assertEqual(negated, {"c"})

    def test_negated_single_tag_attribute(self):
        """tag=!x excludes x the same way tags=!x does."""
        tags, negated, whole_file = dt._parse_include_attrs("tag=!cookie-name")
        self.assertEqual(tags, set())
        self.assertEqual(negated, {"cookie-name"})

    def test_quoted_tag_with_other_attributes(self):
        tags, _, _ = dt._parse_include_attrs('tag="x",leveloffset=+1')
        self.assertEqual(tags, {"x"})


class ParseTagRegionsTests(unittest.TestCase):
    def test_simple_region(self):
        lines = ["intro text", "tag::part-01[]", "body", "end::part-01[]", "outro"]
        regions = dt._parse_tag_regions(lines)
        self.assertEqual(regions, [("part-01", 2, 4)])

    def test_nested_regions_pair_by_name_not_stack_order(self):
        """connect.adoc's real part-02-wraps-part-03 pattern: an inner tag
        closes before its outer one, so pairing must match by name, not
        assume strict LIFO order."""
        lines = [
            "tag::outer[]",
            "tag::inner[]",
            "body",
            "end::inner[]",
            "more",
            "end::outer[]",
        ]
        regions = dt._parse_tag_regions(lines)
        self.assertEqual(set(regions), {("inner", 2, 4), ("outer", 1, 6)})


class ScanDelimiterStackTests(unittest.TestCase):
    """Unit tests for _scan_delimiter_stack -- no filesystem needed. Feeds
    plain (file, lineno, text) triples through the stream directly rather
    than via _flatten_delimiter_lines, so these exercise the balancing
    algorithm itself in isolation."""

    @staticmethod
    def stream(lines, file="f.adoc"):
        return [(file, i, l) for i, l in enumerate(lines, 1)]

    def test_balanced_nested_blocks_return_empty(self):
        lines = ["====", "content", "===="]
        self.assertEqual(dt._scan_delimiter_stack(self.stream(lines)), [])

    def test_missing_table_close_is_pinpointed_not_cascaded(self):
        """Regression test for the foreign-tables.adoc bug: a table opened
        with `|===` inside an example block, with no matching `|===`
        before the example block's own `====` closes around it. A naive
        LIFO would treat the mismatched `====` as opening a new nesting
        level and misattribute the imbalance to unrelated, far-away lines;
        this must instead pin the blame on the actual unclosed `|===`."""
        lines = [
            "====",         # 1: open example block
            "[cols=\"1\"]",  # 2
            "|===",         # 3: open table -- never closed
            "cell content",  # 4
            "====",         # 5: closes the example block, table still open
            "====",         # 6: open+close a second, unrelated example block
            "content",      # 7
            "====",         # 8
        ]
        result = dt._scan_delimiter_stack(self.stream(lines))
        self.assertEqual(result, [("|===", "f.adoc", 3)])

    def test_genuine_different_length_nesting_still_balances(self):
        """A 5-equals example block nested inside a 4-equals one (real,
        supported Asciidoctor nesting) must still balance cleanly -- the
        deeper-stack recovery must not fire when the mismatch really is a
        new nesting level, not a bug."""
        lines = ["====", "=====", "inner content", "=====", "outer content", "===="]
        self.assertEqual(dt._scan_delimiter_stack(self.stream(lines)), [])

    def test_opaque_listing_block_content_is_not_mistaken_for_delimiters(self):
        """A `----` separator row inside a psql-style ASCII table shown
        verbatim inside a listing block must not be treated as closing or
        nesting anything; only the exact `----` that opened it can close."""
        lines = ["----", "id | name", "----+------", "1  | a", "----"]
        self.assertEqual(dt._scan_delimiter_stack(self.stream(lines)), [])

    def test_unclosed_delimiter_at_eof_is_still_reported(self):
        lines = ["====", "content"]
        result = dt._scan_delimiter_stack(self.stream(lines))
        self.assertEqual(result, [("====", "f.adoc", 1)])


class ScanDivStackTests(unittest.TestCase):
    """Unit tests for _scan_div_stack -- no filesystem needed. Feeds plain
    (file, lineno, text) triples through the stream directly, the same way
    ScanDelimiterStackTests exercises _scan_delimiter_stack."""

    @staticmethod
    def stream(lines, file="f.adoc"):
        return [(file, i, l) for i, l in enumerate(lines, 1)]

    def test_balanced_div_in_passthrough_returns_empty(self):
        lines = ["++++", '<div class="x">', "++++", "content",
                 "++++", "</div>", "++++"]
        self.assertEqual(dt._scan_div_stack(self.stream(lines)), [])

    def test_div_outside_passthrough_is_ignored(self):
        """AsciiDoc doesn't render this as live HTML -- it's escaped text --
        so an unmatched <div> written as plain prose isn't a finding."""
        lines = ['<div class="x">', "just text, never closed"]
        self.assertEqual(dt._scan_div_stack(self.stream(lines)), [])

    def test_unclosed_div_at_eof_is_reported(self):
        lines = ["++++", '<div class="card-collapse-content">', "++++", "content"]
        result = dt._scan_div_stack(self.stream(lines))
        self.assertEqual(result, [("unclosed", '<div class="card-collapse-content">', "f.adoc", 2)])

    def test_commented_out_closing_passthrough_leaves_div_unclosed(self):
        """Regression test for the cluster-actions.adoc bug: the closing
        `++++`/`</div>`/`++++` block is commented out (AsciiDoc // lines),
        so those lines are just text -- the passthrough never re-closes and
        the earlier <div> is never matched."""
        lines = [
            "++++",                                     # 1: open passthrough
            '<div class="card-collapse-content">',       # 2: open div
            "++++",                                      # 3: close passthrough
            "card body",                                  # 4
            "// ++++",                                    # 5: commented out -- not a real delimiter
            "// </div>",                                   # 6
            "// ++++",                                     # 7
        ]
        result = dt._scan_div_stack(self.stream(lines))
        self.assertEqual(result, [("unclosed", '<div class="card-collapse-content">', "f.adoc", 2)])

    def test_unmatched_closing_div_is_reported(self):
        lines = ["++++", "</div>", "++++"]
        result = dt._scan_div_stack(self.stream(lines))
        self.assertEqual(result, [("unmatched", "</div>", "f.adoc", 2)])

    def test_self_closing_pair_on_one_line_is_balanced(self):
        lines = ["++++", '<div class="glossary-title"></div>', "++++"]
        self.assertEqual(dt._scan_div_stack(self.stream(lines)), [])

    def test_nested_divs_balance(self):
        lines = ["++++", '<div class="outer">', '<div class="inner">',
                 "</div>", "</div>", "++++"]
        self.assertEqual(dt._scan_div_stack(self.stream(lines)), [])

    def test_nested_divs_report_the_one_left_open(self):
        lines = ["++++", '<div class="outer">', '<div class="inner">',
                 "</div>", "++++"]
        result = dt._scan_div_stack(self.stream(lines))
        self.assertEqual(result, [("unclosed", '<div class="outer">', "f.adoc", 2)])

    def test_different_length_passthrough_nests_independently(self):
        lines = ["++++", "+++++", '<div class="x">', "+++++", "</div>", "++++"]
        self.assertEqual(dt._scan_div_stack(self.stream(lines)), [])

    def test_self_closing_div_is_not_unclosed(self):
        """Regression test for the spark-overwrite-commit.adoc false
        positive: a bare `<div/>` (or `<div ... />`) closes itself and has
        no separate </div> anywhere -- must not be reported as unclosed."""
        lines = ["++++", "<div/>", "++++"]
        self.assertEqual(dt._scan_div_stack(self.stream(lines)), [])
        lines = ["++++", '<div class="spacer" />', "++++"]
        self.assertEqual(dt._scan_div_stack(self.stream(lines)), [])


class PagesUnbalancedDivsTests(FixtureTestCase):
    """End-to-end tests for check_pages_unbalanced_divs (MK03), mirroring
    check_pages_unbalanced_delimiters' include-flattening behaviour."""

    def test_balanced_page_is_ok(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc",
                  '++++\n<div class="x">\n++++\ncontent\n++++\n</div>\n++++\n')
        ok, out = self.run_check(dt.check_pages_unbalanced_divs)
        self.assertTrue(ok, out)
        self.assertIn("OK:", out)

    def test_unclosed_div_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc",
                  '++++\n<div class="card-collapse-content">\n++++\ncontent\n')
        ok, out = self.run_check(dt.check_pages_unbalanced_divs)
        self.assertFalse(ok)
        self.assertIn("FILE", out)
        self.assertIn("p.adoc:2: unclosed <div>", out)
        self.assertIn("card-collapse-content", out)

    def test_div_prose_outside_passthrough_is_not_flagged(self):
        """A <div> written as plain prose (a tutorial talking about HTML,
        say) isn't inside a passthrough block, so AsciiDoc never renders it
        as live HTML -- not this rule's concern."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc",
                  "Here is a <div> tag shown as an example, never closed.\n")
        ok, out = self.run_check(dt.check_pages_unbalanced_divs)
        self.assertTrue(ok, out)

    def test_div_closed_across_an_include_boundary_is_not_a_false_positive(self):
        """Mirrors check_pages_unbalanced_delimiters' own rationale: a page
        that opens a <div> and relies on an included partial to close it
        must be balanced against the flattened, actually-rendered document,
        not flagged just because the page file alone looks unclosed."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc",
                  '++++\n<div class="wrap">\n++++\nbody\ninclude::partial$closer.adoc[]\n')
        self.write("en/modules/ROOT/partials/closer.adoc", "++++\n</div>\n++++\n")
        ok, out = self.run_check(dt.check_pages_unbalanced_divs)
        self.assertTrue(ok, out)

    def test_unreached_partial_is_checked_standalone(self):
        """A partial no page's include chain ever reaches is still checked
        on its own, so an unbalanced div in it isn't silently skipped."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", "nothing interesting here\n")
        self.write("en/modules/ROOT/partials/orphan.adoc",
                  '++++\n<div class="x">\n++++\n')
        ok, out = self.run_check(dt.check_pages_unbalanced_divs)
        self.assertFalse(ok)
        self.assertIn("orphan.adoc", out)
        self.assertIn("not reached by any page's includes", out)

    def test_ru_side_is_checked_independently(self):
        self.antora_yml("en", "TEST")
        self.antora_yml("ru", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc",
                  '++++\n<div class="x">\n++++\ncontent\n++++\n</div>\n++++\n')
        self.write("ru/modules/ROOT/pages/p.adoc",
                  '++++\n<div class="x">\n++++\ncontent, never closed\n')
        ok, out = self.run_check(dt.check_pages_unbalanced_divs)
        self.assertFalse(ok, out)
        self.assertIn(str(Path("ru/modules/ROOT/pages/p.adoc")), out)
        self.assertNotIn("en/modules/ROOT/pages/p.adoc:", out)


class PagesLinkTextCommaTests(FixtureTestCase):
    """End-to-end tests for check_pages_link_text_comma (MK04). Regression
    case is the real docs-greengagedb bug: an external link whose display
    text has a comma in it (`[GROUPING SETS, CUBE, and ROLLUP^,opts=
    nofollow]`) gets its text silently truncated by AsciiDoc, which treats
    every comma inside [...] as an attribute separator."""

    def test_comma_in_link_text_is_flagged(self):
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            "See https://www.postgresql.org/docs/12/x.html"
            "[GROUPING SETS, CUBE, and ROLLUP^,opts=nofollow] for details.\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_comma)
        self.assertFalse(ok)
        self.assertIn("p.adoc:1:", out)
        self.assertIn("GROUPING SETS, CUBE, and ROLLUP", out)

    def test_single_comma_before_opts_nofollow_passes(self):
        """The house-style `text^,opts=nofollow` shape has exactly one
        comma and is fine."""
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            "See https://greenplum.org/[Greenplum^,opts=nofollow] for details.\n",
        )
        ok, _ = self.run_check(dt.check_pages_link_text_comma)
        self.assertTrue(ok)

    def test_no_brackets_passes(self):
        self.write("en/modules/ROOT/pages/p.adoc", "See https://greenplum.org/ for details.\n")
        ok, _ = self.run_check(dt.check_pages_link_text_comma)
        self.assertTrue(ok)

    def test_no_comma_in_brackets_passes(self):
        self.write("en/modules/ROOT/pages/p.adoc",
                  "See https://greenplum.org/[Greenplum documentation] for details.\n")
        ok, _ = self.run_check(dt.check_pages_link_text_comma)
        self.assertTrue(ok)

    def test_line_inside_a_listing_block_is_not_scanned(self):
        """A URL shown as literal example text (e.g. documenting this very
        AsciiDoc pitfall) isn't a live link AsciiDoc would actually try to
        render, so it's out of scope, same as check_pages_stray_backticks
        skipping comment/listing-block lines."""
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            "----\n"
            "https://example.com/[Some, Text^,opts=nofollow]\n"
            "----\n",
        )
        ok, _ = self.run_check(dt.check_pages_link_text_comma)
        self.assertTrue(ok)

    def test_ru_side_is_checked_too(self):
        self.write(
            "ru/modules/ROOT/pages/p.adoc",
            "См. https://www.postgresql.org/docs/12/x.html"
            "[GROUPING SETS, CUBE и ROLLUP^,opts=nofollow] для подробностей.\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_comma)
        self.assertFalse(ok)
        self.assertIn(str(Path("ru/modules/ROOT/pages/p.adoc")), out)

    def test_double_quoted_text_with_comma_passes(self):
        """Verified against real Asciidoctor (2.0.26): a comma inside a
        quoted attribute value renders as literal text, not a separator
        -- ["GROUPING SETS, CUBE, and ROLLUP^",opts=nofollow] renders the
        full text with target=_blank intact. Not this check's concern."""
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            'See https://www.postgresql.org/docs/12/x.html'
            '["GROUPING SETS, CUBE, and ROLLUP^",opts=nofollow] for details.\n',
        )
        ok, _ = self.run_check(dt.check_pages_link_text_comma)
        self.assertTrue(ok)

    def test_single_quoted_text_with_comma_passes(self):
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            "See https://www.postgresql.org/docs/12/x.html"
            "['GROUPING SETS, CUBE, and ROLLUP^',opts=nofollow] for details.\n",
        )
        ok, _ = self.run_check(dt.check_pages_link_text_comma)
        self.assertTrue(ok)

    def test_passthrough_wrapped_text_with_comma_passes(self):
        """Verified against real Asciidoctor: ++...++ passthrough also
        protects an embedded comma the same way quoting does."""
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            "See https://www.postgresql.org/docs/12/x.html"
            "[++UNION, CASE, and Related Constructs++^,opts=nofollow] for details.\n",
        )
        ok, _ = self.run_check(dt.check_pages_link_text_comma)
        self.assertTrue(ok)

    def test_comma_outside_the_quoted_span_is_still_flagged(self):
        """A quoted span only protects the comma(s) inside it -- a second,
        unprotected comma elsewhere in the bracket is still real breakage."""
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            'See https://www.postgresql.org/docs/12/x.html'
            '["GROUPING SETS, CUBE^", extra, opts=nofollow] for details.\n',
        )
        ok, out = self.run_check(dt.check_pages_link_text_comma)
        self.assertFalse(ok)
        self.assertIn("p.adoc:1:", out)

    def test_backslash_escaped_comma_is_still_flagged(self):
        """Verified against real Asciidoctor: backslash-escaping a comma
        does not protect it -- matches what the original bug report found
        ("экранирование \\ и кавычки не помогли")."""
        self.write(
            "en/modules/ROOT/pages/p.adoc",
            "See https://www.postgresql.org/docs/12/x.html"
            "[GROUPING SETS\\, CUBE, and ROLLUP^,opts=nofollow] for details.\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_comma)
        self.assertFalse(ok)
        self.assertIn("p.adoc:1:", out)


class PagesLinkTextMarkupTests(FixtureTestCase):
    """ST22 (--link-text-markup): link labels must not carry font styles."""

    def _page(self, body, lang="en"):
        self.antora_yml(lang, "TEST")
        self.write(f"{lang}/modules/ROOT/pages/p.adoc", body)

    def test_reported_xref_monospace_is_flagged(self):
        self._page(
            "If files remain, use "
            "xref:reference/gp_toolkit/gp_check_orphaned_files.adoc"
            "[`gp_toolkit.gp_check_orphaned_files`].\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertFalse(ok)
        self.assertIn("p.adoc:1:", out)
        self.assertIn("gp_toolkit.gp_check_orphaned_files", out)
        self.assertIn("link text contains inline formatting", out)
        self.assertIn("Total: 1 link(s) with formatted text.", out)

    def test_bold_and_italic_labels_are_flagged_for_all_link_forms(self):
        self._page(
            "xref:first.adoc[*First page*]\n"
            "link:https://example.com/docs[_External docs_^,opts=nofollow]\n"
            "https://example.com/reference[**Reference**^,opts=nofollow]\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertFalse(ok)
        self.assertIn("Total: 3 link(s) with formatted text.", out)

    def test_plain_labels_options_identifiers_and_escaped_markers_pass(self):
        self._page(
            "xref:first.adoc[First page]\n"
            "xref:first.adoc[]\n"
            "xref:first.adoc[file_name and 2 * 3 * 4]\n"
            "xref:first.adoc[\\*literal\\* \\_literal\\_ \\`literal\\`]\n"
            "link:https://example.com/docs[External docs^,opts=nofollow]\n"
            "https://example.com/reference[Reference^,opts=nofollow]\n"
            "link:https://example.com/docs[role=docs]\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertTrue(ok, out)

    def test_formatting_in_quoted_label_with_comma_is_flagged(self):
        self._page(
            'link:https://example.com/docs["Read `this`, then continue^",opts=nofollow]\n'
        )
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertFalse(ok)
        self.assertIn("Read `this`, then continue", out)

    def test_nested_inline_macro_is_clean_but_does_not_hide_formatting(self):
        self._page(
            "link:https://example.com/one[gg-icon:github[] Full notes^,opts=nofollow]\n"
            "link:https://example.com/two[gg-icon:github[] Full *notes*^,opts=nofollow]\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertFalse(ok)
        self.assertNotIn("example.com/one", out)
        self.assertIn("example.com/two", out)
        self.assertIn("Total: 1 link(s) with formatted text.", out)

    def test_comments_and_literal_blocks_are_skipped(self):
        self._page(
            "// xref:first.adoc[`First page`]\n"
            "////\nxref:first.adoc[*First page*]\n////\n"
            "----\nlink:https://example.com/docs[_Docs_]\n----\n"
            "....\nhttps://example.com/docs[`Docs`]\n....\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertTrue(ok, out)

    def test_multiline_labels_are_checked_once_at_the_opening_line(self):
        self._page(
            "xref:first.adoc[Read the\n`first page`]\n"
            "https://example.com/docs[\"External\n*documentation*^\",opts=nofollow]\n",
        )
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertFalse(ok)
        self.assertIn("p.adoc:1:", out)
        self.assertIn("p.adoc:3:", out)
        self.assertIn("Total: 2 link(s) with formatted text.", out)

    def test_ru_partials_are_checked(self):
        self.write("ru/modules/ROOT/partials/snippet.adoc", "См. xref:first.adoc[_Первую страницу_].\n")
        ok, out = self.run_check(dt.check_pages_link_text_markup)
        self.assertFalse(ok)
        self.assertIn(str(Path("ru/modules/ROOT/partials/snippet.adoc")), out)


class ExternalLinkAttrsTests(unittest.TestCase):
    """Unit tests for _iter_external_link_attrs / _missing_link_decoration
    -- no filesystem needed."""

    def test_bare_url_with_full_decoration_is_fine(self):
        urls = dt._iter_external_link_attrs("see https://greenplum.org/[Greenplum^, opts=nofollow] docs")
        self.assertEqual(urls, [("https://greenplum.org/", "Greenplum^, opts=nofollow")])
        self.assertIsNone(dt._missing_link_decoration("Greenplum^, opts=nofollow"))

    def test_link_macro_with_full_decoration_is_fine(self):
        urls = dt._iter_external_link_attrs("link:https://x.io/p[Label^,opts=nofollow]")
        self.assertEqual(urls, [("https://x.io/p", "Label^,opts=nofollow")])

    def test_inline_macro_in_link_text_does_not_end_attrs(self):
        line = ('https://github.com/GreengageDB/greengage/releases/tag/7.5.1'
                '[gg-icon:github[] Full notes^,opts=nofollow, role=freakTab]::')
        self.assertEqual(dt._iter_external_link_attrs(line), [
            ('https://github.com/GreengageDB/greengage/releases/tag/7.5.1',
             'gg-icon:github[] Full notes^,opts=nofollow, role=freakTab'),
        ])

    def test_inline_macro_with_attrs_in_link_macro_text(self):
        line = 'link:https://x.io/p[image:icon.svg[Icon] Label^,opts=nofollow]'
        self.assertEqual(dt._iter_external_link_attrs(line), [
            ('https://x.io/p', 'image:icon.svg[Icon] Label^,opts=nofollow'),
        ])

    def test_missing_caret_is_flagged(self):
        self.assertEqual(dt._missing_link_decoration("Label,opts=nofollow"), "missing ^")

    def test_missing_nofollow_is_flagged(self):
        self.assertEqual(dt._missing_link_decoration("Label^"), "missing opts=nofollow")

    def test_missing_both_is_flagged(self):
        self.assertEqual(dt._missing_link_decoration("Label"), "missing ^ and opts=nofollow")

    def test_no_brackets_at_all_is_flagged(self):
        urls = dt._iter_external_link_attrs("see https://bare.example/page here")
        self.assertEqual(urls, [("https://bare.example/page", None)])
        self.assertEqual(dt._missing_link_decoration(None), "no [...] attrs at all")

    def test_image_macro_is_not_mistaken_for_a_bare_link(self):
        """image:https://... is not a hyperlink at all -- must not be
        picked up by the bare-URL sweep just because it lacks 'link:'."""
        self.assertEqual(dt._iter_external_link_attrs('image::https://x.io/p.png[Alt,width=10]'), [])

    def test_caret_inside_link_text_does_not_count(self):
        """A caret that isn't immediately before a comma or end-of-attrs
        is part of the link text, not the target=_blank shorthand."""
        self.assertEqual(dt._missing_link_decoration("2^10 explained"), "missing ^ and opts=nofollow")

    def test_backslash_escaped_bare_url_is_not_a_link(self):
        """Regression test: house style example text like `_\\http://FQDN:8081_`
        was being extracted as a real link needing decoration -- AsciiDoc
        never autolinks it in the first place."""
        self.assertEqual(dt._iter_external_link_attrs(r"looks like: _\http://FQDN:8081_."), [])

    def test_formatting_wrapped_bare_url_is_not_a_link(self):
        self.assertEqual(dt._iter_external_link_attrs("`https://mono.example/x` shown as code"), [])

    def test_backtick_wrapped_embedded_url_does_not_swallow_the_backtick(self):
        """Regression test for the spark-submit-k8s.adoc false positive:
        `` `k8s://https://10.92.14.35`. `` -- the opening backtick isn't
        adjacent to the https:// URL (there's a `k8s://` in between), so
        the formatting-wrap check alone can't catch it; the fix is that
        the URL body itself never captures the closing backtick, so
        _should_probe's private-IP check sees a clean host."""
        urls = dt._iter_external_link_attrs("`k8s://https://10.92.14.35`.")
        self.assertEqual(urls, [("https://10.92.14.35", None)])
        self.assertFalse(dt._should_probe(urls[0][0]))

    def test_xml_attribute_value_is_not_a_link(self):
        """Same nav-first-item.adoc fix, for the style-check's own
        extractor: an inline SVG's xmlns="http://.../svg" isn't a link to
        decorate with ^/opts=nofollow."""
        line = ('* xref:install.adoc[+++<svg xmlns="http://www.w3.org/2000/svg" '
               'width="24"></svg>+++Installation]')
        self.assertEqual(dt._iter_external_link_attrs(line), [])


class ImageAltTests(unittest.TestCase):
    """Unit tests for _image_has_alt -- no filesystem needed."""

    def test_explicit_alt_key(self):
        self.assertTrue(dt._image_has_alt("alt=A screenshot,width=400"))

    def test_positional_alt_text(self):
        self.assertTrue(dt._image_has_alt("A screenshot,width=400"))

    def test_only_key_value_attrs_is_no_alt(self):
        self.assertFalse(dt._image_has_alt("width=400"))

    def test_empty_attrs_is_no_alt(self):
        self.assertFalse(dt._image_has_alt(""))


class HasCaptionAboveTests(unittest.TestCase):
    """Unit tests for _has_caption_above -- no filesystem needed."""

    def test_caption_directly_above(self):
        lines = [".My caption", "image::x.png[Alt]"]
        self.assertTrue(dt._has_caption_above(lines, 1))

    def test_no_caption_is_false(self):
        lines = ["Some intro text.", "image::x.png[Alt]"]
        self.assertFalse(dt._has_caption_above(lines, 1))

    def test_anchor_line_between_caption_and_target_is_skipped(self):
        lines = [".My caption", "[#fig-1]", "image::x.png[Alt]"]
        self.assertTrue(dt._has_caption_above(lines, 2))

    def test_literal_block_delimiter_is_not_a_caption(self):
        lines = ["....", "image::x.png[Alt]"]
        self.assertFalse(dt._has_caption_above(lines, 1))

    def test_numbered_list_item_is_not_a_caption(self):
        lines = [". Do this", "image::x.png[Alt]"]
        self.assertFalse(dt._has_caption_above(lines, 1))

    def test_at_start_of_file_is_false(self):
        self.assertFalse(dt._has_caption_above(["image::x.png[Alt]"], 0))


class PagesLinkNewTabTests(FixtureTestCase):
    def _page(self, body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_own_family_host_needs_new_tab_but_not_nofollow(self):
        """docs-adb's 200 greengagedb.org links carried ^ but no
        opts=nofollow, by house choice."""
        self._page("See https://greengagedb.org/en/docs-gg/current/intro.html[Greengage DB^].\n"
                   "And https://docs.arenadata.io/en/ADB/current/x.html[ADB docs^].\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_own_family_host_still_needs_the_new_tab_marker(self):
        self._page("See https://greengagedb.org/en/home/index.html[Greengage DB].\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("missing ^", out)
        self.assertNotIn("nofollow", out.split("Total")[0].split("(")[-1])

    def test_lookalike_host_is_not_exempt(self):
        self._page("See https://evilgreengagedb.org/x[Evil^] and https://greengagedb.org.attacker.net/x[Evil2^].\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertEqual(out.count("missing opts=nofollow"), 2, out)

    def test_nofollow_exempt_flag_adds_a_host(self):
        self._page("See https://example.org/x[Ex^].\n")
        dt.NOFOLLOW_EXEMPT_HOSTS = set(dt.DEFAULT_NOFOLLOW_EXEMPT_HOSTS) | {"example.org"}
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_configure_adds_to_defaults_and_none_clears_them(self):
        import argparse
        dt._configure_links_from_args(argparse.Namespace(nofollow_exempt=["Extra.org"]))
        self.assertEqual(dt.NOFOLLOW_EXEMPT_HOSTS, set(dt.DEFAULT_NOFOLLOW_EXEMPT_HOSTS) | {"extra.org"})
        dt._configure_links_from_args(argparse.Namespace(nofollow_exempt=["none", "only.org"]))
        self.assertEqual(dt.NOFOLLOW_EXEMPT_HOSTS, {"only.org"})
        dt._configure_links_from_args(argparse.Namespace())
        self.assertEqual(dt.NOFOLLOW_EXEMPT_HOSTS, set(dt.DEFAULT_NOFOLLOW_EXEMPT_HOSTS))

    def test_exempt_host_bare_url_is_still_flagged(self):
        self._page("See https://greengagedb.org/en/home/index.html for details.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)

    def test_fully_decorated_link_is_ok(self):
        self._page("See https://greenplum.org/[Greenplum^,opts=nofollow] docs.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)
        self.assertIn("OK:", out)

    def test_inline_icon_macro_in_link_text_is_ok(self):
        self._page('https://github.com/GreengageDB/greengage/releases/tag/7.5.1'
                   '[gg-icon:github[] Full notes^,opts=nofollow, role=freakTab]::\n')
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_undecorated_link_is_flagged(self):
        self._page("See https://greenplum.org/[Greenplum] docs.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("greenplum.org", out)

    def test_git_remote_with_empty_attrs_is_flagged(self):
        self._page("Clone https://github.com/arenadata/plcontainer.git[]:\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("plcontainer.git", out)
        self.assertIn("missing ^ and opts=nofollow", out)

    def test_decorated_git_remote_is_ok(self):
        self._page("Clone https://github.com/arenadata/plcontainer.git"
                   "[PL/Container repository^,opts=nofollow].\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_xref_is_exempt(self):
        self._page("See xref:other.adoc[Other page] for details.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_link_inside_code_block_is_skipped(self):
        self._page("----\nSee https://bare.example/x\n----\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_placeholder_and_private_host_examples_are_not_flagged(self):
        """Regression test: 'open http://FQDN:PORT in your browser'-style
        instructions were being flagged as undecorated external links --
        borrowing check_links_external's _should_probe filter (private/
        loopback/placeholder hosts) means they're skipped the same way
        the network checker itself skips them."""
        self._page(
            "For example: _\\http://FQDN:8081_.\n"
            "Or directly: http://10.92.40.107:11200 in a browser.\n"
        )
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_backtick_wrapped_embedded_private_ip_is_not_flagged(self):
        self._page("Set `<master>` to `k8s://https://10.92.14.35`.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_real_link_alongside_placeholder_text_is_still_flagged(self):
        """The filtering must not become so broad it silences genuine
        findings sitting on a nearby line."""
        self._page(
            "For example: _\\http://FQDN:8081_.\n"
            "See https://greenplum.org/[Greenplum] for details.\n"
        )
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("greenplum.org", out)

    # --- quoted-text caret / window=_blank (real docs-adpg false positive
    # in combine-queries.adoc: a comma in the link text forces it to be
    # quoted, pushing ^ before the closing quote instead of before the
    # comma) -- verified against real Asciidoctor, see
    # _LINK_TARGET_BLANK_RE/_WINDOW_BLANK_RE. ---

    def test_double_quoted_text_with_trailing_caret_is_ok(self):
        self._page('See https://x.org/p["A, B^",opts=nofollow] docs.\n')
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_single_quoted_text_with_trailing_caret_is_ok(self):
        self._page("See https://x.org/p['A, B^',opts=nofollow] docs.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_window_blank_attribute_is_ok(self):
        self._page('See https://x.org/p["A, B",window=_blank,opts=nofollow] docs.\n')
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_quoted_text_without_caret_is_still_flagged(self):
        self._page('See https://x.org/p["A, B",opts=nofollow] docs.\n')
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("missing ^", out)

    def test_caret_in_the_middle_of_text_is_still_flagged(self):
        """A caret that isn't the trailing character of the whole first
        attribute (quoted or not) doesn't count -- must not be loosened
        by the quote-awareness fix."""
        self._page("See https://x.org/p[A^b,opts=nofollow] docs.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("missing ^", out)

    def test_quoted_text_with_caret_but_no_nofollow_is_still_flagged(self):
        self._page('See https://x.org/p["A, B^"] docs.\n')
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("opts=nofollow", out)

    def test_bare_url_with_no_brackets_is_flagged_as_no_attrs(self):
        self._page("See https://x.org/p docs.\n")
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("no [...] attrs at all", out)

    # --- a link's [...] spanning more than one physical source line (real
    # docs-adpg false positive in known-issues.adoc: a hand-wrapped long
    # line put `^,opts=nofollow]` on the next line) -- verified against
    # real Asciidoctor, see _join_unclosed_link_brackets. ---

    def test_bracket_closing_on_the_next_line_is_ok(self):
        self._page(
            'See https://x.org/p["Some very long issue title here\n'
            '^,opts=nofollow] for details.\n'
        )
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_bracket_closing_a_few_lines_later_is_ok(self):
        self._page(
            'See https://x.org/p["line one\n'
            'line two\n'
            'line three^,opts=nofollow] for details.\n'
        )
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)

    def test_bracket_never_closing_still_reports_no_attrs(self):
        """A genuinely unclosed `[` (not just a hand-wrapped one) must not
        hang or swallow the rest of the file -- capped at
        _LINK_BRACKET_CONTINUATION_LIMIT lines."""
        self._page("See https://x.org/p[unterminated text with no closing bracket\n" * 10)
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("no [...] attrs at all", out)

    def test_blank_line_stops_the_bracket_continuation_search(self):
        """A blank line is a real paragraph boundary -- a `[` left open
        across one must not reach past it looking for a `]`."""
        self._page(
            'See https://x.org/p["unclosed\n'
            "\n"
            "A new paragraph, unrelated, with a closing ] in it.\n"
        )
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertFalse(ok)
        self.assertIn("no [...] attrs at all", out)

    def test_continuation_lines_are_not_scanned_a_second_time(self):
        """The tail of a joined bracket (e.g. `^,opts=nofollow]).`) must
        not itself look like a second, separately-reported link."""
        self._page(
            'See https://x.org/p["line one\n'
            'line two^,opts=nofollow]).\n'
        )
        ok, out = self.run_check(dt.check_pages_link_new_tab)
        self.assertTrue(ok, out)


class PagesXrefOwnProductTests(FixtureTestCase):
    def _page(self, body):
        self.antora_yml("en", "ADH")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_own_product_qualified_xref_is_flagged(self):
        self._page("See xref:ADH:other.adoc[Other page].\n")
        ok, out = self.run_check(dt.check_pages_xref_own_product)
        self.assertFalse(ok)
        self.assertIn("xref:ADH:other.adoc", out)

    def test_unqualified_xref_is_fine(self):
        self._page("See xref:other.adoc[Other page].\n")
        ok, out = self.run_check(dt.check_pages_xref_own_product)
        self.assertTrue(ok, out)

    def test_other_product_xref_is_fine(self):
        self._page("See xref:ADCM:ROOT:other.adoc[Other page].\n")
        ok, out = self.run_check(dt.check_pages_xref_own_product)
        self.assertTrue(ok, out)

    def test_version_pinned_own_product_xref_is_exempt(self):
        self._page("See xref:1.0@ADH:other.adoc[Other page].\n")
        ok, out = self.run_check(dt.check_pages_xref_own_product)
        self.assertTrue(ok, out)


class PagesImageAltTests(FixtureTestCase):
    def _page(self, body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_missing_alt_is_flagged(self):
        self._page(".A screenshot\nimage::x.png[width=400]\n")
        ok, out = self.run_check(dt.check_pages_image_alt)
        self.assertFalse(ok)
        self.assertIn("x.png", out)

    def test_report_shows_the_real_attrs_not_a_fake_empty_bracket(self):
        """Regression test: the report used to always print a hardcoded
        `image::target[]`, which didn't match the real source line at all
        (e.g. actual attrs `[width=30]` printed as `[]`)."""
        self._page(".A screenshot\nimage::x.png[width=30]\n")
        ok, out = self.run_check(dt.check_pages_image_alt)
        self.assertFalse(ok)
        self.assertIn("image::x.png[width=30]", out)
        self.assertNotIn("x.png[]", out)

    def test_positional_alt_is_fine(self):
        self._page(".A screenshot\nimage::x.png[The main screen,width=400]\n")
        ok, out = self.run_check(dt.check_pages_image_alt)
        self.assertTrue(ok, out)


class PagesIconSvgTests(FixtureTestCase):
    """ST20 (--icon-svg). Regression tests for a real feature request:
    an inline image: icon should be .svg, not a raster format -- scoped
    to the inline form only, verified against the real fleet to be a
    clean signal (see check_pages_icon_svg's docstring)."""

    def _page(self, body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_inline_png_icon_is_flagged(self):
        """The real-world case that prompted this check: docs-adh's
        ranger-grey-plus.png, an inline toolbar icon."""
        self._page("Click image:tutorials:adps/ranger-admin/ranger-grey-plus.png[width=24].\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertFalse(ok)
        self.assertIn("ranger-grey-plus.png", out)

    def test_inline_svg_icon_passes(self):
        self._page("Click image:how-to:icons/delete_default.svg[width=30].\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertTrue(ok, out)

    def test_block_png_screenshot_is_not_flagged(self):
        """The block form (image::, double colon) is screenshots/
        diagrams, where a raster format is normal -- out of scope for
        this rule entirely, by design."""
        self._page(".A screenshot\nimage::x.png[The main screen,width=400]\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertTrue(ok, out)

    def test_block_and_inline_distinguished_on_the_same_line(self):
        """A single colon that happens to be followed by text (not
        another colon) must not be mistaken for the block form, and
        vice versa -- both appearing on the same line is the sharpest
        version of that check."""
        self._page("See image::x.png[Shot,width=400] and click "
                    "image:how-to:icons/delete_default.svg[width=30].\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertTrue(ok, out)

    def test_qualified_inline_target_with_extra_colons_still_checked(self):
        """The target itself may be component/module-qualified (extra
        colons inside it) -- only the macro name's own colon count
        decides inline vs block."""
        self._page("Click image:ADCM:how-to:icons/delete.png[width=20].\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertFalse(ok)
        self.assertIn("icons/delete.png", out)

    def test_inject_svg_macro_is_out_of_scope(self):
        self._page("See injectSvg:diagram.png[].\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertTrue(ok, out)

    def test_partials_are_scanned_too(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/snippet.adoc",
                   "Click image:icons/plus.png[width=20].\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertFalse(ok)
        self.assertIn("plus.png", out)

    def test_commented_out_line_is_not_flagged(self):
        self._page("// Click image:icons/plus.png[width=20].\n")
        ok, out = self.run_check(dt.check_pages_icon_svg)
        self.assertTrue(ok, out)


class PagesXrefTitleTests(FixtureTestCase):
    """ST21 (--xref-title): a capitalized xref link text that overlaps
    its target section's title but no longer matches it (a renamed
    section whose links never followed)."""

    def _setup(self, target_body, source_body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/target.adoc", target_body)
        self.write("en/modules/ROOT/pages/src.adoc", source_body)

    def test_stale_title_with_explicit_id_is_flagged(self):
        """The real-world case: adbm-dr.adoc linked the upgrade section
        by an old name."""
        self._setup("= T\n\n[#upgrade_with_adbm]\n== Upgrade procedure when using ADBM\n\ntext\n",
                    "See xref:target.adoc#upgrade_with_adbm[Upgrading with ADBM].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertFalse(ok)
        self.assertIn("Upgrade procedure when using ADBM", out)

    def test_stale_title_with_auto_id_is_flagged(self):
        self._setup("= T\n\n== Create restore point\n\ntext\n",
                    "See xref:target.adoc#create-restore-point[Create a restore point manually].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertFalse(ok)

    def test_exact_title_passes(self):
        self._setup("= T\n\n[#a]\n== Upgrade procedure\n",
                    "See xref:target.adoc#a[Upgrade procedure].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_case_and_markup_differences_pass(self):
        self._setup("= T\n\n[#a]\n== Upgrade `procedure`\n",
                    "See xref:target.adoc#a[*Upgrade* Procedure].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_lowercase_prose_text_is_not_checked(self):
        self._setup("= T\n\n[#a]\n== Upgrade procedure when using ADBM\n",
                    "See xref:target.adoc#a[upgrading with ADBM].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_navigation_path_is_not_flagged(self):
        self._setup("= T\n\n[#a]\n== Operations\n",
                    "Open xref:target.adoc#a[Audit -> Operations].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_title_contained_in_text_passes(self):
        self._setup("= T\n\n[#a]\n== Database\n",
                    "See xref:target.adoc#a[Database service configuration parameters].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_label_sharing_only_a_product_name_is_not_flagged(self):
        """Reported by a docs-adb author: `Prometheus web interface`
        pointing at `View metrics in Prometheus` shares just the product
        name -- a different, deliberate phrase, not a stale title."""
        self._setup("= T\n\n[#a]\n== View metrics in Prometheus\n",
                    "User credentials for logging into the xref:target.adoc#a[Prometheus web interface].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_label_with_an_inflected_title_word_but_little_else_is_not_flagged(self):
        self._setup("= T\n\n[#a]\n== Architecture\n",
                    "See xref:target.adoc#a[ADB Control architectural schema].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_stem_coverage_counts_shared_content_words(self):
        f = dt._stem_coverage
        self.assertEqual(f("Upgrading with ADBM", "Upgrade procedure when using ADBM"), (2, 2))
        self.assertEqual(f("Prometheus web interface", "View metrics in Prometheus"), (1, 3))
        self.assertEqual(f("Create a restore point manually", "Create restore point"), (3, 4))

    def test_short_acronym_counts_as_a_content_word(self):
        """`Master UI` vs `Master Server UI` (docs-adh): without `UI`
        only one word is left and the near-identical text was swallowed."""
        self._setup("= T\n\n[#a]\n== Master Server UI\n",
                    "Open the xref:target.adoc#a[Master UI].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertFalse(ok)
        self.assertIn("Master Server UI", out)

    def test_plural_and_singular_are_the_same_word(self):
        """`Add a host to an action host group` vs `Add hosts to a cluster
        config group` (docs-adcm): host/hosts must match."""
        self._setup("= T\n\n[#a]\n== Add hosts to a cluster config group\n",
                    "See xref:target.adoc#a[Add a host to an action host group].\n")
        ok, _ = self.run_check(dt.check_pages_xref_title)
        self.assertFalse(ok)

    def test_lowercase_short_words_are_not_content(self):
        t = dt._title_words
        self.assertEqual(t("Go to the UI of ES"), {"ui", "es"})
        self.assertEqual(dt._word_stem("hosts"), "host")
        self.assertEqual(dt._word_stem("indexing"), "index")
        self.assertTrue(dt._same_word("host", "hosts"))
        self.assertFalse(dt._same_word("data", "database"))

    def test_mostly_title_words_text_is_flagged(self):
        self._setup("= T\n\n== Create restore point\n",
                    "See xref:target.adoc#create-restore-point[Create a restore point manually].\n")
        ok, _ = self.run_check(dt.check_pages_xref_title)
        self.assertFalse(ok)

    def test_unrelated_label_is_not_flagged(self):
        """No shared word: a deliberate, different label, not a stale
        quote of the title."""
        self._setup("= T\n\n[#a]\n== Single services\n",
                    "Then xref:target.adoc#a[Install the packages].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_anchor_on_a_non_heading_is_skipped(self):
        self._setup("= T\n\n[#t]\n|===\n|a\n|===\n",
                    "See xref:target.adoc#t[Some Table Name].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)

    def test_same_page_xref_is_checked(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc",
                   "= T\n\n[#a]\n== Upgrade procedure when using ADBM\n\nSee xref:a[Upgrading with ADBM].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertFalse(ok)

    def test_anchor_inside_include_is_found(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/part.adoc", "[#a]\n== Upgrade procedure when using ADBM\n")
        self.write("en/modules/ROOT/pages/target.adoc", "= T\n\ninclude::partial$part.adoc[]\n")
        self.write("en/modules/ROOT/pages/src.adoc", "See xref:target.adoc#a[Upgrading with ADBM].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertFalse(ok)

    def test_commented_out_line_is_not_flagged(self):
        self._setup("= T\n\n[#a]\n== Upgrade procedure when using ADBM\n",
                    "// See xref:target.adoc#a[Upgrading with ADBM].\n")
        ok, out = self.run_check(dt.check_pages_xref_title)
        self.assertTrue(ok, out)


class PagesAdmonitionCaptionTests(FixtureTestCase):
    def _page(self, body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_block_form_missing_caption_is_flagged(self):
        self._page("[NOTE]\n====\nSomething important.\n====\n")
        ok, out = self.run_check(dt.check_pages_admonition_caption)
        self.assertFalse(ok)
        self.assertIn("[NOTE]", out)

    def test_block_form_with_caption_is_fine(self):
        self._page(".Note\n[NOTE]\n====\nSomething important.\n====\n")
        ok, out = self.run_check(dt.check_pages_admonition_caption)
        self.assertTrue(ok, out)

    def test_label_form_missing_caption_is_flagged(self):
        self._page("NOTE: Something important.\n")
        ok, out = self.run_check(dt.check_pages_admonition_caption)
        self.assertFalse(ok)

    def test_label_form_with_caption_is_fine(self):
        self._page(".Note\nNOTE: Something important.\n")
        ok, out = self.run_check(dt.check_pages_admonition_caption)
        self.assertTrue(ok, out)


class PagesHeadingArticleTests(FixtureTestCase):
    def _page(self, body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_heading_starting_with_an_is_flagged(self):
        self._page("= An example\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_article)
        self.assertFalse(ok)
        self.assertIn("An example", out)

    def test_heading_without_article_is_fine(self):
        self._page("= Example\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_article)
        self.assertTrue(ok, out)

    def test_word_merely_starting_with_article_letters_is_fine(self):
        """'Ansible' must not match just because it starts with 'An'."""
        self._page("= Ansible integration\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_article)
        self.assertTrue(ok, out)


class PagesHeadingGerundTests(FixtureTestCase):
    def _page(self, body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_gerund_followed_by_article_is_flagged(self):
        self._page("= Creating a cluster\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_gerund)
        self.assertFalse(ok)
        self.assertIn("Creating a cluster", out)

    def test_gerund_followed_by_the_is_flagged(self):
        self._page("== Deleting the specified value\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_gerund)
        self.assertFalse(ok)
        self.assertIn("Deleting the specified value", out)

    def test_bare_gerund_topic_noun_is_fine(self):
        """'Logging' with no object after it is a topic-noun heading, not a
        gerund-vs-infinitive violation."""
        self._page("= Logging\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_gerund)
        self.assertTrue(ok, out)

    def test_gerund_followed_by_preposition_is_fine(self):
        self._page("= Logging in Zeppelin\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_gerund)
        self.assertTrue(ok, out)

    def test_gerund_with_no_following_word_is_fine(self):
        self._page("== Monitoring\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_gerund)
        self.assertTrue(ok, out)

    def test_heading_without_gerund_is_fine(self):
        self._page("= Create a cluster\n\ncontent\n")
        ok, out = self.run_check(dt.check_pages_heading_gerund)
        self.assertTrue(ok, out)


class ComponentPrefixRegexTests(unittest.TestCase):
    def test_plain_module_prefix(self):
        m = dt._COMPONENT_PREFIX_RE.match("how-to:page.adoc")
        self.assertEqual(m.group(0), "how-to:")

    def test_no_match_for_bare_relative_path(self):
        self.assertIsNone(dt._COMPONENT_PREFIX_RE.match("some-file.adoc"))


class AntoraFamilyAttrRegexTests(unittest.TestCase):
    def test_attachmentsdir_with_subpath(self):
        m = dt._ANTORA_FAMILY_ATTR_RE.match("{attachmentsdir}/sample.csv")
        self.assertEqual(m.group(1), "attachmentsdir")
        self.assertEqual(m.group(2), "sample.csv")

    def test_unrelated_attribute_does_not_match(self):
        self.assertIsNone(dt._ANTORA_FAMILY_ATTR_RE.match("{install-link}"))


class IterFilesTests(unittest.TestCase):
    """Regression test for the .DS_Store bug: pathlib's rglob("*") matches
    dotfiles even though a shell glob wouldn't."""

    def test_dotfiles_and_dotdirs_are_skipped(self):
        tmpdir = tempfile.mkdtemp(prefix="docs_tool_iterfiles_")
        try:
            root = Path(tmpdir)
            (root / "sub").mkdir()
            (root / ".DS_Store").write_text("")
            (root / "real.png").write_text("")
            (root / "sub" / ".DS_Store").write_text("")
            (root / "sub" / "real2.png").write_text("")
            found = {p.name for p in dt._iter_files(root)}
            self.assertEqual(found, {"real.png", "real2.png"})
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class UnicodeDashesTests(FixtureTestCase):
    def test_non_breaking_hyphen_is_flagged_in_both_languages(self):
        en_page = self.write("en/modules/ROOT/pages/p.adoc", "Run `ansible‑playbook`.\n")
        ru_page = self.write("ru/modules/ROOT/pages/p.adoc", "Запустите `ansible‑playbook`.\n")

        ok, out = self.run_check(dt.check_pages_no_unicode_dashes)

        self.assertFalse(ok)
        self.assertIn(f"{en_page}:1:13: non-breaking hyphen (U+2011) "
                      "in `ansible‑playbook`; use `ansible-playbook` unless preventing a line break is intentional", out)
        self.assertIn(f"{ru_page}:1:19: non-breaking hyphen (U+2011) "
                      "in `ansible‑playbook`; use `ansible-playbook` unless preventing a line break is intentional", out)
        self.assertIn("Total: 2 occurrences on 2 lines in 2 files.", out)
        self.assertIn("House style: use ASCII `-` for hyphens and `--` for dashes.", out)

    def test_every_occurrence_has_a_named_character_context_and_replacement(self):
        page = self.write("en/modules/ROOT/pages/p.adoc",
                          "Server‑Side and SSE‑S3\nMarch 1–15 — March 16–20\n")

        ok, out = self.run_check(dt.check_pages_no_unicode_dashes)

        self.assertFalse(ok)
        self.assertIn(f"{page}:1:7: non-breaking hyphen (U+2011) "
                      "in `Server‑Side`; use `Server-Side` unless preventing a line break is intentional", out)
        self.assertIn(f"{page}:1:20: non-breaking hyphen (U+2011) "
                      "in `SSE‑S3`; use `SSE-S3` unless preventing a line break is intentional", out)
        self.assertIn(f"{page}:2:8: en dash (U+2013) in `1–15`; use `1--15`", out)
        self.assertIn(f"{page}:2:12: em dash (U+2014) in `—`; use `--`", out)
        self.assertIn(f"{page}:2:22: en dash (U+2013) in `16–20`; use `16--20`", out)
        self.assertIn("Total: 5 occurrences on 2 lines in 1 file.", out)

    def test_single_occurrence_total_uses_singular_wording(self):
        page = self.write("en/modules/ROOT/pages/p.adoc", "before—after\n")

        ok, out = self.run_check(dt.check_pages_no_unicode_dashes)

        self.assertFalse(ok)
        self.assertIn(f"{page}:1:7: em dash (U+2014) in `before—after`; use `before--after`", out)
        self.assertIn("Total: 1 occurrence on 1 line in 1 file.", out)

    def test_ascii_hyphen_passes(self):
        self.write("en/modules/ROOT/pages/p.adoc", "Run `ansible-playbook`.\n")

        ok, out = self.run_check(dt.check_pages_no_unicode_dashes)

        self.assertTrue(ok, out)
        self.assertIn("OK: no non-breaking hyphen (‑), en dash (–) or em dash (—) "
                      "characters found in pages.", out)


class TrailingWhitespaceTests(FixtureTestCase):
    def test_pages_and_partials_in_both_languages_are_checked(self):
        en_page = self.write("en/modules/ROOT/pages/p.adoc", "clean\nabc  \t\n")
        ru_partial = self.write("ru/modules/ROOT/partials/snippet.adoc", "  \n")

        ok, out = self.run_check(dt.check_pages_no_trailing_whitespace)

        self.assertFalse(ok)
        self.assertEqual([
            f"{en_page}:2:4: trailing whitespace: 2 spaces, 1 tab",
            f"{ru_partial}:1:1: whitespace-only line",
            "",
            "Total: 2 line(s) with trailing whitespace.",
        ], out.splitlines())

    def test_jetbrains_run_outputs_clickable_file_urls(self):
        page = self.write("en/modules/ROOT/pages/p.adoc", "text \n")

        with mock.patch.dict(os.environ, {"PYCHARM_HOSTED": "1"}, clear=True):
            ok, out = self.run_check(dt.check_pages_no_trailing_whitespace)

        self.assertFalse(ok)
        self.assertIn(f"{page.resolve().as_uri()}:1:5: trailing whitespace", out)

    def test_clean_lines_and_asciidoc_hard_break_pass(self):
        self.write("en/modules/ROOT/pages/p.adoc", "clean\nfirst line +\nsecond line\n")

        ok, out = self.run_check(dt.check_pages_no_trailing_whitespace)

        self.assertTrue(ok, out)
        self.assertIn("OK: no trailing spaces or tabs found in pages.", out)

    def test_comments_and_listing_blocks_are_checked(self):
        self.write("en/modules/ROOT/pages/p.adoc", "// comment \n----\nvalue\t\n----\n")

        ok, out = self.run_check(dt.check_pages_no_trailing_whitespace)

        self.assertFalse(ok)
        self.assertIn("Total: 2 line(s) with trailing whitespace.", out)

    def test_page_filter_limits_page_findings(self):
        wanted = self.write("en/modules/ROOT/pages/wanted.adoc", "text \n")
        other = self.write("en/modules/ROOT/pages/other.adoc", "text\t\n")
        dt._PAGE_FILTER = {"names": {("wanted",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_pages_no_trailing_whitespace)

        self.assertFalse(ok)
        self.assertIn(str(wanted), out)
        self.assertNotIn(str(other), out)

    def test_examples_in_both_languages_and_all_file_types_are_checked(self):
        en_example = self.write("en/modules/ROOT/examples/query.sql", "SELECT 1; \n")
        ru_example = self.write("ru/modules/ROOT/examples/output.txt", "result\t\n")
        self.write("en/modules/ROOT/examples/script.py", "print('clean')\n")

        ok, out = self.run_check(dt.check_examples_no_trailing_whitespace)

        self.assertFalse(ok)
        self.assertIn(f"{en_example}:1:10: trailing whitespace", out)
        self.assertIn(f"{ru_example}:1:7: trailing whitespace", out)
        self.assertIn("Total: 2 line(s) with trailing whitespace.", out)

    def test_clean_examples_pass(self):
        self.write("en/modules/ROOT/examples/query.sql", "SELECT 1;\n")

        ok, out = self.run_check(dt.check_examples_no_trailing_whitespace)

        self.assertTrue(ok, out)
        self.assertIn("OK: no trailing spaces or tabs found in examples.", out)

    def test_page_filter_ignores_unreferenced_examples(self):
        example = self.write("en/modules/ROOT/examples/query.sql", "SELECT 1; \n")
        dt._PAGE_FILTER = {"names": {("unrelated",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_no_trailing_whitespace)

        self.assertTrue(ok, out)
        self.assertNotIn(str(example), out)

    def test_page_filter_checks_referenced_example_and_ignores_others(self):
        self.write("en/modules/ROOT/pages/selected.adoc", "include::example$query.sql[]\n")
        wanted = self.write("en/modules/ROOT/examples/query.sql", "SELECT 1; \n")
        other = self.write("en/modules/ROOT/examples/other.sql", "SELECT 2;\t\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_no_trailing_whitespace)

        self.assertFalse(ok)
        self.assertIn(str(wanted), out)
        self.assertNotIn(str(other), out)

    def test_family_selection_supports_pages_examples_and_all(self):
        self.assertEqual(
            dt._resolve_family_selection("chars", {"trailing-whitespace"}, None),
            ["pages-no-trailing-whitespace"],
        )
        self.assertEqual(
            dt._resolve_family_selection("chars", {"trailing-whitespace"}, "examples"),
            ["examples-no-trailing-whitespace"],
        )
        self.assertEqual(
            set(dt._resolve_family_selection("chars", {"trailing-whitespace"}, "all")),
            {"pages-no-trailing-whitespace", "examples-no-trailing-whitespace"},
        )


class LoadExternalComponentsTests(unittest.TestCase):
    def test_valid_path_produces_no_warning(self):
        tmpdir = tempfile.mkdtemp(prefix="docs_tool_ext_")
        try:
            root = Path(tmpdir)
            (root / "en" / "modules" / "ROOT").mkdir(parents=True)
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                components = dt._load_external_components([f"ADCM={root}"])
            self.assertEqual(buf.getvalue(), "")
            self.assertIn("ROOT", components["ADCM"]["en"])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_nonexistent_path_warns(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            components = dt._load_external_components(["ADCM=/no/such/path/at/all"])
        self.assertIn("does not exist", buf.getvalue())
        self.assertEqual(components["ADCM"]["en"], {})

    def test_path_with_no_modules_warns(self):
        tmpdir = tempfile.mkdtemp(prefix="docs_tool_ext_empty_")
        try:
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                dt._load_external_components([f"ADCM={tmpdir}"])
            self.assertIn("no en/modules or ru/modules", buf.getvalue())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_path_that_is_a_file_warns(self):
        tmpdir = tempfile.mkdtemp(prefix="docs_tool_ext_file_")
        try:
            file_path = Path(tmpdir) / "not-a-dir"
            file_path.write_text("")
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                dt._load_external_components([f"ADCM={file_path}"])
            self.assertIn("not a directory", buf.getvalue())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class AutoDiscoverExternalRootSpecsTests(unittest.TestCase):
    """--auto-external-root: _auto_discover_external_root_specs and
    _merged_external_root_specs. Regression tests for the real feature
    request: naive dir-name guessing (assume a directory named
    docs-adpg-control is named "ADPGCONTROL" the obvious way) is wrong
    for a real fraction of a real fleet, so this reads each sibling's
    actual antora.yml name instead."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_auto_ext_")
        self.base = Path(self._tmpdir)
        self._orig_cwd = Path.cwd()

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _make_repo(self, dirname, name, lang="en"):
        repo = self.base / dirname
        (repo / lang).mkdir(parents=True)
        (repo / lang / "antora.yml").write_text(f"name: {name}\nversion: '1.0'\n", encoding="utf-8")
        return repo

    def test_resolves_real_antora_yml_name_not_a_guess_from_dirname(self):
        """The exact motivating case: a directory named docs-adpg-control
        whose antora.yml name is "ADPGCONTROL", not a hyphen-derived
        guess."""
        self._make_repo("docs-adpg-control", "ADPGCONTROL")
        specs = dt._auto_discover_external_root_specs(str(self.base))
        self.assertEqual(len(specs), 1)
        name, _, path = specs[0].partition("=")
        self.assertEqual(name, "ADPGCONTROL")
        self.assertEqual(Path(path), (self.base / "docs-adpg-control").resolve())

    def test_unrelated_directory_name_also_resolves_correctly(self):
        """docs-greengagedb's real antora.yml name is "docs-gg" -- entirely
        unrelated to its directory name."""
        self._make_repo("docs-greengagedb", "docs-gg")
        specs = dt._auto_discover_external_root_specs(str(self.base))
        self.assertEqual(specs, [f"docs-gg={(self.base / 'docs-greengagedb').resolve()}"])

    def test_ru_only_antora_yml_is_found_too(self):
        self._make_repo("some-repo", "SOMEREPO", lang="ru")
        specs = dt._auto_discover_external_root_specs(str(self.base))
        self.assertEqual(specs, [f"SOMEREPO={(self.base / 'some-repo').resolve()}"])

    def test_directory_without_antora_yml_is_skipped(self):
        (self.base / "not-a-docs-repo").mkdir()
        self._make_repo("real-repo", "REAL")
        specs = dt._auto_discover_external_root_specs(str(self.base))
        self.assertEqual(specs, [f"REAL={(self.base / 'real-repo').resolve()}"])

    def _make_nested_repo(self, dirname, *names):
        """Multi-component repo: <repo>/<lang>/<component>/antora.yml +
        modules/ROOT/pages (the Greengage landing layout)."""
        repo = self.base / dirname
        for lang in ("en", "ru"):
            for name in names:
                comp = repo / lang / name
                (comp / "modules" / "ROOT" / "pages").mkdir(parents=True)
                (comp / "antora.yml").write_text(f"name: {name}\nversion: master\n", encoding="utf-8")
        return repo

    def test_nested_multi_component_repo_registers_every_component(self):
        repo = self._make_nested_repo("landing", "blog", "doc-releases")
        specs = dt._auto_discover_external_root_specs(str(self.base))
        self.assertEqual(sorted(specs), sorted([f"blog={repo.resolve()}", f"doc-releases={repo.resolve()}"]))

    def test_nested_component_modules_resolve_to_its_own_directory(self):
        repo = self._make_nested_repo("landing", "blog", "doc-releases")
        comps = dt._load_external_components([f"blog={repo}"])
        self.assertEqual(comps["blog"]["en"]["ROOT"], repo.resolve() / "en" / "blog" / "modules" / "ROOT")
        self.assertEqual(comps["blog"]["ru"]["ROOT"], repo.resolve() / "ru" / "blog" / "modules" / "ROOT")

    def test_flat_repo_layout_is_unchanged(self):
        repo = self._make_repo("flat", "FLAT")
        (repo / "en" / "modules" / "ROOT").mkdir(parents=True)
        comps = dt._load_external_components([f"FLAT={repo}"])
        self.assertEqual(comps["FLAT"]["en"]["ROOT"], repo.resolve() / "en" / "modules" / "ROOT")

    def test_duplicate_component_name_is_warned_about(self):
        """Two directories claiming one name silently shadow each other
        (later wins); the warning must name both and the winner."""
        self._make_repo("a-copy", "SAME")
        self._make_repo("b-real", "SAME")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            specs = dt._auto_discover_external_root_specs(str(self.base))
        err = buf.getvalue()
        self.assertEqual(len(specs), 2)
        self.assertIn("SAME", err)
        self.assertIn("a-copy", err)
        self.assertIn("b-real", err)
        self.assertIn(f"using {(self.base / 'b-real').resolve()}", err)

    def test_duplicate_name_warning_suppressed_when_overridden_in_the_same_call(self):
        """Regression test for a real case: --auto-external-root found
        both docs-blog and docs-greengage-landing claiming `blog`, and
        the warning kept firing even after the caller passed an explicit
        --external-root blog=PATH in that SAME command to resolve
        exactly that ambiguity. The explicit flag always wins regardless
        (_merged_external_root_specs), so the warning is just noise
        once the caller has already settled it -- _auto_discover_
        external_root_specs on its own (no override_names) must still
        warn, since a direct call has no such override in play."""
        self._make_repo("a-copy", "SAME")
        self._make_repo("b-real", "SAME")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            specs = dt._auto_discover_external_root_specs(str(self.base), override_names={"SAME"})
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(len(specs), 2)

    def test_merged_specs_suppresses_the_warning_for_an_explicitly_overridden_name(self):
        """End-to-end through _merged_external_root_specs: passing
        --external-root SAME=... alongside --auto-external-root must
        not print the duplicate-name warning for SAME, and the explicit
        path must be what's actually in effect afterward."""
        self._make_repo("a-copy", "SAME")
        self._make_repo("b-real", "SAME")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            specs = dt._merged_external_root_specs(str(self.base), ["SAME=/explicit/winner"])
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(specs[-1], "SAME=/explicit/winner")
        components = dt._load_external_components(specs)
        self.assertEqual(components["SAME"]["en"], {})  # /explicit/winner has no en/modules

    def test_distinct_names_do_not_warn(self):
        self._make_repo("a", "A")
        self._make_repo("b", "B")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            dt._auto_discover_external_root_specs(str(self.base))
        self.assertEqual(buf.getvalue(), "")

    def test_current_directory_is_excluded(self):
        """Scanning ".." naturally lists this repo's own directory as one
        of its own siblings -- it must not register itself as its own
        external root."""
        own = self._make_repo("this-repo", "THIS")
        self._make_repo("other-repo", "OTHER")
        os.chdir(own)
        specs = dt._auto_discover_external_root_specs(str(self.base))
        names = [s.partition("=")[0] for s in specs]
        self.assertEqual(names, ["OTHER"])

    def test_nonexistent_dir_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as cm:
            dt._auto_discover_external_root_specs(str(self.base / "no-such-dir"))
        self.assertEqual(cm.exception.code, 2)

    def test_merged_specs_puts_auto_discovered_first_explicit_last(self):
        """_load_external_components lets a later same-NAME spec win, so
        appending explicit --external-root specs after the auto-
        discovered ones is what makes them override, with no separate
        override logic needed."""
        self._make_repo("docs-adb", "ADB")
        specs = dt._merged_external_root_specs(str(self.base), ["ADB=/explicit/override"])
        self.assertEqual(specs, [f"ADB={(self.base / 'docs-adb').resolve()}", "ADB=/explicit/override"])
        components = dt._load_external_components(specs)
        self.assertEqual(components["ADB"]["en"], {})  # /explicit/override has no en/modules

    def test_no_auto_dir_means_only_explicit_specs(self):
        self.assertEqual(dt._merged_external_root_specs(None, ["A=/x"]), ["A=/x"])
        self.assertEqual(dt._merged_external_root_specs(None, None), [])


class LoadGlossaryTests(unittest.TestCase):
    def _load(self, rows_text: str):
        """rows_text is the pipe-delimited body (without header row/comments)."""
        tmpdir = tempfile.mkdtemp(prefix="docs_tool_glossary_")
        try:
            path = Path(tmpdir) / "glossary.psv"
            path.write_text("# a comment\nen|ru|ru_pattern|note\n" + rows_text, encoding="utf-8")
            return dt._load_glossary([str(path)])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_comment_and_header_lines_skipped(self):
        glossary = self._load("host|хост|хост<>|\n")
        self.assertEqual(set(glossary), {"host"})

    def test_rows_sharing_en_term_merge_with_note_ignored_for_matching(self):
        glossary = self._load(
            "session|сессия|сесси<>|generic database sense\n"
            "session|сеанс|сеанс<>|bounded maintenance-operation sense\n"
        )
        self.assertEqual(set(glossary), {"session"})
        self.assertEqual(glossary["session"]["ru_display"], {"сессия", "сеанс"})
        self.assertEqual(len(glossary["session"]["patterns"]), 2)

    def test_missing_file_exits(self):
        with self.assertRaises(SystemExit):
            dt._load_glossary(["/no/such/glossary/file.psv"])

    def test_row_missing_pattern_is_skipped_with_warning(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            glossary = self._load("host|хост||\n")
        self.assertEqual(glossary, {})
        self.assertIn("missing en/ru_pattern", buf.getvalue())

    def test_row_with_wrong_field_count_is_skipped_with_warning(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            glossary = self._load("host|хост|хост<>\n")  # only 3 fields, missing note
        self.assertEqual(glossary, {})
        self.assertIn("expected 4 '|'-separated fields", buf.getvalue())

    def test_comma_in_field_needs_no_escaping(self):
        glossary = self._load("session|сессия, сеанс|сесси<>|a note, with a comma\n")
        self.assertEqual(glossary["session"]["ru_display"], {"сессия, сеанс"})


class GlossaryIncludeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="docs_tool_glossary_include_")).resolve()
        self._cwd = Path.cwd()

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, rel_path, body):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    @staticmethod
    def _glossary(body=""):
        return "en|ru|ru_pattern|note\n" + body

    def test_include_is_relative_to_containing_file_not_cwd(self):
        common = self._write(
            "shared glossaries/common terms.psv",
            self._glossary("cache|кеш|кеш<>|\n"),
        )
        product = self._write(
            "products/db/product-glossary.psv",
            "# glossary-include: ../../shared glossaries/common terms.psv\n"
            + self._glossary("queue|очередь|очеред<>|\n"),
        )
        os.chdir(self.root)

        glossary, sources = dt._load_glossary_with_sources([str(product)])

        self.assertEqual(set(glossary), {"cache", "queue"})
        self.assertEqual(sources, [str(common), str(product)])

    def test_nested_and_duplicate_includes_are_loaded_once_depth_first(self):
        base = self._write("common/base.psv", self._glossary("cache|кеш|кеш<>|\n"))
        left = self._write(
            "common/left.psv",
            "# glossary-include: base.psv\n" + self._glossary("host|хост|хост<>|\n"),
        )
        right = self._write(
            "common/right.psv",
            "# glossary-include: base.psv\n" + self._glossary("timeout|тайм-аут|тайм-аут<>|\n"),
        )
        product = self._write(
            "product/product-glossary.psv",
            "# glossary-include: ../common/left.psv\n"
            "# glossary-include: ../common/right.psv\n"
            + self._glossary("queue|очередь|очеред<>|\n"),
        )

        glossary, sources = dt._load_glossary_with_sources([str(product)])

        self.assertEqual(set(glossary), {"cache", "host", "timeout", "queue"})
        self.assertEqual(sources, [str(base), str(left), str(right), str(product)])
        self.assertEqual(len(glossary["cache"]["patterns"]), 1)

    def test_product_rows_replace_all_common_rows_with_same_en(self):
        self._write(
            "common.psv",
            self._glossary(
                "session|сессия|сесси<>|\n"
                "session|сеанс|сеанс<>|\n"
            ),
        )
        product = self._write(
            "product-glossary.psv",
            "# glossary-include: common.psv\n"
            + self._glossary("session|сессия|сесси<>|\n"),
        )

        glossary = dt._load_glossary([str(product)])

        self.assertEqual(glossary["session"]["ru_display"], {"сессия"})
        self.assertEqual(len(glossary["session"]["patterns"]), 1)

    def test_product_can_repeat_shared_translation_as_an_alternative(self):
        self._write("common.psv", self._glossary("endpoint|эндпойнт|эндпойнт<>|\n"))
        product = self._write(
            "product-glossary.psv",
            "# glossary-include: common.psv\n"
            + self._glossary(
                "endpoint|эндпойнт|эндпойнт<>|\n"
                "endpoint|конечная точка|конечн<> точк<>|\n"
            ),
        )

        glossary = dt._load_glossary([str(product)])

        self.assertEqual(glossary["endpoint"]["ru_display"], {"эндпойнт", "конечная точка"})
        self.assertEqual(len(glossary["endpoint"]["patterns"]), 2)

    def test_including_file_overrides_its_dependency_at_every_depth(self):
        self._write("common/base.psv", self._glossary("cache|кеш|кеш<>|\n"))
        self._write(
            "common/middle.psv",
            "# glossary-include: base.psv\n" + self._glossary("cache|кэш|кэш<>|\n"),
        )
        product = self._write(
            "product-glossary.psv",
            "# glossary-include: common/middle.psv\n" + self._glossary(),
        )

        glossary = dt._load_glossary([str(product)])

        self.assertEqual(glossary["cache"]["ru_display"], {"кэш"})
        self.assertEqual(len(glossary["cache"]["patterns"]), 1)

    def test_missing_include_is_usage_error_with_origin(self):
        product = self._write(
            "product-glossary.psv",
            "# glossary-include: missing/common.psv\n" + self._glossary(),
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            dt._load_glossary([str(product)])

        self.assertEqual(cm.exception.code, 2)
        self.assertIn("missing/common.psv", err.getvalue())
        self.assertIn("file not found or unreadable", err.getvalue())
        self.assertIn(f"included from {product}:1", err.getvalue())

    def test_empty_include_is_usage_error(self):
        product = self._write(
            "product-glossary.psv",
            "# glossary-include:\n" + self._glossary(),
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            dt._load_glossary([str(product)])

        self.assertEqual(cm.exception.code, 2)
        self.assertIn(f"{product}:1: glossary-include needs a path", err.getvalue())

    def test_include_cycle_is_usage_error(self):
        first = self._write(
            "first.psv",
            "# glossary-include: second.psv\n" + self._glossary("host|хост|хост<>|\n"),
        )
        second = self._write(
            "second.psv",
            "# glossary-include: first.psv\n" + self._glossary("cache|кеш|кеш<>|\n"),
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            dt._load_glossary([str(first)])

        self.assertEqual(cm.exception.code, 2)
        self.assertIn("glossary include cycle", err.getvalue())
        self.assertIn(str(first), err.getvalue())
        self.assertIn(str(second), err.getvalue())


class DiscoverDefaultGlossariesTests(unittest.TestCase):
    """--glossary's fallback: every *-glossary.psv directly under the
    current directory, so a docs repo carrying its own glossary doesn't
    need --glossary spelled out on every run."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_discover_glossary_")
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_no_match_returns_empty(self):
        self.assertEqual(dt._discover_default_glossaries(), [])

    def test_single_match_found(self):
        Path("greengagedb-glossary.psv").write_text("en|ru|ru_pattern|note\n", encoding="utf-8")
        self.assertEqual(dt._discover_default_glossaries(), ["greengagedb-glossary.psv"])

    def test_multiple_matches_found_sorted(self):
        Path("zzz-glossary.psv").write_text("en|ru|ru_pattern|note\n", encoding="utf-8")
        Path("aaa-glossary.psv").write_text("en|ru|ru_pattern|note\n", encoding="utf-8")
        self.assertEqual(dt._discover_default_glossaries(), ["aaa-glossary.psv", "zzz-glossary.psv"])

    def test_non_matching_files_ignored(self):
        Path("glossary.psv").write_text("en|ru|ru_pattern|note\n", encoding="utf-8")  # no "-glossary" prefix
        Path("notes-glossary.txt").write_text("irrelevant\n", encoding="utf-8")  # wrong extension
        self.assertEqual(dt._discover_default_glossaries(), [])

    def test_subdirectory_not_searched(self):
        Path("sub").mkdir()
        (Path("sub") / "nested-glossary.psv").write_text("en|ru|ru_pattern|note\n", encoding="utf-8")
        self.assertEqual(dt._discover_default_glossaries(), [])


class CompileGlossaryPatternTests(unittest.TestCase):
    def _matches(self, ru_pattern: str, ru_line: str) -> bool:
        pattern = dt._compile_glossary_pattern(ru_pattern)
        return all(regex.search(ru_line) for regex in pattern)

    def test_stem_token_matches_declined_form(self):
        self.assertTrue(self._matches("таблиц<>", "в случае читающих таблиц распаковка выполняется"))
        self.assertTrue(self._matches("таблиц<>", "это таблица"))

    def test_stem_token_requires_word_boundary(self):
        # "стол<>" must not match inside an unrelated longer word like "престол".
        self.assertFalse(self._matches("стол<>", "царский престол"))
        self.assertTrue(self._matches("стол<>", "деревянный стол"))

    def test_bare_token_requires_exact_word(self):
        self.assertTrue(self._matches("NOT NULL", "ограничение NOT NULL здесь"))
        self.assertFalse(self._matches("NOT NULL", "ограничение NOTNULL здесь"))

    def test_missing_word_does_not_match(self):
        self.assertFalse(self._matches("хеш<>", "здесь этого слова нет"))

    def test_multiword_pattern_requires_all_tokens_any_order(self):
        self.assertTrue(self._matches(
            "стоимостн<> оптимизатор<> запрос<>",
            "запросов используется новый оптимизатор, стоимостной по своей природе",
        ))
        self.assertFalse(self._matches(
            "стоимостн<> оптимизатор<> запрос<>",
            "используется новый оптимизатор запросов",  # missing "стоимостн..."
        ))

    def test_entry_satisfied_by_any_alternative_pattern(self):
        entry = {
            "ru_display": {"сессия", "сеанс"},
            "patterns": [dt._compile_glossary_pattern("сесси<>"), dt._compile_glossary_pattern("сеанс<>")],
        }
        self.assertTrue(dt._glossary_entry_ru_count(entry, "начните новый сеанс") > 0)
        self.assertTrue(dt._glossary_entry_ru_count(entry, "текущая сессия истекла") > 0)
        self.assertFalse(dt._glossary_entry_ru_count(entry, "текущее подключение истекло") > 0)

    def test_do_not_translate_entry_requires_verbatim_en(self):
        entry = {"ru_display": {"не переводить"}, "patterns": [dt._compile_glossary_pattern("Greengage DB")]}
        self.assertTrue(dt._glossary_entry_ru_count(entry, "работает в Greengage DB кластере") > 0)
        self.assertFalse(dt._glossary_entry_ru_count(entry, "работает в кластере gpdb") > 0)


class ExamplesOrphanedTests(FixtureTestCase):
    def test_example_included_by_another_module_is_not_orphaned(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/mod-a/pages/page.adoc", "include::mod-b:example$query.sql[]\n")
        self.write("en/modules/mod-b/examples/query.sql", "SELECT 1;\n")

        ok, output = self.run_check(dt.check_examples_orphaned)

        self.assertTrue(ok, output)

    def test_example_used_by_tagged_external_page_included_here_is_not_orphaned(self):
        """An example$ include inside an external page region resolves in
        the module of the local page that includes that region."""
        for lang in ("en", "ru"):
            self.antora_yml(lang, "ADBES")
            self.write(f"{lang}/modules/ROOT/pages/metrics.adoc",
                       "include::ADB:how-to:metrics.adoc[tag=query]\n")
            self.write(f"{lang}/modules/ROOT/examples/query.sql", "SELECT 1;\n")
            self.write(f"adb/{lang}/modules/how-to/pages/metrics.adoc",
                       "// tag::query[]\ninclude::example$query.sql[]\n// end::query[]\n")
        dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={self.root / 'adb'}"])

        ok, output = self.run_check(dt.check_examples_orphaned)

        self.assertTrue(ok, output)

    def test_commented_out_include_does_not_count_as_usage(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "// include::example$dead.sql[]\n")
        self.write("en/modules/ROOT/examples/dead.sql", "SELECT 1;\n")

        ok, output = self.run_check(dt.check_examples_orphaned)

        self.assertFalse(ok)
        self.assertIn("dead.sql", output)


class ImagesOrphanedTests(FixtureTestCase):
    def test_duplicate_basename_only_unused_copy_is_flagged(self):
        """Regression test for the promql-prometheus-query-language_dark.png
        bug: two modules each have their own images/shared.png, only one is
        referenced -- a basename-substring check would clear both."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/mod-a/pages/page-a.adoc", "image::shared.png[]\n")
        self.write("en/modules/mod-a/images/shared.png", "used")
        self.write("en/modules/mod-b/images/shared.png", "unused duplicate")

        ok, output = self.run_check(dt.check_images_orphaned)
        self.assertFalse(ok)
        self.assertIn("mod-b", output)
        self.assertIn("shared.png", output)
        self.assertNotIn(str(dt.EN_MODULES_ROOT / "mod-a" / "images" / "shared.png"), output)

    def test_substring_collision_does_not_hide_a_real_orphan(self):
        """Regression test for images/services.png being hidden by
        images/adb_add_services.png (an unrelated file whose name happens
        to end with "services.png") under the old basename-in-text check."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "image::adb_add_services.png[]\n")
        self.write("en/modules/ROOT/images/adb_add_services.png", "used")
        self.write("en/modules/ROOT/images/services.png", "genuinely unused")

        ok, output = self.run_check(dt.check_images_orphaned)
        self.assertFalse(ok)
        self.assertIn("services.png", output)

    def test_inlinesvg_macro_counts_as_usage(self):
        """Regression test: inlineSVG:icon.svg[] (a real macro used for
        get-started card icons) must count as usage, not just image:/
        image::/injectSvg:/injectSvg::."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "inlineSVG:icons/plus.svg[]\n")
        self.write("en/modules/ROOT/images/icons/plus.svg", "svg")

        ok, output = self.run_check(dt.check_images_orphaned)
        self.assertTrue(ok, output)

    def test_commented_out_reference_does_not_count_as_usage(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "// image::dead.png[]\n")
        self.write("en/modules/ROOT/images/dead.png", "unused")

        ok, output = self.run_check(dt.check_images_orphaned)
        self.assertFalse(ok)
        self.assertIn("dead.png", output)

    def test_image_used_by_external_partial_included_here_is_not_orphaned(self):
        """An ADB partial can reference an image stored in ADBES, whose
        page includes that partial. The unqualified image target resolves
        in the including page's module, not the partial's own component."""
        for lang in ("en", "ru"):
            self.antora_yml(lang, "ADBES")
            self.write(f"{lang}/modules/ROOT/pages/monitoring.adoc",
                       "include::ADB:ROOT:partial$promql.adoc[]\n")
            self.write(f"{lang}/modules/ROOT/images/monitoring/promql_dark.png", "used")
            self.write(f"adb/{lang}/modules/ROOT/partials/promql.adoc",
                       "image::monitoring/promql_dark.png[]\n")
        dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={self.root / 'adb'}"])

        ok, output = self.run_check(dt.check_images_orphaned)

        self.assertTrue(ok, output)

    def test_image_in_tagged_external_page_included_here_is_not_orphaned(self):
        """Regression for docs-adbes including
        ADB:how-to:metrics.adoc[tag=view_metrics_prometheus]: images in the
        included page region resolve against the ADBES ROOT module."""
        for lang in ("en", "ru"):
            self.antora_yml(lang, "ADBES")
            self.write(f"{lang}/modules/ROOT/pages/metrics.adoc",
                       "include::ADB:how-to:metrics.adoc[tag=view_metrics_prometheus]\n")
            for theme in ("dark", "light"):
                self.write(f"{lang}/modules/ROOT/images/monitoring/promql_{theme}.png", "used")
            self.write(f"adb/{lang}/modules/how-to/pages/metrics.adoc",
                       "// tag::view_metrics_prometheus[]\n"
                       "image::monitoring/promql_dark.png[]\n"
                       "image::monitoring/promql_light.png[]\n"
                       "// end::view_metrics_prometheus[]\n")
        dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={self.root / 'adb'}"])

        ok, output = self.run_check(dt.check_images_orphaned)

        self.assertTrue(ok, output)


class ExamplesParityTests(FixtureTestCase):
    def _pair(self, rel_path, en_text="SELECT 1;\n", ru_text="SELECT 2;\n"):
        en_file = self.write(f"en/modules/ROOT/examples/{rel_path}", en_text)
        ru_file = self.write(f"ru/modules/ROOT/examples/{rel_path}", ru_text)
        return en_file, ru_file

    def test_whole_site_still_reports_every_mismatch(self):
        self._pair("one.sql")
        self._pair("two.sql")

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("one.sql", out)
        self.assertIn("two.sql", out)
        self.assertIn("Total: 2 mismatch(es).", out)

    def test_page_scope_checks_source_block_include_and_ignores_unrelated_files(self):
        self.write(
            "en/modules/ROOT/pages/selected.adoc",
            "[source,sql]\n----\ninclude::example$wanted.sql[]\n----\n",
        )
        self._pair("wanted.sql")
        self._pair("unrelated.sql")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("wanted.sql", out)
        self.assertNotIn("unrelated.sql", out)

    def test_page_scope_follows_nested_includes_with_tag_filters(self):
        self.write("en/modules/ROOT/pages/selected.adoc",
                   "include::partial$snippets.adoc[tag=live]\n")
        self.write(
            "en/modules/ROOT/partials/snippets.adoc",
            "// tag::live[]\ninclude::example$live.sql[]\n// end::live[]\n"
            "// tag::dead[]\ninclude::example$dead.sql[]\n// end::dead[]\n",
        )
        self._pair("live.sql")
        self._pair("dead.sql")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("live.sql", out)
        self.assertNotIn("dead.sql", out)

    def test_page_scope_resolves_cross_module_example_includes(self):
        self.write("en/modules/mod-a/pages/selected.adoc",
                   "include::mod-b:example$query.sql[]\n")
        self.write("en/modules/mod-b/examples/query.sql", "SELECT 1;\n")
        self.write("ru/modules/mod-b/examples/query.sql", "SELECT 2;\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("mod-b/examples/query.sql", out)

    def test_nested_cross_module_example_uses_including_pages_context(self):
        self.write("en/modules/mod-a/pages/selected.adoc",
                   "include::mod-b:partial$snippet.adoc[]\n")
        self.write("en/modules/mod-b/partials/snippet.adoc",
                   "include::example$query.sql[]\n")
        self.write("en/modules/mod-a/examples/query.sql", "SELECT 1;\n")
        self.write("ru/modules/mod-a/examples/query.sql", "SELECT 2;\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("mod-a/examples/query.sql", out)

    def test_selected_partial_resolves_docname_in_every_including_page(self):
        for page in ("first", "second"):
            self.write(f"en/modules/ROOT/pages/{page}.adoc",
                       "include::partial$snippet.adoc[]\n")
            self._pair(f"{page}/script.sql", "SELECT 1;\n", "SELECT 2;\n")
        self._pair("unrelated/script.sql")
        self.write("en/modules/ROOT/partials/snippet.adoc",
                   "include::example${docname}/script.sql[]\n")
        dt._PAGE_FILTER = {"names": {("snippet",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("first/script.sql", out)
        self.assertIn("second/script.sql", out)
        self.assertNotIn("unrelated/script.sql", out)
        self.assertNotIn("UNRESOLVED", out)

    def test_unknown_dependency_attribute_is_reported_as_unchecked(self):
        self.write("en/modules/ROOT/pages/selected.adoc",
                   "include::example${unknown}/script.sql[]\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertTrue(ok)
        self.assertIn("UNRESOLVED", out)
        self.assertIn("unknown attribute; dependency left unchecked", out)

    def test_external_included_page_example_uses_local_includer_context(self):
        for lang in ("en", "ru"):
            self.antora_yml(lang, "LOCAL")
            self.write(f"external/{lang}/antora.yml", "name: EXT\nversion: '1.0'\n")
        self.write("en/modules/ROOT/pages/selected.adoc",
                   "include::EXT:how-to:metrics.adoc[tag=live]\n")
        self.write("external/en/modules/how-to/pages/metrics.adoc",
                   "// tag::live[]\ninclude::example$query.sql[]\n// end::live[]\n")
        self._pair("query.sql")
        dt.EXTERNAL_COMPONENTS = dt._load_external_components(
            [f"EXT={self.root / 'external'}"])
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("ROOT/examples/query.sql", out)

    def test_ru_only_reference_still_selects_the_en_ru_pair(self):
        self.write("ru/modules/ROOT/pages/selected.adoc", "include::example$query.sql[]\n")
        self._pair("query.sql")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("query.sql", out)

    def test_page_scope_applies_to_example_character_checks(self):
        self.write("en/modules/ROOT/pages/selected.adoc", "include::example$wanted.sql[]\n")
        wanted = self.write("en/modules/ROOT/examples/wanted.sql", "-- русский\nSELECT 1;\n")
        other = self.write("en/modules/ROOT/examples/other.sql", "-- другой\nSELECT 2;\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_no_cyrillic)

        self.assertFalse(ok)
        self.assertIn(str(wanted), out)
        self.assertNotIn(str(other), out)

    def test_external_partial_can_reference_an_example_back_in_this_repo(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/selected.adoc",
                   "include::EXT:ROOT:partial$snippet.adoc[]\n")
        self.write("external/en/modules/ROOT/partials/snippet.adoc",
                   "include::TEST:ROOT:example$query.sql[]\n")
        external_en = self.root / "external/en/modules/ROOT"
        external_ru = self.root / "external/ru/modules/ROOT"
        dt.EXTERNAL_COMPONENTS = {"EXT": {"en": {"ROOT": external_en}, "ru": {"ROOT": external_ru}}}
        self._pair("query.sql")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, out = self.run_check(dt.check_examples_parity)

        self.assertFalse(ok)
        self.assertIn("query.sql", out)


class ImagesDimensionParityTests(FixtureTestCase):
    @staticmethod
    def _image_bytes(image_format, width, height):
        if image_format == "png":
            return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
                    + struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0) + b"\0" * 4)
        if image_format == "gif":
            return b"GIF89a" + struct.pack("<HH", width, height) + b"\0" * 3
        if image_format == "jpeg":
            return (b"\xff\xd8" + b"\xff\xe0\x00\x04\x00\x00"
                    + b"\xff\xc0\x00\x0b\x08" + struct.pack(">HH", height, width)
                    + b"\x01\x01\x11\x00" + b"\xff\xd9")
        raise ValueError(image_format)

    def write_image(self, lang, name, width, height, image_format="png", module="ROOT"):
        path = self.root / lang / "modules" / module / "images" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self._image_bytes(image_format, width, height))
        return path

    def test_matching_png_jpeg_and_gif_dimensions_pass(self):
        for name, image_format in (("screen.png", "png"), ("screen.jpg", "jpeg"), ("screen.gif", "gif")):
            for lang in ("en", "ru"):
                self.write_image(lang, name, 860, 823, image_format)

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertTrue(ok, output)
        self.assertIn("OK: EN/RU raster image files and dimensions match.", output)

    def test_different_dimensions_are_reported(self):
        en_file = self.write_image("en", "screen.png", 860, 823)
        ru_file = self.write_image("ru", "screen.png", 1861, 963)

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertFalse(ok)
        self.assertIn("DIFF", output)
        self.assertIn(f"EN  {en_file}: 860x823", output)
        self.assertIn(f"RU  {ru_file}: 1861x963", output)
        self.assertIn("Total: 1 image pair(s)", output)

    def test_missing_counterparts_are_reported_in_both_directions(self):
        en_file = self.write_image("en", "en-only.png", 100, 100)
        ru_file = self.write_image("ru", "ru-only.png", 100, 100)

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertFalse(ok)
        self.assertIn(f"MISSING  {en_file}  (no ru counterpart)", output)
        self.assertIn(f"MISSING  {ru_file}  (no en counterpart)", output)
        self.assertIn("Total: 2 image pair(s)", output)

    def test_unreadable_image_is_reported(self):
        self.write_image("en", "broken.png", 100, 100)
        ru_file = self.root / "ru/modules/ROOT/images/broken.png"
        ru_file.parent.mkdir(parents=True, exist_ok=True)
        ru_file.write_bytes(b"not a png")

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertFalse(ok)
        self.assertIn(f"INVALID  {ru_file}  (cannot read raster image dimensions)", output)

    def test_language_suffixed_counterparts_are_paired(self):
        self.write_image("en", "downloads_en.png", 100, 100)
        self.write_image("ru", "downloads_ru.png", 100, 100)
        self.write_image("en", "screen-en.png", 200, 100)
        self.write_image("ru", "screen-ru.png", 200, 100)

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertTrue(ok, output)

    def test_language_suffixed_counterparts_still_compare_dimensions(self):
        self.write_image("en", "downloads_en.png", 100, 100)
        self.write_image("ru", "downloads_ru.png", 200, 100)

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertFalse(ok)
        self.assertIn("100x100", output)
        self.assertIn("200x100", output)
        self.assertNotIn("MISSING", output)

    def test_svg_is_out_of_scope(self):
        for lang in ("en", "ru"):
            self.write(f"{lang}/modules/ROOT/images/icon.svg", '<svg viewBox="0 0 10 20"></svg>')

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertTrue(ok, output)

    def test_page_filter_ignores_unreferenced_image_mismatches(self):
        self.write_image("en", "screen.png", 100, 100)
        self.write_image("ru", "screen.png", 200, 100)
        dt._PAGE_FILTER = {"names": {("unrelated",)}, "dirs": set()}

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertTrue(ok, output)
        self.assertNotIn("100x100", output)

    def test_page_filter_checks_referenced_image_and_ignores_others(self):
        self.write("en/modules/ROOT/pages/selected.adoc", "image::screen.png[Screen]\n")
        self.write_image("en", "screen.png", 100, 100)
        self.write_image("ru", "screen.png", 200, 100)
        self.write_image("en", "other.png", 300, 300)
        self.write_image("ru", "other.png", 400, 400)
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertFalse(ok)
        self.assertIn("100x100", output)
        self.assertIn("200x100", output)
        self.assertNotIn("other.png", output)

    def test_selected_partial_uses_its_including_modules_for_images(self):
        self.write("en/modules/mod-a/pages/index.adoc",
                   "include::mod-b:partial$snippet.adoc[]\n")
        self.write("en/modules/mod-b/partials/snippet.adoc", "image::screen.png[]\n")
        self.write_image("en", "screen.png", 100, 100, module="mod-a")
        self.write_image("ru", "screen.png", 200, 100, module="mod-a")
        self.write_image("en", "unrelated.png", 300, 300, module="mod-b")
        self.write_image("ru", "unrelated.png", 400, 400, module="mod-b")
        dt._PAGE_FILTER = {"names": {("snippet",)}, "dirs": set()}

        ok, output = self.run_check(dt.check_images_dimension_parity)

        self.assertFalse(ok)
        self.assertIn("mod-a/images/screen.png", output)
        self.assertIn("100x100", output)
        self.assertNotIn("unrelated.png", output)


class TagsOrphanedTests(FixtureTestCase):
    def test_unused_tag_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "intro\n")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::used[]\nkept\nend::used[]\ntag::orphan[]\ndead\nend::orphan[]\n",
        )
        self.write("en/modules/ROOT/pages/other.adoc", "include::partial$snippet.adoc[tag=used]\n")

        ok, output = self.run_check(dt.check_tags_orphaned)
        self.assertFalse(ok)
        self.assertIn("tag::orphan[]", output)
        self.assertNotIn("tag::used[]", output)

    def test_negated_tag_in_nested_include_is_still_orphaned(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::parent[]\ntag::child[]\ninner\nend::child[]\nend::parent[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[tags=parent;!child]\n")

        ok, output = self.run_check(dt.check_tags_orphaned)
        self.assertFalse(ok)
        self.assertIn("tag::child[]", output)
        self.assertNotIn("tag::parent[]", output)

    def test_nested_tag_negated_by_one_include_but_used_by_another_is_not_orphaned(self):
        """Regression test for the docs-greengagedb scenario
        (compression_codecs/compression_codecs_no_compression,
        format_null/null_description/gpload_note): a nested tag negated by
        one include call site (tags=parent;!child) but pulled in plainly
        by a *different* include of the same parent (tag=parent, no
        exclusion) really does render on that second page, so it must not
        be reported orphaned just because some other call site excludes
        it -- negation has to be judged per call site, not merged into one
        blanket "ever negated in this file" verdict."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::parent[]\ntag::child[]\ninner\nend::child[]\nend::parent[]\n",
        )
        self.write("en/modules/ROOT/pages/excludes-child.adoc",
                    "include::partial$snippet.adoc[tags=parent;!child]\n")
        self.write("en/modules/ROOT/pages/includes-child.adoc",
                    "include::partial$snippet.adoc[tag=parent]\n")

        ok, output = self.run_check(dt.check_tags_orphaned)
        self.assertTrue(ok, output)

    def test_page_filter_narrows_report_but_not_usage_scan(self):
        """--page must narrow which files' own tag regions get reported
        on, but the usage scan itself still has to cover the whole site --
        a tag defined in the --page-filtered-in file, used only from a
        page --page filters out, must still be recognized as used, not
        reported as a false orphan just because its user was excluded from
        the report."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/kept.adoc", "tag::kept_tag[]\nbody\nend::kept_tag[]\n")
        self.write("en/modules/ROOT/partials/other.adoc", "tag::other_tag[]\nbody\nend::other_tag[]\n")
        self.write("en/modules/ROOT/pages/user.adoc", "include::partial$kept.adoc[tag=kept_tag]\n")

        dt._PAGE_FILTER = {"names": {("kept",)}, "dirs": set()}
        ok, output = self.run_check(dt.check_tags_orphaned)
        self.assertTrue(ok, output)  # kept_tag used (from user.adoc, filtered out of the report but still scanned)
        self.assertNotIn("other_tag", output)  # other.adoc's own orphaned tag is filtered out of the report

    def test_tag_used_only_from_nav_adoc_is_not_orphaned(self):
        """_collect_tag_usage (shared with check_partials_orphaned) must
        scan nav.adoc for include::...[] macros too, not just pages/ and
        partials/ -- nav.adoc can pull in a tagged region the same as any
        page can."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::used[]\nkept\nend::used[]\n",
        )
        self.write("en/modules/ROOT/nav.adoc", "include::partial$snippet.adoc[tag=used]\n")

        ok, output = self.run_check(dt.check_tags_orphaned)
        self.assertTrue(ok, output)

    def test_cross_repo_usage_via_external_root_is_not_orphaned(self):
        """Regression test for the docs-adbes scenario: a tag defined here
        but only pulled in by a registered --external-root component's own
        content (via a self-qualified include::ADB:how-to:...[]) must not
        be reported orphaned."""
        self.antora_yml("en", "ADB")
        self.write("en/modules/how-to/pages/metrics.adoc", "tag::prometheus[]\nbody\nend::prometheus[]\n")

        external_root = Path(tempfile.mkdtemp(prefix="docs_tool_ext_repo_"))
        (external_root / "en" / "modules" / "ROOT" / "pages").mkdir(parents=True)
        (external_root / "en" / "modules" / "ROOT" / "pages" / "index.adoc").write_text(
            "include::ADB:how-to:metrics.adoc[tag=prometheus]\n", encoding="utf-8"
        )
        try:
            dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADBES={external_root}"])
            ok, output = self.run_check(dt.check_tags_orphaned)
            self.assertTrue(ok, output)
        finally:
            shutil.rmtree(external_root, ignore_errors=True)

    def test_bare_module_reference_within_external_components_own_content_is_not_wrongly_skipped(self):
        """Regression test for a real report: checking
        docs-adbes with --external-root ADB=../docs-adb reported
        `note: N referenced component(s) left unchecked -- blog,
        get-started, how-to` -- get-started/how-to are real modules
        inside ADB's own content, not external components.
        _collect_tag_usage scans a registered external component's own
        pages/partials as a *source* of includes, and a bare
        module-qualified include found there (e.g.
        include::get-started:partial$x.adoc[] written inside docs-adb's
        own how-to module, referencing a sibling module of THAT SAME
        component, not this repo) must resolve against that component's
        own modules -- previously every source root shared this repo's
        single lang_module_roots, so the bare module name looked like
        an unregistered external component and was wrongly recorded as
        skipped (check_tags_orphaned's verdict doesn't cover this --
        it only ever audits tag regions defined in this repo's own
        modules -- so the regression shows up as this bogus note, not
        a wrong orphaned/not-orphaned result)."""
        self.antora_yml("en", "TEST")

        external_root = Path(tempfile.mkdtemp(prefix="docs_tool_ext_repo_"))
        (external_root / "en" / "modules" / "get-started" / "partials").mkdir(parents=True)
        (external_root / "en" / "modules" / "get-started" / "partials" / "conn.adoc").write_text(
            "plain content\n", encoding="utf-8"
        )
        (external_root / "en" / "modules" / "how-to" / "pages").mkdir(parents=True)
        (external_root / "en" / "modules" / "how-to" / "pages" / "metrics.adoc").write_text(
            "include::get-started:partial$conn.adoc[]\n", encoding="utf-8"
        )
        try:
            dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={external_root}"])
            _, out = self.run_check(dt.check_tags_orphaned)
            self.assertNotIn("get-started", out)
        finally:
            shutil.rmtree(external_root, ignore_errors=True)


class DuplicateNavTests(FixtureTestCase):
    def test_repeated_target_ignores_label_and_list_depth(self):
        nav = self.write(
            "en/modules/ROOT/nav.adoc",
            "* xref:guide.adoc[Guide]\n"
            "* xref:other.adoc[Other]\n"
            "** xref:guide.adoc[A different label]\n",
        )

        ok, out = self.run_check(dt.check_nav_duplicate_entries)

        self.assertFalse(ok)
        self.assertIn("ADVISORY", out)
        self.assertIn("duplicate xref target: guide.adoc; 2 occurrences", out)
        self.assertIn(f"{nav}:1", out)
        self.assertIn(f"{nav}:3", out)
        self.assertIn("Advisory: repeated targets can be intentional", out)

    def test_duplicate_across_recursively_included_partials(self):
        nav = self.write(
            "en/modules/ROOT/nav.adoc",
            "include::partial$menu.adoc[]\n* xref:guide.adoc[Guide]\n",
        )
        menu = self.write(
            "en/modules/ROOT/partials/menu.adoc",
            "include::partial$nested.adoc[]\n",
        )
        nested = self.write(
            "en/modules/ROOT/partials/nested.adoc",
            "** xref:guide.adoc[Nested guide]\n",
        )

        ok, out = self.run_check(dt.check_nav_duplicate_entries)

        self.assertFalse(ok)
        self.assertIn("2 occurrences", out)
        self.assertIn(f"{nav}:2", out)
        self.assertIn(f"{nested}:1", out)
        self.assertNotIn(f"{menu}:", out)

    def test_equivalent_local_resource_ids_are_the_same_target(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/guide.adoc", "= Guide\n")
        nav = self.write(
            "en/modules/ROOT/nav.adoc",
            "* xref:guide.adoc[Guide]\n"
            "* xref:ROOT:guide.adoc[Root guide]\n"
            "* xref:TEST:ROOT:guide.adoc[Component guide]\n",
        )

        ok, out = self.run_check(dt.check_nav_duplicate_entries)

        self.assertFalse(ok)
        self.assertIn("guide.adoc; 3 occurrences", out)
        for lineno in (1, 2, 3):
            self.assertIn(f"{nav}:{lineno}", out)

    def test_distinct_fragments_are_not_duplicates(self):
        self.write("en/modules/ROOT/pages/guide.adoc", "= Guide\n")
        self.write(
            "en/modules/ROOT/nav.adoc",
            "* xref:guide.adoc#install[Install]\n* xref:guide.adoc#upgrade[Upgrade]\n",
        )

        ok, out = self.run_check(dt.check_nav_duplicate_entries)

        self.assertTrue(ok, out)
        self.assertIn("OK: no duplicate xref targets", out)

    def test_same_target_in_separate_modules_or_languages_is_not_duplicated(self):
        for lang in ("en", "ru"):
            for module in ("ROOT", "howto"):
                self.write(
                    f"{lang}/modules/{module}/nav.adoc",
                    "* xref:guide.adoc[Guide]\n",
                )

        ok, out = self.run_check(dt.check_nav_duplicate_entries)

        self.assertTrue(ok, out)

    def test_commented_and_literal_entries_are_ignored(self):
        self.write(
            "en/modules/ROOT/nav.adoc",
            "* xref:guide.adoc[Guide]\n"
            "// * xref:guide.adoc[Commented]\n"
            "----\n"
            "* xref:guide.adoc[Literal]\n"
            "----\n",
        )

        ok, out = self.run_check(dt.check_nav_duplicate_entries)

        self.assertTrue(ok, out)


class PagesOrphanedTests(FixtureTestCase):
    """check_pages_orphaned (RF02). Reachability here means *a nav.adoc
    entry*, deliberately -- NOT "something, somewhere links to it".

    That distinction is the whole rule, so it is pinned here. Antora
    publishes a page whether or not the nav lists it, so it is tempting to
    read a nav-absent-but-xref'd page as a false positive and "fix" the
    rule to count prose xrefs. Don't: a repo part-way through adding a
    section relies on this to list what still needs wiring into the nav,
    and counting xrefs would hide exactly that. A page linked only from
    body text has no sidebar entry, which is the finding."""

    def test_page_missing_from_nav_is_orphaned(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc", "* xref:listed.adoc[Listed]\n")
        self.write("en/modules/ROOT/pages/listed.adoc", "= L\n")
        self.write("en/modules/ROOT/pages/stray.adoc", "= S\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertFalse(ok)
        self.assertIn("stray.adoc", out)
        self.assertNotIn("listed.adoc", out)

    def test_xref_from_another_page_does_not_count_as_reachable(self):
        """The case most likely to be mistaken for a bug -- see the class
        docstring. A page linked from prose but absent from the nav is
        still reported."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc", "* xref:index.adoc[Index]\n")
        self.write("en/modules/ROOT/pages/index.adoc",
                   "= I\n\nSee xref:detail.adoc[the detail page].\n")
        self.write("en/modules/ROOT/pages/detail.adoc", "= D\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertFalse(ok)
        self.assertIn("detail.adoc", out)

    def test_nested_page_matched_by_its_path_relative_to_pages(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc",
                   "* xref:reference/sql/select.adoc[SELECT]\n")
        self.write("en/modules/ROOT/pages/reference/sql/select.adoc", "= S\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_module_qualified_nav_entry_counts(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc", "* xref:howto:guide.adoc[Guide]\n")
        self.write("en/modules/howto/pages/guide.adoc", "= G\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_component_qualified_nav_entry_counts(self):
        """nav.adoc may spell out its own component name instead of using
        the shorter module-qualified form."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc", "* xref:TEST:howto:guide.adoc[Guide]\n")
        self.write("en/modules/howto/pages/guide.adoc", "= G\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_a_sibling_modules_nav_can_do_the_linking(self):
        """Navs are unioned: modules cross-reference each other, so a page
        need not be listed by its *own* module's nav."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc", "* xref:howto:guide.adoc[Guide]\n")
        self.write("en/modules/howto/nav.adoc", "* xref:ROOT:index.adoc[Index]\n")
        self.write("en/modules/howto/pages/guide.adoc", "= G\n")
        self.write("en/modules/ROOT/pages/index.adoc", "= I\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_nav_entry_inside_an_included_partial_counts(self):
        """_combined_nav_text flattens include::partial$...[] first."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc", "include::partial$nav-extra.adoc[]\n")
        self.write("en/modules/ROOT/partials/nav-extra.adoc", "* xref:deep.adoc[Deep]\n")
        self.write("en/modules/ROOT/pages/deep.adoc", "= D\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_start_page_is_exempt(self):
        """antora.yml's start_page is the component's entry point, so it
        needs no nav entry of its own."""
        self.write("en/antora.yml",
                   "name: TEST\nversion: '1.0'\nstart_page: ROOT:home.adoc\n")
        self.write("en/modules/ROOT/nav.adoc", "* xref:other.adoc[Other]\n")
        self.write("en/modules/ROOT/pages/home.adoc", "= H\n")
        self.write("en/modules/ROOT/pages/other.adoc", "= O\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_pdf_glossary_layout_page_is_exempt(self):
        """:page-layout: pdf-glossary marks a page built for the PDF only,
        which is intentionally absent from the site nav."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/nav.adoc", "* xref:other.adoc[Other]\n")
        self.write("en/modules/ROOT/pages/other.adoc", "= O\n")
        self.write("en/modules/ROOT/pages/glossary.adoc",
                   "= G\n:page-layout: pdf-glossary\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_a_language_with_no_nav_at_all_is_skipped(self):
        """No nav to compare against means no evidence either way -- every
        page would otherwise be reported."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "= P\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertTrue(ok, out)

    def test_en_and_ru_are_both_scanned(self):
        self.antora_yml("en", "TEST")
        self.antora_yml("ru", "TEST")
        for lang in ("en", "ru"):
            self.write(f"{lang}/modules/ROOT/nav.adoc", "* xref:listed.adoc[L]\n")
            self.write(f"{lang}/modules/ROOT/pages/listed.adoc", "= L\n")
        self.write("ru/modules/ROOT/pages/zabytaya.adoc", "= Z\n")

        ok, out = self.run_check(dt.check_pages_orphaned)
        self.assertFalse(ok)
        self.assertIn("zabytaya.adoc", out)


class PartialsOrphanedTests(FixtureTestCase):
    def test_whole_file_partial_with_no_tags_and_no_include_is_orphaned(self):
        """Regression test: a partials/ file with no tag::/end:: markers at
        all -- content meant to be pulled in only as a whole file via a
        bare include::...[] -- must be reported orphaned once nothing
        includes it anymore. Previously check_tags_orphaned's
        `if not regions: continue` skipped such files entirely, so a
        whole-file partial left behind after its last
        include::partial$...[] was deleted was invisible to every
        orphaned-content check (docs-adb's hosts-online.adoc)."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/hosts-online.adoc",
            "IMPORTANT: some plain content, no tag markers\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "intro\n")

        ok, output = self.run_check(dt.check_partials_orphaned)
        self.assertFalse(ok)
        self.assertIn("hosts-online.adoc", output)

    def test_whole_file_partial_included_plainly_is_not_orphaned(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/hosts-online.adoc",
            "IMPORTANT: some plain content, no tag markers\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$hosts-online.adoc[]\n")

        ok, output = self.run_check(dt.check_partials_orphaned)
        self.assertTrue(ok, output)

    def test_tagged_partial_is_left_to_tags_orphaned_check(self):
        """A partial that has its own tag::/end:: regions is judged
        tag-by-tag by check_tags_orphaned instead -- check_partials_orphaned
        must not also flag it as a whole-file orphan just because it isn't
        pulled in via a plain/wildcarded include."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::used[]\nkept\nend::used[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[tag=used]\n")

        ok, output = self.run_check(dt.check_partials_orphaned)
        self.assertTrue(ok, output)

    def test_whole_file_partial_included_only_from_nav_adoc_is_not_orphaned(self):
        """Regression test for the docs-greengagedb false positive:
        nav_reference_utils.adoc/nav_reference_admin_schemas.adoc are each
        pulled in only via include::partial$...[] from nav.adoc itself (a
        long submenu factored out of the main nav tree), never from any
        pages/partials file. _collect_tag_usage only scanned pages/ and
        partials/ for include macros, so nav.adoc's own includes were
        invisible to the usage scan and this whole-file partial was
        wrongly reported orphaned."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/nav_reference_utils.adoc",
            "* xref:reference/utils/foo.adoc[]\n",
        )
        self.write("en/modules/ROOT/nav.adoc", "* xref:index.adoc[]\ninclude::partial$nav_reference_utils.adoc[]\n")

        ok, output = self.run_check(dt.check_partials_orphaned)
        self.assertTrue(ok, output)

    def test_cross_repo_usage_via_external_root_is_not_orphaned(self):
        self.antora_yml("en", "ADB")
        self.write("en/modules/ROOT/partials/hosts-online.adoc", "plain content, no tag markers\n")

        external_root = Path(tempfile.mkdtemp(prefix="docs_tool_ext_repo_"))
        (external_root / "en" / "modules" / "ROOT" / "pages").mkdir(parents=True)
        (external_root / "en" / "modules" / "ROOT" / "pages" / "index.adoc").write_text(
            "include::ADB:ROOT:partial$hosts-online.adoc[]\n", encoding="utf-8"
        )
        try:
            dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADBES={external_root}"])
            ok, output = self.run_check(dt.check_partials_orphaned)
            self.assertTrue(ok, output)
        finally:
            shutil.rmtree(external_root, ignore_errors=True)


class PagesBrokenRefsTests(FixtureTestCase):
    def test_page_filter_reports_only_selected_source_files(self):
        self.antora_yml("en", "TEST")
        selected = self.write("en/modules/ROOT/pages/selected.adoc",
                              "xref:missing-selected.adoc[Selected]\n")
        other = self.write("en/modules/ROOT/pages/other.adoc",
                           "xref:missing-other.adoc[Other]\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertFalse(ok)
        self.assertIn(str(selected), output)
        self.assertNotIn(str(other), output)
        self.assertIn("Total: 1 broken reference(s).", output)

    def test_page_filter_can_pass_while_unselected_file_is_broken(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/target.adoc", "= Target\n")
        self.write("en/modules/ROOT/pages/selected.adoc", "xref:target.adoc[Target]\n")
        other = self.write("en/modules/ROOT/pages/other.adoc", "xref:missing.adoc[Missing]\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertTrue(ok, output)
        self.assertNotIn(str(other), output)
        self.assertIn("OK: no broken", output)

    def test_page_filter_uses_the_partial_as_the_source_file(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/selected.adoc", "include::partial$snippet.adoc[]\n")
        partial = self.write("en/modules/ROOT/partials/snippet.adoc", "xref:missing.adoc[Missing]\n")
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)
        self.assertNotIn(str(partial), output)

        dt._PAGE_FILTER = {"names": {("snippet",)}, "dirs": set()}
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn(str(partial), output)

    def test_xref_without_brackets_is_broken_even_when_target_exists(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/target.adoc", "= Target\n")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:TEST:ROOT:target.adoc).\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("xref:TEST:ROOT:target.adoc (missing [])", output)

    def test_xref_with_space_before_brackets_is_broken(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/target.adoc", "= Target\n")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:target.adoc [Target].\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("xref:target.adoc (missing [])", output)

    def test_literal_xref_syntax_without_brackets_is_ignored(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "The xref: macro and \\xref:target.adoc are literal examples.\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_nested_include_uses_external_partials_own_component(self):
        """A partial shared with another component keeps its own context for
        nested includes, rather than resolving them in the including page."""
        self.antora_yml("en", "ADCM")
        self.write("en/modules/ROOT/partials/et/add-components.adoc",
                   "include::partial$typical-cluster/add-components.adoc[tag=part-01]\n")
        self.write("en/modules/ROOT/partials/typical-cluster/add-components.adoc",
                   "tag::part-01[]\nbody\nend::part-01[]\n")
        self.write("adb/en/antora.yml", "name: ADB\nversion: '1.0'\n")
        self.write("adb/en/modules/ROOT/pages/page.adoc",
                   "include::ADCM:ROOT:partial$et/add-components.adoc[]\n")
        dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={self.root / 'adb'}"])

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertTrue(ok, output)

    def test_nested_include_does_not_use_including_components_target(self):
        """A target that exists only in the including component must not make
        a nested include pass when the partial's own component lacks it."""
        self.antora_yml("en", "ADCM")
        self.write("en/modules/ROOT/partials/shared.adoc",
                   "include::partial$nested.adoc[]\n")
        self.write("adb/en/antora.yml", "name: ADB\nversion: '1.0'\n")
        self.write("adb/en/modules/ROOT/pages/page.adoc",
                   "include::ADCM:ROOT:partial$shared.adoc[]\n")
        self.write("adb/en/modules/ROOT/partials/nested.adoc", "wrong context\n")
        dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={self.root / 'adb'}"])

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertFalse(ok)
        self.assertIn("include::partial$nested.adoc", output)

    def test_quoted_and_negated_tag_includes_are_not_reported(self):
        """tag="name" and tag=!name resolve to tags that exist in the
        target; the quotes must not end up in the looked-up tag name."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/p.adoc",
                   "// tag::intro[]\nIntro\n// end::intro[]\n// tag::skip[]\nSkip\n// end::skip[]\n")
        self.write("en/modules/ROOT/pages/a.adoc",
                   "= A\n\ninclude::partial$p.adoc[tag=\"intro\"]\n\ninclude::partial$p.adoc[tag=!skip]\n")
        ok, out = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, out)

    def test_quoted_tag_that_does_not_exist_is_reported_without_quotes(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/p.adoc", "// tag::intro[]\nIntro\n// end::intro[]\n")
        self.write("en/modules/ROOT/pages/a.adoc", "= A\n\ninclude::partial$p.adoc[tag=\"nope\"]\n")
        ok, out = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("tag 'nope' not found", out)

    def test_same_page_xref_in_partial_uses_including_page_anchor(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "See <<partial-restore,partial restore>>.\n",
        )
        self.write(
            "en/modules/ROOT/pages/actions.adoc",
            "= Actions\n\ninclude::partial$shared.adoc[]\n\n"
            "[#partial-restore]\n== Partial restore\n",
        )

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertTrue(ok, output)

    def test_same_page_xref_in_nested_partial_uses_top_level_page_anchor(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/inner.adoc",
            "See <<details,Details>>.\n",
        )
        self.write(
            "en/modules/ROOT/partials/outer.adoc",
            "include::partial$inner.adoc[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "= Page\n\ninclude::partial$outer.adoc[]\n\n[#details]\n== Details\n",
        )

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertTrue(ok, output)

    def test_same_page_xref_in_partial_without_including_page_anchor_is_broken(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "See <<missing,Missing>>.\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "= Page\n\ninclude::partial$shared.adoc[]\n",
        )

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertFalse(ok)
        self.assertIn("xref:missing (anchor not found)", output)

    def test_same_page_xref_in_partial_respects_include_tags(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "tag::used[]\nSee <<details,Details>>.\nend::used[]\n"
            "tag::other[]\nOther content.\nend::other[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/with-anchor.adoc",
            "= With anchor\n\ninclude::partial$shared.adoc[tag=other]\n\n"
            "[#details]\n== Details\n",
        )
        self.write(
            "en/modules/ROOT/pages/with-xref.adoc",
            "= With xref\n\ninclude::partial$shared.adoc[tag=used]\n",
        )

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertFalse(ok)
        self.assertEqual(output.count("BROKEN"), 1)
        self.assertIn("xref:details (anchor not found)", output)

    def test_anchor_defined_right_after_a_table_cell_marker_resolves(self):
        """Regression test for the real docs-adpg configure-logging.adoc
        case: `a|[#log_min_messages]` -- an AsciiDoc-content table cell
        (a|) whose block-attribute list sits on the same line as the cell
        marker, right before the anchored paragraph -- must count as a
        real anchor, not just a bare `[#id]` alone on its own line."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/params.adoc",
            "= Params\n\n"
            "|===\n"
            "a|[#log_min_messages]\n"
            "log_min_messages\n"
            "|Description here\n"
            "|===\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:params.adoc#log_min_messages[the parameter]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_anchor_macro_in_a_table_cell_resolves(self):
        """Regression test for the real docs-adcm use-adcm-installer.adoc
        case: `|anchor:adcm-db-ssl-mode[]adcm-db-ssl-mode` -- AsciiDoc's
        inline anchor: macro, not [#id]/[[id]] -- defines a real,
        working anchor (confirmed against real Asciidoctor: renders
        `<a id="adcm-db-ssl-mode"></a>`), but the tool only recognized
        the other two forms and reported the link broken."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/params.adoc",
            "= Params\n\n"
            "|===\n"
            "|anchor:adcm-db-ssl-mode[]adcm-db-ssl-mode\n"
            "|Description\n"
            "|===\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:params.adoc#adcm-db-ssl-mode[x]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_anchor_macro_with_reftext_resolves(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/params.adoc",
                   "= Params\n\nCustom anchor:my-id[Custom label] text.\n")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:params.adoc#my-id[x]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_escaped_anchor_macro_does_not_resolve(self):
        """Verified against real Asciidoctor: a leading backslash escapes
        anchor:id[] into literal text (`anchor:my-id[]`), not a real
        anchor -- must still be reported broken, not loosened into a
        false pass."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/params.adoc",
                   "= Params\n\nEscaped \\anchor:my-id[] text.\n")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:params.adoc#my-id[x]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("my-id", output)

    def test_anchor_macro_inside_an_unrequested_tagged_region_is_broken(self):
        """Mirrors test_anchor_inside_an_unrequested_tagged_region_is_
        broken -- the tag= scoping _anchor_exists already does for
        [#id]/[[id]] must apply to anchor:id[] too, since both are found
        by the same per-line scan."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/common.adoc",
            "tag::wanted[]\nWanted content.\nend::wanted[]\n"
            "tag::other[]\nanchor:other-anchor[]Other content.\nend::other[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/source.adoc",
            "= Source\n\ninclude::partial$common.adoc[tag=wanted]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:source.adoc#other-anchor[Other]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("other-anchor", output)

    def test_anchor_mid_line_in_a_list_item_resolves(self):
        """Regression test for the real docs-adbes adbm-run-actions.adoc
        case: `* [#flag-fail]*_Fail on low space_* -- a flag that...` --
        an inline anchor with text both before (the list marker) and
        after (the bold-italic phrase) on the same line. Verified against
        real Asciidoctor that this creates a working anchor; the old
        regex required the WHOLE line to be just `[#id]`, so it missed
        anything with trailing content after the closing `]`."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/actions.adoc",
            "= Actions\n\n"
            "* [#flag-fail]*_Fail on low space_* -- a flag that indicates something.\n"
            "* Another item.\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:actions.adoc#flag-fail[Fail on low space]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_anchor_followed_by_a_space_does_not_resolve(self):
        """Verified against real Asciidoctor: a space right after `[#id]`
        breaks the anchor outright -- it renders as literal text and logs
        "possible invalid reference" instead of attaching to anything.
        Must still be reported broken, not loosened into a false pass."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/actions.adoc",
            "= Actions\n\n"
            "[#flag-fail] *_Fail on low space_* -- with a space after the anchor.\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:actions.adoc#flag-fail[Fail on low space]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("flag-fail", output)

    def test_anchor_inside_a_qualified_no_family_include_resolves(self):
        """Regression test for the real docs-adbes report: an anchor
        living inside a region pulled in via a bare component:module:
        page.adoc include target with no page$ marker at all
        (include::ADB:how-to:metrics.adoc[tag=open_grafana]) -- Antora
        defaults that to the page family and resolves it fine (same as
        a qualified xref with no family marker), but
        _collect_include_partials used to require an explicit page$/
        partial$ marker to even recognize the line as an include at
        all, so it never walked into the external file to look for the
        anchor -- fixed by it reusing _resolve_include_target instead of
        its own narrower, independently-drifting copy of that logic."""
        self.antora_yml("en", "TEST")
        ext = Path(self._tmpdir) / "sibling"
        (ext / "en" / "modules" / "how-to" / "pages").mkdir(parents=True)
        (ext / "en/modules/how-to/pages/metrics.adoc").write_text(
            "= Metrics\n\n"
            "tag::open_grafana[]\n"
            "[#open_grafana]To open Grafana, do this.\n"
            "end::open_grafana[]\n"
        )
        dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={ext}"])
        self.write(
            "en/modules/ROOT/pages/metrics.adoc",
            "= Metrics\n\ninclude::ADB:how-to:metrics.adoc[tag=open_grafana]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:metrics.adoc#open_grafana[Open Grafana]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_anchor_inside_an_unrequested_tagged_region_is_broken(self):
        """Regression test for a real bug: an anchor used to count as
        reachable just because it lived SOMEWHERE in a file reached
        through SOME include chain, regardless of which tagged region
        that chain's include::...[tag=...] actually requested. A
        heading inside tag::other[] that the include never asks for
        must not resolve -- the rendered page has no such anchor."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/common.adoc",
            "tag::wanted[]\nWanted content.\nend::wanted[]\n"
            "tag::other[]\n[#other-anchor]\nOther content.\nend::other[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/source.adoc",
            "= Source\n\ninclude::partial$common.adoc[tag=wanted]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:source.adoc#other-anchor[Other]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("other-anchor", output)

    def test_anchor_inside_a_requested_tagged_region_still_resolves(self):
        """Companion to the above -- the tag-scoping fix must not become
        too strict and start rejecting anchors that ARE actually pulled
        in."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/common.adoc",
            "tag::wanted[]\n[#wanted-anchor]\nWanted content.\nend::wanted[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/source.adoc",
            "= Source\n\ninclude::partial$common.adoc[tag=wanted]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:source.adoc#wanted-anchor[Wanted]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_same_partial_included_twice_with_different_tags_both_resolve(self):
        """Guards the seen-dedup key change (file+scope, not bare file):
        the same partial included at two different call sites with two
        different, non-overlapping tags is a real, common pattern, and
        both regions must be checked, not just whichever one the dedup
        reached first."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/common.adoc",
            "tag::a[]\n[#anchor-a]\nSection A.\nend::a[]\n"
            "tag::b[]\n[#anchor-b]\nSection B.\nend::b[]\n",
        )
        self.write("en/modules/ROOT/pages/source-a.adoc",
                   "= A\n\ninclude::partial$common.adoc[tag=a]\n")
        self.write("en/modules/ROOT/pages/source-b.adoc",
                   "= B\n\ninclude::partial$common.adoc[tag=b]\n")
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "xref:source-a.adoc#anchor-a[A]\nxref:source-b.adoc#anchor-b[B]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_negated_tag_region_is_broken(self):
        """tags=**;!b -- an anchor inside the negated region b must be
        broken even though the wildcard would otherwise pull in
        everything else."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/common.adoc",
            "tag::a[]\n[#anchor-a]\nSection A.\nend::a[]\n"
            "tag::b[]\n[#anchor-b]\nSection B.\nend::b[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/source.adoc",
            "= Source\n\ninclude::partial$common.adoc[tags=**;!b]\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "xref:source.adoc#anchor-a[A]\nxref:source.adoc#anchor-b[B]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertEqual(output.count("BROKEN"), 1)
        self.assertIn("anchor-b", output)

    def test_include_inside_an_excluded_region_is_not_followed(self):
        """An include:: line that itself sits inside a tagged region the
        outer include doesn't request must not be followed at all --
        this covers a nested include inside an excluded region, not just
        plain content inside one."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/inner.adoc",
                   "[#inner-anchor]\nInner content.\n")
        self.write(
            "en/modules/ROOT/partials/outer.adoc",
            "tag::wanted[]\nWanted content.\nend::wanted[]\n"
            "tag::skipped[]\ninclude::partial$inner.adoc[]\nend::skipped[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/source.adoc",
            "= Source\n\ninclude::partial$outer.adoc[tag=wanted]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:source.adoc#inner-anchor[Inner]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("inner-anchor", output)

    def test_explicit_id_above_heading_suppresses_the_autoid(self):
        """Regression test for a real bug, verified against real
        Asciidoctor: `[#explicit]` directly above a heading REPLACES its
        auto-generated id entirely (confirmed: renders id="explicit"
        only, never also the heading-text-derived id). #explicit must
        resolve; the heading-text-derived id must not."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/target.adoc",
                   "= Target\n\n[#explicit]\n== Some Heading Text\n")
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "xref:target.adoc#explicit[Explicit]\n"
            "xref:target.adoc#some-heading-text[Auto]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("some-heading-text", output)
        self.assertEqual(output.count("BROKEN"), 1)

    def test_explicit_id_with_a_role_attribute_line_between_still_suppresses(self):
        """A `[.role]`/`[discrete]`-style attribute line between the
        explicit ID and the heading doesn't cancel the suppression."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/target.adoc",
                   "= Target\n\n[#explicit]\n[.role]\n== Some Heading Text\n")
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "xref:target.adoc#explicit[Explicit]\n"
            "xref:target.adoc#some-heading-text[Auto]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("some-heading-text", output)

    def test_inline_double_bracket_anchor_within_heading_does_not_suppress_autoid(self):
        """Verified against real Asciidoctor: `== [[id]]Title` does NOT
        replace the heading's auto-id the way a block-ID line above it
        does -- it adds an extra, separate anchor alongside the normal
        one (`<h2 id="_title"><a id="id"></a>Title</h2>`). Both the
        inline anchor and the heading's own auto-id must resolve."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/target.adoc",
                   "= Target\n\n== [[myid]]Some Heading Text\n")
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "xref:target.adoc#myid[Extra]\n"
            "xref:target.adoc#some-heading-text[Auto]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_anchor_inside_external_components_own_bare_module_include_resolves(self):
        """Regression test for a real report: checking
        docs-adbes with --external-root ADB=../docs-adb produced
        `note: N referenced component(s) left unchecked -- blog,
        get-started, how-to` -- get-started/how-to are real modules
        inside ADB's own content, not external components. Root cause:
        when a qualified xref (xref:ADB:how-to:metrics.adoc#anchor[])
        sends the anchor check walking into ADB's own content, and that
        content itself pulls in a FURTHER bare module-qualified include
        (e.g. include::get-started:partial$x.adoc[] written inside
        docs-adb itself, referencing one of its own sibling modules),
        that further include used to keep resolving against this
        repo's own modules instead of ADB's, so it looked like an
        unregistered external component and the anchor inside it was
        never found -- reported broken even though Antora renders it
        fine."""
        self.antora_yml("en", "TEST")
        ext = Path(self._tmpdir) / "sibling-adb"
        (ext / "en" / "modules" / "get-started" / "partials").mkdir(parents=True)
        (ext / "en/modules/get-started/partials/conn.adoc").write_text(
            "[#open_grafana]To open Grafana, do this.\n"
        )
        (ext / "en" / "modules" / "how-to" / "pages").mkdir(parents=True)
        (ext / "en/modules/how-to/pages/metrics.adoc").write_text(
            "= Metrics\n\ninclude::get-started:partial$conn.adoc[]\n"
        )
        dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={ext}"])
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:ADB:how-to:metrics.adoc#open_grafana[Open Grafana]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_self_qualified_own_component_image_resolves(self):
        """Regression test for the docs-adcm scenario:
        image::ADCM:ROOT:pic.png[] written inside docs-adcm's own content
        must resolve against this repo's own modules, not be silently
        skipped as an unregistered external component."""
        self.antora_yml("en", "ADCM")
        self.write("en/modules/ROOT/partials/snippet.adoc", "image::ADCM:ROOT:pic.png[]\n")
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[]\n")
        self.write("en/modules/ROOT/images/pic.png", "real")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_self_qualified_own_component_missing_image_is_broken(self):
        self.antora_yml("en", "ADCM")
        self.write("en/modules/ROOT/partials/snippet.adoc", "image::ADCM:ROOT:missing.png[]\n")
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("missing.png", output)

    def test_self_qualified_explicit_empty_module_xref_resolves(self):
        """Regression test for the docs-greengagedb scenario:
        xref:docs-gg::connect_with_psql.adoc[] -- Antora's explicit-empty-
        module form ("component::page", double colon) meaning the same
        thing as "component:page" (module omitted) -- must resolve to
        ROOT, not be reported broken with a stray leading ':' left in the
        path (the bug produced exactly "xref::connect_with_psql.adoc" in
        the report, one colon short of the real target)."""
        self.antora_yml("en", "docs-gg")
        self.write("en/modules/ROOT/pages/connect_with_psql.adoc", "content\n")
        self.write("en/modules/ROOT/partials/snippet.adoc",
                    "xref:docs-gg::connect_with_psql.adoc[]\n")
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_self_qualified_explicit_empty_module_missing_xref_is_broken(self):
        self.antora_yml("en", "docs-gg")
        self.write("en/modules/ROOT/partials/snippet.adoc",
                    "xref:docs-gg::missing.adoc[]\n")
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("missing.adoc", output)

    def test_different_unregistered_component_is_left_unchecked(self):
        """A reference into a genuinely different, unregistered component
        must stay silently skipped, not get validated as if it were this
        repo's own content."""
        self.antora_yml("en", "ADCM")
        self.write("en/modules/ROOT/pages/page.adoc", "image::ADPG:ROOT:whatever.png[]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_qualified_include_without_family_marker_defaults_to_page(self):
        """Regression test: include::ADB:how-to:metrics.adoc[tag=x] (no
        page$/partial$/example$ marker) must default to the page family,
        the same way a bare xref:module:page.adoc[] already does -- not
        fall back to "relative to the including file's own directory"."""
        self.antora_yml("en", "ADB")
        self.write("en/modules/how-to/pages/metrics.adoc", "content\n")
        self.write("en/modules/ROOT/pages/page.adoc", "include::ADB:how-to:metrics.adoc[]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_link_to_attachmentsdir_resolves(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/attachments/sample.csv", "a,b\n")
        self.write("en/modules/ROOT/pages/page.adoc", "link:{attachmentsdir}/sample.csv[Download]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_link_to_missing_attachmentsdir_file_is_broken(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "link:{attachmentsdir}/missing.csv[Download]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("missing.csv", output)

    def test_link_to_external_url_is_skipped(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "link:https://example.com/foo[External]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_link_to_missing_relative_file_is_broken(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc", "link:missing-sibling.txt[Download]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("missing-sibling.txt", output)

    def test_include_tag_not_present_in_target_is_broken(self):
        """Regression test for the connections.adoc bug: the target file
        exists, but the requested tag= doesn't match any tag::NAME[] region
        in it (e.g. a rename left the include pointing at the old name).
        Asciidoctor silently renders nothing for this, so a plain
        file-exists check missed it -- it must be reported as broken."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::allow-remote-connections1[]\nbody\nend::allow-remote-connections1[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[tag=allow-remote-connections]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("allow-remote-connections", output)
        self.assertIn("not found", output)

    def test_include_tag_present_in_target_is_not_broken(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::intro[]\nbody\nend::intro[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[tag=intro]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_include_without_tag_attribute_does_not_check_tags(self):
        """A plain include (no tag=/tags=) pulls in the whole file, so a
        target with no tag regions at all -- or different ones -- must not
        be flagged; only an explicit tag= request is checked."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/snippet.adoc", "plain content, no tags\n")
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$snippet.adoc[]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_version_pinned_xref_is_left_unchecked(self):
        """Regression test for the docs-adbes scenario: a version-pinned
        Antora xref (e.g. "6.29.1.1@ADB:tutorials:external-db.adoc[]",
        linking to a specific past ADB release) must not be reported
        broken just because "6.29.1.1@ADB" doesn't start with a letter and
        so isn't recognized as a component prefix -- it's left unchecked
        the same way any other unregistered external component is, even
        with --external-root ADB=... registered, since that root only
        holds the current checkout, not the pinned historical version."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "xref:6.29.1.1@ADB:tutorials:external-db.adoc[]\n")

        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

        external = Path(tempfile.mkdtemp(prefix="docs_tool_ext_pin_"))
        (external / "en" / "modules" / "ROOT").mkdir(parents=True)
        try:
            dt.EXTERNAL_COMPONENTS = dt._load_external_components([f"ADB={external}"])
            ok, output = self.run_check(dt.check_pages_broken_refs)
            self.assertTrue(ok, output)
        finally:
            shutil.rmtree(external, ignore_errors=True)

    def test_version_pinned_include_does_not_count_as_tag_usage(self):
        """A tag only ever pulled in via a version-pinned include must
        still be reported orphaned -- the tool can't verify usage against
        a pinned historical version it doesn't have checked out."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/snippet.adoc",
            "tag::example[]\nbody\nend::example[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "include::6.29.1.1@ADB:how-to:metrics.adoc[tag=example]\n",
        )

        ok, output = self.run_check(dt.check_tags_orphaned)
        self.assertFalse(ok)
        self.assertIn("tag::example[]", output)

    def test_xref_attribute_set_by_an_including_page_resolves(self):
        """Regression test for a real docs-adb report: a shared partial
        writes xref:{attr}/page.adoc[] where :attr: is a "parameterized
        partial" set by whichever PAGE includes it, not defined in the
        partial's own file at all. Antora assembles one continuous
        document per rendered page, so the attribute IS visible there --
        this must resolve, not be reported broken using the literal,
        un-substituted `{attr}` form."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/sub/target.adoc",
            "= Target\n\n[#anchor]\n== Section\n",
        )
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "See xref:{install-path}/target.adoc#anchor[link].\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            ":install-path: ROOT:sub\n\ninclude::partial$shared.adoc[]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_xref_attribute_tried_against_every_known_including_page(self):
        """Two different pages set the same attribute to two DIFFERENT
        values (the real docs-adb case: :monitoring-install-path: set
        differently by online-install/ vs offline-install/ index.adoc,
        both including the same partial) -- the reference must resolve
        as long as AT LEAST ONE of them makes it work, even though the
        OTHER one's value doesn't point anywhere real."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/real-target.adoc", "= Real\n")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "See xref:{install-path}.adoc[link].\n",
        )
        self.write(
            "en/modules/ROOT/pages/page-a.adoc",
            ":install-path: nonexistent\n\ninclude::partial$shared.adoc[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/page-b.adoc",
            ":install-path: real-target\n\ninclude::partial$shared.adoc[]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_xref_attribute_not_set_by_any_including_page_still_broken(self):
        """No known includer defines the attribute at all -- still left
        unresolved and reported, same as before this feature existed
        (the documented fallback for a genuinely unknown attribute)."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "See xref:{install-path}.adoc[link].\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::partial$shared.adoc[]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("{install-path}", output)

    def test_xref_attribute_defined_by_includer_but_still_broken_is_reported(self):
        """Every known includer defines the attribute, but NONE of their
        values resolve to a real page -- must still be reported broken
        (using the un-substituted literal form, same as the "nothing
        known works" case), not silently passed."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "See xref:{install-path}.adoc[link].\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            ":install-path: nonexistent\n\ninclude::partial$shared.adoc[]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("{install-path}", output)

    def test_xref_attribute_resolution_respects_tag_scoping(self):
        """The including page's attrs context is only recorded because
        it genuinely includes the partial -- an unrelated page that
        happens to define the same attribute name but does NOT include
        this partial at all must not count as a candidate."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/real-target.adoc", "= Real\n")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "See xref:{install-path}.adoc[link].\n",
        )
        self.write(
            "en/modules/ROOT/pages/unrelated.adoc",
            ":install-path: real-target\n\nNo include here at all.\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::partial$shared.adoc[]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("{install-path}", output)

    def test_xref_in_never_included_tag_region_of_partial_not_reported(self):
        """Regression test for the real docs-adb report: a partial carries
        a broken xref inside tag::unused[] while every include:: of that
        partial asks for other tags -- the region renders nowhere, so the
        reference can't be a broken link on any built page and must not
        be reported (the dead region itself is RF06's signal)."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "tag::unused[]\nSee xref:nowhere.adoc[link].\nend::unused[]\n"
            "tag::used[]\nPlain body.\nend::used[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::partial$shared.adoc[tag=used]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_xref_in_included_tag_region_of_partial_still_reported(self):
        """Control for the above: the same broken xref inside a region an
        include:: DOES pull in renders on the built page and must still
        be reported."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "tag::used[]\nSee xref:nowhere.adoc[link].\nend::used[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::partial$shared.adoc[tag=used]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("nowhere.adoc", output)

    def test_xref_outside_tag_regions_of_partial_still_checked(self):
        """Conservative on purpose: regionless lines of a partial that is
        only ever included via tag= don't render either, but they stay
        checked -- latent-bug signal for whoever includes the file whole
        next."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "tag::used[]\nPlain body.\nend::used[]\n"
            "See xref:nowhere.adoc[link].\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::partial$shared.adoc[tag=used]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("nowhere.adoc", output)

    def test_whole_file_include_makes_every_tag_region_live(self):
        """A no-tag include pulls the whole file, so a broken xref inside
        any region of it must still be reported."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "tag::any[]\nSee xref:nowhere.adoc[link].\nend::any[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::partial$shared.adoc[]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("nowhere.adoc", output)

    def test_negated_tag_include_keeps_other_regions_live(self):
        """tags=**;!used pulls everything EXCEPT that region, so a broken
        xref inside a different region still renders and must still be
        reported."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "tag::used[]\nPlain body.\nend::used[]\n"
            "tag::other[]\nSee xref:nowhere.adoc[link].\nend::other[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::partial$shared.adoc[tags=**;!used]\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("nowhere.adoc", output)

    def test_attribute_xref_in_dead_region_is_not_reported(self):
        """The exact reported docs-adb shape: an attribute-parameterized
        xref target inside a never-included region, with a live includer
        of a DIFFERENT region that defines the attribute to a value that
        resolves nowhere. The dead-region skip must fire before the
        attribute-context fallback even runs -- otherwise the fallback
        fails on a target that renders nowhere and a bogus BROKEN line
        is printed."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/real.adoc", "= Real\n")
        self.write(
            "en/modules/ROOT/partials/shared.adoc",
            "tag::unused[]\nSee xref:{p}/real.adoc[link].\nend::unused[]\n"
            "tag::used[]\nPlain body.\nend::used[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            ":p: nowhere-dir\n\ninclude::partial$shared.adoc[tag=used]\n",
        )
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, output)

    def test_broken_page_message_keeps_the_fragment(self):
        """The BROKEN line must name the target as written: a missing
        page linked with #fragment used to be reported without it."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:missing-page.adoc#some-anchor[link].\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("xref:missing-page.adoc#some-anchor", output)

    def test_broken_anchor_message_keeps_the_fragment(self):
        """Same for the anchor-only branch (a target with no page part):
        the fragment is part of what the author wrote and must survive
        into the report."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:no-such-anchor#some-fragment[link].\n")
        ok, output = self.run_check(dt.check_pages_broken_refs)
        self.assertFalse(ok)
        self.assertIn("xref:no-such-anchor#some-fragment", output)


class PagesMissingXrefTextTests(FixtureTestCase):
    def test_section_document_and_titled_block_targets_pass(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/other.adoc", "= Other page\n")
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "= Page\n\n"
            "<<section,>> <<paragraph,>> <<table,>> <<example,>> <<other.adoc>>\n\n"
            "[#section]\n== Example section\n\n"
            "[[paragraph]]\n.Paragraph title\nText\n\n"
            "[[table]]\n.Table title\n|===\n|A\n|===\n\n"
            "[[example]]\n.Example title\n====\nText\n====\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertTrue(ok, output)

    def test_description_list_target_is_flagged_but_example_sections_pass(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/diskquota.adoc",
            "= Disk quota\n\n"
            "Set <<diskquota_naptime,>>; see <<example_soft_schema_quota,>> and <<example_hard_limit,>>.\n\n"
            "[#example_soft_schema_quota]\n== Example: using a schema disk quota\n\n"
            "[#example_hard_limit]\n== Example: setting a hard limit\n\n"
            "[[diskquota_naptime]]\ndiskquota.naptime::\nDescription\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertFalse(ok)
        self.assertIn("diskquota.adoc:3  ", output)
        self.assertIn("<<diskquota_naptime,>>", output)
        self.assertNotIn("example_soft_schema_quota", output)
        self.assertNotIn("example_hard_limit", output)
        self.assertIn("Total: 1 shorthand xref(s)", output)

    def test_no_comma_and_whitespace_only_labels_are_checked(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "<<term>> and <<term, >>\n\n[[term]]\nparameter::\nDescription\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertFalse(ok)
        self.assertEqual(output.count("BROKEN"), 2, output)

    def test_explicit_link_or_target_text_passes(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "<<plain,Custom link>> <<labeled,>> <<inline,>>\n\n"
            "[[plain]]\nplain_parameter::\nDescription\n\n"
            "[[labeled,Custom target]]\nlabeled_parameter::\nDescription\n\n"
            "anchor:inline[Inline target] text\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertTrue(ok, output)

    def test_same_line_description_list_terms_supply_reference_text(self):
        self.write(
            "en/modules/ROOT/pages/analyzedb.adoc",
            "<<full>> <<parallel_level>> <<clean_last>> <<clean_all>>\n\n"
            "[[full]]--full::\nDescription\n\n"
            "[[parallel_level]]-p <parallel_level>::\nDescription\n\n"
            "[[clean_last]]--clean_last::\nDescription\n\n"
            "[[clean_all]]--clean_all::\nDescription\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertTrue(ok, output)

    def test_untitled_paragraph_is_flagged(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "See <<details,>>.\n\n[[details]]\nUntitled paragraph.\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertFalse(ok)
        self.assertIn("<<details,>>", output)

    def test_cross_page_anchor_uses_target_title_or_reftext(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/target.adoc",
            "= Target\n\n[#section]\n== Target section\n\n"
            "[[term]]\nparameter::\nDescription\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "<<target.adoc#section,>> and <<target.adoc#term,>>\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertFalse(ok)
        self.assertNotIn("target.adoc#section", output)
        self.assertIn("<<target.adoc#term,>>", output)

    def test_missing_target_is_only_an_rf01_finding(self):
        self.write("en/modules/ROOT/pages/page.adoc", "See <<missing,>>.\n")

        text_ok, text_output = self.run_check(dt.check_pages_missing_xref_text)
        refs_ok, refs_output = self.run_check(dt.check_pages_broken_refs)

        self.assertTrue(text_ok, text_output)
        self.assertFalse(refs_ok)
        self.assertIn("xref:missing (anchor not found)", refs_output)

    def test_rf01_resolves_valid_shorthand_targets(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/target.adoc",
            "= Target\n\n[#section]\n== Section title\n",
        )
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "<<target.adoc#section,Section>> <<target.adoc,Target>>\n",
        )

        ok, output = self.run_check(dt.check_pages_broken_refs)

        self.assertTrue(ok, output)

    def test_comments_literal_blocks_and_escaped_xrefs_are_skipped(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "// <<missing,>>\n\\<<missing,>>\n----\n<<missing,>>\n----\n",
        )

        text_ok, text_output = self.run_check(dt.check_pages_missing_xref_text)
        refs_ok, refs_output = self.run_check(dt.check_pages_broken_refs)

        self.assertTrue(text_ok, text_output)
        self.assertTrue(refs_ok, refs_output)

    def test_ru_side_is_checked(self):
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "См. <<parameter,>>.\n\n[[parameter]]\nparameter::\nОписание\n",
        )

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertFalse(ok)
        self.assertIn(str(Path("ru/modules/ROOT/pages/page.adoc")), output)

    def test_page_filter_limits_findings(self):
        selected = self.write(
            "en/modules/ROOT/pages/selected.adoc",
            "<<selected_term,>>\n\n[[selected_term]]\nselected::\nDescription\n",
        )
        other = self.write(
            "en/modules/ROOT/pages/other.adoc",
            "<<other_term,>>\n\n[[other_term]]\nother::\nDescription\n",
        )
        dt._PAGE_FILTER = {"names": {("selected",)}, "dirs": set()}

        ok, output = self.run_check(dt.check_pages_missing_xref_text)

        self.assertFalse(ok)
        self.assertIn(str(selected), output)
        self.assertNotIn(str(other), output)

    def test_target_inside_nested_include_is_checked(self):
        self.write("en/modules/ROOT/partials/inner.adoc", "[[term]]\nparameter::\nDescription\n")
        self.write("en/modules/ROOT/partials/outer.adoc", "include::partial$inner.adoc[]\n")
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "See <<term,>>.\n\ninclude::partial$outer.adoc[]\n",
        )

        text_ok, text_output = self.run_check(dt.check_pages_missing_xref_text)
        refs_ok, refs_output = self.run_check(dt.check_pages_broken_refs)

        self.assertFalse(text_ok)
        self.assertIn("<<term,>>", text_output)
        self.assertTrue(refs_ok, refs_output)


class PagesNoYoTests(FixtureTestCase):
    def test_yo_is_flagged(self):
        self.write("ru/modules/ROOT/pages/page.adoc", "Настройте параметр для Ёлка и ёж.\n")
        ok, output = self.run_check(dt.check_pages_no_yo)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_no_yo_passes(self):
        self.write("ru/modules/ROOT/pages/page.adoc", "Настройте параметр елка.\n")
        ok, _ = self.run_check(dt.check_pages_no_yo)
        self.assertTrue(ok)

    def test_page_author_attribute_is_exempt(self):
        self.write("ru/modules/ROOT/pages/page.adoc", ":page-author: Фёдоров\n\nОбычный текст.\n")
        ok, _ = self.run_check(dt.check_pages_no_yo)
        self.assertTrue(ok)

    def test_page_author_exemption_does_not_leak_to_other_lines(self):
        self.write("ru/modules/ROOT/pages/page.adoc", ":page-author: Фёдоров\n\nОн живёт здесь.\n")
        ok, output = self.run_check(dt.check_pages_no_yo)
        self.assertFalse(ok)
        self.assertIn("живёт", output)

    def test_en_pages_are_not_scanned(self):
        self.write("en/modules/ROOT/pages/page.adoc", "This mentions ёж as a loanword.\n")
        ok, _ = self.run_check(dt.check_pages_no_yo)
        self.assertTrue(ok)


class PagesRuLatinHomoglyphsTests(FixtureTestCase):
    def test_mixed_script_word_is_flagged(self):
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Настройте PAMавторизацию для example входа.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertFalse(ok)
        self.assertIn("PAMавторизацию", output)

    def test_standalone_homoglyph_letter_is_flagged(self):
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Взаимодействие c другими example службами.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertFalse(ok)
        self.assertIn("'c'", output)

    def test_hyphenated_identifier_is_not_flagged(self):
        """gcc-c++/xerces-c-devel-style identifiers leave a bare single
        letter between hyphens -- must not be treated as a standalone
        homoglyph typo."""
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Пакет называется xerces-c-devel для example сборки.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertTrue(ok, output)

    def test_parenthetical_enum_code_is_not_flagged(self):
        """Postgres catalog docs' own "SHARED_DEPENDENCY_OWNER (o)" enum-code
        convention must not be flagged as a typo'd Cyrillic letter."""
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Тип SHARED_DEPENDENCY_OWNER (o) example используется здесь.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertTrue(ok, output)

    def test_pipe_delimited_short_code_is_not_flagged(self):
        """pg_dump.adoc-style "c | custom" description-list short codes must
        not be flagged."""
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "c | custom example формат вывода.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertTrue(ok, output)

    def test_bold_italic_ui_string_is_not_flagged(self):
        """DBeaver-style "*_Connect to a database_*" verbatim UI quoting is
        kept in English by convention; the standalone "a" inside it must not
        be flagged."""
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Нажмите *_Connect to a database_* example чтобы продолжить.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertTrue(ok, output)

    def test_uppercase_c_is_not_flagged(self):
        """Uppercase Latin C collides with real usage like "the C language";
        the standalone-letter check is deliberately lowercase-only."""
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "В языках, отличных от SQL и C, example используется другой синтаксис.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertTrue(ok, output)

    def test_description_attribute_value_is_flagged(self):
        """:description:/:page-htmltitle: are ":"-prefixed structural
        attribute lines that _iter_prose_lines skips wholesale, but their
        values render as real Russian prose (<meta description>/<title>)
        and must still be scanned for homoglyph typos."""
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":description: Работа c example базой данных.\n"
                    "\n"
                    "Текст страницы.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertFalse(ok)
        self.assertIn("'c'", output)

    def test_other_attribute_lines_still_not_scanned(self):
        """Non-prose attribute lines (e.g. :page-author:) must stay out of
        scope -- only :description:/:page-htmltitle: values are scanned."""
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":page-author: c example\n"
                    "\n"
                    "Текст страницы.\n")
        ok, output = self.run_check(dt.check_pages_ru_latin_homoglyphs)
        self.assertTrue(ok, output)


class PagesFilePathItalicsTests(FixtureTestCase):
    def test_extension_whitelist_match_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "Edit the postgresql.conf file to change settings.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertFalse(ok)
        self.assertIn("postgresql.conf", output)

    def test_absolute_dir_path_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "The configuration lives under /etc/postgresql/data for this cluster.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertFalse(ok)
        self.assertIn("/etc/postgresql/data", output)

    def test_bare_basename_with_phrase_is_flagged(self):
        """"src" is only flagged with the "a/the X folder" grammar gate,
        unlike the unambiguous basenames below."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "Copy the compiled binaries into the src folder before packaging.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertFalse(ok)
        self.assertIn("src", output)

    def test_unambiguous_basename_is_flagged_without_phrase(self):
        """"bin" is flagged on bold/code-span alone, with no "a/the X
        folder" phrase required."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "The install places scripts under `bin` for convenience.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertFalse(ok)
        self.assertIn("bin", output)

    def test_compound_underscore_or_slash_word_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "Check the greengage_path folder and the backup/adb folder for the installed binaries.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertFalse(ok)
        self.assertIn("greengage_path", output)
        self.assertIn("backup/adb", output)

    def test_code_span_word_before_file_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "Delete the `backup` folder once the migration finishes.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertFalse(ok)
        self.assertIn("backup", output)

    def test_camelcase_parameter_name_is_not_flagged(self):
        """A camelCase code-span word before "directory" reads as a config
        parameter name (e.g. zookeeper's `dataLogDir`), not a literal Unix
        directory name."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "Configure the `dataLogDir` directory for dedicated disk usage.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertTrue(ok, output)

    def test_generic_noun_format_descriptor_is_not_flagged(self):
        """pg_dump's own "the `directory` archive format" names a format,
        not a literal directory."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "Parallel dumps are only supported for the `directory` archive format.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertTrue(ok, output)

    def test_dotfile_mention_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "For example, edit .bashrc to update your shell startup.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertFalse(ok)
        self.assertIn(".bashrc", output)

    def test_already_italicized_is_not_flagged(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "Edit the _postgresql.conf_ file to change settings.\n")
        ok, output = self.run_check(dt.check_pages_file_path_italics)
        self.assertTrue(ok, output)


class PagesTableCellPeriodsTests(FixtureTestCase):
    def test_last_line_of_cell_with_period_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\n|Description\n\nSome description sentence.\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertFalse(ok)
        self.assertIn("Some description sentence.", output)

    def test_list_in_cell_is_exempt(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\n|Options\n\n* First item.\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertTrue(ok, output)

    def test_admonition_in_cell_is_exempt(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\n|Warning\n\nNOTE: This requires elevated privileges.\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertTrue(ok, output)

    def test_abbreviation_exceptions(self):
        self.antora_yml("ru", "TEST")
        self.write(
            "ru/modules/ROOT/pages/table_a.adoc",
            "|===\n|Ссылка\n\nПодробнее см. документацию и т.д.\n|===\n",
        )
        self.write(
            "ru/modules/ROOT/pages/table_b.adoc",
            "|===\n|Мин.\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertTrue(ok, output)

    def test_missing_period_before_a_trailing_note_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\na|The default value is `-1`.\nWhen unset the group uses the "
            "server parameter instead\n\nNOTE: This behaviour changed in 7.0.\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertFalse(ok)
        self.assertIn("NO PERIOD before a trailing NOTE", output)
        self.assertIn("server parameter instead", output)

    def test_all_admonition_types_are_covered_and_named(self):
        self.antora_yml("en", "TEST")
        for label in ("NOTE", "TIP", "WARNING", "IMPORTANT", "CAUTION"):
            self.write(
                f"en/modules/ROOT/pages/t_{label}.adoc",
                f"|===\na|A full sentence with no closing period here\n\n"
                f"{label}: Some caveat text.\n|===\n",
            )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertFalse(ok)
        for label in ("NOTE", "TIP", "WARNING", "IMPORTANT", "CAUTION"):
            self.assertIn(f"NO PERIOD before a trailing {label}", output)

    def test_missing_period_before_a_trailing_note_block_is_flagged(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\na|Some full sentence with no closing period\n\n[NOTE]\n====\n"
            "A block admonition.\n====\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertFalse(ok)
        self.assertIn("no closing period", output)

    def test_terminated_prose_before_a_note_is_not_flagged(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\na|This sentence already ends properly.\n\nNOTE: Extra context.\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertTrue(ok, output)

    def test_short_label_before_a_note_is_not_flagged(self):
        """A one/two-word cell label ahead of the NOTE is not prose."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\na|Memory limit\n\nNOTE: Defaults to unlimited.\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertTrue(ok, output)

    def test_prose_after_the_note_means_the_note_is_not_trailing(self):
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\na|A sentence with no period here\n\nNOTE: Caveat.\n\n"
            "A closing sentence with no period either\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        # the NOTE isn't the cell's tail, so the pre-NOTE line isn't judged;
        # the actual last line has no period, which is the normal (good) case
        self.assertTrue(ok, output)

    def test_multi_cell_single_line_is_split(self):
        """A compact header-style row packs several plain "|"-cells on one
        physical line; each must be checked individually, not just the last
        one on the line."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\n|Algorithm |Compression ratio. |Min |Max\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_table_cell_periods)
        self.assertFalse(ok)
        self.assertIn("Compression ratio.", output)


class PagesListItemPunctuationTests(FixtureTestCase):
    def test_uppercase_plain_text_with_semicolon_is_flagged(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "Two monitoring options are supported:\n\n"
            "* Based on Prometheus and Grafana;\n"
            "* based on VictoriaMetrics and Grafana.\n",
        )
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertFalse(ok)
        self.assertIn("page.adoc:3:", output)
        self.assertIn("Based on Prometheus", output)
        self.assertIn("start a semicolon-terminated item with a lowercase letter", output)
        self.assertNotIn("VictoriaMetrics", output)

    def test_lowercase_plain_text_with_semicolon_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc", "* based on Prometheus;\n")
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertTrue(ok, output)

    def test_period_endings_pass(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "* Based on Prometheus.\n"
            "* based on VictoriaMetrics.\n"
            "* *Based on Prometheus*.\n"
            "* _based on Grafana_.\n"
            "* `prometheus`.\n",
        )
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertTrue(ok, output)

    def test_no_closing_punctuation_passes(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "* Based on Prometheus\n"
            "* based on VictoriaMetrics\n"
            "* *Based on Grafana*\n"
            "* `prometheus`\n",
        )
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertTrue(ok, output)

    def test_formatted_starts_with_semicolon_are_skipped(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "* *Based on Prometheus*;\n"
            "* _Based on Grafana_;\n"
            "* `prometheus`;\n"
            "* xref:metrics.adoc[Metrics];\n"
            "* link:https://example.com[Metrics];\n"
            "* https://example.com[Metrics];\n",
        )
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertTrue(ok, output)

    def test_nested_list_inside_table_cell_is_checked(self):
        self.write(
            "en/modules/ROOT/pages/table.adoc",
            "|===\na|Two options are supported:\n\n** Based on Prometheus;\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertFalse(ok)
        self.assertIn("table.adoc:4:", output)

    def test_russian_uppercase_with_semicolon_is_flagged(self):
        self.write("ru/modules/ROOT/pages/page.adoc", "* Параметр подключения;\n")
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertFalse(ok)
        self.assertIn("Параметр подключения", output)

    def test_leading_anchors_are_skipped(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "* [#prometheus]*Based on Prometheus*;\n"
            "* [[grafana]]Based on Grafana;\n",
        )
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertFalse(ok)
        self.assertEqual(output.count("page.adoc:"), 1)
        self.assertNotIn("Based on Prometheus", output)
        self.assertIn("Based on Grafana", output)
        self.assertEqual(output.count("lowercase letter"), 1)

    def test_comments_and_literal_blocks_are_skipped(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "// * Based on Prometheus;\n"
            "////\n* Based on Prometheus;\n////\n"
            "----\n* Based on Prometheus;\n----\n"
            "....\n* Based on Prometheus;\n....\n"
            "* based on Grafana;\n",
        )
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertTrue(ok, output)

    def test_partials_and_page_filter_are_supported(self):
        self.write("en/modules/ROOT/partials/included.adoc", "* Based on Prometheus;\n")
        self.write("en/modules/ROOT/pages/other.adoc", "* Based on Grafana;\n")
        dt._PAGE_FILTER = {"names": {("included",)}, "dirs": set()}
        ok, output = self.run_check(dt.check_pages_list_item_punctuation)
        self.assertFalse(ok)
        self.assertIn("included.adoc:1:", output)
        self.assertNotIn("other.adoc", output)


class PagesNoCurlyQuotesTests(FixtureTestCase):
    def test_curly_double_quotes_are_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", 'Set the “timeout” value.\n')
        ok, output = self.run_check(dt.check_pages_no_curly_quotes)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_curly_single_quotes_are_flagged(self):
        self.write("ru/modules/ROOT/pages/page.adoc", "Это ‘пример’ текста.\n")
        ok, output = self.run_check(dt.check_pages_no_curly_quotes)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_straight_quotes_pass(self):
        self.write("en/modules/ROOT/pages/page.adoc", 'Set the "timeout" value, it\'s required.\n')
        ok, _ = self.run_check(dt.check_pages_no_curly_quotes)
        self.assertTrue(ok)


class PagesNoCopyrightSymbolsTests(FixtureTestCase):
    def test_registered_trademark_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "Works with Hive® out of the box.\n")
        ok, output = self.run_check(dt.check_pages_no_copyright_symbols)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_copyright_and_trademark_symbols_are_flagged(self):
        self.write("ru/modules/ROOT/pages/page.adoc", "© 2024, Product™\n")
        ok, output = self.run_check(dt.check_pages_no_copyright_symbols)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_plain_product_name_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc", "Works with Hive out of the box.\n")
        ok, _ = self.run_check(dt.check_pages_no_copyright_symbols)
        self.assertTrue(ok)


class PagesRequiredAttrsTests(FixtureTestCase):
    def test_page_missing_all_attrs_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Title\n\nSome text.\n")
        ok, output = self.run_check(dt.check_pages_required_attrs)
        self.assertFalse(ok)
        self.assertIn("page.adoc", output)
        self.assertIn("page-productlogo", output)
        self.assertIn("page-htmltitle", output)
        self.assertIn("description", output)

    def test_page_missing_one_attr_is_flagged_by_name(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            ":page-productlogo: ROOT:adh.svg\n"
            ":page-htmltitle: Page title\n\n"
            "= Title\n\nSome text.\n",
        )
        ok, output = self.run_check(dt.check_pages_required_attrs)
        self.assertFalse(ok)
        self.assertIn("(description)", output)

    def test_page_with_all_attrs_passes(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            ":page-productlogo: ROOT:adh.svg\n"
            ":page-htmltitle: Page title\n"
            ":description: A page about something.\n\n"
            "= Title\n\nSome text.\n",
        )
        ok, _ = self.run_check(dt.check_pages_required_attrs)
        self.assertTrue(ok)

    def test_attrs_from_tagged_page_include_pass(self):
        self.write(
            "en/modules/ROOT/pages/online.adoc",
            ":page-htmltitle: Online title\n"
            ":description: Online description.\n"
            "// tag::part-01[]\n"
            ":page-productlogo: adb\n"
            "// end::part-01[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/offline.adoc",
            ":page-htmltitle: Offline title\n"
            ":description: Offline description.\n"
            "include::page$online.adoc[tag=part-01]\n",
        )
        ok, output = self.run_check(dt.check_pages_required_attrs)
        self.assertTrue(ok, output)

    def test_attrs_from_nested_includes_pass(self):
        self.write("en/modules/ROOT/partials/metadata.adoc", ":page-productlogo: adb\n")
        self.write(
            "en/modules/ROOT/partials/body.adoc",
            ":page-htmltitle: Page title\n"
            ":description: Page description.\n"
            "include::partial$metadata.adoc[]\n",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "include::partial$body.adoc[]\n")
        ok, output = self.run_check(dt.check_pages_required_attrs)
        self.assertTrue(ok, output)

    def test_attr_outside_selected_include_tag_does_not_count(self):
        self.write(
            "en/modules/ROOT/pages/online.adoc",
            ":page-productlogo: adb\n"
            ":page-htmltitle: Online title\n"
            ":description: Online description.\n"
            "// tag::part-01[]\n"
            "Included body.\n"
            "// end::part-01[]\n",
        )
        self.write(
            "en/modules/ROOT/pages/offline.adoc",
            ":page-htmltitle: Offline title\n"
            ":description: Offline description.\n"
            "include::page$online.adoc[tag=part-01]\n",
        )
        ok, output = self.run_check(dt.check_pages_required_attrs)
        self.assertFalse(ok)
        self.assertIn("offline.adoc  (page-productlogo)", output)
        self.assertNotIn("online.adoc  (", output)

    def test_missing_page_author_is_not_flagged(self):
        """Regression test for a real report: hundreds of pages in
        docs-greengagedb -- almost all bulk-imported/ported reference
        pages (reference/gp_toolkit/*, reference/data_types.adoc, etc.)
        -- have no individual human author to name, unlike the
        ADxx-family repos where :page-author: is well-maintained.
        page-author is no longer one of the attributes this check
        demands, even though pages are still free to set it."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            ":page-productlogo: ROOT:adh.svg\n"
            ":page-htmltitle: Page title\n"
            ":description: A page about something.\n\n"
            "= Title\n\nSome text.\n",
        )
        ok, output = self.run_check(dt.check_pages_required_attrs)
        self.assertTrue(ok, output)
        self.assertNotIn("page-author", output)

    def test_partials_are_not_scanned(self):
        self.write("en/modules/ROOT/partials/snippet.adoc", "Some reusable text.\n")
        ok, _ = self.run_check(dt.check_pages_required_attrs)
        self.assertTrue(ok)


class PagesHeadingNoPeriodTests(FixtureTestCase):
    def test_h1_ending_with_period_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Configure the cluster.\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_period)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_subsection_ending_with_period_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "= Title\n\n== Overview.\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_period)
        self.assertFalse(ok)
        self.assertIn("page.adoc:3:", output)

    def test_heading_without_period_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Configure the cluster\n\nText.\n")
        ok, _ = self.run_check(dt.check_pages_heading_no_period)
        self.assertTrue(ok)

    def test_heading_ending_with_question_mark_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= What is a pg_hba.conf file?\n\nText.\n")
        ok, _ = self.run_check(dt.check_pages_heading_no_period)
        self.assertTrue(ok)

    def test_bare_example_block_delimiter_is_not_mistaken_for_a_heading(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "= Title\n\n====\nSome example text.\n====\n")
        ok, _ = self.run_check(dt.check_pages_heading_no_period)
        self.assertTrue(ok)

    def test_fourth_level_heading_is_scanned(self):
        """The old three-level cap is gone -- any heading level is fine now,
        so a fourth-level (====) heading is in scope like any other."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "= Title\n\n==== Some fourth-level title.\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_period)
        self.assertFalse(ok)
        self.assertIn("page.adoc:3:", output)


class PagesHeadingNoMarkupTests(FixtureTestCase):
    def test_bold_in_heading_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Configure *cluster* settings\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_markup)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_italic_in_heading_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Edit _postgresql.conf_ file\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_markup)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_code_span_in_heading_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Configure `postgresql.conf`\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_markup)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_xref_in_heading_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "= See xref:install.adoc[Installation] for details\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_markup)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_bare_url_in_heading_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "= Overview: https://example.com\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_markup)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_plain_heading_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Configure cluster settings\n\nText.\n")
        ok, _ = self.run_check(dt.check_pages_heading_no_markup)
        self.assertTrue(ok)

    def test_underscore_inside_identifier_does_not_false_positive(self):
        self.write("en/modules/ROOT/pages/page.adoc", "= Set max_connections parameter\n\nText.\n")
        ok, _ = self.run_check(dt.check_pages_heading_no_markup)
        self.assertTrue(ok)

    def test_fourth_level_heading_is_scanned(self):
        """The old three-level cap is gone -- any heading level is fine now,
        so a bold fourth-level (====) title is flagged like any other."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "= Title\n\n==== *Some fourth-level title*\n\nText.\n")
        ok, output = self.run_check(dt.check_pages_heading_no_markup)
        self.assertFalse(ok)
        self.assertIn("page.adoc:3:", output)


class PagesTableEmptyCellsTests(FixtureTestCase):
    def test_same_line_empty_cell_in_compact_row_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|A||C\n|===\n")
        ok, output = self.run_check(dt.check_pages_table_empty_cells)
        self.assertFalse(ok)
        self.assertIn("page.adoc:2:", output)

    def test_own_line_empty_cell_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|Header\n\n|value1\n|\n\n|value2\n|===\n")
        ok, output = self.run_check(dt.check_pages_table_empty_cells)
        self.assertFalse(ok)
        self.assertIn("page.adoc:5:", output)

    def test_dash_placeholder_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|Header\n\n|value1\n|--\n|===\n")
        ok, _ = self.run_check(dt.check_pages_table_empty_cells)
        self.assertTrue(ok)

    def test_multiline_cell_with_content_passes(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "|===\n|Header\n\na|First paragraph.\n\nSecond paragraph.\n|===\n",
        )
        ok, _ = self.run_check(dt.check_pages_table_empty_cells)
        self.assertTrue(ok)

    def test_empty_a_cell_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|Header\n\n|value1\na|\n|===\n")
        ok, output = self.run_check(dt.check_pages_table_empty_cells)
        self.assertFalse(ok)
        self.assertIn("page.adoc:5:", output)

    def test_comment_only_cell_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|Header\n\n|value1\n|\n// just a comment\n|===\n")
        ok, output = self.run_check(dt.check_pages_table_empty_cells)
        self.assertFalse(ok)
        self.assertIn("page.adoc:5:", output)

    def test_fully_populated_table_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|Algorithm |Default |Min |Max\n\n|zstd |1 |1 |19\n|===\n")
        ok, _ = self.run_check(dt.check_pages_table_empty_cells)
        self.assertTrue(ok)

    def test_escaped_pipe_cell_content_is_not_a_false_positive(self):
        """A cell whose content is a literal escaped pipe (`\\|`, e.g. a
        regex reference table documenting the `|` alternation operator)
        must not be torn in two by a naive split-on-"|" and read as an
        empty trailing cell."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|Symbol |Meaning\n\n|\\|\n|Alternation\n|===\n")
        ok, _ = self.run_check(dt.check_pages_table_empty_cells)
        self.assertTrue(ok)

    def test_packed_row_with_escaped_pipe_still_finds_the_real_empty_cell(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|A |B\n\n|\\| |\n|===\n")
        ok, output = self.run_check(dt.check_pages_table_empty_cells)
        self.assertFalse(ok)
        self.assertIn("page.adoc:4:", output)


class PagesTableHeaderTests(FixtureTestCase):
    """"Has a header" mirrors real Asciidoctor behavior, verified with the
    installed asciidoctor gem rather than assumed: a packed single-line
    first row followed by a blank line gets an *implicit* header with no
    attribute needed (this doc family's actual convention -- see
    hbase-shell.adoc), but the same header split one cell per line does
    NOT get a header even with a correct `cols` attribute -- confirmed
    with the gem, and the reverse of what an early version of this check
    assumed."""

    def test_single_column_table_is_exempt(self):
        """docs-adb release notes: 346 `[cols="1"]` tables with no header."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[cols="1"]\n|===\n|First item\n|Second item\n|===\n')
        ok, out = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok, out)

    def test_single_column_spellings_are_exempt(self):
        for attrs in ('[cols=1]', '[cols="1a"]', '[cols="1a",options="noheader"]', '[cols="1*"]', '[%autowidth,cols=1]'):
            with self.subTest(attrs=attrs):
                self.write("en/modules/ROOT/pages/page.adoc", attrs + "\n|===\n|Only\n|===\n")
                ok, out = self.run_check(dt.check_pages_table_header)
                self.assertTrue(ok, out)

    def test_multi_column_cols_is_still_checked(self):
        for attrs in ('[cols="1,1"]', '[cols="2*"]', '[cols="1;2"]', '[cols="1a,3"]'):
            with self.subTest(attrs=attrs):
                self.write("en/modules/ROOT/pages/page.adoc",
                           attrs + "\n|===\n|A\n|B\n|1\n|2\n|===\n")
                ok, _ = self.run_check(dt.check_pages_table_header)
                self.assertFalse(ok)

    def test_single_column_without_cols_attr_is_still_checked(self):
        self.write("en/modules/ROOT/pages/page.adoc", "|===\n|Only\n|Another\n|===\n")
        ok, _ = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)

    def test_declared_column_count_parsing(self):
        f = dt._declared_column_count
        self.assertEqual(f('[cols="1"]'), 1)
        self.assertEqual(f('[cols="3*"]'), 3)
        self.assertEqual(f('[cols="2,5,3"]'), 3)
        self.assertEqual(f('[cols="1;1"]'), 2)
        self.assertEqual(f('[cols="1a,2*"]'), 3)
        self.assertIsNone(f('[options=header]'))

    def test_packed_first_row_with_blank_line_gets_implicit_header(self):
        """The real docs-adh convention: no attrs at all, just a packed
        row followed by a blank line."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|A |B\n\n|1 |2\n|===\n")
        ok, _ = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok)

    def test_header_split_one_cell_per_line_is_flagged(self):
        """Confirmed with asciidoctor: this renders with NO <thead> at all,
        even with a correct [cols="1,1"] -- splitting the header across
        lines defeats Asciidoctor's own implicit-header detection."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[cols="1,1"]\n|===\n|A\n|B\n\n|1\n|2\n|===\n')
        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)
        self.assertIn("page.adoc:2:", output)

    def test_no_blank_line_anywhere_is_flagged(self):
        """A fully compact table (every row packed, no blank lines at all)
        gives Asciidoctor nothing to detect a header from."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "|===\n|A |B\n|1 |2\n|3 |4\n|===\n")
        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)

    def test_options_header_attr_passes_even_with_split_rows(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[options="header"]\n|===\n|A\n|B\n\n|1\n|2\n|===\n')
        ok, _ = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok)

    def test_percent_header_shorthand_passes_even_with_split_rows(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[%header,cols="1,1"]\n|===\n|A\n|B\n\n|1\n|2\n|===\n')
        ok, _ = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok)

    def test_noheader_overrides_implicit_packed_header(self):
        """Confirmed with asciidoctor: options="noheader" suppresses even
        the packed-row-plus-blank-line implicit case."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[options="noheader"]\n|===\n|A |B\n\n|1 |2\n|===\n')
        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)
        self.assertIn("page.adoc:2:", output)

    def test_caption_between_attrs_and_table_does_not_break_association(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[%header,cols="1,1"]\n.My table\n|===\n|A\n|B\n\n|1\n|2\n|===\n')
        ok, _ = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok)

    def test_blank_line_between_attrs_and_table_breaks_association(self):
        """A blank line really does disconnect a block-attribute line from
        the block that follows in AsciiDoc, so the header attrs shouldn't
        be credited to this table."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[%header,cols="1,1"]\n\n|===\n|A\n|B\n\n|1\n|2\n|===\n')
        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)
        self.assertIn("page.adoc:3:", output)

    def test_unrelated_attrs_line_for_a_different_block_is_not_credited(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            '[source,bash]\n----\necho hi\n----\n\n|===\n|A\n|B\n\n|1\n|2\n|===\n',
        )
        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)
        self.assertIn("page.adoc:6:", output)

    def test_two_tables_one_with_header_one_without(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            '[%header]\n|===\n|A\n|B\n\n|1\n|2\n|===\n\n|===\n|C\n|D\n\n|3\n|4\n|===\n',
        )
        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)
        self.assertNotIn("page.adoc:2:", output)
        self.assertIn("page.adoc:10:", output)

    def test_stacked_attribute_lines_are_all_accumulated(self):
        """Real docs-adh pattern: [.divided] / [options=header] /
        [cols="1,1,4"] stacked, one attribute block per line. Keeping only
        the last line, as an earlier version of this check did, silently
        dropped options=header."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            '[.divided]\n[options=header]\n[cols="1,1"]\n|===\n|A\n|B\n\n|1\n|2\n|===\n',
        )
        ok, _ = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok)

    def test_unquoted_options_header_is_recognized(self):
        """options=header with no quotes is valid AsciiDoc and occurs in
        this corpus -- confirmed rendering a <thead> with the asciidoctor
        gem."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    '[options=header]\n|===\n|A\n|B\n\n|1\n|2\n|===\n')
        ok, _ = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok)

    def test_tagged_partial_can_supply_table_start_header_and_rows(self):
        """docs-adpg's pgp-functions tables span tagged includes and a
        closing delimiter in the including page."""
        self.antora_yml("en", "TEST")
        self.write(
            "en/modules/ROOT/partials/pgp-functions.adoc",
            "// tag::part-01[]\n"
            "[.divided]\n"
            '[cols="2,4,2,2"]\n'
            "|===\n"
            "|Name|Description|Default value|Possible values\n"
            "\n"
            "// end::part-01[]\n"
            "// tag::part-02[]\n"
            "|cipher-algo\n"
            "|A cipher algorithm\n"
            "|aes128\n"
            "|aes256\n"
            "// end::part-02[]\n"
            "|===\n",
        )
        table = ("include::partial$pgp-functions.adoc[tag=part-01]\n"
                 "include::partial$pgp-functions.adoc[tag=part-02]\n"
                 "|===\n\n")
        self.write("en/modules/ROOT/pages/encryption.adoc", table * 2)

        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertTrue(ok, output)

    def test_missing_header_in_included_table_is_reported_at_its_source(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/partials/bad-table.adoc", "|===\n|A |B\n|1 |2\n")
        page = self.write("en/modules/ROOT/pages/page.adoc", "include::partial$bad-table.adoc[]\n|===\n")

        ok, output = self.run_check(dt.check_pages_table_header)
        self.assertFalse(ok)
        self.assertIn("partials/bad-table.adoc:1: table has no header row", output)
        self.assertIn(f"(included from {page})", output)


class PagesShellBlockLangTests(FixtureTestCase):
    def test_console_lang_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,console]\n----\n$ hdfs mover -p /path\n----\n")
        ok, _ = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok)

    def test_no_attribute_at_all_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "----\n$ hdfs mover -p /path\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("page.adoc:1:", output)
        self.assertIn("no [source,console]", output)

    def test_wrong_lang_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,bash]\n----\n$ stty cols 400\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("[source,bash], not [source,console]", output)

    def test_sql_lang_on_shell_prompt_is_flagged(self):
        """Real docs-adh mistake: a genuine shell command (`ozone fs -ls`)
        mislabeled [source, sql]."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source, sql]\n----\n$ ozone fs -ls ofs://cluster/path\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("[source,sql], not [source,console]", output)

    def test_comma_spacing_variant_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source, console]\n----\n$ hdfs mover -p /path\n----\n")
        ok, _ = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok)

    def test_console_with_extra_subs_attribute_passes(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            '[source,console,subs="+attributes"]\n----\n$ hdfs mover -p /path\n----\n',
        )
        ok, _ = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok)

    def test_non_shell_prompt_block_is_not_scanned(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,sql]\n----\nSELECT * FROM t;\n----\n")
        ok, _ = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok)

    def test_dot_delimited_literal_block_is_out_of_scope(self):
        """Literal (....) blocks have no language-attribute mechanism at
        all -- deliberately excluded, see the function's docstring."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "....\n$ hdfs envvars\nJAVA_HOME=/usr/lib/jvm\n....\n")
        ok, _ = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok)

    def test_blank_line_between_attrs_and_block_breaks_association(self):
        """Real docs-adh case (hdfs-commands/mover.adoc): a correct
        [source,console] two lines above the block, separated by a blank
        line, doesn't actually apply in real AsciiDoc -- same rule
        check_pages_table_header relies on."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,console]\n\n----\n$ hdfs mover -p /path\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("no [source,console]", output)

    def test_table_cell_prefixed_attribute_is_recognized(self):
        """Real docs-adh pattern (hive/beeline-cli.adoc): a|[source,console]
        inside a table cell. A plain ^\\[...\\]$ match would miss this
        entirely and misreport a correctly-tagged block as untagged."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "|===\n|Option\n\na|[source,console]\n----\n$ beeline -u db_URL\n----\n|===\n",
        )
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok, output)

    def test_unrelated_content_line_resets_pending_attrs(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "[source,console]\nSome unrelated prose.\n----\n$ hdfs mover -p /path\n----\n",
        )
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("no [source,console]", output)

    def test_console_block_not_starting_with_dollar_is_flagged(self):
        """Real docs-adh miss: a genuine shell command styled as console
        but missing its $ prompt."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,console]\n----\nmkdir /usr/lib/hadoop/logs\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("page.adoc:2:", output)
        self.assertIn("doesn't start with a $ prompt", output)

    def test_non_console_block_not_starting_with_dollar_is_not_scanned(self):
        """The reverse direction only applies to blocks actually tagged
        console -- a [source,bash] block missing $ is out of scope for
        this half of the rule (it's still caught by the forward
        direction, since content that looks like a shell command with no
        $ isn't recognized as shell-prompt content at all here)."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,bash]\n----\nmkdir /usr/lib/hadoop/logs\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok, output)

    def test_console_block_with_dollar_prompt_still_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,console]\n----\n$ mkdir /usr/lib/hadoop/logs\n----\n")
        ok, _ = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok)

    def test_console_comma_spacing_variant_without_dollar_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source, console]\n----\nlist_deadservers\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("doesn't start with a $ prompt", output)

    def test_psql_meta_command_is_not_flagged(self):
        """Real docs-adb/docs-adbes/docs-greengagedb pattern: a psql
        meta-command typed inside an already-open psql session never gets
        a $ prompt."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,console]\n----\n\\d+ book_type\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok, output)

    def test_short_psql_meta_command_is_not_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,console]\n----\n\\dt\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertTrue(ok, output)

    def test_trailing_line_continuation_backslash_is_still_flagged(self):
        """A trailing continuation backslash at the END of the first line
        is not the same signal as a LEADING one -- this is still a real
        bash command missing its $ prompt."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    "[source,console]\n----\n/bin/spark3-submit \\\n  --master yarn\n----\n")
        ok, output = self.run_check(dt.check_pages_shell_block_lang)
        self.assertFalse(ok)
        self.assertIn("doesn't start with a $ prompt", output)


class PagesTranslationTests(FixtureTestCase):
    def test_identical_line_is_flagged_as_suspect(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    "This is a real sentence with enough words.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "This is a real sentence with enough words.\n")
        ok, output = self.run_check(dt.check_pages_translation)
        self.assertFalse(ok)
        self.assertIn("SUSPECT", output)
        self.assertNotIn("UNTRANSLATED", output)

    def test_code_block_is_skipped(self):
        """A code block that's identical between EN and RU (as code
        legitimately is) must not be flagged as untranslated prose."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "----\necho hello world\n----\nThis sentence has been properly translated for real.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "----\necho hello world\n----\nЭто предложение действительно переведено на русский.\n",
        )
        ok, output = self.run_check(dt.check_pages_translation)
        self.assertTrue(ok, output)

    def test_stopword_flagging_names_the_matched_word(self):
        """A leftover English stopword inside otherwise-Russian text is
        flagged, and the SUSPECT line ends with the matched word."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "This paragraph explains the new caching behavior in detail.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "Этот абзац объясняет and новое поведение кэширования.\n",
        )
        ok, output = self.run_check(dt.check_pages_translation)
        self.assertFalse(ok)
        self.assertIn("SUSPECT", output)
        self.assertIn("[and]", output)

    def test_identical_description_attribute_is_flagged_as_suspect(self):
        """:description:/:page-htmltitle: are ":"-prefixed structural
        attribute lines that _is_skip_line treats as non-prose, but their
        values render as real page <meta description>/<title> text and
        must still be checked for copy-pasted English."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    ":description: This page explains the new caching behavior.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":description: This page explains the new caching behavior.\n")
        ok, output = self.run_check(dt.check_pages_translation)
        self.assertFalse(ok)
        self.assertIn("SUSPECT", output)
        self.assertNotIn("UNTRANSLATED", output)

    def test_description_attribute_translated_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                    ":description: This page explains the new caching behavior.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":description: На этой странице описано новое поведение кэширования.\n")
        ok, output = self.run_check(dt.check_pages_translation)
        self.assertTrue(ok, output)

    def test_other_attribute_lines_still_not_scanned(self):
        """Non-prose attribute lines outside the description/title
        carve-out must stay excluded, even when copied verbatim and long
        enough to pass the word-count threshold."""
        self.write("en/modules/ROOT/pages/page.adoc",
                    ":page-partial: This attribute is not real page prose.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":page-partial: This attribute is not real page prose.\n")
        ok, output = self.run_check(dt.check_pages_translation)
        self.assertTrue(ok, output)


class ContentRelpathTests(unittest.TestCase):
    def test_finds_subpath_after_pages(self):
        p = Path("en/modules/ROOT/pages/reference/sql_commands/create_role.adoc")
        self.assertEqual(dt._content_relpath(p), Path("reference/sql_commands/create_role.adoc"))

    def test_finds_subpath_after_partials(self):
        p = Path("en/modules/ROOT/partials/reference/shared.adoc")
        self.assertEqual(dt._content_relpath(p), Path("reference/shared.adoc"))

    def test_top_level_page_has_no_leading_directory(self):
        p = Path("en/modules/ROOT/pages/index.adoc")
        self.assertEqual(dt._content_relpath(p), Path("index.adoc"))

    def test_none_when_neither_pages_nor_partials_in_path(self):
        self.assertIsNone(dt._content_relpath(Path("en/modules/ROOT/examples/foo.sql")))


class ContentRelpartsStemTests(unittest.TestCase):
    def test_strips_adoc_extension_from_final_segment_only(self):
        p = Path("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao_diskquota_no_perm_map.adoc")
        self.assertEqual(dt._content_relparts_stem(p), ("reference", "gp_toolkit", "gp_ao_diskquota_no_perm_map"))

    def test_bare_top_level_file(self):
        p = Path("en/modules/ROOT/pages/index.adoc")
        self.assertEqual(dt._content_relparts_stem(p), ("index",))

    def test_none_when_not_under_pages_or_partials(self):
        self.assertIsNone(dt._content_relparts_stem(Path("en/modules/ROOT/examples/foo.sql")))


class EndsWithPartsTests(unittest.TestCase):
    def test_bare_single_segment_matches_last_segment_only(self):
        self.assertTrue(dt._ends_with_parts(("reference", "gp_toolkit", "gp_ao"), ("gp_ao",)))

    def test_multi_segment_suffix_must_match_in_order(self):
        self.assertTrue(dt._ends_with_parts(("reference", "gp_toolkit", "gp_ao"), ("gp_toolkit", "gp_ao")))
        self.assertFalse(dt._ends_with_parts(("reference", "gp_toolkit", "gp_ao"), ("gp_ao", "gp_toolkit")))

    def test_suffix_longer_than_parts_never_matches(self):
        self.assertFalse(dt._ends_with_parts(("gp_ao",), ("reference", "gp_toolkit", "gp_ao")))

    def test_non_matching_middle_segment_fails(self):
        self.assertFalse(dt._ends_with_parts(("reference", "gp_toolkit", "gp_ao"), ("reference", "utils", "gp_ao")))


class PageAllowedDirectoryFilterTests(unittest.TestCase):
    """_page_allowed's directory-matching half of --page: recursive,
    content-relative, module-agnostic."""

    def setUp(self):
        self._orig_page_filter = dt._PAGE_FILTER

    def tearDown(self):
        dt._PAGE_FILTER = self._orig_page_filter

    def test_direct_child_matches(self):
        dt._PAGE_FILTER = {"names": set(), "dirs": {("reference", "sql_commands")}}
        p = Path("en/modules/ROOT/pages/reference/sql_commands/create_role.adoc")
        self.assertTrue(dt._page_allowed(p))

    def test_nested_grandchild_also_matches_recursively(self):
        dt._PAGE_FILTER = {"names": set(), "dirs": {("reference",)}}
        p = Path("en/modules/ROOT/pages/reference/sql_commands/create_role.adoc")
        self.assertTrue(dt._page_allowed(p))

    def test_sibling_directory_does_not_match(self):
        dt._PAGE_FILTER = {"names": set(), "dirs": {("reference", "sql_commands")}}
        p = Path("en/modules/ROOT/pages/reference/utils/gpstate.adoc")
        self.assertFalse(dt._page_allowed(p))

    def test_segment_prefix_does_not_falsely_match(self):
        """"reference/sql" must not match "reference/sql_commands/..." --
        matching is by whole path segment, not a raw string prefix."""
        dt._PAGE_FILTER = {"names": set(), "dirs": {("reference", "sql")}}
        p = Path("en/modules/ROOT/pages/reference/sql_commands/create_role.adoc")
        self.assertFalse(dt._page_allowed(p))

    def test_matches_regardless_of_module_or_language(self):
        dt._PAGE_FILTER = {"names": set(), "dirs": {("reference", "sql_commands")}}
        for root in (
            "en/modules/ROOT/pages/reference/sql_commands/create_role.adoc",
            "ru/modules/ROOT/pages/reference/sql_commands/create_role.adoc",
            "en/modules/how-to/pages/reference/sql_commands/create_role.adoc",
        ):
            self.assertTrue(dt._page_allowed(Path(root)), root)

    def test_file_filter_and_directory_filter_both_apply(self):
        dt._PAGE_FILTER = {"names": {("index",)}, "dirs": {("reference",)}}
        self.assertTrue(dt._page_allowed(Path("en/modules/ROOT/pages/index.adoc")))
        self.assertTrue(dt._page_allowed(Path("en/modules/ROOT/pages/reference/gpstate.adoc")))
        self.assertFalse(dt._page_allowed(Path("en/modules/ROOT/pages/unrelated.adoc")))

    def test_bare_filename_matches_regardless_of_directory(self):
        """Unqualified single-segment NAME (the pre-existing form, e.g.
        --page foo.adoc) must keep matching a file with that stem in ANY
        directory -- no behavior change for the common case."""
        dt._PAGE_FILTER = {"names": {("gp_ao",)}, "dirs": set()}
        self.assertTrue(dt._page_allowed(Path("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")))
        self.assertTrue(dt._page_allowed(Path("en/modules/ROOT/pages/gp_ao.adoc")))

    def test_qualified_name_disambiguates_same_stem_in_different_directories(self):
        """The actual bug this was built to fix: a directory-qualified NAME
        (--page reference/gp_toolkit/gp_ao.adoc) must select only the file
        under that directory, not silently match a same-named file
        elsewhere too."""
        dt._PAGE_FILTER = {"names": {("gp_toolkit", "gp_ao")}, "dirs": set()}
        self.assertTrue(dt._page_allowed(Path("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")))
        self.assertFalse(dt._page_allowed(Path("en/modules/ROOT/pages/reference/utils/gp_ao.adoc")))
        self.assertFalse(dt._page_allowed(Path("en/modules/ROOT/pages/gp_ao.adoc")))

    def test_fully_qualified_name_is_also_module_agnostic(self):
        """The module name is never part of the matched path (see
        _content_relpath), so even a fully directory-qualified name still
        matches the same subpath in any module -- consistent with the
        directory filter's own module-agnostic behavior."""
        dt._PAGE_FILTER = {"names": {("reference", "gp_toolkit", "gp_ao")}, "dirs": set()}
        self.assertTrue(dt._page_allowed(Path("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")))
        self.assertTrue(dt._page_allowed(Path("en/modules/how-to/pages/reference/gp_toolkit/gp_ao.adoc")))
        self.assertFalse(dt._page_allowed(Path("en/modules/ROOT/pages/reference/utils/gp_ao.adoc")))


class ResolvePageStemQualifiedNameTests(unittest.TestCase):
    """sync's fallback (_resolve_page_stem) gets the same suffix-matching
    treatment as --page, for the same reason: a bare filename can be
    ambiguous across directories, and a qualifying prefix should actually
    disambiguate instead of being silently dropped."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_resolve_stem_")
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def write(self, rel_path: str) -> Path:
        p = Path(self._tmpdir) / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")
        return p

    def test_bare_name_matches_across_directories_ambiguously(self):
        self.write("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")
        self.write("en/modules/ROOT/pages/reference/utils/gp_ao.adoc")
        matches = dt._resolve_page_stem(("gp_ao",))
        self.assertEqual(len(matches), 2)

    def test_qualified_name_disambiguates(self):
        self.write("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")
        self.write("en/modules/ROOT/pages/reference/utils/gp_ao.adoc")
        matches = dt._resolve_page_stem(("gp_toolkit", "gp_ao"))
        self.assertEqual(matches, [Path("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")])

    def test_run_sync_accepts_qualified_name_end_to_end(self):
        self.write("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")
        self.write("en/modules/ROOT/pages/reference/utils/gp_ao.adoc")
        self.write("ru/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dt.run_sync("reference/gp_toolkit/gp_ao.adoc", dry_run=True)
        self.assertIn("reference/gp_toolkit/gp_ao.adoc", buf.getvalue())
        self.assertIn("already matches", buf.getvalue())

    def test_run_sync_bare_name_still_ambiguous(self):
        self.write("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao.adoc")
        self.write("en/modules/ROOT/pages/reference/utils/gp_ao.adoc")
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(buf):
            dt.run_sync("gp_ao.adoc", dry_run=True)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("matches multiple files", buf.getvalue())


class PagesTerminologyTests(FixtureTestCase):
    def _set_glossary(self, *rows: str):
        """Each row is an "en|ru|ru_pattern" pipe-delimited line (no note, no trailing newline)."""
        path = self.write("glossary.psv", "en|ru|ru_pattern|note\n" + "\n".join(r + "|" for r in rows) + "\n")
        dt.GLOSSARY = dt._load_glossary([str(path)])

    def test_missing_glossary_exits(self):
        dt.GLOSSARY = {}
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()):
            dt.check_pages_terminology()
        self.assertEqual(ctx.exception.code, 2)   # usage error, not a finding

    def test_missing_glossary_in_multi_check_run_skips_not_aborts(self):
        """A multi-family `check` sweeps terminology in; with no glossary it
        must be dropped with a note, not abort the run."""
        self.write("ru/modules/ROOT/pages/page.adoc", "Обычный текст.\n")
        cwd = os.getcwd()
        os.chdir(self._tmpdir)  # away from this repo's own greengagedb-glossary.psv
        try:
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                ok = dt._run_selected(["pages-no-yo", "pages-terminology"], False)
        finally:
            os.chdir(cwd)
        self.assertTrue(ok)
        self.assertIn("skipping terminology check", err.getvalue())

    def test_correct_translation_passes(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc", "Connect to the host over SSH.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Подключитесь к хосту по SSH.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_missing_translation_is_flagged(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc", "Connect to the host over SSH.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Подключитесь к серверу по SSH.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertFalse(ok)
        self.assertIn("MISMATCH", output)
        self.assertIn("'host'", output)

    def test_duplicate_key_accepts_either_translation(self):
        self._set_glossary(
            "session|сессия|сесси<>",
            "session|сеанс|сеанс<>",
        )
        self.write("en/modules/ROOT/pages/page.adoc", "Start a new session before continuing.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Перед продолжением начните новый сеанс.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_do_not_translate_term_must_stay_literal(self):
        self._set_glossary("Greengage DB|не переводить|Greengage DB")
        self.write("en/modules/ROOT/pages/page.adoc", "This is a Greengage DB cluster.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Это кластер GPDB.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertFalse(ok)
        self.assertIn("MISMATCH", output)

        self.write("ru/modules/ROOT/pages/page.adoc", "Это кластер Greengage DB.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_term_inside_code_span_is_skipped(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc", "Set the `host` config option.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Настройте параметр `host`.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_page_filter_scopes_check(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/keep.adoc", "Connect to the host.\n")
        self.write("ru/modules/ROOT/pages/keep.adoc", "Подключитесь к серверу.\n")
        self.write("en/modules/ROOT/pages/skip.adoc", "Connect to the host.\n")
        self.write("ru/modules/ROOT/pages/skip.adoc", "Подключитесь к серверу.\n")
        dt._PAGE_FILTER = {"names": {("keep",)}, "dirs": set()}
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertFalse(ok)
        self.assertIn("keep.adoc", output)
        self.assertNotIn("skip.adoc", output)

    def test_page_filter_scopes_check_by_directory(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/reference/sql_commands/keep.adoc", "Connect to the host.\n")
        self.write("ru/modules/ROOT/pages/reference/sql_commands/keep.adoc", "Подключитесь к серверу.\n")
        self.write("en/modules/ROOT/pages/reference/utils/skip.adoc", "Connect to the host.\n")
        self.write("ru/modules/ROOT/pages/reference/utils/skip.adoc", "Подключитесь к серверу.\n")
        dt._PAGE_FILTER = {"names": set(), "dirs": {("reference", "sql_commands")}}
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertFalse(ok)
        self.assertIn("keep.adoc", output)
        self.assertNotIn("skip.adoc", output)

    def test_description_attribute_mismatch_is_flagged(self):
        """:description:/:page-htmltitle: values render as real page
        <meta description>/<title> prose despite being ":"-prefixed
        structural attribute lines that _is_skip_line otherwise treats as
        non-prose -- a glossary violation inside them must still be caught."""
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc",
                    ":description: Learn how to connect to the host.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":description: Узнайте, как подключиться к серверу.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertFalse(ok)
        self.assertIn("MISMATCH", output)
        self.assertIn("'host'", output)

    def test_description_attribute_correct_translation_passes(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc",
                    ":description: Learn how to connect to the host.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":description: Узнайте, как подключиться к хосту.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_term_inside_allcaps_command_name_is_skipped(self):
        """An SQL command name like "ALTER RESOURCE QUEUE" is kept
        untranslated by house style and appears unmarked-up (no code span)
        in :page-htmltitle:/:description: values -- a glossary term whose
        words happen to compose part of that name (e.g. "resource queue")
        must not be flagged just because the RU side rightly left the
        command name in English too."""
        self._set_glossary("resource queue|ресурсная очередь|ресурсн<> очеред<>")
        self.write("en/modules/ROOT/pages/page.adoc",
                    ":page-htmltitle: Overview of the ALTER RESOURCE QUEUE SQL command\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":page-htmltitle: Обзор SQL-команды ALTER RESOURCE QUEUE\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_other_attribute_lines_still_not_scanned(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc",
                    ":page-partial: Connect to the host over SSH.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    ":page-partial: Connect to the server over SSH.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_repeated_term_translated_every_time_passes(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "The primary host talks to the standby host.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Основной хост общается с резервным хостом.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_repeated_term_translated_once_is_flagged(self):
        self._set_glossary("host|хост|хост<>")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "The primary host talks to the standby host.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Основной хост общается с резервным сервером.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertFalse(ok)
        self.assertIn("MISMATCH", output)
        self.assertIn("'host'", output)
        self.assertIn("2x", output)
        self.assertIn("1x", output)

    def test_several_different_terms_each_checked_on_one_line(self):
        self._set_glossary(
            "commit|фиксация|фиксац<>",
            "rollback|откат|откат<>",
        )
        self.write("en/modules/ROOT/pages/page.adoc",
                    "You can commit or rollback the change.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Вы можете выполнить фиксацию или отменить изменение.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertFalse(ok)
        self.assertNotIn("'commit'", output)  # "фиксацию" satisfies the commit entry
        self.assertIn("'rollback'", output)   # "отменить" is not the house-style "откат"

    def test_multiword_term_repeated_counts_by_scarcest_token(self):
        self._set_glossary("resource queue|ресурсная очередь|ресурсн<> очеред<>")
        self.write("en/modules/ROOT/pages/page.adoc",
                    "A resource queue limits load; each resource queue has a name.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                    "Ресурсная очередь ограничивает нагрузку; ресурсная очередь имеет имя.\n")
        ok, output = self.run_check(dt.check_pages_terminology)
        self.assertTrue(ok, output)

    def test_ru_count_helper_counts_scarcest_token(self):
        entry = {
            "ru_display": {"ресурсная очередь"},
            "patterns": [dt._compile_glossary_pattern("ресурсн<> очеред<>")],
        }
        self.assertEqual(
            dt._glossary_entry_ru_count(entry, "ресурсная очередь и ресурсная очередь"), 2)
        self.assertEqual(
            dt._glossary_entry_ru_count(entry, "ресурсная и ресурсная очередь"), 1)
        self.assertEqual(
            dt._glossary_entry_ru_count(entry, "здесь ничего нет"), 0)


class PagesStructureParityTests(FixtureTestCase):
    def test_matching_structure_passes(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "== Title\n\nSome intro text.\n\n=== Sub heading\n\nMore text.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "== Заголовок\n\nНекоторый текст.\n\n=== Подзаголовок\n\nЕщё текст.\n",
        )
        ok, output = self.run_check(dt.check_pages_structure_parity)
        self.assertTrue(ok, output)

    def test_heading_level_mismatch_is_flagged(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "== Title\n\nText.\n\n=== Details\n\nMore text.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "== Заголовок\n\nТекст.\n\n==== Детали\n\nЕщё текст.\n",
        )
        ok, output = self.run_check(dt.check_pages_structure_parity)
        self.assertFalse(ok)
        self.assertIn("DIFF", output)

    def test_delimited_block_mismatch_is_flagged(self):
        """A source/code block's delimiters dropped in the RU translation
        (e.g. a translator accidentally deleting "----" lines) must be
        caught even though line counts might coincidentally still match."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "== Title\n\n[source,sql]\n----\nSELECT 1;\n----\n\nText after.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "== Заголовок\n\nSELECT 1;\n\nТекст после.\n",
        )
        ok, output = self.run_check(dt.check_pages_structure_parity)
        self.assertFalse(ok)
        self.assertIn("DIFF", output)

    def test_include_directive_target_mismatch_is_flagged(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "== Title\n\ninclude::partial$foo.adoc[]\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "== Заголовок\n\ninclude::partial$bar.adoc[]\n",
        )
        ok, output = self.run_check(dt.check_pages_structure_parity)
        self.assertFalse(ok)
        self.assertIn("DIFF", output)

    def test_missing_open_block_is_flagged(self):
        """Real docs-adh bug found while prototyping a stronger l10n check:
        an EN "--" open block (wrapping a block title + collapsible
        example) entirely missing on the RU side. Previously invisible to
        this check -- "--" wasn't in _STRUCT_LINE_RE's allowlist at all --
        and also invisible to check_pages_unbalanced_delimiters, which only
        flags an opened-but-never-closed "--", not one absent on one
        language entirely."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "== Title\n\n--\n.Example\n====\nContent.\n====\n--\n\nAfter.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "== Заголовок\n\n.Пример\n====\nКонтент.\n====\n\nПосле.\n",
        )
        ok, output = self.run_check(dt.check_pages_structure_parity)
        self.assertFalse(ok)
        self.assertIn("DIFF", output)

    def test_matching_open_block_passes(self):
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "== Title\n\n--\n.Example\n====\nContent.\n====\n--\n\nAfter.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "== Заголовок\n\n--\n.Пример\n====\nКонтент.\n====\n--\n\nПосле.\n",
        )
        ok, output = self.run_check(dt.check_pages_structure_parity)
        self.assertTrue(ok, output)

    def test_open_block_trailing_whitespace_is_not_a_false_positive(self):
        """Real docs-adqm case: EN's "--" is clean, RU's has a trailing
        space ("-- "). Both are the same open block delimiter and must
        normalize to the same skeleton token."""
        self.write(
            "en/modules/ROOT/pages/page.adoc",
            "== Title\n\n--\nContent.\n--\n\nAfter.\n",
        )
        self.write(
            "ru/modules/ROOT/pages/page.adoc",
            "== Заголовок\n\n-- \nКонтент.\n-- \n\nПосле.\n",
        )
        ok, output = self.run_check(dt.check_pages_structure_parity)
        self.assertTrue(ok, output)

    def test_code_like_description_list_term_mismatch_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_log_run]]cron.log_run::\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_log_run]]cron,log_run::\n")

        ok, out = self.run_check(dt.check_pages_structure_parity)

        self.assertFalse(ok)
        self.assertIn("desc> [[reference_cron_log_run]] cron.log_run", out)
        self.assertIn("desc> [[reference_cron_log_run]] cron,log_run", out)

    def test_translated_code_like_term_shows_actual_ru_value(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_enable_superuser_jobs]]cron.enable_superuser_jobs::\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_enable_superuser_jobs]]крон.включить::\n")

        ok, out = self.run_check(dt.check_pages_structure_parity)

        self.assertFalse(ok)
        self.assertIn("desc> [[reference_cron_enable_superuser_jobs]] cron.enable_superuser_jobs", out)
        self.assertIn("desc> [[reference_cron_enable_superuser_jobs]] крон.включить", out)
        self.assertNotIn("ADVISORY", out)

    def test_description_list_anchor_mismatch_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_log_run]]cron.log_run::\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_log_runs]]cron.log_run::\n")

        ok, out = self.run_check(dt.check_pages_structure_parity)

        self.assertFalse(ok)
        self.assertIn("desc> [[reference_cron_log_run]] cron.log_run", out)
        self.assertIn("desc> [[reference_cron_log_runs]] cron.log_run", out)

    def test_translated_description_list_prose_passes(self):
        self.write("en/modules/ROOT/pages/page.adoc", "[[usage]]Usage::\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "[[usage]]Использование::\n")

        ok, out = self.run_check(dt.check_pages_structure_parity)

        self.assertTrue(ok, out)
        self.assertIn("ADVISORY", out)
        self.assertIn("EN  ", out)
        self.assertIn("Usage", out)
        self.assertIn("Использование", out)

    def test_identical_description_list_prose_has_no_advisory(self):
        self.write("en/modules/ROOT/pages/page.adoc", "[[usage]]Usage::\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "[[usage]]Usage::\n")

        ok, out = self.run_check(dt.check_pages_structure_parity)

        self.assertTrue(ok, out)
        self.assertNotIn("ADVISORY", out)

    def test_missing_description_list_entry_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "Usage::\nText.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Текст.\n")

        ok, out = self.run_check(dt.check_pages_structure_parity)

        self.assertFalse(ok)
        self.assertIn("desc> Usage", out)


class PagesLinkParityTests(FixtureTestCase):
    def test_matching_links_pass(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:udf.adoc[functions] and https://example.com/x[docs].\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "См. xref:udf.adoc[функции] и https://example.com/x[документацию].\n")
        ok, out = self.run_check(dt.check_pages_link_parity)
        self.assertTrue(ok, out)

    def test_dropped_xref_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:udf.adoc[functions] and xref:vacuum.adoc[VACUUM].\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "См. xref:udf.adoc[функции].\n")
        ok, out = self.run_check(dt.check_pages_link_parity)
        self.assertFalse(ok)
        self.assertIn("xref:vacuum.adoc", out)
        self.assertIn("en/modules/ROOT/pages/page.adoc:1", out)  # clickable ref

    def test_translated_xref_fragment_is_not_a_finding(self):
        """Antora derives a section anchor from the (translated) heading,
        so an xref #fragment legitimately differs EN vs RU."""
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:install.adoc#check-installation[the check].\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "См. xref:install.adoc#проверка-установки[проверку].\n")
        ok, out = self.run_check(dt.check_pages_link_parity)
        self.assertTrue(ok, out)

    def test_wikipedia_language_swap_is_not_a_finding(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "A https://en.wikipedia.org/wiki/Side-channel_attack[side channel].\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "https://ru.wikipedia.org/wiki/%D0%90%D1%82%D0%B0%D0%BA%D0%B0[атака].\n")
        ok, out = self.run_check(dt.check_pages_link_parity)
        self.assertTrue(ok, out)

    def test_language_path_segment_in_url_is_not_a_finding(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "https://docs.example.com/en/docs/7/x.html[docs].\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "https://docs.example.com/ru/docs/7/x.html[док].\n")
        ok, out = self.run_check(dt.check_pages_link_parity)
        self.assertTrue(ok, out)

    def test_localized_image_filename_is_not_a_finding(self):
        self.write("en/modules/ROOT/pages/page.adoc", "image:clusters/downloads_en.png[]\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "image:clusters/downloads_ru.png[]\n")
        ok, out = self.run_check(dt.check_pages_link_parity)
        self.assertTrue(ok, out)

    def test_link_in_a_code_block_is_ignored(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "----\nxref:only-in-en.adoc[x]\n----\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "----\n\n----\n")
        ok, out = self.run_check(dt.check_pages_link_parity)
        self.assertTrue(ok, out)


class PagesLiteralParityTests(FixtureTestCase):
    def test_matching_literals_pass(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "Run `ANALYZE` on the `orders` table.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "Выполните `ANALYZE` для таблицy `orders`.\n")
        ok, out = self.run_check(dt.check_pages_literal_parity)
        self.assertTrue(ok, out)

    def test_dropped_literal_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "The `get_part_name()` function and the `SELECT` keyword.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "Функция `get_part_name()`.\n")
        ok, out = self.run_check(dt.check_pages_literal_parity)
        self.assertFalse(ok)
        self.assertIn("`SELECT`", out)
        self.assertIn("en/modules/ROOT/pages/page.adoc:1", out)  # clickable ref

    def test_trailing_parens_are_normalized(self):
        self.write("en/modules/ROOT/pages/page.adoc", "Call `get_part_name()`.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Вызовите `get_part_name`.\n")
        ok, out = self.run_check(dt.check_pages_literal_parity)
        self.assertTrue(ok, out)

    def test_near_identical_pair_is_reported_on_the_same_line(self):
        self.write("en/modules/ROOT/pages/page.adoc", "The `VACUUM` command.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Команда `VACCUM`.\n")
        ok, out = self.run_check(dt.check_pages_literal_parity)
        self.assertFalse(ok)
        self.assertIn("EN 1 / RU 0   `VACUUM`", out)
        self.assertIn("EN 0 / RU 1   `VACCUM`", out)

    def test_ignore_list_literal_is_not_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc", "It returns NULL here.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Возвращает `NULL`.\n")
        ok, out = self.run_check(dt.check_pages_literal_parity)
        self.assertTrue(ok, out)

    def test_pure_punctuation_span_is_ignored(self):
        self.write("en/modules/ROOT/pages/page.adoc", "The `<=` operator.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "Оператор.\n")
        ok, out = self.run_check(dt.check_pages_literal_parity)
        self.assertTrue(ok, out)

    def test_bare_description_list_terms_are_not_literals(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_log_run]]cron.log_run::\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "[[reference_cron_log_run]]cron,log_run::\n")

        ok, out = self.run_check(dt.check_pages_literal_parity)

        self.assertTrue(ok, out)

    def test_repeated_literal_with_different_count_is_flagged_by_default(self):
        self.write("en/modules/ROOT/pages/page.adoc", "`foo` then it runs.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "`foo`, затем `foo` запускается.\n")
        ok, out = self.run_check(dt.check_pages_literal_parity)
        self.assertFalse(ok)
        self.assertIn("EN 1 / RU 2   `foo`", out)


class L10nLineParityTests(FixtureTestCase):
    def test_link_moved_to_another_line_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:first.adoc[first].\nThen xref:second.adoc[second].\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "См. xref:first.adoc[первое] и xref:second.adoc[второе].\n"
                   "Вторая строка без ссылок.\n")

        ok, out = self.run_check(dt.check_pages_link_parity)

        self.assertFalse(ok)
        self.assertIn("LINE 1", out)
        self.assertIn("LINE 2", out)
        self.assertIn("xref:second.adoc", out)

    def test_literal_masked_by_another_line_is_flagged(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "The `operation` step.\nThe `operation` property.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "Шаг operation.\nСвойство `operation`.\n")

        ok, out = self.run_check(dt.check_pages_literal_parity)

        self.assertFalse(ok)
        self.assertIn("LINE 1", out)
        self.assertNotIn("LINE 2", out)
        self.assertIn("EN 1 / RU 0   `operation`", out)

    def test_literal_repetition_count_is_compared(self):
        self.write("en/modules/ROOT/pages/page.adoc", "`foo` then `foo`.\n")
        self.write("ru/modules/ROOT/pages/page.adoc", "`foo`, затем.\n")

        ok, out = self.run_check(dt.check_pages_literal_parity)

        self.assertFalse(ok)
        self.assertIn("EN 2 / RU 1   `foo`", out)

    def test_literal_normalization_and_ignore_list_still_apply(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "Call `get_part_name()`; it returns NULL here.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "Вызовите `get_part_name`; возвращается `NULL`.\n")

        ok, out = self.run_check(dt.check_pages_literal_parity)

        self.assertTrue(ok, out)
        self.assertIn("corresponding lines", out)

    def test_unaligned_translation_pair_is_not_compared_by_common_prefix(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "This copied sentence would normally be reported.\nAn extra EN line.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "This copied sentence would normally be reported.\n")

        ok, out = self.run_check(dt.check_pages_translation)

        self.assertFalse(ok)
        self.assertIn("UNALIGNED", out)
        self.assertIn("EN 2 / RU 1 lines", out)
        self.assertNotIn("SUSPECT", out)
        self.assertNotIn("OK:", out)

    def test_unaligned_pair_is_reported_once_across_line_checks(self):
        self.write("en/modules/ROOT/pages/page.adoc",
                   "See xref:target.adoc[target] and `operation`.\nAn extra EN line.\n")
        self.write("ru/modules/ROOT/pages/page.adoc",
                   "См. xref:target.adoc[цель] и `operation`.\n")
        selected = ["pages-translation", "pages-link-parity", "pages-literal-parity"]

        ok, out = self.run_check(dt._run_selected, selected, None)

        self.assertFalse(ok)
        self.assertEqual(out.count("UNALIGNED"), 1, out)
        self.assertEqual(out.count("skipped during line comparison"), 3, out)


class SyncMergeTests(unittest.TestCase):
    """Unit tests for sync_merge -- the pure structural-alignment function
    behind sync, no filesystem/git involved."""

    def test_new_en_section_is_inserted_untranslated(self):
        en_lines = ["== Intro", "Some text.", "== New Section", "More text."]
        ru_lines = ["== Введение", "Какой-то текст."]
        merged, inserted, replaced, pairs, force_synced, orphaned = dt.sync_merge(en_lines, ru_lines)
        self.assertEqual(merged, ["== Введение", "Какой-то текст.", "== New Section", "More text."])
        self.assertEqual(inserted, [["== New Section", "More text."]])
        self.assertEqual(replaced, [])

    def test_force_sync_type_corrects_drifted_technical_token(self):
        """A FORCE_SYNC_TYPES line (e.g. an include path) that's drifted
        between EN and RU is corrected to EN's version, the same way a
        stale `plpythonu` gets corrected to `plpython3u`."""
        en_lines = ["include::partial$new_name.adoc[]"]
        ru_lines = ["include::partial$old_name.adoc[]"]
        merged, inserted, replaced, pairs, force_synced, orphaned = dt.sync_merge(en_lines, ru_lines)
        self.assertEqual(merged, ["include::partial$new_name.adoc[]"])
        self.assertEqual(replaced, [("include::partial$old_name.adoc[]", "include::partial$new_name.adoc[]")])

    def test_prose_mismatch_is_not_overwritten(self):
        """A reworded EN paragraph must never silently overwrite existing
        RU prose via the plain structural merge -- that's handled
        separately (STALE VERSION marking) by run_sync's git-diff pass."""
        en_lines = ["Some rewritten English paragraph text here."]
        ru_lines = ["Другой русский текст здесь совершенно другой."]
        merged, inserted, replaced, pairs, force_synced, orphaned = dt.sync_merge(en_lines, ru_lines)
        self.assertEqual(merged, ru_lines)
        self.assertEqual(replaced, [])


class RunSyncTests(unittest.TestCase):
    """Integration tests for run_sync -- the sync entry point, writing
    real files under a tempdir."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_sync_")
        self.root = Path(self._tmpdir)

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def write(self, rel_path: str, content: str) -> Path:
        p = self.root / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_dry_run_does_not_write_file(self):
        en_path = self.write(
            "en/modules/ROOT/pages/foo.adoc",
            "== Title\n\nText.\n\n== New Section\n\nNew content added later.\n",
        )
        ru_original = "== Заголовок\n\nТекст.\n"
        ru_path = self.write("ru/modules/ROOT/pages/foo.adoc", ru_original)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dt.run_sync(str(en_path), dry_run=True)

        self.assertEqual(ru_path.read_text(encoding="utf-8"), ru_original)
        self.assertNotIn("Updated", buf.getvalue())
        self.assertIn("New Section", buf.getvalue())

    def test_new_content_is_written_and_reported(self):
        en_path = self.write(
            "en/modules/ROOT/pages/foo.adoc",
            "== Title\n\nText.\n\n== New Section\n\nNew content added later.\n",
        )
        ru_path = self.write("ru/modules/ROOT/pages/foo.adoc", "== Заголовок\n\nТекст.\n")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dt.run_sync(str(en_path), dry_run=False)

        result = ru_path.read_text(encoding="utf-8")
        self.assertIn("== Заголовок", result)  # existing RU prose preserved
        self.assertIn("== New Section", result)  # new EN section copied in
        self.assertIn("New content added later.", result)
        self.assertIn("Updated", buf.getvalue())
        self.assertIn("Inserted", buf.getvalue())


class RunSyncStemResolutionTests(unittest.TestCase):
    """sync's fallback: when its argument isn't an existing path, resolve
    it as a bare filename (must end in .adoc, same as --page NAME) against
    discovered EN pages/partials, same lookup --page uses. Needs a real cwd
    change (unlike RunSyncTests) since module_roots() resolves
    EN_MODULES_ROOT/RU_MODULES_ROOT relative to the current directory."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_sync_stem_")
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def write(self, rel_path: str, content: str) -> Path:
        p = Path(self._tmpdir) / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_bare_filename_with_adoc_suffix_resolves(self):
        self.write("en/modules/ROOT/pages/foo.adoc", "== Title\n\nText.\n")
        self.write("ru/modules/ROOT/pages/foo.adoc", "== Заголовок\n\nТекст.\n")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dt.run_sync("foo.adoc", dry_run=True)
        self.assertIn("already matches", buf.getvalue())

    def test_name_without_adoc_suffix_is_rejected(self):
        """AsciiDoc/Antora has no separate topic-id -- the filename is the
        identifier, so a bare stem (no .adoc) must be rejected outright,
        not silently treated as a stem to search for."""
        self.write("en/modules/ROOT/pages/foo.adoc", "== Title\n\nText.\n")

        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(buf):
            dt.run_sync("foo", dry_run=True)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("must end with .adoc", buf.getvalue())

    def test_ambiguous_filename_across_modules_exits_with_candidate_list(self):
        self.write("en/modules/ROOT/pages/foo.adoc", "== Title\n\nText.\n")
        self.write("en/modules/how-to/pages/foo.adoc", "== Title\n\nText.\n")

        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(buf):
            dt.run_sync("foo.adoc", dry_run=True)
        self.assertEqual(ctx.exception.code, 2)
        message = buf.getvalue()
        self.assertIn("matches multiple files", message)
        self.assertIn("ROOT", message)
        self.assertIn("how-to", message)

    def test_unresolvable_filename_exits_with_clear_error(self):
        self.write("en/modules/ROOT/pages/foo.adoc", "== Title\n\nText.\n")

        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(buf):
            dt.run_sync("no-such-page.adoc", dry_run=True)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("no page/partial named", buf.getvalue())

    def test_full_path_still_takes_precedence_over_filename_search(self):
        """An existing full path is used as-is, without going through
        filename resolution at all -- so it works even where a bare
        filename would be ambiguous."""
        en_path = self.write("en/modules/ROOT/pages/foo.adoc", "== Title\n\nText.\n")
        self.write("en/modules/how-to/pages/foo.adoc", "== Title\n\nText.\n")
        self.write("ru/modules/ROOT/pages/foo.adoc", "== Заголовок\n\nТекст.\n")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dt.run_sync(str(en_path), dry_run=True)
        self.assertIn("already matches", buf.getvalue())


class MainPageValueFormTests(unittest.TestCase):
    """CLI-level routing in main(): a --page NAME ending in .adoc is a file
    filter, one that doesn't is a directory filter (AsciiDoc/Antora has no
    separate topic-id, so there's no ambiguity to worry about), and
    UNCOMMITTED is still the special sentinel. Only the --page parsing is
    under test, but a bare en/modules/ROOT still has to exist: a check run
    from a directory with no docs tree is refused outright (see
    _require_a_docs_tree)."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_main_page_")
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)
        (Path(self._tmpdir) / "en" / "modules" / "ROOT" / "pages").mkdir(parents=True)
        self._orig_argv = sys.argv
        self._orig_page_filter = dt._PAGE_FILTER

    def tearDown(self):
        sys.argv = self._orig_argv
        dt._PAGE_FILTER = self._orig_page_filter
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_name_with_adoc_suffix_becomes_a_file_filter(self):
        sys.argv = ["docs_tool.py", "check", "chars", "--no-cyrillic", "--page", "resource_groups.adoc"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                dt.main()
        self.assertEqual(dt._PAGE_FILTER, {"names": {("resource_groups",)}, "dirs": set()})

    def test_bare_name_becomes_a_directory_filter(self):
        sys.argv = ["docs_tool.py", "check", "chars", "--no-cyrillic", "--page", "reference/sql_commands"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                dt.main()
        self.assertEqual(dt._PAGE_FILTER, {"names": set(), "dirs": {("reference", "sql_commands")}})

    def test_trailing_slash_on_directory_is_ignored(self):
        sys.argv = ["docs_tool.py", "check", "chars", "--no-cyrillic", "--page", "reference/sql_commands/"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                dt.main()
        self.assertEqual(dt._PAGE_FILTER, {"names": set(), "dirs": {("reference", "sql_commands")}})

    def test_uncommitted_sentinel_still_accepted(self):
        subprocess.run(["git", "init", "-q"], check=True)
        sys.argv = ["docs_tool.py", "check", "chars", "--no-cyrillic", "--page", "UNCOMMITTED"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                dt.main()
        self.assertIn("no uncommitted", str(buf.getvalue()) + str(ctx.exception))


class CompletePageNameTests(FixtureTestCase):
    """--page/sync's argcomplete tab-completion source: every EN/RU
    pages/partials .adoc filename across all discovered modules."""

    def test_collects_en_and_ru_filenames_deduplicated(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/foo.adoc", "")
        self.write("en/modules/ROOT/partials/bar.adoc", "")
        self.write("ru/modules/ROOT/pages/foo.adoc", "")  # same name as EN -- deduplicated
        self.write("ru/modules/ROOT/pages/baz.adoc", "")  # RU-only

        names = dt._complete_page_name()
        self.assertEqual(names, sorted(names))  # sorted for stable completion order
        self.assertEqual(set(names), {"foo.adoc", "bar.adoc", "baz.adoc"})

    def test_page_action_and_sync_action_wired_to_the_right_completer(self):
        """--page also accepts a directory (see _content_relpath), the sync
        positional doesn't -- each gets its matching completer."""
        parser = dt._build_parser()
        subparsers = parser._subparsers._group_actions[0].choices
        page_action = next(a for a in subparsers["check"]._actions if "--page" in a.option_strings)
        sync_action = next(a for a in subparsers["sync"]._actions if a.dest == "file")
        self.assertIs(page_action.completer, dt._complete_page_or_dir_name)
        self.assertIs(sync_action.completer, dt._complete_page_name)

    def test_dir_completer_includes_every_nesting_level_with_trailing_slash(self):
        """Trailing "/" on every directory candidate (not "reference",
        "reference/") -- otherwise completion goes dead the instant the
        user types the "/" themselves, since nothing in the candidate list
        would start with what's already typed."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/reference/sql_commands/create_role.adoc", "")

        names, dirs = dt._discover_page_completions()
        self.assertIn("create_role.adoc", names)
        self.assertEqual(dirs, {"reference/", "reference/sql_commands/"})

    def test_file_candidates_include_every_qualified_suffix_form(self):
        """A nested file gets one candidate per suffix length -- bare
        filename, then each directory-qualified form up to the full
        content-relative path -- so completion can keep narrowing down
        after a directory prefix instead of stopping at the bare name."""
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/reference/gp_toolkit/gp_ao_diskquota_no_perm_map.adoc", "")

        names, _ = dt._discover_page_completions()
        self.assertEqual(names, {
            "gp_ao_diskquota_no_perm_map.adoc",
            "gp_toolkit/gp_ao_diskquota_no_perm_map.adoc",
            "reference/gp_toolkit/gp_ao_diskquota_no_perm_map.adoc",
        })


class SkippedComponentReportTests(FixtureTestCase):
    """A reference into a component with no --external-root is left
    unchecked, not reported broken. Name those components: a run that never
    looked at one otherwise reads exactly like a run that verified it --
    the same silent-clean-pass the --external-root warning already guards
    against for a *wrong* path, here for an *omitted* one."""

    def setUp(self):
        super().setUp()
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "xref:docs-backup::intro.adoc[Backup]\n"
                   "xref:blog::post.adoc[Post]\n")

    def test_unregistered_components_are_named(self):
        ok, out = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, out)          # left unchecked, not broken
        self.assertIn("docs-backup", out)
        self.assertIn("blog", out)
        self.assertIn("--external-root", out)

    def test_nothing_reported_when_every_reference_resolves_locally(self):
        self.write("en/modules/ROOT/pages/page.adoc", "xref:other.adoc[O]\n")
        self.write("en/modules/ROOT/pages/other.adoc", "= O\n")
        ok, out = self.run_check(dt.check_pages_broken_refs)
        self.assertTrue(ok, out)
        self.assertNotIn("left unchecked", out)

    def test_a_registered_component_is_not_reported(self):
        ext = Path(self._tmpdir) / "sibling"
        (ext / "en" / "modules" / "ROOT" / "pages").mkdir(parents=True)
        (ext / "en/modules/ROOT/pages/intro.adoc").write_text("= I\n")
        dt.EXTERNAL_COMPONENTS = dt._load_external_components(
            [f"docs-backup={ext}"])
        ok, out = self.run_check(dt.check_pages_broken_refs)
        self.assertNotIn("docs-backup", out)
        self.assertIn("blog", out)        # the still-unregistered one remains

    def test_the_set_does_not_leak_between_runs(self):
        """Cleared per scan -- otherwise a multi-rule run would attribute one
        rule's skips to a later rule that never saw them."""
        self.run_check(dt.check_pages_broken_refs)
        self.write("en/modules/ROOT/pages/page.adoc", "= no refs here\n")
        _, out = self.run_check(dt.check_pages_broken_refs)
        self.assertNotIn("docs-backup", out)

    def test_generic_note_appears_with_no_external_root_at_all(self):
        """The blind spot _report_skipped_components can't cover on its
        own -- printed regardless of whether this scan happens to
        reference a named component, since it's a coverage caveat, not
        evidence of one."""
        _, out = self.run_check(dt.check_pages_broken_refs)
        self.assertIn("note: no --external-root registered", out)

    def test_generic_note_is_suppressed_once_any_external_root_is_given(self):
        """A real --external-root -- even one that doesn't resolve this
        page's own xrefs -- means the specific, evidence-based note is
        the more useful signal; the generic one would just be noise."""
        ext = Path(self._tmpdir) / "sibling"
        (ext / "en" / "modules" / "ROOT" / "pages").mkdir(parents=True)
        dt.EXTERNAL_COMPONENTS = dt._load_external_components(["unrelated=" + str(ext)])
        _, out = self.run_check(dt.check_pages_broken_refs)
        self.assertNotIn("note: no --external-root registered", out)
        self.assertIn("blog", out)  # the specific note still fires


class OrphanedChecksExternalRootWarningTests(FixtureTestCase):
    """The same --external-root coverage warning, extended to the
    orphaned family (RF02-RF06's tags/partials/images members) -- unlike
    broken-refs, an orphaned check has no in-repo signal at all for a tag/
    partial/image only ever consumed by an unregistered sibling repo, so
    the generic note is the *only* warning it can give; the specific,
    evidence-based note (_report_skipped_components) is a bonus on top,
    firing only when this repo's own content happens to also reference a
    named-but-unregistered component."""

    def setUp(self):
        super().setUp()
        self.antora_yml("en", "TEST")

    def test_tags_orphaned_shows_the_generic_note(self):
        self.write("en/modules/ROOT/partials/p.adoc", "tag::x[]\ncontent\nend::x[]\n")
        _, out = self.run_check(dt.check_tags_orphaned)
        self.assertIn("note: no --external-root registered", out)

    def test_tags_orphaned_also_names_a_referenced_unregistered_component(self):
        """_SKIPPED_COMPONENTS is populated as a side effect of resolving
        this repo's own include:: targets during usage-scanning -- wiring
        _report_skipped_components into this check surfaces it instead of
        silently discarding it, the way it already did for broken-refs."""
        self.write("en/modules/ROOT/partials/p.adoc", "tag::x[]\ncontent\nend::x[]\n")
        self.write("en/modules/ROOT/pages/page.adoc",
                   "include::ADCM:how-to:something.adoc[tag=y]\n")
        _, out = self.run_check(dt.check_tags_orphaned)
        self.assertIn("referenced component(s) left unchecked", out)
        self.assertIn("ADCM", out)

    def test_partials_orphaned_shows_the_generic_note(self):
        self.write("en/modules/ROOT/partials/p.adoc", "just prose, no tags\n")
        _, out = self.run_check(dt.check_partials_orphaned)
        self.assertIn("note: no --external-root registered", out)

    def test_images_orphaned_shows_the_generic_note(self):
        self.write("en/modules/ROOT/images/pic.png", "")
        _, out = self.run_check(dt.check_images_orphaned)
        self.assertIn("note: no --external-root registered", out)

    def test_note_suppressed_once_any_external_root_is_given(self):
        self.write("en/modules/ROOT/partials/p.adoc", "tag::x[]\ncontent\nend::x[]\n")
        ext = Path(self._tmpdir) / "sibling"
        (ext / "en" / "modules" / "ROOT" / "pages").mkdir(parents=True)
        dt.EXTERNAL_COMPONENTS = dt._load_external_components(["unrelated=" + str(ext)])
        _, out = self.run_check(dt.check_tags_orphaned)
        self.assertNotIn("note: no --external-root registered", out)


class HelpRulesTableTests(unittest.TestCase):
    """--help carries the rule table itself. Anything that makes you run a
    second command to find out what the tool checks is one step too many --
    this is the first thing people look at."""

    def test_help_lists_every_rule_and_its_command(self):
        help_text = dt._build_parser().format_help()
        for fam, rules in dt.FAMILIES.items():
            for rule, targets in rules.items():
                primary = targets.get("pages") or next(iter(targets.values()))
                self.assertIn(dt.RULE_IDS[primary], help_text, primary)
                self.assertIn(dt._check_command(primary), help_text, primary)

    def test_table_is_generated_from_the_dispatch_tables(self):
        """Not a hand-kept copy -- adding a rule must show up with no edit
        to the docstring."""
        table = dt._rules_table()
        rules = [r for fam in dt.FAMILIES.values() for r in fam]
        self.assertEqual(len(table.strip().splitlines()) - 1, len(rules))

    def test_multi_target_rules_collapse_to_one_row(self):
        """CH01/CH02 and RF02..RF06 are one rule each; five rows for refs
        --orphaned would crowd out every other family."""
        table = dt._rules_table()
        self.assertIn("CH01-CH02", table)
        self.assertIn("RF02-RF06", table)
        self.assertNotIn("RF03 ", table)
        self.assertIn("[--target ...]", table)

    def test_every_rule_has_a_short_flags_label(self):
        for fam, rules in dt.FAMILIES.items():
            for rule, targets in rules.items():
                primary = targets.get("pages") or next(iter(targets.values()))
                self.assertIn(primary, dt.RULE_FLAGS, primary)

    def test_table_fits_a_terminal(self):
        widest = max(len(l) for l in dt._rules_table().splitlines())
        self.assertLessEqual(widest, 90, "rule table is too wide for --help")


class RuleExampleTests(unittest.TestCase):
    """`show <rule>` ends with runnable examples, one per flag that changes
    what that particular rule does."""

    def _examples(self, rid):
        return dt._rule_examples(dt._ID_TO_KEY[rid])

    def test_every_rule_has_at_least_the_bare_invocation(self):
        for key in dt.CHECKS:
            ex = dt._rule_examples(key)
            self.assertTrue(ex, key)
            self.assertEqual(ex[0][0], f"./docs_tool.py {dt._check_command(key)}")

    def test_examples_are_real_commands(self):
        """Generated from _check_command, so they can't drift from the parser.
        Re-parse each one to prove it."""
        parser = dt._build_parser()
        for key in dt.CHECKS:
            for cmd, _ in dt._rule_examples(key):
                argv = cmd.split()[1:]
                with contextlib.redirect_stderr(io.StringIO()):
                    parser.parse_args(argv)     # SystemExit here = a bad example

    def test_page_examples_follow_source_filter_support(self):
        for rid in ("RF01", "RF07", "ST01", "CH02", "CH07", "LN04", "LN08"):
            self.assertTrue(any("--page" in c for c, _ in self._examples(rid)), rid)
        for rid in ("RF02", "RF03", "RF04", "RF05", "RF06", "RF08", "LN05"):
            self.assertFalse(any("--page" in c for c, _ in self._examples(rid)), rid)

    def test_no_example_mentions_verbose(self):
        for key in dt.CHECKS:
            self.assertFalse(any("--verbose" in c for c, _ in dt._rule_examples(key)), key)

    def test_glossary_example_only_on_terms(self):
        self.assertTrue(any("--glossary" in c for c, _ in self._examples("TM01")))
        for rid in ("CH01", "LN02", "RF01"):
            self.assertFalse(any("--glossary" in c for c, _ in self._examples(rid)), rid)

    def test_sibling_targets_are_each_named_outright(self):
        """refs --orphaned (RF02) has four sibling targets (partials/
        examples/images/tags) -- each gets its own example line, by name.
        A vague "another --target" here is exactly what left "how do I
        check orphaned images" undiscoverable from `show orphaned`."""
        ex = self._examples("RF02")
        siblings = dt._sibling_targets(dt._ID_TO_KEY["RF02"])
        self.assertEqual(set(siblings), {"partials", "examples", "images", "tags"})
        for tgt in siblings:
            self.assertTrue(any(f"--target {tgt}" in c for c, _ in ex), tgt)

    def test_single_sibling_target_is_named_outright(self):
        """With only one alternative there is nothing to summarise, so CH01
        says which target it is."""
        notes = [n for _, n in self._examples("CH01")]
        self.assertIn("over examples/", notes)

    def test_show_all_covers_every_rule_with_examples(self):
        """The one command that answers "how do I run each of these" -- the
        per-rule `show` needs 22 invocations to do the same job."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            dt._show("all")
        text = out.getvalue()
        for key, rid in dt.RULE_IDS.items():
            self.assertIn(rid, text, rid)
            self.assertIn(f"./docs_tool.py {dt._check_command(key)}", text, rid)

    def test_show_all_omits_the_long_rationales(self):
        """22 full docstrings would be a document, not a reference."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            dt._show("all")
        text = out.getvalue()
        doc = (dt.CHECKS["pages-no-yo"].__doc__ or "")
        self.assertNotIn("Фёдоров", text)          # from ST01's rationale
        self.assertIn("ST01", text)
        # ...and the single-rule view still has it
        one = io.StringIO()
        with contextlib.redirect_stdout(one):
            dt._show("ST01")
        self.assertIn("Фёдоров", one.getvalue())

    def test_show_all_is_discoverable(self):
        """It only helps if --help and list say it exists."""
        self.assertIn("show all", dt.__doc__)
        listing = io.StringIO()
        with contextlib.redirect_stdout(listing):
            dt._list(None)
        self.assertIn("show all", listing.getvalue())

    def test_show_prints_the_examples(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            dt._show("ST01")
        text = out.getvalue()
        self.assertIn("Examples:", text)
        self.assertIn("./docs_tool.py check style --no-yo", text)


class RuleFlagMetadataTests(unittest.TestCase):
    """The three hand-maintained sets behind the examples are re-derived from
    the check bodies here. Without this they rot silently: a check gaining
    --page support would keep advertising the wrong examples forever."""

    @staticmethod
    def _analyse():
        import ast
        src = (Path(__file__).resolve().parent.parent / "docs_tool.py").read_text()
        fns = {n.name: n for n in ast.walk(ast.parse(src))
               if isinstance(n, ast.FunctionDef)}

        def calls(fn, names, seen=None):
            seen = seen or set()
            if fn in seen or fn not in fns:
                return False
            seen.add(fn)
            for n in ast.walk(fns[fn]):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                    if n.func.id in names or calls(n.func.id, names, seen):
                        return True
            return False

        ignores_page, uses_ext = set(), set()
        for key, fn in dt.CHECKS.items():
            name = fn.__name__
            if not calls(name, {"_page_allowed"}):
                ignores_page.add(key)
            if calls(name, {"_resolve_module_ref"}):
                uses_ext.add(key)
        return ignores_page, uses_ext

    def test_page_and_external_root_sets_match_the_code(self):
        ignores_page, uses_ext = self._analyse()
        self.assertEqual(dt._RULES_IGNORING_PAGE, ignores_page)
        self.assertEqual(dt._RULES_WITH_EXTERNAL_ROOT, uses_ext)

    def test_sets_only_name_real_checks(self):
        for s in (dt._RULES_IGNORING_PAGE, dt._RULES_WITH_EXTERNAL_ROOT):
            self.assertLessEqual(s, set(dt.CHECKS))

    def test_no_check_takes_a_verbose_param(self):
        import inspect
        for key, fn in dt.CHECKS.items():
            self.assertNotIn("verbose", inspect.signature(fn).parameters, key)

    def test_flag_family_scope_names_real_flags_and_families(self):
        """_FLAG_FAMILY_SCOPE drives which flags `check <family> <TAB>`
        hides -- keep it honest against the parser and FAMILIES."""
        check_flags = set()
        for a in dt._build_parser()._subparsers._group_actions[0].choices["check"]._actions:
            check_flags.update(a.option_strings)
        for flag, fams in dt._FLAG_FAMILY_SCOPE.items():
            self.assertIn(flag, check_flags, flag)
            self.assertLessEqual(fams, set(dt.FAMILIES), flag)


class NoDocsTreeTests(unittest.TestCase):
    """A check run from a directory with no recognized Antora modules must
    refuse to run. Scanning nothing and reporting "OK:" for every rule is a
    clean pass over content that was never read -- the failure mode that
    silently green-lights a CI job pointed at the wrong directory."""

    def setUp(self):
        self._argv, self._cwd = sys.argv, os.getcwd()
        self._tmp = tempfile.mkdtemp(prefix="docs_tool_notree_")
        os.chdir(self._tmp)

    def tearDown(self):
        sys.argv, _ = self._argv, os.chdir(self._cwd)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _run(self, *args):
        sys.argv = ["docs_tool.py", *args]
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                dt.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return code, out.getvalue() + err.getvalue() + (str(code) if code else "")

    def test_check_refuses_without_a_docs_tree(self):
        code, out = self._run("check", "chars", "markup", "refs", "style", "terms", "l10n")
        self.assertNotEqual(code, 0)
        self.assertNotIn("OK:", out)

    def test_refusal_is_a_usage_error_not_a_finding(self):
        """Exit 2 (nothing was checked), not 1 (a check found something)."""
        self.assertEqual(self._run("check", "l10n")[0], 2)

    def test_list_and_show_still_work_anywhere(self):
        """They describe the rule set, not the content -- no tree needed."""
        self.assertEqual(self._run("list")[0], 0)
        self.assertEqual(self._run("show", "ST01")[0], 0)

    def test_usage_errors_still_win_over_the_tree_check(self):
        """A bad family is a usage error wherever it's typed -- the user
        should get that, not a complaint about the working directory."""
        code, out = self._run("check", "nosuchfamily")
        self.assertEqual(code, 2)
        self.assertIn("nosuchfamily", out)


class UnmatchedPageRejectionTests(FixtureTestCase):
    """--page NAME that matches nothing aborts the run (exit 2). Letting it
    through would report "OK:" and exit 0 for a page that was never read,
    so a typo in a CI invocation would pass as a green run."""

    def setUp(self):
        super().setUp()
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/reference/vacuum.adoc", "= T\n")

    def _filter(self, *pages):
        """Returns (exit_code_or_None, stderr) for _apply_page_filter."""
        err = io.StringIO()
        code = None
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                dt._apply_page_filter(list(pages))
            except SystemExit as e:
                code = e.code
        return code, err.getvalue()

    def test_unknown_filename_aborts(self):
        code, err = self._filter("nosuch.adoc")
        self.assertEqual(code, 2)
        self.assertIn("nosuch.adoc", err)

    def test_unknown_directory_aborts(self):
        code, err = self._filter("nosuchdir")
        self.assertEqual(code, 2)
        self.assertIn("nosuchdir", err)

    def test_real_filename_passes_through(self):
        self.assertEqual(self._filter("vacuum.adoc"), (None, ""))

    def test_real_directory_passes_through(self):
        self.assertEqual(self._filter("reference"), (None, ""))

    def test_one_bad_value_aborts_even_alongside_a_good_one(self):
        code, err = self._filter("vacuum.adoc", "nosuch.adoc")
        self.assertEqual(code, 2)
        self.assertIn("nosuch.adoc", err)
        self.assertNotIn("--page vacuum.adoc", err)

    def test_every_unmatched_value_is_reported_at_once(self):
        """One re-run per typo would be a poor trade for a one-line loop."""
        code, err = self._filter("nosuch.adoc", "alsonot.adoc")
        self.assertEqual(code, 2)
        self.assertIn("nosuch.adoc", err)
        self.assertIn("alsonot.adoc", err)


class BranchPageFilterTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_branch_page_")
        self.root = Path(self._tmpdir)
        self._orig_cwd = os.getcwd()
        self._orig_argv = sys.argv
        self._orig_page_filter = dt._PAGE_FILTER
        os.chdir(self.root)
        subprocess.run(["git", "init", "-q"], check=True)
        self._git("symbolic-ref", "HEAD", "refs/heads/master")
        self.write("en/modules/ROOT/pages/reference/changed.adoc", "= Changed\n")
        self.write("en/modules/ROOT/pages/other/changed.adoc", "= Other\n")
        self.write("en/modules/ROOT/pages/unchanged.adoc", "= Unchanged\n")
        self.write("en/modules/ROOT/pages/deleted.adoc", "= Deleted\n")
        self.write("en/modules/ROOT/partials/snippet.adoc", "Snippet\n")
        self.write("en/modules/ROOT/nav.adoc", "* xref:reference/changed.adoc[Changed]\n")
        self._git("add", "-A")
        self._git("commit", "-m", "base")
        self._git("checkout", "-q", "-b", "TWII-3791")

    def tearDown(self):
        sys.argv = self._orig_argv
        dt._PAGE_FILTER = self._orig_page_filter
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.email=test@example.com", "-c", "user.name=Test", *args],
            check=True, capture_output=True, text=True)

    def write(self, rel_path, content):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _commit_all(self):
        self._git("add", "-A")
        self._git("commit", "-m", "change")

    def _use_nested_nav_partial_base(self):
        self._git("checkout", "-q", "master")
        for lang in ("en", "ru"):
            self.write(f"{lang}/modules/ROOT/nav.adoc", "include::partial$menu.adoc[]\n")
            self.write(f"{lang}/modules/ROOT/partials/menu.adoc",
                       "include::partial$nested.adoc[]\n")
            self.write(f"{lang}/modules/ROOT/partials/nested.adoc",
                       "* xref:reference/changed.adoc[Changed]\n")
        self._commit_all()
        self._git("checkout", "-q", "-B", "TWII-3791")

    def _run_nav_branch(self):
        sys.argv = ["docs_tool.py", "check", "l10n", "--nav",
                    "--page", "BRANCH", "--base", "master"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                dt.main()
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def _apply(self, *pages, head=None, base=None):
        out, err = io.StringIO(), io.StringIO()
        code = None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                dt._apply_page_filter(list(pages), head=head, base=base)
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_default_head_and_detected_master_base_select_whole_page_paths(self):
        self.write("en/modules/ROOT/pages/reference/changed.adoc", "= Changed\n\nNew text.\n")
        self.write("en/modules/ROOT/partials/snippet.adoc", "Changed snippet\n")
        self.write("en/modules/ROOT/nav.adoc", "* changed navigation\n")
        (self.root / "en/modules/ROOT/pages/deleted.adoc").unlink()
        self._commit_all()
        self.write("en/modules/ROOT/pages/uncommitted.adoc", "Not committed\n")

        code, _, err = self._apply("BRANCH")

        self.assertIsNone(code, err)
        self.assertEqual(dt._PAGE_FILTER, {
            "names": {("reference", "changed"), ("snippet",)},
            "dirs": set(),
            "nav": True,
        })

    def test_explicit_head_and_base_are_accepted(self):
        self.write("en/modules/ROOT/pages/reference/changed.adoc", "= Changed\n\nNew text.\n")
        self._commit_all()

        code, _, err = self._apply("BRANCH", head="TWII-3791", base="master")

        self.assertIsNone(code, err)
        self.assertEqual(dt._PAGE_FILTER["names"], {("reference", "changed")})

    def test_merge_base_excludes_changes_made_only_on_master(self):
        self.write("en/modules/ROOT/pages/reference/changed.adoc", "= Changed\n\nFeature.\n")
        self._commit_all()
        self._git("checkout", "-q", "master")
        self.write("en/modules/ROOT/pages/unchanged.adoc", "= Unchanged\n\nMaster only.\n")
        self._commit_all()
        self._git("checkout", "-q", "TWII-3791")

        code, _, err = self._apply("BRANCH", base="master")

        self.assertIsNone(code, err)
        self.assertEqual(dt._PAGE_FILTER["names"], {("reference", "changed")})

    def test_rename_selects_new_path_and_delete_selects_nothing(self):
        self._git("mv", "en/modules/ROOT/pages/reference/changed.adoc",
                  "en/modules/ROOT/pages/reference/renamed.adoc")
        (self.root / "en/modules/ROOT/pages/deleted.adoc").unlink()
        self._commit_all()

        code, _, err = self._apply("BRANCH", base="master")

        self.assertIsNone(code, err)
        self.assertEqual(dt._PAGE_FILTER["names"], {("reference", "renamed")})

    def test_nav_only_branch_change_runs_nav_parity(self):
        nav = "* xref:reference/changed.adoc[Changed]\n"
        self.write("en/modules/ROOT/nav.adoc", nav)
        self.write("ru/modules/ROOT/nav.adoc", nav)
        self._commit_all()
        sys.argv = ["docs_tool.py", "check", "l10n", "--nav",
                    "--page", "BRANCH", "--base", "master"]
        out, err = io.StringIO(), io.StringIO()

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                dt.main()

        self.assertEqual(ctx.exception.code, 0, err.getvalue())
        self.assertIn("OK: nav structure matches for en/ru.", out.getvalue())
        self.assertNotIn("SKIP:", out.getvalue())
        self.assertEqual(dt._PAGE_FILTER, {"names": set(), "dirs": set(), "nav": True})

    def test_branch_without_nav_change_still_skips_nav_parity(self):
        self.write("en/modules/ROOT/pages/reference/changed.adoc",
                   "= Changed\n\nNew text.\n")
        self._commit_all()
        sys.argv = ["docs_tool.py", "check", "l10n", "--nav",
                    "--page", "BRANCH", "--base", "master"]
        out, err = io.StringIO(), io.StringIO()

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                dt.main()

        self.assertEqual(ctx.exception.code, 0, err.getvalue())
        self.assertIn("SKIP: repository-global check", out.getvalue())
        self.assertNotIn("OK: nav structure matches", out.getvalue())
        self.assertNotIn("nav", dt._PAGE_FILTER)

    def test_nav_partial_only_branch_runs_nav_parity(self):
        self._use_nested_nav_partial_base()
        self.write("en/modules/ROOT/partials/menu.adoc",
                   "include::partial$nested.adoc[]\n* xref:unchanged.adoc[Extra]\n")
        self._commit_all()

        code, out, err = self._run_nav_branch()

        self.assertEqual(code, 1, err)
        self.assertIn("DIFF", out)
        self.assertIn("partials/menu.adoc", out)
        self.assertNotIn("SKIP:", out)

    def test_nested_nav_partial_only_branch_runs_nav_parity(self):
        self._use_nested_nav_partial_base()
        self.write("en/modules/ROOT/partials/nested.adoc",
                   "* xref:reference/changed.adoc[Changed]\n* xref:unchanged.adoc[Extra]\n")
        self._commit_all()

        code, out, err = self._run_nav_branch()

        self.assertEqual(code, 1, err)
        self.assertIn("DIFF", out)
        self.assertIn("partials/nested.adoc", out)
        self.assertNotIn("SKIP:", out)

    def test_nav_only_deletion_runs_nav_parity_and_reports_missing_counterpart(self):
        self._use_nested_nav_partial_base()
        (self.root / "en/modules/ROOT/nav.adoc").unlink()
        self._commit_all()

        code, out, err = self._run_nav_branch()

        self.assertEqual(code, 1, err)
        self.assertIn("MISSING", out)
        self.assertIn("no en counterpart", out)
        self.assertNotIn("SKIP:", out)

    def test_nav_partial_deletion_reports_missing_counterpart(self):
        self._use_nested_nav_partial_base()
        (self.root / "en/modules/ROOT/partials/menu.adoc").unlink()
        self._commit_all()

        code, out, err = self._run_nav_branch()

        self.assertEqual(code, 1, err)
        self.assertIn("MISSING", out)
        self.assertIn("partials/menu.adoc", out)
        self.assertNotIn("SKIP:", out)

    def test_renaming_nav_away_from_nav_filename_still_runs_nav_parity(self):
        self._use_nested_nav_partial_base()
        self._git("mv", "en/modules/ROOT/nav.adoc", "en/modules/ROOT/old-nav.adoc")
        self._commit_all()

        code, out, err = self._run_nav_branch()

        self.assertEqual(code, 1, err)
        self.assertIn("MISSING", out)
        self.assertIn("no en counterpart", out)
        self.assertNotIn("SKIP:", out)

    def test_no_branch_changes_exits_zero(self):
        code, out, err = self._apply("BRANCH", base="master")

        self.assertEqual(code, 0, err)
        self.assertIn("no branch .adoc changes", out)

    def test_unknown_base_is_a_usage_error(self):
        code, _, err = self._apply("BRANCH", base="no-such-base")

        self.assertEqual(code, 2)
        self.assertIn("--base 'no-such-base'", err)

    def test_head_must_be_the_checked_out_commit(self):
        self._git("checkout", "-q", "master")
        self.write("en/modules/ROOT/pages/unchanged.adoc", "= Unchanged\n\nMaster only.\n")
        self._commit_all()
        self._git("checkout", "-q", "TWII-3791")

        code, _, err = self._apply("BRANCH", head="master", base="master")

        self.assertEqual(code, 2)
        self.assertIn("must name the checked-out commit", err)

    def test_branch_options_require_branch_selector(self):
        sys.argv = ["docs_tool.py", "check", "chars", "--page", "changed.adoc",
                    "--base", "master"]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                dt.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("require --page BRANCH", err.getvalue())

    def test_cli_checks_changed_page_but_not_uncommitted_only_page(self):
        self.write("en/modules/ROOT/pages/reference/changed.adoc", "= Changed\n\nTrailing space \n")
        self._commit_all()
        self.write("en/modules/ROOT/pages/unchanged.adoc", "= Unchanged\n\nTrailing tab\t\n")
        sys.argv = ["docs_tool.py", "check", "chars", "--trailing-whitespace",
                    "--page", "BRANCH", "--head", "TWII-3791", "--base", "master"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                dt.main()

        self.assertEqual(ctx.exception.code, 1, err.getvalue())
        self.assertIn("reference/changed.adoc", out.getvalue())
        self.assertNotIn("unchanged.adoc", out.getvalue())

    def test_broken_refs_reports_only_branch_selected_source_files(self):
        self.write("en/modules/ROOT/pages/reference/changed.adoc",
                   "= Changed\n\nxref:missing-selected.adoc[Selected]\n")
        self._commit_all()
        self.write("en/modules/ROOT/pages/unchanged.adoc",
                   "= Unchanged\n\nxref:missing-unselected.adoc[Unselected]\n")
        sys.argv = ["docs_tool.py", "check", "refs", "--broken",
                    "--page", "BRANCH", "--base", "master"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                dt.main()

        self.assertEqual(ctx.exception.code, 1, err.getvalue())
        self.assertIn("reference/changed.adoc", out.getvalue())
        self.assertIn("missing-selected.adoc", out.getvalue())
        self.assertNotIn("unchanged.adoc", out.getvalue())
        self.assertNotIn("missing-unselected.adoc", out.getvalue())

    def test_branch_scope_skips_repository_global_checks(self):
        self.write("en/modules/ROOT/pages/reference/changed.adoc",
                   "= Changed\n\nNew text.\n")
        self._commit_all()
        sys.argv = ["docs_tool.py", "check", "refs", "--page", "BRANCH",
                    "--base", "master"]
        out, err = io.StringIO(), io.StringIO()

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                dt.main()

        self.assertEqual(ctx.exception.code, 0, err.getvalue())
        self.assertIn("=== RF01  check refs --broken ===\nOK:", out.getvalue())
        self.assertIn("=== RF07  check refs --missing-xref-text ===\nOK:", out.getvalue())
        for rid in ("RF02", "RF03", "RF04", "RF05", "RF06"):
            self.assertIn(f"=== {rid}  check refs --orphaned", out.getvalue())
        self.assertIn("=== RF08  check refs --duplicate-nav ===", out.getvalue())
        self.assertEqual(out.getvalue().count("SKIP: repository-global check"), 6)
        self.assertNotIn("ORPHANED", out.getvalue())


class ExtractTextTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_extract_text_")
        self.root = Path(self._tmpdir)
        self._orig_cwd = os.getcwd()
        self._orig_argv = sys.argv
        self._orig_page_filter = dt._PAGE_FILTER
        self.output_paths = []
        os.chdir(self.root)
        subprocess.run(["git", "init", "-q"], check=True)
        self._git("symbolic-ref", "HEAD", "refs/heads/master")
        self.write("en/modules/ROOT/pages/index.adoc", "= Index\n")
        self.write_bytes("en/modules/ROOT/images/unchanged.png", b"unchanged")
        self.write_bytes("en/modules/ROOT/images/modified.png", b"old")
        self.write_bytes("en/modules/ROOT/images/deleted.png", b"deleted")
        self.write_bytes("en/modules/ROOT/images/old-name.png", b"renamed")
        self._git("add", "-A")
        self._git("commit", "-m", "base")
        self._git("checkout", "-q", "-b", "feature")

    def tearDown(self):
        sys.argv = self._orig_argv
        dt._PAGE_FILTER = self._orig_page_filter
        os.chdir(self._orig_cwd)
        for path in self.output_paths:
            with contextlib.suppress(OSError):
                path.unlink()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.email=test@example.com", "-c", "user.name=Test", *args],
            check=True, capture_output=True, text=True)

    def write(self, rel_path, content):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def write_bytes(self, rel_path, content):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _commit_all(self):
        self._git("add", "-A")
        self._git("commit", "-m", "change")

    def _run(self, lang=None, which="/fake/tesseract", ocr=None, page="BRANCH"):
        sys.argv = ["docs_tool.py", "extract-text"]
        if page is not None:
            sys.argv.extend(["--page", page])
        if page == "BRANCH":
            sys.argv.extend(["--base", "master"])
        if lang is not None:
            sys.argv.extend(["--lang", lang])
        if ocr is None:
            def ocr(_tesseract, path, _lang):
                return subprocess.CompletedProcess(
                    [], 0, stdout=f"Text from {path.name}\n".encode(), stderr=b"")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"PYCHARM_HOSTED": "0", "DOCS_TOOL_IDE_LINKS": "0"}), \
                mock.patch.object(dt.shutil, "which", return_value=which), \
                mock.patch.object(dt, "_run_tesseract", side_effect=ocr) as ocr_mock:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    dt.main()
        output_path = None
        for line in out.getvalue().splitlines():
            if line.startswith("TEXT  "):
                output_path = Path(line[len("TEXT  "):])
                self.output_paths.append(output_path)
        return ctx.exception.code, out.getvalue(), err.getvalue(), ocr_mock, output_path

    def test_no_page_scans_every_repository_image(self):
        code, _, err, ocr, output_path = self._run(page=None)

        self.assertEqual(code, 0, err)
        self.assertEqual([call.args[1] for call in ocr.call_args_list], [
            Path("en/modules/ROOT/images/deleted.png"),
            Path("en/modules/ROOT/images/modified.png"),
            Path("en/modules/ROOT/images/old-name.png"),
            Path("en/modules/ROOT/images/unchanged.png"),
        ])
        self.assertTrue(output_path.is_file())

    def test_page_selects_images_referenced_directly_and_through_includes(self):
        self.write("en/modules/ROOT/pages/index.adoc",
                   "= Index\n\nimage::unchanged.png[]\ninclude::partial$snippet.adoc[]\n")
        self.write("en/modules/ROOT/partials/snippet.adoc", "image::modified.png[]\n")
        self.write("en/modules/ROOT/pages/other.adoc", "image::old-name.png[]\n")
        self._commit_all()

        code, _, err, ocr, output_path = self._run(page="index.adoc")

        self.assertEqual(code, 0, err)
        self.assertEqual([call.args[1] for call in ocr.call_args_list], [
            Path("en/modules/ROOT/images/modified.png"),
            Path("en/modules/ROOT/images/unchanged.png"),
        ])
        content = output_path.read_text(encoding="utf-8")
        self.assertIn("modified.png", content)
        self.assertIn("unchanged.png", content)
        self.assertNotIn("old-name.png", content)
        self.assertNotIn("deleted.png", content)

    def test_combines_added_modified_and_renamed_images_in_one_file(self):
        self.write_bytes("en/modules/ROOT/images/modified.png", b"new")
        self.write_bytes("en/modules/ROOT/images/new.jpg", b"new")
        self._git("mv", "en/modules/ROOT/images/old-name.png",
                  "en/modules/ROOT/images/new-name.png")
        (self.root / "en/modules/ROOT/images/deleted.png").unlink()
        self.write_bytes("en/modules/ROOT/images/ignored.svg", b"svg")
        self.write_bytes("en/modules/ROOT/pages/not-an-image-family.png", b"ignored")
        self.write_bytes("en/blog/modules/ROOT/images/nested.jpeg", b"nested")
        self._commit_all()

        code, out, err, ocr, output_path = self._run(lang="eng+rus")

        self.assertEqual(code, 0, err)
        expected = [
            Path("en/blog/modules/ROOT/images/nested.jpeg"),
            Path("en/modules/ROOT/images/modified.png"),
            Path("en/modules/ROOT/images/new-name.png"),
            Path("en/modules/ROOT/images/new.jpg"),
        ]
        self.assertEqual([call.args[1] for call in ocr.call_args_list], expected)
        self.assertTrue(all(call.args[2] == "eng+rus" for call in ocr.call_args_list))
        self.assertEqual(len(self.output_paths), 1)
        content = output_path.read_text(encoding="utf-8")
        for path in expected:
            self.assertIn(f"===== {path.as_posix()} =====\nText from {path.name}\n", content)
        for excluded in ("unchanged.png", "deleted.png", "ignored.svg", "not-an-image-family.png"):
            self.assertNotIn(excluded, content)
        self.assertIn("TEXT  ", out)
        for n in range(1, 5):
            self.assertIn(f"extracting text: {n}/4", err)
        self.assertNotIn("OCR: [", err)

    def test_no_changed_images_succeeds_without_tesseract_or_output_file(self):
        self.write("en/modules/ROOT/pages/index.adoc", "= Changed\n")
        self._commit_all()

        code, out, err, ocr, output_path = self._run(which=None)

        self.assertEqual(code, 0, err)
        self.assertIn("OK: no new or updated images", out)
        self.assertIsNone(output_path)
        ocr.assert_not_called()

    def test_ocr_failure_is_recorded_and_remaining_images_are_processed(self):
        self.write_bytes("en/modules/ROOT/images/bad.png", b"bad")
        self.write_bytes("en/modules/ROOT/images/good.png", b"good")
        self._commit_all()

        def ocr(_tesseract, path, _lang):
            if path.name == "bad.png":
                return subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"cannot read image")
            return subprocess.CompletedProcess([], 0, stdout=b"Readable text\n", stderr=b"")

        code, _, err, ocr, output_path = self._run(ocr=ocr)

        self.assertEqual(code, 2)
        self.assertEqual(ocr.call_count, 2)
        self.assertIn("cannot read image", err)
        content = output_path.read_text(encoding="utf-8")
        self.assertIn("bad.png =====\n[OCR ERROR: cannot read image]", content)
        self.assertIn("good.png =====\nReadable text", content)

    def test_empty_ocr_result_warns_but_succeeds(self):
        self.write_bytes("en/modules/ROOT/images/empty.png", b"empty")
        self._commit_all()

        def ocr(_tesseract, _path, _lang):
            return subprocess.CompletedProcess([], 0, stdout=b"\n", stderr=b"")

        code, _, err, _, output_path = self._run(ocr=ocr)

        self.assertEqual(code, 0)
        self.assertIn("no text recognized", err)
        self.assertTrue(output_path.is_file())

    def test_missing_tesseract_is_a_usage_error(self):
        self.write_bytes("en/modules/ROOT/images/new.png", b"new")
        self._commit_all()

        code, out, err, ocr, output_path = self._run(which=None)

        self.assertEqual(code, 2)
        self.assertIn("requires the 'tesseract' executable", err)
        self.assertNotIn("TEXT  ", out)
        self.assertIsNone(output_path)
        ocr.assert_not_called()

    def test_language_defaults_to_english_and_russian(self):
        self.write_bytes("en/modules/ROOT/images/new.png", b"new")
        self._commit_all()

        code, _, err, ocr, _ = self._run()

        self.assertEqual(code, 0, err)
        self.assertEqual(ocr.call_args.args[2], "eng+rus")

    def test_tesseract_receives_stdout_and_selected_language(self):
        completed = subprocess.CompletedProcess([], 0, stdout=b"text", stderr=b"")
        with mock.patch.object(dt.subprocess, "run", return_value=completed) as run:
            result = dt._run_tesseract("/fake/tesseract", Path("screen.png"), "eng+rus")

        self.assertIs(result, completed)
        run.assert_called_once_with(
            ["/fake/tesseract", "screen.png", "stdout", "-l", "eng+rus"],
            capture_output=True)

    def test_tty_progress_bar_reaches_100_percent(self):
        class TtyOutput(io.StringIO):
            def isatty(self):
                return True

        stream = TtyOutput()
        with mock.patch.object(dt.sys, "stderr", stream):
            progress = dt._OcrProgress(2)
            progress.start(Path("first.png"))
            progress.finish_one()
            progress.start(Path("second.png"))
            progress.finish_one()
            progress.done()

        output = stream.getvalue()
        self.assertIn("\rOCR: [", output)
        self.assertIn("0/2", output)
        self.assertIn("50% 1/2", output)
        self.assertIn("100% 2/2", output)
        self.assertIn("first.png", output)
        self.assertIn("second.png", output)
        self.assertTrue(output.endswith("\n"))


@unittest.skipUnless(os.name == "posix", "SIGINT subprocess tests require POSIX")
class InterruptionTests(unittest.TestCase):
    DT = str(Path(__file__).resolve().parent.parent / "docs_tool.py")

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_interrupt_")
        self.root = Path(self._tmpdir)
        self.write("en/modules/ROOT/pages/index.adoc", "= Index\n")

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def write(self, rel_path, content):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def popen(self, args, env=None):
        return subprocess.Popen(
            [sys.executable, self.DT, *args], cwd=self.root, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True)

    def assert_interrupted(self, proc):
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 130, err)
        self.assertIn("Interrupted by user.", err)
        self.assertNotIn("Traceback (most recent call last)", err)
        return out, err

    def test_extract_text_cleans_up_partial_output(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        ready = self.root / "tesseract-ready"
        tesseract = bin_dir / "tesseract"
        tesseract.write_text(
            f"#!{sys.executable}\n"
            "import os\n"
            "import time\n"
            "from pathlib import Path\n"
            "Path(os.environ['DOCS_TOOL_TEST_READY']).write_text('ready')\n"
            "time.sleep(2)\n", encoding="utf-8")
        tesseract.chmod(0o755)
        self.write("en/modules/ROOT/images/new.png", "image")
        tmp_dir = self.root / "tmp"
        tmp_dir.mkdir()
        env = dict(os.environ,
                   PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                   TMPDIR=str(tmp_dir), DOCS_TOOL_TEST_READY=str(ready))
        proc = self.popen(["extract-text"], env=env)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                self.assertIsNone(proc.poll())
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "fake Tesseract did not start")
            self.assertEqual(len(list(tmp_dir.glob("docs-tool-ocr-*.txt"))), 1)

            proc.send_signal(signal.SIGINT)
            self.assert_interrupted(proc)
            self.assertEqual(list(tmp_dir.glob("docs-tool-ocr-*.txt")), [])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    def test_links_cancel_queued_probes(self):
        started = threading.Event()
        release = threading.Event()
        requests = []
        lock = threading.Lock()

        class BlockingHandler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                with lock:
                    requests.append(self.path)
                    if len(requests) >= 3:
                        started.set()
                release.wait(10)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BlockingHandler)
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        proc = None
        try:
            port = server.server_address[1]
            urls = "\n".join(f"http://127.1:{port}/{i}" for i in range(20))
            self.write("en/modules/ROOT/pages/index.adoc", "= Links\n\n" + urls + "\n")
            proc = self.popen(["check", "links", "--timeout", "30"])
            self.assertTrue(started.wait(5), "link probes did not start")

            proc.send_signal(signal.SIGINT)
            time.sleep(0.2)
            release.set()
            self.assert_interrupted(proc)
            self.assertLess(len(requests), 20)
        finally:
            release.set()
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()
            server.shutdown()
            server.server_close()
            server_thread.join()


@unittest.skipUnless(dt.argcomplete, "argcomplete not installed")
class CheckRuleCompletionTests(unittest.TestCase):
    """`check <family> <TAB>` should offer that one family's --<rule> flags
    (which are help=SUPPRESS, so otherwise hidden), and nothing from other
    families."""

    DT = str(Path(__file__).resolve().parent.parent / "docs_tool.py")

    def _complete(self, line):
        tmp = tempfile.mktemp()
        env = {**os.environ, "_ARGCOMPLETE": "1", "_ARGCOMPLETE_SHELL": "zsh",
               "_ARGCOMPLETE_SUPPRESS_SPACE": "1", "ARGCOMPLETE_USE_TEMPFILES": "1",
               "_ARGCOMPLETE_STDOUT_FILENAME": tmp,
               "COMP_LINE": line, "COMP_POINT": str(len(line))}
        subprocess.run([sys.executable, self.DT], env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            raw = Path(tmp).read_text()
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
        return {c.split(":", 1)[0] for c in raw.split("\013") if c}

    def test_family_scopes_rule_flags(self):
        comps = self._complete("docs_tool.py check l10n ")
        self.assertLessEqual({"--lines", "--structure", "--untranslated",
                              "--examples", "--nav"}, comps)
        self.assertNotIn("--no-yo", comps)      # a style rule
        self.assertNotIn("--backticks", comps)  # a markup rule

    def test_no_rule_flags_before_a_family_is_chosen(self):
        comps = self._complete("docs_tool.py check ")
        self.assertNotIn("--structure", comps)
        self.assertIn("l10n", comps)            # families still offered

    def test_no_rule_flags_with_two_families(self):
        comps = self._complete("docs_tool.py check chars markup ")
        self.assertNotIn("--no-cyrillic", comps)
        self.assertNotIn("--backticks", comps)

    def test_family_hides_other_families_flags(self):
        comps = self._complete("docs_tool.py check l10n ")
        for f in ("--show-unverified", "--offline", "--timeout", "--insecure", "--glossary"):
            self.assertNotIn(f, comps, f)
        self.assertIn("--external-root", comps)  # dependency traversal can enter external content
        self.assertIn("--page", comps)       # generic flags stay
        self.assertIn("--target", comps)

    def test_links_family_keeps_link_flags(self):
        comps = self._complete("docs_tool.py check links ")
        self.assertLessEqual({"--offline", "--show-unverified", "--timeout"}, comps)
        self.assertNotIn("--glossary", comps)

    def test_terms_family_keeps_glossary_refs_keeps_external_root(self):
        self.assertIn("--glossary", self._complete("docs_tool.py check terms "))
        self.assertNotIn("--offline", self._complete("docs_tool.py check terms "))
        self.assertIn("--external-root", self._complete("docs_tool.py check refs "))

    def test_multi_family_keeps_a_flag_either_family_uses(self):
        comps = self._complete("docs_tool.py check terms l10n ")
        self.assertIn("--glossary", comps)          # terms uses it
        self.assertNotIn("--offline", comps)        # neither does

    def test_family_already_on_the_line_is_not_re_offered(self):
        comps = self._complete("docs_tool.py check l10n ")
        self.assertNotIn("l10n", comps)
        self.assertIn("chars", comps)

    def test_flags_unfiltered_before_a_family_is_chosen(self):
        comps = self._complete("docs_tool.py check ")
        self.assertLessEqual({"--offline", "--glossary", "--external-root"}, comps)

    def test_show_completes_rule_names_and_ids(self):
        comps = self._complete("docs_tool.py show ")
        self.assertLessEqual({"all", "no-yo", "structure", "LN06"}, comps)

    def test_list_completes_its_two_subcommands(self):
        comps = self._complete("docs_tool.py list ")
        self.assertLessEqual({"rules", "targets"}, comps)
        self.assertNotIn("docs_tool.py", comps)   # not falling back to filenames


class RunSyncGitRewordTests(unittest.TestCase):
    """Integration test for the git-backed reworded-paragraph detection in
    run_sync: an EN paragraph reworded (not just extended) since RU was last
    touched must be appended as new text with the old RU translation kept
    alongside as a `// STALE VERSION:` comment, not silently discarded."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="docs_tool_sync_git_")
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)
        subprocess.run(["git", "init", "-q"], check=True)

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _git(self, *args):
        subprocess.run(
            ["git", "-c", "user.email=test@example.com", "-c", "user.name=Test", *args],
            check=True, capture_output=True,
        )

    def write(self, rel_path: str, content: str) -> Path:
        p = Path(rel_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_reworded_paragraph_marked_stale_not_overwritten_silently(self):
        en_rel = "en/modules/ROOT/pages/foo.adoc"
        ru_rel = "ru/modules/ROOT/pages/foo.adoc"
        self.write(en_rel, "== Title\n\nThis is the original explanation of caching behavior.\n")
        self.write(ru_rel, "== Заголовок\n\nЭто оригинальное объяснение поведения кэширования.\n")
        self._git("add", "-A")
        self._git("commit", "-m", "initial")

        self.write(en_rel, "== Title\n\nThis paragraph now explains caching in a completely different way.\n")
        self._git("add", "-A")
        self._git("commit", "-m", "reword EN paragraph")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dt.run_sync(en_rel, dry_run=False)

        result = Path(ru_rel).read_text(encoding="utf-8")
        self.assertIn("This paragraph now explains caching in a completely different way.", result)
        self.assertIn("// STALE VERSION:", result)
        self.assertIn("Это оригинальное объяснение поведения кэширования.", result)


class FamilySelectionTests(unittest.TestCase):
    """_resolve_family_selection: the routing layer that maps
    `check <family> [--rule] [--target]` to internal CHECKS keys."""

    def test_every_family_and_rule_maps_to_a_real_check(self):
        for fam, rules in dt.FAMILIES.items():
            for rule, targets in rules.items():
                for key in targets.values():
                    self.assertIn(key, dt.CHECKS, f"{fam} --{rule} -> {key}")

    def test_every_check_is_reachable_through_some_family(self):
        reachable = {k for subs in dt.FAMILIES.values()
                     for t in subs.values() for k in t.values()}
        self.assertEqual(reachable, set(dt.CHECKS))

    def test_rule_names_are_unique_across_families(self):
        seen = [rule for rules in dt.FAMILIES.values() for rule in rules]
        self.assertEqual(len(seen), len(set(seen)))

    def test_whole_family_runs_every_target(self):
        self.assertEqual(
            set(dt._resolve_family_selection("style", None, None)),
            {"pages-no-yo", "pages-file-path-italics", "pages-table-cell-periods",
             "pages-no-curly-quotes", "pages-no-copyright-symbols",
             "pages-required-attrs", "pages-heading-no-period", "pages-heading-no-markup",
             "pages-table-empty-cells", "pages-link-new-tab", "pages-link-text-markup",
             "pages-list-item-punctuation", "pages-xref-own-product",
             "pages-image-alt", "pages-icon-svg", "pages-xref-title", "pages-admonition-caption",
             "pages-heading-article", "pages-heading-gerund", "pages-table-header",
             "pages-shell-block-lang"},
        )
        self.assertEqual(
            set(dt._resolve_family_selection("refs", None, None)),
            {"pages-broken-refs", "pages-orphaned", "partials-orphaned",
             "examples-orphaned", "images-orphaned", "tags-orphaned", "pages-missing-xref-text",
             "nav-duplicate-entries"},
        )

    def test_whole_chars_family_skips_opt_in_trailing_whitespace(self):
        selected = set(dt._resolve_family_selection("chars", None, None))
        self.assertIn("pages-no-cyrillic", selected)
        self.assertNotIn("pages-no-trailing-whitespace", selected)
        self.assertNotIn("examples-no-trailing-whitespace", selected)

    def test_rule_without_target_defaults_to_pages(self):
        self.assertEqual(
            dt._resolve_family_selection("chars", {"no-cyrillic"}, None),
            ["pages-no-cyrillic"],
        )

    def test_orphaned_rule_without_target_defaults_to_all(self):
        self.assertEqual(
            dt._resolve_family_selection("refs", {"orphaned"}, None),
            ["pages-orphaned", "partials-orphaned", "examples-orphaned",
             "images-orphaned", "tags-orphaned"],
        )

    def test_rule_with_target_picks_it(self):
        self.assertEqual(
            dt._resolve_family_selection("chars", {"no-cyrillic"}, "examples"),
            ["examples-no-cyrillic"],
        )

    def test_target_all_expands_every_target(self):
        self.assertEqual(
            set(dt._resolve_family_selection("chars", {"no-cyrillic"}, "all")),
            {"pages-no-cyrillic", "examples-no-cyrillic"},
        )

    def test_target_filters_whole_family(self):
        self.assertEqual(
            dt._resolve_family_selection("refs", None, "images"),
            ["images-orphaned"],
        )

    def test_none_family_spans_every_non_network_family(self):
        self.assertEqual(
            set(dt._resolve_family_selection(None, None, None)),
            set(dt.CHECKS) - {"links-external"} - dt._OPT_IN_CHECKS,
        )

    def test_network_family_only_runs_when_named(self):
        self.assertNotIn("links-external", dt._resolve_family_selection(None, None, None))
        self.assertEqual(dt._resolve_family_selection("links", None, None), ["links-external"])
        self.assertEqual(
            dt._resolve_family_selection("links", {"external"}, None), ["links-external"])

    def test_no_matching_target_yields_empty(self):
        self.assertEqual(dt._resolve_family_selection("style", None, "images"), [])

    def test_selection_is_deduplicated_and_ordered(self):
        got = dt._resolve_family_selection(None, None, None)
        self.assertEqual(len(got), len(set(got)))

    def test_family_of(self):
        self.assertEqual(dt._family_of("no-yo"), "style")
        self.assertEqual(dt._family_of("structure"), "l10n")
        self.assertIsNone(dt._family_of("nonsense"))


class CliRoutingTests(unittest.TestCase):
    """End-to-end routing through the check/show/list/sync subcommands."""

    def setUp(self):
        self._argv = sys.argv
        self._pf = dt._PAGE_FILTER
        self._tmp = tempfile.mkdtemp(prefix="docs_tool_cli_")
        self._cwd = os.getcwd()
        os.chdir(self._tmp)
        # Enough of a tree for _require_a_docs_tree to let a check run --
        # these tests are about routing, not findings, so it stays empty.
        (Path(self._tmp) / "en" / "modules" / "ROOT" / "pages").mkdir(parents=True)

    def tearDown(self):
        sys.argv = self._argv
        dt._PAGE_FILTER = self._pf
        os.chdir(self._cwd)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _run(self, *args):
        sys.argv = ["docs_tool.py", *args]
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                dt.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return code, out.getvalue(), err.getvalue()

    def test_list_prints_the_family_map(self):
        code, out, _ = self._run("list")
        self.assertEqual(code, 0)
        self.assertIn("chars", out)
        self.assertIn("--no-yo", out)
        self.assertIn("CH01", out)
        self.assertIn("no Cyrillic", out)          # a SUMMARIES blurb
        self.assertNotIn("pages-no-cyrillic", out) # no internal-key line in the tree

    def test_show_rule_prints_its_rationale(self):
        code, out, _ = self._run("show", "no-yo")
        self.assertEqual(code, 0)
        self.assertIn("ST01", out)
        self.assertIn("check style --no-yo", out)
        self.assertIn("ё", out)                    # from the docstring

    def test_show_rule_id_case_insensitive(self):
        code, out, _ = self._run("show", "ln02")
        self.assertEqual(code, 0)
        self.assertIn("check l10n --structure", out)

    def test_show_unknown_name_errors(self):
        code, _, err = self._run("show", "not-a-rule")
        self.assertEqual(code, 2)
        self.assertIn("unknown rule", err)

    def test_list_with_a_rule_name_hints_at_show(self):
        code, _, err = self._run("list", "no-yo")
        self.assertEqual(code, 2)
        self.assertIn("show no-yo", err)

    def test_list_targets(self):
        code, out, _ = self._run("list", "targets")
        self.assertEqual(code, 0)
        self.assertIn("pages", out)
        self.assertIn("nav.adoc", out)
        for t in dt._SCAN_TARGETS + ("all",):
            self.assertIn(t, out)

    def test_list_external_roots_merges_auto_and_explicit(self):
        """End-to-end through main(): a sibling directory with its own
        antora.yml name, auto-discovered, plus an explicit --external-root
        override for the same name."""
        sibling = Path(self._tmp).parent / f"sibling-{Path(self._tmp).name}"
        (sibling / "en").mkdir(parents=True)
        (sibling / "en" / "antora.yml").write_text("name: SIBLING\nversion: '1.0'\n", encoding="utf-8")
        try:
            code, out, _ = self._run("list", "external-roots",
                                      "--auto-external-root", str(sibling.parent))
            self.assertEqual(code, 0)
            self.assertIn(f"SIBLING={sibling.resolve()}", out.splitlines())

            code, out, _ = self._run("list", "external-roots",
                                      "--auto-external-root", str(sibling.parent),
                                      "--external-root", "SIBLING=/override")
            self.assertEqual(code, 0)
            self.assertEqual(out.strip().splitlines()[-1], "SIBLING=/override")
        finally:
            shutil.rmtree(sibling, ignore_errors=True)

    def test_list_external_roots_empty_without_any_flags(self):
        code, out, _ = self._run("list", "external-roots")
        self.assertEqual(code, 0)
        self.assertIn("no external roots", out)

    def test_check_with_auto_external_root_runs(self):
        """--auto-external-root reaches 'check' the same way --external-root
        already does -- a bad DIR is a usage error, same as a bad
        --external-root PATH is left to _load_external_components."""
        code, _, err = self._run("check", "refs", "--broken",
                                  "--auto-external-root", "/no/such/dir")
        self.assertEqual(code, 2)
        self.assertIn("--auto-external-root", err)
        self.assertIn("not a directory", err)

    def test_check_requires_a_family(self):
        code, _, err = self._run("check")
        self.assertEqual(code, 2)
        self.assertIn("FAMILY", err)  # argparse: "the following arguments are required: FAMILY"

    def test_check_accepts_multiple_families(self):
        code, out, err = self._run("check", "chars", "markup")
        self.assertEqual(code, 0, err)   # no fixture tree -> nothing found

    def test_rule_with_multiple_families_is_rejected(self):
        code, _, err = self._run("check", "chars", "markup", "--backticks")
        self.assertEqual(code, 2)
        self.assertIn("exactly one family", err)

    def test_wrong_rule_for_family_is_rejected(self):
        code, _, err = self._run("check", "chars", "--no-yo")
        self.assertEqual(code, 2)
        self.assertIn("--no-yo", err)

    def test_check_sets_page_filter_then_runs(self):
        # The page has to exist -- an unmatched --page is a usage error now
        # (see UnmatchedPageRejectionTests). It stays empty: this is about
        # routing and --page parsing, not findings.
        for lang in ("en", "ru"):
            d = Path(self._tmp) / lang / "modules/ROOT/pages"
            d.mkdir(parents=True, exist_ok=True)
            (d / "foo.adoc").write_text("= T\n")
        code, out, _ = self._run("check", "l10n", "--structure", "--page", "foo.adoc")
        self.assertEqual(dt._PAGE_FILTER, {"names": {("foo",)}, "dirs": set()})
        self.assertEqual(code, 0)

    def test_chars_default_skips_trailing_whitespace_but_explicit_rule_runs_it(self):
        page = Path(self._tmp) / "en/modules/ROOT/pages/p.adoc"
        page.write_text("= T\n\nTrailing space \n", encoding="utf-8")

        code, out, err = self._run("check", "chars")
        self.assertEqual(code, 0, err)
        self.assertNotIn("CH06", out)
        self.assertNotIn("trailing whitespace", out)

        code, out, err = self._run("check", "chars", "--trailing-whitespace")
        self.assertEqual(code, 1, err)
        self.assertIn("trailing whitespace", out)

    def test_opt_in_rule_is_labelled_in_listings(self):
        for args in (("list",), ("list", "rules"), ("show", "CH06")):
            code, out, err = self._run(*args)
            self.assertEqual(code, 0, err)
            self.assertIn("opt-in", out)

    def test_duplicate_nav_runs_and_is_labelled_advisory(self):
        nav = Path(self._tmp) / "en/modules/ROOT/nav.adoc"
        nav.write_text(
            "* xref:guide.adoc[Guide]\n* xref:guide.adoc[Guide again]\n",
            encoding="utf-8",
        )

        code, out, err = self._run("check", "refs", "--duplicate-nav")
        self.assertEqual(code, 1, err)
        self.assertIn("ADVISORY", out)
        self.assertIn("2 occurrences", out)

        for args in (("list",), ("list", "rules"), ("show", "RF08")):
            code, out, err = self._run(*args)
            self.assertEqual(code, 0, err)
            self.assertIn("advisory", out)
        self.assertIn("suggest: warn", out)

    def test_target_flag_is_accepted(self):
        code, _, err = self._run("check", "refs", "--orphaned", "--target", "images")
        self.assertEqual(code, 0, err)

    def test_orphaned_without_target_runs_all_five(self):
        code, out, err = self._run("check", "refs", "--orphaned")
        self.assertEqual(code, 0, err)
        for rid in ("RF02", "RF03", "RF04", "RF05", "RF06"):
            self.assertIn(f"=== {rid}  check refs --orphaned", out)

    def test_page_scope_skips_orphaned_checks_but_runs_broken_refs(self):
        (Path(self._tmp) / "en/modules/ROOT/pages/foo.adoc").write_text("= Foo\n")

        code, out, err = self._run("check", "refs", "--page", "foo.adoc")

        self.assertEqual(code, 0, err)
        self.assertIn("=== RF01  check refs --broken ===\nOK:", out)
        self.assertIn("=== RF07  check refs --missing-xref-text ===\nOK:", out)
        for rid in ("RF02", "RF03", "RF04", "RF05", "RF06"):
            self.assertRegex(
                out,
                rf"=== {rid}  check refs --orphaned[^\n]* ===\n"
                r"SKIP: repository-global check; not applicable with --page\.",
            )
        self.assertNotIn("ORPHANED", out)

    def test_page_scope_skips_each_repository_global_check(self):
        (Path(self._tmp) / "en/modules/ROOT/pages/foo.adoc").write_text("= Foo\n")

        for key in sorted(dt._GLOBAL_CHECKS):
            with self.subTest(check=key):
                code, out, err = self._run(
                    *dt._check_command(key).split(), "--page", "foo.adoc")
                self.assertEqual(code, 0, err)
                self.assertIn(
                    "SKIP: repository-global check; not applicable with --page.", out)
                self.assertNotIn("OK:", out)

    def test_page_scope_runs_dependency_checks_instead_of_skipping_them(self):
        for lang in ("en", "ru"):
            path = Path(self._tmp) / lang / "modules/ROOT/pages/foo.adoc"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("= Foo\n")

        for key in ("examples-no-cyrillic", "examples-no-trailing-whitespace",
                    "examples-parity", "images-dimension-parity"):
            with self.subTest(check=key):
                code, out, err = self._run(
                    *dt._check_command(key).split(), "--page", "foo.adoc")
                self.assertEqual(code, 0, err)
                self.assertIn("OK:", out)
                self.assertNotIn("SKIP:", out)

    def test_multi_check_run_shows_external_root_warning_once(self):
        code, _, err = self._run("check", "refs", "--orphaned")
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("note: no --external-root registered"), 1)

    def test_bad_target_value_is_rejected(self):
        code, _, err = self._run("check", "chars", "--target", "bogus")
        self.assertEqual(code, 2)
        self.assertIn("bogus", err)

    def test_multi_rule_run_headers_name_the_rule_not_the_registry_key(self):
        """Section headers are what the user would type to re-run just that
        rule -- internal CHECKS keys (pages-no-cyrillic) are not a surface."""
        code, out, _ = self._run("check", "chars")
        self.assertIn("=== CH01  check chars --no-cyrillic ===", out)
        self.assertIn("=== CH02  check chars --no-cyrillic --target examples ===", out)
        self.assertNotIn("=== pages-no-cyrillic ===", out)

    def test_list_rules_prints_commands_sorted_by_id(self):
        code, out, _ = self._run("list", "rules")
        self.assertEqual(code, 0)
        self.assertIn("CH01  check chars --no-cyrillic", out)
        self.assertIn("RF04  check refs --orphaned --target examples", out)
        self.assertIn("TM01  check terms", out)
        self.assertNotIn("pages-no-cyrillic", out)   # no internal registry keys
        lines = [l for l in out.splitlines() if l[:2] in ("CH", "MK", "RF", "ST", "TM", "LN")]
        self.assertEqual(lines, sorted(lines))

    def test_bare_invocation_prints_command_help(self):
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertIn("check <family>", out)
        self.assertIn("{check,show,list,sync,extract-text}", out)

    def test_top_level_help_prints_command_help(self):
        code, out, _ = self._run("--help")
        self.assertEqual(code, 0)
        self.assertIn("check <family>", out)


class MultiComponentCheckTests(unittest.TestCase):
    def setUp(self):
        self._argv = sys.argv
        self._pf = dt._PAGE_FILTER
        self._cwd = os.getcwd()
        self._roots = dt.EN_MODULES_ROOT, dt.RU_MODULES_ROOT
        self._external = dt.EXTERNAL_COMPONENTS
        self.root = Path(tempfile.mkdtemp(prefix="docs_tool_multicomponent_")).resolve()
        os.chdir(self.root)

    def tearDown(self):
        sys.argv = self._argv
        dt._PAGE_FILTER = self._pf
        dt.EN_MODULES_ROOT, dt.RU_MODULES_ROOT = self._roots
        dt.EXTERNAL_COMPONENTS = self._external
        dt._OWN_COMPONENT_NAME_CACHE.clear()
        os.chdir(self._cwd)
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, rel_path, content=""):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _component(self, name, langs=("en", "ru")):
        for lang in langs:
            self._write(f"{lang}/{name}/antora.yml", f"name: {name}\nversion: master\n")
            (self.root / lang / name / "modules" / "ROOT" / "pages").mkdir(parents=True)

    def _run(self, *args):
        sys.argv = ["docs_tool.py", *args]
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                dt.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return code, out.getvalue(), err.getvalue()

    def test_check_scans_every_nested_component(self):
        self._component("blog")
        self._component("home")
        self._write("en/blog/modules/ROOT/pages/post.adoc", "Plain text.\n")
        self._write("en/home/modules/ROOT/pages/index.adoc", "Curly ’ quote.\n")

        code, out, err = self._run("check", "style", "--no-curly-quotes")

        self.assertEqual(code, 1, err)
        self.assertIn("--- component: blog ---", out)
        self.assertIn("--- component: home ---", out)
        self.assertIn("en/home/modules/ROOT/pages/index.adoc:1:7", out)
        self.assertIn("OK: no curly quote", out.split("--- component: blog ---")[1].split("--- component: home ---")[0])

    def test_explicit_page_filter_matches_nested_content(self):
        self._component("blog")
        self._write("en/blog/modules/ROOT/pages/post.adoc", "Plain text.\n")

        code, _, err = self._run("check", "style", "--no-curly-quotes", "--page", "post.adoc")

        self.assertEqual(code, 0, err)
        self.assertEqual(dt._PAGE_FILTER["names"], {("post",)})

    def test_qualified_reference_to_sibling_component_resolves(self):
        self._component("blog")
        self._component("home")
        self._write("en/home/modules/ROOT/pages/index.adoc", "= Home\n")
        self._write("en/blog/modules/ROOT/pages/post.adoc",
                    "xref:home::index.adoc[Home]\nxref:home::missing.adoc[Missing]\n")

        code, out, err = self._run("check", "refs", "--broken")

        self.assertEqual(code, 1, out + err)
        self.assertIn("post.adoc:2", out)
        self.assertNotIn("post.adoc:1", out)
        self.assertNotIn("left unchecked", err)
        self.assertIn("note: no --external-root registered", err)

    def test_repo_accepts_nested_component_tree(self):
        self._component("blog")
        self._write("en/blog/modules/ROOT/pages/post.adoc", "Curly ’ quote.\n")
        neutral = self.root / "neutral"
        neutral.mkdir()
        os.chdir(neutral)

        code, out, err = self._run("check", "style", "--no-curly-quotes",
                                   "--repo", str(self.root))

        self.assertEqual(code, 1, err)
        self.assertIn("en/blog/modules/ROOT/pages/post.adoc", out)

    def test_branch_page_scope_selects_nested_content(self):
        self._component("blog")
        self._write("en/blog/modules/ROOT/pages/post.adoc", "Plain text.\n")
        subprocess.run(["git", "init", "-q"], check=True)
        subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/master"], check=True)
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "-c", "user.email=test@example.com",
                        "-c", "user.name=Test", "commit", "-m", "base"],
                       check=True, capture_output=True)
        subprocess.run(["git", "checkout", "-q", "-b", "feature"], check=True)
        self._write("en/blog/modules/ROOT/pages/post.adoc", "Curly ’ quote.\n")
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "-c", "user.email=test@example.com",
                        "-c", "user.name=Test", "commit", "-m", "change"],
                       check=True, capture_output=True)

        code, out, err = self._run("check", "style", "--no-curly-quotes",
                                   "--page", "BRANCH", "--base", "master")

        self.assertEqual(code, 1, err)
        self.assertIn("Curly", out)

    def test_sync_full_path_supports_nested_components(self):
        self._component("blog")
        self._write("en/blog/modules/ROOT/pages/post.adoc", "= Title\n\nText.\n")
        self._write("ru/blog/modules/ROOT/pages/post.adoc", "= Заголовок\n\nТекст.\n")

        code, out, err = self._run("sync", "en/blog/modules/ROOT/pages/post.adoc", "--dry-run")

        self.assertEqual(code, 0, err)
        self.assertIn("already matches", out)
        self.assertIn("ru/blog/modules/ROOT/pages/post.adoc", out)


class MultiRepoCheckTests(unittest.TestCase):
    """End-to-end tests for `check ... --repo PATH` (repeatable): chdir's
    into each target in turn -- the same thing you'd do by hand (cd repo
    && docs_tool check ...) -- so every relative-path convention already
    in this file (EN_MODULES_ROOT/RU_MODULES_ROOT, git status for --page
    UNCOMMITTED, *-glossary.psv auto-discovery) just works without being
    taught about a second repo."""

    def setUp(self):
        self._argv = sys.argv
        self._pf = dt._PAGE_FILTER
        self._cwd = os.getcwd()
        # Resolved right away: the code under test resolves every --repo
        # path too (following symlinks, e.g. macOS's /var -> /private/var),
        # so comparing raw mkdtemp() output against printed output would
        # spuriously fail on that platform alone.
        self._tmp = Path(tempfile.mkdtemp(prefix="docs_tool_multirepo_")).resolve()
        # A neutral cwd that is NOT one of the --repo targets and is not
        # itself a docs tree -- proves --repo doesn't depend on cwd.
        self._neutral = Path(self._tmp) / "neutral"
        self._neutral.mkdir()
        os.chdir(self._neutral)
        self.repo_a = Path(self._tmp) / "repo-a"
        self.repo_b = Path(self._tmp) / "repo-b"

    def tearDown(self):
        sys.argv = self._argv
        dt._PAGE_FILTER = self._pf
        os.chdir(self._cwd)
        shutil.rmtree(self._tmp, ignore_errors=True)

    @staticmethod
    def _write(base: Path, rel_path: str, content: str = "") -> Path:
        p = base / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def _run(self, *args):
        sys.argv = ["docs_tool.py", *args]
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                dt.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return code, out.getvalue(), err.getvalue()

    def test_runs_selected_check_against_each_repo_in_turn(self):
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "Curly ’ quote here.\n")
        self._write(self.repo_b, "en/modules/ROOT/pages/p.adoc", "Plain text, no issue.\n")
        code, out, _ = self._run("check", "style", "--no-curly-quotes",
                                  "--repo", str(self.repo_a), "--repo", str(self.repo_b))
        self.assertEqual(code, 1)
        self.assertIn(f"##### {self.repo_a}", out)
        self.assertIn(f"##### {self.repo_b}", out)
        self.assertIn("Curly", out)
        # repo_b is genuinely clean -- its own section shouldn't carry repo_a's finding.
        self.assertIn("OK: no curly quote", out.split(f"##### {self.repo_b}")[1])

    def test_no_repo_flag_still_checks_cwd_unchanged(self):
        """Default behavior (no --repo) is untouched: cwd here is a
        docs-tree-less neutral dir, so it should refuse exactly like
        before this feature existed."""
        code, _, err = self._run("check", "style", "--no-curly-quotes")
        self.assertEqual(code, 2)
        self.assertIn("run docs_tool from the docs repo root", err)

    def test_bad_repo_path_aborts_before_checking_the_good_one(self):
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "fine\n")
        code, out, err = self._run("check", "style", "--no-curly-quotes",
                                    "--repo", str(self.repo_a),
                                    "--repo", str(self.repo_a / "nope"))
        self.assertEqual(code, 2)
        self.assertNotIn("#####", out)  # nothing checked, not even the valid repo
        self.assertIn("no en/modules/ or ru/modules/ found", err)

    def test_page_matching_only_one_of_several_repos_is_not_an_error(self):
        self._write(self.repo_a, "en/modules/ROOT/pages/only-in-a.adoc", "Curly ’ quote.\n")
        self._write(self.repo_b, "en/modules/ROOT/pages/only-in-b.adoc", "Plain.\n")
        code, out, _ = self._run("check", "style", "--no-curly-quotes",
                                  "--repo", str(self.repo_a), "--repo", str(self.repo_b),
                                  "--page", "only-in-a.adoc")
        self.assertEqual(code, 1)
        self.assertIn("Curly", out)

    def test_page_matching_nowhere_is_still_an_error(self):
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "fine\n")
        self._write(self.repo_b, "en/modules/ROOT/pages/p.adoc", "fine\n")
        code, out, err = self._run("check", "style", "--no-curly-quotes",
                                    "--repo", str(self.repo_a), "--repo", str(self.repo_b),
                                    "--page", "nonexistent.adoc")
        self.assertEqual(code, 2)
        self.assertNotIn("#####", out)
        self.assertIn("matched no file in any of the given --repo targets", err)

    def test_uncommitted_resolving_to_nothing_does_not_abort_remaining_repos(self):
        """The single-repo shortcut (sys.exit(0) when UNCOMMITTED resolves
        to nothing) must not end the whole multi-repo run early -- each
        repo's own git status is independent."""
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "fine\n")
        self._write(self.repo_b, "en/modules/ROOT/pages/p.adoc", "fine\n")
        for repo in (self.repo_a, self.repo_b):
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        code, out, _ = self._run("check", "style", "--no-curly-quotes",
                                  "--repo", str(self.repo_a), "--repo", str(self.repo_b),
                                  "--page", "UNCOMMITTED")
        self.assertEqual(code, 0)
        self.assertIn(f"##### {self.repo_a}", out)
        self.assertIn(f"##### {self.repo_b}", out)
        self.assertEqual(out.count("no uncommitted .adoc changes"), 2)

    def test_branch_scope_is_recomputed_for_each_repo(self):
        for repo in (self.repo_a, self.repo_b):
            self._write(repo, "en/modules/ROOT/pages/p.adoc", "Plain text.\n")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/master"],
                           cwd=repo, check=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.email=test@example.com",
                            "-c", "user.name=Test", "commit", "-m", "base"],
                           cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=repo, check=True)
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "Curly ’ quote.\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo_a, check=True)
        subprocess.run(["git", "-c", "user.email=test@example.com",
                        "-c", "user.name=Test", "commit", "-m", "change"],
                       cwd=self.repo_a, check=True, capture_output=True)

        code, out, err = self._run("check", "style", "--no-curly-quotes",
                                    "--repo", str(self.repo_a), "--repo", str(self.repo_b),
                                    "--page", "BRANCH", "--base", "master")

        self.assertEqual(code, 1, err)
        self.assertIn("Curly", out.split(f"##### {self.repo_b}")[0])
        self.assertIn("no branch .adoc changes", out.split(f"##### {self.repo_b}")[1])

    def test_branch_nav_scope_is_recomputed_for_each_repo(self):
        for repo in (self.repo_a, self.repo_b):
            self._write(repo, "en/modules/ROOT/pages/index.adoc", "= Index\n")
            self._write(repo, "ru/modules/ROOT/pages/index.adoc", "= Index\n")
            self._write(repo, "en/modules/ROOT/nav.adoc", "* xref:index.adoc[Index]\n")
            self._write(repo, "ru/modules/ROOT/nav.adoc", "* xref:index.adoc[Index]\n")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/master"],
                           cwd=repo, check=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.email=test@example.com",
                            "-c", "user.name=Test", "commit", "-m", "base"],
                           cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=repo, check=True)
        self._write(self.repo_a, "en/modules/ROOT/nav.adoc",
                    "* xref:index.adoc[Index]\n* xref:extra.adoc[Extra]\n")
        self._write(self.repo_b, "en/modules/ROOT/pages/index.adoc", "= Changed\n")
        for repo in (self.repo_a, self.repo_b):
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.email=test@example.com",
                            "-c", "user.name=Test", "commit", "-m", "change"],
                           cwd=repo, check=True, capture_output=True)

        code, out, err = self._run("check", "l10n", "--nav",
                                   "--repo", str(self.repo_a), "--repo", str(self.repo_b),
                                   "--page", "BRANCH", "--base", "master")

        self.assertEqual(code, 1, err)
        repo_a_section = out.split(f"##### {self.repo_b}")[0]
        repo_b_section = out.split(f"##### {self.repo_b}")[1]
        self.assertIn("DIFF", repo_a_section)
        self.assertIn("SKIP: repository-global check", repo_b_section)
        self.assertNotIn("DIFF", repo_b_section)

    def test_own_component_name_cache_does_not_leak_across_repos(self):
        """Regression test for a real bug found while testing
        --auto-external-root: _own_component_name caches by lang within
        the active component, so it must not leak across a --repo sweep.
        repo_b's own content here
        contains a fully-qualified reference to "FIRST" -- coincidentally
        repo_a's real antora.yml name, not repo_b's own, and not
        registered via --external-root -- so it must be left unchecked
        (same as if repo_b were checked alone), not wrongly treated as
        repo_b referencing itself (which would resolve it into repo_b's
        own ROOT module, where the target page doesn't exist, and report
        a false BROKEN). repo_a runs first in the sweep specifically so
        its name is what a leaked cache would carry over."""
        self._write(self.repo_a, "en/antora.yml", "name: FIRST\nversion: '1.0'\n")
        self._write(self.repo_a, "en/modules/ROOT/pages/index.adoc", "= Index\n")
        self._write(self.repo_b, "en/antora.yml", "name: SECOND\nversion: '1.0'\n")
        self._write(self.repo_b, "en/modules/ROOT/pages/page.adoc",
                    "xref:FIRST:ROOT:missing.adoc[]\n")
        code, out, err = self._run("check", "refs", "--broken",
                                  "--repo", str(self.repo_a), "--repo", str(self.repo_b))
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("BROKEN", out)
        self.assertIn("left unchecked", err)
        self.assertIn("FIRST", err)

    def test_explicit_glossary_path_resolves_against_original_cwd(self):
        """A relative --glossary PATH must keep pointing at the same file
        for every repo, not wherever chdir happened to land."""
        glossary_path = self._write(
            self._neutral, "shared-glossary.psv",
            "en|ru|ru_pattern|note\ncluster|кластер|кластер<>|\n",
        )
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "The cluster is up.\n")
        self._write(self.repo_a, "ru/modules/ROOT/pages/p.adoc", "Сервер запущен.\n")
        code, out, err = self._run("check", "terms",
                                    "--repo", str(self.repo_a),
                                    "--glossary", glossary_path.name)
        self.assertNotIn("file not found or unreadable", err)
        self.assertIn(f"##### {self.repo_a}", out)

    def test_explicit_glossary_merges_with_the_repos_own_under_repo(self):
        """An explicit --glossary is a base shared across every --repo
        target, but a repo's own *-glossary.psv still contributes on top
        of it -- a term the base never mentions, defined only in the
        repo's local glossary, must still be checked."""
        base = self._write(
            self._neutral, "base-glossary.psv",
            "en|ru|ru_pattern|note\ncluster|кластер|кластер<>|\n",
        )
        self._write(
            self.repo_a, "repo-a-glossary.psv",
            "en|ru|ru_pattern|note\nqueue|очередь|очередь<>|\n",
        )
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "The queue is empty.\n")
        self._write(self.repo_a, "ru/modules/ROOT/pages/p.adoc", "Сервер простаивает.\n")
        code, out, err = self._run("check", "terms",
                                    "--repo", str(self.repo_a), "--glossary", str(base))
        self.assertEqual(code, 1)
        self.assertIn("term 'queue'", out)
        self.assertIn("info: glossary =", err)
        self.assertIn("repo-a-glossary.psv", err)

    def test_repo_glossary_overrides_explicit_base_with_same_term(self):
        base = self._write(
            self._neutral,
            "base-glossary.psv",
            "en|ru|ru_pattern|note\nqueue|список|списк<>|\n",
        )
        self._write(
            self.repo_a,
            "repo-a-glossary.psv",
            "en|ru|ru_pattern|note\nqueue|очередь|очеред<>|\n",
        )
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "The queue is full.\n")
        self._write(self.repo_a, "ru/modules/ROOT/pages/p.adoc", "Список заполнен.\n")

        code, out, err = self._run(
            "check", "terms", "--repo", str(self.repo_a), "--glossary", str(base)
        )

        self.assertEqual(code, 1, err)
        self.assertIn("term 'queue'", out)
        self.assertIn("expected one of ['очередь']", out)
        self.assertNotIn("'список'", out)

    def test_no_local_glossary_prints_no_merge_note(self):
        base = self._write(
            self._neutral, "base-glossary.psv",
            "en|ru|ru_pattern|note\ncluster|кластер|кластер<>|\n",
        )
        self._write(self.repo_a, "en/modules/ROOT/pages/p.adoc", "The cluster is up.\n")
        self._write(self.repo_a, "ru/modules/ROOT/pages/p.adoc", "Кластер запущен.\n")
        code, out, err = self._run("check", "terms",
                                    "--repo", str(self.repo_a), "--glossary", str(base))
        self.assertNotIn("info: glossary =", err)

    def test_relative_glossary_include_is_resolved_for_each_repo(self):
        common = self._write(
            self._tmp,
            "docs-glossary/common-glossary.psv",
            "en|ru|ru_pattern|note\ncache|кеш|кеш<>|\n",
        )
        for repo in (self.repo_a, self.repo_b):
            self._write(
                repo,
                "product-glossary.psv",
                "# glossary-include: ../docs-glossary/common-glossary.psv\n"
                "en|ru|ru_pattern|note\nqueue|очередь|очеред<>|\n",
            )
            self._write(repo, "en/modules/ROOT/pages/p.adoc", "The cache is hot and the queue is full.\n")
            self._write(repo, "ru/modules/ROOT/pages/p.adoc", "Данные сохранены.\n")

        code, out, err = self._run(
            "check", "terms", "--repo", str(self.repo_a), "--repo", str(self.repo_b)
        )

        self.assertEqual(code, 1, err)
        self.assertEqual(out.count("term 'cache'"), 2)
        self.assertEqual(out.count("term 'queue'"), 2)
        self.assertEqual(err.count("after glossary-include resolution"), 2)
        self.assertEqual(err.count(str(common)), 2)

    def test_single_repo_run_keeps_the_either_or_glossary_behavior(self):
        """Without --repo, an explicit --glossary still fully replaces
        auto-discovery -- this feature is scoped to --repo only, since
        that's the only case where a "shared base" story makes sense."""
        self._write(
            self.repo_a, "en/modules/ROOT/pages/p.adoc", "The queue is empty.\n"
        )
        self._write(
            self.repo_a, "ru/modules/ROOT/pages/p.adoc", "Сервер простаивает.\n"
        )
        base = self._write(
            self.repo_a, "base-glossary.psv",
            "en|ru|ru_pattern|note\ncluster|кластер|кластер<>|\n",
        )
        self._write(
            self.repo_a, "local-glossary.psv",
            "en|ru|ru_pattern|note\nqueue|очередь|очередь<>|\n",
        )
        os.chdir(self.repo_a)
        try:
            code, out, err = self._run("check", "terms", "--glossary", str(base))
        finally:
            os.chdir(self._neutral)
        # local-glossary.psv also sits in this repo's root but was never
        # merged in -- no --repo, so the old either/or rule applies and
        # "queue" (only in the local file) is never checked.
        self.assertNotIn("term 'queue'", out)


class RuleIdRegistryTests(unittest.TestCase):
    def test_every_check_has_a_unique_id(self):
        self.assertEqual(set(dt.RULE_IDS), set(dt.CHECKS))
        self.assertEqual(len(set(dt.RULE_IDS.values())), len(dt.CHECKS))

    def test_ids_are_family_prefixed(self):
        prefix = {"chars": "CH", "markup": "MK", "refs": "RF",
                  "style": "ST", "terms": "TM", "l10n": "LN", "links": "LK"}
        for fam, subs in dt.FAMILIES.items():
            for targets in subs.values():
                for key in targets.values():
                    self.assertTrue(dt.RULE_IDS[key].startswith(prefix[fam]),
                                    f"{key} -> {dt.RULE_IDS[key]} (family {fam})")

    def test_show_accepts_an_id(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            dt._show("ST01")
        self.assertIn("check style --no-yo", out.getvalue())

    def test_resolve_check_name(self):
        self.assertEqual(dt._resolve_check_name("no-yo"), "pages-no-yo")
        self.assertEqual(dt._resolve_check_name("LN02"), "pages-structure-parity")
        self.assertEqual(dt._resolve_check_name("examples-orphaned"), "examples-orphaned")
        self.assertIsNone(dt._resolve_check_name("nonsense"))


# ==========================================================================
# check links --external  (LK01)
# ==========================================================================

@contextlib.contextmanager
def mock_sleep():
    real = dt.time.sleep
    dt.time.sleep = lambda *a, **k: None
    try:
        yield
    finally:
        dt.time.sleep = real


def _probe_table(table, calls=None):
    """A stand-in for dt._probe_url. `table` maps url -> one of: an int
    status, a dict of _Probe kwargs, or ("err", kind, text). "*" is the
    fallback. If `calls` is a list, every probed url is appended to it."""
    def fake(url, timeout=None):
        if calls is not None:
            calls.append(url)
        spec = table.get(url, table.get("*", 200))
        if isinstance(spec, dict):
            return dt._Probe(url, **spec)
        if isinstance(spec, tuple):
            return dt._Probe(url, error=(spec[1], spec[2]))
        return dt._Probe(url, status=spec, final_url=url)
    return fake


class ExternalLinkExtractionTests(unittest.TestCase):
    def test_link_and_image_macros(self):
        self.assertEqual(
            dt._extract_urls_from_line("See link:https://a.example/x[here] and image:https://b.example/i.png[]"),
            ["https://a.example/x", "https://b.example/i.png"])

    def test_bare_url(self):
        self.assertEqual(dt._extract_urls_from_line("visit https://ex.example/page for more"),
                         ["https://ex.example/page"])

    def test_macro_url_not_double_counted(self):
        self.assertEqual(dt._extract_urls_from_line("link:https://x.example/p[label]"),
                         ["https://x.example/p"])

    def test_trailing_punctuation_stripped(self):
        self.assertEqual(dt._trim_url("https://x.example/p."), "https://x.example/p")
        self.assertEqual(dt._trim_url("https://x.example/p),"), "https://x.example/p")

    def test_balanced_parens_kept(self):
        self.assertEqual(dt._trim_url("https://en.wikipedia.org/wiki/Foo_(bar)"),
                         "https://en.wikipedia.org/wiki/Foo_(bar)")

    def test_wikipedia_parenthesised_title_survives_extraction(self):
        for line in (
            "the https://en.wikipedia.org/wiki/Kerberos_(protocol)[Kerberos^] page",
            "bare https://en.wikipedia.org/wiki/Kerberos_(protocol) here",
            "trailing https://en.wikipedia.org/wiki/Kerberos_(protocol).",
        ):
            self.assertEqual(dt._extract_urls_from_line(line),
                             ["https://en.wikipedia.org/wiki/Kerberos_(protocol)"], line)

    def test_xml_attribute_value_is_not_a_link(self):
        """Regression test for the nav-first-item.adoc false positive: an
        inline SVG passed through via +++<svg>+++ carries its XML
        namespace as a quoted attribute value -- xmlns="http://.../svg"
        -- which is not a link AsciiDoc renders, or a page anyone would
        visit; check_links_external was probing it as if it were one."""
        line = ('* xref:install.adoc[+++<svg xmlns="http://www.w3.org/2000/svg" '
               'width="24"></svg>+++Installation]')
        self.assertEqual(dt._extract_urls_from_line(line), [])

    def test_prose_parens_around_a_url_are_stripped(self):
        self.assertEqual(
            dt._extract_urls_from_line("see (https://real-site.io/page) for detail"),
            ["https://real-site.io/page"])
        self.assertEqual(
            dt._extract_urls_from_line("(https://en.wikipedia.org/wiki/Foo_(bar)) note"),
            ["https://en.wikipedia.org/wiki/Foo_(bar)"])

    def test_two_urls_in_one_paren_group(self):
        self.assertEqual(
            dt._extract_urls_from_line("(https://a-site.io and https://b-site.io) both"),
            ["https://a-site.io", "https://b-site.io"])

    def test_new_window_caret_stripped(self):
        self.assertEqual(dt._extract_urls_from_line("see https://docker.com^[Docker] now"),
                         ["https://docker.com"])
        self.assertEqual(dt._extract_urls_from_line("link:https://docker.com^[Docker]"),
                         ["https://docker.com"])

    def test_passthrough_plus_wrapper_stripped(self):
        # `link:++URL++[text]` -- the ++ stops attribute substitution, not part of the URL
        self.assertEqual(
            dt._extract_urls_from_line("link:++https://tez.apache.org/releases/0.10.3/rel.txt++[0.10.3^]"),
            ["https://tez.apache.org/releases/0.10.3/rel.txt"])
        self.assertEqual(
            dt._extract_urls_from_line("bare https://trino.io/docs/release-481.html++[x]"),
            ["https://trino.io/docs/release-481.html"])

    def test_internal_plus_in_url_is_kept(self):
        self.assertEqual(
            dt._extract_urls_from_line("https://api.arenadata.io/search?q=a+b next"),
            ["https://api.arenadata.io/search?q=a+b"])

    def test_formatting_wrapped_url_is_not_a_link(self):
        # AsciiDoc renders _http://x_ as italic text, not an autolink
        self.assertEqual(
            dt._extract_urls_from_line("looks like: _http://FQDN:8081_. To log in"), [])
        self.assertEqual(
            dt._extract_urls_from_line("`https://mono.example/x` shown as code"), [])
        # ...but a URL merely near formatting is still a link
        self.assertEqual(dt._extract_urls_from_line("keep _this_ https://real.io/a_b_c here"),
                         ["https://real.io/a_b_c"])
        self.assertEqual(dt._extract_urls_from_line("path https://real.io/a_b_c_ end"),
                         ["https://real.io/a_b_c"])   # lone trailing _ still trimmed

    def test_backslash_escaped_url_is_not_a_link(self):
        self.assertEqual(
            dt._extract_urls_from_line(r"for example \http://FQDN:9999 in the bar"), [])
        self.assertEqual(
            dt._extract_urls_from_line(r"example: _\http://10.20.30.40:11200_."), [])

    def test_attribute_value_url_is_caught(self):
        self.assertEqual(dt._extract_urls_from_line(":page-source: https://repo.example/tree/main"),
                         ["https://repo.example/tree/main"])

    def test_should_probe_filters(self):
        self.assertFalse(dt._should_probe("https://example.com/x"))
        self.assertFalse(dt._should_probe("http://localhost:8080/"))
        self.assertFalse(dt._should_probe("https://{host}/page"))
        self.assertFalse(dt._should_probe("https://host.example/TODO"))
        self.assertTrue(dt._should_probe("https://github.com/org/repo.git"))
        self.assertFalse(dt._should_probe("https://docs.example.org/guide"))   # RFC 2606, suffix
        self.assertTrue(dt._should_probe("https://docs.arenadata.io/guide"))

    def test_private_and_placeholder_hosts_are_skipped(self):
        for u in ("http://10.20.30.40:9000/", "http://192.168.1.1", "http://172.16.0.9",
                  "http://169.254.1.1", "http://10.20.30.444",   # malformed IP
                  "http://FQDN:8081", "http://HOST:PORT", "http://hostname:25000/x",
                  "http://adh-host1.ru-central1.internal:25000/",
                  "https://wiki.corp.lan/page"):
            self.assertFalse(dt._should_probe(u), u)

    def test_public_ip_and_real_host_still_probed(self):
        self.assertTrue(dt._should_probe("https://8.8.8.8/status"))
        self.assertTrue(dt._should_probe("https://docs.arenadata.io/x"))

    def test_allow_domain_suffix_match(self):
        dt.LINK_ALLOW_DOMAINS = {"intranet.acme"}
        try:
            self.assertFalse(dt._should_probe("https://wiki.intranet.acme/x"))
            self.assertTrue(dt._should_probe("https://other.acme/x"))
        finally:
            dt.LINK_ALLOW_DOMAINS = set()

    def test_geo_sensitive_suffix(self):
        self.assertTrue(dt._is_geo_sensitive("publication.pravo.gov.ru"))
        self.assertFalse(dt._is_geo_sensitive("github.com"))


class ExternalLinkClassifyTests(unittest.TestCase):
    def _c(self, **kw):
        return dt._classify_probe(dt._Probe("https://h.example/p", **kw))

    def test_2xx_is_ok(self):
        self.assertEqual(self._c(status=200)[0], "OK")

    def test_404_is_a_finding(self):
        label, _, finding = self._c(status=404)
        self.assertEqual(label, "BROKEN")
        self.assertTrue(finding)

    def test_permanent_redirect_in_chain(self):
        label, detail, finding = dt._classify_probe(
            dt._Probe("https://h.example/p", status=200,
                      redirects=((301, "https://h.example/new"),),
                      final_url="https://h.example/new"))
        self.assertEqual(label, "REDIRECT")
        self.assertFalse(finding)
        self.assertIn("https://h.example/new", detail)

    def test_trailing_slash_redirect_is_not_flagged(self):
        label, _, _ = dt._classify_probe(dt._Probe(
            "https://h.example/docs", status=200,
            redirects=((301, "https://h.example/docs/"),),
            final_url="https://h.example/docs/"))
        self.assertEqual(label, "OK")

    def test_https_upgrade_redirect_is_not_flagged(self):
        label, _, _ = dt._classify_probe(dt._Probe(
            "http://h.example/p", status=301, final_url="https://h.example/p"))
        self.assertEqual(label, "OK")

    def test_cosmetic_redirects_are_not_flagged(self):
        trivial = [
            ("https://nvd.nist.gov/vuln/detail/CVE-2026-0994",
             "https://nvd.nist.gov/vuln/detail/cve-2026-0994"),          # case only
            ("http://hbase.apache.org/book.html#completebulkload",
             "https://hbase.apache.org/book.html"),                     # https + dropped #frag
            ("https://dask.org/", "https://www.dask.org/"),             # +www
        ]
        for src, dst in trivial:
            self.assertEqual(
                dt._classify_probe(dt._Probe(src, status=301, final_url=dst))[0],
                "OK", f"{src} -> {dst}")

    def test_real_redirect_is_still_flagged(self):
        label, detail, _ = dt._classify_probe(dt._Probe(
            "https://phoenix.apache.org/language/index.html", status=301,
            final_url="https://phoenix.apache.org/docs/grammar/"))
        self.assertEqual(label, "REDIRECT")
        self.assertIn("docs/grammar", detail)

    def test_temporary_redirect_is_ok(self):
        self.assertEqual(dt._classify_probe(
            dt._Probe("https://h.example/p", status=200,
                      redirects=((302, "https://h.example/x"),)))[0], "OK")

    def test_403_is_blocked_not_a_finding(self):
        label, _, finding = self._c(status=403)
        self.assertEqual(label, "BLOCKED")
        self.assertFalse(finding)

    def test_5xx_is_server_err(self):
        self.assertEqual(self._c(status=503)[0], "SERVER-ERR")

    def test_timeout_is_unreachable_not_a_finding(self):
        label, _, finding = self._c(error=("timeout", "no response in 10s"))
        self.assertEqual(label, "UNREACHABLE")
        self.assertFalse(finding)

    def test_nxdomain_is_a_finding(self):
        label, _, finding = self._c(error=("dns-nxdomain", "host does not resolve"))
        self.assertEqual(label, "BROKEN")
        self.assertTrue(finding)

    def test_geo_sensitive_failure_is_vpn_not_a_finding(self):
        label, _, finding = dt._classify_probe(
            dt._Probe("https://x.gov.ru/doc", error=("timeout", "no response")))
        self.assertEqual(label, "VPN?")
        self.assertFalse(finding)

    def test_geo_sensitive_nxdomain_still_downgraded(self):
        label, _, finding = dt._classify_probe(
            dt._Probe("https://x.gov.ru/doc", error=("dns-nxdomain", "no")))
        self.assertEqual(label, "VPN?")
        self.assertFalse(finding)


class ProbeOrchestrationTests(unittest.TestCase):
    """_probe_url's retry/back-off logic, with the single HTTP call
    (_http_attempt) faked so nothing touches the network."""

    def setUp(self):
        self._orig = (dt._http_attempt, dt._LINK_PER_HOST_CONCURRENCY)
        dt._LINK_HOST_SEMAPHORES.clear()
        self.calls = []

    def tearDown(self):
        dt._http_attempt, dt._LINK_PER_HOST_CONCURRENCY = self._orig
        dt._LINK_HOST_SEMAPHORES.clear()

    def _sequence(self, *probes):
        it = iter(probes)

        def fake(url, method, timeout, context=None):
            self.calls.append((method, context is not None))
            try:
                return next(it)
            except StopIteration:
                return probes[-1]
        dt._http_attempt = fake

    def test_429_is_retried_once(self):
        self._sequence(
            dt._Probe("https://h/x", status=429),   # HEAD
            dt._Probe("https://h/x", status=200),   # back-off GET retry
        )
        with mock_sleep():
            p = dt._probe_url("https://h/x")
        self.assertEqual(p.status, 200)

    def test_429_that_stays_429_is_reported(self):
        self._sequence(dt._Probe("https://h/x", status=429))
        with mock_sleep():
            p = dt._probe_url("https://h/x")
        self.assertEqual(p.status, 429)

    def test_head_403_falls_back_to_get(self):
        self._sequence(
            dt._Probe("https://h/x", status=403),
            dt._Probe("https://h/x", status=200),
        )
        with mock_sleep():
            p = dt._probe_url("https://h/x")
        self.assertEqual(p.status, 200)
        self.assertEqual(self.calls[0][0], "HEAD")
        self.assertEqual(self.calls[1][0], "GET")

    def test_transient_error_retried_once(self):
        self._sequence(
            dt._Probe("https://h/x", error=("timeout", "t")),
            dt._Probe("https://h/x", error=("timeout", "t")),
            dt._Probe("https://h/x", status=200),
        )
        with mock_sleep():
            p = dt._probe_url("https://h/x")
        self.assertEqual(p.status, 200)

    def test_insecure_mode_uses_unverified_context_upfront(self):
        self._sequence(dt._Probe("https://h/x", status=200))
        dt.LINK_INSECURE = True
        try:
            with mock_sleep():
                dt._probe_url("https://h/x")
        finally:
            dt.LINK_INSECURE = False
        self.assertTrue(self.calls[0][1])   # context passed on the first call

    def test_per_host_concurrency_is_capped(self):
        dt._LINK_PER_HOST_CONCURRENCY = 2
        dt._LINK_HOST_SEMAPHORES.clear()
        active = []
        peak = [0]
        lock = __import__("threading").Lock()

        def fake(url, method, timeout, context=None):
            with lock:
                active.append(1)
                peak[0] = max(peak[0], len(active))
            time.sleep(0.02)
            with lock:
                active.pop()
            return dt._Probe(url, status=200)
        dt._http_attempt = fake
        same = [f"https://one.example/{i}" for i in range(6)]
        list(dt._probe_many(same))
        self.assertLessEqual(peak[0], 2)

    def test_different_hosts_run_in_parallel(self):
        dt._LINK_PER_HOST_CONCURRENCY = 1
        dt._LINK_HOST_SEMAPHORES.clear()
        active = []
        peak = [0]
        lock = __import__("threading").Lock()

        def fake(url, method, timeout, context=None):
            with lock:
                active.append(1)
                peak[0] = max(peak[0], len(active))
            time.sleep(0.02)
            with lock:
                active.pop()
            return dt._Probe(url, status=200)
        dt._http_attempt = fake
        list(dt._probe_many([f"https://h{i}.example/x" for i in range(5)]))
        self.assertGreater(peak[0], 1)   # one lock per host, so no global bottleneck

    def test_on_done_callback_fires_once_per_url(self):
        dt._http_attempt = lambda *a, **k: dt._Probe(a[0], status=200)
        seen = []
        dt._probe_many([f"https://h{i}.example/x" for i in range(4)],
                       on_done=lambda n, total, probe: seen.append((n, total)))
        self.assertEqual(sorted(seen), [(1, 4), (2, 4), (3, 4), (4, 4)])


class ExternalLinkCheckTests(FixtureTestCase):
    def _page(self, body):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", body)

    def test_all_links_ok(self):
        self._page("a link:https://ok.example/1[x] and https://ok.example/2\n")
        dt._probe_url = _probe_table({"*": 200})
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)
        self.assertIn("all 2 external link(s) resolve", out)

    def test_404_fails_the_run(self):
        self._page("dead: https://dead.example/gone\n")
        dt._probe_url = _probe_table({"https://dead.example/gone": 404})
        ok, out = self.run_check(dt.check_links_external)
        self.assertFalse(ok)
        self.assertIn("BROKEN", out)
        self.assertIn("https://dead.example/gone", out)

    def test_redirect_reported_but_passes(self):
        self._page("moved: https://old.example/p\n")
        dt._probe_url = _probe_table({"https://old.example/p": dict(
            status=200, redirects=((301, "https://new.example/p"),),
            final_url="https://new.example/p")})
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)
        self.assertIn("REDIRECT", out)
        self.assertIn("https://new.example/p", out)

    def test_hits_are_grouped_broken_then_redirect_then_unreachable(self):
        self._page("a https://z-red.example/p\n"          # redirect, late alphabetically
                    "b https://a-slow.example/q\n"         # unreachable, early alphabetically
                    "c https://m-dead.example/r\n")        # broken, middle
        dt._probe_url = _probe_table({
            "https://z-red.example/p": dict(status=301, final_url="https://z-red.example/moved"),
            "https://a-slow.example/q": ("err", "timeout", "no response"),
            "https://m-dead.example/r": 404})
        ok, out = self.run_check(dt.check_links_external)
        self.assertFalse(ok)
        order = [ln.split()[0] for ln in out.splitlines()
                 if ln[:1].isalpha() and ln.split()[0] in ("BROKEN", "REDIRECT", "UNREACHABLE")]
        self.assertEqual(order, ["BROKEN", "REDIRECT", "UNREACHABLE"])

    def test_unreachable_is_shown_but_blocked_is_collapsed(self):
        self._page("slow: https://slow.example/p\nblock: https://wall.example/q\n")
        dt._probe_url = _probe_table({
            "https://slow.example/p": ("err", "timeout", "no response in 10s"),
            "https://wall.example/q": 403})
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)                          # neither fails the run
        self.assertIn("UNREACHABLE https://slow.example/p", out)   # shown line-by-line
        self.assertIn("1 unreachable", out)
        self.assertNotIn("https://wall.example/q", out)   # 403 collapsed
        self.assertIn("1 more link(s) got an unhelpful response (1 blocked)", out)
        self.assertIn("--show-unverified", out)
        self.assertIn("VPN", out)                         # the re-run-behind-a-VPN hint

    def test_show_unverified_lists_the_collapsed_ones(self):
        self._page("block: https://wall.example/q\n")
        dt._probe_url = _probe_table({"https://wall.example/q": 403})
        dt.LINK_SHOW_UNVERIFIED = True
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)
        self.assertIn("BLOCKED", out)
        self.assertIn("https://wall.example/q", out)

    def test_unreachable_shown_by_default(self):
        self._page("slow: https://slow.example/p\n")
        dt._probe_url = _probe_table({"https://slow.example/p": ("err", "timeout", "gone")})
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)
        self.assertIn("UNREACHABLE https://slow.example/p", out)
        self.assertIn("p.adoc:1", out)

    def test_clean_run_is_one_line(self):
        self._page("https://ok.example/1\n")
        dt._probe_url = _probe_table({"*": 200})
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok)
        self.assertEqual(out.strip(), "OK: all 1 external link(s) resolve.")

    def test_progress_line_appears_past_the_threshold(self):
        body = "".join(f"https://h{i}.example/p\n" for i in range(dt._LINK_PROGRESS_THRESHOLD + 2))
        self._page(body)
        dt._probe_url = _probe_table({"*": 200})
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)
        self.assertIn(f"checking {dt._LINK_PROGRESS_THRESHOLD + 2} external link(s)", out)
        self.assertRegex(out, r"checking links: \d+/")

    def test_no_progress_line_for_a_few_links(self):
        self._page("https://a.example/1\nhttps://b.example/2\nhttps://c.example/3\n")
        dt._probe_url = _probe_table({"*": 200})
        ok, out = self.run_check(dt.check_links_external)
        self.assertNotIn("checking", out)

    def test_urls_in_code_blocks_are_skipped(self):
        self._page("----\nsee https://ignored.example/x\n----\n")
        calls = []
        dt._probe_url = _probe_table({"*": 200}, calls)
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)
        self.assertIn("no external links found", out)
        self.assertEqual(calls, [])

    def test_same_url_probed_once_reported_per_site(self):
        self._page("https://dup.example/p\n")
        self.write("en/modules/ROOT/pages/q.adoc", "also https://dup.example/p\n")
        calls = []
        dt._probe_url = _probe_table({"https://dup.example/p": 404}, calls)
        ok, out = self.run_check(dt.check_links_external)
        self.assertEqual(calls, ["https://dup.example/p"])
        self.assertIn("p.adoc", out)
        self.assertIn("q.adoc", out)

    def test_page_filter_is_honoured(self):
        self._page("https://a.example/1\n")
        self.write("en/modules/ROOT/pages/other.adoc", "https://b.example/2\n")
        dt._PAGE_FILTER = {"names": {("other",)}, "dirs": set()}
        calls = []
        dt._probe_url = _probe_table({"*": 200}, calls)
        self.run_check(dt.check_links_external)
        self.assertEqual(calls, ["https://b.example/2"])

    def test_offline_lists_without_probing(self):
        self._page("https://x.example/1\nlink:https://y.example/2[k]\n")
        dt.LINK_OFFLINE = True
        calls = []
        dt._probe_url = _probe_table({"*": 200}, calls)
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok)
        self.assertEqual(calls, [])
        self.assertIn("https://x.example/1", out)
        self.assertIn("https://y.example/2", out)

    def test_total_network_failure_aborts(self):
        body = "".join(f"https://h{i}.example/p\n" for i in range(6))
        self._page(body)
        dt._probe_url = _probe_table({"*": ("err", "refused", "connection refused")})
        with self.assertRaises(SystemExit):
            self.run_check(dt.check_links_external)


class ExternalLinkCacheTests(FixtureTestCase):
    def setUp(self):
        super().setUp()
        dt.LINK_CACHE_PATH = str(self.root / ".link-cache.json")

    def test_no_cache_by_default_every_run_is_fresh(self):
        dt.LINK_CACHE_PATH = None
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", "https://c.example/p\n")
        dt._probe_url = _probe_table({"https://c.example/p": 200})
        self.run_check(dt.check_links_external)
        self.assertFalse((self.root / ".link-cache.json").exists())

        calls = []
        dt._probe_url = _probe_table({"https://c.example/p": 200}, calls)
        self.run_check(dt.check_links_external)
        self.assertEqual(calls, ["https://c.example/p"])   # re-probed

    def test_cache_when_enabled_skips_re_probing(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", "https://c.example/p\n")

        dt._probe_url = _probe_table({"https://c.example/p": 200})
        ok, _ = self.run_check(dt.check_links_external)
        self.assertTrue(ok)
        self.assertTrue(Path(dt.LINK_CACHE_PATH).is_file())

        calls = []
        dt._probe_url = _probe_table({"*": 500}, calls)
        ok, out = self.run_check(dt.check_links_external)
        self.assertTrue(ok, out)
        self.assertEqual(calls, [])

    def test_expired_entry_is_re_probed(self):
        self.antora_yml("en", "TEST")
        self.write("en/modules/ROOT/pages/p.adoc", "https://c.example/p\n")
        stale = {"https://c.example/p": {"label": "OK", "detail": "200",
                                        "finding": False,
                                        "checked_at": 0}}
        Path(dt.LINK_CACHE_PATH).write_text(json.dumps(stale), encoding="utf-8")
        calls = []
        dt._probe_url = _probe_table({"https://c.example/p": 200}, calls)
        self.run_check(dt.check_links_external)
        self.assertEqual(calls, ["https://c.example/p"])


class ExternalLinkWiringTests(unittest.TestCase):
    def test_links_family_is_registered(self):
        self.assertIn("links", dt.FAMILIES)
        self.assertEqual(dt.RULE_IDS["links-external"], "LK01")
        self.assertIn("links-external", dt.BETA_CHECKS)
        self.assertEqual(dt._check_command("links-external"), "check links")

    def test_link_args_parse_and_configure(self):
        p = dt._build_parser()
        args = p.parse_args(["check", "links", "--offline", "--timeout", "5",
                             "--allow-domain", "x.example", "--insecure",
                             "--show-unverified", "--link-cache", "/tmp/lc.json"])
        _orig = (dt.LINK_TIMEOUT, dt.LINK_OFFLINE, dt.LINK_ALLOW_DOMAINS,
                 dt.LINK_CACHE_PATH, dt.LINK_INSECURE, dt.LINK_SHOW_UNVERIFIED)
        try:
            dt._configure_links_from_args(args)
            self.assertEqual(dt.LINK_TIMEOUT, 5.0)
            self.assertTrue(dt.LINK_OFFLINE)
            self.assertEqual(dt.LINK_ALLOW_DOMAINS, {"x.example"})
            # Resolved to absolute (and any symlink, e.g. macOS's /tmp ->
            # /private/tmp, followed) so it still means the same file after
            # a --repo loop's chdir.
            self.assertEqual(dt.LINK_CACHE_PATH, str(Path("/tmp/lc.json").resolve()))
            self.assertTrue(dt.LINK_INSECURE)
            self.assertTrue(dt.LINK_SHOW_UNVERIFIED)
        finally:
            (dt.LINK_TIMEOUT, dt.LINK_OFFLINE, dt.LINK_ALLOW_DOMAINS,
             dt.LINK_CACHE_PATH, dt.LINK_INSECURE, dt.LINK_SHOW_UNVERIFIED) = _orig

    def test_no_cache_flag_means_no_caching(self):
        args = dt._build_parser().parse_args(["check", "links"])
        _orig = dt.LINK_CACHE_PATH
        try:
            dt._configure_links_from_args(args)
            self.assertIsNone(dt.LINK_CACHE_PATH)
        finally:
            dt.LINK_CACHE_PATH = _orig

    def test_help_lists_lk01(self):
        help_text = dt._build_parser().format_help()
        self.assertIn("LK01", help_text)
        self.assertIn("check links", help_text)


if __name__ == "__main__":
    unittest.main()

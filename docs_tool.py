#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK
"""
docs_tool.py -- consistency checks and EN->RU sync for Antora documentation
trees laid out as en/modules/<module>/... and ru/modules/<module>/..., or as
multi-component <lang>/<component>/modules/<module>/... trees (single-module
sites with just a ROOT module work the same way).

Run from the repo root (use "python docs_tool.py ..." on Windows). Every
check scans all discovered modules automatically.

Commands:
    ./docs_tool.py check <family> [<family> ...] [--<rule> ...] [--target NAME] [--page NAME ...]
                        [--head REV] [--base REV]
                        check terms adds  [--glossary PATH ...]
                        check refs adds  [--external-root NAME=PATH ...]
                        check links adds  [--offline] [--timeout N] [--allow-domain HOST ...]
                                          [--show-unverified] [--insecure] [--link-cache PATH]
    ./docs_tool.py show  <rule|rule-id>|all     -- one rule's rationale, or every rule with examples
    ./docs_tool.py list  [rules|targets]        -- the family/rule map, or a flat list
    ./docs_tool.py sync  <path/to/en/file.adoc> [--dry-run]
    ./docs_tool.py extract-text [--page NAME|BRANCH] [--head REV] [--base REV] [--lang LANG]

Rules are grouped into seven families, ordered by where a rule's authority
comes from: chars (Unicode/encoding), markup (AsciiDoc), refs (Antora
resolution), style (house style), terms (glossary), l10n (EN<->RU parity),
links (external URL health). Name one or more to run them; there is no
"run everything" keyword -- `links` reaches the network and is only ever
run on an explicit `check links`.

%RULES%
"docs_tool.py show <id>" explains one rule and gives runnable examples for it;
"docs_tool.py show all" prints those examples for every rule at once.

Examples:
    ./docs_tool.py check chars
    ./docs_tool.py check style --no-yo
    ./docs_tool.py check l10n --structure --page resource_groups.adoc
    ./docs_tool.py check l10n --page resource_groups.adoc
    ./docs_tool.py check chars markup --page UNCOMMITTED
    ./docs_tool.py check chars markup --page BRANCH --base master
    ./docs_tool.py check links --show-unverified
    ./docs_tool.py sync en/modules/ROOT/pages/reference/utils/analyzedb.adoc --dry-run

Heuristic checks (marked "beta" by "list") and sync can misfire on
legitimate content -- treat their output as a review list, not a hard gate.
Checks marked "advisory" use "suggest: warn" because the reported pattern can
be intentional. Checks marked "opt-in" run only when explicitly selected.
"""
import argparse
import contextlib
import difflib
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Callable, cast

try:
    import argcomplete
except ImportError:
    argcomplete = None

EN_MODULES_ROOT = Path("en/modules")
RU_MODULES_ROOT = Path("ru/modules")


def _usage_error(msg):
    """Print `msg` to stderr and exit 2 -- a usage / environment problem
    where nothing was checked. Distinct from exit 1, which means a check
    ran and found something."""
    print(msg, file=sys.stderr)
    sys.exit(2)

CYRILLIC_RE = re.compile(r'[Ѐ-ӿ]')
UNICODE_DASH_RE = re.compile(r'[‑–—]')

# Zero-width/invisible-by-definition Unicode ranges: ZWSP/ZWNJ/ZWJ/bidi marks,
# soft hyphen, the Mongolian vowel separator, bidi embedding/override/isolate
# controls, word joiner and the invisible math operators, the BOM, and the
# Unicode tag characters (U+E0000-U+E007F) -- a range with no visible glyph
# at all, known to be abused to smuggle hidden ASCII text past a casual read
# of the source (an "ASCII smuggling" trick), not just a typography quirk.
_INVISIBLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x180E, 0x180E),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x2064),
    (0x2066, 0x2069),
    (0xFEFF, 0xFEFF),
    (0xE0000, 0xE007F),
)
_INVISIBLE_RE = re.compile('[' + ''.join(
    re.escape(chr(lo)) if lo == hi else f"{re.escape(chr(lo))}-{re.escape(chr(hi))}"
    for lo, hi in _INVISIBLE_RANGES
) + ']')

# Populated from --external-root NAME=PATH (see main()). Lets
# `check refs --broken` resolve xref:/include:: targets that point at a
# separate Antora component (e.g. `xref:ADCM:ROOT:page.adoc[]`) when the
# user has that component's repo checked out locally -- otherwise such
# targets are silently treated as pointing outside anything this tool can
# see, and left unchecked. {component_name: {"en": {module: root}, "ru": {module: root}}}
EXTERNAL_COMPONENTS = {}
_LOCAL_COMPONENT_NAMES = set()
_EXTERNAL_ANALYSIS_CACHE = None

# Component/module names a reference pointed at that couldn't be resolved
# against this repo or any --external-root, filled in by _resolve_module_ref
# and reported by _report_skipped_components. Those references are left
# unchecked, so without this a run that never looked at a whole component
# is indistinguishable from one that verified it.
_SKIPPED_COMPONENTS = set()


# --------------------------------------------------------------------------
# Module discovery
# --------------------------------------------------------------------------

def _module_names(en_modules_root, ru_modules_root):
    names = set()
    for base in (en_modules_root, ru_modules_root):
        if base.is_dir():
            names.update(p.name for p in base.iterdir() if p.is_dir())
    return sorted(names)


def discover_module_names():
    """Every module directory in the active component, sorted for stable output."""
    return _module_names(EN_MODULES_ROOT, RU_MODULES_ROOT)


def _discover_component_roots(en_modules_root=None, ru_modules_root=None):
    """Return (component_name, EN modules root, RU modules root) tuples.

    A flat repo has one component rooted at <lang>/modules. A multi-component
    repo has one per <lang>/<component>/modules directory; components are
    paired by directory name across languages."""
    en_modules_root = en_modules_root or EN_MODULES_ROOT
    ru_modules_root = ru_modules_root or RU_MODULES_ROOT
    if _module_names(en_modules_root, ru_modules_root):
        return [(None, en_modules_root, ru_modules_root)]

    components = {}
    for lang, modules_root in (("en", en_modules_root), ("ru", ru_modules_root)):
        lang_root = modules_root.parent
        if not lang_root.is_dir():
            continue
        for child in sorted(lang_root.iterdir()):
            modules = child / "modules"
            if not child.is_dir() or not modules.is_dir():
                continue
            if not any(p.is_dir() for p in modules.iterdir()):
                continue
            components.setdefault(child.name, {})[lang] = modules

    result = []
    for directory_name, roots in sorted(components.items()):
        en_root = roots.get("en", en_modules_root.parent / directory_name / "modules")
        ru_root = roots.get("ru", ru_modules_root.parent / directory_name / "modules")
        name = (_parse_component_name(en_root.parent / "antora.yml")
                or _parse_component_name(ru_root.parent / "antora.yml")
                or directory_name)
        result.append((name, en_root, ru_root))
    return result


def module_roots():
    """Yield (module_name, en_root, ru_root) for the active component."""
    for name in discover_module_names():
        yield name, EN_MODULES_ROOT / name, RU_MODULES_ROOT / name


def _local_external_components(components):
    local = {}
    for name, en_modules_root, ru_modules_root in components:
        if not name:
            continue
        local[name] = {
            "en": {p.name: p for p in en_modules_root.iterdir() if p.is_dir()}
                  if en_modules_root.is_dir() else {},
            "ru": {p.name: p for p in ru_modules_root.iterdir() if p.is_dir()}
                  if ru_modules_root.is_dir() else {},
        }
    return local


@contextlib.contextmanager
def _use_component_roots(component, components):
    """Run checks with one component's roots and all repo-local components
    available to qualified-reference resolution."""
    global EN_MODULES_ROOT, RU_MODULES_ROOT, EXTERNAL_COMPONENTS, _LOCAL_COMPONENT_NAMES
    old_roots = EN_MODULES_ROOT, RU_MODULES_ROOT
    old_external = EXTERNAL_COMPONENTS
    old_local_names = _LOCAL_COMPONENT_NAMES
    _, EN_MODULES_ROOT, RU_MODULES_ROOT = component
    if len(components) > 1:
        external = dict(old_external)
        local = _local_external_components(components)
        external.update(local)
        EXTERNAL_COMPONENTS = external
        _LOCAL_COMPONENT_NAMES = set(local)
    else:
        _LOCAL_COMPONENT_NAMES = set()
    _OWN_COMPONENT_NAME_CACHE.clear()
    try:
        yield
    finally:
        EN_MODULES_ROOT, RU_MODULES_ROOT = old_roots
        EXTERNAL_COMPONENTS = old_external
        _LOCAL_COMPONENT_NAMES = old_local_names
        _OWN_COMPONENT_NAME_CACHE.clear()


def _external_lang_base(repo_root: Path, lang: str, name: str) -> Path:
    """The directory holding `modules/` for component `name` in one
    language of an external repo. Most repos are flat -- `<repo>/<lang>/
    modules` with `<lang>/antora.yml` -- but a multi-component repo (the
    Greengage landing: `<repo>/en/blog/`, `<repo>/en/doc-releases/`, ...)
    keeps one antora.yml per component directory, so when `<lang>/modules`
    doesn't exist, look for the `<lang>/*/` directory whose antora.yml
    `name:` is `name`. Falls back to the flat path (which then simply has
    no modules)."""
    flat = repo_root / lang
    if (flat / "modules").is_dir():
        return flat
    if flat.is_dir():
        for child in sorted(flat.iterdir()):
            if (child.is_dir() and (child / "modules").is_dir()
                    and _parse_component_name(child / "antora.yml") == name):
                return child
    return flat


def _repo_component_names(repo: Path):
    """Component names an external-repo directory provides: the flat
    `<lang>/antora.yml` name (first of en/ru that has one, as before) plus
    the name of every nested `<lang>/*/antora.yml` component that has a
    modules/ directory (see _external_lang_base)."""
    names = []
    for lang in ("en", "ru"):
        name = _parse_component_name(repo / lang / "antora.yml")
        if name:
            names.append(name)
            break
    for lang in ("en", "ru"):
        lang_dir = repo / lang
        if not lang_dir.is_dir():
            continue
        for child in sorted(lang_dir.iterdir()):
            if child.is_dir() and (child / "modules").is_dir():
                name = _parse_component_name(child / "antora.yml")
                if name and name not in names:
                    names.append(name)
    return names


def _load_external_components(specs):
    """Parse --external-root NAME=PATH values into
    {component_name: {"en": {module: root}, "ru": {module: root}}}, by
    running the same en/modules + ru/modules discovery this tool uses on
    its own repo against each external repo root. A typo'd or otherwise
    wrong PATH doesn't fail the run -- every reference into that component
    just falls back to "unregistered external, skip", identical to not
    passing --external-root at all -- so a warning is printed instead,
    since that silent fallback would otherwise look like a clean pass."""
    components = {}
    for spec in specs or []:
        if "=" not in spec:
            _usage_error(f"error: --external-root must be NAME=PATH, got: {spec!r}")
        name, _, path_str = spec.partition("=")
        # Resolved to absolute right away: a --repo loop chdir's between
        # repos, and a relative PATH (the common case, e.g. ../docs-adcm)
        # would otherwise end up meaning something different by the time
        # a check actually reads from it.
        repo_root = Path(path_str).resolve()
        en_root = _external_lang_base(repo_root, "en", name) / "modules"
        ru_root = _external_lang_base(repo_root, "ru", name) / "modules"
        module_names = set()
        for base in (en_root, ru_root):
            if base.is_dir():
                module_names.update(p.name for p in base.iterdir() if p.is_dir())
        if not module_names:
            if not repo_root.exists():
                reason = "path does not exist"
            elif not repo_root.is_dir():
                reason = "path is not a directory"
            else:
                reason = ("no en/modules or ru/modules found under it, nor a "
                          f"en/*/ or ru/*/ component named {name}")
            print(f"warning: --external-root {name}={path_str}: {reason} -- "
                  f"every reference into {name}: will be silently left unchecked, "
                  f"same as if --external-root had never been passed for it",
                  file=sys.stderr)
        components[name] = {
            "en": {m: en_root / m for m in module_names},
            "ru": {m: ru_root / m for m in module_names},
        }
    return components


def _auto_discover_external_root_specs(dir_arg, override_names=None):
    """Discover NAME=PATH specs from DIR's immediate Antora repo children.
    Component names come from antora.yml, never directory-name guesses.
    Non-repos, unreadable names, and the current repo are skipped.
    `override_names` contains explicitly configured components whose
    duplicate-name warnings are already resolved by the caller."""
    base = Path(dir_arg).resolve()
    if not base.is_dir():
        _usage_error(f"error: --auto-external-root {dir_arg}: not a directory")
    here = Path.cwd().resolve()
    specs = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir() or entry.resolve() == here:
            continue
        for name in _repo_component_names(entry):
            specs.append(f"{name}={entry}")
    _warn_duplicate_component_names(specs, override_names)
    return specs


def _warn_duplicate_component_names(specs, override_names=None):
    """Warn when multiple discovered paths claim one component name, naming
    every claimant and the selected path. Explicit --external-root entries
    override discovery, so names in `override_names` need no warning."""
    override_names = override_names or set()
    by_name = {}
    for spec in specs:
        name, _, path = spec.partition("=")
        by_name.setdefault(name, []).append(path)
    for name, paths in by_name.items():
        if name in override_names:
            continue
        paths = list(dict.fromkeys(paths))
        if len(paths) > 1:
            print(f"warning: --auto-external-root: component {name} is provided by "
                  f"{len(paths)} directories: {', '.join(paths)} -- using {paths[-1]}; "
                  f"pass --external-root {name}=PATH to choose another",
                  file=sys.stderr)


def _merged_external_root_specs(auto_dir, explicit_specs):
    """Auto-discovered specs (from --auto-external-root) first, explicit
    --external-root specs last. _load_external_components resolves a
    name registered more than once by letting the later spec win, so
    appending the explicit ones last means an explicit --external-root
    always overrides whatever --auto-external-root guessed for the same
    name, same as _load_external_components(["A=x", "A=y"]) already
    resolves to "y" -- no separate override logic needed here.

    Passes the explicit specs' own names through as auto-discovery's
    `override_names`, so a duplicate-name warning doesn't fire for a
    name the caller is already resolving explicitly in this same call --
    see _warn_duplicate_component_names."""
    specs = []
    if auto_dir is not None:
        override_names = {s.partition("=")[0] for s in (explicit_specs or [])}
        specs.extend(_auto_discover_external_root_specs(auto_dir, override_names))
    specs.extend(explicit_specs or [])
    return specs


# Populated from --glossary PATH (see main()). Backs `check terms`:
# {lookup_key: {"ru_display": {ru_translation, ...}, "patterns": [pattern, ...]}}
# where each `pattern` is a tuple of compiled regexes (see _compile_glossary_pattern)
# -- an entry is satisfied if the RU line matches every regex in any one
# pattern. Multiple glossary rows sharing the same EN term within one file
# (e.g. the two "session" rows, or an abbreviation given its own row alongside
# the spelled-out term like "WAL" next to "write-ahead logging") contribute
# alternative patterns/translations under one merged key. An including file's
# rows replace included rows with the same key.
GLOSSARY = {}

_GLOSSARY_STEM_TOKEN_RE = re.compile(r'^(.+)<>$')
_GLOSSARY_INCLUDE_RE = re.compile(r'^\s*#\s*glossary-include:\s*(.*?)\s*$')


def _compile_glossary_pattern(ru_pattern: str):
    """Compiles one ru_pattern field (format documented in a
    *-glossary.psv file's header) into a tuple of regexes, one per
    whitespace-separated token: a `word<>` token becomes a word-boundary
    stem-prefix match (tolerating any Russian declension/conjugation
    suffix, or none); a bare `word` token becomes a word-boundary exact
    match. All regexes in the tuple must find a hit (in any order,
    anywhere in the line) for the pattern to be satisfied."""
    regexes = []
    for token in ru_pattern.split():
        m = _GLOSSARY_STEM_TOKEN_RE.match(token)
        stem = m.group(1) if m else token
        regexes.append(re.compile(r'\b' + re.escape(stem), re.IGNORECASE))
    return tuple(regexes)


def _discover_default_glossaries():
    """Default for --glossary when it isn't passed: every *-glossary.psv
    file directly under the current directory (the repo root docs_tool.py
    is run from -- same convention EN_MODULES_ROOT/RU_MODULES_ROOT rely on).
    Lets a docs repo that carries its own glossary file run `check terms`
    without spelling out the path every time.
    Sorted for stable, reproducible output; not recursive, so a glossary
    tucked away in a subdirectory still needs to be passed explicitly."""
    return sorted(str(p) for p in Path(".").glob("*-glossary.psv"))


def _load_glossary(paths):
    """Load pipe-delimited en|ru|ru_pattern|note files into lookup entries
    containing display translations and compiled patterns. Lowercase EN text
    is the key. Rows sharing a key within one file contribute alternative
    translations and patterns because their senses cannot be distinguished
    automatically. An including file replaces included entries with its keys."""
    return _load_glossary_with_sources(paths)[0]


def _load_glossary_with_sources(paths):
    """Load glossaries and their recursive `glossary-include` dependencies.
    Include paths are resolved relative to the file containing the directive.
    Return the merged glossary and the ordered, de-duplicated source paths."""
    glossary = {}
    loaded_paths = []
    loaded = {}
    active = []

    def load(path, included_from=None):
        path = Path(path)
        path_str = str(path)
        canonical = path.resolve()
        active_paths = [item[0] for item in active]
        if canonical in active_paths:
            start = active_paths.index(canonical)
            chain = [item[1] for item in active[start:]] + [path_str]
            _usage_error("error: glossary include cycle: " + " -> ".join(chain))
        if canonical in loaded:
            return loaded[canonical]
        text = _read_text(path)
        if text is None:
            origin = (f" (included from {_format_location(*included_from)})"
                      if included_from else "")
            _usage_error(f"error: --glossary {path_str}: file not found or unreadable{origin}")

        active.append((canonical, path_str))
        lines = text.splitlines()
        merged = {}
        for lineno, line in enumerate(lines, 1):
            match = _GLOSSARY_INCLUDE_RE.match(line)
            if not match:
                continue
            include = match.group(1)
            if not include:
                _usage_error(f"error: --glossary {_format_location(path_str, lineno)}: "
                             "glossary-include needs a path")
            include_path = (path.parent / Path(include)).resolve()
            merged.update(load(include_path, (path_str, lineno)))
        active.pop()

        data_lines = [l for l in lines if l.strip() and not l.lstrip().startswith("#")]
        file_glossary = {}
        if data_lines:
            for lineno, line in enumerate(data_lines[1:], 2):  # [0] is the en|ru|ru_pattern|note header
                fields = line.split("|")
                if len(fields) != 4:
                    print(f"warning: --glossary {_format_location(path_str, lineno)}: expected 4 '|'-separated fields, "
                          f"got {len(fields)}, skipping: {line!r}", file=sys.stderr)
                    continue
                en_part, ru, ru_pattern, _note = (f.strip() for f in fields)
                if not en_part or not ru_pattern:
                    print(f"warning: --glossary {_format_location(path_str, lineno)}: skipping row with missing en/ru_pattern: {line!r}",
                          file=sys.stderr)
                    continue
                key = en_part.lower()
                entry = file_glossary.setdefault(key, {"ru_display": set(), "patterns": []})
                entry["ru_display"].add(ru)
                entry["patterns"].append(_compile_glossary_pattern(ru_pattern))
        merged.update(file_glossary)
        loaded[canonical] = merged
        loaded_paths.append(path_str)
        return merged

    for path_str in paths or []:
        glossary.update(load(path_str))
    return glossary, loaded_paths


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------

def _ide_links_enabled():
    return (os.environ.get("PYCHARM_HOSTED") == "1"
            or os.environ.get("DOCS_TOOL_IDE_LINKS") == "1")


def _format_path(path):
    if _ide_links_enabled():
        return Path(path).resolve().as_uri()
    return str(path)


def _format_location(path, lineno, col=None):
    location = f"{_format_path(path)}:{lineno}"
    return f"{location}:{col}" if col is not None else location


def _read_lines(path: Path):
    """Read a text file as a list of lines (no trailing newlines), tolerating
    encoding issues the way the shell tools (grep/perl -CSD) silently did."""
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, UnicodeError):
        return None


def _read_text(path: Path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _iter_files(root: Path, suffix: str = None):
    """Yield all files under root (recursively), optionally filtered by
    suffix (e.g. '.adoc'). Sorted for stable, reproducible output. Skips
    dotfiles/dotdirs (e.g. macOS' `.DS_Store`, a stray `.git`) -- unlike a
    shell glob, pathlib's `rglob("*")` matches a leading dot too, and
    that's never real Antora content, just editor/OS noise that would
    otherwise show up as e.g. a bogus ORPHANED image."""
    if not root.is_dir():
        return
    for p in sorted(root.rglob("*")):
        if any(part.startswith(".") for part in p.relative_to(root).parts):
            continue
        if p.is_file() and (suffix is None or p.suffix == suffix):
            yield p


# Optional --page filter, or None when not requested:
# {"names": {file-path-parts tuple, ...}, "dirs": {dir-parts tuple, ...},
#  "nav": True}  # "nav" is present only when BRANCH changed nav.adoc or a nav partial.
# "names" matches a file whose content-relative path (with its own .adoc
# stripped, see _content_relparts_stem) ENDS WITH the given parts tuple --
# from a NAME ending in .adoc, split on "/" (a bare "resource_groups.adoc"
# is just the 1-element case, matching by stem alone regardless of
# directory, same as before qualified names were supported). "dirs"
# matches every file under that content-relative directory, recursively
# (from a NAME not ending in .adoc -- see main()). Applied at per-file report
# loops. Corpus-building loops (broken-refs' resolution context, orphaned
# pages/examples/images) scan the whole site regardless, since narrowing those
# would make resolution/usage analysis wrong rather than faster. The check
# runner skips repository-global rules whenever this filter is set, except for
# nav parity when a BRANCH filter has "nav" set.
_PAGE_FILTER = None
_L10N_PAIR_ISSUES_REPORTED = set()


def _content_relpath(path: Path):
    """`path` relative to the nearest ancestor `pages/` or `partials/`
    directory, e.g. Path("reference/sql_commands/create_role.adoc") for
    .../en/modules/ROOT/pages/reference/sql_commands/create_role.adoc --
    the content-relative path a directory --page filter is matched
    against, so the same subtree is scoped the same way regardless of
    which module or language it's found under. None if `path` isn't under
    either (not expected in practice, since this is only ever called on
    files this tool itself discovered under pages/ or partials/)."""
    parts = path.parts
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] in ("pages", "partials"):
            return Path(*parts[i + 1:])
    return None


def _content_relparts_stem(path: Path):
    """_content_relpath(path), as a tuple of parts with the final segment's
    .adoc extension stripped, e.g. ("reference", "sql_commands",
    "create_role") -- what a --page/sync file NAME (also .adoc-stripped
    and split on "/") is suffix-matched against, so a qualifying directory
    prefix disambiguates a same-named file in two different directories
    instead of being silently dropped. None if `path` isn't under a
    pages/partials directory (see _content_relpath)."""
    relpath = _content_relpath(path)
    if relpath is None:
        return None
    return relpath.parts[:-1] + (relpath.stem,)


def _ends_with_parts(parts, suffix) -> bool:
    return len(suffix) <= len(parts) and parts[len(parts) - len(suffix):] == suffix


def _page_allowed(path: Path) -> bool:
    if _PAGE_FILTER is None:
        return True
    relparts_stem = _content_relparts_stem(path)
    if relparts_stem is not None and any(_ends_with_parts(relparts_stem, n) for n in _PAGE_FILTER["names"]):
        return True
    if not _PAGE_FILTER["dirs"]:
        return False
    relpath = _content_relpath(path)
    if relpath is None:
        return False
    dir_parts = relpath.parts[:-1]
    return any(dir_parts[:len(d)] == d for d in _PAGE_FILTER["dirs"])


def _git_uncommitted_adoc_stems():
    """Filename stems of every .adoc file with uncommitted changes --
    staged, unstaged, or untracked -- per `git status --porcelain`. Backs
    `--page UNCOMMITTED`, so a pre-commit hook can scope checks to just
    what's about to be committed instead of the whole site."""
    result = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
    if result.returncode != 0:
        _usage_error("error: --page UNCOMMITTED requires running inside a git repository")
    stems = set()
    for line in result.stdout.splitlines():
        path = line[3:]
        if " -> " in path:  # renames: "old -> new"
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')
        p = Path(path)
        if p.suffix == ".adoc":
            stems.add(p.stem)
    return stems


def _git_commit(revision, option):
    if not revision or revision.startswith("-"):
        _usage_error(f"error: {option} must be a git revision, got: {revision!r}")
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"],
        capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip()
        _usage_error(f"error: --page BRANCH cannot resolve {option} {revision!r}"
                     + (f": {detail}" if detail else ""))
    return result.stdout.strip()


def _git_default_base():
    result = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        capture_output=True, text=True)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    for candidate in ("main", "master", "origin/main", "origin/master"):
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            capture_output=True, text=True)
        if result.returncode == 0:
            return candidate
    _usage_error("error: --page BRANCH could not detect a base branch from "
                 "origin/HEAD, main, or master; pass --base REV")


def _antora_module_relative_parts(repo_path):
    parts = PurePosixPath(repo_path).parts
    if not parts or parts[0] not in ("en", "ru"):
        return None
    if len(parts) >= 4 and parts[1] == "modules":
        return parts[3:]
    if len(parts) >= 5 and parts[2] == "modules":
        return parts[4:]
    return None


def _branch_page_name(repo_path):
    parts = _antora_module_relative_parts(repo_path)
    if (not parts or len(parts) < 2 or parts[0] not in ("pages", "partials")
            or not parts[-1].endswith(".adoc")):
        return None
    return parts[1:-1] + (PurePosixPath(parts[-1]).stem,)


def _nav_dependency_repo_paths():
    """Repository-relative nav.adoc and included nav-partial paths."""
    paths = set()
    repo = Path.cwd().resolve()
    for _, en_modules_root, ru_modules_root in _discover_component_roots():
        for modules_root in (en_modules_root, ru_modules_root):
            if not modules_root.is_dir():
                continue
            for module in modules_root.iterdir():
                if not module.is_dir():
                    continue
                for file in _nav_files_and_partials(module):
                    try:
                        paths.add(file.resolve().relative_to(repo).as_posix())
                    except ValueError:
                        continue
    return paths


def _git_branch_page_scope(head=None, base=None):
    """Content-relative page names and whether navigation changed in base...head."""
    head = head or "HEAD"
    head_commit = _git_commit(head, "--head")
    if head_commit != _git_commit("HEAD", "HEAD"):
        _usage_error("error: --head must name the checked-out commit because checks "
                     "read pages from the working tree")
    base = base or _git_default_base()
    base_commit = _git_commit(base, "--base")
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", "-z",
         f"{base_commit}...{head_commit}", "--"],
        capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip()
        _usage_error(f"error: --page BRANCH cannot diff {base}...{head}"
                     + (f": {detail}" if detail else ""))
    paths = [path for path in result.stdout.split("\0") if path]
    names = {_branch_page_name(path) for path in paths} - {None}

    # Renames are treated as delete+add here so renaming a nav away from its
    # special filename still triggers parity for the removed navigation file.
    deleted = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=D", "--no-renames", "-z",
         f"{base_commit}...{head_commit}", "--"],
        capture_output=True, text=True)
    if deleted.returncode != 0:
        detail = deleted.stderr.strip()
        _usage_error(f"error: --page BRANCH cannot diff {base}...{head}"
                     + (f": {detail}" if detail else ""))
    nav_paths = paths + [path for path in deleted.stdout.split("\0") if path]
    nav_changed = any(
        _antora_module_relative_parts(path) == ("nav.adoc",)
        for path in nav_paths
    )
    if not nav_changed:
        nav_dependencies = _nav_dependency_repo_paths()
        nav_changed = any(path in nav_dependencies for path in nav_paths)
    return names, nav_changed


def _git_branch_image_paths(head=None, base=None):
    """Raster images added or updated in base...head, as repo-relative paths."""
    head = head or "HEAD"
    head_commit = _git_commit(head, "--head")
    if head_commit != _git_commit("HEAD", "HEAD"):
        _usage_error("error: --head must name the checked-out commit because OCR "
                     "reads images from the working tree")
    base = base or _git_default_base()
    base_commit = _git_commit(base, "--base")
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", "-z",
         f"{base_commit}...{head_commit}", "--"],
        capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip()
        _usage_error(f"error: --page BRANCH cannot diff {base}...{head}"
                     + (f": {detail}" if detail else ""))
    paths = []
    for repo_path in result.stdout.split("\0"):
        parts = _antora_module_relative_parts(repo_path)
        if (not parts or len(parts) < 2 or parts[0] != "images"
                or PurePosixPath(repo_path).suffix.lower() not in _RASTER_IMAGE_SUFFIXES):
            continue
        paths.append(Path(*PurePosixPath(repo_path).parts))
    return sorted(set(paths))


def _all_repo_image_paths():
    """Every raster image in every discovered EN/RU component and module."""
    components = _discover_component_roots()
    paths = set()
    for component in components:
        with _use_component_roots(component, components):
            for _, en_root, ru_root in module_roots():
                for root in (en_root, ru_root):
                    for path in _iter_files(root / "images"):
                        if path.suffix.lower() in _RASTER_IMAGE_SUFFIXES:
                            paths.add(path)
    return sorted(paths)


def _referenced_image_paths():
    """Raster images reachable from the active --page-selected content."""
    components = _discover_component_roots()
    paths = set()
    for component in components:
        with _use_component_roots(component, components):
            modules = list(module_roots())
            for lang, roots in (
                    ("en", {name: root for name, root, _ in modules}),
                    ("ru", {name: root for name, _, root in modules}),
            ):
                dependencies = _selected_page_dependencies(roots, lang)
                if dependencies is None:
                    continue
                for path in dependencies["images"]:
                    if path.is_file() and path.suffix.lower() in _RASTER_IMAGE_SUFFIXES:
                        paths.add(path)
    return sorted(paths)


def _git_branch_adoc_names(head=None, base=None):
    """Content-relative page names changed by commits in base...head."""
    return _git_branch_page_scope(head, base)[0]


def _validate_branch_page_options(page_args, head=None, base=None):
    if (head is not None or base is not None) and "BRANCH" not in (page_args or []):
        _usage_error("error: --head and --base require --page BRANCH")


def _empty_page_scope_message(page_args):
    branch = "BRANCH" in page_args
    uncommitted = "UNCOMMITTED" in page_args
    if branch and uncommitted:
        return "OK: no uncommitted or branch .adoc changes to check."
    if branch:
        return "OK: no branch .adoc changes to check."
    return "OK: no uncommitted .adoc changes to check."


_PAGE_SCOPE_SENTINELS = {"UNCOMMITTED", "BRANCH"}


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}GB"


def _diff_pair_header(en_file, ru_file) -> str:
    """One-line `DIFF` banner: the pair's shared path (its `en/`|`ru/` top
    segment dropped), as a grep anchor. Each diff row below carries its
    own click-to-jump `path:line` for the side it belongs to."""
    return f"DIFF  {'/'.join(Path(en_file).parts[1:])}"


_HUNK_RE = re.compile(r'^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@')


def _unified_diff_lines(en_lines, ru_lines, en_file, ru_file, n=1):
    """Unified diff of two line lists, each `-`/`+` row tagged with a
    click-to-jump `path:line` (line numbers tracked from the `@@` hunk
    headers). `-` is EN, `+` is RU. Everything before the first `@@` is
    skipped rather than prefix-matched -- a `.sql` content line can itself
    start with `--`, which would otherwise look like the `---` header."""
    out = []
    en_no = ru_no = 0
    started = False
    for line in difflib.unified_diff(en_lines, ru_lines, lineterm="", n=n):
        m = _HUNK_RE.match(line)
        if m:
            started = True
            en_no, ru_no = int(m.group(1)), int(m.group(2))
            continue
        if not started:
            continue
        if line.startswith("-"):
            out.append(f"    - {_format_location(en_file, en_no)}: {line[1:]}")
            en_no += 1
        elif line.startswith("+"):
            out.append(f"    + {_format_location(ru_file, ru_no)}: {line[1:]}")
            ru_no += 1
        else:
            out.append(f"      {line[1:] if line.startswith(' ') else line}")
            en_no += 1
            ru_no += 1
    return out


# --------------------------------------------------------------------------
# EXAMPLES checks
# --------------------------------------------------------------------------

def check_examples_no_cyrillic() -> bool:
    """Port of check_examples_no_cyrillic.sh: no Cyrillic in en/ examples
    (checked across every module). With --page, only examples referenced by
    selected content in either language are checked."""
    ok = True
    total_hits = 0
    modules = list(module_roots())
    en_dependencies = _selected_page_dependencies(
        {name: root for name, root, _ in modules}, "en")
    ru_dependencies = _selected_page_dependencies(
        {name: root for name, _, root in modules}, "ru")
    for _, en_root, ru_root in modules:
        for f in _iter_files(en_root / "examples"):
            ru_file = ru_root / "examples" / f.relative_to(en_root / "examples")
            if not _dependency_pair_selected(
                    f, (ru_file,), en_dependencies, ru_dependencies, "examples"):
                continue
            lines = _read_lines(f)
            if lines is None:
                continue
            hits = list(_first_match_hits(lines, CYRILLIC_RE))
            if hits:
                ok = False
                total_hits += len(hits)
                print(f"FILE     {_format_path(f)}")
                for i, col, l in hits:
                    print(f"  {_format_location(f, i, col)}: {l}")
    if ok:
        print("OK: no Cyrillic characters found in en/ examples.")
    else:
        print(f"\nTotal: {total_hits} line(s) with Cyrillic characters.")
    return ok


def _collect_used_examples(lang_module_roots, lang, includer_roots):
    """Resolve example$ includes in local and registered external content.
    Unqualified targets in included pages/partials use each including
    page's module context; a page also retains its own module context."""
    own_name = _own_component_name(lang)

    def collect(sources):
        used = set()
        for root, this_lang_module_roots in sources:
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_comment_lines(f)
                fallback_roots = includer_roots.get(f) or {root}
                if _is_under(f, root / "pages"):
                    fallback_roots = fallback_roots | {root}
                for lineno, line in enumerate(lines, 1):
                    if lineno in excluded:
                        continue
                    for t, _attrs in _INCLUDE_MACRO_RE.findall(line):
                        if _VERSION_PIN_RE.match(t):
                            continue
                        candidate_roots = fallback_roots
                        m_component = _COMPONENT_PREFIX_RE.match(t)
                        if m_component:
                            component = m_component.group(0)[:-1]
                            resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], this_lang_module_roots,
                                                           lang, own_name, lang_module_roots)
                            if resolved is None:
                                continue
                            candidate_roots = {resolved[0]}
                            t = resolved[1]
                        if not t.startswith("example$"):
                            continue
                        name = _strip_root_slash(t[len("example$"):])
                        for cand in candidate_roots:
                            used.add(cand / "examples" / name)
        return used

    local_sources = [(root, lang_module_roots) for root in lang_module_roots.values()]
    external_sources = []
    for comp_modules in EXTERNAL_COMPONENTS.values():
        comp_lang_module_roots = comp_modules.get(lang, {})
        external_sources.extend((root, comp_lang_module_roots) for root in comp_lang_module_roots.values())
    used = collect(local_sources)
    external = _cached_external_analysis("used-examples", lang, external_sources, collect)
    return used | external


def check_examples_orphaned() -> bool:
    """Every examples/ file must be the resolved target of an
    include::example$<path>[] in local or registered external content."""
    ok = True
    orphaned_count = 0
    _SKIPPED_COMPONENTS.clear()
    _warn_if_no_external_root()
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}
    en_includers = _build_included_content_roots(en_module_roots, "en")
    ru_includers = _build_included_content_roots(ru_module_roots, "ru")

    for lang, lang_module_roots, includers in (
            ("en", en_module_roots, en_includers),
            ("ru", ru_module_roots, ru_includers),
    ):
        used = _collect_used_examples(lang_module_roots, lang, includers)
        for root in lang_module_roots.values():
            for f in _iter_files(root / "examples"):
                if f not in used:
                    ok = False
                    orphaned_count += 1
                    print(f"ORPHANED  {_format_path(f)}  (not included in any pages/partials)")
    if ok:
        print("OK: all examples are included somewhere.")
    else:
        print(f"\nTotal: {orphaned_count} orphaned example file(s).")
    _report_skipped_components()
    return ok


_COMMENT_STRIP_RE = re.compile(r'[ \t]+--([ \t].*)?$')


def _blank_sql_comments(text: str):
    """Port of the awk `blank_comments` helper: blanks out comment-only
    lines (-- line comments and /* ... */ blocks) so translated SQL
    comments don't count as content drift, while still comparing actual
    code lines (including indentation) verbatim."""
    out = []
    in_comment = False
    for line in text.splitlines():
        trimmed = line.strip()
        if in_comment:
            out.append("")
            if "*/" in trimmed:
                in_comment = False
            continue
        if trimmed == "" or trimmed.startswith("--"):
            out.append("")
            continue
        if trimmed.startswith("/*"):
            out.append("")
            if "*/" not in trimmed:
                in_comment = True
            continue
        out.append(_COMMENT_STRIP_RE.sub("", line))
    return out


def check_examples_parity() -> bool:
    """Port of check_examples_parity.sh: en/ru examples must have the same
    files (per module); non-.sql files must match byte-for-byte, .sql files
    only need to match once comment-only lines are blanked out. With --page,
    only pairs referenced by selected content in either language are checked."""
    ok = True
    mismatch_count = 0
    modules = list(module_roots())
    en_dependencies = _selected_page_dependencies(
        {name: root for name, root, _ in modules}, "en")
    ru_dependencies = _selected_page_dependencies(
        {name: root for name, _, root in modules}, "ru")

    def skip(f: Path, base: Path):
        return "_demo_cluster" in f.relative_to(base).parts

    for _, en_root, ru_root in modules:
        en_examples = en_root / "examples"
        ru_examples = ru_root / "examples"

        for en_file in _iter_files(en_examples):
            if skip(en_file, en_examples):
                continue
            rel = en_file.relative_to(en_examples)
            ru_file = ru_examples / rel
            if not _dependency_pair_selected(
                    en_file, (ru_file,), en_dependencies, ru_dependencies, "examples"):
                continue
            if not ru_file.is_file():
                print(f"MISSING  {_format_path(en_file)}  (no ru counterpart)")
                ok = False
                mismatch_count += 1
                continue

            if en_file.suffix == ".sql":
                en_text = _read_text(en_file) or ""
                ru_text = _read_text(ru_file) or ""
                en_blanked = _blank_sql_comments(en_text)
                ru_blanked = _blank_sql_comments(ru_text)
                if en_blanked != ru_blanked:
                    print(_diff_pair_header(en_file, ru_file))
                    ok = False
                    mismatch_count += 1
                    print("\n".join(_cap_diff_lines(
                        _unified_diff_lines(en_blanked, ru_blanked, en_file, ru_file))))
                    print()
                continue

            en_bytes = en_file.read_bytes()
            ru_bytes = ru_file.read_bytes()
            if en_bytes != ru_bytes:
                print(_diff_pair_header(en_file, ru_file))
                ok = False
                mismatch_count += 1
                en_lines = (_read_text(en_file) or "").splitlines()
                ru_lines = (_read_text(ru_file) or "").splitlines()
                print("\n".join(_cap_diff_lines(
                    _unified_diff_lines(en_lines, ru_lines, en_file, ru_file))))
                print()

        for ru_file in _iter_files(ru_examples):
            if skip(ru_file, ru_examples):
                continue
            rel = ru_file.relative_to(ru_examples)
            en_file = en_examples / rel
            if not _dependency_pair_selected(
                    ru_file, (en_file,), ru_dependencies, en_dependencies, "examples"):
                continue
            if not en_file.is_file():
                print(f"MISSING  {_format_path(ru_file)}  (no en counterpart)")
                ok = False
                mismatch_count += 1

    if ok:
        print("OK: en/ru examples match.")
    else:
        print(f"\nTotal: {mismatch_count} mismatch(es).")
    return ok


# --------------------------------------------------------------------------
# IMAGES checks
# --------------------------------------------------------------------------

_IMAGE_REF_RE = re.compile(r'(image:{1,2}|injectSvg:{1,2}|inlineSVG:{1,2})([^\]\[\s]+)\[')


def _collect_used_images(lang_module_roots, lang, includer_roots):
    """Return concrete image paths referenced by image and SVG macros in
    local and registered external pages/partials. Resolve qualified targets
    through _resolve_module_ref. Unqualified targets in included content use
    each including module; pages also retain their own module because they
    can render standalone. Path resolution, rather than basename matching,
    keeps same-named images in different modules distinct."""
    own_name = _own_component_name(lang)

    def collect(sources):
        used = set()
        for root, this_lang_module_roots in sources:
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                fallback_roots = includer_roots.get(f) or {root}
                if _is_under(f, root / "pages"):
                    fallback_roots = fallback_roots | {root}
                for lineno, line in enumerate(lines, 1):
                    if lineno in excluded:
                        continue
                    for macro, t in _IMAGE_REF_RE.findall(line):
                        if t.startswith(("http://", "https://")):
                            continue
                        if macro.startswith("injectSvg") or macro.startswith("inlineSVG"):
                            used.add(root / "images" / _strip_root_slash(t))
                            continue
                        if _VERSION_PIN_RE.match(t):
                            continue  # version@component:... pin -- can't resolve, left unchecked
                        candidate_roots = list(fallback_roots)
                        m_component = _COMPONENT_PREFIX_RE.match(t)
                        if m_component:
                            component = m_component.group(0)[:-1]
                            resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], this_lang_module_roots,
                                                           lang, own_name, lang_module_roots)
                            if resolved is None:
                                continue  # external component image, not registered via --external-root
                            candidate_roots = [resolved[0]]
                            t = resolved[1]
                        t = _strip_root_slash(t)
                        for cand in candidate_roots:
                            used.add(cand / "images" / t)
        return used

    local_sources = [(root, lang_module_roots) for root in lang_module_roots.values()]
    external_sources = []
    for comp_modules in EXTERNAL_COMPONENTS.values():
        comp_lang_module_roots = comp_modules.get(lang, {})
        external_sources.extend((root, comp_lang_module_roots) for root in comp_lang_module_roots.values())
    used = collect(local_sources)
    external = _cached_external_analysis("used-images", lang, external_sources, collect)
    return used | external


def check_images_orphaned() -> bool:
    """Port of check_images_orphaned.sh, made resolution-aware (see
    _collect_used_images) instead of a basename-in-corpus-text match: every
    images/ file must be the actual target of some image:/image::/
    injectSvg:/injectSvg::/inlineSVG:/inlineSVG:: macro somewhere in that
    language across the whole site, not just its own module, since a page
    in one module can reference another module's image via a qualified
    image::<module>:path[] macro, or included content can use the including
    page's module context."""
    ok = True
    orphaned_bytes = 0
    orphaned_count = 0
    _SKIPPED_COMPONENTS.clear()
    _warn_if_no_external_root()
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}
    en_includers = _build_included_content_roots(en_module_roots, "en")
    ru_includers = _build_included_content_roots(ru_module_roots, "ru")

    for lang, lang_module_roots, includers in (
            ("en", en_module_roots, en_includers),
            ("ru", ru_module_roots, ru_includers),
    ):
        used = _collect_used_images(lang_module_roots, lang, includers)
        for root in lang_module_roots.values():
            images_root = root / "images"
            if not images_root.is_dir():
                continue
            for f in _iter_files(images_root):
                if f not in used:
                    ok = False
                    orphaned_count += 1
                    orphaned_bytes += f.stat().st_size
                    print(f"ORPHANED  {_format_path(f)}  (not referenced in any pages/partials)")
    if ok:
        print("OK: all images are referenced somewhere.")
    else:
        print(f"\nTotal: {orphaned_count} orphaned image(s), {_format_size(orphaned_bytes)}")
    _report_skipped_components()
    return ok


_RASTER_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif"}
_IMAGE_LANG_TAG_RE = re.compile(r"([_-])(en|ru)(\.[A-Za-z0-9]+)$")
_JPEG_SOF_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
}


def _raster_image_dimensions(path: Path):
    """Return (width, height) for a PNG, JPEG, or GIF, or None if its
    dimensions cannot be read. Only image headers are parsed; no imaging
    library is required."""
    try:
        with path.open("rb") as f:
            header = f.read(32)
            if (len(header) >= 24 and header.startswith(b"\x89PNG\r\n\x1a\n")
                    and header[12:16] == b"IHDR"):
                width, height = struct.unpack(">II", header[16:24])
                return (width, height) if width and height else None
            if len(header) >= 10 and header[:6] in (b"GIF87a", b"GIF89a"):
                width, height = struct.unpack("<HH", header[6:10])
                return (width, height) if width and height else None
            if not header.startswith(b"\xff\xd8"):
                return None

            f.seek(2)
            while True:
                prefix = f.read(1)
                if not prefix:
                    return None
                if prefix != b"\xff":
                    return None
                marker_byte = f.read(1)
                while marker_byte == b"\xff":
                    marker_byte = f.read(1)
                if not marker_byte:
                    return None
                marker = marker_byte[0]
                if marker in (0xD8, 0xD9, 0xDA):
                    return None
                if marker == 0x01 or 0xD0 <= marker <= 0xD7:
                    continue
                size_bytes = f.read(2)
                if len(size_bytes) != 2:
                    return None
                segment_size = struct.unpack(">H", size_bytes)[0]
                if segment_size < 2:
                    return None
                if marker in _JPEG_SOF_MARKERS:
                    payload = f.read(5)
                    if len(payload) != 5:
                        return None
                    height, width = struct.unpack(">HH", payload[1:5])
                    return (width, height) if width and height else None
                f.seek(segment_size - 2, 1)
    except (OSError, struct.error):
        return None


def _localized_image_counterpart(path: Path, lang: str) -> Path:
    """Counterpart name for a language-suffixed image, e.g. screen_en.png ->
    screen_ru.png. Untagged paths and tags for the other language are unchanged."""
    other_lang = "ru" if lang == "en" else "en"

    def replace(match):
        if match.group(2) != lang:
            return match.group(0)
        return f"{match.group(1)}{other_lang}{match.group(3)}"

    return path.with_name(_IMAGE_LANG_TAG_RE.sub(replace, path.name))


def check_images_dimension_parity() -> bool:
    """EN and RU raster images at the same module-relative path must both
    exist and have exactly the same pixel dimensions. An _en/-en filename may
    pair with its _ru/-ru counterpart. PNG, JPEG, and GIF are read directly
    from their headers; SVG and other formats are skipped. Small crop/capture
    differences can be legitimate, so findings are a beta review list.
    With --page, only images referenced by selected content in either language
    are checked."""
    ok = True
    finding_count = 0
    modules = list(module_roots())
    en_dependencies = _selected_page_dependencies(
        {name: root for name, root, _ in modules}, "en")
    ru_dependencies = _selected_page_dependencies(
        {name: root for name, _, root in modules}, "ru")
    for _, en_root, ru_root in modules:
        en_images = en_root / "images"
        ru_images = ru_root / "images"
        en_files = {
            f.relative_to(en_images): f
            for f in _iter_files(en_images)
            if f.suffix.lower() in _RASTER_IMAGE_SUFFIXES
        }
        ru_files = {
            f.relative_to(ru_images): f
            for f in _iter_files(ru_images)
            if f.suffix.lower() in _RASTER_IMAGE_SUFFIXES
        }

        used_ru = set()
        for en_rel in sorted(en_files):
            en_file = en_files[en_rel]
            ru_file = ru_images / en_rel
            ru_localized = _localized_image_counterpart(ru_file, "en")
            if not _dependency_pair_selected(
                    en_file, (ru_file, ru_localized), en_dependencies, ru_dependencies, "images"):
                continue
            ru_rel = en_rel if en_rel in ru_files else _localized_image_counterpart(en_rel, "en")
            if ru_rel not in ru_files or ru_rel in used_ru:
                print(f"MISSING  {_format_path(en_file)}  (no ru counterpart)")
                ok = False
                finding_count += 1
                continue
            used_ru.add(ru_rel)
            ru_file = ru_files[ru_rel]

            en_dimensions = _raster_image_dimensions(en_file)
            ru_dimensions = _raster_image_dimensions(ru_file)
            if en_dimensions is None or ru_dimensions is None:
                if en_dimensions is None:
                    print(f"INVALID  {_format_path(en_file)}  (cannot read raster image dimensions)")
                if ru_dimensions is None:
                    print(f"INVALID  {_format_path(ru_file)}  (cannot read raster image dimensions)")
                ok = False
                finding_count += 1
                continue
            if en_dimensions != ru_dimensions:
                print(_diff_pair_header(en_file, ru_file))
                print(f"  EN  {_format_path(en_file)}: {en_dimensions[0]}x{en_dimensions[1]}")
                print(f"  RU  {_format_path(ru_file)}: {ru_dimensions[0]}x{ru_dimensions[1]}")
                print()
                ok = False
                finding_count += 1

        for ru_rel in sorted(ru_files.keys() - used_ru):
            ru_file = ru_files[ru_rel]
            en_file = en_images / ru_rel
            en_localized = _localized_image_counterpart(en_file, "ru")
            if not _dependency_pair_selected(
                    ru_file, (en_file, en_localized), ru_dependencies, en_dependencies, "images"):
                continue
            print(f"MISSING  {_format_path(ru_file)}  (no en counterpart)")
            ok = False
            finding_count += 1

    if ok:
        print("OK: EN/RU raster image files and dimensions match.")
    else:
        print(f"\nTotal: {finding_count} image pair(s) with missing/unreadable files or different dimensions.")
    return ok


# --------------------------------------------------------------------------
# NAV checks
# --------------------------------------------------------------------------

_NAV_SVG_RE = re.compile(r'^(\*+)\s\+\+\+<svg><use xlink:href="[^"]*#([^"]+)"')
_NAV_XREF_RE = re.compile(r'^(\*+)\s+xref:([^\[]+)\[')
_NAV_LISTITEM_RE = re.compile(r'^(\*+)\s')
_NAV_INCLUDE_RE = re.compile(r'^include::(.*)$')
_INCLUDE_PARTIAL_RE = re.compile(r'include::partial\$([^\[]+\.adoc)')


def _nav_files_and_partials(root: Path):
    """Return nav.adoc and its recursively included same-module partials.

    Missing include targets remain in the result so a one-sided deletion can
    be reported by nav parity and selected by BRANCH scoping."""
    nav = root / "nav.adoc"
    if not nav.is_file():
        return []
    files = []
    seen = set()

    def collect_nav_file(file):
        if file in seen:
            return
        seen.add(file)
        files.append(file)
        text = _read_text(file) or ""
        for partial_name in _INCLUDE_PARTIAL_RE.findall(text):
            collect_nav_file(root / "partials" / partial_name)

    collect_nav_file(nav)
    return files


def _nav_skeleton(path: Path):
    """Structural skeleton of a nav file: list depth + xref/include target,
    or an <svg:...>/<text> placeholder. Numbered lines (1-based) for the
    printed diff; caller strips the number prefix for the plain equality check."""
    lines = _read_lines(path)
    if lines is None:
        return []
    out = []
    for lineno, line in enumerate(lines, 1):
        m = _NAV_SVG_RE.match(line)
        if m:
            out.append((lineno, f"{m.group(1)} <svg:{m.group(2)}>"))
            continue
        m = _NAV_XREF_RE.match(line)
        if m:
            out.append((lineno, f"{m.group(1)} xref:{m.group(2)}"))
            continue
        m = _NAV_LISTITEM_RE.match(line)
        if m:
            out.append((lineno, f"{m.group(1)} <text>"))
            continue
        m = _NAV_INCLUDE_RE.match(line)
        if m:
            out.append((lineno, f"include::{m.group(1)}"))
    return out


# Per-file ceiling on printed finding/diff lines. A pair that diverges
# past this isn't a line-by-line fix job -- open the two files and
# reconcile them -- so the tail is summarised rather than dumped.
_MAX_FINDING_LINES = 30


def _cap_diff_lines(lines):
    """`lines` as-is if short, else the first _MAX_FINDING_LINES with a
    one-line note of how many were dropped."""
    if len(lines) <= _MAX_FINDING_LINES:
        return list(lines)
    return list(lines[:_MAX_FINDING_LINES]) + [
        f"    ... and {len(lines) - _MAX_FINDING_LINES} more, not shown -- "
        f"open the two files to compare"]


def _skeleton_diff_lines(en_skel, ru_skel, en_file, ru_file, display_fn=None):
    """Like _unified_diff_lines, but diffs the skeleton *content* only
    (ignoring line numbers) so that lines shifting by a line or two --
    normal given EN/RU text length differences -- don't make every
    subsequent equal entry look like a spurious diff. Each row carries a
    click-to-jump `path:line`; `-` is EN, `+` is RU."""
    en_plain = [s for _, s in en_skel]
    ru_plain = [s for _, s in ru_skel]
    sm = difflib.SequenceMatcher(a=en_plain, b=ru_plain, autojunk=False)

    def display(file, lineno, token):
        return display_fn(file, lineno, token) if display_fn else token

    out = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        for i in range(i1, i2):
            lineno, token = en_skel[i]
            out.append(f"    - {_format_location(en_file, lineno)}: "
                       f"{display(en_file, lineno, token)}")
        for j in range(j1, j2):
            lineno, token = ru_skel[j]
            out.append(f"    + {_format_location(ru_file, lineno)}: "
                       f"{display(ru_file, lineno, token)}")
    return out


def _compare_skeleton_pair(en_file: Path, ru_file: Path, skeleton_fn, display_fn=None) -> bool:
    en_skel = skeleton_fn(en_file)
    ru_skel = skeleton_fn(ru_file)
    en_plain = [s for _, s in en_skel]
    ru_plain = [s for _, s in ru_skel]
    if en_plain == ru_plain:
        return True
    print(_diff_pair_header(en_file, ru_file))
    print("\n".join(_cap_diff_lines(
        _skeleton_diff_lines(en_skel, ru_skel, en_file, ru_file, display_fn))))
    print()
    return False


def check_nav_structure_parity() -> bool:
    """Port of check_nav_structure_parity.sh. A module only has a nav.adoc
    of its own on some multi-module Antora sites (e.g. a top-level ROOT nav
    plus a second one for a "how-to" module); modules without one are
    silently skipped. A nav or included nav partial present in only one
    language is a missing counterpart. With --page BRANCH, the runner executes
    this check when the branch changed one of those files; other page scopes
    skip it."""
    ok = True
    any_nav = False
    mismatch_count = 0
    for _, en_root, ru_root in module_roots():
        en_nav = en_root / "nav.adoc"
        ru_nav = ru_root / "nav.adoc"
        if not en_nav.is_file() and not ru_nav.is_file():
            continue
        any_nav = True
        if not en_nav.is_file() or not ru_nav.is_file():
            existing = en_nav if en_nav.is_file() else ru_nav
            missing_lang = "ru" if en_nav.is_file() else "en"
            print(f"MISSING  {_format_path(existing)}  (no {missing_lang} counterpart)")
            ok = False
            mismatch_count += 1
            continue
        if not _compare_skeleton_pair(en_nav, ru_nav, _nav_skeleton):
            ok = False
            mismatch_count += 1

        en_partials = {
            f.relative_to(en_root)
            for f in _nav_files_and_partials(en_root)
            if f != en_nav
        }
        ru_partials = {
            f.relative_to(ru_root)
            for f in _nav_files_and_partials(ru_root)
            if f != ru_nav
        }
        for rel in sorted(en_partials | ru_partials):
            en_partial = en_root / rel
            ru_partial = ru_root / rel
            if not en_partial.is_file() or not ru_partial.is_file():
                existing = en_partial if en_partial.is_file() else ru_partial
                missing_lang = "ru" if en_partial.is_file() else "en"
                print(f"MISSING  {_format_path(existing)}  (no {missing_lang} counterpart)")
                ok = False
                mismatch_count += 1
            elif not _compare_skeleton_pair(en_partial, ru_partial, _nav_skeleton):
                ok = False
                mismatch_count += 1

    if not any_nav:
        print("OK: no nav.adoc found to compare.")
    elif ok:
        print("OK: nav structure matches for en/ru.")
    else:
        print(f"\nTotal: {mismatch_count} mismatched file(s).")
    return ok


def _nav_xref_occurrences(root: Path, lang_module_roots, lang):
    """Flatten one module's nav includes and identify each xref destination."""
    occurrences = []
    own_name = _own_component_name(lang)

    def collect(file, ancestors):
        if file in ancestors or not file.is_file():
            return
        lines = _read_lines(file)
        if lines is None:
            return
        excluded = _excluded_ref_lines(file)
        attrs = _collect_doc_attrs(lines)
        for lineno, line in enumerate(lines, 1):
            if lineno in excluded:
                continue
            match = _NAV_XREF_RE.match(line)
            if match:
                raw_target = match.group(2).strip()
                target = _substitute_attrs(raw_target, attrs)
                _, _, resolved = _resolve_xref_target(
                    target, file, lang_module_roots, lang, own_name, [root])
                if resolved:
                    target_file, fragment, _, _ = resolved[0]
                    identity = ("file", str(target_file.resolve()), fragment)
                else:
                    identity = ("raw", target)
                occurrences.append((identity, raw_target, file, lineno))
            for partial_name in _INCLUDE_PARTIAL_RE.findall(line):
                collect(root / "partials" / partial_name, ancestors | {file})

    collect(root / "nav.adoc", set())
    return occurrences


def check_nav_duplicate_entries() -> bool:
    """Advisory: report an xref destination repeated within one module's
    effective navigation, including recursively included nav partials. Labels
    and list depth are ignored; fragments remain distinct. Equivalent local
    resource IDs resolve to the same page. Separate modules and languages are
    checked independently because overlapping navigation there can be deliberate.
    Review findings before removing entries: linking one page from two sections
    can be intentional. Repository-global: the CLI skips this check with --page."""
    ok = True
    duplicate_count = 0
    modules = list(module_roots())
    for lang, lang_module_roots in (
            ("en", {name: en_root for name, en_root, _ in modules}),
            ("ru", {name: ru_root for name, _, ru_root in modules})):
        for root in lang_module_roots.values():
            nav = root / "nav.adoc"
            if not nav.is_file():
                continue
            by_target = {}
            for identity, raw_target, file, lineno in _nav_xref_occurrences(
                    root, lang_module_roots, lang):
                by_target.setdefault(identity, []).append((raw_target, file, lineno))
            for entries in by_target.values():
                if len(entries) < 2:
                    continue
                ok = False
                duplicate_count += 1
                raw_target = entries[0][0]
                print(f"ADVISORY  {_format_path(nav)}  (duplicate xref target: "
                      f"{raw_target}; {len(entries)} occurrences)")
                for _, file, lineno in dict.fromkeys(entries):
                    print(f"  {_format_location(file, lineno)}")

    if ok:
        print("OK: no duplicate xref targets found in navigation files.")
    else:
        print(f"\nTotal: {duplicate_count} duplicate navigation target(s).")
        print("Advisory: repeated targets can be intentional; review before removing entries.")
    return ok


# --------------------------------------------------------------------------
# PAGES: broken references
# --------------------------------------------------------------------------

_REF_SCAN_RE = re.compile(r'(?:xref:|include::|injectSvg:{1,2}|inlineSVG:{1,2}|image:{1,2}|link:{1,2})[^\]\[\s]+\[')
# A separate candidate scan catches an xref whose required bracketed attribute
# list is missing; _REF_SCAN_RE deliberately only matches resolvable macros.
_XREF_CANDIDATE_RE = re.compile(r'(?<!\\)\bxref:([^\[\]\s]+)(\[)?')
# Both <<anchor>> and an explicitly empty <<anchor,>> ask Asciidoctor for
# automatic link text. A non-empty second field is explicit text and is not
# RF07's concern. A leading backslash makes the whole construct literal.
_SHORTHAND_XREF_RE = re.compile(r'(?<!\\)<<([^<>\n]+?)(?:,([^<>\n]*))?>>')
# Three AsciiDoc forms create an anchor, all handled here:
# 1. `[#id]`, the inline block-attribute form -- it attaches to whatever
#    touches it immediately after, with no space, wherever it appears in
#    the line: a block-attribute line by itself (`[#id]`), right after a
#    table cell marker (`a|[#id]`, the docs-adpg configure-logging.adoc
#    case), or inline mid-list-item (`* [#id]*_Text_* -- ...`, the real
#    docs-greengagedb report this was fixed for -- an anchor was missed on
#    a list item because the old regex required the WHOLE line to be just
#    `[#id]`). Verified against real Asciidoctor: a *space* right after
#    `[#id]` breaks the anchor outright (it renders as literal text and
#    logs "possible invalid reference" instead), so the `(?!\s)` here
#    isn't just tidiness -- it's the actual rule AsciiDoc itself enforces,
#    not merely how this tool reads it.
# 2. `[[id]]`/`[[id,reftext]]`, the legacy double-bracket anchor form.
# 3. `anchor:id[]`/`anchor:id[reftext]`, the inline anchor macro -- a real
#    docs-adcm case: `|anchor:adcm-db-ssl-mode[]adcm-db-ssl-mode` inside a
#    table cell, linked via `xref:adcm-db-ssl-mode[...]`. Verified against
#    real Asciidoctor: unlike `[#id]`, text immediately after the `]` is
#    normal (the real case has it), so no `(?!\s)` guard here; a leading
#    backslash (`\anchor:id[]`) escapes it into literal text instead of an
#    anchor, so `(?<!\\)` excludes that.
_ANCHOR_ID_TPL = r'\[#{0}\](?!\s)|\[\[{0}(,|\]\])|(?<!\\)\banchor:{0}\[[^\]]*\]'

# Antora injects these as page-scoped attributes pointing at each family's
# directory for the current module (https://docs.antora.org -- "family
# attributes"), since a generic Asciidoctor macro like link: isn't
# Antora-resource-ID-aware the way xref:/include::/image:: are. Only
# attachmentsdir is seen in practice in this org's repos (link:{attachmentsdir}/
# file[]), but the others are legitimate Antora attributes too.
_ANTORA_FAMILY_ATTR_RE = re.compile(r'^\{(attachmentsdir|examplesdir|imagesdir|partialsdir)\}/?(.*)$')
_ANTORA_FAMILY_DIRS = {
    "attachmentsdir": "attachments",
    "examplesdir": "examples",
    "imagesdir": "images",
    "partialsdir": "partials",
}
_INCLUDE_CONTENT_RE = re.compile(
    r'include::(?:([A-Za-z][A-Za-z0-9_-]*):)?(?:([A-Za-z][A-Za-z0-9_-]*):)?(partial|page)\$([^\[]+\.adoc)'
)
_COMPONENT_PREFIX_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_-]*:')
# Antora's version@component:module:page pin (e.g. "6.29.1.1@ADB:tutorials:
# adbc/external-db.adoc[]", a real pattern in docs-adbes linking to a specific
# past ADB release) -- the lookahead requires what follows "@" to actually
# look like a component prefix, so this can't misfire on an unrelated string
# that happens to contain "@". Deliberately never resolved even when
# --external-root registers that component: the root only ever holds
# whatever's checked out *now*, not the pinned historical version, so
# resolving against it would silently validate (or invalidate) the wrong
# content instead of just leaving it as the "external, unchecked" case this
# tool already has for any other component it can't verify.
_VERSION_PIN_RE = re.compile(r'^\d[\w.\-]*@(?=[A-Za-z][A-Za-z0-9_-]*:)')


def _strip_root_slash(t: str) -> str:
    """Antora resource-id-style targets (xref page paths, family$ include
    paths, injectSvg targets) are always relative to their module/family
    root -- a leading '/' some authors add for emphasis isn't filesystem
    syntax there. Left unstripped, `root / "pages" / t` would silently
    treat it as an absolute path and check against the OS filesystem root
    instead of the intended file (see the toast-storage.adoc glossary
    xref that surfaced this)."""
    return t.lstrip("/")

_HEADING_ID_RE = re.compile(r'^=+\s+(.*\S)\s*$')
_HEADING_INLINE_ANCHOR_RE = re.compile(r'^\[\[[\w-]+(?:,[^\]]*)?\]\]\s*')
_ID_STRIP_MARKUP_RE = re.compile(r'[`*]')
_ID_INVALID_CHARS_RE = re.compile(r'[^\w]+', re.UNICODE)
_ID_PREFIX_SEP_COMBOS = (("", "-"), ("_", "_"), ("", "_"), ("_", "-"))


def _heading_autoids(title: str):
    """Generate common Asciidoctor auto-ID variants for a heading. Multiple
    prefix/separator conventions are accepted because playbook attributes are
    unavailable here. Leading inline `[[id]]` anchors do not participate in
    auto-ID generation; single-bracket `[#id]` text remains part of the title."""
    title = _HEADING_INLINE_ANCHOR_RE.sub("", title)
    plain = _ID_STRIP_MARKUP_RE.sub("", title).lower()
    return {
        prefix + _ID_INVALID_CHARS_RE.sub(sep, plain).strip(sep)
        for prefix, sep in _ID_PREFIX_SEP_COMBOS
    }


# A whole line that is just an explicit block ID -- [#id], [#id.role...], or
# [[id]]/[[id,reftext]] -- as opposed to some other [attribute]-only line
# (_BLOCK_ATTR_LINE_RE matches both; this is the narrower subset that's
# actually an ID).
_BLOCK_ID_LINE_RE = re.compile(r'^\[#[\w-]+(?:\.[\w-]+)*\]\s*$|^\[\[[\w-]+(?:,[^\]]*)?\]\]\s*$')


def _explicit_id_suppresses_autoid(lines, idx):
    """Return whether an explicit block ID above a heading replaces its
    auto-ID, skipping intervening attribute lines. An inline `[[id]]` within
    the heading instead adds a separate anchor and does not suppress auto-ID."""
    j = idx - 1
    while j >= 0 and _BLOCK_ATTR_LINE_RE.match(lines[j]):
        if _BLOCK_ID_LINE_RE.match(lines[j]):
            return True
        j -= 1
    return False


_OWN_COMPONENT_NAME_CACHE = {}


def _own_component_name(lang):
    """The active component's antora.yml `name:` for `lang`, cached.
    A page is free to reference its own component's content fully
    qualified -- `image::ADCM:ROOT:clusters/downloads_en.png[]` written
    inside docs-adcm's own partials is a real, existing pattern, not just
    a hypothetical cross-repo one -- so every _resolve_module_ref call
    site needs this, not just the ones added for cross-repo tag usage."""
    if lang not in _OWN_COMPONENT_NAME_CACHE:
        antora_yml = (EN_MODULES_ROOT if lang == "en" else RU_MODULES_ROOT).parent / "antora.yml"
        _OWN_COMPONENT_NAME_CACHE[lang] = _parse_component_name(antora_yml)
    return _OWN_COMPONENT_NAME_CACHE[lang]


def _component_context(component, lang, lang_module_roots):
    """Return the registered component's own modules when traversal enters
    its content, so bare module-qualified references resolve locally. Keep
    the original repo identity separate for references back home. For local
    modules and unknown components, retain the current module mapping."""
    modules = EXTERNAL_COMPONENTS.get(component, {}).get(lang)
    return modules if modules is not None else lang_module_roots


def _resolve_module_ref(name, rest, lang_module_roots, lang, own_name=None, own_lang_module_roots=None):
    """Resolve a module or component prefix to (module_root, remaining_path).
    Component targets may select a module in `rest`, defaulting to ROOT.
    `own_name` and `own_lang_module_roots` resolve self-qualified references
    back to the original repo even while scanning external content. Unknown
    components return None and are recorded as skipped."""
    if name in lang_module_roots:
        return lang_module_roots[name], rest
    modules = EXTERNAL_COMPONENTS.get(name, {}).get(lang)
    if modules is None and name == own_name:
        modules = own_lang_module_roots if own_lang_module_roots is not None else lang_module_roots
    if modules is None:
        # Not a module here, not a registered --external-root, not our own
        # component name: nothing to resolve against, so the reference is
        # left unchecked rather than reported broken. Record the name --
        # a run that silently skips a whole component otherwise looks
        # exactly like one that verified it (see _report_skipped_components).
        _SKIPPED_COMPONENTS.add(name)
        return None
    if rest.startswith(":"):
        # Antora's explicit-empty-module form (`component::page`) means the
        # same thing as omitting the module segment entirely
        # (`component:page`, the `not m` branch below) -- both default to
        # ROOT -- so strip the leading ':' the same way a named module's
        # trailing ':' is stripped just below. Without this, a self- or
        # externally-qualified `component::page.adoc` xref/include/image
        # resolves with a stray leading ':' still in the path, which never
        # matches a real file and gets reported broken even though the
        # reference is fine (seen in docs-greengagedb's own
        # `xref:docs-gg::connect_with_psql.adoc[]`, self-qualified with its
        # own antora.yml component name).
        rest = rest[1:]
        return (modules["ROOT"], rest) if "ROOT" in modules else None
    m = _COMPONENT_PREFIX_RE.match(rest)
    if m:
        module = m.group(0)[:-1]
        if module in modules:
            return modules[module], rest[len(m.group(0)):]
        return None
    if "ROOT" in modules:
        return modules["ROOT"], rest
    return None


def _collect_include_partials(file: Path, root: Path, lang_module_roots=None, lang="en", depth=0, seen=None, own_name=None, own_lang_module_roots=None, only_lines=None):
    """Recursively return included content as (file, only_lines) pairs.
    `only_lines` contains the lines selected by tag/tags attributes, or None
    for the whole file; nested includes in excluded regions are not walked.
    Cycle detection keys on both file and selected lines so different tag
    selections are traversed independently.

    `lang_module_roots` follows the component currently being walked, while
    `own_name` and `own_lang_module_roots` keep the original repo context for
    references back to it. Recursion is depth-capped."""
    if seen is None:
        seen = set()
    key = (file, None if only_lines is None else frozenset(only_lines))
    if depth > 5 or key in seen:
        return []
    seen.add(key)
    result = [(file, only_lines)]
    lines = _read_lines(file)
    if lines is None:
        return result
    lang_module_roots = lang_module_roots or {}
    if own_name is None:
        own_name = _own_component_name(lang)
    if own_lang_module_roots is None:
        own_lang_module_roots = lang_module_roots
    directory = file.parent
    for lineno, line in enumerate(lines, 1):
        if only_lines is not None and lineno not in only_lines:
            continue
        for m in _INCLUDE_MACRO_RE.finditer(line):
            t, attrs_str = m.group(1), m.group(2)
            resolved = _resolve_include_target(t, directory, root, lang_module_roots, lang, own_name, with_root=True, own_lang_module_roots=own_lang_module_roots)
            if resolved is None:
                continue  # version pin, or an external component not registered via --external-root
            target_file, target_root = resolved
            if not target_file.is_file():
                continue
            target_lines = _read_lines(target_file)
            if target_lines is None:
                continue
            tags, negated, whole_file = _parse_include_attrs(attrs_str)
            child_only_lines = _tag_filtered_line_numbers(target_lines, tags, negated, whole_file)
            m_component = _COMPONENT_PREFIX_RE.match(t)
            next_lang_module_roots = _component_context(m_component.group(0)[:-1], lang, lang_module_roots) if m_component else lang_module_roots
            result.extend(_collect_include_partials(target_file, target_root, next_lang_module_roots, lang, depth + 1, seen, own_name, own_lang_module_roots, child_only_lines))
    return result


def _anchor_exists(target_file: Path, anchor_id: str, root: Path, lang_module_roots=None, lang="en", own_name=None, own_lang_module_roots=None) -> bool:
    """Search explicit anchors and heading auto-IDs in included content,
    restricted to lines selected by the include chain. Keep the target
    component's local modules separate from the original repo context.
    Explicit heading block IDs suppress their auto-IDs."""
    pattern = re.compile(_ANCHOR_ID_TPL.format(re.escape(anchor_id)))
    for f, only_lines in _collect_include_partials(target_file, root, lang_module_roots, lang, own_name=own_name, own_lang_module_roots=own_lang_module_roots):
        lines = _read_lines(f)
        if lines is None:
            continue
        for idx, line in enumerate(lines):
            if only_lines is not None and (idx + 1) not in only_lines:
                continue
            if pattern.search(line):
                return True
            m = _HEADING_ID_RE.match(line)
            if (m and not _explicit_id_suppresses_autoid(lines, idx)
                    and anchor_id in _heading_autoids(m.group(1))):
                return True
    return False


_HEADING_INLINE_ANCHOR_ID_RE = re.compile(r'^\[\[([\w-]+)(?:,[^\]]*)?\]\]\s*')
_BLOCK_ID_CAPTURE_RE = re.compile(r'^\[#([\w-]+)(?:\.[\w-]+)*\]\s*$|^\[\[([\w-]+)(?:,[^\]]*)?\]\]\s*$')


def _anchor_heading_title(target_file: Path, anchor_id: str, root: Path, lang_module_roots=None, lang="en", own_name=None, own_lang_module_roots=None):
    """The title text of the heading that owns `anchor_id` in
    `target_file` (or in anything it includes, tag= scoping honored --
    the same walk _anchor_exists does), or None when no heading owns it:
    the anchor is missing, or it sits on a non-heading block (a table,
    a paragraph, an inline `[#id]#text#` span) that has no section name
    to compare a link's text against.

    A heading owns an id when it's that heading's auto-generated one
    (see _heading_autoids) -- unless an explicit block ID above it
    replaced it (_explicit_id_suppresses_autoid) -- or when it carries
    an explicit `[#id]`/`[[id]]` block ID directly above or an inline
    `== [[id]]Title` anchor."""
    for f, only_lines in _collect_include_partials(target_file, root, lang_module_roots, lang, own_name=own_name, own_lang_module_roots=own_lang_module_roots):
        lines = _read_lines(f)
        if lines is None:
            continue
        for idx, line in enumerate(lines):
            if only_lines is not None and (idx + 1) not in only_lines:
                continue
            m = _HEADING_ID_RE.match(line)
            if not m:
                continue
            title = m.group(1)
            ids = set()
            m_inline = _HEADING_INLINE_ANCHOR_ID_RE.match(title)
            if m_inline:
                ids.add(m_inline.group(1))
                title = title[m_inline.end():]
            explicit = set()
            j = idx - 1
            while j >= 0 and _BLOCK_ATTR_LINE_RE.match(lines[j]):
                m_id = _BLOCK_ID_CAPTURE_RE.match(lines[j])
                if m_id:
                    explicit.add(m_id.group(1) or m_id.group(2))
                j -= 1
            ids |= explicit
            if not explicit:
                ids |= _heading_autoids(title)
            if anchor_id in ids:
                return title.strip()
    return None


_BLOCK_TITLE_TEXT_RE = re.compile(r'^\.([^.\s].*)\s*$')
_DOCUMENT_TITLE_RE = re.compile(r'^=\s+(.*\S)\s*$')
_DESCRIPTION_LIST_TERM_RE = re.compile(r'^(.*?)::(?:\s+.*)?$')


def _following_block_reference_text(lines, idx, only_lines):
    """Title of the block to which an anchor on lines[idx] is attached."""
    j = idx + 1
    while j < len(lines) and _BLOCK_ATTR_LINE_RE.match(lines[j]):
        j += 1
    if j >= len(lines) or (only_lines is not None and (j + 1) not in only_lines):
        return None
    m = _HEADING_ID_RE.match(lines[j])
    if m:
        return _HEADING_INLINE_ANCHOR_RE.sub("", m.group(1)).strip()
    m = _BLOCK_TITLE_TEXT_RE.match(lines[j])
    return m.group(1).strip() if m else None


def _anchor_reference_text(target_file: Path, anchor_id: str, root: Path, lang_module_roots=None, lang="en", own_name=None, own_lang_module_roots=None):
    """Return (anchor_found, automatic_reference_text) for an anchor.

    Explicit reftext takes precedence. Sections and titled blocks supply
    their titles. An anchor written inline in a description-list term uses
    that term; an anchor on the preceding line leaves an untitled term or
    paragraph with no automatic text, rendering an empty-label xref as
    [anchor]."""
    double_anchor = re.compile(r'\[\[' + re.escape(anchor_id) + r'(?:,([^\]]*))?\]\]')
    single_anchor = re.compile(r'\[#' + re.escape(anchor_id) + r'(?:\.[\w-]+)*\](?!\s)')
    inline_anchor = re.compile(r'(?<!\\)\banchor:' + re.escape(anchor_id) + r'\[([^\]]*)\]')
    found = False
    for f, only_lines in _collect_include_partials(
            target_file, root, lang_module_roots, lang, own_name=own_name,
            own_lang_module_roots=own_lang_module_roots):
        lines = _read_lines(f)
        if lines is None:
            continue
        excluded = _excluded_ref_lines(f)
        for idx, line in enumerate(lines):
            if idx + 1 in excluded or (only_lines is not None and (idx + 1) not in only_lines):
                continue

            m = double_anchor.search(line)
            if m:
                found = True
                if m.group(1) and m.group(1).strip():
                    return True, m.group(1).strip()
                if line.strip() == m.group(0):
                    text = _following_block_reference_text(lines, idx, only_lines)
                    if text:
                        return True, text
                elif not line[:m.start()].strip():
                    term = _DESCRIPTION_LIST_TERM_RE.match(line[m.end():])
                    if term and term.group(1).strip():
                        return True, term.group(1).strip()

            m = single_anchor.search(line)
            if m:
                found = True
                if line.strip() == m.group(0):
                    text = _following_block_reference_text(lines, idx, only_lines)
                    if text:
                        return True, text

            m = inline_anchor.search(line)
            if m:
                found = True
                if m.group(1).strip():
                    return True, m.group(1).strip()

            m = _HEADING_ID_RE.match(line)
            if not m:
                continue
            title = m.group(1)
            ids = set()
            m_inline = _HEADING_INLINE_ANCHOR_ID_RE.match(title)
            if m_inline:
                ids.add(m_inline.group(1))
                title = title[m_inline.end():]
            explicit = set()
            j = idx - 1
            while j >= 0 and _BLOCK_ATTR_LINE_RE.match(lines[j]):
                m_id = _BLOCK_ID_CAPTURE_RE.match(lines[j])
                if m_id:
                    explicit.add(m_id.group(1) or m_id.group(2))
                j -= 1
            ids |= explicit
            if not explicit:
                ids |= _heading_autoids(title)
            if anchor_id in ids:
                return True, title.strip()
    return found, None


def _document_reference_text(target_file: Path):
    lines = _read_lines(target_file)
    if lines is None:
        return None
    for line in lines:
        m = _DOCUMENT_TITLE_RE.match(line)
        if m:
            return m.group(1).strip()
    return None


def _xref_has_automatic_text(targets, lang, own_name, own_lang_module_roots):
    """True for usable text, False for a resolved target with none, None for
    a target that does not resolve and therefore belongs to RF01."""
    found = False
    for target_file, fragment, target_root, ref_roots in targets:
        if fragment:
            anchor_found, text = _anchor_reference_text(
                target_file, fragment, target_root, ref_roots, lang, own_name,
                own_lang_module_roots)
        else:
            anchor_found, text = True, _document_reference_text(target_file)
        found = found or anchor_found
        if text:
            return True
    return False if found else None


_CODE_DELIM_LINE_RE = re.compile(r'^(----|\.\.\.\.)\s*$')


def _excluded_ref_lines(path: Path) -> set:
    """Line numbers to skip when scanning for references: AsciiDoc line
    (`//`) and block (`////`) comments, and anything inside a ---- / ....
    literal/listing block. Tracks *which* delimiter opened the current
    block rather than a single shared on/off toggle, so a line that looks
    like the *other* delimiter but is really just literal content inside an
    already-open block -- e.g. a `----` table-separator row from `psql`
    output sitting inside a `....` literal block -- doesn't prematurely
    close tracking (only a line matching the delimiter that opened the
    block can close it, matching how Asciidoctor itself pairs delimiters by
    type)."""
    lines = _read_lines(path)
    if lines is None:
        return set()
    excluded = set()
    open_delim = None
    in_comment = False
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if re.match(r'^/{4,}\s*$', line):
            in_comment = not in_comment
            excluded.add(lineno)
            continue
        if in_comment:
            excluded.add(lineno)
            continue
        if stripped.startswith("//"):
            excluded.add(lineno)
            continue
        m = _CODE_DELIM_LINE_RE.match(line)
        if m:
            if open_delim is None:
                open_delim = m.group(1)
            elif open_delim == m.group(1):
                open_delim = None
            excluded.add(lineno)
            continue
        if open_delim is not None:
            excluded.add(lineno)
    return excluded


_DOC_ATTR_DEF_RE = re.compile(r'^:([A-Za-z0-9_-]+):\s*(.*)$')
_ATTR_REF_RE = re.compile(r'\{([A-Za-z0-9_-]+)\}')


def _collect_doc_attrs(lines):
    """Document attributes (`:name: value`) defined anywhere in the file, so
    a reference target using `{name}` (e.g. `xref:{install-link}[]`) can be
    resolved the way Asciidoctor would substitute it. Attributes are only
    collected from the file itself, not from included partials or the
    Antora playbook, so a target relying on those is left unresolved (and
    reported, same as an unknown attribute)."""
    attrs = {}
    for line in lines:
        m = _DOC_ATTR_DEF_RE.match(line)
        if m:
            attrs[m.group(1)] = m.group(2).strip()
    return attrs


def _substitute_attrs(text, attrs):
    return _ATTR_REF_RE.sub(lambda m: attrs.get(m.group(1), m.group(0)), text)


def _resolve_xref_target(t, file, lang_module_roots, lang, own_name, candidate_roots, same_page_targets=None):
    """Resolve an xref destination without reporting it.

    Returns (status, display_target, targets). Status is True for a usable
    destination, False for a missing page, and None for an unchecked or empty
    target. Each targets entry is (file, fragment, module_root,
    target_lang_module_roots). For same-page xrefs in partials,
    same_page_targets supplies the including documents that render the
    reference. Anchor existence is checked by the caller so RF01 and RF07 can
    apply their own diagnostics."""
    if _VERSION_PIN_RE.match(t):
        return None, "", []
    ref_lang_module_roots = lang_module_roots
    m_component = _COMPONENT_PREFIX_RE.match(t)
    if m_component:
        component = m_component.group(0)[:-1]
        resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], lang_module_roots, lang, own_name)
        if resolved is None:
            return None, "", []
        candidate_roots = [resolved[0]]
        t = resolved[1]
        ref_lang_module_roots = _component_context(component, lang, lang_module_roots)

    fragment = ""
    if "#" in t:
        t, fragment = t.split("#", 1)
    disp = f"{t}#{fragment}" if fragment else t

    if t.endswith(".adoc"):
        page_t = _strip_root_slash(t)
        found_root = next((cand for cand in candidate_roots if (cand / "pages" / page_t).is_file()), None)
        if found_root is None:
            return False, disp, []
        return True, disp, [(found_root / "pages" / page_t, fragment, found_root, ref_lang_module_roots)]
    if t:
        if same_page_targets and not m_component:
            return True, disp, [
                (target_file, t, target_root, target_roots)
                for target_file, target_root, target_roots in same_page_targets
            ]
        return True, disp, [
            (file, t, cand, ref_lang_module_roots) for cand in candidate_roots
        ]
    return None, disp, []


def _resolve_xref(t, file, lineno, report, lang_module_roots, lang, own_name, candidate_roots, same_page_targets=None):
    """Resolve an xref and report a missing page or anchor.

    `t` has its leading `xref:` stripped and any attributes substituted.
    Returns True when resolved, False when broken, and None when a version pin
    or unregistered external component leaves it unchecked. report=None runs
    the resolution silently so callers can try several attribute contexts."""
    status, disp, targets = _resolve_xref_target(
        t, file, lang_module_roots, lang, own_name, candidate_roots, same_page_targets)
    if status is None:
        return None
    if status is False:
        if report:
            report(file, lineno, f"xref:{disp}")
        return False
    if targets and targets[0][1]:
        if not any(_anchor_exists(target_file, fragment, target_root, ref_roots, lang, own_name, lang_module_roots)
                   for target_file, fragment, target_root, ref_roots in targets):
            if report:
                report(file, lineno, f"xref:{disp} (anchor not found)")
            return False
    return True


def _check_shorthand_xref(source, raw_target, has_explicit_text, file, lineno, report,
                          missing_text_report, lang_module_roots, lang, own_name,
                          candidate_roots, doc_attrs, attrs_contexts, same_page_targets=None):
    t = _substitute_attrs(raw_target, doc_attrs)
    context_targets = []
    if "{" in t and attrs_contexts:
        for ctx in attrs_contexts:
            candidate = _substitute_attrs(raw_target, {**ctx, **doc_attrs})
            if "{" not in candidate:
                context_targets.append(candidate)

    if missing_text_report is not None:
        if has_explicit_text:
            return
        candidates = context_targets or ([] if "{" in t else [t])
        missing_text = False
        for candidate in candidates:
            status, _disp, targets = _resolve_xref_target(
                candidate, file, lang_module_roots, lang, own_name, candidate_roots,
                same_page_targets)
            if status is not True:
                continue
            verdict = _xref_has_automatic_text(
                targets, lang, own_name, lang_module_roots)
            if verdict is True:
                return
            missing_text = missing_text or verdict is False
        if missing_text:
            missing_text_report(
                file, lineno, f"{source} (target has no automatic reference text)")
        return

    if report is None:
        return
    for candidate in context_targets:
        if _resolve_xref(candidate, file, lineno, None, lang_module_roots,
                         lang, own_name, candidate_roots, same_page_targets):
            return
    _resolve_xref(t, file, lineno, report, lang_module_roots, lang, own_name,
                  candidate_roots, same_page_targets)


def _check_refs_in_file(file: Path, root: Path, report, lang_module_roots=None, lang="en", partial_includers=None, partial_attrs_contexts=None, partial_live=None, partial_pages=None, check_macros=True, check_shorthand=False, missing_text_report=None):
    """Check references using sibling and registered external module roots.
    Unqualified xrefs, images, and family-attribute links in partials use their
    including modules; same-page xrefs use the documents that include each
    selected partial line. Nested includes retain the partial's own module
    context. Undefined partial attributes are tried against each including
    page's attribute context and pass if any context resolves. References in
    tag regions that no include selects are skipped; orphan-tag checking
    reports them instead."""
    lines = _read_lines(file)
    if lines is None:
        return
    excluded = _excluded_ref_lines(file)
    live_entry = (partial_live or {}).get(file) if _is_under(file, root / "partials") else None
    directory = file.parent
    lang_module_roots = lang_module_roots or {}
    own_name = _own_component_name(lang)
    doc_attrs = _collect_doc_attrs(lines)
    fallback_roots = (partial_includers or {}).get(file) or {root}
    attrs_contexts = (partial_attrs_contexts or {}).get(file)
    including_pages = (partial_pages or {}).get(file)

    for lineno, line in enumerate(lines, 1):
        if lineno in excluded:
            continue
        if live_entry is not None and lineno in live_entry[0] and lineno not in live_entry[1]:
            continue  # dead tag region -- no include:: renders this line (see _build_partial_live_lines)
        same_page_targets = [
            (page, page_root, page_roots)
            for page, page_root, page_roots, selected_lines in (including_pages or ())
            if selected_lines is None or lineno in selected_lines
        ] or None
        if check_shorthand:
            for m in _SHORTHAND_XREF_RE.finditer(line):
                label = m.group(2)
                _check_shorthand_xref(
                    m.group(0), m.group(1), label is not None and bool(label.strip()),
                    file, lineno, report, missing_text_report, lang_module_roots,
                    lang, own_name, list(fallback_roots), doc_attrs, attrs_contexts,
                    same_page_targets)
        if not check_macros:
            continue
        for m in _XREF_CANDIDATE_RE.finditer(line):
            if m.group(2) is None:
                target = m.group(1).rstrip(".,;!?)]")
                report(file, lineno, f"xref:{target} (missing [])")
        for m in _REF_SCAN_RE.finditer(line):
            raw_target = m.group(0)[:-1]  # strip trailing '['
            target = raw_target
            if "{" in target:
                target = _substitute_attrs(target, doc_attrs)

            if target.startswith("xref:"):
                t = target[len("xref:"):]
                if "{" in t and attrs_contexts:
                    resolved_by_a_context = False
                    for ctx in attrs_contexts:
                        candidate_t = _substitute_attrs(raw_target, {**ctx, **doc_attrs})[len("xref:"):]
                        if "{" in candidate_t:
                            continue  # this context doesn't define the missing attr(s) either
                        if _resolve_xref(candidate_t, file, lineno, None, lang_module_roots, lang, own_name, list(fallback_roots), same_page_targets):
                            resolved_by_a_context = True
                            break
                    if resolved_by_a_context:
                        continue  # resolves under a known including page's own attrs -- not broken
                _resolve_xref(t, file, lineno, report, lang_module_roots, lang, own_name, list(fallback_roots), same_page_targets)

            elif target.startswith("include::"):
                t = target[len("include::"):]
                if _VERSION_PIN_RE.match(t):
                    continue  # version@component:... pin -- can't resolve, left unchecked
                candidate_roots = [root]
                qualified = False
                m_component = _COMPONENT_PREFIX_RE.match(t)
                if m_component:
                    component = m_component.group(0)[:-1]  # strip trailing ':'
                    resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], lang_module_roots, lang, own_name)
                    if resolved is None:
                        continue  # external component/module include, not registered via --external-root
                    candidate_roots = [resolved[0]]
                    t = resolved[1]
                    qualified = True

                target_file = None
                if t.startswith("partial$"):
                    name = _strip_root_slash(t[len("partial$"):])
                    target_file = next((cand / "partials" / name for cand in candidate_roots
                                         if (cand / "partials" / name).is_file()), None)
                    if target_file is None:
                        report(file, lineno, target)
                elif t.startswith("example$"):
                    name = _strip_root_slash(t[len("example$"):])
                    target_file = next((cand / "examples" / name for cand in candidate_roots
                                         if (cand / "examples" / name).is_file()), None)
                    if target_file is None:
                        report(file, lineno, target)
                elif t.startswith("page$"):
                    name = _strip_root_slash(t[len("page$"):])
                    target_file = next((cand / "pages" / name for cand in candidate_roots
                                         if (cand / "pages" / name).is_file()), None)
                    if target_file is None:
                        report(file, lineno, target)
                elif qualified:
                    # A component/module-qualified include with no family$
                    # marker defaults to the page family, same as xref:
                    # already does above for a bare module:page.adoc.
                    name = _strip_root_slash(t)
                    target_file = next((cand / "pages" / name for cand in candidate_roots
                                         if (cand / "pages" / name).is_file()), None)
                    if target_file is None:
                        report(file, lineno, target)
                elif (directory / t).is_file():
                    target_file = directory / t
                else:
                    report(file, lineno, target)

                if target_file is not None:
                    # tag=/tags= names a region that must actually exist in
                    # the included file -- Antora silently renders nothing
                    # for a tag that isn't there (e.g. connections.adoc
                    # defining tag::allow-remote-connections1[] while a page
                    # includes tag=allow-remote-connections), so a plain
                    # file-exists check misses it.
                    attrs_end = line.find("]", m.end())
                    attrs_str = line[m.end():attrs_end] if attrs_end != -1 else ""
                    wanted_tags, _negated, _whole_file = _parse_include_attrs(attrs_str)
                    if wanted_tags:
                        target_lines = _read_lines(target_file)
                        if target_lines is not None:
                            defined_tags = {name for name, _, _ in _parse_tag_regions(target_lines)}
                            for missing in sorted(wanted_tags - defined_tags):
                                report(file, lineno, f"{target}  (tag '{missing}' not found in {_format_path(target_file)})")

            elif target.startswith("image::") or target.startswith("image:"):
                prefix = "image::" if target.startswith("image::") else "image:"
                t = target[len(prefix):]
                if t.startswith(("http://", "https://")):
                    continue  # remote image URL, not a local file to check
                if _VERSION_PIN_RE.match(t):
                    continue  # version@component:... pin -- can't resolve, left unchecked
                candidate_roots = list(fallback_roots)
                m_component = _COMPONENT_PREFIX_RE.match(t)
                if m_component:
                    component = m_component.group(0)[:-1]  # strip trailing ':'
                    resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], lang_module_roots, lang, own_name)
                    if resolved is None:
                        continue  # external component image, not registered via --external-root
                    candidate_roots = [resolved[0]]
                    t = resolved[1]
                t = _strip_root_slash(t)
                if not any((cand / "images" / t).is_file() for cand in candidate_roots):
                    report(file, lineno, target)

            elif target.startswith("injectSvg::"):
                t = _strip_root_slash(target[len("injectSvg::"):])
                if not (root / "images" / t).is_file():
                    report(file, lineno, f"injectSvg::{t}")

            elif target.startswith("injectSvg:"):
                t = _strip_root_slash(target[len("injectSvg:"):])
                if not (root / "images" / t).is_file():
                    report(file, lineno, f"injectSvg:{t}")

            elif target.startswith("inlineSVG::"):
                t = _strip_root_slash(target[len("inlineSVG::"):])
                if not (root / "images" / t).is_file():
                    report(file, lineno, f"inlineSVG::{t}")

            elif target.startswith("inlineSVG:"):
                t = _strip_root_slash(target[len("inlineSVG:"):])
                if not (root / "images" / t).is_file():
                    report(file, lineno, f"inlineSVG:{t}")

            elif target.startswith("link::") or target.startswith("link:"):
                prefix = "link::" if target.startswith("link::") else "link:"
                t = target[len(prefix):]
                if "://" in t or t.startswith(("mailto:", "#")):
                    continue  # remote URL, mailto, or same-page anchor -- not a local file
                m_attr = _ANTORA_FAMILY_ATTR_RE.match(t)
                if m_attr:
                    family_dir = _ANTORA_FAMILY_DIRS[m_attr.group(1)]
                    name = _strip_root_slash(m_attr.group(2))
                    if not any((cand / family_dir / name).is_file() for cand in fallback_roots):
                        report(file, lineno, target)
                elif "{" in t:
                    continue  # some other attribute (site/playbook-level, not visible to this tool) -- unchecked
                elif not (directory / t).is_file():
                    report(file, lineno, target)


def _external_analysis_signature(lang):
    return tuple(sorted(
        (name, tuple(sorted(comp_modules.get(lang, {}).items())))
        for name, comp_modules in EXTERNAL_COMPONENTS.items()))


def _cached_external_analysis(kind, lang, sources, build):
    """Share external-source analysis across components in one check run."""
    if _EXTERNAL_ANALYSIS_CACHE is None:
        return build(sources)
    key = kind, lang, _external_analysis_signature(lang)
    if key not in _EXTERNAL_ANALYSIS_CACHE:
        _EXTERNAL_ANALYSIS_CACHE[key] = build(sources)
    return _EXTERNAL_ANALYSIS_CACHE[key]


def _merge_analysis_maps(base, extra):
    for file, value in extra.items():
        if isinstance(value, set):
            base.setdefault(file, set()).update(value)
        else:
            base.setdefault(file, []).extend(value)
    return base


def _build_partial_includers(module_list, lang_module_roots, lang):
    """{partial_file: {module_root, ...}} for every partials/*.adoc file
    (in this language) actually pulled in via include::...partial$...[]
    somewhere in the site, including registered external components.
    Antora resolves an unqualified xref/image found *inside* a partial
    using the context of whichever page includes it -- the partial's
    content becomes part of that page's document during conversion -- not
    the partial file's own directory. So a bare `xref:foo.adoc[]` written
    in a partial that's only ever included from module A must be checked
    against module A, even though the partial physically lives under
    module B's partials/. Nested includes are the exception: they retain
    the included file's own context."""
    own_name = _own_component_name(lang)

    def collect(sources):
        includers = {}
        for module_root, this_lang_module_roots in sources:
            for f in list(_iter_files(module_root / "pages", ".adoc")) + list(_iter_files(module_root / "partials", ".adoc")):
                text = _read_text(f)
                if text is None:
                    continue
                for prefix1, prefix2, family, name in _INCLUDE_CONTENT_RE.findall(text):
                    if family != "partial":
                        continue
                    target_root = module_root
                    if prefix1:
                        resolved = _resolve_module_ref(prefix1, f"{prefix2}:" if prefix2 else "", this_lang_module_roots,
                                                       lang, own_name, lang_module_roots)
                        if resolved is None:
                            continue
                        target_root, _ = resolved
                    includers.setdefault(target_root / "partials" / _strip_root_slash(name), set()).add(module_root)
        return includers

    local_sources = [(root, lang_module_roots) for _, root in module_list]
    external_sources = []
    for comp_modules in EXTERNAL_COMPONENTS.values():
        comp_lang_module_roots = comp_modules.get(lang, {})
        external_sources.extend((root, comp_lang_module_roots) for root in comp_lang_module_roots.values())
    includers = collect(local_sources)
    external = _cached_external_analysis("partial-includers", lang, external_sources, collect)
    return _merge_analysis_maps(includers, external)


def _build_partial_including_pages(lang_module_roots, lang):
    """Map each partial to the top-level pages and tag-selected line sets that
    render it. Each entry is (page, page_root, page_lang_module_roots,
    selected_lines). A fresh traversal per page preserves distinct include
    contexts; registered external components are included as sources."""
    own_name = _own_component_name(lang)

    def collect(sources):
        contexts = {}

        def walk(file, root, current_roots, only_lines, page, page_root, page_roots, seen, depth=0):
            key = (file, root, None if only_lines is None else frozenset(only_lines))
            if depth > 8 or key in seen:
                return
            seen.add(key)
            lines = _read_lines(file)
            if lines is None:
                return
            for lineno, line in enumerate(lines, 1):
                if only_lines is not None and lineno not in only_lines:
                    continue
                for m in _INCLUDE_MACRO_RE.finditer(line):
                    target = m.group(1)
                    resolved = _resolve_include_target(
                        target, file.parent, root, current_roots, lang, own_name,
                        with_root=True, own_lang_module_roots=lang_module_roots)
                    if resolved is None:
                        continue
                    target_file, target_root = resolved
                    if not target_file.is_file():
                        continue
                    target_lines = _read_lines(target_file)
                    if target_lines is None:
                        continue
                    tags, negated, whole_file = _parse_include_attrs(m.group(2))
                    selected_lines = _tag_filtered_line_numbers(
                        target_lines, tags, negated, whole_file)
                    if _is_under(target_file, target_root / "partials"):
                        contexts.setdefault(target_file, []).append(
                            (page, page_root, page_roots, selected_lines))
                    m_component = _COMPONENT_PREFIX_RE.match(target)
                    next_roots = (_component_context(
                        m_component.group(0)[:-1], lang, current_roots)
                        if m_component else current_roots)
                    walk(target_file, target_root, next_roots, selected_lines,
                         page, page_root, page_roots, seen, depth + 1)

        for module_root, this_lang_module_roots in sources:
            for page in _iter_files(module_root / "pages", ".adoc"):
                walk(page, module_root, this_lang_module_roots, None,
                     page, module_root, this_lang_module_roots, set())
        return contexts

    local_sources = [(root, lang_module_roots) for root in lang_module_roots.values()]
    external_sources = []
    for comp_modules in EXTERNAL_COMPONENTS.values():
        comp_lang_module_roots = comp_modules.get(lang, {})
        external_sources.extend((root, comp_lang_module_roots) for root in comp_lang_module_roots.values())
    contexts = collect(local_sources)
    external = _cached_external_analysis("partial-including-pages", lang, external_sources, collect)
    return _merge_analysis_maps(contexts, external)


def _build_included_content_roots(lang_module_roots, lang):
    """Map included pages/partials to their including module roots, scanning
    this repo and registered external components. References that use the
    including page's context, such as images, resolve in these modules."""
    own_name = _own_component_name(lang)

    def collect(sources):
        includers = {}
        for root, this_lang_module_roots in sources:
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                text = _read_text(f)
                if text is None:
                    continue
                for t, _attrs in _INCLUDE_MACRO_RE.findall(text):
                    target = _resolve_include_target(t, f.parent, root, this_lang_module_roots, lang, own_name,
                                                     own_lang_module_roots=lang_module_roots)
                    if target is not None:
                        includers.setdefault(target, set()).add(root)
        return includers

    local_sources = [(root, lang_module_roots) for root in lang_module_roots.values()]
    external_sources = []
    for comp_modules in EXTERNAL_COMPONENTS.values():
        comp_lang_module_roots = comp_modules.get(lang, {})
        external_sources.extend((root, comp_lang_module_roots) for root in comp_lang_module_roots.values())
    includers = collect(local_sources)
    external = _cached_external_analysis("included-content-roots", lang, external_sources, collect)
    return _merge_analysis_maps(includers, external)


def _is_under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _propagate_attrs_to_partials(file, root, lang_module_roots, lang, own_name, attrs, contexts, seen,
                                 depth=0, own_lang_module_roots=None):
    """One top-level page's own traversal for _build_partial_attrs_
    contexts -- `seen` is local to that single page's call (a fresh set
    passed in by the caller for each top-level page), not shared across
    different pages, so two different pages that both reach the same
    partial each still get their own distinct attrs recorded for it,
    instead of the second page's traversal being skipped as "already
    seen". Depth-capped the same way _collect_include_partials is, to
    guard against an accidental include cycle."""
    if depth > 8 or file in seen:
        return
    seen.add(file)
    text = _read_text(file)
    if text is None:
        return
    directory = file.parent
    if own_lang_module_roots is None:
        own_lang_module_roots = lang_module_roots
    for m in _INCLUDE_MACRO_RE.finditer(text):
        t = m.group(1)
        resolved = _resolve_include_target(
            t, directory, root, lang_module_roots, lang, own_name, with_root=True,
            own_lang_module_roots=own_lang_module_roots)
        if resolved is None:
            continue
        target_file, target_root = resolved
        if not target_file.is_file():
            continue
        target_lines = _read_lines(target_file)
        if target_lines is None:
            continue
        if _is_under(target_file, target_root / "partials"):
            contexts.setdefault(target_file, []).append(attrs)
        child_attrs = {**attrs, **_collect_doc_attrs(target_lines)}
        m_component = _COMPONENT_PREFIX_RE.match(t)
        next_roots = (_component_context(m_component.group(0)[:-1], lang, lang_module_roots)
                      if m_component else lang_module_roots)
        _propagate_attrs_to_partials(target_file, target_root, next_roots, lang, own_name,
                                     child_attrs, contexts, seen, depth + 1, own_lang_module_roots)


def _build_partial_attrs_contexts(module_list, lang_module_roots, lang):
    """Map each partial to the document-attribute contexts of pages that
    include it, directly or transitively. The same partial may see different
    values on different pages. Reference checking tries these contexts only
    for attributes not defined in the partial itself. The built-in docname
    comes from the top-level page, including when traversal enters a
    registered external component."""
    own_name = _own_component_name(lang)

    def collect(sources):
        contexts = {}
        for module_root, this_lang_module_roots in sources:
            for f in _iter_files(module_root / "pages", ".adoc"):
                lines = _read_lines(f)
                if lines is None:
                    continue
                attrs = {"docname": f.stem, **_collect_doc_attrs(lines)}
                _propagate_attrs_to_partials(
                    f, module_root, this_lang_module_roots, lang, own_name, attrs, contexts, set(),
                    own_lang_module_roots=lang_module_roots)
        return contexts

    local_sources = [(root, lang_module_roots) for _, root in module_list]
    external_sources = []
    for comp_modules in EXTERNAL_COMPONENTS.values():
        comp_lang_module_roots = comp_modules.get(lang, {})
        external_sources.extend((root, comp_lang_module_roots) for root in comp_lang_module_roots.values())
    contexts = collect(local_sources)
    external = _cached_external_analysis("partial-attrs-contexts", lang, external_sources, collect)
    return _merge_analysis_maps(contexts, external)


def _report_skipped_components():
    """Name the components whose references this run left unchecked. The
    counterpart to the --external-root warning in _load_external_components:
    that catches a *wrong* path, this catches an *omitted* one -- the more
    common case, since nobody passes a flag they've forgotten they need.
    Not a finding (nothing is known to be broken), so it doesn't fail the
    run -- but silence here means an unverified component reads exactly
    like a verified one."""
    skipped = sorted(_SKIPPED_COMPONENTS)
    if not skipped:
        return
    print(f"\nnote: {len(skipped)} referenced component(s) left unchecked -- "
          f"{', '.join(skipped)}", file=sys.stderr)
    print("      pass --external-root NAME=PATH for each one you have "
          "checked out locally", file=sys.stderr)


_EXTERNAL_ROOT_WARNING_SHOWN = False


def _warn_if_no_external_root():
    """A generic heads-up, printed once per invocation before the first
    --external-root-aware check's findings, for the blind spot
    _report_skipped_components can't cover: that one only ever names a
    component this repo's own content actually referenced. The orphaned
    family has no such signal to go on -- nothing in this repo's source says
    "ADCM consumes this partial" when the include:: that says so lives
    entirely in ADCM's own file, never read without --external-root
    registering it (see _collect_tag_usage). Broken-refs has the opposite
    risk: a reference into an unregistered component is silently left
    unverified rather than reported broken, so a real break there reads
    exactly like a clean pass. Fires only when nothing at all was registered
    -- with at least one --external-root, _report_skipped_components'
    specific, evidence-based note at the end is the more useful signal. Not a
    finding, so it doesn't fail the run."""
    global _EXTERNAL_ROOT_WARNING_SHOWN
    if set(EXTERNAL_COMPONENTS) - _LOCAL_COMPONENT_NAMES or _EXTERNAL_ROOT_WARNING_SHOWN:
        return
    print("note: no --external-root registered -- findings below may be wrong "
          "if another product's repo references this one; pass --external-root "
          "NAME=PATH for each one you have checked out locally", file=sys.stderr)
    _EXTERNAL_ROOT_WARNING_SHOWN = True


def _run_reference_scan(report=None, missing_text_report=None):
    """Scan references with site-wide resolution and page-scoped reporting."""
    _SKIPPED_COMPONENTS.clear()
    _warn_if_no_external_root()
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}
    en_module_list = [(name, en_root) for name, en_root, _ in modules]
    ru_module_list = [(name, ru_root) for name, _, ru_root in modules]
    en_includers = _build_partial_includers(en_module_list, en_module_roots, "en")
    ru_includers = _build_partial_includers(ru_module_list, ru_module_roots, "ru")
    en_attrs_contexts = _build_partial_attrs_contexts(en_module_list, en_module_roots, "en")
    ru_attrs_contexts = _build_partial_attrs_contexts(ru_module_list, ru_module_roots, "ru")
    en_live = _build_partial_live_lines(en_module_roots, "en")
    ru_live = _build_partial_live_lines(ru_module_roots, "ru")
    en_pages = _build_partial_including_pages(en_module_roots, "en")
    ru_pages = _build_partial_including_pages(ru_module_roots, "ru")

    for _, en_root, ru_root in modules:
        for lang, root, lang_module_roots, includers, attrs_contexts, partial_live, partial_pages in (
                ("en", en_root, en_module_roots, en_includers, en_attrs_contexts, en_live, en_pages),
                ("ru", ru_root, ru_module_roots, ru_includers, ru_attrs_contexts, ru_live, ru_pages),
        ):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                _check_refs_in_file(
                    f, root, report, lang_module_roots, lang, includers,
                    attrs_contexts, partial_live, partial_pages, check_macros=report is not None,
                    check_shorthand=True, missing_text_report=missing_text_report)


def check_pages_broken_refs() -> bool:
    """Every xref:, <<...>>, include::, image:, and link: target resolves.
    Resolution context remains site-wide; --page limits which source files
    produce findings. Version pins and unregistered external components are
    left unchecked and named in the closing note."""
    ok = True
    broken_count = 0

    def report(file, lineno, msg):
        nonlocal ok, broken_count
        if not _page_allowed(file):
            return
        ok = False
        broken_count += 1
        print(f"BROKEN   {_format_location(file, lineno)}  {msg}")

    _run_reference_scan(report=report)
    if ok:
        print("OK: no broken xref/include/image references found.")
    else:
        print(f"\nTotal: {broken_count} broken reference(s).")
    _report_skipped_components()
    return ok


def check_pages_missing_xref_text() -> bool:
    """No automatic-label <<anchor>> or <<anchor,>> resolves to a target
    without reference text. Section and titled-block targets supply their
    titles; [[anchor,reftext]] supplies an explicit label. A description-list
    term also supplies its text when written on the same line as its anchor
    ([[anchor]]term::). An anchor on the preceding line of an untitled
    description-list term or paragraph leaves neither, so Asciidoctor renders
    [anchor] instead. Fix the link (<<anchor,label>>) or the target
    ([[anchor,label]]). Missing targets belong to RF01 and are not duplicated
    here. Comments and literal blocks are skipped; --page limits findings."""
    ok = True
    finding_count = 0

    def report(file, lineno, msg):
        nonlocal ok, finding_count
        if not _page_allowed(file):
            return
        ok = False
        finding_count += 1
        print(f"BROKEN   {_format_location(file, lineno)}  {msg}")

    _run_reference_scan(missing_text_report=report)
    if ok:
        print("OK: all automatic-label shorthand xrefs have reference text.")
    else:
        print(f"\nTotal: {finding_count} shorthand xref(s) without automatic reference text.")
    _report_skipped_components()
    return ok


# --------------------------------------------------------------------------
# TAGS: orphaned tagged regions
# --------------------------------------------------------------------------

# Deliberately not anchored to a comment prefix (//, --, #, ...) -- tag/end
# markers are always written inside whatever that file's comment syntax is
# (adoc pages/partials use //, .sql examples use --), and the marker itself
# is the same regardless of which one wraps it.
_TAG_START_RE = re.compile(r'\btag::([\w][\w.-]*)\[\]')
_TAG_END_RE = re.compile(r'\bend::([\w][\w.-]*)\[\]')


def _parse_tag_regions(lines):
    """Returns [(name, start_lineno, end_lineno), ...] for every balanced
    tag::NAME[]/end::NAME[] region in `lines`. Matched by name (not simple
    stack order) so a region opened while another is still open -- e.g. a
    tag nested inside a wider one, like connect.adoc's part-02 wrapping
    part-03 -- still pairs with the right end:: marker even if regions
    close out of nesting order."""
    open_stack = []
    regions = []
    for lineno, line in enumerate(lines, 1):
        m = _TAG_START_RE.search(line)
        if m:
            open_stack.append((m.group(1), lineno))
            continue
        m = _TAG_END_RE.search(line)
        if m:
            name = m.group(1)
            for i in range(len(open_stack) - 1, -1, -1):
                if open_stack[i][0] == name:
                    _, start = open_stack.pop(i)
                    regions.append((name, start, lineno))
                    break
    return regions


def _unquote_attr(value: str) -> str:
    """An attribute value with one pair of surrounding quotes removed --
    Asciidoctor accepts `tag="name"` and `tag='name'` the same as
    `tag=name`, and the quotes are not part of the tag name."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _parse_include_attrs(attrs_str):
    """Returns (tags_used, negated_tags, whole_file) parsed from an
    include::...[...] attribute list. tag=/tags= may name one or more tags
    (tags= separates them with ';', Asciidoctor style); a leading '!'
    negates a tag (an explicit exclusion, tracked separately since it
    overrides mere nesting -- see check_tags_orphaned) and a bare '*'/'**'
    wildcard means every (non-negated) tag in the file is pulled in. An
    include with no tag/tags attribute at all (the common case, e.g. `[]`
    or `[leveloffset=+1]`) pulls in the whole file -- and therefore every
    tag it contains -- same as a wildcard would. Values may be quoted
    (`tag="x"`, `tags="a;b"`; see _unquote_attr), and a leading '!' negates
    for `tag=` too (`tag=!x`), not just `tags=`."""
    tags = set()
    negated = set()
    whole_file = True

    def add(tok):
        nonlocal whole_file
        tok = tok.strip()
        if not tok:
            return
        if tok.startswith("!"):
            negated.add(tok[1:])
        elif tok in ("*", "**"):
            whole_file = True
        else:
            tags.add(tok)

    for part in attrs_str.split(","):
        part = part.strip()
        if part.startswith("tags="):
            whole_file = False
            for tok in _unquote_attr(part[len("tags="):]).split(";"):
                add(tok)
        elif part.startswith("tag="):
            whole_file = False
            add(_unquote_attr(part[len("tag="):]))
    return tags, negated, whole_file


def _excluded_comment_lines(path: Path) -> set:
    """Line numbers to skip as AsciiDoc comments: '//' line comments and
    '////' block comments. Unlike _excluded_ref_lines, this deliberately
    does NOT exclude ---- / .... listing/source blocks -- an
    include::...[tag=...] macro living inside one (the standard way to pull
    in an example snippet so it renders as code) is still processed by
    Asciidoctor and must count as real usage, not be skipped the way a
    broken-refs scan skips illustrative text inside a listing block."""
    lines = _read_lines(path)
    if lines is None:
        return set()
    excluded = set()
    in_comment = False
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if re.match(r'^/{4,}\s*$', line):
            in_comment = not in_comment
            excluded.add(lineno)
            continue
        if in_comment:
            excluded.add(lineno)
            continue
        if stripped.startswith("//"):
            excluded.add(lineno)
    return excluded


def _resolve_include_target(t, directory, root, lang_module_roots, lang, own_name=None, with_root=False, own_lang_module_roots=None):
    """Resolve an include target to a file. Qualified targets use component
    and module roots; family$ selects pages, partials, or examples. Qualified
    targets without a family default to pages, while plain paths are relative
    to the including file. Unknown components and version pins return None.
    `with_root` also returns the resolved module root for nested includes;
    home-component arguments are forwarded to _resolve_module_ref."""
    candidate_root = root
    qualified = False
    if _VERSION_PIN_RE.match(t):
        return None  # version@component:... pin -- can't resolve, left unchecked
    m_component = _COMPONENT_PREFIX_RE.match(t)
    if m_component:
        component = m_component.group(0)[:-1]
        resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], lang_module_roots, lang, own_name, own_lang_module_roots)
        if resolved is None:
            return None
        candidate_root, t = resolved
        qualified = True

    if t.startswith("partial$"):
        target_file = candidate_root / "partials" / _strip_root_slash(t[len("partial$"):])
    elif t.startswith("example$"):
        target_file = candidate_root / "examples" / _strip_root_slash(t[len("example$"):])
    elif t.startswith("page$"):
        target_file = candidate_root / "pages" / _strip_root_slash(t[len("page$"):])
    elif qualified:
        target_file = candidate_root / "pages" / _strip_root_slash(t)
    else:
        target_file = directory / t
    return (target_file, candidate_root) if with_root else target_file


_INCLUDE_MACRO_RE = re.compile(r'include::([^\[\s]+)\[([^\]]*)\]')


def _selected_page_dependencies(lang_module_roots, lang):
    """Examples and images reachable from --page-selected content, or None
    when no page filter is active. Includes are followed recursively with
    their tag filters, including documents' attributes, and component contexts
    intact. A reference in either language later selects both sides of the
    corresponding EN/RU pair."""
    if _PAGE_FILTER is None:
        return None
    dependencies = {"examples": set(), "images": set()}
    own_name = _own_component_name(lang)
    own_lang_module_roots = lang_module_roots
    includer_roots = _build_included_content_roots(lang_module_roots, lang)
    module_list = [(name, root) for name, root in lang_module_roots.items()]
    attrs_contexts = _build_partial_attrs_contexts(module_list, lang_module_roots, lang)
    seen = set()
    unresolved = set()

    def substitute(target, file, lineno, current_attrs):
        resolved = _substitute_attrs(target, current_attrs)
        if _ATTR_REF_RE.search(resolved):
            unresolved.add((file, lineno, target))
            return None
        return resolved

    def walk(file, root, current_roots, only_lines, fallback_roots, current_attrs, depth=0):
        key = (file, root, None if only_lines is None else frozenset(only_lines),
               frozenset(fallback_roots), tuple(sorted(current_roots)),
               frozenset(current_attrs.items()))
        if depth > 25 or key in seen:
            return
        seen.add(key)
        lines = _read_lines(file)
        if lines is None:
            return
        comment_excluded = _excluded_comment_lines(file)
        ref_excluded = _excluded_ref_lines(file)
        for lineno, line in enumerate(lines, 1):
            if only_lines is not None and lineno not in only_lines:
                continue
            if lineno not in ref_excluded:
                for macro, raw_target in _IMAGE_REF_RE.findall(line):
                    target = substitute(raw_target, file, lineno, current_attrs)
                    if target is None or target.startswith(("http://", "https://")):
                        continue
                    if macro.startswith(("injectSvg", "inlineSVG")):
                        dependencies["images"].add(root / "images" / _strip_root_slash(target))
                        continue
                    if _VERSION_PIN_RE.match(target):
                        continue
                    candidate_roots = fallback_roots
                    m_component = _COMPONENT_PREFIX_RE.match(target)
                    if m_component:
                        component = m_component.group(0)[:-1]
                        resolved = _resolve_module_ref(
                            component, target[len(m_component.group(0)):], current_roots,
                            lang, own_name, own_lang_module_roots)
                        if resolved is None:
                            continue
                        candidate_roots = {resolved[0]}
                        target = resolved[1]
                    for candidate in candidate_roots:
                        dependencies["images"].add(candidate / "images" / _strip_root_slash(target))
            if lineno in comment_excluded:
                continue
            for match in _INCLUDE_MACRO_RE.finditer(line):
                raw_target, attrs = match.group(1), match.group(2)
                target = substitute(raw_target, file, lineno, current_attrs)
                if target is None:
                    continue
                if not _COMPONENT_PREFIX_RE.match(target) and target.startswith("example$"):
                    name = _strip_root_slash(target[len("example$"):])
                    for candidate in fallback_roots:
                        dependencies["examples"].add(candidate / "examples" / name)
                    continue
                resolved = _resolve_include_target(
                    target, file.parent, root, current_roots, lang, own_name,
                    with_root=True, own_lang_module_roots=own_lang_module_roots)
                if resolved is None:
                    continue
                target_file, target_root = resolved
                if _is_under(target_file, target_root / "examples"):
                    dependencies["examples"].add(target_file)
                    continue
                if target_file.suffix != ".adoc" or not target_file.is_file():
                    continue
                target_lines = _read_lines(target_file)
                if target_lines is None:
                    continue
                tags, negated, whole_file = _parse_include_attrs(attrs)
                child_lines = _tag_filtered_line_numbers(target_lines, tags, negated, whole_file)
                child_attrs = {**current_attrs, **_collect_doc_attrs(target_lines)}
                m_component = _COMPONENT_PREFIX_RE.match(target)
                next_roots = (_component_context(
                    m_component.group(0)[:-1], lang, current_roots)
                    if m_component else current_roots)
                walk(target_file, target_root, next_roots, child_lines, {root}, child_attrs, depth + 1)

    for root in lang_module_roots.values():
        sources = list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc"))
        for file in sources:
            if not _page_allowed(file):
                continue
            lines = _read_lines(file)
            if lines is None:
                continue
            own_attrs = _collect_doc_attrs(lines)
            fallback_roots = includer_roots.get(file) or {root}
            contexts = attrs_contexts.get(file) if _is_under(file, root / "partials") else None
            if _is_under(file, root / "pages"):
                fallback_roots = fallback_roots | {root}
            if contexts:
                for context in contexts:
                    walk(file, root, lang_module_roots, None, fallback_roots,
                         {**context, **own_attrs})
            else:
                walk(file, root, lang_module_roots, None, fallback_roots,
                     {"docname": file.stem, **own_attrs})
    for file, lineno, target in sorted(unresolved):
        print(f"UNRESOLVED  {_format_location(file, lineno)}  {target} "
              "(unknown attribute; dependency left unchecked)", file=sys.stderr)
    return dependencies


def _dependency_pair_selected(file, counterparts, own_dependencies, other_dependencies, kind):
    if own_dependencies is None:
        return True
    return file in own_dependencies[kind] or any(
        counterpart in other_dependencies[kind] for counterpart in counterparts)


def _collect_tag_usage(lang_module_roots, lang):
    """Map include targets to per-call-site (tags, negated, whole_file)
    events. Call sites stay separate because one include may select a nested
    tag that another excludes. Pages, partials, and nav.adoc are sources.

    Registered external components are scanned too. Each source uses its own
    component's module context, with the original repo context retained for
    qualified references back to it."""
    own_name = _own_component_name(lang)

    def collect(sources):
        events = {}
        for root, this_lang_module_roots in sources:
            nav = root / "nav.adoc"
            nav_files = [nav] if nav.is_file() else []
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")) + nav_files:
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_comment_lines(f)
                directory = f.parent
                for lineno, line in enumerate(lines, 1):
                    if lineno in excluded:
                        continue
                    for t, attrs in _INCLUDE_MACRO_RE.findall(line):
                        target_file = _resolve_include_target(t, directory, root, this_lang_module_roots, lang, own_name, own_lang_module_roots=lang_module_roots)
                        if target_file is None:
                            continue  # external component's content, not registered via --external-root
                        tags, negated, whole_file = _parse_include_attrs(attrs)
                        events.setdefault(target_file, []).append((tags, negated, whole_file))
        return events

    local_sources = [(root, lang_module_roots) for root in lang_module_roots.values()]
    external_sources = []
    for comp_modules in EXTERNAL_COMPONENTS.values():
        comp_lang_module_roots = comp_modules.get(lang, {})
        external_sources.extend((root, comp_lang_module_roots) for root in comp_lang_module_roots.values())
    events = collect(local_sources)
    external = _cached_external_analysis("tag-usage", lang, external_sources, collect)
    return _merge_analysis_maps(events, external)


def _build_partial_live_lines(lang_module_roots, lang):
    """Map included partials to (tagged_region_lines, included_lines).
    Broken-reference checking skips only tagged lines that no include selects;
    orphan-tag checking reports those regions separately. Partials with no
    known includer and lines outside tag regions remain fully checked to
    preserve latent-bug detection."""
    events = _collect_tag_usage(lang_module_roots, lang)
    live = {}
    for f, evs in events.items():
        lines = _read_lines(f)
        if lines is None:
            continue
        regions = _parse_tag_regions(lines)
        if not regions:
            continue
        pulled = set()
        for tags, negated, whole_file in evs:
            nums = _tag_filtered_line_numbers(lines, tags, negated, whole_file)
            if nums is None:   # a whole-file pull renders everything
                pulled = None
                break
            pulled |= nums
        if pulled is None:
            continue           # fully live -- no entry needed
        region_lines = set()
        for name, start, end in regions:
            region_lines |= set(range(start, end + 1))
        live[f] = (region_lines, pulled)
    return live


def check_tags_orphaned() -> bool:
    """Report tag regions never selected directly, through a used parent,
    or by a whole-file/wildcard include. Usage includes registered external
    components. Tag-less partials are covered by check_partials_orphaned.
    Repository-global: the CLI skips it with SKIP when --page is set."""
    ok = True
    orphaned_count = 0
    _SKIPPED_COMPONENTS.clear()
    _warn_if_no_external_root()
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}

    for lang, lang_module_roots in (("en", en_module_roots), ("ru", ru_module_roots)):
        tag_events = _collect_tag_usage(lang_module_roots, lang)

        for root in lang_module_roots.values():
            for d in ("examples", "pages", "partials"):
                for f in _iter_files(root / d):
                    if d != "examples" and f.suffix != ".adoc":
                        continue
                    if not _page_allowed(f):
                        continue
                    events = tag_events.get(f, [])
                    lines = _read_lines(f)
                    if lines is None:
                        continue
                    regions = _parse_tag_regions(lines)
                    if not regions:
                        continue
                    for name, start, end in regions:
                        # Judged per include call site (`events`), not by
                        # merging tags/negations across every call site
                        # into one blanket per-file verdict: the same
                        # nested tag can be rendered plainly by one include
                        # and separately excluded by another, and either
                        # one alone is enough to make it "used" (see
                        # _collect_tag_usage).
                        used = False
                        for tags, negated, whole_file in events:
                            if name in tags:
                                used = True
                                break
                            if name in negated:
                                continue  # excluded in this call site -- check the others
                            if whole_file:
                                used = True
                                break
                            # A parent region covers this one by nesting only if
                            # this call site's tags= actually requested that
                            # parent (a nested tag pulled in and then cut back
                            # out via !this in the *same* call site never
                            # renders, but that's already handled by the
                            # `name in negated` check above).
                            if any(oname != name and ostart <= start and end <= oend and oname in tags
                                   for oname, ostart, oend in regions):
                                used = True
                                break
                        if used:
                            continue
                        ok = False
                        orphaned_count += 1
                        print(f"ORPHANED  {_format_location(f, start)}  tag::{name}[]  (never pulled in via tag=/tags=)")

    if ok:
        print("OK: all tagged regions are included somewhere.")
    else:
        print(f"\nTotal: {orphaned_count} orphaned tag(s).")
    _report_skipped_components()
    return ok


def check_partials_orphaned() -> bool:
    """Report tag-less partials never included as whole files. Resolution
    supports qualified, relative-path, and external-component includes.
    Tagged partials are left to check_tags_orphaned."""
    ok = True
    orphaned_count = 0
    _SKIPPED_COMPONENTS.clear()
    _warn_if_no_external_root()
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}

    for lang, lang_module_roots in (("en", en_module_roots), ("ru", ru_module_roots)):
        tag_events = _collect_tag_usage(lang_module_roots, lang)

        for root in lang_module_roots.values():
            for f in _iter_files(root / "partials"):
                if f.suffix != ".adoc":
                    continue
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                if _parse_tag_regions(lines):
                    continue  # has tags of its own -- check_tags_orphaned judges it
                events = tag_events.get(f, [])
                if any(whole_file for _, _, whole_file in events):
                    continue
                ok = False
                orphaned_count += 1
                print(f"ORPHANED  {_format_path(f)}  (whole-file partial, never pulled in via include::...[])")

    if ok:
        print("OK: all whole-file partials are included somewhere.")
    else:
        print(f"\nTotal: {orphaned_count} orphaned partial(s).")
    _report_skipped_components()
    return ok


# --------------------------------------------------------------------------
# PAGES: line parity
# --------------------------------------------------------------------------

def check_pages_line_parity() -> bool:
    """Port of check_pages_line_parity.sh (matches `wc -l` semantics: counts
    newline characters, not logical/visual lines)."""
    ok = True
    mismatch_count = 0
    for _, en_root, ru_root in module_roots():
        for subdir in ("pages", "partials"):
            for en_file in _iter_files(en_root / subdir, ".adoc"):
                if not _page_allowed(en_file):
                    continue
                rel = en_file.relative_to(en_root)
                ru_file = ru_root / rel
                if not ru_file.is_file():
                    print(f"MISSING  {_format_path(en_file)}  (no ru counterpart)")
                    ok = False
                    mismatch_count += 1
                    continue
                en_n = (_read_text(en_file) or "").count("\n")
                ru_n = (_read_text(ru_file) or "").count("\n")
                if en_n != ru_n:
                    print(f"DIFF     {_format_path(en_file)}  ({en_n} lines)")
                    print(f"         {_format_path(ru_file)}  ({ru_n} lines)")
                    ok = False
                    mismatch_count += 1

            for ru_file in _iter_files(ru_root / subdir, ".adoc"):
                if not _page_allowed(ru_file):
                    continue
                rel = ru_file.relative_to(ru_root)
                if not (en_root / rel).is_file():
                    print(f"MISSING  {_format_path(ru_file)}  (no en counterpart)")
                    ok = False
                    mismatch_count += 1

    if ok:
        print("OK: all compared en/ru pages have matching line counts.")
    else:
        print(f"\nTotal: {mismatch_count} mismatch(es).")
    return ok


# --------------------------------------------------------------------------
# PAGES: no Cyrillic / no unicode dashes
# --------------------------------------------------------------------------

def _first_match_hits(lines, pattern):
    """Yield (lineno, col, line) for the first match of `pattern` on each
    line that has one; col is a 1-based character offset, so a hit can be
    reported as a conventional, editor/terminal-clickable `file:line:col`
    reference instead of leaving a human to scan the whole line by eye for
    which character actually matched (the original complaint this fixes:
    a long line with one Cyrillic letter buried in it gave no way to jump
    straight to it)."""
    for i, l in enumerate(lines, 1):
        m = pattern.search(l)
        if m:
            yield i, m.start() + 1, l


def check_pages_no_cyrillic() -> bool:
    """Port of check_pages_no_cyrillic.sh (en/ only, all modules)."""
    ok = True
    total_hits = 0
    for _, en_root, _ in module_roots():
        for f in list(_iter_files(en_root / "pages", ".adoc")) + list(_iter_files(en_root / "partials", ".adoc")):
            if not _page_allowed(f):
                continue
            lines = _read_lines(f)
            if lines is None:
                continue
            hits = list(_first_match_hits(lines, CYRILLIC_RE))
            if hits:
                ok = False
                total_hits += len(hits)
                print(f"FILE     {_format_path(f)}")
                for i, col, l in hits:
                    print(f"  {_format_location(f, i, col)}: {l}")
    if ok:
        print("OK: no Cyrillic characters found in en/ pages.")
    else:
        print(f"\nTotal: {total_hits} line(s) with Cyrillic characters.")
    return ok


def _invisible_char_label(ch: str) -> str:
    """Human-readable label for an invisible character: its Unicode name if
    it has one, alongside the codepoint -- some tag characters format as
    nothing printable of their own, so the codepoint is sometimes all
    there is to go on."""
    try:
        name = unicodedata.name(ch)
    except ValueError:
        name = "UNKNOWN"
    return f"U+{ord(ch):04X} {name}"


def _mark_invisible_chars(line: str) -> str:
    """Render a line with every invisible character swapped for a visible
    marker -- printed verbatim, a hit would be indistinguishable from a
    clean line, which would defeat the point of the check."""
    return _INVISIBLE_RE.sub(lambda m: f"⟦U+{ord(m.group(0)):04X}⟧", line)


def check_pages_no_invisible_chars() -> bool:
    """flags zero-width
    and other invisible/formatting Unicode characters -- ZWSP, ZWNJ, ZWJ,
    word joiner, BOM, bidi control marks, and Unicode tag characters -- in
    en/ru pages/partials (see _INVISIBLE_RANGES for the full list and why).
    These render as nothing, so unlike the Cyrillic/dash checks, hits are
    reported with the character swapped for a visible marker rather than
    printed as-is."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = list(_first_match_hits(lines, _INVISIBLE_RE))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, col, l in hits:
                        labels = ", ".join(sorted({_invisible_char_label(ch) for ch in _INVISIBLE_RE.findall(l)}))
                        print(f"  {_format_location(f, i, col)}: {labels}")
                        print(f"    {_mark_invisible_chars(l)}")
    if ok:
        print("OK: no invisible/zero-width characters found in pages.")
    else:
        print(f"\nTotal: {total_hits} line(s) with invisible characters.")
    return ok


_TRAILING_WHITESPACE_RE = re.compile(r'[ \t]+$')


def _check_no_trailing_whitespace(files, target: str) -> bool:
    ok = True
    total_hits = 0
    for f in files:
        lines = _read_lines(f)
        if lines is None:
            continue
        hits = list(_first_match_hits(lines, _TRAILING_WHITESPACE_RE))
        if hits:
            ok = False
            total_hits += len(hits)
            for i, col, l in hits:
                if not l.strip(" \t"):
                    print(f"{_format_location(f, i, col)}: whitespace-only line")
                    continue
                trailing = l[col - 1:]
                counts = []
                for char, label in ((" ", "space"), ("\t", "tab")):
                    count = trailing.count(char)
                    if count:
                        counts.append(f"{count} {label}{'' if count == 1 else 's'}")
                print(f"{_format_location(f, i, col)}: trailing whitespace: {', '.join(counts)}")
    if ok:
        print(f"OK: no trailing spaces or tabs found in {target}.")
    else:
        print(f"\nTotal: {total_hits} line(s) with trailing whitespace.")
    return ok


def check_pages_no_trailing_whitespace() -> bool:
    """Flags trailing ASCII spaces and tabs in en/ru pages/partials,
    including whitespace-only lines. Comments and literal blocks are scanned
    too because this is source hygiene, not rendered-prose validation. An
    AsciiDoc hard break written as space-plus (` +`) is clean; ordinary
    trailing spaces have no hard-break exemption. --page is honored."""
    files = []
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if _page_allowed(f):
                    files.append(f)
    return _check_no_trailing_whitespace(files, "pages")


def check_examples_no_trailing_whitespace() -> bool:
    """Same trailing-space/tab rule over every examples/ file type in en/ru,
    including comments and verbatim content. With --page, only example pairs
    referenced by selected content in either language are checked."""
    files = []
    modules = list(module_roots())
    en_dependencies = _selected_page_dependencies(
        {name: root for name, root, _ in modules}, "en")
    ru_dependencies = _selected_page_dependencies(
        {name: root for name, _, root in modules}, "ru")
    for _, en_root, ru_root in modules:
        for _, root, other_root, own_dependencies, other_dependencies in (
                ("en", en_root, ru_root, en_dependencies, ru_dependencies),
                ("ru", ru_root, en_root, ru_dependencies, en_dependencies),
        ):
            examples = root / "examples"
            for file in _iter_files(examples):
                counterpart = other_root / "examples" / file.relative_to(examples)
                if _dependency_pair_selected(
                        file, (counterpart,), own_dependencies, other_dependencies, "examples"):
                    files.append(file)
    return _check_no_trailing_whitespace(files, "examples")


_UNICODE_DASH_DETAILS = {
    "‑": ("non-breaking hyphen", "-"),
    "–": ("en dash", "--"),
    "—": ("em dash", "--"),
}


def _unicode_dash_context(line, start):
    left = start
    right = start + 1
    while left > 0 and (line[left - 1].isalnum() or line[left - 1] in "_-‑–—"):
        left -= 1
    while right < len(line) and (line[right].isalnum() or line[right] in "_-‑–—"):
        right += 1
    return line[left:right]


def check_pages_no_unicode_dashes() -> bool:
    """Flag non-breaking hyphens and en/em dashes in en/ru pages/partials.
    House style uses ASCII '-' for hyphens and '--' for dashes. Every
    occurrence is reported with its Unicode name, codepoint, local context,
    and replacement."""
    ok = True
    total_hits = 0
    total_lines = 0
    total_files = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = [(i, m.start(), l, m.group())
                        for i, l in enumerate(lines, 1)
                        for m in UNICODE_DASH_RE.finditer(l)]
                if hits:
                    ok = False
                    total_hits += len(hits)
                    total_lines += len({i for i, _, _, _ in hits})
                    total_files += 1
                    print(f"FILE     {_format_path(f)}")
                    for i, start, l, char in hits:
                        name, replacement = _UNICODE_DASH_DETAILS[char]
                        context = _unicode_dash_context(l, start)
                        fixed = UNICODE_DASH_RE.sub(
                            lambda m: _UNICODE_DASH_DETAILS[m.group()][1], context)
                        exception = (" unless preventing a line break is intentional"
                                     if char == "‑" else "")
                        print(f"  {_format_location(f, i, start + 1)}: {name} (U+{ord(char):04X}) "
                              f"in `{context}`; use `{fixed}`{exception}")
    if ok:
        print("OK: no non-breaking hyphen (‑), en dash (–) or em dash (—) characters found in pages.")
    else:
        print(f"\nTotal: {total_hits} occurrence{'' if total_hits == 1 else 's'} "
              f"on {total_lines} line{'' if total_lines == 1 else 's'} "
              f"in {total_files} file{'' if total_files == 1 else 's'}.")
        print("House style: use ASCII `-` for hyphens and `--` for dashes.")
    return ok


_YO_RE = re.compile(r'[ёЁ]')


def check_pages_no_yo() -> bool:
    """flags the
    letter ё/Ё in ru/ pages/partials -- house style spells it out as е
    instead, standard practice for most Russian technical writing (and
    already the convention this doc set's own content follows). The
    `:page-author:` attribute is exempt: a real person's name can
    legitimately contain ё (e.g. "Фёдоров"), and that's not something to
    rewrite."""
    ok = True
    total_hits = 0
    for _, _, ru_root in module_roots():
        for f in list(_iter_files(ru_root / "pages", ".adoc")) + list(_iter_files(ru_root / "partials", ".adoc")):
            if not _page_allowed(f):
                continue
            lines = _read_lines(f)
            if lines is None:
                continue
            hits = [(i, col, l) for i, col, l in _first_match_hits(lines, _YO_RE)
                    if not l.startswith(":page-author:")]
            if hits:
                ok = False
                total_hits += len(hits)
                print(f"FILE     {_format_path(f)}")
                for i, col, l in hits:
                    print(f"  {_format_location(f, i, col)}: {l}")
    if ok:
        print("OK: no ё/Ё characters found in ru/ pages.")
    else:
        print(f"\nTotal: {total_hits} line(s) with ё/Ё characters.")
    return ok


_PASSTHROUGH_RE = re.compile(r'\+\+.*?\+\+')


def _count_delimiter_backticks(line: str) -> int:
    """Backtick count after stripping `++...++` passthrough spans. AsciiDoc
    has no double-backtick span the way Markdown does, so the only way to
    put a literal backtick inside a monospace span is a passthrough like
    `` `++`++` `` -- the backtick inside `++...++` is literal content, not
    a delimiter, and left in would make a correctly paired line look
    unbalanced."""
    return _PASSTHROUGH_RE.sub('', line).count('`')


def check_pages_stray_backticks() -> bool:
    """flags lines in
    en/ru pages/partials with an odd number of backticks -- almost always a
    missing or stray ` around an inline monospace span (e.g. a trailing `
    left dangling after an xref, or a closing ` dropped from `code`). Lines
    inside comments/listing blocks are skipped (see _excluded_ref_lines)."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                hits = [(i, l) for i, l in enumerate(lines, 1)
                        if i not in excluded and _count_delimiter_backticks(l) % 2 == 1]
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, l in hits:
                        print(f"  {_format_location(f, i)}: {l.strip()}")
    if ok:
        print("OK: no stray/unbalanced backticks found in pages.")
    else:
        print(f"\nTotal: {total_hits} line(s) with an odd number of backticks.")
    return ok


# Allow one unquoted comma for the `text^,opts=nofollow` separator. Additional
# unprotected commas become attribute separators and corrupt link text/options.
# Commas inside quotes or passthrough spans are literal; backslash escaping
# does not protect them. New-tab behavior is checked separately.
_LINK_TEXT_COMMA_RE = re.compile(r'https?://[^\s\[]*\[([^\]]*)\]')
_QUOTED_ATTR_VALUE_RE = re.compile(r'"[^"]*"|\'[^\']*\'')


def _unprotected_comma_count(bracket: str) -> int:
    """Commas in a link's [...] content that AsciiDoc's attribute-list
    parser would actually treat as separators -- i.e. with any `"..."`/
    `'...'` quoted span and any `++...++` passthrough span blanked out
    first, since a comma inside either is literal content, not a
    separator (see _LINK_TEXT_COMMA_RE for how this was verified)."""
    masked = _QUOTED_ATTR_VALUE_RE.sub('', bracket)
    masked = _PASSTHROUGH_RE.sub('', masked)
    return masked.count(',')


def check_pages_link_text_comma() -> bool:
    """flags a bare
    `https?://...[...]` link whose bracket holds 2+ commas outside any
    quoted/passthrough-protected span -- see _LINK_TEXT_COMMA_RE and
    _unprotected_comma_count for why that's always broken, never a style
    choice. Lines inside comments/listing blocks are skipped (see
    _excluded_ref_lines). v1 scope is bare URL links only, matching the
    exact reported bug shape; `xref:`/`link:` macros can break the same
    way but aren't covered yet."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                hits = []
                for i, l in enumerate(lines, 1):
                    if i in excluded:
                        continue
                    for m in _LINK_TEXT_COMMA_RE.finditer(l):
                        if _unprotected_comma_count(m.group(1)) >= 2:
                            hits.append((i, l.strip()))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, l in hits:
                        print(f"  {_format_location(f, i)}: {l}")
    if ok:
        print("OK: no comma-corrupted link text found in pages.")
    else:
        print(f"\nTotal: {total_hits} link(s) with a comma-corrupted bracket.")
    return ok


_BLOCK_DELIM_LINE_RE = re.compile(
    r'^(?:[aehlmsd]\|)?(-{4,}|-{2}|\.{4,}|={4,}|\*{4,}|_{4,}|\+{4,}|\|={3,}|/{4,})\s*$'
)


def _delimiter_kind(text: str) -> str:
    """Human label for a delimiter line's block kind, for reporting only --
    not used for matching/pairing."""
    ch = text[0]
    if ch == '-':
        return "open block (--)" if len(text) == 2 else "listing block (----)"
    return {
        '.': "literal block (....)",
        '=': "example block (====)",
        '*': "sidebar block (****)",
        '_': "quote block (____)",
        '+': "passthrough block (++++)",
        '|': "table (|===)",
        '/': "comment block (////)",
    }.get(ch, "block")


_OPAQUE_DELIM_CHARS = frozenset('-.  /'.replace(' ', ''))  # listing, literal, comment


def _resolve_include_for_flatten(target, directory, root, lang_module_roots, lang, own_name):
    """Like _resolve_include_target, but also returns the module root that
    the resolved file's *own* unqualified include::partial$/page$/example$
    targets should resolve against -- its own module, not necessarily the
    including file's -- since a component/module-qualified include can
    cross into a different module (or, via --external-root, a different
    repo entirely) whose further nested includes must resolve there, not
    back where the chain started. A plain, unqualified target stays within
    the current module's `root`. Returns (None, None) if `target` can't be
    resolved (an unregistered external component, same left-unchecked
    policy as everywhere else) or doesn't exist on disk."""
    if _VERSION_PIN_RE.match(target):
        return None, None
    t = target
    candidate_root = root
    qualified = False
    m_component = _COMPONENT_PREFIX_RE.match(t)
    if m_component:
        component = m_component.group(0)[:-1]
        resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], lang_module_roots, lang, own_name)
        if resolved is None:
            return None, None
        candidate_root, t = resolved
        qualified = True
    if t.startswith("partial$"):
        f = candidate_root / "partials" / _strip_root_slash(t[len("partial$"):])
    elif t.startswith("page$"):
        f = candidate_root / "pages" / _strip_root_slash(t[len("page$"):])
    elif t.startswith("example$"):
        f = candidate_root / "examples" / _strip_root_slash(t[len("example$"):])
    elif qualified:
        f = candidate_root / "pages" / _strip_root_slash(t)
    else:
        f = directory / t
        candidate_root = root
    if not f.is_file():
        return None, None
    return f, candidate_root


def _tag_filtered_line_numbers(lines, tags, negated, whole_file):
    """Which 1-based line numbers of `lines` an include::...[tag=/tags=...]
    call actually pulls in, mirroring Asciidoctor's own selection rules (see
    _parse_include_attrs): with no filter (or a `*`/`**` wildcard) every
    line is included except any explicitly negated region; with specific
    tags requested, only lines inside those regions are included, and a
    negated region removes itself even if nested inside a requested one.
    Returns None (not a set) for the plain, no-filter case as a cheap
    "everything, don't bother building a set" sentinel."""
    if whole_file and not negated:
        return None
    regions = _parse_tag_regions(lines)
    if whole_file:
        included = set(range(1, len(lines) + 1))
        for name, start, end in regions:
            if name in negated:
                included -= set(range(start, end + 1))
        return included
    included = set()
    for name, start, end in regions:
        if name in tags:
            included |= set(range(start, end + 1))
    for name, start, end in regions:
        if name in negated:
            included -= set(range(start, end + 1))
    return included


def _flatten_delimiter_lines(file, root, lang_module_roots, lang, own_name, active_path, visited, depth=0, only_lines=None):
    """Yield (file, line, text) with includes spliced in recursively and tag
    filters applied, preserving source locations. `active_path` prevents
    cycles without suppressing repeated includes elsewhere; `visited` records
    reached files so unreached partials can be checked separately. Commented
    includes are a known limitation: this flattener may treat them as live."""
    if depth > 25 or file in active_path:
        return
    lines = _read_lines(file)
    if lines is None:
        return
    visited.add(file)
    active_path = active_path + [file]
    directory = file.parent
    for lineno, line in enumerate(lines, 1):
        if only_lines is not None and lineno not in only_lines:
            continue
        stripped = line.strip()
        m = _INCLUDE_MACRO_RE.match(stripped) if stripped.startswith("include::") else None
        if not m:
            yield file, lineno, line
            continue
        target, attrs_str = m.group(1), m.group(2)
        resolved, target_root = _resolve_include_for_flatten(target, directory, root, lang_module_roots, lang, own_name)
        if resolved is None:
            continue  # external/unresolvable -- left unchecked, same policy as broken-refs
        target_lines = _read_lines(resolved)
        if target_lines is None:
            continue
        tags, negated, whole_file = _parse_include_attrs(attrs_str)
        included = _tag_filtered_line_numbers(target_lines, tags, negated, whole_file)
        yield from _flatten_delimiter_lines(resolved, target_root, lang_module_roots, lang, own_name,
                                             active_path, visited, depth + 1, included)


def _scan_delimiter_stack(line_stream):
    """Return unclosed (delimiter, file, line) entries from a flattened
    (file, line, text) stream. Container blocks of the same family nest when
    their delimiter lengths differ. If a delimiter matches a deeper stack
    entry, intervening entries are reported unclosed before that entry is
    popped. Listing, literal, and comment blocks are opaque: their contents
    are ignored until the exact opening delimiter closes them."""
    stack = []
    unclosed = []
    for source_file, source_lineno, line in line_stream:
        m = _BLOCK_DELIM_LINE_RE.match(line)
        if not m:
            continue
        text = m.group(1)
        if stack and stack[-1][0][0] in _OPAQUE_DELIM_CHARS and text != stack[-1][0]:
            continue  # raw content inside an open verbatim/opaque block
        if stack and stack[-1][0] == text:
            stack.pop()
            continue
        match_index = None
        for i in range(len(stack) - 1, -1, -1):
            if stack[i][0] == text:
                match_index = i
                break
        if match_index is None:
            stack.append((text, source_file, source_lineno))
        else:
            unclosed.extend(stack[match_index + 1:])
            del stack[match_index:]
    unclosed.extend(stack)
    return unclosed


def check_pages_unbalanced_delimiters() -> bool:
    """Report unclosed AsciiDoc block delimiters after recursively flattening
    each page's includes and applying tag filters. This permits blocks to
    span include boundaries. Unreached partials are also checked standalone
    so they retain delimiter coverage."""
    ok = True
    total_hits = 0
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}

    for lang, lang_module_roots in (("en", en_module_roots), ("ru", ru_module_roots)):
        own_name = _own_component_name(lang)
        visited = set()
        for root in lang_module_roots.values():
            for page in _iter_files(root / "pages", ".adoc"):
                if not _page_allowed(page):
                    continue
                stream = _flatten_delimiter_lines(page, root, lang_module_roots, lang, own_name, [], visited)
                stack = _scan_delimiter_stack(stream)
                if stack:
                    ok = False
                    total_hits += len(stack)
                    print(f"FILE     {_format_path(page)}")
                    for text, sfile, slineno in stack:
                        if sfile == page:
                            print(f"  {_format_location(sfile, slineno)}: unclosed {_delimiter_kind(text)}: {text!r}")
                        else:
                            print(f"  {_format_location(sfile, slineno)}: unclosed {_delimiter_kind(text)}: {text!r}  (included from {_format_path(page)})")

        for root in lang_module_roots.values():
            for partial in _iter_files(root / "partials", ".adoc"):
                if partial in visited or not _page_allowed(partial):
                    continue
                lines = _read_lines(partial)
                if lines is None:
                    continue
                stack = _scan_delimiter_stack((partial, i, l) for i, l in enumerate(lines, 1))
                if stack:
                    ok = False
                    total_hits += len(stack)
                    print(f"FILE     {_format_path(partial)}  (not reached by any page's includes -- checked standalone)")
                    for text, sfile, slineno in stack:
                        print(f"  {_format_location(sfile, slineno)}: unclosed {_delimiter_kind(text)}: {text!r}")
    if ok:
        print("OK: no unbalanced block delimiters found in pages.")
    else:
        print(f"\nTotal: {total_hits} unclosed block delimiter(s).")
    return ok


# AsciiDoc doesn't render a literal `<div>` as HTML unless it's inside a
# passthrough region -- everywhere across these repos that's the *block*
# form, one delimiter line, the tag(s) on their own line(s), the closing
# delimiter, e.g. a `[.card-collapse-wrapper]` card's
#   ++++
#   <div class="card-collapse-content">
#   ++++
# Outside such a block a `<div>` is just escaped text, so it's ignored.
_PASSTHROUGH_BLOCK_RE = re.compile(r'^(\+{4,})\s*$')
_HTML_DIV_TAG_RE = re.compile(r'<div\b[^>]*>|</div\s*>', re.IGNORECASE)


def _scan_div_stack(line_stream):
    """LIFO balance check for literal <div>/</div> tags found inside a
    passthrough block, over `line_stream` -- the same (source_file,
    source_lineno, line_text) stream _flatten_delimiter_lines produces, so
    an include chain is handled identically to check_pages_unbalanced_delimiters
    (a <div> opened in a partial and closed by whichever page includes it
    is not a false positive).

    A `++++` delimiter of a different length nests independently, the same
    rule _scan_delimiter_stack applies to other container blocks; matched
    by exact text so a 5-plus passthrough nested inside a 4-plus one pairs
    correctly with its own close. A self-closing `<div/>` / `<div ... />`
    is balanced on its own and never pushed -- it has no separate `</div>`.

    Returns [(kind, text, source_file, source_lineno), ...]: "unclosed"
    for an open <div ...> with no matching </div> by the end of the
    stream, "unmatched" for a </div> with nothing open to close."""
    passthrough_stack = []
    div_stack = []
    problems = []
    for source_file, source_lineno, line in line_stream:
        m = _PASSTHROUGH_BLOCK_RE.match(line)
        if m:
            text = m.group(1)
            if passthrough_stack and passthrough_stack[-1] == text:
                passthrough_stack.pop()
            else:
                passthrough_stack.append(text)
            continue
        if not passthrough_stack:
            continue  # <div> outside a passthrough block isn't live HTML
        for tag in _HTML_DIV_TAG_RE.findall(line):
            if tag.lower().startswith("</div"):
                if div_stack:
                    div_stack.pop()
                else:
                    problems.append(("unmatched", tag, source_file, source_lineno))
            elif tag.endswith("/>"):
                continue  # self-closing <div/> / <div ... /> -- balanced on its own
            else:
                div_stack.append((tag, source_file, source_lineno))
    problems.extend(("unclosed", text, f, ln) for text, f, ln in div_stack)
    return problems


def check_pages_unbalanced_divs() -> bool:
    """Flags a literal HTML <div> (injected via an AsciiDoc passthrough
    block -- see _scan_div_stack) left without its matching </div> once a
    page's full include chain is flattened, the same way
    check_pages_unbalanced_delimiters is (see _flatten_delimiter_lines).

    AsciiDoc's own delimiters can be perfectly balanced while the HTML
    *inside* them isn't -- e.g. commenting out a closing
    `++++` / `</div>` / `++++` block leaves the opening <div> live in the
    rendered page with its close gone, and --delimiters has nothing to say
    about it since every `++++` there is still paired.

    Every page is checked this way; partials never reached by any page's
    include chain (in this language) are still checked standalone
    afterward, same two-pass structure as --delimiters."""
    ok = True
    total_hits = 0
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}

    for lang, lang_module_roots in (("en", en_module_roots), ("ru", ru_module_roots)):
        own_name = _own_component_name(lang)
        visited = set()
        for root in lang_module_roots.values():
            for page in _iter_files(root / "pages", ".adoc"):
                if not _page_allowed(page):
                    continue
                stream = _flatten_delimiter_lines(page, root, lang_module_roots, lang, own_name, [], visited)
                problems = _scan_div_stack(stream)
                if not problems:
                    continue
                ok = False
                total_hits += len(problems)
                print(f"FILE     {_format_path(page)}")
                for kind, text, sfile, slineno in problems:
                    label = "unclosed <div>" if kind == "unclosed" else "unmatched </div>"
                    if sfile == page:
                        print(f"  {_format_location(sfile, slineno)}: {label}: {text!r}")
                    else:
                        print(f"  {_format_location(sfile, slineno)}: {label}: {text!r}  (included from {_format_path(page)})")

        for root in lang_module_roots.values():
            for partial in _iter_files(root / "partials", ".adoc"):
                if partial in visited or not _page_allowed(partial):
                    continue
                lines = _read_lines(partial)
                if lines is None:
                    continue
                problems = _scan_div_stack((partial, i, l) for i, l in enumerate(lines, 1))
                if not problems:
                    continue
                ok = False
                total_hits += len(problems)
                print(f"FILE     {_format_path(partial)}  (not reached by any page's includes -- checked standalone)")
                for kind, text, sfile, slineno in problems:
                    label = "unclosed <div>" if kind == "unclosed" else "unmatched </div>"
                    print(f"  {_format_location(sfile, slineno)}: {label}: {text!r}")
    if ok:
        print("OK: no unbalanced <div> tags found in pages.")
    else:
        print(f"\nTotal: {total_hits} unbalanced <div>/</div> tag(s).")
    return ok


# --------------------------------------------------------------------------
# PAGES: orphaned (not reachable from nav.adoc)
# --------------------------------------------------------------------------

_START_PAGE_RE = re.compile(r'^start_page:\s*(?:([\w-]+):)?(\S+)', re.MULTILINE)
_COMPONENT_NAME_RE = re.compile(r'^name:\s*(\S+)', re.MULTILINE)
_COMMENT_LINE_ONLY_RE = re.compile(r'^\s*//')
# A page can opt out of nav reachability entirely by declaring a standalone
# page-layout (e.g. a PDF-only entry point rendered by a build extension
# rather than linked from any nav.adoc) -- such pages are never orphaned by
# definition, whatever nav.adoc does or doesn't say about them.
_STANDALONE_PAGE_LAYOUT_RE = re.compile(r'^:page-layout:\s*pdf-glossary\s*$', re.MULTILINE)


def _strip_comment_lines(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not _COMMENT_LINE_ONLY_RE.match(l))


def _parse_start_page(antora_yml: Path):
    """Returns (module_name, page_rel) for antora.yml's start_page, or
    (None, None) if not found. Antora defaults an unqualified start_page
    (no "module:" prefix) to the ROOT module."""
    antora_text = _read_text(antora_yml)
    if not antora_text:
        return None, None
    m = _START_PAGE_RE.search(antora_text)
    if not m:
        return None, None
    module = m.group(1) or "ROOT"
    return module, m.group(2).strip()


def _parse_component_name(antora_yml: Path):
    """Returns antora.yml's own component `name:` (e.g. "ADB"), or None. A
    nav.adoc is free to xref its own component's pages fully qualified
    (`xref:ADB:release-notes:page.adoc[]`) instead of the shorter
    module-qualified form -- both must count as "reachable"."""
    antora_text = _read_text(antora_yml)
    if not antora_text:
        return None
    m = _COMPONENT_NAME_RE.search(antora_text)
    return m.group(1) if m else None


def _combined_nav_text(root: Path) -> str:
    """A module's own nav.adoc plus any include::partial$...[] partials it
    pulls in, comments stripped."""
    nav = root / "nav.adoc"
    nav_text = _read_text(nav)
    if nav_text is None:
        return ""
    parts = [_strip_comment_lines(nav_text)]
    for partial_name in _INCLUDE_PARTIAL_RE.findall(nav_text):
        partial_text = _read_text(root / "partials" / partial_name)
        if partial_text is not None:
            parts.append(_strip_comment_lines(partial_text))
    return "\n".join(parts)


def check_pages_orphaned() -> bool:
    """Port of check_pages_orphaned.sh, generalized for multi-module Antora
    sites: a page is considered reachable if *any* module's nav.adoc (they
    can cross-reference each other, e.g. `xref:other-module:page.adoc[]`)
    contains an xref to it, either bare (same-module/default-component form),
    module-qualified, or fully component-qualified (`xref:<component
    name>:<module>:page.adoc[]` -- nav.adoc is free to spell out its own
    component name explicitly instead of using the shorter module-qualified
    form)."""
    ok = True
    orphaned_count = 0
    modules = list(module_roots())

    for lang_attr in ("en_root", "ru_root"):
        idx = 0 if lang_attr == "en_root" else 1
        lang_roots = {name: (en_root, ru_root)[idx] for name, en_root, ru_root in modules}
        modules_root = EN_MODULES_ROOT if idx == 0 else RU_MODULES_ROOT
        antora_yml = modules_root.parent / "antora.yml"
        start_module, start_page = _parse_start_page(antora_yml)
        component_name = _parse_component_name(antora_yml)

        # Union of every module's nav (a page can be linked from a sibling
        # module's nav via a component-qualified xref, not just its own).
        combined_nav_text = "\n".join(_combined_nav_text(r) for r in lang_roots.values() if (r / "nav.adoc").is_file())
        if not combined_nav_text:
            continue

        for name, root in lang_roots.items():
            for f in _iter_files(root / "pages", ".adoc"):
                rel = f.relative_to(root / "pages").as_posix()
                if start_module == name and start_page == rel:
                    continue
                if (f"xref:{rel}" in combined_nav_text
                        or f"xref:{name}:{rel}" in combined_nav_text
                        or (component_name and f"xref:{component_name}:{name}:{rel}" in combined_nav_text)):
                    continue
                page_text = _read_text(f)
                if page_text and _STANDALONE_PAGE_LAYOUT_RE.search(page_text):
                    continue
                ok = False
                orphaned_count += 1
                print(f"ORPHANED  {_format_path(f)}  (not referenced in any nav.adoc)")

    if ok:
        print("OK: all pages are referenced in nav.adoc.")
    else:
        print(f"\nTotal: {orphaned_count} orphaned page(s).")
    return ok


# --------------------------------------------------------------------------
# PAGES: structure parity (EN vs RU)
# --------------------------------------------------------------------------

_STRUCT_LINE_RE = re.compile(
    r'^(=+ |\.[^. ]|----$|\.\.\.\.$|====$|\*\*\*\*$|\|===$|\[.*\]$|include::)'
)
# The open block delimiter -- exactly two dashes, nothing else. Its own
# regex (not folded into _STRUCT_LINE_RE's catch-all, which appends the raw
# line verbatim) so a real trailing-whitespace variant ("-- ", seen in the
# wild in docs-adqm) normalizes to the same "--" token as the clean form --
# otherwise a harmless whitespace difference between EN and RU would read
# as a missing open block.
_STRUCT_OPEN_BLOCK_RE = re.compile(r'^(--)\s*$')
_STRUCT_HEADING_RE = re.compile(r'^(=+) .*')
_STRUCT_BLOCKTITLE_RE = re.compile(r'^\.[^. ].*')
# A line that is *only* "+": the AsciiDoc list-continuation marker that glues
# a following block (an admonition, a nested list, another code block, ...)
# onto the preceding list item. Dropping it (turning it into a blank line)
# silently detaches that block from the list in the rendered output, so it
# must line up between en/ru even though it carries no translatable text.
# (Not to be confused with a trailing " +" line-break at the end of a prose
# line, which this deliberately does not match.)
_STRUCT_CONTINUATION_RE = re.compile(r'^\+\s*$')
# List-item markers: repeated char = nesting depth (e.g. "**" is a level-2
# bullet, ".." a level-2 ordered item); "-" is AsciiDoc's single-level bullet
# form and "<digits>." an explicit-number ordered item (both flattened to
# depth 1, since neither nests). A translator flattening/renumbering a list
# changes the rendered structure but not any tracked text, so this is
# normalized to a depth+kind token rather than compared verbatim -- only the
# nesting shape has to match, not incidental digits. AsciiDoc list markers
# only count at column 0, so this deliberately doesn't match indented lines;
# spot-checking this repo found indented "*"/"..." look-alikes only ever
# occur as literal text inside [source] blocks, which are consumed by the
# in_code branch above before this runs.
_STRUCT_LIST_MARKER_RE = re.compile(r'^(\*{1,5}|\.{1,5}|[0-9]+\.|-)\s+\S')
# Description-list entries and their anchor IDs are structural. Keep code-like
# terms verbatim, but normalize prose terms because their text is translated.
_STRUCT_DESCRIPTION_LIST_RE = re.compile(
    r'^(?:\[\[([^,\]\n]+)(?:,[^\]\n]*)?\]\])?(.+?)::(?:\s+.*)?$')
_STRUCT_DESCRIPTION_LIST_CODE_RE = re.compile(
    r'^[A-Za-z0-9_-]*[._/,=][A-Za-z0-9_.,/=-]*$')
_STRUCT_SOURCE_ATTR_RE = re.compile(r'^\[source(,.*)?\]$')


def _description_list_parts(line):
    m = _STRUCT_DESCRIPTION_LIST_RE.match(line)
    if not m:
        return None
    anchor, term = m.groups()
    return anchor, term, bool(_STRUCT_DESCRIPTION_LIST_CODE_RE.match(term))


def _structure_display_token(path: Path, lineno, token):
    if not token.startswith("desc> ") or not token.endswith("<term>"):
        return token
    lines = _read_lines(path)
    if lines is None or lineno > len(lines):
        return token
    parts = _description_list_parts(lines[lineno - 1])
    if not parts:
        return token
    anchor, term, _ = parts
    prefix = f"desc> [[{anchor}]] " if anchor else "desc> "
    return prefix + term

# Code comments are routinely translated inside otherwise-untranslated code
# blocks (see e.g. the SQL comments in select_cte.adoc, table_distribution.adoc)
# -- a whole-line comment is normalized to a placeholder (its presence as a
# comment still has to line up, but its translated text doesn't matter), and a
# padded trailing "  # comment" / "  -- comment" is stripped before comparing
# an otherwise-real code line.
_STRUCT_FULL_COMMENT_RE = re.compile(r'^\s*(?:#|--|//|;{1,2})(?:\s|$)')
_STRUCT_TRAILING_COMMENT_RE = re.compile(r'\s{2,}(?:#|--|//|;{1,2}).*$')
# A bare """ or ''' on its own line opens/closes a Python docstring -- a
# common idiom for describing an example snippet from *inside* the code
# (see e.g. client-usage-examples.adoc) rather than with a #-comment above
# it. Its content is translated same as a comment would be; only the
# delimiter itself (and the fact that a docstring is there at all) matters.
_STRUCT_DOCSTRING_DELIM_RE = re.compile(r'^\s*("""|\'\'\')\s*$')
# Delimiter lines, tolerant of stray trailing whitespace (seen in the wild --
# e.g. a "==== " admonition closer -- which the exact-match "====$" etc. in
# _STRUCT_LINE_RE below would otherwise silently fail to recognize at all,
# making that line invisible to the skeleton instead of just insensitive to
# the whitespace).
_STRUCT_TOLERANT_DELIM_RE = re.compile(r'^(----|\.\.\.\.|====|\*\*\*\*)\s*$')


def _structure_skeleton(path: Path):
    lines = _read_lines(path)
    if lines is None:
        return []
    out = []
    in_code = False
    code_delim = None
    source_pending = False
    in_docstring = False
    for lineno, line in enumerate(lines, 1):
        if in_code:
            delim = _code_delim_type(line)
            if delim == code_delim:
                out.append((lineno, line.rstrip()))
                in_code = False
                code_delim = None
                in_docstring = False
            elif in_docstring:
                if _STRUCT_DOCSTRING_DELIM_RE.match(line):
                    out.append((lineno, line.strip()))
                    in_docstring = False
                else:
                    out.append((lineno, "code> <docstring>"))
            elif _STRUCT_DOCSTRING_DELIM_RE.match(line):
                out.append((lineno, line.strip()))
                in_docstring = True
            elif _STRUCT_FULL_COMMENT_RE.match(line):
                out.append((lineno, "code> <comment>"))
            else:
                out.append((lineno, "code> " + _STRUCT_TRAILING_COMMENT_RE.sub("", line)))
            continue

        if _STRUCT_CONTINUATION_RE.match(line):
            out.append((lineno, "+"))
            source_pending = False
            continue

        parts = _description_list_parts(line)
        if parts:
            anchor, term, code_like = parts
            prefix = f"desc> [[{anchor}]] " if anchor else "desc> "
            out.append((lineno, prefix + (term if code_like else "<term>")))
            source_pending = False
            continue

        m = _STRUCT_LIST_MARKER_RE.match(line)
        if m:
            marker = m.group(1)
            if marker == "-":
                out.append((lineno, "list> bullet1"))
            elif marker[0] == "*":
                out.append((lineno, f"list> bullet{len(marker)}"))
            elif marker[0].isdigit():
                out.append((lineno, "list> ordered1"))
            else:
                out.append((lineno, f"list> ordered{len(marker)}"))
            source_pending = False
            continue

        # Checked ahead of the stricter _STRUCT_LINE_RE gate (which requires
        # an exact "----"/"...."/"===="/"****" with nothing else on the line)
        # so a delimiter with e.g. a stray trailing space -- seen in the wild
        # in this doc set, for both "----" and "====" -- is still recognized.
        # For "----"/"...." specifically, missing this would leave
        # source_pending stuck true, and the next unrelated "----" anywhere
        # later in the file would be wrongly read as the start of a code
        # block, corrupting everything in between.
        m = _STRUCT_TOLERANT_DELIM_RE.match(line)
        if m:
            out.append((lineno, m.group(1)))
            delim = _code_delim_type(line)
            if delim and source_pending:
                in_code = True
                code_delim = delim
            source_pending = False
            continue

        m = _STRUCT_OPEN_BLOCK_RE.match(line)
        if m:
            out.append((lineno, m.group(1)))
            source_pending = False
            continue

        if not _STRUCT_LINE_RE.match(line):
            continue

        m = _STRUCT_HEADING_RE.match(line)
        if m:
            out.append((lineno, f"{m.group(1)} <heading>"))
            source_pending = False
            continue
        if _STRUCT_BLOCKTITLE_RE.match(line):
            out.append((lineno, ".<block title>"))
            continue

        out.append((lineno, line))

        if _STRUCT_SOURCE_ATTR_RE.match(line):
            source_pending = True
        else:
            source_pending = False
    return out


def _description_list_entries(path: Path):
    lines = _read_lines(path)
    if lines is None:
        return []
    entries = []
    for lineno, line in enumerate(lines, 1):
        parts = _description_list_parts(line)
        if parts:
            entries.append((lineno, *parts))
    return entries


def _report_description_list_term_advisories(en_file: Path, ru_file: Path):
    """Review translated prose terms after the skeletons have matched, so each
    zipped pair has the same structural position and anchor ID."""
    rows = []
    pairs = zip(_description_list_entries(en_file), _description_list_entries(ru_file))
    for (en_lineno, _, en_term, en_code), (ru_lineno, _, ru_term, ru_code) in pairs:
        if en_code or ru_code or en_term == ru_term:
            continue
        rows.append(f"    EN  {_format_location(en_file, en_lineno)}: {en_term}")
        rows.append(f"    RU  {_format_location(ru_file, ru_lineno)}: {ru_term}")
    if rows:
        print(f"ADVISORY  {_format_path(ru_file)}  "
              "(translated description-list terms; review recommended)")
        print("\n".join(_cap_diff_lines(rows)))
        print()


def check_pages_structure_parity() -> bool:
    """Compare EN/RU structural skeletons. Description-list anchor IDs and
    code-like terms must match exactly. Prose terms may differ by language;
    differing translations produce non-blocking advisories."""
    ok = True
    mismatch_count = 0
    for _, en_root, ru_root in module_roots():
        for subdir in ("pages", "partials"):
            for en_file in _iter_files(en_root / subdir, ".adoc"):
                if not _page_allowed(en_file):
                    continue
                rel = en_file.relative_to(en_root)
                ru_file = ru_root / rel
                if not ru_file.is_file():
                    print(f"MISSING  {_format_path(en_file)}  (no ru counterpart)")
                    ok = False
                    mismatch_count += 1
                    continue
                if not _compare_skeleton_pair(en_file, ru_file, _structure_skeleton,
                                              _structure_display_token):
                    ok = False
                    mismatch_count += 1
                else:
                    _report_description_list_term_advisories(en_file, ru_file)

            for ru_file in _iter_files(ru_root / subdir, ".adoc"):
                if not _page_allowed(ru_file):
                    continue
                rel = ru_file.relative_to(ru_root)
                if not (en_root / rel).is_file():
                    print(f"MISSING  {_format_path(ru_file)}  (no en counterpart)")
                    ok = False
                    mismatch_count += 1

    if ok:
        print("OK: en/ru structure matches for all compared files.")
    else:
        print(f"\nTotal: {mismatch_count} mismatched file(s).")
    return ok


# --------------------------------------------------------------------------
# PAGES: link parity / literal parity (EN vs RU)
#
# Both walk the same en/ru page pairs as structure-parity and compare
# *language-invariant* tokens -- things a translator has to carry across
# unchanged. The default compares corresponding-line multisets. A divergence
# means a cross-reference, an
# external link, or a code identifier was dropped, added, retargeted, moved,
# or (for a literal) accidentally translated.
# --------------------------------------------------------------------------


def _en_ru_page_pairs():
    """Yield (en_file, ru_file) for every pages/ + partials/ .adoc under
    every module that passes the --page filter and exists on the EN side
    (ru_file may not exist yet -- the caller reports MISSING), then
    (None, ru_file) for every RU file with no EN counterpart. The shared
    walk behind the per-file EN/RU comparison checks."""
    for _, en_root, ru_root in module_roots():
        for subdir in ("pages", "partials"):
            for en_file in _iter_files(en_root / subdir, ".adoc"):
                if _page_allowed(en_file):
                    yield en_file, ru_root / en_file.relative_to(en_root)
            for ru_file in _iter_files(ru_root / subdir, ".adoc"):
                if _page_allowed(ru_file) and not (
                        en_root / ru_file.relative_to(ru_root)).is_file():
                    yield None, ru_file


def _l10n_aligned_lines(en_file: Path, ru_file: Path):
    """Return EN/RU lines only when checks can compare them by number.
    Report an unreadable or misaligned pair once per run, not once per check."""
    en_lines = _read_lines(en_file)
    ru_lines = _read_lines(ru_file)
    if en_lines is None or ru_lines is None:
        label = "UNREADABLE"
        detail = "could not read both EN/RU files"
    elif len(en_lines) != len(ru_lines):
        label = "UNALIGNED"
        detail = (f"EN {len(en_lines)} / RU {len(ru_lines)} lines; "
                  "fix LN01 before comparing corresponding lines")
    else:
        return en_lines, ru_lines

    key = (en_file, ru_file)
    if key not in _L10N_PAIR_ISSUES_REPORTED:
        print(_diff_pair_header(en_file, ru_file))
        print(f"    {label}   {detail}")
        _L10N_PAIR_ISSUES_REPORTED.add(key)
    return None


def _check_line_token_parity(token_fn, quote_tokens, success_message, mismatch_label):
    """Compare language-invariant token multisets on corresponding EN/RU lines."""
    ok = True
    mismatch_count = 0
    skipped_count = 0
    for en_file, ru_file in _en_ru_page_pairs():
        if en_file is None:
            print(f"MISSING  {_format_path(ru_file)}  (no en counterpart)")
            ok = False
            mismatch_count += 1
            continue
        if not ru_file.is_file():
            print(f"MISSING  {_format_path(en_file)}  (no ru counterpart)")
            ok = False
            mismatch_count += 1
            continue
        aligned = _l10n_aligned_lines(en_file, ru_file)
        if aligned is None:
            ok = False
            skipped_count += 1
            continue
        en_lines, ru_lines = aligned
        en_excluded = _excluded_ref_lines(en_file)
        ru_excluded = _excluded_ref_lines(ru_file)
        rows = []
        for lineno, (en_line, ru_line) in enumerate(zip(en_lines, ru_lines), 1):
            en_c = Counter() if lineno in en_excluded else Counter(token_fn(en_line))
            ru_c = Counter() if lineno in ru_excluded else Counter(token_fn(ru_line))
            if en_c == ru_c:
                continue
            rows.append(f"    LINE {lineno}   {_format_location(en_file, lineno)}  "
                        f"{_format_location(ru_file, lineno)}")
            for token in sorted(set(en_c) | set(ru_c)):
                if en_c[token] == ru_c[token]:
                    continue
                shown = f"`{token}`" if quote_tokens else token
                rows.append(f"      EN {en_c[token]} / RU {ru_c[token]}   {shown}")
        if rows:
            print(_diff_pair_header(en_file, ru_file))
            _emit_parity_rows(rows)
            print()
            ok = False
            mismatch_count += 1

    if ok:
        print(success_message)
    else:
        if mismatch_count:
            print(f"\nTotal: {mismatch_count} file(s) with {mismatch_label}.")
        if skipped_count:
            print(f"\nTotal: {skipped_count} file(s) skipped during line comparison.")
    return ok


def _emit_parity_rows(rows):
    """Print one file's parity rows, summarising a very long tail."""
    print("\n".join(_cap_diff_lines(rows)))


# xref: / inline image: targets. The bracket that ends the target ("[")
# is required so a bare "xref:" in prose about the macro itself isn't
# picked up.
_XREF_TARGET_RE = re.compile(r'\bxref:([^\[\]\s]+)\[')
_INLINE_IMAGE_TARGET_RE = re.compile(r'\bimage:{1,2}([^\[\]\s]+)\[')
# A leading /en/ or /ru/ path segment, and an _en / -ru language tag just
# before a file extension -- both legitimately differ EN vs RU (a docs
# site serving a translated copy under a language path; a screenshot with
# a localised UI, downloads_en.png / downloads_ru.png).
_URL_LANG_PATH_RE = re.compile(r'^/(?:en|ru)(?=/|$)')
_ASSET_LANG_TAG_RE = re.compile(r'[_-](?:en|ru)(\.[A-Za-z0-9]+)$')


def _normalize_parity_url(url):
    """Lower-case scheme+host, drop a trailing slash, and fold the shapes
    that legitimately differ EN vs RU: an `en.`/`ru.` host prefix, a
    leading `/en/` or `/ru/` path segment, and any Wikipedia link (its
    article title is translated too) -- all deliberate localisation, not a
    divergence."""
    m = re.match(r'^(https?://)([^/]+)(/[^?#]*)?(.*)$', url, re.I)
    if not m:
        return url
    host = m.group(2).lower()
    if host.endswith("wikipedia.org"):
        return "https://wikipedia.org/<article>"
    host = re.sub(r'^(?:en|ru)\.', '', host)
    path = _URL_LANG_PATH_RE.sub("", (m.group(3) or "").rstrip("/"))
    return f"https://{host}{path}{m.group(4)}"


def _link_parity_line_tokens(line):
    """Language-invariant xref, inline-image and URL tokens on one line."""
    toks = [f"xref:{t.split('#', 1)[0]}" for t in _XREF_TARGET_RE.findall(line)]
    # Plain concatenation, not an f-string: a backslash can't appear
    # inside an f-string's {...} part before Python 3.12 (PEP 701), and
    # _ASSET_LANG_TAG_RE.sub(r'_XX\1', t) has one -- inlined into an
    # f-string here, the tool failed to even parse on 3.7-3.11.
    toks += ["image:" + _ASSET_LANG_TAG_RE.sub(r'_XX\1', t)
             for t in _INLINE_IMAGE_TARGET_RE.findall(line)]
    toks += [f"url:{_normalize_parity_url(u)}"
             for u in _extract_urls_from_line(line)]
    return toks


def check_pages_link_parity() -> bool:
    """Compare xref, inline-image and URL token counts on corresponding EN/RU
    lines, ignoring translated link text. Normalize language-specific fragments,
    URL hosts/paths, Wikipedia articles, and image suffixes. Comments and literal
    blocks are skipped; --page is honored. A line-count mismatch skips the pair
    without cascading findings."""
    return _check_line_token_parity(
        _link_parity_line_tokens, False,
        "OK: en/ru reference the same xrefs, images and URLs on corresponding lines.",
        "link mismatches")


# Inline monospace: the ``double`` form first so a `single` span inside it
# isn't split out on its own.
_MONO_SPAN_RE = re.compile(r'``(.+?)``|`([^`]+)`')
# A balanced +...+ / ++...++ passthrough wrapper (`++<=++` -> <=). Anchored
# and count-matched so a trailing operator like `C++` is left intact.
_PASSTHROUGH_WRAP_RE = re.compile(r'^(\+{1,3})(.+?)\1$')

# Literals routinely back-ticked in one language and left bare in the
# other: true divergence in spirit, but almost never a translation bug and
# not worth a reviewer's time. Dropped before comparing. Extend per repo.
_LITERAL_PARITY_IGNORE = frozenset({"NULL", "true", "false"})


def _normalize_literal(tok):
    """Fold the incidental differences: surrounding whitespace, a `+...+`
    passthrough wrapper, and a trailing `()` on a function name (so
    `get_part_name()` and `get_part_name` are one token)."""
    tok = tok.strip()
    m = _PASSTHROUGH_WRAP_RE.match(tok)
    if m:
        tok = m.group(2).strip()
    if tok.endswith("()"):
        tok = tok[:-2]
    return tok


def _literal_parity_line_tokens(line):
    """Normalized inline monospace spans on one line, with parity exclusions."""
    toks = []
    for m in _MONO_SPAN_RE.finditer(line):
        tok = _normalize_literal(m.group(1) or m.group(2))
        if (not tok or len(tok) > 80 or tok in _LITERAL_PARITY_IGNORE
                or not any(c.isalnum() for c in tok)):
            continue
        toks.append(tok)
    return toks


def check_pages_literal_parity() -> bool:
    """Compare normalized backticked-literal counts on corresponding EN/RU
    lines, so moving a literal or dropping only its backticks is a mismatch.
    Normalize `foo()` to `foo`, unwrap passthroughs, and ignore configured or
    punctuation-only spans. Comments and literal blocks are skipped; --page is
    honored. A line-count mismatch skips the pair without cascading findings."""
    return _check_line_token_parity(
        _literal_parity_line_tokens, True,
        "OK: en/ru pages carry the same back-ticked literals on corresponding lines.",
        "literal mismatches")


# --------------------------------------------------------------------------
# PAGES: untranslated-line heuristic
# --------------------------------------------------------------------------

_STOPWORDS = (
    "the|is|are|and|or|with|this|that|these|those|you|your|for|from|into|"
    "when|where|which|while|because|however|therefore|then|than|been|have|"
    "has|had|will|would|should|could|can|not|but|also|each|such|only|about|"
    "between|through|before|after|during|without|within|both|either|neither|"
    "more|most|some|any|all|other|same|its|their|our"
)
_STOPWORDS_RE = re.compile(rf'\b(?:{_STOPWORDS})\b')
_PRODUCT_NAMES_RE = re.compile(r'\b(?:CentOS|Ubuntu|Red Hat|RHEL)\b')

_SKIP_ATTR_RE = re.compile(r'^\[.*\]$')
_SKIP_CODESPAN_ITEM_RE = re.compile(r'^[*.\s]+`[^`]+`\s*$')
_SKIP_BOLDITALIC_ITEM_RE = re.compile(r'^[*.\s]+\*_.+_\*:?(\s*\S+)?\s*$')
_SKIP_TABLE_CELL_RE = re.compile(r'^(\.\d+\+)?[a-z]?\|')
_SKIP_ALLCAPS_TITLE_RE = re.compile(r'^\.[^a-z]+$')
_SKIP_FUNC_HEADING_RE = re.compile(r'^=+\s[A-Za-z_][A-Za-z0-9_]*\(.*\)')
_LOWERCASE_RE = re.compile(r'[a-z]')
_HEADING_RE = re.compile(r'^=+\s')

_STRIP_CODE_SPAN_RE = re.compile(r'`[^`]*`')
_STRIP_PLACEHOLDER_RE = re.compile(r'<[^>]*>')
_STRIP_DOUBLE_ANGLE_RE = re.compile(r'<<[^>]*>>')
_STRIP_BRACKET_RE = re.compile(r'\[[^\]]*\]')
_STRIP_PAREN_RE = re.compile(r'\([^)]*\)')
_STRIP_BOLD_RE = re.compile(r'\*\*[^*]*\*\*')
_STRIP_BOLDITALIC_RE = re.compile(r'\*_[^*_]*_\*')
_STRIP_ITALIC_RE = re.compile(r'_[^_]*_')
_STRIP_XREF_RE = re.compile(r'xref:\S*')
_STRIP_URL_RE = re.compile(r'https?://\S*')
_HYPHEN_JOIN_RE = re.compile(r'([a-z])-([a-z])')


def _code_delim_type(line: str):
    if re.match(r'^----\s*$', line):
        return "dash"
    if re.match(r'^\.\.\.\.\s*$', line):
        return "dot"
    if re.match(r'^\+\+\+\+\s*$', line):
        return "plus"  # passthrough block (e.g. [stem] math formulas), not prose
    return None


def _is_skip_line(line: str) -> bool:
    if line.strip() == "":
        return True
    if line.startswith(":"):
        return True
    if _SKIP_ATTR_RE.match(line):
        return True
    if line.startswith("include::"):
        return True
    if line.startswith("//"):
        return True
    if _SKIP_CODESPAN_ITEM_RE.match(line):
        return True
    if _SKIP_BOLDITALIC_ITEM_RE.match(line):
        return True
    if line[:1].isspace():
        return True
    if _SKIP_TABLE_CELL_RE.match(line):
        return True
    if _SKIP_ALLCAPS_TITLE_RE.match(line):
        return True
    if _SKIP_FUNC_HEADING_RE.match(line):
        return True
    if line.endswith("::"):
        return True
    if not _LOWERCASE_RE.search(line):
        return True

    stripped = _STRIP_CODE_SPAN_RE.sub("", line)
    stripped = _STRIP_PLACEHOLDER_RE.sub("", stripped)
    stripped = _PRODUCT_NAMES_RE.sub("", stripped)
    if not _LOWERCASE_RE.search(stripped):
        return True

    return False


# :description:/:page-htmltitle: are the two ":"-prefixed attribute lines
# whose values render as real visible prose (the page's <meta description>
# and <title>) rather than structural directives -- every _is_skip_line
# caller that walks prose (translation, terminology, homoglyphs, file-path
# italics) needs to carve these two out and check their values instead of
# skipping the line outright.
_PROSE_ATTR_RE = re.compile(r'^:(description|page-htmltitle):\s*(.*)$')


def _strip_noise(line: str) -> str:
    s = _STRIP_CODE_SPAN_RE.sub("", line)
    s = _STRIP_DOUBLE_ANGLE_RE.sub("", s)
    s = _STRIP_BRACKET_RE.sub("", s)
    s = _STRIP_PAREN_RE.sub("", s)
    s = _STRIP_BOLD_RE.sub("", s)
    s = _STRIP_BOLDITALIC_RE.sub("", s)
    s = _STRIP_ITALIC_RE.sub("", s)
    s = _STRIP_XREF_RE.sub("", s)
    s = _STRIP_URL_RE.sub("", s)
    return s


def _check_translation_pair(en_file: Path, ru_file: Path, report_header):
    """Returns the number of SUSPECT lines flagged, or None when the pair
    cannot be aligned."""
    aligned = _l10n_aligned_lines(en_file, ru_file)
    if aligned is None:
        return None
    en_lines, ru_lines = aligned
    n = len(en_lines)

    in_code = None
    in_comment_block = False
    in_cell = False
    header_printed = False
    finding_count = 0

    def ensure_header():
        nonlocal header_printed
        if not header_printed:
            report_header(ru_file)
            header_printed = True

    for i in range(n):
        en_line = en_lines[i]
        ru_line = ru_lines[i]
        lineno = i + 1

        if re.match(r'^////\s*$', en_line):
            in_comment_block = not in_comment_block
            continue
        if in_comment_block:
            continue

        delim = _code_delim_type(en_line)
        if delim:
            if in_code == delim:
                in_code = None
            elif in_code is None:
                in_code = delim
            continue
        if in_code:
            continue

        if en_line.startswith("|==="):
            in_cell = False
        elif re.match(r'^(\.\d+\+)?a\|', en_line):
            in_cell = True
        elif _SKIP_TABLE_CELL_RE.match(en_line):
            in_cell = False
        elif in_cell:
            continue

        attr_m = _PROSE_ATTR_RE.match(en_line)
        if attr_m:
            en_text = attr_m.group(2)
            ru_attr_m = _PROSE_ATTR_RE.match(ru_line)
            ru_text = ru_attr_m.group(2) if ru_attr_m else ru_line
        elif _is_skip_line(en_line):
            continue
        else:
            en_text = en_line
            ru_text = ru_line

        if len(en_text.split()) < 3:
            continue

        if en_text == ru_text:
            ensure_header()
            finding_count += 1
            print(f"  SUSPECT       {_format_location(ru_file, lineno)}: {en_text}")
        elif not _HEADING_RE.match(en_text):
            candidate = _strip_noise(ru_text).lower()
            candidate = _HYPHEN_JOIN_RE.sub(r'\1\2', candidate)
            hits = _STOPWORDS_RE.findall(candidate)
            if hits:
                ensure_header()
                finding_count += 1
                marker = f" [{', '.join(sorted(set(hits)))}]"
                print(f"  SUSPECT       {_format_location(ru_file, lineno)}: {ru_text}{marker}")

    return finding_count


def check_pages_translation() -> bool:
    """Port of check_pages_translation.sh. Flags RU lines byte-identical to EN
    and RU lines carrying English stopwords. Every finding is labeled SUSPECT
    because both heuristics need review; stopword hits also end with the matched
    word(s) in brackets. A length mismatch is reported as unaligned and the pair
    is skipped without cascading findings."""
    ok = True
    total_hits = 0
    skipped_count = 0

    def report_header(ru_file):
        nonlocal ok
        ok = False
        print(f"FILE     {_format_path(ru_file)}")

    for _, en_root, ru_root in module_roots():
        for subdir in ("pages", "partials"):
            for en_file in _iter_files(en_root / subdir, ".adoc"):
                if not _page_allowed(en_file):
                    continue
                rel = en_file.relative_to(en_root)
                ru_file = ru_root / rel
                if not ru_file.is_file():
                    continue
                findings = _check_translation_pair(en_file, ru_file, report_header)
                if findings is None:
                    ok = False
                    skipped_count += 1
                else:
                    total_hits += findings

    if ok:
        print("OK: no untranslated lines detected.")
    else:
        if total_hits:
            print(f"\nTotal: {total_hits} suspect line(s).")
        if skipped_count:
            print(f"\nTotal: {skipped_count} file(s) skipped during line comparison.")
    return ok


# --------------------------------------------------------------------------
# PAGES: un-italicized file/directory names
# --------------------------------------------------------------------------

# Deliberately narrow: config/unit-file-style extensions that are almost
# never anything other than a literal filename in admin-facing prose --
# unlike short generic ones (.io, .sh, .py), which collide too easily with
# abbreviations, URLs, and version numbers to be a reliable signal.
# jar/war/rpm/deb/tar/gz/tgz/whl/zip added later: this doc set is heavily
# about package-based installation, and these package/archive formats
# turned up real (some already-italicized, some not) matches across all
# four repos tested (e.g. "plcontainer-*.tar.gz", "postgresql-42.7.10.jar",
# "wiki.deb") with the same low collision risk as the original list --
# "tar.gz" doesn't need special-casing: "tar" alone is in the list, so
# "archive.tar.gz" already matches on "...gz6.tar" (stopping at the "tar"
# segment, not continuing through ".gz") -- a good enough anchor for the
# printed source line, without needing a two-extension pattern.
# xml added later: real Hadoop config files (hive-site.xml, hdfs-site.xml,
# core-site.xml, ...) turned up ~13 times in docs-adh, almost all already
# italicized correctly, with one confirmed miss in backticks
# (release-notes.adoc: "manage granular parameters (`hdfs-site.xml`,
# `core-site.xml`, `hive-site.xml`)") -- same low collision risk as
# json/yaml already in the list.
# h/keytab added later: postgres.h/fmgr.h/elog.h/palloc.h (C headers, a
# PostgreSQL extension-dev guide in docs-adpg) and krb5.keytab (Kerberos,
# confirmed consistently italicized in both docs-adpg and docs-adb) are
# both always "word.ext" shaped, so the same word-boundary requirement
# that keeps the rest of this list safe applies here too.
_ITALIC_FILE_EXT_RE = re.compile(
    r'\b[\w][\w-]*\.(?:conf|ya?ml|cfg|ini|toml|json|xml|service|socket|log|env|pem|crt|key|properties'
    r'|jar|war|rpm|deb|tar|gz|tgz|whl|zip|h|keytab)\b'
)
# Absolute paths under directories that are essentially always literal
# filesystem paths in this kind of doc, never prose or URLs.
_ITALIC_DIR_PATH_RE = re.compile(
    r'(?:/etc|/var|/opt|/usr/local|/usr/share|/home)/[\w./-]*[\w/-]'
)

_MASK_BOLDITALIC_RE = re.compile(r'\*_[^*_]*_\*')
# Same word-adjacency reasoning as italics below: a filename mentioned
# inside bold text doesn't also need italics per this doc set's style
# guide (bold already marks it as "not plain prose"), so bold spans are
# exempt the same way code spans and italics are.
_MASK_BOLD_RE = re.compile(r'(?<!\w)\*(?!\s)(?:.+?)(?<!\s)\*(?!\w)')
_MASK_CODE_SPAN_RE = re.compile(r'`[^`]*`')
# Asciidoctor only recognizes _..._ as (constrained) italic when neither
# underscore is adjacent to a word character -- otherwise it's just a
# literal underscore inside an identifier (pg_hba, connection_type,
# COORDINATOR_DATA_DIRECTORY, all over this doc set). The content itself
# can still contain a literal underscore (e.g. "_pg_hba.conf_" is a single
# genuine italic span), so only the delimiters' word-adjacency is
# restricted, not the content charset -- a naive `_[^_]*_` would instead
# pair up literal underscores across completely unrelated words and
# corrupt the rest of the line's masking.
_MASK_ITALIC_RE = re.compile(r'(?<!\w)_(?!\s)(?:.+?)(?<!\s)_(?!\w)')
# Any AsciiDoc macro of the general "name:target[attrs]" (inline) or
# "name::target[attrs]" (block) shape -- xref:, link:, image:/image::,
# kbd:, btn:, pass:, footnote:, and anything else sharing this syntax --
# rather than enumerating macro names one at a time: a file/path mention
# inside a macro's target or attribute list (e.g. an image's alt text) is
# not plain prose. The bracket suffix is mandatory in AsciiDoc macro syntax,
# so greedy \S* backtracks correctly to find it (unlike a bare URL, where
# the trailing brackets are optional -- see _MASK_URL_RE).
_MASK_MACRO_RE = re.compile(r'\b[a-zA-Z][a-zA-Z0-9]*:{1,2}\S*\[[^\]]*\]')
_MASK_DOUBLE_ANGLE_RE = re.compile(r'<<[^>]*>>')
_MASK_URL_RE = re.compile(r'https?://[^\s\[]*(?:\[[^\]]*\])?')
# A run of 2+ ALL-CAPS words (e.g. "ALTER RESOURCE QUEUE") is this doc
# set's plain-text convention for a literal SQL command/object name kept
# untranslated by house style -- same "content is meant literally"
# signal ALL_CAPS_TERM_RE reads elsewhere in this file. It shows up
# unmarked-up (no code span) in :page-htmltitle:/:description: values,
# e.g. "Overview of the ALTER RESOURCE QUEUE SQL command", where a
# glossary term whose words happen to compose part of the command name
# (e.g. "resource queue" inside "ALTER RESOURCE QUEUE") would otherwise
# be flagged for not having its RU translation, even though the command
# name itself is correctly left in English on the RU side too.
_MASK_ALLCAPS_RUN_RE = re.compile(r'\b[A-Z][A-Z0-9]*(?:\s+[A-Z][A-Z0-9]*)+\b')

# Trailing noun for the "a/the X <noun>" family of checks below. Extended
# beyond file/folder/directory to script/archive: real usage across all
# four repos backs both ("_bin/yarn_ script", "_.har_ archive", "_tar.gz_
# archives" are the norm, with the `spark3-submit` script in docs-adh
# looking like a genuine, real miss rather than a different convention).
# "package" was tried too and dropped: unlike files/scripts/archives, an
# OS package *name* (`oidentd`, `tzdata`, `libpam-ldapd`) is consistently
# kept in backticks throughout this doc set, never italicized -- the same
# "different category, stays in code spans" pattern as systemd unit names
# and config parameter names excluded elsewhere in this check. A package
# *file*, when one is actually meant (e.g. "the _.deb_ package"), is still
# caught by the dotfile/extension checks, which are unaffected by this.
_FILE_NOUN_GROUP = r'(?:files?|folders?|directories|directory|scripts?|archives?)'

def _marked_alt(word_pattern: str) -> str:
    """The "*word*|`word`|_word_" alternation (bold, code span, italic, in
    that group order) shared by every marked-word regex below -- factored
    out since it's identical in all of them; callers differ only in what
    they wrap it with (a grammar-gated bare group, an ungated one, or none
    at all), which is why this only covers the marked forms."""
    return (
            r'\*(' + word_pattern + r')\*'
                                    r'|`(' + word_pattern + r')`'
                                                            r'|_(' + word_pattern + r')_'
    )


# Bare (no extension, no leading "/") directory/file basenames that are
# essentially never generic English words in this grammatical slot --
# unlike e.g. "log"/"data"/"config"/"cache"/"share"/"run", which are
# extremely common as generic descriptors ("a log file", "a data file")
# that don't refer to a literal directory of that name, these are deliberately
# excluded to keep the false-positive rate low. Found via a real "a *bin*
# folder" case in install_from_package.adoc-adjacent content, wrapped in
# bold instead of italics.
_BARE_DIR_BASENAMES = {"bin", "sbin", "etc", "lib", "tmp", "var", "opt", "src"}
_BARE_DIR_BASENAME_ALT = '|'.join(_BARE_DIR_BASENAMES)
# Unlike the extension/path checks, this one needs to see the CURRENT
# formatting around the word directly -- bold or a code span here is
# itself the wrong-formatting finding, not something to treat as already
# exempt the way it is for the rest of this check (a filename that's
# merely *also* bold elsewhere is fine; a directory basename that's
# *only* ever bold/code-spanned, never italicized, is not).
#
# Requires the "a/the X file/folder" construction: the grammar is what
# disambiguates a couple of these words from unrelated generic terms (a
# JS "var" declaration, an HTML `src` attribute, a `cp src dst` argument
# placeholder -- all real, confirmed via synthetic test cases like
# "Declare a `var` in JavaScript" and "Set the `src` attribute").
_BARE_NAME_MENTION_RE = re.compile(
    r'\b(?:a|an|the)\s+(?:' + _marked_alt(_BARE_DIR_BASENAME_ALT) + r'|(' + _BARE_DIR_BASENAME_ALT + r'))\s+'
    + _FILE_NOUN_GROUP + r'\b'
)
# Subset of the above that's safe to flag on bold/code-span alone, with no
# surrounding grammar required at all: these are essentially never generic
# English/programming terms in ANY context in this doc domain (unlike the
# excluded var/src/lib, see _BARE_NAME_MENTION_RE), so a deliberately
# emphasized mention anywhere is already a strong enough signal -- e.g.
# "(for example, `bin`)" referring back to an earlier "shell startup file"
# mention has no "a/the X folder" phrase in sight, but is the same intent
# as the italicized `.bashrc` case this whole check started from.
_BARE_DIR_BASENAMES_UNAMBIGUOUS = {"bin", "sbin", "etc", "tmp", "opt"}
_UNAMBIGUOUS_BASENAME_ALT = '|'.join(_BARE_DIR_BASENAMES_UNAMBIGUOUS)
_UNAMBIGUOUS_BASENAME_MARKED_RE = re.compile(_marked_alt(_UNAMBIGUOUS_BASENAME_ALT))

# Generalization of the whitelist above to any word, not just curated
# ones: a word with an internal underscore or slash (not leading/
# trailing) in the "a/the X file/folder" slot is very likely a real
# filename/relative path -- English essentially never uses a mid-word
# underscore or slash outside a technical identifier or path (unlike
# bare dictionary words), and a relative path with no leading "/" (e.g.
# "backup/adb") isn't covered by the absolute _ITALIC_DIR_PATH_RE check
# above. Hyphen was tried too and dropped: real hits on docs-adh turned
# out to be ordinary English compound adjectives ("a global-level file",
# "a zero-length file", "the first-level directory"), not filenames --
# underscore/slash alone had zero false positives across all four repos
# tested (the one common English "/" idiom, "and/or", doesn't realistically
# combine with "file/folder" as its object).
_COMPOUND_WORD = r'[A-Za-z0-9]+(?:[_/][A-Za-z0-9]+)+'
_COMPOUND_NAME_MENTION_RE = re.compile(
    r'\b(?:a|an|the)\s+(?:' + _marked_alt(_COMPOUND_WORD) + r'|(' + _COMPOUND_WORD + r'))\s+'
    + _FILE_NOUN_GROUP + r'\b'
)

# Word-content-agnostic: ANY word in a code span in the "a/the X
# file/folder" slot, whitelisted or not (e.g. "the `backup` folder") --
# the code-span formatting itself is the signal here, not the word.
# Deliberately restricted to code spans, not bold: a code span is
# essentially never used for plain prose emphasis in AsciiDoc (it's
# reserved for literal technical tokens), so one here is a strong signal
# the author meant a literal name, whereas bold commonly *is* used for
# ordinary emphasis on a descriptive adjective ("the *most important*
# file") -- bold stays limited to the curated/underscore checks above,
# which have their own evidence backing them, rather than every bold word
# in this slot.
#
# A camelCase match (an uppercase letter after the first character, e.g.
# `dataLogDir`/`dataDir`) is excluded in code: real Unix file/directory
# names in this doc set are essentially always lowercase, so camelCase is
# a strong signal of a config *parameter* name instead (confirmed via
# zookeeper/configure.adoc: "set up a dedicated disk for the `dataLogDir`
# directory" -- the same sentence separately calls it "the `dataLogDir`
# parameter", not a literal directory name -- same category as the
# `krb5.conf`-as-parameter case already excluded from the extension check).
_MARKED_WORD_BEFORE_FILE_RE = re.compile(
    r'\b(?:a|an|the)\s+`([\w./-]+)`\s+' + _FILE_NOUN_GROUP + r'\b'
)
# A captured word that is itself one of the trailing nouns (e.g. "the
# `directory` archive format") is a format/type descriptor, not a literal
# name -- pg_dump's own format options are named "custom"/"directory"/
# "tar"/"plain", and "the `directory` archive format" means "the archive
# format called directory", not a real directory (confirmed via
# docs-adpg's sql-dump.adoc: "Parallel dumps are only supported for the
# `directory` archive format", right after "the `custom` dump format" in
# the same paragraph -- same category as the package-name/parameter-name
# exclusions elsewhere in this check).
_GENERIC_NOUN_WORDS = {"file", "files", "folder", "folders", "directory", "directories", "script", "scripts", "archive", "archives"}

# Common shell/tool dotfiles: unlike the extension whitelist above (which
# matches "name.ext"), these are "." + name with nothing before the dot, so
# they need their own pattern. Also checked directly like the bare-basename
# check above rather than pre-exempting bold/code -- confirmed via a real
# "(for example, `.bashrc`)" case in install_from_package.adoc, inconsistent
# with every other .bashrc mention in this doc set, which is correctly
# italicized. Unlike extension matches such as `.service`/`.timer`, which
# turned up legitimate backtick use elsewhere as systemd unit names/config
# identifiers (not literal files to open), a dotfile mention is unambiguous.
#
# Deliberately a hardcoded list, not a generalized "a/the .<name>
# file/directory" pattern: tested that generalization empirically (zero
# hits, zero false positives, across all four repos), but a fully generic
# version would also match generic file-*type* mentions like "save it as
# a `.csv` file", which don't need italics (describing a format, same as
# "a JSON file" wouldn't) -- the same generic-vs-literal confusion that
# already produced false positives in the bare-basename and parameter-name
# checks above. A whitelist just needs an occasional one-line addition
# (as new real cases turn up) instead of carrying that silent risk.
_ITALIC_DOTFILES = ("bashrc", "bash_profile", "bash_login", "profile", "zshrc",
                    "vimrc", "gitconfig", "psqlrc", "pgpass", "npmrc", "editorconfig", "gitignore", "env",
                    "dockerignore", "eslintrc", "pylintrc", "htaccess", "htpasswd", "claude", "idea")
_DOTFILE_CORE = r'\.(?:' + '|'.join(_ITALIC_DOTFILES) + r')'
_DOTFILE_MENTION_RE = re.compile(_marked_alt(_DOTFILE_CORE) + r'|(?<!\w)(' + _DOTFILE_CORE + r')\b')


def _mask_non_prose_spans(line: str) -> str:
    """Like _mask_formatted_spans, but leaves bold/code/italic markers
    alone -- used ahead of _BARE_NAME_MENTION_RE, which needs to inspect
    those directly rather than have them pre-blanked out as "already
    fine"."""
    s = _MASK_MACRO_RE.sub(lambda m: ' ' * len(m.group(0)), line)
    s = _MASK_DOUBLE_ANGLE_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_URL_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    return s


def _mask_formatted_spans(line: str) -> str:
    """Blank out already-formatted or non-prose spans (code spans, bold,
    italics, bold-italics, AsciiDoc macros -- xref/link/image/etc., plus the
    `<<anchor,text>>` xref shorthand -- and bare URLs) with same-length
    whitespace, so a path/filename search afterwards only sees text still
    in plain, unformatted prose."""
    s = _MASK_BOLDITALIC_RE.sub(lambda m: ' ' * len(m.group(0)), line)
    s = _MASK_BOLD_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_CODE_SPAN_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_ITALIC_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_MACRO_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_DOUBLE_ANGLE_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_URL_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    return s


def _iter_prose_lines(lines):
    """Yield (lineno, line) for plain body-prose lines only -- skips
    delimited code/literal blocks, ////-comment blocks, whole tables (a
    plain "|"-cell's content can span several blank-line-separated
    paragraphs with no per-line "|" marker, so cell-by-cell tracking is
    unreliable -- the whole table is excluded instead), attribute lines,
    headings, and block titles/captions (none of these are italicized by
    convention, whatever they mention). Mirrors the skip logic in
    _check_translation_pair, kept separate to avoid touching that check's
    behavior."""
    in_code = None
    in_comment_block = False
    in_table = False
    for i, line in enumerate(lines, 1):
        if re.match(r'^////\s*$', line):
            in_comment_block = not in_comment_block
            continue
        if in_comment_block:
            continue
        if line.strip() == "|===":
            in_table = not in_table
            continue
        if in_table:
            continue
        delim = _code_delim_type(line)
        if delim:
            if in_code == delim:
                in_code = None
            elif in_code is None:
                in_code = delim
            continue
        if in_code:
            continue
        if _HEADING_RE.match(line):
            continue
        if _STRUCT_BLOCKTITLE_RE.match(line):
            continue
        if _is_skip_line(line):
            continue
        yield i, line


def _collect_marked_hits(pattern, text, matches):
    """Run one of the "bold|code|italic[|bare]" marked-word regexes built
    with _marked_alt (optionally plus a trailing bare-word group) against
    `text`, appending "word (kind, should be italic)" to `matches` for
    every non-italic hit. Shared by the four regex-based checks in
    check_pages_file_path_italics that all follow this same shape --
    _MARKED_WORD_BEFORE_FILE_RE is the odd one out (single group, always a
    code span) and stays inline."""
    for m in pattern.finditer(text):
        groups = m.groups()
        bold_w, code_w, italic_w = groups[0], groups[1], groups[2]
        bare_w = groups[3] if len(groups) > 3 else None
        if italic_w:
            continue  # already correctly italicized
        word = bold_w or code_w or bare_w
        if not word:
            continue
        kind = "bold" if bold_w else ("code span" if code_w else "unformatted")
        matches.append(f"{word} ({kind}, should be italic)")


def check_pages_file_path_italics() -> bool:
    """flags file names
    (by a curated config/unit-file extension whitelist), directory paths
    (by well-known absolute-path prefixes), bare directory/file basenames
    (see _BARE_DIR_BASENAMES), and common dotfiles (see _ITALIC_DOTFILES)
    mentioned in plain prose without the italics (`_..._`) this doc set's
    style guide requires for them. Deliberately narrow and heuristic -- see
    the regexes above for scope and reasoning."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = []
                for i, line in _iter_prose_lines(lines):
                    masked = _mask_formatted_spans(line)
                    matches = sorted(set(_ITALIC_FILE_EXT_RE.findall(masked) + _ITALIC_DIR_PATH_RE.findall(masked)))

                    lightly_masked = _mask_non_prose_spans(line)
                    _collect_marked_hits(_BARE_NAME_MENTION_RE, lightly_masked, matches)
                    _collect_marked_hits(_UNAMBIGUOUS_BASENAME_MARKED_RE, lightly_masked, matches)
                    _collect_marked_hits(_COMPOUND_NAME_MENTION_RE, lightly_masked, matches)
                    for m in _MARKED_WORD_BEFORE_FILE_RE.finditer(lightly_masked):
                        word = m.group(1)
                        if word.lower() in _GENERIC_NOUN_WORDS:
                            continue  # format/type descriptor, not a literal name
                        if not any(c.isupper() for c in word[1:]):  # skip camelCase parameter names
                            matches.append(f"{word} (code span, should be italic)")
                    _collect_marked_hits(_DOTFILE_MENTION_RE, lightly_masked, matches)

                    matches = sorted(set(matches))
                    if matches:
                        hits.append((i, line, matches))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, line, matches in hits:
                        print(f"  {_format_location(f, i)}: {', '.join(matches)}")
                        print(f"    {line}")
    if ok:
        print("OK: no un-italicized file/directory names found in pages.")
    else:
        print(f"\nTotal: {total_hits} line(s) with un-italicized file/directory names.")
    return ok


# --------------------------------------------------------------------------
# PAGES: no trailing period on a table cell's last sentence
# --------------------------------------------------------------------------

_ADMONITION_LABEL_RE = re.compile(r'^(?:NOTE|TIP|WARNING|IMPORTANT|CAUTION):\s')
_ADMONITION_BLOCK_RE = re.compile(r'^\[(?:NOTE|TIP|WARNING|IMPORTANT|CAUTION)\]\s*$')
_ADMONITION_NAME_RE = re.compile(r'^\[?(NOTE|TIP|WARNING|IMPORTANT|CAUTION)\b')
_A_CELL_START_RE = re.compile(r'^(\.\d+\+)?a\|')
# Broader than the shared _SKIP_TABLE_CELL_RE: also recognizes cell-format/
# alignment prefixes (^, <, >, ~, rowspan/colspan like "2.3+", combined
# forms like "^.^") seen on header cells (e.g. "^|Pros" in adb-to-adb/
# overview.adoc) that the shared regex doesn't match, so cell boundaries
# here don't go undetected just because a cell has an alignment prefix.
_TABLE_CELL_START_RE = re.compile(r'^(?:[.\d+<>^~a-z]{0,6})\|')


def _is_abbreviation_like(content: str) -> bool:
    """A single space-free token ending in a period (`Мин.`, `e.g.`, `etc.`)
    reads as an abbreviation, not a full sentence -- the period there is
    part of the abbreviation, not the sentence-final punctuation the style
    rule is actually about (found via the `Мин.`/`Макс.` column headers in
    data_encryption.adoc)."""
    return content.endswith('.') and ' ' not in content.rstrip('.')


# A full, otherwise-compliant sentence ending in one of these keeps its
# period even at the end of a cell, since the period belongs to the
# trailing abbreviation, not the sentence (e.g. "...the Global Deadlock
# Detector process, etc." in db-schemas/db.adoc -- other rows in the same
# table correctly drop the period, only this one doesn't, because it ends
# in "etc."). Russian abbreviates the same way sometimes ("и т.д.") but not
# always (the RU counterpart of that same row spells it out as "и так
# далее" instead, with no trailing period at all).
_TRAILING_ABBREVS = ("etc.", "e.g.", "i.e.", "и т.д.", "т.д.", "и т.п.", "т.п.", "и др.")


def _ends_with_known_abbreviation(content: str) -> bool:
    lowered = content.rstrip().lower()
    return any(lowered.endswith(ab) for ab in _TRAILING_ABBREVS)


def _is_period_violation(content: str) -> bool:
    return (content.endswith('.')
            and not _is_abbreviation_like(content)
            and not _ends_with_known_abbreviation(content))


def _looks_sentence_terminated(content: str) -> bool:
    """True if `content` ends the way a finished sentence does. Used the
    other way round from the main rule: the prose *before* a trailing
    NOTE in a cell is mid-cell text, so it *should* end this way."""
    c = content.rstrip()
    return c.endswith('...') or c.endswith(('.', '!', '?', ':', '…'))


def check_pages_table_cell_periods() -> bool:
    """Require the last sentence of a plain table cell to omit its period.
    Lists, admonitions, and standalone abbreviations are exempt. Prose before
    a trailing admonition must instead end with sentence punctuation, except
    for short labels. Cell boundaries are found by lookahead because blank
    lines may separate paragraphs within a cell. Multiple bare `|` cells on
    one physical line are supported; styled cells occupy the rest of it."""
    ok = True
    total_period = 0
    total_no_period = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = []
                in_table = False
                in_admonition_block = False
                cell_exempt = False
                # prose before the first admonition of the current cell, and
                # whether any real prose has appeared after it (in which case
                # the admonition wasn't the cell's tail after all).
                last_prose = None
                pre_admonition_prose = None
                prose_after_admonition = False
                n = len(lines)

                def flush_pre_admonition():
                    if pre_admonition_prose and not prose_after_admonition:
                        lineno, text, label = pre_admonition_prose
                        if len(text.split()) >= 3 and not _looks_sentence_terminated(text):
                            hits.append((lineno, text, "no-period", label))

                for i, line in enumerate(lines):
                    stripped = line.strip()
                    if stripped == "|===":
                        flush_pre_admonition()
                        in_table = not in_table
                        in_admonition_block = cell_exempt = prose_after_admonition = False
                        last_prose = pre_admonition_prose = None
                        continue
                    if not in_table:
                        continue

                    is_cell_start = _TABLE_CELL_START_RE.match(line) is not None
                    if is_cell_start:
                        flush_pre_admonition()
                        in_admonition_block = cell_exempt = prose_after_admonition = False
                        last_prose = pre_admonition_prose = None

                    if stripped == "" or stripped.startswith("//"):
                        continue

                    if stripped == "====":
                        in_admonition_block = not in_admonition_block
                        if in_admonition_block:
                            cell_exempt = True
                        continue
                    if in_admonition_block:
                        continue

                    is_admonition = bool(_ADMONITION_LABEL_RE.match(stripped)
                                         or _ADMONITION_BLOCK_RE.match(stripped))
                    if is_admonition or _STRUCT_LIST_MARKER_RE.match(stripped):
                        cell_exempt = True
                    if is_admonition and pre_admonition_prose is None and last_prose is not None:
                        name_m = _ADMONITION_NAME_RE.match(stripped)
                        pre_admonition_prose = (*last_prose,
                                                name_m.group(1) if name_m else "admonition")

                    # Track the last plain-prose line of the cell (for the
                    # missing-period-before-a-trailing-NOTE check).
                    prose = stripped
                    if is_cell_start:
                        prose = line[_TABLE_CELL_START_RE.match(line).end():].strip()
                    is_structural = (is_admonition
                                     or _STRUCT_BLOCKTITLE_RE.match(stripped)
                                     or _STRUCT_LIST_MARKER_RE.match(stripped))
                    if prose and not is_structural:
                        if pre_admonition_prose is not None:
                            prose_after_admonition = True
                        else:
                            last_prose = (i + 1, prose)

                    j = i + 1
                    while j < n and (lines[j].strip() == "" or lines[j].strip().startswith("//")):
                        j += 1
                    next_line = lines[j] if j < n else "|==="
                    is_last_of_cell = (
                            next_line.strip() == "|==="
                            or _TABLE_CELL_START_RE.match(next_line) is not None
                    )
                    if not is_last_of_cell or cell_exempt:
                        continue

                    if is_cell_start and "|" in line[1:] and not _A_CELL_START_RE.match(line):
                        segments = line.split("|")[1:]  # leading "|" -> segments[0] is the first cell
                        for seg in segments[:-1]:
                            content = seg.strip()
                            if _is_period_violation(content):
                                hits.append((i + 1, content, "period", None))
                        content = segments[-1].strip()
                    else:
                        content = stripped
                        if is_cell_start:
                            m = _TABLE_CELL_START_RE.match(line)
                            content = line[m.end():].strip()

                    if _is_period_violation(content):
                        hits.append((i + 1, content if is_cell_start else line, "period", None))

                flush_pre_admonition()

                if hits:
                    ok = False
                    total_period += sum(1 for h in hits if h[2] == "period")
                    total_no_period += sum(1 for h in hits if h[2] == "no-period")
                    print(f"FILE     {_format_path(f)}")
                    for lineno, text, kind, label in sorted(hits, key=lambda h: (h[0], str(h[1]))):
                        text = text.strip() if isinstance(text, str) else text
                        prefix = f"NO PERIOD before a trailing {label} -- " if kind == "no-period" else ""
                        print(f"  {_format_location(f, lineno)}: {prefix}{text}")

    if ok:
        print("OK: table cell punctuation is consistent.")
    else:
        parts = []
        if total_period:
            parts.append(f"{total_period} ending with a period")
        if total_no_period:
            parts.append(f"{total_no_period} missing a period before a trailing admonition")
        print(f"\nTotal: {', '.join(parts)}.")
    return ok


_CURLY_QUOTE_RE = re.compile(r'[‘’“”]')


def check_pages_no_curly_quotes() -> bool:
    """house style
    requires straight quotes everywhere -- `'` for an apostrophe/single
    quote, `"` for a double quote -- in both en/ and ru/. Curly quotes
    (`' ' " "`) usually creep in from pasting out of Word or a smart-quote
    editor, so this scans pages/partials in both languages the same shape
    as check_pages_no_unicode_dashes."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = list(_first_match_hits(lines, _CURLY_QUOTE_RE))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, col, l in hits:
                        print(f"  {_format_location(f, i, col)}: {l}")
    if ok:
        print("OK: no curly quote characters (‘ ’ “ ”) found in pages.")
    else:
        print(f"\nTotal: {total_hits} line(s) with curly quote characters.")
    return ok


_COPYRIGHT_SYMBOL_RE = re.compile(r'[©®™]')


def check_pages_no_copyright_symbols() -> bool:
    """house style
    drops ©/®/™ even for real trademarks -- write `Hive` instead of
    `Hive®`. Scans pages/partials in both languages, same shape as
    check_pages_no_unicode_dashes."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = list(_first_match_hits(lines, _COPYRIGHT_SYMBOL_RE))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, col, l in hits:
                        print(f"  {_format_location(f, i, col)}: {l}")
    if ok:
        print("OK: no ©/®/™ characters found in pages.")
    else:
        print(f"\nTotal: {total_hits} line(s) with ©/®/™ characters.")
    return ok


# Order used in MISSING reports.
_REQUIRED_PAGE_ATTRS = ("page-productlogo", "page-htmltitle", "description")


def _collect_page_attrs(file, root, lang_module_roots, lang):
    """Collect attributes from a page and its recursively included content,
    honoring tag selections on every include."""
    attrs = {}
    for included_file, only_lines in _collect_include_partials(
            file, root, lang_module_roots, lang):
        lines = _read_lines(included_file)
        if lines is None:
            continue
        if only_lines is not None:
            lines = [line for lineno, line in enumerate(lines, 1)
                     if lineno in only_lines]
        attrs.update(_collect_doc_attrs(lines))
    return attrs


def check_pages_required_attrs() -> bool:
    """every
    documentation page needs a product logo and title/description meta
    tags -- set via the `:page-productlogo:`, `:page-htmltitle:`, and
    `:description:` page attributes (SEO recommendations for texts).
    Attributes may be defined anywhere in the page or in its recursively
    included content, restricted to the lines selected by include tags.
    partials/ are excluded as standalone scan targets -- they're not
    standalone pages and carry no metadata of their own."""
    ok = True
    total_hits = 0
    modules = list(module_roots())
    for lang, lang_module_roots in (
            ("en", {name: en_root for name, en_root, _ in modules}),
            ("ru", {name: ru_root for name, _, ru_root in modules})):
        for root in lang_module_roots.values():
            for f in _iter_files(root / "pages", ".adoc"):
                if not _page_allowed(f):
                    continue
                if _read_lines(f) is None:
                    continue
                attrs = _collect_page_attrs(f, root, lang_module_roots, lang)
                missing = [a for a in _REQUIRED_PAGE_ATTRS if a not in attrs]
                if missing:
                    ok = False
                    total_hits += 1
                    print(f"MISSING  {_format_path(f)}  ({', '.join(missing)})")
    if ok:
        print("OK: every page defines :page-productlogo:, "
              ":page-htmltitle:, and :description:.")
    else:
        print(f"\nTotal: {total_hits} page(s) missing required attributes.")
    return ok


def check_pages_heading_no_period() -> bool:
    """house style
    says "Do not use a dot at the end of headers." Reuses _HEADING_ID_RE,
    the same heading-line pattern _heading_autoids works from -- any
    heading level counts, not just H1-H3 (the guide's old three-level
    cap is gone; any number of levels is fine now). Scans pages/partials
    in both languages, same shape as check_pages_no_unicode_dashes."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = []
                for i, l in enumerate(lines, 1):
                    m = _HEADING_ID_RE.match(l)
                    if m and m.group(1).endswith('.'):
                        hits.append((i, l))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, l in hits:
                        print(f"  {_format_location(f, i)}: {l}")
    if ok:
        print("OK: no heading ends with a period.")
    else:
        print(f"\nTotal: {total_hits} heading(s) ending with a period.")
    return ok


def check_pages_heading_no_markup() -> bool:
    """house style
    says "Do not use links in headers" and "Do not use any font styles in
    headers" -- two rules folded into one check since they're both
    "a heading's title text carries no markup at all", caught the same
    way. Any heading level counts, not just H1-H3 (the guide's old
    three-level cap is gone; any number of levels is fine now). Reuses
    _mask_formatted_spans (the same masking check_pages_file_path_italics
    and check_pages_table_cell_periods trust to blank out bold/italic/
    code spans, xref:/link:/image:-style macros, the `<<anchor,text>>`
    shorthand, and bare URLs): if masking changes a heading's title text,
    something in it was markup. Scans pages/partials in both languages,
    same shape as check_pages_no_unicode_dashes."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = []
                for i, l in enumerate(lines, 1):
                    m = _HEADING_ID_RE.match(l)
                    if m and _mask_formatted_spans(m.group(1)) != m.group(1):
                        hits.append((i, l))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, l in hits:
                        print(f"  {_format_location(f, i)}: {l}")
    if ok:
        print("OK: no heading carries font styles or links.")
    else:
        print(f"\nTotal: {total_hits} heading(s) with font styles or links.")
    return ok


# Splits a compact row on "|" the way check_pages_table_cell_periods does,
# except an escaped `\|` (a literal pipe *inside* a cell, e.g. a regex
# reference table documenting the `|` alternation operator) is not a cell
# delimiter -- found via a real cell in config-object.adoc whose content
# is exactly `\|`, which a plain line.split("|") tears in two, leaving an
# empty trailing segment that isn't actually empty at all.
_UNESCAPED_PIPE_RE = re.compile(r'(?<!\\)\|')


def check_pages_table_empty_cells() -> bool:
    """Report cells with no non-whitespace content from their start through
    the next cell or table end. Comments and blank lines do not make content.
    Compact rows split on unescaped pipes in bare cells; styled cells own the
    rest of their line."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = []
                in_table = False
                cell_buffer = None
                cell_start_line = None

                def flush_cell():
                    if cell_buffer is not None and not cell_buffer.strip():
                        hits.append(cell_start_line)

                for i, line in enumerate(lines):
                    stripped = line.strip()
                    if stripped == "|===":
                        flush_cell()
                        in_table = not in_table
                        cell_buffer = cell_start_line = None
                        continue
                    if not in_table:
                        continue

                    is_cell_start = _TABLE_CELL_START_RE.match(line) is not None
                    if is_cell_start:
                        flush_cell()
                        if _UNESCAPED_PIPE_RE.search(line[1:]) and not _A_CELL_START_RE.match(line):
                            segments = _UNESCAPED_PIPE_RE.split(line)[1:]
                            for seg in segments[:-1]:
                                if not seg.strip():
                                    hits.append(i + 1)
                            cell_buffer = segments[-1]
                        else:
                            m = _TABLE_CELL_START_RE.match(line)
                            cell_buffer = line[m.end():]
                        cell_start_line = i + 1
                        continue

                    if cell_buffer is None or stripped.startswith("//"):
                        continue
                    cell_buffer += " " + line

                flush_cell()

                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for lineno in sorted(hits):
                        print(f"  {_format_location(f, lineno)}: {lines[lineno - 1].rstrip()}")
    if ok:
        print("OK: no empty table cells found.")
    else:
        print(f"\nTotal: {total_hits} empty table cell(s).")
    return ok


_TABLE_HEADER_ATTR_RE = re.compile(r'options\s*=\s*"?[\w,]*\bheader\b[\w,]*"?|%header\b')
_TABLE_NOHEADER_ATTR_RE = re.compile(r'options\s*=\s*"?[\w,]*\bnoheader\b[\w,]*"?|%noheader\b')


_TABLE_COLS_ATTR_RE = re.compile(r'\bcols\s*=\s*(?:"([^"]*)"|([^\s,\]]+))')
_COLS_MULTIPLIER_RE = re.compile(r'\s*(\d+)\s*\*')


def _declared_column_count(attrs: str):
    """How many columns a block-attribute line declares via `cols=`
    (`"1"`, `"1a"`, `"3*"` = 3, `"2,5,3"`, `"1;1"`), or None when there is
    no cols= (the count is then implicit in the rows)."""
    m = _TABLE_COLS_ATTR_RE.search(attrs)
    if not m:
        return None
    spec = m.group(1) if m.group(1) is not None else m.group(2)
    total = 0
    for token in re.split(r"[,;]", spec):
        if not token.strip():
            continue
        mm = _COLS_MULTIPLIER_RE.match(token)
        total += int(mm.group(1)) if mm else 1
    return total or None


def _scan_table_headers(line_stream):
    """Return (source_file, source_lineno) openings of tables without headers."""
    lines = list(line_stream)
    n = len(lines)
    hits = []
    in_table = False
    pending_attrs = []
    table_start = None
    has_header = False
    for i, (source_file, source_lineno, line) in enumerate(lines):
        stripped = line.strip()
        if stripped == "|===":
            if not in_table:
                in_table = True
                table_start = (source_file, source_lineno)
                attrs = " ".join(pending_attrs)
                explicit_header = bool(attrs and _TABLE_HEADER_ATTR_RE.search(attrs))
                explicit_noheader = bool(attrs and _TABLE_NOHEADER_ATTR_RE.search(attrs))
                if attrs and _declared_column_count(attrs) == 1:
                    has_header = True   # one column: nothing for a header to label
                elif explicit_noheader:
                    has_header = False
                elif explicit_header:
                    has_header = True
                else:
                    first = lines[i + 1][2].strip() if i + 1 < n else ""
                    second = lines[i + 2][2].strip() if i + 2 < n else None
                    has_header = bool(first) and first != "|===" and second == ""
            else:
                in_table = False
                if not has_header:
                    hits.append(table_start)
            pending_attrs = []
            continue
        if in_table:
            continue
        if _BLOCK_ATTR_LINE_RE.match(line):
            pending_attrs.append(line)
            continue
        if _STRUCT_BLOCKTITLE_RE.match(line):
            continue
        pending_attrs = []
    return hits


def check_pages_table_header() -> bool:
    """Require table headers using Asciidoctor's header rules. Explicit
    header/noheader options take precedence; otherwise the first row is an
    implicit header only when it occupies one line followed by a blank line.
    Consecutive attribute lines apply to the table, with an optional title
    between them and `|===`; a blank line breaks that association. Tables
    explicitly declared with one column are exempt. Includes are flattened so
    tables may span file boundaries. Unreached partials are checked standalone.
    This deliberately simple parser does not track source blocks or model spans
    and column mismatches."""
    ok = True
    total_hits = 0
    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}

    for lang, lang_module_roots in (("en", en_module_roots), ("ru", ru_module_roots)):
        own_name = _own_component_name(lang)
        visited = set()
        for root in lang_module_roots.values():
            for page in _iter_files(root / "pages", ".adoc"):
                if not _page_allowed(page):
                    continue
                stream = _flatten_delimiter_lines(page, root, lang_module_roots, lang, own_name, [], visited)
                hits = _scan_table_headers(stream)
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(page)}")
                    for source_file, source_lineno in hits:
                        included = "" if source_file == page else f"  (included from {_format_path(page)})"
                        print(f"  {_format_location(source_file, source_lineno)}: table has no header row{included}")

        for root in lang_module_roots.values():
            for partial in _iter_files(root / "partials", ".adoc"):
                if partial in visited or not _page_allowed(partial):
                    continue
                stream = _flatten_delimiter_lines(partial, root, lang_module_roots, lang, own_name, [], visited)
                hits = _scan_table_headers(stream)
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(partial)}  (not reached by any page's includes -- checked standalone)")
                    for source_file, source_lineno in hits:
                        included = "" if source_file == partial else f"  (included from {_format_path(partial)})"
                        print(f"  {_format_location(source_file, source_lineno)}: table has no header row{included}")
    if ok:
        print("OK: every table declares a header row.")
    else:
        print(f"\nTotal: {total_hits} table(s) with no header row.")
    return ok


_SHELL_BLOCK_DELIM_RE = re.compile(r'^-{4,}\s*$')
_SHELL_BLOCK_ATTR_RE = re.compile(r'^(?:[adehlmsv]\|)?\[([^\]]*)\]\s*$')
_SHELL_BLOCK_LANG_RE = re.compile(r'\bsource\s*,\s*([\w+-]+)')


def check_pages_shell_block_lang() -> bool:
    """Check both directions of the console-block convention: `$`-prompted
    `----` blocks need `[source,console]`, and console blocks should start
    with `$`. The latter is a noisy review list, not a zero-false-positive
    gate. Leading-backslash psql meta-commands are exempt. Literal `....`
    blocks are out of scope. Table-cell style prefixes on attribute lines
    are accepted; a blank line separates attributes from the block."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                n = len(lines)
                hits = []
                pending_attrs = []
                i = 0
                while i < n:
                    line = lines[i]
                    m_attr = _SHELL_BLOCK_ATTR_RE.match(line)
                    if m_attr:
                        pending_attrs.append(m_attr.group(1))
                        i += 1
                        continue
                    if _STRUCT_BLOCKTITLE_RE.match(line):
                        i += 1
                        continue
                    if line.strip() == "":
                        pending_attrs = []
                        i += 1
                        continue
                    if _SHELL_BLOCK_DELIM_RE.match(line):
                        delim = line.strip()
                        close = None
                        k = i + 1
                        while k < n:
                            if lines[k].strip() == delim:
                                close = k
                                break
                            k += 1
                        first_content = lines[i + 1].strip() if i + 1 < n else ""
                        attrs = " ".join(pending_attrs)
                        lang_m = _SHELL_BLOCK_LANG_RE.search(attrs)
                        lang = lang_m.group(1) if lang_m else None
                        if first_content.startswith("$ "):
                            if lang is None:
                                hits.append((i + 1, "shell-prompt block has no [source,console]"))
                            elif lang != "console":
                                hits.append((i + 1, f"shell-prompt block uses [source,{lang}], not [source,console]"))
                        elif lang == "console" and not first_content.startswith("\\"):
                            hits.append((i + 1, "[source,console] block doesn't start with a $ prompt"))
                        pending_attrs = []
                        i = (close + 1) if close is not None else (i + 1)
                        continue
                    pending_attrs = []
                    i += 1
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for lineno, msg in hits:
                        print(f"  {_format_location(f, lineno)}: {msg}")
    if ok:
        print("OK: every shell-prompt source block uses [source,console].")
    else:
        print(f"\nTotal: {total_hits} shell-prompt block(s) not tagged [source,console].")
    return ok


# --------------------------------------------------------------------------
# PAGES: glossary terminology consistency
# --------------------------------------------------------------------------

def _glossary_entry_ru_count(entry, ru_line: str) -> int:
    """How many distinct translated mentions of the term `ru_line` can be
    credited with, using the entry's best-fitting accepted pattern. For one
    pattern that's the least frequent of its required stem regexes (see
    _compile_glossary_pattern) -- a two-token pattern like "ресурсн<>
    очеред<>" is credited once per (ресурсн, очеред) pair the line can
    form, i.e. min of the two counts; across the entry's alternative
    patterns the best (max) such count wins. 0 means no pattern matched at
    all. Each pattern comes straight from a glossary row's ru_pattern
    column, so there's no guessing here: a stem token's boundary was chosen
    by whoever authored the glossary, not inferred at match time."""
    best = 0
    for pattern in entry["patterns"]:
        counts = [len(regex.findall(ru_line)) for regex in pattern]
        if counts:
            best = max(best, min(counts))
    return best


def _build_glossary_term_re(glossary):
    """One alternation of every glossary key, longest-first so a multi-word
    key (e.g. "master host") wins over a shorter key that's one of its words
    (e.g. "host") when both would otherwise match at the same position --
    same leftmost-longest ordering trick check_pages_file_path_italics's
    regexes use."""
    if not glossary:
        return None
    keys = sorted(glossary, key=len, reverse=True)
    return re.compile(r'\b(?:' + '|'.join(re.escape(k) for k in keys) + r')\b', re.IGNORECASE)


def _check_terminology_pair(en_file: Path, ru_file: Path, term_re, glossary, report_header):
    """Returns the number of glossary mismatches flagged. Walks EN/RU by
    line index -- same positional alignment _check_translation_pair uses --
    so it carries the same known limitation: if the two files have drifted
    out of line-parity, a matched EN line can end up checked against the
    wrong RU line.

    A term is flagged when its accepted RU translation turns up on the
    aligned line fewer times than the EN term itself does: 0 of any is the
    plain "wrong/missing translation" case, and N-of-fewer-than-N catches
    an EN line that repeats a term (or packs several different glossary
    terms in) where the RU side only translated some of the mentions.
    Because Russian routinely avoids repeating a noun (a pronoun, ellipsis,
    or "тот же" stands in), the repeat case can misfire -- it stays on the
    same "beta, review list" footing as the rest of this check."""
    en_lines = _read_lines(en_file)
    ru_lines = _read_lines(ru_file)
    if en_lines is None or ru_lines is None:
        return 0
    n = min(len(en_lines), len(ru_lines))

    in_code = None
    in_comment_block = False
    in_cell = False
    header_printed = False
    finding_count = 0

    def ensure_header():
        nonlocal header_printed
        if not header_printed:
            report_header(ru_file)
            header_printed = True

    for i in range(n):
        en_line = en_lines[i]
        ru_line = ru_lines[i]
        lineno = i + 1

        if re.match(r'^////\s*$', en_line):
            in_comment_block = not in_comment_block
            continue
        if in_comment_block:
            continue

        delim = _code_delim_type(en_line)
        if delim:
            if in_code == delim:
                in_code = None
            elif in_code is None:
                in_code = delim
            continue
        if in_code:
            continue

        if en_line.startswith("|==="):
            in_cell = False
        elif re.match(r'^(\.\d+\+)?a\|', en_line):
            in_cell = True
        elif _SKIP_TABLE_CELL_RE.match(en_line):
            in_cell = False
        elif in_cell:
            continue

        attr_m = _PROSE_ATTR_RE.match(en_line)
        if attr_m:
            en_text = attr_m.group(2)
            ru_attr_m = _PROSE_ATTR_RE.match(ru_line)
            ru_text = ru_attr_m.group(2) if ru_attr_m else ru_line
        elif _is_skip_line(en_line):
            continue
        else:
            en_text = en_line
            ru_text = ru_line

        masked_en = _mask_code_and_links(en_text)
        masked_en = _MASK_ALLCAPS_RUN_RE.sub(lambda m: ' ' * len(m.group(0)), masked_en)
        en_counts = Counter(m.group(0).lower() for m in term_re.finditer(masked_en))
        if not en_counts:
            continue

        for key in sorted(en_counts):
            entry = glossary[key]
            en_count = en_counts[key]
            ru_count = _glossary_entry_ru_count(entry, ru_text)
            if ru_count >= en_count:
                continue
            ensure_header()
            finding_count += 1
            forms = ", ".join(f"'{f}'" for f in sorted(entry["ru_display"]))
            if ru_count == 0:
                print(f"  MISMATCH  {_format_location(ru_file, lineno)}: term '{key}' -- expected one of [{forms}], not found")
            else:
                print(f"  MISMATCH  {_format_location(ru_file, lineno)}: term '{key}' -- appears {en_count}x on the EN line "
                      f"but a translation from [{forms}] is present only {ru_count}x")
            print(f"    EN: {en_text}")
            print(f"    RU: {ru_text}")

    return finding_count


def check_pages_terminology() -> bool:
    """Compare EN glossary-term counts with accepted RU translation counts
    on aligned lines. Glossary `ru_pattern` tokens define matches: `word<>`
    accepts suffixes, bare `word` is exact, and all tokens may appear in any
    order. Rows sharing an EN term provide alternative patterns. The count
    comparison is heuristic and favors fewer false positives over catching
    every omitted repetition. Rows sharing an EN term in the winning source
    provide alternative patterns. Requires explicit --glossary paths or a local
    *-glossary.psv file."""
    if not GLOSSARY:
        _usage_error("error: 'check terms' needs a glossary -- pass --glossary PATH "
                     "(no *-glossary.psv in the current directory to default to)")

    term_re = _build_glossary_term_re(GLOSSARY)
    ok = True
    total_hits = 0

    def report_header(ru_file):
        nonlocal ok
        ok = False
        print(f"FILE     {_format_path(ru_file)}")

    for _, en_root, ru_root in module_roots():
        for subdir in ("pages", "partials"):
            for en_file in _iter_files(en_root / subdir, ".adoc"):
                if not _page_allowed(en_file):
                    continue
                rel = en_file.relative_to(en_root)
                ru_file = ru_root / rel
                if not ru_file.is_file():
                    continue
                total_hits += _check_terminology_pair(en_file, ru_file, term_re, GLOSSARY, report_header)

    if ok:
        print("OK: no glossary terminology mismatches found.")
    else:
        print(f"\nTotal: {total_hits} terminology mismatch(es).")
    return ok


# --------------------------------------------------------------------------
# PAGES: Latin/Cyrillic homoglyph mix-ups in ru/ prose
# --------------------------------------------------------------------------

_LATIN_LETTER_RE = re.compile(r'[A-Za-z]')
_HOMOGLYPH_WORD_TOKEN_RE = re.compile(r'[A-Za-zЀ-ӿ]+')
# The four Cyrillic/Latin lowercase pairs that are near-perfect visual
# homoglyphs AND happen to double as real one-letter Russian words
# (а "and/but", о "about", с "with", у "at/by") -- a standalone single
# Latin letter matching one of these in ru/ prose is almost certainly the
# wrong script for that letter, found via a real typo: "взаимодействия c
# каждой" with a Latin "c" instead of Cyrillic "с". A mixed-script *word*
# (see below) can't catch this case since it's a lone character, not part
# of a longer token.
#
# Requires real word boundaries on both sides -- not just "not a letter"
# but specifically not a letter *or* a hyphen -- since a hyphenated
# identifier can otherwise leave a bare single letter as its own
# "word" (e.g. "gcc-c++", "xerces-c-devel", real package names in
# software_requirements.adoc, both false positives without this).
#
# Deliberately lowercase-only: uppercase "C" collided for real with "the
# C language" (e.g. "языках, отличных от SQL и C" in udf.adoc, a
# UDF/C-function doc) -- а/о/у have no equivalent common uppercase
# standalone-letter meaning in this doc set, but dropping all four
# uppercase forms uniformly is simpler and safer than special-casing just
# "C" (also sidesteps "С" starting a sentence, e.g. a "С уважением"-style
# closing, which would otherwise need its own carve-out).
_HOMOGLYPH_STANDALONE_LETTER_RE = re.compile(r'(?<![\w-])([aocy])(?![\w-])')


def _mask_code_and_links(line: str) -> str:
    """Blank out code spans, bold-italic UI-element quotes, AsciiDoc
    macros, `<<anchor,text>>` xrefs, and URLs -- legitimately pure-Latin
    technical content -- while leaving plain bold/italic *text* in place,
    since ordinarily-emphasized prose still needs to be checked for
    homoglyphs (unlike the italics check's masking, which treats all
    bold/italic as already-handled and blanks it too).
    Bold-italic (`*_..._*`) specifically is excluded here because this
    doc family uses it for verbatim third-party UI strings kept in
    English by convention (e.g. DBeaver's own "*_Connect to a database_*"
    dialog title) -- real prose typos never occur inside that quoting
    convention, confirmed via false positives on exactly those two real
    cases."""
    s = _MASK_BOLDITALIC_RE.sub(lambda m: ' ' * len(m.group(0)), line)
    s = _MASK_CODE_SPAN_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_MACRO_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_DOUBLE_ANGLE_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    s = _MASK_URL_RE.sub(lambda m: ' ' * len(m.group(0)), s)
    return s


def _find_homoglyph_hits(masked: str):
    """Shared scan step: run the mixed-script-word and standalone-letter
    homoglyph patterns against an already-masked line/value, returning a
    list of (col, tok) hits. Factored out so the same logic applies both
    to ordinary prose lines and to the :description:/:page-htmltitle:
    attribute values (see check_pages_ru_latin_homoglyphs), which carry
    real rendered Russian prose despite being skipped by
    _iter_prose_lines as structural attribute lines."""
    found = []
    for m in _HOMOGLYPH_WORD_TOKEN_RE.finditer(masked):
        tok = m.group(0)
        if len(tok) > 1 and CYRILLIC_RE.search(tok) and _LATIN_LETTER_RE.search(tok):
            found.append((m.start() + 1, tok))
    for m in _HOMOGLYPH_STANDALONE_LETTER_RE.finditer(masked):
        start, end = m.start(1), m.end(1)
        if start > 0 and end < len(masked) and masked[start - 1] == '(' and masked[end] == ')':
            continue
        if start == 0 and re.match(r'\s*\|', masked[end:]):
            continue
        found.append((start + 1, m.group(1)))
    return found


def check_pages_ru_latin_homoglyphs() -> bool:
    """Flag likely Latin homoglyphs in RU prose: words mixing Cyrillic and
    Latin letters, and standalone Latin letters used as Cyrillic one-letter
    words. Hyphenated single-script terms remain separate tokens. Structural
    content is skipped by _iter_prose_lines; inline code, macros, xrefs, and
    URLs are masked before matching."""
    ok = True
    total_hits = 0
    for _, _, ru_root in module_roots():
        for f in list(_iter_files(ru_root / "pages", ".adoc")) + list(_iter_files(ru_root / "partials", ".adoc")):
            if not _page_allowed(f):
                continue
            lines = _read_lines(f)
            if lines is None:
                continue
            hits = []
            for i, line in _iter_prose_lines(lines):
                masked = _mask_code_and_links(line)
                for col, tok in _find_homoglyph_hits(masked):
                    hits.append((i, col, tok, line))
            # _iter_prose_lines skips all ":"-prefixed attribute lines as
            # structural, but :description:/:page-htmltitle: carry real
            # Russian prose that renders into the page's <meta
            # description>/<title> -- scan just their values here (offset
            # by the prefix length) so a homoglyph typo there isn't missed.
            for i, line in enumerate(lines, 1):
                attr_m = _PROSE_ATTR_RE.match(line)
                if not attr_m:
                    continue
                value = attr_m.group(2)
                offset = attr_m.start(2)
                masked = _mask_code_and_links(value)
                for col, tok in _find_homoglyph_hits(masked):
                    hits.append((i, offset + col, tok, line))
            if hits:
                ok = False
                total_hits += len(hits)
                print(f"FILE     {_format_path(f)}")
                for i, col, tok, line in hits:
                    print(f"  {_format_location(f, i, col)}: {tok!r}")
                    print(f"    {line}")
    if ok:
        print("OK: no Latin/Cyrillic homoglyph mix-ups found in ru/ pages.")
    else:
        print(f"\nTotal: {total_hits} homoglyph hit(s).")
    return ok


# --------------------------------------------------------------------------
# LINKS: external URL health
# --------------------------------------------------------------------------
#
# The one check in this file that touches the network: every http(s) link in
# pages/ and partials/ is fetched and its status classified (404, redirect,
# unreachable host, ...). Because it is slow, non-deterministic, and needs
# connectivity, it only ever runs on an explicit `check links`. Findings are
# advisory (marked [beta]): a link that 403s a
# datacenter IP or times out from a CI box is far more often the network in
# between than a genuinely dead page, so only a hard 404/410 (or an NXDOMAIN
# host) is counted as a failure; everything else is reported for a human to
# eyeball, and a footer spells out why a "could not verify" list is expected.

# Knobs, set from argv by _configure_links_from_args (same module-global
# pattern as EXTERNAL_COMPONENTS / GLOSSARY). Defaults chosen so a bare
# `check links` just works.
LINK_TIMEOUT = 10.0
LINK_OFFLINE = False
LINK_ALLOW_DOMAINS = set()
# Hosts that are this project's own family of sites. ST10 still wants a new
# tab (`^`) on a link to them, but not `opts=nofollow`: nofollow withholds
# SEO weight from *other* sites, which is the opposite of what an author
# wants for a link between the product's own docs and its sister sites.
# Suffix-matched (subdomains included). --nofollow-exempt HOST adds to the
# list; `--nofollow-exempt none` empties it.
DEFAULT_NOFOLLOW_EXEMPT_HOSTS = frozenset({"greengagedb.org", "arenadata.io"})
NOFOLLOW_EXEMPT_HOSTS = set(DEFAULT_NOFOLLOW_EXEMPT_HOSTS)
LINK_CACHE_PATH = None          # off by default; --link-cache PATH opts in
LINK_INSECURE = False           # skip TLS verification without the per-run note
LINK_SHOW_UNVERIFIED = False    # also list the server-said-no links (403/429/5xx)
LINK_MAX_WORKERS = 8
_LINK_CACHE_TTL = 7 * 24 * 3600          # a cached result older than this is re-probed
_LINK_PROGRESS_THRESHOLD = 8            # show a progress line past this many fresh fetches
# At most a few requests in flight per host: fanning all 8 workers at one
# host (github.com carries most links in these docs) earns a 429 that is
# our fault. A semaphore rather than a hard lock -- strict serialisation
# turned a 13s run into 90s once one host owned a third of the links.
_LINK_HOST_SEMAPHORES = {}
_LINK_HOST_SEM_GUARD = threading.Lock()
_LINK_PER_HOST_CONCURRENCY = 3

# A real browser UA: a bare "Python-urllib/3.x" is 403'd or tar-pitted by a
# large fraction of sites (Cloudflare, AWS WAF, ...), which would otherwise
# show up as a wall of false BLOCKED findings.
_LINK_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

# Host suffixes known to refuse traffic from outside a region or from
# datacenter IP ranges. A failure to reach one of these is relabelled
# "VPN?" and never counted as a finding -- from most machines it says more
# about the route than the page. Matched as a dotted-suffix on the
# hostname ("pravo.gov.ru" matches "publication.pravo.gov.ru"). Keep this
# list short and evidence-based: add a domain only after it has actually
# produced a false BROKEN/UNREACHABLE that a VPN then fixed.
_GEO_SENSITIVE_SUFFIXES = (
    "gov.ru",
    "gosuslugi.ru",
    "nalog.ru",
    "cbr.ru",
)

# AsciiDoc decorations that cling to a URL but aren't part of it: a trailing
# `^` ("open in a new window": `https://x^[label]`) and a `++...++` /
# `+...+` passthrough wrapper (`link:++https://x++[label]`, used to stop
# attribute substitution). Both are stripped from the bare-URL sweep and
# from a macro target.
_LINK_MACRO_RE = re.compile(r'\b(?:link|image):{1,2}\+*(https?://[^\[\]\s^+]+)[+^]*\[')
# Parens ARE allowed in the body -- Wikipedia et al. put them in real paths
# (`/wiki/Kerberos_(protocol)`). An unbalanced trailing one picked up from
# prose (`(see https://x)`) is stripped afterwards by _trim_url.
_BARE_URL_RE = re.compile(r'https?://[^\s\[\]<>"`|^]+[^\s\[\]<>"`|^.,;:!?+_]')
# A trailing `_` is almost always an AsciiDoc italic marker that ran into
# the URL (`_http://host_`); a real URL essentially never ends in one.
_URL_TRAILING_JUNK = '.,;:!?"\'»<>^+_'
_URL_SKIP_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
# RFC 2606 reserved domains -- matched as a suffix, so www.example.com and
# docs.example.org go too.
_URL_EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "example.edu")
# Stand-in hostnames docs use in "http://<this>:PORT" style instructions.
_URL_PLACEHOLDER_HOSTS = {
    "fqdn", "host", "hostname", "hosts", "host1", "host2", "port", "ip",
    "ipaddress", "ip-address", "address", "server", "servername", "server-name",
    "namenode", "master", "your-host", "your-server", "host-or-ip",
}
# Non-routable / doc-only TLDs -- a link into one is never a live external page.
_URL_PRIVATE_TLDS = (".local", ".internal", ".lan", ".intranet", ".corp",
                     ".home", ".invalid", ".test", ".localdomain")
_URL_PLACEHOLDER_RE = re.compile(r'(?i)(?:\bTODO\b|\bFIXME\b|\bXXX\b|CHANGEME|'
                                 r'your[-_]|<[^>]+>|\.\.\.)')
_DOTTED_QUAD_RE = re.compile(r'^\d{1,3}(?:\.\d{1,3}){3}$')


def _trim_url(url):
    """Strip trailing sentence punctuation a bare URL picked up from prose,
    and an unbalanced closing paren (the `(https://x)` case) -- while
    leaving a balanced one alone, since Wikipedia et al. put parens in
    real paths (`/wiki/Foo_(disambiguation)`)."""
    url = url.rstrip(_URL_TRAILING_JUNK)
    while url.endswith(")") and url.count("(") < url.count(")"):
        url = url[:-1].rstrip(_URL_TRAILING_JUNK)
    return url


# Constrained-formatting markers: a bare URL wrapped in a matching pair
# (`_http://x_`, `` `http://x` ``) is rendered as text, not autolinked.
_FMT_WRAP_MARKERS = "_*`+#"


def _extract_urls_from_line(line):
    """Every distinct http(s) URL that AsciiDoc would render as a live link
    on one already comment/code-filtered line. Macro targets
    (`link:URL[..]`, `image:URL[..]`) are read first and masked out so the
    bare-URL sweep doesn't double-count them. A bare URL is skipped when
    AsciiDoc wouldn't autolink it: escaped with a backslash (`\\http://x`),
    wrapped in a formatting pair (`_http://x_`), or immediately preceded by
    a quote -- an XML/HTML attribute value (`xmlns="http://.../svg"` in an
    inline `+++<svg>+++` passthrough) or a JSON-ish string, not a link
    AsciiDoc would ever see as prose."""
    urls = []
    masked = line
    for m in _LINK_MACRO_RE.finditer(line):
        urls.append(_trim_url(m.group(1)))
        masked = masked[:m.start(1)] + " " * (m.end(1) - m.start(1)) + masked[m.end(1):]
    for m in _BARE_URL_RE.finditer(masked):
        before = masked[m.start() - 1] if m.start() else ""
        after = masked[m.end()] if m.end() < len(masked) else ""
        if before in ("\\", '"', "'"):
            continue
        if before and before == after and before in _FMT_WRAP_MARKERS:
            continue
        urls.append(_trim_url(m.group(0)))
    # de-dup within the line, preserve order
    seen = set()
    return [u for u in urls if u and not (u in seen or seen.add(u))]


def _host_of(url):
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _host_suffix_match(host, suffix):
    return host == suffix or host.endswith("." + suffix)


def _is_geo_sensitive(host):
    return any(_host_suffix_match(host, s) for s in _GEO_SENSITIVE_SUFFIXES)


def _is_unroutable_host(host):
    """True for a host that is never a live external page: a private /
    loopback / link-local / malformed IP, a doc-only TLD (.internal,
    .local, ...), or a stand-in like FQDN / HOST / HOSTNAME. These show up
    all over "point your browser at http://<host>:<port>" instructions."""
    if host in _URL_PLACEHOLDER_HOSTS:
        return True
    if host.endswith(_URL_PRIVATE_TLDS):
        return True
    if any(_host_suffix_match(host, d) for d in _URL_EXAMPLE_DOMAINS):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        # a dotted-quad shape that isn't a valid address (10.20.30.444)
        return bool(_DOTTED_QUAD_RE.match(host))


def _should_probe(url):
    """Skip URLs that can't or shouldn't be fetched: RFC-2606 example
    hosts, localhost, private/placeholder hosts (see _is_unroutable_host),
    an unsubstituted `{attribute}`, an obvious placeholder, or a host the
    caller allow-listed with --allow-domain."""
    if "{" in url or "}" in url:
        return False
    if _URL_PLACEHOLDER_RE.search(url):
        return False
    host = _host_of(url)
    if not host or host in _URL_SKIP_HOSTS or _is_unroutable_host(host):
        return False
    if any(_host_suffix_match(host, d) for d in LINK_ALLOW_DOMAINS):
        return False
    return True


class _Probe:
    """Outcome of one URL fetch. `error` is None on any HTTP response
    (even a 500), else an (kind, text) tuple where kind is one of
    dns-nxdomain / dns / timeout / refused / reset / ssl / other."""
    __slots__ = ("url", "status", "final_url", "redirects", "error")

    def __init__(self, url, status=None, final_url=None, redirects=(), error=None):
        self.url = url
        self.status = status
        self.final_url = final_url or url
        self.redirects = tuple(redirects)
        self.error = error


class _ChainRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self):
        self.chain = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.chain.append((code, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _describe_neterror(reason):
    if isinstance(reason, socket.timeout) or "timed out" in str(reason).lower():
        return ("timeout", f"no response in {LINK_TIMEOUT:.0f}s")
    if isinstance(reason, socket.gaierror):
        txt = str(reason).lower()
        if reason.args and reason.args[0] in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", None)) \
                or "name or service not known" in txt or "nodename nor servname" in txt \
                or "no address associated" in txt:
            return ("dns-nxdomain", "host does not resolve")
        return ("dns", "DNS lookup failed")
    txt = str(reason).lower()
    if "refused" in txt:
        return ("refused", "connection refused")
    if "reset" in txt:
        return ("reset", "connection reset")
    if "ssl" in txt or "certificate" in txt:
        return ("ssl", str(reason))
    return ("other", str(reason).strip() or reason.__class__.__name__)


_UNVERIFIED_TLS_CTX = ssl._create_unverified_context()
# Hosts where cert verification failed and we fell back to an unverified
# connection -- almost always a missing local CA bundle (a fresh macOS
# python that never ran "Install Certificates.command") or a MITM proxy,
# not a real problem with the site. Reported once as a footer note.
_LINK_TLS_FELL_BACK = set()


def _is_cert_error(reason):
    return isinstance(reason, ssl.SSLCertVerificationError) or \
        "CERTIFICATE_VERIFY_FAILED" in str(reason)


def _host_gate(host):
    with _LINK_HOST_SEM_GUARD:
        return _LINK_HOST_SEMAPHORES.setdefault(
            host, threading.Semaphore(_LINK_PER_HOST_CONCURRENCY))


def _http_attempt(url, method, timeout, context=None):
    """One HTTP request. Returns a _Probe. On a local cert-verification
    failure (missing CA bundle / MITM proxy), retries once unverified and
    records the host in _LINK_TLS_FELL_BACK. The single seam most probe
    tests patch."""
    handler = _ChainRedirectHandler()
    handlers = [handler]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url, method=method,
        headers={"User-Agent": _LINK_BROWSER_UA, "Accept": "*/*"})
    if method == "GET":
        req.add_header("Range", "bytes=0-0")
    try:
        resp = opener.open(req, timeout=timeout)
        code = getattr(resp, "status", None) or resp.getcode()
        final = resp.geturl()
        resp.close()
        return _Probe(url, status=code, final_url=final, redirects=handler.chain)
    except urllib.error.HTTPError as e:
        return _Probe(url, status=e.code, final_url=getattr(e, "url", url),
                      redirects=handler.chain)
    except (urllib.error.URLError, socket.timeout, OSError) as e:
        reason = getattr(e, "reason", e)
        if context is None and not LINK_INSECURE and _is_cert_error(reason):
            retry = _http_attempt(url, method, timeout, context=_UNVERIFIED_TLS_CTX)
            if retry.error is None:
                _LINK_TLS_FELL_BACK.add(_host_of(url))
                return retry
        return _Probe(url, error=_describe_neterror(reason))


def _probe_url(url, timeout=None):
    """Fetch one URL and classify the transport outcome. This is the
    network seam -- tests monkeypatch it wholesale. Tries HEAD first,
    falls back to a ranged GET when a server rejects or mishandles HEAD,
    and retries a transient failure or a 429/503 once with a short
    back-off. No more than _LINK_PER_HOST_CONCURRENCY requests to one host
    run at once, so our own fan-out doesn't earn the rate limiting."""
    timeout = LINK_TIMEOUT if timeout is None else timeout
    ctx = _UNVERIFIED_TLS_CTX if LINK_INSECURE else None

    def run():
        probe = _http_attempt(url, "HEAD", timeout, ctx)
        if probe.error is not None or probe.status in (403, 405, 501, 400):
            alt = _http_attempt(url, "GET", timeout, ctx)
            if alt.error is None or probe.error is not None:
                probe = alt
        if probe.error is not None and probe.error[0] in ("timeout", "reset", "other"):
            time.sleep(0.4)
            retry = _http_attempt(url, "GET", timeout, ctx)
            if retry.error is None:
                probe = retry
        if probe.status in (429, 503):
            time.sleep(1.0)
            retry = _http_attempt(url, "GET", timeout, ctx)
            if retry.error is None and retry.status not in (429, 503):
                probe = retry
        return probe

    try:
        with _host_gate(_host_of(url)):
            return run()
    except Exception as e:   # a malformed URL etc. must not kill the whole run
        return _Probe(url, error=("other", f"{e.__class__.__name__}: {e}"))


def _probe_many(urls, on_done=None):
    """Probe every URL concurrently. `on_done(n_completed, total, last_probe)`
    is called (under a lock, from worker threads) after each result, for
    progress reporting."""
    if not urls:
        return []
    workers = max(1, min(LINK_MAX_WORKERS, len(urls)))
    total = len(urls)
    counter = {"n": 0}
    lock = threading.Lock()

    def one(u):
        probe = _probe_url(u)
        if on_done is not None:
            with lock:
                counter["n"] += 1
                on_done(counter["n"], total, probe)
        return probe

    ex = ThreadPoolExecutor(max_workers=workers)
    futures = []
    interrupted = False
    try:
        futures = [ex.submit(one, url) for url in urls]
        probes = [future.result() for future in futures]
    except KeyboardInterrupt:
        interrupted = True
        for future in futures:
            future.cancel()
        raise
    finally:
        ex.shutdown(wait=not interrupted)
    return list(zip(urls, probes))


class _LinkProgress:
    """Live 'checked k/N' line on a TTY; a periodic one-liner otherwise so a
    CI log still shows the run is moving. Everything goes to stderr, clear of
    the findings on stdout."""

    def __init__(self, total):
        self.total = total
        self.tty = sys.stderr.isatty()
        self.start = time.monotonic()
        self._last_line = 0

    def __call__(self, n, total, probe):
        host = _host_of(probe.url)[:38]
        if self.tty:
            print(f"\r  checking links: {n}/{total}  {host:<38}",
                  end="", file=sys.stderr, flush=True)
        elif n == total or n - self._last_line >= 20:
            self._last_line = n
            print(f"  checking links: {n}/{total} "
                  f"({time.monotonic() - self.start:.0f}s)", file=sys.stderr, flush=True)

    def done(self):
        if self.tty:
            print(f"\r{' ' * 64}\r", end="", file=sys.stderr, flush=True)


def _trivial_redirect(a, b):
    """True when a 301/308 only cosmetically rewrites the URL and points at
    the same page -- an http->https upgrade, a +/- `www.`, a +/- trailing
    slash, a dropped #fragment (servers strip it; the browser reapplies
    it), or a change of letter case (e.g. NVD's CVE-1234 -> cve-1234).
    None of those is worth editing in the source."""
    def norm(u):
        u = u.split("#", 1)[0].rstrip("/").lower()
        u = re.sub(r'^https?://(www\.)?', '', u)
        return u
    return norm(a) == norm(b)


def _classify_probe(probe):
    """(label, detail, is_finding). Only a hard 404/410 or a non-resolving
    host is a finding; every other non-OK outcome is reported but does not
    fail the run."""
    host = _host_of(probe.url)
    if probe.error is not None:
        kind, text = probe.error
        if _is_geo_sensitive(host):
            return ("VPN?", f"{text} -- host is often region-locked", False)
        if kind == "dns-nxdomain":
            return ("BROKEN", "host does not resolve", True)
        return ("UNREACHABLE", text, False)

    s = probe.status
    if s is None:
        return ("UNREACHABLE", "no response", False)
    if 200 <= s < 300:
        perm = [c for c, _ in probe.redirects if c in (301, 308)]
        if perm and not _trivial_redirect(probe.url, probe.final_url):
            return ("REDIRECT", f"{perm[0]} -> {probe.final_url}", False)
        return ("OK", str(s), False)
    if s in (301, 308):
        if _trivial_redirect(probe.url, probe.final_url):
            return ("OK", str(s), False)
        return ("REDIRECT", f"{s} -> {probe.final_url}", False)
    if s in (302, 303, 307):
        return ("OK", f"{s} -> {probe.final_url}", False)
    if s in (404, 410):
        return ("BROKEN", str(s), True)
    if s in (401, 403):
        if _is_geo_sensitive(host):
            return ("VPN?", f"{s} -- host is often region-locked", False)
        return ("BLOCKED", f"{s} (auth or anti-bot wall)", False)
    if s == 429:
        return ("RATELIMIT", "429 (too many requests)", False)
    if 500 <= s < 600:
        return ("SERVER-ERR", f"{s} (server-side, likely transient)", False)
    return ("BLOCKED", str(s), False)


def _load_link_cache():
    if not LINK_CACHE_PATH:
        return {}
    try:
        data = json.loads(Path(LINK_CACHE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    return {u: v for u, v in data.items()
            if isinstance(v, dict) and now - v.get("checked_at", 0) < _LINK_CACHE_TTL}


def _save_link_cache(cache):
    if not LINK_CACHE_PATH:
        return
    try:
        Path(LINK_CACHE_PATH).write_text(
            json.dumps(cache, indent=1, sort_keys=True), encoding="utf-8")
    except OSError:
        pass


def check_links_external() -> bool:
    """Fetch distinct HTTP(S) links in pages and partials. Only BROKEN
    (404/410 or unresolved host) fails the run. Permanent substantive URL
    changes are REDIRECT; network failures are UNREACHABLE or VPN?. Responses
    such as 401/403/429/5xx are unverified and shown only with
    --show-unverified. Supports --offline, --page, per-host concurrency, and
    an optional seven-day --link-cache. Invalid local TLS trust is retried
    once without verification unless --insecure already disables it.

    Comments, literal blocks, escaped/formatted bare URLs, example/private
    hosts, Git remotes, and --allow-domain hosts are skipped. Cosmetic
    redirects (HTTP to HTTPS, www, trailing slash, fragment, or case changes)
    are clean."""
    _LINK_TLS_FELL_BACK.clear()
    _LINK_HOST_SEMAPHORES.clear()
    sites = {}
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for sub in ("pages", "partials"):
                for f in _iter_files(root / sub, ".adoc"):
                    if not _page_allowed(f):
                        continue
                    lines = _read_lines(f)
                    if lines is None:
                        continue
                    excluded = _excluded_ref_lines(f)
                    for lineno, line in enumerate(lines, 1):
                        if lineno in excluded:
                            continue
                        for url in _extract_urls_from_line(line):
                            if _should_probe(url):
                                sites.setdefault(url, []).append((f, lineno))

    if not sites:
        print("OK: no external links found.")
        return True

    if LINK_OFFLINE:
        print(f"{len(sites)} distinct external link(s) found "
              f"(--offline: not fetched):\n")
        for url in sorted(sites):
            print(f"  {url}")
            for f, ln in sites[url]:
                print(f"        {_format_location(f, ln)}")
        return True

    cache = _load_link_cache()
    fresh_urls = [u for u in sorted(sites) if u not in cache]
    # Progress reporting kicks in only once there's enough work to wonder
    # whether it's stuck -- a handful of links resolve before you'd look.
    if len(fresh_urls) >= _LINK_PROGRESS_THRESHOLD:
        cached_n = len(sites) - len(fresh_urls)
        note = f" ({cached_n} already cached)" if cached_n else ""
        print(f"checking {len(fresh_urls)} external link(s){note}, "
              f"timeout {LINK_TIMEOUT:.0f}s each ...", file=sys.stderr, flush=True)
        progress = _LinkProgress(len(fresh_urls))
        fresh = _probe_many(fresh_urls, on_done=progress)
        progress.done()
    else:
        fresh = _probe_many(fresh_urls)

    if fresh and len(fresh) >= 5 and all(
            p.error is not None and p.error[0] != "dns-nxdomain" for _, p in fresh):
        sys.exit(
            f"error: all {len(fresh)} freshly-checked links failed to connect -- "
            f"this looks like no network / blocked egress, not {len(fresh)} dead "
            f"links. Re-run with network access, or 'check links --offline' to "
            f"just list them.")

    results = {}
    for url, probe in fresh:
        label, detail, finding = _classify_probe(probe)
        results[url] = (label, detail, finding)
        cache[url] = {"label": label, "detail": detail, "finding": finding,
                      "checked_at": time.time()}
    for url in sites:
        if url not in results:
            c = cache[url]
            results[url] = (c["label"], c["detail"], c["finding"])
    _save_link_cache(cache)

    total = len(sites)
    # Shown line-by-line: things you act on in the source (BROKEN, REDIRECT)
    # and things you'd re-test behind a VPN (UNREACHABLE, VPN?).
    # Collapsed to a count: the server answered, just not usefully -- 403
    # anti-bot walls, 429s, 5xx. --show-unverified lists those.
    # Worst first: dead links you must fix, then redirects to update, then
    # the couldn't-reach list. URL-sorted within each group.
    _ORDER = {"BROKEN": 0, "REDIRECT": 1, "UNREACHABLE": 2, "VPN?": 2}
    shown, collapsed = [], []
    for url in sorted(sites):
        label, detail, finding = results[url]
        if label == "OK":
            continue
        (shown if label in _ORDER else collapsed).append((label, detail, url))
    shown.sort(key=lambda h: (_ORDER[h[0]], h[2]))

    def _print_hit(label, detail, url):
        print(f"{label:<11} {url}  ({detail})")
        for f, ln in sites[url]:
            print(f"        {_format_location(f, ln)}")

    prev = None
    for label, detail, url in shown:
        if prev is not None and _ORDER[label] != _ORDER[prev]:
            print()                       # blank line between groups
        _print_hit(label, detail, url)
        prev = label

    show_collapsed = LINK_SHOW_UNVERIFIED
    if collapsed and show_collapsed:
        if shown:
            print()
        for label, detail, url in collapsed:
            _print_hit(label, detail, url)

    findings = sum(1 for lbl, _, _ in shown if lbl == "BROKEN")
    redirects = sum(1 for lbl, _, _ in shown if lbl == "REDIRECT")
    unreachable = sum(1 for lbl, _, _ in shown if lbl in ("UNREACHABLE", "VPN?"))

    if not shown and not collapsed:
        print(f"OK: all {total} external link(s) resolve.")
    else:
        parts = [f"{findings} broken", f"{redirects} redirect(s)"]
        if unreachable:
            parts.append(f"{unreachable} unreachable")
        print(f"\nTotal: {', '.join(parts)}, of {total} external link(s).")

    if unreachable:
        print("Unreachable from here can mean the link is dead, or that a "
              "proxy / datacenter-IP block / regional restriction is in the\n"
              "way -- re-run behind a VPN to tell them apart.")

    if collapsed and not show_collapsed:
        by_label = Counter(lbl for lbl, _, _ in collapsed)
        pretty = {"BLOCKED": "blocked", "RATELIMIT": "rate-limited",
                  "SERVER-ERR": "server error"}
        breakdown = ", ".join(f"{n} {pretty.get(lbl, lbl.lower())}"
                              for lbl, n in by_label.most_common())
        print(f"{len(collapsed)} more link(s) got an unhelpful response "
              f"({breakdown}) -- --show-unverified to list them.")

    if _LINK_TLS_FELL_BACK:
        print(f"{len(_LINK_TLS_FELL_BACK)} host(s) were checked without TLS "
              f"verification (local trust store can't validate them --\n"
              f"usually a missing CA bundle: on macOS run \"Install "
              f"Certificates.command\", or pass --insecure to silence this).")
    return findings == 0


# --------------------------------------------------------------------------
# STYLE: external link decoration, own-product xrefs, image/admonition
# captions & alt text, heading articles, single-item lists -- from the
# internal syntax & grammar wiki checklist
# --------------------------------------------------------------------------

# A link: macro or a bare autolink, both forms optionally ending in a
# [...] attribute list. The macro form is matched and masked out first so
# the bare-URL sweep on the remainder doesn't double-count it -- the same
# two-pass shape check_links_external's URL extraction uses, though this
# scans raw attrs rather than a cleaned URL. (?<![:\w]) keeps a
# macro-prefixed URL (image:https://..., xref: never has one) out of the
# bare sweep without having to enumerate macro names. The body excludes
# <>"`|^ the same way _BARE_URL_RE does, so a URL embedded inside another
# scheme and monospace-wrapped (`` `k8s://https://10.92.14.35` ``) doesn't
# swallow the closing backtick into the "host" and defeat the private-IP
# check in _should_probe. Inline macros in link text have their own brackets;
# allow one nested level so their `]` doesn't terminate the outer attribute list.
_STYLE_LINK_ATTR_BODY = r'(?:[^\[\]]|\[[^\]]*\])*'
_STYLE_LINK_MACRO_RE = re.compile(
    r'\blink:{1,2}(https?://[^\s\[\]<>"`|^]+)(\[(' + _STYLE_LINK_ATTR_BODY + r')\])?')
_STYLE_BARE_URL_RE = re.compile(
    r'(?<![:\w])(https?://[^\s\[\]<>"`|^]+)(\[(' + _STYLE_LINK_ATTR_BODY + r')\])?')
_STYLE_ANY_LINK_MACRO_RE = re.compile(
    r'(?<!\\)\b(?:xref|link):{1,2}([^\s\[\]<>"`|^]+)(\[(' + _STYLE_LINK_ATTR_BODY + r')\])?')
_LINK_TEXT_CODE_RE = re.compile(r'(?<!\\)`[^`\n]+(?<!\\)`')
_LINK_TEXT_BOLD_RE = re.compile(r'(?<![\w\\])\*(?!\s)(?:.+?)(?<!\s)(?<!\\)\*(?!\w)')
_LINK_TEXT_ITALIC_RE = re.compile(r'(?<![\w\\])_(?!\s)(?:.+?)(?<!\s)(?<!\\)_(?!\w)')
_LINK_TEXT_FORMATTING_RES = (_LINK_TEXT_CODE_RE, _LINK_TEXT_BOLD_RE, _LINK_TEXT_ITALIC_RE)
_LINK_ATTRIBUTE_RE = re.compile(r'^[A-Za-z_][\w-]*\s*=')
# A caret before a comma or end-of-attrs is target=_blank shorthand. Quoted
# first attributes may place the closing quote between the caret and comma.
_LINK_TARGET_BLANK_RE = re.compile(r'\^["\']?\s*(?:,|$)')
# window=_blank is equivalent; value quotes and surrounding spaces are optional.
_WINDOW_BLANK_RE = re.compile(r'window\s*=\s*["\']?_blank["\']?')
# AsciiDoc reflows paragraph lines before inline substitution, so link attribute
# lists may span lines. _join_unclosed_link_brackets reconstructs them.
_LINK_BRACKET_CONTINUATION_LIMIT = 5


def _join_unclosed_link_brackets(lines, excluded, regexes=(_STYLE_LINK_MACRO_RE, _STYLE_BARE_URL_RE)):
    """A parallel line list for link checks: a line holding a link target
    immediately followed by an unterminated `[` gets however many following
    lines it takes to find the closing `]` appended (space-joined, the same
    way AsciiDoc reflows a paragraph's physical lines before inline
    substitution runs) -- see _LINK_BRACKET_CONTINUATION_LIMIT for why this
    is needed at all. Capped at that many lines and stops at a blank line
    (a real paragraph/block boundary) or an excluded one, so a genuinely
    unclosed `[` -- or one that was never meant to be a link attribute list
    at all -- doesn't swallow the rest of the file. The continuation lines
    themselves are left untouched in the returned list: they don't carry a
    link target of their own (just the tail of the attribute list, e.g.
    `^,opts=nofollow]).`), so scanning them again finds nothing and doesn't
    double-report."""
    joined = list(lines)
    n = len(lines)
    for i, line in enumerate(lines):
        if (i + 1) in excluded:
            continue
        for regex in regexes:
            for m in regex.finditer(line):
                if m.group(2) is not None:
                    continue  # already has a [...] that closes on this line
                end = m.end(1)
                if end >= len(line) or line[end] != '[':
                    continue  # no bracket opened at all -- not this gap
                combined = line
                j = i + 1
                while j < n and j - i <= _LINK_BRACKET_CONTINUATION_LIMIT:
                    if (j + 1) in excluded or not lines[j].strip():
                        break
                    combined += " " + lines[j].strip()
                    if "]" in lines[j]:
                        joined[i] = combined
                        break
                    j += 1
    return joined


def _iter_external_link_attrs(line):
    """Yield (url, attrs) for live HTTP(S) link macros and bare autolinks.
    Skip escaped, formatted, or quoted non-link URLs and trim trailing prose
    punctuation. `attrs` is the raw bracket content, or None when absent."""
    out = []
    masked = line
    for m in _STYLE_LINK_MACRO_RE.finditer(line):
        out.append((_trim_url(m.group(1)), m.group(3)))
        masked = masked[:m.start()] + " " * (m.end() - m.start()) + masked[m.end():]
    for m in _STYLE_BARE_URL_RE.finditer(masked):
        before = masked[m.start() - 1] if m.start() else ""
        after = masked[m.end(1)] if m.end(1) < len(masked) else ""
        if before in ("\\", '"', "'"):
            continue
        if before and before == after and before in _FMT_WRAP_MARKERS:
            continue
        out.append((_trim_url(m.group(1)), m.group(3)))
    return out


def _link_label_text(attrs):
    """The first positional link attribute, without surrounding quotes.
    Commas in quotes or nested inline macros belong to the label, not the
    outer link's attribute separators. None means no visible label."""
    quote = None
    escaped = False
    depth = 0
    previous_nonspace = ""
    end = len(attrs)
    for i, char in enumerate(attrs):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ("\"", "'") and previous_nonspace in ("", "[", "=", ","):
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif char == "," and depth == 0:
            end = i
            break
        if not char.isspace():
            previous_nonspace = char
    text = attrs[:end].strip()
    quoted = len(text) >= 2 and text[0] == text[-1] and text[0] in ("\"", "'")
    if quoted:
        text = text[1:-1]
    if not text or (not quoted and _LINK_ATTRIBUTE_RE.match(text)):
        return None
    return text


def _iter_link_labels(line):
    """Yield (link, visible label) for xref:/link: macros and bare HTTP(S)
    links. Macro targets are masked before the bare-URL pass to avoid
    reporting the same link twice."""
    out = []
    masked = line
    for m in _STYLE_ANY_LINK_MACRO_RE.finditer(line):
        if m.group(3) is not None:
            text = _link_label_text(m.group(3))
            if text is not None:
                out.append((m.group(0), text))
        masked = masked[:m.start()] + " " * (m.end() - m.start()) + masked[m.end():]
    for m in _STYLE_BARE_URL_RE.finditer(masked):
        before = masked[m.start() - 1] if m.start() else ""
        after = masked[m.end(1)] if m.end(1) < len(masked) else ""
        if before in ("\\", "\"", "'"):
            continue
        if before and before == after and before in _FMT_WRAP_MARKERS:
            continue
        if m.group(3) is not None:
            text = _link_label_text(m.group(3))
            if text is not None:
                out.append((m.group(0), text))
    return out


def _nofollow_exempt(url):
    host = _host_of(url) if url else ""
    return bool(host) and any(_host_suffix_match(host, d) for d in NOFOLLOW_EXEMPT_HOSTS)


def _missing_link_decoration(attrs, url=None):
    """None if `attrs` already carries both a new-tab marker (`^`, quoted
    or not, or the `window=_blank` alternative -- see _LINK_TARGET_BLANK_RE/
    _WINDOW_BLANK_RE) and `opts=nofollow`; otherwise a short reason string
    for the report. `attrs=None` means the URL had no [...] at all. A `url`
    on a NOFOLLOW_EXEMPT_HOSTS host only needs the new-tab marker."""
    if attrs is None:
        return "no [...] attrs at all"
    missing = []
    if not (_LINK_TARGET_BLANK_RE.search(attrs) or _WINDOW_BLANK_RE.search(attrs)):
        missing.append("^")
    if "nofollow" not in attrs and not _nofollow_exempt(url):
        missing.append("opts=nofollow")
    return f"missing {' and '.join(missing)}" if missing else None


def check_pages_link_new_tab() -> bool:
    """Require external HTTP(S) links to open in a new tab and use
    `opts=nofollow`. Quoted link text and multiline attribute lists are
    supported. Hosts in NOFOLLOW_EXEMPT_HOSTS still need a new tab but not
    nofollow. Uses the external-link filter to skip placeholders, private
    hosts, comments, and literal blocks."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                scan_lines = _join_unclosed_link_brackets(lines, excluded)
                hits = []
                for i, line in enumerate(scan_lines, 1):
                    if i in excluded:
                        continue
                    for url, attrs in _iter_external_link_attrs(line):
                        if not _should_probe(url):
                            continue
                        reason = _missing_link_decoration(attrs, url)
                        if reason:
                            hits.append((i, url, reason))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, url, reason in hits:
                        print(f"  {_format_location(f, i)}: {url}  ({reason})")
    if ok:
        print("OK: every external link opens in a new tab with opts=nofollow.")
    else:
        print(f"\nTotal: {total_hits} external link(s) missing ^ / opts=nofollow.")
    return ok


def check_pages_link_text_markup() -> bool:
    """House style forbids font formatting inside link labels. Check the
    visible first positional attribute of xref:/link: macros and bare HTTP(S)
    links for monospace, bold, and italic spans. Link options such as ^ and
    opts=nofollow are not label text. Quoted labels, nested inline macros,
    and labels continued onto following lines are supported. Comments and
    literal/listing blocks are skipped; --page is honored."""
    ok = True
    total_hits = 0
    link_regexes = (_STYLE_ANY_LINK_MACRO_RE, _STYLE_BARE_URL_RE)
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                scan_lines = _join_unclosed_link_brackets(lines, excluded, link_regexes)
                hits = []
                for i, line in enumerate(scan_lines, 1):
                    if i in excluded:
                        continue
                    for link, text in _iter_link_labels(line):
                        if any(regex.search(text) for regex in _LINK_TEXT_FORMATTING_RES):
                            hits.append((i, link))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, link in hits:
                        print(f"  {_format_location(f, i)}: {link}  (link text contains inline formatting)")
    if ok:
        print("OK: no link text contains font formatting.")
    else:
        print(f"\nTotal: {total_hits} link(s) with formatted text.")
    return ok


def check_pages_xref_own_product() -> bool:
    """Reject xrefs that name their own component without a version pin,
    since an unpinned qualified xref resolves to the latest published version.
    Explicit version@component pins are exempt. Only pages are checked:
    partials shared with other products may legitimately require qualification."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for lang, root in (("en", en_root), ("ru", ru_root)):
            own_name = _own_component_name(lang)
            if not own_name:
                continue
            for f in _iter_files(root / "pages", ".adoc"):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                hits = []
                for i, line in enumerate(lines, 1):
                    if i in excluded:
                        continue
                    for m in _REF_SCAN_RE.finditer(line):
                        target = m.group(0)[:-1]  # strip trailing '['
                        if not target.startswith("xref:"):
                            continue
                        t = target[len("xref:"):]
                        if _VERSION_PIN_RE.match(t):
                            continue  # version@component pin -- sanctioned, not this bug
                        m_component = _COMPONENT_PREFIX_RE.match(t)
                        if m_component and m_component.group(0)[:-1] == own_name:
                            hits.append((i, target))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, target in hits:
                        print(f"  {_format_location(f, i)}: {target}[]  "
                              f"('{own_name}:' is this product's own name -- drop it)")
    if ok:
        print("OK: no internal xref: names this product's own component.")
    else:
        print(f"\nTotal: {total_hits} self-qualified xref: target(s).")
    return ok


_IMAGE_MACRO_ATTRS_RE = re.compile(r'\bimage:{1,2}([^\[\]\s]+)\[([^\]]*)\]')


def _image_has_alt(attrs: str) -> bool:
    """True if `attrs` (an image:: macro's raw [...] content) gives alt
    text -- an explicit alt= key, or a non-empty first positional
    attribute (Asciidoctor's implicit alt-text slot:
    `image::x.png[Alt text,width=400]`). A first attribute that itself
    looks like key=value (`image::x.png[width=400]`) means no alt text
    was actually given positionally."""
    if "alt=" in attrs:
        return True
    first = attrs.split(",", 1)[0].strip()
    if not first:
        return False
    return not re.match(r'^[A-Za-z_][\w-]*=', first)


def check_pages_image_alt() -> bool:
    """Require image:: alt text via `alt=` or the first positional attribute.
    Raw SVG embedding macros have no alt slot and are out of scope."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                hits = []
                for i, line in enumerate(lines, 1):
                    if i in excluded:
                        continue
                    for m in _IMAGE_MACRO_ATTRS_RE.finditer(line):
                        if not _image_has_alt(m.group(2)):
                            hits.append((i, m.group(0)))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, matched in hits:
                        print(f"  {_format_location(f, i)}: {matched}  (no alt text)")
    if ok:
        print("OK: every image:: has alt text.")
    else:
        print(f"\nTotal: {total_hits} image(s) with no alt text.")
    return ok


# A single colon not followed by another one -- image: (inline, mid-sentence,
# almost always a small icon), never image:: (block, almost always a
# screenshot/diagram). The target itself may still contain colons (a
# component/module-qualified reference, e.g. image:how-to:icons/x.svg[]), so
# they're excluded only from the literal macro name, not from the capture
# group.
_INLINE_IMAGE_MACRO_RE = re.compile(r'\bimage:(?!:)([^\[\]\s]+)\[')


def check_pages_icon_svg() -> bool:
    """Require inline image: macros to target SVG icons. Block image::
    macros may use raster screenshots/diagrams, and injectSvg:/inlineSVG:
    need no format check. Scans pages and partials in both languages."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                hits = []
                for i, line in enumerate(lines, 1):
                    if i in excluded:
                        continue
                    for m in _INLINE_IMAGE_MACRO_RE.finditer(line):
                        target = m.group(1)
                        if not target.lower().endswith(".svg"):
                            hits.append((i, target))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, target in hits:
                        print(f"  {_format_location(f, i)}: image:{target}[]  (inline icon is not .svg)")
    if ok:
        print("OK: every inline icon (image:) is .svg.")
    else:
        print(f"\nTotal: {total_hits} inline icon(s) not using .svg.")
    return ok


_XREF_TEXT_MARKUP_RE = re.compile(r'[`*_#^]')
# Anything whose rendered text can't be known from the source alone: an
# unresolved {attribute}, or a nested macro/URL inside the link text.
_XREF_TEXT_OPAQUE_RE = re.compile(r'[{<]|\b(?:xref|link|image|https?):')


def _xref_link_text(line: str, after_bracket: int):
    """The positional link text of the macro whose `[` ends just before
    `after_bracket`, or None when there isn't a usable one (empty `[]`,
    attribute-only `[role=x]`, unterminated). Text may be double-quoted
    (the only way to put a comma in it); a trailing `^` (open in a new
    tab) is dropped."""
    end = line.find("]", after_bracket)
    if end == -1:
        return None
    inner = line[after_bracket:end].strip()
    if inner.startswith('"'):
        close = inner.find('"', 1)
        text = inner[1:close] if close != -1 else inner[1:]
    else:
        text = inner.split(",", 1)[0]
    text = text.strip()
    if text.endswith("^"):
        text = text[:-1].rstrip()
    if not text or "=" in text or _XREF_TEXT_OPAQUE_RE.search(text):
        return None
    return text


def _plain_title(s: str) -> str:
    """`s` as comparable plain text: inline markup characters dropped,
    whitespace (non-breaking included) collapsed, case folded."""
    s = _XREF_TEXT_MARKUP_RE.sub("", s).replace(" ", " ")
    return " ".join(s.split()).casefold()


_TITLE_WORD_RE = re.compile(r'\w+', re.UNICODE)
_TITLE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "when", "using", "into", "how", "that", "this",
    "для", "при", "как", "или", "это", "при", "над", "под", "без",
})


def _title_words(s: str):
    """Content words of a title or link text, lower-cased: 3+ letter words
    that aren't stopwords, plus 2-letter ALL-CAPS ones (`UI`, `ES`, `DB`) --
    an acronym is content, unlike `to`/`of`/`in`."""
    cleaned = _XREF_TEXT_MARKUP_RE.sub("", s).replace("\u00a0", " ")
    out = set()
    for w in _TITLE_WORD_RE.findall(cleaned):
        lw = w.casefold()
        if lw in _TITLE_STOPWORDS:
            continue
        if len(w) >= 3 or (len(w) == 2 and w.isalpha() and w.isupper()):
            out.add(lw)
    return out


def _word_stem(w: str) -> str:
    """Crude inflection stripper: host/hosts, index/indexing/indexed,
    box/boxes all meet. Only strips when 3+ letters remain."""
    for suffix in ("ing", "es", "ed", "s"):
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            return w[:-len(suffix)]
    return w


def _same_word(x: str, y: str) -> bool:
    """Equal up to an ending: same stem, or both at least 4 letters with
    the same first 5 letters (upgrading/upgrade)."""
    return (x == y or _word_stem(x) == _word_stem(y)
            or (len(x) >= 4 and len(y) >= 4 and x[:5] == y[:5]))


def _stem_coverage(text: str, title: str):
    """(shared, total): how many of `text`'s content words also occur in
    `title` up to an ending (see _same_word), out of all of `text`'s
    content words."""
    title_words = _title_words(title)
    text_words = _title_words(text)
    shared = sum(1 for x in text_words if any(_same_word(x, y) for y in title_words))
    return shared, len(text_words)


def _xref_text_is_stale_title(text: str, title: str) -> bool:
    """Return whether differing link text looks like a stale section title.
    UI paths, containment/short forms, and one-word labels are accepted.
    Otherwise require at least two shared word stems covering two thirds of
    the label, which distinguishes stale titles from deliberate labels."""
    a, b = _plain_title(text), _plain_title(title)
    if a == b or "->" in a or "\u2192" in a:
        return False
    if a in b or b in a:
        return False
    if len(a.split()) < 2:
        return False
    shared, total = _stem_coverage(text, title)   # raw text: ALL-CAPS acronyms count
    return shared >= 2 and shared * 3 >= total * 2


def check_pages_xref_title() -> bool:
    """Flag xref labels that no longer resemble their target section title.
    Only capitalized labels and fragments resolving to headings are compared.
    Comparison ignores case, inline markup, and whitespace; attributes and
    nested macros are left unchecked. Target resolution follows broken-ref
    rules, including external roots, includer modules, and tag scoping."""
    ok = True
    total_hits = 0
    _SKIPPED_COMPONENTS.clear()
    _warn_if_no_external_root()

    modules = list(module_roots())
    en_module_roots = {name: en_root for name, en_root, _ in modules}
    ru_module_roots = {name: ru_root for name, _, ru_root in modules}
    en_includers = _build_partial_includers([(n, r) for n, r, _ in modules], en_module_roots, "en")
    ru_includers = _build_partial_includers([(n, r) for n, _, r in modules], ru_module_roots, "ru")

    for _, en_root, ru_root in modules:
        for lang, root, lang_module_roots, includers in (
                ("en", en_root, en_module_roots, en_includers),
                ("ru", ru_root, ru_module_roots, ru_includers),
        ):
            own_name = _own_component_name(lang)
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                fallback_roots = includers.get(f) or {root}
                hits = []
                for lineno, line in enumerate(lines, 1):
                    if lineno in excluded:
                        continue
                    for m in _REF_SCAN_RE.finditer(line):
                        target = m.group(0)[:-1]
                        if not target.startswith("xref:"):
                            continue
                        t = target[len("xref:"):]
                        if _VERSION_PIN_RE.match(t) or "{" in t:
                            continue
                        text = _xref_link_text(line, m.end())
                        if text is None:
                            continue
                        plain = _XREF_TEXT_MARKUP_RE.sub("", text).lstrip()
                        if not plain[:1].isupper():
                            continue
                        candidate_roots = list(fallback_roots)
                        ref_lang_module_roots = lang_module_roots
                        m_component = _COMPONENT_PREFIX_RE.match(t)
                        if m_component:
                            component = m_component.group(0)[:-1]
                            resolved = _resolve_module_ref(component, t[len(m_component.group(0)):], lang_module_roots, lang, own_name)
                            if resolved is None:
                                continue
                            candidate_roots = [resolved[0]]
                            t = resolved[1]
                            ref_lang_module_roots = _component_context(component, lang, lang_module_roots)
                        page, _, fragment = t.partition("#")
                        if not fragment:
                            if page.endswith(".adoc") or not page:
                                continue
                            page, fragment = "", page   # same-page xref:id[]
                        if page:
                            if not page.endswith(".adoc"):
                                continue
                            page = _strip_root_slash(page)
                            found = next((c for c in candidate_roots if (c / "pages" / page).is_file()), None)
                            if found is None:
                                continue
                            candidates = [(found / "pages" / page, found)]
                        else:
                            candidates = [(f, c) for c in candidate_roots]
                        title = None
                        for target_file, cand in candidates:
                            title = _anchor_heading_title(target_file, fragment, cand, ref_lang_module_roots, lang, own_name, lang_module_roots)
                            if title is not None:
                                break
                        if title is None or "{" in title or _XREF_TEXT_OPAQUE_RE.search(title):
                            continue
                        if _xref_text_is_stale_title(text, title):
                            hits.append((lineno, target, text, title))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for lineno, target, text, title in hits:
                        print(f"  {_format_location(f, lineno)}: {target}[{text}]  (section is titled \"{title}\")")
    if ok:
        print("OK: every xref's capitalized link text matches its target section title.")
    else:
        print(f"\nTotal: {total_hits} xref(s) whose link text differs from the target section title.")
    _report_skipped_components()
    return ok


# A `.Caption text` block title -- not a `....` literal-block delimiter
# ((?!\.) excludes a second dot) or a numbered list item's `. text` (\S
# requires the character right after the dot to be non-space).
_CAPTION_LINE_RE = re.compile(r'^\.(?!\.)\S.*$')
_BLOCK_ATTR_LINE_RE = re.compile(r'^\[[^\]]*\]\s*$')


def _has_caption_above(lines, idx):
    """True if the (0-based) line at `idx` is preceded by a caption (see
    _CAPTION_LINE_RE). One [attribute]-only line directly above (e.g. an
    anchor `[#id]`) is skipped over first, so a caption separated from its
    target only by an anchor still counts."""
    j = idx - 1
    if j >= 0 and _BLOCK_ATTR_LINE_RE.match(lines[j]):
        j -= 1
    return j >= 0 and bool(_CAPTION_LINE_RE.match(lines[j]))


def check_pages_admonition_caption() -> bool:
    """Require a `.Caption` title directly above block or inline admonitions.
    Only caption presence is checked, not its wording."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                hits = []
                for i, line in enumerate(lines, 1):
                    if i in excluded:
                        continue
                    if (_ADMONITION_BLOCK_RE.match(line) or _ADMONITION_LABEL_RE.match(line)) \
                            and not _has_caption_above(lines, i - 1):
                        hits.append((i, line.strip()))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, l in hits:
                        print(f"  {_format_location(f, i)}: {l}  (no caption above)")
    if ok:
        print("OK: every admonition has a caption.")
    else:
        print(f"\nTotal: {total_hits} admonition(s) with no caption.")
    return ok


_HEADING_STARTS_WITH_ARTICLE_RE = re.compile(r'^(A|An|The)\b')


def check_pages_heading_article() -> bool:
    """Flag headings at any level beginning with A, An, or The."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = []
                for i, l in enumerate(lines, 1):
                    m = _HEADING_ID_RE.match(l)
                    if m and _HEADING_STARTS_WITH_ARTICLE_RE.match(m.group(1)):
                        hits.append((i, l))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, l in hits:
                        print(f"  {_format_location(f, i)}: {l}")
    if ok:
        print("OK: no heading starts with an article (a/an/the).")
    else:
        print(f"\nTotal: {total_hits} heading(s) starting with an article.")
    return ok


_HEADING_GERUND_OBJECT_RE = re.compile(
    r'^[A-Z][a-z]*ing\s+(a|an|the|your|our|their|its|this|that|these|those)\b'
)


def check_pages_heading_gerund() -> bool:
    """Flag gerund headings followed by a determiner or possessive, as in
    "Creating a cluster". Bare topic nouns such as "Logging" are accepted."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                hits = []
                for i, l in enumerate(lines, 1):
                    m = _HEADING_ID_RE.match(l)
                    if m and _HEADING_GERUND_OBJECT_RE.match(m.group(1)):
                        hits.append((i, l))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, l in hits:
                        print(f"  {_format_location(f, i)}: {l}  (use infinitive, e.g. 'Creating a table' -> 'Create a table')")
    if ok:
        print("OK: no heading starts with a gerund + object.")
    else:
        print(f"\nTotal: {total_hits} heading(s) starting with a gerund + object.")
    return ok


_LIST_ITEM_RE = re.compile(r'^[ \t]*\*{1,5}[ \t]+(\S.*)$')
_LIST_INLINE_ANCHOR_RE = re.compile(
    r'^(?:\[#[\w-]+(?:\.[\w-]+)*\]|\[\[[\w-]+(?:,[^\]]*)?\]\])\s*'
)
_LIST_FORMATTED_START_RE = re.compile(
    r'^(?:`+|\*{1,2}(?=\S)|_{1,2}(?=\S)|(?:xref|link):[^\s\[]+\[|https?://)'
)


def check_pages_list_item_punctuation() -> bool:
    """Semicolon-terminated unordered list items continuing a sentence must
    start with a lowercase letter. Only unformatted uppercase starts are
    reported. Items whose visible text starts with bold, italic, monospace,
    a link, or an xref are skipped because their punctuation depends on context.
    Period-terminated items and items with no closing punctuation are valid.
    Leading inline anchors are ignored when examining the visible start.
    Comments and literal/listing blocks are skipped. Capitalized product names
    and acronyms can make the finding heuristic, so review context."""
    ok = True
    total_hits = 0
    for _, en_root, ru_root in module_roots():
        for root in (en_root, ru_root):
            for f in list(_iter_files(root / "pages", ".adoc")) + list(_iter_files(root / "partials", ".adoc")):
                if not _page_allowed(f):
                    continue
                lines = _read_lines(f)
                if lines is None:
                    continue
                excluded = _excluded_ref_lines(f)
                hits = []
                for i, line in enumerate(lines, 1):
                    if i in excluded:
                        continue
                    m = _LIST_ITEM_RE.match(line)
                    if not m:
                        continue
                    content = m.group(1).rstrip()
                    if not content.endswith(';'):
                        continue
                    visible = _LIST_INLINE_ANCHOR_RE.sub('', content, count=1)
                    formatted = _LIST_FORMATTED_START_RE.match(visible) is not None
                    if formatted or not visible[:1] or not visible[0].isupper():
                        continue
                    hits.append((i, line.strip()))
                if hits:
                    ok = False
                    total_hits += len(hits)
                    print(f"FILE     {_format_path(f)}")
                    for i, line in hits:
                        print(f"  {_format_location(f, i)}: {line}  "
                              "(start a semicolon-terminated item with a lowercase letter)")
    if ok:
        print("OK: list-item capitalization and punctuation are consistent.")
    else:
        print(f"\nTotal: {total_hits} semicolon-terminated list item(s) with uppercase plain-text starts.")
    return ok


# --------------------------------------------------------------------------
# CHECK REGISTRY
# --------------------------------------------------------------------------

CHECKS = {
    "examples-no-cyrillic": check_examples_no_cyrillic,
    "examples-no-trailing-whitespace": check_examples_no_trailing_whitespace,
    "examples-orphaned": check_examples_orphaned,
    "examples-parity": check_examples_parity,
    "images-dimension-parity": check_images_dimension_parity,
    "images-orphaned": check_images_orphaned,
    "nav-structure-parity": check_nav_structure_parity,
    "nav-duplicate-entries": check_nav_duplicate_entries,
    "pages-broken-refs": check_pages_broken_refs,
    "pages-missing-xref-text": check_pages_missing_xref_text,
    "pages-file-path-italics": check_pages_file_path_italics,
    "pages-heading-no-markup": check_pages_heading_no_markup,
    "pages-heading-no-period": check_pages_heading_no_period,
    "pages-line-parity": check_pages_line_parity,
    "pages-link-parity": check_pages_link_parity,
    "pages-literal-parity": check_pages_literal_parity,
    "pages-no-copyright-symbols": check_pages_no_copyright_symbols,
    "pages-no-curly-quotes": check_pages_no_curly_quotes,
    "pages-no-cyrillic": check_pages_no_cyrillic,
    "pages-no-invisible-chars": check_pages_no_invisible_chars,
    "pages-no-trailing-whitespace": check_pages_no_trailing_whitespace,
    "pages-no-unicode-dashes": check_pages_no_unicode_dashes,
    "pages-no-yo": check_pages_no_yo,
    "pages-orphaned": check_pages_orphaned,
    "pages-required-attrs": check_pages_required_attrs,
    "pages-ru-latin-homoglyphs": check_pages_ru_latin_homoglyphs,
    "pages-stray-backticks": check_pages_stray_backticks,
    "pages-structure-parity": check_pages_structure_parity,
    "pages-table-cell-periods": check_pages_table_cell_periods,
    "pages-table-empty-cells": check_pages_table_empty_cells,
    "pages-table-header": check_pages_table_header,
    "pages-shell-block-lang": check_pages_shell_block_lang,
    "pages-link-new-tab": check_pages_link_new_tab,
    "pages-link-text-markup": check_pages_link_text_markup,
    "pages-list-item-punctuation": check_pages_list_item_punctuation,
    "pages-link-text-comma": check_pages_link_text_comma,
    "pages-xref-own-product": check_pages_xref_own_product,
    "pages-image-alt": check_pages_image_alt,
    "pages-icon-svg": check_pages_icon_svg,
    "pages-xref-title": check_pages_xref_title,
    "pages-admonition-caption": check_pages_admonition_caption,
    "pages-heading-article": check_pages_heading_article,
    "pages-heading-gerund": check_pages_heading_gerund,
    "pages-terminology": check_pages_terminology,
    "pages-translation": check_pages_translation,
    "pages-unbalanced-delimiters": check_pages_unbalanced_delimiters,
    "pages-unbalanced-divs": check_pages_unbalanced_divs,
    "partials-orphaned": check_partials_orphaned,
    "tags-orphaned": check_tags_orphaned,
    "links-external": check_links_external,
}

# Rules with a legitimate repeated-pattern case: show them as suggest: warn.
_ADVISORY_CHECKS = {
    "nav-duplicate-entries",
}

# Checks whose logic is heuristic (no real AsciiDoc parser behind it) and can
# therefore misfire on legitimate content -- flagged in listings and the README
# so people treat their output as a review list, not a gate.
BETA_CHECKS = {
    "images-dimension-parity",
    "pages-file-path-italics",
    "pages-link-parity",
    "pages-literal-parity",
    "pages-list-item-punctuation",
    "pages-ru-latin-homoglyphs",
    "pages-structure-parity",
    "pages-table-cell-periods",
    "pages-table-header",
    "pages-shell-block-lang",
    "pages-terminology",
    "pages-translation",
    "links-external",   # not heuristic parsing, but network flakiness makes it advisory
}

# Network families run only when named (`check links`); there is no
# "everything" keyword that could trigger hundreds of HTTP requests.
_NETWORK_FAMILIES = {"links"}

# Deterministic but noisy cleanup checks omitted from family/default sweeps.
# Every check remains available through its explicit rule.
_OPT_IN_CHECKS = {
    "pages-no-trailing-whitespace",
    "examples-no-trailing-whitespace",
}


# --------------------------------------------------------------------------
# CHECK FAMILIES  (the `docs_tool check <family>` surface)
# --------------------------------------------------------------------------
#
# The flat CHECKS keys above stay the source of truth for check functions.
# FAMILIES is a routing layer on top: it groups the same checks by where a
# rule's authority comes from, which also predicts how deterministic a check
# is and whether it should block a commit.
#
#   FAMILIES[family][rule] = {scan-target: CHECKS-key}
#
# Selection rules (see _resolve_family_selection):
#   check <family>                       -> every default rule in the family, all targets
#   check <family> --<rule>              -> that rule's default target(s): usually
#                                           "pages", or RULE_DEFAULT_TARGETS[rule]
#   check <family> --<rule> --target X   -> that rule, target X
#   check <family> --target X            -> every rule in the family that has
#                                           a target X
#   --target all                         -> every target of whatever is selected
#
# TIERS and the per-rule _ADVISORY_CHECKS override are display-only: `list`/`show`
# render them as "suggest: block"/"suggest: warn", a hint for what a pre-commit
# hook should hard-fail on vs. just report. Nothing here changes how the tool exits --
# every run is 0 clean / 1 on findings regardless of family.
FAMILIES = {
    "chars": {                        # L0 -- Unicode / encoding
        "no-cyrillic":  {"pages": "pages-no-cyrillic", "examples": "examples-no-cyrillic"},
        "no-invisible": {"pages": "pages-no-invisible-chars"},
        "trailing-whitespace": {"pages": "pages-no-trailing-whitespace", "examples": "examples-no-trailing-whitespace"},
        # `dashes` is actually a style-guide rule ("every dash via --"), the
        # same Grammar-section source as ST04/ST05 -- kept here, not moved to
        # `style`, so it keeps chars' "suggest: block" tier. It's old and has
        # no known false-positive class, unlike ST04/ST05's "warn" default,
        # which reflects them being new/less battle-tested, not a difference
        # in what kind of rule this is.
        "dashes":       {"pages": "pages-no-unicode-dashes"},
        "homoglyphs":   {"pages": "pages-ru-latin-homoglyphs"},
    },
    "markup": {                       # L1 -- AsciiDoc spec
        "backticks":  {"pages": "pages-stray-backticks"},
        "delimiters": {"pages": "pages-unbalanced-delimiters"},
        "divs":       {"pages": "pages-unbalanced-divs"},
        "link-text-comma": {"pages": "pages-link-text-comma"},
    },
    "refs": {                         # L2 -- Antora reference resolution
        "broken":   {"pages": "pages-broken-refs"},
        "orphaned": {"pages": "pages-orphaned", "partials": "partials-orphaned",
                     "examples": "examples-orphaned", "images": "images-orphaned",
                     "tags": "tags-orphaned"},
        "missing-xref-text": {"pages": "pages-missing-xref-text"},
        "duplicate-nav": {"nav": "nav-duplicate-entries"},
    },
    "style": {                        # L3 -- Arenadata style guide
        "no-yo":              {"pages": "pages-no-yo"},
        "file-path-italics":  {"pages": "pages-file-path-italics"},
        "table-cell-periods": {"pages": "pages-table-cell-periods"},
        "no-curly-quotes":    {"pages": "pages-no-curly-quotes"},
        "no-copyright-symbols": {"pages": "pages-no-copyright-symbols"},
        "required-attrs":     {"pages": "pages-required-attrs"},
        "heading-period":     {"pages": "pages-heading-no-period"},
        "heading-markup":     {"pages": "pages-heading-no-markup"},
        "table-empty-cells":  {"pages": "pages-table-empty-cells"},
        "table-header":       {"pages": "pages-table-header"},
        "shell-block-lang":   {"pages": "pages-shell-block-lang"},
        "link-new-tab":       {"pages": "pages-link-new-tab"},
        "link-text-markup":   {"pages": "pages-link-text-markup"},
        "list-item-punctuation": {"pages": "pages-list-item-punctuation"},
        "xref-own-product":   {"pages": "pages-xref-own-product"},
        "image-alt":          {"pages": "pages-image-alt"},
        "icon-svg":           {"pages": "pages-icon-svg"},
        "xref-title":         {"pages": "pages-xref-title"},
        "admonition-caption": {"pages": "pages-admonition-caption"},
        "heading-article":    {"pages": "pages-heading-article"},
        "heading-gerund":     {"pages": "pages-heading-gerund"},
    },
    "terms": {                        # L4 -- controlled vocabulary (glossary)
        "terminology": {"pages": "pages-terminology"},
    },
    "l10n": {                         # L5 -- "RU mirrors EN"  (kept in LN## order)
        "lines":        {"pages": "pages-line-parity"},
        "structure":    {"pages": "pages-structure-parity"},
        "untranslated": {"pages": "pages-translation"},
        "examples":     {"examples": "examples-parity"},
        "nav":          {"nav": "nav-structure-parity"},
        "links":        {"pages": "pages-link-parity"},
        "literals":     {"pages": "pages-literal-parity"},
        "image-dimensions": {"images": "images-dimension-parity"},
    },
    "links": {                        # L6 -- the open web (network; runs only when named)
        "external": {"pages": "links-external"},
    },
}

RULE_DEFAULT_TARGETS = {
    "orphaned": "all",
}

TIERS = {
    "universal": ("chars", "markup", "refs"),   # deterministic  -> block by default
    "house":     ("style", "terms"),            # per-vendor      -> warn by default
    "relational": ("l10n",),                    # needs both trees -> warn by default
    "external":  ("links",),                    # network, non-deterministic -> warn
}

_SCAN_TARGETS = ("pages", "partials", "examples", "images", "tags", "nav")

# `--target` values, for rules that have more than one target (chars
# --no-cyrillic, chars --trailing-whitespace, refs --orphaned).
TARGET_DESC = {
    "pages":    "pages/ + partials/  (default for content checks)",
    "partials": "partials/ only",
    "examples": "examples/",
    "images":   "images/",
    "tags":     "tag:: / end:: regions (in pages/, partials/, examples/)",
    "nav":      "nav.adoc",
    "all":      "every target above",
}

_ALL_RULES = tuple(sorted({rule for fam in FAMILIES.values() for rule in fam}))

# Stable per-check identifiers, family-prefixed. The user-facing handle for a
# check: accepted by `show <id>`, printed by `list`. (Decoupling the selector
# from the Python function name; inline-suppression / JSON keying will build
# on these -- see cli-redesign.md phase 1/4.)
RULE_IDS = {
    "pages-no-cyrillic":          "CH01",
    "examples-no-cyrillic":       "CH02",
    "pages-no-invisible-chars":   "CH03",
    "pages-no-unicode-dashes":    "CH04",
    "pages-ru-latin-homoglyphs":  "CH05",
    "pages-no-trailing-whitespace": "CH06",
    "examples-no-trailing-whitespace": "CH07",
    "pages-stray-backticks":      "MK01",
    "pages-unbalanced-delimiters": "MK02",
    "pages-unbalanced-divs":      "MK03",
    "pages-link-text-comma":      "MK04",
    "pages-broken-refs":          "RF01",
    "pages-orphaned":             "RF02",
    "partials-orphaned":          "RF03",
    "examples-orphaned":          "RF04",
    "images-orphaned":            "RF05",
    "tags-orphaned":              "RF06",
    "pages-missing-xref-text":    "RF07",
    "nav-duplicate-entries":      "RF08",
    "pages-no-yo":                "ST01",
    "pages-file-path-italics":    "ST02",
    "pages-table-cell-periods":   "ST03",
    "pages-no-curly-quotes":      "ST04",
    "pages-no-copyright-symbols": "ST05",
    "pages-required-attrs":       "ST06",
    "pages-heading-no-period":    "ST07",
    "pages-heading-no-markup":    "ST08",
    "pages-table-empty-cells":    "ST09",
    "pages-table-header":         "ST18",
    "pages-shell-block-lang":     "ST19",
    "pages-link-new-tab":         "ST10",
    "pages-link-text-markup":     "ST22",
    "pages-list-item-punctuation": "ST23",
    "pages-xref-own-product":    "ST11",
    "pages-image-alt":            "ST12",
    "pages-icon-svg":             "ST20",
    "pages-xref-title":           "ST21",
    "pages-admonition-caption":   "ST14",
    "pages-heading-article":      "ST15",
    "pages-heading-gerund":       "ST17",
    "pages-terminology":          "TM01",
    "pages-line-parity":          "LN01",
    "pages-structure-parity":     "LN02",
    "pages-translation":          "LN03",
    "examples-parity":            "LN04",
    "nav-structure-parity":       "LN05",
    "pages-link-parity":          "LN06",
    "pages-literal-parity":       "LN07",
    "images-dimension-parity":    "LN08",
    "links-external":             "LK01",
}
_ID_TO_KEY = {v: k for k, v in RULE_IDS.items()}

# One-line "what it does" for `docs_tool list`. The full rationale/exceptions
# stay in each check_* function's docstring (docs_tool show <rule>).
SUMMARIES = {
    "pages-no-cyrillic":           "no Cyrillic characters in en/ files (RU text left in EN)",
    "examples-no-cyrillic":        "same check, over examples/ (all file types)",
    "pages-no-invisible-chars":    "no zero-width / invisible / bidi-control characters",
    "pages-no-trailing-whitespace": "no trailing ASCII spaces or tabs",
    "examples-no-trailing-whitespace": "same check, over examples/ (all file types)",
    "pages-no-unicode-dashes":     "no literal non-breaking hyphen or en/em dash -- use ASCII -/--",
    "pages-ru-latin-homoglyphs":   "Latin letters in ru/ prose that should be Cyrillic",
    "pages-stray-backticks":       "no line with an odd number of backticks",
    "pages-unbalanced-delimiters": "every block delimiter closed once includes are flattened",
    "pages-unbalanced-divs":      "every passthrough-embedded <div> gets its </div>, includes flattened",
    "pages-link-text-comma":      "a bare http(s) link's [...] holds 2+ unprotected commas -- always AsciiDoc-broken, never a style choice",
    "pages-broken-refs":           "every xref: / <<...>> / include:: / image: target resolves",
    "pages-missing-xref-text":     "every automatic-label <<...>> target has reference text",
    "nav-duplicate-entries":       "no repeated xref target within one module's navigation",
    "pages-orphaned":              "every pages/*.adoc reachable from some nav.adoc",
    "partials-orphaned":           "every tag-less partial pulled in by some include::",
    "examples-orphaned":           "every examples/ file pulled in by include::example$",
    "images-orphaned":             "every images/ file the target of an image: macro",
    "tags-orphaned":               "every tag::/end:: region pulled in by an include tag=",
    "pages-no-yo":                 "no ё/Ё in ru/ files (:page-author: exempt)",
    "pages-file-path-italics":     "file / directory names in prose need _italics_",
    "pages-table-cell-periods":    "a table cell's last sentence shouldn't end with a period (but the prose before a trailing NOTE should)",
    "pages-no-curly-quotes":       "no curly quotes (‘ ’ “ ”) -- house style uses straight ' and \"",
    "pages-no-copyright-symbols":  "no ©/®/™ -- write Hive, not Hive®",
    "pages-required-attrs":        ":page-productlogo:/:page-htmltitle:/:description: must all be set",
    "pages-heading-no-period":     "a heading's title text shouldn't end with a period",
    "pages-heading-no-markup":     "a heading's title text carries no font styles or links",
    "pages-table-empty-cells":     "a table cell with no meaningful value should hold -- instead of nothing",
    "pages-table-header":          "every table needs a header row once includes are flattened",
    "pages-shell-block-lang":      "a $-prompted block needs [source,console] and vice versa",
    "pages-link-new-tab":          "every external link opens in a new tab with opts=nofollow",
    "pages-link-text-markup":      "link labels carry no monospace, bold, or italic formatting",
    "pages-list-item-punctuation": "semicolon-terminated list items with unformatted uppercase starts",
    "pages-xref-own-product":      "internal xref: must not name this product's own component",
    "pages-image-alt":             "every image:: needs alt text",
    "pages-icon-svg":              "every inline icon (image:) uses .svg, not a raster format",
    "pages-xref-title":            "capitalized xref text must match its section's title",
    "pages-admonition-caption":    "every NOTE/TIP/WARNING/IMPORTANT/CAUTION needs a .Caption above it",
    "pages-heading-article":       "a heading shouldn't start with a/an/the",
    "pages-heading-gerund":        "a heading shouldn't start with a gerund + object -- use the infinitive",
    "pages-terminology":           "EN glossary term translated to a non-house-style RU word",
    "pages-line-parity":           "EN file and its RU counterpart have the same line count",
    "pages-structure-parity":      "EN and RU structural skeletons must match",
    "pages-link-parity":           "EN and RU must reference the same xref / image / URL targets",
    "pages-literal-parity":        "EN and RU must carry the same back-ticked literals",
    "pages-translation":           "RU line still identical to EN, or carrying English stopwords",
    "examples-parity":             "EN and RU examples/ must match (byte / comment-stripped)",
    "nav-structure-parity":        "EN and RU nav.adoc structure must match",
    "images-dimension-parity":     "EN and RU raster image files and pixel dimensions must match",
    "links-external":              "external http(s) links: 404 fails, redirects and unreachable flagged",
}

# Short label per family for `list`; tier -> commit disposition.
FAMILY_DESC = {
    "chars":  "Unicode / encoding",
    "markup": "AsciiDoc syntax",
    "refs":   "Antora reference resolution",
    "style":  "Arenadata house style",
    "terms":  "controlled vocabulary",
    "l10n":   "EN<->RU parity",
    "links":  "external URL health (network; run explicitly)",
}
_TIER_DISPOSITION = {"universal": "block", "house": "warn", "relational": "warn",
                     "external": "warn"}

# Which optional flags actually do something for a given rule, so `show` can
# offer examples that work instead of a generic list. Derived from the check
# bodies rather than guessed -- ExampleFlagMetadataTests re-derives them from
# the source and fails if a check gains or loses support without this being
# updated.
#
# The --page exceptions are listed rather than the rules that honour it: most
# do, and the whole-site checks are the memorable minority.
# Terse "what it flags" per rule, for the one-line-per-rule table in --help.
# Deliberately shorter than SUMMARIES: the table has to fit a terminal, and at
# a glance you want to pick the rule, not read its definition.
RULE_FLAGS = {
    "pages-no-cyrillic":           "Cyrillic in EN files",
    "pages-no-invisible-chars":    "zero-width characters",
    "pages-no-trailing-whitespace": "spaces/tabs",
    "pages-no-unicode-dashes":     "non-breaking hyphens and en/em dashes",
    "pages-ru-latin-homoglyphs":   "Latin letters in RU prose",
    "pages-stray-backticks":       "odd backtick count",
    "pages-unbalanced-delimiters": "unclosed block delimiter",
    "pages-unbalanced-divs":      "unclosed/unmatched <div>",
    "pages-link-text-comma":      "comma-corrupted link bracket",
    "pages-broken-refs":           "dead xref / include / image",
    "pages-missing-xref-text":     "automatic xref label unavailable",
    "nav-duplicate-entries":       "duplicate target in one nav tree",
    "pages-orphaned":              "defined but never referenced",
    "pages-no-yo":                 "ё in RU files",
    "pages-file-path-italics":     "file path not in italics",
    "pages-table-cell-periods":    "unwanted or missing period",
    "pages-no-curly-quotes":       "curly ’ “ ” quotes",
    "pages-no-copyright-symbols":  "© ® ™ symbols",
    "pages-required-attrs":        "missing page attribute",
    "pages-heading-no-period":     "heading ends with a period",
    "pages-heading-no-markup":     "heading has font styles or a link",
    "pages-table-empty-cells":     "empty table cell",
    "pages-table-header":          "table has no header row",
    "pages-shell-block-lang":      "wrong/missing [source,console]",
    "pages-link-new-tab":          "link missing ^ / opts=nofollow",
    "pages-link-text-markup":      "link text has font formatting",
    "pages-list-item-punctuation": "uppercase plain-text item ends with ;",
    "pages-xref-own-product":      "xref: names its own product",
    "pages-image-alt":             "image with no alt text",
    "pages-icon-svg":              "inline icon not .svg",
    "pages-xref-title":            "link text not the section title",
    "pages-admonition-caption":    "admonition with no caption",
    "pages-heading-article":       "heading starts with a/an/the",
    "pages-heading-gerund":        "heading uses gerund + object",
    "pages-terminology":           "off-glossary RU translation",
    "pages-line-parity":           "EN/RU line counts differ",
    "pages-structure-parity":      "EN/RU skeletons differ",
    "pages-link-parity":           "EN/RU link targets differ",
    "pages-literal-parity":        "EN/RU back-ticked literals differ",
    "pages-translation":           "RU line still English",
    "examples-parity":             "EN/RU examples differ",
    "nav-structure-parity":        "EN/RU nav differs",
    "images-dimension-parity":     "EN/RU image dimensions differ",
    "links-external":              "dead / redirected / unreachable",
}


def _rules_table():
    """One line per rule: ID, the command that runs it, what it flags. Built
    from the same tables the tool dispatches on, so it cannot drift from the
    real rule set. Multi-target rules collapse to a single row with an ID
    range (RF02-RF06) -- five near-identical rows would crowd out everything
    else in --help."""
    rows = []
    for fam, rules in FAMILIES.items():
        for rule, targets in rules.items():
            primary = targets.get("pages") or next(iter(targets.values()))
            ids = sorted(RULE_IDS[k] for k in targets.values())
            rid = ids[0] if len(ids) == 1 else f"{ids[0]}-{ids[-1]}"
            cmd = _check_command(primary)
            if len(targets) > 1:
                cmd += " [--target ...]"
            what = RULE_FLAGS.get(primary, SUMMARIES.get(primary, ""))
            if primary in _OPT_IN_CHECKS:
                what += " [opt-in]"
            if primary in _ADVISORY_CHECKS:
                what += " [advisory]"
            rows.append((rid, cmd, what))
    w_id = max(len(r[0]) for r in rows)
    out = ["Rules:"]
    out += [f"    {rid:<{w_id}}  {cmd}  {what}" for rid, cmd, what in rows]
    return "\n".join(out) + "\n"


_RULES_IGNORING_PAGE = {
    "nav-structure-parity", "nav-duplicate-entries", "pages-orphaned",
    "examples-orphaned", "images-orphaned",
}
# Repository-wide questions cannot be narrowed to selected pages. This also
# covers partial/tag orphan checks, whose functions still support direct
# filtered reporting but whose CLI invocations are global like every orphan
# target. Broken refs is not global: only its resolution context is site-wide.
_GLOBAL_CHECKS = _RULES_IGNORING_PAGE | {"partials-orphaned", "tags-orphaned"}
_RULES_WITH_EXTERNAL_ROOT = {
    "pages-unbalanced-delimiters", "pages-unbalanced-divs", "pages-broken-refs",
    "pages-missing-xref-text", "nav-duplicate-entries", "partials-orphaned",
    "examples-orphaned", "images-orphaned", "tags-orphaned", "pages-xref-title",
    "pages-table-header", "pages-required-attrs", "examples-no-cyrillic",
    "examples-no-trailing-whitespace", "examples-parity", "images-dimension-parity",
}


def _sibling_targets(key):
    """The other --target values the same rule can be pointed at, e.g.
    ('examples',) for CH01. Empty for a single-target rule."""
    for rules in FAMILIES.values():
        for targets in rules.values():
            if key in targets.values() and len(targets) > 1:
                return tuple(t for t, k in targets.items() if k != key)
    return ()


def _rule_examples(key):
    """Runnable `docs_tool` lines for one rule: the bare form first, then one
    per optional flag that changes what this particular rule does. Generated
    from _check_command so an example can't drift from the real syntax."""
    cmd = _check_command(key)
    out = [(f"./docs_tool.py {cmd}", "the whole site")]
    if key not in _GLOBAL_CHECKS:
        out.append((f"./docs_tool.py {cmd} --page resource_groups.adoc",
                    "one page, a directory, UNCOMMITTED, or BRANCH"))
    # One line per sibling target, named outright -- e.g. refs --orphaned's
    # four (partials/examples/images/tags) each get their own row. A vague
    # "another --target" here is exactly what leaves "how do I check
    # orphaned images" undiscoverable from `show orphaned`.
    for tgt in _sibling_targets(key):
        other = _check_command(_resolve_family_selection(
            _family_of(_rule_of(key)), {_rule_of(key)}, tgt)[0])
        out.append((f"./docs_tool.py {other}", f"over {tgt}/"))
    if key == "pages-terminology":
        out.append((f"./docs_tool.py {cmd} --glossary my-glossary.psv",
                    "explicit glossary (else *-glossary.psv)"))
    if key in _RULES_WITH_EXTERNAL_ROOT:
        out.append((f"./docs_tool.py {cmd} --external-root ADCM=../docs-adcm",
                    "resolve cross-repo refs"))
    if key == "links-external":
        out.append((f"./docs_tool.py {cmd} --offline", "just list the links, don't fetch"))
        out.append((f"./docs_tool.py {cmd} --show-unverified", "list the 403/429/5xx links too"))
        out.append((f"./docs_tool.py {cmd} --timeout 5", "shorter per-request timeout (default 10s)"))
        out.append((f"./docs_tool.py {cmd} --allow-domain intranet.example.com",
                    "skip a host you know is fine"))
        out.append((f"./docs_tool.py {cmd} --insecure", "skip TLS verification (missing local CA bundle)"))
        out.append((f"./docs_tool.py {cmd} --link-cache .link-cache.json", "cache results (off by default)"))
    return out


def _family_of(rule):
    """The family a rule name belongs to (rule names are unique
    across families), or None."""
    for fam, rules in FAMILIES.items():
        if rule in rules:
            return fam
    return None


def _resolve_family_selection(family, picked_rules, target):
    """Map a `check` invocation to an ordered, de-duplicated list of CHECKS
    keys. `family` is one FAMILIES key, or None for every non-network family
    (network families are only ever run when named -- there is no "all"
    keyword on this surface); `picked_rules` is a set (empty = whole
    family); `target` is a scan target, "all", or None. See the selection
    rules above FAMILIES."""
    if family is None:
        fams = [f for f in FAMILIES if f not in _NETWORK_FAMILIES]
    else:
        fams = [family]
    picked = set(picked_rules or ())
    out = []
    for fam in fams:
        for rule, targets in FAMILIES[fam].items():
            if picked and rule not in picked:
                continue
            if not picked and any(key in _OPT_IN_CHECKS for key in targets.values()):
                continue
            selected_target = target
            if picked and selected_target is None:
                selected_target = RULE_DEFAULT_TARGETS.get(rule)
                if selected_target is None:
                    selected_target = "pages" if "pages" in targets else next(iter(targets))
            if selected_target == "all":
                out.extend(targets.values())
            elif selected_target:
                if selected_target in targets:
                    out.append(targets[selected_target])
            else:
                out.extend(targets.values())
    seen = set()
    return [k for k in out if k and not (k in seen or seen.add(k))]


# ==========================================================================
# SYNC: align a RU page's structure/content with its EN counterpart after an
# EN edit. Ported from sync_pages_from_en.py -- see that tool's original
# docstring (preserved below) for the detailed design rationale.
# ==========================================================================
"""
Never touches the EN file. Aligns the RU file's structural "skeleton"
(headings, anchors, delimited blocks, option/flag terms, code lines) to EN's,
and copies in new or changed EN lines verbatim (left untranslated) wherever
RU has nothing corresponding yet. Existing RU prose is never rewritten or
removed -- only technical tokens that must be byte-identical across
languages (flag names, code/command lines, include paths, ids) are corrected
when they've drifted (e.g. a stale `plpythonu` left behind after EN moved to
`plpython3u`).
"""

EN_MARK = "en/modules/"
RU_MARK = "ru/modules/"

DELIM_RE = re.compile(r'^(?:-{2}|-{4,}|\.{4,}|={4,}|\*{4,}|\|={3,})$')
CODE_DELIM_RE = re.compile(r'^(?:-{4,}|\.{4,})$')

HEADING_RE = re.compile(r'^(=+)\s+\S')
ID_RE = re.compile(r'^\[#([\w-]+)]\s*$')
DOCATTR_RE = re.compile(r'^:([\w-]+):')
ATTR_RE = re.compile(r'^\[[^\[\]].*]\s*$')
INCLUDE_RE = re.compile(r'^include::')
BLOCKTITLE_RE = re.compile(r'^\.[^.\s]')
TERM_RE = re.compile(r'^(\[\[[\w-]+])?(.+)::\s*$')
ALL_CAPS_TERM_RE = re.compile(r'^[A-Z][A-Z0-9_]*(\s*,\s*[A-Z][A-Z0-9_]*)*$')
XREF_ITEM_RE = re.compile(r'^[*.]+\s*xref:([^\[]+)\[[^\]]*]\s*$')

CELL_KEY_RE = re.compile(r'^\|([A-Z][A-Z0-9_]+)\b(.*)$')
CELL_KEY_PLACEHOLDER_RE = re.compile(r'''^\s*['"]?<''')
CELL_KEY_CAPS_ONLY_RE = re.compile(r'^[A-Z0-9_,\s]+$')
CELL_LITERAL_RE = re.compile(r'^\|([a-z][a-z0-9_]*|-+)$')


def _is_cell_key(line):
    if CELL_LITERAL_RE.match(line):
        return True
    m = CELL_KEY_RE.match(line)
    if not m:
        return False
    rest = m.group(2)
    if not rest.strip():
        return True
    if CELL_KEY_PLACEHOLDER_RE.match(rest):
        return True
    if '\\|' in rest:
        return True
    if CELL_KEY_CAPS_ONLY_RE.match(rest):
        return True
    return False


COMMENT_IN_CODE_RE = re.compile(r'^\s*(#|--|//)\s')
STALE_MARK_RE = re.compile(r'^// STALE VERSION:')
ORPHAN_MARK_RE = re.compile(r'^// POSSIBLY ORPHANED:')
COMMENT_LINE_RE = re.compile(r'^//')
SYNC_CYRILLIC_RE = re.compile(r'[Ѐ-ӿ]')

FORCE_SYNC_TYPES = {"DELIM", "ID", "ATTR", "INCLUDE", "TERM", "CODE", "CONT", "CELLKEY"}


def sync_classify(line, stack):
    stripped = line.strip()

    if STALE_MARK_RE.match(stripped):
        return ("STALEMARK",)
    if ORPHAN_MARK_RE.match(stripped):
        return ("ORPHANMARK",)

    if DELIM_RE.match(stripped):
        if stack and stack[-1] == stripped:
            stack.pop()
        else:
            stack.append(stripped)
        return ("DELIM", stripped)

    if stack and CODE_DELIM_RE.match(stack[-1]):
        if stripped == "":
            return ("BLANK",)
        if COMMENT_IN_CODE_RE.match(line):
            return ("COMMENT",)
        return ("CODE", line)

    if COMMENT_LINE_RE.match(stripped):
        return ("COMMENT",)

    if stripped == "":
        return ("BLANK",)

    if stripped == "+":
        return ("CONT", "+")

    m = HEADING_RE.match(line)
    if m:
        return ("HEADING", len(m.group(1)))

    m = ID_RE.match(line)
    if m:
        return ("ID", m.group(1))

    m = DOCATTR_RE.match(line)
    if m:
        return ("DOCATTR", m.group(1))

    if ATTR_RE.match(line):
        return ("ATTR", line)

    if INCLUDE_RE.match(line):
        return ("INCLUDE", line)

    m = XREF_ITEM_RE.match(line)
    if m:
        return ("XREFITEM", m.group(1))

    if BLOCKTITLE_RE.match(line):
        return ("BLOCKTITLE",)

    if not SYNC_CYRILLIC_RE.search(line) and _is_cell_key(line):
        return ("CELLKEY", stripped)

    m = TERM_RE.match(line)
    if m:
        content = m.group(2).strip()
        if content.startswith(("-", "`")) or ALL_CAPS_TERM_RE.match(content):
            return ("TERM", line)
        return ("TERMX",)

    return ("PROSE",)


def sync_signatures(lines):
    stack = []
    return [sync_classify(line, stack) for line in lines]


GENERIC_TYPES = {"PROSE", "COMMENT", "HEADING", "BLOCKTITLE", "TERMX"}


def matching_signatures(sigs, side):
    out = []
    for idx, sig in enumerate(sigs):
        if sig[0] in GENERIC_TYPES:
            out.append((sig[0], side, idx))
        else:
            out.append(sig)
    return out


def _sync_pair(en_l, ru_l, sig_type, replaced, en_idx, force_synced):
    if sig_type in FORCE_SYNC_TYPES and en_l != ru_l and not SYNC_CYRILLIC_RE.search(ru_l):
        replaced.append((ru_l, en_l))
        force_synced.add(en_idx)
        return en_l
    return ru_l


def _front_pair_and_append(en_slice, ru_slice, en_sig_slice, ru_sig_slice, out, inserted, replaced, pairs, en_base, ru_base, force_synced, orphaned):
    ei = ri = 0
    while ei < len(en_slice) and ri < len(ru_slice):
        if ru_sig_slice[ri][0] in ("STALEMARK", "ORPHANMARK"):
            out.append(ru_slice[ri])
            ri += 1
            continue
        en_type, ru_type = en_sig_slice[ei][0], ru_sig_slice[ri][0]
        if en_type != ru_type:
            en_rest_types = [t[0] for t in en_sig_slice[ei:]]
            ru_rest_types = [t[0] for t in ru_sig_slice[ri:]]
            if len(en_rest_types) > len(ru_rest_types) and en_rest_types[-len(ru_rest_types):] == ru_rest_types:
                prefix_len = len(en_rest_types) - len(ru_rest_types)
                extra = en_slice[ei:ei + prefix_len]
                out.extend(extra)
                inserted.append(extra)
                ei += prefix_len
                continue
            if len(ru_rest_types) > len(en_rest_types) and ru_rest_types[-len(en_rest_types):] == en_rest_types:
                prefix_len = len(ru_rest_types) - len(en_rest_types)
                extra = ru_slice[ri:ri + prefix_len]
                start_pos = len(out)
                out.extend(extra)
                orphaned.append((start_pos, extra))
                ri += prefix_len
                continue
            start_pos = len(out)
            out.append(ru_slice[ri])
            orphaned.append((start_pos, [ru_slice[ri]]))
            out.append(en_slice[ei])
            inserted.append([en_slice[ei]])
            ei += 1
            ri += 1
            continue
        out.append(_sync_pair(en_slice[ei], ru_slice[ri], en_type, replaced, en_base + ei, force_synced))
        pairs.append((en_base + ei, ru_base + ri))
        ei += 1
        ri += 1
    if ei < len(en_slice):
        extra = en_slice[ei:]
        out.extend(extra)
        inserted.append(extra)
    if ri < len(ru_slice):
        extra = ru_slice[ri:]
        start_pos = len(out)
        out.extend(extra)
        orphaned.append((start_pos, extra))


def _align_replace_span(en_slice, ru_slice, en_sig_slice, ru_sig_slice, out, inserted, replaced, pairs, en_base, ru_base, force_synced, orphaned):
    en_types = matching_signatures(en_sig_slice, "EN")
    ru_types = matching_signatures(ru_sig_slice, "RU")
    sm2 = difflib.SequenceMatcher(a=en_types, b=ru_types, autojunk=False)

    for tag, i1, i2, j1, j2 in sm2.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                out.append(_sync_pair(
                    en_slice[i1 + k], ru_slice[j1 + k], en_sig_slice[i1 + k][0], replaced,
                    en_base + i1 + k, force_synced,
                    ))
                pairs.append((en_base + i1 + k, ru_base + j1 + k))
        elif tag == "delete":
            new_lines = en_slice[i1:i2]
            out.extend(new_lines)
            inserted.append(new_lines)
        elif tag == "insert":
            extra = ru_slice[j1:j2]
            start_pos = len(out)
            out.extend(extra)
            orphaned.append((start_pos, extra))
        elif tag == "replace":
            _front_pair_and_append(
                en_slice[i1:i2], ru_slice[j1:j2], en_sig_slice[i1:i2], ru_sig_slice[j1:j2],
                out, inserted, replaced, pairs, en_base + i1, ru_base + j1, force_synced, orphaned,
                                                )


def sync_merge(en_lines, ru_lines, pins=None):
    en_sigs = sync_signatures(en_lines)
    ru_sigs = sync_signatures(ru_lines)
    if pins:
        for en_idx, ru_idx in pins.items():
            if en_sigs[en_idx][0] in GENERIC_TYPES and ru_sigs[ru_idx][0] in GENERIC_TYPES:
                en_sigs[en_idx] = ("PINNED", ru_idx)
                ru_sigs[ru_idx] = ("PINNED", ru_idx)
    en_match = matching_signatures(en_sigs, "EN")
    ru_match = matching_signatures(ru_sigs, "RU")
    sm = difflib.SequenceMatcher(a=en_match, b=ru_match, autojunk=False)

    out = []
    inserted = []
    replaced = []
    pairs = []
    force_synced = set()
    orphaned = []

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.extend(ru_lines[j1:j2])
            for k in range(i2 - i1):
                pairs.append((i1 + k, j1 + k))
        elif tag == "delete":
            new_lines = en_lines[i1:i2]
            out.extend(new_lines)
            inserted.append(new_lines)
        elif tag == "insert":
            extra = ru_lines[j1:j2]
            start_pos = len(out)
            out.extend(extra)
            orphaned.append((start_pos, extra))
        elif tag == "replace":
            _align_replace_span(
                en_lines[i1:i2], ru_lines[j1:j2], en_sigs[i1:i2], ru_sigs[j1:j2],
                out, inserted, replaced, pairs, i1, j1, force_synced, orphaned,
            )

    return out, inserted, replaced, pairs, force_synced, orphaned


def _content_diff_pins(old_en_lines, new_en_lines, ru_lines):
    """Lines unchanged between the EN file's previous and current revision
    can shift position when new content is inserted elsewhere -- e.g. a new
    bullet added before an existing one in an anchor-free list. sync_merge
    then has nothing but raw position to align RU against, and can pair the
    shifted-but-unchanged EN line with the wrong RU line (see pg_depend's
    PARTITION_PRI bullet landing on the pre-existing PIN bullet's RU text).

    Since old-EN-vs-new-EN is a same-language exact-text diff, it can find
    that unchanged content with certainty. Combined with a baseline
    old-EN-to-RU alignment (RU should already mirror old EN structurally
    from the last successful sync), this recovers new-EN-index -> RU-index
    pins for content sync_merge would otherwise have to guess about."""
    if not old_en_lines or not ru_lines:
        return {}
    baseline_pairs = sync_merge(old_en_lines, ru_lines)[3]
    old_to_ru = dict(baseline_pairs)
    pins = {}
    used_ru = set()
    sm = difflib.SequenceMatcher(a=old_en_lines, b=new_en_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            continue
        for k in range(i2 - i1):
            ru_idx = old_to_ru.get(i1 + k)
            if ru_idx is not None and ru_idx not in used_ru:
                pins[j1 + k] = ru_idx
                used_ru.add(ru_idx)
    return pins


def _sync_merge_safe(en_lines, ru_lines, old_en_lines):
    """Runs the plain structural merge first, and only reaches for the
    old-EN-diff pins (see _content_diff_pins) when there's actually
    something to fix. Skipping pins on an already-clean file matters
    because the pins' baseline old-EN<->RU alignment assumes RU still
    mirrors old EN -- if RU was already hand-updated ahead of the tool
    (e.g. a manual fix applied before re-running sync), that assumption
    breaks and pins can misalign a file that was already fine."""
    plain = sync_merge(en_lines, ru_lines)
    if plain[0] == ru_lines or not old_en_lines:
        return plain
    pins = _content_diff_pins(old_en_lines, en_lines, ru_lines)
    if not pins:
        return plain
    return sync_merge(en_lines, ru_lines, pins=pins)


HUNK_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')


def _last_commit_touching(path: Path):
    result = subprocess.run(
        ["git", "log", "-1", "--format=%H", "--", str(path)],
        capture_output=True, text=True,
    )
    sha = result.stdout.strip()
    return sha or None


def _git_show(ref: str, path: Path):
    result = subprocess.run(
        ["git", "show", f"{ref}:{path.as_posix()}"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def _git_diff_hunks(ref: str, path: Path):
    result = subprocess.run(
        ["git", "diff", "--unified=0", ref, "--", str(path)],
        capture_output=True, text=True,
    )
    hunks = []
    current = None
    for line in result.stdout.splitlines():
        m = HUNK_RE.match(line)
        if m:
            if current:
                hunks.append(current)
            old_start, old_count, new_start, new_count = m.groups()
            current = {
                "old_count": int(old_count) if old_count is not None else 1,
                "new_start": int(new_start),
                "new_count": int(new_count) if new_count is not None else 1,
                "minus": [], "plus": [],
            }
        elif current is not None and line.startswith("-") and not line.startswith("---"):
            current["minus"].append(line[1:])
        elif current is not None and line.startswith("+") and not line.startswith("+++"):
            current["plus"].append(line[1:])
    if current:
        hunks.append(current)
    return hunks


def find_reworded_lines(en_path: Path, ru_path: Path, en_lines, ru_lines, pairs, force_synced, ref: str = None):
    ref = ref or _last_commit_touching(ru_path)
    if not ref:
        return None, []

    ru_touched = set()
    for h in _git_diff_hunks(ref, ru_path):
        if h["new_count"] == 0:
            continue
        ru_touched.update(range(h["new_start"], h["new_start"] + h["new_count"]))

    hunks = _git_diff_hunks(ref, en_path)
    en_to_ru = dict(pairs)
    findings = []
    for h in hunks:
        if h["old_count"] == 0 or h["new_count"] == 0:
            continue
        for k in range(h["new_count"]):
            new_lineno = h["new_start"] + k
            en_idx = new_lineno - 1
            if en_idx in force_synced:
                continue
            ru_idx = en_to_ru.get(en_idx)
            if ru_idx is None:
                continue
            if (ru_idx + 1) in ru_touched:
                continue
            old_en = h["minus"][k] if k < len(h["minus"]) else None
            findings.append({
                "lineno": new_lineno,
                "old_en": old_en,
                "new_en": en_lines[en_idx],
                "ru_lineno": ru_idx + 1,
                "ru": ru_lines[ru_idx],
            })
    return ref, findings


def apply_stale_markers(ru_lines, reworded):
    marked = list(ru_lines)
    count = 0
    for f in sorted(reworded, key=lambda f: f["ru_lineno"], reverse=True):
        ru_idx = f["ru_lineno"] - 1
        if marked[ru_idx] == f["new_en"]:
            continue
        old_ru = marked[ru_idx]
        marked[ru_idx] = f["new_en"]
        marked.insert(ru_idx + 1, f"// STALE VERSION: {old_ru}")
        count += 1
    return marked, count


ORPHAN_MARKER_TEXT = (
    "// POSSIBLY ORPHANED: no EN counterpart found nearby -- "
    "review whether this was intentionally removed upstream"
)


def _visible_orphan_offsets(block, already_reported):
    return [
        o for o, l in enumerate(block)
        if l.strip() and not STALE_MARK_RE.match(l.strip())
           and not ORPHAN_MARK_RE.match(l.strip())
           and not COMMENT_LINE_RE.match(l.strip()) and l not in already_reported
    ]


def apply_orphan_markers(ru_lines, orphaned, already_reported):
    marked = list(ru_lines)
    positions = set()
    for start_pos, block in orphaned:
        offsets = _visible_orphan_offsets(block, already_reported)
        if offsets:
            positions.add(start_pos + offsets[0])
    count = 0
    for pos in sorted(positions, reverse=True):
        if pos > 0 and ORPHAN_MARK_RE.match(marked[pos - 1].strip()):
            continue
        marked.insert(pos, ORPHAN_MARKER_TEXT)
        count += 1
    return marked, count


def ru_path_for(en_path: Path) -> Path:
    parts = en_path.parts
    lang_index = None
    for i, part in enumerate(parts):
        if part != "modules":
            continue
        if i >= 1 and parts[i - 1] == "en":
            lang_index = i - 1
            break
        if i >= 2 and parts[i - 2] == "en":
            lang_index = i - 2
            break
    if lang_index is None:
        _usage_error(f"error: path does not look like an EN page (missing "
                     f"'{EN_MARK}' or 'en/<component>/modules/'): {en_path}")
    return Path(*parts[:lang_index], "ru", *parts[lang_index + 1:])


def _resolve_page_stem(name_parts):
    """Every EN pages/partials .adoc file (across all discovered modules)
    whose content-relative path (.adoc stripped) ends with `name_parts` --
    the same suffix-matching convention --page's NAME already uses (see
    _page_allowed). Backs sync's fallback when its argument (already
    validated to end in .adoc) isn't an existing path: lets sync take a
    bare filename like "analyzedb.adoc", or a directory-qualified one like
    "reference/gp_toolkit/gp_ao_diskquota_no_perm_map.adoc" to disambiguate
    a same-named file in two different directories, instead of always
    requiring the full relative path."""
    matches = []
    for _, en_modules_root, _ in _discover_component_roots():
        if not en_modules_root.is_dir():
            continue
        for en_root in en_modules_root.iterdir():
            if not en_root.is_dir():
                continue
            for subdir in ("pages", "partials"):
                for f in _iter_files(en_root / subdir, ".adoc"):
                    relparts_stem = _content_relparts_stem(f)
                    if relparts_stem is not None and _ends_with_parts(relparts_stem, name_parts):
                        matches.append(f)
    return matches


def run_sync(en_file: str, dry_run: bool):
    if not en_file.endswith(".adoc"):
        _usage_error(f"error: sync {en_file!r} must end with .adoc -- "
                  f"AsciiDoc/Antora has no separate topic-id, the filename is the identifier.")
    en_path = Path(en_file)
    if not en_path.is_file():
        # Not an existing path -- try resolving it as a --page-style bare or
        # directory-qualified filename (e.g. "analyzedb.adoc" or
        # "reference/gp_toolkit/gp_ao_diskquota_no_perm_map.adoc") against
        # the discovered EN pages/partials instead of immediately failing.
        name_parts = tuple(p for p in en_file[:-len(".adoc")].split("/") if p)
        matches = _resolve_page_stem(name_parts)
        if len(matches) == 1:
            en_path = matches[0]
        elif len(matches) > 1:
            listing = "\n".join(f"  {m}" for m in sorted(str(m) for m in matches))
            _usage_error(f"error: sync {en_file!r} matches multiple files -- pass a full path to disambiguate:\n{listing}")
        else:
            _usage_error(f"error: not a file, and no page/partial named {en_file!r}: {en_path}")

    ru_path = ru_path_for(en_path)
    en_lines = (_read_text(en_path) or "").splitlines()
    ru_existed = ru_path.is_file()

    if ru_existed:
        ru_lines = (_read_text(ru_path) or "").splitlines()
    else:
        print(f"NOTE: {_format_path(ru_path)} does not exist yet -- creating it as a full (untranslated) copy of EN.")
        ru_lines = []

    ref = None
    old_en_lines = None
    if ru_existed:
        ref = _last_commit_touching(ru_path)
        if ref:
            old_en_text = _git_show(ref, en_path)
            if old_en_text is not None:
                old_en_lines = old_en_text.splitlines()

    merged, inserted, replaced, pairs, force_synced, orphaned = _sync_merge_safe(en_lines, ru_lines, old_en_lines)

    reworded, marked = [], 0
    if ru_existed:
        ref, reworded = find_reworded_lines(en_path, ru_path, en_lines, ru_lines, pairs, force_synced, ref=ref)
        if reworded:
            ru_lines_marked, marked = apply_stale_markers(ru_lines, reworded)
            if marked:
                merged, inserted, replaced, pairs, force_synced, orphaned = _sync_merge_safe(en_lines, ru_lines_marked, old_en_lines)

    already_reported = set()
    for f in reworded:
        already_reported.add(f["new_en"])
        already_reported.add(f["ru"])
        if f["old_en"] is not None:
            already_reported.add(f["old_en"])
    for old, new in replaced:
        already_reported.add(old)
        already_reported.add(new)
    for block in inserted:
        already_reported.update(block)

    merged, orphan_marked = apply_orphan_markers(merged, orphaned, already_reported)

    structurally_synced = merged == ru_lines

    if structurally_synced:
        print(f"OK: {_format_path(ru_path)} already matches the EN structure/content; nothing to do structurally.")
    elif dry_run:
        diff = difflib.unified_diff(
            ru_lines, merged,
            fromfile=str(ru_path), tofile=str(ru_path) + " (proposed)",
            lineterm="",
        )
        print("\n".join(diff))
    else:
        ru_path.parent.mkdir(parents=True, exist_ok=True)
        ru_path.write_text("\n".join(merged) + "\n", encoding="utf-8")
        print(f"Updated {_format_path(ru_path)}")

    real_inserted = []
    for block in inserted:
        visible = [l for l in block if not COMMENT_LINE_RE.match(l.strip())]
        if any(l.strip() for l in visible):
            real_inserted.append(visible)

    if real_inserted:
        total = sum(len(b) for b in real_inserted)
        print(f"\nInserted {total} new line(s) from EN across {len(real_inserted)} block(s), left untranslated:")
        for block in real_inserted:
            for l in block:
                print(f"  + {l}")
            print()

    if replaced:
        print(f"Synced {len(replaced)} stale technical line(s) (flags/code/ids/paths) to match EN:")
        for old, new in replaced:
            print(f"  - {old}")
            print(f"  + {new}")

    if marked:
        print(f"\nMarked {marked} reworded line(s) (EN wording changed since {ref[:10]} on lines the aligner")
        print("otherwise left untouched): new EN sentence copied in, old RU preserved as a `// STALE VERSION:` comment:")
        for f in reworded:
            if f["ru"] == f["new_en"]:
                continue
            print(f"\n  EN:{f['lineno']} / RU:{f['ru_lineno']}")
            print(f"    {f['new_en']}")
            print(f"    // STALE VERSION: {f['ru']}")

    if ru_existed and ref is None:
        print(f"\nNOTE: no git history found for {_format_path(ru_path)}; skipped the reworded-line check.")

    real_orphaned = []
    for _, block in orphaned:
        visible = [block[o] for o in _visible_orphan_offsets(block, already_reported)]
        if visible:
            real_orphaned.append(visible)
    if real_orphaned:
        total = sum(len(b) for b in real_orphaned)
        print(f"\nPOSSIBLY ORPHANED: {total} RU line(s) across {len(real_orphaned)} block(s) have no EN counterpart")
        print("anywhere nearby (left in place, not deleted -- review whether EN removed this on purpose).")
        if orphan_marked:
            print(f"Marked {orphan_marked} of them with a `// POSSIBLY ORPHANED:` comment right before the block, "
                  "so it's visible directly in the file:")
        for block in real_orphaned:
            for l in block:
                print(f"  ? {l}")
            print()

    if real_inserted or replaced or marked:
        print("\nNext: run ./docs_tool.py check l10n --untranslated to locate the newly untranslated lines for translation.")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _discover_page_completions():
    """Return file and directory candidates for --page/sync completion.
    Directory candidates end in `/` so path completion can continue. Files
    include every accepted suffix-qualified form, from the bare filename to
    the full content-relative path, across EN/RU pages and partials."""
    names = set()
    dirs = set()
    for _, en_modules_root, ru_modules_root in _discover_component_roots():
        for modules_root in (en_modules_root, ru_modules_root):
            if not modules_root.is_dir():
                continue
            for module in modules_root.iterdir():
                if not module.is_dir():
                    continue
                for subdir in ("pages", "partials"):
                    for f in _iter_files(module / subdir, ".adoc"):
                        rel = _content_relpath(f)
                        if rel is None:
                            continue
                        parts = rel.parts[:-1]
                        for i in range(len(parts), -1, -1):
                            names.add("/".join(parts[i:] + (f.name,)))
                        for i in range(1, len(parts) + 1):
                            dirs.add("/".join(parts[:i]) + "/")
    return names, dirs


def _complete_page_name(**kwargs):
    """argcomplete completer for sync: every EN/RU pages/partials .adoc
    filename (bare, no path -- matching what EN_FILE accepts), since
    sync's single-file target can't be a directory."""
    names, _ = _discover_page_completions()
    return sorted(names)


def _complete_page_or_dir_name(**kwargs):
    """argcomplete completer for --page: filenames plus every
    content-relative directory, since --page can also scope a whole
    subtree (unlike sync's single-file-only target)."""
    names, dirs = _discover_page_completions()
    return sorted(names | dirs)


def _complete_family(prefix="", parsed_args=None, **kwargs):
    """argcomplete completer for the 'check' FAMILY positional. Returns an
    ordered {name: description} map so the shell lists the families in
    writing-quality-pyramid order (chars -> links), not sorted, and shows
    each one's one-liner instead of a shared blob. Families already on the
    line are dropped."""
    already = set(getattr(parsed_args, "families", None) or [])
    return {k: v for k, v in FAMILY_DESC.items()
            if k.startswith(prefix) and k not in already}


def _complete_show_name(prefix="", **kwargs):
    """argcomplete completer for the 'show' RULE positional: every rule
    name, its rule ID, and 'all'."""
    cands = {"all", *_ALL_RULES, *RULE_IDS.values()}
    return sorted(c for c in cands if c.startswith(prefix))


def _complete_list_what(prefix="", **kwargs):
    """argcomplete completer for the optional 'list' argument."""
    return [w for w in ("rules", "targets", "external-roots") if w.startswith(prefix)]


if argcomplete:
    class _CheckCompletionFinder(argcomplete.CompletionFinder):
        """Tailor `check <family> <TAB>` to the family already on the line:

        * re-offer that family's --<rule> flags (registered help=SUPPRESS
          so `check -h` stays short, which also hides them from completion)
          -- `check l10n <TAB>` suggests --lines/--structure/..., not --no-yo;
        * drop flags that do nothing for the chosen families -- no
          --show-unverified / --glossary under `check l10n` (see
          _FLAG_FAMILY_SCOPE)."""

        def collect_completions(self, active_parsers, parsed_args, cword_prefix):
            comps = super().collect_completions(active_parsers, parsed_args, cword_prefix)
            fams = [f for f in (getattr(parsed_args, "families", None) or []) if f in FAMILIES]
            if fams:
                chosen = set(fams)
                comps = [c for c in comps if c not in _FLAG_FAMILY_SCOPE
                         or (_FLAG_FAMILY_SCOPE[c] & chosen)]
            if len(fams) == 1:
                for rule, targets in FAMILIES[fams[0]].items():
                    flag = "--" + rule
                    if flag.startswith(cword_prefix) and flag not in comps:
                        comps.append(flag)
                        primary = targets.get("pages") or next(iter(targets.values()))
                        # RULE_FLAGS, not SUMMARIES: --orphaned's SUMMARIES text
                        # ("every pages/*.adoc reachable from some nav.adoc") is
                        # true only for the default target and actively wrong
                        # once --target images/tags is added (same reason
                        # _rules_table() uses RULE_FLAGS for this row in --help).
                        self._display_completions[flag] = (
                            RULE_FLAGS.get(primary) or SUMMARIES.get(primary, ""))
            return comps
else:
    _CheckCompletionFinder = None


def _require_a_docs_tree():
    """Abort unless this looks like a docs repo root. Without it, running
    from the wrong directory scans nothing and every check reports "OK:" --
    a clean pass over content that was never read, which is worse than an
    error (same reasoning as the --external-root warning above)."""
    if _discover_component_roots():
        return
    _usage_error(f"error: no {EN_MODULES_ROOT}/, {RU_MODULES_ROOT}/, or nested "
                 f"<lang>/<component>/modules/ found in {Path.cwd()} -- "
                 "run docs_tool from the docs repo root")


def _run_tesseract(tesseract, path, lang):
    return subprocess.run(
        [tesseract, str(path), "stdout", "-l", lang],
        capture_output=True)


class _OcrProgress:
    def __init__(self, total):
        self.total = total
        self.completed = 0
        self.tty = sys.stderr.isatty()
        self._last_length = 0
        self._visible = False

    def _draw(self, name=""):
        filled = self.completed * 20 // self.total
        bar = "=" * filled + " " * (20 - filled)
        line = (f"\rOCR: [{bar}] {self.completed / self.total:>3.0%} "
                f"{self.completed}/{self.total}  {name[-40:]}")
        padding = " " * max(0, self._last_length - len(line) + 1)
        print(line + padding, end="", file=sys.stderr, flush=True)
        self._last_length = len(line) - 1
        self._visible = True

    def start(self, path):
        if self.tty:
            self._draw(path.name)
        else:
            print(f"  extracting text: {self.completed + 1}/{self.total}  {path.name}",
                  file=sys.stderr, flush=True)

    def finish_one(self):
        self.completed += 1
        if self.tty:
            self._draw()

    def clear(self):
        if self.tty and self._visible:
            print(f"\r{' ' * self._last_length}\r", end="", file=sys.stderr, flush=True)
            self._visible = False

    def done(self):
        if self.tty:
            self._draw()
            print(file=sys.stderr, flush=True)
            self._visible = False


def run_extract_text(head=None, base=None, lang="eng+rus", page=None):
    """Extract text from repository images selected by the optional page scope."""
    if page == "BRANCH":
        image_paths = _git_branch_image_paths(head, base)
    elif page:
        _apply_page_filter([page])
        image_paths = _referenced_image_paths()
    else:
        image_paths = _all_repo_image_paths()
    if not image_paths:
        if page == "BRANCH":
            print("OK: no new or updated images found in base...head.")
        elif page:
            print(f"OK: no referenced images found for --page {page}.")
        else:
            print("OK: no raster images found in the repository.")
        return True
    tesseract = shutil.which("tesseract")
    if tesseract is None:
        _usage_error("error: extract-text requires the 'tesseract' executable on PATH")

    fd, output_name = tempfile.mkstemp(prefix="docs-tool-ocr-", suffix=".txt")
    ok = True
    progress = _OcrProgress(len(image_paths))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            for path in image_paths:
                progress.start(path)
                output.write(f"===== {path.as_posix()} =====\n")
                error = None
                try:
                    result = _run_tesseract(tesseract, path, lang)
                except OSError as exc:
                    error = str(exc)
                else:
                    if result.returncode != 0:
                        error = (result.stderr.decode("utf-8", errors="replace").strip()
                                 or f"tesseract exited with status {result.returncode}")
                if error is not None:
                    ok = False
                    output.write(f"[OCR ERROR: {error}]\n\n")
                    progress.clear()
                    print(f"ERROR  {_format_path(path)}\n  {error}", file=sys.stderr)
                    progress.finish_one()
                    continue

                text = result.stdout.decode("utf-8", errors="replace")
                output.write(text)
                if text and not text.endswith("\n"):
                    output.write("\n")
                output.write("\n")
                if not text.strip():
                    progress.clear()
                    print(f"warning: no text recognized in {_format_path(path)}", file=sys.stderr)
                progress.finish_one()
    except KeyboardInterrupt:
        progress.clear()
        try:
            os.unlink(output_name)
        except OSError:
            pass
        raise
    progress.done()
    print(f"TEXT  {_format_path(output_name)}")
    return ok


def _parse_explicit_page_names(names):
    """--page values (dynamic selectors already filtered out) into ({file-stem
    tuples}, {directory-prefix tuples}) -- the split both _apply_page_filter
    and _reject_unmatched_page_filters need, factored out so a --repo
    loop's upfront cross-repo match sweep (_run_multi_repo_check) doesn't
    have to duplicate it."""
    out_names, out_dirs = set(), set()
    for name in names:
        if name.endswith(".adoc"):
            out_names.add(tuple(p for p in name[:-len(".adoc")].split("/") if p))
        else:
            out_dirs.add(tuple(p for p in name.split("/") if p))
    return out_names, out_dirs


def _reject_unmatched_page_filters(page_args, repo_paths=None):
    """Abort on a --page NAME that matched no file -- in the current repo,
    or, with repo_paths (a --repo loop), in *any* of the given repos: a
    page name legitimately not existing in every product isn't a typo the
    way it is for a single repo, so this only rejects a name that matched
    nowhere at all. Running the remaining rules would report "OK:" for a
    page that was never read, and exit 0 -- so a typo'd filename in a CI
    invocation would pass as a green run. A usage error (exit 2), like a
    bad --target: nothing was checked, so this is not a finding.
    UNCOMMITTED and BRANCH are exempt -- resolving to nothing is the normal
    "no .adoc changes" case, handled by the caller."""
    explicit = [n for n in page_args if n not in _PAGE_SCOPE_SENTINELS]
    if not explicit:
        return
    matched_names, matched_dirs = set(), set()
    original_cwd = Path.cwd() if repo_paths else None
    try:
        for repo in (repo_paths or [None]):
            if repo is not None:
                os.chdir(repo)
            for _, en_modules_root, ru_modules_root in _discover_component_roots():
                for modules_root in (en_modules_root, ru_modules_root):
                    if not modules_root.is_dir():
                        continue
                    for module in modules_root.iterdir():
                        if not module.is_dir():
                            continue
                        for subdir in ("pages", "partials"):
                            for path in _iter_files(module / subdir, ".adoc"):
                                relparts = _content_relparts_stem(path)
                                if relparts is None:
                                    continue
                                matched_names |= {n for n in _PAGE_FILTER["names"]
                                                  if _ends_with_parts(relparts, n)}
                                matched_dirs |= {d for d in _PAGE_FILTER["dirs"]
                                                 if relparts[:len(d)] == d}
    finally:
        if original_cwd is not None:
            os.chdir(original_cwd)
    unmatched = []
    for name in explicit:
        if name.endswith(".adoc"):
            key = tuple(p for p in name[:-len(".adoc")].split("/") if p)
            hit = key in matched_names
        else:
            key = tuple(p for p in name.split("/") if p)
            hit = key in matched_dirs
        if not hit:
            unmatched.append(name)
    if unmatched:
        # Every unmatched value at once: a run with several --page typos
        # shouldn't take one re-run per typo to discover them all.
        scope = " in any of the given --repo targets" if repo_paths else ""
        for name in unmatched:
            kind = "file" if name.endswith(".adoc") else "file under that directory"
            print(f"error: --page {name} matched no {kind}{scope}", file=sys.stderr)
        print("aborting -- a --page value that matches nothing would report a "
              "clean run over a page that was never read", file=sys.stderr)
        sys.exit(2)


def _apply_page_filter(page_args, head=None, base=None):
    """Turn --page NAME values into the _PAGE_FILTER global. Exits 0 immediately
    if dynamic selectors resolve to no pages and no branch navigation change."""
    global _PAGE_FILTER
    _validate_branch_page_options(page_args, head, base)
    if not page_args:
        return
    names, dirs = _parse_explicit_page_names(
        [n for n in page_args if n not in _PAGE_SCOPE_SENTINELS])
    if "UNCOMMITTED" in page_args:
        names |= {(s,) for s in _git_uncommitted_adoc_stems()}
    nav_changed = False
    if "BRANCH" in page_args:
        branch_names, nav_changed = _git_branch_page_scope(head, base)
        names |= branch_names
    if not names and not dirs and not nav_changed:
        print(_empty_page_scope_message(page_args))
        sys.exit(0)
    _PAGE_FILTER = {"names": names, "dirs": dirs}
    if nav_changed:
        _PAGE_FILTER["nav"] = True
    _reject_unmatched_page_filters(page_args)


def _apply_page_filter_for_repo(page_args, head=None, base=None):
    """Per-repo equivalent of _apply_page_filter for a --repo loop: dynamic
    selectors are recomputed from this repo, but an empty scope skips only
    this repo rather than exiting the whole multi-repo run. Returns True if
    this repo should be skipped entirely."""
    global _PAGE_FILTER
    _validate_branch_page_options(page_args, head, base)
    if not page_args:
        _PAGE_FILTER = None
        return False
    names, dirs = _parse_explicit_page_names(
        [n for n in page_args if n not in _PAGE_SCOPE_SENTINELS])
    if "UNCOMMITTED" in page_args:
        names |= {(s,) for s in _git_uncommitted_adoc_stems()}
    nav_changed = False
    if "BRANCH" in page_args:
        branch_names, nav_changed = _git_branch_page_scope(head, base)
        names |= branch_names
    if not names and not dirs and not nav_changed:
        print(_empty_page_scope_message(page_args))
        _PAGE_FILTER = None
        return True
    _PAGE_FILTER = {"names": names, "dirs": dirs}
    if nav_changed:
        _PAGE_FILTER["nav"] = True
    return False


def _run_multi_repo_check(repo_args, selected, glossary, page_args, head=None, base=None):
    """Runs `selected` checks against each --repo target in turn, chdir'ing
    into each one -- the same thing you'd do by hand (cd repo &&
    docs_tool check ...) -- so every relative-path convention this file
    already relies on (EN_MODULES_ROOT/RU_MODULES_ROOT, Git-backed --page
    selectors, *-glossary.psv auto-discovery) resolves against the right
    tree without teaching any of them about a second repo.
    Every --repo path is validated as a real docs tree upfront, before
    anything is checked -- a bad path is a usage error (exit 2), not a
    partial run over the repos that happened to be valid. Returns True
    only if every repo's run was clean."""
    _validate_branch_page_options(page_args, head, base)
    original_cwd = Path.cwd()
    repos = [Path(r).resolve() for r in repo_args]

    bad = [r for r in repos
           if not _discover_component_roots(r / "en" / "modules", r / "ru" / "modules")]
    if bad:
        _usage_error("error: --repo " + ", ".join(str(b) for b in bad) +
                     ": no en/modules/ or ru/modules/ found there, nor nested "
                     "<lang>/<component>/modules/")

    if page_args and any(n not in _PAGE_SCOPE_SENTINELS for n in page_args):
        global _PAGE_FILTER
        names, dirs = _parse_explicit_page_names(
            [n for n in page_args if n not in _PAGE_SCOPE_SENTINELS])
        _PAGE_FILTER = {"names": names, "dirs": dirs}
        _reject_unmatched_page_filters(page_args, repo_paths=repos)

    overall_ok = True
    for i, repo in enumerate(repos):
        if i:
            print()
        print(f"##### {_format_path(repo)} #####")
        os.chdir(repo)
        try:
            # _own_component_name caches by lang within the active component.
            # Clear it between repos: a previous repo could have cached "ADBES",
            # and docs-adb's own content can legitimately contain a fully-
            # qualified self-reference to a DIFFERENT real component also
            # spelled "ADBES" (e.g. xref:ADBES:ROOT:page.adoc[] inside
            # docs-adb). Left uncleared, _resolve_module_ref's self-
            # qualified fallback (name == own_name) would wrongly treat
            # that as docs-adb referencing itself and resolve it into
            # docs-adb's own modules instead of leaving it to
            # EXTERNAL_COMPONENTS/left-unchecked -- a real false BROKEN
            # report, not just a missed check.
            _OWN_COMPONENT_NAME_CACHE.clear()
            skip = _apply_page_filter_for_repo(page_args, head, base)
            if skip:
                continue
            repo_glossary = _repo_glossary_paths(glossary, selected)
            if not _run_selected(selected, repo_glossary):
                overall_ok = False
        finally:
            os.chdir(original_cwd)
    return overall_ok


def _repo_glossary_paths(base_glossary, selected):
    """In a multi-repo terminology run, combine the explicit base glossary
    with the current repo's local glossaries and report the combined paths.
    Return the base unchanged when terminology is unselected, no base was
    supplied, or no new local files exist. Single-repo explicit paths retain
    their replacement semantics."""
    if "pages-terminology" not in selected or not base_glossary:
        return base_glossary
    local = [p for p in _discover_default_glossaries() if p not in base_glossary]
    if not local:
        return base_glossary
    combined = base_glossary + local
    print(f"info: glossary = {', '.join(combined)} (--glossary base + this repo's own)",
          file=sys.stderr)
    return combined


def _run_check_with_components(name, components):
    if not components:
        return CHECKS[name]()
    if len(components) == 1:
        with _use_component_roots(components[0], components):
            return CHECKS[name]()

    overall_ok = True
    for i, component in enumerate(components):
        if i:
            print()
        print(f"--- component: {component[0]} ---")
        with _use_component_roots(component, components):
            if not CHECKS[name]():
                overall_ok = False
    return overall_ok


def _run_selected(selected, glossary_paths):
    """Run an ordered list of CHECKS keys, printing a header between them
    when more than one is selected. With --page, repository-global checks
    report SKIP instead of running, except nav parity for a BRANCH that changed
    navigation. Loads the glossary lazily if a terminology check is in the set.
    Returns True if every executed check passed."""
    global GLOSSARY, _EXTERNAL_ANALYSIS_CACHE
    selected = list(selected)
    components = _discover_component_roots()
    _L10N_PAIR_ISSUES_REPORTED.clear()
    if "pages-terminology" in selected:
        paths = glossary_paths or _discover_default_glossaries()
        if not paths and len(selected) > 1:
            # Swept in as part of a multi-family run with no glossary available
            # -- skip it with a note rather than aborting (a bare `check terms`
            # still errors, in the check).
            print("note: skipping terminology check -- no --glossary and no "
                  "*-glossary.psv in the current directory", file=sys.stderr)
            selected = [k for k in selected if k != "pages-terminology"]
        else:
            if paths and not glossary_paths:
                print(f"info: --glossary not passed -- defaulting to discovered "
                      f"{', '.join(paths)}", file=sys.stderr)
            GLOSSARY, glossary_sources = _load_glossary_with_sources(paths)
            if glossary_sources != [str(p) for p in paths]:
                print(f"info: glossary = {', '.join(glossary_sources)} "
                      "(after glossary-include resolution)", file=sys.stderr)

    overall_ok = True
    old_analysis_cache = _EXTERNAL_ANALYSIS_CACHE
    _EXTERNAL_ANALYSIS_CACHE = {}
    try:
        for i, name in enumerate(selected):
            if len(selected) > 1:
                if i:
                    print()
                header = f"{RULE_IDS[name]}  {_check_command(name)}"
                print(f"=== {header} ===")
            if _PAGE_FILTER is not None and name in _GLOBAL_CHECKS:
                nav_in_scope = name == "nav-structure-parity" and _PAGE_FILTER.get("nav", False)
                if not nav_in_scope:
                    print("SKIP: repository-global check; not applicable with --page.")
                    continue
            if not _run_check_with_components(name, components):
                overall_ok = False
    finally:
        _EXTERNAL_ANALYSIS_CACHE = old_analysis_cache
    return overall_ok


# --------------------------------------------------------------------------
# `docs_tool check|show|list|sync`
# --------------------------------------------------------------------------


def _add_link_args(parser):
    """The `check links` knobs."""
    parser.add_argument("--timeout", type=float, metavar="SECONDS",
                        help="Per-request timeout for 'check links' (default 10).")
    parser.add_argument("--offline", action="store_true",
                        help="'check links': list the external links found, don't fetch them.")
    parser.add_argument("--allow-domain", action="append", metavar="HOST",
                        help="'check links': skip this host (suffix match). Repeatable.")
    parser.add_argument("--nofollow-exempt", action="append", metavar="HOST",
                        help="'check style --link-new-tab': also don't require opts=nofollow "
                             "on links to this host (suffix match; greengagedb.org and "
                             "arenadata.io are built in). Repeatable; 'none' clears the "
                             "built-in list.")
    parser.add_argument("--link-cache", metavar="PATH",
                        help="'check links': cache results to PATH (7-day TTL) so reruns "
                             "skip re-fetching. Off by default -- every run is fresh.")
    parser.add_argument("--show-unverified", action="store_true",
                        help="'check links': also list the 403/429/5xx links, not just count them.")
    parser.add_argument("--insecure", action="store_true",
                        help="'check links': skip TLS certificate verification (and its note).")


def _configure_links_from_args(args):
    """Push the `check links` knobs into the module globals check_links_external
    reads (same pattern as EXTERNAL_COMPONENTS / GLOSSARY)."""
    global LINK_TIMEOUT, LINK_OFFLINE, LINK_ALLOW_DOMAINS
    global LINK_CACHE_PATH, LINK_INSECURE, LINK_SHOW_UNVERIFIED
    if getattr(args, "timeout", None) is not None:
        LINK_TIMEOUT = args.timeout
    LINK_OFFLINE = bool(getattr(args, "offline", False))
    LINK_ALLOW_DOMAINS = {d.lower() for d in (getattr(args, "allow_domain", None) or [])}
    global NOFOLLOW_EXEMPT_HOSTS
    extra = {d.lower() for d in (getattr(args, "nofollow_exempt", None) or [])}
    NOFOLLOW_EXEMPT_HOSTS = (extra - {"none"} if "none" in extra
                             else set(DEFAULT_NOFOLLOW_EXEMPT_HOSTS) | extra)
    # Resolved to absolute right away, same reason as _load_external_
    # components' repo_root: a --repo loop chdir's between repos, and one
    # shared cache file is the point -- a relative PATH must keep meaning
    # the same file throughout the whole run, not wherever cwd lands.
    link_cache = getattr(args, "link_cache", None) or None
    LINK_CACHE_PATH = str(Path(link_cache).resolve()) if link_cache else None
    LINK_SHOW_UNVERIFIED = bool(getattr(args, "show_unverified", False))
    LINK_INSECURE = bool(getattr(args, "insecure", False))


def _build_parser():
    p = argparse.ArgumentParser(
        prog="docs_tool.py",
        # The rule table is generated, not written out here: --help is where
        # people look for "what can this check and how do I run it", and a
        # hand-kept copy would drift from FAMILIES the first time a rule moved.
        description=__doc__.replace("%RULES%", _rules_table()),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="verb", required=True,
                           metavar="{check,show,list,sync,extract-text}")

    c = sub.add_parser("check", help="Run checks by family (e.g. 'check style --no-yo').",
                       epilog="Each family has --<rule> flags (e.g. --no-yo, --structure) "
                              "and, where relevant, --target NAME. Run 'docs_tool list' "
                              "for the full map, or 'docs_tool show <rule>' for one "
                              "rule's rationale and worked examples.")
    fam = c.add_argument("families", nargs="+", metavar="FAMILY",
                   choices=list(FAMILIES),
                   help="one or more of: chars, markup, refs, style, terms, l10n, links. "
                        "--<rule> flags need exactly one family.")
    fam.completer = _complete_family
    for rule in _ALL_RULES:
        c.add_argument(f"--{rule}", dest=rule.replace("-", "_"), action="store_true",
                       help=argparse.SUPPRESS)
    c.add_argument("--target", metavar="NAME",
                   choices=_SCAN_TARGETS + ("all",),
                   help="Restrict to one scan target: %s, or 'all' "
                        "(default: pages)." % ", ".join(_SCAN_TARGETS))
    c.add_argument("--repo", action="append", metavar="PATH",
                   help="Run against this docs repo instead of the current "
                        "directory. Repeatable, to sweep several repos in one "
                        "run (each gets its own ##### banner and its own "
                        "*-glossary.psv / git status). Omit to check the "
                        "current directory, as before.")
    pa = c.add_argument("--page", action="append", metavar="NAME",
                        help="Limit per-file EN/RU checks to matching page(s)/"
                             "partial(s); 'UNCOMMITTED' for uncommitted files or "
                             "'BRANCH' for files changed in base...head. Repeatable. "
                             "Repository-global checks are skipped, except nav parity "
                             "when BRANCH changed nav.adoc or an included nav partial; "
                             "reference checks keep their "
                             "site-wide resolution context.")
    pa.completer = _complete_page_or_dir_name
    c.add_argument("--head", metavar="REV",
                   help="With --page BRANCH: revision to compare (default HEAD). "
                        "Must name the checked-out commit.")
    c.add_argument("--base", metavar="REV",
                   help="With --page BRANCH: merge-base revision (default: origin/HEAD, "
                        "then main/master).")
    c.add_argument("--external-root", action="append", metavar="NAME=PATH",
                   help="Resolve cross-repo refs against a local checkout, e.g. "
                        "--external-root ADCM=../docs-adcm. Repeatable. Overrides "
                        "--auto-external-root for the same NAME.")
    c.add_argument("--auto-external-root", nargs="?", const="..", default=None, metavar="DIR",
                   help="Register every sibling directory under DIR (default '..' "
                        "-- this repo's own parent -- if given with no DIR) that "
                        "looks like an Antora docs repo as an --external-root, "
                        "using each one's own antora.yml `name:` -- not a guess "
                        "from its directory name, which is wrong for a real "
                        "fraction of repos (e.g. docs-adpg-control is "
                        "ADPGCONTROL, docs-greengagedb is docs-gg). An explicit "
                        "--external-root for the same NAME overrides this. With "
                        "--repo, DIR is resolved once, relative to where you ran "
                        "docs_tool from (not each --repo target) -- pass the "
                        "directory that actually holds the repos as siblings, "
                        "e.g. --auto-external-root . when running from their "
                        "common parent. Run 'docs_tool list external-roots' with "
                        "the same flags to see what would be registered before "
                        "relying on it.")
    c.add_argument("--glossary", action="append", metavar="PATH",
                   help="Glossary file(s) for 'check terms'. Repeatable. "
                        "Defaults to *-glossary.psv in the current directory. "
                        "A file may use '# glossary-include: PATH' to load another "
                        "glossary relative to its own directory. Including files "
                        "override included rows with the same EN term.")
    _add_link_args(c)

    sh = sub.add_parser("show", help="One rule's rationale + examples, or 'show all' for every rule.")
    sh.add_argument("name", metavar="RULE", help="e.g. 'no-yo', 'ST01', or 'all'."
                    ).completer = _complete_show_name

    ls = sub.add_parser("list", help="The family/rule map (also 'list rules' / 'list targets').")
    ls.add_argument("what", nargs="?", metavar="[rules|targets|external-roots]",
                    help="Omit for the family tree; 'rules' / 'targets' for flat "
                         "lists; 'external-roots' to print what --external-root/"
                         "--auto-external-root would resolve to (pass the same "
                         "flags), one NAME=PATH per line -- handy to review before "
                         "relying on --auto-external-root, or to pin into CI."
                    ).completer = _complete_list_what
    ls.add_argument("--external-root", action="append", metavar="NAME=PATH",
                    help="Equivalent to the check command flag for list external-roots.")
    ls.add_argument("--auto-external-root", nargs="?", const="..", default=None, metavar="DIR",
                    help="Equivalent to the check command flag for list external-roots.")

    s = sub.add_parser("sync", help="Align a RU page to its EN counterpart (beta).")
    sy = s.add_argument("file", metavar="EN_FILE",
                        help="EN .adoc file: full path or bare filename (resolved like --page).")
    sy.completer = _complete_page_name
    s.add_argument("--dry-run", action="store_true",
                   help="Print the diff instead of writing the RU file.")

    ocr = sub.add_parser(
        "extract-text",
        help="Extract text from all images, or from images selected by --page.")
    ocr.add_argument("--page", metavar="NAME",
                     help="Select images referenced by this page/partial, or added and "
                          "updated in base...head when NAME is BRANCH. Omit to scan "
                          "every repository image.")
    ocr.add_argument("--head", metavar="REV",
                     help="Revision to compare (default HEAD). Must name the checked-out commit.")
    ocr.add_argument("--base", metavar="REV",
                     help="Merge-base revision (default: origin/HEAD, then main/master).")
    ocr.add_argument("--lang", default="eng+rus", metavar="LANG",
                     help="Tesseract language(s), e.g. eng, rus, or eng+rus (default: eng+rus).")

    if argcomplete and os.environ.get("_ARGCOMPLETE") == "1":
        cast(Callable[[], Callable[[argparse.ArgumentParser], None]], _CheckCompletionFinder)()(p)
    return p


def _rule_of(key):
    """The rule name (e.g. 'no-yo') that resolves to a CHECKS key, or
    the key itself if none maps to it directly."""
    for rules in FAMILIES.values():
        for rule, targets in rules.items():
            if key in targets.values():
                return rule
    return key


# `check`-surface flags that only do something for certain families -- so
# `check l10n <TAB>` doesn't offer the `check links` / `check terms` flags.
# --external-root's families are derived from _RULES_WITH_EXTERNAL_ROOT so
# the two can't drift; the link flags are whatever _add_link_args registers.
_LINK_FLAG_NAMES = ("--timeout", "--offline", "--allow-domain", "--link-cache",
                    "--show-unverified", "--insecure")
_FLAG_FAMILY_SCOPE = {
    **{f: {"links"} for f in _LINK_FLAG_NAMES},
    "--nofollow-exempt": {"style"},
    "--glossary": {"terms"},
    "--external-root": {_family_of(_rule_of(k)) for k in _RULES_WITH_EXTERNAL_ROOT},
}


def _resolve_check_name(name):
    """A rule name, an internal CHECKS key, or a rule ID -> CHECKS key
    (None if it matches nothing)."""
    fam = _family_of(name)
    if fam:
        targets = FAMILIES[fam][name]
        return targets.get("pages") or next(iter(targets.values()))
    if name in CHECKS:
        return name
    return _ID_TO_KEY.get(name.upper())


def _tier_of(fam):
    return next((t for t, fams in TIERS.items() if fam in fams), None)


def _target_of(key):
    """The non-default scan target `--target` needs to reach a specific
    CHECKS key (e.g. 'examples' for examples-orphaned), or None. Only
    rules with more than one target ever need it -- a single-target
    rule like l10n --examples is unambiguous on its own."""
    for rules in FAMILIES.values():
        for targets in rules.values():
            if key not in targets.values() or len(targets) == 1:
                continue
            for t, k in targets.items():
                if k == key and t != "pages":
                    return t
    return None


def _check_command(key):
    """The `check ...` command that runs one CHECKS key -- 'check terms' for
    a single-rule family, else 'check <fam> --<rule> [--target X]'."""
    rule = _rule_of(key)
    fam = _family_of(rule)
    tgt = _target_of(key)
    if fam and len(FAMILIES[fam]) == 1:
        base = f"check {fam}"
    else:
        base = f"check {fam} --{rule}"
    return base + (f" --target {tgt}" if tgt else "")


def _list(what, args=None):
    if what == "rules":
        rows = sorted((RULE_IDS[k], _check_command(k),
                       ("  [beta]" if k in BETA_CHECKS else "")
                       + ("  [opt-in]" if k in _OPT_IN_CHECKS else "")
                       + ("  [advisory]" if k in _ADVISORY_CHECKS else "")) for k in CHECKS)
        for rid, cmd, tags in rows:
            print(f"{rid}  {cmd}{tags}")
        return
    if what == "targets":
        print("--target values (for rules that scan more than one place):\n")
        for t, desc in TARGET_DESC.items():
            print(f"  {t:<10}{desc}")
        return
    if what == "external-roots":
        specs = _merged_external_root_specs(
            getattr(args, "auto_external_root", None), getattr(args, "external_root", None))
        if not specs:
            print("no external roots -- pass --auto-external-root [DIR] and/or "
                  "--external-root NAME=PATH (same as 'check' takes them)")
            return
        for spec in specs:
            print(spec)
        return
    if what not in (None, "families"):
        hint = f" -- did you mean 'docs_tool show {what}'?" if _resolve_check_name(what) else ""
        _usage_error(f"list: unknown argument '{what}' (expected: rules, targets, external-roots){hint}")

    for i, (fam, rules) in enumerate(FAMILIES.items()):
        if i:
            print()
        disp = _TIER_DISPOSITION.get(_tier_of(fam), "?")
        print(f"{fam}  —  {FAMILY_DESC.get(fam, '')}  (suggest: {disp})")
        for rule, targets in rules.items():
            primary = targets.get("pages") or next(iter(targets.values()))
            beta = "  [beta]" if primary in BETA_CHECKS else ""
            opt_in = "  [opt-in]" if primary in _OPT_IN_CHECKS else ""
            advisory = "  [advisory: suggest warn]" if primary in _ADVISORY_CHECKS else ""
            print(f"  {RULE_IDS[primary]:<5}--{rule:<21}{SUMMARIES[primary]}{beta}{opt_in}{advisory}")
            if len(targets) > 1:
                others = [t for t in targets if t != "pages"]
                oids = sorted({RULE_IDS[targets[t]] for t in others})
                note = f"  [{oids[0]}–{oids[-1]}]" if len(oids) > 1 else f"  [{oids[0]}]"
                print(f"{'':>7}{'':<21}  --target {'|'.join(others)}{note}")
    print()
    print("check <family> [<family> ...]  run those families")
    print("check <family> --<rule>        run just one rule")
    print("show <rule|rule-id>            one rule's rationale + examples")
    print("show all                       every rule, with examples")
    print("list rules | list targets      flat rule list · --target values")
    print("list external-roots            what --auto-external-root/--external-root resolve to")
    print()
    print("'suggest:' is advice for your pre-commit hook, not something the tool")
    print("enforces -- a run exits 0 clean / 1 on findings (for links, only a dead")
    print("link counts; redirects and unreachable hosts are reported, not failed).")


def _print_examples(key, indent="  "):
    examples = _rule_examples(key)
    # Label first, command second. Trailing comments would have to be padded
    # past the longest command -- and `refs --orphaned --target tags
    # --external-root ADCM=../docs-adcm` is 85 characters on its own, which
    # drags every sibling line off the edge of the terminal. A short leading
    # label column aligns no matter how long the commands get.
    width = max(len(note) for _, note in examples)
    for cmd, note in examples:
        print(f"{indent}{note:<{width}}   {cmd}")


def _show_all():
    """Every rule with its examples, in rule-ID order. The per-rule docstrings
    are left out on purpose: 22 full rationales is a document, not a reference
    you scan -- `show <rule>` is there when you want one of them."""
    for i, (key, rid) in enumerate(sorted(RULE_IDS.items(), key=lambda kv: kv[1])):
        if i:
            print()
        beta = "  [beta]" if key in BETA_CHECKS else ""
        opt_in = "  [opt-in]" if key in _OPT_IN_CHECKS else ""
        advisory = "  [advisory: suggest warn]" if key in _ADVISORY_CHECKS else ""
        print(f"{rid}  {SUMMARIES.get(key, '')}{beta}{opt_in}{advisory}")
        _print_examples(key, indent="      ")
    print("\nshow <rule|rule-id>  for one rule's full rationale, exceptions, and "
          "known false positives")


def _show(name):
    if name == "all":
        return _show_all()
    key = _resolve_check_name(name)
    if key is None:
        _usage_error(f"unknown rule: {name}  (run 'docs_tool list' for the map, "
                     f"or 'docs_tool show all' for every rule with examples)")
    fam = _family_of(_rule_of(key)) or "?"
    disp = "warn" if key in _ADVISORY_CHECKS else _TIER_DISPOSITION.get(_tier_of(fam), "?")
    beta = "  [beta -- treat findings as a review list, not a hard gate]" if key in BETA_CHECKS else ""
    opt_in = "  [opt-in -- omitted from family/default sweeps]" if key in _OPT_IN_CHECKS else ""
    advisory = "  [advisory -- review findings; the repeated pattern can be intentional]" if key in _ADVISORY_CHECKS else ""
    print(f"{RULE_IDS[key]}  {_check_command(key)}   (suggest: {disp}){beta}{opt_in}{advisory}\n")
    print(SUMMARIES.get(key, ""))
    doc = (CHECKS[key].__doc__ or "").strip()
    if doc:
        print("\n" + "\n".join(line.strip() for line in doc.splitlines()))
    print("\nExamples:")
    _print_examples(key)


def main():
    global EXTERNAL_COMPONENTS, _EXTERNAL_ROOT_WARNING_SHOWN
    _EXTERNAL_ROOT_WARNING_SHOWN = False
    parser = _build_parser()
    if not sys.argv[1:]:                 # bare `docs_tool.py` -> full help, exit 0
        parser.print_help()
        return
    args = parser.parse_args()

    if args.verb == "list":
        return _list(args.what, args)
    if args.verb == "show":
        return _show(args.name)
    if args.verb == "extract-text":
        _validate_branch_page_options([args.page] if args.page else [], args.head, args.base)
        _require_a_docs_tree()
        ok = run_extract_text(head=args.head, base=args.base, lang=args.lang, page=args.page)
        sys.exit(0 if ok else 2)
    if args.verb == "sync":
        _require_a_docs_tree()
        run_sync(args.file, dry_run=args.dry_run)
        return

    # verb == "check"
    _validate_branch_page_options(args.page, args.head, args.base)
    EXTERNAL_COMPONENTS = _load_external_components(
        _merged_external_root_specs(args.auto_external_root, args.external_root))
    _configure_links_from_args(args)
    # Resolved to absolute right away, same reason as EXTERNAL_COMPONENTS/
    # LINK_CACHE_PATH: an explicit --glossary applies to every --repo
    # target (confirmed default), so a relative PATH must keep meaning
    # the same file throughout the whole run, not wherever cwd lands.
    glossary = [str(Path(p).resolve()) for p in args.glossary] if args.glossary else None

    families = list(dict.fromkeys(args.families))   # de-dup, keep order
    picked = {rule for rule in _ALL_RULES if getattr(args, rule.replace("-", "_"))}

    if picked and len(families) != 1:
        _usage_error("check: --<rule> flags need exactly one family "
                     f"(got: {' '.join(families)})")
    bad = {rule for rule in picked if _family_of(rule) != families[0]}
    if bad:
        _usage_error(f"check {families[0]}: unknown flag(s) for this family: "
                     f"{', '.join('--' + b for b in sorted(bad))}")

    selected = []
    for fam in families:
        selected += _resolve_family_selection(fam, picked, args.target)
    seen = set()
    selected = [k for k in selected if not (k in seen or seen.add(k))]
    if not selected:
        _usage_error(f"check: that selection matched no rules "
                     f"({' '.join(families)}, --target={args.target}).")

    if args.repo:
        ok = _run_multi_repo_check(args.repo, selected, glossary, args.page, args.head, args.base)
    else:
        _require_a_docs_tree()
        _apply_page_filter(args.page, args.head, args.base)
        ok = _run_selected(selected, glossary)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
        sys.exit(130)

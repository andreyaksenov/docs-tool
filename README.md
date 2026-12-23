# docs_tool.py

One self-contained Python script that checks an Antora docs repo's `en/` and `ru/`
trees for consistency, and aligns a RU page's structure after an EN edit. Run it
from the repo root; every module under `en/modules/` and `ru/modules/` is
discovered and scanned automatically. Multi-component repos such as the
Greengage landing use `<lang>/<component>/modules/` instead: every component is
scanned separately, and qualified references between its local components
resolve without an external root. Run from anywhere else (and pass no `--repo`)
and `check`/`sync` refuse to start rather than report a clean pass over files
they never read. `check --repo PATH` (repeatable) points it at one or more other
repos instead — see [Checking other repos](#checking-other-repos).

## Table of contents

- [Get it](#get-it)
- [Usage](#usage)
- [Output](#output)
- [Rules](#rules)
  - [`chars` — Unicode / encoding](#chars--unicode--encoding)
  - [`markup` — AsciiDoc syntax](#markup--asciidoc-syntax)
  - [`refs` — Antora reference resolution](#refs--antora-reference-resolution)
  - [`style` — Arenadata style guide](#style--arenadata-style-guide)
  - [`terms` — controlled vocabulary](#terms--controlled-vocabulary)
  - [`l10n` — EN↔RU parity](#l10n--enru-parity)
  - [`links` — external URL health](#links--external-url-health)
- [Scoping with `--page`](#scoping-with---page)
- [Checking other repos](#checking-other-repos)
- [Sync](#sync)
- [Screen text extraction](#screen-text-extraction)
- [Tab completion (optional)](#tab-completion-optional)
- [Tests](#tests)

## Get it

```bash
curl -O https://raw.githubusercontent.com/andreyaksenov/docs-tool/main/docs_tool.py
chmod +x docs_tool.py
```

Needs Python 3.7+ and no Python packages. `git` is used by `sync`, the Git-backed
`--page` selectors, and `extract-text`. On Windows, drop the `chmod` and run
`python docs_tool.py …`. `extract-text` additionally requires the `tesseract`
executable on `PATH`.

## Usage

```
./docs_tool.py check <family> [<family> ...] [--<rule> ...]
                     [--target NAME] [--repo PATH ...] [--page NAME ...]
                     [--head REV] [--base REV]
                     [--glossary PATH ...] [--external-root NAME=PATH ...]
                     [--auto-external-root [DIR]]
                     [--offline] [--timeout N] [--show-unverified]        # check links
                     [--allow-domain HOST ...] [--insecure] [--link-cache PATH]

./docs_tool.py show <rule|rule-id>            # one rule's rationale + examples
./docs_tool.py show all                       # every rule, with examples
./docs_tool.py list                           # the family tree, one line per rule
./docs_tool.py list rules | list targets      # flat rule list · --target values
./docs_tool.py list external-roots            # what --auto-external-root/--external-root resolve to
./docs_tool.py sync <en-file> [--dry-run]     # align a RU page to EN (beta)
./docs_tool.py extract-text [--page NAME|BRANCH] [--head REV] [--base REV] [--lang LANG]
```

Run with no arguments to print the full command list. A run exits `0` if everything
passed, `1` if any rule found something, `2` on a usage or setup error (bad flag,
missing glossary, wrong directory — nothing was checked), and `130` if interrupted
with Ctrl+C. `list` labels each
family `suggest: block` / `suggest: warn` as advisory metadata only; the exit code
is the same for every family. Individual advisory rules are labelled
`[advisory: suggest warn]`; their findings are review items because the reported
pattern can be intentional.

Rules are grouped into seven **families**:

| Family   | Covers                                                                                   |
|----------|------------------------------------------------------------------------------------------|
| `chars`  | invisible chars, trailing whitespace, unicode dashes, RU/Latin homoglyphs, Cyrillic in EN files |
| `markup` | stray backticks, unbalanced block delimiters, comma-corrupted link text                  |
| `refs`   | broken `<<...>>`/`xref:`/`include:`/`image:` targets, missing automatic xref text, orphaned pages/partials/examples/images/tags, duplicate navigation targets |
| `style`  | `ё`/`Ё`, un-italicized file paths, table-cell periods, curly quotes, ©/®/™, missing page attributes, heading punctuation/markup, formatted link text, empty table cells, list-item punctuation |
| `terms`  | EN term translated to a non-house-style RU word (glossary-driven)                        |
| `l10n`   | line-count / structure / nav parity, link & literal parity, untranslated lines, `examples/` and image-dimension parity |
| `links`  | external `http(s)` links — `404`, permanent redirect, dead host (network; opt-in)        |

```bash
./docs_tool.py check style                   # the whole style family
./docs_tool.py check style --no-yo           # narrow to one rule
./docs_tool.py check chars markup            # several families
./docs_tool.py check chars markup refs style terms l10n   # all the offline families
./docs_tool.py check links                   # external links, on their own (network)
./docs_tool.py check l10n --structure --page resource_groups.adoc
```

There is no `check all` — name the families you want. `links` reaches the network
and only runs when you ask for it by name.

`--page` scopes per-file checks to matching pages/partials. Orphan and duplicate-nav checks print
`SKIP: repository-global check; not applicable with --page.` instead of running. Nav parity
(LN05) does the same except with `--page BRANCH` when the branch changes a `nav.adoc` or one of
its included nav partials; in that case it runs, including for nav-only changes and deletions.
Example character/parity checks (CH02, CH07, LN04) and image-dimension parity (LN08) follow nested
includes from selected content in either language, resolve references in each including document's
module and attribute context, and check only the referenced EN/RU dependencies. An attribute that
remains unknown prints `UNRESOLVED` rather than being silently treated as checked. Broken-reference
resolution still scans the whole site, but only selected source files produce findings.

`--target NAME` picks a scan target other than the default `pages` (`pages/` +
`partials/`) — see `list targets`.

## Output

A clean rule prints one line; a rule with findings lists them and totals up:

```
$ ./docs_tool.py check style --no-yo
OK: no ё/Ё characters found in ru/ pages.

$ ./docs_tool.py check chars --dashes
FILE     en/modules/ROOT/pages/table_partitioning.adoc
  en/modules/ROOT/pages/table_partitioning.adoc:821:97: en dash (U+2013) in `1–15`; use `1--15`

Total: 1 occurrence on 1 line in 1 file.
House style: use ASCII `-` for hyphens and `--` for dashes.
```

Every finding starts with an uppercase label and a path, so runs are easy to `grep`
by kind:

| Label | Means |
|-------|-------|
| `FILE` | header for the `path:line:col:` findings indented under it |
| `BROKEN` | a reference that doesn't resolve, an external URL failure in `check links`, or an automatic xref label that its target cannot supply |
| `ORPHANED` | a file nothing points at — no line, the whole file is the finding |
| `ADVISORY` | a non-blocking review item, such as a duplicate navigation target or a translated description-list term |
| `MISSING` | an EN or RU counterpart that doesn't exist |
| `INVALID` | a raster image whose dimensions cannot be read |
| `DIFF` | an EN/RU pair that diverged — a one-line banner, then differing lines or other pair details |
| `REDIRECT` `UNREACHABLE` `VPN?` | `check links` only — see the `links` family below |

Where a specific line is meaningful it's `path:line` or `path:line:col`, which most
editors and terminals turn into a clickable link. In a JetBrains Python run
configuration (`PYCHARM_HOSTED=1`), finding paths are printed as absolute
`file:///...` URLs instead (`file:///path/to/page.adoc:43`), which the Run console
turns into clickable links. Set `DOCS_TOOL_IDE_LINKS=1` to force that format in
another environment. Running more than one rule puts a
header before each, naming the command that re-runs just that rule on its own:

```
$ ./docs_tool.py check chars markup
=== CH01  check chars --no-cyrillic ===
OK: no Cyrillic characters found in en/ pages.

=== CH04  check chars --dashes ===
...
```

Advisory lines (`note:`, `warning:`, `info:`) go to stderr, so `> findings.txt`
keeps them out of the findings themselves.

## Rules

Every rule has a stable **rule ID**. `list` prints this section as a tree;
`show <rule|id>` (e.g. `show no-yo`, `show ST03`) prints one rule's full
rationale, exceptions, and the false positives it was tuned against, ending with
runnable examples. `show all` prints every rule with its examples but without the
rationales — the terminal equivalent of this section. `beta` rules are heuristics
— treat their output as a review list, not a hard gate. `opt-in` rules are omitted
from family/default sweeps and run only when explicitly selected.

Name the families you want to run — there's no "run everything" keyword. `links`
reaches the network and only runs when named. Each family below opens with its
own ID/Command/Flags table.

### `chars` — Unicode / encoding

| ID | Command | Flags |
|----|---------|-------|
| `CH01` | `check chars --no-cyrillic` | Cyrillic in EN files |
| `CH03` | `check chars --no-invisible` | zero-width characters |
| `CH04` | `check chars --dashes` | non-breaking hyphens and en/em dashes |
| `CH05` | `check chars --homoglyphs` | Latin letters in RU prose |
| `CH06` | `check chars --trailing-whitespace` | trailing spaces/tabs (opt-in) |

- **`CH01` · `check chars --no-cyrillic`** — no Cyrillic in `en/` files (RU text
  left in an EN file). `--target examples` also scans `examples/` → `CH02`.
  ```bash
  ./docs_tool.py check chars --no-cyrillic
  ./docs_tool.py check chars --no-cyrillic --page resource_groups.adoc
  ./docs_tool.py check chars --no-cyrillic --target examples
  ```

- **`CH03` · `check chars --no-invisible`** — no zero-width / invisible /
  bidi-control Unicode characters. Each hit line is printed with the character marked.
  ```bash
  ./docs_tool.py check chars --no-invisible
  ./docs_tool.py check chars --no-invisible --page auth.adoc
  ```

- **`CH04` · `check chars --dashes`** — no literal non-breaking hyphen (`‑`),
  en dash (`–`) or em dash (`—`); house style uses ASCII `-` for hyphens and `--` for dashes.
  Every occurrence is reported with its Unicode name and code point, local context,
  and suggested replacement. Non-breaking-hyphen findings note that keeping U+2011
  is acceptable when preventing a line break is intentional. The summary counts
  occurrences, lines, and files.
  ```bash
  ./docs_tool.py check chars --dashes
  ./docs_tool.py check chars --dashes --page resource_groups.adoc
  ```

- **`CH05` · `check chars --homoglyphs`** · beta — Latin letters in `ru/` prose
  that should be Cyrillic: a mixed-script word, or a lone `а`/`о`/`с`/`у` look-alike.
  ```bash
  ./docs_tool.py check chars --homoglyphs
  ./docs_tool.py check chars --homoglyphs --page resource_groups.adoc
  ```

- **`CH06` · `check chars --trailing-whitespace`** · opt-in — no trailing ASCII spaces or
  tabs in `en/` or `ru/` pages/partials, including whitespace-only lines, comments,
  and literal blocks. Omitted from bare `check chars`; pass the explicit flag
  to run it. Each finding is one clickable `file:line:column` line with
  space/tab counts; whitespace-only lines are labeled directly. AsciiDoc's intentional
  space-plus (` +`) hard break is clean. `--target examples` scans every
  example file type → `CH07`; under `--page`, example targets check only files
  referenced by the selected content in either language.
  ```bash
  ./docs_tool.py check chars --trailing-whitespace
  ./docs_tool.py check chars --trailing-whitespace --page resource_groups.adoc
  ./docs_tool.py check chars --trailing-whitespace --target examples
  ./docs_tool.py check chars --trailing-whitespace --target all
  ```

### `markup` — AsciiDoc syntax

| ID | Command | Flags |
|----|---------|-------|
| `MK01` | `check markup --backticks` | odd backtick count |
| `MK02` | `check markup --delimiters` | unclosed block delimiter |
| `MK03` | `check markup --divs` | unclosed/unmatched `<div>` (in a `++++` block) |
| `MK04` | `check markup --link-text-comma` | comma-corrupted link bracket |

- **`MK01` · `check markup --backticks`** — no line with an odd number of
  backticks (usually a stray or missing `` ` `` around inline monospace).
  ```bash
  ./docs_tool.py check markup --backticks
  ./docs_tool.py check markup --backticks --page resource_groups.adoc
  ```

- **`MK02` · `check markup --delimiters`** — every AsciiDoc block delimiter
  (`----`, `====`, `|===`, `////`, …) closed, checked on the flattened include chain.
  ```bash
  ./docs_tool.py check markup --delimiters
  ./docs_tool.py check markup --delimiters --page resource_groups.adoc
  ```

- **`MK03` · `check markup --divs`** — a literal HTML `<div>` injected via an
  AsciiDoc passthrough block (`++++` … `++++` — the only form used for this) gets
  its matching `</div>`, checked on the same flattened include chain as `--delimiters`.
  AsciiDoc's own delimiters can be perfectly balanced while the HTML *inside* them
  isn't — e.g. commenting out a closing `++++`/`</div>`/`++++` block leaves the
  opening `<div>` live with no `--delimiters` complaint. A `<div>` outside a
  passthrough block isn't live HTML, so it's not checked.
  ```bash
  ./docs_tool.py check markup --divs
  ./docs_tool.py check markup --divs --page resource_groups.adoc
  ```

- **`MK04` · `check markup --link-text-comma`** — a bare `https?://...[...]`
  link whose bracket holds 2+ commas. AsciiDoc treats every comma inside
  `[...]` as an attribute separator, so a comma in the link's display text
  (e.g. `[GROUPING SETS, CUBE, and ROLLUP^,opts=nofollow]`) silently
  truncates the visible text at the first comma and corrupts the
  `^`/`opts=nofollow` attributes along with it -- always a bug, never a
  style choice. v1 scope is bare URL links only; `xref:`/`link:` macros
  can break the same way but aren't covered yet.
  ```bash
  ./docs_tool.py check markup --link-text-comma
  ./docs_tool.py check markup --link-text-comma --page resource_groups.adoc
  ```

### `refs` — Antora reference resolution

| ID | Command | Flags |
|----|---------|-------|
| `RF01` | `check refs --broken` | dead `<<...>>` / xref / include / image |
| `RF02`–`RF06` | `check refs --orphaned [--target …]` | defined but never referenced |
| `RF07` | `check refs --missing-xref-text` | target cannot supply automatic xref text |
| `RF08` | `check refs --duplicate-nav` | repeated target in one navigation tree (advisory) |

Reference resolution always scans the whole site. `--page` narrows which source files
produce findings for `--broken` and `--missing-xref-text`; every `--orphaned` target and
`--duplicate-nav` are repository-global and print `SKIP` instead of running.
Bare `check refs` without `--page` runs all four groups.

- **`RF01` · `check refs --broken`** — every shorthand `<<...>>` / `xref:` / `include::` / `image:` /
  `link:` reference resolves to a real file or anchor. Resolution context is built
  site-wide; `--page` limits findings to references written in selected source files.
  An `xref:` target not
  immediately followed by `[...]` is reported as `(missing [])` even when the
  target exists, because Asciidoctor does not render it as a link. Nested
  includes retain the included file's own component/module context, even when
  an external product includes that file.
  `--external-root NAME=PATH` (repeatable) resolves references into a sibling
  Antora repo checked out locally.
  A reference inside a `tag::` region of a `partials/` file that no `include::`
  pulls in is skipped — dead content renders nowhere (the region itself is
  flagged by `--orphaned --target tags`).
  ```bash
  ./docs_tool.py check refs --broken
  ./docs_tool.py check refs --broken --page resource_groups.adoc
  ./docs_tool.py check refs --broken --external-root ADCM=../docs-adcm
  ```
  A reference into a component with no `--external-root` can't be resolved either
  way, so it's left unchecked rather than called broken. If nothing was
  registered at all, the run opens with a heads-up before any findings:
  ```
  note: no --external-root registered -- findings below may be wrong if another
  product's repo references this one; pass --external-root NAME=PATH for each
  one you have checked out locally
  ```
  and ends by naming the specific components it actually saw referenced —
  an unverified component otherwise looks exactly like a verified one:
  ```
  note: 2 referenced component(s) left unchecked -- docs-backup, docs-pxf
        pass --external-root NAME=PATH for each one you have checked out locally
  ```
  `--auto-external-root [DIR]` (default `..` -- this repo's own parent) registers
  every sibling directory under `DIR` that looks like an Antora docs repo,
  using each one's own `antora.yml` `name:` rather than guessing it from the
  directory name -- guessing gets it wrong for a real fraction of repos (e.g. a
  directory named `docs-adpg-control` is really named `ADPGCONTROL`, and
  `docs-greengagedb` is `docs-gg`, unrelated to its directory name at all). An
  explicit `--external-root` for the same `NAME` overrides it. A
  multi-component repo that keeps one `antora.yml` per component directory
  (`<repo>/en/blog/`, `<repo>/en/doc-releases/`, ... -- the Greengage landing)
  registers every such component under its own name, and
  `--external-root blog=<repo>` finds the right sub-directory too. If two
  directories claim the same component name (a stale copy beside the real
  repo, two repos reusing `blog`), a warning names both and the one in effect
  (the later in sorted order wins); pass `--external-root NAME=PATH` to choose.
  With `--repo`,
  `DIR` is resolved once, relative to where you ran `docs_tool` from -- pass
  the directory that actually holds the repos as siblings (e.g.
  `--auto-external-root .` when running from their common parent), not the
  default, which assumes you're inside one of the repos being checked.
  ```bash
  ./docs_tool.py check refs --broken --auto-external-root
  ./docs_tool.py check refs --broken --auto-external-root ../siblings
  ./docs_tool.py list external-roots --auto-external-root   # preview before relying on it
  ```

- **`RF07` · `check refs --missing-xref-text`** — an automatic-label shorthand
  xref (`<<anchor>>` or `<<anchor,>>`) must resolve to a target that can supply
  visible link text. Section, document, and titled-block targets supply their
  titles; `[[anchor,reftext]]` supplies an explicit label. A link with its own
  non-empty text (`<<anchor,label>>`) is always fine. A description-list term
  written on the same line as its anchor (`[[anchor]]-p <level>::`) supplies the
  term as link text. An anchor on the preceding line of an untitled
  description-list term or paragraph supplies no text, so Asciidoctor renders
  `[anchor]` instead. Fix either the link or the target:
  ```asciidoc
  <<diskquota_naptime,diskquota.naptime>>

  [[diskquota_naptime,diskquota.naptime]]
  diskquota.naptime::
  ```
  Missing targets are RF01 findings and are not duplicated here. Includes and
  component-qualified targets resolve with the same site-wide context as RF01;
  comments and literal/listing blocks are skipped, and `--page` limits findings.
  ```bash
  ./docs_tool.py check refs --missing-xref-text
  ./docs_tool.py check refs --missing-xref-text --page diskquota.adoc
  ./docs_tool.py check refs --missing-xref-text --auto-external-root
  ```

- **`RF02`–`RF06` · `check refs --orphaned [--target …]`** — flags content that is
  defined but never referenced. `check refs --orphaned` runs all five; `--target`
  picks one:

  | `--target` | ID | Flags a … |
  |------------|----|-----------|
  | `pages`    | `RF02` | `pages/*.adoc` not reachable from any `nav.adoc` (`start_page` exempt) |
  | `partials` | `RF03` | tag-less `partials/` file never `include::`d whole |
  | `examples` | `RF04` | `examples/` file never pulled in via `include::example$…[]` |
  | `images`   | `RF05` | `images/` file that is no `image:` / `injectSvg:` macro's target |
  | `tags`     | `RF06` | `tag::NAME[]` region never pulled in via `include::…[tag=NAME]` |

  ```bash
  ./docs_tool.py check refs --orphaned
  ./docs_tool.py check refs --orphaned --target images
  ./docs_tool.py check refs --orphaned --target tags
  ./docs_tool.py check refs --orphaned --target partials \
    --external-root ADB=../docs-adb --external-root ADH=../docs-adh
  ```
  `partials`/`examples`/`images`/`tags` are riskier than `pages` without
  `--external-root`: content only ever pulled in by a sibling repo's own pages
  looks orphaned here with no in-repo signal to say otherwise, since the
  reference lives entirely in that other repo's source. Registered external
  roots are scanned for image macros and example includes, so content stored
  here but referenced from included external content (a page or partial) is
  recognized as used. Same two notes as `--broken` above — the generic one when
  nothing was registered at all, the specific one whenever this repo's own
  content happens to reference a component by name that still isn't.

- **`RF08` · `check refs --duplicate-nav`** · advisory (`suggest: warn`) — reports
  an `xref:` destination repeated within one module's effective navigation. The
  check follows included nav partials recursively, ignores labels and list depth,
  and resolves equivalent local resource IDs such as `guide.adoc`,
  `ROOT:guide.adoc`, and `TEST:ROOT:guide.adoc` to the same page. Different
  fragments remain distinct. Each module and language is checked independently.
  Every finding starts with `ADVISORY` and lists the source locations. Repeated
  targets can be intentional — for example, one page linked from both Concepts
  and How-to sections — so review the context before removing an entry.
  Repository-global: `--page` prints `SKIP` instead of narrowing this check.
  ```bash
  ./docs_tool.py check refs --duplicate-nav
  ```

### `style` — Arenadata style guide

| ID | Command | Flags |
|----|---------|-------|
| `ST01` | `check style --no-yo` | `ё` in RU files |
| `ST02` | `check style --file-path-italics` | file path not in italics |
| `ST03` | `check style --table-cell-periods` | table cell: unwanted trailing period, or one missing before a NOTE |
| `ST04` | `check style --no-curly-quotes` | curly `’ “ ”` quotes |
| `ST05` | `check style --no-copyright-symbols` | `© ® ™` symbols |
| `ST06` | `check style --required-attrs` | missing page attribute |
| `ST07` | `check style --heading-period` | heading ends with a period |
| `ST08` | `check style --heading-markup` | heading has font styles or a link |
| `ST09` | `check style --table-empty-cells` | empty table cell |
| `ST10` | `check style --link-new-tab` | link missing `^` / `opts=nofollow` |
| `ST11` | `check style --xref-own-product` | `xref:` names its own product |
| `ST12` | `check style --image-alt` | image with no alt text |
| `ST14` | `check style --admonition-caption` | admonition with no caption |
| `ST15` | `check style --heading-article` | heading starts with a/an/the |
| `ST17` | `check style --heading-gerund` | heading starts with a gerund + object |
| `ST18` | `check style --table-header` | table has no header row |
| `ST19` | `check style --shell-block-lang` | $-prompted block not [source,console] |
| `ST20` | `check style --icon-svg` | inline icon (`image:`) is not `.svg` |
| `ST21` | `check style --xref-title` | capitalized xref link text no longer matches the target section title |
| `ST22` | `check style --link-text-markup` | link text has monospace, bold, or italic formatting |
| `ST23` | `check style --list-item-punctuation` | uppercase plain-text list item ends with `;` |

Heuristic family — treat findings as a review list, not a hard gate.

- **`ST01` · `check style --no-yo`** — no `ё`/`Ё` in `ru/` files; house style
  spells it `е`. The `:page-author:` attribute is exempt.
  ```bash
  ./docs_tool.py check style --no-yo
  ./docs_tool.py check style --no-yo --page resource_groups.adoc
  ```

- **`ST02` · `check style --file-path-italics`** · beta — file / directory names
  in plain prose that should be in `_italics_` per house style.
  ```bash
  ./docs_tool.py check style --file-path-italics
  ./docs_tool.py check style --file-path-italics --page resource_groups.adoc
  ```

- **`ST03` · `check style --table-cell-periods`** · beta — a table cell's last
  sentence shouldn't end with a period (lists, admonitions, abbreviations exempt).
  The flip side: when a cell ends with any admonition (`NOTE`/`TIP`/`WARNING`/
  `IMPORTANT`/`CAUTION`, one-liner or `[…]`/`====` block), the prose *before* it
  is mid-cell text and **should** end with `.`/`!`/`?`/`:` — a cell missing that
  is reported as `NO PERIOD before a trailing <TYPE>`.
  ```bash
  ./docs_tool.py check style --table-cell-periods
  ./docs_tool.py check style --table-cell-periods --page resource_groups.adoc
  ```

- **`ST04` · `check style --no-curly-quotes`** — no curly quotes (`’ ‘ “ ”`) in
  `en/` or `ru/`; house style uses straight `'`/`"`. Usually creeps in from
  pasting out of Word or a smart-quote editor.
  ```bash
  ./docs_tool.py check style --no-curly-quotes
  ./docs_tool.py check style --no-curly-quotes --page resource_groups.adoc
  ```

- **`ST05` · `check style --no-copyright-symbols`** — no `©`/`®`/`™` in `en/`
  or `ru/`, even for a real trademark: write `Hive`, not `Hive®`.
  ```bash
  ./docs_tool.py check style --no-copyright-symbols
  ./docs_tool.py check style --no-copyright-symbols --page resource_groups.adoc
  ```

- **`ST06` · `check style --required-attrs`** — every page (not partials) must
  set `:page-productlogo:`, `:page-htmltitle:`, and `:description:`, defined
  anywhere in the file or its recursively included content. Include `tag`/`tags`
  selections are honored, so attributes outside the included regions do not count.
  ```bash
  ./docs_tool.py check style --required-attrs
  ./docs_tool.py check style --required-attrs --page resource_groups.adoc
  ```

- **`ST07` · `check style --heading-period`** — a heading's title text
  shouldn't end with `.`.
  ```bash
  ./docs_tool.py check style --heading-period
  ./docs_tool.py check style --heading-period --page resource_groups.adoc
  ```

- **`ST08` · `check style --heading-markup`** — a heading's title text
  carries no font styles (`*bold*`/`_italic_`/`` `code` ``) and no link
  (`xref:`, `link:`, `<<anchor,text>>`, a bare URL).
  ```bash
  ./docs_tool.py check style --heading-markup
  ./docs_tool.py check style --heading-markup --page resource_groups.adoc
  ```

- **`ST09` · `check style --table-empty-cells`** — a table cell with no
  otherwise meaningful value should hold `--`, not nothing.
  ```bash
  ./docs_tool.py check style --table-empty-cells
  ./docs_tool.py check style --table-empty-cells --page resource_groups.adoc
  ```

- **`ST10` · `check style --link-new-tab`** — every external `http(s)` link opens in a
  new tab (`^`, or the `window=_blank` alternative) with `opts=nofollow` set, e.g.
  `https://greenplum.org/[Greenplum^,opts=nofollow]`. `xref:` (internal links) is
  exempt. A bare URL with no `[...]` at all is flagged too — it structurally can't
  carry either marker. Its `_should_probe` filter skips a private/placeholder host
  (`http://FQDN:PORT`, `10.x`, `*.internal`) and a bare URL that's backslash-escaped
  or formatting-wrapped (`_http://FQDN:8081_`) — "point your browser at
  `http://HOST:PORT`" instructions aren't links to decorate. Git clone remotes are
  checked too: write `https://github.com/org/repo.git[repository^,opts=nofollow]`,
  not `https://github.com/org/repo.git[]`.
  Handles two cases verified against real Asciidoctor: the link text can be quoted
  (a comma in it forces `["text^",opts=nofollow]`, caret before the closing quote
  rather than the comma — MK04's own fix for the comma), and the `[...]` can span
  more than one physical source line (an author hand-wrapping a long one).
  Links to the project's own sites (`greengagedb.org`, `arenadata.io`, subdomains
  included) still need the new-tab marker but not `opts=nofollow` — `nofollow`
  withholds SEO weight from *other* sites. `--nofollow-exempt HOST` (repeatable)
  adds more such hosts; `--nofollow-exempt none` clears the built-in list.
  ```bash
  ./docs_tool.py check style --link-new-tab
  ./docs_tool.py check style --link-new-tab --nofollow-exempt example.org
  ./docs_tool.py check style --link-new-tab --page resource_groups.adoc
  ```

- **`ST11` · `check style --xref-own-product`** — an internal `xref:` to this
  product's own content must not name the product (`xref:foo.adoc[]`, not
  `xref:ADH:foo.adoc[]`) — a qualified xref always resolves to the *latest*
  version, so a reader on an older version who clicks it is bounced to latest.
  `xref:<version>@<product>:...` (pinning a specific version deliberately) is
  exempt. Scoped to `pages/` only — a partial meant to be `include::`'d into a
  *different* product's docs is a documented exception this tool can't detect.
  ```bash
  ./docs_tool.py check style --xref-own-product
  ./docs_tool.py check style --xref-own-product --page resource_groups.adoc
  ```

- **`ST12` · `check style --image-alt`** — every `image::`/`image:` needs alt
  text, either the `alt=` attribute or Asciidoctor's implicit first-positional
  slot (`image::x.png[Alt text,width=400]`).
  ```bash
  ./docs_tool.py check style --image-alt
  ./docs_tool.py check style --image-alt --page resource_groups.adoc
  ```

- **`ST14` · `check style --admonition-caption`** — every NOTE/TIP/WARNING/
  IMPORTANT/CAUTION (block or inline-label form) needs a `.Caption` line directly
  above it. The guide also wants the caption text to differ by language and come
  from a controlled per-type list — not checked here, only presence is.
  ```bash
  ./docs_tool.py check style --admonition-caption
  ./docs_tool.py check style --admonition-caption --page resource_groups.adoc
  ```

- **`ST15` · `check style --heading-article`** — a heading shouldn't start with
  "A"/"An"/"The" (use `Example`, not `An example`).
  ```bash
  ./docs_tool.py check style --heading-article
  ./docs_tool.py check style --heading-article --page resource_groups.adoc
  ```

- **`ST17` · `check style --heading-gerund`** — a heading shouldn't start with
  a gerund followed by a determiner/possessive object (use the infinitive:
  `Create a table`, not `Creating a table`). A bare gerund heading with
  nothing after it (`Logging`, `Monitoring`) is a legitimate topic-noun
  section title and is not flagged.
  ```bash
  ./docs_tool.py check style --heading-gerund
  ./docs_tool.py check style --heading-gerund --page resource_groups.adoc
  ```

- **`ST18` · `check style --table-header`** · beta — a table needs a header row
  so columns are labeled. "Has a header" mirrors real Asciidoctor rendering
  (verified against the `asciidoctor` gem): an explicit `options=header` /
  `%header` on the block-attribute line, or a first row packed onto one
  source line immediately followed by a blank line (Asciidoctor's own
  implicit-header rule). A header split one cell per line does **not** get a
  header even with a correct `cols` attribute -- that's a real Asciidoctor
  quirk, not a bug in this check.
  A table that explicitly declares a single column (`[cols="1"]`, `cols=1a`,
  ...) is exempt -- there is no second column for a header to label. Only a
  declared `cols=` counts, so a table that just happens to have one column
  without saying so is still checked. Includes are flattened before checking,
  so a table's opening delimiter, header, rows, and closing delimiter may span
  pages and partials. Partials not reached by any page are checked standalone.
  ```bash
  ./docs_tool.py check style --table-header
  ./docs_tool.py check style --table-header --page resource_groups.adoc
  ```

- **`ST19` · `check style --shell-block-lang`** · beta — both directions of
  the same rule for a `----`-delimited source block: a first line that's a
  shell prompt (`$ some-command`) should be tagged `[source,console]`
  (flags a missing `[source,...]` attribute entirely, or the wrong
  language -- `bash`, `shell`, `sql`, etc.), and a block already tagged
  `[source,console]` should open with `$`. A `console` tag with
  comma-spacing variants or extra `subs=` attributes is accepted either
  way. The `$`-required-console direction is clean; the
  console-requires-`$` direction is a genuine review list, not a
  zero-false-positive gate -- a command typed inside a different
  already-entered shell (HBase shell, SSM shell), a config-file excerpt
  styled as console, or a bracketed usage/syntax template all legitimately
  have no `$` and get flagged anyway, since there's no reliable mechanical
  way to tell those apart from a real miss. One case IS exempted
  reliably: a first line starting with a leading backslash (`\dt`,
  `\d+ table_name`, ...) is a psql/Greenplum meta-command and never gets
  a `$` by convention -- confirmed against 60 real occurrences with no
  conflicting cases. `....`-delimited literal
  blocks are out of scope for either direction (no language-attribute
  mechanism to fix).
  ```bash
  ./docs_tool.py check style --shell-block-lang
  ./docs_tool.py check style --shell-block-lang --page resource_groups.adoc
  ```

- **`ST20` · `check style --icon-svg`** — an inline `image:` macro (mid-sentence,
  almost always a small icon, e.g. `click image:icons/x.svg[width=30]`) should
  target an `.svg` file, not a raster one — a PNG icon rendered at icon size
  looks visibly blurry next to a crisp SVG one. Scoped to the inline form only;
  the block `image::` form (screenshots/diagrams) is untouched, since a raster
  format is normal there. `injectSvg:`/`inlineSVG:` are out of scope, same as
  `ST12`.
  ```bash
  ./docs_tool.py check style --icon-svg
  ./docs_tool.py check style --icon-svg --page resource_groups.adoc
  ```

- **`ST21` · `check style --xref-title`** — an xref to a section should name that
  section: `xref:adbes-upgrade.adoc#upgrade_with_adbm[Upgrading with ADBM]` where
  the section is now titled "Upgrade procedure when using ADBM" is a stale label
  (the section was renamed, the link text never followed). A link text is treated
  as a section-title label when it starts with a capital letter; lower-case or
  non-letter-first text is running prose and is left alone. To keep the signal
  usable a text is only reported when it also is not a UI path (`A -> B`), does
  not contain the title (or vice versa), has at least two words, and is mostly
  made of the title's own words (at least two of them, and two thirds of the
  link text's content words, stem-matched) -- a text that only shares a product
  name or one word (`Prometheus web interface` -> `View metrics in Prometheus`)
  is a deliberate, different label. Anchors on non-heading blocks are skipped; a missing anchor is `RF01`'s
  business. Resolves targets like `check refs --broken`, so pass the same
  `--external-root` / `--auto-external-root` flags.
  ```bash
  ./docs_tool.py check style --xref-title --auto-external-root
  ./docs_tool.py check style --xref-title --page adbm-dr.adoc
  ```

- **`ST22` · `check style --link-text-markup`** — link labels must be plain text,
  without monospace (`` `...` ``), bold (`*...*`), or italic (`_..._`) formatting.
  Checks `xref:`/`link:` macros and bare external HTTP(S) links in pages and partials.
  Only the visible first positional attribute is inspected, so `^`,
  `opts=nofollow`, and other link options are not mistaken for formatting. Quoted
  labels, nested inline macros, and multiline labels are supported. Escaped markers,
  ordinary identifier underscores, comments, and literal/listing blocks are skipped.
  For example, write ``xref:check.adoc[check_orphaned_files]``, not
  ``xref:check.adoc[`check_orphaned_files`]``.
  ```bash
  ./docs_tool.py check style --link-text-markup
  ./docs_tool.py check style --link-text-markup --page resource_groups.adoc
  ```

- **`ST23` · `check style --list-item-punctuation`** · beta — an unordered list
  item that continues a sentence and ends with `;` should start with a lowercase
  letter. Only unformatted uppercase starts are reported. Items whose visible
  content starts with bold, italic, monospace, a link, or an xref are skipped
  because their punctuation depends on context. Items ending with `.` and items
  with no closing punctuation are valid. Nested list markers and lists in table
  cells are supported; leading inline anchors are ignored when examining the
  visible start. Comments and literal/listing blocks are skipped. Capitalized
  product names and acronyms can make findings heuristic, so review their context.
  ```bash
  ./docs_tool.py check style --list-item-punctuation
  ./docs_tool.py check style --list-item-punctuation --page resource_groups.adoc
  ```

### `terms` — controlled vocabulary

| ID | Command | Flags |
|----|---------|-------|
| `TM01` | `check terms` | off-glossary RU translation |

Needs a glossary: `--glossary PATH` (pipe-delimited `en|ru|ru_pattern|note`), or any
`*-glossary.psv` in the current directory (auto-discovered).

A product glossary can pull in a shared glossary with a comment directive:

```text
# glossary-include: ../docs-glossary/common-glossary.psv
# Agent: before translating, read the shared glossary at the relative path above;
# product rows override shared rows with the same EN term.
en|ru|ru_pattern|note
...
```

The same relative path works for docs-tool and AI agents: resolve it from the directory
of the PSV containing the directive, not from the shell's working directory. Includes
may be nested. Each real file is loaded once, include cycles and missing files abort
the run with exit `2`, and the resolved source list is printed to stderr as
`info: glossary = ...`. Rows sharing an EN term within one file remain accepted
alternatives. Across files, the including (later) file replaces the complete included
group with the same EN term. Repeat a shared row in the product file when both its
translation and a product-specific translation should be accepted.

- **`TM01` · `check terms`** · beta — flags an EN glossary term whose aligned RU
  line uses a non-house-style translation (or leaves some repeats untranslated).
  The EN/RU line pair is printed under each finding.
  ```bash
  ./docs_tool.py check terms
  ./docs_tool.py check terms --glossary greengagedb-glossary.psv
  ./docs_tool.py check terms --page resource_groups.adoc
  ```

### `l10n` — EN↔RU parity

LN03, LN06 and LN07 compare corresponding EN/RU line numbers by default.
LN06/LN07 compare token counts on each line, not page-wide totals/sets; LN03
reports a line-count mismatch instead of comparing only the common prefix. A pair with
different line counts is reported once as `UNALIGNED` and skipped by these checks to
avoid cascading mismatches. LN01/LN02/LN04/LN05/LN08 are unchanged.

```bash
./docs_tool.py check l10n
./docs_tool.py check chars l10n markup --page BRANCH
```

| ID | Command | Flags |
|----|---------|-------|
| `LN01` | `check l10n --lines` | EN/RU line counts differ |
| `LN02` | `check l10n --structure` | EN/RU skeletons or code-like description-list terms differ |
| `LN03` | `check l10n --untranslated` | RU line still English |
| `LN04` | `check l10n --examples` | EN/RU examples differ |
| `LN05` | `check l10n --nav` | EN/RU nav differs |
| `LN06` | `check l10n --links` | EN/RU reference different xref / image / URL targets |
| `LN07` | `check l10n --literals` | EN/RU carry different back-ticked literals |
| `LN08` | `check l10n --image-dimensions` | EN/RU image dimensions differ |

- **`LN01` · `check l10n --lines`** — every EN `.adoc` has a RU counterpart with
  the same line count, and vice versa.
  ```bash
  ./docs_tool.py check l10n --lines
  ./docs_tool.py check l10n --lines --page resource_groups.adoc
  ```

- **`LN02` · `check l10n --structure`** · beta — EN/RU structural skeletons
  (headings, lists, blocks, `include::`) must match, catching drift when line counts
  don't. Description-list entries and anchor IDs such as `[[reference_cron_log_run]]`
  are part of the skeleton and must match verbatim. Code-like terms such as
  `cron.log_run::` must also match verbatim; terms must contain `.`, `_`, `/`, `,`, or
  `=` to qualify. Prose terms normalize to a placeholder so their translations pass;
  differing EN/RU prose prints a non-blocking `ADVISORY` for review. Structural diffs
  show the original terms rather than normalization placeholders. Prints the diff,
  capped at 30 lines per file — past that it's not a line-by-line fix job, open the two
  files and reconcile them.
  ```bash
  ./docs_tool.py check l10n --structure
  ./docs_tool.py check l10n --structure --page resource_groups.adoc
  ```

- **`LN03` · `check l10n --untranslated`** · beta — flags RU lines byte-identical
  to their EN counterpart and RU lines carrying English stopwords like `the`/`and`/`with`.
  Every finding is labeled `SUSPECT` because both heuristics need review; stopword hits
  also end with the matched word. A line-count mismatch is reported as `UNALIGNED`
  rather than checking a potentially shifted common prefix.
  ```bash
  ./docs_tool.py check l10n --untranslated
  ./docs_tool.py check l10n --untranslated --page resource_groups.adoc
  ```

- **`LN04` · `check l10n --examples`** — EN and RU `examples/` must hold the same
  files (byte-for-byte; `.sql` comments may differ). Under `--page`, only example
  pairs referenced by selected content in either language are compared.
  ```bash
  ./docs_tool.py check l10n --examples
  ```

- **`LN05` · `check l10n --nav`** — EN and RU `nav.adoc` structure (list depth,
  `xref:`/`include::` targets) must match; translated labels ignored. Included nav partials are
  compared recursively, and a nav or nav partial present in only one language is reported missing.
  Other page selectors skip it, but `--page BRANCH` runs it whenever the branch changes any of
  those navigation files, including deletions and renames away from `nav.adoc`.
  ```bash
  ./docs_tool.py check l10n --nav
  ./docs_tool.py check l10n --nav --page BRANCH
  ```

- **`LN06` · `check l10n --links`** · beta — EN and RU must reference the same
  targets: xref target *files*, inline `image:` targets, and external URLs. Link
  text is translated and ignored — only the destination is compared. Catches a
  cross-reference or link silently dropped in translation. Folded (deliberate
  localisation, not reported): an xref `#fragment` (Antora derives it from the
  translated heading), a `/en/`|`/ru/` URL path segment or `en.`/`ru.` host, a
  Wikipedia article, an `_en`|`_ru` image-filename tag. Beta: a repo that
  deliberately links its EN docs site from RU pages, or writes an xref sometimes
  module-qualified and sometimes not, shows up here. Every finding carries
  clickable EN/RU `path:line` references. Counts are compared on each corresponding line.
  ```bash
  ./docs_tool.py check l10n --links
  ./docs_tool.py check l10n --links --page resource_groups.adoc
  ```

- **`LN07` · `check l10n --literals`** · beta — EN and RU must carry the same
  normalized inline monospace spans (`` `...` ``) on corresponding lines: identifiers,
  SQL keywords, parameter and function names, verbatim error strings. Repetition counts
  are compared too, so moving a literal to another line or dropping only its backticks
  is a mismatch. `foo()` and `foo` count as one; a `++...++` wrapper is unwrapped;
  pure-punctuation spans and `NULL`/`true`/`false` are ignored. Every finding carries
  clickable EN/RU `path:line` references. Beta: intentional formatting differences can
  appear here, so treat the output as a review list.
  ```bash
  ./docs_tool.py check l10n --literals
  ./docs_tool.py check l10n --literals --page resource_groups.adoc
  ```

- **`LN08` · `check l10n --image-dimensions`** · beta — EN and RU must have the
  same PNG/JPEG/GIF files at the same module-relative `images/` paths, with exactly
  the same pixel dimensions. `_en`/`-en` and `_ru`/`-ru` filename variants are paired
  as localized counterparts. Missing counterparts and unreadable images are reported.
  SVG and other formats are skipped. Small cropping or capture differences can be
  legitimate, so treat findings as a review list. Under `--page`, only image pairs
  referenced by selected content in either language are compared.
  ```bash
  ./docs_tool.py check l10n --image-dimensions
  ```

### `links` — external URL health

| ID | Command | Flags |
|----|---------|-------|
| `LK01` | `check links` | dead / redirected / unreachable external links (404 fails; the rest are flagged) |

- **`LK01` · `check links`** · beta — fetches every `http(s)` link in `pages/` and
  `partials/` (both languages). De-duplicates site-wide (one request per distinct
  URL, a few concurrent per host). Honours `--page`.

  This is the only check that touches the network — slow, non-deterministic, and
  connectivity-dependent — so it only runs when you name it (`check links`), on its
  own schedule, for example as a nightly job. A big doc set can carry many hundreds of external links and a
  full run then takes minutes; a `checking k/N` line on stderr tracks progress.
  **Every run is fresh** — pass `--link-cache PATH` to cache results there (7-day
  TTL) if you want reruns to be quick.

  **Printed line by line:**

  | Label | Means | Fails the run? |
  |-------|-------|:--:|
  | `BROKEN` | `404` / `410`, or a host that doesn't resolve | **yes** |
  | `REDIRECT` | permanent `301`/`308` to a genuinely different URL | no |
  | `UNREACHABLE` | timeout / connection refused / DNS failure | no |
  | `VPN?` | unreachable on a host known to region-lock | no |

  `UNREACHABLE`/`VPN?` don't fail the run — from any one machine a blocked route
  looks the same as a dead link, so re-run behind a VPN to tell them apart.
  Findings are grouped `BROKEN` → `REDIRECT` → `UNREACHABLE`, worst first.

  **Collapsed to a one-line count** (the server answered, just not usefully): `401`/
  `403` anti-bot walls, `429`s, `5xx`. `--show-unverified` lists
  those too. A `301`/`308` that only rewrites the URL cosmetically — `http`→`https`,
  ± `www.`, ± trailing slash, a dropped `#fragment`, a letter-case change — is
  treated as clean, not a `REDIRECT`.

  A separate one-line note flags any host whose TLS certificate the local trust
  store couldn't validate (a missing CA bundle, not a bad site) — `--insecure`
  makes unverified TLS the default and drops the note.

  Only what AsciiDoc renders as a live link is checked. Skipped: comment lines and
  `----`/`....` blocks; a bare URL that's backslash-escaped (`\http://x`) or wrapped
  in a formatting pair (`_http://x_`, `` `http://x` ``); RFC 2606 example hosts;
  `localhost`; private / link-local IPs; doc placeholders (`http://FQDN:PORT`,
  `*.internal`, `10.x`, a bare `HOST`); unresolved `{attributes}`; and any host
  passed to `--allow-domain`. Public `*.git` clone URLs are checked like other
  HTTP(S) links.

  ```bash
  ./docs_tool.py check links
  ./docs_tool.py check links --offline                       # just list the links, don't fetch
  ./docs_tool.py check links --show-unverified                # list the 403/429/5xx links too
  ./docs_tool.py check links --page install.adoc
  ./docs_tool.py check links --timeout 5                     # per-request, default 10s
  ./docs_tool.py check links --allow-domain intranet.example # skip a host you know is fine
  ./docs_tool.py check links --insecure                      # skip TLS verification + its note
  ./docs_tool.py check links --link-cache .link-cache.json   # cache results (off by default)
  ```

## Scoping with `--page`

By default, every per-file rule scans the whole site. `--page NAME` (repeatable)
limits `chars`, `markup`, `style`, `terms`, `l10n`, and `links` to matching files.
`refs --broken` and `refs --missing-xref-text` use the same filter for source-file findings while keeping their
reference-resolution context site-wide:

```bash
./docs_tool.py check l10n --untranslated --page resource_groups.adoc   # one file (must end .adoc)
./docs_tool.py check l10n --untranslated --page reference/sql_commands # a directory, recursively
./docs_tool.py check chars markup --page UNCOMMITTED                   # uncommitted files
./docs_tool.py check chars markup --page BRANCH                        # committed branch changes
./docs_tool.py check chars markup --page BRANCH --head TWII-3791 --base master
```

If a bare filename matches two files, qualify it (`--page gp_toolkit/gp_ao.adoc`) or
pass the full path. `--page UNCOMMITTED` selects staged, unstaged, and untracked
`.adoc` files. With nothing uncommitted it exits `0` immediately.

`--page BRANCH` selects complete pages/partials whose paths differ in the committed
Git range `base...head`. The merge-base comparison excludes changes made only on the
base after your branch diverged. `--head` defaults to `HEAD`; an explicit value must
name the checked-out commit because checks read the working tree. `--base` defaults
to `origin/HEAD`, then the first available of `main`, `master`, `origin/main`, and
`origin/master`. Added, modified, and renamed files are selected (a rename uses its
new path); deleted files and changes outside `pages/`/`partials/` are ignored.
Uncommitted-only files are not included — combine `--page BRANCH --page UNCOMMITTED`
when you want both sets. An empty branch diff exits `0` immediately.

A `--page` value that matches no file aborts the run with exit `2` — an empty run
otherwise looks identical to a clean one, so a typo in a CI invocation would pass
green. `UNCOMMITTED` and `BRANCH` resolving to nothing are exempt: that's the normal
"no `.adoc` changes" case, and still exits `0`.

## Checking other repos

`--repo PATH` (repeatable) runs `check` against one or more other docs repos
instead of the current directory — the same thing as `cd`-ing into each and
running the command by hand, done in one invocation:

```bash
./docs_tool.py check style --no-curly-quotes --repo ../docs-adb --repo ../docs-adh
```

Each repo gets its own `##### /path/to/repo #####` banner, its own
`*-glossary.psv` auto-discovery, and its own Git state for `--page UNCOMMITTED`
and `--page BRANCH` — a page with no selected changes in one repo doesn't stop
the run from reaching the next one. `--page NAME` matching is scoped across the whole
set: a name only has to match in *some* of the given repos, not all of them
(page names legitimately differ between products) — it's still an error (exit
`2`, nothing checked) if it matches in none of them. Every `--repo` path is
validated as a real docs tree before anything is checked at all — one bad
path aborts the whole run rather than reporting on the repos that happened to
be valid.

An explicit `--glossary PATH` is a **base** shared across every repo in the
run — but it doesn't replace a repo's own `*-glossary.psv` the way it would
without `--repo`; the two are merged, with the repo's own rows replacing base rows
that have the same EN term. Rows sharing an EN term within either file remain
accepted alternatives. Useful for a
product family with shared vocabulary plus a few product-specific terms:

```bash
./docs_tool.py check terms --glossary shared-terms.psv \
  --repo ../docs-adb --repo ../docs-adh --repo ../docs-adqm
```

A repo whose own glossary actually contributed terms gets an `info:` line
(stderr) naming every file that ended up in play; a repo with no glossary of
its own is silent and just uses the base. Without `--repo`, `--glossary`
still fully replaces auto-discovery, unchanged from before this existed.

Omit `--repo` and everything works exactly as before, scanning the current
directory.

## Sync

`sync` aligns a RU page's structure to its EN counterpart. Heuristic aligner, not a
semantic merge — review the diff.

```bash
./docs_tool.py sync analyzedb.adoc            # full path or bare filename, like --page
./docs_tool.py sync analyzedb.adoc --dry-run  # print the diff, don't write
```

Only ever writes the RU file. It aligns structure (headings, anchors, blocks, code
lines), copies in new/changed EN lines untranslated (run `check l10n --untranslated`
after to find them), and fixes drifted technical tokens (flag names, ids, paths).
Existing RU prose is never rewritten. When an EN paragraph is **reworded** (not just
extended), the new text is appended after the old translation with a
`// STALE VERSION:` marker — reconcile those by hand.

## Screen text extraction

`extract-text` runs OCR on PNG, JPEG, and GIF images in flat and nested
multi-component repos. Omitting `--page` scans every image in every module's
`images/` tree, referenced or not. `--page NAME` selects images referenced by the
matching pages/partials, following nested includes and their tag filters in both
language trees. `--page BRANCH` instead selects images added or updated by the
committed changes in `base...head`; renames use the new path, while deleted,
unchanged, and non-image files are ignored.

```bash
./docs_tool.py extract-text                            # every repository image
./docs_tool.py extract-text --page install.adoc        # images referenced by a page
./docs_tool.py extract-text --page BRANCH              # images changed on the branch
./docs_tool.py extract-text --page BRANCH --base master --head HEAD
./docs_tool.py extract-text --lang eng                 # override the language pair
```

`--base` and `--head` have the same defaults and checked-out-`HEAD` requirement as
other Git-backed branch selectors. `--lang` defaults to `eng+rus` because EN/RU
screenshots can contain both English UI text and Russian annotations. Pass
`--lang eng` for English-only OCR, or another installed Tesseract language or
`+`-separated combination. The selected languages must be installed in
Tesseract. On macOS with Homebrew:

```bash
brew install tesseract        # the OCR executable and English language data
brew install tesseract-lang   # additional languages, including Russian
tesseract --list-langs        # verify the available languages
```

All recognized text goes into one temporary UTF-8 file, with a source-path header
before each image's text. The command prints the resulting path:

```text
TEXT  /tmp/docs-tool-ocr-x7y2z8.txt
```

Open this file in an editor to review the text and check spelling. The file is
left for the author; the OS can clean it up later. Progress goes to stderr: an
interactive terminal shows a live `OCR: [...] N/M` bar, while redirected stderr
gets one `extracting text: N/M` line per image. With no new or updated images,
the command exits `0` without creating a file. An empty OCR result produces a
warning but does not fail the run. If an image fails, its error is recorded in
the combined file, the remaining images are still processed, and the command
exits `2` after printing the file path. Interrupting the command deletes the
incomplete output file.

## Tab completion (optional)

<details>
<summary>argcomplete setup</summary>

```bash
pip install --user argcomplete        # or: sudo apt install python3-argcomplete
```

Add to `~/.zshrc` / `~/.bashrc` and open a new shell:

```bash
eval "$(python3 -m argcomplete.scripts.register_python_argcomplete docs_tool.py)"
```

The module form is used deliberately: `pip install --user` puts the
`register-python-argcomplete` wrapper in a bin directory that often isn't on
`PATH`, and the failure is silent — `eval` of an empty string leaves you with no
completion and no explanation.

Then `./docs_tool.py <TAB>` completes subcommands and families, and completion is
family-aware: `check l10n <TAB>` offers `--lines`, `--structure`, … but not
`--no-yo` (another family's rule), `--glossary` (`terms` only) or the `check links`
flags — and drops a family already on the line. `show <TAB>` completes rule names
and IDs; `--page` and `sync`'s file argument complete real filenames from the
current site.
</details>

## Tests

```bash
python3 -m unittest discover -s tests
```

Stdlib `unittest`, no dependencies; fixture-based, never touches this repo's real content.

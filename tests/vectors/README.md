# Test vectors

Language-neutral JSON test cases for pure logic (`src/untitled3000/core/`): plain data that
any tool or language can run; the Python suite runs them through `test_vectors.py`. A
vector says *what* the function returns for an input, never how.

## Layout

```
tests/vectors/<area>/<name>.json
```

`<area>` is the logic under test (usually the `core` module, e.g. `patch_lines`), `<name>`
one aspect of it (e.g. `map`, `selection`).

## Schema

```json
{
  "description": "what the cases of this file check",
  "cases": [
    {
      "id": "unique_within_the_file",
      "description": "optional: what this case is about",
      "input": {"...": "the arguments, as a JSON object"},
      "expected": "the result, any JSON value"
    }
  ]
}
```

- **Plain JSON only**: objects, arrays, strings, numbers, `true` / `false` / `null` — no
  tuples, sets, `NaN` / `Infinity`, comments or trailing commas. A missing value is `null`;
  a pair or a set is an array (a set sorted).
- **Positions**: lines and rows are the numbers the function itself uses (say in the file's
  `description` whether 0- or 1-based); character offsets are **code points** (not UTF-8
  bytes, not UTF-16 units). Where a case is about another unit, the field name says so:
  `pos_utf8`, `start_utf8`, `col_utf8`, `sels_utf8` are UTF-8 byte offsets (what the
  editor's text control uses); in `positions/*` the `encoding` / `from` / `to` fields name
  the unit of `column` (`utf-8` bytes, `utf-16` code units, `utf-32` code points).
- Text is UTF-8; line ends inside strings are written as they are (`\n`, `\r\n`);
  invisible characters (BOM, U+2028, NBSP …) are written as `\u` escapes.
- Error results are stable codes (`{"error": "crosses_hunks"}`), never messages. The one
  exception is `plugin_manifest/parse`, whose messages are what a plugin author reads, so
  they are the result.
- `id`s are unique within a file; the pytest id is `<area>/<name>/<id>`.
- Cases that need files (`ignore/rules`, `settings/resolve`) list them in `input`; the
  adapter writes them to a fresh temporary directory (the file's `description` says how).

## Running them

`uv run pytest tests/vectors` — one test per case. `test_vectors.py` keeps a table
`ADAPTERS`: `"<area>/<name>"` (or `"<area>"` for every file of the area) → a small function
that takes the case's `input`, calls the real code and returns plain JSON values, which
are compared with `expected`. `test_vector_files_are_well_formed` checks the schema and
that every file has an adapter; `test_every_adapter_has_a_file` the reverse.

## Adding vectors

New or changed pure-logic behaviour gets vectors in the same commit: add the cases (or a
file) and, for a new file, its adapter. The existing pytest tests stay; vectors state the
behaviour as plain data.

| Area | Files | Code |
|---|---|---|
| `patch_lines` | `map`, `selection`, `find` | `core/patch_lines.py`: rows of a unified diff ↔ review comment lines |
| `fuzzy` | `match`, `rank` | `core/fuzzy.py`: subsequence matching, match positions, ranking |
| `jsonc` | `loads`, `strip` | `core/jsonc.py`: comments, trailing commas, error line / column |
| `keymap` | `normalize`, `format`, `parse`, `resolve`, `keys_for` | `core/keymap.py`: key strings, labels, layered bindings, chords |
| `when` | `evaluate` | `core/when.py`: context-key expressions |
| `selection` | `word_at`, `find_all`, `steps`, `from_changes` | `core/selection.py`: multi-cursor commands (UTF-8 offsets) |
| `semver` | `parse`, `compare`, `sort`, `newest`, `is_newer` | `core/semver.py`: versions, tags, development builds |
| `ignore` | `rules`, `clean_excludes`, `rg_globs`, `tree_visibility` | `core/ignore.py`: gitignore semantics, project excludes |
| `positions` | `length`, `convert`, `advance`, `lines` | `core/positions.py`: UTF-8 / UTF-16 / code point columns |
| `textpos` | `line_index`, `offset`, `position`, `advance`, `lsp`, `span` | `core/textpos.py`: (line, UTF-8 column) positions and offsets |
| `plugin_manifest` | `parse`, `activation`, `compatible`, `menu` | `core/plugin_manifest.py`: validation and its messages |
| `plugin_source` | `parse`, `versions`, `is_newer`, `label`, `changelog_url`, `check_due` | `core/plugin_source.py`: install spec, per-plugin version tags (monorepos), source labels and links, periodic update checks |
| `find` | `find_all`, `next_match`, `replace` | `core/find.py`: regex / case / whole word, replacement groups |
| `settings` | `parse`, `resolve`, `changed` | `core/settings.py`: layers default / plugins / user / project, per syntax |
| `status_layout` | `fit_widths`, `measure_overhead` | `core/status_layout.py`: status bar widths that keep room for the message field (px) |
| `minimal_edit` | `edits`, `line_endings` | `core/minimal_edit.py`: the smallest edits from one text to another (code points + UTF-8), a tool's line endings |
| `save_participants` | `order`, `timeout`, `limits`, `save_order` | `core/save_participants.py`: which save participants run, in which order, with how much time |

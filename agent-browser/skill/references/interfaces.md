# Browser interfaces

All examples are one command per shell call. Use profile/session flags after the verb
when using the skill's allowlist. File paths must be local, readable UTF-8 files within
the working directory, session download/screenshot directory, or configured `upload_roots`.
The daemon checks them against your working directory, not its own. Refused: the
agent-browser state folder, dot-named files/folders below the allowed folder, dot-folders
directly under home (except `.claude`), key files, UNC/device paths, and non-fixed drives.

```text
agent-browser goto https://example.com --no-snapshot
agent-browser snapshot --exclude-chrome --viewport
agent-browser fill e5 --text-file note.txt
agent-browser type --label "Short description" --text-file note.txt
agent-browser eval --reason "read a field's data attributes" --js-file inspect.js
agent-browser wait --gone "#spinner" --text-gone Saving
agent-browser journal --sessions
agent-browser fill-form --file fields.json
agent-browser batch --file steps.json --expect "text:Saved"
agent-browser click --role button --name Save --expect "text:Saved" --expect "url:changed"
agent-browser api https://example.com/api/items --fields result.id,result.name --max-items 20
agent-browser commit api https://example.com/api/items --method POST --json-file payload.json
agent-browser screenshot --annotate
agent-browser table e15 --max-cell-chars 120 --offset 0 --find Open
agent-browser table "#results" --next "#next" --key ID --column Name --max-pages 10 --max-rows 1000 --export csv
agent-browser click e12 --expect "response:POST **/api/items:2xx" --expect "persisted:#priority=High" --trace
agent-browser check http://localhost:3000
agent-browser bookmark add inbox https://example.com/inbox
agent-browser bookmark open inbox
agent-browser state --command 0123456789abcdef0123456789abcdef
agent-browser output --id 0123456789abcdef0123456789abcdef --offset 0
agent-browser commit journal --clear
agent-browser commit journal --clear --include-unknown
```

## Output contract (`contract_version: 2`)

Replies are compact single-line JSON bounded to 24,000 UTF-8 bytes (CLI `text` follows `--max-chars`, default 8,000).
Empty/zero/false defaults (`observed`, `diagnostics`, `frames`, `new_tab`, `dialogs`, `downloads`, `truncated`, `navigated`, `sign_in_suspected`) are omitted; absent `refs_valid` means valid, and `snapshot_file` is emitted only when `truncated: true`.
`snapshot` is a newline-delimited string with 1-space indent and `@ref` suffixes (e.g., `button "Save" @e12`); actions accept `e12` or `@e12`.
Non-navigating action diffs compare stripped lines keyed by `@ref` and group same-ref edits under `changes.changed` (omitting empty `added`/`changed`/`removed` buckets).
`--no-snapshot` skips snapshot capture on `goto`, `bookmark open`, `back`, `reload`, `wait`, `tab`, and action verbs while preserving sign-in, allowlist, dialog, and download alerts.
`--find TEXT` works on `snapshot`, `goto`, `bookmark open`, `back`, `reload`, `wait`, and `tab`.

## Forms and batches

`fields.json` (`fill-form --file`) is a list (1–100 items), or `{"fields": [...]}`:

```json
[
  {"target":{"label":"Short description"},"operation":"fill","value":"Investigating"},
  {"target":{"ref":"e7"},"operation":"select","value":"2 - High"},
  {"target":"e8","operation":"check","value":true},
  {"target":"e9","operation":"uncheck","value":false}
]
```

Preflight checks uniqueness (including semantic/ref aliases), credentials, control type,
disabled/read-only state, and select options before changing any field. `completed_fields`
lists zero-based indices. No field submits the form.

`steps.json` (`batch --file`) is a list (1–25 steps), or `{"steps": [...]}`:

```json
[
  {"op":"click","target":"e4"},
  {"op":"fill","target":{"label":"Search"},"text":"INC0010023"},
  {"op":"press","key":"Enter"},
  {"op":"wait","text":"Results"}
]
```

Allowed `op` values: `click`, `fill`, `type`, `press`, `select`, `check`, `uncheck`, `hover`, `scroll`, `wait` (`eval`, `upload`, `api`, `goto`, `stop`, `journal`, `run`, `batch` are refused).
Every step still enforces credential guards, host/allowlist policy, and dialog blocks; any `enter: true` step requires a `commit` profile. One final diff/envelope is returned with `completed_steps` (and on mid-batch failure, `details.completed_steps` + `details.executed`).

## Snapshots and expectations

Snapshot values: each field line with a value is checked before it is shown (budget: 200 checks / 2 s).
Credential-looking, unverifiable, ref-less, or over-budget fields show `***` and are scrubbed from enclosing names (confirmed secrets page-wide).
Childless structural containers (`navigation`, `region`, `group`, `form`, `main`, `tablist`, `table`, `listbox`, `menu`) are pruned, and >15 options in one listbox/menu collapse with a count marker unless `--find` or `--full` is passed.
`--exclude-chrome` skips `banner`, `navigation`, and `contentinfo` subtrees; `--viewport` keeps elements intersecting the viewport (fail-safe keeping unreadable/over-budget refs).
`/url` lines in `--full`/`--find` are redacted. `--find` never matches masked values or redacted links.

Expectations accept `text:...`, `gone:e12`, `url:changed`, `response:METHOD URL_GLOB:STATUS`,
`value:e5=High`, `checked:e8`, `unchecked:e8`, `count:#results tbody tr=12`, `download:*.csv`,
and `persisted:#priority=High` (exact value after one reload of a confirmed GET/HEAD document;
requires a 2xx response or new success message). `text:` requires a new occurrence beyond the
pre-action baseline (`wait --text` accepts already-shown text). Repeat `--expect` for AND checks.
Text, URL and response checks stay with the target tab and its reported popup.
After a persistence reload with `--no-snapshot`, refresh refs before the next action.

`wait --gone TARGET` holds until nothing matching the ref/selector is visible; `--text-gone TEXT`
until no frame shows the text. `gone_seen: false` means the target was never visible during the wait.

`eval` requires `--reason TEXT`; receipts keep the reason, never the script.

## API, tables, diagnostics, and bookmarks

`api` reads use GET/HEAD; writes require `commit api`. Requests stay on the current tab's exact
origin with redirects/retries disabled. Non-credential response headers are omitted by default
(pass `--include-headers` to include them). Inline bodies are scrubbed of session cookies, `g_ck`,
JWTs, and token-shaped values after credential-named keys (`body_masked`); tokens surviving
decoding/folding withhold the body (`body_withheld`). `--fields a.b,a.c` and `--max-items N`
project/slice parsed JSON *after* full-body scrubbing. 401 or off-origin/IdP redirects open a
`needs_human` handoff; 3xx redirects withhold body (`redirect: true`); 403 returns its untrusted body with a `note`.
The Python bridge (`save_response=True`, used by `servicenow-client`) saves byte-exact files and always returns headers.

`table` reads the page's one visible table (or ARIA grid if no table). Default inline caps are
100 rows and 250 chars/cell (`--max-cell-chars 20..2000`; `--export` defaults to 2,000 chars/cell).
Use `--offset N`, `--find TEXT`, `--column HEADER`, `--max-rows N` (1–10,000), `--key HEADER`,
`--next SELECTOR` (`--max-pages 1–100`, default 10, requires `act`), and `--export json|csv`.
Paginated rows have no actionable refs; inspect `complete`, `truncated`, and `stop_reason`.
Search and keys use full cells before column selection. `cells_clipped` counts shortened output cells,
including in a complete set of rows.

Receipts retain bounded, redacted `diagnostics` (console/page errors, request timings without queries/secrets);
replies omit `diagnostics` when 0 events occurred. `--trace` opts into a sanitized timing trace ZIP
(no DOM/screenshots/bodies).

`check URL` accepts only loopback (`localhost`, `127.0.0.1`, `::1`), uses a temporary 390x844 page,
blocks external requests/redirect hops/WebSockets (`blocked_external`), closes popups (`popups_closed`),
and reports `unlabeled_controls`.

`bookmark add|list|open|remove` manages named page bookmarks shared across sessions of one profile.

## Evidence and permissions

Journal inspection returns `next_offset`; `state` returns `command_next_offset`. Oversized receipts
return `r<command_id>` readable directly from SQLite via `output --id ID --offset 0`.
`journal --sessions` lists all sessions holding evidence. `evidence_retention_days` in `config.json`
prunes old settled evidence automatically.
`commit journal --clear` deletes this session's settled receipts/files and resolved handoffs while
retaining unknown write receipts and open handoffs (`--include-unknown` removes those too with user approval).

A `hosts` rule in `config.json` overrides `permission`, `eval`, and `uploads` per site (subdomains included).
`agent-browser/claude-permissions.json` asks before `commit`, `eval`, `journal --clear`/`--include-unknown`,
`stop --all`/`--force`, `--accept-dialog`, and `--discard-changes` (flags must be spelled out).

## Error handling

| Error | Next action |
| --- | --- |
| `stale_ref` | Take a fresh `snapshot` and select the new ref. With `details.current_tab`, confirm the active tab. |
| `ref_not_found` | Read the newest snapshot; do not guess refs. |
| `not_found` | Verify the target, current page, bookmark, or handoff ID. |
| `action_timeout` | Inspect `state` before retrying a potentially completed action. |
| `action_failed` | Read the error and verify control state. |
| `guarded` | Respect the guard/policy; use the human-owned route or stop if a `hosts` rule refused it. |
| `dialog` | The command already ran and saw Cancel. Repeat with `--accept-dialog` only if authorized. |
| `unsaved_changes` | Edits were kept. Save them, or repeat with `--discard-changes` only if authorized. |
| `not_running` | Open the authorized URL (`goto`) or run `start`. |
| `timeout` | The command may have run: inspect its receipt (`state --command ID`) first; only a `wait` is safe to repeat. |
| `busy` | Another session held the browser; the command did not run. Repeat it. |
| `protocol_mismatch` | Explicitly restart the shared profile (`stop --all`, `start`); do not replay a write. |
| `journal_full` | Inspect `journal` / `journal --sessions` and clear evidence when authorized. |
| `output_storage`, `io` | The reply was lost; read `details.receipt` before repeating. |
| `daemon` | Unexpected failure; run `journal` before repeating an action. |

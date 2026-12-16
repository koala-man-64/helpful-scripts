# agent-browser

A modular CLI, [`agent_browser.py`](agent_browser.py) plus `agent_browser_core/`, that gives an AI agent working through a
shell a real, visible Microsoft Edge (or Chrome) window. It exists for Claude Code sessions on
models that do not get the built-in browser tools (Haiku, Sonnet, Opus 4.6): the model runs
`agent-browser goto URL`, reads the page back as a list of element refs, and acts on those refs
one command at a time. Playwright does the driving; the model only ever sees JSON.

- One command per step, JSON on stdout, a structured error on stderr with an exit code the model can branch on.
- A per-profile background daemon keeps the window, its cookies, and the element refs alive between commands.
  Sign in once in the window; the profile keeps the session.
- Elements are addressed by refs (`e12`, `f2e5` inside an iframe) from Playwright's own accessibility snapshot,
  filtered to what an agent can act on and capped so it never overflows the Bash tool's output limit.
- Guardrails live in code: password and one-time-code fields (and fields the tool cannot inspect) are refused
  for typing and as an `eval --ref` target, only `http(s)` URLs open, uploads
  come only from the working folder or the profile folder, page text never reaches a hint, and URLs (link targets
  in snapshots too) are redacted before they are printed or logged. What a person typed into such a field shows
  as `***` in snapshots.

## Quickstart

```powershell
$env:PIP_INDEX_URL = "https://pypi.org/simple"; $env:PIP_EXTRA_INDEX_URL = ""; $env:PIP_NO_INPUT = "1"
python -m pip install --user "playwright>=1.61,<1.66"   # Edge or Chrome is used as installed; no `playwright install`
python -m pip install --user -e agent-browser           # console script: agent-browser
agent-browser doctor                                    # Python, Playwright, browser, policies, Job Object, skill
agent-browser goto https://example.com                  # opens the window and prints the page as refs
agent-browser click e5
agent-browser stop                                      # releases this session; sign-in stays on disk
```

Install the Claude Code skill by copying [`skill/`](skill/) to `~/.claude/skills/agent-browser/`, then merge the
`permissions.ask` rules of the caller permission template [`claude-permissions.json`](claude-permissions.json) into
`~/.claude/settings.json`. The skill's `allowed-tools` preapproves most of its verbs, so those ask rules are what keep
commit, eval, evidence clearing, dialog acceptance, discarding edits and shared stops behind an approval prompt. Every
Claude Code session on the machine then knows the tool.

```powershell
New-Item -ItemType Directory -Force "$HOME\.claude\skills\agent-browser" | Out-Null
Copy-Item -Recurse -Force .\agent-browser\skill\* "$HOME\.claude\skills\agent-browser"
```

`python agent_browser.py <verb>` works identically without the console script.

`python -m agent_browser` also works. The interfaces are private to helpful-scripts.
Installing repository templates is a separate step; editing them does not update an already-installed caller policy.

### Update an existing installation after a merge

Version `0.3.0` uses JSON contract 2 and daemon protocol 4. Check all three with
`agent-browser --version`. This release is CLI-only. Callers using the old MCP
entry point need to switch to the CLI. Refresh the installed skill from `skill/`
so it describes the same commands and compact replies.

On Windows, use `Get-Command agent-browser` to find the launcher on PATH. Use its
Python interpreter to run `python -m pip show agent-browser` and check the install location.

- **Editable install.** If pip lists an `Editable project location`, update that checkout
  to the merged commit. New CLI invocations pick up the source changes. Rerun the
  editable install if the dependencies or entry points changed.
- **Wheel or other regular install.** Reinstall from the merged source, even when the
  package version is unchanged. For a per-user install, run this from the root of a
  clean `helpful-scripts` checkout at the merged commit. Use `--no-deps` when the
  installed Playwright version already satisfies `agent-browser/pyproject.toml`.

  ```powershell
  python -m pip install --user --force-reinstall --no-deps ./agent-browser
  ```

  If requirements changed, run `python -m pip install --user ./agent-browser` first
  to resolve them. In a virtual environment,
  use that environment's Python and omit `--user`.

Run `agent-browser doctor` to verify the installed command. A running daemon keeps
its loaded code. Check `agent-browser status --profile NAME` for `stale_code: true`
and restart that profile after its users have finished.

## Commands

Global flags, before or after the verb: `--profile NAME`, `--tab TAB` (target a specific tab by stable id `t1`, `t2` or 1-based index without switching the active tab), `--timeout SECONDS`, `--snapshot` (full snapshot after an
action), `--no-snapshot` (minimal status envelope without a snapshot or action diff; cannot combine with `--snapshot`), `--max-bytes N` (default `8000`), `--session ID`, repeatable `--expect CHECK`, `--trace`, and `--version`.
`--expect` may appear before and after the verb (and around `commit`); every check from every place
applies, in command-line order. `--timeout` takes 0-86400 seconds. Defaults: 15 for actions
(`AGENT_BROWSER_TIMEOUT_SECONDS`), 30 for goto/back/reload, 45 for start (browser boot only; the
`start --url` navigation keeps 30), 10 for stop, 60 for downloads and 60 for wait. Only wait is capped, at 100.

The detailed [agent interface reference](skill/references/interfaces.md)
covers exact role/name or label targets, UTF-8 text/JS file inputs, `batch`/`fill-form` JSON schemas, and the full error-class table.
`fill-form --file fields.json` preflights every field, applies credential guards,
supports fill/select/check/uncheck, never submits, and reports partial completion.
All fields stay on the original tab even if an earlier field opens a popup;
closing that tab stops the remaining field operations.
`batch --file steps.json` validates all 1-25 steps upfront (`click`, `fill`, `type`, `press`, `select`,
`check`, `uncheck`, `hover`, `scroll`, `wait`), enforces per-step credential, dialog and host guards,
returns one final diff (or brief envelope with `--no-snapshot`), and reports `completed_steps` on error;
any step with `"enter": true` requires a `commit` profile (use `commit batch`).
`screenshot --annotate` uses temporary noninteractive ref labels removed in `finally`.
`table [REF]` requires a unique table/grid and returns ordered columns/rendered rows
with refs/cells (grid cells included). Without a REF it takes the page's one visible
table; an ARIA grid only when there is no table. To traverse pages, use stable selectors:

```text
agent-browser table "#results" --next "#next" --max-pages 10 --max-rows 1000 --key ID --column ID --column Name --export csv
```

`--next` requires an `act` or `commit` profile. Once it clicks Next, it waits for a page change
and for the table and its Next control to finish any loading marked by `aria-busy`.
An empty grid with a disabled or missing Next can still be loading. If the page change
cannot be confirmed by the deadline, the reply and any saved JSON export report
`complete: false` and `stop_reason: "deadline"`. On a page it has finished reading, a missing
or disabled Next ends extraction. Extraction is bound to the original tab
and stops if it closes or leaves its original origin; a scripted redirect may already
have navigated before it is detected.
Limits are 1-100 pages (default 10), 1-10000 rows (paginated/export default 1000; plain inline
`table` default 100, reporting `more_rows: true` when clipped), and `--max-cell-chars` (20-2000;
default 250 inline, 2000 for `--export`). Inline `table` also supports `--offset N` (0-based row
skip) and `--find TEXT` (case-insensitive substring match across cells).
Search, keys, duplicate detection and page comparisons use the full normalized cells
before column selection and display clipping. When the output shortens any cells,
`cells_clipped` gives their count in the reply and JSON export. `complete` describes
row coverage. A cell that exceeds the extraction budget stops the read with `byte_limit`.
A plain `table` read also observes the byte limit and command deadline.
If one cuts the read short, the response includes `truncated: true` and `stop_reason`.
Repeat `--key` for a composite row identity. Pagination deduplicates identical rows when no key is supplied.
Repeat `--column` for exact column headers in the requested output order.
Tables without headers use stable `column_1`, `column_2`, … names for bounded
extraction and exports, based on the first nonempty page's width.
Paginated results include `pages`, `complete`, `truncated` and `stop_reason`;
limits, repeated pages and schema changes are reported rather than treated as a
complete extraction. Paginated rows do not carry actionable refs. The table and next
targets must survive navigation: refs are only for single-page reads.
`--export json` or `--export csv` saves an artifact under the session's evidence
directory, returns `export_file`, and uses the profile evidence quota and journal cleanup.
CSV prefixes formula-like cells and headers with an apostrophe for spreadsheet safety;
JSON preserves the extracted strings.

`check URL` uses a
temporary 390x844 loopback diagnostics page and preserves the working tab; `check REF`
retains its behavior. That page shares the signed-in profile, so every request it makes
to a host other than `localhost`, `127.0.0.1` or `::1` is blocked, each redirect hop and
its dedicated workers' requests included, and reported by host in `blocked_external` (untrusted). A
redirect of the page itself off loopback, or a page that ends up off loopback, fails the
check as `guarded` (`details.blocked_external`, page-derived). The page's WebSockets to other
hosts never connect, and popups it opens, and theirs, are closed (`popups_closed`).
Not covered: a popup's traffic until it is closed (its first request at least), a
worker's WebSockets, a service worker (which the page can also register; it stays in the
profile for that loopback origin), and redirect hops inside a cross-site iframe (for
example a `localhost` frame on a `127.0.0.1` page).

`api URL` uses the current tab's exact origin and browser cookies. Writes require
`commit api URL --method POST --json-file payload.json`, which sends `Accept` and
`Content-Type: application/json`. No redirects or retries;
profile host policy is checked before dispatch. Inline CLI replies omit response
headers unless `--include-headers` is passed (saved-response calls from the Python
bridge always retain them). When included, response headers named like credentials
(cookie, `auth`, token, session, `g_ck`, secret, CSRF/XSRF, password, credential, or
ending in `key`, such as `X-API-Key`) and the redirect pair `Location`/`Refresh` are
omitted. The rest come back single-line, without invisible characters, and with their
URLs redacted, including `Content-Location` and `Link` targets. The body comes back
inline (JSON, else UTF-8 text with undecodable bytes replaced) and scrubbed, and the
returned header names and values go through the same scrub. `--fields a,b.c` and
`--max-items N` project JSON arrays/objects strictly *after* the full body is scrubbed
(never before, so a withheld body stays withheld even when `--fields` excludes the secret key). Invisible characters are stripped, and
this session's tokens become `***`. Those are the page's `g_ck` (read from its same-origin
frames) and the cookie values for the request and page URLs, wherever they occur (in
strings, keys, headers, and JSON numbers read as digits), plus, as a backstop for
tokens the daemon cannot know, a token-shaped value (16+ characters with a digit or
capital) after a credential-named key (`g_ck`, `sysparm_ck`, `X-UserToken`, `JSESSIONID`,
`glide_session_store`, names ending in `token`, `session` or `secret_key`, ...) as
`key: value`, `key = value` or `'key', 'value'`, in an `<input>` or `<meta>` named like one,
after `Bearer`/`Basic`, or shaped like a JWT. `body_masked` counts the masks. A JSON value
under a credential-named key that is not token-shaped (`"state": "1"`) keeps its value; a
long one with a digit or capital (`"code": "ERR_INVALID_PAYLOAD"`) is masked even when it
is not a secret. Then the scrubbed body is decoded (HTML entities, JS escapes,
percent-encoding; two layers deep) and read without separators or markup, with a
character whose NFKC form is one ASCII letter or digit read as it: a known token still
visible there (encoded, split, case-changed or in fullwidth letters), or a key-and-token pair only the decoding shows, withholds the whole body. `body`
is then a placeholder, `headers` is empty, `body_withheld` says why (`session_token`;
`unverified` when the cookies cannot be read; `too_large` over 8 MiB; `too_deep` for
deeply nested JSON) and a `note` suggests a narrower request. Not detected: base64, hex or
three-layer encodings of a token, ligatures and other multi-letter forms, a token split
by other text (one piece per table cell or JSON member), tokens of other origins, and an unknown token in a shape the backstop
does not list. So read pages with `text` or `snapshot` and keep `api` for data endpoints
(the skill preapproves `api`). An inline request may not send `Range`: a slice could end
inside a token. The scrub of an ordinary 8 MiB body takes 1-2 s, a hostile one up to about
4.5 s. A 401, or a redirect
to another origin, a sign-in path or an identity provider, opens a human handoff
(`needs_human`, `handoff_id`) and focuses the
window once: a repeat while that handoff is open, with no navigation since, returns the
same ID. Every redirect (3xx other than 304) returns `redirect: true` and a placeholder
instead of its body, which can echo sign-in codes. Other redirects and a 403 open no
handoff and add a `note`; a 403 returns its real (untrusted) body. A gateway that
answers an expired session with 403 needs an explicit `needs-human`. Response byte
limits are post-download checks: Playwright buffers the response, so they do not
impose a hard memory bound. An inline body holds at most 8 MiB, and binary content is not
preserved. Only the Python bridge (`client.browser_request`, used by servicenow-client) can
save a response to a guarded file, which carries binary attachments without oversized
JSON; that file is byte-exact, not scrubbed. Relative transfer paths resolve against the caller's working directory.
`--servicenow` sends the page's `g_ck` session key (from a same-origin frame) as `X-UserToken`; the reply
carries no request headers. Cookies/auth headers stay in the daemon.
`SERVICENOW_AUTH=browser` in servicenow-client needs both packages, matching instance origin and a usable same-origin session key. A page without one
(not signed in, or not a classic page) returns `unsupported_browser_auth` before any
request and opens no handoff; its hint names `needs-human --signed-in`. An expired
session (401 or sign-in redirect) opens a handoff as above.

`run sn/add-work-note --number INC0010023 --text-file note.txt` previews the built-in
classic-form recipe. The recipe uses the Number, Work notes, and Update controls in the
original tab's `gsft_main` record frame. `commit run` rechecks record identity before submitting once, reloads
the same record and checks persistence. The preview is a read: it checks identity, an
existing draft and an identical displayed note (`guarded`, as on commit), and for an
unfamiliar layout or a draft returns `blocked: true` with `blocked_reason` instead of a
handoff. Only `commit run` opens a human handoff for those.
Applicable ServiceNow site notes appear once per session/host. Real instance write
qualification requires a separately authorized test record.

| Verb | What it does |
|---|---|
| `start [--url U] [--browser msedge\|chrome] [--exe P] [--headless] [--window-size W,H] [--max-chars N]` | Open the window for a profile. Idempotent: never a second window. |
| `stop [--all] [--force] [--discard-changes]` | Release only this session. A tab with unsaved edits stays open and keeps the session (`unsaved_changes`; the other tabs still close) unless `--discard-changes`. When every other session that used the browser has stopped too (tabs a human opened by hand don't count), this stop also closes the window and ends the daemon (`stopping: true`). all/force explicitly affect the shared profile and close every tab without asking, so `--discard-changes` with them is a usage error. A stop that ends the daemon checks what it claims: the daemon, its driver and its browser are ended through the kernel (`taskkill` and the CIM query, which need WMI, are only fallbacks), and if the daemon or a browser holding the profile is still running afterwards, or the daemon is still starting and cannot be named yet, the stop fails with `profile_in_use` and `details.still_running` (the pids) instead of reporting `stopped: true`. The session record stays until a stop has seen that nothing holds the profile, so the same command, or the next `start`, finds a leftover again. `killed_pids` lists only processes that are gone. When the process list could not be read, the result carries a `note` saying a leftover browser was not looked for. This profile only: other profiles keep running. Cookies stay. |
| `status [--all]` | Running, pid, tabs, uptime, `stale_code`; `--all` lists every profile, and so does a plain `status` (no `--profile`, no `AGENT_BROWSER_PROFILE`) while more than one profile runs. Exit 0 whether or not a browser runs; 2 for an invalid or reserved (`_doctor`) `--profile`; 1 when the profile path is too long for Chromium. |
| `goto URL [--wait load\|domcontentloaded] [--new-tab] [--find TEXT] [--discard-changes]` | Navigate (starts the browser if needed) and return the page (or a brief envelope with `--no-snapshot`). |
| `bookmark add NAME [URL] [--replace]` | Save the current tab, a tab selected with `--tab`, or an explicit URL. Use `--replace` to change an existing name's destination. |
| `bookmark list` / `bookmark remove NAME` | List or remove bookmarks in the selected profile, including while the browser is closed. |
| `bookmark open NAME [--new-tab] [--find TEXT]` | Open the saved page with the same tab targeting, host checks and unsaved-edit handling as `goto`. |
| `snapshot [--full] [--find TEXT] [--ref REF] [--exclude-chrome] [--viewport]` | The page as compact `@ref` lines. `--find` keeps matching lines plus parents (never matching a masked value or redacted link); `--exclude-chrome` drops `navigation`/`banner`/`contentinfo`; `--viewport` keeps elements in the current viewport. |
| `click REF [--double] [--right]` | Click. Popups become the current tab. |
| `fill REF TEXT [--enter]` | Replace a field's text. Refuses password and code fields. |
| `type REF TEXT [--delay MS] [--append] [--enter]` | Type key by key (typeahead fields); clears first unless `--append`. |
| `press KEY [REF]` | `Enter`, `Tab`, `Escape`, `Control+a`. Only those three on a secret field. |
| `select REF VALUE...` | Pick options by label or value; a bad label fails at once with the options listed. |
| `check REF` / `uncheck REF` / `hover REF` / `scroll [REF] [--down PX\|--up PX]` | Idempotent element actions. `check URL` is the loopback diagnostics page below. |
| `text [REF] [--max-chars N]` | Readable text of the page (every frame) or of one element (default `8000` chars). |
| `value REF` | Current value of a field (masked on secret fields). |
| `screenshot [REF] [--path F.png] [--full-page] [--annotate]` | PNG under the profile's `shots/` (or a path under the cwd); `--annotate` draws temporary ref labels. |
| `wait [--url-contains S] [--text S] [--ref R] [--selector S] [--gone TARGET] [--text-gone S] [--signed-in HOST] [--seconds N] [--find TEXT] [--timeout S]` | Conditions AND-ed; cooperative polling; default 60 s, at most 100 s per call; inspect the receipt after timeout before deciding what to do next. `--gone` holds until nothing a ref or selector names is visible (a ref whose element or frame is no longer there is gone); `--text-gone` until no frame shows the text. A frame that cannot be read is not counted as absence, and a selector that cannot be parsed is `validation`. `gone_seen: false` in the reply means the target was never visible during the wait: it had gone before the wait began, or it never matched. Refused on a page outside `allowed_hosts`. |
| `back [--find TEXT]` / `reload [--find TEXT]` / `tabs` / `tab TAB [--close] [--find TEXT]` | Navigation and tabs (`TAB` is a stable id `t1`, `t2` or 1-based index). Pass `--tab TAB` on any command to drive tabs in parallel without switching focus. Closing the last tab is refused. Closing the current tab makes the tab used before it current (for a popup, usually the page that opened it), and the reply's `note` says so. |
| `upload REF FILE...` / `downloads` | Attach local files; save and list files the page downloaded. |
| `eval JS --reason TEXT [--ref REF] [--frame NAME]` | Run JavaScript. `--reason` is required: one line on why no other verb can do this. The receipt keeps the reason and never the script, and a caller approving the command reads it. Off when `config.json` says `"eval": false`. Refuses a credential field as `--ref`; the script itself, like page and `--frame` eval, can still reach any field. |
| `needs-human [--signed-in HOST] [--reason TEXT]` | Focus/flash for human input; returns a durable handoff ID. The same reason and condition while that handoff is open return its ID without refocusing. Its receipt is final with status `needs_human`. |
| `doctor [--live] [--browser msedge\|chrome] [--exe P]` | Preflight rows; `--live` boots a headless browser, checks refs, clicks, stops. Exit 0 even when a row fails. `home_private` warns when other local accounts may read the profile folders: on Windows, a home outside your user profile and `%LOCALAPPDATA%`; on POSIX, a `profiles/<name>` folder with group or other permission bits. |
| `clean [--profile P] [--purge-profile P] [--dry-run]` | Stale sessions/orphans and old download staging files. Evidence stays until explicitly cleared. A purge lists the profile in `profiles_purged` only once its folder is gone; if a program still holds some of its files, `clean` finishes the other profiles and then fails with `profile_in_use` and `details.profiles_purge_failed`. An orphan that will not end is the same error after the rest of the cleaning, with `details.still_running`; `killed_pids` lists only processes that are gone, and a `note` says so when the process list could not be read. |
| `output --id ID [--offset N]` | Page through a stored overflow reply or a large receipt (`r<command id>`). |
| `state [--command ID] [--handoff ID [--resolve]] [--offset N]` | Session state, a receipt or a handoff; `--resolve` only as `commit state`. |
| `journal [--command ID] [--handoff ID] [--offset N] [--sessions] [--clear [--include-unknown]]` | Receipts and handoffs; `--clear` only as `commit journal`. `--sessions` lists every session of the profile that holds receipts or handoffs, with its evidence size. |
| `fill-form --file F.json` | Preflight, then fill/select/check/uncheck many fields; never submits. |
| `batch --file F.json` | Run 1-25 action/wait steps in one daemon call with a single final diff (or `--no-snapshot`); `enter: true` requires a `commit` profile. |
| `table [REF] [--max-cell-chars N] [--offset N] [--find TEXT]` | One rendered table or grid as columns and rows with refs (default 100 inline rows, 250-char cells). |
| `api URL [--method M] [--json-file F] [--servicenow] [--include-headers] [--fields F] [--max-items N]` | Same-origin request with the tab's cookies; methods other than GET/HEAD only as `commit api`. `--servicenow` adds the page's session key (`X-UserToken`). |
| `run sn/add-work-note --number N (--text T \| --text-file F)` | Preview the built-in recipe; `commit run` executes it. |
| `commit VERB ...` | Declare a commit: `click`, `fill`, `type`, `press`, `select`, `check`, `uncheck`, `upload`, `fill-form`, `batch`, `api`, `run`, `journal` or `state`. |

`click`, `fill` and `type` take an exact `--role ROLE [--name NAME]` or `--label LABEL` target instead of a REF (zero
or several matches are refused with candidate refs). `fill`/`type` and `run` read their text from `--text-file F`, and
`eval` its script from `--js-file F`; those files follow the upload path rules below.

Every action verb (`click`, `fill`, `type`, `press`, `select`, `check`, `uncheck`, `hover`, `scroll`, `upload`, `eval`),
`fill-form` and `batch` also takes `--accept-dialog`, `--dialog-text T` (a prompt answer, only with `--accept-dialog`) and
`--discard-changes`; `goto`, `back`, `reload` and `tab` take `--discard-changes`. The caller permission template asks
before any command with either flag runs. Long flags must be spelled out: an abbreviation such as `--accept` is a
usage error, so it cannot slip past those ask rules.

### Persistent bookmarks

```text
agent-browser bookmark add issues https://github.com/issues
agent-browser bookmark add "Weekly report" --tab t2
agent-browser bookmark list
agent-browser bookmark open "Weekly report" --new-tab
agent-browser bookmark remove issues
```

Bookmark names are case-sensitive and shared across sessions of the same `--profile`.
Adding an explicit URL, listing and removing bookmarks work with the browser closed.
Opening restores the saved HTTP(S) address, including its query and fragment. The
list shows the usual redacted URL preview. Saving rejects addresses containing
userinfo or credential values recognized by the URL redactor. Saving a selected tab
requires a daemon started with bookmark support.

Bookmarks survive browser restarts and journal clearing. Purging the profile deletes
its bookmarks.

### Reading a snapshot

```
link "ServiceNow Home" @e3
searchbox "Filter navigator" @e5
iframe "gsft_main" @e12 (children f2e...):
 heading "Incident INC0010023" [level=2]
 button "Update" @f2e3
 textbox "Number" [disabled] @f2e8: INC0010023
 combobox "Priority" @f2e14
 textbox "Work notes" @f2e20
```

Buttons, links, fields, checkboxes, radios, switches, sliders, tabs, menu and tree items, iframes and clickable
(`cursor=pointer`) generic elements keep their ref (rendered as `@e3` and accepted as either `e3` or `@e3`). Headings, dialogs, alerts, status lines, tab lists, tables, list
boxes and menus (with up to 15 options shown per parent, keeping selected/active options plus an omitted marker), and named regions, forms, navigation, main areas and groups are kept as
context without a ref (empty structural containers with no kept descendants are pruned); everything else is dropped. Text, `/url` and paragraph lines appear only with `--find` or
`--full`; `--full` keeps every line and ignores `--find`. `--exclude-chrome` omits `navigation`, `banner`, and `contentinfo` subtrees, and `--viewport` keeps elements intersecting the current viewport. Iframe lines show the frame's name and the
prefix its children use. `snapshot` is returned as a single newline-joined string (1-space indentation, each line capped at 160 chars). A ref stays bound to the same element until its frame navigates; then the tool answers
`stale_ref` and the next `snapshot` renumbers. A scoped `snapshot --ref` also makes refs outside its scope `stale_ref`,
and a ref whose element was removed answers `ref_not_found`. Each frame's navigation count is read before the snapshot is taken, so
a frame that navigates while it is taken makes its refs stale at once: that reply says `refs_valid: false` and
`navigated: true`, and a note asks for a fresh `snapshot`.

Actions that do not navigate return a compact envelope: `target_line`, `value_after` (after `fill`, `type`, `select`,
`check`, `uncheck`, and `press` on a ref), a `changes` diff with `added`, `changed` (same `@ref` with modified text), and `removed` buckets (at most 25 lines per bucket, budgeted within the byte budget; empty buckets omitted; `truncated` when cut), plus `refs_valid`, `new_tab`, `dialogs`, and `downloads` only when non-default. Narrowing a snapshot with `--find` or `--ref` preserves the unfiltered diff baseline so the next action diffs only real DOM changes. When the page navigated (a
popup counts), a dialog was handled, or `--snapshot` was passed, the full snapshot comes back instead. Pass `--no-snapshot` to omit both `snapshot` and `changes`.

## Output contract (for agent authors)

Runtime replies are compact single-line JSON with `contract_version: 2`. Default/empty
envelope fields (`truncated: false`, `refs_valid: true`, `navigated: false`, `sign_in_suspected: false`,
empty `frames`/`dialogs`/`downloads`/`changes`, `snapshot_file` when not truncated, and zero-event
`observed`/`diagnostics`) are omitted so clean replies stay small, and `untrusted` lists only
page-derived keys actually present in the reply. The complete
encoded CLI/socket reply, including escaping/newline, is bounded to 24,000 UTF-8 bytes
(with snapshots defaulting to 8,000 bytes),
except CLI `text`: it returns up to the configured `max_chars` (default `8000`; `0` means unlimited), which can exceed that byte budget.
Overflow is preserved under an
immutable `output_id`; read `output --id ID --offset 0` and follow `next_offset` until
null. The overflow reply still carries the page's `url`, `title` and `untrusted`; every `output` page is
`untrusted: ["chunk"]`, since a stored reply keeps its page text.
Later commands cannot replace that artifact; `last_output.json` remains available.
`effect` and per-command console/page/network/HTTP error counts describe observations,
not business success. Repeat `--expect` for AND checks under one action deadline:
`text:Saved`, `gone:e12`, `url:changed`, `response:POST **/api/items:2xx`.
Checks are installed before the action. Text, URL and response checks follow the target
and its reported popup even with `--tab`. Switching tabs cannot redirect those checks.
Recipes and wait use their own conditions.
Additional checks inspect the resulting state without repeating the action:

| Check | Success condition |
|---|---|
| `value:e5=High` | A non-secret input, textarea or single-value select has the exact, case-sensitive value. |
| `checked:e8` / `unchecked:e8` | A native checkbox or radio has the requested checked state. |
| `count:#results tbody tr=12` | The selector matches exactly 12 elements across the target page's frames. |
| `download:*.csv` | A new matching download from the target page completes; starting it alone does not pass. |
| `persisted:#priority=High` | The value still matches after one explicit reload and a fresh selector lookup. |

Use a simple stable `#id` selector for `persisted`, never a ref. A paired successful
2xx response check or new success message is required before the verification reload, for example:
`agent-browser click e12 --expect "response:POST **/api/items:2xx" --expect "persisted:#priority=High"`.
Reload verification does not submit or replay the original action. Expected values
are omitted from receipts, and credential controls cannot be inspected this way.
For `value:TARGET=VALUE`, TARGET cannot contain `=`; the expected value may contain it.
Download verification uses Chromium's page-scoped completion events; popup downloads
need a separate check on that tab. Filename globs are case-sensitive. It never blocks
on saving a pending download. Persistence verification keeps the pre-reload success
signals and waits for the freshly loaded value under the same deadline.
The verification reload honors `--no-snapshot` and `--max-bytes`. With `--no-snapshot`,
the reload sets `refs_valid: false`. Take a fresh snapshot before acting by ref.
Persistence verification reloads only a main document confirmed to have loaded by
GET or HEAD. A POST document, or an unknown document method, returns
`verification_unavailable` after the original action; inspect its receipt. It never
resubmits a native form merely to verify persistence. A POST followed by a redirect
to a GET document can be verified normally.
`text:` needs a new occurrence: before the action each frame's body text is read, and the check passes when a frame
shows the text (a case-insensitive substring) more times than it did then. Text already on the page does not count,
including after its frame reloads; a frame or tab the action opened counts from zero. When a frame's text cannot be
read beforehand, the command fails with `action_failed` and nothing is done. `wait --text` still passes on text
already shown. `response:` checks match each response on the same page as it arrives, so no amount of other traffic,
from this session or another, can push a match out.
Waits and action checks reject success first observed after their original deadline.
Wait observation/capture errors finish the receipt and remove the pending operation.

Inspect `state --command ID` or `journal --command ID` after a failed check/interruption.
Receipts distinguish completed, failed, unknown and needs_human; until its command finishes a receipt is
`running` or `pending`, and a daemon restart turns those into `unknown`. If a client stops polling,
the daemon expires its pending checks at their deadline. An attempted action becomes `unknown`
and an unexecuted wait becomes `failed`. `executed` means attempted, not
business success. Interrupted writes are never automatically replayed. A `needs_human` receipt
is final: the handoff row (`state --handoff ID`) carries the open human action, and the reply
still says `pending: true, status: needs_human`. A handoff ID that another session owns or
that was cleared is `not_found`. `state` lists open handoffs first, newest first, within half
of its reply budget; `handoffs_omitted` counts the rest, and `state --handoff ID` reads any one.

Journal, masked screenshots, overflow JSON and raw API response files remain until
explicitly cleared, unless `evidence_retention_days` is set (an integer of 1 or more, per profile). With it the
daemon deletes older evidence itself, when it starts and then once a day, for every session of the profile: the
receipts a clear would delete, the files named for them, files that name no remaining receipt, and the folders of
sessions nobody has used since. It keeps what a clear keeps, whatever its age: an unknown receipt that may record a
write, an open handoff, and their files. No command asks anyone for this, so it is the way to stop evidence growing
without adding approvals. `journal --sessions` lists every session that holds receipts or handoffs (`receipts`,
`unknown`, `open_handoffs`, `last`, `bytes`), 40 at most with the rest counted in `sessions_omitted`; a listed ID is
what `--session` takes to read or clear that session's evidence. Session IDs are routing labels, not secrets:
any caller of the profile can already name one. Manual and commit screenshots mask recognized secret inputs, textareas and
contenteditable controls in every frame, including controls that cannot be inspected.
The default quota is 1 GiB/profile (`evidence_max_bytes`, minimum
65536); reaching it blocks new audited mutations/captures while preserving inspection,
explicit clear and handoff resolution (`commit state --handoff ID --resolve` takes no
screenshots). `commit journal --clear` clears this session's evidence only; a bare
`journal --clear` is refused as `guarded`. It finishes the session's pending operations
first (one that ran becomes `unknown`), then deletes completed, failed and needs_human
receipts, unknown receipts of reads (such as those a restart leaves) and resolved handoffs.
It keeps unknown receipts that may record a write (commit verbs, upload, eval, a command
that ran, an interrupted non-read), the screenshots and saved responses named for them,
and open handoffs, and reports `cleared_commands`, `retained_commands`, `cleared_handoffs`
and `retained_handoffs`. `commit journal --clear --include-unknown` deletes those too.
Overflow JSON saved under a random ID names no receipt and is always deleted. A file that
cannot be removed (held open) is counted in `files_not_removed` and removed by a later clear.
Links in an evidence folder are removed, never followed; a linked evidence folder is
`guarded`. The quota is per profile: when it refuses a command, the `journal_full` details
give `evidence_bytes`, `session_bytes`, `other_sessions_bytes`, the shared `journal_bytes`
and `quota`, and other sessions' evidence is beyond this session's clear.
Journal pages return `next_offset`; state returns `command_next_offset`. Pass that
value with `--offset`. A large receipt returns `r` plus its command ID as `output_id`;
use `output --id ID --offset 0` to read the terminal receipt directly from SQLite.
This read creates no evidence files and works at quota. The distinct receipt ID
cannot be confused with an earlier pending-result overflow artifact.
Entered text, JS, bodies and credentials are omitted from SQLite receipt arguments.
Receipts keep an API call's path (never its query string), with credentials in it masked
as in any redacted URL, and a valid recipe name and record number. `ping`, which every `status` sends, writes no receipt.
Commit UI operations capture before/after screenshots. API response artifacts contain
application data and count toward quota; transient request staging files are removed.

Command receipts also include bounded `diagnostics`: redacted console/page errors and
request method, URL path, status, duration and failure information observed during the
command. Query strings, fragments, URL credentials, request/response headers and bodies
are omitted. Events are scoped to the owning session and command; `truncated` and
`dropped` report when the capture limit was reached. Diagnostic messages are untrusted
page data, and the existing `observed` counts remain separate from business success.
Ordinary replies omit `diagnostics` when zero events were captured and dropped; otherwise
they carry only `diagnostics.event_count`, `truncated` and `dropped`.
Inspect `state --command ID` or `journal --command ID` for the retained events (the SQLite
receipt always records the full `diagnostics` summary).
Free-form message redaction uses credential-key and token heuristics; unrelated
application text is still application data.

Add `--trace` to a browser command to retain a sanitized Playwright
trace ZIP linked as `trace_file` in its receipt. It covers the synchronous action,
including an action that subsequently waits for expectations. Only action names and
timings are retained: DOM snapshots, screenshots, source, action parameters and network
bodies are excluded. Use the receipt's redacted diagnostics for request details.
Traces are off by default and use the same quota and explicit journal cleanup as other
evidence. `trace_error` reports capture failures without changing the action's outcome.

Incompatible wire protocols require an explicit shared-profile restart. Implementation
hashes include every package module. A restart may affect other sessions; it never
replays a command. Explicit help/version remain human-readable.
These capabilities use daemon protocol 4 (`contract_version: 2`). An older daemon is refused before a
command is sent so it cannot silently ignore compact snapshot options, `batch`, or `--no-snapshot`.
Preserve each session's work before explicitly restarting a shared profile.

Status/doctor health probes use a short diagnostic deadline. Normal commands validate
the recorded protocol and send one actual request under their own deadline, without
preliminary health requests or automatic action retries. Reusing a running profile
with start gives its health response the requested start deadline.

If a new daemon owns the profile when `stop` reaches orphan cleanup, `stop`
returns `profile_in_use` with `details.cleanup_skipped`. Use `status` to see
which daemon currently owns the profile.

`clean --purge-profile P` refuses with `profile_in_use` if a start is claiming
that profile. If purge is already deleting it, `start` waits within its command
timeout or returns `profile_in_use`. A later start can create a fresh profile.
The empty coordination files in `AGENT_BROWSER_HOME/profile-locks/` stay on
disk across purges. During an upgrade, let any `start` or `clean` command
from the older CLI finish before starting or purging that profile with the new
CLI. An older daemon already holding its session lock is protected.

- **Success**: JSON on stdout, exit `0`. Every reply that carries page-derived keys (`state`, `ping` and `journal`
  included) lists them in `untrusted`; hints never contain page text.
  Metadata keys come before `snapshot`, so a truncated read still carries `url`, `title`, `truncated`, `note`.
- **Failure**: `{"error": {"class", "http_status": null, "message", "hint", "details"?, "untrusted"?, "note"?}}` on stderr, stdout empty.
  `error.untrusted` names `message` when it is Playwright's text (an `eval` error can carry the page's own exception
  message) and `details` when it holds page text (`ambiguous` candidates, `select` options, dialogs, a call log);
  receipt pointers and byte counts alone are not marked. The overflow stub keeps it for the stored details.
  Never a traceback: an unexpected internal error is class `daemon` with `details.exception` naming its type,
  and an unclassified local file error is `io`; neither echoes the exception text.
- A reply that cannot be stored (oversized while the profile quota is full or the disk refuses it) fails with
  `journal_full` or `output_storage`. A reply that cannot be written to stdout fails with `io`. Both keep
  `details.command_id`, `details.executed` and `details.receipt` (`state --command ID`, or `journal` without an ID).
  When an error cannot be stored, its exit code stays the original error's.
- Exit `2` = fix the call: `usage`, `validation`, `ref_not_found`, `stale_ref`, `not_found`,
  `ambiguous`, `action_timeout`, `action_failed`, `guarded`, `dialog`, `unsaved_changes`.
- Exit `1` = fix the environment or start the browser: every class not named under exit 2, 124 or 130, namely
  `config`, `playwright_missing`, `browser_not_found`,
  `edge_policy`, `browser_launch`, `profile_in_use`, `not_running`, `browser_closed`, `daemon`, `daemon_unresponsive`,
  `protocol_mismatch`, `io`, `output_storage`, `journal_full`, `journal_unavailable`, the API's `unsupported_browser_auth`,
  `response_too_large` and `unavailable` (transport failure), the recipe's `persistence_unverified`, an action's
  `verification_unavailable` (the active tab kept changing), and
  `busy` (another session's command held the browser past this request's queue deadline; it was not run, repeat it).
  An exit-1 class raised after the command ran (`unavailable`, `persistence_unverified`) needs the receipt checked
  before any retry.
- Exit `124` = `timeout`. An interactive action that exhausts its budget during preflight records
  `executed: false`. If the action was attempted and verification timed out, the receipt records
  `executed: true`. Inspect its receipt (`details.receipt`, or `state`)
  before repeating it; only a timed-out wait is safe to run again. When the client stops waiting for the daemon,
  the message says the command may have run and the hint names `state`; a navigation timeout's hint asks for a
  snapshot first, because the page may still finish loading. Exit `130` = `interrupted` (same caution).
- Every `hint` is a literal next command rendered with the profile in use (`default` when the given name is not
  a valid profile name).

## Configuration

Unconfigured profiles retain full `commit` access and eval enabled. Per-profile
overrides live under `profiles` in config, for example
`{"profiles":{"snow-read":{"permission":"read","eval":false}}}`.
`read` permits observation/navigation, `act` adds ordinary interaction, and `commit`
adds declared submissions, write APIs, mutating recipes and arbitrary eval.
Observation also covers `goto`, `back`, `reload`, `screenshot`, `wait`, single-page `table`, `check URL`, `api` GET/HEAD and `run`
previews. `fill`/`type --enter` needs a `commit` profile but not the `commit` verb, and `press Enter` or a click
on a Submit button needs only `act`: ordinary interaction can submit a form, and no caller ask rule covers it.
`uploads: false` blocks file uploads and file-backed API bodies. `upload_roots` adds
folders that file inputs and `--path` targets may use, on top of the caller's current
folder and the session's `downloads`/`shots`; it never restricts them. To forbid file
transfer entirely, set `uploads: false`. Both capabilities remain enabled by default.
Generic UI actions can autosave. Approval-sensitive workflows must disable eval
and use declared commits under caller approval rules. These are cooperative
controls; writable config/session files cannot sandbox a hostile local process.

`hosts` gives one site its own level inside a profile:
`{"permission":"read","hosts":{"dev12345.service-now.com":{"permission":"act","eval":false}}}` lets an agent look
everywhere and act only on that instance. A rule may set `permission`, `eval` and `uploads`, and may raise or lower
them. Its key is a bare host name (no scheme, port, path or wildcard; anything else is a `config` error) that also
covers the host's subdomains. The most specific matching name wins, and a host with no rule keeps the profile's
policy. An IP address matches only itself, never a longer address that ends in it (the same holds in
`allowed_hosts`). The rule is chosen by the host the browser reports for the command's top-level page, `--tab` included, so
content in a cross-site iframe is governed by the page that embeds it. A `blob:` page is judged by the host inside
its address, and a blank page that a site opened by the host of the page that opened it. A page whose host cannot
be told (a blank page with no opener, a `data:` page) gets the tightest level any rule or the profile gives, so it
is never a way around a rule that lowers a host. The page is judged when the command is accepted and again just
before an action runs; a page that redirects itself in the instant after that second check can still receive the
action. Session verbs (`state`, `journal`, `output`,
`needs-human`, `stop`) are not page actions and ignore host rules. A refusal caused by a rule says so, and `state`
lists `host_rules` and, when one applies to the current tab, the `page_policy` in force. A profile's `hosts`
replaces the top-level `hosts` whole. When a workflow needs a human decision before a write, this is the setting to
reach for: give that site `read` or `act`, instead of relying on callers to declare their commits.

Real environment variables, read lazily; no `.env` loading (the tool must run bare).

| Variable | Meaning |
|---|---|
| `AGENT_BROWSER_HOME` | State root (default `%LOCALAPPDATA%\agent-browser`, POSIX `~/.agent-browser`); a relative value is taken from the current folder. Keep it short: profile paths over 180 chars are refused. Keep it inside your user profile too, such as `%LOCALAPPDATA%\ab`: `session.json` there holds the daemon token, and on Windows a custom home is protected only by that folder's permissions (`doctor` warns: `home_private`). |
| `AGENT_BROWSER_PROFILE` | Default `--profile`. Without either, always `default`. |
| `AGENT_BROWSER_BROWSER` / `AGENT_BROWSER_EXE` | `msedge` (default) or `chrome`; an explicit executable. |
| `AGENT_BROWSER_HEADLESS` | `true` = no window (tests). A human cannot sign in headless. |
| `AGENT_BROWSER_TIMEOUT_SECONDS` | Default action timeout (15). |
| `AGENT_BROWSER_MAX_BYTES` / `AGENT_BROWSER_MAX_CHARS` | Snapshot byte budget (8000, at least 500); `text` character cap on launch/per-call (default 8000; 0 = unlimited). |
| `AGENT_BROWSER_AUTOSTART` | `false` stops `goto` and `check URL` from starting a browser on their own (they start one only when none runs or the last one died, and never for a call that fails its argument checks, such as a bad `--timeout`). |
| `AGENT_BROWSER_LAUNCHER` | `popen` (default) or `wmi`: how the daemon is detached from the shell. `start` and `status` report `popen-breakaway` when the daemon left the shell's Job. Any other value, and `wmi` outside Windows, uses `popen`. |
| `AGENT_BROWSER_IDLE_SECONDS` | Daemon stops after this much inactivity (default 0 = never). Any request counts, `poll`, `wait` and `state` included; an open handoff nobody polls does not. |
| `AGENT_BROWSER_LIVE` | `1` enables the live pytest suite. |
| `AGENT_BROWSER_LIVE_ARTIFACTS` | Where a failed live test keeps its profile's capped `daemon.log` tail and last outputs before teardown deletes the temp home (default `%TEMP%\agent-browser-live-artifacts`). CI uploads it as `live-test-logs`. |

`%LOCALAPPDATA%\agent-browser\config.json` is a human-written policy file the tool never creates:
`{"eval": false, "allowed_hosts": ["dev12345.service-now.com"], "upload_roots": ["C:/exports"]}`. With
`allowed_hosts`, `goto` refuses other hosts (an entry is a bare host name and also admits its subdomains; scheme, port
and path are ignored, so an entry written with a scheme or port matches nothing) and a page that wanders off the list gets `off_allowlist: true` with only
`back`, `goto`, `snapshot`, `text`, `tabs`, `tab`, and `stop` (plus `state`, `journal`, `output` and `needs-human`)
allowed until it is back. `wait` is refused there too: during a sign-in on an identity provider outside the list, run
`needs-human --signed-in <app host>` and poll it with `state --handoff ID`. The daemon reads `config.json`
when it starts, so after editing it run `stop` then `start`. `eval` must be a JSON boolean; anything else is a
`config` error rather than a silent default. The keys are `eval`, `allowed_hosts`, `upload_roots`, `permission`,
`uploads`, `evidence_max_bytes`, `evidence_retention_days`, `max_chars`, `hosts` and `profiles`; a profile object
under `profiles` takes the same keys except `profiles`. Any other key, at either level and in any profile, is a `config` error that names it, so a
misspelled restriction (`allow_hosts`, `permision`) cannot leave the permissive default in force. An absent `allowed_hosts` leaves hosts
unrestricted; a present list must contain at least one nonblank host. An empty
effective list is a configuration error.

## Session model

```
%LOCALAPPDATA%\agent-browser\profiles\<name>\
  user-data\        the Chromium profile: cookies, local storage, sign-ins (never your daily Edge profile)
  session.json      pid, port, token, browser, heartbeat, busy (request in flight: cmd, since, until), code hash (written by the
                    daemon; the `start` that launched it adds `launcher`). A heartbeat that cannot be written (the file
                    held open by another program, a full disk) is logged and tried again 30 s later; it never stops
                    the daemon
  session.lock      held by the daemon for its lifetime; the OS releases it on death (liveness truth)
  launch.json       the settings and token the client hands the daemon; the daemon deletes it once it holds the lock
  daemon.log        command/status/timing diagnostics and truncated launch/shutdown error text, one sanitised,
                    URL-redacted line per entry; no command arguments, page content or request values. An unexpected
                    command error adds the file, line and function it was raised at, never its text. Past 4 MiB
                    it is trimmed to its last megabyte when the next daemon starts
  journal.sqlite3   redacted receipts, evidence references and durable human handoffs
  bookmarks.json    named page addresses shared by this profile's sessions
  last_snapshot.txt the manual session's last filtered snapshot; with several tabs, also last_snapshot_<tab>.txt
                    per tab (`snapshot_file` names the one written)
  downloads\  shots\  outputs\
  sessions\<hash>\   other sessions' snapshots, downloads, screenshots and outputs
```

One daemon, one browser window, one loopback port per profile. `start` is idempotent; a stale session (daemon died)
is cleaned and relaunched on the same profile folder, so the sign-in survives. Of two `start`s racing on one profile,
one launches the daemon and the other reports it as `already_running`. Two profiles run side by side with
separate cookies; that is opt-in through `--profile`. Selection is explicit profile,
environment default, then `default`; there is no attachment to whichever profile runs.
The `_doctor` profile is reserved for internal diagnostics and cannot be selected by callers; only `clean --profile
_doctor` reaches it, to remove a diagnostics browser `doctor --live` left behind. `_live` is the live test suite's
profile (`TEST_PROFILES`): it stays selectable and has no extra privilege, but do not use it for real work.

Session identity is explicit `--session`, CODEX_THREAD_ID, CLAUDE_CODE_SESSION_ID,
then stable `manual`. Tabs, refs, receipts, outputs and downloads belong to that ID;
popups inherit their opener. Cookies/storage remain shared. IDs route work
cooperatively and do not authenticate callers. Normal stop releases one session;
select another ID explicitly to stop it. All/force stops affect the shared profile.

If a session's current tab changes without the session choosing it (the tab closed, or a page opened a new tab
between commands), the next command that would use the current tab without `--tab` answers `stale_ref` and nothing
runs; `details` holds `previous_tab`, `current_tab` and `previous_tab_open`. Refs are numbered per tab, so an old ref
would otherwise name an element of the new tab. A plain `snapshot` (its `note` names the change), `tab TAB` or
`goto URL --new-tab` clears it; `tabs`, `downloads`, `check URL`, control verbs and commands with `--tab` still run
without clearing it. The session has seen its current tab once a reply without `--tab` carries that tab's `tab_id`: a
click whose reply shows the popup it opened is fine, but a popup opened during `fill-form`, whose reply shows the
form's tab, is not seen yet. A reply that shows a new current tab because the tab the session last saw closed (after
`tab TAB --close`, or a popup that closed itself during a click) says so in its `note`: use that reply's refs, since a
ref kept from the closed tab can name an element of the new one. When the closed tab was the session's last, the next
command opens a new blank tab for the session, and the same refusal applies there.

The daemon runs one request at a time; `wait` is polled, so it does not hold the
browser. A request may wait up to 30 s behind other sessions' commands and then keeps
its full timeout. One picked up later is refused as `busy`, unrun; one whose caller
disconnected while queued is skipped. A request that has started runs to completion
even if its caller then gives up. While a command other than `ping`/`poll` runs,
`status` reports `running: true` with `busy` (`cmd`, `since`, `until`) instead of
`unresponsive`, up to that command's `until`. Both protections need a daemon started
from this version; an older one shows `stale_code: true` until the profile restarts.

Dialogs are answered synchronously by the daemon: `alert` is accepted; `confirm`/`prompt` during a command are
accepted only with `--accept-dialog`. Otherwise an action or `eval` fails with `dialog` after it ran
(`details.executed`, `details.dialogs`). `beforeunload` during a command keeps the page and fails with
`unsaved_changes` unless `--discard-changes`. A per-session `stop` answers the `beforeunload` of each of its tabs the
same way: tabs with edits stay open, the session is kept, and `details.tabs` lists them. A dialog no error reported (one
raised during a read, or by a page timer between commands) appears in `dialogs` on the next command other than
`ping`, `poll`, `state`, `journal`, `output`, `needs-human`, `stop` and `api`, with a note when it was dismissed; that command
still succeeds. Between commands a `beforeunload` raised by a human navigation is accepted on a tab of the session that
sent the last command. A dialog on any other session's tab, or during a command on one of the caller's other tabs, takes
the background route: `alert` is accepted, everything else (`beforeunload` included) is dismissed, and that session's
`state` lists it under `background_dialogs`.

## Security posture

- Playwright talks to the browser over a pipe. No DevTools TCP port is opened on the signed-in profile.
- The daemon listens on `127.0.0.1` only, behind a per-session token stored in `session.json` under
  `AGENT_BROWSER_HOME` (by default inside your user profile). On POSIX that file is owner-only. On Windows it has its
  folder's permissions, so a custom home outside your user profile and `%LOCALAPPDATA%`, such as `C:\ab`, may let
  other local accounts read the token; `doctor` warns (`home_private`), and the tool does not change ACLs itself.
  A wrong token (including a non-string one) is logged and dropped without a reply, and a request line must arrive in full
  within 5 s, however it is chunked, and within a 2 MiB input budget.
- The tool never types into password, one-time-code, or credential-looking fields, and no flag overrides that. It
  checks where input lands: the label's control for `fill`, and the focused element for key presses (a target that
  cannot take focus leaves keys on the previous field). Open shadow roots are inspected. A field it cannot inspect
  counts as one (`action_failed`; retry after a fresh `snapshot`), and so does focus inside a custom element's
  closed shadow root; a closed root on a plain element, or on a host with its own `tabindex`, is not detected.
  The check runs just before the action, so a page that moves focus or changes a field's type during a `type` can
  still redirect keys. `eval` is arbitrary page JavaScript: `--ref` refuses a credential field as `el`, but the
  script itself, like page and `--frame` eval, can read or set any field, so approval-sensitive profiles set
  `"eval": false`. The human types in the window and the agent waits with `wait --signed-in`, or, on a sign-in
  page outside `allowed_hosts`, polls a `needs-human --signed-in` handoff with `state --handoff ID`.
- `check URL` loads only loopback. Its temporary page's requests to any other host, redirect hops included, are
  blocked by a page route plus the page's own DevTools Fetch domain (Playwright lets redirects pass page routes).
  Not covered: a popup's traffic until it is closed, a worker's WebSockets, service workers (one the page registers
  stays in the profile for that loopback origin) and redirect hops inside a cross-site iframe.
- Playwright's snapshot prints what a field holds, so every input line with a value is checked like a `fill`
  target first. The value and contents of a credential-looking field show as `***`, and so do those of a field
  that cannot be inspected, a field with no ref, every field past the per-snapshot budget (200 checks, 500 ms
  each, 2 s in all), and anything under a line the parser cannot read. A masked value is also removed from the
  names of the rows, cells, buttons and links around it, which repeat a field's value in their accessible name; if
  a page makes that work too large, the remaining names around masked fields show `***`. A confirmed credential
  input's own value of three or more characters is removed from every line, including a label elsewhere that
  embeds the field (the first 64 such values in a snapshot). A page can therefore hide its own label text by
  putting the same text in a credential-looking input. A field masked only because it could not be checked, and a
  contenteditable field, are scrubbed from the lines around them, not across the page. This holds for `snapshot`
  and its `--full`, `--find` and `--ref` forms, `last_snapshot*.txt`, an action's `changes` and `target_line`,
  ambiguity candidates, and overflow output; `--find` never matches a masked value or a redacted link. Each check
  costs about 5-15 ms per snapshot, so on a form with more than about a hundred filled fields, some ordinary
  values can show as `***`.
- Inputs are found by the textbox, searchbox, combobox, spinbutton and slider roles. For an input the page gives
  another role, lines with that role and the input's exact text are checked one at a time until the input is found
  (at most 20 per snapshot; past that they show `***`). That check runs in the page's own JavaScript, so the page,
  which can read the field anyway, can also hide it from the check; a frame that cannot be read, or a value that
  changes between the snapshot and the check, falls back to the standard roles alone. A contenteditable field is
  checked only when it has the textbox role. A `last_snapshot*.txt` written by an older version keeps its content
  until the next snapshot rewrites it or `commit journal --clear` removes it.
- `goto` opens only `http`/`https` (and `about:blank`); `edge://`, `file:`, `javascript:` are refused. So is an
  address that does not name its host plainly (`guarded`): the part before the path may hold only letters, digits,
  dots, hyphens and underscores (or a bracketed IPv6 address), an optional port and optional userinfo. A backslash
  there is read by browsers as a slash, which ends the host early; a percent escape, a space or a non-ASCII
  lookalike is decoded or folded by the browser before it decides. Each can make the host a browser opens differ
  from the one `allowed_hosts` was checked against, so none is interpreted. Write an international name in its
  `xn--` form.
- Uploads, file-backed inputs (`--text-file`, `--js-file`, `--json-file`, `fill-form --file`) and `--path` targets
  must sit under the caller's current folder, this session's `downloads`/`shots`, or `upload_roots`. The daemon
  checks them against the caller's folder, never its own. Apart from this session's `downloads`/`shots`, the state
  folder (`profiles\` with `session.json`, `launch.json`, `user-data\` and saved `outputs\`, plus `config.json`) is
  refused, even when the current folder or an upload root contains it. Also refused: UNC and device (`\\?\`) paths,
  alternate data streams, files not on a fixed local drive (network and removable drives), key files, dot-named
  files and folders at or below the allowed folder, and dot-folders directly under your home except `.claude` and
  the agent-browser home (so `~/.ssh`, `~/.aws` and `~/.config` stay out). A dot-folder above your working folder,
  such as the `.claude\worktrees\` of a Claude Code worktree, is fine. These are best-effort guards, not a sandbox:
  a hard link, or a file swapped after the check, is not detected.
- Page-derived strings are sanitized (control, bidi, zero-width, Unicode tag and other invisible formatting
  characters stripped, lines capped) and only ever appear under keys named in `untrusted` (or `error.untrusted`); hints are static
  templates. `text` keeps line breaks (U+2028 and U+2029 become newlines). Every string in an `eval` value and an
  inline `api` body has the same characters stripped; `eval` values are never masked, `api` bodies are (see the API
  paragraph). Snapshot names, values and frame labels
  render on one line. URLs are redacted in output and logs: the fragment and `user:pass@` are dropped; credential
  query and `;` path-parameter values are masked (`code`, `state`, `sig`, `SAMLResponse`, and names ending in
  `token`, `secret`, `password`, `session`, `signature`, `api_key`, ... such as `accessToken` or `jsessionid`);
  JWT-shaped values and path segments are masked; a token-shaped segment (16+ characters with a digit or capital)
  after a route word such as `reset-password`, `verify`, `invite` or `unsubscribe` is masked; a URL inside a query
  value is redacted the same way. Identifiers keep their values (`sys_id`, `status_code`, `country_code`, record
  ids in paths). That includes `/url` link targets in `snapshot --full` and `--find`, and URLs inside error
  messages, the Playwright call log in `details.log`, and daemon log tails. A same-page `#anchor` shows as `#`, a
  URL is cut at 500 characters, and a URL whose host cannot be parsed shows as `***`. Visible page text, including
  a URL printed as link text, is not rewritten. Snapshot lines are split only at real line breaks, so a name or
  link that holds U+2028 or U+0085 cannot pose as an extra line with its own ref.
- Environment variables, profile policy, caller allowlists and the socket credential
  are cooperative controls. A hostile local process can rewrite config or call the
  socket directly. Only the `commit` verb declares a commit: the daemon drops a `_commit`
  field a caller sends itself. Eval remains enabled by default; approval-sensitive workflows
  disable it and use declared commits under caller authorization rules. Ordinary UI
  actions can still autosave or submit; these controls do not prove a submission gate.

## Host matrix (detachment)

The daemon must outlive the shell that started it. Measured with a probe that spawns detached children and checks
them from the next Bash tool call.

| Host | Shell python in a Job? | Limit flags | Plain detached child | `wmi` launcher |
|---|---|---|---|---|
| Claude Code Bash tool, Windows 11, 2026-09-01 | yes | `0x0` (no kill-on-close) | survives, stays in the same Job | survives, lands in WmiPrvSE's Job (`0x1800`) |
| Claude Desktop / VS Code extension | not yet measured | | | |

`doctor` prints the `job_object` row for the shell you run it from. It warns only for a Job that kills children on
close and also forbids breakaway (no `BREAKAWAY_OK` or `SILENT_BREAKAWAY_OK`), since the daemon otherwise leaves the
Job; on that warning, set `AGENT_BROWSER_LAUNCHER=wmi`.

## Validate (offline, no browser)

```powershell
cd agent-browser
python -m pip install -e ".[dev]"   # pytest
python -m pytest                    # every module against fakes: CLI, daemon, runtime, actions, API, policy, snapshots, skill
```

## Live smoke test

Source, CI, installation, local fixture evidence and real instance qualification are
separate. The live suite uses loopback fixtures only. Real ServiceNow writes require
a separately authorized test record; the manual record-edit step below is conditional
on that authorization.

```powershell
$env:AGENT_BROWSER_LIVE = "1"; python -m pytest -m live     # real headless Edge against tests/fixtures (~4 min)
agent-browser doctor --live                                  # boots a headless browser, checks refs, clicks, stops
```

Then, by hand, from a Claude Code session:

1. Bash call 1: `agent-browser start --profile smoke`; Bash call 2: `agent-browser status --profile smoke` must say
   `running: true`.
2. `agent-browser goto https://<your instance>.service-now.com/` and sign in in the window; then
   `agent-browser wait --signed-in <your instance>.service-now.com`.
3. Open a record, fill a work note inside `gsft_main`, click Update, `screenshot`, `stop`, `start`: still signed in.

## How it's built

Small modules behind a thin entry point; every OS edge is a module-level seam the offline tests replace (`_spawn_daemon`,
`_try_lock`, `_pid_alive`, `_kill_tree`, `_processes_using`, `_registry_value`, `_playwright_factory`).

| Section | Role |
|---|---|
| Constants | Timeouts, byte budgets, role sets for the snapshot filter, secret-field and sign-in heuristics, error classes, the static hint table. |
| Config helpers | `_tag()` rides `error_class`/`hint`/`details` on builtin exceptions; lazy env reads; `ProfilePaths`; the human-written `config.json`. |
| Text hygiene | `strip_invisible`, `sanitize_text` (`single_line`), `redact_url` (with `redact_path`), `redact_text` for URLs in free text, `redact_href` (with `yaml_unquote`), `safe_name`. |
| Browser discovery | For `doctor`'s `browser_found` row: `find_browser` (explicit > env > PATH > known folders > App Paths), version from the install folder, Edge and Chrome policy decoding. A launch without `--exe`/`AGENT_BROWSER_EXE` does not use it: Playwright opens the installed `msedge` or `chrome` channel, so the path `doctor` shows (an Edge Beta, say) can differ from the browser that runs. |
| Process seams | detached spawn with the breakaway retry and the WMI fallback, lock files, Job Object facts. The process table is read from the kernel and matched by full profile path (the CIM query only when that read fails); an unreadable table is `None`, never an empty list. `_kill_tree` opens every process it finds in a tree by handle before it ends any of them, then looks again for ones started meanwhile; it takes a process as a child only when the process's own handle names the parent and it is not older than the parent, never ends the caller or a process the caller runs under, and keeps `taskkill` as the fallback. The kernel route needs no WMI, which fails in bursts ("Call cancelled") on a busy machine. |
| Session store | atomic `session.json`, lock liveness, explicit profile/session selection and protocol compatibility. |
| Client protocol | one JSON line over a loopback socket; remote errors re-raised through `_tag()` so `main()` maps exit codes the same way for local and remote failures. |
| Snapshot pure layer | `parse_ai_snapshot`, `frame_prefixes`, `filter_snapshot`, `budget_lines`, `diff_lines`: pure functions over Playwright's ai-mode text, tested against captured real output. |
| Daemon | `Daemon` owns one persistent context; context-level dialog and page listeners, per-page download, navigation and error listeners; per-frame navigation counters, read before each snapshot, that turn a ref from a navigated frame into `stale_ref`; heal-once re-snapshot when a scoped snapshot reset Playwright's ref map; settle across frames. `OperatingMixin.dispatch` (`runtime.py`) runs first for every request: it routes it to the caller's session, resolves `commit` and `poll`, keeps receipts and expectations, refuses a command bound to a current tab the session has not seen since it changed, and runs `wait` as a cooperative poll; the rest reach an `h_<verb>` handler (`reach.py` wraps `click` and owns `screenshot`). |
| Client verbs | `start`, session-scoped `stop`, `status`, `clean`, `doctor`, and human handoff. |
| CLI | argparse with a shared parent parser, MSYS argument de-mangling, UTF-8 stdout on pipes, `_emit_error`, exit mapping. |

Why a daemon and not a fresh Playwright connection per command: Playwright numbers refs inside the injected script of
one connection, so a new connection renumbers the page and the model's `e7` can silently become a different element
after any DOM change. One long-lived connection keeps a ref bound to its element until its frame navigates, keeps
dialog and download listeners live between commands, and avoids an unauthenticated DevTools port on a signed-in profile.

Verified against Playwright 1.61 on this machine. CI installs the newest release `playwright>=1.61,<1.66` allows;
1.61, 1.64 and 1.65 are in `TESTED_PLAYWRIGHT`. The range ends at the newest tested line, because the snapshot text,
the `aria-ref` engine and the error messages read here are not a versioned Playwright interface: raise the bound
only after the live suite passes on the newer line. A line outside the list that is installed anyway gets a `doctor`
warning. Observed behaviour: `aria_snapshot(mode="ai")` puts refs on every visible node that
receives pointer events (headings and generic divs included, hence the role-based filter); refs inside a frame carry
`f<N>` prefixes and resolve through `page.locator("aria-ref=f1e4")` (newer versions can prefix main-frame refs too, so
each prefix is resolved through its element's owner frame); a scoped snapshot empties the ref map and a full
one refills it with the same numbers; a frame navigation reuses numbers (hence the counters); a page reload raises
"Invalid frame in aria-ref selector"; `select_option` blocks on a bad label (hence options are read first);
`press_sequentially` appends (hence `type` clears first); a context-level dialog listener catches timer dialogs.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `not_running` on every command | No daemon for that profile. `agent-browser start --profile <p>`; `goto` starts one by itself unless `AGENT_BROWSER_AUTOSTART=false`. |
| `protocol_mismatch` | Explicitly restart the shared profile after preserving every session's work. |
| `stale_ref` / `ref_not_found` / `refs_valid: false` | The page or its frame navigated, also while the snapshot was taken, or a scoped snapshot was taken. `agent-browser snapshot` and pick again. A `stale_ref` with `details.current_tab` means the current tab changed without this session choosing it (see Session model): nothing ran, and the snapshot shows the tab that is current now. |
| `action_failed` "Could not read the page text before the action…" | A `text:` check needs each frame's text before the action, and a frame was navigating or detached; nothing was done. Take a fresh `snapshot` and repeat, or expect `response:`, `gone:` or `url:changed` instead. |
| `guarded` on `fill` / `type` / `press` | The field, or the focused field the keys would land in, looks like a password or code field. The human types it in the window; then `wait --signed-in <host>`, or on a sign-in page outside `allowed_hosts`, `needs-human --signed-in <host>` and `state --handoff ID`. |
| `guarded` from `check URL` | The page, or one of its redirects, went to a host outside loopback and was blocked; `details.blocked_external` names it. |
| `action_failed` "Could not confirm the field…" | The credential check could not inspect the field (page navigating, frame detached, focus inside a custom element's closed shadow root). Take a fresh `snapshot` and retry; give `press` a ref if a press without one keeps failing. |
| `unsaved_changes` | The page has edits and they were kept. Click its Save/Update button, or re-run with `--discard-changes` once the user agreed to lose them. A refused `stop` lists the kept tabs in `details.tabs` and closed the rest. |
| `config` from `start` naming a policy key (`permission`, `profiles`, `evidence_max_bytes`, ...) | `config.json` has a malformed profile policy or a key the tool does not know (a typo). `start` checks it before launching a browser; fix the named key and start again. |
| `Profile path is too long` (class `config`) | Set `AGENT_BROWSER_HOME` to a short path inside your user profile, such as `%LOCALAPPDATA%\ab`. |
| `browser_launch` with a log tail | Read `daemon.log`; `agent-browser doctor` decodes Edge and Chrome policies (`DeveloperToolsAvailability=2`, `ForceEphemeralProfiles`). Try `--browser chrome`. |
| `profile_in_use` | A stray browser holds the profile folder. `agent-browser clean --profile <p>`. From `stop` or `clean` with `details.still_running`: those processes are still running; wait a few seconds and run the command again (the session record is kept, so it looks again), then end the listed pids in Task Manager. From `clean --purge-profile`: a program (a browser, an editor, a virus scan) still holds files of the profile named in `details.profiles_purge_failed`; close it and run the purge again. |
| `doctor` shows `home_private` as `warn` | Windows: move `AGENT_BROWSER_HOME` inside your user profile (`%LOCALAPPDATA%\ab`) or make sure only your account can read that folder. POSIX: `chmod 700` each listed profile folder. |
| The window is not visible | Check the taskbar; use `agent-browser needs-human` for an authorized human handoff. |
| Output looks cut off | The Bash tool caps output at 30,000 chars; replies stay under 24 KB except CLI `text`, whose `--max-chars` controls its size (default 8,000). Truncated snapshots are written to `last_snapshot.txt` (`snapshot_file`). |
| Git Bash turned `/incident.do` into `C:/Program Files/Git/incident.do` | The tool de-mangles arguments when `MSYSTEM` is set and says so in `note` on success or `error.note` on failure (at most 300 characters per argument); prefer host names and never start an argument with `/`. |
| A Bash call was denied by the shell guard | The user's PreToolUse guard denies statements starting with `echo`, `cat`, `type`, `set` when the command mentions a secret word. One `agent-browser` command per call, nothing before it. |
| `stale_code: true` in `status` | Package implementation changed; explicitly stop/restart the shared profile. |
| `doctor` warns on `job_object` | Your shell's Job kills children on close and forbids breakaway. `AGENT_BROWSER_LAUNCHER=wmi`. |
| pip hits `pkgs.dev.azure.com` | Prefix with `$env:PIP_INDEX_URL = "https://pypi.org/simple"; $env:PIP_EXTRA_INDEX_URL = ""`. |

## Follow-ups

- Measure the host matrix for Claude Desktop and the VS Code extension, and after the host quits.
- An interactive console stream beyond the command-scoped receipt diagnostics.
- A Windows named pipe with an owner-only DACL instead of the token-gated loopback socket.
- An owner-only ACL (`icacls`) on a custom Windows home, after a live check; today `doctor` only warns (`home_private`).
- Cross-origin (OOPIF) iframe prefix stability across snapshots is not asserted by the live suite yet.

"""Regression tests for contract v2 token reduction, snapshot compactness, batching, and payload bounds."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_browser_core import (
    api as core_api,
    cli as core_cli,
    common as core_common,
    daemon as core_daemon,
    session as core_session,
    snapshots as core_snapshots,
    tables as core_tables,
)
from conftest import FakeElement, FakeLocator, FakePage, FakePlaywrightError


# ---------------------------------------------------------------------------
# Phase 2: Diff baseline preservation, envelope bloat removal, tighter defaults


def test_tighter_defaults_and_versions() -> None:
    assert core_common.CONTRACT_VERSION == 2
    assert core_common.PROTOCOL_VERSION == 4
    assert core_common.DEFAULT_MAX_BYTES == 8000
    assert core_common.DEFAULT_TEXT_CHARS == 8000
    assert core_common.LINE_CHAR_CAP == 160
    assert core_common.CHANGES_CAP == 25


def test_narrowed_find_snapshot_preserves_unfiltered_diff_baseline(make_daemon, outer_text: str) -> None:
    daemon, _ctx, page = make_daemon(snapshot_text=outer_text)
    daemon.dispatch("goto", {"url": "http://x/outer.html"}, 5.0)
    # Narrow the snapshot with --find: only "Save" + ancestors are shown to the caller.
    narrowed = daemon.dispatch("snapshot", {"find": "Save"}, 5.0)
    assert "Outer button" not in narrowed["snapshot"]
    assert 'button "Save" @f1e4' in narrowed["snapshot"]
    # Clicking without any DOM change must NOT dump the rest of the page into changes.added.
    clicked = daemon.dispatch("click", {"target": "f1e4"}, 5.0)
    assert "changes" not in clicked
    # A real DOM change after --find reports ONLY the actual delta.
    daemon.dispatch("snapshot", {"find": "Save"}, 5.0)
    page.elements["f1e4"].click_side_effect = lambda: setattr(
        page, "snapshot_text", outer_text.replace('button "Save" [ref=f1e4]', 'button "Saved!" [ref=f1e4]')
    )
    changed = daemon.dispatch("click", {"target": "f1e4"}, 5.0)
    assert changed["changes"] == {"changed": [' button "Saved!" @f1e4']}


def test_scoped_ref_snapshot_preserves_unfiltered_diff_baseline_until_nav(make_daemon, outer_text: str, monkeypatch) -> None:
    daemon, _ctx, page = make_daemon(snapshot_text=outer_text)
    daemon.dispatch("goto", {"url": "http://x/outer.html"}, 5.0)
    scoped_raw = '- iframe [ref=e5]:\n  - button "Save" [ref=f1e4]\n'
    monkeypatch.setattr(FakeLocator, "aria_snapshot", lambda loc, mode="ai": scoped_raw, raising=False)
    scoped = daemon.dispatch("snapshot", {"ref": "e5"}, 5.0)
    assert "Outer button" not in scoped["snapshot"]
    clicked = daemon.dispatch("click", {"target": "f1e4"}, 5.0)
    assert "changes" not in clicked


def test_clean_envelopes_omit_default_empty_keys_and_emit_only_present_untrusted(make_daemon) -> None:
    snap_raw = '- generic [ref=e1]:\n  - heading "Hi" [level=1] [ref=e2]\n  - button "Go" [ref=e3]\n'
    daemon, _ctx, page = make_daemon(snapshot_text=snap_raw)
    snap = daemon.dispatch("snapshot", {}, 5.0)
    assert snap["contract_version"] == 2
    for absent in ("frames", "truncated", "snapshot_file", "sign_in_suspected", "navigated",
                   "refs_valid", "dialogs", "downloads", "observed", "diagnostics"):
        assert absent not in snap, f"{absent} should be omitted on clean snapshot"
    assert set(snap["untrusted"]) == set(snap) & set(core_common.UNTRUSTED_KEYS)
    assert len(snap["untrusted"]) < len(core_common.UNTRUSTED_KEYS)
    # SQLite receipt still keeps the full diagnostics payload even when omitted from the reply.
    receipt = daemon.journal.rows("manual", snap["command_id"])[0]
    receipt_diag = json.loads(receipt["outcome"])["diagnostics"]
    assert receipt_diag["events"] == [] and receipt_diag["dropped"] == 0

    # Clean click omits empty changes/defaults too.
    click = daemon.dispatch("click", {"target": "e3"}, 5.0)
    for absent in ("changes", "truncated", "refs_valid", "navigated", "new_tab",
                   "dialogs", "downloads", "observed", "diagnostics"):
        assert absent not in click, f"{absent} should be omitted on clean click"
    assert set(click["untrusted"]) == set(click) & set(core_common.UNTRUSTED_KEYS)

    # Truncated snapshot emits truncated: True and snapshot_file.
    big = "".join(f'- button "Button {i}" [ref=e{i + 10}]\n' for i in range(400))
    page.snapshot_text = big
    trunc = daemon.dispatch("snapshot", {"max_bytes": 500}, 5.0)
    assert trunc["truncated"] is True and trunc["snapshot_file"].endswith("last_snapshot.txt")

    # Non-zero observed telemetry emits only the non-zero counter(s), and non-zero diagnostics appears.
    def fail_click() -> None:
        page.emit("response", SimpleNamespace(status=500, url="http://x/api/fail", request=SimpleNamespace(method="POST")))
        page.emit("pageerror", RuntimeError("boom"))
    page.elements["e3"].click_side_effect = fail_click
    page.snapshot_text = snap_raw
    daemon.dispatch("snapshot", {}, 5.0)
    err_click = daemon.dispatch("click", {"target": "e3"}, 5.0)
    assert err_click["observed"] == {"http_errors": 1, "page_errors": 1}
    assert err_click["diagnostics"]["event_count"] >= 1
    assert "diagnostics" in err_click["untrusted"]


# ---------------------------------------------------------------------------
# Phase 3: Compact snapshots, container pruning, option collapse, chrome/viewport, diff_lines


def test_prunes_empty_structural_containers_but_keeps_semantic_landmarks() -> None:
    raw = (
        '- generic [ref=e1]:\n'
        '  - navigation "Empty Nav" [ref=e2]:\n'
        '    - group "Empty Nested" [ref=e3]\n'
        '  - region "Empty Region" [ref=e4]\n'
        '  - main "Empty Main" [ref=e5]\n'
        '  - form "Empty Form" [ref=e6]\n'
        '  - table "Empty Table" [ref=e7]\n'
        '  - heading "Kept Heading" [level=1] [ref=e8]\n'
        '  - alert "Kept Alert" [ref=e9]\n'
        '  - status "Kept Status" [ref=e10]\n'
        '  - dialog "Kept Dialog" [ref=e11]\n'
        '  - region "Active Region" [ref=e12]:\n'
        '    - button "Do It" [ref=e13]\n'
    )
    out = core_snapshots.filter_snapshot(raw)
    assert out == [
        'heading "Kept Heading" [level=1]',
        'alert "Kept Alert"',
        'status "Kept Status"',
        'dialog "Kept Dialog"',
        'region "Active Region":',
        ' button "Do It" @e13',
    ]
    # --full keeps everything including empty containers.
    full = core_snapshots.filter_snapshot(raw, full=True)
    assert any('navigation "Empty Nav"' in line for line in full)
    assert any('form "Empty Form"' in line for line in full)


def test_collapses_long_option_lists_preserving_selected_and_active() -> None:
    opts = []
    for i in range(1, 31):
        attrs = " [selected]" if i == 25 else " [active]" if i == 28 else ""
        opts.append(f'    - option "Opt {i}"{attrs} [ref=e{i + 10}]')
    raw = '- generic [ref=e1]:\n  - listbox "Countries" [ref=e2]:\n' + "\n".join(opts) + "\n"
    out = core_snapshots.filter_snapshot(raw)
    option_lines = [l for l in out if l.lstrip().startswith("option ")]
    assert len(option_lines) == core_snapshots.MAX_OPTIONS_SHOWN
    assert any('option "Opt 25" [selected]' in l for l in option_lines)
    assert any('option "Opt 28" [active]' in l for l in option_lines)
    assert any("+15 more options" in l for l in out)
    # --full shows all 30 options with no collapse marker.
    full = core_snapshots.filter_snapshot(raw, full=True)
    assert sum(1 for l in full if l.lstrip().startswith("option ")) == 30
    assert not any("more options omitted" in l for l in full)


def test_exclude_chrome_drops_navigation_banner_contentinfo(make_daemon) -> None:
    raw = (
        '- generic [ref=e1]:\n'
        '  - banner "Top" [ref=e2]:\n'
        '    - link "Logo" [ref=e3]\n'
        '  - navigation "Sidebar" [ref=e4]:\n'
        '    - link "Menu 1" [ref=e5]\n'
        '  - main "Content" [ref=e6]:\n'
        '    - button "Submit" [ref=e7]\n'
        '  - contentinfo "Footer" [ref=e8]:\n'
        '    - link "Privacy" [ref=e9]\n'
    )
    out = core_snapshots.filter_snapshot(raw, exclude_chrome=True)
    assert out == ['main "Content":', ' button "Submit" @e7']
    # --full ignores --exclude-chrome.
    full = core_snapshots.filter_snapshot(raw, full=True, exclude_chrome=True)
    assert any('link "Logo" @e3' in l for l in full)
    # Through daemon h_snapshot, baseline_lines still preserves full unfiltered snapshot.
    daemon, _ctx, _page = make_daemon(snapshot_text=raw)
    res = daemon.dispatch("snapshot", {"exclude_chrome": True}, 5.0)
    assert res["snapshot"] == 'main "Content":\n button "Submit" @e7'
    clicked = daemon.dispatch("click", {"target": "e7"}, 5.0)
    assert "changes" not in clicked


def test_viewport_filtering_skips_offscreen_elements_and_fails_safe(make_daemon, monkeypatch) -> None:
    raw = (
        '- generic [ref=e1]:\n'
        '  - button "Visible" [ref=e2]\n'
        '  - button "Offscreen" [ref=e3]\n'
        '  - iframe "HiddenFrame" [ref=e4]:\n'
        '    - button "InsideOffscreen" [ref=f1e1]\n'
    )
    daemon, _ctx, page = make_daemon(snapshot_text=raw)
    checked: list[str] = []

    def fake_eval(self: FakeLocator, js: str, arg: Any = None, timeout: int | None = None) -> Any:
        if js == core_daemon.IS_IN_VIEWPORT_JS:
            ref = self.element.ref if self.element is not None else ""
            checked.append(ref)
            return ref in {"e2"}
        return orig_eval(self, js, arg, timeout)

    orig_eval = FakeLocator.evaluate
    monkeypatch.setattr(FakeLocator, "evaluate", fake_eval)

    res = daemon.dispatch("snapshot", {"viewport": True}, 5.0)
    assert res["snapshot"] == 'button "Visible" @e2'
    # Offscreen iframe e4 skips inspecting its child f1e1.
    assert "f1e1" not in checked
    # Unfiltered baseline preserved so clicking e2 does not treat e3/e4 as added.
    clicked = daemon.dispatch("click", {"target": "e2"}, 5.0)
    assert "changes" not in clicked

    # Fail-safe on evaluate error: keeps element and surfaces note.
    def error_eval(self: FakeLocator, js: str, arg: Any = None, timeout: int | None = None) -> Any:
        if js == core_daemon.IS_IN_VIEWPORT_JS:
            raise FakePlaywrightError("detached")
        return orig_eval(self, js, arg, timeout)

    monkeypatch.setattr(FakeLocator, "evaluate", error_eval)
    fallback = daemon.dispatch("snapshot", {"viewport": True}, 5.0)
    assert 'button "Visible" @e2' in fallback["snapshot"]
    assert 'button "Offscreen" @e3' in fallback["snapshot"]
    assert "note" in fallback and "viewport" in fallback["note"].lower()


def test_diff_lines_is_indent_insensitive_and_tracks_changed_by_ref(make_daemon) -> None:
    before = ['  button "Save" @e1', ' textbox "Note" @e2: old', ' link "Gone" @e3']
    after = ['button "Save" @e1', '  textbox "Note" @e2: new', ' button "Added" @e4']
    diff = core_snapshots.diff_lines(before, after)
    assert diff == {
        "added": [' button "Added" @e4'],
        "changed": ['  textbox "Note" @e2: new'],
        "removed": [' link "Gone" @e3'],
    }


def test_at_ref_target_normalization_in_actions(make_daemon, outer_text: str) -> None:
    daemon, _ctx, page = make_daemon(snapshot_text=outer_text)
    daemon.dispatch("goto", {"url": "http://x/outer.html"}, 5.0)
    res = daemon.dispatch("click", {"target": "@e4"}, 5.0)
    assert res["ok"] is True and "@e4" in res["target_line"]
    assert page.elements["e4"].calls == [("click", "left")]
    filled = daemon.dispatch("fill", {"target": "@f1e3", "text": "Alice"}, 5.0)
    assert filled["value_after"] == "Alice"


# ---------------------------------------------------------------------------
# Phase 4: --no-snapshot, nav --find, and batch --file


def test_no_snapshot_on_nav_wait_tab_and_actions_skips_serve_snapshot(make_daemon, outer_text: str, monkeypatch, capsys) -> None:
    daemon, ctx, page = make_daemon(snapshot_text=outer_text)
    snap_calls = 0
    orig_serve = daemon._serve_snapshot

    def counting_serve(*a: Any, **kw: Any) -> Any:
        nonlocal snap_calls
        snap_calls += 1
        return orig_serve(*a, **kw)

    monkeypatch.setattr(daemon, "_serve_snapshot", counting_serve)

    # goto --no-snapshot
    g = daemon.dispatch("goto", {"url": "http://x/outer.html", "no_snapshot": True}, 5.0)
    assert snap_calls == 0
    assert "snapshot" not in g and "frames" not in g and "changes" not in g
    assert g["navigated"] is True and g["url"] == "http://x/outer.html" and g["tab_id"] == "t1"
    assert set(g["untrusted"]) == set(g) & set(core_common.UNTRUSTED_KEYS)

    # sign_in_suspected still fires on sign-in URLs with --no-snapshot
    g_login = daemon.dispatch("goto", {"url": "https://login.microsoftonline.com/login", "no_snapshot": True}, 5.0)
    assert snap_calls == 0 and g_login["sign_in_suspected"] is True

    # back / reload --no-snapshot
    b = daemon.dispatch("back", {"no_snapshot": True}, 5.0)
    r = daemon.dispatch("reload", {"no_snapshot": True}, 5.0)
    assert snap_calls == 0 and "snapshot" not in b and "snapshot" not in r

    # tab --no-snapshot
    page2 = FakePage(ctx, url="http://x/two", title="Two", snapshot_text='- button "Two" [ref=e2]\n')
    daemon._track_page(page2)
    t = daemon.dispatch("tab", {"index": "t2", "no_snapshot": True}, 5.0)
    assert snap_calls == 0 and t["tab_id"] == "t2" and "snapshot" not in t

    # wait --no-snapshot (immediate + polled)
    w = daemon.dispatch("wait", {"url_contains": "two", "no_snapshot": True}, 5.0)
    assert snap_calls == 0 and "snapshot" not in w and w["url"] == "http://x/two"

    page2.main_frame.body_text = "loading"
    pending = daemon.dispatch("wait", {"text": "ready", "no_snapshot": True, "_cooperative": True}, 5.0)
    assert pending["pending"] is True and snap_calls == 0
    page2.main_frame.body_text = "ready"
    done = daemon.dispatch("poll", {"command_id": pending["command_id"]}, 5.0)
    assert done["pending"] is False and "snapshot" not in done and snap_calls == 0

    # action --no-snapshot (after taking one snapshot so refs exist)
    daemon.dispatch("tab", {"index": "t1"}, 5.0)
    assert snap_calls == 1
    c = daemon.dispatch("click", {"target": "e4", "no_snapshot": True}, 5.0)
    assert snap_calls == 1  # click did NOT call _serve_snapshot
    assert c["ok"] is True and c["action"] == "click" and "changes" not in c and "snapshot" not in c

    # CLI rejects --snapshot + --no-snapshot together
    assert core_cli.main(["goto", "http://x/", "--snapshot", "--no-snapshot"]) == 2
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["class"] == core_common.ERR_USAGE


def test_nav_and_wait_support_find_narrowing(make_daemon, outer_text: str) -> None:
    daemon, _ctx, page = make_daemon(snapshot_text=outer_text)
    g = daemon.dispatch("goto", {"url": "http://x/outer.html", "find": "Save"}, 5.0)
    assert 'button "Save" @f1e4' in g["snapshot"] and "Outer button" not in g["snapshot"]
    # Unfiltered baseline preserved even from goto --find
    clicked = daemon.dispatch("click", {"target": "f1e4"}, 5.0)
    assert "changes" not in clicked

    r = daemon.dispatch("reload", {"find": "Outer button"}, 5.0)
    assert 'button "Outer button" @e4' in r["snapshot"] and "Save" not in r["snapshot"]

    page.main_frame.body_text = "waiting"
    pending = daemon.dispatch("wait", {"text": "done", "find": "Save", "_cooperative": True}, 5.0)
    page.main_frame.body_text = "done"
    waited = daemon.dispatch("poll", {"command_id": pending["command_id"]}, 5.0)
    assert 'button "Save" @f1e4' in waited["snapshot"] and "Outer button" not in waited["snapshot"]


def test_batch_happy_path_single_final_diff_and_expect(make_daemon, outer_text: str) -> None:
    daemon, _ctx, page = make_daemon(snapshot_text=outer_text)
    daemon.dispatch("goto", {"url": "http://x/outer.html"}, 5.0)
    page.elements["f1e4"].click_side_effect = lambda: (
        setattr(page.main_frame, "body_text", "Saved!"),
        setattr(page, "snapshot_text", outer_text.replace('button "Save" [ref=f1e4]', 'button "Saved" [ref=f1e4]')),
    )
    steps = [
        {"op": "fill", "target": "@f1e3", "text": "Bob"},
        {"op": "click", "target": "f1e4"},
    ]
    res = daemon.dispatch("batch", {"steps": steps, "expect": ["text:Saved!"]}, 5.0)
    assert res["ok"] is True and res["action"] == "batch"
    assert res["completed_steps"] == [0, 1]
    assert res["changes"] == {"changed": [' button "Saved" @f1e4']}
    assert page.elements["f1e3"].value == "Bob"
    assert page.elements["f1e4"].calls == [("click", "left")]

    # --no-snapshot on batch omits changes/snapshot too.
    brief = daemon.dispatch("batch", {"steps": [{"op": "hover", "target": "e4"}], "no_snapshot": True}, 5.0)
    assert brief["ok"] is True and brief["completed_steps"] == [0]
    assert "changes" not in brief and "snapshot" not in brief


@pytest.mark.parametrize("bad_steps", [
    [],
    [{"op": "click", "target": "e4"}] * 26,
    "not-a-list",
    [{"op": "eval", "js": "1"}],
    [{"op": "upload", "target": "e4"}],
    [{"op": "api", "target": "/x"}],
    [{"op": "goto", "target": "http://x"}],
    [{"op": "click", "target": "e4"}, {"op": "fill", "target": "f1e3"}],  # missing text
    [{"op": "click", "target": "e4"}, {"op": "click", "target": "e4", "bogus": 1}],
])
def test_batch_upfront_validation_runs_zero_steps(make_daemon, outer_text: str, bad_steps: Any) -> None:
    daemon, _ctx, page = make_daemon(snapshot_text=outer_text)
    daemon.dispatch("goto", {"url": "http://x/outer.html"}, 5.0)
    with pytest.raises(ValueError):
        daemon.dispatch("batch", {"steps": bad_steps}, 5.0)
    assert page.elements["e4"].calls == []


def test_batch_credential_guard_reports_completed_steps_and_private_args(make_daemon) -> None:
    raw = '- generic [ref=e1]:\n  - textbox "User" [ref=e2]\n  - textbox "Pass" [ref=e3]\n  - button "Go" [ref=e4]\n'
    daemon, _ctx, page = make_daemon(snapshot_text=raw)
    page.elements["e3"].secret_info = {
        "tag": "INPUT", "type": "password", "autocomplete": "", "inputmode": "", "maxlength": -1,
        "text": "Pass", "contenteditable": False,
    }
    daemon.dispatch("snapshot", {}, 5.0)
    steps = [
        {"op": "fill", "target": "e2", "text": "alice"},
        {"op": "fill", "target": "e3", "text": "super-secret-value"},
        {"op": "click", "target": "e4"},
    ]
    with pytest.raises(ValueError) as exc:
        daemon.dispatch("batch", {"steps": steps}, 5.0)
    assert exc.value.error_class == core_common.ERR_GUARDED
    assert exc.value.details["completed_steps"] == [0]
    assert exc.value.details["executed"] is True
    assert page.elements["e2"].value == "alice"
    assert page.elements["e4"].calls == []
    # SQLite receipt must omit steps (PRIVATE_ARGS) so typed text never lands on disk, while keeping completed_steps.
    row = daemon.journal.rows("manual", exc.value.details["command_id"])[0]
    assert "super-secret-value" not in json.dumps(row)
    assert "steps" not in json.loads(row["arguments"])
    assert json.loads(row["outcome"])["completed_steps"] == [0]


def test_batch_enter_true_requires_commit_policy(make_daemon) -> None:
    raw = '- generic [ref=e1]:\n  - textbox "Query" [ref=e2]\n'
    daemon, _ctx, page = make_daemon(snapshot_text=raw, config={"permission": "act"})
    daemon.dispatch("snapshot", {}, 5.0)
    # Without enter: allowed under act
    ok = daemon.dispatch("batch", {"steps": [{"op": "fill", "target": "e2", "text": "hello"}]}, 5.0)
    assert ok["ok"] is True
    # With enter: True -> refused under act-only profile
    with pytest.raises(ValueError) as exc:
        daemon.dispatch("batch", {"steps": [{"op": "fill", "target": "e2", "text": "hello", "enter": True}]}, 5.0)
    assert exc.value.error_class == core_common.ERR_GUARDED


def test_cli_batch_file_loads_steps_and_parses_flags(monkeypatch, tmp_path: Path, capsys) -> None:
    steps_file = tmp_path / "steps.json"
    steps_file.write_text(json.dumps([{"op": "click", "target": "e4"}]), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(core_cli, "_session_for", lambda args, verb, autostart=False: (core_common._paths("default"), {"port": 1, "token": "t", "profile": "default"}))
    monkeypatch.setattr(core_session, "_request", lambda session, cmd, payload, timeout: sent.append((cmd, dict(payload))) or {"ok": True})

    assert core_cli.main(["batch", "--file", str(steps_file), "--no-snapshot"]) == 0
    assert sent[-1][0] == "batch"
    assert sent[-1][1]["steps"] == [{"op": "click", "target": "e4"}]
    assert sent[-1][1]["no_snapshot"] is True

    assert core_cli.main(["commit", "batch", "--file", str(steps_file), "--no-snapshot"]) == 0
    assert sent[-1][0] == "commit"
    assert sent[-1][1]["operation"] == "batch"
    assert sent[-1][1]["no_snapshot"] is True


# ---------------------------------------------------------------------------
# Phase 5: table caps/slicing & api headers + post-scrub projection


def test_table_inline_cell_cap_offset_find_and_export_override(tmp_path: Path) -> None:
    from test_tables_feature import _Engine

    long_cell = "X" * 600
    rows = [
        ["INC1", "Alpha " + long_cell],
        ["INC2", "Beta short"],
        ["INC3", "Alpha second"],
        ["INC4", "Alpha third"],
    ]
    engine = _Engine(tmp_path, [{"columns": ["ID", "Desc"], "rows": rows}])

    # Inline default caps cells at DEFAULT_CELL_CHARS (250) + ellipsis.
    inline = core_tables.extract_table(engine, {"target": None, "_deadline": core_common._now() + 30}, 30)
    assert len(inline["rows"][0]["cells"][1]) == core_tables.DEFAULT_CELL_CHARS + 3
    assert inline["rows"][0]["cells"][1].endswith("...")

    # --max-cell-chars overrides inline cell cap.
    narrow = core_tables.extract_table(engine, {"target": None, "max_cell_chars": 40, "_deadline": core_common._now() + 30}, 30)
    assert len(narrow["rows"][0]["cells"][1]) == 43

    # Invalid max_cell_chars / offset rejected cleanly.
    with pytest.raises(ValueError) as bad_cap:
        core_tables.extract_table(engine, {"target": None, "max_cell_chars": 5}, 30)
    assert bad_cap.value.error_class == core_common.ERR_VALIDATION
    with pytest.raises(ValueError) as bad_off:
        core_tables.extract_table(engine, {"target": None, "offset": -1}, 30)
    assert bad_off.value.error_class == core_common.ERR_VALIDATION

    # --find filters case-insensitively across cells, and --offset skips matched rows.
    filtered = core_tables.extract_table(engine, {"target": None, "find": "alpha", "offset": 1, "max_rows": 1, "_deadline": core_common._now() + 30}, 30)
    assert [r["cells"][0] for r in filtered["rows"]] == ["INC3"]
    assert filtered["truncated"] is True and filtered["more_rows"] is True

    # --export preserves the 2,000-char cell cap by default.
    exported = core_tables.extract_table(engine, {"target": None, "export_format": "json", "_command_id": "a" * 32, "_deadline": core_common._now() + 30}, 30)
    payload = json.loads(Path(exported["export_file"]).read_text(encoding="utf-8"))
    assert payload["rows"][0]["cells"][1] == "Alpha " + long_cell


def test_api_headers_opt_in_and_saved_response_always_keeps_headers(make_daemon) -> None:
    from test_api_extension import Response, request_context

    daemon, ctx, page = make_daemon()
    page.url = "http://x/app"

    # Default inline: headers omitted.
    request_context(ctx, Response(200, {"Content-Type": "application/json", "X-Trace": "abc"}, b'{"ok":true}'))
    r_default = daemon.dispatch("api", {"url": "/api/items"}, 5.0)
    assert "headers" not in r_default and "headers" not in r_default["untrusted"]

    # include_headers=True: headers returned and marked untrusted.
    request_context(ctx, Response(200, {"Content-Type": "application/json", "X-Trace": "abc"}, b'{"ok":true}'))
    r_hdrs = daemon.dispatch("api", {"url": "/api/items", "include_headers": True}, 5.0)
    assert r_hdrs["headers"]["X-Trace"] == "abc" and "headers" in r_hdrs["untrusted"]

    # save_response=True (servicenow-client contract): ALWAYS returns headers, rejects projection flags.
    request_context(ctx, Response(200, {"Content-Type": "application/json", "X-Total-Count": "5"}, b'{"result":[]}'))
    r_saved = daemon.dispatch("api", {"url": "/api/items", "save_response": True}, 5.0)
    assert r_saved["headers"]["X-Total-Count"] == "5" and Path(r_saved["body_file"]).is_file()
    with pytest.raises(ValueError) as exc:
        daemon.dispatch("api", {"url": "/api/items", "save_response": True, "fields": ["result.id"]}, 5.0)
    assert exc.value.error_class == core_common.ERR_USAGE


def test_api_fields_and_max_items_run_strictly_after_scrub(make_daemon) -> None:
    from test_api_extension import Response, SN_PAGE, _token, request_context

    daemon, ctx, page = make_daemon()
    page.url = page.main_frame.url = SN_PAGE

    # 1. Projection on wrapped list {"result": [...]} + --max-items truncation metadata.
    records = [
        {"number": f"INC{i}", "state": "1", "assigned": {"name": f"User {i}", "id": i}, "extra": "drop-me"}
        for i in range(5)
    ]
    request_context(ctx, Response(200, {"Content-Type": "application/json"}, json.dumps({"result": records}).encode()))
    projected = daemon.dispatch("api", {"url": "/api/now/table/incident", "fields": ["result.number", "result.assigned.name"], "max_items": 2}, 5.0)
    assert projected["body"] == {
        "result": [
            {"number": "INC0", "assigned": {"name": "User 0"}},
            {"number": "INC1", "assigned": {"name": "User 1"}},
        ]
    }
    assert projected["truncated"] is True and projected["total_items"] == 5

    # 2. Security invariant: disguised session token in an EXCLUDED field still withholds the entire body.
    live = _token("g_ck")
    page.main_frame.g_ck = live
    disguised = "<wbr>".join(live[i:i + 8] for i in range(0, len(live), 8))
    hostile = {"number": "INC001", "hidden_secret": disguised}
    request_context(ctx, Response(200, {"Content-Type": "application/json"}, json.dumps(hostile).encode()))
    withheld = daemon.dispatch("api", {"url": "/api/now/table/incident", "fields": ["number"]}, 5.0)
    assert withheld["body_withheld"] == "session_token"
    assert withheld["body"] == core_api.WITHHELD["session_token"]

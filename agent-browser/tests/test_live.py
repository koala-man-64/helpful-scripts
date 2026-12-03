"""Live suite: a real headless Edge/Chrome driven through the real CLI, one subprocess per command.

Opt-in because it needs a browser and Playwright:

    AGENT_BROWSER_LIVE=1 python -m pytest -m live

Fixtures are served over a loopback http.server so iframes are same-origin. The state root is a
short folder under %TEMP% (Chromium needs profile paths under 180 chars); a session finalizer stops
every daemon it started and checks that no browser process still references that folder.
Test order matters: one daemon serves the whole module, and a few tests restart it on purpose.
"""

from __future__ import annotations

import functools
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_browser as ab
from agent_browser_core import common as core_common
import live_support

pytestmark = [pytest.mark.live, pytest.mark.skipif(os.getenv("AGENT_BROWSER_LIVE") != "1", reason="set AGENT_BROWSER_LIVE=1 to run the live suite")]

TOOL = Path(__file__).resolve().parents[1] / "agent_browser.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
PROFILE = "_live"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D102
        pass


@pytest.fixture(scope="module")
def live_home(request: pytest.FixtureRequest) -> Path:
    home = Path(tempfile.mkdtemp(prefix="abl", dir=os.getenv("TEMP") or None))
    failures = live_support.FailureWatch(request)
    yield home
    subprocess.run([sys.executable, "-X", "utf8", str(TOOL), "stop", "--all", "--force", "--profile", PROFILE], env=_env(home), capture_output=True, timeout=60, check=False)
    blocking = live_support.finish_home(home, failures, f"{request.module.__name__}-{home.name}")
    assert not blocking, f"browser processes survived teardown: {blocking}"


@pytest.fixture(scope="module")
def base_url() -> str:
    handler = functools.partial(_Quiet, directory=str(FIXTURES))
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BROWSER_")}
    env.pop("CODEX_THREAD_ID", None)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.update({"AGENT_BROWSER_HOME": str(home), "AGENT_BROWSER_HEADLESS": "1", "PYTHONUTF8": "1"})
    return env


class Cli:
    def __init__(self, home: Path) -> None:
        self.home = home

    def __call__(self, *args: str, timeout: float = 120) -> tuple[int, dict, dict]:
        args = live_support.with_eval_reason(args)
        proc = subprocess.run([sys.executable, "-X", "utf8", str(TOOL), *args, "--profile", PROFILE], capture_output=True,
                              text=True, encoding="utf-8", env=_env(self.home), timeout=timeout)
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
        err = json.loads(proc.stderr).get("error", {}) if proc.stderr.strip().startswith("{") else {"raw": proc.stderr}
        return proc.returncode, out, err

    def ok(self, *args: str, timeout: float = 120) -> dict:
        code, out, err = self(*args, timeout=timeout)
        assert code == 0, (args, err)
        return out

    def stop_and_wait(self, *args: str) -> None:
        """Verify this daemon actually exits before testing persistence or starting a replacement."""
        pid = self.ok("status")["pid"]
        code, out, err = self("stop", *args)
        if code == 124:
            assert err.get("class") == core_common.ERR_TIMEOUT and "Session released" in err["message"], err
            assert live_support.wait_for_pid_exit(pid, 30.0), f"daemon pid {pid} still alive after a slow stop"
            warnings.warn(live_support.LiveTeardownWarning(
                f"stop outlasted its {core_common.STOP_GRACE:g}s wait; the daemon exited later"), stacklevel=2)
        else:
            assert code == 0 and out["stopped"] is True, (code, err)
        assert not core_common._pid_alive(pid)
        assert self.ok("status")["running"] is False


def _snap_lines(env: dict) -> list[str]:
    snap = env.get("snapshot") or ""
    return snap.splitlines() if isinstance(snap, str) else list(snap)


def ref(env: dict, pattern: str) -> str:
    for line in _snap_lines(env):
        if re.search(pattern, line):
            m = re.search(r"@((?:f\d+)?e\d+)\b", line)
            assert m, line
            return m.group(1)
    raise AssertionError(f"no line matches {pattern!r} in {env.get('snapshot')}")


@pytest.fixture(scope="module")
def cli(live_home: Path) -> Cli:
    c = Cli(live_home)
    started = c.ok("start", "--headless")
    assert started["status"] == "started"
    return c


@pytest.fixture(autouse=True)
def ensure_running(cli: Cli) -> None:
    # A few tests stop or kill the daemon on purpose; every test starts from a running browser.
    if cli.ok("status")["running"] is not True:
        assert cli.ok("start", "--headless")["status"] in {"started", "already_running"}


# ---------------------------------------------------------------------------


def test_start_survives_the_process_that_spawned_it(cli: Cli) -> None:
    # `start` ran in a CLI process that has already exited; the daemon must still be alive.
    status = cli.ok("status")
    assert status["running"] is True and status["pid"]
    again = cli.ok("start", "--headless")
    assert again["status"] == "already_running"


def test_goto_outer_exposes_iframe_refs(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/outer.html")
    assert env["navigated"] is True
    lines = _snap_lines(env)
    assert any("@e" in l for l in lines)
    frame_refs = [l for l in lines if re.search(r"@f\d+e\d+\b", l)]
    assert frame_refs, lines
    assert env["frames"][0]["name"] == "gsft_main"
    prefix = env["frames"][0]["prefix"]
    assert all(f"@{prefix}e" in l for l in frame_refs)
    assert any(l.startswith('iframe "gsft_main"') for l in lines)


def test_fill_and_click_inside_iframe(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/outer.html")
    caller, save = ref(env, r'textbox "Caller"'), ref(env, r'button "Save"')
    filled = cli.ok("fill", caller, "Abel")
    assert filled["value_after"] == "Abel" and filled.get("navigated", False) is False
    changed = filled["changes"].get("changed", []) + filled["changes"].get("added", [])
    assert any("Abel" in l for l in changed), filled["changes"]
    cli.ok("click", save)
    assert "saved:Abel" in cli.ok("text")["text"]


def test_frame_navigation_makes_old_refs_stale(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/outer.html")
    save = ref(env, r'button "Save"')
    cli.ok("eval", "document.querySelector('iframe').src = 'inner.html?nav=1'")
    time.sleep(0.8)
    code, _out, err = cli("click", save)
    assert code == 2 and err["class"] == "stale_ref", err
    env2 = cli.ok("snapshot")
    cli.ok("click", ref(env2, r'button "Save"'))


def test_reload_invalidates_iframe_refs(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/outer.html")
    save = ref(env, r'button "Save"')
    reloaded = cli.ok("reload")
    new_save = ref(reloaded, r'button "Save"')
    if new_save != save:
        code, _out, err = cli("click", save)
        assert code == 2 and err["class"] == "stale_ref", err
    cli.ok("click", new_save)


def test_rows_refs_stay_bound_to_elements(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/rows.html")
    remove_refs = [re.search(r"@((?:f\d+)?e\d+)\b", l).group(1) for l in _snap_lines(env) if 'button "Remove"' in l]  # type: ignore[union-attr]
    assert len(remove_refs) == 10
    cli.ok("click", remove_refs[2])
    cli.ok("click", remove_refs[6])  # the ref from before the first click still points at row 7
    assert cli.ok("eval", "document.querySelector('[data-row=\"7\"]') === null")["value"] is True
    assert cli.ok("eval", "document.querySelectorAll('tr').length")["value"] == 8


def test_secret_fields_are_refused(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/secret.html")
    assert env["sign_in_suspected"] is True and "password_field" in env["sign_in_reasons"]
    for pattern in (r'textbox "Password" @', r'textbox "Verification code"', r'textbox "Password \(rich\)"'):
        code, _out, err = cli("fill", ref(env, pattern), "hunter2")
        assert code == 2 and err["class"] == "guarded", (pattern, err)
    # A targetless key press goes to the focused element; focusing the password field must not open a side door.
    cli.ok("click", ref(env, r'textbox "Password" @'))
    code, _out, err = cli("press", "x")
    assert code == 2 and err["class"] == "guarded", err
    cli.ok("press", "Tab")
    code, _out, err = cli("press", "a", ref(env, r'textbox "Password"'))
    assert code == 2 and err["class"] == "guarded"
    cli.ok("press", "Tab", ref(env, r'textbox "Password"'))
    assert cli.ok("fill", ref(env, r'textbox "Username"'), "rudy")["value_after"] == "rudy"
    assert cli.ok("value", ref(env, r'textbox "Password"'))["masked"] is True


def test_keys_aimed_elsewhere_never_land_in_a_password(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/secret.html")
    cli.ok("click", ref(env, r'textbox "Password" @'))
    # Playwright focuses the target, then sends keys to whatever holds focus; a heading cannot take focus.
    # fill retargets a label to its control.
    for args in (("press", "a", "h1"), ("type", "h1", "x", "--append"), ("fill", "label[for=pw]", "x")):
        code, _out, err = cli(*args)
        assert code == 2 and err["class"] == "guarded", (args, err)
    assert cli.ok("eval", "document.getElementById('pw').value")["value"] == ""
    # A focusable target takes the focus, so the keys land where intended.
    assert cli.ok("press", "a", ref(env, r'textbox "Username"'))["value_after"] == "a"
    cli.ok("click", ref(env, r'textbox "Password" @'))
    cli.ok("fill", "label[for=user]", "rudy")
    assert cli.ok("eval", "document.getElementById('user').value")["value"] == "rudy"


def test_credential_guard_covers_shadow_roots_and_eval_refs(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/shadow.html")
    pw_ref = ref(env, r'textbox "New password"')
    # Focus inside an open shadow root leaves document.activeElement on the host; the guard must look past it.
    cli.ok("click", pw_ref)
    code, _out, err = cli("press", "x")
    assert code == 2 and err["class"] == "guarded", err
    code, _out, err = cli("eval", "--ref", pw_ref, "el => el.value")
    assert code == 2 and err["class"] == "guarded" and err["details"]["executed"] is False, err
    assert cli.ok("eval", "--ref", ref(env, r'textbox "Nickname"'), "el => el.value")["value"] == "Abel"
    # Untargeted eval stays outside the guard (documented); here it proves no key reached the field.
    assert cli.ok("eval", "document.getElementById('host').shadowRoot.getElementById('pw').value")["value"] == ""
    # Focus inside a closed shadow root cannot be inspected, so only safe keys go through.
    cli.ok("eval", "focusClosed()")
    code, _out, err = cli("press", "x")
    assert code == 2 and err["class"] == "action_failed", err
    cli.ok("press", "Tab")
    assert cli.ok("eval", "closedValue()")["value"] == ""


# A person types into these fields: insertText goes through the editing pipeline like keys would. The text is made
# per run so no credential-shaped literal sits in the source.
TYPE_LIKE_A_PERSON = """(([typed, card]) => {
  for (const [id, text] of [['pw', typed], ['again', typed], ['card', card], ['key', typed], ['pin', typed], ['slash', typed],
                            ['wrapped', typed]]) {
    document.getElementById(id).focus();
    document.execCommand('insertText', false, text);
  }
  document.activeElement.blur();
  return document.getElementById('pw').value.length;
})(%s)"""


def test_typed_secrets_never_reach_a_snapshot(cli: Cli, base_url: str) -> None:
    import secrets
    typed, card = "t" + secrets.token_hex(6), "4" + secrets.token_hex(8)[:15]
    env = cli.ok("goto", f"{base_url}/typed.html")
    assert cli.ok("eval", TYPE_LIKE_A_PERSON % json.dumps([typed, card]))["value"] == len(typed)  # the CLI would refuse
    user_field = ref(env, r'textbox "Username"')
    filled = cli.ok("fill", user_field, "Abel")
    hidden = (typed, card, "SECRET1")
    assert not any(h in json.dumps(filled) for h in hidden)
    snap_file = cli.home / "profiles" / PROFILE / "last_snapshot.txt"
    for extra in ((), ("--find", "Confirm"), ("--find", "Card"), ("--full",)):
        reply = cli.ok("snapshot", *extra)
        saved = snap_file.read_text(encoding="utf-8")  # last_snapshot.txt, rewritten by every snapshot
        for h in hidden:
            assert h not in json.dumps(reply) and h not in saved, (extra, h, reply["snapshot"])
    full = reply
    full_lines = _snap_lines(full)
    for pattern in (r'textbox "Pass\w+" [^:]*@\w+: \*\*\*$', r'textbox "Card #" [^:]*@\w+: \*\*\*$',
                    r'button "Key" [^:]*@\w+: \*\*\*$', r'textbox "User\w+" [^:]*@\w+: Abel$',
                    r'textbox "Confirm" [^:]*@\w+:$', r'^\s+text: \*\*\*$', r'/url: callback\.html\?code=\*\*\*&keep=1$',
                    r'^\s+textbox @\w+: \*\*\*$'):  # the table-layout PIN field
        assert any(re.search(pattern, line) for line in full_lines), (pattern, full_lines)
    # Playwright 1.61 repeats the PIN in the row and cell names, 1.64 does not; either way it shows as *** or not at all.
    assert all("***" in line or "PIN" not in line or "row" not in line for line in full_lines)
    # U+2028 in an href and U+0085 in a name stay inside their own line.
    assert not any(line.lstrip().startswith('button "Forged"') for line in full_lines)
    assert len(saved.splitlines()) == full["lines"] and not full.get("truncated")
    default = cli.ok("snapshot")
    default_lines = _snap_lines(default)
    assert not any("e66" in line or '"Pay"' in line for line in default_lines), default_lines
    assert all(len(line.splitlines()) == 1 for line in default_lines + full_lines)
    assert cli.ok("snapshot", "--find", typed)["snapshot"] == ""
    # Ambiguity candidates are described from the masked page, so a name labelled by the field's wrapper is clean.
    code, _out, err = cli("click", "--role", "button")
    assert code != 0 and err["class"] == "ambiguous" and err["details"]["candidates"], err
    assert typed not in json.dumps(err) and any('"Pw: ***"' in c["description"] for c in err["details"]["candidates"]), err


def test_wait_signed_in_ignores_the_login_page(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/login.html")
    assert env["sign_in_suspected"] is True
    waited = cli.ok("wait", "--signed-in", "127.0.0.1", "--timeout", "20")
    assert "signed_in" in waited["satisfied"] and waited["url"].endswith("home.html")


def test_wait_timeout_is_exit_124_with_a_repeat_hint(cli: Cli, base_url: str) -> None:
    cli.ok("goto", f"{base_url}/home.html")
    code, _out, err = cli("wait", "--text", "never-there", "--timeout", "2")
    assert code == 124 and err["class"] == "timeout" and "same wait" in err["hint"]
    code, _out, err = cli("wait", "--text", "x", "--timeout", "200")
    assert code == 2 and err["class"] == "validation"


def test_dialogs_are_dismissed_unless_accepted(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/dialogs.html")
    confirm, alert = ref(env, r'button "Confirm"'), ref(env, r'button "Alert"')
    code, _out, err = cli("click", confirm)
    assert code == 2 and err["class"] == "dialog", err
    accepted = cli.ok("click", confirm, "--accept-dialog")
    assert any(d["handled"] == "accepted" for d in accepted["dialogs"])
    assert "confirm:true" in cli.ok("text")["text"]
    alerted = cli.ok("click", alert)
    assert any(d["type"] == "alert" and d["handled"] == "accepted" for d in alerted["dialogs"])
    cli("click", ref(env, r'button "Timer confirm"'))
    cli.ok("wait", "--seconds", "1")
    assert "timer:false" in cli.ok("text")["text"]


def test_unsaved_changes_block_navigation_until_discarded(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/dirty.html")
    cli.ok("fill", ref(env, r'textbox "Note"'), "draft")
    code, _out, err = cli("goto", f"{base_url}/home.html")
    assert code == 2 and err["class"] == "unsaved_changes", err
    assert cli.ok("status")["url"].endswith("dirty.html")
    left = cli.ok("goto", f"{base_url}/home.html", "--discard-changes")
    assert left["url"].endswith("home.html")


def test_confirm_raised_by_eval_is_reported_and_accepted_only_with_the_flag(cli: Cli, base_url: str) -> None:
    cli.ok("goto", f"{base_url}/dialogs.html")
    code, _out, err = cli("eval", "confirm('Delete record?')")
    assert code == 2 and err["class"] == "dialog" and err["details"]["executed"] is True, err
    assert [(d["message"], d["handled"]) for d in err["details"]["dialogs"]] == [("Delete record?", "dismissed")]
    accepted = cli.ok("eval", "confirm('Delete record?')", "--accept-dialog")
    assert accepted["value"] is True and [d["handled"] for d in accepted["dialogs"]] == ["accepted"]


def test_stop_keeps_a_tab_with_unsaved_edits_until_discarded(cli: Cli, base_url: str) -> None:
    cli.ok("goto", f"{base_url}/home.html")  # this module's own session keeps the browser running
    session = ("--session", "live-unsaved-stop")
    env = cli.ok("goto", f"{base_url}/dirty.html", *session)
    cli.ok("fill", ref(env, r'textbox "Note"'), "draft", *session)
    code, _out, err = cli("stop", *session)
    assert code == 2 and err["class"] == "unsaved_changes", err
    assert len(err["details"]["tabs"]) == 1 and err["details"]["closed"] == 0 and err["details"]["executed"] is False
    tabs = cli.ok("tabs", *session)["tabs"]
    assert len(tabs) == 1 and tabs[0]["url"].endswith("dirty.html")
    assert cli.ok("stop", *session, "--discard-changes")["stopped"] is True
    assert cli.ok("status")["running"] is True


def test_popup_switches_tabs_and_tab_close(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/popup.html")
    clicked = cli.ok("click", ref(env, r'link "Open popup"'))
    assert clicked["new_tab"] and clicked["new_tab"]["index"] == 2
    assert clicked["url"].endswith("home.html")
    tabs = cli.ok("tabs")
    assert len(tabs["tabs"]) == 2 and tabs["current"] == 2
    first = cli.ok("tab", "1")
    assert first["url"].endswith("popup.html")
    closed = cli.ok("tab", "2", "--close")
    assert closed["tabs"] == 1
    code, _out, err = cli("tab", "1", "--close")
    assert code == 2 and err["class"] == "validation"


def test_a_ref_from_a_popup_that_closed_itself_is_refused_until_a_snapshot(cli: Cli, base_url: str) -> None:
    # Both pages share one layout, so the popup's Approve ref also names the opener's Approve button. Only a popup
    # may close itself: Chromium refuses window.close() in a tab opened by goto --new-tab.
    session = ("--session", "closing-popup")
    try:
        opener = cli.ok("goto", f"{base_url}/closing_opener.html", *session)
        popup = cli.ok("click", ref(opener, r'button "Open popup"'), *session)
        assert popup["url"].endswith("closing_popup.html") and popup["tab_id"] != opener["tab_id"]
        approve = ref(popup, r'button "Approve"')
        cli.ok("click", ref(popup, r'button "Close this tab soon"'), *session)
        deadline = time.monotonic() + 20
        while len(cli.ok("tabs", *session)["tabs"]) > 1:  # tabs never acts on the current tab, so it is not refused
            assert time.monotonic() < deadline, "the popup did not close itself"
            time.sleep(0.25)

        code, _out, err = cli("click", approve, *session)
        assert code == 2 and err["class"] == "stale_ref", err
        assert (err["details"]["previous_tab"], err["details"]["current_tab"]) == (popup["tab_id"], opener["tab_id"])
        assert "idle on the opener" in cli.ok("text", "--tab", opener["tab_id"], *session)["text"]

        snap = cli.ok("snapshot", *session)
        assert snap["tab_id"] == opener["tab_id"] and f"Tab {popup['tab_id']} closed" in snap["note"]
        cli.ok("click", ref(snap, r'button "Approve"'), *session)
        assert "approved on the opener" in cli.ok("text", *session)["text"]
    finally:
        cli("stop", *session)


def test_downloads_land_under_the_profile(cli: Cli, base_url: str, live_home: Path) -> None:
    env = cli.ok("goto", f"{base_url}/download.html")
    clicked = cli.ok("click", ref(env, r'link "Download small"'))
    assert clicked["downloads"] and clicked["downloads"][0]["file"] == "hello.txt"
    saved = cli.ok("downloads")
    path = Path(saved["downloads"][0]["path"])
    assert path.is_file() and path.parent == live_home / "profiles" / PROFILE / "downloads"
    assert path.read_text(encoding="utf-8").startswith("hello")


def test_big_page_respects_the_byte_budget(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/big.html")
    assert env["truncated"] is True and env["lines"] > len(_snap_lines(env))
    assert len(json.dumps(env)) < 30000
    assert Path(env["snapshot_file"]).read_text(encoding="utf-8").count("\n") + 1 == env["lines"]
    found = cli.ok("snapshot", "--find", "Item 1999")
    assert any("Item 1999" in l for l in _snap_lines(found))


def test_page_text_never_reaches_hints(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/inject.html")
    code, _out, err = cli("select", ref(env, r'combobox "Pick"'), "zzz")
    assert code == 2 and err["hint"] == core_common._hint("select_not_found", PROFILE)
    assert any("agent-browser stop" in o for o in err["details"]["options"])
    assert set(env["untrusted"]) == set(env) & set(core_common.UNTRUSTED_KEYS)
    assert not any(re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", l) for l in _snap_lines(env))


def test_hidden_tab_panel_needs_a_tab_click(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/tabs.html")
    missing = cli.ok("snapshot", "--find", "Work notes")
    assert missing["snapshot"] == "" and "No line matched" in missing.get("note", "")
    cli.ok("click", ref(env, r'tab "Notes"'))
    assert any("Work notes" in l for l in _snap_lines(cli.ok("snapshot", "--find", "Work notes")))


def test_focus_fires_when_the_window_is_not_in_front(cli: Cli, base_url: str) -> None:
    env = cli.ok("goto", f"{base_url}/focus.html")
    cli.ok("fill", ref(env, r'textbox "Focus me"'), "x")
    assert cli.ok("eval", "window.f")["value"] == 1


def test_late_iframe_is_reached_with_wait(cli: Cli, base_url: str) -> None:
    # The iframe is created 1.5 s after load, so `goto` legitimately returns a page without it;
    # `wait --text` is the documented way to reach late-rendered frames (ServiceNow Polaris does this).
    env = cli.ok("goto", f"{base_url}/outer_late.html")
    assert env["title"] == "Outer late"
    waited = cli.ok("wait", "--text", "Caller", "--timeout", "15")
    assert any('textbox "Caller"' in l and re.search(r"@f\d+e", l) for l in _snap_lines(waited))
    assert waited["frames"] and waited["frames"][0]["name"] == "gsft_main"


def test_screenshot_is_a_png_with_dimensions(cli: Cli, base_url: str) -> None:
    cli.ok("goto", f"{base_url}/home.html")
    shot = cli.ok("screenshot")
    path = Path(shot["path"])
    assert path.is_file() and path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert shot["width"] > 0 and shot["height"] > 0 and "/" in shot["path"]


def test_cookie_survives_stop_and_start(cli: Cli, base_url: str) -> None:
    cli.ok("goto", f"{base_url}/home.html")
    # A cookie without max-age is a session cookie that no browser keeps across a restart.
    cli.ok("eval", "document.cookie = 'ab_live=1; path=/; max-age=3600'")
    cli.stop_and_wait()
    assert cli.ok("start", "--headless")["status"] == "started"
    cli.ok("goto", f"{base_url}/home.html")
    assert "ab_live=1" in cli.ok("eval", "document.cookie")["value"]


def test_bookmark_reopens_the_exact_page_after_restart(cli: Cli, base_url: str) -> None:
    url = f"{base_url}/home.html?view=open%20items#signed-in"
    cli.ok("goto", url, "--session", "writer")
    cli.ok("bookmark", "add", "dashboard", "--session", "writer")
    cli.stop_and_wait("--all")
    listed = cli.ok("bookmark", "list", "--session", "reader")
    assert {"name": "dashboard", "url": core_common.redact_url(url)} in listed["bookmarks"]
    assert cli.ok("status")["running"] is False
    opened = cli.ok("bookmark", "open", "dashboard", "--session", "reader", "--new-tab")
    assert opened["title"] == "Home"
    assert cli.ok("eval", "location.search + location.hash", "--session", "reader")["value"] == "?view=open%20items#signed-in"
    cli.ok("bookmark", "remove", "dashboard")
    cli.stop_and_wait("--session", "reader")


def test_killed_daemon_is_reported_and_start_recovers(cli: Cli, base_url: str) -> None:
    pid = cli.ok("status")["pid"]
    core_common._kill_tree(pid)
    deadline = time.time() + 10
    while time.time() < deadline and core_common._pid_alive(pid):
        time.sleep(0.2)
    status = cli.ok("status")
    assert status["running"] is False and status["reason"] in ("pid_dead", "no_session")
    assert cli.ok("start", "--headless")["status"] == "started"
    assert cli.ok("goto", f"{base_url}/home.html")["title"] == "Home"


def test_stop_leaves_nothing_behind(cli: Cli, live_home: Path) -> None:
    cli.stop_and_wait()
    assert live_support.settle_browsers(live_home) == []

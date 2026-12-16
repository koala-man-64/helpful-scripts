"""Live CLI coverage for the success expectation contract on an isolated loopback page."""

from __future__ import annotations

import os

import pytest

from test_live_expansion import cli, live_home, pytestmark, site


pytestmark = [*pytestmark, pytest.mark.skipif(os.getenv("AGENT_BROWSER_LIVE") != "1", reason="set AGENT_BROWSER_LIVE=1 to run live expectation journeys")]


@pytest.mark.parametrize("text, passes", [("Signed in", False), ("Popup owned by its opener.", True)])
def test_background_click_checks_its_popup_and_ignores_the_foreground(cli, site, text, passes):
    session = ("--session", f"popup-check-{passes}")
    opener = cli.ok("goto", f"{site.url}/expansion_popup.html", *session)
    foreground = cli.ok("goto", f"{site.url}/home.html", "--new-tab", *session)
    code, reply, err = cli("click", "--role", "button", "--name", "Open popup", "--tab", opener["tab_id"],
                           "--expect", "text:" + text, "--timeout", "4", *session)
    if passes:
        assert code == 0 and reply["expectations"] == [{"kind": "text", "passed": True}]
        assert reply["new_tab"]["id"] not in {opener["tab_id"], foreground["tab_id"]}
    else:
        assert code == 124 and err["details"]["executed"] is True
    assert "Signed in" in cli.ok("text", *session)["text"]


def test_expired_click_leaves_page_and_receipt_unexecuted(cli, site):
    session = "deadline"
    cli.ok("goto", f"{site.url}/rows.html", "--session", session)
    code, _, error = cli("click", "button[data-row='1']", "--expect", "count:#t tr=9",
                         "--timeout", "0", "--session", session)

    assert code == 124 and error["details"]["executed"] is False
    command_id = error["details"]["command_id"]
    receipt = cli.ok("state", "--command", command_id, "--session", session)["commands"][0]
    assert receipt["id"] == command_id and receipt["status"] == "failed"
    assert len(cli.ok("table", "#t", "--session", session)["rows"]) == 10


def test_cli_action_expectations_cover_value_state_count_persistence_and_download(cli, live_home, site) -> None:
    assert live_home.exists()
    opened = cli.ok("goto", f"{site.url}/expectation_contract.html")
    assert opened["navigated"] is True

    filled = cli.ok("fill", "#memo", "persisted-value", "--expect", "value:#memo=persisted-value")
    assert filled["pending"] is False
    assert filled["expectations"] == [{"kind": "value", "passed": True}]

    checked = cli.ok("check", "#agree", "--expect", "checked:#agree")
    unchecked = cli.ok("uncheck", "#agree", "--expect", "unchecked:#agree")
    assert checked["expectations"] == [{"kind": "checked", "passed": True}]
    assert unchecked["expectations"] == [{"kind": "unchecked", "passed": True}]

    counted = cli.ok("click", "#add-row", "--expect", "count:tbody tr=2")
    assert counted["expectations"] == [{"kind": "count", "passed": True}]

    with site.server.save_lock:
        saves_before = site.server.save_calls
    saved = cli.ok(
        "click", "#save",
        "--expect", "response:POST **/save:2xx",
        "--expect", "text:Saved",
        "--expect", "persisted:#memo=persisted-value",
    )
    assert saved["pending"] is False
    assert saved["executed"] is True
    assert saved["navigated"] is True and saved.get("refs_valid", True) is True
    assert "snapshot" in saved["untrusted"] and "target_line" not in saved["untrusted"]
    assert all(item["passed"] for item in saved["expectations"])
    with site.server.save_lock:
        assert site.server.save_calls == saves_before + 1
    assert cli.ok("eval", "document.querySelector('#memo').value")["value"] == "persisted-value"

    downloaded = cli.ok("click", "#download", "--expect", "download:expectation_contract.csv")
    assert downloaded["pending"] is False
    assert downloaded["expectations"] == [{"kind": "download", "passed": True}]


def test_persistence_reload_honors_no_snapshot(cli, site):
    session = ("--session", "persist-brief")
    cli.ok("goto", f"{site.url}/expectation_contract.html", *session)
    cli.ok("fill", "#memo", "confirmed", *session)
    saved = cli.ok("click", "#save", "--no-snapshot", "--expect", "response:POST **/save:2xx",
                   "--expect", "persisted:#memo=confirmed", *session)
    assert saved["navigated"] and not saved["refs_valid"]
    assert all(item["passed"] for item in saved["expectations"])
    assert not {"snapshot", "changes", "target_line"}.intersection(saved)
    assert set(saved["untrusted"]) <= saved.keys()

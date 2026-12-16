"""Session ownership, receipts, cooperative waits and human handoffs."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import secrets
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from . import common, diagnostics, evidence, policy

STOP_TAB_WAIT = 2.0  # seconds stop waits at least, per tab, for it to close or to answer its beforeunload
ACTION_DEADLINE_COMMANDS = frozenset({"click", "fill", "type", "press", "select", "check", "uncheck", "hover", "scroll", "upload", "fill-form", "batch"})
# Verbs that still run when the current tab changed unseen (OperatingMixin._check_tab_change): snapshot shows the new
# tab, tab picks one, tabs and downloads list, and check works in a page of its own. `goto --new-tab` and control verbs
# run too.
TAB_CHANGE_EXEMPT = frozenset({"snapshot", "tab", "tabs", "downloads", "diagnose"})
RETENTION_INTERVAL = 86400.0  # evidence_retention_days is applied when the daemon starts and then once a day
SESSIONS_SHOWN = 40           # journal --sessions lists this many, most recently active first


def _remove_evidence_entry(entry: Path) -> bool:
    """Remove one file or folder of an evidence directory. A link or junction is removed itself, never followed."""
    try:
        if entry.is_symlink() or getattr(entry.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            os.unlink(entry)
        elif entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
        return True
    except OSError:
        return False


def _prune_old_evidence(folder: Path, workspace: Path, doomed: set[str], retained: set[str], cutoff: float) -> int:
    """Retention for one evidence folder (outputs or shots): remove the files named for a receipt retention deleted,
    and files that name no remaining receipt and were last written before `cutoff`. A file named for a receipt that
    stays is kept whatever its age. A folder that is a link, or not where it should be, is left alone."""
    try:
        if folder.is_symlink() or folder.resolve() != workspace.resolve() / folder.name:
            return 0
        entries = list(folder.iterdir())
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        owner = re.split(r"[-.]", entry.name, maxsplit=1)[0]
        if owner in retained:
            continue
        try:
            old = entry.lstat().st_mtime < cutoff
        except OSError:
            continue
        if (owner in doomed or old) and _remove_evidence_entry(entry):
            removed += 1
    return removed


def _prune_stale_views(workspace: Path, cutoff: float) -> int:
    """A session folder nobody has used since `cutoff`: remove its last snapshot and last output, then the folders
    retention emptied. A session still in use rewrites both views on its next command."""
    removed = 0
    for view in (workspace / "last_output.json", *workspace.glob("last_snapshot*.txt")):
        try:
            if view.is_file() and view.lstat().st_mtime < cutoff and _remove_evidence_entry(view):
                removed += 1
        except OSError:
            pass
    for folder in (workspace / "outputs", workspace / "shots", workspace / "downloads", workspace):
        try:
            folder.rmdir()  # only when empty
        except OSError:
            pass
    return removed


def _purge_evidence_dir(path: Path, keep: set[str]) -> int:
    """Empty an evidence folder except the files named for a receipt that stays (`<id>-before.png`, `<id>.body`,
    `<id>.json`), and remove the folder when nothing stays. An overflow file saved under a random ID names no
    receipt, so it goes even when it held a retained receipt's reply; the receipt itself stays readable with
    `output --id r<id>`. Returns how many entries could not be removed (a file held open, say); their rows are
    already gone, so a later clear removes them."""
    try:
        entries = list(path.iterdir())
    except FileNotFoundError:
        return 0
    except OSError:  # unreadable: counted, never silently skipped
        return 1
    failed = 0
    for entry in entries:
        if re.split(r"[-.]", entry.name, maxsplit=1)[0] in keep:
            continue
        try:
            # A symlink or a Windows junction (not a symlink to pathlib) is removed itself, never followed.
            if entry.is_symlink() or getattr(entry.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                os.unlink(entry)
            elif entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            failed += 1
    if not keep and not failed:
        try:
            path.rmdir()
        except OSError:
            failed += 1
    return failed


class OperatingMixin:
    def __init__(self, launch: dict[str, Any]):
        super().__init__(launch)
        self.config = policy.profile_config(self.config, self.profile)
        if launch.get("max_chars") is None and "max_chars" in self.config:
            self.max_chars = int(self.config["max_chars"])
        self.session_id = "manual"
        self.sessions = {"manual": {"pages": self.pages, "current": None, "downloads": self.downloads, "next_tab_seq": 0, "dialog_log": self.dialog_log, "new_pages": self.new_pages}}
        self.page_owners: dict[Any, str] = {}
        self.used_sessions: set[str] = set()
        self.noted_hosts: dict[str, set[str]] = {}
        self.session_counts: dict[str, dict[str, int]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.creating_session = False
        self._cmd_target_page: Any = None
        self._active_diagnostics: tuple[str, str, diagnostics.CommandDiagnostics] | None = None
        self._diagnostic_requests: dict[int, dict[str, Any]] = {}
        self.journal = evidence.Journal(self.paths.dir, self.config.get("evidence_max_bytes", evidence.DEFAULT_QUOTA))
        self._retention_due = 0.0  # on the daemon's clock; 0 runs it at the first turn of the serve loop

    def start_browser(self) -> None:
        super().start_browser()
        self.sessions["manual"].update(pages=self.pages, current=self.current)

    def _track_page(self, page: Any) -> None:
        if page in self.page_owners:
            return
        owner = self.session_id
        opener = page.opener() if hasattr(page, "opener") else None
        if opener is not None:
            owner = self.page_owners.get(opener, owner)
        elif not self.creating_session and self.current_cmd is None:
            owner = "manual"
        state = self.sessions.setdefault(owner, {"pages": [], "current": None, "downloads": [], "next_tab_seq": 0, "dialog_log": [], "new_pages": []})
        state["next_tab_seq"] = state.get("next_tab_seq", 0) + 1
        self.tab_ids[page] = f"t{state['next_tab_seq']}"
        previous, self.pages = self.pages, state["pages"]
        self.page_owners[page] = owner
        super()._track_page(page)
        self.pages = previous
        if state["current"] is None:
            state["current"] = page
            self._remember_current(owner, page)

    def _remember_current(self, owner: str, page: Any) -> None:
        """Move page to the end of the session's recently used tabs; closing its current tab falls back along this list."""
        recent = self.sessions[owner].setdefault("recent", [])
        if page in recent:
            recent.remove(page)
        recent.append(page)

    def _on_page(self, page: Any) -> None:
        self._track_page(page)
        owner = self.page_owners[page]
        explicit_tab = owner == self.session_id and self.current_cmd is not None and self.cmd_opts.get("tab") is not None
        if not explicit_tab:
            self.sessions[owner]["current"] = page
            self._remember_current(owner, page)
        if owner == self.session_id:
            if not explicit_tab:
                self.current = page
            if self.current_cmd:
                self.new_pages.append(page)

    def _on_page_closed(self, page: Any) -> None:
        owner = self.page_owners.pop(page, None)
        self.tab_ids.pop(page, None)
        if owner is None:
            return
        state = self.sessions[owner]
        if page in state["pages"]:
            state["pages"].remove(page)
        recent = state.setdefault("recent", [])
        if page in recent:
            recent.remove(page)
        if state["current"] is page:
            # The tab this session used before this one, not its newest tab: for a popup, usually the page that opened it.
            fallback = next((p for p in reversed(recent) if p in state["pages"]), None)
            if fallback is None and state["pages"]:
                fallback = state["pages"][-1]
            state["current"] = fallback
            if state["current"] is not None:
                self._remember_current(owner, state["current"])
        if owner == self.session_id:
            self.current = state["current"]
        self.served.pop(page, None)
        if hasattr(self, "table_rows"):
            self.table_rows.pop(page, None)
            self.table_row_epochs.pop(page, None)

    def _activate(self, sid: str, create_page: bool) -> None:
        self.sessions[self.session_id].update(pages=self.pages, current=self.current, downloads=self.downloads, dialog_log=self.dialog_log, new_pages=self.new_pages)
        state = self.sessions.setdefault(sid, {"pages": [], "current": None, "downloads": [], "next_tab_seq": 0, "dialog_log": [], "new_pages": []})
        state.setdefault("dialog_log", [])
        state.setdefault("new_pages", [])
        self.session_id = sid
        self.paths = common.ProfilePaths(self.profile, self.paths.root, sid)
        self.paths.workspace.mkdir(parents=True, exist_ok=True)
        self.pages, self.current = state["pages"], state["current"]
        self.downloads = state["downloads"]
        self.dialog_log = state["dialog_log"]
        self.new_pages = state["new_pages"]
        if create_page and self.current is not None:
            # A close or popup event from between commands can still be queued: deliver it, so this command (and its
            # tab-change check) sees the session's real current tab.
            self._pump_events(self.current)
            self._closed(self.current)
        if create_page and self.current is None:
            self.creating_session = True
            try:
                page = self.ctx.new_page()
                self._track_page(page)
                self.current = state["current"] = page
            finally:
                self.creating_session = False

    def _page_policy(self, args: dict[str, Any] | None = None, page: Any = None) -> dict[str, Any]:
        """The policy in force for a command's page: the profile's, with the `hosts` rule for the page's current host
        laid over it. The host is the one the browser reports for the top-level page. A command with no page, or
        with a --tab that does not resolve (refused later), gets the profile's own policy."""
        if not self.config.get("hosts"):
            return self.config
        if page is None:
            try:
                page = self.target_page(args) if (args or {}).get("tab") is not None else self.current
            except (ValueError, RuntimeError):
                page = None
        if page is None:
            return self.config
        host = self._page_host(page)
        return policy.for_host(self.config, host) if host else policy.most_restrictive(self.config)

    def _page_host(self, page: Any, depth: int = 0) -> str | None:
        """The host whose content a page shows, for host rules: the page's own; the host inside a blob: or
        filesystem: address; or, for a blank page that a site opened and wrote into, that opener's host. None when
        it cannot be told, which _page_policy answers with the tightest policy of the profile."""
        try:
            url = str(page.url or "")
        except Exception:  # noqa: BLE001
            return None
        if url.startswith(("blob:", "filesystem:")):
            url = url.split(":", 1)[1]
        try:
            host = urllib.parse.urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        if host:
            return host
        opener = None
        if depth < 5:
            try:
                opener = page.opener() if callable(getattr(page, "opener", None)) else None
            except Exception:  # noqa: BLE001
                opener = None
        return self._page_host(opener, depth + 1) if opener is not None else None

    def _host_policy_report(self) -> dict[str, Any]:
        """What `state` adds when the profile has host rules: the hosts that have one, and the policy in force on the
        current tab when a rule applies to it."""
        if not self.config.get("hosts"):
            return {}
        report: dict[str, Any] = {"host_rules": sorted(self.config["hosts"])}
        effective = self._page_policy({})
        if effective.get("_host_rule") or effective.get("_hostless"):
            level = effective.get("permission", "commit")
            report["page_policy"] = {"host": effective.get("_host_rule", ""), "permission": level,
                                     "eval": bool(effective.get("eval", True)) and level == "commit",
                                     "uploads": bool(effective.get("uploads", True))}
        return report

    def maintain(self) -> None:
        """Expire jobs even when the client disappeared. Retention runs separately, at most daily."""
        if self.jobs:
            now = common._now()
            for command_id, job in list(self.jobs.items()):
                if now >= job["deadline"]:
                    try:
                        self._end_pending(command_id, job, common.ERR_TIMEOUT)
                    except RuntimeError as exc:
                        # Keep the job for a retry if its terminal receipt could not be written.
                        self.dlog(f"could not expire {command_id}: {type(exc).__name__}")
        if not self.config.get("evidence_retention_days") or common._now() < self._retention_due:
            return
        self._retention_due = common._now() + RETENTION_INTERVAL
        try:
            removed = self.apply_retention()
            if any(removed.values()):
                self.dlog(f"retention removed {removed['receipts']} receipts, {removed['handoffs']} handoffs and {removed['files']} files")
        except Exception as exc:  # noqa: BLE001 - housekeeping is never worth the browser
            self.dlog(f"retention failed: {type(exc).__name__}")

    def apply_retention(self) -> dict[str, int]:
        """Delete evidence older than evidence_retention_days for every session of the profile: the receipts
        Journal.prune removes, the files named for them, and files that name no remaining receipt. What an explicit
        clear keeps stays here too: an unknown receipt that may record a write, an open handoff, and their files."""
        cutoff_time = common._wall() - self.config["evidence_retention_days"] * 86400
        cutoff = datetime.fromtimestamp(cutoff_time, timezone.utc).strftime(common.UTC_FORMAT)
        doomed, retained, handoffs = self.journal.prune(cutoff)
        root = self.paths.dir.resolve()
        workspaces = [root]
        sessions_dir = root / "sessions"
        try:
            # A session folder that is a symlink or a junction resolves to somewhere else, as every folder does when
            # `sessions` itself is one. Such a folder is skipped: retention never follows a link out of the profile.
            if sessions_dir.is_dir():
                workspaces += sorted(entry for entry in sessions_dir.iterdir() if entry.is_dir() and entry.resolve().parent == sessions_dir)
        except OSError:
            pass
        files = 0
        for workspace in workspaces:
            for folder in (workspace / "outputs", workspace / "shots"):
                files += _prune_old_evidence(folder, workspace, doomed, retained, cutoff_time)
            if workspace != root:
                files += _prune_stale_views(workspace, cutoff_time)
        return {"receipts": len(doomed), "handoffs": handoffs, "files": files}

    def _evidence_sessions(self) -> dict[str, Any]:
        """journal --sessions: who holds evidence in this profile. Receipts and files belong to the session that made
        them, and a session ID is what `--session` takes to read or clear them."""
        rows = self.journal.sessions()
        shown = []
        for row in rows[:SESSIONS_SHOWN]:
            workspace = common.ProfilePaths(self.profile, self.paths.root, row["session"]).workspace
            shown.append({**row, "session": common.sanitize_text(row["session"], 200, single_line=True),
                          "bytes": evidence.session_usage(self.paths.dir, workspace), "current": row["session"] == self.session_id})
        return {"profile": self.profile, "sessions": shown, "sessions_omitted": len(rows) - len(shown),
                "evidence_bytes": self.journal.usage(), "evidence_max_bytes": self.journal.quota,
                "evidence_retention_days": self.config.get("evidence_retention_days"),
                "note": common._hint("sessions_clear", self.profile)}

    def _check_tab_change(self, cmd: str, args: dict[str, Any]) -> None:
        """Refuse a command bound to a current tab this session has not seen since it changed: the old tab closed, or a
        page opened a new tab. Its refs, keys or navigation were meant for the tab the session last saw, and refs are
        numbered per tab, so an old ref can match an element here. Commands with --tab, TAB_CHANGE_EXEMPT and control
        verbs and `goto --new-tab` are never refused; a plain snapshot shows the new tab, which clears the refusal."""
        previous = self.sessions[self.session_id].get("seen_id", "")
        current = self._tab_id(self.current) if self.current is not None else ""
        if not previous or not current or current == previous or args.get("tab") is not None:
            return
        scoped_snapshot = cmd == "snapshot" and bool(args.get("ref"))  # its scope ref came from the old tab
        if cmd in policy.CONTROL or (cmd in TAB_CHANGE_EXEMPT and not scoped_snapshot) or (cmd == "goto" and args.get("new_tab")):
            return
        raise common._tag(ValueError(self._tab_change_text(previous) + " This session has not seen it, so nothing ran."), common.ERR_STALE_REF,
                          hint=common._hint("tab_changed", self.profile),
                          details={"previous_tab": previous, "previous_tab_open": self._tab_open(previous), "current_tab": current})

    def _tab_open(self, tab_id: str) -> bool:
        """Whether this session still has the tab: ids are never reused within a session."""
        return any(self._tab_id(p) == tab_id for p in self.pages)

    def _tab_change_text(self, previous: str) -> str:
        current = self._tab_id(self.current)
        if self._tab_open(previous):
            return f"Tab {current} became the current tab; {previous} is still open."
        return f"Tab {previous} closed, so {current} is the current tab now."

    def _note_seen(self, cmd: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        """Record the current tab as seen once a reply shows it: no --tab (for the tab verb, --tab names the tab it picks),
        and the reply's tab_id is the current tab. The reply's note says what changed when the tab seen before closed
        (tab --close, a popup that closed itself during a click) or when a snapshot shows a tab that became current
        unseen; a tab the command opened or picked needs none."""
        current = self._tab_id(self.current) if self.current is not None else ""
        if (args.get("tab") is not None and cmd != "tab") or not current or result.get("tab_id") != current:
            return
        state = self.sessions[self.session_id]
        previous, note = state.get("seen_id", ""), None
        if previous and previous != current:
            if not self._tab_open(previous):
                note = f"{self._tab_change_text(previous)} Use refs from this reply, not from {previous}."
            elif cmd == "snapshot":
                note = self._tab_change_text(previous)
        state["seen_id"] = current
        if note:
            result["note"] = f"{result['note']} {note}" if result.get("note") else note

    def _observe(self, kind: str, page: Any = None) -> None:
        super()._observe(kind, page)
        owner = self.page_owners.get(page, self.session_id)
        counts = self.session_counts.setdefault(owner, dict.fromkeys(self.telemetry, 0))
        counts[kind] += 1

    def _record_diagnostic(self, page: Any, kind: str, **fields: Any) -> None:
        active = self._active_diagnostics
        if active is None or self.page_owners.get(page) != active[0]:
            return
        recorder = active[2]
        if kind in {"console_error", "page_error"}:
            recorder.error(kind, fields.get("message", ""))

    def _diagnostic_request_started(self, page: Any, request: Any) -> None:
        active = self._active_diagnostics
        if active is None or self.page_owners.get(page) != active[0]:
            return
        recorder = active[2]
        index = recorder.request(getattr(request, "url", ""), getattr(request, "method", ""))
        if index is None:
            return
        # Keep a small request-object map only while the command or its own pending job is active.
        if len(self._diagnostic_requests) >= diagnostics.MAX_EVENTS * 2:
            self._diagnostic_requests.pop(next(iter(self._diagnostic_requests)))
        self._diagnostic_requests[id(request)] = {
            "session": active[0], "recorder": recorder, "index": index, "started": common._now(), "status": None,
        }

    def _diagnostic_response(self, page: Any, response: Any) -> None:
        active = self._active_diagnostics
        if active is None or self.page_owners.get(page) != active[0]:
            return
        request = getattr(response, "request", None)
        if callable(request):
            request = request()
        entry = self._diagnostic_requests.get(id(request)) if request is not None else None
        if entry is not None and entry["recorder"] is active[2]:
            try:
                entry["status"] = int(response.status)
                elapsed = max(0.0, common._now() - entry["started"])
                active[2].finish_request(entry["index"], status=entry["status"], duration_ms=elapsed * 1000)
            except (AttributeError, TypeError, ValueError):
                pass

    def _diagnostic_request_finished(self, page: Any, request: Any, failure: Any = None) -> None:
        entry = self._diagnostic_requests.pop(id(request), None)
        active = self._active_diagnostics
        if (entry is None or active is None or entry["recorder"] is not active[2]
                or entry["session"] != active[0] or self.page_owners.get(page) != active[0]):
            return
        elapsed = max(0.0, common._now() - entry["started"])
        active[2].finish_request(entry["index"], status=entry["status"], duration_ms=elapsed * 1000, failure=failure)

    def _release_diagnostic_requests(self, recorder: diagnostics.CommandDiagnostics) -> None:
        for key, entry in list(self._diagnostic_requests.items()):
            if entry["recorder"] is recorder:
                self._diagnostic_requests.pop(key, None)

    def _end_pending(self, command_id: str, job: dict[str, Any], reason: str) -> None:
        """Finish without running the checker. A checker can itself navigate or reload."""
        executed = bool(job.get("executed"))
        outcome = {"error_class": reason, "executed": executed, "pending": False}
        recorder = job.get("diagnostics_recorder")
        if isinstance(recorder, diagnostics.CommandDiagnostics):
            outcome["diagnostics"] = recorder.as_dict()
        self.journal.finish(command_id, "unknown" if executed else "failed", outcome)
        self._cleanup_pending_job(job)
        self.jobs.pop(command_id)

    def _cleanup_pending_job(self, job: dict[str, Any]) -> None:
        cleanup = job.get("cleanup")
        if callable(cleanup):
            try:
                cleanup()
            except Exception:
                pass
        recorder = job.get("diagnostics_recorder")
        if isinstance(recorder, diagnostics.CommandDiagnostics):
            self._release_diagnostic_requests(recorder)

    def _cleanup_expectation_specs(self, specs: list[dict[str, Any]]) -> None:
        cleanup = getattr(self, "_cleanup_expectation_watches", None)
        if callable(cleanup):
            try:
                cleanup(specs)
            except Exception:
                pass

    @staticmethod
    def _mark_diagnostics_untrusted(reply: dict[str, Any]) -> None:
        untrusted = reply.get("untrusted")
        if not isinstance(untrusted, list):
            untrusted = []
            reply["untrusted"] = untrusted
        if "diagnostics" not in untrusted:
            untrusted.append("diagnostics")

    def _start_trace(self, command: str) -> tuple[Any | None, str | None]:
        tracing = None
        try:
            tracing = self.ctx.tracing
            tracing.start(name="agent-browser", title=command, snapshots=False, screenshots=False,
                          sources=False, live=False)
            return tracing, None
        except Exception:  # noqa: BLE001 - tracing must never change the command outcome
            try:
                tracing.stop()
            except Exception:
                pass
            return None, "trace_unavailable"

    def _trace_output_dir(self) -> tuple[Path, Path]:
        workspace = self.paths.workspace.resolve()
        root = self.paths.dir.resolve()
        if not (workspace == root or workspace.parent == root / "sessions"):
            raise ValueError("trace_workspace")
        output_dir = self.paths.outputs
        output_dir.mkdir(parents=True, exist_ok=True)
        if output_dir.resolve() != workspace / "outputs":
            raise ValueError("trace_path")
        return output_dir, workspace

    def _finish_trace(self, tracing: Any, command_id: str) -> tuple[str | None, str | None]:
        stopped = False
        try:
            output_dir, workspace = self._trace_output_dir()
            with tempfile.TemporaryDirectory(prefix=f".{command_id}-trace-", dir=output_dir) as temporary:
                raw_path = Path(temporary) / "raw.zip"
                try:
                    tracing.stop(path=str(raw_path))
                    stopped = True
                    payload = diagnostics.sanitize_trace_archive(raw_path)
                finally:
                    # The unsanitized trace can contain page data. Remove it before quota checks or receipt return.
                    raw_path.unlink(missing_ok=True)
            # Remove the raw archive before accounting quota or leaving the evidence folder.
            self.journal.require_space(len(payload), workspace=self.paths.workspace)
            target = output_dir / f"{command_id}.trace.zip"
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(prefix=f".{command_id}.", suffix=".trace.tmp", dir=output_dir,
                                                 delete=False) as handle:
                    temporary_path = Path(handle.name)
                    handle.write(payload)
                    handle.flush()
                if target.exists():
                    raise FileExistsError("trace artifact already exists")
                os.replace(temporary_path, target)
                temporary_path = None
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
            return str(target), None
        except ValueError as exc:
            code = str(exc)
            return None, code if code in {"trace_too_large", "trace_invalid", "trace_empty"} else "trace_unavailable"
        except Exception:  # noqa: BLE001 - trace failures are metadata, not command failures
            return None, "trace_unavailable"
        finally:
            if not stopped:
                # Path setup or temporary-file creation can fail before stop(path=...) is attempted.
                # Stop without exporting so this trace cannot bleed into a later command or session.
                try:
                    tracing.stop()
                except Exception:
                    pass

    def _on_download(self, download: Any, page: Any = None) -> None:
        owner = self.page_owners.get(page, self.session_id)
        previous, self.downloads = self.downloads, self.sessions[owner]["downloads"]
        try:
            super()._on_download(download, page)
        finally:
            self.downloads = previous

    def _on_dialog(self, dialog: Any) -> None:
        dialog_page = getattr(dialog, "page", None)
        owner = self.page_owners.get(dialog_page, self.session_id)
        same_target = (dialog_page is None or self._cmd_target_page is None or
                       dialog_page is self._cmd_target_page or dialog_page in self.new_pages)
        if owner == self.session_id and same_target:
            return super()._on_dialog(dialog)
        kind = getattr(dialog, "type", "confirm")
        if kind == "alert":
            dialog.accept()
        else:
            dialog.dismiss()
        notices = self.sessions[owner].setdefault("dialogs", [])
        notices.append({"type": kind, "handled": "accepted" if kind == "alert" else "dismissed", "background": True})
        del notices[:-20]

    def _capture(self, command_id: str, when: str, page: Any = None) -> str:
        target = page if page is not None else self.page()
        self.paths.shots.mkdir(parents=True, exist_ok=True)
        path = self.paths.shots / f"{command_id}-{when}.png"
        target.screenshot(path=str(path), mask=self._secret_masks(target))
        return str(path)

    def _secret_masks(self, page: Any) -> list[Any]:
        """What a screenshot blacks out. Each frame's editable controls are inspected in one round trip: one per
        control took 11 s on a form with 800 inputs, twice per commit. A control that is secret or cannot be
        inspected is masked, and so is every control of a frame whose inspection fails."""
        from .daemon import SECRET_ALL_JS
        masks = []
        for frame in page.frames:
            # The broad selector also covers sign-in controls before labels settle.
            masks.append(frame.locator('input[type="password"],input[autocomplete="one-time-code"],input[name*="password" i],input[name*="token" i]'))
            candidates = frame.locator(
                'input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="reset"]):'
                'not([type="checkbox"]):not([type="radio"]),textarea,[contenteditable]'
            )
            try:
                infos = candidates.evaluate_all(SECRET_ALL_JS)
            except Exception:  # noqa: BLE001 - a navigating or detached frame: none of its controls is confirmed clear
                infos = None
            if not isinstance(infos, list):
                masks.append(candidates)
                continue
            for index, info in enumerate(infos):
                if not isinstance(info, dict) or self._verdict(page, info, page.url) != "clear":
                    masks.append(candidates.nth(index))
        return masks

    def h_ping(self, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        result = super().h_ping(args, timeout)
        if not args.get("_session_id"):
            extra_tabs = []
            for sid, state in self.sessions.items():
                if sid == self.session_id:
                    continue
                for idx, page in enumerate((p for p in state.get("pages", []) if not getattr(p, "closed", False)), start=1):
                    extra_tabs.append({
                        "id": self._tab_id(page),
                        "index": idx,
                        "session": sid,
                        "url": common.redact_url(page.url),
                        "title": common.sanitize_text(self._safe_title(page), cap=120),
                    })
            if extra_tabs:
                result["tabs"] = list(result["tabs"]) + extra_tabs
                if result.get("url") in (None, "", "about:blank"):
                    result["url"] = extra_tabs[0]["url"]
                    result["title"] = extra_tabs[0]["title"]
        return result

    def dispatch(self, cmd: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        args = dict(args)
        request_started = common._now()
        self.last_activity = request_started  # every request counts toward the idle timer, poll and wait included
        operation = str(args.get("operation") or "") if cmd == "commit" else cmd
        enforce_action_deadline = operation in ACTION_DEADLINE_COMMANDS
        # Only the commit operation below declares a commit. A caller's own _commit would pass
        # the verb gates in policy.authorize and turn a recipe preview into a submission.
        args.pop("_commit", None)
        raw_session = args.get("_session_id")
        sid = common.session_identity(raw_session or "manual")
        self._activate(sid, cmd not in policy.CONTROL)
        if cmd not in {"ping", "poll", "state", "journal"}:
            self.used_sessions.add(sid)
        if cmd == "poll":
            return self._poll(args)
        if cmd == "commit":
            cmd = str(args.pop("operation", ""))
            if cmd not in {"click", "fill", "type", "press", "select", "check", "uncheck", "upload", "fill-form", "batch", "api", "run", "journal", "state"}:
                raise common._tag(ValueError("Unsupported commit operation."), common.ERR_USAGE)
            args["_commit"] = True
        trace_requested = args.get("trace", False)
        if type(trace_requested) is not bool:
            raise common._tag(ValueError("trace must be a boolean."), common.ERR_USAGE)
        if trace_requested and cmd not in diagnostics.TRACE_COMMANDS:
            raise common._tag(ValueError("Tracing is supported only for synchronous browser commands."), common.ERR_USAGE)
        command_id = secrets.token_hex(16)
        before = dict(self.session_counts.get(sid, dict.fromkeys(self.telemetry, 0)))
        record_receipt = not (cmd in {"ping", "state", "journal"} and not args.get("resolve") and not args.get("clear"))
        recorder = diagnostics.CommandDiagnostics() if record_receipt else None
        previous_diagnostics = self._active_diagnostics
        trace_context = None
        trace_file = trace_error = None
        specs: list[dict[str, Any]] = []
        if record_receipt:
            self.journal.start(command_id, sid, ("commit " if args.get("_commit") else "") + cmd, args, self.current.url if self.current else "")
        executed, screenshots = False, []
        self.action_attempted = False
        expectation_deadline = request_started + timeout if enforce_action_deadline else common._now() + timeout

        def action_timeout(phase: str) -> float:
            if not enforce_action_deadline:
                return timeout
            remaining = expectation_deadline - common._now()
            if remaining <= 0:
                raise common._tag(RuntimeError(f"The action deadline expired during {phase}; no browser action was attempted."),
                                  common.ERR_TIMEOUT, details={"executed": False})
            return min(timeout, remaining)

        try:
            # Control verbs act on the session, not on a page, so a host rule never applies to them.
            mutating = policy.authorize(self.config if cmd in policy.CONTROL else self._page_policy(args), cmd, args)
            if args.get("expect") and cmd in {"run", "wait"}:
                raise common._tag(ValueError("Recipes and wait have their own verification conditions; --expect applies to ordinary actions and API calls."), common.ERR_USAGE)
            self._check_tab_change(cmd, args)
            # journal and state write only SQLite rows (a clear, a handoff resolution), so they work at quota.
            if mutating and cmd not in {"journal", "state"}:
                self.journal.require_space(workspace=self.paths.workspace)
            if cmd == "goto":
                args["url"] = common._check_url(args.get("url", ""), self.paths, self.config)
            if cmd == "upload":
                args["files"] = [str(self._api_path(str(path), args)) for path in args.get("files", [])]
            target_page = self.target_page(args) if args.get("tab") is not None else self.current
            # stop closes every tab of this session, so each tab's beforeunload is this command's to answer.
            self._cmd_target_page = None if cmd == "stop" else target_page
            if args.get("_commit") and target_page and cmd not in {"journal", "state"}:
                action_timeout("before commit capture")
                screenshots.append(self._capture(command_id, "before", target_page))
                action_timeout("commit capture")
            args["_command_id"] = command_id
            args["_deadline"] = expectation_deadline
            if args.get("expect"):
                specs = self._expect_specs(args.get("expect") or [], target_page or self.page(), deadline=expectation_deadline)
                action_timeout("expectation preflight")
            expected_page = target_page
            expected_url = expected_page.url if expected_page else ""
            # The commit screenshot and the expectation baselines talk to the browser, which can deliver a close or
            # popup event that moves the current tab after the check above: check again before the command acts.
            self._check_tab_change(cmd, args)
            if recorder is not None:
                self._active_diagnostics = (sid, command_id, recorder)
            if trace_requested:
                trace_context, trace_error = self._start_trace(cmd)
            try:
                if cmd == "wait" and args.get("_cooperative"):
                    # Not BrowserEngine.dispatch, so its guard and busy marker are applied here. The polls that
                    # follow are control requests: a pending wait is not busy.
                    self._enforce_allowlist(cmd, args)
                    self._begin(cmd, args)
                    try:
                        result = self._wait_job(command_id, args, timeout)
                    finally:
                        self._end()
                else:
                    result = super().dispatch(cmd, args, action_timeout("browser action"))
                    executed = self.action_attempted
            finally:
                # Stop before _verify_result so the trace covers only the synchronous handler dispatch.
                if trace_context is not None:
                    trace_file, trace_error = self._finish_trace(trace_context, command_id)
            result["executed"] = executed
            if specs:
                result = self._verify_result(command_id, result, specs, expected_page, expected_url, expectation_deadline, args)
            self._note_seen(cmd, args, result)
            result.update(command_id=command_id, session_id=sid, contract_version=common.CONTRACT_VERSION)
            observed = {k: self.session_counts.get(sid, {}).get(k, 0) - v for k, v in before.items()
                        if self.session_counts.get(sid, {}).get(k, 0) - v > 0}
            if observed:
                result["observed"] = observed
            else:
                result.pop("observed", None)
            after_page = self.target_page(args) if args.get("tab") is not None and self.pages else self.current
            if args.get("_commit") and after_page and cmd not in {"journal", "state"}:
                screenshots.append(self._capture(command_id, "after", after_page))
                result["screenshots"] = screenshots
            result["executed"] = executed
            host_page = after_page or self.current
            host = (urllib.parse.urlsplit(host_page.url).hostname or "").lower() if host_page else ""
            noted = self.noted_hosts.setdefault(sid, set())
            if (host == "service-now.com" or host.endswith(".service-now.com")) and host not in noted:
                result["site_notes"] = ["ServiceNow: use the classic record form for sn/add-work-note; verify Number before committing. Preview with run, submit with commit run, and inspect its receipt before any retry. Never enter sign-in credentials."]
                noted.add(host)
            if recorder is not None:
                result["diagnostics"] = recorder.as_dict()
            if trace_file:
                result["trace_file"] = trace_file
            if trace_error:
                result["trace_error"] = trace_error
            if result.get("pending") and command_id in self.jobs:
                # Polls produce fresh replies. Keep evidence captured once by this dispatch.
                keys = ("screenshots", "trace_file", "trace_error", "site_notes")
                self.jobs[command_id].update(before_counts=before, diagnostics_recorder=recorder,
                                             evidence={key: result[key] for key in keys if key in result})
            # A handoff finishes this command; its handoff row, not the receipt, carries the open human action.
            # The reply stays pending: true with status needs_human, which tells callers to stop polling.
            needs_human = result.get("status") == "needs_human"
            status = "unknown" if result.get("write_outcome") == "unknown" else "needs_human" if needs_human else "pending" if result.get("pending") else "completed"
            if record_receipt:
                self.journal.finish(command_id, status, {**result, "pending": False} if needs_human else result)
            if recorder is not None:
                summary = recorder.summary()
                if summary["event_count"] > 0 or summary["dropped"] > 0:
                    result["diagnostics"] = summary
                    self._mark_diagnostics_untrusted(result)
                else:
                    result.pop("diagnostics", None)
            if "snapshot" in result:
                result["snapshot"] = result.pop("snapshot")
            return result
        except Exception as exc:
            executed = executed or self.action_attempted or bool(getattr(exc, "executed", False))
            job = self.jobs.pop(command_id, None)
            if job is not None:
                self._cleanup_pending_job(job)
            elif specs:
                self._cleanup_expectation_specs(specs)
            if recorder is not None:
                self._release_diagnostic_requests(recorder)
            if record_receipt:
                outcome = {
                    "error_class": getattr(exc, "error_class", "daemon"), "executed": executed, "screenshots": screenshots,
                    "completed_fields": (getattr(exc, "details", None) or {}).get("completed_fields", [])}
                if "completed_steps" in (getattr(exc, "details", None) or {}):
                    outcome["completed_steps"] = exc.details["completed_steps"]
                if recorder is not None:
                    outcome["diagnostics"] = recorder.as_dict()
                if trace_file:
                    outcome["trace_file"] = trace_file
                if trace_error:
                    outcome["trace_error"] = trace_error
                self.journal.finish(command_id, "unknown" if executed else "failed", outcome)
            details = dict(getattr(exc, "details", None) or {})
            details["executed"] = executed
            if recorder is not None:
                summary = recorder.summary()
                if summary["event_count"] > 0 or summary["dropped"] > 0:
                    details["diagnostics"] = summary
            if trace_file:
                details["trace_file"] = trace_file
            if trace_error:
                details["trace_error"] = trace_error
            if record_receipt:  # ping and plain state/journal reads write no receipt to point at
                details.update(command_id=command_id, receipt="state --command " + command_id)
            exc.details = details
            raise
        finally:
            self.last_activity = common._now()  # a long command must not end with the idle timer already expired
            self._cmd_target_page = None
            self.watching = []  # a pending job keeps its own response matchers
            self._active_diagnostics = previous_diagnostics
            if recorder is not None and command_id not in self.jobs:
                self._release_diagnostic_requests(recorder)
            if self.current is not None and self.current in self.pages:
                # Handlers move self.current; the saved state and the recently-used order follow it.
                self.sessions[sid]["current"] = self.current
                self._remember_current(sid, self.current)

    def _wait_job(self, command_id: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        conditions = args.get("conditions") or {k: args[k] for k in ("seconds", "url_contains", "signed_in", "text", "ref", "selector", "gone", "text_gone")
                                                if args.get(k) not in (None, "", 0)}
        if not conditions:
            raise common._tag(ValueError("wait needs a condition."), common.ERR_USAGE)
        started = common._now()
        active = self._active_diagnostics
        self.jobs[command_id] = {"session": self.session_id, "page": self.target_page(args), "conditions": conditions, "executed": False,
                                "started": started, "deadline": args.get("_deadline", started + timeout), "max_bytes": args.get("max_bytes"),
                                "no_snapshot": bool(args.get("no_snapshot")), "find": args.get("find"),
                                "diagnostics_recorder": active[2] if active and active[0] == self.session_id else None}
        return self._poll({"command_id": command_id})

    def _poll(self, args: dict[str, Any]) -> dict[str, Any]:
        command_id = str(args.get("command_id") or "")
        job = self.jobs.get(command_id)
        if job is None:
            # Maintenance can beat the final poll. Recover the timeout from this session's receipt.
            row = evidence.read_receipt(self.paths.dir, self.session_id, command_id)
            if row and row["status"] in {"failed", "unknown"}:
                outcome = json.loads(row["outcome"] or "{}")
                if outcome.get("error_class") == common.ERR_TIMEOUT:
                    details = {"command_id": command_id, "executed": bool(outcome.get("executed")),
                               "receipt": "state --command " + command_id}
                    if "expectations" in outcome:
                        details["expectations"] = outcome["expectations"]
                    if row["verb"] == "wait":
                        raise common._tag(RuntimeError("Wait deadline expired; the command was not replayed."), common.ERR_TIMEOUT,
                                          hint=common._hint("wait_timeout", self.profile), details=details)
                    raise common._tag(RuntimeError("Deadline expired. Inspect the receipt before retrying. Do not replay an uncertain write."),
                                      common.ERR_TIMEOUT, hint=common._hint("inspect_receipt", self.profile), details=details)
        if job is None or job["session"] != self.session_id:
            raise common._tag(ValueError("Pending operation not found for this session; inspect its journal receipt."), common.ERR_NOT_FOUND)
        previous_diagnostics = self._active_diagnostics
        recorder = job.get("diagnostics_recorder")
        if isinstance(recorder, diagnostics.CommandDiagnostics):
            self._active_diagnostics = (job["session"], command_id, recorder)
        try:
            if "checker" in job:
                reply = job["checker"]()
            else:
                reply = self._poll_wait(command_id, job)
            reply.update(job.get("evidence", {}))
            if isinstance(recorder, diagnostics.CommandDiagnostics):
                reply["diagnostics"] = recorder.as_dict()
            if "before_counts" in job:
                observed = {k: self.session_counts.get(self.session_id, {}).get(k, 0) - v for k, v in job["before_counts"].items()
                            if self.session_counts.get(self.session_id, {}).get(k, 0) - v > 0}
                if observed:
                    reply["observed"] = observed
                else:
                    reply.pop("observed", None)
                if command_id in self.jobs:
                    if isinstance(recorder, diagnostics.CommandDiagnostics):
                        self.journal.finish(command_id, "pending", reply)
                else:
                    self.journal.finish(command_id, "unknown" if reply.get("write_outcome") == "unknown" else "completed", reply)
            if isinstance(recorder, diagnostics.CommandDiagnostics):
                summary = recorder.summary()
                if summary["event_count"] > 0 or summary["dropped"] > 0:
                    reply["diagnostics"] = summary
                    self._mark_diagnostics_untrusted(reply)
                else:
                    reply.pop("diagnostics", None)
            return reply
        except Exception as exc:
            removed = self.jobs.pop(command_id, None)
            if removed is not None:
                self._cleanup_pending_job(removed)
            # A poll observes the original job. A different command may have set
            # action_attempted since it started; that is not this job's execution.
            executed = bool(job.get("executed"))
            outcome = {
                "error_class": getattr(exc, "error_class", "verification_unavailable"),
                "executed": executed, "pending": False}
            if isinstance(recorder, diagnostics.CommandDiagnostics):
                outcome["diagnostics"] = recorder.as_dict()
            self.journal.finish(command_id, "unknown" if executed else "failed", outcome)
            details = dict(getattr(exc, "details", None) or {})
            details.update(command_id=command_id, executed=executed, receipt="state --command " + command_id)
            if isinstance(recorder, diagnostics.CommandDiagnostics):
                summary = recorder.summary()
                if summary["event_count"] > 0 or summary["dropped"] > 0:
                    details["diagnostics"] = summary
            exc.details = details
            raise
        finally:
            self._active_diagnostics = previous_diagnostics
            if command_id not in self.jobs and isinstance(recorder, diagnostics.CommandDiagnostics):
                self._release_diagnostic_requests(recorder)

    def _poll_wait(self, command_id: str, job: dict[str, Any]) -> dict[str, Any]:
        def require_time() -> None:
            if common._now() >= job["deadline"]:
                raise common._tag(RuntimeError("Wait deadline expired; the command was not replayed."), common.ERR_TIMEOUT,
                                  hint=common._hint("wait_timeout", self.profile))

        require_time()
        page, satisfied = job["page"], []
        for key, value in job["conditions"].items():
            if key == "seconds": ok = common._now() - job["started"] >= float(value)
            elif key == "url_contains": ok = str(value).lower() in page.url.lower()
            elif key == "signed_in": ok = self._signed_in(page, str(value))
            elif key == "text": ok = self._page_has_text(page, str(value))
            elif key == "ref":
                try:
                    ok = self.resolve(page, str(value)).is_visible()
                except ValueError as exc:
                    if getattr(exc, "error_class", None) == common.ERR_VALIDATION:
                        raise
                    ok = False
            elif key == "selector":
                ok = False
                for scope in (page, *page.frames):
                    try:
                        loc = scope.locator(str(value))
                        if loc.count() > 0 and loc.first.is_visible():
                            ok = True
                            break
                    except Exception as exc:
                        classified = self._classify(exc, f"selector {value!r}")
                        if getattr(classified, "error_class", None) in {common.ERR_VALIDATION, common.ERR_BROWSER_CLOSED}:
                            raise classified from exc
            elif key == "gone":
                gone = self._gone(page, str(value))
                job["gone_seen"] = bool(job.get("gone_seen")) or gone is False
                ok = gone is True
            elif key == "text_gone":
                ok = self._text_absent(page, str(value)) is True
            else: raise common._tag(ValueError("Unknown wait condition."), common.ERR_USAGE)
            if ok: satisfied.append(key)
        # Conditions can themselves take time. Success must have been observed
        # before the original deadline, including after another session ran.
        require_time()
        result = {"command_id": command_id, "session_id": self.session_id, "contract_version": common.CONTRACT_VERSION}
        if len(satisfied) == len(job["conditions"]):
            loading = self._settle(page, cap=2.0)
            if job.get("no_snapshot"):
                result.update(self.brief_envelope(page, loading=loading))
            else:
                result.update(self.snap_envelope(page, find=job.get("find"), loading=loading,
                                                 max_bytes=job.get("max_bytes") or common.DEFAULT_MAX_BYTES))
            result.update(pending=False, satisfied=satisfied, waited_s=round(common._now() - job["started"], 2))
            if "gone" in job["conditions"]:
                # False: the target was never visible during this wait. It may have gone before the wait began, or the
                # ref or selector never matched anything.
                result["gone_seen"] = bool(job.get("gone_seen"))
            self.jobs.pop(command_id)
            self.journal.finish(command_id, "completed", result)
        else:
            result.update(pending=True, satisfied=satisfied)
        return result

    def _closed(self, page: Any) -> bool:
        if page in self.pages and callable(getattr(page, "is_closed", None)) and page.is_closed():
            self._on_page_closed(page)  # closed before its close event reached the handlers
        return page not in self.pages

    def h_stop(self, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        if args.get("all"):
            return super().h_stop(args, timeout)
        pages = list(self.pages)
        # A prompt that arrives after stop returns is answered between commands, where a beforeunload is accepted,
        # so a slow tab may use the whole stop deadline.
        deadline = common._now() + max(STOP_TAB_WAIT, timeout - 1.0)
        for page in pages:
            answered = len(self.unsaved_pages)
            try:
                page.close(run_before_unload=True)
            except Exception as exc:  # noqa: BLE001
                if not self._closed(page):
                    failure = self._classify(exc, "stop")
                    failure.executed = any(p not in self.pages for p in pages)  # type: ignore[attr-defined]
                    raise failure from exc
            # close() returns before the tab is gone: wait for this tab's own answer, closed or its beforeunload dismissed.
            # A dismissal naming no tab ends only the wait it arrived in, so later tabs still get time to close.
            self._drain_events(page, max(STOP_TAB_WAIT, deadline - common._now()),
                               until=lambda page=page, answered=answered: self._closed(page) or page in self.unsaved_pages
                               or None in self.unsaved_pages[answered:])
        # A dismissal without a page cannot be matched to its tab, so every tab still open is kept.
        kept = [p for p in pages if not self._closed(p) and (p in self.unsaved_pages or None in self.unsaved_pages)]
        if kept:
            closed = sum(p not in self.pages for p in pages)
            exc = common._tag(ValueError("Tabs with unsaved edits were kept open, so this session was not released."), common.ERR_UNSAVED,
                              hint=common._hint("unsaved_changes", self.profile),
                              details={"tabs": [self._tab_id(p) for p in kept], "closed": closed, "dialogs": self._take_dialogs()[-5:]})
            exc.executed = closed > 0  # type: ignore[attr-defined]  # the clean tabs are already closed
            raise exc
        self.used_sessions.discard(self.session_id)
        self.sessions[self.session_id]["seen_id"] = ""  # released: its next tab is a fresh start, not a change
        for command_id, job in list(self.jobs.items()):
            if job["session"] == self.session_id:
                self._end_pending(command_id, job, "session_released")
        if not self.used_sessions:
            self._mark_stop("stop")
        result = {"released": self.session_id, "stopped": True, "stopping": self.stop_reason is not None}
        if self.dialog_log:  # the beforeunload prompts --discard-changes accepted belong to this reply, not a later command
            result["dialogs"] = self._take_dialogs()
        return result

    def h_state(self, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        if args.get("resolve") and not args.get("handoff_id"):
            raise common._tag(ValueError("Resolving a handoff requires its ID and explicit human completion."), common.ERR_USAGE)
        handoffs = self.journal.handoffs(self.session_id, args.get("handoff_id"))
        if args.get("handoff_id") and not handoffs:
            raise common._tag(ValueError("No handoff with that ID in this session."), common.ERR_NOT_FOUND, hint=common._hint("handoff_not_found", self.profile))
        signed_in: dict[str, bool] = {}  # one page check per host, however many handoffs wait on it
        for item in handoffs:
            if item["status"] != "needs_human":
                continue
            condition = json.loads(item["condition"])
            host = condition.get("signed_in")
            navigated = not condition.get("require_navigation") or self.current and self.nav_counts.get(self.current.main_frame, 0) > condition.get("navigation", 0)
            observed = False
            if self.current and host and navigated:
                if host not in signed_in:
                    signed_in[host] = self._signed_in(self.current, host)
                observed = signed_in[host]
            if args.get("resolve") and condition and not observed:
                raise common._tag(ValueError("The handoff completion condition has not been observed. Complete the human action and poll its state."), common.ERR_GUARDED)
            if args.get("resolve") or observed:
                self.journal.resolve_handoff(self.session_id, item["id"])
                item["status"] = "resolved"
        # Handoffs and the command page share the inspection budget; handoffs get at most half,
        # open ones first, so retry loops cannot grow the reply.
        shown, used = [], 0
        for item in sorted(handoffs, key=lambda h: h["status"] != "needs_human"):
            size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
            if shown and used + size > evidence.INSPECTION_BUDGET // 2:
                break
            shown.append(item)
            used += size
        command_page = self.journal.page(self.session_id, args.get("command_id"), int(args.get("offset", 0)), evidence.INSPECTION_BUDGET - used)
        return {"profile": self.profile, "session_id": self.session_id, "tabs": self._tabs(),
                "commands": command_page["commands"], "command_next_offset": command_page["next_offset"],
                "handoffs": shown, "handoffs_omitted": len(handoffs) - len(shown),
                "evidence_bytes": self.journal.usage(), "evidence_max_bytes": self.journal.quota,
                "background_dialogs": self.sessions[self.session_id].get("dialogs", []),
                "permission": self.config.get("permission", "commit"), "eval": self.config.get("eval", True) and self.config.get("permission", "commit") == "commit",
                **self._host_policy_report()}

    def h_journal(self, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        if args.get("sessions"):
            if args.get("clear") or args.get("include_unknown") or args.get("command_id") or args.get("handoff_id"):
                raise common._tag(ValueError("--sessions lists every session; it takes no --command, --handoff or --clear."), common.ERR_USAGE)
            return self._evidence_sessions()
        if args.get("include_unknown") and not args.get("clear"):
            raise common._tag(ValueError("--include-unknown applies only to commit journal --clear."), common.ERR_USAGE)
        if not args.get("clear"):
            return self.journal.page(self.session_id, args.get("command_id"), int(args.get("offset", 0)))
        # A linked workspace or evidence folder could point the purge at another session's evidence or the browser profile.
        root, workspace = self.paths.dir.resolve(), self.paths.workspace.resolve()
        targets = [target.resolve() for target in (self.paths.outputs, self.paths.shots)]
        if not (workspace == root or workspace.parent == root / "sessions") or targets != [workspace / "outputs", workspace / "shots"]:
            raise common._tag(ValueError("Unsafe evidence path."), common.ERR_GUARDED)
        self.action_attempted = True
        # An abandoned job's receipt is finished, not dropped: a job that ran leaves an unknown receipt the clear keeps.
        for command_id, job in list(self.jobs.items()):
            if job["session"] == self.session_id:
                self._end_pending(command_id, job, "cleared")
        result, retained = self.journal.clear(self.session_id, args.get("_command_id", ""), bool(args.get("include_unknown")))
        # The rows are gone now, so a file that cannot be removed is reported, not raised; a later clear retries it.
        failed = sum(_purge_evidence_dir(resolved, retained) for resolved in targets)
        for leftover in (self.paths.workspace / "last_output.json", *self.paths.workspace.glob("last_snapshot*.txt")):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                failed += 1
        notes = []
        if result["retained_commands"] or result["retained_handoffs"]:
            notes.append(common._hint("clear_retained", self.profile))
        if failed:
            result["files_not_removed"] = failed
            notes.append(common._hint("clear_files_left", self.profile))
        if notes:
            result["note"] = " ".join(notes)
        return result

    def h_needs_human(self, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        condition = args.get("condition") or {}
        if not isinstance(condition, dict) or set(condition) - {"signed_in"} or any(not isinstance(v, str) or not v or len(v) > 253 for v in condition.values()):
            raise common._tag(ValueError("Human handoff supports an optional signed_in host condition."), common.ERR_VALIDATION)
        handoff_id = self.open_handoff(str(args.get("reason") or "Human action required"), condition)
        return {"status": "needs_human", "handoff_id": handoff_id, "pending": True}

    def open_handoff(self, reason: str, condition: dict[str, Any]) -> str:
        """The one way to ask the human. An identical open handoff is reused, and only a new one takes focus,
        so a retry loop neither adds rows nor keeps stealing the window."""
        handoff_id, created = self.journal.open_handoff(self.session_id, reason, condition)
        if created:
            from .session import focus_window
            focus_window(self.paths)
        return handoff_id

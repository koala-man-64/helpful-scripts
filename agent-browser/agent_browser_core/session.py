from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from . import common as core_common, daemon as core_daemon, policy as core_policy


def _write_json_atomic(path: Path, data: dict[str, Any], *, compact: bool = False) -> None:
    """Atomic write, owner-only on POSIX (the session file carries the daemon token); on Windows it inherits the folder's ACL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not core_common._is_windows():
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    tmp = path.with_suffix(path.suffix + "." + secrets.token_hex(8) + ".tmp")
    write_lock = None
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=not compact, indent=None if compact else 1,
                                    separators=(",", ":") if compact else None))
        deadline = core_common._now() + 2
        while write_lock is None:
            write_lock = core_common._try_lock(path.with_suffix(path.suffix + ".write.lock"))
            if write_lock is None:
                if core_common._now() >= deadline:
                    raise OSError("Timed out preserving the latest output pointer.")
                core_common._sleep(.02)
        while True:
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if core_common._now() >= deadline:
                    raise
                core_common._sleep(.02)
    finally:
        core_common._release_lock(write_lock)
        tmp.unlink(missing_ok=True)


def _read_session(paths: core_common.ProfilePaths) -> dict[str, Any] | None:
    try:
        data = json.loads(paths.session.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("port") and data.get("token") else None


def _discard_launch(path: Path, token: str) -> None:
    """Delete the launch record (it carries the daemon token) while it is still the one written with `token`.

    Concurrent starts share launch.json, so neither a failed start nor the daemon that won the lock
    deletes a record another start wrote for its own daemon.
    """
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(record, dict) and record.get("token") == token:
            path.unlink()
    except (OSError, ValueError):
        pass


def _ping(session: dict[str, Any], timeout: float = core_common.PING_TIMEOUT) -> dict[str, Any] | None:
    try:
        # A ping does no browser work, so its whole deadline is the wait for the daemon to pick it up.
        return _request(session, "ping", {}, timeout=0.0, grace=0.0, queue_wait=timeout)
    except (RuntimeError, ValueError, OSError) as exc:
        if getattr(exc, "error_class", None) == "protocol_mismatch":
            raise
        return None


def _recorded_pid(session: dict[str, Any] | None) -> int:
    pid = (session or {}).get("pid")
    return pid if type(pid) is int else 0


def _transport_state(paths: core_common.ProfilePaths) -> tuple[str, dict[str, Any] | None]:
    """Locate a recorded endpoint; the command itself establishes responsiveness."""
    session = _read_session(paths)
    held = core_common._lock_in_use(paths.lock, _recorded_pid(session)) if paths.lock.exists() else False
    if held:
        if session is None:
            return "starting", None
        if session.get("protocol_version") != core_common.PROTOCOL_VERSION:
            return "incompatible", session
        return "running", session
    if session is not None:
        return "stale", session
    return "none", None


def _busy_record(session: dict[str, Any]) -> dict[str, Any] | None:
    """The request the daemon published as in flight, while it is still inside that request's own deadline."""
    busy = session.get("busy")
    if not isinstance(busy, dict) or not isinstance(busy.get("until"), str):
        return None
    try:
        until = datetime.strptime(busy["until"], core_common.UTC_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return busy if datetime.now(timezone.utc) <= until else None


def _liveness(paths: core_common.ProfilePaths) -> tuple[str, dict[str, Any] | None]:
    """Health observation for status/doctor, separate from command dispatch.

    One daemon serves a profile serially, so a ping queued behind another session's long command
    misses its deadline. The published in-flight request tells that `busy` daemon from a hung one.
    """
    state, session = _transport_state(paths)
    if state != "running":
        return state, session
    try:
        if _ping(session) is not None:
            return "running", session
    except RuntimeError as exc:
        if getattr(exc, "error_class", None) == "protocol_mismatch":
            return "incompatible", session
        raise
    # The command holding the daemon may have started after the first read, or finished during the ping.
    for record in (_read_session(paths) or session, session):
        if _busy_record(record):
            return "busy", record
    return "unresponsive", session


def _running_profiles() -> list[str]:
    root = core_common._home() / "profiles"
    if not root.is_dir():
        return []
    names = []
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and core_common.PROFILE_RE.match(entry.name) and entry.name not in core_common.RESERVED_PROFILES:
            lock = entry / "session.lock"
            record = core_common.ProfilePaths(entry.name, root.parent)
            if lock.exists() and record.session.is_file() and core_common._lock_in_use(lock, _recorded_pid(_read_session(record))):
                names.append(entry.name)
    return names


def _resolve_profile(explicit: str | None, sticky: bool = True) -> str:
    if explicit:
        profile = core_common._validate_profile(explicit)
    else:
        env = os.getenv("AGENT_BROWSER_PROFILE")
        profile = core_common._validate_profile(env) if env else core_common.DEFAULT_PROFILE
    if profile == core_common.INTERNAL_DATA_PROFILE:
        raise core_common._tag(ValueError("The _doctor profile is reserved for internal diagnostics."), core_common.ERR_VALIDATION)
    return profile


def _request(session: dict[str, Any], cmd: str, args: dict[str, Any], timeout: float, grace: float = core_common.CLIENT_GRACE,
             queue_wait: float = core_common.QUEUE_WAIT) -> dict[str, Any]:
    """One request; the daemon may start it up to `queue_wait` after sending, then it keeps its full timeout and grace."""
    patience = queue_wait + timeout + grace
    # Health probes describe the whole profile, even when the caller has an ambient agent session.
    session_id = None if cmd == "ping" and not args.get("_session_id") else core_common.session_identity(args.get("_session_id"))
    payload = json.dumps({"token": session["token"], "cmd": cmd, "args": args, "timeout": timeout, "start_by": core_common._wall() + queue_wait,
                          "protocol_version": core_common.PROTOCOL_VERSION, "session_id": session_id}) + "\n"
    try:
        with socket.create_connection(("127.0.0.1", int(session["port"])), timeout=3.0) as sock:
            sock.settimeout(patience)
            sock.sendall(payload.encode("utf-8"))
            with sock.makefile("rb") as reader:
                line = reader.readline()
    except socket.timeout as exc:
        profile = session.get("profile", core_common.DEFAULT_PROFILE)
        if cmd == "ping":  # a health probe does no browser work, so nothing can have run
            raise core_common._tag(RuntimeError(f"The daemon did not answer within {patience:g}s."), core_common.ERR_TIMEOUT, hint=core_common._hint("timeout_client", profile)) from exc
        raise core_common._tag(RuntimeError(f"The daemon did not answer within {patience:g}s; the command may have run."), core_common.ERR_TIMEOUT, hint=core_common._hint("timeout_client_action", profile)) from exc
    except OSError as exc:
        raise core_common._tag(RuntimeError(f"Cannot reach the daemon on port {session.get('port')}: {exc}"), core_common.ERR_NOT_RUNNING, hint=core_common._hint("not_running", session.get("profile", core_common.DEFAULT_PROFILE))) from exc
    if not line:
        raise core_common._tag(RuntimeError("The daemon closed the connection without answering."), core_common.ERR_DAEMON, hint=core_common._hint("daemon_unresponsive", session.get("profile", core_common.DEFAULT_PROFILE)))
    try:
        reply = json.loads(line.decode("utf-8"))
    except ValueError as exc:
        raise core_common._tag(RuntimeError("The daemon sent a malformed reply."), core_common.ERR_DAEMON) from exc
    if reply.get("protocol_version") != core_common.PROTOCOL_VERSION:
        raise core_common._tag(RuntimeError("Client and daemon protocols differ; restart explicitly."), "protocol_mismatch")
    if reply.get("ok"):
        return reply.get("result") or {}
    _raise_remote(reply.get("error") or {}, session.get("profile", core_common.DEFAULT_PROFILE))
    raise AssertionError("unreachable")


def _raise_remote(error: dict[str, Any], profile: str) -> None:
    cls = str(error.get("class") or core_common.ERR_DAEMON)
    message = str(error.get("message") or "daemon error")
    hint = error.get("hint")
    details = error.get("details")
    exc: Exception = ValueError(message) if cls in core_common.EXIT_2_CLASSES else RuntimeError(message)
    raise core_common._tag(exc, cls, hint=hint, details=details, untrusted=error.get("untrusted"))


def _wait_for_starting_profile(paths: core_common.ProfilePaths, *, deadline: float | None = None) -> tuple[str, dict[str, Any] | None]:
    transition_deadline = core_common._now() + 10.0
    if deadline is not None:
        transition_deadline = min(deadline, transition_deadline)
    state, session = _transport_state(paths)
    while True:
        # A lock can briefly be held by stop cleanup or a replacement daemon before it
        # publishes its endpoint. The old record then looks running although its PID is gone.
        transition = state == "starting" or (
            state == "running" and session is not None and _recorded_pid(session) > 0
            and not core_common._pid_alive(_recorded_pid(session))
        )
        if not transition:
            return state, session
        remaining = transition_deadline - core_common._now()
        if remaining <= 0:
            return "starting", None
        core_common._sleep(min(0.2, remaining))
        state, session = _transport_state(paths)


def _require_running(paths: core_common.ProfilePaths, verb: str) -> dict[str, Any]:
    state, session = _wait_for_starting_profile(paths)
    if state == "incompatible":
        raise _restart_required(paths)
    if state == "running" and session is not None:
        return session
    if state == "starting":
        raise core_common._tag(RuntimeError("The browser is still starting."), core_common.ERR_NOT_RUNNING, hint=core_common._hint("starting", paths.profile))
    if state == "unresponsive":
        raise core_common._tag(RuntimeError("The daemon holds the lock but does not answer."), core_common.ERR_DAEMON_UNRESPONSIVE, hint=core_common._hint("daemon_unresponsive", paths.profile))
    # Leave stale records for the process that acquires session.lock. Unlinking here races a
    # concurrent start between this liveness observation and the file removal.
    raise core_common._tag(RuntimeError(f"No browser is running for profile {paths.profile!r} ({verb} needs one)."), core_common.ERR_NOT_RUNNING, hint=core_common._hint("not_running", paths.profile))


def _restart_required(paths: core_common.ProfilePaths) -> RuntimeError:
    return core_common._tag(RuntimeError("Client and daemon protocols differ; an explicit profile restart is required."), "protocol_mismatch",
                            hint=core_common._hint("protocol_mismatch", paths.profile))


def _launch_record(paths: core_common.ProfilePaths, args: argparse.Namespace, token: str) -> dict[str, Any]:
    browser = (getattr(args, "browser", None) or os.getenv("AGENT_BROWSER_BROWSER") or "msedge").lower()
    if browser not in core_common.BROWSER_EXE:
        raise core_common._tag(ValueError(f"--browser must be msedge or chrome, not {browser!r}"), core_common.ERR_VALIDATION)
    exe = core_common._check_browser_exe(getattr(args, "exe", None) or os.getenv("AGENT_BROWSER_EXE") or None)
    headless = bool(getattr(args, "headless", False)) or core_common._env_flag("AGENT_BROWSER_HEADLESS")
    config = core_common._load_config()
    prof_cfg = core_policy.profile_config(config, paths.profile)  # a bad policy fails here, as config, not later as a daemon launch failure
    raw_max_chars = getattr(args, "max_chars", None)
    if raw_max_chars is None:
        if os.getenv("AGENT_BROWSER_MAX_CHARS"):
            raw_max_chars = int(core_common._env_float("AGENT_BROWSER_MAX_CHARS", core_common.DEFAULT_TEXT_CHARS))
        elif "max_chars" in prof_cfg:
            raw_max_chars = int(prof_cfg["max_chars"])
        else:
            raw_max_chars = core_common.DEFAULT_TEXT_CHARS
    max_chars = int(raw_max_chars)
    if max_chars < 0:
        raise core_common._tag(ValueError("--max-chars must be >= 0"), core_common.ERR_VALIDATION)
    return {
        "profile": paths.profile, "home": str(core_common._absolute(paths.root)), "log": str(paths.log), "token": token,
        "browser": browser, "exe": exe, "headless": headless,
        "window_size": getattr(args, "window_size", None) or core_common.DEFAULT_WINDOW_SIZE,
        "max_chars": max_chars,
        "code_hash": core_common._code_hash(), "config": config,
        "idle_seconds": core_common._env_float("AGENT_BROWSER_IDLE_SECONDS", 0.0),
        "tool_version": core_common.TOOL_VERSION,
    }


def start_session(paths: core_common.ProfilePaths, args: argparse.Namespace, timeout: float = core_common.START_TIMEOUT) -> dict[str, Any]:
    core_common._check_profile_path_length(paths)  # the one place a browser is spawned, whoever built `paths`
    # The detached child takes its own lock. Keep the launch record, process and readiness
    # handshake together so purge cannot cut between publication and daemon ownership.
    deadline = core_common._now() + timeout
    with core_common._profile_locks(paths.start_lock, wait=timeout) as reserved:
        if not reserved:
            raise _profile_transition_busy(paths)
        return _start_session_locked(paths, args, deadline)


def _profile_transition_busy(paths: core_common.ProfilePaths) -> Exception:
    return core_common._tag(RuntimeError(f"Profile {paths.profile!r} is being started or cleaned. Retry after that operation finishes."),
                            core_common.ERR_PROFILE_IN_USE, hint=core_common._hint("profile_transition", paths.profile))


def _remaining_start_time(deadline: float) -> float:
    remaining = deadline - core_common._now()
    if remaining <= 0:
        raise core_common._tag(RuntimeError("The start deadline expired before the browser was ready."), core_common.ERR_TIMEOUT)
    return remaining


def _start_session_locked(paths: core_common.ProfilePaths, args: argparse.Namespace, deadline: float) -> dict[str, Any]:
    state, session = _wait_for_starting_profile(paths, deadline=deadline)
    if state == "starting":
        raise core_common._tag(RuntimeError("The browser is still starting."), core_common.ERR_NOT_RUNNING, hint=core_common._hint("starting", paths.profile))
    if state == "incompatible":
        raise _restart_required(paths)
    if state == "running" and session is not None:
        pong = _ping(session, timeout=_remaining_start_time(deadline))
        if pong is None:
            raise core_common._tag(RuntimeError("The existing daemon did not answer within the start deadline."), core_common.ERR_DAEMON_UNRESPONSIVE,
                                   hint=core_common._hint("daemon_unresponsive", paths.profile))
        return {"profile": paths.profile, "status": "already_running", "pid": session.get("pid"), "port": session.get("port"),
                "browser": session.get("browser"), "browser_version": session.get("browser_version"), "headless": session.get("headless"),
                "current_tab": pong.get("current_tab"), "url": pong.get("url"), "launcher": session.get("launcher"), "log": session.get("log"),
                "untrusted": core_common.UNTRUSTED_KEYS}
    if state == "unresponsive":
        raise core_common._tag(RuntimeError("A daemon holds the lock but does not answer."), core_common.ERR_DAEMON_UNRESPONSIVE, hint=core_common._hint("daemon_unresponsive", paths.profile))
    token = secrets.token_hex(32)
    launch = _launch_record(paths, args, token)  # validates browser, exe and profile policy before any cleanup or spawn
    _remaining_start_time(deadline)
    # A concurrent start may now own the profile. Only the daemon holding session.lock can clean up orphans.
    paths.dir.mkdir(parents=True, exist_ok=True)
    (paths.dir / "startup_error.json").unlink(missing_ok=True)
    _write_json_atomic(paths.launch, launch)
    started = False
    try:
        result = _await_daemon(paths, launch, _remaining_start_time(deadline))
        started = result["status"] == "started"
        return result
    finally:
        if not started:  # this start's daemon is not serving; a daemon that serves deleted its record once it held the lock
            _discard_launch(paths.launch, token)


def _await_daemon(paths: core_common.ProfilePaths, launch: dict[str, Any], timeout: float) -> dict[str, Any]:
    argv = [sys.executable, "-X", "utf8", str(core_common.ENTRY_PATH), "serve", "--launch-file", str(paths.launch)]
    deadline = core_common._now() + timeout
    pid, launcher = core_common._spawn_daemon(argv, paths.log, paths.dir)
    exited = False
    lock_was_held = False
    while (remaining := deadline - core_common._now()) > 0:
        core_common._sleep(min(0.1, remaining))
        session = _read_session(paths)
        ping_timeout = min(core_common.PING_TIMEOUT, deadline - core_common._now())
        if session is not None and ping_timeout > 0 and _ping(session, timeout=ping_timeout) is not None:
            # A concurrent start's daemon may be the one serving; only this start's token makes it this start's daemon.
            own = core_daemon._token_ok(session.get("token"), launch["token"])
            if own:
                session["launcher"] = launcher
                _write_json_atomic(paths.session, session)
            return {"profile": paths.profile, "status": "started" if own else "already_running", "pid": session.get("pid"), "port": session.get("port"),
                    "browser": session.get("browser"), "browser_version": session.get("browser_version"), "headless": session.get("headless"),
                    "user_data_dir": str(paths.user_data), "launcher": launcher if own else session.get("launcher"), "log": str(paths.log),
                    "window": core_common._hint("window")}
        if exited or not core_common._pid_alive(pid):
            exited = True  # once seen exited, the pid may be reused by an unrelated process: never signal it again
            if core_common._lock_in_use(paths.lock, 0):
                lock_was_held = True
                continue  # a concurrent start/stop owns the profile; wait for its outcome
            tail = core_common._tail(paths.log)
            reported = core_daemon._take_startup_error(paths) or {}
            cls = str(reported.get("class") or "")
            # startup_error.json is authoritative; the log tail is the fallback for a daemon that died before writing it.
            if cls == core_common.ERR_PLAYWRIGHT_MISSING or "No module named 'playwright'" in tail or "Playwright is not installed" in tail:
                raise core_common._tag(RuntimeError("The daemon could not import Playwright."), core_common.ERR_PLAYWRIGHT_MISSING, hint=core_common._hint("playwright_missing"), details={"log": tail})
            if cls == core_common.ERR_PROFILE_IN_USE or (not cls and "already in use" in tail):
                raise core_common._tag(RuntimeError("The profile folder is already in use."), core_common.ERR_PROFILE_IN_USE, hint=core_common._hint("profile_in_use", paths.profile), details={"log": tail})
            if cls in (core_common.ERR_GUARDED, core_common.ERR_BROWSER_NOT_FOUND, core_common.ERR_CONFIG):
                exc: Exception = ValueError(reported.get("message") or "The daemon refused to start.") if cls == core_common.ERR_GUARDED else RuntimeError(reported.get("message") or "The daemon could not start.")
                raise core_common._tag(exc, cls, hint=reported.get("hint"), details={"log": tail})
            blockers = core_common.policy_blockers(core_common.read_policies(launch["browser"]))
            if blockers:
                raise core_common._tag(RuntimeError("Browser policy blocks automation: " + "; ".join(blockers)), core_common.ERR_POLICY, details={"log": tail})
            if lock_was_held:
                raise core_common._tag(
                    RuntimeError(f"Profile {paths.profile!r} was busy during startup; retry the start."),
                    core_common.ERR_PROFILE_IN_USE, hint=core_common._hint("profile_in_use", paths.profile),
                    details={"log": tail, "profile_lock_observed": True},
                )
            message = reported.get("message") or f"The daemon exited before the browser was ready (log: {paths.log})."
            raise core_common._tag(RuntimeError(message), core_common.ERR_LAUNCH, hint=core_common._hint("launch", paths.profile), details={"log": tail})
    if not exited and core_common._pid_alive(pid):
        core_common._kill_tree(pid)
    raise core_common._tag(RuntimeError(f"The browser did not become ready within {timeout:g}s (log: {paths.log})."), core_common.ERR_LAUNCH, hint=core_common._hint("launch", paths.profile), details={"log": core_common._tail(paths.log)})


def _cleanup_refused(paths: core_common.ProfilePaths, session: dict[str, Any] | None, killed_pids: list[int]) -> None:
    pid = _recorded_pid(session)
    message = f"Another daemon owns or is starting profile {paths.profile!r}; stop cleanup was skipped."
    raise core_common._tag(RuntimeError(message), core_common.ERR_PROFILE_IN_USE,
                           hint=core_common._hint("still_running", paths.profile),
                           details={"killed_pids": list(killed_pids), "still_running": [pid] if pid else [], "cleanup_skipped": True})


def stop_session(paths: core_common.ProfilePaths, force: bool = False, *,
                 observed: tuple[str, dict[str, Any] | None] | None = None) -> dict[str, Any]:
    # The CLI passes its first observation for the none/stale path. Never re-probe and widen
    # that request to a replacement daemon that starts between the two calls.
    state, session = observed if observed is not None else _liveness(paths)
    result: dict[str, Any] = {"profile": paths.profile, "stopped": False, "killed_pids": []}
    if state == "none":
        return result
    if state == "incompatible" and not force:
        raise _restart_required(paths)
    pid = int(session.get("pid") or 0) if session else 0
    if state in ("running", "busy") and session is not None and not force:
        try:
            _request(session, "stop", {"all": True}, timeout=core_common.STOP_GRACE)
        except (RuntimeError, ValueError) as exc:
            core_common._log(f"stop request failed: {exc}")
        deadline = core_common._now() + core_common.STOP_GRACE
        while core_common._now() < deadline and core_common._pid_alive(pid):
            core_common._sleep(0.2)
        result["stopped"] = True
    # The recorded PID is trusted only from the original liveness snapshot. A stale record
    # can name a PID that the OS has since assigned to an unrelated process.
    if pid and state in ("running", "busy", "incompatible", "unresponsive", "starting") and core_common._pid_alive(pid):
        if not core_common._kill_tree(pid):
            raise _still_running([paths.profile], [pid], {"killed_pids": list(result["killed_pids"])})
        result["killed_pids"].append(pid)
        result["stopped"] = True

    # Wait for the observed browser's normal shutdown before taking the profile lock. This
    # scan is read-only; doing it first keeps the exclusive cleanup window short.
    if state in ("running", "busy", "incompatible", "unresponsive", "stale", "starting"):
        deadline = core_common._now() + 4.0
        while core_common._now() < deadline:
            rows = core_common._processes_using(str(paths.user_data))
            if rows is None or not any(p["name"].lower() in ("msedge.exe", "chrome.exe") for p in rows):
                break
            core_common._sleep(0.3)

    # The daemon takes this same lock before it starts a browser or writes session.json.
    # Acquire it only after signaling/waiting for the observed owner, then keep it through
    # orphan cleanup and record removal. If a replacement won, its lock or token stops us.
    with core_common._profile_locks(paths.admission_lock) as admitted:
        if not admitted:
            _cleanup_refused(paths, _read_session(paths), result["killed_pids"])
        if not paths.dir.is_dir():  # a concurrent purge finished while stop was waiting
            result["stopped"] = True
            return result
        if state == "starting" and core_common._lock_in_use(paths.lock, 0):
            raise core_common._tag(RuntimeError(f"A daemon for profile {paths.profile!r} is still starting and its process is not known yet, so it was not ended."),
                                   core_common.ERR_PROFILE_IN_USE, hint=core_common._hint("still_running", paths.profile),
                                   details={"killed_pids": list(result["killed_pids"]), "still_running": []})
        cleanup_lock = core_common._acquire_lock(paths.lock)
    if cleanup_lock is None:
        _cleanup_refused(paths, _read_session(paths), result["killed_pids"])
    try:
        current = _read_session(paths)
        if current is not None and (session is None or current.get("token") != session.get("token")):
            _cleanup_refused(paths, current, result["killed_pids"])
        if state == "stale" and current is None:
            # Another owner already removed the observed stale pointer; there is no longer
            # evidence that profile-wide orphan cleanup belongs to this stop.
            result["stopped"] = True
            return result

        left: list[int] = []
        listed = True
        if state in ("running", "busy", "incompatible", "unresponsive", "stale", "starting"):
            result["killed_pids"].extend(k for k in core_common._kill_browsers_using(paths.user_data) if k not in result["killed_pids"])
            holders = core_common._profile_holders(paths.user_data)
            listed, left = holders is not None, [p["pid"] for p in holders or []]
            result["stopped"] = True
        if left:
            raise _still_running([paths.profile], left, {"killed_pids": list(result["killed_pids"])})
        if not listed:
            result["note"] = core_common._hint("process_list", paths.profile)
            return result
        # Only remove the record we originally observed; a second read makes this invariant
        # explicit even though the profile lock already prevents a daemon replacement.
        current = _read_session(paths)
        if current is not None:
            if session is None or current.get("token") != session.get("token"):
                _cleanup_refused(paths, current, result["killed_pids"])
            paths.session.unlink(missing_ok=True)
        return result
    finally:
        core_common._release_lock(cleanup_lock)


def _still_running(profiles: list[str], pids: list[int], details: dict[str, Any]) -> Exception:
    """A stop or clean that leaves a process holding a profile is an error, never a quiet success."""
    count = "1 process holding" if len(pids) == 1 else f"{len(pids)} processes holding"
    names = ", ".join(repr(name) for name in profiles)
    return core_common._tag(RuntimeError(f"{count} profile {names} still {'runs' if len(pids) == 1 else 'run'}, so the profile is not free."),
                            core_common.ERR_PROFILE_IN_USE, hint=core_common._hint("still_running", profiles[0]),
                            details={**details, "still_running": pids})


def status_session(paths: core_common.ProfilePaths) -> dict[str, Any]:
    state, session = _liveness(paths)
    if state not in ("running", "busy") or session is None:
        reason = {"none": "no_session", "stale": "pid_dead", "unresponsive": "unresponsive", "starting": "starting", "incompatible": "protocol_mismatch"}[state]
        hint = _restart_required(paths).hint if state == "incompatible" else core_common._hint("daemon_unresponsive" if state == "unresponsive" else "not_running", paths.profile)
        return {"profile": paths.profile, "running": False, "reason": reason, "hint": hint}
    pong = (_ping(session, timeout=1.0) or {}) if state == "running" else {}
    started = session.get("started")
    uptime = None
    if started:
        try:
            uptime = int((datetime.now(timezone.utc) - datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds())
        except ValueError:
            uptime = None
    out = {"profile": paths.profile, "running": True, "pid": session.get("pid"), "port": session.get("port"), "browser": session.get("browser"),
           "browser_version": session.get("browser_version"), "headless": session.get("headless"), "started": started, "uptime_s": uptime,
           "busy": session.get("busy"), "stale_code": session.get("code_hash") != core_common._code_hash(), "launcher": session.get("launcher"),
           "current_tab": pong.get("current_tab"), "url": pong.get("url"), "title": pong.get("title"), "tabs": pong.get("tabs", []),
           "log": session.get("log"), "untrusted": core_common.UNTRUSTED_KEYS}
    if uptime and uptime > core_common.SESSION_AGE_WARN_SECONDS:
        out["note"] = f"This browser has been open for {uptime // 3600} hours. Run: {core_common.TOOL_NAME} stop --profile {paths.profile} when the task is done."
    if out["stale_code"]:
        out["note"] = core_common._hint("stale_code", paths.profile)
    if state == "busy":
        for key in ("current_tab", "url", "title", "tabs"):  # unknown until the command in flight finishes
            del out[key]
        out["note"] = core_common._hint("busy_status", paths.profile)
    return out


def clean(profile: str | None = None, purge: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    home = core_common._home()
    root = home / "profiles"
    out: dict[str, Any] = {"home": str(home), "stale_sessions_removed": [], "killed_pids": [], "artifacts_removed": 0, "profiles_purged": [], "dry_run": dry_run}
    purge_failed: list[str] = []
    still_running: dict[str, list[int]] = {}
    if not root.is_dir():
        return out
    cutoff = time.time() - core_common.ARTIFACT_RETENTION_DAYS * 86400
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or not core_common._is_profile_name(entry.name):
            continue
        if profile and entry.name != profile and purge != entry.name:
            continue
        paths = core_common.ProfilePaths(entry.name, home)
        # The launcher can be waiting for its detached child. Claim both roles before
        # observing ownership and keep them through the last unlink, including rmtree.
        locks = (paths.start_lock, paths.admission_lock)
        if dry_run:
            locks = tuple(lock for lock in locks if lock.exists())  # a preview never creates a lock file
        with core_common._profile_locks(*locks, wait=0) as reserved:
            if not reserved:
                if purge == entry.name:
                    raise _profile_transition_busy(paths)
                continue
            if not paths.dir.is_dir():  # another purge finished after the directory listing
                continue
            if purge == entry.name and paths.dir.resolve() != root.resolve() / entry.name:
                raise core_common._tag(ValueError("Unsafe profile purge path."), core_common.ERR_GUARDED)
            state, _session = _liveness(paths)
            if purge == entry.name and state not in ("stale", "none"):
                raise core_common._tag(ValueError(f"Profile {entry.name!r} is running; refusing to purge."), core_common.ERR_VALIDATION, hint=core_common._hint("purge_running", entry.name))
            if state == "stale":
                out["stale_sessions_removed"].append(entry.name)
                if not dry_run:
                    paths.session.unlink(missing_ok=True)
            if state in ("stale", "none"):
                out["killed_pids"].extend(core_common._kill_browsers_using(paths.user_data, dry_run=dry_run))
                holders = core_common._profile_holders(paths.user_data)
                if holders is None:
                    out["note"] = core_common._hint("process_list_clean")
                elif holders and not dry_run:
                    still_running[entry.name] = [p["pid"] for p in holders]
            download_dirs = [paths.downloads]
            sessions_dir = paths.dir / "sessions"
            if sessions_dir.is_dir():
                download_dirs.extend(child / "downloads" for child in sorted(sessions_dir.iterdir()) if child.is_dir())
            for folder in download_dirs:
                if folder.is_dir():
                    for item in folder.iterdir():
                        try:
                            if item.is_file() and item.stat().st_mtime < cutoff:
                                out["artifacts_removed"] += 1
                                if not dry_run:
                                    item.unlink()
                        except OSError:
                            pass
            if purge == entry.name:
                if not dry_run and not core_common._rmtree_retry(paths.dir):
                    # Keep cleaning the later profiles; the failure is raised once, after the loop.
                    purge_failed.append(entry.name)
                    continue
                out["profiles_purged"].append(entry.name)
    survivors = [pid for found in still_running.values() for pid in found]
    if purge_failed:
        names = ", ".join(repr(name) for name in purge_failed)
        raise core_common._tag(RuntimeError(f"Could not remove every file of profile {names}; another program still holds some of them."),
                               core_common.ERR_PROFILE_IN_USE, hint=core_common._hint("purge_failed", purge_failed[0]),
                               details={**out, "profiles_purge_failed": purge_failed, **({"still_running": survivors} if survivors else {})})
    if purge and purge not in out["profiles_purged"]:
        raise core_common._tag(ValueError(f"No profile named {purge!r}."), core_common.ERR_NOT_FOUND, hint=core_common._hint("no_such_profile"))
    if still_running:
        # The rest of the cleaning is done and reported in details; what is not done must not read as success.
        raise _still_running(list(still_running), survivors, out)
    return out


def _check(checks: list[dict[str, Any]], cid: str, status: str, detail: str, hint: str | None = None) -> None:
    checks.append({"id": cid, "status": status, "detail": detail, "hint": hint})


def _real(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _check_home_private(checks: list[dict[str, Any]], home: Path) -> None:
    """Warn (never fail) when other local accounts may read a profile folder: session.json there holds the daemon token."""
    if core_common._is_windows():
        # Files there are not owner-only on Windows (see _write_json_atomic); they inherit the folder's ACL,
        # which is per-user only inside the user's own folders.
        local = os.getenv("LOCALAPPDATA")
        roots = [Path.home()] + ([Path(local)] if local else [])
        if any(core_common._is_under(_real(home), _real(root), fold=True) for root in roots):
            _check(checks, "home_private", "ok", f"{home} is inside your user folders")
        else:
            _check(checks, "home_private", "warn", f"{home} is outside your user profile and %LOCALAPPDATA%; files there inherit that folder's permissions, "
                   "so other local accounts may be able to read session.json (the daemon token).", core_common._hint("home_private"))
        return
    profiles = home / "profiles"
    try:
        entries = sorted(profiles.iterdir()) if profiles.is_dir() else []
        open_dirs = [e.name for e in entries if core_common._is_profile_name(e.name) and e.is_dir() and stat.S_IMODE(e.stat().st_mode) & 0o077]
    except OSError as exc:
        _check(checks, "home_private", "warn", f"Could not read the profile folders' permissions: {exc}", core_common._hint("profile_dir_mode"))
        return
    if open_dirs:
        _check(checks, "home_private", "warn", f"Other accounts can open these profile folders under {profiles}: {', '.join(open_dirs)}",
               core_common._hint("profile_dir_mode"))
    else:
        _check(checks, "home_private", "ok", f"profile folders under {profiles} are owner-only")


def doctor(browser: str | None = None, exe: str | None = None, live: bool = False) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    _check(checks, "python", "ok", f"{sys.version.split()[0]} at {sys.executable}")
    version = core_daemon._playwright_version()
    if version:
        line = ".".join(version.split(".")[:2])
        _check(checks, "playwright_import", "ok", f"playwright {version}")
        _check(checks, "playwright_version", "ok" if line in core_common.TESTED_PLAYWRIGHT else "warn", version,
               None if line in core_common.TESTED_PLAYWRIGHT else f"Tested with {', '.join(core_common.TESTED_PLAYWRIGHT)}; run doctor --live after an upgrade.")
    else:
        _check(checks, "playwright_import", "fail", f"playwright is not installed for {sys.executable}", core_common._hint("playwright_missing"))
    script = shutil.which(core_common.TOOL_NAME)
    all_scripts = []
    if core_common._is_windows():
        try:
            out = subprocess.run(["where.exe", core_common.TOOL_NAME], capture_output=True, text=True, timeout=10, check=False).stdout
            all_scripts = [l.strip() for l in out.splitlines() if l.strip()]
        except (OSError, subprocess.SubprocessError):
            all_scripts = []
    if script:
        dup = len({Path(p).parent.resolve() for p in all_scripts}) > 1
        _check(checks, "console_script", "warn" if dup else "ok", script + (f" (+{len(all_scripts) - 1} more on PATH)" if dup else ""),
               "Two agent-browser executables are on PATH (the Vercel npm CLI shares the name); check `where agent-browser`." if dup else None)
    else:
        _check(checks, "console_script", "warn", "agent-browser is not on PATH", f"Use `python {core_common.ENTRY_PATH.name} <verb>` or install: python -m pip install --user -e agent-browser")
    kind = (browser or os.getenv("AGENT_BROWSER_BROWSER") or "msedge").lower()
    try:
        found = core_common.find_browser(kind, exe or os.getenv("AGENT_BROWSER_EXE"))
        _check(checks, "browser_found", "ok", f"{kind}: {found}")
        _check(checks, "browser_version", "ok", core_common.browser_version_from_path(found) or "unknown")
    except (RuntimeError, ValueError) as exc:
        _check(checks, "browser_found", "fail", str(exc), getattr(exc, "hint", None))
    policies = core_common.read_policies(kind)
    if not policies:
        _check(checks, "policies", "ok", f"no {kind} policies configured")
    for name, info in policies.items():
        _check(checks, f"policy_{name}", info["status"], f"{name}={info['value']!r} ({info['hive']}): {info['label']}")
    try:
        home = core_common._home()
        home.mkdir(parents=True, exist_ok=True)
        probe = home / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        _check(checks, "home_writable", "ok", str(home))
    except OSError as exc:
        _check(checks, "home_writable", "fail", str(exc), core_common._hint("profile_path"))
    _check_home_private(checks, core_common._home())
    length = len(str(core_common._home() / "profiles" / "default" / "user-data"))
    _check(checks, "profile_path_length", "ok" if length <= core_common.MAX_PROFILE_PATH_CHARS else "fail", f"{length} chars", None if length <= core_common.MAX_PROFILE_PATH_CHARS else core_common._hint("profile_path"))
    if core_common._is_windows():
        lp = core_common._registry_value(r"SYSTEM\CurrentControlSet\Control\FileSystem", "LongPathsEnabled")
        _check(checks, "long_paths_enabled", "ok" if lp in (1, "1") else "warn", str(lp), None if lp in (1, "1") else "Long paths are off; keep AGENT_BROWSER_HOME short.")
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            _check(checks, "port_bind", "ok", f"127.0.0.1:{sock.getsockname()[1]}")
    except OSError as exc:
        _check(checks, "port_bind", "fail", str(exc))
    job = core_common._job_info()
    # pip's console-script launcher puts python in a Job with KILL_ON_JOB_CLOSE, but also SILENT_BREAKAWAY_OK,
    # so a detached daemon leaves that Job on its own. Only a kill-on-close Job without any breakaway right is a problem.
    trapped = bool(job.get("kill_on_job_close")) and not any(f in (job.get("flags") or []) for f in ("BREAKAWAY_OK", "SILENT_BREAKAWAY_OK"))
    _check(checks, "job_object", "warn" if trapped else "ok", json.dumps(job),
           "This shell's Job kills children on close and forbids breakaway; set AGENT_BROWSER_LAUNCHER=wmi." if trapped else None)
    config = core_common._home() / "config.json"
    if config.is_file():
        try:
            loaded = core_common._load_config()
            core_policy.profile_config(loaded, core_common.DEFAULT_PROFILE)
            if isinstance(loaded.get("profiles"), dict):
                for prof_name in loaded["profiles"]:
                    core_policy.profile_config(loaded, prof_name)
            _check(checks, "config_json", "ok", json.dumps(loaded))
        except RuntimeError as exc:
            _check(checks, "config_json", "fail", str(exc))
    else:
        _check(checks, "config_json", "ok", "absent (eval on, no host allowlist, uploads from cwd/downloads/shots)")
    skill = Path.home() / ".claude" / "skills" / core_common.TOOL_NAME / "SKILL.md"
    repo_skill = core_common.ENTRY_PATH.resolve().parent / "skill" / "SKILL.md"
    if skill.is_file():
        installed = hashlib.sha256(skill.read_bytes()).hexdigest()[:12]
        if repo_skill.is_file():
            source = hashlib.sha256(repo_skill.read_bytes()).hexdigest()[:12]
            _check(checks, "skill_installed", "ok" if installed == source else "warn", f"{skill} sha {installed}",
                   None if installed == source else "Installed skill differs from the repo copy; recopy agent-browser\\skill into ~\\.claude\\skills\\agent-browser.")
        else:
            _check(checks, "skill_installed", "ok", f"{skill} sha {installed}")
    else:
        _check(checks, "skill_installed", "warn", f"{skill} missing", "Install the skill: copy agent-browser\\skill into ~\\.claude\\skills\\agent-browser and merge agent-browser\\claude-permissions.json into ~\\.claude\\settings.json.")
    running = _running_profiles()
    _check(checks, "sessions", "ok", ", ".join(running) if running else "none running")
    if live:
        _live_probe(checks)
    failed = [c["id"] for c in checks if c["status"] == "fail"]
    return {"ok": not failed, "failed": failed, "checks": checks}


def _live_probe(checks: list[dict[str, Any]]) -> None:
    paths = core_common.ProfilePaths("_doctor", core_common._home())
    ns = argparse.Namespace(browser=None, exe=None, headless=True, window_size=None)
    try:
        stop_session(paths, force=True)
        started = start_session(paths, ns, timeout=core_common.START_TIMEOUT)
        _check(checks, "live_boot", "ok", f"{started.get('browser_version')} via {started.get('launcher')}")
        session = _require_running(paths, "doctor")
        env = _request(session, "goto", {"url": 'data:text/html,<title>doctor</title><button id="b">ok</button><iframe name="gsft_main" srcdoc="<button>inner</button>"></iframe>'}, timeout=core_common.GOTO_TIMEOUT)
        snap = env.get("snapshot") or ""
        lines = snap.splitlines() if isinstance(snap, str) else list(snap)
        has_main = any(re.search(r"@e\d+\b", l) for l in lines)
        has_frame = any(re.search(r"@f\d+e\d+\b", l) for l in lines)
        _check(checks, "live_snapshot", "ok" if has_main and has_frame else "fail", f"{len(lines)} lines; main refs {has_main}; frame refs {has_frame}",
               None if has_main and has_frame else "Playwright's ai snapshot did not produce refs; check the Playwright version.")
        ref = next((m.group(1) for l in lines if 'button "ok"' in l and (m := re.search(r"@(e\d+)\b", l))), None)
        if ref:
            _request(session, "click", {"target": ref}, timeout=core_common.DEFAULT_TIMEOUT)
            _check(checks, "live_click", "ok", f"clicked {ref}")
        pid = int(session.get("pid") or 0)
        stop_session(paths)
        alive = core_common._pid_alive(pid) if pid else False
        rows = core_common._processes_using(str(paths.user_data))
        leftovers = [p for p in rows or [] if p["name"].lower() in core_common.BROWSER_PROCESS_NAMES and p["pid"] != os.getpid()]
        if rows is None and not alive:
            # An unreadable process list is not "the browser exited".
            _check(checks, "live_teardown", "warn", "the daemon exited; the process list could not be read, so a leftover browser was not looked for",
                   f"Run: {core_common.TOOL_NAME} clean --profile _doctor")
        else:
            _check(checks, "live_teardown", "ok" if not alive and not leftovers else "warn",
                   "daemon and browser exited" if not alive and not leftovers else f"daemon alive={alive}, leftovers={[p['pid'] for p in leftovers]}",
                   None if not alive and not leftovers else f"Run: {core_common.TOOL_NAME} clean --profile _doctor")
    except (RuntimeError, ValueError) as exc:
        booted = any(c["id"] == "live_boot" for c in checks)
        _check(checks, "live_probe" if booted else "live_boot", "fail", str(exc), getattr(exc, "hint", None))
        try:
            stop_session(paths, force=True)
        except (RuntimeError, ValueError):
            pass


def focus_window(paths: core_common.ProfilePaths) -> dict[str, Any]:
    if not core_common._is_windows():
        return {"profile": paths.profile, "focused": False, "reason": "windows only"}
    rows = core_common._processes_using(str(paths.user_data))
    if rows is None:
        return {"profile": paths.profile, "focused": False, "reason": "the process list could not be read"}
    pids = {p["pid"] for p in rows if p["name"].lower() in ("msedge.exe", "chrome.exe")}
    if not pids:
        return {"profile": paths.profile, "focused": False, "reason": "no browser process"}
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def enum(hwnd: int, _lparam: int) -> bool:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and user32.IsWindowVisible(hwnd) and user32.GetWindow(hwnd, 4) == 0:
                found.append(hwnd)
            return True

        user32.EnumWindows(enum, 0)
        if not found:
            return {"profile": paths.profile, "focused": False, "reason": "no visible window"}
        user32.ShowWindow(found[0], 9)  # SW_RESTORE
        ok = bool(user32.SetForegroundWindow(found[0]))
        flashed = bool(user32.FlashWindow(found[0], True))
        return {"profile": paths.profile, "focused": ok, "flashed": flashed, "windows": len(found)}
    except Exception as exc:  # noqa: BLE001
        return {"profile": paths.profile, "focused": False, "reason": core_common.sanitize_text(str(exc), 200)}

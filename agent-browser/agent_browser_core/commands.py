"""CLI bindings for the versioned daemon capabilities."""
from __future__ import annotations

import argparse
import json
from . import api, bookmarks, common, policy


def commit(args: argparse.Namespace):
    from . import cli
    if not args.arguments or args.arguments[0] in {"commit", "serve", "stop", "start", "clean"}:
        raise common._tag(ValueError("commit needs an action, api, run or journal operation."), common.ERR_USAGE)
    inner = cli._build_parser().parse_args(args.arguments)
    for key in ("profile", "session", "timeout", "tab", "max_bytes"):
        if getattr(inner, key, None) is None:
            setattr(inner, key, getattr(args, key, None))
    if getattr(args, "snapshot", False) and not getattr(inner, "snapshot", False):
        inner.snapshot = True
    if getattr(args, "no_snapshot", False) and not getattr(inner, "no_snapshot", False):
        inner.no_snapshot = True
    if getattr(args, "trace", False):
        inner.trace = True
    outer_expect = list(getattr(args, "expect", None) or [])
    if outer_expect:
        inner.expect = outer_expect + list(getattr(inner, "expect", None) or [])
    inner.committing = True
    cli._check_trace(inner)
    return inner.func(inner)


def extended(args: argparse.Namespace):
    from . import cli, session
    cmd, payload = args.command, {}
    if cmd in {"state", "journal"}:
        payload = {"command_id": args.receipt, "handoff_id": args.handoff, "offset": args.offset, "clear": getattr(args, "clear", False),
                   "include_unknown": getattr(args, "include_unknown", False), "resolve": getattr(args, "resolve_handoff", False)}
        if getattr(args, "sessions", False):
            payload["sessions"] = True
    elif cmd == "needs-human":
        payload = {"reason": args.reason, "condition": {"signed_in": args.signed_in} if args.signed_in else {}}
    elif cmd == "fill-form":
        paths, config = cli._caller_paths(args)
        path = common._check_local_path(args.file, paths, config)
        if path.stat().st_size > common.REQUEST_CAP // 2:
            raise common._tag(ValueError("Form file exceeds the input budget."), common.ERR_VALIDATION)
        try:
            payload = {"fields": json.loads(path.read_text(encoding="utf-8-sig"))}
        except (ValueError, OSError) as exc:
            raise common._tag(ValueError("Form file must be valid UTF-8 JSON."), common.ERR_VALIDATION) from exc
        payload.update(cli._dialog_payload(args))
    elif cmd == "batch":
        paths, config = cli._caller_paths(args)
        path = common._check_local_path(args.file, paths, config)
        if path.stat().st_size > common.REQUEST_CAP // 2:
            raise common._tag(ValueError("Batch file exceeds the input budget."), common.ERR_VALIDATION)
        try:
            payload = {"steps": json.loads(path.read_text(encoding="utf-8-sig"))}
        except (ValueError, OSError) as exc:
            raise common._tag(ValueError("Batch file must be valid UTF-8 JSON."), common.ERR_VALIDATION) from exc
        payload.update(cli._dialog_payload(args))
    elif cmd == "table":
        payload = {"target": args.target, "next": args.next, "max_pages": args.max_pages, "max_rows": args.max_rows,
                   "columns": args.columns, "keys": args.keys, "export_format": args.export_format}
        if args.max_cell_chars is not None:
            payload["max_cell_chars"] = args.max_cell_chars
        if args.offset is not None:
            payload["offset"] = args.offset
        if args.find is not None:
            payload["find"] = args.find
    elif cmd == "api":
        payload = {"url": args.url, "method": args.method, "servicenow": args.servicenow}
        if args.include_headers:
            payload["include_headers"] = True
        if args.fields is not None:
            payload["fields"] = args.fields
        if args.max_items is not None:
            payload["max_items"] = args.max_items
        if args.json_file:
            paths, config = cli._caller_paths(args)
            payload["body_file"] = str(common._check_local_path(args.json_file, paths, config))
            payload["headers"] = api.body_headers()
    elif cmd == "run": payload = {"recipe": args.recipe, "number": args.number, "text": cli._input_text(args, "text")}
    return cli._remote(args, cmd, cmd, payload)


EXPECT_HELP = ("post-action check, repeatable before and after the verb; every check must hold "
               "(text:S, gone:REF, url:changed, response:METHOD GLOB:2xx, value:REF=VALUE, "
               "checked:REF, unchecked:REF, count:SELECTOR=N, download:GLOB, persisted:#id=VALUE)")


def bookmark(args: argparse.Namespace):
    from . import cli

    action = args.bookmark_action
    if getattr(args, "committing", False):
        raise common._tag(ValueError("Run bookmark commands directly."), common.ERR_USAGE)
    store = bookmarks.BookmarkStore.for_caller(args.profile, args.session)
    if action == "open":
        args.url = store.resolve(args.bookmark_name)
        return cli._cmd_goto(args)
    if args.expect:
        raise common._tag(ValueError("Bookmark expectations apply only to open."), common.ERR_USAGE)
    if args.tab is not None and (action != "add" or args.url is not None):
        raise common._tag(ValueError("--tab selects a page to bookmark or a tab to open it in."), common.ERR_USAGE)
    if action == "list":
        return store.list()
    if action == "remove":
        return store.remove(args.bookmark_name)
    if args.url is not None:
        return store.add(args.bookmark_name, args.url, replace=args.replace)
    return cli._remote(args, "bookmark add", "bookmark-current",
                       {"bookmark_name": bookmarks.validate_name(args.bookmark_name), "replace": args.replace})


def _shared_flags(sp, expect_dest="expect_tail"):
    """Keep each parser level's --expect group so JsonArgumentParser can merge them in order."""
    sp.add_argument("--session", default=argparse.SUPPRESS)
    sp.add_argument("--expect", action="append", dest=expect_dest, metavar="CHECK", default=argparse.SUPPRESS, help=EXPECT_HELP)
    sp.add_argument("--trace", action="store_true", default=argparse.SUPPRESS, help="save a redacted trace with this command receipt")


def configure(parser, sub, add, common_flags):
    from .cli import _add_dialog_flags, _add_goto_flags

    parser.add_argument("--session", default=None)
    parser.add_argument("--expect", action="append", metavar="CHECK", default=[], help=EXPECT_HELP)
    parser.add_argument("--trace", action="store_true", help="save a redacted trace with this command receipt")
    for sp in sub.choices.values():
        _shared_flags(sp)
    p = add("bookmark", bookmark, "manage named page bookmarks shared by this profile's sessions")
    _shared_flags(p)
    verbs = p.add_subparsers(dest="bookmark_action", required=True)
    for verb, description in (("add", "save the selected tab or an explicit URL"), ("list", "list saved bookmarks"),
                              ("open", "navigate to a saved bookmark"), ("remove", "remove a saved bookmark")):
        child = verbs.add_parser(verb, parents=[common_flags], help=description, description=description)
        _shared_flags(child, expect_dest="expect_subcommand")
        if verb != "list":
            child.add_argument("bookmark_name", metavar="NAME")
        if verb == "add":
            child.add_argument("url", nargs="?", metavar="URL")
            child.add_argument("--replace", action="store_true", help="update a name that already points to another URL")
        if verb == "open":
            _add_goto_flags(child)
    p = add("commit", commit, "explicit commit operation under caller approval policy")
    p.add_argument("arguments", nargs=argparse.REMAINDER)
    for name in ("state", "journal"):
        p = add(name, extended, "inspect durable command receipts")
        p.add_argument("--command", dest="receipt")
        p.add_argument("--handoff")
        if name == "state": p.add_argument("--resolve", dest="resolve_handoff", action="store_true")
        p.add_argument("--offset", type=int, default=0)
        if name == "journal":
            p.add_argument("--clear", action="store_true", help="remove this session's finished receipts and resolved handoffs (commit journal --clear)")
            p.add_argument("--include-unknown", action="store_true", help="with --clear, also remove unknown write receipts and open handoffs")
            p.add_argument("--sessions", action="store_true", help="list every session of this profile that holds receipts, with its evidence size")
    p = add("needs-human", extended, "focus and flash for a human action")
    p.add_argument("--reason", default="Human action required")
    p.add_argument("--signed-in")
    p = add("fill-form", extended, "preflight and fill fields without submitting")
    p.add_argument("--file", required=True)
    _add_dialog_flags(p)
    p = add("batch", extended, "run a bounded sequence of actions with one final diff")
    p.add_argument("--file", required=True)
    _add_dialog_flags(p)
    p = add("table", extended, "read a table; optionally traverse bounded pages and export rows")
    p.add_argument("target", nargs="?")
    p.add_argument("--next", help="stable selector for the next-page control; enables pagination")
    p.add_argument("--max-pages", type=int, help="pagination page limit, 1-100 (default 10)")
    p.add_argument("--max-rows", type=int, help="row limit, 1-10000 (default 1000 for pagination)")
    p.add_argument("--column", action="append", dest="columns", help="exact column header to include; repeatable")
    p.add_argument("--key", action="append", dest="keys", help="exact header used for row identity; repeat for composite keys")
    p.add_argument("--export", choices=("json", "csv"), dest="export_format", help="save an export in this session's evidence directory")
    p.add_argument("--max-cell-chars", type=int, default=None, help="per-cell character cap, 20-2000 (default 250 inline, 2000 on export)")
    p.add_argument("--offset", type=int, default=None, help="skip the first N matched rows")
    p.add_argument("--find", metavar="TEXT", default=None, help="keep only rows containing TEXT (case-insensitive)")
    p = add("api", extended, "same-origin authenticated request")
    p.add_argument("url")
    p.add_argument("--method", default="GET", choices=("GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"))
    p.add_argument("--json-file")
    p.add_argument("--servicenow", action="store_true")
    p.add_argument("--include-headers", action="store_true", help="include non-credential HTTP response headers in the reply")
    p.add_argument("--fields", action="append", default=None, help="project JSON fields (comma-separated or repeatable dot-paths)")
    p.add_argument("--max-items", type=int, default=None, help="cap items returned from a JSON array response")
    p = add("run", extended, "preview a built-in recipe; commit run executes it")
    p.add_argument("recipe", choices=("sn/add-work-note",))
    p.add_argument("--number", required=True)
    p.add_argument("--text", default=None)
    p.add_argument("--text-file")
    for name in ("click", "fill", "type"):
        sp = sub.choices[name]
        next(a for a in sp._actions if a.dest == "target").nargs = "?"
        sp.add_argument("--role")
        sp.add_argument("--name")
        sp.add_argument("--label")
    sub.choices["screenshot"].add_argument("--annotate", action="store_true")
    # New verbs receive shared flags as well.
    for name in ("commit", "state", "journal", "needs-human", "fill-form", "batch", "table", "api", "run"):
        _shared_flags(sub.choices[name])

"""Static guarantees about agent_browser.py: I/O seams stay single-sited, Playwright stays lazy, hints stay static.

These read the source with `ast` rather than executing anything, so they hold even when the fakes are bypassed.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_browser as ab

SOURCE = "\n".join(p.read_text(encoding="utf-8").replace("from __future__ import annotations", "") for p in sorted((Path(ab.__file__).parent / "agent_browser_core").glob("*.py"), key=lambda p: (p.stem != "common", p.name)))
TREE = ast.parse(SOURCE)


def _enclosing_functions() -> dict[int, str]:
    """Map every line number to the innermost function that contains it.

    ast.walk is breadth-first, so an inner function is visited after its enclosing one and its
    lines overwrite the outer owner; that is the innermost-wins rule this map relies on.
    """
    owner: dict[int, str] = {}
    for node in ast.walk(TREE):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for line in range(node.lineno, node.end_lineno + 1):
                owner[line] = node.name
    return owner


OWNER = _enclosing_functions()


def _import_sites(module: str) -> set[str | None]:
    sites: set[str | None] = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.Import) and any(a.name == module or a.name.startswith(module + ".") for a in node.names):
            sites.add(OWNER.get(node.lineno))
        if isinstance(node, ast.ImportFrom) and node.module and (node.module == module or node.module.startswith(module + ".")):
            sites.add(OWNER.get(node.lineno))
    return sites


def _call_sites(qualified: str) -> set[str | None]:
    sites: set[str | None] = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name == qualified:
                sites.add(OWNER.get(node.lineno))
    return sites


def test_playwright_is_imported_only_inside_lazy_seams() -> None:
    assert _import_sites("playwright") == {"_playwright_factory", "_playwright_errors"}


def test_process_and_registry_edges_are_single_sited() -> None:
    assert _call_sites("subprocess.Popen") == {"_spawn_daemon"}
    assert _import_sites("winreg") == {"_registry_value"}
    assert _import_sites("msvcrt") == {"_try_lock", "_release_lock"}
    assert _import_sites("fcntl") == {"_try_lock"}


def test_daemon_side_path_checks_always_pass_the_caller_base() -> None:
    """The daemon's cwd is the profile folder, so a `_check_local_path` call without `base=` would trust it."""
    process_cwd_callers = {"cli.py", "commands.py"}  # these run in the caller's process, whose cwd is the caller's
    guarded, unguarded = [], []
    for module in sorted((Path(ab.__file__).parent / "agent_browser_core").glob("*.py")):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "_check_local_path":
                site = f"{module.name}:{node.lineno}"
                bases = [ast.unparse(keyword.value) for keyword in node.keywords if keyword.arg == "base"]
                if bases and not any("cwd()" in base or "getcwd" in base for base in bases):
                    guarded.append(site)
                elif module.name not in process_cwd_callers:
                    unguarded.append(site)
    assert not unguarded, f"daemon-side path checks must pass base=: {unguarded}"
    assert any(site.startswith("api.py:") for site in guarded)


def test_daemon_server_is_never_threaded() -> None:
    assert "ThreadingMixIn" not in SOURCE
    assert "ThreadingTCPServer" not in SOURCE


def test_hints_are_static_templates() -> None:
    for node in ast.walk(TREE):
        if isinstance(node, ast.keyword) and node.arg == "hint":
            assert not isinstance(node.value, ast.JoinedStr), f"line {node.value.lineno}: hint built from an f-string"
    assert 'hint=f"' not in SOURCE


def test_no_environment_is_read_at_import_time() -> None:
    for node in TREE.body:
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and ast.unparse(child.func) in ("os.getenv", "os.environ.get") and OWNER.get(child.lineno) is None:
                raise AssertionError(f"line {child.lineno}: environment read at import time")


def test_module_docstring_lists_every_env_var_the_code_reads() -> None:
    names = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("os.getenv", "_env_flag", "_env_float") and node.args and isinstance(node.args[0], ast.Constant):
            value = node.args[0].value
            if isinstance(value, str) and value.startswith("AGENT_BROWSER_"):
                names.add(value)
    doc = ast.get_docstring(TREE) or ""
    missing = sorted(n for n in names if n not in doc)
    assert not missing, f"document these in the module docstring: {missing}"


def test_every_pending_job_records_its_deadline_and_whether_it_executed() -> None:
    """stop and commit journal --clear finish an abandoned job as unknown when it ran; a job without the key would be finished failed and deleted."""
    jobs = [node for node in ast.walk(TREE) if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Subscript) and ast.unparse(t.value) == "self.jobs" for t in node.targets)]
    assert len(jobs) >= 3, "expected the wait, expectation and recipe job creators"
    for node in jobs:
        assert isinstance(node.value, ast.Dict), f"line {node.lineno}: build the job as a dict literal so its keys can be checked"
        keys = {key.value for key in node.value.keys if isinstance(key, ast.Constant)}
        assert "executed" in keys, f"line {node.lineno}: job dict lacks 'executed'"
        assert "deadline" in keys, f"line {node.lineno}: maintenance cannot expire a job without a deadline"


def test_every_error_class_constant_is_used_beyond_the_exit_table() -> None:
    """A class that is only defined and listed in EXIT_2_CLASSES can never be raised (ambiguous_profile was such a class)."""
    defined, table, used = set(), set(), set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id.startswith("ERR_"):
                defined.add(node.targets[0].id)
            elif node.targets[0].id == "EXIT_2_CLASSES":
                table.update(id(child) for child in ast.walk(node.value))
    for node in ast.walk(TREE):
        if id(node) in table:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id.startswith("ERR_"):
            used.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr.startswith("ERR_"):
            used.add(node.attr)
    assert len(defined) > 20 and table, "expected common.py's ERR_* constants and EXIT_2_CLASSES"
    assert not defined - used, f"error classes nothing raises: {sorted(defined - used)}"


def test_source_is_python_310_syntax() -> None:
    compile(SOURCE, ab.__file__, "exec", flags=0, dont_inherit=True, optimize=0)
    # Ask the parser to enforce the floor without referring to AST node classes
    # that do not exist on that interpreter (TryStar is 3.11, TypeAlias is 3.12).
    ast.parse(SOURCE, filename=ab.__file__, feature_version=(3, 10))

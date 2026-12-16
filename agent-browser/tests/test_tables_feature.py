"""Offline tests for bounded table extraction and evidence exports."""
from __future__ import annotations

import csv
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_browser_core import common
from agent_browser_core import tables


class _Collection:
    def __init__(self, values: list[Any]) -> None:
        self.values = values

    def count(self) -> int:
        return len(self.values)

    def nth(self, index: int) -> Any:
        return self.values[index]

    def all(self) -> list[Any]:
        return list(self.values)


class _Locator:
    def __init__(self, text: str = "", *, page: "_Page | None" = None,
                 disabled: bool = False, href: str | None = None) -> None:
        self.text = text
        self.page = page
        self.disabled = disabled
        self.href = href

    def inner_text(self, timeout: float | None = None) -> str:
        return self.text

    def evaluate(self, script: str, timeout: float | None = None) -> Any:
        if script == tables.NEXT_DISABLED_JS:
            return self.disabled
        if script == tables.CELL_TEXT_JS:
            if self.page is not None:
                self.page.cell_text_reads += 1
            return self.text
        if script == tables.HEADER_TEXT_JS:
            return self.text[:500]
        if script == tables.TABLE_TEXT_JS:
            return self.text[:100000]
        if script.startswith("el => el.tagName"):
            return False
        raise AssertionError(f"unexpected locator evaluation: {script}")

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return not self.disabled

    def get_attribute(self, name: str) -> str | None:
        return self.href if name == "href" else None

    def evaluate_all(self, script: str) -> bool:
        assert script == tables.ARIA_BUSY_JS
        return False


class _Handle:
    def __init__(self, frame: object) -> None:
        self.frame = frame
        self.disposed = False

    def owner_frame(self) -> object:
        return self.frame

    def dispose(self) -> None:
        self.disposed = True


class _Row:
    def __init__(self, page: "_Page", cells: list[str], ref: str, *, header: bool = False) -> None:
        self.page, self.values, self.ref, self.header = page, cells, ref, header

    def is_visible(self) -> bool:
        if not self.header:
            self.page.row_checks += 1
        return True

    def get_by_role(self, role: str) -> _Collection:
        return _Collection([_Locator(page=self.page)] if self.header and role == "columnheader" else [])

    def locator(self, selector: str) -> _Collection:
        assert selector == tables.CELL_SELECTOR
        return _Collection([_Locator(value, page=self.page) for value in self.values])

    def aria_snapshot(self, *, mode: str, timeout: float | None = None) -> str:
        assert mode == "ai"
        self.page.row_snapshots += 1
        self.page.row_snapshot_timeouts.append(timeout)
        return f'- row [ref={self.ref}]'


class _Table:
    def __init__(self, page: "_Page", headers: list[str], rows: list[list[str]]) -> None:
        self.page, self.headers, self.data = page, headers, rows
        self._header_rows = [_Row(page, [], "head", header=True)]
        self._rows = [_Row(page, [], "head", header=True)] + [
            _Row(page, row, f"e{index}") for index, row in enumerate(rows, start=1)
        ]

    def evaluate(self, script: str, timeout: float | None = None) -> bool:
        if script == tables.TABLE_TEXT_JS:
            return self.inner_text()[:100000]
        assert script.startswith("el => el.tagName")
        return False

    def get_by_role(self, role: str) -> _Collection:
        if role == "columnheader":
            return _Collection([_Locator(name, page=self.page) for name in self.headers])
        if role == "row":
            return _Collection(self._rows)
        if role in {"cell", "gridcell", "rowheader"}:
            return _Collection([_Locator(page=self.page)] if role == "cell" and any(self.data) else [])
        raise AssertionError(f"unexpected role: {role}")

    def element_handle(self, timeout: float | None = None) -> _Handle:
        self.page.table_handle_timeouts.append(timeout)
        return _Handle(self.page.main_frame)

    def evaluate_all(self, script: str) -> bool:
        assert script == tables.ARIA_BUSY_JS
        return False

    def inner_text(self, timeout: float | None = None) -> str:
        return "\n".join(["\t".join(self.headers), *("\t".join(row) for row in self.data)])


class _Page:
    def __init__(self, pages: list[dict[str, Any]], *, delays_ms: list[int] | None = None,
                 next_href: str | None = None) -> None:
        self.pages = pages
        self.delays_ms = delays_ms or [0] * len(pages)
        self.index = 0
        self.url = "http://127.0.0.1:4321/table"
        self.nav_count = 0
        self.main_frame = object()
        self.pending: tuple[int, float] | None = None
        self.next_href = next_href
        self.clicks = 0
        self.row_checks = 0
        self.cell_text_reads = 0
        self.row_snapshots = 0
        self.row_snapshot_timeouts: list[float | None] = []
        self.table_handle_timeouts: list[float | None] = []

    @property
    def table(self) -> _Table:
        page = self.pages[self.index]
        return _Table(self, page["columns"], page["rows"])

    @property
    def next_enabled(self) -> bool:
        return self.pending is None and bool(self.pages[self.index].get("next", False))

    def schedule_next(self) -> None:
        self.clicks += 1
        self.pending = (self.index + 1, time.monotonic() + self.delays_ms[self.index] / 1000)

    def wait_for_timeout(self, milliseconds: int) -> None:
        time.sleep(min(milliseconds, 50) / 1000)
        if self.pending and time.monotonic() >= self.pending[1]:
            self.index = self.pending[0]
            self.nav_count += 1
            self.pending = None


class _NextLocator(_Locator):
    def __init__(self, page: _Page) -> None:
        super().__init__(page=page, href=page.next_href)
        self.next_page = page

    def is_enabled(self) -> bool:
        return self.next_page.next_enabled

    def evaluate(self, script: str, timeout: float | None = None) -> Any:
        if script == tables.NEXT_DISABLED_JS:
            return not self.next_page.next_enabled
        return super().evaluate(script, timeout)


class _Journal:
    def __init__(self) -> None:
        self.space_checks: list[int] = []

    def require_space(self, additional: int = 0, workspace: Path | None = None) -> None:
        self.space_checks.append(additional)


class _Engine:
    def __init__(self, tmp_path: Path, pages: list[dict[str, Any]], *, delays_ms: list[int] | None = None,
                 next_href: str | None = None) -> None:
        self.page = _Page(pages, delays_ms=delays_ms, next_href=next_href)
        self.pages = [self.page]
        self.session_id = "tables"
        self.page_owners = {self.page: self.session_id}
        self.served: dict[Any, Any] = {}
        self.snapshot_calls = 0
        self.snapshot_row_counts: list[int] = []
        self.table_rows: dict[Any, set[str]] = {}
        self.table_row_epochs: dict[Any, Any] = {}
        self.new_pages: list[Any] = []
        self.paths = common.ProfilePaths("tables", tmp_path, self.session_id)
        self.journal = _Journal()
        self.clicks = 0

    def target_page(self, args: dict[str, Any]) -> _Page:
        return self.page

    def _tab_id(self, page: _Page) -> str:
        return "t1"

    def _tab_index(self, page: _Page) -> int:
        return 1

    def _nav_signature(self, page: _Page) -> tuple[str, int, int]:
        return page.url, page.nav_count, page.index

    def _serve_snapshot(self, page: _Page) -> Any:
        self.snapshot_calls += 1
        self.snapshot_row_counts.append(page.row_snapshots)
        served = SimpleNamespace(frame_by_prefix={"f2": page.main_frame})
        self.served[page] = served
        return served

    def _only_table(self, page: _Page) -> _Table:
        return page.table

    def resolve(self, page: _Page, target: Any) -> Any:
        if isinstance(target, str) and target in {"#grid", "table[aria-label='Records']"}:
            return page.table
        if target == {"role": "table", "name": "Records"}:
            return page.table
        if isinstance(target, str) and target in {"#next", "button.next"}:
            return _NextLocator(page)
        if target == {"role": "button", "name": "Next"}:
            return _NextLocator(page)
        raise common._tag(ValueError("Nothing matches target."), common.ERR_NOT_FOUND)

    def h_click(self, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        target = args["target"]
        assert isinstance(target, str) and target in {"#next", "button.next"} or target == {"role": "button", "name": "Next"}
        self.clicks += 1
        self.page.schedule_next()
        return {"action": "click"}


def _pages() -> list[dict[str, Any]]:
    return [
        {"columns": ["ID", "Name"], "rows": [["1", "A"], ["2", "B"]], "next": True},
        {"columns": ["ID", "Name"], "rows": [["2", "B"], ["3", "C"]], "next": True},
        {"columns": ["ID", "Name"], "rows": [["3", "C"], ["4", "D"]], "next": False},
    ]


def _args(**values: Any) -> dict[str, Any]:
    return {"target": "#grid", "_command_id": "a" * 32,
            "_deadline": common._now() + 10, **values}


@pytest.mark.parametrize("cap", [20, 250, 2000])
def test_table_display_cap_does_not_change_keys_or_search(tmp_path, cap):
    prefix = "x" * cap
    pages = [{"columns": ["Path", "Team"], "rows": [[prefix + suffix, "A"] for suffix in ("North", "South")]}]
    args = _args(keys=["Path"], max_cell_chars=cap, export_format="json")
    result = tables.extract_table(_Engine(tmp_path, pages), args, 10)
    assert result["complete"] and result["row_count"] == 2 and not result["duplicate_rows"]
    saved = json.loads(Path(result["export_file"]).read_text(encoding="utf-8"))
    assert len(saved["rows"]) == 2 and saved["rows"][0]["cells"][0] == prefix + "..."
    assert saved["cells_clipped"] == result["cells_clipped"] == 2
    found = tables.extract_table(_Engine(tmp_path, pages), _args(max_cell_chars=cap, find="south", columns=["Team"]), 10)
    assert found["row_count"] == 1 and found["rows"][0]["ref"] == "f2e2"
    assert found["rows"][0]["cells"] == ["A"] and "cells_clipped" not in found


def test_long_cells_preserve_page_identity_and_key_conflicts(tmp_path):
    prefix = "x" * 250
    pages = [{"columns": ["ID", "Path"], "rows": [["1", prefix + suffix]], "next": suffix == "North"}
             for suffix in ("North", "South")]
    result = tables.extract_table(_Engine(tmp_path, pages), _args(next="#next"), 10)
    assert result["complete"] and result["row_count"] == 2 and result["loop_count"] == 0
    conflict = tables.extract_table(_Engine(tmp_path, pages), _args(next="#next", keys=["ID"]), 10)
    assert not conflict["complete"] and conflict["stop_reason"] == "key_conflict"


def test_long_key_over_budget_reports_partial_instead_of_comparing_prefixes(tmp_path, monkeypatch):
    monkeypatch.setattr(tables, "MAX_TABLE_BYTES", 100)
    pages = [{"columns": ["Path"], "rows": [["x" * 150]]}]
    result = tables.extract_table(_Engine(tmp_path, pages), _args(max_cell_chars=20, keys=["Path"]), 10)
    assert not result["complete"] and result["stop_reason"] == "byte_limit" and not result["rows"]


def test_default_table_response_keeps_legacy_refs_and_shape(tmp_path: Path) -> None:
    engine = _Engine(tmp_path, _pages()[:1])

    result = tables.extract_table(engine, {"target": None}, 5)

    assert set(result) == {"columns", "rows", "tab", "tab_id", "untrusted"}
    assert result["columns"] == ["ID", "Name"]
    assert result["rows"] == [
        {"ref": "f2e1", "cells": ["1", "A"]},
        {"ref": "f2e2", "cells": ["2", "B"]},
    ]
    assert engine.table_rows[engine.page] == {"f2e1", "f2e2"}


def test_existing_full_ref_map_is_refreshed_after_scoped_row_snapshots(tmp_path: Path) -> None:
    engine = _Engine(tmp_path, _pages()[:1])
    engine._serve_snapshot(engine.page)

    result = tables.extract_table(engine, {"target": None}, 5)

    assert result["rows"][0]["ref"] == "f2e1"
    assert engine.table_rows[engine.page] == {"f2e1", "f2e2"}
    # No pre-read full-page scan is needed when the page was already served; one refresh
    # restores the full ref map after both scoped row snapshots.
    assert engine.snapshot_calls == 2
    assert engine.snapshot_row_counts == [0, 2]


def test_max_rows_bounds_dom_cell_reads_and_keeps_returned_row_refs(tmp_path: Path) -> None:
    page = [{"columns": ["ID", "Name"],
             "rows": [[str(index), f"Name {index}"] for index in range(100)], "next": False}]
    engine = _Engine(tmp_path, page)

    result = tables.extract_table(engine, _args(max_rows=1), 10)

    assert result["rows"] == [{"cells": ["0", "Name 0"], "ref": "f2e1"}]
    assert result["rows_scanned"] == 1
    assert result["stop_reason"] == "row_limit" and result["truncated"] is True
    # The next visible row is only checked to establish truncation. Its cells and ref are not read.
    assert engine.page.row_checks == 2
    assert engine.page.cell_text_reads == 2
    assert engine.page.row_snapshots == 1
    assert engine.table_rows[engine.page] == {"f2e1"}


def test_plain_table_response_is_bounded_and_marks_row_overflow(tmp_path: Path) -> None:
    page = [{"columns": ["ID"], "rows": [[str(index)] for index in range(tables.DEFAULT_INLINE_ROWS + 1)]}]
    engine = _Engine(tmp_path, page)

    result = tables.extract_table(engine, {"target": None, "_deadline": common._now() + 120}, 120)

    assert len(result["rows"]) == tables.DEFAULT_INLINE_ROWS
    assert result["rows"][-1]["cells"] == [str(tables.DEFAULT_INLINE_ROWS - 1)]
    assert result["complete"] is False and result["truncated"] is True and result["more_rows"] is True
    assert result["stop_reason"] == "row_limit"
    assert result["rows_scanned"] == tables.DEFAULT_INLINE_ROWS
    assert engine.page.cell_text_reads == tables.DEFAULT_INLINE_ROWS
    assert engine.page.row_checks == tables.DEFAULT_INLINE_ROWS + 1
    assert len(engine.table_rows[engine.page]) == tables.DEFAULT_INLINE_ROWS


def test_plain_table_byte_overflow_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tables, "MAX_TABLE_BYTES", 24)
    engine = _Engine(tmp_path, [{"columns": ["ID"], "rows": [["a value larger than the limit"]]}])

    result = tables.extract_table(engine, {"target": None}, 10)

    assert result["rows"] == []
    assert result["complete"] is False and result["truncated"] is True
    assert result["stop_reason"] == "byte_limit"
    assert engine.snapshot_calls == 0


def test_plain_table_deadline_keeps_completed_rows_actionable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine(tmp_path, [{"columns": ["ID"], "rows": [["1"], ["2"]]}])
    monkeypatch.setattr(tables, "_deadline_expired", lambda _deadline: engine.page.row_snapshots >= 1)

    result = tables.extract_table(engine, {"target": None}, 10)

    assert result["rows"] == [{"ref": "f2e1", "cells": ["1"]}]
    assert result["complete"] is False and result["truncated"] is True
    assert result["stop_reason"] == "deadline"
    assert engine.snapshot_calls == 1
    assert engine.table_rows[engine.page] == {"f2e1"}


def test_expired_plain_table_deadline_skips_snapshot_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine(tmp_path, [{"columns": ["ID"], "rows": [["1"]]}])
    monkeypatch.setattr(tables, "_deadline_expired", lambda _deadline: True)

    result = tables.extract_table(engine, {"target": None}, 10)

    assert result["rows"] == []
    assert result["complete"] is False and result["truncated"] is True
    assert result["stop_reason"] == "deadline"
    assert engine.snapshot_calls == 0


def test_table_ref_lookup_rechecks_deadline_before_aria_snapshot(tmp_path: Path, fake_clock, monkeypatch) -> None:
    engine = _Engine(tmp_path, [{"columns": ["ID"], "rows": [["1"]]}])
    fake_clock.step = 0
    deadline = fake_clock.value + 1
    original_serve = engine._serve_snapshot
    original_owner_frame = _Handle.owner_frame

    def advance_in_snapshot(page: _Page) -> Any:
        served = original_serve(page)
        fake_clock.value = deadline - 0.0005
        return served

    def expire_in_frame_lookup(handle: _Handle) -> object:
        fake_clock.value = deadline
        return original_owner_frame(handle)

    monkeypatch.setattr(engine, "_serve_snapshot", advance_in_snapshot)
    monkeypatch.setattr(_Handle, "owner_frame", expire_in_frame_lookup)

    result = tables.extract_table(engine, {"target": None, "_deadline": deadline}, 1)

    assert result["rows"] == []
    assert result["complete"] is False and result["truncated"] is True
    assert result["stop_reason"] == "deadline"
    assert engine.page.table_handle_timeouts == [1]
    assert engine.page.row_snapshot_timeouts == []


def test_keyed_preview_reads_overlap_rows_until_distinct_limit_is_filled(tmp_path: Path) -> None:
    pages = [
        {"columns": ["ID", "Name"], "rows": [["1", "A"], ["2", "B"]], "next": True},
        {"columns": ["ID", "Name"], "rows": [["2", "B"], ["3", "C"], ["4", "D"]], "next": False},
    ]
    engine = _Engine(tmp_path, pages)

    result = tables.extract_table(
        engine, _args(next="#next", max_pages=10, max_rows=3, columns=["Name"], keys=["ID"]), 10
    )

    assert result["columns"] == ["Name"]
    assert result["rows"] == [{"cells": ["A"]}, {"cells": ["B"]}, {"cells": ["C"]}]
    assert result["rows_scanned"] == 5
    assert result["duplicate_rows"] == 1
    assert result["stop_reason"] == "row_limit" and result["truncated"] is True
    assert engine.clicks == 1


def test_keyed_preview_still_reports_conflicts_at_the_distinct_row_limit(tmp_path: Path) -> None:
    pages = [
        {"columns": ["ID", "Name"], "rows": [["1", "A"], ["2", "B"]], "next": True},
        {"columns": ["ID", "Name"], "rows": [["2", "changed"], ["3", "C"]], "next": False},
    ]
    engine = _Engine(tmp_path, pages)

    result = tables.extract_table(engine, _args(next="#next", max_rows=3, keys=["ID"]), 10)

    assert result["rows"] == [{"cells": ["1", "A"]}, {"cells": ["2", "B"]}]
    assert result["key_conflict_count"] == 1
    assert result["stop_reason"] == "key_conflict"
    assert result["complete"] is False and result["truncated"] is True


def test_key_conflict_after_max_distinct_rows_is_not_hidden_by_the_preview_limit(tmp_path: Path) -> None:
    page = [{"columns": ["ID", "Name"],
             "rows": [["1", "A"], ["1", "changed"], ["2", "B"]], "next": False}]
    engine = _Engine(tmp_path, page)

    result = tables.extract_table(engine, _args(max_rows=1, keys=["ID"]), 10)

    assert [row["cells"] for row in result["rows"]] == [["1", "A"]]
    assert result["key_conflict_count"] == 1
    assert result["stop_reason"] == "key_conflict"
    assert result["complete"] is False and result["truncated"] is True


def test_async_pagination_deduplicates_selects_columns_and_writes_json(tmp_path: Path) -> None:
    engine = _Engine(tmp_path, _pages(), delays_ms=[20, 20, 0])
    args = _args(next="#next", max_pages=10, max_rows=20, columns=["Name"], keys=["ID"], export_format="json")

    result = tables.extract_table(engine, args, 10)

    assert result["rows"] == [{"cells": ["A"]}, {"cells": ["B"]}, {"cells": ["C"]}, {"cells": ["D"]}]
    assert all("ref" not in row for row in result["rows"])
    assert (result["pages"], result["row_count"], result["rows_scanned"]) == (3, 4, 6)
    assert result["duplicate_rows"] == 2
    assert result["complete"] is True and result["truncated"] is False
    assert result["stop_reason"] == "next_disabled"
    assert result["loop_count"] == 0 and engine.clicks == 2
    assert engine.table_rows.get(engine.page, set()) == set()
    saved = json.loads(Path(result["export_file"]).read_text(encoding="utf-8"))
    assert saved["rows"] == result["rows"]
    assert saved["page_count"] == 3 and saved["duplicate_rows"] == 2 and saved["complete"] is True
    assert engine.journal.space_checks and engine.journal.space_checks[0] == Path(result["export_file"]).stat().st_size


def test_next_disabled_while_loading_does_not_complete_export(tmp_path, fake_clock, monkeypatch):
    engine = _Engine(tmp_path, _pages())
    fake_clock.step = 0
    monkeypatch.setattr(engine.page, "wait_for_timeout", lambda ms: fake_clock.sleep(ms / 1000))
    result = tables.extract_table(engine, _args(next="#next", export_format="json"), 10)

    assert engine.clicks == 1
    assert result["pages"] == 1 and result["stop_reason"] == "deadline"
    assert result["complete"] is False and result["truncated"] is True
    saved = json.loads(Path(result["export_file"]).read_text(encoding="utf-8"))
    assert saved["rows"] == result["rows"] and saved["complete"] is False


def test_headerless_pages_use_generated_stable_column_names(tmp_path: Path) -> None:
    pages = [
        {"columns": [], "rows": [["a", "first"]], "next": True},
        {"columns": [], "rows": [["b", "second"]], "next": False},
    ]
    engine = _Engine(tmp_path, pages)

    result = tables.extract_table(
        engine,
        _args(next="#next", columns=["column_2"], keys=["column_1"]),
        10,
    )

    assert result["columns"] == ["column_2"]
    assert result["rows"] == [{"cells": ["first"]}, {"cells": ["second"]}]
    assert result["pages"] == 2 and result["complete"] is True
    assert result["stop_reason"] == "next_disabled"


def test_schema_change_stops_before_mixing_different_pages(tmp_path: Path) -> None:
    pages = [
        {"columns": ["ID", "Name"], "rows": [["1", "A"]], "next": True},
        {"columns": ["ID", "Other"], "rows": [["2", "changed"]], "next": False},
    ]
    engine = _Engine(tmp_path, pages)

    result = tables.extract_table(engine, _args(next="#next"), 10)

    assert result["columns"] == ["ID", "Name"]
    assert result["rows"] == [{"cells": ["1", "A"]}]
    assert result["pages"] == 2
    assert result["stop_reason"] == "schema_changed"
    assert result["complete"] is False and result["truncated"] is True


def test_dropped_key_column_on_later_page_is_a_partial_schema_change(tmp_path: Path) -> None:
    pages = [
        {"columns": ["ID", "Name"], "rows": [["1", "A"]], "next": True},
        {"columns": ["Name"], "rows": [["B"]], "next": False},
    ]
    engine = _Engine(tmp_path, pages)

    result = tables.extract_table(engine, _args(next="#next", keys=["ID"]), 10)

    assert result["rows"] == [{"cells": ["1", "A"]}]
    assert result["pages"] == 2
    assert result["rows_scanned"] == 1
    assert result["stop_reason"] == "schema_changed"
    assert result["complete"] is False and result["truncated"] is True


def test_same_key_with_different_cells_is_reported_as_conflict(tmp_path: Path) -> None:
    pages = [
        {"columns": ["ID", "Name"], "rows": [["1", "A"]], "next": True},
        {"columns": ["ID", "Name"], "rows": [["1", "changed"]], "next": False},
    ]
    engine = _Engine(tmp_path, pages)

    result = tables.extract_table(engine, _args(next="#next", keys=["ID"]), 10)

    assert result["rows"] == [{"cells": ["1", "A"]}]
    assert result["key_conflict_count"] == 1
    assert result["stop_reason"] == "key_conflict"
    assert result["complete"] is False


def test_repeated_page_is_bounded_and_reports_a_loop(tmp_path: Path) -> None:
    pages = [
        {"columns": ["ID", "Name"], "rows": [["1", "A"]], "next": True},
        {"columns": ["ID", "Name"], "rows": [["2", "B"]], "next": True},
        {"columns": ["ID", "Name"], "rows": [["1", "A"]], "next": True},
    ]
    engine = _Engine(tmp_path, pages)

    result = tables.extract_table(engine, _args(next="#next", max_pages=10), 10)

    assert [row["cells"] for row in result["rows"]] == [["1", "A"], ["2", "B"]]
    assert all("ref" not in row for row in result["rows"])
    assert result["pages"] == 3 and result["loop_count"] == 1
    assert result["duplicate_rows"] == 1
    assert result["stop_reason"] == "page_loop" and result["truncated"] is True


def test_exact_row_limit_is_complete_when_the_next_control_is_disabled(tmp_path: Path) -> None:
    page = [{"columns": ["ID", "Name"], "rows": [["1", "A"], ["2", "B"]], "next": False}]
    engine = _Engine(tmp_path, page)

    result = tables.extract_table(engine, _args(next="#next", max_rows=2), 10)

    assert result["row_count"] == 2
    assert result["complete"] is True and result["truncated"] is False
    assert result["stop_reason"] == "next_disabled"
    assert engine.clicks == 0


def test_csv_export_round_trips_unicode_newlines_and_quotes_and_neutralizes_formulas(tmp_path: Path) -> None:
    page = [{
        "columns": ["@Name", "Text"],
        "rows": [["=1+1", '雪\n"quoted"'], ["-2", "+SUM(A1:A2)"], ["\t=3", "plain"]],
        "next": False,
    }]
    engine = _Engine(tmp_path, page)

    result = tables.extract_table(engine, _args(columns=["@Name", "Text"], export_format="csv"), 10)

    with Path(result["export_file"]).open("r", encoding="utf-8", newline="") as handle:
        output = list(csv.reader(handle))
    assert output == [
        ["'@Name", "Text"],
        ["'=1+1", '雪\n"quoted"'],
        ["'-2", "'+SUM(A1:A2)"],
        ["'\t=3", "plain"],
    ]


def test_paginated_targets_and_next_control_cannot_use_refs(tmp_path: Path) -> None:
    engine = _Engine(tmp_path, _pages())

    with pytest.raises(ValueError) as next_error:
        tables.extract_table(engine, _args(next="e12"), 5)
    assert next_error.value.error_class == common.ERR_VALIDATION

    with pytest.raises(ValueError) as table_error:
        tables.extract_table(engine, _args(target="[ref=e12]", next="#next"), 5)
    assert table_error.value.error_class == common.ERR_VALIDATION
    assert engine.clicks == 0


def test_off_origin_anchor_is_rejected_before_the_click(tmp_path: Path) -> None:
    engine = _Engine(tmp_path, _pages(), next_href="https://outside.invalid/next")

    with pytest.raises(ValueError) as error:
        tables.extract_table(engine, _args(next="#next"), 10)

    assert error.value.error_class == common.ERR_GUARDED
    assert engine.clicks == 0


def test_export_failure_removes_same_command_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine(tmp_path, [{"columns": ["ID"], "rows": [["1"]], "next": False}])
    original_replace = Path.replace

    def fail_replace(self: Path, target: Path) -> Path:
        if self.name.startswith("." + "a" * 32):
            raise OSError("injected export rename failure")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(RuntimeError):
        tables.extract_table(engine, _args(export_format="json"), 10)

    assert not list(engine.paths.outputs.glob("*"))
    assert not list(engine.paths.outputs.glob(".*.tmp"))


def test_row_ref_is_the_rows_own_ref_not_one_spelled_in_a_cell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A row's accessible name repeats its cells. A cell holding "[ref=e2]" used to become the first row's ref, so
    # the reply pointed that row at the second row's element.
    engine = _Engine(tmp_path, _pages()[:1])

    def named_row_snapshot(row: _Row, *, mode: str, timeout: float | None = None) -> str:
        name = "see [ref=e2] " + " ".join(row.values)
        return f'- row "{name}" [ref={row.ref}]:' + chr(10) + '  - cell "see [ref=e2]"'

    monkeypatch.setattr(_Row, "aria_snapshot", named_row_snapshot)

    result = tables.extract_table(engine, {"target": None}, 5)

    assert [row["ref"] for row in result["rows"]] == ["f2e1", "f2e2"]
    assert engine.table_rows[engine.page] == {"f2e1", "f2e2"}

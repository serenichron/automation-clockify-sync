#!/usr/bin/env python3
"""Publish a verified Clockify proposal interval to a guarded review Sheet.

The command is deliberately separate from collection and analysis. It requires
an explicit write flag plus passing quality and immutable-replay artifacts. It
never calls Clockify and preserves human-owned decision fields on existing rows.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Protocol, Sequence
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from scripts import clockify_report_gate as report_gate
    from scripts import clockify_portfolio_replay as portfolio_replay
    from scripts import clockify_monthly_unresolved as monthly_unresolved
except ImportError:  # pragma: no cover - direct script execution fallback
    import clockify_report_gate as report_gate  # type: ignore[no-redef]
    import clockify_portfolio_replay as portfolio_replay  # type: ignore[no-redef]
    import clockify_monthly_unresolved as monthly_unresolved  # type: ignore[no-redef]


HEADER = [
    "Review ID", "Start", "End", "Duration (min)", "Project", "Tags",
    "Source", "Confidence", "Description", "Disposition", "Revision",
    "Last Seen Run", "Reason", "Review Status", "Review Notes",
]
HUMAN_COLUMNS = {9, 13, 14}  # Disposition, Review Status, Review Notes.
# Confidence, Description, Revision, Last Seen Run, Reason: wording a reviewer
# already approved or posted stays as reviewed when a later run regenerates it.
REVIEWED_PRESENTATION_COLUMNS = frozenset({7, 8, 10, 11, 12})
CAPACITY_WARNING_FIELDS = frozenset({
    "type", "requested_minutes", "observed_capacity_minutes", "proposed_minutes",
})
CAPACITY_RECOVERY_WARNING_FIELDS = frozenset({
    "type", "requested_minutes", "allocator_allocated_minutes",
    "recovered_minutes", "residual_minutes",
})
CAPACITY_RECOVERY_WARNING_OPTIONAL_FIELDS = frozenset({"credited_minutes"})
OVERLAP_WARNING_FIELDS = frozenset({
    "type", "counterpart_id", "overlap_start",
    "overlap_end", "overlap_duration_seconds",
})
OVERLAP_WARNING_OPTIONAL_FIELDS = frozenset({"counterpart_project_suffix"})
OVERLAP_WARNING_TYPES = frozenset({
    "existing_clockify_overlap", "meeting_proposal_overlap",
    "review_proposal_overlap",
})
MAX_WARNING_TEXT_LENGTH = 256
UNRESOLVED_ROUTING_WARNING_FIELDS = frozenset({
    "type", "disposition", "reason_code",
})


class PublicationError(RuntimeError):
    """The Sheet publication cannot proceed safely."""


class SheetsGateway(Protocol):
    def spreadsheet(self, spreadsheet_id: str) -> Mapping[str, Any]: ...
    def values(self, spreadsheet_id: str, range_name: str) -> list[list[Any]]: ...
    def duplicate_sheet(
        self, spreadsheet_id: str, source_sheet_id: int, title: str
    ) -> int: ...
    def open_monthly_tab(
        self, spreadsheet_id: str, template_sheet_id: int, title: str, grid_rows: int
    ) -> int: ...
    def append_monthly_rows(
        self, spreadsheet_id: str, sheet_id: int, start_row: int,
        grid_rows: int, rows: Sequence[Sequence[Any]], *, exemplar_row: int | None = None,
    ) -> None: ...
    def prepare_sheet(self, spreadsheet_id: str, sheet_id: int) -> None: ...
    def prepare_new_rows(self, spreadsheet_id: str, sheet_id: int, start_row: int, end_row: int) -> None: ...
    def clear_values(self, spreadsheet_id: str, range_name: str) -> None: ...
    def update_values(
        self, spreadsheet_id: str, ranges: Sequence[Mapping[str, Any]]
    ) -> None: ...
    def append_values(
        self, spreadsheet_id: str, range_name: str, rows: Sequence[Sequence[Any]]
    ) -> None: ...


def _a1_title(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


class GwsSheetsGateway:
    """Small adapter around the authenticated Google Workspace CLI."""

    @staticmethod
    def _call(arguments: Sequence[str]) -> dict[str, Any]:
        completed = subprocess.run(
            ["gws", "sheets", *arguments],
            text=True,
            capture_output=True,
            check=False,
        )
        if completed.returncode:
            message = completed.stderr.strip() or completed.stdout.strip()
            raise PublicationError(f"Google Sheets request failed: {message[:500]}")
        try:
            value = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise PublicationError("Google Sheets returned invalid JSON") from exc
        if not isinstance(value, dict):
            raise PublicationError("Google Sheets returned an invalid response")
        return value

    def spreadsheet(self, spreadsheet_id: str) -> Mapping[str, Any]:
        return self._call([
            "spreadsheets", "get", "--params",
            json.dumps({"spreadsheetId": spreadsheet_id, "includeGridData": False}),
        ])

    def values(self, spreadsheet_id: str, range_name: str) -> list[list[Any]]:
        response = self._call([
            "spreadsheets", "values", "get", "--params",
            json.dumps({
                "spreadsheetId": spreadsheet_id,
                "range": range_name,
                "valueRenderOption": "UNFORMATTED_VALUE",
                "dateTimeRenderOption": "FORMATTED_STRING",
            }),
        ])
        rows = response.get("values", [])
        return rows if isinstance(rows, list) else []

    def duplicate_sheet(
        self, spreadsheet_id: str, source_sheet_id: int, title: str
    ) -> int:
        response = self._call([
            "spreadsheets", "batchUpdate", "--params",
            json.dumps({"spreadsheetId": spreadsheet_id}), "--json",
            json.dumps({"requests": [{"duplicateSheet": {
                "sourceSheetId": source_sheet_id,
                "newSheetName": title,
            }}]}),
        ])
        try:
            return int(response["replies"][0]["duplicateSheet"]["properties"]["sheetId"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise PublicationError("Google Sheets did not confirm the duplicated tab") from exc

    def open_monthly_tab(
        self, spreadsheet_id: str, template_sheet_id: int, title: str, grid_rows: int
    ) -> int:
        """Duplicate and clear in one batch, leaving no copied evidence on failure."""
        if type(grid_rows) is not int or grid_rows < 2:
            raise PublicationError("monthly unresolved template grid is invalid")
        metadata = self.spreadsheet(spreadsheet_id)
        used_ids = {sheet.get("properties", {}).get("sheetId") for sheet in metadata.get("sheets", [])}
        sheet_id = int(hashlib.sha256(title.encode("utf-8")).hexdigest()[:8], 16) % (2 ** 31)
        while sheet_id in used_ids:
            sheet_id = (sheet_id + 1) % (2 ** 31)
        target = {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": grid_rows,
                  "startColumnIndex": 0, "endColumnIndex": 12}
        response = self._call([
            "spreadsheets", "batchUpdate", "--params",
            json.dumps({"spreadsheetId": spreadsheet_id}), "--json",
            json.dumps({"requests": [{"duplicateSheet": {
                "sourceSheetId": template_sheet_id, "newSheetName": title, "newSheetId": sheet_id,
            }}, {"updateCells": {
                "range": target, "fields": "userEnteredValue",
            }}, {"repeatCell": {
                "range": target, "cell": {}, "fields": "userEnteredFormat.textFormat.link",
            }}]}),
        ])
        try:
            confirmed = response["replies"][0]["duplicateSheet"]["properties"]["sheetId"]
        except (KeyError, IndexError, TypeError) as exc:
            raise PublicationError("Google Sheets did not confirm the monthly tab") from exc
        if type(confirmed) is not int or confirmed != sheet_id:
            raise PublicationError("Google Sheets did not confirm the monthly tab identity")
        return sheet_id

    def prepare_sheet(self, spreadsheet_id: str, sheet_id: int) -> None:
        metadata = self.spreadsheet(spreadsheet_id)
        sheet = next((item for item in metadata.get("sheets", [])
                      if item.get("properties", {}).get("sheetId") == sheet_id), None)
        if sheet is None and "sheets" in metadata:
            raise PublicationError("Google Sheets metadata is missing the target tab")
        sheet = sheet or {}
        row_count = sheet.get("properties", {}).get("gridProperties", {}).get("rowCount", 1000)
        if type(row_count) is not int or row_count < 1:
            raise PublicationError("Google Sheets target tab has an invalid row count")
        requests = []
        if row_count > 1:
            requests.append({"repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": row_count,
                    "startColumnIndex": 3,
                    "endColumnIndex": 4,
                },
                "cell": {"userEnteredFormat": {
                    "numberFormat": {"type": "NUMBER", "pattern": "0.######"}
                }},
                "fields": "userEnteredFormat.numberFormat",
            }})
        if "basicFilter" not in sheet:
            requests.append({"setBasicFilter": {"filter": {"range": {
                "sheetId": sheet_id,
                "startRowIndex": 0,
                "endRowIndex": row_count,
                "startColumnIndex": 0,
                "endColumnIndex": len(HEADER),
            }}}})
        if not requests:
            return
        self._call([
            "spreadsheets", "batchUpdate", "--params",
            json.dumps({"spreadsheetId": spreadsheet_id}), "--json",
            json.dumps({"requests": requests}),
        ])

    def prepare_new_rows(self, spreadsheet_id: str, sheet_id: int, start_row: int, end_row: int) -> None:
        if start_row < 2 or end_row < start_row:
            raise PublicationError("new row bounds are invalid")
        metadata = self.spreadsheet(spreadsheet_id)
        requests = [{"repeatCell": {"range": {
                "sheetId": sheet_id, "startRowIndex": start_row - 1, "endRowIndex": end_row,
                "startColumnIndex": 0, "endColumnIndex": len(HEADER),
            }, "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1, "green": 1, "blue": 1}}},
            "fields": "userEnteredFormat.backgroundColor"}}, {"repeatCell": {"range": {
                "sheetId": sheet_id, "startRowIndex": start_row - 1, "endRowIndex": end_row,
                "startColumnIndex": 3, "endColumnIndex": 4,
            }, "cell": {"userEnteredFormat": {
                "numberFormat": {"type": "NUMBER", "pattern": "0.######"},
            }}, "fields": "userEnteredFormat.numberFormat"}}, {"setDataValidation": {"range": {
                "sheetId": sheet_id, "startRowIndex": start_row - 1, "endRowIndex": end_row,
                "startColumnIndex": 13, "endColumnIndex": 14,
            }, "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                {"userEnteredValue": value} for value in ("pending", "ambiguous", "approved", "posted", "rejected", "superseded", "unposted")
            ]}, "showCustomUi": True, "strict": True}}}]
        criteria = {
            "9": {"condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": "pending"}]}},
            "13": {"condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": "unposted"}]}},
        }
        expected_specs = [{"columnIndex": int(column), "filterCriteria": value}
                          for column, value in criteria.items()]
        for sheet in metadata.get("sheets", []):
            if sheet.get("properties", {}).get("sheetId") != sheet_id:
                continue
            for view in sheet.get("filterViews", []):
                view_range = view.get("range", {})
                view_id = view.get("filterViewId")
                previous_end = view_range.get("endRowIndex")
                specs = view.get("filterSpecs")
                if (
                    view.get("title") != "Pending / unposted — review"
                    or type(view_id) is not int or view_id < 0
                    or view_range.get("sheetId") != sheet_id
                    or view_range.get("startRowIndex", 0) != 0
                    or view_range.get("startColumnIndex", 0) != 0
                    or view_range.get("endColumnIndex") != len(HEADER)
                    or view.get("criteria") != criteria
                    or ("filterSpecs" in view and (
                        not isinstance(specs, list) or len(specs) != len(expected_specs)
                        or any(specs.count(spec) != 1 for spec in expected_specs)
                    ))
                    or type(previous_end) is not int or previous_end < 1
                    or previous_end >= end_row
                ):
                    continue
                requests.append({"updateFilterView": {
                    "filter": {"filterViewId": view_id, "range": {"sheetId": sheet_id, "endRowIndex": end_row}},
                    "fields": "range.endRowIndex",
                }})
        self._call([
            "spreadsheets", "batchUpdate", "--params", json.dumps({"spreadsheetId": spreadsheet_id}), "--json",
            json.dumps({"requests": requests}),
        ])

    def clear_values(self, spreadsheet_id: str, range_name: str) -> None:
        self._call([
            "spreadsheets", "values", "clear", "--params",
            json.dumps({"spreadsheetId": spreadsheet_id, "range": range_name}),
            "--json", "{}",
        ])

    def update_values(
        self, spreadsheet_id: str, ranges: Sequence[Mapping[str, Any]]
    ) -> None:
        if not ranges:
            return

        def payload(values: Sequence[Mapping[str, Any]]) -> str:
            return json.dumps({
                "valueInputOption": "RAW",
                "includeValuesInResponse": False,
                "data": list(values),
            }, ensure_ascii=False)

        encoded = payload(ranges)
        bodies = [encoded]
        if len(encoded.encode("utf-8")) > 64 * 1024:
            # Large calls support complete, explicitly sheet-qualified single
            # rows only. Never guess how to split arbitrary multirow ranges.
            row_keys = []
            for value in ranges:
                match = re.fullmatch(
                    r"('(?:[^']|'')+'|[^'!\r\n]+)!\$?[A-Za-z]+\$?([1-9][0-9]*)"
                    r"(?::\$?[A-Za-z]+\$?([1-9][0-9]*))?", str(value.get("range", "")))
                values = value.get("values")
                if (match is None or (match[3] is not None and match[2] != match[3])
                        or value.get("majorDimension", "ROWS") != "ROWS"
                        or not isinstance(values, list) or len(values) > 1):
                    raise PublicationError("oversized update has an unsupported non-row ValueRange")
                title = match[1]
                if title.startswith("'"):
                    title = title[1:-1].replace("''", "'")
                row_keys.append((title.casefold(), int(match[2])))
            last = {key: index for index, key in enumerate(row_keys)}
            groups, group, boundary = [], [], 0
            for index, (key, value) in enumerate(zip(row_keys, ranges)):
                group.append(value)
                boundary = max(boundary, last[key])
                if index == boundary:
                    groups.append(group)
                    group = []
            # Related A:I/K:M (or individual-cell) ranges stay in one request,
            # including interleaved ranges. Preflight all groups before writes.
            bodies, chunk, encoded = [], [], ""
            for group in groups:
                candidate = payload([*chunk, *group])
                if len(candidate.encode("utf-8")) > 64 * 1024:
                    if chunk:
                        bodies.append(encoded)
                    chunk = []
                    candidate = payload(group)
                    if len(candidate.encode("utf-8")) > 64 * 1024:
                        raise PublicationError("single update row exceeds safe gws JSON payload size")
                chunk.extend(group)
                encoded = candidate
            bodies.append(encoded)
        for body in bodies:
            self._call([
                "spreadsheets", "values", "batchUpdate", "--params",
                json.dumps({"spreadsheetId": spreadsheet_id}), "--json", body,
            ])

    def append_values(
        self, spreadsheet_id: str, range_name: str, rows: Sequence[Sequence[Any]]
    ) -> None:
        if not rows:
            return
        # Preflight complete rows before the first append. A failed request is
        # never retried here: callers must reread/replan after a partial append.
        bodies = []
        chunk: list[Sequence[Any]] = []
        encoded = ""
        for row in rows:
            candidate = json.dumps({"majorDimension": "ROWS", "values": [*chunk, row]}, ensure_ascii=False)
            if len(candidate.encode("utf-8")) > 64 * 1024:
                if chunk:
                    bodies.append(encoded)
                chunk = []
                candidate = json.dumps({"majorDimension": "ROWS", "values": [row]}, ensure_ascii=False)
                if len(candidate.encode("utf-8")) > 64 * 1024:
                    raise PublicationError("single review row exceeds safe gws JSON payload size")
            chunk.append(row)
            encoded = candidate
        bodies.append(encoded)
        for body in bodies:
            self._call([
                "spreadsheets", "values", "append", "--params",
                json.dumps({
                    "spreadsheetId": spreadsheet_id,
                    "range": range_name,
                    "valueInputOption": "RAW",
                    "insertDataOption": "INSERT_ROWS",
                }),
                "--json", body,
            ])

    def append_monthly_rows(
        self, spreadsheet_id: str, sheet_id: int, start_row: int,
        grid_rows: int, rows: Sequence[Sequence[Any]], *, exemplar_row: int | None = None,
    ) -> None:
        """Native row-atomic append, bounded below Linux's per-argument limit."""
        if not rows:
            return
        if exemplar_row is None:
            exemplar_row = start_row - 1
        if start_row < 2 or exemplar_row < 2 or any(len(row) != 12 for row in rows):
            raise PublicationError("monthly append lacks a data-row format exemplar")
        # gws accepts inline JSON, so bound the actual UTF-8 argument including
        # formatting/grid requests. Never split or truncate a proof-bearing row.
        max_payload_bytes = 96 * 1024

        def payload(chunk: Sequence[Sequence[Any]], start_index: int, capacity: int) -> str:
            end_index = start_index + len(chunk)
            requests: list[dict[str, Any]] = []
            if end_index > capacity:
                requests.append({"appendDimension": {
                    "sheetId": sheet_id, "dimension": "ROWS", "length": end_index - capacity,
                }})
            destination = {"sheetId": sheet_id, "startRowIndex": start_index,
                           "endRowIndex": end_index, "startColumnIndex": 0, "endColumnIndex": 12}
            exemplar = {**destination, "startRowIndex": exemplar_row - 1, "endRowIndex": exemplar_row}
            for paste_type in ("PASTE_FORMAT", "PASTE_DATA_VALIDATION"):
                requests.append({"copyPaste": {
                    "source": exemplar, "destination": destination, "pasteType": paste_type,
                }})
            # Clear the exemplar's row-specific automatic hyperlink only.
            requests.append({"repeatCell": {
                "range": destination, "cell": {}, "fields": "userEnteredFormat.textFormat.link",
            }})
            requests.append({"updateCells": {
                "range": destination, "fields": "userEnteredValue",
                "rows": [{"values": [{"userEnteredValue": {"stringValue": str(value)}}
                                      for value in row]} for row in chunk],
            }})
            return json.dumps({"requests": requests}, ensure_ascii=False)

        # Preflight every chunk before any mutation: even a late oversize row
        # must fail without expanding the grid or writing an earlier prefix.
        bodies: list[str] = []
        chunk: list[Sequence[Any]] = []
        start_index = start_row - 1
        capacity = grid_rows
        encoded = ""
        for row in rows:
            candidate = payload([*chunk, row], start_index, capacity)
            if len(candidate.encode("utf-8")) > max_payload_bytes:
                if chunk:
                    bodies.append(encoded)
                    start_index += len(chunk)
                    capacity = max(capacity, start_index)
                chunk = []
                candidate = payload([row], start_index, capacity)
                if len(candidate.encode("utf-8")) > max_payload_bytes:
                    raise PublicationError("single monthly row exceeds safe gws JSON payload size")
            chunk.append(row)
            encoded = candidate
        bodies.append(encoded)
        for body in bodies:
            self._call([
                "spreadsheets", "batchUpdate", "--params", json.dumps({"spreadsheetId": spreadsheet_id}),
                "--json", body,
            ])


def _timestamp(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise PublicationError("proposal is missing a timestamp")
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublicationError(f"invalid proposal timestamp: {text}") from exc
    # Review cells contain Bucharest wall time; legacy naive inputs are local.
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(ZoneInfo("Europe/Bucharest"))
    return parsed.strftime("%Y-%m-%d %H:%M:%S" if parsed.second else "%Y-%m-%d %H:%M")


def _duration_minutes(value: Mapping[str, Any]) -> int | float:
    # Exact proposal/portfolio artifacts retain floored legacy minutes alongside
    # their authoritative seconds. The Sheet's minute cell must retain both.
    if "duration_seconds" in value:
        seconds = value["duration_seconds"]
        return seconds // 60 if seconds % 60 == 0 else seconds / 60
    minutes = float(value.get("duration_minutes") or 0)
    whole_minutes = int(minutes)
    return whole_minutes if whole_minutes == minutes else minutes


def stable_review_id(proposal: Mapping[str, Any]) -> str:
    activity_key = str(proposal.get("review_activity_key") or "").strip()
    try:
        segment = int(proposal.get("allocation_segment") or 0)
    except (TypeError, ValueError) as exc:
        raise PublicationError("proposal has an invalid allocation segment") from exc
    if not activity_key.startswith("wka-") or segment < 1:
        raise PublicationError("proposal lacks a stable activity key and segment")
    return f"{activity_key}-s{segment:02d}"


def _warning_text(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if (
        not isinstance(value, str)
        or (not allow_empty and not value)
        or len(value) > MAX_WARNING_TEXT_LENGTH
        or not value.isprintable()
    ):
        raise PublicationError(f"proposal review warning {field} is unsafe")
    return value


def _warning_count(value: Any, field: str, *, positive: bool = False) -> int:
    if type(value) is not int or value < (1 if positive else 0):
        qualifier = "positive" if positive else "nonnegative"
        raise PublicationError(
            f"proposal review warning {field} must be a {qualifier} integer"
        )
    return value


def _warning_timestamp(value: Any, field: str) -> dt.datetime:
    text = _warning_text(value, field)
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublicationError(
            f"proposal review warning {field} must be an ISO timestamp"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PublicationError(
            f"proposal review warning {field} must include a timezone"
        )
    if parsed.microsecond != 0:
        raise PublicationError(
            f"proposal review warning {field} must be whole-second"
        )
    return parsed


def project_allowlist(routing: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(routing, Mapping):
        raise PublicationError("routing snapshot must be a JSON object")
    result: dict[str, str] = {}

    def add(route: Mapping[str, Any]) -> None:
        suffix = route.get("project_suffix")
        if suffix in (None, ""):
            return
        if not isinstance(suffix, str) or not re.fullmatch(r"[a-f0-9]{6}", suffix):
            raise PublicationError("routing snapshot project suffix is invalid")
        name = _warning_text(route.get("project_name"), "routing project_name")
        prior = result.get(suffix)
        if prior is not None and prior != name:
            raise PublicationError("routing snapshot project suffix collision")
        result[suffix] = name

    for section in ("session_routes", "meeting_routes", "evidence_routes"):
        routes = routing.get(section, [])
        if not isinstance(routes, list) or any(
            not isinstance(route, Mapping) for route in routes
        ):
            raise PublicationError(f"routing snapshot {section} must be a list of objects")
        for route in routes:
            add(route)
    lifecycle_routes = routing.get("client_lifecycle_routes", [])
    if not isinstance(lifecycle_routes, list) or any(
        not isinstance(rule, Mapping) for rule in lifecycle_routes
    ):
        raise PublicationError(
            "routing snapshot client_lifecycle_routes must be a list of objects"
        )
    for rule in lifecycle_routes:
        activation = rule.get("activation")
        if activation is None:
            continue
        if not isinstance(activation, Mapping):
            raise PublicationError("routing snapshot lifecycle activation is invalid")
        route = activation.get("route")
        if route is None:
            continue
        if not isinstance(route, Mapping):
            raise PublicationError("routing snapshot lifecycle route is invalid")
        add(route)
    return result


def _validate_review_warning(
    warning: Mapping[str, Any], projects: Mapping[str, str],
) -> dict[str, Any]:
    warning_type = _warning_text(warning.get("type"), "type")
    if warning_type == "observed_capacity_cap":
        expected = CAPACITY_WARNING_FIELDS
        extra = set(warning) - expected
        missing = expected - set(warning)
        if extra or missing:
            detail = "unsupported fields" if extra else "missing fields"
            raise PublicationError(f"proposal review warning has {detail}")
        requested = _warning_count(
            warning.get("requested_minutes"), "requested_minutes", positive=True
        )
        observed = _warning_count(
            warning.get("observed_capacity_minutes"),
            "observed_capacity_minutes", positive=True,
        )
        proposed = _warning_count(
            warning.get("proposed_minutes"), "proposed_minutes", positive=True
        )
        if requested <= observed or proposed != observed:
            raise PublicationError(
                "proposal review capacity warning does not describe an actual cap"
            )
        return dict(warning)
    elif warning_type == "allocation_capacity_recovery":
        extra = (
            set(warning)
            - CAPACITY_RECOVERY_WARNING_FIELDS
            - CAPACITY_RECOVERY_WARNING_OPTIONAL_FIELDS
        )
        missing = CAPACITY_RECOVERY_WARNING_FIELDS - set(warning)
        if extra or missing:
            detail = "unsupported fields" if extra else "missing fields"
            raise PublicationError(f"proposal review warning has {detail}")
        requested = _warning_count(
            warning.get("requested_minutes"), "requested_minutes", positive=True
        )
        allocated = _warning_count(
            warning.get("allocator_allocated_minutes"),
            "allocator_allocated_minutes",
        )
        recovered = _warning_count(
            warning.get("recovered_minutes"), "recovered_minutes", positive=True
        )
        credited = _warning_count(
            warning.get("credited_minutes", 0), "credited_minutes"
        )
        residual = _warning_count(
            warning.get("residual_minutes"), "residual_minutes"
        )
        if (
            allocated + recovered + credited > requested
            or residual != requested - allocated - recovered - credited
        ):
            raise PublicationError(
                "proposal review capacity recovery warning is inconsistent"
            )
        return dict(warning)
    elif warning_type in OVERLAP_WARNING_TYPES:
        extra = set(warning) - OVERLAP_WARNING_FIELDS - OVERLAP_WARNING_OPTIONAL_FIELDS
        missing = OVERLAP_WARNING_FIELDS - set(warning)
        if extra or missing:
            detail = "unsupported fields" if extra else "missing fields"
            raise PublicationError(f"proposal review warning has {detail}")
        counterpart_id = _warning_text(warning.get("counterpart_id"), "counterpart_id")
        pattern = (
            r"ev-[a-f0-9]{64}"
            if warning_type == "existing_clockify_overlap"
            else r"wks-[a-f0-9]{24}"
        )
        if not re.fullmatch(pattern, counterpart_id):
            raise PublicationError("proposal review warning counterpart_id is invalid")
        suffix = warning.get("counterpart_project_suffix")
        if suffix is not None and (
            not isinstance(suffix, str) or not re.fullmatch(r"[a-f0-9]{6}", suffix)
        ):
            raise PublicationError(
                "proposal review warning counterpart_project_suffix is invalid"
            )
        start = _warning_timestamp(warning.get("overlap_start"), "overlap_start")
        end = _warning_timestamp(warning.get("overlap_end"), "overlap_end")
        if end <= start:
            raise PublicationError("proposal review warning overlap must be positive")
        duration = _warning_count(
            warning.get("overlap_duration_seconds"), "overlap_duration_seconds",
            positive=True,
        )
        elapsed = (end - start).total_seconds()
        if not elapsed.is_integer() or duration != int(elapsed):
            raise PublicationError(
                "proposal review warning overlap duration does not match timestamps"
            )
        sanitized = {
            key: value for key, value in warning.items()
            if key != "counterpart_project_suffix"
        }
        if suffix in projects:
            sanitized["counterpart_project"] = projects[suffix]
        return sanitized
    elif warning_type == "pending_review_replacement":
        if set(warning) != {"type", "superseded_review_ids", "selection_sha256"}:
            raise PublicationError("pending replacement warning fields differ")
        ids = warning["superseded_review_ids"]
        if (not isinstance(ids, list) or not ids or len(set(ids)) != len(ids)
                or any(not isinstance(value, str) or not re.fullmatch(r"wka-[a-f0-9]{24}-s[0-9]{2,}", value) for value in ids)
                or not isinstance(warning["selection_sha256"], str)
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", warning["selection_sha256"])):
            raise PublicationError("pending replacement warning identity differs")
        return dict(warning)
    elif warning_type in {"invoice_issue_unresolved", "invoice_wording_unresolved", "invoice_route_unresolved"}:
        from scripts import clockify_client_editorial as invoice
        expected_reason = {"invoice_issue_unresolved": invoice.ISSUE_NOTICE,
                           "invoice_wording_unresolved": invoice.WORDING_NOTICE,
                           "invoice_route_unresolved": invoice.ROUTING_NOTICE}[warning_type]
        if warning != {"type": warning_type, "reason": expected_reason}:
            raise PublicationError("invoice review warning is invalid")
        return dict(warning)
    elif warning_type == "semantic_meeting_fallback":
        if warning != {
            "type": "semantic_meeting_fallback",
            "reason": "No usable semantic activity; recorded attendance only, no outcome inferred.",
        }:
            raise PublicationError("proposal semantic meeting fallback warning is invalid")
        return dict(warning)
    elif warning_type == "estimated_task_effort":
        # Timing observations remain private provenance. Publish the explicit
        # estimate basis, not a misleading human-attention/runtime assertion.
        if set(warning) != {"type", "timing_recipe", "reason", "observed_intervals"}:
            raise PublicationError("proposal task effort warning has invalid fields")
        expected_reason = (
            "Estimated commissioned task effort bounded by task-owned source observations; "
            "not human attention or measured agent runtime."
        )
        intervals = warning.get("observed_intervals")
        if (
            warning.get("timing_recipe") != "task_owned_message_observations/v1"
            or warning.get("reason") != expected_reason
            or not isinstance(intervals, list) or not intervals
        ):
            raise PublicationError("proposal task effort timing basis is invalid")
        for interval in intervals:
            if not isinstance(interval, Mapping) or set(interval) != {"start", "end"}:
                raise PublicationError("proposal task effort observations are invalid")
            try:
                start, end = (
                    dt.datetime.fromisoformat(_warning_text(interval[field], field).replace("Z", "+00:00"))
                    for field in ("start", "end")
                )
            except ValueError as error:
                raise PublicationError("proposal task effort observation timestamp is invalid") from error
            if any(point.tzinfo is None or point.utcoffset() is None for point in (start, end)):
                raise PublicationError("proposal task effort observations require a timezone")
            if end <= start:
                raise PublicationError("proposal task effort observation must be positive")
        return {
            "type": warning_type,
            "timing_recipe": warning["timing_recipe"],
            "reason": expected_reason,
        }
    elif warning_type == "estimated_session_placement":
        if set(warning) != {"type", "reason"}:
            raise PublicationError("proposal estimated placement warning has invalid fields")
        return {"type": warning_type, "reason": _warning_text(warning.get("reason"), "reason")}
    elif warning_type == "unresolved_routing":
        if set(warning) != UNRESOLVED_ROUTING_WARNING_FIELDS:
            raise PublicationError(
                "proposal unresolved routing warning has invalid fields"
            )
        if warning.get("disposition") != "unresolved-routing":
            raise PublicationError(
                "proposal unresolved routing warning has invalid disposition"
            )
        if warning.get("reason_code") != "no_deterministic_route":
            raise PublicationError(
                "proposal unresolved routing warning has invalid reason code"
            )
        return dict(warning)
    else:
        raise PublicationError(f"unsupported proposal review warning type: {warning_type}")


def proposal_row(
    proposal: Mapping[str, Any], run_id: str, *,
    project_allowlist: Mapping[str, str] | None = None,
) -> list[Any]:
    if (
        "routing_disposition" in proposal
        and proposal["routing_disposition"] != "unresolved-routing"
    ):
        raise PublicationError("proposal routing disposition is invalid")
    tags = proposal.get("tag_names", [])
    if isinstance(tags, str):
        tag_text = tags
    elif isinstance(tags, list):
        tag_text = ", ".join(str(value) for value in tags)
    else:
        raise PublicationError("proposal tags must be text or a list")
    warnings = proposal.get("review_warnings", [])
    if not isinstance(warnings, list) or any(
        not isinstance(value, Mapping) for value in warnings
    ):
        raise PublicationError("proposal review warnings must be a list of objects")
    sanitized_warnings = [
        _validate_review_warning(warning, project_allowlist or {})
        for warning in warnings
    ]
    project = str(proposal.get("client_project") or "").strip()
    route_is_blank = not project
    unresolved = proposal.get("routing_disposition") == "unresolved-routing"
    unresolved_warnings = [
        warning for warning in sanitized_warnings
        if warning.get("type") == "unresolved_routing"
    ]
    if route_is_blank:
        if not (
            unresolved
            and proposal.get("client_project") == ""
            and isinstance(proposal.get("clockify_project_suffix"), str)
            and proposal["clockify_project_suffix"] == ""
            and isinstance(proposal.get("tag_suffixes"), list)
            and proposal["tag_suffixes"] == []
            and isinstance(proposal.get("tag_names"), list)
            and proposal["tag_names"] == []
            and proposal.get("billable") is False
            and len(unresolved_warnings) == 1
        ):
            raise PublicationError(
                "blank proposal route requires the unresolved nonbillable contract"
            )
    elif unresolved or unresolved_warnings:
        raise PublicationError(
            "unresolved routing markers require blank proposal route fields"
        )
    warning_text = (
        json.dumps(sanitized_warnings, ensure_ascii=False, sort_keys=True)
        if sanitized_warnings else ""
    )
    if "invoice_editorial" in proposal:
        from scripts import caveman_renderer, clockify_client_editorial
        try:
            clockify_client_editorial.validate_row(proposal)
        except caveman_renderer.CavemanValidationError as exc:
            raise PublicationError("invalid invoice proposal description") from exc
        detail = proposal["invoice_editorial"]["technical_detail"]
        if detail:
            warning_text = json.dumps(
                [*sanitized_warnings, {"type": "invoice_technical_detail", "detail": detail}],
                ensure_ascii=False, sort_keys=True,
            )
    return [
        stable_review_id(proposal),
        _timestamp(proposal.get("start")),
        _timestamp(proposal.get("end")),
        _duration_minutes(proposal),
        project,
        tag_text,
        str(proposal.get("activity_id") or ""),
        str(proposal.get("confidence") or ""),
        str(proposal.get("description") or ""),
        "pending",
        1,
        run_id,
        warning_text,
        "unposted",
        "",
    ]


def validate_recovery_proposal_groups(
    proposals: Sequence[Mapping[str, Any]],
) -> None:
    groups: dict[str, list[tuple[int, list[Mapping[str, Any]]]]] = {}
    allocated_by_activity: dict[str, int] = {}
    for proposal in proposals:
        warnings = proposal.get("review_warnings", [])
        if not isinstance(warnings, list) or any(
            not isinstance(warning, Mapping) for warning in warnings
        ):
            raise PublicationError("proposal review warnings must be a list of objects")
        recovery_warnings = [
            warning for warning in warnings
            if warning.get("type") == "allocation_capacity_recovery"
        ]
        provenance = proposal.get("provenance")
        marker: Any = None
        if isinstance(provenance, Mapping):
            marker = provenance.get("allocation_capacity_recovery")
            if (
                "allocation_capacity_recovery" in provenance
                and type(marker) is not bool
            ):
                raise PublicationError("proposal recovery provenance is malformed")
        if recovery_warnings and marker is not True:
            raise PublicationError("recovery warning appears on a non-recovery proposal")
        if marker is not True:
            activity_id = proposal.get("activity_id")
            duration = proposal.get("duration_minutes")
            if (
                isinstance(activity_id, str)
                and activity_id.strip()
                and type(duration) is int
                and duration > 0
            ):
                allocated_by_activity[activity_id] = (
                    allocated_by_activity.get(activity_id, 0) + duration
                )
            continue
        activity_id = proposal.get("activity_id")
        if not isinstance(activity_id, str) or not activity_id.strip():
            raise PublicationError("recovery proposal activity_id is missing")
        duration = proposal.get("duration_minutes")
        if type(duration) is not int or duration <= 0:
            raise PublicationError("recovery proposal duration_minutes must be positive")
        groups.setdefault(activity_id, []).append((duration, recovery_warnings))

    for activity_id, members in groups.items():
        aggregate_warnings = [
            warning for _duration, warnings in members for warning in warnings
        ]
        if len(aggregate_warnings) != 1:
            raise PublicationError(
                f"recovery activity group must have exactly one aggregate warning: {activity_id}"
            )
        warning = _validate_review_warning(aggregate_warnings[0], {})
        recovered = warning["recovered_minutes"]
        if recovered != sum(duration for duration, _warnings in members):
            raise PublicationError(
                f"recovery activity group duration does not match warning: {activity_id}"
            )
        if warning["allocator_allocated_minutes"] != allocated_by_activity.get(
            activity_id, 0
        ):
            raise PublicationError(
                f"recovery activity group allocator allocation does not match proposals: {activity_id}"
            )
        if (
            warning["allocator_allocated_minutes"]
            + recovered
            + warning.get("credited_minutes", 0)
            + warning["residual_minutes"]
            != warning["requested_minutes"]
        ):
            raise PublicationError(
                f"recovery activity group accounting is inconsistent: {activity_id}"
            )


def _compact_portfolio_warnings(
    activity: Mapping[str, Any], visible_warnings: Sequence[Mapping[str, Any]],
    source_proposals: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Display-only summary of proven same-parent overlaps; never alter proof."""
    if source_proposals is None:
        raise PublicationError("oversized portfolio Reason requires exact source proposals")
    children = activity["child_review_ids"]
    matches: dict[str, list[Mapping[str, Any]]] = {identity: [] for identity in children}
    candidate_counts: dict[str, int] = {}
    for source in source_proposals:
        identity = stable_review_id(source)
        key = source.get("candidate_key")
        if isinstance(key, str):
            candidate_counts[key] = candidate_counts.get(key, 0) + 1
        if identity in matches:
            matches[identity].append(source)
    candidates = {}
    for identity, sources in matches.items():
        if len(sources) != 1 or type(sources[0].get("allocation_segment")) is not int:
            raise PublicationError("oversized portfolio Reason source membership differs")
        key = sources[0].get("candidate_key")
        if (not isinstance(key, str) or not re.fullmatch(r"wks-[a-f0-9]{24}", key)
                or candidate_counts[key] != 1):
            raise PublicationError("oversized portfolio Reason candidate identity differs")
        candidates[key] = identity
    for child in activity["child_review_warnings"]:
        if child["warnings"] != matches[child["review_id"]][0].get("review_warnings", []):
            raise PublicationError("oversized portfolio Reason differs from source warnings")

    external, internal, affected = [], [], set()
    for child in visible_warnings:
        retained = []
        for warning in child["warnings"]:
            counterpart = candidates.get(warning.get("counterpart_id"))
            if warning["type"] in {"review_proposal_overlap", "meeting_proposal_overlap"} and counterpart:
                internal.append(warning)
                affected.update((child["review_id"], counterpart))
            else:
                retained.append(warning)
        if retained:
            external.append({"review_id": child["review_id"], "warnings": retained})
    if not internal:
        raise PublicationError("oversized portfolio Reason has no provable internal overlaps to summarize")
    complete = json.dumps(activity["child_review_warnings"], ensure_ascii=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"child_review_warnings": external, "internal_parallel_effort": {
        "warning_count": len(internal), "affected_child_review_ids": sorted(affected),
        "span_start": min(internal, key=lambda warning: _warning_timestamp(
            warning["overlap_start"], "overlap_start"))["overlap_start"],
        "span_end": max(internal, key=lambda warning: _warning_timestamp(
            warning["overlap_end"], "overlap_end"))["overlap_end"],
        "notice": "Internal same-parent proposal overlaps: parallel effort, not financial credit or certified human hours; bounding span is not elapsed effort.",
        "full_detail_reference": {
            "immutable_package_field": f"package.activities[review_id='{activity['review_id']}'].child_review_warnings",
            "sha256": "sha256:" + hashlib.sha256(complete).hexdigest(),
        },
    }}


def portfolio_row(activity: Mapping[str, Any], run_id: str, *,
                  source_proposals: Sequence[Mapping[str, Any]] | None = None) -> list[Any]:
    review_id = str(activity.get("review_id") or "").strip()
    if not re.fullmatch(r"pvi-[a-f0-9]{24}", review_id):
        raise PublicationError("portfolio activity lacks a stable review ID")
    tags = activity.get("tag_names")
    sources = activity.get("source_activity_ids")
    review_only = activity.get("invoice_review_only") is True
    if review_only and (not activity.get("invoice_issue") or activity.get("client_project") != ""
                        or tags != [] or activity.get("billable") is not False):
        raise PublicationError("invoice review-only group has a posting route")
    if (
        not isinstance(tags, list)
        or not tags and not review_only
        or any(not isinstance(value, str) or not value.strip() for value in tags)
    ):
        raise PublicationError("portfolio activity tags are invalid")
    if (
        not isinstance(sources, list)
        or not sources
        or any(not isinstance(value, str) or not value.strip() for value in sources)
    ):
        raise PublicationError("portfolio activity sources are invalid")
    duration = _duration_minutes(activity)
    if duration <= 0:
        raise PublicationError("portfolio activity duration is invalid")
    reason = str(activity.get("validation_status") or "")
    child_warnings = activity.get("child_review_warnings", [])
    if not isinstance(child_warnings, list):
        raise PublicationError("portfolio child warnings are invalid")
    visible_warnings = []
    for child in child_warnings:
        if (not isinstance(child, Mapping) or set(child) != {"review_id", "warnings"}
                or child["review_id"] not in activity.get("child_review_ids", [])
                or not isinstance(child["warnings"], list)):
            raise PublicationError("portfolio child warning identity is invalid")
        warnings = [_validate_review_warning(warning, {}) for warning in child["warnings"]]
        if warnings:
            visible_warnings.append({"review_id": child["review_id"], "warnings": warnings})
    if visible_warnings:
        reason += ("\n" if reason else "") + json.dumps(visible_warnings, ensure_ascii=False, sort_keys=True)
    if "review_notice" in activity:
        from scripts.clockify_review_batches import OVERLAP_REVIEW_NOTICE
        # Only the reconstructed presentation warning is displayable here;
        # this is never an asserted validation, approval, or financial credit.
        if activity["review_notice"] != OVERLAP_REVIEW_NOTICE:
            raise PublicationError("portfolio review notice is invalid")
        reason += ("\n" if reason else "") + activity["review_notice"]
    if review_only:
        from scripts.clockify_review_batches import INVOICE_REVIEW_NOTICE
        reason = f"{INVOICE_REVIEW_NOTICE}\n{reason}".strip()
    if "invoice_issue" in activity:
        from scripts import caveman_renderer
        try:
            caveman_renderer.validate_invoice_description(activity["description"], issue=activity["invoice_issue"])
        except caveman_renderer.CavemanValidationError as exc:
            raise PublicationError("invalid invoice group description") from exc
        details = "\n".join(dict.fromkeys(activity.get("invoice_details", [])))
        if details:
            reason = f"{reason}\n{details}".strip()
    if len(reason.encode("utf-16-le")) // 2 > 50000:
        compact = _compact_portfolio_warnings(activity, visible_warnings, source_proposals)
        reason = str(activity.get("validation_status") or "")
        reason += ("\n" if reason else "") + json.dumps(compact, ensure_ascii=False, sort_keys=True)
        if "review_notice" in activity:
            reason += "\n" + activity["review_notice"]
        if len(reason.encode("utf-16-le")) // 2 > 50000:
            raise PublicationError("portfolio Reason external detail exceeds the Google Sheets cell limit")
    return [
        review_id,
        _timestamp(activity.get("start")),
        _timestamp(activity.get("end")),
        duration,
        str(activity.get("client_project") or ""),
        ", ".join(tags),
        ", ".join(sources),
        str(activity.get("confidence") or ""),
        str(activity.get("description") or ""),
        "pending",
        1,
        run_id,
        reason,
        "unposted",
        "",
    ]


def verify_gates(
    proposals: Sequence[Mapping[str, Any]],
    quality: Mapping[str, Any],
    replay: Mapping[str, Any],
    run_id: str,
) -> None:
    if quality.get("status") != "pass":
        raise PublicationError("quality report has not passed")
    summary = quality.get("summary")
    count = summary.get("total_proposals") if isinstance(summary, Mapping) else None
    if type(count) is not int or count != len(proposals):
        raise PublicationError("quality report proposal count does not match input")
    if replay.get("status") != "pass" or replay.get("failures"):
        raise PublicationError("immutable replay has not passed cleanly")
    if str(replay.get("source_run_id") or "") != run_id:
        raise PublicationError("immutable replay does not belong to this source run")


def verify_portfolio_gates(
    portfolio: Mapping[str, Any],
    quality: Mapping[str, Any],
    replay: Mapping[str, Any],
    run_id: str,
    *,
    report_routing: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if report_routing is not None:
        segments = portfolio["segments"]
        snapshot = report_gate.read_live_clockify(segments, report_routing)
        report = report_gate.build_report(segments, report_routing, snapshot)
        if not report["summary"]["live_readback_complete"] or report["summary"]["tab1_violations"]:
            raise PublicationError("R12: live Clockify verification and zero approval violations required")
        return report
    activities = portfolio.get("activities")
    repair = portfolio.get("repair")
    if not isinstance(activities, list) or not all(
        isinstance(row, Mapping) for row in activities
    ):
        raise PublicationError("portfolio repair activities are invalid")
    if (
        not isinstance(repair, Mapping)
        or repair.get("status") not in {"complete", "pass"}
        or repair.get("unresolved_wording") != []
    ):
        raise PublicationError("portfolio repair has not completed cleanly")
    if any(row.get("validation_status") != "flash_validated" for row in activities):
        raise PublicationError(
            "portfolio activity lacks successful Flash portfolio validation"
        )
    source_run = Path(str(portfolio.get("source_run") or "")).name
    if source_run != run_id:
        raise PublicationError("portfolio repair does not belong to this source run")
    if quality.get("status") != "pass":
        raise PublicationError("portfolio quality report has not passed")
    fragmentation = quality.get("fragmentation")
    total_minutes = sum(int(row.get("duration_minutes") or 0) for row in activities)
    try:
        quality_rows = int(fragmentation["row_count"])
        quality_minutes = int(fragmentation["total_minutes"])
    except (KeyError, TypeError, ValueError):
        quality_rows = quality_minutes = -1
    if (
        not isinstance(fragmentation, Mapping)
        or quality_rows != len(activities)
        or quality_minutes != total_minutes
    ):
        raise PublicationError("portfolio quality totals do not match the repair")
    identity = replay.get("identity")
    artifacts = identity.get("artifacts") if isinstance(identity, Mapping) else None
    if replay.get("status") != "pass" or not isinstance(artifacts, Mapping):
        raise PublicationError("portfolio immutable replay has not passed cleanly")
    if artifacts.get("repair") != portfolio_replay._digest(portfolio):
        raise PublicationError("portfolio replay is not bound to the repair")
    if artifacts.get("quality") != portfolio_replay._digest(quality):
        raise PublicationError("portfolio replay is not bound to the quality report")


def _sheet_map(metadata: Mapping[str, Any]) -> dict[str, int]:
    result: dict[str, int] = {}
    for sheet in metadata.get("sheets", []):
        properties = sheet.get("properties", {}) if isinstance(sheet, Mapping) else {}
        title = str(properties.get("title") or "")
        if title:
            result[title] = int(properties["sheetId"])
    return result


def _sheet_row_count(metadata: Mapping[str, Any], title: str) -> int:
    """Return the grid bound when Sheets metadata provides one.

    Older test doubles and compatible gateways may omit grid metadata, in which
    case the historical 1,000-row bound remains the safe default.
    """
    for sheet in metadata.get("sheets", []):
        properties = sheet.get("properties", {}) if isinstance(sheet, Mapping) else {}
        if str(properties.get("title") or "") != title:
            continue
        grid = properties.get("gridProperties")
        if isinstance(grid, Mapping):
            try:
                row_count = int(grid.get("rowCount") or 0)
            except (TypeError, ValueError):
                row_count = 0
            if row_count > 0:
                return row_count
        return 1000
    return 1000


def _same_cell(left: Any, right: Any) -> bool:
    """Allow only one floating-point ULP of Sheets JSON transport noise."""
    if left in (None, "") and right in (None, ""):
        return True
    if type(left) in (int, float) and type(right) in (int, float):
        if type(left) is float and type(right) is float:
            return math.isfinite(left) and math.isfinite(right) and (
                left == right or abs(left - right) <= max(math.ulp(left), math.ulp(right))
            )
        return left == right
    return str(left) == str(right)


def _scan_rows(
    gateway: SheetsGateway,
    spreadsheet_id: str,
    quoted_title: str,
    row_count: int,
) -> tuple[dict[str, int], dict[int, list[Any]]]:
    """Read the complete configured grid in bounded value ranges."""
    positions: dict[str, int] = {}
    existing: dict[int, list[Any]] = {}
    for start in range(1, row_count + 1, 1000):
        end = min(start + 999, row_count)
        chunk = gateway.values(spreadsheet_id, f"{quoted_title}!A{start}:O{end}")
        if start == 1:
            if not chunk or chunk[0][:len(HEADER)] != HEADER:
                raise PublicationError("existing Sheet header does not match the review contract")
            chunk = chunk[1:]
            first_row = 2
        else:
            first_row = start
        for row_number, row in enumerate(chunk, start=first_row):
            review_id = str(row[0] if row else "").strip()
            if not review_id:
                continue
            if review_id in positions:
                raise PublicationError(f"existing Sheet has duplicate review ID: {review_id}")
            positions[review_id] = row_number
            existing[row_number] = list(row)
    return positions, existing


def _is_approved_or_posted(row: Sequence[Any]) -> bool:
    return any(
        str(row[index] if len(row) > index else "").strip().casefold()
        in {"approved", "posted"}
        for index in (9, 13)
    )


def _verify_readback(
    gateway: SheetsGateway,
    spreadsheet_id: str,
    quoted_title: str,
    row_count: int,
    rows: Sequence[Sequence[Any]],
    *,
    new_ids: frozenset[str] = frozenset(),
) -> None:
    positions, existing = _scan_rows(gateway, spreadsheet_id, quoted_title, row_count)
    machine_columns = [index for index in range(len(HEADER)) if index not in HUMAN_COLUMNS]
    for row in rows:
        review_id = str(row[0])
        row_number = positions.get(review_id)
        if row_number is None:
            raise PublicationError(f"Sheet readback is missing review ID: {review_id}")
        actual = existing[row_number]
        actual.extend([""] * (len(HEADER) - len(actual)))
        if not all(_same_cell(actual[index], row[index]) for index in machine_columns):
            raise PublicationError(f"Sheet readback does not match machine fields: {review_id}")
        if review_id in new_ids and not all(
            _same_cell(actual[index], row[index]) for index in HUMAN_COLUMNS
        ):
            raise PublicationError(f"Sheet readback does not match initial decision fields: {review_id}")


def _prepare_appended_rows(
    gateway: SheetsGateway, spreadsheet_id: str, sheet_id: int, quoted_title: str,
    row_count: int, new_ids: frozenset[str],
) -> None:
    if not new_ids:
        return
    positions, _ = _scan_rows(gateway, spreadsheet_id, quoted_title, row_count)
    rows = sorted(positions[review_id] for review_id in new_ids if review_id in positions)
    if len(rows) != len(new_ids) or rows != list(range(rows[0], rows[-1] + 1)):
        raise PublicationError("new rows cannot be safely prepared after append")
    gateway.prepare_new_rows(spreadsheet_id, sheet_id, rows[0], rows[-1])


def publish(
    gateway: SheetsGateway,
    *,
    spreadsheet_id: str,
    sheet_title: str,
    template_title: str,
    rows: Sequence[Sequence[Any]],
    partial_revision: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return _apply_publish_plan(
        gateway,
        spreadsheet_id=spreadsheet_id,
        plan=_plan_publish(
            gateway,
            spreadsheet_id=spreadsheet_id,
            sheet_title=sheet_title,
            template_title=template_title,
            rows=rows,
            partial_revision=partial_revision,
        ),
    )


def _partial_revision_projection(
    record: Mapping[str, Any], row: Sequence[Any], *,
    spreadsheet_id: str, sheet_title: str, sheet_id: int, row_number: int,
) -> tuple[list[Any], dict[str, Any]]:
    """One explicit superseded recording revision, never approval or posting.

    Native source proposals remain immutable (including legacy minute floors).
    The publication's revision and original history are bound separately.
    """
    from scripts import collector_receipts
    from scripts import clockify_source_adoptions as adoptions, review_corrections
    from scripts import work_accounting_pipeline as accounting
    try:
        if set(record) != {"source_dir", "replay_dir", "preimage", "reason"}:
            raise ValueError("partial revision record fields differ")
        reason = record["reason"]
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
            raise ValueError("partial revision requires a readable correction reason")
        capture = json.loads(adoptions._capture(record["preimage"], {}))
        prior = list(capture["values"])
        if len(prior) > len(HEADER):
            raise ValueError("partial revision preimage width differs")
        prior.extend([""] * (len(HEADER) - len(prior)))
        if (capture["spreadsheetId"] != spreadsheet_id or capture["sheetId"] != sheet_id
                or capture["row"] != row_number or prior[0] != row[0]
                or prior[9] != "superseded" or prior[13] != "superseded"
                or type(prior[10]) is not int or prior[10] < 1):
            raise ValueError("partial revision needs the exact superseded destination preimage")
        source, replay = Path(record["source_dir"]), Path(record["replay_dir"])
        if any(not path.is_absolute() or path.resolve() != path for path in (source, replay)):
            raise ValueError("partial revision source paths must be original absolute paths")
        completion = collector_receipts.load_completion_bundle(source / "completion-bundle.json", run_dir=source)
        replay_completion = collector_receipts.load_completion_bundle(replay / "completion-bundle.json", run_dir=replay)
        if completion.replay or not replay_completion.replay:
            raise ValueError("partial revision source/replay completion kinds differ")
        proposals = json.loads((source / "proposals.json").read_text())
        quality = json.loads((source / "quality_report.json").read_text())
        # This is the genuine native report sealed in the replay completion,
        # not a new report or an accounting rerun in a publication consumer.
        integrity = json.loads((replay / "replay-integrity.json").read_text())
        verify_gates(proposals, quality, integrity, source.name)
        matches = [p for p in proposals if stable_review_id(p) == row[0]]
        if len(matches) != 1:
            raise ValueError("partial revision native review identity is not unique")
        proposal = matches[0]
        routing = json.loads((source / "routing.json").read_text())
        expected = proposal_row(proposal, source.name, project_allowlist=project_allowlist(routing))
        if len(row) != len(HEADER) or any(not _same_cell(a, b) for a, b in zip(row, expected)):
            raise ValueError("partial revision row differs from exact native projection")
        credits = review_corrections.load_verified_posted_credits(source / "review-corrections.jsonl")
        matched = []
        for credit in credits:
            if credit.get("coverage_kind") != "source_native_meeting_intersection":
                continue
            for target in credit["current_targets"]:
                parent = target["proposal"]
                if stable_review_id(parent) == row[0]:
                    matched.append((credit, parent))
        if len(matched) != 1:
            raise ValueError("partial revision lacks unique verified native meeting credit")
        credit, parent = matched[0]
        if (not parent.get("provenance", {}).get("canonical_meeting_id")
                or parent["provenance"]["canonical_meeting_id"] != proposal["provenance"].get("canonical_meeting_id")):
            raise ValueError("partial revision native recording identity differs")
        lineage = json.loads((source / "repair-source.json").read_text())
        original = proposal_row(parent, lineage["source_run_id"], project_allowlist=project_allowlist(routing))
        if any(not _same_cell(prior[i], original[i]) for i in [*range(9), 10, 11]):
            raise ValueError("partial revision original recording row differs from its source")
        counterparts = [{"block_id": proof["clockify_entry_id"],
            "start": accounting._parse_dt(proof["payload"]["start"]),
            "end": accounting._parse_dt(proof["payload"]["end"])} for proof in credit["prior_proofs"]]
        residuals = accounting._slice_proposal_around_credits(parent, counterparts,
            "existing_clockify_overlap", [], fully_credited_reason="verified recording interval")
        matches = [p for p in residuals if stable_review_id(p) == row[0]
            and all(p[key] == proposal[key] for key in ("start", "end", "duration_seconds"))
            and p["provenance"]["credited_overlap_receipt"] == proposal["provenance"].get("credited_overlap_receipt")]
        if len(matches) != 1 or not 0 < proposal["duration_seconds"] < parent["duration_seconds"]:
            raise ValueError("partial revision is not the proved exact uncredited recording interval")
        # Keep even the captured blank spelling of untouched cells; equality
        # normalization must not turn an immutable null preimage into an edit.
        revised = [prior[i] if _same_cell(prior[i], row[i]) else row[i] for i in range(len(HEADER))]
        revised[9], revised[10], revised[13], revised[14] = "pending", prior[10] + 1, "unposted", prior[14]
        revised[12] = (reason.strip() + "\nOriginal superseded recording row preserved at "
            + record["preimage"]["path"] + " (" + record["preimage"]["sha256"] + ")."
            + ("\nNative review warnings: " + str(row[12]) if row[12] else ""))
        binding = {"schema_version": "source-backed-partial-revision/v1", "review_id": row[0],
            "spreadsheet_id": spreadsheet_id, "sheet_id": sheet_id, "row_number": row_number,
            "preimage": dict(record["preimage"]), "prior_row": prior, "revised_row": revised,
            "source_dir": str(source), "replay_dir": str(replay),
            "source_completion_digest": completion.bundle_digest,
            "replay_completion_digest": replay_completion.bundle_digest,
            "credit_digest": credit["credit_digest"], "native_proposal_digest": adoptions.recurring_proposal_digest(proposal),
            "credited_seconds": proposal["provenance"]["credited_overlap_receipt"]["credited_seconds"],
            "remaining_seconds": proposal["duration_seconds"], "reason": reason}
        return revised, binding
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise PublicationError("source-backed partial revision is invalid") from exc


def _plan_publish(
    gateway: SheetsGateway,
    *,
    spreadsheet_id: str,
    sheet_title: str,
    template_title: str,
    rows: Sequence[Sequence[Any]],
    preserved_ids: frozenset[str] = frozenset(),
    partial_revision: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if sheet_title.strip().casefold() in {title.casefold() for title in report_gate.TAB_NAMES}:
        raise PublicationError("R12: billing report tabs require the consolidated publication path")
    ids = [str(row[0]) for row in rows]
    if len(ids) != len(set(ids)):
        raise PublicationError("proposal input contains duplicate stable review IDs")

    metadata = gateway.spreadsheet(spreadsheet_id)
    sheets = _sheet_map(metadata)
    created = sheet_title not in sheets
    if partial_revision is not None and (created or len(rows) != 1 or preserved_ids):
        raise PublicationError("partial revision requires one existing native review row")
    if created:
        if preserved_ids:
            raise PublicationError("meeting representation target Sheet is missing")
        if template_title not in sheets:
            raise PublicationError(f"template Sheet is missing: {template_title}")
        return {
            "created": True,
            "sheet_title": sheet_title,
            "template_sheet_id": sheets[template_title],
            "quoted_title": _a1_title(sheet_title),
            "row_count": _sheet_row_count(metadata, template_title),
            "rows": [list(row) for row in rows],
            "updates": [],
            "appends": [],
            "unchanged": 0,
            "new_ids": frozenset(ids),
        }

    quoted = _a1_title(sheet_title)
    row_count = _sheet_row_count(metadata, sheet_title)
    positions, existing = _scan_rows(gateway, spreadsheet_id, quoted, row_count)
    revision_binding = None
    if partial_revision is not None:
        position = positions.get(str(rows[0][0]))
        if position is None:
            raise PublicationError("partial revision target row is missing")
        revised, revision_binding = _partial_revision_projection(partial_revision, rows[0],
            spreadsheet_id=spreadsheet_id, sheet_title=sheet_title,
            sheet_id=sheets[sheet_title], row_number=position)
        rows = [revised]

    for row in rows:
        if str(row[0]) not in preserved_ids:
            continue
        position = positions.get(str(row[0]))
        if position is None:
            raise PublicationError("meeting representation retained row is missing")
        prior = list(existing[position])
        prior.extend([""] * (len(HEADER) - len(prior)))
        if any(not _same_cell(prior[i], row[i]) for i in range(len(HEADER)) if i not in HUMAN_COLUMNS):
            raise PublicationError("meeting representation retained machine fields drifted")

    updates: list[Mapping[str, Any]] = []
    appends: list[Sequence[Any]] = []
    retained: dict[str, list[Any]] = {}
    unchanged = 0
    for row in rows:
        review_id = str(row[0])
        if review_id not in positions:
            appends.append(row)
            continue
        row_number = positions[review_id]
        prior = list(existing[row_number])
        prior.extend([""] * (len(HEADER) - len(prior)))
        if revision_binding is not None:
            # Exact original/prepared postimage only. Never reset later human decisions.
            if all(_same_cell(prior[i], row[i]) for i in range(len(HEADER))):
                unchanged += 1
                continue
            if not all(_same_cell(prior[i], revision_binding["prior_row"][i]) for i in range(len(HEADER))):
                raise PublicationError("partial revision live full preimage drifted")
            updates.extend({"range": f"{quoted}!{chr(ord('A') + i)}{row_number}",
                "values": [[row[i]]]} for i in range(len(HEADER))
                if not _same_cell(prior[i], row[i]))
            continue
        machine_columns = [index for index in range(len(HEADER)) if index not in HUMAN_COLUMNS]
        if all(_same_cell(prior[index], row[index]) for index in machine_columns):
            unchanged += 1
            continue
        if _is_approved_or_posted(prior):
            drifted = {index for index in machine_columns if not _same_cell(prior[index], row[index])}
            if not drifted <= REVIEWED_PRESENTATION_COLUMNS:
                raise PublicationError(
                    f"approved or posted review ID cannot change machine fields: {review_id}"
                )
            retained[review_id] = prior
            unchanged += 1
            continue
        if (type(prior[10]) is int and type(row[10]) is int and prior[10] > row[10]):
            raise PublicationError(f"older projection cannot replace a newer review revision: {review_id}")
        if str(prior[9]).strip().casefold() == str(prior[13]).strip().casefold() == "superseded":
            raise PublicationError(f"superseded review history requires an explicit source-backed revision: {review_id}")
        updates.extend([
            {"range": f"{quoted}!A{row_number}:I{row_number}", "values": [list(row[:9])]},
            {"range": f"{quoted}!K{row_number}:M{row_number}", "values": [list(row[10:13])]},
        ])
    new_ids = frozenset(str(row[0]) for row in appends)
    return {
        "created": False,
        "sheet_title": sheet_title,
        "sheet_id": sheets[sheet_title],
        "quoted_title": quoted,
        "row_count": row_count,
        "rows": [list(row) for row in rows],
        "updates": updates,
        "appends": [list(row) for row in appends],
        "unchanged": unchanged,
        "new_ids": new_ids,
        "retained_reviewed": retained,
        "existing_max_row": max(positions.values(), default=1),
        **({"partial_revision": revision_binding} if revision_binding is not None else {}),
    }


def _apply_publish_plan(
    gateway: SheetsGateway,
    *,
    spreadsheet_id: str,
    plan: Mapping[str, Any],
) -> dict[str, Any]:
    rows = plan["rows"]
    quoted = str(plan["quoted_title"])
    row_count = int(plan["row_count"])
    new_ids = frozenset(plan["new_ids"])
    if plan["created"]:
        sheet_id = gateway.duplicate_sheet(
            spreadsheet_id, int(plan["template_sheet_id"]), str(plan["sheet_title"])
        )
        gateway.prepare_sheet(spreadsheet_id, sheet_id)
        gateway.clear_values(spreadsheet_id, f"{quoted}!A2:O{row_count}")
        gateway.update_values(spreadsheet_id, [{
            "range": f"{quoted}!A1:O{len(rows) + 1}",
            "majorDimension": "ROWS",
            "values": [HEADER, *rows],
        }])
        if rows:
            gateway.prepare_new_rows(spreadsheet_id, sheet_id, 2, len(rows) + 1)
        _verify_readback(
            gateway, spreadsheet_id, quoted, max(row_count, len(rows) + 1), rows,
            new_ids=new_ids,
        )
        return {"created": True, "appended": len(rows), "updated": 0, "unchanged": 0}

    sheet_id = int(plan["sheet_id"])
    revision_binding = plan.get("partial_revision")
    if revision_binding is None:
        gateway.prepare_sheet(spreadsheet_id, sheet_id)
    else:
        # Value-only existing-row revision preserves validation, format and chips.
        positions, existing = _scan_rows(gateway, spreadsheet_id, quoted, row_count)
        position = positions.get(revision_binding["review_id"])
        if position != revision_binding["row_number"]:
            raise PublicationError("partial revision bound row moved before application")
        actual = list(existing.get(position, []))
        actual.extend([""] * (len(HEADER) - len(actual)))
        expected = revision_binding["prior_row"] if plan["updates"] else revision_binding["revised_row"]
        if len(actual) != len(HEADER) or any(not _same_cell(actual[i], expected[i]) for i in range(len(HEADER))):
            raise PublicationError("partial revision full preimage changed before application")
    updates = plan["updates"]
    appends = plan["appends"]
    retained = plan.get("retained_reviewed", {})
    gateway.update_values(spreadsheet_id, updates)
    gateway.append_values(spreadsheet_id, f"{quoted}!A:O", appends)
    _prepare_appended_rows(
        gateway, spreadsheet_id, sheet_id, quoted,
        max(row_count, int(plan["existing_max_row"]) + len(appends)), new_ids,
    )
    _verify_readback(
        gateway,
        spreadsheet_id,
        quoted,
        max(row_count, int(plan["existing_max_row"]) + len(appends)),
        [retained.get(str(row[0]), row) for row in rows],
        new_ids=new_ids | (frozenset({revision_binding["review_id"]}) if revision_binding is not None else frozenset()),
    )
    return {
        "created": False,
        "appended": len(appends),
        "updated": int(bool(updates)) if revision_binding is not None else len(updates) // 2,
        "unchanged": int(plan["unchanged"]),
        **({"retained_reviewed": sorted(retained)} if retained else {}),
        **({"partial_revision": revision_binding} if revision_binding is not None else {}),
    }


def _publication_receipt(
    *, spreadsheet_id: str, sheet_title: str, rows: Sequence[Sequence[Any]], rows_digest: str | None = None,
) -> dict[str, Any]:
    payload = {
        "spreadsheet_id": spreadsheet_id,
        "sheet_title": sheet_title,
        "row_ids": [str(row[0]) for row in rows],
        "rows_sha256": rows_digest or "sha256:" + hashlib.sha256(
            json.dumps(list(rows), separators=(",", ":"), sort_keys=True).encode("utf-8")
        ).hexdigest(),
    }
    identity = hashlib.sha256(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        **payload,
        "readback_id": f"sheet-readback/{identity}",
        "receipt_id": f"sheet-publication/{identity}",
    }


def _tombstone_note(tombstone: Mapping[str, Any]) -> str:
    receipt = tombstone.get("credited_overlap_receipt")
    if (
        not isinstance(receipt, Mapping)
        or receipt.get("schema_version") != "clockify-overlap-credit/v1"
    ):
        raise PublicationError("review tombstone lacks a valid credited-overlap receipt")
    digest = hashlib.sha256(
        json.dumps(receipt, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return f"credited-overlap sha256:{digest}"


def _apply_tombstones(
    gateway: SheetsGateway,
    *,
    spreadsheet_id: str,
    sheet_title: str,
    tombstones: Sequence[Mapping[str, Any]],
) -> int:
    if not tombstones:
        return 0
    metadata = gateway.spreadsheet(spreadsheet_id)
    sheets = _sheet_map(metadata)
    if sheet_title not in sheets:
        raise PublicationError("tombstones cannot create a review Sheet")
    quoted = _a1_title(sheet_title)
    row_count = _sheet_row_count(metadata, sheet_title)
    positions, existing = _scan_rows(
        gateway, spreadsheet_id, quoted, row_count
    )
    updates: list[Mapping[str, Any]] = []
    expected: dict[str, tuple[str, str, str]] = {}
    for tombstone in tombstones:
        review_id = stable_review_id(tombstone)
        row_number = positions.get(review_id)
        if row_number is None:
            raise PublicationError(
                f"review tombstone cannot append missing review ID: {review_id}"
            )
        prior = list(existing[row_number])
        prior.extend([""] * (len(HEADER) - len(prior)))
        note = _tombstone_note(tombstone)
        disposition = str(prior[9]).strip().casefold()
        status = str(prior[13]).strip().casefold()
        if disposition in {"approved", "posted"} or status in {"approved", "posted"}:
            raise PublicationError(
                f"approved or posted review ID cannot be superseded: {review_id}"
            )
        if disposition == status == "superseded" and str(prior[12]) == note:
            expected[review_id] = ("superseded", note, str(prior[14]))
            continue
        updates.append({
            "range": f"{quoted}!J{row_number}:N{row_number}",
            "values": [[
                "superseded", prior[10], prior[11], note, "superseded",
            ]],
        })
        expected[review_id] = ("superseded", note, str(prior[14]))
    gateway.update_values(spreadsheet_id, updates)
    _positions, readback = _scan_rows(
        gateway, spreadsheet_id, quoted, row_count
    )
    for review_id, (terminal, note, human_note) in expected.items():
        actual = list(readback[_positions[review_id]])
        actual.extend([""] * (len(HEADER) - len(actual)))
        if not (
            str(actual[9]) == terminal
            and str(actual[12]) == note
            and str(actual[13]) == terminal
            and str(actual[14]) == human_note
        ):
            raise PublicationError(
                f"Sheet readback does not match review tombstone: {review_id}"
            )
    return len(expected)


def _write_result(path: Path, document: Mapping[str, Any]) -> None:
    encoded = (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")
    if path.exists():
        if path.is_symlink() or not path.is_file() or path.read_bytes() != encoded:
            raise PublicationError("existing publication result differs")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _plan_monthly_unresolved(
    gateway: SheetsGateway, *, spreadsheet_id: str, sheet_title: str,
    rows: Sequence[Sequence[Any]],
    aliases: Mapping[str, Any] | None = None,
    source_dir: Path | None = None,
    historical_sources: Path | None = None,
    retain_provenance_debt: bool = False,
) -> dict[str, Any]:
    if any(len(row) != 12 or not str(row[0]).startswith("uev-") for row in rows):
        raise PublicationError("monthly unresolved row contract is invalid")
    ids = [row[0] for row in rows]
    if len(ids) != len(set(ids)):
        raise PublicationError("duplicate monthly stable evidence ID")
    source_handles, sources_handle = {}, None
    source_context = monthly_unresolved.MonthlySourceContext()
    if historical_sources is not None:
        try:
            source_handles, sources_handle = monthly_unresolved.load_historical_sources(
                historical_sources, source_context=source_context)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise PublicationError("monthly historical source bindings are invalid") from exc
    metadata = gateway.spreadsheet(spreadsheet_id)
    properties = [sheet.get("properties", {}) for sheet in metadata.get("sheets", [])
                  if sheet.get("properties", {}).get("title") == sheet_title]
    created = not properties
    if created and not rows:
        return {"sheet_title": sheet_title, "rows": [], "appends": [], "no_op": True}
    if created:
        months = ("January", "February", "March", "April", "May", "June",
                  "July", "August", "September", "October", "November", "December")
        match = re.fullmatch(r"([A-Za-z]+) ([0-9]{4}) unresolved evidence", sheet_title)
        if match is None or match[1] not in months or int(match[2]) < 1:
            raise PublicationError("monthly unresolved template tab is missing or invalid")
        month = months.index(match[1])
        year = int(match[2]) - (1 if month == 0 else 0)
        template_title = f"{months[month - 1]} {year:04d} unresolved evidence"
        properties = [sheet.get("properties", {}) for sheet in metadata.get("sheets", [])
                      if sheet.get("properties", {}).get("title") == template_title]
        if len(properties) != 1 or properties[0].get("hidden") is True:
            raise PublicationError("monthly unresolved template tab is missing or invalid")
        template = properties[0]
        grid = template.get("gridProperties", {})
        if (not isinstance(grid, Mapping)
                or type(template.get("sheetId")) is not int or template["sheetId"] < 0
                or type(grid.get("rowCount")) is not int or grid["rowCount"] < 2
                or type(grid.get("columnCount")) is not int or grid["columnCount"] < 12):
            raise PublicationError("monthly unresolved template tab is missing or invalid")
        template_rows = gateway.values(spreadsheet_id, f"{_a1_title(template_title)}!A1:L{grid['rowCount']}")
        # The new month continues the previous month's layout (current or legacy header).
        if (not template_rows
                or template_rows[0] not in (monthly_unresolved.HEADER, monthly_unresolved.LEGACY_HEADER)
                or not any(any(value != "" for value in row) for row in template_rows[1:])):
            raise PublicationError("monthly unresolved template tab is missing or invalid")
    if len(properties) != 1 or properties[0].get("hidden") is True:
        raise PublicationError("visible monthly unresolved tab is missing or hidden")
    prop = properties[0]
    grid = prop.get("gridProperties", {})
    if grid.get("columnCount", 0) < 12:
        raise PublicationError("monthly unresolved tab grid is invalid")
    if created:
        existing = [list(template_rows[0])]
    else:
        range_name = f"{_a1_title(sheet_title)}!A1:L{grid['rowCount']}"
        existing = gateway.values(spreadsheet_id, range_name)
    if not existing or existing[0] not in (monthly_unresolved.HEADER, monthly_unresolved.LEGACY_HEADER):
        raise PublicationError("monthly unresolved header differs")
    layout = monthly_unresolved.LEGACY_LAYOUT if existing[0] == monthly_unresolved.LEGACY_HEADER else None
    rows = monthly_unresolved.rows_for_layout([list(row) for row in rows], layout)
    if type(prop.get("sheetId")) is not int or prop["sheetId"] < 0:
        raise PublicationError("monthly unresolved sheet identity is invalid")
    by_id = {}
    for raw in existing[1:]:
        if not any(value != "" for value in raw):
            continue
        if len(raw) > 12:
            raise PublicationError("monthly unresolved existing row width differs")
        prior = list(raw) + [""] * (12 - len(raw))
        identity = str(prior[0])
        if not identity or identity in by_id:
            raise PublicationError("blank or duplicate existing monthly stable evidence ID")
        by_id[identity] = prior
    appends = []
    aliases = aliases or {}
    canonical_aliases = []
    retained_debt = []
    for row in rows:
        prior = by_id.get(row[0])
        alias = aliases.get(row[0])
        if alias is not None:
            if (alias["spreadsheet_id"] != spreadsheet_id or alias["sheet_title"] != sheet_title
                or alias["sheet_id"] != prop["sheetId"] or prior is None
                or monthly_unresolved.machine_digest(prior) != monthly_unresolved.machine_digest(alias["machine_row"])):
                raise PublicationError("monthly source alias target or pinned machine cells conflict")
            continue
        if prior is None:
            appends.append(list(row))
        elif any(not _same_cell(prior[index], row[index]) for index in (*range(10), 11)):
            if source_dir is None:
                raise PublicationError(f"monthly machine-field conflict: {row[0]}")
            try:
                canonical_aliases.append(monthly_unresolved.canonical_source_alias(
                    source_dir, list(row), prior, layout=layout, historical_sources=source_handles,
                    source_context=source_context))
            except (OSError, KeyError, TypeError, ValueError) as exc:
                if not retain_provenance_debt or str(exc) != "canonical alias historical source is unsafe":
                    raise PublicationError(f"monthly canonical machine-field conflict: {row[0]}") from exc
                try:
                    retained_debt.append(monthly_unresolved.prepare_retained_debt(source_dir, list(row), prior,
                        spreadsheet_id=spreadsheet_id, sheet_title=sheet_title, layout=layout,
                        historical_sources=source_handles))
                except (OSError, KeyError, TypeError, ValueError) as debt_error:
                    raise PublicationError(f"monthly canonical machine-field conflict: {row[0]}") from debt_error
    if appends and len(existing) < 2 and grid["rowCount"] < 2:
        raise PublicationError("monthly unresolved tab lacks a native data-row exemplar")
    if retained_debt:
        try:
            monthly_unresolved.validate_retained_debt(source_dir, [list(row) for row in rows], retained_debt,
                spreadsheet_id=spreadsheet_id, sheet_title=sheet_title, layout=layout)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise PublicationError("retained provenance source projection differs") from exc
    return {"sheet_title": sheet_title, "sheet_id": None if created else prop["sheetId"],
            "created": created, **({"template_sheet_id": prop["sheetId"]} if created else {}),
            "grid_rows": grid["rowCount"],
            "existing": existing, "appends": appends, "rows": [list(row) for row in rows], "aliases": aliases,
            "canonical_aliases": canonical_aliases, "layout": layout, "historical_sources": sources_handle,
            **({"canonical_source_context": source_context} if canonical_aliases else {}),
            **({"retained_provenance_debt": retained_debt, "retained_source_dir": source_dir} if retained_debt else {})}


def _retained_monthly_preflight(
    gateway: SheetsGateway, *, spreadsheet_id: str, plan: Mapping[str, Any],
) -> tuple[Sequence[Sequence[Any]], list[str] | None]:
    title = str(plan["sheet_title"])
    existing = plan["existing"]
    def padded(row: Sequence[Any]) -> list[Any]:
        return list(row) + [""] * (12 - len(row))

    retained_digests = None
    if plan.get("canonical_source_context") is not None:
        try:
            plan["canonical_source_context"].assert_unchanged()
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise PublicationError("canonical monthly source changed before append") from exc
    if plan.get("retained_provenance_debt"):
        try:
            retained_digests = monthly_unresolved.validate_retained_debt(plan["retained_source_dir"], plan["rows"],
                plan["retained_provenance_debt"], spreadsheet_id=spreadsheet_id, sheet_title=title, layout=plan["layout"])
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise PublicationError("retained provenance source changed before append") from exc
        # A human may edit K after planning. No machine-cell/preimage drift may
        # cause even an independent append before it is detected.
        fresh = gateway.values(spreadsheet_id, f"{_a1_title(title)}!A1:L{plan['grid_rows']}")
        if (len(fresh) != len(existing) or any(
                any(not _same_cell(padded(a)[index], padded(b)[index]) for index in (*range(10), 11))
                for a, b in zip(fresh, existing, strict=True))):
            raise PublicationError("retained provenance preimage changed before append")
        existing = fresh
    return existing, retained_digests


def _apply_monthly_unresolved(
    gateway: SheetsGateway, *, spreadsheet_id: str, plan: Mapping[str, Any],
) -> dict[str, Any]:
    title = str(plan["sheet_title"])
    if plan.get("no_op"):
        return {"appended": 0, "unchanged": 0,
                **_publication_receipt(spreadsheet_id=spreadsheet_id, sheet_title=title, rows=[])}
    existing, retained_digests = _retained_monthly_preflight(gateway, spreadsheet_id=spreadsheet_id, plan=plan)
    appends = plan["appends"]
    def padded(row: Sequence[Any]) -> list[Any]:
        return list(row) + [""] * (12 - len(row))

    sheet_id = plan["sheet_id"]
    if plan.get("created"):
        sheet_id = gateway.open_monthly_tab(spreadsheet_id, plan["template_sheet_id"], title, plan["grid_rows"])
    if appends:
        gateway.append_monthly_rows(
            spreadsheet_id, sheet_id, len(existing) + 1, plan["grid_rows"], appends,
            **({"exemplar_row": 2} if len(existing) == 1 else {}),
        )
    count = max(plan["grid_rows"], len(existing) + len(appends))
    observed = gateway.values(spreadsheet_id, f"{_a1_title(title)}!A1:L{count}")
    expected = [*existing, *appends]
    # A retry's existing K is human-owned; the exact old prefix must survive.
    if len(observed) != len(expected) or any(padded(a) != padded(b) for a, b in zip(observed, expected, strict=True)):
        raise PublicationError("monthly unresolved exact readback differs")
    result = {"appended": len(appends), "unchanged": len(plan["rows"]) - len(appends), "sheet_id": sheet_id,
              **_publication_receipt(spreadsheet_id=spreadsheet_id, sheet_title=title, rows=plan["rows"])}
    if plan.get("retained_provenance_debt"):
        debt = plan["retained_provenance_debt"]
        result.update(_publication_receipt(spreadsheet_id=spreadsheet_id, sheet_title=title, rows=plan["rows"],
            rows_digest=monthly_unresolved.retained_rows_digest([row[0] for row in plan["rows"]], retained_digests)))
        by_id = {row[0]: padded(row) for row in observed[1:] if row}
        evidence = {"schema_version": monthly_unresolved.RETAINED_READBACK_SCHEMA,
            "spreadsheet_id": spreadsheet_id, "sheet_title": title, "sheet_id": sheet_id,
            "layout": plan["layout"], "row_ids": [entry["stable_evidence_id"] for entry in debt],
            "machine_row_digests": [monthly_unresolved.retained_row_digest(by_id[entry["stable_evidence_id"]]) for entry in debt]}
        evidence["sha256"] = monthly_unresolved._value_digest(evidence)
        monthly_unresolved.validate_retained_readback(evidence, debt, spreadsheet_id=spreadsheet_id, sheet_title=title)
        result.update(retained_provenance_debt=debt, retained_target_readback=evidence)
    if plan["aliases"]:
        result["source_aliases"] = monthly_unresolved.alias_metadata(plan["rows"], plan["aliases"])
    if plan["canonical_aliases"]:
        result["canonical_source_aliases"] = plan["canonical_aliases"]
    if plan["historical_sources"] is not None:
        result["historical_sources"] = plan["historical_sources"]
    if plan["layout"] is not None and not plan.get("retained_provenance_debt"):
        by_id = {row[0]: padded(row) for row in observed[1:] if row}
        evidence = {
            "schema_version": "monthly-unresolved-target-readback/v1",
            "spreadsheet_id": spreadsheet_id, "sheet_title": title, "sheet_id": sheet_id,
            "header": observed[0],
            "machine_rows": [[*by_id[row[0]][:10], "", by_id[row[0]][11]] for row in plan["rows"]],
        }
        result["monthly_layout"] = plan["layout"]
        result["monthly_target_readback"] = {**evidence, "sha256": monthly_unresolved.target_readback_digest(evidence)}
    return result


def publish_monthly_unresolved(
    gateway: SheetsGateway, *, spreadsheet_id: str, sheet_title: str,
    rows: Sequence[Sequence[Any]],
    aliases: Mapping[str, Any] | None = None,
    source_dir: Path | None = None,
    historical_sources: Path | None = None,
    retain_provenance_debt: bool = False,
) -> dict[str, Any]:
    plan = _plan_monthly_unresolved(gateway, spreadsheet_id=spreadsheet_id, sheet_title=sheet_title, rows=rows, aliases=aliases,
                                   source_dir=source_dir, historical_sources=historical_sources,
                                   retain_provenance_debt=retain_provenance_debt)
    return _apply_monthly_unresolved(gateway, spreadsheet_id=spreadsheet_id, plan=plan)


def _pending_plan_preserving_review_humans(gateway: SheetsGateway, *, spreadsheet_id: str,
        sheet_title: str, selection: Mapping[str, Any]) -> dict[str, Any]:
    """Retried accepted rows keep human cells; transition targets stay exact."""
    from scripts import clockify_pending_review_selection as pending
    metadata = gateway.spreadsheet(spreadsheet_id)
    positions, existing = _scan_rows(gateway, spreadsheet_id, _a1_title(sheet_title), _sheet_row_count(metadata, sheet_title))
    def reviewed(row: Sequence[Any]) -> list[Any]:
        expected = list(row)
        if row[0] in positions:
            live = list(existing[positions[row[0]]]) + [""] * (len(HEADER) - len(existing[positions[row[0]]]))
            for index in HUMAN_COLUMNS:
                expected[index] = live[index]
        return expected
    planning = {**selection, "rows": [reviewed(row) for row in selection["rows"]],
                "prior": [{**record, "row": reviewed(record["row"])} if record["disposition"] == "retain" else record
                          for record in selection["prior"]]}
    return pending.plan(gateway, spreadsheet_id=spreadsheet_id, sheet_title=sheet_title, selection=planning)


def publish_proposal_partitions(
    gateway: SheetsGateway,
    *,
    spreadsheet_id: str,
    sheet_title: str,
    template_title: str,
    proposals: Sequence[Mapping[str, Any]],
    tombstones: Sequence[Mapping[str, Any]] = (),
    run_id: str,
    project_allowlist: Mapping[str, str],
    monthly_rows: Sequence[Sequence[Any]] | None = None,
    monthly_aliases: Mapping[str, Any] | None = None,
    monthly_source_dir: Path | None = None,
    meeting_bindings: Path | None = None,
    source_dir: Path | None = None,
    monthly_historical_sources: Path | None = None,
    pending_selection: Path | None = None,
    presentation: Path | None = None,
    existing_publication: Path | None = None,
    review_batch_publication: Path | None = None,
    retain_provenance_debt: bool = False,
) -> dict[str, Any]:
    batch_projection = None
    batch_child_plan = []
    if review_batch_publication is not None:
        if source_dir is None or any((meeting_bindings, pending_selection, presentation)) or tombstones:
            raise PublicationError("prepared review batches require native sources and no competing primary projection")
        try:
            from scripts import clockify_review_batch_publication as prepared_batches
            batch_projection = prepared_batches.project(path=review_batch_publication,
                source_dir=source_dir, proposals=proposals, run_id=run_id,
                spreadsheet_id=spreadsheet_id, sheet_title=sheet_title, project_allowlist=project_allowlist)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise PublicationError("prepared review publication binding is invalid") from exc
    if existing_publication is not None:
        try:
            from scripts import clockify_publication_presentation as display
            gateway = display.OperatorReadbackGateway(existing_publication)
            gateway.spreadsheet(spreadsheet_id)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise PublicationError("operator publication readback is invalid") from exc
    selection = selection_plan = None
    if pending_selection is not None:
        if source_dir is None or meeting_bindings is not None or tombstones:
            raise PublicationError("pending selection requires its native source and no competing portfolio projection")
        try:
            from scripts import clockify_pending_review_selection as pending
            selection = pending.verify(bindings_path=pending_selection, source_dir=source_dir, proposals=proposals,
                                       spreadsheet_id=spreadsheet_id, sheet_title=sheet_title, run_id=run_id,
                                       project_allowlist=project_allowlist)
            selection_plan = (_pending_plan_preserving_review_humans(gateway, spreadsheet_id=spreadsheet_id,
                sheet_title=sheet_title, selection=selection) if "reason_projection" in selection["receipt"] or existing_publication is not None
                else pending.plan(gateway, spreadsheet_id=spreadsheet_id, sheet_title=sheet_title, selection=selection))
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise PublicationError("pending review selection is invalid") from exc
    proposal_partitions: tuple[tuple[str, list[Mapping[str, Any]]], ...] = (
        (sheet_title, [
            proposal for proposal in proposals
            if proposal.get("routing_disposition") != "unresolved-routing"
        ]),
        ("unresolved-evidence", [
            proposal for proposal in proposals
            if proposal.get("routing_disposition") == "unresolved-routing"
        ]),
    )
    partitions = [
        (
            destination,
            [
                proposal_row(proposal, run_id, project_allowlist=project_allowlist)
                for proposal in members
            ],
        )
        for destination, members in proposal_partitions
        if members and (monthly_rows is None or destination != "unresolved-evidence")
    ]
    if batch_projection is not None:
        partitions = [(sheet_title, batch_projection["rows"])] if batch_projection["rows"] else []
        batch_child_plan = prepared_batches.plan_children(gateway, spreadsheet_id=spreadsheet_id,
            sheet_title=sheet_title, projection=batch_projection)
    meeting_aliases: dict[str, list[dict[str, Any]]] = {}
    if selection is not None:
        partitions = [(sheet_title, selection["rows"]), *[(title, rows) for title, rows in partitions if title != sheet_title]]
    if meeting_bindings is not None:
        if source_dir is None or Path(source_dir).name != run_id:
            raise PublicationError("meeting representation current source run differs")
        try:
            from scripts import clockify_meeting_publication_alias as meeting_alias
            all_rows = [proposal_row(proposal, run_id, project_allowlist=project_allowlist) for proposal in proposals]
            projected, aliases = meeting_alias.project(
                bindings_path=meeting_bindings, source_dir=source_dir,
                proposals=proposals, rows=all_rows,
                spreadsheet_id=spreadsheet_id, sheet_title=sheet_title,
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise PublicationError("meeting representation binding is invalid") from exc
        aliased = {alias["current_review_id"] for alias in aliases}
        selected: dict[str, list[list[Any]]] = {sheet_title: [], "unresolved-evidence": []}
        for proposal, row in zip(proposals, projected, strict=True):
            unresolved = proposal.get("routing_disposition") == "unresolved-routing"
            destination = "unresolved-evidence" if unresolved and stable_review_id(proposal) not in aliased else sheet_title
            if monthly_rows is None or destination != "unresolved-evidence":
                selected[destination].append(row)
        partitions = [(title, rows) for title, rows in selected.items() if rows]
        if aliases:
            meeting_aliases[sheet_title] = aliases
    presentation_proofs = {}
    if presentation is not None:
        if source_dir is None:
            raise PublicationError("presentation requires its native source")
        try:
            from scripts import clockify_publication_presentation as display
            projected_partitions = []
            for title, rows in partitions:
                rows, proof = display.project(path=presentation, source_dir=source_dir, run_id=run_id,
                    spreadsheet_id=spreadsheet_id, sheet_title=title, rows=rows, kind="primary")
                projected_partitions.append((title, rows))
                if proof is not None:
                    presentation_proofs[title] = proof
            partitions = projected_partitions
            if monthly_rows:
                title = monthly_unresolved.title_for_review(sheet_title)
                monthly_rows, proof = display.project(path=presentation, source_dir=source_dir, run_id=run_id,
                    spreadsheet_id=spreadsheet_id, sheet_title=title, rows=monthly_rows, kind="monthly")
                if proof is not None:
                    presentation_proofs[title] = proof
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise PublicationError("immutable publication presentation is invalid") from exc
    ids = [str(row[0]) for _destination, rows in partitions for row in rows]
    if len(ids) != len(set(ids)):
        raise PublicationError("proposal input contains duplicate stable review IDs")
    tombstone_ids = [stable_review_id(row) for row in tombstones]
    if len(tombstone_ids) != len(set(tombstone_ids)) or set(ids) & set(tombstone_ids):
        raise PublicationError("proposal and tombstone review identities must be disjoint")
    plans = [
        _plan_publish(
            gateway,
            spreadsheet_id=spreadsheet_id,
            sheet_title=destination,
            template_title=template_title,
            rows=rows,
            preserved_ids=frozenset(alias["retained_review_id"] for alias in meeting_aliases.get(destination, [])),
        )
        for destination, rows in partitions
    ]
    monthly_plan = None
    if monthly_rows:
        monthly_plan = _plan_monthly_unresolved(
            gateway, spreadsheet_id=spreadsheet_id,
            sheet_title=monthly_unresolved.title_for_review(sheet_title), rows=monthly_rows, aliases=monthly_aliases,
            source_dir=monthly_source_dir,
            historical_sources=monthly_historical_sources,
            retain_provenance_debt=retain_provenance_debt,
        )
    publications: list[dict[str, Any]] = []
    if existing_publication is not None:
        if (tombstones or batch_child_plan or any(plan["created"] or plan["updates"] or plan["appends"] for plan in plans)
                or selection_plan is not None and selection_plan["updates"]
                or monthly_plan is not None and monthly_plan["appends"]):
            raise PublicationError("existing publication does not satisfy native readback contract")
        for title, rows in partitions:
            item = _publication_receipt(spreadsheet_id=spreadsheet_id, sheet_title=title, rows=rows)
            if title in presentation_proofs:
                item["presentation"] = presentation_proofs[title]
            if selection is not None and title == sheet_title:
                item["pending_selection"] = selection["receipt"]
            if batch_projection is not None and title == sheet_title:
                item["review_batches"] = batch_projection["receipt"]
            item["existing_publication"] = {"verification_basis": "immutable_operator_readback",
                "operator_receipt": gateway.handle, "rows": [list(row) for row in rows]}
            display.verify_existing(item["existing_publication"], item)
            publications.append(item)
        if monthly_plan is not None:
            item = _apply_monthly_unresolved(gateway, spreadsheet_id=spreadsheet_id, plan=monthly_plan)
            title = monthly_plan["sheet_title"]
            if title in presentation_proofs:
                item["presentation"] = presentation_proofs[title]
            item["existing_publication"] = {"verification_basis": "immutable_operator_readback",
                "operator_receipt": gateway.handle, "rows": monthly_plan["rows"]}
            display.verify_existing(item["existing_publication"], item)
            publications.append(item)
        return {"schema_version": "sheet-publication-result/v1", "status": "verified-existing",
                "external_writes": False, "clockify_writes": 0, "terminal_updates": 0, "publications": publications}
    if monthly_plan is not None:
        # Check protected monthly/source preimages before even primary effects;
        # the monthly apply repeats this check for drift during primary writes.
        _retained_monthly_preflight(gateway, spreadsheet_id=spreadsheet_id, plan=monthly_plan)
    for (destination, rows), plan in zip(partitions, plans, strict=True):
        result = _apply_publish_plan(
            gateway, spreadsheet_id=spreadsheet_id, plan=plan,
        )
        publications.append({
            "sheet_title": destination,
            "row_count": len(rows),
            **_publication_receipt(
                spreadsheet_id=spreadsheet_id, sheet_title=destination, rows=rows,
            ),
            **result,
            **({"meeting_aliases": meeting_aliases[destination]} if destination in meeting_aliases else {}),
            **({"presentation": presentation_proofs[destination]} if destination in presentation_proofs else {}),
            **({"pending_selection": selection["receipt"]} if selection is not None and destination == sheet_title else {}),
            **({"review_batches": batch_projection["receipt"]} if batch_projection is not None and destination == sheet_title else {}),
        })
    if monthly_plan is not None:
        publications.append({
            "sheet_title": monthly_plan["sheet_title"], "row_count": len(monthly_rows),
            **_apply_monthly_unresolved(gateway, spreadsheet_id=spreadsheet_id, plan=monthly_plan),
            **({"presentation": presentation_proofs[monthly_plan["sheet_title"]]} if monthly_plan["sheet_title"] in presentation_proofs else {}),
        })
    terminal_updates = 0
    if batch_projection is not None:
        terminal_updates += prepared_batches.retire_children(gateway, spreadsheet_id=spreadsheet_id,
            sheet_title=sheet_title, plans=batch_child_plan, parent_rows=batch_projection["rows"])
    if selection_plan is not None:
        terminal_updates += pending.apply(gateway, spreadsheet_id=spreadsheet_id, plan=selection_plan)
    for destination, members in (
        (
            sheet_title,
            [
                row for row in tombstones
                if row.get("routing_disposition") != "unresolved-routing"
            ],
        ),
        (
            "unresolved-evidence",
            [
                row for row in tombstones
                if row.get("routing_disposition") == "unresolved-routing"
            ],
        ),
    ):
        terminal_updates += _apply_tombstones(
            gateway,
            spreadsheet_id=spreadsheet_id,
            sheet_title=destination,
            tombstones=members,
        )
    return {
        "schema_version": "sheet-publication-result/v1",
        "publications": publications,
        "terminal_updates": terminal_updates,
        "clockify_writes": 0,
        **({"pending_selection": selection["receipt"]} if selection is not None else {}),
    }


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _routing_allowlist(path: Path, replay: Mapping[str, Any]) -> dict[str, str]:
    try:
        content = path.read_bytes()
        routing = json.loads(content)
    except (OSError, json.JSONDecodeError) as exc:
        raise PublicationError("routing snapshot is missing or invalid") from exc
    binding = replay.get("reconciliation_binding")
    expected = binding.get("routing_sha256") if isinstance(binding, Mapping) else None
    actual = "sha256:" + hashlib.sha256(content).hexdigest()
    if not isinstance(expected, str) or expected != actual:
        raise PublicationError("routing snapshot digest does not match replay integrity")
    return project_allowlist(routing)


def _verify_consolidated_values(
    gateway: GwsSheetsGateway, spreadsheet_id: str, titles: Mapping[str, str],
    tabs: Mapping[str, list[list[Any]]],
) -> None:
    for title, expected in tabs.items():
        width = len(expected[0])
        actual = gateway.values(spreadsheet_id, f"{_a1_title(titles[title])}!A:{chr(64 + width)}")
        if [row + [""] * (width - len(row)) for row in actual] != expected:
            raise PublicationError("consolidated report readback differs")


def _write_consolidated_tabs(
    gateway: GwsSheetsGateway, spreadsheet_id: str, tabs: Mapping[str, list[list[Any]]],
) -> bool:
    """Stage exact values in hidden tabs and expose all three in one atomic rename."""
    if set(tabs) != set(report_gate.TAB_NAMES):
        raise PublicationError("R12: consolidated publication requires all three report tabs")
    header, *approval = tabs[report_gate.APPROVAL]
    if ("Gate Status" not in header or "Gate Version" not in header
            or any(len(row) != len(header) or row[header.index("Gate Status")] != "PASS"
                   or row[header.index("Gate Version")] != report_gate.VERSION for row in approval)):
        raise PublicationError("R12: approval rows require PASS and the current gate version")
    titles = {title: title for title in report_gate.TAB_NAMES}
    metadata = _sheet_map(gateway.spreadsheet(spreadsheet_id))
    final = set(titles) & metadata.keys()
    if final:
        if final != titles.keys():
            raise PublicationError("consolidated destination has only part of the three-tab report")
        _verify_consolidated_values(gateway, spreadsheet_id, titles, tabs)
        return False
    digest = portfolio_replay._digest(tabs).split(":")[-1][:20]
    staged = {title: f"Clockify Gate {digest} {index}" for index, title in enumerate(titles, 1)}
    staged_exists = set(staged.values()) & metadata.keys()
    if staged_exists and staged_exists != set(staged.values()):
        raise PublicationError("consolidated staging tabs are incomplete")

    def batch(requests: list[dict]) -> None:
        gateway._call([
            "spreadsheets", "batchUpdate", "--params", json.dumps({"spreadsheetId": spreadsheet_id}),
            "--json", json.dumps({"requests": requests}, ensure_ascii=False),
        ])

    if not staged_exists:
        batch([{"addSheet": {"properties": {
            "title": staged[title], "hidden": True,
            "gridProperties": {"rowCount": max(2, len(rows)), "columnCount": len(rows[0]), "frozenRowCount": 1},
        }}} for title, rows in tabs.items()])
    metadata = _sheet_map(gateway.spreadsheet(spreadsheet_id))
    ranges = [{"range": f"{_a1_title(staged[title])}!A{index}", "values": [row]}
              for title, rows in tabs.items() for index, row in enumerate(rows, 1)]
    gateway.update_values(spreadsheet_id, ranges)
    _verify_consolidated_values(gateway, spreadsheet_id, staged, tabs)
    batch([{"updateSheetProperties": {
        "properties": {"sheetId": metadata[staged[title]], "title": title, "hidden": False},
        "fields": "title,hidden",
    }} for title in titles])
    _verify_consolidated_values(gateway, spreadsheet_id, titles, tabs)
    return True


def run_consolidated_publication(args: argparse.Namespace) -> int:
    from scripts import clockify_review_batch_publication as prepared_batches

    routing_path = args.routing_snapshot or Path(__file__).resolve().parents[1] / "routing.json"
    try:
        routing = _json(routing_path)
        segments = report_gate.load_input(args.consolidated_report)
        report = verify_portfolio_gates({"segments": segments}, {}, {}, "", report_routing=routing)
        tabs = prepared_batches.consolidated_tab_rows(report, routing)
        wrote = args.enable_write and _write_consolidated_tabs(GwsSheetsGateway(), args.spreadsheet_id, tabs)
        result = {
            "status": "published" if args.enable_write else "dry_run",
            "external_writes": wrote, "clockify_writes": 0, **report["summary"],
        }
        if args.result_output is not None:
            _write_result(args.result_output, result)
        print(json.dumps(result, sort_keys=True))
    except (OSError, KeyError, TypeError, ValueError, PublicationError) as exc:
        print(f"Clockify consolidated publication failed ({type(exc).__name__})", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spreadsheet-id", required=True)
    parser.add_argument("--sheet-title")
    parser.add_argument("--template-title", default="Proposals")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--proposals", type=Path)
    source.add_argument("--portfolio-repair", type=Path)
    source.add_argument("--consolidated-report", type=Path)
    parser.add_argument("--quality-report", type=Path)
    parser.add_argument("--replay-integrity", type=Path)
    parser.add_argument("--routing-snapshot", type=Path)
    parser.add_argument("--review-tombstones", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--result-output", type=Path)
    parser.add_argument("--enable-write", action="store_true")
    parser.add_argument("--monthly-unresolved", action="store_true")
    parser.add_argument("--retain-provenance-debt", action="store_true")
    parser.add_argument("--monthly-unresolved-alias-proof", type=Path)
    parser.add_argument("--monthly-unresolved-historical-sources", type=Path)
    parser.add_argument("--meeting-publication-bindings", type=Path)
    parser.add_argument("--pending-review-selection", type=Path)
    parser.add_argument("--publication-presentation", type=Path)
    parser.add_argument("--verify-existing-publication", type=Path)
    parser.add_argument("--review-batch-publication", type=Path)
    args = parser.parse_args(argv)
    if args.consolidated_report is not None:
        if any((args.sheet_title, args.quality_report, args.replay_integrity, args.run_id,
                args.monthly_unresolved, args.retain_provenance_debt, args.review_tombstones,
                args.monthly_unresolved_alias_proof, args.monthly_unresolved_historical_sources,
                args.meeting_publication_bindings, args.pending_review_selection, args.publication_presentation,
                args.verify_existing_publication, args.review_batch_publication)):
            parser.error("--consolidated-report cannot be combined with legacy publication options")
        return run_consolidated_publication(args)
    if not all((args.sheet_title, args.quality_report, args.replay_integrity, args.run_id)):
        parser.error("legacy publication requires --sheet-title, --quality-report, --replay-integrity, and --run-id")
    if args.retain_provenance_debt and not (args.monthly_unresolved and args.proposals is not None):
        parser.error("retained provenance debt requires --monthly-unresolved and --proposals")
    if args.review_batch_publication is not None and (args.proposals is None or any((
            args.meeting_publication_bindings, args.pending_review_selection, args.publication_presentation,
            args.review_tombstones))):
        parser.error("prepared review batches require --proposals without competing primary projections")
    if args.monthly_unresolved_historical_sources is not None and not (args.monthly_unresolved and args.proposals is not None):
        parser.error("monthly historical sources require --monthly-unresolved and --proposals")

    quality = _json(args.quality_report)
    replay = _json(args.replay_integrity)
    if args.portfolio_repair is not None:
        if args.verify_existing_publication is not None:
            parser.error("existing publication verification requires --proposals")
        if args.publication_presentation is not None:
            parser.error("publication presentation requires --proposals")
        if args.pending_review_selection is not None:
            parser.error("pending review selection requires --proposals")
        if args.meeting_publication_bindings is not None:
            parser.error("meeting publication bindings require --proposals")
        portfolio = _json(args.portfolio_repair)
        if not isinstance(portfolio, Mapping):
            raise PublicationError("portfolio repair input must be a JSON object")
        verify_portfolio_gates(portfolio, quality, replay, args.run_id)
        rows = [portfolio_row(row, args.run_id) for row in portfolio["activities"]]
    else:
        if args.routing_snapshot is None:
            parser.error("--routing-snapshot is required with --proposals")
        projects = _routing_allowlist(args.routing_snapshot, replay)
        proposals = _json(args.proposals)
        if not isinstance(proposals, list) or not all(
            isinstance(row, dict) for row in proposals
        ):
            raise PublicationError("proposals input must be a JSON array of objects")
        verify_gates(proposals, quality, replay, args.run_id)
        validate_recovery_proposal_groups(proposals)
        tombstones: list[dict[str, Any]] = []
        if args.review_tombstones is not None:
            raw_tombstones = _json(args.review_tombstones)
            accounting = _json(args.review_tombstones.parent / "work-accounting-result.json")
            if (
                not isinstance(raw_tombstones, list)
                or not all(isinstance(row, dict) for row in raw_tombstones)
                or raw_tombstones != accounting.get("review_tombstones")
            ):
                raise PublicationError(
                    "review tombstones do not match the replay-bound accounting result"
                )
            tombstones = raw_tombstones
        rows = [
            proposal_row(proposal, args.run_id, project_allowlist=projects)
            for proposal in proposals
        ]
        if args.review_batch_publication is not None:
            try:
                from scripts import clockify_review_batch_publication as prepared_batches
                preview = prepared_batches.project(path=args.review_batch_publication,
                    source_dir=args.proposals.parent, proposals=proposals, run_id=args.run_id,
                    spreadsheet_id=args.spreadsheet_id, sheet_title=args.sheet_title, project_allowlist=projects)
                rows = preview["rows"]
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                raise PublicationError("prepared review publication binding is invalid") from exc
        monthly_rows = None
        monthly_aliases = None
        if args.monthly_unresolved:
            try:
                monthly_unresolved.verify_replay_artifacts(args.proposals.parent, args.replay_integrity.parent, replay)
                monthly_rows = monthly_unresolved.project_rows(args.proposals.parent)
                if args.monthly_unresolved_alias_proof is not None:
                    monthly_aliases = monthly_unresolved.load_alias_proofs(args.monthly_unresolved_alias_proof, args.proposals.parent)
                if args.monthly_unresolved_historical_sources is not None:
                    monthly_unresolved.load_historical_sources(args.monthly_unresolved_historical_sources)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise PublicationError("monthly unresolved source/replay projection is invalid") from exc
    meeting_preview_aliases = []
    selection_preview = None
    if args.pending_review_selection is not None:
        if args.meeting_publication_bindings is not None or tombstones:
            raise PublicationError("pending selection conflicts with another portfolio projection")
        try:
            from scripts import clockify_pending_review_selection as pending
            selection_preview = pending.verify(bindings_path=args.pending_review_selection, source_dir=args.proposals.parent,
                                               proposals=proposals, spreadsheet_id=args.spreadsheet_id,
                                               sheet_title=args.sheet_title, run_id=args.run_id, project_allowlist=projects)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise PublicationError("pending review selection is invalid") from exc
    meeting_binding_handle = None
    if args.meeting_publication_bindings is not None:
        try:
            from scripts import clockify_meeting_publication_alias as meeting_alias
            if args.proposals.parent.name != args.run_id:
                raise ValueError("meeting representation current source run differs")
            meeting_binding_handle = meeting_alias.artifact_handle(args.meeting_publication_bindings)
            _projected, meeting_preview_aliases = meeting_alias.project(
                bindings_path=args.meeting_publication_bindings, source_dir=args.proposals.parent,
                proposals=proposals, rows=rows,
                spreadsheet_id=args.spreadsheet_id, sheet_title=args.sheet_title,
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise PublicationError("meeting representation binding is invalid") from exc
    if args.publication_presentation is not None:
        try:
            from scripts import clockify_publication_presentation as display
            display_rows = selection_preview["rows"] if selection_preview is not None else rows
            display.project(path=args.publication_presentation, source_dir=args.proposals.parent, run_id=args.run_id,
                spreadsheet_id=args.spreadsheet_id, sheet_title=args.sheet_title, rows=display_rows, kind="primary")
            if monthly_rows:
                display.project(path=args.publication_presentation, source_dir=args.proposals.parent, run_id=args.run_id,
                    spreadsheet_id=args.spreadsheet_id, sheet_title=monthly_unresolved.title_for_review(args.sheet_title), rows=monthly_rows, kind="monthly")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise PublicationError("immutable publication presentation is invalid") from exc
    if not args.enable_write and args.verify_existing_publication is None:
        print(json.dumps({
            "status": "dry_run",
            "external_writes": False,
            "sheet_title": args.sheet_title,
            "rows": len(rows),
            **({"pending_selection": selection_preview["receipt"], "selected_rows": len(selection_preview["rows"])} if selection_preview is not None else {}),
            **({"meeting_aliases": len(meeting_preview_aliases)} if meeting_binding_handle is not None else {}),
        }, sort_keys=True))
        return 0
    if args.enable_write and args.verify_existing_publication is not None:
        parser.error("existing publication verification cannot enable writes")
    gateway = None if args.verify_existing_publication is not None else GwsSheetsGateway()
    if args.proposals is not None:
        result = publish_proposal_partitions(
            gateway,
            spreadsheet_id=args.spreadsheet_id,
            sheet_title=args.sheet_title,
            template_title=args.template_title,
            proposals=proposals,
            tombstones=tombstones,
            run_id=args.run_id,
            project_allowlist=projects,
            monthly_rows=monthly_rows,
            monthly_aliases=monthly_aliases,
            monthly_source_dir=args.proposals.parent,
            meeting_bindings=args.meeting_publication_bindings,
            source_dir=args.proposals.parent,
            monthly_historical_sources=args.monthly_unresolved_historical_sources,
            pending_selection=args.pending_review_selection,
            presentation=args.publication_presentation,
            existing_publication=args.verify_existing_publication,
            review_batch_publication=args.review_batch_publication,
            retain_provenance_debt=args.retain_provenance_debt,
        )
    else:
        result = publish(
            gateway,
            spreadsheet_id=args.spreadsheet_id,
            sheet_title=args.sheet_title,
            template_title=args.template_title,
            rows=rows,
        )
    document = {"status": "published", "external_writes": True, **result}
    if meeting_binding_handle is not None:
        document["meeting_publication_bindings"] = meeting_binding_handle
    if args.proposals is not None and args.monthly_unresolved:
        document["publication_profile"] = monthly_unresolved.PROFILE
        if args.monthly_unresolved_alias_proof is not None:
            proof_path = args.monthly_unresolved_alias_proof
            document["publication_profile"] = monthly_unresolved.ALIAS_PROFILE
            document["publication_alias_proof"] = {"path": str(proof_path),
                "digest": "sha256:" + hashlib.sha256(proof_path.read_bytes()).hexdigest()}
    if args.result_output is not None:
        stable_document = document
        if args.proposals is not None:
            receipt_fields = (
                "spreadsheet_id", "sheet_title", "row_ids", "rows_sha256",
                "readback_id", "receipt_id",
            )
            stable_document = {
                "schema_version": document["schema_version"],
                "status": document["status"],
                "external_writes": document["external_writes"],
                "clockify_writes": document["clockify_writes"],
                "terminal_updates": document["terminal_updates"],
                "publications": [
                    {**{field: item[field] for field in receipt_fields},
                     **({"source_aliases": item["source_aliases"]} if "source_aliases" in item else {}),
                     **({"meeting_aliases": item["meeting_aliases"]} if "meeting_aliases" in item else {}),
                     **({"canonical_source_aliases": item["canonical_source_aliases"]} if "canonical_source_aliases" in item else {}),
                     **({"historical_sources": item["historical_sources"]} if "historical_sources" in item else {}),
                     **({field: item[field] for field in ("presentation", "pending_selection", "existing_publication", "review_batches") if field in item}),
                     **({field: item[field] for field in ("monthly_layout", "monthly_target_readback")} if "monthly_layout" in item else {})}
                    | ({field: item[field] for field in ("retained_provenance_debt", "retained_target_readback")}
                       if "retained_provenance_debt" in item else {})
                    for item in document["publications"]
                ],
            }
            for field in ("publication_profile", "publication_alias_proof", "meeting_publication_bindings", "pending_selection"):
                if field in document:
                    stable_document[field] = document[field]
        _write_result(args.result_output, stable_document)
        print(args.result_output.resolve())
    else:
        print(json.dumps(document, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

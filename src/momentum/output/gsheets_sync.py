"""Google Sheets synchronization via the official `gsheets` and `gdrive` CLIs.

Maintains the 8-tab online dashboard "台股強勢股動能篩選系統" inside Google Drive
`策略數據`:
  1. 大盤狀態總覽
  2. 選股結果_總表
  3. 策略一_選股
  4. 策略二_選股
  5. 策略三_選股
  6. 持股清單        (USER-MANAGED: system ONLY reads; NEVER overwrites user rows!)
  7. 持股出場檢查
  8. 歷史篩選紀錄    (append-only execution log)

CRITICAL INVARIANTS:
- Every `gsheets mutate batch` JSON write/append op MUST use the `"data"` key (NEVER `"values"`).
- Every write/append op uses `"value_input": "RAW"` so ETF codes like `"0050"` keep leading zeros.
- `持股清單` data rows (A2:F) are NEVER cleared or overwritten by `sync_intraday_1230` or
  `sync_postmarket_2100`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from momentum.models import Holding, MarketRegimeDay, RunReport
from momentum.output.excel_writer import (
    EXIT_CHECK_HEADERS,
    HOLDINGS_HEADERS,
    OVERVIEW_HEADERS,
    OVERVIEW_HISTORY_HEADERS,
    OVERVIEW_SECTION_TITLE,
    SCREENER_ALL_HEADERS,
    STRATEGY_SCREENER_HEADERS,
    _display_width,
    build_exit_check_rows,
    build_overview_history_rows,
    build_overview_summary_rows,
    build_screener_all_rows,
    build_strategy_banner,
    build_strategy_screener_rows,
    sanitize_cell_value,
    sort_candidates_by_rs,
)

logger = logging.getLogger(__name__)

SPREADSHEET_TITLE = "台股強勢股動能篩選系統"
SPREADSHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"

ALL_SHEET_NAMES: tuple[str, ...] = (
    "大盤狀態總覽",
    "選股結果_總表",
    "策略一_選股",
    "策略二_選股",
    "策略三_選股",
    "持股清單",
    "持股出場檢查",
    "歷史篩選紀錄",
)

HISTORY_HEADERS: list[str] = [
    "執行時間",
    "執行時段",
    "交易日期",
    "加權指數收盤",
    "策略一燈號",
    "策略二燈號",
    "策略三燈號",
    "符合選股檔數",
    "Top5標的",
    "觸發出場持股",
    "Shioaji剩餘流量(MB)",
]

# Minimum grid dimensions per sheet so wide tables (28 cols) never hit Sheets 26-col default limit
_SHEET_MIN_COLS: dict[str, int] = {
    "大盤狀態總覽": 16,
    "選股結果_總表": 30,
    "策略一_選股": 26,
    "策略二_選股": 26,
    "策略三_選股": 26,
    "持股清單": 8,
    "持股出場檢查": 26,
    "歷史篩選紀錄": 12,
}

_SHEET_URL_RE = re.compile(r"https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)")
_DEFAULT_TAB_NAMES = {"sheet1", "sheet 1", "工作表1", "工作表 1"}


def _rgb(hex_color: str) -> dict[str, float]:
    h = hex_color.lstrip("#")
    return {
        "red": int(h[0:2], 16) / 255.0,
        "green": int(h[2:4], 16) / 255.0,
        "blue": int(h[4:6], 16) / 255.0,
    }


def _sheet_cell(value: Any) -> Any:
    """Sanitize a cell value for strict JSON batch upload (no NaN/Inf/None)."""
    clean = sanitize_cell_value(value)
    if clean is None:
        return ""
    if isinstance(clean, bool):
        return "是" if clean else "否"
    return clean


def _sheet_rows(rows: list[list[Any]]) -> list[list[Any]]:
    return [[_sheet_cell(v) for v in row] for row in rows]


def _normalize_date_str(raw: str) -> str:
    text = raw.strip().lstrip("'")
    if not text:
        return ""
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    normalized = text.replace("/", "-")
    if "T" in normalized:
        normalized = normalized.split("T", 1)[0]
    elif " " in normalized:
        normalized = normalized.split(" ", 1)[0]
    parts = normalized.split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
    return normalized


def _parse_optional_float(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = sanitize_cell_value(raw)
        return float(val) if isinstance(val, (int, float)) else None
    text = str(raw).strip().lstrip("'")
    if not text:
        return None
    cleaned = text.replace(",", "").replace("NT$", "").replace("$", "").strip()
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return sanitize_cell_value(val)


def _extract_spreadsheet_id_and_url(stdout: str) -> tuple[str | None, str | None]:
    text = (stdout or "").strip()
    if not text:
        return None, None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            sid = (
                parsed.get("spreadsheetId")
                or parsed.get("spreadsheet_id")
                or parsed.get("id")
            )
            url = (
                parsed.get("spreadsheetUrl")
                or parsed.get("spreadsheet_url")
                or parsed.get("url")
            )
            if sid:
                sid_s = str(sid)
                return sid_s, str(url) if url else f"https://docs.google.com/spreadsheets/d/{sid_s}/edit"
    except json.JSONDecodeError:
        pass

    match = _SHEET_URL_RE.search(text)
    if match:
        sid_s = match.group(1)
        return sid_s, f"https://docs.google.com/spreadsheets/d/{sid_s}/edit"
    id_match = re.search(r"(?:spreadsheetId|ID|id)\s*[:=]\s*([A-Za-z0-9_-]{15,})", text)
    if id_match:
        sid_s = id_match.group(1)
        return sid_s, f"https://docs.google.com/spreadsheets/d/{sid_s}/edit"
    return None, None


def _parse_sheets_list(stdout: str) -> list[dict[str, Any]]:
    """Parse `gsheets readonly list-sheets --json` across CLI output shapes."""
    text = (stdout or "").strip()
    if not text:
        return []
    parsed = json.loads(text)
    raw_items: list[Any]
    if isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, dict):
        raw_items = parsed.get("sheets") or parsed.get("items") or []
    else:
        return []

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        props = item.get("properties") if isinstance(item.get("properties"), dict) else item
        title = props.get("title") or props.get("name")
        sheet_id = props.get("sheetId")
        if sheet_id is None:
            sheet_id = props.get("sheet_id")
        if sheet_id is None:
            sheet_id = props.get("id")
        grid = props.get("gridProperties") if isinstance(props.get("gridProperties"), dict) else {}
        if title is not None and sheet_id is not None:
            normalized.append(
                {
                    "title": str(title),
                    "sheet_id": int(sheet_id),
                    "row_count": int(grid.get("rowCount") or props.get("rowCount") or 1000),
                    "col_count": int(grid.get("columnCount") or props.get("columnCount") or 26),
                }
            )
    return normalized


def _parse_read_values(stdout: str) -> list[list[Any]]:
    """Parse `gsheets readonly read --json` across CLI output shapes."""
    text = (stdout or "").strip()
    if not text:
        return []
    parsed = json.loads(text)
    if parsed is None:
        return []
    if isinstance(parsed, list):
        return [list(r) if isinstance(r, list) else [r] for r in parsed]
    if isinstance(parsed, dict):
        vals = parsed.get("values") or parsed.get("rows") or parsed.get("data") or []
        if isinstance(vals, list):
            return [list(r) if isinstance(r, list) else [r] for r in vals]
    return []


def build_history_log_row(report: RunReport) -> list[Any]:
    """Build the 11-column summary row appended to 歷史篩選紀錄."""
    regime = report.regime_today
    close_val = sanitize_cell_value(regime.close) if regime else None
    if isinstance(close_val, (int, float)):
        close_val = round(float(close_val), 2)

    sorted_cands = sort_candidates_by_rs(report.candidates)
    top5 = ", ".join(f"{c.code} {c.name}" for c in sorted_cands[:5])

    triggered_exits: list[str] = []
    for ex in report.exit_results:
        momentum_triggered = (not ex.is_disposition) and (
            ex.cond1_triggered or ex.cond2_triggered or ex.cond3_triggered
        )
        if ex.hard_stop_triggered or momentum_triggered:
            triggered_exits.append(f"{ex.code}({ex.final_action})")
    exits_summary = ", ".join(triggered_exits) if triggered_exits else "無"

    rem_mb = sanitize_cell_value(report.shioaji_remaining_mb)
    if isinstance(rem_mb, (int, float)):
        rem_mb = round(float(rem_mb), 2)

    cand_count: Any = "" if report.session == "intraday_1230" else len(report.candidates)

    return _sheet_rows(
        [
            [
                report.run_time_tst,
                report.session,
                report.trade_date,
                close_val,
                regime.s1_light if regime else "",
                regime.s2_light if regime else "",
                regime.s3_light if regime else "",
                cand_count,
                top5,
                exits_summary,
                rem_mb,
            ]
        ]
    )[0]


def _traffic_light_colors(text: Any) -> tuple[str, str] | None:
    """Return (bg_hex, fg_hex) if text contains a traffic-light indicator."""
    if not isinstance(text, str):
        return None
    if "🔴" in text:
        return ("#F8CBAD", "#9C0006")
    if "🟠" in text:
        return ("#FCE4D6", "#B45309")
    if "🛡️" in text or "處置中" in text or "處置豁免" in text:
        return ("#D9E1F2", "#1F4E78")
    if "🟡" in text or "⚠️" in text:
        return ("#FFF2CC", "#806000")
    if "🟢" in text:
        return ("#E2EFDA", "#1E6B3A")
    return None


def _repeat_cell_req(
    sheet_id: int,
    start_row: int,
    end_row: int,
    start_col: int,
    end_col: int,
    *,
    bg_hex: str | None = None,
    fg_hex: str | None = None,
    bold: bool | None = None,
    font_size: int | None = None,
    h_align: str | None = None,
    wrap: bool | None = None,
    number_format: tuple[str, str] | None = None,
) -> dict[str, Any]:
    cell_fmt: dict[str, Any] = {}
    fields: list[str] = []

    if bg_hex is not None:
        cell_fmt["backgroundColor"] = _rgb(bg_hex)
        fields.append("userEnteredFormat.backgroundColor")

    text_fmt: dict[str, Any] = {}
    if fg_hex is not None:
        text_fmt["foregroundColor"] = _rgb(fg_hex)
        fields.append("userEnteredFormat.textFormat.foregroundColor")
    if bold is not None:
        text_fmt["bold"] = bold
        fields.append("userEnteredFormat.textFormat.bold")
    if font_size is not None:
        text_fmt["fontSize"] = font_size
        fields.append("userEnteredFormat.textFormat.fontSize")
    if text_fmt:
        cell_fmt["textFormat"] = text_fmt

    if h_align is not None:
        cell_fmt["horizontalAlignment"] = h_align
        fields.append("userEnteredFormat.horizontalAlignment")

    if wrap is not None:
        cell_fmt["wrapStrategy"] = "WRAP" if wrap else "OVERFLOW_CELL"
        fields.append("userEnteredFormat.wrapStrategy")

    if number_format is not None:
        fmt_type, pattern = number_format
        cell_fmt["numberFormat"] = {"type": fmt_type, "pattern": pattern}
        fields.append("userEnteredFormat.numberFormat")

    return {
        "repeatCell": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": start_row,
                "endRowIndex": end_row,
                "startColumnIndex": start_col,
                "endColumnIndex": end_col,
            },
            "cell": {"userEnteredFormat": cell_fmt},
            "fields": ",".join(fields),
        }
    }


def _freeze_req(sheet_id: int, rows: int, cols: int = 0) -> dict[str, Any]:
    return {
        "updateSheetProperties": {
            "properties": {
                "sheetId": sheet_id,
                "gridProperties": {
                    "frozenRowCount": rows,
                    "frozenColumnCount": cols,
                },
            },
            "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
        }
    }


def _col_width_req(sheet_id: int, col_index: int, pixel_size: int) -> dict[str, Any]:
    return {
        "updateDimensionProperties": {
            "range": {
                "sheetId": sheet_id,
                "dimension": "COLUMNS",
                "startIndex": col_index,
                "endIndex": col_index + 1,
            },
            "properties": {"pixelSize": int(pixel_size)},
            "fields": "pixelSize",
        }
    }


def _row_height_req(
    sheet_id: int, start_row: int, end_row: int, pixel_size: int
) -> dict[str, Any]:
    return {
        "updateDimensionProperties": {
            "range": {
                "sheetId": sheet_id,
                "dimension": "ROWS",
                "startIndex": start_row,
                "endIndex": end_row,
            },
            "properties": {"pixelSize": int(pixel_size)},
            "fields": "pixelSize",
        }
    }


def _sheets_cell_display_width(value: Any, num_kind: str | None = None) -> float:
    """Estimate Sheets display width in ASCII-equivalent units (CJK & emoji aware)."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if num_kind == "PCT":
            text = f"{float(value):.2%}"
        elif num_kind == "SCORE":
            text = f"{float(value):.4f}"
        elif num_kind == "PRICE":
            text = f"{float(value):,.2f}"
        elif num_kind == "INT":
            text = f"{float(value):,.0f}"
        else:
            text = str(value)
    else:
        text = str(value)

    width = _display_width(text)
    # Narrow-classified symbol emojis (e.g. ⚠️ U+26A0, 🛡️ U+1F6E1) render wide in Sheets
    for ch in text:
        if unicodedata.category(ch) == "So" and unicodedata.east_asian_width(ch) not in {"W", "F"}:
            width += 1.3
    return width


def _build_col_width_reqs(
    sheet_id: int,
    col_count: int,
    measured_rows: list[list[Any]],
    *,
    num_kinds: dict[int, str] | None = None,
    min_px: int = 85,
    max_px: int = 340,
    col_min_px: dict[int, int] | None = None,
    col_max_px: dict[int, int] | None = None,
    px_per_unit: float = 8.6,
    pad_px: int = 28,
) -> list[dict[str, Any]]:
    """Build explicit updateDimensionProperties (pixelSize) requests for each column.

    Callers pass only unmerged table rows (headers + data rows, never merged banners),
    preventing Google Sheets' autoResizeDimensions from stretching Col A or clipping CJK.
    """
    kinds = num_kinds or {}
    mins = col_min_px or {}
    maxs = col_max_px or {}

    max_units = [0.0] * col_count
    for row in measured_rows:
        for c_idx in range(min(col_count, len(row))):
            w = _sheets_cell_display_width(row[c_idx], kinds.get(c_idx))
            if w > max_units[c_idx]:
                max_units[c_idx] = w

    reqs: list[dict[str, Any]] = []
    for c_idx in range(col_count):
        raw_px = int(round(max_units[c_idx] * px_per_unit + pad_px))
        lo = mins.get(c_idx, min_px)
        hi = maxs.get(c_idx, max_px)
        if lo > hi:
            hi = lo
        pixel_size = max(lo, min(hi, raw_px))
        reqs.append(_col_width_req(sheet_id, c_idx, pixel_size))
    return reqs


_TRANSIENT_ERROR_SUBSTRINGS: tuple[str, ...] = (
    "rate_limit_exceeded",
    "ratelimitexceeded",
    "userratelimitexceeded",
    "quota exceeded",
    "resource_exhausted",
    "too many requests",
    "backend error",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "internal error",
    "temporarily unavailable",
)
_TRANSIENT_HTTP_STATUS_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:429|500|502|503|504)(?![A-Za-z0-9_-])"
)


def _is_transient_cli_error(stderr: str, stdout: str) -> bool:
    """Return True if CLI output indicates a transient Google API rate-limit or 5xx error."""
    combined = f"{stderr or ''}\n{stdout or ''}"
    lowered = combined.lower()
    if any(token in lowered for token in _TRANSIENT_ERROR_SUBSTRINGS):
        return True
    return bool(_TRANSIENT_HTTP_STATUS_RE.search(combined))


class GoogleSheetsSync:
    """Syncs post-market reports, 12:30 exit checks, and holdings with Google Sheets."""

    def __init__(
        self,
        root_folder_id: str,
        local_state_path: Path | str,
        gsheets_bin: str = "gsheets",
        gdrive_bin: str = "gdrive",
        max_retries: int = 5,
        base_backoff_sec: float = 2.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.root_folder_id = root_folder_id.strip()
        self.local_state_path = Path(local_state_path)
        self.gsheets_bin = gsheets_bin
        self.gdrive_bin = gdrive_bin
        self.max_retries = max(0, int(max_retries))
        self.base_backoff_sec = max(0.0, float(base_backoff_sec))
        self._sleep = sleep_fn

    # ------------------------------------------------------------------
    # Subprocess & local state helpers
    # ------------------------------------------------------------------

    def _run_cli(self, binary: str, args: list[str]) -> subprocess.CompletedProcess[str]:
        cmd = [binary, *args]
        total_attempts = self.max_retries + 1
        for attempt in range(total_attempts):
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return proc
            stderr = (proc.stderr or "").strip()
            stdout = (proc.stdout or "").strip()
            if attempt < self.max_retries and _is_transient_cli_error(stderr, stdout):
                delay = self.base_backoff_sec * (2**attempt)
                logger.warning(
                    "%s transient error (attempt %d/%d, retrying in %.2fs): %s",
                    binary,
                    attempt + 1,
                    total_attempts,
                    delay,
                    stderr or stdout,
                )
                if delay > 0:
                    self._sleep(delay)
                continue
            raise RuntimeError(
                f"{binary} command failed (exit {proc.returncode}): {' '.join(cmd)}\n"
                f"stderr: {stderr}\n"
                f"stdout: {stdout}"
            )
        raise RuntimeError(f"{binary} command failed after {total_attempts} attempts: {' '.join(cmd)}")

    def _run_gsheets(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return self._run_cli(self.gsheets_bin, args)

    def _run_gdrive(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return self._run_cli(self.gdrive_bin, args)

    def _load_state(self) -> dict[str, Any]:
        if not self.local_state_path.exists():
            return {}
        try:
            data = json.loads(self.local_state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self, updates: dict[str, Any]) -> None:
        state = self._load_state()
        state.update(updates)
        self.local_state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.local_state_path.parent / f".{self.local_state_path.name}.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.local_state_path)

    def _run_batch(self, spreadsheet_id: str, ops: list[dict[str, Any]]) -> None:
        """Execute a `gsheets mutate batch` file using strict `"data"` keys (never `"values"`)."""
        if not ops:
            return
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            prefix="momentum_gsheets_batch_",
            encoding="utf-8",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(ops, fh, ensure_ascii=False, allow_nan=False)
        try:
            self._run_gsheets(
                ["mutate", "batch", spreadsheet_id, "-f", str(tmp_path), "--value-input", "RAW"]
            )
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    def _run_raw_batch(self, spreadsheet_id: str, requests: list[dict[str, Any]]) -> None:
        """Execute a Google Sheets API v4 BatchUpdateSpreadsheetRequest via `raw-batch`."""
        if not requests:
            return
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            prefix="momentum_gsheets_raw_",
            encoding="utf-8",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump({"requests": requests}, fh, ensure_ascii=False, allow_nan=False)
        try:
            self._run_gsheets(["mutate", "raw-batch", spreadsheet_id, "-f", str(tmp_path)])
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    def _list_drive_folder(self, folder_id: str) -> list[dict[str, Any]]:
        proc = self._run_gdrive(["readonly", "ls", folder_id, "--json"])
        text = (proc.stdout or "").strip()
        if not text:
            return []
        data = json.loads(text)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("files"), list):
            return data["files"]
        return []

    def _list_sheets(self, spreadsheet_id: str) -> list[dict[str, Any]]:
        proc = self._run_gsheets(["readonly", "list-sheets", spreadsheet_id, "--json"])
        return _parse_sheets_list(proc.stdout)

    def _read_range(self, spreadsheet_id: str, range_a1: str) -> list[list[Any]]:
        proc = self._run_gsheets(["readonly", "read", spreadsheet_id, range_a1, "--json"])
        return _parse_read_values(proc.stdout)

    def _ensure_grid_capacity(
        self,
        spreadsheet_id: str,
        sheets_info: list[dict[str, Any]],
        min_rows_by_title: dict[str, int] | None = None,
    ) -> None:
        """Expand grid columns/rows on sheets if smaller than required (never shrinks)."""
        min_rows = min_rows_by_title or {}
        reqs: list[dict[str, Any]] = []
        for info in sheets_info:
            title = info["title"]
            req_cols = _SHEET_MIN_COLS.get(title, 0)
            req_rows = min_rows.get(title, 0)
            cur_cols = info.get("col_count", 26)
            cur_rows = info.get("row_count", 1000)
            new_cols = max(cur_cols, req_cols)
            new_rows = max(cur_rows, req_rows)
            if new_cols > cur_cols or new_rows > cur_rows:
                reqs.append(
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": info["sheet_id"],
                                "gridProperties": {
                                    "rowCount": new_rows,
                                    "columnCount": new_cols,
                                },
                            },
                            "fields": "gridProperties.rowCount,gridProperties.columnCount",
                        }
                    }
                )
        if reqs:
            try:
                self._run_raw_batch(spreadsheet_id, reqs)
            except Exception as exc:
                logger.warning("Failed to expand grid capacity via raw-batch: %s", exc)

    # ------------------------------------------------------------------
    # Spreadsheet provisioning & holdings read
    # ------------------------------------------------------------------

    def ensure_spreadsheet(self) -> dict[str, Any]:
        """Ensure the 8-tab dashboard spreadsheet exists in `root_folder_id` and return metadata."""
        state = self._load_state()
        spreadsheet_id = str(state.get("spreadsheet_id") or "").strip() or None
        url = str(state.get("spreadsheet_url") or "").strip() or None
        sheets_info: list[dict[str, Any]] = []
        newly_created = False

        # 1. Verify cached spreadsheet_id if present
        if spreadsheet_id:
            try:
                sheets_info = self._list_sheets(spreadsheet_id)
            except Exception as exc:
                if _is_transient_cli_error(str(exc), ""):
                    raise
                logger.warning(
                    "Cached spreadsheet_id %s unreachable (%s); searching Drive folder.",
                    spreadsheet_id,
                    exc,
                )
                spreadsheet_id = None
                url = None

        # 2. Search root_folder_id for existing spreadsheet with exact title
        if not spreadsheet_id:
            items = self._list_drive_folder(self.root_folder_id)
            for item in items:
                if str(item.get("name") or "") != SPREADSHEET_TITLE:
                    continue
                mime = str(item.get("mimeType") or "")
                if mime and mime != SPREADSHEET_MIME_TYPE:
                    continue
                if item.get("id"):
                    spreadsheet_id = str(item["id"])
                    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
                    break
            if spreadsheet_id:
                sheets_info = self._list_sheets(spreadsheet_id)

        # 3. Create new spreadsheet, move to root_folder_id, configure Asia/Taipei + zh_TW
        if not spreadsheet_id:
            proc = self._run_gsheets(
                ["mutate", "create", "--title", SPREADSHEET_TITLE, "--json"]
            )
            spreadsheet_id, url = _extract_spreadsheet_id_and_url(proc.stdout)
            if not spreadsheet_id:
                raise RuntimeError(
                    f"Created spreadsheet {SPREADSHEET_TITLE!r} but failed to parse spreadsheetId"
                )
            newly_created = True
            self._run_gdrive(["mutate", "mv", spreadsheet_id, self.root_folder_id])
            self._run_gsheets(
                [
                    "mutate",
                    "change-settings",
                    spreadsheet_id,
                    "--locale",
                    "zh_TW",
                    "--timezone",
                    "Asia/Taipei",
                ]
            )
            sheets_info = self._list_sheets(spreadsheet_id)

        if not url:
            url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"

        # 4. Ensure all 8 worksheets exist
        existing_by_title = {s["title"]: s["sheet_id"] for s in sheets_info}
        if ALL_SHEET_NAMES[0] not in existing_by_title and len(sheets_info) == 1:
            first_sheet = sheets_info[0]
            if (
                first_sheet["title"].strip().lower() in _DEFAULT_TAB_NAMES
                or first_sheet["title"] not in ALL_SHEET_NAMES
            ):
                self._run_gsheets(
                    [
                        "mutate",
                        "rename-sheet",
                        spreadsheet_id,
                        "--sheet-id",
                        str(first_sheet["sheet_id"]),
                        "--title",
                        ALL_SHEET_NAMES[0],
                    ]
                )
                existing_by_title[ALL_SHEET_NAMES[0]] = first_sheet["sheet_id"]

        added_any = False
        for name in ALL_SHEET_NAMES:
            if name not in existing_by_title:
                self._run_gsheets(["mutate", "add-sheet", spreadsheet_id, "--title", name])
                added_any = True

        if added_any or newly_created:
            sheets_info = self._list_sheets(spreadsheet_id)
            existing_by_title = {s["title"]: s["sheet_id"] for s in sheets_info}

        # Ensure wide sheets (e.g. 選股結果_總表 = 28 cols) have enough columns
        self._ensure_grid_capacity(spreadsheet_id, sheets_info)

        # 5. Initialize header rows on 持股清單 & 歷史篩選紀錄 ONLY if empty
        init_ops: list[dict[str, Any]] = []
        init_format_reqs: list[dict[str, Any]] = []

        holdings_header = self._read_range(spreadsheet_id, "持股清單!A1:F1")
        if not holdings_header or not any(str(c).strip() for c in holdings_header[0]):
            init_ops.append(
                {
                    "op": "write",
                    "range": "持股清單!A1",
                    "data": [HOLDINGS_HEADERS],
                    "value_input": "RAW",
                }
            )
            sid = existing_by_title["持股清單"]
            init_format_reqs.append(
                _repeat_cell_req(
                    sid,
                    0,
                    1,
                    0,
                    len(HOLDINGS_HEADERS),
                    bg_hex="#1F4E78",
                    fg_hex="#FFFFFF",
                    bold=True,
                    h_align="CENTER",
                    wrap=True,
                )
            )
            init_format_reqs.append(_freeze_req(sid, rows=1))
            # Format column A (股票代號) as plain text so user-typed 0050 preserves leading zeros
            init_format_reqs.append(
                _repeat_cell_req(
                    sid,
                    1,
                    500,
                    0,
                    1,
                    number_format=("TEXT", "@"),
                )
            )

        history_header = self._read_range(spreadsheet_id, "歷史篩選紀錄!A1:K1")
        if not history_header or not any(str(c).strip() for c in history_header[0]):
            init_ops.append(
                {
                    "op": "write",
                    "range": "歷史篩選紀錄!A1",
                    "data": [HISTORY_HEADERS],
                    "value_input": "RAW",
                }
            )
            sid = existing_by_title["歷史篩選紀錄"]
            init_format_reqs.append(
                _repeat_cell_req(
                    sid,
                    0,
                    1,
                    0,
                    len(HISTORY_HEADERS),
                    bg_hex="#1F4E78",
                    fg_hex="#FFFFFF",
                    bold=True,
                    h_align="CENTER",
                    wrap=True,
                )
            )
            init_format_reqs.append(_freeze_req(sid, rows=1))

        if init_ops:
            self._run_batch(spreadsheet_id, init_ops)
        if init_format_reqs:
            try:
                self._run_raw_batch(spreadsheet_id, init_format_reqs)
            except Exception as exc:
                logger.warning("Initial header formatting skipped: %s", exc)

        # 6. Persist spreadsheet_id & url in local_state.json
        self._save_state(
            {
                "spreadsheet_id": spreadsheet_id,
                "spreadsheet_url": url,
                "spreadsheet_title": SPREADSHEET_TITLE,
                "spreadsheet_synced_at": datetime.now(timezone.utc).isoformat(),
            }
        )

        return {
            "spreadsheet_id": spreadsheet_id,
            "url": url,
            "sheet_ids": existing_by_title,
            "sheets_info": sheets_info,
        }

    def read_holdings(self) -> list[Holding]:
        """Read user-maintained holdings from `持股清單!A2:F500`, preserving leading zeros."""
        info = self.ensure_spreadsheet()
        spreadsheet_id = info["spreadsheet_id"]
        raw_rows = self._read_range(spreadsheet_id, "持股清單!A2:F500")

        holdings: list[Holding] = []
        for idx, row in enumerate(raw_rows, start=2):
            if not row or not any(str(cell).strip() for cell in row if cell is not None):
                continue
            code = str(row[0]).strip().lstrip("'") if len(row) > 0 and row[0] is not None else ""
            entry_date = (
                _normalize_date_str(str(row[1]))
                if len(row) > 1 and row[1] is not None
                else ""
            )
            entry_cost = _parse_optional_float(row[2]) if len(row) > 2 else None
            if not code or not entry_date or entry_cost is None or entry_cost <= 0:
                logger.warning(
                    "Skipping invalid holding row %d in 持股清單: code=%r, entry_date=%r, entry_cost=%r",
                    idx,
                    code,
                    entry_date,
                    entry_cost,
                )
                continue

            peak_close = _parse_optional_float(row[3]) if len(row) > 3 else None
            lots = _parse_optional_float(row[4]) if len(row) > 4 else None
            note = str(row[5]).strip() if len(row) > 5 and row[5] is not None else ""

            holdings.append(
                Holding(
                    code=code,
                    entry_date=entry_date,
                    entry_cost=float(entry_cost),
                    peak_close=peak_close,
                    lots=lots,
                    note=note,
                )
            )
        return holdings

    # ------------------------------------------------------------------
    # Formatting request builders
    # ------------------------------------------------------------------

    def _build_exit_sheet_format_reqs(
        self, sheet_id: int, exit_rows: list[list[Any]]
    ) -> list[dict[str, Any]]:
        col_count = len(EXIT_CHECK_HEADERS)
        row_count = 1 + len(exit_rows)
        reqs: list[dict[str, Any]] = [
            _freeze_req(sheet_id, rows=1),
            # Reset body formatting across cleared area so stale highlights disappear
            _repeat_cell_req(
                sheet_id,
                1,
                500,
                0,
                col_count,
                bg_hex="#FFFFFF",
                fg_hex="#111827",
                bold=False,
            ),
            # Header styling
            _repeat_cell_req(
                sheet_id,
                0,
                1,
                0,
                col_count,
                bg_hex="#1F4E78",
                fg_hex="#FFFFFF",
                bold=True,
                h_align="CENTER",
                wrap=True,
            ),
        ]
        if exit_rows:
            # Column number formats (0-based indices)
            text_cols = (0, 2)
            int_cols = (3,)
            price_cols = (4, 5, 6, 8, 11, 12, 13, 15, 17, 19)
            pct_cols = (7, 16, 20, 21)
            for c in text_cols:
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, row_count, c, c + 1, number_format=("TEXT", "@"), h_align="CENTER"
                    )
                )
            for c in int_cols:
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, row_count, c, c + 1, number_format=("NUMBER", "#,##0"), h_align="RIGHT"
                    )
                )
            for c in price_cols:
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, row_count, c, c + 1, number_format=("NUMBER", "#,##0.00"), h_align="RIGHT"
                    )
                )
            for c in pct_cols:
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, row_count, c, c + 1, number_format=("PERCENT", "0.00%"), h_align="RIGHT"
                    )
                )
            # Traffic-light cells
            for r_idx, row in enumerate(exit_rows, start=1):
                if r_idx % 2 == 0:
                    reqs.append(
                        _repeat_cell_req(sheet_id, r_idx, r_idx + 1, 0, col_count, bg_hex="#F5F8FC")
                    )
                for c_idx in (9, 10, 14, 18, 22, 23):
                    colors = _traffic_light_colors(row[c_idx])
                    if colors:
                        bg, fg = colors
                        reqs.append(
                            _repeat_cell_req(
                                sheet_id,
                                r_idx,
                                r_idx + 1,
                                c_idx,
                                c_idx + 1,
                                bg_hex=bg,
                                fg_hex=fg,
                                bold=True,
                                h_align="CENTER",
                            )
                        )
        exit_num_kinds = {
            3: "INT",
            4: "PRICE",
            5: "PRICE",
            6: "PRICE",
            7: "PCT",
            8: "PRICE",
            11: "PRICE",
            12: "PRICE",
            13: "PRICE",
            15: "PRICE",
            16: "PCT",
            17: "PRICE",
            19: "PRICE",
            20: "PCT",
            21: "PCT",
        }
        reqs.append(_row_height_req(sheet_id, 0, 1, 32))
        reqs.extend(
            _build_col_width_reqs(
                sheet_id,
                col_count,
                [EXIT_CHECK_HEADERS, *exit_rows],
                num_kinds=exit_num_kinds,
                min_px=95,
                max_px=340,
                col_min_px={
                    0: 95,  # 股票代號
                    1: 120,  # 股票名稱
                    2: 105,  # 進場日期
                    9: 145,  # 觸發硬停損(-15%)
                    10: 130,  # 處置股狀態
                    14: 155,  # 條件1_12:30破10MA
                    18: 155,  # 條件2_高檔爆量長黑
                    22: 155,  # 條件3_高點獲利回吐
                    23: 220,  # 最終建議動作
                },
            )
        )
        return reqs

    def _build_overview_format_reqs(
        self,
        sheet_id: int,
        summary_values: list[list[Any]],
        hist_rows: list[list[Any]],
    ) -> list[dict[str, Any]]:
        hist_cols = len(OVERVIEW_HISTORY_HEADERS)
        spacer_row_0 = 1 + len(summary_values)  # 0-based row 20 (Excel Row 21)
        section_row_0 = spacer_row_0 + 1  # 0-based row 21 (Excel Row 22)
        hist_header_0 = section_row_0 + 1  # 0-based row 22 (Excel Row 23)
        hist_start_0 = hist_header_0 + 1  # 0-based row 23 (Excel Row 24)
        hist_end_0 = hist_start_0 + len(hist_rows)

        reqs: list[dict[str, Any]] = [
            _freeze_req(sheet_id, rows=1),
            {
                "unmergeCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": section_row_0,
                        "endRowIndex": section_row_0 + 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": hist_cols,
                    }
                }
            },
            # Reset background
            _repeat_cell_req(
                sheet_id,
                1,
                hist_start_0 + 30,
                0,
                hist_cols,
                bg_hex="#FFFFFF",
                fg_hex="#111827",
                bold=False,
            ),
            # Top header row
            _repeat_cell_req(
                sheet_id,
                0,
                1,
                0,
                3,
                bg_hex="#1F4E78",
                fg_hex="#FFFFFF",
                bold=True,
                h_align="CENTER",
                wrap=True,
            ),
            # Bold item names in column A (rows 1..19)
            _repeat_cell_req(sheet_id, 1, 1 + len(summary_values), 0, 1, bold=True, h_align="LEFT"),
            # Number formats for summary value column (col 1)
            _repeat_cell_req(sheet_id, 5, 6, 1, 2, number_format=("NUMBER", "#,##0.00"), h_align="RIGHT"),
            _repeat_cell_req(sheet_id, 6, 7, 1, 2, number_format=("PERCENT", "0.00%"), h_align="RIGHT"),
            _repeat_cell_req(sheet_id, 7, 13, 1, 2, number_format=("NUMBER", "#,##0.00"), h_align="RIGHT"),
            _repeat_cell_req(sheet_id, 17, 18, 1, 2, number_format=("NUMBER", "#,##0"), h_align="RIGHT"),
            # Section banner (Row 22)
            {
                "mergeCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": section_row_0,
                        "endRowIndex": section_row_0 + 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": hist_cols,
                    },
                    "mergeType": "MERGE_ALL",
                }
            },
            _repeat_cell_req(
                sheet_id,
                section_row_0,
                section_row_0 + 1,
                0,
                hist_cols,
                bg_hex="#D9E1F2",
                fg_hex="#1F4E78",
                bold=True,
                font_size=11,
                h_align="LEFT",
            ),
            # 20-day history table header (Row 23)
            _repeat_cell_req(
                sheet_id,
                hist_header_0,
                hist_header_0 + 1,
                0,
                hist_cols,
                bg_hex="#1F4E78",
                fg_hex="#FFFFFF",
                bold=True,
                h_align="CENTER",
                wrap=True,
            ),
        ]

        # Traffic lights in summary rows (策略一/二/三燈號 at 0-based rows 13, 14, 15)
        for offset, row in enumerate(summary_values):
            r_idx = 1 + offset
            if offset % 2 == 1:
                reqs.append(_repeat_cell_req(sheet_id, r_idx, r_idx + 1, 0, 3, bg_hex="#F5F8FC"))
            colors = _traffic_light_colors(row[1])
            if colors:
                bg, fg = colors
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, r_idx, r_idx + 1, 1, 2, bg_hex=bg, fg_hex=fg, bold=True
                    )
                )

        # 20-day history number formats & traffic lights
        if hist_rows:
            reqs.append(
                _repeat_cell_req(
                    sheet_id, hist_start_0, hist_end_0, 0, 1, number_format=("TEXT", "@"), h_align="CENTER"
                )
            )
            for c in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id,
                        hist_start_0,
                        hist_end_0,
                        c,
                        c + 1,
                        number_format=("NUMBER", "#,##0.00"),
                        h_align="RIGHT",
                    )
                )
            reqs.append(
                _repeat_cell_req(
                    sheet_id,
                    hist_start_0,
                    hist_end_0,
                    5,
                    6,
                    number_format=("PERCENT", "0.00%"),
                    h_align="RIGHT",
                )
            )
            for idx, row in enumerate(hist_rows):
                r_idx = hist_start_0 + idx
                if idx % 2 == 1:
                    reqs.append(
                        _repeat_cell_req(sheet_id, r_idx, r_idx + 1, 0, hist_cols, bg_hex="#F5F8FC")
                    )
                for c_idx in (12, 13):
                    colors = _traffic_light_colors(row[c_idx])
                    if colors:
                        bg, fg = colors
                        reqs.append(
                            _repeat_cell_req(
                                sheet_id,
                                r_idx,
                                r_idx + 1,
                                c_idx,
                                c_idx + 1,
                                bg_hex=bg,
                                fg_hex=fg,
                                bold=True,
                                h_align="CENTER",
                            )
                        )

        # Wrap long summary text in Cols B-C (rows 1..19) so long sync status / notes never clip
        reqs.append(
            _repeat_cell_req(
                sheet_id,
                1,
                1 + len(summary_values),
                1,
                3,
                wrap=True,
            )
        )
        reqs.append(_row_height_req(sheet_id, 0, 1, 32))
        reqs.append(_row_height_req(sheet_id, section_row_0, section_row_0 + 1, 28))
        reqs.append(_row_height_req(sheet_id, hist_header_0, hist_header_0 + 1, 32))

        overview_num_kinds = {
            1: "PRICE",
            2: "PRICE",
            3: "PRICE",
            4: "PRICE",
            5: "PCT",
            6: "PRICE",
            7: "PRICE",
            8: "PRICE",
            9: "PRICE",
            10: "PRICE",
            11: "PRICE",
        }
        # Measure both top summary table and 20-day history table (explicitly excluding merged Row 22 banner)
        measured_overview_rows: list[list[Any]] = [
            OVERVIEW_HEADERS,
            *summary_values,
            OVERVIEW_HISTORY_HEADERS,
            *hist_rows,
        ]
        reqs.extend(
            _build_col_width_reqs(
                sheet_id,
                hist_cols,
                measured_overview_rows,
                num_kinds=overview_num_kinds,
                min_px=95,
                max_px=145,
                col_min_px={
                    0: 250,  # 項目 (e.g. 加權指數 1200MA（5年線）) & 交易日期
                    1: 360,  # 數值／狀態 (e.g. SQLite file_id / 股票池統計)
                    2: 360,  # 說明
                    12: 155,  # 策略二燈號
                    13: 175,  # 策略三燈號
                    14: 220,  # 策略三狀態轉換事件
                },
                col_max_px={
                    0: 290,
                    1: 540,
                    2: 460,
                    12: 210,
                    13: 245,
                    14: 340,
                },
            )
        )
        return reqs

    def _build_screener_all_format_reqs(
        self, sheet_id: int, rows: list[list[Any]]
    ) -> list[dict[str, Any]]:
        col_count = len(SCREENER_ALL_HEADERS)
        end_row = 1 + len(rows)
        reqs: list[dict[str, Any]] = [
            _freeze_req(sheet_id, rows=1),
            _repeat_cell_req(
                sheet_id,
                1,
                max(500, end_row + 10),
                0,
                col_count,
                bg_hex="#FFFFFF",
                fg_hex="#111827",
                bold=False,
            ),
            _repeat_cell_req(
                sheet_id,
                0,
                1,
                0,
                col_count,
                bg_hex="#1F4E78",
                fg_hex="#FFFFFF",
                bold=True,
                h_align="CENTER",
                wrap=True,
            ),
        ]
        if rows:
            reqs.append(
                _repeat_cell_req(
                    sheet_id, 1, end_row, 0, 1, number_format=("NUMBER", "#,##0"), h_align="CENTER"
                )
            )
            reqs.append(
                _repeat_cell_req(
                    sheet_id, 1, end_row, 1, 2, number_format=("TEXT", "@"), h_align="CENTER"
                )
            )
            for c in (9, 10, 11):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, end_row, c, c + 1, number_format=("NUMBER", "0.0000"), h_align="RIGHT"
                    )
                )
            for c in (12, 13, 15, 21, 22, 23):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, end_row, c, c + 1, number_format=("PERCENT", "0.00%"), h_align="RIGHT"
                    )
                )
            for c in (14, 16, 19, 20, 24, 25):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, end_row, c, c + 1, number_format=("NUMBER", "#,##0.00"), h_align="RIGHT"
                    )
                )
            for c in (17, 18):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 1, end_row, c, c + 1, number_format=("NUMBER", "#,##0"), h_align="RIGHT"
                    )
                )
            for idx, row in enumerate(rows):
                r_idx = 1 + idx
                if idx % 2 == 1:
                    reqs.append(
                        _repeat_cell_req(sheet_id, r_idx, r_idx + 1, 0, col_count, bg_hex="#F5F8FC")
                    )
                for c_idx in (4, 5, 6, 26, 27):
                    colors = _traffic_light_colors(row[c_idx])
                    if colors:
                        bg, fg = colors
                        reqs.append(
                            _repeat_cell_req(
                                sheet_id,
                                r_idx,
                                r_idx + 1,
                                c_idx,
                                c_idx + 1,
                                bg_hex=bg,
                                fg_hex=fg,
                                bold=True,
                                h_align="CENTER",
                            )
                        )
        screener_num_kinds = {
            0: "INT",
            9: "SCORE",
            10: "SCORE",
            11: "SCORE",
            12: "PCT",
            13: "PCT",
            14: "PRICE",
            15: "PCT",
            16: "PRICE",
            17: "INT",
            18: "INT",
            19: "PRICE",
            20: "PRICE",
            21: "PCT",
            22: "PCT",
            23: "PCT",
            24: "PRICE",
            25: "PRICE",
        }
        reqs.append(_row_height_req(sheet_id, 0, 1, 32))
        reqs.extend(
            _build_col_width_reqs(
                sheet_id,
                col_count,
                [SCREENER_ALL_HEADERS, *rows],
                num_kinds=screener_num_kinds,
                min_px=95,
                max_px=155,
                col_min_px={
                    0: 60,  # 排名
                    1: 95,  # 股票代號
                    2: 130,  # 股票名稱 (e.g. 國泰網路資安)
                    3: 90,  # 商品類型
                    4: 135,  # 策略一可進場
                    5: 135,  # 策略二可進場
                    6: 135,  # 策略三可進場
                    7: 165,  # 觸發進場條件
                    8: 230,  # 條件命中細項
                    26: 130,  # 當日漲停警示
                    27: 115,  # 處置股狀態
                },
                col_max_px={
                    0: 75,
                    2: 220,
                    4: 195,
                    5: 195,
                    6: 195,
                    7: 215,
                    8: 380,
                    26: 265,
                    27: 270,
                },
            )
        )
        return reqs

    def _build_strategy_sheet_format_reqs(
        self,
        sheet_id: int,
        strategy_num: int,
        regime: MarketRegimeDay | None,
        rows: list[list[Any]],
    ) -> list[dict[str, Any]]:
        col_count = len(STRATEGY_SCREENER_HEADERS)
        _, color_tag = build_strategy_banner(strategy_num, regime)
        if color_tag == "green":
            banner_bg, banner_fg = "#E2EFDA", "#1E6B3A"
        elif color_tag == "yellow":
            banner_bg, banner_fg = "#FFF2CC", "#806000"
        else:
            banner_bg, banner_fg = "#F8CBAD", "#9C0006"

        end_row = 2 + len(rows)
        reqs: list[dict[str, Any]] = [
            _freeze_req(sheet_id, rows=2),
            {
                "unmergeCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": col_count,
                    }
                }
            },
            {
                "mergeCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": col_count,
                    },
                    "mergeType": "MERGE_ALL",
                }
            },
            # Banner row 0
            _repeat_cell_req(
                sheet_id,
                0,
                1,
                0,
                col_count,
                bg_hex=banner_bg,
                fg_hex=banner_fg,
                bold=True,
                font_size=11,
                h_align="LEFT",
                wrap=True,
            ),
            # Header row 1
            _repeat_cell_req(
                sheet_id,
                1,
                2,
                0,
                col_count,
                bg_hex="#1F4E78",
                fg_hex="#FFFFFF",
                bold=True,
                h_align="CENTER",
                wrap=True,
            ),
            # Reset body rows 2+
            _repeat_cell_req(
                sheet_id,
                2,
                max(500, end_row + 10),
                0,
                col_count,
                bg_hex="#FFFFFF",
                fg_hex="#111827",
                bold=False,
            ),
        ]

        if rows:
            reqs.append(
                _repeat_cell_req(
                    sheet_id, 2, end_row, 0, 1, number_format=("NUMBER", "#,##0"), h_align="CENTER"
                )
            )
            reqs.append(
                _repeat_cell_req(
                    sheet_id, 2, end_row, 1, 2, number_format=("TEXT", "@"), h_align="CENTER"
                )
            )
            for c in (6, 7, 8):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 2, end_row, c, c + 1, number_format=("NUMBER", "0.0000"), h_align="RIGHT"
                    )
                )
            for c in (9, 10, 12, 18, 19, 20):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 2, end_row, c, c + 1, number_format=("PERCENT", "0.00%"), h_align="RIGHT"
                    )
                )
            for c in (11, 13, 16, 17, 21, 22):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 2, end_row, c, c + 1, number_format=("NUMBER", "#,##0.00"), h_align="RIGHT"
                    )
                )
            for c in (14, 15):
                reqs.append(
                    _repeat_cell_req(
                        sheet_id, 2, end_row, c, c + 1, number_format=("NUMBER", "#,##0"), h_align="RIGHT"
                    )
                )
            for idx, row in enumerate(rows):
                r_idx = 2 + idx
                if idx % 2 == 1:
                    reqs.append(
                        _repeat_cell_req(sheet_id, r_idx, r_idx + 1, 0, col_count, bg_hex="#F5F8FC")
                    )
                for c_idx in (23, 24):
                    colors = _traffic_light_colors(row[c_idx])
                    if colors:
                        bg, fg = colors
                        reqs.append(
                            _repeat_cell_req(
                                sheet_id,
                                r_idx,
                                r_idx + 1,
                                c_idx,
                                c_idx + 1,
                                bg_hex=bg,
                                fg_hex=fg,
                                bold=True,
                                h_align="CENTER",
                            )
                        )

        strategy_num_kinds = {
            0: "INT",
            6: "SCORE",
            7: "SCORE",
            8: "SCORE",
            9: "PCT",
            10: "PCT",
            11: "PRICE",
            12: "PCT",
            13: "PRICE",
            14: "INT",
            15: "INT",
            16: "PRICE",
            17: "PRICE",
            18: "PCT",
            19: "PCT",
            20: "PCT",
            21: "PRICE",
            22: "PRICE",
        }
        reqs.append(_row_height_req(sheet_id, 0, 1, 36))  # Merged Row 1 status banner
        reqs.append(_row_height_req(sheet_id, 1, 2, 32))  # Row 2 column headers
        # Explicitly exclude merged Row 1 banner so Col A (排名) stays compact (~65px)
        reqs.extend(
            _build_col_width_reqs(
                sheet_id,
                col_count,
                [STRATEGY_SCREENER_HEADERS, *rows],
                num_kinds=strategy_num_kinds,
                min_px=95,
                max_px=155,
                col_min_px={
                    0: 60,  # 排名
                    1: 95,  # 股票代號
                    2: 130,  # 股票名稱
                    3: 90,  # 商品類型
                    4: 165,  # 觸發進場條件
                    5: 230,  # 條件命中細項
                    23: 130,  # 當日漲停警示
                    24: 115,  # 處置股狀態
                },
                col_max_px={
                    0: 75,
                    2: 220,
                    4: 215,
                    5: 380,
                    23: 265,
                    24: 270,
                },
            )
        )
        return reqs

    def _apply_formatting_safely(
        self,
        spreadsheet_id: str,
        requests: list[dict[str, Any]],
        fallback_freeze: list[tuple[int, int]] | None = None,
    ) -> None:
        """Apply formatting via a single raw-batch; gracefully fall back to freeze if needed."""
        if not requests:
            return
        try:
            self._run_raw_batch(spreadsheet_id, requests)
        except Exception as exc:
            logger.warning("raw-batch formatting failed (%s); applying minimal fallback.", exc)
            for sheet_id, frozen_rows in fallback_freeze or []:
                try:
                    self._run_gsheets(
                        [
                            "mutate",
                            "freeze",
                            spreadsheet_id,
                            "--sheet-id",
                            str(sheet_id),
                            "--rows",
                            str(frozen_rows),
                        ]
                    )
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Public sync entry points
    # ------------------------------------------------------------------

    def sync_intraday_1230(self, report: RunReport) -> str:
        """Sync 12:30 intraday exit checks to Google Sheets.

        NEVER touches `持股清單` or the post-market screening tabs.
        Updates ONLY `持股出場檢查` and appends 1 summary row to `歷史篩選紀錄`.
        """
        info = self.ensure_spreadsheet()
        spreadsheet_id = info["spreadsheet_id"]
        sheet_ids = info["sheet_ids"]

        exit_rows = _sheet_rows(build_exit_check_rows(report.exit_results))
        history_row = build_history_log_row(report)

        ops: list[dict[str, Any]] = [
            {"op": "clear", "range": "持股出場檢查!A2:X500"},
            {
                "op": "write",
                "range": "持股出場檢查!A1",
                "data": [EXIT_CHECK_HEADERS, *exit_rows],
                "value_input": "RAW",
            },
            {
                "op": "append",
                "range": "歷史篩選紀錄!A1",
                "data": [history_row],
                "value_input": "RAW",
            },
        ]
        self._run_batch(spreadsheet_id, ops)

        exit_sid = sheet_ids["持股出場檢查"]
        hist_sid = sheet_ids["歷史篩選紀錄"]
        fmt_reqs = self._build_exit_sheet_format_reqs(exit_sid, exit_rows)
        fmt_reqs.extend(self._build_history_format_reqs(hist_sid, history_row))
        self._apply_formatting_safely(
            spreadsheet_id,
            fmt_reqs,
            fallback_freeze=[(exit_sid, 1)],
        )
        return info["url"]

    def _build_history_format_reqs(
        self, sheet_id: int, history_row: list[Any]
    ) -> list[dict[str, Any]]:
        reqs: list[dict[str, Any]] = [_row_height_req(sheet_id, 0, 1, 32)]
        reqs.extend(
            _build_col_width_reqs(
                sheet_id,
                len(HISTORY_HEADERS),
                [HISTORY_HEADERS, history_row],
                num_kinds={3: "PRICE", 7: "INT", 10: "PRICE"},
                min_px=115,
                max_px=340,
                col_min_px={
                    0: 175,  # 執行時間
                    1: 145,  # 執行時段
                    2: 115,  # 交易日期
                    4: 145,  # 策略一燈號
                    5: 155,  # 策略二燈號
                    6: 195,  # 策略三燈號
                    8: 320,  # Top5標的
                    9: 240,  # 觸發出場持股
                    10: 165,  # Shioaji剩餘流量(MB)
                },
                col_max_px={8: 420, 9: 360},
            )
        )
        return reqs

    def sync_postmarket_2100(self, report: RunReport) -> str:
        """Sync the full 21:00 post-market dashboard to Google Sheets.

        NEVER overwrites `持股清單`! Updates the 6 reporting tabs in a single batch and
        appends 1 summary row to `歷史篩選紀錄`.
        """
        info = self.ensure_spreadsheet()
        spreadsheet_id = info["spreadsheet_id"]
        sheet_ids = info["sheet_ids"]

        # Prepare all tables
        summary_tuples = build_overview_summary_rows(report)
        summary_rows = _sheet_rows([[item, val, desc] for item, val, desc, _ in summary_tuples])
        hist_rows = _sheet_rows(build_overview_history_rows(report.regime_history_20d))
        overview_data: list[list[Any]] = [
            OVERVIEW_HEADERS,
            *summary_rows,
            [],  # blank spacer row (Row 21)
            [OVERVIEW_SECTION_TITLE],  # Row 22
            OVERVIEW_HISTORY_HEADERS,  # Row 23
            *hist_rows,
        ]

        all_rows = _sheet_rows(build_screener_all_rows(report.candidates, report.regime_today))

        s1_banner, _ = build_strategy_banner(1, report.regime_today)
        s1_rows = _sheet_rows(build_strategy_screener_rows(report.candidates, 1, report.regime_today))

        s2_banner, _ = build_strategy_banner(2, report.regime_today)
        s2_rows = _sheet_rows(build_strategy_screener_rows(report.candidates, 2, report.regime_today))

        s3_banner, _ = build_strategy_banner(3, report.regime_today)
        s3_rows = _sheet_rows(build_strategy_screener_rows(report.candidates, 3, report.regime_today))

        exit_rows = _sheet_rows(build_exit_check_rows(report.exit_results))
        history_row = build_history_log_row(report)

        # Ensure sufficient row capacity if screener returns >990 rows
        sheets_info = info.get("sheets_info") or self._list_sheets(spreadsheet_id)
        self._ensure_grid_capacity(
            spreadsheet_id,
            sheets_info,
            min_rows_by_title={
                "選股結果_總表": max(1000, len(all_rows) + 10),
                "策略一_選股": max(1000, len(s1_rows) + 10),
                "策略二_選股": max(1000, len(s2_rows) + 10),
                "策略三_選股": max(1000, len(s3_rows) + 10),
                "持股出場檢查": max(500, len(exit_rows) + 10),
            },
        )

        # Single atomic values batch (NOTE: NEVER touches 持股清單!)
        ops: list[dict[str, Any]] = [
            {"op": "clear", "range": "大盤狀態總覽!A1:O200"},
            {"op": "write", "range": "大盤狀態總覽!A1", "data": overview_data, "value_input": "RAW"},
            {"op": "clear", "range": "選股結果_總表!A1:AB1000"},
            {
                "op": "write",
                "range": "選股結果_總表!A1",
                "data": [SCREENER_ALL_HEADERS, *all_rows],
                "value_input": "RAW",
            },
            {"op": "clear", "range": "策略一_選股!A1:Y1000"},
            {
                "op": "write",
                "range": "策略一_選股!A1",
                "data": [[s1_banner], STRATEGY_SCREENER_HEADERS, *s1_rows],
                "value_input": "RAW",
            },
            {"op": "clear", "range": "策略二_選股!A1:Y1000"},
            {
                "op": "write",
                "range": "策略二_選股!A1",
                "data": [[s2_banner], STRATEGY_SCREENER_HEADERS, *s2_rows],
                "value_input": "RAW",
            },
            {"op": "clear", "range": "策略三_選股!A1:Y1000"},
            {
                "op": "write",
                "range": "策略三_選股!A1",
                "data": [[s3_banner], STRATEGY_SCREENER_HEADERS, *s3_rows],
                "value_input": "RAW",
            },
            {"op": "clear", "range": "持股出場檢查!A2:X500"},
            {
                "op": "write",
                "range": "持股出場檢查!A1",
                "data": [EXIT_CHECK_HEADERS, *exit_rows],
                "value_input": "RAW",
            },
            {
                "op": "append",
                "range": "歷史篩選紀錄!A1",
                "data": [history_row],
                "value_input": "RAW",
            },
        ]
        self._run_batch(spreadsheet_id, ops)

        # Apply formatting across all updated tabs in a single raw-batch
        fmt_reqs: list[dict[str, Any]] = []
        fmt_reqs.extend(
            self._build_overview_format_reqs(sheet_ids["大盤狀態總覽"], summary_rows, hist_rows)
        )
        fmt_reqs.extend(
            self._build_screener_all_format_reqs(sheet_ids["選股結果_總表"], all_rows)
        )
        fmt_reqs.extend(
            self._build_strategy_sheet_format_reqs(
                sheet_ids["策略一_選股"], 1, report.regime_today, s1_rows
            )
        )
        fmt_reqs.extend(
            self._build_strategy_sheet_format_reqs(
                sheet_ids["策略二_選股"], 2, report.regime_today, s2_rows
            )
        )
        fmt_reqs.extend(
            self._build_strategy_sheet_format_reqs(
                sheet_ids["策略三_選股"], 3, report.regime_today, s3_rows
            )
        )
        fmt_reqs.extend(
            self._build_exit_sheet_format_reqs(sheet_ids["持股出場檢查"], exit_rows)
        )
        fmt_reqs.extend(
            self._build_history_format_reqs(sheet_ids["歷史篩選紀錄"], history_row)
        )

        self._apply_formatting_safely(
            spreadsheet_id,
            fmt_reqs,
            fallback_freeze=[
                (sheet_ids["大盤狀態總覽"], 1),
                (sheet_ids["選股結果_總表"], 1),
                (sheet_ids["策略一_選股"], 2),
                (sheet_ids["策略二_選股"], 2),
                (sheet_ids["策略三_選股"], 2),
                (sheet_ids["持股出場檢查"], 1),
            ],
        )

        return info["url"]

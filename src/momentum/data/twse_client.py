"""TWSE official public endpoint client for daily quotes, TAIEX history, and disposition stocks."""

from __future__ import annotations

import datetime as dt
import logging
import re
import time
from typing import Any

import pandas as pd
import requests

from momentum.models import DispositionRecord

logger = logging.getLogger(__name__)

TWSE_MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TWSE_TAIEX_HIST_URL = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"
TWSE_PUNISH_URL = "https://www.twse.com.tw/rwd/zh/announcement/punish"

_STOCK_CODE_RE = re.compile(r"^[1-9]\d{3}$")
_ETF_CODE_RE = re.compile(r"^00\d{2,4}[A-Z]?$")
_ROC_DATE_RE = re.compile(r"(\d{2,4})\s*[/.\-年]\s*(\d{1,2})\s*[/.\-月]\s*(\d{1,2})")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

DAILY_QUOTE_COLUMNS = [
    "trade_date",
    "code",
    "name",
    "asset_type",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
]

TAIEX_COLUMNS = ["trade_date", "open", "high", "low", "close"]


def classify_twse_code(code: str) -> str | None:
    """Classify a TWSE security code into 'STOCK', 'ETF', or None (excluded).

    Included:
      - Ordinary TWSE stocks: 4 digits starting with 1-9 (`[1-9]\\d{3}`), excluding 4-digit TDRs (`91\\d{2}`).
      - TWSE ETFs: `00\\d{2,4}[A-Z]?` (e.g., 0050, 006208, 00631L, 00878, 00919).

    Excluded (returns None):
      - ETNs (`02xxxx`), REITs (`01xxxx`), TDRs (`91xx`, `91xxxx`), preferred shares (`\\d{4}[A-Z]`),
        warrants (`03xxxx`–`08xxxx`), convertible bonds, etc.
    """
    cleaned = (code or "").strip()
    if not cleaned:
        return None
    if _STOCK_CODE_RE.fullmatch(cleaned):
        if cleaned.startswith("91"):
            return None
        return "STOCK"
    if _ETF_CODE_RE.fullmatch(cleaned):
        return "ETF"
    return None


def parse_roc_date(roc_str: str) -> str:
    """Convert ROC date string (e.g. '115/12/31' or '116/01/05') to ISO 'YYYY-MM-DD'.

    Also accepts Gregorian dates like '2026-12-31' or '2026/12/31'.
    """
    cleaned = (roc_str or "").strip().replace("／", "/")
    match = _ROC_DATE_RE.search(cleaned)
    if not match:
        raise ValueError(f"Unable to parse ROC/Gregorian date: {roc_str!r}")
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if year < 1911:
        year += 1911
    parsed = dt.date(year, month, day)
    return parsed.isoformat()


def _parse_number(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = _HTML_TAG_RE.sub("", str(raw)).strip()
    if not text or text in {"--", "---", "-", "N/A", "NaN", "X"}:
        return None
    text = text.replace(",", "").replace("+", "")
    try:
        return float(text)
    except ValueError:
        return None


def _normalize_iso_date(date_str: str) -> tuple[str, str]:
    """Return (YYYY-MM-DD, YYYYMMDD) from either format."""
    cleaned = date_str.strip()
    if len(cleaned) == 8 and cleaned.isdigit():
        d = dt.date(int(cleaned[:4]), int(cleaned[4:6]), int(cleaned[6:8]))
    else:
        d = dt.date.fromisoformat(cleaned)
    return d.isoformat(), d.strftime("%Y%m%d")


class TwseClient:
    """Polite HTTP client for official TWSE RWD JSON endpoints."""

    def __init__(
        self,
        sleep_sec: float = 1.0,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_sec: float = 2.0,
        session: requests.Session | None = None,
    ) -> None:
        self.sleep_sec = max(0.0, float(sleep_sec))
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.backoff_sec = max(0.0, float(backoff_sec))
        self._last_request_ts: float | None = None

        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
                "Referer": "https://www.twse.com.tw/",
            }
        )

    def _polite_wait(self) -> None:
        if self.sleep_sec <= 0:
            return
        if self._last_request_ts is not None:
            elapsed = time.monotonic() - self._last_request_ts
            remaining = self.sleep_sec - elapsed
            if remaining > 0:
                time.sleep(remaining)

    def _get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._polite_wait()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                self._last_request_ts = time.monotonic()

                if resp.status_code in {429, 500, 502, 503, 504}:
                    raise requests.HTTPError(
                        f"TWSE transient HTTP {resp.status_code} for {url}",
                        response=resp,
                    )
                resp.raise_for_status()

                content_type = resp.headers.get("Content-Type", "").lower()
                text_head = resp.text.lstrip()[:20].lower()
                if "text/html" in content_type or text_head.startswith("<!doctype") or text_head.startswith("<html"):
                    raise ValueError(f"TWSE returned HTML/WAF page instead of JSON for {url}")

                payload = resp.json()
                if not isinstance(payload, dict):
                    raise ValueError(f"Unexpected TWSE JSON root type: {type(payload).__name__}")
                return payload
            except (requests.RequestException, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    delay = self.backoff_sec * (2**attempt)
                    logger.warning(
                        "TWSE request attempt %d/%d failed (%s); retrying in %.1fs",
                        attempt + 1,
                        self.max_retries,
                        exc,
                        delay,
                    )
                    if delay > 0:
                        time.sleep(delay)
        raise RuntimeError(f"TWSE request failed after {self.max_retries} attempts: {last_exc}") from last_exc

    def fetch_daily_quotes(self, trade_date: str) -> pd.DataFrame | None:
        """Fetch all TWSE listed stocks & ETFs daily OHLCV for `trade_date`.

        Returns None on non-trading days or when no valid quote rows are available.
        """
        iso_date, yyyymmdd = _normalize_iso_date(trade_date)
        payload = self._get_json(
            TWSE_MI_INDEX_URL,
            params={"response": "json", "date": yyyymmdd, "type": "ALLBUT0999"},
        )

        if payload.get("stat") != "OK":
            return None

        fields: list[str] | None = None
        raw_rows: list[list[Any]] | None = None

        for table in payload.get("tables") or []:
            tbl_fields = table.get("fields") or []
            if "證券代號" in tbl_fields and "收盤價" in tbl_fields:
                fields = [str(f).strip() for f in tbl_fields]
                raw_rows = table.get("data") or []
                break

        # Legacy fallback (fields9 / data9)
        if fields is None and "fields9" in payload and "data9" in payload:
            fields = [str(f).strip() for f in payload["fields9"]]
            raw_rows = payload["data9"]

        if not fields or not raw_rows:
            return None

        idx = {name: i for i, name in enumerate(fields)}
        required = ("證券代號", "證券名稱", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價")
        if not all(col in idx for col in required):
            raise ValueError(f"TWSE MI_INDEX table missing expected columns: {fields}")

        records: list[dict[str, Any]] = []
        for row in raw_rows:
            if len(row) < len(fields):
                continue
            code = str(row[idx["證券代號"]]).strip()
            asset_type = classify_twse_code(code)
            if asset_type is None:
                continue

            close_val = _parse_number(row[idx["收盤價"]])
            if close_val is None or close_val <= 0:
                continue

            open_val = _parse_number(row[idx["開盤價"]])
            high_val = _parse_number(row[idx["最高價"]])
            low_val = _parse_number(row[idx["最低價"]])
            vol_val = _parse_number(row[idx["成交股數"]])
            amt_val = _parse_number(row[idx["成交金額"]])

            records.append(
                {
                    "trade_date": iso_date,
                    "code": code,
                    "name": str(row[idx["證券名稱"]]).strip(),
                    "asset_type": asset_type,
                    "open": open_val if open_val is not None else close_val,
                    "high": high_val if high_val is not None else close_val,
                    "low": low_val if low_val is not None else close_val,
                    "close": close_val,
                    "volume": int(round(vol_val)) if vol_val is not None else 0,
                    "amount": float(amt_val) if amt_val is not None else 0.0,
                }
            )

        if not records:
            return None

        df = pd.DataFrame(records, columns=DAILY_QUOTE_COLUMNS)
        df["code"] = df["code"].astype(str)
        return df

    def fetch_taiex_month(self, year: int, month: int) -> pd.DataFrame:
        """Fetch TAIEX daily OHLC for a given year/month."""
        date_param = f"{year:04d}{month:02d}01"
        payload = self._get_json(
            TWSE_TAIEX_HIST_URL,
            params={"response": "json", "date": date_param},
        )
        if payload.get("stat") != "OK":
            return pd.DataFrame(columns=TAIEX_COLUMNS)

        fields = [str(f).strip() for f in (payload.get("fields") or [])]
        raw_rows = payload.get("data") or []
        if not raw_rows:
            return pd.DataFrame(columns=TAIEX_COLUMNS)

        idx = {name: i for i, name in enumerate(fields)}
        date_i = idx.get("日期", 0)
        open_i = idx.get("開盤指數", 1)
        high_i = idx.get("最高指數", 2)
        low_i = idx.get("最低指數", 3)
        close_i = idx.get("收盤指數", 4)

        records: list[dict[str, Any]] = []
        for row in raw_rows:
            if len(row) <= max(date_i, open_i, high_i, low_i, close_i):
                continue
            try:
                iso_date = parse_roc_date(str(row[date_i]))
            except ValueError:
                continue
            close_val = _parse_number(row[close_i])
            if close_val is None:
                continue
            open_val = _parse_number(row[open_i])
            high_val = _parse_number(row[high_i])
            low_val = _parse_number(row[low_i])
            records.append(
                {
                    "trade_date": iso_date,
                    "open": open_val if open_val is not None else close_val,
                    "high": high_val if high_val is not None else close_val,
                    "low": low_val if low_val is not None else close_val,
                    "close": close_val,
                }
            )

        if not records:
            return pd.DataFrame(columns=TAIEX_COLUMNS)

        df = pd.DataFrame(records, columns=TAIEX_COLUMNS)
        df = df.drop_duplicates(subset=["trade_date"], keep="last").sort_values("trade_date").reset_index(drop=True)
        return df

    def fetch_twse_punish(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[DispositionRecord]:
        """Fetch official TWSE disposition (處置有價證券) announcements."""
        params: dict[str, Any] = {"response": "json"}
        if start_date:
            _, params["startDate"] = _normalize_iso_date(start_date)
        if end_date:
            _, params["endDate"] = _normalize_iso_date(end_date)

        payload = self._get_json(TWSE_PUNISH_URL, params=params)
        if payload.get("stat") != "OK":
            return []

        fields = [str(f).strip() for f in (payload.get("fields") or [])]
        raw_rows = payload.get("data") or []
        if not raw_rows:
            return []

        idx = {name: i for i, name in enumerate(fields)}
        code_i = idx.get("證券代號", 2)
        announced_i = idx.get("公布日期", 1)
        period_i = idx.get("處置起迄時間", 6)
        measure_i = idx.get("處置措施", 7)
        content_i = idx.get("處置內容", 8)

        records: list[DispositionRecord] = []
        seen: set[tuple[str, str, str]] = set()

        for row in raw_rows:
            if len(row) <= max(code_i, period_i):
                continue
            code = str(row[code_i]).strip()
            if classify_twse_code(code) is None:
                continue

            period_text = str(row[period_i]).strip()
            parts = re.split(r"[～~\-－至]+", period_text)
            if len(parts) < 2:
                continue
            try:
                disp_start = parse_roc_date(parts[0])
                disp_end = parse_roc_date(parts[1])
            except ValueError:
                continue

            announced_iso = ""
            if announced_i < len(row) and row[announced_i]:
                try:
                    announced_iso = parse_roc_date(str(row[announced_i]))
                except ValueError:
                    announced_iso = str(row[announced_i]).strip()

            interval_desc = ""
            raw_content = (
                _HTML_TAG_RE.sub(" ", str(row[content_i])).strip()
                if content_i < len(row) and row[content_i]
                else ""
            )
            raw_measure = (
                _HTML_TAG_RE.sub(" ", str(row[measure_i])).strip()
                if measure_i < len(row) and row[measure_i]
                else ""
            )
            if raw_content:
                match = re.search(r"約?每\s*[0-9０-９一二三四五六七八九十百]+\s*分鐘撮合一次", raw_content)
                if match:
                    interval_desc = match.group(0)
            if not interval_desc:
                if raw_measure:
                    match = re.search(r"約?每\s*[0-9０-９一二三四五六七八九十百]+\s*分鐘撮合一次", raw_measure)
                    interval_desc = match.group(0) if match else raw_measure[:80]
                elif raw_content:
                    interval_desc = raw_content[:80]

            key = (code, disp_start, disp_end)
            if key in seen:
                continue
            seen.add(key)

            records.append(
                DispositionRecord(
                    code=code,
                    start_date=disp_start,
                    end_date=disp_end,
                    interval_desc=interval_desc,
                    announced_date=announced_iso,
                    source="TWSE",
                )
            )

        return records

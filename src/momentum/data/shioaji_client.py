"""Read-only Shioaji market data client compatible with Shioaji v1.8.1 and legacy layouts."""

from __future__ import annotations

import datetime as dt
import inspect
import logging
from collections.abc import Iterator, Sequence
from typing import Any

import pandas as pd

from momentum.data.twse_client import classify_twse_code, parse_roc_date
from momentum.models import DispositionRecord

logger = logging.getLogger(__name__)


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        flt = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(flt):
        return None
    return flt


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _normalize_exchange(value: Any) -> str:
    if value is None:
        return ""
    inner = getattr(value, "value", value)
    text = str(inner).strip().upper()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text


def _normalize_date_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    if "T" in text:
        text = text.split("T", 1)[0]
    elif " " in text:
        text = text.split(" ", 1)[0]
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError:
        try:
            return parse_roc_date(text)
        except ValueError:
            return None


def _iter_group_items(group: Any) -> Iterator[Any]:
    if group is None:
        return
    if isinstance(group, dict):
        yield from group.values()
        return
    try:
        for item in group:
            yield item
    except TypeError:
        return


class ShioajiMarketClient:
    """Strictly read-only Shioaji wrapper for quotes, contracts, 1-min kbars, and dispositions.

    Never calls `activate_ca()` or any order placement/modification/cancellation API,
    and never logs or exposes `api_key` or `secret_key`.
    """

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        simulation: bool = True,
        api: Any | None = None,
    ) -> None:
        self._api_key = str(api_key)
        self._secret_key = str(secret_key)
        self.simulation = bool(simulation)
        self._injected_api = api
        self._api: Any | None = api
        self._logged_in = False
        self._contract_cache: dict[str, Any] = {}

    def __repr__(self) -> str:
        return f"ShioajiMarketClient(simulation={self.simulation}, logged_in={self._logged_in})"

    def login(self) -> None:
        """Initialize Shioaji client and authenticate in read-only mode."""
        if self._api is None:
            import shioaji as sj

            self._api = sj.Shioaji(simulation=self.simulation)

        login_fn = getattr(self._api, "login", None)
        if callable(login_fn) and not self._logged_in:
            kwargs: dict[str, Any] = {
                "api_key": self._api_key,
                "secret_key": self._secret_key,
            }
            try:
                sig = inspect.signature(login_fn)
                if "subscribe_trade" in sig.parameters:
                    kwargs["subscribe_trade"] = False
            except (TypeError, ValueError):
                pass
            login_fn(**kwargs)

            # Ensure contracts are loaded (v1.8.1 exposes contracts.status & fetch_contracts)
            contracts = self._get_contracts_root(allow_none=True)
            status = getattr(contracts, "status", None) if contracts is not None else None
            status_val = str(getattr(status, "value", status)) if status is not None else ""
            fetch_fn = getattr(self._api, "fetch_contracts", None)
            if status is not None and status_val != "Fetched" and callable(fetch_fn):
                fetch_fn()

        self._logged_in = True

    def logout(self) -> None:
        """Safely log out of Shioaji session."""
        if self._api is not None and self._logged_in:
            logout_fn = getattr(self._api, "logout", None)
            if callable(logout_fn):
                try:
                    logout_fn()
                except Exception as exc:  # pragma: no cover - defensive teardown
                    logger.warning("Ignoring Shioaji logout error: %s", exc)
        self._logged_in = False
        self._contract_cache.clear()

    def __enter__(self) -> ShioajiMarketClient:
        self.login()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.logout()

    def _require_api(self) -> Any:
        if self._api is None:
            raise RuntimeError("Shioaji client is not initialized; call login() or use context manager.")
        return self._api

    def _get_contracts_root(self, *, allow_none: bool = False) -> Any:
        api = self._require_api()
        root = getattr(api, "Contracts", None)
        if root is None:
            root = getattr(api, "contracts", None)
        if root is None and not allow_none:
            raise RuntimeError("Shioaji contracts container is unavailable.")
        return root

    def _enrich_contract(self, contract: Any) -> Any:
        """If contract is a lightweight BaseContract lacking metadata, resolve full info via api.contracts.info()."""
        if contract is None:
            return None
        if _get_field(contract, "limit_up") is not None or _get_field(contract, "name"):
            return contract
        contracts_api = getattr(self._api, "contracts", None)
        info_fn = getattr(contracts_api, "info", None) if contracts_api is not None else None
        if callable(info_fn):
            try:
                enriched = info_fn(contract)
                if enriched is not None:
                    return enriched
            except Exception:
                pass
        return contract

    def _iter_tse_stock_contracts(self) -> Iterator[Any]:
        api = self._require_api()
        rich_contracts = getattr(api, "Contracts", None)
        contracts_api = getattr(api, "contracts", None)

        # 1. Prefer Contracts.Stocks.TSE (yields rich StockInfo with name/reference/limit_up/limit_down)
        for root in (rich_contracts, contracts_api):
            if root is None:
                continue
            stocks = getattr(root, "Stocks", None) or getattr(root, "stocks", None)
            if stocks is None:
                continue
            tse = getattr(stocks, "TSE", None)
            if tse is not None:
                yielded = False
                for item in _iter_group_items(tse):
                    yielded = True
                    yield self._enrich_contract(item)
                if yielded:
                    return
            yielded = False
            for group in _iter_group_items(stocks):
                if _get_field(group, "code") is not None:
                    exch = _normalize_exchange(_get_field(group, "exchange"))
                    if not exch or exch == "TSE":
                        yielded = True
                        yield self._enrich_contract(group)
                else:
                    for item in _iter_group_items(group):
                        exch = _normalize_exchange(_get_field(item, "exchange"))
                        if not exch or exch == "TSE":
                            yielded = True
                            yield self._enrich_contract(item)
            if yielded:
                return

        # 2. Fallback: Shioaji v1.8.1 ContractsApi.list("STK") + contracts.info()
        if contracts_api is not None:
            list_fn = getattr(contracts_api, "list", None)
            if callable(list_fn):
                try:
                    items = list_fn("STK")
                    for item in _iter_group_items(items):
                        exch = _normalize_exchange(_get_field(item, "exchange"))
                        if not exch or exch == "TSE":
                            yield self._enrich_contract(item)
                except Exception:
                    pass

    def _get_stock_contract(self, code: str) -> Any | None:
        clean = str(code).strip()
        if not clean:
            return None
        if clean in self._contract_cache:
            return self._contract_cache[clean]

        api = self._require_api()
        rich_contracts = getattr(api, "Contracts", None)
        contracts_api = getattr(api, "contracts", None)

        # 1. Try Contracts.Stocks.TSE[code] / .get(code)
        for root in (rich_contracts, contracts_api):
            if root is None:
                continue
            stocks = getattr(root, "Stocks", None) or getattr(root, "stocks", None)
            if stocks is not None:
                tse = getattr(stocks, "TSE", None)
                for container in (tse, stocks):
                    if container is None:
                        continue
                    getter = getattr(container, "get", None)
                    if callable(getter):
                        try:
                            cand = getter(clean)
                            if cand is not None and str(_get_field(cand, "code", "")).strip() == clean:
                                exch = _normalize_exchange(_get_field(cand, "exchange"))
                                if container is tse or not exch or exch == "TSE":
                                    cand = self._enrich_contract(cand)
                                    self._contract_cache[clean] = cand
                                    return cand
                        except Exception:
                            pass
                    try:
                        cand = container[clean]
                        if cand is not None and str(_get_field(cand, "code", "")).strip() == clean:
                            exch = _normalize_exchange(_get_field(cand, "exchange"))
                            if container is tse or not exch or exch == "TSE":
                                cand = self._enrich_contract(cand)
                                self._contract_cache[clean] = cand
                                return cand
                    except Exception:
                        pass

        # 2. Direct contracts_api.get(code) (Shioaji v1.8.1 ContractsApi)
        for root in (contracts_api, rich_contracts):
            if root is None:
                continue
            direct_get = getattr(root, "get", None)
            if callable(direct_get):
                try:
                    cand = direct_get(clean)
                    if cand is not None and str(_get_field(cand, "code", "")).strip() == clean:
                        exch = _normalize_exchange(_get_field(cand, "exchange"))
                        if not exch or exch == "TSE":
                            cand = self._enrich_contract(cand)
                            self._contract_cache[clean] = cand
                            return cand
                except Exception:
                    pass

        # 3. Linear scan fallback over TSE contracts
        for item in self._iter_tse_stock_contracts():
            item_code = str(_get_field(item, "code", "")).strip()
            if item_code:
                self._contract_cache[item_code] = item
            if item_code == clean:
                return item

        return None

    def _get_taiex_contract(self) -> Any | None:
        api = self._require_api()
        candidate_codes = ("IX0001", "TSE001", "001")
        roots = [r for r in (getattr(api, "Contracts", None), getattr(api, "contracts", None)) if r is not None]

        for root in roots:
            direct_get = getattr(root, "get", None)
            if callable(direct_get):
                for idx_code in candidate_codes:
                    try:
                        cand = direct_get(idx_code)
                        if cand is not None:
                            return cand
                    except Exception:
                        pass

            indexs = getattr(root, "Indexs", None) or getattr(root, "indexs", None)
            if indexs is None:
                continue

            tse = getattr(indexs, "TSE", None)
            for container in (tse, indexs):
                if container is None:
                    continue
                for idx_code in candidate_codes:
                    getter = getattr(container, "get", None)
                    if callable(getter):
                        try:
                            cand = getter(idx_code)
                            if cand is not None:
                                return cand
                        except Exception:
                            pass
                    try:
                        cand = container[idx_code]
                        if cand is not None:
                            return cand
                    except Exception:
                        pass
                    cand = getattr(container, idx_code, None)
                    if cand is not None:
                        return cand

            for item in _iter_group_items(tse or indexs):
                if str(_get_field(item, "code", "")).strip() in candidate_codes:
                    return item
        return None

    def get_usage(self) -> tuple[float, float]:
        """Return (used_mb, remaining_mb) from `api.usage()`."""
        api = self._require_api()
        usage = api.usage()
        used_bytes = _opt_float(_get_field(usage, "bytes")) or 0.0
        remaining_bytes = _opt_float(_get_field(usage, "remaining_bytes")) or 0.0
        mb = 1024.0 * 1024.0
        return round(used_bytes / mb, 3), round(remaining_bytes / mb, 3)

    def get_twse_contracts(self) -> dict[str, dict[str, Any]]:
        """Return TWSE ordinary stocks and ETFs contract metadata keyed by stock code."""
        result: dict[str, dict[str, Any]] = {}
        for contract in self._iter_tse_stock_contracts():
            exch = _normalize_exchange(_get_field(contract, "exchange"))
            if exch and exch != "TSE":
                continue
            code = str(_get_field(contract, "code", "") or "").strip()
            asset_type = classify_twse_code(code)
            if asset_type is None:
                continue
            self._contract_cache[code] = contract
            result[code] = {
                "name": str(_get_field(contract, "name", "") or "").strip(),
                "asset_type": asset_type,
                "reference": _opt_float(_get_field(contract, "reference")),
                "limit_up": _opt_float(_get_field(contract, "limit_up")),
                "limit_down": _opt_float(_get_field(contract, "limit_down")),
                "contract": contract,
            }
        return result

    @staticmethod
    def _format_snapshot(snap: Any) -> dict[str, Any]:
        change_type = _get_field(snap, "change_type")
        change_type_str = str(getattr(change_type, "value", change_type)) if change_type is not None else ""
        return {
            "open": _opt_float(_get_field(snap, "open")),
            "high": _opt_float(_get_field(snap, "high")),
            "low": _opt_float(_get_field(snap, "low")),
            "close": _opt_float(_get_field(snap, "close")),
            "total_volume_lots": _opt_float(_get_field(snap, "total_volume")),
            "total_amount": _opt_float(_get_field(snap, "total_amount")),
            "change_rate": _opt_float(_get_field(snap, "change_rate")),
            "change_type": change_type_str,
            "ts": _get_field(snap, "ts"),
        }

    def get_snapshots(
        self,
        codes: Sequence[str],
        batch_size: int = 500,
        min_remaining_mb: float = 30.0,
    ) -> dict[str, dict[str, Any]]:
        """Fetch live/latest snapshots in batches of up to 500 contracts after quota guard."""
        api = self._require_api()
        unique_codes = list(dict.fromkeys(str(c).strip() for c in codes if str(c).strip()))
        if not unique_codes:
            return {}

        used_mb, remaining_mb = self.get_usage()
        if remaining_mb <= min_remaining_mb:
            raise RuntimeError(
                f"Shioaji remaining daily quota ({remaining_mb:.2f} MB, used {used_mb:.2f} MB) "
                f"is at or below safety threshold ({min_remaining_mb:.2f} MB)."
            )

        contracts_to_query: list[tuple[str, Any]] = []
        for code in unique_codes:
            contract = self._get_stock_contract(code)
            if contract is not None:
                contracts_to_query.append((code, contract))
            else:
                logger.warning("Shioaji contract not found for TWSE code %s", code)

        if not contracts_to_query:
            return {}

        effective_batch = max(1, min(int(batch_size), 500))
        results: dict[str, dict[str, Any]] = {}
        for i in range(0, len(contracts_to_query), effective_batch):
            chunk = contracts_to_query[i : i + effective_batch]
            snaps = api.snapshots([c for _, c in chunk]) or []
            for idx_in_chunk, snap in enumerate(snaps):
                snap_code = str(_get_field(snap, "code", "") or "").strip()
                if not snap_code and idx_in_chunk < len(chunk):
                    snap_code = chunk[idx_in_chunk][0]
                if snap_code:
                    results[snap_code] = self._format_snapshot(snap)

        return results

    def get_taiex_snapshot(self) -> dict[str, Any] | None:
        """Fetch snapshot for TAIEX (`IX0001` or `TSE001` fallback)."""
        api = self._require_api()
        contract = self._get_taiex_contract()
        if contract is None:
            return None
        snaps = api.snapshots([contract]) or []
        if not snaps:
            return None
        formatted = self._format_snapshot(snaps[0])
        formatted["code"] = str(_get_field(snaps[0], "code") or _get_field(contract, "code") or "IX0001")
        return formatted

    def get_price_at_1230_from_kbars(
        self,
        code: str,
        trade_date: str,
    ) -> tuple[float | None, float | None]:
        """Backfill (price_at_or_before_1230, min_low_up_to_1230) from 1-min Shioaji kbars.

        Shioaji Taiwan kbar `ts` values are Taipei local time stored as naive epoch ns
        (confirmed by Shioaji v1.8.1 `_core.pyi`). If all bars fall in UTC hours 00..06,
        automatically applies +8h offset to normalize into Taipei time.
        """
        api = self._require_api()
        contract = self._get_stock_contract(code)
        if contract is None:
            logger.warning("Cannot fetch kbars: contract not found for %s", code)
            return None, None

        kbars = api.kbars(contract=contract, start=trade_date, end=trade_date)
        if kbars is None:
            return None, None

        ts_list = _get_field(kbars, "ts") or []
        close_list = _get_field(kbars, "Close")
        if close_list is None:
            close_list = _get_field(kbars, "close") or []
        low_list = _get_field(kbars, "Low")
        if low_list is None:
            low_list = _get_field(kbars, "low") or []

        n = min(len(ts_list), len(close_list), len(low_list))
        if n == 0:
            return None, None

        timestamps = pd.to_datetime(ts_list[:n], unit="ns")

        # Defensive UTC->TST detection: Taiwan regular hours are 09:00-13:30 TST (01:00-05:30 UTC)
        hours = timestamps.hour
        if len(hours) > 0 and int(hours.max()) <= 6:
            timestamps = timestamps + pd.Timedelta(hours=8)

        df = pd.DataFrame(
            {
                "dt": timestamps,
                "close": [_opt_float(v) for v in close_list[:n]],
                "low": [_opt_float(v) for v in low_list[:n]],
            }
        )
        df["date_str"] = df["dt"].dt.strftime("%Y-%m-%d")
        df["time_str"] = df["dt"].dt.strftime("%H:%M:%S")
        cutoff_mask = (df["date_str"] == trade_date) & (df["time_str"] <= "12:30:00")
        filtered = df.loc[cutoff_mask].dropna(subset=["close"]).sort_values("dt")
        if filtered.empty:
            return None, None

        last_close = float(filtered["close"].iloc[-1])
        valid_lows = filtered["low"].dropna()
        min_low = float(valid_lows.min()) if not valid_lows.empty else last_close
        return last_close, min_low

    def get_disposition_stocks(self) -> list[DispositionRecord]:
        """Fetch official disposition stocks from `api.punish()` filtered to TWSE stocks/ETFs."""
        api = self._require_api()
        punish_fn = getattr(api, "punish", None)
        if not callable(punish_fn):
            return []

        try:
            punish = punish_fn()
        except Exception as exc:
            logger.warning("Shioaji api.punish() failed: %s", exc)
            return []

        if punish is None:
            return []

        records: list[DispositionRecord] = []
        seen: set[tuple[str, str, str]] = set()

        # Primary Shioaji v1.x columnar Punish object
        codes = _get_field(punish, "code")
        if isinstance(codes, Sequence) and not isinstance(codes, (str, bytes)):
            starts = _get_field(punish, "start_date") or []
            ends = _get_field(punish, "end_date") or []
            intervals = _get_field(punish, "interval") or []
            descriptions = _get_field(punish, "description") or []
            announced = _get_field(punish, "announced_date") or []

            for i, raw_code in enumerate(codes):
                code = str(raw_code or "").strip()
                if classify_twse_code(code) is None:
                    continue
                start_iso = _normalize_date_str(starts[i]) if i < len(starts) else None
                end_iso = _normalize_date_str(ends[i]) if i < len(ends) else None
                if not start_iso or not end_iso:
                    continue
                key = (code, start_iso, end_iso)
                if key in seen:
                    continue
                seen.add(key)

                interval_raw = str(intervals[i]).strip() if i < len(intervals) and intervals[i] is not None else ""
                desc_raw = (
                    str(descriptions[i]).strip() if i < len(descriptions) and descriptions[i] is not None else ""
                )
                interval_desc = interval_raw or desc_raw[:80]
                announced_iso = (_normalize_date_str(announced[i]) if i < len(announced) else None) or ""

                records.append(
                    DispositionRecord(
                        code=code,
                        start_date=start_iso,
                        end_date=end_iso,
                        interval_desc=interval_desc,
                        announced_date=announced_iso,
                        source="SHIOAJI",
                    )
                )
            return records

        # Defensive fallback: list of row objects/dicts
        if isinstance(punish, Sequence) and not isinstance(punish, (str, bytes)):
            for item in punish:
                code = str(_get_field(item, "code", "") or "").strip()
                if classify_twse_code(code) is None:
                    continue
                start_iso = _normalize_date_str(_get_field(item, "start_date"))
                end_iso = _normalize_date_str(_get_field(item, "end_date"))
                if not start_iso or not end_iso:
                    continue
                key = (code, start_iso, end_iso)
                if key in seen:
                    continue
                seen.add(key)
                interval_desc = str(
                    _get_field(item, "interval") or _get_field(item, "interval_desc") or _get_field(item, "description") or ""
                ).strip()[:80]
                announced_iso = _normalize_date_str(_get_field(item, "announced_date")) or ""
                records.append(
                    DispositionRecord(
                        code=code,
                        start_date=start_iso,
                        end_date=end_iso,
                        interval_desc=interval_desc,
                        announced_date=announced_iso,
                        source="SHIOAJI",
                    )
                )

        return records

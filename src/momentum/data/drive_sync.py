"""Google Drive synchronization for SQLite cache and monthly 21:00 Excel reports."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from momentum.data.cache import MarketCache

logger = logging.getLogger(__name__)

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
_DRIVE_ID_RE = re.compile(r"\b([A-Za-z0-9_-]{15,})\b")
_TRANSIENT_GDRIVE_ERROR_RE = re.compile(
    r"rate_limit_exceeded|ratelimitexceeded|userratelimitexceeded|quota exceeded|"
    r"too many requests|backenderror|internalerror|\b(?:429|500|502|503|504)\b",
    re.IGNORECASE,
)


def _is_transient_gdrive_error(stderr: str | None, stdout: str | None = None) -> bool:
    combined = f"{stderr or ''}\n{stdout or ''}"
    return bool(_TRANSIENT_GDRIVE_ERROR_RE.search(combined))


def _extract_month(trade_date: str) -> int:
    cleaned = trade_date.strip()
    if len(cleaned) == 8 and cleaned.isdigit():
        month = int(cleaned[4:6])
    else:
        parts = cleaned.split("-")
        if len(parts) < 2:
            raise ValueError(f"Invalid trade_date format: {trade_date!r}")
        month = int(parts[1])
    if not 1 <= month <= 12:
        raise ValueError(f"Month out of range (1..12) in trade_date: {trade_date!r}")
    return month


def _parse_id_from_output(stdout: str) -> tuple[str | None, str | None]:
    """Parse (file_id, web_view_link) from gdrive CLI JSON or plain-text output."""
    text = (stdout or "").strip()
    if not text:
        return None, None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            file_id = parsed.get("id") or parsed.get("file_id") or parsed.get("fileId")
            url = parsed.get("webViewLink") or parsed.get("url")
            return (str(file_id) if file_id else None), (str(url) if url else None)
    except json.JSONDecodeError:
        pass

    id_match = re.search(r"(?:ID|id)\s*[:=]\s*([A-Za-z0-9_-]{10,})", text)
    if id_match:
        return id_match.group(1), None
    url_match = re.search(r"https://drive\.google\.com/(?:file/d|drive/folders)/([A-Za-z0-9_-]+)", text)
    if url_match:
        return url_match.group(1), url_match.group(0)
    fallback = _DRIVE_ID_RE.search(text)
    if fallback:
        return fallback.group(1), None
    return None, None


class DriveSync:
    """Manages Google Drive `策略數據` monthly folders, SQLite backup/restore, and Excel uploads."""

    def __init__(
        self,
        root_folder_id: str,
        folders_state_path: Path | str,
        local_state_path: Path | str,
        gdrive_bin: str = "gdrive",
        *,
        max_retries: int = 5,
        retry_backoff_sec: float = 2.0,
        max_backoff_sec: float = 30.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.root_folder_id = root_folder_id.strip()
        self.folders_state_path = Path(folders_state_path)
        self.local_state_path = Path(local_state_path)
        self.gdrive_bin = gdrive_bin
        self.max_retries = max(1, int(max_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        self.max_backoff_sec = max(0.0, float(max_backoff_sec))
        self._sleep_fn = sleep_fn

    def _run_gdrive(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        cmd = [self.gdrive_bin, *args]
        last_proc: subprocess.CompletedProcess[str] | None = None
        for attempt in range(self.max_retries):
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                return proc
            last_proc = proc
            if attempt + 1 < self.max_retries and _is_transient_gdrive_error(proc.stderr, proc.stdout):
                delay = min(self.retry_backoff_sec * (2**attempt), self.max_backoff_sec)
                logger.warning(
                    "Transient gdrive failure on attempt %d/%d (%s); retrying in %.1fs",
                    attempt + 1,
                    self.max_retries,
                    (proc.stderr or proc.stdout or "").strip()[:200],
                    delay,
                )
                if delay > 0:
                    self._sleep_fn(delay)
                continue
            break

        assert last_proc is not None
        raise RuntimeError(
            f"gdrive command failed (exit {last_proc.returncode}): {' '.join(cmd)}\n"
            f"stderr: {(last_proc.stderr or '').strip()}\n"
            f"stdout: {(last_proc.stdout or '').strip()}"
        )

    def _list_folder(self, folder_id: str) -> list[dict[str, Any]]:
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

    @staticmethod
    def _load_json_dict(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _save_json_dict(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def ensure_monthly_folders(self) -> dict[str, str]:
        """Return {'1': id, ..., '12': id} for `1月`..`12月` under root_folder_id.

        Uses `folders_state_path` if all 12 months are already cached; otherwise inspects
        Google Drive, creates any missing monthly folders, and persists the mapping.
        """
        cached = self._load_json_dict(self.folders_state_path)
        if all(isinstance(cached.get(str(m)), str) and cached[str(m)].strip() for m in range(1, 13)):
            return {str(m): cached[str(m)].strip() for m in range(1, 13)}

        existing_items = self._list_folder(self.root_folder_id)
        name_to_id: dict[str, str] = {}
        for item in existing_items:
            if item.get("mimeType") == FOLDER_MIME_TYPE and item.get("name") and item.get("id"):
                name_to_id[str(item["name"])] = str(item["id"])

        mapping: dict[str, str] = {}
        created_any = False
        for month in range(1, 13):
            folder_name = f"{month}月"
            folder_id = name_to_id.get(folder_name)
            if not folder_id:
                proc = self._run_gdrive(
                    ["mutate", "mkdir", folder_name, "--parent", self.root_folder_id, "--json"]
                )
                folder_id, _ = _parse_id_from_output(proc.stdout)
                created_any = True
                if not folder_id:
                    refreshed = self._list_folder(self.root_folder_id)
                    for item in refreshed:
                        if item.get("mimeType") == FOLDER_MIME_TYPE and item.get("name") == folder_name:
                            folder_id = str(item["id"])
                            break
                if not folder_id:
                    raise RuntimeError(f"Created Drive folder {folder_name!r} but could not resolve its ID")
            mapping[str(month)] = folder_id

        if created_any or mapping != cached:
            self._save_json_dict(self.folders_state_path, mapping)

        return mapping

    def _find_file_in_folder(self, folder_id: str, filename: str) -> dict[str, Any] | None:
        items = self._list_folder(folder_id)
        for item in items:
            if item.get("mimeType") == FOLDER_MIME_TYPE:
                continue
            if str(item.get("name") or "") == filename:
                return item
        return None

    def sync_sqlite_to_drive(
        self,
        cache: MarketCache,
        remote_filename: str = "market_cache.sqlite",
    ) -> str:
        """Export a clean SQLite snapshot and upload/update it in Google Drive root_folder_id."""
        local_state = self._load_json_dict(self.local_state_path)
        db_file_id = str(local_state.get("gdrive_db_file_id") or "").strip() or None

        with tempfile.TemporaryDirectory(prefix="momentum_sqlite_sync_") as tmpdir:
            snap_path = Path(tmpdir) / remote_filename
            cache.export_clean_snapshot(snap_path)

            if not db_file_id:
                existing = self._find_file_in_folder(self.root_folder_id, remote_filename)
                if existing and existing.get("id"):
                    db_file_id = str(existing["id"])

            if db_file_id:
                proc = self._run_gdrive(["mutate", "update", db_file_id, str(snap_path), "--json"])
                parsed_id, _ = _parse_id_from_output(proc.stdout)
                if parsed_id:
                    db_file_id = parsed_id
            else:
                proc = self._run_gdrive(
                    [
                        "mutate",
                        "upload",
                        str(snap_path),
                        "--parent",
                        self.root_folder_id,
                        "--json",
                    ]
                )
                db_file_id, _ = _parse_id_from_output(proc.stdout)
                if not db_file_id:
                    found = self._find_file_in_folder(self.root_folder_id, remote_filename)
                    if found and found.get("id"):
                        db_file_id = str(found["id"])
                if not db_file_id:
                    raise RuntimeError("Uploaded SQLite snapshot to Drive but failed to parse file ID")

        local_state["gdrive_db_file_id"] = db_file_id
        local_state["gdrive_db_updated_at"] = datetime.now(timezone.utc).isoformat()
        self._save_json_dict(self.local_state_path, local_state)
        return db_file_id

    def restore_sqlite_from_drive(
        self,
        dest_db_path: Path | str,
        remote_filename: str = "market_cache.sqlite",
    ) -> bool:
        """Download market_cache.sqlite from Drive to dest_db_path atomically if present."""
        dest = Path(dest_db_path)
        local_state = self._load_json_dict(self.local_state_path)
        db_file_id = str(local_state.get("gdrive_db_file_id") or "").strip() or None

        if not db_file_id:
            existing = self._find_file_in_folder(self.root_folder_id, remote_filename)
            if existing and existing.get("id"):
                db_file_id = str(existing["id"])

        if not db_file_id:
            return False

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest.parent / f".{dest.name}.download.{os.getpid()}"
        if tmp_path.exists():
            tmp_path.unlink()

        try:
            self._run_gdrive(["readonly", "download", db_file_id, "--out", str(tmp_path)])
            if not tmp_path.exists() or tmp_path.stat().st_size == 0:
                raise RuntimeError(f"Downloaded empty SQLite file for Drive ID {db_file_id}")
            for sidecar in (Path(f"{dest}-wal"), Path(f"{dest}-shm")):
                if sidecar.exists():
                    sidecar.unlink()
            os.replace(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise

        local_state["gdrive_db_file_id"] = db_file_id
        self._save_json_dict(self.local_state_path, local_state)
        return True

    def upload_monthly_excel(self, xlsx_path: Path | str, trade_date: str) -> dict[str, str]:
        """Upload or in-place update a 21:00 Excel report into `策略數據/{M}月/`."""
        src = Path(xlsx_path)
        if not src.exists():
            raise FileNotFoundError(f"Excel report not found: {src}")

        month = _extract_month(trade_date)
        folder_name = f"{month}月"
        folders = self.ensure_monthly_folders()
        month_folder_id = folders[str(month)]

        existing = self._find_file_in_folder(month_folder_id, src.name)
        file_id: str | None = None
        url: str | None = None

        if existing and existing.get("id"):
            file_id = str(existing["id"])
            proc = self._run_gdrive(["mutate", "update", file_id, str(src), "--json"])
            parsed_id, parsed_url = _parse_id_from_output(proc.stdout)
            if parsed_id:
                file_id = parsed_id
            url = parsed_url or existing.get("webViewLink")
        else:
            proc = self._run_gdrive(
                [
                    "mutate",
                    "upload",
                    str(src),
                    "--parent",
                    month_folder_id,
                    "--json",
                ]
            )
            file_id, url = _parse_id_from_output(proc.stdout)
            if not file_id:
                found = self._find_file_in_folder(month_folder_id, src.name)
                if found and found.get("id"):
                    file_id = str(found["id"])
                    url = url or found.get("webViewLink")
            if not file_id:
                raise RuntimeError(f"Uploaded {src.name} to {folder_name} but could not resolve file ID")

        if not url:
            url = f"https://drive.google.com/file/d/{file_id}/view"

        return {
            "file_id": file_id,
            "folder_name": folder_name,
            "file_name": src.name,
            "url": url,
        }

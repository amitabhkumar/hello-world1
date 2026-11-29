"""Backfill Market_Data/Historical to TARGET_SESSIONS (default 60) trading days.
Skips any (dataset_type, trading_date) already present in Market_Data/Historical."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

IST = timezone(timedelta(hours=5, minutes=30))
OUT_DIR = Path("backfill_output")
OUT_DIR.mkdir(exist_ok=True)

TARGET_SESSIONS = int(os.environ.get("TARGET_SESSIONS", "60"))
END_DATE_STR = os.environ.get("END_DATE", "2026-11-27")
MAX_CALENDAR_DAYS = 130  # Safety cap while walking backwards

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Referer": "https://www.nseindia.com/",
}


def get_drive_token() -> str:
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": os.environ["GDRIVE_CLIENT_ID"],
            "client_secret": os.environ["GDRIVE_CLIENT_SECRET"],
            "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def get_parent_folder_id(token: str, folder_id: str) -> str:
    r = requests.get(
        f"https://www.googleapis.com/drive/v3/files/{folder_id}",
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": "id,name,parents"},
        timeout=30,
    )
    r.raise_for_status()
    parents = r.json().get("parents", [])
    if not parents:
        raise RuntimeError("Could not resolve parent Market_Data folder.")
    return parents[0]


def find_or_create_folder(token: str, parent_id: str, folder_name: str) -> str:
    q = (
        f"'{parent_id}' in parents and name = '{folder_name}' "
        "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    r = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}"},
        params={"q": q, "fields": "files(id,name)", "pageSize": 10},
        timeout=30,
    )
    r.raise_for_status()
    files = r.json().get("files", [])
    if files:
        return files[0]["id"]

    create_resp = requests.post(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={
            "name": folder_name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        },
        timeout=30,
    )
    create_resp.raise_for_status()
    return create_resp.json()["id"]


def list_folder_files(token: str, folder_id: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    page_token = None
    while True:
        params: dict[str, Any] = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "nextPageToken,files(id,name)",
            "pageSize": 1000,
        }
        if page_token:
            params["pageToken"] = page_token
        r = requests.get(
            "https://www.googleapis.com/drive/v3/files",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        files.extend(data.get("files", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return files


def extract_key(filename: str) -> tuple[str, str] | None:
    m = re.search(r"sec_bhavdata_full_(\d{2})(\d{2})(\d{4})", filename, re.IGNORECASE)
    if m:
        return ("nse_bhavcopy", f"{m.group(3)}-{m.group(2)}-{m.group(1)}")
    m = re.search(r"ind_close_all_(\d{2})(\d{2})(\d{4})", filename, re.IGNORECASE)
    if m:
        return ("nse_indices", f"{m.group(3)}-{m.group(2)}-{m.group(1)}")
    m = re.search(r"BhavCopy_BSE_CM_0_0_0_(\d{4})(\d{2})(\d{2})", filename, re.IGNORECASE)
    if m:
        return ("bse_bhavcopy", f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
    return None


def upload_csv(token: str, folder_id: str, filename: str, content: bytes) -> str:
    boundary = "titan_backfill_60d"
    metadata = {"name": filename, "parents": [folder_id]}
    body = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\n"
        "Content-Type: text/csv\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")

    r = requests.post(
        "https://www.googleapis.com/upload/drive/v3/files",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        params={"uploadType": "multipart"},
        data=body,
        timeout=60,
    )
    r.raise_for_status()
    return r.json()["id"]


def fetch_url(session: requests.Session, url: str) -> bytes | None:
    try:
        r = session.get(url, headers=HEADERS, timeout=30)
        if r.status_code == 200 and len(r.content) > 200 and b"<html" not in r.content[:200].lower():
            return r.content
    except Exception:
        pass
    return None


def main() -> None:
    token = get_drive_token()
    incoming_id = os.environ["GDRIVE_INCOMING_FOLDER_ID"]
    market_data_id = get_parent_folder_id(token, incoming_id)
    historical_id = find_or_create_folder(token, market_data_id, "Historical")

    existing_files = list_folder_files(token, historical_id)
    existing_keys = {k for f in existing_files if (k := extract_key(f["name"]))}

    http = requests.Session()
    end_dt = date.fromisoformat(END_DATE_STR)

    valid_sessions: list[str] = []
    uploaded: list[str] = []
    skipped_existing: list[str] = []
    missing_sources: list[str] = []

    for offset in range(MAX_CALENDAR_DAYS):
        if len(valid_sessions) >= TARGET_SESSIONS:
            break

        cur = end_dt - timedelta(days=offset)
        dt_iso = cur.isoformat()
        ddmmyyyy = cur.strftime("%d%m%Y")
        yyyymmdd = cur.strftime("%Y%m%d")

        # Skip weekends unless already known in Historical (e.g. Muhurat trading)
        if cur.weekday() >= 5 and ("nse_bhavcopy", dt_iso) not in existing_keys:
            continue

        targets = [
            (
                "nse_bhavcopy",
                f"sec_bhavdata_full_{ddmmyyyy}.csv",
                f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv",
            ),
            (
                "nse_indices",
                f"ind_close_all_{ddmmyyyy}.csv",
                f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{ddmmyyyy}.csv",
            ),
            (
                "bse_bhavcopy",
                f"BhavCopy_BSE_CM_0_0_0_{yyyymmdd}_F_0000.CSV",
                f"https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{yyyymmdd}_F_0000.CSV",
            ),
        ]

        # Check NSE Bhavcopy first to confirm this date was a real trading session
        nse_key = ("nse_bhavcopy", dt_iso)
        if nse_key in existing_keys:
            nse_ok = True
            skipped_existing.append(targets[0][1])
        else:
            nse_bytes = fetch_url(http, targets[0][2])
            if not nse_bytes:
                continue  # Holiday / non-trading day
            upload_csv(token, historical_id, targets[0][1], nse_bytes)
            uploaded.append(targets[0][1])
            existing_keys.add(nse_key)
            nse_ok = True
            time.sleep(0.4)

        if not nse_ok:
            continue

        valid_sessions.append(dt_iso)

        # Now fetch NSE Indices & BSE Bhavcopy for this confirmed trading session
        for ds_type, fname, url in targets[1:]:
            key = (ds_type, dt_iso)
            if key in existing_keys:
                skipped_existing.append(fname)
                continue
            raw = fetch_url(http, url)
            if raw:
                upload_csv(token, historical_id, fname, raw)
                uploaded.append(fname)
                existing_keys.add(key)
            else:
                missing_sources.append(f"{dt_iso}:{ds_type}")
            time.sleep(0.4)

    summary = {
        "generated_at_ist": datetime.now(IST).isoformat(),
        "target_sessions": TARGET_SESSIONS,
        "sessions_covered": len(valid_sessions),
        "date_min": min(valid_sessions) if valid_sessions else None,
        "date_max": max(valid_sessions) if valid_sessions else None,
        "uploaded_new_files": len(uploaded),
        "skipped_existing_files": len(skipped_existing),
        "missing_sources": missing_sources,
        "uploaded_list": uploaded,
    }
    (OUT_DIR / "backfill_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

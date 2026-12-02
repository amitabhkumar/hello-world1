import io
import os
import re
import requests
import pandas as pd


def _get_drive_headers() -> dict:
    client_id = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()

    if not all([client_id, client_secret, refresh_token]):
        raise RuntimeError("Missing GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN")

    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    resp.raise_for_status()
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _resolve_incoming_folder_id(headers: dict) -> str:
    folder_id = os.environ.get("GDRIVE_INCOMING_FOLDER_ID", "").strip()
    if folder_id:
        return folder_id

    resp = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers=headers,
        params={
            "q": "name = 'Incoming' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            "pageSize": 10,
            "fields": "files(id,name)",
        },
        timeout=30,
    )
    resp.raise_for_status()
    folders = resp.json().get("files", [])
    if not folders:
        raise RuntimeError("Could not find 'Incoming' folder in Google Drive")
    return folders[0]["id"]


def _collect_target_symbols(digest: dict) -> set:
    symbols = set()
    for key in (
        "baseline_top5_rvol20_positive",
        "baseline_top5_rvol20_negative",
        "top20_gainers_ordinary_eq_be",
        "top20_losers_ordinary_eq_be",
    ):
        for row in digest.get(key, []) or []:
            sym = str(row.get("symbol", "")).strip().upper()
            if sym:
                symbols.add(sym)

    cf = digest.get("carry_forward", {}) or {}
    for sym in (cf.get("headline_symbols", []) or []) + (cf.get("flagged_symbols", []) or []):
        if sym:
            symbols.add(str(sym).strip().upper())

    return symbols


def build_incoming_evidence(digest: dict) -> dict:
    """Pre-filter Market_Data/Incoming/ feeds for shortlisted + carried-forward symbols (0 LLM credits)."""
    target_symbols = _collect_target_symbols(digest)
    if not target_symbols:
        return {"status": "skipped", "reason": "No target symbols found in digest"}

    headers = _get_drive_headers()
    folder_id = _resolve_incoming_folder_id(headers)

    list_resp = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers=headers,
        params={
            "q": f"'{folder_id}' in parents and trashed = false",
            "orderBy": "modifiedTime desc",
            "pageSize": 100,
            "fields": "files(id,name,modifiedTime)",
        },
        timeout=30,
    )
    list_resp.raise_for_status()
    files = list_resp.json().get("files", [])

    def latest_match(prefix: str, ext: str):
        for f in files:
            name = f.get("name", "")
            if name.lower().startswith(prefix.lower()) and name.lower().endswith(ext.lower()):
                return f
        return None

    def download_text(file_id: str) -> str:
        r = requests.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            headers=headers,
            params={"alt": "media"},
            timeout=60,
        )
        r.raise_for_status()
        return r.text

    def filter_csv(file_meta: dict, max_rows: int = 30) -> dict:
        if not file_meta:
            return {"file": None, "match_count": 0, "matches": []}
        try:
            df = pd.read_csv(io.StringIO(download_text(file_meta["id"])))
            df.columns = [str(c).strip() for c in df.columns]
            sym_col = next(
                (c for c in df.columns if re.search(r"symbol|scrip|ticker", c, re.I)),
                None,
            )
            if not sym_col:
                return {
                    "file": file_meta["name"],
                    "modified_time": file_meta.get("modifiedTime"),
                    "match_count": 0,
                    "matches": [],
                    "note": "symbol column not found",
                }
            mask = df[sym_col].astype(str).str.strip().str.upper().isin(target_symbols)
            sub = df.loc[mask].head(max_rows).fillna("")
            return {
                "file": file_meta["name"],
                "modified_time": file_meta.get("modifiedTime"),
                "match_count": int(mask.sum()),
                "matches": sub.to_dict(orient="records"),
            }
        except Exception as exc:
            return {
                "file": file_meta["name"],
                "modified_time": file_meta.get("modifiedTime"),
                "error": str(exc),
                "match_count": 0,
                "matches": [],
            }

    return {
        "status": "loaded",
        "symbols_checked_count": len(target_symbols),
        "bulk_deals": filter_csv(latest_match("bulk_deals_", ".csv")),
        "block_deals": filter_csv(latest_match("block_deals_", ".csv")),
        "ca_feed": filter_csv(latest_match("ca_feed_", ".csv")),
        "eq_band_changes": filter_csv(latest_match("eq_band_changes_", ".csv")),
        "announcements": filter_csv(latest_match("announcements_", ".csv"), max_rows=40),
    }

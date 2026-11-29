"""TITAN MOMENTUM SOP V3.0 (Rev 1) — Reference Data Fetcher (Step 1).
Populates Market_Data/Incoming with:
  1. EQUITY_L.csv            (NSE master equity & ISIN list)
  2. symbol_sector_map.csv   (NSE sectoral index constituents -> exact index_name)
  3. etf_list_DDMMYYYY.csv   (Official NSE ETF list)
  4. ca_feed_DDMMYYYY.csv    (NSE corporate actions with corrected price_factor)
Each fetch is isolated so partial upstream throttling never blocks the remaining files."""
from __future__ import annotations

import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
OUT_DIR = Path("ref_data_output")
OUT_DIR.mkdir(exist_ok=True)

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

# Exact (slug, exact index_name in ind_close_all_*.csv) pairs
SECTOR_INDICES = [
    ("niftyauto", "Nifty Auto"),
    ("niftybank", "Nifty Bank"),
    ("niftyfinancialservices", "Nifty Financial Services"),
    ("niftyfmcg", "Nifty FMCG"),
    ("niftyit", "Nifty IT"),
    ("niftymedia", "Nifty Media"),
    ("niftymetal", "Nifty Metal"),
    ("niftypharma", "Nifty Pharma"),
    ("niftypsubank", "Nifty PSU Bank"),
    ("niftyprivatebank", "Nifty Private Bank"),
    ("niftyrealty", "Nifty Realty"),
    ("niftyhealthcare", "Nifty Healthcare Index"),
    ("niftyconsumerdurables", "Nifty Consumer Durables"),
    ("niftyoilgas", "Nifty Oil & Gas"),
    ("niftyenergy", "Nifty Energy"),
    ("niftyinfra", "Nifty Infrastructure"),
    ("niftycommodities", "Nifty Commodities"),
    ("niftypse", "Nifty PSE"),
]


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


def upload_or_update_file(
    token: str, folder_id: str, filename: str, content: bytes, mime_type: str = "text/csv"
) -> str:
    existing_files = list_folder_files(token, folder_id)
    existing = next((f for f in existing_files if f["name"] == filename), None)

    metadata: dict[str, Any] = {"name": filename}
    if not existing:
        metadata["parents"] = [folder_id]

    boundary = "titan_ref_data_boundary"
    body = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": f"multipart/related; boundary={boundary}",
    }
    if existing:
        r = requests.patch(
            f"https://www.googleapis.com/upload/drive/v3/files/{existing['id']}",
            headers=headers,
            params={"uploadType": "multipart"},
            data=body,
            timeout=60,
        )
    else:
        r = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files",
            headers=headers,
            params={"uploadType": "multipart"},
            data=body,
            timeout=60,
        )
    r.raise_for_status()
    return r.json()["id"]


def make_nse_session() -> requests.Session:
    sess = requests.Session()
    sess.headers.update(NSE_HEADERS)
    try:
        sess.get("https://www.nseindia.com/", timeout=20)
    except Exception:
        pass
    return sess


def fetch_equity_l(token: str, incoming_id: str) -> dict[str, Any]:
    url = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
    r = requests.get(url, headers=NSE_HEADERS, timeout=30)
    r.raise_for_status()
    raw = r.content
    df = pd.read_csv(io.BytesIO(raw))
    (OUT_DIR / "EQUITY_L.csv").write_bytes(raw)
    fid = upload_or_update_file(token, incoming_id, "EQUITY_L.csv", raw)
    return {"status": "ok", "file": "EQUITY_L.csv", "rows": int(len(df)), "file_id": fid}


def fetch_symbol_sector_map(token: str, incoming_id: str, today_iso: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    loaded_indices: list[str] = []
    failed_indices: list[str] = []

    for slug, index_name in SECTOR_INDICES:
        url = f"https://nsearchives.nseindia.com/content/indices/ind_{slug}list.csv"
        try:
            r = requests.get(url, headers=NSE_HEADERS, timeout=20)
            if r.status_code != 200 or not r.content:
                failed_indices.append(f"{index_name} (HTTP {r.status_code})")
                continue
            df = pd.read_csv(io.BytesIO(r.content))
            df.columns = [re.sub(r"[^A-Z0-9]+", "_", str(c).strip().upper()).strip("_") for c in df.columns]
            sym_col = next((c for c in ["SYMBOL"] if c in df.columns), None)
            isin_col = next((c for c in ["ISIN_CODE", "ISIN", "ISIN_NUMBER"] if c in df.columns), None)
            if not sym_col:
                failed_indices.append(f"{index_name} (no SYMBOL col)")
                continue
            loaded_indices.append(index_name)
            for _, rec in df.iterrows():
                sym = str(rec[sym_col]).strip().upper()
                if not sym or sym == "NAN":
                    continue
                rows.append(
                    {
                        "symbol": sym,
                        "isin": str(rec[isin_col]).strip() if isin_col and pd.notna(rec[isin_col]) else "",
                        "sector_index_name": index_name,
                        "sector_effective_date": today_iso,
                        "source_url": url,
                    }
                )
        except Exception as e:
            failed_indices.append(f"{index_name} ({e})")

    if not rows:
        raise RuntimeError(f"No sector constituent CSVs loaded. Failures: {failed_indices}")

    out_df = pd.DataFrame(rows).drop_duplicates(subset=["symbol"], keep="first")
    raw = out_df.to_csv(index=False).encode("utf-8")
    (OUT_DIR / "symbol_sector_map.csv").write_bytes(raw)
    fid = upload_or_update_file(token, incoming_id, "symbol_sector_map.csv", raw)
    return {
        "status": "ok",
        "file": "symbol_sector_map.csv",
        "unique_symbols": int(len(out_df)),
        "indices_loaded": len(loaded_indices),
        "indices_failed": failed_indices,
        "file_id": fid,
    }


def fetch_etf_list(sess: requests.Session, token: str, incoming_id: str, ddmmyyyy: str) -> dict[str, Any]:
    url = "https://www.nseindia.com/api/etf"
    r = sess.get(url, timeout=30)
    r.raise_for_status()
    payload = r.json()
    data = payload.get("data", []) if isinstance(payload, dict) else []
    rows = []
    for item in data:
        sym = str(item.get("symbol") or "").strip().upper()
        if sym:
            rows.append(
                {
                    "SYMBOL": sym,
                    "UNDERLYING_SYMBOL": str(item.get("assets") or "").strip(),
                    "SECURITY_NAME": str(item.get("meta", {}).get("companyName") or "").strip(),
                }
            )
    if not rows:
        raise RuntimeError("NSE /api/etf returned 0 rows.")

    fname = f"etf_list_{ddmmyyyy}.csv"
    raw = pd.DataFrame(rows).drop_duplicates(subset=["SYMBOL"]).to_csv(index=False).encode("utf-8")
    (OUT_DIR / fname).write_bytes(raw)
    fid = upload_or_update_file(token, incoming_id, fname, raw)
    return {"status": "ok", "file": fname, "rows": len(rows), "file_id": fid}


def parse_ca_purpose(purpose: str) -> tuple[str, float | None, bool]:
    """Return (ca_type, price_factor, needs_manual_review).
    Split (F_old -> F_new): price_factor = F_new / F_old  (e.g. Rs 10 -> Rs 1 = 0.1)
    Bonus (a:b = a new for b held): price_factor = b / (a + b) (e.g. 1:1 = 0.5)
    Rights: flagged needs_manual_review=True (never silently adjusted)."""
    p = str(purpose or "").strip()
    pl = p.lower()

    if "rights" in pl:
        return ("rights", None, True)

    # Face value split: "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share"
    if "split" in pl or "sub-division" in pl or "sub division" in pl:
        m = re.search(
            r"from\s*(?:rs\.?|re\.?|inr)?\s*(\d+(?:\.\d+)?)\s*/?-?.*?to\s*(?:rs\.?|re\.?|inr)?\s*(\d+(?:\.\d+)?)",
            pl,
        )
        if m:
            f_old, f_new = float(m.group(1)), float(m.group(2))
            if f_old > 0 and f_new > 0 and f_new != f_old:
                return ("split", round(f_new / f_old, 8), False)
        return ("split", None, True)

    # Bonus: "Bonus 1:1" or "Bonus 3:2"
    if "bonus" in pl:
        m = re.search(r"(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)", pl)
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            if (a + b) > 0:
                return ("bonus", round(b / (a + b), 8), False)
        return ("bonus", None, True)

    return ("other", None, False)


def fetch_ca_feed(
    sess: requests.Session, token: str, incoming_id: str, ddmmyyyy: str, now_ist: datetime
) -> dict[str, Any]:
    from_dt = (now_ist - timedelta(days=100)).strftime("%d-%m-%Y")
    to_dt = (now_ist + timedelta(days=14)).strftime("%d-%m-%Y")
    url = (
        f"https://www.nseindia.com/api/corporates-corporateActions"
        f"?index=equities&from_date={from_dt}&to_date={to_dt}"
    )
    r = sess.get(url, timeout=30)
    r.raise_for_status()
    items = r.json()
    if not isinstance(items, list):
        raise RuntimeError("Unexpected NSE corporateActions response format.")

    rows: list[dict[str, Any]] = []
    for it in items:
        sym = str(it.get("symbol") or "").strip().upper()
        ex_raw = str(it.get("exDate") or "").strip()
        purpose = str(it.get("subject") or it.get("purpose") or "").strip()
        if not sym or not ex_raw or ex_raw == "-":
            continue
        ca_type, factor, manual_rev = parse_ca_purpose(purpose)
        if ca_type == "other":
            continue
        parsed_ex = pd.to_datetime(ex_raw, format="mixed", dayfirst=True, errors="coerce")
        if pd.isna(parsed_ex):
            continue
        rows.append(
            {
                "symbol": sym,
                "isin": str(it.get("isin") or "").strip(),
                "ex_date": parsed_ex.strftime("%Y-%m-%d"),
                "purpose": purpose,
                "price_factor": factor,
                "ca_type": ca_type,
                "needs_manual_review": manual_rev,
                "source_url": url,
            }
        )

    fname = f"ca_feed_{ddmmyyyy}.csv"
    out_df = pd.DataFrame(rows)
    if not out_df.empty:
        out_df = out_df.drop_duplicates(subset=["symbol", "ex_date", "ca_type"])
    raw = out_df.to_csv(index=False).encode("utf-8")
    (OUT_DIR / fname).write_bytes(raw)
    fid = upload_or_update_file(token, incoming_id, fname, raw)
    return {
        "status": "ok",
        "file": fname,
        "events_total": int(len(out_df)),
        "auto_adjustable": int((~out_df["needs_manual_review"]).sum()) if not out_df.empty else 0,
        "file_id": fid,
    }


def main() -> None:
    now_ist = datetime.now(IST)
    today_iso = now_ist.strftime("%Y-%m-%d")
    ddmmyyyy = now_ist.strftime("%d%m%Y")

    token = get_drive_token()
    incoming_id = os.environ["GDRIVE_INCOMING_FOLDER_ID"]
    sess = make_nse_session()

    results: dict[str, Any] = {"generated_at_ist": now_ist.isoformat(), "fetches": {}}

    for name, fn in [
        ("equity_l", lambda: fetch_equity_l(token, incoming_id)),
        ("symbol_sector_map", lambda: fetch_symbol_sector_map(token, incoming_id, today_iso)),
        ("etf_list", lambda: fetch_etf_list(sess, token, incoming_id, ddmmyyyy)),
        ("ca_feed", lambda: fetch_ca_feed(sess, token, incoming_id, ddmmyyyy, now_ist)),
    ]:
        try:
            results["fetches"][name] = fn()
        except Exception as e:
            results["fetches"][name] = {"status": "failed", "error": str(e)}

    summary_bytes = json.dumps(results, indent=2).encode("utf-8")
    (OUT_DIR / "fetch_reference_data_summary.json").write_bytes(summary_bytes)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()

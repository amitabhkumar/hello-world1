"""TITAN MOMENTUM SOP V3.0 (Rev 1) — Production Reference A Math & Record-Contract Engine (Step A).
- Strict ISO YYYY-MM-DD parsing before dayfirst=True (prevents BSE month/day swap) + future-date guardrail.
- Uses internal DATE1/TradDt as authoritative trading date with md5Checksum/size duplicate-vs-republish check.
- Computes all Reference A metrics (ret_1d/2d/3d/5d/20d, RVOL20, deliv_ratio20, MA20/50, 20/50/252d
  breakouts & breakdowns) with explicit *_na_reason strings for every null numeric field.
- Resolves ISIN (sec_list -> EQUITY_L -> BSE Bhavcopy cross-match) with isin_na_reason fallback.
- Excludes ETFs, REITs/InvITs, and Rights Entitlements (-RE/-RT suffix, ISIN type 20, or name match)
  from ordinary-equity baselines while preserving all rows in the full 30-day CSVs.
- Auto-loads Incoming reference feeds (ca_feed_*.csv, etf_list_*.csv, symbol_sector_map.csv)
  with full backward CA adjustment (price * factor, volume / factor) and sector_map_coverage stats.
- Pre-filters Incoming NSE feeds (bulk_deals, block_deals, ca_feed, eq_band_changes, announcements)
  for shortlisted + carried-forward symbols into digest['incoming_evidence'] with ZERO row truncation.
- Preserves parent Research_Ledger pending_triage counts, stale split & date buckets without zeroing out.
- Attaches latest-date peer 1/3/5/20-session returns in digest['peer_context'].
- Reads EOD Bhavcopies & Indices from both Market_Data/Historical and Market_Data/Incoming.
- Writes CSVs & compact digest to Market_Data/Processed, summary to Logs, and local audit_30d_output/."""
from __future__ import annotations

import io
import json
import math
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
OUT_DIR = Path("audit_30d_output")
OUT_DIR.mkdir(exist_ok=True)

SPECIAL_SESSIONS = {"2026-11-08"}
CA_ANOMALY_RET_PCT = 35.0

ETF_NAME_RE = re.compile(
    r"\b(ETF|BEES|IETF|INDEX\s*FUND|EXCHANGE\s*TRADED|REIT|INVIT|BHARAT\s*BOND)\b",
    re.IGNORECASE,
)
ETF_SYM_RE = re.compile(
    r"(BEES|IETF|ETF|LIQUID|LOWVOL|LARGEMID|MAKEINDIA|ELMDIV|MID150|SMALL250|ALPHA50|MOM100|GILT)$",
    re.IGNORECASE,
)
RIGHTS_SYM_RE = re.compile(r"-(RE\d*|RT\d*)$", re.IGNORECASE)
RIGHTS_ISIN_RE = re.compile(r"^IN[EF][A-Z0-9]{4}20\d{3}$", re.IGNORECASE)
RIGHTS_NAME_RE = re.compile(r"\bRIGHTS?\s*ENTITLEMENT\b", re.IGNORECASE)

PRIORITY_INDICES = [
    "Nifty 50",
    "Nifty 500",
    "Nifty 100",
    "Nifty 200",
    "NIFTY Midcap 100",
    "NIFTY Midcap 150",
    "NIFTY Smallcap 100",
    "NIFTY Smallcap 250",
    "NIFTY SME EMERGE",
    "India VIX",
    "Nifty Bank",
    "Nifty Auto",
    "Nifty Financial Services",
    "Nifty FMCG",
    "Nifty IT",
    "Nifty Media",
    "Nifty Metal",
    "Nifty Pharma",
    "Nifty PSU Bank",
    "Nifty Private Bank",
    "Nifty Realty",
    "Nifty Healthcare Index",
    "Nifty Consumer Durables",
    "Nifty Oil & Gas",
    "Nifty Energy",
    "Nifty Infrastructure",
    "Nifty Commodities",
    "Nifty PSE",
    "Nifty India Defence",
    "Nifty Capital Markets",
]


def sanitize_json(obj: Any) -> Any:
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        v = float(obj)
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(obj, dict):
        return {k: sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_json(v) for v in obj]
    return obj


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
        raise RuntimeError("Could not resolve parent folder.")
    return parents[0]


def find_folder(token: str, parent_id: str, folder_name: str) -> str | None:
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
    return files[0]["id"] if files else None


def find_or_create_folder(token: str, parent_id: str, folder_name: str) -> str:
    existing = find_folder(token, parent_id, folder_name)
    if existing:
        return existing
    r = requests.post(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={
            "name": folder_name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["id"]


def list_folder_files(token: str, folder_id: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    page_token = None
    while True:
        params: dict[str, Any] = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime,md5Checksum)",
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


def download_bytes(token: str, file_id: str) -> bytes:
    r = requests.get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        headers={"Authorization": f"Bearer {token}"},
        params={"alt": "media"},
        timeout=60,
    )
    r.raise_for_status()
    return r.content


def upload_or_update_file(
    token: str, folder_id: str, filename: str, content: bytes, mime_type: str
) -> str:
    existing_files = list_folder_files(token, folder_id)
    existing = next((f for f in existing_files if f["name"] == filename), None)

    metadata: dict[str, Any] = {"name": filename}
    if not existing:
        metadata["parents"] = [folder_id]

    boundary = "titan_sop_v3_boundary"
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


def is_true_duplicate(file_a: dict[str, Any], file_b: dict[str, Any]) -> bool:
    if file_a.get("md5Checksum") and file_b.get("md5Checksum"):
        return file_a["md5Checksum"] == file_b["md5Checksum"]
    return bool(file_a.get("size") and file_a.get("size") == file_b.get("size"))


def parse_eod_key(filename: str) -> tuple[str, str] | None:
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


def parse_band_change_date(filename: str) -> str | None:
    m = re.search(r"eq_band_changes_(\d{2})(\d{2})(\d{4})", filename, re.IGNORECASE)
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None


def parse_checkpoint_date(text: str | None) -> date | None:
    if not text:
        return None
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None
    m_dmy = re.search(
        r"(\d{1,2})[- ](Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[- ]?(\d{2,4})?",
        text,
        re.IGNORECASE,
    )
    if m_dmy:
        mon_map = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        day = int(m_dmy.group(1))
        mon = mon_map[m_dmy.group(2).lower()[:3]]
        yr = int(m_dmy.group(3)) if m_dmy.group(3) else datetime.now(IST).year
        if yr < 100:
            yr += 2000
        try:
            return date(yr, mon, day)
        except ValueError:
            return None
    return None


def normalize_cols(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [re.sub(r"[^A-Z0-9]+", "_", str(c).strip().upper()).strip("_") for c in df.columns]
    return df


def pick_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    for c in candidates:
        if c in df.columns:
            return c
    return None


def pick_latest_incoming(
    incoming_files: list[dict[str, Any]], pattern: str
) -> dict[str, Any] | None:
    matched: list[tuple[str, str, dict[str, Any]]] = []
    for f in incoming_files:
        m = re.search(pattern, f["name"], re.IGNORECASE)
        if m:
            dt_key = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
            matched.append((dt_key, f.get("modifiedTime", ""), f))
    if not matched:
        return None
    matched.sort(key=lambda x: (x[0], x[1]))
    return matched[-1][2]


def extract_internal_trade_date(df: pd.DataFrame, date_candidates: list[str]) -> str | None:
    dcol = pick_col(df, date_candidates)
    if not dcol:
        return None
    vals = df[dcol].dropna().astype(str).str.strip()
    if vals.empty:
        return None
    raw_val = vals.mode().iloc[0]

    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:\b|T|\s)", raw_val)
    if m_iso:
        try:
            return datetime.strptime(m_iso.group(0)[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            pass

    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y%m%d"):
        try:
            return datetime.strptime(raw_val, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue

    parsed = pd.to_datetime(raw_val, format="mixed", dayfirst=True, errors="coerce")
    return parsed.strftime("%Y-%m-%d") if pd.notna(parsed) else None


def deduplicate_consecutive_sessions(
    df: pd.DataFrame, exchange_label: str, integrity_log: dict[str, list[dict[str, Any]]]
) -> pd.DataFrame:
    if df.empty:
        return df
    dates = sorted(df["trading_date"].unique())
    drop_dates: set[str] = set()
    prev_valid: pd.Series | None = None
    prev_dt: str | None = None

    for dt in dates:
        cur = df[df["trading_date"] == dt].set_index(["symbol", "series"])["close"]
        cur = cur[~cur.index.duplicated(keep="first")]
        if prev_valid is not None:
            common = prev_valid.index.intersection(cur.index)
            if len(common) > 100:
                pct_same = float((prev_valid.loc[common] == cur.loc[common]).mean())
                if pct_same > 0.90:
                    drop_dates.add(dt)
                    integrity_log["duplicate_files_skipped"].append(
                        {
                            "exchange": exchange_label,
                            "skipped_date": dt,
                            "reason": f"consecutive_duplicate_of_{prev_dt} ({pct_same*100:.2f}% identical closes)",
                            "content_identical_md5_or_size": False,
                        }
                    )
                    continue
        prev_valid = cur
        prev_dt = dt

    return df[~df["trading_date"].isin(drop_dates)].copy()


def load_incoming_reference_data(
    token: str, incoming_files: list[dict[str, Any]]
) -> dict[str, Any]:
    sec_file = pick_latest_incoming(incoming_files, r"^sec_list_(\d{2})(\d{2})(\d{4})\.csv$")
    eq_list_file = next(
        (f for f in incoming_files if f["name"].upper() == "EQUITY_L.CSV"), None
    )
    gsm_file = pick_latest_incoming(incoming_files, r"List_of_GSM_Securities_(\d{2})(\d{2})(\d{4})_records\.csv$")
    asm_file = pick_latest_incoming(incoming_files, r"List_of_Short_Term_ASM_Securities_(\d{2})(\d{2})(\d{4})_records\.csv$")
    band_file = pick_latest_incoming(incoming_files, r"^eq_band_changes_(\d{2})(\d{2})(\d{4})\.csv$")
    etf_file = pick_latest_incoming(incoming_files, r"^etf_list_(\d{2})(\d{2})(\d{4})\.csv$")
    ca_file = pick_latest_incoming(incoming_files, r"^ca_feed_(\d{2})(\d{2})(\d{4})\.csv$")
    sector_file = next(
        (f for f in incoming_files if f["name"].lower() == "symbol_sector_map.csv"), None
    )

    sec_info: dict[str, dict[str, Any]] = {}
    if sec_file:
        df = normalize_cols(pd.read_csv(io.BytesIO(download_bytes(token, sec_file["id"]))))
        sym_col = pick_col(df, ["SYMBOL"])
        name_col = pick_col(df, ["SECURITY_NAME", "NAME_OF_COMPANY", "SECURITY"])
        band_col = pick_col(df, ["BAND", "PRICE_BAND"])
        isin_col = pick_col(df, ["ISIN_NUMBER", "ISIN"])
        if sym_col:
            for _, row in df.iterrows():
                sym = str(row[sym_col]).strip().upper()
                sec_name = str(row[name_col]).strip() if name_col and pd.notna(row[name_col]) else ""
                band_val = str(row[band_col]).strip() if band_col and pd.notna(row[band_col]) else ""
                isin_val = str(row[isin_col]).strip() if isin_col and pd.notna(row[isin_col]) else ""
                sec_info[sym] = {
                    "security_name": sec_name,
                    "price_band": band_val,
                    "isin": isin_val or None,
                    "is_etf_name": bool(ETF_NAME_RE.search(sec_name)),
                    "is_rights_name": bool(RIGHTS_NAME_RE.search(sec_name)),
                }

    if eq_list_file:
        try:
            edf = normalize_cols(pd.read_csv(io.BytesIO(download_bytes(token, eq_list_file["id"]))))
            sym_col = pick_col(edf, ["SYMBOL"])
            isin_col = pick_col(edf, ["ISIN_NUMBER", "ISIN"])
            if sym_col and isin_col:
                for _, row in edf.iterrows():
                    sym = str(row[sym_col]).strip().upper()
                    isin_val = str(row[isin_col]).strip() if pd.notna(row[isin_col]) else ""
                    if isin_val:
                        sec_info.setdefault(sym, {})["isin"] = isin_val
        except Exception:
            pass

    def load_symbol_set(file_obj: dict[str, Any] | None) -> set[str]:
        if not file_obj:
            return set()
        try:
            df = normalize_cols(pd.read_csv(io.BytesIO(download_bytes(token, file_obj["id"]))))
            sym_col = pick_col(df, ["SYMBOL", "NSE_SYMBOL", "SECURITY_SYMBOL", "SCRIP_ID"])
            if not sym_col:
                return set()
            return set(df[sym_col].dropna().astype(str).str.strip().str.upper())
        except Exception:
            return set()

    official_etfs = load_symbol_set(etf_file)

    ca_events: list[dict[str, Any]] = []
    if ca_file:
        try:
            cdf = normalize_cols(pd.read_csv(io.BytesIO(download_bytes(token, ca_file["id"]))))
            sym_c = pick_col(cdf, ["SYMBOL"])
            ex_c = pick_col(cdf, ["EX_DATE", "EXDATE"])
            fac_c = pick_col(cdf, ["PRICE_FACTOR", "ADJUSTMENT_FACTOR", "RATIO"])
            type_c = pick_col(cdf, ["CA_TYPE", "TYPE", "PURPOSE"])
            src_c = pick_col(cdf, ["SOURCE_URL", "SOURCE"])
            rev_c = pick_col(cdf, ["NEEDS_MANUAL_REVIEW"])
            if sym_c and ex_c and fac_c:
                for _, r in cdf.iterrows():
                    if rev_c and str(r.get(rev_c, "")).strip().lower() == "true":
                        continue
                    fac = pd.to_numeric(r[fac_c], errors="coerce")
                    if pd.isna(fac) or fac <= 0:
                        continue
                    ca_events.append(
                        {
                            "symbol": str(r[sym_c]).strip().upper(),
                            "ex_date": str(r[ex_c]).strip(),
                            "price_factor": float(fac),
                            "ca_type": str(r[type_c]).strip() if type_c and pd.notna(r[type_c]) else "unknown",
                            "source_url": str(r[src_c]).strip() if src_c and pd.notna(r[src_c]) else ca_file["name"],
                        }
                    )
        except Exception:
            pass

    sector_map_df = pd.DataFrame()
    if sector_file:
        try:
            sdf = normalize_cols(pd.read_csv(io.BytesIO(download_bytes(token, sector_file["id"]))))
            sym_c = pick_col(sdf, ["SYMBOL"])
            idx_c = pick_col(sdf, ["SECTOR_INDEX_NAME", "INDEX_NAME"])
            if sym_c and idx_c:
                sector_map_df = pd.DataFrame(
                    {
                        "symbol": sdf[sym_c].astype(str).str.strip().str.upper(),
                        "sector_index_name": sdf[idx_c].astype(str).str.strip(),
                    }
                ).drop_duplicates(subset=["symbol"], keep="first")
        except Exception:
            pass

    return {
        "sources": {
            "sec_list": sec_file["name"] if sec_file else None,
            "equity_l_isin_list": eq_list_file["name"] if eq_list_file else None,
            "gsm_list": gsm_file["name"] if gsm_file else None,
            "st_asm_list": asm_file["name"] if asm_file else None,
            "eq_band_changes": band_file["name"] if band_file else None,
            "official_etf_list": etf_file["name"] if etf_file else None,
            "ca_feed": ca_file["name"] if ca_file else None,
            "symbol_sector_map": sector_file["name"] if sector_file else None,
        },
        "source_modified_times": {
            "sec_list": sec_file.get("modifiedTime") if sec_file else None,
            "gsm_list": gsm_file.get("modifiedTime") if gsm_file else None,
            "st_asm_list": asm_file.get("modifiedTime") if asm_file else None,
            "eq_band_changes": band_file.get("modifiedTime") if band_file else None,
            "ca_feed": ca_file.get("modifiedTime") if ca_file else None,
        },
        "sec_info": sec_info,
        "gsm_symbols": load_symbol_set(gsm_file),
        "st_asm_symbols": load_symbol_set(asm_file),
        "band_changed_symbols": load_symbol_set(band_file),
        "band_change_effective_date": parse_band_change_date(band_file["name"]) if band_file else None,
        "official_etfs": official_etfs,
        "ca_events": ca_events,
        "sector_map_df": sector_map_df,
        "bse_isin_map": {},
    }


def apply_backward_ca_adjustments(
    df: pd.DataFrame, ca_events: list[dict[str, Any]]
) -> tuple[pd.DataFrame, int]:
    out = df.copy()
    out["ca_adjusted"] = False
    out["ca_note"] = None
    out["ca_source"] = None
    applied_count = 0

    if not ca_events or out.empty:
        return out, 0

    for col in ["prev_close", "open", "high", "low", "close", "volume", "deliv_qty"]:
        if col in out.columns:
            out[col] = out[col].astype("float64")

    for ev in ca_events:
        sym, ex_dt, fac = ev["symbol"], ev["ex_date"], ev["price_factor"]
        sym_mask = out["symbol"].str.upper() == sym
        if not sym_mask.any():
            continue

        ex_mask = sym_mask & (out["trading_date"] == ex_dt)
        if ex_mask.any():
            out.loc[ex_mask, "prev_close"] = out.loc[ex_mask, "prev_close"] * fac
            out.loc[ex_mask, "ca_adjusted"] = True
            out.loc[ex_mask, "ca_note"] = f"{ev['ca_type']} price_factor={fac}"
            out.loc[ex_mask, "ca_source"] = ev["source_url"]
            applied_count += 1

        prior_mask = sym_mask & (out["trading_date"] < ex_dt)
        if prior_mask.any():
            for pcol in ["prev_close", "open", "high", "low", "close"]:
                out.loc[prior_mask, pcol] = out.loc[prior_mask, pcol] * fac
            out.loc[prior_mask, "volume"] = out.loc[prior_mask, "volume"] / fac
            if "deliv_qty" in out.columns:
                out.loc[prior_mask, "deliv_qty"] = out.loc[prior_mask, "deliv_qty"] / fac

    return out, applied_count


def apply_reference_a_equity_math(df: pd.DataFrame, group_cols: list[str]) -> pd.DataFrame:
    df = df.sort_values(group_cols + ["trading_date"]).reset_index(drop=True)
    df["is_special_session"] = df["trading_date"].isin(SPECIAL_SESSIONS)

    pos_prices = (
        (df["open"] > 0) & (df["high"] > 0) & (df["low"] > 0) & (df["close"] > 0) & (df["prev_close"] > 0)
    )
    min_oc = np.minimum(df["open"], df["close"])
    max_oc = np.maximum(df["open"], df["close"])
    range_ok = (df["low"] <= min_oc) & (max_oc <= df["high"])
    vol_ok = df["volume"] >= 0
    df["data_quality_ok"] = (pos_prices & range_ok & vol_ok).fillna(False)

    df["ret_1d_pct"] = np.where(df["prev_close"] > 0, 100.0 * (df["close"] / df["prev_close"] - 1.0), np.nan)
    df["gap_pct"] = np.where(df["prev_close"] > 0, 100.0 * (df["open"] / df["prev_close"] - 1.0), np.nan)
    df["open_to_close_pct"] = np.where(df["open"] > 0, 100.0 * (df["close"] / df["open"] - 1.0), np.nan)

    df["ca_anomaly_flag"] = (df["ret_1d_pct"].abs() >= CA_ANOMALY_RET_PCT) & (~df["ca_adjusted"])
    df["ca_status"] = np.where(
        df["ca_adjusted"],
        "adjusted",
        np.where(df["ca_anomaly_flag"], "quarantined_unadjusted", "normal"),
    )

    hl_range = df["high"] - df["low"]
    df["close_location"] = np.where(hl_range > 0, (df["close"] - df["low"]) / hl_range, np.nan)
    df["close_location_na_reason"] = np.where(
        df["close_location"].isna(),
        np.where(hl_range == 0, "H=L — flat session", "missing OHLC"),
        None,
    )
    df["high_to_close_giveback_pct"] = np.where(
        df["high"] > 0, 100.0 * (df["high"] - df["close"]) / df["high"], np.nan
    )
    df["turnover_proxy"] = (df["close"] * df["volume"]).round(2)

    g_all = df.groupby(group_cols, group_keys=False)
    df["ret_2d_pct"] = g_all["close"].pct_change(2).mul(100)
    df["ret_3d_pct"] = g_all["close"].pct_change(3).mul(100)
    df["ret_5d_pct"] = g_all["close"].pct_change(5).mul(100)
    df["ret_20d_pct"] = g_all["close"].pct_change(20).mul(100)

    norm_mask = (~df["is_special_session"]) & df["data_quality_ok"]
    norm = df.loc[norm_mask, group_cols + ["trading_date", "close", "high", "low", "volume"]].copy()
    has_deliv = "deliv_qty" in df.columns
    if has_deliv:
        norm["deliv_qty"] = df.loc[norm_mask, "deliv_qty"]

    g_norm = norm.groupby(group_cols, group_keys=False)
    norm["available_history_sessions"] = g_norm.cumcount() + 1

    norm["vol_ma20_prior"] = g_norm["volume"].transform(lambda s: s.shift(1).rolling(20, min_periods=20).mean())
    norm["prior_high_20d"] = g_norm["high"].transform(lambda s: s.shift(1).rolling(20, min_periods=20).max())
    norm["prior_low_20d"] = g_norm["low"].transform(lambda s: s.shift(1).rolling(20, min_periods=20).min())
    norm["ma20"] = g_norm["close"].transform(lambda s: s.rolling(20, min_periods=20).mean())

    norm["prior_high_50d"] = g_norm["high"].transform(lambda s: s.shift(1).rolling(50, min_periods=50).max())
    norm["prior_low_50d"] = g_norm["low"].transform(lambda s: s.shift(1).rolling(50, min_periods=50).min())
    norm["ma50"] = g_norm["close"].transform(lambda s: s.rolling(50, min_periods=50).mean())

    norm["prior_high_252d"] = g_norm["high"].transform(lambda s: s.shift(1).rolling(252, min_periods=252).max())
    norm["prior_low_252d"] = g_norm["low"].transform(lambda s: s.shift(1).rolling(252, min_periods=252).min())

    merge_cols = [
        "available_history_sessions",
        "vol_ma20_prior", "prior_high_20d", "prior_low_20d", "ma20",
        "prior_high_50d", "prior_low_50d", "ma50",
        "prior_high_252d", "prior_low_252d",
    ]
    if has_deliv:
        norm["deliv_qty_ma20_prior"] = g_norm["deliv_qty"].transform(
            lambda s: s.shift(1).rolling(20, min_periods=20).mean()
        )
        merge_cols.append("deliv_qty_ma20_prior")

    df = df.merge(norm[group_cols + ["trading_date"] + merge_cols], on=group_cols + ["trading_date"], how="left")

    df["rvol20"] = np.where(df["vol_ma20_prior"] > 0, df["volume"] / df["vol_ma20_prior"], np.nan)
    df["is_breakout_20d"] = (df["close"] > df["prior_high_20d"]).fillna(False)
    df["is_breakdown_20d"] = (df["close"] < df["prior_low_20d"]).fillna(False)
    df["ma20_dist_pct"] = np.where(df["ma20"] > 0, 100.0 * (df["close"] / df["ma20"] - 1.0), np.nan)

    df["is_breakout_50d"] = (df["close"] > df["prior_high_50d"]).fillna(False)
    df["is_breakdown_50d"] = (df["close"] < df["prior_low_50d"]).fillna(False)
    df["ma50_dist_pct"] = np.where(df["ma50"] > 0, 100.0 * (df["close"] / df["ma50"] - 1.0), np.nan)

    df["is_breakout_52w"] = np.where(df["prior_high_252d"].notna(), df["close"] > df["prior_high_252d"], None)
    df["is_breakdown_52w"] = np.where(df["prior_low_252d"].notna(), df["close"] < df["prior_low_252d"], None)

    if has_deliv:
        df["deliv_ratio20"] = np.where(
            df["deliv_qty_ma20_prior"] > 0, df["deliv_qty"] / df["deliv_qty_ma20_prior"], np.nan
        )

    hist_cnt = df["available_history_sessions"].fillna(0).astype(int)
    for h, req in [("2d", 3), ("3d", 4), ("5d", 6), ("20d", 21)]:
        df[f"ret_{h}_na_reason"] = np.where(
            df[f"ret_{h}_pct"].notna(),
            None,
            f"fewer than {req} sessions of history (" + hist_cnt.astype(str) + " available)",
        )

    df["rvol20_na_reason"] = np.where(
        df["rvol20"].notna(),
        None,
        np.where(
            df["is_special_session"],
            "special/shortened session excluded from normal baseline",
            np.where(
                hist_cnt <= 20,
                "fewer than 20 comparable prior normal sessions (" + hist_cnt.astype(str) + " available)",
                "non-positive prior 20-session mean volume",
            ),
        ),
    )
    df["ma20_na_reason"] = np.where(
        df["ma20"].notna(),
        None,
        "fewer than 20 normal sessions (" + hist_cnt.astype(str) + " available)",
    )
    df["ma50_na_reason"] = np.where(
        df["ma50"].notna(),
        None,
        "fewer than 50 normal sessions (" + hist_cnt.astype(str) + " available)",
    )
    df["breakout_52w_na_reason"] = np.where(
        df["prior_high_252d"].notna(),
        None,
        "fewer than 252 prior normal sessions (" + hist_cnt.astype(str) + " available)",
    )
    df["breakdown_52w_na_reason"] = np.where(
        df["prior_low_252d"].notna(),
        None,
        "fewer than 252 prior normal sessions (" + hist_cnt.astype(str) + " available)",
    )
    if "deliv_pct" in df.columns:
        df["deliv_pct_na_reason"] = np.where(
            df["deliv_pct"].notna(),
            None,
            np.where(
                df["series"] == "BE",
                "Trade-for-Trade (BE) series — exchange omits delivery %",
                "delivery data unavailable in source bhavcopy",
            ),
        )

    for col in [
        "ret_1d_pct", "ret_2d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct",
        "gap_pct", "open_to_close_pct", "close_location", "high_to_close_giveback_pct",
        "vol_ma20_prior", "rvol20", "prior_high_20d", "prior_low_20d", "ma20", "ma20_dist_pct",
        "prior_high_50d", "prior_low_50d", "ma50", "ma50_dist_pct", "deliv_ratio20",
    ]:
        if col in df.columns:
            df[col] = df[col].round(4)

    return df


def attach_benchmark_and_sector_excess(
    eq_df: pd.DataFrame, idx_df: pd.DataFrame, sector_map_df: pd.DataFrame
) -> pd.DataFrame:
    if eq_df.empty or idx_df.empty:
        return eq_df

    out = eq_df.copy()
    for idx_name, prefix in [("Nifty 50", "nifty50"), ("Nifty 500", "nifty500")]:
        sub = idx_df[idx_df["index_name"] == idx_name][
            ["trading_date", "ret_1d_pct", "ret_2d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct"]
        ].rename(
            columns={
                "ret_1d_pct": f"_{prefix}_1d",
                "ret_2d_pct": f"_{prefix}_2d",
                "ret_3d_pct": f"_{prefix}_3d",
                "ret_5d_pct": f"_{prefix}_5d",
                "ret_20d_pct": f"_{prefix}_20d",
            }
        )
        out = out.merge(sub, on="trading_date", how="left")
        for h in ["1d", "2d", "3d", "5d", "20d"]:
            out[f"excess_{prefix}_{h}_pct"] = (out[f"ret_{h}_pct"] - out[f"_{prefix}_{h}"]).round(4)
        out = out.drop(columns=[f"_{prefix}_1d", f"_{prefix}_2d", f"_{prefix}_3d", f"_{prefix}_5d", f"_{prefix}_20d"])

    if not sector_map_df.empty:
        out = out.merge(sector_map_df, on="symbol", how="left")
        sec_idx = idx_df[
            ["trading_date", "index_name", "ret_1d_pct", "ret_2d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct"]
        ].rename(
            columns={
                "index_name": "sector_index_name",
                "ret_1d_pct": "_sec_1d",
                "ret_2d_pct": "_sec_2d",
                "ret_3d_pct": "_sec_3d",
                "ret_5d_pct": "_sec_5d",
                "ret_20d_pct": "_sec_20d",
            }
        )
        out = out.merge(sec_idx, on=["trading_date", "sector_index_name"], how="left")
        for h in ["1d", "2d", "3d", "5d", "20d"]:
            out[f"excess_sector_{h}_pct"] = (out[f"ret_{h}_pct"] - out[f"_sec_{h}"]).round(4)
        out = out.drop(columns=["_sec_1d", "_sec_2d", "_sec_3d", "_sec_5d", "_sec_20d"])
        out["sector_na_reason"] = np.where(
            out["sector_index_name"].isna(), "symbol not in symbol_sector_map.csv", None
        )
    else:
        out["sector_index_name"] = None
        for h in ["1d", "2d", "3d", "5d", "20d"]:
            out[f"excess_sector_{h}_pct"] = np.nan
        out["sector_na_reason"] = "symbol_sector_map.csv not yet loaded in Incoming"

    return out


def compute_nse_all_series_30d(
    token: str,
    hist_files: list[dict[str, Any]],
    ref_data: dict[str, Any],
    integrity_log: dict[str, list[dict[str, Any]]],
    today_iso: str,
) -> tuple[pd.DataFrame, int]:
    by_fname = {
        key[1]: f
        for f in hist_files
        if (key := parse_eod_key(f["name"])) and key[0] == "nse_bhavcopy"
    }
    selected_dates = sorted(by_fname.keys())[-70:]
    by_trade_date: dict[str, tuple[dict[str, Any], pd.DataFrame]] = {}

    for fname_dt in selected_dates:
        fobj = by_fname[fname_dt]
        raw = download_bytes(token, fobj["id"])
        df = normalize_cols(pd.read_csv(io.BytesIO(raw)))

        internal_dt = extract_internal_trade_date(df, ["DATE1", "TRADDT", "TIMESTAMP"])
        effective_dt = internal_dt or fname_dt

        if effective_dt > today_iso:
            integrity_log["future_dates_rejected"].append(
                {"exchange": "NSE", "file": fobj["name"], "parsed_date": effective_dt, "today_ist": today_iso}
            )
            continue

        if effective_dt in by_trade_date:
            existing_fobj, _ = by_trade_date[effective_dt]
            if is_true_duplicate(existing_fobj, fobj):
                integrity_log["duplicate_files_skipped"].append(
                    {
                        "exchange": "NSE",
                        "file": fobj["name"],
                        "date1": effective_dt,
                        "reason": "DATE1 already loaded; content identical (md5Checksum/size match)",
                        "content_identical_md5_or_size": True,
                    }
                )
                continue
            else:
                if fobj.get("modifiedTime", "") > existing_fobj.get("modifiedTime", ""):
                    integrity_log["date_republished"].append(
                        {
                            "exchange": "NSE",
                            "date1": effective_dt,
                            "kept": fobj["name"],
                            "superseded": existing_fobj["name"],
                            "reason": "same DATE1; content differs (exchange revision); later modifiedTime wins",
                        }
                    )
                    by_trade_date[effective_dt] = (fobj, df)
                else:
                    integrity_log["date_republished"].append(
                        {
                            "exchange": "NSE",
                            "date1": effective_dt,
                            "kept": existing_fobj["name"],
                            "superseded": fobj["name"],
                            "reason": "same DATE1; content differs (exchange revision); earlier modifiedTime skipped",
                        }
                    )
                continue

        by_trade_date[effective_dt] = (fobj, df)

    frames: list[pd.DataFrame] = []
    for effective_dt in sorted(by_trade_date.keys()):
        _, df = by_trade_date[effective_dt]
        sym_col = pick_col(df, ["SYMBOL", "TCKRSYMB", "SECURITY_SYMBOL"])
        ser_col = pick_col(df, ["SERIES", "SCTYSRS"])
        prev_col = pick_col(df, ["PREV_CLOSE", "PRVSCLSGPRIC"])
        open_col = pick_col(df, ["OPEN_PRICE", "OPNPRIC", "OPEN"])
        high_col = pick_col(df, ["HIGH_PRICE", "HGHPRIC", "HIGH"])
        low_col = pick_col(df, ["LOW_PRICE", "LWPRIC", "LOW"])
        close_col = pick_col(df, ["CLOSE_PRICE", "CLSPRIC", "CLOSE"])
        vol_col = pick_col(df, ["TTL_TRD_QNTY", "TOTTRADQTY", "VOLUME"])
        turn_col = pick_col(df, ["TURNOVER_LACS", "TTLTRFVAL", "TURNOVER"])
        deliv_qty_col = pick_col(df, ["DELIV_QTY", "DELIVQTY"])
        deliv_pct_col = pick_col(df, ["DELIV_PER", "DELIVPER"])

        if not sym_col or not close_col or not vol_col:
            continue

        series_vals = df[ser_col].astype(str).str.strip() if ser_col else "UNKNOWN"
        reported_turn = pd.to_numeric(df[turn_col], errors="coerce") if turn_col else np.nan
        if turn_col == "TURNOVER_LACS":
            reported_turn = reported_turn * 100000.0

        sub = pd.DataFrame(
            {
                "trading_date": effective_dt,
                "exchange": "NSE",
                "symbol": df[sym_col].astype(str).str.strip(),
                "series": series_vals,
                "is_eq_be": series_vals.isin(["EQ", "BE"]) if ser_col else False,
                "prev_close": pd.to_numeric(df[prev_col], errors="coerce") if prev_col else np.nan,
                "open": pd.to_numeric(df[open_col], errors="coerce") if open_col else np.nan,
                "high": pd.to_numeric(df[high_col], errors="coerce") if high_col else np.nan,
                "low": pd.to_numeric(df[low_col], errors="coerce") if low_col else np.nan,
                "close": pd.to_numeric(df[close_col], errors="coerce"),
                "volume": pd.to_numeric(df[vol_col], errors="coerce"),
                "reported_turnover": reported_turn,
                "deliv_qty": pd.to_numeric(df[deliv_qty_col], errors="coerce") if deliv_qty_col else np.nan,
                "deliv_pct": pd.to_numeric(df[deliv_pct_col], errors="coerce") if deliv_pct_col else np.nan,
            }
        ).dropna(subset=["symbol", "close", "volume"])
        frames.append(sub)

    if not frames:
        return pd.DataFrame(), 0

    raw_all = deduplicate_consecutive_sessions(pd.concat(frames, ignore_index=True), "NSE", integrity_log)
    adj_all, ca_applied = apply_backward_ca_adjustments(raw_all, ref_data["ca_events"])
    all_df = apply_reference_a_equity_math(adj_all, ["symbol", "series"])

    valid_dates = sorted(all_df["trading_date"].unique())
    last_30_dates = set(valid_dates[-30:])
    out = all_df[all_df["trading_date"].isin(last_30_dates)].sort_values(
        ["trading_date", "symbol", "series"]
    ).copy()

    sec_info = ref_data["sec_info"]
    official_etfs = ref_data["official_etfs"]
    bse_isin_map = ref_data.get("bse_isin_map", {})

    def _is_rights_entitlement(sym: str) -> bool:
        su = str(sym).strip().upper()
        info = sec_info.get(su, {})
        isin_val = str(info.get("isin") or bse_isin_map.get(su) or "").strip().upper()
        return (
            bool(RIGHTS_SYM_RE.search(su))
            or bool(RIGHTS_ISIN_RE.match(isin_val))
            or bool(info.get("is_rights_name", False))
        )

    out["is_rights_entitlement"] = out["symbol"].apply(_is_rights_entitlement)
    out["is_etf_or_non_ordinary"] = out["is_rights_entitlement"] | out["symbol"].apply(
        lambda s: (s.upper() in official_etfs)
        or bool(sec_info.get(s.upper(), {}).get("is_etf_name", False))
        or bool(ETF_SYM_RE.search(s))
    )
    return out, ca_applied


def compute_bse_30d(
    token: str,
    hist_files: list[dict[str, Any]],
    ref_data: dict[str, Any],
    integrity_log: dict[str, list[dict[str, Any]]],
    today_iso: str,
) -> pd.DataFrame:
    by_fname = {
        key[1]: f
        for f in hist_files
        if (key := parse_eod_key(f["name"])) and key[0] == "bse_bhavcopy"
    }
    selected_dates = sorted(by_fname.keys())[-70:]
    by_trade_date: dict[str, tuple[dict[str, Any], pd.DataFrame]] = {}

    for fname_dt in selected_dates:
        fobj = by_fname[fname_dt]
        raw = download_bytes(token, fobj["id"])
        df = normalize_cols(pd.read_csv(io.BytesIO(raw)))

        internal_dt = extract_internal_trade_date(df, ["TRADDT", "BIZDT", "DATE1"])
        effective_dt = internal_dt or fname_dt

        if effective_dt > today_iso:
            integrity_log["future_dates_rejected"].append(
                {"exchange": "BSE", "file": fobj["name"], "parsed_date": effective_dt, "today_ist": today_iso}
            )
            continue

        if effective_dt in by_trade_date:
            existing_fobj, _ = by_trade_date[effective_dt]
            if is_true_duplicate(existing_fobj, fobj):
                continue
            if fobj.get("modifiedTime", "") > existing_fobj.get("modifiedTime", ""):
                by_trade_date[effective_dt] = (fobj, df)
            continue
        by_trade_date[effective_dt] = (fobj, df)

    frames: list[pd.DataFrame] = []
    for effective_dt in sorted(by_trade_date.keys()):
        _, df = by_trade_date[effective_dt]
        sym_col = pick_col(df, ["TCKRSYMB", "SYMBOL", "SC_NAME"])
        isin_col = pick_col(df, ["ISIN"])
        ser_col = pick_col(df, ["SCTYSRS", "SERIES", "SC_GROUP"])
        prev_col = pick_col(df, ["PRVSCLSGPRIC", "PREV_CLOSE", "PREVCLOSE"])
        open_col = pick_col(df, ["OPNPRIC", "OPEN"])
        high_col = pick_col(df, ["HGHPRIC", "HIGH"])
        low_col = pick_col(df, ["LWPRIC", "LOW"])
        close_col = pick_col(df, ["CLSPRIC", "CLOSE"])
        vol_col = pick_col(df, ["TTLTRADGVOL", "TOTTRADQTY", "NO_OF_SHRS"])
        turn_col = pick_col(df, ["TTLTRFVAL", "NET_TURNOV"])

        if not sym_col or not close_col or not vol_col:
            continue

        sub = pd.DataFrame(
            {
                "trading_date": effective_dt,
                "exchange": "BSE",
                "symbol": df[sym_col].astype(str).str.strip(),
                "isin": df[isin_col].astype(str).str.strip() if isin_col else "",
                "series": df[ser_col].astype(str).str.strip() if ser_col else "UNKNOWN",
                "prev_close": pd.to_numeric(df[prev_col], errors="coerce") if prev_col else np.nan,
                "open": pd.to_numeric(df[open_col], errors="coerce") if open_col else np.nan,
                "high": pd.to_numeric(df[high_col], errors="coerce") if high_col else np.nan,
                "low": pd.to_numeric(df[low_col], errors="coerce") if low_col else np.nan,
                "close": pd.to_numeric(df[close_col], errors="coerce"),
                "volume": pd.to_numeric(df[vol_col], errors="coerce"),
                "reported_turnover": pd.to_numeric(df[turn_col], errors="coerce") if turn_col else np.nan,
            }
        ).dropna(subset=["symbol", "close", "volume"])
        frames.append(sub)

    if not frames:
        return pd.DataFrame()

    raw_all = deduplicate_consecutive_sessions(pd.concat(frames, ignore_index=True), "BSE", integrity_log)
    adj_all, _ = apply_backward_ca_adjustments(raw_all, ref_data["ca_events"])
    all_df = apply_reference_a_equity_math(adj_all, ["symbol", "series"])

    valid_dates = sorted(all_df["trading_date"].unique())
    last_30_dates = set(valid_dates[-30:])
    return all_df[all_df["trading_date"].isin(last_30_dates)].sort_values(
        ["trading_date", "symbol", "series"]
    )


def compute_nse_indices_30d(token: str, hist_files: list[dict[str, Any]]) -> pd.DataFrame:
    by_date = {
        key[1]: f
        for f in hist_files
        if (key := parse_eod_key(f["name"])) and key[0] == "nse_indices"
    }
    sorted_dates = sorted(by_date.keys())
    selected_dates = sorted_dates[-70:]
    frames: list[pd.DataFrame] = []

    for dt in selected_dates:
        raw = download_bytes(token, by_date[dt]["id"])
        df = normalize_cols(pd.read_csv(io.BytesIO(raw)))

        name_col = pick_col(df, ["INDEX_NAME", "INDEX"])
        open_col = pick_col(df, ["OPEN_INDEX_VALUE", "OPEN"])
        high_col = pick_col(df, ["HIGH_INDEX_VALUE", "HIGH"])
        low_col = pick_col(df, ["LOW_INDEX_VALUE", "LOW"])
        close_col = pick_col(df, ["CLOSING_INDEX_VALUE", "CLOSE"])
        chg_pct_col = pick_col(df, ["CHANGE_PERCENT", "CHANGE_IN_PERCENT", "CHANGE"])

        if not name_col or not close_col:
            continue

        sub = pd.DataFrame(
            {
                "trading_date": dt,
                "index_name": df[name_col].astype(str).str.strip(),
                "open": pd.to_numeric(df[open_col], errors="coerce") if open_col else np.nan,
                "high": pd.to_numeric(df[high_col], errors="coerce") if high_col else np.nan,
                "low": pd.to_numeric(df[low_col], errors="coerce") if low_col else np.nan,
                "close": pd.to_numeric(df[close_col], errors="coerce"),
                "reported_chg_pct": pd.to_numeric(df[chg_pct_col], errors="coerce") if chg_pct_col else np.nan,
            }
        ).dropna(subset=["index_name", "close"])
        frames.append(sub)

    if not frames:
        return pd.DataFrame()

    all_df = pd.concat(frames, ignore_index=True).sort_values(["index_name", "trading_date"])
    g = all_df.groupby("index_name", group_keys=False)
    all_df["ret_1d_pct"] = g["close"].pct_change(1).mul(100).round(4)
    all_df["ret_2d_pct"] = g["close"].pct_change(2).mul(100).round(4)
    all_df["ret_3d_pct"] = g["close"].pct_change(3).mul(100).round(4)
    all_df["ret_5d_pct"] = g["close"].pct_change(5).mul(100).round(4)
    all_df["ret_20d_pct"] = g["close"].pct_change(20).mul(100).round(4)
    all_df["ma20"] = g["close"].transform(lambda s: s.rolling(20, min_periods=20).mean()).round(4)
    all_df["ma50"] = g["close"].transform(lambda s: s.rolling(50, min_periods=50).mean()).round(4)
    all_df["is_special_session"] = all_df["trading_date"].isin(SPECIAL_SESSIONS)

    last_30_dates = set(sorted_dates[-30:])
    return all_df[all_df["trading_date"].isin(last_30_dates)].sort_values(
        ["trading_date", "index_name"]
    )


def enrich_access_record(rec: dict[str, Any], ref_data: dict[str, Any]) -> dict[str, Any]:
    sym = str(rec.get("symbol", "")).upper()
    series = str(rec.get("series", "")).upper()
    info = ref_data["sec_info"].get(sym, {})
    band = info.get("price_band") or None
    is_gsm = sym in ref_data["gsm_symbols"]
    is_st_asm = sym in ref_data["st_asm_symbols"]
    band_changed = sym in ref_data["band_changed_symbols"]

    isin_val = info.get("isin") or ref_data["bse_isin_map"].get(sym) or None
    isin_na_reason = None if isin_val else "not found in sec_list, EQUITY_L, or BSE Bhavcopy cross-match"

    notes: list[str] = []
    if series == "BE":
        notes.append("Trade-for-Trade (BE)")
    if is_gsm:
        notes.append("GSM")
    if is_st_asm:
        notes.append("Short-Term ASM")
    if band in {"2", "5"}:
        notes.append(f"Tight Band ({band}%)")
    if band_changed:
        notes.append("Band Changed")

    if notes:
        status = "Constrained"
    elif ref_data["sources"]["sec_list"]:
        status = "No known special constraint"
    else:
        status = "Unknown"

    rec["isin"] = isin_val
    rec["isin_na_reason"] = isin_na_reason
    rec["price_band"] = band
    rec["is_gsm"] = is_gsm
    rec["is_st_asm"] = is_st_asm
    rec["band_changed"] = band_changed
    rec["band_change_effective_for_session"] = (
        ref_data["band_change_effective_date"] if band_changed else None
    )
    rec["access_status"] = status
    rec["access_notes"] = notes
    return rec


def load_research_ledger_continuity(token: str) -> dict[str, Any]:
    q = "name contains 'Research_Ledger' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    r = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}"},
        params={"q": q, "fields": "files(id,name)", "pageSize": 20},
        timeout=30,
    )
    r.raise_for_status()
    folders = r.json().get("files", [])
    if not folders:
        return {"loaded": False, "reason": "Research_Ledger folder not found"}

    ledger_files = list_folder_files(token, folders[0]["id"])
    v3_jsons = [
        f
        for f in ledger_files
        if re.match(r"^TITAN_V3\.0_\d{4}-\d{2}-\d{2}_", f["name"], re.IGNORECASE)
        and f["name"].lower().endswith(".json")
        and not re.search(r"_(DELIVERY|CHECKPOINT)\.json$", f["name"], re.IGNORECASE)
    ]
    v3_jsons.sort(key=lambda x: x.get("modifiedTime", ""), reverse=True)
    if not v3_jsons:
        return {"loaded": False, "reason": "No TITAN_V3.0_*.json files found in Research_Ledger"}

    latest = v3_jsons[0]
    try:
        raw = json.loads(download_bytes(token, latest["id"]).decode("utf-8", errors="replace"))
    except Exception as e:
        return {"loaded": False, "last_run_file": latest["name"], "reason": f"parse_error: {e}"}

    headlines = raw.get("headlines") or raw.get("headline") or []
    flagged = raw.get("flagged_cards") or raw.get("flagged") or []
    developing = raw.get("developing") or []

    # 1. Collect item-level pending arrays across all SOP V3.0 keys
    pending_list: list[Any] = []
    pending_source_path = "none"
    for key in ("pending", "pending_work", "pending_research", "pending_items", "inherited_pending"):
        val = raw.get(key)
        if isinstance(val, list) and len(val) > len(pending_list):
            pending_list = val
            pending_source_path = f"top_level.{key}"

    ow = raw.get("outstanding_work") if isinstance(raw.get("outstanding_work"), dict) else {}
    cf_parent = raw.get("carry_forward") if isinstance(raw.get("carry_forward"), dict) else {}
    pt_parent = raw.get("pending_triage") if isinstance(raw.get("pending_triage"), dict) else {}
    ria_parent = raw.get("research_item_accounting") if isinstance(raw.get("research_item_accounting"), dict) else {}

    for container_name, container in [("outstanding_work", ow), ("carry_forward", cf_parent)]:
        for key in ("pending", "pending_work", "pending_research", "pending_items", "inherited_pending"):
            val = container.get(key)
            if isinstance(val, list) and len(val) > len(pending_list):
                pending_list = val
                pending_source_path = f"{container_name}.{key}"

    # 2. Preserve bucketed counts from pending_triage.date_buckets (list of dicts) or dict-based buckets
    parent_buckets: dict[str, int] = {}
    bucket_source_path = "derived_from_pending_list"

    if isinstance(pt_parent.get("date_buckets"), list):
        parsed_pt_buckets: dict[str, int] = {}
        for item in pt_parent["date_buckets"]:
            if isinstance(item, dict) and item.get("session_date") and isinstance(item.get("count"), (int, float)):
                parsed_pt_buckets[str(item["session_date"])] = int(item["count"])
        if sum(parsed_pt_buckets.values()) > sum(parent_buckets.values()):
            parent_buckets = parsed_pt_buckets
            bucket_source_path = "top_level.pending_triage.date_buckets"

    for container_name, container in [("top_level", raw), ("carry_forward", cf_parent), ("outstanding_work", ow), ("pending_triage", pt_parent)]:
        for bkey in ("pending_by_session_date", "inherited_pending_by_date", "pending_buckets"):
            bval = container.get(bkey)
            if isinstance(bval, dict) and bval:
                cleaned = {str(k): int(v) for k, v in bval.items() if isinstance(v, (int, float))}
                if sum(cleaned.values()) > sum(parent_buckets.values()):
                    parent_buckets = cleaned
                    bucket_source_path = f"{container_name}.{bkey}"

    parent_reported_total = 0
    for container in (raw, cf_parent, ow, pt_parent, ria_parent):
        for ckey in ("total", "pending_total_count", "inherited_pending_count", "pending_count", "historical_pending_separate"):
            cval = container.get(ckey)
            if isinstance(cval, (int, float)) and int(cval) > parent_reported_total:
                parent_reported_total = int(cval)

    parent_reported_stale: int | None = None
    for container in (pt_parent, cf_parent, ow, raw):
        for skey in ("stale", "stale_pending_count"):
            sval = container.get(skey)
            if isinstance(sval, (int, float)) and int(sval) > 0:
                parent_reported_stale = int(sval)
                break
        if parent_reported_stale is not None:
            break

    promoted_warnings: list[dict[str, Any]] = []
    raw_warning_count = 0

    top_w = raw.get("open_warnings") or []
    if isinstance(top_w, list):
        for w in top_w:
            raw_warning_count += 1
            promoted_warnings.append({"source_path": "top_level.open_warnings", "warning": w})

    for section_name, cards in [
        ("headlines", headlines),
        ("flagged_cards", flagged),
        ("developing", developing),
    ]:
        if not isinstance(cards, list):
            continue
        for card in cards:
            if not isinstance(card, dict):
                continue
            sym = str(card.get("symbol") or card.get("ticker") or card.get("issuer") or "UNKNOWN").upper()
            for wkey in ["open_warnings", "warnings"]:
                wval = card.get(wkey)
                if isinstance(wval, list):
                    for w in wval:
                        if w:
                            raw_warning_count += 1
                            promoted_warnings.append(
                                {"symbol": sym, "source_path": f"{section_name}.{wkey}", "warning": w}
                            )
                elif isinstance(wval, str) and wval.strip():
                    raw_warning_count += 1
                    promoted_warnings.append(
                        {"symbol": sym, "source_path": f"{section_name}.{wkey}", "warning": wval.strip()}
                    )

    today_ist = datetime.now(IST).date()
    pending_by_date: Counter[str] = Counter()
    stale_items: list[dict[str, Any]] = []
    upcoming_count = 0

    for p in pending_list:
        if not isinstance(p, dict):
            continue
        eid = str(p.get("event_id") or "")
        pt = str(p.get("public_time") or "")
        m1 = re.search(r"(\d{4})(\d{2})(\d{2})", eid)
        m2 = re.search(r"(\d{4}-\d{2}-\d{2})", pt)
        if m2:
            pending_by_date[m2.group(1)] += 1
        elif m1:
            pending_by_date[f"{m1.group(1)}-{m1.group(2)}-{m1.group(3)}"] += 1
        else:
            pending_by_date["unknown_date"] += 1

        cp_date = parse_checkpoint_date(p.get("next_checkpoint"))
        if cp_date is not None and cp_date < today_ist:
            stale_items.append(
                {
                    "event_id": p.get("event_id"),
                    "issuer": p.get("issuer") or p.get("symbol"),
                    "next_checkpoint": p.get("next_checkpoint"),
                    "checkpoint_date_parsed": cp_date.isoformat(),
                    "days_overdue": (today_ist - cp_date).days,
                }
            )
        else:
            upcoming_count += 1

    # Reconcile list-derived vs parent-summarized buckets so pending work never silently resets to 0
    if sum(parent_buckets.values()) >= sum(pending_by_date.values()) and parent_buckets:
        final_buckets = dict(sorted(parent_buckets.items(), reverse=True))
    else:
        final_buckets = dict(sorted(pending_by_date.items(), reverse=True))

    final_pending_total = max(len(pending_list), sum(final_buckets.values()), parent_reported_total)
    if parent_reported_stale is not None:
        final_stale_count = parent_reported_stale
    elif stale_items:
        final_stale_count = len(stale_items)
    else:
        final_stale_count = 0
        for dt_str, cnt in final_buckets.items():
            parsed_bdt = parse_checkpoint_date(dt_str)
            if parsed_bdt is not None and parsed_bdt < today_ist:
                final_stale_count += int(cnt)

    def extract_syms(items: Any) -> list[str]:
        if not isinstance(items, list):
            return []
        return [
            str(x.get("symbol") or x.get("ticker") or "").upper()
            for x in items
            if isinstance(x, dict) and (x.get("symbol") or x.get("ticker"))
        ]

    return {
        "loaded": True,
        "last_run_file": latest["name"],
        "last_run_file_id": latest["id"],
        "last_run_modified_time": latest.get("modifiedTime"),
        "last_run_mode": raw.get("mode"),
        "last_run_target_session": raw.get("target_session"),
        "headline_symbols": extract_syms(headlines),
        "flagged_symbols": extract_syms(flagged),
        "open_warnings_count": len(promoted_warnings),
        "open_warnings": promoted_warnings[:50],
        "warnings_audit": {
            "looked_at_paths": [
                "top_level.open_warnings",
                "headlines[*].open_warnings|warnings",
                "flagged_cards[*].open_warnings|warnings",
                "developing[*].open_warnings|warnings",
            ],
            "raw_warning_entries_found": raw_warning_count,
            "warnings_promoted_to_carry_forward": len(promoted_warnings),
            "mismatch_flag": raw_warning_count != len(promoted_warnings),
        },
        "pending_total_count": final_pending_total,
        "stale_pending_count": final_stale_count,
        "upcoming_or_unparsed_pending_count": max(0, final_pending_total - final_stale_count),
        "pending_by_session_date": final_buckets,
        "pending_reconciliation": {
            "pending_list_source_path": pending_source_path,
            "pending_list_len": len(pending_list),
            "bucket_source_path": bucket_source_path,
            "bucket_sum": sum(final_buckets.values()),
            "parent_reported_total": parent_reported_total,
            "parent_reported_stale": parent_reported_stale,
            "opening_balance_preserved": final_pending_total,
        },
        "stale_pending_sample": stale_items[:15],
    }


def build_route_coverage(
    nse_df: pd.DataFrame, bse_df: pd.DataFrame, idx_df: pd.DataFrame, ref_data: dict[str, Any]
) -> dict[str, Any]:
    latest_dt = str(nse_df["trading_date"].max()) if not nse_df.empty else "N/A"
    md_ok = (not nse_df.empty) and (not bse_df.empty)
    has_sector_map = not ref_data["sector_map_df"].empty

    return {
        "market_data": {
            "price_movers": {
                "status": "Done" if md_ok else "Unavailable",
                "source": "NSE sec_bhavdata_full + BSE BhavCopy",
                "window": f"last 30 valid sessions through {latest_dt}",
                "scope": "all NSE series + BSE tagged; ordinary EQ/BE in baselines",
            },
            "unusual_volume": {
                "status": "Done" if (not nse_df.empty and nse_df["rvol20"].notna().any()) else "Partial",
                "source": "NSE sec_bhavdata_full",
                "window": "20 prior normal comparable sessions excluding signal day",
                "scope": "RVOL20; <20 sessions left null with rvol20_na_reason",
            },
            "delivery_behaviour": {
                "status": "Done" if (not nse_df.empty and nse_df["deliv_pct"].notna().any()) else "Partial",
                "source": "NSE sec_bhavdata_full delivery columns",
                "window": "last 30 valid sessions (20 prior normal sessions for deliv_ratio20)",
                "scope": "NSE series with delivery; BE series null with deliv_pct_na_reason",
            },
            "price_structure": {
                "status": "Done" if md_ok else "Unavailable",
                "source": "NSE + BSE bhavcopies",
                "window": "20/50/252 sessions (60-session archive: 52w marked null with history count)",
                "scope": "breakouts, breakdowns, MAs, close location, giveback per Reference A",
            },
        },
        "company_evidence": {
            "company_events": {
                "status": "Unavailable",
                "source": "not executed in Python prep script",
                "window": "N/A",
                "scope": "ChatGPT agent must execute",
            },
            "ownership_bulk_block": {
                "status": "Unavailable",
                "source": "not executed in Python prep script",
                "window": "N/A",
                "scope": "ChatGPT agent must execute",
            },
            "broker_research": {
                "status": "Unavailable",
                "source": "not executed in Python prep script",
                "window": "N/A",
                "scope": "ChatGPT agent must execute",
            },
        },
        "sector_structural": {
            "sector_global_cues": {
                "status": "Partial" if not idx_df.empty else "Unavailable",
                "source": (
                    "NSE symbol_sector_map.csv + ind_close_all"
                    if has_sector_map
                    else "NSE ind_close_all (Nifty 50/500 only; sector map pending)"
                ),
                "window": f"last 30 sessions through {latest_dt}",
                "scope": (
                    "sector excess Done for mapped NSE sectoral index constituents; unmapped smallcaps, global cues & peers Pending (agent)"
                    if has_sector_map
                    else "broad Nifty 50/500 excess Done; sector map, peers & global cues Pending"
                ),
            },
            "structural_events": {
                "status": "Unavailable",
                "source": "not executed in Python prep script",
                "window": "N/A",
                "scope": "ChatGPT agent must execute",
            },
        },
        "summary": {
            "routes_total": 9,
            "routes_done": 4 if md_ok else 0,
            "routes_partial": 1 if not idx_df.empty else 0,
            "routes_unavailable": 4 if (md_ok and not idx_df.empty) else 9,
            "complete": False,
            "reason": "Market-data foundation only; company_evidence, global cues, peers, and structural_events require agent execution.",
        },
    }


def collect_target_symbols(digest: dict[str, Any]) -> set[str]:
    target_symbols: set[str] = set()
    for key in (
        "baseline_top5_rvol20_positive",
        "baseline_top5_rvol20_negative",
        "top20_gainers_ordinary_eq_be",
        "top20_losers_ordinary_eq_be",
    ):
        for row in digest.get(key, []) or []:
            sym = str(row.get("symbol", "")).strip().upper()
            if sym:
                target_symbols.add(sym)

    cf = digest.get("carry_forward", {}) or {}
    for sym in (cf.get("headline_symbols", []) or []) + (cf.get("flagged_symbols", []) or []):
        if sym:
            target_symbols.add(str(sym).strip().upper())

    return target_symbols


def build_peer_context(
    nse_df: pd.DataFrame,
    target_symbols: set[str],
    latest_dt: str,
) -> dict[str, Any]:
    """Attach latest-date 1/3/5/20-session peer returns from ref_a_nse_30d_metrics (zero stale rows)."""
    if nse_df.empty or not target_symbols:
        return {"status": "skipped", "trading_date": latest_dt, "peers_by_symbol": {}}

    day = nse_df[
        (nse_df["trading_date"] == latest_dt)
        & (nse_df["data_quality_ok"])
        & (nse_df["is_eq_be"])
        & (~nse_df["ca_anomaly_flag"])
        & (~nse_df["is_etf_or_non_ordinary"])
    ].copy()

    peer_cols = [
        "symbol", "series", "close", "ret_1d_pct", "ret_3d_pct", "ret_5d_pct",
        "ret_20d_pct", "rvol20", "reported_turnover",
    ]
    peer_cols = [c for c in peer_cols if c in day.columns]

    peers_by_symbol: dict[str, Any] = {}
    for sym in sorted(target_symbols):
        sym_rows = day[day["symbol"].str.upper() == sym]
        if sym_rows.empty:
            peers_by_symbol[sym] = {
                "trading_date": latest_dt,
                "sector_index_name": None,
                "peer_status": "symbol_not_in_latest_nse_ordinary_eq_be",
                "peers": [],
            }
            continue

        row = sym_rows.iloc[0]
        sec = row.get("sector_index_name")
        if pd.notna(sec) and str(sec).strip():
            sec_str = str(sec).strip()
            same_sec = day[
                (day["sector_index_name"] == sec_str) & (day["symbol"].str.upper() != sym)
            ].sort_values("reported_turnover", ascending=False).head(5)
            peers_by_symbol[sym] = {
                "trading_date": latest_dt,
                "sector_index_name": sec_str,
                "symbol_returns": {
                    "ret_1d_pct": row.get("ret_1d_pct"),
                    "ret_3d_pct": row.get("ret_3d_pct"),
                    "ret_5d_pct": row.get("ret_5d_pct"),
                    "ret_20d_pct": row.get("ret_20d_pct"),
                },
                "peer_status": "same_sector_peers_loaded",
                "peers": same_sec[peer_cols].to_dict(orient="records"),
            }
        else:
            peers_by_symbol[sym] = {
                "trading_date": latest_dt,
                "sector_index_name": None,
                "symbol_returns": {
                    "ret_1d_pct": row.get("ret_1d_pct"),
                    "ret_3d_pct": row.get("ret_3d_pct"),
                    "ret_5d_pct": row.get("ret_5d_pct"),
                    "ret_20d_pct": row.get("ret_20d_pct"),
                },
                "peer_status": "unmapped_in_symbol_sector_map_check_ref_a_nse_30d_metrics_csv_for_named_comparators",
                "peers": [],
            }

    return sanitize_json(
        {
            "status": "loaded",
            "trading_date": latest_dt,
            "symbols_evaluated": len(peers_by_symbol),
            "peers_by_symbol": peers_by_symbol,
        }
    )


def build_incoming_evidence(
    token: str,
    incoming_files: list[dict[str, Any]],
    digest: dict[str, Any],
    ref_data: dict[str, Any],
) -> dict[str, Any]:
    """Pre-filter Market_Data/Incoming/ feeds for shortlisted + carried-forward symbols with ZERO truncation."""
    target_symbols = collect_target_symbols(digest)
    if not target_symbols:
        return {"status": "skipped", "reason": "No target symbols found in digest"}

    sorted_files = sorted(
        incoming_files,
        key=lambda f: f.get("modifiedTime", ""),
        reverse=True,
    )

    def latest_match(prefix: str, ext: str) -> dict[str, Any] | None:
        for f in sorted_files:
            name = f.get("name", "")
            if name.lower().startswith(prefix.lower()) and name.lower().endswith(ext.lower()):
                return f
        return None

    def filter_csv_no_truncation(file_meta: dict[str, Any] | None) -> dict[str, Any]:
        if not file_meta:
            return {"file": None, "match_count": 0, "returned_count": 0, "truncated": False, "matches": []}
        try:
            raw_bytes = download_bytes(token, file_meta["id"])
            df = pd.read_csv(io.BytesIO(raw_bytes))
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
                    "returned_count": 0,
                    "truncated": False,
                    "matches": [],
                    "note": "symbol column not found",
                }
            mask = df[sym_col].astype(str).str.strip().str.upper().isin(target_symbols)
            filtered = df.loc[mask].copy()
            sub = filtered.astype(object).where(pd.notna(filtered), "")
            return {
                "file": file_meta["name"],
                "modified_time": file_meta.get("modifiedTime"),
                "match_count": int(mask.sum()),
                "returned_count": int(len(sub)),
                "truncated": False,
                "matches": sub.to_dict(orient="records"),
            }
        except Exception as exc:
            return {
                "file": file_meta["name"],
                "modified_time": file_meta.get("modifiedTime"),
                "error": str(exc),
                "match_count": 0,
                "returned_count": 0,
                "truncated": False,
                "matches": [],
            }

    return sanitize_json(
        {
            "status": "loaded",
            "symbols_checked_count": len(target_symbols),
            "restriction_files_checked": {
                "sec_list": ref_data["sources"].get("sec_list"),
                "sec_list_modified_time": ref_data.get("source_modified_times", {}).get("sec_list"),
                "gsm_list": ref_data["sources"].get("gsm_list"),
                "gsm_list_modified_time": ref_data.get("source_modified_times", {}).get("gsm_list"),
                "st_asm_list": ref_data["sources"].get("st_asm_list"),
                "st_asm_list_modified_time": ref_data.get("source_modified_times", {}).get("st_asm_list"),
                "eq_band_changes": ref_data["sources"].get("eq_band_changes"),
                "eq_band_changes_modified_time": ref_data.get("source_modified_times", {}).get("eq_band_changes"),
            },
            "bulk_deals": filter_csv_no_truncation(latest_match("bulk_deals_", ".csv")),
            "block_deals": filter_csv_no_truncation(latest_match("block_deals_", ".csv")),
            "ca_feed": filter_csv_no_truncation(latest_match("ca_feed_", ".csv")),
            "eq_band_changes": filter_csv_no_truncation(latest_match("eq_band_changes_", ".csv")),
            "announcements": filter_csv_no_truncation(latest_match("announcements_", ".csv")),
        }
    )


def verify_drive_readback(
    token: str, file_id: str, local_digest: dict[str, Any]
) -> dict[str, Any]:
    remote = json.loads(download_bytes(token, file_id).decode("utf-8"))
    checks = {
        "run_id_match": remote.get("run_metadata", {}).get("run_id")
        == local_digest.get("run_metadata", {}).get("run_id"),
        "latest_date_match": remote.get("latest_trading_date")
        == local_digest.get("latest_trading_date"),
        "route_complete_flag_match": remote.get("route_coverage", {}).get("summary", {}).get("complete")
        == local_digest.get("route_coverage", {}).get("summary", {}).get("complete"),
        "warnings_audit_clean": not remote.get("carry_forward", {})
        .get("warnings_audit", {})
        .get("mismatch_flag", False),
        "top20_gainers_set_match": {
            (r["symbol"], r["series"]) for r in remote.get("top20_gainers_ordinary_eq_be", [])
        }
        == {
            (r["symbol"], r["series"]) for r in local_digest.get("top20_gainers_ordinary_eq_be", [])
        },
        "baseline_pos_set_match": {
            (r["symbol"], r["series"]) for r in remote.get("baseline_top5_rvol20_positive", [])
        }
        == {
            (r["symbol"], r["series"]) for r in local_digest.get("baseline_top5_rvol20_positive", [])
        },
    }
    if not all(checks.values()):
        raise RuntimeError(f"Drive readback verification FAILED: {checks}")
    return {
        "status": "Verified",
        "file_id": file_id,
        "verified_at_ist": datetime.now(IST).isoformat(),
        "checks": checks,
    }


def build_latest_session_digest(
    nse_df: pd.DataFrame,
    bse_df: pd.DataFrame,
    idx_df: pd.DataFrame,
    ref_data: dict[str, Any],
    carry_forward: dict[str, Any],
    integrity_log: dict[str, list[dict[str, Any]]],
    ca_applied: int,
) -> dict[str, Any]:
    if nse_df.empty:
        return {}

    now_ist = datetime.now(IST)
    latest_dt = str(nse_df["trading_date"].max())
    run_id = f"TITAN_V3.0_{latest_dt}_MARKET_PREP_{now_ist.strftime('%H%M%S')}"

    day = nse_df[(nse_df["trading_date"] == latest_dt) & (nse_df["data_quality_ok"])].copy()
    eq_ord = day[day["is_eq_be"] & (~day["ca_anomaly_flag"]) & (~day["is_etf_or_non_ordinary"])].copy()

    matched_sector_cnt = int(eq_ord["sector_index_name"].notna().sum()) if "sector_index_name" in eq_ord.columns else 0
    sector_map_coverage = {
        "file": ref_data["sources"]["symbol_sector_map"],
        "symbols_loaded": int(len(ref_data["sector_map_df"])),
        "nse_ordinary_symbols_in_scope": int(len(eq_ord)),
        "symbols_matched": matched_sector_cnt,
        "coverage_pct": round(100.0 * matched_sector_cnt / max(len(eq_ord), 1), 2),
        "unmatched_reason": "symbol outside NSE sectoral indices (mostly mid/small/micro-caps)",
    }

    cols = [
        "symbol", "series", "available_history_sessions", "close",
        "ret_1d_pct", "ret_2d_pct", "ret_2d_na_reason",
        "ret_3d_pct", "ret_3d_na_reason",
        "ret_5d_pct", "ret_5d_na_reason",
        "ret_20d_pct", "ret_20d_na_reason",
        "excess_nifty50_1d_pct", "excess_nifty500_1d_pct",
        "sector_index_name", "excess_sector_1d_pct", "sector_na_reason",
        "gap_pct", "open_to_close_pct", "close_location", "close_location_na_reason",
        "volume", "rvol20", "rvol20_na_reason",
        "deliv_pct", "deliv_pct_na_reason", "reported_turnover",
        "ma20", "ma20_na_reason", "ma50", "ma50_na_reason",
        "is_breakout_20d", "is_breakout_50d", "is_breakout_52w", "breakout_52w_na_reason",
        "is_breakdown_20d", "is_breakdown_50d", "is_breakdown_52w", "breakdown_52w_na_reason",
        "ca_adjusted", "ca_status", "ca_note",
    ]
    cols = [c for c in cols if c in eq_ord.columns]

    def to_enriched(df_slice: pd.DataFrame) -> list[dict[str, Any]]:
        return [enrich_access_record(r, ref_data) for r in df_slice[cols].to_dict("records")]

    top20_gainers = to_enriched(eq_ord.sort_values("ret_1d_pct", ascending=False).head(20))
    top20_losers = to_enriched(eq_ord.sort_values("ret_1d_pct", ascending=True).head(20))

    pos_base = to_enriched(
        eq_ord[(eq_ord["ret_1d_pct"] > 0) & eq_ord["rvol20"].notna()]
        .sort_values(["rvol20", "reported_turnover", "symbol"], ascending=[False, False, True])
        .head(5)
    )
    neg_base = to_enriched(
        eq_ord[(eq_ord["ret_1d_pct"] < 0) & eq_ord["rvol20"].notna()]
        .sort_values(["rvol20", "reported_turnover", "symbol"], ascending=[False, False, True])
        .head(5)
    )

    ca_anomalies = []
    for _, r in day[day["ca_anomaly_flag"]].iterrows():
        ca_anomalies.append(
            {
                "symbol": r["symbol"],
                "series": r["series"],
                "prev_close": r["prev_close"],
                "close": r["close"],
                "ret_1d_pct": r["ret_1d_pct"],
                "ca_status": "quarantined_unadjusted",
                "ca_source": "no CA feed match found; 35% backstop triggered",
            }
        )

    bse_latest_summary: dict[str, Any] = {}
    if not bse_df.empty:
        bse_day = bse_df[
            (bse_df["trading_date"] == latest_dt)
            & (bse_df["data_quality_ok"])
            & (~bse_df["ca_anomaly_flag"])
        ]
        bse_latest_summary = {
            "latest_bse_date": str(bse_df["trading_date"].max()),
            "valid_non_ca_rows": int(len(bse_day)),
            "rvol20_populated_rows": int(bse_day["rvol20"].notna().sum()),
            "ma50_populated_rows": int(bse_day["ma50"].notna().sum()),
        }

    broad_and_sectoral_indices: list[dict[str, Any]] = []
    if not idx_df.empty:
        idx_day = idx_df[idx_df["trading_date"] == latest_dt].dropna(subset=["ret_1d_pct"])
        priority_lower = {name.lower(): i for i, name in enumerate(PRIORITY_INDICES)}
        idx_day = idx_day.copy()
        idx_day["_prio"] = idx_day["index_name"].str.lower().map(priority_lower)
        pri_df = idx_day[idx_day["_prio"].notna()].sort_values("_prio")
        broad_and_sectoral_indices = pri_df[
            ["index_name", "close", "ret_1d_pct", "ret_2d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct"]
        ].to_dict("records")

    return sanitize_json(
        {
            "run_metadata": {
                "run_id": run_id,
                "sop_version": "V3.0 Rev 1",
                "mode": "MARKET_DATA_PREP",
                "latest_completed_session": latest_dt,
                "target_session": ref_data["band_change_effective_date"] or "NEXT_ELIGIBLE_SESSION",
                "cutoff_time_ist": now_ist.isoformat(),
                "generated_at_ist": now_ist.isoformat(),
                "source_coverage": ref_data["sources"],
                "counts": {
                    "nse_valid_all_series": int(len(day)),
                    "nse_ordinary_eq_be_screened": int(len(eq_ord)),
                    "etf_or_non_ordinary_excluded": int((day["is_eq_be"] & day["is_etf_or_non_ordinary"]).sum()),
                    "rights_entitlements_excluded": int((day["is_eq_be"] & day["is_rights_entitlement"]).sum()),
                    "ca_quarantined_unadjusted": int(len(ca_anomalies)),
                },
            },
            "declared_universe": {
                "reference_exchange": "NSE",
                "series_in_scope_for_baselines": ["EQ", "BE"],
                "all_nse_and_bse_series_preserved_in_csv": True,
                "sme_in_top20_baselines": False,
                "bse_in_top20_baselines": False,
                "etf_exclusion_method": (
                    "official_etf_list + tightened_name_regex + symbol_regex + rights_entitlement_filter(-RE/-RT/ISIN-20)"
                    if ref_data["sources"]["official_etf_list"]
                    else "tightened_name_regex + symbol_regex + rights_entitlement_filter(-RE/-RT/ISIN-20) (official ETF list not yet in Incoming)"
                ),
                "special_sessions_source": "hardcoded_until_calendar_feed",
                "special_sessions_excluded": sorted(SPECIAL_SESSIONS),
                "ca_guardrail": "abs(ret_1d) >= 35% quarantined_unadjusted when no CA feed match exists",
            },
            "sector_map_coverage": sector_map_coverage,
            "route_coverage": build_route_coverage(nse_df, bse_df, idx_df, ref_data),
            "ca_feed_status": {
                "loaded": bool(ref_data["sources"]["ca_feed"]),
                "file": ref_data["sources"]["ca_feed"],
                "events_loaded": len(ref_data["ca_events"]),
                "events_applied_to_nse": ca_applied,
                "quarantined_unadjusted_latest_day": len(ca_anomalies),
            },
            "data_integrity": {
                "authoritative_date_rule": "strict ISO YYYY-MM-DD first, then DD-Mon-YYYY; future dates rejected; md5Checksum/size verified",
                "duplicate_files_skipped": integrity_log["duplicate_files_skipped"],
                "date_republished": integrity_log["date_republished"],
                "future_dates_rejected": integrity_log["future_dates_rejected"],
                "band_change_effective_for_session": ref_data["band_change_effective_date"],
            },
            "carry_forward": carry_forward,
            "latest_trading_date": latest_dt,
            "valid_all_series_rows": int(len(day)),
            "valid_ordinary_eq_be_non_ca_rows": int(len(eq_ord)),
            "rvol20_populated_ordinary_rows": int(eq_ord["rvol20"].notna().sum()),
            "ma50_populated_ordinary_rows": int(eq_ord["ma50"].notna().sum()),
            "abs_ret_ge_5pct_count": int((eq_ord["ret_1d_pct"].abs() >= 5.0).sum()),
            "rvol20_ge_3_count": int((eq_ord["rvol20"] >= 3.0).sum()),
            "bse_latest_summary": bse_latest_summary,
            "ca_anomalies_quarantined": ca_anomalies,
            "baseline_top5_rvol20_positive": pos_base,
            "baseline_top5_rvol20_negative": neg_base,
            "top20_gainers_ordinary_eq_be": top20_gainers,
            "top20_losers_ordinary_eq_be": top20_losers,
            "broad_and_sectoral_indices_latest": broad_and_sectoral_indices,
        }
    )


def main() -> None:
    token = get_drive_token()
    incoming_id = os.environ["GDRIVE_INCOMING_FOLDER_ID"]
    market_data_id = get_parent_folder_id(token, incoming_id)
    root_id = get_parent_folder_id(token, market_data_id)
    historical_id = find_folder(token, market_data_id, "Historical")
    if not historical_id:
        raise RuntimeError("Market_Data/Historical folder not found.")

    processed_folder_id = find_or_create_folder(token, market_data_id, "Processed")
    logs_folder_id = find_or_create_folder(token, root_id, "Logs")

    hist_files = list_folder_files(token, historical_id)
    incoming_files = list_folder_files(token, incoming_id)
    eod_files = hist_files + incoming_files
    today_iso = datetime.now(IST).date().isoformat()

    integrity_log: dict[str, list[dict[str, Any]]] = {
        "duplicate_files_skipped": [],
        "date_republished": [],
        "future_dates_rejected": [],
    }
    ref_data = load_incoming_reference_data(token, incoming_files)
    idx_df = compute_nse_indices_30d(token, eod_files)

    bse_df_raw = compute_bse_30d(token, eod_files, ref_data, integrity_log, today_iso)
    if not bse_df_raw.empty and "isin" in bse_df_raw.columns:
        valid_bse_isin = (
            bse_df_raw[bse_df_raw["isin"].astype(str).str.startswith("IN")]
            .drop_duplicates(subset=["symbol"], keep="last")
        )
        ref_data["bse_isin_map"] = dict(
            zip(valid_bse_isin["symbol"].str.upper(), valid_bse_isin["isin"])
        )

    nse_raw, ca_applied = compute_nse_all_series_30d(token, eod_files, ref_data, integrity_log, today_iso)
    nse_df = attach_benchmark_and_sector_excess(nse_raw, idx_df, ref_data["sector_map_df"])
    bse_df = attach_benchmark_and_sector_excess(bse_df_raw, idx_df, ref_data["sector_map_df"])

    carry_forward = load_research_ledger_continuity(token)
    digest = build_latest_session_digest(
        nse_df, bse_df, idx_df, ref_data, carry_forward, integrity_log, ca_applied
    )

    target_symbols = collect_target_symbols(digest)
    latest_dt = str(digest.get("latest_trading_date") or "")
    try:
        digest["peer_context"] = build_peer_context(nse_df, target_symbols, latest_dt)
    except Exception as e:
        digest["peer_context"] = {"status": "error", "error": str(e)}

    try:
        digest["incoming_evidence"] = build_incoming_evidence(token, incoming_files, digest, ref_data)
    except Exception as e:
        digest["incoming_evidence"] = {"status": "error", "error": str(e)}

    for fname, df in [
        ("ref_a_nse_30d_metrics.csv", nse_df),
        ("ref_a_bse_30d_metrics.csv", bse_df),
        ("ref_a_nse_indices_30d.csv", idx_df),
    ]:
        raw_csv = df.to_csv(index=False).encode("utf-8")
        (OUT_DIR / fname).write_bytes(raw_csv)
        upload_or_update_file(token, processed_folder_id, fname, raw_csv, "text/csv")

    digest_bytes = json.dumps(digest, indent=2, default=str).encode("utf-8")
    (OUT_DIR / "sop_v3_latest_session_digest.json").write_bytes(digest_bytes)
    digest_file_id = upload_or_update_file(
        token, processed_folder_id, "sop_v3_latest_session_digest.json", digest_bytes, "application/json"
    )

    readback = verify_drive_readback(token, digest_file_id, digest)

    summary = sanitize_json(
        {
            "generated_at_ist": datetime.now(IST).isoformat(),
            "sop_version": "TITAN_V3.0_Rev1_Production",
            "output_drive_folder": "Market_Data/Processed",
            "logs_drive_folder": "Logs",
            "readback_verification": readback,
            "duplicate_files_skipped": integrity_log["duplicate_files_skipped"],
            "date_republished": integrity_log["date_republished"],
            "future_dates_rejected": integrity_log["future_dates_rejected"],
            "sector_map_coverage": digest.get("sector_map_coverage", {}),
            "route_coverage_summary": digest.get("route_coverage", {}).get("summary", {}),
            "ca_feed_status": digest.get("ca_feed_status", {}),
            "incoming_evidence_status": digest.get("incoming_evidence", {}).get("status"),
            "peer_context_status": digest.get("peer_context", {}).get("status"),
            "carry_forward_warnings_audit": carry_forward.get("warnings_audit", {}),
            "carry_forward_pending_total_count": carry_forward.get("pending_total_count", 0),
            "carry_forward_stale_pending_count": carry_forward.get("stale_pending_count", 0),
            "carry_forward_pending_by_session_date": carry_forward.get("pending_by_session_date", {}),
            "carry_forward_pending_reconciliation": carry_forward.get("pending_reconciliation", {}),
            "nse_all_series_30d": {
                "rows": int(len(nse_df)),
                "unique_dates": int(nse_df["trading_date"].nunique()) if not nse_df.empty else 0,
                "max_date": str(nse_df["trading_date"].max()) if not nse_df.empty else None,
                "unique_symbols": int(nse_df["symbol"].nunique()) if not nse_df.empty else 0,
                "data_quality_failed_rows": int((~nse_df["data_quality_ok"]).sum()) if not nse_df.empty else 0,
                "ca_anomaly_rows": int(nse_df["ca_anomaly_flag"].sum()) if not nse_df.empty else 0,
            },
            "bse_30d": {
                "rows": int(len(bse_df)),
                "unique_dates": int(bse_df["trading_date"].nunique()) if not bse_df.empty else 0,
                "max_date": str(bse_df["trading_date"].max()) if not bse_df.empty else None,
                "unique_symbols": int(bse_df["symbol"].nunique()) if not bse_df.empty else 0,
                "data_quality_failed_rows": int((~bse_df["data_quality_ok"]).sum()) if not bse_df.empty else 0,
                "ca_anomaly_rows": int(bse_df["ca_anomaly_flag"].sum()) if not bse_df.empty else 0,
            },
            "nse_indices_30d": {
                "rows": int(len(idx_df)),
                "unique_dates": int(idx_df["trading_date"].nunique()) if not idx_df.empty else 0,
                "unique_indices": int(idx_df["index_name"].nunique()) if not idx_df.empty else 0,
            },
        }
    )
    summary_bytes = json.dumps(summary, indent=2).encode("utf-8")
    (OUT_DIR / "sop_audit_30d_summary.json").write_bytes(summary_bytes)
    upload_or_update_file(
        token, logs_folder_id, "sop_audit_30d_summary.json", summary_bytes, "application/json"
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

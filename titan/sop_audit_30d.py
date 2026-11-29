"""TITAN MOMENTUM SOP V3.0 (Rev 1) — Reference A Math Engine & Access-Flagged Digest (Step 1).
- Ingests ALL NSE Bhavcopy series (tagged, never dropped), BSE Bhavcopies, and NSE Index closes.
- Tags ETFs/REITs/InvITs via Incoming sec_list_*.csv so Top-20 & Top-5 RVOL20 baselines stay pure ordinary equities.
- Joins latest Incoming price bands, GSM, Short-Term ASM, and band changes as SOP V3 Section 3 access labels.
- Writes ONLY to Market_Data/Audit_30D_Test on Drive and local audit_30d_output/."""
from __future__ import annotations

import io
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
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
    r"\b(ETF|BEES|IETF|LIQUID|GOLD|SILVER|NIFTY|SENSEX|BHARAT\s*BOND|REIT|INVIT|INDEX\s*FUND|EXCHANGE\s*TRADED)\b",
    re.IGNORECASE,
)
ETF_SYM_RE = re.compile(
    r"(BEES|IETF|ETF|LIQUID|GOLD|SILVER|NIFTY|SENSEX|LOWVOL|LARGEMID|MAKEINDIA|ELMDIV|MID150|SMALL250|ALPHA50|MOM100|GILT)$",
    re.IGNORECASE,
)


def sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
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
        raise RuntimeError("Could not resolve parent Market_Data folder.")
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
    matched: list[tuple[str, dict[str, Any]]] = []
    for f in incoming_files:
        m = re.search(pattern, f["name"], re.IGNORECASE)
        if m:
            dt_key = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
            matched.append((dt_key, f))
    if not matched:
        return None
    matched.sort(key=lambda x: x[0])
    return matched[-1][1]


def load_incoming_access_metadata(
    token: str, incoming_files: list[dict[str, Any]]
) -> dict[str, Any]:
    """Load latest sec_list, GSM, Short-Term ASM, and eq_band_changes from Incoming."""
    sec_file = pick_latest_incoming(incoming_files, r"^sec_list_(\d{2})(\d{2})(\d{4})\.csv$")
    gsm_file = pick_latest_incoming(incoming_files, r"List_of_GSM_Securities_(\d{2})(\d{2})(\d{4})_records\.csv$")
    asm_file = pick_latest_incoming(incoming_files, r"List_of_Short_Term_ASM_Securities_(\d{2})(\d{2})(\d{4})_records\.csv$")
    band_file = pick_latest_incoming(incoming_files, r"^eq_band_changes_(\d{2})(\d{2})(\d{4})\.csv$")

    sec_info: dict[str, dict[str, Any]] = {}
    if sec_file:
        df = normalize_cols(pd.read_csv(io.BytesIO(download_bytes(token, sec_file["id"]))))
        sym_col = pick_col(df, ["SYMBOL"])
        name_col = pick_col(df, ["SECURITY_NAME", "NAME_OF_COMPANY", "SECURITY"])
        band_col = pick_col(df, ["BAND", "PRICE_BAND"])
        if sym_col:
            for _, row in df.iterrows():
                sym = str(row[sym_col]).strip().upper()
                sec_name = str(row[name_col]).strip() if name_col and pd.notna(row[name_col]) else ""
                band_val = str(row[band_col]).strip() if band_col and pd.notna(row[band_col]) else ""
                sec_info[sym] = {
                    "security_name": sec_name,
                    "price_band": band_val,
                    "is_etf_name": bool(ETF_NAME_RE.search(sec_name)),
                }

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

    return {
        "sources": {
            "sec_list": sec_file["name"] if sec_file else None,
            "gsm_list": gsm_file["name"] if gsm_file else None,
            "st_asm_list": asm_file["name"] if asm_file else None,
            "eq_band_changes": band_file["name"] if band_file else None,
        },
        "sec_info": sec_info,
        "gsm_symbols": load_symbol_set(gsm_file),
        "st_asm_symbols": load_symbol_set(asm_file),
        "band_changed_symbols": load_symbol_set(band_file),
    }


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
    df["ca_anomaly_flag"] = df["ret_1d_pct"].abs() >= CA_ANOMALY_RET_PCT

    hl_range = df["high"] - df["low"]
    df["close_location"] = np.where(hl_range > 0, (df["close"] - df["low"]) / hl_range, np.nan)
    df["high_to_close_giveback_pct"] = np.where(
        df["high"] > 0, 100.0 * (df["high"] - df["close"]) / df["high"], np.nan
    )
    df["turnover_proxy"] = (df["close"] * df["volume"]).round(2)

    g_all = df.groupby(group_cols, group_keys=False)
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

    merge_cols = [
        "available_history_sessions",
        "vol_ma20_prior", "prior_high_20d", "prior_low_20d", "ma20",
        "prior_high_50d", "prior_low_50d", "ma50",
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

    if has_deliv:
        df["deliv_ratio20"] = np.where(
            df["deliv_qty_ma20_prior"] > 0, df["deliv_qty"] / df["deliv_qty_ma20_prior"], np.nan
        )

    for col in [
        "ret_1d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct",
        "gap_pct", "open_to_close_pct", "close_location", "high_to_close_giveback_pct",
        "vol_ma20_prior", "rvol20", "prior_high_20d", "prior_low_20d", "ma20", "ma20_dist_pct",
        "prior_high_50d", "prior_low_50d", "ma50", "ma50_dist_pct", "deliv_ratio20",
    ]:
        if col in df.columns:
            df[col] = df[col].round(4)

    return df


def attach_benchmark_excess(eq_df: pd.DataFrame, idx_df: pd.DataFrame) -> pd.DataFrame:
    if eq_df.empty or idx_df.empty:
        return eq_df

    out = eq_df.copy()
    for idx_name, prefix in [("Nifty 50", "nifty50"), ("Nifty 500", "nifty500")]:
        sub = idx_df[idx_df["index_name"] == idx_name][
            ["trading_date", "ret_1d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct"]
        ].rename(
            columns={
                "ret_1d_pct": f"_{prefix}_1d",
                "ret_3d_pct": f"_{prefix}_3d",
                "ret_5d_pct": f"_{prefix}_5d",
                "ret_20d_pct": f"_{prefix}_20d",
            }
        )
        out = out.merge(sub, on="trading_date", how="left")
        for h in ["1d", "3d", "5d", "20d"]:
            out[f"excess_{prefix}_{h}_pct"] = (out[f"ret_{h}_pct"] - out[f"_{prefix}_{h}"]).round(4)
        out = out.drop(columns=[f"_{prefix}_1d", f"_{prefix}_3d", f"_{prefix}_5d", f"_{prefix}_20d"])
    return out


def compute_nse_all_series_30d(
    token: str, hist_files: list[dict[str, Any]], access_meta: dict[str, Any]
) -> pd.DataFrame:
    by_date = {
        key[1]: f
        for f in hist_files
        if (key := parse_eod_key(f["name"])) and key[0] == "nse_bhavcopy"
    }
    sorted_dates = sorted(by_date.keys())
    selected_dates = sorted_dates[-70:]
    frames: list[pd.DataFrame] = []

    for dt in selected_dates:
        raw = download_bytes(token, by_date[dt]["id"])
        df = normalize_cols(pd.read_csv(io.BytesIO(raw)))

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
                "trading_date": dt,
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
        return pd.DataFrame()

    all_df = apply_reference_a_equity_math(pd.concat(frames, ignore_index=True), ["symbol", "series"])
    last_30_dates = set(sorted_dates[-30:])
    out = all_df[all_df["trading_date"].isin(last_30_dates)].sort_values(
        ["trading_date", "symbol", "series"]
    ).copy()

    sec_info = access_meta["sec_info"]
    out["is_etf_or_non_ordinary"] = out["symbol"].apply(
        lambda s: bool(sec_info.get(s.upper(), {}).get("is_etf_name", False) or ETF_SYM_RE.search(s))
    )
    return out


def compute_bse_30d(token: str, hist_files: list[dict[str, Any]]) -> pd.DataFrame:
    by_date = {
        key[1]: f
        for f in hist_files
        if (key := parse_eod_key(f["name"])) and key[0] == "bse_bhavcopy"
    }
    sorted_dates = sorted(by_date.keys())
    selected_dates = sorted_dates[-70:]
    frames: list[pd.DataFrame] = []

    for dt in selected_dates:
        raw = download_bytes(token, by_date[dt]["id"])
        df = normalize_cols(pd.read_csv(io.BytesIO(raw)))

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
                "trading_date": dt,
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

    all_df = apply_reference_a_equity_math(pd.concat(frames, ignore_index=True), ["symbol", "series"])
    last_30_dates = set(sorted_dates[-30:])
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


def enrich_access_record(rec: dict[str, Any], access_meta: dict[str, Any]) -> dict[str, Any]:
    sym = str(rec.get("symbol", "")).upper()
    series = str(rec.get("series", "")).upper()
    info = access_meta["sec_info"].get(sym, {})
    band = info.get("price_band") or None
    is_gsm = sym in access_meta["gsm_symbols"]
    is_st_asm = sym in access_meta["st_asm_symbols"]
    band_changed = sym in access_meta["band_changed_symbols"]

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
    elif access_meta["sources"]["sec_list"]:
        status = "No known special constraint"
    else:
        status = "Unknown"

    rec["price_band"] = band
    rec["is_gsm"] = is_gsm
    rec["is_st_asm"] = is_st_asm
    rec["band_changed"] = band_changed
    rec["access_status"] = status
    rec["access_notes"] = notes
    return rec


def build_latest_session_digest(
    nse_df: pd.DataFrame, bse_df: pd.DataFrame, idx_df: pd.DataFrame, access_meta: dict[str, Any]
) -> dict[str, Any]:
    if nse_df.empty:
        return {}

    latest_dt = str(nse_df["trading_date"].max())
    day = nse_df[(nse_df["trading_date"] == latest_dt) & (nse_df["data_quality_ok"])].copy()
    eq_ord = day[day["is_eq_be"] & (~day["ca_anomaly_flag"]) & (~day["is_etf_or_non_ordinary"])].copy()

    cols = [
        "symbol", "series", "available_history_sessions", "close",
        "ret_1d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct",
        "excess_nifty50_1d_pct", "excess_nifty500_1d_pct",
        "gap_pct", "open_to_close_pct", "volume", "rvol20", "deliv_pct",
        "reported_turnover", "is_breakout_20d", "is_breakout_50d",
        "is_breakdown_20d", "is_breakdown_50d",
    ]
    cols = [c for c in cols if c in eq_ord.columns]

    def to_enriched(df_slice: pd.DataFrame) -> list[dict[str, Any]]:
        return [enrich_access_record(r, access_meta) for r in df_slice[cols].to_dict("records")]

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
    ca_anomalies = day[day["ca_anomaly_flag"]][
        ["symbol", "series", "prev_close", "close", "ret_1d_pct"]
    ].to_dict("records")

    bse_latest_summary: dict[str, Any] = {}
    if not bse_df.empty:
        bse_day = bse_df[
            (bse_df["trading_date"] == latest_dt)
            & (bse_df["data_quality_ok"])
            & (~bse_df["ca_anomaly_flag"])
        ]
        bse_latest_summary = {
            "valid_non_ca_rows": int(len(bse_day)),
            "rvol20_populated_rows": int(bse_day["rvol20"].notna().sum()),
            "ma50_populated_rows": int(bse_day["ma50"].notna().sum()),
        }

    idx_latest = []
    if not idx_df.empty:
        idx_latest = (
            idx_df[idx_df["trading_date"] == latest_dt][
                ["index_name", "close", "ret_1d_pct", "ret_3d_pct", "ret_5d_pct", "ret_20d_pct"]
            ]
            .dropna(subset=["ret_1d_pct"])
            .to_dict("records")
        )

    return sanitize_json(
        {
            "latest_trading_date": latest_dt,
            "access_metadata_sources": access_meta["sources"],
            "valid_all_series_rows": int(len(day)),
            "etf_or_non_ordinary_excluded_from_baselines": int(
                (day["is_eq_be"] & day["is_etf_or_non_ordinary"]).sum()
            ),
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
            "nse_indices_latest": idx_latest[:40],
        }
    )


def audit_research_ledger(token: str, root_parent_id: str) -> dict[str, Any]:
    q = "name contains 'Research_Ledger' and trashed = false"
    r = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}"},
        params={"q": q, "fields": "files(id,name,mimeType,size,modifiedTime,parents)", "pageSize": 100},
        timeout=30,
    )
    r.raise_for_status()
    matches = r.json().get("files", [])
    ledger_folder = next(
        (m for m in matches if m.get("mimeType") == "application/vnd.google-apps.folder"), None
    )
    ledger_files = list_folder_files(token, ledger_folder["id"]) if ledger_folder else []

    json_reports: list[dict[str, Any]] = []
    for f in ledger_files:
        if f["name"].lower().endswith(".json"):
            size_bytes = int(f.get("size") or 0)
            pending_count = None
            try:
                raw = json.loads(download_bytes(token, f["id"]).decode("utf-8", errors="replace"))
                if isinstance(raw, dict) and isinstance(raw.get("pending"), (list, dict)):
                    pending_count = len(raw["pending"])
            except Exception:
                pass
            json_reports.append(
                {
                    "name": f["name"],
                    "size_kb": round(size_bytes / 1024, 2),
                    "pending_count": pending_count,
                }
            )

    json_reports.sort(key=lambda x: x["size_kb"], reverse=True)
    return {
        "ledger_folder_found": bool(ledger_folder),
        "ledger_total_files": len(ledger_files),
        "json_files_inspected": len(json_reports),
        "largest_json_files": json_reports[:10],
    }


def main() -> None:
    token = get_drive_token()
    incoming_id = os.environ["GDRIVE_INCOMING_FOLDER_ID"]
    market_data_id = get_parent_folder_id(token, incoming_id)
    historical_id = find_folder(token, market_data_id, "Historical")
    if not historical_id:
        raise RuntimeError("Market_Data/Historical folder not found.")

    test_folder_id = find_or_create_folder(token, market_data_id, "Audit_30D_Test")
    hist_files = list_folder_files(token, historical_id)
    incoming_files = list_folder_files(token, incoming_id)

    access_meta = load_incoming_access_metadata(token, incoming_files)
    idx_df = compute_nse_indices_30d(token, hist_files)
    nse_df = attach_benchmark_excess(compute_nse_all_series_30d(token, hist_files, access_meta), idx_df)
    bse_df = attach_benchmark_excess(compute_bse_30d(token, hist_files), idx_df)

    digest = build_latest_session_digest(nse_df, bse_df, idx_df, access_meta)
    ledger_audit = audit_research_ledger(token, market_data_id)

    for fname, df in [
        ("ref_a_nse_30d_metrics.csv", nse_df),
        ("ref_a_bse_30d_metrics.csv", bse_df),
        ("ref_a_nse_indices_30d.csv", idx_df),
    ]:
        raw_csv = df.to_csv(index=False).encode("utf-8")
        (OUT_DIR / fname).write_bytes(raw_csv)
        upload_or_update_file(token, test_folder_id, fname, raw_csv, "text/csv")

    digest_bytes = json.dumps(digest, indent=2, default=str).encode("utf-8")
    (OUT_DIR / "sop_v3_latest_session_digest.json").write_bytes(digest_bytes)
    upload_or_update_file(
        token, test_folder_id, "sop_v3_latest_session_digest.json", digest_bytes, "application/json"
    )

    summary = sanitize_json(
        {
            "generated_at_ist": datetime.now(IST).isoformat(),
            "sop_version": "TITAN_V3.0_Rev1_ReferenceA_60d_Step1",
            "test_drive_folder": "Market_Data/Audit_30D_Test",
            "access_metadata_sources": access_meta["sources"],
            "nse_all_series_30d": {
                "rows": int(len(nse_df)),
                "unique_dates": int(nse_df["trading_date"].nunique()) if not nse_df.empty else 0,
                "unique_symbols": int(nse_df["symbol"].nunique()) if not nse_df.empty else 0,
                "data_quality_failed_rows": int((~nse_df["data_quality_ok"]).sum()) if not nse_df.empty else 0,
                "ca_anomaly_rows": int(nse_df["ca_anomaly_flag"].sum()) if not nse_df.empty else 0,
            },
            "bse_30d": {
                "rows": int(len(bse_df)),
                "unique_dates": int(bse_df["trading_date"].nunique()) if not bse_df.empty else 0,
                "unique_symbols": int(bse_df["symbol"].nunique()) if not bse_df.empty else 0,
                "data_quality_failed_rows": int((~bse_df["data_quality_ok"]).sum()) if not bse_df.empty else 0,
                "ca_anomaly_rows": int(bse_df["ca_anomaly_flag"].sum()) if not bse_df.empty else 0,
            },
            "nse_indices_30d": {
                "rows": int(len(idx_df)),
                "unique_dates": int(idx_df["trading_date"].nunique()) if not idx_df.empty else 0,
                "unique_indices": int(idx_df["index_name"].nunique()) if not idx_df.empty else 0,
            },
            "research_ledger_audit": ledger_audit,
        }
    )
    summary_bytes = json.dumps(summary, indent=2).encode("utf-8")
    (OUT_DIR / "sop_audit_30d_summary.json").write_bytes(summary_bytes)
    upload_or_update_file(
        token, test_folder_id, "sop_audit_30d_summary.json", summary_bytes, "application/json"
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

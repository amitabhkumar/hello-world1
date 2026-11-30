"""TITAN MOMENTUM SOP V3.0 (Rev 1) — Section 4 & 6 Outcome & Recall Reconciliation (Step B, Final).
- Hard guardrail: rejects any EOD row with trading_date > today_ist.
- Discloses Step A archive freshness (step_a_archive_latest_date_nse/bse, pending_due_to_stale_archive).
- Classifies frozen Research_Ledger JSONs into issuance cohorts:
    pre_open_issued | frozen_unissued | late_issued | reconstructed
  Only pre_open_issued qualifies for prospective Top-20 recall (SOP §4 p.5, §6 p.7).
- Validates strict YYYY-MM-DD target_session (flags free-text under data_integrity_issues).
- Reports performance strictly separated by issuance_cohort (pooled deduplicated primary + run-level).
- Deduplicates failure_investigation_templates on (symbol, target_session, direction) with appears_in_runs.
- Normalizes placement (Headline/Flagged) and cohort_mode (EVENING/MORNING/OTHER).
- Adds recall_attribution per Top-20 recall hit (genuinely_new_for_session vs carry_forward_continuation).
- Persists Drive readback verification into sop_v3_recall_summary.json."""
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
OUT_DIR = Path("reconcile_output")
OUT_DIR.mkdir(exist_ok=True)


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


def find_research_ledger_folder(token: str) -> str | None:
    q = "name contains 'Research_Ledger' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    r = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}"},
        params={"q": q, "fields": "files(id,name)", "pageSize": 20},
        timeout=30,
    )
    r.raise_for_status()
    files = r.json().get("files", [])
    return files[0]["id"] if files else None


def list_folder_files(token: str, folder_id: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    page_token = None
    while True:
        params: dict[str, Any] = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime)",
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

    boundary = "titan_reconcile_boundary"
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


def parse_direction(val: Any) -> tuple[str, int | None]:
    s = str(val or "").strip().lower()
    if s in {"positive", "long", "bullish", "+1", "1"}:
        return ("Positive", 1)
    if s in {"negative", "short", "bearish", "-1"}:
        return ("Negative", -1)
    return ("Uncertain", None)


def normalize_placement(val: Any, default_label: str) -> str:
    s = str(val or default_label).strip().lower()
    return "Headline" if "head" in s else "Flagged"


def normalize_cohort_mode(val: Any, filename: str) -> str:
    s = f"{val or ''} {filename}".upper()
    if "MORNING" in s:
        return "MORNING"
    if "EVENING" in s:
        return "EVENING"
    return "OTHER"


def parse_target_date(val: Any) -> tuple[str, bool]:
    """Returns (extracted_YYYY_MM_DD, is_strict_iso)."""
    s = str(val or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return (s, True)
    m = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    return (m.group(1) if m else "", False)


def parse_ist_datetime(ts: Any) -> datetime | None:
    if not ts:
        return None
    try:
        dt = pd.to_datetime(str(ts).strip(), errors="coerce")
        if pd.isna(dt):
            return None
        py_dt = dt.to_pydatetime()
        if py_dt.tzinfo is None:
            return py_dt.replace(tzinfo=IST)
        return py_dt.astimezone(IST)
    except Exception:
        return None


def classify_issuance_cohort(
    raw: dict[str, Any], target_session: str, file_modified_time: str | None
) -> tuple[str, str]:
    if bool(raw.get("is_reconstructed")) or "reconstruct" in str(raw.get("status", "")).lower():
        return ("reconstructed", "flagged as reconstructed retrospective record")

    run_meta = raw.get("run_metadata")
    meta_issued = run_meta.get("issued_at") if isinstance(run_meta, dict) else None
    issued_ts = (
        raw.get("issued_at")
        or raw.get("issue_time")
        or raw.get("published_at")
        or meta_issued
    )

    pdf_st = raw.get("pdf_status")
    if isinstance(pdf_st, dict):
        pdf_st_linked = str(pdf_st.get("status", "")).strip().lower() == "linked"
    else:
        pdf_st_linked = str(pdf_st or "").strip().lower() == "linked"
    pdf_linked = bool(raw.get("pdf_link") or pdf_st_linked)

    if not target_session:
        return ("frozen_unissued", "no parseable YYYY-MM-DD target_session declared")

    tgt_open_ist = datetime.strptime(target_session, "%Y-%m-%d").replace(
        hour=9, minute=15, second=0, tzinfo=IST
    )

    issued_dt = parse_ist_datetime(issued_ts)
    if issued_dt is not None:
        if issued_dt < tgt_open_ist:
            ev = f"issued_at {issued_dt.isoformat()} < {tgt_open_ist.isoformat()}"
            if pdf_linked:
                ev += " (PDF linked)"
            return ("pre_open_issued", ev)
        return ("late_issued", f"issued_at {issued_dt.isoformat()} >= 09:15 IST open on {target_session}")

    mod_dt = parse_ist_datetime(file_modified_time)
    if mod_dt is not None and mod_dt < tgt_open_ist:
        return (
            "frozen_unissued",
            f"Drive modifiedTime {mod_dt.isoformat()} precedes open, but no verifiable issued_at timestamp",
        )
    return ("frozen_unissued", "no verifiable pre-open issuance timestamp in record")


def extract_ledger_records(
    token: str, ledger_files: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    cohort_registry: dict[str, list[dict[str, Any]]] = {
        "pre_open_issued": [],
        "frozen_unissued": [],
        "late_issued": [],
        "reconstructed": [],
    }
    aux_registers: dict[str, list[dict[str, Any]]] = {
        "developing": [],
        "rejected": [],
        "cancellations": [],
        "all_pre_cutoff_discovered_symbols": [],
    }
    data_integrity_issues: list[dict[str, Any]] = []

    for f in ledger_files:
        name = f["name"]
        if not name.lower().endswith(".json"):
            continue
        if not re.match(r"^TITAN_V3\.0_\d{4}-\d{2}-\d{2}_(EVENING|MORNING)_", name, re.IGNORECASE):
            continue
        try:
            raw = json.loads(download_bytes(token, f["id"]).decode("utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue

        run_id = raw.get("run_id") or name.replace(".json", "")
        raw_mode = str(raw.get("mode") or "").strip()
        cohort_mode = normalize_cohort_mode(raw_mode, name)
        raw_tgt = str(raw.get("target_session") or "").strip()
        default_target, is_strict_tgt = parse_target_date(raw_tgt)
        if not is_strict_tgt:
            data_integrity_issues.append(
                {
                    "file": name,
                    "field": "target_session",
                    "raw_value": raw_tgt,
                    "parsed_fallback": default_target or None,
                    "issue": "non-ISO free-text target_session in source JSON",
                }
            )

        issued_at = raw.get("issued_at") or raw.get("issue_time") or ""
        issuance_cohort, evidence = classify_issuance_cohort(raw, default_target, f.get("modifiedTime"))
        cohort_registry[issuance_cohort].append(
            {
                "file": name,
                "run_id": run_id,
                "cohort_mode": cohort_mode,
                "raw_mode": raw_mode,
                "target_session": default_target,
                "qualifies_for_recall": issuance_cohort == "pre_open_issued",
                "evidence": evidence,
            }
        )

        for reg_key in ["developing", "rejected", "cancellations"]:
            reg_items = raw.get(reg_key)
            if isinstance(reg_items, list):
                for item in reg_items:
                    if isinstance(item, dict):
                        sym = str(item.get("symbol") or item.get("ticker") or item.get("issuer") or "").strip().upper()
                        tgt_i, _ = parse_target_date(item.get("target_session"))
                        tgt_i = tgt_i or default_target
                        aux_registers[reg_key].append(
                            {
                                "source_file": name,
                                "run_id": run_id,
                                "target_session": tgt_i,
                                "symbol": sym,
                                "reason": item.get("reason") or item.get("premise") or "",
                            }
                        )
                        if sym:
                            aux_registers["all_pre_cutoff_discovered_symbols"].append(
                                {"target_session": tgt_i, "symbol": sym}
                            )

        for list_keys, default_placement in [
            (["headlines", "headline"], "Headline"),
            (["flagged_cards", "flagged"], "Flagged"),
        ]:
            items = None
            for lk in list_keys:
                if isinstance(raw.get(lk), list):
                    items = raw[lk]
                    break
            if not items:
                continue

            for item in items:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("symbol") or item.get("ticker") or "").strip().upper()
                if not sym:
                    continue
                dir_label, d_val = parse_direction(item.get("direction"))
                q_frozen = item.get("first_verified_price_q") or item.get("late_call_q") or item.get("Q")
                try:
                    q_frozen_val = float(q_frozen) if q_frozen is not None else None
                except (TypeError, ValueError):
                    q_frozen_val = None

                tgt, _ = parse_target_date(item.get("target_session"))
                tgt = tgt or default_target
                aux_registers["all_pre_cutoff_discovered_symbols"].append(
                    {"target_session": tgt, "symbol": sym}
                )
                calls.append(
                    {
                        "source_file": name,
                        "run_id": run_id,
                        "cohort_mode": cohort_mode,
                        "raw_mode": raw_mode,
                        "issuance_cohort": issuance_cohort,
                        "qualifies_for_recall": issuance_cohort == "pre_open_issued",
                        "issued_at": issued_at,
                        "decision_id": item.get("decision_id") or f"{run_id}_{sym}",
                        "placement": normalize_placement(item.get("placement"), default_placement),
                        "rank": item.get("rank"),
                        "route": item.get("route") or "",
                        "symbol": sym,
                        "exchange": str(item.get("exchange") or "NSE").strip().upper(),
                        "series": str(item.get("series") or "EQ").strip().upper(),
                        "direction": dir_label,
                        "d": d_val,
                        "target_session": tgt,
                        "frozen_late_call_q": q_frozen_val,
                    }
                )

    return calls, cohort_registry, aux_registers, data_integrity_issues


def reconcile_calls(
    calls: list[dict[str, Any]], nse_df: pd.DataFrame, bse_df: pd.DataFrame
) -> pd.DataFrame:
    if not calls:
        return pd.DataFrame()

    combined = pd.concat([nse_df, bse_df], ignore_index=True)
    combined["exchange"] = combined["exchange"].astype(str).str.upper()
    combined["symbol"] = combined["symbol"].astype(str).str.upper()
    combined["series"] = combined["series"].astype(str).str.upper()
    combined = combined.sort_values(["exchange", "symbol", "trading_date"])

    grouped = {
        (ex, sym): grp.reset_index(drop=True)
        for (ex, sym), grp in combined.groupby(["exchange", "symbol"])
    }

    rows: list[dict[str, Any]] = []
    for c in calls:
        ex, sym, ser, tgt, d = c["exchange"], c["symbol"], c["series"], c["target_session"], c["d"]
        grp = grouped.get((ex, sym))
        rec = dict(c)

        if c["issuance_cohort"] == "reconstructed":
            rec["outcome_status"] = "Excluded_Reconstructed"
            rec["price_status"] = "N/A"
            rec["failure_stage_status"] = "Excluded_Reconstructed"
            rows.append(rec)
            continue

        if grp is None or not tgt:
            rec["outcome_status"] = "Pending_Missing_EOD"
            rec["price_status"] = "P:Missing|O:Missing|C:Missing"
            rec["failure_stage_status"] = "Pending_Target_Session"
            rows.append(rec)
            continue

        sub = grp[grp["series"] == ser]
        if sub.empty:
            sub = grp
        sub = sub[sub["trading_date"] >= tgt].reset_index(drop=True)

        if sub.empty or str(sub.loc[0, "trading_date"]) != tgt:
            rec["outcome_status"] = "Pending_Target_Not_Observed"
            rec["price_status"] = "P:Missing|O:Missing|C:Missing"
            rec["failure_stage_status"] = "Pending_Target_Session"
            rows.append(rec)
            continue

        t0 = sub.loc[0]
        if not bool(t0.get("data_quality_ok", True)) or bool(t0.get("ca_anomaly_flag", False)):
            rec["outcome_status"] = "Pending_CA_Or_Quality_Flag"
            rec["price_status"] = "P:Provisional|O:Provisional|C:Provisional"
            rec["failure_stage_status"] = "Blocked_Data_Quality_Or_CA"
            rows.append(rec)
            continue

        p_close = float(t0["prev_close"]) if pd.notna(t0["prev_close"]) else np.nan
        o_px = float(t0["open"]) if pd.notna(t0["open"]) else np.nan
        h_px = float(t0["high"]) if pd.notna(t0["high"]) else np.nan
        l_px = float(t0["low"]) if pd.notna(t0["low"]) else np.nan
        c_px = float(t0["close"]) if pd.notna(t0["close"]) else np.nan

        if c["frozen_late_call_q"] and c["frozen_late_call_q"] > 0:
            q_px = float(c["frozen_late_call_q"])
            q_source = "frozen_late_call_Q"
        else:
            q_px = o_px
            q_source = "default_open_pre_open_call"

        def px_tag(v: float) -> str:
            return "Final" if pd.notna(v) else "Missing"

        rec["price_status"] = f"P:{px_tag(p_close)}|O:{px_tag(o_px)}|H:{px_tag(h_px)}|L:{px_tag(l_px)}|C:{px_tag(c_px)}|Q:{px_tag(q_px)}"

        raw_daily = 100.0 * (c_px / p_close - 1.0) if p_close > 0 else np.nan
        raw_gap = 100.0 * (o_px / p_close - 1.0) if p_close > 0 else np.nan
        raw_otc = 100.0 * (c_px / o_px - 1.0) if o_px > 0 else np.nan
        raw_from_q = 100.0 * (c_px / q_px - 1.0) if q_px > 0 else np.nan

        rec.update(
            {
                "outcome_status": "Observed_Final",
                "P_prev_close": round(p_close, 4) if pd.notna(p_close) else None,
                "O_open": round(o_px, 4) if pd.notna(o_px) else None,
                "H_high": round(h_px, 4) if pd.notna(h_px) else None,
                "L_low": round(l_px, 4) if pd.notna(l_px) else None,
                "C_close": round(c_px, 4) if pd.notna(c_px) else None,
                "Q_reference_price": round(q_px, 4) if pd.notna(q_px) else None,
                "Q_source": q_source,
                "raw_daily_pct": round(raw_daily, 4) if pd.notna(raw_daily) else None,
                "raw_gap_pct": round(raw_gap, 4) if pd.notna(raw_gap) else None,
                "raw_open_to_close_pct": round(raw_otc, 4) if pd.notna(raw_otc) else None,
            }
        )

        if d is not None:
            signed_daily = d * raw_daily if pd.notna(raw_daily) else np.nan
            signed_gap = d * raw_gap if pd.notna(raw_gap) else np.nan
            signed_otc = d * raw_otc if pd.notna(raw_otc) else np.nan
            signed_from_q = d * raw_from_q if pd.notna(raw_from_q) else np.nan

            fav_ext = h_px if d == 1 else l_px
            adv_ext = l_px if d == 1 else h_px
            fav_exc = d * 100.0 * (fav_ext / q_px - 1.0) if q_px > 0 else np.nan
            adv_exc = d * 100.0 * (adv_ext / q_px - 1.0) if q_px > 0 else np.nan

            dir_ok = bool(signed_daily > 0) if pd.notna(signed_daily) else None
            rec.update(
                {
                    "signed_daily_pct": round(signed_daily, 4) if pd.notna(signed_daily) else None,
                    "direction_correct": dir_ok,
                    "signed_return_ge_3pct_material": bool(signed_daily >= 3.0) if pd.notna(signed_daily) else None,
                    "signed_gap_pct": round(signed_gap, 4) if pd.notna(signed_gap) else None,
                    "signed_open_to_close_pct": round(signed_otc, 4) if pd.notna(signed_otc) else None,
                    "signed_late_call_return_pct": round(signed_from_q, 4) if pd.notna(signed_from_q) else None,
                    "fav_excursion_from_q_pct": round(fav_exc, 4) if pd.notna(fav_exc) else None,
                    "adv_excursion_from_q_pct": round(adv_exc, 4) if pd.notna(adv_exc) else None,
                    "failure_stage_status": (
                        "Not_Applicable_Direction_Correct"
                        if dir_ok
                        else "Pending_Agent_Classification"
                    ),
                }
            )
        else:
            rec["direction_correct"] = None
            rec["magnitude_only_abs_pct"] = round(abs(raw_daily), 4) if pd.notna(raw_daily) else None
            rec["failure_stage_status"] = "magnitude_only_uncertain_direction"

        rec["h1_date"] = tgt
        rec["h1_raw_pct"] = rec["raw_daily_pct"]
        rec["h1_signed_pct"] = rec.get("signed_daily_pct")
        rec["h1_na_reason"] = None

        for h in [2, 3, 5]:
            if len(sub) >= h:
                c_h = float(sub.loc[h - 1, "close"])
                raw_h = 100.0 * (c_h / p_close - 1.0) if p_close > 0 else np.nan
                rec[f"h{h}_date"] = str(sub.loc[h - 1, "trading_date"])
                rec[f"h{h}_raw_pct"] = round(raw_h, 4) if pd.notna(raw_h) else None
                rec[f"h{h}_signed_pct"] = round(d * raw_h, 4) if (d is not None and pd.notna(raw_h)) else None
                rec[f"h{h}_na_reason"] = None
            else:
                rec[f"h{h}_date"] = None
                rec[f"h{h}_raw_pct"] = None
                rec[f"h{h}_signed_pct"] = None
                rec[f"h{h}_na_reason"] = f"immature — fewer than {h} eligible sessions elapsed ({len(sub)} observed)"

        rows.append(rec)

    return pd.DataFrame(rows)


def build_dedup_failure_templates(outcomes_df: pd.DataFrame) -> list[dict[str, Any]]:
    """SOP §4 p.5: Deduplicate unchanged issuer-event-target repeats in failure investigation queue."""
    if outcomes_df.empty or "failure_stage_status" not in outcomes_df.columns:
        return []
    fails = outcomes_df[outcomes_df["failure_stage_status"] == "Pending_Agent_Classification"]
    if fails.empty:
        return []

    templates: list[dict[str, Any]] = []
    for (sym, tgt, direction), grp in fails.groupby(["symbol", "target_session", "direction"]):
        first = grp.iloc[0]
        templates.append(
            {
                "symbol": sym,
                "target_session": tgt,
                "direction": direction,
                "issuance_cohorts": sorted(grp["issuance_cohort"].unique().tolist()),
                "appears_in_runs": sorted(grp["run_id"].unique().tolist()),
                "signed_daily_pct": first["signed_daily_pct"],
                "failure_stage_status": "Pending_Agent_Classification",
                "agent_investigation_template": {
                    "original_thesis": None,
                    "pre_cutoff_evidence_and_public_time": None,
                    "explanation_and_counterargument": None,
                    "unanswered_question": None,
                    "sources_checked": None,
                    "next_checkpoint": None,
                },
            }
        )
    return templates


def summarize_cohort_performance(outcomes_df: pd.DataFrame) -> dict[str, Any]:
    """SOP §4 p.5 & §6 p.7: Strictly separate pre_open_issued, frozen_unissued, and late_issued."""
    perf: dict[str, Any] = {}
    if outcomes_df.empty:
        return perf

    for coh in ["pre_open_issued", "frozen_unissued", "late_issued"]:
        sub = outcomes_df[outcomes_df["issuance_cohort"] == coh]
        obs = sub[sub["outcome_status"] == "Observed_Final"]
        dedup_obs = obs.drop_duplicates(subset=["symbol", "target_session", "direction"])

        def calc_stats(frame: pd.DataFrame) -> dict[str, Any]:
            valid_dir = frame["direction_correct"].dropna() if "direction_correct" in frame.columns else pd.Series(dtype=float)
            valid_mat = frame["signed_return_ge_3pct_material"].dropna() if "signed_return_ge_3pct_material" in frame.columns else pd.Series(dtype=float)
            return {
                "observed_total": int(len(frame)),
                "directional_count": int(len(valid_dir)),
                "direction_correct_count": int(valid_dir.sum()) if len(valid_dir) else 0,
                "direction_accuracy_pct": round(100.0 * float(valid_dir.mean()), 2) if len(valid_dir) else None,
                "material_ge_3pct_count": int(valid_mat.sum()) if len(valid_mat) else 0,
                "material_ge_3pct_rate_pct": round(100.0 * float(valid_mat.mean()), 2) if len(valid_mat) else None,
            }

        perf[coh] = {
            "qualifies_for_prospective_recall": coh == "pre_open_issued",
            "total_calls": int(len(sub)),
            "pending_calls": int((sub["outcome_status"] != "Observed_Final").sum()),
            "pooled_deduplicated_primary": calc_stats(dedup_obs),
            "run_level_per_appearance": calc_stats(obs),
        }
    return perf


def compute_top20_recall_and_capture(
    outcomes_df: pd.DataFrame,
    nse_df: pd.DataFrame,
    discovered_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if outcomes_df.empty or nse_df.empty:
        return []

    first_seen_by_sym: dict[str, str] = {}
    for _, r in outcomes_df.sort_values("target_session").iterrows():
        s, t = str(r["symbol"]), str(r["target_session"])
        if s and t and s not in first_seen_by_sym:
            first_seen_by_sym[s] = t

    def annotate_hits(hit_syms: list[str], dt: str) -> list[dict[str, Any]]:
        out = []
        for s in sorted(hit_syms):
            fs = first_seen_by_sym.get(s, dt)
            out.append(
                {
                    "symbol": s,
                    "first_flagged_session": fs,
                    "attribution": "genuinely_new_for_session" if fs == dt else "carry_forward_continuation",
                }
            )
        return out

    recall_rows: list[dict[str, Any]] = []
    target_dates = sorted(outcomes_df["target_session"].dropna().unique())
    etf_col = nse_df["is_etf_or_non_ordinary"] if "is_etf_or_non_ordinary" in nse_df.columns else False

    for dt in target_dates:
        if not dt:
            continue
        day = nse_df[
            (nse_df["trading_date"] == dt)
            & (nse_df["data_quality_ok"])
            & (nse_df["is_eq_be"])
            & (~nse_df["ca_anomaly_flag"])
            & (~etf_col)
        ]
        if day.empty:
            continue

        top20_gain = set(day.sort_values("ret_1d_pct", ascending=False).head(20)["symbol"].str.upper())
        top20_lose = set(day.sort_values("ret_1d_pct", ascending=True).head(20)["symbol"].str.upper())

        issued_calls = outcomes_df[
            (outcomes_df["target_session"] == dt) & (outcomes_df["issuance_cohort"] == "pre_open_issued")
        ]
        hl_pos = set(issued_calls[(issued_calls["placement"] == "Headline") & (issued_calls["direction"] == "Positive")]["symbol"])
        exp_pos = set(issued_calls[issued_calls["direction"] == "Positive"]["symbol"])
        hl_neg = set(issued_calls[(issued_calls["placement"] == "Headline") & (issued_calls["direction"] == "Negative")]["symbol"])
        exp_neg = set(issued_calls[issued_calls["direction"] == "Negative"]["symbol"])

        disc_syms = {r["symbol"] for r in discovered_records if r["target_session"] == dt}

        recall_rows.append(
            {
                "target_session": dt,
                "valid_ordinary_universe": int(len(day)),
                "pre_open_issued_calls_count": int(len(issued_calls)),
                "top20_gainers_denom": len(top20_gain),
                "top20_losers_denom": len(top20_lose),
                "headline_gainer_hits": annotate_hits(list(hl_pos & top20_gain), dt),
                "expanded_gainer_hits": annotate_hits(list(exp_pos & top20_gain), dt),
                "headline_gainer_recall_pct": round(100.0 * len(hl_pos & top20_gain) / max(len(top20_gain), 1), 2),
                "expanded_gainer_recall_pct": round(100.0 * len(exp_pos & top20_gain) / max(len(top20_gain), 1), 2),
                "headline_loser_hits": annotate_hits(list(hl_neg & top20_lose), dt),
                "expanded_loser_hits": annotate_hits(list(exp_neg & top20_lose), dt),
                "headline_loser_recall_pct": round(100.0 * len(hl_neg & top20_lose) / max(len(top20_lose), 1), 2),
                "expanded_loser_recall_pct": round(100.0 * len(exp_neg & top20_lose) / max(len(top20_lose), 1), 2),
                "discovery_capture_gainers": sorted(disc_syms & top20_gain),
                "discovery_capture_losers": sorted(disc_syms & top20_lose),
            }
        )
    return recall_rows


def verify_summary_readback(token: str, file_id: str, local_summary: dict[str, Any]) -> dict[str, Any]:
    remote = json.loads(download_bytes(token, file_id).decode("utf-8"))
    checks = {
        "total_calls_match": remote.get("total_frozen_calls_extracted")
        == local_summary.get("total_frozen_calls_extracted"),
        "status_counts_match": remote.get("status_counts") == local_summary.get("status_counts"),
        "issuance_cohort_counts_match": remote.get("issuance_cohort_counts")
        == local_summary.get("issuance_cohort_counts"),
        "recall_sessions_match": len(remote.get("top20_recall_by_session", []))
        == len(local_summary.get("top20_recall_by_session", [])),
    }
    if not all(checks.values()):
        raise RuntimeError(f"Reconciliation Drive readback FAILED: {checks}")
    return {
        "status": "Verified",
        "file_id": file_id,
        "verified_at_ist": datetime.now(IST).isoformat(),
        "checks": checks,
    }


def main() -> None:
    token = get_drive_token()
    today_iso = datetime.now(IST).date().isoformat()
    incoming_id = os.environ["GDRIVE_INCOMING_FOLDER_ID"]
    market_data_id = get_parent_folder_id(token, incoming_id)
    test_folder_id = find_folder(token, market_data_id, "Audit_30D_Test")
    if not test_folder_id:
        raise RuntimeError("Market_Data/Audit_30D_Test not found. Run sop_audit_30d.py first.")

    test_files = {f["name"]: f for f in list_folder_files(token, test_folder_id)}
    nse_raw = pd.read_csv(
        io.BytesIO(download_bytes(token, test_files["ref_a_nse_30d_metrics.csv"]["id"])),
        low_memory=False,
    )
    bse_raw = pd.read_csv(
        io.BytesIO(download_bytes(token, test_files["ref_a_bse_30d_metrics.csv"]["id"])),
        low_memory=False,
    )

    # Hard future-date EOD guardrail
    nse_future = int((nse_raw["trading_date"].astype(str) > today_iso).sum()) if not nse_raw.empty else 0
    bse_future = int((bse_raw["trading_date"].astype(str) > today_iso).sum()) if not bse_raw.empty else 0
    nse_df = nse_raw[nse_raw["trading_date"].astype(str) <= today_iso].copy()
    bse_df = bse_raw[bse_raw["trading_date"].astype(str) <= today_iso].copy()

    nse_max_dt = str(nse_df["trading_date"].max()) if not nse_df.empty else ""
    bse_max_dt = str(bse_df["trading_date"].max()) if not bse_df.empty else ""

    ledger_id = find_research_ledger_folder(token)
    if not ledger_id:
        raise RuntimeError("Research_Ledger folder not found in Drive.")
    ledger_files = list_folder_files(token, ledger_id)

    calls, cohort_registry, aux_registers, data_integrity_issues = extract_ledger_records(token, ledger_files)
    outcomes_df = reconcile_calls(calls, nse_df, bse_df)
    failure_templates = build_dedup_failure_templates(outcomes_df)
    recall_rows = compute_top20_recall_and_capture(
        outcomes_df, nse_df, aux_registers["all_pre_cutoff_discovered_symbols"]
    )

    csv_bytes = outcomes_df.to_csv(index=False).encode("utf-8")
    (OUT_DIR / "sop_v3_reconciled_outcomes.csv").write_bytes(csv_bytes)
    upload_or_update_file(token, test_folder_id, "sop_v3_reconciled_outcomes.csv", csv_bytes, "text/csv")

    target_sessions = sorted([t for t in outcomes_df["target_session"].dropna().unique().tolist() if t]) if not outcomes_df.empty else []
    pending_stale_archive = [t for t in target_sessions if nse_max_dt and nse_max_dt < t <= today_iso]

    pooled_dedup_count = (
        int(outcomes_df.drop_duplicates(subset=["symbol", "target_session", "direction"]).shape[0])
        if not outcomes_df.empty
        else 0
    )

    summary = sanitize_json(
        {
            "generated_at_ist": datetime.now(IST).isoformat(),
            "sop_version": "TITAN_V3.0_Rev1_Section4_6_Reconciliation",
            "archive_freshness": {
                "step_a_archive_latest_date_nse": nse_max_dt or None,
                "step_a_archive_latest_date_bse": bse_max_dt or None,
                "today_ist": today_iso,
                "target_sessions_in_scope": target_sessions,
                "pending_due_to_stale_archive": pending_stale_archive,
                "future_eod_rows_rejected_count": {"nse": nse_future, "bse": bse_future},
            },
            "data_integrity_issues": data_integrity_issues,
            "cohort_registry": cohort_registry,
            "total_frozen_calls_extracted": int(len(outcomes_df)),
            "pooled_deduplicated_event_count": pooled_dedup_count,
            "issuance_cohort_counts": (
                outcomes_df["issuance_cohort"].value_counts().to_dict() if not outcomes_df.empty else {}
            ),
            "status_counts": outcomes_df["outcome_status"].value_counts().to_dict() if not outcomes_df.empty else {},
            "cohort_mode_counts": outcomes_df["cohort_mode"].value_counts().to_dict() if not outcomes_df.empty else {},
            "placement_counts": outcomes_df["placement"].value_counts().to_dict() if not outcomes_df.empty else {},
            "auxiliary_register_counts": {
                "developing": len(aux_registers["developing"]),
                "rejected": len(aux_registers["rejected"]),
                "cancellations": len(aux_registers["cancellations"]),
            },
            "performance_by_issuance_cohort": summarize_cohort_performance(outcomes_df),
            "pending_agent_failure_classification_dedup_count": len(failure_templates),
            "failure_investigation_templates": failure_templates[:25],
            "top20_recall_by_session": recall_rows,
        }
    )

    summary_bytes = json.dumps(summary, indent=2).encode("utf-8")
    summary_fid = upload_or_update_file(
        token, test_folder_id, "sop_v3_recall_summary.json", summary_bytes, "application/json"
    )
    readback = verify_summary_readback(token, summary_fid, summary)
    summary["readback_verification"] = readback

    final_bytes = json.dumps(summary, indent=2).encode("utf-8")
    (OUT_DIR / "sop_v3_recall_summary.json").write_bytes(final_bytes)
    upload_or_update_file(
        token, test_folder_id, "sop_v3_recall_summary.json", final_bytes, "application/json"
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

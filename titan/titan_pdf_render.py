"""TITAN MOMENTUM SOP V3.0 (Rev 1) — Deterministic PDF Renderer (Step C, SOP §5 p.6).
- Reads frozen sop_v3_latest_session_digest.json and sop_v3_recall_summary.json from Market_Data/Audit_30D_Test.
- Renders readable, structured PDFs (no LLM hallucination, 100% deterministic from frozen JSON).
- Uploads PDFs to Market_Data/Audit_30D_Test, verifies non-zero size via Drive metadata readback,
  and emits sop_v3_pdf_manifest.json with explicit status (Saved | Linked | Failed) and webViewLink."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

IST = timezone(timedelta(hours=5, minutes=30))
OUT_DIR = Path("pdf_output")
OUT_DIR.mkdir(exist_ok=True)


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


def list_folder_files(token: str, folder_id: str) -> list[dict[str, Any]]:
    r = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}"},
        params={
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "files(id,name,mimeType,size,webViewLink)",
            "pageSize": 1000,
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("files", [])


def download_json(token: str, file_id: str) -> dict[str, Any]:
    r = requests.get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        headers={"Authorization": f"Bearer {token}"},
        params={"alt": "media"},
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


def upload_and_verify_file(
    token: str, folder_id: str, filename: str, content: bytes, mime_type: str
) -> dict[str, Any]:
    existing_files = list_folder_files(token, folder_id)
    existing = next((f for f in existing_files if f["name"] == filename), None)

    metadata: dict[str, Any] = {"name": filename}
    if not existing:
        metadata["parents"] = [folder_id]

    boundary = "titan_pdf_boundary"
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
            params={"uploadType": "multipart", "fields": "id,name,size,webViewLink"},
            data=body,
            timeout=60,
        )
    else:
        r = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files",
            headers=headers,
            params={"uploadType": "multipart", "fields": "id,name,size,webViewLink"},
            data=body,
            timeout=60,
        )
    r.raise_for_status()
    meta = r.json()
    size_bytes = int(meta.get("size") or 0)
    link = meta.get("webViewLink")
    status = "Linked" if (size_bytes > 0 and link) else ("Saved" if size_bytes > 0 else "Failed")
    return {
        "filename": filename,
        "file_id": meta.get("id"),
        "size_bytes": size_bytes,
        "web_view_link": link,
        "status": status,
        "verified_at_ist": datetime.now(IST).isoformat(),
    }


def make_table(data: list[list[Any]], col_widths: list[float] | None = None) -> Table:
    t = Table(data, colWidths=col_widths, repeatRows=1)
    t.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B365D")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CCCCCC")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F7FA")]),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return t


def fmt(val: Any, suffix: str = "") -> str:
    if val is None or val == "":
        return "N/A"
    if isinstance(val, float):
        return f"{val:.2f}{suffix}"
    return f"{val}{suffix}"


def render_market_prep_pdf(digest: dict[str, Any], out_path: Path) -> None:
    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
    )
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("H1", parent=styles["Heading1"], fontSize=14, spaceAfter=6, textColor=colors.HexColor("#1B365D"))
    h2 = ParagraphStyle("H2", parent=styles["Heading2"], fontSize=10.5, spaceBefore=8, spaceAfter=4, textColor=colors.HexColor("#1B365D"))
    body = ParagraphStyle("Body", parent=styles["Normal"], fontSize=8.5, leading=11)

    rm = digest.get("run_metadata", {})
    rc = digest.get("route_coverage", {})
    rc_sum = rc.get("summary", {})
    ca = digest.get("ca_feed_status", {})
    sm = digest.get("sector_map_coverage", {})
    cf = digest.get("carry_forward", {})

    story: list[Any] = [
        Paragraph(f"TITAN MOMENTUM SOP V3.0 (Rev 1) — Market Data Prep Digest", h1),
        Paragraph(
            f"<b>Run ID:</b> {rm.get('run_id')} | <b>Latest Session:</b> {rm.get('latest_completed_session')} | "
            f"<b>Target Session:</b> {rm.get('target_session')} | <b>Generated (IST):</b> {rm.get('generated_at_ist')}",
            body,
        ),
        Paragraph(
            f"<b>Route Coverage:</b> {rc_sum.get('routes_done')}/9 Done, {rc_sum.get('routes_partial')}/9 Partial, "
            f"{rc_sum.get('routes_unavailable')}/9 Unavailable | <b>Complete:</b> {rc_sum.get('complete')} "
            f"(PRELIMINARY — agent routes pending)",
            body,
        ),
        Paragraph(
            f"<b>CA Feed:</b> Loaded={ca.get('loaded')} ({ca.get('file')}, {ca.get('events_applied_to_nse')} applied, "
            f"{ca.get('quarantined_unadjusted_latest_day')} quarantined) | "
            f"<b>Sector Map:</b> {sm.get('symbols_matched')}/{sm.get('nse_ordinary_symbols_in_scope')} ({sm.get('coverage_pct')}%)",
            body,
        ),
        Paragraph(
            f"<b>Carry-Forward ({cf.get('last_run_file')}):</b> Headlines={cf.get('headline_symbols')} | "
            f"Flagged={cf.get('flagged_symbols')} | Open Warnings={cf.get('open_warnings_count')} | "
            f"Pending={cf.get('pending_total_count')} (<b>Stale Overdue: {cf.get('stale_pending_count')}</b>)",
            body,
        ),
        Spacer(1, 5),
    ]

    # Baselines
    for title, key in [
        ("Same-Cutoff Baseline — Top 5 RVOL20 Positive Movers", "baseline_top5_rvol20_positive"),
        ("Same-Cutoff Baseline — Top 5 RVOL20 Negative Movers", "baseline_top5_rvol20_negative"),
    ]:
        story.append(Paragraph(title, h2))
        rows = [["Symbol", "Ser", "ISIN", "Close", "1D%", "2D%", "5D%", "20D%", "RVOL20", "Deliv%", "Sector", "Access"]]
        for r in digest.get(key, []):
            rows.append([
                r.get("symbol"), r.get("series"), r.get("isin") or "N/A", fmt(r.get("close")),
                fmt(r.get("ret_1d_pct"), "%"), fmt(r.get("ret_2d_pct"), "%"), fmt(r.get("ret_5d_pct"), "%"),
                fmt(r.get("ret_20d_pct"), "%"), fmt(r.get("rvol20")), fmt(r.get("deliv_pct"), "%"),
                r.get("sector_index_name") or "Unmapped", r.get("access_status"),
            ])
        story.append(make_table(rows))
        story.append(Spacer(1, 4))

    # Top 20 Gainers & Losers
    for title, key in [
        ("Top 20 Ordinary EQ/BE Gainers", "top20_gainers_ordinary_eq_be"),
        ("Top 20 Ordinary EQ/BE Losers", "top20_losers_ordinary_eq_be"),
    ]:
        story.append(Paragraph(title, h2))
        rows = [["Symbol", "Ser", "ISIN", "Close", "1D%", "Excess N50", "Gap%", "CloseLoc", "RVOL20", "Deliv%", "20d BO/BD", "Band"]]
        for r in digest.get(key, []):
            bo_bd = "BO" if r.get("is_breakout_20d") else ("BD" if r.get("is_breakdown_20d") else "-")
            rows.append([
                r.get("symbol"), r.get("series"), r.get("isin") or "N/A", fmt(r.get("close")),
                fmt(r.get("ret_1d_pct"), "%"), fmt(r.get("excess_nifty50_1d_pct"), "%"),
                fmt(r.get("gap_pct"), "%"), fmt(r.get("close_location")), fmt(r.get("rvol20")),
                fmt(r.get("deliv_pct"), "%"), bo_bd, r.get("price_band") or "N/A",
            ])
        story.append(make_table(rows))
        story.append(Spacer(1, 4))

    # Broad & Sectoral Indices
    story.append(Paragraph("Broad & Sectoral NSE Indices", h2))
    idx_rows = [["Index Name", "Close", "1D%", "2D%", "3D%", "5D%", "20D%"]]
    for r in digest.get("broad_and_sectoral_indices_latest", []):
        idx_rows.append([
            r.get("index_name"), fmt(r.get("close")), fmt(r.get("ret_1d_pct"), "%"),
            fmt(r.get("ret_2d_pct"), "%"), fmt(r.get("ret_3d_pct"), "%"),
            fmt(r.get("ret_5d_pct"), "%"), fmt(r.get("ret_20d_pct"), "%"),
        ])
    story.append(make_table(idx_rows))

    doc.build(story)


def render_reconciliation_pdf(summary: dict[str, Any], out_path: Path) -> None:
    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
    )
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("H1", parent=styles["Heading1"], fontSize=14, spaceAfter=6, textColor=colors.HexColor("#1B365D"))
    h2 = ParagraphStyle("H2", parent=styles["Heading2"], fontSize=10.5, spaceBefore=8, spaceAfter=4, textColor=colors.HexColor("#1B365D"))
    body = ParagraphStyle("Body", parent=styles["Normal"], fontSize=8.5, leading=11)

    af = summary.get("archive_freshness", {})
    rb = summary.get("readback_verification", {})

    story: list[Any] = [
        Paragraph("TITAN MOMENTUM SOP V3.0 (Rev 1) — Outcome & Recall Reconciliation Report", h1),
        Paragraph(
            f"<b>Generated (IST):</b> {summary.get('generated_at_ist')} | "
            f"<b>Step A Archive Max Date (NSE/BSE):</b> {af.get('step_a_archive_latest_date_nse')} / {af.get('step_a_archive_latest_date_bse')} | "
            f"<b>Pending Due to Stale Archive:</b> {af.get('pending_due_to_stale_archive')}",
            body,
        ),
        Paragraph(
            f"<b>Total Calls:</b> {summary.get('total_frozen_calls_extracted')} | "
            f"<b>Pooled Deduped Events:</b> {summary.get('pooled_deduplicated_event_count')} | "
            f"<b>Modes:</b> {summary.get('cohort_mode_counts')} | <b>Placements:</b> {summary.get('placement_counts')} | "
            f"<b>Drive Readback:</b> {rb.get('status')}",
            body,
        ),
        Spacer(1, 5),
    ]

    # Performance by Issuance Cohort
    story.append(Paragraph("Performance Strictly Separated by Issuance Cohort (SOP §4 p.5 & §6 p.7)", h2))
    perf_rows = [[
        "Issuance Cohort", "Qualifies Recall", "Total", "Pending",
        "Dedup Obs", "Dedup Dir Acc%", "Dedup >=3% Rate%",
        "Run-Lvl Obs", "Run-Lvl Dir Acc%",
    ]]
    for coh, d in summary.get("performance_by_issuance_cohort", {}).items():
        pd_p = d.get("pooled_deduplicated_primary", {})
        rl_p = d.get("run_level_per_appearance", {})
        perf_rows.append([
            coh, str(d.get("qualifies_for_prospective_recall")), d.get("total_calls"), d.get("pending_calls"),
            pd_p.get("observed_total"), fmt(pd_p.get("direction_accuracy_pct"), "%"), fmt(pd_p.get("material_ge_3pct_rate_pct"), "%"),
            rl_p.get("observed_total"), fmt(rl_p.get("direction_accuracy_pct"), "%"),
        ])
    story.append(make_table(perf_rows))
    story.append(Spacer(1, 5))

    # Top-20 Recall & Discovery Capture
    story.append(Paragraph("Top-20 Recall (Pre-Open Issued Only) & Discovery Capture", h2))
    rec_rows = [[
        "Target Session", "Universe", "Pre-Open Calls",
        "HL Gainer%", "Exp Gainer%", "Exp Gainer Hits",
        "HL Loser%", "Exp Loser%", "Discovery Capture (G / L)",
    ]]
    for r in summary.get("top20_recall_by_session", []):
        g_hits = ", ".join(f"{h['symbol']} ({h['attribution']})" for h in r.get("expanded_gainer_hits", [])) or "-"
        disc = f"{r.get('discovery_capture_gainers', [])} / {r.get('discovery_capture_losers', [])}"
        rec_rows.append([
            r.get("target_session"), r.get("valid_ordinary_universe"), r.get("pre_open_issued_calls_count"),
            fmt(r.get("headline_gainer_recall_pct"), "%"), fmt(r.get("expanded_gainer_recall_pct"), "%"), g_hits,
            fmt(r.get("headline_loser_recall_pct"), "%"), fmt(r.get("expanded_loser_recall_pct"), "%"), disc,
        ])
    story.append(make_table(rec_rows))
    story.append(Spacer(1, 5))

    # Deduplicated Failure Investigation Queue
    story.append(Paragraph("Deduplicated Failure Investigation Queue (Pending Agent Classification)", h2))
    fail_rows = [["Symbol", "Target Session", "Direction", "Signed 1D%", "Issuance Cohorts", "Appears In Runs", "Status"]]
    for f in summary.get("failure_investigation_templates", []):
        fail_rows.append([
            f.get("symbol"), f.get("target_session"), f.get("direction"),
            fmt(f.get("signed_daily_pct"), "%"), ", ".join(f.get("issuance_cohorts", [])),
            ", ".join(f.get("appears_in_runs", [])), f.get("failure_stage_status"),
        ])
    story.append(make_table(fail_rows))

    doc.build(story)


def main() -> None:
    token = get_drive_token()
    incoming_id = os.environ["GDRIVE_INCOMING_FOLDER_ID"]
    market_data_id = get_parent_folder_id(token, incoming_id)
    test_folder_id = find_folder(token, market_data_id, "Audit_30D_Test")
    if not test_folder_id:
        raise RuntimeError("Market_Data/Audit_30D_Test not found.")

    files = {f["name"]: f for f in list_folder_files(token, test_folder_id)}
    manifest: dict[str, Any] = {
        "generated_at_ist": datetime.now(IST).isoformat(),
        "sop_version": "TITAN_V3.0_Rev1_PDF_Renderer",
        "pdfs": [],
    }

    if "sop_v3_latest_session_digest.json" in files:
        digest = download_json(token, files["sop_v3_latest_session_digest.json"]["id"])
        dt_tag = digest.get("latest_trading_date") or datetime.now(IST).strftime("%Y-%m-%d")
        pdf_name = f"TITAN_V3.0_{dt_tag}_MARKET_PREP.pdf"
        out_path = OUT_DIR / pdf_name
        render_market_prep_pdf(digest, out_path)
        manifest["pdfs"].append(
            upload_and_verify_file(token, test_folder_id, pdf_name, out_path.read_bytes(), "application/pdf")
        )

    if "sop_v3_recall_summary.json" in files:
        summary = download_json(token, files["sop_v3_recall_summary.json"]["id"])
        dt_tag = datetime.now(IST).strftime("%Y-%m-%d")
        pdf_name = f"TITAN_V3.0_{dt_tag}_RECONCILIATION.pdf"
        out_path = OUT_DIR / pdf_name
        render_reconciliation_pdf(summary, out_path)
        manifest["pdfs"].append(
            upload_and_verify_file(token, test_folder_id, pdf_name, out_path.read_bytes(), "application/pdf")
        )

    manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
    (OUT_DIR / "sop_v3_pdf_manifest.json").write_bytes(manifest_bytes)
    upload_and_verify_file(token, test_folder_id, "sop_v3_pdf_manifest.json", manifest_bytes, "application/json")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()

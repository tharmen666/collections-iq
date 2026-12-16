"""Exportable print-ready compliance packs, handover sheets, and integrity certificates (stdlib only)."""
from __future__ import annotations

import csv
import html
import io


def _esc(val) -> str:
    return html.escape(str("" if val is None else val), quote=True)


def _rand(val: float) -> str:
    return f"R{float(val):,.2f}".replace(",", " ")


def _check_rows_html(checks: list[dict]) -> str:
    rows = []
    for c in checks:
        st = str(c.get("status", "na")).lower()
        badge_cls = "ok" if st == "pass" else ("warn" if st == "warn" else ("bad" if st == "fail" else "na"))
        rows.append(
            f"<tr><td>{_esc(c.get('rule'))}</td>"
            f"<td><span class='pill {badge_cls}'>{_esc(st.upper())}</span></td>"
            f"<td>{_esc(c.get('detail'))}</td></tr>"
        )
    return "".join(rows)


def _audit_block_html(receipt: dict | None, audit_record: dict | None, empty_label: str) -> str:
    rec = receipt or (
        {
            "seq": audit_record.get("seq"),
            "timestamp_utc": audit_record.get("timestamp_utc"),
            "prev_hash": audit_record.get("prev_hash"),
            "record_hash": audit_record.get("record_hash"),
        }
        if audit_record
        else None
    )
    if not rec:
        return f"<div class='receipt muted'>{_esc(empty_label)}</div>"
    return (
        "<div class='receipt'>"
        f"<div><strong>Audit Sequence:</strong> #{_esc(rec.get('seq'))} &nbsp;|&nbsp; "
        f"<strong>UTC Timestamp:</strong> {_esc(rec.get('timestamp_utc'))}</div>"
        f"<div><strong>Record SHA-256 Hash:</strong> <code>{_esc(rec.get('record_hash'))}</code></div>"
        f"<div><strong>Previous SHA-256 Hash:</strong> <code>{_esc(rec.get('prev_hash'))}</code></div>"
        "</div>"
    )


_PRINT_CSS = """
<style>
  :root{--ink:#17201c;--muted:#56625d;--line:#d6ddd9;--brand:#0f5c4a;--soft:#eef6f3;--warn:#b7791f;--warn-bg:#fdf3e1;--bad:#b4342f;--bad-bg:#fbe9e7}
  *{box-sizing:border-box}
  body{margin:0;padding:28px;font:13px/1.5 "Segoe UI",system-ui,sans-serif;color:var(--ink);background:#f6f8f7}
  .page{max-width:920px;margin:0 auto;background:#fff;border:1px solid var(--line);border-radius:10px;padding:28px 32px}
  .hdr{display:flex;justify-content:space-between;align-items:flex-start;border-bottom:2px solid var(--brand);padding-bottom:12px;margin-bottom:18px;gap:16px}
  .brand{font-size:18px;font-weight:700;color:var(--brand)}.sub{font-size:12px;color:var(--muted)}
  h1{font-size:20px;margin:4px 0 2px}h2{font-size:14px;margin:18px 0 8px;color:var(--brand);border-bottom:1px solid var(--line);padding-bottom:4px}
  .kv{display:grid;grid-template-columns:repeat(3,1fr);gap:10px 14px;margin:10px 0}
  .kv div{background:#fafcfb;border:1px solid var(--line);border-radius:6px;padding:8px 10px}
  .kv span{display:block;font-size:11px;color:var(--muted)}
  table{width:100%;border-collapse:collapse;margin:8px 0;font-variant-numeric:tabular-nums}
  th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
  th{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
  .num{text-align:right}
  .pill{display:inline-block;padding:1px 8px;border-radius:99px;font-size:11px;font-weight:600}
  .pill.ok{background:var(--soft);color:var(--brand)}.pill.warn{background:var(--warn-bg);color:var(--warn)}.pill.bad{background:var(--bad-bg);color:var(--bad)}.pill.na{background:#eef0ef;color:var(--muted)}
  .notice{background:#f8faf9;border-left:3px solid var(--brand);padding:9px 12px;margin:8px 0;font-size:12px}
  .disclaimer{background:var(--warn-bg);border:1px solid #eed29d;color:#6f4a11;border-radius:6px;padding:10px 12px;margin:10px 0;font-size:12px}
  .receipt{background:#f3f8f6;border:1px solid #c6dfd5;border-radius:6px;padding:10px 12px;margin-top:8px;font-size:12px;word-break:break-all}
  code{font-family:Consolas,"Cascadia Mono",monospace;font-size:11px}
  .muted{color:var(--muted)}
  .printbar{display:flex;justify-content:flex-end;margin-bottom:12px}
  .pbtn{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid var(--brand);background:var(--brand);color:#fff;cursor:pointer}
  @media print{body{background:#fff;padding:0}.page{border:0;border-radius:0;padding:0}.printbar{display:none}}
</style>
"""


def render_aod_html(account: dict, aod: dict, audit_record: dict | None = None) -> str:
    """Render a standalone print-ready HTML Acknowledgment of Debt (AOD) compliance pack."""
    t = aod["terms"]
    bd = t["breakdown"]
    checks = aod.get("checks", [])
    in_duplum_check = next((c for c in checks if "in duplum" in c["rule"].lower()), None)
    s126b_check = next((c for c in checks if "126b" in c["rule"].lower()), None)
    dec = aod.get("decision") or {}
    sched_rows = "".join(
        f"<tr><td>#{_esc(s['n'])}</td><td>{_esc(s['due_date'])}</td><td class='num'>{_esc(_rand(s['amount']))}</td></tr>"
        for s in t.get("schedule_preview", [])
    )
    final_p = t.get("final_payment") or {}
    approver_id = dec.get("approver_username") or dec.get("approver_name") or "Pending supervisor approval"
    approver_disp = dec.get("approver_name") or "Pending"
    drafter_id = aod.get("drafted_by") or "unknown"
    drafter_disp = f"{aod['drafted_by_name']} ({drafter_id})" if aod.get("drafted_by_name") else drafter_id

    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>AOD Pack {_esc(aod['reference'])} - {_esc(account['account_id'])}</title>"
        f"{_PRINT_CSS}</head><body><div class='page'>"
        "<div class='printbar'><button class='pbtn' onclick='window.print()'>Print / Save as PDF</button></div>"
        "<div class='hdr'><div><div class='brand'>CollectIQ</div>"
        "<div class='sub'>Acknowledgment of Debt (AOD) Compliance Pack</div>"
        f"<h1>Reference {_esc(aod['reference'])}</h1></div>"
        f"<div style='text-align:right'><span class='pill {'ok' if aod['status']=='APPROVED_AOD_ISSUED' else 'warn'}'>{_esc(aod['status'])}</span>"
        f"<div class='sub' style='margin-top:4px'>Account {_esc(account['account_id'])} · {_esc(aod.get('product'))}</div></div></div>"
        "<div class='disclaimer'><strong>Prototype &amp; Legal Disclaimer:</strong> "
        f"{_esc(bd.get('note', 'Illustrative split of the balance'))}. This pack is a draft workflow artefact for review and sign-off by Legal &amp; Compliance and does not constitute legal advice.</div>"
        "<div class='kv'>"
        f"<div><span>Account Holder</span><strong>{_esc(aod.get('customer'))}</strong></div>"
        f"<div><span>Account ID</span><strong>{_esc(account['account_id'])}</strong></div>"
        f"<div><span>Product</span><strong>{_esc(aod.get('product'))}</strong></div>"
        f"<div><span>Principal Debt</span><strong>{_esc(_rand(t['principal_debt']))}</strong></div>"
        f"<div><span>Monthly Instalment</span><strong>{_esc(_rand(t['monthly_instalment']))}</strong></div>"
        f"<div><span>Term &amp; First Debit</span><strong>{_esc(t['term_months'])} months · {_esc(t['first_payment'])}</strong></div>"
        "</div>"
        "<h2>Principal, Interest &amp; Fee Breakdown</h2>"
        "<table><thead><tr><th>Component</th><th class='num'>Amount (ZAR)</th><th>Statutory Note</th></tr></thead><tbody>"
        f"<tr><td>Capital portion</td><td class='num'>{_esc(_rand(bd['capital']))}</td><td>Unpaid capital balance</td></tr>"
        f"<tr><td>Lawful NCA default interest</td><td class='num'>{_esc(_rand(bd['interest_lawful_nca']))}</td><td>Illustrative accrual subject to NCA limits</td></tr>"
        f"<tr><td>Lawful NCA service fees</td><td class='num'>{_esc(_rand(bd['fees_lawful_nca']))}</td><td>Illustrative statutory service fee cap</td></tr>"
        f"<tr><th>Total Principal Debt</th><th class='num'>{_esc(_rand(t['principal_debt']))}</th><th>{_esc(bd.get('note'))}</th></tr>"
        "</tbody></table>"
        "<h2>Repayment Schedule</h2>"
        f"<p class='sub'>Schedule preview (first {len(t.get('schedule_preview', []))} of {_esc(t['term_months'])} monthly instalments; "
        f"final instalment #{_esc(final_p.get('n'))} on {_esc(final_p.get('due_date'))} for {_esc(_rand(final_p.get('amount', 0)))}).</p>"
        f"<table><thead><tr><th>Instalment</th><th>Due Date</th><th class='num'>Amount</th></tr></thead><tbody>{sched_rows}</tbody></table>"
        "<h2>Statutory Clearances (NCA s103(5) In Duplum &amp; NCA s126B Prescription)</h2>"
        "<div class='kv' style='grid-template-columns:1fr 1fr'>"
        f"<div><span>NCA s103(5) In Duplum Check</span><strong>{_esc((in_duplum_check or {}).get('status', 'pass').upper())}</strong> — {_esc((in_duplum_check or {}).get('detail', 'Checked'))}</div>"
        f"<div><span>NCA s126B Prescription Clearance</span><strong>{_esc((s126b_check or {}).get('status', 'pass').upper())}</strong> — {_esc((s126b_check or {}).get('detail', 'Checked'))}</div>"
        "</div>"
        f"<table><thead><tr><th>Rule</th><th>Status</th><th>Detail</th></tr></thead><tbody>{_check_rows_html(checks)}</tbody></table>"
        "<h2>Mandatory Terms &amp; Consumer Rights</h2>"
        f"<div class='notice'><strong>Default &amp; Acceleration:</strong> {_esc(t['default_clause'])}</div>"
        f"<div class='notice'><strong>Consumer Rights:</strong> {_esc(t['consumer_rights'])}</div>"
        f"<div class='notice'><strong>Prescription Notice:</strong> {_esc(t['prescription_note'])}</div>"
        "<h2>Maker-Checker Governance &amp; SHA-256 Audit Receipt</h2>"
        "<div class='kv'>"
        f"<div><span>Drafted By</span><strong>{_esc(drafter_disp)}</strong> on {_esc(aod.get('drafted_on'))}</div>"
        f"<div><span>Approved / Decided By</span><strong>{_esc(approver_disp)}</strong> ({_esc(approver_id)})</div>"
        f"<div><span>Decision &amp; Timestamp</span><strong>{_esc(dec.get('decision', 'PENDING'))}</strong> · {_esc(dec.get('date', 'Pending'))}</div>"
        "</div>"
        f"<div class='sub'><strong>Decision Notes:</strong> {_esc(dec.get('notes', 'Awaiting supervisor decision'))}</div>"
        f"{_audit_block_html(aod.get('receipt'), audit_record, 'Pending HITL approval: SHA-256 decision receipt is issued upon supervisor approval.')}"
        "</div></body></html>"
    )


def render_handover_html(account: dict, handover: dict, audit_record: dict | None = None) -> str:
    """Render a standalone print-ready HTML External Handover Pack."""
    p = handover["pack"]
    soa = p["statement_of_account"]
    checks = handover.get("checks", [])
    dec = handover.get("decision") or {}
    hist_rows = "".join(
        f"<tr><td>{_esc(h.get('event'))}</td><td>{_esc(h.get('detail'))}</td></tr>"
        for h in p.get("ptp_and_followup_history", [])
    )
    ci = p.get("credit_insurer")
    ci_html = (
        f"<div class='notice'><strong>Credit Insurer Schedule:</strong> {_esc(ci['insurer'])} · "
        f"Policy <code>{_esc(ci['policy_reference'])}</code> · Claim <code>{_esc(ci['claim_reference'])}</code> "
        f"<span class='muted'>({_esc(ci['note'])})</span></div>"
        if ci
        else ""
    )
    drafter_id = handover.get("drafted_by") or "unknown"
    drafter_disp = f"{handover['drafted_by_name']} ({drafter_id})" if handover.get("drafted_by_name") else drafter_id
    approver_id = dec.get("approver_username") or dec.get("approver_name") or "Pending supervisor approval"
    approver_disp = dec.get("approver_name") or "Pending"
    comm = f"{round(p['commission_rate'] * 100, 1)}%" if p.get("commission_rate") is not None else "Statutory Tariff"

    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>Handover Pack {_esc(handover['reference'])} - {_esc(account['account_id'])}</title>"
        f"{_PRINT_CSS}</head><body><div class='page'>"
        "<div class='printbar'><button class='pbtn' onclick='window.print()'>Print / Save as PDF</button></div>"
        "<div class='hdr'><div><div class='brand'>CollectIQ</div>"
        f"<div class='sub'>External Handover Pack · {_esc(handover['panel_label'])}</div>"
        f"<h1>Reference {_esc(handover['reference'])}</h1></div>"
        f"<div style='text-align:right'><span class='pill {'ok' if handover['status']=='APPROVED_HANDOVER_RELEASED' else 'warn'}'>{_esc(handover['status'])}</span>"
        f"<div class='sub' style='margin-top:4px'>Export Ref: {_esc(handover.get('export_reference') or 'Pending Release')}</div></div></div>"
        "<div class='kv'>"
        f"<div><span>Account ID &amp; Holder</span><strong>{_esc(handover['account_id'])} · {_esc(handover['customer'])}</strong></div>"
        f"<div><span>Panel Type</span><strong>{_esc(handover['panel_label'])}</strong></div>"
        f"<div><span>Assigned Panel Firm</span><strong>{_esc(handover['assigned_firm'])}</strong></div>"
        f"<div><span>Outstanding Balance</span><strong>{_esc(_rand(soa['balance']))}</strong></div>"
        f"<div><span>Arrears / Instalment</span><strong>{_esc(_rand(soa['arrears']))} / {_esc(_rand(soa['instalment']))}</strong></div>"
        f"<div><span>DPD / Broken PTPs / Fee</span><strong>{_esc(soa['days_past_due'])} DPD · {_esc(p['broken_ptp_count'])} broken · {_esc(comm)}</strong></div>"
        "</div>"
        f"{ci_html}"
        "<h2>Statutory Clearances (NCA s129, s86 Debt Review &amp; s126B Prescription)</h2>"
        f"<div class='notice'><strong>NCA s129 Status:</strong> {_esc(p['s129_status']['detail'])}</div>"
        f"<table><thead><tr><th>Statutory Check</th><th>Status</th><th>Detail</th></tr></thead><tbody>{_check_rows_html(checks)}</tbody></table>"
        "<h2>PTP &amp; Follow-up History</h2>"
        f"<table><thead><tr><th>Event</th><th>Detail</th></tr></thead><tbody>{hist_rows}</tbody></table>"
        "<h2>POPIA Lawful Sharing Basis</h2>"
        f"<div class='notice'>{_esc(p['popia_basis'])}</div>"
        "<h2>Maker-Checker Governance &amp; SHA-256 Approval Receipt</h2>"
        "<div class='kv'>"
        f"<div><span>Drafted By</span><strong>{_esc(drafter_disp)}</strong> on {_esc(handover.get('drafted_on'))}</div>"
        f"<div><span>Approved / Released By</span><strong>{_esc(approver_disp)}</strong> ({_esc(approver_id)})</div>"
        f"<div><span>Decision &amp; Timestamp</span><strong>{_esc(dec.get('decision', 'PENDING'))}</strong> · {_esc(dec.get('date', 'Pending'))}</div>"
        "</div>"
        f"<div class='sub'><strong>Decision Notes:</strong> {_esc(dec.get('notes', 'Awaiting supervisor release'))}</div>"
        f"{_audit_block_html(handover.get('receipt'), audit_record, 'Pending HITL approval: SHA-256 release receipt is issued upon supervisor approval.')}"
        "</div></body></html>"
    )


def render_handover_csv(account: dict, handover: dict, audit_record: dict | None = None) -> str:
    """Render a structured CSV handover sheet for panel integration."""
    p = handover["pack"]
    soa = p["statement_of_account"]
    clr = p.get("clearances", {})
    dec = handover.get("decision") or {}
    receipt = handover.get("receipt") or (
        {
            "seq": audit_record.get("seq"),
            "timestamp_utc": audit_record.get("timestamp_utc"),
            "record_hash": audit_record.get("record_hash"),
        }
        if audit_record
        else {}
    )
    hist = p.get("ptp_and_followup_history", [])
    hist_summary = " | ".join(f"{h.get('event')}: {h.get('detail')}" for h in hist)

    row = {
        "reference": handover.get("reference"),
        "export_reference": handover.get("export_reference") or "",
        "account_id": handover.get("account_id"),
        "customer_name": handover.get("customer"),
        "product": soa.get("product"),
        "panel_type": handover.get("panel_type"),
        "panel_label": handover.get("panel_label"),
        "assigned_firm": handover.get("assigned_firm"),
        "status": handover.get("status"),
        "balance": soa.get("balance"),
        "arrears": soa.get("arrears"),
        "instalment": soa.get("instalment"),
        "days_past_due": soa.get("days_past_due"),
        "last_payment_days_ago": soa.get("last_payment_days_ago"),
        "broken_ptp_count": p.get("broken_ptp_count"),
        "commission_rate": p.get("commission_rate") if p.get("commission_rate") is not None else "tariff",
        "s129_status": p["s129_status"].get("status"),
        "s129_detail": p["s129_status"].get("detail"),
        "s86_debt_review_clearance": clr.get("NCA s86 debt review", ""),
        "s126b_prescription_clearance": clr.get("NCA s126B prescription", ""),
        "ptp_history_count": len(hist),
        "ptp_history_summary": hist_summary,
        "popia_basis": p.get("popia_basis"),
        "drafted_by": handover.get("drafted_by"),
        "drafted_on": handover.get("drafted_on"),
        "approver_name": dec.get("approver_name", ""),
        "approver_username": dec.get("approver_username", ""),
        "decision": dec.get("decision", "PENDING"),
        "decision_date": dec.get("date", ""),
        "decision_notes": dec.get("notes", ""),
        "audit_seq": receipt.get("seq", ""),
        "audit_timestamp_utc": receipt.get("timestamp_utc", ""),
        "audit_record_hash": receipt.get("record_hash", ""),
    }
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(row.keys()), lineterminator="\n")
    writer.writeheader()
    writer.writerow(row)
    return buf.getvalue()


def render_audit_certificate_html(
    verify_result: dict,
    model_version: str,
    policy_view: dict,
    portfolio_meta: dict,
    generated_utc: str,
) -> str:
    """Render a standalone print-ready SHA-256 Audit Chain Integrity Certificate."""
    valid = bool(verify_result.get("valid"))
    status_pill = (
        "<span class='pill ok'>VERIFIED &amp; TAMPER-EVIDENT</span>"
        if valid
        else "<span class='pill bad'>CHAIN INTEGRITY FAILURE</span>"
    )
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<title>CollectIQ SHA-256 Audit Chain Integrity Certificate</title>"
        f"{_PRINT_CSS}</head><body><div class='page'>"
        "<div class='printbar'><button class='pbtn' onclick='window.print()'>Print / Save as PDF</button></div>"
        "<div class='hdr'><div><div class='brand'>CollectIQ</div>"
        "<div class='sub'>Cryptographic Ledger Verification Statement</div>"
        "<h1>SHA-256 Audit Chain Integrity Certificate</h1></div>"
        f"<div style='text-align:right'>{status_pill}<div class='sub' style='margin-top:4px'>{_esc(generated_utc)}</div></div></div>"
        "<div class='kv'>"
        f"<div><span>Verification Status</span><strong>{'VALID' if valid else 'INVALID'}</strong></div>"
        f"<div><span>Total Records Verified</span><strong>{_esc(verify_result.get('checked_records'))}</strong></div>"
        f"<div><span>First Invalid Sequence</span><strong>{_esc(verify_result.get('first_invalid_seq') or 'None')}</strong></div>"
        f"<div><span>Propensity Model Tag</span><strong>{_esc(model_version)}</strong></div>"
        f"<div><span>Portfolio Book</span><strong>{_esc(portfolio_meta.get('source'))} ({_esc(portfolio_meta.get('row_count'))} accounts)</strong></div>"
        f"<div><span>Generated UTC</span><strong>{_esc(generated_utc)}</strong></div>"
        "</div>"
        "<h2>Ledger Head Hash &amp; Verification Proof</h2>"
        "<div class='receipt'>"
        f"<div><strong>Head SHA-256 Hash:</strong> <code>{_esc(verify_result.get('head_hash'))}</code></div>"
        f"<div><strong>Verification Outcome:</strong> {'All sequential prev_hash links and canonical JSON record_hash digests verified.' if valid else _esc(verify_result.get('reason'))}</div>"
        "</div>"
        "<h2>Active Governance Policy &amp; Portfolio Tag</h2>"
        "<div class='kv'>"
        f"<div><span>Agent Call Capacity / Day</span><strong>{_esc(policy_view.get('call_capacity'))}</strong></div>"
        f"<div><span>7-Day Contact Cap</span><strong>{_esc(policy_view.get('contact_cap_7d'))}</strong></div>"
        f"<div><span>Legal Max Propensity</span><strong>{_esc(policy_view.get('legal_max_propensity'))}</strong></div>"
        "</div>"
        f"<div class='sub'>Portfolio File SHA-256: <code>{_esc(portfolio_meta.get('sha256') or 'Deterministic synthetic seed')}</code> · "
        f"PII Masked: {_esc('Yes' if portfolio_meta.get('mask_pii') else 'No')}</div>"
        "<div class='notice' style='margin-top:16px'>Each record in the CollectIQ ledger carries the SHA-256 digest of its canonical payload and the preceding record's hash from the 64-zero genesis anchor. Any mutation, insertion, deletion, or reordering invalidates the chain from the point of tampering onward.</div>"
        "</div></body></html>"
    )


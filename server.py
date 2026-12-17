"""CollectIQ API + dashboard server (Python standard library only).

    python server.py            -> http://localhost:8765
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
from collections import Counter
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from collectiq import arrangements, assistant, copilot, data, engine, exports, governance, guardrails, handovers, ingest, iso_ims, model, policy as compliance, sox, tradecredit, training, underwriting
from collectiq.audit import AuditChain
from collectiq.auth import COOKIE_NAME, AuthManager
from collectiq.connectors import hub as connector_hub, sap
from collectiq.llm import OfflineProvider, get_provider
from collectiq.policy import DEFAULT_POLICY
from collectiq.storage import Storage
from collectiq.webhooks import WebhookDispatcher

ROOT = Path(__file__).parent
TEAMS_ORDER = ["Early Collections", "Customer Assist", "Digital", "Legal Prep", "Legal", "Recoveries", "Automated"]
_APP_LOCK = threading.RLock()
_APP_STATE: Platform | None = None


def _frame_ancestors() -> str:
    return os.environ.get("COLLECTIQ_FRAME_ANCESTORS", "'self'").strip() or "'self'"


class Platform:
    """Holds model, portfolio and the currently published strategy."""

    def __init__(self, n_history=4000, n_portfolio=1500, db_path: str | Path | None = None):
        self.lock = threading.RLock()
        self._n_portfolio = n_portfolio
        history = data.generate_accounts(n_history, seed=1)
        train, test = history[: int(n_history * 0.75)], history[int(n_history * 0.75):]
        self.model = model.PropensityModel().fit(train)
        self._test_scores = [self.model.predict(a) for a in test]
        self._test_labels = [a["_paid_30d"] for a in test]
        self._trained_on = len(train)
        self._tested_on = len(test)

        self.storage = Storage(db_path=db_path, lock=self.lock)
        self.audit = AuditChain(storage=self.storage, lock=self.lock)
        self.webhooks = WebhookDispatcher(storage=self.storage, lock=self.lock)
        self.underwriting = underwriting.UnderwritingManager(storage=self.storage, lock=self.lock)
        self.tradecredit = tradecredit.TradeCreditManager(storage=self.storage, lock=self.lock)
        self.governance = governance.GovernanceManager(storage=self.storage, audit=self.audit, lock=self.lock)
        self.iso = iso_ims.IsoImsManager(storage=self.storage, audit=self.audit, lock=self.lock)
        self.sox = sox.SoxEngine(storage=self.storage, audit=self.audit, lock=self.lock)
        self.dialer_state = self.storage.get_state("retail_dialer_state") or {
            "mode": "PROGRESSIVE",
            "updated_by": "system",
            "updated_at_utc": None,
        }
        self.trace_log = self.storage.get_state("retail_trace_log") or {}
        self.daily_signoffs = self.storage.get_state("desk_daily_signoffs") or []
        self.llm = get_provider()

        env_secret = os.environ.get("COLLECTIQ_AUTH_SECRET", "").strip()
        env_api_key = os.environ.get("COLLECTIQ_API_KEY", "").strip()
        saved_secret = None if env_secret else self.storage.get_state("auth_secret")
        saved_api_key = None if env_api_key else self.storage.get_state("plugin_api_key")
        self.auth = AuthManager(
            secret=env_secret or saved_secret,
            api_key=env_api_key or saved_api_key,
        )
        if not env_secret and not saved_secret:
            self.storage.set_state("auth_secret", self.auth.secret_hex)
        if not env_api_key and not saved_api_key:
            self.storage.set_state("plugin_api_key", self.auth.api_key)

        with self.lock:
            self.arrangements: dict[str, dict] = self.storage.load_arrangements()
            self.aods, self.handovers = self.storage.load_hitl_packs()
            saved_policy = self.storage.get_state("active_policy")
            self.policy = engine.merge_policy(saved_policy)
            if self.governance.is_kill_switch_engaged():
                self.policy["ai_kill_switch"] = True

            saved_meta = self.storage.get_state("custom_book_meta")
            saved_accounts = self.storage.get_state("custom_book_accounts")
            if saved_accounts and saved_meta and saved_meta.get("source") == "csv":
                self.accounts = saved_accounts
                self.portfolio_meta = saved_meta
            else:
                self.accounts = data.generate_accounts(n_portfolio, seed=2, drift=0.5, id_offset=50000)
                self.portfolio_meta = {
                    "source": "synthetic",
                    "filename": None,
                    "row_count": len(self.accounts),
                    "mask_pii": False,
                    "sha256": None,
                }
            self.synced_external: dict[str, dict] = self.storage.get_state("synced_external_accounts") or {}
            if self.synced_external:
                existing_idx = {a["account_id"]: i for i, a in enumerate(self.accounts)}
                for acc_id, ext_acc in self.synced_external.items():
                    if acc_id in existing_idx:
                        self.accounts[existing_idx[acc_id]] = ext_acc
                    else:
                        self.accounts.append(ext_acc)
            muts = self.storage.get_state("account_mutations") or {}
            for acc in self.accounts:
                if acc["account_id"] in muts:
                    acc.update(muts[acc["account_id"]])

            self._recompute_scores()
            self._recompute_trade_decisions()
            self.routed: set[str] = {
                r["account_id"]
                for r in self.audit.latest(100_000, event_type="SPECIALIST_ROUTE")
                if r.get("account_id")
            }

            if len(self.audit) > 0:
                self.boot_audit_verification = self.audit.verify()
                if not self.boot_audit_verification["valid"]:
                    print(
                        f"WARNING: audit integrity check failed on boot: {self.boot_audit_verification}",
                        file=sys.stderr,
                    )
                self.as_of = datetime.now()
                self.sim = engine.simulate(self.accounts, self.scores, self.explanations, self.as_of, self.policy)
                self.decisions = {d["account_id"]: d for d in self.sim["decisions"]}
            else:
                self.publish(self.policy, actor="system", note="Initial strategy")
                self.boot_audit_verification = self.audit.verify()

    def _recompute_scores(self) -> None:
        self.by_id = {a["account_id"]: a for a in self.accounts}
        self.scores = {a["account_id"]: self.model.predict(a) for a in self.accounts}
        self.explanations = {a["account_id"]: self.model.explain(a) for a in self.accounts}
        a = model.auc(self._test_scores, self._test_labels)
        score_vals = list(self.scores.values()) or [0.5]
        self.model_health = {
            "version": self.model.version,
            "trained_on": self._trained_on,
            "tested_on": self._tested_on,
            "auc": round(a, 3),
            "gini": round(2 * a - 1, 3),
            "psi": round(model.psi(self._test_scores, score_vals), 3),
            "calibration": model.calibration(self._test_scores, self._test_labels),
            "coefficients": self.model.coefficients(),
        }

    def _recompute_trade_decisions(self) -> None:
        with self.lock:
            tc_accounts = self.tradecredit.list_accounts()
            uw_cases = self.underwriting.list_cases()["cases"]
            uw_by_acc = {c["account_id"]: c for c in uw_cases}
            self.trade_by_id = {a["account_id"]: a for a in tc_accounts}
            self.trade_decisions = {
                a["account_id"]: tradecredit.decide_trade_account(
                    a,
                    self.model.predict(a),
                    self.model.explain(a),
                    uw_by_acc.get(a["account_id"]),
                )
                for a in tc_accounts
            }

    def _lookup_account(self, acc_id: str) -> tuple[dict | None, dict | None]:
        a = self.by_id.get(acc_id)
        if a is not None:
            return a, self.decisions.get(acc_id)
        ta = self.trade_by_id.get(acc_id)
        if ta is not None:
            return ta, self.trade_decisions.get(acc_id)
        return None, None

    def close(self) -> None:
        self.storage.close()

    def governance_runtime_ctx(self) -> dict:
        with self.lock:
            ver = self.audit.verify()
            models = self.governance.list_models()
            panels = self.governance.list_panels()
            contests = self.governance.list_contests()
            incidents = self.governance.list_incidents()
            drills = self.iso.list_drills()
            jmode = self.storage.journal_mode()
            ks = self.governance.get_kill_switch()
            return {
                "chain_valid": bool(ver["valid"]),
                "audit_records": int(ver["checked_records"]),
                "wal_ok": jmode in ("wal", "memory"),
                "model_count": len(models),
                "all_aiia_recorded": all(bool(m.get("aiia_status")) for m in models) and len(models) >= 3,
                "auc": float(self.model_health.get("auc", 0.0)),
                "gini": float(self.model_health.get("gini", 0.0)),
                "psi": float(self.model_health.get("psi", 0.0)),
                "offline_first": True,
                "panel_gate_active": True,
                "active_panels": sum(1 for p in panels if p.get("compliant")),
                "rbac_active": True,
                "user_count": len(self.auth.list_users()),
                "kill_switch_ready": True,
                "kill_switch_engaged": bool(ks["engaged"]),
                "open_contests": int(contests["open_count"]),
                "uncontained_critical_incidents": sum(
                    1 for i in incidents if i["severity"] == "CRITICAL" and i["containment_status"] not in ("CONTAINED", "RESOLVED")
                ),
                "change_log_active": True,
                "passed_drills": sum(1 for d in drills if d["status"] == "PASSED"),
                "sod_active": True,
            }

    def recompute_all_decisions(self) -> None:
        with self.lock:
            self.as_of = datetime.now()
            self.sim = engine.simulate(self.accounts, self.scores, self.explanations, self.as_of, self.policy)
            self.decisions = {d["account_id"]: d for d in self.sim["decisions"]}
            self._recompute_trade_decisions()

    def publish(self, pol: dict, actor: str, note: str):
        with self.lock:
            now = datetime.now()
            sim = engine.simulate(self.accounts, self.scores, self.explanations, now, pol)
            self.policy, self.sim, self.as_of = pol, sim, now
            self.decisions = {d["account_id"]: d for d in sim["decisions"]}
            self.storage.set_state("active_policy", pol)
            self.audit.append(
                "STRATEGY_PUBLISH",
                actor,
                {
                    "note": note,
                    "policy": _policy_view(pol),
                    "expected_net": sim["challenger"]["net"],
                    "model_version": self.model.version,
                },
            )
            for d in sim["decisions"]:
                if d["hard_stop"] and d["account_id"] not in self.routed:
                    self.routed.add(d["account_id"])
                    self.audit.append(
                        "SPECIALIST_ROUTE",
                        "rules-engine",
                        {"reason": d["hard_stop"]["reason"], "team": d["team"]},
                        account_id=d["account_id"],
                    )

    def emit_webhook(self, event_type: str, data_payload: dict, account_id: str | None = None) -> list[dict]:
        deliveries = self.webhooks.emit(event_type, data_payload)
        if deliveries:
            with self.lock:
                for dlv in deliveries:
                    self.audit.append(
                        "WEBHOOK_DELIVERED",
                        "webhook-dispatcher",
                        {
                            "delivery_id": dlv["delivery_id"],
                            "subscriber_id": dlv["subscriber_id"],
                            "event_type": dlv["event_type"],
                            "format": dlv["format"],
                            "status": dlv["status"],
                            "http_status": dlv["http_status"],
                            "payload_hash": dlv["payload_hash"],
                        },
                        account_id=account_id,
                    )
        return deliveries

    def sync_plugin_accounts(
        self,
        source: str,
        raw_accounts: list[dict],
        mask_pii: bool = True,
        payload_sha256: str = "",
        actor: str = "plugin.api",
    ) -> dict:
        mapped = sap.map_inbound_batch(source, raw_accounts, mask_pii=mask_pii)
        with self.lock:
            existing_idx = {a["account_id"]: i for i, a in enumerate(self.accounts)}
            for acc in mapped:
                aid = acc["account_id"]
                self.synced_external[aid] = acc
                if aid in existing_idx:
                    self.accounts[existing_idx[aid]] = acc
                else:
                    existing_idx[aid] = len(self.accounts)
                    self.accounts.append(acc)
            self.storage.set_state("synced_external_accounts", self.synced_external)
            self._recompute_scores()
            self._recompute_trade_decisions()
            now = datetime.now()
            self.as_of = now
            self.sim = engine.simulate(self.accounts, self.scores, self.explanations, now, self.policy)
            self.decisions = {d["account_id"]: d for d in self.sim["decisions"]}
            if self.portfolio_meta.get("source") == "csv":
                self.storage.set_state("custom_book_accounts", self.accounts)

            rec = self.audit.append(
                "PLUGIN_SYNC",
                actor,
                {
                    "source": source,
                    "account_count": len(mapped),
                    "account_ids": [a["account_id"] for a in mapped],
                    "mask_pii": bool(mask_pii),
                    "payload_sha256": payload_sha256,
                },
            )
            for acc in mapped:
                dec = self.decisions[acc["account_id"]]
                if dec["hard_stop"] and acc["account_id"] not in self.routed:
                    self.routed.add(acc["account_id"])
                    self.audit.append(
                        "SPECIALIST_ROUTE",
                        "rules-engine",
                        {"reason": dec["hard_stop"]["reason"], "team": dec["team"]},
                        account_id=acc["account_id"],
                    )

            results = []
            writebacks = []
            for acc in mapped:
                dec = self.decisions[acc["account_id"]]
                wb = sap.format_sap_writeback(acc, dec, self.model.version, rec["record_hash"])
                writebacks.append(wb)
                results.append({"account_id": acc["account_id"], "decision": dec, "sap_writeback": wb})

        self.emit_webhook(
            "PLUGIN_SYNC",
            {
                "account_id": mapped[0]["account_id"],
                "business_partner": (mapped[0].get("external_meta") or {}).get("business_partner", mapped[0]["account_id"]),
                "contract_account": (mapped[0].get("external_meta") or {}).get("contract_account", mapped[0]["account_id"]),
                "action": "PLUGIN_SYNC",
                "sha256_audit_receipt": rec["record_hash"],
                "details": {"source": source, "synced_count": len(mapped), "payload_sha256": payload_sha256},
            },
            account_id=mapped[0]["account_id"],
        )
        return {
            "ok": True,
            "source": source,
            "synced_count": len(mapped),
            "payload_sha256": payload_sha256,
            "receipt": _receipt(rec),
            "results": results,
            "sap_writeback": writebacks,
        }

    def load_custom_portfolio(self, csv_text: str, mask_pii: bool = True, actor: str = "agent.demo",
                              filename: str = "upload.csv") -> tuple[dict, dict]:
        parsed = ingest.parse_csv_book(csv_text, mask_pii=mask_pii)
        with self.lock:
            self.accounts = parsed["accounts"]
            self._recompute_scores()
            self._recompute_trade_decisions()
            now = datetime.now()
            self.as_of = now
            self.sim = engine.simulate(self.accounts, self.scores, self.explanations, now, self.policy)
            self.decisions = {d["account_id"]: d for d in self.sim["decisions"]}

            valid_ids = set(self.by_id)
            self.arrangements = {k: v for k, v in self.arrangements.items() if k in valid_ids}
            self.aods = {k: v for k, v in self.aods.items() if k in valid_ids}
            self.handovers = {k: v for k, v in self.handovers.items() if k in valid_ids}
            self.storage.delete_arrangements_not_in(valid_ids)
            self.storage.delete_hitl_packs_not_in(valid_ids)
            self.storage.delete_state("account_mutations")

            self.portfolio_meta = {
                "source": "csv",
                "filename": str(filename or "upload.csv"),
                "row_count": parsed["row_count"],
                "mask_pii": parsed["mask_pii"],
                "sha256": parsed["sha256"],
                "uploaded_at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "uploaded_by": actor,
            }
            self.storage.set_state("custom_book_meta", self.portfolio_meta)
            self.storage.set_state("custom_book_accounts", self.accounts)
            rec = self.audit.append(
                "PORTFOLIO_UPLOADED",
                actor,
                {
                    "row_count": parsed["row_count"],
                    "file_sha256": parsed["sha256"],
                    "mask_pii": parsed["mask_pii"],
                    "filename": self.portfolio_meta["filename"],
                },
            )
            self.routed = set()
            for d in self.sim["decisions"]:
                if d["hard_stop"]:
                    self.routed.add(d["account_id"])
                    self.audit.append(
                        "SPECIALIST_ROUTE",
                        "rules-engine",
                        {"reason": d["hard_stop"]["reason"], "team": d["team"]},
                        account_id=d["account_id"],
                    )
            return dict(self.portfolio_meta), rec

    def reset_portfolio(self, actor: str = "agent.demo") -> tuple[dict, dict]:
        with self.lock:
            self.accounts = data.generate_accounts(self._n_portfolio, seed=2, drift=0.5, id_offset=50000)
            self._recompute_scores()
            self._recompute_trade_decisions()
            now = datetime.now()
            self.as_of = now
            self.sim = engine.simulate(self.accounts, self.scores, self.explanations, now, self.policy)
            self.decisions = {d["account_id"]: d for d in self.sim["decisions"]}

            valid_ids = set(self.by_id)
            self.arrangements = {k: v for k, v in self.arrangements.items() if k in valid_ids}
            self.aods = {k: v for k, v in self.aods.items() if k in valid_ids}
            self.handovers = {k: v for k, v in self.handovers.items() if k in valid_ids}
            self.storage.delete_arrangements_not_in(valid_ids)
            self.storage.delete_hitl_packs_not_in(valid_ids)
            self.storage.delete_state("custom_book_accounts")
            self.storage.delete_state("synced_external_accounts")
            self.storage.delete_state("account_mutations")
            self.synced_external = {}

            self.portfolio_meta = {
                "source": "synthetic",
                "filename": None,
                "row_count": len(self.accounts),
                "mask_pii": False,
                "sha256": None,
            }
            self.storage.set_state("custom_book_meta", self.portfolio_meta)
            rec = self.audit.append(
                "PORTFOLIO_RESET",
                actor,
                {"row_count": len(self.accounts), "source": "synthetic"},
            )
            self.routed = {
                r["account_id"]
                for r in self.audit.latest(100_000, event_type="SPECIALIST_ROUTE")
                if r.get("account_id")
            }
            for d in self.sim["decisions"]:
                if d["hard_stop"] and d["account_id"] not in self.routed:
                    self.routed.add(d["account_id"])
                    self.audit.append(
                        "SPECIALIST_ROUTE",
                        "rules-engine",
                        {"reason": d["hard_stop"]["reason"], "team": d["team"]},
                        account_id=d["account_id"],
                    )
            return dict(self.portfolio_meta), rec


def _policy_view(p):
    return {"call_capacity": p["call_capacity"], "contact_cap_7d": p["contact_cap_7d"],
            "legal_max_propensity": p["legal_max_propensity"], "call_cost": p["cost"]["call"],
            "legal_cost": p["cost"]["legal"]}


def summary(pf: Platform) -> dict:
    with pf.lock:
        ds = list(pf.decisions.values())
        by_bucket = {b: {"accounts": 0, "arrears": 0.0, "avg_p": 0.0} for b in engine.BUCKETS}
        for d in ds:
            b = by_bucket[d["bucket"]]
            b["accounts"] += 1
            b["arrears"] += d["arrears"]
            b["avg_p"] += d["p_pay"]
        for b in by_bucket.values():
            b["avg_p"] = round(b["avg_p"] / b["accounts"], 3) if b["accounts"] else 0
            b["arrears"] = round(b["arrears"], 2)
        stops = Counter(d["hard_stop"]["reason"] for d in ds if d["hard_stop"])
        warn = Counter(c["rule"] for d in ds for c in d["checks"] if c["status"] in ("warn", "fail"))
        sim = pf.sim
        uw_sum = pf.underwriting.list_cases()["summary"]
        tc_ov = pf.tradecredit.build_overview(uw_sum, pf.daily_signoffs)
        tc_k = tc_ov["kpis"]
        retail_balance = round(sum(d["balance"] for d in ds), 2)
        retail_arrears = round(sum(d["arrears"] for d in ds), 2)
        return {
            "as_of": pf.as_of.isoformat(timespec="minutes"),
            "kpis": {"accounts": len(ds), "balance": retail_balance,
                     "arrears": retail_arrears,
                     "expected_collect": sim["challenger"]["collected"], "expected_net": sim["challenger"]["net"],
                     "uplift_net": sim["uplift"]["net"], "uplift_pct": sim["uplift"]["net_pct"],
                     "specialist": sum(1 for d in ds if d["hard_stop"])},
            "desks": {
                "RETAIL_NCA": {
                    "accounts": len(ds),
                    "balance": retail_balance,
                    "arrears": retail_arrears,
                    "expected_net": sim["challenger"]["net"],
                    "specialist": sum(1 for d in ds if d["hard_stop"]),
                },
                "TRADE_CREDIT": {
                    **tc_k,
                    "underwriting_total": uw_sum["total"],
                    "underwriting_escalated": uw_sum["escalated_senior_uw"],
                    "underwriting_suspended": uw_sum["limit_suspended"],
                    "underwriting_reinstatement": uw_sum["reinstatement_review"],
                    "approved_limit_exposure_zar": uw_sum["total_approved_exposure_zar"],
                },
                "COMBINED": {
                    "total_accounts": len(ds) + tc_k["active_buyers"],
                    "total_exposure_zar": round(retail_balance + tc_k["total_exposure_zar"], 2),
                    "total_arrears_zar": round(retail_arrears + tc_k["total_arrears_zar"], 2),
                    "audit_records": len(pf.audit),
                    "audit_head_hash": pf.audit.head_hash,
                },
            },
            "buckets": by_bucket,
            "strategy": {k: sim[k] for k in ("champion", "challenger", "uplift")},
            "teams": Counter(d["team"] for d in ds),
            "compliance": {"hard_stops": stops, "flags": warn},
            "model": pf.model_health,
            "policy": _policy_view(pf.policy),
            "portfolio": pf.portfolio_meta,
        }


def queue(pf: Platform, qs: dict) -> list[dict]:
    team, bucket_, q = qs.get("team", [""])[0], qs.get("bucket", [""])[0], qs.get("q", [""])[0].lower()
    desk = (qs.get("desk", ["ALL"])[0] or "ALL").strip().upper()
    if desk not in tradecredit.DESKS:
        desk = "ALL"
    limit = int(qs.get("limit", ["200"])[0])
    with pf.lock:
        pool = []
        if desk in ("ALL", "RETAIL_NCA"):
            for d in pf.decisions.values():
                pool.append({**d, "desk": d.get("desk", "RETAIL_NCA")})
        if desk in ("ALL", "TRADE_CREDIT"):
            for td in pf.trade_decisions.values():
                pool.append(dict(td))
        rows = [d for d in pool
                if (not team or d["team"] == team) and (not bucket_ or d["bucket"] == bucket_)
                and (not q or q in d["account_id"].lower() or q in d["customer_name"].lower())]
    rows.sort(key=lambda d: (d["hard_stop"] is None, d["priority"]), reverse=True)
    keep = ("account_id", "desk", "customer_name", "product", "balance", "arrears", "dpd", "bucket", "p_pay",
            "treatment", "label", "team", "uplift", "priority", "scheduled_for", "notes", "hard_stop")
    tc_extra = ("entity_type", "annual_turnover_zar", "credit_limit_zar", "insured_pct", "lifecycle_stage",
                "liaison_desk", "liaison_desk_code", "nca_threshold_flag", "nca_threshold_note",
                "underwriting_case_id", "reserve_zar", "salvage_recovered_zar", "lod_cadence", "trade_type", "currency")
    out = []
    for d in rows[:limit]:
        item = {k: d.get(k) for k in keep}
        if d.get("desk") == "TRADE_CREDIT":
            for ek in tc_extra:
                item[ek] = d.get(ek)
        out.append(item)
    return out


def _receipt(rec: dict) -> dict:
    return {"seq": rec["seq"], "record_hash": rec["record_hash"], "prev_hash": rec["prev_hash"],
            "timestamp_utc": rec["timestamp_utc"]}


def workflow(pf: Platform, acc_id: str) -> dict:
    with pf.lock:
        a, _ = pf._lookup_account(acc_id)
        score = pf.scores.get(acc_id, pf.model.predict(a))
        return {"arrangement": pf.arrangements.get(acc_id), "aod": pf.aods.get(acc_id), "handover": pf.handovers.get(acc_id),
                "panels": {k: v["label"] for k, v in handovers.PANELS.items()}, "gate": handovers.GATE_CONFIG,
                "broken_ptp": a["broken_ptp"], "p_pay": round(score, 3)}


def hitl_queue(pf: Platform) -> list[dict]:
    out = []
    with pf.lock:
        items = list(pf.aods.values()) + list(pf.handovers.values())
        valid_ids = set(pf.by_id) | set(pf.trade_by_id)
    for item in items:
        if item.get("account_id") not in valid_ids:
            continue
        if item["status"].startswith("PENDING_HITL"):
            fails = [c for c in item["checks"] if c["status"] != "pass"]
            out.append({**item, "flags": [f"{c['rule']}: {c['detail']}" for c in fails],
                        "risk": "review" if fails else "clear"})
    return out


def account_detail(pf: Platform, acc_id: str) -> dict | None:
    with pf.lock:
        a, d = pf._lookup_account(acc_id)
        if not a:
            return None
        public = {k: v for k, v in a.items() if not k.startswith("_")}
        history = [e for e in pf.audit.latest(500, account_id=acc_id)
                   if e["event_type"] in ("OUTCOME_RECORDED", "POLICY_OVERRIDE", "MITIGATION_STAGE_UPDATED",
                                          "MITIGATION_SETTLED", "UW_LIMIT_SUSPENDED", "UW_LIMIT_REINSTATED",
                                          "LIAISON_HANDOVER_LOGGED", "CLAIMS_RECON_SAVED")]
        assist = assistant.draft(a, d)
        assist["guardrail"] = guardrails.validate_assist(a, d, assist)
        if assist["message"] and not assist["guardrail"]["passed"]:
            assist["message"] = None  # never show a message the guardrails reject
        out = {"account": public, "decision": d, "assist": assist, "history": history}
        if a.get("desk") == "TRADE_CREDIT":
            out["underwriting_cases"] = pf.underwriting.find_by_account(acc_id)
        return out


def get_app_state() -> Platform:
    """Return the singleton Platform instance (used by Vercel serverless entrypoint and reusable imports)."""
    global _APP_STATE
    with _APP_LOCK:
        if Handler.pf is not None:
            _APP_STATE = Handler.pf
            return _APP_STATE
        if _APP_STATE is None:
            _APP_STATE = Platform()
            Handler.pf = _APP_STATE
        return _APP_STATE


def _external_ids(account: dict | None, acc_id: str) -> tuple[str, str]:
    ext = (account or {}).get("external_meta") or {}
    return str(ext.get("business_partner") or acc_id), str(ext.get("contract_account") or acc_id)


class Handler(BaseHTTPRequestHandler):
    pf: Platform = None  # set at startup or lazily via get_app_state()

    def _pf(self) -> Platform:
        if self.pf is None:
            self.pf = get_app_state()
        return self.pf

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", extra_headers: dict | None = None):
        raw = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", f"frame-ancestors {_frame_ancestors()}")
        for hk, hv in (extra_headers or {}).items():
            self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Security-Policy", f"frame-ancestors {_frame_ancestors()}")
        self.end_headers()

    def _send_file(self, path: Path, ctype: str):
        if not path.is_file():
            return self._send(404, {"error": "file not found: run python scripts/generate_demo_video.py"})
        size = path.stat().st_size
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            if a.isdigit():
                start = int(a)
                end = min(int(b), size - 1) if b.isdigit() else size - 1
            elif b.isdigit():
                start = max(0, size - int(b))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def _json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _resolve_session(self) -> tuple[dict | None, bool]:
        pf = self._pf()
        raw = pf.auth.extract_token(self.headers)
        if not raw:
            return None, False
        sess = pf.auth.verify_token(raw)
        if not sess:
            return None, True
        return sess, False

    def _require_role(self, session: dict | None, token_invalid: bool,
                      allowed_roles: tuple[str, ...] | None = None, mutating: bool = False,
                      account_id: str | None = None, action: str = "") -> bool:
        pf = self._pf()
        if token_invalid:
            self._send(401, {"error": "invalid or expired session token"})
            return False
        if session is None:
            if pf.auth.require_auth_enabled():
                self._send(401, {"error": "authentication required"})
                return False
            return True
        if mutating and session["role"] == "AUDITOR":
            with pf.lock:
                pf.audit.append(
                    "AUTH_DENIED",
                    session["username"],
                    {"role": session["role"], "action": action or self.path, "reason": "AUDITOR is read-only"},
                    account_id=account_id,
                )
            self._send(403, {"error": "AUDITOR role is read-only and cannot perform mutations"})
            return False
        if allowed_roles is not None and session["role"] not in allowed_roles:
            with pf.lock:
                pf.audit.append(
                    "AUTH_DENIED",
                    session["username"],
                    {"role": session["role"], "action": action or self.path, "required": list(allowed_roles)},
                    account_id=account_id,
                )
            self._send(403, {"error": f"Role {session['role']} is not permitted; requires {' or '.join(allowed_roles)}"})
            return False
        return True

    def do_GET(self):
        pf = self._pf()
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path in ("/", "/index.html", "/plugin", "/plugin/"):
            return self._send(200, (ROOT / "web" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if u.path.startswith("/docs/") and u.path.endswith(".mp4"):
            return self._send_file(ROOT / "docs" / Path(u.path).name, "video/mp4")
        if u.path == "/api/health":
            return self._send(200, {
                "status": "ok",
                "version": "1.4",
                "model": pf.model_health["version"],
                "audit_valid": pf.boot_audit_verification["valid"],
                "ai_kill_switch": pf.governance.is_kill_switch_engaged(),
            })

        session, token_invalid = self._resolve_session()
        if u.path == "/api/connectors/hub":
            if not pf.auth.verify_api_key(self.headers):
                if not self._require_role(session, token_invalid, allowed_roles=None, mutating=False):
                    return
            return self._send(200, connector_hub.get_hub_overview(pf))
        if u.path == "/api/auth/me":
            if token_invalid:
                return self._send(401, {"error": "invalid or expired session token"})
            if session:
                return self._send(200, {
                    "authenticated": True,
                    "username": session["username"],
                    "display_name": session["display_name"],
                    "role": session["role"],
                })
            if pf.auth.require_auth_enabled():
                return self._send(401, {"error": "authentication required"})
            return self._send(200, {"authenticated": False, "username": None, "display_name": None, "role": None})

        if not self._require_role(session, token_invalid, allowed_roles=None, mutating=False):
            return

        if u.path == "/api/plugin/sap/sample-payload":
            return self._send(200, sap.get_sample_sap_payloads())
        if u.path == "/api/plugin/status":
            with pf.lock:
                subs = pf.webhooks.list_subscribers(include_secret=False)
                dels = pf.webhooks.list_deliveries(limit=500)
                ext_cnt = len(pf.synced_external)
            return self._send(200, {
                "mode": "clean-core-plugin",
                "version": "1.4",
                "api_key_hint": pf.auth.api_key_hint,
                "supported_sources": list(sap.SUPPORTED_SOURCES),
                "synced_external_accounts": ext_cnt,
                "webhook_subscribers": len(subs),
                "webhook_deliveries": len(dels),
                "frame_ancestors": _frame_ancestors(),
            })
        if u.path == "/api/underwriting/cases":
            return self._send(200, pf.underwriting.list_cases())
        if u.path == "/api/tradecredit/overview":
            with pf.lock:
                uw = pf.underwriting.list_cases()
                ov = pf.tradecredit.build_overview(uw["summary"], pf.daily_signoffs)
            return self._send(200, {**ov, "underwriting": uw})
        if u.path == "/api/retail/ops":
            with pf.lock:
                ops = tradecredit.build_retail_ops(pf.accounts, pf.decisions, pf.dialer_state, pf.trace_log, pf.daily_signoffs)
                hub_paid = float(pf.storage.get_state("hub_settled_payments_zar") or 0.0)
                if hub_paid > 0:
                    tc = ops["targets_coaching"]
                    tc["monthly_cash_collected_zar"] = round(tc["monthly_cash_collected_zar"] + hub_paid, 2)
                    tc["target_attainment_pct"] = round(min(150.0, tc["monthly_cash_collected_zar"] / tc["monthly_cash_target_zar"] * 100.0), 1)
            return self._send(200, ops)

        # ---- v1.4 G.E.A.R. Governance, 7-ISO IMS & SOX 302/404/802 GET routes
        if u.path == "/api/governance/overview":
            ctx = pf.governance_runtime_ctx()
            dossier = pf.governance.build_dossier_data(pf.iso, pf.sox, ctx, connector_count=len(connector_hub.ADAPTER_ORDER))
            return self._send(200, {
                **dossier,
                "contests": pf.governance.list_contests(),
                "incidents": pf.governance.list_incidents(),
                "iso_obligations": pf.iso.get_obligations(ctx),
                "iso_dsar": pf.iso.list_dsar(),
                "iso_capa": pf.iso.list_capa(),
                "iso_risks": pf.iso.list_risks(),
                "iso_drills": pf.iso.list_drills(),
                "sox_financial_events": pf.sox.list_financial_events(limit=100),
                "sox_changes": pf.sox.list_changes(),
                "sox_uar": pf.sox.list_uar(),
            })
        if u.path == "/api/governance/models":
            return self._send(200, {"models": pf.governance.list_models()})
        if u.path == "/api/governance/panels":
            return self._send(200, {"panels": pf.governance.list_panels()})
        if u.path == "/api/governance/popia-s71/contests":
            return self._send(200, pf.governance.list_contests())
        if u.path == "/api/governance/fairness":
            actor = session["username"] if session else "auditor.api"
            with pf.lock:
                res = pf.governance.run_fairness_audit(pf.accounts, pf.decisions, pf.tradecredit.list_accounts(), actor=actor)
                rec = res.pop("audit_record")
            return self._send(200, {**res, "receipt": _receipt(rec)})
        if u.path == "/api/governance/incidents":
            return self._send(200, {"incidents": pf.governance.list_incidents()})
        if u.path == "/api/governance/anchor-export":
            return self._send(200, pf.governance.build_anchor_receipt())
        if u.path == "/api/governance/dossier":
            fmt = (qs.get("format", ["html"])[0] or "html").strip().lower()
            ctx = pf.governance_runtime_ctx()
            dossier = pf.governance.build_dossier_data(pf.iso, pf.sox, ctx, connector_count=len(connector_hub.ADAPTER_ORDER))
            if fmt == "json":
                return self._send(200, dossier)
            html_doc = pf.governance.render_dossier_html(dossier)
            disp = "attachment" if qs.get("download", [""])[0] in ("1", "true", "yes") else "inline"
            return self._send(
                200,
                html_doc.encode("utf-8"),
                "text/html; charset=utf-8",
                extra_headers={"Content-Disposition": f'{disp}; filename="CollectIQ_v1.4_Assurance_Dossier.html"'},
            )
        if u.path == "/api/governance/iso/summary":
            return self._send(200, pf.iso.get_summary(pf.governance_runtime_ctx()))
        if u.path == "/api/governance/iso/soa":
            return self._send(200, pf.iso.get_iso_soa(pf.governance_runtime_ctx()))
        if u.path == "/api/governance/iso/dsar":
            return self._send(200, {"dsar_requests": pf.iso.list_dsar()})
        if u.path == "/api/governance/iso/capa":
            return self._send(200, {"capa_items": pf.iso.list_capa()})
        if u.path == "/api/governance/iso/risks":
            return self._send(200, {"risks": pf.iso.list_risks()})
        if u.path == "/api/governance/iso/bcms/drills":
            return self._send(200, {"drills": pf.iso.list_drills()})
        if u.path == "/api/governance/iso/obligations":
            return self._send(200, {"obligations": pf.iso.get_obligations(pf.governance_runtime_ctx())})
        if u.path == "/api/governance/sox/summary":
            return self._send(200, pf.sox.get_summary(chain_valid=pf.audit.verify()["valid"]))
        if u.path == "/api/governance/sox/sod-matrix":
            return self._send(200, pf.sox.get_sod_matrix())
        if u.path == "/api/governance/sox/financial-events":
            lim = int(qs.get("limit", ["100"])[0])
            pk = qs.get("period", [None])[0]
            return self._send(200, {"events": pf.sox.list_financial_events(limit=lim, period_key=pk)})
        if u.path == "/api/governance/sox/periods":
            return self._send(200, {"periods": pf.sox.list_periods()})
        if u.path == "/api/governance/sox/changes":
            return self._send(200, {"changes": pf.sox.list_changes()})
        if u.path == "/api/governance/sox/uar":
            return self._send(200, {"reviews": pf.sox.list_uar(), "active_users": pf.auth.list_users(), "api_key_hint": pf.auth.api_key_hint})
        if u.path == "/api/governance/sox/attestations":
            return self._send(200, {"attestations": pf.sox.list_attestations()})
        if u.path == "/api/plugin/webhooks":
            return self._send(200, pf.webhooks.list_subscribers(include_secret=False))
        if u.path == "/api/plugin/webhooks/deliveries":
            lim = int(qs.get("limit", ["50"])[0])
            return self._send(
                200,
                pf.webhooks.list_deliveries(
                    limit=lim,
                    subscriber_id=qs.get("subscriber_id", [None])[0],
                    event_type=qs.get("event_type", [None])[0],
                ),
            )

        if u.path == "/api/summary":
            return self._send(200, summary(pf))
        if u.path == "/api/portfolio/template.csv":
            csv_bytes = ingest.generate_template_csv().encode("utf-8")
            return self._send(
                200,
                csv_bytes,
                "text/csv; charset=utf-8",
                extra_headers={"Content-Disposition": 'attachment; filename="collectiq_portfolio_template.csv"'},
            )
        if u.path == "/api/queue":
            return self._send(200, queue(pf, qs))
        parts = u.path.strip("/").split("/")
        if len(parts) == 5 and parts[:2] == ["api", "account"] and parts[3] in ("aod", "handover") and parts[4] == "export":
            acc_id, kind = parts[2], parts[3]
            safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", acc_id)
            if kind == "aod":
                with pf.lock:
                    acc = pf.by_id.get(acc_id)
                    aod = pf.aods.get(acc_id)
                    if not acc or not aod:
                        return self._send(404, {"error": "AOD pack not found on this account"})
                    audit_rec = next(iter(pf.audit.latest(1, event_type="AOD_HITL_DECISION", account_id=acc_id)), None)
                    html_doc = exports.render_aod_html(acc, aod, audit_rec)
                return self._send(
                    200,
                    html_doc.encode("utf-8"),
                    "text/html; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="AOD_{safe_id}.html"'},
                )
            fmt = (qs.get("format", ["html"])[0] or "html").strip().lower()
            if fmt not in ("html", "csv"):
                return self._send(400, {"error": "format must be 'html' or 'csv'"})
            with pf.lock:
                acc = pf.by_id.get(acc_id)
                ho = pf.handovers.get(acc_id)
                if not acc or not ho:
                    return self._send(404, {"error": "handover pack not found on this account"})
                audit_rec = next(iter(pf.audit.latest(1, event_type="HANDOVER_HITL_DECISION", account_id=acc_id)), None)
                if fmt == "csv":
                    csv_doc = exports.render_handover_csv(acc, ho, audit_rec)
                    return self._send(
                        200,
                        csv_doc.encode("utf-8"),
                        "text/csv; charset=utf-8",
                        extra_headers={"Content-Disposition": f'attachment; filename="HANDOVER_{safe_id}.csv"'},
                    )
                html_doc = exports.render_handover_html(acc, ho, audit_rec)
                return self._send(
                    200,
                    html_doc.encode("utf-8"),
                    "text/html; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="HANDOVER_{safe_id}.html"'},
                )
        if u.path.startswith("/api/account/") and u.path.endswith("/workflow"):
            acc_id = u.path.split("/")[3]
            return self._send(200, workflow(pf, acc_id)) if (acc_id in pf.by_id or acc_id in pf.trade_by_id) else self._send(404, {"error": "not found"})
        if u.path == "/api/hitl/queue":
            return self._send(200, hitl_queue(pf))
        if u.path.startswith("/api/account/"):
            d = account_detail(pf, u.path.rsplit("/", 1)[-1])
            return self._send(200, d) if d else self._send(404, {"error": "not found"})
        if u.path == "/api/audit":
            return self._send(200, pf.audit.latest(int(qs.get("limit", ["100"])[0])))
        if u.path == "/api/audit/verify":
            return self._send(200, pf.audit.verify())
        if u.path == "/api/audit/certificate":
            with pf.lock:
                verify_res = pf.audit.verify()
                gen_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                cert_html = exports.render_audit_certificate_html(
                    verify_res,
                    pf.model_health["version"],
                    _policy_view(pf.policy),
                    pf.portfolio_meta,
                    gen_utc,
                )
            return self._send(
                200,
                cert_html.encode("utf-8"),
                "text/html; charset=utf-8",
                extra_headers={"Content-Disposition": 'attachment; filename="CollectIQ_Audit_Integrity_Certificate.html"'},
            )
        if u.path == "/api/training/scenarios":
            return self._send(200, training.public_scenarios())
        if u.path == "/api/genai/status":
            ks = pf.governance.is_kill_switch_engaged()
            p = OfflineProvider() if ks else pf.llm
            return self._send(200, {"provider": p.name, "model": p.model, "ai_kill_switch": ks,
                                    "note": "Emergency AI Kill Switch engaged (deterministic rules only)" if ks else (getattr(p, "unavailable_reason", None) or getattr(p, "last_error", None))})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        pf = self._pf()
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        raw_bytes = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        session, token_invalid = self._resolve_session()

        if u.path == "/api/plugin/sync":
            if not pf.auth.verify_api_key(self.headers):
                with pf.lock:
                    pf.audit.append("AUTH_DENIED", "plugin.api", {"action": "plugin/sync", "reason": "invalid or missing X-CollectIQ-API-Key"})
                return self._send(401, {"error": "valid X-CollectIQ-API-Key header is required"})
            try:
                body = json.loads(raw_bytes or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "invalid JSON"})
            payload_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            try:
                res = pf.sync_plugin_accounts(
                    source=str(body.get("source", "")),
                    raw_accounts=body.get("accounts"),
                    mask_pii=bool(body.get("mask_pii", True)),
                    payload_sha256=payload_sha256,
                    actor=str(body.get("actor") or "plugin.api"),
                )
            except sap.ConnectorError as e:
                return self._send(400, {"error": str(e), "errors": e.errors})
            return self._send(200, res)

        if u.path == "/api/portfolio/upload":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="portfolio/upload"):
                return
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype or (raw_bytes.lstrip().startswith(b"{") and "text/csv" not in ctype):
                try:
                    body = json.loads(raw_bytes or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, {"error": "invalid JSON"})
                csv_text = str(body.get("csv_text", ""))
                mask_pii = bool(body.get("mask_pii", True))
                filename = str(body.get("filename") or "upload.csv")
            else:
                csv_text = raw_bytes.decode("utf-8", errors="replace")
                mask_raw = (qs.get("mask_pii", ["true"])[0] or "true").strip().lower()
                mask_pii = mask_raw not in ("false", "0", "no")
                filename = str(qs.get("filename", ["upload.csv"])[0] or "upload.csv")
            actor = session["username"] if session else "agent.demo"
            try:
                meta, rec = pf.load_custom_portfolio(csv_text, mask_pii=mask_pii, actor=actor, filename=filename)
            except ingest.IngestError as e:
                return self._send(400, {"error": str(e), "errors": e.errors})
            return self._send(200, {"ok": True, "portfolio": meta, "summary": summary(pf), "receipt": _receipt(rec)})

        try:
            body = json.loads(raw_bytes or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "invalid JSON"})

        if u.path == "/api/plugin/sap/demo-sync":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="plugin/sap/demo-sync"):
                return
            actor = session["username"] if session else "demo.plugin"
            src = str(body.get("source") or "sap_fica").strip().lower()
            samples = sap.get_sample_sap_payloads()
            sample = samples.get(src) or samples["sap_fica"]
            if not pf.webhooks.list_subscribers():
                pf.webhooks.register_subscriber(
                    name="SAP Integration Suite (Demo Dry-Run)",
                    target_url="https://sap-integration.local/odata/collectiq/events",
                    events=["HITL_APPROVED", "HITL_REJECTED", "CONDUCT_SIGNAL", "DISPUTE_DETECTED", "PTP_CREATED",
                            "ESCALATE_REVIEW", "PLUGIN_SYNC", "UNDERWRITING_LIMIT_ALERT", "UW_LIMIT_SUSPENDED",
                            "UW_LIMIT_REINSTATED", "RESERVE_ADJUSTED", "MITIGATION_SETTLED"],
                    fmt="sap_odata",
                    dry_run=True,
                    created_by=actor,
                )
            sample_bytes = json.dumps(sample, sort_keys=True).encode("utf-8")
            res = pf.sync_plugin_accounts(
                source=sample["source"],
                raw_accounts=sample["accounts"],
                mask_pii=bool(sample.get("mask_pii", True)),
                payload_sha256=hashlib.sha256(sample_bytes).hexdigest(),
                actor=actor,
            )
            return self._send(200, res)

        if u.path == "/api/plugin/webhooks":
            api_key_ok = pf.auth.verify_api_key(self.headers)
            if not api_key_ok:
                if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="plugin/webhooks"):
                    return
            actor = "plugin.api" if api_key_ok else (session["username"] if session else str(body.get("actor") or "approver.demo"))
            try:
                sub = pf.webhooks.register_subscriber(
                    name=body.get("name", ""),
                    target_url=body.get("target_url", ""),
                    events=body.get("events", []),
                    fmt=body.get("format", "generic"),
                    secret=body.get("secret"),
                    dry_run=bool(body.get("dry_run", True)),
                    active=bool(body.get("active", True)),
                    created_by=actor,
                )
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            with pf.lock:
                rec = pf.audit.append(
                    "WEBHOOK_REGISTERED",
                    actor,
                    {
                        "subscriber_id": sub["id"],
                        "name": sub["name"],
                        "format": sub["format"],
                        "events": sub["events"],
                        "dry_run": sub["dry_run"],
                    },
                )
            return self._send(200, {"ok": True, "subscriber": sub, "receipt": _receipt(rec)})

        if u.path == "/api/portfolio/reset":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="portfolio/reset"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            meta, rec = pf.reset_portfolio(actor=actor)
            return self._send(200, {"ok": True, "portfolio": meta, "summary": summary(pf), "receipt": _receipt(rec)})

        if u.path == "/api/auth/login":
            res = pf.auth.authenticate(body.get("username", ""), body.get("password", ""))
            if not res:
                return self._send(401, {"error": "invalid username or password"})
            with pf.lock:
                pf.audit.append("AUTH_LOGIN", res["username"], {"role": res["role"]})
            cookie = f"{COOKIE_NAME}={res['token']}; HttpOnly; SameSite=Lax; Path=/"
            return self._send(200, res, extra_headers={"Set-Cookie": cookie})

        if u.path == "/api/auth/logout":
            raw = pf.auth.extract_token(self.headers)
            sess = pf.auth.verify_token(raw, ignore_expiry=True) if raw else None
            if raw:
                pf.auth.revoke_token(raw)
            if sess:
                with pf.lock:
                    pf.audit.append("AUTH_LOGOUT", sess["username"], {"role": sess["role"]})
            cookie = f"{COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
            return self._send(200, {"ok": True}, extra_headers={"Set-Cookie": cookie})

        if u.path == "/api/simulate":
            if not self._require_role(session, token_invalid, allowed_roles=None, mutating=False):
                return
            pol = engine.merge_policy(body)
            with pf.lock:
                sim = engine.simulate(pf.accounts, pf.scores, pf.explanations, datetime.now(), pol)
            return self._send(200, {k: sim[k] for k in ("champion", "challenger", "uplift")} | {"policy": _policy_view(pol)})
        if u.path == "/api/strategy/publish":
            if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="strategy/publish"):
                return
            pol = engine.merge_policy(body.get("policy"))
            if pf.governance.is_kill_switch_engaged():
                pol["ai_kill_switch"] = True
            actor = session["username"] if session else body.get("actor", "strategy.manager")
            req_by = str(body.get("requested_by") or "").strip()
            if req_by and req_by.lower() == actor.lower():
                with pf.lock:
                    pf.sox.record_sod_violation(actor, "strategy/publish", "requested_by equals approved_by on strategy publish")
                return self._send(403, {"error": "Maker-checker violation (SOX-CHG-01): approver cannot publish their own requested policy change"})
            before_view = _policy_view(pf.policy)
            pf.publish(pol, actor=actor, note=body.get("note", "Published from simulator"))
            with pf.lock:
                pf.sox.record_change(
                    {
                        "change_ticket_id": body.get("change_ticket_id") or f"CHG-POL-{len(pf.audit)}",
                        "category": "STRATEGY_POLICY",
                        "summary": str(body.get("note") or "Published from strategy simulator"),
                        "before": before_view,
                        "after": _policy_view(pol),
                        "requested_by": req_by or "strategy-lab-operator",
                        "approved_by": actor,
                    },
                    actor=actor,
                    enforce_distinct=bool(req_by),
                    log_audit=False,
                )
            return self._send(200, {"ok": True, "policy": _policy_view(pol)})
        if u.path.startswith("/api/account/") and "/copilot/" in u.path:
            acc_id, feature = u.path.split("/")[3], u.path.rsplit("/", 1)[-1]
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True,
                                      account_id=acc_id, action=f"copilot/{feature}"):
                return
            with pf.lock:
                a, d = pf._lookup_account(acc_id)
                if not a:
                    return self._send(404, {"error": "not found"})
                transcript = [t for t in body.get("transcript", []) if isinstance(t, dict)][-40:]
                ks_on = pf.governance.is_kill_switch_engaged()
                active_llm = OfflineProvider() if ks_on else pf.llm
                if feature == "brief":
                    out = copilot.brief(a, d, active_llm)
                elif feature == "suggest":
                    utterance = str(body.get("utterance", "")).strip()[:2000]
                    if not utterance:
                        return self._send(400, {"error": "utterance is required"})
                    out = copilot.suggest(a, d, transcript, utterance, active_llm)
                elif feature == "wrapup":
                    out = copilot.wrap_up(a, d, transcript, str(body.get("notes", ""))[:4000], active_llm)
                elif feature == "message":
                    out = copilot.message(a, d, active_llm)
                else:
                    return self._send(404, {"error": "unknown copilot feature"})
                if ks_on:
                    out["source"] = "offline"
                    out["delivery_path"] = "kill_switch_offline_fallback"
                    out["kill_switch_engaged"] = True
                g = out.get("guardrail", {})
                actor = session["username"] if session else body.get("agent", "agent.demo")
                audit_rec = pf.audit.append(
                    "COPILOT_CALL",
                    actor,
                    {
                        "feature": feature,
                        "source": out["source"],
                        "model": active_llm.model,
                        "kill_switch_engaged": ks_on,
                        "delivery_path": out.get("delivery_path", "offline_passed"),
                        "blocked_rules": out.get("blocked_rules", []),
                        "guardrail_violations": g.get("violations", []) + out.get("model_violations", []),
                        "signals": [s["signal"] for s in out.get("signals", [])],
                    },
                    account_id=acc_id,
                )
                sig_names = [s["signal"] for s in out.get("signals", [])]
                bp, ca = _external_ids(a, acc_id)
            if feature == "suggest" and sig_names:
                wh_payload = {
                    "account_id": acc_id,
                    "business_partner": bp,
                    "contract_account": ca,
                    "action": "CONDUCT_SIGNAL",
                    "sha256_audit_receipt": audit_rec["record_hash"],
                    "details": {
                        "signals": sig_names,
                        "intent": out.get("intent"),
                        "delivery_path": out.get("delivery_path"),
                    },
                }
                pf.emit_webhook("CONDUCT_SIGNAL", wh_payload, account_id=acc_id)
                if "dispute" in sig_names:
                    pf.emit_webhook("DISPUTE_DETECTED", {**wh_payload, "action": "DISPUTE_DETECTED"}, account_id=acc_id)
            return self._send(200, out)
        if u.path.startswith("/api/account/") and u.path.endswith("/outcome"):
            acc_id = u.path.split("/")[3]
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True,
                                      account_id=acc_id, action="outcome"):
                return
            with pf.lock:
                acc_obj, dec_obj = pf._lookup_account(acc_id)
                if not acc_obj:
                    return self._send(404, {"error": "not found"})
                allowed = {"PTP", "PAID", "RPC_NO_PTP", "NO_CONTACT", "DISPUTE", "HARDSHIP", "OVERRIDE"}
                if body.get("outcome") not in allowed:
                    return self._send(400, {"error": f"outcome must be one of {sorted(allowed)}"})
                if session:
                    actor = session["username"]
                elif "actor" in body:
                    actor = str(body.get("actor") or "").strip()
                elif "agent" in body:
                    actor = str(body.get("agent") or "").strip()
                else:
                    actor = "agent.demo"

                note = str(body.get("note", ""))[:500]
                if body["outcome"] == "OVERRIDE":
                    if not note.strip():
                        return self._send(400, {"error": "OVERRIDE requires a non-empty note"})
                    if not actor:
                        return self._send(400, {"error": "OVERRIDE requires a non-empty actor"})
                    verdict = compliance.evaluate(acc_obj, date.today(), pf.policy)
                    if verdict["hard_stop"]:
                        rec = pf.audit.append(
                            "OVERRIDE_BLOCKED",
                            actor,
                            {
                                "outcome": "OVERRIDE",
                                "note": note.strip(),
                                "reason": verdict["hard_stop"]["reason"],
                                "team": verdict["hard_stop"]["team"],
                                "recommended": dec_obj["treatment"],
                            },
                            account_id=acc_id,
                        )
                        return self._send(
                            409,
                            {
                                "error": f"Statutory hard stop cannot be overridden: {verdict['hard_stop']['reason']}",
                                "blocked": True,
                                "hard_stop": verdict["hard_stop"],
                                "checks": verdict["checks"],
                                "receipt": _receipt(rec),
                            },
                        )

                if body["outcome"] == "PAID" and sox.extract_period_key(body):
                    try:
                        pf.sox.check_period_open(body, actor or "agent.demo", f"outcome/PAID/{acc_id}", account_id=acc_id)
                    except sox.PeriodSealedError as e:
                        return self._send(409, {"error": str(e), "code": "PERIOD_SEALED_SOX", "period_key": e.period_key, "blocked": True})

                rec = pf.audit.append("POLICY_OVERRIDE" if body["outcome"] == "OVERRIDE" else "OUTCOME_RECORDED",
                                      actor or "agent.demo",
                                      {"outcome": body["outcome"], "amount": body.get("amount"),
                                       "note": note,
                                       "recommended": dec_obj["treatment"]}, account_id=acc_id)
                return self._send(200, {"ok": True, "seq": rec["seq"], "record_hash": rec["record_hash"]})
        parts = u.path.strip("/").split("/")
        if u.path == "/api/underwriting/cases":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="underwriting/create"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            try:
                with pf.lock:
                    case = pf.underwriting.create_case(body, actor=actor)
                    pf.tradecredit.ensure_account(
                        case["account_id"],
                        case["buyer_name"],
                        case["entity_type"],
                        case["annual_turnover_zar"],
                        case["requested_limit_zar"],
                        case["insured_pct"],
                        case["case_id"],
                    )
                    pf._recompute_trade_decisions()
                    rec = pf.audit.append(
                        "UW_CASE_CREATED",
                        actor,
                        {
                            "case_id": case["case_id"],
                            "buyer_name": case["buyer_name"],
                            "requested_limit_zar": case["requested_limit_zar"],
                            "status": case["status"],
                            "escalation_required": case["escalation_required"],
                            "escalation_reasons": case["escalation_reasons"],
                        },
                        account_id=case["account_id"],
                    )
                    if case["escalation_required"]:
                        rec = pf.audit.append(
                            "UW_ESCALATED",
                            actor,
                            {
                                "case_id": case["case_id"],
                                "buyer_name": case["buyer_name"],
                                "reasons": case["escalation_reasons"],
                            },
                            account_id=case["account_id"],
                        )
            except underwriting.UnderwritingError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"ok": True, "case": case, "receipt": _receipt(rec)})

        if len(parts) == 5 and parts[:3] == ["api", "underwriting", "cases"] and parts[4] == "sop":
            case_id = parts[3]
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="underwriting/sop"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            try:
                with pf.lock:
                    case = pf.underwriting.update_sop(
                        case_id,
                        body.get("sop_checklist") if "sop_checklist" in body else body.get("checklist"),
                        body.get("underwriter_notes") if "underwriter_notes" in body else None,
                        actor=actor,
                    )
                    pf._recompute_trade_decisions()
                    rec = pf.audit.append(
                        "UW_SOP_UPDATED",
                        actor,
                        {
                            "case_id": case["case_id"],
                            "sop_completion_pct": case["sop_completion_pct"],
                            "escalation_required": case["escalation_required"],
                            "status": case["status"],
                            "escalation_reasons": case["escalation_reasons"],
                        },
                        account_id=case["account_id"],
                    )
            except KeyError:
                return self._send(404, {"error": "underwriting case not found"})
            except underwriting.UnderwritingError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"ok": True, "case": case, "receipt": _receipt(rec)})

        if len(parts) == 5 and parts[:3] == ["api", "underwriting", "cases"] and parts[4] == "decision":
            case_id = parts[3]
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="underwriting/decision"):
                return
            actor = session["username"] if session else str(body.get("actor") or body.get("approver_name") or "approver.demo")
            actor_role = session["role"] if session else body.get("role")
            wh_to_emit: list[tuple[str, dict]] = []
            try:
                with pf.lock:
                    prev_case = pf.storage.get_underwriting_case(case_id)
                    prev_lim = float((prev_case or {}).get("approved_limit_zar") or 0.0)
                    pk = pf.sox.check_period_open(body, actor, f"underwriting/decision/{case_id}", account_id=(prev_case or {}).get("account_id"))
                    case, audit_event = pf.underwriting.record_decision(
                        case_id,
                        str(body.get("decision") or ""),
                        actor=actor,
                        actor_role=actor_role,
                        notes=str(body.get("notes") or ""),
                        approved_limit_zar=body.get("approved_limit_zar"),
                    )
                    acc_id = case["account_id"]
                    if audit_event == "UW_LIMIT_REINSTATED":
                        ta = pf.tradecredit.get_account(acc_id)
                        if ta:
                            pf.tradecredit.ensure_account(
                                acc_id,
                                case["buyer_name"],
                                case["entity_type"],
                                case["annual_turnover_zar"],
                                case["approved_limit_zar"],
                                case["insured_pct"],
                                case["case_id"],
                            )
                            pf.tradecredit.update_mitigation_stage(
                                acc_id,
                                "COURTESY_CALL",
                                notes=f"Credit limit reinstated to R{case['approved_limit_zar']:,.0f} by {actor}; policyholder notified.",
                                actor=actor,
                            )
                    pf._recompute_trade_decisions()
                    rec = pf.audit.append(
                        audit_event,
                        actor,
                        {
                            "case_id": case["case_id"],
                            "buyer_name": case["buyer_name"],
                            "decision": str(body.get("decision") or "").upper(),
                            "status": case["status"],
                            "approved_limit_zar": case["approved_limit_zar"],
                            "notes": str(body.get("notes") or "")[:300],
                        },
                        account_id=acc_id,
                    )
                    if float(case.get("approved_limit_zar") or 0.0) != prev_lim:
                        pf.sox.record_financial_event(
                            control_id="SOX-AR-01",
                            accounting_period=pk,
                            account_id=acc_id,
                            event_type=f"UW_LIMIT_{str(body.get('decision') or '').upper()}",
                            before_value_zar=prev_lim,
                            after_value_zar=float(case.get("approved_limit_zar") or 0.0),
                            maker_id=case.get("reviewed_by") or actor,
                            checker_id=actor,
                            reason_code=case["case_id"],
                            audit_seq=rec["seq"],
                        )
                    if audit_event == "UW_LIMIT_REINSTATED":
                        wh_to_emit.append(("UW_LIMIT_REINSTATED", {
                            "account_id": acc_id,
                            "business_partner": acc_id,
                            "contract_account": case["case_id"],
                            "action": "UW_LIMIT_REINSTATED",
                            "panel_type": "TRADE_CREDIT_UNDERWRITING",
                            "approver_id": actor,
                            "sha256_audit_receipt": rec["record_hash"],
                            "details": {
                                "case_id": case["case_id"],
                                "buyer_name": case["buyer_name"],
                                "approved_limit_zar": case["approved_limit_zar"],
                                "policyholder_notified": True,
                            },
                        }))
                    elif audit_event == "UW_LIMIT_SUSPENDED":
                        wh_payload = {
                            "account_id": acc_id,
                            "business_partner": acc_id,
                            "contract_account": case["case_id"],
                            "action": "UNDERWRITING_LIMIT_ALERT",
                            "panel_type": "TRADE_CREDIT_UNDERWRITING",
                            "approver_id": actor,
                            "sha256_audit_receipt": rec["record_hash"],
                            "details": {
                                "case_id": case["case_id"],
                                "buyer_name": case["buyer_name"],
                                "status": "LIMIT_SUSPENDED",
                                "notes": str(body.get("notes") or "")[:300],
                            },
                        }
                        wh_to_emit.append(("UNDERWRITING_LIMIT_ALERT", wh_payload))
                        wh_to_emit.append(("UW_LIMIT_SUSPENDED", {**wh_payload, "action": "UW_LIMIT_SUSPENDED"}))
            except sox.PeriodSealedError as e:
                return self._send(409, {"error": str(e), "code": "PERIOD_SEALED_SOX", "period_key": e.period_key, "blocked": True})
            except KeyError:
                return self._send(404, {"error": "underwriting case not found"})
            except (underwriting.UnderwritingAuthError, underwriting.UnderwritingMakerCheckerError) as e:
                with pf.lock:
                    pf.audit.append(
                        "AUTH_DENIED",
                        actor,
                        {"action": f"underwriting/decision/{case_id}", "reason": str(e)},
                    )
                    if isinstance(e, underwriting.UnderwritingMakerCheckerError):
                        pf.sox.record_sod_violation(actor, f"underwriting/decision/{case_id}", str(e))
                return self._send(403, {"error": str(e)})
            except underwriting.UnderwritingError as e:
                return self._send(400, {"error": str(e)})
            for ev_name, ev_data in wh_to_emit:
                pf.emit_webhook(ev_name, ev_data, account_id=case["account_id"])
            return self._send(200, {"ok": True, "case": case, "audit_event": audit_event, "receipt": _receipt(rec)})

        if len(parts) == 5 and parts[:2] == ["api", "account"] and parts[3] == "mitigation" and parts[4] in ("stage", "settle"):
            acc_id, sub_act = parts[2], parts[4]
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True,
                                      account_id=acc_id, action=f"mitigation/{sub_act}"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            wh_to_emit: list[tuple[str, dict]] = []
            try:
                if sub_act == "stage":
                    stage = str(body.get("stage") or "").strip().upper()
                    with pf.lock:
                        prev_ta = pf.tradecredit.get_account(acc_id)
                        prev_res = float((prev_ta or {}).get("reserve_zar") or 0.0)
                        pk = pf.sox.check_period_open(body, actor, f"mitigation/stage/{acc_id}", account_id=acc_id)
                        acc = pf.tradecredit.update_mitigation_stage(
                            acc_id,
                            stage,
                            notes=str(body.get("notes") or ""),
                            actor=actor,
                            broken_promise=bool(body.get("broken_promise", False)),
                        )
                        rec = pf.audit.append(
                            "MITIGATION_STAGE_UPDATED",
                            actor,
                            {"stage": acc["lifecycle_stage"], "lod_cadence": acc["lod_cadence"], "reserve_zar": acc["reserve_zar"],
                             "notes": acc["mitigation_status"][:300]},
                            account_id=acc_id,
                        )
                        if float(acc.get("reserve_zar") or 0.0) != prev_res:
                            pf.sox.record_financial_event(
                                control_id="SOX-RES-01",
                                accounting_period=pk,
                                account_id=acc_id,
                                event_type="RESERVE_ADJUSTMENT",
                                before_value_zar=prev_res,
                                after_value_zar=float(acc.get("reserve_zar") or 0.0),
                                maker_id=actor,
                                reason_code=stage,
                                audit_seq=rec["seq"],
                            )
                        suspended_cases = []
                        if acc["lifecycle_stage"] in ("MITIGATION_PRE_CLAIM", "CLAIMS_RECON"):
                            reason = f"Buyer entered {acc['lifecycle_stage']} ({acc['lod_cadence']}); credit limit suspended pending mitigation/claim resolution."
                            suspended_cases = pf.underwriting.suspend_for_account(acc_id, reason, actor=actor)
                            for sc in suspended_cases:
                                srec = pf.audit.append(
                                    "UW_LIMIT_SUSPENDED",
                                    actor,
                                    {"case_id": sc["case_id"], "buyer_name": sc["buyer_name"], "trigger": acc["lifecycle_stage"],
                                     "reserve_zar": acc["reserve_zar"]},
                                    account_id=acc_id,
                                )
                                wh_data = {
                                    "account_id": acc_id,
                                    "business_partner": acc_id,
                                    "contract_account": sc["case_id"],
                                    "action": "UNDERWRITING_LIMIT_ALERT",
                                    "panel_type": "TRADE_CREDIT_MITIGATION",
                                    "approver_id": actor,
                                    "sha256_audit_receipt": srec["record_hash"],
                                    "details": {"case_id": sc["case_id"], "status": "LIMIT_SUSPENDED", "trigger": acc["lifecycle_stage"]},
                                }
                                wh_to_emit.append(("UNDERWRITING_LIMIT_ALERT", wh_data))
                                wh_to_emit.append(("UW_LIMIT_SUSPENDED", {**wh_data, "action": "UW_LIMIT_SUSPENDED"}))
                        pf._recompute_trade_decisions()
                    for ev_name, ev_data in wh_to_emit:
                        pf.emit_webhook(ev_name, ev_data, account_id=acc_id)
                    return self._send(200, {"ok": True, "account": acc, "suspended_cases": suspended_cases, "receipt": _receipt(rec)})
                else:
                    with pf.lock:
                        pk = pf.sox.check_period_open(body, actor, f"mitigation/settle/{acc_id}", account_id=acc_id)
                        res = pf.tradecredit.settle_mitigation(
                            acc_id,
                            settlement_amount_zar=body.get("settlement_amount_zar"),
                            notes=str(body.get("notes") or ""),
                            release_reserve=bool(body.get("release_reserve", True)),
                            actor=actor,
                        )
                        rec = pf.audit.append(
                            "MITIGATION_SETTLED",
                            actor,
                            {
                                "settlement_amount_zar": res["settlement_amount_zar"],
                                "previous_reserve_zar": res["previous_reserve_zar"],
                                "new_reserve_zar": res["new_reserve_zar"],
                                "reserve_released_zar": res["reserve_released_zar"],
                            },
                            account_id=acc_id,
                        )
                        pf.sox.record_financial_event(
                            control_id="SOX-RES-01",
                            accounting_period=pk,
                            account_id=acc_id,
                            event_type="MITIGATION_SETTLEMENT",
                            before_value_zar=res["previous_reserve_zar"],
                            after_value_zar=res["new_reserve_zar"],
                            maker_id=actor,
                            reason_code="MITIGATION_SETTLED",
                            audit_seq=rec["seq"],
                        )
                        moved_cases = pf.underwriting.move_suspended_to_reinstatement(
                            acc_id,
                            f"Mitigation/salvage settled (R{res['settlement_amount_zar']:,.2f}) and reserve adjusted to R{res['new_reserve_zar']:,.2f}; ready for human Underwriter limit reinstatement.",
                            actor=actor,
                        )
                        pf._recompute_trade_decisions()
                    wh_base = {
                        "account_id": acc_id,
                        "business_partner": acc_id,
                        "contract_account": acc_id,
                        "action": "RESERVE_ADJUSTED",
                        "panel_type": "TRADE_CREDIT_SALVAGE",
                        "approver_id": actor,
                        "sha256_audit_receipt": rec["record_hash"],
                        "details": {
                            "settlement_amount_zar": res["settlement_amount_zar"],
                            "previous_reserve_zar": res["previous_reserve_zar"],
                            "new_reserve_zar": res["new_reserve_zar"],
                            "reserve_released_zar": res["reserve_released_zar"],
                            "reinstatement_cases": [c["case_id"] for c in moved_cases],
                        },
                    }
                    pf.emit_webhook("RESERVE_ADJUSTED", wh_base, account_id=acc_id)
                    pf.emit_webhook("MITIGATION_SETTLED", {**wh_base, "action": "MITIGATION_SETTLED"}, account_id=acc_id)
                    return self._send(200, {"ok": True, **res, "reinstatement_cases": moved_cases, "receipt": _receipt(rec)})
            except sox.PeriodSealedError as e:
                return self._send(409, {"error": str(e), "code": "PERIOD_SEALED_SOX", "period_key": e.period_key, "blocked": True})
            except KeyError:
                return self._send(404, {"error": "trade credit account not found"})
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})

        if u.path == "/api/tradecredit/claims-recon":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="tradecredit/claims-recon"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            try:
                recon = tradecredit.calculate_claims_recon(body)
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            acc_id = str(body.get("account_id") or "").strip() or None
            try:
                with pf.lock:
                    prev_ta = pf.tradecredit.get_account(acc_id) if acc_id else None
                    prev_res = float((prev_ta or {}).get("reserve_zar") or 0.0)
                    pk = pf.sox.check_period_open(body, actor, "tradecredit/claims-recon", account_id=acc_id)
                    acc = pf.tradecredit.save_claims_recon(acc_id, recon)
                    pf._recompute_trade_decisions()
                    rec = pf.audit.append(
                        "CLAIMS_RECON_SAVED",
                        actor,
                        {
                            "trade_type": recon["trade_type"],
                            "currency": recon["currency"],
                            "fx_rate": recon["fx_rate"],
                            "net_insurable_exposure_zar": recon["net_insurable_exposure_zar"],
                            "claimable_indemnity_zar": recon["claimable_indemnity_zar"],
                            "recommended_reserve_zar": recon["recommended_reserve_zar"],
                        },
                        account_id=acc_id,
                    )
                    if acc_id:
                        pf.sox.record_financial_event(
                            control_id="SOX-RES-01",
                            accounting_period=pk,
                            account_id=acc_id,
                            event_type="CLAIMS_RECON_RESERVE",
                            before_value_zar=prev_res,
                            after_value_zar=recon["recommended_reserve_zar"],
                            maker_id=actor,
                            reason_code=f"{recon['trade_type']}_{recon['currency']}",
                            audit_seq=rec["seq"],
                        )
            except sox.PeriodSealedError as e:
                return self._send(409, {"error": str(e), "code": "PERIOD_SEALED_SOX", "period_key": e.period_key, "blocked": True})
            return self._send(200, {"ok": True, "recon": recon, "account": acc, "receipt": _receipt(rec)})

        if u.path == "/api/tradecredit/liaison/handover":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="tradecredit/liaison"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            acc_id = str(body.get("account_id") or "").strip()
            try:
                with pf.lock:
                    pf.governance.check_panel_fitness(
                        panel_id=body.get("panel_id"),
                        panel_name=body.get("assigned_firm"),
                    )
                    res = pf.tradecredit.place_liaison_handover(
                        acc_id,
                        assigned_firm=body.get("assigned_firm"),
                        notes=str(body.get("notes") or ""),
                        actor=actor,
                    )
                    pf._recompute_trade_decisions()
                    rec = pf.audit.append(
                        "LIAISON_HANDOVER_LOGGED",
                        actor,
                        {
                            "desk_code": res["liaison"]["desk_code"],
                            "desk_label": res["liaison"]["desk_label"],
                            "assigned_firm": res["liaison"]["assigned_firm"],
                            "balance": res["account"]["balance"],
                        },
                        account_id=acc_id,
                    )
            except governance.PanelComplianceError as e:
                with pf.lock:
                    pf.audit.append("PANEL_HANDOVER_BLOCKED", actor, {"panel": e.panel.get("panel_name"), "reasons": e.reasons}, account_id=acc_id)
                return self._send(409, {"error": str(e), "code": e.code, "blocked": True, "panel": e.panel, "reasons": e.reasons})
            except KeyError:
                return self._send(404, {"error": "trade credit account not found"})
            return self._send(200, {"ok": True, **res, "receipt": _receipt(rec)})

        if u.path == "/api/retail/ops/action":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="retail/ops"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            act = str(body.get("action") or "").strip().lower()
            now_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            if act == "set_dialer_mode":
                mode = str(body.get("mode") or "").strip().upper()
                if mode not in ("PROGRESSIVE", "PREDICTIVE", "PREVIEW"):
                    return self._send(400, {"error": "mode must be PROGRESSIVE, PREDICTIVE, or PREVIEW"})
                with pf.lock:
                    pf.dialer_state = {"mode": mode, "updated_by": actor, "updated_at_utc": now_utc}
                    pf.storage.set_state("retail_dialer_state", pf.dialer_state)
                    rec = pf.audit.append("DIALER_SESSION_UPDATED", actor, {"mode": mode})
                    ops = tradecredit.build_retail_ops(pf.accounts, pf.decisions, pf.dialer_state, pf.trace_log, pf.daily_signoffs)
                return self._send(200, {"ok": True, "ops": ops, "receipt": _receipt(rec)})
            if act == "trigger_trace":
                acc_id = str(body.get("account_id") or "").strip()
                with pf.lock:
                    if acc_id not in pf.by_id:
                        return self._send(404, {"error": "account not found"})
                    pf.trace_log[acc_id] = {"status": "TRACE_DISPATCHED", "updated_by": actor, "updated_at_utc": now_utc}
                    pf.storage.set_state("retail_trace_log", pf.trace_log)
                    rec = pf.audit.append(
                        "TRACING_ACTION_LOGGED",
                        actor,
                        {"status": "TRACE_DISPATCHED", "dpd": pf.by_id[acc_id]["dpd"], "arrears": pf.by_id[acc_id]["arrears"]},
                        account_id=acc_id,
                    )
                    ops = tradecredit.build_retail_ops(pf.accounts, pf.decisions, pf.dialer_state, pf.trace_log, pf.daily_signoffs)
                return self._send(200, {"ok": True, "ops": ops, "receipt": _receipt(rec)})
            return self._send(400, {"error": "unknown retail ops action"})

        if u.path == "/api/desk/verification/signoff":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="desk/verification"):
                return
            actor = session["username"] if session else str(body.get("actor") or "agent.demo")
            desk = str(body.get("desk") or "TRADE_CREDIT").strip().upper()
            if desk not in ("RETAIL_NCA", "TRADE_CREDIT"):
                return self._send(400, {"error": "desk must be RETAIL_NCA or TRADE_CREDIT"})
            entry = {
                "desk": desk,
                "consultant": str(body.get("consultant") or actor)[:120],
                "accuracy_pct": round(max(0.0, min(100.0, float(body.get("accuracy_pct") or 98.5))), 1),
                "coaching_note": str(body.get("coaching_note") or "Daily accuracy verified.")[:400],
                "signed_by": actor,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            }
            with pf.lock:
                pf.daily_signoffs.append(entry)
                pf.daily_signoffs = pf.daily_signoffs[-50:]
                pf.storage.set_state("desk_daily_signoffs", pf.daily_signoffs)
                rec = pf.audit.append("VERIFICATION_SIGNED_OFF", actor, entry)
            return self._send(200, {"ok": True, "signoff": entry, "receipt": _receipt(rec)})

        # ---- v1.4 G.E.A.R. Governance, 7-ISO IMS, SOX 302/404/802 & 8-Connector Hub POST routes
        if u.path.startswith("/api/governance/") or u.path.startswith("/api/connectors/"):
            return _handle_v14_post(self, u.path, parts, body, session=session, token_invalid=token_invalid)

        if len(parts) >= 4 and parts[:2] == ["api", "account"] and parts[3] in ("arrangement", "followup", "aod", "handover"):
            return self._workflow_post(parts[2], "/".join(parts[3:]), body, session=session, token_invalid=token_invalid)
        if u.path == "/api/training/score":
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="training/score"):
                return
            try:
                result = training.score(str(body.get("scenario_id", "")), str(body.get("action", "")),
                                        str(body.get("script", ""))[:2000])
            except KeyError:
                return self._send(404, {"error": "unknown scenario"})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            with pf.lock:
                actor = session["username"] if session else body.get("agent", "trainee.demo")
                pf.audit.append("TRAINING_ATTEMPT", actor,
                                {"scenario_id": result["scenario_id"], "action": result["action"],
                                 "verdict": result["verdict"], "score": result["score"]})
            return self._send(200, result)
        self._send(404, {"error": "not found"})


def _workflow_post(self, acc_id: str, action: str, body: dict, session: dict | None = None, token_invalid: bool = False):
    pf = self._pf()
    if action in ("aod/approve", "handover/approve"):
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True,
                                  account_id=acc_id, action=action):
            return
    elif action in ("arrangement", "followup/run", "aod/draft", "handover/draft"):
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True,
                                  account_id=acc_id, action=action):
            return
    elif not self._require_role(session, token_invalid, allowed_roles=None, mutating=False):
        return

    today = date.today()
    actor = session["username"] if session else str(body.get("actor") or body.get("drafted_by") or "agent.demo")
    wh_to_emit: list[tuple[str, dict]] = []
    resp_payload = None
    try:
        with pf.lock:
            a, d = pf.by_id.get(acc_id), pf.decisions.get(acc_id)
            if not a:
                return self._send(404, {"error": "not found"})
            bp, ca = _external_ids(a, acc_id)
            if action == "arrangement":
                arr = arrangements.create(a, d, float(body.get("amount") or a["arrears"]), int(body.get("instalments") or 1),
                                          str(body.get("frequency") or "monthly"), bool(body.get("payday_aligned", True)),
                                          body.get("first_debit_date") or None, bool(body.get("customer_agreed", True)),
                                          today, actor, lock=pf.lock)
                pf.arrangements[acc_id] = arr
                pf.storage.save_arrangement(acc_id, arr)
                rec = pf.audit.append("PTP_CREATED", actor,
                                      {"state": arr["state"], "amount": arr["amount"], "instalments": arr["instalments"],
                                       "frequency": arr["frequency"], "first_debit": arr["schedule"][0]["due_date"],
                                       "milestones": len(arr["milestones"])}, account_id=acc_id)
                wh_to_emit.append(("PTP_CREATED", {
                    "account_id": acc_id, "business_partner": bp, "contract_account": ca,
                    "action": "PTP_CREATED", "sha256_audit_receipt": rec["record_hash"],
                    "details": {"amount": arr["amount"], "instalments": arr["instalments"], "state": arr["state"]},
                }))
                resp_payload = {"arrangement": arr, "receipt": _receipt(rec)}
            elif action == "followup/run":
                arr = pf.arrangements.get(acc_id)
                if not arr:
                    return self._send(409, {"error": "no arrangement on this account"})

                def rescore(acc):
                    pf.scores[acc_id] = pf.model.predict(acc)
                    return pf.scores[acc_id]
                prev_broken = a["broken_ptp"]
                res = arrangements.run_next(arr, a, pf.scores[acc_id], rescore, body.get("outcome"), pf.policy, lock=pf.lock)
                pf.storage.save_arrangement(acc_id, arr)
                if a["broken_ptp"] != prev_broken:
                    muts = pf.storage.get_state("account_mutations") or {}
                    muts[acc_id] = {**muts.get(acc_id, {}), "broken_ptp": a["broken_ptp"]}
                    pf.storage.set_state("account_mutations", muts)
                m = res["milestone"] or {}
                rec = pf.audit.append("FOLLOWUP_EXECUTED", "followup-engine",
                                      {"milestone": m.get("type"), "instalment": m.get("n"), "status": m.get("status"),
                                       "state": res["state"], "detail": res["detail"][:300]}, account_id=acc_id)
                if res["state"] == "ESCALATE_REVIEW":
                    wh_to_emit.append(("ESCALATE_REVIEW", {
                        "account_id": acc_id, "business_partner": bp, "contract_account": ca,
                        "action": "ESCALATE_REVIEW", "sha256_audit_receipt": rec["record_hash"],
                        "details": {"broken_ptp": a["broken_ptp"], "detail": res["detail"][:300]},
                    }))
                resp_payload = {**res, "arrangement": arr, "receipt": _receipt(rec)}
            elif action == "aod/draft":
                item = handovers.draft_aod(a, pf.arrangements.get(acc_id), today, actor,
                                           body.get("monthly_instalment"), pf.policy, lock=pf.lock)
                if session:
                    item["drafted_by_name"] = session["display_name"]
                pf.aods[acc_id] = item
                pf.storage.save_hitl_pack(acc_id, "AOD", item)
                rec = pf.audit.append("AOD_DRAFTED", actor, {"reference": item["reference"], "status": item["status"],
                                                             "monthly": item["terms"]["monthly_instalment"],
                                                             "term_months": item["terms"]["term_months"]}, account_id=acc_id)
                resp_payload = {"aod": item, "receipt": _receipt(rec)}
            elif action == "handover/draft":
                item = handovers.draft_handover(a, str(body.get("panel_type", "")), pf.arrangements.get(acc_id), today,
                                                actor, pf.policy, lock=pf.lock)
                if session:
                    item["drafted_by_name"] = session["display_name"]
                pf.handovers[acc_id] = item
                pf.storage.save_hitl_pack(acc_id, "HANDOVER", item)
                rec = pf.audit.append("HANDOVER_DRAFTED", actor, {"reference": item["reference"], "panel_type": item["panel_type"],
                                                                  "status": item["status"]}, account_id=acc_id)
                resp_payload = {"handover": item, "receipt": _receipt(rec)}
            elif action in ("aod/approve", "handover/approve"):
                kind = action.split("/")[0]
                store = pf.aods if kind == "aod" else pf.handovers
                item = store.get(acc_id)
                if not item:
                    return self._send(409, {"error": f"no {kind} draft on this account"})
                if session and session["username"].lower() == str(item["drafted_by"]).lower():
                    pf.audit.append(
                        "AUTH_DENIED",
                        session["username"],
                        {"action": action, "reference": item["reference"], "reason": "maker-checker self-approval blocked"},
                        account_id=acc_id,
                    )
                    pf.sox.record_sod_violation(
                        session["username"], action, "maker-checker self-approval blocked on HITL pack", account_id=acc_id
                    )
                    return self._send(403, {"error": "Maker-checker violation: approver cannot approve a pack they personally drafted"})
                approver_name = (str(body.get("approver_name") or "").strip() or session["display_name"]) if session else str(body.get("approver_name", ""))
                if kind == "handover" and str(body.get("decision", "")).upper() == "APPROVE":
                    pf.sox.check_period_open(body, approver_name or actor, action, account_id=acc_id)
                    pf.governance.check_panel_fitness(
                        panel_id=body.get("panel_id"),
                        panel_name=body.get("assigned_firm") or item.get("assigned_firm"),
                        panel_type=body.get("panel_type") or item.get("panel_type"),
                        today=today,
                    )
                handovers.decide(item, a, approver_name, str(body.get("decision", "")),
                                 str(body.get("notes", "")), today, body.get("panel_type"), pf.policy, lock=pf.lock)
                if session:
                    item["decision"]["approver_username"] = session["username"]
                    item["decision"]["approver_role"] = session["role"]
                    audit_actor = session["username"]
                else:
                    audit_actor = item["decision"]["approver_name"]
                rec = pf.audit.append("AOD_HITL_DECISION" if kind == "aod" else "HANDOVER_HITL_DECISION", audit_actor,
                                      {"reference": item["reference"], "decision": item["decision"]["decision"],
                                       "status": item["status"], "notes": item["decision"]["notes"][:300],
                                       "panel_type": item.get("panel_type")}, account_id=acc_id)
                if kind == "handover" and item["decision"]["decision"] == "APPROVE":
                    comm_rate = float((item.get("pack") or {}).get("commission_rate") or 0.0)
                    est_comm = round(float(a["balance"]) * comm_rate, 2)
                    if est_comm > 0:
                        pf.sox.record_financial_event(
                            control_id="SOX-AR-01",
                            accounting_period=sox.extract_period_key(body) or sox.current_period_key(),
                            account_id=acc_id,
                            event_type="HANDOVER_COMMISSION_RELEASE",
                            before_value_zar=0.0,
                            after_value_zar=est_comm,
                            maker_id=str(item["drafted_by"]),
                            checker_id=audit_actor,
                            reason_code=item["reference"],
                            audit_seq=rec["seq"],
                        )
                item["receipt"] = _receipt(rec)
                pf.storage.save_hitl_pack(acc_id, "AOD" if kind == "aod" else "HANDOVER", item)
                wh_event = "HITL_APPROVED" if item["decision"]["decision"] == "APPROVE" else "HITL_REJECTED"
                wh_to_emit.append((wh_event, {
                    "account_id": acc_id,
                    "business_partner": bp,
                    "contract_account": ca,
                    "action": item["status"],
                    "panel_type": item.get("panel_type") or "AOD",
                    "approver_id": audit_actor,
                    "statutory_clearances": {c["rule"]: c["status"] for c in item.get("checks", [])},
                    "sha256_audit_receipt": rec["record_hash"],
                    "details": {
                        "reference": item["reference"],
                        "decision": item["decision"]["decision"],
                        "notes": item["decision"]["notes"][:300],
                    },
                }))
                resp_payload = {kind: item, "receipt": item["receipt"]}
    except governance.PanelComplianceError as e:
        with pf.lock:
            pf.audit.append("PANEL_HANDOVER_BLOCKED", actor, {"panel": e.panel.get("panel_name"), "reasons": e.reasons}, account_id=acc_id)
        return self._send(409, {"error": str(e), "code": e.code, "blocked": True, "panel": e.panel, "reasons": e.reasons})
    except sox.PeriodSealedError as e:
        return self._send(409, {"error": str(e), "code": "PERIOD_SEALED_SOX", "period_key": e.period_key, "blocked": True})
    except handovers.MakerCheckerError as e:
        with pf.lock:
            pf.sox.record_sod_violation(actor, action, str(e), account_id=acc_id)
        return self._send(403, {"error": str(e)})
    except handovers.GateBlocked as e:
        return self._send(409, {"error": "Blocked by the statutory gate", "blocked": True, "checks": e.checks})
    except (arrangements.ArrangementError, ValueError, TypeError) as e:
        return self._send(400, {"error": str(e)})
    if resp_payload is not None:
        for ev_name, ev_data in wh_to_emit:
            pf.emit_webhook(ev_name, ev_data, account_id=acc_id)
        return self._send(200, resp_payload)
    return self._send(404, {"error": "unknown action"})


Handler._workflow_post = _workflow_post


def _handle_v14_post(self: Handler, path: str, parts: list[str], body: dict, *, session: dict | None, token_invalid: bool):
    pf = self._pf()

    # ---- Universal 8-Connector Enterprise Hub
    if len(parts) == 5 and parts[:3] == ["api", "connectors", "hub"] and parts[4] in ("dry-run", "sync"):
        adapter_id, mode = parts[3], parts[4]
        api_key_ok = pf.auth.verify_api_key(self.headers)
        if not api_key_ok:
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action=f"connectors/hub/{adapter_id}/{mode}"):
                return
        actor = "hub.api" if api_key_ok else (session["username"] if session else str(body.get("actor") or "agent.demo"))
        try:
            if mode == "dry-run":
                return self._send(200, connector_hub.dry_run_adapter(pf, adapter_id, body, actor=actor))
            return self._send(200, connector_hub.sync_adapter(pf, adapter_id, body, actor=actor))
        except connector_hub.HubConnectorError as e:
            return self._send(400, {"error": str(e)})
        except sox.PeriodSealedError as e:
            return self._send(409, {"error": str(e), "code": "PERIOD_SEALED_SOX", "period_key": e.period_key, "blocked": True})
        except governance.PanelComplianceError as e:
            return self._send(409, {"error": str(e), "code": e.code, "blocked": True, "panel": e.panel, "reasons": e.reasons})

    # ---- G.E.A.R. Governance POST routes
    if path == "/api/governance/kill-switch":
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/kill-switch"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        engaged = bool(body.get("engaged", not pf.governance.is_kill_switch_engaged()))
        with pf.lock:
            res = pf.governance.set_kill_switch(engaged, str(body.get("reason") or ""), actor=actor)
            pf.policy["ai_kill_switch"] = engaged
            pf.recompute_all_decisions()
            rec = res["audit_record"]
        return self._send(200, {"ok": True, "kill_switch": res["kill_switch"], "receipt": _receipt(rec)})

    if path == "/api/governance/models":
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/models"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.governance.upsert_model(body, actor=actor)
        except governance.GovernanceValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "model": res["model"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/panels":
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/panels"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.governance.upsert_panel(body, actor=actor)
        except governance.GovernanceValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "panel": res["panel"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/popia-s71/contest":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/popia-s71/contest"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        acc_id = str(body.get("account_id") or "").strip()
        try:
            with pf.lock:
                acc, dec = pf._lookup_account(acc_id)
                if not acc:
                    return self._send(404, {"error": f"account {acc_id!r} not found"})
                res = pf.governance.create_contest(acc, dec, str(body.get("reason") or ""), submitted_by=actor, sla_days=int(body.get("sla_days") or 5))
                if acc.get("desk") == "TRADE_CREDIT":
                    ta = pf.tradecredit._accounts[acc_id]  # noqa: SLF001
                    ta.setdefault("flags", {})["popia_s71_contest"] = True
                    ta["popia_s71_paused"] = True
                    pf.storage.save_trade_account(ta)
                else:
                    acc.setdefault("flags", {})["popia_s71_contest"] = True
                    acc["popia_s71_paused"] = True
                    muts = pf.storage.get_state("account_mutations") or {}
                    muts[acc_id] = {**muts.get(acc_id, {}), "popia_s71_paused": True, "flags": dict(acc["flags"])}
                    pf.storage.set_state("account_mutations", muts)
                pf.recompute_all_decisions()
        except governance.GovernanceValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "contest": res["contest"], "escalation_paused": True, "receipt": _receipt(res["audit_record"])})

    if len(parts) == 6 and parts[:4] == ["api", "governance", "popia-s71", "contest"] and parts[5] == "resolve":
        contest_id = parts[4]
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/popia-s71/resolve"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.governance.resolve_contest(
                    contest_id,
                    str(body.get("outcome") or body.get("resolution_outcome") or ""),
                    str(body.get("resolution_reason") or body.get("reason") or ""),
                    resolved_by=actor,
                )
                acc_id = res["contest"]["account_id"]
                remaining = [c for c in pf.governance.list_contests()["contests"] if c["account_id"] == acc_id and c["status"] == "OPEN"]
                if not remaining:
                    acc, _ = pf._lookup_account(acc_id)
                    if acc and acc.get("desk") != "TRADE_CREDIT":
                        acc["popia_s71_paused"] = False
                        acc.setdefault("flags", {})["popia_s71_contest"] = False
                        muts = pf.storage.get_state("account_mutations") or {}
                        muts[acc_id] = {**muts.get(acc_id, {}), "popia_s71_paused": False, "flags": dict(acc["flags"])}
                        pf.storage.set_state("account_mutations", muts)
                    elif acc and acc_id in pf.tradecredit._accounts:  # noqa: SLF001
                        ta = pf.tradecredit._accounts[acc_id]  # noqa: SLF001
                        ta["popia_s71_paused"] = False
                        ta.setdefault("flags", {})["popia_s71_contest"] = False
                        pf.storage.save_trade_account(ta)
                    pf.recompute_all_decisions()
        except KeyError:
            return self._send(404, {"error": "contest not found"})
        except governance.GovernanceValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {
            "ok": True,
            "contest": res["contest"],
            "meaningful_human_override_rate_pct": res["meaningful_human_override_rate_pct"],
            "resolved_count": res["resolved_count"],
            "overridden_count": res["overridden_count"],
            "receipt": _receipt(res["audit_record"]),
        })

    if path == "/api/governance/anchor-export":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/anchor-export"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        with pf.lock:
            anchor = pf.governance.build_anchor_receipt()
            rec = pf.audit.append(
                "HASH_ANCHOR_EXPORTED",
                actor,
                {"head_hash": anchor["head_hash"], "merkle_root": anchor["merkle_root"], "checked_records": anchor["checked_records"]},
            )
        return self._send(200, {**anchor, "receipt": _receipt(rec)})

    if path == "/api/governance/incidents":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/incidents"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        try:
            with pf.lock:
                res = pf.governance.create_incident(body, actor=actor)
        except governance.GovernanceValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "incident": res["incident"], "receipt": _receipt(res["audit_record"])})

    if len(parts) == 5 and parts[:3] == ["api", "governance", "incidents"] and parts[4] == "update":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/incidents/update"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        try:
            with pf.lock:
                res = pf.governance.update_incident(parts[3], body, actor=actor)
        except KeyError:
            return self._send(404, {"error": "incident not found"})
        except governance.GovernanceValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "incident": res["incident"], "receipt": _receipt(res["audit_record"])})

    # ---- ISO IMS POST routes
    if path == "/api/governance/iso/dsar":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/iso/dsar"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        acc_id = str(body.get("account_id") or "").strip()
        try:
            with pf.lock:
                acc, _ = pf._lookup_account(acc_id)
                has_records = bool(acc is not None or pf.audit.latest(1, account_id=acc_id))
                res = pf.iso.create_dsar(body, actor=actor, has_active_records=has_records)
        except iso_ims.IsoValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "dsar": res["dsar"], "receipt": _receipt(res["audit_record"])})

    if len(parts) == 6 and parts[:4] == ["api", "governance", "iso", "dsar"] and parts[5] == "complete":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/iso/dsar/complete"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.iso.complete_dsar(parts[4], actor=actor, note=str(body.get("note") or ""))
        except KeyError:
            return self._send(404, {"error": "DSAR request not found"})
        return self._send(200, {"ok": True, "dsar": res["dsar"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/iso/capa":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/iso/capa"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        try:
            with pf.lock:
                res = pf.iso.create_capa(body, actor=actor)
        except iso_ims.IsoValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "capa": res["capa"], "receipt": _receipt(res["audit_record"])})

    if len(parts) == 6 and parts[:4] == ["api", "governance", "iso", "capa"] and parts[5] == "status":
        capa_id = parts[4]
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/iso/capa/status"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.iso.update_capa_status(capa_id, str(body.get("status") or ""), actor=actor, note=str(body.get("note") or body.get("verification_note") or ""))
        except KeyError:
            return self._send(404, {"error": "CAPA item not found"})
        except iso_ims.IsoMakerCheckerError as e:
            with pf.lock:
                pf.sox.record_sod_violation(actor, f"iso/capa/{capa_id}/status", str(e))
            return self._send(403, {"error": str(e)})
        except iso_ims.IsoValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "capa": res["capa"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/iso/risks":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/iso/risks"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        try:
            with pf.lock:
                res = pf.iso.upsert_risk(body, actor=actor)
        except (iso_ims.IsoValidationError, ValueError, TypeError) as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "risk": res["risk"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/iso/bcms/drills":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/iso/bcms/drills"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")

        def _probe():
            sample_acc = pf.accounts[0] if pf.accounts else data.generate_accounts(1, seed=42)[0]
            p = pf.model.predict(sample_acc)
            v = compliance.evaluate(sample_acc, date.today(), pf.policy)
            return {"ok": 0.0 <= p <= 1.0 and isinstance(v["checks"], list), "account_id": sample_acc["account_id"], "p_pay": round(p, 4)}

        with pf.lock:
            res = pf.iso.run_continuity_drill(_probe, actor=actor, scenario=str(body.get("scenario") or ""))
        return self._send(200, {"ok": True, "drill": res["drill"], "receipt": _receipt(res["audit_record"])})

    # ---- SOX 302/404/802 POST routes
    if path == "/api/governance/sox/financial-events":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/sox/financial-events"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        try:
            with pf.lock:
                pk = pf.sox.check_period_open(body, actor, "governance/sox/financial-events", account_id=body.get("account_id"))
                rec = pf.audit.append(
                    "SOX_FINANCIAL_EVENT_LOGGED",
                    actor,
                    {
                        "control_id": body.get("control_id") or "SOX-AR-01",
                        "accounting_period": pk,
                        "event_type": body.get("event_type") or "MANUAL_ADJUSTMENT",
                        "before_value_zar": float(body.get("before_value_zar") or 0.0),
                        "after_value_zar": float(body.get("after_value_zar") or 0.0),
                    },
                    account_id=body.get("account_id"),
                )
                ev = pf.sox.record_financial_event(
                    control_id=str(body.get("control_id") or "SOX-AR-01"),
                    accounting_period=pk,
                    account_id=body.get("account_id"),
                    event_type=str(body.get("event_type") or "MANUAL_ADJUSTMENT"),
                    before_value_zar=float(body.get("before_value_zar") or 0.0),
                    after_value_zar=float(body.get("after_value_zar") or 0.0),
                    maker_id=str(body.get("maker_id") or actor),
                    checker_id=str(body.get("checker_id") or ""),
                    reason_code=str(body.get("reason_code") or "MANUAL"),
                    audit_seq=rec["seq"],
                )
        except sox.PeriodSealedError as e:
            return self._send(409, {"error": str(e), "code": "PERIOD_SEALED_SOX", "period_key": e.period_key, "blocked": True})
        except (sox.SoxValidationError, ValueError, TypeError) as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "event": ev, "receipt": _receipt(rec)})

    if len(parts) == 6 and parts[:4] == ["api", "governance", "sox", "periods"] and parts[5] == "seal":
        period_key = parts[4]
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/sox/periods/seal"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.sox.seal_period(period_key, actor=actor)
        except sox.SoxValidationError as e:
            return self._send(400, {"error": str(e)})
        out = {"ok": True, "period": res["period"], "already_sealed": res["already_sealed"]}
        if res["audit_record"]:
            out["receipt"] = _receipt(res["audit_record"])
        return self._send(200, out)

    if len(parts) == 6 and parts[:4] == ["api", "governance", "sox", "periods"] and parts[5] == "post-close-adjustment":
        period_key = parts[4]
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/sox/periods/post-close-adjustment"):
            return
        actor = session["username"] if session else str(body.get("checker_id") or body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.sox.post_close_adjustment(period_key, body, checker_actor=actor)
        except sox.SoxSodViolationError as e:
            with pf.lock:
                pf.sox.record_sod_violation(actor, f"sox/periods/{period_key}/post-close-adjustment", str(e))
            return self._send(403, {"error": str(e)})
        except (sox.SoxValidationError, ValueError, TypeError) as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "event": res["event"], "period": res["period"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/sox/changes":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/sox/changes"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.sox.record_change(body, actor=actor, enforce_distinct=True, log_audit=True)
        except sox.SoxSodViolationError as e:
            with pf.lock:
                pf.sox.record_sod_violation(actor, "sox/changes", str(e))
            return self._send(403, {"error": str(e)})
        except sox.SoxValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "change": res["change"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/sox/uar":
        if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True, action="governance/sox/uar"):
            return
        actor = session["username"] if session else str(body.get("actor") or "agent.demo")
        with pf.lock:
            res = pf.sox.create_uar(
                str(body.get("quarter") or ""),
                pf.auth.list_users(),
                pf.auth.api_key_hint,
                actor=actor,
                notes=str(body.get("notes") or ""),
            )
        return self._send(200, {"ok": True, "review": res["review"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/sox/uar/certify":
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/sox/uar/certify"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                res = pf.sox.certify_uar(
                    body.get("review_id"),
                    checker_actor=actor,
                    notes=str(body.get("notes") or ""),
                    users=pf.auth.list_users(),
                    api_key_hint=pf.auth.api_key_hint,
                    quarter=str(body.get("quarter") or ""),
                )
        except KeyError:
            return self._send(404, {"error": "UAR review not found"})
        except sox.SoxSodViolationError as e:
            with pf.lock:
                pf.sox.record_sod_violation(actor, "sox/uar/certify", str(e))
            return self._send(403, {"error": str(e)})
        return self._send(200, {"ok": True, "review": res["review"], "receipt": _receipt(res["audit_record"])})

    if path == "/api/governance/sox/section-302/attest":
        if not self._require_role(session, token_invalid, allowed_roles=("APPROVER",), mutating=True, action="governance/sox/section-302/attest"):
            return
        actor = session["username"] if session else str(body.get("actor") or "approver.demo")
        try:
            with pf.lock:
                ver = pf.audit.verify()
                sox_sum = pf.sox.get_summary(chain_valid=ver["valid"])
                res = pf.sox.attest_section_302(
                    period_key=str(body.get("period_key") or sox.current_period_key()),
                    actor=actor,
                    head_hash=ver["head_hash"],
                    checked_records=ver["checked_records"],
                    open_deficiencies=sox_sum["open_deficiencies"],
                    statement=str(body.get("statement") or ""),
                )
        except sox.SoxValidationError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"ok": True, "attestation": res["attestation"], "receipt": _receipt(res["audit_record"])})

    return self._send(404, {"error": "not found"})


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print("Training model and scoring portfolio...")
    Handler.pf = Platform()
    h = Handler.pf.model_health
    print(f"Model AUC {h['auc']}  Gini {h['gini']}  PSI {h['psi']}")
    print(f"SQLite persistence ({Handler.pf.storage.journal_mode()}): {Handler.pf.storage.db_path}")
    bv = Handler.pf.boot_audit_verification
    print(f"Audit chain on boot: valid={bv['valid']} ({bv['checked_records']} records)")
    print(f"Plugin API key: {Handler.pf.auth.api_key_hint} (set COLLECTIQ_API_KEY to override)")
    print(f"GenAI copilot: {Handler.pf.llm.name} ({Handler.pf.llm.model})")
    print(f"CollectIQ running on http://localhost:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()

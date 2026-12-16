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

from collectiq import arrangements, assistant, copilot, data, engine, exports, guardrails, handovers, ingest, model, policy as compliance, training
from collectiq.audit import AuditChain
from collectiq.auth import COOKIE_NAME, AuthManager
from collectiq.connectors import sap
from collectiq.llm import get_provider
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

    def close(self) -> None:
        self.storage.close()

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
        return {
            "as_of": pf.as_of.isoformat(timespec="minutes"),
            "kpis": {"accounts": len(ds), "balance": round(sum(d["balance"] for d in ds), 2),
                     "arrears": round(sum(d["arrears"] for d in ds), 2),
                     "expected_collect": sim["challenger"]["collected"], "expected_net": sim["challenger"]["net"],
                     "uplift_net": sim["uplift"]["net"], "uplift_pct": sim["uplift"]["net_pct"],
                     "specialist": sum(1 for d in ds if d["hard_stop"])},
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
    limit = int(qs.get("limit", ["200"])[0])
    with pf.lock:
        rows = [d for d in pf.decisions.values()
                if (not team or d["team"] == team) and (not bucket_ or d["bucket"] == bucket_)
                and (not q or q in d["account_id"].lower() or q in d["customer_name"].lower())]
    rows.sort(key=lambda d: (d["hard_stop"] is None, d["priority"]), reverse=True)
    keep = ("account_id", "customer_name", "product", "balance", "arrears", "dpd", "bucket", "p_pay",
            "treatment", "label", "team", "uplift", "priority", "scheduled_for", "notes", "hard_stop")
    return [{k: d[k] for k in keep} for d in rows[:limit]]


def _receipt(rec: dict) -> dict:
    return {"seq": rec["seq"], "record_hash": rec["record_hash"], "prev_hash": rec["prev_hash"],
            "timestamp_utc": rec["timestamp_utc"]}


def workflow(pf: Platform, acc_id: str) -> dict:
    with pf.lock:
        return {"arrangement": pf.arrangements.get(acc_id), "aod": pf.aods.get(acc_id), "handover": pf.handovers.get(acc_id),
                "panels": {k: v["label"] for k, v in handovers.PANELS.items()}, "gate": handovers.GATE_CONFIG,
                "broken_ptp": pf.by_id[acc_id]["broken_ptp"], "p_pay": round(pf.scores[acc_id], 3)}


def hitl_queue(pf: Platform) -> list[dict]:
    out = []
    with pf.lock:
        items = list(pf.aods.values()) + list(pf.handovers.values())
        valid_ids = set(pf.by_id)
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
        a, d = pf.by_id.get(acc_id), pf.decisions.get(acc_id)
        if not a:
            return None
        public = {k: v for k, v in a.items() if not k.startswith("_")}
        history = [e for e in pf.audit.latest(500, account_id=acc_id) if e["event_type"] in ("OUTCOME_RECORDED", "POLICY_OVERRIDE")]
        assist = assistant.draft(a, d)
        assist["guardrail"] = guardrails.validate_assist(a, d, assist)
        if assist["message"] and not assist["guardrail"]["passed"]:
            assist["message"] = None  # never show a message the guardrails reject
        return {"account": public, "decision": d, "assist": assist, "history": history}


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
                "model": pf.model_health["version"],
                "audit_valid": pf.boot_audit_verification["valid"],
            })

        session, token_invalid = self._resolve_session()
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
                "version": "1.2",
                "api_key_hint": pf.auth.api_key_hint,
                "supported_sources": list(sap.SUPPORTED_SOURCES),
                "synced_external_accounts": ext_cnt,
                "webhook_subscribers": len(subs),
                "webhook_deliveries": len(dels),
                "frame_ancestors": _frame_ancestors(),
            })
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
            return self._send(200, workflow(pf, acc_id)) if acc_id in pf.by_id else self._send(404, {"error": "not found"})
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
            p = pf.llm
            return self._send(200, {"provider": p.name, "model": p.model,
                                    "note": getattr(p, "unavailable_reason", None) or getattr(p, "last_error", None)})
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
                    events=["HITL_APPROVED", "HITL_REJECTED", "CONDUCT_SIGNAL", "DISPUTE_DETECTED", "PTP_CREATED", "ESCALATE_REVIEW", "PLUGIN_SYNC"],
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
            actor = session["username"] if session else body.get("actor", "strategy.manager")
            pf.publish(pol, actor=actor, note=body.get("note", "Published from simulator"))
            return self._send(200, {"ok": True, "policy": _policy_view(pol)})
        if u.path.startswith("/api/account/") and "/copilot/" in u.path:
            acc_id, feature = u.path.split("/")[3], u.path.rsplit("/", 1)[-1]
            if not self._require_role(session, token_invalid, allowed_roles=("AGENT", "APPROVER"), mutating=True,
                                      account_id=acc_id, action=f"copilot/{feature}"):
                return
            with pf.lock:
                a, d = pf.by_id.get(acc_id), pf.decisions.get(acc_id)
                if not a:
                    return self._send(404, {"error": "not found"})
                transcript = [t for t in body.get("transcript", []) if isinstance(t, dict)][-40:]
                if feature == "brief":
                    out = copilot.brief(a, d, pf.llm)
                elif feature == "suggest":
                    utterance = str(body.get("utterance", "")).strip()[:2000]
                    if not utterance:
                        return self._send(400, {"error": "utterance is required"})
                    out = copilot.suggest(a, d, transcript, utterance, pf.llm)
                elif feature == "wrapup":
                    out = copilot.wrap_up(a, d, transcript, str(body.get("notes", ""))[:4000], pf.llm)
                elif feature == "message":
                    out = copilot.message(a, d, pf.llm)
                else:
                    return self._send(404, {"error": "unknown copilot feature"})
                g = out.get("guardrail", {})
                actor = session["username"] if session else body.get("agent", "agent.demo")
                audit_rec = pf.audit.append(
                    "COPILOT_CALL",
                    actor,
                    {
                        "feature": feature,
                        "source": out["source"],
                        "model": pf.llm.model,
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
                if acc_id not in pf.by_id:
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
                    verdict = compliance.evaluate(pf.by_id[acc_id], date.today(), pf.policy)
                    if verdict["hard_stop"]:
                        rec = pf.audit.append(
                            "OVERRIDE_BLOCKED",
                            actor,
                            {
                                "outcome": "OVERRIDE",
                                "note": note.strip(),
                                "reason": verdict["hard_stop"]["reason"],
                                "team": verdict["hard_stop"]["team"],
                                "recommended": pf.decisions[acc_id]["treatment"],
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

                rec = pf.audit.append("POLICY_OVERRIDE" if body["outcome"] == "OVERRIDE" else "OUTCOME_RECORDED",
                                      actor or "agent.demo",
                                      {"outcome": body["outcome"], "amount": body.get("amount"),
                                       "note": note,
                                       "recommended": pf.decisions[acc_id]["treatment"]}, account_id=acc_id)
                return self._send(200, {"ok": True, "seq": rec["seq"], "record_hash": rec["record_hash"]})
        parts = u.path.strip("/").split("/")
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
                    return self._send(403, {"error": "Maker-checker violation: approver cannot approve a pack they personally drafted"})
                approver_name = (str(body.get("approver_name") or "").strip() or session["display_name"]) if session else str(body.get("approver_name", ""))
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
    except handovers.MakerCheckerError as e:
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

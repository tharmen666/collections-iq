"""Tamper-evident audit ledger: a SHA-256 hash chain.

Every record carries ``prev_hash`` (the previous record's hash, or 64 zeros for
the first record) and ``record_hash`` = SHA-256 over the canonical JSON of all
its other fields. Changing, deleting or reordering any record breaks every hash
after it, and ``verify()`` reports the first broken sequence number.

The chain makes tampering detectable, not impossible: in production the head
hash is anchored periodically in an independent store (for example Azure
immutable Blob storage with a legal hold), so the whole ledger can't be rebuilt
silently.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
from datetime import datetime, timezone

GENESIS = "0" * 64
EVENTS = {"STRATEGY_PUBLISH", "OUTCOME_RECORDED", "POLICY_OVERRIDE", "COPILOT_CALL", "SPECIALIST_ROUTE",
          "PTP_CREATED", "FOLLOWUP_EXECUTED", "AOD_DRAFTED", "AOD_HITL_DECISION", "HANDOVER_DRAFTED",
          "HANDOVER_HITL_DECISION", "TRAINING_ATTEMPT",
          "OVERRIDE_BLOCKED", "PORTFOLIO_UPLOADED", "PORTFOLIO_RESET",
          "AUTH_LOGIN", "AUTH_LOGOUT", "AUTH_DENIED",
          "PLUGIN_SYNC", "WEBHOOK_REGISTERED", "WEBHOOK_DELIVERED",
          "UW_CASE_CREATED", "UW_SOP_UPDATED", "UW_ESCALATED", "UW_DECISION_RECORDED",
          "UW_LIMIT_SUSPENDED", "UW_LIMIT_REINSTATED",
          "MITIGATION_STAGE_UPDATED", "MITIGATION_SETTLED", "CLAIMS_RECON_SAVED",
          "LIAISON_HANDOVER_LOGGED", "TRACING_ACTION_LOGGED", "DIALER_SESSION_UPDATED",
          "VERIFICATION_SIGNED_OFF"}


def canonical(obj) -> bytes:
    """Deterministic JSON: sorted keys, no whitespace, UTF-8."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def compute_hash(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "record_hash"}
    return hashlib.sha256(canonical(body)).hexdigest()


class AuditChain:
    def __init__(self, storage=None, lock: threading.RLock | None = None):
        self._lock = lock if lock is not None else threading.RLock()
        self._storage = storage
        with self._lock:
            self._records: list[dict] = storage.load_audit() if storage is not None else []

    def append(self, event_type: str, actor: str, details: dict | None = None, account_id: str | None = None) -> dict:
        if event_type not in EVENTS:
            raise ValueError(f"unknown audit event {event_type!r}")
        with self._lock:
            rec = {
                "seq": len(self._records) + 1,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "event_type": event_type,
                "actor": str(actor),
                "account_id": account_id,
                "details": json.loads(canonical(details or {})),  # freeze to plain JSON types
                "prev_hash": self._records[-1]["record_hash"] if self._records else GENESIS,
            }
            rec["record_hash"] = compute_hash(rec)
            if self._storage is not None:
                self._storage.append_audit(rec, canonical(rec["details"]).decode("utf-8"))
            self._records.append(rec)
            return copy.deepcopy(rec)

    def __len__(self):
        with self._lock:
            return len(self._records)

    @property
    def head_hash(self) -> str:
        with self._lock:
            return self._records[-1]["record_hash"] if self._records else GENESIS

    def latest(self, n: int = 100, event_type: str | None = None, account_id: str | None = None) -> list[dict]:
        out = []
        with self._lock:
            for r in reversed(self._records):
                if (event_type is None or r["event_type"] == event_type) and (account_id is None or r["account_id"] == account_id):
                    out.append(copy.deepcopy(r))
                    if len(out) >= n:
                        break
        return out

    def verify(self) -> dict:
        with self._lock:
            return verify_records(self._records)


def verify_records(records: list[dict]) -> dict:
    prev = GENESIS
    for i, r in enumerate(records, start=1):
        problem = None
        if r.get("seq") != i:
            problem = f"sequence gap: expected {i}, found {r.get('seq')}"
        elif r.get("prev_hash") != prev:
            problem = "prev_hash does not match the previous record"
        elif compute_hash(r) != r.get("record_hash"):
            problem = "record_hash does not match the record contents"
        if problem:
            return {"valid": False, "checked_records": i - 1, "first_invalid_seq": i, "reason": problem,
                    "head_hash": records[-1].get("record_hash") if records else GENESIS}
        prev = r["record_hash"]
    return {"valid": True, "checked_records": len(records), "head_hash": prev, "first_invalid_seq": None}

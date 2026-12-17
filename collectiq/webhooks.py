"""Signed outbound webhook dispatcher (generic JSON & SAP OData payloads, stdlib only)."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

from . import audit

WEBHOOK_EVENTS = {
    "HITL_APPROVED",
    "HITL_REJECTED",
    "CONDUCT_SIGNAL",
    "PTP_CREATED",
    "ESCALATE_REVIEW",
    "DISPUTE_DETECTED",
    "PLUGIN_SYNC",
    "UNDERWRITING_LIMIT_ALERT",
    "UW_LIMIT_SUSPENDED",
    "UW_LIMIT_REINSTATED",
    "RESERVE_ADJUSTED",
    "MITIGATION_SETTLED",
    "CONNECTOR_HUB_SYNC",
    "AI_KILL_SWITCH_CHANGED",
    "SOX_PERIOD_SEALED",
}
WEBHOOK_FORMATS = ("generic", "sap_odata")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sign_payload(secret: str, raw_body: bytes) -> str:
    """Compute HMAC-SHA256 webhook signature header value."""
    mac = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={mac}"


def verify_signature(secret: str, raw_body: bytes, signature_header: str) -> bool:
    """Verify an X-CollectIQ-Signature header using constant-time comparison."""
    expected = sign_payload(secret, raw_body)
    return hmac.compare_digest(expected, str(signature_header or "").strip())


def format_payload(event_type: str, fmt: str, data: dict, timestamp_utc: str) -> dict:
    """Format an outbound webhook payload as generic JSON or SAP OData envelope."""
    if fmt == "sap_odata":
        return {
            "d": {
                "EventType": event_type,
                "BusinessPartner": str(data.get("business_partner") or data.get("account_id") or ""),
                "ContractAccount": str(data.get("contract_account") or data.get("account_id") or ""),
                "AccountId": str(data.get("account_id") or ""),
                "Action": str(data.get("action") or event_type),
                "PanelType": str(data.get("panel_type") or ""),
                "ApproverId": str(data.get("approver_id") or ""),
                "StatutoryClearances": data.get("statutory_clearances") or {},
                "SHA256AuditReceipt": str(data.get("sha256_audit_receipt") or ""),
                "Details": data.get("details") or {},
                "TimestampUTC": timestamp_utc,
            }
        }
    return {
        "event_type": event_type,
        "timestamp_utc": timestamp_utc,
        **data,
    }


class WebhookDispatcher:
    """SQLite-backed HMAC-SHA256 signed webhook registry and dispatcher."""

    def __init__(self, storage, lock: threading.RLock | None = None, timeout_seconds: float = 5.0):
        self._storage = storage
        self._lock = lock if lock is not None else threading.RLock()
        self._timeout = float(timeout_seconds)

    def register_subscriber(
        self,
        name: str,
        target_url: str,
        events: list[str],
        fmt: str = "generic",
        secret: str | None = None,
        dry_run: bool = True,
        active: bool = True,
        created_by: str = "approver",
    ) -> dict:
        clean_name = str(name or "").strip()
        clean_url = str(target_url or "").strip()
        clean_fmt = str(fmt or "generic").strip().lower()
        if not clean_name:
            raise ValueError("name is required")
        if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
            raise ValueError("target_url must start with http:// or https://")
        if clean_fmt not in WEBHOOK_FORMATS:
            raise ValueError(f"format must be one of {list(WEBHOOK_FORMATS)}")
        if not isinstance(events, list) or not events:
            raise ValueError("events must be a non-empty list")
        norm_events = []
        for ev in events:
            e = str(ev or "").strip().upper()
            if e not in WEBHOOK_EVENTS:
                raise ValueError(f"unsupported webhook event {ev!r}; allowed: {sorted(WEBHOOK_EVENTS)}")
            if e not in norm_events:
                norm_events.append(e)

        sub = {
            "id": "wh_" + secrets.token_hex(8),
            "name": clean_name,
            "target_url": clean_url,
            "events": norm_events,
            "format": clean_fmt,
            "secret": str(secret).strip() if secret and str(secret).strip() else ("whsec_" + secrets.token_hex(20)),
            "dry_run": bool(dry_run),
            "active": bool(active),
            "created_at_utc": _utc_now(),
            "created_by": str(created_by or "system"),
        }
        with self._lock:
            self._storage.save_webhook_subscriber(sub)
        return dict(sub)

    def list_subscribers(self, include_secret: bool = False) -> list[dict]:
        with self._lock:
            subs = self._storage.load_webhook_subscribers(active_only=False)
        if include_secret:
            return subs
        out = []
        for s in subs:
            sec = s["secret"]
            hint = f"{sec[:6]}...{sec[-4:]}" if len(sec) > 10 else "***"
            out.append({k: v for k, v in s.items() if k != "secret"} | {"secret_hint": hint})
        return out

    def list_deliveries(
        self,
        limit: int = 50,
        subscriber_id: str | None = None,
        event_type: str | None = None,
    ) -> list[dict]:
        with self._lock:
            return self._storage.list_webhook_deliveries(limit=limit, subscriber_id=subscriber_id, event_type=event_type)

    def emit(self, event_type: str, data: dict) -> list[dict]:
        """Dispatch an event to all matching active subscribers. Never raises on HTTP failures."""
        ev = str(event_type or "").strip().upper()
        if ev not in WEBHOOK_EVENTS:
            return []
        with self._lock:
            subs = [s for s in self._storage.load_webhook_subscribers(active_only=True) if ev in s["events"]]
        if not subs:
            return []

        deliveries: list[dict] = []
        for sub in subs:
            ts = _utc_now()
            payload = format_payload(ev, sub["format"], data, ts)
            raw_bytes = audit.canonical(payload)
            payload_hash = hashlib.sha256(raw_bytes).hexdigest()
            sig = sign_payload(sub["secret"], raw_bytes)
            delivery_id = "dlv_" + secrets.token_hex(8)
            http_status: int | None = None

            if sub["dry_run"]:
                status = "CAPTURED_DRY_RUN"
            else:
                req = urllib.request.Request(
                    sub["target_url"],
                    data=raw_bytes,
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "X-CollectIQ-Event": ev,
                        "X-CollectIQ-Signature": sig,
                        "X-CollectIQ-Delivery-Id": delivery_id,
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                        http_status = int(resp.status)
                        status = "DELIVERED" if 200 <= http_status < 300 else "FAILED"
                except urllib.error.HTTPError as exc:
                    http_status = int(exc.code)
                    status = "FAILED"
                    exc.close()
                except Exception:
                    http_status = None
                    status = "FAILED"

            rec = {
                "delivery_id": delivery_id,
                "subscriber_id": sub["id"],
                "event_type": ev,
                "format": sub["format"],
                "target_url": sub["target_url"],
                "status": status,
                "http_status": http_status,
                "signature": sig,
                "payload_hash": payload_hash,
                "payload_json": raw_bytes.decode("utf-8"),
                "timestamp_utc": ts,
            }
            with self._lock:
                self._storage.record_webhook_delivery(rec)
            deliveries.append({k: v for k, v in rec.items() if k != "payload_json"} | {"payload": payload})
        return deliveries


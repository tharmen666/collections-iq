"""Role-based authentication and HMAC-SHA256 signed session tokens (stdlib only).

Defines three roles:
  - AGENT    : view queue, use copilot, record outcomes, create PTPs, draft AOD/handover packs
  - APPROVER : approve/reject HITL AOD & handover packs (maker-checker enforced), publish strategies
  - AUDITOR  : read-only access to all screens, audit verification, and certificate downloads
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie

ROLES = ("AGENT", "APPROVER", "AUDITOR")
COOKIE_NAME = "collectiq_session"
_PBKDF2_ITER = 100_000


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(txt: str) -> bytes:
    pad = "=" * (-len(txt) % 4)
    return base64.urlsafe_b64decode(txt + pad)


def _hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    salt_bytes = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, _PBKDF2_ITER)
    return _b64e(salt_bytes), _b64e(digest)


def _verify_password(password: str, salt_b64: str, digest_b64: str) -> bool:
    try:
        salt_bytes = _b64d(salt_b64)
        expected = _b64d(digest_b64)
    except Exception:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, _PBKDF2_ITER)
    return hmac.compare_digest(actual, expected)


def _load_seed_users() -> dict[str, dict]:
    seeds = [
        {
            "username": "agent.thabo",
            "display_name": "Thabo Mokoena",
            "role": "AGENT",
            "password": os.environ.get("COLLECTIQ_PASS_AGENT", "agent123"),
        },
        {
            "username": "supervisor.lerato",
            "display_name": "Lerato Dlamini",
            "role": "APPROVER",
            "password": os.environ.get("COLLECTIQ_PASS_APPROVER", "approver123"),
        },
        {
            "username": "manager.kagiso",
            "display_name": "Kagiso Nkosi",
            "role": "APPROVER",
            "password": os.environ.get("COLLECTIQ_PASS_APPROVER2", "manager123"),
        },
        {
            "username": "compliance.sipho",
            "display_name": "Sipho Naidoo",
            "role": "AUDITOR",
            "password": os.environ.get("COLLECTIQ_PASS_AUDITOR", "auditor123"),
        },
    ]
    extra_raw = os.environ.get("COLLECTIQ_USERS_JSON", "").strip()
    if extra_raw:
        parsed = json.loads(extra_raw)
        if isinstance(parsed, dict):
            for uname, cfg in parsed.items():
                seeds.append({"username": uname, **cfg})
        elif isinstance(parsed, list):
            seeds.extend(parsed)

    users: dict[str, dict] = {}
    for entry in seeds:
        uname = str(entry["username"]).strip()
        role = str(entry["role"]).strip().upper()
        if not uname or role not in ROLES:
            continue
        pw = str(entry.get("password", ""))
        salt_b64, digest_b64 = _hash_password(pw)
        users[uname.lower()] = {
            "username": uname,
            "display_name": str(entry.get("display_name") or uname),
            "role": role,
            "salt": salt_b64,
            "pw_hash": digest_b64,
        }
    return users


class AuthManager:
    """Manages user authentication, HMAC-SHA256 session tokens, API keys, and revocation."""

    def __init__(self, secret: str | None = None, ttl_seconds: int = 8 * 3600, api_key: str | None = None):
        raw_secret = secret or os.environ.get("COLLECTIQ_AUTH_SECRET", "").strip() or secrets.token_hex(32)
        self._secret = raw_secret.encode("utf-8")
        raw_api_key = (api_key or os.environ.get("COLLECTIQ_API_KEY", "").strip()
                       or ("ciq_demo_" + secrets.token_hex(16)))
        self._api_key = raw_api_key
        self._ttl = int(ttl_seconds)
        self._lock = threading.RLock()
        self._users = _load_seed_users()
        self._revoked: set[str] = set()

    @property
    def secret_hex(self) -> str:
        return self._secret.decode("utf-8")

    @property
    def api_key(self) -> str:
        return self._api_key

    @property
    def api_key_hint(self) -> str:
        k = self._api_key
        if len(k) <= 10:
            return k[:2] + "..." + k[-2:]
        return f"{k[:9]}...{k[-4:]}"

    def list_users(self) -> list[dict]:
        """Return active RBAC user accounts without password hashes or salts (for SOX UAR)."""
        with self._lock:
            return [
                {
                    "username": u["username"],
                    "display_name": u["display_name"],
                    "role": u["role"],
                    "status": "ACTIVE",
                    "read_only": u["role"] == "AUDITOR",
                }
                for u in sorted(self._users.values(), key=lambda x: x["username"])
            ]

    def verify_api_key(self, headers) -> bool:
        provided = (headers.get("X-CollectIQ-API-Key") or "").strip()
        if not provided or not self._api_key:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), self._api_key.encode("utf-8"))

    @staticmethod
    def require_auth_enabled() -> bool:
        return os.environ.get("COLLECTIQ_REQUIRE_AUTH", "").strip().lower() in ("1", "true", "yes")

    def authenticate(self, username: str, password: str) -> dict | None:
        key = str(username or "").strip().lower()
        user = self._users.get(key)
        if not user or not _verify_password(str(password or ""), user["salt"], user["pw_hash"]):
            return None
        token = self.issue_token(user)
        return {
            "token": token,
            "username": user["username"],
            "display_name": user["display_name"],
            "role": user["role"],
        }

    def issue_token(self, user: dict) -> str:
        now = int(time.time())
        payload = {
            "u": user["username"],
            "name": user["display_name"],
            "role": user["role"],
            "jti": secrets.token_hex(12),
            "iat": now,
            "exp": now + self._ttl,
        }
        body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        sig = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        return f"{body}.{_b64e(sig)}"

    def verify_token(self, token: str, ignore_expiry: bool = False) -> dict | None:
        if not token or "." not in token:
            return None
        body, _, sig_b64 = token.partition(".")
        if not body or not sig_b64:
            return None
        try:
            provided_sig = _b64d(sig_b64)
            expected_sig = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(provided_sig, expected_sig):
                return None
            payload = json.loads(_b64d(body).decode("utf-8"))
        except Exception:
            return None
        role = payload.get("role")
        jti = payload.get("jti")
        exp = payload.get("exp")
        if role not in ROLES or not jti or not isinstance(exp, int):
            return None
        if not ignore_expiry and exp <= int(time.time()):
            return None
        with self._lock:
            if jti in self._revoked:
                return None
        return {
            "username": str(payload.get("u", "")),
            "display_name": str(payload.get("name", "")),
            "role": role,
            "jti": jti,
        }

    def revoke_token(self, token: str) -> bool:
        session = self.verify_token(token, ignore_expiry=True)
        if not session:
            return False
        with self._lock:
            self._revoked.add(session["jti"])
        return True

    @staticmethod
    def extract_token(headers) -> str | None:
        auth_hdr = headers.get("Authorization") or ""
        if auth_hdr.lower().startswith("bearer "):
            tok = auth_hdr[7:].strip()
            if tok:
                return tok
        x_tok = (headers.get("X-CollectIQ-Token") or "").strip()
        if x_tok:
            return x_tok
        cookie_hdr = headers.get("Cookie") or ""
        if cookie_hdr:
            cookie = SimpleCookie()
            try:
                cookie.load(cookie_hdr)
                morsel = cookie.get(COOKIE_NAME)
                if morsel and morsel.value:
                    return morsel.value.strip()
            except Exception:
                pass
        return None


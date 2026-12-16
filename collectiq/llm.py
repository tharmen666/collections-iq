"""LLM provider layer.

Off by default: the copilot runs on deterministic offline rules unless the
operator opts in with ``COLLECTIQ_LLM=claude``. That keeps demos free and makes
the GenAI path an explicit, auditable decision.

Claude is reached through the official ``anthropic`` SDK, either directly or via
Microsoft Foundry (Claude hosted on Azure, which fits a bank's Azure estate):

    COLLECTIQ_LLM=claude                         enable
    COLLECTIQ_MODEL=claude-opus-5-5              optional override
    ANTHROPIC_FOUNDRY_RESOURCE=<resource name>   optional: route via Microsoft Foundry
    (credentials: `ant auth login`, ANTHROPIC_API_KEY, or ANTHROPIC_FOUNDRY_API_KEY)

Every call asks for JSON that matches a schema (structured outputs), so the
caller always gets a dict or ``None``. ``None`` means "use the offline rules".
"""
from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("collectiq.llm")
DEFAULT_MODEL = "claude-opus-5-5"
VERIFIED_MODELS = {
    "claude-opus-5-5",
    "claude-sonnet-4-5",
    "claude-opus-4-1",
    "claude-3-7-sonnet-latest",
    "claude-3-5-sonnet-latest",
    "claude-3-5-haiku-latest",
}


class OfflineProvider:
    name = "offline"
    model = "rules"

    def complete_json(self, system: str, user: str, schema: dict, max_tokens: int = 2000):
        return None


class ClaudeProvider:
    name = "claude"

    def __init__(self, client=None, model: str | None = None, foundry: bool | None = None):
        self.model = model or os.environ.get("COLLECTIQ_MODEL", DEFAULT_MODEL)
        self.foundry = bool(os.environ.get("ANTHROPIC_FOUNDRY_RESOURCE")) if foundry is None else foundry
        if client is not None:
            self.client = client
        else:
            import anthropic  # imported lazily: the prototype runs without the SDK installed

            if self.foundry:
                self.client = anthropic.AnthropicFoundry(resource=os.environ["ANTHROPIC_FOUNDRY_RESOURCE"])
            else:
                self.client = anthropic.Anthropic(timeout=30.0)
        self.last_error: str | None = None

    def complete_json(self, system: str, user: str, schema: dict, max_tokens: int = 2000):
        params = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            # agent-facing and latency-sensitive: low effort; thinking stays adaptive (the model default)
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        )
        try:
            import anthropic
        except ImportError:  # injected test client
            anthropic = None
        try:
            if self.foundry:
                # server-side fallbacks are not offered on Foundry; a refusal falls back to offline rules
                response = self.client.messages.create(**params)
            else:
                response = self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
        except Exception as e:  # noqa: BLE001 - any provider failure degrades to offline rules
            if anthropic is not None and isinstance(e, anthropic.RateLimitError):
                self.last_error = "rate limited"
            elif anthropic is not None and isinstance(e, anthropic.AuthenticationError):
                self.last_error = "authentication failed"
            elif anthropic is not None and isinstance(e, anthropic.APIStatusError):
                self.last_error = f"API error {e.status_code}"
            elif anthropic is not None and isinstance(e, anthropic.APIConnectionError):
                self.last_error = "connection error"
            else:
                self.last_error = type(e).__name__
            log.warning("LLM call failed: %s", self.last_error)
            return None

        if response.stop_reason == "refusal":
            self.last_error = "model declined"
            return None
        if response.stop_reason == "max_tokens":
            self.last_error = "response truncated"
            return None
        text = next((b.text for b in response.content if b.type == "text"), None)
        try:
            self.last_error = None
            return json.loads(text) if text else None
        except json.JSONDecodeError:
            self.last_error = "invalid JSON"
            return None


def get_provider():
    if os.environ.get("COLLECTIQ_LLM", "offline").lower() != "claude":
        return OfflineProvider()
    configured_model = os.environ.get("COLLECTIQ_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    if configured_model not in VERIFIED_MODELS:
        log.warning(
            "Startup warning: unverified COLLECTIQ_MODEL=%r configured (verified set: %s)",
            configured_model,
            ", ".join(sorted(VERIFIED_MODELS)),
        )
    has_creds = bool(
        os.environ.get("ANTHROPIC_API_KEY", "").strip()
        or os.environ.get("ANTHROPIC_FOUNDRY_API_KEY", "").strip()
        or os.environ.get("ANTHROPIC_FOUNDRY_RESOURCE", "").strip()
    )
    if not has_creds:
        log.warning(
            "Startup warning: COLLECTIQ_LLM=claude enabled without ANTHROPIC_API_KEY / "
            "ANTHROPIC_FOUNDRY_API_KEY; falling back to offline deterministic rules if SDK auth fails."
        )
    try:
        return ClaudeProvider(model=configured_model)
    except Exception as e:  # noqa: BLE001 - SDK missing or misconfigured
        log.warning("Claude unavailable (%s); using offline rules", e)
        p = OfflineProvider()
        p.unavailable_reason = str(e)
        return p

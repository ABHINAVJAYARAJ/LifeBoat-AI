"""Config-only Featherless negotiator with deterministic policy validation and NOT LIVE fallback.

Reads ``FEATHERLESS_API_KEY`` from the process environment only. The key is never
hardcoded, logged, or included in error messages or ``repr``. Every model reply is
treated as untrusted data and gated by deterministic policy checks; if the key is
unset, the endpoint is unreachable, or a reply fails validation, negotiation falls
back to ``DeterministicFallback`` and labels the outcome ``NOT LIVE``.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from .negotiation import FALLBACK_LABEL, DeterministicFallback, Proposal, Round
from .policy import MarketError

DEFAULT_BASE_URL = "https://api.featherless.ai/v1"
DEFAULT_MODEL = "google/gemma-4-E4B-it"
DEFAULT_TIMEOUT_SECS = 10.0
MIN_TIMEOUT_SECS = 0.1
MAX_TIMEOUT_SECS = 30.0
MAX_RESPONSE_BYTES = 65_536
# A 64-hex terms_hash alone can tokenize to ~64 tokens; leave room for the JSON envelope.
MAX_COMPLETION_TOKENS = 192

Transport = Callable[[str, Mapping[str, str], bytes, float], bytes]


def _validate_base_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme == "https" and parsed.netloc:
        return cleaned
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return cleaned
    raise MarketError("FEATHERLESS_BASE_URL must use https (or http on localhost)")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirects are disallowed for Featherless API", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _default_transport(url: str, headers: Mapping[str, str], body: bytes, timeout_secs: float) -> bytes:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    with _NO_REDIRECT_OPENER.open(req, timeout=timeout_secs) as resp:  # noqa: S310 - URL scheme validated above
        return resp.read(MAX_RESPONSE_BYTES + 1)


@dataclass(frozen=True)
class FeatherlessConfig:
    """Environment-driven Featherless configuration. Never exposes ``api_key`` in repr."""

    api_key: str | None = field(default=None, repr=False)
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout_secs: float = DEFAULT_TIMEOUT_SECS

    def __post_init__(self) -> None:
        if self.api_key is not None and not isinstance(self.api_key, str):
            raise MarketError("FEATHERLESS_API_KEY must be a string")
        cleaned_key = self.api_key.strip() if self.api_key else None
        object.__setattr__(self, "api_key", cleaned_key or None)
        object.__setattr__(self, "base_url", _validate_base_url(self.base_url))
        model = self.model.strip() if isinstance(self.model, str) else ""
        if not model:
            raise MarketError("FEATHERLESS_MODEL must be non-empty")
        object.__setattr__(self, "model", model)
        if not isinstance(self.timeout_secs, (int, float)) or isinstance(self.timeout_secs, bool):
            raise MarketError("FEATHERLESS_TIMEOUT_SECS must be a number")
        if not MIN_TIMEOUT_SECS <= float(self.timeout_secs) <= MAX_TIMEOUT_SECS:
            raise MarketError(f"FEATHERLESS_TIMEOUT_SECS must be between {MIN_TIMEOUT_SECS} and {MAX_TIMEOUT_SECS}")
        object.__setattr__(self, "timeout_secs", float(self.timeout_secs))

    @property
    def configured(self) -> bool:
        return self.api_key is not None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> FeatherlessConfig:
        env = os.environ if environ is None else environ
        raw_timeout = env.get("FEATHERLESS_TIMEOUT_SECS")
        if raw_timeout is None or not raw_timeout.strip():
            timeout = DEFAULT_TIMEOUT_SECS
        else:
            try:
                timeout = float(raw_timeout)
            except ValueError as exc:
                raise MarketError("FEATHERLESS_TIMEOUT_SECS must be a valid number") from exc
        return cls(
            api_key=env.get("FEATHERLESS_API_KEY"),
            base_url=env.get("FEATHERLESS_BASE_URL") or DEFAULT_BASE_URL,
            model=env.get("FEATHERLESS_MODEL") or DEFAULT_MODEL,
            timeout_secs=timeout,
        )


@dataclass
class FallbackLatch:
    """Shared per-negotiation circuit breaker so later rounds skip API calls after any failure."""

    reason: str | None = None


class FeatherlessNegotiator:
    """Bounded Featherless negotiator gated by deterministic policy validation.

    Receives only the read-only ``Round`` of pre-validated signed tiers. Never holds
    signing keys, invents prices, or bypasses ``Market.validate_flex``. Falls back to
    ``DeterministicFallback`` whenever ``FEATHERLESS_API_KEY`` is unset, the service
    is unreachable, or a reply violates deterministic policy.
    """

    def __init__(
        self,
        *,
        role: Literal["buyer", "seller"],
        config: FeatherlessConfig | None = None,
        reservation_price_base_units: int | None = None,
        transport: Transport | None = None,
        fallback_latch: FallbackLatch | None = None,
    ):
        if role not in ("buyer", "seller"):
            raise MarketError("role must be 'buyer' or 'seller'")
        self.role = role
        self.config = FeatherlessConfig.from_env() if config is None else config
        self._fallback = DeterministicFallback(reservation_price_base_units=reservation_price_base_units)
        self._transport: Transport = _default_transport if transport is None else transport
        self._live_rounds = 0
        self._used_fallback = False
        self._fallback_reason: str | None = None if self.config.configured else "FEATHERLESS_API_KEY unset"
        self._latch = FallbackLatch() if fallback_latch is None else fallback_latch

    @property
    def live(self) -> bool:
        return self.config.configured and self._live_rounds > 0 and not self._used_fallback

    @property
    def fallback_reason(self) -> str | None:
        return self._fallback_reason

    @property
    def mode_label(self) -> str:
        if self.live:
            return f"LIVE / featherless ({self.config.model})"
        reason = self._fallback_reason or "FEATHERLESS_API_KEY unset"
        return f"{FALLBACK_LABEL} ({reason})"

    def _fallback_propose(self, round_: Round, reason: str) -> Proposal | None:
        self._used_fallback = True
        if self._fallback_reason is None:
            self._fallback_reason = reason
        if self._latch.reason is None:
            self._latch.reason = reason
        return self._fallback.propose(round_)

    def _request_payload(self, round_: Round) -> bytes:
        choices = [
            {
                "terms_hash": p.terms_hash,
                "seller_compensation_base_units": p.seller_compensation,
            }
            for p in round_.choices
        ]
        user_msg = {
            "role": self.role,
            "stage": round_.stage,
            "previous_terms_hash": round_.previous.terms_hash if round_.previous else None,
            "previous_seller_compensation_base_units": (
                round_.previous.seller_compensation if round_.previous else None
            ),
            "approved_choices": choices,
            "buyer_reservation_price_base_units": (
                self._fallback.reservation_price_base_units if self.role == "buyer" else None
            ),
        }
        system_prompt = (
            "You are a bounded compute-market negotiation assistant. "
            "Respond with strict JSON only: either "
            '{"action":"select","terms_hash":"<one of approved_choices>"} '
            'or {"action":"decline"}. Never invent prices or hashes. '
            "At stage buyer_reply, select previous_terms_hash to accept the counter, or decline."
        )
        body = {
            "model": self.config.model,
            "temperature": 0,
            "max_tokens": MAX_COMPLETION_TOKENS,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_msg, separators=(",", ":"))},
            ],
        }
        return json.dumps(body, separators=(",", ":")).encode("utf-8")

    def _parse_and_validate(self, raw: bytes, round_: Round) -> tuple[bool, Proposal | None, str | None]:
        """Parse untrusted model bytes and enforce deterministic policy checks."""
        if len(raw) > MAX_RESPONSE_BYTES:
            return False, None, "featherless invalid response"
        try:
            outer = json.loads(raw.decode("utf-8"))
            content = outer["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                return False, None, "featherless invalid response"
            text = content.strip()
            if text.startswith("```"):
                lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
                text = "\n".join(lines).strip()
            decision = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError):
            return False, None, "featherless invalid response"

        if not isinstance(decision, dict):
            return False, None, "featherless invalid response"
        action = decision.get("action")
        if action == "decline":
            return True, None, None
        if action != "select":
            return False, None, "featherless invalid response"

        terms_hash = decision.get("terms_hash")
        if not isinstance(terms_hash, str):
            return False, None, "featherless invalid response"

        by_hash = {p.terms_hash: p for p in round_.choices}
        picked = by_hash.get(terms_hash)
        if picked is None:
            return False, None, "featherless policy rejected"

        limit = self._fallback.reservation_price_base_units
        if self.role == "buyer" and limit is not None and picked.seller_compensation > limit:
            return False, None, "featherless policy rejected"
        if round_.stage == "buyer_reply" and picked != round_.previous:
            return False, None, "featherless policy rejected"

        return True, picked, None

    def propose(self, round_: Round) -> Proposal | None:
        if not self.config.configured:
            return self._fallback_propose(round_, "FEATHERLESS_API_KEY unset")
        if self._used_fallback or self._latch.reason is not None:
            return self._fallback_propose(round_, self._latch.reason or self._fallback_reason or "featherless fallback")

        url = f"{self.config.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            raw = self._transport(url, headers, self._request_payload(round_), self.config.timeout_secs)
        except urllib.error.HTTPError as exc:
            if exc.code in {301, 302, 303, 307, 308}:
                reason = f"featherless redirect blocked ({exc.code})"
            elif exc.code == 403:
                reason = "featherless http 403 forbidden"
            else:
                reason = f"featherless http {exc.code}"
            return self._fallback_propose(round_, reason)
        except (
            http.client.HTTPException,
            urllib.error.URLError,
            TimeoutError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
        ):
            return self._fallback_propose(round_, "featherless unreachable")

        ok, proposal, reason = self._parse_and_validate(raw, round_)
        if not ok:
            return self._fallback_propose(round_, reason or "featherless policy rejected")

        self._live_rounds += 1
        return proposal

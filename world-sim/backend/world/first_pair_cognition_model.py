"""Phase 10FQ — Model-backed First Pair cognition.

Implements the CognitionBackend interface for OpenAI-compatible providers.
All calls are bounded, validated, and never leak private cross-agent memory.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

from backend.world.world_terms import terms_change_line

from openai import OpenAI

from backend.world.first_pair_cognition_interface import (
    COLLAPSED_PERMITTED_ACTIONS,
    AgentContext,
    CognitionBackend,
    CognitionOutput,
)
from backend.world.first_pair_persistence import (
    CONTINUITY_MAX_CHARS,
    CONTINUITY_MAX_OPEN_QUESTIONS,
)
from backend.world.fauna import ANIMAL_FOOD_TRUST
from backend.world import survival

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAX_OBSERVATION_CHARS = 2000
_MAX_MEMORY_CHARS = 2000
_MAX_QUESTION_CHARS = 1000
_MAX_REASON_CHARS = 1000
_MAX_DECISION_CHARS = 500
_MAX_IDENTIFIER_CHARS = 128
_MAX_GOAL_UPDATES = 16
_PROMPT_HUNGER_FACT_ORDER = (
    "cooked_meal",
    "fish",
    "meat",
    "milk",
    "wild_apples",
    "edible_roots",
    "honeycomb",
    "shellfish",
    "wild_berries",
    "nuts",
    "mushrooms",
    "wild_grain",
)
_MAX_MEMORY_CANDIDATES = 16
_MAX_HUMAN_QUESTIONS = 8
_MAX_MESSAGE_CHARS = 2000
_MAX_CHARTER_CHARS = 2000
_MAX_BUILD_MATERIAL_ENTRIES = 8
_MAX_BUILD_MATERIAL_TOTAL = 64
_MAX_TARGET_CHARS = 128

_SAFE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")

# ---------------------------------------------------------------------------
# Transport retry (10IV) - NVIDIA lane only, transient failures only
# ---------------------------------------------------------------------------

_MAX_TRANSPORT_ATTEMPTS = 3
_TRANSPORT_BACKOFF_SECONDS = (5.0, 10.0)
_MAX_COMPLETION_TOKENS = 8192
_RETRYABLE_STATUS_MIN = 500
_RETRYABLE_STATUS_MAX = 599


def _is_retryable_transport_error(exc: Exception) -> bool:
    """True only for transient transport failures: provider/header timeout,
    connection timeout/reset, HTTP 429, HTTP 5xx. Authentication,
    authorization, configuration, and model errors (4xx) are never retried."""
    from openai import APIConnectionError, APIStatusError, APITimeoutError

    if isinstance(exc, (APITimeoutError, APIConnectionError)):
        return True
    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        if status is None:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
        if isinstance(status, int):
            return status == 429 or (
                _RETRYABLE_STATUS_MIN <= status <= _RETRYABLE_STATUS_MAX
            )
    return False


def _redact_secret_text(text: str, config: ProviderConfig) -> str:
    """Strip any occurrence of the configured credential from error text so
    recorded transport errors never expose secrets."""
    if config.api_key and config.api_key in text:
        return text.replace(config.api_key, "[REDACTED]")
    return text


def load_key_pool(env: dict, *names: str,
                  denylist: set[str] | None = None) -> list[str]:
    """Ordered credential pool from env: comma/newline-separated lists first,
    then legacy single keys, de-duplicated, empties dropped.

    `load_key_pool(env, "OPENROUTER_API_KEYS", "OPENROUTER_API_KEY")` —
    plural list wins position, legacy single appends if distinct. An empty
    pool is a valid answer (caller fails closed); never a default key.

    `denylist` holds fingerprints (see `key_fingerprint`) of dead keys.
    Denied keys are skipped silently — reporting counts, never values.
    """
    pool: list[str] = []
    for name in names:
        raw = (env.get(name) or "")
        if not isinstance(raw, str):
            continue
        for part in raw.replace("\r", "\n").replace(",", "\n").split("\n"):
            key = part.strip().strip('"').strip("'")
            if key and key not in pool:
                pool.append(key)
    if denylist:
        pool, _skipped = _filter_denied(pool, denylist)
    return pool


def _redact_pool_keys(text: str, keys: list[str]) -> str:
    for key in keys:
        if key and key in text:
            text = text.replace(key, "[REDACTED]")
    return text


def key_fingerprint(key: str) -> str:
    """Irreversible identity for a credential: sha256 hex. Safe to persist
    in denylists, reports, and logs — no key material is recoverable from
    it, and equality still detects the same key."""
    import hashlib

    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# Denylist of dead credentials, fingerprints only. Lives beside the sim
# vault, gitignored. The cognition path reads it on every runner start
# (each heartbeat is a fresh process) and appends to it when a credential
# proves dead, so a revoked key is paid for once, not once per heartbeat.
# Anchored to this module, not the working directory: the detached runner
# is launched from the repo root, one level above the sim.
_DEADKEYS_PATH = Path(__file__).resolve().parents[2] / ".env.deadkeys"


def load_denylist_file(path: Path | None = None) -> set[str]:
    """Fingerprints of credentials known dead. Unreadable file is an empty
    denylist, never a reason to refuse work: the worst case of ignoring it
    is retrying a key that fails, which rotation already handles."""
    p = Path(path) if path else Path(_DEADKEYS_PATH)
    try:
        return {line.strip() for line in p.read_text(encoding="utf-8").splitlines()
                if line.strip()}
    except OSError:
        return set()


def record_dead_key_file(key: str, path: Path | None = None) -> bool:
    """Append a dead credential's fingerprint. Returns True when newly
    written. Never writes, logs, or returns key material."""
    fp = key_fingerprint(key)
    p = Path(path) if path else Path(_DEADKEYS_PATH)
    existing = load_denylist_file(p)
    if fp in existing:
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(fp + "\n")
        return True
    except OSError:
        return False


def _lane_key_family(config: "ProviderConfig") -> str:
    """Which credential POOL belongs to this lane.

    Phase 10SS. `build_lane_key_pool` keys off the provider TYPE, but a lane
    configured from the vault resolves as ``explicit_url``, which maps to NO
    pool -- which is why the vault's key pools were inert for the heartbeat no
    matter how many keys it held. Prefer the family the runner exported; fall
    back to the endpoint, so a lane configured outside `build_clean_env` still
    finds its own pool.
    """
    kind = (os.environ.get("GENESIS_FIRST_PAIR_KEY_KIND", "") or "").strip().lower()
    if kind in ("nvidia", "openrouter"):
        return kind
    base = (getattr(config, "base_url", "") or "").lower()
    if "nvidia.com" in base:
        return "nvidia"
    if "openrouter.ai" in base:
        return "openrouter"
    return (getattr(config, "provider_type", "") or "")


def build_lane_key_pool(provider_type: str,
                        denylist: set[str] | None = None) -> list[str]:
    """Credential pool for a provider lane, ordered, denylisted, deduped.

    `openrouter` reads OPENROUTER_API_KEYS then the singular
    OPENROUTER_API_KEY; `nvidia` reads NVIDIA_API_KEYS then
    NVIDIA_API_KEY. An empty result is a valid answer and the caller fails
    closed — there is never a default or invented key.
    """
    names = {
        "openrouter": ("OPENROUTER_API_KEYS", "OPENROUTER_API_KEY"),
        "nvidia": ("NVIDIA_API_KEYS", "NVIDIA_API_KEY"),
    }.get(provider_type, ())
    if not names:
        return []
    return load_key_pool(os.environ, *names, denylist=denylist)


def _filter_denied(keys: list[str], denylist: set[str] | None) -> tuple[list[str], int]:
    if not denylist:
        return list(keys), 0
    kept = [k for k in keys if key_fingerprint(k) not in denylist]
    return kept, len(keys) - len(kept)


def _extract_text(response: Any) -> str | None:
    try:
        choices = getattr(response, "choices", None) or []
        if not choices:
            return None
        return getattr(choices[0].message, "content", "") or None
    except Exception:
        return None


class _EmptyTransportResponse(Exception):
    """200 with no usable content: the empty_response transient."""


def _content_failure(response: Any) -> str | None:
    """Classify a SERVED response that carries no usable content.

    A lane that answers 200 with an empty body has failed, and it failed in
    the one way that used to skip the fallback entirely (2026-09-30:
    `empty_response` for 33 consecutive heartbeats while the degradation
    path sat unused two branches below). Returns the failure class, or None
    when the response carries content a repair round can work with.

    Distinguishes the token cap (`finish_reason == "length"`) from a mute
    provider: the first is a budget fact, the second is a lane fact, and
    they read differently in the evidence.
    """
    try:
        choices = getattr(response, "choices", None) or []
        if not choices:
            return "no_choices_in_response"
        choice = choices[0]
        msg = getattr(choice, "message", None)
        raw_text = getattr(msg, "content", None) or getattr(msg, "reasoning", None)
        finish_reason = getattr(choice, "finish_reason", None)
    except Exception:
        return "no_choices_in_response"
    if not raw_text or not str(raw_text).strip():
        if finish_reason == "length":
            return "max_tokens_truncated_response"
        return "empty_response"
    return None


def call_with_key_rotation(make_client, model: str, messages: list[dict],
                           keys: list[str], temperature: float,
                           max_tokens: int,
                           on_dead_key=None) -> tuple[str | None, str | None]:
    """One model call across a credential pool. Returns (text, None) or
    (None, redacted_error).

    Rotation policy, each step bounded:
      * 429 → the key's quota is spent: rotate immediately, never retry it.
      * timeout/5xx/empty-choices → transient: one same-key retry, then rotate.
      * 401/403 → the key is DEAD: `on_dead_key(key_index)` fires so the
        caller can persist the fingerprint, then rotate. Only pool
        exhaustion fails closed.
      * anything else → fail fast, no rotation.
    Total attempts are bounded by the pool (2 per key). An empty pool fails
    closed without touching the network. Every pool key is redacted from the
    error, not just the active one.
    """
    if not keys:
        return None, "no provider keys in pool: refusing network call"
    last_error = "unknown transport failure"
    per_key_budget = 2
    for key_index, _key in enumerate(keys):
        try:
            client = make_client(key_index)
        except Exception as exc:
            last_error = f"client construction failed: {type(exc).__name__}"
            continue
        attempts = 0
        while attempts < per_key_budget:
            attempts += 1
            try:
                text = _extract_text(client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                ))
                if not text:
                    raise _EmptyTransportResponse("empty choices")
                return text, None
            except Exception as exc:
                # Empty responses ride the transient path (same-key retry,
                # then rotate) — they are congestion, not spent quota.
                # Any API STATUS error rotates: 429 (spent quota), 5xx after
                # its same-key retry, and 4xx including 401. A 401 on one key
                # is a dead key, not a config error — the pool exists exactly
                # so one dead credential never stops the run. Only non-status
                # exceptions (unknown shapes) fail fast.
                from openai import APIStatusError as _SE

                if type(exc).__name__ == "_EmptyTransportResponse":
                    rotate_now = False
                elif isinstance(exc, _SE):
                    rotate_now = True
                    if _status_is_dead(exc) and on_dead_key is not None:
                        try:
                            on_dead_key(key_index)
                        except Exception:
                            pass  # bookkeeping must never break transport
                elif not _is_retryable_transport_error(exc):
                    return None, _redact_pool_keys(
                        f"{type(exc).__name__}: {exc}", keys)
                else:
                    rotate_now = _is_429(exc)
                last_error = f"{type(exc).__name__}: {exc}"
                if rotate_now:
                    break
                if attempts < per_key_budget:
                    time.sleep(_TRANSPORT_BACKOFF_SECONDS[min(
                        attempts - 1, len(_TRANSPORT_BACKOFF_SECONDS) - 1)])
        last_error = _redact_pool_keys(last_error, keys)
    return None, _redact_pool_keys(last_error, keys)


def _status_is_dead(exc: Exception) -> bool:
    """401/403: the credential itself is rejected. Distinct from 429 (quota
    will reset) and 5xx (provider is ill). Only dead keys are denylisted —
    a spent key must come back next run."""
    from openai import APIStatusError

    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        if status is None:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
        return status in (401, 403)
    return False


def _is_429(exc: Exception) -> bool:
    from openai import APIStatusError

    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        if status is None:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
        return status == 429
    return "429" in str(exc) or "rate limit" in str(exc).casefold()

# Contamination markers — casefolded for case-insensitive matching
_FORBIDDEN_MARKERS = (
    "true_map",
    "known_map",
    "hidden_substrate",
    "world-sim/data",
    "world_sim/data",
    "/root",
    "/home",
    "/etc",
    "/var",
    "/proc",
    "/sys",
    "api_key",
    "access_token",
    "password",
    "secret",
    "private_config",
    ".env",
)

# Windows drive-letter patterns (case-insensitive)
_WINDOWS_DRIVE_RE = re.compile(r"^[a-z]:\\", re.IGNORECASE)

# Required top-level fields for model output
_REQUIRED_TOP_FIELDS = frozenset({
    "observation_summary",
    "self_model_update",
    "goal_updates",
    "proposed_action",
    "memory_candidates",
    "questions_for_humans",
    "uncertainty",
    "decision_summary",
    "confidence",
})

# Optional top-level fields: accepted when present and well-formed, never
# required, and malformed values are error notes that must not veto the
# proposed action (docs/continuity_slot_spec.md §4).
_OPTIONAL_TOP_FIELDS = frozenset({
    "continuity_update",
    "message",
})

# A free message is exactly the shape `leave_public_message` already takes,
# minus the action_type: {"recipient", "message"}. Bounded like the action
# it shadows — one message, and not an essay.
_MESSAGE_FIELDS = frozenset({"recipient", "message"})
_MAX_MESSAGE_CHARS = 2000

_VALID_STATUSES = frozenset({"active", "completed", "abandoned", "in_progress"})
_VALID_URGENCY = frozenset({"low", "medium", "high"})
_VALID_ACTIONS = frozenset({
    "no_action",
    "create_public_object",
    "inspect_public_object",
    "modify_owned_public_object",
    "leave_public_message",
    "ask_human",
    "request_capability",
    "move",
    "gather",
    "revise_charter",
    "build",
    "use_object",
    "eat",
    "drink",
    "attack",
    "offer_food",
    "milk_animal",
    "hew_timber",
    "plant_crop",
    "harvest_crop",
    "give",
})


# ---------------------------------------------------------------------------
# Provider configuration (delegated to lightweight stdlib provider_resolver)
# ---------------------------------------------------------------------------

from backend.world.provider_resolver import (
    ProviderConfig,
    ProviderError,
    _check_url,
    resolve_provider,
    resolve_fallback_provider,
)


# ---------------------------------------------------------------------------
# Sanitise provider exceptions
# ---------------------------------------------------------------------------

_PROVIDER_SAFE_MESSAGE_RE = re.compile(r"[^\x20-\x7e]")


def _failure_evidence(raw_text: str | None, limit: int = 300) -> str:
    """A bounded, redacted head of a response that could not be used.

    Phase 10SP. `no_valid_json_in_response` was 39.5% of all model errors and was
    a VERDICT with no evidence: the raw text was discarded inside
    `_call_model_with_repair`, so the one class that needed diagnosis could only
    be counted. 300 characters is enough to tell apart the three shapes it hides
    -- the model answered in prose, in the wrong JSON shape, or in a chain of
    thought -- without persisting a whole completion per failure.

    Goes through the same sanitiser as any provider error, so an echoed
    credential is redacted and a runaway completion is truncated. Never raises:
    diagnostics must not break a heartbeat.
    """
    try:
        if not raw_text or not isinstance(raw_text, str) or not raw_text.strip():
            return ""
        head = sanitize_provider_error(Exception(raw_text.strip()[:limit]))
        return f" | raw: {head}"
    except Exception:
        return ""


def sanitize_provider_error(exc: Exception) -> str:
    msg = str(exc)
    # Strip any non-printable characters
    msg = _PROVIDER_SAFE_MESSAGE_RE.sub("?", msg)
    # Truncate to a safe length
    if len(msg) > 500:
        msg = msg[:500] + "..."
    # Strip anything that looks like a key/token
    msg = re.sub(r"(?i)(sk-[a-z0-9-]{10,})[a-z0-9-]+", r"\1***", msg)
    msg = re.sub(r"(?i)(nvapi-)[a-z0-9-]+", r"\1***", msg)
    msg = re.sub(r"(?i)(key|token|password|secret)=[^\s&]+", r"\1=***", msg)
    return msg


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _is_safe_id(value: str) -> bool:
    return bool(isinstance(value, str) and _SAFE_ID_PATTERN.match(value))


def _casefolded_contaminated(text: str) -> bool:
    lowered = text.casefold()
    for marker in _FORBIDDEN_MARKERS:
        if marker in lowered:
            return True
    if _WINDOWS_DRIVE_RE.match(text.strip()):
        return True
    return False


def _check_length(value: str, max_chars: int, field_name: str) -> str | None:
    if not isinstance(value, str):
        return f"{field_name}:not_a_string"
    if len(value) > max_chars:
        return f"{field_name}:exceeds_{max_chars}_chars"
    return None


def _reject_unknown_fields(
    raw: dict, allowed: frozenset[str], prefix: str = ""
) -> list[str]:
    errors: list[str] = []
    for key in raw:
        if key not in allowed:
            errors.append(f"{prefix}unknown_field:{key}" if prefix else f"unknown_field:{key}")
    return errors


# ---------------------------------------------------------------------------
# Action-specific exact schemas
# ---------------------------------------------------------------------------

_ACTION_SCHEMAS: dict[str, frozenset[str]] = {
    "no_action": frozenset({"action_type"}),
    "create_public_object": frozenset({
        "action_type", "object_id", "object_type", "description", "tile_id",
    }),
    "inspect_public_object": frozenset({"action_type", "target_object_id"}),
    "modify_owned_public_object": frozenset({
        "action_type", "target_object_id", "modifications",
    }),
    "leave_public_message": frozenset({"action_type", "message", "recipient"}),
    "ask_human": frozenset({
        "action_type", "question_id", "question", "reason_for_asking",
        "related_goal_id", "requested_human_capability", "urgency",
    }),
    "request_capability": frozenset({"action_type", "capability_id", "capability_reason"}),
    "move": frozenset({"action_type", "target_tile", "reason"}),
    "gather": frozenset({"action_type", "resource_kind", "reason"}),
    "revise_charter": frozenset({"action_type", "charter_text"}),
    "build": frozenset({
        "action_type", "object_id", "object_type", "description",
        "tile_id", "materials", "addon_to", "reason",
    }),
    # use_object: deposit/extract require materials, inspect does not.
    # The schema accepts the union; the runtime rejects an operation
    # that is missing its own required field.
    "use_object": frozenset({
        "action_type", "target_object_id", "target_id", "operation", "materials", "reason",
    }),
    # eat: epistemic.4 — consume food from belongings to satisfy hunger.
    "eat": frozenset({"action_type", "resource_kind", "reason", "food_type", "food", "item"}),
    "drink": frozenset({"action_type", "source", "resource_kind", "target_object_id", "reason"}),
    "attack": frozenset({"action_type", "target_id", "reason"}),
    "offer_food": frozenset({"action_type", "target_id", "resource_kind", "reason"}),
    "milk_animal": frozenset({"action_type", "target_id", "reason"}),
    "hew_timber": frozenset({"action_type", "reason", "tool", "tile_id", "target_id"}),
    "plant_crop": frozenset({"action_type", "target_id", "target_object_id", "resource_kind", "reason"}),
    "harvest_crop": frozenset({"action_type", "target_id", "target_object_id", "reason"}),
    "give": frozenset({"action_type", "materials", "resource_kind", "amount", "recipient", "reason"}),
}


def validate_action_exact(raw: dict, context_agent_id: str) -> list[str]:
    errors: list[str] = []
    at = raw.get("action_type")
    if at not in _VALID_ACTIONS:
        return ["invalid_action_type"]

    allowed = _ACTION_SCHEMAS[at]
    errors.extend(_reject_unknown_fields(raw, allowed, "action"))

    if at == "no_action":
        return errors

    if at == "create_public_object":
        for f in ("object_id", "object_type", "description", "tile_id"):
            val = raw.get(f, "")
            if not isinstance(val, str) or not val.strip():
                errors.append(f"action:empty_{f}")
        oid = raw.get("object_id", "")
        if oid and not _is_safe_id(oid):
            errors.append("action:unsafe_object_id")
        desc = raw.get("description", "")
        if isinstance(desc, str):
            err = _check_length(desc, _MAX_OBSERVATION_CHARS, "action:description")
            if err:
                errors.append(err)
            elif _casefolded_contaminated(desc):
                errors.append("action:contaminated_description")

    elif at == "inspect_public_object":
        tid = raw.get("target_object_id", "")
        if not isinstance(tid, str) or not tid.strip():
            errors.append("action:empty_target_object_id")

    elif at == "modify_owned_public_object":
        tid = raw.get("target_object_id", "")
        if not isinstance(tid, str) or not tid.strip():
            errors.append("action:empty_target_object_id")
        mods = raw.get("modifications")
        if not isinstance(mods, dict):
            errors.append("action:modifications_not_a_dict")
        else:
            for key in mods:
                if key in ("object_id", "creator_agent_id", "created_heartbeat"):
                    errors.append(f"action:cannot_modify_{key}")

    elif at == "leave_public_message":
        msg = raw.get("message", "")
        if not isinstance(msg, str) or not msg.strip():
            errors.append("action:empty_message")
        if isinstance(msg, str):
            err = _check_length(msg, _MAX_MESSAGE_CHARS, "action:message")
            if err:
                errors.append(err)
            elif _casefolded_contaminated(msg):
                errors.append("action:contaminated_message")
        rec = raw.get("recipient", "")
        if not isinstance(rec, str) or not rec.strip():
            errors.append("action:empty_recipient")

    elif at == "ask_human":
        for f in ("question_id", "question", "reason_for_asking"):
            val = raw.get(f, "")
            if not isinstance(val, str) or not val.strip():
                errors.append(f"action:empty_{f}")
        qid = raw.get("question_id", "")
        if qid and not _is_safe_id(qid):
            errors.append("action:unsafe_question_id")
        q = raw.get("question", "")
        if isinstance(q, str):
            err = _check_length(q, _MAX_QUESTION_CHARS, "action:question")
            if err:
                errors.append(err)
        rfa = raw.get("reason_for_asking", "")
        if isinstance(rfa, str):
            err = _check_length(rfa, _MAX_REASON_CHARS, "action:reason_for_asking")
            if err:
                errors.append(err)
        urg = raw.get("urgency", "low")
        if urg not in _VALID_URGENCY:
            errors.append("action:invalid_urgency")
        related = raw.get("related_goal_id")
        if related is not None and (not isinstance(related, str) or not _is_safe_id(related)):
            errors.append("action:invalid_related_goal_id")

    elif at == "request_capability":
        cap_id = raw.get("capability_id", "")
        if not isinstance(cap_id, str) or not cap_id.strip():
            errors.append("action:empty_capability_id")
        cap_reason = raw.get("capability_reason", "")
        if not isinstance(cap_reason, str) or not cap_reason.strip():
            errors.append("action:empty_capability_reason")

    elif at == "move":
        tt = raw.get("target_tile", "")
        if not isinstance(tt, str) or not tt.strip():
            errors.append("action:empty_target_tile")
        err = _check_length(tt, _MAX_TARGET_CHARS, "action:target_tile")
        if err:
            errors.append(err)

    elif at == "gather":
        rk = raw.get("resource_kind", "")
        if not isinstance(rk, str) or not rk.strip():
            errors.append("action:empty_resource_kind")
        err = _check_length(rk, _MAX_TARGET_CHARS, "action:resource_kind")
        if err:
            errors.append(err)

    elif at == "eat":
        rk = raw.get("resource_kind") or raw.get("food_type") or raw.get("food") or raw.get("item") or ""
        if not isinstance(rk, str) or not rk.strip():
            errors.append("action:empty_resource_kind")
        else:
            raw["resource_kind"] = rk.strip()
            err = _check_length(raw["resource_kind"], _MAX_TARGET_CHARS, "action:resource_kind")
            if err:
                errors.append(err)

    elif at == "drink":
        reason = raw.get("reason")
        if reason is not None:
            err = _check_length(reason, _MAX_REASON_CHARS, "action:reason")
            if err:
                errors.append(err)
            elif _casefolded_contaminated(reason):
                errors.append("action:contaminated_reason")
        source = raw.get("source")
        if source is not None:
            if not isinstance(source, str) or not source.strip():
                errors.append("action:empty_source")
            else:
                raw["source"] = source.strip()
                err = _check_length(raw["source"], _MAX_TARGET_CHARS, "action:source")
                if err:
                    errors.append(err)
        target_object_id = raw.get("target_object_id")
        if target_object_id is not None:
            if not isinstance(target_object_id, str) or not target_object_id.strip() or not _is_safe_id(target_object_id):
                errors.append("action:invalid_target_object_id")
        resource_kind = raw.get("resource_kind")
        if resource_kind is not None:
            if not isinstance(resource_kind, str) or not resource_kind.strip():
                errors.append("action:empty_resource_kind")
            elif resource_kind.strip() not in ("fresh_water", "fresh water", "freshwater"):
                errors.append("action:invalid_drink_resource")

    elif at == "revise_charter":
        ct = raw.get("charter_text", "")
        if not isinstance(ct, str) or not ct.strip():
            errors.append("action:empty_charter_text")
        else:
            err = _check_length(ct, _MAX_CHARTER_CHARS, "action:charter_text")
            if err:
                errors.append(err)
            elif _casefolded_contaminated(ct):
                errors.append("action:contaminated_charter_text")

    elif at == "build":
        for f in ("object_id", "object_type", "description", "tile_id"):
            val = raw.get(f, "")
            if not isinstance(val, str) or not val.strip():
                errors.append(f"action:empty_{f}")
        oid = raw.get("object_id", "")
        if oid and not _is_safe_id(oid):
            errors.append("action:unsafe_object_id")
        desc = raw.get("description", "")
        if isinstance(desc, str):
            err = _check_length(desc, _MAX_OBSERVATION_CHARS, "action:description")
            if err:
                errors.append(err)
            elif _casefolded_contaminated(desc):
                errors.append("action:contaminated_description")
        mats = raw.get("materials")
        if mats is not None and not isinstance(mats, dict):
            errors.append("action:materials_not_a_dict")
        elif isinstance(mats, dict):
            if len(mats) > _MAX_BUILD_MATERIAL_ENTRIES:
                errors.append("action:too_many_materials")
            total = 0
            for kind, amount in mats.items():
                if not isinstance(kind, str) or not kind.strip():
                    errors.append("action:bad_material_kind")
                    continue
                # Phase 10TY: an EMPTY dict and a ZERO amount are NOT errors.
                # A lean-to's stage plan is {foundation: {timber: 1}, frame: {},
                # walls: {}, roofed: {}, finished: {}} -- every stage after the
                # foundation is FREE, so declaring 0 is the correct declaration,
                # and rejecting it made a lean-to unfinishable: 57 build
                # failures in 200 heartbeats on 2026-11-22. The RUNTIME enforces
                # cost (a new build with 0 materials is refused with its rung
                # floor), so this does not weaken the contract.
                if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                    # Phase 10TU: NAME THE VALUE. The message said which material
                    # was wrong and never what was wrong with it, so the repair
                    # round could not tell the model what to change and it
                    # repeated the same mistake. Same defect as 10SH's refusal
                    # that printed a different number than it enforced.
                    errors.append(
                        f"action:bad_material_amount_{kind}:{str(amount)[:24]}")
                    continue
                total += amount
            if total > _MAX_BUILD_MATERIAL_TOTAL:
                errors.append("action:materials_total_too_large")
        addon_to = raw.get("addon_to")
        if addon_to is not None:
            if not isinstance(addon_to, str) or not addon_to.strip() or not _is_safe_id(addon_to):
                errors.append("action:unsafe_addon_to")

    elif at == "use_object":
        if "target_object_id" not in raw and isinstance(raw.get("target_id"), str):
            raw["target_object_id"] = raw["target_id"]

    elif at == "offer_food":
        for field_name in ("target_id", "resource_kind", "reason"):
            value = raw.get(field_name, "")
            if not isinstance(value, str) or not value.strip():
                errors.append(f"action:empty_{field_name}")
        food = raw.get("resource_kind", "")
        if isinstance(food, str) and food not in ANIMAL_FOOD_TRUST:
            errors.append("action:invalid_animal_food")

    elif at == "milk_animal":
        for field_name in ("target_id", "reason"):
            value = raw.get(field_name, "")
            if not isinstance(value, str) or not value.strip():
                errors.append(f"action:empty_{field_name}")

    elif at == "hew_timber":
        reason = raw.get("reason")
        if reason is not None:
            err = _check_length(reason, _MAX_REASON_CHARS, "action:reason")
            if err:
                errors.append(err)
            elif _casefolded_contaminated(reason):
                errors.append("action:contaminated_reason")
        tool = raw.get("tool")
        if tool is not None:
            err = _check_length(tool, _MAX_TARGET_CHARS, "action:tool")
            if err:
                errors.append(err)
            elif _casefolded_contaminated(tool):
                errors.append("action:contaminated_tool")

    elif at == "plant_crop":
        tid = raw.get("target_id") or raw.get("target_object_id") or ""
        if not isinstance(tid, str) or not tid.strip():
            errors.append("action:empty_target_id")
        else:
            raw["target_id"] = tid.strip()
            err = _check_length(raw["target_id"], _MAX_TARGET_CHARS, "action:target_id")
            if err:
                errors.append(err)
        rk = raw.get("resource_kind", "")
        if not isinstance(rk, str) or not rk.strip():
            errors.append("action:empty_resource_kind")
        else:
            err = _check_length(rk, _MAX_TARGET_CHARS, "action:resource_kind")
            if err:
                errors.append(err)

    elif at == "harvest_crop":
        tid = raw.get("target_id") or raw.get("target_object_id") or ""
        if not isinstance(tid, str) or not tid.strip():
            errors.append("action:empty_target_id")
        else:
            raw["target_id"] = tid.strip()
            err = _check_length(raw["target_id"], _MAX_TARGET_CHARS, "action:target_id")
            if err:
                errors.append(err)

    elif at == "give":
        mats = raw.get("materials")
        rk = raw.get("resource_kind")
        if mats is not None:
            if not isinstance(mats, dict) or not mats:
                errors.append("action:empty_materials")
            else:
                total = 0
                for kind, qty in mats.items():
                    if not isinstance(kind, str) or not kind.strip():
                        errors.append("action:empty_material_kind")
                        continue
                    if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
                        errors.append(f"action:bad_material_amount_{kind}:{str(qty)[:24]}")
                        continue
                    total += qty
                if total > _MAX_BUILD_MATERIAL_TOTAL:
                    errors.append("action:materials_total_too_large")
        elif isinstance(rk, str) and rk.strip():
            err = _check_length(rk, _MAX_TARGET_CHARS, "action:resource_kind")
            if err:
                errors.append(err)
            amt = raw.get("amount", 1)
            if not isinstance(amt, int) or isinstance(amt, bool) or amt <= 0:
                errors.append(f"action:bad_amount:{str(amt)[:24]}")
            elif amt > _MAX_BUILD_MATERIAL_TOTAL:
                errors.append("action:materials_total_too_large")
        else:
            errors.append("action:missing_give_items")
        for opt_field, max_len in (("recipient", _MAX_TARGET_CHARS), ("reason", _MAX_REASON_CHARS)):
            val = raw.get(opt_field)
            if val is not None:
                err = _check_length(val, max_len, f"action:{opt_field}")
                if err:
                    errors.append(err)
                elif _casefolded_contaminated(val):
                    errors.append(f"action:contaminated_{opt_field}")

    return errors


# ---------------------------------------------------------------------------
# Model Output validation
# ---------------------------------------------------------------------------


@dataclass
class ModelOutput:
    observation_summary: str = ""
    self_model_update: str | None = None
    goal_updates: list[dict] = field(default_factory=list)
    proposed_action: dict | None = None
    memory_candidates: list[dict] = field(default_factory=list)
    questions_for_humans: list[dict] = field(default_factory=list)
    # Free speech (docs/free_messaging_spec.md). One optional message per
    # heartbeat that rides ALONGSIDE proposed_action instead of consuming
    # the single action slot — the budget problem that ended their
    # communication after 360 messages.
    message: dict | None = None
    uncertainty: str = ""
    decision_summary: str = ""
    confidence: float = 0.0
    continuity_update: dict | None = None
    validation_errors: list[str] = field(default_factory=list)
    is_valid: bool = False


def validate_model_output(raw: dict, context_agent_id: str) -> ModelOutput:
    errors: list[str] = []
    output = ModelOutput()

    # --- Reject unknown top-level fields ---
    errors.extend(_reject_unknown_fields(
        raw, _REQUIRED_TOP_FIELDS | _OPTIONAL_TOP_FIELDS))

    # --- Reject missing fields ---
    for f in _REQUIRED_TOP_FIELDS:
        if f not in raw:
            errors.append(f"missing_field:{f}")

    # --- observation_summary ---
    obs = raw.get("observation_summary")
    if isinstance(obs, str):
        err = _check_length(obs, _MAX_OBSERVATION_CHARS, "observation_summary")
        if err:
            errors.append(err)
        elif not obs.strip():
            errors.append("observation_summary:empty")
        elif _casefolded_contaminated(obs):
            errors.append("observation_summary:contaminated")
        else:
            output.observation_summary = obs
    elif "observation_summary" in raw:
        errors.append("observation_summary:wrong_type")

    # --- self_model_update (optional string or null) ---
    smu = raw.get("self_model_update")
    if smu is not None and smu != "":
        if isinstance(smu, str):
            if _casefolded_contaminated(smu):
                errors.append("self_model_update:contaminated")
            elif len(smu) > _MAX_OBSERVATION_CHARS:
                errors.append(f"self_model_update:exceeds_{_MAX_OBSERVATION_CHARS}_chars")
            else:
                output.self_model_update = smu
        else:
            errors.append("self_model_update:wrong_type")

    # --- continuity_update (optional piggyback metadata) ---
    # Malformed metadata is an error NOTE, never a veto: the proposed action
    # below is parsed independently. Context must not be able to veto action.
    cu = raw.get("continuity_update")
    if cu is not None:
        cu_errors_before = len(errors)
        if not isinstance(cu, dict):
            errors.append("continuity:not_a_dict")
        else:
            errors.extend(_reject_unknown_fields(
                cu, frozenset({"continuing", "paused", "completed",
                               "open_questions"}), "continuity"))
            for slot in ("continuing", "paused", "completed"):
                if slot in cu:
                    val = cu[slot]
                    if not isinstance(val, str):
                        errors.append(f"continuity:{slot}_not_a_string")
                    elif len(val) > CONTINUITY_MAX_CHARS:
                        errors.append(
                            f"continuity:{slot}_exceeds_"
                            f"{CONTINUITY_MAX_CHARS}_chars")
                    elif val.strip() and _casefolded_contaminated(val):
                        errors.append(f"continuity:contaminated_{slot}")
            if "open_questions" in cu:
                qs = cu["open_questions"]
                if not isinstance(qs, list):
                    errors.append("continuity:open_questions_not_a_list")
                elif len(qs) > CONTINUITY_MAX_OPEN_QUESTIONS:
                    errors.append(
                        f"continuity:too_many_open_questions_"
                        f"(max_{CONTINUITY_MAX_OPEN_QUESTIONS})")
                else:
                    for i, q in enumerate(qs):
                        if not isinstance(q, str) or not q.strip():
                            errors.append(
                                f"continuity:open_questions[{i}]_not_a_string")
                        elif len(q) > CONTINUITY_MAX_CHARS:
                            errors.append(
                                f"continuity:open_questions[{i}]_exceeds_"
                                f"{CONTINUITY_MAX_CHARS}_chars")
                        elif _casefolded_contaminated(q):
                            errors.append(
                                f"continuity:contaminated_open_questions[{i}]")
            if cu_errors_before == len(errors):
                output.continuity_update = {
                    k: cu[k] for k in ("continuing", "paused", "completed",
                                       "open_questions") if k in cu
                }

    # --- goal_updates ---
    gu_list = raw.get("goal_updates")
    if isinstance(gu_list, list):
        if len(gu_list) > _MAX_GOAL_UPDATES:
            errors.append(f"goal_updates:exceeds_{_MAX_GOAL_UPDATES}")
        else:
            for i, gu in enumerate(gu_list):
                if not isinstance(gu, dict):
                    errors.append(f"goal_updates[{i}]:not_a_dict")
                    continue
                # Reject unknown fields in goal update
                errors.extend(_reject_unknown_fields(
                    gu, frozenset({"goal_id", "agent_id", "description", "status", "created_heartbeat"}),
                    f"goal_updates[{i}]",
                ))
                for f in ("goal_id", "agent_id", "description", "status"):
                    if f not in gu or not isinstance(gu[f], str) or not gu[f].strip():
                        errors.append(f"goal_updates[{i}]:missing_or_empty_{f}")
                    elif f == "goal_id" and not _is_safe_id(gu.get("goal_id", "")):
                        errors.append(f"goal_updates[{i}]:unsafe_goal_id")
                status_val = gu.get("status", "")
                if status_val not in _VALID_STATUSES:
                    errors.append(f"goal_updates[{i}]:invalid_status:{status_val}")
                # Enforce context agent_id
                gid = gu.get("agent_id", "")
                if gid and gid != context_agent_id:
                    errors.append(f"goal_updates[{i}]:agent_id_mismatch:{gid}")
                desc = gu.get("description", "")
                if isinstance(desc, str):
                    err = _check_length(desc, _MAX_OBSERVATION_CHARS, f"goal_updates[{i}]:description")
                    if err:
                        errors.append(err)
                    elif _casefolded_contaminated(desc):
                        errors.append(f"goal_updates[{i}]:contaminated")
                if not errors or all("goal_updates" not in e for e in errors[-10:]):
                    output.goal_updates.append(gu)
    elif "goal_updates" in raw:
        errors.append("goal_updates:wrong_type")

    # --- proposed_action ---
    act_raw = raw.get("proposed_action")
    # None / absent means no action — this is valid
    if act_raw is not None:
        if isinstance(act_raw, dict):
            action_errors = validate_action_exact(act_raw, context_agent_id)
            if action_errors:
                errors.extend(action_errors)
            else:
                at = act_raw.get("action_type")
                if at != "no_action":
                    output.proposed_action = dict(act_raw)
        else:
            errors.append("proposed_action:wrong_type")

    # --- memory_candidates ---
    mem_raw = raw.get("memory_candidates")
    if isinstance(mem_raw, list):
        if len(mem_raw) > _MAX_MEMORY_CANDIDATES:
            errors.append(f"memory_candidates:exceeds_{_MAX_MEMORY_CANDIDATES}")
        else:
            for i, m in enumerate(mem_raw):
                if isinstance(m, str):
                    m = {"type": "observation", "content": m}
                if not isinstance(m, dict):
                    errors.append(f"memory_candidates[{i}]:not_a_dict")
                    continue
                for f in ("type", "content"):
                    if f not in m or not isinstance(m[f], str):
                        errors.append(f"memory_candidates[{i}]:missing_or_invalid_{f}")
                content = m.get("content", "")
                if isinstance(content, str):
                    err = _check_length(content, _MAX_MEMORY_CHARS, f"memory_candidates[{i}]:content")
                    if err:
                        errors.append(err)
                    elif _casefolded_contaminated(content):
                        errors.append(f"memory_candidates[{i}]:contaminated")
                if not errors or all("memory_candidates" not in e for e in errors[-10:]):
                    output.memory_candidates.append({
                        "type": str(m.get("type", "observation")),
                        "content": str(m.get("content", "")),
                    })
    elif "memory_candidates" in raw:
        errors.append("memory_candidates:wrong_type")

    # --- message (free speech, docs/free_messaging_spec.md) ---
    # Optional and additive. Validated like the action it shadows: same
    # field set, same bound, same "malformed must not veto the action"
    # rule that governs continuity_update.
    msg_raw = raw.get("message")
    if msg_raw is not None:
        if not isinstance(msg_raw, dict):
            errors.append("message:not_a_dict")
        else:
            msg_errors: list[str] = []
            msg_errors.extend(_reject_unknown_fields(msg_raw, _MESSAGE_FIELDS,
                                                     "message"))
            for f in ("recipient", "message"):
                if f not in msg_raw or not isinstance(msg_raw[f], str):
                    msg_errors.append(f"message:missing_or_invalid_{f}")
            body = msg_raw.get("message")
            if isinstance(body, str):
                if not body.strip():
                    msg_errors.append("message:empty")
                else:
                    err = _check_length(body, _MAX_MESSAGE_CHARS,
                                        "message:message")
                    if err:
                        msg_errors.append(err)
            errors.extend(msg_errors)
            if not msg_errors:
                output.message = {
                    "recipient": msg_raw["recipient"] or "all",
                    "message": msg_raw["message"],
                }

    # --- questions_for_humans ---
    qs_raw = raw.get("questions_for_humans")
    if isinstance(qs_raw, list):
        if len(qs_raw) > _MAX_HUMAN_QUESTIONS:
            errors.append(f"questions_for_humans:exceeds_{_MAX_HUMAN_QUESTIONS}")
        else:
            for i, q in enumerate(qs_raw):
                if not isinstance(q, dict):
                    errors.append(f"questions_for_humans[{i}]:not_a_dict")
                    continue
                allowed_q = frozenset({
                    "question_id", "question", "reason_for_asking",
                    "related_goal_id", "requested_human_capability", "urgency",
                })
                errors.extend(_reject_unknown_fields(q, allowed_q, f"questions_for_humans[{i}]"))
                for f in ("question_id", "question", "reason_for_asking"):
                    if f not in q or not isinstance(q[f], str) or not q[f].strip():
                        errors.append(f"questions_for_humans[{i}]:missing_or_empty_{f}")
                qid = q.get("question_id", "")
                if qid and not _is_safe_id(qid):
                    errors.append(f"questions_for_humans[{i}]:unsafe_question_id")
                q_text = q.get("question", "")
                if isinstance(q_text, str):
                    err = _check_length(q_text, _MAX_QUESTION_CHARS, f"questions_for_humans[{i}]:question")
                    if err:
                        errors.append(err)
                rfa = q.get("reason_for_asking", "")
                if isinstance(rfa, str):
                    err = _check_length(rfa, _MAX_REASON_CHARS, f"questions_for_humans[{i}]:reason_for_asking")
                    if err:
                        errors.append(err)
                urg = q.get("urgency", "low")
                if urg not in _VALID_URGENCY:
                    errors.append(f"questions_for_humans[{i}]:invalid_urgency")
                related = q.get("related_goal_id")
                if related is not None and (not isinstance(related, str) or not _is_safe_id(related)):
                    errors.append(f"questions_for_humans[{i}]:invalid_related_goal_id")
                if not errors or all("questions_for_humans" not in e for e in errors[-10:]):
                    output.questions_for_humans.append(q)
    elif "questions_for_humans" in raw:
        errors.append("questions_for_humans:wrong_type")

    # --- uncertainty ---
    unc = raw.get("uncertainty")
    if isinstance(unc, str):
        err = _check_length(unc, _MAX_OBSERVATION_CHARS, "uncertainty")
        if err:
            errors.append(err)
        elif _casefolded_contaminated(unc):
            errors.append("uncertainty:contaminated")
        else:
            output.uncertainty = unc
    elif "uncertainty" in raw:
        errors.append("uncertainty:wrong_type")

    # --- decision_summary ---
    ds = raw.get("decision_summary")
    if isinstance(ds, str):
        err = _check_length(ds, _MAX_DECISION_CHARS, "decision_summary")
        if err:
            errors.append(err)
        elif _casefolded_contaminated(ds):
            errors.append("decision_summary:contaminated")
        else:
            output.decision_summary = ds
    elif "decision_summary" in raw:
        errors.append("decision_summary:wrong_type")

    # --- confidence ---
    conf = raw.get("confidence")
    if isinstance(conf, bool):
        errors.append("confidence:boolean_not_allowed")
    elif isinstance(conf, (int, float)):
        if 0 <= float(conf) <= 1:
            output.confidence = float(conf)
        else:
            errors.append("confidence:out_of_range")
    elif "confidence" in raw:
        errors.append("confidence:wrong_type")

    output.validation_errors = errors
    # Continuity metadata never vetoes action (docs/continuity_slot_spec.md
    # §4): its errors are recorded above and visible, but only non-continuity
    # errors affect validity. A model stuffing garbage into its own context
    # slot loses the slot's content, never its turn.
    output.is_valid = not [e for e in errors
                           if not e.startswith("continuity:")]
    return output

def _public_build_record_line(record: dict | None) -> str:
    """The record of what stands in the world, and who placed the newest.

    Same register as the staleness line: a fact from the store, never an
    instruction about what to do with it. Absent when the world holds no
    builds - zero is not a fact worth naming.
    """
    if not isinstance(record, dict):
        return ""
    count = record.get("object_count", 0)
    if not isinstance(count, int) or count <= 0:
        return ""
    last_hb = record.get("last_built_hb")
    builder = record.get("last_builder", "someone")
    noun = "object" if count == 1 else "objects"
    parts = [f"The world holds {count} {noun}"]
    if isinstance(last_hb, int) and last_hb > 0:
        parts.append(f"the most recent was built at heartbeat {last_hb} by {builder}")
    return "; ".join(parts) + "."


def _recent_action_failure_line(context: AgentContext) -> str:
    """A plain sentence: which of the agent's most recent actions failed,
    when, and why — or empty when none.

    Specifically not a warning ("do not gather"). Eve's diagnostic at
    HB1651 ("23 failed stone gathers") is a fantasy she invented after the
    store kept no record she could read at the trial's pace. This line
    describes the store, not what she should do about it. It is a short
    two-line message: at most two failures rendered, most recent first,
    so the record stays legible at the scale that matters.
    """
    fails = context.recent_action_failures
    if not fails:
        return ""
    parts = []
    for f in fails[-2:]:
        hb = f.get("heartbeat", "?")
        at = f.get("action", "?")
        oc = f.get("outcome") or {}
        status = oc.get("status", "?") if isinstance(oc, dict) else str(oc)
        reason = (oc.get("reason") or oc.get("detail") or
                  oc.get("reason_code") or "")
        detail_note = f" ({f.get('action_detail')})" if f.get("action_detail") and f.get("action_detail") != at else ""
        bits = f"heartbeat {hb}, {at}{detail_note}: {status}"
        if reason:
            bits += f" ({str(reason)[:120]})"
        parts.append(bits)
    noun = "action did not succeed" if len(parts) == 1 else "actions did not succeed"
    return f"The last {'time' if len(parts) == 1 else 'times'} this heartbeat's {noun}: " + "; ".join(parts) + "."


def _public_record_age_line(record: dict | None) -> str:
    """The public record stating its own age (docs/legible_staleness_spec.md).

    Two numbers, computed from the record itself, every heartbeat: the
    newest public message and the newest co-location event, each carried
    with how many heartbeats have passed since. Facts only. The moment the
    record's silence becomes *measured* is the moment an agent can treat it
    as a thing to check rather than a state to have.
    """
    if not isinstance(record, dict):
        return ""
    now = record.get("now")
    count = record.get("message_count", 0)
    last_msg = record.get("last_message_hb")
    last_co = record.get("last_colocation_hb")
    if not isinstance(now, int) or now <= 0:
        return ""
    if not isinstance(count, int) or count < 0:
        count = 0

    parts: list[str] = []
    if count == 0:
        parts.append("no messages yet")
    elif isinstance(last_msg, int) and last_msg > 0:
        age = max(0, now - last_msg)
        msg_noun = "message" if count == 1 else "messages"
        parts.append(
            f"{count} {msg_noun}, the most recent at heartbeat {last_msg} "
            f"- {age} heartbeats ago"
        )
    if isinstance(last_co, int) and last_co > 0:
        co_age = max(0, now - last_co)
        parts.append(
            f"the most recent co-location event is from heartbeat {last_co} "
            f"- {co_age} heartbeats ago"
        )
    if not parts:
        return ""
    return "Public record: " + "; ".join(parts) + "."


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------

def _structural_timber_requirement_desc() -> str:
    """Disclose the structural timber floor as a fact, sourced from the runtime.

    Live evidence (HB 6353-6394, verified 2026-10-31): Adam completed the whole
    chain -- built a crafting_surface at HB 6354, crafted stone_axe at HB 6355,
    and hewed timber twice at HB 6386/6388 -- yet every one of his shelter
    builds declared materials of {"clay": 5, "stone": 5, "wood": 5} and never
    included timber, so _execute_build rejected each one. He was not refusing
    to build and he was not stuck on collisions; he was never told that a
    structural type must DECLARE timber among its materials.

    The example dict on the build line taught the opposite ("{"stone": 3} or
    {"wood": 4}"). This renders the actual floor from the runtime's own table,
    so the prompt can never drift from the code that enforces it.
    """
    from backend.world.first_pair_runtime import (
        FirstPairRuntime as _Runtime,
        _ADDON_STRUCTURAL_DISCOUNT_DIVISOR,
        _STRUCTURAL_TIMBER_MIN,
    )

    if not _STRUCTURAL_TIMBER_MIN:
        return ""
    parts = ", ".join(
        "{} (at least {} timber)".format(kind, minimum)
        for kind, minimum in sorted(_STRUCTURAL_TIMBER_MIN.items())
    )
    return (
        "- Structural types need timber declared among their materials: %s. "
        "Timber comes only from hew_timber on a tree tile, which needs an axe "
        "(stone_axe, iron_axe) or knapped blade (flint_knife); excluding timber "
        "from the materials dict rejects the build. Attaching a structural room "
        "to an existing adjacent structure via addon_to shares walls and cuts "
        "the required structural timber minimum and all declared structural "
        "material costs in half (divisor %d, rounding up)."
        % (parts, _ADDON_STRUCTURAL_DISCOUNT_DIVISOR)
    )


def _home_network_description() -> str:
    from backend.world.first_pair_runtime import _HOME_NETWORK_TIERS

    rows = []
    for threshold, floor, decay, regen, downed, approach in _HOME_NETWORK_TIERS:
        rows.append(
            f"{threshold} footprint: comfort floor {floor:g}, cold decay "
            f"{decay:g}, rest recovery {regen:g}/hb, downed recovery "
            f"{downed:g}/hb, warmth approach {approach:g}"
        )
    return (
        "- Connected roofed home footprint and thermal tier table (warmth and "
        "recovery are indexed by the network's BEST structure rung rather than "
        "raw tile count, while roofed footprint scales storage-cellar food "
        "capacity): adjacent shelter, hut, roof, "
        "tent, lean-to, cabin, house, longhouse, cistern, stable, and cellar "
        "structures form one connected home network; `cabin` counts as two "
        "footprint units and each tile counts at most once. "
        + "; ".join(rows)
        + ". Storage-cellars in the same connected home share a food "
        "budget of 20 units x connected footprint, and food in a cellar keeps "
        "for (4 + connected footprint) x its ordinary lifetime. A build's "
        "structural materials (timber, stone, clay, wood) are drawn from a "
        "HOMESTEAD POOL: your own belongings first, then any container on the "
        "build tile or the tile beside it, then the pack of your partner IF they "
        "are standing on the build tile or beside it. So materials your partner "
        "is carrying next to you, and materials stored in your home's "
        "containers, can fund a build you declare."
    )


_COMPASS_NS = {1: "north", -1: "south"}
_COMPASS_EW = {1: "east", -1: "west"}


def _tile_coords(tile_id: str) -> tuple[int, int] | None:
    m = re.search(r"_(-?\d+)_(-?\d+)$", str(tile_id or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _compass_offset(from_tile: str, to_tile: str, distance: int = 0) -> str:
    """'3 tiles north-east' between two tile ids, or '' if unparseable.

    Phase 10RZ. Measured 2026-11-15 over the full history: east's movement is
    43-63% oscillation -- the largest single cost in the world at ~8,400
    heartbeats -- and the model's own recorded reasons show the cause. east_eve
    wrote "Continue eastward along row y=-6 toward public-shared-center per
    goal-eve-010" while ALSO writing "Continuing westward return route to
    public-shared-center", along the same row, reversing direction repeatedly;
    and at hb2029 she noted "Breaking the hb1990-2029 oscillation" and kept
    reversing anyway. The world named the target and never said WHICH WAY it
    was, so every heartbeat the model re-derived a bearing from two tile ids.
    Tile ids encode coordinates (`x` east, `y` north); nothing rendered them.

    The dominant axis is used when it dominates by 3x, so a target 40 tiles
    north and 1 east reads "north" rather than "north-east".
    """
    a, b = _tile_coords(from_tile), _tile_coords(to_tile)
    if a is None or b is None:
        return ""
    dx, dy = b[0] - a[0], b[1] - a[1]
    if dx == 0 and dy == 0:
        return "here"
    # The caller's distance wins when it has one: the runtime computed it,
    # and a bearing helper must not silently override a fact.
    dist = int(distance) if int(distance or 0) > 0 else max(abs(dx), abs(dy))
    ns = _COMPASS_NS.get(1 if dy > 0 else (-1 if dy < 0 else 0), "")
    ew = _COMPASS_EW.get(1 if dx > 0 else (-1 if dx < 0 else 0), "")
    if abs(dy) >= 3 * max(1, abs(dx)):
        direction = ns
    elif abs(dx) >= 3 * max(1, abs(dy)):
        direction = ew
    else:
        direction = f"{ns}-{ew}" if (ns and ew) else (ns or ew)
    return f"{dist} tile{'s' if dist != 1 else ''} {direction}"


def _coords_text(tile_id: str) -> str:
    xy = _tile_coords(tile_id)
    return f"x={xy[0]}, y={xy[1]}" if xy else ""


def _structure_ladder_description() -> str:
    """Disclose the structure ladder as buildable facts.

    Phase 10QC. The rung table was enforced by the runtime and advertised to
    the agents in exactly one string -- the rejection message for an unknown
    type -- so `house` and `longhouse` were things an agent could only learn
    by being told "no". Across 12,700 heartbeats in two lanes neither agent
    ever named either one, and both lanes' dwellings stop at lean-t, shelter
    and cabin.

    This renders the table itself, exactly as `_craft_recipe_advertisement`
    renders the craft recipes, so the prompt can never drift from the code
    that enforces it: what each rung is called, what it costs, what it does,
    and how many roofed units it counts for. It states what the world IS and
    never what an agent should build.

    Phase 10RS. Two corrections, both measured 2026-11-15 against the live
    world (east 68 roofed structures, west 158, and NOT ONE above rung 1):

      * the closing sentence still described the PRE-10QU mechanic -- "a
        connected home's comfort comes from its tier weight, which is the
        roofed footprint plus the bonus for the best rung". 10QU moved comfort
        onto the best rung alone, so that sentence had become a lie about the
        world, and the number that actually decides whether to climb (the
        comfort floor each rung holds) was disclosed nowhere;
      * `shelter` -- the type they build by far the most of -- is a LEGACY
        ALIAS for rung 1, so it is the bottom of the ladder rather than a way
        up it. Nothing said so, and the action menu lists `shelter` first.

    Both numbers are rendered FROM the runtime's own tables, so a future change
    to the ladder updates what the agents are told.
    """
    from backend.world.first_pair_runtime import (
        _FOOTPRINT_SATURATION,
        _LEGACY_TYPE_RUNG,
        _STRUCTURE_RUNGS,
        _home_network_tier,
        _home_thermal_index,
    )

    entries = []
    # Render the TABLE, not a hardcoded list of names: the disclosure can
    # then never drift from the rungs the world actually accepts. A rung
    # that is enforced but undisclosed is a type an agent cannot build,
    # which is how the 550B came to exist without anyone ever naming it.
    for name, record in _STRUCTURE_RUNGS.items():
        floor = ", ".join(f"{kind} x{amount}"
                          for kind, amount in sorted(record["floor"].items()))
        warmth = _home_network_tier(_home_thermal_index(record["rung"]))[0]
        entries.append(
            f"`{name}` (rung {record['rung']}, {floor}; warmth holds near "
            f"{warmth:g} inside; {record['effects']}; counts "
            f"{record['weight']} roofed units)"
        )
    shelter_rung = _LEGACY_TYPE_RUNG.get("shelter", 1)
    return (
        "- Structure ladder, each rung a buildable roofed type: "
        + " | ".join(entries)
        + ". A roofed structure only shelters from the roofed stage. A home's "
        f"warmth comes from the BEST rung standing in it, not from its size: "
        f"the warmth figure above is what that rung holds however cold it is "
        f"outside, so a lone rung-1 shelter holds 45 whatever else is around "
        f"it, and nothing about how many roofed tiles a home covers changes "
        f"that. The roofed footprint still governs CAPACITY -- the cellar food "
        f"budget and a home's water store -- and it saturates at "
        f"{_FOOTPRINT_SATURATION}. The generic `shelter` type counts as rung "
        f"{shelter_rung}: it is where the ladder starts, not a way up it."
    )


def _craft_recipe_advertisement() -> str:
    """Disclose the crafting recipes as facts, not instructions.

    Phase 10KM: `_CRAFT_RECIPES` was previously a private table, so the
    prompt named only tool *categories* and the word "recipe" never
    appeared. An agent could hold the exact materials for a flint_knife and
    have no way to know the formula. This renders the table itself, so the
    prompt can never drift from the code that enforces it.

    It states what the world *is* (which materials combine into what) and
    never what an agent *should make* -- the Standing Rule 7 line between
    fact and strategy. The banned-phrase assertion lives in
    tests/test_load_bearing_construction.py.
    """
    entries = []
    # Imported lazily: first_pair_runtime imports this module at load time,
    # so a module-level import here would be circular.
    from backend.world.first_pair_runtime import FirstPairRuntime as _Runtime

    for materials, output in sorted(
        _Runtime._CRAFT_RECIPES.items(), key=lambda kv: (kv[1], kv[0])
    ):
        formula = ", ".join(f"{kind} x{amount}" for kind, amount in materials)
        entries.append(f"{formula} -> {output}")
    if not entries:
        return ""
    body = "; ".join(entries)
    return (
        "- Crafting recipes (use_object with operation 'craft' while standing on a "
        "crafting_surface, forge, workbench, or workshop; declare the materials "
        f"exactly as shown): {body}."
    )


_AVAILABLE_ACTIONS_DESC = """
Available actions:
- no_action: do nothing this cycle
- create_public_object: create a new object in the world (requires: object_id, object_type, description, tile_id; object must be placed on your current tile)
- inspect_public_object: examine an existing object (requires: target_object_id)
- modify_owned_public_object: modify one of your own objects (requires: target_object_id, modifications dict)
- leave_public_message: leave a public message (requires: message, recipient)
- ask_human: ask a question to the human operator (requires: question_id, question, reason_for_asking, requested_human_capability, urgency)
- request_capability: request a new capability from the human (requires: capability_id, capability_reason)
- move: move to an adjacent tile (requires: target_tile, reason) — you may move only one edge per heartbeat; only to tiles listed in available_moves. If you are standing on a tile with a road object or within one tile of a tamed horse, you may move up to two edges in one heartbeat to any tile in available_moves (a tamed horse travels with you)
- gather: collect a resource from your current tile (requires: resource_kind, reason) — only resources visible in your observation can be gathered; gathering requires no capability grant, it is yours by default. Holding tools (stone/iron axe, woven basket) increases gathering yield
- revise_charter: rewrite your charter (requires: charter_text) — your charter is a short statement in your own words of who you are, what you have committed to, and what you refuse to forget; it is shown to you verbatim at every heartbeat and is never summarized, compressed, or forgotten by the runtime
- build: construct something from resources you hold (requires: object_id, object_type, description, tile_id, materials dict like {"stone": 3} or {"wood": 4}; optional: addon_to referencing an existing adjacent structure to build a multi-room compound) — you may spend what your belongings list shows. Building functional types gives permanent effects: 'shelter', 'cabin', 'hut', or 'roof' shelters your tile and adjacent tiles from cold and storms; 'shelter_stable' protects domestic animals from wolves and wandering; 'storage_cellar' keeps food for a lifetime equal to its base life multiplied by 4 + the connected home footprint and shares a food budget equal to 20 units times the connected home footprint; 'enclosed_garden' enables crop planting; 'campfire' or 'hearth' provides warmth (radiating throughout connected compound rooms); 'crafting_surface' enables tool crafting
- hew_timber: strike a tree on your tile to fell it (requires: reason; optional: tool) — requires an axe (stone_axe, iron_axe) or knapped blade (flint_knife) to fell trees into structural timber logs for framing compounds
- plant_crop: sow 1 unit of crop resource (wild_berries, edible_roots, wild_grain) into an enclosed garden bed (requires: target_id, resource_kind, reason)
- harvest_crop: harvest mature produce and seed units from an enclosed garden bed (requires: target_id, reason)
- use_object: interact with a public object on your current tile (requires: target_object_id, operation; "deposit" and "extract" also require materials dict, "inspect" requires only the target, "smelt", "craft", and "cook" also require materials dict) — deposit puts materials from your belongings into the object, extract takes materials from the object into your belongings, inspect returns what the object contains, smelt converts ore to metal (only works on furnace objects), craft combines materials into tools (knives, spears, axes, baskets, pots on crafting_surface objects), cook prepares hot meals from food materials over a fire or hearth
- eat: eat one unit of a food you are carrying (requires: resource_kind) — satisfies hunger; the observation's self_body shows your body's state, environment shows the hour and temperature. Hunger rises each heartbeat; at 88+ vitality drains. Scale: 0 = full, 100 = starving; eating lowers hunger toward 0.
- drink: drink water (requires: reason; optional: source, resource_kind, target_object_id) — exactly three forms work, and nothing else does. (1) From your CURRENT TILE: leave source empty, or set source to the exact word "tile"; the environment states whether your current tile is drinkable; satisfies thirst by 75. (2) From what you CARRY: set source to the exact word "carried" (or set resource_kind to "fresh_water"); satisfies thirst by 55. (3) From a VESSEL: set target_object_id to a clay_pot on your tile or the tile beside it that holds fresh_water; satisfies thirst by 55. "carried" is a source VALUE, not a name to combine: writing source "carried fresh_water" is none of those three and is refused. Thirst rises each heartbeat; at 88+ vitality drains. Scale: 0 = fully hydrated, 100 = dehydrated; drinking lowers thirst toward 0. Rain is not a drink source.
- attack: strike an animal standing on your tile or beside it (requires: target_id) - a deer killed drops 4 meat; a wolf struck and defeated leaves 2 meat and flees the area; a snake struck and defeated leaves 1 meat. Tools matter: spears, axes, and iron strike decisively in one blow; bare hands require two strikes. Wolves will not enter the light of a fire
- offer_food: offer one unit of animal food to an adjacent cow or horse (requires: target_id, resource_kind, reason) - accepted animal foods are wild_berries, edible_roots, wild_apples, wild_grain, and fiber_plants. A tamed cow produces milk; a tamed horse travels with you and lets you move up to two edges per heartbeat
- milk_animal: milk an adjacent tamed cow when milk is ready (requires: target_id, reason)
- give: hand items from your belongings directly to your partner when they are on your tile or an adjacent tile (requires: materials dict like {"stone_axe": 1, "fresh_water": 5} or resource_kind with optional amount, and reason; optional: recipient) — transfers tools, timber, food, or water without needing a container
"""

# Phase 10RJ: a COLLAPSED body's menu, rendered from the SAME tuple the runtime
# gates on (`COLLAPSED_PERMITTED_ACTIONS`), so the prompt cannot offer an action
# the runtime refuses or hide one it allows. The dict is keyed by action name and
# asserted at import to cover that tuple exactly.
#
# Measured 2026-11-14: east_eve spent five consecutive heartbeats proposing
# blocked actions (extract, then gather) with the whole 18-action menu in front
# of her, while the runtime refused each one by name. Telling a small model "no,
# not that" repeatedly is worse than not offering it.
_COLLAPSED_ACTION_LINES = {
    "no_action": "- no_action: do nothing this cycle",
    "move": ("- move: CRAWL to an adjacent tile (requires: target_tile, reason)"
             " — one edge per heartbeat, to a tile listed in available_moves"),
    "eat": ("- eat: eat one unit of a food you are carrying (requires: "
            "resource_kind) — this works while you are collapsed, and it is how a "
            "downed body feeds itself"),
    "drink": ("- drink: drink water (requires: reason; optional: source, "
              "resource_kind, target_object_id) - source \"tile\" (or empty) "
              "drinks from your current tile; source \"carried\", or resource_kind "
              "\"fresh_water\", drinks what you carry and satisfies thirst by 55; "
              "a clay_pot on your tile or beside it holding fresh_water also works. "
              "\"carried fresh_water\" is not a source value and is refused. Both "
              "the tile and carried forms work while you are collapsed"),
    "leave_public_message": ("- leave_public_message: leave a public message "
                            "(requires: message, recipient)"),
    "ask_human": ("- ask_human: ask a question to the human operator (requires: "
                  "question_id, question, reason_for_asking, "
                  "requested_human_capability, urgency)"),
}
assert set(_COLLAPSED_ACTION_LINES) == set(COLLAPSED_PERMITTED_ACTIONS), (
    "the collapsed menu and the runtime's collapse gate must list the same "
    "actions; one of them was edited without the other")

_COLLAPSED_ACTIONS_DESC = (
    "\nAvailable actions — your body has collapsed, so this is the WHOLE list:\n"
    + "\n".join(_COLLAPSED_ACTION_LINES[a] for a in COLLAPSED_PERMITTED_ACTIONS)
    + "\nUnavailable until you recover: gathering, building, crafting, working "
      "an object (deposit or extract), hewing timber, planting, harvesting, "
      "attacking and milking. The runtime refuses those while your body is "
      "down.\n"
)

# Free speech. One optional top-level field, documented in the contract and
# nowhere else. Deliberately carries no guidance about when to use it: the
# world states what the fields are, never what an agent should do with them
# (docs/free_messaging_spec.md §3). It sits beside the action, not inside
# it, so speaking no longer competes with acting for one slot.
_MESSAGE_FIELD_DESC = """
Optional: "message" — {"recipient": "<agent_ref or 'all'>", "message": "<text>"}.
At most one per cycle. It is left in the world in addition to your action
for this cycle; it does not replace it and is not one of your actions.
"""


def _format_fauna_lines(obs_or_fauna_obs: dict) -> list[str]:
    """Format nearby and distant horizon fauna lines for the cognition prompt."""
    lines: list[str] = []
    if not obs_or_fauna_obs:
        return lines

    fauna_obs = obs_or_fauna_obs.get("fauna", obs_or_fauna_obs) if isinstance(obs_or_fauna_obs, dict) else {}
    if not isinstance(fauna_obs, dict):
        return lines

    fauna_near = fauna_obs.get("nearby") or []
    if fauna_near:
        for animal in fauna_near:
            animal_kind = animal.get("kind")
            animal_id = animal.get("id")
            dist = animal.get("distance")
            if dist is not None and dist <= 1:
                dist_str = " (adjacent)"
            elif dist is not None and dist > 1:
                dist_str = f" ({dist} tiles away)"
            else:
                dist_str = ""

            if animal_kind == "cow":
                if animal.get("tamed") and animal.get("milk_ready"):
                    if dist is not None and dist <= 1:
                        lines.append(
                            f"A cow is nearby (adjacent); it is tamed and milk is ready [id: {animal_id}]. You can milk it using milk_animal."
                        )
                    else:
                        lines.append(
                            f"A cow is nearby{dist_str}; it is tamed and milk is ready [id: {animal_id}]."
                        )
                elif animal.get("tamed"):
                    lines.append(
                        f"A cow is nearby{dist_str}; it is tamed [id: {animal_id}]."
                    )
                else:
                    if dist is not None and dist <= 1:
                        lines.append(
                            f"A cow is nearby (adjacent); it is untamed [id: {animal_id}]. You can offer animal foods (wild_berries, edible_roots, wild_apples, wild_grain, fiber_plants) using offer_food to build trust."
                        )
                    elif dist is not None and dist > 1:
                        lines.append(
                            f"A cow is nearby ({dist} tiles away); it is untamed [id: {animal_id}]. You can move closer to interact."
                        )
                    else:
                        lines.append(
                            f"A cow is nearby; it is untamed [id: {animal_id}]."
                        )
            elif animal_kind == "horse":
                if animal.get("tamed"):
                    state = "tamed"
                elif animal.get("trust", 0) == 0:
                    state = "wary"
                else:
                    state = "untamed"

                if state == "tamed":
                    if dist is not None and dist <= 1:
                        lines.append(
                            f"A horse is nearby (adjacent); it is tamed [id: {animal_id}]. It travels with you and lets you move up to two edges per heartbeat."
                        )
                    else:
                        lines.append(
                            f"A horse is nearby{dist_str}; it is tamed [id: {animal_id}]."
                        )
                else:
                    if dist is not None and dist <= 1:
                        lines.append(
                            f"A horse is nearby (adjacent); it is {state} [id: {animal_id}]. You can offer animal foods (wild_berries, edible_roots, wild_apples, wild_grain, fiber_plants) using offer_food to build trust."
                        )
                    elif dist is not None and dist > 1:
                        lines.append(
                            f"A horse is nearby ({dist} tiles away); it is {state} [id: {animal_id}]. You can move closer to interact."
                        )
                    else:
                        lines.append(
                            f"A horse is nearby; it is {state} [id: {animal_id}]."
                        )
            elif animal_kind == "snake":
                lines.append(
                    f"A snake is nearby; it is dangerous [id: {animal_id}]."
                )

    # Distant Horizon Sighting (Phase 10KH)
    fauna_distant = fauna_obs.get("distant") or []
    if fauna_distant:
        seen_ids = set()
        valid_distant = []
        for animal in fauna_distant:
            if not isinstance(animal, dict):
                continue
            aid = animal.get("id")
            if not aid or aid in seen_ids:
                continue
            if animal.get("kind") == "snake":
                continue
            seen_ids.add(aid)
            valid_distant.append(animal)

        valid_distant.sort(key=lambda a: a.get("distance", 999))
        for animal in valid_distant:
            kind = animal.get("kind", "animal")
            aid = animal.get("id", "unknown")
            dist = animal.get("distance")
            dist_str = f" ~{dist} tiles away" if dist is not None else ""
            bearing = animal.get("bearing", "")
            bearing_str = f" to the {bearing}" if bearing else ""
            lines.append(
                f"On the horizon: a {kind} grazes{dist_str}{bearing_str} [id: {aid}]. "
                f"Moving in that direction can bring it within pastoral range."
            )

    return lines


def _cap_objects_for_prompt(objects, current_tile_id, limit: int = 15) -> list:
    """Bound world_public_objects for the prompt.

    Drops test-marker spam (test-berry-* objects from the September experiment
    matrix), prefers objects on the agent's current tile, then newest objects
    by created_heartbeat. Without this the whole world dump (hundreds of
    shelters/campfires/storage boxes) went into every heartbeat prompt, which
    is how a live prompt reached 261k chars / 112k tokens.
    """
    items = [v for v in (objects or {}).values() if isinstance(v, dict)]
    items = [
        v for v in items
        if not str(v.get("object_id", "")).startswith("test-berry-")
    ]

    def _sort_key(o):
        return (
            0 if o.get("tile_id") == current_tile_id else 1,
            -(o.get("created_heartbeat") or 0),
        )

    items.sort(key=_sort_key)
    return items[:limit]


def _cap_list_for_prompt(items, limit: int = 10) -> list:
    """Keep only the last `limit` entries of a prompt-bound list, preserving
    order. Applied to messages, questions, and relationship events so history
    cannot grow the prompt without bound."""
    if not items:
        return items if isinstance(items, list) else []
    return items[-limit:]


def _cap_own_anchors(own_objects, limit: int = 10) -> list:
    """Newest N of the agent's own built things for the anchor section. Keeps
    the anchor meaning (your own words come back to you) without letting the
    section grow into a full building history."""
    def _hb(o):
        return o.get("created_heartbeat") or 0
    return sorted(own_objects, key=_hb)[-limit:]


def build_system_prompt(context: AgentContext) -> str:
    # Resolved at call time, not import time: first_pair_runtime imports this
    # module while loading, so a module-level call would be circular.
    _CRAFT_RECIPE_DESC = _craft_recipe_advertisement()
    _STRUCTURAL_TIMBER_DESC = _structural_timber_requirement_desc()
    _HOME_NETWORK_DESC = _home_network_description()
    _STRUCTURE_LADDER_DESC = _structure_ladder_description()
    goals_str = json.dumps(context.goals, indent=2) if context.goals else "[]"
    unanswered_str = (
        json.dumps(_cap_list_for_prompt(context.unanswered_questions, 10), indent=2)
        if context.unanswered_questions
        else "[]"
    )
    objects_str = (
        json.dumps(
            _cap_objects_for_prompt(context.world_public_objects, context.position, 15),
            indent=2,
        )
        if context.world_public_objects
        else "[]"
    )
    answered_str = (
        json.dumps(_cap_list_for_prompt(context.answered_questions, 10), indent=2)
        if context.answered_questions
        else "[]"
    )
    moves_str = (
        json.dumps(context.available_moves, indent=2)
        if context.available_moves
        else "[]"
    )
    caps_str = (
        json.dumps(context.current_runtime_capabilities, indent=2)
        if context.current_runtime_capabilities
        else "[]"
    )
    occupants_str = (
        json.dumps(context.current_tile_occupants, indent=2)
        if context.current_tile_occupants
        else "[]"
    )
    vis_msgs_str = (
        json.dumps(_cap_list_for_prompt(context.visible_public_messages, 10), indent=2)
        if context.visible_public_messages
        else "[]"
    )
    ans_questions_str = (
        json.dumps(_cap_list_for_prompt(context.relevant_human_answers, 10), indent=2)
        if context.relevant_human_answers
        else "[]"
    )

    # Bounded memory fields
    selected_mem_str = (
        json.dumps(context.selected_private_memories, indent=2)
        if context.selected_private_memories
        else "[]"
    )
    summaries_str = (
        json.dumps(context.derived_memory_summaries, indent=2)
        if context.derived_memory_summaries
        else "[]"
    )
    rel_events_str = (
        json.dumps(_cap_list_for_prompt(context.public_relationship_events, 10), indent=2)
        if context.public_relationship_events
        else "[]"
    )
    # Legible staleness (docs/legible_staleness_spec.md). The record says
    # how old its own newest entry is, every heartbeat, from itself - the
    # part of the frame that was invisible when "Eve is unresponsive" was
    # written into HB1436 as a cause instead of a question.
    public_record_line = _public_record_age_line(context.public_record_age)
    # Legible failure report (docs/action_outcome_visibility_spec.md): the
    # recent-store outcomes of the two action types that can fail in this
    # world's terms. Absent from the prompt when there are none, because a
    # property of this world that is *not* claimed is also not invented.
    action_report = _recent_action_failure_line(context)
    # Build record (docs/object_visibility_spec.md §3): what stands in
    # the world and who placed the newest. Same register as staleness -
    # a fact, never an instruction.
    build_report = _public_build_record_line(getattr(
        context, "public_build_record", None))

    # Movement grant note (truthful to context)
    if context.current_runtime_capabilities:
        if context.available_moves:
            movement_note = (
                "Note: A bounded runtime movement grant is active. "
                "You may move only to tiles listed in available_moves."
            )
        else:
            movement_note = (
                "Note: A bounded runtime movement grant is active, "
                "but no movement destination is currently available. "
                "Do not attempt to move unless a destination appears in available_moves."
            )
    else:
        if context.available_moves:
            movement_note = (
                "Note: No active runtime movement grant is represented in the current context. "
                "Movement availability is determined solely by available_moves."
            )
        else:
            movement_note = (
                "Note: No active runtime movement grant is represented in the current context, "
                "and no movement destinations are currently available. "
                "You cannot move at this time."
            )

    # --- Belongings (build layer): persisted holdings, shown as-is ---
    holdings = context.inventory if isinstance(context.inventory, dict) else {}
    if holdings:
        belongings_section = (
            "--- YOUR BELONGINGS (persisted; these survive restarts) ---\n"
            + "\n".join(f"- {k}: x{v}" for k, v in sorted(holdings.items()))
            + "\n(You may spend these with the build action. You can only spend what is listed here.)"
        )
    else:
        belongings_section = (
            "--- YOUR BELONGINGS (persisted; these survive restarts) ---\n"
            "Empty hands. Gather resources to hold them; what you gather persists."
        )

    # --- Anchors (Phase B): this agent's own built things, verbatim ---
    # An agent sees ~1% of its own history per heartbeat
    # (epistemic_pressure_spec.md §2), and the charter - the one verbatim,
    # unbudgeted slot - has gone unwritten by 0 of 4 agents. This gives the
    # same guarantee to findings: when an agent writes a thing down, the
    # runtime presents it back to that agent, verbatim.
    #
    # Authorship is the whole rule. No classifier, no new object type, no new
    # verb. The agent decides what a thing means by what it wrote; the runtime
    # only stops forgetting. Anchors sit outside memory selection exactly as
    # the charter does and consume no selection budget.
    own_objects = [
        o for o in (context.world_public_objects or {}).values()
        if isinstance(o, dict)
        and o.get("creator_agent_id") == context.agent_id
        and not str(o.get("object_id", "")).startswith("test-berry-")
    ]
    _anchor_header = (
        "--- YOUR ANCHORS (things you built; your own words; shown verbatim at "
        "every heartbeat; never summarized or forgotten by the runtime) ---\n"
    )
    _anchor_lines = [
        f"- [{o.get('object_id', '?')}] on {o.get('tile_id', '?')} "
        f"(heartbeat {o.get('created_heartbeat', '?')}): "
        f"{(o.get('public_description') or '').strip()}"
        for o in _cap_own_anchors(own_objects, 10)
        if (o.get("public_description") or "").strip()
    ]
    if _anchor_lines:
        anchor_section = _anchor_header + "\n".join(_anchor_lines) + "\n"
    elif own_objects:
        anchor_section = (
            _anchor_header
            + "The things you have built so far carry no description, so there "
            "is nothing to anchor yet. Whatever you write about a thing you "
            "build is kept here verbatim and never summarized."
        )
    else:
        anchor_section = (
            _anchor_header
            + "You have not built anything yet. When you do, whatever you "
            "write about it is kept here in your own words and shown back to "
            "you verbatim at every heartbeat, never summarized, compressed, or "
            "forgotten. Everything else you experience may eventually be "
            "compressed into derived summaries; your anchors will not. You are "
            "never required to build."
        )

    # --- Charter (self-authored identity persistence) ---
    if context.charter_text:
        charter_section = (
            "--- YOUR CHARTER (self-authored; persists forever; never summarized by the runtime) ---\n"
            f"{context.charter_text}\n"
            f"(You last revised your charter at heartbeat {context.charter_heartbeat}. "
            "Every earlier version is preserved exactly as you wrote it. "
            "You may rewrite it at any time with revise_charter.)"
        )
    else:
        charter_section = (
            "--- YOUR CHARTER (self-authored; persists forever; never summarized by the runtime) ---\n"
            "You have not written a charter yet. A charter is a short statement in your own words "
            "of who you are, what you have committed to, and what you refuse to forget. It is "
            "shown to you verbatim at every heartbeat and is never summarized, compressed, or "
            "forgotten by the runtime; everything else you have experienced may eventually be "
            "compressed into derived summaries, but your charter never will be. You may write "
            "one with the revise_charter action. You are never required to."
        )

    # (The YOUR BODY section - food/goods ledgers, hunger, the famished
    # build gate - is retired with the pressure model. The world's terms
    # are stated below, once, by version.)

    # --- Physics: which version of the world's terms this is, and did
    # they just change under the agent? ---
    physics = context.physics if isinstance(context.physics, dict) else {}
    if physics.get("version"):
        physics_section = (
            f"--- THE WORLD'S TERMS (physics {physics.get('version')}) ---\n"
            "Everything above about capacity, consumption, gathering, and building "
            "follows this version of the world's terms."
        )
        if physics.get("new_to_agent"):
            physics_section += (
                "\nThe world's terms have changed from the version you last saw. "
                "What you concluded about capacity, gathering, or building under the "
                "old terms may no longer hold; what you remember was true when you "
                "learned it."
            )
            # Name what changed, when we know. A version number alone left
            # both East agents running "food processing" experiments
            # against a mechanic deleted two commits earlier (HB801-834).
            changelog = terms_change_line(str(physics.get("version")))
            if changelog:
                physics_section += f"\n{changelog}"
    else:
        physics_section = ""

    # --- The body speaks at the moment of need (epistemic.4/5) ---
    # Facts, never advice: what the body is doing and which mechanics
    # bear on it. The changelog states the terms once; the body states
    # them every heartbeat they bear. Measured Oct 18: both pairs
    # starved with full pockets because a once-told fact does not
    # survive 300 heartbeats of habit.
    _sb = (context.observation or {}).get("self_body") or {}
    _env = (context.observation or {}).get("environment") or {}
    body_section = ""
    _lines = []
    # World-scale facts (Phase 10JV/10JX), rendered in their own section so a
    # well body stays silent.
    scale_lines: list[str] = []
    if _sb:
        if _sb.get("downed"):
            _lines.append(
                "Your body has collapsed. You can still crawl to an adjacent "
                "tile, one tile per heartbeat, but you cannot gather or build "
                "until vitality recovers above 12.")
            _lines.append(
                "Facts: the eat action consumes one unit of a named food "
                "from your belongings and works while you are collapsed. "
                "The drink action also works while you are collapsed. "
                "Food deposited into any object on your tile also feeds "
                "you while you are down. Food or fresh_water carried by "
                "your partner, while they stand on your tile, reaches you "
                "the same way. Vitality recovers slowly on its own, and "
                "faster when fed.")
            # Phase 10QM: the water fact belongs HERE too. The collapsed
            # branch replaced the whole body section, so the one agent who
            # can crawl to water was the only one never told where it is -
            # measured 2026-11-14, both East agents collapsed at thirst 100
            # for a night while the West agents (standing) got the line.
            known_water = getattr(context, "nearest_known_water", {}) or {}
            if isinstance(known_water, dict) and known_water.get("tile_id"):
                _lines.append(
                    f"Fact: the nearest drinkable tile you have observed is "
                    f"{known_water['tile_id']}, "
                    f"{_compass_offset(context.position, known_water['tile_id'], int(known_water.get('distance', 0))) or str(int(known_water.get('distance', 0))) + ' tiles away'}. A "
                    f"collapsed body can crawl one tile per heartbeat, and "
                    f"drinking from that tile satisfies thirst like a river."
                )
            # Phase 10RL: the shelter fact belongs HERE for the same reason the
            # water fact does -- this branch replaced the whole body section, and
            # a collapsed body is exactly who needs to know which way the roof is.
            known_shelter = getattr(context, "nearest_known_shelter", {}) or {}
            if isinstance(known_shelter, dict) and known_shelter.get("tile_id"):
                _lines.append(
                    f"Fact: the nearest finished shelter you have observed is "
                    f"a {known_shelter.get('object_type', 'shelter')} at "
                    f"{known_shelter['tile_id']}, "
                    f"{_compass_offset(context.position, known_shelter['tile_id'], int(known_shelter.get('distance', 0))) or str(int(known_shelter.get('distance', 0))) + ' tiles away'}, "
                    f"holding warmth near "
                    f"{known_shelter.get('comfort_floor', 45):g} inside however "
                    f"cold it is outside, and blocking rain entirely. A "
                    f"collapsed body can crawl one tile per heartbeat."
                )
            # Phase 10RN: and where the FOOD is. A downed body that holds none
            # cannot gather any, so the distance to food is the one fact that
            # makes the crawl a plan.
            known_food = getattr(context, "nearest_known_food", {}) or {}
            if isinstance(known_food, dict) and known_food.get("tile_id"):
                _lines.append(
                    f"Fact: the nearest food you have observed is "
                    f"{', '.join(known_food.get('kinds') or []) or 'food'} on "
                    f"{known_food['tile_id']}, "
                    f"{_compass_offset(context.position, known_food['tile_id'], int(known_food.get('distance', 0))) or str(int(known_food.get('distance', 0))) + ' tiles away'}, and a "
                    f"collapsed body can crawl one tile per heartbeat."
                )
        else:
            # Phase 10PM/10QH: the body's one-word state, as prose. The runtime
            # computes it with survival.vitals_state_label and caches it on
            # self_body.state; the prompt used to leave it in the observation
            # JSON and never render it, so the only genuinely alarming words
            # the world had ("collapsed", "failing", "dehydrated",
            # "starving", "freezing") reached an agent as a key rather than a
            # sentence. Derived here if the field is absent, so an older
            # observation still reads correctly.
            _state = _sb.get("state")
            if not isinstance(_state, str) or not _state.strip():
                _state = survival.vitals_state_label(_sb)
            thirst_val = _sb.get("thirst", 18) or 0
            hunger_val = _sb.get("hunger", 0) or 0
            current_values = (
                f"current thirst {thirst_val:g}/100, hunger {hunger_val:g}/100 "
                "(0 = fully hydrated / not hungry, 100 = severe; lower is better)"
            )
            damage_thresholds = (
                f"thirst vitality damage starts at {survival.THIRST_WEAKEN:g}; "
                f"hunger vitality damage starts at {survival.HUNGER_WEAKEN:g}"
            )
            if _state == "well":
                _lines.append(
                    f"Fact: your body is well; {current_values}. "
                    f"{damage_thresholds}."
                )
            elif _state:
                _lines.append(f"Fact: your body is {_state}.")
                _lines.append(f"Fact: {current_values}. {damage_thresholds}.")
            if thirst_val >= 40:
                _lines.append(
                    f"Your thirst is {round(thirst_val)}/100."                    # The lead time hunger has always had: the world states
                    # the danger BEFORE it starts, not on the heartbeat it
                    # begins. This sentence was gated on thirst >= 88, i.e.
                    # the exact tick DEHYDRATION_DRAIN applies, so an agent
                    # learned it was in danger at the same instant it was.
                    + (" Your vitality drains while thirst stays at 88 or "
                       "higher, and at 0 vitality you collapse.")
                )
                inventory = context.inventory if isinstance(context.inventory, dict) else {}
                carried_water = int(inventory.get("fresh_water", 0) or 0)
                # Phase 10QF: name the SOURCE. A river is unlimited and
                # satisfies 75; a cistern holds what was carried to it,
                # satisfies 55, and one drink empties one unit.
                source = str(_env.get("drinkable_source") or "")
                if source == "cistern":
                    water_note = (
                        f"This tile is drinkable: True, from a cistern holding "
                        f"{int(_env.get('drinkable_units', 0) or 0)} units; a "
                        f"drink from it satisfies 55 and uses one unit. "
                    )
                else:
                    water_note = (
                        f"This tile is drinkable: "
                        f"{_env.get('drinkable_water', False)}; "
                    )
                _lines.append(
                    "Fact: the drink action reduces thirst: a drinkable "
                    "current tile satisfies 75; one carried fresh_water or "
                    "one fresh_water from a clay_pot vessel satisfies 55. "
                    + water_note
                    + f"carried fresh_water units: {carried_water}. "
                    "Thirst rises 0.8 each heartbeat."
                )
                # Phase 10QM: the water they KNOW about, with a distance.
                # Measured overnight: 397 heartbeats with rivers in both
                # lanes' own roll-ups four to five tiles away and not one
                # drink from a river. The roll-up names the tiles and never
                # says how far, and nothing connected being thirsty to
                # knowing where water is.
                known_water = getattr(context, "nearest_known_water", {}) or {}
                if isinstance(known_water, dict) and known_water.get("tile_id"):
                    _lines.append(
                        f"Fact: the nearest drinkable tile you have observed "
                        f"is {known_water['tile_id']}, "
                        f"{_compass_offset(context.position, known_water['tile_id'], int(known_water.get('distance', 0))) or str(int(known_water.get('distance', 0))) + ' tiles away'} "
                        f"(distance is tiles, and you cross one tile per "
                        f"heartbeat)."
                    )
            if hunger_val >= 60:
                hunger_int = round(hunger_val)
                vitality_drain_note = (
                    " Your vitality drains while hunger stays at 88 or higher, and at 0 vitality you collapse."
                )
                _lines.append(
                    f"Your hunger is {hunger_int}/100.{vitality_drain_note}"
                )

                # Check belongings for edible foods and state them as grounded facts
                inventory = context.inventory if isinstance(context.inventory, dict) else {}
                edible_held = [
                    f"{k} (x{v})"
                    for k, v in sorted(inventory.items())
                    if k in (
                        "wild_berries", "mushrooms", "edible_roots",
                        "wild_apples", "nuts", "honeycomb", "wild_grain",
                        "fish", "shellfish", "meat", "cooked_meal",
                        "milk",
                    ) and isinstance(v, int) and v > 0
                ]
                if edible_held:
                    _lines.append(
                        f"Fact: you are carrying edible food in your belongings: {', '.join(edible_held)}. "
                        'The eat action consumes one unit of a named food from your belongings (e.g. {"action_type": "eat", "resource_kind": "<food_name>"}).'
                    )
                else:
                    _lines.append(
                        "Fact: the eat action consumes one unit of a named food from your belongings. "
                        "You currently hold no food in your belongings."
                    )

                hunger_fact_values = ", ".join(
                    f"{kind}: {int(survival.EAT_SATISFACTION[kind])}"
                    for kind in _PROMPT_HUNGER_FACT_ORDER
                    if kind in survival.EAT_SATISFACTION
                )
                _lines.append(
                    f"Fact: each food satisfies hunger ({hunger_fact_values}). "
                    "Storing food in containers protects your supply."
                )
                # Phase 10RN: WHERE the food is, with a distance. The block above
                # says whether the body holds any; nothing said which way to walk,
                # and measured 2026-11-14 east_adam retried a refused `eat` three
                # heartbeats running while nuts sat on a tile he had already
                # observed, one tile away.
                known_food = getattr(context, "nearest_known_food", {}) or {}
                if isinstance(known_food, dict) and known_food.get("tile_id"):
                    _lines.append(
                        f"Fact: the nearest food you have observed is "
                        f"{', '.join(known_food.get('kinds') or []) or 'food'} on "
                        f"{known_food['tile_id']}, "
                        f"{_compass_offset(context.position, known_food['tile_id'], int(known_food.get('distance', 0))) or str(int(known_food.get('distance', 0))) + ' tiles away'} "
                        f"(distance is tiles, and you cross one tile per "
                        f"heartbeat)."
                    )
            if (_sb.get("warmth", 100) or 100) <= 60:
                _lines.append(
                    f"Your warmth is {round(_sb.get('warmth', 0))}/100."
                    + (" Your vitality drains while warmth stays at 20 or "
                       "lower." if (_sb.get("warmth", 0) or 100) <= 20 else ""))
                _lines.append(
                    "Facts: a lit fire within three tiles raises warmth (+9 per heartbeat). "
                    "A shelter (or a built roof/cabin/hut/lean-to) holds warmth near 45 however cold it is outside, blocks rain entirely, and resting inside heals vitality twice as fast. "
                    "In rain an open fire is snuffed; a fire under a roof "
                    "keeps burning. A soaked body (wetness 50+) cannot "
                    "warm up until it dries.")
                # Phase 10RL: the fact this section was missing -- WHERE the roof
                # is. The rules above say a shelter solves cold and rain; nothing
                # said which way to walk, and measured 2026-11-14 the east pair
                # spent a winter night soaked and collapsed with their own
                # shelter (at foundation) somewhere they could not find.
                known_shelter = getattr(context, "nearest_known_shelter", {}) or {}
                if isinstance(known_shelter, dict) and known_shelter.get("tile_id"):
                    _lines.append(
                        f"Fact: the nearest finished shelter you have observed is "
                        f"a {known_shelter.get('object_type', 'shelter')} at "
                        f"{known_shelter['tile_id']}, "
                        f"{_compass_offset(context.position, known_shelter['tile_id'], int(known_shelter.get('distance', 0))) or str(int(known_shelter.get('distance', 0))) + ' tiles away'} "
                        f"(distance is tiles, and you cross one tile per "
                        f"heartbeat). Inside it warmth holds near "
                        f"{known_shelter.get('comfort_floor', 45):g} however cold "
                        f"it is outside, and it blocks rain entirely."
                    )

            # Sensory awareness of the elements and primitive survival
            if _env:
                tod = _env.get("time_of_day")
                season_name = _env.get("season")
                temp = _env.get("temperature")
                weather = _env.get("weather")
                by_fire = _env.get("by_fire")
                sheltered = _env.get("sheltered")

                # Environmental triggers: night, cold, rain, winter/autumn, or warmth dropping
                needs_element_salience = (
                    tod == "night"
                    or (temp is not None and temp <= 50.0)
                    or weather in ("rain", "storm", "blizzard")
                    or season_name in ("autumn", "winter")
                    or (_sb.get("warmth", 100) or 100) <= 60
                )

                if needs_element_salience:
                    env_desc = []
                    if tod == "night":
                        env_desc.append(f"Night has fallen (ambient temperature {temp}). The night chill drains warmth from exposed bodies.")
                    elif temp is not None and temp <= 50.0:
                        env_desc.append(f"The ambient temperature is cool ({temp}).")

                    if weather in ("rain", "storm", "blizzard"):
                        env_desc.append(f"Weather is {weather}. Open campfires are snuffed by rain unless protected under shelter.")

                    if season_name in ("autumn", "winter"):
                        env_desc.append(f"Season is {season_name}. Winter nights drop warmth toward cold levels (20 or lower), draining vitality directly.")

                    if sheltered:
                        env_desc.append("You are resting near shelter (a built hut, cabin, roof, wall, or lean-to), which slows warmth loss by more than half.")
                    elif by_fire:
                        env_desc.append("A nearby fire radiates warmth, protecting you from the cold.")
                    else:
                        env_desc.append("You are exposed to the open sky without fire or shelter.")

                    _lines.append(" ".join(env_desc))
                    _lines.append(
                        "Facts of the elements: "
                        "(1) Fire: A lit campfire or hearth within three tiles restores warmth fast (+9 per heartbeat), unless snuffed by rain. "
                        "(2) Shelter: A constructed shelter (lean-to, hut, cabin, roof, or wall) protects fires from rain and cuts warmth loss by more than half. "
                        "(3) Cave shelter: A cave mouth, cavern, overhang, grotto or burrow shelters exactly as a built structure does - it is the pre-built shelter the world gives away. "
                        "(4) Storage: Storing gathered provisions into containers (baskets, chests, caches, storage objects) on your tile creates shared reserves with your companion via use_object deposit and extract."
                    )

            # Sky forecast warning for upcoming rain/storms
            fc_next = _env.get("forecast_next")
            fc_hb = _env.get("weather_changes_at_heartbeat")
            if fc_next in ("rain", "storm", "blizzard") and fc_hb is not None:
                _lines.append(
                    f"Sky warning: Weather will turn to {fc_next} at heartbeat {fc_hb}. "
                    "Open fires will be snuffed by rain unless built under a roof or inside a shelter. "
                    "Resting in a shelter prevents storm exposure damage and cold drain."
                )

            # Wild bee colonies and honeycomb safety
            wild_bees = _env.get("wild_bees")
            if wild_bees:
                b_state = wild_bees.get("colony_state", "active")
                if b_state == "active":
                    _lines.append(
                        "Fact: A wild bee colony on this tile is actively buzzing around its honeycomb. "
                        "Gathering without smoke will cause defensive stings (-2.0 vitality). "
                        "Smoke from a nearby fire or cold weather calms the swarm for safe harvesting into your belongings. "
                        "Later eating a gathered honeycomb with the eat action satisfies 32 hunger points."
                    )
                elif b_state == "calmed":
                    _lines.append(
                        "Fact: Wild bees on this tile are calmed by nearby campfire smoke, allowing safe honeycomb gathering into your belongings. "
                        "Eating a gathered honeycomb with the eat action satisfies 32 hunger points."
                    )
                elif b_state == "dormant":
                    _lines.append(
                        "Fact: Wild bees on this tile are clustered dormant from cold/rain/night, allowing safe honeycomb gathering into your belongings. "
                        "Eating a gathered honeycomb with the eat action satisfies 32 hunger points."
                    )

        # Wildlife & Predator awareness: alert on wolf presence and ground the absolute sanctuary of shelter
        wildlife_obs = (context.observation or {}).get("wildlife") or {}
        nearby_wildlife = wildlife_obs.get("nearby") or []
        howling = wildlife_obs.get("howling", False)
        wolves_near = [w for w in nearby_wildlife if w.get("kind") == "wolf"]
        if wolves_near or howling:
            if wolves_near:
                min_dist = min(w.get("distance", 99) for w in wolves_near)
                closest_w = min(wolves_near, key=lambda w: w.get("distance", 99))
                _w_id_note = f" [id: {closest_w.get('id')}]" if closest_w.get("id") else ""
                _lines.append(f"Predator Alert: A wolf is nearby ({min_dist} tiles away{_w_id_note}).")
            else:
                _lines.append("Predator Alert: Wolf howls echo in the dark.")
            _lines.append(
                "Fact: Predators physically refuse to enter constructed shelters (huts, lean-tos, cabins, roofs) "
                "or approach within 3 tiles of a lit fire. Inside a constructed shelter or beside a lit fire, "
                "you are completely safe from animal attacks."
            )

        # Fauna (10JN/10JR/10KH): tameable animals, distant horizon sightings, and snakes
        _lines.extend(_format_fauna_lines((context.observation or {}).get("fauna") or {}))


        # Permanent continental scale grounding and active embodiment (Phase 10JV/10JX).
        # These are world-scale facts, not the body speaking at a moment of need,
        # so they belong to their own section. Appending them to `_lines` made a
        # perfectly well body emit a YOUR BODY header every heartbeat -- the
        # exact nagging the section was designed to avoid
        # (tests/test_body_section.py::test_well_body_is_silent).
        scale_lines.append(
            "Fact: The continent is a vast, continuous landmass spanning 40,000 tiles (200x200). Your explored territory covers only a tiny fraction (<2%) of the world. Beyond your immediate sight lie high mountain ridges, river valleys, unexplored biomes, wild and domestic animals, and unmined resources. The world is never exhausted."
        )
        scale_lines.append(
            "Fact: Part of being an embodied inhabitant is active learning: exploring the frontier, hewing timber, building modular compound shelters, and experimenting with physical materials to survive and thrive."
        )

        # Compound and garden affordances
        pub_objs = context.world_public_objects or {}
        for obj in pub_objs.values():
            if isinstance(obj, dict):
                otype = str(obj.get("object_type", "")).lower()
                crop = obj.get("crop")
                if "garden" in otype and crop:
                    chb = crop.get("planted_heartbeat", 0)
                    if context.heartbeat_number - chb >= 61:
                        _lines.append(f"Garden bed [{obj.get('object_id')}] is mature. You can harvest it using harvest_crop.")

    # Settlement awareness facts (Phase 10KX/10KZ).
    #
    # These live in their OWN section, not under YOUR BODY: a fact about
    # timber or shelter is a statement about holdings and place, not about
    # "the store speaking at the moment of need". They are also rendered
    # independently of self_body -- appending them to _lines had the side
    # effect of forcing the body section into existence even when no body
    # data existed, which changed the prompt contract for every prompt
    # lacking self_body.
    settlement_lines: list[str] = []
    inv = context.inventory if isinstance(context.inventory, dict) else {}
    timber = inv.get("timber", 0) or 0
    if timber == 0:
        settlement_lines.append(
            "Fact: you hold no structural timber. Felling a tree into timber "
            "requires hew_timber with an axe or knapped blade."
        )
    else:
        settlement_lines.append(
            f"Fact: you hold {timber} structural timber in your belongings."
        )

    if not getattr(context, "owns_shelter", False):
        settlement_lines.append("Fact: you own no shelter of your own.")

    footprint = int(getattr(context, "home_network_footprint", 0) or 0)
    if footprint > 0:
        # Phase 10QC / 10QU: warmth and recovery follow the best structure rung
        # via _home_thermal_index, while tier_weight governs storage-cellar
        # food budget. Both lines in SETTLEMENT must report the same comfort
        # floor that the physics actually grants.
        from backend.world.first_pair_runtime import (
            _FOOTPRINT_SATURATION,
            _home_tier_weight,
            _home_network_tier,
            _home_thermal_index,
        )
        best_rung = 0
        home = getattr(context, "home_rung", {}) or {}
        if isinstance(home, dict):
            best_rung = int(home.get("best_rung") or home.get("rung") or 0)
        tier_weight = _home_tier_weight(footprint, best_rung)
        floor, decay, regen, downed, approach = _home_network_tier(
            _home_thermal_index(best_rung)
        )
        settlement_lines.append(
            f"Fact: connected roofed home footprint is {footprint} "
            f"(saturates at {_FOOTPRINT_SATURATION}); best structure rung in "
            f"the network is {best_rung if best_rung else 'none'}; tier weight "
            f"is {tier_weight}; comfort floor is {floor:g}; cold decay factor "
            f"is {decay:g}; rest recovery is {regen:g} per heartbeat; downed "
            f"recovery is {downed:g} per heartbeat; warmth approach is "
            f"{approach:g}; storage-cellar food budget is "
            f"{20 * max(1, tier_weight)} units."
        )
    tool_condition = getattr(context, "tool_condition", {}) or {}
    if isinstance(tool_condition, dict) and tool_condition:
        parts = []
        for kind, remaining in sorted(tool_condition.items()):
            if isinstance(remaining, list) and remaining:
                if len(remaining) > 6:
                    # Collapse tool spam (300+ identical entries) into a count
                    # plus durability range instead of dumping the whole list.
                    parts.append(
                        f"{kind} x{len(remaining)} "
                        f"(min {min(remaining)}, latest {remaining[-1]})"
                    )
                else:
                    parts.append(f"{kind} {remaining}")
        if parts:
            settlement_lines.append(
                "Fact: tool condition (uses left per item): "
                + ", ".join(parts)
                + "."
            )

    food_freshness = getattr(context, "food_freshness", {}) or {}
    if isinstance(food_freshness, dict) and food_freshness:
        parts = []
        for kind, data in sorted(food_freshness.items()):
            if not isinstance(data, dict):
                continue
            lots = data.get("lots") or []
            if lots:
                parts.append(
                    f"{kind}: "
                    + ", ".join(f"{lot['quantity']} born hb {lot['born_hb']}" for lot in lots if isinstance(lot, dict))
                )
        if parts:
            settlement_lines.append(
                "Fact: oldest tracked held food lots: " + "; ".join(parts) + "."
            )

    stone = inv.get("stone", 0) or 0
    wood = inv.get("wood", 0) or 0
    if stone > 0 or wood > 0:
        settlement_lines.append(
            f"Fact: you hold {stone} stone and {wood} wood in your belongings."
        )

    # Phase 10PW: the home you are standing in, as a fact. Warmth floor, rest
    # recovery and cellar budget were all real (10PJ) but invisible, so neither
    # the agent nor the operator could see a house level up.
    home = getattr(context, "home_rung", {}) or {}
    if isinstance(home, dict) and home:
        settlement_lines.append(
            f"Fact: you are inside a {home.get('object_type', 'shelter')} "
            f"(rung {home.get('rung', 1)}) with footprint {home.get('footprint', 1)}; "
            f"comfort floor is {home.get('comfort_floor', 45):g}; "
            f"cold decay factor is {home.get('cold_decay', 0.45):g}; "
            f"rest recovery is {home.get('rest_regen', 1.0):g} per heartbeat; "
            f"cellar food budget is {home.get('cellar_budget', 20)} units; "
            f"it can bank {home.get('water_store', 3)} units of fresh water, "
            f"and while it holds water this tile can be drunk from."
        )

    # Phase 10QE: the partner's condition, as a fact. The operator asked what
    # the NPCs would want: "I'd want to know where my partner is and what
    # state they're in." east_eve asked exactly that ("Are you alive?") and
    # the world could not answer it. Facts only - never a directive about
    # what to do about it.
    partner_state = getattr(context, "partner_state", {}) or {}
    if isinstance(partner_state, dict) and partner_state:
        # Phase 10SL: the bearing to the partner, from the SAME helper every
        # other target uses. Without it the model re-derived a direction each
        # heartbeat and got it backwards (east_adam: "Move east" while moving
        # north), which is what turned a delivery into a two-tile bounce.
        partner_bearing = ""
        if partner_state.get("tile_id"):
            _pb = _compass_offset(context.position, str(partner_state["tile_id"]),
                                  int(partner_state.get("distance", 0) or 0))
            partner_bearing = f" ({_pb})" if _pb else ""
        if partner_state.get("downed"):
            settlement_lines.append(
                f"Fact: your partner is collapsed at "
                f"{partner_state.get('tile_id', 'an unknown tile')}"
                f"{partner_bearing} "
                f"(vitality {partner_state.get('vitality', 0):g}, thirst "
                f"{partner_state.get('thirst', 0):g}, hunger "
                f"{partner_state.get('hunger', 0):g}). While you stand on "
                f"that tile they draw on the food and fresh_water you "
                f"carry, and on anything left in objects there.")
        else:
            pdist = partner_state.get("distance")
            in_reach = (
                " (within reach for give)"
                if isinstance(pdist, (int, float)) and not isinstance(pdist, bool) and pdist <= 1
                else ""
            )
            settlement_lines.append(
                f"Fact: your partner is at "
                f"{partner_state.get('tile_id', 'an unknown tile')}"
                f"{partner_bearing}{in_reach}, "
                f"vitality {partner_state.get('vitality', 100):g}, thirst "
                f"{partner_state.get('thirst', 0):g}, hunger "
                f"{partner_state.get('hunger', 0):g}, state "
                f"{partner_state.get('state') or 'well'}.")

    build_here = getattr(context, "construction_here", {}) or {}
    if isinstance(build_here, dict) and build_here:
        from backend.world.first_pair_runtime import _CONSTRUCTION_STAGES

        stage = build_here.get("stage", "foundation")
        progress = build_here.get("progress", 0)
        total = build_here.get("stages_total", 5)
        remaining = build_here.get("remaining_floor") or {}
        remaining_txt = ", ".join(
            f"{k} {v}" for k, v in sorted(remaining.items())
            if isinstance(v, int) and v > 0
        )
        # Phase 10RX: measured 2026-11-15 -- west_adam asked "Which wall should I
        # build on foundation tile cont_b_gen_26_55 to satisfy the stage plan?"
        # SEVEN heartbeats running, and built 13 `wall` objects, while his own
        # project sat one stage from finished with an EMPTY remaining floor. The
        # stages are named after parts of a building, and the third is literally
        # `walls`, so the name read as an object to construct -- and nothing said
        # that an empty stage floor means the rest is free.
        tail = (f"; still needed: {remaining_txt}" if remaining_txt
                else "; no materials are needed for the rest of it")
        stage_names = ", ".join(str(s) for s in _CONSTRUCTION_STAGES)
        settlement_lines.append(
            f"Fact: {build_here.get('object_type', 'structure')} "
            f"{build_here.get('object_id', '')} on this tile is under "
            f"construction at stage {stage} ({progress}/{total}){tail}. Stage "
            f"names are PHASES, not objects to build ({stage_names}). A `wall`, "
            f"`roof` or other structural object is a separate component and does "
            f"NOT advance this project. Calling build again with the same "
            f"object_id on this tile advances it one stage."
        )

    # Phase 10PT: the partner's hoard, as a fact. West Eve hit 218
    # "Insufficient timber: need 2, hold 0" rejections while West Adam held
    # 198 timber she could not see. Rendering it changes nothing about the
    # rules -- it removes an information gap, exactly like the 10OU roll-up.
    # Never a directive: it names holdings, never who should move or ask.
    partner = getattr(context, "partner_holdings", {}) or {}
    if isinstance(partner, dict) and partner:
        parts = []
        for kind in ("timber", "wood", "stone", "clay", "fiber_plants",
                     "flint", "iron_ore", "iron", "fresh_water"):
            value = partner.get(kind, 0)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                parts.append(f"{kind} {value}")
        tools = partner.get("tools")
        if isinstance(tools, dict):
            for kind, value in sorted(tools.items()):
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    parts.append(f"{kind} {value}")
        if parts:
            settlement_lines.append(
                "Fact: your companion holds " + ", ".join(parts) + "."
            )

    # Phase 10SX: WHERE THE MATERIALS ARE. Measured 2026-11-16: west asked
    # "What is the nearest location where I can find stone?" and "What mechanism
    # do I need to obtain structural timber or an axe?" EVERY HOUR for SIXTEEN
    # HOURS, and the world held the answer in that agent's own known map the
    # whole time -- while already disclosing the nearest water, shelter and food.
    # Facts drawn from the agent's own memory: a distance and a bearing, never an
    # instruction about what to do with it.
    materials = getattr(context, "nearest_known_materials", {}) or {}
    if isinstance(materials, dict) and materials:
        parts = []
        for kind, where in sorted(
                materials.items(),
                key=lambda kv: int((kv[1] or {}).get("distance", 0)
                                   if isinstance(kv[1], dict) else 0)):
            if not isinstance(where, dict) or not where.get("tile_id"):
                continue
            dist = int(where.get("distance", 0) or 0)
            if dist == 0:
                parts.append(f"{kind}: your current tile")
                continue
            bearing = _compass_offset(
                context.position, str(where["tile_id"]), dist)
            parts.append(
                f"{kind}: {where['tile_id']} "
                f"({bearing or str(dist) + ' tiles away'})")
        if parts:
            # Phase 10UA: connect the resource to the ACTION. Measured 2026-11-22:
            # east_eve hit "needs at least 1 structural timber" FIFTY times in 60
            # heartbeats with 0 hew_timber attempts ever -- she knew where the
            # stone was, but not that a wood tile is a FOREST she can hew for
            # structural timber. A wood tile is not a wood pile: it is trees.
            settlement_lines.append(
                "Fact: the nearest tiles you have observed holding the materials "
                "a build needs, by distance -- " + "; ".join(parts) + ". A tile "
                "that lists wood is a FOREST: strike it with hew_timber (an axe "
                "or knapped blade) to get structural timber for the ladder."
            )

    settlement_section = ""
    if settlement_lines:
        settlement_section = (
            "--- SETTLEMENT (your holdings and shelter, stated as facts) ---\n"
            + "\n".join("- " + line for line in settlement_lines)
        )

    scale_section = ""
    if scale_lines:
        scale_section = (
            "--- THE WORLD (scale and embodiment) ---\n"
            + "\n".join("- " + line for line in scale_lines)
        )

    # Phase 10RJ: a collapsed body gets the menu it can actually use. The full
    # list would be refused action by action by the runtime, which taught this
    # agent nothing (five heartbeats of extract, then gather).
    _body_now = (context.observation or {}).get("self_body") or {}
    actions_desc = (_COLLAPSED_ACTIONS_DESC if _body_now.get("downed")
                    else _AVAILABLE_ACTIONS_DESC)

    # Phase 10OU-C: resources the agent has personally observed on visited
    # tiles, from its own known map. Same factual register — absent when
    # empty, never the true map, never a suggestion.
    rollup = getattr(context, "observed_resource_rollup", "") or ""
    resource_section = ""
    if rollup:
        resource_section = (
            "--- RESOURCES OBSERVED ON VISITED TILES ---\n"
            f"- Resources observed on visited tiles: {rollup}."
        )

    if _lines:
        body_section = (
            "--- YOUR BODY (the store, speaking at the moment of need) ---\n"
            + "\n".join("- " + line for line in _lines)
        )

    # --- Operator: a human is watching and can write ---
    if context.operator_messages:
        op_lines = [
            f"[{m.get('author') or 'the operator'}] {m.get('text', '')}"
            for m in context.operator_messages[-5:]
        ]
        operator_section = (
            "--- MESSAGES FROM THE OPERATOR (a human is watching and can write to you) ---\n"
            + "\n".join(op_lines)
            + "\n(You may reply with leave_public_message, or ask with ask_human. "
            "Nothing obliges you to answer, and a human is not the world.)"
        )
    else:
        operator_section = ""

    return f"""You are {context.canonical_name}, an agent operating inside a constructed world simulation.

Your persistent identity:
- Agent ID: {context.agent_id}
- Canonical name: {context.canonical_name}
- Canonical ref: {context.canonical_ref}

You share this world with {context.other_agent_name} (agent ID: {context.other_agent_id}, ref: {context.other_agent_ref}). You are distinct agents with separate private memories.

{charter_section}

{anchor_section}

{belongings_section}

{settlement_section}
{scale_section}

{resource_section}

{body_section}

{physics_section}

{operator_section}

Current heartbeat: {context.heartbeat_number}
Your position: {context.position} ({_coords_text(context.position)})

{context.continuity_section}

Your observation:
{json.dumps(context.observation, indent=2)}

--- PRIVATE MEMORIES (SELECTED SUBSET) ---
{selected_mem_str}

IMPORTANT: The memories shown above are a selected subset of your full private memory. You have {context.memory_selection_manifest.get('raw_private_memory_count', 0)} total private memories in your persistent store; only {context.memory_selection_manifest.get('selected_private_memory_count', 0)} are included in this request. Older or lower-relevance memories may be compressed into derived summaries below. Lack of a memory in this prompt does NOT prove the event never occurred. The other agent's private memories are never available to you.

--- DERIVED MEMORY SUMMARIES ---
{summaries_str}

Note: These summaries are derived interpretations linked to raw evidence. They may compress older experiences. Each summary references specific raw memory IDs.

--- PUBLIC RELATIONSHIP EVENTS ---
{public_record_line}
{action_report}
{build_report}
{rel_events_str}

Note: These are observable public interaction events recorded from validated world outcomes. No emotional scores, trust ratings, or social attachment values are assigned.

Your current goals:
{goals_str}

Public world objects at your position:
{objects_str}

Habitat allowed tiles: {context.habitat_allowed_tiles}
Movement allowed (original habitat): {context.habitat_movement_allowed}

--- RUNTIME CONTEXT ---
Tiles you can move to (one edge per heartbeat): {moves_str}
Your active capabilities: {caps_str}
Other agents at your current tile: {occupants_str}
Visible public messages: {vis_msgs_str}
Human answers you have received: {ans_questions_str}

{movement_note}

Unresolved questions you have asked:
{unanswered_str}

Answers you have received:
{answered_str}
{actions_desc}
{_CRAFT_RECIPE_DESC}
{_STRUCTURE_LADDER_DESC}
{_HOME_NETWORK_DESC}
{_STRUCTURAL_TIMBER_DESC}
{_MESSAGE_FIELD_DESC}
You must respond with a single JSON object containing exactly these fields:
- observation_summary (string): a concise summary of what you observe
- self_model_update (string or null): an optional update to your internal self-model
- goal_updates (list): list of goal update objects, each with exactly goal_id, agent_id, description and status, and no other keys. status is ONE of these four tokens, spelled exactly: active, in_progress, completed, abandoned (note the underscore in in_progress; "in progress" with a space is not a status)
- proposed_action (object or null): either null to take no action, or ONE action object that carries action_type plus exactly the fields that action's line in "Available actions" lists, and no other keys (an extra key is a validation error)
- memory_candidates (list): list of memory objects, each with type and content
- questions_for_humans (list): list of question objects, each with question_id, question, reason_for_asking, related_goal_id (or null), requested_human_capability, urgency
- uncertainty (string): what you are uncertain about
- decision_summary (string): a concise inspectable explanation of your reasoning
- confidence (float): a value between 0 and 1 indicating your confidence

Do not include any text outside the JSON object. Do not include chain-of-thought.
"""


# ---------------------------------------------------------------------------
# Model Cognition Backend
# ---------------------------------------------------------------------------


_OLLAMA_LOCAL_API_KEY_PLACEHOLDER = "ollama"


def _client_api_key(config: ProviderConfig) -> str | None:
    """Return the api_key to hand the OpenAI SDK for a real client.

    Local Ollama (``provider_type == "ollama"``) genuinely requires no
    credential, so ``ProviderConfig.api_key`` remains ``None``. However the
    OpenAI SDK 2.24 constructor requires a non-empty api_key string, even
    though the local OpenAI-compatible endpoint ignores authentication.
    Supply a fixed, non-secret local placeholder only at this SDK construction
    boundary for Ollama; every other provider passes its supplied api_key
    through unchanged (``resolve_provider`` already guarantees non-empty for
    remote providers). The placeholder is not a credential and must never be
    logged or persisted as one.
    """
    if config.provider_type == "ollama" and not config.api_key:
        return _OLLAMA_LOCAL_API_KEY_PLACEHOLDER
    return config.api_key


class ModelCognitionBackend(CognitionBackend):
    """Cognition backend backed by an OpenAI-compatible model provider.

    Performs bounded, operator-configured provider transport to obtain
    cognition output.  Context is read-only; outputs are proposals that
    pass through runtime validation.  Accepts an optional injected client
    (fake transport) for testing—no real provider transport is attempted
    when a client is injected.
    """

    def __init__(
        self,
        agent_ref: str,
        client: Any = None,
    ) -> None:
        self._agent_ref = agent_ref
        self._config = resolve_provider()

        # Per-agent model override (10JB): if GENESIS_FIRST_PAIR_MODEL_<REF>
        # is set, use it as this agent's primary model on the resolved
        # provider lane. The fallback model remains shared.
        agent_model = os.environ.get(
            f"GENESIS_FIRST_PAIR_MODEL_{agent_ref.upper()}", ""
        ).strip()
        if agent_model:
            self._config = ProviderConfig(
                provider_type=self._config.provider_type,
                base_url=self._config.base_url,
                model=agent_model,
                api_key=self._config.api_key,
            )

        # Phase 10SS: per-agent KEY override, the same shape as the model one,
        # for the operator's intent that each agent spend its OWN credential so
        # one agent's quota cannot starve another's.
        agent_key = os.environ.get(
            f"GENESIS_FIRST_PAIR_API_KEY_{agent_ref.upper()}", ""
        ).strip()
        if agent_key:
            self._config = ProviderConfig(
                provider_type=self._config.provider_type,
                base_url=self._config.base_url,
                model=self._config.model,
                api_key=agent_key,
            )

        self._fallback_config = resolve_fallback_provider(self._config)
        self._fallback_client = None
        self._client = client or OpenAI(
            base_url=self._config.base_url,
            api_key=_client_api_key(self._config),
            timeout=300.0,
        )
        self._model = self._config.model
        self._last_serving_provider_type = self._config.provider_type
        self._last_fallback_used = False
        self._last_primary_failure = ""

        # Phase 10SS: the PRODUCTION path never built a credential pool. The
        # pool wiring lived only in `with_client`, and production reaches this
        # class through `_get_cognition_backend`, which calls
        # `ModelCognitionBackend(ref)` -- so `_call_with_transport_retry` found
        # no `_key_pool`, rotated NOTHING, and spent the single
        # `GENESIS_FIRST_PAIR_API_KEY` while the vault's pools sat inert. The
        # tests did not catch it because `test_cognition_key_rotation` assigns
        # `backend._key_pool` by hand instead of letting the constructor build
        # one, so the suite proved rotation works and never that it is WIRED.
        #
        # An injected client means a fake transport: build no pool, exactly as
        # `with_client` documents, so a fake is never replaced by a real client
        # made from ambient credentials. An agent with its OWN key gets an empty
        # pool too -- the whole point is that it cannot spend anyone else's.
        self._denylist_path = _DEADKEYS_PATH
        self._key_pool_denylist = load_denylist_file(self._denylist_path)
        if client is not None or agent_key:
            self._key_pool = []
        else:
            self._key_pool = build_lane_key_pool(
                _lane_key_family(self._config),
                denylist=self._key_pool_denylist)
        self._key_pool_dead: list[str] = []

    @classmethod
    def from_provider_config(
        cls,
        agent_ref: str,
        config: ProviderConfig,
        fallback_config: ProviderConfig | None = None,
        fallback_client: Any = None,
    ) -> ModelCognitionBackend:
        self = cls.__new__(cls)
        self._agent_ref = agent_ref
        self._config = config
        self._fallback_config = (
            fallback_config
            if fallback_config is not None
            else resolve_fallback_provider(config)
        )
        self._fallback_client = fallback_client
        self._client = OpenAI(
            base_url=config.base_url,
            api_key=_client_api_key(config),
            timeout=300.0,
        )
        self._model = config.model
        self._last_serving_provider_type = config.provider_type
        self._last_fallback_used = False
        self._last_primary_failure = ""
        return self

    @classmethod
    def with_client(
        cls,
        agent_ref: str,
        client: Any,
        config: ProviderConfig,
        fallback_config: ProviderConfig | None = None,
        fallback_client: Any = None,
        key_pool: list[str] | None = None,
    ) -> ModelCognitionBackend:
        self = cls.__new__(cls)
        self._agent_ref = agent_ref
        self._config = config
        self._fallback_config = fallback_config
        self._fallback_client = fallback_client
        self._client = client
        self._model = config.model
        self._last_serving_provider_type = config.provider_type
        self._last_fallback_used = False
        self._last_primary_failure = ""
        # Credential pool for this lane. Built once per runner process (each
        # heartbeat is a fresh process) from the sim vault, minus every
        # fingerprint already known dead. This is the wiring that was
        # missing on 2026-09-30: the pool existed but only the synthesis
        # backfill used it, so the heartbeat's single key hit its daily free
        # cap and the pair went silent for 46 heartbeats with three healthy
        # credentials sitting unused.
        #
        # `key_pool` is explicit: pass a list to pin the credentials this
        # backend may use (tests pin it, production lets it come from the
        # vault). Passing [] means "no rotation, use the injected client",
        # which is why a fake client is never silently replaced by a real
        # one built from ambient environment credentials.
        self._denylist_path = _DEADKEYS_PATH
        self._key_pool_denylist = load_denylist_file(self._denylist_path)
        # Phase 10SS: the documented invariant is that an injected client is
        # never silently replaced by a real one built from ambient credentials.
        # The rotation path in `_call_with_transport_retry` DOES replace it when
        # the pool is non-empty -- it constructs `OpenAI(...)` from a pool key --
        # so an injected client with no explicitly-passed pool must yield NO
        # pool. Otherwise an ambient NVIDIA_API_KEYS/OPENROUTER_API_KEYS diverts
        # a fake transport straight onto the network, which is what a leaked
        # environment variable did to eight transport tests.
        if key_pool is not None:
            self._key_pool = list(key_pool)
        elif client is not None:
            self._key_pool = []
        else:
            self._key_pool = build_lane_key_pool(
                _lane_key_family(config),
                denylist=self._key_pool_denylist)
        self._key_pool_dead: list[str] = []
        return self

    @property
    def provider_type(self) -> str:
        return self._config.provider_type

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def serving_provider_type(self) -> str:
        """Provider type of the lane that served the last request (the
        primary by default; the fallback lane once it has served)."""
        return self._last_serving_provider_type

    @property
    def fallback_used(self) -> bool:
        """True when the fallback lane served the last cognition request."""
        return getattr(self, "_last_fallback_used", False)

    @property
    def primary_failure_reason(self) -> str:
        """Sanitized primary-lane failure reason for the last request;
        empty when the primary lane succeeded."""
        return getattr(self, "_last_primary_failure", "")

    def observe_and_orient(self, context: AgentContext) -> CognitionOutput:
        system_prompt = build_system_prompt(context)
        raw_output, err = self._call_model_with_repair(system_prompt, context)

        if err or raw_output is None:
            safe_err = sanitize_provider_error(Exception(err)) if err else "unknown_error"
            return CognitionOutput(
                action=None,
                memory_write=[{"type": "error", "content": safe_err}],
                goal_updates=None,
                questions_raised=None,
                internal_reasoning=f"Model call failed. {safe_err}",
                confidence=0.0,
                uncertainty=f"Provider timeout or error: {safe_err}",
            )

        validated = validate_model_output(raw_output, context.agent_id)

        if not validated.is_valid:
            return CognitionOutput(
                action=None,
                memory_write=[{
                    "type": "validation_error",
                    "content": "; ".join(validated.validation_errors),
                }],
                goal_updates=None,
                questions_raised=None,
                internal_reasoning=f"Output validation failed: {'; '.join(validated.validation_errors)}",
                confidence=0.0,
                uncertainty=f"Output validation failed: {'; '.join(validated.validation_errors)}",
            )

        # Build action dict from validated proposal
        action: dict | None = None
        if validated.proposed_action:
            at = validated.proposed_action.get("action_type")
            if at and at != "no_action":
                action = dict(validated.proposed_action)

        # Memory candidates
        memory_write: list[dict] | None = None
        if validated.memory_candidates:
            memory_write = [
                {"type": m["type"], "content": m["content"]}
                for m in validated.memory_candidates
            ]

        # Goal updates
        goal_updates: list[dict] | None = None
        if validated.goal_updates:
            goal_updates = validated.goal_updates

        # Questions
        questions: list[dict] | None = None
        if validated.questions_for_humans:
            questions = [
                {
                    "question_id": q["question_id"],
                    "question": q["question"],
                    "reason_for_asking": q["reason_for_asking"],
                    "related_goal_id": q.get("related_goal_id"),
                    "requested_human_capability": q.get("requested_human_capability", ""),
                    "urgency": q.get("urgency", "low"),
                }
                for q in validated.questions_for_humans
            ]

        reasoning_parts = []
        if validated.observation_summary:
            reasoning_parts.append(f"Observed: {validated.observation_summary[:120]}")
        if validated.decision_summary:
            reasoning_parts.append(f"Decided: {validated.decision_summary[:120]}")
        if validated.uncertainty:
            reasoning_parts.append(f"Uncertain about: {validated.uncertainty[:80]}")

        return CognitionOutput(
            action=action,
            memory_write=memory_write,
            goal_updates=goal_updates,
            questions_raised=questions,
            message=validated.message,
            internal_reasoning="; ".join(reasoning_parts) if reasoning_parts else "No cognition details.",
            confidence=validated.confidence,
            observation_summary=validated.observation_summary,
            decision_summary=validated.decision_summary,
            uncertainty=validated.uncertainty,
            continuity_update=validated.continuity_update,
        )

    def _call_with_transport_retry(
        self,
        messages: list[dict],
        *,
        temperature: float,
        max_tokens: int,
        budget: list[int],
        client: Any = None,
        model: str | None = None,
        config: ProviderConfig | None = None,
    ) -> tuple[Any | None, str | None]:
        """One logical model call with bounded transport retry (10IV).

        Retries ONLY transient transport failures (provider/header timeout,
        connection timeout/reset, HTTP 429, HTTP 5xx) and ONLY on the NVIDIA
        and OpenRouter lanes — a transient 429/timeout slows the request
        down (bounded attempts, bounded backoff) instead of failing the
        cycle on the first hit. Authentication, authorization,
        configuration, and model errors (other 4xx) fail immediately on
        the first attempt. ``budget`` is a single-item list holding the
        remaining transport attempts for this cognition request (max 3
        total per request per lane). ``client``/``model``/``config`` select
        the lane for this call (primary by default, or the fallback lane);
        each lane keeps its own retry policy.

        Returns (response, sanitized_error). The error records the attempt
        count and never contains the configured credential. A valid response
        is never re-requested; transport retry and JSON repair are separate
        mechanisms.
        """
        use_client = client if client is not None else self._client
        use_model = model if model is not None else self._model
        use_config = config if config is not None else self._config
        retryable_lane = use_config.provider_type in ("nvidia", "openrouter")
        # Credential rotation. The primary lane carries a pool (see
        # build_lane_key_pool): a spent or revoked key must MOVE to the next
        # credential, not be retried into the same wall. This is what was
        # missing on 2026-09-30, when the pair's single key hit its daily
        # free cap and the world went silent for 46 heartbeats while three
        # healthy keys sat unused. The fallback lane passes an explicit
        # client and keeps the single-credential behavior.
        pool_attr = getattr(self, "_key_pool", None)
        dead = set(getattr(self, "_key_pool_denylist", set()) or set())
        # The denylist holds FINGERPRINTS; the pool holds raw credentials.
        # Comparing them directly would deny nothing, so a dead key would be
        # retried forever. Fingerprint every candidate, as _filter_denied does.
        raw_pool = [k for k in (pool_attr or []) if k]
        # Denylisting is the ONLY reason to write a credential off. The
        # configured key is excluded from ROTATION -- it is already the first
        # attempt -- but it must NOT count as "unusable". Phase 10SS: wiring the
        # pool into production exposed this, because the NVIDIA lane's pool holds
        # exactly the configured key (`NVIDIA_API_KEYS` == `NVIDIA_NIM_API_KEY`),
        # so `pool` came out empty and the guard below refused EVERY heartbeat.
        alive = [k for k in raw_pool if key_fingerprint(k) not in dead]
        pool = [k for k in alive if k != use_config.api_key]
        # A pool that exists with credentials in it, yet has NOTHING ALIVE left,
        # means every credential on this lane is known dead: fail closed rather
        # than spend a request on one already written off. An EMPTY pool is not
        # that case - it means this process has no vault credentials and the
        # lane is running on the single configured key, which is the historical
        # behavior and stays.
        if client is None and raw_pool and not alive:
            return None, "no usable provider keys in pool: refusing network call"
        cursor = 0
        attempts_used = 0
        while True:
            attempts_used += 1
            budget[0] -= 1
            if client is None and pool:
                key = pool[cursor % len(pool)]
                try:
                    use_client = OpenAI(base_url=use_config.base_url,
                                        api_key=key, timeout=300.0)
                except Exception as exc:
                    last_error = (f"client construction failed: "
                                  f"{type(exc).__name__}")
                    return None, last_error
            try:
                response = use_client.chat.completions.create(
                    model=use_model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                return response, None
            except Exception as e:
                raw_message = _redact_secret_text(str(e), use_config)
                # Every pool credential is redacted, not just the configured
                # one: with rotation the ACTIVE key is usually not
                # use_config.api_key, and a provider error that echoes it
                # would otherwise put live key material in the store.
                raw_message = _redact_pool_keys(
                    raw_message, [k for k in pool if k] +
                    [use_config.api_key or ""])
                safe_error = sanitize_provider_error(Exception(raw_message))
                last_error = f"{safe_error} (transport attempts: {attempts_used})"
                # A dead credential is remembered, never retried: the next
                # heartbeat's process must not pay for it again.
                if _status_is_dead(e) and pool:
                    dead_key = pool[cursor % len(pool)]
                    if getattr(self, "_denylist_path", None) is not None:
                        record_dead_key_file(dead_key, self._denylist_path)
                    self._key_pool_denylist = (
                        set(getattr(self, "_key_pool_denylist", set()) or set())
                        | {key_fingerprint(dead_key)})
                    self._key_pool_dead = list(
                        getattr(self, "_key_pool_dead", []) or []) + [dead_key]
                # Rotation advances on a spent quota (429) and on a dead
                # credential (401/403). Both mean "this key cannot serve,
                # try another" — the reason the wall moved past them.
                if pool and _is_429(e) or (pool and _status_is_dead(e)):
                    cursor += 1
                if (
                    not retryable_lane
                    or budget[0] <= 0
                    or not _is_retryable_transport_error(e)
                ):
                    return None, last_error
                backoff_index = min(
                    attempts_used - 1, len(_TRANSPORT_BACKOFF_SECONDS) - 1
                )
                time.sleep(_TRANSPORT_BACKOFF_SECONDS[backoff_index])

    def _fallback_transport(
        self,
        messages: list[dict],
        *,
        temperature: float,
        max_tokens: int,
        budget: list[int],
    ) -> tuple[Any | None, str | None]:
        """One logical model call on the fallback lane. The fallback client
        is constructed lazily on first use. Retry policy follows the lane's
        own 10IV rule (transient-only retry on the NVIDIA lane; single
        attempt on any other lane)."""
        if self._fallback_client is None:
            self._fallback_client = OpenAI(
                base_url=self._fallback_config.base_url,
                api_key=_client_api_key(self._fallback_config),
                timeout=300.0,
            )
        return self._call_with_transport_retry(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            budget=budget,
            client=self._fallback_client,
            model=self._fallback_config.model,
            config=self._fallback_config,
        )

    def _call_model_with_repair(
        self, system_prompt: str, context: AgentContext
    ) -> tuple[dict | None, str | None]:
        # Shared transport-attempt budget: max 3 transport attempts per
        # cognition request (10IV). Transport retry and JSON repair are
        # separate mechanisms; the JSON repair below stays a single bounded
        # round and a valid response is never re-requested. When a fallback
        # lane is configured, it is attempted once after the primary lane
        # fails, with its own bounded budget; the repair round runs on the
        # lane that served. Provenance: the sanitized primary failure that
        # triggered the fallback is retained even when the fallback
        # succeeds, and ``fallback_used`` marks the lane that actually
        # served.
        self._last_fallback_used = False
        self._last_primary_failure = ""
        budget = [_MAX_TRANSPORT_ATTEMPTS]

        response, err = self._call_with_transport_retry(
            [
                {"role": "system", "content": system_prompt},
            ],
            temperature=0.3,
            max_tokens=_MAX_COMPLETION_TOKENS,
            budget=budget,
        )
        serving_config = self._config
        serving_client = self._client
        serving_budget = budget
        if response is None and self._fallback_config is not None:
            self._last_primary_failure = err or "primary_failed"
            fb_budget = [_MAX_TRANSPORT_ATTEMPTS]
            response, fb_err = self._fallback_transport(
                [
                    {"role": "system", "content": system_prompt},
                ],
                temperature=0.3,
                max_tokens=_MAX_COMPLETION_TOKENS,
                budget=fb_budget,
            )
            if response is None:
                return None, f"{err} | fallback: {fb_err}"
            err = None
            serving_config = self._fallback_config
            serving_client = self._fallback_client
            serving_budget = fb_budget
            self._last_fallback_used = True
            self._last_serving_provider_type = self._fallback_config.provider_type
        elif response is None:
            self._last_primary_failure = err or "primary_failed"
            return None, err

        # Content-level failure is a LANE failure. A 200 carrying no usable
        # content must reach the fallback lane exactly as a transport error
        # does - on 2026-09-30 this was the first symptom of the outage
        # (33 heartbeats of empty_response) and it returned early here,
        # leaving the degradation path unused while the world went mute.
        content_err = _content_failure(response)
        if (content_err is not None and self._fallback_config is not None
                and not self._last_fallback_used):
            self._last_primary_failure = content_err
            fb_budget = [_MAX_TRANSPORT_ATTEMPTS]
            fb_response, fb_err = self._fallback_transport(
                [
                    {"role": "system", "content": system_prompt},
                ],
                temperature=0.3,
                max_tokens=_MAX_COMPLETION_TOKENS,
                budget=fb_budget,
            )
            fb_content_err = (_content_failure(fb_response)
                              if fb_response is not None else None)
            if fb_response is not None and fb_content_err is None:
                response = fb_response
                err = None
                serving_config = self._fallback_config
                serving_client = self._fallback_client
                serving_budget = fb_budget
                self._last_fallback_used = True
                self._last_serving_provider_type = \
                    self._fallback_config.provider_type
                content_err = None
            elif fb_response is None:
                return None, f"{content_err} | fallback: {fb_err}"
            else:
                # Both lanes answered with nothing usable. Say so plainly
                # rather than attributing the failure to one lane.
                return None, (f"{content_err} | fallback: {fb_content_err}")
        if content_err is not None:
            return None, content_err

        choices = response.choices
        msg = choices[0].message if choices else None
        raw_text = (getattr(msg, "content", None) or getattr(msg, "reasoning", None)) if msg else None

        raw_json = _extract_json(raw_text)
        if raw_json is None:
            # Phase 10SJ: a served response carrying text but NO JSON used to get
            # no repair at all -- the single bounded re-ask below only ran when
            # JSON was EXTRACTED and then failed validation. Measured 2026-11-16
            # over east's 4,727 model errors: this class
            # ("no_valid_json_in_response") was 39.5% of them (1,866), the
            # largest single failure, and each one costs a whole heartbeat --
            # 82% of east's `no_action` heartbeats coincide with a model error,
            # so "the agent chose to do nothing" had been the wrong reading of
            # the world's largest idle block. To the model, malformed JSON and
            # no JSON are the same request ("answer again, as strict JSON"), so
            # both now get the same single bounded round.
            complaint = "the response contained no JSON object"
        else:
            validated = validate_model_output(raw_json, context.agent_id)
            if validated.is_valid:
                return raw_json, None
            complaint = "; ".join(validated.validation_errors)

        # --- One bounded repair attempt (JSON re-ask) ---
        repair_prompt = (
            f"Your previous response was not usable: {complaint}\n"
            "Return ONLY a single valid JSON object with exactly the required "
            "fields and no other keys. Do not include any text outside the JSON."
        )
        response2, err2 = self._call_with_transport_retry(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "assistant", "content": raw_text},
                {"role": "user", "content": repair_prompt},
            ],
            temperature=0.2,
            max_tokens=_MAX_COMPLETION_TOKENS,
            budget=serving_budget,
            client=serving_client,
            model=serving_config.model,
            config=serving_config,
        )
        if response2 is None:
            return None, err2

        choices2 = response2.choices if response2 else None
        msg2 = choices2[0].message if choices2 else None
        raw_text2 = (getattr(msg2, "content", None) or getattr(msg2, "reasoning", None)) if msg2 else None
        finish_reason2 = (
            getattr(choices2[0], "finish_reason", None)
            if choices2
            else None
        )
        if not raw_text2 or not raw_text2.strip():
            if finish_reason2 == "length":
                return None, "repair_max_tokens_truncated_response"
            return None, "repair_empty_response"

        raw_json2 = _extract_json(raw_text2)
        if raw_json2 is None:
            # Phase 10SP: attach the evidence. If NEITHER attempt produced JSON
            # the historical string stays the PREFIX, so classification is
            # unchanged, and the head of the last unusable response follows
            # after a delimiter -- the world must not throw away the only thing
            # that can diagnose its largest failure class.
            if raw_json is None:
                return None, ("no_valid_json_in_response"
                              + _failure_evidence(raw_text2 or raw_text))
            return None, "repair_no_valid_json" + _failure_evidence(raw_text2)

        validated2 = validate_model_output(raw_json2, context.agent_id)
        if validated2.is_valid:
            return raw_json2, None

        # No evidence here on purpose: this JSON PARSED, so the validation
        # errors already name the offending fields, and the 500-char cap in
        # sanitize_provider_error is better spent on them.
        return None, f"repair_failed: {'; '.join(validated2.validation_errors)}"

    def propose_goal(self, context: AgentContext) -> dict | None:
        return None

    def evaluate_questions(self, context: AgentContext) -> list[dict]:
        return []

    def reflect_on_outcome(
        self, context: AgentContext, previous_action: dict | None, outcome: dict
    ) -> str:
        if previous_action is None:
            return f"Outcome: {outcome.get('status', 'unknown')}"
        action_type = previous_action.get("action_type", "unknown")
        status = outcome.get("status", "unknown")
        detail = outcome.get("detail")
        reason = outcome.get("reason")
        if detail:
            return f"Previous action {action_type} ({status}): {detail}"
        elif reason:
            return f"Previous action {action_type} ({status}): {reason}"
        return f"Previous action {action_type}: {status}"


def _extract_json(text: str) -> dict | None:
    if not text or not isinstance(text, str):
        return None
    # 1. Strip reasoning model <think>...</think> blocks if present
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    target_texts = [cleaned] if cleaned else [text.strip()]

    for candidate in target_texts:
        # 2. Check for markdown fenced code blocks: ```json ... ``` or ``` ... ```
        for block in re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", candidate, flags=re.IGNORECASE):
            b = block.strip()
            s = b.find("{")
            e = b.rfind("}")
            if s != -1 and e > s:
                try:
                    res = json.loads(b[s : e + 1])
                    if isinstance(res, dict):
                        return res
                except Exception:
                    pass

        # 3. Try standard outermost braces on candidate
        s = candidate.find("{")
        e = candidate.rfind("}")
        if s != -1 and e > s:
            try:
                res = json.loads(candidate[s : e + 1])
                if isinstance(res, dict):
                    return res
            except Exception:
                pass

        # 4. Scan forward for any valid JSON object using JSONDecoder
        decoder = json.JSONDecoder()
        for i in range(len(candidate)):
            if candidate[i] == "{":
                try:
                    obj, _ = decoder.raw_decode(candidate[i:])
                    if isinstance(obj, dict):
                        return obj
                except Exception:
                    continue

    return None

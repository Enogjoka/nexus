"""
RING 2's output cage — the head of desk speaks in doctrine, never in orders.

INVARIANT 2 says the AI never emits raw prices or raw orders. This module is
how that is enforced for the strategic layer: Fable is handed state and may
return exactly one shape — a Doctrine of enums and bounded floats. A bias, a
conviction, a risk multiplier, which pods may run, and how long the posture is
good for. No entry, no stop, no size, no symbol. There is no field it could
put a price in even if it tried.

SILENCE DEGRADES TO FLAT. Every failure path in this file — API down, budget
exhausted, malformed JSON, out-of-range number, unknown pod, expired doctrine
— returns FLAT_FALLBACK: flat bias, zero conviction, zero risk multiplier, no
pods, no swing signals. A system that hears nothing from its strategist must
stand still, not improvise. There is deliberately no path here that turns a
failure into permission.

STRICTNESS IS THE CAGE, AND IT IS VALIDATED IN JSON MODE.
Doctrine is frozen, extra="forbid" and strict. Validation runs through
model_validate_json rather than model_validate(dict) — a deliberate choice,
not an accident. In pydantic's strict JSON mode a list still becomes a set and
an ISO string still becomes a datetime, because JSON has no set or datetime
type to be strict about; but "5" is still not an int, 1.5 is still out of range
for a 0..1 multiplier, and an unknown key is still fatal. Strict dict-mode
would reject ["S1_FIXFADE"] for set[PodEnum] and make the contract literally
unsatisfiable from a language model. See parse_doctrine.

RISK MULTIPLIER ONLY EVER REDUCES. It is bounded [0.0, 1.0] and multiplies a
size computed elsewhere. 1.0 is the ceiling, not a target, and there is no
value it can take that increases exposure beyond what the sizer already
allowed.

WHAT THIS MODULE DOES NOT DO
Nothing consumes a doctrine yet. Pods arrive in Task 18 and the wiring in
Task 16/18. This file imports nothing from ai.analysis or risk/ — the client
seam, the fence-stripper and the prompt rendering are its own copies, so the
two rings can drift apart without breaking each other.
"""
import argparse
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Set, Tuple

from pydantic import BaseModel, Field, model_validator

# CLI-only: `python3 -m ai.doctrine --once` is a standalone entry point, so
# .env must be loaded HERE, before `import config` below reads the environment.
# config.py reads env vars at module-import time, so loading it in main() would
# be far too late. A library import of this module (or the agent loop started
# by backend.py) does not hit this branch and inherits the parent environment.
if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()

import config
from core import database
from core.state import STATE

logger = logging.getLogger(__name__)

# Source values for the doctrines table. FABLE means the model answered and
# its answer survived validation; everything else is a substituted FLAT.
SOURCE_FABLE = "FABLE"
SOURCE_PARSE_FALLBACK = "PARSE_FALLBACK"
SOURCE_EXPIRY_FALLBACK = "EXPIRY_FALLBACK"
# Task FIX3 (plan F-37): no answer is not a parse failure. PARSE_FALLBACK now
# means only "a reply arrived and could not be used".
SOURCE_API_UNAVAILABLE = "API_UNAVAILABLE"  # no reply: credit, auth, rate, network, or our own cost cap
SOURCE_TRUNCATED = "TRUNCATED"              # the reply stopped at max_tokens

ACTIVE_SESSIONS = ("LONDON", "OVERLAP", "NY")

# Built from config so the pod roster has exactly one definition. Task 18 adds
# the pods themselves; this is only the vocabulary the doctrine may use.
PodEnum = Enum("PodEnum", {name: name for name in config.POD_NAMES}, type=str)

# State-vector dims deliberately WITHHELD from the doctrine prompt. The head of
# desk reasons about posture, not levels: price, session_high and session_low
# are the raw price field and it has no business quoting them back. Excluding
# them here is what makes "the doctrine prompt contains no prices" testable.
_PRICE_DIMS = ("price", "session_high", "session_low")


class Doctrine(BaseModel):
    """
    The only shape Ring 2 may emit. Frozen so a consumer cannot widen a posture
    it was handed and claim the strategist said so.
    """

    model_config = {"frozen": True, "extra": "forbid", "strict": True}

    ts: datetime
    regime: Optional[str] = None
    bias: Literal["LONG_ONLY", "SHORT_ONLY", "BOTH", "FLAT"]
    conviction: int = Field(ge=0, le=10)
    risk_multiplier: float = Field(ge=0.0, le=1.0)
    enabled_pods: Set[PodEnum] = Field(default_factory=set)
    swing_signals_allowed: bool
    no_trade_reason: Optional[str] = None
    review_horizon_min: int = Field(ge=15, le=120)

    @model_validator(mode="after")
    def _flat_means_flat(self):
        """
        A FLAT doctrine that leaves things switched on is malformed, not
        merely odd — it is the exact shape a confused model produces when it
        says "stand down" while forgetting to disarm anything. Rejecting it
        here routes it to FLAT_FALLBACK, which really is disarmed.
        """
        if self.bias != "FLAT":
            return self
        if not self.no_trade_reason:
            raise ValueError("bias=FLAT requires no_trade_reason")
        if self.enabled_pods:
            raise ValueError(f"bias=FLAT must enable no pods, got {sorted(self.enabled_pods)}")
        if self.swing_signals_allowed:
            raise ValueError("bias=FLAT must not allow swing signals")
        return self

    def expires_at(self) -> datetime:
        return self.ts + timedelta(minutes=self.review_horizon_min)


def FLAT_FALLBACK(reason: str, source: str, now_utc: Optional[datetime] = None) -> Doctrine:
    """
    The safe default, and the return value of EVERY failure path in this file.

    Named in caps because it is a constant posture rather than a computation:
    flat, zero conviction, zero risk, nothing enabled, reviewed again in 15
    minutes. `source` is not a Doctrine field (a doctrine describes a posture,
    not its own provenance) — it is carried here so the log line and the
    persisted row agree on who produced this.
    """
    logger.warning("doctrine: FLAT fallback [%s] %s", source, reason)
    return Doctrine(
        ts=now_utc or datetime.now(timezone.utc),
        regime=None,
        bias="FLAT",
        conviction=0,
        risk_multiplier=0.0,
        enabled_pods=set(),
        swing_signals_allowed=False,
        no_trade_reason=reason,
        review_horizon_min=15,
    )


# ==========================================================================
# parsing
# ==========================================================================


def _defence(text: str) -> str:
    """
    Strip a single leading ```/```json fence and its matching trailing fence.

    This is the ONLY repair performed on a model response. No brace balancing,
    no quote fixing, no "take the first JSON-looking substring" — the price
    resolver's precedent. A response that needs repairing is a response we do
    not understand, and guessing at it is how a bad posture gets adopted.
    """
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    body = stripped.split("\n")[1:]
    if body and body[-1].strip().startswith("```"):
        body = body[:-1]
    return "\n".join(body).strip()


def parse_doctrine(raw: str, now_utc: datetime) -> Doctrine:
    """
    Turn a model response into a Doctrine, or into FLAT. Never raises.

    The timestamp is injected, never read from the response: the AI does not
    get to set its own clock, because a model that back-dates its ts would
    hand itself an already-expired posture or an eternal one.
    """
    if not isinstance(raw, str) or not raw.strip():
        return FLAT_FALLBACK("empty model response", SOURCE_PARSE_FALLBACK, now_utc)

    defenced = _defence(raw)
    try:
        data = json.loads(defenced)
    except (ValueError, TypeError) as exc:
        return FLAT_FALLBACK(f"response is not JSON: {exc}", SOURCE_PARSE_FALLBACK, now_utc)

    if not isinstance(data, dict):
        return FLAT_FALLBACK(
            f"response JSON is {type(data).__name__}, expected object",
            SOURCE_PARSE_FALLBACK,
            now_utc,
        )

    # Injected, and injected LAST so a model-supplied "ts" cannot survive.
    data["ts"] = now_utc.isoformat()

    try:
        # JSON mode on purpose — see the module docstring. Strictness is
        # retained; only JSON's own representational limits are accommodated.
        return Doctrine.model_validate_json(json.dumps(data))
    except Exception as exc:
        return FLAT_FALLBACK(
            f"doctrine failed validation: {exc}", SOURCE_PARSE_FALLBACK, now_utc
        )


# ==========================================================================
# prompt
# ==========================================================================


def _render_dims(state: Dict[str, Any]) -> List[str]:
    """Every known dim except the raw price fields, as 'name: value' lines."""
    lines = []
    for key in sorted(state or {}):
        if key in _PRICE_DIMS:
            continue
        value = state[key]
        if value is None or isinstance(value, (dict, list, set, tuple)):
            continue
        lines.append(f"  {key}: {value}")
    return lines


def _render_pod_stats(pod_stats: Optional[Dict[str, Any]]) -> str:
    if not pod_stats:
        return "no pod history"
    lines = []
    for pod in config.DOCTRINE_POD_MENU:  # Task FIX3: only the pods on offer
        stats = pod_stats.get(pod)
        lines.append(f"  {pod}: {stats}" if stats else f"  {pod}: no history")
    return "\n".join(lines)


# Task 23: the pod-stats provider hook.
#
# fusion/learning_loop.py computes per-pod performance, but ai/ must not import
# fusion/ to fetch it — the doctrine has to keep working with the learning loop
# absent or broken. So the dependency is inverted: backend.py installs a
# provider at boot, and this module only ever calls whatever it was handed.
#
# Nothing here fails loudly. A missing or raising provider yields None, which
# build_doctrine_prompt already renders as "no pod history" — the exact
# behaviour that shipped in Task 15.
_POD_STATS_PROVIDER = None


def set_pod_stats_provider(provider) -> None:
    """Install the callable that supplies per-pod stats. None clears it."""
    global _POD_STATS_PROVIDER
    _POD_STATS_PROVIDER = provider
    logger.info("doctrine: pod stats provider %s", "installed" if provider else "cleared")


def current_pod_stats() -> Optional[Dict[str, Any]]:
    """
    Ask the provider, guarded. Returns None when there is no provider or it
    fails — a broken learning loop must never stop the desk from having a view.
    """
    provider = _POD_STATS_PROVIDER
    if provider is None:
        return None
    try:
        return provider()
    except Exception:
        logger.warning("doctrine: pod stats provider raised; prompting without history",
                       exc_info=True)
        return None


# Task FIX3: what the news number means, printed under the STATE block when the
# value is shown (sensors/news.py; Task FIX2 replaced the saturated news_heat).
NEWS_HEAT_Z_MEANING = "news_heat_z: 0 = normal news flow, +2 = unusually busy, -2 = unusually quiet"

# Task FIX3: one plain sentence at PAPER. It informs; the model still decides.
PAPER_CONTEXT = (
    "Stage PAPER: pods trade simulated money with no capital at risk, the risk kernel "
    "still enforces every limit, and enabling the offered pods at PAPER is how the desk "
    "builds the track record it needs; whether to enable them is still your call."
)


def _news_meaning(state: Dict[str, Any]) -> List[str]:
    """The news_heat_z line, only when _render_dims shows a news_heat_z value."""
    value = state.get("news_heat_z") if isinstance(state, dict) else None
    shown = value is not None and not isinstance(value, (dict, list, set, tuple))
    return [NEWS_HEAT_Z_MEANING] if shown else []


def _paper_context() -> List[str]:
    """
    The PAPER sentence, when the stage is PAPER. Read from config.get_stage()
    (the environment's stage): this module imports nothing from risk/, and an
    environment stage of PAPER is always an effective stage of PAPER, because
    a demotion only moves down and is floored at PAPER. The one case it misses,
    SHADOW demoted to PAPER, omits the sentence: it can never appear where real
    capital is at stake.
    """
    try:
        paper = config.get_stage() is config.Stage.PAPER
    except Exception:
        paper = False
    return ["", "## STAGE", "  " + PAPER_CONTEXT] if paper else []


def build_doctrine_prompt(state: Dict[str, Any], pod_stats: Optional[Dict[str, Any]] = None) -> str:
    """
    The head-of-desk brief. Deliberately contains no price levels and no order
    vocabulary — there is nothing here to anchor a model toward emitting one.
    """
    dims = _render_dims(state) or ["  (no sensor data available)"]
    regime = state.get("macro_regime") if isinstance(state, dict) else None

    return "\n".join(
        [
            "You are the head of desk for a gold (XAUUSD) trading system.",
            "You do NOT place trades. You set POSTURE for the next period, and",
            "the execution rings decide whether anything is worth doing under it.",
            "",
            "## MACRO REGIME",
            f"  {regime if regime else 'unknown'}",
            "",
            "## STATE",
            *dims,
            *_news_meaning(state),
            "",
            "## POD PERFORMANCE",
            _render_pod_stats(pod_stats),
            "",
            "## AVAILABLE PODS",
            "  " + ", ".join(config.DOCTRINE_POD_MENU),
            *_paper_context(),
            "",
            "## OUTPUT CONTRACT",
            "Reply with ONLY a single JSON object. No prose, no markdown fences.",
            "EXACTLY these keys, nothing more:",
            '  regime: string or null (your read of the macro regime)',
            '  bias: one of "LONG_ONLY", "SHORT_ONLY", "BOTH", "FLAT"',
            "  conviction: integer 0-10",
            "  risk_multiplier: number 0.0-1.0",
            "  enabled_pods: array drawn ONLY from the pod names above (may be empty)",
            "  swing_signals_allowed: boolean",
            "  no_trade_reason: string or null (REQUIRED when bias is FLAT)",
            f"  review_horizon_min: integer 15-120, at least {config.DOCTRINE_MIN_REVIEW_MINUTES}: "
            f"the posture is reviewed at most once every {config.DOCTRINE_MIN_REVIEW_MINUTES} minutes, "
            "so a shorter horizon only leaves the desk FLAT until then",
            "",
            "risk_multiplier can only REDUCE risk. It scales a size that has",
            "already been calculated and approved elsewhere. 1.0 is the ceiling,",
            "not a target; choose below 1.0 whenever conditions are less than ideal.",
            "",
            "If bias is FLAT you MUST supply no_trade_reason, enable no pods,",
            "and set swing_signals_allowed to false.",
            "",
            "Do not include a timestamp; one is assigned for you.",
            "Anything else is discarded and treated as a refusal to answer,",
            "which is read as FLAT.",
            "",
            "## EXAMPLE (an active posture)",
            json.dumps(
                {
                    "regime": "YIELDS_FALLING",
                    "bias": "LONG_ONLY",
                    "conviction": 7,
                    "risk_multiplier": 0.6,
                    "enabled_pods": [config.DOCTRINE_POD_MENU[0]],
                    "swing_signals_allowed": True,
                    "no_trade_reason": None,
                    "review_horizon_min": 30,
                }
            ),
            "",
            "## EXAMPLE (standing down)",
            json.dumps(
                {
                    "regime": "STRESS",
                    "bias": "FLAT",
                    "conviction": 0,
                    "risk_multiplier": 0.0,
                    "enabled_pods": [],
                    "swing_signals_allowed": False,
                    "no_trade_reason": "macro stress with no clear direction",
                    "review_horizon_min": config.DOCTRINE_MIN_REVIEW_MINUTES,
                }
            ),
        ]
    )


# ==========================================================================
# the model call (own seam — nothing imported from ai.analysis)
# ==========================================================================


def _get_client():
    """
    Construct the Anthropic client. Imported lazily so this module loads with
    no SDK and no key present, and so tests monkeypatch this one seam instead
    of the network. The key comes from the environment only.
    """
    import anthropic  # lazy: keeps import-time clean and test-friendly

    return anthropic.Anthropic(
        api_key=config.ANTHROPIC_API_KEY,
        timeout=config.DOCTRINE_TIMEOUT_SECONDS,
    )


def _model_prices(model: str) -> Tuple[float, float]:
    """
    Task FIX3: (input, output) USD per million tokens at the list price of
    `model`, from config.MODEL_PRICES_USD_PER_MTOK. A model missing from the
    table is costed at the highest rates listed: an unknown price brings the
    caps closer, never further away. (This module's own copy: it imports
    nothing from ai.analysis.)
    """
    table = config.MODEL_PRICES_USD_PER_MTOK
    price = table.get(model)
    if price is not None:
        return float(price["input"]), float(price["output"])
    logger.warning("doctrine: no price for model %r; costing at the highest listed rates", model)
    return (
        max(float(p["input"]) for p in table.values()),
        max(float(p["output"]) for p in table.values()),
    )


def _estimate_cost(input_tokens: int, output_tokens: int, model: str) -> float:
    price_in, price_out = _model_prices(model)
    return input_tokens / 1_000_000 * price_in + output_tokens / 1_000_000 * price_out


def _utcnow() -> datetime:
    """The agent's one clock seam (tests drive a simulated week through it)."""
    return datetime.now(timezone.utc)


# Task FIX3: what this module's model calls (doctrine + triage) cost on the
# current UTC day, for config.DOCTRINE_DAILY_BUDGET_USD. In-process: a restart
# starts the day at $0 again (plan A4's durable ledger closes that gap).
_spend_lock = threading.Lock()
_spend_day = None
_spend_usd = 0.0


def _record_spend(cost: float, at: datetime) -> None:
    global _spend_day, _spend_usd
    with _spend_lock:
        if _spend_day != at.date():
            _spend_day, _spend_usd = at.date(), 0.0
        _spend_usd += cost


def spend_today(now_utc: datetime) -> float:
    """USD this module's calls cost on now_utc's UTC day."""
    with _spend_lock:
        return _spend_usd if _spend_day == now_utc.date() else 0.0


class _Reply(NamedTuple):
    """
    One model call's outcome (Task FIX3). `failure` is None for a complete
    reply; otherwise it is the doctrines.source label the call earned
    (API_UNAVAILABLE or TRUNCATED) and `reason` says why in plain words.
    """
    text: Optional[str]
    failure: Optional[str] = None
    reason: Optional[str] = None


def _api_failure_kind(exc: BaseException) -> str:
    """credit / auth / rate / network / other: the classes ai/analysis.py alerts on, plus network."""
    if "credit balance" in str(exc).lower():
        return "credit"
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate"
    name = type(exc).__name__.lower()
    if isinstance(exc, (TimeoutError, ConnectionError)) or "timeout" in name or "connection" in name:
        return "network"
    return "other"


def _response_text(resp) -> Optional[str]:
    content = getattr(resp, "content", None)
    if not content:
        return None
    parts = []
    for block in content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts) if parts else None


def _call_model(
    prompt: str, model: str, max_tokens: int, label: str, effort: Optional[str] = None
) -> _Reply:
    """
    One guarded call; never raises (INVARIANT 6). Budget is checked BEFORE the
    call and accumulated after it, at the list price of `model` (Task FIX3).

    Task FIX3: the reply says why there is no usable text, so the caller can
    record the honest label (plan F-37): API_UNAVAILABLE when no reply came
    (credit, auth, rate, network, or our own daily cost cap) and TRUNCATED when
    the reply stopped at max_tokens. stop_reason is logged on every call;
    `effort` becomes output_config.effort.
    """
    if STATE.budget_spent_today > config.MAX_DAILY_COST:
        logger.error(
            "%s: daily budget cap reached (spent=$%.4f > cap=$%.4f); not calling",
            label, STATE.budget_spent_today, config.MAX_DAILY_COST,
        )
        return _Reply(None, SOURCE_API_UNAVAILABLE, "daily cost cap reached; model not called")

    request: Dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if effort:
        request["output_config"] = {"effort": effort}
    try:
        client = _get_client()
        resp = client.messages.create(**request)
    except Exception as exc:
        kind = _api_failure_kind(exc)
        logger.error("%s: API call failed [%s] (%s)", label, kind, exc, exc_info=True)
        return _Reply(None, SOURCE_API_UNAVAILABLE, f"model call failed ({kind})")

    usage = getattr(resp, "usage", None)
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    cost = _estimate_cost(input_tokens, output_tokens, model)
    STATE.budget_spent_today += cost
    _record_spend(cost, _utcnow())
    stop_reason = getattr(resp, "stop_reason", None)
    logger.info(
        "%s: usage in=%d out=%d est_cost=$%.4f budget_spent=$%.4f model=%s stop_reason=%s",
        label, input_tokens, output_tokens, cost, STATE.budget_spent_today, model, stop_reason,
    )
    text = _response_text(resp)
    if stop_reason == "max_tokens":
        logger.error("%s: reply cut off at max_tokens=%d; it counts as no answer", label, max_tokens)
        return _Reply(text, SOURCE_TRUNCATED, f"model reply truncated at max_tokens={max_tokens}")
    return _Reply(text)


# ==========================================================================
# persistence
# ==========================================================================


def _link_state_vector(conn, ts: datetime) -> Optional[int]:
    """Newest state vector at or before `ts`, within the RAG link window."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM state_vectors "
                "WHERE ts <= %s AND ts >= %s - (%s * INTERVAL '1 minute') "
                "ORDER BY ts DESC LIMIT 1",
                (ts, ts, config.RAG_LINK_WINDOW_MINUTES),
            )
            row = cur.fetchone()
        return int(row[0]) if row else None
    except Exception:
        logger.warning("doctrine: state vector link failed; storing unlinked", exc_info=True)
        return None


def persist_doctrine(
    doctrine: Doctrine, source: str, raw_response: Optional[str] = None
) -> Optional[int]:
    """
    Append the doctrine to the audit table. Best-effort (INVARIANT 6): the
    posture is already decided in memory, so a dead database costs the record,
    never the decision. Returns the new row id, or None.
    """
    try:
        with database.get_conn() as conn:
            state_vector_id = _link_state_vector(conn, doctrine.ts)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO doctrines (ts, regime, bias, conviction, risk_multiplier, "
                    "enabled_pods, swing_signals_allowed, no_trade_reason, review_horizon_min, "
                    "state_vector_id, source, raw_response) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (
                        doctrine.ts,
                        doctrine.regime,
                        doctrine.bias,
                        doctrine.conviction,
                        doctrine.risk_multiplier,
                        sorted(pod.value for pod in doctrine.enabled_pods),
                        doctrine.swing_signals_allowed,
                        doctrine.no_trade_reason,
                        doctrine.review_horizon_min,
                        state_vector_id,
                        source,
                        raw_response,
                    ),
                )
                return int(cur.fetchone()[0])
    except Exception:
        logger.warning("doctrine: persist failed; posture stands unrecorded", exc_info=True)
        return None


# ==========================================================================
# issuing
# ==========================================================================


def issue_doctrine(
    state: Dict[str, Any],
    now_utc: datetime,
    pod_stats: Optional[Dict[str, Any]] = None,
) -> Doctrine:
    """
    Ask the head of desk for a posture, cage the answer, record it, return it.
    A failed call is not an error condition to propagate — it is a FLAT
    doctrine, persisted as such so the silence is visible later.
    """
    prompt = build_doctrine_prompt(state, pod_stats)
    reply = _call_model(
        prompt, config.DOCTRINE_MODEL, config.DOCTRINE_MAX_TOKENS, "doctrine",
        effort=config.DOCTRINE_EFFORT,
    )

    if reply.failure is not None:
        # Task FIX3 (plan F-37): no answer (API_UNAVAILABLE) or a cut-off one
        # (TRUNCATED, its partial text kept as evidence). FLAT either way, under
        # the label that says why.
        doctrine = FLAT_FALLBACK(reply.reason, reply.failure, now_utc)
        persist_doctrine(doctrine, reply.failure, raw_response=reply.text)
        return doctrine

    raw = reply.text  # None when a reply arrived with no text: parsed below as FLAT
    doctrine = parse_doctrine(raw, now_utc)
    # A FLAT doctrine carrying a no_trade_reason the model never wrote is a
    # fallback; anything else validated as issued.
    source = SOURCE_FABLE if doctrine.bias != "FLAT" else _classify_flat(raw, doctrine)
    persist_doctrine(doctrine, source, raw_response=raw)
    logger.info(
        "doctrine: issued bias=%s conviction=%s risk_mult=%s pods=%s swing=%s source=%s",
        doctrine.bias, doctrine.conviction, doctrine.risk_multiplier,
        sorted(p.value for p in doctrine.enabled_pods), doctrine.swing_signals_allowed, source,
    )
    return doctrine


def _classify_flat(raw: str, doctrine: Doctrine) -> str:
    """
    Distinguish "Fable deliberately stood the desk down" from "we could not
    understand Fable". Both are FLAT; only one is the model's own judgement,
    and conflating them would hide a broken prompt behind a calm-looking row.

    The test is the WHOLE contract, not the bias field alone: the raw response
    must validate as a Doctrine in its own right AND come out FLAT. A response
    claiming bias=FLAT while enabling pods, allowing swing signals, omitting
    no_trade_reason or carrying an extra key did not stand us down — we
    rejected it and substituted our own posture. Crediting that to FABLE would
    record a model failure as a model decision, which is exactly the blindness
    this column exists to prevent.

    The re-parse is deterministic: the adopted doctrine's ts is the same value
    parse_doctrine injected, so this reproduces that parse rather than a new
    one, and cannot disagree with it.
    """
    try:
        data = json.loads(_defence(raw))
        if not isinstance(data, dict):
            return SOURCE_PARSE_FALLBACK
        data["ts"] = doctrine.ts.isoformat()
        revalidated = Doctrine.model_validate_json(json.dumps(data))
    except Exception:
        # Did not validate -> the FLAT we adopted is ours, not Fable's.
        return SOURCE_PARSE_FALLBACK

    return SOURCE_FABLE if revalidated.bias == "FLAT" else SOURCE_PARSE_FALLBACK


# ==========================================================================
# holder + expiry watchdog
# ==========================================================================


class DoctrineHolder:
    """
    Holds the current posture and enforces its expiry.

    A doctrine is only valid for review_horizon_min. Past that the held posture
    is not "probably still fine" — it is unreviewed, and an unreviewed posture
    is indistinguishable from no posture. current() degrades to FLAT rather
    than serving a stale opinion.
    """

    def __init__(self, persist: bool = True) -> None:
        self._lock = threading.Lock()
        self._current: Optional[Doctrine] = None
        self._announced = False  # log + persist the fallback once, not per call
        self._persist = persist

    def set(self, doctrine: Doctrine) -> None:
        with self._lock:
            self._current = doctrine
            self._announced = False

    def get_held(self) -> Optional[Doctrine]:
        with self._lock:
            return self._current

    def current(self, now_utc: datetime) -> Doctrine:
        with self._lock:
            held = self._current
            if held is not None and now_utc <= held.expires_at():
                return held

            reason = (
                "no doctrine has been issued"
                if held is None
                else f"doctrine expired at {held.expires_at().isoformat()}"
            )
            first_time = not self._announced
            self._announced = True

        # Outside the lock: persisting must never hold up another thread.
        if first_time:
            logger.error("doctrine: DOCTRINE_EXPIRED — %s; degrading to FLAT", reason)
            fallback = FLAT_FALLBACK(reason, SOURCE_EXPIRY_FALLBACK, now_utc)
            if self._persist:
                persist_doctrine(fallback, SOURCE_EXPIRY_FALLBACK)
            return fallback
        return FLAT_FALLBACK(reason, SOURCE_EXPIRY_FALLBACK, now_utc)


HOLDER = DoctrineHolder()


# ==========================================================================
# triage
# ==========================================================================


def build_triage_prompt(state_delta: Dict[str, Any]) -> str:
    lines = [f"  {k}: {v}" for k, v in sorted((state_delta or {}).items()) if k not in _PRICE_DIMS]
    return "\n".join(
        [
            "A gold trading system holds a strategic posture that is expensive to revisit.",
            "Below is what has CHANGED in its market state since the posture was set.",
            "",
            "## DELTA",
            *(lines or ["  (nothing changed)"]),
            "",
            "Score 0.0-1.0 how strongly this warrants waking the head of desk to",
            "reconsider the posture. 0.0 = noise, 1.0 = the picture has materially changed.",
            "Reply with ONLY a number between 0 and 1.",
        ]
    )


def triage(state_delta: Dict[str, Any], now_utc: datetime) -> float:
    """
    Cheap gate in front of an expensive model. Returns 0.0-1.0.

    Fails toward 1.0 — waking the head of desk. A triage that cannot be read is
    an unknown, and the safe response to an unknown here is to escalate, not to
    stay quiet: the cost of a needless Fable call is cents, the cost of missing
    a regime break is the account.
    """
    reply = _call_model(
        build_triage_prompt(state_delta), config.TRIAGE_MODEL, config.TRIAGE_MAX_TOKENS, "triage"
    )
    raw = reply.text if reply.failure is None else None
    if raw is None:
        logger.warning("triage: call failed (%s); escalating (score=1.0)", reply.reason or "no text in the reply")
        return 1.0

    try:
        score = float(_defence(raw).strip().split()[0].rstrip(","))
    except (ValueError, IndexError, AttributeError):
        logger.warning("triage: unparseable score %r; escalating (score=1.0)", raw[:120])
        return 1.0

    if score != score or not (0.0 <= score <= 1.0):
        logger.warning("triage: score %r out of range; escalating (score=1.0)", score)
        return 1.0
    return score


# ==========================================================================
# agent
# ==========================================================================


def cadence_minutes(state: Dict[str, Any]) -> int:
    """Active sessions justify a 15-minute posture review; quiet ones do not."""
    session = (state or {}).get("session_label")
    return (
        config.DOCTRINE_CADENCE_ACTIVE_MIN
        if isinstance(session, str) and session.upper() in ACTIVE_SESSIONS
        else config.DOCTRINE_CADENCE_QUIET_MIN
    )


def state_delta(current: Dict[str, Any], previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Dims whose value changed since the last issued doctrine."""
    if not previous:
        return dict(current or {})
    return {
        key: value
        for key, value in (current or {}).items()
        if previous.get(key) != value
    }


# --------------------------------------------------------------------------
# Task FIX3: the review schedule. Pure functions of the clock and the held
# doctrine, so a simulated week can be checked without waiting one out.
# --------------------------------------------------------------------------

REVIEW = "REVIEW"  # a full review: the expensive model call
TRIAGE = "TRIAGE"  # a valid doctrine stands: ask the cheap model whether anything changed
WAIT = "WAIT"      # no model call this wake


def _week_minute(weekday: int, hour: int, minute: int) -> int:
    return weekday * 1440 + hour * 60 + minute


def market_closed(now_utc: datetime) -> bool:
    """True inside gold's weekend: config.GOLD_WEEKEND_CLOSE_UTC (Friday 21:00)
    up to config.GOLD_WEEKEND_OPEN_UTC (Sunday 22:00), UTC."""
    at = _week_minute(now_utc.weekday(), now_utc.hour, now_utc.minute)
    close = _week_minute(*config.GOLD_WEEKEND_CLOSE_UTC)
    reopen = _week_minute(*config.GOLD_WEEKEND_OPEN_UTC)
    if close <= reopen:
        return close <= at < reopen
    return at >= close or at < reopen  # a window that wraps the week boundary


def next_market_open(now_utc: datetime) -> datetime:
    """The next end of the weekend window, strictly after now_utc."""
    monday = (now_utc - timedelta(days=now_utc.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    reopen = monday + timedelta(minutes=_week_minute(*config.GOLD_WEEKEND_OPEN_UTC))
    return reopen if reopen > now_utc else reopen + timedelta(days=7)


def _review_due(now_utc: datetime, held: Optional[Doctrine], pending: Optional[str]) -> Optional[str]:
    """Why a full review is due now, or None while a valid doctrine stands quietly."""
    if pending:
        return pending
    if held is None:
        return "no doctrine yet"
    expires = held.expires_at()
    if now_utc > expires:
        return f"doctrine expired at {expires:%H:%M}"
    if now_utc >= expires - timedelta(minutes=config.DOCTRINE_EXPIRY_MARGIN_MINUTES):
        return f"doctrine expires at {expires:%H:%M}"
    return None


def plan_wake(
    now_utc: datetime,
    held: Optional[Doctrine],
    last_review_at: Optional[datetime],
    pending: Optional[str] = None,
) -> Tuple[str, str]:
    """
    What one wake may do before any call: (REVIEW | TRIAGE | WAIT, reason).

      WAIT    the market is closed, the day's doctrine budget is spent, or a
              review is due but config.DOCTRINE_MIN_REVIEW_MINUTES have not
              passed since the last one (the floor: a FLAT gap is acceptable,
              a cost spike is not)
      REVIEW  a review is due (no valid doctrine, the doctrine is in its last
              config.DOCTRINE_EXPIRY_MARGIN_MINUTES, or a triage escalation the
              floor deferred) and the floor allows it
      TRIAGE  a valid doctrine stands: the cheap model decides whether the
              state changed enough to review it early
    """
    if market_closed(now_utc):
        return WAIT, f"market closed until {next_market_open(now_utc):%a %H:%M} UTC"
    spent = spend_today(now_utc)
    if spent >= config.DOCTRINE_DAILY_BUDGET_USD:
        return WAIT, f"daily doctrine budget spent (${spent:.2f} of ${config.DOCTRINE_DAILY_BUDGET_USD:.2f})"
    due = _review_due(now_utc, held, pending)
    if due is None:
        return TRIAGE, "valid doctrine; triage first"
    floor_at = None if last_review_at is None else (
        last_review_at + timedelta(minutes=config.DOCTRINE_MIN_REVIEW_MINUTES)
    )
    if floor_at is not None and now_utc < floor_at:
        return WAIT, f"{due}; the review floor holds until {floor_at:%H:%M}"
    return REVIEW, due


def next_wake(
    now_utc: datetime,
    held: Optional[Doctrine],
    last_review_at: Optional[datetime],
    cadence_min: int,
    pending: Optional[str] = None,
) -> datetime:
    """
    When to wake next: at most `cadence_min` away and never past the doctrine's
    expiry minus the margin. When a review is due but the floor holds, exactly
    when the floor lifts. While the market is closed or the budget is spent, at
    the reopening or midnight UTC, and at least every
    config.DOCTRINE_CADENCE_QUIET_MIN.
    """
    longest = now_utc + timedelta(minutes=config.DOCTRINE_CADENCE_QUIET_MIN)
    if market_closed(now_utc):
        return min(next_market_open(now_utc), longest)
    if spend_today(now_utc) >= config.DOCTRINE_DAILY_BUDGET_USD:
        midnight = (now_utc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return min(midnight, longest)

    wake = now_utc + timedelta(minutes=cadence_min)
    if held is not None and now_utc <= held.expires_at():
        wake = min(wake, held.expires_at() - timedelta(minutes=config.DOCTRINE_EXPIRY_MARGIN_MINUTES))
    if _review_due(now_utc, held, pending) is not None and last_review_at is not None:
        floor_at = last_review_at + timedelta(minutes=config.DOCTRINE_MIN_REVIEW_MINUTES)
        if floor_at > now_utc:
            wake = floor_at
    return max(wake, now_utc + timedelta(seconds=1))


def _send_alert(text: str) -> None:
    """Best-effort Telegram; never raises. Imported lazily: ops imports this module lazily too."""
    try:
        from ops.telegram_bot import send_alert

        send_alert(text)
    except Exception:
        logger.warning("doctrine: Telegram alert failed", exc_info=True)


def run_doctrine_agent(*, sleep=time.sleep, read_state=None, holder=None, should_stop=None) -> None:
    """
    Wake on schedule, triage while a doctrine stands, and run a full review
    only when one is due (Task FIX3).

    WHY TRIAGE NEVER RAN BEFORE (TROUBLESHOOT_2026-11-13 #3): the old loop slept
    a full cadence after every pass, so at every wake `elapsed >= cadence` was
    already true and the pass went straight to a full review. Triage ran only
    on the one wake a day when the cadence lengthened (15 -> 60 min at the NY
    close): one triage call a day against ~65 full reviews (8 in 5-12 Nov).
    The decision now hangs on the doctrine, not on the cadence (plan_wake):
      * gold's weekend: no call; the standing doctrine expires to FLAT
      * the day's doctrine budget spent: no call until 00:00 UTC, ONE alert
      * a valid doctrine: triage; a full review only if triage escalates
      * a review is due (none, expired, or in its last 2 minutes): a full
        review, but never sooner than DOCTRINE_MIN_REVIEW_MINUTES after the
        last one
      * never sleep past the doctrine's expiry minus the margin (next_wake)

    Survival contract: any exception in a cycle is logged and swallowed, and
    the loop continues (INVARIANT 6). backend.py registers this as kind="loop"
    and calls it with no arguments; the keyword arguments let tests drive a
    simulated week (with _utcnow and _get_client replaced).
    """
    holder = holder if holder is not None else HOLDER
    read_state = read_state if read_state is not None else (lambda: STATE.market_data)
    logger.info(
        "doctrine agent starting: cadence active=%smin quiet=%smin, review floor=%smin, "
        "triage threshold=%s, daily budget=$%.2f, closed %s -> %s UTC",
        config.DOCTRINE_CADENCE_ACTIVE_MIN,
        config.DOCTRINE_CADENCE_QUIET_MIN,
        config.DOCTRINE_MIN_REVIEW_MINUTES,
        config.TRIAGE_THRESHOLD,
        config.DOCTRINE_DAILY_BUDGET_USD,
        config.GOLD_WEEKEND_CLOSE_UTC,
        config.GOLD_WEEKEND_OPEN_UTC,
    )
    last_issued_at: Optional[datetime] = None
    last_issued_state: Optional[Dict[str, Any]] = None
    pending: Optional[str] = None  # a triage escalation the floor deferred
    last_wait: Optional[str] = None
    budget_alerted_on = None

    while not (should_stop is not None and should_stop()):
        wake_at = _utcnow() + timedelta(minutes=config.DOCTRINE_CADENCE_QUIET_MIN)
        try:
            now = _utcnow()
            state = dict(read_state())
            action, why = plan_wake(now, holder.get_held(), last_issued_at, pending)

            if action == TRIAGE:
                score = triage(state_delta(state, last_issued_state), now)
                if score >= config.TRIAGE_THRESHOLD:
                    logger.info("doctrine: triage %.2f >= %.2f; the state changed", score, config.TRIAGE_THRESHOLD)
                    pending = f"triage {score:.2f} at {now:%H:%M}"
                    action, why = plan_wake(now, holder.get_held(), last_issued_at, pending)
                else:
                    logger.info("doctrine: triage %.2f below threshold; holding posture", score)

            if action == REVIEW:
                logger.info("doctrine: full review (%s)", why)
                doctrine = issue_doctrine(state, now, current_pod_stats())
                holder.set(doctrine)
                last_issued_at = now
                last_issued_state = state
                pending = None
                last_wait = None
            elif action == WAIT and why != last_wait:
                logger.info("doctrine: no model call (%s)", why)
                last_wait = why

            spent = spend_today(now)
            if spent >= config.DOCTRINE_DAILY_BUDGET_USD and budget_alerted_on != now.date():
                budget_alerted_on = now.date()
                logger.error("doctrine: daily budget reached ($%.2f of $%.2f)", spent, config.DOCTRINE_DAILY_BUDGET_USD)
                _send_alert(
                    f"NEXUS: doctrine budget reached (${spent:.2f} of "
                    f"${config.DOCTRINE_DAILY_BUDGET_USD:.2f}, UTC {now:%Y-%m-%d}). No more posture "
                    "reviews until 00:00 UTC; the current posture expires to FLAT."
                )

            wake_at = next_wake(now, holder.get_held(), last_issued_at, cadence_minutes(state), pending)
        except Exception:
            logger.exception("doctrine agent: cycle failed; continuing")

        sleep(max(1.0, (wake_at - _utcnow()).total_seconds()))


# ==========================================================================
# CLI
# ==========================================================================


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="NEXUS doctrine (Ring 2 output cage)")
    parser.add_argument(
        "--once", action="store_true", help="Issue exactly one doctrine and print it"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s"
    )

    if not args.once:
        parser.error("nothing to do; pass --once")

    now = datetime.now(timezone.utc)
    state = dict(STATE.market_data)
    if not state:
        logger.warning(
            "doctrine --once: AppState is empty in a fresh process (no sensors have "
            "run here); the prompt will carry no dims"
        )

    doctrine = issue_doctrine(state, now)
    print()
    print(json.dumps(json.loads(doctrine.model_dump_json()), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

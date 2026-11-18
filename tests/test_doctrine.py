"""
Acceptance tests for Task 15: Ring 2's output cage.

The governing property is one sentence: NO INPUT PRODUCES ANYTHING BUT A VALID
DOCTRINE. Malformed JSON, out-of-range numbers, unknown pods, extra keys, a
dead API, an expired posture — every one of them must come back FLAT, and none
of them may raise. The fuzz sweep below states that as a property rather than
a list of examples.

No network: the model seam (_get_client) is monkeypatched in every test that
would otherwise reach for it.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

import config
from ai import doctrine as doc
from ai.doctrine import Doctrine, DoctrineHolder, PodEnum
from core import database
from core.state import STATE

NOW = datetime(2026, 8, 2, 12, 0, 0, tzinfo=timezone.utc)


def valid_payload(**overrides):
    payload = {
        "regime": "YIELDS_FALLING",
        "bias": "LONG_ONLY",
        "conviction": 7,
        "risk_multiplier": 0.6,
        "enabled_pods": ["S1_FIXFADE"],
        "swing_signals_allowed": True,
        "no_trade_reason": None,
        "review_horizon_min": 30,
    }
    payload.update(overrides)
    return payload


def make_doctrine(**overrides):
    fields = dict(
        ts=NOW,
        regime="NEUTRAL",
        bias="BOTH",
        conviction=5,
        risk_multiplier=0.5,
        enabled_pods=set(),
        swing_signals_allowed=True,
        no_trade_reason=None,
        review_horizon_min=30,
    )
    fields.update(overrides)
    return Doctrine(**fields)


class FakeResponse:
    def __init__(self, text, input_tokens=100, output_tokens=50):
        self.content = [type("Block", (), {"text": text})()]
        self.usage = type("Usage", (), {"input_tokens": input_tokens, "output_tokens": output_tokens})()


class FakeClient:
    """Records calls; returns canned text or raises."""

    def __init__(self, text=None, error=None):
        self.text = text
        self.error = error
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return FakeResponse(self.text)


@pytest.fixture(autouse=True)
def _reset_budget():
    STATE.budget_spent_today = 0.0
    yield
    STATE.budget_spent_today = 0.0


@pytest.fixture
def no_network(monkeypatch):
    """Guarantee no test reaches a real client unless it installs its own."""

    def forbidden():
        raise AssertionError("test attempted to build a real Anthropic client")

    monkeypatch.setattr(doc, "_get_client", forbidden)


# ===========================================================================
# the contract
# ===========================================================================


def test_valid_doctrine_round_trips():
    d = doc.parse_doctrine(json.dumps(valid_payload()), NOW)
    assert d.bias == "LONG_ONLY"
    assert d.conviction == 7
    assert d.risk_multiplier == 0.6
    assert d.enabled_pods == {PodEnum.S1_FIXFADE}
    assert d.ts == NOW


def test_doctrine_is_frozen_and_forbids_extras():
    d = make_doctrine()
    with pytest.raises(ValidationError):
        d.bias = "FLAT"
    with pytest.raises(ValidationError):
        make_doctrine(entry_price=4000.0)


def test_ai_supplied_timestamp_is_overwritten():
    """The AI does not get to set its own clock."""
    payload = valid_payload()
    payload["ts"] = "1999-01-01T00:00:00+00:00"
    d = doc.parse_doctrine(json.dumps(payload), NOW)
    # A model-supplied ts is an extra key on the way in; either it is stripped
    # and we get the real doctrine, or it is rejected and we get FLAT. Both are
    # acceptable; serving a 1999 timestamp is not.
    assert d.ts == NOW


def test_pod_enum_matches_config():
    assert [p.value for p in PodEnum] == config.POD_NAMES


# ---------------------------------------------------------------------------
# the fuzz sweep — the whole point of the cage
# ---------------------------------------------------------------------------


FUZZ_CASES = [
    ("conviction above range", json.dumps(valid_payload(conviction=11))),
    ("conviction negative", json.dumps(valid_payload(conviction=-1))),
    ("conviction as string", json.dumps(valid_payload(conviction="7"))),
    ("risk_multiplier 1.5", json.dumps(valid_payload(risk_multiplier=1.5))),
    ("risk_multiplier negative", json.dumps(valid_payload(risk_multiplier=-0.1))),
    ("unknown pod", json.dumps(valid_payload(enabled_pods=["S9_MOONSHOT"]))),
    ("pods not a list", json.dumps(valid_payload(enabled_pods="S1_FIXFADE"))),
    ("unknown bias", json.dumps(valid_payload(bias="MAYBE"))),
    ("missing bias", json.dumps({k: v for k, v in valid_payload().items() if k != "bias"})),
    ("extra key", json.dumps(valid_payload(entry_price=4000.0))),
    ("order fields smuggled", json.dumps(valid_payload(lots=0.5, stop_price=3990.0))),
    ("review horizon too short", json.dumps(valid_payload(review_horizon_min=5))),
    ("review horizon too long", json.dumps(valid_payload(review_horizon_min=999))),
    ("FLAT with pods enabled", json.dumps(valid_payload(bias="FLAT", enabled_pods=["S1_FIXFADE"], no_trade_reason="x", swing_signals_allowed=False))),
    ("FLAT allowing swing", json.dumps(valid_payload(bias="FLAT", enabled_pods=[], no_trade_reason="x", swing_signals_allowed=True))),
    ("FLAT without reason", json.dumps(valid_payload(bias="FLAT", enabled_pods=[], no_trade_reason=None, swing_signals_allowed=False))),
    ("not json", "I think we should go long, honestly"),
    ("truncated json", '{"bias": "LONG_ONLY", "conviction":'),
    ("json array", "[1, 2, 3]"),
    ("json scalar", "42"),
    ("empty string", ""),
    ("whitespace only", "   \n  "),
    ("null", "null"),
    ("prose around json", 'Sure! Here you go:\n{"bias":"LONG_ONLY"}\nHope that helps.'),
    ("swing not boolean", json.dumps(valid_payload(swing_signals_allowed="yes"))),
]


@pytest.mark.parametrize("label,raw", FUZZ_CASES, ids=[c[0] for c in FUZZ_CASES])
def test_every_malformed_response_degrades_to_flat(label, raw):
    d = doc.parse_doctrine(raw, NOW)

    assert isinstance(d, Doctrine)
    assert d.bias == "FLAT", f"{label} should have degraded to FLAT"
    assert d.conviction == 0
    assert d.risk_multiplier == 0.0
    assert d.enabled_pods == set()
    assert d.swing_signals_allowed is False
    assert d.no_trade_reason
    assert d.ts == NOW


def test_parse_doctrine_never_raises_on_hostile_input():
    for hostile in [None, 123, b"bytes", {"already": "parsed"}, [], "\x00\x01"]:
        result = doc.parse_doctrine(hostile, NOW)
        assert result.bias == "FLAT"


def test_fenced_json_is_accepted():
    fenced = "```json\n" + json.dumps(valid_payload()) + "\n```"
    assert doc.parse_doctrine(fenced, NOW).bias == "LONG_ONLY"


# ---------------------------------------------------------------------------
# FLAT consistency, both directions
# ---------------------------------------------------------------------------


def test_flat_with_everything_disarmed_is_valid():
    d = make_doctrine(
        bias="FLAT",
        conviction=0,
        risk_multiplier=0.0,
        enabled_pods=set(),
        swing_signals_allowed=False,
        no_trade_reason="macro stress",
    )
    assert d.bias == "FLAT"


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled_pods": {PodEnum.S1_FIXFADE}},
        {"swing_signals_allowed": True},
        {"no_trade_reason": None},
        {"no_trade_reason": ""},
    ],
)
def test_flat_that_leaves_something_enabled_is_rejected(overrides):
    fields = dict(
        bias="FLAT",
        conviction=0,
        risk_multiplier=0.0,
        enabled_pods=set(),
        swing_signals_allowed=False,
        no_trade_reason="reason",
    )
    fields.update(overrides)
    with pytest.raises(ValidationError):
        make_doctrine(**fields)


def test_non_flat_bias_needs_no_reason():
    assert make_doctrine(bias="BOTH", no_trade_reason=None).bias == "BOTH"


def test_flat_fallback_is_fully_disarmed():
    d = doc.FLAT_FALLBACK("because", doc.SOURCE_EXPIRY_FALLBACK, NOW)
    assert (d.bias, d.conviction, d.risk_multiplier) == ("FLAT", 0, 0.0)
    assert d.enabled_pods == set()
    assert d.swing_signals_allowed is False
    assert d.no_trade_reason == "because"
    assert d.review_horizon_min == 15


# ===========================================================================
# prompt
# ===========================================================================


def test_prompt_includes_pod_stats_when_given():
    stats = {"S1_FIXFADE": {"trades": 12, "win_rate": 0.58}}
    prompt = doc.build_doctrine_prompt({"rsi_h1": 55}, stats)
    assert "S1_FIXFADE" in prompt
    assert "0.58" in prompt
    assert "no pod history" not in prompt.split("## AVAILABLE PODS")[0].split("## POD PERFORMANCE")[1]


def test_prompt_says_no_pod_history_when_absent():
    prompt = doc.build_doctrine_prompt({"rsi_h1": 55}, None)
    assert "no pod history" in prompt


def test_prompt_never_carries_raw_prices():
    """INVARIANT 2: the head of desk reasons about posture, not levels."""
    state = {
        "price": 4123.45,
        "session_high": 4150.75,
        "session_low": 4099.25,
        "rsi_h1": 55.0,
        "real_yield": 2.44,
    }
    prompt = doc.build_doctrine_prompt(state, None)

    for banned_value in ("4123.45", "4150.75", "4099.25"):
        assert banned_value not in prompt
    for banned_dim in ("price", "session_high", "session_low"):
        assert f"{banned_dim}:" not in prompt
    # the non-price dims still made it through
    assert "rsi_h1" in prompt and "real_yield" in prompt


def test_prompt_never_offers_order_fields():
    prompt = doc.build_doctrine_prompt({"rsi_h1": 55}, None).lower()
    for banned in ("entry_price", "stop_price", "take_profit", "tp1", "tp2", "lots"):
        assert banned not in prompt


def test_prompt_states_the_risk_multiplier_can_only_reduce():
    prompt = doc.build_doctrine_prompt({}, None)
    assert "only REDUCE risk" in prompt
    assert "ceiling" in prompt


def test_prompt_carries_both_examples_and_the_discard_rule():
    prompt = doc.build_doctrine_prompt({}, None)
    assert '"bias": "LONG_ONLY"' in prompt
    assert '"bias": "FLAT"' in prompt
    assert "discarded" in prompt


def test_prompt_survives_empty_state():
    assert "no sensor data available" in doc.build_doctrine_prompt({}, None)


# ===========================================================================
# issuing
# ===========================================================================


def test_issue_doctrine_persists_a_valid_doctrine(monkeypatch):
    client = FakeClient(text=json.dumps(valid_payload()))
    monkeypatch.setattr(doc, "_get_client", lambda: client)

    d = doc.issue_doctrine({"rsi_h1": 55}, NOW)

    assert d.bias == "LONG_ONLY"
    rows = database.fetch(
        "SELECT bias, source, enabled_pods, risk_multiplier FROM doctrines ORDER BY id DESC LIMIT 1"
    )
    bias, source, pods, risk = rows[0]
    assert bias == "LONG_ONLY"
    assert source == doc.SOURCE_FABLE
    assert pods == ["S1_FIXFADE"], "enabled_pods must round-trip through TEXT[]"
    assert float(risk) == 0.6


def test_enabled_pods_round_trip_multiple_values(monkeypatch):
    payload = valid_payload(enabled_pods=["S3_BASIS", "S1_FIXFADE"])
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=json.dumps(payload)))

    doc.issue_doctrine({}, NOW)

    pods = database.fetch("SELECT enabled_pods FROM doctrines ORDER BY id DESC LIMIT 1")[0][0]
    assert sorted(pods) == ["S1_FIXFADE", "S3_BASIS"]


def test_issue_doctrine_api_failure_persists_flat_api_unavailable(monkeypatch):
    monkeypatch.setattr(
        doc, "_get_client", lambda: FakeClient(error=RuntimeError("API is down"))
    )

    d = doc.issue_doctrine({"rsi_h1": 55}, NOW)

    assert d.bias == "FLAT"
    assert d.risk_multiplier == 0.0
    bias, source = database.fetch(
        "SELECT bias, source FROM doctrines ORDER BY id DESC LIMIT 1"
    )[0]
    # Task FIX3 (plan F-37): a failed call is API_UNAVAILABLE, no longer PARSE_FALLBACK.
    assert (bias, source) == ("FLAT", doc.SOURCE_API_UNAVAILABLE)


def test_issue_doctrine_malformed_response_persists_raw_text(monkeypatch):
    garbage = "I reckon we go long, mate"
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=garbage))

    d = doc.issue_doctrine({}, NOW)

    assert d.bias == "FLAT"
    bias, source, raw = database.fetch(
        "SELECT bias, source, raw_response FROM doctrines ORDER BY id DESC LIMIT 1"
    )[0]
    assert (bias, source) == ("FLAT", doc.SOURCE_PARSE_FALLBACK)
    assert raw == garbage, "the raw text is the only evidence of why we fell back"


def test_deliberate_flat_from_the_model_is_recorded_as_fable(monkeypatch):
    """A model that stands the desk down is not a parse failure."""
    payload = valid_payload(
        bias="FLAT",
        conviction=0,
        risk_multiplier=0.0,
        enabled_pods=[],
        swing_signals_allowed=False,
        no_trade_reason="macro stress, no edge",
    )
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=json.dumps(payload)))

    doc.issue_doctrine({}, NOW)

    bias, source = database.fetch(
        "SELECT bias, source FROM doctrines ORDER BY id DESC LIMIT 1"
    )[0]
    assert (bias, source) == ("FLAT", doc.SOURCE_FABLE)


# A raw response may SAY bias=FLAT and still be something we rejected. Only a
# response that validates as a Doctrine in its own right counts as Fable
# standing the desk down; everything here is our fallback wearing its label.
MALFORMED_FLAT_CASES = [
    ("pods enabled", valid_payload(bias="FLAT", enabled_pods=["S1_FIXFADE"], swing_signals_allowed=False, no_trade_reason="stand down")),
    ("swing allowed", valid_payload(bias="FLAT", enabled_pods=[], swing_signals_allowed=True, no_trade_reason="stand down")),
    ("missing reason", valid_payload(bias="FLAT", enabled_pods=[], swing_signals_allowed=False, no_trade_reason=None)),
    ("extra key", valid_payload(bias="FLAT", enabled_pods=[], swing_signals_allowed=False, no_trade_reason="stand down", entry_price=4000.0)),
    ("conviction out of range", valid_payload(bias="FLAT", enabled_pods=[], swing_signals_allowed=False, no_trade_reason="stand down", conviction=99)),
    ("horizon out of range", valid_payload(bias="FLAT", enabled_pods=[], swing_signals_allowed=False, no_trade_reason="stand down", review_horizon_min=5)),
]


@pytest.mark.parametrize(
    "label,payload", MALFORMED_FLAT_CASES, ids=[c[0] for c in MALFORMED_FLAT_CASES]
)
def test_a_flat_we_rejected_is_never_credited_to_fable(monkeypatch, label, payload):
    """
    We rejected it, so Fable did not stand us down. Recording these as FABLE
    would file a model failure as a model decision and hide a broken prompt
    behind a calm-looking row.
    """
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=json.dumps(payload)))

    result = doc.issue_doctrine({}, NOW)

    assert result.bias == "FLAT"
    assert result.no_trade_reason != payload.get("no_trade_reason"), (
        "the adopted posture must be OUR fallback, not the model's text"
    )

    bias, source = database.fetch(
        "SELECT bias, source FROM doctrines ORDER BY id DESC LIMIT 1"
    )[0]
    assert (bias, source) == ("FLAT", doc.SOURCE_PARSE_FALLBACK)


def test_classify_flat_requires_full_validation_not_just_the_bias_field():
    """Unit-level statement of the same rule, without the DB round trip."""
    adopted = doc.FLAT_FALLBACK("ours", doc.SOURCE_PARSE_FALLBACK, NOW)

    valid_flat = json.dumps(
        valid_payload(
            bias="FLAT",
            conviction=0,
            risk_multiplier=0.0,
            enabled_pods=[],
            swing_signals_allowed=False,
            no_trade_reason="genuinely standing down",
        )
    )
    assert doc._classify_flat(valid_flat, adopted) == doc.SOURCE_FABLE

    says_flat_but_armed = json.dumps(
        valid_payload(bias="FLAT", enabled_pods=["S1_FIXFADE"], no_trade_reason="x")
    )
    assert doc._classify_flat(says_flat_but_armed, adopted) == doc.SOURCE_PARSE_FALLBACK

    for junk in ["not json", "[1,2,3]", "", '{"bias": "FLAT"}']:
        assert doc._classify_flat(junk, adopted) == doc.SOURCE_PARSE_FALLBACK


def test_classify_flat_rejects_a_validating_non_flat_response():
    """Defensive: a valid LONG_ONLY reaching this path is not a FLAT source."""
    adopted = doc.FLAT_FALLBACK("ours", doc.SOURCE_PARSE_FALLBACK, NOW)
    assert doc._classify_flat(json.dumps(valid_payload()), adopted) == doc.SOURCE_PARSE_FALLBACK


def test_issue_doctrine_accumulates_cost(monkeypatch):
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=json.dumps(valid_payload())))
    STATE.budget_spent_today = 0.0

    doc.issue_doctrine({}, NOW)

    assert STATE.budget_spent_today > 0.0


def test_budget_cap_blocks_the_call_and_yields_flat(monkeypatch, no_network):
    STATE.budget_spent_today = config.MAX_DAILY_COST + 1.0

    d = doc.issue_doctrine({}, NOW)

    assert d.bias == "FLAT"  # no_network fixture proves no client was built


def test_issue_doctrine_links_a_state_vector(monkeypatch):
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=json.dumps(valid_payload())))
    database.execute("INSERT INTO state_vectors (ts) VALUES (%s) ON CONFLICT DO NOTHING", (NOW,))

    doc.issue_doctrine({}, NOW)

    linked = database.fetch(
        "SELECT state_vector_id FROM doctrines ORDER BY id DESC LIMIT 1"
    )[0][0]
    expected = database.fetch("SELECT id FROM state_vectors WHERE ts = %s", (NOW,))
    if expected:
        assert linked == expected[0][0]


def test_persist_survives_a_dead_database(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ai.doctrine")

    def unavailable(*a, **k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(database, "get_conn", unavailable)
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=json.dumps(valid_payload())))

    d = doc.issue_doctrine({}, NOW)

    assert d.bias == "LONG_ONLY", "a dead database must not change the posture"
    assert any("persist failed" in r.getMessage() for r in caplog.records)


# ===========================================================================
# holder / expiry
# ===========================================================================


def test_fresh_doctrine_passes_through():
    holder = DoctrineHolder(persist=False)
    held = make_doctrine(review_horizon_min=30)
    holder.set(held)

    assert holder.current(NOW + timedelta(minutes=29)) is held


def test_doctrine_at_exactly_its_horizon_is_still_valid():
    holder = DoctrineHolder(persist=False)
    holder.set(make_doctrine(review_horizon_min=30))
    assert holder.current(NOW + timedelta(minutes=30)).bias == "BOTH"


def test_expired_doctrine_degrades_to_flat(caplog):
    caplog.set_level(logging.INFO, logger="ai.doctrine")
    holder = DoctrineHolder(persist=False)
    holder.set(make_doctrine(review_horizon_min=30))

    result = holder.current(NOW + timedelta(minutes=31))

    assert result.bias == "FLAT"
    assert result.risk_multiplier == 0.0
    assert "expired" in result.no_trade_reason
    assert any("DOCTRINE_EXPIRED" in r.getMessage() for r in caplog.records)


def test_expiry_is_logged_and_persisted_exactly_once(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ai.doctrine")
    persisted = []
    monkeypatch.setattr(
        doc, "persist_doctrine", lambda d, s, raw_response=None: persisted.append(s)
    )

    holder = DoctrineHolder()
    holder.set(make_doctrine(review_horizon_min=30))

    for _ in range(5):
        assert holder.current(NOW + timedelta(minutes=45)).bias == "FLAT"

    assert persisted == [doc.SOURCE_EXPIRY_FALLBACK], "must persist once, not per call"
    expired_logs = [r for r in caplog.records if "DOCTRINE_EXPIRED" in r.getMessage()]
    assert len(expired_logs) == 1


def test_setting_a_new_doctrine_rearms_the_expiry_announcement(monkeypatch):
    persisted = []
    monkeypatch.setattr(
        doc, "persist_doctrine", lambda d, s, raw_response=None: persisted.append(s)
    )
    holder = DoctrineHolder()

    holder.set(make_doctrine(review_horizon_min=30))
    holder.current(NOW + timedelta(minutes=45))
    holder.set(make_doctrine(ts=NOW + timedelta(minutes=50), review_horizon_min=30))
    holder.current(NOW + timedelta(minutes=200))

    assert len(persisted) == 2


def test_holder_with_nothing_ever_issued_is_flat(monkeypatch):
    monkeypatch.setattr(doc, "persist_doctrine", lambda *a, **k: None)
    result = DoctrineHolder().current(NOW)
    assert result.bias == "FLAT"
    assert "no doctrine" in result.no_trade_reason


# ===========================================================================
# triage
# ===========================================================================


@pytest.mark.parametrize(
    "reply,expected",
    [("0.2", 0.2), ("0.85", 0.85), ("1", 1.0), ("0", 0.0), ("  0.5  ", 0.5), ("0.7\n", 0.7)],
)
def test_triage_parses_a_number(monkeypatch, reply, expected):
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=reply))
    assert doc.triage({"rsi_h1": 55}, NOW) == expected


@pytest.mark.parametrize(
    "reply", ["not a number", "", "high", "1.5", "-0.2", "NaN", "maybe 0.3"]
)
def test_triage_fails_toward_waking_the_desk(monkeypatch, reply):
    """
    An unreadable or out-of-range triage must escalate, never silence. Note
    "1.5" and "-0.2": a score outside 0-1 is not clamped into range, because a
    model that ignored the bounds may have ignored the question too.
    """
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text=reply))
    assert doc.triage({"rsi_h1": 55}, NOW) == 1.0


def test_triage_takes_the_leading_number_of_a_chatty_reply(monkeypatch):
    """
    Deliberate, and the one repair triage performs: a leading in-range number
    followed by prose is the model answering and then editorialising. Unlike a
    doctrine, a triage score only decides whether to spend money, so reading it
    is safe where guessing at a malformed doctrine would not be.
    """
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text="0.5 but maybe more"))
    assert doc.triage({}, NOW) == 0.5


def test_triage_api_failure_escalates(monkeypatch):
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(error=RuntimeError("down")))
    assert doc.triage({}, NOW) == 1.0


def test_triage_accumulates_cost(monkeypatch):
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(text="0.3"))
    STATE.budget_spent_today = 0.0
    doc.triage({"rsi_h1": 55}, NOW)
    assert STATE.budget_spent_today > 0.0


def test_triage_uses_the_cheap_model(monkeypatch):
    client = FakeClient(text="0.1")
    monkeypatch.setattr(doc, "_get_client", lambda: client)
    doc.triage({}, NOW)
    assert client.calls[0]["model"] == config.TRIAGE_MODEL
    assert client.calls[0]["max_tokens"] == config.TRIAGE_MAX_TOKENS


def test_triage_prompt_carries_no_prices():
    prompt = doc.build_triage_prompt({"price": 4123.45, "rsi_h1": 55})
    assert "4123.45" not in prompt
    assert "rsi_h1" in prompt


# ===========================================================================
# cadence + delta
# ===========================================================================


@pytest.mark.parametrize("session", ["LONDON", "OVERLAP", "NY"])
def test_active_sessions_use_the_fast_cadence(session):
    assert doc.cadence_minutes({"session_label": session}) == config.DOCTRINE_CADENCE_ACTIVE_MIN


@pytest.mark.parametrize("session", ["ASIA", "OFF", None, "", "nonsense"])
def test_quiet_sessions_use_the_slow_cadence(session):
    assert doc.cadence_minutes({"session_label": session}) == config.DOCTRINE_CADENCE_QUIET_MIN


def test_state_delta_reports_only_changes():
    previous = {"rsi_h1": 50, "real_yield": 2.4}
    current = {"rsi_h1": 70, "real_yield": 2.4}
    assert doc.state_delta(current, previous) == {"rsi_h1": 70}


def test_state_delta_without_history_is_everything():
    assert doc.state_delta({"a": 1}, None) == {"a": 1}


# ===========================================================================
# isolation (the forbidden imports)
# ===========================================================================


def test_doctrine_imports_nothing_from_analysis_or_risk():
    import ast
    from pathlib import Path

    source = Path(doc.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.append(node.module)

    for module in imported:
        assert module != "ai.analysis", "must not import ai.analysis"
        assert not module.startswith("risk"), f"must not import {module}"


# ==========================================================================
# TASK 23 ADDITIONS — the pod-stats provider hook
#
# Everything above this line is Tasks 15/15-fix and is untouched; the proof is
# `git diff main -- tests/test_doctrine.py` showing zero deleted lines.
# ==========================================================================


@pytest.fixture(autouse=True)
def _clear_provider():
    """No test may leak a provider into another."""
    doc.set_pod_stats_provider(None)
    yield
    doc.set_pod_stats_provider(None)


def test_no_provider_means_no_pod_history():
    """The Task 15 behaviour, unchanged when nothing is installed."""
    assert doc.current_pod_stats() is None
    assert "no pod history" in doc.build_doctrine_prompt({"rsi_h1": 55}, doc.current_pod_stats())


def test_an_installed_provider_supplies_the_stats():
    stats = {"S1_FIXFADE": {"trades": 12, "win_rate": 0.58}}
    doc.set_pod_stats_provider(lambda: stats)

    assert doc.current_pod_stats() == stats


def test_a_raising_provider_degrades_to_no_history(caplog):
    """A broken learning loop must never stop the desk from having a view."""
    caplog.set_level(logging.INFO, logger="ai.doctrine")

    def boom():
        raise RuntimeError("pool exhausted")

    doc.set_pod_stats_provider(boom)

    assert doc.current_pod_stats() is None
    assert "provider raised" in caplog.text
    assert "no pod history" in doc.build_doctrine_prompt({}, doc.current_pod_stats())


def test_the_provider_reaches_the_issued_prompt(monkeypatch):
    """
    End to end: install a provider, issue a doctrine, and assert the pod
    numbers actually arrived in the prompt the model was sent.
    """
    stats = {"S1_FIXFADE": {"trades": 41, "win_rate": 0.61, "expectancy_usd": 0.34}}
    doc.set_pod_stats_provider(lambda: stats)

    client = FakeClient(text=json.dumps(valid_payload()))
    monkeypatch.setattr(doc, "_get_client", lambda: client)

    doc.issue_doctrine({"rsi_h1": 55}, NOW, doc.current_pod_stats())

    sent = client.calls[0]["messages"][0]["content"]
    assert "no pod history" not in sent
    assert "'trades': 41" in sent
    assert "'win_rate': 0.61" in sent


def test_the_provider_hook_is_installable_and_clearable():
    doc.set_pod_stats_provider(lambda: {"S1_FIXFADE": {"trades": 1}})
    assert doc.current_pod_stats() is not None
    doc.set_pod_stats_provider(None)
    assert doc.current_pod_stats() is None


def test_the_agent_consults_the_provider_when_issuing():
    """
    The one modified line in ai/doctrine.py. Read the source rather than run
    the agent loop, which never returns.
    """
    import inspect

    source = inspect.getsource(doc.run_doctrine_agent)
    assert "issue_doctrine(state, now, current_pod_stats())" in source


# ==========================================================================
# TASK FIX3 — the doctrine amendment
#
# Every assertion above this block is unchanged except one, reported: the API
# failure test now expects SOURCE_API_UNAVAILABLE (item 6), and its name says so.
# ==========================================================================

import bisect
from types import SimpleNamespace

from pods.vwap import session_of  # the hour-based session labels the data agent publishes

MONDAY = datetime(2026, 11, 16, 0, 0, tzinfo=timezone.utc)  # a Monday
FRIDAY = MONDAY + timedelta(days=4)
SUNDAY = MONDAY + timedelta(days=6)
T = MONDAY.replace(hour=10)


@pytest.fixture(autouse=True)
def _fresh_doctrine_spend(monkeypatch):
    """The daily doctrine ledger is module state; no test may leak spend into another."""
    monkeypatch.setattr(doc, "_spend_day", None)
    monkeypatch.setattr(doc, "_spend_usd", 0.0)


def _section(prompt, header):
    """The lines under a '## ' header, up to the next blank line or header."""
    lines = prompt.split("\n")
    out = []
    for line in lines[lines.index(header) + 1:]:
        if not line or line.startswith("## "):
            break
        out.append(line)
    return out


def _client_with(text, stop_reason, tokens=(100, 50)):
    """A FakeClient whose responses carry a stop_reason, as the real API's do."""

    class Client(FakeClient):
        def create(self, **kwargs):
            self.calls.append(kwargs)
            resp = FakeResponse(text, *tokens)
            resp.stop_reason = stop_reason
            return resp

    return Client(text=text)


def _last_row():
    return database.fetch(
        "SELECT bias, source, no_trade_reason, raw_response FROM doctrines ORDER BY id DESC LIMIT 1"
    )[0]


# --- item 1: the pod menu --------------------------------------------------


def test_fix3_prompt_offers_exactly_the_pod_menu():
    prompt = doc.build_doctrine_prompt({"rsi_h1": 55})
    assert config.DOCTRINE_POD_MENU == ("S1_FIXFADE", "S2_VWAPSNAP")
    assert _section(prompt, "## AVAILABLE PODS") == ["  S1_FIXFADE, S2_VWAPSNAP"]
    assert "S3_BASIS" not in prompt and "S4_NEWSBURST" not in prompt


def test_fix3_pod_stats_section_lists_only_the_menu():
    stats = {pod: {"trades": 3} for pod in config.POD_NAMES}
    prompt = doc.build_doctrine_prompt({}, stats)
    assert _section(prompt, "## POD PERFORMANCE") == [
        "  S1_FIXFADE: {'trades': 3}", "  S2_VWAPSNAP: {'trades': 3}",
    ]


def test_fix3_the_active_example_enables_a_menu_pod():
    assert '"enabled_pods": ["S1_FIXFADE"]' in doc.build_doctrine_prompt({})


def test_fix3_pod_enum_is_not_narrowed_and_the_pod_agent_still_ignores_s4(caplog):
    from exec_.pod_agent import build_supervisor

    assert [p.value for p in PodEnum] == config.POD_NAMES  # every pod is still valid vocabulary
    d = doc.parse_doctrine(json.dumps(valid_payload(enabled_pods=["S4_NEWSBURST"])), NOW)
    assert d.bias == "LONG_ONLY" and {p.value for p in d.enabled_pods} == {"S4_NEWSBURST"}
    with caplog.at_level(logging.WARNING):
        enabled = build_supervisor(now_utc=lambda: NOW).update_from_doctrine(d)
    assert enabled == set()  # today's behaviour, kept: S4 enables nothing
    assert "unknown pod(s) ['S4_NEWSBURST']" in caplog.text


# --- item 2: PAPER context -------------------------------------------------


def test_fix3_paper_stage_adds_one_plain_sentence():
    assert config.get_stage() is config.Stage.PAPER  # the stage this suite runs at
    sentence = doc.PAPER_CONTEXT
    assert _section(doc.build_doctrine_prompt({}), "## STAGE") == ["  " + sentence]
    assert sentence.endswith(".") and ". " not in sentence  # one sentence
    for part in ("simulated money", "no capital at risk", "kernel still enforces every limit",
                 "track record", "still your call"):
        assert part in sentence


@pytest.mark.parametrize("stage", ["SHADOW", "MICRO", "SCALED"])
def test_fix3_no_paper_sentence_above_paper(monkeypatch, stage):
    monkeypatch.setattr(config, "get_stage", lambda: config.Stage(stage))
    prompt = doc.build_doctrine_prompt({})
    assert "## STAGE" not in prompt and doc.PAPER_CONTEXT not in prompt


# --- item 3: what news_heat_z means ---------------------------------------


def test_fix3_news_meaning_follows_the_state_block():
    lines = doc.build_doctrine_prompt({"news_heat_z": 0.82, "session_label": "OVERLAP"}).split("\n")
    i = lines.index("## STATE")
    assert lines[i + 1:i + 5] == [
        "  news_heat_z: 0.82",
        "  session_label: OVERLAP",
        "news_heat_z: 0 = normal news flow, +2 = unusually busy, -2 = unusually quiet",
        "",
    ]


@pytest.mark.parametrize("state", [{}, {"news_heat_z": None}, {"rsi_h1": 55}])
def test_fix3_no_news_meaning_without_a_news_value(state):
    assert doc.NEWS_HEAT_Z_MEANING not in doc.build_doctrine_prompt(state)


# --- item 4c: horizon guidance ---------------------------------------------


def test_fix3_prompt_asks_for_horizons_of_at_least_the_floor():
    prompt = doc.build_doctrine_prompt({})
    assert "review_horizon_min: integer 15-120, at least 30: the posture is reviewed at most once every 30 minutes" in prompt
    examples = [json.loads(line) for line in prompt.split("\n") if line.startswith("{")]
    assert [e["review_horizon_min"] for e in examples] == [30, 30]
    assert doc.FLAT_FALLBACK("x", "TEST").review_horizon_min == 15  # untouched: the fallback still says 15


# --- item 4: the schedule, as pure functions -------------------------------


@pytest.mark.parametrize("at, closed", [
    (FRIDAY.replace(hour=20, minute=59), False),
    (FRIDAY.replace(hour=21), True),
    (MONDAY + timedelta(days=5, hours=12), True),  # Saturday
    (SUNDAY.replace(hour=21, minute=59), True),
    (SUNDAY.replace(hour=22), False),
    (MONDAY, False),
])
def test_fix3_gold_weekend_window(at, closed):
    assert doc.market_closed(at) is closed


def test_fix3_a_configured_window_may_wrap_the_week(monkeypatch):
    monkeypatch.setattr(config, "GOLD_WEEKEND_CLOSE_UTC", (6, 23, 0))  # Sunday 23:00
    monkeypatch.setattr(config, "GOLD_WEEKEND_OPEN_UTC", (0, 1, 0))    # Monday 01:00
    assert doc.market_closed(SUNDAY.replace(hour=23, minute=30)) is True
    assert doc.market_closed(MONDAY + timedelta(minutes=30)) is True
    assert doc.market_closed(MONDAY + timedelta(hours=1)) is False


def test_fix3_next_market_open():
    assert doc.next_market_open(FRIDAY.replace(hour=21, minute=30)) == SUNDAY.replace(hour=22)
    assert doc.next_market_open(SUNDAY.replace(hour=22)) == SUNDAY.replace(hour=22) + timedelta(days=7)


def _held(at, horizon):
    return make_doctrine(ts=at, review_horizon_min=horizon)


def test_fix3_plan_wake_decides_review_triage_or_wait():
    m = lambda minutes: T + timedelta(minutes=minutes)  # noqa: E731
    assert doc.plan_wake(T, None, None) == (doc.REVIEW, "no doctrine yet")
    assert doc.plan_wake(m(15), _held(T, 120), T) == (doc.TRIAGE, "valid doctrine; triage first")
    assert doc.plan_wake(m(58), _held(T, 60), T) == (doc.REVIEW, "doctrine expires at 11:00")
    action, why = doc.plan_wake(m(13), _held(T, 15), T)  # in its last 2 minutes, but the floor holds
    assert action == doc.WAIT and why == "doctrine expires at 10:15; the review floor holds until 10:30"
    action, why = doc.plan_wake(m(20), _held(T, 15), T)
    assert action == doc.WAIT and why.startswith("doctrine expired at 10:15")
    assert doc.plan_wake(m(30), _held(T, 15), T) == (doc.REVIEW, "doctrine expired at 10:15")
    pending = "triage 0.90 at 10:20"
    assert doc.plan_wake(m(20), _held(T, 120), T, pending)[0] == doc.WAIT  # escalated, floor holds
    assert doc.plan_wake(m(30), _held(T, 120), T, pending) == (doc.REVIEW, pending)


def test_fix3_plan_wake_waits_while_closed_or_over_budget():
    action, why = doc.plan_wake(FRIDAY.replace(hour=22), None, None)
    assert action == doc.WAIT and why == "market closed until Sun 22:00 UTC"
    doc._record_spend(config.DOCTRINE_DAILY_BUDGET_USD, T)
    action, why = doc.plan_wake(T, None, None)
    assert action == doc.WAIT and why == "daily doctrine budget spent ($1.50 of $1.50)"
    assert doc.plan_wake(T + timedelta(days=1), None, None)[0] == doc.REVIEW  # a new UTC day


def test_fix3_next_wake_never_sleeps_past_expiry_minus_the_margin():
    assert doc.next_wake(T, _held(T, 60), T, 60) == T + timedelta(minutes=58)   # quiet cadence 60 -> 58
    assert doc.next_wake(T, _held(T, 120), T, 15) == T + timedelta(minutes=15)  # cadence first
    assert doc.next_wake(T + timedelta(minutes=13), _held(T, 15), T, 15) == T + timedelta(minutes=30)  # floor
    assert doc.next_wake(FRIDAY.replace(hour=21), None, None, 15) == FRIDAY.replace(hour=22)  # closed: hourly
    assert doc.next_wake(SUNDAY.replace(hour=21, minute=30), None, None, 15) == SUNDAY.replace(hour=22)


# --- item 4: the agent loop on a simulated clock ---------------------------


class _SimModel:
    """Stands in for Anthropic on a simulated clock: the doctrine model answers
    with a fixed horizon, triage with a score that may depend on the moment."""

    def __init__(self, clock, horizon, triage_score, tokens):
        self.clock, self.horizon, self.triage_score, self.tokens = clock, horizon, triage_score, tokens
        self.messages = self
        self.calls = []  # (sim time, "REVIEW" | "TRIAGE", request)

    def create(self, **kwargs):
        now = self.clock()
        if kwargs["model"] == config.DOCTRINE_MODEL:
            self.calls.append((now, "REVIEW", kwargs))
            text = json.dumps(valid_payload(bias="BOTH", enabled_pods=["S1_FIXFADE"],
                                            swing_signals_allowed=False, review_horizon_min=self.horizon))
        else:
            self.calls.append((now, "TRIAGE", kwargs))
            text = self.triage_score(now)
        resp = FakeResponse(text, *self.tokens)
        resp.stop_reason = "end_turn"
        return resp


def simulate(monkeypatch, *, horizon, days=7, start=MONDAY,
             triage_score=lambda now: "0.20", tokens=(1212, 265)):
    """Run the real run_doctrine_agent over `days` of simulated time."""
    sim = SimpleNamespace(now=start)
    end = start + timedelta(days=days)
    model = _SimModel(lambda: sim.now, horizon, triage_score, tokens)
    issued, alerts, plans = [], [], []
    real_plan = doc.plan_wake

    def plan(now, held, last, pending=None):
        decision = real_plan(now, held, last, pending)
        plans.append((now, *decision))
        return decision

    def sleep(seconds):
        sim.now += timedelta(seconds=seconds)

    monkeypatch.setattr(doc, "_utcnow", lambda: sim.now)
    monkeypatch.setattr(doc, "_get_client", lambda: model)
    monkeypatch.setattr(doc, "persist_doctrine", lambda d, source, raw_response=None: issued.append(d))
    monkeypatch.setattr(doc, "_send_alert", alerts.append)
    monkeypatch.setattr(doc, "plan_wake", plan)
    doc.run_doctrine_agent(
        sleep=sleep,
        read_state=lambda: {"session_label": session_of(sim.now), "tick": sim.now.isoformat()},
        holder=DoctrineHolder(persist=False),
        should_stop=lambda: sim.now >= end,
    )
    return SimpleNamespace(start=start, end=end, model=model, issued=issued, alerts=alerts,
                           reviews=[(t, why) for t, action, why in plans if action == doc.REVIEW])


def expiry_gaps(run):
    """
    Open-market minutes with no valid doctrine, grouped into gaps. A gap is a
    'floor gap' when it starts at a doctrine's expiry and ends no later than
    the moment the floor let the next review run (or at the weekend close).
    """
    docs = sorted((d.ts, d.expires_at()) for d in run.issued)
    starts = [ts for ts, _ in docs]
    gaps, current = [], None
    t = run.start
    while t < run.end:
        if not doc.market_closed(t):
            i = bisect.bisect_right(starts, t) - 1
            covered = i >= 0 and t <= docs[i][1]
            if not covered and current is None:
                current = {"from": t, "to": t, "after": docs[i] if i >= 0 else None}
            elif not covered:
                current["to"] = t
            elif current is not None:
                gaps.append(current)
                current = None
        elif current is not None:
            current["closed"] = True
            gaps.append(current)
            current = None
        t += timedelta(minutes=1)
    if current is not None:
        gaps.append(current)
    floor = timedelta(minutes=config.DOCTRINE_MIN_REVIEW_MINUTES)
    for gap in gaps:
        issued_at = gap["after"][0] if gap["after"] else None
        gap["floor"] = bool(issued_at) and (gap["to"] < issued_at + floor or gap.get("closed", False))
        gap["minutes"] = int((gap["to"] - gap["from"]).total_seconds() // 60) + 1
    return gaps


def _reason_kind(why):
    if why.startswith("no doctrine"):
        return "no doctrine (start or reopening)"
    if why.startswith("doctrine expired"):
        return "expired, floor lifted"
    if why.startswith("doctrine expires"):
        return "last 2 minutes"
    if why.startswith("triage"):
        return "triage escalated"
    return why


def week_table(run):
    """Per UTC day: full reviews by reason, triage calls, expiry gaps, est. cost."""
    rows = []
    day = run.start
    while day < run.end:
        nxt = day + timedelta(days=1)
        in_day = lambda t: day <= t < nxt  # noqa: E731
        reasons = {}
        for t, why in run.reviews:
            if in_day(t):
                reasons[_reason_kind(why)] = reasons.get(_reason_kind(why), 0) + 1
        calls = [(t, kind) for t, kind, _ in run.model.calls if in_day(t)]
        gaps = [g for g in expiry_gaps(run) if in_day(g["from"])]
        cost = sum(
            doc._estimate_cost(*run.model.tokens, req["model"]) for t, _, req in run.model.calls if in_day(t)
        )
        rows.append({
            "day": f"{day:%a %d %b}",
            "open_hours": sum(not doc.market_closed(day + timedelta(minutes=m)) for m in range(1440)) / 60,
            "reviews": sum(1 for _, kind in calls if kind == "REVIEW"),
            "triage": sum(1 for _, kind in calls if kind == "TRIAGE"),
            "reasons": reasons,
            "gaps": len(gaps),
            "gap_minutes": sum(g["minutes"] for g in gaps),
            "unexplained_gaps": sum(1 for g in gaps if not g["floor"]),
            "cost_usd": round(cost, 4),
        })
        day = nxt
    return rows


def test_fix3_simulated_week_with_15_minute_horizons(monkeypatch):
    """ACCEPTANCE (item 4): a model that always answers with a 15-minute horizon."""
    run = simulate(monkeypatch, horizon=15)
    table = week_table(run)

    assert not [t for t, _, _ in run.model.calls if doc.market_closed(t)]  # zero calls on the weekend
    assert [row["reviews"] for row in table] == [48, 48, 48, 48, 42, 0, 4]  # Mon..Sun
    assert all(row["reviews"] <= 48 for row in table)
    assert all(row["triage"] == 0 for row in table)  # counted apart; a 15-min horizon leaves no room
    assert all(row["unexplained_gaps"] == 0 for row in table)  # every expiry is a floor gap
    reviews = [t for t, kind, _ in run.model.calls if kind == "REVIEW"]
    assert all(b - a >= timedelta(minutes=30) for a, b in zip(reviews, reviews[1:]))
    friday_last = max(t for t in reviews if t < SUNDAY)
    assert friday_last == FRIDAY.replace(hour=20, minute=30)
    assert min(t for t in reviews if t >= SUNDAY) == SUNDAY.replace(hour=22)  # first call at the reopening


def test_fix3_triage_runs_while_a_doctrine_stands(monkeypatch):
    """Item 4d: with prompt-compliant 60-minute horizons the cheap triage runs
    between reviews, and a review happens only at the expiry margin or when
    triage escalates (13:00-13:20 here)."""
    escalate = lambda now: "0.90" if now.hour == 13 and now.minute < 20 else "0.20"  # noqa: E731
    run = simulate(monkeypatch, horizon=60, days=1, triage_score=escalate)
    table = week_table(run)[0]

    assert table["triage"] > 0
    assert set(table["reasons"]) == {"no doctrine (start or reopening)", "last 2 minutes", "triage escalated"}
    assert table["gaps"] == 0  # a 60-minute horizon never lapses
    assert table["reviews"] <= 48
    # Triage runs only while a valid doctrine stands outside its last 2 minutes.
    issued = sorted(run.issued, key=lambda d: d.ts)
    margin = timedelta(minutes=config.DOCTRINE_EXPIRY_MARGIN_MINUTES)
    for t, kind, _ in run.model.calls:
        if kind == "TRIAGE":
            standing = [d for d in issued if d.ts <= t][-1]
            assert t < standing.expires_at() - margin


def test_fix3_daily_budget_stops_reviews_alerts_once_and_lets_the_posture_expire(monkeypatch):
    """Item 4e: 100k in + 2k out on Opus 5.5 is $0.44 a review, so the 4th crosses $1.50."""
    run = simulate(monkeypatch, horizon=60, days=2, tokens=(100_000, 2_000))
    reviews = [t for t, kind, _ in run.model.calls if kind == "REVIEW"]

    monday = [t for t in reviews if t < MONDAY + timedelta(days=1)]
    assert len(monday) == 4 and not [t for t, _, _ in run.model.calls if monday[-1] < t < MONDAY + timedelta(days=1)]
    assert MONDAY + timedelta(days=1) in reviews  # 00:00 UTC: a new day, a new budget
    assert len(run.alerts) == 2  # ONE per UTC day
    assert "UTC 2026-11-16" in run.alerts[0] and "UTC 2026-11-17" in run.alerts[1]
    last_monday = [d for d in run.issued if d.ts < MONDAY + timedelta(days=1)][-1]
    holder = DoctrineHolder(persist=False)
    holder.set(last_monday)
    assert holder.current(MONDAY.replace(hour=12)).bias == "FLAT"  # expired to FLAT, as designed


def test_fix3_the_agent_survives_a_failing_cycle(monkeypatch, caplog):
    def broken(now, held, last, pending=None):
        raise RuntimeError("planner exploded")

    monkeypatch.setattr(doc, "plan_wake", broken)
    sim = SimpleNamespace(now=MONDAY, sleeps=0)

    def sleep(seconds):
        sim.now += timedelta(seconds=seconds)
        sim.sleeps += 1

    monkeypatch.setattr(doc, "_utcnow", lambda: sim.now)
    with caplog.at_level(logging.ERROR):
        doc.run_doctrine_agent(sleep=sleep, read_state=dict, holder=DoctrineHolder(persist=False),
                               should_stop=lambda: sim.sleeps >= 3)
    assert caplog.text.count("cycle failed; continuing") == 3
    assert sim.now == MONDAY + timedelta(hours=3)  # it keeps waking, at most hourly


# --- item 5: Opus output ---------------------------------------------------


def test_fix3_doctrine_call_uses_the_lowest_effort_and_room_to_think(monkeypatch):
    client = _client_with(json.dumps(valid_payload()), "end_turn")
    monkeypatch.setattr(doc, "_get_client", lambda: client)
    doc.issue_doctrine({}, NOW)
    sent = client.calls[0]
    assert sent["model"] == "claude-opus-5-5"
    assert sent["output_config"] == {"effort": "low"}
    assert sent["max_tokens"] == config.DOCTRINE_MAX_TOKENS == 2048
    assert "thinking" not in sent  # Opus 5.5 always thinks; trying to disable it is a 400


def test_fix3_triage_sends_no_effort(monkeypatch):
    client = _client_with("0.3", "end_turn")
    monkeypatch.setattr(doc, "_get_client", lambda: client)
    doc.triage({}, NOW)
    assert client.calls[0]["model"] == config.TRIAGE_MODEL and "output_config" not in client.calls[0]


def test_fix3_stop_reason_is_logged_on_every_call(monkeypatch, caplog):
    monkeypatch.setattr(doc, "_get_client", lambda: _client_with(json.dumps(valid_payload()), "end_turn"))
    with caplog.at_level(logging.INFO, logger="ai.doctrine"):
        doc.issue_doctrine({}, NOW)
        doc.triage({}, NOW)
    assert "doctrine: usage" in caplog.text and "model=claude-opus-5-5 stop_reason=end_turn" in caplog.text
    assert f"model={config.TRIAGE_MODEL} stop_reason=end_turn" in caplog.text


# --- item 6: honest labels --------------------------------------------------


@pytest.mark.parametrize("complete", [False, True])
def test_fix3_a_reply_cut_at_max_tokens_is_truncated_and_flat(monkeypatch, complete):
    text = json.dumps(valid_payload()) if complete else '{"regime": "NEUTRAL", "bias": "LONG_ONLY", "convi'
    monkeypatch.setattr(doc, "_get_client", lambda: _client_with(text, "max_tokens"))
    d = doc.issue_doctrine({}, NOW)
    assert d.bias == "FLAT"  # even a reply that happens to parse is not trusted once cut off
    assert _last_row() == ("FLAT", "TRUNCATED", "model reply truncated at max_tokens=2048", text)


def test_fix3_a_reply_with_no_usable_text_is_parse_fallback(monkeypatch):
    monkeypatch.setattr(doc, "_get_client", lambda: _client_with(None, "refusal"))
    assert doc.issue_doctrine({}, NOW).bias == "FLAT"
    assert _last_row() == ("FLAT", "PARSE_FALLBACK", "empty model response", None)


class _StatusError(Exception):
    def __init__(self, status):
        super().__init__(f"status {status}")
        self.status_code = status


@pytest.mark.parametrize("error, kind", [
    (Exception("Error code: 400 - Your credit balance is too low to access the Anthropic API."), "credit"),
    (_StatusError(401), "auth"),
    (_StatusError(429), "rate"),
    (TimeoutError("request timed out"), "network"),
    (RuntimeError("something else"), "other"),
])
def test_fix3_api_failures_are_api_unavailable(monkeypatch, error, kind):
    monkeypatch.setattr(doc, "_get_client", lambda: FakeClient(error=error))
    assert doc.issue_doctrine({}, NOW).bias == "FLAT"
    assert _last_row() == ("FLAT", "API_UNAVAILABLE", f"model call failed ({kind})", None)


def test_fix3_our_own_cost_cap_is_api_unavailable_not_parse_fallback(no_network):
    STATE.budget_spent_today = config.MAX_DAILY_COST + 1.0
    assert doc.issue_doctrine({}, NOW).bias == "FLAT"
    assert _last_row() == ("FLAT", "API_UNAVAILABLE", "daily cost cap reached; model not called", None)


def test_fix3_unreadable_reply_is_still_parse_fallback(monkeypatch):
    monkeypatch.setattr(doc, "_get_client", lambda: _client_with("not json at all", "end_turn"))
    doc.issue_doctrine({}, NOW)
    bias, source, _reason, raw = _last_row()
    assert (bias, source, raw) == ("FLAT", "PARSE_FALLBACK", "not json at all")


# --- item 7: real prices ---------------------------------------------------


def test_fix3_doctrine_and_triage_cost_at_their_own_model_prices(monkeypatch):
    monkeypatch.setattr(doc, "_get_client", lambda: _client_with(json.dumps(valid_payload()), "end_turn", (1000, 500)))
    doc.issue_doctrine({}, NOW)
    opus = 1000 / 1e6 * 4.0 + 500 / 1e6 * 20.0
    assert STATE.budget_spent_today == pytest.approx(opus)

    monkeypatch.setattr(doc, "_get_client", lambda: _client_with("0.3", "end_turn", (1000, 500)))
    doc.triage({}, NOW)
    sonnet = 1000 / 1e6 * 3.0 + 500 / 1e6 * 15.0
    assert STATE.budget_spent_today == pytest.approx(opus + sonnet)
    assert doc.spend_today(doc._utcnow()) == pytest.approx(opus + sonnet)  # the doctrine's own ledger


def test_fix3_weekly_prose_costs_at_the_analyst_models_price(monkeypatch):
    from fusion import learning_loop as loop

    monkeypatch.setattr(loop, "_get_client", lambda: FakeClient(text="A quiet week."))
    assert loop.write_prose("facts") == "A quiet week."
    assert config.ANALYSIS_MODEL == "claude-fable-5"
    assert STATE.budget_spent_today == pytest.approx(100 / 1e6 * 10.0 + 50 / 1e6 * 50.0)


def test_fix3_an_unpriced_model_costs_at_the_highest_listed_rates(monkeypatch, caplog):
    monkeypatch.setattr(config, "DOCTRINE_MODEL", "claude-not-in-the-table")
    monkeypatch.setattr(doc, "_get_client", lambda: _client_with(json.dumps(valid_payload()), "end_turn", (1000, 500)))
    with caplog.at_level(logging.WARNING, logger="ai.doctrine"):
        doc.issue_doctrine({}, NOW)
    assert STATE.budget_spent_today == pytest.approx(1000 / 1e6 * 10.0 + 500 / 1e6 * 50.0)
    assert "no price for model" in caplog.text


def test_fix3_the_flat_estimate_is_gone():
    assert not hasattr(config, "ANALYSIS_COST_PER_MTOK_INPUT")
    assert not hasattr(config, "ANALYSIS_COST_PER_MTOK_OUTPUT")

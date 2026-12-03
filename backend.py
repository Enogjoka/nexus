"""
NEXUS process supervisor — the spine.

One process starts every agent as a daemon thread, watches them, and shuts
down cleanly. Nothing here knows what any agent *does*; agents run AS-IS and
this module never reaches into them.

Two kinds of agent, and the distinction is the whole reason the registry
carries a `kind`:

  "loop"       — runs forever (poll, sleep, repeat). If the thread ends, for
                 ANY reason, something is wrong. Restart it.
  "subscriber" — subscribes callbacks to the BUS and returns immediately. The
                 thread ending is the SUCCESS path: the subscription outlives
                 the thread that registered it. Restarting would re-subscribe
                 the same callback over and over.

Without that distinction a supervisor would hammer the four subscription
agents forever, so the registry declares intent rather than guessing from
behaviour.

INVARIANT 1: STAGE is read, logged, and never written. This module has no
mutation path for it.
"""
# load_dotenv() runs FIRST, before any application import. config.py reads the
# environment at module-import time, so anything imported before this line
# would capture an environment with no .env in it. load_dotenv() does not
# override variables that are already set, so an explicit
# `DATABASE_URL=... python3 backend.py` (and pytest's env) still wins.
from dotenv import load_dotenv

load_dotenv()

import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import unquote, urlsplit

import psycopg2
import psycopg2.extensions
import psycopg2.extras

import config
from config import get_stage
from core import database
from core.state import STATE

# Agent entry points. Importing these pulls in every agent module; an import
# failure here is fatal by design — a half-started trading system is worse
# than one that refuses to boot.
import ai.analysis
import ai.doctrine
import data.gold_agent
import data.mt5_bridge
import exec_.router
import fusion.learning_loop
import fusion.regime
import fusion.state_vector
import ops.telegram_bot
import sensors.calendar_agent
import sensors.fred
import sensors.news
import sensors.positioning
from ops import healthchecks
from ops.telegram_bot import build_status_text, send_alert

logger = logging.getLogger("backend")

LOG_FORMAT = "%(asctime)s %(levelname)-8s [%(threadName)s] %(name)s: %(message)s"

KIND_LOOP = "loop"
KIND_SUBSCRIBER = "subscriber"
_KINDS = (KIND_LOOP, KIND_SUBSCRIBER)


class Agent(NamedTuple):
    name: str
    target: Callable[[], None]
    kind: str


# Start order is significant and matches the task brief exactly: data first so
# the BUS has market state to publish, subscribers next so they are listening
# before the sensors start firing, fusion last because it reads what the
# others write.
AGENTS: List[Agent] = [
    Agent("data", data.gold_agent.run_data_agent, KIND_LOOP),
    Agent("analysis-scheduler", ai.analysis.run_scheduler, KIND_SUBSCRIBER),
    # Telegram is a hybrid: it subscribes, then long-polls only when a token is
    # configured. Declaring it "subscriber" is the safe classification — an
    # unconfigured bot returns straight away and must NOT be restarted, while a
    # configured one simply never ends and is never a restart candidate anyway.
    Agent("telegram", ops.telegram_bot.run_telegram_bot, KIND_SUBSCRIBER),
    Agent("fred", sensors.fred.run_fred_agent, KIND_LOOP),
    Agent("positioning", sensors.positioning.run_positioning_agent, KIND_LOOP),
    Agent("calendar", sensors.calendar_agent.run_calendar_agent, KIND_LOOP),
    Agent("news", sensors.news.run_news_agent, KIND_LOOP),
    Agent("state-vector", fusion.state_vector.run_assembler, KIND_SUBSCRIBER),
    # REPORTED DEVIATION: the task brief listed only four subscription-style
    # agents, implying regime was a loop. It is not — fusion/regime.py:310 ends
    # with BUS.subscribe("market_update", ...) and returns, exactly like the
    # other four. Classified "loop" it boots fine, is restarted 4 times, and is
    # abandoned with a CRITICAL ~2min in, permanently disabling regime
    # classification. The registry must describe the agent that exists.
    Agent("regime", fusion.regime.run_regime_agent, KIND_SUBSCRIBER),
    Agent("learning", fusion.learning_loop.run_learning_loop, KIND_LOOP),
    Agent("doctrine", ai.doctrine.run_doctrine_agent, KIND_LOOP),
]

# Task P1: the automatic execution path is retired. NEXUS places no orders and
# opens, fills and manages no position. These agents' files stay in place, but
# none of them may ever be registered again: main() refuses to start if one is.
#   paper-engine     fills paper signals (signals -> OPEN -> closed)
#   kernel-watchdog  KILL-file flatten, equity read and broker reconcile, all
#                    through the bridge (kill switch inert until P6)
#   basis            the S3 pod's sensor (broken; GC=F futures vs spot)
#   pod-agent        sweeps the pods and submits their intents to the router
#   position-engine  manages router-opened positions and closes them
RETIRED_AGENT_NAMES = frozenset(
    {"paper-engine", "kernel-watchdog", "basis", "pod-agent", "position-engine"}
)
# (module, qualified name) of each retired entry point. Matched against a
# registered target directly, and against the names a wrapper thunk calls, so
# a retired agent cannot come back under a new name or inside a lambda.
RETIRED_AGENT_TARGETS = frozenset(
    {
        ("exec_.paper_engine", "run_paper_engine"),
        ("risk.kernel", "Kernel.run_kernel_watchdog"),
        ("sensors.basis", "run_basis_agent"),
        ("exec_.pod_agent", "run_pod_agent"),
        ("exec_.position_engine", "run_position_engine"),
    }
)
_RETIRED_FUNCTION_NAMES = frozenset(qualname.rsplit(".", 1)[-1] for _, qualname in RETIRED_AGENT_TARGETS)


def retired_agents_in(agents: Iterable[Agent]) -> List[str]:
    """Names of the registry entries that are retired agents (empty when clean)."""
    found = []
    for agent in agents:
        target = getattr(agent.target, "__func__", agent.target)
        key = (getattr(target, "__module__", None), getattr(target, "__qualname__", None))
        code = getattr(target, "__code__", None)
        called = set(code.co_names) if code is not None else set()
        if (
            agent.name in RETIRED_AGENT_NAMES
            or key in RETIRED_AGENT_TARGETS
            or called & _RETIRED_FUNCTION_NAMES
        ):
            found.append(agent.name)
    return found


def refuse_retired_agents(agents: Iterable[Agent]) -> None:
    """Startup guard: one CRITICAL line and exit 1 if a retired agent is registered."""
    found = retired_agents_in(agents)
    if found:
        logger.critical(
            "refusing to start: retired agent(s) registered: %s — the execution path is "
            "retired (task P1) and must not be re-enabled",
            ", ".join(found),
        )
        raise SystemExit(1)

_RESTART_WINDOW_SECONDS = 3600.0

# Sensor freshness for the ops heartbeat: name -> where its age comes from. The
# names are the keys of ops_heartbeats.sensors and stay fixed (the Observatory
# reads them).
#   ("state", key)         Task FIX2: the sensor's own LAST SUCCESSFUL POLL, which
#                          it records in-process as
#                          STATE.market_data[key]["last_success_at"]. Used where
#                          no column moves with each poll: macro_observations.ts
#                          is an observation DATE (the age was null in every
#                          heartbeat), and econ_events.fetched_at only moves when
#                          a new event appears (68 h shown while polling every 4 h).
#                          Never succeeded since boot -> age since boot.
#   ("table", table, col)  the newest row of a table that moves with every poll.
HEARTBEAT_SENSORS = {
    "candles": ("table", "candles", "ts"),
    "state_vectors": ("table", "state_vectors", "ts"),
    "macro_observations": ("state", "macro"),
    "cot_reports": ("table", "cot_reports", "fetched_at"),
    "econ_events": ("state", "calendar"),
    "news_articles": ("state", "news"),
}


def rss_mb() -> Optional[float]:
    """
    This process's resident memory in MB. Current RSS from /proc/self/status
    (Linux, i.e. production). Elsewhere the stdlib only offers the PEAK
    (resource.ru_maxrss: KB on Linux, bytes on macOS). None if neither works.
    """
    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except OSError:
        pass
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
        return round(peak / divisor, 1)
    except Exception:
        return None


def later(a: Optional[datetime], b: Optional[datetime]) -> Optional[datetime]:
    """The later of two optional timestamps; None only when both are None."""
    if a is None:
        return b
    if b is None:
        return a
    return a if a >= b else b


def _last_market_update_at() -> Optional[datetime]:
    """
    When market data was last refreshed. data/gold_agent.py stamps
    STATE.last_analysis_ts (epoch seconds, despite the name) right before it
    publishes market_update. None when it has never run.
    """
    raw = getattr(STATE, "last_analysis_ts", None)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return datetime.fromtimestamp(raw, tz=timezone.utc)
    return None


def _query_one(cur, sql: str, params=()) -> Optional[tuple]:
    """
    One read inside the heartbeat transaction, isolated by a savepoint so a
    missing table or column yields None instead of aborting the transaction.
    """
    cur.execute("SAVEPOINT hb_read")
    try:
        cur.execute(sql, params)
        row = cur.fetchone()
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT hb_read")
        logger.debug("ops heartbeat: read failed: %s", sql, exc_info=True)
        return None
    cur.execute("RELEASE SAVEPOINT hb_read")
    return row


def _age_s(now: datetime, then: Optional[datetime]) -> Optional[int]:
    return int((now - then).total_seconds()) if isinstance(then, datetime) else None


def sensor_last_success(key: str) -> Optional[datetime]:
    """
    A sensor's own record of its last successful poll:
    STATE.market_data[key]["last_success_at"], an ISO string (or a datetime).
    None when the sensor has not succeeded since boot, or the record is absent
    or unreadable.
    """
    record = STATE.get_market_data(key)
    value = record.get("last_success_at") if isinstance(record, dict) else None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def sensor_success_age_s(now: datetime, key: str, boot_utc: datetime) -> Optional[int]:
    """Seconds since the sensor's last successful poll; since boot when it has
    not succeeded yet, so a sensor dead from startup still ages visibly."""
    return _age_s(now, sensor_last_success(key) or boot_utc)


def prune_heartbeats(cur, now: datetime) -> None:
    """Delete ops_heartbeats rows older than config.HEARTBEAT_RETENTION_DAYS."""
    cutoff = now - timedelta(days=config.HEARTBEAT_RETENTION_DAYS)
    cur.execute("DELETE FROM ops_heartbeats WHERE ts < %s", (cutoff,))
    logger.info("ops heartbeat: pruned %d rows older than %s", cur.rowcount, cutoff.isoformat())


def prune_agent_log(cur, now: datetime) -> None:
    """Delete agent_log rows older than config.AGENT_LOG_RETENTION_DAYS."""
    cutoff = now - timedelta(days=config.AGENT_LOG_RETENTION_DAYS)
    cur.execute("DELETE FROM agent_log WHERE ts < %s", (cutoff,))
    logger.info("agent log: pruned %d rows older than %s", cur.rowcount, cutoff.isoformat())


# --------------------------------------------------------------------------
# Agent action log (Task O2b). Every agent already narrates what it does
# through `logging`; AgentLogHandler copies each INFO+ record into agent_log
# so the Observatory can show it. No agent module changes, and no agent ever
# waits: emit() only redacts and enqueues; one writer thread does all I/O.
# --------------------------------------------------------------------------

# Logger-name prefix -> agent display name. A prefix matches the logger itself
# and its children ("pods" covers "pods.s1_fixfade"); the longest match wins.
# Anything unmatched is AGENT_OTHER.
AGENT_LOGGER_MAP: Dict[str, str] = {
    # Task A: every value is one of the 11 live agents (observatory/queries.py
    # lists exactly these), or "Supervisor". Nothing maps to a retired agent.
    "data.gold_agent": "Price feed",
    "sensors.fred": "Macro (FRED)",
    "sensors.positioning": "Positioning (COT)",
    "sensors.calendar_agent": "Calendar",
    "sensors.news": "News",
    "fusion.state_vector": "State vector",
    "fusion.regime": "Regime model",
    "fusion.rag": "Learning loop",  # embeds state vectors for the nightly learning job
    "fusion.learning_loop": "Learning loop",
    "ai.analysis": "Analyst",
    "ai.price_resolver": "Analyst",  # runs inside the analyst's cycle
    "ai.doctrine": "Doctrine",
    "risk.validator": "Analyst",  # runs inside the analyst's cycle
    "risk.sizing": "Analyst",  # runs inside the analyst's cycle
    "ops.telegram_bot": "Telegram",
    "backend": "Supervisor",
    # Built once at boot by the supervisor process; the agents that used them
    # are retired (Task P1). Their log lines are the supervisor's, not an agent's.
    "risk.stage": "Supervisor",
    "risk.kernel": "Supervisor",
    "exec_.router": "Supervisor",
    "data.mt5_bridge": "Supervisor",
}
AGENT_OTHER = "Other"

# Never copied: the database driver (the writer's own traffic would loop back)
# and HTTP / async plumbing, which narrates transport rather than agent
# actions. httpx2 is the logger the Anthropic SDK uses for each request.
AGENT_LOG_IGNORED_LOGGERS = ("psycopg2", "urllib3", "httpx", "httpx2", "httpcore", "asyncio")

# The supervisor's routine "heartbeat: alive=..." INFO line, every poll, duplicates
# ops_heartbeats (and would be most of the table). It is not copied. Any
# heartbeat line at WARNING or above is, as is every other supervisor record.
SUPERVISOR_ROUTINE_PREFIX = "heartbeat:"

# Environment values that must never reach the table (plus the password in
# DATABASE_URL). Each is replaced by "*" wherever it appears.
AGENT_LOG_SECRET_NAMES = (
    "ANTHROPIC_API_KEY", "FRED_API_KEY", "TELEGRAM_BOT_TOKEN", "HMAC_SECRET",
    # Task P1b: a Healthchecks.io ping URL is a credential too.
    "HC_PING_DESK", "HC_PING_BACKUP", "HC_PING_RESTORE", "HC_PING_REPORT",
)

_API_KEY_PARAM = re.compile(r"(?i)(\bapi_?key=)[^&\s'\"#]+")
_BOT_SEGMENT = re.compile(r"(/bot)\d+:[A-Za-z0-9_-]+")
_URL_PASSWORD = re.compile(r"(://[^/\s:@]+:)[^@\s/]+(@)")
# Characters dropped from the end of a pre-cut message (see _render): at least
# the longest secret, and enough for any api_key= or bot-token fragment.
_REDACTION_MARGIN = 64


def _prefix_match(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def agent_for_logger(name: str) -> str:
    """The agent a logger belongs to, by the longest matching prefix."""
    best: Optional[str] = None
    for prefix in AGENT_LOGGER_MAP:
        if _prefix_match(name, prefix) and (best is None or len(prefix) > len(best)):
            best = prefix
    return AGENT_LOGGER_MAP[best] if best is not None else AGENT_OTHER


def _database_passwords(url: Optional[str]) -> List[str]:
    """The password in a DSN or URL, decoded and as written (URLs may encode it)."""
    found: List[str] = []
    if not url:
        return found
    try:
        password = psycopg2.extensions.parse_dsn(url).get("password")
        if password:
            found.append(password)
    except Exception:
        pass
    try:
        raw = urlsplit(url).password
        if raw:
            found.extend({raw, unquote(raw)})
    except Exception:
        pass
    return found


def collect_secrets(env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Every non-empty secret value, longest first, from `env` and config."""
    env = os.environ if env is None else env
    values = set()
    for name in AGENT_LOG_SECRET_NAMES:
        for value in (env.get(name), getattr(config, name, None)):
            if value:
                values.add(str(value))
    for url in (env.get("DATABASE_URL"), config.DATABASE_URL):
        values.update(_database_passwords(url))
    return sorted(values, key=len, reverse=True)


def _stderr(text: str) -> None:
    """Report the log pipeline's own trouble without going through logging."""
    try:
        sys.stderr.write(f"agent_log: {text}\n")
        sys.stderr.flush()
    except Exception:
        pass


class AgentLogHandler(logging.Handler):
    """
    Copies INFO+ records into agent_log without ever slowing the caller.

    emit() redacts, caps and enqueues (bounded; when full the record is
    dropped and counted) and never raises. One writer thread, started with
    start_writer(), inserts at most one batch per tick on its own connection
    with a connect timeout and a statement timeout. A failed batch is dropped,
    reported on stderr, and the writer carries on.
    """

    def __init__(
        self,
        database_url: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        queue_max: Optional[int] = None,
        batch_max: Optional[int] = None,
        flush_seconds: Optional[float] = None,
    ) -> None:
        super().__init__(level=logging.INFO)
        self.database_url = config.DATABASE_URL if database_url is None else database_url
        self.secrets = collect_secrets(env)
        self.secret_max = max((len(s) for s in self.secrets), default=0)
        # SimpleQueue, not Queue: its put() is reentrant, so a record logged from
        # a signal handler (request_stop) that interrupts another put() on the
        # same thread cannot deadlock. The bound is enforced here, approximately.
        self.queue: "queue.SimpleQueue[Tuple[Any, ...]]" = queue.SimpleQueue()
        self.queue_max = config.AGENT_LOG_QUEUE_MAX if queue_max is None else queue_max
        self.batch_max = config.AGENT_LOG_BATCH_MAX if batch_max is None else batch_max
        self.flush_seconds = config.AGENT_LOG_FLUSH_SECONDS if flush_seconds is None else flush_seconds
        self.message_max = config.AGENT_LOG_MESSAGE_MAX

        self.dropped = 0          # queue full (counted under the handler lock)
        self.emit_errors = 0      # a record that could not even be rendered
        self.routine_skipped = 0  # supervisor heartbeat lines (see SUPERVISOR_ROUTINE_PREFIX)
        self.written = 0          # writer thread only
        self.failed_batches = 0   # writer thread only
        self.lost_in_failures = 0

        self._reported = (0, 0)
        self._writer: Optional[threading.Thread] = None
        self._writer_ident: Optional[int] = None
        self._stop = threading.Event()
        self._conn = None

    # -- the hot path (runs on the agent's own thread) ------------------------

    def redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "*")
        text = _API_KEY_PARAM.sub(r"\1*", text)
        text = _BOT_SEGMENT.sub(r"\1*", text)
        return _URL_PASSWORD.sub(r"\1*\2", text)

    def _render(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            try:
                detail = str(exc)
            except Exception:
                detail = "<unprintable>"
            # Type and message only: a traceback can carry locals and paths.
            message = f"{message} | {type(exc).__name__}: {detail}"
        # Postgres text cannot hold NUL; one such record would sink its batch.
        message = message.replace("\x00", "\\0")
        # Bound the redaction work on huge messages. A secret (or api_key= /
        # bot-token value) cut by this pre-cut is a fragment the redaction
        # cannot recognise, and earlier redactions shorten the text and would
        # pull that fragment into the kept part, so when the pre-cut bit, the
        # last `margin` characters after redaction are discarded.
        margin = max(self.secret_max, _REDACTION_MARGIN)
        cut = message[: self.message_max + margin]
        redacted = self.redact(cut)
        if len(cut) < len(message):
            redacted = redacted[: max(0, len(redacted) - margin)]
        return redacted[: self.message_max]

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.levelno < self.level:  # the logger checks this too; handle() alone does not
                return
            if self._writer_ident is not None and record.thread == self._writer_ident:
                return
            if any(_prefix_match(record.name, p) for p in AGENT_LOG_IGNORED_LOGGERS):
                return
            agent = agent_for_logger(record.name)
            if (
                agent == "Supervisor"
                and record.levelno < logging.WARNING
                and isinstance(record.msg, str)
                and record.msg.startswith(SUPERVISOR_ROUTINE_PREFIX)
            ):
                self.routine_skipped += 1
                return
            row = (
                datetime.fromtimestamp(record.created, tz=timezone.utc),
                agent,
                record.name,
                record.levelname,
                self._render(record),
                record.threadName,
            )
            if self.queue.qsize() >= self.queue_max:
                self.dropped += 1
            else:
                self.queue.put_nowait(row)
        except Exception:
            self.emit_errors += 1  # never raise into the agent that logged

    # -- the writer (its own thread, its own connection) -----------------------

    def _connection(self):
        if self._conn is None or self._conn.closed:
            self._conn = psycopg2.connect(
                self.database_url,
                connect_timeout=config.AGENT_LOG_CONNECT_TIMEOUT_S,
                options=f"-c statement_timeout={int(config.AGENT_LOG_STATEMENT_TIMEOUT_MS)}",
                application_name="nexus-agent-log",
                # statement_timeout is enforced by the server; a dead peer is
                # caught on this side by TCP keepalives and the user timeout.
                keepalives=1,
                keepalives_idle=10,
                keepalives_interval=5,
                keepalives_count=3,
                tcp_user_timeout=int(config.AGENT_LOG_STATEMENT_TIMEOUT_MS) + 5000,
            )
        return self._conn

    def _drop_connection(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def flush_once(self) -> int:
        """Insert up to batch_max queued rows. Returns rows written; never raises."""
        batch = []
        while len(batch) < self.batch_max:
            try:
                batch.append(self.queue.get_nowait())
            except queue.Empty:
                break
        if not batch:
            return 0
        try:
            conn = self._connection()
            with conn.cursor() as cur:
                psycopg2.extras.execute_values(
                    cur,
                    "INSERT INTO agent_log (ts, agent, logger, level, message, thread) VALUES %s",
                    batch,
                    page_size=self.batch_max,
                )
            conn.commit()
        except Exception as exc:
            self.failed_batches += 1
            self.lost_in_failures += len(batch)
            self._drop_connection()
            _stderr(f"dropped a batch of {len(batch)} rows: {type(exc).__name__}: {self.redact(str(exc))[:300]}")
            return 0
        self.written += len(batch)
        return len(batch)

    def _report_drops(self) -> None:
        """One stderr line per tick in which records were dropped before queueing."""
        lost = (self.dropped, self.emit_errors)
        if lost != self._reported:
            _stderr(f"queue full or unrenderable: {self.dropped} dropped, {self.emit_errors} render errors so far")
            self._reported = lost

    def _run_writer(self) -> None:
        self._writer_ident = threading.get_ident()
        while not self._stop.is_set():
            try:
                self.flush_once()
                self._report_drops()
            except Exception as exc:  # flush_once already guards; belt and braces
                _stderr(f"writer error: {type(exc).__name__}")
            self._stop.wait(self.flush_seconds)
        # Final drain, bounded: at most one queue's worth.
        for _ in range(self.queue_max // max(1, self.batch_max) + 1):
            if not self.flush_once():
                break
        self._drop_connection()

    def start_writer(self) -> None:
        if self._writer is not None:
            return
        self._writer = threading.Thread(target=self._run_writer, name="nexus-agent-log", daemon=True)
        self._writer.start()

    def stats(self) -> Dict[str, int]:
        return {
            "queued": self.queue.qsize(),
            "dropped": self.dropped,
            "emit_errors": self.emit_errors,
            "routine_skipped": self.routine_skipped,
            "written": self.written,
            "failed_batches": self.failed_batches,
            "lost_in_failures": self.lost_in_failures,
        }

    def close(self) -> None:
        self._stop.set()
        writer = self._writer
        if writer is not None and writer.is_alive() and writer.ident != threading.get_ident():
            writer.join(timeout=config.AGENT_LOG_CONNECT_TIMEOUT_S + 5)
        super().close()


def attach_agent_log() -> AgentLogHandler:
    """Attach the agent-log handler to the root logger. Called by main() only."""
    handler = AgentLogHandler()
    logging.getLogger().addHandler(handler)
    return handler


def detach_agent_log(handler: AgentLogHandler) -> None:
    """Remove the handler and let its writer flush what is queued."""
    logging.getLogger().removeHandler(handler)
    handler.close()


def configure_logging() -> None:
    """INFO to stderr, with the thread name — the only way to read this log."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)


# --------------------------------------------------------------------------
# Execution stack. Built ONCE at boot, before any agent thread exists, so that
# Ring 0 is live before anything can ask it for permission. The accessors are
# read-only views; there is no setter and nothing rebuilds these at runtime.
# --------------------------------------------------------------------------

_BRIDGE = None
_KERNEL = None
_ROUTER = None


def build_execution_stack():
    """Construct bridge -> kernel -> router, in that order of dependency."""
    global _BRIDGE, _KERNEL, _ROUTER
    _BRIDGE = data.mt5_bridge.make_bridge()
    _KERNEL = exec_.router.build_kernel(_BRIDGE)
    _ROUTER = exec_.router.Router(_BRIDGE, _KERNEL)
    logger.info(
        "execution stack ready: bridge=%s kernel=%s router=%s",
        type(_BRIDGE).__name__, type(_KERNEL).__name__, type(_ROUTER).__name__,
    )

    # Task 23: hand the doctrine a way to read pod performance. The dependency
    # is inverted deliberately — ai/ never imports fusion/, so the doctrine
    # keeps working if the learning loop is broken or absent. A provider that
    # raises degrades the prompt to "no pod history" and nothing more.
    ai.doctrine.set_pod_stats_provider(fusion.learning_loop.pod_stats_snapshot_from_pool)
    logger.info("doctrine: pod stats provider wired to the learning loop")

    return _ROUTER


def get_bridge():
    return _BRIDGE


def get_kernel():
    """The process's single Kernel. None until build_execution_stack() runs."""
    if _KERNEL is None:
        raise RuntimeError("execution stack not built; call build_execution_stack() first")
    return _KERNEL


def get_router():
    """Accessor for Task 21's position engine. Nothing calls submit() yet."""
    return _ROUTER


def desk_database_answers() -> bool:
    """True when the database answers SELECT 1 within DESK_PING_DB_TIMEOUT_MS. Never raises."""
    try:
        with database.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = %s", (int(config.DESK_PING_DB_TIMEOUT_MS),))
                cur.execute("SELECT 1")
                return cur.fetchone() == (1,)
    except Exception:
        return False


def boot_database() -> List[str]:
    """
    Verify the database is reachable and bring the schema up to date, before
    a single agent starts.

    A brain with no memory must not pretend to run: if either step fails the
    process exits 1 rather than starting agents whose every write would fail.
    """
    try:
        database.init()
    except Exception as exc:
        logger.critical("database unreachable at boot: %s", exc)
        logger.critical("refusing to start without a database — exiting")
        raise SystemExit(1)

    try:
        applied = database.run_migrations()
    except Exception as exc:
        logger.critical("migrations failed at boot: %s", exc)
        logger.critical("refusing to start on an unknown schema — exiting")
        raise SystemExit(1)

    if applied:
        logger.info("migrations applied: %s", ", ".join(applied))
    else:
        logger.info("migrations: schema already up to date")
    return applied


class Supervisor:
    """
    Owns the agent threads. Deliberately synchronous and poll-based: one
    `poll_once()` pass is a complete, testable unit of supervision, and the
    run loop is nothing more than that pass on a timer.
    """

    def __init__(
        self,
        agents: Optional[Iterable[Agent]] = None,
        poll_seconds: Optional[float] = None,
        max_restarts_per_hour: Optional[int] = None,
        heartbeat_telegram_hours: Optional[float] = None,
        ops_heartbeat: bool = False,
        desk_ping_url: Optional[str] = None,
        desk_ping_seconds: Optional[float] = None,
    ) -> None:
        """
        `ops_heartbeat` turns on the per-poll ops_heartbeats row and the
        model-silence alert. main() turns it on; constructing a Supervisor
        elsewhere (the supervision tests) writes nothing to the database.
        """
        self.agents: List[Agent] = list(AGENTS if agents is None else agents)
        for agent in self.agents:
            if agent.kind not in _KINDS:
                raise ValueError(
                    f"agent {agent.name!r} has kind {agent.kind!r}; expected one of {_KINDS}"
                )

        self.poll_seconds = (
            config.SUPERVISOR_POLL_SECONDS if poll_seconds is None else poll_seconds
        )
        self.max_restarts_per_hour = (
            config.MAX_RESTARTS_PER_HOUR
            if max_restarts_per_hour is None
            else max_restarts_per_hour
        )
        hours = (
            config.HEARTBEAT_TELEGRAM_HOURS
            if heartbeat_telegram_hours is None
            else heartbeat_telegram_hours
        )
        self.heartbeat_telegram_seconds = float(hours) * 3600.0

        self.stop_event = threading.Event()
        self.given_up: set = set()
        self._threads: Dict[str, threading.Thread] = {}
        self._restarts: Dict[str, Deque[float]] = {a.name: deque() for a in self.agents}
        # Boot does not count as a heartbeat send: the first Telegram summary
        # is due one full interval after start, so restarting the process is
        # not a way to spam the operator.
        self._last_telegram = time.monotonic()

        # Ops heartbeat (Task O1). State below is touched only by the single
        # heartbeat thread (at most one runs at a time).
        self.ops_heartbeat = ops_heartbeat
        self._ops_thread: Optional[threading.Thread] = None
        self._boot_utc = datetime.now(timezone.utc)
        self._last_prune_day: Optional[date] = None
        self._model_silent = False
        self._silence_alert_at: Optional[datetime] = None

        # Desk-alive ping (Task P1b). Off unless a URL is given; main() passes
        # config.HC_PING_DESK. The URL is never logged.
        self.desk_ping_url = desk_ping_url or None
        self.desk_ping_seconds = float(
            config.DESK_PING_SECONDS if desk_ping_seconds is None else desk_ping_seconds
        )
        self._desk_thread: Optional[threading.Thread] = None
        self._desk_last_attempt: Optional[float] = None
        self._desk_fail_logged_at: Optional[float] = None
        self._desk_failing = False
        self._clock: Callable[[], float] = time.monotonic  # injectable for tests

    # -- thread plumbing ---------------------------------------------------

    def _run_agent(self, agent: Agent) -> None:
        try:
            agent.target()
        except Exception:
            # The traceback belongs here, at the point of death. The poll pass
            # only sees "not alive" and cannot say why.
            logger.exception("agent %s raised", agent.name)
            return

        if agent.kind == KIND_SUBSCRIBER:
            logger.info(
                "agent %s registered (subscriptions active; thread exiting normally)",
                agent.name,
            )
        else:
            logger.error("agent %s returned unexpectedly — loop agents must not return", agent.name)

    def _spawn(self, agent: Agent) -> threading.Thread:
        thread = threading.Thread(
            target=self._run_agent,
            args=(agent,),
            name=f"nexus-{agent.name}",
            daemon=True,
        )
        self._threads[agent.name] = thread
        thread.start()
        # Task A: one line per (re)start, which nexus-ops deploy lists back.
        logger.info("agent %s started (%s)", agent.name, agent.kind)
        return thread

    def start_all(self) -> None:
        logger.info("starting %d agents", len(self.agents))
        for agent in self.agents:
            self._spawn(agent)
            logger.info("agent %s started (kind=%s)", agent.name, agent.kind)

    def threads(self) -> Dict[str, threading.Thread]:
        return dict(self._threads)

    def join_all(self, timeout: float = 5.0) -> None:
        """Wait for currently-running threads to finish. For shutdown and tests."""
        for thread in list(self._threads.values()):
            thread.join(timeout=timeout)

    # -- restart budget ----------------------------------------------------

    def _budget_allows(self, name: str) -> bool:
        """True if `name` may be restarted now; consumes one slot when it is."""
        now = time.monotonic()
        history = self._restarts[name]
        while history and now - history[0] > _RESTART_WINDOW_SECONDS:
            history.popleft()
        if len(history) >= self.max_restarts_per_hour:
            return False
        history.append(now)
        return True

    def _give_up(self, agent: Agent) -> None:
        self.given_up.add(agent.name)
        logger.critical(
            "agent %s exceeded %d restarts in an hour — giving up; it will NOT run again "
            "until the process is restarted",
            agent.name,
            self.max_restarts_per_hour,
        )
        self._notify(
            f"🚨 NEXUS: agent '{agent.name}' failed {self.max_restarts_per_hour} times "
            f"in an hour and has been abandoned. Manual restart required."
        )

    def _notify(self, text: str) -> None:
        """Best-effort Telegram. A dead alert channel must never kill the supervisor."""
        try:
            send_alert(text)
        except Exception:
            logger.warning("send_alert failed", exc_info=True)

    # -- supervision -------------------------------------------------------

    def counts(self) -> Dict[str, int]:
        alive = registered = dead = 0
        for agent in self.agents:
            thread = self._threads.get(agent.name)
            if thread is not None and thread.is_alive():
                alive += 1
            elif agent.kind == KIND_SUBSCRIBER:
                registered += 1
            else:
                dead += 1
        return {"alive": alive, "registered": registered, "dead": dead}

    def poll_once(self) -> Dict[str, int]:
        """
        One supervision pass: restart what should be running, then report.
        Counts are taken after the restart pass so the heartbeat describes the
        state the supervisor just left things in, not the state it found.
        """
        for agent in self.agents:
            if agent.name in self.given_up:
                continue
            thread = self._threads.get(agent.name)
            if thread is not None and thread.is_alive():
                continue
            if agent.kind == KIND_SUBSCRIBER:
                # Terminal and correct. Nothing to do, ever.
                continue

            if not self._budget_allows(agent.name):
                self._give_up(agent)
                continue

            logger.error(
                "agent %s is not alive — restarting (%d/%d within the hour)",
                agent.name,
                len(self._restarts[agent.name]),
                self.max_restarts_per_hour,
            )
            self._spawn(agent)

        counts = self.counts()
        logger.info(
            "heartbeat: alive=%d registered=%d dead=%d (of %d agents)",
            counts["alive"],
            counts["registered"],
            counts["dead"],
            len(self.agents),
        )
        self._maybe_telegram_heartbeat(counts)
        self._start_ops_heartbeat(counts)
        self._maybe_desk_ping(counts)
        return counts

    # -- desk-alive ping (Task P1b) -------------------------------------------

    def desk_healthy(self, counts: Dict[str, int]) -> bool:
        """Every agent alive or registered, and none abandoned."""
        return counts.get("dead", 1) == 0 and not self.given_up

    def _maybe_desk_ping(self, counts: Dict[str, int]) -> None:
        """
        At most one ping attempt per desk_ping_seconds, only while healthy. An
        unhealthy desk stays SILENT, so Healthchecks.io emails the operator when
        the grace runs out. Fire-and-forget on a daemon thread: neither the
        database probe nor the HTTP call can delay this loop, and a previous
        attempt still in flight means this poll's is skipped.
        """
        if not self.desk_ping_url or not self.desk_healthy(counts):
            return
        try:
            now = self._clock()
            if self._desk_last_attempt is not None and now - self._desk_last_attempt < self.desk_ping_seconds:
                return
            previous = self._desk_thread
            if previous is not None and previous.is_alive():
                return
            self._desk_last_attempt = now
            thread = threading.Thread(target=self._desk_ping_once, name="nexus-desk-ping", daemon=True)
            self._desk_thread = thread
            thread.start()
        except Exception:
            logger.error("desk ping: could not start the ping thread", exc_info=True)

    def wait_desk_ping(self, timeout: float = 15.0) -> None:
        """Join the in-flight desk ping, if any. For tests."""
        thread = self._desk_thread
        if thread is not None:
            thread.join(timeout=timeout)

    def _desk_ping_once(self) -> Optional[bool]:
        """One attempt: probe the database, then ping. Returns None when it stayed silent. Never raises."""
        try:
            if not desk_database_answers():
                return None  # silent on purpose; the ops heartbeat logs the database failure
            ok, how = healthchecks.ping(self.desk_ping_url, timeout=config.HEALTHCHECK_TIMEOUT_SECONDS)
        except Exception as exc:
            ok, how = False, type(exc).__name__
        if ok:
            if self._desk_failing:
                logger.info("desk ping: delivered again (%s)", how)
            self._desk_failing = False
            return True
        self._desk_failing = True
        now = self._clock()
        if self._desk_fail_logged_at is None or now - self._desk_fail_logged_at >= config.DESK_PING_FAIL_LOG_SECONDS:
            self._desk_fail_logged_at = now
            logger.warning("desk ping: not delivered (%s); repeats are logged at most once an hour", how)
        return False

    # -- ops heartbeat (Task O1) ---------------------------------------------

    def _start_ops_heartbeat(self, counts: Dict[str, int]) -> None:
        """
        Fire-and-forget: the heartbeat runs on its own daemon thread, so a
        slow or hung database can never delay this loop (INVARIANT 6). If the
        previous heartbeat is still running, this poll's is skipped rather
        than piling up threads.
        """
        if not self.ops_heartbeat:
            return
        try:
            previous = self._ops_thread
            if previous is not None and previous.is_alive():
                logger.warning("ops heartbeat: previous write still running; skipping this poll")
                return
            thread = threading.Thread(
                target=self._ops_heartbeat,
                args=(dict(counts),),
                name="nexus-ops-heartbeat",
                daemon=True,
            )
            self._ops_thread = thread
            thread.start()
        except Exception:
            logger.error("ops heartbeat: could not start the heartbeat thread", exc_info=True)

    def wait_ops_heartbeat(self, timeout: float = 5.0) -> None:
        """Join the in-flight heartbeat thread, if any. For shutdown and tests."""
        thread = self._ops_thread
        if thread is not None:
            thread.join(timeout=timeout)

    def _ops_heartbeat(self, counts: Dict[str, int], now: Optional[datetime] = None) -> Optional[int]:
        """
        Write one ops_heartbeats row, prune once per UTC day, then check for
        model silence. Returns the new row id, or None when the write failed.
        Never raises.
        """
        now = now or datetime.now(timezone.utc)
        model_ok_at = getattr(STATE, "last_model_success_at", None)
        model_ok_known = False  # True once the doctrines side has been read
        row_id = None
        try:
            with database.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SET LOCAL statement_timeout = %s",
                        (int(config.HEARTBEAT_STATEMENT_TIMEOUT_MS),),
                    )
                    fable = _query_one(
                        cur, "SELECT max(ts) FROM doctrines WHERE source = 'FABLE'"
                    )
                    if fable is not None:
                        model_ok_at = later(model_ok_at, fable[0])
                        model_ok_known = True

                    newest = _query_one(
                        cur, "SELECT ts, bias, source FROM doctrines ORDER BY ts DESC LIMIT 1"
                    )
                    doctrine_ts, doctrine_bias, doctrine_source = newest or (None, None, None)

                    sensors: Dict[str, Optional[int]] = {}
                    for name, source in HEARTBEAT_SENSORS.items():
                        if source[0] == "state":
                            sensors[name] = sensor_success_age_s(now, source[1], self._boot_utc)
                            continue
                        _kind, table, column = source
                        # Identifiers come from the constant map above, never input.
                        freshest = _query_one(cur, f"SELECT max({column}) FROM {table}")
                        sensors[name] = _age_s(now, freshest[0] if freshest else None)

                    cur.execute(
                        """
                        INSERT INTO ops_heartbeats
                            (ts, stage, alive, registered, dead, rss_mb,
                             last_market_update_at, model_ok_at, doctrine_bias,
                             doctrine_source, doctrine_age_s, budget_today_usd, sensors)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                        RETURNING id
                        """,
                        (
                            now,
                            get_stage().value,
                            counts.get("alive"),
                            counts.get("registered"),
                            counts.get("dead"),
                            rss_mb(),
                            _last_market_update_at(),
                            model_ok_at,
                            doctrine_bias,
                            doctrine_source,
                            _age_s(now, doctrine_ts),
                            float(getattr(STATE, "budget_spent_today", 0.0) or 0.0),
                            json.dumps(sensors),
                        ),
                    )
                    row_id = cur.fetchone()[0]

                    if self._last_prune_day != now.date():
                        # Claimed before running: a failing prune is retried
                        # tomorrow, not every 30 seconds.
                        self._last_prune_day = now.date()
                        cur.execute("SAVEPOINT hb_prune")
                        try:
                            prune_heartbeats(cur, now)
                        except Exception:
                            cur.execute("ROLLBACK TO SAVEPOINT hb_prune")
                            logger.error("ops heartbeat: prune failed", exc_info=True)
                        cur.execute("SAVEPOINT al_prune")
                        try:
                            prune_agent_log(cur, now)
                        except Exception:
                            cur.execute("ROLLBACK TO SAVEPOINT al_prune")
                            logger.error("agent log: prune failed", exc_info=True)
        except Exception:
            row_id = None
            logger.error("ops heartbeat: write failed; supervision continues", exc_info=True)

        if not model_ok_known:
            # Half the evidence is missing: an in-process timestamp alone
            # would raise false "AI dead" alarms while the doctrine gate keeps
            # the analyst quiet. No guess; the next poll tries again.
            logger.warning("ops heartbeat: model_ok_at unknown (doctrines unreadable); silence check skipped")
            return row_id
        try:
            self._check_model_silence(model_ok_at, now)
        except Exception:
            logger.error("ops heartbeat: model-silence check failed", exc_info=True)
        return row_id

    def _check_model_silence(self, model_ok_at: Optional[datetime], now: datetime) -> None:
        """
        Alert once when no AI call has succeeded for MODEL_SILENCE_ALERT_MINUTES
        (measured from boot while there has never been one), repeat at most
        once per that interval, and send one recovery message when it clears.
        """
        threshold = timedelta(minutes=config.MODEL_SILENCE_ALERT_MINUTES)
        reference = model_ok_at if model_ok_at is not None else self._boot_utc
        silence = now - reference
        if silence > threshold:
            if self._silence_alert_at is None or now - self._silence_alert_at >= threshold:
                self._silence_alert_at = now
                self._model_silent = True
                minutes = int(silence.total_seconds() // 60)
                self._notify(
                    f"NEXUS: no successful AI call for {minutes}m - check Anthropic credits/API"
                )
            return
        if self._model_silent:
            self._notify(
                "NEXUS: AI calls recovered - last successful call "
                f"{model_ok_at.strftime('%Y-%m-%d %H:%M UTC')}"
            )
        self._model_silent = False
        self._silence_alert_at = None

    def _maybe_telegram_heartbeat(self, counts: Dict[str, int]) -> None:
        if self.heartbeat_telegram_seconds <= 0:
            return
        now = time.monotonic()
        if now - self._last_telegram < self.heartbeat_telegram_seconds:
            return
        self._last_telegram = now
        try:
            summary = build_status_text()
        except Exception:
            logger.warning("heartbeat: build_status_text failed", exc_info=True)
            summary = "NEXUS status unavailable"
        self._notify(
            f"{summary}\n"
            f"agents: {counts['alive']} alive / {counts['registered']} registered / "
            f"{counts['dead']} dead"
        )

    # -- lifecycle ---------------------------------------------------------

    def request_stop(self, signum=None, frame=None) -> None:
        """SIGINT/SIGTERM handler. Must stay trivial — it runs in a signal context."""
        name = signal.Signals(signum).name if signum is not None else "request"
        logger.info("%s received — shutting down", name)
        self.stop_event.set()

    def run(self) -> None:
        """Poll until stopped. Daemon threads die with the process."""
        while not self.stop_event.is_set():
            self.poll_once()
            if self.stop_event.wait(self.poll_seconds):
                break
        logger.info("supervisor loop stopped")


def main() -> int:
    configure_logging()
    # Task P1: before anything is touched — no database, no bridge, no thread.
    refuse_retired_agents(AGENTS)
    # Records queue from the first line; the writer starts once boot has
    # proved the database and applied migrations (agent_log exists).
    agent_log = attach_agent_log()
    try:
        # INVARIANT 1: read once, log, never write.
        logger.info("NEXUS starting - stage=%s", get_stage().value)

        boot_database()
        agent_log.start_writer()
        # Ring 0 exists before any agent does.
        build_execution_stack()

        if config.HC_PING_DESK:
            logger.info("healthchecks: desk-alive ping on (every %ds while healthy)", config.DESK_PING_SECONDS)
        else:
            logger.info("healthchecks: HC_PING_DESK not set; no desk-alive ping")
        supervisor = Supervisor(ops_heartbeat=True, desk_ping_url=config.HC_PING_DESK)
        signal.signal(signal.SIGINT, supervisor.request_stop)
        signal.signal(signal.SIGTERM, supervisor.request_stop)

        supervisor.start_all()
        supervisor.run()

        # Agents hold no unflushed state — every DB write is per-cycle and already
        # committed — so there is nothing to drain here.
        logger.info("shutdown complete")
        return 0
    finally:
        detach_agent_log(agent_log)  # flushes what is still queued


if __name__ == "__main__":
    raise SystemExit(main())

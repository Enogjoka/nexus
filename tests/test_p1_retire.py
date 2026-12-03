"""
Task P1: the automatic execution path is retired.

  * the registry holds no retired agent, and backend.main() refuses to start
    (one CRITICAL line, exit 1, before the database is touched) if one is added
    back — under its own name, under another name, or inside a wrapper thunk;
  * preflight still passes with the new agent set;
  * the conftest guard refuses any database other than nexus_dev;
  * with COMEX off, every reader of comex_coverage handles None.
"""
import logging
import os
import subprocess
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest

import backend
import config
from core import database

REPO_ROOT = Path(__file__).resolve().parents[1]
RETIRED = ("paper-engine", "kernel-watchdog", "basis", "pod-agent", "position-engine")
RETIRED_FILES = (
    "exec_/paper_engine.py",
    "risk/kernel.py",
    "sensors/basis.py",
    "exec_/pod_agent.py",
    "exec_/position_engine.py",
)

requires_db = pytest.mark.skipif(not config.DATABASE_URL, reason="DATABASE_URL not set")


# ---------------------------------------------------------------------------
# registry + startup guard
# ---------------------------------------------------------------------------


def test_registry_contains_no_retired_agent():
    names = [a.name for a in backend.AGENTS]
    assert not set(names) & set(RETIRED)
    assert backend.retired_agents_in(backend.AGENTS) == []
    assert set(RETIRED) == backend.RETIRED_AGENT_NAMES


def test_retired_agent_files_are_left_in_place():
    for rel in RETIRED_FILES:
        assert (REPO_ROOT / rel).is_file(), rel


def test_backend_no_longer_imports_the_retired_modules():
    source = (REPO_ROOT / "backend.py").read_text()
    for module in ("exec_.paper_engine", "exec_.pod_agent", "exec_.position_engine", "sensors.basis"):
        assert f"import {module}\n" not in source


def _retired_variants():
    import exec_.paper_engine
    import exec_.pod_agent
    import exec_.position_engine
    import risk.kernel
    import sensors.basis

    K = backend.KIND_LOOP
    S = backend.KIND_SUBSCRIBER
    return [
        # the original registry entries, verbatim
        backend.Agent("paper-engine", exec_.paper_engine.run_paper_engine, S),
        backend.Agent("kernel-watchdog", lambda: backend.get_kernel().run_kernel_watchdog(), K),
        backend.Agent("basis", sensors.basis.run_basis_agent, K),
        backend.Agent("pod-agent", lambda: exec_.pod_agent.run_pod_agent(backend.get_router()), S),
        backend.Agent("position-engine", lambda: exec_.position_engine.run_position_engine(backend.get_router()), S),
        # renamed: caught by the target itself
        backend.Agent("fills", exec_.paper_engine.run_paper_engine, S),
        backend.Agent("spread", sensors.basis.run_basis_agent, K),
        backend.Agent("ring0", risk.kernel.Kernel.run_kernel_watchdog, K),
        # renamed AND wrapped: caught by what the thunk calls
        backend.Agent("pods", lambda: exec_.pod_agent.run_pod_agent(None), S),
        backend.Agent("manager", lambda: exec_.position_engine.run_position_engine(None), S),
        backend.Agent("watch", lambda: backend.get_kernel().run_kernel_watchdog(), K),
    ]


@pytest.mark.parametrize("index", range(11))
def test_retired_agents_in_detects_every_variant(index):
    agent = _retired_variants()[index]
    assert backend.retired_agents_in(list(backend.AGENTS) + [agent]) == [agent.name]


def test_startup_guard_fires_when_a_retired_agent_is_registered(monkeypatch, caplog):
    import exec_.pod_agent

    touched = []
    monkeypatch.setattr(backend, "configure_logging", lambda: None)
    monkeypatch.setattr(backend, "attach_agent_log", lambda: touched.append("agent_log"))
    monkeypatch.setattr(backend, "boot_database", lambda: touched.append("database"))
    monkeypatch.setattr(backend, "build_execution_stack", lambda: touched.append("execution stack"))
    monkeypatch.setattr(
        backend,
        "AGENTS",
        list(backend.AGENTS) + [
            backend.Agent("pod-agent", lambda: exec_.pod_agent.run_pod_agent(backend.get_router()), backend.KIND_SUBSCRIBER)
        ],
    )
    caplog.set_level(logging.DEBUG, logger="backend")

    with pytest.raises(SystemExit) as exc:
        backend.main()

    assert exc.value.code == 1
    assert touched == []  # refused before the database, the bridge or the log writer
    critical = [r for r in caplog.records if r.name == "backend" and r.levelno >= logging.CRITICAL]
    assert len(critical) == 1
    line = critical[0].getMessage()
    assert "\n" not in line
    assert "refusing to start" in line and "pod-agent" in line


def test_startup_guard_is_silent_for_the_clean_registry(caplog):
    caplog.set_level(logging.DEBUG, logger="backend")
    backend.refuse_retired_agents(backend.AGENTS)  # does not raise
    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------

_PREFLIGHT_DRIVER = textwrap.dedent(
    """
    import importlib.util, sys
    spec = importlib.util.spec_from_file_location("preflight", sys.argv[1])
    p = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(p)
    r = p.Report()
    cfg = p.import_config(r)
    p.check_python(r, cfg)
    p.check_source_compiles(r)
    p.check_stage(r, cfg)
    p.check_packages(r)
    p.check_database(r)
    print(p.Report.render(r))
    sys.exit(1 if r.failed else 0)
    """
)


@requires_db
def test_preflight_passes_with_the_new_agent_set():
    """
    The checks that judge the code and the database (machine checks — service
    user, .env file mode, disk, secret keys — are the server's business). In a
    subprocess: preflight sets sys.dont_write_bytecode process-wide.
    """
    env = dict(os.environ, DATABASE_URL=config.DATABASE_URL)
    result = subprocess.run(
        [sys.executable, "-c", _PREFLIGHT_DRIVER, str(REPO_ROOT / "ops/deploy/preflight.py")],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PREFLIGHT PASSED" in result.stdout
    assert "source compiles" in result.stdout and "db=nexus_dev" in result.stdout


# ---------------------------------------------------------------------------
# the conftest database guard
# ---------------------------------------------------------------------------


class _FakeConn:
    def __init__(self, name):
        self.name = name
        self.closed = False

    def cursor(self):
        conn = self

        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, query):
                assert query == "SELECT current_database()"

            def fetchone(self):
                return (conn.name,)

        return _Cur()

    def close(self):
        self.closed = True


def _connect_to(name, seen=None):
    def connect(dsn, connect_timeout=None):
        assert connect_timeout is not None  # INVARIANT 6
        conn = _FakeConn(name)
        if seen is not None:
            seen.append(conn)
        return conn

    return connect


@pytest.mark.parametrize("name", ["nexus", "nexus_prodcopy", "nexus_prodcopy_1113", "nexus_dev2", "NEXUS_DEV", "postgres", "nexus_test"])
def test_conftest_guard_refuses_a_non_nexus_dev_name(name):
    from tests.conftest import database_guard_failure

    seen = []
    failure = database_guard_failure("postgresql:///nexus_dev", connect=_connect_to(name, seen))
    assert failure is not None and repr(name) in failure
    assert seen and seen[0].closed


def test_conftest_guard_accepts_exactly_nexus_dev():
    from tests.conftest import database_guard_failure

    assert database_guard_failure("postgresql:///whatever", connect=_connect_to("nexus_dev")) is None


def test_conftest_guard_refuses_unset_and_unreachable_without_leaking_the_dsn():
    from tests.conftest import database_guard_failure

    assert "not set" in database_guard_failure(None)
    assert "not set" in database_guard_failure("")

    def refuse(dsn, connect_timeout=None):
        raise RuntimeError(f"could not connect: {dsn}")

    dsn = "postgresql://nexus:p1SECRETpass@db.example:5432/nexus_dev"
    failure = database_guard_failure(dsn, connect=refuse)
    assert failure is not None and "RuntimeError" in failure
    assert "p1SECRETpass" not in failure and "db.example" not in failure


def test_probe_for_the_guard_subprocess():
    """Collected by the subprocess runs below; does nothing on its own."""


def _run_guarded_pytest(env):
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "tests/test_p1_retire.py::test_probe_for_the_guard_subprocess"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )


def test_pytest_exits_when_database_url_is_unset():
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    result = _run_guarded_pytest(env)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "REFUSED" in result.stdout + result.stderr
    assert "1 passed" not in result.stdout


def test_pytest_exits_when_the_database_is_not_nexus_dev():
    # A database that does not exist: the guard cannot confirm nexus_dev and
    # refuses. (No test ever connects to a real non-dev database.)
    env = dict(os.environ, DATABASE_URL="postgresql:///nexus_dev_p1_absent")
    result = _run_guarded_pytest(env)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "REFUSED" in result.stdout + result.stderr


@requires_db
def test_pytest_runs_under_nexus_dev():
    result = _run_guarded_pytest(dict(os.environ, DATABASE_URL=config.DATABASE_URL))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


# ---------------------------------------------------------------------------
# COMEX off: every reader of comex_coverage handles None (no forward-fill)
# ---------------------------------------------------------------------------

_NOW = datetime(2099, 9, 9, 9, 30, tzinfo=timezone.utc)


def _state(positioning):
    return {
        "1h": {"price": 4100.0, "regime": "TREND_UP", "indicators": {"atr14": 5.0, "rsi14": 55.0}},
        "4h": {"price": 4100.0, "regime": "TREND_UP", "indicators": {"atr14": 8.0, "rsi14": 52.0}},
        "1d": {"price": 4100.0, "regime": "RANGE", "indicators": {"atr14": 15.0, "rsi14": 50.0}},
        "dxy": {"close": 103.5, "trend": "DOWN"},
        "macro": {"real_yield": 1.85},
        "positioning": positioning,
        "news_heat_z": 0.4,
        "upcoming_events": [],
        "session_hilo": {"high": 4130.0, "low": 4070.0},
    }


_POSITIONING_COMEX_OFF = {"cot_mm_net": 124831.0, "cot_mm_net_pctile": 48.7, "etf_flow_5d": None, "comex_coverage": None}


@pytest.mark.parametrize("positioning", [_POSITIONING_COMEX_OFF, {"comex_coverage": None}, {}])
def test_state_vector_prompt_and_rag_handle_comex_coverage_none(positioning):
    from ai import analysis
    from fusion import rag, state_vector

    vector = state_vector.assemble(_state(positioning), None, _NOW)
    assert vector["comex_coverage"] is None

    prompt = analysis.build_prompt(_state(positioning))
    assert "COMEX registered coverage: n/a" in prompt

    embedding = rag.vectorize(vector)
    i = list(config.RAG_DIM_RANGES).index("comex_coverage")
    assert embedding[2 * i: 2 * i + 2] == [0.5, 0.0]  # neutral + "absent", never a value


def test_learning_loop_ranking_skips_a_none_comex_coverage():
    from fusion import learning_loop

    dims = learning_loop.numeric_dims()
    i = dims.index("comex_coverage")
    row = [1.0] * len(dims) + [0.8]  # every dim present, outcome_r last
    row[i] = None

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, query, params=None):
            pass

        def fetchall(self):
            return [tuple(row)]

    class _Conn:
        def cursor(self):
            return _Cur()

    pairs = learning_loop._load_outcome_pairs(_Conn())
    assert pairs["comex_coverage"] == []
    assert pairs["rsi_h1"] == [(1.0, 0.8)]


@requires_db
def test_state_vector_persists_a_none_comex_coverage_as_null():
    from fusion import state_vector

    class _Rollback(Exception):
        pass

    vector = state_vector.assemble(_state(_POSITIONING_COMEX_OFF), None, _NOW)
    captured = {}
    try:
        with database.get_conn() as conn:
            assert state_vector.persist(vector, conn) is True
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT comex_coverage, cot_mm_net FROM state_vectors WHERE ts = %s",
                    (state_vector.hour_bucket(_NOW),),
                )
                captured["row"] = cur.fetchone()
            raise _Rollback()  # leave nothing behind
    except _Rollback:
        pass

    assert captured["row"][0] is None
    assert captured["row"][1] == 124831


# ---------------------------------------------------------------------------
# Task A: the Observatory lists exactly the 11 live agents
# ---------------------------------------------------------------------------


def test_observatory_agent_list_is_the_live_registry():
    from observatory import queries

    shown = {backend.agent_for_logger(agent.target.__module__) for agent in backend.AGENTS}
    assert len(backend.AGENTS) == 11 and len(shown) == 11  # one display name per live agent
    assert shown == set(queries.KNOWN_AGENTS)
    retired_names = {"Basis", "Paper engine", "Router", "Position engine", "Pods", "Link", "Kernel"}
    assert not retired_names & (set(backend.AGENT_LOGGER_MAP.values()) | set(queries.AGENT_RING))

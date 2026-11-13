# NEXUS — Live-desk troubleshoot, 13 Nov 2026

**Branch:** `architect/troubleshoot-1113` (from `main` @ `ebe0aab`) · **Mode:** read-only, no code changed · **Author:** Claude Code session for the architect

**Operator report:** one week live, about $20 of API credits spent, zero trades, most agents idle.

**Short answer.** Every dollar went to the doctrine agent: about 65 Fable calls a day, issued around the clock, weekends included. The doctrine stood the desk down (FLAT) in 89% of its answers. Every one of those refusals cites the same two broken inputs: a macro regime that is "unknown" because of the Decimal bug (F-35), and a news heat stuck at 1.0 (F-10). The other 11% enabled only `S4_NEWSBURST`, a pod that is not registered, so the pod agent ignored it 147 times. No doctrine allowed swing. Nothing could trade. Credits ran out again on 12 Nov at 19:45 UTC, and the desk has been AI-blind since then.

---

## 0. Evidence and method

| Source | Extent | Notes |
|---|---|---|
| `nexus_prodcopy_1113` | Restored 13 Nov from `~/nexus_evidence/nexus_prod.sql` (pg_dump 16.15; 0 ERROR lines on restore). Latest rows: `doctrines` 2026-11-13 14:46:04 UTC, `ops_heartbeats` 14:57:04, `agent_log` 14:56:45 | The brief named `nexus_prodcopy`, but that copy ends 30 Oct. The architect ruled to restore the 13 Nov dump into a new DB. Every session forced `default_transaction_read_only=on`, `timezone=UTC` |
| Production journal `~/nexus_evidence/nexus_journal.txt` | 43,013 lines, 2026-11-05 00:00:00 → 2026-11-13 14:57:04 UTC (server clock is UTC) | Journal line numbers are cited as `J:<n>` |
| `agent_log` | 14,930 rows, 2026-11-06 00:03 → 2026-11-13 14:56 (7-day retention, `config.py:272`) | Cited as `agent_log #<id>` (first row of that message shape) |
| Code | `main` @ `ebe0aab` | `git diff ca9e086 HEAD` over `config.py ai/ fusion/ backend.py sensors/ exec_/ pods/ data/` is empty. The trading code is identical to what was deployed at the 5 Nov 10:47 restart (migration `018_agent_log` applied 10:46:55; clean SIGTERM restart, `J:2200-2211`) |
| Prices | Verified 2026-11-13 at https://platform.claude.com/docs/en/about-claude/pricing | `claude-fable-5` $10 in / $50 out per MTok; `claude-sonnet-4-6` $3 / $15. The skill reference table (cached 2026-10-06) agrees |

pytest was not run. One read-only Python reproduction (H3) ran against `nexus_prodcopy_1113` in a forced read-only session.

**"The live week"** = the process started 2026-11-05 10:47 UTC. Credits were restored on 2026-11-01 15:23 (first FABLE doctrine after the outage) and ran out on 2026-11-12 19:45:46 (`agent_log #14456`).

---

## 1. Root causes, ranked by impact

Impact order: trades blocked, then money lost, then safety. "🔒" means the file is in CLAUDE.md's UNTOUCHABLES. `ai/doctrine.py` is **not** in that list, but the verified plan treats it as locked (F-06, F-08, F-26, F-37). It is marked "🔒-by-plan", and an amendment brief is recommended for it.

| # | Root cause | Impact this week | Fix task | Files | Size | Risk | Untouchable? |
|---|---|---|---|---|---|---|---|
| RC-1 | **The doctrine runs on broken inputs** (regime always "unknown", F-35; news heat ≈ 1.0, F-10), so it answers FLAT | 398/448 Fable doctrines FLAT (89%), 0 allowed swing. Swing never ran; pods were never enabled while FLAT | T-1 F-35 Decimal fix; T-2 `news_heat_z` (plan B3) | `fusion/regime.py`, `fusion/rag.py`, `sensors/news.py`, `fusion/state_vector.py`, `config.py`, tests | S + S/M | Medium: RULE5 goes live and the RAG vectors change | No |
| RC-2 | **The prompt offers pods that cannot run.** It lists S1–S4, but only S1–S3 are registered, and S3 has no basis data | All 50 non-FLAT doctrines (6–12 Nov) chose only `S4_NEWSBURST`, ignored 147× | T-3 offer only the live, data-capable roster | `config.py:332` (`POD_NAMES`), `fusion/learning_loop.py:270`, `ops/telegram_bot.py:354-361`, 4 tests | S | Low: fail-closed (a doctrine naming S4 fails validation and becomes FLAT) | Changes the vocabulary of 🔒-by-plan `ai/doctrine.py` without editing it, so review it as an amendment |
| RC-3 | **Doctrine cost structure.** Every wake is a full Fable review (triage is bypassed by construction), it is clock-driven with no market-hours check, and the overnight horizon is 15 min while the sleep is 60 | $11.44 over 6–12 Nov, 99.4% of it doctrine. 131 calls ($3.33, 29%) while gold was closed. Credits exhausted 12 Nov 19:45 | T-4 doctrine scheduling amendment (plan A3, extended); T-5 durable cost ledger (plan A4) | `ai/doctrine.py` (`run_doctrine_agent` only), `config.py`; A4: migration `019_api_usage.sql`, `ai/doctrine.py` (`_call_model` accounting), `ai/analysis.py`, `fusion/learning_loop.py` | S/M + S | Low: restrictive (no call, FLAT while closed) | 🔒-by-plan |
| RC-4 | **The clone defect is still live and the swing path still bypasses the kernel** (H6). Fixing RC-1 may turn swing on | Latent. In September one clone batch cost −25R | T-0 interim `SWING_PATH_ENABLED=False` interlock; plan A2 (thesis_id) and B1 (swing via router/kernel) before swing is ever allowed | T-0: `config.py`, `ai/analysis.py` (gate). A2/B1 as in the plan | S (T-0) | Low: restriction only | No |
| RC-5 | **The budget guard is broken twice.** The daily reset never runs since Task A1, and the cap is priced 3.3× low (F-08) | Latent self-inflicted outage. The counter reached $3.78 (est.) and has never reset. At about $0.51/day (est.) it trips the $10 cap after ~20 days of uptime (≈ 25 Nov) and silences the doctrine until a restart | T-6 move the reset above the doctrine gate | `ai/analysis.py:598-602`, `tests/test_analysis.py` | S | Low | No |
| RC-6 | **Credit outages are silent in the record.** API failures are stored as `PARSE_FALLBACK` (F-37), and successful alert sends leave no trace | AI-blind since 12 Nov 19:45, and AI-blind 26 Sep → 1 Nov (37 days, 0 Fable doctrines). Delivery of the model-silence alert cannot be proven | Operator: top up with auto-reload and a console spend alert. T-7 log alert sends; F-37 label (plan) | `ops/telegram_bot.py` (`send_alert`), `ai/doctrine.py:505` | S | Low | F-37: 🔒-by-plan |
| RC-7 | **The heartbeat misreads sensor freshness** (H4) | `macro_observations` freshness null in 23,537/23,537 heartbeats. Calendar age up to 68 h while the sensor polls every 4 h | T-8 per-sensor "last successful poll" | `backend.py:137-146,210-211`, `sensors/fred.py`, `sensors/calendar_agent.py`, `sensors/news.py`, `sensors/positioning.py`, tests | S | Low | No |
| RC-8 | **Log noise and dead feeds** (H5) | 12,527 of 14,930 `agent_log` rows (84%) are repeats from 8 known causes | T-9 noise pass: basis off until MT5 spot; log anomalies once per new bar; name the feed; drop or repair Mining.com (403) and BLS (404); COMEX out of the loop; doctrine expiry logged once; triage escalation score logged | `data/gold_agent.py`, `sensors/basis.py`, `sensors/news.py`, `sensors/positioning.py`, `config.py`, `ai/doctrine.py` (log lines only) | S | Low | Doctrine lines: 🔒-by-plan |

### RC-1 — The doctrine runs on broken inputs

- **The model's own words.** All 398 FLAT Fable doctrines (6–12 Nov) cite an unknown macro regime and extreme news heat. 391 of them also cite zero pod history (SQL in §4). Examples (≤ 25 words):
  - #4800, 6 Nov 00:06: *"unknown macro regime with extreme news heat during thin Asia liquidity; no pod has any recent performance history to justify exposure"*
  - #4814, 6 Nov 07:06: *"extreme news heat with unknown macro regime and zero pod track record over the lookback window; no basis for directional bias or edge validation"*
- **Regime is unknown because of F-35, which is still unfixed.** The `_num()` checks at `fusion/regime.py:79-82` and `fusion/rag.py:76-80` accept only `int`/`float`. Reproduced on the 13 Nov copy: `state_vectors` has 1,424 rows whose values are all `Decimal`. `regime.build_feature_matrix(rows)` returns shape `(0,)`. The same rows cast to float give `(1422, 4)`, against `REGIME_MIN_ROWS=168`. Journal: `regime: refusing to train — 0 complete macro rows, need 168` (5 Nov 10:47:07, `J:2269`). Every nightly run reports `'retrain_regime': {'status': 'not_trained', 'rows': 0}` (`agent_log #1244`, 8 of 8 nights). The doctrine prompt therefore prints `## MACRO REGIME  unknown` (`ai/doctrine.py:287-288`).
- **News heat is saturated (F-10, still unfixed).** `state_vectors.news_heat` since 6 Nov: min 0.987, median 1.000, ≥ 0.99 in 180 of 183 rows.
- **Pod history deadlock.** The pods can only build history if the doctrine enables them. The doctrine refuses because they have no history ("no pod history" in the prompt). `pod_stats` wrote 4 pods with 0 trades every night.
- **Fix.** T-1: accept `numbers.Real`/`Decimal` in both `_num`s (or register a psycopg2 DECIMAL→float caster in `core/database.py`), add a DB round-trip test, re-embed with `python3 -m fusion.rag --backfill`. T-2: plan B3's `news_heat_z`. The deadlock is an architect decision; see §7.
- **Caveat.** Fixing the inputs does not guarantee a non-FLAT doctrine. It removes the two reasons the model gives in 100% of its refusals.

### RC-2 — The prompt offers pods that cannot run

- **What the prompt offers.** `## AVAILABLE PODS` = `config.POD_NAMES` = S1_FIXFADE, S2_VWAPSNAP, S3_BASIS, S4_NEWSBURST (`ai/doctrine.py:296-297`, `config.py:332`).
- **What is live.** `PodSupervisor([S1FixFade(), S2VwapSnap(), S3Basis()])` (`exec_/pod_agent.py:102`). S4 is deliberately unregistered (docstring `:8-14`). S3 cannot fire either: `basis_readings` has **0 rows ever**, because the spot leg `XAUUSD=X` is always empty, and `S3_MIN_READINGS=30` (`config.py:416`).
- **Result.** All 55 non-FLAT doctrines since the boot doctrine (5 Nov 10:47:04, which chose S1+S2) enabled only `{S4_NEWSBURST}`. The pod agent logged `pods: doctrine enabled unknown pod(s) ['S4_NEWSBURST']; ignoring` 147 times (`agent_log #1821`). There were 0 intents and 0 router orders.
- **Fix (T-3).** Offer exactly the pods that can trade today (S1, S2). Either trim `config.POD_NAMES`, or add a `DOCTRINE_OFFERED_PODS` that the prompt reads. The second option edits 🔒-by-plan `ai/doctrine.py`. Trimming `POD_NAMES` also narrows `PodEnum`, so a doctrine naming S4 then fails validation and becomes FLAT (fail-closed).

### RC-3 — Doctrine cost structure

- **Triage is bypassed by construction.** The loop sleeps `sleep_minutes` (`ai/doctrine.py:734`). When it wakes, `elapsed >= sleep_minutes` is true (`:714`), so `cadence_due` is true and the full review runs without triage. Triage runs only when the cadence lengthens from 15 to 60 min, i.e. once a day at the NY→OFF switch: 8 triage calls in 5–12 Nov, all between 21:00 and 21:17 UTC.
- **Clock-only sessions.** `session_of` is hour-based (`pods/vwap.py:34-56`, mirrored by `data/gold_agent.py`). Saturday and Sunday therefore get the same 4 calls an hour from 07:00 to 21:00. The desk's own H1 candles stop at Fri 6 Nov 21:00 and resume Sun 8 Nov 23:00. In that gap there were **131 Fable doctrines (≈ $3.33, 29% of the week's spend)**.
- **Horizon vs sleep.** The model chose the minimum horizon (15 min) in every FLAT doctrine. Overnight the agent sleeps 60 min, so a live doctrine covers 24.5% of quiet minutes (§3).
- **Fix (T-4, amendment to `run_doctrine_agent` only, extends plan A3):**
  - (a) No model call while the market is closed. Hold FLAT and persist one `MARKET_CLOSED` row per closure; closure comes from candle freshness or a config session calendar.
  - (b) Re-issue at `horizon − 2 min`, and triage in between, so triage actually gates.
  - (c) `sleep = min(cadence, horizon − 2 min)`.

  Expected: about −29% from (a) alone, more once (b) gates.
- **Model choice (option, architect decision).** At this prompt size (1,212 tokens in, ≈ 265 out) a call costs $0.0254 on `claude-fable-5`, $0.0101 on `claude-opus-5-5` ($4/$20) and $0.0203 on `claude-fable-5-2` ($8/$40, listed on the pricing page). F-21 warns against swapping models mid-evaluation. No evaluation is running (0 decisions this week), so a swap now costs no evidence.

### RC-4 — Clone defect live, swing outside the kernel (H6)

Details are in §2, H6. The order matters: T-1, T-2 and T-3 can lead the doctrine to allow swing. Nothing then stops one thesis becoming N positions outside the kernel. T-0, a config interlock checked inside the existing A1 gate in `ai/analysis.py`, keeps the swing path closed until A2 and B1 merge.

### RC-5 — The budget guard is broken

- **The reset never runs.** `_reset_budget_if_new_day(utc_now)` is called only after the doctrine gate returns open (`ai/analysis.py:598-602`, Task A1). Every cycle this month was blocked (605 `DOCTRINE_GATE/WAIT`, 0 other `validator_log` rows since 1 Nov).
- **Evidence.**
  - The journal has 0 `resetting budget_spent_today` lines.
  - `ops_heartbeats.budget_today_usd` climbs monotonically: 0.33 → 0.82 → 1.34 → 1.85 → 2.35 → 2.83 → 3.34 → 3.78 (daily max, 6 → 13 Nov).
  - Journal 5 Nov 00:13: `budget_spent=$1.7104` at 13 minutes past midnight (`J:47`).
- **Consequence.** At about $0.51/day estimated, `STATE.budget_spent_today > MAX_DAILY_COST` (`ai/doctrine.py:396`) trips after ~20 days of uptime, around 25 Nov if credits are restored without a restart. Every doctrine is then a `PARSE_FALLBACK` "budget exhausted" until the next restart. The cap is also in $3/$15 units: real spend at the cap would be ≈ $33/day (F-08).
- **Fix (T-6).** Call the reset before the gate, plus a test where blocked cycles span midnight. Plan A4 replaces the in-process counter later.

### RC-6 — Credit outages are silent in the record

- **Two outages.** 26 Sep → 1 Nov 15:23: 0 FABLE doctrines and ~66 API-failure doctrines a day (SQL in §3). 12 Nov 19:45:46 → now: 44 doctrine and 1 triage `400 … credit balance is too low` (`agent_log #14456`, `#14547`). In both, failures are stored as `PARSE_FALLBACK` with `no_trade_reason='model call failed or budget exhausted'` (F-37, `ai/doctrine.py:505`).
- **The alert.** The model-silence alert (`backend.py:974-998`) should have fired at about 21:31 on 12 Nov and every 120 min after that. `send_alert` logs only failures (`ops/telegram_bot.py` `_api_post`), and the journal shows no send failure. Delivery cannot be confirmed from the evidence; the operator's phone can confirm it.

### RC-7 — The heartbeat misreads freshness (H4)

See §2, H4.

### RC-8 — Log noise and dead feeds (H5)

See §2, H5 and §6.

---

## 2. Hypotheses

### H1 — The doctrine offers pods that are not live → **CONFIRMED**

- The prompt offers S1–S4 (`ai/doctrine.py:297` ← `config.py:332`). The live roster is S1–S3 (`exec_/pod_agent.py:102`).
- The model chose `S4_NEWSBURST` in all 55 non-FLAT doctrines from 5 Nov 10:47 to 12 Nov:

  ```
  source | bias | swing | enabled_pods   | count
  FABLE  | BOTH | f     | {S4_NEWSBURST} |    55
  FABLE  | BOTH | f     | {S1_FIXFADE,S2_VWAPSNAP} | 1   (5 Nov 10:47:04, boot)
  ```

- `agent_log #1821` (147 rows): `pods: doctrine enabled unknown pod(s) ['S4_NEWSBURST']; ignoring`.
- S3 is registered but can never fire: `basis_readings` has 0 rows.

### H2 — The doctrine is re-issued far too often and is the main cost → **PARTIAL**

- **Main cost: CONFIRMED.** Doctrine is $11.37 of $11.44 (99.4%) over 6–12 Nov (§3).
- **"343 lines a day = 343 issuances": REFUTED.** On 11 Nov the 343 Doctrine lines were:

  ```
  expiry fallback warning (per read)   196
  usage (= one Fable call)              66
  issued                                66
  DOCTRINE_EXPIRED (once per expiry)    14
  triage usage                           1
  ```

  The warnings come from `HOLDER.current()` building a new `FLAT_FALLBACK` (which logs a WARNING, `ai/doctrine.py:135`) on every read after expiry (`:604`). All 1,559 come from the `nexus-data` thread, i.e. the market-update subscribers.
- **Issued too often: CONFIRMED, by design of the loop.** 64–66 calls a day, every 15 min from 07 to 21 UTC and hourly overnight, weekends included.
- **Cadence vs horizon (F-06): CONFIRMED.** A live doctrine covered 24.5% of the minutes from 21 to 07 UTC.
- **Triage failing toward a full review: REFUTED.** Triage almost never runs (structurally bypassed, RC-3). It ran 8 times in 5–12 Nov: held 4 (0.30, 0.35, 0.12, 0.35), escalated 3 (the score is not logged), and failed once (12 Nov 21:00:48, credits → escalated to 1.0).

### H3 — Regime/RAG still reject Decimal (F-35), so RULE5 never runs → **CONFIRMED (cause); PARTIAL (mechanism this week)**

- **Cause confirmed.** The code is unchanged since Task 11 (`fusion/regime.py:79-82`, `fusion/rag.py:76-80`). Reproduced: 1,424 rows → 0 complete rows (float-cast: 1,422). Nightly `retrain_regime: not_trained, rows 0`. RAG: 1,411 embedded state vectors hold only **21 distinct** vectors, and the latest begins `[0.5, 0.0, 0.5, 0.0, …]`.
- **Mechanism partial.** RULE5 did not run this week, but the reason is that **no validator rule ran at all**: since 1 Nov `validator_log` holds only 605 `DOCTRINE_GATE/WAIT` rows. The analyst is gated before the validator.
- **Larger impact than hypothesised.** F-35 is the "unknown macro regime" that the doctrine cites in 100% of its FLAT answers (RC-1). It is a direct cause of the stand-down, not only a dormant RULE5.

### H4 — Macro (FRED) and Calendar look stale → **CONFIRMED (heartbeat reads the wrong column); REFUTED (sensors stale)**

- **The sensors work.** Both log only on failure: 0 journal lines from `sensors.fred` and `sensors.calendar_agent` since 5 Nov, so 0 failures.
  - FRED wrote 22 rows since 5 Nov; last fetch 12 Nov 22:54. Latest observation dates: DFII10/DGS10/DGS2 10 Nov, T10YIE 12 Nov, WALCL 11 Nov, M2SL 1 Sep (monthly). This is consistent with FRED's publication lag; 11 Nov (Veterans Day) having no Treasury observation is a hypothesis, not checked.
  - Calendar wrote 45 events since 5 Nov; events through 14 Nov.
- **Macro freshness is wrong.** `HEARTBEAT_SENSORS["macro_observations"] = ("macro_observations", "ts")` (`backend.py:142`). That `ts` is a `date` column (the observation date), and `_age_s` returns `None` for anything that is not a `datetime` (`backend.py:210-211`). Result: macro freshness is **null in 23,537 of 23,537** heartbeats since the restart.
- **Calendar freshness is misleading.** It is measured as `max(econ_events.fetched_at)`. The upsert never refreshes `fetched_at` (`ON CONFLICT … DO UPDATE SET actual = EXCLUDED.actual`, `sensors/calendar_agent.py:126-128`), so the age only resets when a new event row appears: up to 68.2 h on 6 Nov while polling every 4 h. FRED's `ON CONFLICT DO NOTHING` (`sensors/fred.py:120-121`) has the same property, so switching macro to `fetched_at` alone would still read days old.

### H5 — One news feed 404s; the price feed re-logs a January anomaly every cycle → **CONFIRMED (both), worse than stated**

- **News.** Two feeds fail on every 15-min poll: 843× `status_code=404` and 827× `status_code=403` (`agent_log #1074`). The log line does not name the feed (`sensors/news.py:105`).
  - `news_articles`: BLS has never had a row; Mining.com's last row was 24 Oct 11:06; GoogleNews (2,533), Fed (5) and MarketWatch (19) are fine since 5 Nov.
  - The loop order (`sensors/news.py:199`, dict order Mining.com → … → BLS) and the per-poll order (403, then 404 about 0.8 s later, e.g. `J:49-50`, 5 Nov 00:13:21) indicate **Mining.com = 403, BLS = 404**. That assignment is an inference; `config.py:162-163`'s comment expects BLS to 403.
- **Price feed.** `agent_log #1079`, 2,188 rows, all for the **same bar**: `symbol=GC=F timeframe=1d ts=2026-01-30 05:00`. That is a real −11.37% day (`candles`: 5318.40 → 4713.90). `persist_candles` re-scans the whole 400-bar D1 window on every poll and logs each flagged bar before the `ON CONFLICT DO NOTHING` insert (`data/gold_agent.py:313-322`).

### H6 — If the doctrine allowed swing, the clone defect would return → **CONFIRMED**

- `ai/analysis.py:557-573` still runs an unconditional `INSERT … status 'PENDING'`. There is no `thesis_id` column or migration, plan A2 was never built (`git log` has only `task a1`), and `PAPER_TTL_HOURS = 24` (`config.py:110`).
- `exec_/paper_engine.py` contains no `permit`/`kernel`/`router` reference and never reads the doctrine. A PENDING signal created under a 15-min permissive doctrine would still fill hours later under FLAT.
- The analyst runs 47.9 cycles a day (every 30 min, `config.py:89`), 24/7. A permissive doctrine held through one London+NY session could therefore persist up to ~28 PENDING clones of one idea.

---

## 3. Q1 — Cost

**Method.** Every successful model call logs one `<caller>: usage in=N out=N` line. In the journal, those lines match the `HTTP/1.1 200 OK` Anthropic requests exactly, day by day (e.g. 8 Nov: 66 = 64 doctrine + 1 triage + 1 weekly prose). Models per caller come from code: doctrine `config.py:333`, triage `:46`, weekly prose uses `ANALYSIS_MODEL` (`:86`, `fusion/learning_loop.py:479`). No call logs its model (F-08), so this relies on the code parity in §0. No prompt caching or batching is used, so base rates apply.

**Prices used** (verified 2026-11-13, platform.claude.com pricing page): `claude-fable-5` **$10 / $50** per MTok in/out; `claude-sonnet-4-6` **$3 / $15**.

| Day (UTC) | Doctrine — Fable 5: calls · in · out · $ | Triage — Sonnet 4.6: calls · in · out · $ | Weekly prose — Fable 5 | Analyst — Fable 5 | Day total |
|---|---|---|---|---|---|
| Thu 5 Nov | 65 · 78,747 · 16,901 · $1.63 | 1 · 1,457 · 7 · $0.004 | — | 0 | **$1.64** |
| Fri 6 Nov | 65 · 78,763 · 16,890 · $1.63 | 1 · 1,446 · 7 · $0.004 | — | 0 | **$1.64** |
| Sat 7 Nov | 66 · 79,975 · 18,422 · $1.72 | 1 · 544 · 7 · $0.002 | — | 0 | **$1.72** |
| Sun 8 Nov | 64 · 77,553 · 16,883 · $1.62 | 1 · 544 · 7 · $0.002 | 1 · 1,572 · 800 · $0.056 | 0 | **$1.68** |
| Mon 9 Nov | 66 · 79,968 · 17,190 · $1.66 | 1 · 1,461 · 7 · $0.004 | — | 0 | **$1.66** |
| Tue 10 Nov | 64 · 77,554 · 16,368 · $1.59 | 1 · 1,574 · 7 · $0.005 | — | 0 | **$1.60** |
| Wed 11 Nov | 66 · 79,975 · 17,662 · $1.68 | 1 · 1,455 · 7 · $0.004 | — | 0 | **$1.69** |
| Thu 12 Nov | 57 · 69,082 · 15,350 · $1.46 (then 8 failed) | 0 (1 failed) | — | 0 | **$1.46** |
| Fri 13 Nov | 0 (36 failed: credit) | 0 | — | 0 | **$0.00** |
| **Last 7 days (6–12 Nov)** | **448 · 542,870 · 118,765 · $11.37** | 6 · 7,024 · 42 · $0.02 | 1 · $0.06 | 0 | **$11.44** |
| 5–13 Nov (journal window) | 513 · 621,617 · 135,666 · $13.00 | 7 · 8,481 · 49 · $0.03 | 1 · $0.06 | 0 | **$13.08** |

- **Who spent the money: the doctrine full review, 99.4%.** Triage cost $0.03. The analyst cost $0: 365 of 365 cycles ended `DOCTRINE_BLOCKED` before any call (`agent_log #1100`, `#3666`). The weekly prose cost $0.06.
- **Per doctrine call:** 1,212 tokens in and ≈ 265 out = **$0.0254**. 29% of the 7-day spend ($3.33, 131 calls) fell while gold was closed.
- **Reconciliation with "~$20".** Credits came back on 1 Nov 15:23. From then to 12 Nov 19:30 there were **735** Fable doctrines. The 513 in the journal window cost $13.00 measured. The 222 on 1–4 Nov are outside the journal; at the measured $0.0254 each they come to ≈ $5.63 (**estimate**). Add 4 triage calls (≈ $0.02) for a total of **≈ $18.7**. The remaining ≈ $1.3 of the operator's figure is unexplained. Hypotheses: another user of the same key or organisation, or a top-up that was not exactly $20. The Anthropic console Usage page would settle it.
- **What NEXUS believes it spent.** The logged `est_cost` uses $3/$15 for every model (`config.py:103-104`): $3.45 for 6–12 Nov against $11.44 at list price, a 3.3× under-count (F-08 unchanged).

---

## 4. Q2 — Cadence

**Gaps between issued doctrines (FABLE or API failure, 6–12 Nov):**

```
gap_min | count
     15 |   386
     60 |    66
     75 |     3    (triage held once, 60 + 15)
```

**Issuances per UTC hour (Fable, 6–12 Nov; weekday = 5 days, weekend = 2):** 00–06 one per hour (5 weekday, 2 weekend each); 07–20 four per hour (19–20 weekday, 7–8 weekend each); 21–23 one per hour (2–4 weekday, 2 weekend). The weekend profile is the weekday profile. Non-FLAT doctrines occur only between 07 and 20.

**Why each full review happened:**
- **All but at most one a day** were `cadence_due`: woken after a full sleep of the same length, so `elapsed ≥ cadence` (`ai/doctrine.py:714,734`).
- **The daily exception** is the first wake after 21:00 UTC (NY → OFF; cadence 15 → 60). Triage ran then:

  | Date | Triage outcome | Journal |
  |---|---|---|
  | 5 Nov 21:05 | 0.30, held | `J:4303` |
  | 6 Nov 21:11 | 0.35, held | `J:9144` |
  | 7 Nov 21:17 | escalated, FLAT issued | `J:14020-14023` |
  | 8 Nov 21:08 | 0.12, held | `J:19235` |
  | 9 Nov 21:13 | escalated, FLAT issued | `J:24163-24166` |
  | 10 Nov 21:04 | 0.35, held | `J:28962` |
  | 11 Nov 21:10 | escalated, FLAT issued | `J:33826-33829` |
  | 12 Nov 21:00 | call failed, escalated at 1.0 | `J:38742` |

  The score of an escalation is not logged.

**Horizon vs sleep:**

| Band (UTC) | Sleep | Horizon chosen | Minutes with a live FABLE doctrine (6–12 Nov) |
|---|---|---|---|
| 07–21 (LONDON/OVERLAP/NY) | 15 min | 15 min (all FLAT; BOTH 15–20) | 96.8% |
| 21–07 (OFF/ASIA) | 60 min | 15 min | **24.5%** |
| All | | | **66.7%** (Sept, F-06: 67.7%) |

`EXPIRY_FALLBACK` rows: 10–15 a day (103 since 5 Nov).

---

## 5. Q3 — Why no trades

**Doctrines, 6–12 Nov (448 Fable answers):**

| Bias | Count | Swing allowed | Pods enabled | Horizon | Conviction / risk_mult | Stated reason |
|---|---|---|---|---|---|---|
| FLAT | 398 (88.8%) | never | none | 15 every time | 0 / 0.0 | All 398 cite unknown macro regime and extreme news heat; 391 cite zero pod history; 58 cite thin Asia liquidity. E.g. #4800: *"unknown macro regime with extreme news heat during thin Asia liquidity; no pod has any recent performance history to justify exposure"* |
| BOTH | 50 (11.2%) | never | **`S4_NEWSBURST` only** | 15–20 | 2–3 / 0.20–0.25 | No reason text (the contract asks for one only when FLAT). Regime field: null or e.g. `UNKNOWN_HIGH_NEWS_HEAT` (#4857, 6 Nov 17:55) |

**Since the 5 Nov restart (through 13 Nov 14:46):** FABLE FLAT 457 · FABLE BOTH {S4} 55 · FABLE BOTH {S1,S2} 1 (the boot doctrine) · EXPIRY_FALLBACK 103 · PARSE_FALLBACK 44 (credit failures). `swing_signals_allowed` = true in **0 of 513** Fable doctrines.

**Pods: offered vs live.**

| Pod | Offered in prompt (`ai/doctrine.py:297` ← `config.py:332`) | Registered live (`exec_/pod_agent.py:102`) | Can fire today | Chosen by doctrine (5–12 Nov) |
|---|---|---|---|---|
| S1_FIXFADE | yes | yes | yes (window around the 15:00 UTC fix) | once (boot doctrine) |
| S2_VWAPSNAP | yes | yes | yes | once (boot doctrine) |
| S3_BASIS | yes | yes | **no**: 0 `basis_readings` ever, spot leg empty | never |
| S4_NEWSBURST | yes | **no** (tick-native, deliberately unregistered) | no | **55 times, ignored 147×** |

**The chain that blocked every trade:**
1. The swing path is blocked by the A1 gate: FLAT or `swing=False` in 365 of 365 cycles (by design, given the doctrines).
2. The doctrine said FLAT 89% of the time, because of broken inputs (RC-1).
3. When it did not, it enabled only the pod that does not exist (RC-2).
4. The two runnable pods were never enabled after the boot doctrine.

---

## 6. Q4 — Every agent

16 agents (`backend.py:96-133`). The supervisor reported `alive=10 registered=6 dead=0` in every one of the 23,537 heartbeats since the restart; max RSS 218.5 MB.

| Agent (log name) | Expected this week | Actual | Class | Proof |
|---|---|---|---|---|
| data (Price feed) | Poll GC=F every 5 min, persist candles, publish `market_update` | Working: candles to 13 Nov 14:00. Plus 2,188 re-logs of the 30 Jan D1 anomaly | BY DESIGN + **NOISE** | `agent_log #1079` (2,188) |
| analysis-scheduler (Analyst) | Every 30 min; blocked without an AI call when the doctrine is FLAT or forbids swing (A1) | 365 cycles: 341 `bias FLAT`, 24 `swing_signals_allowed False`; 0 model calls | BY DESIGN (side effect **BROKEN**: RC-5) | `#1100` (341), `#3666` (24), `#1101` (365) |
| paper-engine | Fill and manage PENDING swing signals | 0 log rows; no signal since 25 Sep | BY DESIGN (idle) | `signals` max ts 2026-09-25 11:53 |
| telegram | Command deck and alerts | Polling; 13 `getUpdates` timeouts or 502s (7–9 Nov). Alert sends not logged | **NOISE** (transient API) | `#3058` (9), `#3052` (4) |
| fred (Macro (FRED)) | Hourly FRED poll | Working, silent on success; 22 rows since 5 Nov. Heartbeat shows null | BY DESIGN; heartbeat **BROKEN** (H4) | 0 journal lines; `macro_observations` max fetched 12 Nov 22:54 |
| positioning (Positioning (COT)) | 6-hourly COT, COMEX, GLD | COT fine (weekly). COMEX `ReadTimeout` every cycle. GLD None by design | COT BY DESIGN; COMEX **BROKEN/NOISE** (F-22) | `#1483`, `#1484` (30 each), `#1479` (30) |
| calendar (Calendar) | 4-hourly calendar; arms RULE1 and S4 events | Working, silent; 45 events written, horizon to 14 Nov | BY DESIGN; heartbeat misleading (H4) | `econ_events` max fetched 12 Nov 22:47 |
| news (News) | 15-min poll of 5 feeds | 3 feeds fine; Mining.com 403 (since ~24 Oct), BLS 404 (never worked); 1,478 unnamed ERRORs | **BROKEN** (2 feeds) + **NOISE** | `#1074` (1,478) |
| state-vector (State vector) | Hourly vector | 183 vectors; `news_heat` 0.987–1.0 | BY DESIGN (agent); input **BROKEN** (F-10) | `#1080` (183) |
| regime (Regime model) | Train the HMM, publish `macro_regime` | Refuses to train (0 rows); `macro_regime` None, so the prompt says "unknown" | **BROKEN** (F-35) | Journal boot line 5 Nov 10:47:07; `#1244` retrain not_trained ×8 |
| learning (Learning loop / Memory) | Nightly link, embed, rank, pod_stats, retrain; weekly report on Sunday | Ran 8/8 nights; weekly report 8 Nov ($0.06). Embeddings blank (21 distinct); retrain not_trained; link retries the same 2 signals nightly | Loop BY DESIGN; embed/retrain **BROKEN** (F-35); link **NOISE** | `#1244`, `#5035`, Memory `#1241` (16) |
| kernel-watchdog (Kernel) | Breakers, daily baseline | 7 day-rollover lines; no permits (no orders) | BY DESIGN (idle) | `#2949` (7) |
| doctrine (Doctrine) | Posture per horizon | 448 Fable calls (6–12 Nov), 89% FLAT, 0 swing, non-FLAT only S4; 1,559 expiry warnings; credit failures since 12 Nov 19:45 stored as PARSE_FALLBACK | **BROKEN** (RC-1/2/3/6) + **NOISE** | `#1083` (448), `#1816` (50), `#1081` (1,559), `#14456` (44) |
| basis (Basis) | Futures–spot basis for S3 | 0 readings ever; 4,614 own lines + 2,422 yfinance duplicates (`Other`) | **BROKEN** (F-13/F-22) + **NOISE** | `#1077`, `#1078`, `#1076` |
| pod-agent (Pods) | Sweep S1–S3 as the doctrine allows | 0 intents; 147 `unknown pod S4_NEWSBURST; ignoring` | **BROKEN** (RC-2) | `#1821` (147) |
| position-engine (Position engine / Router) | Manage router positions | 0 positions, 0 fills | BY DESIGN (idle) | `positions` = 0, `fills` = 0 |
| Supervisor | Liveness, heartbeat, pruning | Liveness correct; freshness map defective; pruning daily | BY DESIGN; freshness **BROKEN** (H4) | `#2950`, `#2951` |

**Noise share.** 12,527 of 14,930 `agent_log` rows (83.9%) come from repeated messages:

| Source | Rows |
|---|---|
| Basis | 4,614 |
| yfinance duplicates ("Other") | 2,422 |
| Price-feed anomaly | 2,188 |
| Doctrine expiry warnings | 1,559 |
| News | 1,478 |
| Pods | 147 |
| COMEX/GLD | 90 |
| Memory link | 16 |
| Telegram | 13 |

---

## 7. Q5 — Anything else

1. **Budget reset regression** (RC-5): latent outage around 25 Nov if credits are restored without a restart.
2. **A top-up today buys no trades.** Until T-3 (pods) and T-1/T-2 (inputs) merge, credits buy about $1.65 a day of FLAT postures plus S4 enables that cannot execute. Without credits the desk is FLAT anyway (safe), at $0. *Operator decision:* hold the top-up until T-3, T-4 and T-6 merge, or top up now to keep the record running.
3. **Doctrine–pod history deadlock** (RC-1): the prompt's "no pod history" is cited in 98% of refusals, and the pods can only earn history if enabled. *Architect decision:* whether the prompt (🔒-by-plan) should tell the model that pods trade 0.01 lots under the kernel at PAPER and are expected to start without history, or whether pods should run at PAPER without doctrine enablement. The second relaxes a gate and needs an explicit ruling.
4. **The 37-day credit outage (26 Sep → 1 Nov) went unremedied.** That suggests the silence alert either was not received or was not acted on. Either way, successful alert sends need to be logged (T-7).
5. **Triage escalation scores are not logged** (`ai/doctrine.py:720-730` logs a score only when it holds, at `:730`). The 3 escalations this week cannot be audited.
6. **The news failure line omits the feed name** (`sensors/news.py:105`). Mining.com started failing about 24 Oct with no alert.
7. **The analyst runs 48 cycles a day through the weekend** (clock-only), writing a `DOCTRINE_GATE/WAIT` row each time. This is harmless while blocked but grows `validator_log` (no `ts` index, F-43).
8. **Sept findings still open and seen live this week:** F-03/F-04 (H6), F-06, F-08, F-10, F-13, F-22, F-35, F-36, F-37. F-05 residue is still present (`kernel_events` 4,840 rows, all 2–7 Aug).
9. **Evidence process.** `nexus_prodcopy` was not refreshed from the 13 Nov dump before the brief. State the copy's latest-row timestamp in every audit brief (as F-45 recommended).

---

## 8. Proposed task order

| Order | Task | Why first | Size | Touches 🔒 |
|---|---|---|---|---|
| 1 | **T-6** budget reset above the gate | One line; prevents a self-inflicted outage the moment credits return | S | No |
| 2 | **T-0** swing interlock (`SWING_PATH_ENABLED=False`) | Must land before anything that could make the doctrine allow swing | S | No |
| 3 | **T-3** offer only the live, data-capable pods | Turns the 11% of non-FLAT doctrines into runnable pod permissions | S | Indirect (doctrine vocabulary) |
| 4 | **T-4** doctrine scheduling amendment (closed market, horizon-driven, triage gates) | Cuts spend by ≥ 29% immediately | S/M | Yes (🔒-by-plan, `run_doctrine_agent` only) |
| 5 | **T-1** F-35 Decimal fix + re-embed | Removes "regime unknown" from 100% of refusals; RULE5 goes live (review at PAPER) | S | No |
| 6 | **T-2** `news_heat_z` (plan B3) | Removes "extreme news heat" from 100% of refusals | S/M | No |
| 7 | **A2** thesis_id, then **B1** swing via router/kernel | Prerequisites for lifting T-0 | S, M | B1 per plan |
| 8 | **T-7** alert-send logging + F-37 label; **T-5** api_usage ledger (A4) | Honest cost and outage record | S, S | F-37/A4: 🔒-by-plan |
| 9 | **T-8** heartbeat freshness, **T-9** noise pass | Visibility | S, S | Doctrine log lines only |

**Operator action now (no code):** decide on the top-up (Q5 item 2). If topping up, enable auto-reload and a console spend alert. Confirm on the phone whether the "no successful AI call" Telegram alerts arrived from 12 Nov 21:31.

---

## Appendix — key queries (all read-only, against `nexus_prodcopy_1113`)

```sql
-- doctrine mix since the restart
SELECT source, bias, swing_signals_allowed, enabled_pods, count(*), min(ts), max(ts)
FROM doctrines WHERE ts >= '2026-11-05' GROUP BY 1,2,3,4 ORDER BY 5 DESC;

-- FLAT reasons
SELECT count(*), count(*) FILTER (WHERE no_trade_reason ~* 'regime'),
       count(*) FILTER (WHERE no_trade_reason ~* 'news heat|heat'),
       count(*) FILTER (WHERE no_trade_reason ~* 'track record|history|no pod has')
FROM doctrines WHERE source='FABLE' AND bias='FLAT' AND ts >= '2026-11-06' AND ts < '2026-11-13';

-- validator rows since credits returned (only the gate ran)
SELECT rule_name, rule_result, count(*) FROM validator_log
WHERE ts >= '2026-11-01' AND ts <= now() GROUP BY 1,2;

-- budget counter never resets
SELECT ts::date, max(budget_today_usd), min(budget_today_usd)
FROM ops_heartbeats WHERE ts >= '2026-11-04' GROUP BY 1 ORDER BY 1;

-- coverage by a live doctrine (minute grid, 6-12 Nov)
WITH m AS (SELECT generate_series('2026-11-06'::timestamptz,'2026-11-12 23:59','1 minute') t)
SELECT avg((EXISTS (SELECT 1 FROM doctrines d WHERE d.source='FABLE'
        AND d.ts <= m.t AND m.t < d.ts + d.review_horizon_min*interval '1 minute'))::int) FROM m;
```

Journal: token totals come from `grep -E '(doctrine|triage|weekly prose|call_claude): usage in='`, cross-checked against `grep 'api.anthropic.com' | grep '200 OK'` per day.

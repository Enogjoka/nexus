# CLAUDE.md — NEXUS Builder Law (v8, manual New York session desk)

## 1. Mission
NEXUS is a decision-support desk for spot gold (XAU/USD) run by one operator in Albania.
It studies Asia and London with deterministic code and issues one New York trade plan
(the NY Trade Ticket) per trading day at 09:46 New York time. The operator decides and
executes by hand. NEXUS places no orders, holds no broker credentials and has no order path.

## 2. Standing builder laws
1. Branch first: create and check out the task branch before anything else; confirm it in the first line.
2. One task per session: only the brief's scope and its exact file list.
3. Tests run only against nexus_dev. Never against nexus or any nexus_prodcopy. Tests delete only their own rows.
4. No secrets in code, logs, commits or output.
5. Raw artifacts only, no narrated summaries.
6. Stop on spec conflict and report it; never improvise around a locked invariant.
7. Never switch branches while a builder session is working in the folder.

## 3. Locked files (amendment brief + proof of no diff hunk in protected parts)
ai/price_resolver.py, ai/doctrine.py, risk/validator.py, risk/sizing.py, risk/stage.py,
risk/kernel.py, the stage mechanism in config.py, CLAUDE.md.
Locked once approved: core/market_clock.py (after P2), risk/discipline.py (after P7).

## 4. Rings
•  Ring 0 (risk/): pure code, imports nothing from ai/ or fusion/. Validator and sizer judge and size
  every ticket. The discipline gate (risk/discipline.py) enforces one ticket a day, the weekly
  pause and the drawdown stop from the journal. The kernel is untouched.
•  Ring 1 (exec_/): ticket ledger, ticket scorer, operator journal. Pods, paper engine, router,
  SimBridge, RealMT5Bridge and link/ are retired and must never be re-enabled.
•  Ring 2 (ai/, fusion/): deterministic candidate generator; one model call at 09:46 New York and an
  optional one at 10:16. The model picks a candidate or none and never emits a price. Strict schemas
  (extra="forbid"). Any API error, truncation or parse failure gives NO_TRADE with its label.
  No model calls outside those two times, and none on weekends or market holidays.
•  Ring 3 (data/, sensors/, core/): spot feed, futures context (labelled FUTURES), market clock,
  session engine, FRED, COT, calendar, news heat. Fail closed: a failed fetch is logged once and
  leaves None; nothing is forward-filled. Ticket levels are computed on spot data only.

## 5. Time
•  Store UTC. Schedule in exchange time: America/New_York for New York events, Europe/London for
  London events. Display Europe/Tirane, always labelled.
•  Sessions: gold day 18:00 New York to 17:00 New York; Asia from the gold-day start to 08:00 London;
  London from 08:00 London to 09:30 New York; ticket 09:46 New York; entries until 12:00; exit 13:30.
•  Never hard-code a UTC hour for a session. All conversions go through core/market_clock.py.
  Tests cover every DST change, the US/EU desync weeks and US/UK market holidays.

## 6. Evidence law
•  No setup appears on a ticket unless the evidence engine passed it (pre-registered test, costs
  included, final test period run once).
•  Setup parameters change only through a new evidence report reviewed by the architect.
•  The model is never evaluated on past dates (F-18); its value is measured on forward tickets only.

## 7. Report (sections A–F)
A. git log -n 2 --oneline for main and for the branch
B. git diff --stat main...HEAD
C. python3 -m py_compile on every modified file
D. Raw pytest tail against nexus_dev: all passing, no new warnings
E. Locked-file audit: zero changed lines, or the amendment's allowed hunks only
F. Deviations from the brief and anything left open

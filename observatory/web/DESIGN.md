# Nexus Observatory: design

Task O3b. A private gold-trading desk, watched by one operator, often at night,
often on a phone. One job, answered in three seconds: **what is the desk doing,
and is it healthy?**

This file is the contract for the code in `app/`, `components/` and `lib/`.
The design brief is quoted where it binds. The last section records every place
this design departs from the brief, and why.

---

## 1. Tokens

### Colour: these thirteen and no others

| Token | Hex | Use | Contrast on vault / ledger |
|---|---|---|---|
| `vault` | #1B2230 | page background (slate, not black) | — |
| `ledger` | #232C3D | surfaces: hero panel, agent cards, sheet, rows on hover | 1.14 vs vault |
| `hairline` | #34405A | dividers, grid lines, card edges | 1.54 / 1.35 (decorative only) |
| `parchment` | #E9E4D8 | body text, figures | 12.56 / 11.04 |
| `ash` | #9AA3B5 | secondary text, form-control borders | 6.28 / 5.52 |
| `fine-gold` | #D9B45A | **the only accent**: gold price, active nav, selection | 8.06 / 7.09 |
| `profit` | #5FBF8F | positive R, take-profit marks, healthy light | 7.08 / 6.23 |
| `loss` | #E0645A | negative R, stops, failing, stale | 4.66 / **4.10** |
| `caution` | #E8913A | amber light, warnings, expired | 6.48 / 5.70 |
| `ring0` | #C77DDB | kernel and governance | 5.60 / 4.93 |
| `ring1` | #5AA9E6 | execution | 6.26 / 5.50 |
| `ring2` | #8F9BFF | intelligence | 6.30 / 5.54 |
| `ring3` | #59C2B0 | sensors | 7.41 / 6.52 |

Rules that follow from the measurements:

- **Loss on ledger is 4.10:1**, below AA for small text. Small loss-coloured text
  sits only on `vault`. On `ledger`, loss is used for edges, marks and figures of
  20px bold or larger (WCAG "large text", 3:1).
- **Hairline is decorative.** It never carries meaning alone. Form controls
  (search box, selects, filter chips) take an `ash` border, which is 5.5:1 or
  more, and satisfies 1.4.11 (non-text contrast).
- **Focus** is a 2px `parchment` outline with a 2px offset, on every interactive
  element.
- **Selection** (`::selection`, the selected agent card, the active nav item)
  uses `fine-gold`. Nothing else is gold: not links, not buttons, not charts,
  except the gold price itself and the chart's last-price line.

### Type

- **Barlow** 400 / 500 / 600 for all UI text. **Barlow Condensed** 500 / 600
  for large figures (the gold price, R totals). Both are self-hosted from
  `@fontsource`, bundled at build, with no runtime call.
- Tabular figures everywhere (`font-variant-numeric: tabular-nums`).
- Scale, and nothing between: **12** captions and timestamps · **14** body and
  rows · **16** card titles and the posture details · **20** section titles,
  the R figures · **28** the posture sentence, the price on phones · **44** the
  gold price on desktop.
- Sentence case everywhere. No ALL CAPS, no letter-spaced eyebrows, no monospace.

### Space, shape, depth

- 4px base: 4, 8, 12, 16, 24, 32, 48.
- A 12-column fluid grid, max 1600px, 16px gutters on phones and 24px on desktop.
- **Shapes differ by role, so no two kinds of block look the same:**
  - the posture panel is a filled `ledger` block with a 12px radius and no border;
  - agent cards have a 6px radius, a hairline border and a 3px ring-colour left edge;
  - list rows have no box at all, only hairline separators;
  - chips have a 999px radius and an ash outline.
- No shadows anywhere (a shadow needs a colour outside the thirteen). The sheet
  is set apart by its hairline edge and a dimmed `vault` backdrop.
- No gradients.

### Motion

One kind only: **a live event travelling along the agent flow.** A small dot
runs along the connector into the agent that just acted (or out of it, for an
agent nothing flows into), taking 900ms. Nothing else moves: no pulses, no
blinking lights, no spinners, no slide-ins, no hover transitions. With
`prefers-reduced-motion: reduce` the dot is not drawn; the connector is instead
shown in parchment for 2s, which is a change of state, not of position. An
agent on no connector widens its card's ring edge for the same 2s.

### Copy

- Plain sentences for the operator, such as "Standing aside. The AI has not
  answered since 25 Sep."
- Times are relative ("3 days ago") with the exact UTC time on hover and in
  details.
- Internal names (PARSE_FALLBACK, RULE0, client order ids, finding numbers like
  F-02) appear only inside an expandable "Details" line.
- Banned: "A · B · C" meta strings, "Word — fragment" labels, colons as label
  separators in running text.

---

## 2. Global layout

### Desktop (1440px)

```
+------+----------------------------------------------------------------------------------+
|  N   |  4,331.20  +12.40   (Stale) Last known: standing aside.   ( ) Last AI answer        |
|      |  as of 30 Oct, 10:00  The AI has not answered since 25 Sep.   35 days ago           |
| [■]  |                                        No trades in 24 hours   Paper                |
| Cmd  +----------------------------------------------------------------------------------+
| [◎]  |  (!) No heartbeat for 3 days. What you see is the desk as it was on 30 Oct, 10:45. |
| Agnt +----------------------------------------------------------------------------------+
| [≡]  |                                                                                  |
| Actv |                              screen content                                      |
| [⌁]  |                         12-column grid, max 1600px                               |
| Trds |                                                                                  |
|  ·   |                                                                                  |
| Soon |                                                                                  |
|  Tr  |                                                                                  |
|  Pf  |                                                                                  |
|  Hl  |                                                                                  |
+------+----------------------------------------------------------------------------------+
 72px rail, icon above a label; the active item is fine-gold; "Soon" items are dimmed and disabled
```

The **desk strip** sits on every screen, is sticky, and reads left to right:

1. **Gold price**: Barlow Condensed 44 in fine-gold, with its change
   (profit or loss), and "as of …" when the bar is older than 2 hours.
2. **Posture**, in one sentence (16).
3. **AI light**: a solid dot (profit, caution or loss; ash when unknown) and
   "Last AI answer 35 days ago".
4. **Last 24 hours**: "{R} closed in 24 hours" (plus a count of router
   closes, which have no R), or "No trades closed in 24 hours". The window is
   rolling (`/perf?window=day` is the last 24 hours, not the calendar day), so
   the label says 24 hours, never "today".
5. **Stage**: "Paper".
6. **Stale**: a red *outline* chip before the posture, only when stale, plus
   **one** sentence on the line under the strip saying why. Never a filled
   slab. While the desk is silent the posture reads "Last known: …".

On phones the sticky strip is the price, the chip and the posture only; the AI
light, the stage and the 24-hour figure sit in one line just below it, which
scrolls away.

### Phone (390px)

```
+--------------------------------------+
| 4,331.20   ( )  Standing aside.       |
| +12.40     The AI has been            |
|            unavailable since 25 Sep.  |
| (!) Stale: no heartbeat for 3 days    |
+--------------------------------------+
|                                      |
|            screen content            |
|          one column, 16px gutters    |
|                                      |
+--------------------------------------+
|  Command  Agents  Activity  Trades   |  bottom tab bar, 56px + safe area
+--------------------------------------+
```

On phones the strip collapses to price, light and posture, with the stale line
under them. Today and stage live on the Command screen. Everything is
reachable with one thumb: tabs at the bottom, and sheets that open from the
bottom.

---

## 3. Screens

### 3.1 Command

```
Desktop
+------------------------------------------------------------------------------------+
|  POSTURE PANEL (ledger, 12px radius), 8 cols                | RIGHT NOW, 4 cols     |
|                                                             |                       |
|  Standing aside.                                   (28)     | ▌Ring 0  Supervisor:  |
|  The AI has been unavailable since 25 Sep.                  |  10 agents alive.     |
|                                                             |  3 days ago           |
|  Bias       Conviction   Risk       Pods      Swing         | ▌Ring 1  No execution |
|  Flat       0 of 10      0×         None      Not allowed   |  activity recorded.   |
|                                                             | ▌Ring 2  Doctrine:    |
|  Review due ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ expired 3 d   |  stood aside, AI did  |
|  Kill switch unknown: it is a file on the trading host.     |  not answer. 3 d ago  |
|  › Details                                                  | ▌Ring 3  Price feed:  |
|                                                             |  newest candle ...    |
+-------------------------------------------------------------+-----------------------+
|  PERFORMANCE, 8 cols (no box; a hairline above)             | OPEN POSITIONS, 4 cols|
|  Last 7 days. No trades closed; showing the week to 28 Sep. |  Swing book           |
|                                                             |  No open positions.   |
|  Rows                        Decisions                      |  Router book          |
|  −65.45R  (Condensed 28)     −2.12R                         |  No open positions.   |
|  139 trades, 18% won         21 decisions, 29% won          |                       |
|  95% range 13–25%            95% range 14–50%               |                       |
|  21 decisions is too few to say anything statistically meaningful.                  |
+------------------------------------------------------------------------------------+

Phone: the posture panel first (full width), then right now, performance (rows above
decisions), and open positions, in that order.
```

The **posture sentence** is computed from the doctrine and the heartbeat:

| State | Sentence |
|---|---|
| The model call failed (`api_failed`) | "Standing aside. The AI has not answered since {last AI answer}." |
| The doctrine has expired | "Standing aside. The last doctrine expired {ago}." |
| FLAT by choice | "Standing aside, by choice: {reason}." |
| BOTH, swing allowed | "Trading both ways at {risk}× risk." |
| LONG_ONLY / SHORT_ONLY | "Looking for longs only, at {risk}× risk." (or shorts) |
| Swing not allowed, pods enabled | "Pods only: {pods}. The analyst may not trade." |
| No doctrine | "No doctrine has been issued yet." |

### 3.2 Agents (the signature screen)

```
Desktop: four lanes, left to right, with connectors behind the cards (SVG)
+-------------------------------------------------------------------------------------------+
|  The action log is not deployed on this database yet. Cards show what the audit tables   |
|  and the heartbeat recorded. (Only when /agents reports it missing.)                      |
|                                                                                           |
|  Sensors              Intelligence           Execution             Kernel                 |
|  +-----------------+  +------------------+  +------------------+  +-----------------+     |
|  |▌Price feed  ●   |  |▌Doctrine    ●    |  |▌Paper engine     |  |▌Kernel          |     |
|  | Quiet           |──>| Failing         |  | Never seen       |  | Quiet           |     |
|  | Newest candle   |  | Stood aside: AI  |  | No record yet.   |  | Allowed a test  |     |
|  | 45 min old,     |  | did not answer.  |  |                  |  | order, 87 d ago |     |
|  | 3 days ago      |  | 3 days ago       |  |   ╳ Bypasses the kernel ┄┄┄┄┄┄┄┄┄┄>|     |
|  | ▁▁▂▁▃▁▁▁ (24 h) |  | ▁▁▁▁▁▁▁▁         |  |                  |  |                 |     |
|  +-----------------+  +------------------+  +------------------+  +-----------------+     |
|  | State vector    |──>| Analyst          |──>| Router           |─>| Stage           |     |
|  | ...             |  | ...              |  | ...              |  | ...             |     |
|  +-----------------+  +------------------+  +------------------+  +-----------------+     |
|   (7 sensors,           (6 agents)            (5 agents)            (4 agents)            |
|    then "Other loggers")                                                                  |
+-------------------------------------------------------------------------------------------+
  Tapping a card opens the sheet on the right (desktop) or from the bottom (phone):

                                                   +----------------------------------+
                                                   | Doctrine                     ✕  |
                                                   | Ring 2, intelligence             |
                                                   | Failing: 4 errors in the last    |
                                                   | hour.                            |
                                                   | ──────────────────────────────── |
                                                   | ▌10:23  Stood aside: the AI did  |
                                                   |   not answer.  › Details         |
                                                   | ▌10:08  ...                      |
                                                   | [ Load older ]                   |
                                                   +----------------------------------+

Phone: the lanes stack vertically (Sensors, then Intelligence, then Execution, then
Kernel), with connectors running top to bottom between the lane headers. The sheet
rises to 85% of the height.
```

- **Card**: name (16, 600); status in plain words from `/api/v1/agents`
  ("Active", "Quiet", "Failing", "Never seen", and "No log entries" when the
  log is silent but the audit tables or the heartbeat show an action); the
  last action as a sentence with its time; and a 24-hour sparkline of 24
  hourly bars (ash, or loss for hours with errors), with loading and error
  states. The left edge is 3px in the ring colour, and the selected card gets
  a fine-gold outline.
- **Connectors** show the real flow, 2px, in the source lane's ring colour
  with matching arrowheads, in 64px gutters:
  - sensors → doctrine and analyst;
  - doctrine → analyst → validator → paper engine;
  - pods → router → kernel;
  - the paper engine → kernel link is drawn **broken**: a dashed caution line
    that heads for the kernel and stops halfway across the gutter at a ╳,
    labelled "Bypasses the kernel" in two lines. It never touches the card.
- **Live event**: a dot travels along the connector into the agent that acted
  (or out of it when nothing flows in), 900ms, and that connector turns
  parchment for 2s.
- The supervisor sits in Ring 0, in the Kernel lane.

### 3.3 Activity

```
Desktop
+-------------------------------------------------------------------------------------------+
|  [ Search actions…            ]  Agents ▾  Ring ▾  Level ▾  Last 24 hours ▾   Live ●     |
|-------------------------------------------------------------------------------------------|
| ▌ 10:45  Supervisor   10 agents alive, none dead.                                 3 d ago |
| ▌ 10:37  Doctrine     Stood aside: the AI did not answer.   ×48 since 06:00   ›          |
|            (collapsed repeat; opens to show every occurrence)                             |
| ▌ 10:29  Analyst      Held back by the doctrine: swing trading is not allowed.    3 d ago |
| ▌ 06:34  Stage        The desk restarted in Paper.                               9 d ago |
|   ...                                                                                     |
|                                   [ Load older ]                                          |
+-------------------------------------------------------------------------------------------+
  The left edge carries severity: loss for errors, caution for warnings, hairline otherwise.
  The agent name is in its ring colour, and the time is 12 ash.

Phone: the filters fold into one "Filters" button that opens a bottom sheet. Each row
shows the time and the agent on the first line and the sentence below.
```

- The **source** is the live projector feed (the WebSocket, with a REST
  catch-up) plus older pages from `/api/v1/activity`, de-duplicated by
  agent_log row id.
- **Collapsing repeats**: rows with the same agent and the same message once
  numbers are masked, three or more times in the loaded range, become one row.
  When every occurrence reads the same: "Spot price unavailable. 214 times since
  06:00." When the numbers differ: "49 similar actions since 06:55 on 24 Sep.
  Latest: …", so one occurrence's numbers are never shown as if they were all
  of them. Opening it shows every occurrence.
- **Live**: the green "Live" shows only when the socket is open and the desk
  is not stale; otherwise "Connected. Nothing new since {time}."

### 3.4 Trades

```
Desktop
+-------------------------------------------------------------------------------------------+
|  Gold futures, hourly  [H1] H4 D1        No new prices since 30 Oct, 10:00.               |
|                                           Showing the latest available.                    |
| +---------------------------------------------------------------------------------------+ |
| |                                                                                       | |
| |  candles parchment (up) and ash (down), hairline grid,  ── fine-gold last price line  | |
| |      ▲×25                                    ▼×19                                     | |
| |                                                                                       | |
| +---------------------------------------------------------------------------------------+ |
|  Arrows mark entries (squares for router orders); ×n means n trades entered on one bar.  |
|  Dots mark exits: S stopped out (red), B break-even (grey), T took profit (green).        |
|-------------------------------------------------------------------------------------------|
|  Swing book (analyst, managed by the paper engine)                                        |
|  Signal time      Direction   Grade   Entry      Stop       Result    Status             |
|  25 Sep, 11:53    Short       B       4,340.55   4,348.55   +2.40R    Took profit    ›   |
|    (open: the thesis, fill and close bar times, take-profit levels)                      |
|  Router book (pods, through the kernel)                                                   |
|  No router positions in this window.                                                      |
+-------------------------------------------------------------------------------------------+
Phone: the chart is full width and 300px tall. The table drops the grade and stop
columns; they appear when a row is opened.
```

---

## 4. Data behind each element

| Element | Source | Refresh |
|---|---|---|
| Gold price and change | `/candles?tf=1h&days=2&anchor=latest`: the last close, and its change against the bar 24h earlier | 60s |
| Posture, doctrine, stale, AI light, stage | `/state` | 10s |
| Last 24 hours | `/perf?window=day`, the rolling 24 hours (never anchored) | 10s |
| Performance | `/perf?window=week`, plus `anchor=latest` when empty | 10s |
| Open positions | `/trades?days=30` (not anchored; the empty states name the 30 days) | 10s |
| Agents | `/agents` (15s); sparklines from `/activity?agent=…&since=-24h` (5 min), or from the audit feed when there is no log; live arrivals over the WebSocket | as listed |
| Agent sheet | `/agents/{agent}/log`, paged by `before_id` | on open |
| Activity | WebSocket feed and `/events` catch-up; `/activity` for older pages | live |
| Chart and trade list | `/candles`, `/trades`, each with the anchored fallback | 60s / 10s |

**The anchoring rule** (Part 1): when a now-window comes back empty but
`newest_data_at` is older than the window, the app also fetches
`anchor=latest`, shows that, and says so in a plain sentence: "No new trades
since 25 Sep. Showing the latest available." No panel is ever blank; every
empty state says what is empty and why.

---

## 5. Review against the brief: what changed, and why

1. **Sparklines are bucketed on the client.** The brief allows API changes only
   for anchoring, and `/api/v1/agents` returns 1h and 24h totals, not hourly
   buckets. Each card's sparkline comes from `/activity?agent=X&since=now-24h`,
   paged at most 4 × 500 rows and refreshed every 5 minutes. Busier agents are
   capped at 2,000 rows a day, and the card says so.
2. **Cards fall back to the audit trail when there is no action log.** On a
   database without `agent_log` (the production copy today), `/agents` marks
   every agent "never seen". A screen of identical "never seen" cards would hide
   what the audit tables do record. So each card shows the newest projector
   event for that agent (doctrine, validator, analyst, kernel, stage,
   supervisor, operator commands), or the heartbeat's freshness for a sensor.
   The status then reads "No log yet", not "Never seen", and a sentence above
   the lanes explains why.
3. **"Live" gold price.** There is no tick feed. The price is the close of the
   newest H1 candle (refreshed every 60s), labelled "as of …" once it is more
   than 2 hours old. The change is against the close 24 hours earlier.
4. **The 24-hour figure is not anchored.** The brief says "R today"; the API's
   day window is the rolling 24 hours, so the strip says "in 24 hours", and
   when nothing closed in them it says "No trades in 24 hours", not last
   month's figure.
5. **Event sentences are written in the app.** The projector's summaries carry
   internal names ("from PARSE_FALLBACK", "RULE0 ENTRY_DRIFT"). The app turns
   each event type into a plain sentence and keeps the original under Details.
   An agent_log message is shown as the agent wrote it, minus its leading
   "module:" prefix. These are the agents' own words, and rewriting free text
   would risk misstating it.
6. **"Soon" items on phones.** The bottom bar keeps the four live screens.
   Trace, Performance and Health appear, disabled and marked "Soon", in the
   desktop rail only. A fifth disabled tab would waste a thumb target.
7. **The last AI answer needs the heartbeat.** Without a heartbeat (an old copy)
   the light is ash, and the strip says "AI status unknown: no heartbeat". The
   app never derives "since" from the fallback doctrine's own timestamp.
8. **Colour constraints the palette imposes**: the loss and hairline rules in
   section 1.
9. **One motion, two expressions.** The travelling dot is the motion. The brief
   also asks for the connector to "glow briefly"; that is a short change of
   stroke colour on the same connector, with no movement, and it is the
   reduced-motion fallback as well.

---

## 6. After the screenshots and the critique

Three rounds of screenshots at 1440px and 390px, and an independent critique
of round 3 (71 findings), changed the following. Nothing here loosens a rule
above; most items make a sentence more exact.

**Honesty of what is shown**

- The chart's gold label showed the last close *in view* (an old September
  close), not the latest price. The library's last-value line is off; an
  explicit gold "Latest" line sits at the newest close, and when the chart
  opens on an older period a sentence gives the latest price and its bar.
- Collapsed repeats no longer show the newest occurrence's numbers "N times"
  when the numbers differ (section 3.3).
- "Live" is green only when the desk is speaking (section 3.3).
- "Never seen" no longer sits on a card that shows an action: the status is
  "No log entries" and the sheet says which source recorded the action.
- "No action recorded yet" said more than the feed can know. Cards now say
  "Nothing among the N newest audit records."; the paper engine adds the same
  last-close date the Command screen gives for ring 1.
- Empty trade lists give their dates ("No router positions between {since}
  and {until}."), and "none older" appears only when the database has none.
- The chart says "Loading hourly prices." until its first answer, not "No
  price data".
- Failed requests are no longer swallowed: Activity says the log could not be
  loaded and retries every 15 seconds; sparklines say when they failed.
- Kernel reasons, pod ids and commands are plain sentences, with the raw
  values under Details. Fills and closes name their bar, not a wall-clock time.

**The flow**

- Connectors were 2.4:1 against the background (below the 3:1 of WCAG
  1.4.11). They are now full-strength 2px strokes in the source ring's colour.
- The broken paper-engine link ran into the Kernel card and shared the
  Router arrow's endpoint. It now stops short in the gutter with a ╳ and its
  own label.
- The travelling dot fired for 7 of 25 agents. It now falls back to the
  outbound connector, and agents on no connector widen their card edge.
- Without the action log, sparklines are bucketed from the audit feed;
  sensors, which write no audit records, say so.

**Phones and access**

- The stage, the AI light and the 24-hour figure were on no phone screen. They
  are one line under the sticky strip.
- 44px targets for the sheet's close button, filters, timeframe buttons,
  checkbox rows, "Load older" and row toggles; 16px inputs so iOS does not
  zoom.
- The chart no longer captures vertical swipes or the mouse wheel; phones open
  on the last 96 bars, so clustered markers stay readable.
- Severity has a cue beyond hue: errors have a 4px edge, warnings a dashed
  edge, and screen readers hear "Error." or "Warning." first. Exit markers
  carry a letter (S, B, T) as well as a colour.
- The chart is an image with a text summary; only the hovered-marker line is a
  live region. Day ticks carry the month ("14 Sep").
- The token field keeps the global focus outline; the timeframe group no
  longer clips its focus ring.
- Every screen has its own title ("Agents, Nexus Observatory"), and Command
  has an h1 for screen readers. The product name is "Nexus", not "NEXUS".

**Quieter colour**

- Explanatory notices are ash with an info icon. Caution is kept for what is
  wrong: an expired review, a stale sensor, the kernel bypass.
- The crosshair uses ash and hairline. The TradingView logo (off-palette, a
  tab stop, and a link out) is replaced by a plain text link under the chart,
  which meets the licence's attribution notice.
- The sheet's shadow is gone (section 1).

**From an independent review of the finished diff**

- The travelling dot never travelled: an `<animateMotion>` added to an SVG
  that has been on screen for a while starts on that SVG's old timeline, so it
  is already over and jumps to the end. Each dot now starts itself
  (`begin="indefinite"` and `beginElement()` when it appears), checked in
  Chromium.
- A doctrine at zero risk read "Trading both ways." while the analysis gate
  blocks every trade at zero risk; the posture now stands aside, as the
  permission line already did.
- Router rows said "Open" for orders the kernel refused or never sent, and the
  chart drew refused orders as exits. Rows now say "Refused, never filled",
  "Not sent", "Open" or the closing dollars by state, refused orders get no
  exit marker, and exit tones come from the recorded close reason (a week-end
  flatten at a loss is "C, closed another way", not a stop). Pending swing
  signals say "Waiting", not "Open".
- Loading and failure are told apart everywhere they were not: the agent
  board without its list, the audit feed before it connects, the trade list,
  a timeframe switch, and the anchored price request in flight.
- Counts say what was searched: "among the N newest feed records", audit
  sparklines marked as floors ("50+") unless the agent's records reach back
  past 24 hours, open positions "among signals from the last 30 days", and the
  Activity range notice "among the actions loaded so far".
- The chart no longer re-frames itself every hour as its window slides.
- The chart could say "Showing 11 Sep to 25 Sep" while showing late October
  with no markers. It had opened on the first, short candle window and did
  not open again when the window covering the trades arrived. Where the chart
  opens, and the sentence naming it, now come from one pure function
  (`lib/chartFrame.ts`, with tests): it opens again when the prices first reach
  the trades, never when the window only slides; the caption names the window
  the chart was opened on; and a window chosen before the chart has a width is
  applied once it has one.
- The screenshot script redacts page-sourced text before printing it, because
  Chromium logs a failed WebSocket with its full URL.

**Found while testing, outside this task's files**

- The static file route in `observatory/api.py` answers GET only. Next 16.4's
  static-export links prefetch with HEAD first, which the route answers 405.
  The links set `prefetch={false}`, so the app makes no HEAD requests. Allowing
  HEAD on the route is the server-side fix; it is outside Part 1's additive
  anchoring, so it is left for a later task.
- uvicorn logs every WebSocket handshake at INFO with its full query string,
  which carries `token=`, on its error logger. `access_log=False` in `api.py`
  does not cover it. Fixing it needs a change to `api.py` beyond the
  anchoring (for example a filter on the `uvicorn.error` logger, or moving the
  socket token into the `Sec-WebSocket-Protocol` header), so it is left for a
  later task. Runs started for this task pipe the server's output through a
  redaction filter.
- The performance query counts a FAILED router order (refused by the kernel,
  which stamps `closed_at`) as a close, and so does its newest-close date. That
  predates this task; the app's sentences say "the last trade in either book
  closed on", which inherits it.
- The production copy holds Kernel rows from 7 Aug, 12:00 to 12:01, which look
  like test residue (Phase 1 finding F-05). They are shown as recorded, not
  filtered.

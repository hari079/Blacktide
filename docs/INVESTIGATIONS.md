# Investigations (Phase 8)

`POST /api/v1/investigations` with a question and/or MMSIs returns a structured report in which **every
statement is a claim produced by a tool call on the database and re-checked by an independent validator**
before release. Package: `investigation/`.

Questions come in two kinds, and the orchestrator routes between them:

* **Vessel questions** name one to five ships: an MMSI in the form or the question, `IMO 1234567`, a quoted
  name, or a plain ship name. "Did WATCHDOG show signs of spoofing or go dark?"
* **Fleet questions** are about an area, a type of ship, a topic, or nothing specific. "Which tankers went
  dark near Hormuz today?", "How busy is the North Sea?", "Riskiest ferries near Singapore?",
  "Port arrivals at Rotterdam in the last 6 hours", "What happened today?"

Questions that no grounded tool can check end with status `unanswered` instead of a guess: topics AquaTrace
has no data for (weather, owners, crew, fuel, cargo carried, prices, sanctions), questions that match no topic
("Tell me something interesting"), and plain names shared by several ships ("Is MAERSK risky?"). The report
then holds the reason, how the question was read, what can be asked, and example questions; it contains no
facts, so there is nothing to validate.

Speed questions ("Which vessel is travelling with the highest knots right now?") list the fastest or slowest
moving ships from the last 15 minutes, or over a period named in the question. The ranking is itself a claim,
"no ship in scope reported more than X knots", re-counted by the validator, and each listed speed report is
re-read. Reports above 50 knots and positions flagged as jumps are excluded as faulty.

## Direct answer (answer agent, local LLM)

After a report is validated, the Investigations page asks the **answer agent** for a direct answer to the
exact question (`POST /api/v1/investigations/{id}/answer`, stored in `report.ai_answer`, `?refresh=true`
rewrites it). The agent runs a local model through Ollama (`SHIP_LLM_MODEL`, default `qwen2.5:3b`) and goes
through the same signed bus and audit log as the other agents.

The model only ever sees verified claims: the facts behind the verified summary first, at most 14. It
replies as JSON sentences, each listing the claims it rests on, and every sentence is checked before release:

| Check | Rejects |
|:---|:---|
| citations | a sentence with no citation, or citing a claim that does not exist or was not verified |
| numbers | any number not in the claims that sentence cites (rounding allowed: 26.807 -> 26.8), the question, the window wording or the verified summary |
| negation | "no" / "none" in a sentence that cites a count above zero ("No tankers went dark" against 363 gaps) |
| exclusivity | "only" / "all" / "every" without a count claim to support it |
| length | more than 6 sentences or 1,400 characters |

A rejected answer is retried twice, each time with the problems listed. If it still fails, or the model is
not reachable, the box shows the verified template answer instead, labelled as such, with the reason. So the
analyst always gets a direct, grounded answer; the model only ever improves the wording.

Limits: a 3B model sometimes cannot phrase complex fleet answers within these rules, and the template answer
is shown then. A larger model (for example `qwen2.5:7b`, or an OpenAI-compatible endpoint via
`SHIP_LLM_PROVIDER=openai-compatible`) passes more often; the checks stay the same.

## Agents tab

`GET /api/v1/agents/activity` (role viewer) feeds the Agents tab, refreshed every 2 s. It is built only from
records the agents leave anyway: the signed messages in `audit_log`, the per-agent timings in each
investigation's trace, and the data agents' runs (`analytics_runs`, `ingestion_status`, `window_metric`). The
tab shows the pipeline with working agents lit, investigations in flight with their steps, each agent's role,
tools, limits and 24-hour performance, the live message stream, and the eleven always-on data agents.

```http
POST /api/v1/investigations?wait=true          (role analyst)
{"question": "Did WATCHDOG show signs of spoofing or go dark?", "window": "24h"}
```

## Pipeline

```
Vessel:  Orchestrator ──► Data Quality ─┐
                      ──► Analytics    ─┼─► Investigation ─► Explainability ─► Validator ─► Reporting
                      ──► Route Intel. ─┘
Fleet:   Orchestrator ──► Planner ──► Fleet ──► Investigation ─► Explainability ─► Validator ─► Reporting
```

Routing (`agents.route`): an MMSI, IMO or quoted name means a vessel question. Otherwise, a region, a ship
type or plural wording ("which ships", "vessels", "top", "most") means a fleet question. Anything else is
first tried as a ship name; if no single ship matches, it is answered as a fleet question and the close
names are listed. A named MMSI or IMO that does not exist still fails, so a typo is never answered for the
whole fleet.

| Agent | Does | Tools / data |
|:---|:---|:---|
| Orchestrator | routes vessel vs fleet questions, resolves the vessel(s) (MMSI, `IMO 1234567`, quoted or plain name via trigram match), freezes the window end, fans out, sequences | `vessels` |
| Planner | reads a fleet question into a scope with fixed word lists: regions (15, with aliases such as "Persian Gulf", "the Med"), ship types, warning types, topics (traffic, warnings, risk, ports), a named port, and a time window ("last hour", "today", "this week"). Its reading is shown in the answer | `config/regions.yaml`, `ports` |
| Fleet | answers the scope: distinct vessels active (with breakdowns by type and region), warnings by type with the most severe listed, risk ratings as of the window end with the highest listed, port arrivals with the busiest ports | `vessel_positions`, `anomalies`, `risk_history`, `port_calls` |
| Data Quality | identity, report counts, first/last fix, median interval, suspect jumps, **AquaTrace ingestion outages** in the window | `vessel_positions`, `vessels` |
| Analytics / Prediction | distance, speeds, stops, reception gaps, anomalies (and confirmed absences), fused risk | `analytics.service`, `anomalies`, `risk_scores` |
| Route Intelligence | port calls, declared destinations, lane deviation (promoted model), encounters | `port_calls`, `vessel_static_history`, lane model, `anomalies` |
| Investigation | turns specialist claim drafts into a numbered claim list (C1…Cn), sections, and an answer focused on the question (dark/gaps, spoofing, rendezvous, speed, port, risk, identity) | none (no new facts) |
| Explainability | attaches "why" to anomaly/risk/model claims from their own evidence (rule, criterion, method) | none |
| Validator | re-checks every claim independently (below) and blocks release on any mismatch | own SQL, raw positions, model re-scoring |
| Reporting | report JSON: answer, sections, evidence table (claim, source tool/method, evidence IDs, validation status), PDF | none |

## Grounding rules

* Claims are typed (`identity`, `count`, `timestamp`, `position`, `anomaly`, `risk`, `port_call`, `metric`,
  `model_output`, `absence`). Each carries its source (agent, tool, method/model version), evidence IDs
  (`anomaly:17`, `port_call:4`) and an executable verification spec.
* The answer narrative is built from claim sentences verbatim, each cited `[Cn]`. If `INVESTIGATION_LLM=on`,
  an LLM may rephrase it. Any number in its text that does not appear in a claim causes the rephrasing to be
  rejected and the claim sentences used instead (recorded in `answer.narrative_source`). LLM calls sit behind
  a circuit breaker; the LLM is never asked for facts.
* Absences are claims too ("No AIS-gap anomaly is recorded…"), verified as database counts of zero.

## Independent validation

The validator never trusts a claim's value. For each claim it runs its own query:

| Claim | Re-check |
|:---|:---|
| identity | `vessels.<field>` equals the claimed value |
| count / absence | re-count positions / anomalies / encounters in the same frozen window |
| position | a fix exists at that time (±1 s) within 50 m |
| metric | re-fetch raw positions with its own SQL, re-run cleaning + analytics, compare |
| anomaly / port call / destination | the cited row exists with the same vessel, type, severity, port, time |
| risk | the score/level recorded at that `computed_at` (risk history) |
| lane deviation | reload the model version and re-score the cited fix |
| ingestion outages | recomputed from receive times |
| fleet counts | re-counted with the validator's own SQL for the same regions, ship types, warning types, ports and frozen window; vessel and port names in listed rows are re-read |

Fleet counts are frozen at the window end: positions received, findings detected and ratings computed after
it are excluded, so a re-count gives the same number while live data keeps arriving. The one exception is a
count that filters on a ship's current type, or places findings and ratings by a ship's current location:
live static reports can change those for a few ships between counting and re-counting. Such counts may
differ by up to 0.5% (rounded up), and a claimed zero must always match exactly. The validator derives this
tolerance from the claim's filters and never reads it from the claim, and it records the re-counted value.

Outcome per claim: `verified`, `mismatch` or `unsupported` (no executable check). **Any non-verified claim
blocks the report.** `GET` then returns `report: null` with the blocking claims, and export answers 409. Tests
tamper with a count, a name and a distance and add an unverifiable claim; all four are caught.

## Security

* **Zero trust between agents:** every message is an HMAC-SHA256-signed envelope with a per-agent key derived
  from `AGENT_SIGNING_SECRET` (falls back to the JWT secret). Receivers check signature, freshness (±60 s),
  replay (nonce cache), intended recipient and an allow-list of (sender, recipient, kind). Unverified messages
  are dropped and recorded in the trace, never answered.
* **Audit:** every agent message is written to the append-only, hash-chained `audit_log` (payload SHA-256,
  not the payload), plus `investigation.create` / `investigation.completed` entries.
* **Quotas and timeouts:** per-agent tool-call budgets and handler timeouts (`investigation/security.py`).
* **Access:** creating needs role `analyst`; reading/exporting needs `viewer` (JWT).
* The trace (`GET /investigations/{id}` → `trace`) lists each message: sender, recipient, kind, payload hash,
  duration and tool calls.

## Example (live data, 2026-11-05)

"Did WATCHDOG show signs of spoofing or go dark?" was resolved by name to MMSI 235070805. It produced 25
claims, 25 of them verified, in 3 s over 21 signed messages. The answer cites the two position-jump anomalies
(16 nm in 0.5 min and 1.5 min), states that no AIS-gap anomaly is recorded, and discloses the two AquaTrace
ingestion outages in the window. PDF: [docs/samples/investigation-watchdog.pdf](samples/investigation-watchdog.pdf).

## Limits

* Questions are read with fixed word lists, not a language model, so unusual phrasings can be missed. The
  answer always shows how the question was read, so a misreading is visible. An LLM planner that fills the same
  scope is the natural next step: the tools and validation stay the same.
* Fleet answers cover traffic, warnings, risk and port arrivals. Other questions (for example routes between
  two ports or speed statistics) need a new tool and a matching validator check.
* An overview of all regions over 24 hours takes 20 to 45 s, mostly counting warnings and risk ratings.
* No LLM ran in this environment (Ollama not installed). The rejection path is tested with a stubbed LLM.
* The legacy `/agents/*` endpoints from the earlier prototype are still mounted on the main app but are not
  grounded or validated. Prefer `/api/v1/investigations`.

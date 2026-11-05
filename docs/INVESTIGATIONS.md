# Investigations (Phase 8)

`POST /api/v1/investigations` with a question and/or MMSIs returns a structured report in which **every
statement is a claim produced by a tool call on the database and re-checked by an independent validator**
before release. Package: `investigation/`.

```http
POST /api/v1/investigations?wait=true          (role analyst)
{"question": "Did WATCHDOG show signs of spoofing or go dark?", "window": "24h"}
```

## Pipeline

```
Orchestrator ──► Data Quality ─┐
             ──► Analytics    ─┼─► Investigation (draft from claims) ─► Explainability ─► Validator ─► Reporting
             ──► Route Intel. ─┘
```

| Agent | Does | Tools / data |
|:---|:---|:---|
| Orchestrator | resolves the vessel(s) (MMSI, `IMO 1234567`, quoted or plain name via trigram match; refuses ambiguous names), freezes the window end, fans out, sequences | `vessels` |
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

* Questions are mapped to a fixed set of focuses by keywords; the report is always the full grounded dossier.
* No LLM ran in this environment (Ollama not installed). The rejection path is tested with a stubbed LLM.
* The legacy `/agents/*` endpoints from the earlier prototype are still mounted on the main app but are not
  grounded or validated. Prefer `/api/v1/investigations`.

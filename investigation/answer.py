"""Answer agent: a direct natural-language answer to the question, written by an LLM from verified claims.

It runs only on a validated report, so the model never sees anything the validator has not re-checked.
The model returns sentences, each naming the facts it rests on, and every sentence is checked before
anyone sees it:

* it must cite at least one fact, and only verified facts that exist;
* every number in it must come from the facts *that sentence* cites (rounding allowed: 26.807 -> 26.8),
  or from the question itself;
* the whole answer must not be empty or longer than the limit.

A failed check gets up to two retries with the problems listed; if it fails again the answer is withheld and the
reason shown. The LLM adds wording, never facts. Status values: ``grounded``, ``withheld``, ``unavailable``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any

_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")
RETRIES = 2
MAX_FACTS = 14  # a small model answers better from the few facts that matter than from all of them


def numbers_in(text: str) -> set[str]:
    """Numeric tokens written exactly (9-digit MMSIs stay distinct; 26.80 == 26.8)."""
    out = set()
    for tok in _NUM.findall(text):
        try:
            d = Decimal(tok).normalize()
        except InvalidOperation:
            continue
        out.add(format(d, "f"))
    return out


MAX_CHARS = 1400
MAX_SENTENCES = 6
CITE = re.compile(r"\[(C\d+)\]")
EXCLUSIVE = re.compile(r"\b(only|all|every|each of|entire|whole fleet)\b", re.I)
QUOTED = re.compile(r"(?<![A-Za-z0-9])['\"\u2018\u201c]([^'\"\u2019\u201d]{2,80})['\"\u2019\u201d](?![A-Za-z0-9])")
NEGATION = re.compile(r"\b(no|none|not any|never|zero|nothing)\b", re.I)

SYSTEM = """You are the answer agent of a maritime intelligence system. An analyst asked a question. Other
agents gathered facts from the database and an independent validator verified each one. You get the
question, a short verified summary, and the verified facts, each with an id like C12.

Answer the analyst's exact question in plain English for a non-specialist:
- The first sentence answers the question itself: yes / no / the value asked for.
- Then at most four short sentences of supporting detail. If the question has two parts, answer both.
- Use ONLY the facts. Each sentence lists the ids of the facts it uses.
- Every number in a sentence must be copied from the facts that sentence cites (rounding is fine).
- Say "only", "all" or "every" only when a count fact supports it, and cite that count.
- Never contradict a fact or the summary. Do not write "no" or "none" about something a fact counts above zero.
  Never guess reasons, places or intentions the facts do not state.
- If the facts do not answer part of the question, say plainly that the data does not show it, and cite the
  fact that explains why when there is one (for example a period without reports).
- A destination is free text typed by the crew: quote it exactly. You may add the likely meaning of port codes
  in brackets, marked "likely".
- Distance from the usual shipping lanes measures deviation: say whether it is normal or unusual as the
  summary does. There is no planned route in the data.

- Only quote text that is written in a fact. If no fact gives a destination, say the data does not show one.

Reply with JSON only, in this form (the placeholders show the shape; never copy them):
{"sentences": [{"text": "<direct answer, with a number copied from fact Ca>", "facts": ["Ca"]},
{"text": "<supporting detail quoting '<text from fact Cb>'>", "facts": ["Cb"]}]}"""


def _num(tok: str) -> float | None:
    try:
        return float(tok)
    except ValueError:
        return None


def _rounds_to(n: str, facts: set[str]) -> bool:
    """True if number token ``n`` equals a fact number, or that number rounded to ``n``'s precision."""
    v = _num(n)
    if v is None:
        return False
    places = len(n.split(".")[1]) if "." in n else 0
    tol = 0.5 * 10 ** (-places) + 1e-9
    return any((f := _num(x)) is not None and abs(f - v) <= tol for x in facts)


def _fact_numbers(c: dict[str, Any]) -> set[str]:
    return numbers_in(c["text"]) | numbers_in(json.dumps(c.get("value"), default=str))


def parse(raw: str) -> list[dict[str, Any]]:
    """The model's sentences; tolerates a bare list or text with [Cn] citations."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            data = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            data = None
    if isinstance(data, dict):
        data = data.get("sentences") or data.get("answer")
    if isinstance(data, list):
        out = []
        for s in data:
            if isinstance(s, dict) and isinstance(s.get("text"), str):
                facts = s.get("facts") or s.get("ids") or []
                out.append({"text": s["text"].strip(), "facts": [str(f).strip("[] ") for f in facts if f]})
        return out
    if isinstance(data, str) or data is None:  # plain text: split into sentences, citations inline
        text = data if isinstance(data, str) else raw
        return [{"text": re.sub(r"\s+([.!?,;])", r"\1", CITE.sub("", t)).strip(), "facts": CITE.findall(t)}
                for t in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text.strip()) if t.strip()]
    return []


def check(sentences: list[dict[str, Any]], claims: list[dict[str, Any]], question: str = "",
          context: str = "") -> list[str]:
    """Problems that stop an answer from being shown; empty when every sentence is grounded."""
    if not sentences or not any(s["text"] for s in sentences):
        return ["the answer is empty"]
    by_id = {c["id"]: c for c in claims}
    problems = []
    if len(sentences) > MAX_SENTENCES:
        problems.append(f"more than {MAX_SENTENCES} sentences")
    if sum(len(s["text"]) for s in sentences) > MAX_CHARS:
        problems.append(f"longer than {MAX_CHARS} characters")
    # Numbers the analyst wrote, and those in the verified summary and window wording, are grounded too.
    asked = numbers_in(question) | numbers_in(context)
    for i, s in enumerate(sentences, 1):
        if not s["facts"]:
            problems.append(f"sentence {i} cites no fact")
            continue
        unknown = [f for f in s["facts"] if f not in by_id]
        if unknown:
            problems.append(f"sentence {i} cites facts that do not exist or were not verified: {unknown}")
            continue
        # "No tankers are rated critical" citing a fact that counts 1 critical tanker is a contradiction.
        if NEGATION.search(s["text"]):
            for f in s["facts"]:
                c = by_id[f]
                v = c.get("value")
                if c["kind"] == "count" and isinstance(v, (int, float)) and v > 0:
                    problems.append(f"sentence {i} says no/none, but {f} counts {v:g}: {c['text'][:90]}")
                    break
        # "ALEXANDRIA is the only tanker rated WARNING" can only rest on a count, never on one listed ship.
        if EXCLUSIVE.search(s["text"]) and not any(by_id[f]["kind"] == "count" for f in s["facts"]):
            problems.append(f"sentence {i} says only/all/every but cites no count fact to support it")
        # Quoted text (a destination, a name) must be written in the facts this sentence cites, word for word.
        cited = " ".join(by_id[f]["text"] for f in s["facts"]).lower()
        for q in QUOTED.findall(s["text"]):
            if q.strip().lower() not in cited:
                problems.append(f"sentence {i} quotes '{q}', which is not in the facts it cites ({', '.join(s['facts'])})")
                break
        allowed = set().union(*(_fact_numbers(by_id[f]) for f in s["facts"])) | asked
        bad = [n for n in sorted(numbers_in(s["text"])) if n not in allowed and not _rounds_to(n, allowed)]
        if bad:
            problems.append(f"sentence {i} uses numbers that are not in the facts it cites ({', '.join(s['facts'])}): "
                            f"{bad[:5]}")
    return problems


def render(sentences: list[dict[str, Any]]) -> str:
    return " ".join(f"{s['text'].rstrip()} " + "".join(f"[{f}]" for f in dict.fromkeys(s["facts"]))
                    for s in sentences).strip()


def _ranked(claims: list[dict[str, Any]], first: list[str]) -> list[dict[str, Any]]:
    """The facts behind the verified summary first, then the rest in report order, at most MAX_FACTS."""
    order = {cid: i for i, cid in enumerate(dict.fromkeys(first))}
    return sorted(claims, key=lambda c: (order.get(c["id"], len(order)), int(c["id"][1:])))[:MAX_FACTS]


def _facts_block(claims: list[dict[str, Any]]) -> str:
    lines = []
    for c in claims:
        why = f" (why: {c['explanation']})" if c.get("explanation") else ""
        lines.append(f"[{c['id']}] ({c['section']}) {c['text']}{why}")
    return "\n".join(lines)


def _summary(report: dict[str, Any]) -> tuple[str, list[str]]:
    plain = report.get("plain") or {}
    fleets = plain.get("fleets") or ([plain["fleet"]] if plain.get("fleet") else [])
    blocks = (plain.get("vessels") or []) + fleets  # a ship named in the question comes first
    text = " ".join(b["headline"] for b in blocks)
    ids = [i for b in blocks for i in b.get("headline_claim_ids", [])]
    return text, ids


async def answer(question: str | None, report: dict[str, Any], llm: Any | None = None) -> dict[str, Any]:
    """Write and check the answer. ``llm`` needs ``chat(system, user, temperature, json_mode)`` and ``model``."""
    t0 = time.perf_counter()
    if llm is None:
        from ship_analytics.llm import LLMProvider

        llm = LLMProvider()
    status = {e["claim"]: e["validation"] for e in report.get("evidence_table") or []}
    verified = [c for c in report.get("claims") or [] if status.get(c["id"], "verified") == "verified"]
    q = question or "Summarise what the verified facts show."
    summary, head_ids = _summary(report)
    from investigation.plain import WINDOW_WORDS

    window = (report.get("window") or {}).get("name", "")
    context = f"{summary} {WINDOW_WORDS.get(window, window)} last 15 minutes"
    first = head_ids + list((report.get("answer") or {}).get("claim_ids") or [])
    shown = _ranked(verified, first)
    # If the model's wording cannot be released, the verified template answer is the direct answer.
    fallback = {"text": summary, "cited": sorted(set(head_ids), key=lambda x: int(x[1:]))} if summary else None
    user = (f"Question: {q}\n\nTime window: {(report.get('window') or {}).get('name', '')}\n\n"
            f"Verified summary (written from the facts; use it as a guide): {summary}\n\n"
            f"Verified facts, most relevant first:\n{_facts_block(shown)}")
    base = {"model": getattr(llm, "model", None), "question": q}
    attempts: list[dict[str, Any]] = []
    async def chat(prompt: str, temperature: float) -> str:
        try:
            return await asyncio.to_thread(llm.chat, SYSTEM, prompt, temperature, True)
        except Exception:  # e.g. Ollama reloading the model after an idle unload: try once more
            await asyncio.sleep(2)
            return await asyncio.to_thread(llm.chat, SYSTEM, prompt, temperature, True)

    try:
        raw = await chat(user, 0.1)
        sentences = parse(raw)
        problems = check(sentences, shown, q, context)
        attempts.append({"problems": problems})
        for _ in range(RETRIES):  # retries, each told exactly what was wrong
            if not problems:
                break
            retry = (f"{user}\n\nYour previous answer was rejected:\n- " + "\n- ".join(problems) +
                     f"\n\nPrevious answer:\n{raw}\n\nWrite it again as JSON, fixing these problems. Keep it short.")
            raw = await chat(retry, 0.4)  # a little randomness, so a retry is not the same answer again
            sentences = parse(raw)
            problems = check(sentences, shown, q, context)
            attempts.append({"problems": problems})
    except Exception as exc:  # LLM down or misconfigured: say so, the verified report still stands
        return {**base, "status": "unavailable", "text": None, "cited": [], "attempts": attempts, "fallback": fallback,
                "reason": f"The language model could not be reached ({type(exc).__name__}). Start Ollama to get a "
                          "direct answer; the verified report is unaffected.",
                "ms": round((time.perf_counter() - t0) * 1000)}
    ms = round((time.perf_counter() - t0) * 1000)
    if problems:
        return {**base, "status": "withheld", "text": None, "cited": [], "attempts": attempts, "ms": ms,
                "fallback": fallback,
                "reason": "The model's answer did not pass the grounding check (" + "; ".join(problems) + "), so "
                          "it is not shown. The verified report is unaffected."}
    text = render(sentences)
    return {**base, "status": "grounded", "text": text, "attempts": attempts, "ms": ms,
            "cited": sorted({f for s in sentences for f in s["facts"]}, key=lambda x: int(x[1:])),
            "reason": "Every sentence cites verified facts, and every number comes from the facts it cites."}

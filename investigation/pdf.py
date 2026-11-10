"""Render a validated investigation report to PDF (fpdf2, core fonts)."""

from __future__ import annotations

from typing import Any

from fpdf import FPDF

MARK = {"verified": "verified", "mismatch": "MISMATCH", "unsupported": "UNSUPPORTED", "missing": "?"}


def _latin(text: Any) -> str:
    s = str(text)
    for a, b in (("–", "-"), ("—", "-"), ("≤", "<="), ("≥", ">="), ("→", "->"),
                 ("·", "-"), ("’", "'"), ("“", '"'), ("”", '"')):
        s = s.replace(a, b)
    return s.encode("latin-1", "replace").decode("latin-1")


def render_pdf(inv: dict[str, Any]) -> bytes:
    rep = inv["report"]
    claims = {c["id"]: c for c in rep["claims"]}
    vstat = {e["claim"]: e["validation"] for e in rep["evidence_table"]}
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, margin=15)
    pdf.add_page()
    w = pdf.epw

    def para(text: str, size: float = 10, style: str = "", h: float = 5) -> None:
        pdf.set_font("Helvetica", style, size)
        pdf.multi_cell(w, h, _latin(text), new_x="LMARGIN", new_y="NEXT")

    para(rep["title"], 15, "B", 8)
    para(f"Investigation {inv['id']}  |  window {rep['window']['start']} -> {rep['window']['end']}", 8)
    para(f"Validation status: {rep['validation_status'].upper()}  ({rep['validation_counts']})", 10, "B")
    if rep.get("question"):
        para(f"Question: {rep['question']}", 10, "I")
    pdf.ln(2)
    para("Answer", 12, "B", 7)
    plain = rep.get("plain")
    if plain:
        for v in ([plain["fleet"]] if plain.get("fleet") else []) + plain["vessels"]:
            para(v["headline"], 11, "B", 6)
            for p in v["points"]:
                label = f"{p['label']}. " if p.get("label") else ""
                ids = p["claim_ids"]
                cites = f" [{', '.join(ids[:3])}{' +' + str(len(ids) - 3) if len(ids) > 3 else ''}]" if ids else ""
                para(f"- {label}{p['text']}{cites}", 9.5)
        if plain["glossary"]:
            pdf.ln(1)
            para("What the terms mean", 10, "B", 6)
            for g in plain["glossary"]:
                para(f"{g['term']}: {g['meaning']}", 8.5, "", 4.5)
        para(plain["method"], 8, "I")
        pdf.ln(2)
        para("Technical detail for analysts", 11, "B", 6)
    para(rep["answer"]["narrative"])
    para(f"Source: {rep['answer']['narrative_source']}", 8, "I")
    for sec in rep["sections"]:
        pdf.ln(2)
        para(sec["title"], 12, "B", 7)
        for cid in sec["claim_ids"]:
            c = claims[cid]
            para(f"[{cid}] {c['text']}  ({MARK.get(vstat.get(cid, 'missing'), '?')})", 9)
            if c.get("explanation"):
                para(f"      why: {c['explanation']}", 8, "I", 4)
    pdf.add_page()
    para("Evidence table", 12, "B", 7)
    for e in rep["evidence_table"]:
        src = e["source"]
        para(f"{e['claim']} | {e['kind']} | {MARK.get(e['validation'], '?')} | "
             f"{src.get('agent')}/{src.get('tool')} {src.get('method') or src.get('model') or ''} | "
             f"{', '.join(e['evidence_ids'])}", 7, "", 4)
    pdf.ln(3)
    para("Every statement above is a claim produced by a tool call on the AquaTrace database and was "
         "re-checked by an independent validator before release.", 8, "I", 4)
    return bytes(pdf.output())

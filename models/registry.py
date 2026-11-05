"""File-based model registry: versioned artifacts, model cards, promotion gate.

Layout::

    artifacts/models/<name>/<version>/   model files + card.json + card.md
    artifacts/models/registry.json       {"<name>": {"promoted": "<version>"}}

A version can only be promoted if its card's ``gate.passed`` is true (the model beat its
baseline on the held-out test split). ``force=True`` exists for operators, and is
recorded in the card.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts" / "models"
CARD_DOCS = ROOT / "docs" / "model_cards"


@dataclass
class Gate:
    metric: str
    rule: str
    model_value: float | None
    baseline_value: float | None
    passed: bool


@dataclass
class ModelCard:
    name: str
    version: str
    task: str
    algorithm: str
    created_at: str
    features: list[str]
    data: dict[str, Any]
    metrics: dict[str, Any]
    baseline: dict[str, Any]
    gate: Gate
    thresholds: dict[str, Any] = field(default_factory=dict)
    intended_use: str = ""
    limitations: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    promoted: bool = False
    forced: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ModelCard:
        d = dict(d)
        d["gate"] = Gate(**d["gate"])
        return cls(**d)

    def markdown(self) -> str:
        g = self.gate
        lines = [
            f"# Model card: {self.name} {self.version}", "",
            f"* **Task:** {self.task}", f"* **Algorithm:** {self.algorithm}", f"* **Created:** {self.created_at}",
            f"* **Promoted:** {self.promoted}{' (forced)' if self.forced else ''}", "",
            "## Gate", "",
            f"`{g.metric}`: model {g.model_value} vs baseline {g.baseline_value}. Rule: {g.rule}. "
            f"**{'PASSED' if g.passed else 'FAILED'}**", "",
            "## Data", "", "```json", json.dumps(self.data, indent=2, default=str), "```", "",
            "## Metrics (test split)", "", "```json", json.dumps(self.metrics, indent=2, default=str), "```", "",
            "## Baseline", "", "```json", json.dumps(self.baseline, indent=2, default=str), "```", "",
        ]
        if self.thresholds:
            lines += ["## Thresholds (calibration split)", "", "```json",
                      json.dumps(self.thresholds, indent=2, default=str), "```", ""]
        lines += ["## Features", "", ", ".join(f"`{f}`" for f in self.features), "",
                  "## Intended use", "", self.intended_use, "", "## Limitations", ""]
        lines += [f"* {x}" for x in self.limitations]
        return "\n".join(lines) + "\n"


def new_version() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def model_dir(name: str, version: str) -> Path:
    return ARTIFACTS / name / version


def _registry() -> dict[str, Any]:
    path = ARTIFACTS / "registry.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _write_registry(reg: dict[str, Any]) -> None:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / "registry.json").write_text(json.dumps(reg, indent=2), encoding="utf-8")


def save_card(card: ModelCard) -> Path:
    d = model_dir(card.name, card.version)
    d.mkdir(parents=True, exist_ok=True)
    (d / "card.json").write_text(json.dumps(card.to_dict(), indent=2, default=str), encoding="utf-8")
    (d / "card.md").write_text(card.markdown(), encoding="utf-8")
    return d


def load_card(name: str, version: str) -> ModelCard:
    return ModelCard.from_dict(json.loads((model_dir(name, version) / "card.json").read_text(encoding="utf-8")))


class PromotionRefused(Exception):
    pass


def promote(name: str, version: str, force: bool = False) -> ModelCard:
    card = load_card(name, version)
    if not card.gate.passed and not force:
        raise PromotionRefused(
            f"{name} {version} did not beat its baseline on {card.gate.metric} "
            f"({card.gate.model_value} vs {card.gate.baseline_value}; rule: {card.gate.rule})")
    card.promoted, card.forced = True, bool(force and not card.gate.passed)
    save_card(card)
    reg = _registry()
    reg[name] = {"promoted": version, "promoted_at": datetime.now(UTC).isoformat()}
    _write_registry(reg)
    CARD_DOCS.mkdir(parents=True, exist_ok=True)
    (CARD_DOCS / f"{name}.md").write_text(card.markdown(), encoding="utf-8")
    return card


def promoted_version(name: str) -> str | None:
    return _registry().get(name, {}).get("promoted")


def list_models() -> list[dict[str, Any]]:
    reg = _registry()
    out: list[dict[str, Any]] = []
    if not ARTIFACTS.exists():
        return out
    for model in sorted(p for p in ARTIFACTS.iterdir() if p.is_dir()):
        for v in sorted((p for p in model.iterdir() if (p / "card.json").exists()), reverse=True):
            card = load_card(model.name, v.name)
            out.append({**card.to_dict(), "is_promoted": reg.get(model.name, {}).get("promoted") == v.name})
    return out


def remove_version(name: str, version: str) -> None:
    if promoted_version(name) == version:
        raise PromotionRefused("cannot remove the promoted version")
    shutil.rmtree(model_dir(name, version), ignore_errors=True)

"""Trajectory prediction at 5/15/30/60 min: baselines and learned models.

* ``dead_reckoning``: constant SOG/COG from the last fix (the Phase 4 baseline).
* ``kalman``: constant-velocity Kalman filter over the 30-min input window (batched);
  process/measurement noise tuned on the calibration split.
* ``lstm`` / ``transformer``: predict a residual on top of dead reckoning from the
  30-min input sequence (x, y, sog, sin/cos cog, observed flag).

Metrics are displacement errors in nautical miles: FDE@h per horizon and ADE (mean over
horizons). A learned model is promoted only if it beats the best baseline by >= 5 % on
FDE@30 and FDE@60 on the held-out test split. Uncertainty radii are calibration-split
error quantiles per horizon (p50 / p90), not heuristics.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import nn

from models.data import HORIZONS_MIN, KM_PER_NM, WINDOW_STEPS

H = np.asarray(HORIZONS_MIN, dtype=np.float32)


# -- baselines ------------------------------------------------------------------------------
def dead_reckoning(last: np.ndarray) -> np.ndarray:
    """(N, 4: lat, lon, sog, cog) -> (N, len(H), 2) displacement in km."""
    d_km = last[:, 2:3] * KM_PER_NM * H[None, :] / 60
    cog = np.radians(last[:, 3:4])
    return np.stack([d_km * np.sin(cog), d_km * np.cos(cog)], axis=-1).astype(np.float32)


def kalman_cv(X: np.ndarray, q: float, r: float) -> np.ndarray:
    """Batched constant-velocity Kalman filter on observed input steps (dt = 1 min)."""
    n = len(X)
    F = np.array([[1, 0, 1, 0], [0, 1, 0, 1], [0, 0, 1, 0], [0, 0, 0, 1]], dtype=np.float64)
    Q = q * np.array([[1 / 3, 0, 1 / 2, 0], [0, 1 / 3, 0, 1 / 2], [1 / 2, 0, 1, 0], [0, 1 / 2, 0, 1]])
    Hm = np.array([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float64)
    R = r * np.eye(2)
    x = np.zeros((n, 4))
    x[:, :2] = X[:, 0, :2]
    # initial velocity from the first two observed steps (km/min)
    x[:, 2:] = X[:, 1, :2] - X[:, 0, :2]
    P = np.tile(np.eye(4) * 1.0, (n, 1, 1))
    for t in range(1, WINDOW_STEPS):
        x = x @ F.T
        P = F @ P @ F.T + Q
        obs = X[:, t, 5] > 0.5
        if not obs.any():
            continue
        z = X[obs, t, :2].astype(np.float64)
        Po = P[obs]
        S = Hm @ Po @ Hm.T + R
        K = Po @ Hm.T @ np.linalg.inv(S)
        innov = z - x[obs, :2]
        x[obs] = x[obs] + np.einsum("nij,nj->ni", K, innov)
        P[obs] = (np.eye(4) - K @ Hm) @ Po
    # extrapolate from the filtered state at the last input step (which is the origin)
    pos, vel = x[:, :2], x[:, 2:]
    return (pos[:, None, :] + vel[:, None, :] * H[None, :, None]).astype(np.float32)


def errors_nm(pred: np.ndarray, Y: np.ndarray) -> np.ndarray:
    """(N, len(H)) Euclidean errors in nm."""
    return np.linalg.norm(pred - Y, axis=-1) / KM_PER_NM


def metrics(err: np.ndarray) -> dict[str, float]:
    out = {f"fde_{int(h)}min_nm": round(float(err[:, i].mean()), 4) for i, h in enumerate(H)}
    out["ade_nm"] = round(float(err.mean()), 4)
    out.update({f"p90_{int(h)}min_nm": round(float(np.quantile(err[:, i], 0.9)), 4) for i, h in enumerate(H)})
    return out


def tune_kalman(X: np.ndarray, Y: np.ndarray) -> tuple[float, float, dict[str, float]]:
    best: tuple[float, float, float] | None = None
    for q in (1e-5, 1e-4, 1e-3, 1e-2):
        for r in (1e-4, 1e-3, 1e-2, 1e-1):
            ade = float(errors_nm(kalman_cv(X, q, r), Y).mean())
            if best is None or ade < best[2]:
                best = (q, r, ade)
    assert best is not None
    return best[0], best[1], {"calib_ade_nm": round(best[2], 4)}


# -- learned models -----------------------------------------------------------------------
def _inputs(X: np.ndarray) -> np.ndarray:
    Z = X.copy()
    Z[:, :, :2] = Z[:, :, :2] / 10.0     # km -> ~unit scale
    return Z


class LSTMResidual(nn.Module):
    def __init__(self, hidden: int = 64) -> None:
        super().__init__()
        self.rnn = nn.LSTM(6, hidden, num_layers=2, batch_first=True, dropout=0.1)
        self.head = nn.Sequential(nn.Linear(hidden + 4, 64), nn.ReLU(), nn.Linear(64, len(H) * 2))

    def forward(self, x: torch.Tensor, last: torch.Tensor) -> torch.Tensor:
        out, _ = self.rnn(x)
        return self.head(torch.cat([out[:, -1], last], dim=1)).view(-1, len(H), 2)


class TransformerResidual(nn.Module):
    def __init__(self, d_model: int = 64) -> None:
        super().__init__()
        self.inp = nn.Linear(6, d_model)
        self.pos = nn.Parameter(torch.zeros(1, WINDOW_STEPS, d_model))
        layer = nn.TransformerEncoderLayer(d_model, nhead=4, dim_feedforward=128, dropout=0.1, batch_first=True)
        self.enc = nn.TransformerEncoder(layer, num_layers=2)
        self.head = nn.Sequential(nn.Linear(d_model + 4, 64), nn.ReLU(), nn.Linear(64, len(H) * 2))

    def forward(self, x: torch.Tensor, last: torch.Tensor) -> torch.Tensor:
        h = self.enc(self.inp(x) + self.pos)
        return self.head(torch.cat([h[:, -1], last], dim=1)).view(-1, len(H), 2)


def _last_feats(last: np.ndarray) -> np.ndarray:
    cog = np.radians(last[:, 3])
    return np.c_[last[:, 2] / 20, np.sin(cog), np.cos(cog), np.ones(len(last))].astype(np.float32)


@dataclass
class LearnedPredictor:
    kind: str
    state_dict: dict[str, Any]
    calib_err_quantiles: dict[str, list[float]] = field(default_factory=dict)  # horizon -> [p50, p90]

    def module(self) -> nn.Module:
        m = LSTMResidual() if self.kind == "lstm" else TransformerResidual()
        m.load_state_dict(self.state_dict)
        m.eval()
        return m

    def predict(self, X: np.ndarray, last: np.ndarray, batch: int = 4096) -> np.ndarray:
        m = self.module()
        dr = dead_reckoning(last)
        out = []
        with torch.no_grad():
            for i in range(0, len(X), batch):
                res = m(torch.from_numpy(_inputs(X[i:i + batch])), torch.from_numpy(_last_feats(last[i:i + batch])))
                out.append(res.numpy())
        return dr + np.concatenate(out) * 10.0 if out else dr

    def save(self, path: Path) -> None:
        torch.save({"kind": self.kind, "state_dict": self.state_dict,
                    "calib_err_quantiles": self.calib_err_quantiles}, path / "model.pt")

    @staticmethod
    def load(path: Path) -> LearnedPredictor:
        d = torch.load(path / "model.pt", weights_only=False)
        return LearnedPredictor(d["kind"], d["state_dict"], d.get("calib_err_quantiles", {}))


def train_learned(kind: str, Xtr: np.ndarray, Ltr: np.ndarray, Ytr: np.ndarray, Xca: np.ndarray, Lca: np.ndarray,
                  Yca: np.ndarray, epochs: int = 30, batch: int = 512, lr: float = 2e-3, patience: int = 5,
                  seed: int = 7, max_train: int = 300_000, log: Any = print) -> tuple[LearnedPredictor, dict[str, Any]]:
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    if len(Xtr) > max_train:
        pick = rng.choice(len(Xtr), max_train, replace=False)
        Xtr, Ltr, Ytr = Xtr[pick], Ltr[pick], Ytr[pick]
    model: nn.Module = LSTMResidual() if kind == "lstm" else TransformerResidual()
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=lr / 50)
    xt = torch.from_numpy(_inputs(Xtr))
    lt = torch.from_numpy(_last_feats(Ltr))
    yt = torch.from_numpy(((Ytr - dead_reckoning(Ltr)) / 10.0).astype(np.float32))
    best_state, best_ade, bad, history = None, math.inf, 0, []
    t0 = time.time()
    for ep in range(epochs):
        model.train()
        perm = torch.randperm(len(xt))
        total = 0.0
        for i in range(0, len(perm), batch):
            idx = perm[i:i + batch]
            opt.zero_grad()
            loss = nn.functional.smooth_l1_loss(model(xt[idx], lt[idx]), yt[idx], beta=0.05)
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            total += float(loss.detach()) * len(idx)
        schedule.step()
        cand = LearnedPredictor(kind, {k: v.detach().clone() for k, v in model.state_dict().items()})
        ade = float(errors_nm(cand.predict(Xca, Lca), Yca).mean())
        history.append({"epoch": ep + 1, "train_loss": round(total / len(perm), 5), "calib_ade_nm": round(ade, 4)})
        log(f"{kind} epoch {ep + 1}: loss {total / len(perm):.5f} calib ADE {ade:.4f} nm")
        if ade < best_ade - 1e-4:
            best_ade, best_state, bad = ade, cand.state_dict, 0
        else:
            bad += 1
            if bad >= patience:
                break
    assert best_state is not None
    final = LearnedPredictor(kind, best_state)
    cal_err = errors_nm(final.predict(Xca, Lca), Yca)
    final.calib_err_quantiles = {str(int(h)): [round(float(np.quantile(cal_err[:, i], q)), 4) for q in (0.5, 0.9)]
                                 for i, h in enumerate(H)}
    return final, {"history": history, "train_seconds": round(time.time() - t0, 1), "train_samples": len(Xtr),
                   "best_calib_ade_nm": round(best_ade, 4)}

"""Synthetic anomaly scenarios for VALIDATION ONLY.

Each injector copies a real test-split vessel grid and rewrites one 30-minute window.
Outputs are tagged ``synthetic=True`` and are never written to the database or shown as
real events; they exist to measure recall/precision against known ground truth.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable

import numpy as np

from analytics.geo import destination
from models.data import WINDOW_STEPS, Grid


def _integrate(gr: Grid, s: int, sog: np.ndarray, cog: np.ndarray) -> None:
    lat, lon = gr.lat[s], gr.lon[s]
    for i in range(WINDOW_STEPS):
        k = s + i
        gr.lat[k], gr.lon[k] = lat, lon
        gr.sog[k], gr.cog[k] = sog[i], cog[i] % 360
        lat, lon = destination(lat, lon, cog[i] % 360, sog[i] / 60)


def loitering(gr: Grid, s: int, rng: np.random.Generator) -> None:
    """Circling ~0.4 nm radius at 3 kn (vessel 'waiting' at sea)."""
    sog = np.full(WINDOW_STEPS, 3.0)
    period = 2 * math.pi * 0.4 / 3.0 * 60  # minutes per lap
    cog = (gr.cog[s] if not np.isnan(gr.cog[s]) else 0.0) + np.arange(WINDOW_STEPS) * 360 / period
    _integrate(gr, s, sog, cog)


def speed_spike(gr: Grid, s: int, rng: np.random.Generator) -> None:
    """Sustained implausible speed (30-40 kn) for 10 minutes mid-window, then back."""
    base = float(np.nan_to_num(gr.sog[s]))
    sog = np.full(WINDOW_STEPS, max(base, 8.0))
    sog[10:20] = rng.uniform(30, 40)
    cog = np.full(WINDOW_STEPS, gr.cog[s] if not np.isnan(gr.cog[s]) else 90.0)
    _integrate(gr, s, sog, cog)


def zigzag(gr: Grid, s: int, rng: np.random.Generator) -> None:
    """Alternating +-40 deg course changes every 2 minutes at normal speed."""
    sog = np.full(WINDOW_STEPS, max(float(np.nan_to_num(gr.sog[s])), 8.0))
    base = gr.cog[s] if not np.isnan(gr.cog[s]) else 90.0
    cog = base + np.where((np.arange(WINDOW_STEPS) // 2) % 2 == 0, 40.0, -40.0)
    _integrate(gr, s, sog, cog)


def heading_drift(gr: Grid, s: int, rng: np.random.Generator) -> None:
    """Steady unexplained turn of ~5 deg/min (rudder/heading drift) at constant speed."""
    sog = np.full(WINDOW_STEPS, max(float(np.nan_to_num(gr.sog[s])), 8.0))
    base = gr.cog[s] if not np.isnan(gr.cog[s]) else 90.0
    cog = base + np.arange(WINDOW_STEPS) * rng.uniform(4, 6) * rng.choice([-1, 1])
    _integrate(gr, s, sog, cog)


def position_jump(gr: Grid, s: int, rng: np.random.Generator) -> None:
    """Positions offset by ~5 km for 10 minutes while reported SOG/COG stay normal (spoofing-like)."""
    off_lat = rng.choice([-1, 1]) * 0.045
    gr.lat[s + 10:s + 20] = gr.lat[s + 10:s + 20] + off_lat


SCENARIOS: dict[str, Callable[[Grid, int, np.random.Generator], None]] = {
    "loitering": loitering, "speed_spike": speed_spike, "zigzag": zigzag,
    "heading_drift": heading_drift, "position_jump": position_jump,
}


def inject(gr: Grid, s: int, scenario: str, rng: np.random.Generator) -> Grid:
    g = copy.deepcopy(gr)
    SCENARIOS[scenario](g, s, rng)
    g.obs[s:s + WINDOW_STEPS] = True
    g.meta = {**g.meta, "synthetic": True, "scenario": scenario}
    return g

"""Shared set-up for the TRACE-X experiments.

`TRACEX_API_ROOT` selects which version of apps/api is measured; by default it
is the one in this repository. All data is synthetic and generated from fixed
seeds, so no database, Neo4j or API key is needed.
"""

from __future__ import annotations

import inspect
import logging
import math
import os
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

API_ROOT = Path(
    os.environ.get("TRACEX_API_ROOT") or Path(__file__).resolve().parents[3] / "apps" / "api"
).resolve()
sys.path.insert(0, str(API_ROOT))
os.environ.setdefault("SECRET_KEY", "evaluation-only-secret-key-not-for-production-0000")

import structlog  # noqa: E402

structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))

from src.analytics.types import Transfer  # noqa: E402

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def tx(h, a, b, usd, seconds, **extra):
    return Transfer(h, a, b, float(usd), T0 + timedelta(seconds=seconds), **extra)


def accepts(function, name):
    """Whether this version of an engine has the named option."""
    return name in inspect.signature(function).parameters


def background(rng, n, wallets, horizon=86_400):
    out = []
    for i in range(n):
        a, b = rng.sample(range(wallets), 2)
        out.append(
            tx(
                f"bg{i}",
                f"bg_w{a}",
                f"bg_w{b}",
                rng.lognormvariate(6, 1.5),
                rng.uniform(0, horizon),
            )
        )
    return out


def log_uniform(rng, low, high):
    return math.exp(rng.uniform(math.log(low), math.log(high)))


def scores(tp, fp, fn, tn=None):
    """Precision, recall, F1 and, when negatives are countable, the false-positive rate (%)."""
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    out = {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision_pct": round(100 * precision, 1),
        "recall_pct": round(100 * recall, 1),
        "f1_pct": round(100 * f1, 1),
    }
    if tn is not None:
        out["tn"] = tn
        out["fpr_pct"] = round(100 * fp / (fp + tn), 3) if fp + tn else 0.0
    return out


def seeded(base, index):
    return random.Random(base + index)

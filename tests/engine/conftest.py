from __future__ import annotations

import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from nexus_engine.config import EngineConfig  # noqa: E402
from nexus_engine.models import Candle  # noqa: E402

T0 = datetime(2026, 1, 5, 0, tzinfo=timezone.utc)  # segunda-feira


def make_series(n: int, start: float = 1.1000, drift: float = 0.0, vol: float = 0.0010,
                seed: int = 1, t0: datetime = T0, volume: float = 1000.0) -> list[Candle]:
    rnd = random.Random(seed)
    out, price = [], start
    for i in range(n):
        o = price
        c = o * (1 + drift + rnd.gauss(0, vol))
        h = max(o, c) * (1 + abs(rnd.gauss(0, vol / 2)))
        lo = min(o, c) * (1 - abs(rnd.gauss(0, vol / 2)))
        out.append(Candle(t0 + timedelta(hours=i), round(o, 5), round(h, 5), round(lo, 5), round(c, 5),
                          volume * (1 + 0.3 * math.sin(i))))
        price = c
    return out


@pytest.fixture
def cfg(tmp_path) -> EngineConfig:
    return EngineConfig(mode="paper", gate="off", runtime_dir=tmp_path / "runtime")

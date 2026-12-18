"""Small pure helpers in flicko_worker.py."""
import math

import pytest

import flicko_worker as fw


@pytest.mark.parametrize("speed,chain", [
    (1.0, []),
    (0.5, ["atempo=0.5000"]),
    (0.25, ["atempo=0.5", "atempo=0.5000"]),
    (2.0, ["atempo=2.0000"]),
    (4.0, ["atempo=2.0", "atempo=2.0000"]),
    (1.5, ["atempo=1.5000"]),
])
def test_atempo_chain_covers_the_document_speed_range(speed, chain):
    got = fw._atempo_chain(speed)
    assert got == chain
    product = math.prod(float(f.split("=")[1]) for f in got) if got else 1.0
    assert product == pytest.approx(speed, rel=1e-3)

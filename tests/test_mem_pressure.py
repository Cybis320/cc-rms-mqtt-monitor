"""A PSI memory stall is an OOM risk only when memory is actually short.

Runs under pytest, or standalone: `python tests/test_mem_pressure.py`.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cc_mqtt_monitor import health                       # noqa: E402
from cc_mqtt_monitor.config import Thresholds            # noqa: E402

T = Thresholds()


def _host(full10, full60, avail, total=30000):
    return health.evaluate_host({"mem_psi_full_avg10": full10, "mem_psi_full_avg60": full60,
                                 "mem_available_mb": avail, "mem_total_mb": total}, T)


def test_sustained_stall_with_low_memory_is_oom_risk():
    status, problems = _host(40.0, 30.0, 1500)
    assert status == health.ERROR
    assert any("(OOM risk)" in p for p in problems)


def test_small_host_uses_the_share_of_ram():
    # 400 MB of 2 GB is short, 1 GB of 2 GB is not.
    assert _host(40.0, 30.0, 400, total=2000)[0] == health.ERROR
    assert _host(40.0, 30.0, 1000, total=2000) == (health.OK, [])


def test_sustained_stall_with_plenty_available_is_not_alerted():
    # Page-cache reclaim under heavy disk reads: busy, not broken.
    assert _host(43.0, 30.0, 22000) == (health.OK, [])
    assert _host(90.0, 80.0, 8000) == (health.OK, [])


def test_short_spike_flagged_only_when_memory_is_short():
    assert _host(20.0, 5.0, 22000) == (health.OK, [])
    assert _host(20.0, 5.0, 1500)[0] == health.DEGRADED


def test_unknown_memory_keeps_the_oom_alert():
    for avail, total in ((None, 30000), (22000, None), (None, None)):
        assert _host(40.0, 30.0, avail, total)[0] == health.ERROR


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

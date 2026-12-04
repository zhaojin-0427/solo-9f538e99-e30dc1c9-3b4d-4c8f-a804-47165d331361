"""求解器单元测试：含差约束正确性、最优性（穷举对照）与无解定位。"""

from __future__ import annotations

import itertools

import pytest

from app.solver import AreaInput, ChannelInput, solve


def test_shared_speaker_two_zones_feasible_and_optimal() -> None:
    # B 同时是 zone-1 的后一路和 zone-2 的前一路（共用音箱）
    channels = [
        ChannelInput("A", 100),
        ChannelInput("B", 100),
        ChannelInput("C", 100),
    ]
    # 每个区间宽度都不超过 2*tol，系统本身可解
    areas = [
        AreaInput("z1", "A", "B", -5, 3, 5),
        AreaInput("z2", "B", "C", -2, 4, 4),
    ]
    r = solve(channels, areas)
    assert r.feasible
    d = r.delays
    # 校验两个座区调整后的整个区间都在容差内
    for lo, hi, tol, front, rear in [
        (-5, 3, 5, "A", "B"),
        (-2, 4, 4, "B", "C"),
    ]:
        delta = d[front] - d[rear]
        # 调整后区间 [lo-delta, hi-delta] 整体落在 [-tol, tol]
        assert -tol <= lo - delta
        assert hi - delta <= tol
        # 反向等价写法复核一遍
        assert -tol <= min(lo - delta, hi - delta)
        assert max(lo - delta, hi - delta) <= tol
    assert r.max_delay_ms == max(d.values())
    # 穷举更小的最大延时上界，证明最优
    for cap in range(r.max_delay_ms):
        limited = [ChannelInput(c.channel_id, min(c.delay_cap_ms, cap)) for c in channels]
        assert not solve(limited, areas).feasible


def test_no_areas_means_zero_delays() -> None:
    r = solve([ChannelInput("A", 50), ChannelInput("B", 20)], [])
    assert r.feasible
    assert r.delays == {"A": 0, "B": 0}
    assert r.max_delay_ms == 0


def test_cap_blocks_solution_and_reports_areas() -> None:
    # 需要 d_A - d_B 达到 30 才能把区间拉回容差，但上限只有 10
    channels = [ChannelInput("A", 10), ChannelInput("B", 10)]
    areas = [AreaInput("z-bad", "A", "B", 40, 50, 5)]
    r = solve(channels, areas)
    assert not r.feasible
    assert r.infeasible_areas == ("z-bad",)


def test_two_infeasible_zones_conflict_subset() -> None:
    channels = [
        ChannelInput("A", 10),
        ChannelInput("B", 10),
        ChannelInput("C", 10),
    ]
    areas = [
        AreaInput("z-ok", "B", "C", 0, 2, 5),
        AreaInput("z-bad", "A", "B", 40, 50, 5),
    ]
    r = solve(channels, areas)
    assert not r.feasible
    assert r.infeasible_areas == ("z-bad",)


def test_validates_inputs() -> None:
    with pytest.raises(ValueError):
        solve([], [])
    with pytest.raises(ValueError):
        solve([ChannelInput("A", 1)], [AreaInput("x", "A", "Z", 0, 1, 0)])
    with pytest.raises(ValueError):
        solve(
            [ChannelInput("A", 1), ChannelInput("B", 1)],
            [AreaInput("x", "A", "B", 5, 1, 0)],
        )


def test_brute_force_random_instances() -> None:
    """随机小实例：与全枚举对照可行性与最小最大延时。"""
    import random

    rng = random.Random(20261204)
    for trial in range(60):
        n = rng.randint(2, 4)
        cap = rng.randint(0, 12)
        channels = [ChannelInput(chr(65 + i), cap) for i in range(n)]
        areas = []
        for k in range(rng.randint(1, 3)):
            a, b = rng.sample(range(n), 2)
            lo = rng.randint(-15, 15)
            hi = lo + rng.randint(0, 10)
            tol = rng.randint(0, 8)
            areas.append(
                AreaInput(f"z{k}", chr(65 + a), chr(65 + b), lo, hi, tol)
            )
        r = solve(channels, areas)

        best = None
        for combo in itertools.product(range(cap + 1), repeat=n):
            d = {chr(65 + i): v for i, v in enumerate(combo)}
            ok = True
            for ar in areas:
                delta = d[ar.front_channel] - d[ar.rear_channel]
                if not (
                    -ar.tolerance_ms <= ar.diff_low_ms - delta
                    and ar.diff_high_ms - delta <= ar.tolerance_ms
                ):
                    ok = False
                    break
            if ok:
                m = max(combo)
                if best is None or m < best:
                    best = m
        if best is None:
            assert not r.feasible, trial
        else:
            assert r.feasible, trial
            assert r.max_delay_ms == best, (trial, r.max_delay_ms, best)
            assert all(0 <= v <= cap for v in r.delays.values())
            # 再按解出的延时逐条校验区间整体落在容差内
            for ar in areas:
                delta = r.delays[ar.front_channel] - r.delays[ar.rear_channel]
                assert -ar.tolerance_ms <= ar.diff_low_ms - delta
                assert ar.diff_high_ms - delta <= ar.tolerance_ms

"""差约束求解器（整数毫秒）。

问题建模
========
每路音箱 i 加非负整数延时 d_i，0 <= d_i <= cap_i。
座区 z 实测“前一路 a 减后一路 b”的到达时差区间为 [lo_z, hi_z]，
允许误差 tol_z（对称容差，单位毫秒）。

调整后该座区的时差区间为：
    [lo_z - (d_a - d_b), hi_z - (d_a - d_b)]
要求整个区间都落在 [-tol_z, tol_z] 内。令 Δ = d_a - d_b：
    lo_z - Δ >= -tol_z  ->  d_a - d_b <= lo_z + tol_z
    hi_z - Δ <=  tol_z  ->  d_b - d_a <= tol_z - hi_z

再加上每路的边界（d_0 为恒 0 的虚拟锚点）：
    d_i <= cap_i          （写成 d_i - d_0 <= cap_i）
    d_i >= 0              （写成 d_0 - d_i <= 0）

差约束 x_v - x_u <= w 对应图上的边 u -> v，权 w，松弛式
dist[v] <= dist[u] + w；可行当且仅当图中没有负权环
（Bellman-Ford 判定）。锚点 d_0=0 出发的最短距离满足
0 <= dist[i] <= cap_i，本身就是一组合法非负延时。
可行性关于各路延时上界 C（d_i <= min(cap_i, C)）单调，
因此对 C 二分即可得到“单路最大延时尽可能小”的最优整数解。
"""

from __future__ import annotations

from dataclasses import dataclass

# 边：(起点, 终点, 权)，对应约束 dist[终点] - dist[起点] <= 权，
# 松弛式 dist[终点] <= dist[起点] + 权
Edge = tuple[int, int, int]


@dataclass(frozen=True)
class ChannelInput:
    channel_id: str
    delay_cap_ms: int


@dataclass(frozen=True)
class AreaInput:
    area_id: str
    front_channel: str
    rear_channel: str
    diff_low_ms: int
    diff_high_ms: int
    tolerance_ms: int


@dataclass(frozen=True)
class SolveResult:
    feasible: bool
    # 可行时：各路延时（channel_id -> 延时毫秒）与单路最大延时
    delays: dict[str, int]
    max_delay_ms: int
    # 不可行时：导致无解的座区（尽量小的冲突子集）
    infeasible_areas: tuple[str, ...]


def _validate_inputs(
    channels: list[ChannelInput], areas: list[AreaInput]
) -> None:
    if not 1 <= len(channels) <= 8:
        raise ValueError("音箱路数必须在 1 到 8 之间")
    ids = [c.channel_id for c in channels]
    if len(set(ids)) != len(ids):
        raise ValueError("音箱编号重复")
    for c in channels:
        if c.delay_cap_ms < 0:
            raise ValueError(f"音箱 {c.channel_id} 的加时上限不能为负")
    known = set(ids)
    area_ids = [a.area_id for a in areas]
    if len(set(area_ids)) != len(area_ids):
        raise ValueError("座区编号重复")
    for a in areas:
        if a.front_channel not in known or a.rear_channel not in known:
            raise ValueError(f"座区 {a.area_id} 引用了不存在的音箱")
        if a.front_channel == a.rear_channel:
            raise ValueError(f"座区 {a.area_id} 的两路音箱不能相同")
        if a.diff_low_ms > a.diff_high_ms:
            raise ValueError(f"座区 {a.area_id} 的时差区间下界大于上界")
        if a.tolerance_ms < 0:
            raise ValueError(f"座区 {a.area_id} 的允许误差不能为负")


def _feasible(
    edges: list[Edge], node_count: int, anchor: int
) -> tuple[bool, list[int] | None]:
    """Bellman-Ford 求可行距离。

    差约束 x_v - x_u <= w 对应边 u -> v（权 w），松弛式
    dist[v] <= dist[u] + w。节点 anchor 是恒为 0 的虚拟点
    （边界边 d_i <= cap、-d_i <= 0 都连在它上面）。
    只有锚点初始距离为 0，其余为无穷大：这样正权上界边也会被
    正常松弛（全 0 初始化只能检测负环，给不出满足正权约束的距离）。
    跑 node_count-1 轮后第 node_count 轮仍可松弛即存在负环。
    """
    inf = 10**18
    dist = [inf] * node_count
    dist[anchor] = 0
    for _ in range(node_count - 1):
        changed = False
        for u, v, w in edges:
            if dist[u] == inf:
                continue
            cand = dist[u] + w
            if cand < dist[v]:
                dist[v] = cand
                changed = True
        if not changed:
            break
    for u, v, w in edges:
        if dist[u] != inf and dist[u] + w < dist[v]:
            return False, None
    return True, dist


def _area_edges(index: dict[str, int], areas: list[AreaInput]) -> list[Edge]:
    edges: list[Edge] = []
    for a in areas:
        fa = index[a.front_channel]
        ra = index[a.rear_channel]
        # 令 Δ = d_a - d_b。调整后区间 [lo-Δ, hi-Δ] 整体落入 [-tol, tol]：
        #   lo - Δ >= -tol  ->  d_a - d_b <= lo + tol   -> 边 b -> a，权 lo+tol
        #   hi - Δ <=  tol  ->  d_b - d_a <= tol - hi   -> 边 a -> b，权 tol-hi
        edges.append((ra, fa, a.diff_low_ms + a.tolerance_ms))
        edges.append((fa, ra, a.tolerance_ms - a.diff_high_ms))
    return edges


def _try_with_cap(
    *,
    channels: list[ChannelInput],
    index: dict[str, int],
    area_edges: list[Edge],
    cap: int,
) -> tuple[bool, dict[str, int] | None]:
    n = len(channels)
    edges = list(area_edges)
    for c in channels:
        i = index[c.channel_id]
        bound = min(c.delay_cap_ms, cap)
        # d_i <= bound 即 d_i - d_n <= bound（d_n=0）：边 n -> i，权 bound
        edges.append((n, i, bound))
        # d_i >= 0 即 d_n - d_i <= 0：边 i -> n，权 0
        edges.append((i, n, 0))
    ok, dist = _feasible(edges, n + 1, anchor=n)
    if not ok:
        return False, None
    assert dist is not None
    # 边 i -> n（权 0）松弛得 0 <= dist[i]，即所有距离非负；
    # 边 n -> i（权 bound）得 dist[i] <= bound。锚点固定为 0，
    # 因此距离本身就是合法延时，无需（也不能）平移。
    delays = {
        c.channel_id: dist[index[c.channel_id]] for c in channels
    }
    return True, delays


def solve(
    channels: list[ChannelInput], areas: list[AreaInput]
) -> SolveResult:
    """求满足全部座区的非负整数延时，最小化单路最大延时。"""
    _validate_inputs(channels, areas)
    index = {c.channel_id: i for i, c in enumerate(channels)}
    area_edges = _area_edges(index, areas)

    # 没有座区约束：全部给 0 即最优
    if not areas:
        return SolveResult(
            feasible=True,
            delays={c.channel_id: 0 for c in channels},
            max_delay_ms=0,
            infeasible_areas=(),
        )

    max_cap = max(c.delay_cap_ms for c in channels)
    ok, delays = _try_with_cap(
        channels=channels, index=index, area_edges=area_edges, cap=max_cap
    )
    if not ok:
        # 贪心找尽量小的冲突座区子集：逐个尝试移除，移除后可行则保留该座区
        remaining = list(areas)
        conflicting: list[str] = []
        for a in areas:
            trial = [x for x in remaining if x.area_id != a.area_id]
            trial_edges = _area_edges(index, trial)
            edges = list(trial_edges)
            n = len(channels)
            for c in channels:
                i = index[c.channel_id]
                edges.append((n, i, c.delay_cap_ms))
                edges.append((i, n, 0))
            feasible, _ = _feasible(edges, n + 1, anchor=n)
            if feasible:
                # a 是当前冲突所必需的，记下并继续留在集合里
                conflicting.append(a.area_id)
            else:
                remaining = trial
        if not conflicting:
            conflicting = [a.area_id for a in areas]
        return SolveResult(
            feasible=False,
            delays={},
            max_delay_ms=-1,
            infeasible_areas=tuple(conflicting),
        )

    # 二分最小 C（可行性随 C 单调）
    lo, hi = 0, max_cap
    best = delays
    while lo < hi:
        mid = (lo + hi) // 2
        ok, cand = _try_with_cap(
            channels=channels, index=index, area_edges=area_edges, cap=mid
        )
        if ok:
            hi = mid
            best = cand
        else:
            lo = mid + 1
    assert best is not None
    return SolveResult(
        feasible=True,
        delays=best,
        max_delay_ms=max(best.values()),
        infeasible_areas=(),
    )

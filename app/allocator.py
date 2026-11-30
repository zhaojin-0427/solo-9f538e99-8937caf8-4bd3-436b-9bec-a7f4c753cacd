"""配捐试算：在赞助额度约束下求最大配捐总额，并按捐款入账顺序做字典序最优。

问题本质是带项目资格限制的二分网络最大流：

    源点 -> 赞助方（可用额度） -> 捐款（项目可配） -> 汇点（捐款金额上限）

先保证总配捐额最大；总额相同时，依次最大化第 1 笔、第 2 笔……捐款的配捐额。
若仍有并列，再按赞助方登记顺序依次最大化各家出资额。

实现采用最小费用最大流（连续最短路 + Johnson 势能）。费用用一个大进制数编码：
- 高位（n 位）放各笔捐款的配捐额，越靠前的捐款位权越高；
- 低位（S 位）放各赞助方的出资额，越早登记的赞助方位权越高。
进制 B = 待配捐款总额 + 1，大于任何可能的流量，因此不会发生进位，
标量费用的大小比较等价于上述字典序比较。所有金额均为整数分。
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Sequence


@dataclass(frozen=True)
class SponsorInput:
    id: int
    name: str
    available_cents: int
    projects: FrozenSet[str]


@dataclass(frozen=True)
class DonationInput:
    id: int
    donor_name: str
    project: str
    amount_cents: int


@dataclass
class AllocationResult:
    total_cents: int
    # donation_id -> sponsor_id -> cents
    allocations: Dict[int, Dict[int, int]] = field(default_factory=dict)
    sponsor_totals: Dict[int, int] = field(default_factory=dict)

    def donation_total(self, donation_id: int) -> int:
        return sum(self.allocations.get(donation_id, {}).values())


class _Edge:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to: int, rev: int, cap: int, cost: int):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


def _add_edge(
    graph: List[List[_Edge]], src: int, dst: int, cap: int, cost: int
) -> _Edge:
    forward = _Edge(dst, len(graph[dst]), cap, cost)
    backward = _Edge(src, len(graph[src]), 0, -cost)
    graph[src].append(forward)
    graph[dst].append(backward)
    return forward


def _initial_potentials(graph: List[List[_Edge]], source: int) -> List[int]:
    """初始残量图无环，用 SPFA 求最短路作为势能（允许负费用边）。"""

    n = len(graph)
    dist: List[Optional[int]] = [None] * n
    in_queue = [False] * n
    dist[source] = 0
    queue = deque([source])
    in_queue[source] = True
    while queue:
        v = queue.popleft()
        in_queue[v] = False
        dv = dist[v]
        assert dv is not None
        for edge in graph[v]:
            if edge.cap <= 0:
                continue
            nd = dv + edge.cost
            if dist[edge.to] is None or nd < dist[edge.to]:
                dist[edge.to] = nd
                if not in_queue[edge.to]:
                    queue.append(edge.to)
                    in_queue[edge.to] = True
    # 建图时源点可达所有赞助方、捐款与汇点，不会有不可达节点。
    assert all(d is not None for d in dist)
    return [d if d is not None else 0 for d in dist]


def allocate(
    sponsors: Sequence[SponsorInput],
    donations: Sequence[DonationInput],
) -> AllocationResult:
    """求字典序最优配捐方案。donations 必须已按入账顺序排列。"""

    usable_sponsors = [s for s in sponsors if s.available_cents > 0]
    active_donations = [d for d in donations if d.amount_cents > 0]
    result = AllocationResult(total_cents=0)
    result.allocations = {d.id: {} for d in active_donations}
    result.sponsor_totals = {s.id: 0 for s in sponsors}

    if not usable_sponsors or not active_donations:
        return result

    eligible_pairs = [
        (si, di)
        for si, sponsor in enumerate(usable_sponsors)
        for di, donation in enumerate(active_donations)
        if donation.project in sponsor.projects
    ]
    if not eligible_pairs:
        return result

    active_sponsor_idx = {si for si, _ in eligible_pairs}
    active_donation_idx = {di for _, di in eligible_pairs}
    sponsors_by_idx = {
        si: sp for si, sp in enumerate(usable_sponsors) if si in active_sponsor_idx
    }
    donations_by_idx = {
        di: d for di, d in enumerate(active_donations) if di in active_donation_idx
    }

    n = len(active_donations)
    s_total = len(usable_sponsors)
    total_donation = sum(d.amount_cents for d in active_donations)
    base = total_donation + 1  # 严格大于任何可能流量

    # powers[e] = base ** e。最低 s_total 位留给赞助方在完全并列时的次序。
    max_exp = s_total + n - 1
    powers = [1] * (max_exp + 1)
    for i in range(1, max_exp + 1):
        powers[i] = powers[i - 1] * base

    source = 0
    sponsor_node = {si: 1 + k for k, si in enumerate(sorted(active_sponsor_idx))}
    donation_base = 1 + len(sponsor_node)
    donation_node = {
        di: donation_base + k for k, di in enumerate(sorted(active_donation_idx))
    }
    sink = donation_base + len(donation_node)
    graph: List[List[_Edge]] = [[] for _ in range(sink + 1)]

    for si, sponsor in sponsors_by_idx.items():
        _add_edge(graph, source, sponsor_node[si], sponsor.available_cents, 0)
        sponsor_cost = -powers[s_total - 1 - si]
        for di, donation in donations_by_idx.items():
            if donation.project not in sponsor.projects:
                continue
            cap = min(sponsor.available_cents, donation.amount_cents)
            if cap > 0:
                _add_edge(
                    graph,
                    sponsor_node[si],
                    donation_node[di],
                    cap,
                    sponsor_cost,
                )

    for di, donation in donations_by_idx.items():
        # 越靠前的捐款，其贡献位于越高位。
        donation_cost = -powers[s_total + (n - 1 - di)]
        _add_edge(
            graph, donation_node[di], sink, donation.amount_cents, donation_cost
        )

    pot = _initial_potentials(graph, source)
    node_count = sink + 1
    total_flow = 0

    while True:
        # Dijkstra（非负的既约费用）找当前最短路。
        dist: List[Optional[int]] = [None] * node_count
        prev_v = [-1] * node_count
        prev_e = [-1] * node_count
        dist[source] = 0
        heap: List[tuple] = [(0, source)]
        while heap:
            d, v = heapq.heappop(heap)
            if dist[v] is not None and d > dist[v]:
                continue
            pv = pot[v]
            for ei, edge in enumerate(graph[v]):
                if edge.cap <= 0:
                    continue
                to = edge.to
                reduced = edge.cost + pv - pot[to]
                assert reduced >= 0
                nd = d + reduced
                if dist[to] is None or nd < dist[to]:
                    dist[to] = nd
                    prev_v[to] = v
                    prev_e[to] = ei
                    heapq.heappush(heap, (nd, to))

        if dist[sink] is None:
            break

        for v in range(node_count):
            dv = dist[v]
            if dv is not None:
                pot[v] += dv

        # 沿最短路增广。
        add = None
        v = sink
        while v != source:
            pv = prev_v[v]
            pe = prev_e[v]
            assert pv >= 0 and pe >= 0
            edge = graph[pv][pe]
            add = edge.cap if add is None else min(add, edge.cap)
            v = pv
        assert add is not None and add > 0

        v = sink
        while v != source:
            pv = prev_v[v]
            pe = prev_e[v]
            edge = graph[pv][pe]
            edge.cap -= add
            graph[v][edge.rev].cap += add
            v = pv
        total_flow += add

    result.total_cents = total_flow

    # 由 sponsor -> donation 正向边的剩余容量反推实际流量。
    di_to_donation = {di: active_donations[di] for di in donation_node}
    node_to_di = {node: di for di, node in donation_node.items()}
    for si, node in sponsor_node.items():
        sponsor = usable_sponsors[si]
        for edge in graph[node]:
            di = node_to_di.get(edge.to)
            if di is None:
                continue
            donation = di_to_donation[di]
            original = min(sponsor.available_cents, donation.amount_cents)
            used = original - edge.cap
            if used > 0:
                result.allocations[donation.id][sponsor.id] = used
                result.sponsor_totals[sponsor.id] = (
                    result.sponsor_totals.get(sponsor.id, 0) + used
                )

    return result

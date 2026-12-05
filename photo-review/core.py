"""多数关系核心算法（纯函数，不依赖 Flask / 数据库）。

- compute_pairwise: 两两比较，只统计同一评委对两件作品都打过分的票；同分弃权。
- find_cycle:       在多数关系有向图中找出一条环。
- topo_order:       无环时给出满足全部多数胜负的一种先后次序。
- analyze:          整场合核算，含"去掉每位评委全部评分"的复核名单分析。
"""
import heapq


def compute_pairwise(work_ids, judge_ids, scores):
    """对每一对作品统计多数票。

    scores: {(judge_id, work_id): float}
    返回列表，每项:
        {a, b, votes_a, votes_b, tie, no_score, winner}
    winner 为得票严格较多的一方；票数相等（含 0:0）时为 None（无多数）。
    """
    pairs = []
    for i, a in enumerate(work_ids):
        for b in work_ids[i + 1:]:
            votes_a = votes_b = tie = no_score = 0
            for j in judge_ids:
                sa = scores.get((j, a))
                sb = scores.get((j, b))
                if sa is None or sb is None:
                    no_score += 1          # 该评委未同时给两件作品打分，不参与
                elif sa > sb:
                    votes_a += 1
                elif sb > sa:
                    votes_b += 1
                else:
                    tie += 1               # 同分，弃权
            if votes_a > votes_b:
                winner = a
            elif votes_b > votes_a:
                winner = b
            else:
                winner = None
            pairs.append({
                "a": a, "b": b,
                "votes_a": votes_a, "votes_b": votes_b,
                "tie": tie, "no_score": no_score,
                "winner": winner,
            })
    return pairs


def edges_of(pairs):
    """从两两比较结果得到多数胜负有向边列表 [(胜方, 负方), ...]。"""
    edges = []
    for p in pairs:
        w = p["winner"]
        if w is None:
            continue
        loser = p["b"] if w == p["a"] else p["a"]
        edges.append((w, loser))
    return edges


def find_cycle(node_ids, edges):
    """若多数关系成环，返回一条冲突环（节点序列，首尾相同）；否则返回 None。"""
    adj = {n: [] for n in node_ids}
    for u, v in edges:
        adj[u].append(v)
    order = {n: i for i, n in enumerate(node_ids)}
    for u in adj:
        adj[u].sort(key=order.get)       # 确定性输出，便于复核

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in node_ids}
    stack = []
    found = []

    def dfs(u):
        color[u] = GRAY
        stack.append(u)
        for w in adj[u]:
            if found:
                return
            if color[w] == GRAY:         # 回边，栈中即环
                idx = stack.index(w)
                found.extend(stack[idx:] + [w])
                return
            if color[w] == WHITE:
                dfs(w)
        stack.pop()
        color[u] = BLACK

    for n in node_ids:
        if found:
            break
        if color[n] == WHITE:
            dfs(n)
    return found or None


def topo_order(node_ids, edges):
    """无环时返回一个满足全部多数胜负的先后次序（Kahn 拓扑排序）；有环返回 None。"""
    adj = {n: [] for n in node_ids}
    indeg = {n: 0 for n in node_ids}
    for u, v in edges:
        adj[u].append(v)
        indeg[v] += 1
    order = {n: i for i, n in enumerate(node_ids)}
    heap = [(order[n], n) for n in node_ids if indeg[n] == 0]
    heapq.heapify(heap)
    result = []
    while heap:
        _, u = heapq.heappop(heap)
        result.append(u)
        for w in adj[u]:
            indeg[w] -= 1
            if indeg[w] == 0:
                heapq.heappush(heap, (order[w], w))
    if len(result) != len(node_ids):
        return None
    return result


def analyze(work_ids, judge_ids, scores):
    """整场合核算。

    返回 dict:
        pairwise   两两比较明细
        edges      多数胜负边
        has_cycle  多数关系是否成环
        cycle      一条冲突环（无环为 None）
        order      无环时满足全部多数胜负的一种顺序（有环为 None）
        review     复核名单：仅当全场有环时，逐个去掉每位评委的全部评分，
                   只有"去掉后全场从有环变成无环"的评委才列入，
                   并附去掉后满足各对多数胜负的一种顺序。
    """
    pairs = compute_pairwise(work_ids, judge_ids, scores)
    edges = edges_of(pairs)
    cycle = find_cycle(work_ids, edges)
    report = {
        "pairwise": pairs,
        "edges": edges,
        "has_cycle": cycle is not None,
        "cycle": cycle,
        "order": None if cycle else topo_order(work_ids, edges),
        "review": [],
    }
    if cycle is not None:
        for j in judge_ids:
            rest = [x for x in judge_ids if x != j]
            reduced = {k: v for k, v in scores.items() if k[0] != j}
            r_edges = edges_of(compute_pairwise(work_ids, rest, reduced))
            if find_cycle(work_ids, r_edges) is None:
                report["review"].append({
                    "judge": j,
                    "order": topo_order(work_ids, r_edges),
                    "edges": r_edges,
                })
    return report

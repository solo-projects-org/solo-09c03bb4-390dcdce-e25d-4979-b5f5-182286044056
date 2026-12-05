#!/usr/bin/env python3
"""core.py 单元测试（纯标准库，直接运行：python3 tests/test_core.py）"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402

FAILED = []


def check(name, cond, extra=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILED.append(name)


def order_ok(edges, order):
    pos = {n: i for i, n in enumerate(order)}
    return all(pos[w] < pos[l] for w, l in edges)


# ---------- compute_pairwise ----------
# 评委1只给作品A打分（不参与 A-B）；评委2同分（弃权）；评委3 A高；评委4 B高
pairs = core.compute_pairwise(
    ["A", "B"], [1, 2, 3, 4],
    {(1, "A"): 9, (2, "A"): 5, (2, "B"): 5, (3, "A"): 8, (3, "B"): 6,
     (4, "A"): 6, (4, "B"): 8})
p = pairs[0]
check("只比较都打过分的评委：no_score=1", p["no_score"] == 1)
check("同分弃权：tie=1", p["tie"] == 1)
check("票数相等则无多数", p["winner"] is None and p["votes_a"] == p["votes_b"] == 1)

pairs = core.compute_pairwise(["A", "B"], [1, 2], {(1, "A"): 9, (1, "B"): 1,
                                                   (2, "A"): 9, (2, "B"): 1})
check("2:0 多数胜", pairs[0]["winner"] == "A")

pairs = core.compute_pairwise(["A", "B"], [1], {})
check("无人同评则无多数", pairs[0]["winner"] is None and pairs[0]["no_score"] == 1)

# ---------- find_cycle / topo_order ----------
edges = [("A", "B"), ("B", "C"), ("C", "A")]
cyc = core.find_cycle(["A", "B", "C"], edges)
check("找出一条冲突环", cyc is not None and cyc[0] == cyc[-1] and len(cyc) == 4,
      str(cyc))
check("有环时 topo_order 返回 None", core.topo_order(["A", "B", "C"], edges) is None)

edges_dag = [("A", "B"), ("B", "C"), ("A", "C"), ("C", "D")]
check("无环时 find_cycle 返回 None",
      core.find_cycle(["A", "B", "C", "D"], edges_dag) is None)
order = core.topo_order(["A", "B", "C", "D"], edges_dag)
check("无环时给出满足全部多数胜负的顺序", order is not None
      and order_ok(edges_dag, order), str(order))

# 自环不计（同一作品不会与自己比较），空图无环
check("空关系无环且顺序为作品原序",
      core.topo_order(["X", "Y"], []) == ["X", "Y"])

# ---------- analyze：样例（晨曦/群山/港湾 成环，荒原全败，己只评荒原） ----------
W = [1, 2, 3, 4]           # 1=晨曦 2=群山 3=港湾 4=荒原
J = [1, 2, 3, 4, 5, 6]     # 甲乙丙丁戊己
S = {(1, 1): 9, (1, 2): 8, (1, 3): 7, (1, 4): 1,
     (2, 1): 9, (2, 2): 8, (2, 3): 7, (2, 4): 1,
     (3, 1): 7, (3, 2): 9, (3, 3): 8, (3, 4): 1,
     (4, 1): 8, (4, 2): 7, (4, 3): 9, (4, 4): 1,
     (5, 1): 7, (5, 2): 8, (5, 3): 9, (5, 4): 1,
     (6, 4): 8}
rep = core.analyze(W, J, S)
check("样例多数关系成环", rep["has_cycle"] is True)
check("样例环由 1/2/3 构成", set(rep["cycle"]) == {1, 2, 3})
check("有环时整体顺序为 None", rep["order"] is None)
review_judges = {r["judge"] for r in rep["review"]}
check("复核名单为 {1,2,3,4,5}（去掉后由有环变无环）",
      review_judges == {1, 2, 3, 4, 5}, str(sorted(review_judges)))
check("己(6)不在复核名单（去掉后环仍在）", 6 not in review_judges)
check("复核名单所给顺序均满足去掉后各对多数胜负",
      all(order_ok(r["edges"], r["order"]) and set(r["order"]) == set(W)
          for r in rep["review"]))

# 去掉己后仍有环（直接验证）
S_no6 = {k: v for k, v in S.items() if k[0] != 6}
e_no6 = core.edges_of(core.compute_pairwise(W, J[:5], S_no6))
check("直接验证：去掉己后仍有环", core.find_cycle(W, e_no6) is not None)

# ---------- analyze：无环情形 ----------
S2 = {(1, "A"): 9, (1, "B"): 8, (1, "C"): 7,
      (2, "A"): 9, (2, "B"): 8, (2, "C"): 7,
      (3, "A"): 8, (3, "B"): 9, (3, "C"): 7}
rep2 = core.analyze(["A", "B", "C"], [1, 2, 3], S2)
check("无环时 has_cycle=False 且 cycle 为 None",
      rep2["has_cycle"] is False and rep2["cycle"] is None)
check("无环时给出满足全部多数胜负的顺序",
      rep2["order"] is not None and order_ok(rep2["edges"], rep2["order"]))
check("无环时复核名单为空", rep2["review"] == [])

print(f"\n共 {len(FAILED)} 项失败" if FAILED else "\n全部通过")
sys.exit(1 if FAILED else 0)

"""票册（只有两两比较结果）核对与试算（纯函数，不依赖 Flask / 数据库）。

票册 CSV 四列：评委、作品甲、作品乙、结果（甲胜 / 乙胜 / 同分 / 缺分）。
核对目标：
1. 按已登记名单，每位评委的每一对作品恰有一行；
2. 对每位评委构造一组示例评分（每件作品整数分或留空），按正式评分口径
   （同一评委对两件作品都打过分的票才参与；高分胜、同分弃权、留空即缺分）
   逐行复现票册；
3. 若某位评委的票册无法由任何一组评分复现，指出评委与能说明冲突的原表行号。

试算口径与正式报告一致：逐对统计多数票（甲胜得甲票、乙胜得乙票、同分弃权、
缺分不参与），票多者多数胜；成环时给出一条冲突环；复核名单为“去掉其全部
评分后全场由有环变无环”的评委。试算只读票册，不碰正式评分、草稿与报告。
"""
import csv
import heapq
import io

import core

RESULT_A = "甲胜"
RESULT_B = "乙胜"
RESULT_TIE = "同分"
RESULT_MISSING = "缺分"
RESULTS = (RESULT_A, RESULT_B, RESULT_TIE, RESULT_MISSING)

_HEADER_FIRST = {"评委", "judge", "Judge", "评审"}
_HEADER_LAST = {"结果", "胜负", "result", "Result"}


# --------------------------------------------------------------------------
# CSV 解析
# --------------------------------------------------------------------------

def parse_csv(text):
    """解析 CSV 文本。

    返回 (rows, errors, meta)：
      rows   每行 {"row_no", "judge", "work_a", "work_b", "result"}，
             row_no 为 CSV 物理行号（含表头，从 1 开始）；
      errors 解析层面的错误（列数不对、空文件）；
      meta   {"header": 是否跳过表头}。

    表头可选；首行若像“评委,作品甲,作品乙,结果”则跳过。
    空行跳过（若某对作品因此缺失，会在后续名单核对中报出）。
    """
    rows = []
    errors = []
    meta = {"header": False}
    body = text.lstrip("﻿")
    reader = csv.reader(io.StringIO(body))
    first_seen = False
    for raw in reader:
        line_no = reader.line_num
        if not raw or all(c.strip().strip("　") == "" for c in raw):
            continue
        if not first_seen:
            first_seen = True
            if len(raw) == 4 and (
                    raw[0].strip() in _HEADER_FIRST or raw[3].strip() in _HEADER_LAST):
                meta["header"] = True
                continue
        if len(raw) != 4:
            errors.append(_error(
                "bad_columns",
                f"第 {line_no} 行应为 4 列（评委、作品甲、作品乙、结果），实际 {len(raw)} 列",
                row_nos=[line_no],
                detail={"raw": raw},
            ))
            continue
        judge, work_a, work_b, result = (
            c.strip().strip("　") for c in raw)
        rows.append({
            "row_no": line_no,
            "judge": judge,
            "work_a": work_a,
            "work_b": work_b,
            "result": result,
        })
    if not first_seen:
        errors.append(_error("empty", "CSV 没有数据行"))
    return rows, errors, meta


# --------------------------------------------------------------------------
# 名单核对 + 逐评委一致性 + 示例评分 + 试算
# --------------------------------------------------------------------------

def check_and_build(raw_rows, judges, works, created_at):
    """核对整批票册；全部通过才返回示例评分与试算报告。

    judges / works 为已登记名单中的名称（保持登记顺序）。
    返回 dict:
      errors        错误列表；非空即整批退回
      example_scores [{"judge": 名称, "scores": {作品: 整数或 None}}]
      report        试算报告（结构同正式报告）
      checks        {"expected_rows", "actual_rows", "valid_rows"}
    """
    errors = []
    judge_set = set(judges)
    work_set = set(works)
    pair_list = _pairs(works)

    # ---- 逐行基础校验 ----
    valid_rows = []
    for r in raw_rows:
        bad = False
        if r["judge"] not in judge_set:
            errors.append(_error(
                "unknown_judge",
                f"第 {r['row_no']} 行：评委「{r['judge']}」不在已登记名单",
                judge=r["judge"], row_nos=[r["row_no"]], detail={"row": r}))
            bad = True
        for label, name in (("作品甲", r["work_a"]), ("作品乙", r["work_b"])):
            if name not in work_set:
                errors.append(_error(
                    "unknown_work",
                    f"第 {r['row_no']} 行：{label}「{name}」不在已登记名单",
                    judge=r["judge"], row_nos=[r["row_no"]], detail={"row": r}))
                bad = True
        if r["work_a"] == r["work_b"]:
            errors.append(_error(
                "same_work",
                f"第 {r['row_no']} 行：作品甲与作品乙相同（「{r['work_a']}」）",
                judge=r["judge"], row_nos=[r["row_no"]], detail={"row": r}))
            bad = True
        if r["result"] not in RESULTS:
            errors.append(_error(
                "bad_result",
                f"第 {r['row_no']} 行：结果「{r['result']}」不是 甲胜/乙胜/同分/缺分 之一",
                judge=r["judge"], row_nos=[r["row_no"]], detail={"row": r}))
            bad = True
        if not bad:
            valid_rows.append(r)

    # ---- 每位评委 × 每对作品恰有一行 ----
    by_pair = {}
    for r in valid_rows:
        key = (r["judge"], _pair_key(r["work_a"], r["work_b"]))
        by_pair.setdefault(key, []).append(r)

    for (judge, pair), rs in by_pair.items():
        if len(rs) > 1:
            errors.append(_error(
                "duplicate_pair",
                f"评委「{judge}」：第 {'、'.join(str(x['row_no']) for x in rs)} 行"
                f"重复填写同一对作品（{pair[0]} / {pair[1]}），每对作品应恰有一行",
                judge=judge,
                row_nos=[x["row_no"] for x in rs],
                detail={"rows": _row_details(rs)},
            ))

    for judge in judges:
        missing = []
        for a, b in pair_list:
            rs = by_pair.get((judge, _pair_key(a, b)), [])
            if not rs:
                missing.append(f"{a}/{b}")
        if missing:
            shown = "、".join(missing[:8])
            more = f" 等 {len(missing)} 对" if len(missing) > 8 else ""
            errors.append(_error(
                "missing_rows",
                f"评委「{judge}」：缺少 {len(missing)} 对作品的行（{shown}{more}）",
                judge=judge,
            ))

    # ---- 只对结构完整的评委做一致性核对 ----
    def complete(j):
        return all(len(by_pair.get((j, _pair_key(a, b)), [])) == 1
                   for a, b in pair_list)

    example_scores = []
    for judge in judges:
        if not complete(judge):
            continue
        judge_rows = [by_pair[(judge, _pair_key(a, b))][0]
                      for a, b in pair_list]
        j_errors, scores = _check_judge(judge, judge_rows, works, pair_list)
        if j_errors:
            errors.extend(j_errors)
        else:
            example_scores.append({"judge": judge, "scores": scores})

    if errors:
        return {
            "errors": errors,
            "example_scores": None,
            "report": None,
            "checks": _checks(judges, works, raw_rows, valid_rows),
        }

    # ---- 安全网：用示例评分重新逐行推导，确认与票册完全一致 ----
    for entry in example_scores:
        judge = entry["judge"]
        scores = entry["scores"]
        for a, b in pair_list:
            r = by_pair[(judge, _pair_key(a, b))][0]
            got = _reproduce(scores, r["work_a"], r["work_b"])
            if got != r["result"]:
                errors.append(_error(
                    "reproduce_mismatch",
                    f"评委「{judge}」第 {r['row_no']} 行：示例评分复现为「{got}」，"
                    f"票册为「{r['result']}」",
                    judge=judge, row_nos=[r["row_no"]], detail={"row": r}))

    if errors:
        return {
            "errors": errors,
            "example_scores": None,
            "report": None,
            "checks": _checks(judges, works, raw_rows, valid_rows),
        }

    report = build_trial_report(judges, works, valid_rows, created_at)
    return {
        "errors": [],
        "example_scores": example_scores,
        "report": report,
        "checks": _checks(judges, works, raw_rows, valid_rows),
    }


def _check_judge(judge, rows, works, pair_list):
    """核对一位评委的票册能否由一组整数分/留空复现。

    返回 (errors, scores)；scores 为 {作品: int|None}。
    """
    errors = []
    present = set()
    evidence = {}
    for r in rows:
        if r["result"] != RESULT_MISSING:
            for w in (r["work_a"], r["work_b"]):
                present.add(w)
                evidence.setdefault(w, r)

    # 缺分行：两端都应参与评分时，矛盾
    for r in rows:
        if r["result"] == RESULT_MISSING:
            if r["work_a"] in present and r["work_b"] in present:
                e1 = evidence[r["work_a"]]
                e2 = evidence[r["work_b"]]
                involved = sorted(
                    {id(x): x for x in (r, e1, e2)}.values(),
                    key=lambda x: x["row_no"])
                errors.append(_error(
                    "present_conflict",
                    f"评委「{judge}」：第 {r['row_no']} 行填「缺分」，但第 "
                    f"{e1['row_no']} 行与第 {e2['row_no']} 行表明"
                    f"「{r['work_a']}」「{r['work_b']}」都应有分，二者又同时出现，"
                    f"缺分无法成立",
                    judge=judge,
                    row_nos=[r["row_no"], e1["row_no"], e2["row_no"]],
                    detail={"rows": _row_details(involved)},
                ))

    # 同分合并；胜负建边
    parent = {w: w for w in present}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    tie_adj = {w: [] for w in present}
    for r in rows:
        if r["result"] == RESULT_TIE:
            a, b = r["work_a"], r["work_b"]
            tie_adj[a].append((b, r))
            tie_adj[b].append((a, r))
            union(a, b)

    strict_rows = []
    for r in rows:
        if r["result"] == RESULT_A:
            strict_rows.append((r["work_a"], r["work_b"], r))
        elif r["result"] == RESULT_B:
            strict_rows.append((r["work_b"], r["work_a"], r))

    comp = {w: find(w) for w in present}
    comp_works = {}
    for w in present:
        comp_works.setdefault(comp[w], []).append(w)
    work_order = {w: i for i, w in enumerate(works)}
    comp_key = {c: min(work_order[w] for w in ws)
                for c, ws in comp_works.items()}

    edge_row = {}
    for winner, loser, r in strict_rows:
        u, v = comp[winner], comp[loser]
        cur = edge_row.get((u, v))
        if cur is None or r["row_no"] < cur["row_no"]:
            edge_row[(u, v)] = r

    adj = {c: [] for c in comp_works}
    for (u, v) in edge_row:
        adj[u].append(v)
    for u in adj:
        adj[u].sort(key=lambda c: comp_key[c])

    cycle = _component_cycle(sorted(comp_works, key=lambda c: comp_key[c]), adj)
    if cycle:
        conflict_nos = set()
        anchors = {c: set() for c in comp_works}
        for i in range(len(cycle) - 1):
            u, v = cycle[i], cycle[i + 1]
            r = edge_row[(u, v)]
            conflict_nos.add(r["row_no"])
            anchors[u].add(r["work_a"] if r["result"] == RESULT_A else r["work_b"])
            anchors[v].add(r["work_b"] if r["result"] == RESULT_A else r["work_a"])
        # 同一分量内的端点由同分行串起来
        for comp_id, ws in anchors.items():
            if not ws:
                continue
            ws = sorted(ws, key=lambda w: work_order[w])
            base = ws[0]
            for other in ws[1:]:
                for tr in _tie_path(tie_adj, base, other, work_order):
                    conflict_nos.add(tr["row_no"])
        conflict_rows = [r for r in rows if r["row_no"] in conflict_nos]
        conflict_rows.sort(key=lambda x: x["row_no"])
        errors.append(_error(
            "cycle",
            f"评委「{judge}」：第 "
            f"{'、'.join(str(x['row_no']) for x in conflict_rows)} 行的胜负/同分关系"
            f"互相矛盾（形成循环），无法用任何一组整数分复现",
            judge=judge,
            row_nos=[x["row_no"] for x in conflict_rows],
            detail={"rows": _row_details(conflict_rows)},
        ))

    if errors:
        return errors, None

    # 按分量拓扑序给整数分：胜方分数必须更高
    indeg = {c: 0 for c in comp_works}
    for (u, v) in edge_row:
        indeg[v] += 1
    heap = [(comp_key[c], c) for c in comp_works if indeg[c] == 0]
    heapq.heapify(heap)
    topo = []
    while heap:
        _, c = heapq.heappop(heap)
        topo.append(c)
        for v in adj[c]:
            indeg[v] -= 1
            if indeg[v] == 0:
                heapq.heappush(heap, (comp_key[v], v))
    if len(topo) != len(comp_works):
        # 理论上被上面的环检测挡住；保留安全返回
        return [_error(
            "cycle",
            f"评委「{judge}」：胜负关系存在循环，无法构造示例评分",
            judge=judge)], None

    k = len(comp_works)
    comp_score = {c: k - i for i, c in enumerate(topo)}
    scores = {w: (comp_score[comp[w]] if w in present else None)
              for w in works}
    return [], scores


def build_trial_report(judges, works, rows, created_at):
    """按正式报告口径，从票册直接试算多数关系与复核名单。"""
    pair_list = _pairs(works)
    by_pair = {(r["judge"], _pair_key(r["work_a"], r["work_b"])): r
               for r in rows}

    def relations(active_judges):
        pairwise = []
        for a, b in pair_list:
            votes_a = votes_b = tie = no_score = 0
            for j in active_judges:
                r = by_pair[(j, _pair_key(a, b))]
                if r["result"] == RESULT_MISSING:
                    no_score += 1
                elif r["result"] == RESULT_TIE:
                    tie += 1
                else:
                    winner = (r["work_a"] if r["result"] == RESULT_A
                              else r["work_b"])
                    if winner == a:
                        votes_a += 1
                    else:
                        votes_b += 1
            if votes_a > votes_b:
                winner = a
            elif votes_b > votes_a:
                winner = b
            else:
                winner = None
            pairwise.append({
                "a": a, "b": b,
                "votes_a": votes_a, "votes_b": votes_b,
                "tie": tie, "no_score": no_score,
                "winner": winner,
            })
        return pairwise

    def edges_of(pairwise):
        edges = []
        for p in pairwise:
            if p["winner"] is None:
                continue
            loser = p["b"] if p["winner"] == p["a"] else p["a"]
            edges.append((p["winner"], loser))
        return edges

    pairwise = relations(judges)
    edges = edges_of(pairwise)
    cycle = core.find_cycle(works, edges)
    report = {
        "generated_at": created_at,
        "works": list(works),
        "judges": list(judges),
        "pairwise": pairwise,
        "edges": [list(e) for e in edges],
        "has_cycle": cycle is not None,
        "cycle": cycle,
        "order": None if cycle else core.topo_order(works, edges),
        "review": [],
    }
    if cycle is not None:
        for j in judges:
            rest = [x for x in judges if x != j]
            r_edges = edges_of(relations(rest))
            if core.find_cycle(works, r_edges) is None:
                report["review"].append({
                    "judge": j,
                    "order": core.topo_order(works, r_edges),
                    "edges": [list(e) for e in r_edges],
                })
    return report


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _pairs(works):
    return [(works[i], works[j])
            for i in range(len(works)) for j in range(i + 1, len(works))]


def _pair_key(a, b):
    return (a, b) if a <= b else (b, a)


def _reproduce(scores, a, b):
    sa, sb = scores.get(a), scores.get(b)
    if sa is None or sb is None:
        return RESULT_MISSING
    if sa > sb:
        return RESULT_A
    if sb > sa:
        return RESULT_B
    return RESULT_TIE


def _component_cycle(nodes, adj):
    """在分量图上找一条环，返回 [c0, c1, ..., c0]，无环返回 None。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in nodes}
    stack = []
    found = []

    def dfs(u):
        color[u] = GRAY
        stack.append(u)
        for v in adj.get(u, []):
            if found:
                return
            if color[v] == GRAY:
                idx = stack.index(v)
                found.extend(stack[idx:] + [v])
                return
            if color[v] == WHITE:
                dfs(v)
        stack.pop()
        color[u] = BLACK

    for n in nodes:
        if found:
            break
        if color[n] == WHITE:
            dfs(n)
    return found or None


def _tie_path(tie_adj, start, goal, work_order):
    """同分图上从 start 到 goal 的最短路径，返回路径上的原表行。"""
    if start == goal:
        return []
    queue = [start]
    parent = {start: None}
    while queue:
        u = queue.pop(0)
        nbrs = sorted(tie_adj.get(u, []),
                      key=lambda x: (x[1]["row_no"], work_order[x[0]]))
        for v, r in nbrs:
            if v in parent:
                continue
            parent[v] = (u, r)
            if v == goal:
                out = []
                cur = v
                while parent[cur] is not None:
                    prev, row = parent[cur]
                    out.append(row)
                    cur = prev
                return out
            queue.append(v)
    return []


def _row_details(rows):
    out = []
    for r in sorted(rows, key=lambda x: x["row_no"]):
        if r["result"] == RESULT_A:
            relation = f"{r['work_a']} > {r['work_b']}"
        elif r["result"] == RESULT_B:
            relation = f"{r['work_b']} > {r['work_a']}"
        elif r["result"] == RESULT_TIE:
            relation = f"{r['work_a']} = {r['work_b']}"
        else:
            relation = "缺分（至少一方留空）"
        out.append({
            "row_no": r["row_no"],
            "judge": r["judge"],
            "work_a": r["work_a"],
            "work_b": r["work_b"],
            "result": r["result"],
            "relation": relation,
        })
    return out


def _checks(judges, works, raw_rows, valid_rows):
    return {
        "expected_rows": len(judges) * len(_pairs(works)),
        "actual_rows": len(raw_rows),
        "valid_rows": len(valid_rows),
    }


def _error(kind, message, judge=None, row_nos=None, detail=None):
    return {
        "kind": kind,
        "judge": judge,
        "row_nos": list(row_nos or []),
        "message": message,
        "detail": detail or {},
    }

#!/usr/bin/env python3
"""端到端自测：启动一个使用临时数据库的服务实例，验证全部关键行为。

覆盖：
  1. 录入评分（待生效）→ 核算 → 报告生效；生效前查不到新评分
  2. 多数关系成环，报告给出一条冲突环
  3. 复核名单：去掉后由有环变无环的评委才列入，且所给顺序满足去掉后各对多数胜负
  4. 改分、撤分经核算后生效
  5. 核算期间（delay）查询仍见上一份报告与旧评分（WAL 读写并发）
  6. 核算失败（inject_failure）时评分与报告都照旧（事务回滚）
  7. 票册核对：通过则整体换上；退回则指出评委与冲突原表行号，且不换批次、
     上次通过的票册/示例评分/试算报告仍可查；试算不改正式评分、草稿与报告。

用法：python3 scripts/selftest.py
"""
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 8791
BASE = f"http://127.0.0.1:{PORT}"

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  [{extra}]" if extra else ""))


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except json.JSONDecodeError:
            return e.code, {}


def wait_ready(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st, _ = req("GET", "/api/state")
            if st == 200:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def order_ok(edges, order):
    """顺序是否满足全部多数胜负边。"""
    pos = {name: i for i, name in enumerate(order)}
    return all(pos[w] < pos[l] for w, l in edges)


def main():
    tmp = tempfile.mkdtemp(prefix="photo-review-test-")
    env = dict(os.environ, APP_DB=os.path.join(tmp, "t.db"), PORT=str(PORT))
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "app.py")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        if not wait_ready():
            print("服务未能启动")
            return 1
        run_tests()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n共 {len(CHECKS)} 项检查，失败 {len(failed)} 项")
    return 1 if failed else 0


def run_tests():
    # ---------- 1. 登记 + 录入（待生效） ----------
    ids_j, ids_w = {}, {}
    for name in ["甲", "乙", "丙", "丁", "戊", "己"]:
        st, r = req("POST", "/api/judges", {"name": name})
        check(f"添加评委 {name}", st == 200, str(r))
        ids_j[name] = r.get("id")
    for title in ["晨曦", "群山", "港湾", "荒原"]:
        st, r = req("POST", "/api/works", {"title": title})
        check(f"添加作品 {title}", st == 200, str(r))
        ids_w[title] = r.get("id")

    st, r = req("POST", "/api/judges", {"name": "甲"})
    check("重复评委返回 409", st == 409)

    scores = {
        "甲": {"晨曦": 9, "群山": 8, "港湾": 7, "荒原": 1},
        "乙": {"晨曦": 9, "群山": 8, "港湾": 7, "荒原": 1},
        "丙": {"晨曦": 7, "群山": 9, "港湾": 8, "荒原": 1},
        "丁": {"晨曦": 8, "群山": 7, "港湾": 9, "荒原": 1},
        "戊": {"晨曦": 7, "群山": 8, "港湾": 9, "荒原": 1},
        "己": {"荒原": 8},
    }
    n = 0
    for j, ws in scores.items():
        for w, s in ws.items():
            st, r = req("PUT", "/api/scores",
                        {"judge_id": ids_j[j], "work_id": ids_w[w], "score": s})
            assert st == 200, r
            n += 1
    st, state = req("GET", "/api/state")
    check("录入 21 条全部进入待生效", len(state["pending"]) == 21,
          f"pending={len(state['pending'])}")
    check("核算前生效评分为空（评分与报告一起生效）", len(state["scores"]) == 0)

    st, r = req("PUT", "/api/scores", {"judge_id": 999, "work_id": 1, "score": 5})
    check("给不存在的评委打分返回 404", st == 404)
    st, r = req("PUT", "/api/scores",
                {"judge_id": ids_j["甲"], "work_id": ids_w["晨曦"], "score": "abc"})
    check("非数字分数返回 400", st == 400)

    # ---------- 2. 核算 → 成环 + 复核名单 ----------
    st, rep = req("POST", "/api/settle")
    check("首次核算成功", st == 200, str(rep.get("error", "")))
    check("多数关系成环", rep.get("has_cycle") is True)
    cyc = rep.get("cycle") or []
    check("给出一条冲突环（首尾相同、长度为4）",
          len(cyc) == 4 and cyc[0] == cyc[-1], " → ".join(cyc))
    check("环由 晨曦/群山/港湾 构成", set(cyc) == {"晨曦", "群山", "港湾"})

    pw = {(p["a"], p["b"]): p for p in rep["pairwise"]}
    p = pw[("晨曦", "群山")]
    check("晨曦vs群山 3:2 晨曦胜", p["votes_a"] == 3 and p["votes_b"] == 2
          and p["winner"] == "晨曦", json.dumps(p, ensure_ascii=False))
    p = pw[("晨曦", "港湾")]
    check("港湾vs晨曦 3:2 港湾胜", p["votes_a"] == 2 and p["votes_b"] == 3
          and p["winner"] == "港湾")
    p = pw[("晨曦", "荒原")]
    check("晨曦vs荒原 5:0（己未同评不计）", p["votes_a"] == 5
          and p["no_score"] == 1 and p["winner"] == "晨曦")

    review_judges = {r["judge"] for r in rep["review"]}
    check("复核名单 = {甲,乙,丙,丁,戊}", review_judges == {"甲", "乙", "丙", "丁", "戊"},
          ",".join(sorted(review_judges)))
    check("己不在复核名单（去掉己环仍在）", "己" not in review_judges)
    all_orders_ok = all(
        set(r["order"]) == {"晨曦", "群山", "港湾", "荒原"}
        and order_ok(r["edges"], r["order"]) for r in rep["review"])
    check("每位复核评委所给顺序满足去掉后各对多数胜负", all_orders_ok)

    st, state = req("GET", "/api/state")
    check("核算后 21 条评分生效", len(state["scores"]) == 21)
    check("核算后待生效清空", len(state["pending"]) == 0)

    # ---------- 3. 改分（待生效 → 核算后生效） ----------
    st, _ = req("PUT", "/api/scores",
                {"judge_id": ids_j["甲"], "work_id": ids_w["晨曦"], "score": 6})
    st, state = req("GET", "/api/state")
    eff = {(s["judge"], s["work"]): s["score"] for s in state["scores"]}
    check("改分未核算前生效分不变", eff[("甲", "晨曦")] == 9)
    check("待生效中有这条改分",
          any(p["judge"] == "甲" and p["work"] == "晨曦" and p["score"] == 6
              for p in state["pending"]))
    st, rep1 = req("GET", "/api/report")
    check("改分未核算前报告仍是上一份", rep1.get("id") == rep["id"])

    st, rep2 = req("POST", "/api/settle")
    check("第二次核算成功", st == 200)
    st, state = req("GET", "/api/state")
    eff = {(s["judge"], s["work"]): s["score"] for s in state["scores"]}
    check("核算后改分生效（甲给晨曦=6）", eff[("甲", "晨曦")] == 6)
    # 甲改分后：群山>晨曦 3:2、群山>港湾 3:2、港湾>晨曦 5:0 → 无环
    check("改分后多数关系变为无环", rep2.get("has_cycle") is False)
    check("无环时给出满足全部多数胜负的顺序",
          rep2.get("order") and order_ok(rep2["edges"], rep2["order"]),
          " ＞ ".join(rep2.get("order") or []))
    check("无环时复核名单为空", rep2.get("review") == [])

    # ---------- 4. 失败回滚：评分与报告照旧 ----------
    st, _ = req("PUT", "/api/scores",
                {"judge_id": ids_j["乙"], "work_id": ids_w["晨曦"], "score": 6})
    st, r = req("POST", "/api/settle?inject_failure=1")
    check("注入失败时核算返回 500", st == 500, str(r.get("error", ""))[:40])
    st, state = req("GET", "/api/state")
    eff = {(s["judge"], s["work"]): s["score"] for s in state["scores"]}
    check("失败后生效评分照旧（乙给晨曦仍为9）", eff[("乙", "晨曦")] == 9)
    check("失败后待生效修改保留", len(state["pending"]) == 1)
    st, rep3 = req("GET", "/api/report")
    check("失败后报告照旧（仍是上一份）", rep3.get("id") == rep2["id"])

    # ---------- 5. 核算期间仍可查上一份（读写并发） ----------
    before_id = rep3["id"]
    holder = {}

    def slow_settle():
        holder["resp"] = req("POST", "/api/settle?delay=2")

    t = threading.Thread(target=slow_settle)
    t.start()
    time.sleep(0.8)  # 确保对方已进入核算事务
    st, rep_during = req("GET", "/api/report")
    check("核算期间查到的仍是上一份报告", rep_during.get("id") == before_id)
    st, state_during = req("GET", "/api/state")
    eff_during = {(s["judge"], s["work"]): s["score"] for s in state_during["scores"]}
    check("核算期间生效评分仍是旧值", eff_during[("乙", "晨曦")] == 9)
    t.join()
    st, rep4 = holder["resp"]
    check("慢核算最终成功", st == 200)
    check("核算完成后新报告生效", rep4.get("id") == before_id + 1)
    st, state = req("GET", "/api/state")
    eff = {(s["judge"], s["work"]): s["score"] for s in state["scores"]}
    check("核算完成后改分生效（乙给晨曦=6）", eff[("乙", "晨曦")] == 6)

    # ---------- 6. 撤分 ----------
    st, _ = req("DELETE", "/api/scores",
                {"judge_id": ids_j["己"], "work_id": ids_w["荒原"]})
    st, state = req("GET", "/api/state")
    check("撤分进入待生效",
          any(p["judge"] == "己" and p["work"] == "荒原" and p["score"] is None
              for p in state["pending"]))
    st, rep5 = req("POST", "/api/settle")
    check("撤分核算成功", st == 200)
    st, state = req("GET", "/api/state")
    check("撤分后己不再有任何生效评分",
          all(s["judge"] != "己" for s in state["scores"]))
    check("撤分后待生效清空", len(state["pending"]) == 0)
    check("报告中的评分快照同步（己无评分）",
          "己" not in rep5.get("scores", {}) or not rep5["scores"].get("己"))

    # ---------- 7. 历史报告可查 ----------
    st, reps = req("GET", "/api/reports")
    check("报告列表含全部历史（失败的核算不留报告）", st == 200 and len(reps) == 4,
          f"count={len(reps)}")
    st, old = req("GET", f"/api/report/{before_id}")
    check("可按编号查上一份报告", st == 200 and old.get("id") == before_id)

    # ---------- 8. 票册核对与试算 ----------
    judge_names = ["甲", "乙", "丙", "丁", "戊", "己"]
    work_titles = ["晨曦", "群山", "港湾", "荒原"]

    def upload_ledger(rows, header=True, name="票册.csv"):
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        if header:
            w.writerow(["评委", "作品甲", "作品乙", "结果"])
        w.writerows(rows)
        body = buf.getvalue().encode("utf-8")
        boundary = "----photo-review-selftest"
        payload = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: text/csv\r\n\r\n"
        ).encode() + body + f"\r\n--{boundary}--\r\n".encode()
        r = urllib.request.Request(
            BASE + "/api/ledger", data=payload, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode() or "{}")
            except json.JSONDecodeError:
                return e.code, {}

    def trial_rows(judge_relations, works=work_titles):
        """judge_relations: {评委: {(甲, 乙): 结果}} -> CSV 行（作品对按登记序）。"""
        out = []
        for a_i in range(len(works)):
            for b_i in range(a_i + 1, len(works)):
                a, b = works[a_i], works[b_i]
                for j in judge_names:
                    res = judge_relations[j].get((a, b))
                    if res is None:
                        continue
                    out.append([j, a, b, res])
        return out

    # 每位评委的票面需对应一个线性名次（不能自相矛盾）；用三种顺序各若干位，
    # 让三对作品恰为 3:2 的孔多塞环：晨曦>群山、群山>港湾、港湾>晨曦。
    rank_x = ["晨曦", "群山", "港湾", "荒原"]      # X：晨曦>群山>港湾>荒原
    rank_y = ["群山", "港湾", "晨曦", "荒原"]      # Y：群山>港湾>晨曦>荒原
    rank_z = ["港湾", "晨曦", "群山", "荒原"]      # Z：港湾>晨曦>群山>荒原
    rank_w = ["港湾", "群山", "晨曦", "荒原"]      # W：港湾>群山>晨曦>荒原
    # 与 seed_sample/正式评分同构：甲乙 X，丙 Y，丁 Z，戊 W，己只评荒原（全缺分）
    judge_rank = {"甲": rank_x, "乙": rank_x, "丙": rank_y,
                  "丁": rank_z, "戊": rank_w, "己": None}

    def row_no_of(rows, judge, a, b):
        for i, r in enumerate(rows):
            if r[0] == judge and r[1] == a and r[2] == b:
                return i + 2  # 1 起算 + 表头
        raise KeyError((judge, a, b))


    relations = {}
    for j in judge_names:
        rank = judge_rank[j]
        rel = {}
        for a_i in range(len(work_titles)):
            for b_i in range(a_i + 1, len(work_titles)):
                a, b = work_titles[a_i], work_titles[b_i]
                if rank is None:
                    rel[(a, b)] = "缺分"
                elif rank.index(a) < rank.index(b):
                    rel[(a, b)] = "甲胜"
                else:
                    rel[(a, b)] = "乙胜"
        relations[j] = rel
    rows_ok = trial_rows(relations)

    st, state_before = req("GET", "/api/state")
    st, report_before = req("GET", "/api/report")
    eff_before = {(s["judge"], s["work"]): s["score"] for s in state_before["scores"]}

    st, data = upload_ledger(rows_ok)
    check("结构完整且可复现的票册通过核对", st == 200, str(data.get("status")))
    batch = data.get("batch") or {}
    check("通过后返回换上的一整批（票册/示例评分/试算报告）",
          bool(batch.get("csv")) and bool(batch.get("example_scores"))
          and bool(batch.get("trial_report")))
    ex = {e["judge"]: e["scores"] for e in batch.get("example_scores", [])}
    check("每位评委都有示例评分", set(ex) == set(judge_names), str(sorted(ex)))
    check("己只有缺分行，示例评分为全留空",
          all(v is None for v in ex.get("己", {}).values()))
    check("示例评分均为整数或留空",
          all(v is None or (isinstance(v, int) and not isinstance(v, bool))
              for s in ex.values() for v in s.values()))

    # 用示例评分按正式口径逐行复核，应与原表完全一致
    def reproduce(scores, a, b):
        sa, sb = scores.get(a), scores.get(b)
        if sa is None or sb is None:
            return "缺分"
        if sa > sb:
            return "甲胜"
        if sb > sa:
            return "乙胜"
        return "同分"

    ok = True
    for j, s in ex.items():
        for a_i in range(len(work_titles)):
            for b_i in range(a_i + 1, len(work_titles)):
                a, b = work_titles[a_i], work_titles[b_i]
                if reproduce(s, a, b) != relations[j][(a, b)]:
                    ok = False
    check("示例评分按原规则逐行复现票册全部 36 行", ok)

    rep = batch.get("trial_report") or {}
    check("试算按原口径成环（晨曦→群山→港湾→晨曦）",
          rep.get("has_cycle") is True
          and set(rep.get("cycle") or []) == {"晨曦", "群山", "港湾"})
    pw = {(p["a"], p["b"]): p for p in rep.get("pairwise", [])}
    check("试算 晨曦vs群山 3:2 甲胜（甲、丁、戊三票）",
          pw[("晨曦", "群山")]["votes_a"] == 3
          and pw[("晨曦", "群山")]["votes_b"] == 2
          and pw[("晨曦", "群山")]["winner"] == "晨曦")
    check("试算 己的缺分不计入（晨曦vs荒原 5:0、缺分 1）",
          pw[("晨曦", "荒原")]["votes_a"] == 5
          and pw[("晨曦", "荒原")]["votes_b"] == 0
          and pw[("晨曦", "荒原")]["no_score"] == 1,
          json.dumps(pw[("晨曦", "荒原")], ensure_ascii=False))
    review_judges = {r["judge"] for r in rep.get("review", [])}
    check("试算复核名单 = {甲,乙,丙,丁,戊}（己不列入）",
          review_judges == {"甲", "乙", "丙", "丁", "戊"}, ",".join(sorted(review_judges)))
    check("试算复核名单各顺序满足去掉后各对多数胜负",
          all(order_ok(r["edges"], r["order"]) for r in rep.get("review", [])))

    st, state_after = req("GET", "/api/state")
    eff_after = {(s["judge"], s["work"]): s["score"] for s in state_after["scores"]}
    check("票册核对/试算不改正式评分", eff_after == eff_before)
    check("票册核对/试算不改待生效草稿", len(state_after["pending"]) == 0)
    st, report_after = req("GET", "/api/report")
    check("票册核对/试算不改正式报告", report_after.get("id") == report_before.get("id"))

    # ---- 退回：某评委胜负关系成环 ----
    # 在甲的全胜票面上把 丙 的三行改成 晨曦>群山>港湾>晨曦
    bad_cyc = {}
    for j in judge_names:
        if j != "丙":
            bad_cyc[j] = dict(relations[j])
    bad_cyc["丙"] = dict(relations["甲"])
    bad_cyc["丙"][("晨曦", "港湾")] = "乙胜"   # 港湾 > 晨曦，行程
    rows_cyc = trial_rows(bad_cyc)
    st, data = upload_ledger(rows_cyc)
    check("评委票面成环时整批退回（422）", st == 422, str(data.get("status")))
    errs = data.get("errors") or []
    cyc_errs = [e for e in errs if e.get("kind") == "cycle"]
    check("退回原因指出冲突评委为丙",
          len(cyc_errs) == 1 and cyc_errs[0].get("judge") == "丙",
          json.dumps([e.get("kind") for e in errs], ensure_ascii=False))
    row_nos = cyc_errs[0].get("row_nos") if cyc_errs else []
    expect_nos = sorted([row_no_of(rows_cyc, "丙", "晨曦", "群山"),
                         row_no_of(rows_cyc, "丙", "群山", "港湾"),
                         row_no_of(rows_cyc, "丙", "晨曦", "港湾")])
    check("并给出三条形成循环的原表行号",
          row_nos == expect_nos, f"{row_nos} vs {expect_nos}")
    detail = (cyc_errs[0].get("detail") or {}).get("rows") or []
    check("退回说明附上相关原表行的内容", len(detail) == 3,
          json.dumps(detail, ensure_ascii=False)[:120])

    st, latest = req("GET", "/api/ledger")
    check("退回后仍可查上次通过的票册、示例评分与试算报告",
          st == 200 and latest.get("id") == batch.get("id")
          and bool(latest.get("csv")) and bool(latest.get("example_scores"))
          and bool(latest.get("trial_report")))

    # ---- 退回：缺少行 ----
    rows_missing = [r for i, r in enumerate(rows_ok)
                    if not (r[0] == "丁" and r[1] == "群山")]
    st, data = upload_ledger(rows_missing)
    check("缺少某一对时整批退回", st == 422)
    miss = [e for e in (data.get("errors") or []) if e.get("kind") == "missing_rows"]
    check("退回指出缺失行的评委为丁",
          len(miss) == 1 and miss[0].get("judge") == "丁")

    # ---- 退回：重复行 ----
    rows_dup = rows_ok + [rows_ok[6]]
    st, data = upload_ledger(rows_dup)
    check("同一对重复填写时整批退回", st == 422)
    dup = [e for e in (data.get("errors") or []) if e.get("kind") == "duplicate_pair"]
    check("退回指出重复评委与两行原表行号",
          len(dup) == 1 and len(dup[0].get("row_nos") or []) == 2,
          str((dup[0].get("row_nos") if dup else None)))

    # ---- 退回：缺分却两端都有其他胜负记录 ----
    # 己 的 群山vs荒原 与 港湾vs荒原 填甲胜（说明荒原、群山、港湾都有分），
    # 却把 群山vs港湾 填缺分，无法由任何一组评分成立
    bad_miss = {j: dict(relations[j]) for j in judge_names}
    bad_miss["己"] = {k: "缺分" for k in relations["己"]}
    bad_miss["己"][("群山", "荒原")] = "甲胜"
    bad_miss["己"][("港湾", "荒原")] = "甲胜"
    rows_miss2 = trial_rows(bad_miss)
    st, data = upload_ledger(rows_miss2)
    check("同一评委对同一作品既有分又缺分时整批退回", st == 422)
    present = [e for e in (data.get("errors") or []) if e.get("kind") == "present_conflict"]
    want = sorted([row_no_of(rows_miss2, "己", "群山", "港湾"),
                   row_no_of(rows_miss2, "己", "群山", "荒原"),
                   row_no_of(rows_miss2, "己", "港湾", "荒原")])
    check("退回指出评委己及涉及的三行原表行号",
          len(present) == 1 and present[0].get("judge") == "己"
          and present[0].get("row_nos") == want,
          str((present[0].get("row_nos") if present else None)))

    # ---- 退回：未知评委 / 未知作品 / 结果拼写 ----
    st, data = upload_ledger(rows_ok + [["庚", "晨曦", "群山", "甲胜"]])
    check("未登记评委整批退回", st == 422)
    unk = [e for e in (data.get("errors") or []) if e.get("kind") == "unknown_judge"]
    check("退回指出未登记的评委名", len(unk) == 1 and unk[0].get("judge") == "庚")

    rows_bad_result = [list(r) for r in rows_ok]
    rows_bad_result[0][3] = "甲胜出"
    st, data = upload_ledger(rows_bad_result)
    check("结果不在四种之内时整批退回", st == 422)
    br = [e for e in (data.get("errors") or []) if e.get("kind") == "bad_result"]
    check("退回指出结果不合法的原表行号", len(br) == 1 and br[0].get("row_nos"),
          str((br[0].get("row_nos") if br else None)))

    # ---- 试算：全场成环且去掉任何一位都不消环，也可以出报告 ----
    # 2 位 X、2 位 Y、2 位 Z：三条环边均为 4:2，去掉任意一人仍 3:2。
    all_cyc_rank = {"甲": rank_x, "乙": rank_x, "丙": rank_y, "丁": rank_y,
                    "戊": rank_z, "己": rank_z}
    all_cyc = {}
    for j in judge_names:
        rank = all_cyc_rank[j]
        rel = {}
        for a_i in range(len(work_titles)):
            for b_i in range(a_i + 1, len(work_titles)):
                a, b = work_titles[a_i], work_titles[b_i]
                rel[(a, b)] = "甲胜" if rank.index(a) < rank.index(b) else "乙胜"
        all_cyc[j] = rel
    rows_all_cyc = trial_rows(all_cyc)
    st, data = upload_ledger(rows_all_cyc)
    check("全场成环的票册也能通过核对并出试算报告", st == 200,
          json.dumps((data.get("errors") or [{}])[0], ensure_ascii=False)[:200])
    rep = data.get("batch", {}).get("trial_report", {})
    check("全场成环时试算给出冲突环", rep.get("has_cycle") is True,
          " → ".join(rep.get("cycle") or []))
    check("全场成环时复核名单为空（去谁都不消环）", rep.get("review") == [])

    # 新批次可查，旧批次仍可查
    st, latest = req("GET", "/api/ledger")
    check("最新批次为刚通过的成环票册", st == 200 and latest.get("id") != batch.get("id"))
    st, old_batch = req("GET", f"/api/ledger/{batch.get('id')}")
    check("上一份通过批次仍可按编号查", st == 200 and old_batch.get("id") == batch.get("id"))
    st, lst = req("GET", "/api/ledgers")
    check("票册批次数为 2（退回的批次不落库）", st == 200 and len(lst) == 2,
          f"count={len(lst)}")

    # 正式评分/报告在整轮票册操作后仍未被改动
    st, state_final = req("GET", "/api/state")
    eff_final = {(s["judge"], s["work"]): s["score"] for s in state_final["scores"]}
    check("整轮票册操作后正式评分仍未改动", eff_final == eff_before)
    check("整轮票册操作后正式报告仍未改动", (req("GET", "/api/report")[1]).get("id")
          == report_before.get("id"))


if __name__ == "__main__":
    sys.exit(main())

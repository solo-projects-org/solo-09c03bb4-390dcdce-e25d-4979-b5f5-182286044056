#!/usr/bin/env python3
"""端到端自测：启动一个使用临时数据库的服务实例，验证全部关键行为。

覆盖：
  1. 录入评分（待生效）→ 核算 → 报告生效；生效前查不到新评分
  2. 多数关系成环，报告给出一条冲突环
  3. 复核名单：去掉后由有环变无环的评委才列入，且所给顺序满足去掉后各对多数胜负
  4. 改分、撤分经核算后生效
  5. 核算期间（delay）查询仍见上一份报告与旧评分（WAL 读写并发）
  6. 核算失败（inject_failure）时评分与报告都照旧（事务回滚）

用法：python3 scripts/selftest.py
"""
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


if __name__ == "__main__":
    sys.exit(main())

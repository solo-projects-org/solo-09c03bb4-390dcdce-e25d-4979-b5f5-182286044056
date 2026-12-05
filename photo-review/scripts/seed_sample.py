#!/usr/bin/env python3
"""向运行中的服务写入可试样例并核算一次。

样例设计（多数关系成环的经典情形）：
  作品：晨曦、群山、港湾、荒原
  评委：甲、乙、丙、丁、戊、己
  - 晨曦 vs 群山 3:2，群山 vs 港湾 3:2，港湾 vs 晨曦 3:2 —— 构成环
  - 荒原被所有评委打到最低，全败
  - 己只给荒原打过分，去掉己环仍在（不在复核名单）
  去掉甲/乙/丙/丁/戊中任意一位的全部评分，环消失（进入复核名单）。

用法：python3 scripts/seed_sample.py [base_url]   默认 http://127.0.0.1:8000
"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"

JUDGES = ["甲", "乙", "丙", "丁", "戊", "己"]
WORKS = ["晨曦", "群山", "港湾", "荒原"]
SCORES = {
    "甲": {"晨曦": 9, "群山": 8, "港湾": 7, "荒原": 1},
    "乙": {"晨曦": 9, "群山": 8, "港湾": 7, "荒原": 1},
    "丙": {"晨曦": 7, "群山": 9, "港湾": 8, "荒原": 1},
    "丁": {"晨曦": 8, "群山": 7, "港湾": 9, "荒原": 1},
    "戊": {"晨曦": 7, "群山": 8, "港湾": 9, "荒原": 1},
    "己": {"荒原": 8},
}


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def main():
    st, state = req("GET", "/api/state")
    assert st == 200, state
    judge_ids = {j["name"]: j["id"] for j in state["judges"]}
    work_ids = {w["title"]: w["id"] for w in state["works"]}

    for name in JUDGES:
        if name not in judge_ids:
            st, r = req("POST", "/api/judges", {"name": name})
            assert st == 200, r
            judge_ids[name] = r["id"]
    for title in WORKS:
        if title not in work_ids:
            st, r = req("POST", "/api/works", {"title": title})
            assert st == 200, r
            work_ids[title] = r["id"]

    n = 0
    for jname, ws in SCORES.items():
        for wtitle, score in ws.items():
            st, r = req("PUT", "/api/scores", {
                "judge_id": judge_ids[jname],
                "work_id": work_ids[wtitle],
                "score": score,
            })
            assert st == 200, r
            n += 1
    print(f"已录入 {n} 条待生效评分")

    st, rep = req("POST", "/api/settle")
    assert st == 200, rep
    print(f"核算完成，报告 #{rep['id']}")
    if rep["has_cycle"]:
        print("冲突环:", " → ".join(rep["cycle"]))
        print("复核名单:")
        for r in rep["review"]:
            print(f"  {r['judge']}：去掉后一种顺序 {' ＞ '.join(r['order'])}")
    else:
        print("无环，顺序:", " ＞ ".join(rep["order"]))


if __name__ == "__main__":
    main()

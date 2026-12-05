#!/usr/bin/env python3
"""生成并上传演示票册（与 scripts/seed_sample.py 的样例同构）。

样例：作品 晨曦/群山/港湾/荒原，评委 甲/乙/丙/丁/戊/己。
     晨曦vs群山 3:2、群山vs港湾 3:2、港湾vs晨曦 3:2 成环；荒原全败；
     己只给荒原打过分（其余行填缺分）。
上传后核对通过，试算报告给出冲突环与复核名单 甲乙丙丁戊。

前提：已登记或由本脚本先登记评委与作品（名单见下）。
用法：python3 scripts/seed_ledger_sample.py [base_url]
      默认 http://127.0.0.1:8000
"""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
HERE = os.path.dirname(os.path.abspath(__file__))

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


def relation(scores, a, b):
    sa, sb = scores.get(a), scores.get(b)
    if sa is None or sb is None:
        return "缺分"
    if sa > sb:
        return "甲胜"
    if sb > sa:
        return "乙胜"
    return "同分"


def build_csv():
    lines = ["评委,作品甲,作品乙,结果"]
    for a_i in range(len(WORKS)):
        for b_i in range(a_i + 1, len(WORKS)):
            a, b = WORKS[a_i], WORKS[b_i]
            for j in JUDGES:
                lines.append(f"{j},{a},{b},{relation(SCORES[j], a, b)}")
    return "\n".join(lines) + "\n"


def ensure_roster():
    st, state = req("GET", "/api/state")
    assert st == 200, state
    judge_ids = {j["name"] for j in state["judges"]}
    work_titles = {w["title"] for w in state["works"]}
    for name in JUDGES:
        if name not in judge_ids:
            st, r = req("POST", "/api/judges", {"name": name})
            assert st == 200, r
    for title in WORKS:
        if title not in work_titles:
            st, r = req("POST", "/api/works", {"title": title})
            assert st == 200, r


def main():
    ensure_roster()
    text = build_csv()
    boundary = "----photo-review-seed"
    payload = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="sample_ledger.csv"\r\n'
        f"Content-Type: text/csv\r\n\r\n"
    ).encode("utf-8") + text.encode("utf-8") + f"\r\n--{boundary}--\r\n".encode()
    r = urllib.request.Request(
        BASE + "/api/ledger", data=payload, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            st, data = resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        st, data = e.code, json.loads(e.read().decode() or "{}")
    assert st == 200, data
    batch = data["batch"]
    print(f"票册核对通过，批次 #{batch['id']}（{batch['row_count']} 行）")
    rep = batch["trial_report"]
    if rep["has_cycle"]:
        print("冲突环:", " → ".join(rep["cycle"]))
        print("复核名单:", "、".join(rr["judge"] for rr in rep["review"]))
    else:
        print("无环，顺序:", " ＞ ".join(rep["order"]))

    sample_path = os.path.join(HERE, "sample_ledger.csv")
    with open(sample_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"已写出 {sample_path}")


if __name__ == "__main__":
    main()

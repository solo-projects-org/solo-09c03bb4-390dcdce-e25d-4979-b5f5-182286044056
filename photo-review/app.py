"""摄影展评分复核网页服务（Flask + SQLite）。

功能概览：
- 评委、作品登记；按"评委 × 作品"录入、改分、撤分（先存为待生效修改）。
- 核算（POST /api/settle）：在一个事务里应用待生效评分并重算多数关系报告，
  评分与报告一起生效；核算期间查询仍看到上一份；失败时两者照旧。
- 报告：两两比较（只算都打过分的评委，高分一票，同分弃权）、多数关系成环时
  给出一条冲突环、复核名单（去掉某位评委全部评分后全场由有环变无环才列入，
  并附去掉后满足各对多数胜负的一种顺序）。

演示/测试钩子（仅用于展示事务行为，见 README）：
- POST /api/settle?delay=秒      核算前停顿，模拟慢核算
- POST /api/settle?inject_failure=1  在提交前人为失败，验证回滚
"""
import json
import math
import os
import sqlite3
import time
from datetime import datetime, timezone

from flask import Flask, g, jsonify, render_template, request

import core
import db as dbmod

MAX_SETTLE_DELAY = 30.0


def create_app():
    app = Flask(__name__)
    app.config["DB_PATH"] = os.environ.get("APP_DB", "photo.db")
    dbmod.init(app.config["DB_PATH"])

    def get_db():
        if "db" not in g:
            g.db = dbmod.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ---------- 页面 ----------

    @app.get("/")
    def index():
        return render_template("index.html")

    # ---------- 查询 ----------

    @app.get("/api/state")
    def state():
        conn = get_db()
        judges = [dict(r) for r in conn.execute(
            "SELECT id, name FROM judges ORDER BY id")]
        works = [dict(r) for r in conn.execute(
            "SELECT id, title FROM works ORDER BY id")]
        scores = [dict(r) for r in conn.execute(
            """SELECT s.judge_id, s.work_id, s.score,
                      j.name AS judge, w.title AS work
               FROM scores s
               JOIN judges j ON j.id = s.judge_id
               JOIN works  w ON w.id = s.work_id
               ORDER BY s.judge_id, s.work_id""")]
        pending = [dict(r) for r in conn.execute(
            """SELECT p.judge_id, p.work_id, p.score,
                      j.name AS judge, w.title AS work
               FROM pending_scores p
               JOIN judges j ON j.id = p.judge_id
               JOIN works  w ON w.id = p.work_id
               ORDER BY p.judge_id, p.work_id""")]
        latest = conn.execute(
            "SELECT MAX(id) AS rid FROM reports").fetchone()["rid"]
        return jsonify({
            "judges": judges,
            "works": works,
            "scores": scores,          # 当前生效评分
            "pending": pending,        # 待生效修改（score 为 null 表示撤分）
            "latest_report_id": latest,
        })

    @app.get("/api/report")
    def latest_report():
        conn = get_db()
        row = conn.execute(
            "SELECT id, payload FROM reports ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return jsonify({"error": "还没有核算报告"}), 404
        payload = json.loads(row["payload"])
        payload["id"] = row["id"]
        return jsonify(payload)

    @app.get("/api/reports")
    def list_reports():
        conn = get_db()
        rows = conn.execute(
            "SELECT id, created_at FROM reports ORDER BY id DESC").fetchall()
        return jsonify([dict(r) for r in rows])

    @app.get("/api/report/<int:rid>")
    def report_by_id(rid):
        conn = get_db()
        row = conn.execute(
            "SELECT id, payload FROM reports WHERE id = ?", (rid,)).fetchone()
        if row is None:
            return jsonify({"error": "报告不存在"}), 404
        payload = json.loads(row["payload"])
        payload["id"] = row["id"]
        return jsonify(payload)

    # ---------- 登记 ----------

    @app.post("/api/judges")
    def add_judge():
        name = str((request.get_json(force=True) or {}).get("name") or "").strip()
        if not name:
            return jsonify({"error": "评委姓名不能为空"}), 400
        conn = get_db()
        try:
            cur = conn.execute("INSERT INTO judges(name) VALUES (?)", (name,))
        except sqlite3.IntegrityError:
            return jsonify({"error": "评委已存在"}), 409
        return jsonify({"id": cur.lastrowid, "name": name})

    @app.post("/api/works")
    def add_work():
        title = str((request.get_json(force=True) or {}).get("title") or "").strip()
        if not title:
            return jsonify({"error": "作品名称不能为空"}), 400
        conn = get_db()
        try:
            cur = conn.execute("INSERT INTO works(title) VALUES (?)", (title,))
        except sqlite3.IntegrityError:
            return jsonify({"error": "作品已存在"}), 409
        return jsonify({"id": cur.lastrowid, "title": title})

    # ---------- 评分（录入 / 改分 / 撤分，均为待生效） ----------

    def _lookup(conn, table, rid, label):
        row = conn.execute(
            f"SELECT id FROM {table} WHERE id = ?", (rid,)).fetchone()
        if row is None:
            raise ValueError(f"{label}不存在")
        return row["id"]

    @app.put("/api/scores")
    def stage_score():
        data = request.get_json(force=True) or {}
        try:
            score = float(data.get("score"))
        except (TypeError, ValueError):
            return jsonify({"error": "分数必须是数字"}), 400
        if not math.isfinite(score):
            return jsonify({"error": "分数必须是有限数字"}), 400
        conn = get_db()
        try:
            jid = _lookup(conn, "judges", data.get("judge_id"), "评委")
            wid = _lookup(conn, "works", data.get("work_id"), "作品")
        except ValueError as e:
            return jsonify({"error": str(e)}), 404
        conn.execute(
            """INSERT INTO pending_scores(judge_id, work_id, score)
               VALUES (?, ?, ?)
               ON CONFLICT(judge_id, work_id)
               DO UPDATE SET score = excluded.score""",
            (jid, wid, score))
        return jsonify({"ok": True, "staged": "score",
                        "judge_id": jid, "work_id": wid, "score": score})

    @app.delete("/api/scores")
    def stage_withdraw():
        data = request.get_json(force=True) or {}
        conn = get_db()
        try:
            jid = _lookup(conn, "judges", data.get("judge_id"), "评委")
            wid = _lookup(conn, "works", data.get("work_id"), "作品")
        except ValueError as e:
            return jsonify({"error": str(e)}), 404
        conn.execute(
            """INSERT INTO pending_scores(judge_id, work_id, score)
               VALUES (?, ?, NULL)
               ON CONFLICT(judge_id, work_id)
               DO UPDATE SET score = NULL""",
            (jid, wid))
        return jsonify({"ok": True, "staged": "withdraw",
                        "judge_id": jid, "work_id": wid})

    @app.delete("/api/pending")
    def clear_pending():
        conn = get_db()
        cur = conn.execute("DELETE FROM pending_scores")
        return jsonify({"ok": True, "cleared": cur.rowcount})

    # ---------- 核算（评分与报告同事务生效） ----------

    def build_report(conn, created_at):
        judges = conn.execute("SELECT id, name FROM judges ORDER BY id").fetchall()
        works = conn.execute("SELECT id, title FROM works ORDER BY id").fetchall()
        rows = conn.execute(
            "SELECT judge_id, work_id, score FROM scores").fetchall()
        scores = {(r["judge_id"], r["work_id"]): r["score"] for r in rows}
        work_ids = [w["id"] for w in works]
        judge_ids = [j["id"] for j in judges]
        result = core.analyze(work_ids, judge_ids, scores)

        wname = {w["id"]: w["title"] for w in works}
        jname = {j["id"]: j["name"] for j in judges}

        snapshot = {}
        for (jid, wid), sc in scores.items():
            snapshot.setdefault(jname[jid], {})[wname[wid]] = sc

        def wn(x):
            return wname[x]

        return {
            "generated_at": created_at,
            "works": [wn(i) for i in work_ids],
            "judges": [jname[i] for i in judge_ids],
            "scores": snapshot,
            "pairwise": [{
                "a": wn(p["a"]), "b": wn(p["b"]),
                "votes_a": p["votes_a"], "votes_b": p["votes_b"],
                "tie": p["tie"], "no_score": p["no_score"],
                "winner": wn(p["winner"]) if p["winner"] is not None else None,
            } for p in result["pairwise"]],
            "edges": [[wn(u), wn(v)] for u, v in result["edges"]],
            "has_cycle": result["has_cycle"],
            "cycle": [wn(x) for x in result["cycle"]] if result["cycle"] else None,
            "order": [wn(x) for x in result["order"]] if result["order"] else None,
            "review": [{
                "judge": jname[r["judge"]],
                "order": [wn(x) for x in r["order"]],
                "edges": [[wn(u), wn(v)] for u, v in r["edges"]],
            } for r in result["review"]],
        }

    @app.post("/api/settle")
    def settle():
        try:
            delay = float(request.args.get("delay", 0) or 0)
        except ValueError:
            delay = 0.0
        delay = min(max(delay, 0.0), MAX_SETTLE_DELAY)
        inject = request.args.get("inject_failure") == "1"

        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if delay:
                time.sleep(delay)  # 模拟慢核算；期间读请求仍见上一份报告

            # 1) 应用待生效评分（录入/改分/撤分）
            pend = conn.execute(
                "SELECT judge_id, work_id, score FROM pending_scores").fetchall()
            for p in pend:
                if p["score"] is None:
                    conn.execute(
                        "DELETE FROM scores WHERE judge_id = ? AND work_id = ?",
                        (p["judge_id"], p["work_id"]))
                else:
                    conn.execute(
                        """INSERT INTO scores(judge_id, work_id, score)
                           VALUES (?, ?, ?)
                           ON CONFLICT(judge_id, work_id)
                           DO UPDATE SET score = excluded.score""",
                        (p["judge_id"], p["work_id"], p["score"]))

            # 2) 基于生效评分重算报告
            created = datetime.now(timezone.utc).isoformat()
            payload = build_report(conn, created)
            cur = conn.execute(
                "INSERT INTO reports(created_at, payload) VALUES (?, ?)",
                (created, json.dumps(payload, ensure_ascii=False)))

            # 3) 清空待生效
            conn.execute("DELETE FROM pending_scores")

            if inject:
                raise RuntimeError("inject_failure：人为注入的核算失败（用于验证回滚）")

            conn.execute("COMMIT")
            payload["id"] = cur.lastrowid
            return jsonify(payload)
        except Exception as e:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return jsonify({"error": f"核算失败，评分与报告均保持不变：{e}"}), 500

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True)

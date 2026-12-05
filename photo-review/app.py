"""摄影展评分复核网页服务（Flask + SQLite）。

功能概览：
- 评委、作品登记；按"评委 × 作品"录入、改分、撤分（先存为待生效修改）。
- 核算（POST /api/settle）：在一个事务里应用待生效评分并重算多数关系报告，
  评分与报告一起生效；核算期间查询仍看到上一份；失败时两者照旧。
- 报告：两两比较（只算都打过分的评委，高分一票，同分弃权）、多数关系成环时
  给出一条冲突环、复核名单（去掉某位评委全部评分后全场由有环变无环才列入，
  并附去掉后满足各对多数胜负的一种顺序）。
- 票册核对（ledger）：上传只有两两比较的 CSV（评委、作品甲、作品乙、结果），
  按已登记名单核对每位评委每对作品恰有一行，并为每位评委构造示例评分逐行
  复现票册；全批通过才一起换上票册、示例评分和试算报告，否则整批退回并指出
  评委与冲突的原表行号。核对/试算不读写正式评分、待生效草稿与正式报告。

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
import ledger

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

    # ---------- 票册核对与试算（独立于正式评分、草稿与报告） ----------

    def _roster(conn):
        judges = [r["name"] for r in conn.execute(
            "SELECT name FROM judges ORDER BY id")]
        works = [r["title"] for r in conn.execute(
            "SELECT title FROM works ORDER BY id")]
        return judges, works

    def _batch_row(conn, batch_id=None):
        if batch_id is None:
            return conn.execute(
                "SELECT * FROM ledger_batches ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return conn.execute(
            "SELECT * FROM ledger_batches WHERE id = ?", (batch_id,)).fetchone()

    def _batch_json(row):
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "source_name": row["source_name"],
            "judge_count": row["judge_count"],
            "work_count": row["work_count"],
            "row_count": row["row_count"],
            "csv": row["csv"],
            "example_scores": json.loads(row["example_scores"]),
            "trial_report": json.loads(row["trial_report"]),
        }

    @app.post("/api/ledger")
    def upload_ledger():
        """上传票册 CSV，核对通过才整体换上；否则整批退回（不落任何一行）。

        请求体可为 multipart/form-data 的 file 字段，或原始 CSV 文本
        （text/csv 等）。返回：
          200 通过：batch（新换上的票册、示例评分、试算报告）
          422 退回：errors（逐条指出评委与原表行号）与 checks
        """
        upload = request.files.get("file")
        if upload is not None:
            raw = upload.read()
            source_name = upload.filename
        else:
            raw = request.get_data()
            source_name = None

        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify({
                "status": "rejected",
                "errors": [{"kind": "encoding", "judge": None, "row_nos": [],
                            "message": "文件不是 UTF-8 编码，无法读取",
                            "detail": {}}],
                "checks": {"expected_rows": 0, "actual_rows": 0, "valid_rows": 0},
            }), 422

        conn = get_db()
        judges, works = _roster(conn)
        created = datetime.now(timezone.utc).isoformat()

        if not judges or not works:
            return jsonify({
                "status": "rejected",
                "errors": [{"kind": "roster", "judge": None, "row_nos": [],
                            "message": "已登记名单为空，请先登记评委与作品",
                            "detail": {}}],
                "checks": {"expected_rows": 0, "actual_rows": 0, "valid_rows": 0},
            }), 422

        rows, parse_errors, _meta = ledger.parse_csv(text)
        result = ledger.check_and_build(rows, judges, works, created)
        errors = parse_errors + result["errors"]
        if errors:
            return jsonify({
                "status": "rejected",
                "errors": errors,
                "checks": result["checks"],
            }), 422

        # 整批通过：在一个事务里写入这一批票册/示例评分/试算报告。
        # 只写 ledger_batches，不触碰 scores / pending_scores / reports。
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """INSERT INTO ledger_batches
                   (created_at, source_name, judge_count, work_count, row_count,
                    csv, example_scores, trial_report)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (created, source_name, len(judges), len(works), len(rows),
                 text,
                 json.dumps(result["example_scores"], ensure_ascii=False),
                 json.dumps(result["report"], ensure_ascii=False)))
            conn.execute("COMMIT")
        except Exception as e:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return jsonify({"error": f"写入票册失败，未换上新批次：{e}"}), 500

        row = _batch_row(conn, cur.lastrowid)
        return jsonify({"status": "accepted", "batch": _batch_json(row)})

    @app.get("/api/ledger")
    def latest_ledger():
        """上一次通过核对的票册、示例评分与试算报告。"""
        conn = get_db()
        row = _batch_row(conn)
        if row is None:
            return jsonify({"error": "还没有通过核对的票册"}), 404
        return jsonify(_batch_json(row))

    @app.get("/api/ledgers")
    def list_ledgers():
        conn = get_db()
        rows = conn.execute(
            """SELECT id, created_at, source_name, judge_count, work_count,
                      row_count
               FROM ledger_batches ORDER BY id DESC""").fetchall()
        return jsonify([dict(r) for r in rows])

    @app.get("/api/ledger/<int:batch_id>")
    def ledger_by_id(batch_id):
        conn = get_db()
        row = _batch_row(conn, batch_id)
        if row is None:
            return jsonify({"error": "票册批次不存在"}), 404
        return jsonify(_batch_json(row))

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

"""SQLite 存储层：表结构与连接工具。

- scores         当前生效评分（核算后可见）
- pending_scores 待生效修改（录入/改分/撤分先落在这里，score 为 NULL 表示撤分）
- reports        历次核算报告（JSON 快照）

核算（settle）在一个事务里：应用 pending -> 重算报告 -> 写入报告 -> 清空 pending，
要么全部生效，要么全部照旧。连接使用 WAL 模式，核算（写事务）期间读请求
仍能读到上一份已提交的报告与评分。
"""
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS judges (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS works (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS scores (
    judge_id INTEGER NOT NULL REFERENCES judges(id),
    work_id  INTEGER NOT NULL REFERENCES works(id),
    score    REAL NOT NULL,
    PRIMARY KEY (judge_id, work_id)
);
CREATE TABLE IF NOT EXISTS pending_scores (
    judge_id INTEGER NOT NULL REFERENCES judges(id),
    work_id  INTEGER NOT NULL REFERENCES works(id),
    score    REAL,                -- NULL 表示撤销该评委对该作品的评分
    PRIMARY KEY (judge_id, work_id)
);
CREATE TABLE IF NOT EXISTS reports (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    payload    TEXT NOT NULL      -- JSON
);
"""


def connect(path):
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init(path):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()

"""failures 仓储：与 core/memory.py 的 FailureMemory 同语义（get / upsert）。

Hook 通过本类写入，保持 Memory 兼容接口，运行时数据落在 SQLite。
"""

import json

from ..errors import StoreError


def _row_to_rec(row):
    return {
        "fingerprint": row["fingerprint"],
        "failure_type": row["failure_type"],
        "tool_name": row["tool_name"],
        "signals": json.loads(row["signals"]),
        "evidence": row["evidence"],
        "first_seen": row["first_seen"],
        "last_seen": row["last_seen"],
        "count": row["count"],
        "environment": row["environment"],
    }


_LIST_FIELDS = {"signals"}


class FailureRepo:
    def __init__(self, conn):
        self.conn = conn

    def get(self, fingerprint):
        row = self.conn.execute(
            "SELECT * FROM failures WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        return _row_to_rec(row) if row else None

    def upsert(self, rec):
        """插入或更新。字段集合与 FailureMemory 的记录一致。"""
        if not isinstance(rec, dict) or not rec.get("fingerprint"):
            raise StoreError(400, "failure 记录必须有 fingerprint")
        clean = dict(rec)
        for f in _LIST_FIELDS:
            clean[f] = json.dumps(clean.get(f) or [], ensure_ascii=False)
        with self.conn:
            self.conn.execute(
                "INSERT INTO failures "
                "(fingerprint, failure_type, tool_name, signals, evidence, first_seen, last_seen, count, environment) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(fingerprint) DO UPDATE SET "
                "failure_type = excluded.failure_type, tool_name = excluded.tool_name, "
                "signals = excluded.signals, evidence = excluded.evidence, "
                "first_seen = excluded.first_seen, last_seen = excluded.last_seen, "
                "count = excluded.count, environment = excluded.environment",
                (
                    clean["fingerprint"], clean.get("failure_type"), clean.get("tool_name"),
                    clean.get("signals", "[]"), clean.get("evidence"),
                    clean.get("first_seen"), clean.get("last_seen"),
                    clean.get("count", 1), clean.get("environment"),
                ),
            )
        return self.get(clean["fingerprint"])

    def all(self):
        cur = self.conn.execute("SELECT * FROM failures ORDER BY first_seen, fingerprint")
        return [_row_to_rec(r) for r in cur.fetchall()]

    def count(self):
        return self.conn.execute("SELECT COUNT(*) AS n FROM failures").fetchone()["n"]

    def clear(self, fingerprint=None):
        """清理历史。fingerprint=None 清空全部；否则只清一条。"""
        with self.conn:
            if fingerprint is None:
                n = self.count()
                self.conn.execute("DELETE FROM failures")
                return {"cleared": n, "remaining": 0}
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM failures WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()["n"]
            if row == 0:
                raise StoreError(404, f"未找到 failure: {fingerprint}")
            self.conn.execute("DELETE FROM failures WHERE fingerprint = ?", (fingerprint,))
            return {"cleared": 1, "remaining": self.count()}

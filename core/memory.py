"""最小 JSONL 失败 Memory —— 无数据库、无 Redis、无向量。

聚合记录结构（第四阶段验证过的格式，不变）：
  {
    "fingerprint": "...", "failure_type": "...", "tool_name": "...",
    "signals": [...], "evidence": "...",
    "first_seen": "...", "last_seen": "...", "count": N,
    "environment": "windows"
  }
"""

import json
import os


class FailureMemory:
    """按 fingerprint 聚合的失败记录。文件小，直接全量读写。"""

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def load(self):
        hist = {}
        if not os.path.exists(self.path):
            return hist
        for line in open(self.path, encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                hist[rec["fingerprint"]] = rec
            except Exception:
                continue  # 坏行跳过，不阻塞
        return hist

    def get(self, fingerprint):
        return self.load().get(fingerprint)

    def upsert(self, rec):
        """原子替换：先写临时文件再 os.replace。"""
        hist = self.load()
        hist[rec["fingerprint"]] = rec
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for r in hist.values():
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
        os.replace(tmp, self.path)

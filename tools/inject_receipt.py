"""分析期间回执注入：模拟新回执到达与重复回执重放。

两类注入：
- duplicate：对已存在的 (impression,item,event) 再写一次，INSERT OR IGNORE 必须忽略，
  数据指纹与结论完全不变；
- new：选取一条已曝光但尚无 completed 回执的对象，写入一条全新回执。它代表
  “分析期间到达的新回执”，重跑分析时会被纳入同一批且只计一次（再写即变 duplicate）。

只使用标准库；写入走与线上相同的 Store 事务和反馈表约束。
"""
from __future__ import annotations

import argparse
from pathlib import Path

from app.db import Store
from app.jsoncodec import dump
from app.feedback import EVENTS


def inject(db_path: Path, generation: int, *, kind: str) -> dict:
    if kind not in {"duplicate", "new"}:
        raise ValueError("kind 必须是 duplicate 或 new")
    store = Store(db_path)
    with store.transaction(write=True) as db:
        if kind == "duplicate":
            row = db.execute(
                "SELECT impression,item,event FROM responses JOIN impressions "
                "ON impressions.id=responses.impression WHERE impressions.generation=? "
                "LIMIT 1", (generation,)).fetchone()
            if row is None:
                raise ValueError("该 generation 没有可重复的回执")
            accepted = db.execute(
                "INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                (row["impression"], row["item"], row["event"])).rowcount
            return {"kind": kind, "accepted": accepted, "impression": row["impression"],
                    "item": row["item"], "event": row["event"]}

        # 新回执：找一条已曝光但没有 completed 回执的 (impression,item)。
        candidate = db.execute(
            "SELECT i.id AS impression, value AS item FROM impressions i, json_each(i.ids) "
            "WHERE i.generation=? AND NOT EXISTS ("
            "  SELECT 1 FROM responses r WHERE r.impression=i.id AND r.item=value "
            "  AND r.event='completed') LIMIT 1", (generation,)).fetchone()
        if candidate is None:
            raise ValueError("该 generation 已无未回执的曝光对象")
        accepted = db.execute(
            "INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
            (candidate["impression"], candidate["item"], "completed")).rowcount
        return {"kind": kind, "accepted": accepted, "impression": candidate["impression"],
                "item": candidate["item"], "event": "completed",
                "known_events": sorted(EVENTS)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="模拟分析期间到达的回执")
    parser.add_argument("--db", default="data/fixtures/scenario.sqlite3")
    parser.add_argument("--generation", type=int, default=2)
    parser.add_argument("--kind", choices=("duplicate", "new"), required=True)
    args = parser.parse_args(argv)
    print(dump(inject(Path(args.db), args.generation, kind=args.kind)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

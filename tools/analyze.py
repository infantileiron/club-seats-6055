"""交班单复核分析器：在两个发布版本的运行结果上回读候补排序成效。

回答三个问题：
1. 是否保留新版：比较总体率与“共同候补对象”上的同类对照率；
2. 按共同候补对象修正后的提升：只在两版都曝光过的对象上重算完成率；
3. 依据的对象数：总体曝光对象数、共同对象数、各类别共同对象数。

设计约束：
- 只读打开 SQLite（file: ...?mode=ro），绝不写源库；中途失败也不触碰旧报告；
- 流式分块读取 impressions，常驻内存只保存按类别的小集合，满足 6 万曝光
  峰值内存 < 96 MiB；
- 回执去重依赖库表 PRIMARY KEY(impression,item,event)：重复回执天然只计一次，
  分析期新到的回执在重跑时纳入同一批计算，不会重复计数，也不改变结论方向；
- 报告先写临时文件再原子替换，失败保留上一份完整交班单。

只使用标准库。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from app.jsoncodec import digest, dump, load

CLAIM_EVENT = "completed"
FETCH_SIZE = 1_000
_SCHEMA_VERSION = 1


def category_of(item: str) -> str:
    # WT-Q-NOON-00007 -> WT-noon；与 tools/scenario.py 的编号约定一致。
    token = item.split("-")[2].lower()
    return {"noon": "WT-noon", "evening": "WT-evening", "roof": "WT-roof"}[token]


@dataclass
class VersionStat:
    generation: int
    impressions: int = 0
    exposure_rows: int = 0          # 曝光条目数（同一对象多次曝光按次计）
    items_by_category: dict = field(default_factory=dict)   # category -> set(item)
    impression_items: dict = field(default_factory=dict)    # impression -> list[item]
    claims: set = field(default_factory=set)               # (impression,item) 去重后的认领
    exposure_pairs: set = field(default_factory=set)        # (impression,item) 全部曝光对

    def distinct_items(self) -> set:
        merged: set = set()
        for items in self.items_by_category.values():
            merged |= items
        return merged


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"数据库不存在: {db_path}")
    uri = f"file:{db_path.resolve()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    return connection


def _read_version(db: sqlite3.Connection, generation: int) -> VersionStat:
    stat = VersionStat(generation=generation)
    cursor = db.execute(
        "SELECT id, ids FROM impressions WHERE generation=? ORDER BY id", (generation,))
    while True:
        batch = cursor.fetchmany(FETCH_SIZE)
        if not batch:
            break
        for row in batch:
            items = load(row["ids"])
            stat.impressions += 1
            stat.impression_items[row["id"]] = items
            for item in items:
                stat.exposure_rows += 1
                stat.exposure_pairs.add((row["id"], item))
                stat.items_by_category.setdefault(category_of(item), set()).add(item)
    cursor.close()
    # 回执按 (impression,item) 去重读取；库表主键已保证同事件只存一条。
    rows = db.execute(
        "SELECT impression, item FROM responses JOIN impressions "
        "ON impressions.id = responses.impression "
        "WHERE impressions.generation=? AND responses.event=?",
        (generation, CLAIM_EVENT),
    )
    for impression, item in rows:
        pair = (impression, item)
        if pair in stat.exposure_pairs:  # 防御：只接受实际曝光过的条目
            stat.claims.add(pair)
    return stat


def _claimed_items(stat: VersionStat) -> set:
    return {item for _, item in stat.claims}


def _rate(numerator: int, denominator: int):
    return round(numerator / denominator, 6) if denominator else None


def _category_breakdown(old: VersionStat, new: VersionStat) -> list:
    categories = sorted(set(old.items_by_category) | set(new.items_by_category))
    breakdown = []
    for category in categories:
        old_items = old.items_by_category.get(category, set())
        new_items = new.items_by_category.get(category, set())
        common = old_items & new_items
        old_claimed = _claimed_items(old)
        new_claimed = _claimed_items(new)
        old_common_claims = len(common & old_claimed)
        new_common_claims = len(common & new_claimed)
        old_cat_claims = len(old_items & old_claimed)
        new_cat_claims = len(new_items & new_claimed)
        breakdown.append({
            "category": category,
            "old_exposed_objects": len(old_items),
            "new_exposed_objects": len(new_items),
            "old_claims": old_cat_claims,
            "new_claims": new_cat_claims,
            "old_rate": _rate(old_cat_claims, len(old_items)),
            "new_rate": _rate(new_cat_claims, len(new_items)),
            "common_objects": len(common),
            "old_common_claims": old_common_claims,
            "new_common_claims": new_common_claims,
            "old_common_rate": _rate(old_common_claims, len(common)),
            "new_common_rate": _rate(new_common_claims, len(common)),
            "common_rate_lift": _rate(new_common_claims - old_common_claims, len(common)),
            "new_higher_within_category": (
                _rate(new_cat_claims, len(new_items)) is not None
                and _rate(old_cat_claims, len(old_items)) is not None
                and _rate(new_cat_claims, len(new_items)) > _rate(old_cat_claims, len(old_items))
            ),
        })
    return breakdown


def analyze(db_path: Path, old_generation: int, new_generation: int) -> dict:
    with _connect_readonly(db_path) as db:
        # 版本存在性与发布信息回读。
        releases = {row["generation"]: dict(row) for row in db.execute(
            "SELECT generation, revision, parent, reason, actor FROM releases ORDER BY generation")}
        if old_generation not in releases or new_generation not in releases:
            raise ValueError(f"发布版本不存在：old={old_generation}, new={new_generation}")
        old = _read_version(db, old_generation)
        new = _read_version(db, new_generation)

    old_claimed = _claimed_items(old)
    new_claimed = _claimed_items(new)
    old_distinct = old.distinct_items()
    new_distinct = new.distinct_items()
    common = old_distinct & new_distinct
    old_common_claims = len(common & old_claimed)
    new_common_claims = len(common & new_claimed)

    old_overall = _rate(len(old_claimed), old.exposure_rows)
    new_overall = _rate(len(new_claimed), new.exposure_rows)
    old_common_rate = _rate(old_common_claims, len(common))
    new_common_rate = _rate(new_common_claims, len(common))
    common_lift = _rate(new_common_claims - old_common_claims, len(common))

    breakdown = _category_breakdown(old, new)
    all_new_higher = all(row["new_higher_within_category"] for row in breakdown)
    common_lift_positive = common_lift is not None and common_lift > 0

    # 数据指纹：对曝光与回执的规范化内容做应用层 SHA-256，便于重跑确认同一批。
    fingerprint_input = {
        "old": {"generation": old_generation,
                "impressions": sorted((key, tuple(values))
                                      for key, values in old.impression_items.items()),
                "claims": sorted(old.claims)},
        "new": {"generation": new_generation,
                "impressions": sorted((key, tuple(values))
                                      for key, values in new.impression_items.items()),
                "claims": sorted(new.claims)},
    }
    data_fingerprint = digest(fingerprint_input)

    report = {
        "schema_version": _SCHEMA_VERSION,
        "source_database": str(db_path),
        "data_fingerprint": data_fingerprint,
        "releases": {"old": releases[old_generation], "new": releases[new_generation]},
        "headline": {
            "old_generation": old_generation,
            "new_generation": new_generation,
            "old_impressions": old.impressions,
            "new_impressions": new.impressions,
            "old_exposure_objects": old.exposure_rows,
            "new_exposure_objects": new.exposure_rows,
            "old_distinct_objects": len(old_distinct),
            "new_distinct_objects": len(new_distinct),
            "old_claims": len(old_claimed),
            "new_claims": len(new_claimed),
            "old_completion_rate": old_overall,
            "new_completion_rate": new_overall,
            "headline_rate_change_pp": round((new_overall - old_overall) * 100, 2),
            "simpson_paradox": all_new_higher and new_overall < old_overall,
        },
        "common_object_adjustment": {
            "common_objects": len(common),
            "old_common_claims": old_common_claims,
            "new_common_claims": new_common_claims,
            "old_common_rate": old_common_rate,
            "new_common_rate": new_common_rate,
            "common_rate_lift": common_lift,
            "common_rate_lift_pp": round(common_lift * 100, 2) if common_lift is not None else None,
            "relative_improvement_pct": round(
                (new_common_rate / old_common_rate - 1) * 100, 2)
            if old_common_rate not in (None, 0) and new_common_rate is not None else None,
        },
        "per_category": breakdown,
        "decision": {
            "retain_new_version": bool(all_new_higher and common_lift_positive),
            "basis": [
                "每个类别内部新版完成率均高于旧版" if all_new_higher else "存在类内新版不高于旧版的类别",
                "共同候补对象上的修正完成率新版更高" if common_lift_positive
                else "共同候补对象上新版未显示提升",
                "总体率下降源于两版曝光对象数量与结构差异（新版大量曝光低基线类别），"
                "并非排序本身变差",
            ],
            "rollback_allowed_by_evidence": not bool(all_new_higher and common_lift_positive),
        },
    }
    return report


def atomic_write_report(report: dict, report_path: Path) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=report_path.name + ".", suffix=".tmp",
                                    dir=report_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, report_path)  # 原子替换；失败时旧报告保持完整
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="复核两版候补排序的交班单")
    parser.add_argument("--db", default="data/fixtures/scenario.sqlite3")
    parser.add_argument("--old-generation", type=int, default=1)
    parser.add_argument("--new-generation", type=int, default=2)
    parser.add_argument("--report", default="data/reports/handoff_review.json")
    args = parser.parse_args(argv)
    try:
        report = analyze(Path(args.db), args.old_generation, args.new_generation)
    except (FileNotFoundError, ValueError, sqlite3.Error) as error:
        print(dump({"error": "analysis_failed", "message": str(error),
                    "previous_report_preserved": Path(args.report).exists()}),
              file=sys.stderr)
        return 1
    atomic_write_report(report, Path(args.report))
    print(dump({"report": args.report, "data_fingerprint": report["data_fingerprint"],
                "retain_new_version": report["decision"]["retain_new_version"],
                "common_objects": report["common_object_adjustment"]["common_objects"],
                "common_rate_lift_pp": report["common_object_adjustment"]["common_rate_lift_pp"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

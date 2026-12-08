"""确定性场景生成：两个发布版本的曝光与认领回执。

生成的数据复刻交班单上的辛普森悖论：
- 旧版总体认领完成率严格为 0.52（52/100 个曝光对象）；
- 新版总体认领完成率严格为 0.26（130/500 个曝光对象）；
- 但在每个类别（场次）内部，新版的完成率都高于旧版；
- 两版曝光的候补对象数量相差很大（100 vs 500），并存在共同候补对象。

只使用标准库，直接写入与线上同构的 impressions / responses 表，
反馈通道的去重约束（PRIMARY KEY(impression,item,event)、INSERT OR IGNORE）
与 app/feedback.py、app/schema.py 保持一致。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

from app.db import Store
from app.domain.contracts import POLICY
from app.jsoncodec import dump
from app.policies import stage
from app.releases import publish
from app.service import CatalogService

# 每个类别：共同对象数 K，旧版 (曝光数, 完成数, 其中共同对象完成数)，
# 新版 (曝光数, 完成数, 其中共同对象完成数)。
# 旧版合计 100 曝光 / 52 完成 = 0.52；新版合计 500 曝光 / 130 完成 = 0.26。
# 类内对照（新版均严格更高）：
#   WT-noon    旧 33/55=0.6000  新 13/20=0.6500
#   WT-evening 旧 18/35=0.5143  新 32/60=0.5333
#   WT-roof    旧  1/10=0.1000  新 85/420=0.2024
CATEGORY_PLAN = {
    "WT-noon":    {"common": 12, "old": (55, 33, 7),  "new": (20, 13, 9)},
    "WT-evening": {"common": 12, "old": (35, 18, 6),  "new": (60, 32, 8)},
    "WT-roof":    {"common": 8,  "old": (10, 1, 0),   "new": (420, 85, 2)},
}
ITEMS_PER_IMPRESSION = 3
CLAIM_EVENT = "completed"
_TOKEN = {"noon": "WT-noon", "evening": "WT-evening", "roof": "WT-roof"}


@dataclass(frozen=True)
class CategoryPlan:
    category: str
    common: int
    old_n: int
    old_claims: int
    old_common_claims: int
    new_n: int
    new_claims: int
    new_common_claims: int


def _plans():
    result = []
    for category, detail in CATEGORY_PLAN.items():
        old_n, old_claims, old_common_claims = detail["old"]
        new_n, new_claims, new_common_claims = detail["new"]
        common = detail["common"]
        assert common <= min(old_n, new_n)
        assert old_common_claims <= min(common, old_claims)
        assert new_common_claims <= min(common, new_claims)
        result.append(CategoryPlan(category, common, old_n, old_claims, old_common_claims,
                                   new_n, new_claims, new_common_claims))
    return result


# 编号约定：
#   0..K-1            两版共同候补对象
#   10000+            旧版独有对象
#   20000+            新版独有对象
# 因此两版曝光对象的交集严格等于共同对象集合。
OLD_ONLY_BASE = 10_000
NEW_ONLY_BASE = 20_000


def item_id(category: str, index: int) -> str:
    return f"WT-Q-{category.split('-', 1)[1].upper()}-{index:05d}"


def category_of(item: str) -> str:
    return _TOKEN[item.split("-")[2].lower()]


def build_plan():
    """返回每版本每类别的曝光对象序列与认领对象集合（确定性，无随机源）。"""
    plan = {"old": {}, "new": {}}
    for piece in _plans():
        # 共同对象段 + 版本独有对象段；独有段从不同基数起，保证两版交集只有共同对象。
        common_ids = [item_id(piece.category, i) for i in range(piece.common)]
        old_only = [item_id(piece.category, OLD_ONLY_BASE + i)
                    for i in range(piece.old_n - piece.common)]
        new_only = [item_id(piece.category, NEW_ONLY_BASE + i)
                    for i in range(piece.new_n - piece.common)]
        versions = (
            ("old", common_ids + old_only, piece.old_claims, piece.old_common_claims),
            ("new", common_ids + new_only, piece.new_claims, piece.new_common_claims),
        )
        for version, exposed, claims, common_claims in versions:
            # 共同对象认领取前缀；剩余名额落在独有对象前缀上，保证可复算。
            claimed = set(exposed[:common_claims])
            claimed.update(exposed[piece.common:piece.common + (claims - common_claims)])
            assert len(claimed) == claims
            plan[version][piece.category] = {"exposures": exposed, "claims": claimed}
    return plan


def create_database(db_path: Path):
    """建库并发布两个 generation，返回 (旧版, 新版) 的 generation。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    service = CatalogService(db_path)
    old_generation = service.seed()["generation"]
    # 新版策略：偏好权重更高（0.6/0.4 -> 0.4/0.6），代表“刚换上的候补排序”。
    new_policy = {**POLICY, "wait_weight": 0.4, "affinity_weight": 0.6}
    with service.store.transaction(write=True) as db:
        revision = stage(db, new_policy, "scenario")["revision"]
        new_generation = publish(db, revision, old_generation, "scenario", "publish")["generation"]
    return old_generation, new_generation


def populate(db_path: Path, old_generation: int, new_generation: int, *, duplicates: int = 0) -> dict:
    """写入曝光与回执；duplicates>0 时每版本额外写重复回执（必须全部被去重）。"""
    plan = build_plan()
    actor = "scenario-member"
    totals = {"old": {"impressions": 0, "exposures": 0, "claims": 0},
              "new": {"impressions": 0, "exposures": 0, "claims": 0},
              "duplicate_receipts_attempted": 0, "duplicate_receipts_accepted": 0}
    store = Store(db_path)
    with store.transaction(write=True) as db:
        for version, generation in (("old", old_generation), ("new", new_generation)):
            impression_seq = 0
            for category, detail in plan[version].items():
                exposures = detail["exposures"]
                claims = detail["claims"]
                for start in range(0, len(exposures), ITEMS_PER_IMPRESSION):
                    ids = list(dict.fromkeys(exposures[start:start + ITEMS_PER_IMPRESSION]))
                    impression_seq += 1
                    impression_id = f"IMP-{version.upper()}-{generation}-{impression_seq:06d}"
                    db.execute(
                        "INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                        (impression_id, actor, generation, dump(ids)),
                    )
                    totals[version]["impressions"] += 1
                    totals[version]["exposures"] += len(ids)
                    db.executemany(
                        "INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                        [(impression_id, item, CLAIM_EVENT) for item in ids if item in claims],
                    )
                    totals[version]["claims"] += sum(1 for item in ids if item in claims)
            if duplicates:
                rows = db.execute(
                    "SELECT impression,item,event FROM responses JOIN impressions "
                    "ON impressions.id=responses.impression WHERE impressions.generation=?",
                    (generation,)).fetchall()
                for row in rows[:duplicates]:
                    totals["duplicate_receipts_attempted"] += 1
                    totals["duplicate_receipts_accepted"] += db.execute(
                        "INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                        (row["impression"], row["item"], row["event"])).rowcount
    return totals


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成辛普森悖论两版曝光场景")
    parser.add_argument("--db", default="data/fixtures/scenario.sqlite3")
    parser.add_argument("--duplicates", type=int, default=25,
                        help="每个版本额外写入的重复回执条数（验证去重，不改变结论）")
    args = parser.parse_args(argv)
    db_path = Path(args.db)
    old_generation, new_generation = create_database(db_path)
    totals = populate(db_path, old_generation, new_generation, duplicates=args.duplicates)
    print(dump({"db": str(db_path), "old_generation": old_generation,
                "new_generation": new_generation, "totals": totals}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

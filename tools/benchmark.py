"""月底回放基准：约 6 万次曝光下的分析器耗时与峰值内存测量。

规模库沿用与主场景相同的辛普森结构（类内新版全更高、总体率下降、共同对象修正提升），
按目标曝光量线性放大计数。测量方式：在子进程中运行分析器，父进程用 resource.getrusage
读取子进程 ru_maxrss（Linux 上单位 KiB）与墙钟耗时，断言峰值内存 <= 96 MiB、耗时 <= 10 s。

只使用标准库。
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from app.db import Store
from app.domain.contracts import POLICY
from app.jsoncodec import dump, load
from app.policies import stage
from app.releases import publish
from app.service import CatalogService
from tools.scenario import CLAIM_EVENT, ITEMS_PER_IMPRESSION, item_id
from tools.analyze import atomic_write_report, analyze

# 规模场景的类别配比（曝光数之和约 6 万），保持类内新版更高、总体率下降。
# (common, old_n, old_claims, old_common_claims, new_n, new_claims, new_common_claims)
SCALE_PLAN = {
    "WT-noon":    (40, 4000, 2400, 26, 8000, 5200, 30),
    "WT-evening": (40, 4000, 2000, 22, 16000, 8400, 26),
    "WT-roof":    (20, 2000, 200, 2, 26000, 5200, 5),
}
OLD_ONLY_BASE = 10_000
NEW_ONLY_BASE = 20_000
MEMORY_LIMIT_MIB = 96
TIME_LIMIT_SECONDS = 10.0


def build_scale_database(db_path: Path):
    if db_path.exists():
        db_path.unlink()
    service = CatalogService(db_path)
    old_generation = service.seed()["generation"]
    new_policy = {**POLICY, "wait_weight": 0.4, "affinity_weight": 0.6}
    with service.store.transaction(write=True) as db:
        revision = stage(db, new_policy, "scale")["revision"]
        new_generation = publish(db, revision, old_generation, "scale", "publish")["generation"]

    store = Store(db_path)
    with store.transaction(write=True) as db:
        impression_seq = 0
        for category, (common, old_n, old_claims, old_common,
                       new_n, new_claims, new_common) in SCALE_PLAN.items():
            common_ids = [item_id(category, i) for i in range(common)]
            for version, generation, n, claims, common_claims, base in (
                ("OLD", old_generation, old_n, old_claims, old_common, OLD_ONLY_BASE),
                ("NEW", new_generation, new_n, new_claims, new_common, NEW_ONLY_BASE),
            ):
                only = [item_id(category, base + i) for i in range(n - common)]
                exposed = common_ids + only
                claimed = set(exposed[:common_claims])
                claimed.update(exposed[common:common + (claims - common_claims)])
                impression_rows = []
                response_rows = []
                for start in range(0, len(exposed), ITEMS_PER_IMPRESSION):
                    ids = list(dict.fromkeys(exposed[start:start + ITEMS_PER_IMPRESSION]))
                    impression_seq += 1
                    impression_id = f"IMP-{version}-{generation}-{impression_seq:07d}"
                    impression_rows.append((impression_id, "scale-member", generation, dump(ids)))
                    response_rows.extend((impression_id, item, CLAIM_EVENT)
                                         for item in ids if item in claimed)
                db.executemany("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                               impression_rows)
                db.executemany("INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                               response_rows)
    return old_generation, new_generation


def _run_in_subprocess(db_path: Path, old_generation: int, new_generation: int, report_path: Path):
    # 子进程通过命令行调用分析器，确保测量的是完整进程的 RSS，而非父进程。
    cmd = [sys.executable, "-m", "tools.analyze",
           "--db", str(db_path),
           "--old-generation", str(old_generation),
           "--new-generation", str(new_generation),
           "--report", str(report_path)]
    started = time.perf_counter()
    completed = subprocess.run(cmd, capture_output=True, text=True, check=True)
    elapsed = time.perf_counter() - started
    # 父进程视角的子进程峰值 RSS（Linux: KiB）。
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    peak_kib = usage.ru_maxrss
    return elapsed, peak_kib, completed.stdout.strip()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="6 万曝光回放基准")
    parser.add_argument("--workdir", default=None, help="临时目录，默认系统临时目录")
    parser.add_argument("--keep", action="store_true", help="保留规模库与报告")
    args = parser.parse_args(argv)
    temp_dir = tempfile.TemporaryDirectory(prefix="handoff-bench-", dir=args.workdir)
    root = Path(temp_dir.name)
    db_path = root / "scale.sqlite3"
    report_path = root / "report.json"
    try:
        old_generation, new_generation = build_scale_database(db_path)
        # 先在进程内核算曝光总量，确认达到 6 万量级。
        with Store(db_path).transaction() as db:
            total_exposures = 0
            for generation in (old_generation, new_generation):
                for row in db.execute("SELECT ids FROM impressions WHERE generation=?", (generation,)):
                    total_exposures += len(load(row["ids"]))
        elapsed, peak_kib, stdout = _run_in_subprocess(db_path, old_generation, new_generation, report_path)
        peak_mib = peak_kib / 1024
        report = analyze(db_path, old_generation, new_generation)
        result = {
            "total_exposure_objects": total_exposures,
            "elapsed_seconds": round(elapsed, 3),
            "peak_rss_mib": round(peak_mib, 2),
            "memory_limit_mib": MEMORY_LIMIT_MIB,
            "time_limit_seconds": TIME_LIMIT_SECONDS,
            "within_memory_budget": peak_mib <= MEMORY_LIMIT_MIB,
            "within_time_budget": elapsed <= TIME_LIMIT_SECONDS,
            "retain_new_version": report["decision"]["retain_new_version"],
            "headline": report["headline"],
            "common": report["common_object_adjustment"],
            "analyzer_stdout": stdout,
            "report": str(report_path),
        }
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        if args.keep:
            kept_db = Path("data/fixtures/scale.sqlite3")
            kept_report = Path("data/reports/scale_review.json")
            kept_db.parent.mkdir(parents=True, exist_ok=True)
            os.replace(db_path, kept_db)
            atomic_write_report(report, kept_report)
            result["kept_db"] = str(kept_db)
            result["kept_report"] = str(kept_report)
        ok = result["within_memory_budget"] and result["within_time_budget"]
        return 0 if ok else 3
    finally:
        if not args.keep:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())

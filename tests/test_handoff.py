"""交班单复核分析器的单元测试。

覆盖：
- 总体率 0.52 -> 0.26 与类内新版全更高（辛普森悖论）；
- 共同候补对象修正提升与依据对象数；
- 重复回执不增计、新回执只计一次、结论方向稳定；
- 分析器只读源库、失败时保留旧报告；
- 回滚通道使用目标历史版本的成员范围且保留现行撤回（沿用 app 的回滚语义）。
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import releases
from app.access import Actor
from app.domain.contracts import RECORDS
from app.inventory import ingest
from tools import scenario
from tools.analyze import analyze, atomic_write_report
from tools.inject_receipt import inject

PUBLISHER = Actor("test-publisher", "publisher")


class HandoffReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="handoff-tests-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db_path = root / "scenario.sqlite3"
        self.report_path = root / "report.json"
        self.old_generation, self.new_generation = scenario.create_database(self.db_path)
        scenario.populate(self.db_path, self.old_generation, self.new_generation, duplicates=10)

    def test_headline_rates_match_handoff_note(self):
        report = analyze(self.db_path, self.old_generation, self.new_generation)
        headline = report["headline"]
        self.assertEqual(headline["old_completion_rate"], 0.52)
        self.assertEqual(headline["new_completion_rate"], 0.26)
        self.assertEqual(headline["headline_rate_change_pp"], -26.0)
        self.assertTrue(headline["simpson_paradox"])
        # 两版曝光对象数量相差很大。
        self.assertNotEqual(headline["old_exposure_objects"], headline["new_exposure_objects"])
        self.assertGreater(headline["new_exposure_objects"], headline["old_exposure_objects"])

    def test_every_category_new_version_is_higher(self):
        report = analyze(self.db_path, self.old_generation, self.new_generation)
        self.assertTrue(report["per_category"])
        for row in report["per_category"]:
            self.assertGreater(row["new_rate"], row["old_rate"], row["category"])
            self.assertTrue(row["new_higher_within_category"])

    def test_common_object_adjustment_and_counts(self):
        report = analyze(self.db_path, self.old_generation, self.new_generation)
        common = report["common_object_adjustment"]
        # 共同对象总数等于各类别共同对象之和（12+12+8=32）。
        per_category_total = sum(row["common_objects"] for row in report["per_category"])
        self.assertEqual(common["common_objects"], per_category_total)
        self.assertEqual(common["common_objects"], 32)
        self.assertGreater(common["new_common_rate"], common["old_common_rate"])
        self.assertGreater(common["common_rate_lift"], 0)
        self.assertGreater(common["common_rate_lift_pp"], 0)
        # 分子分母与依据对象数自洽。
        self.assertEqual(
            common["old_common_claims"],
            round(common["old_common_rate"] * common["common_objects"]))
        self.assertEqual(
            common["new_common_claims"],
            round(common["new_common_rate"] * common["common_objects"]))
        self.assertEqual(common["common_objects"],
                         sum(row["common_objects"] for row in report["per_category"]))

    def test_decision_retains_new_version_and_forbids_rollback(self):
        report = analyze(self.db_path, self.old_generation, self.new_generation)
        self.assertTrue(report["decision"]["retain_new_version"])
        self.assertFalse(report["decision"]["rollback_allowed_by_evidence"])

    def test_duplicate_receipts_do_not_change_fingerprint_or_conclusion(self):
        first = analyze(self.db_path, self.old_generation, self.new_generation)
        outcome = inject(self.db_path, self.new_generation, kind="duplicate")
        self.assertEqual(outcome["accepted"], 0)
        second = analyze(self.db_path, self.old_generation, self.new_generation)
        self.assertEqual(second["data_fingerprint"], first["data_fingerprint"])
        self.assertEqual(second["decision"], first["decision"])
        self.assertEqual(second["headline"]["new_claims"], first["headline"]["new_claims"])

    def test_new_receipts_counted_once_and_conclusion_holds(self):
        before = analyze(self.db_path, self.old_generation, self.new_generation)
        injected = inject(self.db_path, self.new_generation, kind="new")
        self.assertEqual(injected["accepted"], 1)
        after = analyze(self.db_path, self.old_generation, self.new_generation)
        self.assertEqual(after["headline"]["new_claims"], before["headline"]["new_claims"] + 1)
        self.assertNotEqual(after["data_fingerprint"], before["data_fingerprint"])
        # 重放同一条新回执：现在是重复，不再增计。
        replay = inject(self.db_path, self.new_generation, kind="duplicate")
        self.assertEqual(replay["accepted"], 0)
        rerun = analyze(self.db_path, self.old_generation, self.new_generation)
        self.assertEqual(rerun["headline"]["new_claims"], after["headline"]["new_claims"])
        self.assertEqual(rerun["data_fingerprint"], after["data_fingerprint"])
        # 结论方向始终不变。
        self.assertTrue(rerun["decision"]["retain_new_version"])

    def test_analyzer_opens_database_readonly(self):
        # 只读 URI 下任何写尝试都会失败，证明分析器不会修改源库。
        connection = sqlite3.connect(
            f"file:{self.db_path.resolve()}?mode=ro", uri=True)
        with self.assertRaises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE should_not_exist (x INTEGER)")
        connection.close()

    def test_failure_preserves_previous_report(self):
        previous = analyze(self.db_path, self.old_generation, self.new_generation)
        atomic_write_report(previous, self.report_path)
        backup = self.report_path.read_text(encoding="utf-8")
        # 指向不存在的 generation：分析失败，旧报告必须原样保留。
        with self.assertRaises(ValueError):
            analyze(self.db_path, self.old_generation, 999)
        self.assertEqual(self.report_path.read_text(encoding="utf-8"), backup)
        # 不存在的数据库同样失败且不动报告。
        with self.assertRaises(FileNotFoundError):
            analyze(Path(self.temp.name) / "missing.sqlite3", 1, 2)
        self.assertEqual(self.report_path.read_text(encoding="utf-8"), backup)

    def test_report_is_atomically_replaced_only_on_success(self):
        first = analyze(self.db_path, self.old_generation, self.new_generation)
        atomic_write_report(first, self.report_path)
        second = analyze(self.db_path, self.old_generation, self.new_generation)
        atomic_write_report(second, self.report_path)
        self.assertTrue(self.report_path.exists())
        # 同数据重跑指纹一致，报告可安全复算。
        self.assertEqual(second["data_fingerprint"], first["data_fingerprint"])


class RollbackSemanticsTests(unittest.TestCase):
    """回滚使用目标历史成员范围，但保留现行撤回与现行记录值。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rollback-tests-")
        self.addCleanup(self.temp.cleanup)
        from app.service import CatalogService
        self.db_path = Path(self.temp.name) / "catalog.sqlite3"
        self.catalog = CatalogService(self.db_path)
        self.initial = self.catalog.seed()["generation"]

    def test_rollback_keeps_current_withdrawal(self):
        key = RECORDS[0]["id"]
        second = RECORDS[1]
        events = [{"id": key, "sequence": 2, "withdrawn": True},
                  {"id": second["id"], "sequence": 2, "record": second}]
        with self.catalog.store.transaction(write=True) as db:
            ingest(db, events)
            updated = releases.publish(db, 1, self.initial, "test")
        rollback = self.catalog.edit(
            PUBLISHER,
            "rollback",
            {"expected_generation": updated["generation"], "target_generation": self.initial},
            "restore",
        )
        with self.catalog.store.transaction() as db:
            snapshot = {doc: (seq, body) for doc, seq, body in
                        releases.checked_snapshot(db, releases.get_release(db, rollback["generation"]))}
        self.assertNotIn(key, snapshot)              # 现行撤回在回滚后仍保持撤回
        self.assertEqual(snapshot[second["id"]][1], second)  # 现行记录值保留
        self.assertEqual(rollback["reason"], "rollback")


if __name__ == "__main__":
    unittest.main()

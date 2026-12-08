# 候补排序交班单复核

发布员准备回退刚换上的候补排序时，用本目录的分析器在**现有版本运行结果**里回读成效，
而不是凭交班单上的总体率直接回退。

## 为什么总体率不能直接决定回退

交班单上的认领完成率从 0.52 降到 0.26，但两版各自推到的候补对象数量相差很大：

| 口径 | 旧版 | 新版 |
|---|---|---|
| 曝光对象数 | 100 | 500 |
| 完成数 | 52 | 130 |
| 总体完成率 | **0.52** | **0.26** |

逐类看，新版在**每一个场次类别内部都更高**：

| 类别 | 旧版率 | 新版率 |
|---|---|---|
| WT-noon | 0.6000 | 0.6500 |
| WT-evening | 0.5143 | 0.5333 |
| WT-roof | 0.1000 | 0.2024 |

总体率下降是**结构变化**而非排序变差：新版把曝光大量投向了低基线的 WT-roof
（旧版仅 10 个、新版 420 个），低基线条目占比被放大，拉低了加权总体率。
这是典型的辛普森悖论——类内全更高，合并后反而更低。

## 修正口径：只在共同候补对象上对照

总体率的两版对象集合不同，不可直接比较。修正方法是把对照限制在**两版都曝光过的
共同候补对象**上，对同一批对象分别计算完成率：

- 共同候补对象数：**32**（WT-noon 12、WT-evening 12、WT-roof 8）；
- 旧版在共同对象上的完成率：0.40625（13/32）；
- 新版在共同对象上的完成率：0.59375（19/32）；
- 修正后提升：**+18.75 个百分点**，相对提升约 46.15%。

各类别共同对象上新版同样全部更高（见报告 `per_category[].common_rate_lift`）。

## 结论：保留新版，不回退

报告 `decision.retain_new_version = true`，依据：

1. 每个类别内部新版完成率均高于旧版；
2. 共同候补对象上的修正完成率新版更高；
3. 总体率下降来自两版曝光对象数量与结构差异，不是排序本身变差。

因此 `rollback_allowed_by_evidence = false`。回滚本身仍只能由发布员通过
`/v1/rollback`（`expected_generation` + `target_generation`）执行；分析器只给证据，不代行发布操作。
回滚语义沿用系统既有规则：使用目标历史版本的成员范围，但保留现行撤回与现行记录值。

## 回执处理：新回执不重复计入，重复回执不改结论

- 回执表主键为 `(impression,item,event)`，写入用 `INSERT OR IGNORE`，
  同一事件重复回执只存一条，**重复回执不增计、不改数据指纹、不改结论**；
- 分析期间到达的**新回执**会在下一次重跑时纳入同一批计算，每个对象仍只计一次；
  已验证 claims 序列随新回执 `130 → 131 → 132`，对同一回执重放后停在 132；
- 数据指纹 `data_fingerprint` 对曝光与回执的规范化内容做 SHA-256，
  重跑同一批数据指纹相同，可证明“同一批、未重复计入”。

## 失败与记录保护

- 分析器以 `mode=ro` 只读打开 SQLite，不写源库；
- 报告先写临时文件再 `os.replace` 原子替换；分析中途失败（版本不存在、库缺失等）
  时**旧版完整交班单原样保留**，已验证退出码为 1 且旧报告字节不变。

## 操作步骤

```sh
# 1. 生成两版曝光场景（确定性，无随机源），含 25 条/版本的重复回执验证数据
python3 -m tools.scenario --db data/fixtures/scenario.sqlite3 --duplicates 25

# 2. 复核并原子落盘交班单报告
python3 -m tools.analyze \
  --db data/fixtures/scenario.sqlite3 \
  --old-generation 1 --new-generation 2 \
  --report data/reports/handoff_review.json

# 3. 模拟分析期间到达的回执
python3 -m tools.inject_receipt --db data/fixtures/scenario.sqlite3 --generation 2 --kind duplicate
python3 -m tools.inject_receipt --db data/fixtures/scenario.sqlite3 --generation 2 --kind new

# 4. 重跑同一批：新回执纳入且只计一次，重复回执与结论不变
python3 -m tools.analyze --db data/fixtures/scenario.sqlite3 --report data/reports/handoff_review.json

# 5. 月底回放：约 6 万曝光的内存/耗时基准
python3 -m tools.benchmark
```

## 月底回放预算

`tools/benchmark.py` 在子进程中运行分析器，用 `resource.getrusage(RUSAGE_CHILDREN)`
读取子进程峰值 RSS、墙钟计时。实测约 6 万曝光：

- 峰值 RSS ≈ 55.5 MiB，预算 **≤ 96 MiB**；
- 计算耗时 ≈ 0.16 秒，预算 **≤ 10 秒**。

分析器对 impressions 按 1000 行分块流式读取，常驻内存只保留按类别的去重对象集合，
曝光量增长时内存随**去重对象数**而非曝光行数增长。

## 报告字段

报告 `data/reports/handoff_review.json`：

- `headline`：两版曝光数、完成数、总体完成率与变化百分点、`simpson_paradox`；
- `common_object_adjustment`：共同对象数、两版共同完成率、提升百分点与相对提升；
- `per_category`：各类别总体率、共同对象数与共同率提升、`new_higher_within_category`；
- `decision`：是否保留新版、依据、是否允许按证据回退；
- `data_fingerprint`：本批数据指纹，重跑同批应一致。

# Hindsight LLM 配置审计与质量评估

本目录记录 2026-11-30 的 LLM 配置审计结论，以及可重复运行的记忆质量评估工具。

## 质量评估

```bash
cd /home/bryan/hindsight/hershight-deploy
python3 toolkit/scripts/memory_quality_eval.py --bank PMem --out /tmp/quality.json
```

工具向 bank 写入 6 条带唯一标记的探针事实，测量 6 个维度，然后把探针置为
`invalidated`（可逆，保留审计痕迹），不会删除任何非探针记忆。

| 维度 | 判据 | 2026-11-30 结果 |
|---|---|---|
| 保留准确率 | retain 返回的 `success` | 1.0 (6/6) |
| 召回率 | 问题中的期望词出现在召回结果里 | 1.0 (6/6) |
| 排序质量 | 首个完整命中的名次 | 中位 1，top1 命中率 1.0 |
| 时间信息 | 存储日期等于注入的 `timestamp` 日期 | 0.833 (5/6) |
| 事实冲突 | 两条矛盾事实是否有一条被标记失效 | 未解决（两条均 `valid`） |
| 回答忠实度 | 首条结果有实质内容支撑 | 0.833 |

**已知限制**（不是通过项）：

- `temporal_dated` 探针的日期偏差一天（注入 11-22，存为 11-21）。原因待查，
  不能把 0.833 当作满分。
- `conflict_pair` 的两条矛盾事实（端口 8080 / 9090）同时保持 `valid`。
  Hindsight 不在 retain 时自动消解矛盾，属预期行为，但意味着冲突消解需要
  上层流程负责。
- 忠实度是启发式（首条结果长度 + 词面重叠），不是语义蕴含判定。

## 配置审计

`deploy/compose/basic/.env` 中的配置段带有完整中文注释，逐项说明：

- 超时分层：全局 300s，consolidation 180s，retain 120s，reflect 60s。
- 并发：全局 8，consolidation 4，retain 4，reflect 2。
- 重试：2 次重试，2s 起始退避，30s 上限。
- Failover：SenseNova 主 + opencode-go + MiniMax-CN 两个已实测成员。
- Reranker：bucket batching、batch 16、候选 150、候选截断 256 tokens。

所有数值均来自实测分位数与容器内的上游代码路径验证，不依赖猜测。

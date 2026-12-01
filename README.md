# Hindsight Deployment & Operations Toolkit

部署和运维 [Hindsight](https://github.com/vectorize-io/hindsight) 的社区工具包：Docker Compose
部署配置、声明式 Memory Bank 管理、备份—恢复闭环、健康检查与客户端接入校验。

> 本仓库由社区维护，**不是 Hindsight 上游项目**，也不代表上游对特定客户端、模型或运行环境的官方支持。
> 记忆检索、提取、反思等核心能力由上游 Hindsight 负责；本仓库只负责**部署、生命周期管理、配置治理、数据安全与客户端接入**。

---

## 目录

- [它解决什么问题](#它解决什么问题)
- [核心特性](#核心特性)
- [快速开始](#快速开始)
- [部署模式](#部署模式)
- [Python 工具包](#python-工具包)
- [Memory Bank 声明式管理](#memory-bank-声明式管理)
- [备份与恢复](#备份与恢复)
- [健康检查与可观测性](#健康检查与可观测性)
- [客户端接入](#客户端接入)
- [Web 管理界面](#web-管理界面)
- [升级与镜像完整性](#升级与镜像完整性)
- [安全基线](#安全基线)
- [故障排查](#故障排查)
- [开机自启（systemd 用户服务）](#开机自启systemd-用户服务)
- [仓库结构](#仓库结构)
- [开发与测试](#开发与测试)
- [许可证](#许可证)

---

## 它解决什么问题

单机跑 Hindsight 不难，难的是**长期把它跑住**：

| 需求 | 本仓库的答案 |
| --- | --- |
| 换个客户端（Hermes / Cursor / Codex）接入 | `clients/` 适配器 + 全链路 `validate` |
| Bank 应该存在、应该长什么样 | `memory-bank/` 声明 + JSON Schema + 幂等 provisioning |
| 数据会不会丢 | 备份 → 校验 → **恢复演练** → 恢复，四步都有命令和证据 |
| 升级会不会炸 | 升级前备份门禁 + 迁移检查 + 部署证据报告 |
| 服务"还活着"但其实不能用 | 健康检查覆盖容器 unhealthy、数据库连接、**真实 LLM 推理** |
| 别人改了配置怎么办 | 非回环远程地址强制 HTTPS、审计日志哈希链、证据文件 |

## 核心特性

- **两种部署模式**：Basic（内置 PostgreSQL，单机）/ Production（独立 PostgreSQL + pgvector）。
- **固定镜像 digest**：先解析不可变 `sha256`，再对**该 digest** 验签，部署的是签名覆盖的内容。
- **fail closed**：缺 `HINDSIGHT_IMAGE_TAG`、缺 `.env`、备份校验不通过 —— 一律拒绝执行，不静默回退。
- **零停机幂等 provisioning**：重复执行不重复建 Bank、不重复导入种子。
- **恢复演练**：`backup-drill` 在一次性容器里真的恢复并查询，证明备份可用，而不是只看校验和。
- **诚实的权限语义**：区分"路径可用"与"已授权"，区分"本地策略"与"服务端强制"。
- **不重复造轮子**：Web UI 用上游 Control Plane，备份/恢复用上游 `hindsight-admin`。

---

## 快速开始

### 环境要求

- Linux / WSL2 / Docker Desktop
- Docker Engine、Docker Compose V2
- Python 3.12+（仅使用 Python 工具包时需要）

```bash
./deploy/scripts/system-check.sh
```

### 三步部署（Basic）

```bash
cd deploy/compose/basic
cp .env.example .env
chmod 600 .env
# 编辑 .env：填入真实的 LLM provider API key，确认 HINDSIGHT_IMAGE_TAG
docker compose --env-file .env -f hindsight.yaml config   # 静态校验
docker compose --env-file .env -f hindsight.yaml up -d      # 启动
```

或者用带完整流水线的部署脚本（推荐）：

```bash
./deploy/scripts/deploy.sh --mode basic --verify
```

`deploy.sh` 会依次执行 10 个阶段，任一阶段失败即中止：

```
Preflight → 配置校验 → Digest 解析 → 签名验证 → 备份门禁
→ Compose 部署 → 数据库迁移检查 → API 健康检查 → LLM 推理检查 → 部署证据
```

### 验证

```bash
hindsight-deploy health --check-llm
```

```
✓ docker: v29.10.1
✓ containers: 1/1 required service(s) healthy
✓ service:llama: optional (profile local-llm not enabled)
✓ service:hindsight: hindsight: running; healthy
✓ service:hindsight:startup: running
✓ service:hindsight:health: healthy
✓ service:hindsight:dependencies: no dependencies
✓ api: status=healthy
✓ database: database=connected
✓ version: api_version=1.3.0
✓ llm: model=<你的模型>
✅ 健康检查通过
```

---

## 部署模式

### Basic —— 内置 PostgreSQL

`deploy/compose/basic/hindsight.yaml`

使用 Hindsight 内置的 PostgreSQL（pg0），数据存放在 `pg_data` 卷。适合单机自用。

| 服务 | 端口 | 说明 |
| --- | --- | --- |
| API | `127.0.0.1:8888` | REST + MCP 端点 |
| Control Plane | `127.0.0.1:9999` | Web 管理界面 |
| llama.cpp sidecar | `127.0.0.1:8080` | 可选，`local-llm` profile |

默认 LLM provider 是**远程**的（Groq 兼容端点），**不是**离线部署。可选的 llama.cpp
sidecar 位于 `local-llm` Compose profile，不会自动启动：

```bash
# 想用本地推理：启动 sidecar
docker compose --profile local-llm --env-file .env -f hindsight.yaml up -d
# 并在 .env 中把 provider 指向 sidecar
# HINDSIGHT_API_LLM_BASE_URL=http://llama:8080/v1
```

> ⚠️ 只启动 sidecar 而不覆盖 `HINDSIGHT_API_LLM_BASE_URL` 是无效的；反过来，
> 把 base URL 指向 sidecar 却不加 `--profile local-llm` 会导致推理不可用。

#### 多模型 failover 链（可选）

Hindsight 原生支持多成员 LLM 链：无前缀的 `HINDSIGHT_API_LLM_*` 是成员 0（primary），
后备成员从 1 开始编号且**不可跳号**。

```text
HINDSIGHT_API_LLM_STRATEGY={"mode": "failover"}
HINDSIGHT_API_LLM_MAX_RETRIES=0          # 官方建议：立即切换，重试预算留给最后一个成员
HINDSIGHT_API_LLM_1_PROVIDER=openai
HINDSIGHT_API_LLM_1_BASE_URL=https://inference-api.nousresearch.com/v1
HINDSIGHT_API_LLM_1_API_KEY=<key>
HINDSIGHT_API_LLM_1_MODEL=upstage/solar-mini4:free
HINDSIGHT_API_LLM_1_MAX_RETRIES=2
```

两点注意：启动时会对每个成员发一次测试调用，成员不可用只告警不阻止启动
（`HINDSIGHT_API_SKIP_LLM_VERIFICATION=true` 可跳过）；若启用
`HINDSIGHT_API_RETAIN_BATCH_ENABLED=true`，整个批次只会落在第一个支持 batch API 的成员上，不会 fail over。

### Production —— 独立 PostgreSQL + pgvector

`deploy/compose/production/hindsight.yaml`

| 服务 | 端口 | 说明 |
| --- | --- | --- |
| API | `127.0.0.1:8889` | |
| Control Plane | `127.0.0.1:9998` | |
| PostgreSQL | 不发布到宿主机 | 仅 Docker 内部网络可达 |

首次初始化会执行 `CREATE EXTENSION vector`；**已有数据卷不会重跑初始化脚本**，
接入已有数据库前需确认 pgvector 已启用。密码用 `openssl rand -hex 32` 生成，
避免 URL 保留字符破坏连接串解析。

两个 profile 的 Compose **项目名不同**（`hindsight` / `hindsight-prod`），端口与容器名也错开，
因此可以在同一台机器上共存。

### 两模式共用的加固项

| 项 | 说明 |
| --- | --- |
| 镜像固定 | `HINDSIGHT_IMAGE` 可填 `repo@sha256:...`；只给 tag 时**缺 tag 即失败**，没有 `latest` 回退 |
| 资源限制 | Hindsight 默认 4 CPU / 8 GiB，Production PostgreSQL 默认 2 CPU / 4 GiB（`.env` 可调） |
| 访问密钥 | `HINDSIGHT_CP_ACCESS_KEY` 为 Web UI 加登录密钥 |
| worker 身份 | `HINDSIGHT_API_WORKER_ID` 固定，容器重建后任务不会悬挂 |
| 优雅停机 | `stop_grace_period: 75s`，让 worker 把在途任务交还 |
| 模型缓存 | `hf_cache` 卷挂到 `/home/hindsight/.cache/huggingface`，重建不重下模型 |
| HF 镜像 | `HF_ENDPOINT` 指向可达的 Hub；不可达时 API 会启动失败（`LocalEntryNotFoundError`） |

### 性能调优（可选）

两个默认行为在 CPU 机器上代价很高，可在 `.env` 中覆盖：

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `HINDSIGHT_API_{CONSOLIDATION,RETAIN,REFLECT}_LLM_REASONING_EFFORT` | 未设置 | 设 `none` 关闭模型的扩展思考。默认开启思考的模型（如 SenseNova 6.8 flash-lite）会把整段超时预算消耗在推理 token 上，正文为空并触发 `OutputTooLongError` |
| `HINDSIGHT_API_LLM_REASONING_EFFORT` | 未设置 | 上述操作级变量的兜底 |
| `HINDSIGHT_API_RERANKER_LOCAL_BUCKET_BATCHING` | `false` | 按长度分桶打分，减少 padding 浪费 |
| `HINDSIGHT_API_RERANKER_LOCAL_BATCH_SIZE` | `32` | 本地 reranker 的批大小 |
| `HINDSIGHT_API_RERANKER_MAX_CANDIDATES` | `300` | 进入 reranker 的候选上限（RRF 预筛后） |
| `HINDSIGHT_API_RERANKER_MAX_TOKENS_PER_CANDIDATE` | 不限 | 打分前截断超长候选 |

本机实测（4 vCPU / 8 GiB，sensenova-6.8-flash-lite + 本地 `hs-rerank-1`）：
`REASONING_EFFORT=none` 让 consolidation 单批从 58.6s 失败降为 6.4s（`thoughts_tokens=0`）；
reranker 三项一起开让 recall 从 49s 降到 10s（rerank 阶段 76.9s → 9.2s）。
候选上限调小会牺牲召回精度，收益与损失需实测权衡。

超时分层实测依据（修复后 91 次 consolidation / 32 次 dedup / 2 次 retain，0 错误）：
consolidation p50=12.2s / p90=29.9s / p99=47.6s / max=64.0s；
dedup p50=4.2s / max=42.1s；retain p50=13.2s / max=14.8s。
据此定档：全局 300s、consolidation 180s、retain 120s、reflect 60s。
reflect 原继承 900s，但其 wall timeout 只有 300s —— 单次请求的截止时间
大于整个操作的墙钟，等于形同虚设。

Failover 链：主 SenseNova 不变，成员 1 = opencode-go / hy4-flash-free，
成员 2 = MiniMax-CN / MiniMax-M3.1-Flash。两者都用 Hindsight 自己的
`OpenAICompatibleLLM` 跑过真实 consolidation 负载并返回合法 JSON。
MiniMax-CN 拒绝 `reasoning_effort=none`，必须按成员覆盖为 `low`。
实测主成员不可达时，4.4s 内自动切到成员 1，cooldown 60s 生效。

记忆质量评估工具：`toolkit/scripts/memory_quality_eval.py`（6 个探针覆盖
保留/召回/排序/时间/冲突/忠实度，探针用 PATCH 置为 invalidated，可逆且
只清理自己创建的），结果说明见 `memory-bank/quality-eval.md`。

---

## Python 工具包

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
hindsight-deploy --help
```

包版本以 `pyproject.toml` 为唯一来源（`hindsight_deploy.__version__` 与
`cli.__version__` 都从它解析，不会漂移）。

### 命令一览

**运维**

| 命令 | 作用 |
| --- | --- |
| `check` / `status` | 环境前置条件 / Compose 项目状态 |
| `health [--check-llm] [--evidence]` | 全服务健康：docker、容器（识别 unhealthy）、API、数据库、版本，可选真实 LLM 推理探测 |
| `metrics` | 服务端 Prometheus 指标摘要 |
| `audit [--verify]` | 本地审计日志（追加式 JSONL + SHA-256 哈希链，可检测篡改） |
| `web` | 打印上游 Control Plane 入口 |

**备份与恢复**

| 命令 | 作用 |
| --- | --- |
| `backup` | 创建备份（上游 `hindsight-admin backup` 优先，`pg_dump` 回退）+ SHA-256 + manifest |
| `backup-list` / `backup-inspect` | 列出 / 查看详情 |
| `backup-verify` | 校验完整性 |
| `backup-drill` | **恢复演练**：一次性容器内恢复并查询，产出恢复证据 |
| `backup-restore` | 恢复到目标实例（破坏性） |
| `backup-retention` / `backup-export` | 保留策略 / 导出 |

**升级**

| 命令 | 作用 |
| --- | --- |
| `upgrade --tag <tag> [--apply]` | 备份门禁 + tag 差异 + 写回 `.env`（默认只报告，不改文件） |

**Memory Bank**

| 命令 | 作用 |
| --- | --- |
| `provision` / `manifest` | 按 manifest 创建/校验 Bank 并导入模板（幂等） |
| `banks-list` / `banks-init` / `banks-validate` / `banks-permissions` | Bank 管理 |
| `mcp-capabilities` | MCP 能力广告 |
| `governance` | 治理策略报告：本地强制 vs 仅声明字段 |

**客户端**

| 命令 | 作用 |
| --- | --- |
| `validate --target <client>` | 接入全链路校验，**默认只读不写数据**（见下） |
| `client-targets` | 列出各客户端配置面与当前状态（只读） |
| `client-configure <client> [--dry-run]` | 把客户端指向本部署（自动备份 `.bak`） |

另有 `hindsight-memory` 命令组：`validate` / `provision` / `drift` / `seed-status` /
`report` / `baseline`（硬件基线对照）/ `perf`（recall 延迟与 token 消耗采集）。

---

## Memory Bank 声明式管理

`memory-bank/` 是 Bank 期望状态的**唯一来源**。每个子目录一个 Bank：

```text
memory-bank/
├── manifest.schema.json      # JSON Schema (Draft 2020-12)
├── default/
│   ├── manifest.json         # Bank 声明
│   └── seed.md               # 初始模板
└── README.md
```

`manifest.json` 声明：身份（`bank_id`/`name`/`purpose`/`mission`）、治理
（`ownership`/`scope`/`exclusions`/`recording_policy`）、供给（`provisioning.seed`）与 `tags`。

```bash
hindsight-memory validate                  # Schema 校验
hindsight-memory provision                 # 幂等创建 + 导入种子
hindsight-memory drift                     # 期望状态 vs 服务端实际
hindsight-memory seed-status               # 异步种子状态跟踪
hindsight-memory report                    # 综合报告
```

### 三层边界（重要）

| 层 | 内容 | 谁执行 |
| --- | --- | --- |
| Desired State | manifest 声明 | 本仓库 |
| Server State | `mission` 等服务端字段 | Hindsight 服务端 |
| Governance State | `ownership` / `scope` / `exclusions` / `recording_policy` | **仅本仓库（本地）** |

`ownership`、`exclusions`、`recording_policy` 由 `governance` 命令在**本地**评估，
Hindsight 服务端**不执行**它们。`drift` 输出会显式区分 `server_managed_fields` 与
`unmanaged_manifest_fields`，避免把本地元数据误读成服务端权限。

### 幂等与并发

- 重复执行不重复建 Bank、不重复导入种子（按模板 SHA-256 记录修订）。
- 异步种子状态机：`submitting → submitted → pending_confirmation → completed`，
  失败分支为 `failed` / `unknown` / `expired`。
  - 服务端未返回 `operation_id` 时标记 `unknown`，进入人工复核而不是静默卡住。
  - `submitting`（进程在写入前崩溃残留）或 `submitted` 但 operation 已失联的条目，
    超过 24 小时后判定 `expired`，**不会永久 pending**。
  - `submitting` / `unknown` / `expired` 一律 **不会自动重提交**：早期尝试是否已落地
    未知，盲目重试可能产生重复记忆。状态为 `manual_review_required`，需人工处理
    （删除该状态条目才会强制重新 seed）。
- 并发 provisioning 通过文件锁（`fcntl.flock`）串行化，不会重复副作用。
- 状态文件在创建时即为 `0600`（不先写宽权限再收窄），状态目录 `0700`。
  注意：对 `/tmp`、`/var/tmp`、`$HOME`、`/` 这类**共享系统目录**只创建、
  绝不收紧权限——把共享目录 chmod 成 0700 会把同机其他账户锁在外面。

---

## 备份与恢复

```text
hindsight-deploy backup                       # 备份（SHA-256 + manifest）
hindsight-deploy backup-list                  # 列出备份
hindsight-deploy backup-verify <dir>          # 校验完整性
hindsight-deploy backup-drill <dir>           # 恢复演练：一次性容器内恢复并查询
hindsight-deploy backup-restore <dir> --yes   # 恢复到目标实例（破坏性）
hindsight-deploy backup-retention --keep 5    # 保留策略（默认只报告）
```

也可以直接用脚本（systemd 补跑单元调用同一个）：

```bash
./toolkit/scripts/hindsight_backup_cron.sh --mode basic
./toolkit/scripts/hindsight_restore.sh --backup <dir> --restore-to-container drill
```

### 设计要点

- **权限**：备份目录 `0700`，备份文件 / SHA-256 / manifest `0600` —— 不依赖进程 umask。
- **不硬编码**：容器名与 `pg_dump` 路径都在运行时解析，容器版本或命名变化不会让备份静默失效。
- **优先上游接口**：`hindsight-admin backup` 与容器内部布局无关；`pg_dump` 仅作回退。
- **校验不过就拒绝恢复**。
- **恢复演练**：先迁移、再恢复、然后查询 `banks` 表确认数据可读，最后把
  `restore_verified` 回写到 manifest。

> SHA-256 只能证明文件没损坏，**证明不了能恢复**。`backup-drill` 才能。
>
> 上游 `restore` **不会建表**：目标实例必须先跑过迁移，否则报
> `relation "public".entity_maintenance_queue" does not exist`。

### 破坏性操作前

1. 暂停写入或安排维护窗口。
2. `hindsight-deploy backup` 并 `backup-verify`。
3. `hindsight-deploy backup-drill` 在隔离环境演练恢复。
4. 确认演练通过后再恢复客户端流量。

> ❌ 不要把 `docker compose down -v` 当作常规重启命令 —— 它会删除数据卷。

---

## 健康检查与可观测性

`hindsight-deploy health` 不只是"容器在跑吗"：

| 检查项 | 判定 |
| --- | --- |
| docker | daemon 可达、版本 |
| containers | 必需服务数 / 总数 healthy（`N/M required service(s) healthy`）|
| `service:<name>` | **逐 Compose 服务**检查：存在性、运行态、健康态、依赖态 |
| api | `/health` 返回 `status=healthy` |
| database | API 报告 `database=connected` |
| version | 运行版本与 feature flags |
| llm（可选） | 向配置的 provider 发一次**真实 completion** |

服务清单从 Compose 文件（`deploy/compose/{basic,production}/hindsight.yaml`）读取，
**不再靠模糊匹配容器名**——按名猜会把 API 容器和 `llama` 侧车混在一起。
带 `profiles:` 的服务（如 `llama`，profile `local-llm`）**默认不算必需**；
当该 profile 经 `COMPOSE_PROFILES` 启用、或容器已存在时才检查。
因此未启用 `local-llm` 时 llama 报 `optional (profile local-llm not enabled)`，
而不是被误判为缺失导致整体失败。

最后一项是重点：容器健康不代表推理链路可用——provider 挂掉时容器依然是 healthy。
`--check-llm` 会从部署的 `.env` 读取真实 provider 配置并实际调用。

其他可观测入口：

- `/metrics`：上游 Prometheus 端点，可直接接 Grafana（上游 `monitoring/grafana/`）。
  `hindsight-memory perf --bank <id>` 提供 recall 延迟与 token 消耗摘要，
  `hindsight-memory baseline` 输出本机硬件与调优基线（4 vCPU / 8 GiB）的对照。
- `/version`：运行版本与 feature flags。
- `hindsight-admin`：上游镜像内置管理 CLI（迁移、bank 修复、卡死任务恢复）：

  ```bash
  docker exec -i hindsight-app hindsight-admin worker-status <<< 'y'
  ```

  每个破坏性 `hindsight-admin` 命令都会提示 `[y/N]`，必须带 `-i` 并提供 stdin，
  否则直接 `Aborted.` 且什么都不做。

---

## 客户端接入

### 适配器

| 客户端 | 配置面 |
| --- | --- |
| Hermes | `~/.hermes/hindsight/config.json` + 每个 profile 一份 |
| Cursor | `~/.cursor/mcp.json` 的 `mcpServers` |
| Codex | `~/.codex/config.toml` 的 `[mcp_servers.*]` |
| 通用 MCP | 只做端点校验，不写文件 |

```bash
hindsight-deploy client-targets              # 查看各客户端配置面与状态
hindsight-deploy client-configure hermes --dry-run
hindsight-deploy client-configure hermes      # 写入前自动备份 .bak
```

### 全链路校验

```bash
hindsight-deploy validate --target hermes
```

```
── hermes ──
  ✓ config: client configuration points at Hindsight
  ✓ api_health: status=healthy
  ✓ mcp_handshake: session 816072073bd8…
  ✓ tool_discovery: 49 tools
  ✓ bank_access: 1 banks
  ✓ recall: 49 results from PMem
  ✓ retain: skipped (read-only mode — nothing was written)
```

> **配置改对 ≠ 客户端真的在用。** 配置文件写对了，客户端可能读的是另一个文件、
> 密钥被拒、或者根本没重启。所以校验跑的是完整链路，而不是"文件存在吗"。

**默认只读**——不写入任何数据，retain 阶段直接跳过。需要写入探测时加
`--write-probe`（会往目标 Bank 写一条带 `hindsight-deploy-probe` 标签的探针
记忆）；探测完成后用 `--cleanup-probes` 回收。

- `--write-probe` — 显式开启写入探测（默认关闭）
- `--cleanup-probes` — 回收之前写的探针。上游没有按 id 硬删除的接口，因此
  走 `state: invalidated` 软删除：记忆仍在 Bank 内可供审计与恢复，
  但不再参与召回与整合
- `--skip-write-test` — 兼容旧写法，保留为别名；它会关闭 `--write-probe`

### 老脚本

`toolkit/scripts/switch_hermes_to_external.py` 仍保留，用于把 Hermes 切到
`local_external` 模式。新场景建议用上面的适配器（有 dry-run、备份与全链路校验）。

> 客户端模式 `local_external` 与服务端是否用外部 PostgreSQL 是两件事——
> 后者由 `HINDSIGHT_API_DATABASE_URL` 决定。

---

## Web 管理界面

**本项目不开发自己的 Web UI，直接使用上游 Hindsight Control Plane。**

Control Plane 随镜像提供（Next.js 应用）：

| Profile | 入口 |
| --- | --- |
| Basic | `http://127.0.0.1:9999` |
| Production | `http://127.0.0.1:9998` |

- `/login` —— 登录
- `/dashboard` —— 控制台

覆盖范围：Bank 配置与别名、记忆/观察/实体浏览、文档与知识库、Pages / Mental Models、
Webhooks、Audit Logs、LLM Requests 追踪、Recall Analyzer、Reflect。

```bash
hindsight-deploy web        # 打印入口 URL 与说明
```

**访问控制**：在 `.env` 设置 `HINDSIGHT_CP_ACCESS_KEY`（`openssl rand -hex 24` 生成），
登录页需输入该密钥。端口只绑定 `127.0.0.1`，远程访问请走受控代理或 SSH 隧道。

---

## 升级与镜像完整性

```bash
hindsight-deploy upgrade --tag 1.4.0           # 只报告：备份 + tag 差异
hindsight-deploy upgrade --tag 1.4.0 --apply   # 写回 .env（自动备份 .env）
./deploy/scripts/deploy.sh --mode basic --upgrade --verify
```

### Digest 固定与验签顺序

`deploy.sh` **先解析 digest，再对那个不可变引用验签**：

```
docker pull repo:tag
→ 解析出 repo@sha256:...
→ cosign verify repo@sha256:...     # 签名覆盖的就是要部署的内容
→ 导出 HINDSIGHT_IMAGE=repo@sha256:...
→ compose up -d
```

先验 tag 再解析 digest 会留下一个窗口：tag 可能在两步之间被指向别的内容。
签名必须覆盖**实际部署的**东西。

手动验签：

```bash
DIGEST=$(docker image inspect ghcr.io/vectorize-io/hindsight:1.3.0 --format '{{index .RepoDigests 0}}')
cosign verify "$DIGEST" \
  --certificate-identity-regexp '^https://github\.com/vectorize-io/hindsight/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

### 升级实测要点（v1.2.0 → v1.3.0）

- **迁移随容器启动自动执行**（`HINDSIGHT_API_RUN_MIGRATIONS_ON_STARTUP` 默认 `true`）。
  v1.3.0 新增 6 个 Alembic 迁移，含 `banks.kind` 列与 `kb_documents` / `kb_passages` 表。
  升级前的备份是唯一回滚路径。
- 用 `docker exec hindsight-app /app/api/.venv/bin/python -c "..."` 直接查 `alembic_version`
  与各表行数；API 的 `/stats` 有缓存，不能当迁移进度看。
- 迁移后用 `hindsight-admin worker-status` 确认任务被新 worker 认领（`others: none`）。
- **知识库（KB）自 v1.3.0 起默认开启**（`HINDSIGHT_API_ENABLE_KB` 默认 `true`）。
- `.env` 中既有变量在新版本均未移除，新增变量都有默认值。

---

## 安全基线

- 凭据只存在本地 `.env`，不进 Git、不进日志、不进普通命令输出（`.env` 被 gitignore，权限 `600`）。
- 所有服务端口默认绑定 `127.0.0.1`；Production 的 PostgreSQL 不发布到宿主机。
- 远程（非回环）API 地址**强制 HTTPS**，除非显式 `allow_insecure`。
- 认证通过 `AuthAdapter` 扩展点接入（`BearerTokenAuth` / `ApiKeyAuth`）。
- 备份目录 `0700`、备份文件 `0600`。
- `bank-permissions write` 报告的是"写入路径可用"，**不是**授权证明 —— 不会伪造授权结论。
- 审计日志带哈希链，篡改可检测。

**不要**：把管理端口/API/数据库暴露到公网；提交真实 `.env`、API key、备份或生产数据；
在分享日志前先清理凭据、内部地址、主机路径与用户数据。

---

## 故障排查

```bash
docker compose --env-file .env -f hindsight.yaml config
docker compose --env-file .env -f hindsight.yaml ps
docker compose --env-file .env -f hindsight.yaml logs --tail=200 hindsight
curl --fail http://127.0.0.1:8888/health
hindsight-deploy health --check-llm
```

| 症状 | 排查方向 |
| --- | --- |
| `env file .env not found` | Compose 的 `env_file: [".env"]` 是字面路径，`.env.example` 不能替代，先 `cp .env.example .env` |
| API healthy 但 retain/reflect 失败 | `hindsight-deploy health --check-llm` 验证推理链路；容器健康不代表 provider 可用 |
| 任务卡在 processing | `hindsight-admin worker-status`；容器重建会留下旧 worker 身份的任务，用 `decommission-worker` 释放 |
| 恢复报 `relation ... does not exist` | 目标实例没跑迁移，先 `run-db-migration` |
| Compose 启动即失败 | 镜像 tag 缺失会 fail closed（这是设计），确认 `.env` 里有 `HINDSIGHT_IMAGE_TAG` |
| 启动报 `LocalEntryNotFoundError` | HF Hub 不可达且模型未在本地。设 `HF_ENDPOINT` 指向可达的 Hub（如 `https://hf-mirror.com`），并确保 `hf_cache` 卷已挂载 |
| 重建后模型被重新下载 | `hf_cache` 卷缺失，模型缓存在容器可写层，重建即丢；补上卷并重新拉取一次 |
| consolidation 一直 `processing` | 模型默认开扩展思考，推理 token 吃满超时预算。设 `HINDSIGHT_API_CONSOLIDATION_LLM_REASONING_EFFORT=none`，并用 `llm-requests` 确认 `thoughts_tokens=0` |
| recall 超过客户端超时 | 本地 reranker 在 CPU 上打分太慢。开 `RERANKER_LOCAL_BUCKET_BATCHING`、`MAX_CANDIDATES`，见「性能调优」 |

按实际 profile 调整端口（8888/9999 basic，8889/9998 production）。
API 路径、环境变量与数据库配置以所部署 Hindsight 版本的上游文档为准。

---

## 开机自启（systemd 用户服务）

在 Docker 已运行、对应 profile 的 `.env` 已配置后：

```bash
./deploy/scripts/systemd-install.sh --mode basic       # 或 --mode production
systemctl --user status hindsight.service
journalctl --user -u hindsight.service -f
./deploy/scripts/systemd-install.sh --uninstall
```

安装脚本会做两件事：

1. `hindsight.service` —— oneshot 单元，负责 Compose 的启停生命周期。
2. `hindsight-backup-catchup.service` —— 开机补跑备份。WSL 主机夜间关机时
   定时备份不会执行，这个单元在开机后补一次（调用 `toolkit/scripts/hindsight_backup_cron.sh`）。
   只有该脚本存在时才会安装，避免装一个 `ExecStart` 指向不存在文件的单元。

> systemd 用户服务只负责 Compose 生命周期，**不替代** Docker daemon 的系统级启动配置。
> 无登录会话时能否自动启动取决于发行版与 user lingering 配置。

## 仓库结构

```text
.
├── deploy/
│   ├── compose/
│   │   ├── basic/            # 内置 PostgreSQL
│   │   │   ├── hindsight.yaml
│   │   │   └── .env.example
│   │   └── production/       # 独立 PostgreSQL + pgvector
│   │       ├── hindsight.yaml
│   │       ├── .env.example
│   │       └── init/001-enable-vector.sql
│   └── scripts/
│       ├── deploy.sh                 # 10 阶段部署流水线
│       ├── system-check.sh           # 前置条件检查
│       └── systemd-install.sh        # systemd 用户服务 + 备份补跑单元
├── toolkit/
│   ├── scripts/
│   │   ├── hindsight_backup_cron.sh  # 备份（systemd 补跑单元调用）
│   │   ├── hindsight_restore.sh      # 校验 / 恢复 / 恢复演练
│   │   └── switch_hermes_to_external.py
│   └── src/hindsight_deploy/hindsight_deploy/
│       ├── cli.py                    # hindsight-deploy
│       ├── memory_cli.py             # hindsight-memory
│       ├── app.py                    # 配置与路径解析
│       ├── infrastructure/command.py # docker / systemd / ssh 封装
│       ├── memory/                   # api_client / lifecycle / governance
│       ├── ops/                      # backup / restore / health / metrics / audit / evidence
│       └── clients/                  # Hermes / Cursor / Codex / MCP 适配器
├── memory-bank/
│   ├── manifest.schema.json
│   ├── default/{manifest.json,seed.md}
│   └── README.md
├── tests/
├── .github/
│   ├── workflows/ci.yml
│   └── rulesets/main.json            # main 分支保护
├── CHANGELOG.md
├── LICENSE
└── pyproject.toml
```

---

## 开发与测试

```bash
python -m pip install -e ".[dev]"
pytest -q
```

CI（`.github/workflows/ci.yml`）覆盖：compileall、pytest、CLI help、shell 语法检查、
两种 profile 的 Compose 配置校验、digest 与资源限制渲染校验。

> 测试时务必确认跑的是哪个克隆的代码 —— 包是双层嵌套的
> （`toolkit/src/hindsight_deploy/hindsight_deploy/`），`PYTHONPATH` 指错目录会
> 跑到另一个克隆的 editable install 上：
>
> ```bash
> PYTHONPATH=$PWD/toolkit/src/hindsight_deploy \
>   python -c 'import hindsight_deploy; print(hindsight_deploy.__file__)'
> ```

`main` 分支保护规则见 `.github/rulesets/main.json`（要求 PR + 至少一次 review +
CI 通过）。

---

## 许可证

[MIT](LICENSE)。

欢迎提交 Issue 或 Pull Request。请勿在 Issue、日志或提交中包含 Secret、
个人身份信息或生产数据。变更记录见 [CHANGELOG.md](CHANGELOG.md)。

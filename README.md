# Hindsight External Deployment & Operations Toolkit

用于部署和运维 Hindsight External 的示例仓库，包含 Docker Compose 配置、部署辅助脚本、Python 运维工具及通用 Memory Bank 模板。

> 本仓库由社区维护，不代表 Hindsight 上游项目，也不隐含对特定客户端、模型或运行环境的官方支持。

## 设计原则

- **数据安全**：凭据保存在本地 `.env` 文件，不进入 Git、日志或普通命令输出。
- **最小暴露**：服务端口默认绑定本机回环地址。
- **可恢复**：执行迁移、升级或破坏性操作前先备份并验证恢复路径。
- **可验证**：部署后检查 Compose 配置、容器状态和 API 健康状态。
- **可移植**：脚本以仓库位置为基准，不依赖固定用户名或主机目录。
- **客户端无关**：客户端接入配置按对应客户端及 Hindsight 版本文档操作。

## 目录

```text
.
├── deploy/
│   ├── compose/
│   │   ├── basic/
│   │   └── production/
│   ├── scripts/
│   └── systemd/
├── toolkit/
│   ├── scripts/
│   └── src/
├── memory-bank/
├── .env.example
└── pyproject.toml
```

## 部署模式

### Basic：内置 PostgreSQL

Compose 文件：`deploy/compose/basic/hindsight.yaml`

使用 Hindsight 内置 PostgreSQL（pg0）。示例默认配置远程 Groq 兼容 LLM provider，因此不是完全离线部署。llama.cpp sidecar 位于 `local-llm` Compose profile，不会自动启动，也不会自动成为 Hindsight 的 LLM provider。首次启动可能下载容器镜像、模型及嵌入模型。

如需启动本地推理 sidecar：

```bash
docker compose --profile local-llm --env-file .env -f hindsight.yaml up -d
```

若要让 Hindsight 使用该 sidecar，还需将 LLM provider 配置为 OpenAI 兼容 provider，并将 Base URL 指向 `http://llama:8080/v1`。

#### 多模型 failover 链（可选）

Hindsight 原生支持多成员 LLM 链（见上游 `models` 文档的 Multi-LLM Strategies）：无前缀的 `HINDSIGHT_API_LLM_*` 是成员 0（primary），后备成员从 1 开始编号且不可跳号；`HINDSIGHT_API_LLM_STRATEGY={"mode": "failover"}` 按序尝试，成员失败（含自身重试用尽）后切换下一个，并带指数冷却。官方建议：全局 `HINDSIGHT_API_LLM_MAX_RETRIES=0` 立即切换，把重试预算交给最后一个成员。`.env.example` 中附了 SenseNova 主链 + Nous Portal `Solar Mini 4`（`upstage/solar-mini4:free`，OpenAI 兼容端点 `https://inference-api.nousresearch.com/v1`，key 需在 Portal 的 API Keys 页生成）兜底的完整示例。两处注意事项：启动时会对每个已配置成员发一条测试调用，成员不可用只输出告警、不阻止启动（`HINDSIGHT_API_SKIP_LLM_VERIFICATION=true` 可跳过）；若启用 `HINDSIGHT_API_RETAIN_BATCH_ENABLED=true`，整个批次只会落在第一个支持 batch API 的成员上，不会 fail over。

### Production：独立 PostgreSQL

Compose 文件：`deploy/compose/production/hindsight.yaml`

使用独立 PostgreSQL/pgvector 服务，数据库端口不发布到宿主机；API、Control Plane 和推理端口默认仅绑定 `127.0.0.1`。首次初始化数据库时会执行 `CREATE EXTENSION vector`；已有数据卷不会重新执行初始化脚本，升级或接入已有数据库前需确认已启用 pgvector。数据库密码建议使用 `openssl rand -hex 32` 生成，避免 URL 中保留字符导致连接字符串解析错误。上线前应固定经过验证的镜像 tag/digest，并配置备份、监控、资源限制和访问控制。

llama.cpp sidecar 与 Basic 模式一样位于 `local-llm` Compose profile（`--profile local-llm` 启动），不是 `hindsight` 服务的启动硬依赖。**默认 LLM provider 指向远程 OpenAI 兼容端点**（`.env` 的 `HINDSIGHT_API_LLM_BASE_URL`，默认 `https://api.openai.com/v1`），不会误指向未启动的 sidecar；如需本地推理，必须同时 `--profile local-llm` 并在 `.env` 覆盖 `HINDSIGHT_API_LLM_BASE_URL=http://llama:8080/v1` 与 `HINDSIGHT_API_LLM_MODEL`（远程/本地互斥，见 `.env.example`）。`HINDSIGHT_API_WORKER_ID` 默认为 `hindsight-prod`，保证容器重建后 worker 身份稳定（上游官方部署建议）。

## 环境要求

- Linux、WSL2 或 Docker Desktop 支持的环境
- Docker Engine / Docker Desktop
- Docker Compose V2
- Python 3.12+（仅使用 Python 工具包时需要）

```bash
docker version
docker compose version
python3 --version
./deploy/scripts/system-check.sh
```

## 启动

### Basic

```bash
cd deploy/compose/basic
cp .env.example .env
chmod 600 .env
# 编辑 .env，填入有效的远程 LLM provider API key
docker compose --env-file .env -f hindsight.yaml config
docker compose --env-file .env -f hindsight.yaml up -d
docker compose --env-file .env -f hindsight.yaml ps
```

### Production

```bash
cd deploy/compose/production
cp .env.example .env
chmod 600 .env
# 将 HINDSIGHT_DB_PASSWORD 替换为长且随机的唯一密码
docker compose --env-file .env -f hindsight.yaml config
docker compose --env-file .env -f hindsight.yaml up -d
docker compose --env-file .env -f hindsight.yaml ps
```

也可以从任意工作目录运行脚本：

```bash
./deploy/scripts/deploy.sh --mode basic
./deploy/scripts/deploy.sh --mode production
# 部署前先用 Cosign 校验上游官方签名（失败则中止，需已安装 cosign）
./deploy/scripts/deploy.sh --mode basic --verify
```

脚本不会生成或打印数据库密码，也不会通过 SSH 复制 Secret；必须先准备对应 profile 的 `.env` 文件。

## 可选 systemd 用户服务

在 Docker 已运行、对应 profile 的 `.env` 已配置后：

```bash
./deploy/scripts/systemd-install.sh --mode basic
# 或 --mode production
systemctl --user status hindsight.service
journalctl --user -u hindsight.service -f
./deploy/scripts/systemd-install.sh --uninstall
```

systemd 用户服务仅负责执行 Compose 生命周期，不会替代 Docker daemon 的系统级启动配置。无登录会话时是否自动启动取决于发行版和 user lingering 配置。

## Python 工具包

仓库根目录的 `pyproject.toml` 定义 Python 包。安装方式：

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
hindsight-deploy --help
```

包版本以 `pyproject.toml` 为唯一来源（`hindsight-deploy.__version__` 与
`cli.__version__` 均从它解析）。

### 命令一览

| 命令 | 作用 |
| --- | --- |
| `check` / `status` | 环境与 Compose 项目状态 |
| `health [--check-llm] [--evidence]` | 全服务健康：docker、容器（识别 unhealthy）、API、数据库、版本；可选真实 LLM 推理探测 |
| `backup` | 创建备份（上游 `hindsight-admin backup` 优先，`pg_dump` 回退）+ SHA-256 + manifest |
| `backup-list` / `backup-inspect` / `backup-verify` | 查看与校验备份 |
| `backup-restore` | 恢复到目标实例（破坏性，先迁移再恢复，校验不过则拒绝） |
| `backup-drill` | **恢复演练**：在一次性容器中恢复并查询，证明备份真的可恢复 |
| `backup-retention` / `backup-export` | 保留策略与导出 |
| `upgrade --tag <tag> [--apply]` | 升级准备：备份门禁 + tag 差异 + 写回 `.env`（默认只报告） |
| `validate --target <client>` | 客户端接入全链路：配置 → API → MCP 握手 → 工具发现 → Bank 访问 → Recall → Retain |
| `client-targets` / `client-configure` | 查看/设置各客户端配置面（Hermes / Cursor / Codex / MCP） |
| `provision` / `manifest` | Memory Bank 声明式管理（JSON Schema 校验 + 异步 Seed 状态 + Drift） |
| `banks-list` / `banks-init` / `banks-validate` / `banks-permissions` | Bank 管理 |
| `mcp-capabilities` | MCP 能力广告 |
| `governance` | Memory 治理策略报告（本地强制 vs 仅声明字段） |
| `metrics` | 服务端 Prometheus 指标摘要 |
| `audit [--verify]` | 本地审计日志（含哈希链校验） |
| `web` | 上游 Control Plane（Web 管理界面）入口 |

另有 `hindsight-memory` 命令组：`validate` / `provision` / `drift` /
`seed-status` / `report`，用于 Memory Bank 生命周期管理。

运行时路径默认相对于当前用户主目录下的 `hindsight-deploy` 目录；若仓库放置在其他位置，请通过工具配置或后续版本支持的路径选项指定。部署脚本不应被视为已完成生产环境验证。

## Web 管理界面

**本项目不开发自己的 Web UI，直接使用上游 Hindsight Control Plane。**

Control Plane 随镜像提供（Next.js 应用），监听 Control Plane 端口：

- Basic：`http://127.0.0.1:9999`
- Production：`http://127.0.0.1:9998`

登录页 `/login`，控制台 `/dashboard`。覆盖 Bank 配置与别名、记忆/观察/实体
浏览、文档与知识库、Pages/Mental Models、Webhooks、Audit Logs、LLM Requests
追踪、Recall Analyzer 与 Reflect。

访问控制：在 `.env` 中设置 `HINDSIGHT_CP_ACCESS_KEY`（`openssl rand -hex 24`
生成），登录页需输入该密钥。端口仅绑定 `127.0.0.1`，远程访问请走受控代理
或 SSH 隧道。

```bash
hindsight-deploy web        # 打印入口 URL 与说明
```

## Hermes 客户端辅助脚本

`toolkit/scripts/switch_hermes_to_external.py` 是可选的 Hermes 配置辅助脚本。执行前先备份目标配置，并通过环境变量指定目标目录和 API 地址：

```bash
export HERMES_HOME="$HOME/.hermes"
export HINDSIGHT_API_URL="http://127.0.0.1:8888"
python3 toolkit/scripts/switch_hermes_to_external.py
```

脚本会修改发现的 Hindsight 配置文件，将 Hermes 客户端切换为 `local_external`。该客户端模式与服务端数据库后端是两个独立概念；服务端是否使用外部 PostgreSQL 由 `HINDSIGHT_API_DATABASE_URL` 决定。请先检查目标文件清单并确保已有备份；不要在不理解配置变化时直接运行。

推荐改用工具包内的客户端适配器（带 dry-run、备份与完整接入校验）：

```bash
hindsight-deploy client-targets              # 查看各客户端配置面与状态
hindsight-deploy client-configure hermes --dry-run
hindsight-deploy validate --target hermes    # 全链路校验（含 MCP 握手与 recall）
```

## 可观测与上游运维

- `/health`：API 健康与数据库连接池状态（见上文故障排查）。
- `/metrics`：Prometheus 指标（LLM 调用、token、延迟），可接入官方 dashboards（上游 `monitoring/grafana/`）或自建 Grafana。
- `hindsight-admin`：上游镜像内置的管理 CLI，用于迁移、bank 修复和卡死任务恢复。进入容器执行，例如：
  `docker exec -it hindsight-app hindsight-admin --help`。
- 设 `HINDSIGHT_API_WORKER_ENABLED=false` 并独立运行 `hindsight-worker` 是官方支持的水平扩缩方式；单机部署无需操作。

## 镜像完整性验证

上游镜像均以 Cosign 签名。拉取固定 digest 后可验证（需安装 [cosign](https://github.com/sigstore/cosign)）：

```bash
DIGEST=$(docker image inspect ghcr.io/vectorize-io/hindsight:latest --format '{{index .RepoDigests 0}}')
cosign verify "$DIGEST" \
  --certificate-identity-regexp '^https://github\.com/vectorize-io/hindsight/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

本机验证记录（cosign v3.1.4，`~/.local/bin/cosign`）：v1.3.0 运行镜像 digest
`sha256:469ca4b4…69c9ff5` 已验证通过——签名由
`vectorize-io/hindsight/.github/workflows/release.yml@refs/tags/v1.3.0` 的
GitHub Actions 工作流入证，claims 校验、Rekor 透明日志存在性与 Fulcio CA 链三项均通过。

## 网络与安全

- 不要将管理端口、API 或 PostgreSQL 直接暴露到公网。
- 远程访问应通过受控反向代理、VPN 或 SSH 隧道，并配置 TLS、身份认证和防火墙规则。
- 不要提交真实 `.env`、API key、数据库密码、访问令牌、备份或生产数据。
- 生产部署应固定经过验证的镜像版本或 digest，避免未经审查地跟随 `latest`。
- 分享日志前先清理凭据、内部地址、主机路径及用户数据。

## 备份与恢复

工具包提供完整的备份—恢复闭环：

```bash
hindsight-deploy backup                       # 备份（含 SHA-256 + manifest）
hindsight-deploy backup-list                  # 列出备份
hindsight-deploy backup-verify <dir>          # 校验完整性
hindsight-deploy backup-drill <dir>           # 恢复演练：一次性容器内恢复并查询
hindsight-deploy backup-restore <dir> --yes   # 恢复到目标实例（破坏性）
hindsight-deploy backup-retention --keep 5    # 保留策略（默认只报告）
```

也可直接用脚本（systemd 补跑单元调用同一脚本）：

```bash
./toolkit/scripts/hindsight_backup_cron.sh --mode basic
./toolkit/scripts/hindsight_restore.sh --backup <dir> --restore-to-container drill
```

要点：

- 备份目录 `0700`，备份文件、SHA-256 与 manifest `0600`（不依赖 umask）。
- 优先使用上游 `hindsight-admin backup`（与容器内部布局无关），`pg_dump` 仅作
  回退；容器名与 `pg_dump` 路径均在运行时解析，不再硬编码。
- **恢复演练**在一次性容器中进行：先跑迁移、再恢复、然后查询 `banks` 表确认
  数据可读，最后把 `restore_verified` 回写到 manifest。SHA-256 只能证明文件
  未损坏，演练才能证明备份真的可恢复。
- 校验不通过的备份一律拒绝恢复。
- 上游 `restore` 不会建表：目标实例必须先完成迁移，否则报
  `relation ... does not exist`。

破坏性操作前的检查清单：

1. 暂停写入或安排维护窗口。
2. 创建备份并校验。
3. 在隔离环境演练恢复（`backup-drill`）。
4. 确认恢复成功后再恢复客户端流量。

不要把 `docker compose down -v` 当作常规重启命令；它会删除 Compose 管理的数据卷。

## 升级版本

推荐用工具包执行升级（自带备份门禁）：

```bash
hindsight-deploy upgrade --tag 1.4.0           # 只报告：备份 + tag 差异
hindsight-deploy upgrade --tag 1.4.0 --apply   # 写回 .env（自动备份 .env）
./deploy/scripts/deploy.sh --mode basic --upgrade --verify
```

`deploy.sh` 的完整流水线（任一阶段失败即中止）：

```
Preflight → 配置校验 → Cosign 签名验证 → Digest 解析 → 备份门禁
→ Compose 部署 → 数据库迁移检查 → API 健康检查 → LLM 推理检查 → 部署证据
```

Digest 固定：部署前解析 tag 对应的 `sha256` digest 并导出 `HINDSIGHT_IMAGE`，
实际部署的是不可变引用，tag 变化不会影响已部署内容。

手工方式：

```bash
cd deploy/compose/basic
# 改 .env 里的 HINDSIGHT_IMAGE_TAG=<新版本>
docker compose --env-file .env -f hindsight.yaml config   # 静态校验
docker compose --env-file .env -f hindsight.yaml up -d    # 重建，数据卷保留
```

几个实测要点（v1.2.0 → v1.3.0）：

- **数据库迁移随容器启动自动执行**（`HINDSIGHT_API_RUN_MIGRATIONS_ON_STARTUP` 默认 `true`）。v1.3.0 新增 6 个 Alembic 迁移，含 `banks.kind` 列与 `kb_documents`/`kb_passages` 表；升级前的那份备份是唯一回滚路径。
- 用 `docker exec hindsight-app /app/api/.venv/bin/python -c "..."` 直接查 `alembic_version` 与各表行数，比对升级前后基线（API 的 `/stats` 有缓存，不能当进度看）。
- 迁移完成后用 `hindsight-admin worker-status` 确认任务已被新 worker 认领（`others: none`）；`stop_grace_period: 75s` 让旧容器在重建前把任务交还，避免任务悬挂。
- **知识库（KB）自 v1.3.0 起默认开启**（`HINDSIGHT_API_ENABLE_KB` 默认 `true`），无需额外配置；如需关闭显式设为 `false`。
- `.env` 中现有变量在新版本均未移除；新增的约 60 个 `HINDSIGHT_API_KB_*` 变量都有默认值，只在需要调优时设置。

## 故障排查

```bash
docker compose --env-file .env -f hindsight.yaml config
docker compose --env-file .env -f hindsight.yaml ps
docker compose --env-file .env -f hindsight.yaml logs --tail=200 hindsight
curl --fail http://127.0.0.1:8888/health
```

按实际 profile 的端口映射调整健康检查地址。实际 API 路径、环境变量及数据库配置应以所部署 Hindsight 版本的上游文档为准。

## 许可证与贡献

本仓库采用 [MIT 许可证](LICENSE)。

欢迎通过 Issue 或 Pull Request 提交可复现的问题、修复和文档改进。请勿在 Issue、日志或提交中包含 Secret、个人身份信息或生产数据。

变更记录见 [CHANGELOG.md](CHANGELOG.md)。

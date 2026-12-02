# Experiment Guardian

Experiment Guardian 管理实验从计划到归档的证据链：团队发布版本化策略，系统检查配置、生成 Run Manifest、记录实际执行、验证上传材料，最后由人审核并确认正式实验。它帮助团队发现实验条件偏移，并保留结果的来源和决策依据。

云端能独立验证正式策略、上传对象的哈希与固定版本；Git 状态、环境和进程行为由本地 Observer 声明。

## 工作流程

```text
Context / Intent / Constraints（Owner 发布）
  -> Plan Check（PASS / NEEDS_APPROVAL / BLOCKED）
  -> Owner 审批需要批准的变更
  -> 不可变 Run Manifest
  -> ExecutionRun / Attempt（启动、运行中检查、结束）
  -> 固定版本 Artifact -> Submission 草稿
  -> 确定性分析、模型摘要、审核回执
  -> 人工确认 -> Experiment / Metric / Memory
```

正式策略以结构化数据为准。Web 和 MCP 同时提供与版本绑定的人类可读说明；说明不参与强制约束判断。`LOCKED` 变化阻断计划，`APPROVAL_REQUIRED` 变化等待 Owner 决定。内部 Agent 提供带引用的查询、分析、草稿和操作提案，正式变更仍由业务服务校验权限、版本与风险。

| 模式 | Web 登录 | 对象存储 | 队列 | 模型 |
| --- | --- | --- | --- | --- |
| 本地 | `local_owner` | MinIO | CockroachDB Outbox | 阿里云百炼 |
| 云端 | Cognito OIDC | Amazon S3 | Amazon SQS | Bedrock |

本地模式适合单机开发和验收。云端部署定义位于 [`infra/terraform/`](infra/terraform/)，操作步骤见 [`docs/R14_DEPLOYMENT.md`](docs/R14_DEPLOYMENT.md)。

## 本地启动

需要 Docker Engine、Docker Compose v2 和可用的百炼 API Key。复制配置后填写 `BAILIAN_API_KEY`、`BAILIAN_SUMMARY_MODEL`、`BAILIAN_EMBEDDING_MODEL`；embedding 模型必须输出 1024 维。

```bash
cp .env.local.example .env.local
docker compose --env-file .env.local up -d --build
docker compose --env-file .env.local ps -a
```

Compose 依次初始化数据库、运行 Alembic 迁移、创建开启 Versioning 的 MinIO Bucket，并幂等创建 Owner、Team、Project 和初始策略。检查一次性任务和 API：

```bash
docker compose --env-file .env.local logs migration minio-init local-init
curl -fsS http://127.0.0.1:8000/api/v1/health
```

默认 Web 地址是 <http://127.0.0.1:5173>，API 地址是 <http://127.0.0.1:8000>。示例配置中的 `WEB_PORT` 和 `API_PORT` 可以修改端口。浏览器从登录入口进入；后端按 `LOCAL_OWNER_EMAIL` 查找数据库用户，验证其 Owner Membership 后创建正常的 Web Session。

`local_owner` 会把所有能够访问本地登录入口的人认证为该 Owner。API、Web、CockroachDB 和 MinIO 应保持回环地址绑定，避免通过反向代理或端口转发向其他机器开放。本地模式只允许 `development` 或 `test` 环境。详见 [`docs/LOCAL_DEPLOYMENT.md`](docs/LOCAL_DEPLOYMENT.md)。

内部治理 Agent 默认关闭。需要在 Web 使用自然语言查询、分析和草稿功能时，在 `.env.local` 设置：

```text
AGENT_ENABLED=true
AGENT_PROVIDER=bailian
BAILIAN_AGENT_MODEL=<支持 Function Calling 的模型>
```

随后启动专用 Worker：

```bash
docker compose --env-file .env.local --profile agent up -d --build
```

Agent 的对话、工具调用和引用会持久化；策略发布、审批及正式实验确认需要用户在 Web 明确确认。

## 本地 Observer

`experiment-guardian-run` 包装用户指定的进程。它在启动前采集配置、Git、命令、显式数据文件、输入 checkpoint 指纹和环境声明，提交服务端确定性核对；运行中发送心跳和低频快照。网络中断时，待发送请求保存在权限受限的本地 state。

先为目标项目签发 API Token。以下命令需要本机安装项目 CLI，且 `$PROJECT_ID` 是项目 UUID：

```bash
experiment-guardian-admin issue-api-token \
  --owner-email owner@example.com \
  --member-email owner@example.com \
  --project-id "$PROJECT_ID" \
  --token-name local-observer
```

将返回的 `access_token` 设置为 `EXPERIMENT_GUARDIAN_API_TOKEN`，不要写进仓库或命令参数。已有 Manifest 时，进入实验工作区运行：

```bash
export EXPERIMENT_GUARDIAN_API_URL=http://127.0.0.1:8000
experiment-guardian-run start \
  --project-id "$PROJECT_ID" --manifest-id "$MANIFEST_ID" \
  --workspace . --config config.yaml \
  --output-directory outputs/run-1 \
  --dataset NTU60 --protocol 40/20 \
  --capture-result outputs/run-1/result.json \
  --capture-log outputs/run-1/train.txt \
  --capture-metrics outputs/run-1/metrics.jsonl \
  --prepare-submission \
  -- python train.py --config config.yaml
```

`--capture-result` 读取 JSON，`--capture-log` 读取 TXT 并按 8 MiB 分块，`--capture-metrics` 读取 JSONL 或 CSV。采集路径必须位于 `--workspace` 或显式 `--allow-path` 中。Observer 将文件复制到私有 spool，上传后由服务端核对大小、Content-Type、SHA-256 和真实 VersionId。输入 checkpoint 当前记录路径与哈希，不上传文件。

`--prepare-submission` 在 Attempt 结束且 CONFIG、RESULT 均完成固定版本验证后创建 Submission 草稿。随后需调用 `submission_finalize` 启动分析，并在 Web 审核。旧式事后提交显示为 `POST_HOC`；绑定 Attempt 的草稿显示为 `LIVE_OBSERVED`。两者都保留材料来源和证据类型。

如果启动前核对要求解释，使用 CLI 返回的 state 路径继续同一 Attempt；网络恢复后用同一路径同步：

```bash
experiment-guardian-run continue --state "$STATE_FILE" \
  --deviation-explanation "说明与 Manifest 的差异"
experiment-guardian-run sync --state "$STATE_FILE"
```

执行身份、漂移检查、Artifact 交接及下一阶段验收设计见 [`docs/EXPERIMENT_EXECUTION_PLAN.md`](docs/EXPERIMENT_EXECUTION_PLAN.md)。

## MCP 与 Web

MCP 提供正式 Context、计划检查、Manifest、Submission、实验查询及低频执行工具。`mcp_identity_get` 可检查凭据绑定的项目和 scope，不返回 Token。stdio MCP 使用项目绑定 Token；切换项目后需重新连接 MCP 进程。远程 MCP 使用 Cognito OAuth 和预注册客户端，配置见 [`docs/R14_SECURITY.md`](docs/R14_SECURITY.md)。

Web 包含项目设置、计划审批、实验审核、实验查询、实际执行和治理 Agent 页面。执行页展示 Attempt、偏差、事件链、固定版本材料和草稿交接；审核页区分实时观察与事后材料。正式实验查询先按项目、协议和状态过滤，语义结果标为候选证据。

外部 Coding Agent 的任务与自然语言计划审核见 [`docs/EXTERNAL_CODING_AGENT_PLAN.md`](docs/EXTERNAL_CODING_AGENT_PLAN.md)。内部 Agent 的权限、工具和持久化设计见 [`docs/INTERNAL_GOVERNANCE_AGENT_PLAN.md`](docs/INTERNAL_GOVERNANCE_AGENT_PLAN.md)。

## 源码开发与验证

后端需要 Python 3.12。在已配置数据库的开发环境中安装依赖、迁移并启动 API：

```bash
pip install -e .
cp .env.example .env
alembic upgrade head
experiment-guardian-api
```

数据库和运行时配置见 [`.env.example`](.env.example)。前端位于 [`web/`](web/)：

```bash
cd web
npm ci
npm run dev
```

运行主要检查：

```bash
pytest
ruff check src tests migrations
mypy src/experiment_guardian
cd web && npm run lint && npm run test && npm run build
```

默认测试不调用真实云服务。MinIO、CockroachDB 和百炼集成测试由对应的 `RUN_*_INTEGRATION` 开关显式启用；完整本地发布验收见 [`docs/R17D_RELEASE.md`](docs/R17D_RELEASE.md)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 当前模块和数据流的文本图 |
| [`docs/ITERATION_STATUS.md`](docs/ITERATION_STATUS.md) | 已交付功能和下一轮目标 |
| [`docs/DEVELOPMENT_LOG.md`](docs/DEVELOPMENT_LOG.md) | 每轮修改、修复和验证记录 |
| [`docs/LOCAL_DEPLOYMENT.md`](docs/LOCAL_DEPLOYMENT.md) | Compose 初始化、权限边界与故障排查 |
| [`docs/POLICY_DUAL_REPRESENTATION.md`](docs/POLICY_DUAL_REPRESENTATION.md) | 正式策略的 JSON 与人类可读双表示 |
| [`docs/AGENT_ARCHITECTURE_REVIEW.md`](docs/AGENT_ARCHITECTURE_REVIEW.md) | 内部 Agent 能力域及评测依据 |

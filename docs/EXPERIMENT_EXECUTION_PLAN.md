# R19 实验实际执行闭环计划

更新时间：2026-08-05  
状态：R19a-R19c 已实现；R19d 待实施  
计划范围：R19a-R19d

本文只描述 Experiment Guardian 在 Run Manifest 创建后、Submission 创建前的实际执行阶段。
现有 Plan、Approval、Manifest、Submission、Experiment、Agent 和人工确认语义保持不变。

## 1. 当前实现与缺口

### 1.1 已有可复用能力

当前系统并非完全缺少执行校验：

* `PlanCheck` 保存配置原文与解析结果、Context/Intent/Constraint 快照、Git commit、命令和
  `LocalAttestation`；
* schema v2 `RunManifest` 冻结批准计划、关键不变量、配置及文档哈希、Git branch/commit/diff、
  dataset、protocol、seed、checkpoint、命令、环境和证据快照；
* `Submission.final_run_evidence` 可在结果提交时再次声明 Git、命令、配置哈希、checkpoint、
  baseline、环境和不变量；
* Submission 分析会把上传 CONFIG 与 Manifest 做哈希及结构化比较，并重新运行批准计划不变量
  检查；关键偏离形成 `CRITICAL + blocking`，不能确认成正式 Experiment；
* Artifact 已有预签名上传、SHA-256、真实 VersionId、防静默覆盖、来源分类和审计；
* CockroachDB 已有幂等、事务重试、Outbox、lease/generation 和可恢复 Worker；
* Web、MCP 和内部 Agent 已遵守项目权限、证据边界和人工确认。

### 1.2 实际缺口

现有能力只形成“运行前快照”和“运行后提交”两个离散检查点，中间过程不可见：

1. 没有独立的实际执行 Run 和 Attempt，不能区分同一 Manifest 的首次启动、失败重试、断线重连、
   checkpoint 恢复和主动终止。
2. `Submission` 只接受 `COMPLETED / FAILED` 最终状态，不适合承载运行中状态。
3. `started_at / completed_at` 来自运行后的 `result.json`，属于事后材料，不是持续记录。
4. 没有心跳、执行事件、稀疏指标或运行中 Artifact；日志和配置只能在 Submission 创建后上传。
5. 没有把实际代码、配置、数据、环境、硬件和命令分别生成稳定指纹，也没有执行期漂移结论。
6. Artifact 当前必须属于 Submission，类型和大小限制也不适合 checkpoint。
7. Intent 的 `acceptance_criteria` 是自然语言列表，当前没有确定性验收策略或基线比较结果。
8. MCP、REST 和 Web 均没有执行阶段入口；内部 Agent 只能诊断 Plan/Submission/Experiment。

结论：缺口真实存在，不能通过给 Submission 增加几个状态或复用 Agent Run 解决。Submission 的
职责是“提交后的审核草稿”，Agent Run 的职责是“模型调用恢复”；两者都不应被混用为训练执行。

## 2. 设计边界

### 2.1 产品边界

Experiment Guardian 只观察并治理用户启动的进程：

* 不提供训练队列、GPU 调度、远程 Shell、代码修改或自动扩缩容；
* 不由服务端决定启动、暂停或杀死训练进程；
* 本地 observer/runner 只是用户显式调用的薄包装器，也支持只观察已有进程的 attach 模式；
* 运行期发现关键偏离时，服务端将执行标记为不符合 Manifest 并阻止其进入正式确认链，不能声称
  已在远端物理停止进程；
* 内部 Agent 只读取、解释和建议，不获得 Shell、SQL、自动批准或正式写入权限。

### 2.2 事实与证据边界

* Manifest 是批准的预期事实；Execution 是实际运行证据；Submission 是运行结束后的审核草稿；
  Experiment 仍是人工确认后的唯一正式结果。
* observer 自动采集的本机事实仍标记 `LOCAL_ATTESTED`，并保存 `source`、`collected_at`、
  `collection_tool` 和工具版本。自动采集不等于云端独立验证。
* 服务端验证事件顺序、上传对象 SHA-256、VersionId、Manifest/版本关系等信息时，才标记
  `CLOUD_VERIFIED`。
* 事件哈希链只能证明服务端保存后未被静默改写，不能证明本地 Agent 所声明的内容天然真实。

## 3. 领域模型

### 3.1 关系

```text
PlanCheck -> RunManifest (immutable expected execution)
                    |
                    +--< ExecutionRun (one logical governed execution)
                            |
                            +--< ExecutionAttempt (process launch/retry)
                            |       +--< ExecutionEvent (append-only)
                            |       +--< Artifact (during/final capture)
                            |
                            +--0..1 ExperimentSubmission
                                      |
                                      +--0..1 Experiment (existing confirmation)
```

一个 `ExecutionRun` 始终绑定一个 Manifest。配置、seed 或关键命令改变时必须重新 Plan Check 并创建
新 Manifest，不能把它伪装成同一 Run 的重试。`ExecutionAttempt` 只表示相同批准条件下的进程
重启、断线恢复或 checkpoint 续跑。

### 3.2 建议实体

`execution_runs`：

* `id / project_id / run_manifest_id / created_by / idempotency_key`；
* `status`：`READY / RUNNING / RETRY_PENDING / SUCCEEDED / FAILED / TERMINATED`；
* `expected_snapshot_hash`、六类预期指纹和当前 `generation`；
* `submission_id` 可空，最终只允许绑定一个现有 Submission；
* 创建、开始、结束时间和最后事件时间。

`execution_attempts`：

* `execution_run_id / attempt_number / generation` 唯一；
* `status`：`CREATED / RUNNING / SUCCEEDED / FAILED / TERMINATED / LOST`；
* 启动和最终观察快照及其哈希；
* `resume_from_attempt_id / resume_checkpoint_sha256`；
* `pid` 只作本地声明，另存 host/session 标识，不能用于服务端控制进程；
* `started_at / ended_at / exit_code / failure_reason / last_heartbeat_at`；
* 确定性 `conformance_status` 和 drift 摘要。

`execution_events`：

* `(attempt_id, sequence)` 唯一，追加写入；
* `event_type`、客户端观察时间、服务端接收时间、结构化有界 payload；
* evidence type/source/tool/version；
* `previous_event_hash / event_hash` 和请求幂等键；
* 首版事件限制为 `ATTEMPT_STARTED / HEARTBEAT / METRIC_SNAPSHOT /
  ARTIFACT_CAPTURED / CHECKPOINT_RECORDED / PROCESS_EXITED / TERMINATED`。

`execution_credentials`：

* 只保存 token hash、run/attempt scope、到期时间、撤销时间、签发人和来源 Token/Session；
* 只允许追加事件和上传所属 Run 的 Artifact；不能调用策略、审批、Manifest 或正式确认接口；
* 新 Attempt 增加 generation，并使旧 generation 不能回写。

### 3.3 执行指纹

分别计算并保留组成部分，不能只保存一个难以解释的总哈希：

* `code_identity`：Git commit、dirty 状态、diff hash；
* `config_identity`：原始文件 SHA-256 和严格解析后的 canonical hash；
* `data_identity`：dataset/protocol 及用户显式指定的数据清单或索引文件哈希；
* `environment_identity`：Python、依赖锁文件、框架/CUDA/driver、容器镜像 digest（存在时）；
* `hardware_identity`：CPU/GPU 型号、数量、显存等可复现规格；默认不上传硬件序列号；
* `command_identity`：结构化 argv hash 和人类可读命令；
* `execution_identity_hash`：Manifest hash 与上述分量的 canonical JSON hash。

旧 v1/v2 Manifest 只有命令字符串时，只做精确字符串比较；不能可靠规范化 shell 语义时返回
`UNVERIFIED` 或 `NEEDS_EXPLANATION`，不进行危险的猜测。新 Manifest 后续可用向后兼容的 schema v3
增加结构化 argv 和 capture contract，但 R19a 不强制改写旧 Manifest。

## 4. 确定性一致性检查

执行开始和结束均运行同一纯函数比较器，检查：

* Manifest、Context、Intent 和批准计划追溯；
* 配置原始哈希、canonical hash 和关键参数；
* Git commit/diff、实际 argv、checkpoint/baseline；
* dataset/protocol 和显式数据指纹；
* 环境、硬件及资源约束；
* 启动快照与最终快照是否在运行中漂移。

输出沿用已有不变量语义：

* `CONSISTENT`：观察证据与 Manifest 一致；
* `NON_CRITICAL_CHANGE`：记录变化，但不改变批准范围；
* `NEEDS_EXPLANATION`：证据缺失、无法比较或声明冲突；
* `CRITICAL_DEVIATION`：违反 LOCKED、批准条件或 Manifest 关键字段。

服务端规则决定状态，LLM 只能解释。关键偏离不会删除真实执行记录，也不能由 Owner 原地“批准
为一致”；下一次合规运行必须重新检查并使用新 Manifest 或新 Attempt。

## 5. 本地 observer/runner

新增 `experiment-guardian-run` CLI，复用 API 契约，不依赖训练框架：

```text
experiment-guardian-run start --project-id <id> --manifest-id <id> \
  --workspace . --config config.yaml --output-directory output/run-1 \
  --dataset NTU60 --protocol 40/20 --input-checkpoint baseline.safetensors -- \
  python train.py --config config.yaml
```

行为：

1. 使用项目级 API Token 注册或读取 ExecutionRun，本地生成 Attempt-scoped credential；
2. 在启动子进程前采集配置、代码、数据声明、环境、硬件和 argv；
3. 服务端完成确定性预启动核对，只有不属于关键偏离时 CLI 才启动用户给出的命令；
4. 定期发送心跳和低频执行快照；按显式 allowlist 读取指纹，拒绝路径穿越和 symlink 逃逸；
5. 记录退出码、失败原因和最终快照；日志、结果和 checkpoint 上传属于 R19c；
6. 可在网络恢复后从服务端最后接受的 sequence 继续发送，同一事件不会重复；
7. 进程真正重启时创建新 Attempt；从 checkpoint 恢复时显式记录来源 Attempt 和 hash。

observer 不扫描整个工作区，不上传环境变量值、Token、SSH Key 或其他秘密。采集配置采用显式
路径和大小上限。日志按有界分块或结束后上传，不把高频日志行写入 CockroachDB。

## 6. Artifact 与 Submission 衔接

R19c 扩展现有 Artifact，而不是建立另一套文件事实：

* `submission_id` 改为可空，增加可空 `execution_attempt_id`；至少一个父关联必须存在；
* 执行期上传即保存真实 VersionId、SHA-256 和 `CURRENT_RUN` provenance；
* 创建 Submission 时把已固定的 Artifact 关联到 Submission，不复制对象、不改变 VersionId；
* 增加 `METRIC_SERIES` 类型并按类型设置大小限制；checkpoint 本轮只保留路径/hash 证据；
* CONFIG/RESULT 仍保持严格格式，checkpoint 不解析模型内容，只验证大小、类型、hash 和版本；
* 自动收集可以自动准备 Submission 草稿，但不能自动 finalize、批准或创建 Experiment；
* 旧 Artifact 继续只有 `submission_id`，迁移不得伪造 ExecutionRun。

## 7. 验收语义

不能把“执行符合 Manifest”和“实验效果好”混成一个结论。R19d 输出两组确定性结果：

`execution_validity`：

* `CONFORMING / NONCONFORMING / INCOMPLETE`。

`outcome_assessment`：

* `MEETS_TARGET / IMPROVED / REGRESSED / INCONCLUSIVE / NEEDS_REPLICATION`。

结构化验收策略与具体 Context/Intent 版本绑定，可表达主指标方向、绝对阈值、相对基线变化、最长
wall time、GPU/CPU 时间、必需 Artifact 和最小可比重复数。现有自然语言
`acceptance_criteria` 继续展示；没有结构化策略时必须返回 `INCONCLUSIVE`，不能让 LLM 自行解释成
通过。基线比较必须先按 project、context、intent、dataset、protocol、模型和状态做结构化可比性
过滤。成本来自 wall/GPU/CPU 用量及可选费率，不能冒充云账单。

退化结果仍可以作为失败经验归档；是否允许正式确认继续由现有风险回执和人工权限决定。
`CRITICAL` 或 blocking 执行偏离继续禁止确认。

## 8. 接口与 Web

### REST/CLI

执行遥测使用专用 REST API，避免把高频心跳塞进 MCP：

* 注册 Run、创建/恢复 Attempt、提交事件、结束 Attempt；
* 获取短期上传 URL、完成固定版本验证；
* 从 ExecutionRun 准备现有 Submission；
* 读取 Run/Attempt/事件/漂移/验收结果；
* 所有写接口幂等、项目绑定、generation 校验并写审计。

### MCP

只增加低频治理工具：

* `execution_prepare`：为有效 Manifest 创建逻辑 Run，不启动训练；
* `execution_get`：读取状态、漂移和证据边界；
* `execution_submission_prepare`：在执行终态后准备现有 Submission 草稿。

实际心跳、指标和文件上传由 CLI/SDK 调用 REST，不扩大模型工具选择压力。

### Web

增加“执行记录”页面，默认显示：

* Run/Attempt 状态、Manifest 和 Submission 追溯；
* 最后心跳、退出码、重试/恢复关系；
* 六类执行指纹及预期/实际差异；
* 高风险强制展开，低风险默认折叠；
* 稀疏指标、Artifact、执行成本和验收结果；
* 只读事件时间线及来源标签。

Web 不提供远程启动或任意终止进程。Owner 可撤销执行 credential、把失联 Attempt 结案为
`LOST/TERMINATED`，但不能改写已经接收的事件。

### 内部 Agent

R19d 只为 `ANALYSIS` 域增加只读 `execution_status_get_v1` 和
`execution_compare_v1`。Agent 可解释事实/可能原因/待验证假设并引用 Run、Attempt、Event；不增加
执行、终止、审批或确认工具。

## 9. 分阶段实施

### R19a：执行身份、Attempt 状态机和只读追溯

目标：建立最小、可迁移、可审计的数据骨架，不采集大文件。

实现状态（2026-08-05）：完成。revision 31 新增四张执行表；REST 提供 Run/Attempt 创建、
启动、最新心跳、结束、凭据轮换及读取；MCP 新增 `execution_prepare/execution_get`；Web 增加
只读执行页。启动和结束分别保存核对报告，关键配置、Git commit、命令、dataset/protocol 与
Manifest 的偏离由确定性代码阻断。心跳本阶段只保存有界 payload 的最新序号和时间，不写高频
事件；任意事件、observer、文件采集和 Submission 交接仍分别属于 R19b/R19c。

交付：

1. 新增 Run/Attempt/Event/Credential 表、领域枚举、状态转换纯函数和 repository；
2. Run 绑定一个 Manifest，Attempt 使用 sequence、generation 和幂等键；
3. 增加注册、开始、心跳、结束和读取 REST API；MCP 只加 `execution_prepare/get`；
4. 保存启动/最终快照及分量哈希，复用 `FieldEvidence` 和来源边界；
5. Web 增加最小执行列表/详情和事件时间线；
6. 旧 Manifest/Submission/Experiment 不回填虚假执行记录。

验收：非法状态转换、跨项目访问、旧 generation、重复事件、断线续传、失败重试和终止均有集成
测试；既有全量测试保持通过。

### R19b：本地 observer 与执行期漂移检查

目标：用户通过显式 wrapper 启动后，自动采集真实运行证据。

实现状态（2026-08-05）：完成 wrapper 首版。为保证 PRE_START 证据、精确进程身份和退出状态可靠，
本轮没有实现 attach；已经启动的进程不能补造运行前核对。revision 32 增加低频 MID_RUN
checkpoint、observer 身份、恢复游标和关键偏离粘性状态；CLI 使用私有有界 journal 支持断线续传。

交付：

1. 新增通用 wrapper CLI；attach 延后单独评估；
2. 采集 code/config/data/environment/hardware/command 指纹和心跳；
3. 复用批准不变量实现 `PRE_START / MID_RUN / FINAL` 三个确定性检查点；
4. 配置文件或 Git/命令发生关键漂移时标记 `CRITICAL_DEVIATION`，不远程杀进程；
5. 网络断开后按 sequence 恢复，同一进程重连不创建新 Attempt，进程重启必须创建新 Attempt；
6. 增加脱敏、路径 allowlist、采集大小和频率限制。

验收：用一个 30-60 秒的通用测试脚本覆盖成功、非零退出、SIGTERM、断网重连、checkpoint 恢复、
配置中途修改和旧 observer 回写拒绝。

### R19c：运行中 Artifact、自动收集与 Submission 交接

目标：让实际运行材料直接进入现有不可变证据链。

状态：已完成（revision `20260805_33`）。

交付：

1. 扩展 Artifact 父关联和类型，支持配置、日志分块、结果和指标序列；
2. 复用 S3/MinIO 预签名、SHA-256、真实 VersionId、防覆盖与下载权限；
3. observer 按显式 capture spec 自动上传，崩溃后可从已固定版本恢复；
4. 执行终态后用已有材料准备 Submission，并强制绑定 `execution_run_id/attempt_id`；
5. Submission 分析加入执行链、最终快照和 Artifact VersionId 对账；
6. 老客户端仍可走 post-hoc Submission，并明确标为 `NO_LIVE_EXECUTION_EVIDENCE`，不被判为新式
   运行已验证。

实际交付边界：Observer 只读取显式路径，LOG 按 8 MiB 分块并先落入 `0600` spool；CONFIG、RESULT、
LOG 和 METRIC_SERIES 经预签名 URL 上传。`--prepare-submission` 仅准备草稿，不自动 finalize、批准或
确认。checkpoint 不上传，以避免本轮同时引入大对象分片协议。旧 Submission 显示 `POST_HOC`，
绑定 Attempt 的新草稿显示 `LIVE_OBSERVED`。

验收：SQLite 纵向测试覆盖固定版本上传、Attempt 绑定、草稿交接及 finalize 复用原 VersionId；
Observer 单测覆盖日志分块、私有 spool 和 checkpoint 不上传；真实 MinIO/Compose 完整演示留在
R19d 总体验收中执行。

### R19d：验收策略、Agent 解释和完整演示

目标：形成可读的执行/结果结论，不改变人工确认规则。

交付：

1. 为版本化 Intent 增加可选结构化 acceptance policy；旧自然语言标准保持兼容；
2. 确定性计算执行有效性、相对基线、资源成本和稳定性/复验需求；
3. 审核回执增加执行一致性和验收摘要，关键偏离继续进入现有 blocking risk；
4. Web 完整执行页和 Submission/Experiment 追溯链接；
5. 内部 Agent 增加两个只读分析工具，Prompt 明确本地证据边界；
6. 本地 Compose 端到端演示和发布门，云端适配器契约测试不删除。

验收：Manifest -> wrapper -> 两次 Attempt -> Artifact -> Submission -> 审核 -> Experiment -> 查询
完整闭环；同时覆盖漂移阻断、退化但可归档、证据缺失和 LLM 不可用降级。

## 10. 迁移与兼容

* R19a 只新增表和可空关联，不修改历史事实；数据库 head 预计从 revision 30 递增。
* R19c 修改 Artifact 约束时先放宽父外键，再回填旧数据校验，最后建立新的条件唯一索引；降级前
  若存在执行期 Artifact 必须拒绝破坏性降级。
* Submission 增加可空 `execution_run_id / execution_attempt_id`。旧记录为空并在 UI 显示
  `POST_HOC`，不是错误，也不补造事件。
* v1/v2 Manifest 继续可用；只有需要结构化 argv/capture contract 的新 Run 使用可选 v3。
* 现有 MCP 参数、返回字段和七个正式用例不删除；新增字段使用可空或新工具保持兼容。
* R19 不复用或修改 Submission Worker 和 Agent Worker 的状态含义。执行事件同步持久化；需要异步
  文件处理时新增独立 job type，不把训练进程放入队列。

## 11. 主要风险及控制

* **本地真实性有限**：自动 observer 仍可被本机用户篡改。通过证据类型、工具版本、事件顺序和
  固定对象版本提高可追溯性，不宣称远程证明。
* **遥测数据膨胀**：心跳只保存最新时间和稀疏审计事件；指标限频；完整日志进入对象存储。
* **checkpoint 过大**：R19c 不上传 checkpoint，只保存路径/hash。后续若确有业务需要，再单独设计
  multipart、配额和生命周期策略，不把大对象纳入当前通用单批上传协议。
* **命令等价性**：旧字符串命令不做猜测性规范化；结构化 argv 只对新 Manifest 生效。
* **状态竞争**：Attempt sequence、generation、行锁和幂等键共同阻止旧 observer 或重复请求回写。
* **隐私与凭据泄漏**：环境变量默认不采集；路径、命令和日志先做 secret pattern 检查；执行 token
  只保存 hash、短期有效且仅绑定一个 Run。
* **误把性能差当治理失败**：执行一致性与结果好坏分开建模，退化结果仍可作为正式失败经验保存。

## 12. 明确不做

R19 不实现 GPU 调度、训练队列、远程 Shell、自动训练、自动改代码、任意目录上传、框架专用
callback、Kubernetes operator、自动 baseline 晋升、自动批准、自动确认或“实验正确性证明”。

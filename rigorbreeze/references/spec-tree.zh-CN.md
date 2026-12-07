# 最小 Spec Tree 合同

[English](spec-tree.md) · 简体中文

## 目录

1. [目的](#目的)
2. [目录结构](#目录结构)
3. [权威顺序与生命周期](#权威顺序与生命周期)
4. [状态与证据](#状态与证据)
5. [证据失效](#证据失效)
6. [扩展规则](#扩展规则)

## 目的

记录模型在不重复需求的前提下保留跨 Session 状态和按风险审计能力。Direct 修改不创建任务记录；任务型变更只有一份合同和一份证据，schema v5 默认私有保存。

## 目录结构

```text
spec/
├── index.md
├── evidence/
│   └── TASK-002.audit.json   # 可选脱敏 L2/Emergency 摘要
└── archive/                  # 仅旧 tracked 模式

rigorbreeze.toml
scripts/rigorbreeze.py
scripts/flow_state.py
scripts/flow_policy.py
scripts/flow_parallel.py
scripts/flow_automation.py
scripts/flow_records.py
scripts/flow_verification.py
scripts/flow_diagnostics.py

.git/rigorbreeze/registry.json                 # Git 公共私有状态，不提交
.git/rigorbreeze/automation.json               # 外部动作日志
.git/rigorbreeze/state.json                    # 主 worktree 私有状态
.git/rigorbreeze/records/{changes,evidence,archive,history}/
.git/worktrees/<name>/rigorbreeze/state.json   # worktree 私有状态
```

- `index.md`：只保存权威顺序和导航。
- Git 私有 `state.json`：主 worktree 和 linked worktree 都在各自 Git 私有目录保存 schema v5 阶段、活动任务、批准、最新 RED/验证、警告和最后关闭记录。首次读取会复制旧 `spec/state.json`；只有在它未被跟踪且与迁移结果一致时，`init` 或明确 repair 才删除。已跟踪或内容不同的旧文件会保留并报告。
- 私有 `records/changes/<TASK-ID>.md`：唯一人工变更合同。
- 私有 `records/evidence/<TASK-ID>.json`：基线、检查、TDD 链、验证、制品摘要、验收、发布和实践摘要。
- 私有 `records/archive/<TASK-ID>.md`：完成适用风险门禁后移动的同一任务，不创建副本。
- 私有 `records/history/<TASK-ID>.json`：L1 被证明集成后的无路径精简历史。
- tracked `spec/evidence/<TASK-ID>.audit.json`：可选 L2/Emergency 脱敏审计证明，不超过 32 KiB，排除绝对路径、原始输出、凭证和生产数据。
- `rigorbreeze.toml`：标准检查、profile、命令、报告、制品、超时和风险适用性。
- `scripts/rigorbreeze.py`：本地和 CI 使用的稳定项目入口。
- `scripts/flow_state.py`：配置、模板、Schema 升级、state/evidence、摘要和原子读写。
- `scripts/flow_policy.py`：任务合同、范围、TDD、新鲜度、风险和交付门禁。
- `scripts/flow_records.py`：evidence录入、复盘、归档、保留与脱敏审计摘要。
- `scripts/flow_verification.py`：预检、RED、profile执行、报告校验与结果复用。
- `scripts/flow_diagnostics.py`：安装、基线、生命周期、交互、status和doctor投影。
- Git common `registry.json`：可丢弃的跨 worktree 索引，可以从 worktree 和私有状态重建，不是需求或证据事实源。
- Git common `automation.json`：以不可变输入为键的私有动作日志，支持恢复和幂等，且不会在外部动作后改写 evidence。v2-v4 项目保持 tracked 路径，只有空闲、干净并显式执行 `doctor --all --repair --migrate-records private` 才迁移。

## 权威顺序与生命周期

权威顺序：

```text
批准的业务/设计依据
→ 活动任务合同
→ API/数据/安全/运维合同
→ 测试和运行证据
→ 代码与制品
→ 归档历史
```

生命周期：

```text
draft → approved → red → implementing → verified → accepted
→ archived

accepted → release-ready → protected release gate
```

完成、废弃和 reconciled 历史任务都会把同一合同移动到 `archive/`，由 `closure.outcome` 区分成功、取消和代码已由外部 Git 操作集成但流程未关闭，不伪造验证结果。正常关闭保存只读 `lastClosed` 快照，供 archive 后受保护的 commit/push/merge 使用。`release-ready` 是可选生产发布分支，不是关闭所有任务的前提。

一个 worktree 只能有一个活动任务。Direct之外的每个独立任务使用短期 `rigorbreeze/<task-id>` 分支；只有真正并发的写任务或明确可丢弃的高风险实验才能使用 `new --worktree auto`，顺序任务复用当前干净checkout。两个写窗口不能共享同一物理worktree。

`baseSha`保存用于新鲜度和集成证明的配置基线分支HEAD；`startSha`只保存当前任务创建时HEAD，用于计算本任务已提交变化。旧状态没有`startSha`时回退到`baseSha`，持久化schema仍为v5。

每个任务合同中的 `Depends-On` 是唯一 DAG 表示。独立任务使用 `Depends-On: none`。执行器推导拓扑顺序、环、缺失依赖、ready 和范围冲突，不增加第二份 DAG 文档或任务数据库。

## 状态与证据

私有 `state.json`、records 和公共注册表是机器门禁输入，不是产品需求源。不要提交或手工修改它们绕过门禁。`doctor --all --repair` 只在明确请求时重建注册表。

当前worktree的`status --json`包含两个兼容的任务级投影。`records`显示tracked或Git-common私有存储，并给出合同、Evidence、Archive的机器可定位路径和存在状态；私有路径相对Git common目录，不暴露用户绝对路径。`handoff`显示活动任务、worktree、分支、HEAD、阶段、当前脏路径、等待条件和同一唯一`nextAction`。没有活动任务时二者均为`null`，不能凭空产生续接权限。它们只是现有state和records的摘要，不是新事实源或Schema。

`status --json` 包含 `installation`、`workflowBaseline`、`workflowBypass`、生命周期、`scope`、`evolution` 和 `interaction`。文本只显示已完成、当前和唯一真实用户动作；`actor=codex` 的内部动作继续由 Codex 完成。其余状态继续证明安装、基线、范围与绕过，不能生成虚假批准、RED、GREEN、验收或替代基线。

`scope.status` 可以是 `preexisting-dirt`、`current`、`violated` 或 `not-applicable`。首次 L1/L2 批准前，`preexisting-dirt` 列出全部非任务记录的工作树路径，并用 `foreign-work` 或 `cache-hygiene` 说明原因；批准后，从基线到 `HEAD` 的提交与当前工作树共同形成 `new-out-of-scope`。兼容的 `outOfScope` 继续保留，可选 `cause` 与 `dirtyPaths` 只用于给出唯一修复动作。

`status --json --path <相对路径>` 是 Direct/并发的有界查询，只返回相关活动写者、同路径脏 worktree、被忽略的已集成历史数量、stale-registry 数量和唯一下一动作。缺失历史 worktree 不会再作为子进程工作目录；已证明集成的缺失项进入清理候选，无法证明集成的活动缺失项仍保留一条阻断诊断。

`acceptance`检查启用Verification Report v1后，当前状态还会投影`verificationLevel`与`verifiedFeatures`。独立报告绑定passed状态、当前Git SHA、验证等级、环境、Feature Map摘要、映射ID、证据路径/摘要、Doctor、Cleanup与时间。tracked Feature Map和脚本属于项目资产；生成的报告、截图、trace及临时数据保持忽略。报告并入现有任务evidence，不建立第二套权威。

活动合同缺失时，当前与聚合状态会投影 `lifecycle=orphaned-record`、阻断就绪并指出需要恢复的准确合同。已有 evidence 演进候选只按任务 ID 汇总，并给出可复制的 `$rigorbreeze 汇总这个项目的演进候选`；status 展示提醒时不会修改原 evidence。

`status --all --compact --json` 是并行工作的有界机器交接：最多保留八个高优先级任务、八个worktree和五条问题，同时保留所有权、依赖、阻断、下一动作和cleanup汇总。`taskSummary`、`worktreeSummary`和`issuesSummary`保留总数、已包含/已省略数、截断标记和稳定分组计数。每个已包含任务用`scopeSummary`代替完整`allowedScope`：排序条目数、NUL连接内容的SHA-256和最多三项预览。被省略记录绝不提供写入授权。`closeout`只包含干净且机器已证明的`integrated-unclosed`任务以及一个Codex动作；脏或外部状态不确定的工作不可执行。完整`status --all --json`继续精确保留所有任务、worktree、问题、完整Scope、运行资源声明/冲突与详细`cleanup`投影，列出可删除的已集成受管worktree、带安全原因的保留项、未登记Git worktree以及按策略保留的本地任务分支；候选同时显示干净状态、集成证明、expected HEAD和是否需要一次性确认。未登记清理永不删除分支。该投影只从Git和注册表推导，是提示状态，不是第二套任务或证据事实源。

兼容的 `tasks` 列表继续保留；新增 `worktrees` 按物理路径聚合这些记录，并分别展示实际执行的 bundled Runner 与各项目安装 Runner。cleanup 候选也按物理路径只出现一次，同时列出全部关联 `taskIds`。

证据 JSON 可以保存：

- 需求 ID；
- 精确 argv 命令，而不是 shell 字符串；
- 退出码和脱敏输出摘要；
- 任务摘要和项目指纹；
- Git HEAD 和时间；
- 运行、审查、安全、迁移、第二人和事故证据引用。

有效批准后的只读 `runtime`、`device`、`wechat-device` 和 `authoritative-observation` 可先保存 `verificationBinding=pending`。在成功验证绑定完全相同的任务摘要、项目指纹、HEAD 和证据文件前，它们不会成为当前验收。旧记录没有该字段时继续兼容。

单次 profile 调用内，`checkRuns[*].reusedFromCheckId` 可以标识完全相同的进程结果来自哪个前序检查。它只表示执行来源：后续检查仍保留自己的通过/失败、报告、制品、类别和时间；缺少该字段时继续兼容现有 schema v4 证据。

每次 profile 结束后即在线压缩重复成功明细，不改变门禁事实。检查记录按 `(profile, checkId, taskDigest, projectFingerprint)` 分组，保留当前结果和最近一次有诊断价值的失败；可选 `checkRunSummary` 保存总次数、通过/失败数和累计耗时。profile 结果通过可选 `verificationSummary` 使用同样的“当前＋最近失败”规则。任务摘要或项目指纹变化会形成独立分组，绝不合并成当前证明。TDD 为每个验收 ID 保留当前 RED/GREEN 与最近一次被替代或失败链；验收、制品、迁移、发布、回滚、实践和演进候选不会被压缩删除。完成的 L1 可再按保留策略缩减；没有汇总字段的旧 evidence 继续有效。

仓库继续版本化保存回归测试；任务合同及 evidence 按 records 配置保存，v5 默认使用 Git-common 私有记录，旧 tracked 配置保持兼容。原始日志、生成报告、缓存和行为评估 transcript 保存在忽略目录、CI 制品或 Git 私有位置。可分发 Skill 压缩包排除维护者测试与缓存，但源码仓库不会删除它们。当前明确不建立第二套本地 evidence 仓库：在真实重复证据证明值得之前，它只会额外制造权威来源、迁移路径和清理策略。

schema v4 的稳定区段包括 `baseline`、`checkRuns`、`tddChain`、`artifacts`、`acceptance`、`release`、`automation`、`practice`、`red`、`verifications` 和表示 completed/abandoned/reconciled 结果的 `closure`。`release` 可保存经过校验的 `operation-plan` 与 `operation-result` 快照，`practice` 可保存去重机器事件。历史 evidence 中的 `automation` 记录继续可读，但新的外部动作结果只写入 Git 私有日志。实践确认只为负向流程信号设置 `evolutionCandidate`，直接从证据汇总候选，不建立额外日志。升级 schema v1/v2/v3 时不得删除 RED、验证、验收、发布、自动化或实践历史。

批准后的验收结果未变化，但实现阶段补强了测试时，新 RED 可包含 `baselineReplay`。Runner 在 evidence 记录的批准 SHA 创建临时 detached worktree，只覆盖 Allowed Scope 内当前测试文件并重新执行同一 RED 命令；该字段绑定基线 SHA、上一条 RED 时间和当前测试摘要。生产源码、依赖、配置或迁移文件不得进入重放。

不得保存凭证、生产数据、包含个人信息的完整日志或无法验证的结论。

## 证据失效

修改已批准任务会让批准和全部下游证据失效。修改源码、测试、依赖文件、配置、迁移或 `rigorbreeze.toml` 会让验证、验收、制品和发布证据失效。生成状态、证据、配置报告和制品从源码指纹中排除，避免证明自我失效。证据只有在适用的任务摘要、项目指纹和配置摘要均匹配时才有效。

启用的Verification Report还必须保持Git SHA、Feature Map摘要、映射ID与非空仓库相对证据一致；即使旧报告仍存在，只要SHA或地图变化，状态投影立即失效。

生产实现变化后，不能通过重新批准合同创建新基线。应恢复已批准合同并完成，或先回退生产变化，再修订并重新批准同一可观察结果；新增用户结果或验收条件才建立依赖任务。merge 或 archive 前，每条当前 RED 链都必须保持测试摘要未变化，并将 GREEN 绑定到当前 full 验证。

范围 glob 具备路径语义：`*` 不跨 `/`，完整的 `**` 路径段匹配零层或多层目录。当前任务合同和对应机器证据属于任务所有；策略、配置、执行器及其他 Spec 文件必须显式进入范围。

批准时的基准分支 SHA 也属于新鲜度。另一个任务推进基准后，受影响的活动任务必须吸收新基准，并重新执行 affected/full 和适用验收。注册表变化本身不会让证据失效，变化的 Git 基准才会。

依赖和迁移批准必须显式记录，因为它们改变供应链和数据风险，但批准不能替代漏洞扫描、许可证检查、迁移演练、备份、恢复或回滚证据。

迁移证据不新增Schema，只保留阶段事实：**旧Schema预检 → 迁移只执行一次 → 新Schema断言**。预检使用当前部署Schema或显式对象探测；operation result记录已完成迁移，使恢复从第一个未完成的迁移后阶段继续，而不是重放迁移。

## 扩展规则

只有真实垂直切片证明存在重复需求时才增加字段或文件。优先使用生成 JSON 或 CI 制品，不增加人工文档。不能为了让目录看起来完整而建立新的事实源。项目 profile 中不存在的检查不需要 `N/A`。

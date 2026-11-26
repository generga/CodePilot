# 阶段 1 方案：让修复闭环真正可用

> **状态（2026-11-25）：已按文中建议实现。** Q1–Q4 均采用推荐方案（接受 202 行为变化；request_changes 与测试失败共用次数；默认四眼原则；历史放在状态快照）。验收证据见文末“实现记录”。

日期：2026-11-25
对应 [FIX_AND_ROADMAP.md](FIX_AND_ROADMAP.md) 中的“阶段 1：闭环正确性”。

本文分两部分：第一部分是已经完成的内容，可以直接审 diff；第二部分是待确认的设计，**确认后再写代码**。

当前工作区状态：全部未提交。`pytest` 111 passed / 1 skipped，ruff 通过。第二部分中已经改了一半的代码在 1.3 节单独列出。

---

## 第一部分：已完成

### 1.1 第一轮缺陷修复（已验证）

细节见 FIX_AND_ROADMAP.md 第一节，共 8 项：

- 测试失败后不能提交第二个补丁
- 审批后模型报错导致任务卡死
- 多工具调用时 tool 消息缺失
- 补丁空白行被截断，文件没改却报告成功
- pytest 参数白名单可以绕过
- 次数用尽时没有写失败原因
- 第二个审批会话的 ID 没有回写到任务
- `search_code` 会跟随指向仓库外的符号链接

新增 16 个回归测试。

| 文件 | 改动 |
|------|------|
| `agent.py` | `awaiting_tests` 控制补丁 → 测试的顺序；审批后的继续执行捕获异常；暂停时补齐 tool 消息；测试失败只在打过补丁后计次 |
| `tools.py` | 补丁解析时空白行按上下文处理；不产生任何改动的补丁报错；pytest 选项和路径校验；搜索不跟随仓库外的符号链接 |
| `state.py` / `session_store.py` | 新增 `awaiting_tests` 字段及其序列化 |
| `task_manager.py` | `record_approval_result` 回写新的会话 ID |
| `tests/test_agent.py`、`tests/test_tools.py` | 16 个回归测试 |

### 1.2 阶段 1 中已完成的部分：模型客户端（`shared/src/agent_shared/llm.py`）

- **有限次重试**：遇到 408/409/429/5xx、网络不可用或超时时，按指数退避重试，默认最多 2 次，单次等待不超过 20s。如果返回了 `Retry-After`，按它等待。其它 4xx 直接失败，不重试。
- **工具参数 JSON 非法时不再让整个任务失败**：`ToolCall` 新增 `parse_error` 和 `raw_arguments` 两个字段；`agent._execute_tool` 发现 `parse_error` 后，把错误作为工具结果返回给模型，让它重新发起调用。
- 新增的构造参数都有默认值，`cli.py` 中的调用方式不用改。
- **尚缺**：这两项还没有专门的单元测试（计划写在 2.6 节）。

### 1.3 写了一半的代码（需要评审确认后才继续）

| 文件 | 已改 | 依赖的设计点 |
|------|------|------------|
| `state.py` | 新增 `patch_history: list[dict]` 和 `current_patch_entry()` | 2.4 |
| `session_store.py` | ① 审批状态新增 `changes_requested`，带旧库迁移；② `approval_sessions` 新增 `resolution_comment` 列，`ApprovalSessionRecord` 新增 `comment` 字段和 `decision` 属性；③ `resolve()` 改为接受 `approve` / `reject` / `request_changes`，仍兼容原来的 bool 参数；④ `tasks` 新增 `resume_session_id` 列 | 2.1、2.2 |
| 同上 | **顺带修了 1.1 引入的一个回归**：`awaiting_tests` 原来用 `snapshot[key]` 读取，旧版本保存的状态里没有这个键，加载时会报错。改为带默认值读取（`_defaulted_bool`），`patch_history` 同样处理（`_dict_list`） | — |

这些改动目前只增加了字段和能力，还没有任何调用方使用，所以现有测试全部通过。如果评审否决了相关设计，可以直接回退这部分。

---

## 第二部分：待评审的设计

### 2.1 审批后的继续执行改为异步（核心改动）

**现状问题**：`POST /v1/approval-sessions/{id}/decision` 在 HTTP 请求里同步执行审批之后的全部工作，包括多轮模型调用和多次 pytest，一次请求可能要几分钟。这期间任务无法取消，Redis 模式下这部分工作也绕过了 Worker，在 API 进程里执行。

**方案**：审批接口只把审批决定写入数据库，执行交给已有的任务通道。

```
reviewer POST decision
  └─ API：校验 → store.resolve(决定, 评论)          ← 原子操作，重复决定返回 409
         → 任务状态改为 pending，记录 resume_session_id
         → 交给线程池或投递到 Redis
         → 返回 202 和任务信息
Worker / 线程池：
  └─ 复用现有的 pending→running 原子认领
     → 因为 resume_session_id 不为空，调用 agent.continue_decided(session_id)，而不是 agent.run()
     → 执行完毕后清空 resume_session_id；结果可能是完成、失败，或者产生新的审批会话
```

- **不新增队列协议**：队列消息仍然只包含 task_id；Worker 从任务记录上的 `resume_session_id` 判断这是一次“继续执行”。
- **防止重复执行**：`continue_decided` 要求会话状态仍处于 `WAITING_APPROVAL`，执行完成后会更新会话状态，所以同一条消息被重复投递时不会再执行一次。如果进程在执行中途崩溃后重新执行，补丁这时已经在磁盘上，再次应用会因为上下文不匹配或“补丁不产生改动”而失败，不会重复修改文件。真正的崩溃恢复放在阶段 3（租约机制）处理。
- **可以取消**：继续执行期间任务处于 `pending` 或 `running` 状态，取消走现有的 `cancel_event` / `request_cancel` 路径。跨进程取消仍属于阶段 3。
- **兼容性**：
  - 通过 `/v1/runs` 同步创建的会话没有对应的任务记录，继续使用同步执行。
  - **行为变化**：对有任务记录的会话，接口从原来的“200 + 最终结果”变为“202 + 任务信息”。控制台和现有测试（`test_api_approval_updates_the_async_task_record`、Redis 集成测试）需要改成提交后轮询任务状态。

> **请确认 Q1**：接受这个接口行为变化吗？另一个选项是新增 `/v2/...` 接口，保留 v1 的同步行为。我的建议是直接修改：项目还是 beta，目前唯一的调用方是自带的控制台。

### 2.2 新增“要求修改”（request_changes）

请求体：

```json
{ "decision": "approve" | "reject" | "request_changes", "comment": "..." }
```

原来的 `{"approved": true/false}` 继续兼容。

- `request_changes` 必须填写 comment，最长 4000 字。
- 处理方式：不应用补丁，把 `{"status": "changes_requested", "comment": ...}` 作为 `propose_patch` 的工具结果返回给模型；清空待审批的补丁；`attempts += 1`；阶段回到 `fixing`，然后继续执行。模型会带着 reviewer 的意见重新提出补丁，再次进入审批。
- 次数上限和“测试失败”共用 `max_attempts`（默认 3）。用完后任务失败，原因写 `review requested changes N times`。

> **请确认 Q2**：“要求修改”和“测试失败”共用一个次数上限，还是分开计数？我的建议是共用，这样总轮数有上限，成本可控。

### 2.3 四眼原则（审批人不能是提交人）

- 审批时如果 `principal.subject == session.created_by`，返回 403。
- 通过 `create_app(allow_self_approval=False)` 和环境变量 `CODEPILOT_ALLOW_SELF_APPROVAL=1` 关闭这条规则，供本机单人演示使用。
- 本地离线 CLI 使用 `approval_callback`，不受影响。

> **请确认 Q3**：默认开启会影响 README 中的演示步骤吗？不会：演示里本来就用 alice 提交、bob 审批。admin 角色同样受这条规则约束。

### 2.4 补丁历史（patch_history）

每次提出补丁，在状态中追加一条记录：

```json
{"round": 1, "patch": "...", "paths": ["..."], "proposed_at": "...",
 "decision": "approve|reject|request_changes|auto", "decided_by": "bob", "comment": "...",
 "applied": true, "apply_error": null,
 "tests_passed": false, "test_command": ["..."], "test_output_tail": "<最后 2000 字符>"}
```

- **存储方式**：记录放在状态快照里，随任务记录和审批会话一起持久化，不新建表。这一点和 ROADMAP 里原来写的“新建 patch_attempts 表”不同。理由：
  - 历史属于单次执行，状态快照本来就会在每个关键节点写入数据库；
  - 不需要处理表之间的一致性；
  - 预期数据量很小，最多 3 轮，每轮都截断。
  - 缺点：不能跨任务按 SQL 统计。需要统计时再加一张只读的投影表。
- **接口**：`GET /v1/tasks/{id}` 和 `GET /v1/approval-sessions/{id}` 都返回 `patch_history`；审批会话接口另外返回 `decision` 和 `comment`。

> **请确认 Q4**：接受把历史放在状态快照里、而不是新建表吗？

### 2.5 控制台（web/）

- 审批区增加“要求修改”按钮和评论输入框；提交后显示“已提交，执行中”，然后轮询任务状态（复用现有的轮询逻辑）。
- 任务详情中增加“补丁时间线”：按轮次显示 diff、审批人和意见、是否已应用、测试结果。
- 自审被拒（403）时给出明确提示。

### 2.6 测试与验收

| 类别 | 用例 |
|------|------|
| 模型客户端 | 503 → 重试后成功；400 不重试；用尽重试后抛错；遵守 Retry-After；参数 JSON 非法时返回 `parse_error`，任务继续执行 |
| 存储 | 迁移 v0.1 的旧库（没有 `changes_requested` 状态、`resolution_comment` 列和 `resume_session_id` 列），迁移后数据完整；旧状态快照可以正常加载 |
| Agent | 两轮修复：request_changes → 新补丁 → approve → 测试通过；request_changes 次数用尽；`continue_decided` 重复调用时拒绝执行 |
| API（线程池模式） | 审批返回 202，之后任务完成；两轮审批时 `session_id` 会切换；自审返回 403，开关打开后放行；request_changes 不带评论返回 422；继续执行期间可以取消 |
| Redis 集成 | 审批 → Worker 认领并继续执行 → 完成（修改现有用例） |
| 离线评估 | 新增 `codepilot-006`：第一个补丁测试失败，第二个补丁修复成功；评估结果为 6/6 |

**完成标准**：以上用例全部通过；ruff 通过；`node --check` 通过；离线评估 6/6；README 和 OPERATIONS.md 同步更新（审批接口改为 202，新增环境变量）。

### 2.7 不在阶段 1 范围内

- 回滚和 worktree 隔离（阶段 2）
- 租约机制和跨进程取消（阶段 3）
- 上下文压缩（阶段 4）

### 2.8 预计工作量

评审确认后约 2–3 天：后端 1.5 天，控制台 0.5 天，测试和文档 0.5–1 天。

---

## 实现记录

- `task_manager.py`：新增 `resume_session_id`、`task_for_session()`、`schedule_resume()`；`_execute` 在有 `resume_session_id` 时调用 `agent.continue_decided()`；Redis 模式下取消尚未被认领的 pending 任务时直接落库为 cancelled。
- `api.py`：决定接口支持 `decision` / `comment`（兼容 `approved`），自审返回 403，有任务记录时返回 202；任务和审批会话返回 `patch_history`。
- `server.py`：读取 `CODEPILOT_ALLOW_SELF_APPROVAL`。
- 控制台：新增“要求修改”按钮、审批意见输入框和补丁时间线。
- 评估：新增 codepilot-006（两轮修复），离线评估 6/6。
- 测试：API（request_changes 两轮、四眼、取消、重复决定、参数校验）、Worker（审批后由 Worker 继续执行且不重复）、Agent、存储迁移、模型客户端重试均已覆盖。

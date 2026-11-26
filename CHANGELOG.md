# Changelog

## Unreleased

- 审批决定改为异步：接口只落库并返回 `202`，继续执行走线程池或 Redis Worker，可取消、可观察。
- 新增 `request_changes` 决定（带评论，与测试失败共用次数上限）；`{"approved": bool}` 仍兼容。
- 默认启用四眼原则（`CODEPILOT_ALLOW_SELF_APPROVAL=1` 可关闭）。
- 新增 `patch_history`：记录每轮补丁的 diff、审批、应用和测试结果，控制台展示补丁时间线。
- 模型客户端对 408/409/429/5xx 和网络错误做有限次退避重试；工具参数 JSON 非法时反馈给模型而不是让任务失败。
- 修复测试失败后无法提交第二个补丁、审批后模型报错导致任务卡死、补丁空白行被截断、pytest 参数白名单绕过、搜索跟随仓库外符号链接等缺陷。
- 离线评估新增两轮修复任务 codepilot-006，并补充 3 个夹具（共 9 条，9/9）。
- **模型切换**：`MODEL_PROFILES` 配置多个模型档案；控制台下拉框、`GET /v1/models`、任务的 `model` 字段和 CLI `--model`；审批续跑和重试沿用任务的模型。
- **执行隔离**：服务默认在临时副本中打补丁和测试，原仓库不变；`POST /v1/tasks/{id}/merge` 由 reviewer 合并最终 Diff，冲突时整体拒绝。多文件补丁原子写入；测试子进程剔除凭据环境变量；可选的 Docker 测试沙箱（未在真实 Docker 上验证）。
- **执行租约**：Worker 认领任务时获得租约和 fencing token 并续租；过期任务自动重新排队或标记 `needs_attention`；旧 Worker 的结果作废。取消意图落库，跨进程取消由心跳传递。
- **上下文预算**：`read_file` 支持行号区间；超出预算时压缩较早的工具结果（只作用于发送的副本）。
- `python -m codepilot.evaluation --live` 对真实模型评估并输出成功率、token、费用（尚未用真实模型运行）。

## v0.1.0-beta.1 - 2026-11-12

首次独立预发布，包含代码检索、补丁审批与测试闭环，FastAPI 控制台、SQLite 持久化、Redis Worker、运行指标和确定性评估。

修复 API 状态缓存、新消费者启动误判和消息确认缺陷。随附共享契约与 AgentOps 评估模块。

当前不宣称生产就绪，不包含公网托管服务。执行隔离、租约恢复及跨进程取消待完善，见 docs/ACCEPTANCE.md。

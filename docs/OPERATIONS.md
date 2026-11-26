# CodePilot 运维手册

## 启动前检查

1. 复制 `.env.example` 为本地 `.env`，填入模型 Key、API Key 和允许的仓库目录。
2. 确认 `CODEPILOT_ALLOWED_REPO_ROOTS` 与容器内路径 `/repos` 对应。
3. 确认待管理仓库以读写方式挂载，SQLite 数据卷保持持久化。
4. 使用 Redis 模式时，初始任务和审批后的继续执行都由 Worker 完成：审批接口只记录决定并返回 `202`，随后把任务重新投递到队列（任务记录上的 `resume_session_id` 标记这是一次继续执行）。生产使用前需关闭 ACCEPTANCE.md 中列出的阻塞项。

## Compose 启动

```powershell
$env:CODEPILOT_REPO_ROOT = "D:\codepilot-demo-repo"
docker compose up --build -d
docker compose ps
docker compose logs --tail=100 codepilot-api codepilot-worker redis
```

## 健康检查

```powershell
Invoke-WebRequest http://127.0.0.1:8000/healthz
Invoke-WebRequest http://127.0.0.1:8000/readyz
```

`healthz` 返回失败通常表示进程没有启动；`readyz` 返回 `503` 时，优先检查 SQLite 数据卷、Redis 容器和 `REDIS_URL`。

## 指标检查

```powershell
$headers = @{ "X-API-Key" = "<reviewer-or-admin-key>" }
Invoke-RestMethod "http://127.0.0.1:8000/v1/metrics?window_minutes=60" -Headers $headers
```

重点关注：

- `tasks.failure_rate`：任务失败比例
- `latency_ms.average_queue_wait`：队列拥塞信号
- `model.total_tokens` 和 `model.estimated_cost_usd`：模型消耗
- `worker.queue_depth`：Redis Stream 积压信号

## 故障处理

### Worker 初始化模型失败

Worker 默认对模型客户端初始化失败执行最多 2 次指数退避重试。重试次数和退避参数由以下环境变量控制：

```text
CODEPILOT_WORKER_MAX_SETUP_RETRIES=2
CODEPILOT_WORKER_RETRY_BACKOFF_SECONDS=1
CODEPILOT_WORKER_MAX_RETRY_BACKOFF_SECONDS=30
```

Agent 已经开始执行后的失败不会自动重放。先查看任务事件和 Diff，再由 reviewer 或任务所有者调用任务重试接口。

### 任务长期 pending

1. 查看 Worker 日志和 `/readyz`。
2. 确认 API 与 Worker 使用同一个 SQLite 数据卷。
3. 确认 API 和 Worker 使用同一个 Redis Stream、Consumer Group 和 Redis 地址。
4. 检查 Redis pending 消息是否持续增长。

### 任务长期 running

外部队列模式下 Worker 持有带过期时间的执行租约并定期续租（`CODEPILOT_LEASE_SECONDS`，默认 60 秒）。Worker 进程会每 15 秒扫描一次过期租约：

- 补丁没有改动真实仓库（开启隔离时副本内的改动不算）且不是审批后继续执行的任务，会自动重新排队（事件 `task.lease_expired`、`task.requeued`）。
- 其余任务被标记为失败，错误以 `needs_attention` 开头（事件 `task.needs_attention`）。先检查原仓库的 Diff 和任务事件，再用重试接口重新执行；不要直接改数据库状态或删除 pending 消息。

租约过期前任务仍显示 running 是正常的，至少要等一个租约周期。该机制只在进程内测试中验证过，尚未在 Compose 下对 Worker 执行 `kill -9` 验证。

### 取消没有立即生效

取消意图写在 SQLite 中，由正在执行的 Worker 的心跳（约每 1/3 个租约周期）发现，所以状态会先变成 `cancelling`，在下一个检查点才变成 `cancelled`。

### 合并返回 409

最终 Diff 只在原仓库相关文件没变时才能合并。原仓库在任务运行期间被改过的话，合并会整体拒绝且不修改任何文件；处理完冲突后重新提交任务。

### 磁盘上残留的工作副本

隔离副本在运行结束时删除；Worker 被强杀可能留下 `CODEPILOT_WORKSPACE_ROOT` 下的目录，确认没有运行中的任务后可手动清理。

### SQLite locked

确认只有 API 和 Worker 共享数据卷，不要在多个独立目录中复制 SQLite 文件。高并发部署应迁移 PostgreSQL，并保留任务状态和事件的事务边界。

### 审批后任务停在 pending

审批接口返回 `202` 后任务会回到 `pending`，等待线程池或 Worker 认领。Redis 模式下请确认 Worker 在线。同一审批会话只能被决定一次，重复提交会返回 `409`；继续执行也只会被认领一次，重复投递的消息不会再次应用补丁。

### 审批返回 403

默认情况下提交任务的主体不能审批自己的补丁。请使用另一位 reviewer 的 API Key；仅在本机单人演示时设置 `CODEPILOT_ALLOW_SELF_APPROVAL=1`。

## 停止和升级

```powershell
docker compose stop codepilot-worker
docker compose up --build -d codepilot-worker
docker compose up --build -d codepilot-api
```

升级前保留 `codepilot-data` 和 `codepilot-redis` 卷；不要删除卷来解决业务故障，否则会丢失审批会话、审计事件和任务指标。

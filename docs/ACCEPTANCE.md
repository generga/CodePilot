# CodePilot 收尾验收记录

验收日期：2026-09-27。范围仅限 CodePilot 和 shared，不代表 Knowledge Agent 验收完成。

## 当前结论

核心研发协作流程已有可复现的自动化验证；本轮补齐容器运行依赖，并修复队列确认和状态同步缺陷。
当前仍是受控环境下的项目版本，**不是生产就绪版本**。下面的上线阻塞项未关闭前，不部署到不可信仓库或多人生产环境。

## 本轮修复

1. Docker 镜像补齐 Git 和 pytest，否则容器中的代码检查、测试命令无法运行。
2. Docker 构建上下文保留 CodePilot 离线评估数据，避免镜像内找不到任务集。
3. Worker 不再在数据库读取异常或任务仍由其他 Worker 执行时确认 Redis 消息。
4. 外部队列模式下，任务详情、列表和指标从 SQLite 刷新，不再一直返回 API 内存里的 pending 状态。
5. 执行者保留正在运行的本地任务对象，避免查询替换 Agent 正在使用的状态；执行结束后释放本地所有权标记。
6. 新队列消费者启动时，不再仅凭 running/cancelling 状态把其他执行者的任务改成失败。本地所有权标记不是分布式租约，也不能判断远端执行者是否存活。
7. 审批完成后刷新任务列表再匹配会话，使独立 Worker 产生的审批结果可以回写任务状态。

## 验证证据

| 检查 | 本轮结果 | 边界 |
| --- | --- | --- |
| CodePilot + shared pytest | 85 passed | 开启真实 Redis 集成测试；不是整个组合仓库的测试总数 |
| 新增状态同步及启动测试 | 修复前 4 failed，修复后通过 | 覆盖详情、列表、指标及新消费者启动 |
| Redis 审批闭环 | 通过 | API 与 Worker 使用独立 manager/store，共享临时 SQLite；仍在同一 Python 测试进程，不是完整 Compose 多进程验收 |
| 离线评估 | 本机 6/6（新增两轮修复任务 codepilot-006）；容器结果待重新验证 | ScriptedModel 的确定性回归，不代表 DeepSeek 真实修复成功率 |
| Ruff | 通过 | CodePilot 源码、测试及 shared 源码 |
| 前端 JS 语法 | 通过 | 不代替浏览器交互和视觉验收 |
| Docker | 镜像构建及只读根文件系统下的离线流程通过 | 非 root 用户；不等于任务级安全沙箱 |
| CI 配置 | 增加真实 Redis 与镜像内流程检查 | 本轮未在远端 GitHub Actions 执行 |

独立代码复核后，额外加强了成功/失败/终态重复投递的消息确认断言、未提前刷新 API 缓存的审批回写检查，以及活跃任务查询和本地取消的状态对象保护测试。

## 本地复验

在 `D:\llm-agent-portfolio` 使用 PowerShell，先准备专用测试 Redis；不要指向生产实例。

```powershell
$env:CODEPILOT_TEST_REDIS_URL = 'redis://127.0.0.1:16389/0'
.\.venv\Scripts\python.exe -m pytest projects/codepilot/tests shared/tests -o addopts='' -q
.\.venv\Scripts\ruff.exe check projects/codepilot/src projects/codepilot/tests shared/src
node --check projects/codepilot/web/app.js
$env:PYTHONPATH = 'projects/codepilot/src;projects/agentops/src;shared/src'
.\.venv\Scripts\python.exe -m codepilot.evaluation
```

不设置测试 Redis 地址时，相应集成测试会跳过，不能据此声称真实队列验收通过。测试使用唯一 stream，并在结束后删除自己的 stream。

```powershell
docker build -t codepilot:acceptance-20260927 .
docker run --rm --read-only --tmpfs /tmp -e PYTHONPATH=/app/projects/codepilot/src:/app/projects/agentops/src:/app/shared/src codepilot:acceptance-20260927 python -m codepilot.evaluation
docker run --rm codepilot:acceptance-20260927 git --version
docker run --rm codepilot:acceptance-20260927 python -m pytest --version
```

## 阻塞项状态（2026-11-25 更新）

“已实现”指代码和自动化测试已就绪；“已验证”才表示在目标环境实测过。

| 项 | 状态 | 证据 | 仍未验证 |
| --- | --- | --- | --- |
| 任务级隔离 / 回滚 | 已实现 | 隔离副本中打补丁和测试、原仓库不变、最终 Diff 人工合并、合并冲突整体拒绝、多文件补丁原子写入（含故障注入）、测试子进程剔除凭据变量 | 本地子进程模式不限制网络和文件访问；Docker 沙箱只测了命令构造，没有在真实 Docker 上跑；没有恶意 conftest 的真实攻击用例 |
| 同仓库并发 | 部分解决 | 隔离模式下各任务互不影响，合并时由 Diff 上下文匹配保护 | 没有并发提交的压力测试；关闭隔离时仍无保护 |
| Worker 崩溃恢复 | 已实现 | 租约 + fencing token、过期回收（重新排队 / needs_attention）、旧 Worker 结果作废，均有进程内测试 | 没有在 Compose 下 `kill -9` 实测；Redis 重复投递只有单元覆盖 |
| 跨进程取消 | 已实现 | 取消意图落库，运行中的 Worker 心跳发现后停止；排队中、等待审批中的取消另有测试 | 没有覆盖“测试子进程运行期间取消”的专门用例 |
| 完整部署验收 | 未做 | — | Compose 多进程、真实 DeepSeek 端到端 |
| 真实模型评估 | 工具已就绪 | `--live` 评估命令及替身模型测试；离线评估 9/9 | 没有用真实模型运行过，没有成功率、成本数据 |
| 发布证据 | 未做 | — | 并发压测、SQLite 备份恢复、浏览器自动化端到端（Playwright）、告警演练；控制台只做过一次手工浏览器走查 |

## 后续执行顺序

1. 在 Compose 下验证租约恢复与取消（kill -9、重启、重复投递）。
2. 在真实 Docker 上验证测试沙箱，补恶意 conftest 用例。
3. 跑真实 DeepSeek 评估并记录成功率与成本。
4. 完成压测、备份恢复、浏览器自动化验收，再整理演示脚本。

只有对应验收证据通过，才将该项从“计划”改为“已完成”。

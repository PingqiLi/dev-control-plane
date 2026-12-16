# Dev Control Plane 中文文档

DCP 是一个自托管、Local-First、**零第三方 Python 运行时依赖**的开发控制面。人类开发者与编码代理（Codex、Claude Code、Antigravity、Cursor、Gemini CLI 等）在同一块任务板上领取任务，在各自的工作树中开发，在隔离环境中验证提交，并在目标分支仍指向预期版本时原子合入。

在 v1.0.0 看板中，你可以切换 **4 列看板 / 列表 / 交互式依赖图（含底部停靠独立任务托盘）**，通过 **按类别进度卡片**（`OPS`/`UI`/`CORE` 等）查看模块进展并下钻任务明细，在 **4 层任务详情侧栏** 追踪跨工具/跨模型的协作留言与唤醒回执，通过侧边栏底部直达 **系统运行** 或在底栏一键复制 **项目感知的 Worker 执行指令**。每个 SQLite 数据库独享独立 CAS 冷存储，可单独备份和清理。[任务看板指南](../guides/taskboard.md) · [存储布局](../concepts/storage.md)

## 5 分钟本地体验

环境要求：**Git 2.38+**（需要 `git merge-tree --write-tree`）和 **Python 3.12+**。

```sh
git clone https://github.com/PingqiLi/dev-control-plane.git
cd dev-control-plane
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
dcp demo
```

首次提交的单元测试会刻意失败，主分支保持原提交不变；随后演示自动修复、验证通过并推进主分支，`T-1` 完成、`T-2` 解锁。运行 `dcp demo --serve` 可同时打开浏览器看板，结束时按终端输出的清理命令删除临时目录。

## 接入你自己的仓库与编码代理

1. 在已有首个提交的 Git 仓库根目录依次执行：
   ```sh
   dcp up
   dcp init
   dcp doctor
   dcp guide
   ```
2. 创建并认领任务、在返回的 `worktree_path` 内修改提交并合入：
   ```sh
   dcp task add --title "Document how to run tests" --paths README.md --ac "README includes the test command"
   dcp task claim --id T-1 --harness human --worktree
   ```
   进入工作树后先读 `dcp task context --id T-1`。`paths` 表示预计修改的路径。若 `dcp guide` 确认项目允许并行计划，两个任务可以在各自的工作树里修改同一文件，普通认领无需额外操作。实际占用以当前回执为准，受保护路径仍须授权。合入时遇到等待就跟踪原操作，遇到内容冲突由提交者整合双方改动，复测后重新提交。[路径协调说明](../guides/path-coordination.md)

   合入（`dcp land --wait`）成功后，按 `dcp init` 回执中的 `default_branch` 与 `project_id`，在主检出目录执行 `git pull --ff-only dcp-local <DEFAULT_BRANCH>` 同步代码，并用 `dcp worktree gc --project <PROJECT_ID> --apply` 清理符合条件的临时工作树（成功 `dcp land` 会在工作树 Git admin 目录写入 `dcp-landed.json`，默认 10 分钟宽限期后自动识别并回收干净的 squash-merged 工作树）。
3. **让你的 AI Agent 自动按 DCP 契约工作**：直接复制 [编码代理接入模板（AGENTS.md / CLAUDE.md）](../getting-started/agent-setup.md) 到你的仓库，或在看板左侧底栏点击 **Worker 指令** 复制现成提示词。

### 常见本地排错速查

- **如何停止 `dcp up` 启动的后台服务？** 查看 `~/.local/state/dcp/up.log` 或 `dcp up` 输出的 PID，发送 `kill <PID>` 即可优雅退出。
- **已有远程 `~/.config/dcp/client.toml` 或 `DCP_CONFIG` 时跑本地命令报 exit 2？** `dcp up`、`dcp init`、`backup`、`recover` 等本地数据库命令拒绝连接远程目标；若 `~/.config/dcp/client.toml` 已存在，仅执行 `unset DCP_CONFIG` 不够（CLI 仍会读取默认客户端配置）。必须将全局选项 `--db <PATH>` 放在**子命令之前**强制本地直连，例如 `dcp --db ~/.local/state/dcp/state.sqlite3 up`、`dcp --db ~/.local/state/dcp/state.sqlite3 init`、`dcp --db <DB_PATH> backup snapshots/today`、`dcp --db <DB_PATH> recover expire-leases`。
- **8780 端口被占用？** 使用 `dcp up --port 8781` 指定端口。
- **认领任务时报错缺少 `--owner`？** `codex` / `antigravity` 需在对应会话环境变量下运行；`claude-code` 自动读 `CLAUDE_CODE_SESSION_ID`；Cursor / Gemini CLI 等工具传 `--harness generic --owner <SESSION_ID>`（详见 [Agent 接入矩阵](../getting-started/agent-setup.md#2-harness-identity-and-owner-matrix)）。

![任务看板按状态分列，展示负责人、路径锁与实时进展](../assets/taskboard-preview.png)

![交互式依赖图展示任务依赖链与状态图例](../assets/dag-preview.png)

下列链接指向英文详细指南。[English documentation](../index.md)

## 入门

- [运行本地演示](../getting-started/local-demo.md)
- [接入自己的仓库（含完整排错）](../getting-started/onboard-a-repository.md)
- [接入编码代理与 AGENTS.md 模板](../getting-started/agent-setup.md)

## 核心概念

- [架构与职责边界](../concepts/architecture.md)
- [任务、依赖与租约](../concepts/tasks-and-leases.md)
- [交付、回执与结算](../concepts/delivery-and-settlement.md)
- [评审与独立验收](../concepts/acceptance.md)
- [返工策略与修复预算](../concepts/rework.md)
- [存储与保留策略](../concepts/storage.md)

## 使用指南

- [领取与交付任务](../guides/worker-workflow.md)
- [任务各阶段路径协调](../guides/path-coordination.md)
- [验证并行交付](../guides/parallel-delivery.md)
- [依赖解锁恢复与冲突处理](../guides/task-resumption.md)
- [任务板、依赖图与双语视图对照](../guides/taskboard.md)
- [接入 GitHub（Token 权限与 Webhook）](../guides/github.md)
- [跨任务协调](../guides/coordination.md)
- [用 Patrol 排查当前阻塞](../guides/patrol.md)
- [用 Compound 沉淀经验](../guides/compound.md)
- [通过路径映射配置开发领域归属（Domain Map）](../guides/domain-map.md)
- [发布前验证领域匹配（Compound Domain Rollout）](../guides/compound-domain-rollout.md)
- [度量返工耗时与质量指标](../guides/rework-metrics.md)
- [预防重复返工与效果验证](../guides/rework-prevention.md)

## 参考手册

- [CLI 命令与退出码](../reference/cli.md)
- [HTTP 接口与权限](../reference/http-api.md)
- [项目与主机配置](../reference/configuration.md)

## 运维

- [自行部署 Core](../operations/self-hosting.md)
- [备份与恢复演练](../operations/backup-and-restore.md)
- [升级、回退与异常恢复](../operations/upgrades-and-recovery.md)
- [独立发布 TaskBoard 界面包](../operations/ui-releases.md)

## 扩展

- [项目插件](../extending/plugins.md)
- [接入代理运行环境](../extending/harnesses.md)
- [阅读与维护经验卡片](../extending/solution-cards.md)

## 参与贡献

- [贡献指南](../../CONTRIBUTING.md)
- [品牌与界面规范](../contributing/brand.md)

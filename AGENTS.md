# Fribbels-Epic-7-Optimizer-plus（个人增强开发仓）项目规则

本仓库为 `fribbels/Fribbels-Epic-7-Optimizer` 的个人增强 Fork（`Fribbels-Epic-7-Optimizer-plus`），用于零侵入扩展本地控制面、stdio MCP 服务与中文配装工作流：
- `origin`：`https://github.com/Weicoz/Fribbels-Epic-7-Optimizer-plus.git`（稳定增强主干 `plus`，日常开发分支 `local-dev`，`main` 干净镜像 `upstream/main`）
- `upstream`：`https://github.com/fribbels/Fribbels-Epic-7-Optimizer.git`（官方上游 `main`）

## 核心红线

1. **零侵入上游源码**：
   - 所有扩展代码、脚本、测试与文档必须放在独立路径：`local_mcp/`、`fribbels_mcp.py`、`fribbelsctl.py`、`scripts/sync_upstream.py`、`tests_mcp/`、`AGENTS.md`、`docs/`。
   - 不得无故修改上游 Java（`backend/`）、Electron 前端（`app/`）或游戏缓存数据（`data/`），保证 `git rebase upstream/main` 始终零冲突。
2. **双远端同步与非交互 Git**：
   - 同步上游或检查新英雄/神器数据前执行：
     ```powershell
     python scripts/sync_upstream.py check
     ```
   - 上游有更新时执行 `python scripts/sync_upstream.py sync --push`（遇冲突自动 `rebase --abort` 保护工作区，同步后自动跑离线回归测试）。
   - 所有脚本内 Git 命令必须携带 `GIT_TERMINAL_PROMPT=0` 与 `GCM_INTERACTIVE=never`。
3. **只读保护用户真实存档与零硬编码**：
   - 所有路径通过环境变量配置（`FRIBBELS_SAVES_DIR`、`FRIBBELS_BACKEND_JAR`、`FRIBBELS_JAVA_BIN`、`FRIBBELS_BACKEND_URL`、`FRIBBELS_MAX_RAM_GB`、`FRIBBELS_GPU`），未配置时动态自动探测；严禁在仓库中硬编码个人路径、账号存档或凭据。
   - 写文件前必须自动生成带时间戳不可变备份；默认输出到独立 `.json` 文件，仅显式传 `allow_overwrite_autosave=True` 才允许覆盖 `autosave.json`。
   - 集成测试只能在临时目录操作副本，严禁修改用户真实存档目录。
4. **全局零冲突穿装**：
   - 任何穿装操作必须经过全局零冲突校验，绝不允许同一件装备同时装备在两名英雄身上；改动前自动保存旧 Build 并支持一键回滚。
5. **文档同步**：
   - 增改工具、协议、参数或工作流时，同步更新 `docs/project.md` 与 `docs/guide.md`。

## 验证约定

按 `weicoz-verify` 执行。

- 状态：待用户确认
- 适配器：自建（`scripts/verify.py`）
- 秒级检查：`python -m py_compile fribbels_mcp.py fribbelsctl.py local_mcp/*.py scripts/*.py`
- 快检：`python scripts/verify.py --tier quick`
- 全检：`python scripts/verify.py --tier full`（含本地桌面端验收时追加 `--local-app <安装目录>`）；阶段门与合并前各跑一次
- 验收时运行器命令带 `--base main`（如 `python scripts/verify.py --tier full --base main`），评分配置改动会被检测并汇报
- 门禁项：零侵入上游文件、MCP 子进程 9 工具握手、离线单测、15 类属性测试（`tests_mcp/test_properties.py`）、11 条形式化不变量证明（`tests_mcp/verify_invariants.py`）、真实 `backend.jar` 端到端优化与用户原存档只读校验（均已并入全检）
- 目标环境：本机 Java 8 + 替换后的 Fribbels 桌面端安装目录（只读复制用户存档到临时目录实测）
- 高风险目录：`local_mcp/service.py`、`local_mcp/backend.py`、`scripts/deploy_local_app.py`
- 禁改目录：`backend/`、`app/`、`data/`（上游源码与缓存目录，零侵入红线）
- 测试写法：离线单测使用边界 Fake 测模块公开接口；端到端实测真跑 `backend.jar` 与桌面端进程


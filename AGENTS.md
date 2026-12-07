# Fribbels-Epic-7-Optimizer（个人开发仓）项目规则

本仓库为 `fribbels/Fribbels-Epic-7-Optimizer` 的个人 Fork，用于零侵入扩展本地控制面、stdio MCP 服务与中文配装工作流：
- `origin`：`https://github.com/Weicoz/Fribbels-Epic-7-Optimizer.git`（个人开发分支 `local-dev`）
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

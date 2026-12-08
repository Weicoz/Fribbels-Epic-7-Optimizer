# Fribbels-Epic-7-Optimizer-plus 本地控制面总导航

## 目标
在完全不修改上游 Java/Electron 核心源码的前提下，为 Fribbels 第七史诗配装器（`Weicoz/Fribbels-Epic-7-Optimizer-plus`，稳定分支 `plus`，开发分支 `local-dev`，`main` 干净镜像 `upstream/main`）提供零第三方依赖（Python 3.10+ 标准库）的本地 CLI（`fribbelsctl.py`）与 stdio MCP 服务（`fribbels_mcp.py`），直接驱动原生 `backend.jar` 执行全中文查询、数据合并、精确多线程配装计算、零冲突换装/回滚、位掩码加速的强化止损与重铸优先级评估，以及上游新英雄数据无损跟进。

## 关键架构决定
- **零侵入分层**：全部代码收口于 `local_mcp/`、`fribbels_mcp.py`、`fribbelsctl.py`、`scripts/sync_upstream.py`、`tests_mcp/`、`AGENTS.md`、`docs/`，不改动上游文件。
- **原生对接 `backend.jar`**：复用已运行的桌面端后端（`http://127.0.0.1:8130`）或按需托管拉起无头 Java 8 进程，自动初始化 `setBaseStats` 与 `setArtifactStats`；默认关闭无头 GPU（可通过 `FRIBBELS_GPU=1` 开启）以保证稳定与内存可控。
- **双格式存档兼容**：自动识别完整 Fribbels 存档（`autosave.json` / `*-export.json`）与游戏实时导出 JSON（`*-live-export.json`），合并时调用原生 `/items/mergeHeroes` 保留既有英雄配置与 Builds。
- **全中文双向索引**：直接加载上游 `data/locales/zh/translation.json`、`data/cache/herodata.json` 与 `data/cache/artifactdata.json`，支持英雄名、24 种套装、6 个部位、11 种属性的中英文互查与中文结果输出。
- **不可变备份与零冲突护栏**：写盘前自动时间戳备份 + 原子写盘；默认禁止覆盖 `autosave.json`；穿装前后强制校验全局零冲突并记录回滚快照。

## 现状与模块清单
| 路径 | 职责 |
| :--- | :--- |
| [fribbels_mcp.py](../fribbels_mcp.py) | 零依赖 stdio JSON-RPC 2.0 MCP 服务入口（暴露 9 个工具） |
| [fribbelsctl.py](../fribbelsctl.py) | 配套零依赖命令行入口（与 MCP 工具一一对应） |
| [local_mcp/config.py](../local_mcp/config.py) | 环境变量与跨平台自动探测（Java 8、`backend.jar`、存档目录） |
| [local_mcp/i18n.py](../local_mcp/i18n.py) | 中英双语目录与 `setBaseStats`/`setArtifactStats` 构造器 |
| [local_mcp/augmenter.py](../local_mcp/augmenter.py) | 纯 Python 复刻 `ItemAugmenter`、重铸预测、WSS/GS、优先过滤与变换石模拟 |
| [local_mcp/backend.py](../local_mcp/backend.py) | `backend.jar` HTTP 协议客户端与无头托管生命周期管理 |
| [local_mcp/gear_rules.json](../local_mcp/gear_rules.json) | 内置回退版装备评估单一规则真源副本（v2.2，对齐 `weicoz-epic-seven` v1.2.1，未设 `E7_GEAR_RULES_PATH` 时自动回退，含 ES 锚点、11 协同簇、紫装 `+12` 黄线 `65.5`、轨道 B `+9 >=12` 速保护、K1–K8、账号阶段、30 天 `herodata_stale_days`、双表上级变换石 `rolls=1..6` 与 `min_reserve` 预留底线） |
| [local_mcp/evaluator.py](../local_mcp/evaluator.py) | 单一规则真源驱动的高速强化止损、重铸与属性变换石评估引擎（11-bit 位掩码协同簇 + 预编译 O(1) 查表 + 惰性规则缓存；同步 `+3/+6/+9/+12` 红装与 `+3/+6/+9` 紫装赌速失手后轨道 A 协同校验；标准 120 列折行 3,565 LOC，`local_mcp/` 全量 7,132 LOC，全量 1,897 件实盘评估提速 18x–42x，与 `weicoz-epic-seven/scripts/gear_eval.py` @ `af86933` 0 差异） |
| [local_mcp/service.py](../local_mcp/service.py) | 9 项核心业务编排、全局零冲突校验、备份回滚与 `herodata.json` 动态时效（默认 30 天，读自 `gear_rules.json`）/新英雄缺失提醒 |
| [local_mcp/mcp_server.py](../local_mcp/mcp_server.py) | MCP 协议握手、参数校验与表驱动工具分发 |
| [local_mcp/cli.py](../local_mcp/cli.py) | CLI 参数解析与 JSON 输出 |
| [scripts/sync_upstream.py](../scripts/sync_upstream.py) | `upstream/main` 更新检查、英雄/神器/语言变更分类与安全 rebase 同步（支持 `plus` / `local-dev` 分支） |
| [scripts/deploy_local_app.py](../scripts/deploy_local_app.py) | Java 8 编译最新 24 套装 `backend.jar`、纯 Python 流式更新本地桌面端 `app.asar` 与数据（含自动备份与回滚） |
| [scripts/verify.py](../scripts/verify.py) | `weicoz-verify` 自建验证运行器（快检/全检含属性测试+11条不变量证明+真实后端 E2E+目标桌面端验收 + 唯一结论行 + 戳记） |
| [tests_mcp/golden_cases.json](../tests_mcp/golden_cases.json) | 跨仓同步的 47 条脱敏黄金回归夹具（v2.2，支持 `E7_GOLDEN_CASES_PATH` 覆盖，校验与 `weicoz-epic-seven` 100% 零漂移） |
| [tests_mcp/test_offline.py](../tests_mcp/test_offline.py) | 离线单元测试（25 项：MCP 握手、参数校验、零冲突、备份回滚、单一真源、47 条黄金回归、v2.2 回归、赌速失手后轨道 A 协同校验、上游检测、ASAR 补丁） |
| [tests_mcp/test_properties.py](../tests_mcp/test_properties.py) | 纯标准库确定性属性测试套件（15 类属性 / 3,072+ 随机用例 + 最小反例缩减，固化全部历史 Bug 与跨引擎 0 差异） |
| [tests_mcp/verify_invariants.py](../tests_mcp/verify_invariants.py) | 形式化不变量验证与反例搜索器（INV-01..INV-11 穷举 + 确定性有界搜索，11/11 `PROVED`） |
| [tests_mcp/test_e2e_backend.py](../tests_mcp/test_e2e_backend.py) | 真实 `backend.jar` + 临时副本端到端实测 |

## 文档链接
- [使用指南与 MCP 挂载手册](guide.md)
- [隐式不变量形式化验证与审计报告](invariants_audit.md)
- [项目开发与同步规则](../AGENTS.md)

## 待办与后续演进
- 按需支持多英雄顺序配装编排（批量保护已定型 PvE/PvP 角色并生成组合方案）。
- 如上游新增第 25 种套装或新属性枚举，同步扩充 `local_mcp/i18n.py` 映射表。

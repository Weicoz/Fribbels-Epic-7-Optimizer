# Fribbels 本地控制面（CLI & MCP）使用指南

## 1. 环境要求与自动探测
- **Python**：3.10+（零第三方依赖，仅用标准库）
- **Java**：64 位 Java 8（Fribbels `backend.jar` 原生要求）。未在 `PATH` 中时，程序会自动探测 `JAVA_HOME`、`~/.jdks/`（优先匹配 Java 8）及系统常见 JDK 目录。
- **可选环境变量**（未设置时全部自动探测，无需手写路径）：
  - `FRIBBELS_JAVA_BIN`：指定 `java` / `java.exe` 绝对路径
  - `FRIBBELS_BACKEND_JAR`：指定 `backend.jar` 路径（默认优先仓库内 `data/jar/backend.jar`）
  - `FRIBBELS_INSTALL_DIR`：指定已安装的 Fribbels 目录（备用探测 `data/jar/backend.jar`）
  - `FRIBBELS_SAVES_DIR`：指定存档目录（Windows 自动通过用户 Documents 注册表定位 `<Documents>/FribbelsOptimizerSaves`）
  - `FRIBBELS_BACKEND_URL`：后端地址（默认 `http://127.0.0.1:8130`）
  - `FRIBBELS_MAX_RAM_GB`：托管拉起无头后端时的最大堆内存 GB（默认 `4`）
  - `FRIBBELS_GPU`：是否开启 OpenCL GPU 加速（默认 `0` 关闭，设 `1` 开启）
  - `E7_GEAR_RULES_PATH`：指定外部单一规则真源 `gear_rules.json` 路径（未设置时自动回退仓库内置副本 `local_mcp/gear_rules.json`，评估 `summary.rules_source` 会显式标注 `"env"` 或 `"bundled"`）
  - `E7_GOLDEN_CASES_PATH`：测试时可选覆盖黄金回归夹具 `golden_cases.json` 路径（默认使用 `tests_mcp/golden_cases.json`）

> 如果你已经打开了 Fribbels 桌面客户端，MCP/CLI 会自动复用正在运行的 `localhost:8130` 后端，且退出时不会关闭你的桌面端。

## 2. 挂载为 Orca Bot / Agent MCP 工具

### 启动命令
```powershell
python <repo_path>\fribbels_mcp.py
```

### Orca Bot 挂载示例（`orca bot tools add`）
```powershell
orca bot tools add fribbels --command python --args "<repo_path>\fribbels_mcp.py"
```
> 若需显式指定 Python 解释器或环境变量，可将 `--command` 改为对应 `python.exe` 路径，并通过 `--env FRIBBELS_MAX_RAM_GB=6` 传递配置。

### 暴露的 9 个 MCP 工具
| 工具名 | 说明 |
| :--- | :--- |
| `fribbels_status` | 查看 `backend.jar` 运行状态（可传 `auto_start: true` 按需拉起）、Java 环境、存档路径、已加载英雄与装备数，以及 `herodata.json` 时效（默认 30 天，读自 `gear_rules.json`）与新英雄缺失提醒 |
| `fribbels_backup_save` | 对指定存档或当前 `autosave.json` 生成不可变带时间戳备份并返回 SHA-256 |
| `fribbels_load_and_merge` | 加载完整存档或实时导出 JSON，或按原生协议合并新实时导出（保留已有英雄 Builds 与配置），支持导出到独立 `.json` |
| `fribbels_query_heroes` | 按中英文名、星级、属性、职业、穿戴状态与各项最低属性查询英雄 |
| `fribbels_query_items` | 按中英文套装、部位、品质、主副属性、等级、强化、速度、GS、穿戴/锁定/可重铸状态查询与统计装备 |
| `fribbels_optimize` | 调用原生 `backend.jar` 执行精确配装优化（套装、属性上下限、85→90 重铸模拟、变换石、保护 PvE 角色、排除指定装备，返回 Top N 与前后属性差值） |
| `fribbels_apply_build` | 改动前自动保存 Build，严格全局零冲突穿装（默认禁止抢其他英雄装备，显式 `allow_steal: true` 且非保护角色才可拆取），支持一键回滚与独立导出 |
| `fribbels_eval_enhance` | v2.2 通用自适应强化止损与重铸评估（统一 ES 锚点与平值换算、11 协同簇、解倒挂轨道 B、精确 K1–K8 与 K8 +15 保底、Lv88 单固拦截、双表变换石与禁洗速度/净收益门槛、`AccountProfile` 动态练度/Top-5 部位速线/稀缺套保护、未知新套装防误杀与 `Lv90` 重铸 ES/`+15` 淘汰审计） |
| `fribbels_upstream` | 调用 `scripts/sync_upstream.py` 检查 `upstream/main` 新提交、英雄/神器/语言数据变更及与 `local-dev` 的冲突风险 |

## 3. CLI（`fribbelsctl.py`）常用示例

```powershell
# 1) 查看状态（并自动拉起无头后端）
python fribbelsctl.py status --auto-start

# 2) 给当前 autosave 创建不可变备份
python fribbelsctl.py backup --label pre-regear

# 3) 加载存档并合并最新实时导出，输出到独立文件（不覆盖 autosave.json）
python fribbelsctl.py load --save <saves_dir>/autosave.json --merge <saves_dir>/live-export.json --hero-filter fivestar --output <saves_dir>/merged.json

# 4) 中文查询英雄与装备
python fribbelsctl.py heroes --query "新月露娜" --reforge
python fribbelsctl.py items --set "速度套" --gear "鞋子" --main "速度" --min-gs 60 --sort-by spd

# 5) 执行原生精确配装优化（保护 PvE 角色，85->90 重铸模拟）
python fribbelsctl.py optimize "新月露娜" --sets "速度套,免疫套" --limits "{\"spd_min\":270,\"hp_min\":14000}" --exclude-heroes "布里克,塔玛林尔" --sort-by spd --top-n 5

# 6) 零冲突穿装、导出与回滚
python fribbelsctl.py apply-build --action apply --hero "新月露娜" --items "id1,id2,id3,id4,id5,id6" --build-name "2026高速方案" --output <saves_dir>/new-plan.json
python fribbelsctl.py apply-build --action rollback --hero "新月露娜"

# 7) 强化止损（常规+赌速双轨）与 Lv85+15 重铸优先级评估（可离线直接传 --save）
python fribbelsctl.py eval-enhance --save <saves_dir>/live-export.json --top-n 15

# 8) 检查上游新英雄与数据更新
python fribbelsctl.py upstream
```

## 4. 强化止损与重铸评估口径（`fribbels_eval_enhance`，v2.2 通用自适应版）

- **统一 ES 口径、单一规则真源与 Origin 修正（与 `weicoz-epic-seven/scripts/gear_eval.py` 0.0 漂移）**：全部阈值、11 协同簇、轨道 B 速度线、K1–K8、账号阶段预设、30 天 `herodata_stale_days` 与双表上级变换石区间均由 `load_gear_rules()` 动态加载（优先入参 / `E7_GEAR_RULES_PATH`，未设时回退内置 `local_mcp/gear_rules.json`），并在 `summary` 显式回报 `rules_source`（`"env"` / `"bundled"`）、`rule_version`（`2.2`）、`game_baseline` 与 `last_verified`。主属性强化 ES 锚点统一为 `Lv70 (3/6/9/12.5/16/20)`、`Lv78 (3.5/7/10.5/14/18/22.5)`、`Lv85 (4/8/12/16/20/25)`、`Lv88 (4.5/8.5/13/17.5/21.5/26.5)`、`Lv90 (4.5/9/13.5/18/22.5/27.5)`，平值副词条统一按固攻 `÷11`、固血 `÷56`、固防 `÷6` 折算；Origin `esh1_*`（raw Lv56、满强主属达 Lv78 档）自动按 `Lv78` 评估。
- **品质优先与全阶段低等级拦截**：蓝/绿/白装直接止损；`<=Lv84` 拦截覆盖 `0 <= enh < 15`（高跳赌速轨除外），且 `+15` 旧等级淘汰边界统一覆盖 `<=Lv84`（消除 Lv81–84 审计黑洞）；品质判断严格优先于等级（`Lv88` 紫装套用紫装阈值）。
- **11 协同词条簇、右三主属兼容与单固定值全覆盖拦截**：补全 `{爆伤%,攻%,血%,速}`、`{防%,血%,暴%,爆伤%,速}`、`{攻%,血%,命中%,速}`、`{攻%,血%,防%,抗性%,速}` 等共 11 组同向协同簇并严格校验右三件主属兼容；单固定值 `Lv85+` 红装（含 `Lv88/90`）按阶段分流（`+0` 严控 3 条同向且 `ES ≥ 28.0` / `Lv88+ ≥ 31.0`；`+3~+12` 仅拦截固定值吸收跳数 `rolls ≥ 2` 或未达绿/黄+K1–K8 的胚子，保护 0 跳固定值优质半成品）；拦截 `+0` 及赌速失手后的 `+3/+6/+9/+12` 无固定值四不像红装（保护 3 协同+1 杂词条、稀缺/未知套与 K1–K8）与 `+0` / `+3/+6/+9` 非赌速紫装（须 `0 固定值` + 3 条同向，保护稀缺/未知套、K1–K8 与紫装 `+9 ≥ 10` 速半成品）；`+0` 速度主属鞋与纯辅助四件套不一票否决，仅 `+6` 起命/抗双向均跳点（`rolls ≥ 2`）触发分叉止损。
- **双轨止损线（解倒挂 + `+9 >=12` 速保护 + I11/I13 修复）**：
  - **轨道 A（估算 ES）**：85 红 `+0 ≥ 26`（稀缺/高价值套/速度鞋放宽至 `25`，无协同普通套 `28`）、`+3 ≥ 38 / <35止`、`+6 ≥ 49 / <45止`、`+9 ≥ 60 / <56止`、`+12 ≥ 71 / <67止`；85 紫 `22 / 32 / 43 / 54 / 66(黄65.5)`；88 红 `29(黄27，单固+0 ≥ 31) / 40(37) / 52(48) / 64(60) / 76(72)`；`+0` 零固值无协同稀缺套需 `ES ≥ y_scar` 方入人工观察（修复低分协同反转）。
  - **轨道 B（赌速）**：鞋子全套永不进轨道 B；武/头全套 `≥3 速`（红武/头双固定值需 `≥4 速`）；衣/链/戒以 `≥4 速` 为主，`3 速` 仅限红装「`≤1` 固值且 `ES ≥ 28.0`」统一口径消除速度套倒挂；右三件固定主属仅 4 速起、`+3` 不跳速即止，`+9 ≥ 11` 或 `+12 ≥ 13` 直接拉满并重铸；全非鞋紫装（衣/链/戒）`+9` 与 `+12` 均按 `≥12 速` 保护，避免 `12` 速紫项链差 1 跳即 `16–18` 速被误杀。
- **副词条转换石（Greater Mod Gem）v2.2 双表基准、`min_reserve` 与 `mod_candidates_top`**：内建 `rolls=1..6` 双表（Lv90/重铸视角用 `reforged_greater_ranges`，Lv88/未重铸 Lv85 用 `unreforged_greater_ranges`，均值 `0.50`），支持 `gem_inventory` 与 `min_reserve` 库存预留底线（速度默认保留 3 颗、核心词条默认保留 2 颗），严守部位禁区（武器禁防/防%、衣服禁攻/攻%）、主/副词条唯一性、禁洗入/洗出速度、尊重套装核心属性（如命中套不洗命中、抗性套不洗抗性）、已转换槽位（`modified=True`）单槽锁定，以及净收益门槛（`effective_gs_gain >= 4.0` 且 `net_total_gs_delta >= -2.0`，已改装重洗需 `>= 3.0`）；止损装、旧装（`<=Lv84`）与紫装 `+0` 一律 `recommended=False, high_mod_potential=False`；输出 `mod_candidates_top`（自动过滤止损装）并在单件结果附带 `mod_advice` 字段；边缘 `+15` 若属高变换潜能且 `post_mod_reforged_es >= reforge_min_es` 将自动免于误淘汰，其余已穿戴旧 `+15` 标注「零占格保留不拆卖」、无主 `+15` 标注「优先梯次下放零占格衣架」。
- **跨仓 47 条黄金回归夹具**：`tests_mcp/golden_cases.json` 与 `weicoz-epic-seven` 同源字节级同步（支持 `E7_GOLDEN_CASES_PATH` 覆盖），在离线测试中校验全部 47 条核心/边界/v2.2 双表变换石/Lv88 单固/Lv85+15 场景 0 漂移。
- **精确 K1–K8 跨界保底与重铸/`+15` 淘汰判定**：K1（必暴核）至 K7（输出套全肉）均采用精确零冲突原型条件 + 黄灯分（稀缺套同步享 `scarce_tol=1.0` 宽容）+ 核心单条阈值（`+6 ≥ 12% / +9 ≥ 16% / +12 ≥ 20%`）；仅 K8 单条极值（`+6/+9` ≥28%/24%爆伤/18%暴/16速；`+12/+15` ≥32%/28%爆伤/22%暴/17速）可无视黄灯分并在 `+15` 淘汰审计中硬保底。`Lv85+15` 重铸榜与 `+15` 淘汰审计统一按 Lv90 重铸预期 ES（默认 `<80`，随账号阶段自动在 `74/80/84` 切换）与高速硬保护（当前 `≥12` 速或重铸达各部位动态保护速线）判定，`is_locked()` 同时识别 `locked` 与实时导出键 `l: true`，严禁淘汰已锁装备；`include_equipped=False` 时 `locked_items_count` / `esh1_lv78_corrected_count` 仅统计实际扫描件（同时在 `summary` 提供 `total_*` 全库统计）。
- **动态 `AccountProfile` 自适应与版本元信息**：批量评估自动按全号 `Lv85+15` GS 中位与 `Lv90` 件数划档 `early / mid_late / endgame`，按各部位 Top-5 速度动态调整速度保护线，按实时 `set_counts / slot_set_counts` 动态区分稀缺（`<30` 或部位 `<=2`，享黄线 `1.0` 分宽容与人工复核降级）、常规与富余（`>=100`，刷齐自动收紧）套装；遇到官方新版本未知套装 ID 默认按稀缺套保护绝不误杀并提示同步上游；`summary` 输出 `rule_version`（`2.2`）、`game_baseline`、`account_profile`、`unknown_sets_detected` 与 `herodata_stale` 提醒。

## 5. 上游跟进与同步流程

```powershell
# 仅检查（不改工作区）
python scripts/sync_upstream.py check
python scripts/sync_upstream.py check --json

# 安全同步（自动 rebase 到 upstream/main，冲突自动中止回退，重跑离线测试后可选推送）
python scripts/sync_upstream.py sync
python scripts/sync_upstream.py sync --push
```

## 6. 升级替换本地桌面版（含 24 套装编译与一键回滚）

若本机已安装官方 Fribbels 桌面版（例如旧版 1.10.0），可用零依赖脚本先自动备份，再编译最新 24 套装 `backend.jar`、流式更新 `resources/app.asar`（含 `global.TEST = true` 本地缓存模式与 2026 新套装 UI）并同步 `data/cache`、`data/locales`、`data/cachedimages`（保留原 `data/py` 扫包环境且不触碰用户存档）：

```powershell
# 仅编译最新 24 套装 backend.jar 到 local_mcp/build/backend.jar（gitignored，零侵入上游）
python scripts/deploy_local_app.py build-jar

# 自动备份并升级本地 Fribbels 桌面端安装目录
python scripts/deploy_local_app.py deploy --target <本地Fribbels安装目录>

# 如需回退到升级前版本
python scripts/deploy_local_app.py rollback --target <本地Fribbels安装目录> --backup <备份目录>
```

## 7. 自动化测试与 `weicoz-verify` 验收

```powershell
# 快检（语法、零侵入、离线单测、MCP 子进程握手）
python scripts/verify.py --tier quick

# 全检（含 15 类属性测试、11 条形式化不变量证明、真实 backend.jar 端到端优化与原存档只读校验）
python scripts/verify.py --tier full

# 单独运行属性测试与形式化不变量证明
python -m unittest tests_mcp.test_properties -v
python tests_mcp/verify_invariants.py --trials 2000

# 全检 + 本地桌面端目标环境真实启动验收
python scripts/verify.py --tier full --local-app <本地Fribbels安装目录>
```

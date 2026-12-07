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
| `fribbels_status` | 查看 `backend.jar` 运行状态（可传 `auto_start: true` 按需拉起）、Java 环境、存档路径、已加载英雄与装备数，以及 `herodata.json` 90 天时效与新英雄缺失提醒 |
| `fribbels_backup_save` | 对指定存档或当前 `autosave.json` 生成不可变带时间戳备份并返回 SHA-256 |
| `fribbels_load_and_merge` | 加载完整存档或实时导出 JSON，或按原生协议合并新实时导出（保留已有英雄 Builds 与配置），支持导出到独立 `.json` |
| `fribbels_query_heroes` | 按中英文名、星级、属性、职业、穿戴状态与各项最低属性查询英雄 |
| `fribbels_query_items` | 按中英文套装、部位、品质、主副属性、等级、强化、速度、GS、穿戴/锁定/可重铸状态查询与统计装备 |
| `fribbels_optimize` | 调用原生 `backend.jar` 执行精确配装优化（套装、属性上下限、85→90 重铸模拟、变换石、保护 PvE 角色、排除指定装备，返回 Top N 与前后属性差值） |
| `fribbels_apply_build` | 改动前自动保存 Build，严格全局零冲突穿装（默认禁止抢其他英雄装备，显式 `allow_steal: true` 且非保护角色才可拆取），支持一键回滚与独立导出 |
| `fribbels_eval_enhance` | `+0~+12` 游戏内估算 ES 常规高分轨 + 赌速轨 + K1–K8 跨界保底评估（含 Origin `esh1_*` Lv78 修正与全 24 套装协同校验），以及过滤低分装后的 `Lv85+15` 优先重铸清单 |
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

## 4. 强化止损与重铸评估口径（`fribbels_eval_enhance`）

- **统一 ES 口径与 Origin 修正**：评估引擎按 `level`（70/78/85/88/90）与 `enhance` 估算游戏内 Equipment Score（ES），与 Fribbels GS 明确分列；若 `code` 以 `esh1_` 开头且 `level == 56`、主属符合 Lv78 满强数值（40 速 / 60% 主属 / 475 攻 / 285 防 / 2565 血 / 55% 暴 / 65% 爆伤），自动修正按真实 `Lv78` 评估。
- **品质优先与低等级前置拦截**：蓝/绿/白装（`Rare`/`Good`/`Normal`）直接止损；`<=Lv84` 装备绝不进入 Lv85 常规高分榜，仅 `+0` 4 速红/紫非鞋胚子可走赌速轨；品质判断严格优先于等级（`Lv88` 紫装套用紫装阈值，不误套 88 红阈值）。
- **套装协同与 24 套装支持**：覆盖全力套（`FervorSet`）、弱化套（`WeakeningSet`）、逆转套（`ReversalSet`）、反制套（`RiposteSet`）、复仇套（`RevengeSet`）、夹攻套（`UnitySet`）等全部 24 套；拦截激流套血%/防%主属、攻击/毁灭/穿透/全力套命%/抗%主属；`+0` 速度主属鞋与纯辅助 `血%+防%+命%+抗%` 不一票否决，仅 `+6` 起命中与抗性双向均跳点（`rolls >= 2`）才触发分叉止损；85 红装单固定值须其余 3 条同向协同且 `+0` 达 ES ≥ 28，双固定值无赌速直接止损。
- **双轨止损线**：
  - **轨道 A（估算 ES）**：85 红 `+0 ≥ 26`（免疫/激流/穿透/速度鞋放宽至 `25`，无协同普通套 `28`）、`+3 ≥ 38 / <35止`、`+6 ≥ 49 / <45止`、`+9 ≥ 60 / <56止`、`+12 ≥ 71 / <67止`；85 紫 `22 / 32 / 43 / 54 / 66`；88 红 `29 / 40 / 52 / 64 / 76`。
  - **轨道 B（赌速）**：鞋子永远不进入赌速轨；85 速度套红 `3/6/8/10/12`；85 非速度红 `4(武头3)/7/10/12/14`；85 紫武/头 `3/6/9/12`，其余部位 `4/7/11/14`；右三件固定主属仅 4 速起、`+3` 不跳速即止，`+9 ≥ 11` 或 `+12 ≥ 13` 直接拉满并重铸。
- **K1–K8 跨界保底与重铸门槛**：K1–K7 需同时满足轨道 A 黄灯分（85 红 `+6 ≥ 45 / +9 ≥ 56 / +12 ≥ 67`）、套装×主属兼容及抬高后的核心词条线（`+9 ≥ 16% / +12 ≥ 20%`）；仅 K8 单条极值（≥28% / 24% 爆伤 / 18% 暴 / 16 速）可无视黄灯分保底。`Lv85+15` 重铸榜过滤 `GS < 55` 且速度 `< 13` 的低分普通装。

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

# 全检（含真实 backend.jar 端到端优化与原存档只读校验）
python scripts/verify.py --tier full

# 全检 + 本地桌面端目标环境真实启动验收
python scripts/verify.py --tier full --local-app <本地Fribbels安装目录>
```

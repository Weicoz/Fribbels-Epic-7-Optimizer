# Fribbels-Epic-7-Optimizer-plus 隐式不变量形式化验证与审计报告（INV-01–INV-11）

- **审计日期**：`2026-12-08`
- **基线版本**：`v1.10.0-plus.1`（上游基线 `fribbels/Fribbels-Epic-7-Optimizer` `v1.10.0` / `02762be`；装备规则单一真源 `gear_rules.json` `v2.2` 对齐 `weicoz-skills` `weicoz-epic-seven` `v1.2.1` / `8c80309`）
- **验证脚本**：[tests_mcp/verify_invariants.py](../tests_mcp/verify_invariants.py)（纯 Python 3.10+ 标准库，0 外部依赖）
- **默认验证参数**：`seed=20261208`，`trials=2000`，实盘样本 `1,897` 件（`2026-12-08-live-export.json`），总耗时 **`7.47s`**

## 1. 不变量总览矩阵（11/11 `PROVED`）

| ID | 不变量 | 证明/搜索方法 | 覆盖规模 | 耗时 | 结论 |
| :--- | :--- | :--- | ---: | ---: | :---: |
| **INV-01** | 装备评分单调性（GS & ES Monotonicity） | 代数正权校验 + 11词条×7等级×6阶段×15边界穷举 + 2,000 组随机多副词条 | 14,060 | 287.7 ms | `PROVED` |
| **INV-02** | 速度 +1 非退化性（Speed+1 Non-Degradation） | 全槽位×品质×等级×阶段×临界速度(1..17) 对抗穷举 + 2,000 组随机样本 | 14,240 | 758.6 ms | `PROVED` |
| **INV-03** | 重铸非退化性及增量表一致（Reforge Non-Degradation） | 全 11 词条×1..6 跳（66 项）与 `augmenter._reforge_delta` 穷举对齐 + 2,000 组随机重铸样本 | 2,066 | 75.3 ms | `PROVED` |
| **INV-04** | 变换石结构合法性与净收益门槛（Mod Gem Soundness） | 全 6 部位×rolls 1..6 边界穷举 + 2,000 组随机样本（唯一性、部位禁区、禁洗速度、套装核心保护、净收益门槛） | 2,212 | 120.3 ms | `PROVED` |
| **INV-05** | 止损与变换石潜能严格互斥（Stop-Loss / Mod-Potential Exclusion） | 2,000 组随机样本 + 1,897 件实盘全量 + 批量推荐榜交集检查 | 4,274 | 174.9 ms | `PROVED` |
| **INV-06** | 全局零装备冲突不变量（Global Zero-Conflict） | 300 步随机状态机序列（apply/steal/protected/rejected/unequip/rollback）+ 独立双检 + 故障注入验证 | 301 | 2,062.6 ms | `PROVED` |
| **INV-07** | 换装回滚严格可逆性（Apply → Rollback Exact Reversibility） | 150 组随机含抢装场景 `apply(allow_steal=True) -> rollback`，逐英雄装备槽与装备归属全等校验 | 150 | 3,217.1 ms | `PROVED` |
| **INV-08** | 备份 SHA-256 不可变性与防覆盖（Backup SHA-256 Immutability） | 连续 20 次高频 `backup_save` 碰撞测试，核验唯一路径、SHA-256 严格一致与源文件零改动 | 20 | 154.7 ms | `PROVED` |
| **INV-09** | `autosave.json` 写保护不变量（Autosave Guard） | `load_and_merge` / `apply_build(export/apply)` 未显式授权拒写校验与 SHA-256 零变动验证 | 9 | 109.4 ms | `PROVED` |
| **INV-10** | 增强幂等性与锁字段等价（Augment Idempotency & Lock Equivalence） | 2,000 组随机 `augment_item(augment_item(x))` 幂等验证 + 19 组 `l`/`locked` 全组合等价验证 | 2,019 | 244.2 ms | `PROVED` |
| **INV-11** | 跨引擎零漂移（Cross-Engine Zero Drift） | 47 条 `golden_cases.json` + 500 组随机样本 + 1,897 件实盘与 `weicoz-epic-seven/scripts/gear_eval.py` 逐字段比对 | 2,444 | 205.4 ms | `PROVED` |

## 2. 本轮形式化审计与属性测试挖出并闭环的真实缺陷（7 项）

所有发现的反例均已定位根因、在源码中修复，并经 `verify_invariants.py`、`test_properties.py` 与 `test_offline.py` 回归证明为 `PROVED`：

1. **Origin Lv78 纠偏阈值漂移（`local_mcp/augmenter.py` vs `evaluator.py` / `gear_eval.py`）**：
   - **最小反例**：`code="esh1_x", level=56, main={"type": "CriticalHitChancePercent", "value": 50}`（以及 `CriticalHitDamagePercent=60`、`Health=2450`）。
   - **根因**：`augmenter.resolve_effective_level` 原采用严格等值匹配（`55/65/2565`），而评估引擎按 `>= 50 / >= 60 / >= 2450` 纠偏。
   - **修复**：统一 `augmenter.ORIGIN_LV78_MAIN_SIGNATURES` 与 `>=` 阈值判定，消除跨模块分裂。
2. **双锁字段冲突解析不一致（`local_mcp/augmenter.py` vs `is_locked`）**：
   - **最小反例**：`{"locked": False, "l": True}`。
   - **根因**：`augment_items` 仅在 `locked is None` 时回退读取 `l`，导致同时携带 `locked=False, l=True` 时 `augment_item` 输出 `locked=False`，与 `evaluator.is_locked` 的并集语义冲突。
   - **修复**：`augment_items` 改为 `_parse_bool_flag(locked) or _parse_bool_flag(l)`，INV-10 复测 `PROVED`。
3. **`+0` 稀缺套 Step 11 低分无协同反转（对齐 `weicoz-skills` `e0e78af` I13/I8-1）**：
   - **根因**：`+0` 零固值无协同稀缺套未校验 `es >= y_scar`，极低分无协同装反而落入 `⚠️` 观察，高于同分协同装的 `❌` 止损。
   - **修复**：在 `_evaluate_piece_parsed` 与 `evaluate_enhance_and_reforge` 补齐 `scarcity == "scarce" and es >= k_y` 门禁（未知新套装继续无条件保护），同时同步 `gear_rules.json` 的 `heroic.yellow["12"] = 65.5`（消除 I11 紫装 `+9 -> +12` 取整悬崖）与 `mod_gem.min_reserve`。
4. **已改装槽位候选截断漂移（P14 属性缩减器 14 步自动捕获）**：
   - **最小反例**：`enhance=9, Boots, main=AttackPercent, subs=[CD=1, CR=3(modified=True)]`。
   - **根因**：当 `avail & tgt_cm` 仅剩 `src_bit` 且因 `exp_val <= src_val` 被跳过时，快路径未继续回退考察 `avail & ~tgt_cm`。
   - **修复**：合并遍历 `_AVAIL_ORDER[in_c] + _AVAIL_ORDER[avail & ~tgt_cm]` 并在已命中簇内候选后提前 `break`，与 `gear_eval.py` 完全一致。
5. **变换石 `other_eff_gs` 浮点减法 0.1 ULP 漂移（INV-11 实盘 1,897 件捕获 2 件）**：
   - **最小反例**：实盘 ID `6067203052`、`10103142327`（`effective_gs_gain` 差 `0.1`：`8.6` vs `8.5`）。
   - **根因**：`nf_gs_raw - src_raw_gs` 减法捷径在 `.x5` 处引入 1 ULP 浮点舍入偏差。
   - **修复**：改为直接前向求和 `sum(r[5] for r in subs_info if r[0] != idx and (r[3] & m_other))`，1,897 件实盘达到 **0 差异**。
6. **旧 `+15` 零占格衣架文案与 `min_reserve` 对齐（`weicoz-skills` `8c80309` v1.2.1）**：
   - **修复**：同步 `+15` 止损提示区分已穿戴零占格保留与无主梯次下放，并补全 `recommend_mod_gem` / `recommend_mod_candidates` 的 `gem_inventory` / `min_reserve` 库存预留保护。
7. **变换石候选同分平局遍历顺序漂移（INV-11 `--trials 1000` 最小缩减捕获）**：
   - **最小反例**：`Lv85+15, DestructionSet, Helmet, subs=[Attack=1, Speed=1, HealthPercent=27(modified=True), Defense=1]`（`rolls=5` 下 `CriticalHitDamagePercent` 与 `AttackPercent` 有效/总 GS 完全同分）。
   - **根因**：`local_mcp/evaluator.py` 固定按 `_MOD_TARGET_ORDER` 遍历，未优先沿用 `gear_rules.json` 当前协同簇 `c["stats"]` 声明顺序。
   - **修复**：预编译 `cm_order` 并在簇内候选按 `c["stats"]` 顺序遍历，使 `--trials 1000` 与 `--trials 2000` 下 INV-11 均 100% `PROVED`。

## 3. 形式化定义与验证边界说明

- **INV-01**：$\forall g, i \in \text{subs}(g),\ \text{GS}(g[v_i \leftarrow v_i + 1]) \ge \text{GS}(g) \land \text{ES}(g[v_i \leftarrow v_i + 1]) \ge \text{ES}(g)$。
- **INV-02**：定义档位全序 $\text{rank}(❌)=0 < \text{rank}(⚠️)=1 < \text{rank}(💎)=2 < \text{rank}(✅)=3 < \text{rank}(🔥)=4$；$\forall g$ 含速度副词条，$\text{rank}(\text{eval}(g[\text{spd} \leftarrow \text{spd}+1])) \ge \text{rank}(\text{eval}(g))$。
- **INV-03**：$\forall g \in \text{Lv85+15}(\text{reforgeable})$，$\text{ref\_gs}(g) \ge \text{gs}(g) \land \text{ref\_es}(g) \ge \text{es}(g) \land \text{ref\_spd}(g) \ge \text{spd}(g)$，且 11 词条 × 1..6 跳重铸增量与 `augmenter._reforge_delta` 逐项一致。
- **INV-04**：若 `recommend_mod_gem(g)["recommended"] == True`，则 `target_stat != main.type`、`target_stat` 不与未替换副词条重复、武器不含 `Defense*`、盔甲不含 `Attack*`、`source_stat != "Speed"`、未命中套装保护词条，且新换满足 `net_total_gs_delta >= -2.0` 与 `effective_gs_gain >= 4.0`，重洗满足 `net_total_gs_delta >= +3.0`。
- **INV-05**：$\forall g,\ \text{verdict}(g).\text{startswith}("❌") \implies \neg\text{mod.recommended} \land \neg\text{mod.high\_mod\_potential}$。
- **INV-06 / INV-07**：对任意合法换装/抢装/受保护角色/卸装/回滚操作序列，全局任意两英雄所持装备 ID 集合两两不交；对任意初始状态 $S$，执行 `apply` 后立即 `rollback` 必得 $S' = S$。
- **INV-08 / INV-09**：备份文件 SHA-256 严格等于源文件且高频连续调用永不覆写旧备份；未显式传入 `allow_overwrite_autosave=True` 时任何写盘入口对 `autosave.json` 必抛 `ValueError` 且原文件 SHA-256 零变动。
- **INV-10 / INV-11**：`augment_item` 严格幂等；跨引擎在全部 47 条黄金夹具 + 500 组随机样本 + 1,897 件实盘上核心 17 项字段 0 漂移。

## 4. 复现命令

```powershell
# 运行全部 11 条形式化不变量证明（退出码 0 当且仅当全部 PROVED）
python tests_mcp/verify_invariants.py --trials 2000

# 输出结构化 JSON 审计结果
python tests_mcp/verify_invariants.py --trials 2000 --json

# 运行 15 类历史 Bug 属性测试（纯标准库，含最小反例缩减）
python -m unittest tests_mcp.test_properties -v
```

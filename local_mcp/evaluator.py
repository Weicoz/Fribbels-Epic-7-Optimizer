"""Gear enhancement stop-loss (in-game ES Track A + speed-chase Track B + K1-K8) & Lv85+15 reforge evaluator.

Aligned with v2.1 golden rules & `weicoz-epic-seven/scripts/gear_eval.py`, featuring:
- Unified level-calibrated in-game ES anchors (Lv70/78/85/88/90) & flat substat GS conversion
- Complete 11 cohesive substat clusters with right-side main stat compatibility
- Stage-split single-flat Lv85 Epic check (+0 strict 28.0 & 3-cohesive; +3~+12 checks flat rolls & green/K1-K8)
- Strict Heroic +0 (0-flat + 3-cohesive + ES>=22) & 0-flat four-uncohesive +0 Epic gates
- Unified Track B speed-chasing (no SpeedSet 3-speed inversion, Boots strictly excluded)
- Exact K1-K8 cross-track safety nets
- Dynamic `AccountProfile` calibration (early / mid_late / endgame, Top-5 slot speed lines,
  real-time scarce / normal / abundant set tiering) & future-patch unknown-set protection
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import Counter
from typing import Any

from local_mcp.augmenter import (
    augment_item,
    is_reforgeable,
    is_reforgeable_now,
    resolve_effective_level,
)
from local_mcp.i18n import GameCatalog

RULE_VERSION = "2.1"
GAME_BASELINE = "Origin-2026.12"
HERODATA_STALE_DAYS = 90

# Average substat score gained per roll (~6.0 on Lv85, ~6.8 on Lv88)
AVG_GS_PER_ROLL_85 = 6.0
AVG_GS_PER_ROLL_88 = 6.8

# Unified substat GS / ES conversion weights (exact parity with gear_eval.py)
FLAT_ATK_DIVISOR = 11.0
FLAT_HP_DIVISOR = 56.0
FLAT_DEF_DIVISOR = 6.0
CR_WEIGHT = 1.6
CD_WEIGHT = 1.14
SPD_WEIGHT = 2.0

# Level-calibrated main-stat ES anchors at (+0, +3, +6, +9, +12, +15)
LEVEL_ES_BONUS_ANCHORS: dict[int, tuple[float, float, float, float, float, float]] = {
    70: (3.0, 6.0, 9.0, 12.5, 16.0, 20.0),
    78: (3.5, 7.0, 10.5, 14.0, 18.0, 22.5),
    85: (4.0, 8.0, 12.0, 16.0, 20.0, 25.0),
    88: (4.5, 8.5, 13.0, 17.5, 21.5, 26.5),
    90: (4.5, 9.0, 13.5, 18.0, 22.5, 27.5),
}

FLAT_STATS: set[str] = {"Attack", "Defense", "Health"}
PERCENT_CORE_STATS: set[str] = {
    "AttackPercent",
    "DefensePercent",
    "HealthPercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
}
PERCENT_MAIN_STATS: set[str] = {
    "AttackPercent",
    "HealthPercent",
    "DefensePercent",
    "CriticalHitChancePercent",
    "CriticalHitDamagePercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
}

NON_BOOTS_SLOTS: tuple[str, ...] = ("Weapon", "Helmet", "Armor", "Necklace", "Ring")
ALL_SLOTS: tuple[str, ...] = ("Weapon", "Helmet", "Armor", "Necklace", "Ring", "Boots")

# Full 24-set classification (including Fervor, Weakening, Reversal, Riposte, Revenge, Unity)
SET_EVAL_CATEGORY: dict[str, str] = {
    "SpeedSet": "全能高速",
    "ImmunitySet": "全能高价值",
    "WarfareSet": "先手开战",
    "AttackSet": "纯输出",
    "DestructionSet": "纯输出",
    "PenetrationSet": "高价值输出",
    "TorrentSet": "高价值输出",
    "FervorSet": "输出/全力",
    "RageSet": "异常爆发输出",
    "CriticalSet": "常规输出",
    "PursuitSet": "追击输出",
    "HealthSet": "常规坦辅",
    "DefenseSet": "常规坦辅",
    "ProtectionSet": "护盾坦辅",
    "CounterSet": "战士反击",
    "LifestealSet": "战士续航",
    "InjurySet": "战士重伤",
    "ReversalSet": "逆转反打",
    "RiposteSet": "反制战士",
    "RevengeSet": "复仇坦战",
    "HitSet": "常规命中",
    "ResistSet": "常规抗性",
    "WeakeningSet": "弱化控制",
    "UnitySet": "夹攻功能",
}
KNOWN_SETS: set[str] = set(SET_EVAL_CATEGORY.keys())

# High-value 2pc sets relaxed to +0 >= 25 ES on Lv85 Epic when not abundant
HIGH_VALUE_RELAXED_SETS: set[str] = {"ImmunitySet", "TorrentSet", "PenetrationSet"}

# Sets whose right-side Eff%/Res% main stats are a hard conflict
DPS_STRICT_SETS: set[str] = {"AttackSet", "DestructionSet", "PenetrationSet", "FervorSet"}

# High-value sets for speed chasing and reforging
SPEED_CHASE_BONUS_SETS: dict[str, float] = {
    "SpeedSet": 12.0,
    "ImmunitySet": 6.0,
    "PenetrationSet": 6.0,
    "HitSet": 6.0,
    "TorrentSet": 5.0,
    "CriticalSet": 5.0,
    "WarfareSet": 6.0,
    "WeakeningSet": 5.0,
    "FervorSet": 5.0,
    "ReversalSet": 5.0,
    "RiposteSet": 4.5,
    "RevengeSet": 4.5,
    "HealthSet": 4.0,
    "ResistSet": 4.0,
    "UnitySet": 3.5,
    "PursuitSet": 4.0,
}

# Useful right-side main stats (flat mains on Necklace/Ring/Boots are bad except Speed boots)
GOOD_RIGHT_MAINS: dict[str, set[str]] = {
    "Necklace": {
        "CriticalHitDamagePercent",
        "CriticalHitChancePercent",
        "HealthPercent",
        "DefensePercent",
        "AttackPercent",
    },
    "Ring": {
        "AttackPercent",
        "HealthPercent",
        "DefensePercent",
        "EffectivenessPercent",
        "EffectResistancePercent",
    },
    "Boots": {"Speed", "AttackPercent", "HealthPercent", "DefensePercent"},
}

# Unified 11 cohesive substat clusters (exact parity with gear_eval.py v2.1)
COHESIVE_STAT_CLUSTERS: tuple[set[str], ...] = (
    {"AttackPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"},  # 纯输出
    {"HealthPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"},  # 血核双暴
    {"DefensePercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"},  # 防核双暴
    {"CriticalHitDamagePercent", "AttackPercent", "HealthPercent", "Speed"},  # 穿透爆伤满跳链（攻%/血%/速）
    {"DefensePercent", "HealthPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"},  # 血防双暴战士
    {"AttackPercent", "HealthPercent", "DefensePercent", "Speed"},  # 无暴攻肉
    {"AttackPercent", "HealthPercent", "DefensePercent", "EffectResistancePercent", "Speed"},  # 无暴高抗攻肉
    {"HealthPercent", "DefensePercent", "Speed", "EffectivenessPercent"},  # 控场/命中辅助
    {"HealthPercent", "DefensePercent", "Speed", "EffectResistancePercent"},  # 抗性奶/坦克
    {"AttackPercent", "EffectivenessPercent", "Speed"},  # 命中引爆/Debuff输出
    {"AttackPercent", "HealthPercent", "EffectivenessPercent", "Speed"},  # 控场/引爆速度鞋（命中+攻%+血%）
)

# Pure support 4-piece quartet (+0 must NOT be vetoed for carrying both Eff% and Res%)
PURE_SUPPORT_QUARTET: set[str] = {
    "HealthPercent",
    "DefensePercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
}

# Refined archetypes for priority ranking (Bruiser split cleanly to avoid overly broad matching)
ARCHETYPES: list[dict[str, Any]] = [
    {
        "name": "输出(DPS)",
        "Necklace": {"CriticalHitChancePercent", "CriticalHitDamagePercent", "AttackPercent"},
        "Ring": {"AttackPercent"},
        "Boots": {"Speed", "AttackPercent"},
        "stats": {"AttackPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"},
        "weights": {
            "AttackPercent": 1.0,
            "CriticalHitChancePercent": 1.6,
            "CriticalHitDamagePercent": 1.14,
            "Speed": 2.0,
            "Attack": 1.0 / FLAT_ATK_DIVISOR,
        },
    },
    {
        "name": "血防双暴战士(HP/Def Bruiser)",
        "Necklace": {"CriticalHitChancePercent", "CriticalHitDamagePercent", "HealthPercent", "DefensePercent"},
        "Ring": {"HealthPercent", "DefensePercent"},
        "Boots": {"Speed", "HealthPercent", "DefensePercent"},
        "stats": {
            "HealthPercent",
            "DefensePercent",
            "CriticalHitChancePercent",
            "CriticalHitDamagePercent",
            "Speed",
        },
        "weights": {
            "HealthPercent": 1.0,
            "DefensePercent": 0.95,
            "CriticalHitChancePercent": 1.6,
            "CriticalHitDamagePercent": 1.14,
            "Speed": 1.8,
        },
    },
    {
        "name": "攻血核战士(Atk/HP Bruiser)",
        "Necklace": {"CriticalHitDamagePercent", "AttackPercent", "HealthPercent"},
        "Ring": {"AttackPercent", "HealthPercent"},
        "Boots": {"Speed", "AttackPercent", "HealthPercent"},
        "stats": {
            "AttackPercent",
            "HealthPercent",
            "DefensePercent",
            "CriticalHitDamagePercent",
            "Speed",
        },
        "weights": {
            "AttackPercent": 1.0,
            "HealthPercent": 0.95,
            "DefensePercent": 0.85,
            "CriticalHitDamagePercent": 1.14,
            "Speed": 1.8,
        },
    },
    {
        "name": "坦克/辅助(Tank/Support)",
        "Necklace": {"HealthPercent", "DefensePercent"},
        "Ring": {"HealthPercent", "DefensePercent", "EffectResistancePercent"},
        "Boots": {"Speed", "HealthPercent", "DefensePercent"},
        "stats": {"HealthPercent", "DefensePercent", "EffectResistancePercent", "Speed"},
        "weights": {
            "HealthPercent": 1.0,
            "DefensePercent": 1.0,
            "EffectResistancePercent": 1.0,
            "Speed": 2.0,
            "Health": 1.0 / FLAT_HP_DIVISOR,
            "Defense": 1.0 / FLAT_DEF_DIVISOR,
        },
    },
    {
        "name": "高速控制(Debuff)",
        "Necklace": {"HealthPercent", "DefensePercent", "CriticalHitChancePercent", "AttackPercent"},
        "Ring": {"EffectivenessPercent", "HealthPercent", "AttackPercent"},
        "Boots": {"Speed"},
        "stats": {"Speed", "EffectivenessPercent", "HealthPercent", "DefensePercent", "AttackPercent"},
        "weights": {
            "Speed": 2.2,
            "EffectivenessPercent": 1.1,
            "HealthPercent": 0.85,
            "DefensePercent": 0.8,
            "AttackPercent": 0.7,
        },
    },
]

# Track A in-game ES thresholds by (rank, level_tier) -> stage -> (green, yellow)
TRACK_A_ES_THRESHOLDS_85_EPIC: dict[int, tuple[float, float]] = {
    0: (26.0, 26.0),
    3: (38.0, 35.0),
    6: (49.0, 45.0),
    9: (60.0, 56.0),
    12: (71.0, 67.0),
}
TRACK_A_ES_THRESHOLDS_85_HEROIC: dict[int, tuple[float, float]] = {
    0: (22.0, 22.0),
    3: (32.0, 32.0),
    6: (43.0, 43.0),
    9: (54.0, 54.0),
    12: (66.0, 66.0),
}
TRACK_A_ES_THRESHOLDS_88_EPIC: dict[int, tuple[float, float]] = {
    0: (29.0, 27.0),
    3: (40.0, 37.0),
    6: (52.0, 48.0),
    9: (64.0, 60.0),
    12: (76.0, 72.0),
}

# Dynamic account-stage calibration presets (aligned with gear_eval.AccountProfile)
ACCOUNT_STAGE_PRESETS: dict[str, dict[str, Any]] = {
    "early": {
        "label_zh": "前中期(Early)",
        "reforge_min_es": 74.0,
        "plus0_strictness_delta": -1.0,
        "yellow_strictness": "lenient",
        "default_slot_spd_protect": {sl: 12 for sl in ALL_SLOTS},
    },
    "mid_late": {
        "label_zh": "中后期(Mid-Late)",
        "reforge_min_es": 80.0,
        "plus0_strictness_delta": 0.0,
        "yellow_strictness": "standard",
        "default_slot_spd_protect": {
            "Weapon": 12,
            "Helmet": 12,
            "Armor": 13,
            "Necklace": 13,
            "Ring": 13,
            "Boots": 13,
        },
    },
    "endgame": {
        "label_zh": "大后期(Endgame)",
        "reforge_min_es": 84.0,
        "plus0_strictness_delta": 1.0,
        "yellow_strictness": "strict",
        "default_slot_spd_protect": {
            "Weapon": 13,
            "Helmet": 13,
            "Armor": 14,
            "Necklace": 14,
            "Ring": 14,
            "Boots": 13,
        },
    },
}

# Set scarcity thresholds (dynamically recalculated from live inventory)
SCARCE_SET_MAX_COUNT = 30       # total pieces < 30 -> scarce
SCARCE_SLOT_MAX_COUNT = 2       # (set, slot) pieces <= 2 -> scarce
ABUNDANT_SET_MIN_COUNT = 100    # total pieces >= 100 -> abundant
SCARCE_YELLOW_ES_GRACE = 1.0    # 1.0 ES yellow-line tolerance for scarce sets
MIN_ITEMS_FOR_AUTO_CALIBRATION = 50

REFORGE_MIN_ES_DEFAULT = 80.0
REFORGE_MIN_SPEED_HARD_PROTECT = 12


def is_locked(item: dict[str, Any]) -> bool:
    """Recognize lock state from both Fribbels save field `locked` and live-export raw field `l`."""
    for key in ("locked", "l"):
        val = item.get(key)
        if val is None:
            continue
        if isinstance(val, bool):
            if val:
                return True
        elif isinstance(val, (int, float)):
            if bool(val):
                return True
        elif isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"):
            return True
    return False


def _level_bonus_curve(level: int) -> tuple[float, float, float, float, float, float]:
    """Return calibrated main-stat ES anchor tuple (+0/+3/+6/+9/+12/+15) by effective gear level."""
    lv = int(level)
    if lv >= 90:
        return LEVEL_ES_BONUS_ANCHORS[90]
    if lv >= 88:
        return LEVEL_ES_BONUS_ANCHORS[88]
    if lv >= 85:
        return LEVEL_ES_BONUS_ANCHORS[85]
    if lv >= 78:
        return LEVEL_ES_BONUS_ANCHORS[78]
    if lv >= 70:
        return LEVEL_ES_BONUS_ANCHORS[70]
    scale = max(0.45, lv / 70.0)
    return tuple(round(x * scale, 2) for x in LEVEL_ES_BONUS_ANCHORS[70])  # type: ignore[return-value]


def _main_es_contribution(level: int, enhance: int) -> float:
    """Interpolate main-stat contribution to in-game ES by level & enhance (aligned with gear_eval.py)."""
    clamped = max(0, min(15, int(enhance)))
    anchors = _level_bonus_curve(level)
    idx = clamped // 3
    rem = clamped % 3
    if idx >= 5 or rem == 0:
        return float(anchors[min(idx, 5)])
    lo = anchors[idx]
    hi = anchors[idx + 1]
    return lo + (hi - lo) * (rem / 3.0)


def _stats_dict_from_item(item: dict[str, Any], *, use_reforged: bool = False) -> dict[str, Any]:
    if use_reforged:
        ref = item.get("reforgedStats")
        if isinstance(ref, dict) and ref:
            return ref
    aug = item.get("augmentedStats")
    if isinstance(aug, dict) and aug:
        return aug
    out: dict[str, float] = {}
    for sub in item.get("substats") or []:
        st = str(sub.get("type") or "")
        if st:
            key = "reforgedValue" if (use_reforged and sub.get("reforgedValue") is not None) else "value"
            out[st] = out.get(st, 0.0) + float(sub.get(key) or 0)
    return out


def _substat_es_score(stats: dict[str, Any]) -> float:
    """Unified substat GS / ES score calculation (exact parity with gear_eval.calc_gs)."""
    atk_p = float(stats.get("AttackPercent", 0) or 0)
    def_p = float(stats.get("DefensePercent", 0) or 0)
    hp_p = float(stats.get("HealthPercent", 0) or 0)
    res_p = float(stats.get("EffectResistancePercent", 0) or 0)
    eff_p = float(stats.get("EffectivenessPercent", 0) or 0)
    spd = float(stats.get("Speed", 0) or 0)
    cd = float(stats.get("CriticalHitDamagePercent", 0) or 0)
    cr = float(stats.get("CriticalHitChancePercent", 0) or 0)
    atk_f = float(stats.get("Attack", 0) or 0) / FLAT_ATK_DIVISOR
    def_f = float(stats.get("Defense", 0) or 0) / FLAT_DEF_DIVISOR
    hp_f = float(stats.get("Health", 0) or 0) / FLAT_HP_DIVISOR
    return round(
        atk_p
        + def_p
        + hp_p
        + res_p
        + eff_p
        + spd * SPD_WEIGHT
        + cd * CD_WEIGHT
        + cr * CR_WEIGHT
        + atk_f
        + def_f
        + hp_f,
        1,
    )


def estimate_ingame_es(
    item: dict[str, Any],
    effective_level: int | None = None,
    *,
    use_reforged: bool = False,
) -> float:
    """Calibrated in-game Equipment Score (ES) aligned with level (70/78/85/88/90) and enhance."""
    eff_lv = resolve_effective_level(item)[0] if effective_level is None else int(effective_level)
    if use_reforged and is_reforgeable(item):
        stats = _stats_dict_from_item(item, use_reforged=True)
        sub_es = _substat_es_score(stats)
        main_es = _main_es_contribution(90, 15)
        return round(sub_es + main_es, 1)
    stats = _stats_dict_from_item(item, use_reforged=False)
    enhance = int(item.get("enhance") or 0)
    sub_es = _substat_es_score(stats)
    main_es = _main_es_contribution(eff_lv, enhance)
    return round(sub_es + main_es, 1)


def _enhance_stage(enhance: int) -> int:
    """Bucket enhance level to 0 / 3 / 6 / 9 / 12 (or 15 for maxed)."""
    enh = int(enhance)
    if enh >= 15:
        return 15
    clamped = max(0, min(enh, 12))
    return (clamped // 3) * 3


def _remaining_rolls(rank: str, enhance: int) -> tuple[int, int]:
    """Return (total_remaining_upgrades, existing_substat_rolls_remaining)."""
    steps_left = max(0, (15 - enhance + 2) // 3)
    unlock_steps = 0
    if rank == "Heroic" and enhance < 12:
        unlock_steps = 1
    elif rank == "Rare":
        if enhance < 9:
            unlock_steps = 2
        elif enhance < 12:
            unlock_steps = 1
    return steps_left, max(0, steps_left - unlock_steps)


def _substat_map(item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sub in item.get("substats") or []:
        st = str(sub.get("type") or "")
        if st:
            out[st] = sub
    return out


def _sub_rolls(sub: dict[str, Any], effective_level: int) -> int:
    """Return substat roll count (reads explicit `rolls`, falls back to single-roll upper bound)."""
    raw_rolls = sub.get("rolls")
    if raw_rolls is not None:
        return max(1, int(raw_rolls))
    stype = str(sub.get("type") or "")
    val = float(sub.get("value") or 0)
    if stype in PERCENT_CORE_STATS:
        return 2 if val > (9.0 if effective_level >= 88 else 8.0) else 1
    if stype == "Speed":
        return 2 if val > 5.0 else 1
    if stype == "CriticalHitChancePercent":
        return 2 if val > (6.0 if effective_level >= 88 else 5.0) else 1
    if stype == "CriticalHitDamagePercent":
        return 2 if val > (8.0 if effective_level >= 88 else 7.0) else 1
    if stype == "Attack":
        return 2 if val > (50.0 if effective_level >= 88 else 47.0) else 1
    if stype == "Health":
        return 2 if val > (230.0 if effective_level >= 88 else 210.0) else 1
    if stype == "Defense":
        return 2 if val > (38.0 if effective_level >= 88 else 35.0) else 1
    return 1


def _main_compatible_with_cluster(gear: str, main_type: str, cluster: set[str]) -> bool:
    """Verify right-side main stat compatibility with the target substat cluster."""
    if gear not in ("Necklace", "Ring", "Boots"):
        return True
    if main_type == "Speed":
        return True
    if main_type in PERCENT_MAIN_STATS:
        return main_type in cluster
    return False


def _is_eff_res_pure_support_plus0(item: dict[str, Any]) -> bool:
    """Detect +0 Speed boots or pure support HP%+Def%+Eff%+Res% pieces that must NOT be vetoed at +0."""
    enhance = int(item.get("enhance") or 0)
    if enhance > 3:
        return False
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    subs = _substat_map(item)
    if "EffectivenessPercent" not in subs or "EffectResistancePercent" not in subs:
        return False
    sub_types = set(subs.keys())
    if gear == "Boots" and main_type == "Speed":
        return True
    return PURE_SUPPORT_QUARTET.issubset(sub_types) and _main_compatible_with_cluster(
        gear, main_type, PURE_SUPPORT_QUARTET | {"Speed"}
    )


def _check_eff_res_split_stoploss(item: dict[str, Any], effective_level: int = 85) -> tuple[bool, str]:
    """Only veto Eff%+Res% when enhance >= 6 AND both stats have rolled (rolls >= 2)."""
    enhance = int(item.get("enhance") or 0)
    if enhance < 6:
        return False, ""
    subs = _substat_map(item)
    eff = subs.get("EffectivenessPercent")
    res = subs.get("EffectResistancePercent")
    if not eff or not res:
        return False, ""
    eff_rolls = _sub_rolls(eff, effective_level)
    res_rolls = _sub_rolls(res, effective_level)
    if eff_rolls >= 2 and res_rolls >= 2:
        return True, (
            f"+{enhance} 命中({eff.get('value', 0)}%,{eff_rolls}跳)与抗性({res.get('value', 0)}%,{res_rolls}跳)"
            "双向均已跳点，词条严重分叉止损"
        )
    return False, ""


def _check_set_main_conflict(set_en: str, gear: str, main_type: str, catalog: GameCatalog) -> str | None:
    """Detect hard conflicts between gear set and right-side main stat."""
    if gear not in ("Necklace", "Ring", "Boots"):
        return None
    if set_en == "TorrentSet" and main_type in ("HealthPercent", "DefensePercent", "Health", "Defense"):
        return f"激流套与{catalog.stat_zh(main_type)}主属强冲突（激流扣生命与血防定位相悖）"
    if set_en in DPS_STRICT_SETS and main_type in ("EffectResistancePercent", "EffectivenessPercent"):
        return f"{catalog.set_zh(set_en)}与{catalog.stat_zh(main_type)}主属强冲突"
    return None


def _non_flat_three_synergized(item: dict[str, Any]) -> bool:
    """Check whether all 3 non-flat substats share a cohesive cluster AND match right-side main stat."""
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    non_flat = {
        str(s.get("type") or "")
        for s in (item.get("substats") or [])
        if str(s.get("type") or "") and str(s.get("type") or "") not in FLAT_STATS
    }
    if len(non_flat) < 3:
        return False
    for cluster in COHESIVE_STAT_CLUSTERS:
        if non_flat.issubset(cluster) and _main_compatible_with_cluster(gear, main_type, cluster):
            return True
    return False


def has_plus0_synergy(item: dict[str, Any]) -> bool:
    """Check whether a +0 Epic piece has >=3 cohesive non-flat substats (or pure support quartet) with compatible main."""
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    non_flat = {
        str(s.get("type") or "")
        for s in (item.get("substats") or [])
        if str(s.get("type") or "") and str(s.get("type") or "") not in FLAT_STATS
    }
    if PURE_SUPPORT_QUARTET.issubset(non_flat) and _main_compatible_with_cluster(
        gear, main_type, PURE_SUPPORT_QUARTET | {"Speed"}
    ):
        return True
    if gear == "Boots" and main_type == "Speed" and len(non_flat) >= 3 and non_flat.issubset(PURE_SUPPORT_QUARTET | {"Speed"}):
        return True
    for cluster in COHESIVE_STAT_CLUSTERS:
        if len(non_flat & cluster) >= 3 and _main_compatible_with_cluster(gear, main_type, cluster):
            return True
    return False


def _best_archetype_synergy(item: dict[str, Any]) -> tuple[str, float, float]:
    """Return (best_archetype_name, synergy_ratio 0..1, main_penalty_multiplier)."""
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    aug = _stats_dict_from_item(item, use_reforged=False)
    total_gs = max(_substat_es_score(aug), 1.0)
    keep_eff_res_grace = _is_eff_res_pure_support_plus0(item)

    best_name = "通用"
    best_score = -1.0
    best_ratio = 0.5
    best_main_ok = 1.0

    for arch in ARCHETYPES:
        useful = sum(float(aug.get(st, 0) or 0) * w for st, w in arch["weights"].items())
        if keep_eff_res_grace and arch["name"] in ("坦克/辅助(Tank/Support)", "高速控制(Debuff)"):
            other_stat = "EffectivenessPercent" if arch["name"] == "坦克/辅助(Tank/Support)" else "EffectResistancePercent"
            useful += float(aug.get(other_stat, 0) or 0) * 0.75
        ratio = min(1.0, useful / total_gs)
        if gear in ("Weapon", "Helmet", "Armor"):
            main_mult = 1.0
        else:
            main_mult = 1.0 if main_type in arch.get(gear, set()) else 0.45
        eff_score = useful * main_mult
        if eff_score > best_score:
            best_score = eff_score
            best_name = arch["name"]
            best_ratio = ratio
            best_main_ok = main_mult

    return best_name, round(best_ratio, 3), best_main_ok


def build_account_profile(
    items: list[dict[str, Any]],
    catalog: GameCatalog | None = None,
    *,
    force_calibrate: bool = False,
) -> dict[str, Any]:
    """Build dynamic `AccountProfile` from the loaded inventory (aligned with gear_eval.AccountProfile).

    1. Auto-classifies account stage (`early` / `mid_late` / `endgame`) by Lv85+15 median GS & Lv90 count,
       driving +15 reforge/retire ES thresholds (74 / 80 / 84) and +0 strictness delta (-1 / 0 / +1).
    2. Computes per-slot Top-5 speed distribution (5th-fastest speed) to dynamically raise speed protection
       lines (12 -> 13 -> 14 -> 15) as the account grows.
    3. Computes live `set_counts` and `slot_set_counts` to classify scarce (<30 or slot<=2), normal,
       abundant (>=100), and unknown new-patch sets.
    """
    calibrated = bool(force_calibrate or len(items) >= MIN_ITEMS_FOR_AUTO_CALIBRATION)

    set_counts: Counter[str] = Counter()
    slot_set_counts: Counter[tuple[str, str]] = Counter()
    lv85_plus15_gs: list[float] = []
    lv90_count = 0
    speeds_by_slot: dict[str, list[int]] = {sl: [] for sl in ALL_SLOTS}
    unknown_sets: set[str] = set()

    for it in items:
        eff_lv, _ = resolve_effective_level(it)
        enh = int(it.get("enhance") or 0)
        set_en = str(it.get("set") or "")
        gear = str(it.get("gear") or "")
        if set_en:
            set_counts[set_en] += 1
            if set_en not in KNOWN_SETS:
                unknown_sets.add(set_en)
            if gear:
                slot_set_counts[(set_en, gear)] += 1
        if eff_lv >= 90:
            lv90_count += 1
        if eff_lv >= 85 and enh >= 15:
            lv85_plus15_gs.append(_substat_es_score(_stats_dict_from_item(it, use_reforged=False)))
        if gear in speeds_by_slot:
            spd = int(_stats_dict_from_item(it, use_reforged=False).get("Speed") or 0)
            if spd > 0:
                speeds_by_slot[gear].append(spd)

    median_gs = round(float(statistics.median(lv85_plus15_gs)), 1) if lv85_plus15_gs else 0.0

    if not calibrated:
        stage = "mid_late"
    elif (lv90_count >= 500 and median_gs >= 66.0) or (lv90_count >= 700 and median_gs >= 64.0):
        stage = "endgame"
    elif lv90_count < 50 or len(lv85_plus15_gs) < 80 or (median_gs < 56.0 and lv90_count < 100):
        stage = "early"
    else:
        stage = "mid_late"

    preset = ACCOUNT_STAGE_PRESETS[stage]

    slot_speed_lines: dict[str, dict[str, Any]] = {}
    for sl in NON_BOOTS_SLOTS:
        top5 = sorted(speeds_by_slot[sl], reverse=True)[:5]
        top1 = top5[0] if top5 else 0
        fifth = top5[4] if len(top5) >= 5 else (top5[-1] if top5 else 0)
        top5_avg = round(sum(top5) / len(top5), 1) if top5 else 0.0

        if not calibrated or not top5:
            protect = int(preset["default_slot_spd_protect"][sl])
            is_bottleneck = sl in ("Weapon", "Helmet")
        else:
            if stage == "early" or fifth <= 15:
                protect = 12
            elif fifth <= 18:
                protect = 13
            elif fifth <= 20:
                protect = 14
            else:
                protect = 15
            is_bottleneck = fifth <= 15

        slot_speed_lines[sl] = {
            "gear_zh": catalog.gear_zh(sl) if catalog else sl,
            "top5": top5,
            "top1": top1,
            "top5_5th": fifth,
            "top5_avg": top5_avg,
            "is_bottleneck": is_bottleneck,
            "spd_protect_line": protect,
        }
    boots_top5 = sorted(speeds_by_slot["Boots"], reverse=True)[:5]
    slot_speed_lines["Boots"] = {
        "gear_zh": catalog.gear_zh("Boots") if catalog else "Boots",
        "top5": boots_top5,
        "top1": boots_top5[0] if boots_top5 else 0,
        "top5_5th": boots_top5[4] if len(boots_top5) >= 5 else (boots_top5[-1] if boots_top5 else 0),
        "top5_avg": round(sum(boots_top5) / len(boots_top5), 1) if boots_top5 else 0.0,
        "is_bottleneck": False,
        "spd_protect_line": 12 if stage == "early" else 13,
    }

    scarce_sets: list[str] = []
    abundant_sets: list[str] = []
    if calibrated:
        scarce_sets = sorted(s for s, c in set_counts.items() if c < SCARCE_SET_MAX_COUNT)
        abundant_sets = sorted(s for s, c in set_counts.items() if c >= ABUNDANT_SET_MIN_COUNT)
    for us in sorted(unknown_sets):
        if us not in scarce_sets:
            scarce_sets.append(us)

    def _fmt_sets(names: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "set": s,
                "set_zh": catalog.set_zh(s) if catalog and s in KNOWN_SETS else (f"未知新套装({s})" if s not in KNOWN_SETS else s),
                "count": set_counts.get(s, 0),
            }
            for s in names
        ]

    return {
        "stage": stage,
        "stage_zh": preset["label_zh"],
        "calibrated": calibrated,
        "total_items": len(items),
        "lv85_plus15_count": len(lv85_plus15_gs),
        "median_gs_85_15": median_gs,
        "lv90_count": lv90_count,
        "reforge_min_es": float(preset["reforge_min_es"]),
        "plus0_strictness_delta": float(preset["plus0_strictness_delta"]),
        "yellow_strictness": preset["yellow_strictness"],
        "scarce_sets": scarce_sets,
        "scarce_sets_detail": _fmt_sets(scarce_sets),
        "abundant_sets": abundant_sets,
        "abundant_sets_detail": _fmt_sets(abundant_sets),
        "unknown_sets": sorted(unknown_sets),
        "slot_speed_lines": slot_speed_lines,
        "_set_counts": dict(set_counts),
        "_slot_set_counts": dict(slot_set_counts),
    }


def _classify_set_tier(set_en: str, gear: str, profile: dict[str, Any]) -> str:
    """Return one of: 'unknown', 'scarce', 'normal', 'abundant'."""
    if set_en and set_en not in KNOWN_SETS:
        return "unknown"
    if not profile.get("calibrated"):
        return "normal"
    set_counts: dict[str, int] = profile.get("_set_counts") or {}
    slot_set_counts: dict[tuple[str, str], int] = profile.get("_slot_set_counts") or {}
    set_cnt = set_counts.get(set_en, 0)
    slot_cnt = slot_set_counts.get((set_en, gear), 0)
    if set_cnt < SCARCE_SET_MAX_COUNT or slot_cnt <= SCARCE_SLOT_MAX_COUNT:
        return "scarce"
    if set_cnt >= ABUNDANT_SET_MIN_COUNT:
        return "abundant"
    return "normal"


def _inspect_catalog_herodata_stale(catalog: GameCatalog) -> dict[str, Any]:
    """Lightweight herodata freshness check when caller doesn't pass service-level status."""
    herodata_path = catalog.data_dir / "cache" / "herodata.json"
    if not herodata_path.is_file():
        return {
            "herodata_stale": True,
            "warnings": [
                f"未找到本地英雄数据文件 {herodata_path}，建议运行 python scripts/sync_upstream.py sync 同步上游数据。"
            ],
        }
    now_dt = dt.datetime.now(dt.timezone.utc)
    mtime_dt = dt.datetime.fromtimestamp(herodata_path.stat().st_mtime, tz=dt.timezone.utc)
    age_days = max(0, int((now_dt - mtime_dt).total_seconds() // 86400))
    if age_days > HERODATA_STALE_DAYS:
        return {
            "herodata_stale": True,
            "warnings": [
                f"本地 herodata.json 距今已 {age_days} 天未更新（超过 {HERODATA_STALE_DAYS} 天阈值），建议运行 python scripts/sync_upstream.py check 检查同步上游数据。"
            ],
        }
    return {"herodata_stale": False, "warnings": []}


def _get_track_a_thresholds(
    *,
    item: dict[str, Any],
    rank: str,
    effective_level: int,
    stage: int,
    set_en: str,
    gear: str,
    main_type: str,
    flat_count: int,
    set_tier: str,
    account_profile: dict[str, Any],
) -> tuple[float, float, str]:
    """Return (green_es, yellow_es, profile_label). Quality check strictly precedes level check."""
    delta0 = float(account_profile.get("plus0_strictness_delta", 0.0))

    # Quality check FIRST: Heroic Lv88 must NOT inherit Epic Lv88 thresholds.
    if rank == "Heroic":
        green, yellow = TRACK_A_ES_THRESHOLDS_85_HEROIC[min(stage, 12)]
        if stage == 0:
            c0 = round(green + delta0, 1)
            return c0, c0, f"Lv{effective_level}紫装"
        return green, yellow, f"Lv{effective_level}紫装"

    # Epic gear: distinguish Lv88+ vs Lv85
    if effective_level >= 88:
        green, yellow = TRACK_A_ES_THRESHOLDS_88_EPIC[min(stage, 12)]
        if stage == 0:
            return round(green + delta0, 1), round(yellow + delta0, 1), f"Lv{effective_level}红装"
        return green, yellow, f"Lv{effective_level}红装"

    green, yellow = TRACK_A_ES_THRESHOLDS_85_EPIC[min(stage, 12)]
    if stage == 0:
        if flat_count == 1:
            c0 = round(28.0 + delta0, 1)
            return c0, c0, "Lv85红装(单固定值)"
        relaxed_set = (set_en in HIGH_VALUE_RELAXED_SETS and set_tier != "abundant") or set_tier in ("scarce", "unknown")
        if (relaxed_set and (set_en in HIGH_VALUE_RELAXED_SETS or has_plus0_synergy(item))) or (
            gear == "Boots" and main_type == "Speed"
        ):
            c0 = round(25.0 + delta0, 1)
            return c0, c0, "Lv85红装(稀缺/高价值套/速度鞋放宽)"
        if has_plus0_synergy(item):
            c0 = round(26.0 + delta0, 1)
            return c0, c0, "Lv85红装"
        c0 = round(28.0 + delta0, 1)
        return c0, c0, "Lv85红装(无协同普通套)"

    return green, yellow, "Lv85红装"


def _evaluate_speed_track(
    item: dict[str, Any],
    effective_level: int,
    *,
    cur_es: float,
    flat_count: int,
    has_hard_conflict: bool,
    catalog: GameCatalog,
    account_profile: dict[str, Any],
) -> dict[str, Any] | None:
    """Evaluate Track B (unified v2.1 speed gambling, exact parity with gear_eval._evaluate_track_b).

    Boots NEVER enter Track B.
    """
    gear = str(item.get("gear") or "")
    if gear == "Boots":
        return None

    cur_spd = int(_stats_dict_from_item(item, use_reforged=False).get("Speed") or 0)
    if cur_spd <= 0:
        return None

    rank = str(item.get("rank") or "Epic")
    if rank not in ("Epic", "Heroic"):
        return None

    enhance = int(item.get("enhance") or 0)
    stage = min(_enhance_stage(enhance), 12)
    set_en = str(item.get("set") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    spd_sub = _substat_map(item).get("Speed") or {}
    explicit_rolls = int(spd_sub["rolls"]) if spd_sub.get("rolls") is not None else None

    steps_left, existing_steps_left = _remaining_rolls(rank, enhance)
    is_epic = rank == "Epic"
    max_spd_roll = 5 if effective_level >= 88 else 4
    avg_spd_hit = 3.5 if effective_level >= 88 else 3.0
    spd_chances = steps_left if is_epic else existing_steps_left
    max_possible_spd = cur_spd + spd_chances * max_spd_roll
    reforge_spd_est = 4 if (is_reforgeable(item) and max_possible_spd >= 16) else (3 if is_reforgeable(item) else 0)
    max_reforged_spd = max_possible_spd + reforge_spd_est

    is_flat_right = gear in ("Necklace", "Ring") and main_type in FLAT_STATS
    is_wh = gear in ("Weapon", "Helmet")
    plus0_delta = float(account_profile.get("plus0_strictness_delta", 0.0))

    passed = False
    is_s_tier = False
    force_max_reforge = False
    track_rule = ""

    if is_flat_right:
        # Right-side flat main: start only at 4 spd, stop at +3 if no speed roll; +9>=11 or +12>=13 NEVER stop-loss
        if stage == 0:
            passed = cur_spd >= 4
            is_s_tier = False
            track_rule = "右三件固定主属赌速(+0仅4速起)"
        elif stage == 3:
            jumped = (explicit_rolls >= 2 and cur_spd >= 6) if explicit_rolls is not None else (cur_spd >= 6)
            passed = jumped
            is_s_tier = cur_spd >= 8
            track_rule = "右三件固定主属赌速(+3必须跳速≥6)"
        elif stage == 6:
            cut6 = 8 if set_en == "SpeedSet" else 9
            passed = cur_spd >= cut6
            is_s_tier = cur_spd >= 11
            track_rule = f"右三件固定主属赌速(+6≥{cut6}速)"
        elif stage == 9:
            passed = cur_spd >= 11
            is_s_tier = passed
            force_max_reforge = passed
            track_rule = "右三件固定主属赌速(+9≥11速绝不止损直接拉满重铸)"
        else:  # stage == 12
            passed = cur_spd >= 13
            is_s_tier = passed
            force_max_reforge = passed
            track_rule = "右三件固定主属赌速(+12≥13速绝不止损直接拉满重铸)"
    elif has_hard_conflict and stage == 0 and cur_spd < 4:
        passed = False
        track_rule = "套装主属强冲突(+0仅≥4速可转赌速)"
    elif stage == 0:
        if effective_level <= 84:
            passed = cur_spd >= 4
            is_s_tier = cur_spd >= 4
            track_rule = f"≤Lv84赌速特例(Lv{effective_level}, +0要求≥4速)"
        elif is_wh:
            if rank == "Epic":
                req = 4 if flat_count >= 2 else 3
                passed = cur_spd >= req
                is_s_tier = cur_spd >= 4
                track_rule = f"红装武/头全套赌速(+0≥{req}速{'，含双固值要求≥4速' if flat_count >= 2 else ''})"
            else:
                # 85/88 Heroic Weapon/Helmet: relaxed 3 spd start (try +3)
                passed = cur_spd >= 3
                is_s_tier = cur_spd >= 4
                track_rule = "紫装武/头放开3速起赌(+0≥3速，试+3)"
        else:
            # Armor / Necklace / Ring (non-flat-right): unified across ALL sets (eliminates SpeedSet 3-spd inversion)
            if cur_spd >= 4:
                passed = True
                is_s_tier = True
                track_rule = f"{catalog.gear_zh(gear)}赌速(+0≥4速)"
            else:
                spd3_es_cut = round(28.0 + plus0_delta, 1)
                if rank == "Epic" and cur_spd >= 3 and flat_count <= 1 and cur_es >= spd3_es_cut:
                    passed = True
                    is_s_tier = False
                    track_rule = f"{catalog.gear_zh(gear)}统一3速高分观察(≤1固值且估ES={cur_es}≥{spd3_es_cut})"
                else:
                    passed = False
                    track_rule = f"{catalog.gear_zh(gear)}赌速(+0需≥4速，或红装3速且≤1固值且估ES≥{spd3_es_cut})"
    elif effective_level <= 84:
        # <=Lv84 mid-enhance high speed jump only
        min_by_stage = {3: 7, 6: 10, 9: 12, 12: 14}
        s_by_stage = {3: 8, 6: 12, 9: 14, 12: 16}
        req = min_by_stage[stage]
        passed = cur_spd >= req
        is_s_tier = cur_spd >= s_by_stage[stage]
        track_rule = f"≤Lv84高跳赌速特例(Lv{effective_level}, +{stage}要求≥{req}速)"
    elif rank == "Heroic":
        if is_wh:
            min_by_stage = {3: 6, 6: 9, 9: 12, 12: 12}
            s_by_stage = {3: 8, 6: 11, 9: 14, 12: 14}
            req = min_by_stage[stage]
            passed = cur_spd >= req
            is_s_tier = cur_spd >= s_by_stage[stage]
            track_rule = f"紫装武/头赌速(+{stage}≥{req}速)"
        else:
            min_by_stage = {3: 7, 6: 11, 9: 14, 12: 14}
            s_by_stage = {3: 8, 6: 12, 9: 15, 12: 16}
            req = min_by_stage[stage]
            passed = cur_spd >= req
            is_s_tier = cur_spd >= s_by_stage[stage]
            track_rule = f"紫装非武头赌速(+{stage}≥{req}速)"
    elif set_en == "SpeedSet":
        min_by_stage = {3: 6, 6: 8, 9: 10, 12: 12}
        s_by_stage = {3: 8, 6: 11, 9: 13, 12: 15}
        req = min_by_stage[stage]
        passed = cur_spd >= req
        is_s_tier = cur_spd >= s_by_stage[stage]
        track_rule = f"速度套红装赌速(+{stage}≥{req}速，保留冲16-20速机会)"
    else:
        min_by_stage = {3: 7, 6: 10, 9: 12, 12: 14}
        s_by_stage = {3: 8, 6: 12, 9: 14, 12: 16}
        req = min_by_stage[stage]
        passed = cur_spd >= req
        is_s_tier = cur_spd >= s_by_stage[stage]
        track_rule = f"非速度红装赌速(+{stage}≥{req}速)"

    if not passed:
        return {
            "passed": False,
            "tier": "B级/止损",
            "action": "赌速止损",
            "rule": track_rule,
        }

    if force_max_reforge:
        tier = "S级赌速胚子"
        action = "直接拉满并重铸"
    elif is_s_tier:
        tier = "S级赌速胚子"
        action = "强赌速度"
    else:
        tier = "A级值得赌速"
        action = "试强化/继续追速"

    spd_score = (
        cur_spd * 4.2
        + spd_chances * avg_spd_hit * 1.8
        + SPEED_CHASE_BONUS_SETS.get(set_en, 0.0)
        + (8.0 if is_epic else 0.0)
        + (3.0 if is_reforgeable(item) else 0.0)
        + (10.0 if force_max_reforge else 0.0)
        - (6.0 if is_flat_right and not force_max_reforge else 0.0)
    )
    return {
        "passed": True,
        "tier": tier,
        "action": action,
        "rule": track_rule,
        "force_max_reforge": force_max_reforge,
        "speed_score": round(spd_score, 1),
        "speed_roll_chances": spd_chances,
        "max_possible_spd_15": max_possible_spd,
        "max_possible_reforged_spd": max_reforged_spd,
        "reason": (
            f"{track_rule}；+{enhance}当前{cur_spd}速，剩{spd_chances}次跳速机会，"
            f"理论极限{max_possible_spd}速(重铸可达{max_reforged_spd}速)"
        ),
    }


def _evaluate_k_rules(
    item: dict[str, Any],
    *,
    cur_es: float,
    yellow_es: float,
    stage: int,
    has_hard_conflict: bool,
    bad_right_main: bool,
    eff_res_split: bool,
) -> list[tuple[str, str]]:
    """Evaluate exact K1-K8 cross-track safety nets aligned with GEAR_ENHANCE_GUIDE.md & gear_eval.py.

    Returns a list of matched (rule_code, description) pairs.
    """
    aug = _stats_dict_from_item(item, use_reforged=False)
    set_en = str(item.get("set") or "")
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")

    atk_p = float(aug.get("AttackPercent", 0) or 0)
    hp_p = float(aug.get("HealthPercent", 0) or 0)
    def_p = float(aug.get("DefensePercent", 0) or 0)
    eff_p = float(aug.get("EffectivenessPercent", 0) or 0)
    res_p = float(aug.get("EffectResistancePercent", 0) or 0)
    cr = float(aug.get("CriticalHitChancePercent", 0) or 0)
    cd = float(aug.get("CriticalHitDamagePercent", 0) or 0)
    spd = float(aug.get("Speed", 0) or 0)

    hits: list[tuple[str, str]] = []
    is_right = gear in ("Necklace", "Ring", "Boots")

    # K1-K7 strict gates
    if stage >= 6 and cur_es >= yellow_es and not has_hard_conflict and not bad_right_main and not eff_res_split:
        core_cut = 20.0 if stage >= 12 else (16.0 if stage >= 9 else 12.0)

        # K1 必暴核（高攻 + 爆伤 + 血/防，零暴击；排除暴击套及暴击/抗性/命中主属）
        if (
            cr == 0
            and max(atk_p, cd) >= core_cut
            and (atk_p + cd) >= max(22.0, core_cut + 6.0)
            and set_en != "CriticalSet"
            and (not is_right or main_type not in ("CriticalHitChancePercent", "EffectResistancePercent", "EffectivenessPercent"))
        ):
            hits.append(
                (
                    "K1",
                    f"K1必暴核保底(零暴击, 攻%{int(atk_p)}%+爆伤{int(cd)}%，ES {cur_es}≥黄灯{yellow_es})",
                )
            )

        # K2 无暴攻核/引爆（高攻 + 血/防 + 速/命/抗，零双暴；排除双暴套与双暴主属）
        if (
            cr == 0
            and cd == 0
            and atk_p >= core_cut
            and (hp_p + def_p + spd * 2.0 + eff_p + res_p) >= 18.0
            and set_en not in ("CriticalSet", "DestructionSet")
            and (not is_right or main_type not in ("CriticalHitChancePercent", "CriticalHitDamagePercent"))
        ):
            hits.append(
                (
                    "K2",
                    f"K2无暴攻核/引爆保底(零双暴, 攻%+{int(atk_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es})",
                )
            )

        # K3 血核双暴（高生命% + 双暴，零攻击；排除攻击/激流/愤怒套及攻/命/抗主属）
        if (
            atk_p == 0
            and hp_p >= core_cut
            and (cr * CR_WEIGHT + cd * CD_WEIGHT) >= 16.0
            and set_en not in ("AttackSet", "TorrentSet", "RageSet")
            and (not is_right or main_type not in ("AttackPercent", "EffectResistancePercent", "EffectivenessPercent"))
        ):
            hits.append(
                (
                    "K3",
                    f"K3血核双暴保底(零攻击, 生命%+{int(hp_p)}%≥{int(core_cut)}%+双暴，ES {cur_es}≥黄灯{yellow_es})",
                )
            )

        # K4 防核体系（高防御% + 双暴，或高防 + 血 + 抗无双暴；排除攻击/激流套及攻/命中主属）
        k4_crit = (cr * CR_WEIGHT + cd * CD_WEIGHT) >= 16.0
        k4_tank = (hp_p + res_p) >= 18.0
        k4_main_ok = not is_right or (
            main_type not in ("AttackPercent", "EffectivenessPercent")
            and (k4_crit or main_type not in ("CriticalHitChancePercent", "CriticalHitDamagePercent"))
        )
        if def_p >= core_cut and (k4_crit or k4_tank) and set_en not in ("AttackSet", "TorrentSet") and k4_main_ok:
            flavor = "防核双暴" if k4_crit else "防血抗反手"
            hits.append(
                (
                    "K4",
                    f"K4防核体系保底({flavor}, 防御%+{int(def_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es})",
                )
            )

        # K5 命中输出（攻/双暴/速跳出高命中；排除抗性套与抗性主属）
        if (
            eff_p >= core_cut
            and (spd >= 6.0 or atk_p >= 12.0 or (cr * CR_WEIGHT + cd * CD_WEIGHT) >= 14.0)
            and set_en != "ResistSet"
            and (not is_right or main_type != "EffectResistancePercent")
        ):
            hits.append(
                (
                    "K5",
                    f"K5命中输出保底(命中%+{int(eff_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es})",
                )
            )

        # K6 抗性反手（攻/双暴/防/血跳出高抗性；排除命中/弱化/激流套与命中主属）
        if (
            res_p >= core_cut
            and (atk_p >= 12.0 or def_p >= 12.0 or hp_p >= 12.0 or cd >= 12.0)
            and set_en not in ("HitSet", "WeakeningSet", "TorrentSet")
            and (not is_right or main_type != "EffectivenessPercent")
        ):
            hits.append(
                (
                    "K6",
                    f"K6抗性反手保底(抗性%+{int(res_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es})",
                )
            )

        # K7 输出套全肉散件（毁灭/暴击/穿透/攻击/激流/全力套跳高血防速抗）
        if (
            set_en in ("DestructionSet", "CriticalSet", "PenetrationSet", "AttackSet", "TorrentSet", "FervorSet")
            and max(hp_p, def_p) >= core_cut
            and (hp_p + def_p + res_p + eff_p) >= 26.0
            and (
                not is_right
                or main_type
                in ("HealthPercent", "DefensePercent", "Speed", "CriticalHitDamagePercent", "CriticalHitChancePercent")
            )
        ):
            hits.append(
                (
                    "K7",
                    f"K7输出套全肉散件保底(血%+防%+抗%+命%={int(hp_p + def_p + res_p + eff_p)}%，ES {cur_es}≥黄灯{yellow_es})",
                )
            )

    # K8 单条极值怪：唯一允许无视黄灯分直接保底
    k8_pct = 28.0 if stage <= 9 else 32.0
    k8_cd = 24.0 if stage <= 9 else 28.0
    k8_cr = 18.0 if stage <= 9 else 22.0
    k8_spd = 16.0 if stage <= 9 else 17.0
    max_pct_stat = max(
        ("攻击%", atk_p),
        ("生命%", hp_p),
        ("防御%", def_p),
        ("效果命中%", eff_p),
        ("效果抵抗%", res_p),
        key=lambda x: x[1],
    )
    if spd >= k8_spd:
        hits.append(("K8", f"单条极值保底(速度+{int(spd)}≥{int(k8_spd)}，无视黄灯分)"))
    elif cd >= k8_cd:
        hits.append(("K8", f"单条极值保底(爆伤+{int(cd)}%≥{int(k8_cd)}%，无视黄灯分)"))
    elif cr >= k8_cr:
        hits.append(("K8", f"单条极值保底(暴击+{int(cr)}%≥{int(k8_cr)}%，无视黄灯分)"))
    elif max_pct_stat[1] >= k8_pct:
        hits.append(("K8", f"单条极值保底({max_pct_stat[0]}+{int(max_pct_stat[1])}%≥{int(k8_pct)}%，无视黄灯分)"))

    return hits


def _format_substats_zh(item: dict[str, Any], catalog: GameCatalog) -> list[str]:
    out: list[str] = []
    for sub in item.get("substats") or []:
        st = str(sub.get("type") or "")
        val = sub.get("value", 0)
        suffix = "%" if "Percent" in st else ""
        out.append(f"{catalog.stat_zh(st)}+{val}{suffix}")
    return out


def _item_brief(
    item: dict[str, Any],
    catalog: GameCatalog,
    *,
    effective_level: int,
    level_corrected: bool,
    cur_es: float,
    reforged_es: float,
    set_tier: str,
) -> dict[str, Any]:
    gear = str(item.get("gear") or "")
    set_en = str(item.get("set") or "")
    rank = str(item.get("rank") or "")
    main = item.get("main") or {}
    main_type = str(main.get("type") or "")
    equipped_by = item.get("equippedByName")
    is_unknown = bool(set_en) and set_en not in KNOWN_SETS
    aug = _stats_dict_from_item(item, use_reforged=False)
    ref_stats = _stats_dict_from_item(item, use_reforged=True)
    cur_gs = _substat_es_score(aug)
    ref_gs = _substat_es_score(ref_stats) if is_reforgeable(item) else cur_gs
    brief: dict[str, Any] = {
        "id": item.get("id"),
        "code": item.get("code"),
        "gear": gear,
        "gear_zh": catalog.gear_zh(gear),
        "set": set_en,
        "set_zh": f"未知新套装({set_en})" if is_unknown else catalog.set_zh(set_en),
        "set_category": "未知新套装" if is_unknown else SET_EVAL_CATEGORY.get(set_en, "常规"),
        "set_tier": set_tier,
        "rank": rank,
        "rank_zh": catalog.rank_zh(rank),
        "level": effective_level,
        "enhance": int(item.get("enhance") or 0),
        "main_stat": f"{catalog.stat_zh(main_type)} {main.get('value', 0)}",
        "substats_zh": _format_substats_zh(item, catalog),
        "es": cur_es,
        "reforged_es": reforged_es,
        "score_unit": "ES(游戏内估算)",
        "gs": cur_gs,
        "reforged_gs": ref_gs,
        "speed": int(aug.get("Speed") or 0),
        "equipped_by": equipped_by,
        "equipped_by_zh": catalog.hero_zh(equipped_by) if equipped_by else None,
        "locked": is_locked(item),
        "storage": bool(item.get("storage", False)),
    }
    if level_corrected:
        brief["raw_level"] = int(item.get("level") or 0)
        brief["level_corrected"] = True
        brief["level_note"] = "Origin赠送Lv78成品(raw=56修正)"
    if is_unknown:
        brief["unknown_set_warning"] = "未知新套装，建议同步上游数据"
    return brief


def evaluate_enhance_and_reforge(
    raw_items: list[dict[str, Any]],
    catalog: GameCatalog,
    *,
    min_level: int = 85,
    min_enhance: int = 0,
    max_enhance: int = 12,
    top_n: int = 15,
    include_equipped: bool = True,
    target_gs_reforged: int = 66,
    account_profile: dict[str, Any] | None = None,
    herodata_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run v2.1 dual-track (+0~+12 in-game ES + speed chase + K1-K8) & Lv85+15 reforge evaluation."""
    items = [augment_item(dict(it)) for it in raw_items]
    profile = account_profile if account_profile is not None else build_account_profile(items, catalog)

    normal_candidates: list[dict[str, Any]] = []
    manual_review_candidates: list[dict[str, Any]] = []
    stoploss_candidates: list[dict[str, Any]] = []
    speed_candidates: list[dict[str, Any]] = []
    reforge_candidates: list[dict[str, Any]] = []
    plus15_retire_candidates: list[dict[str, Any]] = []

    esh1_lv78_corrected_count = 0
    reforge_filtered_low_es = 0
    locked_items_count = 0

    reforge_min_es = float(profile.get("reforge_min_es", REFORGE_MIN_ES_DEFAULT))
    plus0_delta = float(profile.get("plus0_strictness_delta", 0.0))
    slot_speed_lines: dict[str, dict[str, Any]] = profile.get("slot_speed_lines") or {}

    for item in items:
        effective_level, level_corrected = resolve_effective_level(item)
        if level_corrected:
            esh1_lv78_corrected_count += 1

        locked_flag = is_locked(item)
        if locked_flag:
            locked_items_count += 1

        enhance = int(item.get("enhance") or 0)
        rank = str(item.get("rank") or "Epic")
        gear = str(item.get("gear") or "")
        set_en = str(item.get("set") or "")
        main_type = str((item.get("main") or {}).get("type") or "")
        equipped = bool(item.get("equippedById")) or (
            str(item.get("ingameEquippedId") or "") not in ("", "undefined", "None", "null")
        )
        set_tier = _classify_set_tier(set_en, gear, profile)
        is_unknown_set = set_tier == "unknown"
        is_scarce = set_tier in ("scarce", "unknown")

        if not include_equipped and equipped:
            continue

        cur_es = estimate_ingame_es(item, effective_level, use_reforged=False)
        ref_es = estimate_ingame_es(item, effective_level, use_reforged=True)
        aug = _stats_dict_from_item(item, use_reforged=False)
        ref_stats = _stats_dict_from_item(item, use_reforged=True)
        cur_spd = int(aug.get("Speed") or 0)
        ref_spd = int(ref_stats.get("Speed") or cur_spd) if is_reforgeable(item) else cur_spd
        slot_spd_cut = int(
            slot_speed_lines.get(gear, {}).get(
                "spd_protect_line",
                REFORGE_MIN_SPEED_HARD_PROTECT,
            )
        )
        is_high_spd_15 = (cur_spd >= REFORGE_MIN_SPEED_HARD_PROTECT) or (ref_spd >= slot_spd_cut)
        is_p15_scarce_protected = is_scarce or (
            set_en in HIGH_VALUE_RELAXED_SETS and gear == "Boots" and main_type == "Speed"
        )

        # --- Track C: Lv85+15 Reforge priority & +15 low-score retirement audit ---
        if enhance >= 15:
            if is_reforgeable_now(item):
                cur_gs = _substat_es_score(aug)
                ref_gs = _substat_es_score(ref_stats)
                gs_gain = round(ref_gs - cur_gs, 1)
                spd_gain = ref_spd - cur_spd

                # v2.1: Filter by Lv90 reforged ES (< reforge_min_es) AND NOT high-speed protected (cur>=12 or ref>=slot_cut)
                if ref_es < reforge_min_es and not is_high_spd_15 and not is_unknown_set:
                    reforge_filtered_low_es += 1
                    if not equipped and not locked_flag and not is_p15_scarce_protected:
                        retire_entry = _item_brief(
                            item,
                            catalog,
                            effective_level=effective_level,
                            level_corrected=level_corrected,
                            cur_es=cur_es,
                            reforged_es=ref_es,
                            set_tier=set_tier,
                        )
                        retire_entry.update(
                            {
                                "action": "可淘汰低分+15",
                                "reforged_speed": ref_spd,
                                "reason": (
                                    f"Lv90重铸预期ES={ref_es}<{reforge_min_es} 且速度({cur_spd}->{ref_spd})未达保护线({slot_spd_cut})，"
                                    "未穿戴且未锁定，建议逐步清退"
                                ),
                            }
                        )
                        plus15_retire_candidates.append(retire_entry)
                    continue

                arch_name, synergy, main_mult = _best_archetype_synergy(item)

                main_bonus = 0.0
                if gear == "Boots" and main_type == "Speed":
                    main_bonus = 10.0
                elif gear in ("Necklace", "Ring", "Boots") and main_type in GOOD_RIGHT_MAINS.get(gear, set()):
                    main_bonus = 4.0

                priority_score = (
                    ref_gs * 1.15
                    + gs_gain * 1.8
                    + spd_gain * 4.5
                    + (ref_spd * 0.7 if is_high_spd_15 else 0.0)
                    + main_bonus
                    + (5.0 if equipped else 0.0)
                    + (SPEED_CHASE_BONUS_SETS.get(set_en, 0.0) * 0.4)
                ) * (0.65 + 0.35 * synergy) * main_mult

                reasons: list[str] = [f"重铸后ES {cur_es}->{ref_es} / GS {cur_gs}->{ref_gs}(+{gs_gain})"]
                if spd_gain > 0 or is_high_spd_15:
                    spd_note = (
                        f"速度 {cur_spd}->{ref_spd}(+{spd_gain})"
                        if spd_gain > 0
                        else f"高速硬保护(当前{cur_spd}/重铸{ref_spd}≥{min(12, slot_spd_cut)})"
                    )
                    reasons.append(spd_note)
                if gear == "Boots" and main_type == "Speed":
                    reasons.append("速度主属鞋40->45")
                if equipped:
                    reasons.append(f"已装备于{catalog.hero_zh(item.get('equippedByName'))}")
                if is_unknown_set:
                    reasons.append("未知新套装，建议同步上游数据")

                tier = (
                    "S级优先重铸"
                    if (ref_es >= 95.0 or ref_spd >= 18 or priority_score >= 115)
                    else ("A级值得重铸" if (ref_es >= 88.0 or ref_spd >= 15 or priority_score >= 95) else "B级按需重铸")
                )
                entry = _item_brief(
                    item,
                    catalog,
                    effective_level=effective_level,
                    level_corrected=level_corrected,
                    cur_es=cur_es,
                    reforged_es=ref_es,
                    set_tier=set_tier,
                )
                entry.update(
                    {
                        "tier": tier,
                        "priority_score": round(priority_score, 1),
                        "gs_gain": gs_gain,
                        "es_gain": round(ref_es - cur_es, 1),
                        "reforged_speed": ref_spd,
                        "speed_gain": spd_gain,
                        "material": item.get("material", "Hunt"),
                        "archetype": arch_name,
                        "synergy": synergy,
                        "reason": "；".join(reasons),
                    }
                )
                reforge_candidates.append(entry)
            else:
                # Non-reforgeable +15 (Lv70/78/88/90): audit low-score unlocked unequipped pieces
                if not equipped and not locked_flag and not is_high_spd_15 and not is_unknown_set:
                    low_old = effective_level <= 80 and _substat_es_score(aug) < 60.0
                    low_hi = effective_level >= 85 and cur_es < reforge_min_es and not is_p15_scarce_protected
                    if low_old or low_hi:
                        retire_entry = _item_brief(
                            item,
                            catalog,
                            effective_level=effective_level,
                            level_corrected=level_corrected,
                            cur_es=cur_es,
                            reforged_es=ref_es,
                            set_tier=set_tier,
                        )
                        retire_entry.update(
                            {
                                "action": "可淘汰低分+15",
                                "reforged_speed": cur_spd,
                                "reason": (
                                    f"Lv{effective_level}+15 估ES={cur_es}(GS={_substat_es_score(aug)}) 且速度{cur_spd}未达保护线，"
                                    "未穿戴且未锁定，建议逐步清退"
                                ),
                            }
                        )
                        plus15_retire_candidates.append(retire_entry)
            continue

        # --- Tracks A & B: 0 <= enhance < 15 Enhancement evaluation ---
        if enhance < min_enhance or enhance > max_enhance:
            if not (effective_level <= 84 and 0 <= enhance < 15 and min_enhance == 0):
                continue

        brief = _item_brief(
            item,
            catalog,
            effective_level=effective_level,
            level_corrected=level_corrected,
            cur_es=cur_es,
            reforged_es=ref_es,
            set_tier=set_tier,
        )

        # Gate 1 (Quality FIRST): Rare / Good / Normal -> immediate stop-loss
        if rank in ("Rare", "Good", "Normal"):
            sl_entry = dict(brief)
            sl_entry.update(
                {
                    "action": "止损分解",
                    "stoploss_type": "低品质拦截",
                    "priority_score": 0.0,
                    "projected_gs_15": brief["gs"],
                    "projected_reforged_gs": brief["gs"],
                    "projected_es_15": cur_es,
                    "reason": f"低品质拦截：Lv{effective_level} {catalog.rank_zh(rank)}({rank})装备词条上限过低，直接止损",
                }
            )
            stoploss_candidates.append(sl_entry)
            continue

        flat_count = sum(1 for s in (item.get("substats") or []) if str(s.get("type") or "") in FLAT_STATS)
        set_conflict_reason = _check_set_main_conflict(set_en, gear, main_type, catalog)

        # Gate 2: <=Lv84 strict gate covering 0 <= enh < 15 (except high-jump Track B speed chase)
        if effective_level <= 84:
            spd_eval_low = _evaluate_speed_track(
                item,
                effective_level,
                cur_es=cur_es,
                flat_count=flat_count,
                has_hard_conflict=bool(set_conflict_reason),
                catalog=catalog,
                account_profile=profile,
            )
            if spd_eval_low and spd_eval_low["passed"]:
                spd_entry = dict(brief)
                spd_entry.update(
                    {
                        "tier": spd_eval_low["tier"],
                        "action": spd_eval_low["action"],
                        "speed_score": spd_eval_low["speed_score"],
                        "speed_roll_chances": spd_eval_low["speed_roll_chances"],
                        "max_possible_spd_15": spd_eval_low["max_possible_spd_15"],
                        "max_possible_reforged_spd": spd_eval_low["max_possible_reforged_spd"],
                        "reason": spd_eval_low["reason"],
                    }
                )
                speed_candidates.append(spd_entry)
            elif is_unknown_set:
                mr_entry = dict(brief)
                mr_entry.update(
                    {
                        "action": "人工复核(未知新套装保护)",
                        "priority_score": 0.0,
                        "reason": f"未知新套装({set_en})默认按稀缺套保护，绝不误杀；建议同步上游数据",
                    }
                )
                manual_review_candidates.append(mr_entry)
            else:
                sl_entry = dict(brief)
                note = "（Origin Lv78修正）" if level_corrected else ""
                sl_entry.update(
                    {
                        "action": "止损分解",
                        "stoploss_type": "低等级拦截",
                        "priority_score": 0.0,
                        "projected_gs_15": brief["gs"],
                        "projected_reforged_gs": brief["gs"],
                        "projected_es_15": cur_es,
                        "reason": f"低等级拦截：Lv{effective_level}+{enhance}{note} (≤Lv84, 0≤enh<15) 且未达高跳赌速线，直接止损",
                    }
                )
                stoploss_candidates.append(sl_entry)
            continue

        if effective_level < min_level:
            continue

        # --- Lv85+ Epic / Heroic dual-track evaluation ---
        stage = min(_enhance_stage(enhance), 12)
        cur_gs = brief["gs"]
        steps_left, _ = _remaining_rolls(rank, enhance)
        avg_per_roll = AVG_GS_PER_ROLL_88 if effective_level >= 88 else AVG_GS_PER_ROLL_85
        projected_gs_15 = round(cur_gs + steps_left * avg_per_roll, 1)
        est_reforge_bonus = 11.5 if is_reforgeable(item) else 0.0
        projected_reforged_gs = round(projected_gs_15 + est_reforge_bonus, 1)
        projected_es_15 = round(
            cur_es
            + steps_left * avg_per_roll
            + (_main_es_contribution(effective_level, 15) - _main_es_contribution(effective_level, enhance)),
            1,
        )
        projected_reforged_es = round(
            projected_es_15 + (est_reforge_bonus + 2.5 if is_reforgeable(item) else 0.0),
            1,
        )

        arch_name, synergy, main_mult = _best_archetype_synergy(item)
        bad_right_main = gear in GOOD_RIGHT_MAINS and main_type not in GOOD_RIGHT_MAINS[gear]
        eff_res_split, eff_res_reason = _check_eff_res_split_stoploss(item, effective_level)

        green_es, yellow_es, tier_profile = _get_track_a_thresholds(
            item=item,
            rank=rank,
            effective_level=effective_level,
            stage=stage,
            set_en=set_en,
            gear=gear,
            main_type=main_type,
            flat_count=flat_count,
            set_tier=set_tier,
            account_profile=profile,
        )

        # Evaluate Track B (speed gambling) first so valid speed pieces are never wrongly sent to dismantle
        spd_eval = _evaluate_speed_track(
            item,
            effective_level,
            cur_es=cur_es,
            flat_count=flat_count,
            has_hard_conflict=bool(set_conflict_reason),
            catalog=catalog,
            account_profile=profile,
        )
        speed_passed = bool(spd_eval and spd_eval["passed"])
        if speed_passed and spd_eval is not None:
            spd_entry = dict(brief)
            spd_entry.update(
                {
                    "tier": spd_eval["tier"],
                    "action": spd_eval["action"],
                    "speed_score": spd_eval["speed_score"],
                    "speed_roll_chances": spd_eval["speed_roll_chances"],
                    "max_possible_spd_15": spd_eval["max_possible_spd_15"],
                    "max_possible_reforged_spd": spd_eval["max_possible_reforged_spd"],
                    "reason": spd_eval["reason"],
                }
            )
            speed_candidates.append(spd_entry)

        # Evaluate exact K1-K8 cross-track safety nets
        k_hits = _evaluate_k_rules(
            item,
            cur_es=cur_es,
            yellow_es=yellow_es,
            stage=stage,
            has_hard_conflict=bool(set_conflict_reason),
            bad_right_main=bad_right_main,
            eff_res_split=eff_res_split,
        )
        k8_hit = next((h for h in k_hits if h[0] == "K8"), None)
        primary_k = k8_hit or (k_hits[0] if k_hits else None)

        # v2.1 Heroic +0 non-speed strict gate: 0 flats + 3 cohesive + ES >= 22.0(+delta)
        heroic_plus0_fail_reason: str | None = None
        if rank == "Heroic" and stage == 0 and not speed_passed:
            heroic_cut0 = round(22.0 + plus0_delta, 1)
            if flat_count >= 1:
                heroic_plus0_fail_reason = f"Lv{effective_level}紫装+0非赌速含{flat_count}条固定值(要求0固定值)，止损"
            elif not _non_flat_three_synergized(item):
                heroic_plus0_fail_reason = f"Lv{effective_level}紫装+0非赌速3条副词条不同向协同(或与右三主属不兼容)，止损"
            elif cur_es < heroic_cut0:
                heroic_plus0_fail_reason = f"Lv{effective_level}紫装+0非赌速估算ES={cur_es}低于{heroic_cut0}，止损"

        # v2.1 single-flat Lv85 Epic stage-split check (exact parity with gear_eval.py):
        # - stage == 0: strictly require 3 cohesive non-flat + est ES >= 28.0(+delta)
        # - stage in (3, 6, 9, 12): never mis-kill 0-roll flat WIP that passes green or yellow+K1-K8;
        #   stop-loss if flat absorbed rolls>=2 or below green without K1-K8 (scarce gets 1.0 yellow grace -> manual review)
        single_flat_fail_reason: str | None = None
        single_flat_manual_reason: str | None = None
        if rank == "Epic" and effective_level <= 85 and flat_count == 1 and k8_hit is None:
            if stage == 0:
                sf_cut0 = round(28.0 + plus0_delta, 1)
                if not _non_flat_three_synergized(item):
                    single_flat_fail_reason = "85红装+0含1条固定值且其余3条非同向协同(或与右三主属不兼容)，常规轨止损"
                elif cur_es < sf_cut0:
                    single_flat_fail_reason = f"85红装+0含1条固定值，估算ES={cur_es}低于绿线{sf_cut0}，常规轨止损"
            elif stage in (3, 6, 9, 12):
                flat_sub = next(s for s in (item.get("substats") or []) if str(s.get("type") or "") in FLAT_STATS)
                flat_rolls = _sub_rolls(flat_sub, effective_level)
                if flat_rolls >= 2:
                    single_flat_fail_reason = f"单固定值85红+{stage}固定值已吸收跳数(rolls={flat_rolls}≥2)，常规轨止损"
                elif cur_es < green_es and not (cur_es >= yellow_es and k_hits):
                    if is_scarce and cur_es >= round(yellow_es - SCARCE_YELLOW_ES_GRACE, 1):
                        single_flat_manual_reason = (
                            f"稀缺套({brief['set_zh']})单固定值0跳+{stage}估ES={cur_es}接近绿/黄线，降级人工复核"
                        )
                    else:
                        single_flat_fail_reason = (
                            f"单固定值85红+{stage}估ES={cur_es}未达绿线{green_es}且无跨界保底，常规轨止损"
                        )

        # v2.1 0-flat four-uncohesive +0 Epic gate (not speed, not pure support quartet, no 3 cohesive stats)
        epic_plus0_uncohesive = (
            rank == "Epic"
            and stage == 0
            and flat_count == 0
            and not speed_passed
            and not has_plus0_synergy(item)
        )

        # Track A decision
        normal_score = (projected_reforged_es * (0.55 + 0.45 * synergy) + (3.0 if rank == "Epic" else 0.0)) * main_mult
        stoploss_type: str | None = None
        k_rule_code: str | None = None
        manual_review = False

        if k8_hit is not None:
            k_rule_code = "K8"
            action = "跨界保底(K8单条极值)"
            reason = f"{k8_hit[1]}（当前+{enhance}估算ES={cur_es} / GS={cur_gs}）"
            normal_score += 18.0
        elif set_conflict_reason:
            action = "止损分解"
            stoploss_type = "套装主属强冲突"
            reason = set_conflict_reason + ("（已转入赌速轨评估）" if speed_passed else "，且无4速赌速价值，直接止损")
        elif bad_right_main:
            action = "止损分解"
            stoploss_type = "右三件固定主属"
            reason = f"右三件固定主属({catalog.stat_zh(main_type)})" + (
                "，常规轨不推荐（仅走赌速轨）" if speed_passed else "，且无赌速价值，直接止损"
            )
        elif flat_count >= 2:
            action = "止损分解"
            stoploss_type = "双固定值副词条"
            reason = f"含{flat_count}条固定值副词条" + ("（仅走赌速轨）" if speed_passed else "且无赌速价值，直接止损")
        elif eff_res_split:
            action = "止损分解"
            stoploss_type = "命抗双向分叉"
            reason = eff_res_reason
        elif heroic_plus0_fail_reason:
            action = "止损分解"
            stoploss_type = "紫装+0未达标"
            reason = heroic_plus0_fail_reason
        elif single_flat_manual_reason:
            manual_review = True
            action = "人工复核(未知新套装保护)" if is_unknown_set else "人工复核(稀缺套保护)"
            reason = single_flat_manual_reason
        elif single_flat_fail_reason:
            action = "止损分解"
            stoploss_type = "单固定值未达标"
            reason = single_flat_fail_reason
        elif epic_plus0_uncohesive:
            if is_scarce:
                manual_review = True
                action = "人工复核(未知新套装保护)" if is_unknown_set else "人工复核(稀缺套保护)"
                extra_warn = "；未知新套装，建议同步上游数据" if is_unknown_set else ""
                reason = (
                    f"+0红装无固定值但任意3条副词条不协同(四不像，估ES={cur_es})，"
                    f"因属稀缺套({brief['set_zh']})降级人工复核{extra_warn}"
                )
            else:
                action = "止损分解"
                stoploss_type = "四不像无协同"
                reason = f"+0红装无固定值但任意3条副词条不协同(四不像，估ES={cur_es}，非赌速/非纯辅四件套)，直接止损"
        elif cur_es >= green_es:
            grace_note = "；+0命抗纯辅/速度鞋保留观察" if _is_eff_res_pure_support_plus0(item) else ""
            if cur_es >= green_es + 3.0 or synergy >= 0.72:
                action = "优先强化"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}(≥绿线{green_es})，"
                    f"预计+15重铸ES≈{projected_reforged_es}(GS≈{projected_reforged_gs})，"
                    f"契合{arch_name}({int(synergy * 100)}%){grace_note}"
                )
            else:
                action = "继续强化(+3/+6观察)"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}(≥绿线{green_es})，"
                    f"建议追下一跳观察词条方向{grace_note}"
                )
        elif stage >= 3 and cur_es >= yellow_es:
            if primary_k is not None:
                k_rule_code = primary_k[0]
                action = f"跨界保底({primary_k[0]})"
                reason = f"{primary_k[1]}；当前+{enhance}估算ES={cur_es}(黄灯{yellow_es}..{round(green_es - 0.1, 1)})"
                normal_score += 8.0
            else:
                action = "观望/按需强化(黄灯)"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}(处于黄灯区{yellow_es}~{round(green_es - 0.1, 1)})，"
                    f"按库存按需强化，下一跳未达绿线即止损"
                )
        else:
            if is_scarce and cur_es >= round(yellow_es - SCARCE_YELLOW_ES_GRACE, 1):
                manual_review = True
                action = "人工复核(未知新套装保护)" if is_unknown_set else "人工复核(稀缺套保护)"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}距黄线{yellow_es}差≤{SCARCE_YELLOW_ES_GRACE}分，"
                    f"因属稀缺套({brief['set_zh']})降级人工复核防误杀"
                )
            else:
                action = "止损分解"
                stoploss_type = "低于ES止损线"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}低于止损线{yellow_es}"
                    f"(绿线{green_es}，当前GS={cur_gs})"
                )

        # Future-patch unknown set hard shield: NEVER auto-dismantle Lv85+ Epic/Heroic unknown sets
        if is_unknown_set and action == "止损分解" and not speed_passed:
            manual_review = True
            stoploss_type = None
            action = "人工复核(未知新套装保护)"
            reason = f"未知新套装({set_en})默认按稀缺套保护，绝不误杀；建议同步上游数据（原判：{reason}）"

        normal_entry = dict(brief)
        normal_entry.update(
            {
                "action": action,
                "priority_score": round(normal_score, 1),
                "remaining_rolls": steps_left,
                "es_threshold_green": green_es,
                "es_threshold_yellow": yellow_es,
                "projected_es_15": projected_es_15,
                "projected_reforged_es": projected_reforged_es,
                "projected_gs_15": projected_gs_15,
                "projected_reforged_gs": projected_reforged_gs,
                "archetype": arch_name,
                "synergy": synergy,
                "k_rule": k_rule_code,
                "k_rules": [code for code, _ in k_hits],
                "reason": reason,
            }
        )
        if stoploss_type:
            normal_entry["stoploss_type"] = stoploss_type

        if manual_review:
            if not speed_passed:
                manual_review_candidates.append(normal_entry)
        elif action == "止损分解":
            # Never put an active speed-chase candidate into the dismantle stoploss list
            if not speed_passed:
                stoploss_candidates.append(normal_entry)
        else:
            normal_candidates.append(normal_entry)

    normal_candidates.sort(key=lambda x: (x["priority_score"], x["es"], x["projected_reforged_es"]), reverse=True)
    manual_review_candidates.sort(key=lambda x: (x["es"], x["enhance"]), reverse=True)
    stoploss_candidates.sort(key=lambda x: (x["es"], -x["enhance"]))
    speed_candidates.sort(key=lambda x: (x["speed_score"], x["speed"], x["max_possible_reforged_spd"]), reverse=True)
    reforge_candidates.sort(key=lambda x: (x["priority_score"], x["reforged_es"], x["gs_gain"]), reverse=True)
    plus15_retire_candidates.sort(key=lambda x: (x["reforged_es"], x["speed"]))

    hd_info = herodata_status if herodata_status is not None else _inspect_catalog_herodata_stale(catalog)
    hd_warnings = list(hd_info.get("warnings") or [])
    unknown_sets = list(profile.get("unknown_sets") or [])
    if unknown_sets:
        hd_warnings.append(
            f"检测到未知新套装({', '.join(unknown_sets)})，已默认按稀缺套保护防误杀，建议运行 python scripts/sync_upstream.py sync 同步上游数据。"
        )

    public_profile = {k: v for k, v in profile.items() if not k.startswith("_")}

    return {
        "summary": {
            "rule_version": RULE_VERSION,
            "game_baseline": GAME_BASELINE,
            "score_unit": "ES(游戏内估算，重铸榜同时提供GS与Lv90重铸ES)",
            "total_items_scanned": len(items),
            "esh1_lv78_corrected_count": esh1_lv78_corrected_count,
            "locked_items_count": locked_items_count,
            "enhance_normal_candidates": len(normal_candidates),
            "enhance_manual_review_candidates": len(manual_review_candidates),
            "enhance_stoploss_candidates": len(stoploss_candidates),
            "enhance_speed_candidates": len(speed_candidates),
            "reforgeable_lv85_plus15": len(reforge_candidates),
            "reforge_filtered_low_gs": reforge_filtered_low_es,
            "reforge_filtered_low_es": reforge_filtered_low_es,
            "plus15_retire_candidates": len(plus15_retire_candidates),
            "unknown_sets_detected": unknown_sets,
            "herodata_stale": bool(hd_info.get("herodata_stale", False)),
            "herodata_warnings": hd_warnings,
            "account_profile": public_profile,
            "params": {
                "min_level": min_level,
                "min_enhance": min_enhance,
                "max_enhance": max_enhance,
                "target_gs_reforged": target_gs_reforged,
                "include_equipped": include_equipped,
            },
        },
        "enhance_normal_top": normal_candidates[:top_n],
        "enhance_manual_review_top": manual_review_candidates[:top_n],
        "enhance_speed_top": speed_candidates[:top_n],
        "enhance_stoploss_top": stoploss_candidates[:top_n],
        "reforge_top": reforge_candidates[:top_n],
        "plus15_retire_top": plus15_retire_candidates[:top_n],
    }

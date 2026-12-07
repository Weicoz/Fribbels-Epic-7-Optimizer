"""Gear enhancement stop-loss (in-game ES Track A + speed-chase Track B + K1-K8) & Lv85+15 reforge evaluator."""

from __future__ import annotations

from typing import Any

from local_mcp.augmenter import (
    augment_item,
    is_reforgeable,
    is_reforgeable_now,
    resolve_effective_level,
)
from local_mcp.i18n import GameCatalog

# Average substat score gained per roll (~6.0 on Lv85, ~6.8 on Lv88)
AVG_GS_PER_ROLL_85 = 6.0
AVG_GS_PER_ROLL_88 = 6.8

# Max main-stat contribution to in-game Equipment Score (ES) at +15 by gear level
MAIN_ES_MAX_BY_LEVEL: dict[int, float] = {
    90: 30.0,
    88: 28.0,
    85: 25.0,
    80: 23.0,
    78: 22.0,
    75: 21.0,
    70: 20.0,
}

FLAT_STATS: set[str] = {"Attack", "Defense", "Health"}
PERCENT_CORE_STATS: set[str] = {
    "AttackPercent",
    "DefensePercent",
    "HealthPercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
}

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

# Sets relaxed to +0 >= 25 ES on Lv85 Epic gear
HIGH_VALUE_RELAXED_SETS: set[str] = {"ImmunitySet", "TorrentSet", "PenetrationSet"}

# Ordinary / lower-synergy sets requiring +0 >= 28 ES on Lv85 Epic without strong synergy
ORDINARY_SETS: set[str] = {
    "HealthSet",
    "DefenseSet",
    "AttackSet",
    "CriticalSet",
    "HitSet",
    "ResistSet",
    "UnitySet",
    "RevengeSet",
}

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
            "Attack": 0.09,
        },
    },
    {
        "name": "战士(Bruiser)",
        "Necklace": {"CriticalHitChancePercent", "CriticalHitDamagePercent", "HealthPercent", "DefensePercent"},
        "Ring": {"HealthPercent", "DefensePercent", "AttackPercent"},
        "Boots": {"Speed", "HealthPercent", "DefensePercent"},
        "stats": {
            "HealthPercent",
            "DefensePercent",
            "CriticalHitChancePercent",
            "CriticalHitDamagePercent",
            "Speed",
            "AttackPercent",
        },
        "weights": {
            "HealthPercent": 1.0,
            "DefensePercent": 0.9,
            "CriticalHitChancePercent": 1.6,
            "CriticalHitDamagePercent": 1.14,
            "Speed": 1.8,
            "AttackPercent": 0.7,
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
            "Health": 0.02,
            "Defense": 0.167,
        },
    },
    {
        "name": "高速控制(Debuff)",
        "Necklace": {"HealthPercent", "DefensePercent", "CriticalHitChancePercent", "AttackPercent"},
        "Ring": {"EffectivenessPercent", "HealthPercent", "AttackPercent"},
        "Boots": {"Speed"},
        "stats": {"Speed", "EffectivenessPercent", "HealthPercent", "DefensePercent"},
        "weights": {
            "Speed": 2.2,
            "EffectivenessPercent": 1.1,
            "HealthPercent": 0.85,
            "DefensePercent": 0.8,
        },
    },
]

# Track A in-game ES thresholds by (rank, level_tier) -> stage -> (green, yellow)
TRACK_A_ES_THRESHOLDS_85_EPIC: dict[int, tuple[int, int]] = {
    0: (26, 26),
    3: (38, 35),
    6: (49, 45),
    9: (60, 56),
    12: (71, 67),
}
TRACK_A_ES_THRESHOLDS_85_HEROIC: dict[int, tuple[int, int]] = {
    0: (22, 22),
    3: (32, 30),
    6: (43, 40),
    9: (54, 51),
    12: (66, 62),
}
TRACK_A_ES_THRESHOLDS_88_EPIC: dict[int, tuple[int, int]] = {
    0: (29, 29),
    3: (40, 37),
    6: (52, 48),
    9: (64, 60),
    12: (76, 72),
}

# Reforge recommendation minimum thresholds
REFORGE_MIN_GS = 55
REFORGE_MIN_SPEED_OVERRIDE = 13


def _main_es_contribution(level: int, enhance: int) -> float:
    """Estimate main-stat contribution to in-game Equipment Score (ES) by level & enhance."""
    clamped_enh = max(0, min(int(enhance), 15))
    if level in MAIN_ES_MAX_BY_LEVEL:
        max_main = MAIN_ES_MAX_BY_LEVEL[level]
    elif level >= 90:
        max_main = 30.0
    elif level >= 88:
        max_main = 28.0
    elif level >= 85:
        max_main = 25.0
    elif level >= 78:
        max_main = 22.0
    elif level >= 70:
        max_main = 20.0
    else:
        max_main = max(10.0, round(level * 25.0 / 85.0, 1))
    return max_main * (0.2 + 0.8 * (clamped_enh / 15.0))


def _substat_es_score(stats: dict[str, Any]) -> float:
    """In-game ES substat score calculation."""
    atk_p = float(stats.get("AttackPercent", 0) or 0)
    def_p = float(stats.get("DefensePercent", 0) or 0)
    hp_p = float(stats.get("HealthPercent", 0) or 0)
    res_p = float(stats.get("EffectResistancePercent", 0) or 0)
    eff_p = float(stats.get("EffectivenessPercent", 0) or 0)
    spd = float(stats.get("Speed", 0) or 0)
    cd = float(stats.get("CriticalHitDamagePercent", 0) or 0)
    cr = float(stats.get("CriticalHitChancePercent", 0) or 0)
    atk_f = float(stats.get("Attack", 0) or 0) * 0.1
    def_f = float(stats.get("Defense", 0) or 0) * (1.0 / 6.0)
    hp_f = float(stats.get("Health", 0) or 0) * 0.02
    return atk_p + def_p + hp_p + res_p + eff_p + spd * 2.0 + cd * (8.0 / 7.0) + cr * 1.6 + atk_f + def_f + hp_f


def estimate_ingame_es(
    item: dict[str, Any],
    effective_level: int,
    *,
    use_reforged: bool = False,
) -> int:
    """Calibrated in-game Equipment Score (ES) aligned with level (70/78/85/88/90) and enhance."""
    if use_reforged and is_reforgeable(item):
        stats = item.get("reforgedStats") or item.get("augmentedStats") or {}
        sub_es = _substat_es_score(stats)
        main_es = _main_es_contribution(90, 15)
        return int(round(sub_es + main_es))
    stats = item.get("augmentedStats") or {}
    enhance = int(item.get("enhance") or 0)
    sub_es = _substat_es_score(stats)
    main_es = _main_es_contribution(effective_level, enhance)
    return int(round(sub_es + main_es))


def _enhance_stage(enhance: int) -> int:
    """Bucket enhance level to 0 / 3 / 6 / 9 / 12."""
    clamped = max(0, min(int(enhance), 12))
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
    if gear == "Boots" and main_type == "Speed":
        return True
    sub_types = set(subs.keys())
    return sub_types.issubset({"HealthPercent", "DefensePercent", "EffectivenessPercent", "EffectResistancePercent", "Speed"})


def _check_eff_res_split_stoploss(item: dict[str, Any]) -> tuple[bool, str]:
    """Only veto Eff%+Res% when enhance >= 6 AND both stats have rolled (rolls >= 2)."""
    enhance = int(item.get("enhance") or 0)
    if enhance < 6:
        return False, ""
    subs = _substat_map(item)
    eff = subs.get("EffectivenessPercent")
    res = subs.get("EffectResistancePercent")
    if not eff or not res:
        return False, ""
    eff_rolls = int(eff.get("rolls") or 1)
    res_rolls = int(res.get("rolls") or 1)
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
    """Check whether the 3 non-flat substats on a 1-flat Epic piece share a coherent archetype direction."""
    subs = [str(s.get("type") or "") for s in (item.get("substats") or []) if str(s.get("type") or "") not in FLAT_STATS]
    if len(subs) < 3:
        return False
    sub_set = set(subs)
    for arch in ARCHETYPES:
        if sub_set.issubset(arch["stats"]):
            return True
    # Also allow +0 pure support HP%+Def%+Eff%/Res%+Spd combinations
    if int(item.get("enhance") or 0) == 0 and sub_set.issubset(
        {"HealthPercent", "DefensePercent", "EffectivenessPercent", "EffectResistancePercent", "Speed"}
    ):
        return True
    return False


def _best_archetype_synergy(item: dict[str, Any]) -> tuple[str, float, float]:
    """Return (best_archetype_name, synergy_ratio 0..1, main_penalty_multiplier)."""
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    aug = item.get("augmentedStats") or {}
    total_wss = max(float(item.get("wss") or 0), 1.0)
    keep_eff_res_grace = _is_eff_res_pure_support_plus0(item)

    best_name = "通用"
    best_score = -1.0
    best_ratio = 0.5
    best_main_ok = 1.0

    for arch in ARCHETYPES:
        useful = sum(float(aug.get(st, 0) or 0) * w for st, w in arch["weights"].items())
        # At +0, do not penalize Speed boots or pure support HP%+Def%+Eff%+Res% for carrying both Eff and Res
        if keep_eff_res_grace and arch["name"] in ("坦克/辅助(Tank/Support)", "高速控制(Debuff)"):
            other_stat = "EffectivenessPercent" if arch["name"] == "坦克/辅助(Tank/Support)" else "EffectResistancePercent"
            useful += float(aug.get(other_stat, 0) or 0) * 0.75
        ratio = min(1.0, useful / total_wss)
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


def _get_track_a_thresholds(
    *,
    rank: str,
    effective_level: int,
    stage: int,
    set_en: str,
    gear: str,
    main_type: str,
    synergy: float,
    flat_count: int,
) -> tuple[int, int, str]:
    """Return (green_es, yellow_es, profile_label). Quality check strictly precedes level check."""
    # Quality check FIRST: Heroic Lv88 must NOT inherit Epic Lv88 thresholds.
    if rank == "Heroic":
        green, yellow = TRACK_A_ES_THRESHOLDS_85_HEROIC[stage]
        return green, yellow, f"Lv{effective_level}紫装"

    # Epic gear: distinguish Lv88+ vs Lv85
    if effective_level >= 88:
        green, yellow = TRACK_A_ES_THRESHOLDS_88_EPIC[stage]
        return green, yellow, f"Lv{effective_level}红装"

    green, yellow = TRACK_A_ES_THRESHOLDS_85_EPIC[stage]
    if stage == 0:
        if flat_count == 1:
            return 28, 28, "Lv85红装(单固定值)"
        if set_en in HIGH_VALUE_RELAXED_SETS or (gear == "Boots" and main_type == "Speed"):
            return 25, 25, "Lv85红装(高价值套/速度鞋放宽)"
        if set_en in ORDINARY_SETS and synergy < 0.78:
            return 28, 28, "Lv85红装(无协同普通套)"
        if synergy < 0.68:
            return 28, 28, "Lv85红装(低协同)"
    return green, yellow, "Lv85红装"


def _evaluate_speed_track(
    item: dict[str, Any],
    effective_level: int,
    catalog: GameCatalog,
) -> dict[str, Any] | None:
    """Evaluate Track B (speed gambling). Boots NEVER enter Track B."""
    gear = str(item.get("gear") or "")
    if gear == "Boots":
        return None

    cur_spd = int((item.get("augmentedStats") or {}).get("Speed") or 0)
    if cur_spd <= 0:
        return None

    rank = str(item.get("rank") or "Epic")
    if rank not in ("Epic", "Heroic"):
        return None

    enhance = int(item.get("enhance") or 0)
    stage = _enhance_stage(enhance)
    set_en = str(item.get("set") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    spd_sub = _substat_map(item).get("Speed") or {}
    spd_rolls = int(spd_sub.get("rolls") or 1)

    steps_left, existing_steps_left = _remaining_rolls(rank, enhance)
    is_epic = rank == "Epic"
    max_spd_roll = 5 if effective_level >= 88 else 4
    avg_spd_hit = 3.5 if effective_level >= 88 else 3.0
    spd_chances = steps_left if is_epic else existing_steps_left
    max_possible_spd = cur_spd + spd_chances * max_spd_roll
    reforge_spd_est = 4 if (is_reforgeable(item) and max_possible_spd >= 16) else (3 if is_reforgeable(item) else 0)
    max_reforged_spd = max_possible_spd + reforge_spd_est

    is_flat_right = gear in ("Necklace", "Ring") and main_type in FLAT_STATS

    passed = False
    is_s_tier = False
    force_max_reforge = False
    track_rule = ""

    if effective_level <= 84:
        # <=Lv84: only +0 >= 4 spd Epic/Heroic (or already high speed rolls on higher enhance)
        min_by_stage = {0: 4, 3: 7, 6: 10, 9: 12, 12: 14}
        s_by_stage = {0: 4, 3: 8, 6: 12, 9: 14, 12: 16}
        req = min_by_stage[stage]
        passed = cur_spd >= req
        is_s_tier = cur_spd >= s_by_stage[stage]
        track_rule = f"≤Lv84赌速特例(Lv{effective_level}, 要求≥{req}速)"
    elif is_flat_right:
        # Right-side flat main: start only at 4 spd, stop at +3 if no speed roll; +9>=11 or +12>=13 NEVER stop-loss
        if stage == 0:
            passed = cur_spd >= 4
            is_s_tier = False
            track_rule = "右三件固定主属赌速(+0仅4速起)"
        elif stage == 3:
            passed = cur_spd >= 6 and spd_rolls >= 2
            is_s_tier = cur_spd >= 8
            track_rule = "右三件固定主属赌速(+3必须跳速)"
        elif stage == 6:
            passed = cur_spd >= 9
            is_s_tier = cur_spd >= 11
            track_rule = "右三件固定主属赌速(+6≥9速)"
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
    elif rank == "Heroic":
        # Quality first: Lv85/88 Heroic rules
        if gear in ("Weapon", "Helmet"):
            min_by_stage = {0: 3, 3: 6, 6: 9, 9: 12, 12: 12}
            s_by_stage = {0: 4, 3: 8, 6: 11, 9: 14, 12: 14}
            req = min_by_stage[stage]
            passed = cur_spd >= req
            is_s_tier = cur_spd >= s_by_stage[stage]
            track_rule = f"紫装武/头放开3速起赌(+{stage}≥{req}速)"
        else:
            min_by_stage = {0: 4, 3: 7, 6: 11, 9: 14, 12: 14}
            s_by_stage = {0: 4, 3: 8, 6: 12, 9: 15, 12: 16}
            req = min_by_stage[stage]
            passed = cur_spd >= req
            is_s_tier = cur_spd >= s_by_stage[stage]
            track_rule = f"紫装非武头4速起赌(+{stage}≥{req}速)"
    elif set_en == "SpeedSet":
        # Lv85/88 SpeedSet Epic: +0>=3 -> +3>=6 -> +6>=8 -> +9>=10 -> +12>=12
        min_by_stage = {0: 3, 3: 6, 6: 8, 9: 10, 12: 12}
        s_by_stage = {0: 4, 3: 8, 6: 11, 9: 13, 12: 15}
        req = min_by_stage[stage]
        passed = cur_spd >= req
        is_s_tier = cur_spd >= s_by_stage[stage]
        track_rule = f"速度套红装赌速(+{stage}≥{req}速，保留冲16-20速机会)"
    else:
        # Lv85/88 non-SpeedSet Epic: +0>=4 (Weapon/Helmet relaxed to 3) -> +3>=7 -> +6>=10 -> +9>=12 -> +12>=14
        req0 = 3 if gear in ("Weapon", "Helmet") else 4
        min_by_stage = {0: req0, 3: 7, 6: 10, 9: 12, 12: 14}
        s_by_stage = {0: 4, 3: 8, 6: 12, 9: 14, 12: 16}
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
    cur_es: int,
    yellow_es: int,
    stage: int,
    has_hard_conflict: bool,
    bad_right_main: bool,
    eff_res_split: bool,
) -> tuple[str, str] | None:
    """Evaluate K1-K8 cross-track safety nets.

    - K8 single-stat extreme (>=28% / 24% CD / 18% CR / 16 Spd) bypasses yellow-line ES.
    - K1-K7 require ALL three gates:
      (1) cur_es >= Track A yellow threshold (+6>=45 / +9>=56 / +12>=67 for 85 Epic),
      (2) set & main stat compatibility (e.g. K3 HP core never on Atk% main or RageSet/TorrentSet),
      (3) core substat >= stage threshold (+6>=12% / +9>=16% / +12>=20%).
    """
    aug = item.get("augmentedStats") or {}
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

    # K8: Single-stat extreme value (allowed to bypass yellow ES threshold)
    max_pct_stat = max(
        ("攻击%", atk_p),
        ("生命%", hp_p),
        ("防御%", def_p),
        ("效果命中%", eff_p),
        ("效果抵抗%", res_p),
        key=lambda x: x[1],
    )
    if spd >= 16:
        return "K8", f"单条极值保底(速度+{int(spd)}≥16，无视黄灯分)"
    if cd >= 24:
        return "K8", f"单条极值保底(爆伤+{int(cd)}%≥24%，无视黄灯分)"
    if cr >= 18:
        return "K8", f"单条极值保底(暴击+{int(cr)}%≥18%，无视黄灯分)"
    if max_pct_stat[1] >= 28:
        return "K8", f"单条极值保底({max_pct_stat[0]}+{int(max_pct_stat[1])}%≥28%，无视黄灯分)"

    # K1-K7 only apply from +6 onward and require yellow ES + no hard conflict/bad flat main
    if stage < 6 or cur_es < yellow_es or has_hard_conflict or bad_right_main:
        return None

    pct_req = {6: 12.0, 9: 16.0, 12: 20.0}[stage]
    cr_req = {6: 9.0, 9: 11.0, 12: 14.0}[stage]
    spd_req = {6: 8.0, 9: 10.0, 12: 12.0}[stage]
    tank_sum_req = {6: 22.0, 9: 28.0, 12: 34.0}[stage]
    is_right = gear in ("Necklace", "Ring", "Boots")

    # K1: Attack% core
    if (
        atk_p >= pct_req
        and set_en not in {"HealthSet", "DefenseSet", "ProtectionSet", "ResistSet"}
        and (not is_right or main_type in {"AttackPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed", "EffectivenessPercent"})
    ):
        return "K1", f"攻击核保底(攻击%+{int(atk_p)}%≥{int(pct_req)}%，ES {cur_es}≥黄灯{yellow_es})"

    # K2: Crit / CritDmg core
    if (
        (cd >= pct_req or cr >= cr_req)
        and set_en not in {"ResistSet", "ProtectionSet"}
        and (not is_right or main_type in {"AttackPercent", "HealthPercent", "DefensePercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"})
    ):
        detail = f"爆伤+{int(cd)}%" if cd >= pct_req else f"暴率+{int(cr)}%"
        return "K2", f"双暴核保底({detail}，ES {cur_es}≥黄灯{yellow_es})"

    # K3: Health% core (NEVER on AttackPercent main or RageSet/TorrentSet/AttackSet/DestructionSet/FervorSet)
    if (
        hp_p >= pct_req
        and set_en not in {"RageSet", "TorrentSet", "AttackSet", "DestructionSet", "FervorSet"}
        and (not is_right or main_type not in {"AttackPercent", "Attack"})
    ):
        return "K3", f"生命核保底(生命%+{int(hp_p)}%≥{int(pct_req)}%，ES {cur_es}≥黄灯{yellow_es})"

    # K4: Defense% core
    if (
        def_p >= pct_req
        and set_en not in {"RageSet", "TorrentSet", "AttackSet", "FervorSet"}
        and (not is_right or main_type not in {"AttackPercent", "Attack"})
    ):
        return "K4", f"防御核保底(防御%+{int(def_p)}%≥{int(pct_req)}%，ES {cur_es}≥黄灯{yellow_es})"

    # K5: Effectiveness% core
    if (
        eff_p >= pct_req
        and not eff_res_split
        and set_en not in {"AttackSet", "DestructionSet", "PenetrationSet", "FervorSet", "ResistSet"}
        and (not is_right or main_type not in {"EffectResistancePercent", "CriticalHitDamagePercent"})
    ):
        return "K5", f"命中核保底(命中%+{int(eff_p)}%≥{int(pct_req)}%，ES {cur_es}≥黄灯{yellow_es})"

    # K6: EffectResistance% core
    if (
        res_p >= pct_req
        and not eff_res_split
        and set_en not in {"AttackSet", "DestructionSet", "PenetrationSet", "FervorSet", "RageSet", "HitSet", "WeakeningSet"}
        and (not is_right or main_type not in {"EffectivenessPercent", "AttackPercent", "CriticalHitDamagePercent"})
    ):
        return "K6", f"抗性核保底(抗性%+{int(res_p)}%≥{int(pct_req)}%，ES {cur_es}≥黄灯{yellow_es})"

    # K7: Utility speed / dual-tank core
    if (
        (spd >= spd_req or (hp_p + def_p >= tank_sum_req and hp_p >= 8 and def_p >= 8))
        and set_en != "TorrentSet"
        and (not is_right or main_type in {"Speed", "HealthPercent", "DefensePercent", "EffectResistancePercent", "EffectivenessPercent"})
    ):
        detail = f"速度+{int(spd)}" if spd >= spd_req else f"血%+防%={int(hp_p + def_p)}%"
        return "K7", f"坦辅功能核保底({detail}，ES {cur_es}≥黄灯{yellow_es})"

    return None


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
    cur_es: int,
    reforged_es: int,
) -> dict[str, Any]:
    gear = str(item.get("gear") or "")
    set_en = str(item.get("set") or "")
    rank = str(item.get("rank") or "")
    main = item.get("main") or {}
    main_type = str(main.get("type") or "")
    equipped_by = item.get("equippedByName")
    brief: dict[str, Any] = {
        "id": item.get("id"),
        "code": item.get("code"),
        "gear": gear,
        "gear_zh": catalog.gear_zh(gear),
        "set": set_en,
        "set_zh": catalog.set_zh(set_en),
        "set_category": SET_EVAL_CATEGORY.get(set_en, "常规"),
        "rank": rank,
        "rank_zh": catalog.rank_zh(rank),
        "level": effective_level,
        "enhance": int(item.get("enhance") or 0),
        "main_stat": f"{catalog.stat_zh(main_type)} {main.get('value', 0)}",
        "substats_zh": _format_substats_zh(item, catalog),
        "es": cur_es,
        "reforged_es": reforged_es,
        "score_unit": "ES(游戏内估算)",
        "gs": int(item.get("wss") or 0),
        "reforged_gs": int(item.get("reforgedWss") or 0),
        "speed": int((item.get("augmentedStats") or {}).get("Speed") or 0),
        "equipped_by": equipped_by,
        "equipped_by_zh": catalog.hero_zh(equipped_by) if equipped_by else None,
        "locked": bool(item.get("locked", False)),
        "storage": bool(item.get("storage", False)),
    }
    if level_corrected:
        brief["raw_level"] = int(item.get("level") or 0)
        brief["level_corrected"] = True
        brief["level_note"] = "Origin赠送Lv78成品(raw=56修正)"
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
) -> dict[str, Any]:
    """Run dual-track (+0~+12 in-game ES + speed chase + K1-K8) & Lv85+15 reforge priority evaluation."""
    items = [augment_item(dict(it)) for it in raw_items]

    normal_candidates: list[dict[str, Any]] = []
    stoploss_candidates: list[dict[str, Any]] = []
    speed_candidates: list[dict[str, Any]] = []
    reforge_candidates: list[dict[str, Any]] = []

    esh1_lv78_corrected_count = 0
    reforge_filtered_low_gs = 0

    for item in items:
        effective_level, level_corrected = resolve_effective_level(item)
        if level_corrected:
            esh1_lv78_corrected_count += 1

        enhance = int(item.get("enhance") or 0)
        rank = str(item.get("rank") or "Epic")
        gear = str(item.get("gear") or "")
        set_en = str(item.get("set") or "")
        main_type = str((item.get("main") or {}).get("type") or "")
        equipped = bool(item.get("equippedById"))

        if not include_equipped and equipped:
            continue

        cur_es = estimate_ingame_es(item, effective_level, use_reforged=False)
        ref_es = estimate_ingame_es(item, effective_level, use_reforged=True)

        # --- Track C: Lv85+15 Reforge priority ---
        if is_reforgeable_now(item):
            cur_gs = int(item.get("wss") or 0)
            ref_gs = int(item.get("reforgedWss") or 0)
            gs_gain = ref_gs - cur_gs
            cur_spd = int((item.get("augmentedStats") or {}).get("Speed") or 0)
            ref_spd = int((item.get("reforgedStats") or {}).get("Speed") or 0)
            spd_gain = ref_spd - cur_spd

            # Filter low-GS ordinary Lv85+15 gear unless speed >= 13
            if cur_gs < REFORGE_MIN_GS and cur_spd < REFORGE_MIN_SPEED_OVERRIDE:
                reforge_filtered_low_gs += 1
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
                + (cur_spd * 0.7 if cur_spd >= 12 else 0.0)
                + main_bonus
                + (5.0 if equipped else 0.0)
                + (SPEED_CHASE_BONUS_SETS.get(set_en, 0.0) * 0.4)
            ) * (0.65 + 0.35 * synergy) * main_mult

            reasons: list[str] = [f"重铸后GS {cur_gs}->{ref_gs}(+{gs_gain}) / ES {cur_es}->{ref_es}"]
            if spd_gain > 0:
                reasons.append(f"速度 {cur_spd}->{ref_spd}(+{spd_gain})")
            if gear == "Boots" and main_type == "Speed":
                reasons.append("速度主属鞋40->45")
            if equipped:
                reasons.append(f"已装备于{catalog.hero_zh(item.get('equippedByName'))}")

            tier = "S级优先重铸" if (ref_gs >= 70 or (ref_spd >= 18) or priority_score >= 115) else (
                "A级值得重铸" if (ref_gs >= 64 or ref_spd >= 15 or priority_score >= 95) else "B级按需重铸"
            )
            entry = _item_brief(
                item,
                catalog,
                effective_level=effective_level,
                level_corrected=level_corrected,
                cur_es=cur_es,
                reforged_es=ref_es,
            )
            entry.update(
                {
                    "tier": tier,
                    "priority_score": round(priority_score, 1),
                    "gs_gain": gs_gain,
                    "es_gain": ref_es - cur_es,
                    "reforged_speed": ref_spd,
                    "speed_gain": spd_gain,
                    "material": item.get("material", "Hunt"),
                    "archetype": arch_name,
                    "synergy": synergy,
                    "reason": "；".join(reasons),
                }
            )
            reforge_candidates.append(entry)
            continue

        # --- Tracks A & B: +0~+12 Enhancement evaluation ---
        if enhance < min_enhance or enhance > max_enhance:
            continue

        brief = _item_brief(
            item,
            catalog,
            effective_level=effective_level,
            level_corrected=level_corrected,
            cur_es=cur_es,
            reforged_es=ref_es,
        )

        # Gate 1 (Quality FIRST): Rare / Good / Normal -> immediate stop-loss
        if rank in ("Rare", "Good", "Normal"):
            sl_entry = dict(brief)
            sl_entry.update(
                {
                    "action": "止损分解",
                    "stoploss_type": "低品质拦截",
                    "priority_score": 0.0,
                    "projected_gs_15": float(item.get("wss") or 0),
                    "projected_reforged_gs": float(item.get("wss") or 0),
                    "projected_es_15": float(cur_es),
                    "reason": f"低品质拦截：Lv{effective_level} {catalog.rank_zh(rank)}({rank})装备词条上限过低，直接止损",
                }
            )
            stoploss_candidates.append(sl_entry)
            continue

        # Gate 2: <=Lv84 strict gate (never enter Lv85 normal track; only 4-spd Epic/Heroic non-Boots may gamble speed)
        if effective_level <= 84:
            spd_eval_low = _evaluate_speed_track(item, effective_level, catalog)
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
            else:
                sl_entry = dict(brief)
                note = "（Origin Lv78修正）" if level_corrected else ""
                sl_entry.update(
                    {
                        "action": "止损分解",
                        "stoploss_type": "低等级拦截",
                        "priority_score": 0.0,
                        "projected_gs_15": float(item.get("wss") or 0),
                        "projected_reforged_gs": float(item.get("wss") or 0),
                        "projected_es_15": float(cur_es),
                        "reason": f"低等级拦截：Lv{effective_level}+{enhance}{note} (≤Lv84) 且无4速赌速价值，直接止损",
                    }
                )
                stoploss_candidates.append(sl_entry)
            continue

        if effective_level < min_level:
            continue

        # --- Lv85+ Epic / Heroic dual-track evaluation ---
        stage = _enhance_stage(enhance)
        cur_gs = int(item.get("wss") or 0)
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
            projected_es_15 + (est_reforge_bonus + 5.0 if is_reforgeable(item) else 0.0),
            1,
        )

        arch_name, synergy, main_mult = _best_archetype_synergy(item)
        bad_right_main = gear in GOOD_RIGHT_MAINS and main_type not in GOOD_RIGHT_MAINS[gear]
        set_conflict_reason = _check_set_main_conflict(set_en, gear, main_type, catalog)
        eff_res_split, eff_res_reason = _check_eff_res_split_stoploss(item)
        flat_count = sum(1 for s in (item.get("substats") or []) if str(s.get("type") or "") in FLAT_STATS)

        green_es, yellow_es, tier_profile = _get_track_a_thresholds(
            rank=rank,
            effective_level=effective_level,
            stage=stage,
            set_en=set_en,
            gear=gear,
            main_type=main_type,
            synergy=synergy,
            flat_count=flat_count,
        )

        # Evaluate Track B (speed gambling) first so valid speed pieces are never wrongly sent to dismantle
        spd_eval = _evaluate_speed_track(item, effective_level, catalog)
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

        # Evaluate K1-K8 cross-track safety nets
        k_hit = _evaluate_k_rules(
            item,
            cur_es=cur_es,
            yellow_es=yellow_es,
            stage=stage,
            has_hard_conflict=bool(set_conflict_reason),
            bad_right_main=bad_right_main,
            eff_res_split=eff_res_split,
        )

        # Determine single-flat Lv85 Epic check
        single_flat_fail_reason: str | None = None
        if rank == "Epic" and effective_level == 85 and flat_count == 1:
            if not _non_flat_three_synergized(item):
                single_flat_fail_reason = "85红装含1条固定值且其余3条非同向协同，常规轨止损"
            elif stage == 0 and cur_es < 28:
                single_flat_fail_reason = f"85红装含1条固定值，+0估算ES={cur_es}低于绿线28，常规轨止损"

        # Track A decision
        normal_score = (projected_reforged_es * (0.55 + 0.45 * synergy) + (3.0 if rank == "Epic" else 0.0)) * main_mult
        stoploss_type: str | None = None
        k_rule_code: str | None = None

        if k_hit and k_hit[0] == "K8":
            k_rule_code = "K8"
            action = "跨界保底(K8单条极值)"
            reason = f"{k_hit[1]}（当前+{enhance}估算ES={cur_es} / GS={cur_gs}）"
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
        elif single_flat_fail_reason:
            action = "止损分解"
            stoploss_type = "单固定值未达标"
            reason = single_flat_fail_reason
        elif cur_es >= green_es:
            grace_note = "；+0命抗纯辅/速度鞋保留观察" if _is_eff_res_pure_support_plus0(item) else ""
            if cur_es >= green_es + 3 or synergy >= 0.72:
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
            if k_hit:
                k_rule_code = k_hit[0]
                action = f"跨界保底({k_hit[0]})"
                reason = f"{k_hit[1]}；当前+{enhance}估算ES={cur_es}(黄灯{yellow_es}..{green_es - 1})"
                normal_score += 8.0
            else:
                action = "观望/按需强化(黄灯)"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}(处于黄灯区{yellow_es}~{green_es - 1})，"
                    f"按库存按需强化，下一跳未达绿线即止损"
                )
        else:
            action = "止损分解"
            stoploss_type = "低于ES止损线"
            reason = (
                f"{tier_profile} +{enhance}估算ES={cur_es}低于止损线{yellow_es}"
                f"(绿线{green_es}，当前GS={cur_gs})"
            )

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
                "reason": reason,
            }
        )
        if stoploss_type:
            normal_entry["stoploss_type"] = stoploss_type

        if action == "止损分解":
            # Never put an active speed-chase candidate into the dismantle stoploss list
            if not speed_passed:
                stoploss_candidates.append(normal_entry)
        else:
            normal_candidates.append(normal_entry)

    normal_candidates.sort(key=lambda x: (x["priority_score"], x["es"], x["projected_reforged_es"]), reverse=True)
    stoploss_candidates.sort(key=lambda x: (x["es"], -x["enhance"]))
    speed_candidates.sort(key=lambda x: (x["speed_score"], x["speed"], x["max_possible_reforged_spd"]), reverse=True)
    reforge_candidates.sort(key=lambda x: (x["priority_score"], x["reforged_gs"], x["gs_gain"]), reverse=True)

    return {
        "summary": {
            "score_unit": "ES(游戏内估算，重铸榜同时提供GS与ES)",
            "total_items_scanned": len(items),
            "esh1_lv78_corrected_count": esh1_lv78_corrected_count,
            "enhance_normal_candidates": len(normal_candidates),
            "enhance_stoploss_candidates": len(stoploss_candidates),
            "enhance_speed_candidates": len(speed_candidates),
            "reforgeable_lv85_plus15": len(reforge_candidates),
            "reforge_filtered_low_gs": reforge_filtered_low_gs,
            "params": {
                "min_level": min_level,
                "min_enhance": min_enhance,
                "max_enhance": max_enhance,
                "target_gs_reforged": target_gs_reforged,
                "include_equipped": include_equipped,
            },
        },
        "enhance_normal_top": normal_candidates[:top_n],
        "enhance_speed_top": speed_candidates[:top_n],
        "enhance_stoploss_top": stoploss_candidates[:top_n],
        "reforge_top": reforge_candidates[:top_n],
    }

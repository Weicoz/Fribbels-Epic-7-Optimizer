"""Gear enhancement stop-loss (in-game ES Track A + speed-chase Track B + K1-K8), Lv85+15 reforge & Mod Gem evaluator.

Single Source of Truth architecture (v2.2):
- Loads all rules, thresholds, 11 cohesive clusters, Track B speed lines (including +9 non-Boots >=12 spd),
  K1-K8 cross-track safety nets, account stage presets, and dual-table Greater Mod Gem ranges (rolls=1..6,
  reforged vs unreforged, expected_roll_quality=0.50) from `gear_rules.json`.
- Resolution priority: explicit `path` > `E7_GEAR_RULES_PATH` env var > bundled `local_mcp/gear_rules.json`.
- Zero hardcoded personal paths; 100% zero-drift parity with `weicoz-epic-seven/scripts/gear_eval.py`.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import statistics
from collections import Counter
from pathlib import Path
from typing import Any

from local_mcp.augmenter import (
    augment_item,
    is_reforgeable,
    is_reforgeable_now,
    resolve_effective_level,
)
from local_mcp.i18n import GameCatalog

DEFAULT_RULES_PATH: Path = Path(__file__).resolve().with_name("gear_rules.json")
_REQUIRED_RULE_SECTIONS: tuple[str, ...] = (
    "rule_version",
    "game_baseline",
    "last_verified",
    "es_bonus_anchors",
    "flat_gs_divisors",
    "substat_gs_weights",
    "reforge_lv90_gains",
    "sets",
    "cohesive_clusters",
    "stage_thresholds",
    "track_b_speed_rules",
    "k_archetypes",
    "account_stages",
    "mod_gem",
)
_RULES_CACHE: dict[tuple[str, int, str], dict[str, Any]] = {}

# Average substat score gained per roll (~6.0 on Lv85, ~6.8 on Lv88)
AVG_GS_PER_ROLL_85 = 6.0
AVG_GS_PER_ROLL_88 = 6.8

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

GEAR_ZH: dict[str, str] = {
    "Weapon": "武器",
    "Helmet": "头盔",
    "Armor": "衣服",
    "Necklace": "项链",
    "Ring": "戒指",
    "Boots": "鞋子",
}
RANK_ZH: dict[str, str] = {"Epic": "红", "Heroic": "紫", "Rare": "蓝", "Good": "绿", "Normal": "白"}
STAT_ZH: dict[str, str] = {
    "AttackPercent": "攻击%",
    "HealthPercent": "生命%",
    "DefensePercent": "防御%",
    "Attack": "固定攻",
    "Health": "固定血",
    "Defense": "固定防",
    "Speed": "速度",
    "EffectResistancePercent": "效果抗性%",
    "CriticalHitChancePercent": "暴击率%",
    "CriticalHitDamagePercent": "暴击伤害%",
    "EffectivenessPercent": "效果命中%",
    "DualAttackChancePercent": "夹攻率%",
}

# Full 24-set human-readable category labels for Fribbels MCP output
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

# High-value sets for speed chasing and reforging priority ranking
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

# Refined archetypes for priority ranking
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
            "Attack": 1.0 / 11.0,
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
            "Health": 1.0 / 56.0,
            "Defense": 1.0 / 6.0,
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

MIN_ITEMS_FOR_AUTO_CALIBRATION = 50
REFORGE_MIN_ES_DEFAULT = 80.0
REFORGE_MIN_SPEED_HARD_PROTECT = 12


# ---------------------------------------------------------------------------
# Single Source of Truth: gear_rules.json loader & hot-cached bundle compiler
# ---------------------------------------------------------------------------


def resolve_gear_rules_path(path: str | os.PathLike[str] | None = None) -> tuple[Path, str]:
    """Resolve `gear_rules.json` path & source label (`param` > `env` > `bundled`)."""
    if path is not None and str(path).strip():
        return Path(path).expanduser().resolve(), "param"
    env_path = os.environ.get("E7_GEAR_RULES_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve(), "env"
    return DEFAULT_RULES_PATH, "bundled"


def _validate_gear_rules(data: Any, src_label: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"gear_rules.json 根节点必须为 JSON 对象: {src_label}")
    missing = [key for key in _REQUIRED_RULE_SECTIONS if key not in data]
    if missing:
        raise ValueError(f"gear_rules.json 缺少必需字段 {missing}: {src_label}")
    return data


def load_gear_rules(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load and validate Single Source of Truth `gear_rules.json`.

    Priority: explicit `path` > `E7_GEAR_RULES_PATH` env var > bundled `local_mcp/gear_rules.json`.
    """
    resolved, _ = resolve_gear_rules_path(path)
    if not resolved.is_file():
        raise FileNotFoundError(
            f"未找到装备规则真源 JSON：{resolved}\n"
            "请检查文件是否存在，或正确设置环境变量 E7_GEAR_RULES_PATH。"
        )
    with resolved.open(encoding="utf-8") as fh:
        raw = json.load(fh)
    return _validate_gear_rules(raw, str(resolved))


def _compile_rules_bundle(raw: dict[str, Any], resolved_path: str, source: str) -> dict[str, Any]:
    sets_cfg = raw["sets"]
    set_zh = dict(sets_cfg["zh"])
    extended = set(sets_cfg["extended_whitelist"])
    pure_offense = set(sets_cfg["pure_offense_conflict"])
    pure_offense_mains = set(
        sets_cfg.get("pure_offense_conflict_mains", ("EffectResistancePercent", "EffectivenessPercent"))
    )
    torrent_mains = set(sets_cfg.get("torrent_conflict_mains", ("HealthPercent", "DefensePercent")))
    relaxed_plus0 = set(sets_cfg["relaxed_plus0"])
    default_scarce = set(sets_cfg["default_scarce"])
    scarcity_cuts = sets_cfg["scarcity_cuts"]

    es_anchors: dict[int, tuple[float, float, float, float, float, float]] = {
        int(lv): tuple(float(v) for v in vals)  # type: ignore[misc]
        for lv, vals in raw["es_bonus_anchors"].items()
    }
    reforge_gains: dict[str, dict[int, int]] = {
        stat: {int(rolls): int(gain) for rolls, gain in tbl.items()}
        for stat, tbl in raw["reforge_lv90_gains"].items()
    }
    clusters: tuple[set[str], ...] = tuple(set(c["stats"]) for c in raw["cohesive_clusters"])
    pure_support_quartet = set(
        raw.get(
            "pure_support_quartet",
            ("HealthPercent", "DefensePercent", "EffectivenessPercent", "EffectResistancePercent"),
        )
    )

    st = raw["stage_thresholds"]
    heroic_green = {int(k): float(v) for k, v in st["heroic"]["green"].items()}
    heroic_yellow = {int(k): float(v) for k, v in st["heroic"]["yellow"].items()}
    epic88_green = {int(k): float(v) for k, v in st["epic_88_plus"]["green"].items()}
    epic88_yellow = {int(k): float(v) for k, v in st["epic_88_plus"]["yellow"].items()}
    epic88_single_flat_plus0 = float(
        st["epic_88_plus"].get("single_flat_plus0", epic88_green[0] + 2.0)
    )
    epic85_green = {int(k): float(v) for k, v in st["epic_85"]["green"].items()}
    epic85_yellow = {int(k): float(v) for k, v in st["epic_85"]["yellow"].items()}
    epic85_p0 = {k: float(v) for k, v in st["epic_85"]["plus0_base"].items()}

    tb = raw["track_b_speed_rules"]
    tb_mid = {
        group: {int(k): int(v) for k, v in tbl.items()}
        for group, tbl in tb["mid_stages"].items()
    }

    k_cfg = raw["k_archetypes"]
    k_core_cuts = {int(k): float(v) for k, v in k_cfg["common"]["core_cuts"].items()}

    acct = raw["account_stages"]
    stage_zh = {k: v["label_zh"] for k, v in acct["stages"].items()}

    mg = raw["mod_gem"]
    raw_ref_ranges = mg.get("reforged_greater_ranges") or mg.get("greater_ranges") or {}
    raw_unref_ranges = mg.get("unreforged_greater_ranges") or raw_ref_ranges
    mg_reforged_ranges = {
        stat: {int(r): (int(bounds[0]), int(bounds[1])) for r, bounds in tbl.items()}
        for stat, tbl in raw_ref_ranges.items()
    }
    mg_unreforged_ranges = {
        stat: {int(r): (int(bounds[0]), int(bounds[1])) for r, bounds in tbl.items()}
        for stat, tbl in raw_unref_ranges.items()
    }
    mg_forbidden = {slot: set(stats) for slot, stats in mg.get("slot_forbidden_stats", {}).items()}
    mg_set_protected = {sname: set(stats) for sname, stats in mg.get("set_protected_stats", {}).items()}

    return {
        "raw": raw,
        "path": resolved_path,
        "source": source,
        "rule_version": str(raw["rule_version"]),
        "game_baseline": str(raw["game_baseline"]),
        "last_verified": str(raw["last_verified"]),
        "herodata_stale_days": int(raw.get("herodata_stale_days", 30)),
        "stage_zh": stage_zh,
        "set_zh": set_zh,
        "known_sets": set(set_zh.keys()),
        "extended_sets": extended,
        "pure_offense_sets": pure_offense,
        "pure_offense_mains": pure_offense_mains,
        "torrent_mains": torrent_mains,
        "relaxed_plus0_sets": relaxed_plus0,
        "default_scarce_sets": default_scarce,
        "scarce_set_total_cut": int(scarcity_cuts["scarce_set_total"]),
        "scarce_slot_set_cut": int(scarcity_cuts["scarce_slot_set"]),
        "abundant_set_total_cut": int(scarcity_cuts["abundant_set_total"]),
        "scarce_yellow_tolerance": float(scarcity_cuts.get("scarce_yellow_tolerance", 1.0)),
        "cohesive_clusters": clusters,
        "pure_support_quartet": pure_support_quartet,
        "es_bonus_anchors": es_anchors,
        "es_below_70_min_scale": float(raw.get("es_below_70_min_scale", 0.45)),
        "flat_gs_divisors": {k: float(v) for k, v in raw["flat_gs_divisors"].items()},
        "substat_gs_weights": {k: float(v) for k, v in raw["substat_gs_weights"].items()},
        "reforge_lv90_gains": reforge_gains,
        "heroic_green": heroic_green,
        "heroic_yellow": heroic_yellow,
        "epic88_green": epic88_green,
        "epic88_yellow": epic88_yellow,
        "epic88_single_flat_plus0": epic88_single_flat_plus0,
        "epic85_green": epic85_green,
        "epic85_yellow": epic85_yellow,
        "epic85_p0": epic85_p0,
        "track_b_exclude_slots": set(tb.get("exclude_slots", ["Boots"])),
        "track_b_plus0": tb["plus0"],
        "track_b_flat_right": tb["flat_right"],
        "track_b_mid": tb_mid,
        "k_cfg": k_cfg,
        "k_core_cuts": k_core_cuts,
        "account_stages": acct,
        "mod_gem": mg,
        "mod_gem_ranges": mg_reforged_ranges,
        "mod_gem_reforged_ranges": mg_reforged_ranges,
        "mod_gem_unreforged_ranges": mg_unreforged_ranges,
        "mod_gem_forbidden": mg_forbidden,
        "mod_gem_set_protected": mg_set_protected,
    }


def _get_rules_bundle(
    rules: dict[str, Any] | None = None,
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Return compiled rules bundle; automatically hot-reloads when `E7_GEAR_RULES_PATH` or mtime changes."""
    if rules is not None:
        if "_compiled_bundle" in rules:
            return rules["_compiled_bundle"]
        validated = _validate_gear_rules(rules, "<in-memory>")
        return _compile_rules_bundle(validated, "<in-memory>", "memory")
    resolved, source = resolve_gear_rules_path(path)
    if not resolved.is_file():
        raise FileNotFoundError(
            f"未找到装备规则真源 JSON：{resolved}\n"
            "请检查文件是否存在，或正确设置环境变量 E7_GEAR_RULES_PATH。"
        )
    mtime_ns = resolved.stat().st_mtime_ns
    cache_key = (str(resolved), mtime_ns, source)
    cached = _RULES_CACHE.get(cache_key)
    if cached is not None:
        return cached
    raw = load_gear_rules(resolved)
    bundle = _compile_rules_bundle(raw, str(resolved), source)
    _RULES_CACHE.clear()
    _RULES_CACHE[cache_key] = bundle
    return bundle


_INITIAL_BUNDLE = _get_rules_bundle()

# Module-level constants initialized from gear_rules.json (backward compatibility)
RULE_VERSION: str = _INITIAL_BUNDLE["rule_version"]
GAME_BASELINE: str = _INITIAL_BUNDLE["game_baseline"]
LAST_VERIFIED: str = _INITIAL_BUNDLE["last_verified"]
HERODATA_STALE_DAYS: int = _INITIAL_BUNDLE["herodata_stale_days"]


def get_herodata_stale_days(
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> int:
    """Read `herodata_stale_days` dynamically from the active `gear_rules.json` bundle."""
    return int(_get_rules_bundle(rules, rules_path)["herodata_stale_days"])
LEVEL_ES_BONUS_ANCHORS: dict[int, tuple[float, float, float, float, float, float]] = dict(
    _INITIAL_BUNDLE["es_bonus_anchors"]
)
KNOWN_SETS: set[str] = set(_INITIAL_BUNDLE["known_sets"])
HIGH_VALUE_RELAXED_SETS: set[str] = set(_INITIAL_BUNDLE["relaxed_plus0_sets"])
DPS_STRICT_SETS: set[str] = set(_INITIAL_BUNDLE["pure_offense_sets"])
COHESIVE_STAT_CLUSTERS: tuple[set[str], ...] = _INITIAL_BUNDLE["cohesive_clusters"]
PURE_SUPPORT_QUARTET: set[str] = set(_INITIAL_BUNDLE["pure_support_quartet"])
SCARCE_SET_MAX_COUNT: int = _INITIAL_BUNDLE["scarce_set_total_cut"]
SCARCE_SLOT_MAX_COUNT: int = _INITIAL_BUNDLE["scarce_slot_set_cut"]
ABUNDANT_SET_MIN_COUNT: int = _INITIAL_BUNDLE["abundant_set_total_cut"]
SCARCE_YELLOW_ES_GRACE: float = _INITIAL_BUNDLE["scarce_yellow_tolerance"]


# ---------------------------------------------------------------------------
# Basic helpers, GS/ES/Reforge calculation
# ---------------------------------------------------------------------------


def _as_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    return False


def is_locked(item: dict[str, Any]) -> bool:
    """Recognize lock state from both Fribbels save field `locked` and live-export raw field `l`."""
    return _as_bool(item.get("locked", False)) or _as_bool(item.get("l", False))


def _resolve_effective_level(item: dict[str, Any]) -> tuple[int, bool]:
    """Resolve effective gear level (handles Origin esh1_* Lv56 -> Lv78 gift gear cleanly)."""
    eff_lv, corrected = resolve_effective_level(item)
    if corrected:
        return eff_lv, True
    raw_lv = int(item.get("level") or 0)
    code = str(item.get("code") or "")
    if code.startswith("esh1_") and raw_lv == 56:
        main = item.get("main") or {}
        mtype = str(main.get("type") or "")
        mval = float(main.get("value") or 0)
        is_lv78_main = (
            (mtype == "Speed" and mval >= 40)
            or (
                mtype
                in (
                    "AttackPercent",
                    "HealthPercent",
                    "DefensePercent",
                    "CriticalHitDamagePercent",
                    "EffectivenessPercent",
                    "EffectResistancePercent",
                )
                and mval >= 60
            )
            or (mtype == "CriticalHitChancePercent" and mval >= 50)
            or (mtype == "Attack" and mval >= 475)
            or (mtype == "Defense" and mval >= 285)
            or (mtype == "Health" and mval >= 2450)
        )
        if is_lv78_main:
            return 78, True
    return raw_lv, False


def _is_reforgeable(item: dict[str, Any]) -> bool:
    """Check whether item is a reforgeable Lv85 piece (respects Gaveleet's & explicit reforgeable=False)."""
    eff_lv, _ = _resolve_effective_level(item)
    if eff_lv != 85:
        return False
    if not is_reforgeable(item):
        return False
    if "reforgeable" in item and item["reforgeable"] is not None and not _as_bool(item["reforgeable"]):
        return False
    return True


def _is_reforgeable_now(item: dict[str, Any]) -> bool:
    """Check whether item is a reforgeable Lv85 +15 piece."""
    return _is_reforgeable(item) and int(item.get("enhance") or 0) == 15


def _set_display_name(set_name: str, bundle: dict[str, Any]) -> str:
    if bool(set_name) and set_name not in bundle["set_zh"]:
        return f"未知新套装:{set_name}(请核对版本更新)"
    return bundle["set_zh"].get(set_name, set_name)


def _stat_gs_value(stype: str, val: float, bundle: dict[str, Any]) -> float:
    weights = bundle["substat_gs_weights"]
    divisors = bundle["flat_gs_divisors"]
    if stype in weights:
        return val * weights[stype]
    if stype in divisors and divisors[stype] > 0:
        return val / divisors[stype]
    return 0.0


def _stats_dict_from_item(item: dict[str, Any], *, use_reforged: bool = False) -> dict[str, float]:
    """Extract substat map directly from `substats` (preserving float precision); falls back to augmentedStats."""
    substats = item.get("substats")
    if isinstance(substats, list) and substats:
        out: dict[str, float] = {}
        for sub in substats:
            st = str(sub.get("type") or "")
            if not st:
                continue
            key = "reforgedValue" if (use_reforged and sub.get("reforgedValue") is not None) else "value"
            out[st] = out.get(st, 0.0) + float(sub.get(key) or 0)
        return out
    if use_reforged:
        ref = item.get("reforgedStats")
        if isinstance(ref, dict) and ref:
            return {str(k): float(v or 0) for k, v in ref.items() if isinstance(v, (int, float))}
    aug = item.get("augmentedStats")
    if isinstance(aug, dict) and aug:
        return {str(k): float(v or 0) for k, v in aug.items() if isinstance(v, (int, float))}
    return {}


def _substat_es_score(stats: dict[str, Any], bundle: dict[str, Any] | None = None) -> float:
    """Unified substat GS score calculation using weights/divisors from `gear_rules.json`."""
    b = bundle if bundle is not None else _get_rules_bundle()
    weights = b["substat_gs_weights"]
    divisors = b["flat_gs_divisors"]
    gs = 0.0
    for st, raw_v in stats.items():
        if not isinstance(raw_v, (int, float)):
            continue
        v = float(raw_v)
        if st in weights:
            gs += v * weights[st]
        elif st in divisors and divisors[st] > 0:
            gs += v / divisors[st]
    return round(gs, 1)


def calc_gs(
    item: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> float:
    """Calculate classic substat Gear Score (GS) from `gear_rules.json` weights & flat divisors."""
    b = _get_rules_bundle(rules, rules_path)
    return _substat_es_score(_stats_dict_from_item(item, use_reforged=False), b)


def _spd_sub(item: dict[str, Any]) -> float:
    subs = item.get("substats")
    if isinstance(subs, list) and subs:
        return sum(float(s.get("value") or 0) for s in subs if s.get("type") == "Speed")
    return float(_stats_dict_from_item(item, use_reforged=False).get("Speed") or 0)


def _level_bonus_curve(
    level: int, bundle: dict[str, Any] | None = None
) -> tuple[float, float, float, float, float, float]:
    """Return calibrated main-stat ES anchor tuple (+0/+3/+6/+9/+12/+15) from `gear_rules.json`."""
    b = bundle if bundle is not None else _get_rules_bundle()
    lv = int(level)
    anchors = b["es_bonus_anchors"]
    for threshold in sorted(anchors.keys(), reverse=True):
        if lv >= threshold:
            return anchors[threshold]
    min_lv = min(anchors.keys())
    scale = max(b["es_below_70_min_scale"], lv / float(min_lv))
    return tuple(round(x * scale, 2) for x in anchors[min_lv])  # type: ignore[return-value]


def _main_es_contribution(level: int, enhance: int, bundle: dict[str, Any] | None = None) -> float:
    """Interpolate main-stat contribution to in-game ES by level & enhance."""
    clamped = max(0, min(15, int(enhance)))
    anchors = _level_bonus_curve(level, bundle)
    idx = clamped // 3
    rem = clamped % 3
    if idx >= 5 or rem == 0:
        return float(anchors[min(idx, 5)])
    lo = anchors[idx]
    hi = anchors[idx + 1]
    return lo + (hi - lo) * (rem / 3.0)


def _estimate_rolls_for_reforge(sub: dict[str, Any]) -> int:
    """Estimate substat roll count (1..6) for Lv85 -> Lv90 reforge when explicit `rolls` is absent."""
    raw_rolls = sub.get("rolls")
    if raw_rolls is not None:
        return max(1, min(6, int(raw_rolls)))
    stype = str(sub.get("type") or "")
    val = float(sub.get("value") or 0)
    if stype == "Speed":
        if val <= 4:
            return 1
        if val <= 7:
            return 2
        if val <= 11:
            return 3
        if val <= 14:
            return 4
        return 5
    if stype in PERCENT_CORE_STATS:
        thresholds = (8, 14, 20, 26, 32)
    elif stype == "CriticalHitChancePercent":
        thresholds = (5, 9, 13, 17, 21)
    elif stype == "CriticalHitDamagePercent":
        thresholds = (7, 13, 19, 25, 31)
    elif stype == "Attack":
        thresholds = (47, 90, 135, 180, 225)
    elif stype == "Health":
        thresholds = (210, 410, 610, 810, 1010)
    elif stype == "Defense":
        thresholds = (35, 68, 102, 135, 168)
    else:
        return 1
    for idx, bound in enumerate(thresholds, start=1):
        if val <= bound:
            return idx
    return 6


def estimate_reforged_lv90(
    item: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> tuple[float, float, int]:
    """Estimate Lv90 reforged `(reforged_gs, reforged_es, reforged_spd)` using `gear_rules.json`.

    Only Lv85 +15 gear can be reforged; all other gear returns current `(gs, es, spd)`.
    """
    b = _get_rules_bundle(rules, rules_path)
    r_wrap = {"_compiled_bundle": b}
    eff_lv, _ = _resolve_effective_level(item)
    enh = int(item.get("enhance") or 0)
    gs = calc_gs(item, rules=r_wrap)
    es = estimate_ingame_es(item, eff_lv, use_reforged=False, rules=r_wrap)
    spd = int(round(_spd_sub(item)))
    if not _is_reforgeable_now(item):
        return gs, es, spd

    reforged_subs: list[dict[str, Any]] = []
    reforged_spd = 0.0
    gains_tbl = b["reforge_lv90_gains"]
    for s in item.get("substats") or []:
        stype = str(s.get("type") or "")
        val = float(s.get("value") or 0)
        rolls = _estimate_rolls_for_reforge(s)
        gain = gains_tbl.get(stype, {}).get(rolls, 0)
        new_val = val + gain
        reforged_subs.append({"type": stype, "value": new_val})
        if stype == "Speed":
            reforged_spd += new_val

    reforged_gs = calc_gs({"substats": reforged_subs}, rules=r_wrap)
    reforged_es = round(reforged_gs + b["es_bonus_anchors"][90][5], 1)
    return reforged_gs, reforged_es, int(round(reforged_spd))


def estimate_ingame_es(
    item: dict[str, Any],
    effective_level: int | None = None,
    *,
    use_reforged: bool = False,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> float:
    """Calibrated in-game Equipment Score (ES) aligned with level (70/78/85/88/90) and enhance."""
    b = _get_rules_bundle(rules, rules_path)
    eff_lv = _resolve_effective_level(item)[0] if effective_level is None else int(effective_level)
    if use_reforged and eff_lv == 85 and _is_reforgeable(item):
        enh = int(item.get("enhance") or 0)
        if enh >= 15:
            _, ref_es, _ = estimate_reforged_lv90(item, rules={"_compiled_bundle": b})
            return ref_es
        stats = _stats_dict_from_item(item, use_reforged=True)
        sub_es = _substat_es_score(stats, b)
        main_es = _main_es_contribution(90, 15, b)
        return round(sub_es + main_es, 1)
    stats = _stats_dict_from_item(item, use_reforged=False)
    enhance = int(item.get("enhance") or 0)
    sub_es = _substat_es_score(stats, b)
    main_es = _main_es_contribution(eff_lv, enhance, b)
    return round(sub_es + main_es, 1)


def _enhance_stage(enhance: int) -> int:
    enh = int(enhance)
    if enh >= 15:
        return 15
    clamped = max(0, min(enh, 12))
    return (clamped // 3) * 3


def _remaining_rolls(rank: str, enhance: int) -> tuple[int, int]:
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
    if gear not in ("Necklace", "Ring", "Boots"):
        return True
    if main_type == "Speed":
        return True
    if main_type in PERCENT_MAIN_STATS:
        return main_type in cluster
    return False


def _is_eff_res_pure_support_plus0(
    item: dict[str, Any], bundle: dict[str, Any] | None = None
) -> bool:
    b = bundle if bundle is not None else _get_rules_bundle()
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
    quartet = b["pure_support_quartet"]
    return quartet.issubset(sub_types) and _main_compatible_with_cluster(gear, main_type, quartet | {"Speed"})


def _check_eff_res_split_stoploss(item: dict[str, Any], effective_level: int = 85) -> tuple[bool, str]:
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


def _is_strong_set_main_conflict(
    set_en: str, main_type: str, bundle: dict[str, Any]
) -> bool:
    if set_en == "TorrentSet" and main_type in bundle["torrent_mains"]:
        return True
    if set_en in bundle["pure_offense_sets"] and main_type in bundle["pure_offense_mains"]:
        return True
    return False


def _check_set_main_conflict(
    set_en: str,
    gear: str,
    main_type: str,
    catalog: GameCatalog,
    bundle: dict[str, Any] | None = None,
) -> str | None:
    b = bundle if bundle is not None else _get_rules_bundle()
    if gear not in ("Necklace", "Ring", "Boots"):
        return None
    if set_en == "TorrentSet" and main_type in b["torrent_mains"]:
        return f"激流套与{catalog.stat_zh(main_type)}主属强冲突（激流扣生命与血防定位相悖）"
    if set_en in b["pure_offense_sets"] and main_type in b["pure_offense_mains"]:
        return f"{catalog.set_zh(set_en)}与{catalog.stat_zh(main_type)}主属强冲突"
    return None


def _non_flat_three_synergized(
    item: dict[str, Any], bundle: dict[str, Any] | None = None
) -> bool:
    b = bundle if bundle is not None else _get_rules_bundle()
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    non_flat = {
        str(s.get("type") or "")
        for s in (item.get("substats") or [])
        if str(s.get("type") or "") and str(s.get("type") or "") not in FLAT_STATS
    }
    if len(non_flat) < 3:
        return False
    for cluster in b["cohesive_clusters"]:
        if non_flat.issubset(cluster) and _main_compatible_with_cluster(gear, main_type, cluster):
            return True
    return False


def has_plus0_synergy(
    item: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Check whether a +0 Epic piece has >=3 cohesive non-flat substats (or pure support quartet)."""
    b = _get_rules_bundle(rules, rules_path)
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    non_flat = {
        str(s.get("type") or "")
        for s in (item.get("substats") or [])
        if str(s.get("type") or "") and str(s.get("type") or "") not in FLAT_STATS
    }
    quartet = b["pure_support_quartet"]
    if quartet.issubset(non_flat) and _main_compatible_with_cluster(gear, main_type, quartet | {"Speed"}):
        return True
    for cluster in b["cohesive_clusters"]:
        if len(non_flat & cluster) >= 3 and _main_compatible_with_cluster(gear, main_type, cluster):
            return True
    return False


def _best_archetype_synergy(
    item: dict[str, Any], bundle: dict[str, Any] | None = None
) -> tuple[str, float, float]:
    b = bundle if bundle is not None else _get_rules_bundle()
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    aug = _stats_dict_from_item(item, use_reforged=False)
    total_gs = max(_substat_es_score(aug, b), 1.0)
    keep_eff_res_grace = _is_eff_res_pure_support_plus0(item, b)

    best_name = "通用"
    best_score = -1.0
    best_ratio = 0.5
    best_main_ok = 1.0

    for arch in ARCHETYPES:
        useful = sum(float(aug.get(st, 0) or 0) * w for st, w in arch["weights"].items())
        if keep_eff_res_grace and arch["name"] in ("坦克/辅助(Tank/Support)", "高速控制(Debuff)"):
            other_stat = (
                "EffectivenessPercent"
                if arch["name"] == "坦克/辅助(Tank/Support)"
                else "EffectResistancePercent"
            )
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


# ---------------------------------------------------------------------------
# Greater Mod Gem recommendation & potential scoring (1:1 parity with gear_eval)
# ---------------------------------------------------------------------------


def _best_cluster_for_substats(
    subs: list[dict[str, Any]],
    gear: str,
    main_type: str,
    set_name: str,
    bundle: dict[str, Any],
    *,
    forbidden_stats: set[str] | None = None,
    occupied_stats: set[str] | None = None,
    allow_speed_target: bool = False,
    protected_stats: set[str] | None = None,
) -> set[str]:
    """Select the highest-scoring cohesive cluster that has a legal swap-in substat."""
    best_cluster: set[str] = set()
    best_score = -1.0
    forb = forbidden_stats or set()
    occ = occupied_stats or set()
    prot = protected_stats or set()
    present_protected = {str(s.get("type") or "") for s in subs if str(s.get("type") or "") in prot}
    offense_sets = {
        "DestructionSet",
        "CriticalSet",
        "AttackSet",
        "PenetrationSet",
        "FervorSet",
        "TorrentSet",
        "RageSet",
    }
    tank_sets = {
        "HealthSet",
        "DefenseSet",
        "CounterSet",
        "LifestealSet",
        "ProtectionSet",
        "InjurySet",
    }
    for cluster in bundle["cohesive_clusters"]:
        if not _main_compatible_with_cluster(gear, main_type, cluster):
            continue
        matched = [s for s in subs if s.get("type") in cluster and s.get("type") not in FLAT_STATS]
        cnt = len(matched)
        gs_sum = sum(_stat_gs_value(str(s.get("type") or ""), float(s.get("value") or 0), bundle) for s in matched)
        bonus = 0.0
        if occupied_stats is not None:
            has_legal_fill = any(
                st not in FLAT_STATS
                and st not in forb
                and st != main_type
                and st not in occ
                and (allow_speed_target or st != "Speed")
                for st in cluster
            )
            if has_legal_fill:
                bonus += 50.0
        if present_protected:
            prot_hits = len(present_protected & cluster)
            bonus += prot_hits * 120.0
        if set_name in offense_sets and ("CriticalHitDamagePercent" in cluster or "AttackPercent" in cluster):
            bonus += 6.0
        if set_name in tank_sets and ("HealthPercent" in cluster or "DefensePercent" in cluster):
            bonus += 4.0
        if set_name in ("HitSet", "WeakeningSet") and "EffectivenessPercent" in cluster:
            bonus += 12.0
        if set_name == "ResistSet" and "EffectResistancePercent" in cluster:
            bonus += 12.0
        score = cnt * 100.0 + gs_sum + bonus
        if score > best_score:
            best_score = score
            best_cluster = cluster
    return best_cluster


def recommend_mod_gem(
    item: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
    allow_speed_target: bool | None = None,
) -> dict[str, Any]:
    """Greater Mod Gem analysis & effective-GS potential engine (v2.2, reads `gear_rules.json` `mod_gem`).

    - Splits Lv90 (`reforged_greater_ranges`) vs Lv88/unreforged Lv85 (`unreforged_greater_ranges`), rolls=1..6.
    - Expected roll quality defaults to 0.50 (mean).
    - Forbids swapping into/out of Speed by default, respects set-protected stats, enforces single-slot lock
      when `modified=True`, checks effective GS gain & net total GS delta thresholds (and remod threshold).
    - Filters Lv<=84, low rank, Heroic +0, and enhance < 9; +9/+12 requires passing yellow line & rolls==1;
      rolls==2 is restricted to +15 high-value pieces.
    """
    b = _get_rules_bundle(rules, rules_path)
    r_wrap = {"_compiled_bundle": b}
    mg_cfg = b["mod_gem"]
    forbidden_map = b["mod_gem_forbidden"]
    set_protected_map = b["mod_gem_set_protected"]
    tiers_cfg = mg_cfg["roll_efficiency_tiers"]
    roll_quality = float(mg_cfg.get("expected_roll_quality", 0.50))
    allow_spd = (
        bool(mg_cfg.get("allow_speed_target_default", False))
        if allow_speed_target is None
        else bool(allow_speed_target)
    )
    min_eff_gain = float(mg_cfg.get("min_effective_gs_gain", 4.0))
    min_net_delta = float(mg_cfg.get("min_net_total_gs_delta", -2.0))
    min_remod_delta = float(mg_cfg.get("min_remod_net_total_gs_delta", 3.0))
    min_remod_spd_gain = float(mg_cfg.get("min_remod_speed_gain", 1.5))

    eff_lv, _ = _resolve_effective_level(item)
    rank = str(item.get("rank") or "Epic")
    gear = str(item.get("gear") or "Weapon")
    set_name = str(item.get("set") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    enh = int(item.get("enhance") or 0)
    subs = list(item.get("substats") or [])
    total_gs = calc_gs(item, rules=r_wrap)
    spd = int(round(_spd_sub(item)))
    _, ref_es, _ = estimate_reforged_lv90(item, rules=r_wrap)

    use_reforged_table = eff_lv >= 90
    range_tier = "reforged" if use_reforged_table else "unreforged"
    ranges_tbl = b["mod_gem_reforged_ranges"] if use_reforged_table else b["mod_gem_unreforged_ranges"]
    reforged_ranges_tbl = b["mod_gem_reforged_ranges"]

    empty_res: dict[str, Any] = {
        "eligible": False,
        "recommended": False,
        "high_mod_potential": False,
        "range_tier": range_tier,
        "locked_to_modified_slot": False,
        "modified_slot_index": None,
        "source_index": None,
        "source_stat": "",
        "source_stat_zh": "",
        "source_value": 0.0,
        "source_rolls": 0,
        "target_stat": "",
        "target_stat_zh": "",
        "expected_range": None,
        "expected_value": 0.0,
        "tier": "none",
        "tier_label": "",
        "pre_mod_effective_gs": total_gs,
        "post_mod_effective_gs": total_gs,
        "effective_gs_gain": 0.0,
        "pre_mod_total_gs": total_gs,
        "post_mod_total_gs": total_gs,
        "net_total_gs_delta": 0.0,
        "post_mod_reforged_es": ref_es,
        "warning": "",
        "suggestion": "",
        "fribbels_hint": "可联动 fribbels_optimize(use_substat_mods=True) 在全员配装时自动模拟上级变换石增益",
    }
    if not subs:
        return empty_res
    if rank not in ("Epic", "Heroic"):
        empty_res["suggestion"] = "低品质装备不建议使用属性变换石"
        return empty_res
    if eff_lv <= 84:
        empty_res["suggestion"] = f"Lv{eff_lv}<=84 旧装不建议使用属性变换石"
        return empty_res
    if rank == "Heroic" and enh == 0:
        empty_res["suggestion"] = "紫装 +0 尚未开启第 4 条副词条，暂不评估属性变换石"
        return empty_res
    if enh < 9:
        empty_res["suggestion"] = f"当前强化 +{enh} 未达 +9，暂不评估变换石潜能"
        return empty_res

    wip_passes_yellow = True
    if enh < 15:
        stage_wip = (enh // 3) * 3
        _, yellow_wip, _ = _get_track_a_thresholds(
            item=item,
            rank=rank,
            effective_level=eff_lv,
            stage=stage_wip,
            set_en=set_name,
            gear=gear,
            main_type=main_type,
            flat_count=0,
            set_tier="normal",
            account_profile={"plus0_strictness_delta": 0.0},
            bundle=b,
        )
        wip_passes_yellow = estimate_ingame_es(item, eff_lv, use_reforged=False, rules=r_wrap) >= yellow_wip

    modified_indices = [idx for idx, s in enumerate(subs) if _as_bool(s.get("modified", False))]
    locked_to_mod = bool(modified_indices)
    mod_slot_idx = modified_indices[0] if locked_to_mod else None
    eligible_indices = [mod_slot_idx] if locked_to_mod and mod_slot_idx is not None else list(range(len(subs)))
    forbidden_stats = forbidden_map.get(gear, set())
    set_protected = set_protected_map.get(set_name, set())

    full_cluster = _best_cluster_for_substats(
        subs,
        gear,
        main_type,
        set_name,
        b,
        allow_speed_target=allow_spd,
        protected_stats=set_protected,
    )
    waste_indices: list[int] = []
    if not locked_to_mod:
        for idx in eligible_indices:
            stype = str(subs[idx].get("type") or "")
            if stype == "Speed":
                continue
            if stype in set_protected:
                continue
            if stype in FLAT_STATS or (full_cluster and stype not in full_cluster):
                waste_indices.append(idx)
        if not waste_indices:
            eff_gs_all = round(
                sum(
                    _stat_gs_value(str(s.get("type") or ""), float(s.get("value") or 0), b)
                    for s in subs
                    if s.get("type") not in FLAT_STATS
                ),
                1,
            )
            empty_res["pre_mod_effective_gs"] = eff_gs_all
            empty_res["post_mod_effective_gs"] = eff_gs_all
            empty_res["suggestion"] = "副词条已同向协同或均为核心/速度词条，无需使用属性变换石"
            return empty_res
        candidate_indices = waste_indices
    else:
        candidate_indices = eligible_indices

    best_plan: dict[str, Any] | None = None
    best_rank_key: tuple[Any, ...] | None = None

    min_gs_r2 = float(tiers_cfg["2"].get("min_gs_for_roll2", 58.0))
    min_spd_r2 = int(tiers_cfg["2"].get("min_spd_for_roll2", 14))

    for idx in candidate_indices:
        src_sub = subs[idx]
        src_type = str(src_sub.get("type") or "")
        src_val = float(src_sub.get("value") or 0)
        src_rolls = (
            max(1, int(src_sub["rolls"]))
            if src_sub.get("rolls") is not None
            else _estimate_rolls_for_reforge(src_sub)
        )
        clamped_rolls = max(1, min(6, src_rolls))
        other_subs = [s for j, s in enumerate(subs) if j != idx]
        other_types = {str(s.get("type") or "") for s in other_subs}

        target_cluster = _best_cluster_for_substats(
            other_subs,
            gear,
            main_type,
            set_name,
            b,
            forbidden_stats=forbidden_stats,
            occupied_stats=other_types,
            allow_speed_target=allow_spd,
            protected_stats=set_protected,
        )
        other_cohesive_cnt = sum(
            1 for s in other_subs if s.get("type") in target_cluster and s.get("type") not in FLAT_STATS
        )
        other_eff_gs = sum(
            _stat_gs_value(str(s.get("type") or ""), float(s.get("value") or 0), b)
            for s in other_subs
            if s.get("type") in target_cluster and s.get("type") not in FLAT_STATS
        )
        src_in_cluster = src_type in target_cluster and src_type not in FLAT_STATS
        src_eff_gs = _stat_gs_value(src_type, src_val, b) if src_in_cluster else 0.0
        pre_eff_gs = round(other_eff_gs + src_eff_gs, 1)

        if src_rolls == 1:
            t_info = tiers_cfg["1"]
            tier = t_info["tier"]
            tier_label = t_info["label"]
            roll_ok = True if enh >= 15 else wip_passes_yellow
            warning = "" if roll_ok else f"+{enh} 半成品未达黄/绿线，暂不建议评估变换石"
        elif src_rolls == 2:
            t_info = tiers_cfg["2"]
            tier = t_info["tier"]
            tier_label = t_info["label"]
            is_high_val = (enh >= 15) and (total_gs >= min_gs_r2 or spd >= min_spd_r2)
            roll_ok = is_high_val
            if enh < 15:
                warning = f"「{STAT_ZH.get(src_type, src_type)}」已跳 2 次（rolls==2 仅限 +15 高分/高速主力装评估）"
            else:
                warning = (
                    ""
                    if roll_ok
                    else f"「{STAT_ZH.get(src_type, src_type)}」已跳 2 次（轻折损），当前分数/速度未达主力门槛，暂不建议洗"
                )
        else:
            t_info = tiers_cfg["3"]
            tier = t_info["tier"]
            tier_label = t_info["label"]
            roll_ok = False
            warning = f"警告：「{STAT_ZH.get(src_type, src_type)}」已跳 {src_rolls} 次（rolls>=3），属性变换折损极大，不建议洗"

        preferred_stats = [st for st in target_cluster if st not in FLAT_STATS]
        fallback_stats = [
            "CriticalHitDamagePercent",
            "CriticalHitChancePercent",
            "AttackPercent",
            "HealthPercent",
            "DefensePercent",
            "EffectivenessPercent",
            "EffectResistancePercent",
            "Speed",
        ]
        ordered_candidates = list(dict.fromkeys(preferred_stats + fallback_stats))

        for tgt_stat in ordered_candidates:
            if tgt_stat not in ranges_tbl:
                continue
            if clamped_rolls not in ranges_tbl[tgt_stat]:
                continue
            if tgt_stat in forbidden_stats:
                continue
            if tgt_stat == main_type:
                continue
            if tgt_stat in other_types:
                continue
            if locked_to_mod and src_type == "Speed" and tgt_stat != "Speed":
                continue
            if tgt_stat == "Speed" and not allow_spd:
                continue
            if locked_to_mod and src_type in set_protected and tgt_stat != src_type:
                continue
            if (not locked_to_mod) and tgt_stat == src_type:
                continue

            lo, hi = ranges_tbl[tgt_stat][clamped_rolls]
            exp_val = round(lo + (hi - lo) * roll_quality, 1)
            if locked_to_mod and tgt_stat == src_type and exp_val <= src_val:
                continue

            tgt_in_cluster = tgt_stat in target_cluster and tgt_stat not in FLAT_STATS
            tgt_eff_gs = _stat_gs_value(tgt_stat, exp_val, b) if tgt_in_cluster else 0.0
            post_eff_gs = round(other_eff_gs + tgt_eff_gs, 1)
            eff_gain = round(post_eff_gs - pre_eff_gs, 1)
            src_raw_gs = _stat_gs_value(src_type, src_val, b)
            tgt_raw_gs = _stat_gs_value(tgt_stat, exp_val, b)
            net_total_gs_delta = round(tgt_raw_gs - src_raw_gs, 1)
            post_total_gs = round(total_gs + net_total_gs_delta, 1)

            if _is_reforgeable_now(item):
                ref_src_gain = b["reforge_lv90_gains"].get(src_type, {}).get(min(6, src_rolls), 0)
                ref_src_gs = _stat_gs_value(src_type, src_val + ref_src_gain, b)
                ref_lo, ref_hi = reforged_ranges_tbl[tgt_stat][clamped_rolls]
                ref_tgt_exp = round(ref_lo + (ref_hi - ref_lo) * roll_quality, 1)
                ref_tgt_gs = _stat_gs_value(tgt_stat, ref_tgt_exp, b)
                post_mod_ref_es = round(ref_es - ref_src_gs + ref_tgt_gs, 1)
            else:
                post_mod_ref_es = round(ref_es - src_raw_gs + tgt_raw_gs, 1)

            gain_ok = (eff_gain >= min_eff_gain) and (net_total_gs_delta >= min_net_delta)
            remod_reason = ""
            if locked_to_mod:
                if src_type == "Speed" and tgt_stat == "Speed" and (exp_val - src_val) < min_remod_spd_gain:
                    gain_ok = False
                    remod_reason = f"速度预期提升仅 +{exp_val - src_val:.1f} (<{min_remod_spd_gain})，不建议重洗"
                elif net_total_gs_delta < min_remod_delta:
                    gain_ok = False
                    remod_reason = (
                        f"已改装槽位重洗总GS净增仅 {net_total_gs_delta:+.1f} (<+{min_remod_delta:.1f})，不建议重洗"
                    )

            recommended = bool(roll_ok and tgt_in_cluster and gain_ok)
            high_potential = bool(
                recommended
                and src_rolls == 1
                and other_cohesive_cnt >= 3
                and (src_type in FLAT_STATS or not src_in_cluster)
                and (enh >= 15 or (9 <= enh < 15 and wip_passes_yellow))
            )

            src_zh = STAT_ZH.get(src_type, src_type)
            tgt_zh = STAT_ZH.get(tgt_stat, tgt_stat)
            unit = "%" if "Percent" in tgt_stat else ""
            stage_prefix = "建议+15后用上级变换石" if enh < 15 else "建议用上级变换石"
            lock_note = "（已转换槽位锁定，仅可重洗此条）" if locked_to_mod else ""
            tier_tag = "Lv90重铸档" if use_reforged_table else "未重铸/Lv88档"
            if recommended:
                suggestion = (
                    f"{stage_prefix}将「{src_zh}({src_rolls}跳)」换为「{tgt_zh}」"
                    f"（{tier_tag}上级石 {lo}-{hi}{unit}，均值{exp_val}{unit}，有效GS {pre_eff_gs}->{post_eff_gs} +{eff_gain}，总GS {net_total_gs_delta:+.1f}）{lock_note}"
                )
            elif warning:
                suggestion = f"{warning}{lock_note}"
            elif remod_reason:
                suggestion = f"不建议重洗「{src_zh}({src_rolls}跳)」：{remod_reason}{lock_note}"
            else:
                suggestion = (
                    f"不建议洗「{src_zh}({src_rolls}跳)」：换为「{tgt_zh}」净收益不足"
                    f"（有效GS {eff_gain:+.1f}，总GS {net_total_gs_delta:+.1f}）{lock_note}"
                )

            plan = {
                "eligible": True,
                "recommended": recommended,
                "high_mod_potential": high_potential,
                "range_tier": range_tier,
                "locked_to_modified_slot": locked_to_mod,
                "modified_slot_index": mod_slot_idx,
                "source_index": idx,
                "source_stat": src_type,
                "source_stat_zh": src_zh,
                "source_value": src_val,
                "source_rolls": src_rolls,
                "target_stat": tgt_stat,
                "target_stat_zh": tgt_zh,
                "expected_range": [lo, hi],
                "expected_value": exp_val,
                "tier": tier,
                "tier_label": tier_label,
                "pre_mod_effective_gs": pre_eff_gs,
                "post_mod_effective_gs": post_eff_gs,
                "effective_gs_gain": eff_gain,
                "pre_mod_total_gs": total_gs,
                "post_mod_total_gs": post_total_gs,
                "net_total_gs_delta": net_total_gs_delta,
                "post_mod_reforged_es": post_mod_ref_es,
                "warning": warning,
                "suggestion": suggestion,
                "fribbels_hint": "可联动 fribbels_optimize(use_substat_mods=True) 在全员配装时自动模拟上级变换石增益",
            }
            rank_key = (
                1 if recommended else 0,
                1 if high_potential else 0,
                1 if tgt_in_cluster else 0,
                -src_rolls,
                eff_gain,
                net_total_gs_delta,
                post_eff_gs,
            )
            if best_rank_key is None or rank_key > best_rank_key:
                best_rank_key = rank_key
                best_plan = plan

    if best_plan is not None:
        return best_plan

    if locked_to_mod and mod_slot_idx is not None:
        src_sub = subs[mod_slot_idx]
        src_type = str(src_sub.get("type") or "")
        src_val = float(src_sub.get("value") or 0)
        src_rolls = (
            max(1, int(src_sub["rolls"]))
            if src_sub.get("rolls") is not None
            else _estimate_rolls_for_reforge(src_sub)
        )
        src_zh = STAT_ZH.get(src_type, src_type)
        t_key = "1" if src_rolls == 1 else ("2" if src_rolls == 2 else "3")
        empty_res.update(
            {
                "eligible": True,
                "locked_to_modified_slot": True,
                "modified_slot_index": mod_slot_idx,
                "source_index": mod_slot_idx,
                "source_stat": src_type,
                "source_stat_zh": src_zh,
                "source_value": src_val,
                "source_rolls": src_rolls,
                "tier": tiers_cfg[t_key]["tier"],
                "tier_label": tiers_cfg[t_key]["label"],
                "suggestion": f"已转换槽位为「{src_zh}({src_rolls}跳)」，保持现状不建议重洗或改换其他属性（已转换槽位锁定）",
            }
        )
    return empty_res


def recommend_mod_candidates(
    items: list[dict[str, Any]],
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
    min_enhance: int = 15,
    profile: dict[str, Any] | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Select and rank top gear candidates for Greater Mod Gems (1:1 parity with `gear_eval`; filters stoploss)."""
    b = _get_rules_bundle(rules, rules_path)
    r_wrap = {"_compiled_bundle": b}
    mg_cfg = b["mod_gem"]
    min_gs = float(mg_cfg.get("min_p15_gs_for_top_list", 55.0))
    min_spd = int(mg_cfg.get("min_p15_spd_for_top_list", 13))
    prof = (
        profile
        if profile is not None
        else (
            build_account_profile(items, rules=r_wrap)
            if len(items) >= MIN_ITEMS_FOR_AUTO_CALIBRATION
            else build_account_profile([], stage_override="mid_late", rules=r_wrap)
        )
    )

    results: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for it in items:
        eff_lv, _ = _resolve_effective_level(it)
        if eff_lv < 85:
            continue
        if int(it.get("enhance") or 0) < min_enhance:
            continue
        if it.get("rank") not in ("Epic", "Heroic"):
            continue
        gs = calc_gs(it, rules=r_wrap)
        spd = int(round(_spd_sub(it)))
        if min_enhance >= 15 and gs < min_gs and spd < min_spd:
            continue
        ev = evaluate_piece(it, profile=prof, rules=r_wrap)
        if ev["verdict"].startswith("❌"):
            continue
        mod_info = ev["mod_potential"]
        if mod_info["recommended"]:
            results.append((it, mod_info))

    results.sort(
        key=lambda pair: (
            1 if pair[1]["high_mod_potential"] else 0,
            -pair[1]["source_rolls"],
            pair[1]["effective_gs_gain"],
            pair[1]["net_total_gs_delta"],
            pair[1]["post_mod_effective_gs"],
        ),
        reverse=True,
    )
    return results


# ---------------------------------------------------------------------------
# Dynamic AccountProfile calibration & scarcity tiering
# ---------------------------------------------------------------------------


def build_account_profile(
    items: list[dict[str, Any]],
    catalog: GameCatalog | None = None,
    *,
    force_calibrate: bool = False,
    stage_override: str | None = None,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Build dynamic `AccountProfile` from the loaded inventory using `gear_rules.json`."""
    b = _get_rules_bundle(rules, rules_path)
    acct_cfg = b["account_stages"]
    cls_cfg = acct_cfg["classification"]
    stages_cfg = acct_cfg["stages"]
    cal_cfg = acct_cfg["slot_top5_calibration"]
    known_sets = b["known_sets"]
    scarce_set_cut = b["scarce_set_total_cut"]
    abundant_set_cut = b["abundant_set_total_cut"]

    calibrated = bool(force_calibrate or len(items) >= MIN_ITEMS_FOR_AUTO_CALIBRATION)

    set_counts: Counter[str] = Counter()
    slot_set_counts: Counter[tuple[str, str]] = Counter()
    lv85_plus15_gs: list[float] = []
    lv90_count = 0
    speeds_by_slot: dict[str, list[int]] = {sl: [] for sl in ALL_SLOTS}
    unknown_sets: set[str] = set()

    for it in items:
        eff_lv, _ = _resolve_effective_level(it)
        enh = int(it.get("enhance") or 0)
        set_en = str(it.get("set") or "")
        gear = str(it.get("gear") or "")
        if set_en:
            set_counts[set_en] += 1
            if set_en not in known_sets:
                unknown_sets.add(set_en)
            if gear:
                slot_set_counts[(set_en, gear)] += 1
        if eff_lv >= 90:
            lv90_count += 1
        if eff_lv >= 85 and enh >= 15:
            lv85_plus15_gs.append(_substat_es_score(_stats_dict_from_item(it, use_reforged=False), b))
        if gear in speeds_by_slot:
            speeds_by_slot[gear].append(int(round(_spd_sub(it))))

    median_gs = round(float(statistics.median(lv85_plus15_gs)), 1) if lv85_plus15_gs else 0.0

    early_c = cls_cfg["early"]
    end_c = cls_cfg["endgame"]
    if stage_override and stage_override in stages_cfg:
        stage = stage_override
    elif not calibrated:
        stage = "mid_late"
    elif (
        (lv90_count >= int(end_c["high_lv90_ge"]) and median_gs >= float(end_c["high_median_gs_ge"]))
        or (lv90_count >= int(end_c["very_high_lv90_ge"]) and median_gs >= float(end_c["very_high_median_gs_ge"]))
    ):
        stage = "endgame"
    elif (
        lv90_count < int(early_c["lv90_lt"])
        or len(lv85_plus15_gs) < int(early_c["lv85_plus_p15_lt"])
        or (median_gs < float(early_c["low_median_gs_lt"]) and lv90_count < int(early_c["low_median_lv90_lt"]))
    ):
        stage = "early"
    else:
        stage = "mid_late"

    preset = stages_cfg[stage]
    strictness_map = {"early": "lenient", "mid_late": "standard", "endgame": "strict"}
    stage_label_map = {
        "early": f"{preset['label_zh']}(Early)",
        "mid_late": f"{preset['label_zh']}(Mid-Late)",
        "endgame": f"{preset['label_zh']}(Endgame)",
    }

    bins = cal_cfg["bins"]
    above_max = int(cal_cfg["above_max_protect_spd"])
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
            if stage == "early":
                protect = int(bins[0]["protect_spd"])
            else:
                protect = above_max
                for entry in bins:
                    if fifth <= int(entry["max_fifth"]):
                        protect = int(entry["protect_spd"])
                        break
            is_bottleneck = fifth <= int(bins[0]["max_fifth"])

        slot_speed_lines[sl] = {
            "gear_zh": catalog.gear_zh(sl) if catalog else GEAR_ZH.get(sl, sl),
            "top5": top5,
            "top1": top1,
            "top5_5th": fifth,
            "top5_avg": top5_avg,
            "is_bottleneck": is_bottleneck,
            "spd_protect_line": protect,
        }
    boots_top5 = sorted(speeds_by_slot["Boots"], reverse=True)[:5]
    slot_speed_lines["Boots"] = {
        "gear_zh": catalog.gear_zh("Boots") if catalog else GEAR_ZH["Boots"],
        "top5": boots_top5,
        "top1": boots_top5[0] if boots_top5 else 0,
        "top5_5th": boots_top5[4] if len(boots_top5) >= 5 else (boots_top5[-1] if boots_top5 else 0),
        "top5_avg": round(sum(boots_top5) / len(boots_top5), 1) if boots_top5 else 0.0,
        "is_bottleneck": False,
        "spd_protect_line": (
            int(cal_cfg["boots_early_protect_spd"])
            if stage == "early"
            else int(cal_cfg["boots_default_protect_spd"])
        ),
    }

    scarce_sets: list[str] = []
    abundant_sets: list[str] = []
    if calibrated:
        scarce_sets = sorted(s for s, c in set_counts.items() if c < scarce_set_cut)
        abundant_sets = sorted(s for s, c in set_counts.items() if c >= abundant_set_cut)
    for us in sorted(unknown_sets):
        if us not in scarce_sets:
            scarce_sets.append(us)

    def _fmt_sets(names: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "set": s,
                "set_zh": (
                    catalog.set_zh(s)
                    if catalog and s in known_sets
                    else (f"未知新套装({s})" if s not in known_sets else b["set_zh"].get(s, s))
                ),
                "count": set_counts.get(s, 0),
            }
            for s in names
        ]

    return {
        "stage": stage,
        "stage_zh": stage_label_map.get(stage, preset["label_zh"]),
        "calibrated": calibrated,
        "total_items": len(items),
        "lv85_plus15_count": len(lv85_plus15_gs),
        "median_gs_85_15": median_gs,
        "lv90_count": lv90_count,
        "reforge_min_es": float(preset["reforge_cull_es"]),
        "plus0_strictness_delta": float(preset["plus0_strictness_delta"]),
        "yellow_strictness": strictness_map.get(stage, "standard"),
        "scarce_sets": scarce_sets,
        "scarce_sets_detail": _fmt_sets(scarce_sets),
        "abundant_sets": abundant_sets,
        "abundant_sets_detail": _fmt_sets(abundant_sets),
        "unknown_sets": sorted(unknown_sets),
        "slot_speed_lines": slot_speed_lines,
        "_set_counts": dict(set_counts),
        "_slot_set_counts": dict(slot_set_counts),
    }


def _extract_set_total(val: Any) -> int:
    if isinstance(val, dict):
        return int(val.get("total", 0))
    if isinstance(val, (tuple, list)) and val:
        return int(val[0])
    return int(val or 0)


def _classify_set_tier(
    set_en: str,
    gear: str,
    profile: dict[str, Any],
    bundle: dict[str, Any] | None = None,
    *,
    set_counts: dict[str, Any] | None = None,
    slot_set_counts: dict[tuple[str, str], int] | None = None,
    fallback_default_scarce: bool = False,
) -> str:
    """Return one of: 'unknown', 'scarce', 'normal', 'abundant'."""
    b = bundle if bundle is not None else _get_rules_bundle()
    if set_en and set_en not in b["known_sets"]:
        return "unknown"

    eff_sc = set_counts if set_counts is not None else (
        profile.get("_set_counts") if profile.get("calibrated") else None
    )
    eff_ssc = slot_set_counts if slot_set_counts is not None else (
        profile.get("_slot_set_counts") if profile.get("calibrated") else None
    )

    if eff_sc is not None or eff_ssc is not None:
        total_cnt = _extract_set_total(eff_sc.get(set_en, 0)) if eff_sc is not None else None
        slot_cnt = int(eff_ssc.get((set_en, gear), 0)) if eff_ssc is not None else None
        if (total_cnt is not None and total_cnt < b["scarce_set_total_cut"]) or (
            slot_cnt is not None and slot_cnt <= b["scarce_slot_set_cut"]
        ):
            return "scarce"
        if total_cnt is not None and total_cnt >= b["abundant_set_total_cut"]:
            return "abundant"
        return "normal"

    if fallback_default_scarce and set_en in b["default_scarce_sets"]:
        return "scarce"
    return "normal"


def _inspect_catalog_herodata_stale(
    catalog: GameCatalog,
    bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stale_days = int((bundle if bundle is not None else _get_rules_bundle())["herodata_stale_days"])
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
    if age_days > stale_days:
        return {
            "herodata_stale": True,
            "warnings": [
                f"本地 herodata.json 距今已 {age_days} 天未更新（超过 {stale_days} 天阈值），建议运行 python scripts/sync_upstream.py check 检查同步上游数据。"
            ],
        }
    return {"herodata_stale": False, "warnings": []}


# ---------------------------------------------------------------------------
# Track A thresholds, Track B speed chase (+9 >=12 spd), and K1-K8 rules
# ---------------------------------------------------------------------------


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
    bundle: dict[str, Any] | None = None,
) -> tuple[float, float, str]:
    """Return `(green_es, yellow_es, profile_label)` strictly from `gear_rules.json`."""
    b = bundle if bundle is not None else _get_rules_bundle()
    r_wrap = {"_compiled_bundle": b}
    delta0 = float(account_profile.get("plus0_strictness_delta", 0.0))
    st = 15 if stage >= 15 else min(stage, 12)

    # Quality check FIRST: Heroic Lv88 must NOT inherit Epic Lv88 thresholds.
    if rank == "Heroic":
        green = b["heroic_green"][st]
        yellow = b["heroic_yellow"][st]
        if st == 0:
            c0 = round(green + delta0, 1)
            return c0, round(yellow + delta0, 1), f"Lv{effective_level}紫装"
        return green, yellow, f"Lv{effective_level}紫装"

    # Epic gear: distinguish Lv88+ vs Lv85
    if effective_level >= 88:
        green = b["epic88_green"][st]
        yellow = b["epic88_yellow"][st]
        if st == 0:
            return round(green + delta0, 1), round(yellow + delta0, 1), f"Lv{effective_level}红装"
        return green, yellow, f"Lv{effective_level}红装"

    if st == 0:
        p0_cfg = b["epic85_p0"]
        if flat_count == 1:
            c0 = round(p0_cfg["single_flat"] + delta0, 1)
            return c0, c0, "Lv85红装(单固定值)"
        relaxed_sets = b["relaxed_plus0_sets"]
        relaxed_set = (set_en in relaxed_sets and set_tier != "abundant") or set_tier in ("scarce", "unknown")
        if (relaxed_set and (set_en in relaxed_sets or has_plus0_synergy(item, rules=r_wrap))) or (
            gear == "Boots" and main_type == "Speed"
        ):
            c0 = round(p0_cfg["relaxed_or_speed_boots"] + delta0, 1)
            return c0, c0, "Lv85红装(稀缺/高价值套/速度鞋放宽)"
        if has_plus0_synergy(item, rules=r_wrap):
            c0 = round(p0_cfg["synergy"] + delta0, 1)
            return c0, c0, "Lv85红装"
        c0 = round(p0_cfg["no_synergy"] + delta0, 1)
        return c0, c0, "Lv85红装(无协同普通套)"

    return b["epic85_green"][st], b["epic85_yellow"][st], "Lv85红装"


def _evaluate_speed_track(
    item: dict[str, Any],
    effective_level: int,
    *,
    cur_es: float,
    flat_count: int,
    has_hard_conflict: bool,
    catalog: GameCatalog | None,
    account_profile: dict[str, Any],
    bundle: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Evaluate Track B (speed gambling) directly from `gear_rules.json` `track_b_speed_rules`.

    Boots NEVER enter Track B. Includes +9 non-Boots >=12 speed protection (`heroic_other: {9: 12, 12: 12}`).
    """
    b = bundle if bundle is not None else _get_rules_bundle()
    gear = str(item.get("gear") or "")
    if gear in b["track_b_exclude_slots"]:
        return None

    cur_spd = int(round(_spd_sub(item)))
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
    explicit_rolls = int(spd_sub["rolls"]) if spd_sub.get("rolls") is not None else None

    steps_left, existing_steps_left = _remaining_rolls(rank, enhance)
    is_epic = rank == "Epic"
    max_spd_roll = 5 if effective_level >= 88 else 4
    avg_spd_hit = 3.5 if effective_level >= 88 else 3.0
    spd_chances = steps_left if is_epic else existing_steps_left
    max_possible_spd = cur_spd + spd_chances * max_spd_roll
    reforge_spd_est = 4 if (_is_reforgeable(item) and max_possible_spd >= 16) else (3 if _is_reforgeable(item) else 0)
    max_reforged_spd = max_possible_spd + reforge_spd_est

    is_flat_right = gear in ("Necklace", "Ring") and main_type in FLAT_STATS
    is_wh = gear in ("Weapon", "Helmet")
    is_speed_set = set_en == "SpeedSet"
    plus0_delta = float(account_profile.get("plus0_strictness_delta", 0.0))
    gear_label = catalog.gear_zh(gear) if catalog else GEAR_ZH.get(gear, gear)

    passed = False
    is_s_tier = False
    force_max_reforge = False
    track_rule = ""
    verdict_text = ""

    fr = b["track_b_flat_right"]
    p0 = b["track_b_plus0"]
    mid = b["track_b_mid"]

    if is_flat_right:
        if stage == 0:
            req0 = int(fr["plus0_min_spd"])
            passed = cur_spd >= req0
            is_s_tier = False
            track_rule = f"右三件固定主属赌速(+0仅{req0}速起)"
            if passed:
                verdict_text = f"🔥赌速达标(右三固值{req0}速起赌，当前{cur_spd}速 >= +0红线{req0}速)"
        elif stage == 3:
            req3 = int(fr["plus3_min_spd"])
            min_rolls = int(fr["plus3_min_rolls"])
            jumped = (
                (explicit_rolls >= min_rolls and cur_spd >= req3)
                if explicit_rolls is not None
                else (cur_spd >= req3)
            )
            passed = jumped
            is_s_tier = cur_spd >= 8
            track_rule = f"右三件固定主属赌速(+3必须跳速≥{req3})"
            if passed:
                verdict_text = f"🔥赌速达标(右三固值+3已跳速，当前{cur_spd}速)"
        elif stage == 6:
            cut6 = int(fr["plus6_speed_set_min_spd"] if is_speed_set else fr["plus6_other_set_min_spd"])
            passed = cur_spd >= cut6
            is_s_tier = cur_spd >= 11
            track_rule = f"右三件固定主属赌速(+6≥{cut6}速)"
            if passed:
                verdict_text = f"🔥赌速达标(右三固值当前{cur_spd}速 >= +6红线{cut6}速)"
        elif stage == 9:
            cut9 = int(fr["plus9_hard_protect_min_spd"])
            passed = cur_spd >= cut9
            is_s_tier = passed
            force_max_reforge = passed
            track_rule = f"右三件固定主属赌速(+9≥{cut9}速绝不止损直接拉满重铸)"
            if passed:
                verdict_text = f"🔥赌速达标(右三固值+9达{cur_spd}速 >= {cut9}速绝不止损线)"
        else:
            cut = int(fr["plus12_hard_protect_min_spd"] if stage == 12 else fr["plus15_hard_protect_min_spd"])
            passed = cur_spd >= cut
            is_s_tier = passed
            force_max_reforge = passed
            track_rule = f"右三件固定主属赌速(+{stage}≥{cut}速绝不止损直接拉满重铸)"
            if passed:
                verdict_text = f"🔥赌速达标(右三固值+{stage}达{cur_spd}速 >= {cut}速绝不止损线)"
    elif has_hard_conflict and stage == 0 and cur_spd < 4:
        passed = False
        track_rule = "套装主属强冲突(+0仅≥4速可转赌速)"
    elif stage == 0:
        if effective_level <= 84:
            req_low = int(p0["lv84_or_lower_min_spd"])
            passed = cur_spd >= req_low
            is_s_tier = passed
            track_rule = f"≤Lv84赌速特例(Lv{effective_level}, +0要求≥{req_low}速)"
            if passed:
                verdict_text = f"🔥赌速达标(Lv{effective_level}<=84 {req_low}速起赌，当前{cur_spd}速 >= +0红线{req_low}速)"
        elif is_wh:
            if rank == "Epic":
                req = int(p0["epic_wh_dual_flat_min_spd"] if flat_count >= 2 else p0["epic_wh_min_spd"])
                passed = cur_spd >= req
                is_s_tier = cur_spd >= 4
                extra = f"（含双固值要求>={req}速）" if flat_count >= 2 else ""
                track_rule = f"红装武/头全套赌速(+0≥{req}速{extra})"
                if passed:
                    verdict_text = f"🔥赌速达标(武/头当前{cur_spd}速 >= +0红线{req}速{extra})"
            else:
                req_h_wh = int(p0["heroic_wh_min_spd"])
                passed = cur_spd >= req_h_wh
                is_s_tier = cur_spd >= 4
                track_rule = f"紫装武/头放开{req_h_wh}速起赌(+0≥{req_h_wh}速，试+3)"
                if passed:
                    verdict_text = f"🔥赌速达标(紫装武/头当前{cur_spd}速 >= +0红线{req_h_wh}速，试+3)"
        else:
            if rank == "Epic":
                req_eo = int(p0["epic_other_min_spd"])
                if cur_spd >= req_eo:
                    passed = True
                    is_s_tier = True
                    track_rule = f"{gear_label}赌速(+0≥{req_eo}速)"
                    verdict_text = f"🔥赌速达标(当前{cur_spd}速 >= +0红线{req_eo}速)"
                else:
                    obs = p0["epic_other_3spd_high_es"]
                    spd3_es_cut = round(float(obs["base_es_cut"]) + plus0_delta, 1)
                    if (
                        cur_spd >= int(obs["min_spd"])
                        and flat_count <= int(obs["max_flat_subs"])
                        and cur_es >= spd3_es_cut
                    ):
                        passed = True
                        is_s_tier = False
                        track_rule = (
                            f"{gear_label}统一3速高分观察(≤{int(obs['max_flat_subs'])}固值且估ES={cur_es}≥{spd3_es_cut})"
                        )
                        verdict_text = (
                            f"🔥赌速达标(3速高分观察：<={int(obs['max_flat_subs'])}固值且估ES={cur_es} >= {spd3_es_cut})"
                        )
                    else:
                        passed = False
                        track_rule = f"{gear_label}赌速(+0需≥{req_eo}速，或红装3速且≤1固值且估ES≥{spd3_es_cut})"
            else:
                req_ho = int(p0["heroic_other_min_spd"])
                passed = cur_spd >= req_ho
                is_s_tier = passed
                track_rule = f"紫装{gear_label}赌速(+0≥{req_ho}速)"
                if passed:
                    verdict_text = f"🔥赌速达标(紫装当前{cur_spd}速 >= +0红线{req_ho}速)"
    else:
        if rank == "Epic":
            spd_cuts = mid["epic_speed_set"] if is_speed_set else mid["epic_other_set"]
            s_cuts = {3: 8, 6: 11, 9: 13, 12: 15, 15: 17} if is_speed_set else {3: 8, 6: 12, 9: 14, 12: 16, 15: 18}
            label_prefix = "速度套红装赌速" if is_speed_set else "非速度红装赌速"
        else:
            spd_cuts = mid["heroic_wh"] if is_wh else mid["heroic_other"]
            s_cuts = {3: 8, 6: 11, 9: 14, 12: 14, 15: 16} if is_wh else {3: 8, 6: 12, 9: 14, 12: 15, 15: 17}
            label_prefix = "紫装武/头赌速" if is_wh else "紫装非武头赌速"

        req = spd_cuts[stage]
        passed = cur_spd >= req
        is_s_tier = cur_spd >= s_cuts[stage]
        track_rule = f"{label_prefix}(+{stage}≥{req}速)"
        if passed:
            verdict_text = f"🔥赌速达标(当前{cur_spd}速 >= +{stage}红线{req}速)"

    if not passed:
        return {
            "passed": False,
            "tier": "B级/止损",
            "action": "赌速止损",
            "rule": track_rule,
            "verdict_text": "",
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
        + (3.0 if _is_reforgeable(item) else 0.0)
        + (10.0 if force_max_reforge else 0.0)
        - (6.0 if is_flat_right and not force_max_reforge else 0.0)
    )
    return {
        "passed": True,
        "tier": tier,
        "action": action,
        "rule": track_rule,
        "verdict_text": verdict_text,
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
    bundle: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """Evaluate exact K1-K8 cross-track safety nets from `gear_rules.json` `k_archetypes`."""
    b = bundle if bundle is not None else _get_rules_bundle()
    k_cfg = b["k_cfg"]
    common_cfg = k_cfg["common"]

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

    w_cr = b["substat_gs_weights"].get("CriticalHitChancePercent", 1.6)
    w_cd = b["substat_gs_weights"].get("CriticalHitDamagePercent", 1.14)
    w_spd = b["substat_gs_weights"].get("Speed", 2.0)

    hits: list[tuple[str, str]] = []
    is_right = gear in ("Necklace", "Ring", "Boots")
    min_stage = int(common_cfg["min_stage"])
    require_yellow = bool(common_cfg.get("require_yellow_es", True))
    es_ok = (cur_es >= yellow_es) if require_yellow else True

    if stage >= min_stage and es_ok and not has_hard_conflict and not bad_right_main and not eff_res_split:
        core_cuts = b["k_core_cuts"]
        core_cut = core_cuts.get(stage, core_cuts[max(k for k in core_cuts if k <= stage)])

        k1 = k_cfg["K1"]
        if (
            (cr == 0 if k1.get("cr_must_be_zero", True) else True)
            and max(atk_p, cd) >= core_cut
            and (atk_p + cd) >= max(float(k1["sum_min_base"]), core_cut + float(k1["sum_min_core_offset"]))
            and set_en not in k1["excluded_sets"]
            and (not is_right or main_type not in k1["excluded_right_mains"])
        ):
            hits.append(
                (
                    "K1",
                    f"{k1['label']}（零暴击, 攻%{int(atk_p)}%+爆伤{int(cd)}%，ES {cur_es}≥黄灯{yellow_es}）",
                )
            )

        k2 = k_cfg["K2"]
        if (
            (cr == 0 if k2.get("cr_must_be_zero", True) else True)
            and (cd == 0 if k2.get("cd_must_be_zero", True) else True)
            and atk_p >= core_cut
            and (hp_p + def_p + spd * w_spd + eff_p + res_p) >= float(k2["support_sum_min"])
            and set_en not in k2["excluded_sets"]
            and (not is_right or main_type not in k2["excluded_right_mains"])
        ):
            hits.append(
                (
                    "K2",
                    f"{k2['label']}（零双暴, 攻%+{int(atk_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es}）",
                )
            )

        k3 = k_cfg["K3"]
        if (
            (atk_p == 0 if k3.get("atk_must_be_zero", True) else True)
            and hp_p >= core_cut
            and (cr * w_cr + cd * w_cd) >= float(k3["crit_score_min"])
            and set_en not in k3["excluded_sets"]
            and (not is_right or main_type not in k3["excluded_right_mains"])
        ):
            hits.append(
                (
                    "K3",
                    f"{k3['label']}（零攻击, 生命%+{int(hp_p)}%≥{int(core_cut)}%+双暴，ES {cur_es}≥黄灯{yellow_es}）",
                )
            )

        k4 = k_cfg["K4"]
        k4_crit = (cr * w_cr + cd * w_cd) >= float(k4["crit_score_min"])
        k4_tank = (hp_p + res_p) >= float(k4["tank_sum_min"])
        k4_main_ok = not is_right or (
            main_type not in k4["excluded_right_mains"]
            and (k4_crit or main_type not in k4["tank_only_excluded_right_mains"])
        )
        if df_ok := (def_p >= core_cut and (k4_crit or k4_tank) and set_en not in k4["excluded_sets"] and k4_main_ok):
            del df_ok
            flavor = "防核双暴" if k4_crit else "防血抗反手"
            hits.append(
                (
                    "K4",
                    f"{k4['label']}（{flavor}, 防御%+{int(def_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es}）",
                )
            )

        k5 = k_cfg["K5"]
        if (
            eff_p >= core_cut
            and (
                spd >= float(k5["min_spd"])
                or atk_p >= float(k5["min_atk"])
                or (cr * w_cr + cd * w_cd) >= float(k5["min_crit_score"])
            )
            and set_en not in k5["excluded_sets"]
            and (not is_right or main_type not in k5["excluded_right_mains"])
        ):
            hits.append(
                (
                    "K5",
                    f"{k5['label']}（命中%+{int(eff_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es}）",
                )
            )

        k6 = k_cfg["K6"]
        sec_min = float(k6["secondary_min"])
        sec_ok = any(float(aug.get(st_key, 0) or 0) >= sec_min for st_key in k6["secondary_stats"])
        if (
            res_p >= core_cut
            and sec_ok
            and set_en not in k6["excluded_sets"]
            and (not is_right or main_type not in k6["excluded_right_mains"])
        ):
            hits.append(
                (
                    "K6",
                    f"{k6['label']}（抗性%+{int(res_p)}%≥{int(core_cut)}%，ES {cur_es}≥黄灯{yellow_es}）",
                )
            )

        k7 = k_cfg["K7"]
        if (
            set_en in k7["allowed_sets"]
            and max(hp_p, def_p) >= core_cut
            and (hp_p + def_p + res_p + eff_p) >= float(k7["bulk_sum_min"])
            and (not is_right or main_type in k7["allowed_right_mains"])
        ):
            hits.append(
                (
                    "K7",
                    f"{k7['label']}（血%+防%+抗%+命%={int(hp_p + def_p + res_p + eff_p)}%，ES {cur_es}≥黄灯{yellow_es}）",
                )
            )

    k8 = k_cfg["K8"]
    k8_t = k8["thresholds_le_9"] if stage <= 9 else k8["thresholds_gt_9"]
    k8_pct = float(k8_t["pct"])
    k8_cd = float(k8_t["cd"])
    k8_cr = float(k8_t["cr"])
    k8_spd = float(k8_t["spd"])
    max_pct_stat = max(
        ("攻击%", atk_p),
        ("生命%", hp_p),
        ("防御%", def_p),
        ("效果命中%", eff_p),
        ("效果抗性%", res_p),
        key=lambda x: x[1],
    )
    if spd >= k8_spd:
        hits.append(("K8", f"{k8['label']}（速度+{int(spd)}≥{int(k8_spd)}，无视黄灯分）"))
    elif cd >= k8_cd:
        hits.append(("K8", f"{k8['label']}（爆伤+{int(cd)}%≥{int(k8_cd)}%，无视黄灯分）"))
    elif cr >= k8_cr:
        hits.append(("K8", f"{k8['label']}（暴击+{int(cr)}%≥{int(k8_cr)}%，无视黄灯分）"))
    elif max_pct_stat[1] >= k8_pct:
        hits.append(("K8", f"{k8['label']}（{max_pct_stat[0]}+{int(max_pct_stat[1])}%≥{int(k8_pct)}%，无视黄灯分）"))

    return hits


def _disposal_hint(enh: int, eff_lv: int) -> str:
    if enh == 0:
        return "萃取" if eff_lv >= 85 else "出售或萃取"
    return "出售换金币+强化粉"


def _sanitize_stoploss_mod_advice(mod_info: dict[str, Any]) -> dict[str, Any]:
    out = dict(mod_info)
    if out.get("recommended") or out.get("high_mod_potential"):
        out["suggestion"] = "装备已判止损，不建议使用属性变换石"
    out["recommended"] = False
    out["high_mod_potential"] = False
    return out


# ---------------------------------------------------------------------------
# Single-piece evaluator (100% parity with gear_eval.evaluate_piece)
# ---------------------------------------------------------------------------


def evaluate_piece(
    item: dict[str, Any],
    *,
    set_counts: dict[str, Any] | None = None,
    slot_set_counts: dict[tuple[str, str], int] | None = None,
    profile: dict[str, Any] | None = None,
    stage: str = "mid_late",
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Evaluate a single gear piece with 100% zero-drift parity to `gear_eval.evaluate_piece`."""
    b = _get_rules_bundle(rules, rules_path)
    r_wrap = {"_compiled_bundle": b}
    prof = (
        profile
        if profile is not None
        else build_account_profile([], stage_override=stage, rules=r_wrap)
    )
    eff_lv, _ = _resolve_effective_level(item)
    rank = str(item.get("rank") or "Epic")
    enh = int(item.get("enhance") or 0)
    gear = str(item.get("gear") or "Weapon")
    set_name = str(item.get("set") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    gs = calc_gs(item, rules=r_wrap)
    es = estimate_ingame_es(item, eff_lv, use_reforged=False, rules=r_wrap)
    spd = _spd_sub(item)
    ref_gs, ref_es, ref_spd = estimate_reforged_lv90(item, rules=r_wrap)
    enh_stage = _enhance_stage(enh)
    disposal = _disposal_hint(enh, eff_lv)
    locked = is_locked(item)
    scarcity = _classify_set_tier(
        set_name,
        gear,
        prof,
        b,
        set_counts=set_counts,
        slot_set_counts=slot_set_counts,
        fallback_default_scarce=True,
    )
    flat_sub_count = sum(1 for s in (item.get("substats") or []) if s.get("type") in FLAT_STATS)
    scarce_tol = b["scarce_yellow_tolerance"]
    mod_advice = recommend_mod_gem(item, rules=r_wrap)

    def _result(verdict: str, archetypes: list[str] | None = None) -> dict[str, Any]:
        mod_out = _sanitize_stoploss_mod_advice(mod_advice) if verdict.startswith("❌") else dict(mod_advice)
        return {
            "verdict": verdict,
            "es": es,
            "gs": gs,
            "spd": int(spd),
            "effective_level": eff_lv,
            "archetypes": archetypes if archetypes is not None else [],
            "locked": locked,
            "scarcity": scarcity,
            "account_stage": prof["stage"],
            "reforged_gs": ref_gs,
            "reforged_es": ref_es,
            "reforged_spd": ref_spd,
            "mod_advice": mod_out,
            "mod_potential": mod_out,
            "rules_source": b["source"],
            "rule_version": b["rule_version"],
            "game_baseline": b["game_baseline"],
        }

    def _protect_unknown(verdict: str) -> str:
        if scarcity == "unknown" and verdict.startswith("❌"):
            return f"⚠️未知新套装保护({_set_display_name(set_name, b)}，绝不误杀，请人工复核；原判:{verdict})"
        return verdict

    # 1. Quality FIRST
    if rank not in ("Epic", "Heroic"):
        return _result(f"❌止损(品质为{RANK_ZH.get(rank, rank)}装，直接淘汰，建议{disposal})")

    # 1.5 Lv85+ +15 finished gear: unified reforged ES / speed + dynamic cull_es + K8 + scarcity protection
    if enh >= 15 and eff_lv >= 85:
        cull_es = float(prof.get("reforge_min_es", REFORGE_MIN_ES_DEFAULT))
        slot_spd_cut = int(
            (prof.get("slot_speed_lines") or {})
            .get(gear, {})
            .get("spd_protect_line", 12 if gear in ("Weapon", "Helmet") else 13)
        )
        high_spd_p15 = (int(round(spd)) >= REFORGE_MIN_SPEED_HARD_PROTECT) or (ref_spd >= slot_spd_cut)
        scarce_p15 = scarcity in ("unknown", "scarce") or (
            set_name in b["relaxed_plus0_sets"] and gear == "Boots" and main_type == "Speed"
        )
        k_p15_cut = round(cull_es - scarce_tol, 1) if scarcity in ("scarce", "unknown") else cull_es
        flat_right_p15 = gear in ("Necklace", "Ring", "Boots") and main_type in FLAT_STATS
        strong_conflict_p15 = _is_strong_set_main_conflict(set_name, main_type, b)
        eff_res_split_p15, _ = _check_eff_res_split_stoploss(item, eff_lv)
        k_hits_p15 = _evaluate_k_rules(
            item,
            cur_es=ref_es,
            yellow_es=k_p15_cut,
            stage=15,
            has_hard_conflict=strong_conflict_p15,
            bad_right_main=flat_right_p15,
            eff_res_split=eff_res_split_p15,
            bundle=b,
        )
        archetypes_p15 = [desc for _, desc in k_hits_p15]
        has_k8_p15 = any(code == "K8" for code, _ in k_hits_p15)
        es_label = "重铸后ES" if _is_reforgeable_now(item) else "成品ES"
        mod_tag_p15 = (
            f"｜💎高变换潜能(换「{mod_advice['source_stat_zh']}」->「{mod_advice['target_stat_zh']}」有效GS≈{mod_advice['post_mod_effective_gs']})"
            if mod_advice["high_mod_potential"]
            else ""
        )
        if high_spd_p15:
            return _result(
                f"🔥+15高速保护(当前{int(spd)}速/重铸后{ref_spd}速，{es_label}={ref_es}){mod_tag_p15}",
                archetypes_p15,
            )
        if has_k8_p15:
            return _result(
                f"💎+15单条极值保底({es_label}={ref_es}，命中K8极值，建议锁定留作特化散件){mod_tag_p15}",
                archetypes_p15,
            )
        if ref_es >= round(cull_es + 5.0, 1):
            return _result(
                f"✅+15成品保留({es_label}={ref_es} >= {round(cull_es + 5.0, 1)}){mod_tag_p15}",
                archetypes_p15,
            )
        if ref_es >= cull_es:
            return _result(
                f"⚠️+15重铸边缘观察({es_label}={ref_es}，处于{cull_es:.1f}-{cull_es + 4.9:.1f}区间，按需保留){mod_tag_p15}",
                archetypes_p15,
            )
        if scarce_p15:
            tag_u = f"{_set_display_name(set_name, b)}，" if scarcity == "unknown" else ""
            return _result(
                f"⚠️+15稀缺套保护({tag_u}{es_label}={ref_es} < 淘汰线{cull_es:.1f}，稀缺/缺位保底，人工复核){mod_tag_p15}",
                archetypes_p15,
            )
        if mod_advice["high_mod_potential"] and mod_advice["post_mod_reforged_es"] >= cull_es:
            return _result(
                f"⚠️+15高变换潜能观察({es_label}={ref_es}，打变换石后预计ES={mod_advice['post_mod_reforged_es']} >= {cull_es:.1f}){mod_tag_p15}",
                archetypes_p15,
            )
        return _result(
            _protect_unknown(f"❌止损(+15{es_label}={ref_es} < 淘汰线{cull_es:.1f}且无高速/K8/稀缺保底，建议出售或萃取)"),
            archetypes_p15,
        )

    # 2. Track B speed chase
    spd_eval = _evaluate_speed_track(
        item,
        eff_lv,
        cur_es=es,
        flat_count=flat_sub_count,
        has_hard_conflict=False,
        catalog=None,
        account_profile=prof,
        bundle=b,
    )
    spd_passed = bool(spd_eval and spd_eval["passed"])
    spd_verdict = spd_eval["verdict_text"] if (spd_passed and spd_eval) else None
    hard_protected_flat = bool(spd_passed and spd_eval and spd_eval.get("force_max_reforge"))

    # 3. <=Lv84 gate for 0 <= enh < 15
    if eff_lv <= 84 and 0 <= enh < 15:
        if spd_verdict:
            return _result(f"{spd_verdict}，优先继续强化")
        return _result(_protect_unknown(f"❌止损(Lv{eff_lv}<=84的+{enh}未满级胚且未达赌速线，建议{disposal})"))

    # 4. Flat right-side main
    flat_right = gear in ("Necklace", "Ring", "Boots") and main_type in FLAT_STATS
    if flat_right:
        if spd_verdict:
            suffix = "，必须锁定继续强化" if hard_protected_flat else "，优先继续强化"
            return _result(f"{spd_verdict}{suffix}")
        return _result(_protect_unknown(f"❌止损(右三件固值主属且未达赌速线，建议{disposal})"))

    # 5. Strong set-main conflict
    strong_conflict = _is_strong_set_main_conflict(set_name, main_type, b)
    if strong_conflict:
        has_4spd_gamble = bool(spd_verdict) and (spd >= 4 if enh_stage == 0 else True)
        if has_4spd_gamble:
            return _result(f"{spd_verdict}，优先继续强化")
        set_cn = _set_display_name(set_name, b)
        main_cn = STAT_ZH.get(main_type, main_type)
        return _result(_protect_unknown(f"❌止损(套装与主属强冲突：{set_cn}配{main_cn}且无4速赌速，建议{disposal})"))

    green_es, yellow_es, _ = _get_track_a_thresholds(
        item=item,
        rank=rank,
        effective_level=eff_lv,
        stage=enh_stage,
        set_en=set_name,
        gear=gear,
        main_type=main_type,
        flat_count=0,  # gear_eval computes base Track A threshold; single_flat +0 checked in step 10
        set_tier=scarcity,
        account_profile=prof,
        bundle=b,
    )
    eff_res_split, _ = _check_eff_res_split_stoploss(item, eff_lv)
    k_yellow_cut = round(yellow_es - scarce_tol, 1) if scarcity in ("scarce", "unknown") else yellow_es
    k_hits = _evaluate_k_rules(
        item,
        cur_es=es,
        yellow_es=k_yellow_cut,
        stage=enh_stage,
        has_hard_conflict=strong_conflict,
        bad_right_main=flat_right,
        eff_res_split=eff_res_split,
        bundle=b,
    )
    archetypes = [desc for _, desc in k_hits]
    has_k8 = any(code == "K8" for code, _ in k_hits)

    # 6. Track B pass
    if spd_verdict:
        return _result(f"{spd_verdict}，优先继续强化", archetypes)

    # 7. Dual flat substats
    if flat_sub_count >= 2:
        return _result(_protect_unknown(f"❌止损(双固定值副词条且无赌速，建议{disposal})"))

    # 8. +6 Eff+Res fork
    if eff_res_split and not has_k8:
        return _result(_protect_unknown(f"❌止损(命中与抗性双向分叉：+{enh_stage}命/抗均有跳点 rolls>=2，建议{disposal})"))

    # 9. Heroic +0 non-speed strict gate
    if rank == "Heroic" and enh_stage == 0:
        if flat_sub_count >= 1:
            return _result(_protect_unknown(f"❌止损(紫装+0非赌速含固定值副词条，建议{disposal})"))
        if not _non_flat_three_synergized(item, b):
            return _result(_protect_unknown(f"❌止损(紫装+0非赌速3条副词条未同向协同，建议{disposal})"))

    # 10. Single-flat Lv85+ Epic stage-split check (covers Lv85 and Lv88/90)
    if flat_sub_count == 1 and rank == "Epic" and eff_lv >= 85 and not has_k8:
        lv_tag = "85" if eff_lv == 85 else f"Lv{eff_lv}"
        if enh_stage == 0:
            single_flat_base = b["epic88_single_flat_plus0"] if eff_lv >= 88 else b["epic85_p0"]["single_flat"]
            single_flat_cut0 = round(single_flat_base + float(prof["plus0_strictness_delta"]), 1)
            if not _non_flat_three_synergized(item, b):
                return _result(_protect_unknown(f"❌止损(单固定值{lv_tag}红其余3条未同向协同，建议{disposal})"))
            if es < single_flat_cut0:
                return _result(_protect_unknown(f"❌止损(单固定值{lv_tag}红+0估ES={es} < 单固门槛{single_flat_cut0}，建议{disposal})"))
        elif enh_stage in (3, 6, 9, 12):
            flat_sub = next(s for s in (item.get("substats") or []) if s.get("type") in FLAT_STATS)
            flat_rolls = _sub_rolls(flat_sub, eff_lv)
            if flat_rolls >= 2:
                return _result(_protect_unknown(f"❌止损(单固定值{lv_tag}红+{enh_stage}固定值已吸收跳数 rolls={flat_rolls}>=2，建议{disposal})"))
            if es < green_es and not (es >= k_yellow_cut and archetypes):
                if scarcity in ("scarce", "unknown") and es >= round(yellow_es - scarce_tol, 1):
                    label = _set_display_name(set_name, b) if scarcity == "unknown" else "稀缺套"
                    return _result(
                        f"⚠️稀缺套人工确认({label}单固定值0跳+{enh_stage}估ES={es}，接近绿/黄线，人工复核)",
                        archetypes,
                    )
                return _result(
                    _protect_unknown(f"❌止损(单固定值{lv_tag}红+{enh_stage}估ES={es}未达绿线{green_es}且无跨界保底，建议{disposal})")
                )

    # 11. 0-flat four-uncohesive +0 Epic
    if rank == "Epic" and enh_stage == 0 and flat_sub_count == 0 and not has_plus0_synergy(item, rules=r_wrap):
        if scarcity == "unknown":
            return _result(f"⚠️稀缺套观察({_set_display_name(set_name, b)}词条偏散，人工复核)")
        if scarcity == "scarce":
            return _result("⚠️稀缺套观察(词条偏散，人工复核)")
        return _result(f"❌止损(无固值词条分裂四不像，建议{disposal})")

    # 12. Track A green/yellow/red + K1-K8 + scarce grace (K1-K7 share scarce_tol) + high mod potential tag
    mod_tag = (
        f"｜💎高变换潜能(换「{mod_advice['source_stat_zh']}」->「{mod_advice['target_stat_zh']}」有效GS≈{mod_advice['post_mod_effective_gs']})"
        if mod_advice["high_mod_potential"]
        else ""
    )
    if es >= green_es:
        verdict = f"✅绿灯继续强(估ES={es} >= +{enh_stage}绿线{green_es}){mod_tag}"
    elif es >= yellow_es:
        if archetypes:
            verdict = f"💎黄灯+跨界保留(估ES={es}，可留给跨界/后续角色){mod_tag}"
        else:
            verdict = f"⚠️黄灯观望(估ES={es}，仅当词条高度协同或稀缺套才继续){mod_tag}"
    else:
        if has_k8:
            verdict = f"💎单条极值保底(估ES={es}，命中K8极值，建议锁定留作特化散件)"
        elif scarcity in ("scarce", "unknown") and es >= round(yellow_es - scarce_tol, 1):
            tag = f"{_set_display_name(set_name, b)}，" if scarcity == "unknown" else ""
            if archetypes:
                verdict = f"💎稀缺套+跨界保留({tag}估ES={es}，距+{enh_stage}黄线{yellow_es}差<={scarce_tol}分，稀缺宽容命中跨界保底){mod_tag}"
            else:
                verdict = f"⚠️稀缺套人工确认({tag}估ES={es}，距+{enh_stage}黄线{yellow_es}差<={scarce_tol}分，稀缺保护){mod_tag}"
        else:
            verdict = _protect_unknown(f"❌红灯止损(估ES={es} < +{enh_stage}黄线{yellow_es}，建议{disposal})")

    return _result(verdict, archetypes)


# ---------------------------------------------------------------------------
# Batch evaluator for MCP / CLI (`evaluate_enhance_and_reforge`)
# ---------------------------------------------------------------------------


def _format_substats_zh(item: dict[str, Any], catalog: GameCatalog) -> list[str]:
    out: list[str] = []
    for sub in item.get("substats") or []:
        st = str(sub.get("type") or "")
        val = sub.get("value", 0)
        suffix = "%" if "Percent" in st else ""
        mod_mark = "[已换]" if _as_bool(sub.get("modified", False)) else ""
        out.append(f"{catalog.stat_zh(st)}+{val}{suffix}{mod_mark}")
    return out


def _item_brief(
    item: dict[str, Any],
    catalog: GameCatalog,
    *,
    effective_level: int,
    level_corrected: bool,
    cur_gs: float,
    reforged_gs: float,
    cur_es: float,
    reforged_es: float,
    cur_spd: int,
    set_tier: str,
    mod_advice: dict[str, Any],
    bundle: dict[str, Any],
) -> dict[str, Any]:
    gear = str(item.get("gear") or "")
    set_en = str(item.get("set") or "")
    rank = str(item.get("rank") or "")
    main = item.get("main") or {}
    main_type = str(main.get("type") or "")
    equipped_by = item.get("equippedByName")
    is_unknown = bool(set_en) and set_en not in bundle["known_sets"]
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
        "reforged_gs": reforged_gs,
        "speed": cur_spd,
        "equipped_by": equipped_by,
        "equipped_by_zh": catalog.hero_zh(equipped_by) if equipped_by else None,
        "locked": is_locked(item),
        "storage": _as_bool(item.get("storage", False)),
        "mod_advice": mod_advice,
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
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Run Single-Source-of-Truth dual-track (+0~+12 ES + speed chase + K1-K8), reforge & Mod Gem evaluation."""
    b = _get_rules_bundle(rules, rules_path)
    r_wrap = {"_compiled_bundle": b}

    # Prepare evaluation items without mutating caller items or rounding float substats / fabricating rolls.
    prepared: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for raw_it in raw_items:
        meta_it = augment_item(copy.deepcopy(raw_it))
        eval_it = copy.deepcopy(raw_it)
        eval_it["id"] = meta_it["id"]
        eval_it["locked"] = is_locked(raw_it)
        eval_it["storage"] = meta_it["storage"]
        eval_it.setdefault("material", meta_it.get("material", "Hunt"))
        prepared.append((eval_it, meta_it))

    eval_items = [pair[0] for pair in prepared]
    profile = (
        account_profile
        if account_profile is not None
        else build_account_profile(eval_items, catalog, rules=r_wrap)
    )

    normal_candidates: list[dict[str, Any]] = []
    manual_review_candidates: list[dict[str, Any]] = []
    stoploss_candidates: list[dict[str, Any]] = []
    speed_candidates: list[dict[str, Any]] = []
    reforge_candidates: list[dict[str, Any]] = []
    plus15_retire_candidates: list[dict[str, Any]] = []
    mod_candidates: list[dict[str, Any]] = []

    scanned_items_count = 0
    esh1_lv78_corrected_count = 0
    total_esh1_lv78_corrected_count = 0
    reforge_filtered_low_es = 0
    locked_items_count = 0
    total_locked_items_count = 0

    reforge_min_es = float(profile.get("reforge_min_es", REFORGE_MIN_ES_DEFAULT))
    plus0_delta = float(profile.get("plus0_strictness_delta", 0.0))
    slot_speed_lines: dict[str, dict[str, Any]] = profile.get("slot_speed_lines") or {}
    scarce_grace = b["scarce_yellow_tolerance"]
    mg_cfg = b["mod_gem"]
    min_p15_mod_gs = float(mg_cfg.get("min_p15_gs_for_top_list", 55.0))
    min_p15_mod_spd = int(mg_cfg.get("min_p15_spd_for_top_list", 13))

    for item, meta_item in prepared:
        effective_level, level_corrected = _resolve_effective_level(item)
        if level_corrected:
            total_esh1_lv78_corrected_count += 1

        locked_flag = is_locked(item)
        if locked_flag:
            total_locked_items_count += 1

        enhance = int(item.get("enhance") or 0)
        rank = str(item.get("rank") or "Epic")
        gear = str(item.get("gear") or "")
        set_en = str(item.get("set") or "")
        main_type = str((item.get("main") or {}).get("type") or "")
        equipped = bool(item.get("equippedById")) or (
            str(item.get("ingameEquippedId") or "") not in ("", "undefined", "None", "null")
        )
        set_tier = _classify_set_tier(set_en, gear, profile, b)
        is_unknown_set = set_tier == "unknown"
        is_scarce = set_tier in ("scarce", "unknown")

        if not include_equipped and equipped:
            continue

        scanned_items_count += 1
        if level_corrected:
            esh1_lv78_corrected_count += 1
        if locked_flag:
            locked_items_count += 1

        cur_gs = calc_gs(item, rules=r_wrap)
        cur_es = estimate_ingame_es(item, effective_level, use_reforged=False, rules=r_wrap)
        cur_spd = int(round(_spd_sub(item)))
        ref_gs, ref_es, ref_spd = estimate_reforged_lv90(item, rules=r_wrap)
        mod_advice = recommend_mod_gem(item, rules=r_wrap)

        slot_spd_cut = int(
            slot_speed_lines.get(gear, {}).get(
                "spd_protect_line",
                REFORGE_MIN_SPEED_HARD_PROTECT,
            )
        )
        is_high_spd_15 = (cur_spd >= REFORGE_MIN_SPEED_HARD_PROTECT) or (ref_spd >= slot_spd_cut)
        is_p15_scarce_protected = is_scarce or (
            set_en in b["relaxed_plus0_sets"] and gear == "Boots" and main_type == "Speed"
        )

        # --- Track C: +15 Reforge priority, +15 retirement audit & Top Mod Gem candidates ---
        if enhance >= 15:
            k_p15_cut = round(reforge_min_es - scarce_grace, 1) if is_scarce else reforge_min_es
            flat_right_15 = gear in ("Necklace", "Ring", "Boots") and main_type in FLAT_STATS
            strong_conflict_15 = _is_strong_set_main_conflict(set_en, main_type, b)
            eff_res_split_15, _ = _check_eff_res_split_stoploss(item, effective_level)
            k_hits_15 = _evaluate_k_rules(
                item,
                cur_es=ref_es,
                yellow_es=k_p15_cut,
                stage=15,
                has_hard_conflict=strong_conflict_15,
                bad_right_main=flat_right_15,
                eff_res_split=eff_res_split_15,
                bundle=b,
            )
            k8_hit_15 = next((h for h in k_hits_15 if h[0] == "K8"), None)
            p15_mod_rescued = bool(
                mod_advice["high_mod_potential"] and mod_advice["post_mod_reforged_es"] >= reforge_min_es
            )
            p15_is_stoploss = (
                rank not in ("Epic", "Heroic")
                or (
                    effective_level >= 85
                    and not is_high_spd_15
                    and k8_hit_15 is None
                    and ref_es < reforge_min_es
                    and not is_p15_scarce_protected
                    and not p15_mod_rescued
                )
            )
            brief_mod_15 = _sanitize_stoploss_mod_advice(mod_advice) if p15_is_stoploss else mod_advice
            brief_15 = _item_brief(
                item,
                catalog,
                effective_level=effective_level,
                level_corrected=level_corrected,
                cur_gs=cur_gs,
                reforged_gs=ref_gs,
                cur_es=cur_es,
                reforged_es=ref_es,
                cur_spd=cur_spd,
                set_tier=set_tier,
                mod_advice=brief_mod_15,
                bundle=b,
            )

            # Collect Top +15 Greater Mod Gem candidates (1:1 parity with gear_eval.recommend_mod_candidates)
            if (
                effective_level >= 85
                and rank in ("Epic", "Heroic")
                and (cur_gs >= min_p15_mod_gs or cur_spd >= min_p15_mod_spd)
                and not p15_is_stoploss
                and brief_mod_15["recommended"]
            ):
                mod_entry = dict(brief_15)
                mod_entry.update(
                    {
                        "range_tier": brief_mod_15["range_tier"],
                        "source_stat": brief_mod_15["source_stat"],
                        "source_stat_zh": brief_mod_15["source_stat_zh"],
                        "source_rolls": brief_mod_15["source_rolls"],
                        "target_stat": brief_mod_15["target_stat"],
                        "target_stat_zh": brief_mod_15["target_stat_zh"],
                        "expected_range": brief_mod_15["expected_range"],
                        "expected_value": brief_mod_15["expected_value"],
                        "pre_mod_effective_gs": brief_mod_15["pre_mod_effective_gs"],
                        "post_mod_effective_gs": brief_mod_15["post_mod_effective_gs"],
                        "effective_gs_gain": brief_mod_15["effective_gs_gain"],
                        "net_total_gs_delta": brief_mod_15["net_total_gs_delta"],
                        "post_mod_reforged_es": brief_mod_15["post_mod_reforged_es"],
                        "high_mod_potential": brief_mod_15["high_mod_potential"],
                        "tier": brief_mod_15["tier"],
                        "tier_label": brief_mod_15["tier_label"],
                        "suggestion": brief_mod_15["suggestion"],
                        "fribbels_hint": brief_mod_15["fribbels_hint"],
                    }
                )
                mod_candidates.append(mod_entry)

            if _is_reforgeable_now(item) and rank in ("Epic", "Heroic"):
                gs_gain = round(ref_gs - cur_gs, 1)
                spd_gain = ref_spd - cur_spd

                if ref_es < reforge_min_es and not is_high_spd_15 and not is_unknown_set:
                    reforge_filtered_low_es += 1
                    if (
                        not equipped
                        and not locked_flag
                        and k8_hit_15 is None
                        and not is_p15_scarce_protected
                        and not p15_mod_rescued
                    ):
                        retire_entry = dict(brief_15)
                        retire_entry["mod_advice"] = _sanitize_stoploss_mod_advice(mod_advice)
                        retire_entry.update(
                            {
                                "action": "可淘汰低分+15",
                                "reforged_speed": ref_spd,
                                "reason": (
                                    f"Lv90重铸预期ES={ref_es}<{reforge_min_es} 且速度({cur_spd}->{ref_spd})未达保护线({slot_spd_cut})，"
                                    "无K8/稀缺保底，未穿戴且未锁定，建议逐步清退"
                                ),
                            }
                        )
                        plus15_retire_candidates.append(retire_entry)
                    continue

                arch_name, synergy, main_mult = _best_archetype_synergy(item, b)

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
                if brief_mod_15["high_mod_potential"]:
                    reasons.append(
                        f"💎高变换潜能({brief_mod_15['source_stat_zh']}->{brief_mod_15['target_stat_zh']}，有效GS≈{brief_mod_15['post_mod_effective_gs']})"
                    )

                tier = (
                    "S级优先重铸"
                    if (ref_es >= 95.0 or ref_spd >= 18 or priority_score >= 115)
                    else ("A级值得重铸" if (ref_es >= 88.0 or ref_spd >= 15 or priority_score >= 95) else "B级按需重铸")
                )
                entry = dict(brief_15)
                entry.update(
                    {
                        "tier": tier,
                        "priority_score": round(priority_score, 1),
                        "gs_gain": gs_gain,
                        "es_gain": round(ref_es - cur_es, 1),
                        "reforged_speed": ref_spd,
                        "speed_gain": spd_gain,
                        "material": meta_item.get("material", "Hunt"),
                        "archetype": arch_name,
                        "synergy": synergy,
                        "reason": "；".join(reasons),
                    }
                )
                reforge_candidates.append(entry)
            else:
                # Non-reforgeable +15 (<=Lv84, Gaveleet's, Lv88, Lv90) — protect K8 & cover <=Lv84 boundary
                if (
                    not equipped
                    and not locked_flag
                    and not is_high_spd_15
                    and k8_hit_15 is None
                    and not is_unknown_set
                ):
                    low_old = effective_level <= 84 and cur_gs < 60.0
                    low_hi = (
                        effective_level >= 85
                        and ref_es < reforge_min_es
                        and ref_spd < 12
                        and not is_p15_scarce_protected
                        and not p15_mod_rescued
                    )
                    if low_old or low_hi:
                        retire_entry = dict(brief_15)
                        retire_entry["mod_advice"] = _sanitize_stoploss_mod_advice(mod_advice)
                        retire_entry.update(
                            {
                                "action": "可淘汰低分+15",
                                "reforged_speed": ref_spd,
                                "reason": (
                                    f"Lv{effective_level}+15 估ES={ref_es}(GS={cur_gs}) 且速度{ref_spd}未达保护线，"
                                    "无K8/稀缺保底，未穿戴且未锁定，建议逐步清退"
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
            cur_gs=cur_gs,
            reforged_gs=ref_gs,
            cur_es=cur_es,
            reforged_es=ref_es,
            cur_spd=cur_spd,
            set_tier=set_tier,
            mod_advice=mod_advice,
            bundle=b,
        )

        # Gate 1 (Quality FIRST): Rare / Good / Normal -> immediate stop-loss
        if rank in ("Rare", "Good", "Normal"):
            sl_entry = dict(brief)
            sl_entry["mod_advice"] = _sanitize_stoploss_mod_advice(mod_advice)
            sl_entry.update(
                {
                    "action": "止损分解",
                    "stoploss_type": "低品质拦截",
                    "priority_score": 0.0,
                    "projected_gs_15": cur_gs,
                    "projected_reforged_gs": cur_gs,
                    "projected_es_15": cur_es,
                    "reason": f"低品质拦截：Lv{effective_level} {catalog.rank_zh(rank)}({rank})装备词条上限过低，直接止损",
                }
            )
            stoploss_candidates.append(sl_entry)
            continue

        flat_count = sum(1 for s in (item.get("substats") or []) if str(s.get("type") or "") in FLAT_STATS)
        set_conflict_reason = _check_set_main_conflict(set_en, gear, main_type, catalog, b)

        # Gate 2: <=Lv84 strict gate covering 0 <= enh < 15 (except Track B speed chase)
        if effective_level <= 84:
            spd_eval_low = _evaluate_speed_track(
                item,
                effective_level,
                cur_es=cur_es,
                flat_count=flat_count,
                has_hard_conflict=bool(set_conflict_reason),
                catalog=catalog,
                account_profile=profile,
                bundle=b,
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
                sl_entry["mod_advice"] = _sanitize_stoploss_mod_advice(mod_advice)
                note = "（Origin Lv78修正）" if level_corrected else ""
                sl_entry.update(
                    {
                        "action": "止损分解",
                        "stoploss_type": "低等级拦截",
                        "priority_score": 0.0,
                        "projected_gs_15": cur_gs,
                        "projected_reforged_gs": cur_gs,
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
        steps_left, _ = _remaining_rolls(rank, enhance)
        avg_per_roll = AVG_GS_PER_ROLL_88 if effective_level >= 88 else AVG_GS_PER_ROLL_85
        projected_gs_15 = round(cur_gs + steps_left * avg_per_roll, 1)
        est_reforge_bonus = 11.5 if _is_reforgeable(item) else 0.0
        projected_reforged_gs = round(projected_gs_15 + est_reforge_bonus, 1)
        projected_es_15 = round(
            cur_es
            + steps_left * avg_per_roll
            + (_main_es_contribution(effective_level, 15, b) - _main_es_contribution(effective_level, enhance, b)),
            1,
        )
        projected_reforged_es = round(
            projected_es_15 + (est_reforge_bonus + 2.5 if _is_reforgeable(item) else 0.0),
            1,
        )

        arch_name, synergy, main_mult = _best_archetype_synergy(item, b)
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
            bundle=b,
        )

        spd_eval = _evaluate_speed_track(
            item,
            effective_level,
            cur_es=cur_es,
            flat_count=flat_count,
            has_hard_conflict=bool(set_conflict_reason),
            catalog=catalog,
            account_profile=profile,
            bundle=b,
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

        k_yellow_es = round(yellow_es - scarce_grace, 1) if is_scarce else yellow_es
        k_hits = _evaluate_k_rules(
            item,
            cur_es=cur_es,
            yellow_es=k_yellow_es,
            stage=stage,
            has_hard_conflict=bool(set_conflict_reason),
            bad_right_main=bad_right_main,
            eff_res_split=eff_res_split,
            bundle=b,
        )
        k8_hit = next((h for h in k_hits if h[0] == "K8"), None)
        primary_k = k8_hit or (k_hits[0] if k_hits else None)

        # Heroic +0 non-speed strict gate
        heroic_plus0_fail_reason: str | None = None
        if rank == "Heroic" and stage == 0 and not speed_passed:
            heroic_cut0 = round(b["heroic_green"][0] + plus0_delta, 1)
            if flat_count >= 1:
                heroic_plus0_fail_reason = f"Lv{effective_level}紫装+0非赌速含{flat_count}条固定值(要求0固定值)，止损"
            elif not _non_flat_three_synergized(item, b):
                heroic_plus0_fail_reason = f"Lv{effective_level}紫装+0非赌速3条副词条不同向协同(或与右三主属不兼容)，止损"
            elif cur_es < heroic_cut0:
                heroic_plus0_fail_reason = f"Lv{effective_level}紫装+0非赌速估算ES={cur_es}低于{heroic_cut0}，止损"

        # Single-flat Lv85+ Epic stage-split check (covers Lv85 and Lv88/90)
        single_flat_fail_reason: str | None = None
        single_flat_manual_reason: str | None = None
        if rank == "Epic" and effective_level >= 85 and flat_count == 1 and k8_hit is None:
            lv_tag = "85" if effective_level == 85 else f"Lv{effective_level}"
            if stage == 0:
                sf_base = b["epic88_single_flat_plus0"] if effective_level >= 88 else b["epic85_p0"]["single_flat"]
                sf_cut0 = round(sf_base + plus0_delta, 1)
                if not _non_flat_three_synergized(item, b):
                    single_flat_fail_reason = f"{lv_tag}红装+0含1条固定值且其余3条非同向协同(或与右三主属不兼容)，常规轨止损"
                elif cur_es < sf_cut0:
                    single_flat_fail_reason = f"{lv_tag}红装+0含1条固定值，估算ES={cur_es}低于单固门槛{sf_cut0}，常规轨止损"
            elif stage in (3, 6, 9, 12):
                flat_sub = next(s for s in (item.get("substats") or []) if str(s.get("type") or "") in FLAT_STATS)
                flat_rolls = _sub_rolls(flat_sub, effective_level)
                if flat_rolls >= 2:
                    single_flat_fail_reason = f"单固定值{lv_tag}红+{stage}固定值已吸收跳数(rolls={flat_rolls}≥2)，常规轨止损"
                elif cur_es < green_es and not (cur_es >= k_yellow_es and k_hits):
                    if is_scarce and cur_es >= round(yellow_es - scarce_grace, 1):
                        single_flat_manual_reason = (
                            f"稀缺套({brief['set_zh']})单固定值0跳+{stage}估ES={cur_es}接近绿/黄线，降级人工复核"
                        )
                    else:
                        single_flat_fail_reason = (
                            f"单固定值{lv_tag}红+{stage}估ES={cur_es}未达绿线{green_es}且无跨界保底，常规轨止损"
                        )

        epic_plus0_uncohesive = (
            rank == "Epic"
            and stage == 0
            and flat_count == 0
            and not speed_passed
            and not has_plus0_synergy(item, rules=r_wrap)
        )

        # Track A decision
        normal_score = (projected_reforged_es * (0.55 + 0.45 * synergy) + (3.0 if rank == "Epic" else 0.0)) * main_mult
        stoploss_type: str | None = None
        k_rule_code: str | None = None
        manual_review = False
        mod_note = (
            f"；💎高变换潜能(换「{mod_advice['source_stat_zh']}」->「{mod_advice['target_stat_zh']}」有效GS≈{mod_advice['post_mod_effective_gs']})"
            if mod_advice["high_mod_potential"]
            else ""
        )

        if k8_hit is not None:
            k_rule_code = "K8"
            action = "跨界保底(K8单条极值)"
            reason = f"{k8_hit[1]}（当前+{enhance}估算ES={cur_es} / GS={cur_gs}）"
            normal_score += 18.0
        elif bad_right_main:
            action = "止损分解"
            stoploss_type = "右三件固定主属"
            reason = f"右三件固定主属({catalog.stat_zh(main_type)})" + (
                "，常规轨不推荐（仅走赌速轨）" if speed_passed else "，且无赌速价值，直接止损"
            )
        elif set_conflict_reason:
            action = "止损分解"
            stoploss_type = "套装主属强冲突"
            reason = set_conflict_reason + ("（已转入赌速轨评估）" if speed_passed else "，且无4速赌速价值，直接止损")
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
            reason = single_flat_manual_reason + mod_note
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
            grace_note = "；+0命抗纯辅/速度鞋保留观察" if _is_eff_res_pure_support_plus0(item, b) else ""
            if cur_es >= green_es + 3.0 or synergy >= 0.72:
                action = "优先强化"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}(≥绿线{green_es})，"
                    f"预计+15重铸ES≈{projected_reforged_es}(GS≈{projected_reforged_gs})，"
                    f"契合{arch_name}({int(synergy * 100)}%){grace_note}{mod_note}"
                )
            else:
                action = "继续强化(+3/+6观察)"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}(≥绿线{green_es})，"
                    f"建议追下一跳观察词条方向{grace_note}{mod_note}"
                )
        elif stage >= 3 and cur_es >= yellow_es:
            if primary_k is not None:
                k_rule_code = primary_k[0]
                action = f"跨界保底({primary_k[0]})"
                reason = (
                    f"{primary_k[1]}；当前+{enhance}估算ES={cur_es}(黄灯{yellow_es}..{round(green_es - 0.1, 1)}){mod_note}"
                )
                normal_score += 8.0
            else:
                action = "观望/按需强化(黄灯)"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}(处于黄灯区{yellow_es}~{round(green_es - 0.1, 1)})，"
                    f"按库存按需强化，下一跳未达绿线即止损{mod_note}"
                )
        else:
            if is_scarce and cur_es >= round(yellow_es - scarce_grace, 1):
                if primary_k is not None:
                    k_rule_code = primary_k[0]
                    action = f"跨界保底({primary_k[0]}·稀缺宽容)"
                    reason = (
                        f"{primary_k[1]}；{tier_profile} +{enhance}估算ES={cur_es}距黄线{yellow_es}差≤{scarce_grace}分，"
                        f"稀缺套({brief['set_zh']})宽容命中跨界保底{mod_note}"
                    )
                    normal_score += 8.0
                else:
                    manual_review = True
                    action = "人工复核(未知新套装保护)" if is_unknown_set else "人工复核(稀缺套保护)"
                    reason = (
                        f"{tier_profile} +{enhance}估算ES={cur_es}距黄线{yellow_es}差≤{scarce_grace}分，"
                        f"因属稀缺套({brief['set_zh']})降级人工复核防误杀{mod_note}"
                    )
            else:
                action = "止损分解"
                stoploss_type = "低于ES止损线"
                reason = (
                    f"{tier_profile} +{enhance}估算ES={cur_es}低于止损线{yellow_es}"
                    f"(绿线{green_es}，当前GS={cur_gs})"
                )

        if is_unknown_set and action == "止损分解" and not speed_passed:
            manual_review = True
            stoploss_type = None
            action = "人工复核(未知新套装保护)"
            reason = f"未知新套装({set_en})默认按稀缺套保护，绝不误杀；建议同步上游数据（原判：{reason}）"

        normal_entry = dict(brief)
        if action == "止损分解" and not speed_passed:
            normal_entry["mod_advice"] = _sanitize_stoploss_mod_advice(mod_advice)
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
    mod_candidates.sort(
        key=lambda x: (
            1 if x["high_mod_potential"] else 0,
            -x["source_rolls"],
            x["effective_gs_gain"],
            x["net_total_gs_delta"],
            x["post_mod_effective_gs"],
        ),
        reverse=True,
    )

    hd_info = herodata_status if herodata_status is not None else _inspect_catalog_herodata_stale(catalog, b)
    hd_warnings = list(hd_info.get("warnings") or [])
    unknown_sets = list(profile.get("unknown_sets") or [])
    if unknown_sets:
        hd_warnings.append(
            f"检测到未知新套装({', '.join(unknown_sets)})，已默认按稀缺套保护防误杀，建议运行 python scripts/sync_upstream.py sync 同步上游数据。"
        )

    public_profile = {k: v for k, v in profile.items() if not k.startswith("_")}

    return {
        "summary": {
            "rules_source": b["source"],
            "rule_version": b["rule_version"],
            "game_baseline": b["game_baseline"],
            "last_verified": b["last_verified"],
            "score_unit": "ES(游戏内估算，重铸榜同时提供GS与Lv90重铸ES)",
            "total_items_scanned": scanned_items_count,
            "total_items_in_inventory": len(prepared),
            "esh1_lv78_corrected_count": esh1_lv78_corrected_count,
            "total_esh1_lv78_corrected_count": total_esh1_lv78_corrected_count,
            "locked_items_count": locked_items_count,
            "total_locked_items_count": total_locked_items_count,
            "enhance_normal_candidates": len(normal_candidates),
            "enhance_manual_review_candidates": len(manual_review_candidates),
            "enhance_stoploss_candidates": len(stoploss_candidates),
            "enhance_speed_candidates": len(speed_candidates),
            "reforgeable_lv85_plus15": len(reforge_candidates),
            "reforge_filtered_low_gs": reforge_filtered_low_es,
            "reforge_filtered_low_es": reforge_filtered_low_es,
            "plus15_retire_candidates": len(plus15_retire_candidates),
            "mod_candidates_count": len(mod_candidates),
            "high_mod_potential_count": sum(1 for x in mod_candidates if x["high_mod_potential"]),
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
        "mod_candidates_top": mod_candidates[:top_n],
    }

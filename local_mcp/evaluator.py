"""Gear enhancement stop-loss (normal GS + speed chase) & Lv85+15 reforge priority evaluator."""

from __future__ import annotations

from typing import Any

from local_mcp.augmenter import (
    augment_item,
    is_reforgeable,
    is_reforgeable_now,
)
from local_mcp.i18n import GameCatalog

# Average GS gained per roll on Lv85/88 gear (~6.0 GS on Lv85, ~6.7 GS on Lv88)
AVG_GS_PER_ROLL_85 = 6.0
AVG_GS_PER_ROLL_88 = 6.8

# High-value sets for speed chasing and reforging
SPEED_CHASE_BONUS_SETS = {
    "SpeedSet": 12.0,
    "CriticalSet": 5.0,
    "HitSet": 6.0,
    "ImmunitySet": 6.0,
    "PenetrationSet": 6.0,
    "TorrentSet": 5.0,
    "HealthSet": 4.0,
    "ResistSet": 4.0,
}

# Useful right-side main stats (flat mains on Necklace/Ring/Boots are generally bad except Speed boots)
GOOD_RIGHT_MAINS: dict[str, set[str]] = {
    "Necklace": {"CriticalHitDamagePercent", "CriticalHitChancePercent", "HealthPercent", "DefensePercent", "AttackPercent"},
    "Ring": {"AttackPercent", "HealthPercent", "DefensePercent", "EffectivenessPercent", "EffectResistancePercent"},
    "Boots": {"Speed", "AttackPercent", "HealthPercent", "DefensePercent"},
}

ARCHETYPES: list[dict[str, Any]] = [
    {
        "name": "输出(DPS)",
        "Necklace": {"CriticalHitChancePercent", "CriticalHitDamagePercent", "AttackPercent"},
        "Ring": {"AttackPercent"},
        "Boots": {"Speed", "AttackPercent"},
        "weights": {"AttackPercent": 1.0, "CriticalHitChancePercent": 1.6, "CriticalHitDamagePercent": 1.14, "Speed": 2.0, "Attack": 0.088},
    },
    {
        "name": "战士(Bruiser)",
        "Necklace": {"CriticalHitChancePercent", "CriticalHitDamagePercent", "HealthPercent", "DefensePercent"},
        "Ring": {"HealthPercent", "DefensePercent", "AttackPercent"},
        "Boots": {"Speed", "HealthPercent", "DefensePercent"},
        "weights": {"HealthPercent": 1.0, "DefensePercent": 0.9, "CriticalHitChancePercent": 1.6, "CriticalHitDamagePercent": 1.14, "Speed": 1.8, "AttackPercent": 0.7},
    },
    {
        "name": "坦克/辅助(Tank/Support)",
        "Necklace": {"HealthPercent", "DefensePercent"},
        "Ring": {"HealthPercent", "DefensePercent", "EffectResistancePercent"},
        "Boots": {"Speed", "HealthPercent", "DefensePercent"},
        "weights": {"HealthPercent": 1.0, "DefensePercent": 1.0, "EffectResistancePercent": 1.0, "Speed": 2.0, "Health": 0.018, "Defense": 0.16},
    },
    {
        "name": "高速控制(Debuff)",
        "Necklace": {"HealthPercent", "DefensePercent", "CriticalHitChancePercent", "AttackPercent"},
        "Ring": {"EffectivenessPercent", "HealthPercent", "AttackPercent"},
        "Boots": {"Speed"},
        "weights": {"Speed": 2.2, "EffectivenessPercent": 1.1, "HealthPercent": 0.8, "DefensePercent": 0.7},
    },
]


def _remaining_rolls(rank: str, enhance: int) -> tuple[int, int]:
    """Return (total_remaining_upgrades, existing_substat_rolls_remaining).

    Heroic gear at +0..+9 spends its +12 roll unlocking the 4th substat (still adds GS!).
    """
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


def _best_archetype_synergy(item: dict[str, Any]) -> tuple[str, float, float]:
    """Return (best_archetype_name, synergy_ratio 0..1, main_penalty_multiplier)."""
    gear = str(item.get("gear") or "")
    main_type = str((item.get("main") or {}).get("type") or "")
    aug = item.get("augmentedStats") or {}
    total_wss = max(float(item.get("wss") or 0), 1.0)

    best_name = "通用"
    best_score = -1.0
    best_ratio = 0.5
    best_main_ok = 1.0

    for arch in ARCHETYPES:
        useful = sum(float(aug.get(st, 0) or 0) * w for st, w in arch["weights"].items())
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


def _format_substats_zh(item: dict[str, Any], catalog: GameCatalog) -> list[str]:
    out: list[str] = []
    for sub in item.get("substats") or []:
        st = str(sub.get("type") or "")
        val = sub.get("value", 0)
        suffix = "%" if "Percent" in st else ""
        out.append(f"{catalog.stat_zh(st)}+{val}{suffix}")
    return out


def _item_brief(item: dict[str, Any], catalog: GameCatalog) -> dict[str, Any]:
    gear = str(item.get("gear") or "")
    set_en = str(item.get("set") or "")
    rank = str(item.get("rank") or "")
    main = item.get("main") or {}
    main_type = str(main.get("type") or "")
    equipped_by = item.get("equippedByName")
    return {
        "id": item.get("id"),
        "gear": gear,
        "gear_zh": catalog.gear_zh(gear),
        "set": set_en,
        "set_zh": catalog.set_zh(set_en),
        "rank": rank,
        "rank_zh": catalog.rank_zh(rank),
        "level": int(item.get("level") or 0),
        "enhance": int(item.get("enhance") or 0),
        "main_stat": f"{catalog.stat_zh(main_type)} {main.get('value', 0)}",
        "substats_zh": _format_substats_zh(item, catalog),
        "gs": int(item.get("wss") or 0),
        "reforged_gs": int(item.get("reforgedWss") or 0),
        "speed": int((item.get("augmentedStats") or {}).get("Speed") or 0),
        "equipped_by": equipped_by,
        "equipped_by_zh": catalog.hero_zh(equipped_by) if equipped_by else None,
        "locked": bool(item.get("locked", False)),
    }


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
    """Run dual-track (+0~+12 normal GS + speed chase) & Lv85+15 reforge priority evaluation."""
    items = [augment_item(dict(it)) for it in raw_items]

    normal_candidates: list[dict[str, Any]] = []
    stoploss_candidates: list[dict[str, Any]] = []
    speed_candidates: list[dict[str, Any]] = []
    reforge_candidates: list[dict[str, Any]] = []

    for item in items:
        level = int(item.get("level") or 0)
        enhance = int(item.get("enhance") or 0)
        rank = str(item.get("rank") or "Epic")
        gear = str(item.get("gear") or "")
        set_en = str(item.get("set") or "")
        main_type = str((item.get("main") or {}).get("type") or "")
        equipped = bool(item.get("equippedById"))

        if not include_equipped and equipped:
            continue

        # --- Track C: Lv85+15 Reforge priority ---
        if is_reforgeable_now(item):
            cur_gs = int(item.get("wss") or 0)
            ref_gs = int(item.get("reforgedWss") or 0)
            gs_gain = ref_gs - cur_gs
            cur_spd = int((item.get("augmentedStats") or {}).get("Speed") or 0)
            ref_spd = int((item.get("reforgedStats") or {}).get("Speed") or 0)
            spd_gain = ref_spd - cur_spd
            arch_name, synergy, main_mult = _best_archetype_synergy(item)

            # Main stat upgrade bonus (Speed boots +5 spd is massive!)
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

            reasons: list[str] = [f"重铸后GS {cur_gs}->{ref_gs}(+{gs_gain})"]
            if spd_gain > 0:
                reasons.append(f"速度 {cur_spd}->{ref_spd}(+{spd_gain})")
            if gear == "Boots" and main_type == "Speed":
                reasons.append("速度主属鞋40->45")
            if equipped:
                reasons.append(f"已装备于{catalog.hero_zh(item.get('equippedByName'))}")

            tier = "S级优先重铸" if (ref_gs >= 70 or (ref_spd >= 18) or priority_score >= 115) else (
                "A级值得重铸" if (ref_gs >= 64 or ref_spd >= 15 or priority_score >= 95) else "B级按需重铸"
            )
            entry = _item_brief(item, catalog)
            entry.update(
                {
                    "tier": tier,
                    "priority_score": round(priority_score, 1),
                    "gs_gain": gs_gain,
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
        if level < min_level or enhance < min_enhance or enhance > max_enhance:
            continue
        if rank not in ("Epic", "Heroic"):
            continue

        cur_gs = int(item.get("wss") or 0)
        steps_left, existing_steps_left = _remaining_rolls(rank, enhance)
        avg_per_roll = AVG_GS_PER_ROLL_88 if level == 88 else AVG_GS_PER_ROLL_85
        projected_gs_15 = round(cur_gs + steps_left * avg_per_roll, 1)
        est_reforge_bonus = 11.5 if is_reforgeable(item) else 0.0
        projected_reforged_gs = round(projected_gs_15 + est_reforge_bonus, 1)

        arch_name, synergy, main_mult = _best_archetype_synergy(item)
        bad_right_main = gear in GOOD_RIGHT_MAINS and main_type not in GOOD_RIGHT_MAINS[gear]

        # Track A: Normal high-GS & stop-loss
        normal_score = (projected_reforged_gs * (0.55 + 0.45 * synergy) + (3.0 if rank == "Epic" else 0.0)) * main_mult
        if bad_right_main:
            action = "止损分解"
            reason = f"右三件固定主属({catalog.stat_zh(main_type)})，除极品赌速外不建议常规强化"
        elif projected_reforged_gs >= target_gs_reforged + 4 and synergy >= 0.75:
            action = "优先强化"
            reason = f"预计+15重铸后GS≈{projected_reforged_gs}，词条契合{arch_name}({int(synergy * 100)}%)"
        elif projected_reforged_gs >= target_gs_reforged and synergy >= 0.65:
            action = "继续强化(+3/+6观察)"
            reason = f"预计+15重铸后GS≈{projected_reforged_gs}，建议追下一跳看歪斜情况"
        elif enhance >= 6 and projected_reforged_gs < target_gs_reforged - 4:
            action = "止损分解"
            reason = f"当前+{enhance}仅{cur_gs}分，预计满强重铸GS≈{projected_reforged_gs}低于阈值{target_gs_reforged}"
        else:
            action = "观望/按需强化"
            reason = f"当前+{enhance}({cur_gs}分)，预计满强重铸GS≈{projected_reforged_gs}，契合度{int(synergy * 100)}%"

        normal_entry = _item_brief(item, catalog)
        normal_entry.update(
            {
                "action": action,
                "priority_score": round(normal_score, 1),
                "remaining_rolls": steps_left,
                "projected_gs_15": projected_gs_15,
                "projected_reforged_gs": projected_reforged_gs,
                "archetype": arch_name,
                "synergy": synergy,
                "reason": reason,
            }
        )
        if action == "止损分解" and enhance >= 3:
            stoploss_candidates.append(normal_entry)
        elif not bad_right_main:
            normal_candidates.append(normal_entry)

        # Track B: Speed-gambling track (non-Speed-main boots excluded)
        cur_spd = int((item.get("augmentedStats") or {}).get("Speed") or 0)
        if cur_spd > 0 and not (gear == "Boots" and main_type == "Speed"):
            # Max speed if all remaining existing-substat rolls hit +4 (Lv85) or +5 (Lv88)
            max_spd_roll = 5 if level == 88 else 4
            avg_spd_hit = 3.5 if level == 88 else 3.0
            # Note: Epic can hit speed on all steps_left; Heroic can hit on existing_steps_left
            spd_chances = steps_left if rank == "Epic" else existing_steps_left
            max_possible_spd = cur_spd + spd_chances * max_spd_roll
            reforge_spd_est = 4 if (is_reforgeable(item) and max_possible_spd >= 16) else (3 if is_reforgeable(item) else 0)
            max_reforged_spd = max_possible_spd + reforge_spd_est

            # Speed chase viability thresholds by enhance stage
            is_epic = rank == "Epic"
            if (
                (enhance == 0 and cur_spd >= 4 and is_epic)
                or (enhance == 0 and cur_spd >= 4 and set_en == "SpeedSet")
                or (enhance in (3, 4, 5) and cur_spd >= 8)
                or (enhance in (6, 7, 8) and cur_spd >= 11)
                or (enhance in (9, 10, 11) and cur_spd >= 14)
                or (enhance == 12 and cur_spd >= 16)
            ):
                spd_tier = "S级赌速胚子"
                spd_action = "强赌速度"
            elif (
                (enhance == 0 and cur_spd >= 3 and (is_epic or set_en == "SpeedSet"))
                or (enhance in (3, 4, 5) and cur_spd >= 6)
                or (enhance in (6, 7, 8) and cur_spd >= 9)
                or (enhance in (9, 10, 11) and cur_spd >= 12)
                or (enhance == 12 and cur_spd >= 14)
            ):
                spd_tier = "A级值得赌速"
                spd_action = "试强化+3/+6"
            else:
                spd_tier = "B级/止损"
                spd_action = "赌速止损"

            spd_score = (
                cur_spd * 4.2
                + spd_chances * avg_spd_hit * 1.8
                + SPEED_CHASE_BONUS_SETS.get(set_en, 0.0)
                + (8.0 if is_epic else 0.0)
                + (3.0 if is_reforgeable(item) else 0.0)
            )
            if spd_action != "赌速止损" or cur_spd >= 10:
                spd_entry = _item_brief(item, catalog)
                spd_entry.update(
                    {
                        "tier": spd_tier,
                        "action": spd_action,
                        "speed_score": round(spd_score, 1),
                        "speed_roll_chances": spd_chances,
                        "max_possible_spd_15": max_possible_spd,
                        "max_possible_reforged_spd": max_reforged_spd,
                        "reason": (
                            f"+{enhance}当前{cur_spd}速，剩{spd_chances}次跳速机会，"
                            f"理论极限{max_possible_spd}速(重铸可达{max_reforged_spd}速)"
                        ),
                    }
                )
                speed_candidates.append(spd_entry)

    normal_candidates.sort(key=lambda x: (x["priority_score"], x["projected_reforged_gs"]), reverse=True)
    stoploss_candidates.sort(key=lambda x: (x["projected_reforged_gs"], -x["enhance"]))
    speed_candidates.sort(key=lambda x: (x["speed_score"], x["speed"], x["max_possible_reforged_spd"]), reverse=True)
    reforge_candidates.sort(key=lambda x: (x["priority_score"], x["reforged_gs"], x["gs_gain"]), reverse=True)

    return {
        "summary": {
            "total_items_scanned": len(items),
            "enhance_normal_candidates": len(normal_candidates),
            "enhance_stoploss_candidates": len(stoploss_candidates),
            "enhance_speed_candidates": len(speed_candidates),
            "reforgeable_lv85_plus15": len(reforge_candidates),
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

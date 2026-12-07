"""Zero-dependency CLI (`fribbelsctl.py`) exposing all Fribbels local MCP tools."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from local_mcp.backend import BackendError
from local_mcp.config import RuntimeConfig
from local_mcp.service import FribbelsService


def _parse_json_obj(raw: str | None, *, flag_name: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for {flag_name}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must be a JSON object.")
    return parsed


def _parse_csv(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fribbelsctl",
        description="Zero-dependency local CLI for Fribbels Epic 7 Optimizer (native backend.jar control).",
    )
    parser.add_argument("--url", help="Override Fribbels backend URL (default http://127.0.0.1:8130)")
    parser.add_argument("--saves-dir", help="Override Fribbels saves directory")

    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect backend.jar, Java, saves, and loaded counts")
    p_status.add_argument("--auto-start", action="store_true", help="Start headless backend.jar if not running")

    p_backup = sub.add_parser("backup", help="Create immutable timestamped backup of a save JSON")
    p_backup.add_argument("--save", dest="save_path", help="Source save path (default autosave.json)")
    p_backup.add_argument("--backup-dir", help="Target backup directory")
    p_backup.add_argument("--label", help="Optional label appended to backup name")

    p_load = sub.add_parser("load", help="Load a Fribbels save and/or merge a live-export JSON")
    p_load.add_argument("--save", dest="save_path", help="Base save or live-export JSON path")
    p_load.add_argument("--merge", dest="merge_path", help="Incoming live-export JSON path to merge")
    p_load.add_argument("--merge-mode", choices=["heroes", "items"], default="heroes")
    p_load.add_argument("--hero-filter", choices=["optimizer", "sixstar", "fivestar"], default="fivestar")
    p_load.add_argument("--enhance-limit", type=int, default=0)
    p_load.add_argument("--output", dest="output_path", help="Optional independent export .json path")
    p_load.add_argument("--allow-overwrite-autosave", action="store_true")

    p_heroes = sub.add_parser("heroes", help="Query loaded heroes (CN/EN)")
    p_heroes.add_argument("--query", "-q", help="Hero name (CN/EN) or UUID")
    p_heroes.add_argument("--stars", type=int)
    p_heroes.add_argument("--attribute")
    p_heroes.add_argument("--role")
    p_heroes.add_argument("--equipped-only", action="store_true")
    p_heroes.add_argument("--min-spd", type=int)
    p_heroes.add_argument("--min-atk", type=int)
    p_heroes.add_argument("--min-hp", type=int)
    p_heroes.add_argument("--min-def", type=int)
    p_heroes.add_argument("--min-cr", type=int)
    p_heroes.add_argument("--min-cd", type=int)
    p_heroes.add_argument("--min-eff", type=int)
    p_heroes.add_argument("--min-res", type=int)
    p_heroes.add_argument("--min-gs", type=int)
    p_heroes.add_argument("--reforge", action="store_true", help="Display reforged hero stats")
    p_heroes.add_argument("--sort-by", default="score")
    p_heroes.add_argument("--limit", type=int, default=30)
    p_heroes.add_argument("--save", dest="save_path", help="Optional save path to load first")

    p_items = sub.add_parser("items", help="Query loaded equipment (CN/EN)")
    p_items.add_argument("--set", dest="set_name", help="Set name (CN/EN)")
    p_items.add_argument("--gear", help="Slot (CN/EN)")
    p_items.add_argument("--rank", help="Rarity (CN/EN)")
    p_items.add_argument("--main", dest="main_stat", help="Main stat (CN/EN)")
    p_items.add_argument("--substat", help="Required substat (CN/EN)")
    p_items.add_argument("--min-level", type=int)
    p_items.add_argument("--max-level", type=int)
    p_items.add_argument("--min-enhance", type=int)
    p_items.add_argument("--max-enhance", type=int)
    p_items.add_argument("--min-spd", type=int)
    p_items.add_argument("--max-spd", type=int)
    p_items.add_argument("--min-gs", type=int)
    p_items.add_argument("--max-gs", type=int)
    p_items.add_argument("--reforged-gs", action="store_true")
    p_items.add_argument("--equipped", choices=["all", "true", "false"], default="all")
    p_items.add_argument("--equipped-by", help="Hero name (CN/EN)")
    p_items.add_argument("--locked", choices=["true", "false"])
    p_items.add_argument("--reforgeable-only", action="store_true")
    p_items.add_argument("--sort-by", default="gs")
    p_items.add_argument("--limit", type=int, default=30)
    p_items.add_argument("--save", dest="save_path", help="Optional save path to load first")

    p_opt = sub.add_parser("optimize", help="Run exact native backend.jar optimization for a hero")
    p_opt.add_argument("hero", help="Target hero name (CN/EN) or UUID")
    p_opt.add_argument("--sets", help="Comma-separated sets (e.g. 速度套,穿透套) or JSON array")
    p_opt.add_argument("--exclude-sets", help="Comma-separated sets to exclude")
    p_opt.add_argument("--necklace-mains", help="Comma-separated necklace main stats (CN/EN)")
    p_opt.add_argument("--ring-mains", help="Comma-separated ring main stats (CN/EN)")
    p_opt.add_argument("--boots-mains", help="Comma-separated boots main stats (CN/EN)")
    p_opt.add_argument("--limits", help="JSON object of stat limits e.g. '{\"spd_min\":250,\"cr_min\":100}'")
    p_opt.add_argument("--no-reforge", action="store_true", help="Disable 85->90 reforge simulation")
    p_opt.add_argument("--use-mods", action="store_true", help="Enable substat modification simulation")
    p_opt.add_argument("--mod-options", help="JSON object for mod_options")
    p_opt.add_argument("--allow-equipped", action="store_true")
    p_opt.add_argument("--allow-locked", action="store_true")
    p_opt.add_argument("--keep-current", action="store_true")
    p_opt.add_argument("--only-maxed", action="store_true")
    p_opt.add_argument("--hero-priority", action="store_true")
    p_opt.add_argument("--exclude-heroes", help="Comma-separated protected hero names (CN/EN)")
    p_opt.add_argument("--exclude-items", help="Comma-separated item IDs to exclude")
    p_opt.add_argument("--min-enhance", type=int, default=15)
    p_opt.add_argument("--min-item-gs", type=int)
    p_opt.add_argument("--priority", help="JSON object of stat_priority weights")
    p_opt.add_argument("--top-percent", type=float, default=100.0)
    p_opt.add_argument("--sort-by", default="score")
    p_opt.add_argument("--sort-order", choices=["desc", "asc"], default="desc")
    p_opt.add_argument("--top-n", type=int, default=10)
    p_opt.add_argument("--save", dest="save_path", help="Optional save path to load first")

    p_apply = sub.add_parser("apply-build", help="Apply/rollback/save/list builds or export save")
    p_apply.add_argument("--action", choices=["apply", "rollback", "save_build", "list_builds", "export"], default="apply")
    p_apply.add_argument("--hero", help="Target hero name (CN/EN) or UUID")
    p_apply.add_argument("--items", dest="item_ids", help="Comma-separated 6 item IDs")
    p_apply.add_argument("--build-name")
    p_apply.add_argument("--allow-steal", action="store_true")
    p_apply.add_argument("--protected-heroes", help="Comma-separated protected hero names")
    p_apply.add_argument("--no-save-prev", action="store_true")
    p_apply.add_argument("--rollback-id")
    p_apply.add_argument("--output", dest="output_path", help="Export .json path")
    p_apply.add_argument("--allow-overwrite-autosave", action="store_true")

    p_eval = sub.add_parser("eval-enhance", help="Evaluate +0~+12 enhance stop-loss & Lv85+15 reforge priority")
    p_eval.add_argument("--min-level", type=int, default=85)
    p_eval.add_argument("--min-enhance", type=int, default=0)
    p_eval.add_argument("--max-enhance", type=int, default=12)
    p_eval.add_argument("--top-n", type=int, default=15)
    p_eval.add_argument("--unequipped-only", action="store_true")
    p_eval.add_argument("--target-gs", type=int, default=66)
    p_eval.add_argument("--save", dest="save_path", help="Evaluate a save JSON directly offline")

    p_up = sub.add_parser("upstream", help="Check upstream Fribbels repo for updates & conflict risk")
    p_up.add_argument("--no-fetch", action="store_true", help="Inspect local refs without git fetch")

    return parser


def main(argv: list[str] | None = None, service: FribbelsService | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(argv)
    if service is None:
        cfg = RuntimeConfig.from_env(backend_url=args.url, saves_dir=args.saves_dir)
        svc = FribbelsService(cfg)
    else:
        svc = service

    try:
        if args.command == "status":
            result = svc.status(auto_start=args.auto_start)
        elif args.command == "backup":
            result = svc.backup_save(save_path=args.save_path, backup_dir=args.backup_dir, label=args.label)
        elif args.command == "load":
            result = svc.load_and_merge(
                save_path=args.save_path,
                merge_path=args.merge_path,
                merge_mode=args.merge_mode,
                hero_filter=args.hero_filter,
                enhance_limit=args.enhance_limit,
                output_path=args.output_path,
                allow_overwrite_autosave=args.allow_overwrite_autosave,
            )
        elif args.command == "heroes":
            result = svc.query_heroes(
                query=args.query,
                stars=args.stars,
                attribute=args.attribute,
                role=args.role,
                equipped_only=args.equipped_only,
                min_spd=args.min_spd,
                min_atk=args.min_atk,
                min_hp=args.min_hp,
                min_def=args.min_def,
                min_cr=args.min_cr,
                min_cd=args.min_cd,
                min_eff=args.min_eff,
                min_res=args.min_res,
                min_gs=args.min_gs,
                use_reforge_stats=args.reforge,
                sort_by=args.sort_by,
                limit=args.limit,
                save_path=args.save_path,
            )
        elif args.command == "items":
            locked_val = None if args.locked is None else (args.locked == "true")
            result = svc.query_items(
                set_name=args.set_name,
                gear=args.gear,
                rank=args.rank,
                main_stat=args.main_stat,
                substat=args.substat,
                min_level=args.min_level,
                max_level=args.max_level,
                min_enhance=args.min_enhance,
                max_enhance=args.max_enhance,
                min_spd=args.min_spd,
                max_spd=args.max_spd,
                min_gs=args.min_gs,
                max_gs=args.max_gs,
                use_reforged_gs=args.reforged_gs,
                equipped=args.equipped,
                equipped_by=args.equipped_by,
                locked=locked_val,
                reforgeable_only=args.reforgeable_only,
                sort_by=args.sort_by,
                limit=args.limit,
                save_path=args.save_path,
            )
        elif args.command == "optimize":
            parsed_sets: Any = None
            if args.sets:
                raw_sets = args.sets.strip()
                parsed_sets = json.loads(raw_sets) if raw_sets.startswith("[") else _parse_csv(raw_sets)
            result = svc.optimize(
                hero=args.hero,
                sets=parsed_sets,
                exclude_sets=_parse_csv(args.exclude_sets),
                necklace_mains=_parse_csv(args.necklace_mains),
                ring_mains=_parse_csv(args.ring_mains),
                boots_mains=_parse_csv(args.boots_mains),
                stat_limits=_parse_json_obj(args.limits, flag_name="--limits"),
                predict_reforges=not args.no_reforge,
                use_substat_mods=args.use_mods,
                mod_options=_parse_json_obj(args.mod_options, flag_name="--mod-options"),
                allow_equipped_items=args.allow_equipped,
                allow_locked_items=args.allow_locked,
                keep_current_items=args.keep_current,
                only_maxed_gear=args.only_maxed,
                ordered_hero_priority=args.hero_priority,
                exclude_heroes=_parse_csv(args.exclude_heroes),
                exclude_item_ids=_parse_csv(args.exclude_items),
                min_enhance=args.min_enhance,
                min_item_gs=args.min_item_gs,
                stat_priority=_parse_json_obj(args.priority, flag_name="--priority"),
                top_percent=args.top_percent,
                sort_by=args.sort_by,
                sort_order=args.sort_order,
                top_n=args.top_n,
                save_path=args.save_path,
            )
        elif args.command == "apply-build":
            result = svc.apply_build(
                action=args.action,
                hero=args.hero,
                item_ids=_parse_csv(args.item_ids),
                build_name=args.build_name,
                allow_steal=args.allow_steal,
                protected_heroes=_parse_csv(args.protected_heroes),
                save_previous_build=not args.no_save_prev,
                rollback_id=args.rollback_id,
                output_path=args.output_path,
                allow_overwrite_autosave=args.allow_overwrite_autosave,
            )
        elif args.command == "eval-enhance":
            result = svc.eval_enhance(
                min_level=args.min_level,
                min_enhance=args.min_enhance,
                max_enhance=args.max_enhance,
                top_n=args.top_n,
                include_equipped=not args.unequipped_only,
                target_gs_reforged=args.target_gs,
                save_path=args.save_path,
            )
        elif args.command == "upstream":
            result = svc.upstream(fetch=not args.no_fetch)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except (BackendError, FileNotFoundError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

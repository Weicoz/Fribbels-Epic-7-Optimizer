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
    return [part.strip() for part in raw.split(",") if part.strip()] if raw else None


def _add(p: argparse.ArgumentParser, specs: list[tuple[Any, dict[str, Any]]]) -> None:
    for flags, kw in specs:
        p.add_argument(*(flags if isinstance(flags, tuple) else (flags,)), **kw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fribbelsctl",
        description="Zero-dependency local CLI for Fribbels Epic 7 Optimizer (native backend.jar control).",
    )
    parser.add_argument("--url", help="Override Fribbels backend URL (default http://127.0.0.1:8130)")
    parser.add_argument("--saves-dir", help="Override Fribbels saves directory")
    sub = parser.add_subparsers(dest="command", required=True)
    str_opt: dict[str, Any] = {}
    int_opt: dict[str, Any] = {"type": int}
    flag_opt: dict[str, Any] = {"action": "store_true"}

    _add(
        sub.add_parser("status", help="Inspect backend.jar, Java, saves, and loaded counts"),
        [("--auto-start", flag_opt)],
    )
    _add(
        sub.add_parser("backup", help="Create immutable timestamped backup of a save JSON"),
        [
            ("--save", {"dest": "save_path"}),
            ("--backup-dir", str_opt),
            ("--label", str_opt),
        ],
    )
    _add(
        sub.add_parser("load", help="Load a Fribbels save and/or merge a live-export JSON"),
        [
            ("--save", {"dest": "save_path"}),
            ("--merge", {"dest": "merge_path"}),
            ("--merge-mode", {"choices": ["heroes", "items"], "default": "heroes"}),
            ("--hero-filter", {"choices": ["optimizer", "sixstar", "fivestar"], "default": "fivestar"}),
            ("--enhance-limit", {"type": int, "default": 0}),
            ("--output", {"dest": "output_path"}),
            ("--allow-overwrite-autosave", flag_opt),
        ],
    )
    _add(
        sub.add_parser("heroes", help="Query loaded heroes (CN/EN)"),
        [
            (("--query", "-q"), str_opt),
            ("--stars", int_opt),
            ("--attribute", str_opt),
            ("--role", str_opt),
            ("--equipped-only", flag_opt),
            *((f"--min-{k}", int_opt) for k in ("spd", "atk", "hp", "def", "cr", "cd", "eff", "res", "gs")),
            ("--reforge", flag_opt),
            ("--sort-by", {"default": "score"}),
            ("--limit", {"type": int, "default": 30}),
            ("--save", {"dest": "save_path"}),
        ],
    )
    _add(
        sub.add_parser("items", help="Query loaded equipment (CN/EN)"),
        [
            ("--set", {"dest": "set_name"}),
            ("--gear", str_opt),
            ("--rank", str_opt),
            ("--main", {"dest": "main_stat"}),
            ("--substat", str_opt),
            *((f"--{b}-{k}", int_opt) for k in ("level", "enhance", "spd", "gs") for b in ("min", "max")),
            ("--reforged-gs", flag_opt),
            ("--equipped", {"choices": ["all", "true", "false"], "default": "all"}),
            ("--equipped-by", str_opt),
            ("--locked", {"choices": ["true", "false"]}),
            ("--reforgeable-only", flag_opt),
            ("--sort-by", {"default": "gs"}),
            ("--limit", {"type": int, "default": 30}),
            ("--save", {"dest": "save_path"}),
        ],
    )
    _add(
        sub.add_parser("optimize", help="Run exact native backend.jar optimization for a hero"),
        [
            ("hero", str_opt),
            ("--sets", str_opt),
            ("--exclude-sets", str_opt),
            ("--necklace-mains", str_opt),
            ("--ring-mains", str_opt),
            ("--boots-mains", str_opt),
            ("--limits", str_opt),
            ("--no-reforge", flag_opt),
            ("--use-mods", flag_opt),
            ("--mod-options", str_opt),
            *(
                (f"--{f}", flag_opt)
                for f in ("allow-equipped", "allow-locked", "keep-current", "only-maxed", "hero-priority")
            ),
            ("--exclude-heroes", str_opt),
            ("--exclude-items", str_opt),
            ("--min-enhance", {"type": int, "default": 15}),
            ("--min-item-gs", int_opt),
            ("--priority", str_opt),
            ("--top-percent", {"type": float, "default": 100.0}),
            ("--max-permutations", {"type": int, "default": 500_000_000}),
            ("--sort-by", {"default": "score"}),
            ("--sort-order", {"choices": ["desc", "asc"], "default": "desc"}),
            ("--top-n", {"type": int, "default": 10}),
            ("--save", {"dest": "save_path"}),
        ],
    )
    _add(
        sub.add_parser("apply-build", help="Apply/rollback/save/list builds or export save"),
        [
            ("--action", {"choices": ["apply", "rollback", "save_build", "list_builds", "export"], "default": "apply"}),
            ("--hero", str_opt),
            ("--items", {"dest": "item_ids"}),
            ("--build-name", str_opt),
            ("--allow-steal", flag_opt),
            ("--protected-heroes", str_opt),
            ("--no-save-prev", flag_opt),
            ("--rollback-id", str_opt),
            ("--output", {"dest": "output_path"}),
            ("--allow-overwrite-autosave", flag_opt),
        ],
    )
    _add(
        sub.add_parser("eval-enhance", help="Evaluate +0~+12 enhance stop-loss & Lv85+15 reforge priority"),
        [
            ("--min-level", {"type": int, "default": 85}),
            ("--min-enhance", {"type": int, "default": 0}),
            ("--max-enhance", {"type": int, "default": 12}),
            ("--top-n", {"type": int, "default": 15}),
            ("--unequipped-only", flag_opt),
            ("--target-gs", {"type": int, "default": 66}),
            ("--save", {"dest": "save_path"}),
        ],
    )
    _add(
        sub.add_parser("upstream", help="Check upstream Fribbels repo for updates & conflict risk"),
        [("--no-fetch", flag_opt)],
    )
    return parser


def _dispatch(svc: FribbelsService, a: argparse.Namespace) -> dict[str, Any]:
    def pick(*keys: str, **extra: Any) -> dict[str, Any]:
        return {**{k: getattr(a, k) for k in keys}, **extra}

    cmd = a.command
    if cmd == "status":
        return svc.status(auto_start=a.auto_start)
    if cmd == "backup":
        return svc.backup_save(**pick("save_path", "backup_dir", "label"))
    if cmd == "load":
        return svc.load_and_merge(
            **pick(
                "save_path",
                "merge_path",
                "merge_mode",
                "hero_filter",
                "enhance_limit",
                "output_path",
                "allow_overwrite_autosave",
            )
        )
    if cmd == "heroes":
        return svc.query_heroes(
            **pick(
                "query",
                "stars",
                "attribute",
                "role",
                "equipped_only",
                "min_spd",
                "min_atk",
                "min_hp",
                "min_def",
                "min_cr",
                "min_cd",
                "min_eff",
                "min_res",
                "min_gs",
                "sort_by",
                "limit",
                "save_path",
                use_reforge_stats=a.reforge,
            )
        )
    if cmd == "items":
        return svc.query_items(
            **pick(
                "set_name",
                "gear",
                "rank",
                "main_stat",
                "substat",
                "min_level",
                "max_level",
                "min_enhance",
                "max_enhance",
                "min_spd",
                "max_spd",
                "min_gs",
                "max_gs",
                "equipped",
                "equipped_by",
                "reforgeable_only",
                "sort_by",
                "limit",
                "save_path",
                use_reforged_gs=a.reforged_gs,
                locked=None if a.locked is None else (a.locked == "true"),
            )
        )
    if cmd == "optimize":
        raw_sets = a.sets.strip() if a.sets else ""
        sets_val = json.loads(raw_sets) if raw_sets.startswith("[") else _parse_csv(raw_sets)
        return svc.optimize(
            **pick(
                "hero",
                "min_enhance",
                "min_item_gs",
                "top_percent",
                "max_permutations",
                "sort_by",
                "sort_order",
                "top_n",
                "save_path",
                sets=sets_val,
                exclude_sets=_parse_csv(a.exclude_sets),
                necklace_mains=_parse_csv(a.necklace_mains),
                ring_mains=_parse_csv(a.ring_mains),
                boots_mains=_parse_csv(a.boots_mains),
                stat_limits=_parse_json_obj(a.limits, flag_name="--limits"),
                predict_reforges=not a.no_reforge,
                use_substat_mods=a.use_mods,
                mod_options=_parse_json_obj(a.mod_options, flag_name="--mod-options"),
                allow_equipped_items=a.allow_equipped,
                allow_locked_items=a.allow_locked,
                keep_current_items=a.keep_current,
                only_maxed_gear=a.only_maxed,
                ordered_hero_priority=a.hero_priority,
                exclude_heroes=_parse_csv(a.exclude_heroes),
                exclude_item_ids=_parse_csv(a.exclude_items),
                stat_priority=_parse_json_obj(a.priority, flag_name="--priority"),
            )
        )
    if cmd == "apply-build":
        return svc.apply_build(
            **pick(
                "action",
                "hero",
                "build_name",
                "allow_steal",
                "rollback_id",
                "output_path",
                "allow_overwrite_autosave",
                item_ids=_parse_csv(a.item_ids),
                protected_heroes=_parse_csv(a.protected_heroes),
                save_previous_build=not a.no_save_prev,
            )
        )
    if cmd == "eval-enhance":
        return svc.eval_enhance(
            **pick(
                "min_level",
                "min_enhance",
                "max_enhance",
                "top_n",
                "save_path",
                include_equipped=not a.unequipped_only,
                target_gs_reforged=a.target_gs,
            )
        )
    if cmd == "upstream":
        return svc.upstream(fetch=not a.no_fetch)
    raise ValueError(f"Unknown command: {cmd}")


def main(argv: list[str] | None = None, service: FribbelsService | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    svc = service or FribbelsService(RuntimeConfig.from_env(backend_url=args.url, saves_dir=args.saves_dir))
    try:
        result = _dispatch(svc, args)
    except (BackendError, FileNotFoundError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

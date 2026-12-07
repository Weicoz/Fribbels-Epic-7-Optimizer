"""Zero-dependency stdio MCP server exposing Fribbels E7 Optimizer control surface.

Uses Python 3.10+ standard library only (JSON-RPC 2.0 over newline-delimited stdio)
and exposes 9 tools backed by `FribbelsService` and Fribbels native `backend.jar`.
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from local_mcp.backend import BackendError
from local_mcp.service import FribbelsService

SERVER_NAME = "fribbels-e7-optimizer"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "fribbels_status",
        "description": (
            "Inspect Fribbels Java backend (`backend.jar`) running status (reusing an active desktop instance "
            "or optionally starting headless Java), Java environment, save directory, and loaded hero/item counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_start": {
                    "type": "boolean",
                    "description": "If true, launch headless backend.jar when not already running (default false).",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_backup_save",
        "description": (
            "Create an immutable timestamped backup copy of a Fribbels save JSON (or current autosave.json) "
            "with SHA-256 verification. Never overwrites existing backups."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "save_path": {
                    "type": "string",
                    "description": "Source save JSON path (defaults to currently loaded save or autosave.json).",
                },
                "backup_dir": {
                    "type": "string",
                    "description": "Destination backup directory (defaults to <save_dir>/backups).",
                },
                "label": {
                    "type": "string",
                    "description": "Optional short tag appended to backup filename (e.g. 'pre-regear').",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_load_and_merge",
        "description": (
            "Load a Fribbels save JSON (or live-export JSON) into backend.jar, and/or merge a new live-export "
            "JSON using native Fribbels merge protocol while preserving existing heroes and saved builds."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "save_path": {
                    "type": "string",
                    "description": "Base Fribbels save or live-export JSON path to load.",
                },
                "merge_path": {
                    "type": "string",
                    "description": "Incoming live-export JSON path to merge on top of loaded data.",
                },
                "merge_mode": {
                    "type": "string",
                    "enum": ["heroes", "items"],
                    "description": "Merge heroes+equipment ('heroes', default) or items only ('items').",
                    "default": "heroes",
                },
                "hero_filter": {
                    "type": "string",
                    "enum": ["optimizer", "sixstar", "fivestar"],
                    "description": "Which heroes to merge from live-export: optimizer / sixstar / fivestar (default fivestar).",
                    "default": "fivestar",
                },
                "enhance_limit": {
                    "type": "integer",
                    "description": "Minimum enhance level for merged items (0..15, default 0).",
                    "default": 0,
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional independent output .json path to persist merged save.",
                },
                "allow_overwrite_autosave": {
                    "type": "boolean",
                    "description": "Must be explicitly true to allow writing directly to autosave.json (default false).",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_query_heroes",
        "description": (
            "Query loaded heroes with Chinese or English names, star level, attribute, role, equipped status, "
            "and minimum stats (atk/hp/def/spd/cr/cd/eff/res/gs). Returns Chinese-formatted summaries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Chinese or English hero name (exact or substring) or hero UUID."},
                "stars": {"type": "integer", "description": "Filter by star level (e.g. 5 or 6)."},
                "attribute": {"type": "string", "description": "Filter by attribute (火/水/木/光/暗 or fire/ice/wind/light/dark)."},
                "role": {"type": "string", "description": "Filter by role (骑士/战士/盗贼/射手/魔导士/精灵师 or English)."},
                "equipped_only": {"type": "boolean", "description": "Only return heroes with 6 equipped items.", "default": False},
                "min_spd": {"type": "integer"},
                "min_atk": {"type": "integer"},
                "min_hp": {"type": "integer"},
                "min_def": {"type": "integer"},
                "min_cr": {"type": "integer"},
                "min_cd": {"type": "integer"},
                "min_eff": {"type": "integer"},
                "min_res": {"type": "integer"},
                "min_gs": {"type": "integer"},
                "use_reforge_stats": {"type": "boolean", "default": False},
                "sort_by": {"type": "string", "description": "Sort field: score/gs/spd/atk/hp/def/ehp/cp/dmg/name.", "default": "score"},
                "limit": {"type": "integer", "default": 30},
                "save_path": {"type": "string", "description": "Optional save path to load before querying."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_query_items",
        "description": (
            "Query and aggregate loaded equipment by Chinese/English set, gear slot, rank, main/sub stat, "
            "level, enhance, speed, GS, equipped state, lock state, and reforgeable status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "set_name": {"type": "string", "description": "Gear set in CN/EN (e.g. 速度套 / SpeedSet / 穿透)."},
                "gear": {"type": "string", "description": "Gear slot in CN/EN (武器/头盔/盔甲/项链/戒指/鞋子 or Weapon..Boots)."},
                "rank": {"type": "string", "description": "Rarity in CN/EN (传说/英雄/稀有 or Epic/Heroic/Rare)."},
                "main_stat": {"type": "string", "description": "Main stat in CN/EN (e.g. 速度/爆伤/攻击%/生命%)."},
                "substat": {"type": "string", "description": "Required substat type in CN/EN."},
                "min_level": {"type": "integer"},
                "max_level": {"type": "integer"},
                "min_enhance": {"type": "integer"},
                "max_enhance": {"type": "integer"},
                "min_spd": {"type": "integer"},
                "max_spd": {"type": "integer"},
                "min_gs": {"type": "integer"},
                "max_gs": {"type": "integer"},
                "use_reforged_gs": {"type": "boolean", "default": False},
                "equipped": {"type": "string", "enum": ["all", "true", "false"], "default": "all"},
                "equipped_by": {"type": "string", "description": "Filter items worn by hero (CN/EN name)."},
                "locked": {"type": "boolean"},
                "reforgeable_only": {"type": "boolean", "default": False},
                "sort_by": {"type": "string", "description": "Sort by gs/reforged_gs/spd/enhance/level.", "default": "gs"},
                "limit": {"type": "integer", "default": 30},
                "save_path": {"type": "string", "description": "Optional save path to load before querying."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_optimize",
        "description": (
            "Run exact native multi-threaded/GPU gear optimization via Fribbels backend.jar "
            "OptimizationRequestHandler. Supports CN/EN hero & set filters, stat bounds, 85->90 reforge "
            "prediction, substat mod gems, PvE hero/item exclusions, and returns Top N builds with stat deltas."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hero": {"type": "string", "description": "Target hero name (Chinese or English) or UUID."},
                "sets": {
                    "type": "array",
                    "description": "Required sets, e.g. ['速度套', '穿透套'] or grouped OR lists [['速度套', '毁灭套'], ['穿透套', '暴击套']].",
                },
                "exclude_sets": {"type": "array", "items": {"type": "string"}, "description": "Sets to exclude (CN/EN)."},
                "necklace_mains": {"type": "array", "items": {"type": "string"}, "description": "Allowed necklace main stats (CN/EN)."},
                "ring_mains": {"type": "array", "items": {"type": "string"}, "description": "Allowed ring main stats (CN/EN)."},
                "boots_mains": {"type": "array", "items": {"type": "string"}, "description": "Allowed boots main stats (CN/EN)."},
                "stat_limits": {
                    "type": "object",
                    "description": (
                        "Min/max stat & rating bounds: atk_min/max, hp_min/max, def_min/max, spd_min/max, "
                        "cr_min/max, cd_min/max, eff_min/max, res_min/max, ehp_min/max, dmg_min/max, mcdmg_min/max, score_min/max."
                    ),
                },
                "predict_reforges": {"type": "boolean", "description": "Simulate 85->90 reforged stats (default true).", "default": True},
                "use_substat_mods": {"type": "boolean", "description": "Simulate substat modification gems (default false).", "default": False},
                "mod_options": {
                    "type": "object",
                    "description": "Substat mod settings: keep_stats, discard_stats, ignore_stats, mod_grade (greater/lesser), roll_quality (0-100), limit_rolls (1-5).",
                },
                "allow_equipped_items": {"type": "boolean", "description": "Include items worn by other heroes (default false).", "default": False},
                "allow_locked_items": {"type": "boolean", "description": "Include locked items (default false).", "default": False},
                "keep_current_items": {"type": "boolean", "description": "Lock currently equipped pieces on target hero.", "default": False},
                "only_maxed_gear": {"type": "boolean", "default": False},
                "ordered_hero_priority": {"type": "boolean", "default": False},
                "exclude_heroes": {"type": "array", "items": {"type": "string"}, "description": "Protected heroes (CN/EN names/IDs) whose gear is excluded."},
                "exclude_item_ids": {"type": "array", "items": {"type": "string"}, "description": "Explicit item IDs to exclude."},
                "min_enhance": {"type": "integer", "description": "Minimum gear enhance level (default 15).", "default": 15},
                "min_item_gs": {"type": "integer", "description": "Minimum per-item GS filter."},
                "max_item_gs": {"type": "integer"},
                "stat_priority": {"type": "object", "description": "Priority filter weights e.g. {'spd': 3, 'cr': 2, 'cd': 3, 'atk': 2}."},
                "top_percent": {"type": "number", "description": "Top % per slot for stat_priority pruning (default 100).", "default": 100},
                "sort_by": {"type": "string", "description": "Sort column: score/spd/atk/hp/def/ehp/dmg/mcdmg/cp/bs.", "default": "score"},
                "sort_order": {"type": "string", "enum": ["desc", "asc"], "default": "desc"},
                "top_n": {"type": "integer", "description": "Number of Top builds to return (1..50, default 10).", "default": 10},
                "save_path": {"type": "string", "description": "Optional save path to load first."},
            },
            "required": ["hero"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_apply_build",
        "description": (
            "Save pre-change build, apply a 6-piece build to a hero with strict global zero-conflict validation "
            "(never allows the same item on two heroes), rollback previous changes, list saved builds, or export "
            "a Fribbels-loadable .json file (never overwrites autosave.json unless explicitly allowed)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["apply", "rollback", "save_build", "list_builds", "export"],
                    "default": "apply",
                },
                "hero": {"type": "string", "description": "Target hero name (CN/EN) or UUID."},
                "item_ids": {"type": "array", "items": {"type": "string"}, "description": "Item IDs to equip (for action='apply')."},
                "build_name": {"type": "string", "description": "Optional build name saved on the hero."},
                "allow_steal": {
                    "type": "boolean",
                    "description": "Allow moving items currently equipped on other (unprotected) heroes (default false).",
                    "default": False,
                },
                "protected_heroes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Heroes whose gear must never be stolen even when allow_steal=true.",
                },
                "save_previous_build": {"type": "boolean", "default": True},
                "rollback_id": {"type": "string", "description": "Specific rollback snapshot ID (for action='rollback')."},
                "output_path": {"type": "string", "description": "Optional independent export .json path."},
                "allow_overwrite_autosave": {"type": "boolean", "default": False},
                "use_reforge_stats": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_eval_enhance",
        "description": (
            "Evaluate +0~+12 equipment with dual-track stop-loss priority (normal high-GS track + speed-gambling "
            "track) and generate a ranked Lv85+15 reforge priority list."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_level": {"type": "integer", "default": 85},
                "min_enhance": {"type": "integer", "default": 0},
                "max_enhance": {"type": "integer", "default": 12},
                "top_n": {"type": "integer", "default": 15},
                "include_equipped": {"type": "boolean", "default": True},
                "target_gs_reforged": {"type": "integer", "default": 66},
                "save_path": {"type": "string", "description": "Optional save JSON path to evaluate offline without loading into backend."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fribbels_upstream",
        "description": (
            "Check upstream fribbels/Fribbels-Epic-7-Optimizer (main) for new commits, hero/artifact/locale "
            "data updates, and overlap/conflict risk against local-dev."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fetch": {
                    "type": "boolean",
                    "description": "Whether to run non-interactive git fetch upstream main first (default true).",
                    "default": True,
                }
            },
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = {t["name"] for t in TOOLS}


def _validate_tool_args(tool_name: str, args: dict[str, Any]) -> None:
    schema = next((t["inputSchema"] for t in TOOLS if t["name"] == tool_name), None)
    if schema is None:
        raise ValueError(f"Unknown tool: {tool_name}")
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    allowed_props = set(schema.get("properties", {}).keys())
    if schema.get("additionalProperties") is False:
        unknown = sorted(set(args.keys()) - allowed_props)
        if unknown:
            raise ValueError(f"Unknown argument(s) for {tool_name}: {', '.join(unknown)}")
    for req in schema.get("required") or []:
        if req not in args or args[req] is None or (isinstance(args[req], str) and not args[req].strip()):
            raise ValueError(f"Missing required argument '{req}' for {tool_name}.")


class StdioMcpServer:
    def __init__(self, service: FribbelsService | None = None) -> None:
        self.service = service or FribbelsService()

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        args = arguments or {}
        _validate_tool_args(name, args)

        if name == "fribbels_status":
            data = self.service.status(auto_start=bool(args.get("auto_start", False)))
        elif name == "fribbels_backup_save":
            data = self.service.backup_save(
                save_path=args.get("save_path"),
                backup_dir=args.get("backup_dir"),
                label=args.get("label"),
            )
        elif name == "fribbels_load_and_merge":
            data = self.service.load_and_merge(
                save_path=args.get("save_path"),
                merge_path=args.get("merge_path"),
                merge_mode=str(args.get("merge_mode", "heroes")),
                hero_filter=str(args.get("hero_filter", "fivestar")),
                enhance_limit=int(args.get("enhance_limit", 0)),
                output_path=args.get("output_path"),
                allow_overwrite_autosave=bool(args.get("allow_overwrite_autosave", False)),
            )
        elif name == "fribbels_query_heroes":
            data = self.service.query_heroes(
                query=args.get("query"),
                stars=args.get("stars"),
                attribute=args.get("attribute"),
                role=args.get("role"),
                equipped_only=bool(args.get("equipped_only", False)),
                min_spd=args.get("min_spd"),
                min_atk=args.get("min_atk"),
                min_hp=args.get("min_hp"),
                min_def=args.get("min_def"),
                min_cr=args.get("min_cr"),
                min_cd=args.get("min_cd"),
                min_eff=args.get("min_eff"),
                min_res=args.get("min_res"),
                min_gs=args.get("min_gs"),
                use_reforge_stats=bool(args.get("use_reforge_stats", False)),
                sort_by=str(args.get("sort_by", "score")),
                limit=int(args.get("limit", 30)),
                save_path=args.get("save_path"),
            )
        elif name == "fribbels_query_items":
            data = self.service.query_items(
                set_name=args.get("set_name"),
                gear=args.get("gear"),
                rank=args.get("rank"),
                main_stat=args.get("main_stat"),
                substat=args.get("substat"),
                min_level=args.get("min_level"),
                max_level=args.get("max_level"),
                min_enhance=args.get("min_enhance"),
                max_enhance=args.get("max_enhance"),
                min_spd=args.get("min_spd"),
                max_spd=args.get("max_spd"),
                min_gs=args.get("min_gs"),
                max_gs=args.get("max_gs"),
                use_reforged_gs=bool(args.get("use_reforged_gs", False)),
                equipped=str(args.get("equipped", "all")),
                equipped_by=args.get("equipped_by"),
                locked=args.get("locked"),
                reforgeable_only=bool(args.get("reforgeable_only", False)),
                sort_by=str(args.get("sort_by", "gs")),
                limit=int(args.get("limit", 30)),
                save_path=args.get("save_path"),
            )
        elif name == "fribbels_optimize":
            data = self.service.optimize(
                hero=str(args["hero"]),
                sets=args.get("sets"),
                exclude_sets=args.get("exclude_sets"),
                necklace_mains=args.get("necklace_mains"),
                ring_mains=args.get("ring_mains"),
                boots_mains=args.get("boots_mains"),
                stat_limits=args.get("stat_limits"),
                predict_reforges=bool(args.get("predict_reforges", True)),
                use_substat_mods=bool(args.get("use_substat_mods", False)),
                mod_options=args.get("mod_options"),
                allow_equipped_items=bool(args.get("allow_equipped_items", False)),
                allow_locked_items=bool(args.get("allow_locked_items", False)),
                keep_current_items=bool(args.get("keep_current_items", False)),
                only_maxed_gear=bool(args.get("only_maxed_gear", False)),
                ordered_hero_priority=bool(args.get("ordered_hero_priority", False)),
                exclude_heroes=args.get("exclude_heroes"),
                exclude_item_ids=args.get("exclude_item_ids"),
                min_enhance=int(args.get("min_enhance", 15)),
                min_item_gs=args.get("min_item_gs"),
                max_item_gs=args.get("max_item_gs"),
                stat_priority=args.get("stat_priority"),
                top_percent=float(args.get("top_percent", 100.0)),
                sort_by=str(args.get("sort_by", "score")),
                sort_order=str(args.get("sort_order", "desc")),
                top_n=int(args.get("top_n", 10)),
                save_path=args.get("save_path"),
            )
        elif name == "fribbels_apply_build":
            data = self.service.apply_build(
                action=str(args.get("action", "apply")),
                hero=args.get("hero"),
                item_ids=args.get("item_ids"),
                build_name=args.get("build_name"),
                allow_steal=bool(args.get("allow_steal", False)),
                protected_heroes=args.get("protected_heroes"),
                save_previous_build=bool(args.get("save_previous_build", True)),
                rollback_id=args.get("rollback_id"),
                output_path=args.get("output_path"),
                allow_overwrite_autosave=bool(args.get("allow_overwrite_autosave", False)),
                use_reforge_stats=bool(args.get("use_reforge_stats", False)),
            )
        elif name == "fribbels_eval_enhance":
            data = self.service.eval_enhance(
                min_level=int(args.get("min_level", 85)),
                min_enhance=int(args.get("min_enhance", 0)),
                max_enhance=int(args.get("max_enhance", 12)),
                top_n=int(args.get("top_n", 15)),
                include_equipped=bool(args.get("include_equipped", True)),
                target_gs_reforged=int(args.get("target_gs_reforged", 66)),
                save_path=args.get("save_path"),
            )
        elif name == "fribbels_upstream":
            data = self.service.upstream(fetch=bool(args.get("fetch", True)))
        else:
            raise ValueError(f"Unknown tool: {name}")

        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
            "isError": False,
        }

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and expect no reply.
        if msg_id is None:
            return None

        try:
            if method == "initialize":
                req_ver = str(params.get("protocolVersion", DEFAULT_PROTOCOL_VERSION))
                proto = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
                result: Any = {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                try:
                    result = self._call_tool(tool_name, tool_args)
                except (BackendError, FileNotFoundError, ValueError, KeyError, RuntimeError) as exc:
                    result = {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    }
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        inp = stdin or sys.stdin
        out = stdout or sys.stdout
        for raw_line in inp:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                out.write(json.dumps(err, ensure_ascii=False) + "\n")
                out.flush()
                continue
            if not isinstance(msg, dict):
                continue
            reply = self.handle_message(msg)
            if reply is not None:
                out.write(json.dumps(reply, ensure_ascii=False) + "\n")
                out.flush()


def main() -> int:
    # Ensure UTF-8 stdio on Windows
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    StdioMcpServer().serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

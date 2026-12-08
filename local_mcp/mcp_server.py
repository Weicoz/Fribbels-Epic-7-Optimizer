"""Zero-dependency stdio MCP server exposing Fribbels E7 Optimizer control surface."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from local_mcp.backend import BackendError
from local_mcp.service import FribbelsService

SERVER_NAME, SERVER_VERSION = "fribbels-e7-optimizer", "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}


def _p(typ: str, desc: str = "", **extra: Any) -> dict[str, Any]:
    return {"type": typ, **({"description": desc} if desc else {}), **extra}


def _s(d: str = "", **k: Any) -> dict[str, Any]:
    return _p("string", d, **k)


def _i(d: str = "", **k: Any) -> dict[str, Any]:
    return _p("integer", d, **k)


def _b(d: str = "", **k: Any) -> dict[str, Any]:
    return _p("boolean", d, **k)


def _o(d: str = "") -> dict[str, Any]:
    return _p("object", d)


def _sa(d: str = "") -> dict[str, Any]:
    return _p("array", d, items={"type": "string"})


def _tool(name: str, desc: str, props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": props,
            **({"required": required} if required else {}),
            "additionalProperties": False,
        },
    }


TOOLS: list[dict[str, Any]] = [
    _tool(
        "fribbels_status",
        (
            "Inspect Fribbels Java backend (`backend.jar`) running status "
            "(reusing an active desktop instance or optionally starting headless Java), "
            "Java environment, save directory, and loaded hero/item counts."
        ),
        {
            "auto_start": _b(
                "If true, launch headless backend.jar when not already running (default false).", default=False
            ),
        },
    ),
    _tool(
        "fribbels_backup_save",
        (
            "Create an immutable timestamped backup copy of a Fribbels save JSON "
            "(or current autosave.json) with SHA-256 verification. Never overwrites existing backups."
        ),
        {
            "save_path": _s("Source save JSON path (defaults to currently loaded save or autosave.json)."),
            "backup_dir": _s("Destination backup directory (defaults to <save_dir>/backups)."),
            "label": _s("Optional short tag appended to backup filename (e.g. 'pre-regear')."),
        },
    ),
    _tool(
        "fribbels_load_and_merge",
        (
            "Load a Fribbels save JSON (or live-export JSON) into backend.jar, and/or merge a new live-export "
            "JSON using native Fribbels merge protocol while preserving existing heroes and saved builds."
        ),
        {
            "save_path": _s("Base Fribbels save or live-export JSON path to load."),
            "merge_path": _s("Incoming live-export JSON path to merge on top of loaded data."),
            "merge_mode": _s(
                "Merge heroes+equipment ('heroes', default) or items only ('items').",
                enum=["heroes", "items"],
                default="heroes",
            ),
            "hero_filter": _s(
                "Which heroes to merge from live-export: optimizer / sixstar / fivestar (default fivestar).",
                enum=["optimizer", "sixstar", "fivestar"],
                default="fivestar",
            ),
            "enhance_limit": _i("Minimum enhance level for merged items (0..15, default 0).", default=0),
            "output_path": _s("Optional independent output .json path to persist merged save."),
            "allow_overwrite_autosave": _b(
                "Must be explicitly true to allow writing directly to autosave.json (default false).", default=False
            ),
        },
    ),
    _tool(
        "fribbels_query_heroes",
        (
            "Query loaded heroes with Chinese or English names, star level, attribute, role, equipped status, "
            "and minimum stats (atk/hp/def/spd/cr/cd/eff/res/gs). Returns Chinese-formatted summaries."
        ),
        {
            "query": _s("Chinese or English hero name (exact or substring) or hero UUID."),
            "stars": _i("Filter by star level (e.g. 5 or 6)."),
            "attribute": _s("Filter by attribute (火/水/木/光/暗 or fire/ice/wind/light/dark)."),
            "role": _s("Filter by role (骑士/战士/盗贼/射手/魔导士/精灵师 or English)."),
            "equipped_only": _b("Only return heroes with 6 equipped items.", default=False),
            **{f"min_{k}": _i() for k in ("spd", "atk", "hp", "def", "cr", "cd", "eff", "res", "gs")},
            "use_reforge_stats": _b(default=False),
            "sort_by": _s("Sort field: score/gs/spd/atk/hp/def/ehp/cp/dmg/name.", default="score"),
            "limit": _i(default=30),
            "save_path": _s("Optional save path to load before querying."),
        },
    ),
    _tool(
        "fribbels_query_items",
        (
            "Query and aggregate loaded equipment by Chinese/English set, gear slot, rank, main/sub stat, "
            "level, enhance, speed, GS, equipped state, lock state, and reforgeable status."
        ),
        {
            "set_name": _s("Gear set in CN/EN (e.g. 速度套 / SpeedSet / 穿透)."),
            "gear": _s("Gear slot in CN/EN (武器/头盔/盔甲/项链/戒指/鞋子 or Weapon..Boots)."),
            "rank": _s("Rarity in CN/EN (传说/英雄/稀有 or Epic/Heroic/Rare)."),
            "main_stat": _s("Main stat in CN/EN (e.g. 速度/爆伤/攻击%/生命%)."),
            "substat": _s("Required substat type in CN/EN."),
            **{f"{b}_{k}": _i() for k in ("level", "enhance", "spd", "gs") for b in ("min", "max")},
            "use_reforged_gs": _b(default=False),
            "equipped": _s(enum=["all", "true", "false"], default="all"),
            "equipped_by": _s("Filter items worn by hero (CN/EN name)."),
            "locked": _b(),
            "reforgeable_only": _b(default=False),
            "sort_by": _s("Sort by gs/reforged_gs/spd/enhance/level.", default="gs"),
            "limit": _i(default=30),
            "save_path": _s("Optional save path to load before querying."),
        },
    ),
    _tool(
        "fribbels_optimize",
        (
            "Run exact native multi-threaded/GPU gear optimization via Fribbels backend.jar "
            "OptimizationRequestHandler. Supports CN/EN hero & set filters, stat bounds, 85->90 reforge "
            "prediction, substat mod gems, PvE hero/item exclusions, and returns Top N builds with stat deltas."
        ),
        {
            "hero": _s("Target hero name (Chinese or English) or UUID."),
            "sets": _p(
                "array",
                "Required sets, e.g. ['速度套', '穿透套'] or grouped OR lists [['速度套', '毁灭套'], ['穿透套', '暴击套']].",
            ),
            "exclude_sets": _sa("Sets to exclude (CN/EN)."),
            "necklace_mains": _sa("Allowed necklace main stats (CN/EN)."),
            "ring_mains": _sa("Allowed ring main stats (CN/EN)."),
            "boots_mains": _sa("Allowed boots main stats (CN/EN)."),
            "stat_limits": _o(
                "Min/max stat & rating bounds: atk_min/max, hp_min/max, def_min/max, spd_min/max, "
                "cr_min/max, cd_min/max, eff_min/max, res_min/max, ehp_min/max, dmg_min/max, "
                "mcdmg_min/max, score_min/max."
            ),
            "predict_reforges": _b("Simulate 85->90 reforged stats (default true).", default=True),
            "use_substat_mods": _b("Simulate substat modification gems (default false).", default=False),
            "mod_options": _o(
                "Substat mod settings: keep_stats, discard_stats, ignore_stats, "
                "mod_grade (greater/lesser), roll_quality (0-100), limit_rolls (1-5)."
            ),
            "allow_equipped_items": _b("Include items worn by other heroes (default false).", default=False),
            "allow_locked_items": _b("Include locked items (default false).", default=False),
            "keep_current_items": _b("Lock currently equipped pieces on target hero.", default=False),
            "only_maxed_gear": _b(default=False),
            "ordered_hero_priority": _b(default=False),
            "exclude_heroes": _sa("Protected heroes (CN/EN names/IDs) whose gear is excluded."),
            "exclude_item_ids": _sa("Explicit item IDs to exclude."),
            "min_enhance": _i("Minimum gear enhance level (default 15).", default=15),
            "min_item_gs": _i("Minimum per-item GS filter."),
            "max_item_gs": _i(),
            "stat_priority": _o("Priority filter weights e.g. {'spd': 3, 'cr': 2, 'cd': 3, 'atk': 2}."),
            "top_percent": _p("number", "Top % per slot for stat_priority pruning (default 100).", default=100),
            "max_permutations": _i(
                "Safety cap on estimated permutations (default 500000000; 0 disables).", default=500000000
            ),
            "sort_by": _s("Sort column: score/spd/atk/hp/def/ehp/dmg/mcdmg/cp/bs.", default="score"),
            "sort_order": _s(enum=["desc", "asc"], default="desc"),
            "top_n": _i("Number of Top builds to return (1..50, default 10).", default=10),
            "save_path": _s("Optional save path to load first."),
        },
        required=["hero"],
    ),
    _tool(
        "fribbels_apply_build",
        (
            "Save pre-change build, apply a 6-piece build to a hero with strict global zero-conflict validation "
            "(never allows the same item on two heroes), rollback previous changes, list saved builds, or export "
            "a Fribbels-loadable .json file (never overwrites autosave.json unless explicitly allowed)."
        ),
        {
            "action": _s(enum=["apply", "rollback", "save_build", "list_builds", "export"], default="apply"),
            "hero": _s("Target hero name (CN/EN) or UUID."),
            "item_ids": _sa("Item IDs to equip (for action='apply')."),
            "build_name": _s("Optional build name saved on the hero."),
            "allow_steal": _b(
                "Allow moving items currently equipped on other (unprotected) heroes (default false).", default=False
            ),
            "protected_heroes": _sa("Heroes whose gear must never be stolen even when allow_steal=true."),
            "save_previous_build": _b(default=True),
            "rollback_id": _s("Specific rollback snapshot ID (for action='rollback')."),
            "output_path": _s("Optional independent export .json path."),
            "allow_overwrite_autosave": _b(default=False),
            "use_reforge_stats": _b(default=False),
        },
    ),
    _tool(
        "fribbels_eval_enhance",
        (
            "Evaluate +0~+12 equipment with dual-track stop-loss priority "
            "(normal high-GS track + speed-gambling track) and generate a ranked Lv85+15 reforge priority list."
        ),
        {
            "min_level": _i(default=85),
            "min_enhance": _i(default=0),
            "max_enhance": _i(default=12),
            "top_n": _i(default=15),
            "include_equipped": _b(default=True),
            "target_gs_reforged": _i(default=66),
            "save_path": _s("Optional save JSON path to evaluate offline without loading into backend."),
        },
    ),
    _tool(
        "fribbels_upstream",
        (
            "Check upstream fribbels/Fribbels-Epic-7-Optimizer (main) for new commits, "
            "hero/artifact/locale data updates, and overlap/conflict risk against local-dev."
        ),
        {
            "fetch": _b("Whether to run non-interactive git fetch upstream main first (default true).", default=True),
        },
    ),
]

TOOL_NAMES = {t["name"] for t in TOOLS}
_TOOL_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOLS}
_TOOL_METHODS = {t["name"]: t["name"].removeprefix("fribbels_") for t in TOOLS}
_COERCERS = {"boolean": bool, "integer": int, "number": float, "string": str}


def _validate_tool_args(tool_name: str, args: dict[str, Any]) -> None:
    schema = _TOOL_SCHEMAS.get(tool_name)
    if schema is None:
        raise ValueError(f"Unknown tool: {tool_name}")
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    if schema.get("additionalProperties") is False and (
        unknown := sorted(set(args) - set(schema.get("properties", {})))
    ):
        raise ValueError(f"Unknown argument(s) for {tool_name}: {', '.join(unknown)}")
    for req in schema.get("required") or ():
        if req not in args or args[req] is None or (isinstance(args[req], str) and not args[req].strip()):
            raise ValueError(f"Missing required argument '{req}' for {tool_name}.")


class StdioMcpServer:
    def __init__(self, service: FribbelsService | None = None) -> None:
        self.service = service or FribbelsService()

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        args = arguments or {}
        _validate_tool_args(name, args)
        props = _TOOL_SCHEMAS[name]["properties"]
        kwargs = {
            k: (_COERCERS[props[k]["type"]](v) if v is not None and props[k].get("type") in _COERCERS else v)
            for k, v in args.items()
        }
        data = getattr(self.service, _TOOL_METHODS[name])(**kwargs)
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method, msg_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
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
                try:
                    result = self._call_tool(str(params.get("name", "")), params.get("arguments") or {})
                except (BackendError, FileNotFoundError, ValueError, KeyError, RuntimeError) as exc:
                    result = {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": str(exc)}}

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        inp, out = stdin or sys.stdin, stdout or sys.stdout
        for raw_line in inp:
            if not (line := raw_line.strip()):
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                out.write(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                out.flush()
                continue
            if isinstance(msg, dict) and (reply := self.handle_message(msg)) is not None:
                out.write(json.dumps(reply, ensure_ascii=False) + "\n")
                out.flush()


def main() -> int:
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    StdioMcpServer().serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Offline unit tests for Fribbels local MCP, CLI, guardrails, evaluator, and upstream sync.

Runs with zero external dependencies and without launching Java or touching user saves.
"""

from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from local_mcp.augmenter import augment_item, is_live_export_payload, resolve_effective_level
from local_mcp.cli import main as cli_main
from local_mcp.config import ROOT_DIR, RuntimeConfig
from local_mcp.evaluator import estimate_ingame_es, evaluate_enhance_and_reforge
from local_mcp.i18n import GEAR_SLOTS, GameCatalog
from local_mcp.mcp_server import TOOLS, StdioMcpServer
from local_mcp.service import FribbelsService, _compute_set_groups_and_format, verify_global_zero_conflicts
from scripts.sync_upstream import categorize_upstream_files, check_upstream


def _make_item(
    item_id: str,
    *,
    gear: str,
    set_name: str = "SpeedSet",
    rank: str = "Epic",
    level: int = 85,
    enhance: int = 15,
    main_type: str = "Attack",
    main_val: int = 500,
    substats: list[dict[str, Any]] | None = None,
    equipped_by_id: str | None = None,
    equipped_by_name: str | None = None,
    locked: bool = False,
    code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": item_id,
        "ingameId": item_id,
        "ingameEquippedId": "undefined",
        "gear": gear,
        "set": set_name,
        "rank": rank,
        "level": level,
        "enhance": enhance,
        "main": {"type": main_type, "value": main_val},
        "substats": substats
        or [
            {"type": "Speed", "value": 12, "rolls": 3},
            {"type": "CriticalHitChancePercent", "value": 12, "rolls": 3},
            {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
            {"type": "AttackPercent", "value": 8, "rolls": 1},
        ],
        "equippedById": equipped_by_id,
        "equippedByName": equipped_by_name,
        "locked": locked,
    }
    if code is not None:
        raw["code"] = code
    if extra:
        raw.update(extra)
    return augment_item(raw)


class FakeBackendClient:
    """In-memory fake of FribbelsBackendClient for deterministic offline testing."""

    def __init__(self, heroes: list[dict[str, Any]], items: list[dict[str, Any]]) -> None:
        self._heroes = copy.deepcopy(heroes)
        self._items = copy.deepcopy(items)
        self._managed_proc = None
        self.is_managed_running = False
        self.builds_added: list[tuple[str, dict[str, Any]]] = []

    def is_alive(self, *, timeout: float = 1.5) -> bool:
        return True

    def ensure_running(self, *, auto_start: bool = True, startup_timeout: float = 25.0) -> dict[str, Any]:
        return {"running": True, "reused": True, "managed_pid": None}

    def in_progress(self) -> bool:
        return False

    def java_info(self) -> dict[str, Any]:
        return {"available": True, "path": "mock-java", "version": "1.8.0_mock", "is_64bit": True}

    def get_all_heroes(self, *, use_reforge_stats: bool = False) -> list[dict[str, Any]]:
        return copy.deepcopy(self._heroes)

    def get_all_items(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._items)

    def get_hero_by_id(self, hero_id: str, *, use_reforge_stats: bool = False) -> dict[str, Any]:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        return {
            "hero": copy.deepcopy(hero),
            "baseStats": {"atk": 1200, "hp": 5000, "def": 600, "spd": 115, "cr": 15, "cd": 150, "eff": 0, "res": 0, "dac": 5},
        }

    def unequip_hero_by_id(self, hero_id: str) -> None:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero["equipment"] = {}
        for it in self._items:
            if it.get("equippedById") == hero_id:
                it["equippedById"] = None
                it["equippedByName"] = None

    def equip_items_on_hero(self, hero_id: str, item_ids: list[str], *, use_reforge_stats: bool = False) -> dict[str, Any]:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero.setdefault("equipment", {})
        for iid in item_ids:
            item = next(it for it in self._items if it["id"] == iid)
            prev_owner = item.get("equippedById")
            if prev_owner and prev_owner != hero_id:
                old_h = next((h for h in self._heroes if h["id"] == prev_owner), None)
                if old_h:
                    old_h.get("equipment", {}).pop(item["gear"], None)
            item["equippedById"] = hero_id
            item["equippedByName"] = hero["name"]
            hero["equipment"][item["gear"]] = copy.deepcopy(item)
        hero["score"] = sum(int(it.get("wss") or 0) for it in hero["equipment"].values())
        return {"hero": copy.deepcopy(hero)}

    def add_build(self, hero_id: str, build: dict[str, Any]) -> None:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero.setdefault("builds", []).append(copy.deepcopy(build))
        self.builds_added.append((hero_id, copy.deepcopy(build)))


class TestOfflineMcpAndLogic(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.catalog = GameCatalog(ROOT_DIR / "data")

        # Build two heroes (A & B) with 6 equipped items each + 6 spare unequipped items
        self.items_a = [
            _make_item(f"a-{slot}", gear=slot, equipped_by_id="hero-a", equipped_by_name="Adventurer Ras")
            for slot in GEAR_SLOTS
        ]
        self.items_b = [
            _make_item(f"b-{slot}", gear=slot, set_name="CounterSet", equipped_by_id="hero-b", equipped_by_name="New Moon Luna")
            for slot in GEAR_SLOTS
        ]
        self.items_spare = [
            _make_item(
                f"s-{slot}",
                gear=slot,
                set_name="SpeedSet" if slot != "Ring" and slot != "Boots" else "PenetrationSet",
                substats=[
                    {"type": "Speed", "value": 16, "rolls": 4},
                    {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
                    {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                ],
            )
            for slot in GEAR_SLOTS
        ]
        self.heroes = [
            {
                "id": "hero-a",
                "name": "Adventurer Ras",
                "stars": 6,
                "rarity": 3,
                "attribute": "fire",
                "role": "knight",
                "spd": 220,
                "hp": 22000,
                "def": 1500,
                "atk": 1400,
                "score": 380,
                "sets": [0] * 24,
                "equipment": {it["gear"]: copy.deepcopy(it) for it in self.items_a},
                "builds": [],
            },
            {
                "id": "hero-b",
                "name": "New Moon Luna",
                "stars": 6,
                "rarity": 5,
                "attribute": "light",
                "role": "mage",
                "spd": 280,
                "hp": 15000,
                "def": 1200,
                "atk": 2500,
                "score": 410,
                "sets": [0] * 24,
                "equipment": {it["gear"]: copy.deepcopy(it) for it in self.items_b},
                "builds": [],
            },
        ]
        self.fake_backend = FakeBackendClient(self.heroes, self.items_a + self.items_b + self.items_spare)
        self.cfg = RuntimeConfig.from_env(saves_dir=self.tmp_path)
        self.service = FribbelsService(self.cfg, catalog=self.catalog, backend=self.fake_backend)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_mcp_stdio_handshake_and_tools_list(self) -> None:
        server = StdioMcpServer(self.service)
        req_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fribbels_status", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "fribbels_optimize", "arguments": {"unknown_arg": 1}}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "unknown/method"}),
        ]
        stdin = io.StringIO("\n".join(req_lines) + "\n")
        stdout = io.StringIO()
        server.serve(stdin=stdin, stdout=stdout)

        replies = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
        # Notification emits no reply -> 6 replies
        self.assertEqual(len(replies), 6)

        # initialize
        self.assertEqual(replies[0]["id"], 1)
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "fribbels-e7-optimizer")

        # ping
        self.assertEqual(replies[1]["result"], {})

        # tools/list exposes all 9 required tools
        listed = {t["name"] for t in replies[2]["result"]["tools"]}
        expected = {
            "fribbels_status",
            "fribbels_backup_save",
            "fribbels_load_and_merge",
            "fribbels_query_heroes",
            "fribbels_query_items",
            "fribbels_optimize",
            "fribbels_apply_build",
            "fribbels_eval_enhance",
            "fribbels_upstream",
        }
        self.assertEqual(listed, expected)
        self.assertEqual(len(TOOLS), 9)

        # tools/call success
        self.assertFalse(replies[3]["result"]["isError"])
        status_payload = json.loads(replies[3]["result"]["content"][0]["text"])
        self.assertTrue(status_payload["backend"]["running"])
        self.assertEqual(status_payload["loaded_data"]["heroes_count"], 2)

        # tools/call parameter validation error
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertIn("Unknown argument", replies[4]["result"]["content"][0]["text"])

        # unknown method JSON-RPC -32601
        self.assertEqual(replies[5]["error"]["code"], -32601)

    def test_i18n_and_set_format_resolution(self) -> None:
        self.assertEqual(self.catalog.hero_zh("New Moon Luna"), "新月露娜")
        self.assertEqual(self.catalog.resolve_hero_name("新月露娜"), "New Moon Luna")
        self.assertEqual(self.catalog.resolve_set("速度套"), "SpeedSet")
        self.assertEqual(self.catalog.resolve_set("爆伤套"), "DestructionSet")
        self.assertEqual(self.catalog.resolve_gear("鞋子"), "Boots")
        self.assertEqual(self.catalog.resolve_stat("暴击率"), "CriticalHitChancePercent")

        # 2pc + 4pc passed in reverse order -> auto-sorted to [4pc][2pc][] setFormat=1
        s1, s2, s3, fmt = _compute_set_groups_and_format(["穿透套", "速度套"], None, None, None, self.catalog)
        self.assertEqual((s1, s2, s3, fmt), (["SpeedSet"], ["PenetrationSet"], [], 1))

        # 2pc + 2pc + 2pc -> setFormat=5
        s1, s2, s3, fmt = _compute_set_groups_and_format(["免疫套", "穿透套", "暴击套"], None, None, None, self.catalog)
        self.assertEqual(fmt, 5)
        self.assertEqual((s1, s2, s3), (["ImmunitySet"], ["PenetrationSet"], ["CriticalSet"]))

    def test_zero_conflict_apply_steal_protection_and_rollback(self) -> None:
        # 1) Attempting to equip hero-b's items onto hero-a without allow_steal MUST fail
        with self.assertRaisesRegex(ValueError, "全局零冲突校验拦截"):
            self.service.apply_build(
                action="apply",
                hero="冒险家拉斯",
                item_ids=[f"b-{slot}" for slot in GEAR_SLOTS],
                allow_steal=False,
            )

        # 2) Duplicate slot MUST fail
        with self.assertRaisesRegex(ValueError, "Duplicate gear slot"):
            self.service.apply_build(
                action="apply",
                hero="冒险家拉斯",
                item_ids=["s-Weapon", "a-Weapon"],
            )

        # 3) Protected hero MUST block even when allow_steal=True
        with self.assertRaisesRegex(ValueError, "受保护角色拦截"):
            self.service.apply_build(
                action="apply",
                hero="冒险家拉斯",
                item_ids=[f"b-{slot}" for slot in GEAR_SLOTS],
                allow_steal=True,
                protected_heroes=["新月露娜"],
            )

        # 4) Clean apply using unequipped spare items -> saves previous build, passes global zero-conflict
        export_path = self.tmp_path / "plan-out.json"
        res = self.service.apply_build(
            action="apply",
            hero="冒险家拉斯",
            item_ids=[f"s-{slot}" for slot in GEAR_SLOTS],
            build_name="新高速方案",
            output_path=str(export_path),
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["conflict_check"]["ok"])
        self.assertIsNotNone(res["saved_previous_build"])
        self.assertTrue(export_path.is_file())
        self.assertEqual(res["hero"]["equipment"]["武器"]["id"], "s-Weapon")

        # Verify autosave.json overwrite is refused unless explicitly allowed
        autosave_path = self.tmp_path / "autosave.json"
        autosave_path.write_text('{"heroes":[],"items":[]}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Refusing to overwrite autosave.json"):
            self.service.apply_build(action="export", output_path=str(autosave_path), allow_overwrite_autosave=False)

        # 5) Rollback restores original hero-a equipment with zero conflicts
        rb = self.service.apply_build(action="rollback", hero="冒险家拉斯")
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["conflict_check"]["ok"])
        self.assertEqual(rb["hero"]["equipment"]["武器"]["id"], "a-Weapon")

        # 6) Verify verify_global_zero_conflicts detects injected duplicate item
        bad_heroes = copy.deepcopy(self.fake_backend.get_all_heroes())
        bad_heroes[1]["equipment"]["Weapon"] = copy.deepcopy(bad_heroes[0]["equipment"]["Weapon"])
        check = verify_global_zero_conflicts(bad_heroes, self.fake_backend.get_all_items())
        self.assertFalse(check["ok"])
        self.assertEqual(check["duplicate_count"], 1)

    def test_immutable_backup_save(self) -> None:
        src = self.tmp_path / "autosave.json"
        src.write_text('{"heroes":[],"items":[]}', encoding="utf-8")
        b1 = self.service.backup_save(save_path=str(src), label="test")
        b2 = self.service.backup_save(save_path=str(src), label="test")
        self.assertTrue(Path(b1["backup_path"]).is_file())
        self.assertTrue(Path(b2["backup_path"]).is_file())
        self.assertNotEqual(b1["backup_path"], b2["backup_path"])
        self.assertEqual(b1["sha256"], b2["sha256"])

    def test_enhance_and_reforge_evaluator(self) -> None:
        sample_items = [
            # Great Epic +0 4-speed SpeedSet weapon (both high GS & S-tier speed chase)
            _make_item(
                "enh-good-spd",
                gear="Weapon",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                ],
            ),
            # Bad +9 flat-main ring -> stop loss
            _make_item(
                "enh-stoploss",
                gear="Ring",
                set_name="HitSet",
                rank="Heroic",
                level=85,
                enhance=9,
                main_type="Attack",
                main_val=200,
                substats=[
                    {"type": "Health", "value": 150, "rolls": 2},
                    {"type": "Defense", "value": 25, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 8, "rolls": 2},
                ],
            ),
            # Lv85+15 reforgeable high-speed boots
            _make_item(
                "reforge-top",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=15,
                main_type="Speed",
                main_val=40,
                substats=[
                    {"type": "AttackPercent", "value": 24, "rolls": 3},
                    {"type": "CriticalHitChancePercent", "value": 14, "rolls": 3},
                    {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                ],
                equipped_by_id="hero-b",
                equipped_by_name="New Moon Luna",
            ),
        ]
        report = evaluate_enhance_and_reforge(sample_items, self.catalog)
        self.assertEqual(report["summary"]["reforgeable_lv85_plus15"], 1)
        self.assertEqual(report["reforge_top"][0]["id"], "reforge-top")
        self.assertEqual(report["enhance_speed_top"][0]["id"], "enh-good-spd")
        self.assertEqual(report["enhance_speed_top"][0]["tier"], "S级赌速胚子")
        self.assertEqual(report["enhance_normal_top"][0]["id"], "enh-good-spd")
        self.assertTrue(any(x["id"] == "enh-stoploss" for x in report["enhance_stoploss_top"]))

    def test_evaluator_level_rank_gates_and_esh1_lv78_correction(self) -> None:
        # 1) esh1_* Lv56 Origin gift gear -> corrected to Lv78
        esh_items = [
            _make_item("esh-boots", gear="Boots", level=56, enhance=15, main_type="Speed", main_val=40, code="esh1_b"),
            _make_item("esh-ring", gear="Ring", level=56, enhance=15, main_type="AttackPercent", main_val=60, code="esh1_r"),
            _make_item("esh-wpn", gear="Weapon", level=56, enhance=15, main_type="Attack", main_val=475, code="esh1_w"),
            _make_item("esh-arm", gear="Armor", level=56, enhance=15, main_type="Defense", main_val=285, code="esh1_a"),
            _make_item("esh-hlm", gear="Helmet", level=56, enhance=15, main_type="Health", main_val=2565, code="esh1_h"),
            # +0 esh1_* with no 4-speed -> corrected to Lv78 and strictly stopped (never in normal top)
            _make_item(
                "esh-plus0",
                gear="Weapon",
                level=56,
                enhance=0,
                main_type="Attack",
                main_val=475,
                code="esh1_w",
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                ],
            ),
        ]
        for it in esh_items:
            eff_lv, corrected = resolve_effective_level(it)
            self.assertEqual(eff_lv, 78)
            self.assertTrue(corrected)
        # In-game ES for corrected Lv78 should be higher than raw Lv56
        self.assertGreater(estimate_ingame_es(esh_items[0], 78), estimate_ingame_es(esh_items[0], 56))

        # 2) Lv70 Rare (blue) gear -> immediate stoploss even with min_level=85
        lv70_blue = _make_item(
            "lv70-blue",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Rare",
            level=70,
            enhance=0,
            substats=[
                {"type": "Speed", "value": 4, "rolls": 1},
                {"type": "AttackPercent", "value": 7, "rolls": 1},
            ],
        )
        # 3) <=Lv84 +0 Epic 4-speed non-Boots -> allowed ONLY in speed track, never normal track
        lv78_4spd = _make_item(
            "lv78-4spd",
            gear="Helmet",
            set_name="SpeedSet",
            rank="Epic",
            level=78,
            enhance=0,
            main_type="Health",
            main_val=500,
            substats=[
                {"type": "Speed", "value": 4, "rolls": 1},
                {"type": "AttackPercent", "value": 7, "rolls": 1},
                {"type": "CriticalHitChancePercent", "value": 4, "rolls": 1},
                {"type": "CriticalHitDamagePercent", "value": 6, "rolls": 1},
            ],
        )
        # 4) Lv88 Heroic (purple) gear -> quality checked BEFORE level (uses Heroic +0>=22, NOT Epic Lv88 +0>=29)
        lv88_purple = _make_item(
            "lv88-purple",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Heroic",
            level=88,
            enhance=0,
            substats=[
                {"type": "AttackPercent", "value": 6, "rolls": 1},
                {"type": "CriticalHitChancePercent", "value": 4, "rolls": 1},
                {"type": "CriticalHitDamagePercent", "value": 5, "rolls": 1},
            ],
        )

        report = evaluate_enhance_and_reforge(esh_items + [lv70_blue, lv78_4spd, lv88_purple], self.catalog, top_n=50)
        self.assertEqual(report["summary"]["esh1_lv78_corrected_count"], len(esh_items))

        normal_ids = {x["id"] for x in report["enhance_normal_top"]}
        speed_ids = {x["id"] for x in report["enhance_speed_top"]}
        stop_ids = {x["id"] for x in report["enhance_stoploss_top"]}

        self.assertIn("lv70-blue", stop_ids)
        self.assertNotIn("lv70-blue", normal_ids)
        self.assertNotIn("lv70-blue", speed_ids)

        self.assertIn("esh-plus0", stop_ids)
        self.assertNotIn("esh-plus0", normal_ids)
        esh_sl = next(x for x in report["enhance_stoploss_top"] if x["id"] == "esh-plus0")
        self.assertEqual(esh_sl["level"], 78)
        self.assertTrue(esh_sl["level_corrected"])

        self.assertIn("lv78-4spd", speed_ids)
        self.assertNotIn("lv78-4spd", normal_ids)

        self.assertIn("lv88-purple", normal_ids)
        lv88_p = next(x for x in report["enhance_normal_top"] if x["id"] == "lv88-purple")
        self.assertEqual(lv88_p["es_threshold_green"], 22)

    def test_evaluator_boots_never_speed_gamble_and_speed_track_rules(self) -> None:
        items = [
            # Non-speed-main boots with 4 speed substat -> MUST NEVER enter speed track
            _make_item(
                "atk-boots-4spd",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="AttackPercent",
                main_val=12,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                ],
            ),
            # 85 Heroic 3-speed Weapon -> ALLOWED in speed track
            _make_item(
                "purple-wpn-3spd",
                gear="Weapon",
                set_name="CriticalSet",
                rank="Heroic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "AttackPercent", "value": 5, "rolls": 1},
                    {"type": "Health", "value": 120, "rolls": 1},
                ],
            ),
            # 85 Heroic 3-speed Helmet -> ALLOWED in speed track
            _make_item(
                "purple-helm-3spd",
                gear="Helmet",
                set_name="HitSet",
                rank="Heroic",
                level=85,
                enhance=0,
                main_type="Health",
                main_val=540,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "Defense", "value": 25, "rolls": 1},
                    {"type": "Health", "value": 120, "rolls": 1},
                ],
            ),
            # 85 Heroic 3-speed Armor -> NOT allowed (non-Weapon/Helmet purple requires 4 spd)
            _make_item(
                "purple-armor-3spd",
                gear="Armor",
                set_name="HitSet",
                rank="Heroic",
                level=85,
                enhance=0,
                main_type="Defense",
                main_val=60,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "Defense", "value": 25, "rolls": 1},
                    {"type": "Health", "value": 120, "rolls": 1},
                ],
            ),
            # 85 SpeedSet Epic +12 with 12 speed -> kept for +15 chase (16-20 spd potential)
            _make_item(
                "spdset-epic-12-12spd",
                gear="Armor",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=12,
                main_type="Defense",
                main_val=240,
                substats=[
                    {"type": "Speed", "value": 12, "rolls": 4},
                    {"type": "Health", "value": 180, "rolls": 1},
                    {"type": "Defense", "value": 30, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 12, "rolls": 2},
                ],
            ),
            # Flat-main ring at +9 with 11 speed -> NEVER stop-loss, force max + reforge
            _make_item(
                "flat-ring-9-11spd",
                gear="Ring",
                set_name="HitSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Attack",
                main_val=360,
                substats=[
                    {"type": "Speed", "value": 11, "rolls": 3},
                    {"type": "Health", "value": 180, "rolls": 1},
                    {"type": "Defense", "value": 30, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 12, "rolls": 2},
                ],
            ),
            # Flat-main ring at +3 with 4 speed (no speed roll) -> stop-loss
            _make_item(
                "flat-ring-3-4spd-miss",
                gear="Ring",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=3,
                main_type="Health",
                main_val=900,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "AttackPercent", "value": 14, "rolls": 2},
                    {"type": "Defense", "value": 30, "rolls": 1},
                    {"type": "HealthPercent", "value": 6, "rolls": 1},
                ],
            ),
        ]
        report = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        speed_by_id = {x["id"]: x for x in report["enhance_speed_top"]}
        stop_ids = {x["id"] for x in report["enhance_stoploss_top"]}

        self.assertNotIn("atk-boots-4spd", speed_by_id)
        self.assertIn("purple-wpn-3spd", speed_by_id)
        self.assertIn("purple-helm-3spd", speed_by_id)
        self.assertNotIn("purple-armor-3spd", speed_by_id)
        self.assertIn("spdset-epic-12-12spd", speed_by_id)
        self.assertNotIn("spdset-epic-12-12spd", stop_ids)
        self.assertIn("flat-ring-9-11spd", speed_by_id)
        self.assertEqual(speed_by_id["flat-ring-9-11spd"]["action"], "直接拉满并重铸")
        self.assertNotIn("flat-ring-9-11spd", stop_ids)
        self.assertNotIn("flat-ring-3-4spd-miss", speed_by_id)
        self.assertIn("flat-ring-3-4spd-miss", stop_ids)

    def test_evaluator_set_conflicts_new_sets_eff_res_and_flats(self) -> None:
        # 6 new sets CN/EN resolution check
        for zh_name, expected_en in (
            ("全力套", "FervorSet"),
            ("弱化套", "WeakeningSet"),
            ("逆转套", "ReversalSet"),
            ("反制套", "RiposteSet"),
            ("复仇套", "RevengeSet"),
            ("夹攻套", "UnitySet"),
        ):
            self.assertEqual(self.catalog.resolve_set(zh_name), expected_en)
            self.assertEqual(self.catalog.set_zh(expected_en), zh_name)

        items = [
            # TorrentSet HP% ring (no 4-spd) -> hard conflict stop-loss
            _make_item(
                "torrent-hp-ring",
                gear="Ring",
                set_name="TorrentSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="HealthPercent",
                main_val=12,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "DefensePercent", "value": 8, "rolls": 1},
                ],
            ),
            # FervorSet (全力套) Res% ring (no 4-spd) -> hard conflict stop-loss
            _make_item(
                "fervor-res-ring",
                gear="Ring",
                set_name="FervorSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="EffectResistancePercent",
                main_val=12,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                ],
            ),
            # +0 Speed-main boots with HP%+Def%+Eff%+Res% -> MUST NOT be vetoed at +0
            _make_item(
                "spd-boots-eff-res-0",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="Speed",
                main_val=8,
                substats=[
                    {"type": "HealthPercent", "value": 6, "rolls": 1},
                    {"type": "DefensePercent", "value": 6, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 6, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 6, "rolls": 1},
                ],
            ),
            # +6 gear where BOTH Eff% and Res% rolled (rolls>=2) -> split stoploss
            _make_item(
                "eff-res-split-6",
                gear="Armor",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=6,
                main_type="Defense",
                main_val=150,
                substats=[
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                    {"type": "DefensePercent", "value": 7, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 14, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 14, "rolls": 2},
                ],
            ),
            # 85 Epic +0 with 1 flat stat, other 3 synergized, ES >= 28 -> pass
            _make_item(
                "one-flat-pass",
                gear="Weapon",
                set_name="ReversalSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "Health", "value": 180, "rolls": 1},
                ],
            ),
            # 85 Epic +0 with 2 flat stats and no speed -> stop-loss
            _make_item(
                "two-flat-stop",
                gear="Weapon",
                set_name="RiposteSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "Health", "value": 190, "rolls": 1},
                    {"type": "Attack", "value": 45, "rolls": 1},
                ],
            ),
        ]
        report = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        normal_ids = {x["id"] for x in report["enhance_normal_top"]}
        stop_by_id = {x["id"]: x for x in report["enhance_stoploss_top"]}

        self.assertIn("torrent-hp-ring", stop_by_id)
        self.assertNotIn("torrent-hp-ring", normal_ids)
        self.assertIn("fervor-res-ring", stop_by_id)
        self.assertNotIn("fervor-res-ring", normal_ids)

        self.assertIn("spd-boots-eff-res-0", normal_ids)
        self.assertNotIn("spd-boots-eff-res-0", stop_by_id)

        self.assertIn("eff-res-split-6", stop_by_id)
        self.assertEqual(stop_by_id["eff-res-split-6"]["stoploss_type"], "命抗双向分叉")

        self.assertIn("one-flat-pass", normal_ids)
        self.assertIn("two-flat-stop", stop_by_id)

    def test_evaluator_k1_k8_gates_and_reforge_low_gs_filter(self) -> None:
        items = [
            # K3 low-ES trash (+9 ES=48 < 56 yellow) with HP%=18% -> MUST NOT trigger K3
            _make_item(
                "k3-low-es-trash",
                gear="Helmet",
                set_name="HealthSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Health",
                main_val=1800,
                substats=[
                    {"type": "HealthPercent", "value": 18, "rolls": 3},
                    {"type": "AttackPercent", "value": 4, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 4, "rolls": 1},
                    {"type": "Attack", "value": 50, "rolls": 2},
                ],
            ),
            # K3 incompatible set/main (RageSet Atk% ring, +9 ES=57 >= 56, HP%=18%) -> MUST NOT trigger K3
            _make_item(
                "k3-bad-set-main",
                gear="Ring",
                set_name="RageSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="AttackPercent",
                main_val=40,
                substats=[
                    {"type": "HealthPercent", "value": 18, "rolls": 3},
                    {"type": "CriticalHitChancePercent", "value": 6, "rolls": 2},
                    {"type": "CriticalHitDamagePercent", "value": 6, "rolls": 1},
                    {"type": "DefensePercent", "value": 5, "rolls": 1},
                ],
            ),
            # Valid K3 (HealthSet Helmet, +9 ES=57 >= 56 yellow, HP%=18% >= 16%) -> triggers K3
            _make_item(
                "k3-valid",
                gear="Helmet",
                set_name="HealthSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Health",
                main_val=1800,
                substats=[
                    {"type": "HealthPercent", "value": 18, "rolls": 3},
                    {"type": "DefensePercent", "value": 10, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 6, "rolls": 1},
                    {"type": "AttackPercent", "value": 6, "rolls": 1},
                ],
            ),
            # Valid K8 single-stat extreme (Atk%=29% >= 28%) even with low ES (< 67 yellow at +12) -> saved by K8
            _make_item(
                "k8-extreme-atk",
                gear="Weapon",
                set_name="AttackSet",
                rank="Epic",
                level=85,
                enhance=12,
                substats=[
                    {"type": "AttackPercent", "value": 29, "rolls": 4},
                    {"type": "EffectResistancePercent", "value": 4, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 4, "rolls": 1},
                    {"type": "Health", "value": 200, "rolls": 2},
                ],
            ),
            # Lv85+15 low GS (GS=46, spd=6) -> filtered out of reforge_top
            _make_item(
                "reforge-low-gs-skip",
                gear="Weapon",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=15,
                substats=[
                    {"type": "Speed", "value": 6, "rolls": 2},
                    {"type": "AttackPercent", "value": 14, "rolls": 3},
                    {"type": "HealthPercent", "value": 12, "rolls": 2},
                    {"type": "DefensePercent", "value": 8, "rolls": 2},
                ],
            ),
            # Lv85+15 low GS (GS=48) BUT speed=14 (>=13) -> kept in reforge_top
            _make_item(
                "reforge-low-gs-high-spd",
                gear="Helmet",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=15,
                main_type="Health",
                main_val=2700,
                substats=[
                    {"type": "Speed", "value": 14, "rolls": 4},
                    {"type": "AttackPercent", "value": 8, "rolls": 2},
                    {"type": "HealthPercent", "value": 8, "rolls": 2},
                    {"type": "DefensePercent", "value": 4, "rolls": 1},
                ],
            ),
        ]
        report = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        normal_by_id = {x["id"]: x for x in report["enhance_normal_top"]}
        stop_ids = {x["id"] for x in report["enhance_stoploss_top"]}
        reforge_ids = {x["id"] for x in report["reforge_top"]}

        self.assertIn("k3-low-es-trash", stop_ids)
        self.assertNotIn("k3-low-es-trash", normal_by_id)

        # k3-bad-set-main is in yellow zone (57) but must NOT trigger K3
        self.assertIn("k3-bad-set-main", normal_by_id)
        self.assertIsNone(normal_by_id["k3-bad-set-main"]["k_rule"])

        self.assertIn("k3-valid", normal_by_id)
        self.assertEqual(normal_by_id["k3-valid"]["k_rule"], "K3")

        self.assertIn("k8-extreme-atk", normal_by_id)
        self.assertEqual(normal_by_id["k8-extreme-atk"]["k_rule"], "K8")
        self.assertNotIn("k8-extreme-atk", stop_ids)

        self.assertNotIn("reforge-low-gs-skip", reforge_ids)
        self.assertEqual(report["summary"]["reforge_filtered_low_gs"], 1)
        self.assertIn("reforge-low-gs-high-spd", reforge_ids)

    def test_storage_flag_parsing_and_herodata_staleness_warning(self) -> None:
        # 1) storage parsing: never confuse live-export hex field `s` or string "false" with storage=True
        it_s_only = augment_item({"id": "st-1", "gear": "Weapon", "set": "SpeedSet", "level": 85, "s": "storage"})
        it_str_false = augment_item({"id": "st-2", "gear": "Weapon", "set": "SpeedSet", "level": 85, "storage": "false"})
        it_true = augment_item({"id": "st-3", "gear": "Weapon", "set": "SpeedSet", "level": 85, "storage": True})
        self.assertFalse(it_s_only["storage"])
        self.assertFalse(it_str_false["storage"])
        self.assertTrue(it_true["storage"])

        # 2) herodata.json > 90 days stale warning in fribbels_status
        stale_repo_dir = self.tmp_path / "stale_repo"
        stale_data_dir = stale_repo_dir / "data"
        hero_cache = stale_data_dir / "cache" / "herodata.json"
        hero_cache.parent.mkdir(parents=True, exist_ok=True)
        hero_cache.write_text('{"Adventurer Ras": {"rarity": 3}}', encoding="utf-8")
        old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=120)).timestamp()
        os.utime(hero_cache, (old_ts, old_ts))

        stale_cfg = RuntimeConfig.from_env(repo_dir=stale_repo_dir, saves_dir=self.tmp_path)
        stale_catalog = GameCatalog(stale_data_dir)
        stale_service = FribbelsService(stale_cfg, catalog=stale_catalog, backend=self.fake_backend)
        st = stale_service.status()
        self.assertTrue(st["catalog"]["herodata_stale"])
        self.assertGreaterEqual(st["catalog"]["herodata_age_days"], 119)
        self.assertIn("New Moon Luna", st["catalog"]["missing_heroes"])
        self.assertTrue(any("超过 90 天" in w for w in st["catalog"]["warnings"]))
        self.assertTrue(any("未收录的新英雄" in w for w in st["catalog"]["warnings"]))

    def test_sync_upstream_categories_and_no_fetch_check(self) -> None:
        cats = categorize_upstream_files(
            [
                "data/cache/herodata.json",
                "data/cache/artifactdata.json",
                "data/locales/zh/translation.json",
                "data/cachedimages/c2066_s.png",
                "backend/src/main/java/com/fribbels/Main.java",
                "app/js/lib/api.js",
            ]
        )
        self.assertTrue(cats["hero_data_updated"])
        self.assertTrue(cats["artifact_data_updated"])
        self.assertEqual(len(cats["locale_updates"]), 1)
        self.assertEqual(cats["cached_images_count"], 1)
        self.assertEqual(len(cats["backend_updates"]), 1)
        self.assertEqual(len(cats["frontend_updates"]), 1)

        # Real local git --no-fetch check against current repo
        info = check_upstream(fetch=False, repo_dir=ROOT_DIR)
        self.assertEqual(info["upstream_ref"], "upstream/main")
        self.assertIn(info["conflict_risk"], ("none", "overlap"))
        self.assertIn("data_updates", info)

    def test_cli_routing_and_live_export_detection(self) -> None:
        self.assertTrue(is_live_export_payload({"heroes": [{"id": 123, "name": "Ras"}], "items": [], "inventory": []}))
        self.assertFalse(
            is_live_export_payload(
                {"heroes": [{"id": "uuid-1", "name": "Ras", "equipment": {}}], "items": [{"id": "1", "augmentedStats": {}}]}
            )
        )

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = cli_main(["heroes", "--query", "新月露娜"], service=self.service)
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["matched_count"], 1)
        self.assertEqual(parsed["heroes"][0]["name_zh"], "新月露娜")

    def test_max_permutations_guardrail_and_recent_saves(self) -> None:
        # Recent saves discovery
        s1 = self.tmp_path / "2026-12-07-live-export.json"
        s1.write_text('{"heroes":[],"items":[]}', encoding="utf-8")
        st = self.service.status(auto_start=False)
        self.assertTrue(any(x["name"] == "2026-12-07-live-export.json" for x in st["saves"]["recent_saves"]))

        # Permutation safety guardrail triggers cleanly without invoking Java
        res = self.service.optimize(
            hero="冒险家拉斯",
            allow_equipped_items=True,
            max_permutations=1,
        )
        self.assertFalse(res["ok"])
        self.assertIn("组合空间过大", res["error"])
        self.assertGreater(res["estimated_permutations"], 1)

    def test_asar_streaming_patcher_roundtrip(self) -> None:
        import struct
        from scripts.deploy_local_app import patch_asar, read_asar_header

        # Create a minimal valid ASAR with 2 files: a.txt (keep) and js/b.js (replace)
        raw_a = b"KEEP-ME-EXACTLY-12345"
        raw_b = b"console.log('old');"
        hdr = {
            "files": {
                "a.txt": {"size": len(raw_a), "offset": "0"},
                "js": {"files": {"b.js": {"size": len(raw_b), "offset": str(len(raw_a))}}},
            }
        }
        hb = json.dumps(hdr, separators=(",", ":")).encode("utf-8")
        pad = (4 - len(hb) % 4) % 4
        phb = hb + b"\x00" * pad
        prefix = struct.pack("<IIII", 4, 8 + len(phb), 4 + len(phb), len(hb))
        asar_file = self.tmp_path / "test.asar"
        asar_file.write_bytes(prefix + phb + raw_a + raw_b)

        new_b = self.tmp_path / "new_b.js"
        new_b.write_bytes(b"global.TEST = true;\nconsole.log('new-24-sets');")
        new_c = self.tmp_path / "new_icon.png"
        new_c.write_bytes(b"\x89PNG\r\n\x1a\nFAKEICON")

        info = patch_asar(asar_file, {"js/b.js": new_b, "assets/setfervor.png": new_c})
        self.assertEqual(info["total_files"], 3)
        self.assertEqual(info["replaced_files"], 1)
        self.assertEqual(info["added_files"], 1)

        out_hdr, out_off = read_asar_header(asar_file)
        with asar_file.open("rb") as f:
            # Verify untouched file byte-for-byte
            meta_a = out_hdr["files"]["a.txt"]
            f.seek(out_off + int(meta_a["offset"]))
            self.assertEqual(f.read(int(meta_a["size"])), raw_a)
            # Verify replaced file
            meta_b = out_hdr["files"]["js"]["files"]["b.js"]
            f.seek(out_off + int(meta_b["offset"]))
            self.assertEqual(f.read(int(meta_b["size"])), new_b.read_bytes())
            # Verify added file
            meta_c = out_hdr["files"]["assets"]["files"]["setfervor.png"]
            f.seek(out_off + int(meta_c["offset"]))
            self.assertEqual(f.read(int(meta_c["size"])), new_c.read_bytes())


if __name__ == "__main__":
    unittest.main()

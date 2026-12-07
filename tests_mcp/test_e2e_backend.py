"""End-to-end integration test against real Fribbels `backend.jar`.

Strictly read-only with respect to user saves: copies the live-export JSON into
an isolated temporary directory and asserts the source file's SHA-256 and mtime
are completely unchanged after the test finishes.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from local_mcp.config import RuntimeConfig
from local_mcp.service import FribbelsService


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class TestRealBackendE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_cfg = RuntimeConfig.from_env()
        live_env = os.environ.get("FRIBBELS_E2E_LIVE_EXPORT", "").strip()
        cls.source_live_export = (
            Path(live_env).expanduser()
            if live_env
            else (cls.base_cfg.saves_dir / "2026-12-07-live-export.json")
        )

        if not cls.source_live_export.is_file():
            raise unittest.SkipTest(f"Live export sample not found: {cls.source_live_export}")
        if cls.base_cfg.java_bin is None or not cls.base_cfg.java_bin.is_file():
            raise unittest.SkipTest("Java runtime not found for real backend.jar E2E test.")
        if cls.base_cfg.backend_jar is None or not cls.base_cfg.backend_jar.is_file():
            raise unittest.SkipTest("backend.jar not found for real backend.jar E2E test.")

        cls.source_sha_before = _sha256(cls.source_live_export)
        cls.source_mtime_before = cls.source_live_export.stat().st_mtime_ns

        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.tmp_path = Path(cls.tmpdir.name)
        cls.temp_live_copy = cls.tmp_path / "live-export-copy.json"
        shutil.copy2(str(cls.source_live_export), str(cls.temp_live_copy))

        cls.cfg = RuntimeConfig.from_env(saves_dir=cls.tmp_path)
        cls.service = FribbelsService(cls.cfg)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.service.backend.stop_managed()
        finally:
            cls.tmpdir.cleanup()

        # Hard invariant: original user save file must never be touched
        sha_after = _sha256(cls.source_live_export)
        mtime_after = cls.source_live_export.stat().st_mtime_ns
        assert sha_after == cls.source_sha_before, "Original user save SHA-256 changed!"
        assert mtime_after == cls.source_mtime_before, "Original user save mtime changed!"

    def test_full_real_backend_workflow(self) -> None:
        # 1. Start / connect to real backend.jar
        st = self.service.status(auto_start=True)
        self.assertTrue(st["backend"]["running"])
        self.assertTrue(st["java"]["available"])

        # 2. Backup the temp copy
        bk = self.service.backup_save(save_path=str(self.temp_live_copy), label="e2e")
        self.assertTrue(Path(bk["backup_path"]).is_file())

        # 3. Load live-export copy into real Java backend
        loaded = self.service.load_and_merge(
            save_path=str(self.temp_live_copy),
            hero_filter="sixstar",
        )
        self.assertTrue(loaded["ok"])
        self.assertEqual(loaded["detected_format"], "live_export")
        self.assertGreater(loaded["heroes_count"], 10)
        self.assertGreater(loaded["items_count"], 100)
        self.assertTrue(loaded["conflict_check"]["ok"])

        # 4. Query heroes in Chinese
        q_heroes = self.service.query_heroes(equipped_only=True, sort_by="spd", limit=10)
        self.assertGreater(q_heroes["matched_count"], 0)
        target = q_heroes["heroes"][0]
        target_zh = target["name_zh"]
        self.assertTrue(target_zh)

        # Verify querying back by Chinese name works
        q_zh = self.service.query_heroes(query=target_zh, limit=5)
        self.assertGreaterEqual(q_zh["matched_count"], 1)
        self.assertTrue(any(h["id"] == target["id"] for h in q_zh["heroes"]))

        # 5. Query items in Chinese (速度套 + 鞋子)
        q_items = self.service.query_items(set_name="速度套", gear="鞋子", min_enhance=15, sort_by="spd", limit=10)
        self.assertGreater(q_items["matched_count"], 0)

        # 6. Run REAL native Java OptimizationRequestHandler on target hero
        # Use keep_current_items=False + allow_equipped_items=False (unequipped + hero's own items)
        # with top_percent=12 priority pruning so permutations stay well under max_permutations guardrail
        opt = self.service.optimize(
            hero=target_zh,
            predict_reforges=True,
            allow_equipped_items=False,
            allow_locked_items=True,
            min_enhance=15,
            stat_priority={"spd": 3, "hp": 1, "atk": 1, "cr": 1, "cd": 1},
            top_percent=12,
            sort_by="score",
            top_n=5,
        )
        self.assertTrue(opt["ok"], msg=f"Optimization failed: {opt}")
        self.assertGreater(opt["search_summary"]["searched"], 0)
        self.assertGreater(opt["search_summary"]["results_found"], 0)
        self.assertGreaterEqual(len(opt["builds"]), 1)
        top_build = opt["builds"][0]
        self.assertEqual(len(top_build["item_ids"]), 6)
        self.assertIn("spd", top_build["stats"])
        self.assertIn("spd", top_build["delta_vs_current"])

        # 7. Apply Top-1 build with zero-conflict validation, export to temp file, then rollback
        out_json = self.tmp_path / "e2e-applied-export.json"
        applied = self.service.apply_build(
            action="apply",
            hero=target_zh,
            item_ids=top_build["item_ids"],
            build_name="E2E测试方案",
            allow_steal=False,
            output_path=str(out_json),
        )
        self.assertTrue(applied["ok"])
        self.assertTrue(applied["conflict_check"]["ok"])
        self.assertTrue(out_json.is_file())

        rb = self.service.apply_build(action="rollback", hero=target_zh)
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["conflict_check"]["ok"])

        # 8. Enhance & reforge evaluator
        ev = self.service.eval_enhance(top_n=10)
        self.assertGreater(ev["summary"]["total_items_scanned"], 100)
        self.assertIn("enhance_normal_top", ev)
        self.assertIn("enhance_speed_top", ev)
        self.assertIn("reforge_top", ev)


if __name__ == "__main__":
    unittest.main()

"""Regression checks for release point selection and atomic progress reset."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ap_map_overlay.database import MapDatabase, _keep_sidequest_starts


class ReleaseProgressTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="atlas-progress-"))
        self.db = MapDatabase(state_file=Path(directory) / "progress.json")

    def test_task_steps_numeric_lexical_and_region_boundaries(self):
        poi = next(p for p in self.db.pois_by_area[100000] if p.group_id == "sidequest")
        rows = [
            replace(poi, id="task:A:10"), replace(poi, id="task:A:2"),
            replace(poi, id="task:B:z"), replace(poi, id="task:B:a"),
            replace(poi, id="task:A:9", area_id=101000),
            replace(poi, id="task:A:3", group_id="chest"), replace(poi, id="commission:42"),
        ]
        self.assertEqual(_keep_sidequest_starts(rows), [rows[i] for i in (1, 3, 4, 5, 6)])
        self.assertEqual(len(self.db.poi_by_id), 12239)
        self.assertEqual(sum(p.category == "photo_spot" for p in self.db.poi_by_id.values()), 0)
        self.assertEqual(sum(p.category == "sparkle_investigation" for p in self.db.poi_by_id.values()), 0)
        self.assertEqual(sum(p.category == "repair_building" for p in self.db.poi_by_id.values()), 0)
        self.assertEqual(sum(p.category == "viewpoint" for p in self.db.poi_by_id.values()), 18)
        self.assertEqual(sum(p.category == "reading" for p in self.db.poi_by_id.values()), 42)
        self.assertEqual(self.db.stats_summary()["group_counts"]["explore_misc"]["total"], 63)
        self.assertEqual(self.db.poi_by_id["worldmap_100.json:2610107"].group_id, "chest")
        self.assertEqual(self.db.poi_by_id["worldmap_100.json:2610107"].category, "chest")
        self.assertEqual([self.db.stats_summary(area)["group_counts"]["sidequest"]["total"]
                          for area in (None, 100000, 101000, 200000)], [77, 24, 36, 17])

    def test_reset_counts_records_and_invalidates_caches(self):
        db = self.db
        first, second, third = [p for p in db.pois_by_area[100000] if p.group_id == "chest"][:3]
        db.update_filters(active_groups=["chest"], hide_done=True, overlay_enabled=False)
        db.mark_done(first.id)
        db.mark_done(second.id, source="auto_minimap")
        db.mark_verified_undone(third.id)
        version = db.state_version
        self.assertEqual(db.stats_summary()["total_done"], 2)
        self.assertNotIn(first.id, {p["id"] for p in db.query_visible_pois(100000)})
        self.assertEqual(db.clear_all_progress(), 4)
        self.assertEqual(db.state_version, version + 1)
        stats = db.stats_summary()
        self.assertEqual((stats["total_done"], stats["total_verified_undone"], stats["recent_auto"]), (0, 0, []))
        visible = {p["id"]: p["status"] for p in db.query_visible_pois(100000)}
        self.assertEqual([visible[p.id] for p in (first, second, third)], ["undone"] * 3)
        self.assertEqual(db.clear_all_progress(), 0)
        self.assertEqual(db.state_version, version + 2)

    def test_failed_atomic_replace_preserves_progress_and_version(self):
        db = self.db
        first, second = list(db.poi_by_id)[:2]
        db.mark_done(first, source="auto_minimap")
        db.mark_verified_undone(second)
        stats, version = db.stats_summary(), db.state_version
        original = db.state_file.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("write failed")), self.assertRaises(OSError):
            db.clear_all_progress()
        self.assertEqual(db.state_file.read_bytes(), original)
        self.assertEqual(db.state_version, version)
        self.assertEqual(db.stats_summary(), stats)
        self.assertIn(first, db.done_map)
        self.assertIn(second, db.verified_undone)
        self.assertEqual(db.auto_history[-1]["poi_id"], first)
        self.assertFalse(list(db.state_file.parent.glob("*.tmp")))

"""Regression tests for targeted, source-verified AI resource updates."""
import unittest
from unittest.mock import patch
from tui.toolkit import ai_resource_updates as updates
from tui.toolkit.resources import Resource, plan

class AIResourceUpdatesTests(unittest.TestCase):
    def test_individual_skills_are_delegated(self):
        with patch.object(updates.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                updates.execute("skill:context-management")
            run.assert_not_called()

    def test_ponytail_updates_only_selected_marketplace(self):
        before = updates.Update("Available", "5.1.0", "5.2.0", eligible=True)
        after = updates.Update("Current", "5.2.0", "5.2.0", eligible=True)
        with patch.object(updates, "ponytail_update", side_effect=[before, after]), patch.object(updates, "ponytail_config", return_value=True), patch.object(updates.subprocess, "run") as run:
            updates.execute("ponytail")
            self.assertEqual([c.args[0] for c in run.call_args_list], [
                ["codex", "plugin", "marketplace", "upgrade", "ponytail"],
                ["codex", "plugin", "add", "ponytail@ponytail"]])

    def test_unverified_never_runs(self):
        with patch.object(updates, "ponytail_update", return_value=updates.Update()), patch.object(updates.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                updates.execute("ponytail")
            run.assert_not_called()

    def test_plan_dispatches_ponytail_update(self):
        rows = tuple(Resource(key, key, "AI", True, "Installed", update="Available", can_update=True)
                     for key in ("ponytail",))
        ops = plan("ai", rows, [r.key for r in rows])
        for row, op in zip(rows, ops):
            self.assertEqual(op.verb, "Update")
            self.assertTrue(op.command[1].endswith("/utils/ai-resource-update.sh"))
            self.assertEqual(op.command[-1], row.key)


if __name__ == "__main__":
    unittest.main()

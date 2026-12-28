"""离线验证候选文件、版本选择和发布边界，不访问 GitHub。"""

from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest

import compatibility as ci


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {
            "host_application": {"min_version": "1.3.19", "max_version": "1.4.99"},
            "sdk": {"min_version": "2.20.0", "max_version": "2.23.0"},
        }
        self.proposal = {
            "previous": "v2.3.6",
            "base": "a" * 40,
            "resume": False,
            "version": "2.3.7",
            "host_max": "1.4.99",
            "sdk_max": "2.24.0",
        }

    def test_only_raise_upper_bounds(self):
        for host, sdk, expected in (
            ("1.4.10", "2.23.0", ("1.4.99", "2.23.0")),
            ("1.4.101", "2.23.1", ("1.4.99", "2.23.1")),
            ("1.10.1", "2.22.1", ("1.10.99", "2.23.0")),
            ("2.0.0", "3.0.0", ("2.0.99", "3.0.0")),
        ):
            self.assertEqual(ci.ceilings(self.manifest, host, sdk), expected)

    def test_stable_sdk_versions_between_runs(self):
        with patch.object(ci, "command", return_value="v2.23.2\nv2.23.1\nv2.23.1-rc1\nv2.21.1"):
            self.assertEqual(ci.sdk_matrix("2.20.0", "2.23.0", "2.24.0"), ["2.20.0", "2.23.1", "2.23.2", "2.24.0"])

    def test_reject_unstable_release(self):
        for tag, prerelease in [("v2.24.0-rc1", False), ("v2.24.0", True)]:
            payload = json.dumps({"tag_name": tag, "draft": False, "prerelease": prerelease})
            with patch.object(ci, "command", return_value=payload), self.assertRaises(ValueError):
                ci.latest(ci.SDK)

    def test_unchanged_versions_skip(self):
        with (
            patch.object(ci, "read", return_value={**self.manifest, "version": "2.3.6"}),
            patch.object(ci, "latest", side_effect=["v2.3.6", "v1.4.10", "v2.23.0"]),
            patch.object(ci, "command", return_value=self.proposal["base"]),
        ):
            self.assertEqual(ci.plan(), {})

    def test_current_checkout_is_tested_without_release_actions(self):
        manifest = {
            "version": "2.3.11",
            "host_application": {"min_version": "1.5.0", "max_version": "1.5.99"},
            "sdk": {"min_version": "2.24.0", "max_version": "2.24.0"},
        }
        for event in ("push", "pull_request", "workflow_dispatch"):
            with (
                self.subTest(event=event),
                patch.object(ci, "plan", return_value={}) as plan,
                patch.object(ci, "read", return_value=manifest),
                patch.object(ci, "latest", return_value="v1.5.0"),
                patch.object(ci, "check"),
                patch.object(ci, "command", return_value="a" * 40) as command,
            ):
                result = ci.event_plan(event)
                self.assertEqual(plan.call_count, int(event == "workflow_dispatch"))
                self.assertTrue(result["verify_only"])
                self.assertEqual(result["sdks"], ["2.24.0"])
                self.assertEqual(result["hosts"]["include"], [{"version": "1.5.0", "sdk": "2.24.0", "commit": "a" * 40}])
                command.reset_mock()
                ci.prepare(result)
                command.assert_called_once_with("git", "rev-parse", "HEAD")
                with self.assertRaisesRegex(ValueError, "只读"):
                    ci.publish(result)

    def test_current_checkout_never_changes_bounds_to_follow_newer_host(self):
        with (
            patch.object(ci, "read", return_value={**self.manifest, "version": "2.3.6"}),
            patch.object(ci, "command", return_value="a" * 40),
            patch.object(ci, "latest", side_effect=["v1.4.11", "v1.5.0"]),
        ):
            for expected in ("1.4.11", "1.3.19"):
                result = ci.event_plan("push")
                self.assertEqual(result["sdks"], ["2.20.0", "2.23.0"])
                self.assertEqual([row["version"] for row in result["hosts"]["include"]], ["1.3.19", expected])

    def test_only_scheduled_and_manual_checks_plan_compatibility_patches(self):
        with patch.object(ci, "plan", side_effect=[{}, self.proposal, self.proposal]):
            self.assertEqual(ci.event_plan("schedule"), {})
            self.assertEqual(ci.event_plan("schedule"), self.proposal)
            self.assertEqual(ci.event_plan("workflow_dispatch"), self.proposal)
            with self.assertRaises(ValueError):
                ci.event_plan("pull_request_target")

    def test_plan_recovers_only_matching_tag(self):
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".github").mkdir()
            ci.STATE.write_text(json.dumps(self.proposal), encoding="utf-8")
            ci.MANIFEST.write_text(json.dumps({"version": "2.3.7"}), encoding="utf-8")
            target = "b" * 40
            with (
                patch.object(ci, "latest", return_value="v2.3.6"),
                patch.object(ci, "command", return_value=target),
                patch.object(ci, "remote", side_effect=["other", target]),
            ):
                with self.assertRaises(ValueError):
                    ci.plan()
                self.assertEqual(ci.plan(), {**self.proposal, "base": target, "resume": True})

    def test_patch_preserves_unpublished_notes_and_minimums(self):
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".github").mkdir()
            history = "## 2.3.6\n\n- 上一版说明\n"
            for pending in ("", "## 未发布\n\n### 主要功能\n\n- 新功能 [说明](docs/usage.md)\n\n### 细节与修复\n\n- 修复 #21\n\n"):
                ci.MANIFEST.write_text(json.dumps({**self.manifest, "version": "2.3.6"}), encoding="utf-8")
                ci.README.write_text("Plugin-2.3.6-x MaiBot-1.3.19%E2%80%931.4.99-x Plugin%20SDK-2.20.0%E2%80%932.23.0-x")
                ci.CHANGES.write_text("# 更新日志\n\n" + pending + history, encoding="utf-8")
                ci.update_files(self.proposal)
                manifest = ci.read(ci.MANIFEST)
                self.assertEqual(manifest["host_application"], self.manifest["host_application"])
                self.assertEqual(manifest["sdk"], {"min_version": "2.20.0", "max_version": "2.24.0"})
                self.assertIn("Plugin%20SDK-2.20.0%E2%80%932.24.0-", ci.README.read_text(encoding="utf-8"))
                body = ci.notes(self.proposal)
                self.assertIn("**Full Changelog** [v2.3.6...v2.3.7]", body)
                self.assertNotIn("上一版说明", body)
                if pending:
                    self.assertIn("- 新功能", body.split("# Fixes")[0])
                    self.assertIn("- 修复 #21", body.split("# Fixes")[1])
                    self.assertIn(f"https://github.com/{ci.PLUGIN}/blob/v2.3.7/docs/usage.md", body)

    def test_next_sdk_release_expands_single_version_badge(self):
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".github").mkdir()
            manifest = {**self.manifest, "version": "2.3.6", "sdk": {"min_version": "2.24.0", "max_version": "2.24.0"}}
            ci.MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
            ci.README.write_text("Plugin-2.3.6-x MaiBot-1.3.19%E2%80%931.4.99-x Plugin%20SDK-2.24.0-x")
            ci.CHANGES.write_text("# 更新日志\n\n## 2.3.6\n\n- 上一版说明\n", encoding="utf-8")
            self.assertEqual(ci.version_range("2.24.0", "2.24.0"), "2.24.0")
            ci.update_files({**self.proposal, "sdk_max": "2.24.1"})
            self.assertIn("Plugin%20SDK-2.24.0%E2%80%932.24.1-", ci.README.read_text(encoding="utf-8"))
            self.assertIn("**2.24.0–2.24.1**", ci.notes(self.proposal))

    def test_moved_main_or_existing_tag_stops_before_commit(self):
        for refs in (["other"], [self.proposal["base"], "existing"]):
            with (
                patch.object(ci, "prepare"),
                patch.object(ci, "latest", return_value="v2.3.6"),
                patch.object(ci, "remote", side_effect=refs),
                patch.object(ci, "notes"),
                patch.object(ci, "command") as command,
                patch.object(ci.subprocess, "run") as release,
            ):
                with self.assertRaises(ValueError):
                    ci.publish(self.proposal)
                command.assert_not_called()
                release.assert_not_called()

    def test_atomic_push_and_recovery(self):
        for resume in (False, True):
            base, target = self.proposal["base"], "b" * 40
            proposal = {**self.proposal, "base": target if resume else base, "resume": resume}
            refs = [target, target, target] if resume else [base, "", target, target]
            with (
                patch.object(ci, "prepare"),
                patch.object(ci, "latest", return_value="v2.3.6"),
                patch.object(ci, "remote", side_effect=refs),
                patch.object(ci, "notes", return_value="notes"),
                patch.object(ci, "command", return_value=target) as command,
                patch.object(ci.subprocess, "run") as release,
            ):
                ci.publish(proposal)
                pushes = [call.args for call in command.call_args_list if call.args[:2] == ("git", "push")]
                self.assertEqual(
                    pushes,
                    []
                    if resume
                    else [("git", "push", "--atomic", "origin", "HEAD:refs/heads/main", "HEAD:refs/tags/v2.3.7")],
                )
                self.assertIn("麦麦绘图 v2.3.7", release.call_args.args[0])
                self.assertIn("--verify-tag", release.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

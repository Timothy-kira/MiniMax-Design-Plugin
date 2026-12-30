"""Exercise episode cleanup through its CLI against disposable local projects."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cleanup_tools import episode_cleanup


SCRIPT = Path(__file__).parent / "skills" / "edit-from-source" / "scripts" / "episode_cleanup.py"


class EpisodeCleanupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.episode = self.root / "episode-3"
        self.episode.mkdir()
        self.project = self.episode / "edit-project.json"
        self.final = "exports/edit-A.mp4"
        self.newer = "exports/edit-B.mp4"
        self.original = "media/original.mp4"
        self.intermediate = "work/denoised.wav"
        self.kept = "work/shared-score.wav"
        self.unknown = "work/not-registered.wav"
        self.data = {
            "version": "B",
            "sources": {"camera": {"path": self.original}},
            "output": {"path": self.newer},
            "cleanup": {
                "exports": [self.final, self.newer],
                "intermediates": [self.intermediate, self.original, self.kept],
                "keep": [self.kept],
            },
        }
        for name in (self.final, self.newer, self.original, self.intermediate, self.kept, self.unknown):
            path = self.episode / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(name.encode())
        self.save()

    def save(self):
        self.project.write_text(json.dumps(self.data), encoding="utf-8")

    def invoke(self, *arguments, directory=False, project=None):
        return subprocess.run(
            [sys.executable, SCRIPT, project or (self.episode if directory else self.project), *arguments],
            capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            encoding="utf-8",
            timeout=10,
        )

    def result(self, *arguments, directory=False):
        run = self.invoke(*arguments, directory=directory)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def snapshot(self):
        return {p.relative_to(self.episode): p.read_bytes() for p in self.episode.rglob("*") if p.is_file()}

    def test_list_and_preview_show_real_choices_and_sizes_without_writing(self):
        initial = self.snapshot()
        listing = self.result(directory=True)
        self.assertEqual({f["path"] for f in listing["candidates"]}, {self.final, self.newer})
        preview = self.result("--final", self.final)
        self.assertEqual({f["path"] for f in preview["files"]}, {self.newer, self.intermediate})
        expected_bytes = sum((self.episode / path).stat().st_size for path in (self.newer, self.intermediate))
        self.assertEqual(preview["bytes"], expected_bytes)
        self.assertEqual(self.snapshot(), initial)

    def test_confirm_older_final_then_retry_after_reusing_an_intermediate_name(self):
        initial = self.snapshot()
        # A prior render has already removed one registered scratch file.
        self.data["cleanup"]["intermediates"].append("work/already-gone.wav")
        self.save()
        self.result("--final", self.final, "--apply")
        for name in (self.final, self.original, self.kept, self.unknown):
            self.assertEqual((self.episode / name).read_bytes(), initial[Path(name)])
        for name in (self.newer, self.intermediate):
            self.assertFalse((self.episode / name).exists())
        self.result("--final", self.final, "--apply")
        status = self.result()
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["final"], self.final)
        # A new render can later produce a *different* file at the same pathname.
        recreated = self.episode / self.intermediate
        recreated.write_bytes(b"rendered after episode 3 closed")
        self.invoke("--final", self.final, "--apply")
        self.assertEqual(recreated.read_bytes(), b"rendered after episode 3 closed")

    def test_apply_requires_existing_nominated_final_before_any_deletion(self):
        initial = self.snapshot()
        for args in (("--apply",), ("--final", self.unknown, "--apply")):
            with self.subTest(args=args):
                self.assertNotEqual(self.invoke(*args).returncode, 0)
                self.assertEqual(self.snapshot(), initial)
        (self.episode / self.final).unlink()
        self.assertNotEqual(self.invoke("--final", self.final, "--apply").returncode, 0)
        self.assertTrue((self.episode / self.newer).is_file())
        self.assertTrue((self.episode / self.intermediate).is_file())

    def test_files_appearing_after_preview_require_a_refresh_before_confirmed_removal(self):
        later = "work/still-rendering.wav"
        self.data["cleanup"]["intermediates"].append(later)
        self.save()
        preview = self.result("--final", self.final)
        (self.episode / later).write_bytes(b"late render result")
        before = self.snapshot()
        stale = self.invoke("--final", self.final, "--apply", "--expect-preview", preview["preview_id"])
        self.assertNotEqual(stale.returncode, 0)
        self.assertEqual(self.snapshot(), before)
        fresh = self.result("--final", self.final)
        self.assertNotEqual(fresh["preview_id"], preview["preview_id"])
        self.result("--final", self.final, "--apply", "--expect-preview", fresh["preview_id"])
        self.assertFalse((self.episode / later).exists())
        self.assertTrue((self.episode / self.final).is_file())

    def test_tool_requires_explicit_approval_and_the_reviewed_snapshot(self):
        project = str(self.project)
        preview = episode_cleanup(project, action="preview", final=self.final)
        untouched = self.snapshot()
        self.assertEqual(preview["status"], "preview")
        with self.assertRaisesRegex(ValueError, "requires user approval"):
            episode_cleanup(project, action="apply", final=self.final, preview_id=preview["preview_id"])
        with self.assertRaisesRegex(ValueError, "preview has changed"):
            episode_cleanup(project, action="apply", final=self.final, preview_id="0" * 64, confirm=True)
        self.assertEqual(self.snapshot(), untouched)

        applied = episode_cleanup(
            project, action="apply", final=self.final, preview_id=preview["preview_id"], confirm=True,
        )
        self.assertEqual({row["path"] for row in applied["removed"]}, {self.newer, self.intermediate})
        with self.assertRaisesRegex(ValueError, "preview has changed"):
            episode_cleanup(project, action="apply", final=self.final, preview_id="0" * 64, confirm=True)
        retry = episode_cleanup(project, action="apply", final=self.final, preview_id=preview["preview_id"], confirm=True)
        self.assertEqual(retry["removed"], [])
        self.assertTrue((self.episode / self.final).is_file())

    @unittest.skipUnless(os.name == "nt", "open-file removal is allowed on POSIX")
    def test_busy_work_file_leaves_cleanup_resumable(self):
        busy = self.episode / self.intermediate
        with busy.open("rb") as renderer:
            first = self.invoke("--final", self.final, "--apply")
            self.assertNotEqual(first.returncode, 0)
            self.assertEqual(renderer.read(), self.intermediate.encode())
            self.assertTrue((self.episode / self.final).is_file())
        self.result("--final", self.final, "--apply")
        self.assertFalse(busy.exists())
        self.assertFalse((self.episode / self.newer).exists())
        self.assertEqual(self.result()["status"], "completed")

    def test_legacy_output_is_selectable_but_not_disposable_implicitly(self):
        self.data.pop("cleanup")
        self.save()
        initial = self.snapshot()
        self.assertEqual({f["path"] for f in self.result()["candidates"]}, {self.newer})
        self.assertEqual(self.result("--final", self.newer)["files"], [])
        self.assertEqual(self.snapshot(), initial)

        self.data["cleanup"] = {"exports": [self.final], "intermediates": [self.intermediate]}
        self.save()
        self.result("--final", self.final, "--apply")
        self.assertEqual((self.episode / self.newer).read_bytes(), initial[Path(self.newer)])
        self.assertFalse((self.episode / self.intermediate).exists())

    def test_reject_traversal_and_directory_before_removing_any_files(self):
        external = self.root / "episode-4.wav"
        external.write_bytes(b"other episode")
        for invalid in ("../episode-4.wav", str(external), "work"):
            with self.subTest(invalid=invalid):
                self.data["cleanup"]["intermediates"] = [self.intermediate, invalid]
                self.save()
                initial = self.snapshot()
                self.assertNotEqual(self.invoke("--final", self.final, "--apply").returncode, 0)
                self.assertEqual(self.snapshot(), initial)
                self.assertEqual(external.read_bytes(), b"other episode")

    def test_other_episode_and_snapshot_inputs_survive_aliased_project_path(self):
        peer = self.root / "episode-4"
        peer.mkdir()
        (peer / "edit-project.json").write_text(json.dumps({
            "sources": {"opening": {"path": "../episode-3/" + self.newer}},
        }), encoding="utf-8")
        (self.root / "edit-series.json").write_text(json.dumps({
            "episodes": [{"project": "episode-3/edit-project.json"}, {"project": "episode-4/edit-project.json"}],
        }), encoding="utf-8")
        history = self.episode / "history"
        history.mkdir()
        (history / "edit-A.json").write_text(json.dumps({
            "sources": {"dubbing": {"path": "../" + self.intermediate}},
        }), encoding="utf-8")
        self.data["cleanup"]["snapshots"] = ["history/edit-A.json"]
        self.data["cleanup"]["intermediates"] += ["history/edit-A.json", "edit-project.json", self.unknown]
        self.save()
        initial = self.snapshot()

        run = self.invoke("--final", self.final, "--apply",
                          project=peer / ".." / "episode-3" / "edit-project.json")
        self.assertEqual(run.returncode, 0, run.stderr)
        for name in (self.final, self.newer, self.intermediate, "edit-project.json", "history/edit-A.json"):
            self.assertEqual((self.episode / name).read_bytes(), initial[Path(name)])
        self.assertFalse((self.episode / self.unknown).exists())

    def test_legacy_episode_missing_from_series_preserves_next_episodes_input(self):
        peer = self.root / "episode-4"
        peer.mkdir()
        (peer / "edit-project.json").write_text(json.dumps({
            "sources": {"opening": {"path": "../episode-3/" + self.intermediate}},
        }), encoding="utf-8")
        index = self.root / "edit-series.json"
        members = [{"project": "episode-4/edit-project.json"}]
        index.write_text(json.dumps({"episodes": members}), encoding="utf-8")
        initial = self.snapshot()

        preview = self.result("--final", self.final)
        self.assertEqual([f["path"] for f in preview["files"]], [self.newer])
        run = self.invoke("--final", self.final, "--apply", "--expect-preview", preview["preview_id"])
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("edit-series.json", run.stderr)
        self.assertEqual(self.snapshot(), initial)

        members.append({"project": "episode-3/edit-project.json"})
        index.write_text(json.dumps({"episodes": members}), encoding="utf-8")
        self.result("--final", self.final, "--apply")
        self.assertEqual((self.episode / self.intermediate).read_bytes(), initial[Path(self.intermediate)])
        self.assertFalse((self.episode / self.newer).exists())

    def test_scheduled_cleanup_preserves_all_exports_and_has_a_separate_approval(self):
        self.data["cleanup"]["intermediates"].append(self.newer)
        self.save()
        scheduled = ("--final", self.final, "--intermediates-only")
        preview = self.result(*scheduled)
        manual = self.result("--final", self.final)
        self.assertEqual(preview["scope"], "intermediates_only")
        self.assertEqual([entry["path"] for entry in preview["files"]], [self.intermediate])
        self.assertNotEqual(preview["preview_id"], manual["preview_id"])
        initial = self.snapshot()
        for args in (("--apply",), ("--apply", "--expect-preview", manual["preview_id"])):
            self.assertNotEqual(self.invoke(*scheduled, *args).returncode, 0)
            self.assertEqual(self.snapshot(), initial)

        applied = self.result(*scheduled, "--apply", "--expect-preview", preview["preview_id"])
        self.assertEqual([entry["path"] for entry in applied["removed"]], [self.intermediate])
        self.assertTrue((self.episode / ".episode-intermediates-cleanup.json").is_file())
        self.assertFalse((self.episode / ".episode-cleanup.json").exists())
        self.assertTrue((self.episode / self.final).is_file())
        self.assertTrue((self.episode / self.newer).is_file())
        retry = self.result(*scheduled, "--apply", "--expect-preview", preview["preview_id"])
        self.assertEqual(retry["removed"], [])

        # A later manual cleanup can freeze a fresh set while protecting the older selected final.
        later = "work/later.wav"
        (self.episode / later).write_bytes(b"later registered work")
        self.data["cleanup"]["intermediates"].append(later)
        self.save()
        manual = self.result("--final", self.newer, "--apply")
        self.assertEqual([entry["path"] for entry in manual["removed"]], [later])
        self.assertTrue((self.episode / self.final).is_file())
        self.assertTrue((self.episode / ".episode-cleanup.json").is_file())

    def test_indexed_scripts_assets_and_queue_are_protected(self):
        script = self.episode / "script.md"
        storyboard = self.episode / "storyboard.md"
        queue = self.episode / ".series-cleanup-queue.json"
        for path in (script, storyboard, queue):
            path.write_bytes(path.name.encode())
        self.data["cleanup"]["intermediates"] += [script.name, storyboard.name, queue.name]
        self.save()
        index = self.episode / "edit-series.json"
        index.write_text(json.dumps({"episodes": [
            {"episode": "Existing edit", "project": self.project.name},
            {"episode": "Writing only", "script": script.name, "files": {"storyboard": [str(storyboard)]}},
        ]}), encoding="utf-8")
        planned = self.result("--final", self.final, "--intermediates-only")
        applied = self.result("--final", self.final, "--intermediates-only", "--apply",
                              "--expect-preview", planned["preview_id"])
        self.assertEqual([entry["path"] for entry in applied["removed"]], [self.intermediate])
        for path in (script, storyboard, queue, index):
            self.assertTrue(path.is_file())

    def test_explicit_nonancestor_index_protects_external_project_files(self):
        index_dir = self.root / "series-catalogue"
        index_dir.mkdir()
        index = index_dir / "edit-series.json"
        index.write_text(json.dumps({"episodes": [
            {"project": str(self.project)},
            {"episode": "Following script", "files": {"audio": ["../episode-3/" + self.intermediate]}},
        ]}), encoding="utf-8")
        scheduled = ("--final", self.final, "--intermediates-only")
        ancestor_plan = self.result(*scheduled)
        explicit_plan = self.result(*scheduled, "--series-index", str(index))
        self.assertNotEqual(ancestor_plan["preview_id"], explicit_plan["preview_id"])
        self.assertEqual(explicit_plan["files"], [])
        apply = ("--series-index", str(index), "--apply", "--expect-preview", explicit_plan["preview_id"])
        self.result(*scheduled, *apply)
        self.assertTrue((self.episode / self.intermediate).is_file())
        self.assertTrue((self.episode / self.newer).is_file())
        unrelated_dir = self.root / "another-catalogue"
        unrelated_dir.mkdir()
        unrelated = unrelated_dir / index.name
        unrelated.write_bytes(index.read_bytes())
        wrong_series = self.invoke(*scheduled, "--series-index", str(unrelated), "--apply",
                                   "--expect-preview", explicit_plan["preview_id"])
        self.assertNotEqual(wrong_series.returncode, 0)
        self.assertIn("different series index", wrong_series.stderr)

    def test_invalid_index_file_categories_stop_before_deletion(self):
        index = self.root / "edit-series.json"
        index.write_text(json.dumps({"episodes": [
            {"project": str(self.project)}, {"episode": "Bad registration", "files": {"script": "story.md"}},
        ]}), encoding="utf-8")
        initial = self.snapshot()
        run = self.invoke("--final", self.final, "--apply")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("must be an array of paths", run.stderr)
        self.assertEqual(self.snapshot(), initial)

    def test_indexed_working_projects_protect_inputs_without_registering_cleanup(self):
        peer = self.root / "working-edit"
        peer.mkdir()
        peer_project = peer / "edit-project.json"
        peer_project.write_text(json.dumps({
            "sources": {"shared": {"path": "../episode-3/" + self.intermediate}},
            "output": {"path": "final.mp4"},
        }), encoding="utf-8")
        (peer / "final.mp4").write_bytes(b"peer draft")
        (self.root / "edit-series.json").write_text(json.dumps({"episodes": [
            {"project": str(self.project)}, {"episode": "Working edit", "files": {"project": [str(peer_project)]}},
        ]}), encoding="utf-8")
        planned = self.result("--final", self.final, "--intermediates-only")
        self.assertEqual(planned["files"], [])
        self.result("--final", self.final, "--intermediates-only", "--apply", "--expect-preview", planned["preview_id"])
        self.assertTrue((self.episode / self.intermediate).is_file())

        unregistered = self.invoke("--final", "final.mp4", "--apply", project=peer_project)
        self.assertNotEqual(unregistered.returncode, 0)
        self.assertIn("before applying cleanup", unregistered.stderr)

    def test_directory_alias_does_not_follow_links_into_another_episode(self):
        target = self.root / "episode-4"
        target.mkdir()
        source = target / "scene.wav"
        source.write_bytes(b"other episode source")
        link = self.episode / "linked"
        if os.name == "nt":
            # Windows junctions exercise directory reparse handling without symlink privileges.
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        self.data["cleanup"]["intermediates"].append("linked/scene.wav")
        self.save()
        self.assertNotEqual(self.invoke("--final", self.final, "--apply").returncode, 0)
        self.assertEqual(source.read_bytes(), b"other episode source")
        self.assertTrue((self.episode / self.intermediate).is_file())
        self.assertTrue((self.episode / self.newer).is_file())

    def test_external_output_can_be_final_but_never_a_deletion_target(self):
        final = self.root / "final.mp4"
        unrelated = self.root / "unrelated.mp4"
        final.write_bytes(b"published cut")
        unrelated.write_bytes(b"unrelated cut")
        self.data["output"]["path"] = str(final)
        self.save()
        self.assertNotEqual(self.invoke("--final", str(unrelated), "--apply").returncode, 0)
        self.assertTrue((self.episode / self.intermediate).is_file())
        preview = self.result("--final", str(final))
        candidates = {Path(f["path"]) for f in preview["files"]}
        self.assertNotIn(final, candidates)
        self.assertNotIn(unrelated, candidates)
        self.result("--final", str(final), "--apply")
        self.assertFalse((self.episode / self.intermediate).exists())
        self.assertEqual(final.read_bytes(), b"published cut")
        self.assertEqual(unrelated.read_bytes(), b"unrelated cut")

    def test_peer_confirmed_external_final_protected_after_peer_changes_its_output(self):
        peer = self.root / "episode-4"
        peer.mkdir()
        peer_project = peer / "edit-project.json"
        relative = "../episode-3/" + self.newer
        peer_doc = {"sources": {}, "output": {"path": relative}}
        peer_project.write_text(json.dumps(peer_doc), encoding="utf-8")
        series = {"episodes": [{"project": "episode-3/edit-project.json"},
                               {"project": "episode-4/edit-project.json"}]}
        (self.root / "edit-series.json").write_text(json.dumps(series), encoding="utf-8")
        run = self.invoke("--final", relative, "--apply", project=peer_project)
        self.assertEqual(run.returncode, 0, run.stderr)
        peer_doc["output"]["path"] = "later-cut.mp4"
        peer_project.write_text(json.dumps(peer_doc), encoding="utf-8")
        self.result("--final", self.final, "--apply")
        self.assertEqual((self.episode / self.newer).read_bytes(), self.newer.encode())
        self.assertFalse((self.episode / self.intermediate).exists())


if __name__ == "__main__":
    unittest.main()

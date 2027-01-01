"""Regression checks for the release archive updater and installed host overlays."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import install_hosts as installers


class HostInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.release = self.root / "unpacked-release"
        self.previous = self.root / "previous-release"
        self.marketplace = self.root / "marketplace"
        self.cache = self.home / ".codex"
        self.storage = self.root / "state"
        self.patches = (
            patch.object(Path, "home", return_value=self.home),
            patch.dict(installers.os.environ, {"LOCALAPPDATA": str(self.storage), "CODEX_HOME": str(self.cache)}),
        )
        for context in self.patches:
            context.start()
            self.addCleanup(context.stop)
        self.write_release(self.release, "0.1.46")
        self.write_release(self.previous, "0.1.45")
        self.targets = (
            self.marketplace / installers.PLUGIN,
            self.home / ".gemini/config/plugins/minimax-design",
            self.home / ".minimax/plugins/minimax-design",
        )
        for target in self.targets:
            shutil.copytree(self.previous / installers.PLUGIN, target)
        self.args = SimpleNamespace(previous=[self.previous], parallel_launcher=None, dry_run=False)

    def write_release(self, root, version):
        plugin = root / installers.PLUGIN
        for name in installers.MANIFESTS:
            path = plugin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"name": "minimax-design", "version": version}), encoding="utf-8")
        for name in installers.CORE_FILES:
            (plugin / name).write_text(f"RELEASE = '{version}'\n", encoding="utf-8")
        source = {"mcpServers": {"minimax-design-compute": {"command": "uvw"}}}
        (plugin / ".mcp.json").write_text(json.dumps(source), encoding="utf-8")
        (plugin / "mcp_config.json").write_text("{}", encoding="utf-8")

    def snapshot_tree(self, directory):
        return {
            path.relative_to(directory).as_posix(): path.read_bytes()
            for path in sorted(directory.rglob("*")) if path.is_file()
        }

    def deploy(self, activate, **options):
        output = StringIO()
        with redirect_stdout(output):
            installers.deploy(self.release, self.marketplace, "uvw", self.args, activate, **options)
        return json.loads(output.getvalue())

    def write_doubao_release(self, root, prompt):
        plugin = root / installers.PLUGIN
        entry = plugin / "studio_server.py"
        entry.write_text("CONNECTOR = 'minimax-design'\n", encoding="utf-8")
        skill = plugin / "skills/camera-movement/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(prompt, encoding="utf-8")
        return skill.parent

    def test_doubao_dry_run_prepares_receipt_without_writing(self):
        skills = self.home / "豆包 profile" / ".user_skills"
        skills.mkdir(parents=True)
        self.write_doubao_release(self.release, "Camera directions\n")
        self.args.dry_run = True

        plan = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=skills, doubao_only=True)

        self.assertFalse(plan["codex_registration"])
        self.assertEqual(set(plan["changed_files"]), {"Doubao Work", "Doubao Work skills"})
        self.assertEqual(plan["changed_files"]["Doubao Work skills"], 1)
        self.assertEqual(plan["doubao_work"]["skills_dir"], str(skills.resolve()))
        self.assertEqual(list(skills.iterdir()), [])
        self.assertFalse(self.storage.exists())

    def test_doubao_only_installs_stable_connectors_and_managed_skills(self):
        skills = self.home / "豆包 profile" / ".user_skills"
        self.write_doubao_release(self.release, "Camera directions\n")
        personal = skills / "private-skill/SKILL.md"
        personal.parent.mkdir(parents=True)
        personal.write_bytes(b"private skill\n")
        local = skills / "camera-movement/notes.md"
        local.parent.mkdir(parents=True)
        local.write_bytes(b"private notes\n")
        prior = [installers.read_package(target) for target in self.targets]

        result = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=skills, doubao_only=True)

        state = self.storage / "MiniMaxDesign/installer"
        connectors = {entry["name"]: entry for entry in result["doubao_work"]["connectors"]}
        self.assertEqual(set(connectors), {"minimax-design", "minimax-design-compute"})
        for name, entrypoint in (("minimax-design", "studio_server.py"),
                                 ("minimax-design-compute", "server.py")):
            with self.subTest(connector=name):
                entry = connectors[name]
                self.assertEqual(Path(entry["command"]), Path(sys.executable).resolve())
                self.assertTrue(Path(entry["command"]).is_file())
                self.assertEqual(entry["args"], ["-B", str(state / "doubao-work" / entrypoint)])
                self.assertTrue(Path(entry["args"][1]).is_file())
                self.assertEqual(entry["env"]["PYTHONIOENCODING"], "utf-8")
                self.assertNotIn("RELAX_AGENT_HOST", entry["env"])
        self.assertEqual(connectors["minimax-design-compute"]["env"]["MINIMAX_DESIGN_LOCAL_NOTIFICATIONS"], "1")
        self.assertEqual(json.loads((state / "doubao-work-connectors.json").read_bytes()), result["doubao_work"])
        self.assertEqual((state / "doubao-skills.txt").read_text(encoding="utf-8").strip(), str(skills.resolve()))
        self.assertEqual((skills / "camera-movement/SKILL.md").read_text(encoding="utf-8"), "Camera directions\n")
        self.assertEqual(personal.read_bytes(), b"private skill\n")
        self.assertEqual(local.read_bytes(), b"private notes\n")
        self.assertEqual([installers.read_package(target) for target in self.targets], prior)

    def test_all_host_update_reuses_registered_doubao_profile(self):
        skills = self.home / "豆包 profile" / ".user_skills"
        skills.mkdir(parents=True)
        old_skill = self.write_doubao_release(self.release, "Camera directions v1\n")
        (old_skill / "obsolete.md").write_bytes(b"old managed file\n")
        initial = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=skills, doubao_only=True)
        local = skills / "camera-movement/notes.md"
        local.write_bytes(b"private notes\n")
        self.release = self.root / "next-release"
        self.write_release(self.release, "0.1.47")
        next_skill = self.write_doubao_release(self.release, "Camera directions v2\n")
        (next_skill / "example.md").write_bytes(b"new managed file\n")
        activations = []

        update = self.deploy(lambda path, existing: activations.append((path, existing)))

        self.assertEqual(activations, [(self.marketplace, self.marketplace)])
        self.assertEqual(update["doubao_work"]["skills_dir"], initial["doubao_work"]["skills_dir"])
        self.assertEqual(update["doubao_work"]["connectors"], initial["doubao_work"]["connectors"])
        self.assertTrue(update["doubao_work"]["plugin_zip"].endswith("minimax-design-doubao-plugin-v0.1.47.zip"))
        self.assertTrue(Path(update["doubao_work"]["plugin_zip"]).is_file())
        self.assertNotEqual(update["doubao_work"]["plugin_zip_sha256"], initial["doubao_work"]["plugin_zip_sha256"])
        self.assertEqual((skills / "camera-movement/SKILL.md").read_text(encoding="utf-8"), "Camera directions v2\n")
        self.assertEqual((skills / "camera-movement/example.md").read_bytes(), b"new managed file\n")
        self.assertFalse((skills / "camera-movement/obsolete.md").exists())
        self.assertEqual(local.read_bytes(), b"private notes\n")
        for target in self.targets:
            self.assertEqual(installers.version(installers.read_package(target)), "0.1.47")

    def test_unpacked_release_updates_existing_marketplace_and_keeps_host_config(self):
        local = b'{"command": "private launch path"}\n'
        configuration = self.targets[1] / "mcp_config.json"
        configuration.write_bytes(local)
        (self.release / installers.PLUGIN / "mcp_config.json").write_text('{"new": true}', encoding="utf-8")
        calls = []

        def activate(path, existing):
            calls.append((path, existing))
            target = self.cache / "plugins/cache/minimax-design-local/minimax-design/0.1.46"
            shutil.copytree(path / installers.PLUGIN, target)

        self.args.dry_run = True
        cold = self.deploy(activate)
        self.assertGreater(cold["changed_files"]["Antigravity"], 0)
        self.assertEqual(calls, [])
        self.assertFalse(self.storage.exists())
        self.args.dry_run = False
        updated = self.deploy(activate)
        self.assertTrue(updated["codex_registration"])
        self.assertEqual(calls, [(self.marketplace, self.marketplace)])
        self.assertEqual(configuration.read_bytes(), local)
        for target in self.targets:
            self.assertEqual(installers.version(installers.read_package(target)), "0.1.46")
        self.assertTrue((self.storage / "MiniMaxDesign/installer/releases/0.1.46.zip").exists())

        installed = {"installed": [{"pluginId": "minimax-design@minimax-design-local",
                                   "enabled": True, "version": "0.1.46"}]}
        self.args.previous = []
        with patch.object(subprocess, "check_output", return_value=json.dumps(installed)):
            warm = self.deploy(activate)
        self.assertFalse(warm["codex_registration"])
        self.assertEqual(set(warm["changed_files"].values()), {0})
        self.assertEqual(len(calls), 1)

    def test_repacked_baseline_adopts_same_text_with_different_line_endings(self):
        name = "skills/camera-movement/references/shot.md"
        release = self.release / installers.PLUGIN / name
        release.parent.mkdir(parents=True)
        release.write_bytes(b"# Shot\n")
        already_installed = self.targets[1] / name
        already_installed.parent.mkdir(parents=True)
        already_installed.write_bytes(b"# Shot\r\n")

        self.deploy(lambda *_: None)

        self.assertEqual(already_installed.read_bytes(), b"# Shot\r\n")
        self.assertEqual((self.targets[2] / name).read_bytes(), b"# Shot\n")

    def test_missing_saved_doubao_profile_does_not_block_other_hosts(self):
        preference = self.storage / "MiniMaxDesign/installer/doubao-skills.txt"
        missing = self.home / "removed-profile/.user_skills"
        preference.parent.mkdir(parents=True)
        preference.write_text(str(missing) + "\n", encoding="utf-8")
        receipt = self.deploy(lambda *_: None)
        self.assertEqual(receipt["doubao_work"], {"status": "skills_directory_missing",
                                                  "skills_dir": str(missing)})
        self.assertEqual(receipt["version"], "0.1.46")
        for target in self.targets:
            self.assertEqual(installers.version(installers.read_package(target)), "0.1.46")
        self.assertEqual(preference.read_text(encoding="utf-8").strip(), str(missing))

    def test_release_skill_removal_preserves_local_skill_list_edits(self):
        name = ".minimax-plugin/plugin.json"
        base_skills = ["skills/copy/SKILL.md", "skills/star-entrance/SKILL.md", "skills/camera-movement/SKILL.md"]
        local_skills = ["skills/local/SKILL.md", base_skills[0], base_skills[2]]
        for path, skills in (
            (self.previous / installers.PLUGIN / name, base_skills),
            (self.release / installers.PLUGIN / name, base_skills[1:]),
            *((target / name, local_skills) for target in self.targets),
        ):
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["skills"] = skills
            path.write_text(json.dumps(manifest), encoding="utf-8")

        self.deploy(lambda *_: None)
        for target in self.targets:
            manifest = json.loads((target / name).read_text(encoding="utf-8"))
            self.assertEqual(manifest["skills"], ["skills/local/SKILL.md", base_skills[2]])
            self.assertEqual(manifest["version"], "0.1.46")

    def test_appended_release_skills_preserve_host_selection(self):
        name = ".minimax-plugin/plugin.json"
        def manifest(skills):
            return json.dumps({"skills": skills}).encode()

        merged = installers.merge_host_file(
            name, manifest(["star", "camera"]), manifest(["star", "camera", "fight", "audio"]),
            manifest(["local", "camera", "audio"]),
        )
        self.assertEqual(json.loads(merged)["skills"], ["local", "camera", "audio", "fight"])

    def test_failed_codex_registration_rolls_back_three_hosts(self):
        prior = [installers.read_package(target) for target in self.targets]

        def activate(path, existing):
            raise subprocess.CalledProcessError(1, ["codex", "plugin", "add"])

        with self.assertRaises(subprocess.CalledProcessError):
            self.deploy(activate)
        self.assertEqual([installers.read_package(target) for target in self.targets], prior)

    def test_host_update_reports_dependency_checks_after_design_installation(self):
        hosts = dict(zip(("codex", "antigravity", "minimax"), self.targets))
        observed = []

        def setup_dependency(host):
            running = installers.version(installers.read_package(hosts[host]))
            observed.append((host, running))
            return {"state": "needs_install"}

        self.args.dry_run = True
        plan = self.deploy(lambda *_: self.fail("dry run registered Codex"), setup_dependency=setup_dependency)
        self.assertEqual(observed, [(host, "0.1.45") for host in hosts])
        self.assertEqual(set(plan["relax_dependency"]), {"Codex", "Antigravity", "MiniMax Code"})
        observed.clear()
        self.args.dry_run = False
        self.deploy(lambda *_: None, setup_dependency=setup_dependency)
        self.assertEqual(observed, [(host, "0.1.46") for host in hosts])

    def test_runtime_only_host_preserves_omitted_tests_when_the_release_updates_them(self):
        name = "test_feature.py"
        (self.previous / installers.PLUGIN / name).write_text("old", encoding="utf-8")
        (self.release / installers.PLUGIN / name).write_text("new", encoding="utf-8")
        (self.targets[0] / name).write_text("old", encoding="utf-8")
        self.deploy(lambda *_: None)
        self.assertEqual((self.targets[0] / name).read_text(encoding="utf-8"), "new")
        self.assertFalse((self.targets[1] / name).exists())

    def test_same_version_detects_missing_runtime_payload(self):
        corrupt = self.targets[1] / "managed_cli.py"
        corrupt.unlink()
        self.release = self.previous
        with self.assertRaisesRegex(ValueError, "Installed code differs.*managed_cli.py"):
            self.deploy(lambda path, existing: self.fail("installation unexpectedly started"))

    def test_parallel_launcher_pin_includes_untracked_host_files_and_ignores_stale_approval(self):
        plugin = self.targets[1]
        cache = plugin / "__pycache__/local.pyc"
        cache.parent.mkdir()
        cache.write_bytes(b"local compiled file")
        launcher = self.root / "launcher.cmd"
        contents = installers.read_package(plugin, include_cache=True)
        original_digest = installers.parallel_digest(contents)
        original = b"set MINIMAX_DESIGN_PARALLEL_READS_DIGEST=" + original_digest
        runtime = plugin / "managed_cli.py"
        change = installers.Change(runtime, runtime.read_bytes(), b"updated runtime")
        pin, expected = installers.plan_parallel_pin((launcher, plugin, original), [change])
        self.assertNotEqual(expected, original_digest)
        self.assertTrue(pin.after.endswith(expected))
        runtime.write_bytes(change.after)
        self.assertEqual(expected, installers.parallel_digest(installers.read_package(plugin, include_cache=True)))
        with self.assertRaisesRegex(ValueError, "approved digest"):
            installers.plan_parallel_pin((launcher, plugin, original), [])

    def test_doubao_profile_switch_adopts_stale_managed_skills_and_updates_entry_skill(self):
        user_data = self.home / "Doubao/User Data"
        user_data.mkdir(parents=True)
        (user_data / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        profile6_skills = user_data / "Profile 6/.doubao/agent_mode/workspace/.user_skills"
        default_skills = user_data / "Default/.doubao/agent_mode/workspace/.user_skills"
        profile6_skills.mkdir(parents=True)
        default_skills.mkdir(parents=True)
        self.write_doubao_release(
            self.release,
            "---\nname: camera-movement\ndescription: v2\n---\nNew camera skill\n",
        )
        entry_source = self.release / "integrations/doubao/minimax-design/SKILL.md"
        entry_source.parent.mkdir(parents=True)
        entry_source.write_text("---\nname: minimax-design\n---\nUpdated entry\n", encoding="utf-8")

        stale = default_skills / "camera-movement/SKILL.md"
        stale.parent.mkdir(parents=True)
        stale.write_text("---\nname: camera-movement\ndescription: v1\n---\nOld camera skill\n", encoding="utf-8")
        notes = default_skills / "camera-movement/notes.md"
        notes.write_text("personal note\n", encoding="utf-8")
        personal = default_skills / "gemma4-custom/SKILL.md"
        personal.parent.mkdir(parents=True)
        personal.write_text("keep me\n", encoding="utf-8")
        entry_target = default_skills / "minimax-design/SKILL.md"
        entry_target.parent.mkdir(parents=True)
        entry_target.write_text("---\nname: minimax-design\n---\nOld entry\n", encoding="utf-8")

        wrong = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=profile6_skills, doubao_only=True)
        self.assertIn("Default", wrong["doubao_work"]["active_profile_warning"])
        self.assertIn("Profile 6", wrong["doubao_work"]["active_profile_warning"])

        fixed = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=default_skills, doubao_only=True)
        self.assertNotIn("active_profile_warning", fixed["doubao_work"])
        self.assertEqual(stale.read_text(encoding="utf-8"),
                         "---\nname: camera-movement\ndescription: v2\n---\nNew camera skill\n")
        self.assertEqual(entry_target.read_text(encoding="utf-8"),
                         "---\nname: minimax-design\n---\nUpdated entry\n")
        self.assertEqual(notes.read_text(encoding="utf-8"), "personal note\n")
        self.assertEqual(personal.read_text(encoding="utf-8"), "keep me\n")

    def test_doubao_plugin_zip_mode_installs_without_skills_dir_and_updates_on_all_hosts(self):
        self.write_doubao_release(
            self.release,
            "---\nname: camera-movement\ndescription: Camera v1\n---\nCamera instructions v1\n",
        )
        prior = [installers.read_package(target) for target in self.targets]
        user_data = self.storage / "Doubao/User Data"
        ws = user_data / "Default/.doubao/agent_mode/workspace"
        user_skills = ws / ".user_skills"
        personal = user_skills / "private-skill/SKILL.md"
        personal.parent.mkdir(parents=True)
        personal.write_text("---\nname: private-skill\n---\nkeep me\n", encoding="utf-8")
        (user_data / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        user_skills_before = self.snapshot_tree(user_skills)

        result = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=None, doubao_only=True)

        state = self.storage / "MiniMaxDesign/installer"
        dw = result["doubao_work"]
        self.assertEqual(dw["mode"], "plugin_zip")
        self.assertNotIn("skills_dir", dw)
        self.assertEqual(self.snapshot_tree(user_skills), user_skills_before)
        self.assertFalse((user_skills / "camera-movement").exists())
        self.assertEqual(dw["doubao_cloud_skill_log"]["status"], "no_log_dir")
        zip_v1 = Path(dw["plugin_zip"])
        self.assertTrue(zip_v1.is_file())
        self.assertEqual(zip_v1.name, "minimax-design-doubao-plugin-v0.1.46.zip")
        self.assertEqual((state / "doubao-work.txt").read_text(encoding="utf-8").strip(), "plugin-zip")
        self.assertEqual(json.loads((state / "doubao-work-connectors.json").read_bytes()), dw)
        self.assertEqual([installers.read_package(target) for target in self.targets], prior)

        from doubao_plugin_zip import validate_doubao_plugin_zip_bytes

        summary_v1 = validate_doubao_plugin_zip_bytes(zip_v1.read_bytes())
        self.assertEqual(summary_v1["skills"], ["camera-movement"])
        self.assertEqual(summary_v1["sha256"], dw["plugin_zip_sha256"])

        self.release = self.root / "next-release"
        self.write_release(self.release, "0.1.47")
        self.write_doubao_release(
            self.release,
            "---\nname: camera-movement\ndescription: Camera v2\n---\nCamera instructions v2\n",
        )
        update = self.deploy(lambda *_: None)
        dw2 = update["doubao_work"]
        self.assertEqual(dw2["mode"], "plugin_zip")
        zip_v2 = Path(dw2["plugin_zip"])
        self.assertTrue(zip_v2.is_file())
        self.assertEqual(zip_v2.name, "minimax-design-doubao-plugin-v0.1.47.zip")
        self.assertNotEqual(dw2["plugin_zip_sha256"], dw["plugin_zip_sha256"])
        self.assertEqual(self.snapshot_tree(user_skills), user_skills_before)

    def test_repo_doubao_plugin_zip_builds_with_all_skills_and_512_icon(self):
        from doubao_plugin_zip import build_doubao_plugin_zip_bytes, validate_doubao_plugin_zip_bytes

        repo_root = Path(__file__).resolve().parent
        payload = build_doubao_plugin_zip_bytes(repo_root, require_icon=True)
        summary = validate_doubao_plugin_zip_bytes(payload)
        self.assertIn("minimax-design", summary["skills"])
        self.assertIn("studio-vault", summary["skills"])
        self.assertGreaterEqual(len(summary["skills"]), 15)
        self.assertNotIn(b"C:\\Users\\", payload)

    def test_restores_missing_declared_skill_on_upgrade_and_same_version_and_prunes_empty_dirs(self):
        skill_md = "skills/star-entrance/SKILL.md"
        skill_ref = "skills/star-entrance/references/shot-breakdown.md"
        for root in (self.previous, self.release):
            plugin = root / installers.PLUGIN
            (plugin / skill_md).parent.mkdir(parents=True, exist_ok=True)
            (plugin / skill_md).write_text("---\nname: star-entrance\ndescription: Entrance shots.\n---\n", encoding="utf-8")
            (plugin / skill_ref).parent.mkdir(parents=True, exist_ok=True)
            (plugin / skill_ref).write_text("# Breakdown\n", encoding="utf-8")
            mm_path = plugin / ".minimax-plugin/plugin.json"
            mm = json.loads(mm_path.read_text(encoding="utf-8"))
            mm["skills"] = [skill_md]
            mm_path.write_text(json.dumps(mm), encoding="utf-8")
        # Simulate MiniMax Code / Antigravity host missing star-entrance and holding stale empty dirs.
        for target in self.targets:
            mm_path = target / ".minimax-plugin/plugin.json"
            mm = json.loads(mm_path.read_text(encoding="utf-8"))
            mm["skills"] = [skill_md]
            mm_path.write_text(json.dumps(mm), encoding="utf-8")
        stale_empty = self.targets[2] / "skills/copy/agents"
        stale_empty.mkdir(parents=True, exist_ok=True)
        stale_ag = self.targets[2] / ".antigravity-plugin"
        stale_ag.mkdir(parents=True, exist_ok=True)

        # Upgrade pass restores missing unchanged declared skill and prunes stale empty dirs.
        receipt = self.deploy(lambda *_: None)
        for target in self.targets:
            self.assertTrue((target / skill_md).is_file())
            self.assertTrue((target / skill_ref).is_file())
        self.assertFalse((self.targets[2] / "skills/copy").exists())
        self.assertFalse(stale_ag.exists())
        self.assertIn("MiniMax Code", receipt.get("pruned_empty_dirs", {}))

        # Same-version re-run also self-heals a deleted declared skill.
        shutil.rmtree(self.targets[2] / "skills/star-entrance")
        self.args.previous = []
        same_ver = self.deploy(lambda *_: None)
        self.assertEqual(same_ver["changed_files"]["MiniMax Code"], 2)
        self.assertTrue((self.targets[2] / skill_md).is_file())
        self.assertTrue((self.targets[2] / skill_ref).is_file())

    def test_doubao_plugin_zip_mode_retires_conflicting_user_skills_and_flags_stale_plugin(self):
        user_data = self.storage / "Doubao/User Data"
        ws = user_data / "Default/.doubao/agent_mode/workspace"
        user_skills = ws / ".user_skills"
        stale_plugin = ws / "plugins/495579668738"
        user_data.mkdir(parents=True)
        (user_data / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        self.write_doubao_release(
            self.release,
            "---\nname: camera-movement\ndescription: Camera v2\n---\nNew camera skill v2\n",
        )
        dcl = self.release / installers.PLUGIN / "skills/design-character-lookup/SKILL.md"
        dcl.parent.mkdir(parents=True, exist_ok=True)
        dcl.write_text("---\nname: design-character-lookup\ndescription: v2\n---\nFrom zero workflow\n", encoding="utf-8")
        entry_source = self.release / "integrations/doubao/minimax-design/SKILL.md"
        entry_source.parent.mkdir(parents=True, exist_ok=True)
        entry_source.write_text("---\nname: minimax-design\ndescription: Entry v2\n---\nUpdated entry v2\n", encoding="utf-8")

        # Legacy doubao-skills.txt + duplicate .user_skills folders that previously caused
        # Doubao Desktop to upload standalone cloud skills and fail 'Update Personal Plugin'
        # with 'Error: skill name already exists'.
        installer_state = self.storage / "MiniMaxDesign/installer"
        installer_state.mkdir(parents=True, exist_ok=True)
        (installer_state / "doubao-skills.txt").write_text(str(user_skills) + "\n", encoding="utf-8")
        old_cam = user_skills / "camera-movement/SKILL.md"
        old_cam.parent.mkdir(parents=True, exist_ok=True)
        old_cam.write_text("---\nname: camera-movement\ndescription: Old\n---\nOld camera\n", encoding="utf-8")
        old_entry = user_skills / "minimax-design/SKILL.md"
        old_entry.parent.mkdir(parents=True, exist_ok=True)
        old_entry.write_text("---\nname: minimax-design\ndescription: Old\n---\nOld entry\n", encoding="utf-8")
        # A managed skill with a custom user file ('notes.md') and an unrelated user skill ('gemma4-custom')
        # must NEVER be deleted.
        custom_dcl = user_skills / "design-character-lookup/SKILL.md"
        custom_dcl.parent.mkdir(parents=True, exist_ok=True)
        custom_dcl.write_text("---\nname: design-character-lookup\ndescription: Old\n---\nOld dcl\n", encoding="utf-8")
        (user_skills / "design-character-lookup/notes.md").write_text("keep my note\n", encoding="utf-8")
        personal = user_skills / "gemma4-custom/SKILL.md"
        personal.parent.mkdir(parents=True, exist_ok=True)
        personal.write_text("---\nname: gemma4-custom\n---\nkeep me\n", encoding="utf-8")

        # Stale cloud-imported personal plugin in plugins/495579668738 missing design-character-lookup
        (stale_plugin / "skills/camera-movement").mkdir(parents=True, exist_ok=True)
        (stale_plugin / "plugin.json").write_text(json.dumps({"name": "minimax-design"}), encoding="utf-8")
        (stale_plugin / "skills/camera-movement/SKILL.md").write_text("stale\n", encoding="utf-8")

        result = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=None, doubao_only=True)
        dw = result["doubao_work"]
        self.assertEqual(dw["mode"], "plugin_zip")
        self.assertNotIn("skills_dir", dw)
        self.assertFalse((installer_state / "doubao-skills.txt").exists())
        self.assertFalse((user_skills / "camera-movement").exists())
        self.assertFalse((user_skills / "minimax-design").exists())
        self.assertTrue(personal.is_file())
        self.assertTrue((user_skills / "design-character-lookup/notes.md").is_file())
        self.assertEqual(len(dw["retired_conflicting_user_skills"]), 2)
        self.assertEqual(len(dw["preserved_custom_user_skills"]), 1)
        stale_list = dw["stale_installed_plugins"]
        self.assertEqual(len(stale_list), 1)
        self.assertEqual(stale_list[0]["plugin_id"], "495579668738")
        self.assertIn("design-character-lookup", stale_list[0]["missing_skills"])
        self.assertIn("minimax-design-doubao-plugin-v0.1.46.zip", stale_list[0]["action_required"])
        self.assertIn("skill name already exists", stale_list[0]["action_required"])

    def test_doubao_reappeared_user_skills_are_reported_without_deletion(self):
        user_data = self.storage / "Doubao/User Data"
        ws = user_data / "Default/.doubao/agent_mode/workspace"
        user_skills = ws / ".user_skills"
        user_data.mkdir(parents=True)
        (user_data / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        self.write_doubao_release(
            self.release,
            "---\nname: camera-movement\ndescription: Camera v2\n---\nNew camera skill v2\n",
        )
        entry_source = self.release / "integrations/doubao/minimax-design/SKILL.md"
        entry_source.parent.mkdir(parents=True, exist_ok=True)
        entry_source.write_text("---\nname: minimax-design\ndescription: Entry\n---\nEntry v2\n", encoding="utf-8")
        plugin_dir = ws / "plugins/495579668738"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(json.dumps({"name": "minimax-design"}), encoding="utf-8")
        old_cam = user_skills / "camera-movement/SKILL.md"
        old_cam.parent.mkdir(parents=True)
        old_cam.write_text("---\nname: camera-movement\ndescription: Old\n---\nOld camera\n", encoding="utf-8")
        installer_state = self.storage / "MiniMaxDesign/installer"
        installer_state.mkdir(parents=True, exist_ok=True)
        (installer_state / "doubao-skills.txt").write_text(str(user_skills) + "\n", encoding="utf-8")

        first = self.deploy(lambda *_: self.fail("registered Codex"), doubao_only=True)
        dw1 = first["doubao_work"]
        self.assertEqual(dw1["mode"], "plugin_zip")
        self.assertFalse((user_skills / "camera-movement").exists())
        self.assertEqual(len(dw1["retired_conflicting_user_skills"]), 1)
        self.assertNotIn("retired_conflicting_user_skills_reappeared", dw1)
        self.assertEqual(json.loads((installer_state / "doubao-work-connectors.json").read_bytes()), dw1)

        # Cloud re-download simulation: Doubao Desktop restores the duplicate folder after retirement.
        revived = user_skills / "camera-movement/SKILL.md"
        revived.parent.mkdir(parents=True)
        revived.write_text("---\nname: camera-movement\ndescription: Cloud\n---\nCloud copy\n", encoding="utf-8")
        before = self.snapshot_tree(user_skills)

        second = self.deploy(lambda *_: self.fail("registered Codex"), doubao_only=True)
        dw2 = second["doubao_work"]
        self.assertNotIn("retired_conflicting_user_skills", dw2)
        self.assertEqual(
            dw2["retired_conflicting_user_skills_reappeared"],
            [str(user_skills / "camera-movement")],
        )
        self.assertEqual(self.snapshot_tree(user_skills), before)
        self.assertTrue((user_skills / "camera-movement/SKILL.md").is_file())
        self.assertIn(".user_skills", dw2["retired_conflicting_user_skills_warning"])
        self.assertIn("不需要在", dw2["retired_conflicting_user_skills_warning"])
        self.assertIn("我的技能", dw2["retired_conflicting_user_skills_warning"])
        self.assertEqual(json.loads((installer_state / "doubao-work-connectors.json").read_bytes()), dw2)
        # Without a duplicate-skill error in the log no skill is reported as a cloud duplicate.
        self.assertEqual(dw2["doubao_cloud_duplicate_skills"], [])
        self.assertEqual(dw2["doubao_cloud_skill_log"]["status"], "no_log_dir")

        # Repeated installs stay idempotent and never delete the re-downloaded copy.
        third = self.deploy(lambda *_: self.fail("registered Codex"), doubao_only=True)
        self.assertEqual(self.snapshot_tree(user_skills), before)
        self.assertEqual(
            third["doubao_work"]["retired_conflicting_user_skills_reappeared"],
            [str(user_skills / "camera-movement")],
        )

    def test_doubao_plugin_zip_mode_keeps_the_installed_plugin_skill_copies(self):
        user_data = self.storage / "Doubao/User Data"
        ws = user_data / "Default/.doubao/agent_mode/workspace"
        user_skills = ws / ".user_skills"
        plugin_dir = ws / "plugins/495579668738"
        user_data.mkdir(parents=True)
        (user_data / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        self.write_doubao_release(
            self.release,
            "---\nname: camera-movement\ndescription: Camera v2\n---\nNew camera skill v2\n",
        )
        entry_source = self.release / "integrations/doubao/minimax-design/SKILL.md"
        entry_source.parent.mkdir(parents=True, exist_ok=True)
        entry_source.write_text("---\nname: minimax-design\ndescription: Entry\n---\nEntry v2\n", encoding="utf-8")

        # Doubao Desktop materialises the personal plugin's skills into .user_skills.
        (plugin_dir / "skills/camera-movement").mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(json.dumps({"name": "minimax-design"}), encoding="utf-8")
        plugin_copy = plugin_dir / "skills/camera-movement/SKILL.md"
        plugin_copy.write_text(
            "---\nname: camera-movement\ndescription: Camera v2\n---\nNew camera skill v2\n", encoding="utf-8"
        )
        materialised = user_skills / "camera-movement/SKILL.md"
        materialised.parent.mkdir(parents=True)
        materialised.write_bytes(plugin_copy.read_bytes())
        # A leftover copy that differs from the installed plugin is still retired.
        stale = user_skills / "minimax-design/SKILL.md"
        stale.parent.mkdir(parents=True)
        stale.write_text("---\nname: minimax-design\ndescription: Old\n---\nOld entry\n", encoding="utf-8")

        result = self.deploy(lambda *_: self.fail("registered Codex"), doubao_skills=None, doubao_only=True)
        dw = result["doubao_work"]
        self.assertTrue(materialised.is_file())
        self.assertFalse(stale.exists())
        kept = {item["skill"] for item in dw["kept_plugin_skill_copies"]}
        self.assertEqual(kept, {"camera-movement"})
        self.assertEqual(
            [Path(path).name for path in dw["retired_conflicting_user_skills"]],
            ["minimax-design"],
        )

    def test_doubao_cloud_log_probe_reports_scopes_ids_and_handles_missing_dir(self):
        names = ["minimax-design", "camera-movement", "studio-vault"]
        empty = installers.probe_doubao_cloud_duplicate_skills(names)
        self.assertEqual(empty["status"], "no_log_dir")
        self.assertIn("not found", empty["reason"])
        self.assertEqual(empty["file_api_code_623010003"], 0)
        self.assertEqual(empty["cloud_skill_ids"], [])
        for scope in empty["scopes"].values():
            self.assertTrue(all(value == 0 for value in scope["counts"].values()))

        user_data = self.storage / "Doubao/User Data"
        log_dir = user_data / "sdk_storage/log"
        log_dir.mkdir(parents=True)
        no_files = installers.probe_doubao_cloud_duplicate_skills(names)
        self.assertEqual(no_files["status"], "no_log_files")
        self.assertIn("No saman_", no_files["reason"])

        lines = [
            "[1:2:1231/150000.000:INFO:agent_workspace] IsUserRemoteSkillLocallyDirty: USER remote skill hash changed on disk, workspace_hash=ABC, skill=camera-movement, id=488990216450",
            "[1:2:1231/150000.001:INFO:agent_workspace] IsUserRemoteSkillLocallyDirty: USER remote skill hash changed on disk, workspace_hash=ABC, skill=camera-movement, id=488990216450",
            "[1:2:1231/150000.002:INFO:agent_workspace] IsUserRemoteSkillLocallyDirty: Trust unchanged installed USER skill baseline, workspace_hash=ABC, skill=camera-movement",
            "[1:2:1231/150000.003:INFO:agent_workspace] IsUserRemoteSkillLocallyDirty: USER remote skill hash changed on disk, workspace_hash=ABC, skill=minimax-design, id=490002442498",
            "[1:2:1231/150000.004:INFO:agent_workspace] StartUserSkillUpload: Prepare USER skill upload snapshot, workspace_hash=ABC, skill=camera-movement, install_id=uuid",
            "[1:2:1231/150000.005:WARNING:agent_workspace] OnUserSkillSaveDone: USER skill external save failed, workspace_hash=ABC, skill=camera-movement, install_id=uuid, api_code=623010003, error=API_ERROR",
            "[1:2:1231/150000.006:INFO:agent_workspace] OnUserSkillSaveDone: Schedule USER skill save retry, workspace_hash=ABC, skill_name=camera-movement, install_id=uuid, retry_count=1, action=save",
            "[1:2:1231/150000.007:INFO:agent_workspace] OnUserSkillSaveDone: Enter USER skill save retry cooldown, workspace_hash=ABC, skill_name=camera-movement, install_id=uuid, retry_count=3, action=save",
            "[1:2:1231/150000.008:INFO:agent_workspace] OnUserSkillUploadPrepared: Skip USER skill save during retry cooldown, workspace_hash=ABC, skill_name=camera-movement, install_id=uuid, retry_count=3, action=save",
            "[1:2:1231/150000.009:WARNING:agent_workspace] OnUserSkillSaveDone: USER skill external save failed, workspace_hash=ABC, skill=studio-vault, install_id=uuid, api_code=623010003, error=API_ERROR",
            "[1:2:1231/150000.010:INFO:other] mention minimax-design but no sync message",
            "[1:2:1231/150000.011:WARNING:other] api_code=623010003 unrelated component",
            "[1:2:1231/150000.012:INFO:agent_workspace] IsUserRemoteSkillLocallyDirty: USER remote skill hash changed on disk, workspace_hash=ABC, skill=personal-skill, id=111",
        ]
        (log_dir / "saman_2026.1231.3.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (log_dir / "saman_frontend_2026.1231.0.log").write_text("api_code=623010003 minimax-design\n", encoding="utf-8")
        (log_dir / "saman_crashpad_handler_2026.1231.log").write_text("api_code=623010003\n", encoding="utf-8")

        report = installers.probe_doubao_cloud_duplicate_skills(names)
        self.assertEqual(report["status"], "ok")
        self.assertEqual([Path(path).name for path in report["log_files"]], ["saman_2026.1231.3.log"])
        self.assertEqual(report["file_api_code_623010003"], 3)
        minimax_counts = report["scopes"]["minimax-design"]["counts"]
        self.assertEqual(minimax_counts["dirty_hash_changed"], 1)
        self.assertEqual(minimax_counts["start_user_skill_upload"], 0)
        self.assertEqual(minimax_counts["external_save_failed"], 0)
        self.assertEqual(minimax_counts["api_code_623010003"], 0)
        plugin_counts = report["scopes"]["plugin_skills"]["counts"]
        self.assertEqual(plugin_counts["dirty_hash_changed"], 3)
        self.assertEqual(plugin_counts["start_user_skill_upload"], 1)
        self.assertEqual(plugin_counts["external_save_failed"], 2)
        self.assertEqual(plugin_counts["schedule_retry"], 1)
        self.assertEqual(plugin_counts["enter_cooldown"], 1)
        self.assertEqual(plugin_counts["skip_during_cooldown"], 1)
        self.assertEqual(plugin_counts["api_code_623010003"], 2)
        # Only skills seen on a line that reports the duplicate-skill error count as duplicates.
        self.assertEqual(
            report["cloud_skill_ids"],
            [
                {"skill": "camera-movement", "cloud_id": None},
                {"skill": "studio-vault", "cloud_id": None},
            ],
        )
        # A bare skill=... registry entry is not duplicate evidence.
        self.assertNotIn("minimax-design", [entry["skill"] for entry in report["cloud_skill_ids"]])

        missing = installers.probe_doubao_cloud_duplicate_skills(names, files=[log_dir / "nope.log"])
        self.assertEqual(missing["status"], "scan_failed")
        self.assertEqual(len(missing["unreadable_files"]), 1)

    def test_verify_doubao_skills_subcommand_is_read_only_and_reports_json(self):
        repo_root = Path(__file__).resolve().parent
        user_data = self.storage / "Doubao/User Data"
        ws = user_data / "Default/.doubao/agent_mode/workspace"
        user_skills = ws / ".user_skills"
        log_dir = user_data / "sdk_storage/log"
        user_data.mkdir(parents=True)
        (user_data / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        dup = user_skills / "camera-movement/SKILL.md"
        dup.parent.mkdir(parents=True)
        dup.write_text("---\nname: camera-movement\n---\nUser copy\n", encoding="utf-8")
        personal = user_skills / "my-private/SKILL.md"
        personal.parent.mkdir(parents=True)
        personal.write_text("---\nname: my-private\n---\nkeep\n", encoding="utf-8")
        plugin_dir = ws / "plugins/123"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(json.dumps({"name": "minimax-design"}), encoding="utf-8")
        log_dir.mkdir(parents=True)
        (log_dir / "saman_2026.1231.3.log").write_text(
            "[1:2:1231/150000.000:INFO:agent_workspace] IsUserRemoteSkillLocallyDirty: USER remote skill hash changed on disk, workspace_hash=ABC, skill=camera-movement, id=488990216450\n"
            "[1:2:1231/150000.001:WARNING:agent_workspace] OnUserSkillSaveDone: USER skill external save failed, workspace_hash=ABC, skill=camera-movement, install_id=uuid, api_code=623010003, error=API_ERROR\n",
            encoding="utf-8",
        )
        before = self.snapshot_tree(self.storage)
        env = {**os.environ, "LOCALAPPDATA": str(self.storage), "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(
            [sys.executable, "-B", str(repo_root / "install.py"), "--verify-doubao-skills"],
            capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(repo_root), timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["read_only"])
        self.assertIn("camera-movement", report["skill_names"])
        self.assertEqual(report["active_workspace"], str(ws))
        self.assertEqual(report["local_conflicting_user_skills"], [str(user_skills / "camera-movement")])
        self.assertEqual(report["retired_conflicting_user_skills_reappeared"], [])
        self.assertEqual(len(report["workspaces"]), 1)
        info = report["workspaces"][0]
        self.assertTrue(info["active"])
        self.assertTrue(info["has_personal_plugin"])
        self.assertEqual(info["user_skills_entries"], ["camera-movement", "my-private"])
        self.assertEqual(info["plugin_named_skills"][0]["skill"], "camera-movement")
        self.assertEqual(info["plugin_named_skills"][0]["classification"], "pure_managed")
        counts = report["cloud_skill_log"]["scopes"]["plugin_skills"]["counts"]
        self.assertEqual(counts["dirty_hash_changed"], 1)
        self.assertEqual(counts["external_save_failed"], 1)
        self.assertEqual(report["cloud_skill_log"]["file_api_code_623010003"], 1)
        entries = {entry["skill"]: entry for entry in report["cloud_duplicate_skills"]}
        self.assertIsNone(entries["camera-movement"]["cloud_id"])
        self.assertNotIn("minimax-design", entries)
        self.assertIn("我的技能", entries["camera-movement"]["action_required"])
        self.assertEqual(self.snapshot_tree(self.storage), before)

        help_proc = subprocess.run(
            [sys.executable, "-B", str(repo_root / "install.py"), "--help"],
            capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(repo_root), timeout=60,
        )
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("--verify-doubao-skills", help_proc.stdout)

    def test_repo_package_passes_minimax_v1_validation(self):
        repo_root = Path(__file__).resolve().parent
        files = installers.read_package(repo_root / installers.PLUGIN)
        errors = installers.validate_minimax_v1_package(files, root_name="minimax-design")
        self.assertEqual(errors, [])


_REAL_DOUBAO_LOG_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "Doubao/User Data/sdk_storage/log"


class DoubaoCloudLogRealFileTests(unittest.TestCase):
    @unittest.skipUnless(
        (_REAL_DOUBAO_LOG_DIR / "saman_2026.1231.3.log").is_file(),
        "real Doubao log saman_2026.1231.3.log is not present",
    )
    def test_real_1231_3_log_counts(self):
        repo_root = Path(__file__).resolve().parent
        names = installers.doubao_plugin_skill_names(installers.read_package(repo_root / installers.PLUGIN))
        report = installers.probe_doubao_cloud_duplicate_skills(
            names, files=[_REAL_DOUBAO_LOG_DIR / "saman_2026.1231.3.log"]
        )
        self.assertEqual(report["status"], "ok")
        counts = report["scopes"]["minimax-design"]["counts"]
        self.assertEqual(counts["dirty_hash_changed"], 874)
        self.assertEqual(counts["start_user_skill_upload"], 874)
        self.assertEqual(counts["external_save_failed"], 272)
        self.assertEqual(counts["schedule_retry"], 204)
        self.assertEqual(counts["enter_cooldown"], 68)
        self.assertEqual(counts["skip_during_cooldown"], 602)
        self.assertEqual(report["file_api_code_623010003"], 2040)
        # 15 of the release skills are named on a line that carries the duplicate-skill error.
        self.assertEqual(len(report["cloud_skill_ids"]), 15)
        self.assertTrue(all(entry["skill"] in names for entry in report["cloud_skill_ids"]))

    @unittest.skipUnless(
        (_REAL_DOUBAO_LOG_DIR / "saman_2026.1231.4.log").is_file(),
        "real Doubao log saman_2026.1231.4.log is not present",
    )
    def test_real_1231_4_log_api_code_count(self):
        repo_root = Path(__file__).resolve().parent
        names = installers.doubao_plugin_skill_names(installers.read_package(repo_root / installers.PLUGIN))
        report = installers.probe_doubao_cloud_duplicate_skills(
            names, files=[_REAL_DOUBAO_LOG_DIR / "saman_2026.1231.4.log"]
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["file_api_code_623010003"], 556)


if __name__ == "__main__":
    unittest.main()

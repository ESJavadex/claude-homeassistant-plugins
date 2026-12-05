"""Tests for hooks/validate_ha_yaml.py, fed the same JSON Claude Code sends on stdin."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
HOOK = PLUGIN / "hooks" / "validate_ha_yaml.py"


def run_hook(event, env_root=True):
    env = dict(os.environ)
    if env_root:
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN)
    out = subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(event), capture_output=True, text=True, env=env
    )
    return out.returncode, out.stdout.strip(), out.stderr.strip()


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "configuration.yaml").write_text("default_config:\n")

    def tearDown(self):
        self.tmp.cleanup()

    def event(self, name, tool="Edit"):
        return {
            "hook_event_name": "PostToolUse",
            "tool_name": tool,
            "cwd": str(self.root),
            "tool_input": {"file_path": str(self.root / name), "old_string": "a", "new_string": "b"},
            "tool_response": {"filePath": str(self.root / name)},
        }

    def write(self, name, text):
        (self.root / name).write_text(text)

    def test_valid_file_is_silent(self):
        self.write("automations.yaml", "- id: a\n  triggers:\n    - trigger: state\n      entity_id: sun.sun\n  actions: []\n")
        code, out, err = run_hook(self.event("automations.yaml"))
        self.assertEqual((code, out), (0, ""))

    def test_rule_error_is_advice_not_a_block(self):
        # Removed syntax is reported as context; only a broken file blocks.
        self.write("configuration.yaml", "sensor:\n  - platform: template\n    sensors: {}\n")
        code, out, _ = run_hook(self.event("configuration.yaml", tool="Write"))
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertNotIn("decision", payload)
        ctx = payload["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Will not work", ctx)
        self.assertIn("Legacy template sensor", ctx)
        self.assertIn("ha core check", ctx)

    def test_duplicate_keys_and_tabs_block(self):
        self.write("scripts.yaml", "a:\n  sequence: []\na:\n  sequence: []\n")
        self.assertEqual(json.loads(run_hook(self.event("scripts.yaml"))[1])["decision"], "block")
        self.write("scripts.yaml", "a:\n\tsequence: []\n")
        self.assertEqual(json.loads(run_hook(self.event("scripts.yaml"))[1])["decision"], "block")

    def test_rules_are_gated_on_installed_version(self):
        # A 2026.11 rule on a 2026.10 install: heads-up, not an error.
        (self.root / ".HA_VERSION").write_text("2026.10.4")
        self.write("scripts.yaml", (
            "t:\n  fields:\n    d:\n      selector:\n        target:\n          device:\n"
            "            integration: hue\n  sequence: []\n"
        ))
        payload = json.loads(run_hook(self.event("scripts.yaml"))[1])
        self.assertNotIn("decision", payload)
        ctx = payload["hookSpecificOutput"]["additionalContext"]
        self.assertIn("2026.10.4", ctx)
        self.assertIn("changes in a newer release", ctx)
        self.assertNotIn("Will not work", ctx)
        # Same file on 2026.11: now it does not work.
        (self.root / ".HA_VERSION").write_text("2026.11.0")
        ctx = json.loads(run_hook(self.event("scripts.yaml"))[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Will not work", ctx)

    def test_newer_ha_than_rules_is_said(self):
        (self.root / ".HA_VERSION").write_text("2027.3.1")
        self.write("configuration.yaml", "http:\n  server_port: 8123\n")
        ctx = json.loads(run_hook(self.event("configuration.yaml"))[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("up to 2026.11", ctx)

    def test_missing_pyyaml_is_reported_not_silent(self):
        # `python3 -S` hides site-packages, like a venv made without
        # --system-site-packages; HA_PLUGIN_REEXEC=1 disables the fallback.
        self.write("scripts.yaml", "a: [1, 2\n")
        env = dict(os.environ, CLAUDE_PLUGIN_ROOT=str(PLUGIN), HA_PLUGIN_REEXEC="1")
        out = subprocess.run([sys.executable, "-S", str(HOOK)], input=json.dumps(self.event("scripts.yaml")),
                             capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0)
        ctx = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("was skipped", ctx)

    def test_venv_without_pyyaml_falls_back_to_its_base_python(self):
        # The real case: a venv without --system-site-packages ahead in PATH.
        # Its python is a symlink to the base interpreter, which has PyYAML.
        venv = self.root / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        vpy = venv / "bin" / "python3"
        probe = subprocess.run([str(vpy), "-c", "import yaml"], capture_output=True)
        if probe.returncode == 0:
            self.skipTest("this venv sees PyYAML")
        self.write("scripts.yaml", "a: [1, 2\n")
        env = dict(os.environ, CLAUDE_PLUGIN_ROOT=str(PLUGIN), HA_PLUGIN_PYTHON=sys.executable)
        env.pop("HA_PLUGIN_REEXEC", None)
        out = subprocess.run([str(vpy), str(HOOK)], input=json.dumps(self.event("scripts.yaml")),
                             capture_output=True, text=True, env=env)
        self.assertEqual(json.loads(out.stdout)["decision"], "block", out.stdout + out.stderr)


    def test_syntax_error_blocks(self):
        self.write("scripts.yaml", "a: [1, 2\n")
        code, out, _ = run_hook(self.event("scripts.yaml"))
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_warning_becomes_context(self):
        self.write("configuration.yaml", "http:\n  server_port: 8123\n")
        code, out, _ = run_hook(self.event("configuration.yaml"))
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("http", ctx)

    def test_info_only_is_silent(self):
        self.write("automations.yaml", "- id: a\n  trigger:\n    - platform: state\n      entity_id: sun.sun\n  action:\n    - service: light.turn_on\n")
        code, out, _ = run_hook(self.event("automations.yaml"))
        self.assertEqual((code, out), (0, ""))

    def test_non_yaml_and_bad_input_are_ignored(self):
        self.assertEqual(run_hook({"tool_input": {"file_path": "/tmp/x.py"}})[:2], (0, ""))
        out = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_works_without_plugin_root_env(self):
        self.write("scripts.yaml", "a: [1, 2\n")
        code, out, _ = run_hook(self.event("scripts.yaml"), env_root=False)
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_dashboard_gets_dashboard_rules(self):
        self.write("ui-lovelace.yaml", (
            "views:\n  - title: Home\n    type: sections\n    sections:\n      - type: grid\n        cards:\n"
            "          - type: button\n            entity: light.sofa\n            tap_action:\n"
            "              action: call-service\n              service: light.toggle\n"
        ))
        code, out, _ = run_hook(self.event("ui-lovelace.yaml"))
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("call-service", ctx)

    def test_card_snippet_gets_dashboard_rules_not_automation_errors(self):
        self.write("sound_card.yaml", (
            "type: vertical-stack\ncards:\n  - type: button\n    entity: script.x\n    tap_action:\n"
            "      action: call-service\n      service: script.x\n"
        ))
        code, out, _ = run_hook(self.event("sound_card.yaml"))
        payload = json.loads(out)
        self.assertNotIn("decision", payload)
        self.assertIn("call-service", payload["hookSpecificOutput"]["additionalContext"])

    def test_esphome_template_sensor_is_not_flagged(self):
        (self.root / "esphome").mkdir()
        self.write("esphome/node.yaml", "esphome:\n  name: n\nsensor:\n  - platform: template\n    lambda: !lambda return 1;\n")
        code, out, _ = run_hook(self.event("esphome/node.yaml"))
        self.assertEqual((code, out), (0, ""))

    def copilot_patch_event(self, patch):
        # Copilot CLI's apply_patch counts as Edit; tool_input is the patch text
        return {"hook_event_name": "PostToolUse", "tool_name": "Edit", "cwd": str(self.root),
                "tool_input": patch, "tool_result": {"result_type": "success", "text_result_for_llm": "ok"}}

    def test_copilot_patch_checks_every_yaml_file_it_writes(self):
        self.write("scripts.yaml", "a: [1, 2\n")
        self.write("automations.yaml", "- id: a\n  triggers: []\n  actions: []\n")
        self.write("notes.md", "a: [1, 2\n")
        patch = ("*** Begin Patch\n*** Add File: scripts.yaml\n+a: [1, 2\n"
                 f"*** Update File: {self.root / 'automations.yaml'}\n@@\n- old\n+ new\n"
                 "*** Add File: notes.md\n+a: [1, 2\n*** Delete File: gone.yaml\n*** End Patch\n")
        code, out, _ = run_hook(self.copilot_patch_event(patch))
        payload = json.loads(out)
        self.assertEqual((code, payload["decision"]), (0, "block"))
        self.assertIn("scripts.yaml is broken", payload["reason"])
        self.assertNotIn("automations.yaml", payload["reason"])
        self.assertNotIn("notes.md", payload["reason"])

    def test_copilot_patch_move_checks_the_new_name(self):
        self.write("new.yaml", "a:\n\tsequence: []\n")
        patch = "*** Begin Patch\n*** Update File: old.yaml\n*** Move to: new.yaml\n@@\n-x\n+y\n*** End Patch\n"
        self.assertEqual(json.loads(run_hook(self.copilot_patch_event(patch))[1])["decision"], "block")

    def test_copilot_patch_without_yaml_is_ignored(self):
        patch = "*** Begin Patch\n*** Add File: main.py\n+print(1)\n*** End Patch\n"
        self.assertEqual(run_hook(self.copilot_patch_event(patch))[:2], (0, ""))


if __name__ == "__main__":
    unittest.main()

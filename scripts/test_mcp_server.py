"""Offline unit tests for ai/mcp_server.py.

Run with:
    python -B scripts/test_mcp_server.py
    python -m unittest scripts/test_mcp_server.py
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
AI_DIR = ROOT / "ai"
if str(AI_DIR) not in sys.path:
    sys.path.insert(0, str(AI_DIR))

import mcp_server


class McpSchemaAndValidationTests(unittest.TestCase):
    def test_visible_filters_hidden_developer_groups(self):
        self.assertTrue(mcp_server.visible({"name": "Daily", "group": ["daily"]}))
        self.assertTrue(mcp_server.visible({"name": "NoGroup"}))
        for hidden in mcp_server.HIDDEN_GROUPS:
            with self.subTest(group=hidden):
                self.assertFalse(mcp_server.visible({"name": "DevTask", "group": ["daily", hidden]}))

    def test_option_keys_flattens_nested_options_and_guards_cycles(self):
        options = {
            "root": {
                "type": "select",
                "cases": [
                    {"name": "a", "option": ["child_1", "missing_opt"]},
                    {"name": "b", "option": ["child_2"]},
                ],
            },
            "child_1": {
                "type": "select",
                "cases": [{"name": "x", "option": ["child_2", "root"]}],
            },
            "child_2": {"type": "switch"},
        }
        self.assertEqual(
            mcp_server.option_keys("root", options),
            ["root", "child_1", "child_2"],
        )
        self.assertEqual(mcp_server.option_keys("nonexistent", options), [])

    def test_describe_option_for_all_control_types(self):
        sel = mcp_server.describe_option(
            "mode",
            {
                "type": "select",
                "label": "模式",
                "description": "说明",
                "default_case": "auto",
                "cases": [{"name": "auto", "label": "自动"}, {"name": "manual", "label": "手动"}],
            },
        )
        self.assertEqual(sel["type"], "select")
        self.assertEqual(sel["default"], "auto")
        self.assertEqual(len(sel["cases"]), 2)

        sw = mcp_server.describe_option("flag", {"type": "switch", "default_case": "Yes"})
        self.assertEqual(sw["default"], "Yes")

        inp = mcp_server.describe_option(
            "keys",
            {
                "type": "input",
                "inputs": [{"name": "limit", "label": "上限", "default": "10", "pattern_msg": "数字"}],
            },
        )
        self.assertEqual(inp["fields"][0]["name"], "limit")
        self.assertEqual(inp["fields"][0]["format"], "数字")

        hk = mcp_server.describe_option(
            "hk",
            {
                "type": "hotkey",
                "hotkeys": [{"name": "jump", "label": "跳跃", "default": "Space"}],
            },
        )
        self.assertEqual(hk["fields"][0]["default"], "Space")

    def test_checked_value_valid_and_invalid_cases(self):
        # switch
        self.assertEqual(
            mcp_server.checked_value("sw", {"type": "switch"}, True),
            {"type": "switch", "value": True},
        )
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("sw", {"type": "switch"}, "true")

        # select
        sel_def = {"type": "select", "cases": [{"name": "a"}, {"name": "b"}]}
        self.assertEqual(
            mcp_server.checked_value("sel", sel_def, "a"),
            {"type": "select", "caseName": "a"},
        )
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("sel", sel_def, "c")

        # checkbox
        cb_def = {"type": "checkbox", "cases": [{"name": "x"}, {"name": "y"}]}
        self.assertEqual(
            mcp_server.checked_value("cb", cb_def, ["x", "y"]),
            {"type": "checkbox", "caseNames": ["x", "y"]},
        )
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("cb", cb_def, "x")
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("cb", cb_def, ["x", "z"])

        # input with default merge and regex verify
        in_def = {
            "type": "input",
            "inputs": [
                {"name": "a", "default": "10", "verify": r"^\d+$", "pattern_msg": "纯数字"},
                {"name": "b", "default": "foo"},
            ],
        }
        self.assertEqual(
            mcp_server.checked_value("in", in_def, {"a": "42"}),
            {"type": "input", "values": {"a": "42", "b": "foo"}},
        )
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("in", in_def, {"a": "abc"})
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("in", in_def, {"unknown": "1"})
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("in", in_def, {"a": 123})

        # hotkey
        hk_def = {
            "type": "hotkey",
            "hotkeys": [{"name": "dash", "default": "Shift"}, {"name": "jump", "default": "Space"}],
        }
        self.assertEqual(
            mcp_server.checked_value("hk", hk_def, {"dash": "Alt"}),
            {"type": "hotkey", "values": {"dash": "Alt", "jump": "Space"}},
        )

        # unsupported type
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("bad", {"type": "slider"}, 5)



class McpPermissionsBackupAndRpcTests(unittest.TestCase):
    def setUp(self):
        self._orig_allow_write = mcp_server.ALLOW_WRITE
        mcp_server.ALLOW_WRITE = False

    def tearDown(self):
        mcp_server.ALLOW_WRITE = self._orig_allow_write

    def test_readonly_hides_write_tools_and_writable_config_guards(self):
        mcp_server.ALLOW_WRITE = False
        listed_ro = [t["name"] for t in mcp_server.handle({"method": "tools/list"})["tools"]]
        self.assertEqual(set(listed_ro), set(mcp_server.READ_TOOLS))
        for write_name in mcp_server.WRITE_TOOLS:
            self.assertNotIn(write_name, listed_ro)

        # writable_config fails when ALLOW_WRITE=False
        with self.assertRaisesRegex(mcp_server.ToolError, "只读模式"):
            mcp_server.writable_config()

        mcp_server.ALLOW_WRITE = True
        listed_rw = [t["name"] for t in mcp_server.handle({"method": "tools/list"})["tools"]]
        self.assertEqual(set(listed_rw), set(mcp_server.READ_TOOLS) | set(mcp_server.WRITE_TOOLS))

        # writable_config fails when app is running
        with patch.object(mcp_server, "running", return_value=True):
            with self.assertRaisesRegex(mcp_server.ToolError, "正在运行"):
                mcp_server.writable_config()

        # writable_config fails when config file is missing
        with tempfile.TemporaryDirectory() as tmp:
            missing_cfg = Path(tmp) / "config" / "mxu-MaaNikki.json"
            with patch.object(mcp_server, "running", return_value=False), \
                    patch.object(mcp_server, "CONFIG", missing_cfg):
                with self.assertRaisesRegex(mcp_server.ToolError, "还没有配置文件"):
                    mcp_server.writable_config()

                missing_cfg.parent.mkdir(parents=True, exist_ok=True)
                missing_cfg.write_text('{"instances": []}', encoding="utf-8")
                self.assertEqual(mcp_server.writable_config(), {"instances": []})

    def test_save_config_backs_up_rotates_and_replaces_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            cfg_path = tmp_root / "config" / "mxu-MaaNikki.json"
            backups_dir = tmp_root / "config" / "ai-backups"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text('{"version": 0}', encoding="utf-8")

            with patch.object(mcp_server, "ROOT", tmp_root), \
                    patch.object(mcp_server, "CONFIG", cfg_path), \
                    patch.object(mcp_server, "BACKUPS", backups_dir), \
                    patch.object(mcp_server, "MAX_BACKUPS", 3):
                for step in range(1, 6):
                    rel_backup = mcp_server.save_config({"version": step})
                    self.assertTrue(rel_backup.replace("\\", "/").startswith("config/ai-backups/"))

                backups = sorted(backups_dir.glob("mxu-MaaNikki-*.json"))
                self.assertEqual(len(backups), 3)
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8")), {"version": 5})

                # Atomic rollback: error during os.replace keeps original config and leaves no temp file.
                with patch("mcp_server.os.replace", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        mcp_server.save_config({"version": 999})
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8")), {"version": 5})
                leftover_temps = list(cfg_path.parent.glob(".mxu-ai-*.json"))
                self.assertEqual(leftover_temps, [])

    def test_jsonrpc_handle_initialize_ping_tools_list_and_call(self):
        fake_interface = {
            "version": "9.9.9-test",
            "tasks": [
                {"name": "DailyTask", "label": "日常", "group": ["daily"], "option": ["opt_a"]},
                {"name": "DevOnly", "label": "开发", "group": ["developer"], "option": []},
            ],
            "options": {
                "opt_a": {"type": "switch", "label": "开关", "default_case": "Yes"},
            },
            "presets": [],
            "pretasks": [],
            "global_options": [],
        }

        with tempfile.TemporaryDirectory() as tmp:
            manual_path = Path(tmp) / "manual.md"
            manual_path.write_text("# 手册\n\n## 快速开始\n步骤一\n\n## 常见问题\n答疑\n", encoding="utf-8")

            with patch.object(mcp_server, "load_interface", return_value=fake_interface), \
                    patch.object(mcp_server, "MANUAL", manual_path):
                # initialize
                init_res = mcp_server.handle({"method": "initialize"})
                self.assertEqual(init_res["protocolVersion"], mcp_server.PROTOCOL_VERSION)
                self.assertEqual(init_res["serverInfo"]["version"], "9.9.9-test")

                # ping
                self.assertEqual(mcp_server.handle({"method": "ping"}), {})

                # tools/list
                list_res = mcp_server.handle({"method": "tools/list"})
                self.assertTrue(any(t["name"] == "list_tasks" for t in list_res["tools"]))

                # tools/call normal: list_tasks filters hidden developer tasks
                call_tasks = mcp_server.handle(
                    {"method": "tools/call", "params": {"name": "list_tasks", "arguments": {}}}
                )
                self.assertFalse(call_tasks["isError"])
                parsed_tasks = json.loads(call_tasks["content"][0]["text"])
                self.assertEqual([t["name"] for t in parsed_tasks], ["DailyTask"])

                # tools/call normal: read_manual section listing & content
                call_sections = mcp_server.handle(
                    {"method": "tools/call", "params": {"name": "read_manual", "arguments": {}}}
                )
                self.assertEqual(
                    json.loads(call_sections["content"][0]["text"])["sections"],
                    ["快速开始", "常见问题"],
                )

                # tools/call error: unknown tool
                call_unknown = mcp_server.handle(
                    {"method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}}
                )
                self.assertTrue(call_unknown["isError"])
                self.assertIn("没有工具", call_unknown["content"][0]["text"])

                # tools/call error: write tool blocked in read-only mode
                call_write_ro = mcp_server.handle(
                    {
                        "method": "tools/call",
                        "params": {
                            "name": "set_task_enabled",
                            "arguments": {"page": "默认", "task": "DailyTask", "enabled": True},
                        },
                    }
                )
                self.assertTrue(call_write_ro["isError"])

                # tools/call error: ToolError (hidden task requested via get_task_options)
                call_hidden = mcp_server.handle(
                    {
                        "method": "tools/call",
                        "params": {"name": "get_task_options", "arguments": {"task": "DevOnly"}},
                    }
                )
                self.assertTrue(call_hidden["isError"])
                self.assertIn("没有任务", call_hidden["content"][0]["text"])

                # tools/call error: missing required key -> KeyError converted to isError
                call_missing_arg = mcp_server.handle(
                    {"method": "tools/call", "params": {"name": "get_task_options", "arguments": {}}}
                )
                self.assertTrue(call_missing_arg["isError"])
                self.assertIn("缺少参数", call_missing_arg["content"][0]["text"])

                # Unknown JSON-RPC method raises LookupError
                with self.assertRaises(LookupError):
                    mcp_server.handle({"method": "unknown/method"})


if __name__ == "__main__":
    unittest.main()

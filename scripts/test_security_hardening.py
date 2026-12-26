"""Security hardening regression tests for MaaNikki.

Run with: python -m unittest scripts/test_security_hardening.py
"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "ai"))

import account_state
from daily import redeem_codes, route_test
import macos_window
import mcp_server


def _load_card_renderer_server():
    server_path = ROOT / "scripts" / "qq_notifier" / "card_renderer" / "server.py"
    fake_render = types.ModuleType("render_github_card")
    fake_render.render_github_card_png = lambda spec: b"\x89PNG\r\n\x1a\n"
    fake_sync = types.ModuleType("channel_sync")
    fake_sync.handle_channel_sync = lambda spec: {"ok": True}
    with patch.dict(
        sys.modules,
        {"render_github_card": fake_render, "channel_sync": fake_sync},
    ):
        spec = importlib.util.spec_from_file_location("qq_card_renderer_server_test", server_path)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
    return mod


class CardRendererAuthTests(unittest.TestCase):
    def test_fail_closed_when_token_empty(self):
        srv = _load_card_renderer_server()
        with patch.object(srv, "TOKEN", ""):
            self.assertFalse(srv._authorized(""))
            self.assertFalse(srv._authorized("Bearer "))
            self.assertFalse(srv._authorized("Bearer any-token"))
            with self.assertRaises(SystemExit) as ctx:
                srv.main()
            self.assertEqual(ctx.exception.code, 2)

    def test_valid_bearer_token(self):
        srv = _load_card_renderer_server()
        with patch.object(srv, "TOKEN", "super-secret-token"):
            self.assertTrue(srv._authorized("Bearer super-secret-token"))
            self.assertFalse(srv._authorized("Bearer wrong-token"))
            self.assertFalse(srv._authorized("super-secret-token"))
            self.assertFalse(srv._authorized(""))


class RouteTestContainmentTests(unittest.TestCase):
    def test_blocks_traversal_and_outside_absolute_paths(self):
        resource = ROOT / "resource"
        with self.assertRaises(ValueError):
            route_test.read_test_document(resource, {"file": "../config/mxu-MaaNikki.json"})
        with self.assertRaises(ValueError):
            route_test.read_test_document(resource, {"file": "config/mxu-MaaNikki.json"})

        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside.json"
            outside.write_text(json.dumps({"id": "outside", "points": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                route_test.read_test_document(resource, {"file": str(outside)})

    def test_allows_valid_file_inside_allowed_roots(self):
        resource = ROOT / "resource"
        with tempfile.TemporaryDirectory() as tmp:
            allowed_dir = Path(tmp) / "routes"
            allowed_dir.mkdir(parents=True, exist_ok=True)
            valid = allowed_dir / "sample.json"
            payload = {"id": "sample", "map": "starsea", "points": [{"x": 1, "y": 2}]}
            valid.write_text(json.dumps(payload), encoding="utf-8")
            doc = route_test.read_test_document(
                resource,
                {"file": str(valid)},
                allowed_roots=[allowed_dir],
            )
            self.assertEqual(doc["id"], "sample")


class AccountStateWarningTests(unittest.TestCase):
    def test_resolve_uid_region_warns_on_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config"
            (cfg / "map-mask").mkdir(parents=True, exist_ok=True)
            (cfg / "map-mask" / "login.dat").write_bytes(b"1")
            (cfg / "map-mask" / "status.json").write_text("{corrupt json", encoding="utf-8")
            (cfg / "accounts").mkdir(parents=True, exist_ok=True)
            (cfg / "accounts" / "index.json").write_text("{also corrupt", encoding="utf-8")

            with self.assertLogs("account_state", level="WARNING") as cm:
                region = account_state.resolve_uid_region(root, "400123456")
            self.assertEqual(region, "CN")
            self.assertGreaterEqual(len(cm.output), 2)


class McpServerHardeningTests(unittest.TestCase):
    def _fake_interface(self):
        return {
            "version": "1.0.0",
            "tasks": [
                {"name": "HiddenDevTask", "group": ["developer"], "option": ["DevOpt"]},
                {"name": "PublicTask", "group": ["daily"], "option": ["TextOpt"]},
            ],
            "options": {
                "DevOpt": {"type": "switch", "default_case": False},
                "TextOpt": {
                    "type": "input",
                    "inputs": [{"name": "field", "default": "", "verify": r"^[a-z]+$"}],
                },
            },
            "presets": [],
            "pretasks": [],
            "global_options": [],
        }

    def _fake_config(self):
        return {
            "instances": [
                {
                    "name": "默认",
                    "id": "p1",
                    "tasks": [
                        {"taskName": "HiddenDevTask", "enabled": False, "optionValues": {}},
                        {"taskName": "PublicTask", "enabled": True, "optionValues": {}},
                    ],
                }
            ]
        }

    def test_blocks_hidden_group_tasks_on_write(self):
        with patch.object(mcp_server, "writable_config", return_value=self._fake_config()), \
                patch.object(mcp_server, "load_interface", return_value=self._fake_interface()), \
                patch.object(mcp_server, "save_config") as save_mock:
            with self.assertRaises(mcp_server.ToolError):
                mcp_server.set_task_enabled({"page": "默认", "task": "HiddenDevTask", "enabled": True})
            with self.assertRaises(mcp_server.ToolError):
                mcp_server.set_task_option({"page": "默认", "task": "HiddenDevTask", "option": "DevOpt", "value": True})
            save_mock.assert_not_called()

    def test_rejects_oversized_input_option_value(self):
        opt_def = self._fake_interface()["options"]["TextOpt"]
        with self.assertRaises(mcp_server.ToolError):
            mcp_server.checked_value("TextOpt", opt_def, {"field": "a" * 1025})
        ok = mcp_server.checked_value("TextOpt", opt_def, {"field": "abc"})
        self.assertEqual(ok["values"]["field"], "abc")

    def test_rejects_non_dict_jsonrpc_params_without_crashing(self):
        with self.assertRaises(ValueError):
            mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["bad"]})
        with self.assertRaises(ValueError):
            mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_tasks", "arguments": ["bad"]}})

        fake_in = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": ["bad"]}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"}) + "\n"
        )
        fake_out = io.StringIO()
        fake_in.reconfigure = lambda **kw: None
        fake_out.reconfigure = lambda **kw: None
        with patch.object(sys, "argv", ["mcp_server.py"]), \
                patch.object(sys, "stdin", fake_in), \
                patch.object(sys, "stdout", fake_out):
            mcp_server.main()
        lines = [json.loads(line) for line in fake_out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 7)
        self.assertEqual(lines[0]["error"]["code"], -32602)
        self.assertEqual(lines[1]["id"], 8)
        self.assertEqual(lines[1]["result"], {})

    def test_load_interface_rejects_import_path_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp) / "repo"
            fake_root.mkdir()
            (fake_root / "interface.json").write_text(
                json.dumps({"version": "1.0", "import": ["../escape.json"]}),
                encoding="utf-8",
            )
            with patch.object(mcp_server, "ROOT", fake_root):
                with self.assertRaises(ValueError):
                    mcp_server.load_interface()


class RedeemCodesFetchTests(unittest.TestCase):
    def test_rejects_non_https_urls(self):
        with self.assertRaises(ValueError):
            redeem_codes._fetch_text("http://example.com/codes.json")
        with self.assertRaises(ValueError):
            redeem_codes._fetch_text("file:///etc/passwd")

    def test_rejects_oversized_response(self):
        fake_resp = MagicMock()
        fake_resp.read.return_value = b"x" * (redeem_codes.MAX_FETCH_BYTES + 1)
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_resp
        fake_cm.__exit__.return_value = False
        fake_opener = MagicMock()
        fake_opener.open.return_value = fake_cm
        with patch.object(redeem_codes.urllib.request, "build_opener", return_value=fake_opener):
            with self.assertRaises(ValueError):
                redeem_codes._fetch_text("https://example.com/big.json")

    def test_rejects_http_redirect(self):
        handler = redeem_codes._HttpsOnlyRedirectHandler()
        req = MagicMock()
        req.full_url = "https://example.com/start"
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example.com/downgrade")


class MacOsSoundTests(unittest.TestCase):
    def test_beep_rejects_traversal_sound_name(self):
        with patch.object(macos_window.subprocess, "Popen") as popen_mock:
            macos_window.beep("../evil")
            macos_window.beep("Tink;id")
            popen_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()

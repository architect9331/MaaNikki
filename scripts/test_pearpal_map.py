"""PearPal dungeon entrance regressions. Run with python -B scripts/test_pearpal_map.py."""
from pathlib import Path
import json
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from map_mask import pearpal
from map_mask.pearpal import stage_points


class StagePointTests(unittest.TestCase):
    def test_shared_stage_uses_each_regions_entrance(self):
        entrances = [
            dict(id=119619, stage_id="7010302", tag="Xiermeisi", x=1581624, y=614881),
            dict(id=120470, stage_id="7010302", tag="Xixiya", x=1635930, y=625920),
        ]
        stages = {"7010302": [
            dict(id=1, tag="Xixiya", catalog=11),
            dict(id=2, tag="Xiermeisi", catalog=13),
        ]}
        for order in (entrances, entrances[::-1]):
            points = list(stage_points(order, stages))
            self.assertEqual([(p["id"], p["parent_id"], p["x"], p["y"]) for p in points],
                             [(1, "120470", 1635930, 625920), (2, "119619", 1581624, 614881)])

    def test_single_entrance_accepts_dungeon_tag(self):
        entrance = dict(id=7, stageId=3010301, tag="Xixiya", x=90, y=180)
        stages = {"3010301": [dict(id=8, tag="CuckooClock", catalog=11, x=0, y=0)]}
        point, = stage_points([entrance], stages)
        self.assertEqual((point["parent_id"], point["x"], point["y"]), ("7", 90, 180))


class PearPalMapTests(unittest.TestCase):
    def test_expired_login_uses_keepalive_path(self):
        for response in ({"code": 1801}, {"code": "1801"}, {"code": 403, "info": "Need login."}):
            with self.assertRaises(pearpal.AuthError):
                pearpal.decode(json.dumps(response).encode())

    def test_transient_error_does_not_invalidate_login(self):
        with self.assertRaises(pearpal.DataError) as error:
            pearpal.decode(b'{"code":503,"info":"busy"}')
        self.assertNotIsInstance(error.exception, pearpal.AuthError)

    def test_cicia_stage_uses_own_coordinates_and_shares_miraland_index(self):
        def request(url, payload=None):
            if url == pearpal.PAGE:
                return b'<script src="/js/custom.test.js"></script>'
            if payload is None:
                return b'nikki5CN:{clientid:"1106"}'
            if url.endswith("stage/spawner/list"):
                return b'{"stages":{}}'
            if payload["world_id"] == "12000043":
                return b'{"list":[{"world_id":"12000043","id":7,"catalog":11,"x":1656000,"y":504000}]}'
            if payload["world_id"] == "1":
                return b'{"list":[{"id":8,"catalog":13,"x":900,"y":1800}]}'
            return b'{"list":[]}'

        with tempfile.TemporaryDirectory() as tmp, patch.object(pearpal, "request", request):
            client = pearpal.PearPal.__new__(pearpal.PearPal)
            client.cache = Path(tmp) / "public.json"
            client.stop = threading.Event()
            points = client._public()
            self.assertEqual(points, client._public())
            self.assertCountEqual([(p.map_id, p.kind, p.x, p.y) for p in points],
                                  [("miraland", "star", 18400, 5600), ("miraland", "box_low", 10, 20)])

    def test_global_public_uses_infold_endpoints_and_handles_empty_cicia(self):
        seen_urls = []

        def request(url, payload=None):
            seen_urls.append(url)
            if url == pearpal.SERVERS["global"]["page"]:
                return b'<script src="//assets.infoldgames.com/nikkiweb/js/custom.abc.js"></script>'
            if payload is None:
                return b'nikki5CN:{clientid:"1106"},nikki5Other:{clientid:"1116"}'
            self.assertEqual(payload["client_id"], 1116)
            self.assertTrue(url.startswith("https://pearpal-api.infoldgames.com/"))
            if url.endswith("stage/spawner/list"):
                return b'{"stages":{}}'
            if payload["world_id"] == "1":
                return b'{"list":[{"id":1290,"catalog":11,"x":9000,"y":18000}]}'
            return b'{"list":[]}'

        with tempfile.TemporaryDirectory() as tmp, patch.object(pearpal, "request", request):
            client = pearpal.PearPal.__new__(pearpal.PearPal)
            client.server = "global"
            client.cache = Path(tmp) / "public_global.json"
            client.stop = threading.Event()
            points = client._public()
            self.assertEqual(client.client_id, 1116)
            self.assertEqual([(p.map_id, p.kind, p.x, p.y) for p in points],
                             [("miraland", "star", 100.0, 200.0)])
            self.assertIn("https://assets.infoldgames.com/nikkiweb/js/custom.abc.js", seen_urls)

    def test_parse_credentials_defaults_legacy_cn_and_supports_global(self):
        legacy = pearpal.parse_credentials_json({"token": "tok_cn", "openid": "1001"})
        self.assertEqual(legacy, {"server": "cn", "token": "tok_cn", "openid": "1001"})

        global_creds = pearpal.parse_credentials_json(
            {"server": "global", "token": "tok_gl", "openid": "4002"}
        )
        self.assertEqual(global_creds["server"], "global")

        with self.assertRaises(pearpal.AuthError):
            pearpal.parse_credentials_json({"server": "jp", "token": "tok", "openid": "1"})

    def test_select_server_switches_cache_and_clears_tutorials(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = pearpal.PearPal.__new__(pearpal.PearPal)
            client.lock = threading.Lock()
            client.cache_root = Path(tmp)
            client.server = "cn"
            client.api = pearpal.SERVERS["cn"]["api"]
            client.client_id = 1106
            client.cache = Path(tmp) / "public.json"
            client.tutorials = {"1": object()}
            client.tutorial_queue = [object()]

            self.assertFalse(client._select_server("cn"))
            self.assertEqual(len(client.tutorials), 1)

            self.assertTrue(client._select_server("global"))
            self.assertEqual(client.server, "global")
            self.assertEqual(client.api, "https://pearpal-api.infoldgames.com")
            self.assertEqual(client.client_id, 1116)
            self.assertEqual(client.cache, Path(tmp) / "public_global.json")
            self.assertEqual(client.tutorials, {})
            self.assertEqual(client.tutorial_queue, [])

    def test_image_hosts_allow_infold_and_reject_untrusted(self):
        self.assertIn("assets.infoldgames.com", pearpal.IMAGE_HOSTS)
        self.assertIn("webstatic.infoldgames.com", pearpal.IMAGE_HOSTS)
        self.assertNotIn("evil.example.com", pearpal.IMAGE_HOSTS)


if __name__ == "__main__":
    unittest.main()

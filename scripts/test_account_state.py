"""Multi-region account state and adventure report regressions.

Run with python -B scripts/test_account_state.py.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import account_state
from account_state import AccountState, VALID_REGIONS, parse_account_key, resolve_uid_region
import adventure_report


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class ParseAccountKeyTests(unittest.TestCase):
    def test_valid_and_invalid_keys(self):
        for region in VALID_REGIONS:
            self.assertEqual(parse_account_key(f"{region}:400123456"), (region, "400123456"))
        for bad in (
            None,
            123,
            "",
            "CN:",
            "cn:100001",
            "GLOBAL:100001",
            "CN:123abc",
            "CN:../100001",
            "CN:100:200",
            "ASIA:" + "9" * 33,
        ):
            self.assertIsNone(parse_account_key(bad), f"expected None for {bad!r}")


class ResolveRegionTests(unittest.TestCase):
    def test_resolution_priority_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config"

            # Default fallback when nothing exists.
            self.assertEqual(resolve_uid_region(root, "400123456"), "CN")

            # Unique existing account file wins when no status/index hint exists.
            _write_json(cfg / "accounts/ASIA/400123456.json", account_state.blank_account("400123456", "ASIA"))
            self.assertEqual(resolve_uid_region(root, "400123456"), "ASIA")

            # Ambiguous files across two regions fall back to CN without a stronger hint.
            _write_json(cfg / "accounts/EU/400123456.json", account_state.blank_account("400123456", "EU"))
            self.assertEqual(resolve_uid_region(root, "400123456"), "CN")

            # index.json active_game_account disambiguates matching UID.
            _write_json(cfg / "accounts/index.json", {"schema_version": 1, "active_game_account": "EU:400123456"})
            self.assertEqual(resolve_uid_region(root, "400123456"), "EU")

            # Orphaned status.json without login.dat must be ignored.
            _write_json(cfg / "map-mask/status.json", {"authenticated": True, "uid": "400123456", "region": "ASIA"})
            self.assertEqual(resolve_uid_region(root, "400123456"), "EU")

            # Authenticated Pear-Pal status.json with login.dat matching UID takes highest priority.
            (cfg / "map-mask/login.dat").write_bytes(b"marker")
            self.assertEqual(resolve_uid_region(root, "400123456"), "ASIA")

            # Missing authenticated flag is not treated as authenticated.
            _write_json(cfg / "map-mask/status.json", {"uid": "400123456", "region": "NA"})
            self.assertEqual(resolve_uid_region(root, "400123456"), "EU")

            # Expired/unauthenticated status.json is ignored in favor of index.json.
            _write_json(cfg / "map-mask/status.json", {"authenticated": False, "uid": "400123456", "region": "NA"})
            self.assertEqual(resolve_uid_region(root, "400123456"), "EU")

            # Status.json for a different UID is ignored.
            _write_json(cfg / "map-mask/status.json", {"authenticated": True, "uid": "999999999", "region": "TW"})
            self.assertEqual(resolve_uid_region(root, "400123456"), "EU")


class AccountStateMultiRegionTests(unittest.TestCase):
    def test_non_cn_bind_does_not_claim_legacy_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config"
            _write_json(
                cfg / "account_state.json",
                {
                    "schema_version": 2,
                    "tasks": {},
                    "blessing": {"last_scan": {"marker": "cn_legacy"}},
                    "observations": {"note": "legacy"},
                },
            )
            _write_json(cfg / "map-mask/status.json", {"authenticated": True, "uid": "400123456", "region": "ASIA"})
            (cfg / "map-mask/login.dat").write_bytes(b"marker")

            asia = AccountState.bind(root, "400123456")
            self.assertEqual(asia.region, "ASIA")
            self.assertEqual(asia.account_key, "ASIA:400123456")
            self.assertEqual(asia.path, cfg / "accounts/ASIA/400123456.json")

            asia_data = asia.load()
            self.assertEqual(asia_data["region"], "ASIA")
            self.assertNotIn("last_scan", asia_data["blessing"])
            self.assertNotIn("migration", asia_data)

            index = json.loads((cfg / "accounts/index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["active_game_account"], "ASIA:400123456")
            self.assertNotIn("legacy_game_account", index)

            # Subsequent CN bind still inherits the legacy global state intact.
            cn = AccountState.bind(root, "100000001", region="CN")
            self.assertEqual(cn.account_key, "CN:100000001")
            cn_data = cn.load()
            self.assertEqual(cn_data["blessing"]["last_scan"]["marker"], "cn_legacy")
            index = json.loads((cfg / "accounts/index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["legacy_game_account"], "CN:100000001")
            self.assertEqual(index["active_game_account"], "CN:100000001")

    def test_load_rejects_region_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = account_state.blank_account("400123456", "CN")
            _write_json(root / "config/accounts/ASIA/400123456.json", bad)
            account = AccountState(root, "400123456", region="ASIA")
            with self.assertRaises(ValueError):
                account.load()

    def test_invalid_region_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                AccountState(root, "400123456", region="GLOBAL")
            with self.assertRaises(ValueError):
                AccountState.bind(root, "../bad")
            with self.assertRaises(ValueError):
                AccountState.bind(root, "400123456", region="GLOBAL")
            self.assertFalse((root / "config/accounts/store.lock").exists())


class AdventureReportMultiRegionTests(unittest.TestCase):
    def test_resolve_owner_and_report_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config"
            _write_json(cfg / "map-mask/status.json", {"authenticated": True, "uid": "600123456", "region": "NA"})
            (cfg / "map-mask/login.dat").write_bytes(b"marker")
            self.assertEqual(
                adventure_report.resolve_report_owner(root, uid="600123456"),
                ("NA:600123456", "600123456"),
            )
            self.assertEqual(
                adventure_report.report_path(root, "NA:600123456"),
                cfg / "adventure_reports/NA/600123456.json",
            )
            self.assertEqual(
                adventure_report.report_path(root, "default"),
                cfg / "adventure_reports/default.json",
            )
            blank = adventure_report._blank_report("NA:600123456", "600123456")
            self.assertEqual(blank["region"], "NA")
            self.assertIsNone(adventure_report._blank_report("default", None)["region"])

            # Fallback to index.json when uid is not passed.
            _write_json(cfg / "accounts/index.json", {"schema_version": 1, "active_game_account": "TW:800000001"})
            self.assertEqual(
                adventure_report.resolve_report_owner(root),
                ("TW:800000001", "800000001"),
            )


if __name__ == "__main__":
    unittest.main()

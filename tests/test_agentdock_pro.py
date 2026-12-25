"""Unit tests for AgentDock Pro modules: LicenseManager, AlertDispatcher, MCP Server, Doctor & Peek."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pgo import ed25519
from pgo.alerts import AlertDispatcher
from pgo.license import LicenseManager, generate_pro_key, verify_pro_key
from pgo.mcp_server import TOOLS, handle_rpc
from pgo.policy import LeasePolicyEngine


class TestLicenseManager(unittest.TestCase):
    def test_rfc8032_ed25519_vectors(self) -> None:
        vectors = [
            (
                "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
                "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
                b"",
                "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
                "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
            ),
            (
                "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
                "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
                b"\x72",
                "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
                "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
            ),
            (
                "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
                "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
                bytes.fromhex("af82"),
                "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
                "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
            ),
        ]
        for sk_h, pk_h, msg, sig_h in vectors:
            sk, pk = ed25519.generate_keypair(bytes.fromhex(sk_h))
            self.assertEqual(pk.hex(), pk_h)
            sig = ed25519.sign(sk, msg)
            self.assertEqual(sig.hex(), sig_h)
            self.assertTrue(ed25519.verify(pk, msg, sig))
            self.assertFalse(ed25519.verify(pk, msg + b"\x01", sig))

    def test_generate_verify_and_activate_pro_key(self) -> None:
        sk, pk = ed25519.generate_keypair(bytes.fromhex("11" * 32))
        _, other_pk = ed25519.generate_keypair(bytes.fromhex("22" * 32))
        with tempfile.TemporaryDirectory() as tmp:
            lic_path = Path(tmp) / "license.json"
            mgr = LicenseManager(license_path=lic_path, public_key_hex=pk.hex(), dev_pro_enabled=False)
            self.assertEqual(mgr.tier, "free")
            self.assertFalse(mgr.is_pro)
            self.assertEqual(mgr.max_concurrent_slots, 2)

            key = generate_pro_key(
                owner="Test Buyer",
                plan="pro_lifetime",
                max_slots=8,
                max_devices=3,
                private_seed_hex=sk.hex(),
            )
            ok, payload, reason = verify_pro_key(key, public_key_hex=pk.hex())
            self.assertTrue(ok)
            self.assertEqual(reason, "ok")
            self.assertEqual(payload["product"], "agentdock-pro")
            self.assertEqual(payload["owner"], "Test Buyer")
            self.assertEqual(payload["max_devices"], 3)

            # Wrong public key must reject
            ok_wrong, _, reason_wrong = verify_pro_key(key, public_key_hex=other_pk.hex())
            self.assertFalse(ok_wrong)
            self.assertEqual(reason_wrong, "invalid_signature")

            # Expired key must reject
            expired_key = generate_pro_key(
                owner="Expired",
                expires_ts=1000,
                private_seed_hex=sk.hex(),
            )
            ok_exp, _, reason_exp = verify_pro_key(expired_key, public_key_hex=pk.hex())
            self.assertFalse(ok_exp)
            self.assertEqual(reason_exp, "expired")

            bad = mgr.activate("ADPRO-INVALID.0000")
            self.assertFalse(bad["activated"])

            act = mgr.activate(key)
            self.assertTrue(act["activated"])
            self.assertTrue(mgr.is_pro)
            self.assertEqual(mgr.tier, "pro")
            self.assertEqual(mgr.max_concurrent_slots, 8)

            # Reload from disk
            mgr2 = LicenseManager(license_path=lic_path, public_key_hex=pk.hex(), dev_pro_enabled=False)
            self.assertTrue(mgr2.is_pro)
            self.assertEqual(mgr2.status()["owner"], "Test Buyer")

            mgr2.deactivate()
            self.assertFalse(mgr2.is_pro)


class TestAlertDispatcher(unittest.IsolatedAsyncioTestCase):
    async def test_config_persistence_and_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "alerts.json"
            disp = AlertDispatcher(config_path=cfg_path)
            disp.update_config(
                {
                    "enabled": True,
                    "macos_notification": False,
                    
                }
            )
            disp2 = AlertDispatcher(config_path=cfg_path)
            self.assertTrue(disp2.get_config()["enabled"])

            res = await disp2.notify(title="Test", message="Hello", level="warning", slot_id="slot-1")
            self.assertFalse(res["sent"])
            self.assertEqual(res["channels"], {})


class TestMCPServer(unittest.TestCase):
    def test_initialize_list_and_call(self) -> None:
        init = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIsNotNone(init)
        assert init is not None
        self.assertEqual(init["result"]["serverInfo"]["name"], "agentdock-mcp")

        listed = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert listed is not None
        self.assertEqual(len(listed["result"]["tools"]), len(TOOLS))

        with patch("pgo.mcp_server._http_call", return_value={"status": "ok"}) as mock_http:
            called = handle_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "agentdock_health", "arguments": {}},
                }
            )
            assert called is not None
            self.assertFalse(called["result"]["isError"])
            self.assertIn('"status": "ok"', called["result"]["content"][0]["text"])
            mock_http.assert_called_once_with("GET", "/health")

        # Path traversal slot_id rejected cleanly
        bad_peek = handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "agentdock_peek_slot", "arguments": {"slot_id": "../policy"}},
            }
        )
        assert bad_peek is not None
        self.assertTrue(bad_peek["result"]["isError"])


class TestLeasePolicyEngine(unittest.TestCase):
    def test_default_denies_agent_keep_alive_except_whitelist_or_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pol = LeasePolicyEngine(
                policy_path=Path(tmp) / "policy.json",
                pinned_task_ids=["resident-monitor"],
            )
            # Non-whitelisted AI task asking for keep_alive=True -> downgraded to False
            eff, downgraded = pol.resolve_allocate_keep_alive("client-app", True, human_override=False)
            self.assertFalse(eff)
            self.assertTrue(downgraded)
            self.assertFalse(pol.can_set_keep_alive("client-app", True, human_override=False))

            # Whitelisted resident task -> allowed
            eff2, downgraded2 = pol.resolve_allocate_keep_alive("resident-monitor", True, human_override=False)
            self.assertTrue(eff2)
            self.assertFalse(downgraded2)

            # Human UI override -> always allowed
            self.assertTrue(pol.can_set_keep_alive("client-app", True, human_override=True))
            # Unpinning -> always allowed
            self.assertTrue(pol.can_set_keep_alive("resident-monitor", False, human_override=False))


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workbuddy import auth


class AuthTests(unittest.TestCase):
    def test_parse_flat_document(self):
        cred = auth.parse_credential_document(
            {
                "accessToken": "a",
                "refreshToken": "r",
                "domain": "www.workbuddy.cn",
                "uid": "u1",
                "uin": "10001",
                "expiresAt": 2000000000,
                "nickname": "alice",
            },
            file_path="/tmp/x.info",
            is_live=True,
        )
        self.assertIsNotNone(cred)
        self.assertEqual(cred.domain, "www.workbuddy.cn")
        self.assertEqual(cred.region, "cn")
        self.assertEqual(cred.uid, "u1")
        self.assertEqual(cred.uin, "10001")
        self.assertEqual(cred.expires_at_ms, 2000000000 * 1000)
        self.assertEqual(len(cred.account_id), 24)
        self.assertEqual(cred.label, "alice")

    def test_parse_nested_global_document(self):
        cred = auth.parse_credential_document(
            {
                "auth": {
                    "accessToken": "a",
                    "refreshToken": "r",
                    "domain": "codebuddy.ai",
                    "expiresAt": 2000000000,
                },
                "account": {"uid": "u2", "enterpriseId": "ent1"},
            },
            file_path="/tmp/x.info",
        )
        self.assertIsNotNone(cred)
        self.assertEqual(cred.region, "global")
        self.assertTrue(cred.is_enterprise)
        self.assertEqual(cred.enterprise_id, "ent1")

    def test_load_credentials_and_vault_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            auth_file = root / "auth" / "workbuddy-desktop.info"
            auth_file.parent.mkdir(parents=True)
            auth_file.write_text(
                json.dumps(
                    {
                        "auth": {
                            "accessToken": "desktop-token",
                            "refreshToken": "desktop-refresh",
                            "domain": "workbuddy.cn",
                            "expiresAt": int(time.time()) + 3600,
                        },
                        "account": {"uid": "u1", "uin": "10001", "nickname": "alice"},
                    }
                ),
                encoding="utf-8",
            )
            data_dir = root / "plugin-data"
            with mock.patch.dict(os.environ, {"WORKBUDDY_AUTH_FILE": str(auth_file)}):
                credentials, encrypted_failure = auth.load_credentials(
                    data_dir, {}, region="cn"
                )
            self.assertFalse(encrypted_failure)
            self.assertEqual(len(credentials), 1)
            cred = credentials[0]
            self.assertTrue(cred.is_live)
            self.assertEqual(cred.access_token, "desktop-token")

            refreshed = auth.WorkBuddyCredential(
                access_token="new-token",
                refresh_token="new-refresh",
                domain="workbuddy.cn",
                uid="u1",
                uin="10001",
                nickname="alice",
                source="vault",
                expires_at_ms=int(time.time() * 1000) + 7200 * 1000,
                refreshed_at_ms=int(time.time() * 1000) + 10_000,
                refreshed_from="workbuddy-desktop.info",
            )
            auth.save_vault_credential(data_dir, refreshed)
            vault_files = list((data_dir / "vault" / "cn").glob("*.json"))
            self.assertEqual(len(vault_files), 1)
            with mock.patch.dict(os.environ, {"WORKBUDDY_AUTH_FILE": str(auth_file)}):
                credentials2, _ = auth.load_credentials(data_dir, {}, region="cn")
            self.assertEqual(len(credentials2), 1)
            self.assertEqual(credentials2[0].access_token, "new-token")
            self.assertEqual(credentials2[0].source, "vault")

    def test_config_account_and_region_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            config = {
                "accounts": [
                    {"access_token": "cn-tok", "domain": "www.workbuddy.cn", "uid": "u1"},
                    {"access_token": "gl-tok", "domain": "workbuddy.ai", "uid": "u2"},
                ]
            }
            with mock.patch.dict(os.environ, {"WORKBUDDY_AUTH_FILE": ""}):
                cn, _ = auth.load_credentials(data_dir, config, region="cn")
                gl, _ = auth.load_credentials(data_dir, config, region="global")
            self.assertEqual([c.access_token for c in cn], ["cn-tok"])
            self.assertEqual([c.access_token for c in gl], ["gl-tok"])

    def test_encrypted_credential_reports_unreadable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            auth_file = root / "workbuddy-desktop.info"
            auth_file.write_text(
                json.dumps(
                    {
                        "auth": {
                            "accessToken": {"$wbEncrypted": 1, "envelope": "abc"},
                            "refreshToken": {"$wbEncrypted": 1, "envelope": "def"},
                            "domain": "workbuddy.cn",
                        },
                        "account": {"uid": "u1"},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"WORKBUDDY_AUTH_FILE": str(auth_file)}):
                with mock.patch.object(auth, "read_at_rest_key", return_value=None):
                    credentials, encrypted_failure = auth.load_credentials(root, {}, region="cn")
            self.assertEqual(credentials, [])
            self.assertTrue(encrypted_failure)


if __name__ == "__main__":
    unittest.main()

"""Offline OAuth tests using a fake vault, loopback listener and HTTPS issuer."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import connector_auth as A  # noqa: E402

CFG = {"endpoint": "https://mcp.example.org/mcp", "issuer": "https://auth.example.org/tenant",
       "authorization_endpoint": "https://auth.example.org/tenant/login",
       "token_endpoint": "https://auth.example.org/tenant/token", "client_id": "test-client",
       "scope": "files.read offline_access"}
CONNECTION = ("work", CFG["endpoint"])
META = {k: CFG[k] for k in ("issuer", "authorization_endpoint", "token_endpoint")}
META.update({"code_challenge_methods_supported": ["S256"], "authorization_response_iss_parameter_supported": True})
PROTECTED = {"resource": CFG["endpoint"], "authorization_servers": [CFG["issuer"]]}
TOKEN = {"access_token": "test-access", "refresh_token": "test-refresh",
         "token_type": "Bearer", "expires_in": 3600}


class Vault(dict):
    def set_secret(self, key, value):
        if len(value.encode()) > 2560:
            raise ValueError("value too long")
        self[key] = value

    def get(self, key):
        return super().get(key, "")

    def remove(self, key):
        self.pop(key, None)


class SignIn(unittest.TestCase):
    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        self.vault = Vault()
        self.patch(mock.patch.object(A, "credential_store", self.vault))
        self.patch(mock.patch.object(A.settings, "CLIENT_DIR", Path("/tmp/fixture-a")))
        self.patch(mock.patch.dict(os.environ, {"DANDORI_MCP_WORK_OAUTH": json.dumps(CFG)}))
        self.patch(mock.patch.object(A, "_pending", {}))
        self.patch(mock.patch.object(A, "_errors", {}))
        self.local = self.patch(mock.patch.object(A, "_Local"))
        self.server = self.local.return_value
        self.server.server_port = 49313
        self.listen = self.patch(mock.patch.object(A, "_listen"))
        self.request = self.patch(mock.patch.object(A, "_request"))
        self.request.side_effect = [PROTECTED, META, TOKEN]

    def login(self):
        url = A.start(*CONNECTION)
        self.assertTrue(url.startswith(CFG["authorization_endpoint"] + "?"))
        params = parse_qs(urlsplit(url).query, strict_parsing=True)
        return {k: v[0] for k, v in params.items()}

    def callback(self, auth, **args):
        return self.server.finish(urlencode({"code": "short-lived-code", "state": auth["state"],
                                            "iss": CFG["issuer"], **args}))

    def test_complete_grant(self):
        self.assertEqual(A.status(*CONNECTION)["state"], "signed_out")
        auth = self.login()
        self.local.assert_called_once_with(("127.0.0.1", 0), A._Callback)
        self.assertEqual(auth["resource"], CFG["endpoint"])
        self.assertEqual(auth["code_challenge_method"], "S256")
        self.assertEqual(auth["redirect_uri"], "http://127.0.0.1:49313/oauth/callback")
        self.assertEqual(self.login(), auth)
        self.assertEqual(A.status(*CONNECTION)["state"], "pending")
        self.assertTrue(self.callback(auth))
        token_url, form = self.request.call_args.args
        self.assertEqual(token_url, CFG["token_endpoint"])
        self.assertEqual(form["redirect_uri"], auth["redirect_uri"])
        self.assertEqual(form["resource"], auth["resource"])
        verifier = form["code_verifier"]
        self.assertNotIn(verifier, json.dumps(auth))
        self.assertEqual(base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
                         auth["code_challenge"])
        self.assertEqual(A.resolver(*CONNECTION), TOKEN["access_token"])
        self.assertEqual(A.status(*CONNECTION)["state"], "connected")
        self.assertFalse(self.callback(auth))
        self.assertEqual(self.request.call_count, 3)
        A.disconnect(*CONNECTION)
        self.assertEqual(A.resolver(*CONNECTION), "")
        self.assertFalse(self.vault)

    def test_wrong_or_duplicate_state_ignored(self):
        auth = self.login()
        self.assertFalse(self.callback(auth, state="wrong"))
        self.assertFalse(self.callback(auth, state="未確認"))
        self.assertFalse(self.server.finish("state=x&state=" + auth["state"]))
        self.assertEqual(self.request.call_count, 2)
        self.assertTrue(self.callback(auth))

    def test_wrong_issuer_fails_before_exchange(self):
        auth = self.login()
        self.assertFalse(self.callback(auth, iss=CFG["issuer"] + "/"))
        self.assertEqual(A.status(*CONNECTION)["state"], "failed")
        self.assertFalse(self.vault)
        self.assertEqual(self.request.call_count, 2)

    def test_missing_issuer_if_advertised(self):
        auth = self.login()
        self.assertFalse(self.server.finish(urlencode({"state": auth["state"], "code": "temporary"})))
        self.assertEqual(self.request.call_count, 2)

    def test_disconnect_cancels_pending_sign_in(self):
        auth = self.login()
        A.disconnect(*CONNECTION)
        self.assertFalse(self.callback(auth))
        self.assertEqual(A.resolver(*CONNECTION), "")

    def test_no_auth_config_or_foreign_endpoint(self):
        self.assertEqual(A.resolver("other", CFG["endpoint"]), "")
        self.assertEqual(A.status("other", CFG["endpoint"])["state"], "unconfigured")
        with self.assertRaises(A.ConnectorError):
            A.start("work", "https://other.example.org/")
        with self.assertRaises(A.ConnectorError):
            A.start("other", CFG["endpoint"])
        self.request.assert_not_called()

    def test_untrusted_issuer_and_unsafe_config(self):
        for patch in ({"issuer": "http://example.org"}, {"scope": "work.write"},
                      {"secret": "not accepted"}, {"token_endpoint": "https://example.org/?a=b"}):
            os.environ["DANDORI_MCP_WORK_OAUTH"] = json.dumps({**CFG, **patch})
            with self.assertRaises(A.ConnectorError):
                A.start(*CONNECTION)
        self.request.assert_not_called()

    def test_metadata_is_verified_never_followed(self):
        for replies in ([dict(PROTECTED, authorization_servers=["https://untrusted.example.org"])],
                        [PROTECTED, dict(META, token_endpoint="https://untrusted.example.org")],
                        [PROTECTED, dict(META, code_challenge_methods_supported=["plain"])],
                        [dict(PROTECTED, resource="https://other.example.org")]):
            self.request.side_effect = replies
            with self.assertRaises(A.ConnectorError):
                A.start(*CONNECTION)
        self.local.assert_not_called()
        for call in self.request.call_args_list:
            self.assertIn(urlsplit(call.args[0]).hostname, {"mcp.example.org", "auth.example.org"})

    def test_metadata_fallback(self):
        self.request.side_effect = [None, PROTECTED, None, None, META, TOKEN]
        self.assertTrue(self.callback(self.login()))
        self.assertEqual(self.request.call_args_list[-2].args[0],
                         "https://auth.example.org/tenant/.well-known/openid-configuration")

    def test_credential_isolation_and_large_rotating_secrets(self):
        self.request.side_effect = [PROTECTED, META, dict(TOKEN, access_token="a" * 4900)]
        self.assertTrue(self.callback(self.login()))
        self.assertEqual(A.resolver(*CONNECTION), "a" * 4900)
        self.assertGreater(len(self.vault), 1)
        with mock.patch.object(A.settings, "CLIENT_DIR", Path("/tmp/fixture-b")):
            self.assertEqual(A.resolver(*CONNECTION), "")
        cfg = dict(CFG, client_id="different-client")
        with mock.patch.dict(os.environ, {"DANDORI_MCP_WORK_OAUTH": json.dumps(cfg)}):
            self.assertEqual(A.resolver(*CONNECTION), "")
        A.disconnect(*CONNECTION)
        self.assertFalse(self.vault)

    def test_concurrent_refresh_uses_one_grant(self):
        self.assertTrue(self.callback(self.login()))
        replacement = dict(TOKEN, access_token="next-access", refresh_token="next-refresh")
        self.request.side_effect = [replacement]
        with mock.patch.object(A.time, "time", return_value=time.time() + 3700):
            with ThreadPoolExecutor(max_workers=8) as workers:
                self.assertEqual(list(workers.map(lambda i: A.resolver(*CONNECTION), range(20))),
                                 ["next-access"] * 20)
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual(self.request.call_args.args[1]["refresh_token"], TOKEN["refresh_token"])
        self.assertIn("next-refresh", json.dumps(self.vault))

    def test_failed_refresh_does_not_spin(self):
        self.assertTrue(self.callback(self.login()))
        self.request.side_effect = [A._auth()]
        with mock.patch.object(A.time, "time", return_value=time.time() + 3700):
            with self.assertRaises(A.ConnectorError):
                A.resolver(*CONNECTION)
            self.assertEqual(A.resolver(*CONNECTION), "")
            self.assertEqual(A.status(*CONNECTION)["state"], "expired")
        self.assertEqual(self.request.call_count, 4)

    def test_reject_token_escalation_or_incomplete_grant(self):
        for update in ({"scope": "files.write"}, {"expires_in": -1}, {"access_token": "bad\nheader"}):
            self.request.side_effect = [PROTECTED, META, dict(TOKEN, **update)]
            self.assertFalse(self.callback(self.login()))
            self.assertFalse(self.vault)

    def test_loopback_bind_denied(self):
        self.local.side_effect = PermissionError("unavailable")
        with self.assertRaises(A.ConnectorError):
            self.login()
        self.assertEqual(A.status(*CONNECTION)["state"], "signed_out")

    def test_vault_unavailable(self):
        with mock.patch.object(self.vault, "get", side_effect=OSError("locked")):
            with self.assertRaises(A.ConnectorError):
                A.resolver(*CONNECTION)
            self.assertFalse(self.callback(self.login()))
        self.assertFalse(self.vault)

    def test_callback_origin_path_and_cache(self):
        import socket
        self.server.finish = mock.Mock(return_value=True)
        def callback(path, host):
            client, backend = socket.socketpair()
            with client, backend:
                client.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
                A._Callback(backend, ("127.0.0.1", 40000), self.server)
                return client.recv(2048)
        self.assertIn(b"404", callback("/oauth/callback", "example.org"))
        self.assertIn(b"404", callback("/other", "127.0.0.1:49313"))
        self.server.finish.assert_not_called()
        response = callback("/oauth/callback?code=temporary", "127.0.0.1:49313")
        self.assertIn(b"200", response)
        self.assertIn(b"no-store", response)
        self.assertNotIn(b"temporary", response)
        self.server.finish.assert_called_once_with("code=temporary")


if __name__ == "__main__":
    unittest.main()

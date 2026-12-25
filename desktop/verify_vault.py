"""Verify the in-process credential bridge using synthetic secrets.

Pass the Cargo output directory. The OS store round trip runs only on an
explicitly opted-in disposable CI runner, using a random throwaway account.
"""
from __future__ import annotations

import ctypes as c
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import credential_store as vault


class Vault(unittest.TestCase):
    def test_real_abi_rejects_invalid_operation_and_account(self):
        # Neither call has a valid dispatch operation and identity pair.
        call = vault._library(library)
        self.assertEqual(call(0, b"0" * 64, 64, None, 0), -1)
        self.assertEqual(call(3, b"g" * 64, 64, None, 0), -1)
        self.assertEqual(call(2, None, 0, None, 0), -1)

    def test_chunk_lifecycle_uses_existing_digests_and_wipes_buffers(self):
        account = "sample/会議/parts:0"
        digest = hashlib.sha256(account.encode()).hexdigest().encode("ascii")
        saved, buffers = {}, []

        def exchange(op, key, n, buf, length):
            self.assertEqual((key, n), (digest, 64))
            if op == 3:
                self.assertEqual((buf, length), (None, 0))
                saved.pop(key, None)
                return 0
            buffers.append(buf)
            if op == 2:
                saved[key] = bytes(buf)
                return 0
            self.assertEqual((op, length), (1, 2560))
            secret = saved.get(key, b"")
            c.memmove(buf, secret, len(secret))
            return len(secret)

        with patch.object(vault, "_NATIVE", exchange):
            self.assertEqual(vault.get(account), "")
            for secret in ("x" * 2560, "次の認証"):
                vault.set_secret(account, secret)
                self.assertEqual(vault.get(account), secret)
            with self.assertRaises(ValueError):
                vault.set_secret(account, "あ" * 1000)
            vault.remove(account)
            self.assertEqual(vault.get(account), "")
            vault.remove(account)
        self.assertTrue(buffers)
        self.assertTrue(all(not any(buf) for buf in buffers))

    def test_denials_never_retry_on_the_source_adapter(self):
        with patch.object(vault, "_mac", side_effect=AssertionError("unexpected source operation")), \
             patch.object(vault, "_windows", side_effect=AssertionError("unexpected source operation")), \
             patch.object(sys, "_dandori_store", Path("worker"), create=True):
            for call in (None, lambda *_: -2, lambda *_: 2561):
                with patch.object(vault, "_NATIVE", call):
                    with self.assertRaises(OSError):
                        vault.get("test")
                    with self.assertRaises(OSError) as exc:
                        vault.set_secret("test", "unavailable-value")
                    self.assertNotIn("unavailable-value", str(exc.exception))

    def test_bad_buffer_never_reaches_the_store(self):
        with patch.object(vault, "_NATIVE") as call:
            for op in ("delete", "read"):
                with self.assertRaises(ValueError):
                    vault._native("0" * 64, op, b"unexpected")
            call.assert_not_called()

    def test_only_sealed_bundle_locations_are_used(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            exe = root / "MacOS" / "DANDORI" if sys.platform == "darwin" else root / "DANDORI.exe"
            exe.parent.mkdir(exist_ok=True)
            exe.touch()
            expected = (root / "Frameworks" if sys.platform == "darwin" else root) / library.name
            expected.parent.mkdir(exist_ok=True)
            with patch.object(sys, "_dandori_store", Path("worker"), create=True), \
                 patch.object(sys, "executable", str(exe)), patch.object(sys, "frozen", True, create=True), \
                 patch.object(vault, "_library") as load, patch.object(vault, "_NATIVE", None):
                with self.assertRaises(OSError):
                    vault.activate_bundled()
                if sys.platform == "darwin":
                    expected.symlink_to(library)
                    with self.assertRaises(OSError):
                        vault.activate_bundled()
                    expected.unlink()
                load.assert_not_called()
                expected.touch()
                vault.activate_bundled()
                load.assert_called_once_with(expected)
                self.assertIs(vault._NATIVE, load.return_value)

    @unittest.skipUnless(os.getenv("DANDORI_CI_CREDENTIAL_TEST") == "1" and os.getenv("CI") == "true",
                         "disposable CI runner only")
    def test_cross_binding_roundtrip(self):
        key = "smoke/" + uuid.uuid4().hex
        call = vault._library(library)
        self.assertEqual(vault.get(key), "")
        try:
            vault.set_secret(key, "before")
            with patch.object(vault, "_NATIVE", call):
                self.assertEqual(vault.get(key), "before")
                vault.set_secret(key, "更新")
            self.assertEqual(vault.get(key), "更新")
            with patch.object(vault, "_NATIVE", call):
                vault.remove(key)
                vault.remove(key)
                self.assertEqual(vault.get(key), "")
                vault.set_secret(key, "new")
            self.assertEqual(vault.get(key), "new")
        finally:
            vault.remove(key)


if __name__ == "__main__":
    folder = Path(sys.argv.pop(1)).resolve(strict=True)
    library = folder / ("dandori_vault.dll" if os.name == "nt" else "libdandori_vault.dylib")
    unittest.main()

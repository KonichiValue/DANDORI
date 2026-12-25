"""Offline acceptance tests for the private HTTPS connector process."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import connector_http as transport


def untrusted_server(folder):
    """Disposable loopback-only certificate outside the system trust store."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=5))
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(cert.public_bytes(pem))
    key_file.write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    return context, cert_file


def session(endpoint="https://127.0.0.1/mcp", timeout=8):
    return transport.Session({"id": "test", "endpoint": endpoint},
                             lambda *args: "test-token", timeout=timeout)


class Transport(unittest.TestCase):
    def test_invalid_inputs_never_echo_token_or_endpoint(self):
        for line, code in (
            (b'{"token":"sensitive", "endpoint":"http://127.0.0.1"}', 4),
            (b'{"token":"sensitive", "endpoint":"https://u:p@localhost"}', 4),
            (b'X' * (1024 * 1024 + 1), 3),
        ):
            result = subprocess.run([str(sys._dandori_store), "--transport"],
                                    input=line + b"\n", capture_output=True, timeout=8)
            self.assertEqual((code, b"", b""),
                             (result.returncode, result.stdout, result.stderr))

    def test_real_worker_refuses_untrusted_loopback_and_never_falls_back(self):
        with tempfile.TemporaryDirectory() as td, socket.socket() as listener:
            context, cert = untrusted_server(Path(td))
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(12)
            port = listener.getsockname()[1]

            def accept():
                with listener.accept()[0] as conn:
                    conn.settimeout(5)
                    with self.assertRaises(ssl.SSLError):
                        with context.wrap_socket(conn, server_side=True):
                            pass

            with ThreadPoolExecutor(1) as pool:
                handshake = pool.submit(accept)
                with (mock.patch.dict(os.environ, SSL_CERT_FILE=str(cert),
                                      HTTPS_PROXY="http://127.0.0.1:1"),
                      mock.patch.object(transport.http.client, "HTTPSConnection",
                                        side_effect=AssertionError("Unexpected fallback")),
                      self.assertRaises(transport.ConnectorError) as error,
                      session(f"https://127.0.0.1:{port}/mcp") as client):
                    client.request("tools/list", {})
                self.assertEqual("network", error.exception.code)
                handshake.result(timeout=12)
            self.assertNotIn("test-token", str(error.exception))
            self.assertNotIn("127.0.0.1", str(error.exception))

    def test_one_worker_for_json_and_sse_and_no_token_in_arguments(self):
        process = mock.MagicMock()
        process.stdin = io.BytesIO()
        frames = []
        for i in (1, 2):
            data = json.dumps({"jsonrpc": "2.0", "id": i, "result": {"tools": []}}).encode()
            body = data if i == 1 else b"data: " + data + b"\n\n"
            media = "application/json" if i == 1 else "text/event-stream"
            frames.append(json.dumps({"status": 200, "body": base64.b64encode(body).decode(),
                                      "media": media, "retry_after": "", "session": False}))
        process.stdout = io.BytesIO(("\n".join(frames) + "\n").encode())
        with (mock.patch.object(transport.subprocess, "Popen", return_value=process) as launch,
              session() as client):
            for _ in range(2):
                self.assertEqual({"tools": []}, client.request("tools/list", {}))
            header, *lines = process.stdin.getvalue().splitlines()
        launch.assert_called_once()
        endpoint = "https://127.0.0.1/mcp"
        self.assertEqual({"token": "test-token", "endpoint": endpoint}, json.loads(header))
        self.assertEqual(len(lines), 2)
        self.assertNotIn(b"test-token", b"".join(lines))
        self.assertNotIn("test-token", str(launch.call_args))
        self.assertNotIn(endpoint, str(launch.call_args))
        self.assertIn("--transport", launch.call_args.args[0])
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)

    def test_worker_failure_is_never_retried(self):
        for code, kind in [(1, "network"), (2, "timeout"), (3, "limit"), (4, "protocol")]:
            process = mock.MagicMock()
            process.stdout.readline.return_value = b""
            process.wait.return_value = code
            with (mock.patch.object(transport.subprocess, "Popen", return_value=process) as launch,
                  self.assertRaises(transport.ConnectorError) as error,
                  session() as client):
                client.request("tools/list", {})
            self.assertEqual(kind, error.exception.code)
            launch.assert_called_once()
            self.assertEqual(2, process.stdin.write.call_count)

    def test_expired_session_never_launches(self):
        with (mock.patch.object(transport.subprocess, "Popen") as launch,
              self.assertRaises(transport.ConnectorError) as error):
            session(timeout=0)
        self.assertEqual("timeout", error.exception.code)
        launch.assert_not_called()


if __name__ == "__main__":
    binary = Path(sys.argv.pop(1))
    if sys.platform == "win32" and binary.suffix != ".exe":
        binary = binary.with_suffix(".exe")
    sys._dandori_store = binary.resolve(strict=True)
    unittest.main()

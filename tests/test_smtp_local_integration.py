"""Real SMTP-over-TLS wire to a loopback-only test server, no external email."""

import asyncio
import ipaddress
import os
import queue
import socketserver
import ssl
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app.core.config import Settings
from app.reporting.email import EmailCallReporter
from app.reporting.outbox import ReportOutbox
from app.reporting.report import report_call
from tests.test_reporting import make_deps


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_postgres_outbox_to_real_loopback_smtp_tls(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "test.crt", tmp_path / "test.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    trusted_context = ssl.create_default_context(cafile=str(cert_path))
    monkeypatch.setattr("app.reporting.email.ssl.create_default_context", lambda: trusted_context)
    captured = queue.Queue()

    class SMTPHandler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 localhost test SMTP\r\n")
            while line := self.rfile.readline():
                command = line.split(b" ", 1)[0].strip().upper()
                if command in (b"EHLO", b"HELO"):
                    self.wfile.write(b"250-localhost\r\n250 AUTH PLAIN\r\n")
                elif command == b"AUTH":
                    self.wfile.write(b"235 authenticated\r\n")
                elif command == b"DATA":
                    self.wfile.write(b"354 send data\r\n")
                    lines = []
                    while (data := self.rfile.readline()) not in (b".\r\n", b""):
                        lines.append(data)
                    captured.put(b"".join(lines))
                    self.wfile.write(b"250 accepted\r\n")
                elif command == b"QUIT":
                    self.wfile.write(b"221 bye\r\n")
                    return
                else:
                    self.wfile.write(b"250 ok\r\n")

    with socketserver.TCPServer(("127.0.0.1", 0), SMTPHandler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
            outbox = ReportOutbox(dsn)
            await outbox.initialize()
            deps = make_deps(
                Settings(
                    realtime_voice_api_key="fake", call_state_database_url=dsn, call_log_path=None
                )
            )
            deps.call = replace(deps.call, call_id=uuid4().hex)
            deps.intake.caller_name = "Corrected test caller"
            deps.intake.issue_summary = "Test furnace issue"
            deps.reporter = EmailCallReporter(
                to=["test-recipient@example.test"],
                username="test-sender@example.test",
                password="disposable-test-only",
                host="127.0.0.1",
                port=server.server_address[1],
                dry_run=False,
            )
            await report_call(deps)
            message = captured.get_nowait().decode()
            assert "Corrected test caller" in message
            assert "Test furnace issue" in message
            assert "test-recipient@example.test" in message
            saved = await outbox.read(deps.call.tenant_id, deps.call.call_id)
            assert set(saved[1].values()) == {"accepted"}
            await report_call(deps)
            assert captured.empty(), "Accepted report must not send twice"
        finally:
            await asyncio.to_thread(server.shutdown)
            thread.join(timeout=2)

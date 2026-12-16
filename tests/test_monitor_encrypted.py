from datetime import datetime, timedelta, timezone
import http.server
import ipaddress
import socket
import ssl
import struct
import threading

import dns.message
import dns.rrset
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from dns_benchmark.monitor import Check, Resolver, probe


@pytest.fixture
def certificate(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
            .not_valid_after(now+timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.DNSName("monitor.corp.test")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path/"ca.pem", tmp_path/"key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


def response(wire):
    request = dns.message.from_wire(wire)
    result = dns.message.make_response(request)
    result.answer.append(dns.rrset.from_text(request.question[0].name, 60, "IN", "A", "192.0.2.80"))
    return result.to_wire()


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
@pytest.mark.parametrize("wrong_name", [False, True])
def test_real_dot_validates_the_endpoint_certificate(certificate, wrong_name, address):
    cert, key = certificate
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    errors = []
    with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET) as server:
        try:
            server.bind((address, 0))
        except OSError as exc:
            pytest.skip(f"Loopback unavailable: {exc}")
        server.listen(1)
        server.settimeout(2)
        def exact(connection, count):
            value = b""
            while len(value) < count:
                part = connection.recv(count-len(value))
                if not part:
                    raise EOFError
                value += part
            return value
        def serve():
            try:
                client, _ = server.accept()
                with client, context.wrap_socket(client, server_side=True) as connection:
                    length = struct.unpack("!H", exact(connection, 2))[0]
                    wire = response(exact(connection, length))
                    connection.sendall(struct.pack("!H", len(wire))+wire)
            except ssl.SSLError:
                if not wrong_name:
                    errors.append("Unexpected TLS handshake failure")
            except Exception as exc:
                errors.append(str(exc))
        thread = threading.Thread(target=serve)
        thread.start()
        resolver = Resolver("HQ", address, transport="tls", tls_name="wrong.example" if wrong_name else "localhost",
                            tls_port=server.getsockname()[1], ca_file=str(cert))
        result = probe(resolver, Check("Web", "web.corp.example"), 1)
        thread.join(timeout=3)
    assert not errors
    assert result.healthy is not wrong_name
    if wrong_name:
        assert result.status == "ERROR" and result.latency_ms is None
    else:
        assert result.transport == "tls" and result.answers == ("192.0.2.80",)


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_real_doh_uses_explicit_ip_with_validated_https(certificate, monkeypatch, address):
    import dns.query
    if not dns.query.have_doh:
        pytest.skip("Install the encrypted extra for DoH tests")
    cert, key = certificate
    requests = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, self.headers.get("Content-Type")))
            wire = response(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Type", "application/dns-message")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
        def log_message(self, *args):
            pass
    class Server(http.server.HTTPServer):
        address_family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        server = Server((address, 0), Handler)
    except OSError as exc:
        pytest.skip(f"Loopback unavailable: {exc}")
    for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(variable, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.set_alpn_protocols(["http/1.1"])
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        resolver = Resolver("HQ", address, transport="https",
                            https_url=f"https://monitor.corp.test:{server.server_port}/dns-query", ca_file=str(cert))
        result = probe(resolver, Check("Web", "web.corp.example"), 2)
        assert result.healthy and result.transport == "https"
        assert requests == [("/dns-query", "application/dns-message")]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

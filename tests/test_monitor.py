from dataclasses import replace
from datetime import datetime, timedelta, timezone
import csv
import json
import socket
import sqlite3
import struct
import threading

import dns.flags
import dns.message
import dns.rcode
import dns.rrset
import pytest

from dns_benchmark.monitor import (Check, Event, HistoryStore, Monitor, Observation, Profile,
                                  Resolver, Runner, export_samples, probe, report_text,
                                  resolver_rows, target_stats, utc_now)


@pytest.fixture
def dns_server():
    sockets, threads, errors = [], [], []
    def start(ip="127.0.0.1", transport="udp", status="NOERROR", answer=None, truncate=False, port=0, bound_socket=None):
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        server = bound_socket if bound_socket is not None else socket.socket(family, socket.SOCK_STREAM if transport == "tcp" else socket.SOCK_DGRAM)
        try:
            if bound_socket is None:
                server.bind((ip, port))
        except OSError:
            server.close()
            if family == socket.AF_INET6:
                pytest.skip("IPv6 loopback is unavailable")
            raise
        server.settimeout(2)
        sockets.append(server)
        if transport == "tcp":
            server.listen(1)
        def read_exact(connection, length):
            value = b""
            while len(value) < length:
                part = connection.recv(length-len(value))
                if not part:
                    raise EOFError("Short DNS message")
                value += part
            return value
        def respond(wire):
            request = dns.message.from_wire(wire)
            response = dns.message.make_response(request)
            response.set_rcode(dns.rcode.from_text(status))
            if truncate:
                response.flags |= dns.flags.TC
            elif answer is not None and status == "NOERROR":
                question = request.question[0]
                response.answer.append(dns.rrset.from_text(question.name, 60, "IN", question.rdtype, answer))
            return response.to_wire()
        def serve():
            try:
                if transport == "tcp":
                    connection, _ = server.accept()
                    with connection:
                        connection.settimeout(2)
                        length = struct.unpack("!H", read_exact(connection, 2))[0]
                        response = respond(read_exact(connection, length))
                        connection.sendall(struct.pack("!H", len(response)) + response)
                else:
                    request, client = server.recvfrom(65535)
                    server.sendto(respond(request), client)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=serve)
        threads.append(thread)
        thread.start()
        return server.getsockname()[1]
    yield start
    for thread in threads:
        thread.join(timeout=3)
    for server in sockets:
        server.close()
    assert not errors


def profile(**kwargs):
    return Profile((Resolver("HQ", "127.0.0.1", "HQ"),), (Check("Web", "web.corp.example"),), **kwargs)


def sample(healthy=True, latency=5, status=None, timestamp=None, **kwargs):
    return Observation(timestamp or utc_now(), "HQ", "127.0.0.1", "HQ", "IPv4", "Web",
                       "web.corp.example", "A", "udp", status or ("NOERROR" if healthy else "TIMEOUT"),
                       latency if healthy else None, healthy, **kwargs)


@pytest.mark.parametrize("ip,transport,record,answer", [("127.0.0.1", "udp", "AAAA", "2001:db8::80"),
                                                       ("::1", "udp", "A", "192.0.2.80"),
                                                       ("::1", "tcp", "AAAA", "2001:db8::80")])
def test_real_ipv4_ipv6_and_record_family_are_independent(dns_server, ip, transport, record, answer):
    port = dns_server(ip, transport, answer=answer)
    result = probe(Resolver("HQ", ip, transport=transport, port=port), Check("Web", "web.corp.example", record), 1)
    assert result.healthy
    assert result.family == ("IPv6" if ":" in ip else "IPv4")
    assert result.record_type == record and result.answers == (answer,)
    assert result.latency_ms is not None and result.transport == transport


@pytest.mark.parametrize("status", ["NXDOMAIN", "REFUSED", "SERVFAIL"])
def test_wire_response_status_and_latency_are_retained(dns_server, status):
    port = dns_server(status=status)
    result = probe(Resolver("HQ", "127.0.0.1", port=port), Check("Web", "web.corp.example"), 1)
    assert not result.healthy and result.status == status
    assert result.latency_ms is not None


def test_expected_negative_answer_is_success(dns_server):
    port = dns_server(status="NXDOMAIN")
    result = probe(Resolver("HQ", "127.0.0.1", port=port), Check("Negative", "absent.corp.example", expected_status="NXDOMAIN"), 1)
    assert result.healthy and result.answers == ()
    assert target_stats([result])["availability_pct"] == 100


def test_truncated_udp_falls_back_to_tcp_with_actual_transport(dns_server):
    # UDP's ephemeral allocator may choose a Windows TCP-excluded port. Hold
    # both sockets before starting the responders; retry allocation, not probes.
    for _ in range(20):
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            tcp.bind(("127.0.0.1", 0))
            udp.bind(("127.0.0.1", tcp.getsockname()[1]))
            break
        except OSError:
            tcp.close()
            udp.close()
    else:
        pytest.fail("Could not allocate a shared loopback UDP/TCP test port")
    port = dns_server(transport="tcp", answer="192.0.2.80", bound_socket=tcp)
    dns_server(truncate=True, bound_socket=udp)
    result = probe(Resolver("HQ", "127.0.0.1", port=port), Check("Web", "web.corp.example", udp_fallback=True), 1)
    assert result.healthy and result.transport == "tcp-fallback"


def test_strict_udp_never_silently_changes_method(dns_server):
    port = dns_server(truncate=True)
    result = probe(Resolver("HQ", "127.0.0.1", port=port), Check("Web", "web.corp.example"), 1)
    assert result.status == "TRUNCATED" and result.transport == "udp"
    assert not result.healthy and result.latency_ms is not None


def test_noanswer_and_unexpected_address_are_unhealthy(dns_server):
    port = dns_server()
    missing = probe(Resolver("HQ", "127.0.0.1", port=port), Check("Web", "web.corp.example"), 1)
    assert missing.status == "NOANSWER" and not missing.healthy
    port = dns_server(answer="192.0.2.99")
    unexpected = probe(Resolver("HQ", "127.0.0.1", port=port),
                       Check("Web", "web.corp.example", allowed_answers=("192.0.2.80",)), 1)
    assert unexpected.status == "NOERROR" and not unexpected.healthy
    assert "allowed set" in unexpected.detail


def test_timeout_has_no_fake_latency():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
        silent.bind(("127.0.0.1", 0))
        result = probe(Resolver("HQ", "127.0.0.1", port=silent.getsockname()[1]), Check("Web", "web.corp.example"), .02)
    assert result.status == "TIMEOUT" and result.latency_ms is None and not result.healthy


def test_failure_recovery_debouncing_and_slow_state():
    monitor = Monitor(profile(fail_after=3, recover_after=2))
    assert monitor.record(sample()) is None
    assert monitor.record(sample(False)).state == "DEGRADED"
    assert monitor.record(sample(False)) is None
    assert monitor.record(sample(False)).state == "DOWN"
    assert monitor.record(sample(False)) is None
    assert monitor.record(sample()) is None
    assert monitor.record(sample()).state == "RECOVERED"
    assert monitor.record(sample(latency=150)).state == "DEGRADED"
    assert monitor.targets[("HQ", "Web")].failures == 0


def test_bounded_history_statistics_staleness_and_unknown_coverage():
    monitor = Monitor(profile(history_samples=10))
    for value in range(30):
        monitor.record(sample(latency=value))
    stats = resolver_rows(monitor)[0]["stats"]
    assert stats["attempts"] == 10 and stats["median_ms"] == 24.5
    assert stats["iqr_ms"] == 4.5
    assert resolver_rows(monitor, now=datetime.now(timezone.utc)+timedelta(minutes=5))[0]["state"] == "STALE"
    extra = replace(profile(), checks=(Check("Web", "web.corp.example"), Check("Directory", "dc.corp.example")))
    partial = Monitor(extra)
    partial.record(sample())
    assert resolver_rows(partial)[0]["state"] == "UNKNOWN"
    assert resolver_rows(partial, "Web")[0]["state"] == "HEALTHY"


def test_stop_cancels_queued_probes_without_counting_them_as_failures():
    checks = tuple(Check(str(i), f"app{i}.corp.example") for i in range(8))
    monitor = Monitor(replace(profile(workers=1), checks=checks))
    entered, release = threading.Event(), threading.Event()
    calls = []
    def slow(resolver, check, timeout, timestamp):
        calls.append(check.name)
        entered.set()
        assert release.wait(timeout=2)
        return replace(sample(timestamp=timestamp), check=check.name)
    runner = Runner(monitor, probe_fn=slow)
    runner.start()
    assert entered.wait(timeout=1)
    runner.stop()
    release.set()
    runner.thread.join(timeout=3)
    assert not runner.running and runner.error is None
    assert len(calls) == 1 and len(monitor.samples()) == 1


def test_sqlite_round_trip_and_profile_isolation(tmp_path):
    path = tmp_path/"history.sqlite3"
    monitor = Monitor(profile())
    result = sample(False)
    event = monitor.record(result)
    store = HistoryStore(path, profile=monitor.profile)
    store.append([(result, event)])
    store.close()
    restored = Monitor(profile())
    HistoryStore.restore(path, restored)
    assert restored.samples() == [result]
    assert restored.targets[("HQ", "Web")].state == "UNKNOWN"
    assert restored.snapshot()[1] == [event]
    changed = Monitor(replace(profile(), resolvers=(Resolver("HQ", "::1"),)))
    HistoryStore.restore(path, changed)
    assert changed.samples() == []


def test_history_prunes_old_records_and_rejects_unrelated_database(tmp_path):
    path = tmp_path/"history.sqlite3"
    store = HistoryStore(path, retention_days=1, profile=profile())
    old = sample(timestamp=(datetime.now(timezone.utc)-timedelta(days=2)).isoformat())
    current = sample()
    store.append([(old, Event(old.timestamp, "HQ", "Web", "DOWN", "test")), (current, None)])
    assert store.connection.execute("SELECT count(*) FROM samples").fetchone()[0] == 1
    assert store.connection.execute("SELECT count(*) FROM events").fetchone()[0] == 0
    store.close()
    foreign = tmp_path/"foreign.sqlite3"
    with sqlite3.connect(foreign) as connection:
        connection.execute("CREATE TABLE important(value TEXT)")
    before = foreign.read_bytes()
    with pytest.raises(ValueError):
        HistoryStore(foreign)
    assert before == foreign.read_bytes()


def test_profile_validation_roundtrip_and_memory_budget():
    assert Profile.from_dict(profile().to_dict()) == profile()
    with pytest.raises(ValueError):
        replace(profile(), interval_s=float("nan")).validate()
    with pytest.raises(ValueError):
        replace(profile(), resolvers=(Resolver("HQ", "not an IP"),)).validate()
    with pytest.raises(ValueError):
        replace(profile(), checks=(Check("Bad", "a.corp.example", "AAAA", allowed_answers=("192.0.2.80",)),)).validate()
    with pytest.raises(ValueError):
        Profile(tuple(Resolver(str(i), "127.0.0.1") for i in range(32)),
                tuple(Check(str(i), "example.test") for i in range(32))).validate()


def test_exports_include_status_and_no_spreadsheet_formula(tmp_path):
    path = tmp_path/"samples.csv"
    export_samples(path, [sample(answers=("=DANGEROUS()",)), sample(False)])
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0]["answers"] == "'=DANGEROUS()"
    assert rows[1]["latency_ms"] == "" and rows[1]["status"] == "TIMEOUT"
    monitor = Monitor(profile())
    monitor.record(sample(False))
    report = report_text(monitor)
    assert "Investigate Web" in report and "not wall-clock uptime" in report


def test_headless_final_events_and_health_exit_code(tmp_path, monkeypatch, capsys):
    from dns_benchmark import monitor_cli
    path = tmp_path/"profile.json"
    path.write_text(json.dumps(profile().to_dict()), encoding="utf-8")
    def failed(resolver, check, timeout, timestamp):
        return sample(False, timestamp=timestamp)
    monkeypatch.setattr(monitor_cli, "Runner", lambda monitor, database, **options: Runner(monitor, database, failed, **options))
    code = monitor_cli.main(["--profile", str(path), "--rounds", "1", "--json-events", "--fail-on-unhealthy"])
    assert code == 2
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(events) == 1 and events[0]["state"] == "DEGRADED"


def test_each_domain_selected_method_has_independent_history():
    checks = (Check("Web", "web.corp.example", transports=("udp", "tcp")),)
    monitor = Monitor(replace(profile(), checks=checks))
    calls = []
    def fake(resolver, check, timeout, timestamp):
        calls.append((resolver.transport, check.name))
        return replace(sample(timestamp=timestamp, latency=5 if resolver.transport == "udp" else 15),
                       check=check.name, transport=resolver.transport, requested_transport=resolver.transport)
    monitor.poll_round(threading.Event(), fake)
    assert set(monitor.targets) == {("HQ", "Web [UDP]"), ("HQ", "Web [TCP]")}
    assert monitor.targets[("HQ", "Web [UDP]")].samples[0].latency_ms == 5
    assert monitor.targets[("HQ", "Web [TCP]")].samples[0].latency_ms == 15


def test_dnssec_do_request_and_ad_expectation(monkeypatch):
    import dns.query
    requests = []
    def reply(message, address, **kwargs):
        requests.append(message)
        result = dns.message.make_response(message)
        result.answer.append(dns.rrset.from_text(message.question[0].name, 60, "IN", "A", "192.0.2.80"))
        return result
    monkeypatch.setattr(dns.query, "udp", reply)
    check = Check("Signed", "signed.corp.example", dnssec=True, require_ad=True)
    result = probe(Resolver("HQ", "127.0.0.1"), check)
    assert requests[0].ednsflags & dns.flags.DO
    assert not result.healthy and result.dnssec_requested and not result.authenticated_data
    assert "AD" in result.detail
    def authenticated(message, address, **kwargs):
        result = reply(message, address, **kwargs)
        result.flags |= dns.flags.AD
        return result
    monkeypatch.setattr(dns.query, "udp", authenticated)
    result = probe(Resolver("HQ", "127.0.0.1"), check)
    assert result.healthy and result.authenticated_data


def test_answer_change_and_recovery_events_are_both_persisted(tmp_path):
    monitor = Monitor(profile(fail_after=1, recover_after=1))
    monitor.record(sample(answers=("192.0.2.1",)))
    monitor.record(sample(False))
    current = sample(answers=("192.0.2.2",))
    events = monitor.record_events(current)
    assert [event.state for event in events] == ["RECOVERED", "ANSWER_CHANGED"]
    store = HistoryStore(tmp_path/"events.sqlite3", profile=monitor.profile)
    store.append([(current, events)])
    assert store.connection.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    store.close()


def test_option_outcomes_distinguish_request_ad_and_retry():
    from dns_benchmark.monitor import option_results
    check = Check("Signed", "signed.corp.example", dnssec=True, require_ad=True, udp_fallback=True)
    reply = replace(sample(), dnssec_requested=True, authenticated_data=False, requested_transport="udp")
    assert option_results(reply, check) == {"DNSSEC request (DO)": "Pass", "Require AD": "Fail", "UDP retry": "Not exercised"}
    retry = replace(reply, transport="tcp-fallback", authenticated_data=True)
    assert set(option_results(retry, check).values()) == {"Pass"}
    failed_retry = replace(retry, status="TIMEOUT", latency_ms=None)
    assert set(option_results(failed_retry, check).values()) == {"Fail"}
    tcp = replace(reply, requested_transport="tcp", transport="tcp")
    assert "UDP retry" not in option_results(tcp, check)
    assert option_results(reply, Check("Plain", "plain.corp.example")) == {}


def test_failure_reasons_distinguish_rcode_ad_and_failed_retry():
    from dns_benchmark.monitor import failure_reason
    check = Check("App", "app.corp.example", dnssec=True, require_ad=True, udp_fallback=True)
    failed = replace(sample(False), status="REFUSED", latency_ms=5, detail="")
    assert failure_reason(failed, check) == "Expected NOERROR; received REFUSED."
    missing_ad = replace(failed, status="NOERROR", dnssec_requested=True, authenticated_data=False)
    assert "did not assert authenticated data" in failure_reason(missing_ad, check, "Require AD")
    retry = replace(failed, status="TIMEOUT", latency_ms=None, requested_transport="udp", transport="tcp-fallback", detail="Timed out")
    assert failure_reason(retry, check, "UDP retry") == "TCP retry failed: Timed out"
    assert failure_reason(replace(missing_ad, healthy=True), check) == ""

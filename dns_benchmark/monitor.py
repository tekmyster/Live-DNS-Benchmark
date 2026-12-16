"""Bounded, configuration-only DNS monitoring for corporate resolver fleets."""

from collections import deque
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import csv
import hashlib
import ipaddress
import json
import math
from pathlib import Path
import sqlite3
import ssl
import threading
import time
from urllib.parse import urlsplit

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.query
import dns.rcode
import dns.rdatatype

from .core import Measurement, positive_float, summarize, validate_domains

RECORD_TYPES = ("A", "AAAA", "CNAME", "MX", "NS", "SOA", "SRV", "TXT", "PTR", "CAA", "DNSKEY", "DS", "RRSIG")
TRANSPORTS = ("udp", "tcp", "tls", "https")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Resolver:
    name: str
    address: str
    site: str = ""
    transport: str = "udp"
    port: int = 53
    tls_name: str = ""
    tls_port: int = 853
    https_url: str = ""
    ca_file: str = ""

    @property
    def family(self):
        return f"IPv{ipaddress.ip_address(self.address).version}"


@dataclass(frozen=True)
class Check:
    name: str
    domain: str
    record_type: str = "A"
    expected_status: str = "NOERROR"
    allowed_answers: tuple[str, ...] = ()
    transports: tuple[str, ...] = ()
    dnssec: bool = False
    require_ad: bool = False
    udp_fallback: bool = False


@dataclass(frozen=True)
class Profile:
    resolvers: tuple[Resolver, ...]
    checks: tuple[Check, ...]
    interval_s: float = 5.0
    timeout_s: float = 2.0
    slow_ms: float = 100.0
    fail_after: int = 3
    recover_after: int = 2
    history_samples: int = 720
    workers: int = 8
    retention_days: int = 30

    def validate(self):
        if not 1 <= len(self.resolvers) <= 32 or not 1 <= len(self.checks) <= 32:
            raise ValueError("Configure 1–32 resolvers and 1–32 checks.")
        for group in (self.resolvers, self.checks):
            names = [item.name for item in group]
            if any(not isinstance(name, str) or not name.strip() or len(name) > 80 for name in names):
                raise ValueError("Names must contain 1–80 characters.")
            if len(set(names)) != len(names):
                raise ValueError("Resolver names and check names must each be unique.")
        for resolver in self.resolvers:
            ipaddress.ip_address(resolver.address)
            if resolver.transport not in TRANSPORTS:
                raise ValueError("Unsupported resolver transport.")
            if any(type(port) is not int or not 1 <= port <= 65535 for port in (resolver.port, resolver.tls_port)):
                raise ValueError("Resolver port must be between 1 and 65535.")
        for check in self.checks:
            validate_domains([check.domain])
            if check.record_type not in RECORD_TYPES:
                raise ValueError("Unsupported DNS record type.")
            if check.expected_status not in ("NOERROR", "NXDOMAIN", "SERVFAIL"):
                raise ValueError("Expected response must be NOERROR, NXDOMAIN or SERVFAIL.")
            if any(method not in TRANSPORTS for method in check.transports) or len(set(check.transports)) != len(check.transports):
                raise ValueError("Choose distinct UDP, TCP, TLS or HTTPS methods.")
            if any(type(value) is not bool for value in (check.dnssec, check.require_ad, check.udp_fallback)):
                raise ValueError("DNSSEC options must be checkboxes (true/false).")
            if check.require_ad and (not check.dnssec or check.expected_status == "SERVFAIL"):
                raise ValueError("Require AD needs DNSSEC enabled and a positive or negative authenticated response.")
            for resolver in self.resolvers:
                methods = check.transports or (resolver.transport,)
                if "tls" in methods and not resolver.tls_name.strip():
                    raise ValueError(f"Configure a TLS certificate name for resolver {resolver.name} before selecting DoT.")
                if "https" in methods:
                    url = urlsplit(resolver.https_url)
                    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
                        raise ValueError(f"Configure an HTTPS DNS URL without embedded credentials for {resolver.name} before selecting DoH.")
                if resolver.ca_file and any(method in ("tls", "https") for method in methods) and not Path(resolver.ca_file).is_file():
                    raise ValueError(f"CA bundle file not found for {resolver.name}.")
            if check.allowed_answers and (check.record_type not in ("A", "AAAA") or
                                          check.expected_status != "NOERROR"):
                raise ValueError("Allowed addresses apply only to positive A/AAAA checks.")
            for answer in check.allowed_answers:
                version = ipaddress.ip_address(answer).version
                if version != (4 if check.record_type == "A" else 6):
                    raise ValueError("Allowed address family must match the record type.")
        for value in (self.interval_s, self.timeout_s, self.slow_ms):
            positive_float(value)
        limits = ((self.fail_after, 1, 100), (self.recover_after, 1, 100),
                  (self.history_samples, 10, 10000), (self.workers, 1, 32),
                  (self.retention_days, 1, 3650))
        if any(type(value) is not int or not low <= value <= high for value, low, high in limits):
            raise ValueError("Invalid failure/recovery threshold, history, workers or retention.")
        channels = sum(len(check.transports or (resolver.transport,)) for resolver in self.resolvers for check in self.checks)
        if channels * self.history_samples > 200000:
            raise ValueError("Reduce checks or history so at most 200,000 samples are held in memory.")
        return self

    @classmethod
    def from_dict(cls, data):
        if data.get("schema_version") != 1:
            raise ValueError("Unsupported monitor profile version; expected schema_version 1.")
        try:
            resolvers = tuple(Resolver(**value) for value in data["resolvers"])
            checks = tuple(Check(**{**value, "allowed_answers": tuple(value.get("allowed_answers", [])),
                                   "transports": tuple(value.get("transports", []))})
                           for value in data["checks"])
            return cls(resolvers, checks, **data.get("monitor", {})).validate()
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid monitor profile: {exc}") from exc

    def to_dict(self):
        options = asdict(self)
        resolvers, checks = options.pop("resolvers"), options.pop("checks")
        return {"schema_version": 1, "resolvers": resolvers, "checks": checks, "monitor": options}

    @classmethod
    def load(cls, path):
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8-sig")))


@dataclass(frozen=True)
class Observation:
    timestamp: str
    resolver: str
    address: str
    site: str
    family: str
    check: str
    domain: str
    record_type: str
    transport: str
    status: str
    latency_ms: float | None
    healthy: bool
    answers: tuple[str, ...] = ()
    detail: str = ""
    requested_transport: str = ""
    dnssec_requested: bool = False
    authenticated_data: bool = False
    cycle_id: str = ""


def _direct_https(message, resolver, timeout_s, context):
    """Keep DoH pinned to the chosen IP and independent of environment proxies.

    dnspython's public session API does not apply bootstrap_address to a supplied
    HTTPX session. Isolate its bootstrap transport adapter here, cover it with real
    wire/proxy tests, and bound the supported encrypted extra to tested 2.8 APIs.
    """
    import httpx
    transport = dns.query._HTTPTransport(verify=context, bootstrap_address=resolver.address,
                                         http1=True, http2=True)
    try:
        with httpx.Client(transport=transport, verify=context, http1=True, http2=True, trust_env=False) as session:
            return dns.query.https(message, resolver.https_url, timeout=timeout_s,
                                   bootstrap_address=resolver.address, verify=context, session=session,
                                   http_version=dns.query.HTTPVersion.H2)
    except httpx.TimeoutException as exc:
        raise dns.exception.Timeout from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise dns.exception.DNSException("HTTPS DNS request failed: " + str(exc)[:500]) from exc


def probe(resolver, check, timeout_s=2.0, timestamp=None):
    """Probe only the explicit literal IP/name. NXDOMAIN is timed and evaluated."""
    timestamp = timestamp or utc_now()
    message = dns.message.make_query(dns.name.from_text(check.domain), check.record_type,
                                    want_dnssec=check.dnssec)
    started = time.perf_counter()
    transport, latency, answers, detail = resolver.transport, None, (), ""
    authenticated = False
    try:
        if resolver.transport == "tls":
            context = ssl.create_default_context(cafile=resolver.ca_file or None)
            started = time.perf_counter()
            response = dns.query.tls(message, resolver.address, port=resolver.tls_port, timeout=timeout_s,
                                     server_hostname=resolver.tls_name, ssl_context=context)
        elif resolver.transport == "https":
            context = ssl.create_default_context(cafile=resolver.ca_file or None)
            started = time.perf_counter()
            response = _direct_https(message, resolver, timeout_s, context)
        elif resolver.transport == "tcp":
            response = dns.query.tcp(message, resolver.address, port=resolver.port, timeout=timeout_s)
        else:
            try:
                response = dns.query.udp(message, resolver.address, port=resolver.port,
                                         timeout=timeout_s, raise_on_truncation=True)
            except dns.message.Truncated:
                if not check.udp_fallback:
                    raise
                transport = "tcp-fallback"
                remaining = timeout_s - (time.perf_counter() - started)
                if remaining <= 0:
                    raise dns.exception.Timeout
                response = dns.query.tcp(message, resolver.address, port=resolver.port, timeout=remaining)
        latency = (time.perf_counter() - started) * 1000
        status = dns.rcode.to_text(response.rcode())
        authenticated = bool(response.flags & dns.flags.AD)
        wanted = dns.rdatatype.from_text(check.record_type)
        answers = tuple(str(record) for rrset in response.answer if rrset.rdtype == wanted for record in rrset)
        if status == "NOERROR" and not answers:
            status = "NOANSWER"
    except dns.message.Truncated:
        latency = (time.perf_counter() - started) * 1000
        status, detail = "TRUNCATED", "UDP response was truncated; TCP is required for the complete answer."
    except dns.exception.Timeout:
        status, detail = "TIMEOUT", "The DNS query did not complete within the configured timeout."
    except (OSError, dns.exception.DNSException) as exc:
        status, detail = "ERROR", str(exc)
    healthy = status == check.expected_status
    if healthy and check.allowed_answers:
        allowed = {str(ipaddress.ip_address(value)) for value in check.allowed_answers}
        observed = {str(ipaddress.ip_address(value)) for value in answers}
        healthy = bool(observed) and observed <= allowed
        if not healthy:
            detail = "Response contains an address outside the configured allowed set."
    elif not healthy and not detail:
        detail = f"Expected {check.expected_status}; received {status}."
    if healthy and check.require_ad and not authenticated:
        healthy = False
        detail = "Resolver did not assert authenticated data (AD) for this DNSSEC check."
    return Observation(timestamp, resolver.name, resolver.address, resolver.site, resolver.family,
                       check.name, check.domain, check.record_type, transport, status, latency,
                       healthy, answers, detail, resolver.transport, check.dnssec, authenticated)


@dataclass(frozen=True)
class Event:
    timestamp: str
    resolver: str
    check: str
    state: str
    detail: str


def option_results(sample, check):
    """Observable option outcomes, without claiming local DNSSEC validation.

    DO proves a DNSSEC request received a complete DNS reply, not signature
    validity. A retry is exercised only after a truncated UDP response.
    """
    reply = sample.status not in ("TIMEOUT", "ERROR", "TRUNCATED") and sample.latency_ms is not None
    results = {}
    if check.dnssec:
        results["DNSSEC request (DO)"] = "Pass" if reply and sample.dnssec_requested else "Fail"
    if check.require_ad:
        results["Require AD"] = "Pass" if reply and sample.authenticated_data else "Fail"
    if check.udp_fallback and (sample.requested_transport or sample.transport) in ("udp", "tcp-fallback"):
        results["UDP retry"] = ("Pass" if reply else "Fail") if sample.transport == "tcp-fallback" else "Not exercised"
    return results


def failure_reason(sample, check, option="DNS check"):
    """Describe the measured failure, separately from debounced target health."""
    if option != "DNS check":
        if option_results(sample, check).get(option) != "Fail":
            return ""
        if option == "DNSSEC request (DO)" and not sample.dnssec_requested:
            return "The query did not request DNSSEC data (DO)."
        if sample.status in ("TIMEOUT", "ERROR", "TRUNCATED") or sample.latency_ms is None:
            prefix = "TCP retry failed" if option == "UDP retry" else "No complete DNS reply to evaluate " + option
            return f"{prefix}: {sample.detail or sample.status}"
        if option == "Require AD":
            return "The resolver did not assert authenticated data (AD)."
        return f"{option} failed: {sample.detail or sample.status}"
    if sample.healthy:
        return ""
    if sample.detail:
        return sample.detail
    if sample.status != check.expected_status:
        return f"Expected {check.expected_status}; received {sample.status}."
    if check.require_ad and not sample.authenticated_data:
        return "The resolver did not assert authenticated data (AD)."
    if check.allowed_answers:
        return "The DNS answer did not match the configured allowed addresses."
    return "The response failed the configured DNS check."


@dataclass
class TargetState:
    state: str = "UNKNOWN"
    failures: int = 0
    recoveries: int = 0
    samples: deque = field(default_factory=deque)


class Monitor:
    def __init__(self, profile):
        self.profile = profile.validate()
        self.lock = threading.RLock()
        self.jobs = []
        for resolver in profile.resolvers:
            for check in profile.checks:
                for method in check.transports or (resolver.transport,):
                    suffix = f" [{method.upper()}{' + DNSSEC' if check.dnssec else ''}]" if check.transports else ""
                    self.jobs.append((replace(resolver, transport=method), replace(check, name=check.name+suffix)))
        keys = [(r.name, c.name) for r, c in self.jobs]
        if len(set(keys)) != len(keys):
            raise ValueError("Check names create ambiguous method labels; use different names.")
        self.targets = {key: TargetState(samples=deque(maxlen=profile.history_samples)) for key in keys}
        self.check_labels = tuple(dict.fromkeys(c.name for _, c in self.jobs))
        self.events = deque(maxlen=1000)
        self.rounds = 0
        self.completed_in_cycle = 0
        self.total_in_cycle = len(self.targets)

    def record_events(self, sample):
        with self.lock:
            target = self.targets[(sample.resolver, sample.check)]
            previous_answer = next((value for value in reversed(target.samples)
                                    if value.healthy and value.status == "NOERROR"), None)
            target.samples.append(sample)
            previous = target.state
            events = []
            if not sample.healthy:
                target.failures += 1
                target.recoveries = 0
                target.state = "DOWN" if target.failures >= self.profile.fail_after else "DEGRADED"
                reason = sample.detail or sample.status
            elif sample.latency_ms is not None and sample.latency_ms > self.profile.slow_ms:
                target.failures = target.recoveries = 0
                target.state, reason = "DEGRADED", f"Response exceeded {self.profile.slow_ms:g} ms."
            else:
                target.failures = 0
                target.recoveries += 1
                if previous in ("UNKNOWN", "HEALTHY") or target.recoveries >= self.profile.recover_after:
                    target.state = "HEALTHY"
                reason = "Configured DNS check is healthy."
            if previous != target.state and not (previous == "UNKNOWN" and target.state == "HEALTHY"):
                state = "RECOVERED" if target.state == "HEALTHY" else target.state
                event = Event(sample.timestamp, sample.resolver, sample.check, state, reason)
                events.append(event)
            if previous_answer and sample.healthy and sample.status == "NOERROR":
                canonical = lambda values: tuple(sorted(value.lower() if sample.record_type in
                    ("CNAME", "MX", "NS", "SOA", "SRV", "PTR") else value for value in values))
                if canonical(previous_answer.answers) != canonical(sample.answers):
                    events.append(Event(sample.timestamp, sample.resolver, sample.check, "ANSWER_CHANGED",
                                        "DNS answer set changed; inspect the timestamped responses."))
            self.events.extend(events)
            return events

    def record(self, sample):
        events = self.record_events(sample)
        return events[0] if events else None

    def snapshot(self):
        with self.lock:
            return {key: (value.state, list(value.samples)) for key, value in self.targets.items()}, list(self.events)

    def samples(self):
        targets, _ = self.snapshot()
        return sorted((sample for _, values in targets.values() for sample in values),
                      key=lambda sample: (sample.timestamp, sample.resolver, sample.check))

    def event_snapshot(self):
        with self.lock:
            return list(self.events)

    def poll_round(self, stop, probe_fn=probe, store=None, event_sink=None):
        """Commit only completed probes. Queued probes never run after Stop."""
        timestamp = utc_now()
        completed = []
        with self.lock:
            self.completed_in_cycle = 0

        def work(resolver, check):
            if stop.is_set():
                return None
            result = probe_fn(resolver, check, self.profile.timeout_s, utc_now())
            return replace(result, cycle_id=timestamp)

        with ThreadPoolExecutor(max_workers=self.profile.workers) as executor:
            futures = [executor.submit(work, resolver, check) for resolver, check in self.jobs]
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                sample = future.result()
                if sample is not None:
                    events = self.record_events(sample)
                    completed.append((sample, events))
                    if event_sink:
                        for event in events:
                            event_sink(event)
                    with self.lock:
                        self.completed_in_cycle += 1
                if stop.is_set():
                    for queued in futures:
                        queued.cancel()
                # A cancelled queued query is not a failed DNS measurement.
                # as_completed includes cancelled futures on subsequent iterations.
        if store:
            store.append(completed)
        with self.lock:
            self.rounds += 1
        return len(completed)


def target_stats(samples):
    stats = summarize([Measurement(sample.latency_ms if sample.healthy else None, "", "") for sample in samples])
    stats["availability_pct"] = 100 - stats["failure_pct"] if samples else None
    stats["timeout_pct"] = sum(sample.status == "TIMEOUT" for sample in samples)*100/len(samples) if samples else None
    values = sorted(sample.latency_ms for sample in samples if sample.healthy and sample.latency_ms is not None)
    def quantile(fraction):
        if not values:
            return None
        position = (len(values) - 1) * fraction
        return values[math.floor(position)] + (values[math.ceil(position)] - values[math.floor(position)]) * (position % 1)
    stats["iqr_ms"] = quantile(.75) - quantile(.25) if values else None
    return stats


def resolver_rows(monitor, check_name=None, now=None, since=None, _targets=None):
    now = now or datetime.now(timezone.utc)
    targets = _targets if _targets is not None else monitor.snapshot()[0]
    severity = {"UNKNOWN": 0, "HEALTHY": 1, "DEGRADED": 2, "DOWN": 3, "STALE": 4}
    rows = []
    stale_after = max(30, monitor.profile.interval_s * 3 + monitor.profile.timeout_s)
    for resolver in monitor.profile.resolvers:
        selected = [(state, samples) for (name, check), (state, samples) in targets.items()
                    if name == resolver.name and (check_name is None or check == check_name)]
        states = []
        samples = []
        for state, values in selected:
            if values and (now - datetime.fromisoformat(values[-1].timestamp)).total_seconds() > stale_after:
                state = "STALE"
            states.append(state)
            samples.extend(value for value in values if since is None or datetime.fromisoformat(value.timestamp) >= since)
        state = max(states, key=lambda item: severity[item]) if states else "UNKNOWN"
        # An unmeasured check must keep aggregate fleet health unknown.
        if "UNKNOWN" in states and state == "HEALTHY":
            state = "UNKNOWN"
        rows.append({"resolver": resolver, "state": state, "stats": target_stats(samples),
                     "samples": sorted(samples, key=lambda item: item.timestamp)})
    return sorted(rows, key=lambda row: (row["stats"]["failure_pct"],
                                        row["stats"]["median_ms"] if row["stats"]["median_ms"] is not None else math.inf,
                                        row["resolver"].name))


def channel_rows(monitor, check_name=None, now=None, since=None, _targets=None):
    rows = []
    targets = _targets if _targets is not None else monitor.snapshot()[0]
    for channel in monitor.check_labels:
        if check_name is not None and channel != check_name:
            continue
        for row in resolver_rows(monitor, channel, now, since, targets):
            if (row["resolver"].name, channel) not in monitor.targets:
                continue
            row["channel"] = channel
            row["row_id"] = json.dumps([row["resolver"].name, channel])
            row["label"] = row["resolver"].name if check_name else row["resolver"].name + " / " + channel
            rows.append(row)
    return sorted(rows, key=lambda row: (row["stats"]["failure_pct"],
        row["stats"]["median_ms"] if row["stats"]["median_ms"] is not None else math.inf, row["row_id"]))


class HistoryStore:
    """Optional local SQLite audit history; writes belong to the runner thread."""
    APPLICATION_ID = 0x444E534D

    def __init__(self, path, retention_days=30, profile=None):
        self.connection = sqlite3.connect(path)
        self.retention_days = retention_days
        existing = self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        app_id = self.connection.execute("PRAGMA application_id").fetchone()[0]
        if existing and app_id != self.APPLICATION_ID:
            self.connection.close()
            raise ValueError("This file is not a DNS Monitor history database.")
        self.connection.execute(f"PRAGMA application_id={self.APPLICATION_ID}")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS profiles (profile_key TEXT PRIMARY KEY, profile TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS samples (id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL,
                resolver TEXT NOT NULL, check_name TEXT NOT NULL, profile_key TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS samples_timestamp ON samples(timestamp);
            CREATE INDEX IF NOT EXISTS samples_profile ON samples(profile_key,id);
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL,
                profile_key TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_timestamp ON events(timestamp);
        """)
        self.profile_key = self.key(profile) if profile else ""
        if profile:
            with self.connection:
                self.connection.execute("INSERT OR IGNORE INTO profiles VALUES(?,?)",
                                        (self.profile_key, json.dumps(profile.to_dict(), sort_keys=True)))

    @staticmethod
    def key(profile):
        return hashlib.sha256(json.dumps(profile.to_dict(), sort_keys=True).encode()).hexdigest()

    @classmethod
    def restore(cls, path, monitor):
        """Read matching-policy history only; never mark old data as fresh health."""
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            if connection.execute("PRAGMA application_id").fetchone()[0] != cls.APPLICATION_ID:
                raise ValueError("This file is not a DNS Monitor history database.")
            key = cls.key(monitor.profile)
            # Bound each target separately: large slow fleets must not crowd out a smaller target.
            for resolver, check in monitor.targets:
                rows = connection.execute("SELECT payload FROM samples WHERE profile_key=? AND resolver=? AND check_name=? ORDER BY id DESC LIMIT ?",
                                          (key, resolver, check, monitor.profile.history_samples)).fetchall()
                for (payload,) in reversed(rows):
                    data = json.loads(payload)
                    data["answers"] = tuple(data["answers"])
                    monitor.targets[(resolver, check)].samples.append(Observation(**data))
            events = connection.execute("SELECT payload FROM events WHERE profile_key=? ORDER BY id DESC LIMIT 1000", (key,)).fetchall()
            for (payload,) in reversed(events):
                monitor.events.append(Event(**json.loads(payload)))

    def append(self, completed):
        with self.connection:
            for sample, event in completed:
                self.connection.execute("INSERT INTO samples(timestamp,resolver,check_name,profile_key,payload) VALUES(?,?,?,?,?)",
                                        (sample.timestamp, sample.resolver, sample.check, self.profile_key, json.dumps(asdict(sample))))
                events = event if isinstance(event, list) else [event] if event else []
                for event in events:
                    self.connection.execute("INSERT INTO events(timestamp,profile_key,payload) VALUES(?,?,?)",
                                            (event.timestamp, self.profile_key, json.dumps(asdict(event))))
            cutoff = datetime.fromtimestamp(time.time() - self.retention_days * 86400, timezone.utc).isoformat()
            self.connection.execute("DELETE FROM samples WHERE timestamp < ?", (cutoff,))
            self.connection.execute("DELETE FROM events WHERE timestamp < ?", (cutoff,))

    def close(self):
        self.connection.close()


def export_samples(path, samples):
    fields = list(Observation.__dataclass_fields__)
    with Path(path).open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        for sample in samples:
            row = asdict(sample)
            row["answers"] = "; ".join(sample.answers)
            # Keep DNS-supplied TXT values from becoming spreadsheet formulas.
            for key, value in row.items():
                if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
                    row[key] = "'" + value
            writer.writerow(row)


def report_text(monitor):
    samples = monitor.samples()
    targets = monitor.snapshot()[0]
    lines = ["Corporate DNS monitor", f"Generated: {utc_now()}",
             f"Window: {samples[0].timestamp} to {samples[-1].timestamp}" if samples else "No measurements yet.",
             f"Rolling limit: {monitor.profile.history_samples} samples per resolver/check.",
             "Availability means expected DNS responses / completed probes; it is not wall-clock uptime.",
             "Latency statistics include healthy checks, including explicitly expected NXDOMAIN responses.",
             "A/AAAA record types are independent of resolver IPv4/IPv6 transport.", ""]
    for row in channel_rows(monitor, _targets=targets):
        resolver, stats = row["resolver"], row["stats"]
        value = lambda key: "unavailable" if stats[key] is None else f"{stats[key]:.2f}"
        lines.append(f"{resolver.name} | {row['channel']} | {resolver.site or 'No site'} | {resolver.address} ({resolver.family})")
        lines.append(f"  {row['state']}; {stats['attempts']} probes; {stats['failures']} failed; availability {value('availability_pct')}%; timeouts {value('timeout_pct')}%; "
                     f"median {value('median_ms')} ms; P95 {value('p95_ms')} ms; IQR {value('iqr_ms')} ms")
        if stats["attempts"] < 20:
            lines.append("  Limited samples: tail latency estimates may change substantially.")
        state, values = targets[(resolver.name, row['channel'])]
        if values and not values[-1].healthy:
            lines.append(f"  Investigate {row['channel']}: {values[-1].status}; {values[-1].detail}")
    lines.extend(["", "Interpretation: compare the same check and time window across resolvers. "
                  "Repeated names may use resolver caches; this does not measure guaranteed cold-cache recursion.",
                  "No DNS settings are changed and no unconfigured resolver/domain discovery is performed."])
    lines.append("DNSSEC uses DO requests and optional resolver AD assertions; this client does not independently validate the signature chain. Use explicitly configured signed and bogus-name controls to assess resolver validation behavior.")
    return "\n".join(lines)


class Runner:
    def __init__(self, monitor, database=None, probe_fn=probe, event_sink=None):
        self.monitor, self.database, self.probe_fn = monitor, database, probe_fn
        self.stop_event = threading.Event()
        self.thread = None
        self.error = None
        self.event_sink = event_sink

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, rounds=0):
        if self.running:
            raise RuntimeError("The current monitoring run is still active.")
        self.stop_event.clear()
        self.error = None
        def run():
            store = None
            try:
                if any(resolver.transport == "https" for resolver, _ in self.monitor.jobs):
                    try:
                        import httpx
                        if not dns.query.have_doh or not hasattr(dns.query, "_HTTPTransport"):
                            raise ImportError
                    except ImportError:
                        raise ValueError("DoH support is missing or incompatible. Install the project's encrypted dependency extra before monitoring HTTPS.")
                if self.database:
                    store = HistoryStore(self.database, self.monitor.profile.retention_days, self.monitor.profile)
                count = 0
                while not self.stop_event.is_set() and (not rounds or count < rounds):
                    self.monitor.poll_round(self.stop_event, self.probe_fn, store, self.event_sink)
                    count += 1
                    if rounds and count >= rounds:
                        break
                    self.stop_event.wait(self.monitor.profile.interval_s)
            except Exception as exc:
                self.error = str(exc)
            finally:
                if store:
                    store.close()
        self.thread = threading.Thread(target=run, name="dns-monitor", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()

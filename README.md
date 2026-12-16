# Live DNS Benchmark

Python DNS response monitoring for corporate IPv4 and IPv6 resolvers. The new
**DNS Monitor** provides a PingPlotter-style DNS timeline, response inspection,
health history and independent comparisons for each domain and connection method.
The original comparison CLI and GUI remain available below.

## Corporate DNS Monitor

Requires Python 3.10+ and Tkinter for the desktop interface:

```powershell
python -m pip install -e ".[gui,excel,encrypted]"
dns-benchmark-monitor-gui
```

You can also run `python -m dns_benchmark.monitor_gui`, or open **Fleet monitor**
from the original desktop interface. Nothing is probed until you configure a
profile and press **Start**. No system DNS, firewall or credentials are changed.

**Configure** a named resolver with its literal IPv4/IPv6 address and site, then
add named domain checks. Each domain has checkboxes for **UDP**, **TCP**,
**DoT / TLS** and **DoH / HTTPS**. Selecting several creates separate histories
and statistics for each resolver/domain/method combination. A/AAAA is a record
choice independent of the resolver's IP family: an IPv6 resolver can answer A.
Other choices include SRV, PTR, CAA, DNSKEY, DS and RRSIG.

DoT requires a certificate hostname and TLS port (default 853). DoH requires an
HTTPS endpoint URL. Each encrypted connection goes directly to the selected
resolver IP while validating the endpoint hostname and certificate. An optional
CA PEM bundle supports corporate trust; use an absolute file path. DoH ignores
environment proxy settings to preserve the selected resolver as the measured
endpoint. Install the `encrypted` extra for DoH; certificate verification cannot
be disabled. Connections are fresh per probe, so encrypted timings include the
connection handshake, excluding local CA-context preparation. The DoH bootstrap
adapter is isolated and its dnspython dependency is bounded to supported APIs.

**DNSSEC** is a separate checkbox applying to the selected transports. It sets
the DNSSEC OK (DO) request bit. **Require AD** additionally requires the resolver
to assert authenticated data. This monitors the resolver's assertion; the app
**does not independently validate a DNSSEC chain**. Configure a known signed
name to require AD, and optionally a deliberately bogus name with expected
SERVFAIL as a separate control. A successful SERVFAIL control alone does not
prove DNSSEC validation. DNSSEC does not encrypt DNS traffic.

UDP is strict by default: a truncated reply is reported as TRUNCATED. The optional
UDP fallback checkbox allows TCP retry within the remaining query timeout and
records the actual transport as `tcp-fallback`. Use a separate TCP checkbox for
an independent TCP measurement.

In Configure, **Apply settings** commits your current fields and checkbox edits;
**Add / update** is optional before applying. Existing selections are restored
when settings reopen, and switching rows preserves pending edits. **New** creates
another resolver/check. Use **Save profile** to write the applied settings to disk
and **Load profile** to restore them after restarting. All connection methods,
DNSSEC, required AD and UDP retry selections are included in that file. `examples/corporate-monitor.json`
uses documentation-only addresses and names; replace them with your authorized
corporate targets before running it. Profiles can include allowed A/AAAA address
sets, expected NXDOMAIN or SERVFAIL responses, polling and timeout values, slow
thresholds, and failure/recovery debounce counts.

### Read the dashboard

The **Test status** table stays visible above every chart. All configured tests
are shown by default, with one row per resolver/domain/method. It shows the latest
DNS result and latency, separate DNSSEC DO / required AD / UDP retry outcomes,
success and timeout rates, and rolling
latency statistics. Unmeasured tests show no samples and blank timings. Use the
scrollbars for additional tests/columns, or drag the divider to resize the table.
Double-click a row or press Enter to inspect that test's latest response.

- **Timeline** plots actual probe start times in UTC and DNS response time in ms.
  Missing responses and collection gaps break the line. A response status strip,
  timed failure crosses and answer-change markers expose problems behind averages.
  Click a point or select a response to inspect its exact answer, status, method
  and DNSSEC flags.
- **Comparison** gives each resolver/domain/method a stable distinct color for
  median/P95 bars. Separate colored pass/fail percentage bars cover each DNS
  check and enabled DNSSEC DO, required AD and UDP retry test; scroll vertically
  for all bars. Not-exercised retries are neutral. Red hatching marks
  failures, so an all-timeout test remains visible. Colors stay consistent with
  the timeline when filters or sorting change. The status table shows success %, timeout %,
  spread (IQR), probe count and current health per method. Domain/method, resolver,
  IP-family and rolling-window filters apply to tables and charts.
- **Health history** plots the last 60 completed cycles in the selected window,
  with separate rows for each
  DNS check and its enabled DNSSEC request, required AD and UDP retry outcomes.
  Pass, slow, fail, not exercised and unmeasured have distinct states; scroll
  vertically to see every option for the displayed channels. Health covers **all**
  selected channels in pages of 24 and puts failing channels first; use the
  Health page selector for additional channels. It does not use the comparison
  chart's 12-channel limit. The **Recent failures** list spans all health pages
  and shows the latest failure per test (up to 1,000), its exact reason and UTC
  timestamp, and its latest outcome so recovered tests are distinguishable.
  Click a health cell, select a recent failure, or select a status row to inspect
  its recorded result and failure reason in the detail area above the charts. A DO request passing
  means it received a complete DNS reply, not that signatures were validated.
  UDP retry is **Not exercised** unless truncation actually triggered fallback. **Events** records down/recovery and answer-set changes.
  **Conclusions** produces an exportable report with measurement caveats.

Latency statistics include healthy responses only; failures still count toward
sample success and timeout percentages. These are sampled DNS results, not
continuous uptime or ICMP packet loss. Expected negative responses can be healthy.
Answer changes are informational. The summary shows latest failed channels
separately from debounced health. New probe results refresh the charts even when
the bounded history is full and health has not changed. Old data becomes Stale; unmeasured checks are
Not checked. Repeated queries may use resolver/upstream caches and do not establish
cold-cache performance. The interval is a wait after each completed cycle.

Each resolver/check/method keeps a bounded sample window (default 720), with a
200,000-sample total configuration limit. Timeline/comparison show at most 12 channels at once (the timeline keeps the latest 240 probes per series); their scope label reports failed channels outside that view. Health pages include every selected channel;
use filters to focus. The response table shows the latest 500 filtered samples,
and events retain 1,000 entries in memory. CSV exports include all retained samples
in the selected time window, not just visible chart series; absent timings are
blank. Reports cover all retained channels; events persist in the optional history database.

Optionally select a local SQLite **History database**. Completed samples, events
and profile metadata are persisted, with age-based retention (default 30 days).
Matching profiles can restore bounded history after restart; health starts as
Not checked until fresh probes arrive. Retention deletes old rows during polling;
it is not a physical database size limit. Keep real corporate profiles and history
outside the public source repository.

### Foreground/headless monitoring

```powershell
dns-benchmark-monitor --profile corporate.json --database history.sqlite3 --rounds 20 --csv samples.csv --report report.txt
python -m dns_benchmark.monitor_cli --profile corporate.json --json-events --fail-on-unhealthy
```

`--rounds 0` (default) runs until Ctrl+C. JSON events stream state and answer
changes to stdout for integration. `--fail-on-unhealthy` exits 2 if a latest
completed channel failed; setup/storage errors exit 1. Monitoring runs in the
foreground: OS service installation, external notifications and remote probes
are not implemented.

The visualization direction draws on [GRC DNS Benchmark](https://www.grc.com/dns/benchmark.htm)
comparison concepts while prioritizing corporate response history. This is not
feature parity: authoritative cold-cache testing, independent DNSSEC validation,
DNS-over-QUIC and DNS-over-HTTP/3 are not implemented.

Validation uses loopback UDP/TCP/DoT/DoH responders, including IPv4 and IPv6,
certificate checks, injected proxy settings, persistence and withdrawn Tk windows.
No production corporate deployment has been tested. Full-window rendered visual
inspection remains incomplete because the Windows screenshot helper failed;
passing GUI behavior tests does not establish visual or keyboard-accessibility
approval. Linux/macOS appearance and frozen builds remain unverified.

## Original comparison tools

Compare DNS resolvers over repeated queries. The CLI reports response time and reliability,
and exports measurements for later analysis. The Tkinter desktop interface uses the
same query engine and supports live charts, failure statistics, and Excel export.

## Install the CLI

Python 3.10 or newer is required.

```powershell
git clone https://github.com/tekmyster/Live-DNS-Benchmark.git
cd Live-DNS-Benchmark
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[excel]"
```

On Linux/macOS, activate with `source .venv/bin/activate`. Excel support is optional;
`python -m pip install -e .` installs only the CLI and its DNS dependency.

## Run a comparison

```powershell
dns-benchmark-cli -d example.com -s 1.1.1.1 -s 8.8.8.8 -n 20 -i 1 --csv samples.csv --save-excel
dns-benchmark-cli -d example.com --record-type AAAA --tcp -n 5
dns-benchmark-cli -f domains.txt --dns-file resolvers.txt --timeout 1 -n 10
```

Without installing, run `python -m dns_benchmark.cli` from the repository root.
The original entry point also works:

```powershell
python "CLI/live_dns_benchmark CLI.py" --help
```

- Repeat `--domain` and `--server` to compare multiple names and resolvers.
- If no resolver is supplied, use the system's configured DNS servers.
- With no explicit domain input, read `servers.ls` in the current working directory,
  and require explicit domain input if that list is missing or empty. An explicit `-d`
  takes precedence over that default file. Explicit `-f` and `-d` inputs combine.
- List files support blank lines, `#` comments, and duplicate removal. Resolver
  addresses must be IPv4 or IPv6 literals. Enter DNS names without URL schemes or paths.
- Supported record types: A, AAAA, CNAME, MX, NS, TXT, SOA. UDP is the default;
  dnspython may retry a truncated UDP response over TCP. `--tcp` forces TCP.
- `--timeout` controls each query's lifetime independently of the sampling interval.
- `--interval` is the wait **after** a round completes. No extra wait follows the last round.
- `--workers` bounds concurrency (default 16, maximum 256).
- `--iterations 0` runs until Ctrl+C. Completed CSV rows are flushed as they arrive.

## Reading results

The table shows attempts, failure percentage, minimum, maximum, average, median,
95th percentile, and the latest outcome for each resolver and domain. Statistics
cover the full run. Median/P95 use linear interpolation between sorted samples.
Failed queries contribute to failure percentage and are excluded from latency
statistics. Compare failure rates alongside timings: a resolver that times out
often should not look better simply because only its fastest replies succeeded.

The last 20 outcomes appear as a trend: `x` failed, `.` initial success or recovery,
`+` slower than the previous success, and `-` equal or faster.

Queries use a monotonic high-resolution timer, explicit resolvers, no client-side
DNS cache, and no search suffix expansion. Resolver/upstream caches still apply;
this is a repeated-query benchmark, not a guaranteed cold-cache test. Latency
measures successful DNS resolution, not ICMP ping time or web-page load time.

CSV includes UTC timestamps, domain, resolver, record type, requested transport,
status, latency, and the answer/error. Failures have blank latency. Statuses include
OK, NXDOMAIN, NOANSWER, TIMEOUT, and ERROR.

`--save-excel` writes `dns_benchmark.xlsx` at the end of a run, with one worksheet
and chart per domain. Failed samples are gaps, rather than zero-millisecond results.
Long worksheet names are made unique. A replacement workbook is completed before
replacing an existing file; if Excel locks the destination, the old file is retained
and the CLI reports an export failure. Use CSV for incremental capture during long runs.

## Desktop interface

```powershell
python -m pip install -e ".[gui,excel]"
python GUI/live_dns_benchmark_GUI.py
```

Tkinter must be available in your Python installation. Windows Python normally
includes it; some Linux distributions package it separately.

Enter domains and resolver IP addresses, choose record type, timeout and transport,
then press **Start**. Each domain gets a results tab with latency statistics,
failure rate, separate ICMP ping timing, and the last 20 outcomes. **Live chart**
opens the DNS latency plot. Double-click a row or press Enter for the full response.
**About measurements** explains the statistics and integration status.

**Stop** finishes the current round and wakes an interval wait immediately. Start
stays disabled until the worker exits; finite runs restore it automatically.
Closing during a run also finishes the round before the application exits. Query
settings apply to the next run; valid interval changes take effect between rounds.

Domain/resolver lists and the live workbook are stored in the `GUI` directory when
launched using the command above. Saved lists are validated before being written.
The live workbook is replaced atomically after each round; an export failure leaves
measurements running. **Export Excel** creates a fresh snapshot of the current data,
including after a run stops, rather than copying a file being rewritten by the worker.

Failures remain blank in exports and gaps in the live chart. In the small trend
images, red crosses mark failures and amber squares mark changes between successful
address answers. Resolver IPs mentioned in errors are never recorded as answers.

The project's `AGENTS.md` records the recovered default product UX contract:
concise labels, readable tables, purposeful charts, clear states and progressive
disclosure. Desktop behavior is covered by integration tests. **Rendered visual
inspection has not been completed**: the Windows capture helper failed to capture
the running window. Appearance, narrow-window readability and full keyboard usability
therefore remain unverified; passing behavior tests does not establish visual approval.

### Remaining limitations

- The legacy SNMP integration is optional. Missing legacy imports no longer prevent
  the GUI from opening. Duplicate implementations have been consolidated, but SNMP
  polling and custom MIB behavior have **not** been repaired or validated. Modern
  `pysnmp` releases do not provide its `asyncore` transport. The default dependency
  sets intentionally do not install this old integration.
- The legacy comparison GUI retains samples in memory for full-run statistics and exports.
  Use finite runs for long comparisons.
- Exporting a large snapshot can briefly occupy the UI thread.
- Linux/macOS GUI appearance and frozen executable builds have not been verified.

## Development

```powershell
python -m pip install -e ".[test,gui,encrypted]"
python -m pytest -q
```

Tests use local DNS responders for real UDP/TCP exchanges and inspect generated
workbooks. They do not depend on public resolver availability or modify system DNS,
firewall rules, credentials, or access permissions. GUI tests use temporary files,
mocked query results, and withdrawn windows; they skip when GUI dependencies or a
desktop display are unavailable. Install `.[test,gui]` to run them locally.
CI covers the CLI on Windows/Linux with Python 3.10/3.13 and the GUI on Windows 3.13.

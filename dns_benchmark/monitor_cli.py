"""Foreground/headless corporate monitoring; never changes system DNS settings."""

import argparse
import json
from pathlib import Path
import sys
import time

from .monitor import Monitor, Profile, Runner, export_samples, report_text


def main(argv=None):
    parser = argparse.ArgumentParser(description="Monitor configured corporate IPv4/IPv6 DNS resolvers")
    parser.add_argument("--profile", type=Path, required=True, help="Explicit resolver/check profile")
    parser.add_argument("--database", type=Path, help="Optional local SQLite sample/event history")
    parser.add_argument("--rounds", type=int, default=0, help="0 = run until Ctrl+C")
    parser.add_argument("--csv", type=Path, help="Export the bounded rolling sample window on exit")
    parser.add_argument("--report", type=Path, help="Write the final human-readable report")
    parser.add_argument("--json-events", action="store_true", help="Emit machine-readable state transitions")
    parser.add_argument("--fail-on-unhealthy", action="store_true", help="Exit 2 if any latest completed DNS check failed")
    args = parser.parse_args(argv)
    try:
        if args.rounds < 0:
            raise ValueError("Rounds must be zero or greater.")
        profile = Profile.load(args.profile)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    monitor = Monitor(profile)
    def emit(event):
        if args.json_events:
            from dataclasses import asdict
            print(json.dumps(asdict(event)), flush=True)
        else:
            print(f"{event.timestamp} {event.resolver} / {event.check}: {event.state} — {event.detail}", flush=True)
    runner = Runner(monitor, args.database, event_sink=emit)
    runner.start(args.rounds)
    try:
        while runner.running:
            time.sleep(.1)
    except KeyboardInterrupt:
        runner.stop()
    finally:
        runner.thread.join()
    try:
        if args.csv:
            export_samples(args.csv, monitor.samples())
        if args.report:
            args.report.write_text(report_text(monitor), encoding="utf-8")
        if not args.json_events:
            print(report_text(monitor))
    except OSError as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1
    if runner.error:
        print(f"Monitoring stopped: {runner.error}", file=sys.stderr)
        return 1
    if args.fail_on_unhealthy and any(values and not values[-1].healthy for _, values in monitor.snapshot()[0].values()):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

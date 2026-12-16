from dataclasses import replace
from datetime import datetime, timedelta, timezone
import math
import pytest

tk = pytest.importorskip("tkinter")
pytest.importorskip("matplotlib")

from dns_benchmark.monitor import Check, Monitor, Observation, Profile, Resolver
from dns_benchmark.monitor_gui import MonitorWindow, ProfileEditor


@pytest.fixture
def window():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"No desktop display: {exc}")
    root.withdraw()
    profile = Profile((Resolver("HQ4", "192.0.2.53", "HQ"), Resolver("HQ6", "2001:db8::53", "HQ")),
                      (Check("Application", "app.corp.example"),))
    app = MonitorWindow(root, profile)
    app.withdraw()
    yield app
    if app.runner and app.runner.running:
        app.runner.stop()
        app.runner.thread.join(timeout=3)
    root.destroy()


def observations(app):
    for resolver in app.profile.resolvers:
        for index, healthy in enumerate((True, False, True)):
            timestamp = (datetime.now(timezone.utc)-timedelta(seconds=(3-index)*5)).isoformat()
            app.monitor.record(Observation(timestamp, resolver.name, resolver.address, resolver.site,
                               resolver.family, "Application", "app.corp.example", "A", "udp",
                               "NOERROR" if healthy else "TIMEOUT", 5+index if healthy else None,
                               healthy, ("192.0.2.80",) if healthy else (), ""))
    app.last_render = None
    app.refresh()
    app.update_idletasks()


def test_dashboard_family_filter_table_and_all_chart_views(window):
    observations(window)
    assert len(window.table.get_children()) == 2
    assert "probes in window" in window.summary.get()
    ipv6_row = next(key for key in window.table.get_children() if window.table.item(key, "values")[0] == "HQ6")
    assert window.table.set(ipv6_row, "Family") == "IPv6"
    assert len(window.figures["comparison"].axes[0].patches) == 4
    assert window.figures["health"].axes[0].images
    points = list(window.figures["trends"].axes[0].lines[0].get_ydata())
    assert points[0] == 5 and math.isnan(points[1]) and points[2] == 7
    window.family_var.set("IPv6")
    window.filter_changed()
    window.refresh()
    assert len(window.table.get_children()) == 1
    assert window.table.item(window.table.get_children()[0], "values")[0] == "HQ6"


def test_profile_editor_adds_ipv6_resolver_and_aaaa_check(window):
    editor = ProfileEditor(window, None, window.apply_profile)
    editor.withdraw()
    for var, value in zip(editor.variables["resolvers"], ("HQ6", "2001:db8::53", "HQ", "53")):
        var.set(value)
    editor.add_row("resolvers")
    for var, value in zip(editor.variables["checks"], ("IPv6 app", "app.corp.example", "AAAA", "NOERROR", "2001:db8::80")):
        var.set(value)
    editor.method_vars["tcp"].set(True)
    editor.dnssec_var.set(True)
    editor.add_row("checks")
    editor.save()
    assert window.profile.resolvers[0].family == "IPv6"
    assert window.profile.checks[0].allowed_answers == ("2001:db8::80",)
    assert window.profile.checks[0].transports == ("udp", "tcp")
    assert set(window.monitor.check_labels) == {"IPv6 app [UDP + DNSSEC]", "IPv6 app [TCP + DNSSEC]"}


def test_no_profile_has_no_implicit_probes(window):
    empty = MonitorWindow(window)
    empty.withdraw()
    assert empty.monitor is None and empty.runner is None
    assert str(empty.start_button["state"]) == "disabled"
    empty.destroy()


def test_response_inspection_and_filtered_csv(window, tmp_path, monkeypatch):
    import csv
    from types import SimpleNamespace
    from dns_benchmark import monitor_gui
    observations(window)
    line, samples = next((line, samples) for line, samples in window.point_sources.items() if samples and samples[0].resolver == "HQ6")
    window.pick_sample(SimpleNamespace(artist=line, ind=[1]))
    text = window.inspector.get("1.0", "end")
    assert "HQ6" in text and "TIMEOUT" in text and "2001:db8::53" in text
    window.family_var.set("IPv6")
    path = tmp_path/"filtered.csv"
    monkeypatch.setattr(monitor_gui.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    window.export_csv()
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 3 and {row["family"] for row in rows} == {"IPv6"}
    assert rows[1]["latency_ms"] == ""


def test_all_method_status_rows_stay_visible_and_update_independently(window):
    from types import SimpleNamespace
    methods = ("udp", "tcp", "tls", "https")
    resolver = Resolver("HQ", "192.0.2.53", tls_name="dns.corp.example", https_url="https://dns.corp.example/dns-query")
    check = Check("Signed app", "signed.corp.example", transports=methods, dnssec=True, require_ad=True)
    window.apply_profile(Profile((resolver,), (check,)))
    window.refresh()
    assert window.check_var.get() == "All checks"
    assert len(window.table.get_children()) == 4
    assert all(window.table.set(key, "Health") == "Not checked" for key in window.table.get_children())
    assert all(window.table.set(key, "Probes") == "0" for key in window.table.get_children())
    now = datetime.now(timezone.utc).isoformat()
    for index, (target, job) in enumerate(window.monitor.jobs):
        timeout = target.transport == "tcp"
        ad = target.transport in ("udp", "https")
        window.monitor.record(Observation(now, target.name, target.address, "", target.family, job.name,
            job.domain, "A", target.transport, "TIMEOUT" if timeout else "NOERROR",
            None if timeout else 5+index, ad, () if timeout else ("192.0.2.80",),
            dnssec_requested=True, authenticated_data=ad))
    window.last_render = None
    window.refresh()
    rows = {window.table.set(key, "Domain / method"): key for key in window.table.get_children()}
    udp = rows["Signed app [UDP + DNSSEC]"]
    tcp = rows["Signed app [TCP + DNSSEC]"]
    tls = rows["Signed app [TLS + DNSSEC]"]
    assert window.table.set(udp, "Require AD") == "Pass"
    assert window.table.set(udp, "Success %") == "100.0"
    assert window.table.set(tcp, "Last result") == "TIMEOUT · failed"
    assert window.table.set(tcp, "Latest ms") == "—"
    assert window.table.set(tcp, "Timeout %") == "100.0"
    assert window.table.set(tls, "Require AD") == "Fail"
    assert window.table.set(tls, "Success %") == "0.0"
    for tab in window.tabs.tabs():
        window.tabs.select(tab)
        window.update_idletasks()
        assert str(window.table.master) == str(window.metrics_frame)
        assert str(window.metrics_frame) in window.dashboard.panes()
    window.table.selection_set(tcp)
    window.details()
    assert "TIMEOUT" in window.inspector.get("1.0", "end")
    assert "TCP + DNSSEC" in window.inspector.get("1.0", "end")


def encrypted_profile(window):
    resolvers = tuple(replace(resolver, tls_name="dns.corp.example", https_url="https://dns.corp.example/dns-query") for resolver in window.profile.resolvers)
    return replace(window.profile, resolvers=resolvers)


def test_apply_commits_all_checkbox_edits_without_add_and_roundtrips_file(window, tmp_path, monkeypatch):
    from dns_benchmark import monitor_gui
    window.apply_profile(encrypted_profile(window))
    editor = ProfileEditor(window, window.profile, window.apply_profile)
    editor.withdraw()
    for var in editor.method_vars.values():
        var.set(True)
    for var in (editor.dnssec_var, editor.ad_var, editor.fallback_var):
        var.set(True)
    editor.save()  # No Add / update click.
    check = window.profile.checks[0]
    assert check.transports == ("udp", "tcp", "tls", "https")
    assert check.dnssec and check.require_ad and check.udp_fallback
    path = tmp_path/"saved-profile.json"
    monkeypatch.setattr(monitor_gui.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    window.save_profile()
    restored = Profile.load(path)
    reopened = ProfileEditor(window, restored, lambda profile: None)
    reopened.withdraw()
    assert all(var.get() for var in reopened.method_vars.values())
    assert reopened.dnssec_var.get() and reopened.ad_var.get() and reopened.fallback_var.get()
    assert restored == window.profile
    reopened.destroy()


def test_switching_rows_commits_pending_options_and_cancel_keeps_original(window):
    profile = replace(encrypted_profile(window), checks=(Check("One", "one.corp.example"), Check("Two", "two.corp.example")))
    window.apply_profile(profile)
    editor = ProfileEditor(window, profile, window.apply_profile)
    editor.withdraw()
    editor.method_vars["tcp"].set(True)
    editor.dnssec_var.set(True)
    editor.checks_tree.selection_set("1")
    editor.select_row("checks")
    assert not editor.method_vars["tcp"].get() and not editor.dnssec_var.get()
    editor.checks_tree.selection_set("0")
    editor.select_row("checks")
    assert editor.method_vars["tcp"].get() and editor.dnssec_var.get()
    editor.destroy()  # Cancel leaves the active profile unchanged.
    assert window.profile == profile


def test_health_reports_each_option_and_comparison_keeps_channel_colors(window):
    resolver = Resolver("HQ", "192.0.2.53", tls_name="dns.corp.example", https_url="https://dns.corp.example/dns-query")
    check = Check("Signed app", "signed.corp.example", transports=("udp", "tcp", "tls", "https"), dnssec=True, require_ad=True, udp_fallback=True)
    window.apply_profile(Profile((resolver,), (check,)))
    stamp = datetime.now(timezone.utc).isoformat()
    for target, job in window.monitor.jobs:
        timeout = target.transport == "tcp"
        ad = target.transport in ("udp", "https")
        window.monitor.record(Observation(stamp, target.name, target.address, "", target.family, job.name, job.domain,
            "A", "tcp-fallback" if target.transport == "udp" else target.transport,
            "TIMEOUT" if timeout else "NOERROR", None if timeout else 5, ad,
            dnssec_requested=True, authenticated_data=ad, requested_transport=target.transport, cycle_id=stamp))
    window.refresh()
    health = dict(zip(window.health_labels, window.health_matrix))
    assert health["HQ / Signed app [UDP + DNSSEC] · UDP retry"] == [1]
    assert health["HQ / Signed app [TCP + DNSSEC] · DNS check"] == [3]
    assert health["HQ / Signed app [TLS + DNSSEC] · DNSSEC request (DO)"] == [1]
    assert health["HQ / Signed app [TLS + DNSSEC] · Require AD"] == [3]
    assert health["HQ / Signed app [HTTPS + DNSSEC] · Require AD"] == [1]
    assert set(window.comparison_outcome_labels) == set(window.health_labels)
    assert window.figures["health"].get_figheight() > 4
    rows = window.selected_rows()
    colors = [tuple(window.series_color(row)) for row in rows]
    assert len(set(colors)) == 4
    plotted = [tuple(bar.get_facecolor()[:3]) for bar in window.figures["comparison"].axes[0].patches[:4]]
    assert plotted == colors
    assert len(window.figures["comparison"].axes) == 2
    failed_bars = window.figures["comparison"].axes[1].patches
    assert any(bar.get_width() == 100 and bar.get_hatch() == "///" for bar in failed_bars)
    tcp = next(row for row in rows if "[TCP" in row["channel"])
    color = window.series_color(tcp)
    window.check_var.set(tcp["channel"])
    assert window.series_color(window.selected_rows()[0]) == color

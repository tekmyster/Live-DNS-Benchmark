"""Corporate fleet dashboard. Charts and state use only configured DNS probes."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from matplotlib import dates as mdates
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.colors import ListedColormap
from matplotlib.figure import Figure
from matplotlib.patches import Patch
from matplotlib.ticker import MaxNLocator

from .monitor import (Check, HistoryStore, Monitor, Profile, RECORD_TYPES, TRANSPORTS, Resolver, Runner,
                      channel_rows, export_samples, report_text)

COLORS = ("#176a9b", "#af601a", "#24806d", "#744c9e", "#a83b4b", "#455f72")
STATE_LABEL = {"UNKNOWN": "Not checked", "HEALTHY": "Healthy", "DEGRADED": "Degraded",
               "DOWN": "Down", "STALE": "Stale"}


def fmt(value, places=1):
    return "—" if value is None else f"{value:.{places}f}"


class ProfileEditor(tk.Toplevel):
    def __init__(self, parent, profile, apply):
        super().__init__(parent)
        self.title("Monitoring settings")
        self.geometry("1050x850")
        self.minsize(900, 760)
        self.transient(parent)
        self.apply_profile = apply
        self.resolvers = list(profile.resolvers) if profile else []
        self.checks = list(profile.checks) if profile else []
        self.options = profile or Profile((), ())
        self.variables = {}
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        tabs = ttk.Notebook(self)
        tabs.grid(row=0, column=0, sticky="nsew", padx=16, pady=12)
        for kind in ("resolvers", "checks"):
            frame = ttk.Frame(tabs, padding=12)
            tabs.add(frame, text=kind.capitalize())
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(0, weight=1)
            columns = ("Name", "IP address", "Site", "DNS port") if kind == "resolvers" else ("Name", "DNS name", "Record", "Expected", "Allowed addresses")
            tree = ttk.Treeview(frame, columns=columns, show="headings", height=5, selectmode="browse")
            for col in columns:
                tree.heading(col, text=col)
                tree.column(col, width=150, minwidth=70)
            tree.grid(row=0, column=0, sticky="nsew")
            scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
            scroll.grid(row=0, column=1, sticky="ns")
            tree.configure(yscrollcommand=scroll.set)
            setattr(self, kind + "_tree", tree)
            form = ttk.Frame(frame)
            form.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 6))
            entries = []
            for index, col in enumerate(columns):
                ttk.Label(form, text=col).grid(row=index, column=0, sticky="w", padx=(0, 12), pady=3)
                var = tk.StringVar()
                choices = None
                if col == "Record":
                    choices = RECORD_TYPES
                    var.set("A")
                elif col == "Expected":
                    choices = ("NOERROR", "NXDOMAIN", "SERVFAIL")
                    var.set("NOERROR")
                elif col == "DNS port":
                    var.set("53")
                widget = ttk.Combobox(form, textvariable=var, values=choices, state="readonly") if choices else ttk.Entry(form, textvariable=var)
                widget.grid(row=index, column=1, sticky="ew", pady=3)
                entries.append(var)
            form.columnconfigure(1, weight=1)
            self.variables[kind] = entries
            if kind == "resolvers":
                self.endpoint_vars = {}
                for index, (key, title, default) in enumerate((("tls_name", "DoT certificate name", ""), ("tls_port", "DoT port", "853"),
                                                               ("https_url", "DoH HTTPS URL", ""), ("ca_file", "Private CA PEM file (optional)", "")), start=len(columns)):
                    ttk.Label(form, text=title).grid(row=index, column=0, sticky="w", padx=(0, 12), pady=3)
                    var = tk.StringVar(value=default)
                    ttk.Entry(form, textvariable=var).grid(row=index, column=1, sticky="ew", pady=3)
                    self.endpoint_vars[key] = var
            else:
                methods = ttk.Frame(form)
                methods.grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 2))
                ttk.Label(methods, text="Connection methods").pack(side="left", padx=(0, 12))
                self.method_vars = {}
                for key, label in (("udp", "UDP"), ("tcp", "TCP"), ("tls", "DoT / TLS"), ("https", "DoH / HTTPS")):
                    var = tk.BooleanVar(value=key == "udp")
                    ttk.Checkbutton(methods, text=label, variable=var).pack(side="left", padx=5)
                    self.method_vars[key] = var
                security = ttk.Frame(form)
                security.grid(row=6, column=0, columnspan=2, sticky="w", pady=6)
                self.dnssec_var = tk.BooleanVar(value=False)
                self.ad_var = tk.BooleanVar(value=False)
                self.fallback_var = tk.BooleanVar(value=False)
                ttk.Checkbutton(security, text="Request DNSSEC (DO)", variable=self.dnssec_var).pack(side="left")
                ttk.Checkbutton(security, text="Require resolver authentication (AD)", variable=self.ad_var).pack(side="left", padx=16)
                ttk.Checkbutton(form, text="Allow UDP to retry truncated replies over TCP", variable=self.fallback_var).grid(row=7, column=0, columnspan=2, sticky="w")
            tree.bind("<<TreeviewSelect>>", lambda event, group=kind: self.select_row(group))
            buttons = ttk.Frame(frame)
            buttons.grid(row=2, column=0, columnspan=2, sticky="w", pady=6)
            ttk.Button(buttons, text="Add / update", command=lambda group=kind: self.add_row(group)).pack(side="left")
            ttk.Button(buttons, text="Remove selected", command=lambda group=kind: self.remove_row(group)).pack(side="left", padx=8)
            help_text = "Probes connect to this exact IPv4/IPv6 address. DoT validates the certificate name; DoH validates the URL certificate while connecting to this IP. A private CA file adds your corporate trust bundle without changing the OS trust store." if kind == "resolvers" else "Connection checkboxes apply to this domain on every resolver. DNSSEC is independent of transport: DO requests DNSSEC data; AD checks the resolver's assertion, not local signature validation. Allowed addresses constrain A/AAAA answers."
            ttk.Label(frame, text=help_text, wraplength=820).grid(row=3, column=0, columnspan=2, sticky="w", pady=8)
        options = ttk.LabelFrame(self, text="Collection and alert thresholds", padding=10)
        options.grid(row=1, column=0, sticky="ew", padx=16)
        self.option_vars = {}
        fields = (("interval_s", "Interval (s)"), ("timeout_s", "Timeout (s)"), ("slow_ms", "Slow after (ms)"),
                  ("fail_after", "Failures to Down"), ("recover_after", "Successes to recover"), ("history_samples", "Samples per check"))
        for index, (key, label) in enumerate(fields):
            row, col = divmod(index, 3)
            ttk.Label(options, text=label).grid(row=row*2, column=col, sticky="w", padx=8)
            var = tk.StringVar(value=str(getattr(self.options, key)))
            ttk.Entry(options, textvariable=var, width=20).grid(row=row*2+1, column=col, sticky="ew", padx=8, pady=(2, 8))
            options.columnconfigure(col, weight=1)
            self.option_vars[key] = var
        bottom = ttk.Frame(self, padding=16)
        bottom.grid(row=2, column=0, sticky="ew")
        ttk.Button(bottom, text="Apply settings", command=self.save).pack(side="right")
        ttk.Button(bottom, text="Cancel", command=self.destroy).pack(side="right", padx=8)
        self.refresh()

    def refresh(self):
        for kind in ("resolvers", "checks"):
            tree = getattr(self, kind + "_tree")
            for item in tree.get_children():
                tree.delete(item)
            for index, item in enumerate(getattr(self, kind)):
                values = (item.name, item.address, item.site, item.port) if kind == "resolvers" else (item.name, item.domain, item.record_type, item.expected_status, ", ".join(item.allowed_answers))
                tree.insert("", "end", iid=str(index), values=values)

    def select_row(self, kind):
        tree = getattr(self, kind + "_tree")
        if tree.selection():
            for var, value in zip(self.variables[kind], tree.item(tree.selection()[0], "values")):
                var.set(value)
            item = getattr(self, kind)[int(tree.selection()[0])]
            if kind == "resolvers":
                for key, var in self.endpoint_vars.items():
                    var.set(getattr(item, key))
            else:
                for key, var in self.method_vars.items():
                    var.set(key in (item.transports or ("udp",)))
                self.dnssec_var.set(item.dnssec)
                self.ad_var.set(item.require_ad)
                self.fallback_var.set(item.udp_fallback)

    def add_row(self, kind):
        values = [var.get().strip() for var in self.variables[kind]]
        try:
            if kind == "resolvers":
                endpoints = {key: var.get().strip() for key, var in self.endpoint_vars.items()}
                endpoints["tls_port"] = int(endpoints["tls_port"])
                item = Resolver(values[0], values[1], values[2], port=int(values[3]), **endpoints)
            else:
                methods = tuple(key for key, var in self.method_vars.items() if var.get())
                if not methods:
                    raise ValueError("Select at least one connection method for this domain.")
                item = Check(values[0], values[1], values[2], values[3], tuple(value.strip() for value in values[4].split(",") if value.strip()),
                             methods, self.dnssec_var.get(), self.ad_var.get(), self.fallback_var.get())
            candidates = [value for value in getattr(self, kind) if value.name != item.name] + [item]
            # Validate a complete temporary profile without requiring the other editor tab yet.
            Profile(tuple(candidates) if kind == "resolvers" else (Resolver("Validation", "127.0.0.1", tls_name="dns.example", https_url="https://dns.example/dns-query"),),
                    tuple(candidates) if kind == "checks" else (Check("Validation", "example.test"),)).validate()
            setattr(self, kind, candidates)
            self.refresh()
        except (ValueError, TypeError) as exc:
            messagebox.showerror("Check settings", str(exc), parent=self)

    def remove_row(self, kind):
        tree = getattr(self, kind + "_tree")
        if tree.selection():
            del getattr(self, kind)[int(tree.selection()[0])]
            self.refresh()

    def save(self):
        try:
            options = {key: (float(var.get()) if key.endswith("_s") or key == "slow_ms" else int(var.get()))
                       for key, var in self.option_vars.items()}
            profile = replace(self.options, resolvers=tuple(self.resolvers), checks=tuple(self.checks), **options).validate()
            self.apply_profile(profile)
            self.destroy()
        except (ValueError, TypeError) as exc:
            messagebox.showerror("Check settings", str(exc), parent=self)


class MonitorWindow(tk.Toplevel):
    def __init__(self, parent, profile=None, database=None, on_closed=None):
        super().__init__(parent)
        self.title("Corporate DNS Monitor")
        self.geometry("1280x900")
        self.minsize(960, 700)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.on_closed = on_closed
        self.profile, self.database = profile, database
        self.monitor = Monitor(profile) if profile else None
        self.runner = None
        self.closing = False
        self.last_render = None
        self.point_sources = {}
        self.response_samples = {}
        self.configure(background="#f4f6f8")
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background="#f4f6f8", foreground="#172b3a")
        style.configure("TButton", padding=(9, 6))
        style.configure("Treeview", rowheight=29, background="white", fieldbackground="white")
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), padding=5)
        style.map("Treeview", background=[("selected", "#174f78")], foreground=[("selected", "white")])
        header = ttk.Frame(self, padding=(18, 14))
        header.pack(fill="x")
        ttk.Label(header, text="DNS Monitor", font=("Segoe UI", 22, "bold")).pack(side="left")
        ttk.Label(header, text="Resolver health · IPv4 + IPv6", padding=(16, 0)).pack(side="left")
        ttk.Button(header, text="Measurement guide", command=self.help).pack(side="right")
        toolbar = ttk.Frame(self, padding=(18, 0, 18, 10))
        toolbar.pack(fill="x")
        self.settings_button = ttk.Button(toolbar, text="Configure", command=self.configure_profile)
        self.settings_button.pack(side="left")
        self.load_button = ttk.Button(toolbar, text="Load profile", command=self.load_profile)
        self.load_button.pack(side="left", padx=6)
        ttk.Button(toolbar, text="Save profile", command=self.save_profile).pack(side="left")
        self.history_button = ttk.Button(toolbar, text="History database…", command=self.choose_database)
        self.history_button.pack(side="left", padx=6)
        self.start_button = ttk.Button(toolbar, text="Start monitoring", command=self.start)
        self.start_button.pack(side="right")
        self.stop_button = ttk.Button(toolbar, text="Stop", command=self.stop, state="disabled")
        self.stop_button.pack(side="right", padx=6)
        tiles = ttk.Frame(self, padding=(18, 0, 18, 10))
        tiles.pack(fill="x")
        self.summary = tk.StringVar(value="No profile configured · no probes sent")
        ttk.Label(tiles, textvariable=self.summary, font=("Segoe UI", 12, "bold")).pack(side="left")
        filters = ttk.Frame(self, padding=(18, 0, 18, 10))
        filters.pack(fill="x")
        ttk.Label(filters, text="Check").pack(side="left", padx=(0, 6))
        self.check_var = tk.StringVar(value="All checks")
        self.check_select = ttk.Combobox(filters, textvariable=self.check_var, state="readonly", width=28)
        self.check_select.pack(side="left")
        self.check_select.bind("<<ComboboxSelected>>", self.filter_changed)
        ttk.Label(filters, text="Address family").pack(side="left", padx=(16, 6))
        self.family_var = tk.StringVar(value="All")
        family_select = ttk.Combobox(filters, textvariable=self.family_var, state="readonly", values=("All", "IPv4", "IPv6"), width=8)
        family_select.pack(side="left")
        family_select.bind("<<ComboboxSelected>>", self.filter_changed)
        ttk.Button(filters, text="Export samples", command=self.export_csv).pack(side="right")
        ttk.Button(filters, text="Save report", command=self.export_report).pack(side="right", padx=6)
        time_filters = ttk.Frame(self, padding=(18, 0, 18, 8))
        time_filters.pack(fill="x")
        ttk.Label(time_filters, text="Timeline window").pack(side="left", padx=(0, 8))
        self.window_var = tk.StringVar(value="Last 15 minutes")
        window_select = ttk.Combobox(time_filters, textvariable=self.window_var, state="readonly",
                                    values=("Last 15 minutes", "Last hour", "All retained samples"), width=22)
        window_select.pack(side="left")
        window_select.bind("<<ComboboxSelected>>", self.filter_changed)
        ttk.Label(time_filters, text="Resolver").pack(side="left", padx=(16, 6))
        self.resolver_var = tk.StringVar(value="All resolvers")
        self.resolver_select = ttk.Combobox(time_filters, textvariable=self.resolver_var, state="readonly", width=26)
        self.resolver_select.pack(side="left")
        self.resolver_select.bind("<<ComboboxSelected>>", self.filter_changed)
        self.scope_note = tk.StringVar(value="Charts show up to 12 series; use Check and Resolver to focus.")
        ttk.Label(time_filters, textvariable=self.scope_note).pack(side="left", padx=12)
        self.dashboard = ttk.Panedwindow(self, orient="vertical")
        self.dashboard.pack(fill="both", expand=True, padx=18)
        self.metrics_frame = ttk.LabelFrame(self.dashboard, text="Test status · one row per resolver, domain and connection method", padding=6)
        self.dashboard.add(self.metrics_frame, weight=1)
        self.metrics_frame.columnconfigure(0, weight=1)
        self.metrics_frame.rowconfigure(0, weight=1)
        columns = ("Resolver", "Domain / method", "Health", "Last result", "Latest ms", "DNSSEC", "Success %", "Timeout %", "Median ms", "P95 ms", "Probes", "IP address", "Site", "Family", "IQR ms")
        self.table = ttk.Treeview(self.metrics_frame, columns=columns, show="headings", height=5)
        widths = {"Resolver": 135, "Domain / method": 235, "Health": 90, "Last result": 130,
                  "DNSSEC": 110, "IP address": 200, "Site": 100, "Family": 80}
        numeric = {"Latest ms", "Success %", "Timeout %", "Median ms", "P95 ms", "Probes", "IQR ms"}
        for col in columns:
            self.table.heading(col, text=col)
            self.table.column(col, width=widths.get(col, 85), minwidth=65, stretch=False,
                              anchor="e" if col in numeric else "w")
        self.table.grid(row=0, column=0, sticky="nsew")
        table_y = ttk.Scrollbar(self.metrics_frame, orient="vertical", command=self.table.yview)
        table_y.grid(row=0, column=1, sticky="ns")
        table_x = ttk.Scrollbar(self.metrics_frame, orient="horizontal", command=self.table.xview)
        table_x.grid(row=1, column=0, sticky="ew")
        self.table.configure(yscrollcommand=table_y.set, xscrollcommand=table_x.set)
        self.table.tag_configure("failed", foreground="#a32e40")
        self.table.bind("<Double-1>", self.details)
        self.table.bind("<Return>", self.details)
        self.tabs = ttk.Notebook(self.dashboard)
        self.dashboard.add(self.tabs, weight=3)
        overview = ttk.Frame(self.tabs)
        self.tabs.add(overview, text="Comparison")
        self.figures, self.canvases = {}, {}
        for name, title, frame in (("comparison", "", overview), ("trends", "Timeline", None),
                                   ("health", "Health history", None)):
            if frame is None:
                frame = ttk.Frame(self.tabs)
                self.tabs.add(frame, text=title)
            if name == "trends":
                self.timeline_frame = frame
                inspector = ttk.LabelFrame(frame, text="Response inspector · select a plotted point or a row in Responses", padding=6)
                inspector.pack(side="bottom", fill="x", padx=8, pady=6)
                self.inspector = tk.Text(inspector, height=4, wrap="word", font=("Segoe UI", 10), relief="flat")
                self.inspector.pack(fill="x")
                self.inspector.insert("1.0", "No response selected.")
                self.inspector.configure(state="disabled")
            figure = Figure(figsize=(10, 4), dpi=100, facecolor="#f4f6f8")
            canvas = FigureCanvasTkAgg(figure, master=frame)
            canvas.get_tk_widget().pack(fill="both", expand=True)
            self.figures[name], self.canvases[name] = figure, canvas
            if name == "trends":
                canvas.mpl_connect("pick_event", self.pick_sample)
        responses_frame = ttk.Frame(self.tabs)
        self.tabs.add(responses_frame, text="Responses")
        response_cols = ("UTC", "Resolver", "Domain / method", "Status", "ms", "Answer")
        self.responses = ttk.Treeview(responses_frame, columns=response_cols, show="headings")
        for col in response_cols:
            self.responses.heading(col, text=col)
            self.responses.column(col, width=180 if col != "Answer" else 300, anchor="w")
        self.responses.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(responses_frame, command=self.responses.yview)
        scrollbar.pack(side="right", fill="y")
        self.responses.configure(yscrollcommand=scrollbar.set)
        self.responses.bind("<<TreeviewSelect>>", self.select_sample)
        events_frame = ttk.Frame(self.tabs)
        self.tabs.add(events_frame, text="Events")
        self.event_table = ttk.Treeview(events_frame, columns=("UTC", "Resolver", "Check", "State", "Detail"), show="headings")
        for col in self.event_table["columns"]:
            self.event_table.heading(col, text=col)
            self.event_table.column(col, width=180 if col != "Detail" else 500, anchor="w")
        self.event_table.pack(fill="both", expand=True)
        report_frame = ttk.Frame(self.tabs)
        self.tabs.add(report_frame, text="Conclusions")
        self.report = tk.Text(report_frame, wrap="word", font=("Segoe UI", 11), padx=18, pady=16, relief="flat")
        self.report.pack(fill="both", expand=True)
        self.status = tk.StringVar(value="Configure internal resolvers and DNS checks to begin.")
        self.status_label = ttk.Label(self, textvariable=self.status, padding=(18, 10), wraplength=1100)
        self.status_label.pack(fill="x")
        self.bind("<Configure>", self.resize_status, add="+")
        self.configure_filters()
        self.tabs.select(self.timeline_frame)
        if self.monitor and self.database and Path(self.database).is_file():
            try:
                HistoryStore.restore(self.database, self.monitor)
            except (ValueError, sqlite3.Error, OSError) as exc:
                self.database = None
                messagebox.showerror("Could not read history", str(exc), parent=self)
        self.refresh()

    def resize_status(self, event):
        if event.widget is self:
            self.status_label.configure(wraplength=max(300, event.width - 40))

    def configure_filters(self):
        values = ("All checks",) + self.monitor.check_labels if self.monitor else ("All checks",)
        self.check_select.configure(values=values)
        self.check_var.set("All checks")
        self.resolver_select.configure(values=("All resolvers",) + tuple(r.name for r in self.profile.resolvers) if self.profile else ("All resolvers",))
        self.resolver_var.set("All resolvers")

    def filter_changed(self, event=None):
        self.last_render = None

    def configure_profile(self):
        if not self.runner or not self.runner.running:
            ProfileEditor(self, self.profile, self.apply_profile)

    def apply_profile(self, profile):
        monitor = Monitor(profile)
        if self.database and Path(self.database).is_file():
            try:
                HistoryStore.restore(self.database, monitor)
            except (ValueError, sqlite3.Error, OSError) as exc:
                messagebox.showerror("Could not read history", str(exc), parent=self)
                return
        self.profile = profile
        self.monitor = monitor
        self.runner = None
        self.configure_filters()
        self.filter_changed()

    def load_profile(self):
        path = filedialog.askopenfilename(parent=self, filetypes=[("Monitor profile", "*.json")])
        if path:
            try:
                self.apply_profile(Profile.load(path))
            except (OSError, ValueError) as exc:
                messagebox.showerror("Could not load profile", str(exc), parent=self)

    def save_profile(self):
        if not self.profile:
            return self.configure_profile()
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".json", filetypes=[("Monitor profile", "*.json")])
        if path:
            import json
            try:
                Path(path).write_text(json.dumps(self.profile.to_dict(), indent=2), encoding="utf-8")
            except OSError as exc:
                messagebox.showerror("Could not save profile", str(exc), parent=self)

    def choose_database(self):
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".sqlite3", confirmoverwrite=False,
                                          filetypes=[("Local DNS history", "*.sqlite3")])
        if path:
            if self.profile and Path(path).is_file():
                restored = Monitor(self.profile)
                try:
                    HistoryStore.restore(path, restored)
                except (ValueError, sqlite3.Error, OSError) as exc:
                    messagebox.showerror("Could not read history", str(exc), parent=self)
                    return
                self.monitor = restored
                self.filter_changed()
            self.database = path
            self.status.set("Local history selected. It will be written when monitoring starts.")

    def start(self):
        if self.runner and self.runner.running:
            return
        if not self.profile:
            return self.configure_profile()
        # A stopped run can resume without losing the bounded session window.
        self.runner = Runner(self.monitor, self.database)
        self.runner.start()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")

    def stop(self):
        if self.runner:
            self.runner.stop()
            self.start_button.configure(state="disabled")
            self.stop_button.configure(state="disabled")
            self.status.set("Stopping · finishing in-flight queries")

    def selected_rows(self):
        check = None if self.check_var.get() == "All checks" else self.check_var.get()
        span = {"Last 15 minutes": 15, "Last hour": 60}.get(self.window_var.get())
        since = datetime.now(timezone.utc)-timedelta(minutes=span) if span else None
        return [row for row in channel_rows(self.monitor, check, since=since)
                if (self.family_var.get() == "All" or row["resolver"].family == self.family_var.get())
                and (self.resolver_var.get() == "All resolvers" or row["resolver"].name == self.resolver_var.get())]

    def refresh(self):
        if self.closing and (not self.runner or not self.runner.running):
            self.destroy()
            if self.on_closed:
                self.on_closed()
            return
        running = self.runner is not None and self.runner.running
        self.start_button.configure(state="disabled" if running or self.closing or not self.profile else "normal")
        self.stop_button.configure(state="normal" if running and not self.runner.stop_event.is_set() else "disabled")
        for button in (self.settings_button, self.load_button, self.history_button):
            button.configure(state="disabled" if running else "normal")
        if self.monitor:
            rows = self.selected_rows()
            healthy = sum(row["state"] == "HEALTHY" for row in rows)
            attention = sum(row["state"] in ("DEGRADED", "DOWN") for row in rows)
            stale = sum(row["state"] == "STALE" for row in rows)
            unknown = sum(row["state"] == "UNKNOWN" for row in rows)
            self.summary.set(f"{healthy} healthy   ·   {attention} need attention   ·   {stale} stale   ·   {unknown} not checked   ·   {sum(row['stats']['attempts'] for row in rows)} probes in window")
            for item in self.table.get_children():
                if item not in [row["row_id"] for row in rows]:
                    self.table.delete(item)
            checks_by_key = {(target.name, check.name): check for target, check in self.monitor.jobs}
            for index, row in enumerate(rows):
                resolver, stats = row["resolver"], row["stats"]
                latest = row["samples"][-1] if row["samples"] else None
                check = checks_by_key[(resolver.name, row["channel"])]
                dnssec = "Not requested"
                if check.dnssec:
                    dnssec = "Not checked" if latest is None else "No reply" if latest.latency_ms is None else "AD asserted" if latest.authenticated_data else "AD missing" if check.require_ad else "AD absent"
                result = "No samples" if latest is None else latest.status + (" · failed" if not latest.healthy else "")
                values = (resolver.name, row["channel"], STATE_LABEL[row["state"]], result,
                          fmt(latest.latency_ms if latest else None, 2), dnssec,
                          fmt(stats["availability_pct"]), fmt(stats["timeout_pct"]), fmt(stats["median_ms"]),
                          fmt(stats["p95_ms"]), stats["attempts"], resolver.address, resolver.site or "—", resolver.family, fmt(stats["iqr_ms"]))
                tags = ("failed",) if latest and not latest.healthy else ()
                if self.table.exists(row["row_id"]):
                    self.table.item(row["row_id"], values=values, tags=tags)
                    self.table.move(row["row_id"], "", index)
                else:
                    self.table.insert("", "end", iid=row["row_id"], values=values, tags=tags)
            events = self.monitor.event_snapshot()
            signature = (self.monitor.rounds, self.check_var.get(), self.family_var.get(), self.window_var.get(), self.resolver_var.get(), len(events),
                         tuple((row["row_id"], len(row["samples"]), row["state"]) for row in rows))
            if signature != self.last_render:
                self.draw_charts(rows)
                selected_samples = sorted((sample for row in rows for sample in row["samples"]), key=lambda sample: sample.timestamp, reverse=True)[:500]
                for item in self.responses.get_children():
                    self.responses.delete(item)
                self.response_samples = {str(index): sample for index, sample in enumerate(selected_samples)}
                for key, sample in self.response_samples.items():
                    self.responses.insert("", "end", iid=key, values=(sample.timestamp, sample.resolver, sample.check,
                                          sample.status, fmt(sample.latency_ms, 2), "; ".join(sample.answers)))
                for item in self.event_table.get_children():
                    self.event_table.delete(item)
                for event in reversed(events):
                    self.event_table.insert("", "end", values=(event.timestamp, event.resolver, event.check, event.state, event.detail))
                self.report.configure(state="normal")
                self.report.delete("1.0", "end")
                self.report.insert("1.0", report_text(self.monitor))
                self.report.configure(state="disabled")
                self.last_render = signature
            storage = "local SQLite history enabled" if self.database else "session memory only"
            if self.runner and self.runner.error:
                self.status.set("Monitoring stopped after a collection/storage error · open Measurement guide for details")
            elif running:
                verb = "Stopping" if self.runner.stop_event.is_set() else "Monitoring"
                self.status.set(f"{verb} · {self.monitor.rounds} collection cycles · {self.monitor.completed_in_cycle}/{self.monitor.total_in_cycle} probes in current/last cycle · {storage} · UTC")
            else:
                self.status.set(f"Not running · {storage} · rolling limit {self.profile.history_samples} samples per resolver/check")
        else:
            if self.last_render is None:
                self.draw_charts([])
                self.last_render = "empty"
        self.after(500, self.refresh)

    def draw_charts(self, rows):
        all_count = len(rows)
        rows = rows[:12]
        self.scope_note.set(f"Charts: {len(rows)} of {all_count} series · filter to focus" if all_count else "Configure domains and connection methods to begin.")
        for name, figure in self.figures.items():
            figure.clear()
            if name == "trends" and any(row["samples"] for row in rows):
                self.draw_timeline(figure, rows)
                self.canvases[name].draw_idle()
                continue
            axis = figure.add_subplot(111)
            axis.set_facecolor("white")
            axis.spines[["top", "right"]].set_visible(False)
            if not any(row["samples"] for row in rows):
                axis.text(.5, .5, "No measurements yet\nConfigure your internal resolvers and checks, then start monitoring.",
                          transform=axis.transAxes, ha="center", va="center", color="#526675")
                axis.set_xticks([])
                axis.set_yticks([])
                self.canvases[name].draw_idle()
                continue
            if name == "comparison":
                positions = list(range(len(rows)))
                for offset, key, color, label in ((-.18, "median_ms", "#176a9b", "Median"), (.18, "p95_ms", "#83aac2", "P95")):
                    axis.barh([value + offset for value in positions],
                              [row["stats"][key] if row["stats"][key] is not None else math.nan for row in rows],
                              height=.32, color=color, label=label)
                axis.set_yticks(positions, [row["label"] for row in rows])
                axis.invert_yaxis()
                axis.set_xlim(left=0)
                axis.set_xlabel("Healthy-check response time (ms)")
                axis.set_title("Response comparison · sorted by failure rate, then median", loc="left", fontsize=11)
                axis.grid(axis="x", color="#e0e6eb", linewidth=.6)
                axis.set_axisbelow(True)
                axis.legend(frameon=False, ncol=2, loc="lower right")
                if all(row["stats"]["median_ms"] is None for row in rows):
                    axis.text(.5, .5, "No healthy responses in this window", transform=axis.transAxes, ha="center")
            elif name == "trends":
                for index, row in enumerate(rows):
                    samples = row["samples"][-240:]
                    axis.plot([datetime.fromisoformat(sample.timestamp) for sample in samples],
                              [sample.latency_ms if sample.healthy and sample.latency_ms is not None else math.nan for sample in samples],
                              label=row["resolver"].name, color=COLORS[index % len(COLORS)], linewidth=1.3, marker=".", markersize=3)
                values = [sample.latency_ms for row in rows for sample in row["samples"][-240:]
                          if sample.healthy and sample.latency_ms is not None]
                upper = max(1, max(values)*1.25) if values else self.profile.slow_ms
                if self.profile.slow_ms <= upper:
                    axis.axhline(self.profile.slow_ms, color="#af601a", linestyle="--", linewidth=1, label="Slow threshold")
                else:
                    axis.text(.99, .98, f"Slow threshold {self.profile.slow_ms:g} ms (above view)", transform=axis.transAxes, ha="right", va="top", fontsize=8)
                axis.xaxis.set_major_formatter(mdates.ConciseDateFormatter(axis.xaxis.get_major_locator(), tz=timezone.utc))
                axis.set_ylabel("Response time (ms)")
                axis.set_xlabel("UTC · failed checks are gaps")
                axis.set_ylim(0, upper)
                axis.grid(axis="y", color="#e0e6eb", linewidth=.6)
                axis.set_title("Recent probes · choose one check for like-for-like comparison", loc="left", fontsize=11)
                axis.legend(frameon=False, fontsize=8, ncol=min(4, len(rows)+1))
            else:
                timestamps = sorted({sample.cycle_id or sample.timestamp for row in rows for sample in row["samples"]})[-60:]
                matrix = []
                for row in rows:
                    buckets = {}
                    for sample in row["samples"]:
                        state = 3 if not sample.healthy else 2 if sample.latency_ms and sample.latency_ms > self.profile.slow_ms else 1
                        stamp = sample.cycle_id or sample.timestamp
                        buckets[stamp] = max(buckets.get(stamp, 0), state)
                    matrix.append([buckets.get(timestamp, 0) for timestamp in timestamps])
                axis.imshow(matrix, aspect="auto", interpolation="nearest", vmin=0, vmax=3,
                            cmap=ListedColormap(["#dfe5e9", "#24806d", "#bd7a26", "#b44552"]))
                if len(timestamps) <= 30 and len(rows) <= 12:
                    for row_index, values in enumerate(matrix):
                        for column, value in enumerate(values):
                            axis.text(column, row_index, ("—", "H", "S", "F")[value], ha="center", va="center",
                                      color="#172b3a" if value == 0 else "white", fontsize=7)
                axis.set_yticks(range(len(rows)), [row["label"] for row in rows])
                ticks = sorted(set((0, len(timestamps)//2, len(timestamps)-1)))
                axis.set_xticks(ticks, [timestamps[index][11:19] for index in ticks])
                axis.set_xlabel("UTC cycle start · actual sampled cycles; gaps are not filled")
                axis.legend(handles=[Patch(color=color, label=label) for color, label in (("#24806d", "Healthy"), ("#bd7a26", "Slow"), ("#b44552", "Failed"), ("#e2e7ec", "No sample"))], loc="upper right", frameon=True, fontsize=8, ncol=4)
                axis.set_title("Recent outcomes · H healthy / S slow / F failed / — no sample · export samples for the full table", loc="left", fontsize=9)
            figure.tight_layout(pad=1.8)
            self.canvases[name].draw_idle()

    def draw_timeline(self, figure, rows):
        grid = figure.add_gridspec(2, 1, height_ratios=(4, 1.2), hspace=.12)
        axis = figure.add_subplot(grid[0])
        strip = figure.add_subplot(grid[1], sharex=axis)
        self.point_sources = {}
        events = self.monitor.event_snapshot()
        answer_changes = {(event.resolver, event.check, event.timestamp) for event in events if event.state == "ANSWER_CHANGED"}
        max_gap = max(30, self.profile.interval_s*3+self.profile.timeout_s)
        latencies = []
        for index, row in enumerate(rows):
            samples = row["samples"][-240:]
            xs, ys, sources = [], [], []
            previous = None
            for sample in samples:
                stamp = datetime.fromisoformat(sample.timestamp)
                if previous and (stamp-previous).total_seconds() > max_gap:
                    xs.append(stamp)
                    ys.append(math.nan)
                    sources.append(None)
                xs.append(stamp)
                ys.append(sample.latency_ms if sample.latency_ms is not None else math.nan)
                sources.append(sample)
                if sample.latency_ms is not None:
                    latencies.append(sample.latency_ms)
                previous = stamp
            line, = axis.plot(xs, ys, color=COLORS[index % len(COLORS)], label=row["label"],
                              marker=".", markersize=4, linewidth=1.2, picker=5)
            self.point_sources[line] = sources
            errors = [sample for sample in samples if not sample.healthy and sample.latency_ms is not None]
            if errors:
                points, = axis.plot([datetime.fromisoformat(sample.timestamp) for sample in errors],
                                    [sample.latency_ms for sample in errors], color="#b44552", linestyle="none", marker="x", picker=5)
                self.point_sources[points] = errors
            changes = [sample for sample in samples if (sample.resolver, sample.check, sample.timestamp) in answer_changes and sample.latency_ms is not None]
            if changes:
                points, = axis.plot([datetime.fromisoformat(sample.timestamp) for sample in changes],
                                    [sample.latency_ms for sample in changes], color="#bd7a26", linestyle="none", marker="D", markersize=5, picker=5)
                self.point_sources[points] = changes
            colors = ["#b44552" if not sample.healthy else "#bd7a26" if sample.latency_ms is not None and sample.latency_ms > self.profile.slow_ms else "#24806d" for sample in samples]
            points = strip.scatter([datetime.fromisoformat(sample.timestamp) for sample in samples],
                                   [index]*len(samples), c=colors, marker="s", s=24, picker=5)
            self.point_sources[points] = samples
        upper = max(1, max(latencies)*1.25) if latencies else self.profile.slow_ms
        if self.profile.slow_ms <= upper:
            axis.axhline(self.profile.slow_ms, color="#af601a", linestyle="--", linewidth=1, label="Slow threshold")
        else:
            axis.text(.99, .98, f"Slow > {self.profile.slow_ms:g} ms (above view)", transform=axis.transAxes, ha="right", va="top", fontsize=8)
        axis.set_ylim(0, upper)
        axis.set_ylabel("DNS response time (ms)")
        axis.set_title("DNS responses over time · click a point to inspect the reply", loc="left", fontsize=11)
        axis.grid(axis="y", color="#e0e6eb", linewidth=.6)
        axis.tick_params(labelbottom=False)
        axis.legend(frameon=False, fontsize=8, ncol=min(4, len(rows)+1), loc="upper left")
        strip.set_yticks(range(len(rows)), [row["label"] for row in rows], fontsize=8)
        strip.set_ylim(len(rows)-.5, -.5)
        locator = mdates.AutoDateLocator(minticks=3, maxticks=8)
        strip.xaxis.set_major_locator(locator)
        strip.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator, tz=timezone.utc))
        strip.set_xlabel("UTC · status strip: healthy / slow / failed · x = unhealthy reply; diamond = answer changed")
        for target in (axis, strip):
            target.set_facecolor("white")
            target.spines[["top", "right"]].set_visible(False)
        figure.subplots_adjust(left=.18, right=.97, top=.9, bottom=.16)

    def inspect_sample(self, sample):
        text = (f"{sample.timestamp} · {sample.resolver} ({sample.address}, {sample.family}) · {sample.check}\n"
                f"{sample.domain} {sample.record_type} · requested {sample.requested_transport or sample.transport}; actual {sample.transport} · "
                f"{sample.status} · {fmt(sample.latency_ms, 2)} ms · {'healthy' if sample.healthy else 'failed check'}\n"
                f"Answer: {'; '.join(sample.answers) or '(none)'}\n"
                f"DNSSEC requested: {sample.dnssec_requested}; resolver AD asserted: {sample.authenticated_data}. {sample.detail}")
        self.inspector.configure(state="normal")
        self.inspector.delete("1.0", "end")
        self.inspector.insert("1.0", text)
        self.inspector.configure(state="disabled")

    def pick_sample(self, event):
        samples = self.point_sources.get(event.artist, [])
        for index in event.ind:
            if int(index) < len(samples) and samples[int(index)] is not None:
                self.inspect_sample(samples[int(index)])
                return

    def select_sample(self, event=None):
        if self.responses.selection():
            sample = self.response_samples.get(self.responses.selection()[0])
            if sample:
                self.inspect_sample(sample)
                self.tabs.select(self.timeline_frame)

    def details(self, event=None):
        if not self.table.selection() or not self.monitor:
            return
        selected = next((row for row in self.selected_rows() if row["row_id"] == self.table.selection()[0]), None)
        if selected and selected["samples"]:
            self.inspect_sample(selected["samples"][-1])
            self.tabs.select(self.timeline_frame)
        else:
            messagebox.showinfo("Test status", "No completed probes for this test in the selected window.", parent=self)

    def help(self):
        detail = self.runner.error if self.runner and self.runner.error else ""
        messagebox.showinfo("Measurement guide", "Probes run from this computer, using only your configured resolver IPs and DNS names. Site labels identify resolvers, not remote probe locations.\n\n"
            "Test status stays visible above every chart. Each row is one resolver/domain/method, with its latest DNS result, latency and DNSSEC AD assertion alongside separate rolling metrics. All checks are shown by default. Double-click a row or press Enter to inspect that test. DNSSEC AD is a resolver assertion, not local signature validation.\n\n"
            "Success % = healthy completed probes / all completed probes in the rolling window. This is sampled availability, not wall-clock uptime. Expected NXDOMAIN can be healthy. Allowed address checks detect unexpected answers.\n\n"
            "Timeline plots timed DNS replies, including failed-check replies marked x. Missing replies and collection gaps stay gaps; the lower strip includes the last 240 completed probes per visible series. Diamonds mark changed answer sets. Select points or timestamped Responses rows for exact results. Responses shows the latest 500 filtered samples; CSV exports the full filtered window; reports cover all retained channels.\n\n"
            "Median, P95 and IQR use healthy checks only. IQR describes jitter. Every configured connection method has a separate series/check label. Repeated names may use resolver caches.\n\n"
            "DNSSEC is independent of transport. DO requests DNSSEC records; optional AD checking relies on the resolver's authenticated-data assertion. This client does not independently verify signature chains. A known-bogus name with expected SERVFAIL can be configured as a separate control. TLS/HTTPS certificate validation stays enabled; a private CA bundle is optional.\n\n"
            "Down requires consecutive failures; recovery requires the configured healthy streak. Slow responses are degraded. Old samples become stale. Events are recorded locally; no external notifications are sent.\n\n"
            "Charts show a bounded window. Selecting an existing history database restores matching-profile samples; health stays unverified until fresh probes arrive. SQLite retains samples/events for the configured retention period. Closing the app stops this monitor.\n\n" + detail, parent=self)

    def export_csv(self):
        if not self.monitor:
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", filetypes=[("Probe history", "*.csv")])
        if path:
            try:
                export_samples(path, sorted((sample for row in self.selected_rows() for sample in row["samples"]), key=lambda sample: sample.timestamp))
            except OSError as exc:
                messagebox.showerror("Could not export samples", str(exc), parent=self)

    def export_report(self):
        if not self.monitor:
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".txt", filetypes=[("Monitoring report", "*.txt")])
        if path:
            try:
                Path(path).write_text(report_text(self.monitor), encoding="utf-8")
            except OSError as exc:
                messagebox.showerror("Could not save report", str(exc), parent=self)

    def close(self):
        self.closing = True
        self.stop()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Corporate DNS fleet dashboard")
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--database", type=Path)
    args = parser.parse_args()
    try:
        profile = Profile.load(args.profile) if args.profile else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    root = tk.Tk()
    root.withdraw()
    MonitorWindow(root, profile, args.database, on_closed=root.destroy)
    root.mainloop()


if __name__ == "__main__":
    main()

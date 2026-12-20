#!/usr/bin/env python3
"""
serialpicker — a GTK4 picker for USB serial adapters (console over USB).

The serial-side sibling of v4lpicker: the serial console ports of several
servers are wired into this machine through USB serial adapters, and this
app lets you open a console on any of them.

It deliberately does NOT embed a terminal — the only embeddable widget
(Vte) is GTK3-only, and writing a VT emulator from scratch would be
overkill for a picker. Instead, opening a console delegates to the real
terminal emulator (gnome-console / kgx) running picocom:

    kgx -T "serial: <name>" -e picocom --baud 115200 ... /dev/ttyUSB0

All serial I/O is picocom's job; serialpicker only discovers, names,
launches, and tracks which ports are in use.

Unlike v4lpicker there is no one-device-at-a-time restriction: serial
bandwidth is tiny, so any number of consoles can be open at once. A single
port, however, can only carry one console (picocom locks the device).

Dependencies — all part of a standard GNOME stack, nothing extra:
    Python 3 + PyGObject (GTK4), gnome-console (kgx), picocom.

Usage:
    serialpicker                  # open the picker window
    serialpicker --list           # list serial adapters and exit
    serialpicker --baud 9600      # default baud for ports without settings
    serialpicker --device /dev/ttyUSB0   # open that console at startup
"""

from __future__ import annotations

import argparse
import bisect
import glob
import json
import os
import re
import signal
import stat
import subprocess
import sys

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib, Gdk  # noqa: E402

APP_ID = "org.serialpicker.Console"
CONFIG_DIR = os.path.join(GLib.get_user_config_dir(), "serialpicker")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

# The terminal emulator and the serial client that do the actual I/O.
# NB: the freedesktop "Terminal Intent" spec (draft, unimplemented) would standardize terminal selection: https://specifications.freedesktop.org/terminal-intent/latest/
TERMINAL = "kgx"        # gnome-console
CLIENT = "picocom"

DEFAULT_BAUD = 115200
REFRESH_MS = 2000       # how often the "port in use" state is re-checked

BAUD_CHOICES = (300, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200,
                230400, 460800, 921600, 1000000, 1500000, 2000000)
PARITIES = ("none", "odd", "even")
DATABITS = (5, 6, 7, 8)
STOPBITS = (1, 2)
FLOWS = ("none", "hardware", "software")

# picocom wants single letters for parity / flow control.
_PARITY_CH = {"none": "n", "odd": "o", "even": "e"}
_FLOW_CH = {"none": "n", "hardware": "h", "software": "x"}

# Friendly names for the common USB-serial kernel drivers.
_DRIVER_NAMES = {
    "ftdi_sio": "FTDI",
    "pl2303": "Prolific",
    "ch341": "CH340",
    "ch341-uart": "CH340",
    "cp210x": "CP210x",
    "cdc_acm": "CDC-ACM",
    "usbserial": "USB serial",
    "keyspan": "KeySpan",
    "keyspan_pda": "KeySpan PDA",
    "mos7840": "MOS7840",
    "mos7920": "MOS7920",
}


# --------------------------------------------------------------------------- #
#  Device discovery (sysfs + /dev/serial symlinks — no external tools)
# --------------------------------------------------------------------------- #

def _tty_sort_key(path: str):
    base = os.path.basename(path)
    m = re.search(r"(\d+)$", base)
    return (base.rstrip("0123456789"), int(m.group(1)) if m else 0)


def _serial_links():
    """Map realpath(tty) -> (unique by-id or None, canonical by-path or None).

    Mirrors v4lpicker: a by-id identifier that is not unique (two identical
    adapters without a USB serial) is useless as a stable key, so it is
    dropped; callers fall back to the physical port (by-path). A device can
    have several by-path links (usb/usbv2 views of the same port); the
    lexicographically first one is used as the canonical anchor.
    """
    byid_of, byid_count = {}, {}
    for link in glob.glob("/dev/serial/by-id/*"):
        rp = os.path.realpath(link)
        b = os.path.basename(link)
        byid_of.setdefault(rp, b)
        byid_count[b] = byid_count.get(b, 0) + 1
    bypath_of = {}
    for link in glob.glob("/dev/serial/by-path/*"):
        rp = os.path.realpath(link)
        bypath_of.setdefault(rp, []).append(os.path.basename(link))

    out = {}
    for rp in set(byid_of) | set(bypath_of):
        ident = byid_of.get(rp)
        if ident and byid_count.get(ident, 0) > 1:
            ident = None
        ports = sorted(bypath_of.get(rp, []))
        out[rp] = (ident, ports[0] if ports else None)
    return out


def scan_devices() -> list[dict]:
    """Enumerate USB serial adapters (/dev/ttyUSB*, /dev/ttyACM*)."""
    paths = set()
    for pat in ("/dev/ttyUSB*", "/dev/ttyACM*"):
        for p in glob.glob(pat):
            try:
                if stat.S_ISCHR(os.stat(p).st_mode):
                    paths.add(p)
            except OSError:
                continue
    links = _serial_links()
    devs = []
    for p in sorted(paths, key=_tty_sort_key):
        driver = None
        try:
            driver = os.path.basename(
                os.path.realpath(f"/sys/class/tty/{os.path.basename(p)}/device/driver"))
        except OSError:
            pass
        ident, port = links.get(os.path.realpath(p), (None, None))
        devs.append({"path": p,
                     "driver": driver,
                     "driver_label": _DRIVER_NAMES.get(driver, driver or "serial"),
                     "byid": ident, "port": port})
    return devs


def short_port(dev: dict) -> str:
    """Compact form of the by-path anchor, e.g. '1.1' for 'usb-0:1.1:1.0'."""
    p = dev.get("port")
    if not p:
        return ""
    m = re.search(r"usbv?\d*-0:([^:]+):", p)
    return m.group(1) if m else p


# --------------------------------------------------------------------------- #
#  Open-state tracking (which pids hold a port — pure /proc, no tools)
# --------------------------------------------------------------------------- #

def _comm(pid: str) -> str:
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return ""


def scan_open(devices: list[dict]) -> dict:
    """Map device path -> [(pid, kind)] for processes holding the port.

    kind is 'console' for the picocom process itself and 'other' for
    anything else (a leftover shell, a monitor, ...). Only processes of the
    current user are visible, which is exactly what we care about.
    """
    paths = {d["path"] for d in devices}
    openers = {p: [] for p in paths}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        fddir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fddir)
        except OSError:
            continue
        hit = None
        for fd in fds:
            try:
                tgt = os.readlink(f"{fddir}/{fd}")
            except OSError:
                continue
            if tgt in paths:
                hit = tgt
                break
        if hit:
            kind = "console" if _comm(pid) == CLIENT else "other"
            openers[hit].append((int(pid), kind))
    return openers


# --------------------------------------------------------------------------- #
#  Config: names + per-port serial settings
# --------------------------------------------------------------------------- #

def read_config() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def entry_matches(e: dict, dev: dict) -> bool:
    """True if config entry *e* is the one that names/configures *dev*.

    1. by unique by-id identifier — the name follows the adapter even if the
       USB cable is moved to a different port;
    2. by physical USB port — the only stable anchor for identical adapters
       (no serial). A port entry whose by-id differs from the device's is
       NOT matched: after a swap that port belongs to a different adapter.
    """
    ident = dev.get("byid")
    if ident and e.get("byid") == ident:
        return True
    port = dev.get("port")
    return (port is not None and e.get("port") == port
            and e.get("byid") in (None, ident))


def find_entry(entries: list[dict], dev: dict):
    for e in entries:
        if entry_matches(e, dev):
            return e
    return None


def effective_serial(entries: list[dict], dev: dict, default_baud: int) -> dict:
    """Defaults merged with the port's saved settings (if any)."""
    s = {"baud": default_baud, "parity": "none", "databits": 8,
         "stopbits": 1, "flow": "none"}
    e = find_entry(entries, dev)
    saved = (e or {}).get("serial")
    if isinstance(saved, dict):
        for k in s:
            if k in saved:
                s[k] = saved[k]
    return s


def serial_args(s: dict) -> list[str]:
    """picocom flags for a serial-settings dict."""
    return ["--baud", str(s["baud"]),
            "--parity", _PARITY_CH[s["parity"]],
            "--databits", str(s["databits"]),
            "--stopbits", str(s["stopbits"]),
            "--flow", _FLOW_CH[s["flow"]]]


# --------------------------------------------------------------------------- #
#  One row in the device list
# --------------------------------------------------------------------------- #

class DeviceRow:
    """One adapter: info + Open/Close + rename + COM-settings buttons."""

    def __init__(self, win: "SerialPickerWindow", dev: dict):
        self.win = win
        self.dev = dev

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        for m in ("margin_top", "margin_bottom", "margin_start", "margin_end"):
            getattr(box, f"set_{m}")(6)

        self.name_lbl = Gtk.Label()
        self.name_lbl.set_xalign(0)
        self.name_lbl.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        self.sub_lbl = Gtk.Label()
        self.sub_lbl.set_xalign(0)
        self.sub_lbl.set_ellipsize(3)
        self.sub_lbl.add_css_class("dim-label")
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        left.set_hexpand(True)
        left.append(self.name_lbl)
        left.append(self.sub_lbl)

        self.state_lbl = Gtk.Label()

        self.open_btn = Gtk.Button(label="Open")
        self.open_btn.connect("clicked", self._on_toggle)
        self.rename_btn = Gtk.Button.new_from_icon_name("document-edit-symbolic")
        self.rename_btn.set_tooltip_text("Rename this adapter")
        self.rename_btn.connect("clicked", lambda *_: win.rename_dialog(dev))
        self.settings_btn = Gtk.Button.new_from_icon_name("preferences-system-symbolic")
        self.settings_btn.set_tooltip_text("Serial (COM) settings for this port")
        self.settings_btn.connect("clicked", lambda *_: win.settings_dialog(dev))

        box.append(left)
        box.append(self.state_lbl)
        box.append(self.open_btn)
        box.append(self.rename_btn)
        box.append(self.settings_btn)
        self.widget = box
        self.refresh_labels()

    def _on_toggle(self, _btn):
        if self.open_btn.get_label() == "Close":
            self.win.close_device(self.dev)
        else:
            self.win.open_device(self.dev)

    def refresh_labels(self):
        dev = self.dev
        self.name_lbl.set_text(self.win.display_name(dev))
        sub = dev["path"]
        port = short_port(dev)
        if port:
            sub += f"  ·  port {port}"
        self.sub_lbl.set_text(sub)
        s = self.win.effective_serial(dev)
        self.widget.set_tooltip_text(
            f"{dev['path']}\n"
            f"driver: {dev['driver'] or '?'}  ({dev['driver_label']})\n"
            f"by-id: {dev.get('byid') or '(none — adapter has no USB serial)'}\n"
            f"by-path: {dev.get('port') or '(unknown)'}\n"
            f"serial: {s['baud']} {s['databits']}"
            f"{_PARITY_CH[s['parity']].upper()}{s['stopbits']}, flow {s['flow']}")

    def refresh_state(self, openers: list):
        console = [p for p, k in openers if k == "console"]
        other = [p for p, k in openers if k == "other"]
        self.state_lbl.remove_css_class("state-open")
        self.state_lbl.remove_css_class("state-busy")
        if console:
            self.state_lbl.set_text(f"● open · pid {console[0]}")
            self.state_lbl.add_css_class("state-open")
            self.open_btn.set_label("Close")
            self.open_btn.set_sensitive(True)
            self.open_btn.set_tooltip_text("Close this console (SIGTERM to picocom)")
        elif other:
            self.state_lbl.set_text(f"● in use · pid {other[0]}")
            self.state_lbl.add_css_class("state-busy")
            self.open_btn.set_label("Open")
            self.open_btn.set_sensitive(False)
            self.open_btn.set_tooltip_text(
                f"Port is held by another process (pid {other[0]})")
        else:
            self.state_lbl.set_text("")
            self.open_btn.set_label("Open")
            self.open_btn.set_sensitive(True)
            self.open_btn.set_tooltip_text("Open a console on this port")


# --------------------------------------------------------------------------- #
#  Main window
# --------------------------------------------------------------------------- #

class SerialPickerWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, default_baud: int = DEFAULT_BAUD):
        super().__init__(application=app)
        self.set_default_size(780, 460)
        self.set_title("serialpicker")

        self._default_baud = default_baud
        self._cfg = read_config()
        self._entries: list[dict] = self._cfg.get("devices", [])
        self._devices: list[dict] = []
        self._rows: list[DeviceRow] = []
        self._open_state: dict = {}
        self._launching: set = set()  # paths we just launched, not yet visible

        self._build_ui()
        self._load_css()

        self.connect("close-request", self._on_close_request)
        self._timer = GLib.timeout_add(REFRESH_MS, self._tick_open_state)
        self.rescan()

    # -- UI construction --------------------------------------------------- #

    def _build_ui(self):
        header = Gtk.HeaderBar()
        header.set_show_title_buttons(True)
        self.set_titlebar(header)

        rb = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        rb.set_tooltip_text("Rescan serial adapters (r)")
        rb.connect("clicked", lambda *_: self.rescan())
        header.pack_end(rb)

        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        for m in ("margin_top", "margin_bottom", "margin_start", "margin_end"):
            getattr(self.list_box, f"set_{m}")(8)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(self.list_box)
        scroller.set_vexpand(True)

        self.status = Gtk.Label()
        self.status.set_xalign(0)
        self.status.set_margin_start(10)
        self.status.set_margin_end(10)
        self.status.set_margin_top(3)
        self.status.set_margin_bottom(3)
        self.status.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        self.status.add_css_class("status")

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(scroller)
        root.append(self.status)
        self.set_child(root)

        key = Gtk.EventControllerKey.new()
        key.connect("key-pressed", self._on_key)
        self.add_controller(key)

    def _load_css(self):
        css = b"""
        .status { color: #b8b8b8; }
        .status-error { color: #ff7a7a; }
        .state-open { color: #4e9a06; }
        .state-busy { color: #ce5c00; }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        try:
            prio = Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        except AttributeError:
            prio = Gtk.StyleProviderPriority.APPLICATION
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, prio)

    # -- device list -------------------------------------------------------- #

    def rescan(self):
        self._devices = scan_devices()
        box = self.list_box
        child = box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        self._rows = []
        if not self._devices:
            lbl = Gtk.Label(label="No USB serial adapters found.")
            lbl.set_margin_top(12)
            lbl.set_margin_bottom(12)
            box.append(lbl)
        else:
            for dev in self._devices:
                row = DeviceRow(self, dev)
                self._rows.append(row)
                box.append(row.widget)
        self._tick_open_state()

    def _tick_open_state(self):
        self._open_state = scan_open(self._devices)
        for row in self._rows:
            row.refresh_state(self._open_state.get(row.dev["path"], []))
        return True

    def _refresh_labels(self):
        for row in self._rows:
            row.refresh_labels()

    # -- naming / settings accessors --------------------------------------- #

    def display_name(self, dev: dict) -> str:
        e = find_entry(self._entries, dev)
        name = (e or {}).get("name")
        if name:
            return name
        return f"{dev['driver_label']} ({os.path.basename(dev['path'])})"

    def effective_serial(self, dev: dict) -> dict:
        return effective_serial(self._entries, dev, self._default_baud)

    def _upsert_entry(self, dev: dict, **changes) -> dict:
        """The entry that names/configures this device; merges duplicates."""
        matches = [e for e in self._entries if entry_matches(e, dev)]
        if matches:
            merged = dict(matches[0])
            for extra in matches[1:]:
                for k, v in extra.items():
                    if k not in merged or merged[k] is None:
                        merged[k] = v
        else:
            merged = {"byid": dev.get("byid"), "port": dev.get("port")}
        merged.update(changes)
        self._entries = [e for e in self._entries if not entry_matches(e, dev)]
        self._entries.append(merged)
        return merged

    # -- opening / closing consoles ----------------------------------------- #

    def open_device(self, dev: dict):
        if dev["path"] in self._launching:
            self._set_status(
                f"⚠  {self.display_name(dev)} is already launching …", True)
            return
        openers = self._open_state.get(dev["path"], [])
        if any(k == "console" for _, k in openers):
            pid = next(p for p, k in openers if k == "console")
            self._set_status(
                f"⚠  {self.display_name(dev)} is already open (pid {pid}).", True)
            return
        if openers:
            pid = openers[0][0]
            self._set_status(
                f"⚠  {self.display_name(dev)} is in use by another process "
                f"(pid {pid}); close it first.", True)
            return
        for prog in (TERMINAL, CLIENT):
            if not GLib.find_program_in_path(prog):
                self._set_status(f"⚠  {prog} not found — cannot open a console.",
                                 True)
                return
        s = self.effective_serial(dev)
        argv = ([TERMINAL, "-T", f"serial: {self.display_name(dev)}", "-e"]
                + [CLIENT] + serial_args(s) + [dev["path"]])
        try:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError as exc:
            self._set_status(f"⚠  Could not launch {TERMINAL}: {exc}", True)
            return
        self._launching.add(dev["path"])
        self._set_status(
            f"Opening {self.display_name(dev)} @ {s['baud']} baud "
            f"({dev['path']}) …", False)
        GLib.timeout_add(500, lambda: (self._tick_open_state(), False)[1])
        GLib.timeout_add(2500,
                         lambda p=dev["path"]: (self._launching.discard(p), False)[1])

    def close_device(self, dev: dict):
        openers = self._open_state.get(dev["path"], [])
        pids = [p for p, k in openers if k == "console"]
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        self._set_status(f"Closing {self.display_name(dev)} …", False)
        GLib.timeout_add(600, lambda: (self._tick_open_state(), False)[1])

    # -- status -------------------------------------------------------------- #

    def _set_status(self, text, is_error):
        self.status.set_text(text)
        if is_error:
            self.status.add_css_class("status-error")
        else:
            self.status.remove_css_class("status-error")

    # -- input --------------------------------------------------------------- #

    def _on_key(self, _ctrl, keyval, _keycode, _state):
        if Gdk.KEY_1 <= keyval <= Gdk.KEY_9:
            idx = keyval - Gdk.KEY_1
            if idx < len(self._devices):
                self.open_device(self._devices[idx])
                return True
        if keyval == Gdk.KEY_r:
            self.rescan()
            return True
        return False

    # -- rename dialog -------------------------------------------------------- #

    def rename_dialog(self, dev: dict):
        e = find_entry(self._entries, dev)
        dlg = Gtk.Dialog(transient_for=self, modal=True,
                         title=f"Rename  {dev['path']}")
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok = dlg.add_button("Rename", Gtk.ResponseType.OK)
        dlg.set_default_response(Gtk.ResponseType.OK)

        box = dlg.get_content_area()
        box.set_spacing(8)
        for m in ("margin_top", "margin_bottom", "margin_start", "margin_end"):
            getattr(box, f"set_{m}")(12)
        entry = Gtk.Entry()
        entry.set_text((e or {}).get("name") or "")
        entry.set_placeholder_text("e.g.  router-a")
        entry.set_activates_default(True)
        entry.set_width_chars(28)
        box.append(entry)
        hint = Gtk.Label(label="The name follows the adapter itself (via "
                               "/dev/serial/by-id) when that identifier is "
                               "unique; otherwise it is tied to the USB port.")
        hint.set_wrap(True)
        hint.set_xalign(0)
        hint.add_css_class("dim-label")
        box.append(hint)

        entry.connect("activate", lambda *_: ok.clicked())

        def _resp(_dlg, rid):
            if rid == Gtk.ResponseType.OK:
                self._set_name(dev, entry.get_text().strip())
            dlg.destroy()

        dlg.connect("response", _resp)
        dlg.present()

    def _set_name(self, dev: dict, name: str):
        self._upsert_entry(dev, name=name or None)
        # An entry with neither a name nor settings is dead weight: drop it.
        self._entries = [e for e in self._entries if e.get("name") or e.get("serial")]
        self._write_config()
        self._refresh_labels()

    # -- COM-settings dialog --------------------------------------------------- #

    def _dropdown(self, options, selected):
        strings = [str(o) for o in options]
        factory = Gtk.SignalListItemFactory()

        def _setup(_f, item):
            item.set_child(Gtk.Label())

        def _bind(_f, item):
            obj = item.get_item()
            text = obj.get_string() if hasattr(obj, "get_string") else str(obj)
            item.get_child().set_text(text)

        factory.connect("setup", _setup)
        factory.connect("bind", _bind)
        dd = Gtk.DropDown.new(Gtk.StringList.new(strings))
        dd.set_property("list-factory", factory)
        dd.set_selected(strings.index(str(selected)))
        return dd, strings

    def settings_dialog(self, dev: dict):
        s = self.effective_serial(dev)
        dlg = Gtk.Dialog(transient_for=self, modal=True,
                         title=f"Serial settings  {dev['path']}")
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok = dlg.add_button("Save", Gtk.ResponseType.OK)
        dlg.set_default_response(Gtk.ResponseType.OK)

        box = dlg.get_content_area()
        box.set_spacing(8)
        for m in ("margin_top", "margin_bottom", "margin_start", "margin_end"):
            getattr(box, f"set_{m}")(12)

        head = Gtk.Label(label=f"{self.display_name(dev)} — applied the next "
                               "time you open this console.")
        head.set_xalign(0)
        head.add_css_class("dim-label")
        box.append(head)

        bauds = list(BAUD_CHOICES)
        if s["baud"] not in bauds:
            bauds.insert(bisect.bisect_left(bauds, s["baud"]), s["baud"])
        baud_dd, baud_strs = self._dropdown(bauds, s["baud"])
        par_dd, _ = self._dropdown(PARITIES, s["parity"])
        dat_dd, _ = self._dropdown(DATABITS, s["databits"])
        sto_dd, _ = self._dropdown(STOPBITS, s["stopbits"])
        flo_dd, _ = self._dropdown(FLOWS, s["flow"])

        grid = Gtk.Grid()
        grid.set_row_spacing(6)
        grid.set_column_spacing(12)
        for i, (lab, dd) in enumerate((("Baud rate", baud_dd), ("Parity", par_dd),
                                       ("Data bits", dat_dd), ("Stop bits", sto_dd),
                                       ("Flow control", flo_dd))):
            l = Gtk.Label(label=lab)
            l.set_xalign(1)
            grid.attach(l, 0, i, 1, 1)
            grid.attach(dd, 1, i, 1, 1)
        box.append(grid)

        hint = Gtk.Label(label="These values are passed to picocom when the "
                               "console is opened. --baud on the command line "
                               "is only the default for ports without saved "
                               "settings.")
        hint.set_wrap(True)
        hint.set_xalign(0)
        hint.add_css_class("dim-label")
        box.append(hint)

        # "Use defaults" clears this port's saved settings. It reuses the
        # CANCEL response (dialog closes); the clicked handler runs first.
        def_btn = dlg.add_button("Use defaults", Gtk.ResponseType.CANCEL)

        def _clear(_b):
            self._clear_serial(dev)

        def_btn.connect("clicked", _clear)

        def _resp(_dlg, rid):
            if rid == Gtk.ResponseType.OK:
                self._save_serial(dev,
                                 baud_strs[baud_dd.get_selected()],
                                 PARITIES[par_dd.get_selected()],
                                 DATABITS[dat_dd.get_selected()],
                                 STOPBITS[sto_dd.get_selected()],
                                 FLOWS[flo_dd.get_selected()])
            dlg.destroy()

        dlg.connect("response", _resp)
        dlg.present()

    def _save_serial(self, dev: dict, baud: str, parity: str, databits: str,
                     stopbits: str, flow: str):
        self._upsert_entry(dev, serial={"baud": int(baud), "parity": parity,
                                        "databits": int(databits),
                                        "stopbits": int(stopbits),
                                        "flow": flow})
        self._write_config()
        self._refresh_labels()
        self._set_status(f"Saved serial settings for {self.display_name(dev)}.",
                         False)

    def _clear_serial(self, dev: dict):
        e = find_entry(self._entries, dev)
        if e and "serial" in e:
            e.pop("serial", None)
            self._entries = [x for x in self._entries
                             if x.get("name") or x.get("serial")]
            self._write_config()
            self._refresh_labels()
            self._set_status(
                f"Serial settings for {self.display_name(dev)} reset to "
                "defaults.", False)

    # -- persistence ------------------------------------------------------------ #

    def _write_config(self):
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            self._cfg["devices"] = self._entries
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self._cfg, f)
        except OSError:
            pass

    # -- cleanup ------------------------------------------------------------------ #

    def _on_close_request(self, _win):
        app = self.get_application()
        if app is not None:
            app.quit()
        return False  # allow the window to close normally

    def cleanup(self):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = None


# --------------------------------------------------------------------------- #
#  Application
# --------------------------------------------------------------------------- #

class SerialPickerApp(Gtk.Application):
    def __init__(self, default_baud=None, initial_device=None, quit_after=None):
        super().__init__(application_id=APP_ID)
        self.default_baud = default_baud
        self.initial_device = initial_device
        self.quit_after = quit_after
        self.window = None

    def do_activate(self):
        if self.window is None:
            dev = self.initial_device
            if isinstance(dev, str):
                dev = next((d for d in scan_devices() if d["path"] == dev), None)
            self.window = SerialPickerWindow(
                self, default_baud=self.default_baud or DEFAULT_BAUD)
            self.window.present()
            if dev is not None:
                self.window.open_device(dev)
            if self.quit_after:
                GLib.timeout_add(self.quit_after, lambda: (self.quit(), False)[1])
        else:
            self.window.present()

    def do_shutdown(self):
        if self.window is not None:
            self.window.cleanup()
        Gtk.Application.do_shutdown(self)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="serialpicker",
        description="Pick a USB serial adapter and open a serial console on it.")
    parser.add_argument("--list", action="store_true",
                        help="list serial adapters and exit")
    parser.add_argument("--device", "-d", metavar="DEV",
                        help="open this device's console at startup, "
                             "e.g. /dev/ttyUSB0")
    parser.add_argument("--baud", metavar="N", type=int, default=None,
                        help="default baud rate for ports without saved "
                             "settings (default: %d)" % DEFAULT_BAUD)
    parser.add_argument("--quit-after", metavar="MS", type=int, default=None,
                        help=argparse.SUPPRESS)  # used for automated smoke tests
    args = parser.parse_args(argv)

    if args.list:
        devs = scan_devices()
        if not devs:
            print("No USB serial adapters found.")
            return 0
        entries = read_config().get("devices", [])
        openers = scan_open(devs)
        default_baud = args.baud or DEFAULT_BAUD
        for d in devs:
            e = find_entry(entries, d)
            s = effective_serial(entries, d, default_baud)
            ident = d["byid"] or d.get("port") or "-"
            line = (f"{d['path']}\t{d['driver_label']}\t{s['baud']}\t"
                    f"{ident}\t{(e or {}).get('name') or ''}")
            if any(k == "console" for _, k in openers.get(d["path"], [])):
                line += "\t[open]"
            print(line)
        return 0

    app = SerialPickerApp(default_baud=args.baud, initial_device=args.device,
                          quit_after=args.quit_after)
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())

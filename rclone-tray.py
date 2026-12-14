#!/usr/bin/env python3
"""Top-bar icon that shows whether an rclone stream mount has uploaded everything.

rclone-cloud-storage.sh runs one next to each stream mount. It reads the mount's remote
control socket (rclone mount --rc --rc-addr unix://...): vfs/stats for the counts, vfs/queue
for the files still to upload and core/stats for their progress. The icon is a
StatusNotifierItem, which KDE shows by itself and GNOME with the AppIndicator extension.

Needs only python3 and PyGObject (python3-gobject, python3-gi or python-gobject).

    rclone-tray.py --socket /run/user/1000/rclone-gdrive.sock --name "Google Drive" \\
        --dir ~/GoogleDrive --log ~/.cache/rclone/gdrive-mount.log --unit rclone-gdrive.service
"""

import argparse
import http.client
import json
import os
import socket
import subprocess
from dataclasses import dataclass, field

from gi.repository import Gio, GLib

POLL_SECONDS = 2
MAX_FILES = 10  # files listed in the menu, the rest are counted

# Standard icon names, so every icon theme has them.
ICONS = {
    "done": "weather-overcast-symbolic",  # a cloud: everything is uploaded
    "busy": "view-refresh-symbolic",  # uploading
    "error": "dialog-warning-symbolic",  # uploads failing, or the cache disk is full
    "down": "network-offline-symbolic",  # the mount isn't running
}

ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="XAyatanaLabel" type="s" access="read"/>
    <property name="XAyatanaLabelGuide" type="s" access="read"/>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="XAyatanaNewLabel"><arg type="s"/><arg type="s"/></signal>
  </interface>
</node>
"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/>
      <arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
  </interface>
</node>
"""


@dataclass
class Status:
    state: str  # a key of ICONS
    summary: str
    count: str = ""  # shown next to the icon
    files: list = field(default_factory=list)  # (menu label, path inside the drive)
    more: int = 0  # files to upload that aren't listed


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP over the mount's unix socket."""

    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.socket_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def rc(path, command):
    conn = UnixHTTPConnection(path)
    try:
        conn.request("POST", "/" + command, body=b"{}", headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        body = response.read()
    finally:
        conn.close()
    if response.status != 200:
        raise OSError(f"{command}: HTTP {response.status}")
    return json.loads(body)


def human(size):
    """A size in the decimal units file managers show."""
    for unit in ("B", "kB", "MB", "GB"):
        if size < 1000:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def read_status(path):
    cache = rc(path, "vfs/stats")["diskCache"]
    pending = cache["uploadsQueued"] + cache["uploadsInProgress"]
    errors = cache["erroredFiles"]
    files, more, left = [], 0, 0

    if pending:
        try:
            queue = rc(path, "vfs/queue")["queue"]  # rclone 1.68 and newer
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            queue = []
        progress = {t.get("name"): t for t in rc(path, "core/stats").get("transferring") or []}
        queue.sort(key=lambda item: (not item.get("uploading"), item.get("expiry", 0)))
        for item in queue:
            done = progress.get(item["name"], {}).get("bytes", 0)
            left += max(item.get("size", 0) - done, 0)
        for item in queue[:MAX_FILES]:
            t = progress.get(item["name"])
            if item.get("uploading") and t:
                detail = f"{t.get('percentage', 0)}% · {human(t.get('speed', 0))}/s"
            elif item.get("uploading"):
                detail = "uploading"
            elif item.get("tries"):
                detail = f"failed {item['tries']}×, retrying"
            else:
                detail = "waiting"
            files.append((f"{os.path.basename(item['name'])} — {detail}", item["name"]))
        more = max(len(queue), pending) - len(files)

    if cache.get("outOfSpace"):
        state, summary = "error", "The cache disk is full, uploads wait"
    elif errors:
        state, summary = "error", f"{plural(errors, 'upload')} failed, retrying"
    elif pending:
        state = "busy"
        summary = f"Uploading {plural(pending, 'file')}" + (f", {human(left)} left" if left else "")
    else:
        state, summary = "done", "All files are uploaded"
    return Status(state, summary, str(pending) if pending else "", files, more)


class Tray:
    def __init__(self, args):
        self.args = args
        self.name = args.name
        self.status = Status("down", "Starting")
        self.revision = 1
        self.menu = []  # (id, properties, action)
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)

        item = Gio.DBusNodeInfo.new_for_xml(ITEM_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self.bus.register_object("/StatusNotifierItem", item, self.on_item_call, self.on_item_property, None)
        self.bus.register_object("/MenuBar", menu, self.on_menu_call, self.on_menu_property, None)

        self.bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self.bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
            GLib.Variant("(su)", (self.bus_name, 0)), None, Gio.DBusCallFlags.NONE, -1, None,
        )
        # Register now and again whenever the panel restarts (GNOME Shell, the extension).
        self.watch = Gio.bus_watch_name_on_connection(
            self.bus, "org.kde.StatusNotifierWatcher", Gio.BusNameWatcherFlags.NONE, self.register, None
        )

        self.build_menu()
        self.poll()
        GLib.timeout_add_seconds(POLL_SECONDS, self.poll)

    # ------------------------------------------------------------ status
    def poll(self):
        try:
            status = read_status(self.args.socket)
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            status = Status("down", "Not running")
        if status != self.status:
            changed_icon = status.state != self.status.state
            self.status = status
            self.build_menu()
            if changed_icon:
                self.emit("/StatusNotifierItem", "org.kde.StatusNotifierItem", "NewIcon")
            self.emit("/StatusNotifierItem", "org.kde.StatusNotifierItem", "NewToolTip")
            self.emit("/StatusNotifierItem", "org.kde.StatusNotifierItem", "XAyatanaNewLabel",
                      GLib.Variant("(ss)", (status.count, "")))
        return True

    # ------------------------------------------------------------ menu
    def build_menu(self):
        s, items = self.status, []

        def add(label=None, action=None, separator=False):
            if separator:
                props = {"type": GLib.Variant("s", "separator")}
            else:
                props = {
                    "label": GLib.Variant("s", label.replace("_", "__")),  # _ marks a mnemonic
                    "enabled": GLib.Variant("b", action is not None),
                }
            items.append((len(items) + 1, props, action))

        add(f"{self.name}: {s.summary}")
        for label, path in s.files:
            add(label, (lambda p=path: self.show_file(p)) if self.args.dir else None)
        if s.more:
            add(f"and {s.more} more")
        add(separator=True)
        if self.args.dir:
            add(f"Open {self.name}", lambda: self.open(self.args.dir))
        if self.args.log:
            add("Show log", lambda: self.open(self.args.log))
        if s.state == "down" and self.args.unit:
            add(f"Start {self.name}", self.start)

        self.menu = items
        self.revision += 1
        self.emit("/MenuBar", "com.canonical.dbusmenu", "LayoutUpdated", GLib.Variant("(ui)", (self.revision, 0)))

    def activate(self, item_id):
        for i, _props, action in self.menu:
            if i == item_id and action:
                GLib.idle_add(action)

    # ------------------------------------------------------------ actions
    def open(self, path):
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), None)
        except GLib.Error:
            pass

    def show_file(self, path):
        """Selects the file in the file manager, or opens its folder."""
        full = os.path.join(self.args.dir, path)

        def done(bus, result):
            try:
                bus.call_finish(result)
            except GLib.Error:
                self.open(os.path.dirname(full))

        self.bus.call(
            "org.freedesktop.FileManager1", "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1",
            "ShowItems", GLib.Variant("(ass)", ([Gio.File.new_for_path(full).get_uri()], "")),
            None, Gio.DBusCallFlags.NONE, -1, None, done,
        )

    def start(self):
        subprocess.Popen(["systemctl", "--user", "start", self.args.unit])

    # ------------------------------------------------------------ D-Bus
    def emit(self, path, interface, signal_name, params=None):
        self.bus.emit_signal(None, path, interface, signal_name, params)

    def register(self, bus, _name, _owner):
        bus.call(
            "org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher", "org.kde.StatusNotifierWatcher",
            "RegisterStatusNotifierItem", GLib.Variant("(s)", (self.bus_name,)),
            None, Gio.DBusCallFlags.NONE, -1, None, None,
        )

    def on_item_call(self, _bus, _sender, _path, _interface, _method, _params, invocation):
        invocation.return_value(None)  # the menu does everything

    def on_item_property(self, _bus, _sender, _path, _interface, name):
        icon = ICONS[self.status.state]
        return {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "rclone-" + self.name.lower().replace(" ", "-")),
            "Title": GLib.Variant("s", self.name),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", icon),
            "AttentionIconName": GLib.Variant("s", icon),
            "OverlayIconName": GLib.Variant("s", ""),
            "IconThemePath": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (icon, [], self.name, self.status.summary)),
            "ItemIsMenu": GLib.Variant("b", True),
            "Menu": GLib.Variant("o", "/MenuBar"),
            "XAyatanaLabel": GLib.Variant("s", self.status.count),
            "XAyatanaLabelGuide": GLib.Variant("s", ""),
        }[name]

    def on_menu_property(self, _bus, _sender, _path, _interface, name):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }[name]

    def on_menu_call(self, _bus, _sender, _path, _interface, method, params, invocation):
        if method == "GetLayout":
            children = [GLib.Variant("(ia{sv}av)", (i, props, [])) for i, props, _ in self.menu]
            root = (0, {"children-display": GLib.Variant("s", "submenu")}, children)
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, root)))
        elif method == "GetGroupProperties":
            ids = params.unpack()[0]
            rows = [(i, props) for i, props, _ in self.menu if not ids or i in ids]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (rows,)))
        elif method == "GetProperty":
            item_id, name = params.unpack()
            props = next((p for i, p, _ in self.menu if i == item_id), {})
            if name in props:
                invocation.return_value(GLib.Variant("(v)", (props[name],)))
            else:
                invocation.return_dbus_error("com.canonical.dbusmenu.Error", f"No property {name}")
        elif method in ("Event", "EventGroup"):
            events = params.unpack()[0] if method == "EventGroup" else [params.unpack()]
            for item_id, event, _data, _time in events:
                if event == "clicked":
                    self.activate(item_id)
            invocation.return_value(None if method == "Event" else GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))


def main():
    parser = argparse.ArgumentParser(description="Top-bar icon showing the uploads of an rclone stream mount.")
    parser.add_argument("--socket", required=True, help="the mount's remote control socket (--rc-addr unix://PATH)")
    parser.add_argument("--name", default="Cloud drive", help="name shown in the menu")
    parser.add_argument("--dir", help="the mounted folder, for 'Open'")
    parser.add_argument("--log", help="the mount's log file, for 'Show log'")
    parser.add_argument("--unit", help="the mount's systemd user unit, for 'Start'")
    args = parser.parse_args()

    Tray(args)
    try:
        GLib.MainLoop().run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Goeste – usbshare (siehe LICENSE und NOTICE)
"""Tray icon for Linux desktops (KDE Plasma, GNOME with AppIndicator extension, Xfce, …).

Shows a monochrome symbolic SVG (assets/icons, recoloured by the desktop theme like the
other tray icons); the coloured ARGB pixmaps are the fallback for hosts without theme paths.
Speaks the freedesktop StatusNotifierItem protocol and com.canonical.dbusmenu over the
session D-Bus with jeepney (pure Python). Desktop notifications go through
org.freedesktop.Notifications. Without a session bus or a tray host, `available` stays
False and the caller behaves as if there were no tray."""
from __future__ import annotations

import logging
import os
import socket
import threading
from typing import Callable, List, Optional, Tuple

log = logging.getLogger("usbshare.tray")

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
SNI_IFACE = "org.kde.StatusNotifierItem"
MENU_IFACE = "com.canonical.dbusmenu"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
WATCHER = "org.kde.StatusNotifierWatcher"
ICON_SIZES = (22, 32, 48, 64)

_INTROSPECT = {
    SNI_PATH: f"""<node><interface name="{SNI_IFACE}">
<method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
<signal name="NewIcon"/><signal name="NewToolTip"/><signal name="NewStatus"><arg type="s"/></signal>
<property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
<property name="WindowId" type="i" access="read"/><property name="IconName" type="s" access="read"/>
<property name="IconPixmap" type="a(iiay)" access="read"/>
<property name="IconThemePath" type="s" access="read"/>
<property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
<property name="ItemIsMenu" type="b" access="read"/><property name="Menu" type="o" access="read"/>
</interface></node>""",
    MENU_PATH: f"""<node><interface name="{MENU_IFACE}">
<method name="GetLayout"><arg type="i" direction="in"/><arg type="i" direction="in"/>
<arg type="as" direction="in"/><arg type="u" direction="out"/><arg type="(ia{{sv}}av)" direction="out"/></method>
<method name="GetGroupProperties"><arg type="ai" direction="in"/><arg type="as" direction="in"/>
<arg type="a(ia{{sv}})" direction="out"/></method>
<method name="GetProperty"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
<method name="Event"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/>
<arg type="u" direction="in"/></method>
<method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
<method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
<method name="AboutToShowGroup"><arg type="ai" direction="in"/><arg type="ai" direction="out"/>
<arg type="ai" direction="out"/></method>
<signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
<property name="Version" type="u" access="read"/><property name="TextDirection" type="s" access="read"/>
<property name="Status" type="s" access="read"/><property name="IconThemePath" type="as" access="read"/>
</interface></node>""",
}


def load_pixmaps(asset: Callable[[str], str], kind: str, badge: str) -> list:
    """Pre-rendered ARGB32 images (network byte order) as the SNI a(iiay) list."""
    out = []
    for size in ICON_SIZES:
        try:
            with open(asset(f"{kind}{'-' + badge if badge else ''}-{size}.argb"), "rb") as f:
                data = f.read()
        except OSError:
            continue
        if len(data) == size * size * 4:
            out.append((size, size, data))
    return out


class SniTray:
    """Same interface as the Windows tray: available, update(), notify(), stop()."""

    def __init__(self, kind: str, title: str, ui, items: List[Tuple[str, Optional[Callable[[], None]], bool]],
                 asset: Callable[[str], str]):
        self.kind, self.title, self.ui, self.items, self.asset = kind, title, ui, items, asset
        self._badge, self._tip = "", title
        self._pixmaps: dict = {}
        self._ok = False
        self._conn = None
        self._send_lock = threading.Lock()
        try:
            self._start()
        except Exception as e:
            log.info("tray icon not available: %s", e)
            self._close()

    @property
    def available(self) -> bool:
        return self._ok

    # -- D-Bus plumbing -----------------------------------------------------------------
    def _start(self) -> None:
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and not os.environ.get("XDG_RUNTIME_DIR"):
            raise RuntimeError("no session bus")
        from jeepney import DBusAddress, MatchRule, new_method_call
        from jeepney.bus_messages import message_bus
        from jeepney.io.blocking import open_dbus_connection

        self._conn = conn = open_dbus_connection(bus="SESSION")
        self._name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        conn.send_and_get_reply(message_bus.RequestName(self._name), timeout=5)
        # re-register when the tray host (plasmashell, …) restarts
        rule = MatchRule(type="signal", sender="org.freedesktop.DBus", interface="org.freedesktop.DBus",
                         member="NameOwnerChanged", path="/org/freedesktop/DBus")
        rule.add_arg_condition(0, WATCHER)
        conn.send_and_get_reply(message_bus.AddMatch(rule), timeout=5)
        self._watcher = DBusAddress("/StatusNotifierWatcher", bus_name=WATCHER, interface=WATCHER)
        self._new_call = new_method_call
        reply = conn.send_and_get_reply(new_method_call(self._watcher, "RegisterStatusNotifierItem", "s",
                                                        (self._name,)), timeout=5)
        from jeepney import MessageType
        if reply.header.message_type == MessageType.error:
            raise RuntimeError(f"no tray host: {reply.body}")
        self._ok = True
        threading.Thread(target=self._loop, name="tray", daemon=True).start()

    def _send(self, msg) -> None:
        conn = self._conn
        if conn is None:
            return
        with self._send_lock:
            conn.send(msg)

    def _signal(self, path: str, iface: str, member: str, sig: Optional[str] = None, body=()) -> None:
        from jeepney import DBusAddress, new_signal
        self._send(new_signal(DBusAddress(path, interface=iface), member, sig, body))

    def _loop(self) -> None:
        from jeepney import HeaderFields, MessageType
        while self._ok:
            try:
                msg = self._conn.receive()
            except Exception:
                break
            h = msg.header
            try:
                if h.message_type == MessageType.method_call:
                    self._dispatch(msg)
                elif (h.message_type == MessageType.signal
                      and h.fields.get(HeaderFields.member) == "NameOwnerChanged"
                      and msg.body[0] == WATCHER and msg.body[2]):
                    self._send(self._new_call(self._watcher, "RegisterStatusNotifierItem", "s", (self._name,)))
            except Exception:
                log.exception("tray: handling D-Bus message failed")
        self._ok = False

    def _dispatch(self, msg) -> None:
        from jeepney import HeaderFields, new_error, new_method_return
        f = msg.header.fields
        path, iface, member = f.get(HeaderFields.path), f.get(HeaderFields.interface), f.get(HeaderFields.member)
        body = msg.body

        def ret(sig=None, val=()):
            self._send(new_method_return(msg, sig, val))

        if member == "Introspect" and path in _INTROSPECT:
            return ret("s", (_INTROSPECT[path],))
        if member == "Ping":
            return ret()
        if iface == PROPS_IFACE and path in (SNI_PATH, MENU_PATH):
            props = self._sni_props() if path == SNI_PATH else self._menu_props()
            if member == "GetAll":
                return ret("a{sv}", (props,))
            if member == "Get" and body[1] in props:
                return ret("v", (props[body[1]],))
        elif path == SNI_PATH:
            if member == "Activate":
                self._activate_default()
                return ret()
            if member in ("SecondaryActivate", "ContextMenu", "Scroll"):
                return ret()
        elif path == MENU_PATH:
            if member == "GetLayout":
                return ret("u(ia{sv}av)", (1, self._layout()))
            if member == "GetGroupProperties":
                ids = body[0] or [i for i in range(len(self.items) + 1)]
                return ret("a(ia{sv})", ([(i, self._item_props(i)) for i in ids],))
            if member == "GetProperty":
                p = self._item_props(body[0])
                if body[1] in p:
                    return ret("v", (p[body[1]],))
            if member == "Event":
                if body[1] == "clicked":
                    self._click(body[0])
                return ret()
            if member == "EventGroup":
                for item_id, event, _data, _ts in body[0]:
                    if event == "clicked":
                        self._click(item_id)
                return ret("ai", ([],))
            if member == "AboutToShow":
                return ret("b", (False,))
            if member == "AboutToShowGroup":
                return ret("aiai", ([], []))
        self._send(new_error(msg, "org.freedesktop.DBus.Error.UnknownMethod", "s",
                             (f"{iface}.{member} not supported",)))

    # -- StatusNotifierItem -------------------------------------------------------------
    def _icon(self) -> list:
        if self._badge not in self._pixmaps:
            self._pixmaps[self._badge] = load_pixmaps(self.asset, self.kind, self._badge)
        return self._pixmaps[self._badge]

    def _symbolic(self) -> str:
        """Monochrome icon name (recoloured by the desktop like its own tray icons), or ''."""
        name = f"usbshare-{self.kind}{'-' + self._badge if self._badge else ''}-symbolic"
        theme = self.asset("icons")
        return name if os.path.exists(os.path.join(theme, "hicolor", "scalable", "apps", name + ".svg")) else ""

    def _sni_props(self) -> dict:
        pix = self._icon()
        name = self._symbolic()
        return {
            "Category": ("s", "ApplicationStatus"),
            "Id": ("s", f"usbshare-{self.kind}"),
            "Title": ("s", self.title),
            "Status": ("s", "Active"),
            "WindowId": ("i", 0),
            "IconName": ("s", name or ("" if pix else "drive-removable-media")),
            "IconThemePath": ("s", self.asset("icons") if name else ""),
            "IconPixmap": ("a(iiay)", pix),
            "OverlayIconName": ("s", ""),
            "OverlayIconPixmap": ("a(iiay)", []),
            "AttentionIconName": ("s", ""),
            "AttentionIconPixmap": ("a(iiay)", []),
            "AttentionMovieName": ("s", ""),
            "ToolTip": ("(sa(iiay)ss)", ("", pix[:1], self.title, self._tip if self._tip != self.title else "")),
            "ItemIsMenu": ("b", False),
            "Menu": ("o", MENU_PATH),
        }

    def _activate_default(self) -> None:
        for _label, cb, default in self.items:
            if cb is not None and default:
                self.ui.call(cb)
                return

    # -- dbusmenu (ids: 0 = root, 1.. = items) --------------------------------------------
    def _menu_props(self) -> dict:
        return {"Version": ("u", 3), "TextDirection": ("s", "ltr"), "Status": ("s", "normal"),
                "IconThemePath": ("as", [])}

    def _item_props(self, item_id: int) -> dict:
        if item_id == 0:
            return {"children-display": ("s", "submenu")}
        if not 1 <= item_id <= len(self.items):
            return {}
        label, cb, _default = self.items[item_id - 1]
        if cb is None:
            return {"type": ("s", "separator"), "visible": ("b", True)}
        return {"label": ("s", label), "enabled": ("b", True), "visible": ("b", True)}

    def _layout(self):
        children = [("(ia{sv}av)", (i, self._item_props(i), [])) for i in range(1, len(self.items) + 1)]
        return (0, self._item_props(0), children)

    def _click(self, item_id: int) -> None:
        if 1 <= item_id <= len(self.items):
            cb = self.items[item_id - 1][1]
            if cb is not None:
                self.ui.call(cb)

    # -- public -------------------------------------------------------------------------
    def update(self, badge: str, tooltip: str) -> None:
        if not self._ok:
            return
        tooltip = tooltip[:120]
        changed_icon, changed_tip = badge != self._badge, tooltip != self._tip
        self._badge, self._tip = badge, tooltip
        try:
            if changed_icon:
                self._signal(SNI_PATH, SNI_IFACE, "NewIcon")
            if changed_icon or changed_tip:
                self._signal(SNI_PATH, SNI_IFACE, "NewToolTip")
        except Exception:
            pass

    def notify(self, title: str, text: str) -> None:
        if not self._ok:
            return
        from jeepney import DBusAddress
        addr = DBusAddress("/org/freedesktop/Notifications", bus_name="org.freedesktop.Notifications",
                           interface="org.freedesktop.Notifications")
        icon = self.asset(f"{self.kind}-48.png")
        try:
            self._send(self._new_call(addr, "Notify", "susssasa{sv}i",
                                      (self.title, 0, icon if os.path.exists(icon) else "", title, text, [],
                                       {"desktop-entry": ("s", f"usbshare-{self.kind}")}, -1)))
        except Exception:
            pass

    def stop(self) -> None:
        self._ok = False
        self._close()

    def _close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            conn.close()
        except Exception:
            pass

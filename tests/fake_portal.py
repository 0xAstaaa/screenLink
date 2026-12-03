"""A tiny stand-in for xdg-desktop-portal's ScreenCast interface, for tests.

Run on a private D-Bus session bus:  python tests/fake_portal.py
It answers like the real portal (Request objects + Response signals) and
hands out a pipe's read end as the "PipeWire remote".
"""

import os
import sys

from jeepney import DBusAddress, HeaderFields, MessageType, new_error, new_method_return, new_signal
from jeepney.bus_messages import message_bus
from jeepney.io.blocking import open_dbus_connection

PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"


def main():
    conn = open_dbus_connection(bus="SESSION", enable_fds=True)
    conn.send_and_get_reply(message_bus.RequestName("org.freedesktop.portal.Desktop"))
    print("ready", flush=True)
    read_end, _write_end = os.pipe()
    while True:
        msg = conn.receive()
        h = msg.header
        if h.message_type != MessageType.method_call:
            continue
        member = h.fields.get(HeaderFields.member)
        iface = h.fields.get(HeaderFields.interface)
        sender = h.fields.get(HeaderFields.sender).lstrip(":").replace(".", "_")

        def respond(token, results, msg=msg, sender=sender):
            conn.send(new_method_return(msg, "o", (f"{PATH}/request/{sender}/{token}",)))
            sig = new_signal(DBusAddress(f"{PATH}/request/{sender}/{token}",
                                         interface="org.freedesktop.portal.Request"),
                             "Response", "ua{sv}", (0, results))
            conn.send(sig)

        if iface == "org.freedesktop.DBus.Properties" and member == "Get":
            name = msg.body[1]
            value = {"AvailableCursorModes": ("u", 3), "version": ("u", 4)}.get(name)
            if value is None:
                conn.send(new_error(msg, "org.freedesktop.DBus.Error.UnknownProperty"))
            else:
                conn.send(new_method_return(msg, "v", (value,)))
        elif member == "CreateSession":
            opts = msg.body[0]
            respond(opts["handle_token"][1], {"session_handle": ("o", f"{PATH}/session/x/s1")})
        elif member == "SelectSources":
            opts = msg.body[1]
            assert opts["types"][1] == 1 and opts["cursor_mode"][1] == 2 and opts["persist_mode"][1] == 2
            assert opts["restore_token"][1] == "saved-token"
            respond(opts["handle_token"][1], {})
        elif member == "Start":
            opts = msg.body[2]
            respond(opts["handle_token"][1], {
                "restore_token": ("s", "new-token"),
                "streams": ("a(ua{sv})", [
                    (57, {"position": ("(ii)", (1920, 0)), "size": ("(ii)", (1280, 720))}),
                    (42, {"position": ("(ii)", (0, 0)), "size": ("(ii)", (1920, 1080))}),
                ]),
            })
        elif member == "OpenPipeWireRemote":
            conn.send(new_method_return(msg, "h", (read_end,)))
        else:
            conn.send(new_error(msg, "org.freedesktop.DBus.Error.UnknownMethod"))


if __name__ == "__main__":
    sys.exit(main())

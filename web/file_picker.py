"""Private desktop file portal. Only an attached viewer can approve local files."""

import asyncio
import re
import secrets
from dataclasses import dataclass

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus
from dbus_next.constants import NameFlag, RequestNameReply


PORTAL = "org.freedesktop.portal.Desktop"
ROOT = "/org/freedesktop/portal/desktop"
CHOOSER = "org.freedesktop.portal.FileChooser"
REQUEST = "org.freedesktop.portal.Request"


@dataclass
class Choice:
    id: str
    viewer: object
    multiple: bool
    sender: str
    path: str
    timeout: asyncio.TimerHandle


class FilePicker:
    """Serve Chrome's XDG FileChooser on one workspace's own D-Bus session."""

    def __init__(self, viewer, notify):
        self.viewer = viewer
        self.notify = notify
        self.bus = self.pending = None

    async def start(self, address):
        self.bus = await MessageBus(bus_address=address).connect()
        self.bus.add_message_handler(self.handle)
        result = await self.bus.request_name(PORTAL, NameFlag.DO_NOT_QUEUE)
        if result != RequestNameReply.PRIMARY_OWNER:
            raise RuntimeError("Workspace file portal unavailable")

    def stop(self):
        self.cancel()
        if self.bus:
            self.bus.disconnect()

    def handle(self, message):
        if message.message_type != MessageType.METHOD_CALL:
            return
        pending = self.pending
        if (
            pending
            and message.interface == REQUEST
            and message.member == "Close"
            and message.sender == pending.sender
            and message.path == pending.path
        ):
            self.cancel()
            return Message.new_method_return(message)
        if message.path != ROOT:
            return
        if (
            message.interface == "org.freedesktop.DBus.Properties"
            and message.member == "Get"
            and message.body == [CHOOSER, "version"]
        ):
            return Message.new_method_return(message, "v", [Variant("u", 3)])
        if message.interface == "org.freedesktop.DBus.Properties":
            return Message.new_error(
                message, "org.freedesktop.DBus.Error.UnknownProperty", "Unsupported"
            )
        if message.interface != CHOOSER or message.signature != "ssa{sv}":
            return
        options = message.body[2]
        token = options.get("handle_token")
        if (
            not token
            or token.signature != "s"
            or not re.fullmatch(r"\w{1,128}", token.value, re.ASCII)
        ):
            return Message.new_error(
                message, "org.freedesktop.DBus.Error.InvalidArgs", "Invalid token"
            )
        sender = message.sender
        path = f"{ROOT}/request/{sender[1:].replace('.', '_')}/{token.value}"
        loop = asyncio.get_running_loop()
        viewer = self.viewer()
        # Never honor a caller-supplied path, directory or save destination.
        if (
            message.member != "OpenFile"
            or pending
            or not viewer
            or not viewer.uploads
            or options.get("directory", Variant("b", False)).value
        ):
            loop.call_soon(self.respond, sender, path, [])
        else:
            multiple = options.get("multiple", Variant("b", False)).value is True
            key = secrets.token_hex(16)
            self.pending = Choice(
                key, viewer, multiple, sender, path, loop.call_later(300, self.expire)
            )
            self.notify()
        return Message.new_method_return(message, "o", [path])

    def prompt(self, viewer):
        choice = self.pending
        if choice and viewer is choice.viewer and viewer is self.viewer():
            return {"id": choice.id, "multiple": choice.multiple}

    def select(self, viewer, key, ids):
        choice = self.pending
        if (
            not choice
            or viewer is not choice.viewer
            or viewer is not self.viewer()
            or key != choice.id
        ):
            return False
        uris = viewer.uploads.selection(ids, choice.multiple)
        if uris is None:
            return False
        self.finish(uris)
        return True

    def renew(self, viewer):
        if self.pending and self.pending.viewer is viewer:
            self.pending.timeout.cancel()
            self.pending.timeout = asyncio.get_running_loop().call_later(300, self.expire)

    def expire(self):
        if self.pending and self.pending.viewer.uploads.task:
            self.renew(self.pending.viewer)
        else:
            self.cancel()

    def cancel(self):
        if self.pending:
            self.finish([])

    def finish(self, uris):
        choice, self.pending = self.pending, None
        choice.timeout.cancel()
        self.notify()
        self.respond(choice.sender, choice.path, uris)

    def respond(self, sender, path, uris):
        if self.bus.connected:
            # Deliver names only to the requesting Chrome connection.
            self.bus.send(
                Message(
                    message_type=MessageType.SIGNAL,
                    destination=sender,
                    path=path,
                    interface=REQUEST,
                    member="Response",
                    signature="ua{sv}",
                    body=[0, {"uris": Variant("as", uris)}] if uris else [1, {}],
                )
            )

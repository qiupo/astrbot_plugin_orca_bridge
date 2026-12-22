"""Shared test fakes for AstrBot events, components, and context."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakePlain:
    text: str
    type: str = "Plain"


@dataclass
class FakeAt:
    qq: str
    name: str = ""
    type: str = "At"


@dataclass
class FakeReply:
    id: str = "r1"
    message_str: str = ""
    chain: list[Any] = field(default_factory=list)
    text: str = ""
    type: str = "Reply"


@dataclass
class FakeImage:
    file: str = ""
    url: str = ""
    path: str = ""
    type: str = "Image"

    @staticmethod
    def fromURL(url: str) -> FakeImage:
        if not url.startswith(("http://", "https://")):
            raise ValueError("not a valid url")
        return FakeImage(file=url, url=url)


class FakeFile:
    """Fake File component whose .file property raises if accessed."""

    type: str = "File"

    def __init__(self, name: str = "", file_: str = "", url: str = "") -> None:
        self.name = name
        self.file_ = file_
        self.url = url

    @property
    def file(self) -> str:
        raise AssertionError("File.file must never be accessed (triggers sync download)")


@dataclass
class FakeVideo:
    file: str = ""
    url: str = ""
    path: str = ""
    type: str = "Video"


@dataclass
class FakeRecord:
    file: str = ""
    url: str = ""
    path: str = ""
    type: str = "Record"


@dataclass
class FakeMessageChain:
    chain: list[Any] = field(default_factory=list)

    def get_plain_text(self) -> str:
        return " ".join(c.text for c in self.chain if isinstance(c, FakePlain))


@dataclass
class FakePlatformMeta:
    name: str
    id: str


class FakePlatform:
    def __init__(self, name: str, platform_id: str) -> None:
        self._meta = FakePlatformMeta(name=name, id=platform_id)

    def meta(self) -> FakePlatformMeta:
        return self._meta


class FakePlatformManager:
    def __init__(self, platforms: list[FakePlatform]) -> None:
        self.platform_insts = platforms


class FakeContext:
    def __init__(
        self,
        platforms: list[FakePlatform] | None = None,
        *,
        send_result: bool = True,
        send_exc: Exception | None = None,
    ) -> None:
        self.platform_manager = FakePlatformManager(
            platforms
            if platforms is not None
            else [
                FakePlatform("wechat_native", "wechat_native"),
                FakePlatform("qq_official", "qq_official_example"),
            ]
        )
        self.sent_messages: list[tuple[str, Any]] = []
        self._send_result = send_result
        self._send_exc = send_exc

    async def send_message(self, umo: str, chain: Any) -> bool:
        if self._send_exc is not None:
            raise self._send_exc
        self.sent_messages.append((umo, chain))
        return self._send_result


class FakeEvent:
    def __init__(
        self,
        message_str: str,
        *,
        sender_id: str = "user_1",
        sender_name: str = "Alice",
        platform_name: str = "wechat_native",
        platform_id: str = "wechat_native",
        is_admin: bool = False,
        is_private: bool = True,
        group_id: str = "",
        session_id: str = "sess_1",
        umo: str | None = None,
        messages: list[Any] | None = None,
        extras: dict[str, Any] | None = None,
        message_id: str = "",
        is_at_or_wake_command: bool = False,
    ) -> None:
        self.message_str = message_str
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._platform_name = platform_name
        self._platform_id = platform_id
        self._is_admin = is_admin
        self._is_private = is_private
        self._group_id = group_id
        self._session_id = session_id
        msg_type = "FriendMessage" if is_private else "GroupMessage"
        self.unified_msg_origin = umo or f"{platform_id}:{msg_type}:{session_id}"
        self._messages = list(messages or [])
        self._extras: dict[str, Any] = dict(extras or {})
        self._message_id = message_id
        self.is_at_or_wake_command = is_at_or_wake_command
        self.stopped = False
        self.sent: list[Any] = []

    def get_message_id(self) -> str:
        return self._message_id

    def get_message_str(self) -> str:
        return self.message_str

    def get_messages(self) -> list[Any]:
        return self._messages

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_platform_name(self) -> str:
        return self._platform_name

    def get_platform_id(self) -> str:
        return self._platform_id

    def is_admin(self) -> bool:
        return self._is_admin

    def is_private_chat(self) -> bool:
        return self._is_private

    def get_group_id(self) -> str:
        return self._group_id

    def get_session_id(self) -> str:
        return self._session_id

    def get_extra(self, key: str | None = None, default: Any = None) -> Any:
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def set_extra(self, key: str, value: Any) -> None:
        self._extras[key] = value

    def stop_event(self) -> None:
        self.stopped = True

    def is_stopped(self) -> bool:
        return self.stopped

    def plain_result(self, text: str) -> FakeMessageChain:
        return FakeMessageChain([FakePlain(text)])

    async def send(self, message: Any) -> None:
        self.sent.append(message)

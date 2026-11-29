"""The link to the editor: sign-in, the KNX integration's state, the editor's project."""

import asyncio
import base64
import contextlib
import logging
from collections.abc import AsyncGenerator, Callable
from importlib import metadata
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.xknx_editor import link as link_module
from custom_components.xknx_editor.const import DOMAIN, EDITOR_COOKIE
from custom_components.xknx_editor.knx_bridge import KnxError
from custom_components.xknx_editor.link import (
    ISSUE_XKNXPROJECT_UNSUPPORTED,
    PROTOCOL,
    EditorLink,
    xknxproject_version,
)

PASSWORD = "editor-password"
# What the state of the KNX integration says while there is none.
_WITHOUT_KNX = {
    "connection": None,
    "time_server": None,
    "keyring_refused": "the KNX integration is not set up",
    "function_suggestions": False,
}

pytestmark = pytest.mark.usefixtures("socket_enabled")


class _Editor:
    """The editor's sign-in and its ``/host`` websocket, driven by the test."""

    def __init__(self, versions: Any = None) -> None:
        # The xknxproject versions its hello names (None: an older editor, which names none).
        self.versions = versions
        self.server: TestServer | None = None
        self.running = True
        self.received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.socket: web.WebSocketResponse | None = None
        self.connections = 0
        self.refuse = False

    @property
    def url(self) -> str:
        assert self.server is not None
        return str(self.server.make_url("/"))

    async def login(self, request: web.Request) -> web.Response:
        form = await request.post()
        if form.get("password") != PASSWORD:
            return web.Response(text="login page")
        response = web.Response(status=303, headers={"Location": "./"})
        response.set_cookie(EDITOR_COOKIE, "session-1")
        return response

    async def host(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        if self.refuse or request.cookies.get(EDITOR_COOKIE) != "session-1":
            await socket.close(code=4403)
            return socket
        self.connections += 1
        self.socket = socket
        await socket.send_json(self.hello(self.versions))
        async for message in socket:
            if message.type is WSMsgType.TEXT:
                await self.received.put(message.json())
        return socket

    @staticmethod
    def hello(versions: Any) -> dict[str, Any]:
        hello = {"type": "hello", "protocol": PROTOCOL, "editor": "0.9.12"}
        return hello if versions is None else {**hello, "xknxproject_versions": versions}

    async def handled(self) -> None:
        """Until the link has handled everything sent before (it answers in order)."""
        assert self.socket is not None
        await self.socket.send_json({"type": "function_suggestions", "id": "sync"})
        while (await self.next("result"))["id"] != "sync":
            pass

    async def next(self, kind: str) -> dict[str, Any]:
        while True:
            message = await asyncio.wait_for(self.received.get(), 10)
            if message["type"] == kind:
                return message


class _Manager:
    def __init__(self, editor: _Editor, client: aiohttp.ClientSession) -> None:
        self.status = "Running"
        self.process = editor
        self.run = 1
        self.password = PASSWORD
        self.client = client


@pytest.fixture
def editor_versions() -> Any:
    """The xknxproject versions the editor's hello names (parametrized by tests)."""
    return None


@pytest.fixture
def installed() -> str | None:
    """Home Assistant's xknxproject (parametrized by tests)."""
    return "3.12.0"


@pytest.fixture
async def editor(editor_versions: Any) -> AsyncGenerator[_Editor]:
    fake = _Editor(editor_versions)
    app = web.Application()
    app.router.add_post("/login", fake.login)
    app.router.add_get("/host", fake.host)
    fake.server = TestServer(app, host="127.0.0.1")
    await fake.server.start_server()
    yield fake
    await fake.server.close()


@pytest.fixture
async def linked(
    hass: HomeAssistant, editor: _Editor, installed: str | None
) -> AsyncGenerator[tuple[EditorLink, _Manager]]:
    client = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    manager = _Manager(editor, client)
    link = EditorLink(hass, manager, "0.9.12")  # type: ignore[arg-type]
    with (
        patch.object(link_module, "_POLL_SECONDS", 0.05),
        patch.object(link_module, "xknxproject_version", return_value=installed),
    ):
        task = asyncio.create_task(link.async_run())
        yield link, manager
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await client.close()


async def test_the_link_reports_the_knx_integration(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    link, _manager = linked
    hello = await editor.next("hello")
    assert hello["protocol"] == PROTOCOL
    assert hello["integration"] == "0.9.12"
    assert hello["home_assistant"]
    assert hello["xknxproject"] == "3.12.0"
    assert await editor.next("knx") == {
        "type": "knx",
        "loaded": False,
        "project": None,
        **_WITHOUT_KNX,
    }
    assert link.connected

    # The KNX integration is set up and gets a project in its panel: reported on its own.
    held = {"name": "House", "guid": "g", "tool_version": "t", "created_by": "c"}
    with (
        patch.object(link_module, "knx_loaded", return_value=True),
        patch.object(link_module, "project_info", return_value=held),
    ):
        assert await editor.next("knx") == {
            "type": "knx",
            "loaded": True,
            "project": held,
            **_WITHOUT_KNX,
        }


async def test_the_editors_project_goes_to_the_knx_integration(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    await editor.next("knx")
    stored: list[Any] = []
    held = {"name": "House", "guid": "guid-1", "created_by": "XKNX Editor"}

    async def store(_hass: HomeAssistant, project: Any) -> None:
        stored.append(project)

    with (
        patch.object(link_module, "async_set_project", store),
        patch.object(link_module, "knx_loaded", return_value=True),
        patch.object(link_module, "project_info", side_effect=lambda _h: held if stored else None),
    ):
        assert editor.socket is not None
        await editor.socket.send_json({"type": "set_project", "id": 7, "project": {"info": {}}})
        # The new project first, then the answer (a poll may report the KNX integration as
        # loaded before).
        while (state := await editor.next("knx"))["project"] is None:
            assert state["loaded"] is True
        assert state == {"type": "knx", "loaded": True, "project": held, **_WITHOUT_KNX}
        assert await editor.next("result") == {"type": "result", "id": 7, "error": None}
    assert stored == [{"info": {}}]


async def test_a_refused_project_is_answered_with_the_reason(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    await editor.next("knx")

    async def refuse(_hass: HomeAssistant, _project: Any) -> None:
        raise KnxError("the KNX integration is not set up")

    async def crash(_hass: HomeAssistant, _project: Any) -> None:
        raise RuntimeError("boom")

    assert editor.socket is not None
    with patch.object(link_module, "async_set_project", refuse):
        await editor.socket.send_json({"type": "set_project", "id": 1, "project": {}})
        result = await editor.next("result")
    assert result == {"type": "result", "id": 1, "error": "the KNX integration is not set up"}
    with patch.object(link_module, "async_set_project", crash):
        await editor.socket.send_json({"type": "set_project", "id": 2, "project": {}})
        result = await editor.next("result")
    assert result == {"type": "result", "id": 2, "error": "boom"}
    # Neither ends the link.
    await editor.socket.send_json({"type": "hello", "protocol": PROTOCOL + 1})
    await editor.socket.send_str("[]")
    await editor.socket.send_bytes(b"x")
    await asyncio.sleep(0.2)
    assert editor.connections == 1


async def test_a_new_editor_run_links_again(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    _link, manager = linked
    await editor.next("knx")
    with patch.object(link_module, "_WAIT_SECONDS", 0.05):
        manager.run += 1
        await editor.next("hello")
    assert editor.connections == 2


async def test_no_link_while_the_editor_does_not_run(hass: HomeAssistant, editor: _Editor) -> None:
    client = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    manager = _Manager(editor, client)
    manager.status = "Starting"
    link = EditorLink(hass, manager, "0.9.12")  # type: ignore[arg-type]
    with patch.object(link_module, "_WAIT_SECONDS", 0.05):
        task = asyncio.create_task(link.async_run())
        await asyncio.sleep(0.2)
        assert editor.connections == 0
        manager.status = "Running"
        await editor.next("hello")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await client.close()


async def test_an_editor_without_the_link_is_asked_again_later(
    hass: HomeAssistant, editor: _Editor
) -> None:
    editor.refuse = True
    client = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    manager = _Manager(editor, client)
    manager.password = "wrong"
    link = EditorLink(hass, manager, "0.9.12")  # type: ignore[arg-type]
    with patch.object(link_module, "_RETRY_SECONDS", 0.05):
        task = asyncio.create_task(link.async_run())
        await asyncio.sleep(0.3)
        assert not link.connected
        # Signed in now, and the editor has the link.
        manager.password = PASSWORD
        editor.refuse = False
        await editor.next("hello")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await client.close()


async def test_an_editor_that_does_not_let_the_link_in_is_asked_again_later(
    hass: HomeAssistant, editor: _Editor, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=link_module.__name__)
    # Signed in, but the editor closes its /host websocket at once.
    editor.refuse = True
    client = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    link = EditorLink(hass, _Manager(editor, client), "0.9.12")  # type: ignore[arg-type]
    with patch.object(link_module, "_RETRY_SECONDS", 0.05):
        task = asyncio.create_task(link.async_run())
        await _until(lambda: "the editor closed the link (4403)" in caplog.text)
        assert editor.connections == 0
        editor.refuse = False
        await editor.next("hello")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await client.close()


async def test_what_the_knx_integration_knows_reaches_the_editor(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    # Before the KNX integration is set up: nothing used, no values.
    assert await editor.next("usage") == {"type": "usage", "group_addresses": {}}
    assert await editor.next("values") == {"type": "values", "telegrams": []}
    used = {"2563": {"users": [{"kind": "expose", "name": "sun"}], "sends": True}}
    with patch.object(link_module, "group_address_usage", return_value=used):
        assert await editor.next("usage") == {"type": "usage", "group_addresses": used}
    # Every telegram of the KNX integration, as it has it.
    telegram = {"destination": "1/2/3", "payload": 1, "telegramtype": "GroupValueWrite"}
    async_dispatcher_send(hass, "knx_telegram", object(), telegram)
    assert await editor.next("telegram") == {"type": "telegram", "telegram": telegram}


async def test_the_recorded_telegrams_are_given(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    await editor.next("knx")
    asked: list[int] = []

    async def history(_hass: HomeAssistant, hours: int) -> list[dict[str, Any]]:
        asked.append(hours)
        return [{"destination": "1/2/3"}]

    async def not_ready(_hass: HomeAssistant, _hours: int) -> list[dict[str, Any]]:
        raise KnxError("the KNX integration's telegram history is not ready")

    assert editor.socket is not None
    with patch.object(link_module, "async_telegram_history", history):
        await editor.socket.send_json({"type": "telegram_history", "id": 3, "hours": 6})
        assert await editor.next("result") == {
            "type": "result",
            "id": 3,
            "error": None,
            "telegrams": [{"destination": "1/2/3"}],
        }
        # Kept within a month.
        await editor.socket.send_json({"type": "telegram_history", "id": 4, "hours": 99999})
        await editor.next("result")
    assert asked == [6, 24 * 31]
    with patch.object(link_module, "async_telegram_history", not_ready):
        await editor.socket.send_json({"type": "telegram_history", "id": 5})
        result = await editor.next("result")
    assert result["error"] == "the KNX integration's telegram history is not ready"
    await editor.socket.send_json({"type": "telegram_history", "id": 6, "hours": "x"})
    assert (await editor.next("result"))["error"]

    async def broken(_hass: HomeAssistant, _hours: int) -> list[dict[str, Any]]:
        raise RuntimeError("store closed")

    with patch.object(link_module, "async_telegram_history", broken):
        await editor.socket.send_json({"type": "telegram_history", "id": 7})
        assert (await editor.next("result"))["error"] == "store closed"


async def test_the_function_suggestions_are_given(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    await editor.next("knx")
    found = {
        "suggestions": [{"id": "fn_F-1", "source": "fn", "suggested_name": "Light"}],
        "hints": {"state": "ok"},
    }

    async def suggestions(_hass: HomeAssistant) -> dict[str, Any]:
        return found

    async def unsupported(_hass: HomeAssistant) -> dict[str, Any]:
        raise KnxError("this version of the KNX integration is not supported: no functions")

    async def broken(_hass: HomeAssistant) -> dict[str, Any]:
        raise RuntimeError

    # Whether the KNX integration has them is part of its state.
    with patch.object(link_module, "function_suggestions_available", return_value=True):
        assert (await editor.next("knx"))["function_suggestions"] is True
    assert editor.socket is not None
    with patch.object(link_module, "async_function_suggestions", suggestions):
        await editor.socket.send_json({"type": "function_suggestions", "id": 8})
        assert await editor.next("result") == {
            "type": "result",
            "id": 8,
            "error": None,
            **found,
        }
    with patch.object(link_module, "async_function_suggestions", unsupported):
        await editor.socket.send_json({"type": "function_suggestions", "id": 9})
        result = await editor.next("result")
    assert result == {
        "type": "result",
        "id": 9,
        "error": "this version of the KNX integration is not supported: no functions",
    }
    with patch.object(link_module, "async_function_suggestions", broken):
        await editor.socket.send_json({"type": "function_suggestions", "id": 10})
        assert (await editor.next("result"))["error"] == "RuntimeError"


async def test_floors_and_areas_for_the_editor(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    first = await editor.next("areas")
    assert first == {
        "type": "areas",
        "location_name": hass.config.location_name,
        "floors": [],
        "areas": [],
        "links": {},
    }
    assert editor.socket is not None
    await editor.socket.send_json(
        {
            "type": "apply_areas",
            "id": 9,
            "floors": [{"key": "g:2", "name": "Ground Floor", "level": 0}],
            "areas": [{"key": "g:3", "name": "Kitchen", "floor_key": "g:2"}],
        }
    )
    # The new floors and areas first, then the answer.
    snapshot = await editor.next("areas")
    assert [f["name"] for f in snapshot["floors"]] == ["Ground Floor"]
    assert [a["name"] for a in snapshot["areas"]] == ["Kitchen"]
    assert set(snapshot["links"]) == {"g:2", "g:3"}
    assert await editor.next("result") == {"type": "result", "id": 9, "error": None, "changed": 2}

    await editor.socket.send_json({"type": "apply_areas", "id": 10, "floors": "x", "areas": []})
    result = await editor.next("result")
    assert result["id"] == 10 and result["error"]

    async def broken(_floors: Any, _areas: Any) -> int:
        raise RuntimeError("database locked")

    link, _manager = linked
    with patch.object(link.areas, "async_apply", broken):
        await editor.socket.send_json({"type": "apply_areas", "id": 11, "floors": [], "areas": []})
        assert await editor.next("result") == {
            "type": "result",
            "id": 11,
            "error": "database locked",
        }


async def test_entities_are_checked_and_created_for_the_editor(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    link, _manager = linked
    assert await editor.next("entity_links") == {
        "type": "entity_links",
        "links": {},
        "configs": {},
    }
    candidate = {"key": "g:function:1", "platform": "light", "name": "Ceiling", "knx": {}}

    async def create(_entities: Any) -> tuple[dict[str, str], dict[str, str]]:
        return {"g:function:1": "light.ceiling"}, {}

    assert editor.socket is not None
    with (
        patch.object(link.entities, "check", return_value={"g:function:1": None}),
        patch.object(link.entities, "async_create", create),
    ):
        await editor.socket.send_json({"type": "check_entities", "id": 4, "entities": [candidate]})
        assert await editor.next("result") == {
            "type": "result",
            "id": 4,
            "error": None,
            "checks": {"g:function:1": None},
        }
        await editor.socket.send_json({"type": "create_entities", "id": 5, "entities": [candidate]})
        assert await editor.next("result") == {
            "type": "result",
            "id": 5,
            "error": None,
            "created": {"g:function:1": "light.ceiling"},
            "errors": {},
        }
    await editor.socket.send_json({"type": "check_entities", "id": 6, "entities": "x"})
    result = await editor.next("result")
    assert result["id"] == 6 and result["error"]


async def test_entities_follow_the_editors_functions(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    link, _manager = linked
    await editor.next("entity_links")
    asked: list[tuple[str, Any]] = []

    async def update(entities: Any) -> tuple[list[str], dict[str, str]]:
        asked.append(("update", entities))
        return ["g:function:1"], {"g:function:2": "not created by the editor"}

    async def delete(keys: Any) -> tuple[list[str], dict[str, str]]:
        asked.append(("delete", keys))
        return ["g:function:1"], {}

    entities = [{"key": "g:function:1", "knx": {}}, {"key": "g:function:2", "knx": {}}]
    assert editor.socket is not None
    with (
        patch.object(link.entities, "async_update", update),
        patch.object(link.entities, "async_delete", delete),
    ):
        await editor.socket.send_json({"type": "update_entities", "id": 1, "entities": entities})
        assert await editor.next("result") == {
            "type": "result",
            "id": 1,
            "error": None,
            "updated": ["g:function:1"],
            "errors": {"g:function:2": "not created by the editor"},
        }
        await editor.socket.send_json(
            {"type": "delete_entities", "id": 2, "keys": ["g:function:1"]}
        )
        assert await editor.next("result") == {
            "type": "result",
            "id": 2,
            "error": None,
            "removed": ["g:function:1"],
            "errors": {},
        }
    assert asked == [("update", entities), ("delete", ["g:function:1"])]


async def test_the_time_server_and_the_keys_of_the_editor(
    hass: HomeAssistant,
    editor: _Editor,
    linked: tuple[EditorLink, _Manager],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await editor.next("knx")
    taken: list[Any] = []

    async def set_time_server(_hass: HomeAssistant, addresses: Any) -> None:
        if addresses == "x":
            raise KnxError("not a time server configuration")
        taken.append(addresses)

    async def set_keyring(_hass: HomeAssistant, keyring: bytes, password: str) -> None:
        if password == "crash":
            raise RuntimeError("disk full")
        taken.append((keyring, password))

    assert editor.socket is not None
    with (
        patch.object(link_module, "async_set_time_server", set_time_server),
        patch.object(link_module, "async_set_keyring", set_keyring),
    ):
        addresses = {"time": "0/0/1", "date": None, "datetime": None}
        await editor.socket.send_json({"type": "set_time_server", "id": 1, "addresses": addresses})
        assert await editor.next("result") == {"type": "result", "id": 1, "error": None}
        await editor.socket.send_json({"type": "set_time_server", "id": 2, "addresses": "x"})
        assert (await editor.next("result"))["error"] == "not a time server configuration"

        keyring = base64.b64encode(b"<Keyring/>").decode()
        await editor.socket.send_json(
            {"type": "set_keyring", "id": 3, "keyring": keyring, "password": "secret"}
        )
        assert await editor.next("result") == {"type": "result", "id": 3, "error": None}
        # Not base64: refused before the KNX integration sees it.
        await editor.socket.send_json(
            {"type": "set_keyring", "id": 4, "keyring": "not base64!", "password": "secret"}
        )
        assert (await editor.next("result"))["error"]
        await editor.socket.send_json(
            {"type": "set_keyring", "id": 5, "keyring": keyring, "password": "crash"}
        )
        assert (await editor.next("result"))["error"] == "disk full"
    assert taken == [addresses, (b"<Keyring/>", "secret")]
    assert "The entities could not be checked or created" in caplog.text


async def test_group_telegrams_of_the_editor(
    hass: HomeAssistant,
    editor: _Editor,
    linked: tuple[EditorLink, _Manager],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await editor.next("knx")
    sent: list[Any] = []

    async def send(_hass: HomeAssistant, message: Any) -> None:
        if message.get("address") == "x":
            raise KnxError("not a group address")
        sent.append(message)

    assert editor.socket is not None
    with patch.object(link_module, "async_send_group", send):
        telegram = {"type": "group_send", "address": "1/2/3", "payload": 1}
        await editor.socket.send_json(telegram)
        # A wrong one does not end the link; neither is answered.
        await editor.socket.send_json({"type": "group_send", "address": "x", "payload": 1})
        await editor.handled()
    assert sent == [telegram]
    assert "The editor's group telegram was not sent" in caplog.text
    assert editor.connections == 1


def _issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_XKNXPROJECT_UNSUPPORTED)


async def _until(check: Callable[[], bool]) -> None:
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("never")


def test_home_assistants_xknxproject_version() -> None:
    # The installed package's, which the KNX integration parses and checks project data with.
    assert xknxproject_version() == metadata.version("xknxproject")
    with patch.object(metadata, "version", side_effect=metadata.PackageNotFoundError):
        assert xknxproject_version() is None


@pytest.mark.parametrize("installed", [None])
async def test_hello_without_home_assistants_xknxproject(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    assert (await editor.next("hello"))["xknxproject"] is None


@pytest.mark.parametrize("editor_versions", [["3.9", "3.10", "3.11"]])
async def test_an_editor_without_home_assistants_xknxproject_raises_an_issue(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    await _until(lambda: _issue(hass) is not None)
    issue = _issue(hass)
    assert issue is not None
    assert not issue.is_fixable
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == ISSUE_XKNXPROJECT_UNSUPPORTED
    assert issue.translation_placeholders == {"version": "3.12.0", "supported": "3.9, 3.10, 3.11"}

    # The editor names it now: gone.
    assert editor.socket is not None
    await editor.socket.send_json(editor.hello(["3.11", "3.12"]))
    await editor.handled()
    assert _issue(hass) is None
    await editor.socket.send_json(editor.hello(["3.11"]))
    await _until(lambda: _issue(hass) is not None)

    # The link ends: gone, also while the editor does not let it in again.
    editor.refuse = True
    await editor.socket.close()
    await _until(lambda: _issue(hass) is None)


@pytest.mark.parametrize(
    ("installed", "editor_versions"),
    [
        # The same major.minor, whatever the patch version.
        ("3.12.1", ["3.9", "3.10", "3.11", "3.12"]),
        # An older editor, which names no versions: its project goes as before.
        ("3.12.0", None),
        ("3.12.0", "3.12"),
        # Home Assistant's version is not known.
        (None, ["3.9"]),
    ],
)
async def test_no_issue_while_the_editor_writes_home_assistants_xknxproject(
    hass: HomeAssistant, editor: _Editor, linked: tuple[EditorLink, _Manager]
) -> None:
    await editor.next("hello")
    await editor.handled()
    assert _issue(hass) is None


@pytest.mark.parametrize("editor_versions", [["3.9"]])
async def test_the_issue_ends_with_the_link(hass: HomeAssistant, editor: _Editor) -> None:
    client = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    link = EditorLink(hass, _Manager(editor, client), "0.9.12")  # type: ignore[arg-type]
    with patch.object(link_module, "xknxproject_version", return_value="3.12.0"):
        task = asyncio.create_task(link.async_run())
        await _until(lambda: _issue(hass) is not None)
        # The config entry unloads.
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert _issue(hass) is None
    await client.close()

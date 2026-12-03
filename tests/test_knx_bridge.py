"""The editor's project in Home Assistant's KNX integration: stored and loaded as an upload is."""

import inspect
import sys
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.xknx_editor import knx_bridge
from custom_components.xknx_editor.knx_bridge import (
    KnxError,
    async_function_suggestions,
    async_send_group,
    async_set_project,
    async_telegram_history,
    connection_info,
    function_suggestions_available,
    group_address_usage,
    knx_loaded,
    latest_telegrams,
    project_info,
    subscribe_telegrams,
)

# The KNX integration's own classes: what the bridge reaches into.
knx_project = pytest.importorskip("homeassistant.components.knx.project")
knx_component = pytest.importorskip("homeassistant.components.knx")
knx_storage = pytest.importorskip("homeassistant.components.knx.storage")
xknx_module = pytest.importorskip("xknx")
xknxproject_version = pytest.importorskip("xknxproject.__version__").__version__


def _ga(address: str) -> Any:
    return xknx_module.telegram.address.GroupAddress(address)


class _KnxModule:
    """The part of the KNX integration's module the project uses."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.xknx = xknx_module.XKNX()
        # A newer KNX integration hands its XKNX instance to the project.
        takes_xknx = "xknx" in inspect.signature(knx_project.KNXProject).parameters
        self.project = knx_project.KNXProject(
            hass, MockConfigEntry(domain="knx"), **({"xknx": self.xknx} if takes_xknx else {})
        )
        # The entities by group address (KNXModule.get_group_address_entities).
        self.entities: dict[str, list[dict[str, Any]]] = {}
        # The entities configured in its UI, none (the entity suggestions read them).
        self.config_store = SimpleNamespace(data={"entities": {}})

    def get_group_address_entities(self) -> dict[str, list[dict[str, Any]]]:
        return self.entities


def _project(*addresses: str, name: str = "House") -> dict[str, Any]:
    return {
        "info": {
            "project_id": "P-0001",
            "name": name,
            "last_modified": "2026-11-06T10:00:00",
            "group_address_style": "ThreeLevel",
            "guid": "guid-1",
            "created_by": "XKNX Editor",
            "schema_version": "23",
            "tool_version": "XKNX Editor 0.9.12",
            # The KNX integration takes data of the xknxproject version it has.
            "xknxproject_version": xknxproject_version,
            "language_code": "de-DE",
        },
        "communication_objects": {},
        "devices": {},
        "topology": {},
        "locations": {},
        "trades": [],
        "group_addresses": {
            address: {
                "name": f"Light {address}",
                "identifier": f"GA-{index}",
                "raw_address": index,
                "address": address,
                "project_uid": None,
                "dpt": {"main": 1, "sub": 1},
                "data_secure": False,
                "communication_object_ids": [],
                "description": "",
                "comment": "",
            }
            for index, address in enumerate(addresses, start=1)
        },
        "group_ranges": {},
        "functions": {},
    }


@pytest.fixture
def knx(hass: HomeAssistant) -> _KnxModule:
    module = _KnxModule(hass)
    hass.data["knx"] = module
    return module


async def test_the_project_is_stored_and_loaded(
    hass: HomeAssistant, knx: _KnxModule, hass_storage: dict[str, Any]
) -> None:
    assert knx_loaded(hass)
    assert project_info(hass) is None

    await async_set_project(hass, _project("1/2/3", "1/2/4"))

    assert project_info(hass) == {
        "name": "House",
        "guid": "guid-1",
        "tool_version": "XKNX Editor 0.9.12",
        "created_by": "XKNX Editor",
        "last_modified": "2026-11-06T10:00:00",
    }
    assert knx.project.loaded
    assert set(knx.project.group_addresses) == {"1/2/3", "1/2/4"}
    assert knx.project.group_addresses["1/2/3"].name == "Light 1/2/3"
    # Telegrams of the group address are decoded with its DPT.
    assert knx.xknx.group_address_dpt.get(_ga("1/2/3")) is not None
    # Stored as an upload is, for the next start.
    assert hass_storage["knx/knx_project.json"]["data"]["info"]["guid"] == "guid-1"
    # The project view and the entity suggestions read the new project.
    assert (await knx.project.get_knxproject())["info"]["name"] == "House"


async def test_a_new_project_leaves_nothing_of_the_old_one(
    hass: HomeAssistant, knx: _KnxModule
) -> None:
    await async_set_project(hass, _project("1/2/3", "1/2/4"))
    await knx.project.get_knxproject()
    await async_set_project(hass, _project("1/2/4", name="House 2"))

    assert set(knx.project.group_addresses) == {"1/2/4"}
    assert knx.xknx.group_address_dpt.get(_ga("1/2/3")) is None
    assert (await knx.project.get_knxproject())["info"]["name"] == "House 2"


@pytest.mark.parametrize(
    ("project", "error"),
    [
        ("text", "not an object"),
        ({"info": {}}, "no communication_objects"),
        ({**_project(), "devices": []}, "no devices"),
        ({**_project(), "trades": {}}, "trades are not a list"),
    ],
)
async def test_a_broken_project_is_refused(
    hass: HomeAssistant, knx: _KnxModule, project: Any, error: str
) -> None:
    await async_set_project(hass, _project("1/2/3"))
    with pytest.raises(KnxError, match=error):
        await async_set_project(hass, project)
    # The project held before stays.
    assert set(knx.project.group_addresses) == {"1/2/3"}


async def test_without_the_knx_integration(hass: HomeAssistant) -> None:
    assert not knx_loaded(hass)
    assert project_info(hass) is None
    with pytest.raises(KnxError, match="not set up"):
        await async_set_project(hass, _project("1/2/3"))


async def test_a_knx_integration_without_the_parts_used(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An older KNX integration: without its own way to take project data either.
    monkeypatch.delattr(knx_component, "async_set_project", raising=False)

    class _Other:
        def __init__(self) -> None:
            self.project = object()

    hass.data["knx"] = _Other()
    with pytest.raises(KnxError, match="not supported"):
        await async_set_project(hass, _project("1/2/3"))


async def test_the_knx_integration_s_own_way_is_used(
    hass: HomeAssistant, knx: _KnxModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    taken: list[Any] = []

    async def set_project(hass_: HomeAssistant, project: Any) -> None:
        taken.append((hass_, project))

    monkeypatch.setattr(knx_component, "async_set_project", set_project, raising=False)
    project = _project("1/2/3")
    await async_set_project(hass, project)
    assert taken == [(hass, project)]
    # The KNX integration stores and loads it itself.
    assert not knx.project.loaded


async def test_the_knx_integration_s_own_way_refuses(
    hass: HomeAssistant, knx: _KnxModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def set_project(hass_: HomeAssistant, project: Any) -> None:
        raise HomeAssistantError("Invalid KNX project data: required key not provided")

    monkeypatch.setattr(knx_component, "async_set_project", set_project, raising=False)
    with pytest.raises(KnxError, match="required key not provided"):
        await async_set_project(hass, _project("1/2/3"))


@pytest.fixture
def suggestions_module(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The KNX integration's entity suggestions with those of building functions, as a
    stand-in: what it was asked, what it answers."""
    module = SimpleNamespace(
        SUGGESTION_PROVIDERS=[SimpleNamespace(provider_id="fb"), SimpleNamespace(provider_id="fn")],
        asked=[],
        answer={
            "suggestions": [
                {"id": "fb_1.1.1_CH-1", "source": "fb", "suggested_name": "Channel"},
                {"id": "fn_F-1", "source": "fn", "suggested_name": "Light"},
            ],
            "providers": {"fb": {}, "fn": {"state": "ok", "function_types_found": ["FT-1"]}},
        },
    )

    async def get(hass: HomeAssistant, knx: Any, suggestion_filter: Any = None) -> Any:
        module.asked.append(knx)
        return module.answer

    module.async_get_entity_suggestions = get
    # Also in place of a real module imported before: the bridge's import takes the package's
    # attribute then.
    monkeypatch.setitem(
        sys.modules, "homeassistant.components.knx.storage.entity_suggestions", module
    )
    monkeypatch.setattr(knx_storage, "entity_suggestions", module, raising=False)
    knx_bridge._suggestions_module.cache_clear()
    yield module
    knx_bridge._suggestions_module.cache_clear()


async def test_the_function_suggestions_of_the_knx_integration(
    hass: HomeAssistant, knx: _KnxModule, suggestions_module: SimpleNamespace
) -> None:
    assert function_suggestions_available(hass)
    assert await async_function_suggestions(hass) == {
        "suggestions": [{"id": "fn_F-1", "source": "fn", "suggested_name": "Light"}],
        "hints": {"state": "ok", "function_types_found": ["FT-1"]},
    }
    assert suggestions_module.asked == [knx]
    # An answer of another form.
    suggestions_module.answer = {"suggestions": []}
    with pytest.raises(KnxError, match="not supported"):
        await async_function_suggestions(hass)


async def test_no_function_suggestions_without_the_provider(
    hass: HomeAssistant, knx: _KnxModule, suggestions_module: SimpleNamespace
) -> None:
    suggestions_module.SUGGESTION_PROVIDERS = [SimpleNamespace(provider_id="fb")]
    knx_bridge._suggestions_module.cache_clear()
    assert not function_suggestions_available(hass)
    with pytest.raises(KnxError, match="not supported"):
        await async_function_suggestions(hass)


async def test_no_function_suggestions_of_an_older_knx_integration(
    hass: HomeAssistant, knx: _KnxModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Home Assistant up to 2026.11 has no entity suggestions module.
    monkeypatch.setitem(
        sys.modules, "homeassistant.components.knx.storage.entity_suggestions", None
    )
    monkeypatch.delattr(knx_storage, "entity_suggestions", raising=False)
    knx_bridge._suggestions_module.cache_clear()
    try:
        assert not function_suggestions_available(hass)
        with pytest.raises(KnxError, match="not supported"):
            await async_function_suggestions(hass)
    finally:
        knx_bridge._suggestions_module.cache_clear()


async def test_the_function_suggestions_of_the_installed_knx_integration(
    hass: HomeAssistant, knx: _KnxModule
) -> None:
    # The entity suggestions of the installed Home Assistant itself, not a stand-in.
    knx_bridge._suggestions_module.cache_clear()
    if not function_suggestions_available(hass):
        pytest.skip("this KNX integration suggests no entities for building functions")
    assert await async_function_suggestions(hass) == {
        "suggestions": [],
        "hints": {"state": "no_project"},
    }
    project = _project("1/2/3")
    project["functions"] = {
        "F-1": {
            "function_type": "FT-1",
            "group_addresses": {
                "GA-1": {
                    "address": "1/2/3",
                    "name": "Light 1/2/3",
                    "project_uid": None,
                    "role": "SwitchOnOff",
                }
            },
            "identifier": "F-1",
            "name": "Ceiling Light",
            "project_uid": None,
            "space_id": "",
            "usage_text": "",
        }
    }
    await async_set_project(hass, project)
    result = await async_function_suggestions(hass)
    assert [
        (suggestion["id"], suggestion["source"], suggestion["suggested_name"])
        for suggestion in result["suggestions"]
    ] == [("fn_F-1", "fn", "Ceiling Light")]
    assert result["hints"] == {"state": "ok", "function_types_found": ["FT-1"]}


async def test_no_function_suggestions_without_the_knx_integration(hass: HomeAssistant) -> None:
    assert not function_suggestions_available(hass)
    with pytest.raises(KnxError, match="not set up"):
        await async_function_suggestions(hass)


async def test_what_home_assistant_does_with_the_group_addresses(
    hass: HomeAssistant, knx: _KnxModule
) -> None:
    devices = xknx_module.devices
    for device in (
        devices.Switch(
            knx.xknx, name="Kitchen", group_address="1/2/3", group_address_state="1/2/4"
        ),
        devices.BinarySensor(knx.xknx, name="Window", group_address_state="1/2/5"),
        devices.ExposeSensor(
            knx.xknx, name="sensor.sun state", group_address="1/2/9", value_type="percent"
        ),
        devices.TimeDevice(knx.xknx, name="Time", group_address="0/0/1"),
    ):
        knx.xknx.devices.async_add(device)
    registry = er.async_get(hass)
    registry.async_get_or_create("switch", "knx", "u1", suggested_object_id="kitchen")
    registry.async_get_or_create(
        "binary_sensor", "knx", "u2", suggested_object_id="window", original_name="Window"
    )
    hass.states.async_set("switch.kitchen", "on", {"friendly_name": "Kitchen Light"})
    knx.entities = {
        "1/2/3": [{"platform": "switch", "unique_id": "u1", "ui": True, "disabled": False}],
        "1/2/4": [{"platform": "switch", "unique_id": "u1", "ui": True, "disabled": False}],
        "1/2/5": [{"platform": "binary_sensor", "unique_id": "u2", "ui": False, "disabled": True}],
        # An internal address is not a group address of the project.
        "i-test": [{"platform": "switch", "unique_id": "u1", "ui": True, "disabled": False}],
    }
    usage = group_address_usage(hass)
    kitchen = {
        "kind": "entity",
        "entity_id": "switch.kitchen",
        "name": "Kitchen Light",
        "platform": "switch",
        "state": "on",
        "ui": True,
        "disabled": False,
    }
    # With the datapoint type the KNX devices use each address with.
    assert usage == {
        str(_ga("0/0/1").raw): {
            "users": [{"kind": "time", "name": "Time"}],
            "sends": True,
            "dpt": "10.001",
        },
        str(_ga("1/2/3").raw): {"users": [kitchen], "sends": True, "dpt": "1.001"},
        str(_ga("1/2/4").raw): {"users": [kitchen], "sends": False, "dpt": "1.001"},
        str(_ga("1/2/5").raw): {
            "users": [
                {
                    "kind": "entity",
                    "entity_id": "binary_sensor.window",
                    "name": "Window",
                    "platform": "binary_sensor",
                    "state": None,
                    "ui": False,
                    "disabled": True,
                }
            ],
            "sends": False,
            "dpt": "1.001",
        },
        str(_ga("1/2/9").raw): {
            "users": [{"kind": "expose", "name": "sensor.sun state"}],
            "sends": True,
            "dpt": "5.001",
        },
    }


async def test_the_knx_integrations_connection(hass: HomeAssistant, knx: _KnxModule) -> None:
    assert connection_info(hass) is None
    knx.entry = MockConfigEntry(
        domain="knx",
        data={
            "connection_type": "routing",
            "multicast_group": "224.0.23.12",
            "multicast_port": 3671,
        },
    )
    assert connection_info(hass) == {
        "type": "routing",
        "transport": "routing",
        "host": "224.0.23.12",
        "port": 3671,
    }
    knx.entry = MockConfigEntry(
        domain="knx",
        data={"connection_type": "tunneling_tcp", "host": "192.168.1.10", "port": 3671},
    )
    assert connection_info(hass) == {
        "type": "tunneling",
        "transport": "tunneling_tcp",
        "host": "192.168.1.10",
        "port": 3671,
    }


async def test_telegrams_of_the_knx_integration(hass: HomeAssistant, knx: _KnxModule) -> None:
    telegram = {"destination": "1/2/3", "payload": 1}
    knx.telegrams = SimpleNamespace(last_ga_telegrams={"1/2/3": telegram}, store=None)
    assert latest_telegrams(hass) == [telegram]

    received: list[dict[str, Any]] = []
    unsubscribe = subscribe_telegrams(hass, received.append)
    async_dispatcher_send(hass, "knx_telegram", object(), telegram)
    unsubscribe()
    async_dispatcher_send(hass, "knx_telegram", object(), telegram)
    assert received == [telegram]

    with pytest.raises(KnxError, match="not ready"):
        await async_telegram_history(hass, 24)

    queries: list[Any] = []

    class _Store:
        async def query(self, query: Any, flush_first: bool) -> Any:
            queries.append((query, flush_first))
            return SimpleNamespace(telegrams=["m1", "m2"])

    knx.telegrams = SimpleNamespace(
        last_ga_telegrams={}, store=_Store(), model_to_dict=lambda m: {"model": m}
    )
    assert await async_telegram_history(hass, 6) == [{"model": "m1"}, {"model": "m2"}]
    query, flush_first = queries[0]
    assert flush_first
    assert query.order_descending is False
    assert dt_util.now() - query.start_time > timedelta(hours=5, minutes=59)


async def test_group_telegrams_of_the_editor(hass: HomeAssistant, knx: _KnxModule) -> None:
    called: list[tuple[str, dict[str, Any]]] = []

    async def record(call: Any) -> None:
        called.append((call.service, dict(call.data)))

    hass.services.async_register("knx", "send", record)
    hass.services.async_register("knx", "read", record)
    await async_send_group(hass, {"address": "1/2/3", "payload": 1})
    await async_send_group(hass, {"address": "1/2/4", "payload": [12, 34]})
    await async_send_group(hass, {"address": "1/2/5", "read": True})
    assert called == [
        ("send", {"address": "1/2/3", "payload": 1}),
        ("send", {"address": "1/2/4", "payload": [12, 34]}),
        ("read", {"address": "1/2/5"}),
    ]
    with pytest.raises(KnxError):
        await async_send_group(hass, "x")

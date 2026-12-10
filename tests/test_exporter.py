"""Mirroring HA -> IoT Open: media players and diagnostic entities of labelled devices."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.typing import MqttMockHAClient

from custom_components.iotopen.const import DOMAIN
from custom_components.iotopen.pyiotopen import (
    Device,
    File,
    Function,
    IoTOpenConnectionError,
    IoTOpenForbiddenError,
    IoTOpenResponseError,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    label_registry as lr,
)
from homeassistant.util import dt as dt_util

from .conftest import FakeMqtt, LynxData

IID = 1001
CLIENT_ID = 2001
PLAYER = "media_player.living_room"
FEATURES = 16384 | 1 | 4 | 8 | 128 | 256  # play, pause, volume set, mute, turn on/off
PLAYING = {
    "friendly_name": "Living Room",
    "supported_features": FEATURES,
    "volume_level": 0.3,
    "is_volume_muted": False,
    "media_artist": "Some Artist",
    "media_title": "First Song",
}


@pytest.fixture
def export_client(mock_client: MagicMock, lynx: LynxData) -> MagicMock:
    """CRUD for functions and devices on top of the fake Lynx data."""
    ids = iter(range(9000, 10000))

    def find(items: list[dict[str, Any]], item_id: int) -> dict[str, Any]:
        return next(i for i in items if i["id"] == item_id)

    def create(store: dict[int, list[dict[str, Any]]], cls: Any):
        def _create(iid: int, type_: str, meta: dict[str, str], protected_meta: Any = None) -> Any:
            item = {"id": next(ids), "installation_id": iid, "type": type_, "meta": dict(meta)}
            store.setdefault(iid, []).append(item)
            return cls.from_dict(item)

        return _create

    def update(store: dict[int, list[dict[str, Any]]], cls: Any):
        def _update(obj: Any, *, type_: str | None = None, meta: dict[str, str] | None = None) -> Any:
            item = find(store[obj.installation_id], obj.id)
            if type_ is not None:
                item["type"] = type_
            if meta is not None:
                item["meta"] = dict(meta)
            return cls.from_dict(item)

        return _update

    def delete(store: dict[int, list[dict[str, Any]]]):
        def _delete(iid: int, item_id: int) -> None:
            store[iid] = [i for i in store[iid] if i["id"] != item_id]

        return _delete

    mock_client.functions = AsyncMock(
        side_effect=lambda iid, **_: [Function.from_dict(f) for f in lynx.functions.get(iid, [])]
    )
    mock_client.devices = AsyncMock(
        side_effect=lambda iid, **_: [Device.from_dict(d) for d in lynx.devices.get(iid, [])]
    )
    mock_client.create_function = AsyncMock(side_effect=create(lynx.functions, Function))
    mock_client.update_function = AsyncMock(side_effect=update(lynx.functions, Function))
    mock_client.delete_function = AsyncMock(side_effect=delete(lynx.functions))
    mock_client.create_device = AsyncMock(side_effect=create(lynx.devices, Device))
    mock_client.update_device = AsyncMock(side_effect=update(lynx.devices, Device))
    mock_client.delete_device = AsyncMock(side_effect=delete(lynx.devices))
    return mock_client


async def _setup(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_mqtt: type[FakeMqtt], **options: Any
) -> FakeMqtt:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "export_installation": str(IID), **options}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return mock_mqtt.instances[-1]


def _label(hass: HomeAssistant) -> str:
    return lr.async_get(hass).async_create("IoT Open").label_id


def _player(hass: HomeAssistant, label_id: str, features: int = FEATURES) -> er.RegistryEntry:
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create(
        "media_player", "sonos", "player-1", suggested_object_id="living_room", supported_features=features
    )
    return ent_reg.async_update_entity(entry.entity_id, labels={label_id})


def _own_functions(lynx: LynxData) -> dict[str, dict[str, Any]]:
    """part -> function for the mirrored player."""
    return {
        f["meta"]["ha.part"]: f
        for f in lynx.functions[IID]
        if f["meta"].get("ha.entity_id") == PLAYER
    }


def _published(mqtt: FakeMqtt, part: str) -> list[dict[str, Any]]:
    topic = f"{CLIENT_ID}/obj/ha/media_player/living_room/{part}"
    return [payload for t, payload in mqtt.published if t == topic]


async def _later(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_media_player_becomes_several_functions(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    mqtt = await _setup(hass, config_entry, mock_mqtt)

    functions = _own_functions(lynx)
    assert set(functions) == {"playing", "volume", "mute", "state", "power"}
    assert functions["volume"]["type"] == "dimmer"
    assert functions["playing"]["meta"]["topic_write"] == "set/obj/ha/media_player/living_room/playing"
    assert "topic_write" not in functions["state"]["meta"]
    assert f"{CLIENT_ID}/set/obj/ha/media_player/living_room/volume" in mqtt.subscriptions

    # first publish of a new function is immediate
    assert _published(mqtt, "playing")[-1]["value"] == 1
    assert _published(mqtt, "playing")[-1]["msg"] == "Some Artist - First Song"
    assert _published(mqtt, "volume")[-1]["value"] == 30
    assert (_published(mqtt, "state")[-1]["value"], _published(mqtt, "state")[-1]["msg"]) == ("playing", "")

    # an attribute-only update (position, artwork) publishes nothing
    count = len(mqtt.published)
    hass.states.async_set(PLAYER, "playing", {**PLAYING, "media_position": 42})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(mqtt.published) == count

    # a new track: same value, new msg
    hass.states.async_set(PLAYER, "playing", {**PLAYING, "media_title": "Second Song"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _published(mqtt, "playing")[-1]["value"] == 1
    assert _published(mqtt, "playing")[-1]["msg"] == "Some Artist - Second Song"
    assert len(_published(mqtt, "state")) == 1

    # pause keeps the text, idle clears it
    hass.states.async_set(PLAYER, "paused", {**PLAYING, "media_title": "Second Song"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (_published(mqtt, "playing")[-1]["value"], _published(mqtt, "playing")[-1]["msg"]) == (
        0,
        "Some Artist - Second Song",
    )
    hass.states.async_set(PLAYER, "idle", {"friendly_name": "Living Room", "supported_features": FEATURES})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _published(mqtt, "playing")[-1]["msg"] == ""
    assert _published(mqtt, "state")[-1]["value"] == "idle"


async def test_volume_is_debounced(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
) -> None:
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    assert [p["value"] for p in _published(mqtt, "volume")] == [30]

    for level in (0.35, 0.4, 0.45):
        hass.states.async_set(PLAYER, "playing", {**PLAYING, "volume_level": level})
        await hass.async_block_till_done()
    assert [p["value"] for p in _published(mqtt, "volume")] == [30]
    await _later(hass, 2)
    assert [p["value"] for p in _published(mqtt, "volume")] == [30, 45]

    # back and forth within the debounce ends at the last value, even if it equals the published one
    hass.states.async_set(PLAYER, "playing", {**PLAYING, "volume_level": 0.5})
    await hass.async_block_till_done()
    hass.states.async_set(PLAYER, "playing", {**PLAYING, "volume_level": 0.45})
    await hass.async_block_till_done()
    await _later(hass, 4)
    assert [p["value"] for p in _published(mqtt, "volume")] == [30, 45]


async def test_media_player_commands(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
) -> None:
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    calls = {
        service: async_mock_service(hass, "media_player", service)
        for service in ("media_play", "media_pause", "volume_set", "volume_mute", "turn_on", "turn_off")
    }

    base = f"{CLIENT_ID}/set/obj/ha/media_player/living_room"
    mqtt.push(f"{base}/playing", {"value": 0})
    mqtt.push(f"{base}/volume", {"value": 25})
    mqtt.push(f"{base}/mute", {"value": 1})
    mqtt.push(f"{base}/power", {"value": 0})
    mqtt.push(f"{base}/state", {"value": 1})  # read only: ignored
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(calls["media_pause"]) == 1 and calls["media_pause"][0].data["entity_id"] == PLAYER
    assert calls["volume_set"][0].data["volume_level"] == 0.25
    assert calls["volume_mute"][0].data["is_volume_muted"] is True
    assert len(calls["turn_off"]) == 1
    assert not calls["media_play"] and not calls["turn_on"]


async def test_read_only_player_has_no_topic_write(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    await _setup(hass, config_entry, mock_mqtt, export_control=False)
    assert all("topic_write" not in f["meta"] for f in _own_functions(lynx).values())


async def test_unsupported_functions_are_removed(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    await _setup(hass, config_entry, mock_mqtt)
    ids = {part: f["id"] for part, f in _own_functions(lynx).items()}

    # the player loses mute and on/off: those functions go, the others stay as they are
    features = 16384 | 1 | 4
    hass.states.async_set(PLAYER, "playing", {**PLAYING, "supported_features": features})
    await hass.async_block_till_done()
    await _later(hass, 5)
    functions = _own_functions(lynx)
    assert set(functions) == {"playing", "volume", "state"}
    assert {part: f["id"] for part, f in functions.items()} == {p: ids[p] for p in functions}

    # off or unavailable players may report fewer features: their functions stay
    for state in ("off", "unavailable"):
        hass.states.async_set(PLAYER, state, {"friendly_name": "Living Room", "supported_features": 128})
        await hass.async_block_till_done()
        hass.config_entries.async_schedule_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert {part: f["id"] for part, f in _own_functions(lynx).items()} == {
            p: ids[p] for p in ("playing", "volume", "state")
        } | {"power": _own_functions(lynx)["power"]["id"]}


async def test_manual_edits_in_iot_open_are_kept(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    await _setup(hass, config_entry, mock_mqtt)
    volume = _own_functions(lynx)["volume"]
    volume["meta"]["name"] = "Sonos volume"
    hass.config_entries.async_schedule_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _own_functions(lynx)["volume"]["meta"]["name"] == "Sonos volume"
    assert len([f for f in lynx.functions[IID] if f["meta"].get("ha.entity_id") == PLAYER]) == 5


@pytest.mark.parametrize(
    ("include", "expected"),
    [(False, {"sensor.phone_steps"}), (True, {"sensor.phone_steps", "sensor.phone_battery"})],
)
async def test_diagnostic_entities_of_labelled_devices(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
    include: bool,
    expected: set[str],
) -> None:
    label_id = _label(hass)
    other = MockConfigEntry(domain="mobile_app")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("mobile_app", "phone")}, name="Phone"
    )
    dr.async_get(hass).async_update_device(device.id, labels={label_id})
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "sensor", "mobile_app", "steps", suggested_object_id="phone_steps", device_id=device.id
    )
    ent_reg.async_get_or_create(
        "sensor",
        "mobile_app",
        "battery",
        suggested_object_id="phone_battery",
        device_id=device.id,
        entity_category=EntityCategory.DIAGNOSTIC,
    )
    hass.states.async_set("sensor.phone_steps", "1200")
    hass.states.async_set("sensor.phone_battery", "80")

    await _setup(hass, config_entry, mock_mqtt, export_categorized=include)
    mirrored = {f["meta"].get("ha.entity_id") for f in lynx.functions[IID]} - {None}
    assert mirrored == expected


async def test_forbidden_export_raises_repair_issue(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    """A 403 from IoT Open shows up in Repairs and disappears once access is granted."""
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    create_function = export_client.create_function.side_effect
    export_client.create_function.side_effect = IoTOpenForbiddenError(
        403, "Permission required to access this resource."
    )
    await _setup(hass, config_entry, mock_mqtt)

    issue_id = f"export_forbidden_{config_entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "export_forbidden"
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_placeholders["installation_id"] == str(IID)
    assert issue.translation_placeholders["url"].endswith(f"/installations/{IID}")
    assert config_entry.runtime_data.exporter.last_error.startswith("HTTP 403")

    # still forbidden: the issue stays and the exporter keeps retrying
    await _later(hass, 61)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    # the user got write access: the next retry mirrors the player and clears the issue
    export_client.create_function.side_effect = create_function
    await _later(hass, 61)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert set(_own_functions(lynx)) == {"playing", "volume", "mute", "state", "power"}


async def test_forbidden_issue_removed_on_unload(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
) -> None:
    """Stopping mirroring (unload or another installation) removes a stale issue."""
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    export_client.create_device.side_effect = IoTOpenForbiddenError(403, "Permission required")
    export_client.create_function.side_effect = IoTOpenForbiddenError(403, "Permission required")
    await _setup(hass, config_entry, mock_mqtt)
    issue_id = f"export_forbidden_{config_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_local_transport_uses_the_edge_broker(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    """Local mode: values and commands over HA's MQTT integration, with bare topics."""
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    cloud = await _setup(hass, config_entry, mock_mqtt, export_transport="local")
    calls = {service: async_mock_service(hass, "media_player", service) for service in ("media_play", "media_pause")}

    # structure still goes over REST
    assert set(_own_functions(lynx)) == {"playing", "volume", "mute", "state", "power"}

    # values: bare topic on the local broker, QoS 1, nothing on IoT Open's cloud MQTT
    local = {c.args[0]: c.args[1:] for c in mqtt_mock.async_publish.call_args_list}
    payload, qos, retain = local["obj/ha/media_player/living_room/playing"]
    assert json.loads(payload)["value"] == 1
    assert (qos, retain) == (1, False)
    assert not [t for t, _ in cloud.published if "/obj/ha/" in t]
    assert not [t for t in cloud.subscriptions if "/set/obj/ha/" in t]

    # a state change is published locally
    mqtt_mock.async_publish.reset_mock()
    hass.states.async_set(PLAYER, "paused", PLAYING)
    await hass.async_block_till_done(wait_background_tasks=True)
    topics = [c.args[0] for c in mqtt_mock.async_publish.call_args_list]
    assert "obj/ha/media_player/living_room/playing" in topics

    # a command on the edge broker (local dashboard, or bridged down from IoT Open) calls HA once
    async_fire_mqtt_message(hass, "set/obj/ha/media_player/living_room/playing", '{"value": 1}')
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls["media_play"]) == 1

    # the same command arriving over the cloud connection is not executed a second time
    cloud.push(f"{CLIENT_ID}/set/obj/ha/media_player/living_room/playing", {"value": 0})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not calls["media_pause"]


async def test_cloud_transport_ignores_the_local_broker(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
) -> None:
    """Default mode: HA's MQTT integration is neither used for values nor for commands."""
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    cloud = await _setup(hass, config_entry, mock_mqtt)
    calls = async_mock_service(hass, "media_player", "media_play")

    assert not [c for c in mqtt_mock.async_publish.call_args_list if c.args[0].startswith("obj/ha/")]
    assert _published(cloud, "playing")
    async_fire_mqtt_message(hass, "set/obj/ha/media_player/living_room/playing", '{"value": 1}')
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not calls


THERMOSTAT = "climate.hallway"
HEATING = {
    "friendly_name": "Hallway",
    "supported_features": 1,
    "hvac_modes": ["off", "heat"],
    "min_temp": 5,
    "max_temp": 30,
    "target_temp_step": 0.5,
    "current_temperature": 20.5,
    "temperature": 21,
    "hvac_action": "heating",
}


async def test_thermostat_becomes_several_functions(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    label_id = _label(hass)
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create("climate", "demo", "thermostat-1", suggested_object_id="hallway")
    ent_reg.async_update_entity(entry.entity_id, labels={label_id})
    hass.states.async_set(THERMOSTAT, "heat", HEATING)
    mqtt = await _setup(hass, config_entry, mock_mqtt)

    functions = {f["meta"]["ha.part"]: f for f in lynx.functions[IID] if f["meta"].get("ha.entity_id") == THERMOSTAT}
    assert set(functions) == {"current", "target", "mode", "action"}
    assert functions["target"]["type"] == "setpoint" and functions["target"]["meta"]["unit"] == "°C"
    assert functions["mode"]["meta"]["ha.hvac_modes"] == "off,heat"

    def published(part: str) -> list[Any]:
        topic = f"{CLIENT_ID}/obj/ha/climate/hallway/{part}"
        return [p["value"] for t, p in mqtt.published if t == topic]

    assert published("current") == [20.5] and published("target") == [21]
    assert published("mode") == ["heat"] and published("action") == ["heating"]

    hass.states.async_set(THERMOSTAT, "heat", {**HEATING, "current_temperature": 20.7, "hvac_action": "idle"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert published("current") == [20.5, 20.7] and published("action") == ["heating", "idle"]
    assert published("target") == [21]  # unchanged values are not repeated

    calls = {s: async_mock_service(hass, "climate", s) for s in ("set_temperature", "set_hvac_mode")}
    base = f"{CLIENT_ID}/set/obj/ha/climate/hallway"
    mqtt.push(f"{base}/target", {"value": 22.5})
    mqtt.push(f"{base}/mode", {"value": "off"})
    mqtt.push(f"{base}/current", {"value": 30})  # read only: ignored
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls["set_temperature"][0].data == {"entity_id": THERMOSTAT, "temperature": 22.5}
    assert calls["set_hvac_mode"][0].data == {"entity_id": THERMOSTAT, "hvac_mode": "off"}


async def test_thermostat_range_edited_in_iot_open_is_kept(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create("climate", "demo", "thermostat-1", suggested_object_id="hallway")
    ent_reg.async_update_entity(entry.entity_id, labels={_label(hass)})
    hass.states.async_set(THERMOSTAT, "heat", HEATING)
    await _setup(hass, config_entry, mock_mqtt)

    def target() -> dict[str, Any]:
        return next(f for f in lynx.functions[IID] if f["meta"].get("ha.part") == "target" and f["meta"].get("ha.entity_id") == THERMOSTAT)

    assert (target()["meta"]["min"], target()["meta"]["max"]) == ("5", "30")
    # narrowed in IoT Open, then a sync
    target()["meta"].update(min="5", max="25", step="1")
    config_entry.runtime_data.exporter.schedule_reconcile(0)
    await _later(hass, 3)
    assert (target()["meta"]["min"], target()["meta"]["max"], target()["meta"]["step"]) == ("5", "25", "1")
    # deleted in IoT Open: Home Assistant's value comes back
    del target()["meta"]["max"]
    config_entry.runtime_data.exporter.schedule_reconcile(0)
    await _later(hass, 3)
    assert target()["meta"]["max"] == "30"


async def test_start_without_iot_open_mirrors_locally(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    """Local mode survives a restart without internet: the saved export is mirrored over the local broker."""
    _player(hass, _label(hass))
    hass.states.async_set(PLAYER, "playing", PLAYING)
    await _setup(hass, config_entry, mock_mqtt, export_transport="local")  # online: the export is saved
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    # restart without IoT Open
    export_client.installations.side_effect = IoTOpenConnectionError("no internet")
    export_client.create_function.reset_mock()
    mqtt_mock.async_publish.reset_mock()
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.LOADED
    hub = config_entry.runtime_data
    assert hub.offline is True
    assert hub.diagnostics()["offline"] is True
    assert {s.part for s in hub.exporter.exported[PLAYER]} == {"playing", "volume", "mute", "state", "power"}
    export_client.create_function.assert_not_called()  # nothing is created without IoT Open

    # values and commands keep flowing over the local broker
    topics = [c.args[0] for c in mqtt_mock.async_publish.call_args_list]
    assert "obj/ha/media_player/living_room/playing" in topics
    calls = async_mock_service(hass, "media_player", "media_pause")
    async_fire_mqtt_message(hass, "set/obj/ha/media_player/living_room/playing", '{"value": 0}')
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 1

    # IoT Open answers again: the integration reloads and starts normally
    export_client.installations.side_effect = lambda **_: lynx.installation_objects()
    await _later(hass, 61)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.offline is False


@pytest.mark.parametrize("transport", ["cloud", "local"])
async def test_start_without_iot_open_needs_local_mode_and_a_saved_export(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    transport: str,
) -> None:
    """Cloud mode, or local mode that never mirrored anything yet, waits for IoT Open as before."""
    export_client.installations.side_effect = IoTOpenConnectionError("no internet")
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "export_installation": str(IID), "export_transport": transport}
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_media_player_source(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player(hass, _label(hass), FEATURES | 2048)
    hass.states.async_set(
        PLAYER,
        "on",
        {**PLAYING, "supported_features": FEATURES | 2048, "source": "TV", "source_list": ["TV", "CD"]},
    )
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    source = _own_functions(lynx)["source"]
    assert source["meta"]["ha.source_list"] == '["TV", "CD"]'
    assert _published(mqtt, "source")[-1]["value"] == "TV"

    calls = async_mock_service(hass, "media_player", "select_source")
    mqtt.push(f"{CLIENT_ID}/set/obj/ha/media_player/living_room/source", {"value": "CD"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls[0].data == {"entity_id": PLAYER, "source": "CD"}


async def test_media_player_source_with_emoji(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    """IoT Open cannot store emoji: they are left out, and a command finds the player's own name again."""
    _player(hass, _label(hass), FEATURES | 2048)
    sources = ["TV", "Rainy day 🌧️ jazz"]
    hass.states.async_set(
        PLAYER, "on", {**PLAYING, "supported_features": FEATURES | 2048, "source": sources[1], "source_list": sources}
    )
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    assert _own_functions(lynx)["source"]["meta"]["ha.source_list"] == '["TV", "Rainy day jazz"]'
    assert _published(mqtt, "source")[-1]["value"] == "Rainy day jazz"

    calls = async_mock_service(hass, "media_player", "select_source")
    mqtt.push(f"{CLIENT_ID}/set/obj/ha/media_player/living_room/source", {"value": "Rainy day jazz"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls[0].data == {"entity_id": PLAYER, "source": "Rainy day 🌧️ jazz"}


async def test_button_press_is_sent_once(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
) -> None:
    label_id = _label(hass)
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create("button", "yamaha", "scene-tv", suggested_object_id="tv_viewing")
    ent_reg.async_update_entity(entry.entity_id, labels={label_id})
    # restored state after a restart: the time of an old press
    hass.states.async_set("button.tv_viewing", (dt_util.utcnow() - timedelta(hours=2)).isoformat())
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    topic = f"{CLIENT_ID}/obj/ha/button/tv_viewing"
    assert not [p for t, p in mqtt.published if t == topic]

    pressed = dt_util.utcnow().isoformat()
    hass.states.async_set("button.tv_viewing", pressed)
    await hass.async_block_till_done(wait_background_tasks=True)
    sent = [p for t, p in mqtt.published if t == topic]
    assert [(p["value"], p["msg"]) for p in sent] == [(1, pressed)]

    mqtt.reconnect()  # a reconnect republishes states, but not presses
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len([p for t, p in mqtt.published if t == topic]) == 1


async def test_media_player_play_file(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player(hass, _label(hass), FEATURES | 512)
    hass.states.async_set(PLAYER, "idle", {**PLAYING, "supported_features": FEATURES | 512})
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    assert "play" in _own_functions(lynx)
    assert _published(mqtt, "play")[-1]["value"] == ""

    calls = async_mock_service(hass, "media_player", "play_media")
    topic = f"{CLIENT_ID}/set/obj/ha/media_player/living_room/play"
    mqtt.push(topic, {"value": "larm/brand.mp3"})
    mqtt.push(topic, {"value": "../configuration.yaml"})  # outside the media folder: ignored
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [c.data for c in calls] == [
        {
            "entity_id": PLAYER,
            "media_content_id": "media-source://media_source/local/larm/brand.mp3",
            "media_content_type": "music",
        }
    ]

    # the player confirms: the play function shows what is playing
    hass.states.async_set(
        PLAYER,
        "playing",
        {
            **PLAYING,
            "supported_features": FEATURES | 512,
            "media_content_id": "media-source://media_source/local/larm/brand.mp3",
        },
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _published(mqtt, "play")[-1]["value"] == "larm/brand.mp3"


async def test_sound_files_are_copied_and_listed(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
    tmp_path,
) -> None:
    """Audio files on the installation are copied to <media>/iotopen and listed on the play function."""
    media = tmp_path / "media"
    (media / "own").mkdir(parents=True)
    (media / "own" / "beep.wav").write_bytes(b"RIFF")
    hass.config.media_dirs = {"local": str(media)}
    stored: dict[str, tuple[str, bytes]] = {}  # name -> (mime, content)

    def add(name: str, content: bytes, mime: str = "audio/mpeg") -> None:
        stored[name] = (mime, content)

    def files(iid: int, mime: str | None = None) -> list[File]:
        assert iid == IID and mime == "audio/*"
        return [
            File(id=i, name=n, hash=hashlib.sha256(c).hexdigest(), mime=m, installation_id=IID)
            for i, (n, (m, c)) in enumerate(stored.items(), start=1)
        ]

    def download(file_hash: str, max_bytes: int | None = None) -> bytes:
        return next(c for _, c in stored.values() if hashlib.sha256(c).hexdigest() == file_hash)

    export_client.files = AsyncMock(side_effect=files)
    export_client.download_file = AsyncMock(side_effect=download)
    add("Dörrklocka.mp3", b"ID3 bell")
    add("../../outside.mp3", b"ID3 sneaky")

    _player(hass, _label(hass), FEATURES | 512)
    hass.states.async_set(PLAYER, "idle", {**PLAYING, "supported_features": FEATURES | 512})
    mqtt = await _setup(hass, config_entry, mock_mqtt, sync_media=True)
    await _later(hass, 3)  # the sync schedules a reconcile for the new files
    assert f"{CLIENT_ID}/evt/file/updated" in mqtt.subscriptions
    rounds = config_entry.runtime_data.media_sync.rounds

    assert (media / "iotopen" / "Dörrklocka.mp3").read_bytes() == b"ID3 bell"
    assert (media / "iotopen" / "outside.mp3").read_bytes() == b"ID3 sneaky"  # name only, inside the folder
    assert not (tmp_path / "outside.mp3").exists()
    listed = json.loads(_own_functions(lynx)["play"]["meta"]["ha.media_list"])
    assert listed == ["iotopen/Dörrklocka.mp3", "iotopen/outside.mp3", "own/beep.wav"]

    # no polling: nothing happens until IoT Open announces a change
    await _later(hass, 1800)
    assert config_entry.runtime_data.media_sync.rounds == rounds

    # deleted in IoT Open (which sends evt/file/updated): deleted here; a file someone else put there stays
    del stored["../../outside.mp3"]
    (media / "iotopen" / "mine.mp3").write_bytes(b"ID3 mine")
    snapshots = export_client.snapshot.await_count
    mqtt.push(f"{CLIENT_ID}/evt/file/updated", {})
    await _later(hass, 1805)  # debounce, then the reconcile for ha.media_list
    await _later(hass, 1810)
    assert config_entry.runtime_data.media_sync.rounds == rounds + 1
    assert export_client.snapshot.await_count == snapshots  # a file event does not reload the installation
    assert not (media / "iotopen" / "outside.mp3").exists()
    assert (media / "iotopen" / "mine.mp3").exists()
    listed = json.loads(_own_functions(lynx)["play"]["meta"]["ha.media_list"])
    assert listed == ["iotopen/Dörrklocka.mp3", "iotopen/mine.mp3", "own/beep.wav"]


async def test_sound_file_with_wrong_checksum_is_not_saved(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    tmp_path,
) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    export_client.files = AsyncMock(
        return_value=[File(id=1, name="bell.mp3", hash="0" * 64, mime="audio/mpeg", installation_id=IID)]
    )
    export_client.download_file = AsyncMock(return_value=b"something else")
    await _setup(hass, config_entry, mock_mqtt, sync_media=True)
    assert export_client.download_file.await_count == 1
    assert not (tmp_path / "iotopen" / "bell.mp3").exists()


async def test_sound_files_are_not_copied_by_default(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    tmp_path,
) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    export_client.files = AsyncMock(return_value=[])
    await _setup(hass, config_entry, mock_mqtt)
    export_client.files.assert_not_called()
    assert not (tmp_path / "iotopen").exists()


async def test_sound_files_sync_again_after_reconnect(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    tmp_path,
) -> None:
    """Edge was offline: when the broker connection is back, files changed meanwhile are fetched."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    export_client.files = AsyncMock(return_value=[])
    mqtt = await _setup(hass, config_entry, mock_mqtt, sync_media=True)
    await _later(hass, 5)
    calls = export_client.files.await_count
    content = b"ID3 new"
    export_client.files.return_value = [
        File(id=1, name="new.mp3", hash=hashlib.sha256(content).hexdigest(), mime="audio/mpeg", installation_id=IID)
    ]
    export_client.download_file = AsyncMock(return_value=content)
    mqtt.reconnect()
    await _later(hass, 10)
    assert export_client.files.await_count == calls + 1
    assert (tmp_path / "iotopen" / "new.mp3").read_bytes() == content


def _player_on_device(hass: HomeAssistant, label_id: str, features: int) -> str:
    """A labelled player that belongs to a Home Assistant device; returns the device id."""
    other = MockConfigEntry(domain="sonos")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("sonos", "speaker")}, name="Speaker"
    )
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create(
        "media_player",
        "sonos",
        "player-1",
        suggested_object_id="living_room",
        supported_features=features,
        device_id=device.id,
    )
    ent_reg.async_update_entity(entry.entity_id, labels={label_id})
    return device.id


def _own_device(lynx: LynxData) -> dict[str, Any]:
    (device,) = [d for d in lynx.devices[IID] if d["meta"].get("ha.device_id")]
    return device


async def test_device_with_play_function_is_of_type_audio(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player_on_device(hass, _label(hass), FEATURES | 512)
    hass.states.async_set(PLAYER, "idle", {**PLAYING, "supported_features": FEATURES | 512})
    await _setup(hass, config_entry, mock_mqtt)

    assert "play" in _own_functions(lynx)
    assert _own_device(lynx)["type"] == "audio"

    # the player can no longer play media: no Play function, back to the ordinary type
    er.async_get(hass).async_update_entity(PLAYER, supported_features=FEATURES)
    hass.states.async_set(PLAYER, "idle", {**PLAYING, "supported_features": FEATURES})
    hub = config_entry.runtime_data
    hub.exporter.schedule_reconcile(0)
    await _later(hass, 1)
    assert "play" not in _own_functions(lynx)
    assert _own_device(lynx)["type"] == "HomeAssistant"


async def test_device_without_play_function_keeps_its_type(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player_on_device(hass, _label(hass), FEATURES)
    hass.states.async_set(PLAYER, "playing", PLAYING)
    await _setup(hass, config_entry, mock_mqtt)
    assert _own_device(lynx)["type"] == "HomeAssistant"
    assert not any(c.kwargs.get("type_") for c in export_client.update_device.call_args_list)


async def test_device_type_set_in_iot_open_is_kept(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _player_on_device(hass, _label(hass), FEATURES | 512)
    hass.states.async_set(PLAYER, "idle", {**PLAYING, "supported_features": FEATURES | 512})
    await _setup(hass, config_entry, mock_mqtt)

    _own_device(lynx)["type"] = "speaker"  # changed by hand in IoT Open
    config_entry.runtime_data.exporter.schedule_reconcile(0)
    await _later(hass, 1)
    assert _own_device(lynx)["type"] == "speaker"


def _labelled(hass: HomeAssistant, label_id: str, domain: str, object_id: str) -> str:
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create(domain, "demo", object_id, suggested_object_id=object_id)
    ent_reg.async_update_entity(entry.entity_id, labels={label_id})
    return entry.entity_id


def _server_error_for(export_client: MagicMock, entity_id: str) -> Any:
    """Make creating the function of ``entity_id`` fail with HTTP 500; returns the original side effect."""
    original = export_client.create_function.side_effect

    def create(iid: int, type_: str, meta: dict[str, str], protected_meta: Any = None) -> Any:
        if meta.get("ha.entity_id") == entity_id:
            raise IoTOpenResponseError(500, "Internal Server Error", None, f"POST /api/v2/functionx/{iid}")
        return original(iid, type_, meta, protected_meta)

    export_client.create_function.side_effect = create
    return original


async def test_one_failing_function_does_not_stop_the_others(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    """A server error for one entity skips that entity; the rest is mirrored and sends values."""
    label_id = _label(hass)
    bad = _labelled(hass, label_id, "switch", "bad")
    good = _labelled(hass, label_id, "switch", "good")
    hass.states.async_set(bad, "off")
    hass.states.async_set(good, "off")
    original = _server_error_for(export_client, bad)
    mqtt = await _setup(hass, config_entry, mock_mqtt)

    mirrored = {f["meta"].get("ha.entity_id") for f in lynx.functions[IID]}
    assert good in mirrored and bad not in mirrored
    exporter = config_entry.runtime_data.exporter
    assert "(POST /api/v2/functionx/1001)" in exporter.failures[bad]
    assert exporter.last_error.startswith("1 object(s) not synced")

    hass.states.async_set(good, "on")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [p["value"] for t, p in mqtt.published if t == f"{CLIENT_ID}/obj/ha/switch/good"][-1] == 1

    # the server recovers: the next retry creates the skipped function
    export_client.create_function.side_effect = original
    await _later(hass, 61)
    assert bad in {f["meta"].get("ha.entity_id") for f in lynx.functions[IID]}
    assert exporter.failures == {} and exporter.last_error is None


async def test_values_flow_from_the_cache_when_the_sync_fails(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    freezer: Any,
) -> None:
    """After a restart, values of what was mirrored before are sent even if IoT Open answers with errors."""
    lamp = _labelled(hass, _label(hass), "switch", "lamp")
    hass.states.async_set(lamp, "off")
    await _setup(hass, config_entry, mock_mqtt)  # a good sync saves what is mirrored

    export_client.functions.side_effect = IoTOpenResponseError(
        500, "Internal Server Error", None, "GET /api/v2/functionx/1001"
    )
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    mqtt = mock_mqtt.instances[-1]
    exporter = config_entry.runtime_data.exporter
    assert exporter.last_error.startswith("HTTP 500")
    assert f"{CLIENT_ID}/set/obj/ha/switch/lamp" in mqtt.subscriptions

    hass.states.async_set(lamp, "on")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [p["value"] for t, p in mqtt.published if t == f"{CLIENT_ID}/obj/ha/switch/lamp"][-1] == 1

    # no repair at first; one after 15 minutes of failing; gone once a sync works again
    issue_id = f"export_failing_{config_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    for _ in range(17):
        freezer.tick(timedelta(seconds=61))
        await _later(hass, 0)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and "GET /api/v2/functionx/1001" in issue.translation_placeholders["error"]
    export_client.functions.side_effect = lambda iid, **_: []
    freezer.tick(timedelta(seconds=61))
    await _later(hass, 0)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_dimming_light_sends_the_level_it_ends_at(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
) -> None:
    light = _labelled(hass, _label(hass), "light", "living")
    attrs = {"supported_color_modes": ["brightness"], "brightness": 25}
    hass.states.async_set(light, "on", attrs)
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    level_topic = f"{CLIENT_ID}/obj/ha/light/living"
    onoff_topic = f"{level_topic}/onoff"
    before = len(mqtt.published)

    for brightness in range(40, 240, 20):  # a fade: ten steps within a second
        hass.states.async_set(light, "on", {**attrs, "brightness": brightness})
        await hass.async_block_till_done()
    new = mqtt.published[before:]
    assert not [p for t, p in new if t in (level_topic, onoff_topic)]  # still on: nothing new yet

    await _later(hass, 2)
    new = mqtt.published[before:]
    assert [p["value"] for t, p in new if t == level_topic] == [86]  # 220/255
    assert not [p for t, p in new if t == onoff_topic]

    hass.states.async_set(light, "off", {"supported_color_modes": ["brightness"]})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [p["value"] for t, p in mqtt.published[before:] if t == onoff_topic] == [0]


TRACKER = "device_tracker.phone"
HERE = {"source_type": "gps", "latitude": 57.708870, "longitude": 11.974560, "gps_accuracy": 12}


def _tracker_functions(lynx: LynxData) -> dict[str, dict[str, Any]]:
    return {f["meta"].get("ha.part", ""): f for f in lynx.functions[IID] if f["meta"].get("ha.entity_id") == TRACKER}


def _positions(mqtt: FakeMqtt) -> list[tuple[Any, Any]]:
    """(latitude, longitude) pairs sent, matched by timestamp."""
    lat = {p["timestamp"]: p["value"] for t, p in mqtt.published if t.endswith("/device_tracker/phone/latitude")}
    lon = {p["timestamp"]: p["value"] for t, p in mqtt.published if t.endswith("/device_tracker/phone/longitude")}
    assert lat.keys() == lon.keys()  # always sent together, with the same timestamp
    return [(lat[ts], lon[ts]) for ts in sorted(lat)]


async def test_device_tracker_position(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    """A GPS tracker becomes zone + latitude + longitude, the types a map widget draws a track from."""
    _labelled(hass, _label(hass), "device_tracker", "phone")
    hass.states.async_set(TRACKER, "home", HERE)
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    functions = _tracker_functions(lynx)
    assert {p: f["type"] for p, f in functions.items()} == {"zone": "text", "latitude": "latitude", "longitude": "longitude"}
    assert _positions(mqtt) == [(57.70887, 11.97456)]

    # a few metres: not sent
    hass.states.async_set(TRACKER, "home", {**HERE, "latitude": 57.708900})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_positions(mqtt)) == 1
    # an imprecise fix: not sent
    hass.states.async_set(TRACKER, "not_home", {**HERE, "latitude": 57.75, "gps_accuracy": 2000})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_positions(mqtt)) == 1
    zone = [p["value"] for t, p in mqtt.published if t.endswith("/device_tracker/phone/zone")]
    assert zone == ["home", "not_home"]
    # about 1 km away: sent
    hass.states.async_set(TRACKER, "not_home", {**HERE, "latitude": 57.717870})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _positions(mqtt)[-1] == (57.71787, 11.97456)
    # standing still: sent again after 15 minutes
    later = time.time() + 16 * 60
    hass.states.async_set(TRACKER, "not_home", {**HERE, "latitude": 57.717871}, timestamp=later)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_positions(mqtt)) == 3

    # a report without coordinates does not delete the position functions (their history would be lost)
    hass.states.async_set(TRACKER, "home", {"source_type": "gps"})
    config_entry.runtime_data.exporter.schedule_reconcile(0)
    await _later(hass, 1)
    assert set(_tracker_functions(lynx)) == {"zone", "latitude", "longitude"}


async def test_device_tracker_gets_position_functions_when_coordinates_arrive(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    export_client: MagicMock,
    mock_mqtt: type[FakeMqtt],
    lynx: LynxData,
) -> None:
    _labelled(hass, _label(hass), "device_tracker", "phone")
    hass.states.async_set(TRACKER, "home", {"source_type": "gps"})
    mqtt = await _setup(hass, config_entry, mock_mqtt)
    assert set(_tracker_functions(lynx)) == {"zone"}

    hass.states.async_set(TRACKER, "home", HERE)
    await _later(hass, 5)
    assert set(_tracker_functions(lynx)) == {"zone", "latitude", "longitude"}
    assert _positions(mqtt) == [(57.70887, 11.97456)]

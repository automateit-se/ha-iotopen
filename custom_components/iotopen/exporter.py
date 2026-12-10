"""Mirror Home Assistant into an IoT Open installation.

* Which entities: every entity carrying the HA label (default "IoT Open"), plus all entities of
  devices carrying that label. Entities from this integration are never exported (no loops).
* Structure: HA device -> IoT Open device, HA entity -> IoT Open function(s) (see export_mapping;
  a media player becomes several functions on one device).
  Objects we own are marked with ``ha.source`` = HA instance id and reconciled (create / update /
  delete) whenever labels, entities or devices change, on start and on IoT Open structure events.
* Values: every state change is published to ``<client_id>/obj/ha/<domain>/<object_id>``. Media player
  functions only publish when their value or msg changed, and volume is debounced.
* Control: ``<client_id>/set/obj/ha/...`` calls the matching HA service.
* Transport: values and commands go over IoT Open's cloud MQTT (default), or with ``local`` over
  Home Assistant's MQTT integration connected to the edge client's broker. The edge client's bridge
  carries ``obj/#`` up and ``set/#`` down, so mirroring keeps working on the LAN without internet.
  Structure (devices/functions) always uses the REST API.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    label_registry as lr,
)
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, EXPORT_TRANSPORT_CLOUD, EXPORT_TRANSPORT_LOCAL
from .media_files import media_list_meta, scan_media
from .export_mapping import (
    CLIMATE,
    DEVICE_TRACKER,
    MEDIA_PLAYER,
    META_ENTITY_ID,
    META_HA_DEVICE_ID,
    META_PART,
    ONOFF_SUFFIX,
    PART_PLAY,
    PART_SOURCE,
    POSITION_PARTS,
    PART_VOLUME,
    PRESS_DOMAINS,
    FunctionSpec,
    command_service,
    desired_device_meta,
    desired_update,
    device_meta,
    entity_for_topic,
    export_value,
    dimmer_command,
    dimmer_level,
    function_specs,
    is_own,
    is_exportable,
    entity_parts,
    has_parts,
    is_parts_active,
    match_source,
    part_command,
    part_value,
    position_due,
    meta_differs,
    press_value,
    topic_suffix,
    tracker_position,
)
from .pyiotopen import (
    Device,
    Function,
    Installation,
    IoTOpenAuthError,
    IoTOpenConnectionError,
    IoTOpenError,
    IoTOpenForbiddenError,
    StructureEvent,
    ValueUpdate,
    decode_payload,
    full_topic,
    parse_message,
    structure_topics,
)

if TYPE_CHECKING:
    from .hub import IoTOpenHub

_LOGGER = logging.getLogger(__name__)

RECONCILE_DEBOUNCE = 2.0
LEVEL_DEBOUNCE = 1.0  # a dragged volume slider or a dimming light publishes only its last value
VOLUME_DEBOUNCE = LEVEL_DEBOUNCE
MEDIA_SCAN_INTERVAL = timedelta(minutes=5)  # files added in HA's media browser show up in ha.media_list
LABEL_ICON = "iotopen:badge"  # served by frontend/iotopen-icons.js
LABEL_COLOR = "indigo"  # closest HA palette colour to IoT Open's #0d3e53
LABEL_DESCRIPTION = "Speglas till IoT Open / Mirrored to IoT Open"
DEVICE_TYPE = "HomeAssistant"
# a device whose media player has a Play function: Edge Apps find the installation's speakers by this type
DEVICE_TYPE_AUDIO = "audio"
ISSUE_EXPORT_FORBIDDEN = "export_forbidden"
ISSUE_EXPORT_FAILING = "export_failing"
FAILING_ISSUE_AFTER = timedelta(minutes=15)  # a sync failing this long shows up in Repairs
RETRY_DELAY = 60.0
LOCAL_COMMAND_TOPIC = "set/obj/ha/#"  # bare: the edge client's broker has no client id prefix
LOCAL_QOS = 1  # the edge client's bridge forwards obj/# and set/# with QoS 1
CACHE_VERSION = 1


def _cache_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """What was mirrored last, so a start without IoT Open can mirror over the local broker."""
    return Store(hass, CACHE_VERSION, f"{DOMAIN}.export_{entry_id}")


async def async_load_cache(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    """The saved export (installation and functions), or None."""
    data = await _cache_store(hass, entry_id).async_load()
    if not isinstance(data, dict) or not isinstance(data.get("installation"), dict):
        return None
    return data


async def async_remove_cache(hass: HomeAssistant, entry_id: str) -> None:
    await _cache_store(hass, entry_id).async_remove()


class IoTOpenExporter:
    """Keeps one IoT Open installation in sync with labelled HA entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        hub: IoTOpenHub,
        installation: Installation,
        label_name: str,
        allow_control: bool,
        include_categorized: bool = False,
        transport: str = EXPORT_TRANSPORT_CLOUD,
    ) -> None:
        self.hass = hass
        self.hub = hub
        self.installation = installation
        self.label_name = label_name
        self.allow_control = allow_control
        # also mirror diagnostic/config entities of labelled devices (a label on the entity always counts)
        self.include_categorized = include_categorized
        self.transport = transport
        self.exported: dict[str, list[FunctionSpec]] = {}
        self._last_sent: dict[str, tuple[Any, str]] = {}  # topic -> (value, msg) for deduplicated parts
        self._last_position: dict[str, tuple[float, float, float]] = {}  # tracker -> (lat, lon, time) sent last
        self._volume_timers: dict[str, CALLBACK_TYPE] = {}
        self._lock = asyncio.Lock()
        self._timer: CALLBACK_TYPE | None = None
        self._state_unsub: CALLBACK_TYPE | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._task: asyncio.Task[Any] | None = None
        self._local_task: asyncio.Task[Any] | None = None
        self.last_error: str | None = None
        self.failures: dict[str, str] = {}  # object -> error, from the last sync
        self._failing_since: datetime | None = None
        self._warned: set[str] = set()  # failures already logged as warnings (repeats go to debug)
        self._media_files: list[str] = []  # audio files in HA's media folder, for ha.media_list
        self._media_list: str | None = None

    @property
    def client_id(self) -> int:
        return self.installation.client_id

    @property
    def local(self) -> bool:
        """Values and commands go over Home Assistant's MQTT integration (the edge client's broker)."""
        return self.transport == EXPORT_TRANSPORT_LOCAL

    @property
    def connected(self) -> bool:
        """Whether values can be published right now."""
        if self.local:
            from homeassistant.components import mqtt  # noqa: PLC0415 - only needed in local mode

            return mqtt.is_connected(self.hass)
        return bool(self.hub.mqtt.connected)

    # ------------------------------------------------------------------ lifecycle
    async def async_start(self) -> None:
        """Ensure the label exists, listen for changes and do the first sync."""
        self._ensure_label()
        bus = self.hass.bus
        for event_type in (
            er.EVENT_ENTITY_REGISTRY_UPDATED,
            dr.EVENT_DEVICE_REGISTRY_UPDATED,
            lr.EVENT_LABEL_REGISTRY_UPDATED,
        ):
            self._unsubs.append(bus.async_listen(event_type, self._on_registry_event))
        self._unsubs.append(self.hub.add_message_hook(self._on_broker_message))
        if self.local:
            self._local_task = self.hub.entry.async_create_background_task(
                self.hass, self._async_start_local(), "iotopen export local mqtt"
            )
        else:
            self._unsubs.append(self.hub.add_connect_listener(self._publish_all))
        self._unsubs.append(async_track_time_interval(self.hass, self._on_media_scan, MEDIA_SCAN_INTERVAL))
        self.hub.extra_topics.update(structure_topics(self.client_id))
        # mirror what was mirrored last right away: the functions exist in IoT Open already, so values flow
        # even when the first sync fails (IoT Open unreachable or answering with errors)
        cache = await async_load_cache(self.hass, self.hub.entry.entry_id)
        if cache and (cache.get("installation") or {}).get("id") == self.installation.id:
            self.exported = self._exported_from_cache(cache)
            self._track_states()
            await self._async_update_subscriptions()
            if not self.local and self.connected:
                self._publish_all()
        # the first sync talks to IoT Open for every exported entity: never block HA start-up with it
        self._task = self.hub.entry.async_create_background_task(
            self.hass, self.async_reconcile(), "iotopen export initial sync"
        )

    async def _async_start_local(self) -> None:
        """Listen for commands on the local broker and publish everything on every (re)connect."""
        from homeassistant.components import mqtt  # noqa: PLC0415 - only needed in local mode

        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            self.last_error = "mqtt_unavailable"
            _LOGGER.warning(
                "IoT Open mirroring is set to the local broker, but Home Assistant's MQTT integration "
                "is not available: no values are sent until it is"
            )
            return

        @callback
        def _on_connection(connected: bool) -> None:
            if connected:
                self._publish_all()

        self._unsubs.append(mqtt.async_subscribe_connection_status(self.hass, _on_connection))
        self._unsubs.append(
            await mqtt.async_subscribe(self.hass, LOCAL_COMMAND_TOPIC, self._on_local_message, LOCAL_QOS)
        )
        if mqtt.is_connected(self.hass):
            self._publish_all()

    @callback
    def _ensure_label(self) -> None:
        """Create the label, or fill in icon/colour/description the user has not set."""
        labels = lr.async_get(self.hass)
        label = labels.async_get_label_by_name(self.label_name)
        if label is None:
            labels.async_create(
                self.label_name, icon=LABEL_ICON, color=LABEL_COLOR, description=LABEL_DESCRIPTION
            )
            return
        changes: dict[str, Any] = {}
        if not label.icon or label.icon in ("mdi:cloud-sync", "iotopen:logo"):  # upgrade our earlier default
            changes["icon"] = LABEL_ICON
        if not label.color:
            changes["color"] = LABEL_COLOR
        if not label.description:
            changes["description"] = LABEL_DESCRIPTION
        if changes:
            labels.async_update(label.label_id, **changes)

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._timer:
            self._timer()
            self._timer = None
        if self._state_unsub:
            self._state_unsub()
            self._state_unsub = None
        for cancel in self._volume_timers.values():
            cancel()
        self._volume_timers.clear()
        if self._task and not self._task.done():
            self._task.cancel()
        if self._local_task and not self._local_task.done():
            self._local_task.cancel()  # still waiting for HA's MQTT integration
        # mirroring stopped (unload, or another installation chosen): an old repair is no longer true
        self._clear_forbidden_issue()

    # ------------------------------------------------------------------ what to export
    def _label_id(self) -> str | None:
        label = lr.async_get(self.hass).async_get_label_by_name(self.label_name)
        return label.label_id if label else None

    def _wanted(self) -> dict[str, er.RegistryEntry | None]:
        """entity_id -> registry entry (None for entities without a registry entry)."""
        label_id = self._label_id()
        if label_id is None:
            return {}
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        wanted: dict[str, er.RegistryEntry | None] = {}
        for entry in er.async_entries_for_label(ent_reg, label_id):
            wanted[entry.entity_id] = entry
        for device in dr.async_entries_for_label(dev_reg, label_id):
            for entry in er.async_entries_for_device(ent_reg, device.id):
                if entry.hidden_by is None and (entry.entity_category is None or self.include_categorized):
                    wanted.setdefault(entry.entity_id, entry)
        return {
            eid: entry
            for eid, entry in wanted.items()
            if is_exportable(eid)
            and (entry is None or (entry.platform != DOMAIN and entry.disabled_by is None))
        }

    # ------------------------------------------------------------------ reconcile
    @callback
    def schedule_reconcile(self, delay: float = RECONCILE_DEBOUNCE) -> None:
        if self._timer:
            self._timer()

        @callback
        def _fire(_now: datetime) -> None:
            self._timer = None
            self._task = self.hub.entry.async_create_background_task(
                self.hass, self.async_reconcile(), "iotopen export reconcile"
            )

        self._timer = async_call_later(self.hass, delay, _fire)

    @callback
    def _on_registry_event(self, _event: Event) -> None:
        self.schedule_reconcile()

    async def async_reconcile(self) -> None:
        """Make the IoT Open installation match the labelled HA entities."""
        async with self._lock:
            try:
                await self._reconcile()
                self._clear_forbidden_issue()
                await self._async_save_cache()
                if self.failures:
                    first = next(iter(self.failures.items()))
                    self.last_error = f"{len(self.failures)} object(s) not synced, e.g. {first[0]}: {first[1]}"
                    self._note_failure(self.last_error)
                    self.schedule_reconcile(RETRY_DELAY)
                else:
                    self.last_error = None
                    self._clear_failure()
            except IoTOpenAuthError:
                self.last_error = "auth"
                self.hub._start_reauth()  # noqa: SLF001
            except IoTOpenForbiddenError as err:
                # the key works, but its user may not change devices/functions here: tell the user
                # in Repairs (a log line is easy to miss) and keep retrying until access is granted
                self.last_error = str(err)
                _LOGGER.warning("IoT Open export failed, retrying later: %s", err)
                self._raise_forbidden_issue()
                self.schedule_reconcile(RETRY_DELAY)
            except IoTOpenError as err:
                self.last_error = str(err)
                _LOGGER.warning("IoT Open export failed, retrying later: %s", err)
                self._note_failure(str(err))
                self.schedule_reconcile(RETRY_DELAY)

    async def _async_save_cache(self) -> None:
        """Save what is mirrored now, for a start without IoT Open (local broker only)."""
        inst = self.installation
        data = {
            "installation": {"id": inst.id, "client_id": inst.client_id, "name": inst.name},
            "exported": {
                entity_id: [{"type": s.type, "meta": dict(s.meta)} for s in specs]
                for entity_id, specs in self.exported.items()
            },
        }
        try:
            await _cache_store(self.hass, self.hub.entry.entry_id).async_save(data)
        except Exception as err:  # noqa: BLE001 - the cache is a convenience, never a reason to fail
            _LOGGER.debug("Could not save the IoT Open export cache: %s", err)

    async def async_start_offline(self, cache: dict[str, Any]) -> None:
        """Start without IoT Open: mirror the saved functions over the local broker.

        Nothing is created or changed in IoT Open (that needs its API): the hub reloads the integration when IoT Open
        can be reached again, and the normal start takes over.
        """
        self._ensure_label()
        self.exported = self._exported_from_cache(cache)
        self.last_error = "offline"
        self._track_states()
        if self.local:
            self._local_task = self.hub.entry.async_create_background_task(
                self.hass, self._async_start_local(), "iotopen export local mqtt (offline)"
            )

    @staticmethod
    def _exported_from_cache(cache: dict[str, Any]) -> dict[str, list[FunctionSpec]]:
        return {
            entity_id: [FunctionSpec(entity_id, str(f.get("type", "")), dict(f.get("meta") or {})) for f in fns]
            for entity_id, fns in (cache.get("exported") or {}).items()
            if isinstance(fns, list)
        }

    @property
    def _failing_issue_id(self) -> str:
        return f"{ISSUE_EXPORT_FAILING}_{self.hub.entry.entry_id}"

    @callback
    def _note_failure(self, error: str) -> None:
        """The sync failed (completely or for some objects): tell the user in Repairs once it lasts."""
        now = dt_util.utcnow()
        if self._failing_since is None:
            self._failing_since = now
            return
        if now - self._failing_since < FAILING_ISSUE_AFTER:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._failing_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_EXPORT_FAILING,
            translation_placeholders={
                "installation": self.installation.name,
                "since": dt_util.as_local(self._failing_since).strftime("%Y-%m-%d %H:%M"),
                "error": error[:300],
                "retry": str(int(RETRY_DELAY)),
            },
        )

    @callback
    def _clear_failure(self) -> None:
        self._failing_since = None
        self._warned.clear()
        ir.async_delete_issue(self.hass, DOMAIN, self._failing_issue_id)

    async def _isolated[T](self, what: str, call: Awaitable[T]) -> T | None:
        """Run one IoT Open call for one object; a server error skips that object instead of the whole sync.

        Authentication, permission and connection problems still abort the sync: they hit every object alike.
        """
        try:
            return await call
        except (IoTOpenAuthError, IoTOpenConnectionError, IoTOpenForbiddenError):
            raise
        except IoTOpenError as err:
            self.failures[what] = str(err)
            key = f"{what}|{err}"
            log = _LOGGER.debug if key in self._warned else _LOGGER.warning
            self._warned.add(key)
            log("IoT Open: could not sync %s, skipping it until the next try: %s", what, err)
            return None

    @property
    def _forbidden_issue_id(self) -> str:
        return f"{ISSUE_EXPORT_FORBIDDEN}_{self.hub.entry.entry_id}"

    @callback
    def _raise_forbidden_issue(self) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._forbidden_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_EXPORT_FORBIDDEN,
            translation_placeholders={
                "installation": self.installation.name,
                "installation_id": str(self.installation.id),
                "url": f"{self.hub.client.base_url}/installations/{self.installation.id}",
                "retry": str(int(RETRY_DELAY)),
            },
        )

    @callback
    def _clear_forbidden_issue(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._forbidden_issue_id)

    # ------------------------------------------------------------------ sound files (ha.media_list)
    async def async_refresh_media(self) -> bool:
        """Re-read the audio files in HA's media folder; True when the list changed."""
        root = self.hass.config.media_dirs.get("local")
        files = await self.hass.async_add_executor_job(scan_media, root) if root else []
        if files == self._media_files:
            return False
        self._media_files = files
        self._media_list = media_list_meta(files)
        return True

    @callback
    def _on_media_scan(self, _now: datetime) -> None:
        async def _scan() -> None:
            if await self.async_refresh_media() and any(
                s.part for specs in self.exported.values() for s in specs
            ):
                self.schedule_reconcile()

        self.hub.entry.async_create_background_task(self.hass, _scan(), "iotopen media scan")

    async def _reconcile(self) -> None:
        self.failures = {}
        await self.async_refresh_media()
        client = self.hub.client
        iid = self.installation.id
        source_id = self.hub.source_id or ""
        source = self.hub.instance_name
        wanted = self._wanted()
        dev_reg = dr.async_get(self.hass)

        functions, devices = await asyncio.gather(client.functions(iid), client.devices(iid))
        own_fns: dict[tuple[str, str], list[Function]] = {}  # (entity_id, part) -> functions
        for fn in functions:
            if is_own(fn.get_meta, source_id) and fn.get_meta(META_ENTITY_ID):
                key = (fn.get_meta(META_ENTITY_ID) or "", fn.get_meta(META_PART) or "")
                own_fns.setdefault(key, []).append(fn)
        own_devs: dict[str, list[Device]] = {}
        for dev in devices:
            if is_own(dev.get_meta, source_id) and dev.get_meta(META_HA_DEVICE_ID):
                own_devs.setdefault(dev.get_meta(META_HA_DEVICE_ID) or "", []).append(dev)

        # ---- devices
        needed_devices = {e.device_id for e in wanted.values() if e is not None and e.device_id}
        device_map: dict[str, int] = {}
        device_objs: dict[int, Device] = {}
        for ha_device_id in needed_devices:
            ha_device = dev_reg.async_get(ha_device_id)
            if ha_device is None:
                continue
            meta = device_meta(
                ha_device.name_by_user or ha_device.name or ha_device_id,
                ha_device.manufacturer,
                ha_device.model,
                ha_device_id,
                source,
                source_id,
            )
            what = f"device {meta['name']}"
            existing = own_devs.pop(ha_device_id, [])
            if existing:
                keep, *dupes = existing
                for dupe in dupes:
                    await self._isolated(what, client.delete_device(iid, dupe.id))
                wanted_dev = desired_device_meta(keep.meta, meta)
                if meta_differs(keep.meta, wanted_dev):
                    updated = await self._isolated(what, client.update_device(keep, meta={**keep.meta, **wanted_dev}))
                    keep = updated or keep
                device_map[ha_device_id] = keep.id
                device_objs[keep.id] = keep
            else:
                created = await self._isolated(what, client.create_device(iid, DEVICE_TYPE, meta))
                if created is None:
                    continue  # its functions are created without a device for now, and moved once it exists
                device_map[ha_device_id] = created.id
                device_objs[created.id] = created
                _LOGGER.info("IoT Open: created device %s for %s", created.id, meta["name"])

        # ---- functions
        exported: dict[str, list[FunctionSpec]] = {}
        for entity_id, entry in wanted.items():
            state = self.hass.states.get(entity_id)
            name = (state.name if state else None) or (entry.name or entry.original_name if entry else None) or entity_id
            attrs = dict(state.attributes) if state else {}
            if entry is not None and "device_class" not in attrs and (entry.device_class or entry.original_device_class):
                attrs["device_class"] = entry.device_class or entry.original_device_class
            if entity_id.split(".", 1)[0] == CLIMATE:
                attrs.setdefault("temperature_unit", self.hass.config.units.temperature_unit)
            keep_parts: set[str] = set()
            if has_parts(entity_id) and (
                entity_id.split(".", 1)[0] == DEVICE_TRACKER
                or not is_parts_active(entity_id, state.state if state else None)
            ):
                # off or unavailable players (and unavailable thermostats) may report fewer features or
                # attributes, and a tracker may report a zone without coordinates: only add functions, never
                # delete (that would lose their history)
                keep_parts = {part for eid, part in own_fns if eid == entity_id and part}
                if entry is not None and "supported_features" not in attrs:
                    attrs["supported_features"] = entry.supported_features
            specs = function_specs(
                entity_id,
                str(name),
                attrs,
                source,
                source_id=source_id,
                allow_control=self.allow_control,
                iot_device_id=device_map.get(entry.device_id) if entry and entry.device_id else None,
                language=self.hass.config.language,
                keep_parts=keep_parts,
                media_list=self._media_list,
            )
            for spec in specs:
                # a failing function is skipped (and retried); its values are still published, which is
                # harmless when it does not exist yet
                await self._isolated(spec.key, self._sync_function(own_fns.pop((entity_id, spec.part), []), spec))
            exported[entity_id] = specs

        # ---- device type: "audio" for a device with a Play function. A type set by hand in IoT Open is left alone.
        audio_devices = {
            device_map.get(wanted[eid].device_id)
            for eid, specs in exported.items()
            if any(s.part == PART_PLAY for s in specs) and wanted.get(eid) is not None and wanted[eid].device_id
        }
        for dev_id, dev in device_objs.items():
            want_type = DEVICE_TYPE_AUDIO if dev_id in audio_devices else DEVICE_TYPE
            if dev.type in (DEVICE_TYPE, DEVICE_TYPE_AUDIO) and dev.type != want_type:
                if await self._isolated(f"device {dev_id}", client.update_device(dev, type_=want_type)):
                    _LOGGER.info("IoT Open: device %s is now of type %s", dev_id, want_type)

        # ---- remove what is no longer labelled (or no longer supported by a media player)
        for (entity_id, part), fns in own_fns.items():
            for fn in fns:
                await self._isolated(f"function {fn.id}", client.delete_function(iid, fn.id))
                if f"function {fn.id}" in self.failures:
                    continue
                _LOGGER.info(
                    "IoT Open: deleted function %s (%s%s no longer exported)",
                    fn.id,
                    entity_id,
                    f" {part}" if part else "",
                )
        for devs in own_devs.values():
            for dev in devs:
                await self._isolated(f"device {dev.id}", client.delete_device(iid, dev.id))

        before = {s.key for specs in self.exported.values() for s in specs}
        newly = {s.entity_id for specs in exported.values() for s in specs if s.key not in before}
        self.exported = exported
        self._track_states()
        await self._async_update_subscriptions()
        for entity_id in newly:
            self._publish(entity_id, self.hass.states.get(entity_id), force=True)

    async def _async_update_subscriptions(self) -> None:
        """Subscribe to the command topics of what is exported (cloud) and the structure events."""
        self.hub.extra_topics = {
            t for t in self.hub.extra_topics if not t.startswith(f"{self.client_id}/set/obj/ha/")
        }
        if not self.local:  # locally one wildcard subscription on the edge broker covers all commands
            self.hub.extra_topics |= {
                full_topic(self.client_id, t)
                for specs in self.exported.values()
                for s in specs
                for t in (s.topic_write, s.meta.get("topic_write_onoff"))
                if t
            }
        self.hub.extra_topics.update(structure_topics(self.client_id))
        await self.hub.async_update_subscriptions()

    async def _sync_function(self, existing: list[Function], spec: FunctionSpec) -> None:
        """Create the function, or update the one we own (and drop duplicates)."""
        client = self.hub.client
        iid = self.installation.id
        if not existing:
            created = await client.create_function(iid, spec.type, spec.meta)
            _LOGGER.info("IoT Open: created function %s for %s", created.id, spec.key)
            return
        keep, *dupes = existing
        for dupe in dupes:
            await client.delete_function(iid, dupe.id)
        # IoT Open is master for the type and presentation keys (name, visible, unit, text_*):
        # manual edits in IoT Open are not reverted here (see desired_update)
        type_, wanted_meta, removed = desired_update(keep.meta, keep.type, spec)
        if removed or keep.type != type_ or meta_differs(keep.meta, wanted_meta):
            merged = {k: v for k, v in keep.meta.items() if k not in removed}
            merged.update(wanted_meta)
            await client.update_function(keep, type_=type_, meta=merged)

    # ------------------------------------------------------------------ values HA -> IoT Open
    @callback
    def _track_states(self) -> None:
        if self._state_unsub:
            self._state_unsub()
            self._state_unsub = None
        if self.exported:
            self._state_unsub = async_track_state_change_event(
                self.hass, list(self.exported), self._on_state_changed
            )

    @callback
    def _on_state_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        new_state = event.data["new_state"]
        if (
            entity_id.split(".", 1)[0] == DEVICE_TRACKER
            and new_state is not None
            and not set(entity_parts(entity_id, dict(new_state.attributes)))
            <= {s.part for s in self.exported.get(entity_id, [])}
        ):
            self.schedule_reconcile()  # the tracker started reporting coordinates
        elif (
            has_parts(entity_id)
            and new_state is not None
            and is_parts_active(entity_id, new_state.state)
            and "supported_features" in new_state.attributes
            and set(entity_parts(entity_id, dict(new_state.attributes))) != {s.part for s in self.exported.get(entity_id, [])}
        ):
            self.schedule_reconcile()  # the player or thermostat gained or lost features
        self._publish(entity_id, new_state)

    @callback
    def _publish_all(self) -> None:
        for entity_id in self.exported:
            self._publish(entity_id, self.hass.states.get(entity_id), force=True)

    @callback
    def _publish(self, entity_id: str, state: State | None, *, force: bool = False) -> None:
        """Publish the state of every function of ``entity_id``.

        ``force`` (after a (re)connect or for new functions) skips deduplication and debouncing.
        """
        specs = self.exported.get(entity_id)
        if not specs or state is None or not self.connected:
            return
        timestamp = state.last_updated.timestamp()
        domain = entity_id.split(".", 1)[0]
        attrs = dict(state.attributes)
        position_due_now = domain == DEVICE_TRACKER and self._position_due(entity_id, attrs, timestamp, force)
        for spec in specs:
            if spec.part in POSITION_PARTS and domain == DEVICE_TRACKER:
                # latitude and longitude go together, with the same timestamp, so a map pairs them
                converted = part_value(entity_id, spec.part, state.state, attrs)
                if position_due_now and converted is not None:
                    self._send(spec.topic_read, converted, timestamp)
                continue
            if spec.part:
                converted = part_value(entity_id, spec.part, state.state, attrs)
                if converted is None:
                    continue
                topic = spec.topic_read
                if domain == MEDIA_PLAYER and spec.part == PART_VOLUME and not force:
                    self._debounce_level(topic, converted, timestamp)
                    continue
                if not force and self._last_sent.get(topic) == converted:
                    continue  # attribute updates (position, artwork ...) must not fill the history
                if cancel := self._volume_timers.pop(topic, None):
                    cancel()
                self._send(topic, converted, timestamp)
                continue
            if domain in PRESS_DOMAINS:
                # a press is an event: never re-sent on (re)connect, and a restored press time is skipped
                pressed = None if force else press_value(state.state, dt_util.utcnow())
                if pressed is not None:
                    self._send(spec.topic_read, pressed, timestamp)
                continue
            onoff_topic = spec.meta.get("topic_read_onoff")
            if onoff_topic:  # dimmer: level on topic_read, 1/0 on topic_read_onoff
                # a light dims in many small steps: send the level it ends at, and on/off only when it changes
                level = dimmer_level(state.state, attrs)
                if level is not None:
                    if force:
                        if cancel := self._volume_timers.pop(spec.topic_read, None):
                            cancel()
                        self._send(spec.topic_read, (level, ""), timestamp)
                    else:
                        self._debounce_level(spec.topic_read, (level, ""), timestamp)
                converted = export_value(domain, state.state)
                if converted is not None and (force or self._last_sent.get(onoff_topic) != converted):
                    self._send(onoff_topic, converted, timestamp)
            else:
                converted = export_value(domain, state.state)
                if converted is not None:
                    self._send(spec.topic_read, converted, timestamp)

    def _position_due(self, entity_id: str, attrs: dict[str, Any], timestamp: float, force: bool) -> bool:
        """Whether the tracker's position is sent now (and remember it when it is)."""
        position = tracker_position(attrs)
        if position is None:
            return False
        lat, lon, _ = position
        if not force and not position_due(self._last_position.get(entity_id), lat, lon, timestamp):
            return False
        self._last_position[entity_id] = (lat, lon, timestamp)
        return True

    @callback
    def _debounce_level(self, topic: str, converted: tuple[Any, str], timestamp: float) -> None:
        """Publish a volume or light level ``LEVEL_DEBOUNCE`` s after the last change (the last value wins)."""
        cancel = self._volume_timers.pop(topic, None)
        if cancel is None and self._last_sent.get(topic) == converted:
            return  # unchanged and nothing pending
        if cancel:
            cancel()

        @callback
        def _fire(_now: datetime) -> None:
            self._volume_timers.pop(topic, None)
            if self.connected and self._last_sent.get(topic) != converted:
                self._send(topic, converted, timestamp)

        self._volume_timers[topic] = async_call_later(self.hass, LEVEL_DEBOUNCE, _fire)

    @callback
    def _send(self, topic: str, converted: tuple[Any, str], timestamp: float) -> None:
        self._last_sent[topic] = converted
        value, msg = converted
        payload = {"value": value, "timestamp": timestamp, "msg": msg}
        self.hub.entry.async_create_background_task(
            self.hass, self._async_publish(topic, payload), f"iotopen publish {topic}"
        )

    async def _async_publish(self, topic: str, payload: dict[str, Any]) -> None:
        """Publish a bare ``obj/...`` topic: with the client id prefix in the cloud, as is locally."""
        try:
            if self.local:
                from homeassistant.components import mqtt  # noqa: PLC0415 - only needed in local mode

                await mqtt.async_publish(
                    self.hass, topic, json.dumps(payload, separators=(",", ":")), qos=LOCAL_QOS
                )
            else:
                await self.hub.mqtt.publish(full_topic(self.client_id, topic), payload)
        except Exception as err:  # noqa: BLE001 - a lost value must never break the integration
            _LOGGER.debug("Publish to %s failed: %s", topic, err)

    # ------------------------------------------------------------------ commands IoT Open -> HA
    @callback
    def _on_broker_message(self, client_id: int, event: ValueUpdate | StructureEvent) -> bool:
        if client_id != self.client_id:
            return False
        if isinstance(event, StructureEvent):
            if event.kind == "file":
                return False  # stored files are the media sync's business
            self.schedule_reconcile(5)  # someone may have edited/deleted our objects
            return False  # the import side also wants it
        if not event.topic.startswith("set/obj/ha/"):
            return False
        if not self.local:  # locally, commands arrive once, from the edge broker
            self._handle_command(event)
        return True

    @callback
    def _on_local_message(self, msg: Any) -> None:
        """A command on the edge client's broker (from the local dashboard, or bridged from IoT Open)."""
        event = parse_message(f"{self.client_id}/{msg.topic}", decode_payload(msg.payload))
        if isinstance(event, ValueUpdate) and event.topic.startswith("set/obj/ha/"):
            self._handle_command(event)

    @callback
    def _handle_command(self, event: ValueUpdate) -> None:
        entity_id = entity_for_topic(event.topic)
        suffix = topic_suffix(event.topic)
        part = "" if suffix == ONOFF_SUFFIX else suffix
        spec = next((s for s in self.exported.get(entity_id or "", []) if s.part == part), None)
        if entity_id is None or spec is None or spec.topic_write is None:
            return
        if spec.part == PART_SOURCE and isinstance(event.value, str) and (state := self.hass.states.get(entity_id)):
            call = part_command(entity_id, spec.part, match_source(event.value.strip(), state.attributes.get("source_list") or []))
        elif spec.part:
            call = part_command(entity_id, spec.part, event.value)
        elif spec.meta.get("topic_read_onoff") and suffix != ONOFF_SUFFIX:
            call = dimmer_command(event.value)  # level 0-100
        else:
            call = command_service(entity_id.split(".", 1)[0], event.value)
        if call is None:
            _LOGGER.warning("IoT Open: unsupported command %r for %s", event.value, entity_id)
            return
        domain, service, data = call
        _LOGGER.debug("IoT Open command: %s.%s %s %s", domain, service, entity_id, data)
        self.hub.entry.async_create_background_task(
            self.hass, self._async_call(domain, service, entity_id, data), f"iotopen command {entity_id}"
        )

    async def _async_call(self, domain: str, service: str, entity_id: str, data: dict[str, Any]) -> None:
        try:
            await self.hass.services.async_call(domain, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True)
        except Exception as err:  # noqa: BLE001 - a bad command must never break the integration
            _LOGGER.warning("IoT Open command %s.%s for %s failed: %s", domain, service, entity_id, err)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "installation_id": self.installation.id,
            "label": self.label_name,
            "allow_control": self.allow_control,
            "include_categorized": self.include_categorized,
            "failures": dict(self.failures),
            "media_files": len(self._media_files),
            "transport": self.transport,
            "exported": {
                s.key: {"type": s.type, "meta": s.meta} for specs in self.exported.values() for s in specs
            },
            "last_error": self.last_error,
        }

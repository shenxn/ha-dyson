"""Support for Dyson devices."""

import asyncio
from datetime import timedelta
import logging
from typing import List, Optional

from libdyson import (
    Dyson360Eye,
    Dyson360Heurist,
    DysonPureHotCool,
    DysonPureHotCoolLink,
    DysonPureHumidifyCool,
    DysonPurifierHumidifyCoolFormaldehyde,
    MessageType,
    get_device,
)
from libdyson.discovery import DysonDiscovery
from libdyson.dyson_device import DysonDevice
from libdyson.exceptions import DysonException

from homeassistant.components.zeroconf import async_get_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .connection import DiscoveredConnection, ReconnectRefresh
from .const import (
    CONF_CREDENTIAL,
    CONF_DEVICE_TYPE,
    CONF_SERIAL,
    DATA_CONNECTIONS,
    DATA_COORDINATORS,
    DATA_DEVICES,
    DATA_DISCOVERY,
    DATA_RECONNECT_REFRESH,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

ENVIRONMENTAL_DATA_UPDATE_INTERVAL = timedelta(seconds=30)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up Dyson integration."""
    hass.data[DOMAIN] = {
        DATA_DEVICES: {},
        DATA_COORDINATORS: {},
        DATA_CONNECTIONS: {},
        DATA_RECONNECT_REFRESH: {},
        DATA_DISCOVERY: None,
    }
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Dyson from a config entry."""
    device = get_device(
        entry.data[CONF_SERIAL],
        entry.data[CONF_CREDENTIAL],
        entry.data[CONF_DEVICE_TYPE],
    )

    if not isinstance(device, Dyson360Eye) and not isinstance(device, Dyson360Heurist):
        # Set up coordinator
        async def async_update_data():
            """Poll environmental data from the device."""
            try:
                await hass.async_add_executor_job(device.request_environmental_data)
            except DysonException as err:
                raise UpdateFailed("Failed to request environmental data") from err

        coordinator = DataUpdateCoordinator(
            hass,
            _LOGGER,
            name="environmental",
            update_method=async_update_data,
            update_interval=ENVIRONMENTAL_DATA_UPDATE_INTERVAL,
        )
    else:
        coordinator = None

    async def _async_forward_entry_setup():
        await asyncio.gather(
            *(
                hass.config_entries.async_forward_entry_setup(entry, component)
                for component in _async_get_platforms(device)
            )
        )

    async def refresh_after_reconnect():
        try:
            await hass.async_add_executor_job(device.request_current_status)
            if coordinator is not None:
                await hass.async_add_executor_job(device.request_environmental_data)
        except DysonException as err:
            _LOGGER.warning(
                "Failed to refresh reconnected device %s: %s", device.serial, err
            )

    async def setup_entry(host: str, is_discovery: bool = True) -> bool:
        try:
            await hass.async_add_executor_job(device.connect, host)
        except DysonException as err:
            if is_discovery:
                _LOGGER.warning(
                    "Failed to connect to device %s at %s; retrying: %s",
                    device.serial,
                    host,
                    err,
                )
                return False
            raise ConfigEntryNotReady from err
        if is_discovery and connection.stopping:
            await hass.async_add_executor_job(device.disconnect)
            return True
        hass.data[DOMAIN][DATA_DEVICES][entry.entry_id] = device
        hass.data[DOMAIN][DATA_COORDINATORS][entry.entry_id] = coordinator
        hass.data[DOMAIN][DATA_RECONNECT_REFRESH][entry.entry_id] = ReconnectRefresh(
            hass.loop, device, refresh_after_reconnect
        )
        await _async_forward_entry_setup()
        return True

    host = entry.data.get(CONF_HOST)
    if host:
        await setup_entry(host, is_discovery=False)
    else:
        connection = DiscoveredConnection(hass.loop, setup_entry)
        hass.data[DOMAIN][DATA_CONNECTIONS][entry.entry_id] = connection
        discovery = hass.data[DOMAIN][DATA_DISCOVERY]
        if discovery is None:
            discovery = DysonDiscovery()
            hass.data[DOMAIN][DATA_DISCOVERY] = discovery
            _LOGGER.debug("Starting dyson discovery")
            discovery.start_discovery(await async_get_instance(hass))

            def stop_discovery(_):
                _LOGGER.debug("Stopping dyson discovery")
                discovery.stop_discovery()

            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_discovery)

        await hass.async_add_executor_job(
            discovery.register_device, device, connection.discovered
        )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Dyson local."""
    connection = hass.data[DOMAIN][DATA_CONNECTIONS].get(entry.entry_id)
    if connection is not None:
        await connection.close()
    device = hass.data[DOMAIN][DATA_DEVICES].get(entry.entry_id)
    if device is None:
        hass.data[DOMAIN][DATA_CONNECTIONS].pop(entry.entry_id, None)
        return True
    ok = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, component)
                for component in _async_get_platforms(device)
            ]
        )
    )
    if ok:
        reconnect_refresh = hass.data[DOMAIN][DATA_RECONNECT_REFRESH][entry.entry_id]
        await reconnect_refresh.close()
        hass.data[DOMAIN][DATA_DEVICES].pop(entry.entry_id)
        hass.data[DOMAIN][DATA_COORDINATORS].pop(entry.entry_id)
        hass.data[DOMAIN][DATA_CONNECTIONS].pop(entry.entry_id, None)
        hass.data[DOMAIN][DATA_RECONNECT_REFRESH].pop(entry.entry_id)
        await hass.async_add_executor_job(device.disconnect)
        # TODO: stop discovery
    return ok


@callback
def _async_get_platforms(device: DysonDevice) -> List[str]:
    if isinstance(device, Dyson360Eye) or isinstance(device, Dyson360Heurist):
        return ["binary_sensor", "sensor", "vacuum"]
    platforms = ["fan", "select", "sensor", "switch"]
    if isinstance(device, DysonPureHotCool):
        platforms.append("climate")
    if isinstance(device, DysonPureHotCoolLink):
        platforms.extend(["binary_sensor", "climate"])
    if isinstance(device, DysonPureHumidifyCool) or isinstance(
        device, DysonPurifierHumidifyCoolFormaldehyde):
        platforms.append("humidifier")
    return platforms


class DysonEntity(Entity):
    """Dyson entity base class."""

    _MESSAGE_TYPE = MessageType.STATE

    def __init__(self, device: DysonDevice, name: str):
        """Initialize the entity."""
        self._device = device
        self._name = name

    async def async_added_to_hass(self) -> None:
        """Call when entity is added to hass."""
        self._device.add_message_listener(self._on_message)

    async def async_will_remove_from_hass(self) -> None:
        """Remove the device listener when the entity is unloaded."""
        self._device.remove_message_listener(self._on_message)
        await super().async_will_remove_from_hass()

    def _on_message(self, message_type: MessageType) -> None:
        if (
            self._MESSAGE_TYPE is None
            or message_type == self._MESSAGE_TYPE
            or message_type == MessageType.STATE
        ):
            self.schedule_update_ha_state()

    @property
    def available(self) -> bool:
        """Return whether the device is connected."""
        return self._device.is_connected

    @property
    def should_poll(self) -> bool:
        """No polling needed."""
        return False

    @property
    def name(self) -> str:
        """Return the name of the entity."""
        if self.sub_name is None:
            return self._name
        return f"{self._name} {self.sub_name}"

    @property
    def sub_name(self) -> Optional[str]:
        """Return sub name of the entity."""
        return None

    @property
    def unique_id(self) -> str:
        """Return the entity unique id."""
        if self.sub_unique_id is None:
            return self._device.serial
        return f"{self._device.serial}-{self.sub_unique_id}"

    @property
    def sub_unique_id(self) -> str:
        """Return the entity sub unique id."""
        return None

    @property
    def device_info(self) -> dict:
        """Return device info of the entity."""
        return {
            "identifiers": {(DOMAIN, self._device.serial)},
            "name": self._name,
            "manufacturer": "Dyson",
            "model": self._device.device_type,
        }

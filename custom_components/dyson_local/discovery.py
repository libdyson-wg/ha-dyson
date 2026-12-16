"""Discover Dyson devices using Home Assistant's shared Zeroconf instance."""

import logging
import socket

from libdyson.discovery import DysonDiscovery, TYPE_DYSON_360_EYE, TYPE_DYSON_FAN
from zeroconf import ServiceBrowser

_LOGGER = logging.getLogger(__name__)


class DysonServiceListener:
    """Resolve both new and changed Dyson services."""

    def __init__(self, discovery):
        self._discovery = discovery

    def add_service(self, zeroconf, service_type, name):
        info = zeroconf.get_service_info(service_type, name)
        if info is None:
            _LOGGER.warning("Unable to resolve Dyson discovery service %s", name)
            return
        self._discovery.device_discovered(info)

    def update_service(self, zeroconf, service_type, name):
        self.add_service(zeroconf, service_type, name)

    def remove_service(self, zeroconf, service_type, name):
        pass


class UpdatingDysonDiscovery(DysonDiscovery):
    """Keep registered devices informed when their discovered address changes."""

    def start_discovery(self, zeroconf_instance):
        self._browser = ServiceBrowser(
            zeroconf_instance,
            [TYPE_DYSON_360_EYE, TYPE_DYSON_FAN],
            DysonServiceListener(self),
        )

    def register_device(self, device, callback):
        with self._lock:
            self._registered[device.serial] = callback
            if device.serial in self._discovered:
                callback(self._discovered[device.serial])

    def device_discovered(self, info):
        name = info.name.split(".", 1)[0]
        try:
            if info.type == TYPE_DYSON_360_EYE:
                serial = name.split("-", 1)[1]
            elif info.type == TYPE_DYSON_FAN:
                serial = name.split("_", 1)[1]
            else:
                return
        except IndexError:
            _LOGGER.warning("Invalid Dyson discovery service name: %s", info.name)
            return

        address = next((address for address in info.addresses if len(address) == 4), None)
        if not address:
            _LOGGER.warning("No IPv4 address for Dyson discovery service %s", info.name)
            return
        host = socket.inet_ntoa(address)
        with self._lock:
            changed = self._discovered.get(serial) != host
            self._discovered[serial] = host
            if changed and serial in self._registered:
                self._registered[serial](host)

    def stop_discovery(self):
        if self._browser is not None:
            self._browser.cancel()
            self._browser = None
        with self._lock:
            self._registered.clear()
            self._discovered.clear()

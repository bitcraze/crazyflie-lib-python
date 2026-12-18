# -*- coding: utf-8 -*-
#
#     ||          ____  _ __
#  +------+      / __ )(_) /_______________ _____  ___
#  | 0xBC |     / __  / / __/ ___/ ___/ __ `/_  / / _ \
#  +------+    / /_/ / / /_/ /__/ /  / /_/ / / /_/  __/
#   ||  ||    /_____/_/\__/\___/_/   \__,_/ /___/\___/
#
#  Copyright (C) 2026 Bitcraze AB
#
#  Crazyflie Nano Quadcopter Client
#
#  This program is free software; you can redistribute it and/or
#  modify it under the terms of the GNU General Public License
#  as published by the Free Software Foundation; either version 2
#  of the License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
"""
WiFi of a deck (cf.wifi), such as the WiFi Camera Deck.

Scans for access points, stores the network to join on the deck, joins it and
leaves it. Each call runs the whole exchange with the deck through
cf.apiservice and returns the result.

    with SyncCrazyflie(uri, cf=Crazyflie(rw_cache='./cache')) as scf:
        wifi = scf.cf.wifi
        wifi.set_country('SE')
        for ap in wifi.scan():
            print(ap.ssid, ap.rssi)
        wifi.set_credentials('my-network', 'my-password')
        ip = wifi.connect()

The deck is the API Service endpoint that serves the WIFI_CONTRACT contract,
whatever the namespace it mounts it at. Its address on the network comes from
the NETWORK_CONTRACT contract of the same endpoint. connect() uses the deck's
default modes: a station that gets its address with DHCP. Both contracts are
trusted-write: the calls that change something (all but state(),
fail_reason(), ip_info() and country()) need a USB connection, and raise TrustedLinkRequiredError over
the radio.

Set the country the deck is used in before scanning or connecting: it decides
which WiFi channels the deck may use. After power-on the deck uses 'WW', the
channels allowed everywhere (1 to 11), so it misses networks on channels 12
and 13, which most countries allow.
"""
import logging
import time
from enum import IntEnum
from ipaddress import IPv4Address
from threading import Event
from threading import Lock
from typing import List
from typing import NamedTuple
from typing import Union

from .apiservice import AmbiguousContractError
from .apiservice import ApiserviceError
from .apiservice import ApiserviceErrorCode
from .apiservice import ContractNotFoundError
from .apiservice import EndpointError
from .apiservice import ValueType

__author__ = 'Bitcraze AB'
__all__ = ['Wifi', 'AccessPoint', 'IpInfo', 'WifiState', 'WifiFailReason', 'WifiAuth', 'WifiError',
           'WifiConnectError', 'WifiScanError', 'WifiNotAvailableError', 'WIFI_CONTRACT', 'NETWORK_CONTRACT']

logger = logging.getLogger(__name__)

# The contracts this module speaks
WIFI_CONTRACT = 'bitcraze.wifi@1.0'
NETWORK_CONTRACT = 'bitcraze.network@1.0'

# Interval of the polls of the deck state, in case a notification is lost
POLL_INTERVAL = 0.5
# Interval between retries of a scan start that the deck answered busy
RETRY_INTERVAL = 0.5

_SCAN_STATE_SCANNING = 1
_SCAN_STATE_DONE = 2
_SCAN_STATE_FAILED = 3

# network ipv4.state when the deck has an address
_IPV4_STATE_UP = 2


class WifiState(IntEnum):
    """State of the WiFi link of the deck, the values of state in bitcraze.wifi.

    DISCONNECTED is the contract's idle. Whether the deck has an address is
    not part of it: see ip_info(). FAILED is a join that failed or a network
    that was lost, see fail_reason(): the deck keeps trying to join it.
    """
    DISCONNECTED = 0
    CONNECTING = 1
    CONNECTED = 2
    FAILED = 3


class WifiFailReason(IntEnum):
    """Why the link last failed, the values of fail_reason in bitcraze.wifi"""
    NONE = 0
    AP_NOT_FOUND = 1
    AUTHENTICATION_FAILED = 2
    AP_START_FAILED = 3
    OTHER = 4
    LOST = 5  # The network was lost after the deck had joined it


class WifiAuth(IntEnum):
    """Security of an access point, as the deck reports it in a scan"""
    OPEN = 0
    WEP = 1
    WPA_PSK = 2
    WPA2_PSK = 3
    WPA_WPA2_PSK = 4
    WPA_ENTERPRISE = 5
    WPA3_SAE = 6
    WPA2_WPA3 = 7


class AccessPoint(NamedTuple):
    """An access point found by a scan.

    ssid is bytes, since an SSID is not guaranteed to be UTF-8, and empty for
    a hidden network. auth is a WifiAuth, or a plain int for an unknown value.

    channel is the primary channel. channel_width (20 or 40) and center_freq
    are in MHz and give the whole channel the access point uses: center_freq
    +/- channel_width / 2. Both are 0 if the deck does not know or report them.
    """
    ssid: bytes
    rssi: int
    channel: int
    auth: Union[WifiAuth, int]
    bssid: bytes
    channel_width: int = 0
    center_freq: int = 0


class IpInfo(NamedTuple):
    """IPv4 settings of the deck in use, from bitcraze.network, each 0.0.0.0 without one"""
    ip: IPv4Address
    netmask: IPv4Address
    gateway: IPv4Address
    dns: IPv4Address


class WifiError(Exception):
    """Base class of the errors raised by cf.wifi for a failure on the deck"""


class WifiNotAvailableError(WifiError):
    """No endpoint, or more than one, serves WIFI_CONTRACT on the connection, or
    the endpoint that serves it does not serve NETWORK_CONTRACT"""


class WifiScanError(WifiError):
    """The deck reported a failed scan"""


class WifiConnectError(WifiError):
    """The deck failed to join the network. reason is a WifiFailReason."""

    def __init__(self, reason):
        self.reason = reason
        name = reason.name if isinstance(reason, WifiFailReason) else 'reason {}'.format(reason)
        super().__init__('Joining the network failed: {}'.format(name))


def _enum_or_int(enum, value):
    try:
        return enum(value)
    except ValueError:
        return value


def _decode_access_point(data):
    """Decode a wifi.scan_result value: ssid_len, ssid, rssi, channel, auth, bssid, channel_width, center_freq

    Older decks stop after bssid, and later ones may add fields at the end,
    which are ignored.
    """
    if len(data) < 1 or len(data) < 1 + data[0] + 9:
        raise WifiError('Malformed scan result of {} bytes'.format(len(data)))
    ssid_len = data[0]
    rest = data[1 + ssid_len:]
    rssi = int.from_bytes(rest[0:1], 'little', signed=True)
    channel_width = center_freq = 0
    if len(rest) >= 12:
        channel_width = rest[9]
        center_freq = int.from_bytes(rest[10:12], 'little')
    return AccessPoint(bytes(data[1:1 + ssid_len]), rssi, rest[1], _enum_or_int(WifiAuth, rest[2]),
                       bytes(rest[3:9]), channel_width, center_freq)


class Wifi:
    """WiFi of a deck (cf.wifi).

    The calls block, and must not be made from a cflib callback. Errors of the
    API Service, such as a lost connection, are raised as they are, see
    cflib.crazyflie.apiservice.
    """

    def __init__(self, crazyflie):
        self._cf = crazyflie
        self._lock = Lock()
        self._binding_cache = None
        self._network_cache = None
        self._cf.disconnected.add_callback(self._disconnected)
        self._cf.connection_lost.add_callback(self._disconnected)

    def scan(self, timeout=15.0) -> List[AccessPoint]:
        """Scan for access points. Returns them sorted by RSSI, strongest first.

        The scan covers the channels of the country, see set_country(). Raises
        TimeoutError if the scan does not finish within timeout seconds, and
        WifiScanError if the deck reports a failed scan.

        The deck only scans while it is disconnected.
        """
        wifi = self._binding()
        deadline = time.monotonic() + timeout

        def start():
            # The deck answers BUSY while it cannot scan, for example while it
            # scans to join its network.
            while True:
                try:
                    wifi.cmd('scan')
                    return
                except EndpointError as e:
                    if e.code != ApiserviceErrorCode.BUSY or time.monotonic() + RETRY_INTERVAL >= deadline:
                        raise
                time.sleep(RETRY_INTERVAL)

        def scan_done():
            state = wifi.get('scan_state')
            return None if state == _SCAN_STATE_SCANNING else state

        state = self._wait([(wifi, 'scan_state')], scan_done, start, deadline,
                           'The scan did not finish within {} s'.format(timeout))
        if state == _SCAN_STATE_FAILED:
            raise WifiScanError('The scan failed on the deck')
        if state != _SCAN_STATE_DONE:
            raise WifiScanError('Unexpected scan state {}'.format(state))

        count = wifi.get('scan_count')
        access_points = [_decode_access_point(wifi.cmd('scan_result', i, ValueType.U8))
                         for i in range(count)]
        return sorted(access_points, key=lambda ap: ap.rssi, reverse=True)

    def set_credentials(self, ssid: Union[bytes, str], password: str) -> None:
        """Store the network to join on the deck.

        ssid is bytes, or a str that is encoded as UTF-8, 1 to 32 bytes.
        password is 8 to 63 printable ASCII characters (0x20 to 0x7e), or
        empty for an open network. The deck keeps them in RAM only, and never
        returns the password.
        """
        if isinstance(ssid, str):
            ssid = ssid.encode('utf-8')
        wifi = self._binding()
        wifi.set('ssid', bytes(ssid), ValueType.BYTES)
        wifi.set('password', password, ValueType.STRING)

    def set_country(self, code: str) -> None:
        """Store the country the deck is used in, as a two-letter code such as 'SE' or 'US'.

        The country decides which WiFi channels the deck may use. The codes are
        uppercase ISO 3166-1 codes, plus 'EU' for the European Union and 'WW'
        for anywhere in the world; see the country list of the bitcraze.wifi
        contract. The deck rejects any other code with EndpointError
        (INVALID_VALUE).

        The deck keeps the country in RAM only: after power-on it is 'WW'.
        scan() and connect() apply it, so set it before them.
        """
        self._binding().set('country', code, ValueType.STRING)

    def country(self) -> str:
        """The country code stored on the deck, see set_country()"""
        return self._binding().get('country')

    def connect(self, timeout=30.0) -> IPv4Address:
        """Join the stored network and wait until the deck has an IP address.

        Returns the IP address. On a failed join WifiConnectError is raised,
        and the deck keeps retrying until disconnect() is called. A network
        that is lost again before the deck has an address is waited for, as
        on a weak link it often comes back. At the timeout the deck is stopped
        with disconnect() and TimeoutError is raised.
        """
        wifi = self._binding()
        network = self._network()
        deadline = time.monotonic() + timeout

        def joined():
            # The link comes up first, then the network gets its address.
            # Returns the reason of a failed join.
            state = wifi.get('state')
            if state == WifiState.FAILED:
                reason = self.fail_reason()
                # NONE: the deck joined since the state was read
                return None if reason in (WifiFailReason.LOST, WifiFailReason.NONE) else reason
            if state == WifiState.CONNECTED and network.get('ipv4.state') == _IPV4_STATE_UP:
                return WifiFailReason.NONE
            return None

        try:
            reason = self._wait([(wifi, 'state'), (network, 'ipv4.state')], joined, lambda: wifi.cmd('connect'),
                                deadline, 'No IP address within {} s'.format(timeout))
        except TimeoutError:
            self._stop(wifi)
            raise
        if reason != WifiFailReason.NONE:
            raise WifiConnectError(reason)
        return IPv4Address(network.get('ipv4.address'))

    def disconnect(self) -> None:
        """Leave the network. The deck stops rejoining it."""
        self._binding().cmd('disconnect')

    def state(self) -> WifiState:
        """The current connection state"""
        return _enum_or_int(WifiState, self._binding().get('state'))

    def fail_reason(self) -> WifiFailReason:
        """Why the link last failed, NONE if it has not since connect() or since the deck last joined.

        LOST is a network that the deck had joined. The deck tries to join it
        again, and reports why that fails instead, such as AP_NOT_FOUND, some
        seconds later.
        """
        return _enum_or_int(WifiFailReason, self._binding().get('fail_reason'))

    def ip_info(self) -> IpInfo:
        """The current IP address, netmask, gateway and DNS server"""
        network = self._network()
        prefix_len = network.get('ipv4.prefix_len')
        if not 0 <= prefix_len <= 32:
            raise WifiError('Malformed prefix length {}'.format(prefix_len))
        netmask = IPv4Address((0xffffffff << (32 - prefix_len)) & 0xffffffff)
        return IpInfo(IPv4Address(network.get('ipv4.address')), netmask,
                      IPv4Address(network.get('ipv4.gateway')), IPv4Address(network.get('ipv4.dns')))

    def _binding(self):
        """The ContractBinding of WIFI_CONTRACT on this connection, looked up on first use"""
        with self._lock:
            if self._binding_cache is not None:
                return self._binding_cache
        try:
            binding = self._cf.apiservice.contract(WIFI_CONTRACT)
        except ContractNotFoundError as e:
            raise WifiNotAvailableError(str(e)) from e
        except AmbiguousContractError as e:
            raise WifiNotAvailableError(str(e)) from e
        with self._lock:
            self._binding_cache = binding
        logger.info('WiFi: %r', binding)
        return binding

    def _network(self):
        """The ContractBinding of NETWORK_CONTRACT on the endpoint of WIFI_CONTRACT, looked up on first use"""
        with self._lock:
            if self._network_cache is not None:
                return self._network_cache
        endpoint = self._binding().endpoint
        try:
            binding = endpoint.contract(NETWORK_CONTRACT)
        except ContractNotFoundError as e:
            raise WifiNotAvailableError(str(e)) from e
        except AmbiguousContractError as e:
            raise WifiNotAvailableError(str(e)) from e
        with self._lock:
            self._network_cache = binding
        logger.info('Network: %r', binding)
        return binding

    def _disconnected(self, *args):
        with self._lock:
            self._binding_cache = None
            self._network_cache = None

    @staticmethod
    def _wait(watched, poll, start, deadline, timeout_message):
        """Run start(), then wait until poll() returns something else than None, and return it.

        watched is a list of (binding, path). poll() runs again on a
        notification of one of them, and every POLL_INTERVAL in case a
        notification is lost or the Crazyflie cannot forward notifications.
        """
        changed = Event()
        callbacks = []
        for binding, path in watched:
            def on_change(changed_path, value, path=path):
                if changed_path == path:
                    changed.set()
            binding.notified.add_callback(on_change)
            callbacks.append((binding, on_change))
        try:
            for binding in {id(binding): binding for binding, _ in watched}.values():
                try:
                    binding.set_notify(True)
                except ApiserviceError:
                    pass  # No notifications: polling only
            start()
            while True:
                changed.clear()
                result = poll()
                if result is not None:
                    return result
                if time.monotonic() >= deadline:
                    raise TimeoutError(timeout_message)
                changed.wait(max(0.0, min(POLL_INTERVAL, deadline - time.monotonic())))
        finally:
            for binding, on_change in callbacks:
                binding.notified.remove_callback(on_change)

    @staticmethod
    def _stop(wifi):
        """Stop a join, without hiding the error that caused it"""
        try:
            wifi.cmd('disconnect')
        except ApiserviceError as e:
            logger.warning('Could not stop the join: %s', e)

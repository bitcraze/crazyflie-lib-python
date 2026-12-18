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
Tests of cf.wifi against a fake WiFi endpoint, which plays the deck.
"""
import unittest
from ipaddress import IPv4Address
from unittest import mock

from cflib.crazyflie import wifi as wifi_module
from cflib.crazyflie.apiservice import AmbiguousContractError
from cflib.crazyflie.apiservice import ApiserviceErrorCode
from cflib.crazyflie.apiservice import ApiserviceTimeoutError
from cflib.crazyflie.apiservice import Contract
from cflib.crazyflie.apiservice import ContractBinding
from cflib.crazyflie.apiservice import ContractNotFoundError
from cflib.crazyflie.apiservice import CrazyflieApiserviceError
from cflib.crazyflie.apiservice import EndpointError
from cflib.crazyflie.apiservice import FirmwareErrno
from cflib.crazyflie.apiservice import ValueType
from cflib.crazyflie.apiservice_codec import parse_contract_spec
from cflib.crazyflie.wifi import AccessPoint
from cflib.crazyflie.wifi import IpInfo
from cflib.crazyflie.wifi import Wifi
from cflib.crazyflie.wifi import WifiAuth
from cflib.crazyflie.wifi import WifiConnectError
from cflib.crazyflie.wifi import WifiFailReason
from cflib.crazyflie.wifi import WifiNotAvailableError
from cflib.crazyflie.wifi import WifiScanError
from cflib.crazyflie.wifi import WifiState
from cflib.utils.callbacks import Caller

BSSID = bytes((1, 2, 3, 4, 5, 6))


def scan_result(ssid, rssi, channel=6, auth=3, bssid=BSSID, extra=b''):
    return (bytes((len(ssid),)) + ssid + rssi.to_bytes(1, 'little', signed=True) + bytes((channel, auth)) + bssid +
            extra)


WIFI_CONTRACT = Contract('wifi', 'bitcraze.wifi', 1, 0, 1)
NETWORK_CONTRACT = Contract('network', 'bitcraze.network', 1, 0, 1)


class FakeEndpoint:
    """The wifi.* and network.* paths of a deck. Commands run handlers that tests may replace.

    callers holds the Caller of each namespace, whose paths are relative;
    notified is the one of wifi.
    """

    def __init__(self, path='deck:bcCam', contracts=(WIFI_CONTRACT, NETWORK_CONTRACT)):
        self.path = path
        self.contracts = list(contracts)
        self._apiservice = self
        self.callers = {}
        self.notify_supported = True
        self.values = {
            'wifi.state': WifiState.DISCONNECTED,
            'wifi.fail_reason': WifiFailReason.NONE,
            'wifi.scan_state': 0,
            'wifi.scan_count': 0,
            'wifi.country': 'WW',
            'network.ipv4.state': 0,
            'network.ipv4.address': bytes(4),
            'network.ipv4.prefix_len': 0,
            'network.ipv4.gateway': bytes(4),
            'network.ipv4.dns': bytes(4),
        }
        self.scan_results = []
        self.calls = []
        self.sets = []
        # Called on GET of a path, may change the values: models the deck
        # progressing between polls.
        self.on_get = {}
        self.cmd_handlers = {
            'wifi.scan': self._scan,
            'wifi.scan_result': lambda i: self.scan_results[i],
            'wifi.connect': self._connect,
            'wifi.disconnect': self._disconnect,
        }

    @property
    def notified(self):
        return self._namespace_caller(self.path, 'wifi')

    def contract(self, contract, timeout=None):
        spec = parse_contract_spec(contract)
        found = [ContractBinding(self, served) for served in self.contracts if served.satisfies(spec)]
        if not found:
            raise ContractNotFoundError(spec)
        if len(found) > 1:
            raise AmbiguousContractError(spec, found)
        return found[0]

    def set_notify(self, enabled, timeout=None):
        if not self.notify_supported:
            raise CrazyflieApiserviceError(FirmwareErrno.ENOSYS, True)

    def get(self, path, timeout=None):
        self.calls.append(('get', path))
        handler = self.on_get.get(path)
        if handler is not None:
            handler()
        return self.values[path]

    def set(self, path, value, value_type=None, timeout=None, *, stored=False, secret=False):
        self.sets.append((path, value, value_type))

    def _namespace_caller(self, endpoint_path, namespace):
        return self.callers.setdefault(namespace, Caller())

    def cmd(self, path, arg=None, arg_type=None, timeout=None):
        self.calls.append(('cmd', path))
        handler = self.cmd_handlers[path]
        return handler(arg) if path == 'wifi.scan_result' else handler()

    def _scan(self):
        self.values['wifi.scan_state'] = 1

    def _connect(self):
        self.values['wifi.state'] = WifiState.CONNECTING
        self.values['wifi.fail_reason'] = WifiFailReason.NONE
        self.values['network.ipv4.state'] = 0

    def _disconnect(self):
        self.values['wifi.state'] = WifiState.DISCONNECTED
        self.values['network.ipv4.state'] = 0

    def network_up(self, address=bytes((192, 168, 1, 5))):
        self.values['network.ipv4.address'] = address
        self.values['network.ipv4.state'] = 2
        self.callers.setdefault('network', Caller()).call('ipv4.state', 2)

    def finish_scan(self, results, state=2):
        self.scan_results = results
        self.values['wifi.scan_count'] = len(results)
        self.values['wifi.scan_state'] = state
        self.notified.call('scan_state', state)


class StubApiservice:
    def __init__(self, endpoints):
        self.endpoints_list = endpoints
        self.contract_calls = []

    def contract(self, contract, timeout=None):
        self.contract_calls.append(contract)
        spec = parse_contract_spec(contract)
        found = [ContractBinding(endpoint, served) for endpoint in self.endpoints_list
                 for served in endpoint.contracts if served.satisfies(spec)]
        if not found:
            raise ContractNotFoundError(spec)
        if len(found) > 1:
            raise AmbiguousContractError(spec, found)
        return found[0]


class StubCrazyflie:
    def __init__(self, endpoints):
        self.disconnected = Caller()
        self.connection_lost = Caller()
        self.apiservice = StubApiservice(endpoints)


class WifiTestBase(unittest.TestCase):

    def setUp(self):
        self.endpoint = FakeEndpoint()
        self.cf = StubCrazyflie([FakeEndpoint('deck:other', ()), self.endpoint])
        self.wifi = Wifi(self.cf)
        # Keep the waits short
        patcher = mock.patch.object(wifi_module, 'POLL_INTERVAL', 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(wifi_module, 'RETRY_INTERVAL', 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)


class EndpointLookupTest(WifiTestBase):

    def test_finds_the_wifi_endpoint(self):
        self.wifi.disconnect()
        self.assertIn(('cmd', 'wifi.disconnect'), self.endpoint.calls)

    def test_lookup_is_done_once_per_connection(self):
        self.wifi.state()
        self.wifi.state()
        self.assertEqual(['bitcraze.wifi@1.0'], self.cf.apiservice.contract_calls)
        self.cf.disconnected.call('uri')
        self.wifi.state()
        self.assertEqual(2, len(self.cf.apiservice.contract_calls))

    def test_paths_are_under_the_namespace_of_the_contract(self):
        self.endpoint.contracts = [Contract('radio', 'bitcraze.wifi', 1, 0, 1)]
        self.endpoint.cmd_handlers['radio.disconnect'] = lambda: None
        self.wifi.disconnect()
        self.assertIn(('cmd', 'radio.disconnect'), self.endpoint.calls)

    def test_no_wifi_endpoint(self):
        self.cf.apiservice.endpoints_list = [FakeEndpoint('deck:other', ())]
        with self.assertRaises(WifiNotAvailableError):
            self.wifi.state()

    def test_other_major_is_not_used(self):
        self.endpoint.contracts = [Contract('wifi', 'bitcraze.wifi', 2, 0, 1), NETWORK_CONTRACT]
        with self.assertRaises(WifiNotAvailableError):
            self.wifi.state()

    def test_newer_minor_is_used(self):
        self.endpoint.contracts = [Contract('wifi', 'bitcraze.wifi', 1, 1, 1), NETWORK_CONTRACT]
        self.wifi.state()
        self.assertIn(('get', 'wifi.state'), self.endpoint.calls)

    def test_more_than_one_wifi_endpoint(self):
        self.cf.apiservice.endpoints_list[0].contracts = [WIFI_CONTRACT]
        with self.assertRaises(WifiNotAvailableError):
            self.wifi.state()

    def test_network_is_the_one_of_the_wifi_endpoint(self):
        self.endpoint.contracts = [WIFI_CONTRACT]
        self.cf.apiservice.endpoints_list[0].contracts = [NETWORK_CONTRACT]
        with self.assertRaises(WifiNotAvailableError):
            self.wifi.ip_info()

    def test_network_paths_are_under_its_namespace(self):
        self.endpoint.contracts = [WIFI_CONTRACT, Contract('net0', 'bitcraze.network', 1, 0, 1)]
        for path in ('address', 'prefix_len', 'gateway', 'dns'):
            self.endpoint.values['net0.ipv4.' + path] = self.endpoint.values['network.ipv4.' + path]
        self.wifi.ip_info()
        self.assertIn(('get', 'net0.ipv4.address'), self.endpoint.calls)

    def test_network_lookup_is_redone_after_a_disconnect(self):
        self.wifi.ip_info()
        self.endpoint.contracts = [WIFI_CONTRACT]
        self.wifi.ip_info()
        self.cf.disconnected.call('uri')
        with self.assertRaises(WifiNotAvailableError):
            self.wifi.ip_info()


class ScanTest(WifiTestBase):

    def test_scan_returns_access_points_sorted_by_rssi(self):
        results = [scan_result(b'weak', -80), scan_result(b'strong', -30, auth=7), scan_result(b'', -50, auth=99)]
        self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan(results)

        aps = self.wifi.scan()

        self.assertEqual([b'strong', b'', b'weak'], [ap.ssid for ap in aps])
        self.assertEqual(AccessPoint(b'strong', -30, 6, WifiAuth.WPA2_WPA3, BSSID), aps[0])
        self.assertEqual(99, aps[1].auth)

    def test_ssid_is_kept_as_bytes(self):
        results = [scan_result(b'\xff\x00x', -40)]
        self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan(results)
        self.assertEqual(b'\xff\x00x', self.wifi.scan()[0].ssid)

    def test_channel_width_and_center_freq(self):
        # Channel 6 with the secondary channel above: 2447 MHz
        results = [scan_result(b'wide', -40, extra=b'\x28\x8f\x09')]
        self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan(results)
        self.assertEqual([AccessPoint(b'wide', -40, 6, WifiAuth.WPA2_PSK, BSSID, 40, 2447)], self.wifi.scan())

    def test_older_deck_without_channel_width(self):
        results = [scan_result(b'old', -40)]
        self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan(results)
        ap = self.wifi.scan()[0]
        self.assertEqual((0, 0), (ap.channel_width, ap.center_freq))

    def test_fields_added_by_a_later_deck_are_ignored(self):
        results = [scan_result(b'new', -40, extra=b'\x14\x85\x09\xaa\xbb')]
        self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan(results)
        self.assertEqual([AccessPoint(b'new', -40, 6, WifiAuth.WPA2_PSK, BSSID, 20, 2437)], self.wifi.scan())

    def test_busy_scan_start_is_retried(self):
        busy = [EndpointError(ApiserviceErrorCode.BUSY, 'WiFi busy, try again')] * 2

        def scan():
            if busy:
                raise busy.pop()
            self.endpoint.finish_scan([])
        self.endpoint.cmd_handlers['wifi.scan'] = scan

        self.assertEqual([], self.wifi.scan())
        self.assertEqual(3, self.endpoint.calls.count(('cmd', 'wifi.scan')))

    def test_busy_until_timeout_raises(self):
        def scan():
            raise EndpointError(ApiserviceErrorCode.BUSY, 'a scan is running')
        self.endpoint.cmd_handlers['wifi.scan'] = scan
        with self.assertRaises(EndpointError):
            self.wifi.scan(timeout=0.05)

    def test_scan_timeout(self):
        with self.assertRaises(TimeoutError):
            self.wifi.scan(timeout=0.05)

    def test_failed_scan(self):
        self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan([], state=3)
        with self.assertRaises(WifiScanError):
            self.wifi.scan()

    def test_scan_without_notifications_polls(self):
        self.endpoint.notify_supported = False
        polls = []

        def poll():
            polls.append(1)
            if len(polls) == 3:
                self.endpoint.values['wifi.scan_state'] = 2
        self.endpoint.on_get['wifi.scan_state'] = poll
        self.assertEqual([], self.wifi.scan())
        self.assertEqual(3, len(polls))

    def test_malformed_scan_result(self):
        # Cut anywhere before the end of the BSSID
        whole = scan_result(b'abc', -40)
        for length in range(len(whole)):
            self.endpoint.values['wifi.scan_state'] = 0
            self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan([whole[:length]])
            with self.assertRaises(wifi_module.WifiError, msg=length):
                self.wifi.scan()

    def test_notification_callback_is_removed(self):
        self.endpoint.on_get['wifi.scan_state'] = lambda: self.endpoint.finish_scan([])
        self.wifi.scan()
        self.assertEqual([], self.endpoint.notified.callbacks)


class CredentialsTest(WifiTestBase):

    def test_str_ssid_is_encoded_as_utf8(self):
        self.wifi.set_credentials('kaffe☕', 'password1')
        self.assertEqual([('wifi.ssid', 'kaffe☕'.encode('utf-8'), ValueType.BYTES),
                          ('wifi.password', 'password1', ValueType.STRING)], self.endpoint.sets)

    def test_bytes_ssid_is_sent_as_is(self):
        self.wifi.set_credentials(b'\xff\x01', '')
        self.assertEqual(('wifi.ssid', b'\xff\x01', ValueType.BYTES), self.endpoint.sets[0])
        self.assertEqual(('wifi.password', '', ValueType.STRING), self.endpoint.sets[1])


class CountryTest(WifiTestBase):

    def test_set_country_sends_a_string(self):
        self.wifi.set_country('SE')
        self.assertEqual([('wifi.country', 'SE', ValueType.STRING)], self.endpoint.sets)

    def test_country(self):
        self.assertEqual('WW', self.wifi.country())
        self.assertIn(('get', 'wifi.country'), self.endpoint.calls)


class ConnectTest(WifiTestBase):

    def got_ip_after(self, polls):
        count = []

        def poll():
            count.append(1)
            if len(count) == polls:
                self.endpoint.values['wifi.state'] = WifiState.CONNECTED
                self.endpoint.notified.call('state', WifiState.CONNECTED)
                self.endpoint.network_up()
        self.endpoint.on_get['wifi.state'] = poll

    def fail_with(self, reason):
        def poll():
            if self.endpoint.values['wifi.state'] == WifiState.CONNECTING:
                self.endpoint.values['wifi.fail_reason'] = reason
                self.endpoint.values['wifi.state'] = WifiState.FAILED
        self.endpoint.on_get['wifi.state'] = poll

    def test_connect_returns_the_ip_address(self):
        self.got_ip_after(3)
        self.assertEqual(IPv4Address('192.168.1.5'), self.wifi.connect())
        self.assertNotIn(('cmd', 'wifi.disconnect'), self.endpoint.calls)

    def test_connect_waits_for_the_address_after_the_link(self):
        self.endpoint.on_get['wifi.state'] = lambda: self.endpoint.values.update({'wifi.state': WifiState.CONNECTED})
        polls = []

        def poll():
            polls.append(1)
            if len(polls) == 3:
                self.endpoint.network_up(bytes((10, 0, 0, 7)))
        self.endpoint.on_get['network.ipv4.state'] = poll
        self.assertEqual(IPv4Address('10.0.0.7'), self.wifi.connect())
        self.assertEqual(3, len(polls))

    def test_link_up_without_address_times_out_and_stops_the_deck(self):
        self.endpoint.on_get['wifi.state'] = lambda: self.endpoint.values.update({'wifi.state': WifiState.CONNECTED})
        with self.assertRaises(TimeoutError):
            self.wifi.connect(timeout=0.05)
        self.assertEqual(('cmd', 'wifi.disconnect'), self.endpoint.calls[-1])

    def test_address_of_the_previous_link_is_not_taken(self):
        self.endpoint.values['wifi.state'] = WifiState.CONNECTED
        self.endpoint.network_up(bytes((10, 0, 0, 1)))
        self.got_ip_after(3)
        self.assertEqual(IPv4Address('192.168.1.5'), self.wifi.connect())

    def test_notification_callbacks_are_removed(self):
        self.got_ip_after(2)
        self.wifi.connect()
        self.assertEqual([], self.endpoint.callers['wifi'].callbacks)
        self.assertEqual([], self.endpoint.callers['network'].callbacks)

    def test_failed_join_raises_with_reason_and_does_not_stop_the_deck(self):
        self.fail_with(WifiFailReason.AUTHENTICATION_FAILED)
        with self.assertRaises(WifiConnectError) as ctx:
            self.wifi.connect()
        self.assertEqual(WifiFailReason.AUTHENTICATION_FAILED, ctx.exception.reason)
        self.assertNotIn(('cmd', 'wifi.disconnect'), self.endpoint.calls)

    def test_a_network_lost_before_the_address_is_waited_for(self):
        # Joined, then lost, then back with an address
        states = [(WifiState.CONNECTED, WifiFailReason.NONE), (WifiState.FAILED, WifiFailReason.LOST),
                  (WifiState.FAILED, WifiFailReason.LOST), (WifiState.CONNECTED, WifiFailReason.NONE)]

        def poll():
            self.endpoint.values['wifi.state'], self.endpoint.values['wifi.fail_reason'] = states.pop(0)
            if not states:
                self.endpoint.on_get.clear()
                self.endpoint.network_up()
        self.endpoint.on_get['wifi.state'] = poll
        self.assertEqual(IPv4Address('192.168.1.5'), self.wifi.connect())
        self.assertNotIn(('cmd', 'wifi.disconnect'), self.endpoint.calls)

    def test_a_network_lost_and_not_found_again_fails(self):
        reasons = [WifiFailReason.LOST, WifiFailReason.LOST, WifiFailReason.AP_NOT_FOUND]

        def poll():
            self.endpoint.values['wifi.state'] = WifiState.FAILED
            self.endpoint.values['wifi.fail_reason'] = reasons.pop(0)
        self.endpoint.on_get['wifi.state'] = poll
        with self.assertRaises(WifiConnectError) as ctx:
            self.wifi.connect()
        self.assertEqual(WifiFailReason.AP_NOT_FOUND, ctx.exception.reason)

    def test_a_network_that_stays_lost_times_out(self):
        self.fail_with(WifiFailReason.LOST)
        with self.assertRaises(TimeoutError):
            self.wifi.connect(timeout=0.05)
        self.assertEqual(('cmd', 'wifi.disconnect'), self.endpoint.calls[-1])

    def test_unknown_fail_reason_is_an_int(self):
        self.fail_with(42)
        with self.assertRaises(WifiConnectError) as ctx:
            self.wifi.connect()
        self.assertEqual(42, ctx.exception.reason)

    def test_timeout_raises_and_stops_the_deck(self):
        with self.assertRaises(TimeoutError):
            self.wifi.connect(timeout=0.05)
        self.assertEqual(('cmd', 'wifi.disconnect'), self.endpoint.calls[-1])

    def test_failing_stop_does_not_hide_the_error(self):
        def disconnect():
            raise ApiserviceTimeoutError('link lost')
        self.endpoint.cmd_handlers['wifi.disconnect'] = disconnect
        with self.assertRaises(TimeoutError):
            self.wifi.connect(timeout=0.05)

    def test_rejected_connect_is_raised_without_stop(self):
        def connect():
            raise EndpointError(ApiserviceErrorCode.COMMAND_REJECTED, 'no SSID set')
        self.endpoint.cmd_handlers['wifi.connect'] = connect
        with self.assertRaises(EndpointError):
            self.wifi.connect()
        self.assertNotIn(('cmd', 'wifi.disconnect'), self.endpoint.calls)


class StateTest(WifiTestBase):

    def test_state(self):
        self.endpoint.values['wifi.state'] = 2
        self.assertIs(WifiState.CONNECTED, self.wifi.state())
        self.endpoint.values['wifi.state'] = 3
        self.assertIs(WifiState.FAILED, self.wifi.state())

    def test_ap_start_fail_reason(self):
        self.assertEqual(WifiFailReason.AP_START_FAILED, WifiFailReason(3))

    def test_fail_reason(self):
        self.assertIs(WifiFailReason.NONE, self.wifi.fail_reason())
        self.endpoint.values['wifi.fail_reason'] = 5
        self.assertIs(WifiFailReason.LOST, self.wifi.fail_reason())
        self.endpoint.values['wifi.fail_reason'] = 42
        self.assertEqual(42, self.wifi.fail_reason())

    def test_ip_info(self):
        self.endpoint.values.update({
            'network.ipv4.address': bytes((192, 168, 1, 5)),
            'network.ipv4.prefix_len': 24,
            'network.ipv4.gateway': bytes((192, 168, 1, 1)),
        })
        self.assertEqual(IpInfo(IPv4Address('192.168.1.5'), IPv4Address('255.255.255.0'),
                                IPv4Address('192.168.1.1'), IPv4Address('0.0.0.0')), self.wifi.ip_info())

    def test_ip_info_netmask(self):
        for prefix_len, netmask in ((0, '0.0.0.0'), (8, '255.0.0.0'), (30, '255.255.255.252'),
                                    (32, '255.255.255.255')):
            self.endpoint.values['network.ipv4.prefix_len'] = prefix_len
            self.assertEqual(IPv4Address(netmask), self.wifi.ip_info().netmask)

    def test_ip_info_malformed_prefix_len(self):
        self.endpoint.values['network.ipv4.prefix_len'] = 33
        with self.assertRaises(wifi_module.WifiError):
            self.wifi.ip_info()

    def test_disconnect(self):
        self.wifi.disconnect()
        self.assertEqual([('cmd', 'wifi.disconnect')], self.endpoint.calls)


if __name__ == '__main__':
    unittest.main()

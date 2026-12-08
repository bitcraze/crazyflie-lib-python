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
Tests of cf.apiservice against a fake Crazyflie firmware.

The fake firmware runs on its own thread, which also plays the part of cflib's
incoming-packet thread: it runs the API Service port callback.
"""
import queue
import struct
import threading
import time
import unittest
import zlib

from cflib.crazyflie.apiservice import AmbiguousContractError
from cflib.crazyflie.apiservice import Apiservice
from cflib.crazyflie.apiservice import ApiserviceBusyError
from cflib.crazyflie.apiservice import ApiserviceDisconnectedError
from cflib.crazyflie.apiservice import ApiserviceErrorCode
from cflib.crazyflie.apiservice import ApiserviceTimeoutError
from cflib.crazyflie.apiservice import ContractBinding
from cflib.crazyflie.apiservice import ContractNotFoundError
from cflib.crazyflie.apiservice import CrazyflieApiserviceError
from cflib.crazyflie.apiservice import EndpointError
from cflib.crazyflie.apiservice import EndpointNotReadyError
from cflib.crazyflie.apiservice import EndpointStatus
from cflib.crazyflie.apiservice import FirmwareErrno
from cflib.crazyflie.apiservice import MessageTooLargeError
from cflib.crazyflie.apiservice import SchemaModule
from cflib.crazyflie.apiservice import TrustedLinkRequiredError
from cflib.crazyflie.apiservice import TypedValue
from cflib.crazyflie.apiservice import UnexpectedResponseError
from cflib.crazyflie.apiservice import UnknownEndpointError
from cflib.crazyflie.apiservice import ValueType
from cflib.crazyflie.apiservice_codec import decode_value
from cflib.crazyflie.apiservice_codec import encode_path
from cflib.crazyflie.apiservice_codec import encode_value
from cflib.crazyflie.apiservice_codec import fragment
from cflib.crazyflie.apiservice_codec import MalformedValueError
from cflib.crazyflie.apiservice_codec import Reassembler
from cflib.crazyflie.platformservice import ProtocolVersion
from cflib.crtp.crtpstack import CRTPPacket
from cflib.crtp.crtpstack import CRTPPort
from cflib.utils.callbacks import Caller

HOLD = None


def schema_entry(namespace, contract_id, major, minor, flags=0):
    """The value of CMD meta.schema_module for one entry"""
    return (bytes((len(namespace),)) + namespace.encode() + bytes((len(contract_id),)) + contract_id.encode()
            + bytes((major, minor, flags)))


def ok(request):
    return bytes((0x80, request[1]))


def value(request, typed_value_tlv):
    return bytes((0x81, request[1])) + typed_value_tlv


def error(request, code, detail=b''):
    return bytes((0x82, request[1], code, len(detail))) + detail


class FakeFirmware(threading.Thread):
    """The firmware side of CRTP port 10, with endpoints that answer from a dict.

    handler(endpoint_id, request) may replace the endpoints. It returns a list
    of (status, body) answers, or HOLD to keep the request for later.
    """

    def __init__(self, paths):
        super().__init__(name='FakeFirmware', daemon=True)
        self.paths = list(paths)
        self.slots = 4
        self.max_message = 256
        self.ready = {i: True for i in range(len(self.paths))}
        self.limits = {i: (256, 256) for i in range(len(self.paths))}
        self.eagain_count = 0
        self.crc_offset = 0
        self.before_reset_answer = None
        self.values = {}
        # Schema Modules by endpoint ID, (namespace, contract_id, major, minor[, flags]),
        # served by meta.schema_module_count and meta.schema_module
        self.contracts = {}
        self.handler = None
        # Endpoint IDs with notification forwarding on, and SET_NOTIFY behaviour
        self.notify_enabled = set()
        self.notify_supported = True
        self.set_notify_errors = []
        self.handler = None
        self.requests = []
        self.held = []
        self.uplink = []
        self.port_callback = None
        self._reassembler = Reassembler()
        self._queue = queue.Queue()

    # Called by the stub Crazyflie, on the caller's thread

    def receive(self, pk, expected_reply):
        self.uplink.append((pk.port, pk.channel, bytes(pk.data), expected_reply))
        self._queue.put(('up', pk.channel, bytes(pk.data)))

    # Called by the tests

    def answer(self, endpoint_id, status, body):
        """Send a tunnel message from the firmware thread"""
        self._queue.put(('answer', endpoint_id, status, bytes(body)))

    def send_raw(self, channel, data):
        self._queue.put(('raw', channel, bytes(data)))

    def run_on_thread(self, fn):
        self._queue.put(('call', fn))

    def flush(self):
        """Wait until the firmware thread has handled everything queued before"""
        done = threading.Event()
        self.run_on_thread(done.set)
        assert done.wait(1)

    def notify(self, endpoint_id, body):
        """An endpoint emits a notification: forwarded only when enabled"""
        self._queue.put(('notify', endpoint_id, bytes(body)))

    def notify_lost(self, endpoint_id, dropped, trailer=b''):
        self.send_raw(3, bytes((0x01, endpoint_id, dropped)) + trailer)

    def stop(self):
        self._queue.put(None)
        self.join(1)

    def tunnel_uplink(self):
        return [data for port, channel, data, _ in self.uplink if channel == 2]

    # Firmware thread

    def run(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            if item[0] == 'up':
                self._uplink(item[1], item[2])
            elif item[0] == 'answer':
                self._send_message(*item[1:])
            elif item[0] == 'raw':
                self._deliver(item[1], item[2])
            elif item[0] == 'call':
                item[1]()
            elif item[0] == 'notify':
                if item[1] in self.notify_enabled:
                    self._send_message(item[1], 0, item[2])

    def _deliver(self, channel, data):
        pk = CRTPPacket()
        pk.set_header(CRTPPort.APISERVICE, channel)
        pk.data = data
        self.port_callback(pk)

    def _send_message(self, endpoint_id, status, body):
        for payload in fragment(bytes((endpoint_id, status)) + body):
            self._deliver(2, payload)

    def _uplink(self, channel, data):
        if channel == 0:
            self._catalog_command(data)
        elif channel == 1:
            self._endpoint_command(data)
        elif channel == 2:
            message = self._reassembler.feed(data)
            if message is not None:
                self._tunnel_request(message[0], message[1:])

    def _catalog_command(self, data):
        if self.eagain_count > 0:
            self.eagain_count -= 1
            self._deliver(0, bytes((data[0], FirmwareErrno.EAGAIN)))
            return
        if data[0] == 0x01:
            crc_data = b''.join(bytes((i,)) + p.encode() for i, p in enumerate(self.paths))
            crc = (zlib.crc32(crc_data) + self.crc_offset) & 0xffffffff
            self._deliver(0, struct.pack('<BBBIBH', 0x01, 0, len(self.paths), crc, self.slots, self.max_message)
                          + b'\xaa')  # a trailing byte from a later version
        elif data[0] == 0x00:
            endpoint_id = data[1]
            if endpoint_id >= len(self.paths):
                self._deliver(0, bytes((0x00, FirmwareErrno.ENOENT)))
            else:
                self._deliver(0, bytes((0x00, 0, endpoint_id)) + self.paths[endpoint_id].encode())
        else:
            self._deliver(0, bytes((data[0], FirmwareErrno.ENOSYS)))

    def _endpoint_command(self, data):
        if data[0] == 0x02:
            self._reassembler.reset()
            self.notify_enabled.clear()
            if self.before_reset_answer is not None:
                self._deliver(2, self.before_reset_answer)
            self._deliver(1, bytes((0x02, 0)))
        elif data[0] == 0x00:
            endpoint_id = data[1]
            if endpoint_id >= len(self.paths):
                self._deliver(1, bytes((0x00, FirmwareErrno.ENOENT)))
                return
            max_request, max_response = self.limits[endpoint_id]
            self._deliver(1, struct.pack('<BBBBHH', 0x00, 0, endpoint_id, int(self.ready[endpoint_id]),
                                         max_request, max_response) + b'\xbb\xcc')
        elif data[0] == 0x01:
            self._set_notify(data)
        else:
            self._deliver(1, bytes((data[0], FirmwareErrno.ENOSYS)))

    def _set_notify(self, data):
        if not self.notify_supported:
            status = FirmwareErrno.ENOSYS
        elif self.set_notify_errors:
            status = self.set_notify_errors.pop(0)
        elif len(data) < 3 or data[2] > 1:
            status = FirmwareErrno.EINVAL
        elif data[1] != 0xff and data[1] >= len(self.paths):
            status = FirmwareErrno.ENOENT
        else:
            status = 0
        if status != 0:
            self._deliver(1, bytes((0x01, status)))
            return
        ids = range(len(self.paths)) if data[1] == 0xff else [data[1]]
        for endpoint_id in ids:
            if data[2]:
                self.notify_enabled.add(endpoint_id)
            else:
                self.notify_enabled.discard(endpoint_id)
        self._deliver(1, bytes((0x01, 0, data[1], data[2])))

    def _tunnel_request(self, endpoint_id, request):
        self.requests.append((endpoint_id, request))
        if self.handler is not None:
            answers = self.handler(endpoint_id, request)
        else:
            answers = self._default_endpoint(endpoint_id, request)
        if answers is HOLD:
            self.held.append((endpoint_id, request))
            return
        for status, body in answers:
            self._send_message(endpoint_id, status, body)

    def _default_endpoint(self, endpoint_id, request):
        if not self.ready[endpoint_id]:
            return [(FirmwareErrno.ENOTCONN, request[:2])]
        path_len = request[2]
        path = request[3:3 + path_len].decode()
        key = (endpoint_id, path)
        contracts = self.contracts.get(endpoint_id)
        if contracts is not None and request[0] == 0x01 and path == 'meta.schema_module_count':
            return [(0, value(request, encode_value(len(contracts), ValueType.U8)))]
        if contracts is not None and request[0] == 0x03 and path == 'meta.schema_module':
            index = decode_value(request[3 + path_len:]).value if len(request) > 3 + path_len else None
            if not isinstance(index, int) or index >= len(contracts):
                return [(0, error(request, ApiserviceErrorCode.INVALID_VALUE, b'index out of range'))]
            return [(0, value(request, encode_value(schema_entry(*contracts[index]))))]
        if request[0] == 0x01:
            if key not in self.values:
                return [(0, error(request, ApiserviceErrorCode.UNKNOWN_PATH, b'no such path'))]
            return [(0, value(request, self.values[key]))]
        if request[0] == 0x02:
            self.values[key] = request[3 + path_len:]
            return [(0, ok(request))]
        return [(0, ok(request))]


class StubCrazyflie:
    """The parts of Crazyflie that cf.apiservice uses"""

    def __init__(self, firmware, protocol_version=ProtocolVersion(13, 1)):
        self.firmware = firmware
        self.link = object()
        self.disconnected = Caller()
        self.connection_lost = Caller()
        self.protocol_version = protocol_version
        self.platform = self
        self.apiservice = Apiservice(self)

    def get_protocol_version(self):
        return self.protocol_version.major

    def get_protocol_version_info(self):
        return self.protocol_version

    def add_port_callback(self, port, cb):
        assert port == CRTPPort.APISERVICE
        self.firmware.port_callback = cb

    def send_packet(self, pk, expected_reply=(), resend=False, timeout=0.2):
        assert pk.is_data_size_valid()
        self.firmware.receive(pk, expected_reply)

    def is_called_by_incoming_handler_thread(self):
        return threading.current_thread() is self.firmware


def wait_until(predicate, timeout=1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.001)
    return predicate()


class ApiserviceTestBase(unittest.TestCase):

    PATHS = ['cf:stm32', 'deck:bcCam']

    def setUp(self):
        self.fw = FakeFirmware(self.PATHS)
        self.cf = StubCrazyflie(self.fw)
        self.sut = self.cf.apiservice
        self.fw.start()
        self.fw.values[(1, 'stream.mjpeg_quality')] = encode_value(80, ValueType.U8)

    def tearDown(self):
        self.fw.stop()

    def cam(self):
        return self.sut.endpoint('deck:bcCam')


class InitTest(ApiserviceTestBase):

    def test_init_sequence(self):
        # Test
        endpoints = self.sut.endpoints()

        # Assert
        self.assertEqual([(0, 'cf:stm32'), (1, 'deck:bcCam')], [(e.id, e.path) for e in endpoints])
        self.assertEqual([
            (CRTPPort.APISERVICE, 1, b'\x02', (0x02,)),
            (CRTPPort.APISERVICE, 0, b'\x01', (0x01,)),
            (CRTPPort.APISERVICE, 0, b'\x00\x00', (0x00,)),
            (CRTPPort.APISERVICE, 0, b'\x00\x01', (0x00,)),
        ], self.fw.uplink)

    def test_catalog_is_read_once_per_connection(self):
        # Fixture
        self.sut.endpoints()
        sent = len(self.fw.uplink)

        # Test
        self.sut.endpoints()
        self.sut.endpoint('cf:stm32')

        # Assert
        self.assertEqual(sent, len(self.fw.uplink))

    def test_info(self):
        info = self.sut.info()
        self.assertEqual((2, 4, 256), (info.count, info.max_in_flight, info.max_message))

    def test_eagain_is_retried(self):
        # Fixture
        self.fw.eagain_count = 3

        # Test
        endpoints = self.sut.endpoints()

        # Assert
        self.assertEqual(2, len(endpoints))
        self.assertEqual(4, sum(1 for _, ch, data, _ in self.fw.uplink if ch == 0 and data == b'\x01'))

    def test_eagain_until_timeout(self):
        self.fw.eagain_count = 1000
        with self.assertRaises(CrazyflieApiserviceError) as cm:
            self.sut.endpoints(timeout=0.1)
        self.assertEqual(FirmwareErrno.EAGAIN, cm.exception.errno)

    def test_crc_mismatch_raises_and_is_not_cached(self):
        # Fixture
        self.fw.crc_offset = 1

        # Test
        with self.assertRaises(UnexpectedResponseError):
            self.sut.endpoints()
        self.fw.crc_offset = 0

        # Assert
        self.assertEqual(2, len(self.sut.endpoints()))

    def test_unknown_endpoint_path(self):
        with self.assertRaises(UnknownEndpointError):
            self.sut.endpoint('deck:nope')

    def test_protocol_13_1_finds_endpoints(self):
        # Fixture
        self.cf.protocol_version = ProtocolVersion(13, 1)

        # Test
        endpoints = self.sut.endpoints()

        # Assert
        self.assertEqual(2, len(endpoints))

    def test_protocol_13_0_gives_empty_catalog(self):
        # Fixture
        self.cf.protocol_version = ProtocolVersion(13, 0)

        # Test
        endpoints = self.sut.endpoints()

        # Assert
        self.assertEqual([], endpoints)
        self.assertIsNone(self.sut.info())
        self.assertEqual([], self.fw.uplink)
        with self.assertRaises(UnknownEndpointError):
            self.sut.endpoint('deck:bcCam')

    def test_not_connected(self):
        self.cf.link = None
        with self.assertRaises(ApiserviceDisconnectedError):
            self.sut.endpoints()
        self.assertEqual([], self.fw.uplink)

    def test_tunnel_traffic_before_reset_answer_is_dropped(self):
        # Fixture: an earlier client's response arrives just before the RESET answer
        self.fw.before_reset_answer = b'\x80\x01\x00\x81\x00\x10\x01\x05'

        # Test
        with self.assertLogs('cflib.crazyflie.apiservice', level='DEBUG') as logs:
            self.assertEqual(80, self.cam().get('stream.mjpeg_quality'))

        # Assert
        self.assertTrue(any('before RESET' in line for line in logs.output))

    def test_no_answer_times_out(self):
        self.fw.port_callback = lambda pk: None
        with self.assertRaises(ApiserviceTimeoutError):
            self.sut.endpoints(timeout=0.1)


class EndpointStatusTest(ApiserviceTestBase):

    def test_status(self):
        # Fixture
        self.fw.limits[1] = (64, 128)

        # Test
        status = self.cam().status()

        # Assert
        self.assertEqual(EndpointStatus(True, 64, 128), status)
        self.assertEqual((CRTPPort.APISERVICE, 1, b'\x00\x01', (0x00,)), self.fw.uplink[-1])

    def test_is_ready(self):
        cam = self.cam()
        self.assertTrue(cam.is_ready())
        self.fw.ready[1] = False
        self.assertFalse(cam.is_ready())


class RequestTest(ApiserviceTestBase):

    def test_get(self):
        # Fixture
        cam = self.cam()

        # Test
        typed = cam.get_typed('stream.mjpeg_quality')

        # Assert
        self.assertEqual(TypedValue(ValueType.U8, 80), typed)
        self.assertEqual(80, cam.get('stream.mjpeg_quality'))
        tunnel = self.fw.tunnel_uplink()
        request_id = tunnel[0][3]
        self.assertEqual(b'\x80\x01\x01' + bytes((request_id,)) + b'\x14stream.mjpeg_quality', tunnel[0])
        # Never sent with an expected reply
        self.assertTrue(all(reply == () for _, ch, _, reply in self.fw.uplink if ch == 2))

    def test_set_in_two_fragments(self):
        # Fixture
        cam = self.cam()

        # Test
        cam.set('wifi.ssid', 'a' * 32)

        # Assert
        tunnel = self.fw.tunnel_uplink()
        self.assertEqual(2, len(tunnel))
        self.assertEqual(0x00, tunnel[0][0])
        self.assertEqual(30, len(tunnel[0]))
        self.assertEqual(b'\x81' + b'a' * 18, tunnel[1])
        endpoint_id, request = self.fw.requests[0]
        self.assertEqual(1, endpoint_id)
        self.assertEqual(b'\x02' + request[1:2] + b'\x09wifi.ssid\x20\x20' + b'a' * 32, request)
        self.assertEqual('a' * 32, cam.get('wifi.ssid'))

    def test_set_int_with_type(self):
        cam = self.cam()
        cam.set('stream.mjpeg_quality', 81, ValueType.U8)
        self.assertEqual(TypedValue(ValueType.U8, 81), cam.get_typed('stream.mjpeg_quality'))

    def test_set_int_without_type_sends_nothing(self):
        cam = self.cam()
        with self.assertRaises(TypeError):
            cam.set('stream.mjpeg_quality', 81)
        with self.assertRaises(ValueError):
            cam.set('stream.mjpeg_quality', 300, ValueType.U8)
        self.assertEqual([], self.fw.tunnel_uplink())

    def test_cmd(self):
        # Fixture
        def handler(endpoint_id, request):
            if request[-1:] == b'v':
                return [(0, value(request, encode_value('done')))]
            return [(0, ok(request))]
        self.fw.handler = handler
        cam = self.cam()

        # Test
        # Assert
        self.assertIsNone(cam.cmd('a.go'))
        self.assertEqual('done', cam.cmd('a.v'))
        self.assertEqual(b'\x03', self.fw.requests[0][1][:1])

    def test_request_raw_sets_request_id_and_returns_whole_response(self):
        # Fixture
        cam = self.cam()

        # Test
        response = cam.request_raw(b'\x01\xee\x04nope')

        # Assert
        request = self.fw.requests[0][1]
        self.assertEqual(request[1], response[1])
        self.assertEqual(b'\x82', response[:1])

    def test_ids_walk_forward(self):
        cam = self.cam()
        for _ in range(3):
            cam.get('stream.mjpeg_quality')
        ids = [request[1] for _, request in self.fw.requests]
        self.assertEqual(3, len(set(ids)))

    def test_notify_is_ignored(self):
        # Fixture
        def handler(endpoint_id, request):
            notify = b'\xc0\x03a.b\x10\x01\x01'
            return [(0, notify), (0, value(request, encode_value(None)))]
        self.fw.handler = handler

        # Test
        # Assert
        self.assertIsNone(self.cam().get('a.b'))

    def test_too_large_for_the_bridge(self):
        cam = self.cam()
        with self.assertRaises(MessageTooLargeError):
            cam.set('a', b'x' * 252)
        self.assertEqual([], self.fw.tunnel_uplink())

    def test_too_large_for_the_endpoint_once_its_limits_are_known(self):
        # Fixture
        self.fw.limits[1] = (64, 64)
        cam = self.cam()
        cam.status()

        # Test
        with self.assertRaises(MessageTooLargeError):
            cam.set('a', b'x' * 60)

        # Assert
        self.assertEqual([], self.fw.tunnel_uplink())

    def test_default_timeout_is_3_s_and_global(self):
        self.assertEqual(3.0, self.sut.default_timeout)
        cam = self.cam()
        self.fw.handler = lambda endpoint_id, request: HOLD
        self.sut.default_timeout = 0.05
        start = time.monotonic()
        with self.assertRaises(ApiserviceTimeoutError):
            cam.get('a')
        self.assertLess(time.monotonic() - start, 1.0)


class ErrorMappingTest(ApiserviceTestBase):

    def _fail_with(self, status):
        self.fw.handler = lambda endpoint_id, request: [(status, request[:2])]

    def test_endpoint_not_ready(self):
        self.fw.ready[1] = False
        with self.assertRaises(EndpointNotReadyError):
            self.cam().get('stream.mjpeg_quality')

    def test_unknown_endpoint(self):
        self._fail_with(FirmwareErrno.ENOENT)
        with self.assertRaises(UnknownEndpointError):
            self.cam().get('a')

    def test_errno_outcome(self):
        cases = [
            (FirmwareErrno.EINVAL, True),
            (FirmwareErrno.EBADMSG, True),
            (FirmwareErrno.EIO, True),
            (FirmwareErrno.EMSGSIZE, False),
            (FirmwareErrno.EPROTO, False),
            (FirmwareErrno.ECONNRESET, False),
            (FirmwareErrno.ETIMEDOUT, False),
            (99, False),
        ]
        cam = self.cam()
        for status, outcome_known in cases:
            with self.subTest(status=status):
                self._fail_with(status)
                with self.assertRaises(CrazyflieApiserviceError) as cm:
                    cam.get('a')
                self.assertEqual(status, cm.exception.errno)
                self.assertEqual(outcome_known, cm.exception.outcome_known)

    def test_apiservice_error(self):
        with self.assertRaises(EndpointError) as cm:
            self.cam().get('no.such.path')
        self.assertEqual(ApiserviceErrorCode.UNKNOWN_PATH, cm.exception.code)
        self.assertEqual('no such path', cm.exception.detail)

    def test_access_denied_is_a_trusted_link_required_error(self):
        # Chosen by the code, whatever the detail
        for detail in (b'trusted link required', b'', b'anything'):
            with self.subTest(detail=detail):
                self.fw.handler = lambda endpoint_id, request: [
                    (0, error(request, ApiserviceErrorCode.ACCESS_DENIED, detail))]
                with self.assertRaises(TrustedLinkRequiredError) as cm:
                    self.cam().set('wifi.ssid', b'lab')
                self.assertIsInstance(cm.exception, EndpointError)
                self.assertEqual(ApiserviceErrorCode.ACCESS_DENIED, cm.exception.code)
                self.assertEqual(detail.decode(), cm.exception.detail)
                self.assertIn('USB', str(cm.exception))

    def test_access_denied_of_a_secret_set_is_a_trusted_link_required_error(self):
        self.fw.handler = lambda endpoint_id, request: [
            (0, error(request, ApiserviceErrorCode.ACCESS_DENIED, b'trusted link required'))]
        with self.assertRaises(TrustedLinkRequiredError):
            self.cam()._set('wifi.password', 'secret', None, None, secret=True)

    def test_unknown_apiservice_error_code_stays_int(self):
        self.fw.handler = lambda endpoint_id, request: [(0, error(request, 0x42))]
        with self.assertRaises(EndpointError) as cm:
            self.cam().get('a')
        self.assertEqual(0x42, cm.exception.code)

    def test_unexpected_response(self):
        self.fw.handler = lambda endpoint_id, request: [(0, ok(request))]
        with self.assertRaises(UnexpectedResponseError):
            self.cam().get('a')
        self.fw.handler = lambda endpoint_id, request: [(0, value(request, encode_value(None)))]
        with self.assertRaises(UnexpectedResponseError):
            self.cam().set('a', None)


class TimeoutAndBusyTest(ApiserviceTestBase):

    def test_timeout_then_late_answer(self):
        # Fixture
        cam = self.cam()
        self.fw.handler = lambda endpoint_id, request: HOLD

        # Test
        with self.assertRaises(ApiserviceTimeoutError):
            cam.get('stream.mjpeg_quality', timeout=0.1)
        late_id = self.fw.held[0][1][1]

        # The next request does not reuse the abandoned ID
        self.fw.handler = None
        self.assertEqual(80, cam.get('stream.mjpeg_quality'))
        self.assertNotEqual(late_id, self.fw.requests[1][1][1])

        # The late answer is dropped and clears the abandoned ID
        self.fw.answer(1, 0, bytes((0x81, late_id)) + encode_value(1, ValueType.U8))
        self.assertTrue(wait_until(lambda: (1, late_id) not in self.sut._session.abandoned))
        self.assertEqual(80, cam.get('stream.mjpeg_quality'))

    def test_enobufs_is_retried(self):
        # Fixture
        answers = [FirmwareErrno.ENOBUFS, FirmwareErrno.ENOBUFS]

        def handler(endpoint_id, request):
            if answers:
                return [(answers.pop(), request[:2])]
            return [(0, value(request, encode_value(7, ValueType.U8)))]
        self.fw.handler = handler

        # Test
        actual = self.cam().get('a')

        # Assert
        self.assertEqual(7, actual)
        self.assertEqual(3, len(self.fw.requests))

    def _record_retry_waits(self):
        """Make the retry waits instant, and return the list of their intervals"""
        session = self.sut._session
        closed_event = session.closed_event
        waits = []

        class RecordingEvent:
            def wait(self, timeout=None):
                waits.append(timeout)
                return closed_event.is_set()

            def __getattr__(self, name):
                return getattr(closed_event, name)
        session.closed_event = RecordingEvent()
        return waits

    def test_enobufs_retries_back_off_and_succeed(self):
        # Fixture
        cam = self.cam()
        waits = self._record_retry_waits()
        answers = [FirmwareErrno.ENOBUFS] * 8

        def handler(endpoint_id, request):
            if answers:
                return [(answers.pop(), request[:2])]
            return [(0, value(request, encode_value(7, ValueType.U8)))]
        self.fw.handler = handler

        # Test
        actual = cam.get('a', timeout=10)

        # Assert
        self.assertEqual(7, actual)
        self.assertEqual(9, len(self.fw.requests))
        self.assertEqual([0.01, 0.02, 0.04, 0.08, 0.16, 0.2, 0.2, 0.2], [round(w, 6) for w in waits])

    def test_ebusy_retries_do_not_back_off(self):
        # Fixture
        cam = self.cam()
        waits = self._record_retry_waits()
        answers = [FirmwareErrno.EBUSY] * 4

        def handler(endpoint_id, request):
            if answers:
                return [(answers.pop(), request[:2])]
            return [(0, ok(request))]
        self.fw.handler = handler

        # Test
        cam.set('a', True, timeout=10)

        # Assert
        self.assertEqual([0.01] * 4, waits)

    def test_enobufs_retry_never_waits_past_the_deadline(self):
        # Fixture
        self.fw.handler = lambda endpoint_id, request: [(FirmwareErrno.ENOBUFS, request[:2])]
        cam = self.cam()

        # Test
        start = time.monotonic()
        with self.assertRaises(ApiserviceBusyError):
            cam.get('a', timeout=0.5)

        # Assert
        self.assertLess(time.monotonic() - start, 0.7)
        self.assertGreater(len(self.fw.requests), 1)

    def test_ebusy_is_retried_with_a_new_id(self):
        # Fixture
        def handler(endpoint_id, request):
            if len(self.fw.requests) == 1:
                return [(FirmwareErrno.EBUSY, request[:2])]
            return [(0, ok(request))]
        self.fw.handler = handler

        # Test
        self.cam().set('a', True)

        # Assert
        self.assertEqual(2, len(self.fw.requests))
        self.assertNotEqual(self.fw.requests[0][1][1], self.fw.requests[1][1][1])

    def test_busy_at_the_timeout(self):
        self.fw.handler = lambda endpoint_id, request: [(FirmwareErrno.ENOBUFS, request[:2])]
        with self.assertRaises(ApiserviceBusyError):
            self.cam().get('a', timeout=0.1)
        self.assertGreater(len(self.fw.requests), 1)


class SubmitTest(ApiserviceTestBase):

    def _submit(self, endpoint, message):
        done = threading.Event()
        result = {}

        def callback(error, response):
            result['error'] = error
            result['response'] = response
            result['thread'] = threading.current_thread()
            done.set()
        endpoint.submit(message, callback)
        return done, result

    def test_submit(self):
        # Test
        done, result = self._submit(self.cam(), b'\x01\x00\x14stream.mjpeg_quality')

        # Assert
        self.assertTrue(done.wait(1))
        self.assertIsNone(result['error'])
        self.assertEqual(b'\x81', result['response'][:1])
        self.assertIs(self.fw, result['thread'])

    def test_submit_reports_busy_at_once(self):
        # Fixture
        self.fw.handler = lambda endpoint_id, request: [(FirmwareErrno.ENOBUFS, request[:2])]

        # Test
        done, result = self._submit(self.cam(), b'\x01\x00\x01a')

        # Assert
        self.assertTrue(done.wait(1))
        self.assertIsInstance(result['error'], ApiserviceBusyError)
        time.sleep(0.05)
        self.assertEqual(1, len(self.fw.requests))

    def test_submit_raises_busy_when_all_slots_are_in_flight(self):
        # Fixture
        self.fw.handler = lambda endpoint_id, request: HOLD
        cam = self.cam()
        for _ in range(4):
            self._submit(cam, b'\x01\x00\x01a')

        # Test
        # Assert
        with self.assertRaises(ApiserviceBusyError):
            self._submit(cam, b'\x01\x00\x01a')

    def test_out_of_order_responses(self):
        # Fixture
        self.fw.handler = lambda endpoint_id, request: HOLD
        cam = self.cam()
        first = self._submit(cam, b'\x01\x00\x05first')
        second = self._submit(cam, b'\x01\x00\x06second')
        self.assertTrue(wait_until(lambda: len(self.fw.held) == 2))

        # Test
        for endpoint_id, request in reversed(self.fw.held):
            path = request[3:].decode()
            self.fw.answer(endpoint_id, 0, value(request, encode_value(path)))

        # Assert
        for (done, result), path in [(first, 'first'), (second, 'second')]:
            self.assertTrue(done.wait(1))
            self.assertEqual(path, decode_value(result['response'][2:]).value)

    def test_blocking_calls_from_threads_out_of_order(self):
        # Fixture
        self.fw.handler = lambda endpoint_id, request: HOLD
        cam = self.cam()
        results = {}

        def get(path):
            results[path] = cam.get(path)
        threads = [threading.Thread(target=get, args=(p,)) for p in ('a.one', 'a.two')]
        for t in threads:
            t.start()
        self.assertTrue(wait_until(lambda: len(self.fw.held) == 2))

        # Test
        for endpoint_id, request in reversed(self.fw.held):
            self.fw.answer(endpoint_id, 0, value(request, encode_value(request[3:].decode())))
        for t in threads:
            t.join(1)

        # Assert
        self.assertEqual({'a.one': 'a.one', 'a.two': 'a.two'}, results)

    def test_blocking_call_from_incoming_thread_raises(self):
        # Fixture
        cam = self.cam()
        result = {}
        done = threading.Event()

        def on_incoming_thread():
            try:
                cam.get('stream.mjpeg_quality')
            except Exception as e:
                result['error'] = e
            done.set()

        # Test
        self.fw.run_on_thread(on_incoming_thread)

        # Assert
        self.assertTrue(done.wait(1))
        self.assertIsInstance(result['error'], RuntimeError)


class DisconnectTest(ApiserviceTestBase):

    def test_disconnect_wakes_waiting_calls(self):
        # Fixture
        cam = self.cam()
        self.fw.handler = lambda endpoint_id, request: HOLD
        errors = []

        def get():
            try:
                cam.get('a', timeout=5)
            except Exception as e:
                errors.append(e)
        thread = threading.Thread(target=get)
        thread.start()
        submitted = threading.Event()
        submit_errors = []
        cam.submit(b'\x01\x00\x01b', lambda error, response: (submit_errors.append(error), submitted.set()))
        self.assertTrue(wait_until(lambda: len(self.fw.held) == 2))

        # Test
        start = time.monotonic()
        self.cf.disconnected.call('radio://0/80/2M')
        thread.join(1)

        # Assert
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(1, len(errors))
        self.assertIsInstance(errors[0], ApiserviceDisconnectedError)
        self.assertTrue(submitted.wait(1))
        self.assertIsInstance(submit_errors[0], ApiserviceDisconnectedError)

    def test_disconnect_clears_the_catalog(self):
        # Fixture
        cam = self.cam()

        # Test
        self.cf.connection_lost.call('radio://0/80/2M', 'lost')

        # Assert
        with self.assertRaises(ApiserviceDisconnectedError):
            cam.get('stream.mjpeg_quality')
        self.fw.uplink.clear()
        self.assertEqual(2, len(self.sut.endpoints()))
        self.assertEqual(b'\x02', self.fw.uplink[0][2])

    def test_disconnect_wakes_catalog_read(self):
        # Fixture
        self.fw.port_callback = lambda pk: None
        errors = []

        def endpoints():
            try:
                self.sut.endpoints(timeout=5)
            except Exception as e:
                errors.append(e)
        thread = threading.Thread(target=endpoints)
        thread.start()
        self.assertTrue(wait_until(lambda: len(self.fw.uplink) == 1))

        # Test
        self.cf.disconnected.call('radio://0/80/2M')
        thread.join(1)

        # Assert
        self.assertIsInstance(errors[0], ApiserviceDisconnectedError)


def notify_body(path, value_, value_type=None):
    return b'\xc0' + encode_path(path) + encode_value(value_, value_type)


class SetNotifyTest(ApiserviceTestBase):

    def test_enable_and_disable(self):
        # Fixture
        cam = self.cam()

        # Test
        cam.set_notify(True)

        # Assert
        self.assertEqual((CRTPPort.APISERVICE, 1, b'\x01\x01\x01', (0x01,)), self.fw.uplink[-1])
        self.assertEqual({1}, self.fw.notify_enabled)

        # Test
        cam.set_notify(False)

        # Assert
        self.assertEqual((CRTPPort.APISERVICE, 1, b'\x01\x01\x00', (0x01,)), self.fw.uplink[-1])
        self.assertEqual(set(), self.fw.notify_enabled)

    def test_adding_a_callback_does_not_enable_forwarding(self):
        # Fixture
        cam = self.cam()
        sent = len(self.fw.uplink)

        # Test
        cam.notified.add_callback(lambda path, value: None)
        cam.notify_lost.add_callback(lambda dropped: None)

        # Assert
        self.assertEqual(sent, len(self.fw.uplink))
        self.assertEqual(set(), self.fw.notify_enabled)

    def test_enosys(self):
        # Fixture
        self.fw.notify_supported = False
        cam = self.cam()

        # Test
        with self.assertRaises(CrazyflieApiserviceError) as cm:
            cam.set_notify(True)

        # Assert
        self.assertEqual(FirmwareErrno.ENOSYS, cm.exception.errno)
        self.assertTrue(cm.exception.outcome_known)

    def test_einval(self):
        self.fw.set_notify_errors = [FirmwareErrno.EINVAL]
        with self.assertRaises(CrazyflieApiserviceError) as cm:
            self.cam().set_notify(True)
        self.assertEqual(FirmwareErrno.EINVAL, cm.exception.errno)

    def test_eagain_is_retried(self):
        # Fixture
        self.fw.set_notify_errors = [FirmwareErrno.EAGAIN, FirmwareErrno.EAGAIN]
        cam = self.cam()

        # Test
        cam.set_notify(True)

        # Assert
        self.assertEqual(3, sum(1 for _, ch, data, _ in self.fw.uplink if ch == 1 and data[0] == 0x01))
        self.assertEqual({1}, self.fw.notify_enabled)

    def test_unknown_endpoint_id(self):
        # Fixture
        cam = self.cam()
        self.fw.paths = self.fw.paths[:1]

        # Test
        # Assert
        with self.assertRaises(UnknownEndpointError):
            cam.set_notify(True)

    def test_from_incoming_thread_raises(self):
        # Fixture
        cam = self.cam()
        result = {}

        def on_incoming_thread():
            try:
                cam.set_notify(True)
            except Exception as e:
                result['error'] = e

        # Test
        self.fw.run_on_thread(on_incoming_thread)
        self.fw.flush()

        # Assert
        self.assertIsInstance(result['error'], RuntimeError)

    def test_after_disconnect_raises(self):
        cam = self.cam()
        self.cf.disconnected.call('radio://0/80/2M')
        with self.assertRaises(ApiserviceDisconnectedError):
            cam.set_notify(True)


class NotifyTest(ApiserviceTestBase):

    def _collect(self, caller):
        received = []
        caller.add_callback(lambda *args: received.append((args, threading.current_thread())))
        return received

    def _subscribed_cam(self):
        cam = self.cam()
        received = self._collect(cam.notified)
        cam.set_notify(True)
        return cam, received

    def test_notify_reaches_the_callback(self):
        # Fixture
        cam, received = self._subscribed_cam()

        # Test: the worked example packet, endpoint 1, stream.fps_max u8 15
        self.fw.send_raw(2, b'\x80\x01\x00\xc0\x0estream.fps_max\x10\x01\x0f')
        self.fw.flush()

        # Assert
        self.assertEqual([(('stream.fps_max', 15), self.fw)], received)
        self.assertIs(int, type(received[0][0][1]))

    def test_notify_in_several_fragments(self):
        # Fixture
        cam, received = self._subscribed_cam()
        path = 'wifi.' + 'a' * 40
        body = notify_body(path, 'b' * 50)
        self.assertGreater(len(fragment(b'\x01\x00' + body)), 2)

        # Test
        self.fw.notify(1, body)
        self.fw.flush()

        # Assert
        self.assertEqual([((path, 'b' * 50), self.fw)], received)

    def test_not_forwarded_until_enabled(self):
        # Fixture
        received = self._collect(self.cam().notified)

        # Test
        self.fw.notify(1, notify_body('a', True))
        self.fw.flush()

        # Assert
        self.assertEqual([], received)

    def test_malformed_notify_is_skipped(self):
        # Fixture
        cam, received = self._subscribed_cam()
        malformed = [
            b'\xc0',                                  # no path
            b'\xc0\x00\x10\x01\x01',                  # empty path
            b'\xc0\x02a\xff\x10\x01\x01',             # path not ASCII
            b'\xc0\x05a.b',                           # path past the end
            b'\xc0\x03a.b',                           # no value
            b'\xc0\x03a.b\x10\x02\x01',               # value past the end
            b'\xc0\x03a.b\x10\x02\x01\x00',           # u8 with len 2
            b'\xc0\x03a.b\x10\x01\x01\x00',           # trailing byte
        ]

        # Test
        with self.assertLogs('cflib.crazyflie.apiservice', level='WARNING') as logs:
            for body in malformed:
                self.fw.notify(1, body)
            self.fw.notify(1, notify_body('a.b', 7, ValueType.U8))
            self.fw.flush()

        # Assert
        self.assertEqual([(('a.b', 7), self.fw)], received)
        self.assertEqual(len(malformed), len(logs.output))
        self.assertTrue(all('malformed NOTIFY' in line for line in logs.output))

    def test_unknown_kind_is_ignored(self):
        # Fixture
        cam, received = self._subscribed_cam()

        # Test
        with self.assertLogs('cflib.crazyflie.apiservice', level='DEBUG') as logs:
            self.fw.notify(1, b'\xc1\x03a.b\x10\x01\x01')
            self.fw.notify(1, b'\xff')
            self.fw.notify(1, notify_body('a.b', None))
            self.fw.flush()

        # Assert
        self.assertEqual([(('a.b', None), self.fw)], received)
        self.assertEqual(2, sum('kind 0x' in line for line in logs.output))

    def test_notify_for_unknown_endpoint_is_dropped(self):
        # Fixture
        cam, received = self._subscribed_cam()

        # Test
        with self.assertLogs('cflib.crazyflie.apiservice', level='DEBUG') as logs:
            self.fw.answer(5, 0, notify_body('a.b', True))
            self.fw.flush()

        # Assert
        self.assertEqual([], received)
        self.assertTrue(any('unknown endpoint 5' in line for line in logs.output))

    def test_notify_goes_to_its_endpoint_only(self):
        # Fixture
        cam, received = self._subscribed_cam()
        stm32 = self.sut.endpoint('cf:stm32')
        stm32_received = self._collect(stm32.notified)
        stm32.set_notify(True)

        # Test
        self.fw.notify(0, notify_body('x', 1, ValueType.U16))
        self.fw.flush()

        # Assert
        self.assertEqual([], received)
        self.assertEqual([(('x', 1), self.fw)], stm32_received)

    def test_failing_callback_does_not_stop_dispatch(self):
        # Fixture
        cam = self.cam()

        def fail(path, value_):
            raise ValueError('callback bug')
        cam.notified.add_callback(fail)
        received = self._collect(cam.notified)
        cam.set_notify(True)

        # Test
        with self.assertLogs('cflib.crazyflie.apiservice', level='ERROR') as logs:
            self.fw.notify(1, notify_body('a', 1, ValueType.U8))
            self.fw.notify(1, notify_body('a', 2, ValueType.U8))
            self.fw.flush()

        # Assert
        self.assertEqual([('a', 1), ('a', 2)], [args for args, _ in received])
        self.assertEqual(2, len(logs.output))
        self.assertTrue(self.fw.is_alive())
        self.assertEqual(80, cam.get('stream.mjpeg_quality'))

    def test_notify_lost(self):
        # Fixture
        cam = self.cam()
        lost = self._collect(cam.notify_lost)

        # Test
        self.fw.notify_lost(1, 7)
        self.fw.notify_lost(1, 255, trailer=b'\x00\x00')  # trailing bytes from a later version
        self.fw.flush()

        # Assert
        self.assertEqual([((7,), self.fw), ((255,), self.fw)], lost)

    def test_unknown_or_bad_events_are_ignored(self):
        # Fixture
        cam = self.cam()
        lost = self._collect(cam.notify_lost)

        # Test
        with self.assertLogs('cflib.crazyflie.apiservice', level='DEBUG'):
            self.fw.send_raw(3, b'\x00\x01\x02')    # reserved STATE event
            self.fw.send_raw(3, b'\x7f\x01\x02')    # unknown event
            self.fw.send_raw(3, b'\x01\x01')        # short NOTIFY_LOST
            self.fw.send_raw(3, b'')
            self.fw.notify_lost(9, 1)              # unknown endpoint
            self.fw.notify_lost(1, 3)
            self.fw.flush()

        # Assert
        self.assertEqual([((3,), self.fw)], lost)

    def test_callers_are_shared_by_path(self):
        # Fixture
        cam = self.cam()
        stm32 = self.sut.endpoint('cf:stm32')

        # Test
        again = self.sut.endpoints()[1]

        # Assert
        self.assertIs(cam.notified, again.notified)
        self.assertIs(cam.notify_lost, again.notify_lost)
        self.assertIsNot(cam.notified, stm32.notified)
        self.assertIsNot(cam.notified, cam.notify_lost)

    def test_callbacks_survive_a_reconnect_but_forwarding_does_not(self):
        # Fixture
        cam, received = self._subscribed_cam()
        lost = self._collect(cam.notify_lost)
        self.fw.notify(1, notify_body('a', 1, ValueType.U8))
        self.fw.flush()

        # Test
        self.cf.connection_lost.call('radio://0/80/2M', 'lost')
        rebuilt = self.cam()
        self.fw.notify(1, notify_body('a', 2, ValueType.U8))
        self.fw.flush()

        # Assert: a new endpoint object, the same callers, forwarding off
        self.assertIsNot(cam, rebuilt)
        self.assertIs(cam.notified, rebuilt.notified)
        self.assertIs(cam.notify_lost, rebuilt.notify_lost)
        self.assertEqual([('a', 1)], [args for args, _ in received])

        # Test
        rebuilt.set_notify(True)
        self.fw.notify(1, notify_body('a', 3, ValueType.U8))
        self.fw.notify_lost(1, 2)
        self.fw.flush()

        # Assert
        self.assertEqual([('a', 1), ('a', 3)], [args for args, _ in received])
        self.assertEqual([(2,)], [args for args, _ in lost])

    def test_protocol_13_0_ignores_notifications(self):
        # Fixture
        self.cf.protocol_version = ProtocolVersion(13, 0)
        self.assertEqual([], self.sut.endpoints())

        # Test
        self.fw.send_raw(2, b'\x80\x01\x00\xc0\x01a\x10\x01\x01')
        self.fw.notify_lost(1, 1)
        self.fw.flush()

        # Assert
        self.assertTrue(self.fw.is_alive())
        self.assertEqual([], self.fw.uplink)


class ContractTest(ApiserviceTestBase):

    PATHS = ['cf:stm32', 'deck:bcCam', 'deck:other']

    def setUp(self):
        super().setUp()
        self.fw.contracts[0] = []
        self.fw.contracts[1] = [('wifi', 'bitcraze.wifi', 1, 2, 0x01), ('stream', 'bitcraze.mjpeg', 0, 1)]
        self.fw.contracts[2] = [('radio', 'bitcraze.radio', 1, 0)]
        self.fw.values[(1, 'wifi.ssid')] = encode_value('lab')

    def contract_requests(self, endpoint_id):
        """(kind, path, argument) of the contract reads sent to an endpoint"""
        found = []
        for request_endpoint, request in self.fw.requests:
            path = request[3:3 + request[2]].decode()
            if request_endpoint == endpoint_id and path.startswith('meta.schema_module'):
                rest = request[3 + request[2]:]
                found.append((request[0], path, decode_value(rest).value if rest else None))
        return found

    def test_schema_modules_are_read_by_index(self):
        # Test
        actual = self.cam().schema_modules()

        # Assert
        self.assertEqual([SchemaModule('wifi', 'bitcraze.wifi', 1, 2, 0x01),
                          SchemaModule('stream', 'bitcraze.mjpeg', 0, 1, 0)], actual)
        self.assertTrue(actual[0].trusted_write)
        self.assertFalse(actual[1].trusted_write)
        self.assertEqual([(0x01, 'meta.schema_module_count', None), (0x03, 'meta.schema_module', 0),
                          (0x03, 'meta.schema_module', 1)], self.contract_requests(1))

    def test_unknown_flag_bits_are_kept(self):
        self.fw.contracts[1] = [('wifi', 'bitcraze.wifi', 1, 2, 0xfe)]
        module = self.cam().schema_modules()[0]
        self.assertEqual(0xfe, module.flags)
        self.assertFalse(module.trusted_write)

    def test_schema_modules_are_read_once_per_connection(self):
        # Fixture
        self.sut.contract('bitcraze.wifi@1.0')
        self.fw.contracts[1] = [('net', 'bitcraze.wifi', 1, 2)]

        # Test
        cached = self.sut.contract('bitcraze.wifi@1.0')
        self.cam().refresh_contracts()
        refreshed = self.sut.contract('bitcraze.wifi@1.0')

        # Assert
        self.assertEqual('wifi', cached.namespace)
        self.assertEqual('net', refreshed.namespace)
        self.assertEqual(2, self.contract_requests(1).count((0x01, 'meta.schema_module_count', None)))

    def test_refresh_contracts_of_every_endpoint(self):
        # Fixture
        self.sut.contracts()
        self.fw.contracts[2] = [('wlan', 'bitcraze.wifi', 1, 4)]

        # Test
        self.sut.refresh_contracts()

        # Assert
        with self.assertRaises(AmbiguousContractError):
            self.sut.contract('bitcraze.wifi@1.0')

    def test_schema_modules_are_read_again_after_a_reconnect(self):
        # Fixture
        self.sut.contract('bitcraze.wifi@1.0')
        self.fw.contracts[1] = [('net', 'bitcraze.wifi', 1, 2)]

        # Test
        self.sut._disconnected()
        wifi = self.sut.contract('bitcraze.wifi@1.0')

        # Assert
        self.assertEqual('net', wifi.namespace)

    def test_a_failed_read_is_not_kept(self):
        # Fixture
        self.fw.ready[1] = False
        with self.assertRaises(EndpointNotReadyError):
            self.cam().schema_modules()
        self.fw.ready[1] = True

        # Test
        actual = self.cam().schema_modules()

        # Assert
        self.assertEqual(2, len(actual))

    def test_count_of_another_type(self):
        self.fw.contracts.pop(1)
        self.fw.values[(1, 'meta.schema_module_count')] = encode_value(b'\x01')
        with self.assertRaises(UnexpectedResponseError):
            self.cam().schema_modules()

    def test_malformed_entry(self):
        self.fw.contracts[1] = [('wi.fi', 'bitcraze.wifi', 1, 2)]
        with self.assertRaises(MalformedValueError):
            self.cam().schema_modules()

    def test_namespace_declared_twice(self):
        self.fw.contracts[1] = [('wifi', 'bitcraze.wifi', 1, 2), ('wifi', 'bitcraze.net', 1, 0)]
        with self.assertRaisesRegex(UnexpectedResponseError, 'twice'):
            self.cam().schema_modules()

    def test_contract_get_set_cmd_use_the_namespace(self):
        # Fixture
        wifi = self.sut.contract('bitcraze.wifi@1.0')

        # Test
        ssid = wifi.get('ssid')
        wifi.set('ssid', 'home')
        wifi.cmd('connect')
        result = wifi.get_typed('ssid')

        # Assert
        self.assertIsInstance(wifi, ContractBinding)
        self.assertEqual('deck:bcCam', wifi.endpoint.path)
        self.assertEqual('wifi', wifi.namespace)
        self.assertEqual('bitcraze.wifi', wifi.contract_id)
        self.assertEqual((1, 2), wifi.version)
        self.assertTrue(wifi.trusted_write)
        self.assertEqual('wifi.ssid', wifi.path('ssid'))
        self.assertEqual('lab', ssid)
        self.assertEqual(TypedValue(ValueType.STRING, 'home'), result)
        cmds = [request for endpoint_id, request in self.fw.requests
                if request[0] == 0x03 and not request[3:].startswith(b'meta.')]
        self.assertEqual([b'\x03' + cmds[0][1:2] + encode_path('wifi.connect')], cmds)

    def test_minor_too_low_is_not_found(self):
        # Test
        # Assert
        with self.assertRaises(ContractNotFoundError) as ctx:
            self.sut.contract('bitcraze.wifi@1.3')
        self.assertEqual([], ctx.exception.skipped)

    def test_major_0_needs_the_exact_minor(self):
        self.assertEqual('stream', self.sut.contract('bitcraze.mjpeg@0.1').namespace)
        with self.assertRaises(ContractNotFoundError):
            self.sut.contract('bitcraze.mjpeg@0.0')

    def test_unreadable_endpoints_are_skipped_and_listed(self):
        # Fixture
        self.fw.ready[2] = False
        del self.fw.contracts[0]

        # Test
        with self.assertLogs('cflib.crazyflie.apiservice', 'WARNING'):
            wifi = self.sut.contract('bitcraze.wifi@1.0')
        with self.assertRaises(ContractNotFoundError) as ctx, self.assertLogs('cflib.crazyflie.apiservice'):
            self.sut.contract('bitcraze.radio@1.0')

        # Assert
        self.assertEqual('deck:bcCam', wifi.endpoint.path)
        skipped = {endpoint.path: type(error) for endpoint, error in ctx.exception.skipped}
        self.assertEqual({'cf:stm32': EndpointError, 'deck:other': EndpointNotReadyError}, skipped)
        self.assertIn('deck:other', str(ctx.exception))

    def test_ambiguous(self):
        # Fixture
        self.fw.contracts[2] = [('wlan', 'bitcraze.wifi', 1, 4)]

        # Test
        with self.assertRaises(AmbiguousContractError) as ctx:
            self.sut.contract('bitcraze.wifi@1.0')
        found = self.sut.find_contracts('bitcraze.wifi@1.0')
        on_cam = self.cam().contract('bitcraze.wifi@1.0')

        # Assert
        self.assertEqual([('deck:bcCam', 'wifi'), ('deck:other', 'wlan')],
                         [(b.endpoint.path, b.namespace) for b in ctx.exception.matches])
        self.assertEqual([('deck:bcCam', 'wifi'), ('deck:other', 'wlan')],
                         [(b.endpoint.path, b.namespace) for b in found])
        self.assertEqual('wifi', on_cam.namespace)

    def test_contracts_lists_every_module(self):
        # Test
        actual = self.sut.contracts()

        # Assert
        self.assertEqual([('deck:bcCam', 'wifi'), ('deck:bcCam', 'stream'), ('deck:other', 'radio')],
                         [(b.endpoint.path, b.namespace) for b in actual])

    def test_endpoint_contract_not_found(self):
        with self.assertRaises(ContractNotFoundError):
            self.cam().contract('bitcraze.radio@1.0')

    def test_invalid_spec_sends_nothing(self):
        # Fixture
        self.sut.endpoints()
        sent = len(self.fw.uplink)

        # Test
        with self.assertRaises(ValueError):
            self.sut.contract('bitcraze.wifi')

        # Assert
        self.assertEqual(sent, len(self.fw.uplink))

    def test_empty_relative_path_raises(self):
        wifi = self.sut.contract('bitcraze.wifi@1.0')
        with self.assertRaises(ValueError):
            wifi.get('')

    def test_disconnect_during_search_raises(self):
        # Fixture
        self.sut.endpoints()

        def handler(endpoint_id, request):
            threading.Thread(target=self.sut._disconnected).start()
            return HOLD
        self.fw.handler = handler

        # Test
        # Assert
        with self.assertRaises(ApiserviceDisconnectedError):
            self.sut.contract('bitcraze.wifi@1.0')

    def test_namespace_notifications(self):
        # Fixture
        wifi = self.sut.contract('bitcraze.wifi@1.0')
        received = []
        wifi.notified.add_callback(lambda path, value_: received.append((path, value_)))
        wifi.set_notify(True)

        # Test
        self.fw.notify(1, notify_body('wifi.state', 2, ValueType.U8))
        self.fw.notify(1, notify_body('stream.fps', 2, ValueType.U8))
        self.fw.notify(1, notify_body('wifi', 3, ValueType.U8))
        self.fw.notify(2, notify_body('wifi.state', 4, ValueType.U8))
        self.fw.flush()

        # Assert
        self.assertEqual([('state', 2)], received)
        self.assertIs(wifi.notified, self.sut.contract('bitcraze.wifi@1.0').notified)
        self.assertIs(wifi.notify_lost, self.cam().notify_lost)


if __name__ == '__main__':
    unittest.main()

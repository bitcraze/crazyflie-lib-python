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
Tests of cf.apiservice.storage and stored() against a fake store on cf:stm32.
"""
import re
import struct
import threading
import time
import unittest
import zlib
from test.crazyflie.test_apiservice import ApiserviceTestBase
from test.crazyflie.test_apiservice import error
from test.crazyflie.test_apiservice import HOLD
from test.crazyflie.test_apiservice import ok
from test.crazyflie.test_apiservice import value
from test.crazyflie.test_apiservice import wait_until
from test.crazyflie.test_camera import full_values
from unittest import mock
from unittest.mock import Mock

from cflib.crazyflie.apiservice import ApiserviceBusyError
from cflib.crazyflie.apiservice import ApiserviceDisconnectedError
from cflib.crazyflie.apiservice import ApiserviceEndpoint
from cflib.crazyflie.apiservice import ApiserviceError
from cflib.crazyflie.apiservice import ApiserviceErrorCode
from cflib.crazyflie.apiservice import ApiserviceTimeoutError
from cflib.crazyflie.apiservice import ContractBinding
from cflib.crazyflie.apiservice import EndpointError
from cflib.crazyflie.apiservice import EndpointNotReadyError
from cflib.crazyflie.apiservice import FirmwareErrno
from cflib.crazyflie.apiservice import MessageTooLargeError
from cflib.crazyflie.apiservice import UnexpectedResponseError
from cflib.crazyflie.apiservice import UnknownEndpointError
from cflib.crazyflie.apiservice import ValueType
from cflib.crazyflie.apiservice_codec import _decode_path
from cflib.crazyflie.apiservice_codec import build_cmd
from cflib.crazyflie.apiservice_codec import build_set
from cflib.crazyflie.apiservice_codec import Contract
from cflib.crazyflie.apiservice_codec import ContractSpec
from cflib.crazyflie.apiservice_codec import ContractTarget
from cflib.crazyflie.apiservice_codec import decode_script_id
from cflib.crazyflie.apiservice_codec import decode_steps
from cflib.crazyflie.apiservice_codec import decode_value
from cflib.crazyflie.apiservice_codec import encode_script_id
from cflib.crazyflie.apiservice_codec import encode_step
from cflib.crazyflie.apiservice_codec import encode_value
from cflib.crazyflie.apiservice_codec import MessageKind
from cflib.crazyflie.apiservice_codec import NO_ARG
from cflib.crazyflie.apiservice_codec import script_id_of
from cflib.crazyflie.apiservice_codec import Step
from cflib.crazyflie.apiservice_codec import UnknownValue
from cflib.crazyflie.apiservice_storage import DEFAULT_RUN_TIMEOUT
from cflib.crazyflie.apiservice_storage import DEFAULT_STORE_TIMEOUT
from cflib.crazyflie.apiservice_storage import path_script_name
from cflib.crazyflie.apiservice_storage import PersistentStorageFullError
from cflib.crazyflie.apiservice_storage import RunResults
from cflib.crazyflie.apiservice_storage import ScriptInfo
from cflib.crazyflie.apiservice_storage import ScriptNotFoundError
from cflib.crazyflie.apiservice_storage import ScriptResults
from cflib.crazyflie.apiservice_storage import SettingNotStoredError
from cflib.crazyflie.apiservice_storage import SettingStoreUnknownError
from cflib.crazyflie.apiservice_storage import StepResult
from cflib.crazyflie.apiservice_storage import stored
from cflib.crazyflie.apiservice_storage import StoredScript
from cflib.crazyflie.apiservice_storage import StoreFullError
from cflib.crazyflie.apiservice_storage import StoreVersionError
from cflib.crazyflie.apiservice_storage import TargetAmbiguousError
from cflib.crazyflie.apiservice_storage import TargetOfflineError
from cflib.crazyflie.apiservice_storage import WriteInterruptedError
from cflib.crazyflie.apiservice_storage import WriteSessionLostError
from cflib.crazyflie.camera import Camera

STORE_ID = 0
CAM_ID = 1

# Golden vectors of the spec
STEP_AUTO_EXPOSURE = bytes.fromhex('1a020014' + b'camera.auto_exposure'.hex() + '010100')
STEP_EXPOSURE = bytes.fromhex('1602000f' + b'camera.exposure'.hex() + '12029001')


CONTRACTS_0_1 = [('storage', 'storage', 0, 1)]
CONTRACTS_0_2 = [('storage', 'storage', 0, 2)]
CONTRACTS_0_3 = [('storage', 'storage', 0, 3)]


def contract_entry(namespace, contract_id, major, minor, flags=0):
    """The value of CMD meta.contract for one entry"""
    return (bytes((len(namespace),)) + namespace.encode() + bytes((len(contract_id),)) + contract_id.encode()
            + bytes((major, minor, flags)))


class FakeStore:
    """The storage.* paths of cf:stm32, as the storage slice spec describes them.

    It serves storage 0.1, and the paths 0.2 adds (streamed writes,
    paged reads, storage.max_steps) when contracts gives a minor version
    of 2 or more, as the design note of large scripts describes them.
    """

    def __init__(self):
        self.max_script = 180
        self.budget = 1024
        # Records per storage.list answer, small to test paging
        self.page = 2
        # (target, name) -> steps bytes
        self.scripts = {}
        # (target, name) -> list of (step, endpoint_id, status, api_error) a run gives;
        # without an entry every step is OK on endpoint 1
        self.outcomes = {}
        self.last_results = {}
        self.write_error = None
        # Whether an endpoint path is registered and ready: writes and deletes need it
        self.is_online = lambda target: True
        # A contract target for one endpoint that several endpoints serve
        self.is_ambiguous = lambda target: False
        # Hold storage.run; while it is held (running), the store answers nothing else
        self.hold_run = False
        self.running = False
        # The contracts, (namespace, contract_id, major, minor[, flags]),
        # served by meta.contract_count and meta.contract
        self.contracts = CONTRACTS_0_1
        # 0.2: most steps of a script, room for steps in a storage.read answer
        self.max_steps = 40
        self.read_room = 248
        # 0.2: the open write session, a dict, and the last session token
        self.session = None
        self.token = 0
        # 0.2: path -> (code, detail) the store answers instead of serving it
        self.fail = {}
        # 0.2: bytes the persistent storage can still give a write, None
        # for plenty; a write that needs more is refused (not enough room)
        self.persistent_room = None
        # Type of the argument of the request being served
        self.arg_type = None
        # 0.2: called with the request of each write_chunk, and with the first
        # step index of each paged storage.read, before it is served
        self.on_chunk = None
        self.on_read = None
        # Added to the CRC storage.read gives, to test the check
        self.crc_offset = 0
        # Capacity of a reply: run-all leaves out the groups that do not fit
        self.response_limit = 252

    @property
    def streams(self):
        """True when the store serves 0.2: streamed writes and paged reads"""
        return any(contract[1] == 'storage' and contract[3] >= 2 for contract in self.contracts)

    def handle(self, request):
        kind = request[0]
        path, offset = _decode_path(request, 2)
        typed = decode_value(request[offset:]) if offset < len(request) else None
        arg = typed.value if typed is not None else NO_ARG
        self.arg_type = typed.type if typed is not None else None
        if path in self.fail:
            return error(request, *self.fail[path])
        if path.startswith('storage.write_') and not self.streams:
            return error(request, ApiserviceErrorCode.UNKNOWN_PATH, b'no such path')
        if kind == MessageKind.GET and path == 'storage.max_steps' and self.streams:
            return value(request, encode_value(self.max_steps, ValueType.U8))
        if kind == MessageKind.GET:
            if path == 'meta.contract_count':
                return value(request, encode_value(len(self.contracts), ValueType.U8))
            if path == 'storage.free':
                return value(request, encode_value(max(0, self.budget - self._used()), ValueType.U16))
            if path == 'storage.max_script':
                return value(request, encode_value(self.max_script, ValueType.U16))
            if path == 'storage.count':
                return value(request, encode_value(len(self.scripts), ValueType.U8))
        elif kind == MessageKind.CMD:
            if path == 'meta.contract':
                if not isinstance(arg, int) or arg >= len(self.contracts):
                    return error(request, ApiserviceErrorCode.INVALID_VALUE, b'index out of range')
                return value(request, encode_value(contract_entry(*self.contracts[arg])))
            handler = getattr(self, '_' + path.replace('.', '_'), None)
            if handler is not None and path.startswith('storage.'):
                return handler(request, arg)
        return error(request, ApiserviceErrorCode.UNKNOWN_PATH, b'no such path')

    def _ordered(self):
        # The firmware's replay order: contract targets for every endpoint, then for one,
        # then endpoint targets; by contract ID or path, version, then name
        def key(item):
            target, name = item[0]
            if isinstance(target, ContractTarget):
                return (0 if target.every else 1, target.contract_id.encode(), target.major, target.minor,
                        name.encode())
            return (2, target.encode(), 0, 0, name.encode())
        return sorted(self.scripts.items(), key=key)

    @staticmethod
    def _script(arg):
        target, name, end = decode_script_id(arg)
        return (target, name), arg[end:]

    @staticmethod
    def masked(steps):
        """The steps as storage.read returns them: secret TLVs replaced by a null TLV"""
        masked = b''
        offset = 0
        while offset < len(steps):
            step = steps[offset + 1:offset + 1 + steps[offset]]
            offset += 1 + steps[offset]
            path_end = 3 + step[2]
            if step[1] & 0x01 and len(step) > path_end:
                step = step[:path_end] + b'\x00\x00'
            masked += bytes((len(step),)) + step
        return masked

    def _storage_list(self, request, first):
        # CRC and size of the masked steps
        records = [(key, self.masked(steps)) for key, steps in self._ordered()[first:first + self.page]]
        data = b''.join(script_id_of(*key) + struct.pack('<IH', zlib.crc32(steps), len(steps))
                        for key, steps in records)
        return value(request, encode_value(data))

    def _storage_read(self, request, arg):
        key, rest = self._script(arg)
        masked = self.masked(self.scripts.get(key, b''))
        crc = (zlib.crc32(masked) + self.crc_offset) & 0xffffffff
        if self.streams and rest:
            # Paged: as many whole masked steps as fit, from step index rest[0]
            if len(rest) != 1:
                return error(request, ApiserviceErrorCode.INVALID_VALUE, b'trailing bytes after script_id')
            if self.on_read is not None:
                self.on_read(rest[0])
                masked = self.masked(self.scripts.get(key, b''))
                crc = (zlib.crc32(masked) + self.crc_offset) & 0xffffffff
            offset = 0
            for _ in range(rest[0]):
                if offset >= len(masked):
                    break
                offset += 1 + masked[offset]
            end = offset
            while end < len(masked) and end + 1 + masked[end] - offset <= self.read_room:
                end += 1 + masked[end]
            masked = masked[offset:end]
        elif self.streams and len(masked) > self.read_room:
            return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'script too large for one read')
        return value(request, encode_value(struct.pack('<I', crc) + masked))

    def _used(self, key=None, size=0):
        """Bytes of the budget used, with key at size, and the open session at its new size"""
        sizes = {k: len(steps) for k, steps in self.scripts.items()}
        if self.session is not None:
            sizes[self.session['key']] = self.session['size']
        if key is not None:
            sizes[key] = size
        return sum(sizes.values())

    def _check_room(self, request, key, size):
        """The error answer when the budget or the persistent storage has no room for size bytes of key"""
        if self._used(key, size) > self.budget:
            return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'storage full')
        if self.persistent_room is not None and len(script_id_of(*key)) + size > self.persistent_room:
            return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'not enough room in persistent storage')
        return None

    def _storage_write(self, request, arg):
        if self.write_error is not None:
            return error(request, *self.write_error)
        key, steps = self._script(arg)
        if self.streams and self.session is not None and self.session['key'] == key:
            # The script being written: the session ends only by itself
            return error(request, ApiserviceErrorCode.BUSY, b'script being written')
        # Same order of checks as the firmware: a delete is accepted whether
        # or not the target is online; a write with steps needs it online
        if steps:
            if len(steps) > self.max_script:
                return error(request, ApiserviceErrorCode.INVALID_VALUE, b'script too large')
            if self.streams and len(decode_steps(steps)) > self.max_steps:
                return error(request, ApiserviceErrorCode.INVALID_VALUE, b'too many steps')
            decode_steps(steps)
            if not self.is_online(key[0]):
                return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'target not online')
            if self.is_ambiguous(key[0]):
                return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'target ambiguous')
            refusal = self._check_room(request, key, len(steps))
            if refusal is not None:
                return refusal
            self.scripts[key] = steps
        else:
            self.scripts.pop(key, None)
        return ok(request)

    # 0.2 streamed writes, as the firmware answers them (protocol-notes.md)

    def _wrong_type(self, request, expected=ValueType.BYTES):
        if self.arg_type != expected:
            return error(request, ApiserviceErrorCode.UNSUPPORTED_VALUE_TYPE, b'')
        return None

    def _storage_write_begin(self, request, arg):
        refusal = self._wrong_type(request)
        if refusal is not None:
            return refusal
        if self.session is not None:
            # Another session is open: it is left as it is
            return error(request, ApiserviceErrorCode.BUSY, b'write session open')
        try:
            key, rest = self._script(arg)
        except ValueError:
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'expected script_id and size')
        if len(rest) != 2:
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'expected script_id and size')
        if key[0] == 'cf:stm32':
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'cannot target cf:stm32')
        size = struct.unpack('<H', rest)[0]
        if size == 0:
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'no steps')
        if size > self.max_script:
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'script too large')
        if not self.is_online(key[0]):
            return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'target not online')
        if self.is_ambiguous(key[0]):
            return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'target ambiguous')
        refusal = self._check_room(request, key, size)
        if refusal is not None:
            return refusal
        self.token = self.token % 255 + 1
        self.session = {'token': self.token, 'key': key, 'size': size, 'steps': b'', 'count': 0}
        return value(request, encode_value(self.token, ValueType.U8))

    def _session_of(self, request, arg):
        """The open session that arg names; else, with it untouched, the error answer"""
        refusal = self._wrong_type(request)
        if refusal is not None:
            return None, refusal
        if not arg or self.session is None or self.session['token'] != arg[0]:
            return None, error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'no write session')
        return self.session, None

    def _end_with(self, request, code, detail):
        self.session = None
        return error(request, code, detail)

    def _storage_write_chunk(self, request, arg):
        if self.on_chunk is not None:
            self.on_chunk(request)
        session, answer = self._session_of(request, arg)
        if session is None:
            return answer
        if len(arg) < 3:
            return self._end_with(request, ApiserviceErrorCode.INVALID_VALUE, b'expected session and offset')
        offset = struct.unpack_from('<H', arg, 1)[0]
        steps = arg[3:]
        if not steps:
            return self._end_with(request, ApiserviceErrorCode.INVALID_VALUE, b'no steps')
        if offset != len(session['steps']):
            return self._end_with(request, ApiserviceErrorCode.INVALID_VALUE, b'chunk out of order')
        if offset + len(steps) > session['size']:
            return self._end_with(request, ApiserviceErrorCode.INVALID_VALUE, b'chunk past the declared size')
        try:
            count = len(decode_steps(steps))
        except ValueError:
            return self._end_with(request, ApiserviceErrorCode.INVALID_VALUE, b'truncated step')
        if session['count'] + count > self.max_steps:
            return self._end_with(request, ApiserviceErrorCode.INVALID_VALUE, b'too many steps')
        session['steps'] += steps
        session['count'] += count
        return ok(request)

    def _storage_write_commit(self, request, arg):
        session, answer = self._session_of(request, arg)
        if session is None:
            return answer
        # The session ends whatever the answer
        self.session = None
        if len(arg) != 5:
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'expected session and crc')
        if len(session['steps']) != session['size']:
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'script incomplete')
        if struct.unpack_from('<I', arg, 1)[0] != zlib.crc32(session['steps']):
            return error(request, ApiserviceErrorCode.INVALID_VALUE, b'crc mismatch')
        if not self.is_online(session['key'][0]):
            return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'target not online')
        if self.is_ambiguous(session['key'][0]):
            return error(request, ApiserviceErrorCode.COMMAND_REJECTED, b'target ambiguous')
        self.scripts[session['key']] = session['steps']
        self.last_results.pop(session['key'], None)
        return ok(request)

    def _storage_write_abort(self, request, token):
        refusal = self._wrong_type(request, ValueType.U8)
        if refusal is not None:
            return refusal
        if self.session is not None and self.session['token'] == token:
            self.session = None
        return ok(request)

    def _run_one(self, key):
        records = self.outcomes.get(key)
        if records is None:
            records = [(i, CAM_ID, 0, 0) for i in range(len(decode_steps(self.scripts.get(key, b''))))]
        self.last_results[key] = records
        return self._group(key, records)

    @staticmethod
    def _group(key, records):
        return script_id_of(*key) + bytes((len(records),)) + b''.join(bytes(r) for r in records)

    def _storage_run(self, request, arg):
        if self.hold_run:
            self.running = True
            return HOLD
        if arg is NO_ARG:
            data = b''
            for group in [self._run_one(key) for key, _ in self._ordered()]:
                if len(data) + len(group) > self.response_limit:
                    break
                data += group
        else:
            key, _ = self._script(arg)
            data = self._run_one(key) if key in self.scripts else self._group(key, [])
        return value(request, encode_value(data))

    def _storage_results(self, request, arg):
        key, _ = self._script(arg)
        return value(request, encode_value(self._group(key, self.last_results.get(key, []))))


class StorageTestBase(ApiserviceTestBase):

    def setUp(self):
        super().setUp()
        self.store = FakeStore()
        # Online: in the catalog and ready, like the router of the firmware
        self.store.is_online = lambda target: target in self.fw.paths and self.fw.ready[self.fw.paths.index(target)]
        self.fw.handler = self._handler

    def _handler(self, endpoint_id, request):
        if endpoint_id == STORE_ID:
            if self.store.running:
                # One request at a time: it waits behind the run
                return HOLD
            answer = self.store.handle(request)
            return HOLD if answer is HOLD else [(0, answer)]
        return self.fw._default_endpoint(endpoint_id, request)

    def release_run_after(self, delay):
        """End the held run after delay, then answer the requests that waited behind it"""
        def release():
            self.store.hold_run = False
            self.store.running = False
            held = list(self.fw.held)
            self.fw.held.clear()
            for endpoint_id, request in held:
                self.fw._send_message(endpoint_id, 0, self.store.handle(request))

        def later():
            time.sleep(delay)
            self.fw.run_on_thread(release)

        threading.Thread(target=later, daemon=True).start()

    def store_requests(self, kind=None, path=None):
        """Requests sent to cf:stm32, as (kind, path, request)"""
        found = []
        for endpoint_id, request in self.fw.requests:
            if endpoint_id != STORE_ID:
                continue
            request_path = _decode_path(request, 2)[0]
            if (kind is None or request[0] == kind) and (path is None or request_path == path):
                found.append(request)
        return found

    def writes(self):
        return self.store_requests(MessageKind.CMD, 'storage.write')


class StoredScriptTest(StorageTestBase):

    def test_records_literally_in_call_order(self):
        # Fixture
        script = stored(self.cam(), 'my_settings')

        # Test
        script.set('camera.exposure', 100, ValueType.U16)
        script.cmd('camera.trigger')
        script.set('camera.exposure', 100, ValueType.U16)
        script.cmd('camera.mode', 'raw')

        # Assert
        self.assertEqual([
            Step(MessageKind.SET, 'camera.exposure', 100, False, ValueType.U16),
            Step(MessageKind.CMD, 'camera.trigger', NO_ARG, False, None),
            Step(MessageKind.SET, 'camera.exposure', 100, False, ValueType.U16),
            Step(MessageKind.CMD, 'camera.mode', 'raw', False, ValueType.STRING),
        ], script.steps)
        self.assertEqual('deck:bcCam', script.target)
        self.assertEqual('my_settings', script.name)
        # Nothing is written, and nothing reaches the deck
        self.assertEqual([], self.writes())
        self.assertEqual([], [r for e, r in self.fw.requests if e == CAM_ID])

    def test_commit_writes_the_golden_argument(self):
        # Fixture
        script = self.sut.storage.stored(self.cam())
        script.set('camera.auto_exposure', False)
        script.set('camera.exposure', 400, ValueType.U16)

        # Test
        script.commit()

        # Assert
        expected = build_cmd(0, 'storage.write',
                             encode_script_id('deck:bcCam') + STEP_AUTO_EXPOSURE + STEP_EXPOSURE)
        writes = self.writes()
        self.assertEqual(1, len(writes))
        self.assertEqual(expected[0:1] + expected[2:], writes[0][0:1] + writes[0][2:])
        self.assertEqual(STEP_AUTO_EXPOSURE + STEP_EXPOSURE, self.store.scripts[('deck:bcCam', '')])

    def test_secret_sets_flags_bit_0_and_is_masked_on_read(self):
        # Fixture
        script = stored(self.cam(), 'wifi')
        script.set('wifi.ssid', 'lab')
        script.set('wifi.password', 'hunter2', secret=True)
        self.assertEqual(Step(MessageKind.SET, 'wifi.password', 'hunter2', True, ValueType.STRING), script.steps[1])

        # Test
        script.commit()
        steps = self.sut.storage.read(self.cam(), 'wifi')

        # Assert
        stored_steps = self.store.scripts[('deck:bcCam', 'wifi')]
        self.assertEqual(0x00, stored_steps[2])
        self.assertEqual(0x01, stored_steps[1 + stored_steps[0] + 2])
        self.assertEqual([
            Step(MessageKind.SET, 'wifi.ssid', 'lab', False, ValueType.STRING),
            Step(MessageKind.SET, 'wifi.password', None, True, None),
        ], steps)

    def test_secret_values_are_never_shown(self):
        # Fixture
        script = stored(self.cam(), 'wifi')
        script.set('wifi.psk', 'hunter2', secret=True)
        script.cmd('wifi.join', 'hunter2', secret=True)
        script.cmd('wifi.connect', secret=True)

        # Test
        texts = [str(step) for step in script.steps] + [repr(step) for step in script.steps] + [repr(script.steps)]

        # Assert
        self.assertTrue(all('hunter2' not in text for text in texts), texts)
        self.assertEqual('SET wifi.psk = <secret> [secret]', str(script.steps[0]))
        self.assertEqual('CMD wifi.join <secret> [secret]', str(script.steps[1]))
        self.assertEqual('CMD wifi.connect [secret]', str(script.steps[2]))
        self.assertIn('value=<secret>', repr(script.steps[0]))
        self.assertIn('value=NO_ARG', repr(script.steps[2]))
        # The value is there for the caller
        self.assertEqual('hunter2', script.steps[0].value)

    def test_secret_value_errors_do_not_show_the_value(self):
        script = stored(self.cam())
        cases = [('x' * 300, None), (300, ValueType.U8), (-129, ValueType.I8), ('a\x00b', None)]
        for secret, value_type in cases:
            with self.subTest(value_type=value_type):
                with self.assertRaises(ValueError) as cm:
                    script.set('wifi.psk', secret, value_type, secret=True)
                self.assertNotIn(str(secret), str(cm.exception))
                self.assertIn('wifi.psk', str(cm.exception))
                self.assertIsNone(cm.exception.__context__)
                self.assertIsNone(cm.exception.__cause__)
        # Without secret, the error shows the value as usual
        with self.assertRaisesRegex(ValueError, '300'):
            script.set('a', 300, ValueType.U8)
        # A TypeError only names types, and keeps its hint
        with self.assertRaisesRegex(TypeError, 'wire type'):
            script.set('wifi.psk', 300, secret=True)
        self.assertEqual([], script.steps)

    def test_secrets_are_dropped_after_a_commit(self):
        # Fixture
        script = stored(self.cam(), 'wifi')
        script.set('wifi.ssid', 'lab')
        script.set('wifi.psk', 'hunter2', secret=True)
        script.cmd('wifi.connect', secret=True)

        # Test
        script.commit()

        # Assert
        self.assertEqual([
            Step(MessageKind.SET, 'wifi.ssid', 'lab', False, ValueType.STRING),
            Step(MessageKind.SET, 'wifi.psk', None, True, None),
            Step(MessageKind.CMD, 'wifi.connect', NO_ARG, True, None),
        ], script.steps)
        self.assertIsNone(script._encoded)
        with self.assertRaisesRegex(RuntimeError, 'dropped'):
            script.set('a', 'x')
        with self.assertRaisesRegex(RuntimeError, 'dropped'):
            script.commit()
        self.assertEqual(1, len(self.writes()))
        # Running the stored script still works
        self.assertTrue(script.run().ok)

    def test_failed_commit_keeps_the_secrets(self):
        self.store.write_error = (ApiserviceErrorCode.COMMAND_REJECTED, b'storage full')
        script = stored(self.cam(), 'wifi')
        script.set('wifi.psk', 'hunter2', secret=True)
        with self.assertRaises(EndpointError):
            script.commit()
        self.store.write_error = None
        script.commit()
        self.assertEqual(2, len(self.writes()))

    def test_script_without_secrets_can_be_committed_again(self):
        script = stored(self.cam(), 'a')
        script.set('a', 'x')
        script.commit()
        script.set('a', 'y')
        script.commit()
        self.assertEqual(2, len(self.store_requests(MessageKind.CMD, 'storage.write')))

    def test_secret_cmd_without_argument_reads_back_no_arg(self):
        # Fixture
        script = stored(self.cam(), 'a')
        script.cmd('wifi.connect', secret=True)
        script.cmd('wifi.join', 'lab', secret=True)
        script.commit()

        # Test
        steps = self.sut.storage.read(self.cam(), 'a')

        # Assert
        self.assertEqual([
            Step(MessageKind.CMD, 'wifi.connect', NO_ARG, True, None),
            Step(MessageKind.CMD, 'wifi.join', None, True, None),
        ], steps)
        self.assertEqual('CMD wifi.connect [secret]', str(steps[0]))

    def test_unknown_value_step(self):
        # 0x22 was ipv4, removed from the protocol: now an unknown type, stored as is
        value = UnknownValue(0x22, b'\xc0\xa8\x04\x01')

        # Test
        with stored(self.cam(), 'a') as script:
            script.set('wifi.ip', value)

        # Assert
        expected = bytes.fromhex('1002000777696669 2e6970 2204c0a80401'.replace(' ', ''))
        self.assertEqual(expected, self.store.scripts[('deck:bcCam', 'a')])
        self.assertEqual(Step(MessageKind.SET, 'wifi.ip', value, False, 0x22),
                         self.sut.storage.read(self.cam(), 'a')[0])

    def test_store_cannot_be_a_target(self):
        with self.assertRaisesRegex(ValueError, 'cf:stm32'):
            stored(self.sut.endpoint('cf:stm32'))
        self.assertEqual([], self.fw.requests)

    def test_step_paths_must_be_printable_ascii(self):
        # Fixture
        script = stored(self.cam())

        # Test
        script.set('a b', 'x')
        script.cmd('~')
        for path in ('a\tb', 'a\x7f', 'a\x1fb'):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, 'printable'):
                    script.set(path, 'x')
                with self.assertRaisesRegex(ValueError, 'printable'):
                    script.cmd(path)

        # Assert
        self.assertEqual(['a b', '~'], [step.path for step in script.steps])

    def test_int_needs_its_type(self):
        script = stored(self.cam())
        with self.assertRaises(TypeError):
            script.set('camera.exposure', 400)
        self.assertEqual([], script.steps)

    def test_names(self):
        cam = self.cam()
        for name in ('', 'a', 'my_settings', 'camera.exposure', 'x' * 40):
            with self.subTest(name=name):
                self.assertEqual(name, stored(cam, name).name)
        for name in ('My', 'a-b', 'x' * 41, 'é', 'a:b'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    stored(cam, name)

    def test_target_must_be_an_endpoint(self):
        for target in ('deck:bcCam', None, 1):
            with self.subTest(target=target):
                with self.assertRaisesRegex(TypeError, 'ApiserviceEndpoint'):
                    self.sut.storage.stored(target)
                with self.assertRaisesRegex(TypeError, 'ApiserviceEndpoint'):
                    stored(target)

    def test_stored_is_the_same_as_storage_stored(self):
        script = stored(self.cam(), 'a')
        self.assertIsInstance(script, StoredScript)
        self.assertIs(self.sut.storage, script._storage)

    def test_step_too_large_for_the_endpoint(self):
        # Fixture: an endpoint that takes 64 B requests
        self.fw.limits[CAM_ID] = (64, 64)
        script = stored(self.cam())
        script.set('a', 'x' * 58)  # 2 + 2 + 2 + 58 = 64

        # Test
        with self.assertRaisesRegex(MessageTooLargeError, 'Step 1'):
            script.set('a', 'x' * 59)

        # Assert
        self.assertEqual(1, len(script.steps))
        self.assertEqual([], self.writes())

    def test_script_too_large_for_the_store(self):
        # Fixture: each step is 1 + 2 + 2 + 2 + 3 = 10 bytes
        self.store.max_script = 25
        script = stored(self.cam())
        script.set('a', 'xyz')
        script.set('a', 'xyz')

        # Test
        with self.assertRaisesRegex(MessageTooLargeError, 'Step 2 .* 30 bytes, the store takes at most 25'):
            script.set('a', 'xyz')

        # Assert
        self.assertEqual(20, script.size)
        self.assertEqual(2, len(script.steps))
        script.cmd('b')  # 1 + 2 + 2 = 5: still fits
        self.assertEqual(25, script.size)

    def test_write_too_large_for_the_store_endpoint(self):
        # Fixture: storage.write is 18 + 13 (script ID) + 10 per step bytes
        self.fw.limits[STORE_ID] = (60, 256)
        script = stored(self.cam())
        script.set('a', 'xyz')
        script.set('a', 'xyz')

        # Test
        with self.assertRaisesRegex(MessageTooLargeError, 'Step 2 .* storage.write request 61 bytes, at most 60'):
            script.set('a', 'xyz')

        # Assert
        self.assertEqual(2, len(script.steps))
        script.commit()
        self.assertEqual(1, len(self.writes()))

    def test_write_too_large_for_the_bridge(self):
        self.fw.max_message = 50
        script = stored(self.cam())
        script.set('a', 'xyz')
        with self.assertRaisesRegex(MessageTooLargeError, 'storage.write request 51 bytes, at most 50'):
            script.set('a', 'xyz')

    def test_long_name_leaves_less_room_in_the_bridge_message(self):
        # Fixture: a step of 7 + 193 = 200 bytes fits max_script, and the
        # storage.write request is 18 + script ID + 200 bytes: 231 with the
        # default script ID (13 bytes), 271 with a 40-byte name (53 bytes)
        self.store.max_script = 255
        self.assertEqual(256, self.fw.max_message)
        long_name = 'x' * 40

        # Test
        stored(self.cam()).set('a', 'x' * 193)
        with self.assertRaisesRegex(MessageTooLargeError,
                                    r'storage.write request 271 bytes, at most 256; the script ID \(target and '
                                    r'name\) takes 53 of them, so a shorter name'):
            stored(self.cam(), long_name).set('a', 'x' * 193)

        # Assert: what fits max_message with the long name is recorded
        script = stored(self.cam(), long_name)
        script.set('a', 'x' * 178)  # 18 + 53 + 7 + 178 = 256
        script.commit()
        self.assertEqual(1, len(self.writes()))
        self.assertIn(('deck:bcCam', long_name), self.store.scripts)

    def test_limits_are_read_once(self):
        # Test
        for name in ('a', 'b'):
            script = stored(self.cam(), name)
            script.set('a', 'x')
            script.set('a', 'y')

        # Assert
        self.assertEqual(1, len(self.store_requests(MessageKind.GET, 'storage.max_script')))
        statuses = [u[2][1] for u in self.fw.uplink if u[1] == 1 and u[2][0] == 0x00]
        self.assertEqual([CAM_ID, STORE_ID, CAM_ID], statuses)

    def test_context_manager_commits_on_clean_exit(self):
        with stored(self.cam(), 'a') as script:
            script.set('a', 'x')
        self.assertEqual(1, len(self.writes()))
        self.assertIn(('deck:bcCam', 'a'), self.store.scripts)

    def test_context_manager_discards_on_exception(self):
        with self.assertRaises(RuntimeError):
            with stored(self.cam(), 'a') as script:
                script.set('a', 'x')
                raise RuntimeError('oops')
        self.assertEqual([], self.writes())

    def test_context_manager_does_not_commit_again_after_an_explicit_commit(self):
        # Test
        with stored(self.cam(), 'wifi') as script:
            script.set('wifi.psk', 'hunter2', secret=True)
            script.commit()

        # Assert: one write, and no RuntimeError although the secrets were dropped
        self.assertEqual(1, len(self.writes()))
        self.assertIn(('deck:bcCam', 'wifi'), self.store.scripts)

    def test_context_manager_commits_steps_recorded_after_an_explicit_commit(self):
        # Test
        with stored(self.cam(), 'a') as script:
            script.set('a', 'x')
            script.commit()
            script.set('a', 'y')

        # Assert
        self.assertEqual(2, len(self.writes()))
        self.assertEqual(2, len(self.sut.storage.read(self.cam(), 'a')))

    def test_context_manager_commits_again_after_a_failed_explicit_commit(self):
        # Fixture
        self.store.write_error = (ApiserviceErrorCode.INVALID_VALUE, b'oops')

        # Test
        with stored(self.cam(), 'a') as script:
            script.set('a', 'x')
            with self.assertRaises(EndpointError):
                script.commit()
            self.store.write_error = None

        # Assert
        self.assertEqual(2, len(self.writes()))
        self.assertIn(('deck:bcCam', 'a'), self.store.scripts)

    def test_secret_is_keyword_only(self):
        script = stored(self.cam(), 'a')
        with self.assertRaises(TypeError):
            script.set('a', 'x', None, True)
        with self.assertRaises(TypeError):
            script.cmd('a', 'x', None, True)
        # A positional timeout, copied from an ApiserviceEndpoint call, does not fit either
        with self.assertRaises(TypeError):
            script.set('a', 400, ValueType.U16, 1.0)
        self.assertEqual([], script.steps)

    def test_commit_without_steps_deletes(self):
        # Fixture
        self.store.scripts[('deck:bcCam', 'a')] = STEP_EXPOSURE

        # Test
        with stored(self.cam(), 'a'):
            pass

        # Assert
        self.assertEqual({}, self.store.scripts)
        self.assertEqual(encode_script_id('deck:bcCam', 'a'), decode_value(self.writes()[0][16:]).value)

    def test_commit_and_run(self):
        # Fixture
        script = stored(self.cam(), 'a')
        script.set('camera.auto_exposure', False)
        script.set('camera.exposure', 400, ValueType.U16)

        # Test
        results = script.commit_and_run()

        # Assert
        self.assertEqual(RunResults([ScriptResults('deck:bcCam', 'a', [StepResult(0, 1, 0, 0),
                                                                       StepResult(1, 1, 0, 0)])]), results)
        self.assertTrue(results.ok)

    def test_store_error_surfaces_on_commit(self):
        # Fixture
        self.store.write_error = (ApiserviceErrorCode.COMMAND_REJECTED, b'storage full')
        script = stored(self.cam(), 'a')
        script.set('a', 'x')

        # Test
        with self.assertRaises(EndpointError) as cm:
            script.commit()

        # Assert
        self.assertIsInstance(cm.exception, StoreFullError)
        self.assertEqual(ApiserviceErrorCode.COMMAND_REJECTED, cm.exception.code)
        self.assertEqual('storage full', cm.exception.detail)
        self.assertEqual('COMMAND_REJECTED: storage full', str(cm.exception))
        self.assertIsNone(cm.exception.__cause__)


class StorageTest(StorageTestBase):

    def _add(self, target, name, steps=STEP_EXPOSURE):
        self.store.scripts[(target, name)] = steps

    def test_scripts_pages_through_the_list(self):
        # Fixture
        self._add('deck:bcCam', 'b')
        self._add('deck:bcCam', '')
        self._add('deck:bcAI', '', STEP_AUTO_EXPOSURE)
        self._add('deck:bcCam', 'a')
        self._add('deck:zz', '')

        # Test
        scripts = self.sut.storage.scripts()

        # Assert
        self.assertEqual([
            ScriptInfo('deck:bcAI', '', zlib.crc32(STEP_AUTO_EXPOSURE), len(STEP_AUTO_EXPOSURE)),
            ScriptInfo('deck:bcCam', '', zlib.crc32(STEP_EXPOSURE), len(STEP_EXPOSURE)),
            ScriptInfo('deck:bcCam', 'a', zlib.crc32(STEP_EXPOSURE), len(STEP_EXPOSURE)),
            ScriptInfo('deck:bcCam', 'b', zlib.crc32(STEP_EXPOSURE), len(STEP_EXPOSURE)),
            ScriptInfo('deck:zz', '', zlib.crc32(STEP_EXPOSURE), len(STEP_EXPOSURE)),
        ], scripts)
        firsts = [r[-1] for r in self.store_requests(MessageKind.CMD, 'storage.list')]
        self.assertEqual([0, 2, 4], firsts)
        self.assertEqual('deck:bcCam/a: 23 B, crc 0x{:08x}'.format(zlib.crc32(STEP_EXPOSURE)), str(scripts[2]))
        self.assertIn('(default)', str(scripts[0]))

    def test_scripts_when_empty(self):
        self.assertEqual([], self.sut.storage.scripts())
        self.assertEqual([], self.store_requests(MessageKind.CMD, 'storage.list'))

    def test_a_listed_script_outside_the_name_rules_stays_usable(self):
        # Fixture: a name a newer firmware could store, but this cflib would not create
        long_name = 'Settings.For-' + 'x' * 27
        self._add('deck:bcCam', long_name)

        # Test
        info = self.sut.storage.scripts()[0]
        steps = self.sut.storage.read(info.target, info.name)
        self.sut.storage.delete(info.target, info.name)

        # Assert
        self.assertEqual(long_name, info.name)
        self.assertEqual(1, len(steps))
        self.assertEqual([], self.sut.storage.scripts())
        with self.assertRaises(ValueError):
            self.sut.storage.read('deck:bcCam', 'x' * 256)

    def test_read(self):
        # Fixture
        self._add('deck:bcCam', '', STEP_AUTO_EXPOSURE + STEP_EXPOSURE)

        # Test
        steps = self.sut.storage.read('deck:bcCam')

        # Assert
        self.assertEqual([
            Step(MessageKind.SET, 'camera.auto_exposure', False, False, ValueType.BOOL),
            Step(MessageKind.SET, 'camera.exposure', 400, False, ValueType.U16),
        ], steps)
        self.assertEqual(steps, self.sut.storage.read(self.cam(), ''))
        self.assertEqual([], self.sut.storage.read('deck:bcCam', 'unknown'))

    def test_read_checks_the_crc(self):
        # Fixture
        self._add('deck:bcCam', '')
        self.store.crc_offset = 1

        # Test
        with self.assertRaisesRegex(UnexpectedResponseError, 'CRC'):
            self.sut.storage.read('deck:bcCam')

    def test_read_of_an_unknown_script_has_crc_0(self):
        self.store.crc_offset = 0
        self.assertEqual(0, zlib.crc32(b''))
        self.assertEqual([], self.sut.storage.read('deck:bcCam', 'nope'))

    def test_list_gives_masked_size_and_crc(self):
        # Fixture: a secret 7-byte string is stored, a 0-byte null TLV is listed
        with stored(self.cam(), 'wifi') as script:
            script.set('wifi.password', 'hunter2', secret=True)
        masked = b'\x12\x02\x01\x0dwifi.password\x00\x00'

        # Test
        scripts = self.sut.storage.scripts()

        # Assert
        self.assertEqual([ScriptInfo('deck:bcCam', 'wifi', zlib.crc32(masked), len(masked))], scripts)
        self.assertEqual(len(masked) + len('hunter2'), len(self.store.scripts[('deck:bcCam', 'wifi')]))
        # read() checks the same CRC
        self.assertEqual([Step(MessageKind.SET, 'wifi.password', None, True, None)],
                         self.sut.storage.read('deck:bcCam', 'wifi'))

    def test_delete_is_an_empty_write(self):
        # Fixture
        self._add('deck:bcCam', 'a')

        # Test
        self.sut.storage.delete('deck:bcCam', 'a')
        self.sut.storage.delete(self.cam(), 'never_there')

        # Assert
        self.assertEqual({}, self.store.scripts)
        writes = self.writes()
        self.assertEqual(encode_script_id('deck:bcCam', 'a'), decode_value(writes[0][16:]).value)
        self.assertEqual(encode_script_id('deck:bcCam', 'never_there'), decode_value(writes[1][16:]).value)

    def test_results_with_a_failed_and_a_skipped_step(self):
        # Fixture
        self._add('deck:bcCam', '', STEP_AUTO_EXPOSURE + STEP_EXPOSURE + STEP_EXPOSURE)
        self.store.outcomes[('deck:bcCam', '')] = [
            (0, CAM_ID, 0, 0),
            (1, CAM_ID, 0, ApiserviceErrorCode.INVALID_VALUE),
            (2, CAM_ID, FirmwareErrno.ECANCELED, 0),
        ]
        self.sut.storage.run('deck:bcCam')

        # Test
        results = self.sut.storage.results('deck:bcCam')

        # Assert
        self.assertFalse(results.ok)
        script = results.scripts[0]
        self.assertEqual(['OK', 'INVALID_VALUE', 'skipped'], [s.outcome for s in script.steps])
        self.assertEqual([True, False, False], [s.ok for s in script.steps])
        self.assertEqual([False, False, True], [s.skipped for s in script.steps])
        self.assertEqual([(script, script.steps[1])], results.failed())
        self.assertEqual('deck:bcCam (default):\n'
                         '  step 0: OK\n'
                         '  step 1: failed (INVALID_VALUE)\n'
                         '  step 2: skipped', str(results))

    def test_errno_outcomes(self):
        self.assertEqual('ENOTCONN', StepResult(0, 1, FirmwareErrno.ENOTCONN, 0).outcome)
        self.assertEqual('ENOENT', StepResult(0, 0xff, FirmwareErrno.ENOENT, 0).outcome)
        self.assertEqual('errno 200', StepResult(0, 1, 200, 0).outcome)
        self.assertEqual('API error 0x42', StepResult(0, 1, 0, 0x42).outcome)
        self.assertEqual('step 3: failed (ETIMEDOUT)', str(StepResult(3, 1, FirmwareErrno.ETIMEDOUT, 0)))
        # Still busy when the store gave up retrying
        busy = StepResult(0, 1, 0, ApiserviceErrorCode.BUSY)
        self.assertEqual('BUSY', busy.outcome)
        self.assertFalse(busy.ok)
        self.assertFalse(busy.skipped)
        self.assertEqual('step 0: failed (BUSY)', str(busy))
        # Only the firmware's ECANCELED (newlib 140) means skipped
        self.assertEqual(140, FirmwareErrno.ECANCELED)
        self.assertFalse(StepResult(0, 1, 125, 0).skipped)

    def test_results_of_a_script_that_never_ran(self):
        # Test
        results = self.sut.storage.results('deck:bcCam', 'a')

        # Assert: no records is not a success
        self.assertEqual(RunResults([ScriptResults('deck:bcCam', 'a', [])]), results)
        self.assertFalse(results.ran)
        self.assertFalse(results.scripts[0].ran)
        self.assertFalse(results.ok)
        self.assertFalse(results.scripts[0].ok)
        self.assertIn('no results', str(results))

    def test_results_after_a_run(self):
        self._add('deck:bcCam', '')
        self.sut.storage.run('deck:bcCam')
        results = self.sut.storage.results('deck:bcCam')
        self.assertTrue(results.ran)
        self.assertTrue(results.ok)

    def test_run_unknown_script_raises(self):
        with self.assertRaisesRegex(ScriptNotFoundError, 'deck:bcCam/nope'):
            self.sut.storage.run(self.cam(), 'nope')
        with self.assertRaisesRegex(ScriptNotFoundError, r'deck:bcCam \(default\)'):
            self.sut.storage.run('deck:bcCam')

    def test_run_of_an_uncommitted_script_raises(self):
        script = stored(self.cam(), 'a')
        script.set('a', 'x')
        with self.assertRaises(ScriptNotFoundError):
            script.run()

    def test_run_all_of_an_empty_store_is_not_ok(self):
        results = self.sut.storage.run_all()
        self.assertEqual(RunResults([]), results)
        self.assertFalse(results.ran)
        self.assertFalse(results.ok)

    def test_run_all_reads_the_groups_the_answer_left_out(self):
        # Fixture: the answer only has room for the first group; the last script fails
        self._add('deck:bcCam', '')
        self._add('deck:bcCam', 'a')
        self._add('deck:bcCam', 'b')
        self.store.outcomes[('deck:bcCam', 'b')] = [(0, CAM_ID, FirmwareErrno.ENOTCONN, 0)]
        self.store.response_limit = 20

        # Test
        results = self.sut.storage.run_all()

        # Assert
        self.assertEqual([('deck:bcCam', ''), ('deck:bcCam', 'a'), ('deck:bcCam', 'b')],
                         [(s.target, s.name) for s in results.scripts])
        self.assertEqual([[0], [0], [FirmwareErrno.ENOTCONN]],
                         [[step.status for step in s.steps] for s in results.scripts])
        self.assertFalse(results.ok)
        # Only the missing groups are read
        self.assertEqual([encode_script_id('deck:bcCam', 'a'), encode_script_id('deck:bcCam', 'b')],
                         [decode_value(r[18:]).value for r in self.store_requests(MessageKind.CMD, 'storage.results')])

    def test_run_all_with_a_full_answer_reads_nothing_more(self):
        self._add('deck:bcCam', '')
        self._add('deck:bcCam', 'a')
        self.sut.storage.run_all()
        self.assertEqual([], self.store_requests(MessageKind.CMD, 'storage.list'))
        self.assertEqual([], self.store_requests(MessageKind.CMD, 'storage.results'))

    def test_run_all_with_empty_answers(self):
        # Fixture: the run and the results answer nothing, as if the scripts went away meanwhile
        self._add('deck:bcCam', '')
        self._add('deck:bcCam', 'a')
        self.store._storage_run = lambda request, arg: value(request, encode_value(b''))
        self.store._storage_results = lambda request, arg: value(request, encode_value(b''))

        # Test
        results = self.sut.storage.run_all()

        # Assert: every listed script, without results
        self.assertEqual([ScriptResults('deck:bcCam', '', []), ScriptResults('deck:bcCam', 'a', [])],
                         results.scripts)
        self.assertFalse(results.ran)
        self.assertFalse(results.ok)

    def test_run_all(self):
        # Fixture
        self._add('deck:bcCam', 'b')
        self._add('deck:bcCam', '', STEP_EXPOSURE + STEP_EXPOSURE)

        # Test
        results = self.sut.storage.run_all()

        # Assert
        self.assertEqual([('deck:bcCam', '', 2), ('deck:bcCam', 'b', 1)],
                         [(s.target, s.name, len(s.steps)) for s in results.scripts])
        self.assertTrue(results.ok)
        # No argument
        request = self.store_requests(MessageKind.CMD, 'storage.run')[0]
        self.assertEqual(3 + len('storage.run'), len(request))

    def _answer_run_after(self, delay):
        self.store.hold_run = True
        self.release_run_after(delay)

    def test_run_waits_longer_than_the_default_timeout(self):
        # Fixture: the run ends after 0.2 s, longer than the default timeout
        self.assertEqual(15.0, DEFAULT_RUN_TIMEOUT)
        self.sut.default_timeout = 0.05
        self._add('deck:bcCam', '')
        self._answer_run_after(0.2)

        # Test
        results = self.sut.storage.run('deck:bcCam')

        # Assert
        self.assertTrue(results.ok)

    def test_run_all_timeout_scales_with_the_scripts(self):
        # Fixture: 0.15 s per script, 3 scripts, a run of 0.3 s
        for name in ('', 'a', 'b'):
            self._add('deck:bcCam', name)
        self._answer_run_after(0.3)

        # Test
        with mock.patch('cflib.crazyflie.apiservice_storage.DEFAULT_RUN_TIMEOUT', 0.15):
            results = self.sut.storage.run_all()

        # Assert
        self.assertTrue(results.ok)

    def test_run_all_timeout_for_one_script(self):
        self._add('deck:bcCam', '')
        self._answer_run_after(0.5)
        with mock.patch('cflib.crazyflie.apiservice_storage.DEFAULT_RUN_TIMEOUT', 0.1):
            with self.assertRaises(ApiserviceTimeoutError):
                self.sut.storage.run_all()

    def test_run_all_explicit_timeout(self):
        self.store.hold_run = True
        with self.assertRaises(ApiserviceTimeoutError):
            self.sut.storage.run_all(timeout=0.05)

    def test_run_explicit_timeout(self):
        # Fixture
        self._add('deck:bcCam', '')
        self.store.hold_run = True

        # Test
        start = time.monotonic()
        with self.assertRaises(ApiserviceTimeoutError):
            self.sut.storage.run('deck:bcCam', timeout=0.1)

        # Assert
        self.assertLess(time.monotonic() - start, 1.0)

    def test_requests_wait_behind_a_run(self):
        # Fixture: recorded first, so the limits are known
        self.assertEqual(15.0, DEFAULT_STORE_TIMEOUT)
        self._add('deck:bcCam', '')
        script = stored(self.cam(), 'a')
        script.set('a', 'x')
        self.sut.default_timeout = 0.05
        self.store.hold_run = True
        run_results = []
        runner = threading.Thread(target=lambda: run_results.append(self.sut.storage.run_all()), daemon=True)
        runner.start()
        self.assertTrue(wait_until(lambda: self.store.running))
        self.release_run_after(0.3)

        # Test: the commit waits behind the run, longer than default_timeout
        start = time.monotonic()
        script.commit()

        # Assert
        self.assertGreater(time.monotonic() - start, 0.2)
        self.assertIn(('deck:bcCam', 'a'), self.store.scripts)
        runner.join(1)
        self.assertTrue(run_results[0].ok)

    def test_run_answering_another_script(self):
        self._add('deck:bcCam', '')
        self.store._storage_run = lambda request, arg: value(request, encode_value(
            self.store._group(('deck:bcCam', 'other'), [(0, CAM_ID, 0, 0)])))
        with self.assertRaisesRegex(UnexpectedResponseError, 'deck:bcCam/other'):
            self.sut.storage.run('deck:bcCam')

    def test_run_answering_two_groups(self):
        self._add('deck:bcCam', '')
        group = self.store._group(('deck:bcCam', ''), [(0, CAM_ID, 0, 0)])
        self.store._storage_run = lambda request, arg: value(request, encode_value(group + group))
        with self.assertRaises(UnexpectedResponseError):
            self.sut.storage.run('deck:bcCam')

    def test_free_and_max_script(self):
        self._add('deck:bcCam', '')
        self.assertEqual(1024 - len(STEP_EXPOSURE), self.sut.storage.free())
        self.assertEqual(180, self.sut.storage.max_script())

    def test_target_paths(self):
        for target in ('cf:stm32', 'deck\tbcCam', 'x' * 28, 'déck', '', 'a\x7f'):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    self.sut.storage.read(target)
        self.assertEqual([], self.store_requests(MessageKind.CMD, 'storage.read'))
        # Printable ASCII, space included, as the firmware takes it
        self.assertEqual([], self.sut.storage.read('deck bcCam'))

    def test_target_types(self):
        for target in (None, 3, b'deck:bcCam'):
            with self.subTest(target=target):
                with self.assertRaisesRegex(TypeError, 'script target must be'):
                    self.sut.storage.read(target)
        # Names of existing scripts are not held to the rules for new ones, but
        # they must still be encodable.
        with self.assertRaises(ValueError):
            self.sut.storage.read('deck:bcCam', 'café')

    def test_store_error_surfaces(self):
        # Fixture
        self.store._storage_read = lambda request, arg: error(request, ApiserviceErrorCode.INVALID_VALUE,
                                                              b'bad script id')

        # Test
        with self.assertRaises(EndpointError) as cm:
            self.sut.storage.read('deck:bcCam')

        # Assert
        self.assertEqual(ApiserviceErrorCode.INVALID_VALUE, cm.exception.code)
        self.assertEqual('bad script id', cm.exception.detail)


class TargetOnlineTest(StorageTestBase):
    """storage.write with steps needs the target endpoint registered and ready; deletes do not"""

    def setUp(self):
        super().setUp()
        self.store.scripts[('deck:bcCam', 'a')] = STEP_EXPOSURE
        self.cam_endpoint = self.cam()

    def _assert_offline(self, cm, target='deck:bcCam'):
        self.assertIsInstance(cm.exception, EndpointError)
        self.assertEqual(ApiserviceErrorCode.COMMAND_REJECTED, cm.exception.code)
        self.assertEqual('target not online', cm.exception.detail)
        self.assertEqual(target, cm.exception.target)
        self.assertIn('{} is not online'.format(target), str(cm.exception))

    def test_commit_to_a_target_that_is_not_ready(self):
        # Fixture: recorded while the deck was up, committed after it went down
        script = stored(self.cam_endpoint, 'a')
        script.set('camera.exposure', 100, ValueType.U16)
        self.fw.ready[CAM_ID] = False

        # Test
        with self.assertRaises(TargetOfflineError) as cm:
            script.commit()

        # Assert
        self._assert_offline(cm)
        self.assertEqual(STEP_EXPOSURE, self.store.scripts[('deck:bcCam', 'a')])

    def test_context_manager_commit_raises(self):
        self.fw.ready[CAM_ID] = False
        with self.assertRaises(TargetOfflineError):
            with stored(self.cam_endpoint, 'b') as script:
                script.set('camera.exposure', 100, ValueType.U16)
        self.assertNotIn(('deck:bcCam', 'b'), self.store.scripts)

    def test_commit_to_a_target_that_is_not_registered(self):
        # Fixture: a store that knows no target, as when the deck is not attached
        script = stored(self.cam_endpoint, 'b')
        script.set('camera.exposure', 100, ValueType.U16)
        self.store.is_online = lambda target: False

        # Test
        with self.assertRaises(TargetOfflineError) as cm:
            script.commit()

        # Assert
        self._assert_offline(cm)
        self.assertNotIn(('deck:bcCam', 'b'), self.store.scripts)

    def test_delete_of_a_target_that_is_not_ready(self):
        # Fixture
        self.fw.ready[CAM_ID] = False

        # Test
        self.sut.storage.delete(self.cam_endpoint, 'a')

        # Assert
        self.assertNotIn(('deck:bcCam', 'a'), self.store.scripts)

    def test_delete_of_a_target_that_is_not_registered(self):
        # Fixture: a script left by a deck that is not attached now
        self.store.scripts[('deck:bcAI', '')] = STEP_EXPOSURE

        # Test
        self.sut.storage.delete('deck:bcAI')

        # Assert
        self.assertNotIn(('deck:bcAI', ''), self.store.scripts)

    def test_empty_commit_deletes_while_the_target_is_not_ready(self):
        # Fixture
        self.fw.ready[CAM_ID] = False

        # Test
        with stored(self.cam_endpoint, 'a'):
            pass

        # Assert
        self.assertNotIn(('deck:bcCam', 'a'), self.store.scripts)

    def test_reads_and_runs_still_work(self):
        # Fixture
        self.fw.ready[CAM_ID] = False

        # Test and assert
        self.assertEqual(['a'], [info.name for info in self.sut.storage.scripts()])
        self.assertEqual(1, len(self.sut.storage.read('deck:bcCam', 'a')))
        self.assertEqual(180, self.sut.storage.max_script())
        self.assertEqual(1024 - len(STEP_EXPOSURE), self.sut.storage.free())
        self.assertTrue(self.sut.storage.run('deck:bcCam', 'a').ran)
        self.assertTrue(self.sut.storage.results('deck:bcCam', 'a').ran)
        self.assertEqual(1, len(self.sut.storage.run_all().scripts))

    def test_other_rejections_stay_endpoint_errors(self):
        self.store.write_error = (ApiserviceErrorCode.COMMAND_REJECTED, b'something else')
        script = stored(self.cam_endpoint, 'b')
        script.set('a', 'x')
        with self.assertRaises(EndpointError) as cm:
            script.commit()
        self.assertNotIsInstance(cm.exception, TargetOfflineError)
        self.assertNotIsInstance(cm.exception, StoreFullError)

    def test_storage_full_is_not_a_target_offline_error(self):
        self.store.write_error = (ApiserviceErrorCode.COMMAND_REJECTED, b'storage full')
        script = stored(self.cam_endpoint, 'b')
        script.set('a', 'x')
        with self.assertRaises(StoreFullError) as cm:
            script.commit()
        self.assertNotIsInstance(cm.exception, TargetOfflineError)

    def test_commit_once_the_target_is_back(self):
        self.fw.ready[CAM_ID] = False
        script = stored(self.cam_endpoint, 'b')
        script.set('a', 'x')
        with self.assertRaises(TargetOfflineError):
            script.commit()
        self.fw.ready[CAM_ID] = True
        script.commit()
        self.assertIn(('deck:bcCam', 'b'), self.store.scripts)


class SingleSettingTest(StorageTestBase):
    """ApiserviceEndpoint.set(..., stored=True) and unstore()"""

    NAME = 'camera.exposure'  # path_script_name('camera.exposure')

    def cam_requests(self):
        return [r for e, r in self.fw.requests if e == CAM_ID]

    def test_path_script_name_is_the_path(self):
        for path in ('camera.exposure', 'camera.auto_exposure', 'wifi.ssid', 'a', 'x' * 40):
            with self.subTest(path=path):
                self.assertEqual(path, path_script_name(path))

    def test_path_outside_the_name_rules(self):
        cases = [('x' * 41, 'the path is 41 characters, the limit is 40'),
                 ('Camera.exposure', "the path can only hold a-z, 0-9, '_' and '.'"),
                 ('a b', 'can only hold'), ('a:b', 'can only hold'), ('', ''), ('a\tb', ''), ('déck', '')]
        for path, rule in cases:
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, re.escape(rule)):
                    path_script_name(path)

    def test_path_too_long_is_refused_before_the_live_set(self):
        path = 'camera.' + 'x' * 34  # 41 bytes

        # Test
        with self.assertRaisesRegex(ValueError, 'Cannot store .* with stored=True: the path is 41 characters, '
                                                'the limit is 40. Store it in a named script with stored\\(\\) '
                                                'instead.'):
            self.cam().set(path, 400, ValueType.U16, stored=True)
        with self.assertRaisesRegex(ValueError, 'the limit is 40'):
            self.cam().unstore(path)

        # Assert: nothing applied, nothing stored
        self.assertEqual([], self.cam_requests())
        self.assertEqual([], self.store_requests())

    def test_replaces_a_script_named_like_the_path(self):
        # Fixture: a script recorded with stored() under the name of a path
        cam = self.cam()
        with stored(cam, 'camera.exposure') as script:
            script.set('camera.auto_exposure', False)
            script.set('camera.exposure', 100, ValueType.U16)

        # Test
        cam.set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert
        self.assertEqual({('deck:bcCam', 'camera.exposure'): STEP_EXPOSURE}, self.store.scripts)

    def test_stored_set_applies_and_stores_one_step(self):
        # Test
        self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert: the live SET, then one write of a one-step script
        self.assertEqual(encode_value(400, ValueType.U16), self.fw.values[(CAM_ID, 'camera.exposure')])
        self.assertEqual({('deck:bcCam', self.NAME): STEP_EXPOSURE}, self.store.scripts)
        self.assertEqual(1, len(self.writes()))
        self.assertEqual(encode_script_id('deck:bcCam', self.NAME) + STEP_EXPOSURE,
                         decode_value(self.writes()[0][16:]).value)
        self.assertEqual([Step(MessageKind.SET, 'camera.exposure', 400, False, ValueType.U16)],
                         self.sut.storage.read('deck:bcCam', self.NAME))

    def test_repeat_replaces(self):
        cam = self.cam()
        cam.set('camera.exposure', 100, ValueType.U16, stored=True)
        cam.set('camera.exposure', 400, ValueType.U16, stored=True)
        self.assertEqual({('deck:bcCam', self.NAME): STEP_EXPOSURE}, self.store.scripts)
        self.assertEqual(2, len(self.writes()))

    def test_paths_have_their_own_scripts(self):
        cam = self.cam()
        cam.set('camera.exposure', 400, ValueType.U16, stored=True)
        cam.set('camera.auto_exposure', False, stored=True)
        # Replay order is the byte order of the names, so here of the paths
        self.assertEqual([('deck:bcCam', 'camera.auto_exposure'), ('deck:bcCam', 'camera.exposure')],
                         [(info.target, info.name) for info in self.sut.storage.scripts()])

    def sets_and_writes(self):
        """The SETs to the deck and the storage.write requests, in the order they were sent"""
        order = []
        for endpoint_id, request in self.fw.requests:
            if endpoint_id == CAM_ID and request[0] == MessageKind.SET:
                order.append('SET')
            elif endpoint_id == STORE_ID and _decode_path(request, 2)[0] == 'storage.write':
                order.append('write')
        return order

    def test_set_again_after_the_write(self):
        # Test
        self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert: a replay served before the write cannot leave the old value applied
        self.assertEqual(['SET', 'write', 'SET'], self.sets_and_writes())
        sets = [r for r in self.cam_requests() if r[0] == MessageKind.SET]
        self.assertEqual(sets[0][2:], sets[1][2:])

    def test_failed_live_set_stores_nothing(self):
        # Fixture: the deck refuses the value
        default = self.fw._default_endpoint
        self.fw._default_endpoint = lambda endpoint_id, request: (
            [(0, error(request, ApiserviceErrorCode.INVALID_VALUE, b'out of range'))] if request[0] == 0x02
            else default(endpoint_id, request))

        # Test
        with self.assertRaises(EndpointError):
            self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert
        self.assertEqual(['SET'], self.sets_and_writes())
        self.assertEqual([], self.writes())
        self.assertEqual({}, self.store.scripts)

    def test_not_ready_stores_nothing(self):
        self.fw.ready[CAM_ID] = False
        with self.assertRaises(EndpointNotReadyError):
            self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)
        self.assertEqual([], self.writes())

    def test_store_failure_after_the_live_set(self):
        # Fixture
        self.store.write_error = (ApiserviceErrorCode.COMMAND_REJECTED, b'storage full')

        # Test
        with self.assertRaises(SettingNotStoredError) as cm:
            self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert: applied live, not stored
        self.assertEqual(encode_value(400, ValueType.U16), self.fw.values[(CAM_ID, 'camera.exposure')])
        self.assertEqual({}, self.store.scripts)
        self.assertEqual('camera.exposure', cm.exception.path)
        self.assertIsInstance(cm.exception.__cause__, StoreFullError)
        self.assertNotIsInstance(cm.exception, SettingStoreUnknownError)
        self.assertEqual(['SET', 'write'], self.sets_and_writes())
        self.assertIs(cm.exception.error, cm.exception.__cause__)
        self.assertIn('camera.exposure was set but not stored', str(cm.exception))
        self.assertIsInstance(cm.exception, ApiserviceError)

    def test_store_timeout_after_the_live_set(self):
        # Fixture: the store never answers the write
        self.store._storage_write = lambda request, arg: HOLD

        # Test
        with mock.patch('cflib.crazyflie.apiservice_storage.DEFAULT_STORE_TIMEOUT', 0.2):
            with self.assertRaises(SettingStoreUnknownError) as cm:
                self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert: applied live, outcome of the write unknown
        self.assertEqual(encode_value(400, ValueType.U16), self.fw.values[(CAM_ID, 'camera.exposure')])
        self.assertNotIsInstance(cm.exception, SettingNotStoredError)
        self.assertIsInstance(cm.exception, ApiserviceError)
        self.assertIsInstance(cm.exception.__cause__, ApiserviceTimeoutError)
        self.assertIs(cm.exception.error, cm.exception.__cause__)
        self.assertEqual('camera.exposure', cm.exception.path)
        self.assertRegex(str(cm.exception), 'camera.exposure was set, but whether it is stored is unknown.*'
                                            r'storage.read\(\)')
        self.assertEqual(['SET', 'write'], self.sets_and_writes())

    def test_disconnect_during_the_store_write(self):
        # Fixture: the link drops while the write waits for its answer
        self.store._storage_write = lambda request, arg: HOLD
        cam = self.cam()

        def drop():
            if wait_until(lambda: self.fw.held):
                self.cf.connection_lost.call('radio://0/80/2M', 'lost')
        threading.Thread(target=drop, daemon=True).start()

        # Test
        with self.assertRaises(SettingStoreUnknownError) as cm:
            cam.set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert
        self.assertIsInstance(cm.exception.__cause__, ApiserviceDisconnectedError)

    def test_stored_and_secret_are_keyword_only(self):
        with self.assertRaises(TypeError):
            self.cam().set('camera.exposure', 400, ValueType.U16, None, True)
        with self.assertRaises(TypeError):
            self.cam().set('wifi.psk', 'x', None, None, True, True)
        self.assertEqual([], self.cam_requests())

    def test_store_refuses_an_offline_target_after_the_live_set(self):
        self.store.is_online = lambda target: False
        with self.assertRaises(SettingNotStoredError) as cm:
            self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)
        self.assertIsInstance(cm.exception.__cause__, TargetOfflineError)

    def test_checks_before_the_live_set(self):
        # Fixture: a step that the store cannot take
        self.store.max_script = 10

        # Test
        with self.assertRaises(MessageTooLargeError):
            self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)

        # Assert: nothing applied, nothing stored
        self.assertEqual([], self.cam_requests())
        self.assertEqual([], self.writes())

    def test_secret(self):
        # Test
        self.cam().set('wifi.psk', 'hunter2', stored=True, secret=True)

        # Assert
        name = path_script_name('wifi.psk')
        steps = self.store.scripts[('deck:bcCam', name)]
        self.assertEqual(0x01, steps[2])
        self.assertEqual([Step(MessageKind.SET, 'wifi.psk', None, True, None)],
                         self.sut.storage.read('deck:bcCam', name))
        # Sent live as a plain SET
        self.assertEqual(0x02, self.cam_requests()[0][0])

    def test_secret_value_errors_are_masked(self):
        with self.assertRaises(ValueError) as cm:
            self.cam().set('wifi.psk', 'x' * 300, stored=True, secret=True)
        self.assertNotIn('x' * 300, str(cm.exception))
        self.assertEqual([], self.cam_requests())

    def _refuse_sets(self, detail, after=0):
        """The deck refuses every SET after the first `after` ones with INVALID_VALUE and detail"""
        default = self.fw._default_endpoint
        sets = []

        def endpoint(endpoint_id, request):
            if endpoint_id == CAM_ID and request[0] == MessageKind.SET:
                sets.append(request)
                if len(sets) > after:
                    return [(0, error(request, ApiserviceErrorCode.INVALID_VALUE, detail))]
            return default(endpoint_id, request)
        self.fw._default_endpoint = endpoint

    def test_secret_set_error_withholds_the_detail(self):
        # Fixture: the deck repeats the value in its detail
        self._refuse_sets(b'123456789 > max 99')

        # Test
        with self.assertRaises(EndpointError) as cm:
            self.cam().set('wifi.pin', 123456789, ValueType.U32, stored=True, secret=True)

        # Assert: code and path kept, detail withheld, original not chained
        e = cm.exception
        self.assertEqual(ApiserviceErrorCode.INVALID_VALUE, e.code)
        self.assertNotIn('123456789', str(e))
        self.assertNotIn('123456789', e.detail)
        self.assertIn('wifi.pin', e.detail)
        self.assertIn('secret', e.detail)
        self.assertIsNone(e.__cause__)
        self.assertIsNone(e.__context__)
        self.assertEqual([], self.writes())

    def test_secret_set_error_after_the_write_withholds_the_detail(self):
        # Fixture: the SET after the write is refused
        self._refuse_sets(b'value hunter2 refused', after=1)

        # Test
        with self.assertRaises(EndpointError) as cm:
            self.cam().set('wifi.psk', 'hunter2', stored=True, secret=True)

        # Assert
        self.assertEqual(['SET', 'write', 'SET'], self.sets_and_writes())
        self.assertNotIn('hunter2', str(cm.exception))
        self.assertIsNone(cm.exception.__context__)

    def test_set_error_detail_is_kept_without_secret(self):
        self._refuse_sets(b'123456789 > max 99')
        with self.assertRaises(EndpointError) as cm:
            self.cam().set('camera.exposure', 123456789, ValueType.U32, stored=True)
        self.assertEqual('123456789 > max 99', cm.exception.detail)

    def test_secret_needs_stored(self):
        with self.assertRaisesRegex(ValueError, 'stored=True'):
            self.cam().set('wifi.psk', 'hunter2', secret=True)
        self.assertEqual([], self.fw.requests)

    def test_plain_set_does_not_touch_the_store(self):
        self.cam().set('camera.exposure', 400, ValueType.U16)
        self.assertEqual([], self.store_requests())
        self.assertEqual(1, len(self.cam_requests()))

    def test_unstore(self):
        # Fixture
        cam = self.cam()
        cam.set('camera.exposure', 400, ValueType.U16, stored=True)

        # Test
        cam.unstore('camera.exposure')
        cam.unstore('camera.exposure')

        # Assert
        self.assertEqual({}, self.store.scripts)
        self.assertEqual(encode_script_id('deck:bcCam', self.NAME), decode_value(self.writes()[-1][16:]).value)

    def test_unstore_works_while_the_target_is_offline(self):
        # Fixture
        cam = self.cam()
        cam.set('camera.exposure', 400, ValueType.U16, stored=True)
        self.store.is_online = lambda target: False

        # Test
        cam.unstore('camera.exposure')

        # Assert
        self.assertEqual({}, self.store.scripts)


class StoreVersionTest(StorageTestBase):

    @staticmethod
    def _contracts(*contracts):
        return list(contracts)

    def test_read_once_per_connection(self):
        # Test
        self.sut.storage.scripts()
        self.sut.storage.free()
        stored(self.cam()).set('a', 'x')

        # Assert
        self.assertEqual(1, len(self.store_requests(MessageKind.GET, 'meta.contract_count')))
        self.assertEqual((0, 1), self.sut.storage.version)

    def test_each_spoken_version_is_accepted(self):
        for minor in (1, 2, 3):
            with self.subTest(minor=minor):
                self.store.contracts = self._contracts(
                    ('meta', 'meta', 3, 0), ('storage', 'storage', 0, minor, 0x80))
                self.sut.storage._disconnected()
                self.sut.refresh_contracts()
                self.assertEqual([], self.sut.storage.scripts())
                self.assertEqual((0, minor), self.sut.storage.version)

    def test_unknown_minor_of_major_0_is_refused(self):
        # A major 0 contract matches only its exact minor
        self.store.contracts = self._contracts(('storage', 'storage', 0, 4))
        with self.assertRaisesRegex(StoreVersionError, 'storage 0.4.*speaks 0.3 and 0.2 and 0.1'):
            self.sut.storage.scripts()

    def test_other_major_is_refused(self):
        # Fixture
        self.store.contracts = self._contracts(('storage', 'storage', 1, 0))

        # Test
        with self.assertRaisesRegex(StoreVersionError, 'storage 1.0.*speaks 0.3 and 0.2 and 0.1') as cm:
            self.sut.storage.scripts()

        # Assert: refused before any storage request
        self.assertIsInstance(cm.exception, ApiserviceError)
        self.assertEqual(['meta.contract_count', 'meta.contract'],
                         [_decode_path(r, 2)[0] for r in self.store_requests()])
        with self.assertRaises(StoreVersionError):
            stored(self.cam()).set('a', 'x')
        self.assertEqual([], self.writes())

    def test_missing_contract_is_refused(self):
        self.store.contracts = self._contracts(('meta', 'meta', 0, 1))
        with self.assertRaisesRegex(StoreVersionError, 'does not serve storage'):
            self.sut.storage.free()

    def test_other_namespace_is_refused(self):
        self.store.contracts = self._contracts(('store', 'storage', 0, 1))
        with self.assertRaisesRegex(StoreVersionError, "under 'store'.*'storage'"):
            self.sut.storage.free()
        self.assertEqual(['meta.contract_count', 'meta.contract'],
                         [_decode_path(r, 2)[0] for r in self.store_requests()])
        self.assertIsNone(self.sut.storage.version)


class ReconnectTest(StorageTestBase):
    """The version and the limits are read again on the next connection"""

    def _use_the_store(self):
        self.sut.storage.scripts()
        stored(self.cam()).set('a', 'x')

    def test_reset_on_disconnect(self):
        for name, args in (('connection_lost', ('radio://0/80/2M', 'lost')), ('disconnected', ('radio://0/80/2M',))):
            with self.subTest(callback=name):
                caller = getattr(self.cf, name)
                # Fixture
                self.fw.requests.clear()
                self._use_the_store()
                self.assertEqual((0, 1), self.sut.storage.version)

                # Test
                caller.call(*args)

                # Assert
                self.assertIsNone(self.sut.storage.version)
                self.store.contracts = self._contracts_minor(2)
                self.store.max_script = 20
                self._use_the_store()
                self.assertEqual((0, 2), self.sut.storage.version)
                self.assertEqual(20, self.sut.storage.max_script())
                self.assertEqual(2, len(self.store_requests(MessageKind.GET, 'meta.contract_count')))
                self.assertEqual(2, len(self.store_requests(MessageKind.GET, 'storage.max_script')))
                self.store.contracts = self._contracts_minor(1)
                self.store.max_script = 180
                caller.call(*args)

    @staticmethod
    def _contracts_minor(minor):
        return [('storage', 'storage', 0, minor)]


class ContractTargetTest(StorageTestBase):
    """Scripts with contract targets (storage 0.3)"""

    WIFI = ContractTarget('wifi', 1, 0)
    CAMERA = ContractTarget('bcCam.camera', 1, 0)

    def setUp(self):
        super().setUp()
        self.store.contracts = CONTRACTS_0_3
        self.store.scripts[('deck:bcCam', '')] = STEP_EXPOSURE
        self.store.scripts[(self.WIFI, '')] = STEP_EXPOSURE
        # The deck serves bcCam.camera 1.2 at 'camera'
        self.store.is_online = lambda target: target in ('deck:bcCam', self.CAMERA)

    def camera_binding(self):
        """The binding of bcCam.camera@1.0 on the deck, as cf.camera.binding() finds it"""
        return ContractBinding(self.cam(), Contract('camera', 'bcCam.camera', 1, 2), ContractSpec('bcCam.camera', 1, 0))

    @staticmethod
    def step(path, value):
        return encode_step(build_set(0, path, value, ValueType.U16))

    def test_scripts_lists_them(self):
        # Test
        scripts = self.sut.storage.scripts()

        # Assert
        # In run order: contract targets first
        self.assertEqual([(self.WIFI, ''), ('deck:bcCam', '')], [(info.target, info.name) for info in scripts])
        self.assertEqual(b'\x01\x04wifi\x01\x00\x00', scripts[0].script_id)
        self.assertEqual('contract wifi@1.0 (default): 23 B, crc 0x{:08x}'.format(zlib.crc32(STEP_EXPOSURE)),
                         str(scripts[0]))

    def test_run_all_completes_their_results(self):
        # Fixture: only the first group fits the answer
        self.store.response_limit = 20

        # Test
        results = self.sut.storage.run_all()

        # Assert
        self.assertEqual([self.WIFI, 'deck:bcCam'], [script.target for script in results.scripts])
        self.assertTrue(results.ok)
        request = self.store_requests(MessageKind.CMD, 'storage.results')[0]
        self.assertEqual(script_id_of('deck:bcCam', ''), decode_value(request[18:]).value)

    def test_results_of_a_contract_target(self):
        # Fixture
        self.assertFalse(self.sut.storage.results(self.WIFI).ran)
        self.sut.storage.run_all()

        # Test
        results = self.sut.storage.results(self.WIFI)

        # Assert
        self.assertEqual([self.WIFI], [script.target for script in results.scripts])
        self.assertTrue(results.ok)

    def test_a_binding_targets_the_version_it_was_found_with(self):
        # Test
        script = stored(self.camera_binding())

        # Assert: 1.0 as asked for, not 1.2 as the deck serves it
        self.assertEqual(self.CAMERA, script.target)

    def test_a_binding_without_a_spec_targets_the_served_version(self):
        binding = ContractBinding(self.cam(), Contract('camera', 'bcCam.camera', 1, 2))
        self.assertEqual(ContractTarget('bcCam.camera', 1, 2), stored(binding).target)

    def test_commit_stores_the_relative_paths(self):
        # Test
        with stored(self.camera_binding()) as script:
            script.set('exposure', 400, ValueType.U16)

        # Assert
        self.assertEqual(self.step('exposure', 400), self.store.scripts[(self.CAMERA, '')])
        request = self.store_requests(MessageKind.CMD, 'storage.write')[0]
        self.assertEqual(b'\x01\x0cbcCam.camera\x01\x00\x00' + self.step('exposure', 400),
                         decode_value(request[3 + len('storage.write'):]).value)

    def test_read_run_and_delete_by_contract_target(self):
        # Fixture
        with stored(self.camera_binding(), 'night') as script:
            script.set('exposure', 400, ValueType.U16)

        # Test and assert
        self.assertEqual(['exposure'], [step.path for step in self.sut.storage.read(self.CAMERA, 'night')])
        self.assertTrue(self.sut.storage.run(self.CAMERA, 'night').ok)
        self.assertTrue(self.sut.storage.results(self.camera_binding(), 'night').ok)
        self.sut.storage.delete(self.camera_binding(), 'night')
        self.assertNotIn((self.CAMERA, 'night'), self.store.scripts)

    def test_step_size_counts_the_namespace(self):
        # Fixture: SET x u16 is 8 bytes, 15 with 'camera.' before the path
        self.fw.limits[1] = (14, 256)

        # Test and assert
        with self.assertRaisesRegex(MessageTooLargeError, '15 bytes when sent, deck:bcCam takes at most 14'):
            stored(self.camera_binding()).set('x', 1, ValueType.U16)
        # The same step for the endpoint itself fits
        stored(self.cam()).set('x', 1, ValueType.U16)

    def test_an_older_store_cannot_write_them(self):
        # Fixture
        self.store.contracts = CONTRACTS_0_2
        script = stored(self.camera_binding())
        script.set('exposure', 400, ValueType.U16)

        # Test and assert
        with self.assertRaisesRegex(StoreVersionError, 'storage 0.2, which cannot store a script for '
                                                       'contract bcCam.camera@1.0'):
            script.commit()
        self.assertNotIn((self.CAMERA, ''), self.store.scripts)

    def test_offline_contract_is_reported(self):
        # Fixture: no endpoint serves the contract
        self.store.is_online = lambda target: False
        script = stored(self.camera_binding())
        script.set('exposure', 400, ValueType.U16)

        # Test and assert
        with self.assertRaises(TargetOfflineError) as cm:
            script.commit()
        self.assertIn('contract bcCam.camera@1.0', str(cm.exception))

    def test_a_binding_script_is_for_one_endpoint(self):
        script = stored(self.camera_binding())
        self.assertFalse(script.target.every)
        script.set('exposure', 400, ValueType.U16)
        script.commit()
        request = self.store_requests(MessageKind.CMD, 'storage.write')[0]
        self.assertEqual(0x01, decode_value(request[3 + len('storage.write'):]).value[0])

    def test_every_records_a_script_for_every_endpoint(self):
        every = ContractTarget('bcCam.camera', 1, 0, every=True)
        self.store.is_online = lambda target: target == every

        # Test
        with stored(self.camera_binding(), 'night', every=True) as script:
            script.set('exposure', 400, ValueType.U16)

        # Assert: target type 0x02, listed, read and deleted by its ContractTarget
        request = self.store_requests(MessageKind.CMD, 'storage.write')[0]
        self.assertEqual(b'\x02\x0cbcCam.camera\x01\x00\x05night' + self.step('exposure', 400),
                         decode_value(request[3 + len('storage.write'):]).value)
        self.assertIn(every, [info.target for info in self.sut.storage.scripts()])
        self.assertEqual(['exposure'], [step.path for step in self.sut.storage.read(every, 'night')])
        self.sut.storage.delete(every, 'night')
        self.assertNotIn((every, 'night'), self.store.scripts)

    def test_every_is_only_for_a_binding(self):
        with self.assertRaisesRegex(ValueError, 'every=True is for a script of a contract'):
            stored(self.cam(), every=True)

    def test_ambiguous_target_is_reported(self):
        # Fixture: two decks serve bcCam.camera
        self.store.is_ambiguous = lambda target: target == self.CAMERA
        script = stored(self.camera_binding())
        script.set('exposure', 400, ValueType.U16)

        # Test and assert
        with self.assertRaises(TargetAmbiguousError) as cm:
            script.commit()
        self.assertEqual(self.CAMERA, cm.exception.target)
        self.assertEqual('target ambiguous', cm.exception.detail)
        self.assertIn('Several endpoints serve contract bcCam.camera@1.0', str(cm.exception))
        self.assertNotIn((self.CAMERA, ''), self.store.scripts)

    def test_ambiguous_target_is_reported_for_a_write_session(self):
        # Fixture: a script that needs a write session
        self.store.max_script = 1024
        self.store.is_ambiguous = lambda target: target == self.CAMERA
        script = stored(self.camera_binding())
        for i in range(3):
            script.set('x{}'.format(i), 'x' * 200)

        # Test and assert
        with self.assertRaises(TargetAmbiguousError):
            script.commit()
        self.assertNotIn((self.CAMERA, ''), self.store.scripts)

    def test_camera_store_settings_writes_one_script_for_the_contract(self):
        # Fixture: cf.camera on this store, the deck holding a value for every setting
        self.store.max_script = 1024
        camera = Camera(Mock(apiservice=self.sut))
        camera.binding = lambda timeout=None: self.camera_binding()
        camera._read_writable = lambda timeout: full_values(camera)

        # Test
        result = camera.store_settings()

        # Assert: the default script for one endpoint of bcCam.camera@1.0, every value
        # with its path relative to the contract, within the default limits
        steps = self.store.scripts[(self.CAMERA, '')]
        self.assertEqual(927, len(steps))
        stored_steps = self.sut.storage.read(self.CAMERA)
        self.assertEqual(35, len(stored_steps))
        self.assertEqual(list(result.values), [step.path for step in stored_steps])
        self.assertEqual(b'\x01\x0cbcCam.camera\x01\x00\x00', self.sut.storage.scripts()[0].script_id)
        # The fixture's script for the deck sets camera.exposure, and runs after it
        self.assertEqual({'exposure': [('deck:bcCam', '')]},
                         {name: [(info.target, info.name) for info in scripts]
                          for name, scripts in result.overridden.items()})


class NoStoreTest(StorageTestBase):

    PATHS = ['deck:bcCam']

    def test_no_store_endpoint(self):
        with self.assertRaisesRegex(UnknownEndpointError, 'cf:stm32'):
            self.sut.storage.scripts()


def camera_script(script, steps=20, size=626):
    """Record a script like the Camera Deck's full settings: 20 steps, 626 bytes by default.

    Each step is a SET of a u32 of 10 + len(path) bytes.
    """
    lengths = [(size - 10 * steps) // steps] * steps
    for i in range(size - 10 * steps - sum(lengths)):
        lengths[i] += 1
    for i, length in enumerate(lengths):
        path = 'camera.p{:02d}'.format(i)
        script.set(path + '_' * (length - len(path)), i * 1000, ValueType.U32)
    return script


class StreamedStorageTest(StorageTestBase):
    """storage 0.2: large scripts written in a session and read in pages"""

    def setUp(self):
        super().setUp()
        self.store.contracts = CONTRACTS_0_2
        self.store.max_script = 1024
        self.store.budget = 2048

    def paths(self):
        """Paths of the storage commands sent to cf:stm32, without the reads of its contracts"""
        return [path for path in (_decode_path(r, 2)[0] for r in self.store_requests(MessageKind.CMD))
                if path != 'meta.contract']

    def args(self, path):
        return [decode_value(r[_decode_path(r, 2)[1]:]).value for r in self.store_requests(MessageKind.CMD, path)]

    def test_full_camera_script_is_written_in_chunks_of_whole_steps(self):
        # Fixture
        script = camera_script(stored(self.cam(), 'full'))
        self.assertEqual((20, 626), (len(script.steps), script.size))
        steps = b''.join(script._encoded)

        # Test
        script.commit()

        # Assert: 1 begin, 3 chunks of whole steps of at most 229 bytes, 1 commit
        self.assertEqual(['storage.write_begin'] + ['storage.write_chunk'] * 3 + ['storage.write_commit'], self.paths())
        token = self.store.token
        self.assertEqual([encode_script_id('deck:bcCam', 'full') + struct.pack('<H', 626)],
                         self.args('storage.write_begin'))
        offset = 0
        for chunk in self.args('storage.write_chunk'):
            self.assertEqual((token, offset), struct.unpack_from('<BH', chunk))
            self.assertLessEqual(len(chunk) - 3, 229)
            decode_steps(chunk[3:])
            offset += len(chunk) - 3
        self.assertEqual(626, offset)
        self.assertEqual([struct.pack('<BI', token, zlib.crc32(steps))], self.args('storage.write_commit'))
        self.assertEqual(steps, self.store.scripts[('deck:bcCam', 'full')])
        self.assertIsNone(self.store.session)
        self.assertTrue(all(len(r) <= 256 for r in self.store_requests(MessageKind.CMD, 'storage.write_chunk')))

    def test_full_camera_script_reads_back_in_pages_and_runs(self):
        # Fixture
        script = camera_script(stored(self.cam(), 'full'))
        script.commit()
        self.fw.requests.clear()

        # Test
        steps = self.sut.storage.read(self.cam(), 'full')

        # Assert: pages of whole steps by step index, until an empty one
        self.assertEqual(script.steps, steps)
        firsts = [arg[-1] for arg in self.args('storage.read')]
        self.assertEqual(0, firsts[0])
        self.assertEqual(20, firsts[-1])
        self.assertEqual(4, len(firsts))
        self.assertTrue(script.run().ok)

    def test_commit_and_run_of_a_large_script(self):
        results = camera_script(stored(self.cam(), 'full')).commit_and_run()
        self.assertTrue(results.ok)
        self.assertEqual(20, len(results.scripts[0].steps))

    def test_a_script_that_fits_one_write_is_written_with_it(self):
        # Fixture: 18 + 13 (script ID) + 225 = 256 bytes
        script = stored(self.cam())
        script.set('a', 'x' * 218)  # 1 + 2 + 2 + 2 + 218 = 225
        self.assertEqual(225, script.size)

        # Test
        script.commit()

        # Assert
        self.assertEqual(['storage.write'], self.paths())
        self.assertIn(('deck:bcCam', ''), self.store.scripts)

    def test_one_byte_more_than_one_write_takes_a_session(self):
        # Fixture: 18 + 13 + 226 = 257 bytes
        script = stored(self.cam())
        script.set('a', 'x' * 219)

        # Test
        script.commit()

        # Assert
        self.assertEqual(['storage.write_begin', 'storage.write_chunk', 'storage.write_commit'], self.paths())

    def test_long_name_takes_a_session_rather_than_less_room(self):
        # Fixture: the 0.1 limit of a long name (see test_long_name_leaves_less_room_in_the_bridge_message)
        script = stored(self.cam(), 'x' * 31)
        script.set('a', 'x' * 193)

        # Test
        script.commit()

        # Assert
        self.assertEqual(['storage.write_begin', 'storage.write_chunk', 'storage.write_commit'], self.paths())
        self.assertIn(('deck:bcCam', 'x' * 31), self.store.scripts)

    def test_delete_is_an_empty_write(self):
        # Fixture
        camera_script(stored(self.cam(), 'full')).commit()
        self.fw.requests.clear()

        # Test
        with stored(self.cam(), 'full'):
            pass
        self.sut.storage.delete('deck:bcCam', 'full')

        # Assert
        self.assertEqual(['storage.write', 'storage.write'], self.paths())
        self.assertEqual({}, self.store.scripts)

    def test_limits_are_read_once_with_max_steps(self):
        # Test
        for name in ('a', 'b'):
            stored(self.cam(), name).set('a', 'x')
        camera_script(stored(self.cam(), 'full')).commit()

        # Assert
        self.assertEqual(1, len(self.store_requests(MessageKind.GET, 'storage.max_script')))
        self.assertEqual(1, len(self.store_requests(MessageKind.GET, 'storage.max_steps')))
        self.assertEqual(1024, self.sut.storage.max_script())

    def test_store_0_1_is_not_asked_for_max_steps(self):
        self.store.contracts = CONTRACTS_0_1
        self.store.max_script = 180
        stored(self.cam()).set('a', 'x')
        self.assertEqual([], self.store_requests(MessageKind.GET, 'storage.max_steps'))
        self.assertEqual(1, len(self.store_requests(MessageKind.GET, 'storage.max_script')))

    def test_too_many_steps(self):
        # Fixture
        self.store.max_steps = 3
        script = stored(self.cam())
        for _ in range(3):
            script.cmd('b')

        # Test
        with self.assertRaisesRegex(MessageTooLargeError, 'Step 3 .* 4 steps, the store takes at most 3'):
            script.cmd('b')

        # Assert
        self.assertEqual(3, len(script.steps))

    def test_script_too_large_for_the_store(self):
        # Fixture: 626 + 398 = 1024 bytes
        script = camera_script(stored(self.cam(), 'full'))
        script.set('a', 'x' * 191)  # 1 + 2 + 2 + 2 + 191 = 198
        script.set('a', 'x' * 193)  # 200

        # Test
        with self.assertRaisesRegex(MessageTooLargeError, 'Step 22 .* 1029 bytes, the store takes at most 1024'):
            script.cmd('b')

        # Assert
        self.assertEqual(1024, script.size)
        script.commit()
        self.assertEqual(1024, len(self.store.scripts[('deck:bcCam', 'full')]))

    def test_step_must_fit_a_chunk(self):
        # Fixture: a chunk carries 256 - 27 = 229 bytes of steps
        script = stored(self.cam())
        script.set('a', 'x' * 222)  # 1 + 2 + 2 + 2 + 222 = 229

        # Test
        with self.assertRaisesRegex(MessageTooLargeError, 'Step 1 .* is 230 bytes, the store takes steps of at most '
                                                          '229'):
            script.set('a', 'x' * 223)

        # Assert
        script.commit()
        self.assertEqual(1, len(self.store_requests(MessageKind.CMD, 'storage.write_chunk')))

    def test_store_max_request_sets_the_chunk_size(self):
        # Fixture: chunks of at most 128 - 27 = 101 bytes, so 3 steps of 31 or 32 bytes
        self.fw.limits[STORE_ID] = (128, 256)
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        script.commit()

        # Assert
        chunks = self.store_requests(MessageKind.CMD, 'storage.write_chunk')
        self.assertEqual(7, len(chunks))
        self.assertTrue(all(len(chunk) <= 128 for chunk in chunks))
        self.assertEqual(b''.join(script._encoded), self.store.scripts[('deck:bcCam', 'full')])

    def test_bridge_max_message_sets_the_chunk_size(self):
        self.fw.max_message = 128
        script = camera_script(stored(self.cam(), 'full'))
        script.commit()
        self.assertEqual(7, len(self.store_requests(MessageKind.CMD, 'storage.write_chunk')))

    def test_begin_to_a_target_that_is_not_online(self):
        # Fixture
        script = camera_script(stored(self.cam(), 'full'))
        self.fw.ready[CAM_ID] = False

        # Test
        with self.assertRaises(TargetOfflineError) as cm:
            script.commit()

        # Assert: no session to abort
        self.assertEqual('deck:bcCam', cm.exception.target)
        self.assertIsNone(cm.exception.__cause__)
        self.assertEqual(['storage.write_begin'], self.paths())

    def test_begin_with_the_store_full(self):
        # Fixture
        self.store.budget = 600
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        with self.assertRaises(StoreFullError):
            script.commit()

        # Assert
        self.assertEqual(['storage.write_begin'], self.paths())
        self.assertEqual({}, self.store.scripts)

    def test_rejected_chunk_aborts_and_keeps_the_old_script(self):
        # Fixture
        self.store.scripts[('deck:bcCam', 'full')] = STEP_EXPOSURE
        self.store.fail['storage.write_chunk'] = (ApiserviceErrorCode.INVALID_VALUE, b'step too large for target')
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        with self.assertRaises(EndpointError) as cm:
            script.commit()

        # Assert
        self.assertEqual('step too large for target', cm.exception.detail)
        self.assertEqual(['storage.write_begin', 'storage.write_chunk', 'storage.write_abort'], self.paths())
        self.assertEqual([self.store.token], self.args('storage.write_abort'))
        abort = self.store_requests(MessageKind.CMD, 'storage.write_abort')[0]
        self.assertEqual(ValueType.U8, decode_value(abort[_decode_path(abort, 2)[1]:]).type)
        self.assertIsNone(self.store.session)
        self.assertEqual(STEP_EXPOSURE, self.store.scripts[('deck:bcCam', 'full')])

    def other_session(self, name='other', release_after=None):
        """Open a write session of another client, ended after release_after seconds (never with None)"""
        self.store.session = {'token': 200, 'key': ('deck:bcCam', name), 'size': 10, 'steps': b'', 'count': 0}
        if release_after is not None:
            def release():
                time.sleep(release_after)
                self.fw.run_on_thread(lambda: setattr(self.store, 'session', None))
            threading.Thread(target=release, daemon=True).start()

    def test_waits_for_another_clients_session(self):
        # Fixture
        self.other_session(release_after=0.3)
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        script.commit()

        # Assert: begin is sent again until the other session ends
        begins = len(self.store_requests(MessageKind.CMD, 'storage.write_begin'))
        self.assertGreater(begins, 1)
        self.assertEqual(['storage.write_begin'] * begins + ['storage.write_chunk'] * 3 + ['storage.write_commit'],
                         self.paths())
        self.assertEqual(626, len(self.store.scripts[('deck:bcCam', 'full')]))

    def test_busy_until_the_timeout(self):
        # Fixture
        self.store.scripts[('deck:bcCam', 'full')] = STEP_EXPOSURE
        self.other_session()
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        start = time.monotonic()
        with self.assertRaisesRegex(ApiserviceBusyError, 'still busy with another write.*nothing was written') as cm:
            script.commit(timeout=0.5)

        # Assert: the other session is untouched, and nothing more was sent
        self.assertGreater(time.monotonic() - start, 0.35)
        self.assertIsNone(cm.exception.__cause__)
        self.assertEqual({'storage.write_begin'}, set(self.paths()))
        self.assertEqual(('deck:bcCam', 'other'), self.store.session['key'])
        self.assertEqual(STEP_EXPOSURE, self.store.scripts[('deck:bcCam', 'full')])

    def test_write_and_delete_of_the_script_being_written_wait(self):
        # Fixture: another client writes the script 'a'
        self.store.scripts[('deck:bcCam', 'b')] = STEP_EXPOSURE
        self.other_session('a', release_after=0.3)

        # Test
        with stored(self.cam(), 'b') as script:
            script.cmd('b')
        other_script_written = ('deck:bcCam', 'b') in self.store.scripts and self.store.session is not None
        with stored(self.cam(), 'a') as script:
            script.cmd('a')
        self.other_session('a', release_after=0.3)
        self.sut.storage.delete('deck:bcCam', 'a')

        # Assert: another script is written at once; the script being written waits
        self.assertTrue(other_script_written)
        self.assertNotIn(('deck:bcCam', 'a'), self.store.scripts)
        self.assertGreater(len(self.writes()), 3)

    def test_one_shot_write_busy_until_the_timeout(self):
        self.other_session('a')
        script = stored(self.cam(), 'a')
        script.cmd('a')
        with self.assertRaises(ApiserviceBusyError):
            script.commit(timeout=0.3)
        with self.assertRaises(ApiserviceBusyError):
            self.sut.storage.delete('deck:bcCam', 'a', timeout=0.3)

    def test_sessions_of_one_client_take_turns(self):
        # Fixture
        scripts = [camera_script(stored(self.cam(), name)) for name in ('one', 'two', 'three')]
        errors = []

        def commit(script):
            try:
                script.commit()
            except Exception as e:  # noqa: B902
                errors.append(e)

        # Test
        threads = [threading.Thread(target=commit, args=(script,)) for script in scripts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        # Assert: no busy answer, and each session is whole before the next begins
        self.assertEqual([], errors)
        self.assertEqual(3, len(self.store_requests(MessageKind.CMD, 'storage.write_begin')))
        session = ['storage.write_begin'] + ['storage.write_chunk'] * 3 + ['storage.write_commit']
        self.assertEqual(session * 3, self.paths())
        self.assertEqual(3, len(self.store.scripts))

    def test_lock_wait_counts_in_the_timeout(self):
        self.sut.storage._session_lock.acquire()
        try:
            with self.assertRaisesRegex(ApiserviceBusyError, 'Another write session of this client'):
                camera_script(stored(self.cam(), 'full')).commit(timeout=0.2)
        finally:
            self.sut.storage._session_lock.release()
        self.assertEqual([], self.paths())

    def test_session_ended_before_the_commit(self):
        # Fixture: the session times out on the Crazyflie (10 s idle) before the commit
        script = camera_script(stored(self.cam(), 'full'))
        original = self.store._storage_write_commit

        def commit(request, arg):
            self.store.session = None
            return original(request, arg)
        self.store._storage_write_commit = commit

        # Test
        with self.assertRaises(WriteSessionLostError):
            script.commit()

        # Assert
        self.assertEqual({}, self.store.scripts)
        self.assertEqual('storage.write_abort', self.paths()[-1])

    def test_target_offline_at_the_commit(self):
        # Fixture: the deck goes down during the session
        def deck_down(request):
            self.fw.ready[CAM_ID] = False
        self.store.on_chunk = deck_down
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        with self.assertRaises(TargetOfflineError):
            script.commit()

        # Assert: chunks are still taken, the commit is refused
        self.assertEqual(3, len(self.store_requests(MessageKind.CMD, 'storage.write_chunk')))
        self.assertEqual({}, self.store.scripts)

    def test_crc_mismatch_at_the_commit(self):
        # Fixture: a chunk is corrupted on its way (the store checks the CRC)
        original = self.store._storage_write_chunk

        def corrupt(request, arg):
            return original(request, arg[:-1] + bytes((arg[-1] ^ 1,)))
        self.store._storage_write_chunk = corrupt
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        with self.assertRaises(EndpointError) as cm:
            script.commit()

        # Assert
        self.assertEqual('crc mismatch', cm.exception.detail)
        self.assertEqual({}, self.store.scripts)

    def test_chunk_timeout_aborts(self):
        # Fixture: the store never answers the second chunk
        self.store.scripts[('deck:bcCam', 'full')] = STEP_EXPOSURE
        original = self.store._storage_write_chunk
        chunks = []

        def chunk(request, arg):
            chunks.append(arg)
            return HOLD if len(chunks) == 2 else original(request, arg)
        self.store._storage_write_chunk = chunk
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        with self.assertRaises(WriteInterruptedError) as cm:
            script.commit(timeout=0.3)

        # Assert: known not written
        self.assertIsInstance(cm.exception.__cause__, ApiserviceTimeoutError)
        self.assertNotIsInstance(cm.exception, ApiserviceTimeoutError)
        self.assertRegex(str(cm.exception), 'nothing was written, the old script is kept')
        self.assertEqual('storage.write_abort', self.paths()[-1])
        self.assertIsNone(self.store.session)
        self.assertEqual(STEP_EXPOSURE, self.store.scripts[('deck:bcCam', 'full')])

    def test_commit_timeout_is_unknown_and_the_abort_does_not_undo_it(self):
        # Fixture: the store applies the commit, but its answer is lost
        self.store.scripts[('deck:bcCam', 'full')] = STEP_EXPOSURE
        original = self.store._storage_write_commit

        def commit(request, arg):
            original(request, arg)
            return HOLD
        self.store._storage_write_commit = commit
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        with self.assertRaises(ApiserviceTimeoutError) as cm:
            script.commit(timeout=0.5)

        # Assert: outcome unknown to the client; the abort that follows is a no-op
        self.assertNotIsInstance(cm.exception, WriteInterruptedError)
        self.assertEqual('storage.write_abort', self.paths()[-1])
        self.assertEqual(b''.join(script._encoded), self.store.scripts[('deck:bcCam', 'full')])

    def test_begin_timeout_sends_no_abort(self):
        self.store._storage_write_begin = lambda request, arg: HOLD
        with self.assertRaises(WriteInterruptedError) as cm:
            camera_script(stored(self.cam(), 'full')).commit(timeout=0.3)
        self.assertIsInstance(cm.exception.__cause__, ApiserviceTimeoutError)
        self.assertEqual(['storage.write_begin'], self.paths())

    def test_interrupted_begin_sends_no_abort(self):
        # Fixture: Ctrl-C while write_begin waits
        original = ApiserviceEndpoint.cmd

        def cmd(endpoint, path, *args, **kwargs):
            if path == 'storage.write_begin':
                raise KeyboardInterrupt
            return original(endpoint, path, *args, **kwargs)
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        with mock.patch.object(ApiserviceEndpoint, 'cmd', cmd):
            with self.assertRaises(KeyboardInterrupt):
                script.commit()

        # Assert
        self.assertEqual([], self.paths())
        self.assertFalse(self.sut.storage._session_lock.locked())

    def test_disconnect_during_the_session(self):
        # Fixture: the link drops while a chunk waits for its answer
        self.store._storage_write_chunk = lambda request, arg: HOLD
        script = camera_script(stored(self.cam(), 'full'))

        def drop():
            if wait_until(lambda: self.fw.held):
                self.cf.connection_lost.call('radio://0/80/2M', 'lost')
        threading.Thread(target=drop, daemon=True).start()

        # Test: the abort cannot be sent; the commit was not, so nothing was written
        with self.assertRaises(WriteInterruptedError) as cm:
            script.commit()

        # Assert
        self.assertIsInstance(cm.exception.__cause__, ApiserviceDisconnectedError)
        self.assertFalse(self.sut.storage._session_lock.locked())

    def test_reconnect_to_smaller_limits_refuses_before_the_session(self):
        cases = [
            ('chunk', lambda: self.fw.limits.__setitem__(STORE_ID, (128, 256)),
             r'Step 0 of deck:bcCam/big is 229 bytes, the store takes steps of at most 101'),
            ('steps', lambda: setattr(self.store, 'max_steps', 1),
             r'deck:bcCam/big has 2 steps, the store takes at most 1'),
            ('size', lambda: setattr(self.store, 'max_script', 300),
             r'deck:bcCam/big is 458 bytes, the store takes at most 300'),
        ]
        for label, shrink, message in cases:
            with self.subTest(label):
                # Fixture: recorded with 256-byte messages, then a new connection with smaller limits
                script = stored(self.cam(), 'big')
                script.set('a', 'x' * 222)  # 229 bytes
                script.set('a', 'x' * 222)
                self.cf.connection_lost.call('radio://0/80/2M', 'lost')
                shrink()
                self.fw.requests.clear()

                # Test
                with self.assertRaisesRegex(MessageTooLargeError, message):
                    script.commit()

                # Assert: no session was opened
                self.assertEqual([], self.paths())
                self.fw.limits[STORE_ID] = (256, 256)
                self.store.max_steps = 40
                self.store.max_script = 1024
                self.cf.connection_lost.call('radio://0/80/2M', 'lost')

    def test_disconnect_callback_during_a_commit_keeps_its_version(self):
        # Fixture: the link thread clears the version (a disconnect callback)
        # while the limits are read
        handle = self.store.handle

        def racing_handle(request):
            if _decode_path(request, 2)[0] == 'storage.max_script':
                self.sut.storage._disconnected()
            return handle(request)
        self.store.handle = racing_handle
        script = camera_script(stored(self.cam(), 'full'))

        # Test
        script.commit()

        # Assert: the limits were read for the version of their own connection, 0.2,
        # not for the cleared one (which refused the script as too large for 0.1)
        self.assertEqual(1, len(self.store_requests(MessageKind.GET, 'storage.max_steps')))
        self.assertEqual(3, len(self.store_requests(MessageKind.CMD, 'storage.write_chunk')))

    def test_begin_answering_a_bool(self):
        self.store._storage_write_begin = lambda request, arg: value(request, encode_value(True))
        with self.assertRaisesRegex(UnexpectedResponseError, 'storage.write_begin answered True'):
            camera_script(stored(self.cam(), 'full')).commit()
        self.assertEqual(['storage.write_begin'], self.paths())

    def test_read_of_more_than_255_steps_raises(self):
        # Fixture: a store that gives one more step on every page, whatever the step index
        step = encode_step(build_cmd(0, 'b'))
        self.store._storage_read = lambda request, arg: value(request, encode_value(struct.pack('<I', 1) + step))

        # Test
        with self.assertRaisesRegex(UnexpectedResponseError, 'more than 255 steps'):
            self.sut.storage.read('deck:bcCam', 'many')

        # Assert: the step index of a page is a u8
        self.assertEqual(list(range(256)), [arg[-1] for arg in self.args('storage.read')])

    def test_no_room_in_persistent_storage(self):
        # Fixture: the budget has room, the persistent storage has not
        self.store.scripts[('deck:bcCam', 'full')] = STEP_EXPOSURE
        self.store.persistent_room = 200
        large = camera_script(stored(self.cam(), 'full'))
        small = stored(self.cam(), 'small')
        small.set('a', 'x' * 200)

        for script, path in ((large, 'storage.write_begin'), (small, 'storage.write')):
            with self.subTest(path):
                self.fw.requests.clear()
                self.assertGreater(self.sut.storage.free(), script.size)

                # Test
                with self.assertRaises(PersistentStorageFullError) as cm:
                    script.commit()

                # Assert
                self.assertIsInstance(cm.exception, StoreFullError)
                self.assertEqual(ApiserviceErrorCode.COMMAND_REJECTED, cm.exception.code)
                self.assertEqual('not enough room in persistent storage', cm.exception.detail)
                self.assertIsNone(cm.exception.__cause__)
                self.assertEqual([path], self.paths())
                self.assertEqual({('deck:bcCam', 'full'): STEP_EXPOSURE}, self.store.scripts)

    def test_interrupted_commit_aborts(self):
        # Fixture: Ctrl-C at the first chunk
        script = camera_script(stored(self.cam(), 'full'))
        with mock.patch.object(self.sut.storage, '_cmd_ok', side_effect=KeyboardInterrupt):
            # Test
            with self.assertRaises(KeyboardInterrupt):
                script.commit()

        # Assert
        self.assertEqual(['storage.write_begin', 'storage.write_abort'], self.paths())
        self.assertIsNone(self.store.session)

    def test_begin_answering_no_token(self):
        self.store._storage_write_begin = lambda request, arg: value(request, encode_value(0, ValueType.U8))
        with self.assertRaisesRegex(UnexpectedResponseError, 'storage.write_begin answered 0'):
            camera_script(stored(self.cam(), 'full')).commit()

    def test_secrets_in_a_large_script(self):
        # Fixture
        script = camera_script(stored(self.cam(), 'wifi'))
        script.set('wifi.password', 'hunter2', secret=True)
        steps = b''.join(script._encoded)

        # Test
        script.commit()

        # Assert: stored in clear, masked in the pages, dropped from the recorder
        self.assertEqual(steps, self.store.scripts[('deck:bcCam', 'wifi')])
        self.assertIn(b'hunter2', self.args('storage.write_chunk')[-1])
        read = self.sut.storage.read(self.cam(), 'wifi')
        self.assertEqual(Step(MessageKind.SET, 'wifi.password', None, True, None), read[-1])
        self.assertEqual(script.steps, read)
        with self.assertRaisesRegex(RuntimeError, 'dropped'):
            script.commit()

    def test_failed_session_keeps_the_secrets(self):
        self.store.fail['storage.write_commit'] = (ApiserviceErrorCode.INTERNAL_ERROR, b'')
        script = camera_script(stored(self.cam(), 'wifi'))
        script.set('wifi.password', 'hunter2', secret=True)
        with self.assertRaises(EndpointError):
            script.commit()
        self.assertEqual('hunter2', script.steps[-1].value)
        del self.store.fail['storage.write_commit']
        script.commit()
        self.assertIn(('deck:bcCam', 'wifi'), self.store.scripts)

    def test_read_of_a_small_script_is_one_page_and_an_empty_one(self):
        self.store.scripts[('deck:bcCam', '')] = STEP_AUTO_EXPOSURE + STEP_EXPOSURE
        self.assertEqual(2, len(self.sut.storage.read('deck:bcCam')))
        self.assertEqual([0, 2], [arg[-1] for arg in self.args('storage.read')])

    def test_read_of_an_unknown_script(self):
        self.assertEqual([], self.sut.storage.read('deck:bcCam', 'nope'))
        self.assertEqual(1, len(self.args('storage.read')))

    def test_read_checks_the_crc_of_the_pages(self):
        camera_script(stored(self.cam(), 'full')).commit()
        self.store.crc_offset = 1
        with self.assertRaisesRegex(UnexpectedResponseError, 'CRC'):
            self.sut.storage.read('deck:bcCam', 'full')

    def test_read_again_when_rewritten_between_pages(self):
        # Fixture: another client rewrites the script while the second page is asked
        camera_script(stored(self.cam(), 'full')).commit()
        new = camera_script(StoredScript(self.sut.storage, self.cam(), 'full'), steps=10, size=400)

        def rewrite(first):
            if first > 0 and self.store.on_read is not None:
                self.store.on_read = None
                self.store.scripts[('deck:bcCam', 'full')] = b''.join(new._encoded)
        self.store.on_read = rewrite

        # Test
        steps = self.sut.storage.read('deck:bcCam', 'full')

        # Assert
        self.assertEqual(new.steps, steps)
        self.assertEqual(0, self.args('storage.read')[2][-1])

    def test_read_rewritten_twice_raises(self):
        # Fixture: the script changes between every two pages
        camera_script(stored(self.cam(), 'full')).commit()
        counter = [0]

        def rewrite(first):
            if first > 0:
                counter[0] += 1
                self.store.scripts[('deck:bcCam', 'full')] = STEP_EXPOSURE * (20 + counter[0] % 2)
        self.store.on_read = rewrite

        # Test
        with self.assertRaisesRegex(UnexpectedResponseError, 'changed while it was being read, twice'):
            self.sut.storage.read('deck:bcCam', 'full')

    def test_reads_a_script_deleted_between_pages_as_empty(self):
        camera_script(stored(self.cam(), 'full')).commit()

        def delete(first):
            if first > 0:
                self.store.scripts.pop(('deck:bcCam', 'full'), None)
        self.store.on_read = delete
        self.assertEqual([], self.sut.storage.read('deck:bcCam', 'full'))

    def test_large_script_on_a_0_1_store_is_refused_at_the_commit(self):
        # Fixture: recorded with a 0.2 store; the next connection has a 0.1 one
        script = camera_script(stored(self.cam(), 'full'))
        self.cf.connection_lost.call('radio://0/80/2M', 'lost')
        self.store.contracts = CONTRACTS_0_1
        self.fw.requests.clear()

        # Test
        with self.assertRaisesRegex(MessageTooLargeError, r'deck:bcCam/full is 661 bytes, at most 256: cf:stm32 '
                                                          r'serves storage 0.1, which takes a script in one '
                                                          r'request'):
            script.commit()

        # Assert
        self.assertEqual([], self.paths())

    def test_stored_setting_on_a_0_2_store(self):
        self.cam().set('camera.exposure', 400, ValueType.U16, stored=True)
        self.assertEqual(['storage.write'], self.paths())


if __name__ == '__main__':
    unittest.main()

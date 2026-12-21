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
Tests of the API storage encodings, with the golden vectors of the storage
slice spec.
"""
import struct
import unittest
import zlib

from cflib.crazyflie.apiservice_codec import build_cmd
from cflib.crazyflie.apiservice_codec import build_set
from cflib.crazyflie.apiservice_codec import check_script_name
from cflib.crazyflie.apiservice_codec import check_step_path
from cflib.crazyflie.apiservice_codec import ContractTarget
from cflib.crazyflie.apiservice_codec import decode_read
from cflib.crazyflie.apiservice_codec import decode_results
from cflib.crazyflie.apiservice_codec import decode_script_id
from cflib.crazyflie.apiservice_codec import decode_script_list
from cflib.crazyflie.apiservice_codec import decode_step
from cflib.crazyflie.apiservice_codec import decode_steps
from cflib.crazyflie.apiservice_codec import encode_script
from cflib.crazyflie.apiservice_codec import encode_script_id
from cflib.crazyflie.apiservice_codec import encode_step
from cflib.crazyflie.apiservice_codec import MalformedValueError
from cflib.crazyflie.apiservice_codec import MessageKind
from cflib.crazyflie.apiservice_codec import NO_ARG
from cflib.crazyflie.apiservice_codec import script_id_of
from cflib.crazyflie.apiservice_codec import Step
from cflib.crazyflie.apiservice_codec import STEP_SECRET
from cflib.crazyflie.apiservice_codec import UnknownValue
from cflib.crazyflie.apiservice_codec import ValueType

# Golden vectors of the spec
DEFAULT_ID = bytes.fromhex('000a6465636b3a626343616d00')
NAMED_ID = bytes.fromhex('000a6465636b3a626343616d0b6d795f73657474696e6773')
STEP_AUTO_EXPOSURE = bytes.fromhex('1a020014' + b'camera.auto_exposure'.hex() + '010100')
STEP_EXPOSURE = bytes.fromhex('1602000f' + b'camera.exposure'.hex() + '12029001')


class ScriptIdTest(unittest.TestCase):

    def test_golden_default(self):
        self.assertEqual(DEFAULT_ID, encode_script_id('deck:bcCam'))
        self.assertEqual(DEFAULT_ID, encode_script_id('deck:bcCam', ''))

    def test_golden_named(self):
        self.assertEqual(NAMED_ID, encode_script_id('deck:bcCam', 'my_settings'))

    def test_decode(self):
        self.assertEqual(('deck:bcCam', '', len(DEFAULT_ID)), decode_script_id(DEFAULT_ID))
        self.assertEqual(('deck:bcCam', 'my_settings', len(NAMED_ID)), decode_script_id(NAMED_ID))
        self.assertEqual(('deck:bcCam', '', 1 + len(DEFAULT_ID)), decode_script_id(b'\xff' + DEFAULT_ID, 1))

    def test_decode_is_lenient_on_names(self):
        # Fixture: a newer firmware may allow longer names and other characters
        for name in ('x' * 40, 'My-Settings', 'x' * 255):
            with self.subTest(name=name):
                data = b'\x00\x0adeck:bcCam' + bytes((len(name),)) + name.encode('ascii')

                # Test
                decoded = decode_script_id(data)

                # Assert
                self.assertEqual(('deck:bcCam', name, len(data)), decoded)
                self.assertEqual(data, script_id_of('deck:bcCam', name))

    def test_names(self):
        for name in ('', 'a', 'my_settings', '0_9', 'camera.exposure', '.', 'x' * 40):
            with self.subTest(name=name):
                check_script_name(name)
                self.assertEqual(name, decode_script_id(encode_script_id('deck:bcCam', name))[1])
        for name in ('A', 'my-settings', 'é', 'a b', 'x' * 41, 'a:b', 'a/b'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    check_script_name(name)
        with self.assertRaises(TypeError):
            check_script_name(None)

    def test_target_path(self):
        encode_script_id('x' * 27)
        encode_script_id('!~')
        # Printable ASCII, space included (amendment 2)
        self.assertEqual(b'\x00\x0adeck bcCam\x00', encode_script_id('deck bcCam'))
        for target in ('', 'x' * 28, 'deck\tbcCam', 'déck', '\x7f', 'cf:stm32'):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    encode_script_id(target)

    def test_contract_target(self):
        # Fixture: [0x01, id_len, contract_id, major, minor, name_len, name]
        data = b'\x01\x04wifi\x01\x00\x04home'

        # Test
        target, name, end = decode_script_id(data)

        # Assert
        self.assertEqual((ContractTarget('wifi', 1, 0), 'home', len(data)), (target, name, end))
        self.assertEqual('contract wifi@1.0', str(target))
        self.assertEqual(data, script_id_of(target, name))
        self.assertEqual(DEFAULT_ID, script_id_of('deck:bcCam', ''))

    def test_encode_contract_target(self):
        # The default script of bcCam.camera 1.0, as in the firmware's storage doc
        self.assertEqual(bytes.fromhex('010c') + b'bcCam.camera' + bytes.fromhex('010000'),
                         encode_script_id(ContractTarget('bcCam.camera', 1, 0)))
        # The same, for every endpoint
        self.assertEqual(bytes.fromhex('020c') + b'bcCam.camera' + bytes.fromhex('010000'),
                         encode_script_id(ContractTarget('bcCam.camera', 1, 0, every=True)))
        with self.assertRaises(TypeError):
            encode_script_id(ContractTarget('bcCam.camera', 1, 0, every=1))
        encode_script_id(ContractTarget('x' * 24, 0, 255))
        bad = (ContractTarget('', 1, 0), ContractTarget('x' * 25, 1, 0), ContractTarget('bc\tCam', 1, 0),
               ContractTarget('bcCam.camera', 256, 0), ContractTarget('bcCam.camera', 1, -1))
        for target in bad:
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    encode_script_id(target)
        with self.assertRaises(ValueError):
            encode_script_id(ContractTarget('bcCam.camera', 1, 0), 'Bad')

    def test_contract_target_for_every_endpoint(self):
        target = ContractTarget('led.ring', 1, 0, every=True)
        data = script_id_of(target, 'top')
        self.assertEqual((target, 'top', len(data)), decode_script_id(data))
        self.assertEqual('contract led.ring@1.0 on every endpoint', str(target))
        self.assertEqual('contract led.ring@1.0', str(target._replace(every=False)))
        self.assertNotEqual(target, target._replace(every=False))

    def test_malformed(self):
        for data in (b'', b'\x03\x01a\x00', b'\x00\x05ab', b'\x00\x01a', b'\x00\x01a\x03ab', b'\x00\x01a\x01\xff',
                     b'\x01\x01a\x01', b'\x01\x01a\x01\x00'):
            with self.subTest(data=data):
                with self.assertRaises(MalformedValueError):
                    decode_script_id(data)


class StepTest(unittest.TestCase):

    def test_golden_steps(self):
        self.assertEqual(STEP_AUTO_EXPOSURE, encode_step(build_set(0, 'camera.auto_exposure', False)))
        self.assertEqual(STEP_EXPOSURE, encode_step(build_set(0, 'camera.exposure', 400, ValueType.U16)))

    def test_golden_write_argument(self):
        # Test
        argument = encode_script('deck:bcCam', '', STEP_AUTO_EXPOSURE + STEP_EXPOSURE)

        # Assert
        self.assertEqual(DEFAULT_ID + STEP_AUTO_EXPOSURE + STEP_EXPOSURE, argument)
        # The whole storage.write request fits the 18 bytes of overhead the spec counts
        request = build_cmd(0, 'storage.write', argument)
        self.assertEqual(18 + len(argument), len(request))

    def test_secret_sets_flags_bit_0(self):
        step = encode_step(build_set(STEP_SECRET, 'wifi.password', 'hunter2'))
        self.assertEqual(0x01, step[2])
        self.assertEqual(len(step) - 1, step[0])

    def test_cmd_steps(self):
        self.assertEqual(b'\x07\x03\x00\x04a.go', encode_step(build_cmd(0, 'a.go')))
        self.assertEqual(b'\x0a\x03\x00\x04a.go\x10\x01\x05', encode_step(build_cmd(0, 'a.go', 5, ValueType.U8)))

    def test_step_paths_must_be_printable_ascii(self):
        check_step_path('camera.exposure')
        check_step_path(' ~')
        for path in ('a\tb', 'a\x7f', '\x01', 'é', ''):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    check_step_path(path)
        with self.assertRaisesRegex(ValueError, 'printable'):
            encode_step(build_set(0, 'a\nb', 'x'))

    def test_only_set_and_cmd(self):
        with self.assertRaises(MalformedValueError):
            encode_step(b'\x01\x00\x01a')

    def test_decode_steps(self):
        # Test
        steps = decode_steps(STEP_AUTO_EXPOSURE + STEP_EXPOSURE + b'\x07\x03\x00\x04a.go')

        # Assert
        self.assertEqual([
            Step(MessageKind.SET, 'camera.auto_exposure', False, False, ValueType.BOOL),
            Step(MessageKind.SET, 'camera.exposure', 400, False, ValueType.U16),
            Step(MessageKind.CMD, 'a.go', NO_ARG, False, None),
        ], steps)
        self.assertEqual('SET camera.exposure = 400 (U16)', str(steps[1]))
        self.assertEqual('CMD a.go', str(steps[2]))

    def test_masked_secret_step_reads_as_none(self):
        # Fixture: the store replaces the TLV of a secret step by a null TLV
        masked = b'\x07\x02\x01\x02pw\x00\x00'

        # Test
        steps = decode_steps(masked)

        # Assert
        self.assertEqual([Step(MessageKind.SET, 'pw', None, True, None)], steps)
        self.assertEqual('SET pw = <secret> [secret]', str(steps[0]))

    def test_secret_cmd_without_argument_keeps_no_arg(self):
        # Nothing to mask: the store gives it back as it is
        steps = decode_steps(b'\x07\x03\x01\x04a.go')
        self.assertEqual([Step(MessageKind.CMD, 'a.go', NO_ARG, True, None)], steps)

    def test_unknown_value_step(self):
        # 0x22 was ipv4, removed from the protocol: now an unknown type, sent as is
        step = encode_step(build_set(0, 'wifi.ip', UnknownValue(0x22, b'\xc0\xa8\x04\x01')))
        self.assertEqual(bytes.fromhex('10020007') + b'wifi.ip' + bytes.fromhex('2204c0a80401'), step)

    def test_secret_values_are_not_shown(self):
        for step in (Step(MessageKind.SET, 'pw', 'hunter2', True, ValueType.STRING),
                     Step(MessageKind.CMD, 'pw', 'hunter2', True, ValueType.STRING),
                     Step(MessageKind.SET, 'pw', None, True, None)):
            with self.subTest(step=step.kind):
                self.assertNotIn('hunter2', str(step))
                self.assertNotIn('hunter2', repr(step))
                self.assertIn('<secret>', repr(step))
        self.assertEqual('SET pw = <secret> [secret]', str(Step(MessageKind.SET, 'pw', 'hunter2', True)))
        self.assertIn("value='x'", repr(Step(MessageKind.SET, 'pw', 'x', False, ValueType.STRING)))

    def test_unmasked_decode_keeps_secret_value(self):
        step = decode_step(build_set(STEP_SECRET, 'pw', 'x'))
        self.assertEqual(Step(MessageKind.SET, 'pw', 'x', True, ValueType.STRING), step)

    def test_malformed_steps(self):
        cases = [
            b'\x05\x02\x00\x01a',          # len past the end
            b'\x04\x02\x00\x01a',          # SET without value
            b'\x07\x02\x02\x01a\x00\x00',  # unknown flag bit
            b'\x07\x02\x00\x01a\x00\x01',  # TLV past the step
            b'\x08\x02\x00\x01a\x00\x00\x00',  # bytes after the TLV
            b'\x02\x02\x00',               # shorter than kind, flags and path
        ]
        for data in cases:
            with self.subTest(data=data):
                with self.assertRaises(MalformedValueError):
                    decode_steps(data)


class AnswersTest(unittest.TestCase):

    def test_list(self):
        # Fixture
        data = DEFAULT_ID + struct.pack('<IH', 0x11223344, 50) + NAMED_ID + struct.pack('<IH', 7, 23)

        # Test
        records = decode_script_list(data)

        # Assert
        self.assertEqual([('deck:bcCam', '', 0x11223344, 50), ('deck:bcCam', 'my_settings', 7, 23)], records)
        self.assertEqual([], decode_script_list(b''))
        with self.assertRaises(MalformedValueError):
            decode_script_list(DEFAULT_ID + b'\x00\x00')

    def test_read(self):
        steps = STEP_AUTO_EXPOSURE + STEP_EXPOSURE
        crc, decoded = decode_read(struct.pack('<I', zlib.crc32(steps)) + steps)
        self.assertEqual(zlib.crc32(steps), crc)
        self.assertEqual(2, len(decoded))
        # Unknown script: crc 0, no steps
        self.assertEqual((0, []), decode_read(b'\x00\x00\x00\x00'))
        with self.assertRaises(MalformedValueError):
            decode_read(b'\x00\x00')

    def test_results(self):
        # Fixture: step 0 OK, step 1 INVALID_VALUE, step 2 skipped (ECANCELED 140); then an empty group
        data = DEFAULT_ID + bytes((3, 0, 1, 0, 0, 1, 1, 0, 5, 2, 1, 140, 0)) + NAMED_ID + b'\x00'

        # Test
        groups = decode_results(data)

        # Assert
        self.assertEqual([
            ('deck:bcCam', '', [(0, 1, 0, 0), (1, 1, 0, 5), (2, 1, 140, 0)]),
            ('deck:bcCam', 'my_settings', []),
        ], groups)
        self.assertEqual([], decode_results(b''))
        for bad in (DEFAULT_ID, DEFAULT_ID + b'\x01\x00\x00\x00'):
            with self.subTest(data=bad):
                with self.assertRaises(MalformedValueError):
                    decode_results(bad)


class FirmwareVectorsTest(unittest.TestCase):
    """Answers built as the firmware unit tests (test_apiservice_storage.c) expect them byte by byte.

    Endpoint IDs are those of that test setup: cf:stm32 0, deck:bcCam 1, deck:aaa 2.
    """

    CAM = 1
    AAA = 2
    ENOTCONN = 128
    ECANCELED = 140
    INVALID_VALUE = 5

    def test_run_all_after_a_failure(self):
        # testRunAllRunsEveryScriptInReplayOrderAfterAFailure: deck:aaa fails at once, then the
        # two deck:bcCam scripts, in replay order
        data = (bytes.fromhex('0008') + b'deck:aaa' + b'\x00'
                + bytes((2, 0, self.AAA, self.ENOTCONN, 0, 1, self.AAA, self.ECANCELED, 0))
                + DEFAULT_ID + bytes((2, 0, self.CAM, 0, 0, 1, self.CAM, 0, 0))
                + NAMED_ID + bytes((2, 0, self.CAM, 0, 0, 1, self.CAM, 0, 0)))

        # Test
        groups = decode_results(data)

        # Assert
        self.assertEqual([
            ('deck:aaa', '', [(0, 2, 128, 0), (1, 2, 140, 0)]),
            ('deck:bcCam', '', [(0, 1, 0, 0), (1, 1, 0, 0)]),
            ('deck:bcCam', 'my_settings', [(0, 1, 0, 0), (1, 1, 0, 0)]),
        ], groups)

    def test_failed_step_stops_its_script(self):
        # testFailedStepStopsItsScript
        data = DEFAULT_ID + bytes((3, 0, self.CAM, 0, 0, 1, self.CAM, 0, self.INVALID_VALUE,
                                   2, self.CAM, self.ECANCELED, 0))
        self.assertEqual([('deck:bcCam', '', [(0, 1, 0, 0), (1, 1, 0, 5), (2, 1, 140, 0)])], decode_results(data))

    def test_absent_endpoint(self):
        # testRunScriptOfAnAbsentEndpoint: endpoint 0xff, ENOENT
        data = b'\x00\x09deck:gone\x00' + bytes((2, 0, 0xff, 2, 0, 1, 0xff, self.ECANCELED, 0))
        self.assertEqual([('deck:gone', '', [(0, 0xff, 2, 0), (1, 0xff, 140, 0)])], decode_results(data))

    def test_unknown_script_has_no_records(self):
        # testRunAndResultsOfUnknownScriptHaveNoRecords
        self.assertEqual([('deck:bcCam', 'my_settings', [])], decode_results(NAMED_ID + b'\x00'))

    def test_secret_read_and_list(self):
        # testSecretValueIsMaskedOnRead: a secret u8 step on wifi.psk, then the exposure step.
        # CRC and size are those of the steps as read back (testPublishedCrcAndSizeDoNotDependOnSecretValues).
        masked = b'\x0d\x02\x01\x08wifi.psk\x00\x00' + STEP_EXPOSURE
        read = struct.pack('<I', zlib.crc32(masked)) + masked
        listed = DEFAULT_ID + struct.pack('<IH', zlib.crc32(masked), len(masked))

        # Test
        crc, steps = decode_read(read)
        records = decode_script_list(listed)

        # Assert
        self.assertEqual(zlib.crc32(read[4:]), crc)
        self.assertEqual([Step(MessageKind.SET, 'wifi.psk', None, True, None),
                          Step(MessageKind.SET, 'camera.exposure', 400, False, ValueType.U16)], steps)
        self.assertEqual([('deck:bcCam', '', crc, 37)], records)
        self.assertEqual(len(masked), 37)

    def test_former_ipv4_and_unknown_value_types(self):
        # testIpv4AndUnknownValueTypesAreStored: 0x22 was ipv4, removed from the
        # protocol, and is now an unknown type like 0x7f
        ipv4 = bytes.fromhex('10020007') + b'wifi.ip' + bytes.fromhex('2204c0a80401')
        unknown = bytes.fromhex('0b020003') + b'x.y' + bytes.fromhex('7f03010203')
        steps = decode_steps(ipv4 + unknown)
        self.assertEqual(0x22, steps[0].value_type)
        self.assertEqual(UnknownValue(0x22, b'\xc0\xa8\x04\x01'), steps[0].value)
        self.assertEqual(0x7f, steps[1].value_type)
        self.assertEqual(UnknownValue(0x7f, b'\x01\x02\x03'), steps[1].value)


if __name__ == '__main__':
    unittest.main()

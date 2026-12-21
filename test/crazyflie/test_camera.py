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
"""Tests of cf.camera against a mocked cf.apiservice"""
import io
import unittest
from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import patch

import yaml

from cflib.crazyflie.apiservice import AmbiguousContractError
from cflib.crazyflie.apiservice import ApiserviceDisconnectedError
from cflib.crazyflie.apiservice import ApiserviceErrorCode
from cflib.crazyflie.apiservice import ApiserviceTimeoutError
from cflib.crazyflie.apiservice import ContractNotFoundError
from cflib.crazyflie.apiservice import EndpointError
from cflib.crazyflie.apiservice import MalformedValueError
from cflib.crazyflie.apiservice import TypedValue
from cflib.crazyflie.apiservice import UnexpectedResponseError
from cflib.crazyflie.apiservice import ValueType
from cflib.crazyflie.apiservice_codec import Contract
from cflib.crazyflie.apiservice_codec import ContractSpec
from cflib.crazyflie.apiservice_codec import ContractTarget
from cflib.crazyflie.apiservice_storage import ScriptInfo
from cflib.crazyflie.camera import Camera
from cflib.crazyflie.camera import CAMERA_CONTRACT
from cflib.crazyflie.camera import CameraAmbiguousError
from cflib.crazyflie.camera import CameraFraming
from cflib.crazyflie.camera import CameraNotFoundError
from cflib.crazyflie.camera import CameraSettingsFileError
from cflib.crazyflie.camera import Factor
from cflib.crazyflie.camera import GAMMA_INPUTS
from cflib.crazyflie.camera import LensShadingGains
from cflib.crazyflie.camera import Rect
from cflib.crazyflie.camera import Rgb


class CameraTestBase(unittest.TestCase):

    def setUp(self):
        self.cf = MagicMock()
        # The binding of the camera contract, and the endpoint of the deck behind it
        self.binding = MagicMock()
        self.endpoint = self.binding.endpoint
        self.cf.apiservice.contract.return_value = self.binding
        self.camera = Camera(self.cf)

    def remove_deck(self):
        self.cf.apiservice.contract.side_effect = ContractNotFoundError(CAMERA_CONTRACT)


class LookupTest(CameraTestBase):

    def test_contract(self):
        self.assertEqual(CAMERA_CONTRACT, 'bcCam.camera@1.0')

    def test_binding_is_looked_up_on_each_call(self):
        self.assertIs(self.camera.binding(), self.binding)
        self.assertIs(self.camera.binding(timeout=1.5), self.binding)
        self.assertEqual(self.cf.apiservice.contract.call_count, 2)
        self.cf.apiservice.contract.assert_called_with(CAMERA_CONTRACT, 1.5)

    def test_endpoint_is_the_one_of_the_binding(self):
        self.assertIs(self.camera.endpoint(), self.endpoint)

    def test_missing_deck_raises_camera_not_found(self):
        self.remove_deck()
        with self.assertRaises(CameraNotFoundError):
            self.camera.binding()
        with self.assertRaises(CameraNotFoundError):
            self.camera.endpoint()

    def test_more_than_one_deck_raises_camera_ambiguous(self):
        self.cf.apiservice.contract.side_effect = AmbiguousContractError(CAMERA_CONTRACT, [])
        with self.assertRaises(CameraAmbiguousError):
            self.camera.binding()
        # Still a CameraNotFoundError, for callers that only catch that
        with self.assertRaises(CameraNotFoundError):
            self.camera.binding()

    def test_other_errors_pass_through(self):
        self.cf.apiservice.contract.side_effect = ApiserviceDisconnectedError('gone')
        with self.assertRaises(ApiserviceDisconnectedError):
            self.camera.binding()


class PresenceTest(CameraTestBase):

    def test_is_present(self):
        self.assertTrue(self.camera.is_present())

    def test_is_not_present(self):
        self.remove_deck()
        self.assertFalse(self.camera.is_present())

    def test_is_ready(self):
        self.endpoint.is_ready.return_value = True
        self.assertTrue(self.camera.is_ready(timeout=2))
        self.endpoint.is_ready.assert_called_once_with(2)

    def test_present_but_not_ready(self):
        self.endpoint.is_ready.return_value = False
        self.assertTrue(self.camera.is_present())
        self.assertFalse(self.camera.is_ready())

    def test_not_ready_without_deck(self):
        self.remove_deck()
        self.assertFalse(self.camera.is_ready())

    def test_disconnect_is_not_hidden(self):
        self.cf.apiservice.contract.side_effect = ApiserviceDisconnectedError('gone')
        with self.assertRaises(ApiserviceDisconnectedError):
            self.camera.is_present()


# Every setting of camera_api.c in camera-deck-firmware: name, wire type, writable
FIRMWARE_TABLE = {
    'color': (ValueType.BOOL, True),
    'framing': (ValueType.BYTES, True),
    'mirror': (ValueType.BOOL, True),
    'flip': (ValueType.BOOL, True),
    'jpeg_quality': (ValueType.U8, True),
    'auto_exposure': (ValueType.BOOL, True),
    'auto_exposure_target': (ValueType.U8, True),
    'auto_exposure_detect_range': (ValueType.U8, True),
    'auto_exposure_converge_range': (ValueType.U8, True),
    'auto_exposure_speed': (ValueType.U8, True),
    'auto_exposure_zone_weights': (ValueType.BYTES, True),
    'auto_exposure_max_periods': (ValueType.U8, True),
    'auto_exposure_brightness': (ValueType.U8, False),
    'exposure': (ValueType.U32, True),
    'gain_analog': (ValueType.U16, True),
    'gain_digital': (ValueType.U8, True),
    'anti_flicker': (ValueType.BOOL, True),
    'mains_frequency': (ValueType.U8, True),
    'anti_flicker_force_min': (ValueType.BOOL, True),
    'max_frame_rate': (ValueType.U16, True),
    'frame_rate': (ValueType.U16, False),
    'auto_white_balance': (ValueType.BOOL, True),
    'white_balance_red_gain': (ValueType.U16, True),
    'white_balance_blue_gain': (ValueType.U16, True),
    'auto_white_balance_speed': (ValueType.U8, True),
    'auto_white_balance_fine_speed': (ValueType.U8, True),
    'auto_white_balance_tolerance': (ValueType.U8, True),
    'auto_white_balance_min_brightness': (ValueType.U8, True),
    'auto_white_balance_max_brightness': (ValueType.U8, True),
    'auto_white_balance_scene_color': (ValueType.BYTES, False),
    'color_matrix': (ValueType.BYTES, True),
    'saturation': (ValueType.U8, True),
    'sharpness': (ValueType.U16, True),
    'noise_reduction': (ValueType.BOOL, True),
    'noise_reduction_strength': (ValueType.U8, True),
    'gamma': (ValueType.BYTES, True),
    'lens_shading': (ValueType.BOOL, True),
    'lens_shading_gains': (ValueType.BYTES, True),
    'frames_encoded': (ValueType.U32, False),
    'frames_sent': (ValueType.U32, False),
    'frames_dropped_link_stalled': (ValueType.U32, False),
    'frames_dropped_no_memory': (ValueType.U32, False),
    'frames_dropped_send_error': (ValueType.U32, False),
    'frames_dropped_invalid': (ValueType.U32, False),
}

# A framing as camera_api.c puts it on the wire: crop (16, 8, 640, 480), skip (1, 2), binning (1, 1), scale (2, 4)
FRAMING_BYTES = bytes((16, 0, 8, 0, 0x80, 0x02, 0xe0, 0x01, 1, 2, 1, 1, 2, 4))

# Zone weights as camera_api.c puts them on the wire: 16 bytes, row by row from the top left
ZONE_BYTES = bytes((0, 1, 2, 3, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 0))
ZONES = ((0, 1, 2, 3), (1, 1, 1, 1), (2, 2, 2, 2), (3, 3, 3, 0))
FRAMING = CameraFraming(Rect(16, 8, 640, 480), Factor(1, 2), Factor(1, 1), Factor(2, 4))

# A color matrix as camera_api.c puts it on the wire: 9 i16, row by row, little endian
MATRIX = ((77, 150, 29), (-43, -85, 128), (128, -107, -21))
MATRIX_BYTES = bytes((77, 0, 150, 0, 29, 0, 0xd5, 0xff, 0xab, 0xff, 128, 0, 128, 0, 0x95, 0xff, 0xeb, 0xff))

GAMMA = (0, 10, 20, 35, 50, 62, 82, 99, 114, 128, 152, 175, 196, 216, 255)

# Lens shading gains as camera_api.c puts them on the wire: R, Gr, Gb, B, each top left, top right,
# bottom right, bottom left
LENS_BYTES = bytes(range(16))
LENS = LensShadingGains((0, 1, 2, 3), (4, 5, 6, 7), (8, 9, 10, 11), (12, 13, 14, 15))


class SettingTableTest(CameraTestBase):

    def test_settings_match_the_firmware(self):
        settings = self.camera.all_settings()
        self.assertEqual(set(settings), set(FIRMWARE_TABLE))
        for name, (value_type, writable) in FIRMWARE_TABLE.items():
            setting = settings[name]
            self.assertIs(getattr(self.camera, name), setting)
            self.assertEqual(setting.path, name)
            self.assertEqual(setting.value_type, value_type, name)
            self.assertEqual(hasattr(setting, 'set'), writable, name)

    def test_repr(self):
        self.assertEqual(repr(self.camera.exposure), "CameraSetting('exposure', U32)")
        self.assertEqual(repr(self.camera.frame_rate), "ReadOnlyCameraSetting('frame_rate', U16)")


class GetSetTest(CameraTestBase):

    def test_get(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.U32, 10000)
        self.assertEqual(self.camera.exposure.get(timeout=2), 10000)
        self.binding.get_typed.assert_called_once_with('exposure', 2)

    def test_get_of_unexpected_type_raises(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.U16, 10000)
        with self.assertRaises(UnexpectedResponseError):
            self.camera.exposure.get()

    def test_set_sends_the_wire_type(self):
        self.camera.exposure.set(10000, timeout=2)
        self.binding.set.assert_called_once_with('exposure', 10000, ValueType.U32, 2)

    def test_set_bool(self):
        self.camera.color.set(False)
        self.binding.set.assert_called_once_with('color', False, ValueType.BOOL, None)

    def test_bool_for_an_int_setting_sends_nothing(self):
        with self.assertRaises(TypeError):
            self.camera.exposure.set(True)
        self.binding.set.assert_not_called()

    def test_read_only_has_no_set(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.U16, 30)
        self.assertEqual(self.camera.frame_rate.get(), 30)
        self.assertFalse(hasattr(self.camera.frame_rate, 'set'))

    def test_missing_deck(self):
        self.remove_deck()
        with self.assertRaises(CameraNotFoundError):
            self.camera.color.get()
        with self.assertRaises(CameraNotFoundError):
            self.camera.color.set(True)

    def test_endpoint_errors_pass_through(self):
        self.binding.set.side_effect = EndpointError(ApiserviceErrorCode.COMMAND_REJECTED, 'auto exposure is on')
        with self.assertRaises(EndpointError):
            self.camera.exposure.set(10000)
        self.assertEqual(self.binding.set.call_count, 1)

    def test_set_through_a_real_codec_rejects_out_of_range(self):
        # The range check is the codec's: run the setting against it
        from cflib.crazyflie.apiservice_codec import build_set
        self.binding.set.side_effect = lambda path, value, value_type, timeout: build_set(0, path, value, value_type)
        self.camera.white_balance_red_gain.set(1023)
        with self.assertRaises(ValueError):
            self.camera.white_balance_red_gain.set(70000)
        with self.assertRaises(TypeError):
            self.camera.white_balance_red_gain.set(1.5)


class FakeClock:
    """time.monotonic() and time.sleep() of camera.py, without waiting"""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class BusyRetryTest(CameraTestBase):

    def setUp(self):
        super().setUp()
        self.cf.apiservice.default_timeout = 3.0
        self.clock = FakeClock()
        patcher = patch('cflib.crazyflie.camera.time', self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def busy(self):
        return EndpointError(ApiserviceErrorCode.BUSY, 'video restarting')

    def test_busy_is_sent_again_until_taken(self):
        self.binding.set.side_effect = [self.busy(), self.busy(), None]
        self.camera.color.set(False)
        self.assertEqual(self.binding.set.call_count, 3)
        self.binding.set.assert_called_with('color', False, ValueType.BOOL, None)

    def test_busy_at_the_default_timeout_raises(self):
        self.binding.set.side_effect = self.busy()
        with self.assertRaises(EndpointError) as cm:
            self.camera.color.set(False)
        self.assertEqual(cm.exception.code, ApiserviceErrorCode.BUSY)
        self.assertLessEqual(self.clock.now, 3.0)
        self.assertGreater(self.clock.now, 2.9)

    def test_busy_at_the_given_timeout_raises(self):
        self.binding.set.side_effect = self.busy()
        with self.assertRaises(EndpointError):
            self.camera.color.set(False, timeout=0.5)
        self.assertLessEqual(self.clock.now, 0.5)
        self.binding.set.assert_called_with('color', False, ValueType.BOOL, 0.5)


class FramingTest(CameraTestBase):

    def test_get_decodes(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, FRAMING_BYTES)
        framing = self.camera.framing.get()
        self.assertEqual(framing, FRAMING)
        self.assertEqual(framing.crop.width, 640)

    def test_set_encodes(self):
        self.camera.framing.set(FRAMING)
        self.binding.set.assert_called_once_with('framing', FRAMING_BYTES, ValueType.BYTES, None)

    def test_defaults_are_one(self):
        self.assertEqual(CameraFraming(Rect(0, 0, 1280, 720)),
                         CameraFraming(Rect(0, 0, 1280, 720), Factor(1, 1), Factor(1, 1), Factor(1, 1)))

    def test_replace(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, FRAMING_BYTES)
        self.camera.framing.set(self.camera.framing.get()._replace(scale=Factor(1, 1)))
        sent = self.binding.set.call_args[0][1]
        self.assertEqual(sent[12:], bytes((1, 1)))

    def test_wrong_length_is_malformed(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, FRAMING_BYTES[:-1])
        with self.assertRaises(MalformedValueError):
            self.camera.framing.get()

    def test_invalid_framing_sends_nothing(self):
        for bad in (None, 'abc', CameraFraming(Rect(0, 0, 70000, 720)),
                    CameraFraming(Rect(0, 0, 1280, 720), scale=Factor(256, 1)), (Rect(0, 0, 1, 1),)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.camera.framing.set(bad)
        self.binding.set.assert_not_called()


class ZoneWeightsTest(CameraTestBase):

    def test_get_gives_four_rows_from_the_top(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, ZONE_BYTES)
        self.assertEqual(self.camera.auto_exposure_zone_weights.get(), ZONES)

    def test_set_sends_sixteen_bytes_row_by_row(self):
        self.camera.auto_exposure_zone_weights.set(ZONES)
        self.binding.set.assert_called_once_with(
            'auto_exposure_zone_weights', ZONE_BYTES, ValueType.BYTES, None)

    def test_lists_work_too(self):
        self.camera.auto_exposure_zone_weights.set([list(row) for row in ZONES])
        self.assertEqual(self.binding.set.call_args[0][1], ZONE_BYTES)

    def test_wrong_length_is_malformed(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, ZONE_BYTES[:-1])
        with self.assertRaises(MalformedValueError):
            self.camera.auto_exposure_zone_weights.get()

    def test_invalid_grid_sends_nothing(self):
        for bad in (None, 3, ZONES[:3], ZONES + ((1, 1, 1, 1),), ((1, 1, 1),) * 4,
                    ((1, 1, 1, 1),) * 3 + ((1, 1, 1, 256),), ((1, 1, 1, 1),) * 3 + ((1, 1, 1, 'x'),)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.camera.auto_exposure_zone_weights.set(bad)
        self.binding.set.assert_not_called()


class SceneColorTest(CameraTestBase):

    def test_get_decodes(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, bytes((10, 20, 30)))
        color = self.camera.auto_white_balance_scene_color.get()
        self.assertEqual(color, Rgb(10, 20, 30))
        self.assertEqual(color.blue, 30)

    def test_wrong_length_is_malformed(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, bytes((10, 20)))
        with self.assertRaises(MalformedValueError):
            self.camera.auto_white_balance_scene_color.get()


class ColorMatrixTest(CameraTestBase):

    def test_get_decodes_signed_rows(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, MATRIX_BYTES)
        self.assertEqual(self.camera.color_matrix.get(), MATRIX)

    def test_set_encodes(self):
        self.camera.color_matrix.set([list(row) for row in MATRIX])
        self.binding.set.assert_called_once_with('color_matrix', MATRIX_BYTES, ValueType.BYTES, None)

    def test_wrong_length_is_malformed(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, MATRIX_BYTES[:-2])
        with self.assertRaises(MalformedValueError):
            self.camera.color_matrix.get()

    def test_invalid_matrix_sends_nothing(self):
        for bad in (None, MATRIX[:2], ((1, 2),) * 3, ((1, 2, 40000),) * 3, ((1, 2, 1.5),) * 3,
                    ((1, 2, True),) * 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.camera.color_matrix.set(bad)
        self.binding.set.assert_not_called()


class GammaTest(CameraTestBase):

    def test_one_output_per_input(self):
        self.assertEqual(len(GAMMA_INPUTS), len(GAMMA))

    def test_get_decodes(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, bytes(GAMMA))
        self.assertEqual(self.camera.gamma.get(), GAMMA)

    def test_set_encodes(self):
        self.camera.gamma.set(list(GAMMA))
        self.binding.set.assert_called_once_with('gamma', bytes(GAMMA), ValueType.BYTES, None)

    def test_wrong_length_is_malformed(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, bytes(GAMMA[:-1]))
        with self.assertRaises(MalformedValueError):
            self.camera.gamma.get()

    def test_invalid_curve_sends_nothing(self):
        for bad in (None, GAMMA[:-1], GAMMA + (255,), GAMMA[:-1] + (256,), GAMMA[:-1] + ('x',)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.camera.gamma.set(bad)
        self.binding.set.assert_not_called()


class LensShadingGainsTest(CameraTestBase):

    def test_get_decodes_per_color(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, LENS_BYTES)
        gains = self.camera.lens_shading_gains.get()
        self.assertEqual(gains, LENS)
        self.assertEqual(gains.green_blue, (8, 9, 10, 11))

    def test_set_encodes(self):
        self.camera.lens_shading_gains.set(LENS)
        self.binding.set.assert_called_once_with('lens_shading_gains', LENS_BYTES, ValueType.BYTES, None)

    def test_replace(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, LENS_BYTES)
        self.camera.lens_shading_gains.set(self.camera.lens_shading_gains.get()._replace(blue=(0, 0, 0, 0)))
        self.assertEqual(self.binding.set.call_args[0][1], LENS_BYTES[:12] + bytes(4))

    def test_wrong_length_is_malformed(self):
        self.binding.get_typed.return_value = TypedValue(ValueType.BYTES, LENS_BYTES[:-1])
        with self.assertRaises(MalformedValueError):
            self.camera.lens_shading_gains.get()

    def test_invalid_gains_sends_nothing(self):
        for bad in (None, LENS[:3], ((1, 1, 1),) * 4, ((1, 1, 1, 1),) * 3 + ((1, 1, 1, 256),)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.camera.lens_shading_gains.set(bad)
        self.binding.set.assert_not_called()


class ReadAllTest(CameraTestBase):

    def test_read_all(self):
        bytes_values = {'framing': FRAMING_BYTES, 'auto_exposure_zone_weights': ZONE_BYTES,
                        'auto_white_balance_scene_color': bytes((1, 2, 3)),
                        'color_matrix': MATRIX_BYTES, 'gamma': bytes(GAMMA),
                        'lens_shading_gains': LENS_BYTES}

        def get_typed(path, timeout):
            value_type = FIRMWARE_TABLE[path][0]
            if value_type == ValueType.BYTES:
                return TypedValue(value_type, bytes_values[path])
            return TypedValue(value_type, True if value_type == ValueType.BOOL else 7)
        self.binding.get_typed.side_effect = get_typed

        values = self.camera.read_all(timeout=1)

        self.assertEqual(set(values), set(FIRMWARE_TABLE))
        self.assertEqual(values['framing'], FRAMING)
        self.assertEqual(values['auto_exposure_zone_weights'], ZONES)
        self.assertEqual(values['auto_white_balance_scene_color'], Rgb(1, 2, 3))
        self.assertEqual(values['color_matrix'], MATRIX)
        self.assertEqual(values['gamma'], GAMMA)
        self.assertEqual(values['lens_shading_gains'], LENS)
        self.assertEqual(values['frame_rate'], 7)
        self.assertIs(values['color'], True)


class CrazyflieAttributeTest(unittest.TestCase):

    def test_crazyflie_has_camera(self):
        from cflib.crazyflie import Crazyflie
        cf = Crazyflie()
        self.assertIsInstance(cf.camera, Camera)


def full_values(camera, **changes):
    """A valid value for every writable setting, by name"""
    values = {}
    for name, setting in camera.writable_settings().items():
        if setting.value_type == ValueType.BOOL:
            values[name] = False
        elif setting.value_type != ValueType.BYTES:
            values[name] = 1
    values.update(framing=FRAMING, auto_exposure_zone_weights=ZONES, color_matrix=MATRIX, gamma=GAMMA,
                  lens_shading_gains=LENS)
    values.update(changes)
    return values


def settings_file(settings, contract=CAMERA_CONTRACT, file_type='camera_settings'):
    """A settings file as text, settings as YAML holds them"""
    return io.StringIO(yaml.safe_dump({'type': file_type, 'contract': contract,
                                       'settings': settings}))


class SettingsFileTest(CameraTestBase):

    def write(self, values):
        file = io.StringIO()
        self.camera.write_settings_file(file, values)
        file.seek(0)
        return file

    def test_round_trip(self):
        values = full_values(self.camera)
        self.assertEqual(values, self.camera.read_settings_file(self.write(values)))

    def test_file_names_its_type_and_versions(self):
        data = yaml.safe_load(self.write({'color': True}))
        self.assertEqual({'type': 'camera_settings', 'contract': 'bcCam.camera@1.0',
                          'settings': {'color': True}}, data)

    def test_compound_values_are_plain_yaml(self):
        data = yaml.safe_load(self.write({'framing': FRAMING, 'lens_shading_gains': LENS, 'gamma': GAMMA}))
        self.assertEqual({'x': 16, 'y': 8, 'width': 640, 'height': 480}, data['settings']['framing']['crop'])
        self.assertEqual([0, 1, 2, 3], data['settings']['lens_shading_gains']['red'])
        self.assertEqual(list(GAMMA), data['settings']['gamma'])

    def test_some_settings_are_enough(self):
        self.assertEqual({'color': True}, self.camera.read_settings_file(settings_file({'color': True})))

    def test_values_come_in_the_order_to_set_them(self):
        values = self.camera.read_settings_file(settings_file({'exposure': 5, 'auto_exposure': False}))
        self.assertEqual(['auto_exposure', 'exposure'], list(values))

    def test_bad_files_are_refused(self):
        cases = {
            'not yaml': io.StringIO('a: [b'),
            'not a dict': io.StringIO('- 1'),
            'other type': settings_file({}, file_type='persistent_param_state'),
            'bad contract': settings_file({}, contract='bcCam.camera'),
            'other contract': settings_file({}, contract='wifi@0.1'),
            'newer minor': settings_file({}, contract='bcCam.camera@1.1'),
            'other major': settings_file({}, contract='bcCam.camera@2.0'),
            'no settings': settings_file(None),
            'unknown name': settings_file({'color': True, 'colour': True}),
            'read-only setting': settings_file({'frame_rate': 30}),
            'out of range': settings_file({'saturation': 300}),
            'int for a bool': settings_file({'color': 1}),
            'bool for an int': settings_file({'saturation': True}),
            'framing without scale': settings_file({'framing': {'crop': {'x': 0, 'y': 0, 'width': 1, 'height': 1},
                                                                'skip': {'x': 1, 'y': 1},
                                                                'binning': {'x': 1, 'y': 1}}}),
            'framing as a list': settings_file({'framing': [1, 2]}),
            'short gamma': settings_file({'gamma': [1, 2, 3]}),
        }
        for case, file in cases.items():
            with self.subTest(case=case):
                with self.assertRaises(CameraSettingsFileError):
                    self.camera.read_settings_file(file)

    def test_unknown_names_are_listed(self):
        with self.assertRaisesRegex(CameraSettingsFileError, 'colour, frame_rate'):
            self.camera.read_settings_file(settings_file({'colour': True, 'frame_rate': 30}))


class ImportSettingsTest(CameraTestBase):

    def setUp(self):
        super().setUp()
        self.binding.contract = Contract('camera', 'bcCam.camera', 1, 2)

    def import_values(self, values):
        file = io.StringIO()
        self.camera.write_settings_file(file, values)
        file.seek(0)
        return self.camera.import_settings(file, timeout=2)

    def test_sets_every_value_live_and_stores_nothing(self):
        values = full_values(self.camera)
        self.assertEqual({}, self.import_values(values))
        self.assertEqual(len(values), self.binding.set.call_count)
        for call in self.binding.set.call_args_list:
            self.assertEqual({}, call.kwargs)
        self.cf.apiservice.storage.stored.assert_not_called()

    def test_manual_values_of_an_auto_mode_that_is_on_are_left_out(self):
        self.import_values(full_values(self.camera, auto_exposure=True, auto_white_balance=True))
        sent = [call.args[0] for call in self.binding.set.call_args_list]
        for name in ('exposure', 'gain_analog', 'gain_digital', 'white_balance_red_gain', 'white_balance_blue_gain'):
            self.assertNotIn(name, sent)
        self.assertIn('auto_exposure', sent)

    def test_a_rejected_value_does_not_stop_the_others(self):
        def reject_saturation(path, *args, **kwargs):
            if path == 'saturation':
                raise EndpointError(ApiserviceErrorCode.INVALID_VALUE, 'no')
        self.binding.set.side_effect = reject_saturation

        errors = self.import_values(full_values(self.camera))

        self.assertEqual(['saturation'], list(errors))
        self.assertIn('sharpness', [call.args[0] for call in self.binding.set.call_args_list])

    def test_a_bad_file_sends_nothing(self):
        with self.assertRaises(CameraSettingsFileError):
            self.camera.import_settings(settings_file({'color': True, 'saturation': 300}))
        self.binding.set.assert_not_called()

    def test_a_deck_with_an_older_minor_is_refused(self):
        self.binding.contract = Contract('camera', 'bcCam.camera', 1, 0)
        with patch('cflib.crazyflie.camera.CAMERA_CONTRACT', 'bcCam.camera@1.1'):
            with self.assertRaisesRegex(CameraSettingsFileError, 'serves 1.0'):
                self.camera.import_settings(settings_file({'color': True}, contract='bcCam.camera@1.1'))
        self.binding.set.assert_not_called()

    def test_without_the_deck(self):
        self.remove_deck()
        with self.assertRaises(CameraNotFoundError):
            self.camera.import_settings(settings_file({'color': True}))


class StorageTestBase(CameraTestBase):
    """A WiFi Camera Deck serving bcCam.camera 1.2 at camera, found as 1.0, and a store with scripts"""

    OURS = ContractTarget('bcCam.camera', 1, 0)

    def setUp(self):
        super().setUp()
        self.binding.spec = ContractSpec('bcCam.camera', 1, 0)
        self.binding.contract = Contract('camera', 'bcCam.camera', 1, 2, 0)
        self.binding.namespace = 'camera'
        self.endpoint.path = 'deck:bcCam'
        self.storage = self.cf.apiservice.storage
        self.script = self.storage.stored.return_value
        self.storage.scripts.return_value = []
        self.steps = {}
        self.storage.read.side_effect = lambda target, name, timeout: [
            Mock(path=path) for path in self.steps[(target, name)]]
        self.deck_values = full_values(self.camera)
        self.camera._read_writable = Mock(side_effect=lambda timeout: dict(self.deck_values))

    def stored_script(self, target, name, paths):
        self.steps[(target, name)] = paths
        return ScriptInfo(target, name, 0, 10)


class StoreSettingsTest(StorageTestBase):

    def test_stores_every_value_the_deck_has_in_the_contract_script(self):
        result = self.camera.store_settings(timeout=2)

        self.storage.stored.assert_called_once_with(self.binding)
        sent = [call.args[0] for call in self.script.set.call_args_list]
        self.assertEqual(list(self.deck_values), sent)
        self.assertIn(unittest.mock.call('framing', FRAMING_BYTES, ValueType.BYTES), self.script.set.call_args_list)
        self.script.commit.assert_called_once_with(2)
        self.assertEqual(self.deck_values, result.values)
        self.assertEqual({}, result.overridden)

    def test_manual_values_of_an_auto_mode_that_is_on_are_left_out(self):
        self.deck_values = full_values(self.camera, auto_exposure=True)
        result = self.camera.store_settings()
        sent = [call.args[0] for call in self.script.set.call_args_list]
        self.assertNotIn('exposure', sent)
        self.assertNotIn('exposure', result.values)
        self.assertIn('white_balance_red_gain', sent)

    def test_deletes_nothing_and_reports_what_overrides_the_stored_settings(self):
        single_setting = self.stored_script('deck:bcCam', 'camera.exposure', ['camera.exposure'])
        mixed = self.stored_script('deck:bcCam', 'mixed', ['camera.color', 'wifi.ssid'])
        wifi = self.stored_script('deck:bcCam', 'wifi', ['wifi.ssid'])
        other_deck = self.stored_script('deck:other', '', ['camera.color'])
        every = self.stored_script(self.OURS._replace(every=True), '', ['exposure'])
        named = self.stored_script(self.OURS, 'night', ['exposure', 'restart'])
        newer = self.stored_script(ContractTarget('bcCam.camera', 1, 1), '', ['color'])
        not_served = self.stored_script(ContractTarget('bcCam.camera', 1, 3), '', ['color'])
        other_contract = self.stored_script(ContractTarget('wifi', 0, 1), '', ['ssid'])
        self.storage.scripts.return_value = [every, ScriptInfo(self.OURS, '', 0, 10), named, newer, not_served,
                                             other_contract, single_setting, mixed, wifi, other_deck]

        result = self.camera.store_settings()

        self.storage.delete.assert_not_called()
        self.assertEqual({'exposure': [named, single_setting], 'restart': [named], 'color': [newer, mixed]},
                         result.overridden)

    def test_overridden_settings_without_storing(self):
        single_setting = self.stored_script('deck:bcCam', 'camera.exposure', ['camera.exposure'])
        self.storage.scripts.return_value = [ScriptInfo(self.OURS, '', 0, 10), single_setting]

        self.assertEqual({'exposure': [single_setting]}, self.camera.overridden_settings())
        self.storage.stored.assert_not_called()

    def test_an_error_after_storing_does_not_raise(self):
        self.storage.scripts.side_effect = ApiserviceTimeoutError('no answer')

        result = self.camera.store_settings()

        self.script.commit.assert_called_once()
        self.assertEqual(self.deck_values, result.values)
        self.assertIsNone(result.overridden)

    def test_a_failed_commit_raises(self):
        self.script.commit.side_effect = EndpointError(ApiserviceErrorCode.COMMAND_REJECTED, 'storage full')
        with self.assertRaises(EndpointError):
            self.camera.store_settings()
        self.storage.scripts.assert_not_called()

    def test_without_the_deck(self):
        self.remove_deck()
        with self.assertRaises(CameraNotFoundError):
            self.camera.store_settings()
        self.storage.stored.assert_not_called()


class UnstoreSettingsTest(StorageTestBase):

    def scripts(self):
        return {
            'ours': self.stored_script(self.OURS, '', ['color']),
            'ours_older_cflib': self.stored_script(ContractTarget('bcCam.camera', 0, 9), '', ['color']),
            'named': self.stored_script(self.OURS, 'night', ['exposure']),
            'every': self.stored_script(self.OURS._replace(every=True), '', ['exposure']),
            'single_setting': self.stored_script('deck:bcCam', 'camera.exposure', ['camera.exposure']),
            'mixed': self.stored_script('deck:bcCam', 'mixed', ['camera.color', 'wifi.ssid']),
            'wifi': self.stored_script('deck:bcCam', 'wifi', ['wifi.ssid']),
            'other_deck': self.stored_script('deck:other', '', ['camera.color']),
            'wifi_contract': self.stored_script(ContractTarget('wifi', 0, 1), '', ['ssid']),
        }

    def deleted(self):
        return [ScriptInfo(call.args[0], call.args[1], 0, 10) for call in self.storage.delete.call_args_list]

    def test_unstore_deletes_only_the_stored_settings(self):
        scripts = self.scripts()
        self.storage.scripts.return_value = list(scripts.values())
        self.remove_deck()

        removed = self.camera.unstore_settings()

        self.assertEqual([scripts['ours'], scripts['ours_older_cflib']], removed)
        self.assertEqual(removed, self.deleted())

    def test_unstore_all_deletes_every_camera_only_script(self):
        scripts = self.scripts()
        self.storage.scripts.return_value = list(scripts.values())

        result = self.camera.unstore_all_settings()

        self.assertEqual([scripts[name] for name in ('ours', 'ours_older_cflib', 'named', 'every',
                                                     'single_setting')], result.removed)
        self.assertEqual(result.removed, self.deleted())
        self.assertEqual([scripts['mixed']], result.kept)

    def test_unstore_all_needs_the_deck(self):
        self.storage.scripts.return_value = list(self.scripts().values())
        self.remove_deck()
        with self.assertRaises(CameraNotFoundError):
            self.camera.unstore_all_settings()
        self.storage.delete.assert_not_called()


if __name__ == '__main__':
    unittest.main()

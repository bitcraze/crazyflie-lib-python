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
Settings of the WiFi Camera Deck (cf.camera).

The WiFi Camera Deck is the API Service endpoint that serves the
CAMERA_CONTRACT contract, whatever the namespace it mounts it at. cf.camera
finds it on the current connection and talks to it through cf.apiservice, so
the same blocking rules, timeouts and errors apply.

    with SyncCrazyflie(uri, cf=Crazyflie(rw_cache='./cache')) as scf:
        cam = scf.cf.camera
        cam.color.set(True)
        cam.auto_exposure.set(False)
        cam.exposure.set(10000)
        print(cam.frame_rate.get())     # read-only

Each setting has get() and set(value), or only get() when it is read-only.
The wire type comes from the setting, so plain Python values are enough.
Values are in the units of the WiFi Camera Deck: see the docstring of each
setting. The WiFi Camera Deck checks the meaning of a value, and rejects a
bad one with EndpointError (INVALID_VALUE and a detail text). A manual
setting that an auto mode controls, such as exposure while auto_exposure is
on, is rejected with EndpointError (COMMAND_REJECTED). While the WiFi Camera
Deck restarts the video, it answers some settings with BUSY: set() sends the
value again until the deck takes it, so it can block for longer then.

Settings can be stored in the Crazyflie, which sets them again each time the
WiFi Camera Deck comes up:

    cam.exposure.set(10000)
    cam.store_settings()        # store the value of every setting the deck has now
    cam.unstore_settings()      # delete them again

store_settings() stores them for CAMERA_CONTRACT, so they apply to whichever
WiFi Camera Deck is attached. Values stored for the deck's endpoint, with
ApiserviceEndpoint.set(..., stored=True) or cflib.crazyflie.apiservice_storage,
run after them and win: store_settings() reports them, and
unstore_all_settings() deletes every stored camera setting, theirs included.

export_settings() and import_settings() write and read the settings as a YAML
file. A file holds the version of CAMERA_CONTRACT it was written for, and is
only imported to a WiFi Camera Deck that serves a matching version:

    type: camera_settings
    contract: bcCam.camera@1.0
    settings:
      auto_exposure: false
      exposure: 10000
"""
from __future__ import annotations

import struct
import time
from typing import Any
from typing import Callable
from typing import Generic
from typing import IO
from typing import NamedTuple
from typing import TYPE_CHECKING
from typing import TypeVar

import yaml

from .apiservice import AmbiguousContractError
from .apiservice import ApiserviceError
from .apiservice import ApiserviceErrorCode
from .apiservice import ContractNotFoundError
from .apiservice import EndpointError
from .apiservice import UnexpectedResponseError
from .apiservice import ValueType
from .apiservice_codec import build_set
from .apiservice_codec import ContractSpec
from .apiservice_codec import ContractTarget
from .apiservice_codec import MalformedValueError
from .apiservice_codec import parse_contract_spec
from .apiservice_storage import ScriptInfo

if TYPE_CHECKING:
    from . import Crazyflie
    from .apiservice import ApiserviceEndpoint
    from .apiservice import ContractBinding
    from .apiservice_storage import Storage

__author__ = 'Bitcraze AB'
__all__ = ['Camera', 'CameraNotFoundError', 'CameraAmbiguousError', 'CameraSetting', 'ReadOnlyCameraSetting',
           'CameraFraming', 'Rect', 'Factor', 'ZoneWeights', 'Rgb', 'ColorMatrix', 'Gamma', 'GAMMA_INPUTS', 'LensShadingGains',
           'CAMERA_CONTRACT', 'AUTO_CONTROLLED', 'CameraSettingsFileError', 'StoredSettings',
           'UnstoredSettings', 'SETTINGS_FILE_TYPE']

# The contract this module speaks
CAMERA_CONTRACT = 'bcCam.camera@1.0'

_INT_TYPES = frozenset((ValueType.U8, ValueType.I8, ValueType.U16, ValueType.I16, ValueType.U32,
                        ValueType.I32, ValueType.U64, ValueType.I64))

# Wait between two SETs of a value that the WiFi Camera Deck answered BUSY
_BUSY_RETRY_INTERVAL = 0.1

# The manual settings that an auto mode sets while it is on, by the name of
# the auto mode setting. The WiFi Camera Deck rejects them while it is on, so
# stored and imported settings leave them out then.
AUTO_CONTROLLED = {
    'exposure': 'auto_exposure',
    'gain_analog': 'auto_exposure',
    'gain_digital': 'auto_exposure',
    'white_balance_red_gain': 'auto_white_balance',
    'white_balance_blue_gain': 'auto_white_balance',
}

# The type at the top of a settings file
SETTINGS_FILE_TYPE = 'camera_settings'

T = TypeVar('T')


class CameraNotFoundError(ApiserviceError):
    """No WiFi Camera Deck on this connection, or more than one (CameraAmbiguousError).

    No endpoint serves CAMERA_CONTRACT: no WiFi Camera Deck is mounted, its
    firmware is older than the contract, it did not answer, or the Crazyflie
    firmware has no API Service bridge or no WiFi Camera Deck driver.
    """


class CameraAmbiguousError(CameraNotFoundError):
    """More than one WiFi Camera Deck serves CAMERA_CONTRACT on this connection.

    cf.camera talks to one deck, so it does not pick one: use
    cf.apiservice.find_contracts(CAMERA_CONTRACT) to reach each. The stored
    camera settings are for one deck too, and the Crazyflie does not apply
    them while several are attached. matches lists the ContractBindings
    found.
    """

    def __init__(self, message: str, matches: list[ContractBinding] | None = None) -> None:
        super().__init__(message)
        self.matches = list(matches or [])


class CameraSettingsFileError(ValueError):
    """A settings file that cannot be read or imported.

    The file is not a camera settings file, has a format or a contract version
    this library or the connected WiFi Camera Deck does not take, names a
    setting that is not writable, or holds a value that does not fit its
    setting. Nothing is sent to the WiFi Camera Deck then.
    """


class StoredSettings(NamedTuple):
    """What store_settings() stored, and what changes it when the WiFi Camera Deck comes up.

    values are the stored values, by setting name. overridden is what
    Camera.overridden_settings() gives right after storing, or None when it
    could not be read then (the settings are stored all the same): call
    overridden_settings() again.
    """
    values: dict[str, Any]
    overridden: dict[str, list[ScriptInfo]] | None


class UnstoredSettings(NamedTuple):
    """What unstore_all_settings() deleted, and what it kept.

    removed lists the deleted scripts. kept lists the scripts of the WiFi
    Camera Deck endpoint that set camera settings along with other values,
    such as WiFi settings: they are not changed, so they still set their
    camera settings when the deck comes up.
    """
    removed: list[ScriptInfo]
    kept: list[ScriptInfo]


class Rect(NamedTuple):
    """A rectangle in pixels. (0, 0) is the top-left corner."""
    x: int
    y: int
    width: int
    height: int


class Factor(NamedTuple):
    """A factor per axis"""
    x: int
    y: int


class CameraFraming(NamedTuple):
    """The part of the sensor that is read out, and how it is reduced.

    crop is the part of the 1280x720 view that is read out. skip reads every
    nth column (x) and row (y), 1 to 4. binning averages n columns or rows
    into one pixel. scale scales the picture down by a whole factor per
    axis, 1 to 4. The WiFi Camera Deck rejects combinations the sensor cannot do.
    """
    crop: Rect
    skip: Factor = Factor(1, 1)
    binning: Factor = Factor(1, 1)
    scale: Factor = Factor(1, 1)


# Wire layout of camera.framing: crop x, y, width, height as u16, then
# skip, binning and scale x and y as u8, little endian
_FRAMING_FORMAT = '<4H6B'
_FRAMING_LEN = struct.calcsize(_FRAMING_FORMAT)


def _encode_framing(framing: CameraFraming) -> bytes:
    try:
        crop, skip, binning, scale = framing
        return struct.pack(_FRAMING_FORMAT, *crop, *skip, *binning, *scale)
    except (TypeError, ValueError, struct.error) as e:
        raise ValueError('Not a valid CameraFraming: {!r} ({})'.format(framing, e)) from None


def _decode_framing(data: bytes) -> CameraFraming:
    if len(data) != _FRAMING_LEN:
        raise MalformedValueError('camera.framing is {} bytes, expected {}'.format(len(data), _FRAMING_LEN))
    v = struct.unpack(_FRAMING_FORMAT, data)
    return CameraFraming(Rect(*v[0:4]), Factor(*v[4:6]), Factor(*v[6:8]), Factor(*v[8:10]))


def _flatten(value: Any, rows: int, columns: int, what: str) -> list[int]:
    """The values of rows sequences of columns values each, row by row"""
    try:
        grid = [tuple(row) for row in value]
        if len(grid) != rows or any(len(row) != columns for row in grid):
            raise ValueError('expected {} rows of {}'.format(rows, columns))
        return [v for row in grid for v in row]
    except (TypeError, ValueError) as e:
        raise ValueError('Not valid {}: {!r} ({})'.format(what, value, e)) from None


def _check_length(data: bytes, length: int, path: str) -> None:
    if len(data) != length:
        raise MalformedValueError('{} is {} bytes, expected {}'.format(path, len(data), length))


def _encode_u8s(values: list[int], value: Any, what: str) -> bytes:
    try:
        return bytes(values)
    except (TypeError, ValueError) as e:
        raise ValueError('Not valid {}: {!r} ({})'.format(what, value, e)) from None


# The auto exposure zones: a 4 x 4 grid, as 4 rows of 4 weights, top row first
ZoneWeights = tuple[tuple[int, ...], ...]
_ZONE_GRID = 4


def _encode_zone_weights(weights: ZoneWeights) -> bytes:
    return _encode_u8s(_flatten(weights, _ZONE_GRID, _ZONE_GRID, 'zone weights'), weights, 'zone weights')


def _decode_zone_weights(data: bytes) -> ZoneWeights:
    _check_length(data, _ZONE_GRID * _ZONE_GRID, 'camera.auto_exposure_zone_weights')
    return tuple(tuple(data[row * _ZONE_GRID:(row + 1) * _ZONE_GRID]) for row in range(_ZONE_GRID))


class Rgb(NamedTuple):
    """A red, green and blue value"""
    red: int
    green: int
    blue: int


def _decode_scene_color(data: bytes) -> Rgb:
    _check_length(data, 3, 'camera.auto_white_balance_scene_color')
    return Rgb(*data)


# The color matrix: 3 rows (brightness Y, blue difference Cb, red difference Cr)
# of 3 factors (for red, green and blue), where 256 is 1. On the wire as 9 i16,
# row by row, little endian.
ColorMatrix = tuple[tuple[int, ...], ...]
_MATRIX_SIZE = 3
_MATRIX_FORMAT = '<9h'
_MATRIX_LEN = struct.calcsize(_MATRIX_FORMAT)


def _encode_color_matrix(matrix: ColorMatrix) -> bytes:
    values = _flatten(matrix, _MATRIX_SIZE, _MATRIX_SIZE, 'color matrix')
    try:
        if any(isinstance(v, bool) for v in values):
            raise TypeError('bool is not a factor')
        return struct.pack(_MATRIX_FORMAT, *values)
    except (TypeError, struct.error) as e:
        raise ValueError('Not a valid color matrix: {!r} ({})'.format(matrix, e)) from None


def _decode_color_matrix(data: bytes) -> ColorMatrix:
    _check_length(data, _MATRIX_LEN, 'camera.color_matrix')
    v = struct.unpack(_MATRIX_FORMAT, data)
    return tuple(tuple(v[row * _MATRIX_SIZE:(row + 1) * _MATRIX_SIZE]) for row in range(_MATRIX_SIZE))


# The sensor values (10 bit) that the points of the gamma curve are the outputs for
GAMMA_INPUTS = (0, 16, 32, 64, 96, 128, 192, 256, 320, 384, 512, 640, 768, 896, 1023)
Gamma = tuple[int, ...]


def _encode_gamma(curve: Gamma) -> bytes:
    values = _flatten((curve,), 1, len(GAMMA_INPUTS), 'gamma curve')
    return _encode_u8s(values, curve, 'gamma curve')


def _decode_gamma(data: bytes) -> Gamma:
    _check_length(data, len(GAMMA_INPUTS), 'camera.gamma')
    return tuple(data)


class LensShadingGains(NamedTuple):
    """The lens shading gains of each color of the sensor.

    Each is 4 gains, one per quadrant around the middle of the view: top left,
    top right, bottom right and bottom left, with mirror and flip off.
    """
    red: tuple[int, ...]
    green_red: tuple[int, ...]
    green_blue: tuple[int, ...]
    blue: tuple[int, ...]


_QUADRANTS = 4


def _encode_lens_shading_gains(gains: LensShadingGains) -> bytes:
    values = _flatten(gains, len(LensShadingGains._fields), _QUADRANTS, 'lens shading gains')
    return _encode_u8s(values, gains, 'lens shading gains')


def _decode_lens_shading_gains(data: bytes) -> LensShadingGains:
    _check_length(data, len(LensShadingGains._fields) * _QUADRANTS, 'camera.lens_shading_gains')
    return LensShadingGains(*(tuple(data[i:i + _QUADRANTS]) for i in range(0, len(data), _QUADRANTS)))


def _to_plain(value: Any) -> Any:
    """A setting value as YAML holds it: a NamedTuple as a dict, a tuple as a list"""
    if isinstance(value, tuple) and hasattr(value, '_asdict'):
        return {key: _to_plain(item) for key, item in value._asdict().items()}
    if isinstance(value, tuple):
        return [_to_plain(item) for item in value]
    return value


def _tuples(value: Any) -> Any:
    """A value from YAML with its lists as tuples, as get() gives them"""
    if isinstance(value, list):
        return tuple(_tuples(item) for item in value)
    return value


def _framing_from_plain(data: Any) -> CameraFraming:
    return CameraFraming(Rect(**data['crop']), Factor(**data['skip']), Factor(**data['binning']),
                         Factor(**data['scale']))


def _lens_shading_gains_from_plain(data: Any) -> LensShadingGains:
    return LensShadingGains(**{color: _tuples(gains) for color, gains in data.items()})


# The settings whose value is a dict in a settings file
_FROM_PLAIN = {
    'framing': _framing_from_plain,
    'lens_shading_gains': _lens_shading_gains_from_plain,
}


class ReadOnlyCameraSetting(Generic[T]):
    """One read-only value of the WiFi Camera Deck. get() returns a T.

    path is relative to the namespace of CAMERA_CONTRACT on the deck, for example 'exposure'.
    """

    def __init__(self, camera: Camera, path: str, value_type: ValueType,
                 decode: Callable[[Any], T] | None = None) -> None:
        self._camera = camera
        self.path = path
        self.value_type = value_type
        self._decode = decode

    def __repr__(self) -> str:
        return '{}({!r}, {})'.format(type(self).__name__, self.path, self.value_type.name)

    def get(self, timeout: float | None = None) -> T:
        """Read the value from the WiFi Camera Deck"""
        typed = self._camera.binding(timeout).get_typed(self.path, timeout)
        if typed.type != self.value_type:
            raise UnexpectedResponseError('{} is {}, expected {}: the WiFi Camera Deck firmware does not match '
                                          'this cflib'.format(self.path, getattr(typed.type, 'name', typed.type),
                                                              self.value_type.name))
        return self._decode(typed.value) if self._decode else typed.value


class CameraSetting(ReadOnlyCameraSetting[T]):
    """One value of the WiFi Camera Deck that can be read and written. get() returns and set() takes a T."""

    def __init__(self, camera: Camera, path: str, value_type: ValueType,
                 decode: Callable[[Any], T] | None = None, encode: Callable[[T], Any] | None = None) -> None:
        super().__init__(camera, path, value_type, decode)
        self._encode = encode

    def set(self, value: T, timeout: float | None = None) -> None:
        """Write the value to the WiFi Camera Deck.

        Raises TypeError or ValueError, with nothing sent, when the value
        does not fit the setting. When the WiFi Camera Deck answers BUSY, the
        value is sent again until the timeout has passed since the first
        try, and then EndpointError (BUSY) is raised. The value lasts until
        the deck restarts: Camera.store_settings() stores it.
        """
        wire_value = self._wire_value(value)
        binding = self._camera.binding(timeout)
        start = time.monotonic()
        while True:
            try:
                binding.set(self.path, wire_value, self.value_type, timeout)
                return
            except EndpointError as e:
                if e.code != ApiserviceErrorCode.BUSY:
                    raise
                limit = self._camera._cf.apiservice.default_timeout if timeout is None else timeout
                if time.monotonic() - start + _BUSY_RETRY_INTERVAL >= limit:
                    raise
            time.sleep(_BUSY_RETRY_INTERVAL)

    def _wire_value(self, value: T) -> Any:
        if self.value_type in _INT_TYPES and isinstance(value, bool):
            raise TypeError('{} takes an int, not a bool'.format(self.path))
        return self._encode(value) if self._encode else value


class Camera:
    """Access to the WiFi Camera Deck of a Crazyflie (cf.camera)"""

    def __init__(self, crazyflie: Crazyflie) -> None:
        self._cf = crazyflie

        self.color: CameraSetting[bool] = CameraSetting(self, 'color', ValueType.BOOL)
        """True for a color picture, False for grayscale."""

        self.framing: CameraSetting[CameraFraming] = CameraSetting(
            self, 'framing', ValueType.BYTES, decode=_decode_framing, encode=_encode_framing)
        """The readout of the sensor. All fields are set together, and setting it restarts the video."""

        self.mirror: CameraSetting[bool] = CameraSetting(self, 'mirror', ValueType.BOOL)
        """True to mirror the picture left-right. Setting it restarts the video.

        The crop of framing is in the mirrored picture, so it stays the same
        part of the picture, not of the scene.
        """

        self.flip: CameraSetting[bool] = CameraSetting(self, 'flip', ValueType.BOOL)
        """True to flip the picture top-bottom. Setting it restarts the video.

        The crop of framing is in the flipped picture, so it stays the same
        part of the picture, not of the scene.
        """

        self.jpeg_quality: CameraSetting[int] = CameraSetting(self, 'jpeg_quality', ValueType.U8)
        """JPEG quality of the stream, 1 to 100. Default 40.

        Higher gives a better picture and larger frames. Setting it restarts the JPEG encoder.
        """

        self.auto_exposure: CameraSetting[bool] = CameraSetting(self, 'auto_exposure', ValueType.BOOL)
        """Automatic exposure on or off. Auto exposure sets exposure, gain_analog and gain_digital."""

        self.auto_exposure_target: CameraSetting[int] = CameraSetting(
            self, 'auto_exposure_target', ValueType.U8)
        """The brightness that auto exposure steers to, 0 to 255, on the scale of auto_exposure_brightness."""

        self.auto_exposure_detect_range: CameraSetting[int] = CameraSetting(
            self, 'auto_exposure_detect_range', ValueType.U8)
        """Auto exposure starts adjusting when the brightness is further than this from the target, 0 to 127.

        The range follows the target when the target is set.
        """

        self.auto_exposure_converge_range: CameraSetting[int] = CameraSetting(
            self, 'auto_exposure_converge_range', ValueType.U8)
        """Auto exposure stops adjusting once the brightness is this close to the target, 0 to 127.

        The range follows the target when the target is set. A converge range
        wider than the detect range decides both.
        """

        self.auto_exposure_speed: CameraSetting[int] = CameraSetting(
            self, 'auto_exposure_speed', ValueType.U8)
        """How fast auto exposure adjusts, 0 to 15. A higher value adjusts faster."""

        self.auto_exposure_zone_weights: CameraSetting[ZoneWeights] = CameraSetting(
            self, 'auto_exposure_zone_weights', ValueType.BYTES,
            decode=_decode_zone_weights, encode=_encode_zone_weights)
        """How much each part of the picture counts for the brightness that auto exposure measures.

        A 4 x 4 grid, as 4 rows of 4 weights, top row first, for example
        ((1, 1, 1, 1), (1, 3, 3, 1), (1, 3, 3, 1), (1, 1, 1, 1)) to favour the
        middle. Each weight is 0 to 3, and at least one is above 0. Only the
        ratio between the weights counts. The grid lies over the lines the
        sensor sends, so it is wider than the picture for a narrow crop.
        """

        self.auto_exposure_max_periods: CameraSetting[int] = CameraSetting(
            self, 'auto_exposure_max_periods', ValueType.U8)
        """The longest exposure that auto exposure uses, in flicker periods, 1 to 32.

        A flicker period is 10 ms at 50 Hz mains and 8.3 ms at 60 Hz (see
        mains_frequency), also while anti_flicker is off.
        """

        self.auto_exposure_brightness: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'auto_exposure_brightness', ValueType.U8)
        """The brightness the sensor measures, on the scale of auto_exposure_target. Read-only.

        Weighted by auto_exposure_zone_weights. It is measured also while auto exposure is off.
        """

        self.exposure: CameraSetting[int] = CameraSetting(self, 'exposure', ValueType.U32)
        """Exposure time in microseconds, at most 800000.

        The sensor rounds it to whole rows, so get() returns the time in use.
        Setting it fails with COMMAND_REJECTED while auto_exposure is on.
        """

        self.gain_analog: CameraSetting[int] = CameraSetting(self, 'gain_analog', ValueType.U16)
        """The analogue gain in sixteenths, 17 to 256, where 16 is 1x (so about 1.06x to 16x).

        A set is rounded to the nearest gain the sensor has, and get() returns
        the gain in use. Setting it fails with COMMAND_REJECTED while auto_exposure is on.
        """

        self.gain_digital: CameraSetting[int] = CameraSetting(self, 'gain_digital', ValueType.U8)
        """The digital gain: 1, 2 or 4. Setting it fails with COMMAND_REJECTED while auto_exposure is on."""

        self.anti_flicker: CameraSetting[bool] = CameraSetting(self, 'anti_flicker', ValueType.BOOL)
        """Anti-flicker for lights on mains power, on or off."""

        self.mains_frequency: CameraSetting[int] = CameraSetting(self, 'mains_frequency', ValueType.U8)
        """Frequency of the mains power for anti-flicker, 50 or 60 (Hz)."""

        self.anti_flicker_force_min: CameraSetting[bool] = CameraSetting(
            self, 'anti_flicker_force_min', ValueType.BOOL)
        """When on, auto exposure picks at least one flicker period as exposure time."""

        self.max_frame_rate: CameraSetting[int] = CameraSetting(self, 'max_frame_rate', ValueType.U16)
        """Ceiling on the frame rate, in frames per second.

        The sensor runs slower when the framing or the exposure does not allow it.
        """

        self.frame_rate: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'frame_rate', ValueType.U16)
        """The frame rate the sensor runs at, in frames per second. Read-only."""

        self.auto_white_balance: CameraSetting[bool] = CameraSetting(
            self, 'auto_white_balance', ValueType.BOOL)
        """Automatic white balance on or off."""

        self.white_balance_red_gain: CameraSetting[int] = CameraSetting(
            self, 'white_balance_red_gain', ValueType.U16)
        """Raw 10-bit red gain relative to green, 0 to 1023, where 256 is 1.0.

        Setting it fails with COMMAND_REJECTED while auto_white_balance is on.
        """

        self.white_balance_blue_gain: CameraSetting[int] = CameraSetting(
            self, 'white_balance_blue_gain', ValueType.U16)
        """Raw 10-bit blue gain relative to green, 0 to 1023, where 256 is 1.0.

        Setting it fails with COMMAND_REJECTED while auto_white_balance is on.
        """

        self.auto_white_balance_speed: CameraSetting[int] = CameraSetting(
            self, 'auto_white_balance_speed', ValueType.U8)
        """The step of auto white balance while red or blue is far from green, 0 to 255. Higher is faster.

        Auto white balance moves the gains in these steps while red or blue is
        far from green, in fine steps (auto_white_balance_fine_speed) close to
        it, and not at all once both are within auto_white_balance_tolerance.
        """

        self.auto_white_balance_fine_speed: CameraSetting[int] = CameraSetting(
            self, 'auto_white_balance_fine_speed', ValueType.U8)
        """The step of auto white balance while red or blue is close to green, 0 to 7. Higher is faster."""

        self.auto_white_balance_tolerance: CameraSetting[int] = CameraSetting(
            self, 'auto_white_balance_tolerance', ValueType.U8)
        """Auto white balance stops once red and blue are this close to green, 0 to 15, on the sensor's scale."""

        self.auto_white_balance_min_brightness: CameraSetting[int] = CameraSetting(
            self, 'auto_white_balance_min_brightness', ValueType.U8)
        """Darker pixels do not count for auto white balance and auto_white_balance_scene_color, 0 to 31."""

        self.auto_white_balance_max_brightness: CameraSetting[int] = CameraSetting(
            self, 'auto_white_balance_max_brightness', ValueType.U8)
        """Brighter pixels do not count for auto white balance and auto_white_balance_scene_color, 0 to 255."""

        self.auto_white_balance_scene_color: ReadOnlyCameraSetting[Rgb] = ReadOnlyCameraSetting(
            self, 'auto_white_balance_scene_color', ValueType.BYTES, decode=_decode_scene_color)
        """The average red, green and blue that auto white balance steers by, before the white balance gains.

        Each is 0 to 255. Read-only. It is measured also while auto white balance is off.
        """

        self.color_matrix: CameraSetting[ColorMatrix] = CameraSetting(
            self, 'color_matrix', ValueType.BYTES, decode=_decode_color_matrix, encode=_encode_color_matrix)
        """Turns red, green and blue into brightness (Y), blue difference (Cb) and red difference (Cr).

        3 rows of 3 factors, in the order Y, Cb, Cr, each with the factors for
        red, green and blue. 256 is 1, and each factor is -1024 to 1023. A
        difference row (Cb or Cr) that does not add up to 0 tints gray.
        """

        self.saturation: CameraSetting[int] = CameraSetting(self, 'saturation', ValueType.U8)
        """Scales the color after color_matrix, 0 to 255: 128 leaves it as it is, 0 is gray."""

        self.sharpness: CameraSetting[int] = CameraSetting(self, 'sharpness', ValueType.U16)
        """Sharpening, 0 to 1023. 0 gives the same picture as no sharpening."""

        self.noise_reduction: CameraSetting[bool] = CameraSetting(self, 'noise_reduction', ValueType.BOOL)
        """Noise reduction on or off. Only off leaves the pixels unfiltered: strength 0 still smooths a little."""

        self.noise_reduction_strength: CameraSetting[int] = CameraSetting(
            self, 'noise_reduction_strength', ValueType.U8)
        """The strength of noise_reduction, 0 to 63."""

        self.gamma: CameraSetting[Gamma] = CameraSetting(
            self, 'gamma', ValueType.BYTES, decode=_decode_gamma, encode=_encode_gamma)
        """The gamma curve: 15 outputs, 0 to 255, for the sensor values in GAMMA_INPUTS.

        A straight line gives the same picture as no curve. Auto exposure
        measures the brightness before the curve, so a curve changes the
        brightness of the picture.
        """

        self.lens_shading: CameraSetting[bool] = CameraSetting(self, 'lens_shading', ValueType.BOOL)
        """Lens shading correction on or off. It uses lens_shading_gains."""

        self.lens_shading_gains: CameraSetting[LensShadingGains] = CameraSetting(
            self, 'lens_shading_gains', ValueType.BYTES,
            decode=_decode_lens_shading_gains, encode=_encode_lens_shading_gains)
        """Lens shading gains, 0 to 127, per color of the sensor and quadrant of the view: see LensShadingGains.

        A gain brightens its quadrant more the further from the middle.
        Mirror and flip do not change which part of the sensor a gain covers,
        so a calibration stays right for the lens.
        """

        # Stream counters: u32 counts since the WiFi Camera Deck booted. They are never reset and
        # wrap around, so compare two reads modulo 2**32. Frames the stream skips are not counted:
        # they are frames_encoded minus frames_sent minus the four frames_dropped_* counters.

        self.frames_encoded: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'frames_encoded', ValueType.U32)
        """Frames that the JPEG encoder finished, since boot. Read-only."""

        self.frames_sent: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'frames_sent', ValueType.U32)
        """Frames sent to the viewer, since boot. Read-only."""

        self.frames_dropped_link_stalled: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'frames_dropped_link_stalled', ValueType.U32)
        """Frames given up because the WiFi link took no packet for 1 s, since boot. Read-only."""

        self.frames_dropped_no_memory: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'frames_dropped_no_memory', ValueType.U32)
        """Frames given up for lack of memory for a packet, since boot. Read-only."""

        self.frames_dropped_send_error: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'frames_dropped_send_error', ValueType.U32)
        """Frames given up because the network refused a packet, since boot. Read-only."""

        self.frames_dropped_invalid: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'frames_dropped_invalid', ValueType.U32)
        """Frames that were empty or larger than 1 MB, since boot. Read-only."""

    def binding(self, timeout: float | None = None) -> ContractBinding:
        """The CAMERA_CONTRACT of the WiFi Camera Deck. Raises CameraNotFoundError.

        The binding is valid for the current connection only. cf.apiservice
        reads the contracts of each endpoint once per connection, so calling
        this again is cheap.
        """
        try:
            return self._cf.apiservice.contract(CAMERA_CONTRACT, timeout)
        except ContractNotFoundError as e:
            raise CameraNotFoundError(str(e)) from e
        except AmbiguousContractError as e:
            raise CameraAmbiguousError(str(e), e.matches) from e

    def endpoint(self, timeout: float | None = None) -> ApiserviceEndpoint:
        """The API Service endpoint of the WiFi Camera Deck. Raises CameraNotFoundError.

        For calls outside cf.camera, such as storing a value for this deck
        only with ApiserviceEndpoint.set(..., stored=True). Valid for the
        current connection only.
        """
        return self.binding(timeout).endpoint

    def _storage(self) -> Storage:
        return self._cf.apiservice.storage

    def is_present(self, timeout: float | None = None) -> bool:
        """True when a WiFi Camera Deck serves CAMERA_CONTRACT on this connection.

        Finding the contract needs an answer from the deck, so a deck that
        cannot take requests yet, for example while it starts up, is not
        found.
        """
        try:
            self.endpoint(timeout)
        except CameraNotFoundError:
            return False
        return True

    def is_ready(self, timeout: float | None = None) -> bool:
        """True when a WiFi Camera Deck is present and can take requests.

        False while the link between the Crazyflie and the WiFi Camera Deck is
        down, for example just after power-on, and when there is no WiFi Camera Deck.
        """
        try:
            return self.endpoint(timeout).is_ready(timeout)
        except CameraNotFoundError:
            return False

    def all_settings(self) -> dict[str, ReadOnlyCameraSetting[Any]]:
        """Every setting, by name, as a dict of CameraSetting and ReadOnlyCameraSetting"""
        return {name: value for name, value in vars(self).items() if isinstance(value, ReadOnlyCameraSetting)}

    def read_all(self, timeout: float | None = None) -> dict[str, Any]:
        """Read every setting. Returns a dict of values by name.

        Makes one request per setting, each with its own timeout.
        """
        return {name: setting.get(timeout) for name, setting in self.all_settings().items()}

    def writable_settings(self) -> dict[str, CameraSetting[Any]]:
        """Every setting that can be written, by name, in the order to set them.

        Each auto mode comes before the manual values it controls
        (AUTO_CONTROLLED).
        """
        return {name: setting for name, setting in self.all_settings().items() if isinstance(setting, CameraSetting)}

    # Settings files

    def write_settings_file(self, file: IO[str], values: dict[str, Any]) -> None:
        """Write values, a dict of setting values by name, to a text file as YAML. See the module docstring."""
        data = {
            'type': SETTINGS_FILE_TYPE,
            'contract': CAMERA_CONTRACT,
            'settings': {name: _to_plain(value) for name, value in values.items()},
        }
        yaml.safe_dump(data, file, sort_keys=False)

    def read_settings_file(self, file: IO[str]) -> dict[str, Any]:
        """Read a settings file from a text file. Returns the setting values by name, in the order to set them.

        Checks the file without the WiFi Camera Deck: its type and format
        version, that this library speaks its contract version, that every
        name is a writable setting, and that every value fits its setting.
        Raises CameraSettingsFileError otherwise. A file can hold only some of
        the settings.
        """
        return self._load_settings_file(file)[1]

    def _load_settings_file(self, file: IO[str]) -> tuple[ContractSpec, dict[str, Any]]:
        """The contract version and the values of a settings file, see read_settings_file()"""
        try:
            data = yaml.safe_load(file)
        except yaml.YAMLError as e:
            raise CameraSettingsFileError('Not a YAML file: {}'.format(e)) from None
        if not isinstance(data, dict) or data.get('type') != SETTINGS_FILE_TYPE:
            raise CameraSettingsFileError('Not a camera settings file (type is not {!r})'.format(SETTINGS_FILE_TYPE))

        try:
            contract = parse_contract_spec(data.get('contract'))
        except (TypeError, ValueError):
            raise CameraSettingsFileError('Bad contract in the settings file: {!r}'.format(
                data.get('contract'))) from None
        ours = parse_contract_spec(CAMERA_CONTRACT)
        if contract.contract_id != ours.contract_id:
            raise CameraSettingsFileError('The settings file is for {}, not {}'.format(contract, ours.contract_id))
        if contract.major != ours.major or contract.minor > ours.minor:
            raise CameraSettingsFileError('The settings file is for {}, this library speaks {}: update cflib'.format(
                contract, ours))

        settings = data.get('settings')
        if not isinstance(settings, dict):
            raise CameraSettingsFileError('The settings file has no settings')
        writable = self.writable_settings()
        unknown = [name for name in settings if name not in writable]
        if unknown:
            raise CameraSettingsFileError('Not writable camera settings in the file: {}'.format(', '.join(unknown)))

        values = {}
        for name, setting in writable.items():
            if name not in settings:
                continue
            value = settings[name]
            try:
                if name in _FROM_PLAIN:
                    value = _FROM_PLAIN[name](value)
                else:
                    value = _tuples(value)
                if setting.value_type == ValueType.BOOL and not isinstance(value, bool):
                    raise TypeError('takes true or false')
                # The same checks as set(), with nothing sent
                build_set(0, setting.path, setting._wire_value(value), setting.value_type)
            except (TypeError, ValueError, KeyError, AttributeError) as e:
                raise CameraSettingsFileError('Bad value for {} in the settings file: {!r} ({})'.format(
                    name, settings[name], e)) from None
            values[name] = value
        return contract, values

    def export_settings(self, file: IO[str], timeout: float | None = None) -> dict[str, Any]:
        """Read every writable setting from the WiFi Camera Deck and write them to a text file as YAML.

        Returns the values. A manual value that an auto mode controls is
        written too, as the deck has it now. Makes one request per setting,
        each with its own timeout.
        """
        values = self._read_writable(timeout)
        self.write_settings_file(file, values)
        return values

    def _read_writable(self, timeout: float | None) -> dict[str, Any]:
        """The value of every writable setting, read from the WiFi Camera Deck"""
        return {name: setting.get(timeout) for name, setting in self.writable_settings().items()}

    def import_settings(self, file: IO[str], timeout: float | None = None) -> dict[str, Exception]:
        """Read a settings file and set its values on the WiFi Camera Deck. Nothing is stored.

        The whole file is checked first (read_settings_file()), and the deck
        must serve a version of CAMERA_CONTRACT that matches the file's:
        otherwise CameraSettingsFileError is raised and nothing is sent. The
        values are then set in the order of writable_settings(), leaving out
        a manual value whose auto mode the file turns on (AUTO_CONTROLLED).

        A value the deck rejects does not stop the others. Returns the
        errors, by setting name: empty when every value was set.
        """
        file_contract, values = self._load_settings_file(file)
        served = self.binding(timeout).contract
        if not served.satisfies(file_contract):
            raise CameraSettingsFileError('The settings file is for {}, the WiFi Camera Deck serves {}.{}'.format(
                file_contract, served.major, served.minor))

        errors = {}
        writable = self.writable_settings()
        for name, value in self._values_to_set(values).items():
            try:
                writable[name].set(value, timeout)
            except ApiserviceError as e:
                errors[name] = e
        return errors

    @staticmethod
    def _values_to_set(values: dict[str, Any]) -> dict[str, Any]:
        """values without the manual values whose auto mode is on in values"""
        return {name: value for name, value in values.items()
                if not (name in AUTO_CONTROLLED and values.get(AUTO_CONTROLLED[name]) is True)}

    # Stored settings

    def store_settings(self, timeout: float | None = None) -> StoredSettings:
        """Store the settings the WiFi Camera Deck has now in the Crazyflie, which sets them each time it comes up.

        Reads every writable setting from the deck and stores them as the
        default script for CAMERA_CONTRACT, at the version the deck was found
        with, replacing the settings stored before. They are stored in the
        order of writable_settings(), without the manual values whose auto
        mode is on (AUTO_CONTROLLED), which the deck would reject. To store a
        settings file, import_settings() it first. The Crazyflie needs storage
        0.3 (StoreVersionError otherwise), and raises the errors of
        StoredScript.commit(), with nothing stored then.

        No other script is changed. Those that set camera settings after the
        stored settings, and so win, are listed in StoredSettings.overridden,
        see overridden_settings(): unstore_all_settings() deletes them. Once
        the settings are stored, an error while listing those does not
        raise: overridden is None then.
        """
        binding = self.binding(timeout)
        values = self._values_to_set(self._read_writable(timeout))
        writable = self.writable_settings()
        script = self._storage().stored(binding)
        for name, value in values.items():
            setting = writable[name]
            script.set(setting.path, setting._wire_value(value), setting.value_type)
        script.commit(timeout)
        try:
            overridden = self._overriding_scripts(binding, timeout)
        except ApiserviceError:
            overridden = None
        return StoredSettings(values, overridden)

    def overridden_settings(self, timeout: float | None = None) -> dict[str, list[ScriptInfo]]:
        """The stored scripts that set camera settings after the stored settings, by setting name.

        When this WiFi Camera Deck comes up, the Crazyflie runs them after the
        settings store_settings() stores, so their values win: values stored
        for the deck's endpoint (ApiserviceEndpoint.set(..., stored=True)),
        and named or newer scripts for CAMERA_CONTRACT. Empty when the stored
        settings are what the deck gets. A name that is not a setting is a
        path of the contract that such a script sets, such as a command.
        Reads each such script: one request per script, plus the list.
        """
        return self._overriding_scripts(self.binding(timeout), timeout)

    def unstore_settings(self, timeout: float | None = None) -> list[ScriptInfo]:
        """Delete the settings that store_settings() stored. Returns the deleted scripts.

        Deletes the default script for CAMERA_CONTRACT, at every version, as
        store_settings() of this or another cflib version wrote it. Other
        scripts that set camera settings are not touched, see
        unstore_all_settings(). Works also without a WiFi Camera Deck on the
        connection. The deck keeps its settings until it restarts.
        """
        contract_id = parse_contract_spec(CAMERA_CONTRACT).contract_id
        removed = []
        for info in self._storage().scripts(timeout):
            target = info.target
            if (isinstance(target, ContractTarget) and target.contract_id == contract_id and not target.every
                    and info.name == ''):
                self._storage().delete(target, info.name, timeout)
                removed.append(info)
        return removed

    def unstore_all_settings(self, timeout: float | None = None) -> UnstoredSettings:
        """Delete every stored script that sets only camera settings, store_settings() ones included.

        Deletes every script for CAMERA_CONTRACT, whatever its name, version or
        target, and the scripts of the WiFi Camera Deck endpoint that set only
        camera settings, such as values stored with
        ApiserviceEndpoint.set(..., stored=True). Scripts that mix camera
        settings with other values are kept, and listed in
        UnstoredSettings.kept. Needs the WiFi Camera Deck on the connection to
        recognise its scripts: CameraNotFoundError otherwise, with nothing
        deleted. An error stops it, and leaves deleted what was deleted until
        then. The deck keeps its settings until it restarts.
        """
        binding = self.binding(timeout)
        prefix = binding.namespace + '.'
        removed = []
        kept = []
        for info in self._storage().scripts(timeout):
            if isinstance(info.target, ContractTarget):
                if info.target.contract_id == binding.spec.contract_id:
                    self._storage().delete(info.target, info.name, timeout)
                    removed.append(info)
                continue
            if info.target != binding.endpoint.path:
                continue
            paths = [step.path for step in self._storage().read(info.target, info.name, timeout)]
            camera_paths = [path for path in paths if path.startswith(prefix)]
            if camera_paths and len(camera_paths) == len(paths):
                self._storage().delete(info.target, info.name, timeout)
                removed.append(info)
            elif camera_paths:
                kept.append(info)
        return UnstoredSettings(removed, kept)

    def _overriding_scripts(self, binding: ContractBinding, timeout: float | None) -> dict[str, list[ScriptInfo]]:
        """The scripts that set camera settings after the default script for binding.spec, by setting name.

        The Crazyflie runs the scripts for a contract before those of an
        endpoint path, and for one contract by version, then name, the
        default script first. So the endpoint's scripts all run after it, and
        of the scripts for the contract, those for one endpoint at a later
        version or with a name, when this deck serves their version.
        """
        ours = (binding.spec.major, binding.spec.minor, '')
        prefix = binding.namespace + '.'
        names = {setting.path: name for name, setting in self.all_settings().items()}
        overridden: dict[str, list[ScriptInfo]] = {}
        for info in self._storage().scripts(timeout):
            target = info.target
            if isinstance(target, ContractTarget):
                if (target.contract_id != binding.spec.contract_id or target.every
                        or not binding.contract.satisfies(target)
                        or (target.major, target.minor, info.name) <= ours):
                    continue
                paths = [step.path for step in self._storage().read(target, info.name, timeout)]
            elif target == binding.endpoint.path:
                paths = [step.path[len(prefix):] for step in self._storage().read(target, info.name, timeout)
                         if step.path.startswith(prefix)]
            else:
                continue
            for path in dict.fromkeys(paths):
                overridden.setdefault(names.get(path, path), []).append(info)
        return overridden

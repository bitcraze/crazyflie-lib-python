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
WiFi Camera Deck comes up: set(value, stored=True) for one setting, or
Camera.stored() and record() for several in a script.
"""
from __future__ import annotations

import struct
import time
from typing import Any
from typing import Callable
from typing import Generic
from typing import NamedTuple
from typing import TYPE_CHECKING
from typing import TypeVar

from .apiservice import AmbiguousContractError
from .apiservice import ApiserviceError
from .apiservice import ApiserviceErrorCode
from .apiservice import ContractNotFoundError
from .apiservice import EndpointError
from .apiservice import UnexpectedResponseError
from .apiservice import ValueType
from .apiservice_codec import MalformedValueError
from .apiservice_storage import path_script_name

if TYPE_CHECKING:
    from . import Crazyflie
    from .apiservice import ApiserviceEndpoint
    from .apiservice import ContractBinding
    from .apiservice_storage import Storage
    from .apiservice_storage import StoredScript

__author__ = 'Bitcraze AB'
__all__ = ['Camera', 'CameraNotFoundError', 'CameraSetting', 'ReadOnlyCameraSetting', 'CameraFraming',
           'Rect', 'Factor', 'ZoneWeights', 'Rgb', 'ColorMatrix', 'Gamma', 'GAMMA_INPUTS', 'LensShadingGains',
           'CAMERA_CONTRACT']

# The contract this module speaks
CAMERA_CONTRACT = 'bcCam.camera@1.0'

_INT_TYPES = frozenset((ValueType.U8, ValueType.I8, ValueType.U16, ValueType.I16, ValueType.U32,
                        ValueType.I32, ValueType.U64, ValueType.I64))

# Wait between two SETs of a value that the WiFi Camera Deck answered BUSY
_BUSY_RETRY_INTERVAL = 0.1

T = TypeVar('T')


class CameraNotFoundError(ApiserviceError):
    """No WiFi Camera Deck on this connection, or more than one.

    No endpoint serves CAMERA_CONTRACT: no WiFi Camera Deck is mounted, its
    firmware is older than the contract, it did not answer, or the Crazyflie
    firmware has no API Service bridge or no WiFi Camera Deck driver.
    """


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

    def set(self, value: T, timeout: float | None = None, *, stored: bool = False) -> None:
        """Write the value to the WiFi Camera Deck.

        Raises TypeError or ValueError, with nothing sent, when the value
        does not fit the setting. When the WiFi Camera Deck answers BUSY, the
        value is sent again until the timeout has passed since the first
        try, and then EndpointError (BUSY) is raised.

        With stored=True the value is also stored in the Crazyflie, which sets
        it again each time the WiFi Camera Deck comes up. It is stored as a
        one-step script named after the endpoint path, such as
        'camera.exposure', see ApiserviceEndpoint.set() for the details and
        errors. A path longer than a script name (40 characters) raises
        ValueError before anything is sent: record such a setting with
        record() in a script from Camera.stored() instead.
        """
        wire_value = self._wire_value(value)
        binding = self._camera.binding(timeout)
        start = time.monotonic()
        while True:
            try:
                binding.set(self.path, wire_value, self.value_type, timeout, stored=stored)
                return
            except EndpointError as e:
                if e.code != ApiserviceErrorCode.BUSY:
                    raise
                limit = self._camera._cf.apiservice.default_timeout if timeout is None else timeout
                if time.monotonic() - start + _BUSY_RETRY_INTERVAL >= limit:
                    raise
            time.sleep(_BUSY_RETRY_INTERVAL)

    def unstore(self, timeout: float | None = None) -> None:
        """Delete the value stored by set(..., stored=True). Not an error when nothing is stored."""
        binding = self._camera.binding(timeout)
        self._camera._storage().delete(binding.endpoint.path, path_script_name(binding.path(self.path)), timeout)

    def record(self, script: StoredScript, value: T) -> None:
        """Add a SET of the value to a stored script, see Camera.stored()"""
        script.set(self._camera.binding().path(self.path), self._wire_value(value), self.value_type)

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
            raise CameraNotFoundError(str(e)) from e

    def endpoint(self, timeout: float | None = None) -> ApiserviceEndpoint:
        """The API Service endpoint of the WiFi Camera Deck. Raises CameraNotFoundError.

        For calls outside cf.camera, such as storing settings with
        cflib.crazyflie.apiservice_storage. Valid for the current connection only.
        """
        return self.binding(timeout).endpoint

    def stored(self, name: str = '', timeout: float | None = None) -> StoredScript:
        """A script of WiFi Camera Deck settings to store in the Crazyflie.

        The Crazyflie runs it each time the WiFi Camera Deck comes up. Add
        settings with CameraSetting.record(), in the order they must run:

            with cam.stored('fixed_exposure') as script:
                cam.auto_exposure.record(script, False)
                cam.exposure.record(script, 10000)

        The script is written at the end of the with block, or by
        script.commit(). See apiservice_storage.stored() for the rules.
        """
        return self._storage().stored(self.endpoint(timeout), name)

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

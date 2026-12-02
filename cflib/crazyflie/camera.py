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

The WiFi Camera Deck is the API Service endpoint "deck:bcCam". cf.camera
finds it in the catalog of the current connection and talks to it through
cf.apiservice, so the same blocking rules, timeouts and errors apply.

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
on, is rejected with EndpointError (COMMAND_REJECTED).

Settings can be stored in the Crazyflie, which sets them again each time the
WiFi Camera Deck comes up: set(value, stored=True) for one setting, or
Camera.stored() and record() for several in a script.
"""
from __future__ import annotations

import struct
from typing import Any
from typing import Callable
from typing import Generic
from typing import NamedTuple
from typing import TYPE_CHECKING
from typing import TypeVar

from .apiservice import UnexpectedResponseError
from .apiservice import UnknownEndpointError
from .apiservice import ValueType
from .apiservice_codec import MalformedValueError
from .apiservice_storage import path_script_name

if TYPE_CHECKING:
    from . import Crazyflie
    from .apiservice import ApiserviceEndpoint
    from .apiservice_storage import Storage
    from .apiservice_storage import StoredScript

__author__ = 'Bitcraze AB'
__all__ = ['Camera', 'CameraNotFoundError', 'CameraSetting', 'ReadOnlyCameraSetting', 'CameraFraming',
           'Rect', 'Factor', 'ZoneWeights', 'ENDPOINT_PATH']

# Path of the WiFi Camera Deck in the API Service catalog
ENDPOINT_PATH = 'deck:bcCam'

_INT_TYPES = frozenset((ValueType.U8, ValueType.I8, ValueType.U16, ValueType.I16, ValueType.U32,
                        ValueType.I32, ValueType.U64, ValueType.I64))

T = TypeVar('T')


class CameraNotFoundError(UnknownEndpointError):
    """No WiFi Camera Deck on this connection.

    Either no WiFi Camera Deck is mounted, or the Crazyflie firmware has no API
    Service bridge or no WiFi Camera Deck driver.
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


# The auto exposure zones: a 4 x 4 grid, as 4 rows of 4 weights, top row first
ZoneWeights = tuple[tuple[int, ...], ...]
_ZONE_GRID = 4


def _encode_zone_weights(weights: ZoneWeights) -> bytes:
    try:
        rows = [tuple(row) for row in weights]
        if len(rows) != _ZONE_GRID or any(len(row) != _ZONE_GRID for row in rows):
            raise ValueError('expected {0} rows of {0}'.format(_ZONE_GRID))
        return bytes(weight for row in rows for weight in row)
    except (TypeError, ValueError) as e:
        raise ValueError('Not valid zone weights: {!r} ({})'.format(weights, e)) from None


def _decode_zone_weights(data: bytes) -> ZoneWeights:
    if len(data) != _ZONE_GRID * _ZONE_GRID:
        raise MalformedValueError('camera.auto_exposure_zone_weights is {} bytes, expected {}'.format(
            len(data), _ZONE_GRID * _ZONE_GRID))
    return tuple(tuple(data[row * _ZONE_GRID:(row + 1) * _ZONE_GRID]) for row in range(_ZONE_GRID))


class ReadOnlyCameraSetting(Generic[T]):
    """One read-only value of the WiFi Camera Deck. get() returns a T."""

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
        typed = self._camera.endpoint(timeout).get_typed(self.path, timeout)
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
        does not fit the setting.

        With stored=True the value is also stored in the Crazyflie, which sets
        it again each time the WiFi Camera Deck comes up. It is stored as a
        one-step script named after the path, see ApiserviceEndpoint.set() for
        the details and errors. A path longer than a script name (40
        characters) raises ValueError before anything is sent: record such a
        setting with record() in a script from Camera.stored() instead.
        """
        self._camera.endpoint(timeout).set(self.path, self._wire_value(value), self.value_type, timeout,
                                           stored=stored)

    def unstore(self, timeout: float | None = None) -> None:
        """Delete the value stored by set(..., stored=True).

        Not an error when nothing is stored. Works also without a WiFi Camera
        Deck on the connection.
        """
        self._camera._storage().delete(ENDPOINT_PATH, path_script_name(self.path), timeout)

    def record(self, script: StoredScript, value: T) -> None:
        """Add a SET of the value to a stored script, see Camera.stored()"""
        script.set(self.path, self._wire_value(value), self.value_type)

    def _wire_value(self, value: T) -> Any:
        if self.value_type in _INT_TYPES and isinstance(value, bool):
            raise TypeError('{} takes an int, not a bool'.format(self.path))
        return self._encode(value) if self._encode else value


class Camera:
    """Access to the WiFi Camera Deck of a Crazyflie (cf.camera)"""

    def __init__(self, crazyflie: Crazyflie) -> None:
        self._cf = crazyflie

        self.color: CameraSetting[bool] = CameraSetting(self, 'camera.color', ValueType.BOOL)
        """True for a color picture, False for grayscale."""

        self.framing: CameraSetting[CameraFraming] = CameraSetting(
            self, 'camera.framing', ValueType.BYTES, decode=_decode_framing, encode=_encode_framing)
        """The readout of the sensor. All fields are set together, and setting it restarts the video."""

        self.auto_exposure: CameraSetting[bool] = CameraSetting(self, 'camera.auto_exposure', ValueType.BOOL)
        """Automatic exposure on or off. Auto exposure sets exposure, gain_analog and gain_digital."""

        self.auto_exposure_target: CameraSetting[int] = CameraSetting(
            self, 'camera.auto_exposure_target', ValueType.U8)
        """The brightness that auto exposure steers to, 0 to 255, on the scale of auto_exposure_brightness."""

        self.auto_exposure_detect_range: CameraSetting[int] = CameraSetting(
            self, 'camera.auto_exposure_detect_range', ValueType.U8)
        """Auto exposure starts adjusting when the brightness is further than this from the target, 0 to 127.

        The range follows the target when the target is set.
        """

        self.auto_exposure_converge_range: CameraSetting[int] = CameraSetting(
            self, 'camera.auto_exposure_converge_range', ValueType.U8)
        """Auto exposure stops adjusting once the brightness is this close to the target, 0 to 127.

        The range follows the target when the target is set. A converge range
        wider than the detect range decides both.
        """

        self.auto_exposure_speed: CameraSetting[int] = CameraSetting(
            self, 'camera.auto_exposure_speed', ValueType.U8)
        """How fast auto exposure adjusts, 0 to 15. A higher value adjusts faster."""

        self.auto_exposure_zone_weights: CameraSetting[ZoneWeights] = CameraSetting(
            self, 'camera.auto_exposure_zone_weights', ValueType.BYTES,
            decode=_decode_zone_weights, encode=_encode_zone_weights)
        """How much each part of the picture counts for the brightness that auto exposure measures.

        A 4 x 4 grid, as 4 rows of 4 weights, top row first, for example
        ((1, 1, 1, 1), (1, 3, 3, 1), (1, 3, 3, 1), (1, 1, 1, 1)) to favour the
        middle. Each weight is 0 to 3, and at least one is above 0. Only the
        ratio between the weights counts. The grid lies over the lines the
        sensor sends, so it is wider than the picture for a narrow crop.
        """

        self.auto_exposure_max_periods: CameraSetting[int] = CameraSetting(
            self, 'camera.auto_exposure_max_periods', ValueType.U8)
        """The longest exposure that auto exposure uses, in flicker periods, 1 to 32.

        A flicker period is 10 ms at 50 Hz mains and 8.3 ms at 60 Hz (see
        mains_frequency), also while anti_flicker is off.
        """

        self.auto_exposure_brightness: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'camera.auto_exposure_brightness', ValueType.U8)
        """The brightness the sensor measures, on the scale of auto_exposure_target. Read-only.

        Weighted by auto_exposure_zone_weights. It is measured also while auto exposure is off.
        """

        self.exposure: CameraSetting[int] = CameraSetting(self, 'camera.exposure', ValueType.U32)
        """Exposure time in microseconds, at most 800000.

        The sensor rounds it to whole rows, so get() returns the time in use.
        Setting it fails with COMMAND_REJECTED while auto_exposure is on.
        """

        self.gain_analog: CameraSetting[int] = CameraSetting(self, 'camera.gain_analog', ValueType.U16)
        """The analogue gain in sixteenths, 17 to 256, where 16 is 1x (so about 1.06x to 16x).

        A set is rounded to the nearest gain the sensor has, and get() returns
        the gain in use. Setting it fails with COMMAND_REJECTED while auto_exposure is on.
        """

        self.gain_digital: CameraSetting[int] = CameraSetting(self, 'camera.gain_digital', ValueType.U8)
        """The digital gain: 1, 2 or 4. Setting it fails with COMMAND_REJECTED while auto_exposure is on."""

        self.anti_flicker: CameraSetting[bool] = CameraSetting(self, 'camera.anti_flicker', ValueType.BOOL)
        """Anti-flicker for lights on mains power, on or off."""

        self.mains_frequency: CameraSetting[int] = CameraSetting(self, 'camera.mains_frequency', ValueType.U8)
        """Frequency of the mains power for anti-flicker, 50 or 60 (Hz)."""

        self.anti_flicker_force_min: CameraSetting[bool] = CameraSetting(
            self, 'camera.anti_flicker_force_min', ValueType.BOOL)
        """When on, auto exposure picks at least one flicker period as exposure time."""

        self.max_frame_rate: CameraSetting[int] = CameraSetting(self, 'camera.max_frame_rate', ValueType.U16)
        """Ceiling on the frame rate, in frames per second.

        The sensor runs slower when the framing or the exposure does not allow it.
        """

        self.frame_rate: ReadOnlyCameraSetting[int] = ReadOnlyCameraSetting(
            self, 'camera.frame_rate', ValueType.U16)
        """The frame rate the sensor runs at, in frames per second. Read-only."""

        self.auto_white_balance: CameraSetting[bool] = CameraSetting(
            self, 'camera.auto_white_balance', ValueType.BOOL)
        """Automatic white balance on or off."""

        self.red_gain: CameraSetting[int] = CameraSetting(self, 'camera.red_gain', ValueType.U16)
        """Raw 10-bit red gain relative to green, 0 to 1023, where 256 is 1.0.

        Setting it fails with COMMAND_REJECTED while auto_white_balance is on.
        """

        self.blue_gain: CameraSetting[int] = CameraSetting(self, 'camera.blue_gain', ValueType.U16)
        """Raw 10-bit blue gain relative to green, 0 to 1023, where 256 is 1.0.

        Setting it fails with COMMAND_REJECTED while auto_white_balance is on.
        """

    def endpoint(self, timeout: float | None = None) -> ApiserviceEndpoint:
        """The API Service endpoint of the WiFi Camera Deck. Raises CameraNotFoundError.

        The endpoint is valid for the current connection only. cf.apiservice
        reads the catalog once per connection, so calling this again is cheap.
        """
        try:
            return self._cf.apiservice.endpoint(ENDPOINT_PATH, timeout)
        except CameraNotFoundError:
            raise
        except UnknownEndpointError:
            raise CameraNotFoundError('No WiFi Camera Deck ({!r}) on this connection'.format(ENDPOINT_PATH)) from None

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
        """True when the Crazyflie lists a WiFi Camera Deck.

        A present WiFi Camera Deck can still be unable to take requests, for
        example while it starts up: see is_ready().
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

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
import unittest

from cflib.crazyflie.platformservice import LINKSERVICE_SOURCE
from cflib.crazyflie.platformservice import PlatformService
from cflib.crazyflie.platformservice import ProtocolVersion
from cflib.crazyflie.platformservice import VERSION_COMMAND
from cflib.crazyflie.platformservice import VERSION_GET_PROTOCOL
from cflib.crtp.crtpstack import CRTPPacket
from cflib.crtp.crtpstack import CRTPPort


class StubCrazyflie:
    """The parts of Crazyflie that PlatformService uses"""

    def __init__(self):
        self.sent = []

    def add_port_callback(self, port, cb):
        pass

    def send_packet(self, pk):
        self.sent.append(pk)


class ProtocolVersionTest(unittest.TestCase):

    def setUp(self):
        self.cf = StubCrazyflie()
        self.sut = PlatformService(self.cf)
        self.callback_count = 0
        self.sut.fetch_platform_informations(self._callback)

    def _callback(self):
        self.callback_count += 1

    def _answer(self, data):
        pk = CRTPPacket()
        pk.set_header(CRTPPort.PLATFORM, VERSION_COMMAND)
        pk.data = data
        self.sut._platform_callback(pk)

    def test_five_byte_reply_gives_major_and_minor(self):
        # Test
        self._answer((VERSION_GET_PROTOCOL, 13, 1, 0, 0))

        # Assert
        self.assertEqual(13, self.sut.get_protocol_version())
        self.assertEqual(ProtocolVersion(13, 1), self.sut.get_protocol_version_info())
        self.assertEqual(1, self.callback_count)

    def test_reply_from_firmware_without_minor_gives_minor_0(self):
        # Test
        self._answer((VERSION_GET_PROTOCOL, 12, 0, 0, 0))

        # Assert
        self.assertEqual(12, self.sut.get_protocol_version())
        self.assertEqual(ProtocolVersion(12, 0), self.sut.get_protocol_version_info())

    def test_two_byte_reply_gives_minor_0(self):
        # Test
        self._answer((VERSION_GET_PROTOCOL, 13))

        # Assert
        self.assertEqual(13, self.sut.get_protocol_version())
        self.assertEqual(ProtocolVersion(13, 0), self.sut.get_protocol_version_info())
        self.assertEqual(1, self.callback_count)

    def test_crt_without_versioning_gives_minus_1(self):
        # Fixture
        self._answer((VERSION_GET_PROTOCOL, 13, 1, 0, 0))
        pk = CRTPPacket()
        pk.set_header(CRTPPort.LINKCTRL, LINKSERVICE_SOURCE)
        pk.data = b'Not a Crazyflie...'

        # Test
        self.sut._crt_service_callback(pk)

        # Assert
        self.assertEqual(-1, self.sut.get_protocol_version())
        self.assertEqual(ProtocolVersion(-1, 0), self.sut.get_protocol_version_info())

    def test_version_compares_as_tuple(self):
        # Test
        self._answer((VERSION_GET_PROTOCOL, 13, 1, 0, 0))
        version = self.sut.get_protocol_version_info()

        # Assert
        self.assertTrue(version >= (13, 1))
        self.assertTrue(version < (14, 0))
        self.assertEqual(13, version.major)
        self.assertEqual(1, version.minor)

# -*- coding: utf-8 -*-
#
# ,---------,       ____  _ __
# |  ,-^-,  |      / __ )(_) /_______________ _____  ___
# | (  O  ) |     / __  / / __/ ___/ ___/ __ `/_  / / _ \
# | / ,--'  |    / /_/ / / /_/ /__/ /  / /_/ / / /_/  __/
#    +------`   /_____/_/\__/\___/_/   \__,_/ /___/\___/
#
# Copyright (C) 2026 Bitcraze AB
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, in version 3.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from cflib.bootloader.cloader import Cloader
from cflib.crtp.crtpstack import CRTPPacket

NRF51 = 0xFE
ADDRESS = [0x01, 0x02, 0x03, 0x04, 0x05, 0x06]


def reply_packet(target=NRF51, status=None):
    data = [target, 0xFF] + ADDRESS
    if status is not None:
        data.append(status)
    return CRTPPacket(0xFF, data)


@patch('cflib.bootloader.cloader.time.sleep')
class CloaderResetToFirmwareTest(unittest.TestCase):
    STM32 = 0xFF

    def _cloader(self, *answers):
        cloader = Cloader('radio://0/0/2M/E7E7E7E7E7')
        cloader.link = MagicMock()
        cloader.link.receive_packet.side_effect = list(answers)
        return cloader

    def _sent(self, link):
        return [tuple(c.args[0].data) for c in link.send_packet.call_args_list]

    def test_reset_on_reply(self, _sleep):
        cloader = self._cloader(None, reply_packet())

        self.assertTrue(cloader.reset_to_firmware(NRF51))

        self.assertEqual([(NRF51, 0xFF), (NRF51, 0xFF), (NRF51, 0xF0, 0x01)], self._sent(cloader.link))

    def test_reset_is_never_refused(self, _sleep):
        cloader = self._cloader(reply_packet(status=0x01))

        self.assertTrue(cloader.reset_to_firmware(NRF51))

        self.assertEqual((NRF51, 0xF0, 0x01), self._sent(cloader.link)[-1])

    def test_stm32_target(self, _sleep):
        cloader = self._cloader(reply_packet(target=self.STM32))

        self.assertTrue(cloader.reset_to_firmware(self.STM32))

        self.assertEqual((self.STM32, 0xF0, 0x01), self._sent(cloader.link)[-1])

    def test_other_replies_are_skipped(self, _sleep):
        # Used to accept any port 15/channel 3 packet: it checked the packet it sent
        cloader = self._cloader(CRTPPacket(0xFF, [NRF51, 0x10, 0x00]),
                                reply_packet(target=self.STM32),
                                CRTPPacket(0xFF, [NRF51, 0xFF, 0x01]))

        self.assertTrue(cloader.reset_to_firmware(NRF51))

        self.assertEqual([(NRF51, 0xFF), (NRF51, 0xF0, 0x01)], self._sent(cloader.link))
        self.assertEqual(3, cloader.link.receive_packet.call_count)

    @patch('cflib.bootloader.cloader.time.time')
    def test_no_reset_without_reply(self, time_mock, _sleep):
        time_mock.side_effect = [0.0, 0.0, 6.0]
        cloader = self._cloader(CRTPPacket(0xFF, [NRF51, 0x10, 0x00]))

        self.assertFalse(cloader.reset_to_firmware(NRF51))

        self.assertNotIn((NRF51, 0xF0, 0x01), self._sent(cloader.link))

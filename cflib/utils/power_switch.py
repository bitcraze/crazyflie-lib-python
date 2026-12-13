# -*- coding: utf-8 -*-
#
# ,---------,       ____  _ __
# |  ,-^-,  |      / __ )(_) /_______________ _____  ___
# | (  O  ) |     / __  / / __/ ___/ ___/ __ `/_  / / _ \
# | / ,--'  |    / /_/ / / /_/ /__/ /  / /_/ / / /_/  __/
#    +------`   /_____/_/\__/\___/_/   \__,_/ /___/\___/
#
# Copyright (C) 2020-2026 Bitcraze AB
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
"""
This class is used to turn the power of the Crazyflie on and off via
a Crazyradio.
"""
import logging
import time

import cflib.crtp
from cflib.crtp.crtpstack import CRTPPacket
from cflib.crtp.radiodriver import RadioManager
from cflib.utils.reset_init import BootloaderRebootRefusedError
from cflib.utils.reset_init import ResetInitReplyFilter

logger = logging.getLogger(__name__)


class PowerSwitch:
    BOOTLOADER_CMD_ALLOFF = 0x01
    BOOTLOADER_CMD_SYSOFF = 0x02
    BOOTLOADER_CMD_SYSON = 0x03
    BOOTLOADER_CMD_RESET_INIT = 0xFF
    BOOTLOADER_CMD_RESET = 0xF0

    NRF51_TARGET = 0xFE
    RESET_INIT_REPLY_TIMEOUT = 1.0  # seconds
    RESET_INIT_POLL_PERIOD = 0.01  # seconds

    def __init__(self, uri):
        self.uri = uri
        uri_augmented = uri+'?safelink=0&autoping=0&ackfilter=0'
        self.link = cflib.crtp.get_link_driver(uri_augmented)
        # Switch to legacy mode, if uri options are not available or old Python backend is used
        if not self.link or self.link.get_name() == 'radio':
            uri_parts = cflib.crtp.RadioDriver.parse_uri(uri)
            self.devid = uri_parts[0]
            self.channel = uri_parts[1]
            self.datarate = uri_parts[2]
            self.address = uri_parts[3]
            if self.link:
                self.link.close()
                self.link = None

    def platform_power_down(self):
        """ Power down the platform, both NRF and STM MCUs.
            Same as turning off the platform with the power button."""
        self._send(self.BOOTLOADER_CMD_ALLOFF)

    def stm_power_down(self):
        """ Power down the STM MCU, the NRF will still be powered and handle
            basic radio communication. The STM can be restarted again remotely.
            Note: the power to expansion decks is also turned off. """
        self._send(self.BOOTLOADER_CMD_SYSOFF)

    def stm_power_up(self):
        """ Power up (boot) the STM MCU and decks."""
        self._send(self.BOOTLOADER_CMD_SYSON)

    def stm_power_cycle(self):
        """ Restart the STM MCU by powering it off and on.
            Expansion decks will also be rebooted."""
        self.stm_power_down()
        time.sleep(1)
        self.stm_power_up()

    def reboot_to_fw(self):
        """Reboot the platform and start in firmware mode"""
        self._send(self.BOOTLOADER_CMD_RESET_INIT)
        self._send(self.BOOTLOADER_CMD_RESET, [1])

    def reboot_to_bootloader(self):
        """Reboot the platform and start the bootloader

        Raise BootloaderRebootRefusedError if the Crazyflie refuses to reboot
        to the bootloader over radio (radio bootloader lock active without
        USB). The reboot is then not attempted.
        """
        reply = self._reset_init()
        if reply is None:
            # nRF51 firmware older than 2020.09 answers bootloader packets with
            # an empty ack, the reply can not be fetched this way. The nRF51
            # enforces the radio bootloader lock itself, reset anyway.
            logger.warning('No answer to the reboot request from %s, rebooting anyway', self.uri)
        elif reply.bootloader_refused:
            raise BootloaderRebootRefusedError()
        self._drain_link()
        self._send(self.BOOTLOADER_CMD_RESET, [0])

    def close(self):
        if self.link:
            self.link.close()

    def _open_radio(self):
        cr = RadioManager.open(devid=self.devid)
        cr.set_channel(self.channel)
        cr.set_data_rate(self.datarate)
        cr.set_address(self.address)
        cr.set_arc(3)
        return cr

    def _drain_link(self):
        """
        Drop packets left in the link receive queue, for instance the late ack
        of a RESET_INIT, so that the next _send() gets its own ack.
        """
        if self.link:
            for _ in range(100):
                if self.link.receive_packet(0) is None:
                    break

    def _reset_init(self):
        """
        Send RESET_INIT and wait for the reply.

        Return the reply, or None if the Crazyflie acked but no reply was
        received. Raise an Exception if nothing was acked.

        The reply is queued by the nRF51 and comes in the ack of a later
        packet. RESET_INIT is re-sent to poll for it: the nRF51 answers a
        bootloader (0xFE) packet with the next queued packet, whatever the
        safelink state. A null packet would not work when safelink was left
        enabled by an earlier connection, the nRF51 would see it as a
        retransmission and repeat its previous ack.

        Replies to earlier requests can still be queued, with an outdated
        status, see ResetInitReplyFilter. If no up to date reply is received
        before the timeout, the last reply is used.
        """
        reset_init = [self.NRF51_TARGET, self.BOOTLOADER_CMD_RESET_INIT]
        deadline = time.time() + self.RESET_INIT_REPLY_TIMEOUT
        replies = ResetInitReplyFilter(self.NRF51_TARGET)
        acked = False

        if not self.link:
            cr = self._open_radio()
            try:
                while time.time() < deadline:
                    res = cr.send_packet([0xf3] + reset_init)
                    replies.request_sent()
                    if res and res.ack:
                        acked = True
                        reply = replies.radio_ack(res.data)
                        if reply is not None:
                            return reply
                    time.sleep(self.RESET_INIT_POLL_PERIOD)
            finally:
                cr.close()
        else:
            while time.time() < deadline:
                self.link.send_packet(CRTPPacket(0xFF, reset_init))
                replies.request_sent()
                pk = self.link.receive_packet(0.1)
                if pk is not None:
                    acked = True
                    reply = replies.crtp_packet(pk)
                    if reply is not None:
                        return reply
                    time.sleep(self.RESET_INIT_POLL_PERIOD)

        if not acked:
            raise Exception(
                'Failed to connect to Crazyflie at {}'.format(self.uri))

        if replies.last is not None:
            logger.warning('Could not make sure the RESET_INIT reply is up to date, using the last one')
        return replies.last

    def _send(self, cmd, data=[]):
        if not self.link:
            packet = [0xf3, 0xfe, cmd] + data

            cr = self._open_radio()

            success = False
            for i in range(50):
                res = cr.send_packet(packet)
                if res and res.ack:
                    success = True
                    break

                time.sleep(0.01)

            cr.close()

            if not success:
                raise Exception(
                    'Failed to connect to Crazyflie at {}'.format(self.uri))
        else:

            # send command (will be repeated until acked)
            pk = CRTPPacket(0xFF, [0xfe, cmd] + data)
            self.link.send_packet(pk)
            # wait up to 1s
            pk = self.link.receive_packet(0.1)
            if pk is None:
                raise Exception(
                    'Failed to connect to Crazyflie at {}'.format(self.uri))

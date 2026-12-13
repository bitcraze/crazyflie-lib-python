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
import itertools
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from cflib.bootloader import Bootloader
from cflib.bootloader import BootloaderRebootRefusedError
from cflib.bootloader.cloader import Cloader
from cflib.crtp.crtpstack import CRTPPacket
from cflib.utils.power_switch import PowerSwitch
from cflib.utils.reset_init import parse_reset_init_reply
from cflib.utils.reset_init import ResetInitReplyFilter

NRF51 = 0xFE
ADDRESS = [0x01, 0x02, 0x03, 0x04, 0x05, 0x06]
RESET_INIT = (NRF51, 0xFF)
RESET_TO_BOOTLOADER = (NRF51, 0xF0, 0x00)


def reply_data(status=None, target=NRF51):
    data = [target, 0xFF] + ADDRESS
    if status is not None:
        data.append(status)
    return data


def reply_packet(status=None, target=NRF51):
    return CRTPPacket(0xFF, reply_data(status, target))


def empty_ack():
    # How the radio drivers pass up an empty ack from the nRF51
    return CRTPPacket(0xF3, [])


class ParseResetInitReplyTest(unittest.TestCase):

    def test_reply_without_status_is_allowed(self):
        reply = parse_reset_init_reply(reply_data(), NRF51)
        self.assertEqual(bytes(ADDRESS), reply.address)
        self.assertIsNone(reply.status)
        self.assertFalse(reply.bootloader_refused)

    def test_status_bit0_clear_is_allowed(self):
        reply = parse_reset_init_reply(reply_data(status=0x00), NRF51)
        self.assertEqual(bytes(ADDRESS), reply.address)
        self.assertEqual(0, reply.status)
        self.assertFalse(reply.bootloader_refused)

    def test_status_bit0_set_is_refused(self):
        reply = parse_reset_init_reply(reply_data(status=0x01), NRF51)
        self.assertEqual(bytes(ADDRESS), reply.address)
        self.assertTrue(reply.bootloader_refused)

    def test_other_status_bits_are_ignored(self):
        self.assertFalse(parse_reset_init_reply(reply_data(status=0xFE), NRF51).bootloader_refused)
        self.assertTrue(parse_reset_init_reply(reply_data(status=0xFF), NRF51).bootloader_refused)

    def test_trailing_bytes_are_ignored(self):
        reply = parse_reset_init_reply(reply_data(status=0x01) + [0xAA, 0xBB], NRF51)
        self.assertEqual(0x01, reply.status)

    def test_other_target_or_command_is_not_a_reply(self):
        self.assertIsNone(parse_reset_init_reply(reply_data(target=0xFF), NRF51))
        self.assertIsNone(parse_reset_init_reply([NRF51, 0x10] + ADDRESS, NRF51))
        self.assertIsNone(parse_reset_init_reply([NRF51], NRF51))
        self.assertIsNone(parse_reset_init_reply([], NRF51))

    def test_accepts_bytes_and_tuples(self):
        self.assertTrue(parse_reset_init_reply(bytes(reply_data(status=1)), NRF51).bootloader_refused)
        self.assertTrue(parse_reset_init_reply(tuple(reply_data(status=1)), NRF51).bootloader_refused)

    def test_refused_error_tells_to_connect_usb(self):
        message = str(BootloaderRebootRefusedError())
        self.assertIn('Reboot to bootloader refused', message)
        self.assertIn('USB', message)
        self.assertNotIn('just booted', message)


class ResetInitReplyFilterTest(unittest.TestCase):

    def test_reply_after_empty_ack_is_up_to_date(self):
        replies = ResetInitReplyFilter(NRF51)
        replies.request_sent()
        self.assertIsNone(replies.crtp_packet(empty_ack()))
        self.assertEqual(1, replies.crtp_packet(reply_packet(status=1)).status)

    def test_reply_before_empty_ack_may_be_outdated(self):
        replies = ResetInitReplyFilter(NRF51)
        replies.request_sent()
        self.assertIsNone(replies.crtp_packet(reply_packet(status=1)))
        self.assertEqual(1, replies.last.status)

    def test_reply_up_to_date_after_more_requests_than_nrf_queue(self):
        replies = ResetInitReplyFilter(NRF51)
        for _ in range(8):
            replies.request_sent()
            self.assertIsNone(replies.crtp_packet(reply_packet(status=1)))
        replies.request_sent()
        self.assertEqual(0, replies.crtp_packet(reply_packet(status=0)).status)

    def test_other_packets_are_ignored(self):
        replies = ResetInitReplyFilter(NRF51)
        self.assertIsNone(replies.crtp_packet(CRTPPacket(0x00, [1, 2, 3])))
        self.assertIsNone(replies.crtp_packet(reply_packet(target=0xFF)))
        self.assertIsNone(replies.last)
        # Not empty acks either
        self.assertIsNone(replies.crtp_packet(reply_packet(status=1)))

    def test_radio_ack(self):
        replies = ResetInitReplyFilter(NRF51)
        self.assertIsNone(replies.radio_ack((0xf3,)))
        self.assertIsNone(replies.radio_ack((0x10, 1, 2, 3)))
        # Header with safelink bits
        self.assertTrue(replies.radio_ack(tuple([0xf7] + reply_data(status=1))).bootloader_refused)

    def test_radio_ack_without_payload_is_empty(self):
        replies = ResetInitReplyFilter(NRF51)
        replies.radio_ack(())
        self.assertIsNotNone(replies.radio_ack(tuple([0xff] + reply_data())))


class FakeClockLink:
    """
    Link mock with a fake clock: returns the given answers in order (None for
    a receive timeout), then None. Receive timeouts advance the clock. A RESET
    command is acked.
    """

    def __init__(self, *answers, name='native'):
        self.now = 0.0
        self.remaining = list(answers)
        self.link = MagicMock()
        self.link.get_name.return_value = name
        self.link.receive_packet.side_effect = self._receive
        self.link.send_packet.side_effect = self._send

    def _send(self, pk):
        if len(pk.data) >= 2 and pk.data[1] == 0xF0:
            self.remaining.append(empty_ack())

    def _receive(self, wait=0):
        answer = self.remaining.pop(0) if self.remaining else None
        self.now += 0.001 if answer is not None else wait
        return answer

    def time(self):
        return self.now

    def patch_time(self, test, module):
        time_patch = patch(module + '.time.time', side_effect=self.time)
        time_patch.start()
        test.addCleanup(time_patch.stop)

    def sent(self):
        return [tuple(c.args[0].data) for c in self.link.send_packet.call_args_list]


@patch('cflib.bootloader.cloader.time.sleep')
@patch('cflib.bootloader.cloader.cflib.crtp.get_link_driver')
class CloaderResetToBootloaderTest(unittest.TestCase):

    def _cloader(self, *answers):
        self.fake = FakeClockLink(*answers)
        self.fake.patch_time(self, 'cflib.bootloader.cloader')
        cloader = Cloader('radio://0/80/2M/E7E7E7E7E7')
        cloader.link = self.fake.link
        return cloader

    def test_reset_without_status(self, get_link_driver, _sleep):
        cloader = self._cloader(empty_ack(), reply_packet())

        self.assertTrue(cloader.reset_to_bootloader(NRF51))

        self.assertEqual([RESET_INIT, RESET_TO_BOOTLOADER], self.fake.sent())
        get_link_driver.assert_called_once_with('radio://0/0/2M/B104030201?safelink=0')

    def test_reset_with_status_allowed(self, get_link_driver, _sleep):
        cloader = self._cloader(None, empty_ack(), reply_packet(status=0x00))

        self.assertTrue(cloader.reset_to_bootloader(NRF51))

        self.assertEqual(RESET_TO_BOOTLOADER, self.fake.sent()[-1])

    def test_reset_refused(self, get_link_driver, _sleep):
        cloader = self._cloader(empty_ack(), reply_packet(status=0x01))
        link = cloader.link

        with self.assertRaises(BootloaderRebootRefusedError):
            cloader.reset_to_bootloader(NRF51)

        # RESET must not be sent
        self.assertEqual([RESET_INIT], self.fake.sent())
        link.close.assert_called_once()
        get_link_driver.assert_not_called()

    def test_unrelated_packets_are_skipped(self, get_link_driver, _sleep):
        cloader = self._cloader(empty_ack(), CRTPPacket(0x00, [1, 2, 3]),
                                reply_packet(target=0xFF, status=0x00),
                                reply_packet(status=0x01))

        with self.assertRaises(BootloaderRebootRefusedError):
            cloader.reset_to_bootloader(NRF51)

    def test_stale_refused_reply_is_superseded(self, get_link_driver, _sleep):
        # Replies left by earlier RESET_INIT requests come first
        cloader = self._cloader(reply_packet(status=0x01), reply_packet(status=0x01),
                                empty_ack(), reply_packet(status=0x00))

        self.assertTrue(cloader.reset_to_bootloader(NRF51))

        self.assertEqual(RESET_TO_BOOTLOADER, self.fake.sent()[-1])

    def test_stale_allowed_reply_is_superseded(self, get_link_driver, _sleep):
        cloader = self._cloader(reply_packet(status=0x00), empty_ack(), reply_packet(status=0x01))

        with self.assertRaises(BootloaderRebootRefusedError):
            cloader.reset_to_bootloader(NRF51)

    def test_polls_by_resending_reset_init(self, get_link_driver, _sleep):
        # No empty ack (safelink left on, pings repeat the last ack): the reply
        # is up to date once more RESET_INIT were sent than the nRF51 queue holds
        cloader = self._cloader(*([reply_packet(status=0x00)] + [None] * 20 + [reply_packet(status=0x01)]))

        with self.assertRaises(BootloaderRebootRefusedError):
            cloader.reset_to_bootloader(NRF51)

        self.assertGreater(len(self.fake.sent()), 8)
        self.assertEqual({RESET_INIT}, set(self.fake.sent()))

    def test_last_reply_used_on_timeout(self, get_link_driver, _sleep):
        cloader = self._cloader(reply_packet(status=0x01))

        with self.assertLogs('cflib.bootloader.cloader', 'WARNING'):
            with self.assertRaises(BootloaderRebootRefusedError):
                cloader.reset_to_bootloader(NRF51)

    def test_timeout_without_reply(self, get_link_driver, _sleep):
        cloader = self._cloader(empty_ack())

        self.assertFalse(cloader.reset_to_bootloader(NRF51))

        self.assertEqual({RESET_INIT}, set(self.fake.sent()))

    def test_refusal_surfaces_from_start_bootloader(self, get_link_driver, _sleep):
        bootloader = Bootloader('radio://0/80/2M/E7E7E7E7E7')
        fake = FakeClockLink(empty_ack(), reply_packet(status=0x01))
        fake.patch_time(self, 'cflib.bootloader.cloader')
        get_link_driver.return_value = fake.link

        with self.assertRaises(BootloaderRebootRefusedError):
            bootloader.start_bootloader(warm_boot=True)

        self.assertEqual([RESET_INIT], fake.sent())


class FakeSafelinkNrf:
    """
    Minimal model of the nRF51 radio ack handling with safelink enabled: a
    bootloader (0xFE) packet always gets the next queued packet in its ack,
    other packets without toggled safelink bits get the previous ack again.
    """

    def __init__(self, status, stale=()):
        self._status = status
        # Replies left queued by earlier RESET_INIT requests
        self._queue = [[0xff] + reply_data(s) for s in stale]
        self._last_ack = (0xff,)
        self.radio = MagicMock()
        self.radio.send_packet.side_effect = self.send_packet

    def send_packet(self, data):
        if len(data) > 2 and (data[0] & 0xf3) == 0xf3 and data[1] == NRF51:
            ack = tuple(self._queue.pop(0)) if self._queue else (0xf3,)
            if data[2] == 0xFF:
                # RESET_INIT, reply queued by the main loop for a later ack
                self._queue.append([0xff] + reply_data(self._status))
            self._last_ack = ack
        # Anything else is seen as a retransmission
        return MagicMock(ack=True, data=self._last_ack)

    def sent(self):
        return [c.args[0] for c in self.radio.send_packet.call_args_list]


@patch('cflib.utils.power_switch.time.sleep')
class PowerSwitchRebootToBootloaderTest(unittest.TestCase):

    def _switch(self, *answers):
        self.fake = FakeClockLink(*answers)
        self.fake.patch_time(self, 'cflib.utils.power_switch')
        with patch('cflib.utils.power_switch.cflib.crtp.get_link_driver', return_value=self.fake.link):
            return PowerSwitch('radio://0/80/2M/E7E7E7E7E7')

    def _legacy_switch(self, radio):
        # Clock advancing 10 ms per call, RESET_INIT replies time out after 1 s
        time_patch = patch('cflib.utils.power_switch.time.time', side_effect=itertools.count(0, 0.01))
        time_patch.start()
        self.addCleanup(time_patch.stop)
        open_patch = patch('cflib.utils.power_switch.RadioManager.open', return_value=radio)
        open_patch.start()
        self.addCleanup(open_patch.stop)
        with patch('cflib.utils.power_switch.cflib.crtp.get_link_driver', return_value=None):
            return PowerSwitch('radio://0/80/2M/E7E7E7E7E7')

    def test_reboot_refused(self, _sleep):
        switch = self._switch(empty_ack(), reply_packet(status=0x01))

        with self.assertRaises(BootloaderRebootRefusedError):
            switch.reboot_to_bootloader()

        # Polled by re-sending RESET_INIT, RESET never sent
        self.assertEqual([RESET_INIT] * 2, self.fake.sent())

    def test_reboot_allowed(self, _sleep):
        switch = self._switch(empty_ack(), reply_packet(status=0x00))

        switch.reboot_to_bootloader()

        self.assertEqual([RESET_INIT, RESET_INIT, RESET_TO_BOOTLOADER], self.fake.sent())
        self.assertEqual([], self.fake.remaining)

    def test_reboot_allowed_old_firmware_without_status(self, _sleep):
        switch = self._switch(empty_ack(), reply_packet())

        switch.reboot_to_bootloader()

        self.assertEqual(RESET_TO_BOOTLOADER, self.fake.sent()[-1])

    def test_stale_replies_before_empty_ack_are_ignored(self, _sleep):
        switch = self._switch(reply_packet(status=0x01), reply_packet(status=0x01),
                              empty_ack(), reply_packet(status=0x00))

        switch.reboot_to_bootloader()

        self.assertEqual(RESET_TO_BOOTLOADER, self.fake.sent()[-1])

    def test_reply_up_to_date_after_more_requests_than_nrf_queue(self, _sleep):
        # No empty ack: the queue never drained, the 9th reply is from this request
        switch = self._switch(*([reply_packet(status=0x00)] * 8 + [reply_packet(status=0x01)]))

        with self.assertRaises(BootloaderRebootRefusedError):
            switch.reboot_to_bootloader()

        self.assertEqual([RESET_INIT] * 9, self.fake.sent())

    def test_last_reply_used_on_timeout(self, _sleep):
        switch = self._switch(reply_packet(status=0x00), reply_packet(status=0x01))

        with self.assertLogs('cflib.utils.power_switch', 'WARNING'):
            with self.assertRaises(BootloaderRebootRefusedError):
                switch.reboot_to_bootloader()

    def test_only_empty_acks_still_reboots(self, _sleep):
        # nRF51 firmware older than 2020.09 answers bootloader packets with an
        # empty ack, the reply can not be fetched: reset as before
        switch = self._switch(*([empty_ack()] * 5))

        with self.assertLogs('cflib.utils.power_switch', 'WARNING'):
            switch.reboot_to_bootloader()

        self.assertEqual(RESET_TO_BOOTLOADER, self.fake.sent()[-1])

    def test_no_ack_does_not_reboot(self, _sleep):
        switch = self._switch()

        with self.assertRaises(Exception) as ctx:
            switch.reboot_to_bootloader()

        self.assertNotIsInstance(ctx.exception, BootloaderRebootRefusedError)
        self.assertNotIn(RESET_TO_BOOTLOADER, self.fake.sent())

    def test_late_ack_is_drained_before_reset(self, _sleep):
        # A RESET_INIT ack arriving after its receive timed out must not be
        # taken as the ack of RESET
        late_ack = empty_ack()
        switch = self._switch(empty_ack(), reply_packet(status=0x00), late_ack, late_ack)

        switch.reboot_to_bootloader()

        self.assertEqual(RESET_TO_BOOTLOADER, self.fake.sent()[-1])
        self.assertEqual([], self.fake.remaining)

    def test_legacy_radio_reply_in_ack_payload(self, _sleep):
        radio = MagicMock()
        radio.send_packet.side_effect = [MagicMock(ack=True, data=(0xf3,)),
                                         MagicMock(ack=True, data=tuple([0xFF] + reply_data(status=0x01)))]
        switch = self._legacy_switch(radio)

        with self.assertRaises(BootloaderRebootRefusedError):
            switch.reboot_to_bootloader()

        sent = [c.args[0] for c in radio.send_packet.call_args_list]
        self.assertEqual([[0xf3, NRF51, 0xFF]] * 2, sent)
        radio.close.assert_called_once()

    def test_legacy_radio_refusal_seen_with_safelink_enabled(self, _sleep):
        nrf = FakeSafelinkNrf(status=0x01)
        switch = self._legacy_switch(nrf.radio)

        with self.assertRaises(BootloaderRebootRefusedError):
            switch.reboot_to_bootloader()

    def test_legacy_radio_allowed_with_safelink_enabled(self, _sleep):
        nrf = FakeSafelinkNrf(status=0x00)
        switch = self._legacy_switch(nrf.radio)

        switch.reboot_to_bootloader()

        self.assertEqual([0xf3, NRF51, 0xF0, 0x00], nrf.sent()[-1])

    def test_legacy_radio_stale_refused_replies_with_safelink_enabled(self, _sleep):
        nrf = FakeSafelinkNrf(status=0x00, stale=[0x01] * 7)
        switch = self._legacy_switch(nrf.radio)

        switch.reboot_to_bootloader()

        self.assertEqual([0xf3, NRF51, 0xF0, 0x00], nrf.sent()[-1])

    def test_legacy_radio_stale_allowed_replies_with_safelink_enabled(self, _sleep):
        nrf = FakeSafelinkNrf(status=0x01, stale=[0x00] * 3)
        switch = self._legacy_switch(nrf.radio)

        with self.assertRaises(BootloaderRebootRefusedError):
            switch.reboot_to_bootloader()

    def test_legacy_radio_only_empty_acks_still_reboots(self, _sleep):
        radio = MagicMock()
        radio.send_packet.return_value = MagicMock(ack=True, data=(0xf3,))
        switch = self._legacy_switch(radio)

        with self.assertLogs('cflib.utils.power_switch', 'WARNING'):
            switch.reboot_to_bootloader()

        self.assertEqual([0xf3, NRF51, 0xF0, 0x00], radio.send_packet.call_args_list[-1].args[0])

    def test_legacy_radio_no_ack_does_not_reboot(self, _sleep):
        radio = MagicMock()
        radio.send_packet.return_value = MagicMock(ack=False, data=())
        switch = self._legacy_switch(radio)

        with self.assertRaises(Exception):
            switch.reboot_to_bootloader()

        self.assertNotIn([0xf3, NRF51, 0xF0, 0x00], [c.args[0] for c in radio.send_packet.call_args_list])

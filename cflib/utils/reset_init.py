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
"""
Parsing of the reply to the RESET_INIT bootloader command.

RESET_INIT (0xFF) is sent before a RESET (0xF0) command to reboot the
Crazyflie, either to its firmware or to its bootloader. The reply carries the
radio address the bootloader will use and, from newer nRF51 firmware, a status
byte:

    [target_id][0xFF][6 address bytes][status]

Status bit 0 set means that rebooting to the bootloader over radio/BLE is
currently refused. This happens when the radio bootloader lock is active
(parameter 'system.radioBlLock' in the Crazyflie firmware) and no computer is
connected over USB, and also during the first seconds after the Crazyflie
has booted, before the lock state is known. Older firmware sends no status
byte, which means rebooting to the bootloader is allowed.
"""
from typing import NamedTuple
from typing import Optional

__author__ = 'Bitcraze AB'
__all__ = ['BootloaderRebootRefusedError', 'ResetInitReply', 'ResetInitReplyFilter', 'parse_reset_init_reply']

CMD_RESET_INIT = 0xFF

STATUS_BOOTLOADER_REFUSED = 0x01

# Size of the nRF51 radio TX queue, it holds at most NRF51_TXQ_LEN - 1 packets
NRF51_TXQ_LEN = 8


class BootloaderRebootRefusedError(Exception):
    """
    The Crazyflie refused to reboot to the bootloader over radio/BLE: the
    radio bootloader lock is active and it has to be connected to a computer
    over USB first.
    """

    def __init__(self, message=None):
        if message is None:
            message = ('Reboot to bootloader refused by the Crazyflie: connect it to a computer '
                       'over USB (radio bootloader lock) and try again.')
        super().__init__(message)


class ResetInitReply(NamedTuple):
    address: bytes
    """The address bytes, as sent by the Crazyflie (little endian, normally 6 bytes)"""
    status: Optional[int]
    """The status byte, None if the firmware does not send one"""

    @property
    def bootloader_refused(self) -> bool:
        """True if the Crazyflie refuses to reboot to the bootloader"""
        return self.status is not None and bool(self.status & STATUS_BOOTLOADER_REFUSED)


def parse_reset_init_reply(data, target_id: int) -> Optional[ResetInitReply]:
    """
    Parse the data of a RESET_INIT reply (CRTP port 15, channel 3, without
    the header byte).

    Return None if the data is not a RESET_INIT reply for target_id. Short
    replies are accepted, callers needing the address must check its length.
    """
    data = bytes(data)
    if len(data) < 2 or data[0] != target_id or data[1] != CMD_RESET_INIT:
        return None
    status = data[8] if len(data) >= 9 else None
    return ResetInitReply(address=data[2:8], status=status)


class ResetInitReplyFilter:
    """
    Pick a RESET_INIT reply that answers the current request.

    Each RESET_INIT queues a reply in the nRF51, which sends its queued
    packets in order, one per radio ack. Replies left by earlier requests come
    first and can carry an outdated status. A reply is up to date if:
    - an empty ack was received before it: the queue was empty, so the reply
      was queued after this request started, or
    - more RESET_INIT were sent than the nRF51 TX queue can hold: the nRF51
      answers each RESET_INIT with the next queued packet, so the outdated
      replies are gone.

    Feed every received ack with crtp_packet() or radio_ack(), and call
    request_sent() for every RESET_INIT sent.
    """

    def __init__(self, target_id: int):
        self._target_id = target_id
        self._queue_seen_empty = False
        self._requests = 0
        self.last = None
        """The last reply received, up to date or not"""

    def request_sent(self):
        self._requests += 1

    def crtp_packet(self, pk) -> Optional[ResetInitReply]:
        """
        Feed a CRTP packet received from a link. Both the Python radio driver
        and crazyflie-link-cpp pass up empty acks as packets without data.

        Return the reply if it is an up to date RESET_INIT reply, else None.
        """
        if len(pk.data) == 0:
            self._queue_seen_empty = True
            return None
        if pk.port != 15 or pk.channel != 3:
            return None
        return self._reply(parse_reset_init_reply(pk.data, self._target_id))

    def radio_ack(self, data) -> Optional[ResetInitReply]:
        """
        Feed the payload of a Crazyradio ack (CRTP header included).

        Return the reply if it is an up to date RESET_INIT reply, else None.
        """
        if data is None or len(data) <= 1:
            self._queue_seen_empty = True
            return None
        if (data[0] & 0xf3) != 0xf3:
            return None
        return self._reply(parse_reset_init_reply(data[1:], self._target_id))

    def _reply(self, reply):
        if reply is None:
            return None
        self.last = reply
        if self._queue_seen_empty or self._requests > NRF51_TXQ_LEN:
            return reply
        return None

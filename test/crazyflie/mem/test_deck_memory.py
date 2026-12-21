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
import hashlib
import struct
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from cflib.bootloader import Bootloader
from cflib.bootloader import FlashArtifact
from cflib.bootloader import Target
from cflib.crazyflie.mem.deck_memory import DeckMemory
from cflib.crazyflie.mem.deck_memory import DeckMemoryManager


class FakeDeckMemoryManager:
    """Answers deck memory reads and writes like the Crazyflie, synchronously"""

    def __init__(self, memory_content, status_sequence=None, hash_result_address=0x2000):
        self.memory_content = memory_content
        self.hash_result_address = hash_result_address
        self.fail_reads = False
        self.fail_writes = False
        self.reads = 0
        self.status_sequence = list(status_sequence or [DeckMemory.HASH_STATUS_DONE])
        self.writes = []
        self.hash_range = None
        self.started = False

    def _write(self, base_address, address, data, complete_cb, failed_cb, progress_cb):
        self.writes.append((base_address + address, bytes(data)))
        if self.fail_writes:
            failed_cb(address)
            return
        if address == DeckMemory.ADR_HASH_RANGE:
            self.hash_range = struct.unpack('<LL', data)
        if address == DeckMemory.ADR_COMMAND_BIT_FIELD and data[0] & DeckMemory.FLAG_COMMAND_SHA256:
            self.started = True
        complete_cb(address)

    def _read(self, base_address, address, length, read_complete_cb, read_failed_cb):
        assert base_address == self.hash_result_address
        self.reads += 1
        if self.fail_reads:
            read_failed_cb(address)
            return
        status = DeckMemory.HASH_STATUS_IDLE
        if self.started:
            status = self.status_sequence[0]
            if len(self.status_sequence) > 1:
                self.status_sequence.pop(0)
        hash_address, hash_length = self.hash_range or (0, 0)
        digest = bytes(32)
        if status == DeckMemory.HASH_STATUS_DONE:
            digest = hashlib.sha256(self.memory_content[hash_address:hash_address + hash_length]).digest()
        result = struct.pack('<B3xLL32s', status, hash_address, hash_length, digest)
        read_complete_cb(address, result[address:address + length])


def make_deck(manager, supports_sha256=True):
    deck = DeckMemory(manager, 0x1000, 0x2000)
    deck._bit_field1 = DeckMemory.MASK_IS_VALID | DeckMemory.MASK_IS_STARTED
    deck._bit_field2 = DeckMemory.MASK_SUPPORTS_SHA256 if supports_sha256 else 0
    deck.name = 'test:deck'
    return deck


class TestDeckMemorySha256(unittest.TestCase):
    def setUp(self):
        self.content = bytes(range(256)) * 40

    def test_parse_supports_sha256(self):
        # Fixture
        deck = DeckMemory(None, 0x1000, 0x2000)
        name = b'bcCam:qcc'.ljust(18, b'\0')
        data = struct.pack('<BBLLL18s', DeckMemory.MASK_IS_VALID, 0x07, 0, 0, 0x10000000, name)

        # Test
        deck._parse(data)

        # Assert
        self.assertTrue(deck.supports_sha256)
        self.assertEqual('bcCam:qcc', deck.name)

    def test_parse_old_firmware_does_not_support_sha256(self):
        # Fixture
        deck = DeckMemory(None, 0x1000, 0x2000)
        data = struct.pack('<BBLLL18s', DeckMemory.MASK_IS_VALID, 0x03, 0, 0, 0x10000000, b'bcAI:esp')

        # Test
        deck._parse(data)

        # Assert
        self.assertFalse(deck.supports_sha256)

    def test_sha256_returns_hash_of_range(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content)
        deck = make_deck(manager)

        # Test
        actual = deck.sha256(100, 5000)

        # Assert
        self.assertEqual(hashlib.sha256(self.content[100:5100]).digest(), actual)

    def test_sha256_writes_range_before_command(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content)
        deck = make_deck(manager)

        # Test
        deck.sha256(0x10, 0x20)

        # Assert
        self.assertEqual([
            (0x1000 + 8, struct.pack('<LL', 0x10, 0x20)),
            (0x1000 + 4, bytes([DeckMemory.FLAG_COMMAND_SHA256])),
        ], manager.writes)

    def test_sha256_waits_while_busy(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content, [DeckMemory.HASH_STATUS_BUSY] * 3 +
                                        [DeckMemory.HASH_STATUS_DONE])
        deck = make_deck(manager)
        deck.SHA256_POLL_INTERVAL = 0

        # Test
        actual = deck.sha256(0, 1000)

        # Assert
        self.assertEqual(hashlib.sha256(self.content[:1000]).digest(), actual)

    def test_sha256_returns_none_when_failed(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content, [DeckMemory.HASH_STATUS_FAILED])
        deck = make_deck(manager)

        # Test
        actual = deck.sha256(0, 1000)

        # Assert
        self.assertIsNone(actual)

    def test_sha256_returns_none_on_timeout(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content, [DeckMemory.HASH_STATUS_BUSY])
        deck = make_deck(manager)
        deck.SHA256_POLL_INTERVAL = 0

        # Test
        actual = deck.sha256(0, 1000, timeout=0.01)

        # Assert
        self.assertIsNone(actual)

    def test_sha256_returns_none_when_result_is_for_another_range(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content)
        deck = make_deck(manager)
        original_read = manager._read

        def read_other_range(base_address, address, length, read_complete_cb, read_failed_cb):
            manager.hash_range = (0, 10)
            original_read(base_address, address, length, read_complete_cb, read_failed_cb)
        manager._read = read_other_range

        # Test
        actual = deck.sha256(0, 1000)

        # Assert
        self.assertIsNone(actual)

    def test_sha256_returns_none_when_read_fails(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content)
        manager.fail_reads = True
        deck = make_deck(manager)

        # Test
        actual = deck.sha256(0, 1000)

        # Assert
        self.assertIsNone(actual)

    def test_sha256_returns_none_when_write_fails(self):
        # Fixture
        manager = FakeDeckMemoryManager(self.content)
        manager.fail_writes = True
        deck = make_deck(manager)

        # Test
        actual = deck.sha256(0, 1000)

        # Assert
        self.assertIsNone(actual)
        self.assertEqual(1, len(manager.writes))
        self.assertEqual(0, manager.reads)

    def test_info_section_gives_each_memory_its_hash_result_address(self):
        # Fixture
        manager = DeckMemoryManager(0, 0, 0, None)
        data = bytearray(DeckMemoryManager.SIZE_OF_INFO_SECTION)
        data[0] = DeckMemoryManager.SUPPORTED_VERSION
        info = struct.pack('<BBLLL18s', DeckMemory.MASK_IS_VALID, DeckMemory.MASK_SUPPORTS_SHA256, 0, 0,
                           0x40000000, b'bcCam:qcc')
        start = DeckMemoryManager.SIZE_OF_VERSION + 3 * DeckMemoryManager.SIZE_OF_DECK_MEM_INFO
        data[start:start + len(info)] = info

        # Test
        actual = manager._parse_info_section(bytes(data))

        # Assert
        self.assertEqual([3], list(actual.keys()))
        self.assertTrue(actual[3].supports_sha256)
        self.assertEqual(0x20C0, actual[3]._hash_result_address)
        self.assertEqual(0x1060, actual[3]._command_base_address)

    def test_no_sha256_support_without_hash_result_address(self):
        # Fixture
        deck = DeckMemory(None, 0x1000)
        deck._bit_field2 = DeckMemory.MASK_SUPPORTS_SHA256

        # Test
        # Assert
        self.assertFalse(deck.supports_sha256)

    def test_sha256_not_supported(self):
        # Fixture
        deck = make_deck(FakeDeckMemoryManager(self.content), supports_sha256=False)

        # Test
        # Assert
        with self.assertRaises(Exception):
            deck.sha256(0, 1000)


class TestBootloaderDeckHasFirmware(unittest.TestCase):
    def setUp(self):
        self.firmware = bytes(range(256)) * 40
        self.bootloader = Bootloader()

    def test_same_firmware(self):
        # Fixture
        deck = make_deck(FakeDeckMemoryManager(self.firmware + b'\xff' * 100))

        # Test
        # Assert
        self.assertTrue(self.bootloader._deck_has_firmware(deck, self.firmware))

    def test_firmware_differs_in_the_middle(self):
        # Fixture
        on_deck = bytearray(self.firmware)
        on_deck[len(on_deck) // 2] ^= 0x01
        deck = make_deck(FakeDeckMemoryManager(bytes(on_deck)))

        # Test
        # Assert
        self.assertFalse(self.bootloader._deck_has_firmware(deck, self.firmware))

    def test_partially_flashed_firmware(self):
        # Fixture
        on_deck = self.firmware[:len(self.firmware) // 2] + b'\xff' * (len(self.firmware) // 2)
        deck = make_deck(FakeDeckMemoryManager(on_deck))

        # Test
        # Assert
        self.assertFalse(self.bootloader._deck_has_firmware(deck, self.firmware))

    def test_deck_without_sha256_support(self):
        # Fixture
        deck = make_deck(FakeDeckMemoryManager(self.firmware), supports_sha256=False)

        # Test
        # Assert
        self.assertFalse(self.bootloader._deck_has_firmware(deck, self.firmware))

    def test_deck_failing_to_compute_sha256(self):
        # Fixture
        deck = make_deck(FakeDeckMemoryManager(self.firmware, [DeckMemory.HASH_STATUS_FAILED]))

        # Test
        # Assert
        self.assertFalse(self.bootloader._deck_has_firmware(deck, self.firmware))

    def test_deck_raising_while_computing_sha256(self):
        # Fixture
        deck = MagicMock()
        deck.supports_sha256 = True
        deck.sha256.side_effect = Exception('Deck not ready')

        # Test
        # Assert
        self.assertFalse(self.bootloader._deck_has_firmware(deck, self.firmware))


def make_flash_deck(name, deck_hash, supports_reset_to_fw=True):
    deck = MagicMock()
    deck.name = name
    deck.is_started = True
    deck.supports_fw_upgrade = True
    deck.supports_reset_to_bootloader = True
    deck.is_bootloader_active = True
    deck.supports_reset_to_fw = supports_reset_to_fw
    deck.supports_sha256 = True
    deck.sha256.return_value = deck_hash
    deck.write_sync.return_value = True
    return deck


class TestBootloaderFlashDeckIncrementally(unittest.TestCase):
    def setUp(self):
        self.firmware = bytes(range(256)) * 40
        self.digest = hashlib.sha256(self.firmware).digest()
        self.other_firmware = b'other' * 100

        self.bootloader = Bootloader('radio://0/80/2M')
        self.bootloader.progress_cb = MagicMock()

        patcher = patch('cflib.bootloader.SyncCrazyflie')
        self.addCleanup(patcher.stop)
        sync_crazyflie = patcher.start()
        scf = sync_crazyflie.return_value.__enter__.return_value
        scf.cf.mem.get_mems.return_value = [MagicMock()]

        patcher = patch('cflib.bootloader.deck_memory.SyncDeckMemoryManager')
        self.addCleanup(patcher.stop)
        self.manager = patcher.start().return_value

    def artifact(self, name, content):
        return FlashArtifact(content, Target('deck', name, 'fw', [], []), '1.0.0')

    def flash(self, decks, artifacts):
        self.manager.query_decks.return_value = decks
        with patch('cflib.bootloader.time.sleep'):
            return self.bootloader._flash_deck_incrementally(artifacts, [], 0)

    def test_deck_with_same_firmware_is_skipped(self):
        # Fixture
        deck = make_flash_deck('a:x', self.digest)

        # Test
        actual = self.flash({0: deck}, [self.artifact('a:x', self.firmware)])

        # Assert
        self.assertEqual(-1, actual)
        deck.sha256.assert_called_once_with(0, len(self.firmware))
        deck.write_sync.assert_not_called()
        deck.set_fw_new_flash_size.assert_not_called()
        deck.reset_to_fw.assert_called_once()

    def test_deck_with_other_firmware_is_flashed(self):
        # Fixture
        deck = make_flash_deck('a:x', hashlib.sha256(self.other_firmware).digest())

        # Test
        actual = self.flash({0: deck}, [self.artifact('a:x', self.firmware)])

        # Assert
        self.assertEqual(1, actual)
        deck.set_fw_new_flash_size.assert_called_once_with(len(self.firmware))
        deck.write_sync.assert_called_once()

    def test_deck_failing_to_hash_is_flashed(self):
        # Fixture
        deck = make_flash_deck('a:x', None)

        # Test
        actual = self.flash({0: deck}, [self.artifact('a:x', self.firmware)])

        # Assert
        self.assertEqual(1, actual)
        deck.write_sync.assert_called_once()

    def test_next_deck_is_flashed_after_a_skipped_deck(self):
        # Fixture
        skipped = make_flash_deck('a:x', self.digest)
        flashed = make_flash_deck('b:y', None)

        # Test
        actual = self.flash({0: skipped, 2: flashed},
                            [self.artifact('a:x', self.firmware), self.artifact('b:y', self.other_firmware)])

        # Assert
        self.assertEqual(3, actual)
        skipped.write_sync.assert_not_called()
        flashed.write_sync.assert_called_once()

    def test_skipped_deck_without_reset_to_fw_restarts_the_crazyflie(self):
        # Fixture
        deck = make_flash_deck('a:x', self.digest, supports_reset_to_fw=False)

        # Test
        actual = self.flash({0: deck}, [self.artifact('a:x', self.firmware)])

        # Assert
        self.assertEqual(1, actual)
        deck.write_sync.assert_not_called()

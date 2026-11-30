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
Set a few WiFi Camera Deck settings with cf.camera, then show its video in an OpenCV window.

The settings go through the Crazyflie, over the radio or USB. The video does
not: the WiFi Camera Deck sends it over WiFi straight to this computer, so this
computer must be on the same WiFi network as the deck.

Set DECK_ADDRESS and the settings below, then run it. OpenCV is not a cflib
dependency, so install it on your venv or run:

    uv run --with opencv-python examples/wifi_camera/wifi_camera_stream.py

Press q or Esc in the window to quit.
"""
import socket
import struct
import threading
import time
from collections import deque

import cv2
import numpy as np

import cflib.crtp
from cflib.crazyflie import Crazyflie
from cflib.crazyflie.apiservice import ApiserviceError
from cflib.crazyflie.camera import Camera
from cflib.crazyflie.camera import CameraFraming
from cflib.crazyflie.camera import Factor
from cflib.crazyflie.camera import Rect
from cflib.crazyflie.syncCrazyflie import SyncCrazyflie
from cflib.utils import uri_helper

uri = uri_helper.uri_from_env(default='radio://0/80/2M/E7E7E7E7E7')

# The deck's IP address, or its mDNS name bccam-XXXXXX.local
DECK_ADDRESS = 'bccam-XXXXXX.local'

# Settings applied before the video starts. None leaves a setting as it is on the deck.
#
# FRAMING is the part of the view and the size of the picture. The crop size must be a
# multiple of 16x8 pixels times skip, binning and scale. Some that work:
#   CameraFraming(Rect(0, 0, 1280, 720))                        1280x720, the whole view
#   CameraFraming(Rect(0, 0, 1280, 720), scale=Factor(2, 2))    640x360, the whole view
#   CameraFraming(Rect(0, 8, 1280, 704), skip=Factor(4, 4))     320x176, the whole view
#   CameraFraming(Rect(320, 120, 640, 480))                     640x480, only the middle

FRAMING: CameraFraming | None = CameraFraming(Rect(0, 0, 1280, 720), scale=Factor(2, 2))
COLOR: bool | None = True               # False for grayscale
AUTO_EXPOSURE: bool | None = None       # True or False
EXPOSURE_US: int | None = None          # A manual exposure in microseconds. Turns auto exposure off.
MAX_FRAME_RATE: int | None = None       # A ceiling on the frame rate, in frames per second

STREAM_PORT = 5005
# Each UDP packet starts with the frame number, the packet index and the packet count of the frame
HEADER = struct.Struct('<III')
JPEG_END = b'\xff\xd9'
# Register again when nothing arrived for this long, for example after the deck restarted
REGISTER_AGAIN_AFTER = 2.0

WINDOW = 'WiFi Camera Deck'


class StreamReceiver:
    """Receives the JPEG frames of the WiFi Camera Deck over UDP"""

    def __init__(self, deck_address):
        self._deck = (socket.gethostbyname(deck_address), STREAM_PORT)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # A large frame is many packets: give them room while a frame is shown
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        self._sock.bind(('', 0))
        self._sock.settimeout(0.1)
        self._frame_number = None
        self._parts = []
        self._missing = 0
        self._last_packet = 0.0

    def register(self):
        """Ask the deck to stream to this socket. Any packet does: the deck streams to its sender."""
        self._sock.sendto(b'\x00', self._deck)
        self._last_packet = time.monotonic()

    def close(self):
        self._sock.close()

    def next_frame(self):
        """Wait up to 0.1 s for the next whole frame. Returns its JPEG bytes, or None."""
        while True:
            try:
                packet, sender = self._sock.recvfrom(2048)
            except socket.timeout:
                if time.monotonic() - self._last_packet > REGISTER_AGAIN_AFTER:
                    self.register()
                return None
            if sender[0] != self._deck[0] or len(packet) < HEADER.size:
                continue
            self._last_packet = time.monotonic()

            number, index, count = HEADER.unpack_from(packet)
            if number != self._frame_number:
                # A new frame: whatever is missing of the previous one was lost
                self._frame_number = number
                self._parts = [None] * count
                self._missing = count
            if index >= len(self._parts) or self._parts[index] is not None:
                continue
            self._parts[index] = packet[HEADER.size:]
            self._missing -= 1

            if self._missing == 0:
                self._frame_number = None
                data = b''.join(self._parts)
                # The last packet is padded with zeros: cut them off after the end of the JPEG
                end = data.rfind(JPEG_END)
                return data[:end + len(JPEG_END)] if end >= 0 else data


class FrameRatePoller(threading.Thread):
    """Reads the sensor's frame rate with cf.camera once per second"""

    def __init__(self, camera: Camera):
        super().__init__(daemon=True)
        self._camera = camera
        self._stopping = threading.Event()
        self.fps = None

    def run(self):
        while not self._stopping.is_set():
            try:
                self.fps = self._camera.frame_rate.get()
            except ApiserviceError:
                self.fps = None
            self._stopping.wait(1.0)

    def stop(self):
        self._stopping.set()
        self.join()


def apply_settings(camera: Camera):
    if FRAMING is not None:
        camera.framing.set(FRAMING)
    if COLOR is not None:
        camera.color.set(COLOR)
    if EXPOSURE_US is not None:
        # A manual exposure needs auto exposure off
        camera.auto_exposure.set(False)
        camera.exposure.set(EXPOSURE_US)
    elif AUTO_EXPOSURE is not None:
        camera.auto_exposure.set(AUTO_EXPOSURE)
    if MAX_FRAME_RATE is not None:
        camera.max_frame_rate.set(MAX_FRAME_RATE)


def show_stream(receiver: StreamReceiver, poller: FrameRatePoller):
    cv2.namedWindow(WINDOW, cv2.WINDOW_NORMAL | cv2.WINDOW_KEEPRATIO)
    received = deque()
    shown = False
    receiver.register()

    while True:
        jpeg = receiver.next_frame()
        if jpeg is not None:
            image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if image is not None:
                now = time.monotonic()
                received.append(now)
                while received[0] < now - 1.0:
                    received.popleft()
                height, width = image.shape[:2]
                text = '{}x{} | sensor {} fps | received {} fps'.format(
                    width, height, poller.fps if poller.fps is not None else '?', len(received))
                cv2.putText(image, text, (6, 16), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1, cv2.LINE_AA)
                cv2.imshow(WINDOW, image)
                shown = True

        key = cv2.waitKey(1) & 0xFF
        if key in (ord('q'), 27):
            break
        if shown and cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) < 1:
            break  # the window was closed

    cv2.destroyAllWindows()


def main():
    cflib.crtp.init_drivers()
    receiver = StreamReceiver(DECK_ADDRESS)

    with SyncCrazyflie(uri, cf=Crazyflie(rw_cache='./cache')) as scf:
        camera = scf.cf.camera
        if not camera.is_ready():
            print('No WiFi Camera Deck, or it is not ready yet')
            return

        apply_settings(camera)
        for name, value in camera.read_all().items():
            print('{}: {}'.format(name, value))

        poller = FrameRatePoller(camera)
        poller.start()
        try:
            show_stream(receiver, poller)
        finally:
            poller.stop()
            receiver.close()


if __name__ == '__main__':
    main()

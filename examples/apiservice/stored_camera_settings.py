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
Store WiFi Camera Deck settings in the Crazyflie, so that they are applied again
each time the deck comes up, then run them now and read them back.

    python3 stored_camera_settings.py
        stores camera.auto_exposure = False and camera.exposure = 10000 (u32,
        in microseconds: 10 ms) as the script "fixed_exposure" of deck:bcCam
    python3 stored_camera_settings.py --name my_settings --exposure 20000
    python3 stored_camera_settings.py --delete
        deletes the script

The URI comes from --uri, or the CFLIB_URI environment variable.
"""
import argparse
import logging

import cflib.crtp
from cflib.crazyflie import Crazyflie
from cflib.crazyflie.apiservice import ApiserviceError
from cflib.crazyflie.apiservice import ValueType
from cflib.crazyflie.apiservice_storage import stored
from cflib.crazyflie.syncCrazyflie import SyncCrazyflie
from cflib.utils import uri_helper

# Only output errors from the logging framework
logging.basicConfig(level=logging.ERROR)


def store_and_run(apiservice, name, exposure):
    camera = apiservice.endpoint('deck:bcCam')

    # The calls on script are the script. Nothing is sent until the commit,
    # which replaces any earlier version stored under that name.
    script = stored(camera, name)
    script.set('camera.auto_exposure', False)
    script.set('camera.exposure', exposure, ValueType.U32)  # in microseconds

    # Write it to the Crazyflie, which runs it each time the deck comes up,
    # and run it now too.
    results = script.commit_and_run()
    print('Run:')
    print(results)
    if not results.ok:
        print('Some steps failed')


def show_store(storage):
    print(f'Stored scripts ({storage.free()} bytes free):')
    for info in storage.scripts():
        print(f'  {info}')
        for step in storage.read(info.target, info.name):
            print(f'    {step}')


def main():
    parser = argparse.ArgumentParser(description='Store WiFi Camera Deck settings in the Crazyflie.')
    parser.add_argument('--uri', default=uri_helper.uri_from_env(default='radio://0/80/2M/E7E7E7E7E7'),
                        help='Crazyflie URI (default: CFLIB_URI or radio://0/80/2M/E7E7E7E7E7)')
    parser.add_argument('--name', default='fixed_exposure',
                        help='script name: a-z, 0-9, _ and ., at most 31 characters (default: fixed_exposure)')
    parser.add_argument('--exposure', type=int, default=10000,
                        help='exposure time to store, in microseconds, 0 to 800000 (default: 10000, 10 ms)')
    parser.add_argument('--delete', action='store_true', help='delete the script instead')
    args = parser.parse_args()

    cflib.crtp.init_drivers()

    with SyncCrazyflie(args.uri, cf=Crazyflie(rw_cache='./cache')) as scf:
        apiservice = scf.cf.apiservice
        try:
            if args.delete:
                apiservice.storage.delete('deck:bcCam', args.name)
                print(f'Deleted deck:bcCam/{args.name}')
            else:
                store_and_run(apiservice, args.name, args.exposure)
            show_store(apiservice.storage)
        except (ApiserviceError, ValueError, TypeError) as e:
            print(f'{type(e).__name__}: {e}')


if __name__ == '__main__':
    main()

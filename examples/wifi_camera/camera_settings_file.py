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
Export, import and store the WiFi Camera Deck settings, as the Crazyflie client does.

    python3 camera_settings_file.py export settings.yaml
    python3 camera_settings_file.py import settings.yaml
    python3 camera_settings_file.py store
    python3 camera_settings_file.py store settings.yaml
    python3 camera_settings_file.py show
    python3 camera_settings_file.py unstore

export writes the settings the deck has now to a YAML file. import sets the
settings of a file on the deck, without storing them: they last until the
deck restarts. store keeps settings in the Crazyflie, which sets them each
time the deck comes up: the ones the deck has now, or those of a file. show
lists the scripts stored in the Crazyflie, and unstore deletes the stored
camera settings.

A file names the version of the camera contract it was written for, and is
only imported to a deck with a matching version. Storing needs a Crazyflie
firmware with bitcraze.storage 0.3.

The URI comes from --uri, or the CFLIB_URI environment variable.
"""
import argparse

import cflib.crtp
from cflib.crazyflie import Crazyflie
from cflib.crazyflie.camera import CameraSettingsFileError
from cflib.crazyflie.syncCrazyflie import SyncCrazyflie
from cflib.utils import uri_helper


def export_settings(camera, file_name):
    with open(file_name, 'w') as file:
        values = camera.export_settings(file)
    print('Wrote {} settings to {}'.format(len(values), file_name))


def import_settings(camera, file_name):
    with open(file_name) as file:
        errors = camera.import_settings(file)
    for name, error in errors.items():
        print('Could not set {}: {}'.format(name, error))
    print('Imported {}{}. The settings are not stored: they last until the deck restarts.'.format(
        file_name, ' with {} errors'.format(len(errors)) if errors else ''))


def store_settings(camera, file_name):
    if file_name is None:
        values = None
        print('Storing the settings the deck has now...')
    else:
        with open(file_name) as file:
            values = camera.read_settings_file(file)
        print('Storing the settings of {}...'.format(file_name))

    result = camera.store_settings(values)

    for script in result.removed:
        print('Removed {}, which set camera settings too'.format(script))
    for script in result.overlapping:
        print('Kept {}: it sets camera settings and others. Its camera settings are replaced by the stored '
              'ones when the deck comes up.'.format(script))
    print('Stored. The Crazyflie sets them each time the deck comes up.')
    if file_name is not None:
        print('They apply at the next start of the deck; import the file to use them now.')


def show_scripts(storage):
    scripts = storage.scripts()
    for script in scripts:
        print(script)
    if not scripts:
        print('No stored scripts')


def unstore_settings(camera):
    removed = camera.unstore_settings()
    for script in removed:
        print('Removed {}'.format(script))
    if not removed:
        print('No stored camera settings')


def main():
    parser = argparse.ArgumentParser(description='Export, import and store the WiFi Camera Deck settings.')
    parser.add_argument('--uri', default=uri_helper.uri_from_env(default='radio://0/80/2M/E7E7E7E7E7'),
                        help='Crazyflie URI (default: CFLIB_URI or radio://0/80/2M/E7E7E7E7E7)')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('export', help='write the settings of the deck to a file').add_argument('file')
    commands.add_parser('import', help='set the settings of a file on the deck, without storing them'
                        ).add_argument('file')
    commands.add_parser('store', help='store the settings of the deck, or of a file, in the Crazyflie'
                        ).add_argument('file', nargs='?')
    commands.add_parser('show', help='list the scripts stored in the Crazyflie')
    commands.add_parser('unstore', help='delete the camera settings stored in the Crazyflie')
    args = parser.parse_args()

    cflib.crtp.init_drivers()
    with SyncCrazyflie(args.uri, cf=Crazyflie(rw_cache='./cache')) as scf:
        camera = scf.cf.camera
        try:
            if args.command == 'export':
                export_settings(camera, args.file)
            elif args.command == 'import':
                import_settings(camera, args.file)
            elif args.command == 'store':
                store_settings(camera, args.file)
            elif args.command == 'show':
                show_scripts(scf.cf.apiservice.storage)
            elif args.command == 'unstore':
                unstore_settings(camera)
        except CameraSettingsFileError as e:
            print('Bad settings file: {}'.format(e))


if __name__ == '__main__':
    main()

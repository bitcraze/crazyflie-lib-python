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
Export, import and store the WiFi Camera Deck settings with cf.camera.

    python3 camera_settings_file.py export settings.yaml
    python3 camera_settings_file.py import settings.yaml
    python3 camera_settings_file.py store
    python3 camera_settings_file.py store settings.yaml
    python3 camera_settings_file.py show
    python3 camera_settings_file.py unstore
    python3 camera_settings_file.py unstore-all

export writes the settings the deck has now to a YAML file. import sets the
settings of a file on the deck, without storing them: they last until the
deck restarts. store keeps the settings the deck has now in the Crazyflie,
which sets them each time the deck comes up; with a file, it imports the file
first. show lists the scripts stored in the Crazyflie. unstore deletes the
settings that store stored, and unstore-all every stored script that sets only
camera settings, such as values stored for this deck only.

A file names the version of the camera contract it was written for, and is
only imported to a deck with a matching version. Storing needs a Crazyflie
firmware with storage 0.3.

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
    if file_name is not None:
        import_settings(camera, file_name)
    result = camera.store_settings()
    print('Stored {} settings. The Crazyflie sets them each time the deck comes up.'.format(len(result.values)))
    if result.overridden is None:
        print('Could not list the stored scripts that override them')
        return
    for name, scripts in result.overridden.items():
        print('{} is set again after them by {}'.format(name, ', '.join(str(script) for script in scripts)))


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


def unstore_all_settings(camera):
    result = camera.unstore_all_settings()
    for script in result.removed:
        print('Removed {}'.format(script))
    for script in result.kept:
        print('Kept {}: it sets camera settings and others'.format(script))
    if not result.removed:
        print('No script with only camera settings')


def main():
    parser = argparse.ArgumentParser(description='Export, import and store the WiFi Camera Deck settings.')
    parser.add_argument('--uri', default=uri_helper.uri_from_env(default='radio://0/80/2M/E7E7E7E7E7'),
                        help='Crazyflie URI (default: CFLIB_URI or radio://0/80/2M/E7E7E7E7E7)')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('export', help='write the settings of the deck to a file').add_argument('file')
    commands.add_parser('import', help='set the settings of a file on the deck, without storing them'
                        ).add_argument('file')
    commands.add_parser('store', help='store the settings of the deck in the Crazyflie, after importing a file'
                        ).add_argument('file', nargs='?')
    commands.add_parser('show', help='list the scripts stored in the Crazyflie')
    commands.add_parser('unstore', help='delete the camera settings that store stored')
    commands.add_parser('unstore-all', help='delete every stored script that sets only camera settings')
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
            elif args.command == 'unstore-all':
                unstore_all_settings(camera)
        except CameraSettingsFileError as e:
            print('Bad settings file: {}'.format(e))


if __name__ == '__main__':
    main()

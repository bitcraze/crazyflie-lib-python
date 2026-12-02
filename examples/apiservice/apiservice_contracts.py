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
List the contracts (Schema Modules) the API Service endpoints serve, and use one.

    python3 apiservice_contracts.py
        prints every Schema Module of every endpoint
    python3 apiservice_contracts.py bitcraze.wifi@0.1 state
        finds the endpoint and namespace that serve the contract, and reads
        a path relative to that namespace
    python3 apiservice_contracts.py bitcraze.wifi@0.1 ap_channel 6
        writes a path
    python3 apiservice_contracts.py bitcraze.wifi@0.1 connect --cmd
        runs a command

A trusted-write contract, such as bitcraze.wifi, is marked in the list: its
writes and commands work over USB only, and raise TrustedLinkRequiredError
over the radio.

The URI comes from --uri, or the CFLIB_URI environment variable.
"""
import argparse
import logging

from apiservice_endpoints import parse_value

import cflib.crtp
from cflib.crazyflie import Crazyflie
from cflib.crazyflie.apiservice import ApiserviceError
from cflib.crazyflie.apiservice import ContractNotFoundError
from cflib.crazyflie.apiservice import TrustedLinkRequiredError
from cflib.crazyflie.apiservice import ValueType
from cflib.crazyflie.syncCrazyflie import SyncCrazyflie
from cflib.utils import uri_helper

# Only output errors from the logging framework
logging.basicConfig(level=logging.ERROR)


def print_contracts(apiservice):
    bindings = apiservice.contracts()
    if not bindings:
        print('No endpoint lists a Schema Module')
    for b in bindings:
        major, minor = b.version
        trusted = '  trusted-write' if b.trusted_write else ''
        print(f'  {b.endpoint.path:20}  {b.namespace:12}  {b.contract_id}@{major}.{minor}{trusted}')


def use_contract(apiservice, contract, path, text, type_name, is_cmd):
    binding = apiservice.contract(contract)
    full_path = f'{binding.endpoint.path} {binding.path(path)}'
    if is_cmd:
        if text is None:
            result = binding.cmd(path)
        else:
            arg_type = ValueType[type_name.upper()]
            result = binding.cmd(path, parse_value(text, arg_type), arg_type)
        print(f'{full_path}() -> {result!r}')
        return
    if text is not None:
        value_type = ValueType[type_name.upper()] if type_name else binding.get_typed(path).type
        binding.set(path, parse_value(text, value_type), value_type)
    print(f'{full_path} = {binding.get(path)!r}')


def main():
    parser = argparse.ArgumentParser(description='List the API Service contracts, and use one.')
    parser.add_argument('--uri', default=uri_helper.uri_from_env(default='radio://0/80/2M/E7E7E7E7E7'),
                        help='Crazyflie URI (default: CFLIB_URI or radio://0/80/2M/E7E7E7E7E7)')
    parser.add_argument('--type', dest='type_name', choices=[t.name.lower() for t in ValueType],
                        help='wire type of the value to write or of the command argument')
    parser.add_argument('--cmd', action='store_true', help='run PATH as a command, with VALUE as its argument')
    parser.add_argument('contract', nargs='?', help='contract, for example bitcraze.wifi@0.1')
    parser.add_argument('path', nargs='?', help='path relative to the contract namespace, for example state')
    parser.add_argument('value', nargs='?', help='value to write, or command argument')
    args = parser.parse_args()

    if args.contract is not None and args.path is None:
        parser.error('give a path relative to the contract namespace')
    if args.cmd and args.value is not None and args.type_name is None:
        parser.error('a command argument needs --type')

    cflib.crtp.init_drivers()

    with SyncCrazyflie(args.uri, cf=Crazyflie(rw_cache='./cache')) as scf:
        apiservice = scf.cf.apiservice
        try:
            if args.contract is None:
                print_contracts(apiservice)
            else:
                use_contract(apiservice, args.contract, args.path, args.value, args.type_name, args.cmd)
        except TrustedLinkRequiredError as e:
            print(f'{e} (bitcraze.api error ACCESS_DENIED)')
        except ContractNotFoundError as e:
            print(e)
            for endpoint, error in e.skipped:
                print(f'  skipped {endpoint.path}: {error}')
        except (ApiserviceError, ValueError, TypeError) as e:
            print(f'{type(e).__name__}: {e}')


if __name__ == '__main__':
    main()

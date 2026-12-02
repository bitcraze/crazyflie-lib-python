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
API storage (cf.apiservice.storage): scripts of SET and CMD steps that the
Crazyflie keeps in its EEPROM and replays to an endpoint each time that
endpoint comes up, for example the Camera Deck settings after a power cycle.

The store is the endpoint cf:stm32 (contract bitcraze.storage). A script is
recorded on the client with stored(), then written in one go:

    cam = scf.cf.apiservice.endpoint('deck:bcCam')
    script = stored(cam, 'my_settings')
    script.set('camera.auto_exposure', False)
    script.set('camera.exposure', 10000, ValueType.U32)  # 10 ms, in microseconds
    print(script.commit_and_run())

The code between stored() and commit() is the script: the steps are kept in
the order they are recorded, and a commit replaces the whole script. Used as
a context manager, stored() commits when the block ends and writes nothing
if the block raises.
"""
import time
import zlib
from typing import List
from typing import NamedTuple
from typing import Union

from .apiservice import ApiserviceDisconnectedError
from .apiservice import ApiserviceEndpoint
from .apiservice import ApiserviceError
from .apiservice import ApiserviceErrorCode
from .apiservice import ApiserviceTimeoutError
from .apiservice import CrazyflieApiserviceError
from .apiservice import EndpointError
from .apiservice import FirmwareErrno
from .apiservice import MessageTooLargeError
from .apiservice import UnexpectedResponseError
from .apiservice_codec import build_cmd
from .apiservice_codec import build_set
from .apiservice_codec import check_script_name
from .apiservice_codec import check_step_path
from .apiservice_codec import ContractTarget
from .apiservice_codec import decode_read
from .apiservice_codec import decode_results
from .apiservice_codec import decode_schema_modules
from .apiservice_codec import decode_script_list
from .apiservice_codec import decode_step
from .apiservice_codec import encode_script_id
from .apiservice_codec import encode_step
from .apiservice_codec import NO_ARG
from .apiservice_codec import script_id_of
from .apiservice_codec import Step
from .apiservice_codec import STEP_SECRET
from .apiservice_codec import STORE_ENDPOINT_PATH
from .apiservice_codec import ValueType

__author__ = 'Bitcraze AB'
__all__ = ['stored', 'path_script_name', 'Storage', 'StoredScript', 'Step', 'ContractTarget', 'ScriptInfo',
           'StepResult', 'ScriptResults', 'RunResults', 'ScriptNotFoundError', 'TargetOfflineError',
           'StoreFullError', 'StoreVersionError', 'SettingNotStoredError', 'SettingStoreUnknownError',
           'STORE_ENDPOINT', 'STORE_CONTRACT', 'STORE_NAMESPACE', 'STORE_MAJOR', 'DEFAULT_STORE_TIMEOUT',
           'DEFAULT_RUN_TIMEOUT', 'NO_ENDPOINT']

# The endpoint that serves the store, the contract and the namespace it is
# served under, and the major version of it that this library speaks. A newer
# minor version is accepted.
STORE_ENDPOINT = STORE_ENDPOINT_PATH
STORE_CONTRACT = 'bitcraze.storage'
STORE_NAMESPACE = 'storage'
STORE_MAJOR = 0

# The timeouts below cover the typical case, not the worst one: a client
# timeout loses nothing, since the request is still served by the Crazyflie
# (a timeout does not cancel a queued request), and results() and read() give
# its outcome afterwards.
#
# Each step of a run is a round trip to its endpoint, tens of ms normally. A
# step answered busy is sent again unchanged every 100 ms, and never later
# than 3 s after its first send, so a busy step adds up to about 3 s: one
# answered busy throughout fails after about 3.0 s. Only when its last send
# gets no answer does it take longer: about 4.1 s on the Camera Deck (1 s
# link timeout), or about 8.1 s when the store's 5 s step guard ends it. The
# first failed step stops its script.
#
# The store serves one request at a time, in the same task as replays and
# runs, so any request also waits behind a replay or run in progress. A
# replay covers up to 8 scripts: with a busy step each, about 8 x 3 = 24 s.

# Timeout of a storage.run of one script, in seconds; run_all() allows this
# per stored script. The store answers when the run ends.
DEFAULT_RUN_TIMEOUT = 15.0

# Timeout of the other storage requests, in seconds
DEFAULT_STORE_TIMEOUT = 15.0

# endpoint_id of a result whose endpoint does not exist
NO_ENDPOINT = 0xff

# Bytes of a storage.write request around its argument (18), and the largest
# request the encoding allows: the argument is one value, at most 255 bytes
_WRITE_OVERHEAD = len(build_cmd(0, 'storage.write', b''))
_MAX_WRITE_REQUEST = _WRITE_OVERHEAD + 0xff


class ScriptNotFoundError(ApiserviceError):
    """The script to run is not in the store"""


class StoreVersionError(ApiserviceError):
    """cf:stm32 does not serve a bitcraze.storage version this library speaks"""


class SettingNotStoredError(ApiserviceError):
    """set(..., stored=True) applied the value, but the store refused it.

    The value is set on the endpoint now, but will not be set again when the
    endpoint comes up. The store's error, for example a TargetOfflineError,
    is in __cause__ and in error. path is the path that was set.
    """

    def __init__(self, path, error):
        self.path = path
        self.error = error
        super().__init__('{} was set but not stored: {}'.format(path, error))


class SettingStoreUnknownError(ApiserviceError):
    """set(..., stored=True) applied the value, but the store did not answer.

    The store request timed out or the link dropped: the script may still be
    written later, since the Crazyflie serves a queued request even after the
    client gave up. Check with storage.read() or storage.scripts(). The
    error (an ApiserviceTimeoutError, for example) is in __cause__ and in
    error. path is the path that was set.
    """

    def __init__(self, path, error):
        self.path = path
        self.error = error
        super().__init__('{} was set, but whether it is stored is unknown ({}): check with storage.read() or '
                         'storage.scripts()'.format(path, error))


# Details of the COMMAND_REJECTED errors of storage.write that get their own
# exception. The firmware documentation and the shared storage spec declare
# them stable, so they can be matched on.
_TARGET_NOT_ONLINE = 'target not online'
_STORAGE_FULL = 'storage full'


class TargetOfflineError(EndpointError):
    """The store refused to write a script: its target is not online.

    A script with steps can only be written while its endpoint is in the
    Crazyflie and ready, for example while the deck is attached and up.
    Deletes work whether or not the target is online. code
    (COMMAND_REJECTED) and detail are those of the EndpointError the store
    answered; target is the endpoint path.
    """

    def __init__(self, code, detail, target):
        super().__init__(code, detail)
        self.target = target
        self.args = ('{} is not online: a script can only be written while its endpoint is attached and ready '
                     '({})'.format(target, detail),)


class StoreFullError(EndpointError):
    """The store refused to write a script: it has no slot or no bytes left for it.

    Each script, a stored setting included, takes one of the store's slots
    (8 by default, a firmware Kconfig option), and its bytes from the store
    budget (see Storage.free()). code (COMMAND_REJECTED) and detail
    ('storage full') are those of the EndpointError the store answered.
    """


class _Limits(NamedTuple):
    """Size limits of the store, read once per connection.

    max_write is the largest storage.write request.
    """
    max_script: int
    max_write: int


def _script_label(target, name):
    return '{}/{}'.format(target, name) if name else '{} (default)'.format(target)


class ScriptInfo(NamedTuple):
    """A script in the store, from storage.list.

    target is the endpoint path, or a ContractTarget for a script this
    library cannot manage yet. size is its steps size in bytes and crc their
    CRC-32, both over the steps as storage.read returns them: with secret
    values masked.
    """
    target: Union[str, ContractTarget]
    name: str
    crc: int
    size: int

    @property
    def script_id(self):
        """The script ID bytes, as the store gave them"""
        return script_id_of(self.target, self.name)

    def __str__(self):
        return '{}: {} B, crc 0x{:08x}'.format(_script_label(self.target, self.name), self.size, self.crc)


class StepResult(NamedTuple):
    """Outcome of one step of a run.

    status is 0 when the endpoint answered, else a firmware errno (see
    FirmwareErrno; ECANCELED means skipped because an earlier step failed).
    api_error is 0 when the answer was OK or VALUE, else the API Service ERROR
    code. endpoint_id is NO_ENDPOINT when the endpoint does not exist.
    """
    step: int
    endpoint_id: int
    status: int
    api_error: int

    @property
    def ok(self):
        """True when the step was applied: answered with OK or VALUE"""
        return self.status == 0 and self.api_error == 0

    @property
    def skipped(self):
        """True when the step was not sent because an earlier step failed"""
        return self.status == FirmwareErrno.ECANCELED

    @property
    def outcome(self):
        """'OK', 'skipped', or the errno or API error name"""
        if self.ok:
            return 'OK'
        if self.skipped:
            return 'skipped'
        if self.status != 0:
            try:
                return FirmwareErrno(self.status).name
            except ValueError:
                return 'errno {}'.format(self.status)
        try:
            return ApiserviceErrorCode(self.api_error).name
        except ValueError:
            return 'API error 0x{:02x}'.format(self.api_error)

    def __str__(self):
        if self.ok or self.skipped:
            return 'step {}: {}'.format(self.step, self.outcome)
        return 'step {}: failed ({})'.format(self.step, self.outcome)


class ScriptResults(NamedTuple):
    """Results of one script. steps is empty when the script is unknown or never ran.

    target is the endpoint path, or a ContractTarget.
    """
    target: Union[str, ContractTarget]
    name: str
    steps: List[StepResult]

    @property
    def ran(self):
        """True when there are results: the script ran"""
        return bool(self.steps)

    @property
    def ok(self):
        """True when the script ran and every step was applied"""
        return self.ran and all(step.ok for step in self.steps)

    def __str__(self):
        lines = [_script_label(self.target, self.name) + ':']
        if not self.steps:
            lines.append('  no results (unknown script, or not run)')
        lines.extend('  ' + str(step) for step in self.steps)
        return '\n'.join(lines)


class RunResults(NamedTuple):
    """Results of a run, one ScriptResults per script, in replay order"""
    scripts: List[ScriptResults]

    @property
    def ran(self):
        """True when at least one script ran"""
        return any(script.ran for script in self.scripts)

    @property
    def ok(self):
        """True when there are scripts and each of them ran with every step applied"""
        return bool(self.scripts) and all(script.ok for script in self.scripts)

    def failed(self):
        """The (ScriptResults, StepResult) of each failed step, skipped ones excluded"""
        return [(script, step) for script in self.scripts for step in script.steps
                if not step.ok and not step.skipped]

    def __str__(self):
        if not self.scripts:
            return 'no scripts'
        return '\n'.join(str(script) for script in self.scripts)


def _results(groups):
    return RunResults([ScriptResults(target, name, [StepResult(*record) for record in records])
                       for target, name, records in groups])


def _target_path(target, allow_path):
    if isinstance(target, ApiserviceEndpoint):
        return target.path
    if allow_path and isinstance(target, str):
        return target
    expected = 'an ApiserviceEndpoint or an endpoint path' if allow_path else 'an ApiserviceEndpoint'
    raise TypeError('A script target must be {}, not {} (contract targets are not supported yet)'.format(
        expected, type(target).__name__))


def path_script_name(path):
    """The script name that set(..., stored=True) uses for path: the path itself.

    The path must therefore also be a script name: a-z, 0-9, _ and ., at most
    31 bytes. Otherwise ValueError names the rule it breaks, and the setting
    cannot use the shortcut: record it with stored() under a name instead.
    A script recorded with stored() under a name equal to a path is the one
    the shortcut for that path replaces, and unstore() deletes.
    """
    check_step_path(path)
    try:
        check_script_name(path)
    except ValueError as e:
        error = e
    else:
        return path
    # Raised outside the except block, so that it does not chain the original
    raise ValueError('{!r} cannot be stored with stored=True, since its script is named with the path ({}); record '
                     'it with stored() under a name instead'.format(path, error))


def stored(endpoint, name=''):
    """Start recording the script name of endpoint, an ApiserviceEndpoint.

    Same as cf.apiservice.storage.stored(). A commit with steps needs the
    endpoint to be online (attached and ready), or it raises
    TargetOfflineError; committing no steps deletes the script, online or not.
    """
    _target_path(endpoint, allow_path=False)
    return endpoint._apiservice.storage.stored(endpoint, name)


class StoredScript:
    """A script being recorded, from stored().

    set() and cmd() add steps, in call order. Nothing is written to the store
    until commit(), which replaces the whole script; committing no steps
    deletes it. Used as a context manager, the script is committed when the
    block ends normally, unless nothing was recorded since an explicit
    commit() in the block, and discarded when it raises.

    The target cannot be cf:stm32, the store itself (ValueError).

    name is '' for the target's default script, or a-z, 0-9, _ and ., at
    most 31 bytes (ValueError otherwise). Scripts of one target replay in
    byte order of their names, the default script first.

    The first recorded step reads the size limits, once: the target
    endpoint's max_request (GET_STATUS), storage.max_script from cf:stm32,
    and the largest storage.write request, from the bridge's max_message
    and cf:stm32's max_request. That request holds the script ID too, so a
    long name leaves less room for steps. A step that does not fit raises
    MessageTooLargeError and is not recorded.

    Secret values are never shown: not in str() or repr() of the steps, nor
    in the errors of set() and cmd(). After a successful commit of a script
    with secret steps, the recorder drops its copies of their values, and can
    no longer record or commit.
    """

    def __init__(self, storage, endpoint, name=''):
        self.target = _target_path(endpoint, allow_path=False)
        self.name = name
        # Checks the name and the target path
        self._script_id = encode_script_id(self.target, name)
        self._storage = storage
        self._endpoint = endpoint
        self._steps = []
        self._encoded = []
        self._size = 0
        self._max_request = None
        self._secrets_dropped = False
        # Steps recorded since the last commit; True at first, so that an
        # empty with block commits (deletes) the script
        self._changed = True

    def __repr__(self):
        return 'StoredScript(target={!r}, name={!r}, steps={})'.format(self.target, self.name, len(self._steps))

    @property
    def steps(self):
        """The recorded steps, as a list of Step"""
        return list(self._steps)

    @property
    def size(self):
        """Size of the recorded steps, in bytes, as storage.max_script counts it"""
        return self._size

    def set(self, path, value, value_type=None, *, secret=False):
        """Record a SET step. value and value_type as in ApiserviceEndpoint.set().

        A secret value is masked when the script is read back: its content is
        hidden, not its length (see Storage.free()). secret is keyword-only,
        as on ApiserviceEndpoint.set().
        """
        self._record(build_set, path, value, value_type, secret)

    def cmd(self, path, arg=NO_ARG, arg_type=None, *, secret=False):
        """Record a CMD step. arg and arg_type as in ApiserviceEndpoint.cmd(). secret is keyword-only."""
        self._record(build_cmd, path, arg, arg_type, secret)

    def commit(self, timeout=None):
        """Write the script to the store (storage.write), replacing it.

        With steps, raises TargetOfflineError unless the target endpoint is
        online: known to the Crazyflie and ready, such as a deck that is
        attached and up, and StoreFullError when the store has no room for
        it. Nothing is written then. Committing no steps deletes the script,
        whether or not the target is online. After a timeout or a dropped
        link, whether the script was written is unknown: the store may still
        serve the request, so check with Storage.read(). timeout defaults to
        DEFAULT_STORE_TIMEOUT.
        """
        self._check_usable()
        self._storage._write(self.target, self._script_id, b''.join(self._encoded), timeout)
        self._changed = False
        if any(step.secret for step in self._steps):
            self._drop_secrets()

    def run(self, timeout=None):
        """Run this script now (storage.run). Returns RunResults.

        Runs what is in the store, not what is recorded here: commit first.
        Raises ScriptNotFoundError when the script is not in the store.
        timeout defaults to DEFAULT_RUN_TIMEOUT.
        """
        return self._storage.run(self.target, self.name, timeout)

    def commit_and_run(self, timeout=None):
        """commit(), then run(). timeout applies to each of the two calls."""
        self.commit(timeout)
        return self.run(timeout)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None and self._changed:
            self.commit()
        return False

    def _check_usable(self):
        if self._secrets_dropped:
            raise RuntimeError('The secret values of {} were dropped after its commit: record it again with '
                               'stored()'.format(_script_label(self.target, self.name)))

    def _drop_secrets(self):
        self._steps = [Step(step.kind, step.path, None if step.value is not NO_ARG else NO_ARG, True, None)
                       if step.secret else step for step in self._steps]
        self._encoded = None
        self._secrets_dropped = True

    @staticmethod
    def _build(builder, path, value, value_type, secret):
        check_step_path(path)
        if not secret:
            return builder(0, path, value, value_type)
        # A ValueError of the value encoding can hold the value: replace it,
        # outside the except block so that it does not chain the original.
        # A TypeError only names types.
        try:
            return builder(STEP_SECRET, path, value, value_type)
        except ValueError:
            pass
        type_name = getattr(value_type, 'name', value_type) if value_type is not None else type(value).__name__
        raise ValueError('The secret value of {} is not a valid {} value (value not shown)'.format(path, type_name))

    def _record(self, builder, path, value, value_type, secret):
        self._check_usable()
        request = self._build(builder, path, value, value_type, secret)
        step = decode_step(request)
        label = '{} {}'.format(step.kind.name, step.path)

        if self._max_request is None:
            self._max_request = self._endpoint.status().max_request
        # 0 means the endpoint did not say
        if self._max_request and len(request) > self._max_request:
            raise MessageTooLargeError('Step {} ({}) is {} bytes, {} takes at most {}'.format(
                len(self._steps), label, len(request), self.target, self._max_request))

        encoded = encode_step(request)
        size = self._size + len(encoded)
        limits = self._storage._limits()
        if size > limits.max_script:
            raise MessageTooLargeError('Step {} ({}) makes the script {} bytes, the store takes at most {}'.format(
                len(self._steps), label, size, limits.max_script))
        write = _WRITE_OVERHEAD + len(self._script_id) + size
        if write > limits.max_write:
            raise MessageTooLargeError(
                'Step {} ({}) makes the storage.write request {} bytes, at most {}; the script ID (target and '
                'name) takes {} of them, so a shorter name leaves more room'.format(
                    len(self._steps), label, write, limits.max_write, len(self._script_id)))

        self._encoded.append(encoded)
        self._steps.append(step)
        self._size = size
        self._changed = True


class Storage:
    """The API storage of a Crazyflie (cf.apiservice.storage).

    Each method makes one or more requests to cf:stm32, and raises the
    cf.apiservice exceptions: an ERROR answer from the store is an
    EndpointError, for example COMMAND_REJECTED 'storage full'. Without a
    cf:stm32 endpoint, UnknownEndpointError is raised. The first request of a
    connection reads meta.schema_modules, and raises StoreVersionError unless
    cf:stm32 serves bitcraze.storage major version 0. version is then the
    (major, minor) it serves.

    timeout=None means DEFAULT_STORE_TIMEOUT, DEFAULT_RUN_TIMEOUT for runs:
    the store serves one request at a time, so requests can wait behind a
    replay. These defaults cover the typical case; a timeout loses nothing,
    since the Crazyflie still serves the request: results(), read() and
    scripts() give the outcome afterwards.

    Targets are ApiserviceEndpoint objects or endpoint paths such as
    'deck:bcCam'. name '' is the target's default script.
    """

    def __init__(self, apiservice):
        self._apiservice = apiservice
        # Session whose meta.schema_modules was checked, and its version
        self._checked_session = None
        self.version = None
        # (session, _Limits), read once per connection
        self._limits_cache = None
        apiservice._cf.disconnected.add_callback(self._disconnected)
        apiservice._cf.connection_lost.add_callback(self._disconnected)

    def _disconnected(self, *args):
        # The next connection reads the version and the limits again
        self._checked_session = None
        self.version = None
        self._limits_cache = None

    def stored(self, endpoint, name=''):
        """Start recording the script name of endpoint, an ApiserviceEndpoint. See StoredScript."""
        return StoredScript(self, endpoint, name)

    def scripts(self, timeout=None):
        """The scripts in the store, in replay order, as a list of ScriptInfo.

        The list is read in pages by index: if another client writes or
        deletes a script meanwhile, an entry can be skipped or listed twice.
        """
        deadline = self._deadline(timeout)
        store = self._store(deadline)
        count = self._get_int(store, 'storage.count', deadline)
        scripts = []
        while len(scripts) < count:
            data = self._cmd_bytes(store, 'storage.list', deadline, len(scripts), ValueType.U8)
            records = decode_script_list(data)
            if not records:
                # The store shrank since storage.count
                break
            scripts.extend(ScriptInfo(*record) for record in records)
        return scripts

    def read(self, target, name='', timeout=None):
        """The steps of a script, as a list of Step. Empty for an unknown script.

        Secret values come back as None. The CRC of the answer is checked
        against the steps (UnexpectedResponseError on mismatch).
        """
        deadline = self._deadline(timeout)
        data = self._cmd_bytes(self._store(deadline), 'storage.read', deadline, self._script_id(target, name))
        crc, steps = decode_read(data)
        self._check_read_crc(crc, data[4:])
        return steps

    def delete(self, target, name='', timeout=None):
        """Delete a script. Deleting a script that does not exist is not an error.

        Works whether or not the target endpoint is online, so the scripts of
        a deck that is no longer attached can be deleted by its path. After
        a timeout or a dropped link, whether the script was deleted is
        unknown: the store may still serve the request, so check with
        scripts().
        """
        self._write(_target_path(target, allow_path=True), self._script_id(target, name), b'', timeout)

    def run(self, target, name='', timeout=None):
        """Run one script now. Returns RunResults with one ScriptResults.

        Raises ScriptNotFoundError when the script is not in the store. The
        store answers when the run ends: timeout defaults to
        DEFAULT_RUN_TIMEOUT. After a timeout the run goes on in the Crazyflie;
        results() gives its outcome once it has ended.
        """
        path = _target_path(target, allow_path=True)
        script_id = self._script_id(target, name)
        deadline = self._deadline(timeout, DEFAULT_RUN_TIMEOUT)
        results = self._run(self._store(deadline), deadline, script_id)
        if [(script.target, script.name) for script in results.scripts] != [(path, name)]:
            raise UnexpectedResponseError('storage.run of {} answered the results of {}'.format(
                _script_label(path, name), ', '.join(_script_label(s.target, s.name) for s in results.scripts)
                or 'nothing'))
        if not results.ran:
            # A stored script has at least one step
            raise ScriptNotFoundError('No script {} in the store'.format(_script_label(path, name)))
        return results

    def run_all(self, timeout=None):
        """Run every script now, in replay order. Returns RunResults.

        The store leaves out of its answer the results that do not fit in
        it; they are then read with storage.results, so the RunResults has
        every script. It is completed only when the answer has fewer
        scripts than the store had before the run, so a script written by
        another client meanwhile may be missing. timeout defaults to
        DEFAULT_RUN_TIMEOUT per stored script. After a timeout the run goes
        on in the Crazyflie.
        """
        deadline = self._deadline(timeout)
        store = self._store(deadline)
        count = self._get_int(store, 'storage.count', deadline)
        if timeout is None:
            deadline = self._deadline(max(1, count) * DEFAULT_RUN_TIMEOUT)
        results = self._run(store, deadline, NO_ARG)
        if len(results.scripts) >= count:
            return results

        # Read the groups the answer had no room for
        if timeout is None:
            deadline = self._deadline(None)
        received = {(script.target, script.name): script for script in results.scripts}
        scripts = []
        for info in self.scripts(self._remaining(deadline)):
            script = received.get((info.target, info.name))
            if script is None:
                script = self._script_results(store, deadline, info.target, info.name, info.script_id)
            scripts.append(script)
        return RunResults(scripts)

    def results(self, target, name='', timeout=None):
        """Results of the last run of a script since the Crazyflie started.

        Returns RunResults with one ScriptResults, without steps (ran and ok
        False) when the script never ran or is unknown. target can also be a
        ContractTarget, as scripts() lists it.
        """
        if isinstance(target, ContractTarget):
            check_script_name(name)
            script_id = script_id_of(target, name)
        else:
            script_id = self._script_id(target, name)
        deadline = self._deadline(timeout)
        return self._results(self._store(deadline), deadline, script_id)

    def free(self, timeout=None):
        """Bytes left in the store budget (storage.free).

        Each stored script costs its EEPROM size plus a few bytes of
        overhead, so a script needs a little more than its size to fit.
        Each script, a stored setting included, also takes one of the
        store's script slots (8 by default, a firmware Kconfig option): a
        write beyond them raises StoreFullError even with bytes free.

        Secret values count with their real bytes, here and in the store's
        storage full refusal, while scripts() and read() give their masked
        size: so free() reveals the total length of a script's secret values,
        though not their content. This is a known limitation.
        """
        deadline = self._deadline(timeout)
        return self._get_int(self._store(deadline), 'storage.free', deadline)

    def max_script(self, timeout=None):
        """Largest steps size of one script, in bytes (storage.max_script).

        Read once per connection.
        """
        return self._limits(timeout).max_script

    # Single settings, for ApiserviceEndpoint.set(..., stored=True) and unstore()

    def _record_setting(self, endpoint, path, value, value_type, secret):
        """A one-step script for a setting, checked but not written"""
        script = StoredScript(self, endpoint, path_script_name(path))
        script.set(path, value, value_type, secret=secret)
        return script

    @staticmethod
    def _commit_setting(script, path):
        try:
            script.commit()
        except (ApiserviceTimeoutError, ApiserviceDisconnectedError) as e:
            raise SettingStoreUnknownError(path, e) from e
        except CrazyflieApiserviceError as e:
            if not e.outcome_known:
                raise SettingStoreUnknownError(path, e) from e
            raise SettingNotStoredError(path, e) from e
        except ApiserviceError as e:
            raise SettingNotStoredError(path, e) from e

    def _unstore(self, endpoint, path, timeout):
        self.delete(endpoint, path_script_name(path), timeout)

    # Helpers

    def _check_version(self, store, deadline):
        modules = decode_schema_modules(store.get('meta.schema_modules', self._remaining(deadline)))
        found = [(namespace, major, minor) for namespace, contract_id, major, minor in modules
                 if contract_id == STORE_CONTRACT]
        if not found:
            raise StoreVersionError('{} does not serve {}'.format(STORE_ENDPOINT, STORE_CONTRACT))
        namespace, major, minor = found[0]
        if namespace != STORE_NAMESPACE:
            raise StoreVersionError('{} serves {} under {!r}, this library expects {!r}: update cflib'.format(
                STORE_ENDPOINT, STORE_CONTRACT, namespace, STORE_NAMESPACE))
        if major != STORE_MAJOR:
            raise StoreVersionError('{} serves {} {}.{}, this library speaks major version {}: update cflib'.format(
                STORE_ENDPOINT, STORE_CONTRACT, major, minor, STORE_MAJOR))
        return major, minor

    def _limits(self, timeout=None):
        """The _Limits of the store, read once per connection"""
        deadline = self._deadline(timeout)
        return self._store_limits(self._store(deadline), deadline)

    def _store_limits(self, store, deadline):
        cached = self._limits_cache
        if cached is not None and cached[0] is store._session:
            return cached[1]
        max_script = self._get_int(store, 'storage.max_script', deadline)
        max_request = self._apiservice.info(self._remaining(deadline)).max_message
        store_max_request = store.status(self._remaining(deadline)).max_request
        # 0 means the endpoint did not say
        if store_max_request:
            max_request = min(max_request, store_max_request)
        limits = _Limits(max_script, min(_MAX_WRITE_REQUEST, max_request))
        self._limits_cache = (store._session, limits)
        return limits

    @staticmethod
    def _script_id(target, name):
        """Script ID of an existing script, for read, run, results and delete.

        The target is checked as for a new script. For the name, only what the
        encoding needs is checked (ASCII, at most 255 bytes), not the rules for
        new scripts: a newer firmware may store names this cflib would not
        create, and they must stay readable and deletable.
        """
        path = _target_path(target, allow_path=True)
        encode_script_id(path, '')  # checks the target only
        if not isinstance(name, str):
            raise TypeError('Script name must be a str')
        if len(name) > 255:
            raise ValueError('Script name {!r} is longer than 255 bytes'.format(name))
        try:
            return script_id_of(path, name)
        except UnicodeEncodeError:
            raise ValueError('Script name must be ASCII: {!r}'.format(name)) from None

    @staticmethod
    def _deadline(timeout, default=None):
        if timeout is None:
            timeout = default if default is not None else DEFAULT_STORE_TIMEOUT
        return time.monotonic() + timeout

    @staticmethod
    def _remaining(deadline):
        return max(0.0, deadline - time.monotonic())

    def _store(self, deadline):
        """The cf:stm32 endpoint, its schema checked once per connection"""
        store = self._apiservice.endpoint(STORE_ENDPOINT, self._remaining(deadline))
        if self._checked_session is not store._session:
            self.version = self._check_version(store, deadline)
            self._checked_session = store._session
        return store

    def _get_int(self, store, path, deadline):
        value = store.get(path, self._remaining(deadline))
        if isinstance(value, bool) or not isinstance(value, int):
            raise UnexpectedResponseError('{} answered {!r}, expected an integer'.format(path, value))
        return value

    def _cmd_bytes(self, store, path, deadline, arg=NO_ARG, arg_type=None):
        value = store.cmd(path, arg, arg_type, self._remaining(deadline))
        if not isinstance(value, bytes):
            raise UnexpectedResponseError('{} answered {!r}, expected bytes'.format(path, value))
        return value

    def _cmd_ok(self, store, path, deadline, arg):
        result = store.cmd(path, arg, None, self._remaining(deadline))
        if result is not None:
            raise UnexpectedResponseError('{} answered {!r}, expected OK'.format(path, result))

    @staticmethod
    def _check_read_crc(crc, steps):
        # The store computes the CRC over the steps as it returns them, masked
        if zlib.crc32(steps) != crc:
            raise UnexpectedResponseError('storage.read CRC 0x{:08x} does not match its steps (0x{:08x})'.format(
                crc, zlib.crc32(steps)))

    def _write(self, target, script_id, steps, timeout):
        deadline = self._deadline(timeout)
        store = self._store(deadline)
        try:
            self._cmd_ok(store, 'storage.write', deadline, script_id + steps)
        except EndpointError as e:
            if e.code == ApiserviceErrorCode.COMMAND_REJECTED and e.detail == _TARGET_NOT_ONLINE:
                raise TargetOfflineError(e.code, e.detail, target) from None
            if e.code == ApiserviceErrorCode.COMMAND_REJECTED and e.detail == _STORAGE_FULL:
                raise StoreFullError(e.code, e.detail) from None
            raise

    def _run(self, store, deadline, arg):
        return _results(decode_results(self._cmd_bytes(store, 'storage.run', deadline, arg)))

    def _results(self, store, deadline, script_id):
        return _results(decode_results(self._cmd_bytes(store, 'storage.results', deadline, script_id)))

    def _script_results(self, store, deadline, target, name, script_id):
        """The ScriptResults of one script, without steps when the store answers nothing for it"""
        for script in self._results(store, deadline, script_id).scripts:
            if (script.target, script.name) == (target, name):
                return script
        return ScriptResults(target, name, [])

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
endpoint comes up, for example the WiFi Camera Deck settings after a power cycle.

The store is the endpoint cf:stm32 (contract storage). A script is
recorded on the client with stored(), then written by commit():

    cam = scf.cf.apiservice.endpoint('deck:bcCam')
    script = stored(cam, 'my_settings')
    script.set('camera.auto_exposure', False)
    script.set('camera.exposure', 10000, ValueType.U32)  # 10 ms, in microseconds
    print(script.commit_and_run())

The code between stored() and commit() is the script: the steps are kept in
the order they are recorded, and a commit replaces the whole script. Used as
a context manager, stored() commits when the block ends and writes nothing
if the block raises.

A script that fits one storage.write request is written with it. From
storage 0.2, a larger script, up to storage.max_script (1 KB by
default), is written in a session of several requests: write_begin, chunks
of whole steps, and write_commit, which replaces the old script only once
every chunk is in. It is read back in pages of whole steps. The public API is
the same either way.
"""
import struct
import threading
import time
import zlib
from typing import List
from typing import NamedTuple
from typing import Union

from .apiservice import ApiserviceBusyError
from .apiservice import ApiserviceDisconnectedError
from .apiservice import ApiserviceEndpoint
from .apiservice import ApiserviceError
from .apiservice import ApiserviceErrorCode
from .apiservice import ApiserviceTimeoutError
from .apiservice import ContractBinding
from .apiservice import CrazyflieApiserviceError
from .apiservice import EndpointError
from .apiservice import FirmwareErrno
from .apiservice import MessageTooLargeError
from .apiservice import UnexpectedResponseError
from .apiservice_codec import build_cmd
from .apiservice_codec import build_set
from .apiservice_codec import check_script_name
from .apiservice_codec import check_step_path
from .apiservice_codec import ContractSpec
from .apiservice_codec import ContractTarget
from .apiservice_codec import decode_read
from .apiservice_codec import decode_results
from .apiservice_codec import decode_script_id
from .apiservice_codec import decode_script_list
from .apiservice_codec import decode_step
from .apiservice_codec import encode_script_id
from .apiservice_codec import encode_step
from .apiservice_codec import MAX_SCRIPT_NAME
from .apiservice_codec import NO_ARG
from .apiservice_codec import script_id_of
from .apiservice_codec import Step
from .apiservice_codec import STEP_SECRET
from .apiservice_codec import STORE_ENDPOINT_PATH
from .apiservice_codec import ValueType

__author__ = 'Bitcraze AB'
__all__ = ['stored', 'path_script_name', 'Storage', 'StoredScript', 'Step', 'ContractTarget', 'ScriptInfo',
           'StepResult', 'ScriptResults', 'RunResults', 'ScriptNotFoundError', 'TargetOfflineError',
           'TargetAmbiguousError', 'StoreFullError', 'StoreVersionError', 'SettingNotStoredError',
           'SettingStoreUnknownError',
           'PersistentStorageFullError', 'WriteSessionLostError', 'WriteInterruptedError',
           'STORE_ENDPOINT', 'STORE_CONTRACT', 'STORE_NAMESPACE', 'STORE_MAJOR', 'STORE_VERSIONS',
           'DEFAULT_STORE_TIMEOUT',
           'DEFAULT_RUN_TIMEOUT', 'NO_ENDPOINT']

# The endpoint that serves the store, the contract and the namespace it is
# served under, the major version of it that this library speaks, and the
# versions it speaks, newest first. A major 0 contract matches only its exact
# minor (see Contract.satisfies()), so a newer minor needs a newer cflib.
STORE_ENDPOINT = STORE_ENDPOINT_PATH
STORE_CONTRACT = 'storage'
STORE_NAMESPACE = 'storage'
STORE_MAJOR = 0
STORE_VERSIONS = ((STORE_MAJOR, 3), (STORE_MAJOR, 2), (STORE_MAJOR, 1))

# The timeouts below cover the typical case, not the worst one: a client
# timeout loses nothing, since the request is still served by the Crazyflie
# (a timeout does not cancel a queued request), and results() and read() give
# its outcome afterwards.
#
# Each step of a run is a round trip to its endpoint, tens of ms normally. A
# step answered busy is sent again unchanged every 100 ms, and never later
# than 3 s after its first send, so a busy step adds up to about 3 s: one
# answered busy throughout fails after about 3.0 s. Only when its last send
# gets no answer does it take longer: about 4.1 s on the WiFi Camera Deck (1 s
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

# Minor version of storage from which the store takes a script in
# several requests (write_begin, write_chunk, write_commit, write_abort),
# reads it back in pages (storage.read with a first step index), and gives
# storage.max_steps
_STREAM_MINOR = 2
# The minor of storage that stores scripts for contract targets
_CONTRACT_TARGET_MINOR = 3

# Bytes of a storage.write_chunk request around its steps: 24 around the
# argument, then the session token (u8) and the offset (u16). With 256-byte
# messages a chunk carries at most 229 bytes of steps.
_CHUNK_HEAD = struct.Struct('<BH')
_CHUNK_REQUEST_OVERHEAD = len(build_cmd(0, 'storage.write_chunk', b''))
_CHUNK_OVERHEAD = _CHUNK_REQUEST_OVERHEAD + _CHUNK_HEAD.size
_MAX_CHUNK_REQUEST = _CHUNK_REQUEST_OVERHEAD + 0xff

# Timeout of the write_abort sent after a failed streamed write, in seconds.
# It is best effort: the store also ends an idle session by itself.
_ABORT_TIMEOUT = 1.0

# Interval between two sends of a write that the store answers BUSY, in
# seconds. From storage 0.2, the store answers BUSY to a
# write_begin while another client's write session is open, and to a write
# or delete of the script being written. A session ends at its commit or
# abort, or after 10 s without a request (a firmware Kconfig option), so a
# write waits at most that long behind a client that went away.
_BUSY_RETRY_INTERVAL = 0.1


class ScriptNotFoundError(ApiserviceError):
    """The script to run is not in the store"""


class StoreVersionError(ApiserviceError):
    """cf:stm32 does not serve a storage version this library speaks"""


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
_TARGET_AMBIGUOUS = 'target ambiguous'
_STORAGE_FULL = 'storage full'
_NO_WRITE_SESSION = 'no write session'
_NO_ROOM = 'not enough room in persistent storage'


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


class TargetAmbiguousError(EndpointError):
    """The store refused to write a script for one endpoint: several serve its contract.

    A script of a ContractBinding is for the one endpoint that serves the
    contract, so that settings such as a deck's WiFi never go to two decks.
    Write it once only one deck with the contract is attached, record it for
    every endpoint (stored(..., every=True)), or record it for one deck's
    endpoint. code (COMMAND_REJECTED) and detail are those of the
    EndpointError the store answered; target is the ContractTarget.
    """

    def __init__(self, code, detail, target):
        super().__init__(code, detail)
        self.target = target
        self.args = ('Several endpoints serve {}, and the script is for one: attach only one, store it for every '
                     'endpoint, or store it for one endpoint ({})'.format(target, detail),)


class StoreFullError(EndpointError):
    """The store refused to write a script: it has no slot or no bytes left for it.

    Each script, a stored setting included, takes one of the store's slots
    (8 by default, a firmware Kconfig option), and its bytes from the store
    budget (see Storage.free()). code (COMMAND_REJECTED) and detail
    ('storage full') are those of the EndpointError the store answered.
    """


class PersistentStorageFullError(StoreFullError):
    """The store refused to write a script: the persistent storage has no room for it.

    The store keeps its scripts in the persistent storage of the Crazyflie
    (its EEPROM), shared with persistent parameters and Lighthouse data. The
    store budget (Storage.free()) does not see these, and a write needs room
    for the old and the new script together until it replaces the old one,
    so this can happen while free() still shows room. Nothing was written:
    the old script, if any, is kept. A StoreFullError, with code
    COMMAND_REJECTED and detail 'not enough room in persistent storage'.
    """


class WriteSessionLostError(EndpointError):
    """The store ended a write session before its commit (detail 'no write session').

    From storage 0.2, a script too large for one storage.write is
    written in a session of several requests. The store ends the session
    when it gets no request of it for a while (10 s by default, a firmware
    Kconfig option), when its storage is reformatted, or when the Crazyflie
    restarts, for example an STM32 reset while the radio link stays up.
    Nothing of the session was written: the store holds what it held before,
    unless a reformat cleared it. Committing again writes the whole script.
    code (COMMAND_REJECTED) and detail are those of the EndpointError the
    store answered.
    """


class WriteInterruptedError(ApiserviceError):
    """A write session timed out or lost its link before its commit was sent.

    From storage 0.2, a script too large for one storage.write is
    written in a session of several requests, and only the last one, the
    commit, replaces the stored script. When a request before it times out,
    or the link drops, the commit is never sent, so nothing was written: the
    old script, if any, is kept, and the session is dropped (by write_abort,
    or by the store after 10 s idle). The ApiserviceTimeoutError or
    ApiserviceDisconnectedError is in __cause__. A timeout on the commit
    itself raises ApiserviceTimeoutError instead: its outcome is unknown.
    """


class _Limits(NamedTuple):
    """Size limits of the store, read once per connection.

    max_write is the largest storage.write request. With storage
    0.2, max_steps is the most steps of one script and max_chunk the largest
    storage.write_chunk request; both are None with 0.1, which takes a script
    in one storage.write only. version is the (major, minor) of the store
    they were read from.
    """
    max_script: int
    max_write: int
    max_steps: Union[int, None]
    max_chunk: Union[int, None]
    version: tuple

    @property
    def streamed(self):
        """True when the store takes a script in several requests"""
        return self.max_chunk is not None


def _chunks(steps, room):
    """(offset, bytes) chunks of steps, cut on step boundaries, each filled up to room bytes"""
    offset = 0
    while offset < len(steps):
        end = offset
        while end < len(steps) and end + 1 + steps[end] - offset <= room:
            end += 1 + steps[end]
        if end == offset:
            raise MessageTooLargeError('Step at byte {} is {} bytes, a storage.write_chunk carries at most {}'.format(
                offset, 1 + steps[offset], room))
        yield offset, steps[offset:end]
        offset = end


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


def _target_of(target, allow_path):
    """The target of a script ID: an endpoint path, or a ContractTarget.

    An ApiserviceEndpoint targets its path. A ContractBinding targets its
    contract, at the version it was found with (ContractBinding.spec), on one
    endpoint. With allow_path, an endpoint path or a ContractTarget is taken
    as it is: a script for every endpoint is named by its ContractTarget.
    """
    if isinstance(target, ApiserviceEndpoint):
        return target.path
    if isinstance(target, ContractBinding):
        return ContractTarget(target.spec.contract_id, target.spec.major, target.spec.minor)
    if allow_path and isinstance(target, (str, ContractTarget)):
        return target
    if allow_path:
        expected = 'an ApiserviceEndpoint, a ContractBinding, an endpoint path or a ContractTarget'
    else:
        expected = 'an ApiserviceEndpoint or a ContractBinding'
    raise TypeError('A script target must be {}, not {}'.format(expected, type(target).__name__))


def path_script_name(path):
    """The script name that set(..., stored=True) uses for path: the path itself.

    The path must therefore also be a script name: a-z, 0-9, _ and ., at most
    MAX_SCRIPT_NAME (40) bytes. Otherwise ValueError names the rule it breaks,
    and the setting cannot use the shortcut: record it with stored() under a
    name instead. A script recorded with stored() under a name equal to a
    path is the one the shortcut for that path replaces, and unstore() deletes.
    """
    check_step_path(path)
    if len(path) > MAX_SCRIPT_NAME:
        rule = 'the path is {} characters, the limit is {}'.format(len(path), MAX_SCRIPT_NAME)
    else:
        try:
            check_script_name(path)
            return path
        except ValueError:
            rule = "the path can only hold a-z, 0-9, '_' and '.'"
    raise ValueError('Cannot store {!r} with stored=True: {}. Store it in a named script with stored() '
                     'instead.'.format(path, rule))


def stored(target, name='', *, every=False):
    """Start recording the script name of target, an ApiserviceEndpoint or a ContractBinding.

    Same as cf.apiservice.storage.stored(). A commit with steps needs the
    target to be online (attached and ready), or it raises
    TargetOfflineError; committing no steps deletes the script, online or not.
    every=True, for a ContractBinding only, records a script for every
    endpoint that serves the contract, see StoredScript.
    """
    _target_of(target, allow_path=False)
    endpoint = target.endpoint if isinstance(target, ContractBinding) else target
    return endpoint._apiservice.storage.stored(target, name, every=every)


class StoredScript:
    """A script being recorded, from stored().

    set() and cmd() add steps, in call order. Nothing is written to the store
    until commit(), which replaces the whole script; committing no steps
    deletes it. Used as a context manager, the script is committed when the
    block ends normally, unless nothing was recorded since an explicit
    commit() in the block, and discarded when it raises.

    The target is an ApiserviceEndpoint, for a script of that endpoint, or a
    ContractBinding, such as cf.camera.binding(), for a script of its
    contract. It cannot be cf:stm32, the store itself (ValueError).

    A script for a contract (storage 0.3) records paths relative to
    the contract, such as 'exposure' for bcCam.camera. The Crazyflie sends it
    to an endpoint that serves the contract at a matching version: the same
    major and at least the minor of ContractBinding.spec. Each step is sent
    with the namespace the endpoint mounts the contract at before its path,
    such as camera.exposure, so its size counts the namespace too.

    By default a script for a contract is for the one endpoint that serves
    it, such as a deck's WiFi settings, which must not go to two decks:
    while several serve the contract, commit() raises TargetAmbiguousError
    and the Crazyflie does not run it. every=True makes it a script for
    every endpoint that serves the contract, such as the same settings for
    two LED decks: it runs on each, and must fit and be allowed on each. To
    reach one given deck among several, record a script of its endpoint.

    name is '' for the target's default script, or a-z, 0-9, _ and ., at
    most 40 bytes (ValueError otherwise). Scripts of one target replay in
    byte order of their names, the default script first.

    The first recorded step reads the size limits, once: the target
    endpoint's max_request (GET_STATUS), storage.max_script from cf:stm32
    (and storage.max_steps from storage 0.2), and the largest
    request to cf:stm32, from the bridge's max_message and cf:stm32's
    max_request. A step that does not fit raises MessageTooLargeError and is
    not recorded.

    With storage 0.2, a script can take up to storage.max_script
    bytes of steps (1 KB by default) and storage.max_steps steps (40 by
    default); one step must fit a storage.write_chunk request (at most 229
    bytes with 256-byte messages). With 0.1, the whole script must fit one
    storage.write request, which holds the script ID too, so a long name
    leaves less room for steps.

    Secret values are never shown: not in str() or repr() of the steps, nor
    in the errors of set() and cmd(). After a successful commit of a script
    with secret steps, the recorder drops its copies of their values, and can
    no longer record or commit.
    """

    def __init__(self, storage, target, name='', *, every=False):
        if every and not isinstance(target, ContractBinding):
            raise ValueError('every=True is for a script of a contract, from a ContractBinding')
        self.target = _target_of(target, allow_path=False)
        if every:
            self.target = self.target._replace(every=True)
        self.name = name
        # Checks the name and the target
        self._script_id = encode_script_id(self.target, name)
        self._storage = storage
        # Bytes the namespace and its '.' add to each step's path when it is sent
        if isinstance(target, ContractBinding):
            self._endpoint = target.endpoint
            self._prefix = len(target.namespace) + 1
        else:
            self._endpoint = target
            self._prefix = 0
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
        """Write the script to the store, replacing it.

        A script that fits one storage.write request is written with it. A
        larger one (storage 0.2) is written in a session of several
        requests, and replaces the old script only at its last request, the
        commit, so the old script stays stored and replayed until then. A
        session that fails is aborted. It raises WriteSessionLostError when
        the store ended it, and WriteInterruptedError when a request before
        the commit timed out or the link dropped: nothing was written then.
        Sessions of one Storage take turns, and while another client writes
        a large script, the store answers busy: the write is sent again until
        the timeout, then raises ApiserviceBusyError.

        With steps, raises TargetOfflineError unless the target endpoint is
        online: known to the Crazyflie and ready, such as a deck that is
        attached and up, and StoreFullError when the store has no room for
        it (PersistentStorageFullError when the persistent storage has
        none). Nothing is written then: a write that fails keeps the old
        script (with storage 0.1 firmware, a failed replace by a
        script of another size can lose it). Committing no steps deletes the
        script, whether or not the target is online. After a timeout or a
        dropped link on the request that writes the script, whether it was
        written is unknown: the store may still serve the request, so check
        with Storage.read(). timeout defaults to DEFAULT_STORE_TIMEOUT, and
        covers all the requests of the commit, retries included.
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
        sent = len(request) + self._prefix
        if self._max_request and sent > self._max_request:
            raise MessageTooLargeError('Step {} ({}) is {} bytes when sent, {} takes at most {}'.format(
                len(self._steps), label, sent, self._endpoint.path, self._max_request))
        if len(step.path) + self._prefix > 0xff:
            raise MessageTooLargeError('Step {} ({}) has a path of {} bytes when sent, at most 255'.format(
                len(self._steps), label, len(step.path) + self._prefix))

        encoded = encode_step(request)
        size = self._size + len(encoded)
        limits = self._storage._limits()
        if limits.streamed and _CHUNK_OVERHEAD + len(encoded) > limits.max_chunk:
            raise MessageTooLargeError('Step {} ({}) is {} bytes, the store takes steps of at most {}'.format(
                len(self._steps), label, len(encoded), limits.max_chunk - _CHUNK_OVERHEAD))
        if size > limits.max_script:
            raise MessageTooLargeError('Step {} ({}) makes the script {} bytes, the store takes at most {}'.format(
                len(self._steps), label, size, limits.max_script))
        if limits.max_steps is not None and len(self._steps) + 1 > limits.max_steps:
            raise MessageTooLargeError('Step {} ({}) makes the script {} steps, the store takes at most {}'.format(
                len(self._steps), label, len(self._steps) + 1, limits.max_steps))
        write = _WRITE_OVERHEAD + len(self._script_id) + size
        if not limits.streamed and write > limits.max_write:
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
    connection reads the contracts of cf:stm32, and raises
    StoreVersionError unless it serves storage in one of
    STORE_VERSIONS. version is then the (major, minor) it serves.

    timeout=None means DEFAULT_STORE_TIMEOUT, DEFAULT_RUN_TIMEOUT for runs:
    the store serves one request at a time, so requests can wait behind a
    replay. These defaults cover the typical case; a timeout loses nothing,
    since the Crazyflie still serves the request: results(), read() and
    scripts() give the outcome afterwards.

    Targets are ApiserviceEndpoint objects or endpoint paths such as
    'deck:bcCam', or for a script of a contract a ContractBinding or a
    ContractTarget, as scripts() lists it. name '' is the target's default
    script.
    """

    def __init__(self, apiservice):
        self._apiservice = apiservice
        # (session, version): the session whose contracts were
        # checked, and the (major, minor) it serves. One tuple, read once by
        # each call, since a disconnect clears it from the link thread.
        self._checked = None
        self.version = None
        # (session, _Limits), read once per connection
        self._limits_cache = None
        # Held from write_begin to the commit or abort: write sessions of
        # this Storage take turns rather than get busy answers
        self._session_lock = threading.Lock()
        apiservice._cf.disconnected.add_callback(self._disconnected)
        apiservice._cf.connection_lost.add_callback(self._disconnected)

    def _disconnected(self, *args):
        # The next connection reads the version and the limits again
        self._checked = None
        self.version = None
        self._limits_cache = None

    def stored(self, target, name='', *, every=False):
        """Start recording the script name of target, an ApiserviceEndpoint or a ContractBinding. See StoredScript."""
        return StoredScript(self, target, name, every=every)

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
        against the steps (UnexpectedResponseError on mismatch). With
        storage 0.2 the script is read in pages of whole steps, each
        answer with the CRC of the whole script: when the script is rewritten
        between two pages, it is read again once.
        """
        script_id = self._script_id(target, name)
        deadline = self._deadline(timeout)
        store, version = self._store_version(deadline)
        if version[1] < _STREAM_MINOR:
            data = self._cmd_bytes(store, 'storage.read', deadline, script_id)
            crc, steps = decode_read(data)
            self._check_read_crc(crc, data[4:])
            return steps
        for _ in range(2):
            steps = self._read_pages(store, deadline, script_id)
            if steps is not None:
                return steps
        raise UnexpectedResponseError('{} changed while it was being read, twice'.format(
            _script_label(_target_of(target, allow_path=True), name)))

    def delete(self, target, name='', timeout=None):
        """Delete a script. Deleting a script that does not exist is not an error.

        Works whether or not the target endpoint is online, so the scripts of
        a deck that is no longer attached can be deleted by its path. After
        a timeout or a dropped link, whether the script was deleted is
        unknown: the store may still serve the request, so check with
        scripts().
        """
        self._write(_target_of(target, allow_path=True), self._script_id(target, name), b'', timeout)

    def run(self, target, name='', timeout=None):
        """Run one script now. Returns RunResults with one ScriptResults.

        Raises ScriptNotFoundError when the script is not in the store. The
        store answers when the run ends: timeout defaults to
        DEFAULT_RUN_TIMEOUT. After a timeout the run goes on in the Crazyflie;
        results() gives its outcome once it has ended.
        """
        path = _target_of(target, allow_path=True)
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
        False) when the script never ran or is unknown.
        """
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

        The budget counts the scripts only. Their persistent storage is
        shared with persistent parameters and Lighthouse data, and a write
        needs room there for the old and the new script together until it
        replaces the old one: a write can therefore raise
        PersistentStorageFullError while free() still shows room. With
        storage 0.2, a script being written in a session counts with
        its new size from the start of the session.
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
        found = [contract for contract in store.contracts(self._remaining(deadline))
                 if contract.contract_id == STORE_CONTRACT]
        if not found:
            raise StoreVersionError('{} does not serve {}'.format(STORE_ENDPOINT, STORE_CONTRACT))
        contract = found[0]
        if contract.namespace != STORE_NAMESPACE:
            raise StoreVersionError('{} serves {} under {!r}, this library expects {!r}: update cflib'.format(
                STORE_ENDPOINT, STORE_CONTRACT, contract.namespace, STORE_NAMESPACE))
        if not any(contract.satisfies(ContractSpec(STORE_CONTRACT, major, minor)) for major, minor in STORE_VERSIONS):
            raise StoreVersionError('{} serves {} {}.{}, this library speaks {}: update cflib'.format(
                STORE_ENDPOINT, STORE_CONTRACT, contract.major, contract.minor,
                ' and '.join('{}.{}'.format(*version) for version in STORE_VERSIONS)))
        return contract.major, contract.minor

    def _limits(self, timeout=None):
        """The _Limits of the store, read once per connection"""
        deadline = self._deadline(timeout)
        return self._store_limits(*self._store_version(deadline), deadline)

    def _store_limits(self, store, version, deadline):
        cached = self._limits_cache
        if cached is not None and cached[0] is store._session:
            return cached[1]
        streams = version[1] >= _STREAM_MINOR
        max_script = self._get_int(store, 'storage.max_script', deadline)
        max_steps = self._get_int(store, 'storage.max_steps', deadline) if streams else None
        max_request = self._apiservice.info(self._remaining(deadline)).max_message
        store_max_request = store.status(self._remaining(deadline)).max_request
        # 0 means the endpoint did not say
        if store_max_request:
            max_request = min(max_request, store_max_request)
        max_chunk = min(_MAX_CHUNK_REQUEST, max_request) if streams else None
        limits = _Limits(max_script, min(_MAX_WRITE_REQUEST, max_request), max_steps, max_chunk, version)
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
        path = _target_of(target, allow_path=True)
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
        """The cf:stm32 endpoint, its contract checked once per connection"""
        return self._store_version(deadline)[0]

    def _store_version(self, deadline):
        """(cf:stm32 endpoint, (major, minor) of storage it serves), checked once per connection"""
        store = self._apiservice.endpoint(STORE_ENDPOINT, self._remaining(deadline))
        checked = self._checked
        if checked is None or checked[0] is not store._session:
            checked = (store._session, self._check_version(store, deadline))
            self._checked = checked
            self.version = checked[1]
        return store, checked[1]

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

    def _read_pages(self, store, deadline, script_id):
        """The steps of a script, read in pages by step index; None when its CRC changed between two pages"""
        crc = None
        data = b''
        steps = []
        while True:
            if len(steps) > 0xff:
                raise UnexpectedResponseError('storage.read gave more than 255 steps')
            page = self._cmd_bytes(store, 'storage.read', deadline, script_id + bytes((len(steps),)))
            page_crc, page_steps = decode_read(page)
            if crc is None:
                crc = page_crc
            elif page_crc != crc:
                return None
            if not page_steps:
                break
            data += page[4:]
            steps.extend(page_steps)
        self._check_read_crc(crc, data)
        return steps

    def _write(self, target, script_id, steps, timeout):
        deadline = self._deadline(timeout)
        store, version = self._store_version(deadline)
        if isinstance(target, ContractTarget) and version[1] < _CONTRACT_TARGET_MINOR:
            raise StoreVersionError('{} serves {} {}.{}, which cannot store a script for {}: update the Crazyflie '
                                    'firmware'.format(STORE_ENDPOINT, STORE_CONTRACT, *version, target))
        try:
            limits = self._store_limits(store, version, deadline) if steps else None
            if limits is not None and _WRITE_OVERHEAD + len(script_id) + len(steps) > limits.max_write:
                self._check_session_fits(target, script_id, steps, limits)
                self._write_session(store, deadline, script_id, steps, limits)
            else:
                self._until_not_busy(deadline, lambda: self._cmd_ok(store, 'storage.write', deadline,
                                                                    script_id + steps))
        except EndpointError as e:
            if e.code == ApiserviceErrorCode.COMMAND_REJECTED and e.detail == _TARGET_NOT_ONLINE:
                raise TargetOfflineError(e.code, e.detail, target) from None
            if e.code == ApiserviceErrorCode.COMMAND_REJECTED and e.detail == _TARGET_AMBIGUOUS:
                raise TargetAmbiguousError(e.code, e.detail, target) from None
            if e.code == ApiserviceErrorCode.COMMAND_REJECTED and e.detail == _STORAGE_FULL:
                raise StoreFullError(e.code, e.detail) from None
            if e.code == ApiserviceErrorCode.COMMAND_REJECTED and e.detail == _NO_ROOM:
                raise PersistentStorageFullError(e.code, e.detail) from None
            if e.code == ApiserviceErrorCode.COMMAND_REJECTED and e.detail == _NO_WRITE_SESSION:
                raise WriteSessionLostError(e.code, e.detail) from None
            raise

    def _check_session_fits(self, target, script_id, steps, limits):
        """Check, before a session opens, a script too large for one storage.write against the limits.

        The steps were checked when recorded, but maybe against the limits of
        an earlier connection.
        """
        label = _script_label(target, decode_script_id(script_id)[1])
        if not limits.streamed:
            raise MessageTooLargeError(
                'The storage.write request of {} is {} bytes, at most {}: {} serves {} {}.{}, which takes a script '
                'in one request'.format(label, _WRITE_OVERHEAD + len(script_id) + len(steps), limits.max_write,
                                        STORE_ENDPOINT, STORE_CONTRACT, *limits.version))
        if len(steps) > limits.max_script:
            raise MessageTooLargeError('{} is {} bytes, the store takes at most {}'.format(
                label, len(steps), limits.max_script))
        lengths = []
        offset = 0
        while offset < len(steps):
            lengths.append(1 + steps[offset])
            offset += lengths[-1]
        if len(lengths) > limits.max_steps:
            raise MessageTooLargeError('{} has {} steps, the store takes at most {}'.format(
                label, len(lengths), limits.max_steps))
        room = limits.max_chunk - _CHUNK_OVERHEAD
        for index, length in enumerate(lengths):
            if length > room:
                raise MessageTooLargeError('Step {} of {} is {} bytes, the store takes steps of at most {}'.format(
                    index, label, length, room))

    def _until_not_busy(self, deadline, call):
        """call(), sent again while the store answers BUSY, until the deadline"""
        while True:
            try:
                return call()
            except EndpointError as e:
                if e.code != ApiserviceErrorCode.BUSY:
                    raise
                if self._remaining(deadline) <= _BUSY_RETRY_INTERVAL:
                    raise ApiserviceBusyError('{} was still busy with another write at the timeout ({}); nothing '
                                              'was written'.format(STORE_ENDPOINT, e)) from None
            time.sleep(_BUSY_RETRY_INTERVAL)

    def _write_session(self, store, deadline, script_id, steps, limits):
        """Write steps in a session: write_begin, chunks of whole steps, write_commit"""
        if not self._session_lock.acquire(timeout=self._remaining(deadline)):
            raise ApiserviceBusyError('Another write session of this client was still open at the timeout; nothing '
                                      'was written')
        try:
            token = None
            commit_sent = False
            try:
                token = self._until_not_busy(deadline, lambda: store.cmd(
                    'storage.write_begin', script_id + struct.pack('<H', len(steps)), None,
                    self._remaining(deadline)))
                if isinstance(token, bool) or not isinstance(token, int) or not 0 < token <= 0xff:
                    bad, token = token, None
                    raise UnexpectedResponseError(
                        'storage.write_begin answered {!r}, expected a session token'.format(bad))
                for offset, chunk in _chunks(steps, limits.max_chunk - _CHUNK_OVERHEAD):
                    self._cmd_ok(store, 'storage.write_chunk', deadline, _CHUNK_HEAD.pack(token, offset) + chunk)
                commit_sent = True
                self._cmd_ok(store, 'storage.write_commit', deadline, struct.pack('<BI', token, zlib.crc32(steps)))
            except BaseException as e:
                if token is not None:
                    self._abort(store, token)
                if not commit_sent and isinstance(e, (ApiserviceTimeoutError, ApiserviceDisconnectedError)):
                    raise WriteInterruptedError(
                        'The write session timed out or lost its link before its commit: nothing was written, the '
                        'old script is kept ({})'.format(e)) from e
                raise
        finally:
            self._session_lock.release()

    @staticmethod
    def _abort(store, token):
        # Best effort: the store already ended the session if it answered an
        # error, and ends it by itself once it is idle for long enough. After
        # a commit that timed out, the abort is served after it, and is then
        # for a session that is no longer open: the store ignores it.
        try:
            store.cmd('storage.write_abort', token, ValueType.U8, _ABORT_TIMEOUT)
        except ApiserviceError:
            pass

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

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
Byte-level code for the API Service bridge (CRTP port 10).

This module has no dependency on a Crazyflie, so it can be tested on its own.
It contains:

* the API Service value encoding (type, len, data TLV) and its checks,
* builders for GET, SET and CMD requests and a parser for responses,
* a decoder for NOTIFY messages,
* the fragmenter and reassembler used on the tunnel channel (channel 2),
* the meta.contract entry decoder and the contract match rule,
* the encodings of API storage (contract storage): script IDs, steps, and the
  answers of storage.list, storage.read, storage.run and storage.results.
"""
import re
import struct
from enum import IntEnum
from typing import NamedTuple
from typing import Optional
from typing import Union

__author__ = 'Bitcraze AB'
__all__ = ['ValueType', 'TypedValue', 'UnknownValue', 'MessageKind',
           'ApiserviceErrorCode', 'ApiserviceResponse', 'ApiserviceError',
           'MalformedValueError', 'NO_ARG', 'encode_value', 'decode_value',
           'encode_path', 'build_get', 'build_set', 'build_cmd',
           'parse_response', 'decode_notify', 'fragment', 'Reassembler',
           'Contract', 'ContractSpec', 'parse_contract_spec', 'decode_contract',
           'CONTRACT_TRUSTED_WRITE', 'FRAGMENT_PAYLOAD_SIZE', 'MAX_FRAGMENTS', 'MAX_TUNNEL_MESSAGE',
           'Step', 'STEP_SECRET', 'STORE_ENDPOINT_PATH', 'MAX_TARGET_PATH', 'MAX_TARGET_CONTRACT_ID', 'MAX_SCRIPT_NAME',
           'check_script_name', 'check_step_path', 'ContractTarget', 'script_id_of',
           'encode_script_id', 'decode_script_id', 'encode_step', 'decode_step',
           'decode_steps',
           'encode_script', 'decode_script_list', 'decode_read', 'decode_results']

# Bytes of message carried by one channel 2 packet, after the header byte
FRAGMENT_PAYLOAD_SIZE = 29
# The fragment index has 7 bits
MAX_FRAGMENTS = 128
# The largest message the fragment format can carry
MAX_TUNNEL_MESSAGE = MAX_FRAGMENTS * FRAGMENT_PAYLOAD_SIZE

_LAST_FRAGMENT = 0x80
_INDEX_MASK = 0x7f


class ApiserviceError(Exception):
    """Base class for every error raised by cf.apiservice"""


class MalformedValueError(ApiserviceError):
    """Bytes received from the Crazyflie break the API Service encoding rules"""


class ValueType(IntEnum):
    """API Service value type codes"""
    NULL = 0x00
    BOOL = 0x01
    U8 = 0x10
    I8 = 0x11
    U16 = 0x12
    I16 = 0x13
    U32 = 0x14
    I32 = 0x15
    U64 = 0x16
    I64 = 0x17
    STRING = 0x20
    BYTES = 0x21


class MessageKind(IntEnum):
    """API Service message kinds"""
    GET = 0x01
    SET = 0x02
    CMD = 0x03
    OK = 0x80
    VALUE = 0x81
    ERROR = 0x82
    NOTIFY = 0xc0


class ApiserviceErrorCode(IntEnum):
    """Error codes carried by an API Service ERROR response"""
    MALFORMED_MESSAGE = 0x01
    UNKNOWN_OPERATION = 0x02
    UNKNOWN_PATH = 0x03
    UNSUPPORTED_VALUE_TYPE = 0x04
    INVALID_VALUE = 0x05
    OPERATION_NOT_SUPPORTED = 0x06
    COMMAND_REJECTED = 0x07
    BUSY = 0x08
    INTERNAL_ERROR = 0x09
    # Produced by the Crazyflie, never by the endpoint: a SET or CMD under a
    # trusted-write contract came over an untrusted link (the radio)
    ACCESS_DENIED = 0x0a


class UnknownValue(NamedTuple):
    """A value whose type code this library does not know"""
    type_code: int
    data: bytes


class TypedValue(NamedTuple):
    """A value with its wire type.

    type is a ValueType, or a plain int for an unknown type code (the value is
    then an UnknownValue).
    """
    type: Union[ValueType, int]
    value: object


class ApiserviceResponse(NamedTuple):
    """A parsed API Service response.

    value is set for VALUE, error_code and detail for ERROR. error_code is a
    ApiserviceErrorCode, or a plain int for a code this library does not know.
    """
    kind: int
    request_id: int
    value: Optional[TypedValue] = None
    error_code: Optional[Union[ApiserviceErrorCode, int]] = None
    detail: Optional[str] = None


class _NoArg:
    def __repr__(self):
        return 'NO_ARG'


# Marks a CMD without argument. None is a value: it is sent as null.
NO_ARG = _NoArg()

# struct format and byte length of the integer types
_INT_FORMATS = {
    ValueType.U8: '<B',
    ValueType.I8: '<b',
    ValueType.U16: '<H',
    ValueType.I16: '<h',
    ValueType.U32: '<I',
    ValueType.I32: '<i',
    ValueType.U64: '<Q',
    ValueType.I64: '<q',
}

_INT_RANGES = {}
for _t, _f in _INT_FORMATS.items():
    _bits = struct.calcsize(_f) * 8
    if _f[1].isupper():
        _INT_RANGES[_t] = (0, (1 << _bits) - 1)
    else:
        _INT_RANGES[_t] = (-(1 << (_bits - 1)), (1 << (_bits - 1)) - 1)

_FIXED_LENGTHS = {ValueType.NULL: 0, ValueType.BOOL: 1}
_FIXED_LENGTHS.update({t: struct.calcsize(f) for t, f in _INT_FORMATS.items()})

_MAX_TLV_DATA = 0xff


def _tlv(type_code, data):
    if len(data) > _MAX_TLV_DATA:
        raise ValueError('Value is {} bytes, an API Service value holds at most {}'.format(
            len(data), _MAX_TLV_DATA))
    return bytes((type_code, len(data))) + bytes(data)


def _encode_string(value):
    data = value.encode('utf-8')
    if b'\x00' in data:
        raise ValueError('API Service strings cannot contain NUL')
    return data


def _infer_type(value):
    if value is None:
        return ValueType.NULL
    if isinstance(value, bool):
        return ValueType.BOOL
    if isinstance(value, int):
        raise TypeError('An int needs its wire type: pass value_type, for example ValueType.U8')
    if isinstance(value, str):
        return ValueType.STRING
    if isinstance(value, (bytes, bytearray)):
        return ValueType.BYTES
    raise TypeError('Cannot send a {} as an API Service value'.format(type(value).__name__))


def encode_value(value, value_type=None):
    """Encode one value as a type, len, data TLV.

    Without value_type the wire type is inferred from the Python type: None,
    bool, str, bytes, bytearray and UnknownValue. An int has no inferred type
    and raises TypeError. With value_type the value must fit the type, or
    ValueError is raised.
    """
    if isinstance(value, UnknownValue):
        if value_type is not None and value_type != value.type_code:
            raise ValueError('UnknownValue has type code {}, not {}'.format(value.type_code, value_type))
        if not 0 <= value.type_code <= 0xff:
            raise ValueError('Type code must be 0..255')
        return _tlv(value.type_code, value.data)

    if value_type is None:
        value_type = _infer_type(value)
    value_type = ValueType(value_type)

    if value_type == ValueType.NULL:
        if value is not None:
            raise TypeError('ValueType.NULL only takes None')
        return _tlv(value_type, b'')

    if value_type == ValueType.BOOL:
        if not isinstance(value, int):
            raise TypeError('ValueType.BOOL takes a bool')
        if value not in (0, 1):
            raise ValueError('{} is not a bool'.format(value))
        return _tlv(value_type, bytes((int(value),)))

    if value_type in _INT_FORMATS:
        if not isinstance(value, int):
            raise TypeError('{} takes an int, not {}'.format(value_type.name, type(value).__name__))
        low, high = _INT_RANGES[value_type]
        if not low <= value <= high:
            raise ValueError('{} does not fit in {} ({}..{})'.format(value, value_type.name, low, high))
        return _tlv(value_type, struct.pack(_INT_FORMATS[value_type], value))

    if value_type == ValueType.STRING:
        if not isinstance(value, str):
            raise TypeError('ValueType.STRING takes a str')
        return _tlv(value_type, _encode_string(value))

    # ValueType.BYTES
    if not isinstance(value, (bytes, bytearray)):
        raise TypeError('ValueType.BYTES takes bytes or bytearray')
    return _tlv(value_type, bytes(value))


def _decode_tlv(buf, offset):
    """Decode the TLV at offset. Return (TypedValue, offset after it)."""
    if len(buf) - offset < 2:
        raise MalformedValueError('Value is shorter than its type and len bytes')
    type_code = buf[offset]
    length = buf[offset + 1]
    start = offset + 2
    end = start + length
    if end > len(buf):
        raise MalformedValueError('Value len {} extends past the message'.format(length))
    data = bytes(buf[start:end])

    try:
        value_type = ValueType(type_code)
    except ValueError:
        return TypedValue(type_code, UnknownValue(type_code, data)), end

    expected = _FIXED_LENGTHS.get(value_type)
    if expected is not None and length != expected:
        raise MalformedValueError('{} value has len {}, expected {}'.format(value_type.name, length, expected))

    if value_type == ValueType.NULL:
        value = None
    elif value_type == ValueType.BOOL:
        if data[0] > 1:
            raise MalformedValueError('Bool value 0x{:02x} is not 0 or 1'.format(data[0]))
        value = data[0] == 1
    elif value_type in _INT_FORMATS:
        value = struct.unpack(_INT_FORMATS[value_type], data)[0]
    elif value_type == ValueType.STRING:
        if b'\x00' in data:
            raise MalformedValueError('String value contains NUL')
        try:
            value = data.decode('utf-8')
        except UnicodeDecodeError as e:
            raise MalformedValueError('String value is not valid UTF-8: {}'.format(e)) from None
    else:  # ValueType.BYTES
        value = data

    return TypedValue(value_type, value), end


def decode_value(buf):
    """Decode exactly one TLV. Trailing bytes are malformed."""
    typed, end = _decode_tlv(bytes(buf), 0)
    if end != len(buf):
        raise MalformedValueError('{} bytes after the value'.format(len(buf) - end))
    return typed


def encode_path(path):
    """Encode a path as path_len:u8 followed by its ASCII bytes"""
    if not isinstance(path, str):
        raise TypeError('Path must be a str')
    try:
        data = path.encode('ascii')
    except UnicodeEncodeError:
        raise ValueError('Path must be ASCII: {!r}'.format(path)) from None
    if not data:
        raise ValueError('Path cannot be empty')
    if b'\x00' in data:
        raise ValueError('Path cannot contain NUL')
    if len(data) > 0xff:
        raise ValueError('Path is longer than 255 bytes')
    return bytes((len(data),)) + data


def _decode_path(buf, offset):
    """Decode the path_len and path at offset. Return (path, offset after it)."""
    if offset >= len(buf):
        raise MalformedValueError('Message ends before the path length')
    length = buf[offset]
    start = offset + 1
    end = start + length
    if end > len(buf):
        raise MalformedValueError('Path len {} extends past the message'.format(length))
    data = bytes(buf[start:end])
    if not data:
        raise MalformedValueError('Path is empty')
    if b'\x00' in data:
        raise MalformedValueError('Path contains NUL')
    try:
        path = data.decode('ascii')
    except UnicodeDecodeError:
        raise MalformedValueError('Path is not ASCII: {!r}'.format(data)) from None
    return path, end


def _request(kind, request_id, path):
    if not 0 <= request_id <= 0xff:
        raise ValueError('Request ID must be 0..255')
    return bytes((kind, request_id)) + encode_path(path)


def build_get(request_id, path):
    """Build a GET request"""
    return _request(MessageKind.GET, request_id, path)


def build_set(request_id, path, value, value_type=None):
    """Build a SET request. See encode_value() for value and value_type."""
    return _request(MessageKind.SET, request_id, path) + encode_value(value, value_type)


def build_cmd(request_id, path, arg=NO_ARG, arg_type=None):
    """Build a CMD request, with an argument unless arg is NO_ARG"""
    message = _request(MessageKind.CMD, request_id, path)
    if arg is not NO_ARG:
        message += encode_value(arg, arg_type)
    return message


def parse_response(message):
    """Parse an API Service response (OK, VALUE or ERROR).

    Other kinds are returned with only kind and request_id set, so the caller
    can decide what to do with them. Raises MalformedValueError when the bytes
    break the API Service rules.
    """
    message = bytes(message)
    if len(message) < 2:
        raise MalformedValueError('Response is shorter than kind and request ID')
    kind = message[0]
    request_id = message[1]

    if kind == MessageKind.OK:
        if len(message) != 2:
            raise MalformedValueError('{} bytes after OK'.format(len(message) - 2))
        return ApiserviceResponse(kind, request_id)

    if kind == MessageKind.VALUE:
        return ApiserviceResponse(kind, request_id, value=decode_value(message[2:]))

    if kind == MessageKind.ERROR:
        if len(message) < 4:
            raise MalformedValueError('ERROR is shorter than its code and detail length')
        code = message[2]
        detail_len = message[3]
        if 4 + detail_len != len(message):
            raise MalformedValueError('ERROR detail_len {} does not match the {} bytes left'.format(
                detail_len, len(message) - 4))
        try:
            code = ApiserviceErrorCode(code)
        except ValueError:
            pass
        # The detail is diagnostic text only: never fail on it
        detail = message[4:].decode('utf-8', errors='replace')
        return ApiserviceResponse(kind, request_id, error_code=code, detail=detail)

    return ApiserviceResponse(kind, request_id)


def decode_notify(message):
    """Decode a NOTIFY message: kind 0xc0, path_len, path, then one value.

    A NOTIFY has no request ID. Returns (path, TypedValue). Raises
    MalformedValueError when the bytes break the API Service rules, trailing bytes
    included.
    """
    message = bytes(message)
    if not message or message[0] != MessageKind.NOTIFY:
        raise MalformedValueError('Not a NOTIFY message')
    path, offset = _decode_path(message, 1)
    typed, end = _decode_tlv(message, offset)
    if end != len(message):
        raise MalformedValueError('{} bytes after the NOTIFY value'.format(len(message) - end))
    return path, typed


def fragment(message):
    """Cut a message into channel 2 packet payloads, header byte included"""
    message = bytes(message)
    if not message:
        raise ValueError('Cannot send an empty message')
    if len(message) > MAX_TUNNEL_MESSAGE:
        raise ValueError('Message of {} bytes is over the {} bytes the tunnel can carry'.format(
            len(message), MAX_TUNNEL_MESSAGE))
    chunks = [message[i:i + FRAGMENT_PAYLOAD_SIZE] for i in range(0, len(message), FRAGMENT_PAYLOAD_SIZE)]
    packets = []
    for index, chunk in enumerate(chunks):
        header = index
        if index == len(chunks) - 1:
            header |= _LAST_FRAGMENT
        packets.append(bytes((header,)) + chunk)
    return packets


class Reassembler:
    """Rebuild channel 2 messages from their fragments.

    Index 0 always starts a new message and drops a partial one. Any other
    unexpected index drops the partial message, and packets are ignored until
    the next index 0.
    """

    def __init__(self):
        self._buffer = None
        self._expected = 0
        # Number of partial messages dropped, for diagnostics
        self.dropped = 0

    def reset(self):
        """Drop any partial message"""
        if self._buffer is not None:
            self.dropped += 1
        self._buffer = None
        self._expected = 0

    def feed(self, packet):
        """Feed one packet payload. Return the message when it is complete."""
        packet = bytes(packet)
        if not packet:
            return None
        header = packet[0]
        index = header & _INDEX_MASK

        if index == 0:
            self.reset()
            self._buffer = bytearray()
        elif self._buffer is None:
            return None
        elif index != self._expected:
            self.reset()
            return None

        self._buffer += packet[1:]
        self._expected = index + 1

        if header & _LAST_FRAGMENT:
            message = bytes(self._buffer)
            self._buffer = None
            self._expected = 0
            return message
        return None


# API storage (contract storage on endpoint cf:stm32)

# Step flags bit 0: the value is secret and is masked on read-back
STEP_SECRET = 0x01
# The endpoint that serves the store. Scripts cannot target it.
STORE_ENDPOINT_PATH = 'cf:stm32'
# Longest endpoint path a script ID can hold
MAX_TARGET_PATH = 27
# Longest contract ID of a contract target, in bytes (storage 0.3)
MAX_TARGET_CONTRACT_ID = 24
# Longest script name, in bytes, for new scripts. A validation limit, not a
# wire one: script IDs from the store are decoded whatever their name length.
MAX_SCRIPT_NAME = 40

_TARGET_ENDPOINT = 0x00
# A contract target for the one endpoint that serves the contract, or for every one
_TARGET_CONTRACT_ONE = 0x01
_TARGET_CONTRACT_EVERY = 0x02
_SCRIPT_NAME_RE = re.compile(r'[a-z0-9_.]*\Z')
_STEP_KINDS = (MessageKind.SET, MessageKind.CMD)
_LIST_RECORD_TAIL = struct.Struct('<IH')
_RESULT_RECORD = struct.Struct('<BBBB')


class Step(NamedTuple):
    """One step of a stored script.

    kind is MessageKind.SET or MessageKind.CMD. value is the plain Python
    value, or NO_ARG for a CMD without argument. value_type is the wire type
    of the value, None for NO_ARG. A secret step with a value, read back from
    the store, has value and value_type None: the store never gives secret
    values back. A secret CMD without argument reads back as NO_ARG.
    """
    kind: int
    path: str
    value: object
    secret: bool = False
    value_type: Optional[Union[ValueType, int]] = None

    def _value_text(self):
        # A secret value is never shown, whether it is known or masked
        return '<secret>' if self.secret else repr(self.value)

    def __str__(self):
        if self.kind == MessageKind.SET:
            text = 'SET {} = '.format(self.path)
        else:
            text = 'CMD {}'.format(self.path)
            if self.value is not NO_ARG:
                text += ' '
        if self.value is not NO_ARG:
            text += self._value_text()
            if isinstance(self.value_type, ValueType) and self.value_type in _INT_FORMATS:
                text += ' ({})'.format(self.value_type.name)
        if self.secret:
            text += ' [secret]'
        return text

    def __repr__(self):
        value = repr(self.value) if self.value is NO_ARG else self._value_text()
        return 'Step(kind={!r}, path={!r}, value={}, secret={!r}, value_type={!r})'.format(
            self.kind, self.path, value, self.secret, self.value_type)


class ContractTarget(NamedTuple):
    """A contract target of a script: the endpoints that serve this contract.

    The store sends the script to an endpoint that serves contract_id at the
    same major and at least this minor, with the namespace it mounts the
    contract at before each step's path. Written with storage 0.3.

    With every False, the script is for the one endpoint that serves the
    contract, such as a deck's WiFi settings, which must not go to two decks:
    while several serve it, the store does not write it (TargetAmbiguousError)
    nor run it (its steps get ENOTUNIQ). With every True, it is for each
    endpoint that serves the contract, such as two LED decks. every is part
    of the script ID: the same contract and name with the other value is
    another script.
    """
    contract_id: str
    major: int
    minor: int
    every: bool = False

    def __str__(self):
        text = 'contract {}@{}.{}'.format(self.contract_id, self.major, self.minor)
        return text + ' on every endpoint' if self.every else text


def check_script_name(name):
    """Check the name of a new script: [a-z0-9_.], at most 40 bytes. '' is the default script."""
    if not isinstance(name, str):
        raise TypeError('Script name must be a str')
    if not _SCRIPT_NAME_RE.match(name):
        raise ValueError('Script name {!r} can only hold a-z, 0-9, _ and .'.format(name))
    if len(name) > MAX_SCRIPT_NAME:
        raise ValueError('Script name {!r} is {} bytes, at most {}'.format(name, len(name), MAX_SCRIPT_NAME))


def check_step_path(path):
    """Check the path of a stored step: printable ASCII (0x20..0x7e). Raises ValueError."""
    encode_path(path)
    if any(not 0x20 <= ord(c) <= 0x7e for c in path):
        raise ValueError('Step path {!r} must be printable ASCII'.format(path))


def encode_script_id(target, name=''):
    """Encode the script ID of the script name of target.

    target is an endpoint path, printable ASCII (0x20..0x7e), 1 to 27 bytes,
    and not the store's own endpoint cf:stm32; or a ContractTarget, whose
    contract ID is printable ASCII, 1 to 24 bytes, and whose version numbers
    are 0 to 255. Raises ValueError otherwise.
    """
    check_script_name(name)
    if isinstance(target, ContractTarget):
        contract_id = encode_path(target.contract_id)
        if len(contract_id) - 1 > MAX_TARGET_CONTRACT_ID:
            raise ValueError('Contract ID {!r} is longer than {} bytes'.format(
                target.contract_id, MAX_TARGET_CONTRACT_ID))
        if any(c < 0x20 or c > 0x7e for c in contract_id[1:]):
            raise ValueError('Contract ID {!r} must be printable ASCII'.format(target.contract_id))
        if not (0 <= target.major <= 0xff and 0 <= target.minor <= 0xff):
            raise ValueError('Contract versions are 0..255: {}'.format(target))
        if not isinstance(target.every, bool):
            raise TypeError('ContractTarget.every must be a bool, not {}'.format(type(target.every).__name__))
        return script_id_of(target, name)
    path = encode_path(target)
    if len(path) - 1 > MAX_TARGET_PATH:
        raise ValueError('Endpoint path {!r} is longer than {} bytes'.format(target, MAX_TARGET_PATH))
    if any(c < 0x20 or c > 0x7e for c in path[1:]):
        raise ValueError('Endpoint path {!r} must be printable ASCII'.format(target))
    if target == STORE_ENDPOINT_PATH:
        raise ValueError('Scripts cannot target the store itself ({})'.format(STORE_ENDPOINT_PATH))
    return script_id_of(target, name)


def script_id_of(target, name):
    """The script ID bytes of a decoded (target, name), endpoint or contract target.

    Unlike encode_script_id() it does not check the rules for new scripts.
    """
    name = name.encode('ascii')
    if isinstance(target, ContractTarget):
        contract_id = target.contract_id.encode('ascii')
        target_type = _TARGET_CONTRACT_EVERY if target.every else _TARGET_CONTRACT_ONE
        head = bytes((target_type, len(contract_id))) + contract_id + bytes((target.major, target.minor))
    else:
        head = bytes((_TARGET_ENDPOINT,)) + encode_path(target)
    return head + bytes((len(name),)) + name


def decode_script_id(buf, offset=0):
    """Decode the script ID at offset. Returns (target, name, offset after it).

    target is the endpoint path, or a ContractTarget for a contract target:
    [0x01 or 0x02, id_len, contract_id, major, minor, name_len, name], 0x02
    for every endpoint. Any other
    target type cannot be delimited and is malformed. The name and target
    rules for new scripts are not checked: a newer firmware may allow longer
    names or other characters, and its scripts still decode.
    """
    buf = bytes(buf)
    if offset >= len(buf):
        raise MalformedValueError('Script ID is missing')
    if buf[offset] in (_TARGET_CONTRACT_ONE, _TARGET_CONTRACT_EVERY):
        every = buf[offset] == _TARGET_CONTRACT_EVERY
        contract_id, offset = _decode_path(buf, offset + 1)
        if offset + 2 > len(buf):
            raise MalformedValueError('Contract target {} ends before its version'.format(contract_id))
        target = ContractTarget(contract_id, buf[offset], buf[offset + 1], every)
        offset += 2
    elif buf[offset] == _TARGET_ENDPOINT:
        target, offset = _decode_path(buf, offset + 1)
    else:
        raise MalformedValueError('Script ID has unknown target type 0x{:02x}'.format(buf[offset]))
    if offset >= len(buf):
        raise MalformedValueError('Script ID ends before its name length')
    name_len = buf[offset]
    end = offset + 1 + name_len
    if end > len(buf):
        raise MalformedValueError('Script name len {} extends past the message'.format(name_len))
    try:
        name = buf[offset + 1:end].decode('ascii')
    except UnicodeDecodeError:
        raise MalformedValueError('Script name is not ASCII') from None
    return target, name, end


_SEGMENT = r'[A-Za-z0-9][A-Za-z0-9_]*'
_SEGMENT_RE = re.compile(_SEGMENT)
_DOTTED_RE = re.compile(r'{0}(\.{0})*'.format(_SEGMENT))
_CONTRACT_SPEC_RE = re.compile(r'({0}(?:\.{0})*)@(\d+)(?:\.(\d+))?'.format(_SEGMENT))

# Flag of a contract: SET and CMD requests under its namespace are only
# served over a trusted link (USB). The other bits are reserved.
CONTRACT_TRUSTED_WRITE = 0x01


class ContractSpec(NamedTuple):
    """A contract a client asks for: an ID and the lowest version it needs"""
    contract_id: str
    major: int
    minor: int

    def __str__(self):
        return '{}@{}.{}'.format(self.contract_id, self.major, self.minor)


class Contract(NamedTuple):
    """One entry of meta.contract: a contract mounted at a namespace.

    flags holds the bits as the endpoint sent them, unknown ones included.
    """
    namespace: str
    contract_id: str
    major: int
    minor: int
    flags: int = 0

    def __str__(self):
        return '{}@{}.{} at {}{}'.format(self.contract_id, self.major, self.minor, self.namespace,
                                         ' (trusted-write)' if self.trusted_write else '')

    @property
    def trusted_write(self):
        """True when SET and CMD under the namespace need a trusted link (USB)"""
        return bool(self.flags & CONTRACT_TRUSTED_WRITE)

    def satisfies(self, spec):
        """True when this contract serves the one spec asks for.

        Same ID and same major, and a minor at least the requested one. A
        major 0 contract matches only its exact minor, as semver treats 0.x.
        """
        if self.contract_id != spec.contract_id or self.major != spec.major:
            return False
        if self.major == 0:
            return self.minor == spec.minor
        return self.minor >= spec.minor


def parse_contract_spec(spec):
    """Parse 'id@major.minor', or 'id@major' for minor 0, into a ContractSpec.

    A ContractSpec is returned as is. Raises ValueError for anything else.
    """
    if isinstance(spec, ContractSpec):
        return spec
    if not isinstance(spec, str):
        raise TypeError('A contract is a str such as \'wifi@1.0\'')
    match = _CONTRACT_SPEC_RE.fullmatch(spec)
    if match is None:
        raise ValueError('{!r} is not a contract such as \'wifi@1.0\''.format(spec))
    major = int(match.group(2))
    minor = int(match.group(3) or 0)
    if major > 0xff or minor > 0xff:
        raise ValueError('Contract versions are 0..255: {!r}'.format(spec))
    return ContractSpec(match.group(1), major, minor)


def _decode_entry_string(data, offset, what, pattern):
    if offset >= len(data):
        raise MalformedValueError('Contract entry ends before its {} length'.format(what))
    length = data[offset]
    start = offset + 1
    end = start + length
    if length == 0:
        raise MalformedValueError('The {} of a contract entry is empty'.format(what))
    if end > len(data):
        raise MalformedValueError('The {} of a contract entry extends past the entry'.format(what))
    raw = bytes(data[start:end])
    try:
        text = raw.decode('ascii')
    except UnicodeDecodeError:
        raise MalformedValueError('The {} of a contract entry is not ASCII: {!r}'.format(what, raw)) from None
    if pattern.fullmatch(text) is None:
        raise MalformedValueError('The {} of a contract entry has invalid syntax: {!r}'.format(what, text))
    return text, end


def decode_contract(data):
    """Decode the bytes value of CMD meta.contract into a Contract.

    namespace_len, namespace, contract_id_len, contract_id, major:u8, minor:u8,
    flags:u8. Raises MalformedValueError when the entry breaks the API Service
    rules, trailing bytes included.
    """
    data = bytes(data)
    namespace, offset = _decode_entry_string(data, 0, 'namespace', _SEGMENT_RE)
    contract_id, offset = _decode_entry_string(data, offset, 'contract ID', _DOTTED_RE)
    if offset + 3 > len(data):
        raise MalformedValueError('The contract entry of {} ends before its version and flags'.format(contract_id))
    if offset + 3 != len(data):
        raise MalformedValueError('{} bytes after the contract entry'.format(len(data) - offset - 3))
    return Contract(namespace, contract_id, data[offset], data[offset + 1], data[offset + 2])


def encode_step(request):
    """Encode a step from its API Service request (SET or CMD).

    Byte 1 of the request holds the step flags (STEP_SECRET), as build_set()
    and build_cmd() put it with request_id=flags.
    """
    request = bytes(request)
    check_step_path(decode_step(request).path)
    if len(request) > 0xff:
        raise ValueError('Step is {} bytes, a step holds at most 255'.format(len(request)))
    return bytes((len(request),)) + request


def decode_step(request, mask_secret=False):
    """Decode a step from its bytes after the len byte (kind .. end of TLV).

    With mask_secret, the value of a secret step comes back as None, as the
    store gives it on read-back (it replaces the TLV by a null TLV). A secret
    CMD without argument has nothing to mask and keeps NO_ARG.
    """
    request = bytes(request)
    if len(request) < 3:
        raise MalformedValueError('Step is shorter than kind, flags and path')
    kind, flags = request[0], request[1]
    if kind not in _STEP_KINDS:
        raise MalformedValueError('Step kind 0x{:02x} is not SET or CMD'.format(kind))
    if flags & ~STEP_SECRET:
        raise MalformedValueError('Step flags 0x{:02x} have unknown bits'.format(flags))
    secret = bool(flags & STEP_SECRET)
    path, offset = _decode_path(request, 2)
    if offset == len(request):
        if kind == MessageKind.SET:
            raise MalformedValueError('SET step {} has no value'.format(path))
        typed = None
    else:
        typed, end = _decode_tlv(request, offset)
        if end != len(request):
            raise MalformedValueError('{} bytes after the value of step {}'.format(len(request) - end, path))
    kind = MessageKind(kind)
    if typed is None:
        return Step(kind, path, NO_ARG, secret, None)
    if secret and mask_secret:
        return Step(kind, path, None, True, None)
    return Step(kind, path, typed.value, secret, typed.type)


def decode_steps(buf, mask_secret=True):
    """Decode a sequence of steps, as storage.read gives them"""
    buf = bytes(buf)
    steps = []
    offset = 0
    while offset < len(buf):
        end = offset + 1 + buf[offset]
        if end > len(buf):
            raise MalformedValueError('Step len {} extends past the steps'.format(buf[offset]))
        steps.append(decode_step(buf[offset + 1:end], mask_secret))
        offset = end
    return steps


def encode_script(target, name, steps):
    """The storage.write argument: script ID followed by the steps bytes"""
    return encode_script_id(target, name) + bytes(steps)


def decode_script_list(buf):
    """Decode a storage.list answer. Returns a list of (target, name, crc, size)."""
    buf = bytes(buf)
    records = []
    offset = 0
    while offset < len(buf):
        target, name, offset = decode_script_id(buf, offset)
        if offset + _LIST_RECORD_TAIL.size > len(buf):
            raise MalformedValueError('storage.list record for {} is cut short'.format(target))
        crc, size = _LIST_RECORD_TAIL.unpack_from(buf, offset)
        offset += _LIST_RECORD_TAIL.size
        records.append((target, name, crc, size))
    return records


def decode_read(buf):
    """Decode a storage.read answer. Returns (crc, list of Step), secret values masked.

    The CRC covers the steps as returned (masked); Storage.read() checks it.
    """
    buf = bytes(buf)
    if len(buf) < 4:
        raise MalformedValueError('storage.read answer is shorter than its CRC')
    crc = struct.unpack_from('<I', buf)[0]
    return crc, decode_steps(buf[4:])


def decode_results(buf):
    """Decode results groups (storage.run, storage.results).

    Returns a list of (target, name, records), with records a list of
    (step, endpoint_id, status, api_error) tuples.
    """
    buf = bytes(buf)
    groups = []
    offset = 0
    while offset < len(buf):
        target, name, offset = decode_script_id(buf, offset)
        if offset >= len(buf):
            raise MalformedValueError('Results of {} end before their count'.format(target))
        count = buf[offset]
        offset += 1
        if offset + count * _RESULT_RECORD.size > len(buf):
            raise MalformedValueError('Results of {} are cut short'.format(target))
        records = [_RESULT_RECORD.unpack_from(buf, offset + i * _RESULT_RECORD.size) for i in range(count)]
        offset += count * _RESULT_RECORD.size
        groups.append((target, name, records))
    return groups

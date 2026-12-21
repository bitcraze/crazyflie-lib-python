---
title: API Service endpoints
page_id: apiservice_endpoints
---

Some devices on a Crazyflie, such as the WiFi Camera Deck, have settings and commands of their own. They serve them
through the API Service protocol (`api`), and the Crazyflie makes them available on CRTP port 10, the
API Service bridge. Each such device is an *API Service endpoint*, named by a path such as `deck:bcCam`. Inside an endpoint,
values are named by paths too, such as `camera.jpeg_quality`.

In the library the endpoints are reached through `cf.apiservice`. The API Service bridge needs a Crazyflie firmware with
CRTP protocol version 13.1 or later. With an older firmware the list of endpoints is empty.

An example is in [examples/apiservice/apiservice_endpoints.py](https://github.com/bitcraze/crazyflie-lib-python/blob/master/examples/apiservice/apiservice_endpoints.py).
It prints the endpoints and reads or writes a path on one of them.
[examples/apiservice/apiservice_notify.py](https://github.com/bitcraze/crazyflie-lib-python/blob/master/examples/apiservice/apiservice_notify.py)
prints the changes an endpoint reports, see [Change notifications](#change-notifications).
[examples/apiservice/apiservice_contracts.py](https://github.com/bitcraze/crazyflie-lib-python/blob/master/examples/apiservice/apiservice_contracts.py)
lists the contracts the endpoints serve and reads a path through one, see [Contracts](#contracts).
[examples/apiservice/stored_camera_settings.py](https://github.com/bitcraze/crazyflie-lib-python/blob/master/examples/apiservice/stored_camera_settings.py)
stores WiFi Camera Deck settings in the Crazyflie, see [Stored settings](#stored-settings-api-storage).
[examples/apiservice/wifi_connect.py](https://github.com/bitcraze/crazyflie-lib-python/blob/master/examples/apiservice/wifi_connect.py)
connects the WiFi Camera Deck to a WiFi network with `cf.wifi`, see [WiFi](#wifi). It scans, lets the user pick a network
and enter its password, sends the credentials to the deck, joins the network and prints the IP settings.
[examples/apiservice/wifi_disconnect.py](https://github.com/bitcraze/crazyflie-lib-python/blob/master/examples/apiservice/wifi_disconnect.py)
makes the deck leave the network.

## Usage

```python
import cflib.crtp
from cflib.crazyflie import Crazyflie
from cflib.crazyflie.syncCrazyflie import SyncCrazyflie

cflib.crtp.init_drivers()

with SyncCrazyflie(uri, cf=Crazyflie(rw_cache='./cache')) as scf:
    apiservice = scf.cf.apiservice
    for ep in apiservice.endpoints():
        print(ep.id, ep.path, ep.is_ready())

    cam = apiservice.endpoint('deck:bcCam')
    quality = cam.get_typed('camera.jpeg_quality')   # TypedValue(type, value)
    print(quality.value)
    cam.set('camera.jpeg_quality', 80, quality.type)   # ints need their wire type
```

Reading the type first with `get_typed()` lets a script set an integer path without hard-coding its width.

## API

The calls block and raise an exception on failure, with a timeout on every call.

### `cf.apiservice`

| Method | Description |
|--------|-------------|
| `endpoints(timeout=None)` | The list of `ApiserviceEndpoint` of this connection. |
| `endpoint(path, timeout=None)` | The endpoint with this path, for example `'deck:bcCam'`. Raises `UnknownEndpointError`. |
| `contract(contract, timeout=None)` | The `ContractBinding` of the one endpoint and namespace that serves a contract, for example `'wifi@1.0'`. See [Contracts](#contracts). |
| `find_contracts(contract, timeout=None)` | Every `ContractBinding` that serves a contract, on every endpoint. |
| `contracts(timeout=None)` | A `ContractBinding` for every contract of every endpoint. `ApiserviceEndpoint.contracts()` returns `Contract` objects instead. |
| `refresh_contracts()` | Forget the contracts read on this connection, so that the next search reads them again. |
| `info(timeout=None)` | `BridgeInfo(count, catalog_crc, max_in_flight, max_message)`, or `None` when the Crazyflie has no API Service bridge. |
| `default_timeout` | Timeout of every call that does not give one, in seconds. 3 s by default. |
| `storage` | The API storage of the Crazyflie, see [Stored settings](#stored-settings-api-storage). |

The list of endpoints is read the first time it is needed on a connection, not when connecting, so a script that
does not use API Service endpoints pays nothing. It is kept until the connection ends.

### `ApiserviceEndpoint`

| Member | Description |
|--------|-------------|
| `id`, `path` | Catalog ID and path of the endpoint. |
| `is_ready(timeout=None)` | `True` when the endpoint can take requests. A deck can be listed but not ready yet. |
| `status(timeout=None)` | `EndpointStatus(ready, max_request, max_response)`. The limits are the endpoint's own, in bytes. |
| `get(path, timeout=None)` | Read a path. Returns the plain Python value. |
| `get_typed(path, timeout=None)` | Read a path. Returns a `TypedValue(type, value)`, which also holds the wire type. |
| `set(path, value, value_type=None, timeout=None, *, stored=False, secret=False)` | Write a path. See [Values](#values) for `value_type`. With `stored=True` the value is also stored in the Crazyflie, see [Storing a single setting](#storing-a-single-setting). |
| `unstore(path, timeout=None)` | Delete the value stored for `path` by `set(..., stored=True)`. |
| `cmd(path, arg=NO_ARG, arg_type=None, timeout=None)` | Run a command, with an optional argument. Returns its value, or `None`. |
| `request_raw(message, timeout=None)` | Send any API Service request as bytes. The library sets byte 1, the request ID. Returns the whole response. |
| `submit(message, callback)` | Non-blocking version of `request_raw()`, see below. |
| `notified` | `Caller` of the change notifications, see [Change notifications](#change-notifications). |
| `notify_lost` | `Caller` of the lost notification reports. |
| `set_notify(enabled, timeout=None)` | Turn the forwarding of this endpoint's notifications on or off. |
| `contracts(timeout=None)` | The `Contract(namespace, contract_id, major, minor, flags)` list of the endpoint, read once per connection. A `Contract` only describes the contract, unlike the `ContractBinding` objects of `cf.apiservice.contracts()`. |
| `contract(contract, timeout=None)`, `find_contracts(contract, timeout=None)` | As on `cf.apiservice`, on this endpoint only. |
| `refresh_contracts()` | Forget the contracts of this endpoint read on this connection. |

`timeout=None` means `cf.apiservice.default_timeout`. A request answers in tens of milliseconds, so a timeout almost
always means that the link was lost. A timeout cancels nothing on the Crazyflie.

An endpoint object belongs to the connection it was read on. After a disconnect, it raises
`ApiserviceDisconnectedError`; call `endpoints()` or `endpoint()` again on the new connection.

### Threads and `submit()`

The blocking calls cannot be used from a callback that runs on cflib's incoming-packet thread, such as a log or
parameter callback: they would wait for packets that only that thread can deliver. There they raise `RuntimeError`.
Use `submit()` instead:

```python
from cflib.crazyflie.apiservice_codec import build_get

def on_response(error, response):
    if error is not None:
        print('Failed:', error)
    else:
        print('Response bytes:', response.hex())

cam.submit(build_get(0, 'camera.jpeg_quality'), on_response)
```

The callback runs once, on the incoming-packet thread, with either an error or the whole response. `submit()` has
no timeout and does not retry: if the Crazyflie is busy, the callback gets `ApiserviceBusyError` at once. Errors found
before anything is sent, such as a message too large, are raised by `submit()` itself.

## Change notifications

An endpoint can report when one of its values changes, for example when the WiFi Camera Deck joins or leaves its WiFi
network (`wifi.state`). The Crazyflie forwards these notifications once the client asks for them:

```python
cam = scf.cf.apiservice.endpoint('deck:bcCam')
cam.notified.add_callback(lambda path, value: print(path, value))
cam.notify_lost.add_callback(lambda dropped: refresh_needed.set())   # read again on another thread
cam.set_notify(True)
```

* `notified` and `notify_lost` are `Caller` objects (`add_callback()`, `remove_callback()`). `notified` callbacks
  get `(path, value)`, with the plain Python value as `get()` returns it. `notify_lost` callbacks get `dropped`, the
  number of notifications that were lost (at least that many, 255 at most).
* Adding a callback does not turn forwarding on: `set_notify(True)` does, and `set_notify(False)` turns it off.
  With a firmware that cannot forward notifications, `set_notify()` raises `CrazyflieApiserviceError` with errno
  `FirmwareErrno.ENOSYS`.
* The callbacks are kept by endpoint path in `cf.apiservice`, so they survive a reconnect: an endpoint object read
  on the new connection has the same `notified` and `notify_lost`. Forwarding does not survive: call
  `set_notify(True)` again after each connect.
* Notifications are best effort. When some are lost, for example because the radio link was busy, `notify_lost`
  is called. A client that mirrors values should then read again the paths it mirrors.
* The callbacks run on cflib's incoming-packet thread. They must return quickly and cannot call the blocking
  `cf.apiservice` methods (those raise `RuntimeError` there): hand the work to another thread instead, as with the
  event above. An exception in a callback is logged and does not stop the other callbacks.
* A notification that breaks the encoding rules is logged as a warning and skipped.

## Contracts

The paths of an endpoint are grouped in namespaces, such as `wifi` or `stream`. A namespace can implement a
*contract*: a versioned definition, such as `wifi` 1.0, that says which paths it has and what they
mean. Each endpoint lists its contracts in its `meta` namespace. A script that asks for a contract, rather than
for an endpoint and a namespace, works with any device that implements it:

```python
wifi = scf.cf.apiservice.contract('wifi@1.0')
print(wifi.get('state'))           # reads wifi.state on the endpoint that serves the contract
wifi.set('ssid', b'lab')
wifi.cmd('connect')
```

* A contract is written `id@major.minor`, or `id@major` for minor 0. An endpoint serves it with a contract that
  has the same ID and the same major, and a minor at least the one asked for: `wifi@1.0` is served by 1.0 and
  1.2, not by 2.0. A major 0 is a contract still in development, and serves only its exact minor.
* `contract()` returns a `ContractBinding`. Its `get()`, `get_typed()`, `set()` and `cmd()` are those of the endpoint,
  with paths relative to the namespace. `endpoint`, `namespace`, `contract_id` and `version` say where the contract
  was found and which version the endpoint implements, and `path('ssid')` gives the full path, `'wifi.ssid'`.
* `contract()` raises `ContractNotFoundError` when no endpoint serves the contract, and `AmbiguousContractError`
  when several do: its `.matches` lists them, and `endpoint.contract()` searches one endpoint only.
* Endpoints whose contracts cannot be read, for example a deck that is not ready yet, are skipped with a
  warning in the log. `ContractNotFoundError.skipped` lists them with their error.
* The contracts of an endpoint are read the first time they are needed on a connection
  (`meta.contract_count`, then `meta.contract` for each index), and kept until the connection ends. A
  failed read is not kept. When a deck may have restarted with another firmware, `refresh_contracts()` makes the next
  search read them again. Like an endpoint, a binding belongs to the connection it was found on.
* `binding.notified` is a `Caller` of the notifications of the namespace only, with paths relative to it.
  `binding.set_notify()` turns forwarding on or off for the whole endpoint.

### Trusted-write contracts

Some contracts, such as `wifi` and `network`, are *trusted-write*: `Contract.trusted_write` and
`ContractBinding.trusted_write` are `True`. The Crazyflie then serves their `set()` and `cmd()` requests only when they
come over USB. Over the radio it refuses them with `TrustedLinkRequiredError` (the error code `ACCESS_DENIED`), and the
request never reaches the device. Reading with `get()` works over any link. This keeps, for example, the WiFi
credentials of a deck from being changed by anyone in radio range.

API storage follows the same rule: a script with a step under a trusted-write contract can only be written over USB.
Deleting a script and running the stored scripts work over any link.

## Stored settings (API storage)

A deck forgets its settings when it powers down. *API storage* keeps them in the Crazyflie instead: a *script* of
`set()` and `cmd()` steps for one endpoint, saved in the Crazyflie's EEPROM. The Crazyflie runs an endpoint's
scripts each time that endpoint comes up, for example when the WiFi Camera Deck has booted, so the deck gets its
settings back without a client. The store is served by the Crazyflie itself, as the endpoint `cf:stm32`; a
firmware without it has no such endpoint, and the calls below raise `UnknownEndpointError`. The first storage call
of a connection checks that `cf:stm32` serves `storage` 0.1, 0.2 or 0.3 (the versions in `STORE_VERSIONS`), under
the namespace `storage`, and raises `StoreVersionError` otherwise: another version needs a newer cflib.

### Recording a script

```python
from cflib.crazyflie.apiservice import ValueType
from cflib.crazyflie.apiservice_storage import stored

cam = scf.cf.apiservice.endpoint('deck:bcCam')
script = stored(cam, 'fixed_exposure')
script.set('camera.auto_exposure', False)
script.set('camera.exposure', 10000, ValueType.U32)   # in microseconds: 10 ms

results = script.commit_and_run()   # write it to the Crazyflie, then run it now
print(results)                       # how each step went
```

* The code between `stored()` and the commit *is* the script. It starts empty, and every `set()` and `cmd()` adds
  one step, in call order. Nothing is merged: setting a path twice gives two steps. Committing replaces the whole
  script that was stored under that name.
* `set()` and `cmd()` take the same arguments as on `ApiserviceEndpoint`, so integers need their `value_type`.
  Nothing is sent to the deck while recording. Paths must be printable ASCII, or `ValueError` is raised.
* `script.commit()` writes the script; `script.commit_and_run()` writes it and then runs it. `script.run()` runs what
  is stored in the Crazyflie, not what is recorded: commit first.

`stored()` also works as a context manager. The script is then committed when the block ends, and nothing is
written if the block raises, so a half-recorded script never replaces the stored one:

```python
with stored(cam, 'fixed_exposure') as script:
    script.set('camera.auto_exposure', False)
    script.set('camera.exposure', compute_exposure(), ValueType.U32)   # if this raises, nothing is written
```

* **An empty `with stored(...)` block deletes the stored script**: committing a script without steps deletes it.
* After an explicit `script.commit()` inside the block, the end of the block commits again only if steps were
  recorded since.
* **A script with steps can only be written while its deck is attached and up**: the endpoint must be known to the
  Crazyflie and ready. Otherwise the commit raises `TargetOfflineError` and the store is left as it was. Recording
  needs the endpoint too, since the first step reads its size limit. Deleting works at any time: an empty commit,
  `storage.delete()` and `unstore()` do not need the deck, so the scripts of a deck that is no longer attached can be
  deleted, with `storage.delete()` and its path. Reading, listing and running scripts also work at any time.
* Each endpoint has a default script, named `''`, and can have named ones. Names use `a-z`, `0-9`, `_` and `.`,
  at most 40 characters, such as `fixed_exposure` or `camera.exposure`; `stored()` raises `ValueError` for other
  names. An endpoint's scripts run in alphabetical order of their names (byte order), the default script first.
* `stored(endpoint, name='')` takes an `ApiserviceEndpoint`. Its path must be at most 27 printable ASCII
  characters, and it cannot be `cf:stm32`, the store itself: `stored()` raises `ValueError`.
* A step stops its script when it fails; the following steps of that script are skipped. Other scripts still run.
* `script.steps` is the list of recorded `Step(kind, path, value, secret, value_type)`.
* `secret` is keyword-only on `set()` and `cmd()`, and these take no `timeout`, so a call copied from an
  `ApiserviceEndpoint` with a positional `timeout` raises `TypeError` instead of shifting its arguments.

Stored steps run again each time the endpoint comes up, possibly many times: **only store steps that are safe to
repeat**, such as setting a value, not commands that start or toggle something.

**Settings that depend on each other belong in one script.** Inside a script, the steps run in the order they were
recorded, and a failed step skips the rest of the script. Between scripts, the only order is the alphabetical order
of their names. For example, the WiFi Camera Deck rejects `camera.exposure` while `camera.auto_exposure` is on, so
turning auto exposure off and setting the exposure go in one `stored()` script, as above. Stored as two single
settings (below), they would run in the right order only because `camera.auto_exposure` happens to sort before
`camera.exposure`, and the exposure would still be sent when turning auto exposure off had failed.

Sizes are checked as each step is recorded, so a step that does not fit raises `MessageTooLargeError` at the line
that adds it, and nothing is written. A step must fit the endpoint's `max_request` (85 bytes for the WiFi Camera
Deck), and a script must fit the store's `max_script`. The first step reads these limits from the Crazyflie. The other
limits depend on the version of `storage` that the firmware serves (`cf.apiservice.storage.version`, read
by the first storage call of a connection):

* **0.2 and later**: `max_script` is 1024 bytes of steps by default, and a script has at most `max_steps` steps
  (40 by default). The full WiFi Camera Deck settings, 35 steps and 927 bytes as `cf.camera.store_settings()`
  stores them, fit. A script that fits one `storage.write` request (below) is written with it. A larger one is
  written in a *write session* of several requests: a begin, chunks of whole steps, and a commit. The old script
  stays stored, and is still the one run when the deck comes up, until the last request of the session replaces
  it. Each chunk must fit the bridge's
  `max_message` (256 bytes by default) and what `cf:stm32` takes, so one step can be at most 229 bytes. A script
  is read back the same way, in pages of whole steps. This is all done by `commit()` and `read()`: the calls are
  the same as for a small script. **A write that fails keeps the old script**, whatever its size. The store has one
  write session at a time: while another client writes a large script, the store answers *busy* to a large write
  and to a write or delete of that same script, and the call sends it again until its timeout (see below). The
  write sessions of one program take turns.
* **0.1**: `max_script` is 180 bytes of steps by default, and the whole script is written in one `storage.write`
  request, which must fit the bridge's `max_message` (256 bytes by default) and what `cf:stm32` takes. That request
  holds 18 bytes of overhead, the script ID (the target path and the name) and the steps, so **the name length
  counts**: with a long target path and a long name, a script has slightly less room than `max_script`.

Some limits are firmware configuration or validation rules, and a later firmware may raise them: the name length
(40) and target path length (27), `max_script`, `max_steps`, `max_message`, the store's byte budget and its number
of scripts.
cflib checks the name and path rules itself when recording, and reads the others from the Crazyflie. What the store
answers is decoded whatever the name and path lengths, so `scripts()` still lists scripts that a newer firmware
allowed.
Other limits come from the encoding and cannot change: at most 255 bytes per step, 255 bytes per value and 255
steps per script.

### Storing a single setting

To keep one value, `set()` on the endpoint can store it too:

```python
cam.set('camera.exposure', 10000, ValueType.U32, stored=True)   # set now, and each time the deck comes up
cam.unstore('camera.exposure')                                  # stop setting it at start-up
```

* The value is set on the endpoint as by a plain `set()`. Only when that succeeds is it stored, as a script of one
  step for this endpoint, and then set again: a replay running in the store could otherwise set the old stored
  value after the first `set()`, and the store serves the write only after that replay. A failed `set()` stores
  nothing. The step is checked against the store's limits before anything is sent, so a value too large to store
  is not applied either.
* If the store refuses the script, for example because it is full, `SettingNotStoredError` is raised: the value is
  applied now, but will not be set again at start-up. If the store request times out or the link drops,
  `SettingStoreUnknownError` is raised instead: the value is applied, and **whether it is stored is unknown**,
  since the Crazyflie may still serve the write. Check with `storage.read()` or `storage.scripts()`. Both have the
  store's own error in `__cause__`.
* **Each stored setting uses one of the store's script slots**, 8 by default (a firmware Kconfig option), shared
  with the other scripts. When they are taken, the next write is refused with `storage full` (`StoreFullError`),
  even when `storage.free()` still reports bytes left.
* The script is named with the path itself: `camera.exposure` is stored as the script `camera.exposure`
  (`path_script_name()` in `cflib.crazyflie.apiservice_storage` gives it). Storing the same path again replaces
  its script, and `unstore()` deletes it (not an error when there is none).
* The path must therefore follow the script name rules: `a-z`, `0-9`, `_` and `.`, at most 40 characters. A path
  outside them cannot use the shortcut: `set(..., stored=True)` and `unstore()` raise `ValueError`, naming the
  rule, before anything is sent. Record such a setting with `stored()` under a name instead.
* A script recorded with `stored()` under a name equal to a path is the one the shortcut for that path replaces
  (and `unstore()` deletes): don't give other scripts the name of a path.
* Each stored setting is its own script, so a value that the endpoint refuses at start-up only fails that path;
  the other settings are still applied. These scripts run after the default script, in alphabetical order with the
  other named scripts: among single settings, in the order of their paths. They run after the scripts for the
  contracts the endpoint serves too, so a value stored for the endpoint wins over one stored for its contract, such as
  `cf.camera.store_settings()` stores. Settings that depend on each other
  belong in one `stored()` script instead (see above).
* They are ordinary scripts: `storage.scripts()` lists them under their paths, and
  `storage.read(cam, 'camera.exposure')` gives their one step.
* `secret=True` stores the value as a secret step, masked when read back (see [Secret values](#secret-values)). It
  only applies with `stored=True`; without it, `set()` raises `ValueError`. `stored` and `secret` are keyword-only.
  When the endpoint refuses a secret value, the `EndpointError` keeps its `code` but not the endpoint's detail,
  which can repeat the value (for example `123456789 > max 99`): its `detail` only says that it was withheld.
* The same rules as for `stored()` apply: storing a value needs the endpoint online, while `unstore()` works at
  any time, and the store request has a `DEFAULT_STORE_TIMEOUT` (15 s) default; `timeout` is for each `set()`
  itself. A plain `set()` never touches the store.

### Secret values

`script.set(path, value, secret=True)` marks a step as secret. The Crazyflie runs it as usual, but never gives its
value back: reading the script returns `None` as its value. Use it for passwords and keys. `cmd()` takes `secret`
too; a secret command without argument has no value to hide and reads back as `NO_ARG`.

Masking hides the content of secret values, not their length. `scripts()` and `read()` give the masked size, but
`storage.free()` and a `storage full` refusal count the real stored bytes, so together they reveal the total length
of a script's secret values. This is a known limitation of the current firmware.

The library does not show secret values either: `str()` and `repr()` of a `Step` print `<secret>`, and an invalid
secret value raises a `ValueError` that does not repeat it. Once a script with secret steps is committed, the
recorder drops its copies of their values: its `steps` then hold `None` for them, and it cannot record or commit
again (`RuntimeError`); record a new script with `stored()` to change it.

Only the text forms are masked: a `Step` is a named tuple, and the tuple itself holds the value until the commit
drops it, so `step.value`, `step._asdict()`, `tuple(step)` or a JSON dump of it show it. An error raised while
committing can have a traceback whose frames reference the recorder, and with it the values: be careful with
tracebacks logged by a debugger or an error reporter that shows local variables.

### Managing the store: `cf.apiservice.storage`

A target is an `ApiserviceEndpoint` or an endpoint path such as `'deck:bcCam'`; `name=''` is the default script.

| Method | Description |
|--------|-------------|
| `stored(target, name='', *, every=False)` | A new recorder, the same as `stored()` above. `every` is for a script of a contract, see [Scripts for a contract](#scripts-for-a-contract). |
| `scripts(timeout=None)` | The stored scripts, in run order, as `ScriptInfo(target, name, crc, size)`. `size` and `crc` are those of the steps as `read()` gets them, secret values masked. The list is read in pages by index, so a write by another client meanwhile can skip or repeat an entry. |
| `read(target, name='', timeout=None)` | The steps of a script, as `Step` objects. Secret values are `None`. Empty for an unknown script. The CRC sent with the steps is checked: `UnexpectedResponseError` on a mismatch. From `storage` 0.2 the script is read in pages, each with the CRC of the whole script; when the script is rewritten between two pages, it is read again, once. |
| `delete(target, name='', timeout=None)` | Delete a script. Deleting a script that does not exist is not an error. Works whether or not the target is online, so a path deletes the scripts of a deck that is no longer attached. After a timeout, whether the script was deleted is unknown: check with `scripts()`. |
| `run(target, name='', timeout=None)` | Run one script now. Returns `RunResults`. Raises `ScriptNotFoundError` when the script is not stored. |
| `run_all(timeout=None)` | Run every script now, in run order. Returns `RunResults`. A script written by another client during the run may be missing from it. |
| `results(target, name='', timeout=None)` | `RunResults` of the last run of a script since the Crazyflie started, including the runs it made by itself when the endpoint came up. Without records (`ran` is `False`) when the script never ran or is unknown. `target` can also be a `ContractTarget` from `scripts()`. |
| `free(timeout=None)` | Bytes left in the store. Each script costs its size plus a few bytes of overhead. Each script, a stored setting included, also takes one of the store's script slots (8 by default, a firmware Kconfig option): once they are taken, a write raises `StoreFullError` even with bytes left. Secret values count with their real length (see [Secret values](#secret-values)). The budget counts scripts only, so a write can still raise `PersistentStorageFullError` while `free()` shows room (see below). |
| `max_script(timeout=None)` | The largest script, in bytes of steps. |

A run answers only when it has ended, and each step is a round trip to its endpoint, normally tens of
milliseconds. An endpoint that answers *busy* gets the step again, unchanged, every 100 ms, and never later than
3 s after the first send:

* a step that is busy for a while and then succeeds adds up to about 3 s;
* a step answered busy throughout fails after about 3.0 s;
* only when the last send gets no answer does a step take longer: about 4.1 s on the WiFi Camera Deck (its link times
  out after 1 s), or about 8.1 s when the store's 5 s step guard ends it;
* the first failed step stops its script, so a script takes at most one such failure.

The store serves one request at a time, in the same task as the replays and runs, so any storage request also
waits behind a replay or a run in progress. A replay covers up to 8 scripts: with a busy step in each, about
8 × 3 ≈ 24 s.

`run()` waits up to `DEFAULT_RUN_TIMEOUT` (15 s) by default, and `run_all()` 15 s per stored script. The other
storage calls wait up to `DEFAULT_STORE_TIMEOUT` (15 s) by default instead of `default_timeout`. These defaults
cover the typical case, not the worst cases above; pass a longer `timeout` when they matter. **A client timeout
loses nothing**: the Crazyflie still serves the request, since a timeout does not cancel it. A run goes on, and
`results()` gives its outcome once it has ended. After a timeout on a commit or a delete, whether the script was
written or deleted is unknown: check with `read()` or `scripts()`. A large script is the exception: its write session
replaces the script only at its last request, so a timeout or a dropped link before that request raises
`WriteInterruptedError`, and nothing was written.

The answer of a run has room for a limited number of results. When `run_all()` runs more scripts than fit, it
reads the missing results with extra requests, so the `RunResults` it returns always has every stored script.

A script with a step under a trusted-write contract, such as a stored WiFi setting, can only be written over USB, see
[Trusted-write contracts](#trusted-write-contracts). Over the radio the write raises `TrustedLinkRequiredError`.

Errors of the store itself come as `EndpointError`. Some of its `COMMAND_REJECTED` refusals of a write have their
own subclass of `EndpointError`, with the same `code` and `detail`:

* `TargetOfflineError` (detail `target not online`, the endpoint path in `.target`): a script with steps targets
  an endpoint that is not online.
* `TargetAmbiguousError` (detail `target ambiguous`, the `ContractTarget` in `.target`), storage 0.3: a script
  for one endpoint of a contract while several endpoints serve it, see
  [Scripts for a contract](#scripts-for-a-contract).
* `StoreFullError` (detail `storage full`): the store has no slot or no bytes left in its budget for the script.
* `PersistentStorageFullError`, a `StoreFullError` (detail `not enough room in persistent storage`): the
  Crazyflie's persistent storage has no room for the script. The store shares it with persistent parameters and
  Lighthouse data, which its budget does not count, and a write needs room for the old and the new script together
  until it replaces the old one. So this can happen while `free()` still shows room. Deleting scripts or persistent
  parameters makes room.
* `WriteSessionLostError` (detail `no write session`), storage 0.2: the store ended the write session of a
  large script before its commit. It ends a session that got no request for 10 s (a firmware Kconfig option), and a
  reformat or a restart of the Crazyflie ends it too, for example an STM32 reset while the radio link stays up.
  Nothing of the session was written, so the store holds what it held before, unless a reformat cleared it.
  Committing again writes the whole script.

None of these refusals writes anything. When a write session fails in any way, `commit()` asks the store
to drop it before raising. While another client has a write session open, the store answers `busy` to a large
write, and to a write or delete of the script being written: these calls send the request again every 100 ms until
their timeout, then raise `ApiserviceBusyError`, and nothing was written. A client that went away leaves its
session open for 10 s at most, so the default 15 s timeout outlasts it.

`RunResults` holds one `ScriptResults(target, name, steps)` per script, and `steps` one `StepResult` per step.
`run()` checks that the results it gets are those of the script it asked for (`UnexpectedResponseError`
otherwise).
`results.ok` is `True` when every step of every script was applied, and `print(results)` shows each step:

```text
deck:bcCam/fixed_exposure:
  step 0: OK
  step 1: failed (INVALID_VALUE)
  step 2: skipped
```

A `StepResult` has `ok`, `skipped` and `outcome` (`'OK'`, `'skipped'`, or the name of the error), and the raw
`status` and `api_error`. `status` is 0 when the endpoint answered, or a firmware error number (`FirmwareErrno`):
`ENOTCONN` when the endpoint was not ready, `ENOENT` when it does not exist, `ETIMEDOUT` when it did not answer,
`ECANCELED` for a skipped step, `ENOTUNIQ` (80) when a script for one endpoint of a contract was not run because
several serve it (see [Scripts for a contract](#scripts-for-a-contract)), and `EBUSY` (16) when the step was not sent because an earlier step, ended by the
store's 5 s step guard, was still waiting for its answer. `api_error` is the endpoint's `ApiserviceErrorCode` when
it refused the step, for example `BUSY` when it was still busy at the end of the retries.
`results.failed()` lists the failed steps, skipped ones excluded.

A result without records is not a success: a script that never ran, or an unknown one, has no steps, and its
`ran` and `ok` are `False`. `RunResults.ok` is `False` too when it has no scripts at all, as after `run_all()` on
an empty store.

### Scripts for a contract

From `storage` 0.3, a script can target a *contract* rather than one endpoint. Record it with a
`ContractBinding`, such as `cf.camera.binding()`, in place of the endpoint. Its paths are then relative to the
contract:

```python
with cf.apiservice.storage.stored(cf.camera.binding()) as script:
    script.set('auto_exposure', False)
    script.set('exposure', 10000, ValueType.U32)
```

The Crazyflie sends the script to whichever endpoint serves the contract, with the namespace that endpoint mounts
it at before each path: here `camera.auto_exposure` and `camera.exposure` on the WiFi Camera Deck. The script
targets the version the binding was found with (`ContractBinding.spec`, `bcCam.camera@1.0` for `cf.camera`). An
endpoint serves it when it has the same major and at least that minor, so a deck with `bcCam.camera` 1.2 runs it
too. The namespace counts toward each step's size against the endpoint's `max_request`, as it is sent with it.

When an endpoint comes up, the Crazyflie runs the scripts for the contracts it serves before the scripts for its
path: the broadest scope first, so that a script for one deck can change what a script for its contract set, as a
narrower CSS rule wins over a broader one. Scripts for every endpoint come first, then scripts for one endpoint, both
by contract, then version, then name, and then the scripts of the endpoint path. `scripts()` lists them in that
order.

A script for a contract is for **one endpoint** by default: it runs only while a single ready endpoint serves the
contract. This suits settings that must not go to two decks at once, such as the WiFi of a camera deck. While
several endpoints serve the contract:

* `commit()` raises `TargetAmbiguousError` and writes nothing;
* the Crazyflie does not replay or run the script: each of its steps fails with `ENOTUNIQ` (80), and the console
  says that the script is served by several endpoints and was not run.

With `every=True` the script is for **every endpoint** that serves the contract, such as the same settings for an
LED deck on top and one below (`led.ring` is a made-up contract for the example):

```python
leds = cf.apiservice.find_contracts('led.ring@1.0')[0]   # any of the bindings: the script is for the contract
with cf.apiservice.storage.stored(leds, every=True) as script:
    script.set('brightness', 128, ValueType.U8)
```

The Crazyflie replays it on each endpoint when that endpoint comes up, and `run()` runs it on each in turn. A
commit checks it against each serving endpoint: each step must fit each endpoint's `max_request` with its
namespace, and a step under a trusted-write contract needs USB if any of them protects the contract. The
`RunResults` of a script has one set of step results: after a run on several endpoints, those of the first run
that failed, or of the last run when all succeeded. `every=True` is for a `ContractBinding` only (`ValueError`
otherwise). To reach one given deck among several, record a script for its endpoint instead.

A write session of a large script (see above) is tied to the endpoints that served the contract when it started:
when one comes up or goes away before the commit, the commit raises `TargetOfflineError` and writes nothing, or
`TargetAmbiguousError` when a second endpoint now serves the contract of a script for one endpoint.

`scripts()` and `run_all()` list and report these scripts with a `ContractTarget(contract_id, major, minor, every)`
as their target, printed as for example `contract bcCam.camera@1.0`, or `contract led.ring@1.0 on every endpoint`.
A script for one endpoint and a script for every endpoint of the same contract and name are two scripts.
`read()`, `run()`, `results()` and `delete()` take a `ContractTarget` or a `ContractBinding` as their target; a
`ContractBinding` names the script for one endpoint, so pass a `ContractTarget` with `every=True` for the other. A
store older than 0.3 cannot write them:
`commit()` raises `StoreVersionError`. Such a store deletes the scripts it cannot read at boot, so after a
firmware downgrade they are gone.

## Values

Values come back as plain Python objects. Going out, the library needs a wire type, and Python's `int` does not
say which one.

| Wire type | Python on get | Inferred on set from |
|-----------|---------------|----------------------|
| null | `None` | `None` |
| bool | `bool` | `bool` |
| u8, i8, u16, i16, u32, i32, u64, i64 | `int` | never: pass `value_type`, or `TypeError` |
| string | `str` | `str` |
| bytes | `bytes` | `bytes`, `bytearray` |
| unknown type code | `UnknownValue(type_code, data)` | `UnknownValue`, sent as is |

* `ValueType` is an `IntEnum` of the API Service type codes: `ValueType.U8`, `ValueType.STRING` and so on.
* `TypedValue` is a `NamedTuple(type, value)`, returned by `get_typed()` for callers who need to know the width.
* With an explicit `value_type` the value must fit: `ValueType.U8` with 300 raises `ValueError` before anything is sent.
* Strings are UTF-8 without NUL bytes, and a value holds at most 255 bytes.
* Received values are checked against the API Service encoding rules: exact length for fixed-size types, bool 0 or 1,
  valid UTF-8 without NUL. A violation raises `MalformedValueError`.

## WiFi

`cf.wifi` configures the WiFi of a deck, such as the WiFi Camera Deck, on top of `cf.apiservice`. Each call runs the whole
exchange with the deck and returns the result, so a script does not use paths or encodings.

```python
with SyncCrazyflie(uri, cf=Crazyflie(rw_cache='./cache')) as scf:
    wifi = scf.cf.wifi
    for ap in wifi.scan():
        print(ap.ssid, ap.rssi, ap.channel)
    wifi.set_credentials('my-network', 'my-password')
    ip = wifi.connect()
    print('Joined, IP address', ip)
```

| Method | Returns | Description |
|--------|---------|-------------|
| `scan(timeout=15)` | `list[AccessPoint]` | Scan and return the access points found, strongest first. The deck only scans while it is disconnected. |
| `set_credentials(ssid, password)` | `None` | Store the network to join on the deck. `ssid` is `bytes`, or a `str` that is encoded as UTF-8, 1 to 32 bytes. `password` is 8 to 63 characters, or empty for an open network. |
| `connect(timeout=30)` | `IPv4Address` | Join the network and wait until the deck has an IP address. The deck joins as a station and gets its address with DHCP, its default modes. |
| `disconnect()` | `None` | Leave the network. |
| `state()` | `WifiState` | State of the WiFi link: `DISCONNECTED`, `CONNECTING`, `CONNECTED` or `FAILED`. Whether the deck has an address is not part of it. |
| `fail_reason()` | `WifiFailReason` | Why the link last failed, `NONE` if it has not: `AP_NOT_FOUND`, `AUTHENTICATION_FAILED`, `AP_START_FAILED`, `OTHER`, or `LOST` for a network that was lost after the deck had joined it. |
| `ip_info()` | `IpInfo` | `ip`, `netmask`, `gateway` and `dns` in use, each an `ipaddress.IPv4Address`, `0.0.0.0` without one. |

`AccessPoint` holds `ssid` (`bytes`, empty for a hidden network, since an SSID is not guaranteed to be UTF-8), `rssi`
in dBm, `channel`, `auth` (a `WifiAuth`), `bssid` (6 `bytes`), and `channel_width` (20 or 40) and `center_freq`, both in
MHz. The access point uses `center_freq` ± `channel_width` / 2. Both are 0 if the deck does not know
or report them. Those of the network the deck is on are `channel_width` and `center_freq` of `WIFI_CONTRACT`.

The deck reports a lost network within seconds: `state()` is then `FAILED` and `fail_reason()` is `LOST`. It tries to
join the network again, and `fail_reason()` becomes `AP_NOT_FOUND` when it does not find it. On a weak link this can
also happen for a moment while the network is still there. `connect()` waits through it until its timeout.

The deck keeps the credentials in RAM only, so they are set again after the deck is powered on. It never returns the
password. After `connect()` the deck keeps rejoining the network if it is lost, until `disconnect()`, also when
`connect()` raises `WifiConnectError`. When `connect()` times out, it stops the deck with `disconnect()` before it
raises.

`cf.wifi` finds the deck the first time it is used on a connection: the one endpoint that serves the contract
`cflib.crazyflie.wifi.WIFI_CONTRACT` (`wifi@1.0`), see [Contracts](#contracts). The address of the deck
comes from `cflib.crazyflie.wifi.NETWORK_CONTRACT` (`network@1.0`) on the same endpoint. Both contracts are
trusted-write: `scan()`, `set_credentials()`, `connect()` and `disconnect()` need a USB connection, and raise
`TrustedLinkRequiredError` over the radio. `state()`, `fail_reason()` and `ip_info()`
work over any link.

The errors, in `cflib.crazyflie.wifi`:

| Exception | When |
|-----------|------|
| `WifiConnectError` | The join failed. `.reason` is a `WifiFailReason`: `AP_NOT_FOUND`, `AUTHENTICATION_FAILED` (for example a wrong password), `AP_START_FAILED` or `OTHER`. |
| `WifiScanError` | The deck reported a failed scan. |
| `WifiNotAvailableError` | No endpoint, or more than one, serves `wifi@1.0`, or that endpoint does not serve `network@1.0`. |
| `TimeoutError` | The scan or the join did not finish in time. |

They derive from `WifiError`, except `TimeoutError`. The errors of `cf.apiservice` are raised as they are, for example
`EndpointError` with `INVALID_VALUE` for a password of the wrong length, or `COMMAND_REJECTED` from `connect()` when
no SSID is set.

The WiFi of the deck shares the 2.4 GHz band with the Crazyradio, and scans find fewer access points while the
Crazyflie is connected over the radio than over USB.

## Errors

Every exception derives from `ApiserviceError`, in `cflib.crazyflie.apiservice`.

| Exception | When |
|-----------|------|
| `UnknownEndpointError` | The path or ID is not in the catalog. |
| `EndpointNotReadyError` | The endpoint is not ready. |
| `EndpointError` | The endpoint answered with an API Service error: `.code` is a `ApiserviceErrorCode` (or an `int` for an unknown code), `.detail` a text for humans. For example `UNKNOWN_PATH` or `OPERATION_NOT_SUPPORTED`. |
| `TrustedLinkRequiredError` | The Crazyflie refused a `set()` or `cmd()` under a trusted-write contract because it came over the radio: send it over USB. The request was never applied. An `EndpointError` with the code `ACCESS_DENIED`. See [Trusted-write contracts](#trusted-write-contracts). |
| `ContractNotFoundError` | No endpoint serves the contract. `.skipped` lists `(endpoint, error)` for the endpoints that could not be read. |
| `AmbiguousContractError` | Several endpoints or namespaces serve the contract. `.matches` lists their `ContractBinding`s. |
| `ApiserviceTimeoutError` | No answer within the timeout. The request was sent: it may or may not have been applied. Also a `TimeoutError`. |
| `ApiserviceBusyError` | The Crazyflie stayed busy until the timeout. The request was never applied and is safe to send again. API storage raises it too when another client's write session is still open at the timeout. |
| `ApiserviceDisconnectedError` | Not connected, or the connection ended during the call. |
| `MessageTooLargeError` | The request is larger than the Crazyflie or the endpoint accepts. Nothing was sent. |
| `CrazyflieApiserviceError` | Any other failure reported by the Crazyflie. `.errno` is the firmware's error number (see `FirmwareErrno`), and `.outcome_known` is `True` when the request is known not to have been applied. |
| `UnexpectedResponseError` | An answer of the wrong kind, for example OK when a value was expected. |
| `MalformedValueError` | A value that breaks the encoding rules. |
| `ScriptNotFoundError` | API storage: the script to run is not stored. In `cflib.crazyflie.apiservice_storage`. |
| `SettingNotStoredError` | API storage: `set(..., stored=True)` set the value, but the store refused it. The store's error is in `__cause__`. In `cflib.crazyflie.apiservice_storage`. |
| `SettingStoreUnknownError` | API storage: `set(..., stored=True)` set the value, but the store request timed out or the link dropped, so whether it is stored is unknown. In `cflib.crazyflie.apiservice_storage`. |
| `StoreFullError` | API storage: a script cannot be written because the store has no slot or no bytes left. An `EndpointError`. In `cflib.crazyflie.apiservice_storage`. |
| `PersistentStorageFullError` | API storage: a script cannot be written because the Crazyflie's persistent storage has no room for it, even if `free()` shows room. A `StoreFullError`. In `cflib.crazyflie.apiservice_storage`. |
| `StoreVersionError` | API storage: `cf:stm32` does not serve a `storage` version this library speaks. In `cflib.crazyflie.apiservice_storage`. |
| `TargetOfflineError` | API storage: a script with steps cannot be written because its endpoint is not attached and ready (deletes work offline). An `EndpointError`. In `cflib.crazyflie.apiservice_storage`. |
| `TargetAmbiguousError` | API storage: a script for one endpoint of a contract cannot be written because several endpoints serve the contract. An `EndpointError`. In `cflib.crazyflie.apiservice_storage`. |
| `WriteSessionLostError` | API storage: the store ended the write session of a large script before its commit: it was idle for 10 s, or the Crazyflie restarted or reformatted its storage. Nothing of the session was written; commit again. An `EndpointError`. In `cflib.crazyflie.apiservice_storage`. |
| `WriteInterruptedError` | API storage: the write session of a large script timed out or lost its link before its commit was sent. Nothing was written, the old script is kept. The timeout or disconnect error is in `__cause__`. In `cflib.crazyflie.apiservice_storage`. |

When the Crazyflie is busy, because all its request slots are taken or the endpoint's own queue is full, the
blocking calls send the request again until their timeout: every 10 ms, or, while the request slots are all taken
(`ENOBUFS`), after 10 ms and then twice as long each time, up to 200 ms. The slots of `cf:stm32` can be taken for
seconds, for example by storage requests waiting behind a replay.

The wire protocol is described in the
[CRTP API Service bridge](https://www.bitcraze.io/documentation/repository/crazyflie-firmware/master/functional-areas/crtp/crtp_apiservice/)
page of the firmware documentation.

# Transport Abstraction and Local Socket Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `i3_atom` talks to a controller through a `Transport`, with MQTT and a local mTLS socket as implementations, chosen in the UI setup flow.

**Architecture:** `Hub` (in `__init__.py`) stops importing `mqtt` and talks to a `Transport`. `MqttTransport` holds today's behavior, including the MQTT-only duties (vendor-discovery suppression, re-announce). `SocketTransport` speaks the controller's local protocol. The choice and connection settings live in the config entry's `data`; no data means MQTT.

**Tech Stack:** Home Assistant custom component, Python `asyncio` + `ssl`, pytest with `pytest-homeassistant-custom-component`.

**Spec:** `docs/superpowers/specs/2026-12-17-transport-design.md`

## Global Constraints

- Per-site values (host, certificate paths, controller ids, site names) never appear in this repo, its tests, fixtures or docs. Tests use `A1B2` style placeholder ids and `192.0.2.x` addresses.
- Existing installs keep working: an entry whose `data` is `{}` is MQTT. The entire existing suite passes unchanged after Task 2.
- Socket protocol: every message sent is one JSON object `{"topic": ..., "payload": ...}` followed by exactly one `0x00` byte. Received data is concatenated JSON objects with no delimiter.
- Socket topic root is `/devices/socket`. This is `topic_root("socket")`; the model functions are reused with `client_id="socket"`.
- Default socket port is `12345`. The client certificate must have been enrolled on the controller out of band.
- Switching transport never renames or recreates an entity.
- Commits in this repo use the author already configured for it, and end with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Review Focus

- A socket that delivers half a JSON object, or several objects in one read: the splitter must buffer and emit only whole objects (Task 5).
- A `}` or `{` inside a JSON string value: splitting must not count braces inside strings (Task 5).
- The connection drops mid-run: entities go unavailable by the existing heartbeat timeout, the transport reconnects with backoff, and a fresh snapshot refreshes values (Task 6).
- Setup with a wrong host or a key that does not match the controller's list: the flow shows an error and saves nothing (Task 4).
- An existing MQTT install upgrading: no re-setup, no entity changes (Task 3).

---

## File structure

- `custom_components/i3_atom/transport.py` (create): `Message`, `Transport` protocol.
- `custom_components/i3_atom/transport_mqtt.py` (create): `MqttTransport`.
- `custom_components/i3_atom/transport_socket.py` (create): framing helpers and `SocketTransport`.
- `custom_components/i3_atom/__init__.py` (modify): `Hub` uses a transport; `async_setup_entry` builds it from `entry.data`.
- `custom_components/i3_atom/config_flow.py` (modify): transport step, socket step, reconfigure.
- `custom_components/i3_atom/const.py` (modify): `CONF_TRANSPORT`, `TRANSPORT_MQTT`, `TRANSPORT_SOCKET`, `CONF_HOST`, `CONF_PORT`, `CONF_CERT_PATH`, `CONF_KEY_PATH`, `DEFAULT_SOCKET_PORT`.
- `custom_components/i3_atom/manifest.json`, `translations/en.json`, `strings.json` (modify).
- `tests/test_transport_mqtt.py`, `tests/test_transport_socket.py`, `tests/test_config_flow.py` (create); `tests/conftest.py` (modify).

---

### Task 1: Transport protocol and the MQTT implementation

**Files:**
- Create: `custom_components/i3_atom/transport.py`, `custom_components/i3_atom/transport_mqtt.py`
- Test: `tests/test_transport_mqtt.py`

**Interfaces:**
- Produces, in `transport.py`:
  - `@dataclass(frozen=True) class Message: topic: str; payload: str` (payload already decoded and stripped).
  - `class Transport(Protocol)`: `client_id: str` (the id passed to the model topic functions); `connected: bool` (property); `async def async_start(self) -> None`; `async def async_stop(self) -> None`; `async def async_subscribe(self, topic: str, callback: Callable[[Message], None]) -> CALLBACK_TYPE`; `async def async_publish(self, topic: str, payload: str) -> None`; `def on_connection(self, callback: Callable[[bool], None]) -> CALLBACK_TYPE`; `def on_vendor_discovery_enabled(self) -> bool` is not part of the protocol (see below).
- Produces, in `transport_mqtt.py`: `class MqttTransport(hass: HomeAssistant, client_id: str)` implementing `Transport`. `async_start` awaits `mqtt.async_wait_for_mqtt_client` and raises `ConfigEntryNotReady("the MQTT integration is not available")` when it returns false. `async_subscribe` uses qos 0. `async_publish` uses qos 0, `retain=False`. Two MQTT-only extras that `Hub` reaches by `isinstance`-free capability: `async_subscribe_raw(topic, callback, qos) -> CALLBACK_TYPE` (callback gets `Message`) and `async_publish_raw(topic, payload, qos, retain) -> None`, plus `discovery_prefix() -> str | None` (the logic of today's `Hub._watched_discovery_prefix`, minus the `suppress_discovery` flag).

- [ ] **Step 1: Write failing tests in `tests/test_transport_mqtt.py`**
  - `test_subscribe_delivers_decoded_payload`: subscribe to `/devices/i3/events/A1B2/out/9/value`, fire `"1"` with `async_fire_mqtt_message`, assert the callback received `Message(topic, "1")`.
  - `test_publish_is_qos0_not_retained`: `async_publish("/devices/i3/commands/A1B2/out/9/set", "1")`; assert `mqtt_mock.async_publish` called with `(topic, "1", 0, False)`.
  - `test_start_without_mqtt_is_not_ready`: with the MQTT client unavailable (patch `mqtt.async_wait_for_mqtt_client` to return `False`), `async_start` raises `ConfigEntryNotReady`.
  - `test_connection_callback_fires_on_status_change`: register `on_connection`, trigger the status callback captured from `mqtt.async_subscribe_connection_status`, assert it receives `True`.
  - `test_discovery_prefix_follows_home_assistant`: parametrize `mqtt_config_entry_options` as in `tests/test_integration.py:510` (discovery off gives `None`; a custom prefix is returned).

- [ ] **Step 2: Run** `pytest tests/test_transport_mqtt.py -v`. Expected: FAIL, modules not found.

- [ ] **Step 3: Implement both modules.** Move the bodies of `mqtt.async_subscribe`, `async_publish`, `async_subscribe_connection_status`, `is_connected` calls and `_watched_discovery_prefix` out of `Hub` verbatim into `MqttTransport`; decode payloads with the same logic as `_as_text` (move `_as_text` to `transport.py` and import it back into `__init__.py`).

- [ ] **Step 4: Run** `pytest tests/test_transport_mqtt.py -v`. Expected: PASS.

- [ ] **Step 5: Commit** `git add custom_components/i3_atom/transport*.py tests/test_transport_mqtt.py && git commit -m "Add the Transport protocol and an MQTT implementation"`.

### Task 2: Hub talks to a Transport; MQTT behavior unchanged

**Files:**
- Modify: `custom_components/i3_atom/__init__.py`, `tests/conftest.py`
- Test: the existing `tests/test_integration.py`, `tests/test_adapters.py`, `tests/test_model.py`, unchanged.

**Interfaces:**
- Consumes: `Transport`, `Message`, `MqttTransport` from Task 1.
- Produces: `Hub.__init__(self, hass, conf, store, transport: Transport)`. `Hub` no longer imports `homeassistant.components.mqtt`. `Hub.transport` is public. Topic functions are called with `transport.client_id`. `Hub.publish(spec, role, payload)` keeps its signature and now returns `self.transport.async_publish(command_topic(self.transport.client_id, point), payload)`.

- [ ] **Step 1: Run the whole suite first** (`pytest -q`) and record the pass count; this is the bar.

- [ ] **Step 2: Refactor `Hub`.** Replace each `mqtt.` call in `async_start`, `_reannounce`, `publish`, `_on_connection` wiring and vendor-discovery handling with the transport. Handlers take `Message` (`msg.topic`, `msg.payload`, already text, so drop `_as_text` there). Vendor-discovery suppression and re-announce run only when the transport is a `MqttTransport` (`isinstance` is acceptable here: they are MQTT features, not part of the protocol).

- [ ] **Step 3: Build the transport in `async_setup_entry`:** `MqttTransport(hass, conf[CONF_CLIENT_ID])`, and call `await transport.async_start()` before creating the hub. Remove the direct `mqtt.async_wait_for_mqtt_client` call.

- [ ] **Step 4: Run** `pytest -q`. Expected: the same pass count as Step 1, no test edited. If a test needed editing, the refactor changed behavior: fix the code instead.

- [ ] **Step 5: Commit** `git commit -am "Hub talks to a Transport; MQTT behavior unchanged"`.

### Task 3: Entry data selects the transport; `mqtt` becomes optional

**Files:**
- Modify: `const.py`, `__init__.py`, `manifest.json`
- Test: `tests/test_integration.py`

**Interfaces:**
- Produces in `const.py`: `CONF_TRANSPORT = "transport"`, `TRANSPORT_MQTT = "mqtt"`, `TRANSPORT_SOCKET = "socket"`, `CONF_HOST = "host"` (from `homeassistant.const`), `CONF_PORT = "port"`, `CONF_CERT_PATH = "cert_path"`, `CONF_KEY_PATH = "key_path"`, `DEFAULT_SOCKET_PORT = 12345`.
- Produces in `__init__.py`: `def _build_transport(hass, entry, conf) -> Transport`: `entry.data.get(CONF_TRANSPORT, TRANSPORT_MQTT)` selects `MqttTransport` or `SocketTransport` (Task 6; until then raise `ConfigEntryError("socket transport is not available yet")`).
- `manifest.json`: remove `"dependencies": ["mqtt"]`, add `"after_dependencies": ["mqtt"]`.

- [ ] **Step 1: Write failing tests.** `test_an_entry_with_no_data_is_mqtt` (existing `setup_i3` path; assert `entry.runtime_data.transport` is a `MqttTransport`). `test_the_integration_loads_without_the_mqtt_integration` (a socket-configured entry set up with `mqtt` absent does not raise `ConfigEntryNotReady`; uses a stub transport from `conftest.py` named `FakeTransport` implementing `Transport` with an in-memory `deliver(topic, payload)` method, patched into `_build_transport`).

- [ ] **Step 2: Run** them. Expected: FAIL.

- [ ] **Step 3: Implement** the constants, `_build_transport`, the manifest change, and `FakeTransport` in `tests/conftest.py`.

- [ ] **Step 4: Run** `pytest -q`. Expected: PASS.

- [ ] **Step 5: Commit** `git commit -am "Select the transport from the entry's data; mqtt is optional"`.

### Task 4: Setup flow: choose the transport, enter connection settings, reconfigure

**Files:**
- Modify: `config_flow.py`, `strings.json`, `translations/en.json`
- Test: `tests/test_config_flow.py`

**Interfaces:**
- Consumes: constants from Task 3. `check_socket(host: str, port: int, cert_path: str, key_path: str) -> None` from Task 6 (raises `SocketCheckError` with `.reason` in `{"cannot_connect", "bad_certificate", "no_snapshot"}`); until Task 6 exists, tests patch `custom_components.i3_atom.config_flow.check_socket`.
- Produces: steps `user` (choose `transport` from `mqtt`/`socket`), `socket` (`host`, `port` default `DEFAULT_SOCKET_PORT`, `cert_path`, `key_path`), `reconfigure` (same two steps, prefilled). The `import` step is unchanged and creates `data={}`. `single_config_entry` stays true. The `user` step no longer aborts with `yaml_only`; it aborts with `yaml_missing` only if `hass.data.get(DATA_YAML)` is empty, because the entity list still comes from YAML.

- [ ] **Step 1: Write failing tests**
  - `test_user_step_offers_both_transports`: first form's `transport` selector lists `mqtt` and `socket`.
  - `test_choosing_mqtt_creates_an_entry_with_that_transport`: entry `data == {CONF_TRANSPORT: "mqtt"}`.
  - `test_choosing_socket_asks_for_the_connection`: second form has `host`, `port`, `cert_path`, `key_path`.
  - `test_a_socket_that_cannot_be_reached_shows_cannot_connect`: patched `check_socket` raises `SocketCheckError("cannot_connect")`; form re-shown with `errors == {"base": "cannot_connect"}`; no entry created. Repeat for `bad_certificate` and `no_snapshot`.
  - `test_a_good_socket_creates_the_entry`: `data` holds transport, host `192.0.2.10`, port, both paths.
  - `test_reconfigure_changes_the_transport_in_place`: the entry id is unchanged and entities are not re-registered.
  - `test_user_step_aborts_when_yaml_is_missing`.

- [ ] **Step 2: Run** `pytest tests/test_config_flow.py -v`. Expected: FAIL.

- [ ] **Step 3: Implement** the three steps and update both translation files, including the error strings, with US English. The `socket` step validates that both paths exist and are readable before calling `check_socket`; a missing file is `errors == {"base": "file_not_found"}`.

- [ ] **Step 4: Run** `pytest tests/test_config_flow.py -v`, then `pytest -q`. Expected: PASS.

- [ ] **Step 5: Commit** `git commit -am "Setup flow: choose the transport and its connection"`.

### Task 5: Socket framing (pure functions)

**Files:**
- Create: `custom_components/i3_atom/transport_socket.py` (framing part)
- Test: `tests/test_transport_socket.py`

**Interfaces:**
- Produces: `def encode_message(topic: str, payload: str) -> bytes` returning `json.dumps({"topic": topic, "payload": payload}, separators=(",", ":")).encode() + b"\x00"`. `class MessageSplitter` with `feed(self, data: bytes) -> list[dict]` returning every complete top-level JSON object seen so far and keeping the remainder buffered. Brace counting must ignore braces inside strings and honor `\"` escapes. Garbage between objects (including `0x00` and whitespace) is skipped.

- [ ] **Step 1: Write failing tests**
  - `test_encode_ends_with_one_nul`.
  - `test_two_objects_in_one_read`: `feed(b'{"a":1}{"b":2}')` gives two dicts.
  - `test_an_object_split_across_reads`: `feed(b'{"topic":"x","pay')` gives `[]`, then `feed(b'load":"1"}')` gives one dict.
  - `test_braces_inside_strings_do_not_split`: `{"payload":"{\"a\":\"}\"}"}` yields exactly one dict whose payload is the string.
  - `test_escaped_quote_inside_a_string`.
  - `test_nul_and_whitespace_between_objects_are_skipped`.
  - `test_invalid_json_is_dropped_and_the_next_object_still_parses`.

- [ ] **Step 2: Run** `pytest tests/test_transport_socket.py -v`. Expected: FAIL.

- [ ] **Step 3: Implement** both. A byte-wise state machine (depth, in-string, escape) is the approach; decode each complete object slice with `json.loads` and drop it on `ValueError`.

- [ ] **Step 4: Run.** Expected: PASS.

- [ ] **Step 5: Commit** `git add -A && git commit -m "Socket framing: NUL-terminated writes and a string-aware splitter"`.

### Task 6: `SocketTransport` and the connection check

**Files:**
- Modify: `custom_components/i3_atom/transport_socket.py`, `__init__.py` (`_build_transport`)
- Test: `tests/test_transport_socket.py`, fake server in `tests/conftest.py`

**Interfaces:**
- Consumes: `encode_message`, `MessageSplitter` (Task 5); `Transport`, `Message` (Task 1).
- Produces: `class SocketTransport(hass, host: str, port: int, cert_path: str, key_path: str)` implementing `Transport` with `client_id == "socket"`. `async_start` opens the TLS connection, with no peer verification (the controller's certificate is self-signed and identical across devices), presenting the client certificate, and starts a reader task; it raises `ConfigEntryNotReady` when the connection cannot be made. `async_subscribe` records the callback by exact topic; there is no wire subscription, because the controller streams everything. `async_publish` writes `encode_message(topic, payload)`. Messages from the controller are decoded into `Message(topic, payload)` where a non-string `payload` is passed through `json.dumps`, and a string payload is passed as is. Reconnect: exponential backoff from 1 s to 60 s, `on_connection(False)` on loss and `True` on success. The TLS context is built in an executor (`load_cert_chain` blocks).
- Also produces: `async def check_socket(host, port, cert_path, key_path) -> None` (raises `SocketCheckError(reason)`) that connects, and waits up to 30 s for the first message (the snapshot can begin several seconds after connect). Reasons: `cannot_connect` (refused or timed out), `bad_certificate` (TLS alert or unreadable key), `no_snapshot` (connected but silent).
- Fake server in `conftest.py`: `fake_controller` fixture, an `asyncio` TLS server on `127.0.0.1` with a throwaway certificate generated in the fixture (no committed key material), that records received frames and can `send(bytes)` and `close()`.

- [ ] **Step 1: Write failing tests**
  - `test_messages_from_the_controller_reach_subscribers`.
  - `test_publish_arrives_nul_terminated`.
  - `test_a_snapshot_burst_in_one_read_is_delivered_in_order`.
  - `test_losing_the_connection_reports_false_then_reconnects_and_reports_true` (patch the backoff to 0.01 s).
  - `test_a_message_split_across_reads_is_delivered_once`.
  - `test_check_socket_reports_each_reason` (refused port, a server that closes on TLS handshake, a server that is silent).
  - `test_start_with_nothing_listening_is_not_ready`.

- [ ] **Step 2: Run** them. Expected: FAIL.

- [ ] **Step 3: Implement** `SocketTransport`, `check_socket`, `SocketCheckError`, and the socket branch of `_build_transport`.

- [ ] **Step 4: Run** `pytest -q`. Expected: all pass.

- [ ] **Step 5: Commit** `git add -A && git commit -m "Add the local mTLS socket transport"`.

### Task 7: End-to-end with the hub, docs, version

**Files:**
- Modify: `tests/test_integration.py`, `README.md`, `manifest.json` (version `0.7.0`)

- [ ] **Step 1: Write failing tests** using the fake controller and a socket entry: `test_a_light_follows_a_value_from_the_socket`, `test_a_command_is_sent_to_the_socket`, `test_a_heartbeat_over_the_socket_keeps_the_controller_live`, `test_a_snapshot_after_reconnect_refreshes_state`.

- [ ] **Step 2: Run**; expect FAIL. **Step 3:** fix whatever the Hub assumed about MQTT that these expose. **Step 4:** `pytest -q` all pass.

- [ ] **Step 5: Document and commit.** In `README.md` add a "Local socket" section: what it is, that the controller allows at most 5 enrolled client certificates, that enrollment is done once over Bluetooth with an external tool (no site values in the text), and the setup steps. Commit with `git commit -am "0.7.0: a local socket transport, chosen at setup"`.

## Self-review

- Spec coverage: interface (T1, T2), UI choice and Reconfigure (T4), existing installs (T2, T3), no broker needed (T3, T6), socket protocol constraints (T5, T6), liveness over the socket (T7), public-repo hygiene (Global Constraints, T6 throwaway certificate).
- Types: `Message`, `Transport`, `MqttTransport`, `SocketTransport`, `check_socket`, `SocketCheckError`, `_build_transport` are named identically wherever they appear.
- Open item the spec left to the builder: whether heartbeats keep arriving over the socket after the snapshot; T7's heartbeat test uses the fake, so verify against a live controller before releasing 0.7.0.

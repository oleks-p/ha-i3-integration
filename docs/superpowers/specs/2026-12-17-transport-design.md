# Transport abstraction and local socket option: design

Status: approved by the owner on 2026-12-17. Size: a project (three stages).

## Intent

`i3_atom` reaches a controller only through Home Assistant's MQTT integration.
The controller also serves the same topic tree over a mutual-TLS TCP socket
(port 12345) on the LAN, and sends a full state snapshot on connect. Offering
that as a second transport removes the broker as a dependency and fixes the
"blank after restart" problem at its source. The owner chooses the transport
when first setting the integration up.

## Goals

- One transport interface; MQTT and local socket are two implementations.
- The transport is chosen in the UI setup flow, and can be changed by Reconfigure.
- Existing installs keep working untouched (no data in the entry means MQTT).
- A site using the socket needs no MQTT broker and no MQTT integration.

## Non-goals

- No change to entities, YAML packages, the entity registry, or the topic model.
- No UI for the entity list; it stays in YAML.
- No BLE enrollment inside Home Assistant (done once with an external tool).
- No retry of the controller verbs that were silently ignored (system reads).

## Anti-goals

- Per-site values (host, certificate paths, controller ids, site names) must
  never appear in this public repository, its tests, fixtures or docs.
- Switching transport must not rename or recreate any entity.

## Constraints

- The controller holds at most 5 client certificates.
- Socket messages are JSON objects, each terminated by one NUL byte on send;
  replies arrive as concatenated JSON objects with no delimiter.
- Socket topics have the same shape as MQTT ones; only the root differs
  (`/devices/<client>/...` versus `/devices/socket/...`).
- `manifest.json` currently requires `mqtt`; it must become optional.

## Approaches considered

1. **Second, separate integration.** Duplicates about 2,800 lines and splits
   the registry. Rejected.
2. **Transport interface inside `i3_atom`, settings in the config entry**
   (chosen). One code base, one set of entities, a real setup step.
3. **Transport chosen in YAML only.** Least work, but the owner asked for a
   choice during setup. Rejected.

## Design

- `transport.py`: `Transport` protocol with `async_start()`, `async_stop()`,
  `subscribe(topic, callback)`, `publish(topic, payload)`, `connected`, and a
  connection-status callback.
- `transport_mqtt.py`: today's behavior, moved. Discovery suppression and
  re-announce become MQTT-only duties inside it.
- `transport_socket.py`: mTLS client, NUL-terminated writes, string-aware
  splitting of concatenated JSON, reconnect with backoff, root `socket`.
- `Hub` receives a `Transport` and no longer imports `mqtt`.
- Config entry data: `transport` (`mqtt` | `socket`); for `socket` also `host`,
  `port`, `cert_path`, `key_path`. Absent data means `mqtt`.
- Setup flow: a transport step, then (socket only) a connection step that
  tests the connection before saving. A Reconfigure step edits them.
- A YAML block no longer creates an entry by itself (decided during execution):
  the integration is offered under "Discovered" and the transport is chosen in
  the setup flow. Entries made before this keep working as MQTT. `mqtt` moves from `dependencies`
  to `after_dependencies`, and is awaited only for the MQTT transport.

## Stages

1. Interface and MQTT implementation; no behavior change; existing tests pass.
2. Config flow: transport selection, Reconfigure, translations, tests.
3. Socket implementation, tested against a fake server replaying a snapshot.

## Left to the builder

Names of constants, the test fake's shape, backoff timings, and how liveness
reads heartbeat topics over the socket (to be verified against a live
controller during stage 3).

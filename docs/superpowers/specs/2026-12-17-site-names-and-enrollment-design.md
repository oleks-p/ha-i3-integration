# Site names outside the integration folder, and a certificate without typing paths

Status: approved by the owner on 2026-12-17 (two stages; build only, no release or
deploy until asked).

## Intent

1. An update of the integration (HACS replaces the whole folder) must not touch
   a site's entity names, which are one house's rooms and must not live in the
   public repository or the integration folder.
2. Setting up the local connection must not ask anyone to type file paths.

## Stage 1 (works on every host)

**Names.** The integration reads a site-owned file from the Home Assistant
config folder: `<config>/i3_atom/names/<language>.json`, shaped like a
translation bundle: `{"entity": {"light": {"hall_sconce": {"name": "..."}}}}`.
Order: the instance language, its base language, `en`. Read at entry setup, so
`i3_atom.reload` picks up a change without a restart. A key present there wins;
otherwise today's behavior (the integration's own translation bundle, then the
configured `name`). The integration's `translations/` stays generic.
The platform installs the files with a plain copy (no merge) next to the
existing installer.

**Certificate by upload.** The local-connection step asks for the controller
address and port, and for the client certificate and key as file uploads (Home
Assistant's file selector). The files are checked (they parse, and the key
belongs to the certificate), then stored with mode 0600 under
`<config>/.storage/i3_atom/`; the entry keeps their paths, which nobody types.
On Reconfigure the uploads are optional and the stored pair is kept. Removing
the entry removes its files.

## Stage 2

**Enroll from Home Assistant over Bluetooth.** Where Home Assistant has a
Bluetooth adapter, the local-connection step offers to enroll: pick the
controller from the discovered Bluetooth devices, enter its PIN and a name. The
integration creates an RSA-2048 key pair and a self-signed certificate
(`CN=Self-Signed ESP32 TCP SSL`), unlocks the controller, refuses if it already
holds five keys, enrolls the certificate, stores the pair as above and tests the
socket. The PIN is never stored or logged, and a refused PIN is not retried.
**Discovery.** The controller's `_i3connect._tcp` advertisement fills in the
address.
Upload stays the path on hosts without Bluetooth.

## Goals / non-goals / anti-goals

- Goals: no typed paths; names survive updates; upload works everywhere.
- Non-goals: moving names into the YAML; a new HACS setting; BLE proxies;
  removing keys from the controller (the tool does that).
- Anti-goals: site names, hosts, controller ids or PINs in this repository or in
  logs; a private key leaving the Home Assistant host.

## Constraints

- The controller holds at most 5 client certificates and locks BLE behind a PIN;
  one unlock attempt per run, never guessed or retried.
- Explicit MTU acquisition crashed bluetoothd on the house host: never call it.
- Public repository: placeholders only in tests and docs.

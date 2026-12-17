# Site names and enrollment: plan

Spec: docs/superpowers/specs/2026-12-17-site-names-and-enrollment-design.md
Branch: names-and-enrollment (build only; no merge, release or deploy until asked).

Constraints: as in the spec, plus: the whole suite stays green after each task;
tests use placeholder ids and 192.0.2.x; commits end with
`Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Task 1: site names file (integration)
Files: `names.py` (new), `__init__.py`, `entity.py`; tests `test_names.py`.
Produces: `async_load_names(hass) -> dict[tuple[str, str], str]` keyed `(platform, key)`;
`Hub.site_names`. Entity: a key found in `site_names` sets `_attr_has_entity_name=True`
and `_attr_name=<name>`; else unchanged.
Tests: instance language file wins; base-language then `en` fallbacks; missing file
and invalid JSON are quietly empty (one log line); a configured name still shows when
nothing matches; reload picks up an edited file.

## Task 2: platform installs the names files
Files (platform repo): `tools/install_i3_translations.py` gains `--names-into <config dir>`
(plain copy of each generated bundle to `<config>/i3_atom/names/<lang>.json`; refuses a
directory without `configuration.yaml`; `--check` reports differences); Makefile target
`install-names`; tests. The old merge mode stays until sites migrate.

## Task 3: certificate by upload (setup flow)
Files: `config_flow.py`, `certs.py` (new: parse, match, store, remove), `__init__.py`
(`async_remove_entry`), translations/strings, manifest `after_dependencies += file_upload`;
tests `test_certs.py`, `test_config_flow.py`.
Produces: `certs.validate_pair(cert_pem: bytes, key_pem: bytes) -> None` (raises
`CertError(reason)` with reason in `unreadable`, `key_mismatch`); `certs.store_pair(hass,
cert_pem, key_pem) -> tuple[str, str]` (paths, mode 0600); `certs.remove_pair(hass, entry)`.
Entry data keeps `cert_path`/`key_path`. Typed paths and `file_not_found` are removed.

## Task 4: BluFi enrollment client
Files: `ble.py` (new); tests `test_ble.py` with a scripted fake GATT peer.
Produces: `async def enroll_over_ble(client, pin, name, cert_pem) -> EnrollResult` where
`client` is a bleak-style client (start_notify, write_gatt_char); unlock (one attempt),
list keys (refuse at 5), enroll, list again. Errors: `PinRefused`, `KeyLimit`,
`EnrollFailed`. Framing, string encoding and opcodes are those of the working tool
(`tools/i3_ble.py` in the platform repo). Never logs the PIN.

## Task 5: enrollment in the setup flow, and discovery
Files: `config_flow.py`, `certs.py` (generate key pair + certificate), `manifest.json`
(`after_dependencies += bluetooth`, `zeroconf: ["_i3connect._tcp.local."]`), translations;
tests.
Flow: socket step offers "Enroll over Bluetooth" only when HA has a connectable
adapter, otherwise upload only. Enroll step: controller (discovered BLE devices), PIN,
name; then `check_socket`; errors: `pin_refused`, `key_limit`, `ble_failed`.
Zeroconf step pre-fills host and port.

## Task 6: docs and version
README (names file, upload, enrollment, hosts without Bluetooth), version 0.8.0.

"""Entity names from a site-owned file in the config folder, which an update of
the integration cannot touch."""
from __future__ import annotations

import json
import pathlib

from tests.test_integration import RELAY, _conf

KEYED = {**RELAY, "translation_key": "hall_sconce"}


def _names(hass, language: str, name: str) -> pathlib.Path:
    where = pathlib.Path(hass.config.path("i3_atom", "names"))
    where.mkdir(parents=True, exist_ok=True)
    path = where / f"{language}.json"
    path.write_text(json.dumps({"entity": {"light": {"hall_sconce": {"name": name}}}}))
    return path


def _friendly(hass) -> str:
    return hass.states.get("light.hall_sconce").attributes["friendly_name"]


async def test_a_site_names_file_names_the_entity(hass, setup_i3):
    _names(hass, "en", "Sconce from the site file")
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Sconce from the site file"


async def test_the_instance_language_wins_over_english(hass, setup_i3):
    hass.config.language = "uk"
    _names(hass, "en", "English")
    _names(hass, "uk", "Українською")
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Українською"


async def test_a_regional_language_falls_back_to_its_base(hass, setup_i3):
    hass.config.language = "uk-UA"
    _names(hass, "uk", "Базова")
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Базова"


async def test_english_is_the_last_resort(hass, setup_i3):
    hass.config.language = "de"
    _names(hass, "en", "English")
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "English"


async def test_with_no_file_the_configured_name_is_kept(hass, setup_i3):
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Hall sconce"


async def test_a_file_that_is_not_json_is_survivable(hass, setup_i3, caplog):
    where = pathlib.Path(hass.config.path("i3_atom", "names"))
    where.mkdir(parents=True, exist_ok=True)
    (where / "en.json").write_text("{not json")
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Hall sconce"
    assert "en.json" in caplog.text


async def test_a_name_for_another_entity_is_not_used(hass, setup_i3):
    where = pathlib.Path(hass.config.path("i3_atom", "names"))
    where.mkdir(parents=True, exist_ok=True)
    (where / "en.json").write_text(json.dumps(
        {"entity": {"light": {"someone_else": {"name": "Not mine"}}}}))
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Hall sconce"


async def test_reloading_picks_up_an_edited_file(hass, setup_i3):
    path = _names(hass, "en", "Before")
    entry = await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Before"
    path.write_text(json.dumps({"entity": {"light": {"hall_sconce": {"name": "After"}}}}))
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _friendly(hass) == "After"


async def test_a_deeply_nested_file_does_not_stop_setup(hass, setup_i3):
    where = pathlib.Path(hass.config.path("i3_atom", "names"))
    where.mkdir(parents=True, exist_ok=True)
    (where / "en.json").write_text("[" * 200000)
    await setup_i3(_conf(KEYED))
    assert _friendly(hass) == "Hall sconce"

"""Entity names that belong to a site, kept where an update cannot reach them.

Home Assistant resolves a translated name from a bundle inside the
integration's own folder, and updating the integration replaces that folder.
A site's names - its rooms - are therefore read from the configuration folder
instead: `<config>/i3_atom/names/<language>.json`, shaped like a translation
bundle (`{"entity": {"light": {"<key>": {"name": "..."}}}}`).

The file for the instance's language wins, then its base language, then
English. Nothing found is not an error: the entity keeps the name it is
configured with.
"""
from __future__ import annotations

import json
import logging
import pathlib

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

NAMES_DIR = ("i3_atom", "names")


def _read(path: str) -> dict[tuple[str, str], str] | None:
    """The names in one file, None where it does not exist or cannot be used."""
    file = pathlib.Path(path)
    if not file.is_file():
        return None
    try:
        bundle = json.loads(file.read_text(encoding="utf-8"))
        entity = bundle["entity"]
        return {
            (platform, key): value["name"]
            for platform, keys in entity.items()
            for key, value in keys.items()
            if isinstance(value, dict) and isinstance(value.get("name"), str)
        }
    except (OSError, ValueError, KeyError, AttributeError, TypeError,
            RecursionError) as exc:
        _LOGGER.error("the site's names in %s cannot be used: %s", file, exc)
        return None


async def async_load_names(hass: HomeAssistant) -> dict[tuple[str, str], str]:
    """The site's names by (platform, key), from the first usable file."""
    language = hass.config.language
    for candidate in dict.fromkeys((language, language.split("-")[0], "en")):
        names = await hass.async_add_executor_job(
            _read, hass.config.path(*NAMES_DIR, f"{candidate}.json"))
        if names is not None:
            return names
    return {}

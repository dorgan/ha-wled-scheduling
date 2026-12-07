"""Resolve the Home Assistant light that can power a WLED controller."""

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

WLED_DOMAIN = "wled"


def entity_registry_id(registry: er.EntityRegistry, reference: str) -> str:
    """Use the stable registry ID for a saved entity reference when possible."""
    entry = registry.async_get(reference)
    return entry.id if entry is not None else reference


def controller_light(
    hass: HomeAssistant, registry: er.EntityRegistry, controller_entry: er.RegistryEntry
) -> er.RegistryEntry | None:
    """Find the available main light or the only available segment for a controller."""
    if controller_entry.platform != WLED_DOMAIN or controller_entry.device_id is None:
        return None

    segments: list[er.RegistryEntry] = []
    has_disabled_light = False
    for entity in er.async_entries_for_device(
        registry, controller_entry.device_id, include_disabled_entities=True
    ):
        if (
            entity.platform != WLED_DOMAIN
            or entity.domain != LIGHT_DOMAIN
            or entity.config_entry_id != controller_entry.config_entry_id
        ):
            continue
        if entity.disabled:
            has_disabled_light = True
            continue
        state = hass.states.get(entity.entity_id)
        if state is None or state.state not in (STATE_ON, STATE_OFF):
            continue
        if entity.translation_key == "main":
            return entity
        segments.append(entity)

    # One visible segment is insufficient if other light entities are disabled.
    if len(segments) == 1 and not has_disabled_light:
        return segments[0]
    return None

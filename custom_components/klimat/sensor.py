"""Encje Klimatu — to, co panel i automatyzacje mogą odczytać bez karty.

Dotąd temperatura zadana żyła wyłącznie w pamięci dodatku i pokazywała ją
tylko własna karta. Przez to każdy inny kafelek musiał czytać prosto z
głowicy — a ta w trybie zaworu pokazuje 35 albo 4 stopnie, czyli nieprawdę.

Tu wystawiamy dla każdego pokoju dwie encje:

    sensor.klimat_<pokoj>_zadana   — ile Klimat chce mieć w pokoju
    sensor.klimat_<pokoj>_stan     — grzeje / osiągnięta / wyłączone / awaria
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_UPDATE, VALVE_OPEN_TEMP

# odstęp od nastawy, poniżej którego uznajemy temperaturę za osiągniętą
REACHED_GAP = 0.15


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    store = hass.data.get(DOMAIN, {}).get("data")
    if store is None:
        return

    entities: list[SensorEntity] = []
    for room in store.data.get("rooms", []):
        name = room.get("name")
        if not name:
            continue
        entities.append(KlimatTargetSensor(store, name))
        entities.append(KlimatStateSensor(store, name))

    async_add_entities(entities, True)


def _slug(name: str) -> str:
    out = name.lower()
    for a, b in (("ą", "a"), ("ć", "c"), ("ę", "e"), ("ł", "l"), ("ń", "n"),
                 ("ó", "o"), ("ś", "s"), ("ź", "z"), ("ż", "z"), (" ", "_")):
        out = out.replace(a, b)
    return "".join(ch for ch in out if ch.isalnum() or ch == "_")


class _KlimatBase(SensorEntity):
    """Wspólna część: odnajduje swój pokój w konfiguracji dodatku."""

    _attr_should_poll = True
    _attr_has_entity_name = False

    def __init__(self, store, room_name: str) -> None:
        self._store = store
        self._room_name = room_name

    async def async_added_to_hass(self) -> None:
        """Dodatek sam mówi, kiedy przeliczył nastawy — nie czekamy na odpytanie."""
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self.async_write_ha_state)
        )

    @property
    def _room(self) -> dict[str, Any] | None:
        for room in self._store.data.get("rooms", []):
            if room.get("name") == self._room_name:
                return room
        return None

    @property
    def available(self) -> bool:
        return self._room is not None


class KlimatTargetSensor(_KlimatBase):
    """Temperatura, jaką Klimat chce mieć w tym pokoju."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermostat"

    def __init__(self, store, room_name: str) -> None:
        super().__init__(store, room_name)
        self._attr_name = f"Klimat {room_name} zadana"
        self._attr_unique_id = f"klimat_{_slug(room_name)}_target"

    @property
    def native_value(self) -> float | None:
        value = self._store.targets.get(self._room_name)
        try:
            return round(float(value), 1)
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        room = self._room or {}
        turbo = self._store._turbo.get(self._room_name)
        return {
            "powod": self._store.reasons.get(self._room_name),
            "turbo": bool(turbo),
            "turbo_cel": (turbo or {}).get("temp"),
            "tryb_zaworu": bool(self._store.valve.get(self._room_name)),
            "ostrzezenie": self._store.health.get(self._room_name),
            "czujnik": room.get("sensor"),
            "glowica": room.get("heat"),
            "klimatyzacja": room.get("cool"),
        }


class KlimatStateSensor(_KlimatBase):
    """Stan pokoju jednym słowem — do pokazania na planie i w automatyzacjach."""

    _attr_icon = "mdi:radiator"

    def __init__(self, store, room_name: str) -> None:
        super().__init__(store, room_name)
        self._attr_name = f"Klimat {room_name} stan"
        self._attr_unique_id = f"klimat_{_slug(room_name)}_state"

    @property
    def native_value(self) -> str:
        store = self._store
        room = self._room
        if room is None:
            return "brak"

        if (store.health.get(self._room_name) or "").startswith("stalled"):
            return "awaria"

        if store._turbo.get(self._room_name):
            return "turbo"

        heat = room.get("heat")
        if not heat:
            return "brak"

        state = self.hass.states.get(heat)
        if state is None or state.state in ("unavailable", "unknown"):
            return "niedostępna"
        if state.state == "off":
            return "wyłączone"

        # Tryb zaworu: głowica dostaje skrajne nastawy, więc o grzaniu mówi
        # sama nastawa, a nie to, co urządzenie raportuje jako hvac_action.
        if store.valve.get(self._room_name):
            try:
                sent = float(state.attributes.get("temperature"))
            except (TypeError, ValueError):
                return "osiągnięta"
            return "grzeje" if sent >= VALVE_OPEN_TEMP - 1 else "osiągnięta"

        action = state.attributes.get("hvac_action")
        if action == "heating":
            return "grzeje"
        if action in ("idle", "off"):
            return "osiągnięta"

        # Brak hvac_action — porównujemy zmierzoną temperaturę z nastawą.
        target = store.targets.get(self._room_name)
        current = store.room_temp(room)
        if target is None or current is None:
            return "osiągnięta"
        return "grzeje" if current < float(target) - REACHED_GAP else "osiągnięta"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        room = self._room or {}
        floor = self._store.floor.get(self._room_name) or {}
        return {
            "powod": self._store.reasons.get(self._room_name),
            "zadana": self._store.targets.get(self._room_name),
            "zmierzona": self._store.room_temp(room) if room else None,
            "podlogowka": bool(room.get("heat_switch")),
            "podlogowka_grzeje": floor.get("on"),
        }

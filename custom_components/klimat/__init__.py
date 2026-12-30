"""Dodatek Klimat — harmonogram i reguły ogrzewania/chłodzenia.

Jedno miejsce decyduje, jaka temperatura ma być teraz w danym pokoju:

    harmonogram  →  reguły (mogą go nadpisać)  →  komenda do urządzenia

Dzięki temu nie ma dwóch automatyzacji walczących o ten sam grzejnik.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.components import websocket_api
from homeassistant.util import dt as dt_util

from .card import async_setup_card
from .const import (
    DOMAIN, STORAGE_KEY, STORAGE_VERSION, DEFAULT_DATA, TICK_SECONDS,
    TURBO_MAX_MIN, VERSION,
    FLOOR_CYCLE_MIN, FLOOR_SPAN, FLOOR_MIN_ON_MIN, FLOOR_DEFAULT_RATE,
    FLOOR_MAX_LEAD_MIN, FLOOR_BLIND_DUTY, LEARN_STORAGE_KEY,
    TURBO_STOP_MARGIN, TURBO_OVERSHOOT, TURBO_FAN_MAX,
    STALL_MIN_MINUTES, STALL_MIN_RISE, STALL_MIN_GAP, MANUAL_AC_MIN_MIN,
    SIGNAL_UPDATE,
    VALVE_OPEN_TEMP, VALVE_CLOSE_TEMP, VALVE_HYST, SENSOR_GAP_WARN,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# encje wystawiane na zewnątrz: temperatura zadana i stan każdego pokoju
PLATFORMS: list[str] = ["sensor"]


class KlimatData:
    """Harmonogram, reguły i silnik, który je wykonuje."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = _with_defaults({})
        self._unsub_timer = None
        self._unsub_states = None
        # co ostatnio wysłaliśmy do pokoju i w którym bloku harmonogramu —
        # po tym poznajemy, że ktoś zmienił temperaturę ręcznie
        self._applied: dict[str, dict[str, Any]] = {}
        # dlaczego pokój ma akurat taką temperaturę — karta to pokazuje
        self.reasons: dict[str, str] = {}
        # o której harmonogram przejmie z powrotem stery
        self._next_change: dict[str, float | None] = {}
        # blok, w którym zastaliśmy urządzenie wyłączone ręcznie —
        # wyłączenie obowiązuje do końca tego bloku, potem harmonogram wraca
        self._off_block: dict[str, str] = {}
        # pokoje w trybie turbo: {nazwa: {"temp": float, "started": datetime}}
        self._turbo: dict[str, dict[str, Any]] = {}
        # podłogówka: bieżący cykl grzania, próbki do nauki i ręczne nadpisania
        self._cycle: dict[str, dict[str, Any]] = {}
        self._samples: dict[str, dict[str, Any]] = {}
        self._manual: dict[str, dict[str, Any]] = {}
        # co pokazać na kafelku: zadana temperatura i stan podłogówki
        self.targets: dict[str, float] = {}
        self.floor: dict[str, dict[str, Any]] = {}
        # "grzeje, a zimno": próbki do wykrycia, że nic nie rośnie
        self._stall: dict[str, dict[str, Any]] = {}
        # ostrzeżenia dla karty: {pokój: "stalled:42"}
        self.health: dict[str, str] = {}
        # głowice pracujące jako zwykły zawór: {pokój: True/False}
        self.valve: dict[str, bool] = {}
        # klimatyzacja włączona ręcznie poza Klimatem — zostawiamy ją w spokoju
        self._ac_manual: dict[str, dict[str, Any]] = {}
        self.ac_info: dict[str, dict[str, Any]] = {}
        # zmierzone tempo grzania pokojów — przeżywa restart HA
        self._learn_store: Store = Store(hass, STORAGE_VERSION, LEARN_STORAGE_KEY)
        self.learn: dict[str, Any] = {"rate": {}}

    # ---------- zapis i odczyt ----------

    async def async_load(self) -> None:
        stored = await self._store.async_load()
        if stored:
            self.data = _with_defaults(stored)
        learned = await self._learn_store.async_load()
        if learned:
            self.learn = learned

    async def async_save(self, data: dict[str, Any]) -> None:
        self.data = _with_defaults(data or {})
        await self._store.async_save(self.data)
        self._applied.clear()
        self._resubscribe()
        await self.async_apply()

    # ---------- cykl życia ----------

    def start(self) -> None:
        self._unsub_timer = async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=TICK_SECONDS)
        )
        self._resubscribe()

    def stop(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None

    def _watched_entities(self) -> list[str]:
        """Encje, których zmiana ma natychmiast przeliczyć temperatury."""
        out: list[str] = []
        if self.data.get("season_entity"):
            out.append(self.data["season_entity"])
        for room in self.data.get("rooms", []):
            if room.get("window"):
                out.append(room["window"])
        out.extend(self.data.get("rules", {}).get("away", {}).get("persons", []) or [])
        return list({e for e in out if e})

    def _resubscribe(self) -> None:
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        watched = self._watched_entities()
        if watched:
            self._unsub_states = async_track_state_change_event(
                self.hass, watched, self._on_state_event
            )

    async def _tick(self, _now) -> None:
        await self.async_apply()

    @callback
    def _on_state_event(self, _event) -> None:
        self.hass.async_create_task(self.async_apply())

    # ---------- odczyt stanu świata ----------

    def _is_summer(self) -> bool:
        ent = self.data.get("season_entity")
        if not ent:
            return False
        state = self.hass.states.get(ent)
        return bool(state and state.state == "on")

    def _nobody_home(self) -> bool:
        rule = self.data.get("rules", {}).get("away", {})
        persons = rule.get("persons") or []
        if not persons:
            return False
        for ent in persons:
            state = self.hass.states.get(ent)
            if state is None:
                continue
            if state.state == "home":
                return False
        return True

    def _window_open(self, room: dict) -> bool:
        rule = self.data.get("rules", {}).get("window_open", {})
        ent = room.get("window")
        if not ent:
            return False
        state = self.hass.states.get(ent)
        if state is None or state.state != "on":
            return False
        delay = float(rule.get("delay_min", 2) or 0)
        if delay <= 0:
            return True
        open_for = (dt_util.utcnow() - state.last_changed).total_seconds() / 60
        return open_for >= delay

    # ---------- harmonogram ----------

    def _level_temp(self, key: str) -> float | None:
        for lvl in self.data.get("levels") or []:
            if lvl.get("key") == key:
                try:
                    return float(lvl.get("t"))
                except (TypeError, ValueError):
                    return None
        return None

    @staticmethod
    def _next_boundary(day_blocks: list[dict], hour_float: float) -> float:
        """Godzina, o której zacznie obowiązywać kolejny blok (24 = północ)."""
        for b in sorted(day_blocks or [], key=lambda x: float(x.get("h", 0))):
            h = float(b.get("h", 0))
            if h > hour_float:
                return h
        return 24.0

    def _block_at(self, day_blocks: list[dict], hour_float: float) -> tuple[float | None, float | None]:
        """Zwraca (temperatura, godzina startu bloku) obowiązujące o danej porze.

        Blok może wskazywać poziom (Komfort, Eko, Noc…) zamiast konkretnej liczby —
        wtedy temperatura bierze się z definicji poziomu, więc zmiana poziomu
        przestawia wszystkie bloki, które się na niego powołują.
        """
        if not day_blocks:
            return None, None
        blocks = sorted(day_blocks, key=lambda b: float(b.get("h", 0)))
        current = None
        for b in blocks:
            if float(b.get("h", 0)) <= hour_float:
                current = b
            else:
                break
        if current is None:
            # przed pierwszym blokiem obowiązuje ostatni blok z poprzedniej doby
            current = blocks[-1]

        temp = None
        if current.get("lvl"):
            temp = self._level_temp(current["lvl"])
        if temp is None:
            try:
                temp = float(current.get("t"))
            except (TypeError, ValueError):
                return None, None
        try:
            return temp, float(current.get("h", 0))
        except (TypeError, ValueError):
            return None, None

    def _temp_of(self, block: dict) -> float | None:
        """Temperatura bloku — z poziomu, jeśli blok się na niego powołuje."""
        if block.get("lvl"):
            temp = self._level_temp(block["lvl"])
            if temp is not None:
                return temp
        try:
            return float(block.get("t"))
        except (TypeError, ValueError):
            return None

    def next_block(self, room: dict) -> tuple[float | None, float | None]:
        """(temperatura kolejnego bloku, za ile minut się zacznie)."""
        days = room.get("days") or []
        if len(days) != 7:
            return None, None
        now = dt_util.now()
        hour = now.hour + now.minute / 60

        today = sorted(days[now.weekday()] or [], key=lambda b: float(b.get("h", 0)))
        for b in today:
            h = float(b.get("h", 0))
            if h > hour:
                return self._temp_of(b), (h - hour) * 60

        tomorrow = sorted(days[(now.weekday() + 1) % 7] or [], key=lambda b: float(b.get("h", 0)))
        if tomorrow:
            b = tomorrow[0]
            return self._temp_of(b), (24 - hour + float(b.get("h", 0))) * 60
        return None, None

    @staticmethod
    def is_floor(room: dict) -> bool:
        return bool(room.get("heat_switch"))

    @staticmethod
    def is_valve(room: dict) -> bool:
        """Głowica traktowana jak kurek — wymaga własnego czujnika w pokoju."""
        return bool(room.get("valve") and room.get("heat") and room.get("sensor"))

    def heat_rate(self, name: str) -> float:
        """Ile stopni na godzinę ten pokój potrafi urosnąć — zmierzone u siebie."""
        try:
            return float((self.learn.get("rate") or {}).get(name, FLOOR_DEFAULT_RATE))
        except (TypeError, ValueError):
            return FLOOR_DEFAULT_RATE

    def target_entity(self, room: dict) -> str | None:
        heat, cool = room.get("heat"), room.get("cool")
        if self._is_summer():
            return cool or heat
        return heat or cool

    def room_temp(self, room: dict) -> float | None:
        """Zmierzona temperatura pokoju — ze ściennego czujnika, nie z głowicy."""
        ent = room.get("sensor")
        if ent:
            state = self.hass.states.get(ent)
            if state is not None:
                try:
                    return float(state.state)
                except (TypeError, ValueError):
                    pass
        for ent in (room.get("heat"), room.get("cool")):
            if not ent:
                continue
            state = self.hass.states.get(ent)
            if state is None:
                continue
            try:
                return float(state.attributes.get("current_temperature"))
            except (TypeError, ValueError):
                continue
        return None

    def can_turbo(self, room: dict) -> bool:
        """Turbo wymaga grzejnika i klimatyzacji, która umie grzać."""
        if not room.get("heat") or not room.get("cool"):
            return False
        state = self.hass.states.get(room["cool"])
        return bool(state and "heat" in (state.attributes.get("hvac_modes") or []))

    def wake_mode(self, room: dict, state) -> str | None:
        """Tryb, w który wprowadzamy urządzenie, gdy harmonogram je budzi."""
        modes = list(state.attributes.get("hvac_modes") or [])
        if not modes:
            return None
        cooling = room.get("cool") and self.target_entity(room) == room.get("cool")
        wanted = ["cool", "auto", "heat_cool"] if cooling else ["heat", "auto", "heat_cool"]
        for mode in wanted:
            if mode in modes:
                return mode
        for mode in modes:
            if mode != "off":
                return mode
        return None

    def other_entity(self, room: dict) -> str | None:
        """Urządzenie, które w tej porze roku ma milczeć."""
        heat, cool = room.get("heat"), room.get("cool")
        target = self.target_entity(room)
        for ent in (heat, cool):
            if ent and ent != target:
                return ent
        return None

    # ---------- wykonanie ----------

    def desired_for_room(self, room: dict) -> tuple[float | None, str, str]:
        """Docelowa temperatura, powód i identyfikator bieżącego bloku."""
        rules = self.data.get("rules", {})

        days = room.get("days") or []
        base = None
        block_key = "brak"
        if len(days) == 7:
            now = dt_util.now()
            base, block_h = self._block_at(
                days[now.weekday()], now.hour + now.minute / 60
            )
            if block_h is not None:
                block_key = f"{now.weekday()}:{block_h}"

        reason = "schedule"
        temp = base
        self._next_change[room.get("name") or "?"] = (
            self._next_boundary(days[dt_util.now().weekday()], dt_util.now().hour + dt_util.now().minute / 60)
            if len(days) == 7 else None
        )

        name = room.get("name") or "?"

        # Ręczne ustawienie w pokoju bez termostatu (podłogówka na przełączniku) —
        # obowiązuje do końca bieżącego bloku, tak jak wszędzie indziej.
        manual = self._manual.get(name)
        if manual and manual.get("block") == block_key:
            temp = float(manual["temp"])
            reason = self._until_label(name, "manual")
        elif manual:
            self._manual.pop(name, None)

        # Podłogówka grzeje z wyprzedzeniem: zanim wybije godzina z harmonogramu,
        # musi zdążyć przepchnąć ciepło przez wylewkę.
        if self.is_floor(room) and reason == "schedule":
            nxt, mins = self.next_block(room)
            now_t = self.room_temp(room)
            if nxt is not None and mins is not None and now_t is not None:
                need = nxt - now_t
                if need > 0.1 and (temp is None or nxt > temp):
                    lead = min(FLOOR_MAX_LEAD_MIN, need / self.heat_rate(name) * 60)
                    if mins <= lead:
                        temp = nxt
                        at = dt_util.now() + timedelta(minutes=mins)
                        reason = f"preheat:{at.hour:02d}:{at.minute:02d}"

        away = rules.get("away", {})
        if away.get("enabled") and self._nobody_home():
            t = float(away.get("temp", 17))
            if temp is None or t < temp:
                temp, reason = t, "away"

        win = rules.get("window_open", {})
        if win.get("enabled") and self._window_open(room):
            t = float(win.get("temp", 16))
            if temp is None or t < temp:
                temp, reason = t, "window"

        return temp, reason, block_key

    # ---------- ogrzewanie podłogowe ----------

    @staticmethod
    def _duty(error: float) -> float:
        """Jaka część cyklu ma grzać, przy takiej różnicy do celu."""
        if error <= 0:
            return 0.0
        duty = min(1.0, error / FLOOR_SPAN)
        if duty * FLOOR_CYCLE_MIN < FLOOR_MIN_ON_MIN:
            return 0.0          # kilkusekundowe mrugnięcie przekaźnikiem nic nie da
        if duty > 0.85:
            return 1.0
        return duty

    def _learn_rate(self, name: str, measured: float, heating: bool) -> None:
        """Mierzy, ile stopni na godzinę rośnie ten pokój, gdy grzeje."""
        now = dt_util.utcnow()
        prev = self._samples.get(name)

        if not (heating and prev and prev.get("heating")):
            self._samples[name] = {"t": now, "temp": measured, "heating": heating}
            return

        hours = (now - prev["t"]).total_seconds() / 3600
        if hours < 0.25:
            return              # za krótko, żeby cokolwiek z tego wyliczyć

        delta = measured - prev["temp"]
        self._samples[name] = {"t": now, "temp": measured, "heating": heating}
        if delta <= 0.05:
            return

        rate = max(0.2, min(4.0, delta / hours))
        old = self.heat_rate(name)
        new = round(old * 0.7 + rate * 0.3, 3)
        if abs(new - old) < 0.02:
            return
        self.learn.setdefault("rate", {})[name] = new
        _LOGGER.debug("Klimat: %s grzeje %.2f °C/h", name, new)
        self.hass.async_create_task(self._learn_store.async_save(self.learn))

    async def _run_floor(self, room: dict, name: str) -> None:
        """Podłogówka na przełączniku — grzejemy porcjami, nie włącz/wyłącz."""
        switch = room["heat_switch"]
        state = self.hass.states.get(switch)
        if state is None or state.state in ("unavailable", "unknown"):
            return

        temp, reason, _block = self.desired_for_room(room)
        measured = self.room_temp(room)
        if temp is None:
            return

        # Bez czujnika nie da się regulować do temperatury, ale da się grzać
        # według harmonogramu stałą porcją — lepsze to niż nic. Pokój mówi
        # wtedy wprost, że pracuje na ślepo.
        blind = measured is None
        if blind:
            if reason in ("window", "away"):
                duty_now = 0.0
            else:
                duty_now = self._blind_duty(room)
        else:
            self._learn_rate(name, measured, state.state == "on")
            duty_now = self._duty(temp - measured)

        now = dt_util.utcnow()
        cycle = self._cycle.get(name)
        if cycle is None or (now - cycle["start"]).total_seconds() >= FLOOR_CYCLE_MIN * 60:
            cycle = {"start": now, "duty": duty_now}
            self._cycle[name] = cycle

        elapsed = (now - cycle["start"]).total_seconds() / 60
        want_on = elapsed < cycle["duty"] * FLOOR_CYCLE_MIN

        if want_on and state.state != "on":
            await self.hass.services.async_call(
                "switch", "turn_on", {"entity_id": switch}, blocking=False
            )
        elif not want_on and state.state == "on":
            await self.hass.services.async_call(
                "switch", "turn_off", {"entity_id": switch}, blocking=False
            )

        self.reasons[name] = "floor_blind" if blind else reason
        self.targets[name] = temp
        self.floor[name] = {
            "duty": round(cycle["duty"], 2),
            "on": want_on,
            "rate": round(self.heat_rate(name), 2),
            "blind": blind,
        }

    def _blind_duty(self, room: dict) -> float:
        """Porcja grzania dla podłogówki bez czujnika — ustawiana w karcie."""
        try:
            value = float(room.get("floor_duty"))
        except (TypeError, ValueError):
            return FLOOR_BLIND_DUTY
        return max(0.0, min(1.0, value / 100 if value > 1 else value))

    async def async_set_target(self, name: str, temp: float) -> None:
        """Ręczne zadanie temperatury w pokoju, który nie ma termostatu."""
        room = next(
            (r for r in self.data.get("rooms", []) if (r.get("name") or "?") == name), None
        )
        block_key = "brak"
        if room:
            _t, _r, block_key = self.desired_for_room(room)
        self._manual[name] = {"temp": float(temp), "block": block_key}
        self._cycle.pop(name, None)
        await self.async_apply()

    # ---------- turbo ----------

    async def async_start_turbo(self, name: str, temp: float) -> None:
        """Grzejnik i klimatyzacja grzeją razem, aż pokój osiągnie temperaturę."""
        self._turbo[name] = {"temp": float(temp), "started": dt_util.utcnow()}
        self._applied.pop(name, None)
        self._off_block.pop(name, None)
        await self.async_apply()

    async def async_stop_turbo(self, name: str) -> None:
        room = next(
            (r for r in self.data.get("rooms", []) if (r.get("name") or "?") == name), None
        )
        await self._stop_turbo(name, (room or {}).get("cool"))
        await self.async_apply()

    async def _stop_turbo(self, name: str, cool: str | None) -> None:
        """Gasimy klimatyzację i oddajemy pokój harmonogramowi."""
        self._turbo.pop(name, None)
        self._applied.pop(name, None)
        self._off_block.pop(name, None)
        if not cool:
            return
        state = self.hass.states.get(cool)
        if state is not None and state.state not in ("off", "unavailable", "unknown"):
            _LOGGER.debug("Klimat: turbo w %s zakończone, gaszę %s", name, cool)
            await self.hass.services.async_call(
                "climate", "set_hvac_mode",
                {"entity_id": cool, "hvac_mode": "off"},
                blocking=False,
            )

    async def _run_turbo(self, room: dict, name: str) -> bool:
        """True, jeśli turbo dalej trwa i pokój został obsłużony."""
        info = self._turbo.get(name) or {}
        heat, cool = room.get("heat"), room.get("cool")
        try:
            goal = float(info.get("temp"))
        except (TypeError, ValueError):
            goal = None

        started = info.get("started")
        minutes = (dt_util.utcnow() - started).total_seconds() / 60 if started else 0
        measured = self.room_temp(room)

        # cel osiągnięty albo bezpiecznik czasowy — koniec zabawy
        if goal is None or not cool:
            await self._stop_turbo(name, cool)
            return False
        # Klimatyzacja oddaje ciepło jeszcze po zgaszeniu, więc gasimy ją
        # kawałek przed celem — inaczej pokój zawsze przestrzeliwuje.
        if measured is not None and measured >= goal - TURBO_STOP_MARGIN:
            _LOGGER.debug(
                "Klimat: turbo w %s — %.1f°C przy celu %.1f°C, gaszę AC",
                name, measured, goal,
            )
            await self._stop_turbo(name, cool)
            return False
        if minutes >= TURBO_MAX_MIN:
            _LOGGER.warning(
                "Klimat: turbo w %s przerwane po %d min — cel %.1f°C nieosiągnięty",
                name, TURBO_MAX_MIN, goal,
            )
            await self._stop_turbo(name, cool)
            return False

        # grzejnik: ta sama temperatura; zawór i tak otworzy się do oporu,
        # a po turbo nie zostaje rozkręcony na maksa
        if heat:
            state = self.hass.states.get(heat)
            if state is not None and state.state not in ("unavailable", "unknown"):
                if state.state == "off":
                    mode = self.wake_mode({"heat": heat}, state)
                    if mode:
                        await self.hass.services.async_call(
                            "climate", "set_hvac_mode",
                            {"entity_id": heat, "hvac_mode": mode}, blocking=False,
                        )
                await self._set_temp_if_needed(heat, state, goal)

        # Klimatyzacja: grzanie, najmocniejszy bieg i nastawa ponad cel.
        # Przy samej nastawie sprężarka zwalnia, a turbo ma dogrzać szybko.
        state = self.hass.states.get(cool)
        if state is not None and state.state not in ("unavailable", "unknown"):
            if state.state != "heat":
                await self.hass.services.async_call(
                    "climate", "set_hvac_mode",
                    {"entity_id": cool, "hvac_mode": "heat"}, blocking=False,
                )
            limit = state.attributes.get("max_temp")
            push = goal + TURBO_OVERSHOOT
            try:
                if limit is not None:
                    push = min(push, float(limit))
            except (TypeError, ValueError):
                pass
            await self._set_temp_if_needed(cool, state, push)

            if TURBO_FAN_MAX and not info.get("fan"):
                fan = self._fan_max(state)
                if fan:
                    info["fan"] = fan
                    _LOGGER.debug("Klimat: turbo w %s — wentylator na %s", name, fan)
                    await self.hass.services.async_call(
                        "climate", "set_fan_mode",
                        {"entity_id": cool, "fan_mode": fan}, blocking=False,
                    )

        self.reasons[name] = f"turbo:{goal:.1f}"
        self._applied.pop(name, None)
        return True

    @staticmethod
    def _fan_max(state) -> str | None:
        """Najmocniejszy bieg wentylatora, jaki ta klimatyzacja oferuje."""
        modes = [str(m) for m in (state.attributes.get("fan_modes") or [])]
        if not modes:
            return None
        strong = ("turbo", "max", "highest", "strong", "powerful", "high", "5", "4")
        for word in strong:
            for mode in modes:
                if word in mode.lower():
                    return mode
        weak = ("auto", "quiet", "silent", "low", "mute", "eco", "sleep")
        usable = [m for m in modes if not any(w in m.lower() for w in weak)]
        return usable[-1] if usable else None

    async def _set_temp_if_needed(self, entity: str, state, temp: float) -> None:
        current = state.attributes.get("temperature")
        if current is not None and abs(float(current) - temp) < 0.05:
            return
        await self.hass.services.async_call(
            "climate", "set_temperature",
            {"entity_id": entity, "temperature": temp}, blocking=False,
        )

    def _until_label(self, name: str, prefix: str) -> str:
        """Do kiedy obowiązuje ręczne ustawienie — karta pokazuje to na kafelku."""
        until = self._next_change.get(name)
        if until is not None and until < 24:
            h, m = int(until), int(round((until - int(until)) * 60))
            if m == 60:
                h, m = h + 1, 0
            if h < 24:
                return f"{prefix}:{h:02d}:{m:02d}"
        return f"{prefix}:midnight"

    async def async_resume(self, name: str) -> None:
        """Anuluje ręczne nadpisanie w pokoju i oddaje stery harmonogramowi."""
        self._applied.pop(name, None)
        self._off_block.pop(name, None)
        self._manual.pop(name, None)
        self._cycle.pop(name, None)
        if name in self._turbo:
            room = next(
                (r for r in self.data.get("rooms", []) if (r.get("name") or "?") == name), None
            )
            await self._stop_turbo(name, (room or {}).get("cool"))
        await self.async_apply()

    async def _run_valve(self, room: dict, name: str) -> None:
        """Głowica jako zwykły zawór: termostatem jest Klimat, nie głowica.

        Czujnik w głowicy siedzi tuż nad grzejnikiem i pokazuje jego ciepło,
        a nie temperaturę pokoju — dlatego zawór potrafi się zamknąć, gdy
        w pokoju jest zimno. Tutaj głowica dostaje tylko dwie wartości:
        otwórz albo zamknij, a decyzję podejmuje ścienny czujnik.
        """
        heat = room["heat"]
        state = self.hass.states.get(heat)
        if state is None or state.state in ("unavailable", "unknown"):
            return

        temp, reason, block_key = self.desired_for_room(room)
        measured = self.room_temp(room)
        if measured is None:
            self.reasons[name] = "no_sensor"
            return
        if temp is None:
            return

        # ręczne wyłączenie głowicy respektujemy tak samo jak wszędzie indziej
        if state.state == "off":
            wake = self.data.get("rules", {}).get("wake_devices", {}).get("enabled", True)
            off_since = self._off_block.setdefault(name, block_key)
            if not wake or reason != "schedule" or off_since == block_key:
                self.reasons[name] = (
                    "off_manual" if not wake or reason != "schedule"
                    else self._until_label(name, "off")
                )
                self.valve.pop(name, None)
                return
            mode = self.wake_mode(room, state)
            if mode:
                self._off_block.pop(name, None)
                await self.hass.services.async_call(
                    "climate", "set_hvac_mode",
                    {"entity_id": heat, "hvac_mode": mode}, blocking=False,
                )
        else:
            self._off_block.pop(name, None)

        # histereza, żeby zawór nie chodził w kółko przy samej nastawie
        was_open = self.valve.get(name, False)
        if measured <= temp - VALVE_HYST:
            want_open = True
        elif measured >= temp + VALVE_HYST:
            want_open = False
        else:
            want_open = was_open

        self.valve[name] = want_open
        self.reasons[name] = reason
        self.targets[name] = temp
        self._check_valve_gap(name, room, state, measured)

        wanted = VALVE_OPEN_TEMP if want_open else VALVE_CLOSE_TEMP
        await self._set_temp_if_needed(heat, state, self._clamp(state, wanted))

    @staticmethod
    def _clamp(state, temp: float) -> float:
        """Nastawa przycięta do zakresu, jaki zgłasza urządzenie."""
        for key, pick in (("min_temp", max), ("max_temp", min)):
            try:
                limit = state.attributes.get(key)
                if limit is not None:
                    temp = pick(temp, float(limit))
            except (TypeError, ValueError):
                pass
        return temp

    def _check_valve_gap(self, name: str, room: dict, state, measured: float) -> None:
        """Mówi wprost, że głowica mierzy co innego niż czujnik w pokoju."""
        try:
            own = float(state.attributes.get("current_temperature"))
        except (TypeError, ValueError):
            return
        gap = own - measured
        if abs(gap) >= SENSOR_GAP_WARN:
            self.health[name] = f"sensor_gap:{gap:+.1f}"
            _LOGGER.warning(
                "Klimat: %s — głowica pokazuje %.1f°C, czujnik w pokoju %.1f°C",
                name, own, measured,
            )
        elif (self.health.get(name) or "").startswith("sensor_gap:"):
            self.health.pop(name, None)

    async def _handle_conflict(self, room: dict, name: str, block_key: str) -> None:
        """Pilnuje, żeby grzejnik i klimatyzacja nie walczyły — ale z wyjątkiem.

        Klimat sam nigdy nie włącza urządzenia pobocznego, więc jeśli ono
        pracuje, zrobił to człowiek. Gaszenie mu tego pod ręką jest wredne,
        więc zostawiamy je do końca bloku harmonogramu, a przez pierwszą
        godzinę w każdym razie. Kafelek pokazuje przez ten czas, co robi.
        """
        other = self.other_entity(room)
        self.ac_info.pop(name, None)
        if not other:
            self._ac_manual.pop(name, None)
            return

        state = self.hass.states.get(other)
        if state is None or state.state in ("off", "unavailable", "unknown"):
            self._ac_manual.pop(name, None)
            return

        now = dt_util.utcnow()
        rec = self._ac_manual.get(name)
        if rec is None:
            rec = {
                "block": block_key,
                "until": now + timedelta(minutes=MANUAL_AC_MIN_MIN),
            }
            self._ac_manual[name] = rec
            _LOGGER.debug("Klimat: %s włączone ręcznie w %s — zostawiam", other, name)

        if rec["block"] == block_key or now < rec["until"]:
            self.ac_info[name] = {
                "entity": other,
                "mode": state.state,
                "action": state.attributes.get("hvac_action"),
                "temp": state.attributes.get("temperature"),
            }
            return

        _LOGGER.debug("Klimat: wyłączam %s (konflikt w %s)", other, name)
        self._ac_manual.pop(name, None)
        await self.hass.services.async_call(
            "climate", "set_hvac_mode",
            {"entity_id": other, "hvac_mode": "off"},
            blocking=False,
        )

    def _check_stall(self, name: str, room: dict, target: float, state) -> None:
        """Mówi wprost, że pokój ma grzać, a temperatura nie drgnęła.

        To odpowiedź na "panel pisze grzanie, a kaloryfer zimny": zamiast
        zgadywać po zadanej temperaturze, patrzymy, czy pokój faktycznie
        się nagrzewa.
        """
        measured = self.room_temp(room)
        if measured is None or self._is_summer() or state.state == "off":
            self._stall.pop(name, None)
            self.health.pop(name, None)
            return
        if target - measured < STALL_MIN_GAP:
            self._stall.pop(name, None)
            self.health.pop(name, None)
            return

        now = dt_util.utcnow()
        rec = self._stall.get(name)
        if rec is None or abs(rec["target"] - target) > 0.05:
            self._stall[name] = {"t": now, "temp": measured, "target": target}
            self.health.pop(name, None)
            return

        if measured - rec["temp"] >= STALL_MIN_RISE:
            self._stall[name] = {"t": now, "temp": measured, "target": target}
            self.health.pop(name, None)
            return

        minutes = (now - rec["t"]).total_seconds() / 60
        if minutes < STALL_MIN_MINUTES:
            return

        self.health[name] = f"stalled:{int(minutes)}"
        _LOGGER.warning(
            "Klimat: %s ma grzać do %.1f°C, ale od %d min stoi na %.1f°C",
            name, target, int(minutes), measured,
        )

    async def async_apply(self) -> None:
        """Przelicza nastawy i od razu odświeża encje — bez czekania na odpytanie."""
        await self._async_apply_inner()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    async def _async_apply_inner(self) -> None:
        if not self.data.get("enabled", True):
            return

        no_conflict = self.data.get("rules", {}).get("no_conflict", {}).get("enabled", True)

        for room in self.data.get("rooms", []):
            name = room.get("name") or "?"

            # podłogówka na przełączniku nie ma termostatu — własna ścieżka
            if self.is_floor(room):
                await self._run_floor(room, name)
                continue

            # głowica jako zawór — też własna ścieżka, bo nastawa nie jest celem
            if self.is_valve(room) and not self._is_summer() and name not in self._turbo:
                if no_conflict:
                    _t, _r, block_key = self.desired_for_room(room)
                    await self._handle_conflict(room, name, block_key)
                else:
                    self.ac_info.pop(name, None)
                await self._run_valve(room, name)
                continue

            target = self.target_entity(room)
            if not target:
                continue

            # Turbo — jedyny moment, w którym grzejnik i klimatyzacja pracują razem.
            if name in self._turbo and await self._run_turbo(room, name):
                continue

            temp, reason, block_key = self.desired_for_room(room)

            # jedno urządzenie na pokój — ale nie gasimy tego, co ktoś przed
            # chwilą włączył własną ręką
            if no_conflict:
                await self._handle_conflict(room, name, block_key)
            else:
                self.ac_info.pop(name, None)

            if temp is None:
                continue

            state = self.hass.states.get(target)
            if state is None or state.state in ("unavailable", "unknown"):
                continue
            # Ręczne wyłączenie obowiązuje do końca bieżącego bloku — tak samo
            # jak ręczna zmiana temperatury. Potem harmonogram budzi urządzenie,
            # żeby zgaszony w lipcu grzejnik nie został zgaszony do listopada.
            if state.state == "off":
                wake = self.data.get("rules", {}).get("wake_devices", {}).get("enabled", True)
                off_since = self._off_block.setdefault(name, block_key)

                # reguły tylko oszczędzają — nigdy nie włączają niczego same
                if not wake or reason != "schedule":
                    self.reasons[name] = "off_manual"
                    continue

                if off_since == block_key:
                    self.reasons[name] = self._until_label(name, "off")
                    continue

                mode = self.wake_mode(room, state)
                if mode is None:
                    self.reasons[name] = "off_manual"
                    continue

                _LOGGER.debug("Klimat: budzę %s (%s) w trybie %s", name, target, mode)
                self._off_block.pop(name, None)
                self._applied.pop(name, None)
                await self.hass.services.async_call(
                    "climate", "set_hvac_mode",
                    {"entity_id": target, "hvac_mode": mode},
                    blocking=False,
                )
            else:
                self._off_block.pop(name, None)

            self._check_stall(name, room, temp, state)

            current = state.attributes.get("temperature")
            prev = self._applied.get(name) or {}
            new_block = prev.get("block") != block_key

            # Ręczna zmiana wygrywa z harmonogramem aż do następnego bloku.
            # Reguły (otwarte okno, nikogo w domu) mają pierwszeństwo zawsze.
            if (
                not new_block
                and reason == "schedule"
                and prev.get("sent") is not None
                and current is not None
                and abs(float(current) - float(prev["sent"])) > 0.05
            ):
                # powody zwracamy jako klucze — tłumaczy je karta, zgodnie
                # z językiem ustawionym w Home Assistancie
                self.reasons[name] = self._until_label(name, "manual")
                continue

            self.reasons[name] = reason
            self.targets[name] = temp

            if current is not None and abs(float(current) - temp) < 0.05:
                self._applied[name] = {"block": block_key, "sent": temp}
                continue

            _LOGGER.debug("Klimat: %s (%s) -> %.1f°C [%s]", name, target, temp, reason)
            self._applied[name] = {"block": block_key, "sent": temp}
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": target, "temperature": temp},
                blocking=False,
            )


def _with_defaults(data: dict[str, Any]) -> dict[str, Any]:
    out = {
        "enabled": True,
        "season_entity": None,
        "levels": None,
        "rooms": [],
        "rules": {},
    }
    out.update(data or {})
    if not out.get("levels"):
        out["levels"] = [dict(l) for l in DEFAULT_DATA["levels"]]
    rules = dict(DEFAULT_DATA["rules"])
    for key, default in rules.items():
        merged = dict(default)
        merged.update((out.get("rules") or {}).get(key, {}))
        rules[key] = merged
    out["rules"] = rules
    return out


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await async_setup_card(hass, VERSION)

    data = KlimatData(hass)
    await data.async_load()
    data.start()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["data"] = data

    if not hass.data[DOMAIN].get("ws_registered"):
        websocket_api.async_register_command(hass, ws_get_config)
        websocket_api.async_register_command(hass, ws_set_config)
        websocket_api.async_register_command(hass, ws_apply_now)
        websocket_api.async_register_command(hass, ws_resume_room)
        websocket_api.async_register_command(hass, ws_turbo_start)
        websocket_api.async_register_command(hass, ws_turbo_stop)
        websocket_api.async_register_command(hass, ws_set_target)
        hass.data[DOMAIN]["ws_registered"] = True

    if not hass.data[DOMAIN].get("services_registered"):
        _register_services(hass)
        hass.data[DOMAIN]["services_registered"] = True

    await data.async_apply()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    store: KlimatData | None = hass.data.get(DOMAIN, {}).get("data")
    if store:
        store.stop()
    return unloaded


# ---------- WebSocket API ----------


def _store(hass: HomeAssistant) -> KlimatData | None:
    return hass.data.get(DOMAIN, {}).get("data")


@callback
@websocket_api.websocket_command({vol.Required("type"): "klimat/config/get"})
def ws_get_config(hass: HomeAssistant, connection, msg) -> None:
    store = _store(hass)
    if store is None:
        connection.send_result(msg["id"], _with_defaults({}))
        return
    result = dict(store.data)
    result["reasons"] = store.reasons
    result["turbo"] = {k: v.get("temp") for k, v in store._turbo.items()}
    result["targets"] = store.targets
    result["floor"] = store.floor
    result["health"] = store.health
    result["ac_info"] = store.ac_info
    result["valve"] = store.valve
    result["can_turbo"] = [
        (r.get("name") or "?") for r in store.data.get("rooms", []) if store.can_turbo(r)
    ]
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "klimat/config/set", vol.Required("config"): dict}
)
@websocket_api.async_response
async def ws_set_config(hass: HomeAssistant, connection, msg) -> None:
    store = _store(hass)
    if store is None:
        connection.send_error(msg["id"], "not_ready", "Dodatek Klimat nie jest uruchomiony.")
        return
    cfg = dict(msg["config"])
    cfg.pop("reasons", None)
    await store.async_save(cfg)
    connection.send_result(msg["id"], store.data)


@websocket_api.websocket_command(
    {vol.Required("type"): "klimat/room/resume", vol.Required("room"): str}
)
@websocket_api.async_response
async def ws_resume_room(hass: HomeAssistant, connection, msg) -> None:
    """Pokój wraca pod harmonogram, nie czekając na kolejny blok."""
    store = _store(hass)
    if store is None:
        connection.send_error(msg["id"], "not_ready", "Dodatek Klimat nie jest uruchomiony.")
        return
    await store.async_resume(msg["room"])
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "klimat/room/target",
        vol.Required("room"): str,
        vol.Required("temp"): vol.Coerce(float),
    }
)
@websocket_api.async_response
async def ws_set_target(hass: HomeAssistant, connection, msg) -> None:
    """Ręczna temperatura w pokoju bez termostatu (podłogówka)."""
    store = _store(hass)
    if store is None:
        connection.send_error(msg["id"], "not_ready", "Dodatek Klimat nie jest uruchomiony.")
        return
    await store.async_set_target(msg["room"], msg["temp"])
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "klimat/room/turbo",
        vol.Required("room"): str,
        vol.Required("temp"): vol.Coerce(float),
    }
)
@websocket_api.async_response
async def ws_turbo_start(hass: HomeAssistant, connection, msg) -> None:
    """Grzejnik i klimatyzacja grzeją razem do zadanej temperatury."""
    store = _store(hass)
    if store is None:
        connection.send_error(msg["id"], "not_ready", "Dodatek Klimat nie jest uruchomiony.")
        return
    await store.async_start_turbo(msg["room"], msg["temp"])
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {vol.Required("type"): "klimat/room/turbo/stop", vol.Required("room"): str}
)
@websocket_api.async_response
async def ws_turbo_stop(hass: HomeAssistant, connection, msg) -> None:
    store = _store(hass)
    if store is None:
        connection.send_error(msg["id"], "not_ready", "Dodatek Klimat nie jest uruchomiony.")
        return
    await store.async_stop_turbo(msg["room"])
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command({vol.Required("type"): "klimat/apply"})
@websocket_api.async_response
async def ws_apply_now(hass: HomeAssistant, connection, msg) -> None:
    store = _store(hass)
    if store is None:
        connection.send_error(msg["id"], "not_ready", "Dodatek Klimat nie jest uruchomiony.")
        return
    await store.async_apply()
    connection.send_result(msg["id"], {"ok": True})


# ---------- Akcje (usługi) ----------
#
# To samo, co karta robi po websockecie, ale dostępne dla automatyzacji,
# skryptów i komend głosowych Assist.

SERVICE_TURBO = "turbo"
SERVICE_TURBO_STOP = "turbo_stop"
SERVICE_SET_TARGET = "set_target"
SERVICE_NUDGE = "nudge"
SERVICE_RESUME = "resume"
SERVICE_APPLY = "apply"

SCHEMA_ROOM = vol.Schema({vol.Required("room"): cv.string})
SCHEMA_TURBO = vol.Schema(
    {
        vol.Required("room"): cv.string,
        vol.Optional("temperature", default=22.0): vol.Coerce(float),
    }
)
SCHEMA_TARGET = vol.Schema(
    {
        vol.Required("room"): cv.string,
        vol.Required("temperature"): vol.Coerce(float),
    }
)
SCHEMA_NUDGE = vol.Schema(
    {
        vol.Required("room"): cv.string,
        vol.Optional("delta", default=0.5): vol.Coerce(float),
    }
)


def _resolve_room(store: KlimatData, text: str) -> str | None:
    """Znajduje pokój po nazwie, wybaczając wielkość liter i polską odmianę.

    Dzięki temu „salonie" czy „sypialni" z komendy głosowej trafiają
    w pokoje nazwane „Salon" i „Sypialnia".
    """
    names = [(r.get("name") or "?") for r in store.data.get("rooms", [])]
    want = (text or "").strip()
    if not names or not want:
        return None

    for n in names:
        if n == want:
            return n

    low = want.lower()
    for n in names:
        if n.lower() == low:
            return n

    for size in (4, 3):
        stem = low[:size]
        if len(stem) < size:
            continue
        for n in names:
            nl = n.lower()
            if nl.startswith(stem) or low.startswith(nl[:size]):
                return n
    return None


def _need(hass: HomeAssistant, room: str) -> tuple[KlimatData, str]:
    store = _store(hass)
    if store is None:
        raise HomeAssistantError("Dodatek Klimat nie jest uruchomiony.")
    name = _resolve_room(store, room)
    if name is None:
        known = ", ".join((r.get("name") or "?") for r in store.data.get("rooms", []))
        raise HomeAssistantError(
            f"Klimat nie zna pokoju {room}. Znane pokoje: {known or 'brak'}."
        )
    return store, name


def _register_services(hass: HomeAssistant) -> None:
    async def handle_turbo(call) -> None:
        store, name = _need(hass, call.data["room"])
        room = next(
            (r for r in store.data.get("rooms", []) if (r.get("name") or "?") == name), None
        )
        if room is not None and not store.can_turbo(room):
            raise HomeAssistantError(
                f"Pokoj {name} nie ma pary grzejnik plus klimatyzacja grzejaca, "
                "więc turbo tam nie zadziała."
            )
        temp = float(call.data["temperature"])
        _LOGGER.info("Klimat: turbo w %s do %.1f stopnia", name, temp)
        await store.async_start_turbo(name, temp)

    async def handle_turbo_stop(call) -> None:
        store, name = _need(hass, call.data["room"])
        await store.async_stop_turbo(name)

    async def handle_set_target(call) -> None:
        store, name = _need(hass, call.data["room"])
        await store.async_set_target(name, float(call.data["temperature"]))

    async def handle_nudge(call) -> None:
        """Podnosi lub obniża nastawę o zadany krok.

        Panel nie musi znać aktualnej wartości — liczy ją dodatek. Dzięki temu
        szybkie klikanie w plus nie gubi kroków, nawet gdy karta pokazuje
        jeszcze poprzednią liczbę.
        """
        store, name = _need(hass, call.data["room"])
        delta = float(call.data.get("delta", 0.5))
        current = store.targets.get(name)
        if current is None:
            room = next(
                (r for r in store.data.get("rooms", []) if (r.get("name") or "?") == name),
                None,
            )
            if room is not None:
                current, _reason, _block = store.desired_for_room(room)
        if current is None:
            raise HomeAssistantError(f"Klimat nie zna jeszcze nastawy dla pokoju {name}.")
        nowa = round((float(current) + delta) * 2) / 2
        nowa = max(10.0, min(30.0, nowa))
        _LOGGER.info("Klimat: %s %+.1f stopnia -> %.1f", name, delta, nowa)
        await store.async_set_target(name, nowa)

    async def handle_resume(call) -> None:
        store, name = _need(hass, call.data["room"])
        await store.async_resume(name)

    async def handle_apply(_call) -> None:
        store = _store(hass)
        if store is None:
            raise HomeAssistantError("Dodatek Klimat nie jest uruchomiony.")
        await store.async_apply()

    hass.services.async_register(DOMAIN, SERVICE_TURBO, handle_turbo, schema=SCHEMA_TURBO)
    hass.services.async_register(DOMAIN, SERVICE_TURBO_STOP, handle_turbo_stop, schema=SCHEMA_ROOM)
    hass.services.async_register(DOMAIN, SERVICE_SET_TARGET, handle_set_target, schema=SCHEMA_TARGET)
    hass.services.async_register(DOMAIN, SERVICE_NUDGE, handle_nudge, schema=SCHEMA_NUDGE)
    hass.services.async_register(DOMAIN, SERVICE_RESUME, handle_resume, schema=SCHEMA_ROOM)
    hass.services.async_register(DOMAIN, SERVICE_APPLY, handle_apply)

"""Stałe dodatku Klimat."""

DOMAIN = "klimat"
STORAGE_KEY = "klimat.config"
STORAGE_VERSION = 1

# sygnał odświeżenia encji po każdym przeliczeniu nastaw
SIGNAL_UPDATE = "klimat_updated"

# co ile sekund sprawdzamy, czy trzeba zmienić temperaturę
TICK_SECONDS = 60

DEFAULT_LEVELS = [
    {"key": "komfort", "name": "Komfort", "t": 21.5},
    {"key": "eko", "name": "Eko", "t": 19.0},
    {"key": "noc", "name": "Noc", "t": 18.0},
    {"key": "mroz", "name": "Mróz", "t": 16.0},
]

DEFAULT_DATA = {
    "enabled": True,
    "season_entity": None,
    "levels": DEFAULT_LEVELS,
    "rooms": [],
    "rules": {
        # otwarte okno wstrzymuje grzanie w tym pokoju
        "window_open": {"enabled": True, "temp": 16, "delay_min": 2},
        # nikogo w domu — schodzimy do temperatury postojowej
        "away": {"enabled": False, "temp": 17, "persons": []},
        # w jednym pokoju pracuje tylko jedno urządzenie
        "no_conflict": {"enabled": True},
        # harmonogram może włączyć urządzenie wyłączone ręcznie — ale dopiero
        # od następnego bloku, nigdy w trakcie tego, w którym je zgaszono
        "wake_devices": {"enabled": True},
    },
}

# wersja używana do odświeżania adresu karty (omija pamięć podręczną przeglądarki)
VERSION = "1.7.2"

# po tylu minutach turbo gasi się samo, choćby cel był nieosiągalny
TURBO_MAX_MIN = 120
# Klimatyzacja ma bezwładność: wyrzuca ciepło jeszcze po zgaszeniu, a przy
# samej nastawie zaczyna dławić dmuchawę. Dlatego w turbo dostaje nastawę
# wyższą od celu i gaśnie chwilę przed nim.
TURBO_STOP_MARGIN = 0.4    # o ile stopni przed celem gasimy klimatyzację
TURBO_OVERSHOOT = 2.0      # o tyle wyższa nastawa AC, żeby dmuchało pełną mocą
TURBO_FAN_MAX = True       # w turbo ustawiamy najmocniejszy bieg wentylatora

# ---------- ogrzewanie podłogowe ----------
# Podłogówka ma bezwładność liczoną w godzinach, więc nie gonimy temperatury
# włącz/wyłącz, tylko grzejemy porcjami: w każdym cyklu tyle, ile wynika
# z różnicy do celu. Dzięki temu płyta się nie przeładowuje.
FLOOR_CYCLE_MIN = 20       # długość cyklu w minutach
FLOOR_SPAN = 1.5           # przy takiej różnicy grzejemy pełną porcją
FLOOR_MIN_ON_MIN = 3       # krótszych załączeń nie ma sensu robić
FLOOR_DEFAULT_RATE = 0.8   # °C na godzinę, zanim Klimat zmierzy własną wartość
FLOOR_MAX_LEAD_MIN = 180   # najdalsze wyprzedzenie, jakie dopuszczamy
FLOOR_BLIND_DUTY = 0.5     # ile cyklu grzejemy, gdy pokój nie ma czujnika
LEARN_STORAGE_KEY = "klimat.learn"

# ---------- czujnik awarii ----------
# "pokazuje grzanie, a kaloryfer zimny" — po tylu minutach bez wzrostu
# temperatury Klimat mówi wprost, że coś nie działa.
STALL_MIN_MINUTES = 30     # jak długo czekamy, zanim uznamy to za awarię
STALL_MIN_RISE = 0.2       # taki wzrost uznajemy za dowód, że jednak grzeje
STALL_MIN_GAP = 0.4        # poniżej takiej różnicy do celu nic nie sprawdzamy

# ---------- głowica jako zawór ----------
# Głowica ma własny czujnik tuż przy grzejniku, więc mierzy ciepło kaloryfera,
# a nie pokoju — i zamyka zawór, choć w pokoju jest zimno. W tym trybie Klimat
# przestaje jej wierzyć: całą regulację liczy ze ściennego czujnika, a głowicę
# traktuje jak zwykły kurek — zadaje jej skrajne temperatury.
# Celowo skrajne wartości: czujnik w głowicy potrafi pokazać ponad 30°C, bo
# siedzi nad gorącym grzejnikiem, więc niższa nastawa i tak zamknęłaby zawór.
# Jedno i drugie przycinamy do zakresu, jaki zgłasza samo urządzenie.
VALVE_OPEN_TEMP = 35.0     # tyle zadajemy, gdy zawór ma być otwarty
VALVE_CLOSE_TEMP = 4.0     # i tyle, gdy ma być zamknięty
VALVE_HYST = 0.2           # strefa nieczułości, żeby zawór nie klekotał

# Ostrzeżenie, gdy głowica pokazuje zupełnie co innego niż czujnik w pokoju.
SENSOR_GAP_WARN = 2.0

# ---------- ręcznie włączona klimatyzacja ----------
# Jeśli ktoś włączy AC poza Klimatem, nie gasimy go natychmiast.
MANUAL_AC_MIN_MIN = 60     # minimalny czas, przez jaki zostawiamy je w spokoju

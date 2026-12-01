"""Constants for the Airversa Scenta Diffuser integration."""

from __future__ import annotations

DOMAIN = "airversa_diffuser"

# Config / options keys
CONF_ADDRESS = "address"
CONF_NAME = "name"
CONF_KEEPALIVE = "keepalive_seconds"
CONF_BLUETOOTH = "bluetooth_enabled"

DEFAULT_KEEPALIVE = 2.0

# ---------------------------------------------------------------------------
# Airversa Scenta BLE protocol (identical to the original add-on / daemon).
# ---------------------------------------------------------------------------
# GATT characteristic everything is written to / notified from.
CHAR_UUID = "0000fff6-0000-1000-8000-00805f9b34fb"

# Handshake frame contains the fixed PIN 8888.
HANDSHAKE = bytes.fromhex("8f383838384f4b3031")
# Sent periodically to keep the session alive.
KEEPALIVE = bytes.fromhex("e0aa55")

# Commands and their notification acknowledgements.
CMD_ON = bytes.fromhex("2d13")
CMD_OFF = bytes.fromhex("2d12")
ACK_ON = bytes.fromhex("ad13")
ACK_OFF = bytes.fromhex("ad12")

# Connection behaviour.
DEVICE_WAIT_TIMEOUT = 60.0  # seconds to wait for an advertisement before retrying
RECONNECT_DELAY = 5.0  # seconds between reconnect attempts
HANDSHAKE_SETTLE = 0.3  # pause after start_notify before handshake
KEEPALIVE_SETTLE = 0.5  # pause after handshake before first keepalive

# --- Phase E: on-demand BLE + device schedules ---
CONF_KEEP = "keep_connection"  # True = permanent link (old behaviour), default False
CONF_SCHEDULE_WRITE = "schedule_write"  # gate for writing slots 1-5, default False
IDLE_AFTER = 60.0  # s after the last command until disconnect
STATUS_INTERVAL_MIN = 15
STALE_AFTER_H = 2  # entities stay available this long after last contact
CONNECT_BACKOFF = (0.0, 3.0, 8.0)  # 3 attempts
SLOTS = 5
LOCK_WAIT = 20.0  # s waiting for our own running operation (lock)
CONNECT_BUDGET = 40.0  # s for connect + login (separate from the lock wait)
NAME_BYTES = 16  # max UTF-8 bytes of device name / oil name (frame = head + 16 B)
OIL_CUSTOM = "Eigener Name"
# shortcut: no official list exists (airversa.com names no scents, any oil fits); generic, extend freely
OILS = (
    "Lavendel", "Zitrone", "Orange", "Grapefruit", "Bergamotte", "Pfefferminze", "Eukalyptus",
    "Rosmarin", "Teebaum", "Zitronengras", "Zedernholz", "Sandelholz", "Kiefer", "Vanille",
    "Rose", "Jasmin", "Ylang-Ylang", "Meeresbrise",
)
CONFIRM_WAIT = 5.0  # s to wait for the 0x4A push after re-connect
DEFAULT_RANGE = ((8, 0), (20, 0))  # used when "ganztägig" is switched off and no range is known

# --- Phase I: oil estimate (model, not a measurement) ---
OIL_CAPACITY = 400  # mL tank; 0x4B bytes 2-3 report 400
OIL_FALLBACK_CYCLE = (5, 120)  # spray/pause s when a slot reports no custom times
# App calculator (Christian 29.11.): 5 s spray / 120 s pause / 8 h per day = 0.5 mL per day.
# Spray seconds per day = 8 h * 5/125 = 1152 s -> k = 0.5 / 1152 = 0.000434 mL per spray second.
# The app also says 400 mL last 744 days (= 0.538 mL/day, 7 % more than 0.5); it seems to round, we keep 0.5.
OIL_ML_PER_SPRAY_S = 0.5 / (8 * 3600 * 5 / 125)
OIL_TICK_MIN = 15

"""Import test + logic tests for the integration against a stubbed homeassistant/bleak.

Every module is imported (NameError/ImportError at import time), then the async logic is
exercised: cache rollback without push, time budget, pause/resume by content.
Run: python3 test_diffuser.py
"""
import asyncio, importlib, sys, types
from unittest.mock import AsyncMock, MagicMock

import os; PKG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom_components")


class _M(type):
    def __getattr__(cls, n):
        if n.startswith("__"): raise AttributeError(n)
        return MagicMock()


class _D(metaclass=_M):  # generic dummy base class / decorator target
    def __init__(self, *a, **k): pass
    def __init_subclass__(cls, **k): pass
    def __getattr__(self, n): return MagicMock()
    def __class_getitem__(cls, i): return cls


class _Stub(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"): raise AttributeError(name)
        v = type(name, (_D,), {})
        setattr(self, name, v)
        return v


class _Err(Exception): pass


def stub(name, **attrs):
    m = _Stub(name); m.__path__ = []
    m.__dict__.update(attrs); sys.modules[name] = m; return m


class _Finder:
    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in ("homeassistant", "bleak", "bleak_retry_connector", "voluptuous"):
            from importlib.machinery import ModuleSpec
            return ModuleSpec(name, self, is_package=True)
    def create_module(self, spec):
        m = _Stub(spec.name); m.__path__ = []; return m
    def exec_module(self, m): pass

sys.meta_path.insert(0, _Finder())
stub("homeassistant.core", callback=lambda f: f, HomeAssistant=_D, CALLBACK_TYPE=object, ServiceCall=_D)
import enum
stub("homeassistant.const", Platform=enum.Enum("Platform", "BUTTON SWITCH NUMBER SENSOR TIME TEXT SELECT"), CONF_ADDRESS="address")
stub("homeassistant.exceptions", HomeAssistantError=_Err)
stub("bleak.exc", BleakError=type("BleakError", (Exception,), {}))
stub("homeassistant.components.bluetooth")
stub("homeassistant.util.dt")
stub("homeassistant.helpers.storage", Store=_D)
sys.path.insert(0, PKG)

for mod in ("const", "protocol", "diffuser", "entity", "switch", "sensor", "number", "text", "select", "time", "button", "config_flow", "__init__"):
    importlib.import_module("airversa_diffuser" + ("" if mod == "__init__" else "." + mod))
print("imports ok")

from airversa_diffuser.diffuser import AirversaDiffuser
from airversa_diffuser import protocol as p

PUSH = bytes.fromhex("4a01020200" "01" "03" "0a00" "0b00" "2a" "01" "00" "000a" "003c")  # 10:00-11:00 Mo Mi Fr, aktiv


def mk(**kw):
    d = AirversaDiffuser(MagicMock(), "AA:BB:CC:DD:EE:FF", 2.0, keep=False, write_enabled=True)
    d._store = MagicMock(); d._store.async_save = AsyncMock()
    d._client = MagicMock(); d._client.write_gatt_char = AsyncMock()
    d._client.is_connected = True; d._connected = True
    d._async_close = AsyncMock()
    d.hass.loop = asyncio.get_event_loop()
    for n in range(1, 6): d.slots[n] = PUSH[:5] + bytes([n]) + PUSH[6:]
    d._fresh = set(d.slots)
    return d


async def t_nopush():
    d = mk(); old = d.slots[1]
    async def no_open(): d._fresh = set()   # reconnect succeeds, device sends nothing
    d._async_open = no_open
    import airversa_diffuser.diffuser as m; m.CONFIRM_WAIT = 0.5
    try: await d.async_write_slot(1, active=False); raise SystemExit("no error")
    except _Err as e: assert "nicht bestätigt" in str(e), e
    assert d.slots[1] == old, "cache must stay"
    assert d.slot_info(1)["active"]
    d._client.write_gatt_char.assert_awaited()  # frame was sent once


async def t_confirm():
    d = mk()
    async def open_ok():
        d._fresh = set()
        exp = p.local_copy(d.slots[1], p.build_write(d.slots[1], False, active=False))
        d._on_notify(None, bytearray(exp))
    d._async_open = open_ok
    await d.async_write_slot(1, active=False)
    assert not d.slot_info(1)["active"]


async def t_budget():
    d = mk(); d._client = None; d._connected = False
    async def hang(): await asyncio.sleep(60)
    d._ensure_connected = hang
    t = asyncio.get_event_loop().time()
    try:
        async with d._session("x", connect_budget=0.3): raise SystemExit("body ran")
    except _Err as e: assert "Verbindung fehlgeschlagen" in str(e), e
    assert asyncio.get_event_loop().time() - t < 2 and not d._lock.locked()


async def t_errors():
    d = mk(); d._client = None; d._connected = False
    # (1) own operation still running -> lock message with name
    await d._lock.acquire(); d._busy = "Zeitplan 2 löschen"
    try:
        async with d._session("y", lock_wait=0.2): raise SystemExit("body ran")
    except _Err as e: assert "Eigener Vorgang läuft noch (Zeitplan 2 löschen)" in str(e), e
    d._lock.release()
    import airversa_diffuser.diffuser as m
    m.CONNECT_BACKOFF = (0.0, 0.0)
    async def bad(): raise RuntimeError("kaputt")
    d._async_open = bad; d._async_close = AsyncMock()
    # (2) advertised + all connects fail -> reason + app hint
    m.bluetooth.async_ble_device_from_address = lambda *a, **k: object()
    try: await d._ensure_connected(); raise SystemExit("no error")
    except _Err as e: assert "Verbindung fehlgeschlagen: kaputt" in str(e) and "App vermutlich verbunden" in str(e), e
    # (3) not advertised -> no app hint
    m.bluetooth.async_ble_device_from_address = lambda *a, **k: None
    try: await d._ensure_connected(); raise SystemExit("no error")
    except _Err as e: assert "Verbindung fehlgeschlagen: kaputt" in str(e) and "App" not in str(e), e


async def t_status_silent():
    d = mk()
    async def busy(): raise _Err("belegt")
    d._ensure_connected = busy
    await d.async_status_check()            # silent
    try: await d.async_status_check(raise_err=True); raise SystemExit("no error")
    except _Err: pass
    assert not d._lock.locked()


async def t_pause_resume():
    d = mk()
    d.slots[2] = d.slots[2][:6] + b"\x01" + d.slots[2][7:]      # slot 2 inactive
    writes = []
    async def fake(changes, gate=True, action=""):
        ch = changes(d) if callable(changes) else changes
        if callable(changes): d.paused = d.paused  # plan may set the merker
        for n, c in ch.items():
            writes.append((n, c["active"])); f = bytearray(d.slots[n]); f[6] = (f[6] | 2) if c["active"] else (f[6] & ~2); d.slots[n] = bytes(f)
    d.async_write_slots = fake
    await d.async_pause_schedules()
    assert d.paused == ["10:00-11:00/Mo Mi Fr"] * 4 and [w[0] for w in writes] == [1, 3, 4, 5], (d.paused, writes)
    await d.async_pause_schedules(); assert len(writes) == 4   # idempotent
    # app inserted a new slot on top: contents shift by one index, slot 1 gets other content
    old = dict(d.slots)
    other = bytearray(PUSH); other[7:9] = bytes([6, 0]); other[6] = 3
    d.slots = {1: bytes(other) , 2: old[1][:5] + b"\x02" + old[1][6:], 3: old[3][:5] + b"\x03" + old[3][6:],
               4: old[4][:5] + b"\x04" + old[4][6:], 5: old[5][:5] + b"\x05" + old[5][6:]}
    writes.clear()
    await d.async_resume_schedules()
    assert sorted(w[0] for w in writes) == [2, 3, 4, 5] and all(w[1] for w in writes), writes   # 3 of 4 fit; 4th dropped
    assert d.paused is None


def flags(raw): return raw[6]


async def t_delete_create():
    d = mk(); d._async_close = AsyncMock()
    seen = {}
    async def open_ok():
        d._fresh = set()
        for n, fr in seen.items(): d._on_notify(None, bytearray(p.local_copy(d.slots[n], fr)))
    d._async_open = open_ok
    async def spy(fr):
        seen[fr[5]] = fr
    d._write = spy
    import airversa_diffuser.diffuser as m; m.CONFIRM_WAIT = 0.5
    await d.async_delete_slot(2)
    assert flags(d.slots[2]) == 0x04 - 4, flags(d.slots[2])   # was 0x03 (belegt+aktiv) -> 0
    d.slots[3] = d.slots[3][:6] + b"\x07" + d.slots[3][7:]
    d._fresh = set(d.slots); await d.async_delete_slot(3); assert flags(d.slots[3]) == 0x04     # fan bit stays, 0x01/0x02 gone
    assert not d.slot_info(3)["occupied"]
    # create: occupied, inactive, all-day, daily, slot-1 times (10 s / 60 s)
    d.slots[1] = d.slots[1][:14] + bytes.fromhex("000f0014")         # slot 1: 15/20
    d._fresh = set(d.slots); await d.async_create_slot(2)
    s = d.slot_info(2)
    assert s["flags"] == 1 and p.is_allday(s) and s["days"] == 0x7F and (s["on"], s["off"]) == (15, 20) and s["work_mode"] == 1, s
    try: await d.async_create_slot(1); raise SystemExit("no error")
    except _Err as e: assert "belegt" in str(e)
    d.write_enabled = False
    try: await d.async_delete_slot(1); raise SystemExit("gate")
    except _Err as e: assert "gesperrt" in str(e)


async def t_unavailable():
    from airversa_diffuser.entity import AirversaSlotEntity
    d = mk(); d._fresh = set(d.slots)
    d.last_contact = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    import airversa_diffuser.diffuser as m
    m.dt_util.utcnow = lambda: d.last_contact
    e = AirversaSlotEntity(d, 1, "x", "y")
    assert e.available
    d.slots[1] = d.slots[1][:6] + b"\x02" + d.slots[1][7:]            # bit 0x01 gone -> free
    assert not e.available
    from airversa_diffuser.button import AirversaSlotButton
    b_create, b_del = AirversaSlotButton(d, 1, "create"), AirversaSlotButton(d, 1, "delete")
    assert b_create.available and not b_del.available


async def t_bulk():
    d = mk(); d._async_close = AsyncMock()
    opens = []
    sent = []
    async def open_ok():
        opens.append(1); d._fresh = set()
        for n in (1, 2, 3):
            d._on_notify(None, bytearray(p.local_copy(d.slots[n], p.build_write(d.slots[n], False, active=False))))
    d._async_open = open_ok
    async def spy(fr): sent.append(fr[5])
    d._write = spy
    import airversa_diffuser.diffuser as m; m.CONFIRM_WAIT = 0.5
    await d.async_write_slots({1: {"active": False}, 2: {"active": False}, 3: {"active": False}})
    assert sent == [1, 2, 3] and len(opens) == 1, (sent, opens)         # ONE confirming reconnect
    assert d.last_op["ergebnis"] == "ok"
    # nothing half-written: slot 4 not fresh -> abort before the first frame
    sent.clear(); d._fresh.discard(4); d.slots.pop(4); m.AirversaDiffuser._await_quiet = AsyncMock()
    try: await d.async_write_slots({1: {"active": True}, 4: {"active": True}}); raise SystemExit("no error")
    except _Err: pass
    assert sent == [] and d.last_op["ergebnis"].startswith("Fehler"), d.last_op


async def t_names():
    assert len(p.encode_name("Lavendel")) == 16 and p.encode_name("Lavendel").startswith(b"Lavendel\0")
    assert p.encode_name("ä" * 10) == ("ä" * 8).encode()                 # 16 B exactly
    assert p.encode_name("a" + "ä" * 8) == ("a" + "ä" * 7).encode().ljust(16, b"\0")  # cut before split char
    assert p.decode_name(b"Hallo\0\0\0") == "Hallo"
    d = mk(); d._async_close = AsyncMock()
    live = bytes.fromhex("42 53 50 32 41 4e 41 5f 37 46 30 30 30 31 33 43")  # live push 29.11.
    d._set_name(live); d._fresh.add(0x42)
    assert d.device_name == "SP2ANA_7F00013C"
    d._set_oil(b"\x48" + "Meeresbrise".encode().ljust(16, b"\0")); assert d.oil_name == "Meeresbrise"
    assert "Meeresbrise" in __import__("airversa_diffuser.const", fromlist=["x"]).OILS
    sent = []
    async def spy(fr): sent.append(fr)
    d._write = spy
    async def open_ok():
        d._fresh = set(); d._on_notify(None, bytearray(b"\x42" + p.encode_name("Wohnzimmer")))
    d._async_open = open_ok
    import airversa_diffuser.diffuser as m; m.CONFIRM_WAIT = 0.5
    await d.async_set_device_name("Wohnzimmer")
    assert sent[0] == b"\x22" + p.encode_name("Wohnzimmer") and len(sent[0]) == 17 and d.device_name == "Wohnzimmer"
    # oil write: frame, success via push
    async def open_oil():
        d._fresh = set(); d._on_notify(None, bytearray(b"\x48" + p.encode_name("Lavendel")))
    d._async_open = open_oil; sent.clear()
    await d.async_set_oil_name("Lavendel")
    assert sent[0] == b"\x28" + p.encode_name("Lavendel") and d.oil_name == "Lavendel"
    # no push, but ack 0xA8 -> success, cache takes the written value; without ack -> error
    async def open_none(): d._fresh = set()
    d._async_open = open_none
    async def spy_ack(fr): sent.append(fr); d._on_notify(None, bytearray(b"\xa8"))
    d._write = spy_ack
    await d.async_set_oil_name("Rose"); assert d.oil_name == "Rose"
    d._write = spy
    try: await d.async_set_oil_name("Jasmin"); raise SystemExit("no error")
    except _Err: pass
    assert d.oil_name == "Rose"
    # 0x4B: 4b 00 01 90 01 90 -> 400 / 400 (unconfirmed reading); 0x50 only logged
    d._on_notify(None, bytearray.fromhex("4b0001900190")); assert (d.oil_total, d.oil_rest) == (400, 400)
    d._on_notify(None, bytearray.fromhex("5001 00a8 0000 0190".replace(" ", "")))
    # oil: select list + extra option
    from airversa_diffuser.select import AirversaOilSelect
    d._set_oil(b"\x48" + p.encode_name("Mein Duft"))
    d.last_contact = None
    o = AirversaOilSelect(d)
    assert o.options[-2:] == ["Mein Duft", "Eigener Name"] and o.current_option == "Mein Duft"
    d._set_oil(b"\x48" + p.encode_name("Lavendel"))
    assert "Mein Duft" not in o.options and o.current_option == "Lavendel"


def t_summary():
    s = p.parse_slot(PUSH[:14] + bytes.fromhex("000a0064"))
    assert p.slot_summary(s) == "Mo Mi Fr 10–11 Uhr, 10/100 s", p.slot_summary(s)
    assert p.slot_summary(p.parse_slot(PUSH[:6] + b"\x00" + PUSH[7:])) == "frei"


async def t_oil():
    from datetime import datetime, timedelta
    d = mk()
    day = bytes.fromhex("4a01020200" "01" "03" "0800" "1000" "7f" "01" "00" "0005" "0078")
    for n in range(1, 6): d.slots[n] = day[:5] + bytes([n]) + day[6:] if n == 1 else day[:5] + bytes([n]) + day[6:7].replace(b"\x03", b"\x01") + day[7:]
    t = [datetime(2026, 11, 30, 0, 0)]; d._clock = lambda: t[0]
    d._is_on = True; d.oil_total = 400
    d.oil_advance(); assert d.oil_est is None and d.oil_level == (None, None), "unknown until the device reports a refill"
    # real 0x43 frame (live 29.11.): refill 2026-11-29 13:52 UTC, 400 mL, rest raw 4000, label "2 OG"
    FILL = "43 32204f47 0009 6b0c2e00 0190 000fa0".replace(" ", "")
    d._on_notify(None, bytearray.fromhex("43"))  # bare 0x43 (before the refill) is harmless
    assert d.fill is None and d.fill_anchor is None
    d._clock = lambda: datetime(2026, 11, 29, 14, 52)  # = 13:52 UTC (HA tz stubbed as UTC+1 below)
    import airversa_diffuser.diffuser as dm; dm.dt_util.as_local = lambda x: x + timedelta(hours=1)
    d._on_notify(None, bytearray.fromhex(FILL))
    assert d.fill["label"] == "2 OG" and d.fill["amount"] == 400 and d.fill["rest"] == 4000
    assert d.oil_est == 400 and d.oil_level == (400, "modell"), d.oil_level   # device rest unchanged -> model
    assert d._oil_ts == datetime(2026, 11, 29, 14, 52)
    t[0] = datetime(2026, 11, 30, 14, 52); d._clock = lambda: t[0]; d.oil_advance()  # 24 h later, device still 4000
    assert abs(400 - d.oil_est - 0.5) < 0.025 and d.oil_level[1] == "modell", d.oil_level
    assert abs(d.oil_per_day - 0.5) < 0.025 and abs(d.oil_level[0] / d.oil_per_day - 799) < 5
    same = d.oil_est; d._on_notify(None, bytearray.fromhex(FILL)); assert d.oil_est == same, "same record: no model restart"
    # device starts counting down (rest 3990 = 399.0 mL) -> device value wins
    d._on_notify(None, bytearray.fromhex(FILL[:-6] + "000f96")); assert d.oil_level == (399.0, "geraet"), d.oil_level
    # implausible device value (above tank) -> back to the model
    d._on_notify(None, bytearray.fromhex(FILL[:-6] + "00ffff")); assert d.oil_level[1] == "modell"
    # new refill in the app (new time) restarts the model from the device values
    d._on_notify(None, bytearray.fromhex("43 32204f47 0009 6b0e0000 00c8 0007d0".replace(" ", "")))
    assert d.fill_anchor["amount"] == 200 and d.oil_est == 200 and d.oil_level == (200, "modell")
    d._on_notify(None, bytearray.fromhex(FILL)); d._clock = lambda: t[0]  # back to the 400 mL record for the rest of the test
    d.oil_est = 400.0; d._oil_ts = t[0]
    # main switch off: no consumption
    e = d.oil_est; d._is_on = False; t[0] += timedelta(days=3); d.oil_advance(); assert d.oil_est == e
    # paused (merker): no consumption
    d._is_on = True; d.paused = ["x"]; t[0] += timedelta(days=3); d.oil_advance(); assert d.oil_est == e
    d.paused = None
    # the push books the time up to now with the old state
    t[0] += timedelta(days=1); d._on_notify(None, bytearray(d.slots[1])); assert d.oil_est < e
    # 0x4E counter: u32 from bytes 1-4
    d._on_notify(None, bytearray.fromhex("4e00000 1e1".replace(" ", ""))); assert d.op_counter == 481
    # counter anchor: refill restarts the anchor, first 0x4E value after it becomes the anchor
    from airversa_diffuser.const import OIL_ML_PER_SPRAY_S as K
    d._on_notify(None, bytearray.fromhex("43 32204f47 0009 6b0e0000 00c8 0007d0".replace(" ", "")))
    assert d.counter_anchor is None and d.oil_level[1] != "zaehler"   # stale counter must not be used
    d._on_notify(None, bytearray.fromhex("4e00000240")); assert d.counter_anchor == 576 and d.oil_level == (200, "zaehler")
    d._on_notify(None, bytearray.fromhex("4e00000240".replace("0240", "02a4"))); assert d.counter_anchor == 576  # 0x2a4=676
    assert abs(d.oil_level[0] - (200 - 100 * K)) < 1e-9 and d.oil_level[1] == "zaehler"
    # counter reset (value < anchor): re-anchor
    d._on_notify(None, bytearray.fromhex("4e0000000a")); assert d.counter_anchor == 10 and d.oil_level == (200, "zaehler")
    d._on_notify(None, bytearray.fromhex("4e00000240")); assert d.counter_anchor == 10
    # no counter value yet -> model
    d5 = mk(); d5.fill_anchor = {"time": "x", "amount": 400, "rest": 4000}; d5.oil_est = 399.0
    assert d5.oil_level == (399.0, "modell")
    d._on_notify(None, bytearray.fromhex(FILL)); assert d.counter_anchor is None  # back to the 400 mL record
    d._on_notify(None, bytearray.fromhex("4e00000240")); assert d.counter_anchor == 576
    d._on_notify(None, bytearray.fromhex("4e000004c5")); assert d.op_counter == 1221
    assert abs(d.oil_level[0] - (400 - 645 * K)) < 1e-9
    d.oil_est = 400.0 - 0.1; d._oil_ts = t[0]  # model state as before this block
    # persistence: data -> new instance
    saved = d._data(); d2 = mk(); d2._store.async_load = AsyncMock(return_value=saved); await d2._async_load()
    assert d2.oil_est == d.oil_est and d2._oil_ts == d._oil_ts and d2.fill == d.fill and d2.fill_anchor == d.fill_anchor and d2.op_counter == 1221 and d2.counter_anchor == 576 and d2.oil_level == d.oil_level
    # migration: store from before this change (no key) with the 29.11. refill gets anchor 576
    old = dict(saved); del old["counter_anchor"]; old["fill_anchor"] = {"time": "2026-11-29T13:52:00+00:00", "amount": 400, "rest": 4000}
    d4 = mk(); d4._store.async_load = AsyncMock(return_value=old); await d4._async_load(); assert d4.counter_anchor == 576
    # restart gap is integrated on the next advance
    d2._clock = lambda: t[0] + timedelta(days=2); before = d2.oil_est; d2.oil_advance()
    assert abs(before - d2.oil_est - 1.0) < 0.05, before - d2.oil_est
    # ganztägig on keeps the current start (10:00 -> 10:00), no schedule -> 00:00
    d3 = mk(); d3.slots[1] = d3.slots[1][:7] + bytes([10, 0, 11, 0]) + d3.slots[1][11:]
    sent = []
    async def fake(n, **ch): sent.append((n, ch))
    d3.async_write_slot = fake
    await d3.async_set_allday(1, True); assert sent[-1] == (1, {"start": (10, 0), "end": (10, 0)}), sent
    del d3.slots[2]; await d3.async_set_allday(2, True); assert sent[-1] == (2, {"start": (0, 0), "end": (0, 0)})


async def main():
    t_summary(); print("t_summary ok")
    for f in (t_nopush, t_confirm, t_budget, t_errors, t_status_silent, t_pause_resume, t_delete_create, t_unavailable, t_bulk, t_names, t_oil):
        await f(); print(f.__name__, "ok")

asyncio.run(main())
print("ALL OK")

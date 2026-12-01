import importlib.util
spec = importlib.util.spec_from_file_location("protocol", __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)), "..", "custom_components", "airversa_diffuser", "protocol.py"))
p = importlib.util.module_from_spec(spec); spec.loader.exec_module(p)

# Synthetic 4A for "Schedule 1: 00:00-23:59, all days, 10 s / 1 min" built from protocol doc sect. 4
# (the btsnoop capture holds no ATT data, so this is NOT a captured frame).
push = bytes.fromhex("4a01020200" "01" "03" "0000" "173b" "7f" "01" "00" "000a" "003c")
s = p.parse_slot(push)
assert s["slot"] == 1 and s["occupied"] and s["active"] and not s["fan"], s
assert s["start"] == (0, 0) and s["end"] == (23, 59) and s["days"] == 0x7F
assert (s["on"], s["off"]) == (10, 60)
assert p.days_to_text(0x7F) == "täglich"
assert p.parse_slot(push[:13]) is None and p.parse_slot(b"\x4d" + push[1:]) is None

# no-op RMW changes only the layout bytes 0/3/4
w = p.build_write(push, fan_total=False)
assert w[0] == 0x2A and w[3] == 0x01 and w[4] == 0 and w[5:] == push[5:] and len(w) == 18
# single-field changes touch only that field
w = p.build_write(push, True, on=15, off=15)
assert w[3] == 0x03 and w[14:18] == bytes.fromhex("000f000f") and w[5:14] == push[5:14]
w = p.build_write(push, False, start=(6, 30))
assert w[7:9] == bytes([6, 30]) and w[9:] == push[9:]
w = p.build_write(push, False, active=False)
assert w[6] == 0x01 and w[7:] == push[7:]
w = p.build_write(push, False, fan=True)
assert w[6] == 0x07
w = p.build_write(push, False, days=p.text_to_days("Mo Mi Fr"))
assert w[11] == 0b00101010, bin(w[11])
# empty slot: activating also sets "belegt"
empty = push[:6] + b"\x00" + push[7:]
assert p.build_write(empty, False, active=True)[6] == 3
# 14-byte device (no custom): times refused
try:
    p.build_write(push[:14], False, on=5); raise SystemExit("no error")
except ValueError: pass
assert len(p.build_write(push[:14], False, fan=True)) == 14
# local copy keeps push layout
lc = p.local_copy(push, p.build_write(push, True, on=20))
assert lc[0] == 0x4A and lc[3:5] == push[3:5] and p.parse_slot(lc)["on"] == 20
# weekday text
for bad in ("", "xx"):
    try: p.text_to_days(bad); raise SystemExit("no error")
    except ValueError: pass
assert p.text_to_days("täglich") == 0x7F and p.days_to_text(0b0000011) == "So Mo"
# --- Phase F ---
# weekday bit0 = Sunday (live 29.11.: Mo/Mi/Fr = 0x2A)
assert p.text_to_days("So") == 1 and p.text_to_days("Mo Mi Fr") == 0x2A and p.days_to_text(0x2A) == "Mo Mi Fr"
# ganztägig = start = end = 00:00
ad = p.parse_slot(p.local_copy(push, p.build_write(push, False, start=(0, 0), end=(0, 0))))
assert p.is_allday(ad) and p.range_text(ad) == "ganztägig" and p.content_key(ad) == "ganztägig/täglich"
assert not p.is_allday(s) and p.range_text(s) == "00:00-23:59"
assert p.content_key(p.parse_slot(p.build_write(push, False, start=(10, 0), end=(11, 0), days=0x2A).replace(b"\x2a", b"\x4a", 1))) == "10:00-11:00/Mo Mi Fr"
print("ALL OK")
# Phase H: name offset 1, write frames symmetric to push
assert p.decode_name(bytes.fromhex("42 53 50 32 41 4e 41 5f 37 46 30 30 30 31 33 43")[1:]) == "SP2ANA_7F00013C"
assert p.decode_name((b"\x48" + b"Meeresbrise".ljust(16, b"\0"))[1:17]) == "Meeresbrise"
assert len(b"\x28" + p.encode_name("Rose")) == 17
print("phaseH protocol ok")

# --- Phase I ---
from datetime import datetime
# ganztägig = start == end, any time (live 29.11.: slot 1 10:00-10:00)
live = p.parse_slot(bytes.fromhex("4a01020200" "01" "03" "0a00" "0a00" "7f" "01" "00" "000a" "003c"))
assert p.is_allday(live) and p.range_text(live) == "ganztägig" and "ganztägig" in p.slot_summary(live)
assert p.is_allday(p.parse_slot(push[:7] + bytes(4) + push[11:])) and not p.is_allday(s)
w = p.build_write(push, False, start=(10, 0), end=(10, 0))  # "ganztägig an" keeps the start
assert p.is_allday(p.parse_slot(p.local_copy(push, w))) and w[7:11] == bytes([10, 0, 10, 0])
# consumption model: 5 s / 120 s, 08:00-16:00 daily = 0.5 mL per day (+-5 %)
K = 0.5 / (8 * 3600 * 5 / 125)
day = p.parse_slot(bytes.fromhex("4a01020200" "01" "03" "0800" "1000" "7f" "01" "00" "0005" "0078"))
ml = K * p.spray_seconds([day], datetime(2026, 11, 30), datetime(2026, 12, 1))
assert abs(ml - 0.5) < 0.025, ml
# weekdays (Mo only = 0x02), overnight window, inactive slot
mo = p.parse_slot(bytes.fromhex("4a01020200" "01" "03" "0800" "1000" "02" "01" "00" "0005" "0078"))
assert p.spray_seconds([mo], datetime(2026, 11, 30), datetime(2026, 12, 7)) == 8 * 3600 * 5 / 125  # one Monday
night = p.parse_slot(bytes.fromhex("4a01020200" "01" "03" "1600" "0200" "7f" "01" "00" "000a" "000a"))  # 22-02, 50 %
assert p.spray_seconds([night], datetime(2026, 11, 30), datetime(2026, 12, 1)) == (2 + 2) * 3600 / 2  # 00-02 from Sun + 22-24
off = p.parse_slot(bytes.fromhex("4a01020200" "01" "01" "0000" "0000" "7f" "01" "00" "0005" "0078"))
assert p.spray_seconds([off], datetime(2026, 11, 30), datetime(2026, 12, 7)) == 0
assert p.spray_seconds([live], datetime(2026, 11, 30), datetime(2026, 12, 1)) == 86400 * 10 / 70
print("phaseI protocol ok")

# --- Phase I: 0x43 refill record ---
f = p.parse_fill(bytes.fromhex("43" "32204f47" "0009" "6b0c2e00" "0190" "000fa0"))
assert (f["label"], f["unknown"], f["amount"], f["rest"]) == ("2 OG", 9, 400, 4000), f
assert f["time"].isoformat() == "2026-11-29T13:52:00+00:00", f["time"]
longer = p.parse_fill(bytes.fromhex("43") + "Wohnzimmer".encode() + bytes.fromhex("0009" "6b0c2e00" "0190" "000fa0"))
assert longer["label"] == "Wohnzimmer" and longer["rest"] == 4000                      # label length is free
assert p.parse_fill(bytes.fromhex("43" "0009" "6b0c2e00" "0190" "000fa0"))["label"] == ""  # no label
assert p.parse_fill(b"\x43") is None and p.parse_fill(bytes(16)) is None               # bare push / wrong head
assert p.parse_fill(bytes.fromhex("43" "32204f47" "0009" "00000000" "0190" "000fa0")) is None  # time 1970 = implausible
print("phaseI fill ok")

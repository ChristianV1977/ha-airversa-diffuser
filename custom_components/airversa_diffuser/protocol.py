"""Pure frame helpers for schedule slots (no HA imports, unit-testable)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

# bit0 = Sunday, confirmed live 29.11. (Mo/Mi/Fr = 0x2A)
DAYS = ("So", "Mo", "Di", "Mi", "Do", "Fr", "Sa")
ALL_DAYS = 0x7F


def parse_slot(p: bytes) -> dict | None:
    """Parse a 0x4A push (or the normalised local copy) of one slot."""
    if len(p) < 14 or p[0] != 0x4A:
        return None
    d = {
        "aroma": p[1], "slot": p[5], "flags": p[6],
        "occupied": bool(p[6] & 1), "active": bool(p[6] & 2), "fan": bool(p[6] & 4),
        "start": (p[7], p[8]), "end": (p[9], p[10]), "days": p[11],
        "work_mode": p[12], "grade": p[13],
    }
    if len(p) >= 18:
        d["on"] = int.from_bytes(p[14:16], "big")
        d["off"] = int.from_bytes(p[16:18], "big")
    return d


def is_allday(s: dict) -> bool:
    """App convention (live 29.11.): ganztägig = start == end, any time of day (10:00-10:00 is all day too)."""
    return s["start"] == s["end"]


def range_text(s: dict) -> str:
    if is_allday(s):
        return "ganztägig"
    return "%02d:%02d-%02d:%02d" % (*s["start"], *s["end"])


def content_key(s: dict) -> str:
    """Index-independent identity of a slot, e.g. '10:00-11:00/Mo Mi Fr'."""
    return f"{range_text(s)}/{days_to_text(s['days'])}"


def days_to_text(mask: int) -> str:
    if mask & ALL_DAYS == ALL_DAYS:
        return "täglich"
    return " ".join(n for i, n in enumerate(DAYS) if mask & (1 << i)) or "keine"


def text_to_days(text: str) -> int:
    t = text.strip().lower()
    if t in ("täglich", "taeglich", "alle"):
        return ALL_DAYS
    names = {n.lower(): i for i, n in enumerate(DAYS)}
    mask = 0
    for tok in t.replace(",", " ").split():
        if tok not in names:
            raise ValueError(f"unknown weekday {tok!r}")
        mask |= 1 << names[tok]
    if not mask:
        raise ValueError("no weekday given")
    return mask


def build_write(base: bytes, fan_total: bool, **ch) -> bytes:
    """Read-modify-write: copy the pushed slot, change only the given fields.

    ch keys: delete (True), create ((on, off) s), active, fan (bool), start, end ((h, m)), days (mask), on, off (s).
    Returns the 0x2A frame (14 bytes, 18 with custom times).
    """
    if len(base) < 14:
        raise ValueError("base slot too short")
    f = bytearray(base)
    f[0] = 0x2A
    f[3] = (2 if fan_total else 0) | 1  # write layout differs from push byte3
    f[4] = 0x00
    if ch.get("delete"):  # app: only bit 0x01 is cleared; we clear active as well
        f[6] &= ~3
    if ch.get("create"):  # occupied, inactive, all-day, daily, own times (on, off)
        f[6] = 1
        f[7:11] = bytes(4)
        f[11] = ALL_DAYS
        f[12] = 1
        if len(f) >= 18:
            f[14:16], f[16:18] = (int(v).to_bytes(2, "big") for v in ch["create"])
    if "active" in ch:
        f[6] = (f[6] | 3) if ch["active"] else (f[6] & ~2)  # activating also marks occupied
    if "fan" in ch:
        f[6] = (f[6] | 4) if ch["fan"] else (f[6] & ~4)
    if "start" in ch:
        f[7], f[8] = ch["start"]
    if "end" in ch:
        f[9], f[10] = ch["end"]
    if "days" in ch:
        f[11] = ch["days"] & 0x7F
    if "on" in ch or "off" in ch:
        if len(f) < 18:
            raise ValueError("device reports no custom times")
        if "on" in ch:
            f[14:16] = int(ch["on"]).to_bytes(2, "big")
        if "off" in ch:
            f[16:18] = int(ch["off"]).to_bytes(2, "big")
        if f[12] == 0:
            f[12] = 1  # ANA has no grades; app switches 0 -> 1 for own times
    return bytes(f[:18] if len(base) >= 18 else f[:14])


def local_copy(base: bytes, written: bytes) -> bytes:
    """Normalise a written frame back to push layout (head 4A, original bytes 3/4)."""
    return bytes([0x4A]) + written[1:3] + base[3:5] + written[5:]


def slot_summary(s: dict) -> str:
    """Short text, e.g. 'Mo Mi Fr 10-11 Uhr, 10/100 s'."""
    if not s["occupied"]:
        return "frei"
    if is_allday(s):
        r = "ganztägig"
    else:
        (h1, m1), (h2, m2) = s["start"], s["end"]
        r = f"{h1}–{h2} Uhr" if m1 == m2 == 0 else "%d:%02d–%d:%02d Uhr" % (h1, m1, h2, m2)
    t = f"{days_to_text(s['days'])} {r}"
    if "on" in s:
        t += f", {s['on']}/{s['off']} s"
    return t + ("" if s["active"] else " (aus)")


def encode_name(text: str, size: int = 16) -> bytes:
    """UTF-8, cut at a character boundary to `size` bytes, zero padded."""
    b = text.encode()[:size]
    b = b.decode(errors="ignore").encode()  # drops a split trailing character
    return b.ljust(size, b"\0")


def decode_name(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode(errors="replace").strip()


def spray_seconds(slots: list[dict], t0: datetime, t1: datetime, fallback: tuple[int, int] = (5, 120)) -> float:
    """Spray seconds the active schedules produce between two NAIVE local times (t0 < t1).

    Window = start..end (overnight if end < start), ganztägig = whole day; weekday bit0 = Sunday
    of the day the window starts. Spray share = on / (on + off).
    shortcut: overlapping slots are summed (the device may only spray once), fine while slots do not overlap.
    """
    total = 0.0
    day = datetime.combine(t0.date(), datetime.min.time()) - timedelta(days=1)  # overnight windows start the day before
    while day <= t1:
        bit = (day.weekday() + 1) % 7
        for s in slots:
            if not (s["occupied"] and s["active"]) or not s["days"] & (1 << bit):
                continue
            if is_allday(s):
                ws, we = day, day + timedelta(days=1)
            else:
                ws = day + timedelta(hours=s["start"][0], minutes=s["start"][1])
                we = day + timedelta(hours=s["end"][0], minutes=s["end"][1])
                if we < ws:
                    we += timedelta(days=1)
            ov = (min(we, t1) - max(ws, t0)).total_seconds()
            on, off = (s["on"], s["off"]) if "on" in s else fallback
            if ov > 0 and on + off > 0:
                total += ov * on / (on + off)
        day += timedelta(days=1)
    return total


def parse_fill(p: bytes) -> dict | None:
    """Parse the 0x43 push: [43][label ...][u16 unknown][u32 refill time][u16 refill mL][u24 rest].

    Live 29.11.: 43 32204f47 0009 6b0c2e00 0190 000fa0 -> label "2 OG", time 2026-11-29 13:52 UTC,
    400 mL, rest raw 4000 (HYPOTHESIS: 0.1 mL = 400.0 mL). Parsed from the back so the label may vary
    in length. A bare 0x43 (nothing refilled yet) or an implausible time gives None.
    """
    if len(p) < 12 or p[0] != 0x43:
        return None
    ts = int.from_bytes(p[-9:-5], "big")
    if not 1577836800 <= ts <= 4102444800:  # 2020..2100
        return None
    return {
        "label": p[1:-11].rstrip(b"\0").decode("utf-8", "replace").strip(),
        "unknown": int.from_bytes(p[-11:-9], "big"),
        "time": datetime.fromtimestamp(ts, timezone.utc),
        "amount": int.from_bytes(p[-5:-3], "big"),
        "rest": int.from_bytes(p[-3:], "big"),
    }

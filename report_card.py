"""Draw the daily operations report as one high-resolution card.

Presentation only: every value is handed in by the caller, nothing is computed,
repaired or invented here, so the picture and the Telegram text cannot disagree.

The look follows financial-statement conventions: a quiet near-black canvas,
one accent colour, hairline rules instead of boxes, and tabular figures in a
monospaced face so columns line up exactly.

Two palettes are available -- ``graphite`` (default, dark) and ``ivory`` (light).
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Any

from PIL import Image, ImageDraw, ImageFont

BASE_WIDTH = 1400

FONT_ROOT = "/usr/share/fonts/truetype/dejavu/"
SANS = (FONT_ROOT + "DejaVuSans.ttf", "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf")
SANS_BOLD = (FONT_ROOT + "DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf")
MONO_BOLD = (FONT_ROOT + "DejaVuSansMono-Bold.ttf", "/usr/share/fonts/truetype/liberation2/LiberationMono-Bold.ttf")


@dataclass(frozen=True)
class Palette:
    bg: str
    panel: str
    panel_alt: str
    hairline: str
    text: str
    text_2: str
    text_3: str
    green: str
    amber: str
    red: str
    blue: str
    violet: str


GRAPHITE = Palette(
    bg="#06080D",
    panel="#0C1017",
    panel_alt="#111722",
    hairline="#1D2531",
    text="#F3F6FB",
    text_2="#98A4B6",
    text_3="#5F6B7C",
    green="#17C964",
    amber="#F5A524",
    red="#FF5C61",
    blue="#6E8BFF",
    violet="#A78BFA",
)

IVORY = Palette(
    bg="#F6F7F9",
    panel="#FFFFFF",
    panel_alt="#F2F4F8",
    hairline="#E3E7EF",
    text="#0B1220",
    text_2="#5A6577",
    text_3="#8A94A4",
    green="#0E9F5A",
    amber="#B26B00",
    red="#C2323A",
    blue="#2A4FD8",
    violet="#6D3BE4",
)

PALETTES = {"graphite": GRAPHITE, "ivory": IVORY}

TONE_NAMES = {"good": "green", "warn": "amber", "bad": "red", "info": "blue", "brand": "violet", "muted": "text_3"}


def _rgb(value: str | tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(value, tuple):
        return value
    value = value.lstrip("#")
    return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _mix(first: str, second: str, ratio: float) -> tuple[int, int, int]:
    a, b = _rgb(first), _rgb(second)
    return tuple(round(a[i] + (b[i] - a[i]) * ratio) for i in range(3))  # type: ignore[return-value]


def _font(paths: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont:
    for path in paths:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise RuntimeError("A TrueType font is required to draw the report card.")


class _Canvas:
    """Thin wrapper that keeps every drawing call in one place."""

    def __init__(self, width: int, height: int, background: str) -> None:
        self.image = Image.new("RGBA", (width, height), _rgb(background) + (255,))
        self.draw = ImageDraw.Draw(self.image)

    def rect(self, box, *, radius=0, fill=None, outline=None, width=1) -> None:
        self.draw.rounded_rectangle(
            box,
            radius=radius,
            fill=_rgb(fill) + (255,) if fill else None,
            outline=_rgb(outline) + (255,) if outline else None,
            width=width,
        )

    def hline(self, x0: int, x1: int, y: int, colour: str) -> None:
        self.draw.line((x0, y, x1, y), fill=_rgb(colour) + (255,), width=1)

    def text(self, x: int, y: int, value: str, *, font, colour: str, anchor: str = "la") -> None:
        self.draw.text((x, y), str(value), font=font, fill=_rgb(colour) + (255,), anchor=anchor)

    def measure(self, value: str, font) -> float:
        return self.draw.textlength(str(value), font=font)

    def bar(self, box, fraction: float, colour: str, track: str, scale: int) -> None:
        x0, y0, x1, y1 = box
        radius = max(1, (y1 - y0) // 2)
        self.draw.rounded_rectangle(box, radius=radius, fill=_rgb(track) + (255,))
        fraction = 0.0 if fraction < 0 else (1.0 if fraction > 1 else fraction)
        filled = round((x1 - x0) * fraction)
        if filled <= 0:
            return
        filled = max(filled, radius * 2)
        self.draw.rounded_rectangle((x0, y0, x0 + filled, y1), radius=radius, fill=_rgb(colour) + (255,))

    def crop_to(self, height: int) -> bytes:
        card = self.image.crop((0, 0, self.image.width, min(height, self.image.height)))
        buffer = BytesIO()
        card.convert("RGB").save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


def render_card(
    data: dict[str, Any],
    *,
    scale: int = 2,
    palette: str = "graphite",
    layout: str = "landscape",
) -> bytes:
    """Render the whole report as one PNG card."""
    if layout not in {"landscape", "portrait"}:
        raise ValueError(f"Unknown report layout: {layout}")
    if layout == "portrait":
        return render_card_portrait(data, scale=scale, palette=palette)
    if type(scale) is not int or scale not in (1, 2, 3):
        raise ValueError("Report render scale must be 1, 2 or 3.")
    if palette not in PALETTES:
        raise ValueError(f"Unknown report palette: {palette}")

    p = PALETTES[palette]
    tone = lambda name: getattr(p, TONE_NAMES.get(str(name), "blue"))  # noqa: E731

    s = scale
    width = BASE_WIDTH * s
    m = 44 * s                      # page margin
    right = width - m
    content = right - m

    # type scale
    f_micro = _font(SANS_BOLD, 10 * s)
    f_label = _font(SANS_BOLD, 11 * s)
    f_small = _font(SANS, 15 * s)
    f_body = _font(SANS, 13 * s)
    f_name = _font(SANS_BOLD, 16 * s)
    f_section = _font(SANS_BOLD, 14 * s)
    f_pill = _font(SANS_BOLD, 11 * s)
    f_hero = _font(MONO_BOLD, 74 * s)
    f_hero_unit = _font(SANS, 14 * s)
    f_num = _font(MONO_BOLD, 22 * s)
    f_num_small = _font(MONO_BOLD, 13 * s)
    f_stat = _font(MONO_BOLD, 19 * s)
    f_card_head = _font(SANS_BOLD, 15 * s)

    c = _Canvas(width, 3600 * s, p.bg)

    # ---------------------------------------------------------------- header
    y = 40 * s
    mark = 34 * s
    c.rect((m, y, m + mark, y + mark), radius=9 * s, fill=p.panel_alt, outline=p.hairline)
    c.text(m + mark / 2, y + 8 * s, "X", font=_font(SANS_BOLD, 15 * s), colour=p.text, anchor="ma")
    c.text(m + mark + 12 * s, y + 1 * s, str(data.get("brand", "XIAOMI REWARDS")), font=f_name, colour=p.text)
    c.text(m + mark + 12 * s, y + 21 * s, str(data.get("subtitle_env", "Nine accounts · Asia/Kolkata")), font=f_small, colour=p.text_3)

    status_text = str(data.get("status_text", ""))
    pill_w = int(c.measure(status_text, f_pill)) + 34 * s
    pill_h = 26 * s
    pill_x, pill_y = right - pill_w, y + 3 * s
    tone_colour = tone(data.get("status_tone", "good"))
    c.rect((pill_x, pill_y, right, pill_y + pill_h), radius=pill_h // 2, fill=_mix(p.panel_alt, tone_colour, 0.16), outline=_mix(p.hairline, tone_colour, 0.35))
    c.draw.ellipse((pill_x + 11 * s, pill_y + 10 * s, pill_x + 17 * s, pill_y + 16 * s), fill=_rgb(tone_colour) + (255,))
    c.text(pill_x + 22 * s, pill_y + 7 * s, status_text, font=f_pill, colour=tone_colour)
    c.text(right, y + 34 * s, str(data.get("subtitle", "")), font=f_small, colour=p.text_3, anchor="ra")

    y += 62 * s
    c.hline(m, right, y, p.hairline)

    # ------------------------------------------------------------------ hero
    hero = data.get("headline") or {}
    y += 26 * s
    if hero:
        c.text(m, y, str(hero.get("label", "")).upper(), font=f_label, colour=p.text_3)
        value = str(hero.get("value", "—"))
        hero_tone = tone(hero.get("tone", "good"))
        c.text(m, y + 18 * s, value, font=f_hero, colour=p.text)
        vw = c.measure(value, f_hero)
        c.text(m + vw + 12 * s, y + 62 * s, str(hero.get("unit", "")), font=f_hero_unit, colour=p.text_3)

        chips = hero.get("chips") or []
        chip_x = m + vw + 12 * s
        for chip in chips:
            text = f"{chip.get('label', '')} {chip.get('value', '')}".strip()
            chip_tone = tone(chip.get("tone", "good"))
            cw = int(c.measure(text, f_pill)) + 26 * s
            c.rect((chip_x, y + 18 * s, chip_x + cw, y + 44 * s), radius=13 * s, fill=_mix(p.panel_alt, chip_tone, 0.18))
            c.text(chip_x + 13 * s, y + 25 * s, text, font=f_pill, colour=chip_tone)
            chip_x += cw + 8 * s

        stats = hero.get("stats") or []
        if stats:
            stat_w = 128 * s
            sx = right
            for stat in reversed(stats):
                sx -= stat_w
                c.text(sx, y + 2 * s, str(stat.get("label", "")).upper(), font=f_label, colour=p.text_3)
                c.text(sx, y + 20 * s, str(stat.get("value", "—")), font=f_stat, colour=p.text)
                if stat.get("detail"):
                    c.text(sx, y + 46 * s, str(stat["detail"]), font=_font(SANS, 11 * s), colour=p.text_3)
        y += 94 * s

    c.hline(m, right, y, p.hairline)
    y += 24 * s

    # -------------------------------------------------------------- accounts
    accounts = list(data.get("accounts") or [])
    if accounts:
        c.text(m, y, "ACCOUNT PROGRESS", font=f_section, colour=p.text)
        c.text(right, y + 1 * s, str(data.get("accounts_note", "target 5,000 Mi Points each")), font=f_small, colour=p.text_3, anchor="ra")
        y += 30 * s

        bar_x0, bar_x1 = m + 300 * s, m + 620 * s
        bal_x, today_x = m + 800 * s, right
        c.text(m, y, "ACCOUNT", font=f_label, colour=p.text_3)
        c.text(bar_x0, y, "PLAN PROGRESS", font=f_label, colour=p.text_3)
        c.text(bal_x, y, "BALANCE", font=f_label, colour=p.text_3)
        c.text(today_x, y, "TODAY", font=f_label, colour=p.text_3, anchor="ra")
        y += 20 * s
        c.hline(m, right, y, p.hairline)

        row_h = 56 * s
        for index, account in enumerate(accounts):
            ry = y + index * row_h
            balance = int(account.get("balance", 0))
            today = account.get("today")
            c.text(m, ry + 12 * s, str(account.get("slot", "")), font=_font(MONO_BOLD, 12 * s), colour=p.text_3)
            c.text(m + 42 * s, ry + 9 * s, str(account.get("name", "")), font=f_name, colour=p.text)
            state = str(account.get("state", ""))
            if state:
                c.text(m + 42 * s, ry + 31 * s, state, font=_font(SANS, 11 * s), colour=p.text_3)

            fraction = float(account.get("progress", 0.0) or 0.0)
            bar_colour = p.amber if fraction < 0.12 else p.green
            c.bar((bar_x0, ry + 20 * s, bar_x1, ry + 26 * s), fraction, bar_colour, p.panel_alt, s)
            c.text(bar_x1 + 14 * s, ry + 15 * s, f"{fraction * 100:.1f}%", font=f_num_small, colour=p.text_2)
            c.text(bar_x1 + 14 * s, ry + 31 * s, f"{int(account.get('left', 0)):,} left", font=_font(SANS, 10 * s), colour=p.text_3)

            c.text(bal_x, ry + 14 * s, f"{balance:,}" if isinstance(balance, int) else "—", font=f_num, colour=p.text)
            if today in (None, ""):
                c.text(today_x, ry + 18 * s, "—", font=f_num_small, colour=p.text_3, anchor="ra")
            else:
                delta = int(today)
                colour = p.green if delta > 0 else (p.red if delta < 0 else p.text_3)
                c.text(today_x, ry + 17 * s, f"{delta:+,}", font=f_num_small, colour=colour, anchor="ra")
            c.hline(m, right, ry + row_h - 4 * s, _mix(p.hairline, p.bg, 0.35))
        y += row_h * len(accounts) + 20 * s

    # ------------------------------------------------------- two-column band
    pace = data.get("pace") or {}
    rotation = data.get("rotation") or {}
    if pace or rotation:
        gap = 24 * s
        col_w = (content - gap) // 2
        left_x, right_x = m, m + col_w + gap
        top = y

        if pace:
            c.text(left_x, top, "WEEKLY PACE", font=f_section, colour=p.text)
            c.text(left_x + col_w, top + 1 * s, str(pace.get("review", "")), font=_font(SANS, 10 * s), colour=p.text_3, anchor="ra")
            py = top + 28 * s
            c.hline(left_x, left_x + col_w, py, p.hairline)
            py += 12 * s
            for row in pace.get("rows") or []:
                colour = tone(row.get("tone", "info"))
                c.text(left_x, py, str(row.get("name", "")), font=_font(SANS_BOLD, 13 * s), colour=p.text)
                claim = str(row.get("claim", ""))
                c.text(left_x + 132 * s, py, claim, font=_font(MONO_BOLD, 12 * s), colour=p.text_2)
                done, _, planned = claim.partition("/")
                if done.isdigit() and planned.isdigit() and int(planned) > 0:
                    c.bar(
                        (left_x + 196 * s, py + 6 * s, left_x + 336 * s, py + 11 * s),
                        int(done) / int(planned),
                        colour,
                        p.panel_alt,
                        s,
                    )
                badge = str(row.get("status", "")).replace("_", " ").upper()
                bw = int(c.measure(badge, _font(SANS_BOLD, 9 * s))) + 18 * s
                bx = left_x + col_w - bw
                c.rect((bx, py - 2 * s, bx + bw, py + 16 * s), radius=9 * s, fill=_mix(p.panel_alt, colour, 0.18))
                c.text(bx + bw / 2, py + 2 * s, badge, font=_font(SANS_BOLD, 9 * s), colour=colour, anchor="ma")
                py += 30 * s
            if pace.get("note"):
                py += 2 * s
                c.text(left_x, py, str(pace["note"]), font=_font(SANS, 10 * s), colour=p.text_3)

        if rotation:
            c.text(right_x, top, "ROTATION", font=f_section, colour=p.text)
            c.text(right_x + col_w, top + 1 * s, str(rotation.get("caption", "next assignments")), font=_font(SANS, 10 * s), colour=p.text_3, anchor="ra")
            ry = top + 28 * s
            c.hline(right_x, right_x + col_w, ry, p.hairline)
            ry += 12 * s
            facts = rotation.get("facts") or []
            for fact in facts[:2]:
                c.text(right_x, ry, str(fact.get("label", "")).upper(), font=_font(SANS_BOLD, 9 * s), colour=p.text_3)
                c.text(right_x, ry + 13 * s, str(fact.get("value", "—")), font=_font(SANS_BOLD, 13 * s), colour=tone(fact.get("tone", "info")))
                ry += 36 * s
            for chip in (rotation.get("assignments") or [])[:4]:
                role = str(chip.get("role", ""))
                colour = p.green if role.lower().startswith("primary") else p.text_3
                c.text(right_x, ry, str(chip.get("month", "")), font=_font(MONO_BOLD, 11 * s), colour=p.text_2)
                c.text(right_x + 78 * s, ry, str(chip.get("account", "")), font=_font(SANS_BOLD, 11 * s), colour=p.text)
                c.text(right_x + col_w, ry, role.upper(), font=_font(SANS_BOLD, 9 * s), colour=colour, anchor="ra")
                ry += 22 * s

        y = max(py if pace else top, ry if rotation else top) + 26 * s
        c.hline(m, right, y - 12 * s, p.hairline)

    # ---------------------------------------------------------------- footer
    ledger = data.get("ledger") or {}
    alerts = data.get("alerts") or {}
    tiles = []
    if ledger:
        tiles.append(
            {
                "label": "Daily claim release",
                "value": str(ledger.get("release", "—")),
                "tone": ledger.get("release_tone", "good"),
                "detail": f"switch {ledger.get('switch', '—')} · ledger {ledger.get('ready', '—')}",
            }
        )
    for fact in (alerts.get("facts") or [])[:2]:
        tiles.append(fact)

    if tiles:
        gap = 16 * s
        tile_w = (content - gap * (len(tiles) - 1)) // max(1, len(tiles))
        tile_h = 84 * s
        for index, tile_item in enumerate(tiles):
            tx = m + index * (tile_w + gap)
            c.rect((tx, y, tx + tile_w, y + tile_h), radius=12 * s, fill=p.panel, outline=p.hairline)
            colour = tone(tile_item.get("tone", "good"))
            c.draw.ellipse((tx + 16 * s, y + 18 * s, tx + 22 * s, y + 24 * s), fill=_rgb(colour) + (255,))
            c.text(tx + 30 * s, y + 14 * s, str(tile_item.get("label", "")).upper(), font=f_micro, colour=p.text_3)
            c.text(tx + 16 * s, y + 34 * s, str(tile_item.get("value", "—")), font=_font(SANS_BOLD, 17 * s), colour=colour)
            if tile_item.get("detail"):
                c.text(tx + 16 * s, y + 62 * s, str(tile_item["detail"]), font=_font(SANS, 10 * s), colour=p.text_3)
        y += tile_h + 22 * s

    c.hline(m, right, y, p.hairline)
    y += 14 * s
    c.text(m, y, str(data.get("footer", "")), font=_font(SANS, 10 * s), colour=p.text_3)
    c.text(right, y, str(data.get("generated", "")), font=_font(SANS, 10 * s), colour=p.text_3, anchor="ra")
    y += 26 * s

    return c.crop_to(y)


# --------------------------------------------------- report text -> card ---

import re as _re

_TONE_BY_WORD = {
    "AT RISK": "warn",
    "AT_RISK": "warn",
    "BEHIND": "bad",
    "ON TRACK": "info",
    "ON_TRACK": "info",
    "AHEAD": "good",
    "VERIFIED": "good",
    "HOLD": "warn",
    "RELEASED": "good",
    "OFF": "warn",
    "ON": "good",
}


def _sections(message: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    current: str | None = None
    for line in message.splitlines():
        match = _re.match(r"^([1-6])\.\s+\S", line.strip())
        if match:
            current = match.group(1)
            found.setdefault(current, [])
        elif current is not None:
            found[current].append(line)
    return found


def _tables(lines: list[str]) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    current: list[list[str]] | None = None
    for line in lines:
        text = line.strip()
        if text.startswith("┌"):
            current = []
        elif text.startswith("└") and current is not None:
            tables.append(current)
            current = None
        elif text.startswith("│") and current is not None:
            cells = [cell.strip() for cell in text.strip("│").split("│")]
            if all(set(cell) - set("─ ") == set() for cell in cells):
                continue
            current.append(cells)
    return tables


def _kv(rows: list[list[str]]) -> dict[str, str]:
    return {row[0]: row[1] for row in rows if len(row) >= 2}


def _number(value: str) -> int | None:
    text = str(value).replace(",", "").strip()
    if not text or text in {"—", "-", "–"}:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _signed(value: str) -> int | None:
    text = str(value).replace(",", "").strip()
    if not text or text in {"—", "-", "–"}:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _percent(value: str) -> float:
    text = str(value).replace("%", "").replace(",", "").strip()
    try:
        return float(text) / 100
    except ValueError:
        return 0.0


def _split_account(value: str) -> tuple[str, str]:
    match = _re.match(r"^(?P<name>.*?)\s*(?P<slot>A\d)$", value.strip())
    if not match:
        return value.strip(), ""
    return match.group("name").strip(), match.group("slot")


def _fleet_counter(value: str) -> str:
    return value.split("|")[0].strip()


def card_data_from_report(message: str) -> dict[str, Any]:
    """Read the finished report text and return the values the card draws.

    Raises ValueError when the text is not the six-section report, so the caller
    can fall back to the legacy image instead of drawing a half-empty card.
    """
    if not isinstance(message, str) or not message.strip():
        raise ValueError("A non-empty report is required.")

    sections = _sections(message)
    missing = [key for key in ("1", "2", "4", "5", "6") if key not in sections]
    if missing:
        raise ValueError(f"Report is missing section(s): {', '.join(missing)}.")

    fleet_tables = _tables(sections["1"])
    account_tables = _tables(sections["2"])
    if not fleet_tables or not account_tables:
        raise ValueError("Report is missing the fleet or account table.")

    fleet = _kv(fleet_tables[0])
    account_rows = account_tables[0][1:]
    accounts: list[dict[str, Any]] = []
    for row in account_rows:
        if len(row) < 5:
            continue
        name, slot = _split_account(row[0])
        balance = _number(row[1])
        percent = _percent(row[2])
        left = _number(row[3]) or 0
        accounts.append(
            {
                "slot": slot,
                "name": name,
                "balance": balance,
                "progress": percent,
                "left": left,
                "today": _signed(row[4]),
                "state": "",
            }
        )
    if not accounts:
        raise ValueError("No account rows could be read from the report.")

    # per-account legend lines ("A2: VERIFIED | Already signed | ...")
    for line in sections["2"]:
        match = _re.match(r"^(A\d):\s*(.+)$", line.strip())
        if not match:
            continue
        parts = [part.strip() for part in match.group(2).split("|")]
        for account in accounts:
            if account["slot"] == match.group(1):
                # lowercased for a quiet look, but an acronym stays an acronym
                account["state"] = " · ".join(
                    part.lower().replace("https", "HTTPS") for part in parts[:2] if part
                )

    total = sum(int(account["balance"]) for account in accounts if isinstance(account["balance"], int))
    target_total = max(
        (int(account["balance"]) + int(account["left"]) for account in accounts if isinstance(account["balance"], int)),
        default=5000,
    )
    deltas = [int(account["today"]) for account in accounts if account["today"] is not None]
    today_delta = sum(deltas) if deltas else None

    healthy = _fleet_counter(fleet.get("Healthy sessions", "—"))
    claims = _fleet_counter(fleet.get("Check-ins / bot", "—"))
    errors = fleet.get("Run errors", "0")
    healthy_ok = healthy.split("/")[0] == healthy.split("/")[-1] and healthy not in {"", "—"}

    subtitle = ""
    for line in message.splitlines():
        if "📅" in line:
            subtitle = line.split("📅", 1)[1].strip()
            break

    chips = [{"label": "today", "value": f"{today_delta:+,}", "tone": "good" if today_delta > 0 else "warn"}] if today_delta else []

    data: dict[str, Any] = {
        "brand": "XIAOMI REWARDS",
        "subtitle": subtitle,
        "subtitle_env": f"{len(accounts)} accounts · Asia/Kolkata",
        "status_text": f"{healthy} HEALTHY",
        "status_tone": "good" if healthy_ok else "warn",
        "headline": {
            "label": "Fleet balance",
            "value": f"{total:,}",
            "unit": f"Mi Points across {len(accounts)} accounts",
            "tone": "good",
            "chips": chips,
            "stats": [
                {"label": "Claims", "value": claims, "detail": "signed today"},
                {"label": "Sessions", "value": healthy, "detail": "healthy"},
                {"label": "Errors", "value": str(errors), "detail": "this run"},
            ],
        },
        "accounts_note": f"target {target_total:,} Mi Points each",
        "accounts": accounts,
    }

    # section 3 -- rotation
    if "3" in sections:
        rotation_tables = _tables(sections["3"])
        if rotation_tables:
            facts = _kv(rotation_tables[0])
            status = facts.get("Status", "")
            data["rotation"] = {
                "caption": status.lower() if status else "next assignments",
                "facts": [
                    {"label": "Rotation begins", "value": facts.get("Rotation begins", "—"), "tone": "brand"},
                    {"label": "Current month", "value": facts.get("Current month", "—"), "tone": "info"},
                    {"label": "First primary", "value": facts.get("First primary", "—"), "tone": "good"},
                ],
                "assignments": [
                    {"month": row[0], "account": row[1], "role": row[2]}
                    for row in (rotation_tables[1][1:] if len(rotation_tables) > 1 else [])
                    if len(row) >= 3
                ],
            }

    # section 4 -- weekly pace
    pace_tables = _tables(sections["4"])
    if pace_tables:
        rows = []
        for row in pace_tables[0][1:]:
            if len(row) < 4:
                continue
            name, _slot = _split_account(row[0])
            status = row[2].replace("_", " ")
            rows.append(
                {
                    "name": name,
                    "claim": row[1],
                    "status": status,
                    "tone": _TONE_BY_WORD.get(status.upper(), "info"),
                }
            )
        cycle_line = next((line for line in sections["4"] if line.strip().startswith("Cycle:")), "")
        review = ""
        if "|" in cycle_line:
            review = cycle_line.split("|")[-1].strip()
        note = next(
            (line.strip() for line in sections["4"] if line.strip().startswith("Actual vs planned")),
            "",
        )
        data["pace"] = {"review": review, "rows": rows, "note": note}

    # section 5 -- ledger
    ledger_tables = _tables(sections["5"])
    if ledger_tables:
        ledger = _kv(ledger_tables[0])
        release = ledger.get("Daily check-in release", "—")
        switch = ledger.get("Global release switch", "—")
        ready = ledger.get("Credit-ledger ready", "—")
        data["ledger"] = {
            "release": release,
            "release_tone": _TONE_BY_WORD.get(release.upper(), "warn"),
            "switch": switch,
            "switch_tone": _TONE_BY_WORD.get(switch.upper(), "warn"),
            "ready": ready,
            "ready_tone": "good" if ready.split("/")[0] == ready.split("/")[-1] and ready not in {"", "—"} else "warn",
        }
        slots = str(ledger.get("Slots today", "")).strip()
        if slots:
            data["ledger"]["slots"] = slots
            data["ledger"]["slots_tone"] = "warn" if "missed" in slots.lower() else "good"

    # section 6 -- health
    health_tables = _tables(sections["6"])
    if health_tables:
        health = _kv(health_tables[0])
        alerts_value = health.get("Account errors", "—")
        warnings = health.get("Ledger / policy warnings", "0")
        data["alerts"] = {
            "facts": [
                {
                    "label": "Session health",
                    "value": f"{healthy} HEALTHY" if healthy_ok else healthy,
                    "tone": "good" if healthy_ok else "warn",
                    "detail": f"{len(accounts)} accounts checked",
                },
                {
                    "label": "Account errors",
                    "value": alerts_value,
                    "tone": "good" if alerts_value.startswith("0") else "bad",
                    "detail": "no failed account" if alerts_value.startswith("0") else "review required",
                },
            ]
            if False
            else None,
        }
        data["alerts"] = {
            "facts": [
                {
                    "label": "Session health",
                    "value": f"{healthy} HEALTHY" if healthy_ok else healthy,
                    "tone": "good" if healthy_ok else "warn",
                    "detail": f"{len(accounts)} accounts checked",
                },
                {
                    "label": "Account errors",
                    "value": alerts_value,
                    "tone": "good" if alerts_value.startswith("0") else "bad",
                    "detail": "no failed account" if alerts_value.startswith("0") else "review required",
                },
            ]
        }
        data["alerts"]["note"] = "" if warnings.startswith("0") else f"policy warnings {warnings}"
        # kept verbatim so the card can print "0" rather than invent a verdict
        data["alerts"]["warnings"] = warnings

    footer = next(
        (line.strip() for line in reversed(message.splitlines()) if line.strip().startswith("Xiaomi Rewards ·")),
        "",
    )
    data["footer"] = footer
    # the report's own closing sentence, shown as the card's one-line verdict
    verdict = next(
        (line.strip() for line in message.splitlines() if line.strip().startswith("✅")),
        "",
    )
    data["verdict"] = verdict.lstrip("✅").strip()
    return data


PORTRAIT_WIDTH = 1080
PORTRAIT_HEIGHT = 2340   # phone portrait, 9:19.5 -- fills the screen, not a letterbox

PORTRAIT_WIDTH = 1080
PORTRAIT_HEIGHT = 2340   # phone portrait, 9:19.5 -- fills the screen, not a letterbox

_TONE_FIELD = {
    "good": "green",
    "warn": "amber",
    "bad": "red",
    "info": "blue",
    "brand": "violet",
    "muted": "text_3",
}


def _draw_text(draw, x, top, text, font, colour, align="l", track=0.0):
    """Draw text from its glyph-box top, optionally letter-spaced. Returns width."""
    width = draw.textlength(text, font=font) + track * max(0, len(text) - 1)
    if align == "c":
        x -= width / 2
    elif align == "r":
        x -= width
    baseline = top + font.getmetrics()[0]
    if track:
        cursor = x
        for char in text:
            draw.text((cursor, baseline), char, font=font, fill=colour, anchor="ls")
            cursor += draw.textlength(char, font=font) + track
    else:
        draw.text((x, baseline), text, font=font, fill=colour, anchor="ls")
    return width


def _draw_bar(draw, x, top, width, height, fraction, colour, track_colour):
    draw.rounded_rectangle((x, top, x + width, top + height), radius=height / 2, fill=track_colour)
    filled = max(height, int(width * max(0.0, min(1.0, fraction))))
    draw.rounded_rectangle((x, top, x + filled, top + height), radius=height / 2, fill=colour)


def _balance_text(value: Any) -> str:
    return f"{value:,}" if isinstance(value, int) else "unverif"


def _delta_text(value: Any) -> str:
    if not isinstance(value, int):
        return "—"
    return f"+{value:,}" if value > 0 else f"{value:,}"


def _delta_tone(p: Palette, value: Any) -> str:
    if not isinstance(value, int) or value == 0:
        return p.text_3
    return p.green if value > 0 else p.red


def _target_each(note: Any) -> int | None:
    """Read the per-account target out of "target 5,000 Mi Points each"."""
    if not isinstance(note, str):
        return None
    found = _re.search(r"(\d[\d,]*)", note)
    if not found:
        return None
    try:
        return int(found.group(1).replace(",", ""))
    except ValueError:
        return None


def render_card_portrait(data: dict[str, Any], *, scale: int = 2, palette: str = "ivory") -> bytes:
    """Draw the daily statement at phone size: one line per account, aligned columns.

    The canvas is exactly PORTRAIT_WIDTH x PORTRAIT_HEIGHT so the picture fills a
    phone screen rather than floating in a letterbox. Nothing is computed from
    thin air: a value the report does not carry is drawn as "—" or "unverif".
    """
    if type(scale) is not int or scale not in (1, 2, 3, 4):
        raise ValueError("Report render scale must be 1, 2, 3 or 4.")
    if palette not in PALETTES:
        raise ValueError(f"Unknown report palette: {palette}")

    p = PALETTES[palette]
    s = scale
    width = PORTRAIT_WIDTH * s
    height = PORTRAIT_HEIGHT * s
    margin = 56 * s
    right = width - margin
    ink_on_light = palette == "ivory"

    def tone(name: Any) -> str:
        return getattr(p, _TONE_FIELD.get(str(name), "blue"))

    def tint(colour: str) -> str:
        """A pale wash of an accent, for chips and bands."""
        return _mix(p.panel if ink_on_light else p.panel_alt, colour, 0.14)

    image = Image.new("RGB", (width, height), p.bg)
    draw = ImageDraw.Draw(image)
    hair = max(1, s)

    f_brand = _font(SANS_BOLD, 26 * s)
    f_meta = _font(SANS, 14 * s)
    f_small = _font(SANS, 13 * s)
    f_tiny = _font(SANS, 12 * s)
    f_label = _font(SANS_BOLD, 11 * s)
    f_hero = _font(MONO_BOLD, 150 * s)
    f_unit = _font(SANS, 16 * s)
    f_sec = _font(SANS_BOLD, 16 * s)
    f_name = _font(SANS_BOLD, 23 * s)
    f_sub = _font(SANS, 13 * s)
    f_bal = _font(MONO_BOLD, 33 * s)
    f_delta = _font(MONO_BOLD, 16 * s)
    f_col = _font(SANS_BOLD, 10 * s)
    f_mono12 = _font(MONO_BOLD, 12 * s)
    f_stat = _font(MONO_BOLD, 30 * s)
    f_fact = _font(SANS_BOLD, 14 * s)

    hero = data.get("headline") or {}
    accounts = [a for a in (data.get("accounts") or []) if isinstance(a, dict)]
    ledger = data.get("ledger") if isinstance(data.get("ledger"), dict) else {}
    alerts = data.get("alerts") if isinstance(data.get("alerts"), dict) else {}
    rotation = data.get("rotation") if isinstance(data.get("rotation"), dict) else {}
    pace_rows = {
        str(row.get("name")): row
        for row in ((data.get("pace") or {}).get("rows") or [])
        if isinstance(row, dict)
    }

    # ------------------------------------------------------------------ header
    y = 46 * s
    draw.rounded_rectangle((margin, y, margin + 44 * s, y + 44 * s), radius=12 * s,
                           fill=p.text if ink_on_light else p.panel_alt)
    _draw_text(draw, margin + 22 * s, y + 11 * s, "X", _font(SANS_BOLD, 20 * s),
               p.panel if ink_on_light else p.text, align="c")
    _draw_text(draw, margin + 60 * s, y - 1 * s, str(data.get("brand", "XIAOMI REWARDS")),
               f_brand, p.text, track=1.2 * s)
    _draw_text(draw, margin + 60 * s, y + 31 * s, str(data.get("subtitle_env", "")), f_small, p.text_3)
    _draw_text(draw, right, y + 3 * s, str(data.get("subtitle", "")).upper(), f_meta, p.text_2, align="r")
    status_text = str(data.get("status_text", ""))
    if status_text:
        pill_font = _font(SANS_BOLD, 11 * s)
        pill_w = int(draw.textlength(status_text, font=pill_font)) + 26 * s
        pill_h = 28 * s
        pill_top = y + 26 * s
        draw.rounded_rectangle((right - pill_w, pill_top, right, pill_top + pill_h),
                               radius=pill_h / 2, fill=tint(tone(data.get("status_tone", "good"))))
        _draw_text(draw, right - pill_w + 13 * s, pill_top + 7 * s, status_text, pill_font,
                   tone(data.get("status_tone", "good")))
    y += 68 * s
    draw.line((margin, y, right, y), fill=p.hairline, width=hair)
    y += 34 * s

    # -------------------------------------------------------------------- hero
    _draw_text(draw, margin, y, str(hero.get("label", "Fleet balance")).upper(),
               f_label, p.text_3, track=2.4 * s)
    y += 22 * s
    value = str(hero.get("value", "—"))
    value_w = _draw_text(draw, margin, y, value, f_hero, p.text)
    _draw_text(draw, margin + value_w + 10 * s, y + 104 * s, str(hero.get("unit", "")),
               f_unit, p.text_2)

    target_each = _target_each(data.get("accounts_note"))
    balance_total = sum(
        int(a["balance"]) for a in accounts if isinstance(a.get("balance"), int)
    )
    if target_each and accounts:
        fleet_target = target_each * len(accounts)
        share = balance_total / fleet_target if fleet_target else 0.0
        block_x = right - 300 * s
        _draw_text(draw, right, y + 18 * s, f"{share * 100:.1f}%", _font(MONO_BOLD, 34 * s),
                   p.text, align="r")
        _draw_text(draw, right, y + 62 * s, f"of {fleet_target:,} target", f_small, p.text_3, align="r")
        _draw_bar(draw, block_x, y + 96 * s, 300 * s, 8 * s, share, p.blue, p.hairline)
        _draw_text(draw, right, y + 112 * s, f"{balance_total:,} banked", f_tiny, p.text_3, align="r")
    # the hero figure is a comma-separated monospaced number: its comma hangs
    # below the baseline, so the rule beneath needs clearance
    y += 182 * s

    # chips: the day delta first, then the counters the report already prints
    chips: list[tuple[str, str]] = []
    for chip in hero.get("chips") or []:
        if isinstance(chip, dict) and chip.get("value"):
            chips.append((f"{chip['value']} {str(chip.get('label', '')).upper()}".strip(),
                          str(chip.get("tone", "good"))))
    for stat in hero.get("stats") or []:
        if not isinstance(stat, dict):
            continue
        label = str(stat.get("label", "")).upper()
        value_text = str(stat.get("value", "—"))
        head, _, tail = value_text.partition("/")
        ok = value_text == "0" or (tail and head == tail)
        chips.append((f"{value_text} {label}".strip(), "good" if ok else "warn"))
    if chips:
        strip_top = y
        strip_h = 86 * s
        draw.line((margin, strip_top, right, strip_h and strip_top, ), fill=p.hairline, width=hair)
        column_w = (right - margin) / len(chips)
        for index, (text, chip_tone) in enumerate(chips):
            cx = margin + index * column_w
            words = text.split(" ", 1)
            head = words[0]
            tail = words[1] if len(words) > 1 else ""
            _draw_text(draw, cx, strip_top + 20 * s, head, _font(MONO_BOLD, 28 * s), tone(chip_tone))
            if tail:
                _draw_text(draw, cx, strip_top + 56 * s, tail, f_col, p.text_3, track=1.4 * s)
        draw.line((margin, strip_top + strip_h, right, strip_top + strip_h), fill=p.hairline, width=hair)
        y += strip_h + 26 * s

    # verdict band: the report's own closing sentence
    verdict = str(data.get("verdict", "") or "").strip()
    if verdict:
        band_h = 56 * s
        draw.rounded_rectangle((margin, y, right, y + band_h), radius=14 * s,
                               fill=tint(p.green))
        _draw_text(draw, margin + 20 * s, y + 15 * s, verdict, _font(SANS_BOLD, 14 * s), p.green)
        y += band_h + 30 * s

    # ---------------------------------------------------------------- accounts
    _draw_text(draw, margin, y, "ACCOUNT PROGRESS", f_sec, p.text, track=1.0 * s)
    note = str(data.get("accounts_note", ""))
    if note:
        _draw_text(draw, right, y + 2 * s, note, f_small, p.text_3, align="r")
    y += 34 * s
    col_delta_x = right - 168 * s
    _draw_text(draw, margin + 46 * s, y, "ACCOUNT", f_col, p.text_3, track=1.6 * s)
    _draw_text(draw, margin + 414 * s, y, "PROGRESS", f_col, p.text_3, track=1.6 * s)
    _draw_text(draw, margin + 644 * s, y, "PACE", f_col, p.text_3, track=1.6 * s)
    _draw_text(draw, col_delta_x, y, "TODAY", f_col, p.text_3, align="r", track=1.6 * s)
    _draw_text(draw, right, y, "BALANCE", f_col, p.text_3, align="r", track=1.6 * s)
    y += 20 * s
    draw.line((margin, y, right, y), fill=p.hairline, width=hair)

    for account in accounts:
        y += 14 * s
        name = str(account.get("name", "—"))
        slot = str(account.get("slot", ""))
        balance = account.get("balance")
        delta = account.get("today")
        progress = account.get("progress")
        left = account.get("left")
        state = str(account.get("state", "")).strip()
        delta_colour = _delta_tone(p, delta)
        pace = pace_rows.get(name) or {}
        status = str(pace.get("status", "")).strip()
        status_colour = tone(pace.get("tone", "muted")) if status else p.text_3

        _draw_text(draw, margin, y + 10 * s, slot, f_mono12, p.text_3)
        _draw_text(draw, margin + 46 * s, y + 4 * s, name, f_name, p.text, track=0.4 * s)
        detail = state if state else "not reported"
        if isinstance(left, int):
            detail = f"{detail} · {left:,} left" if detail else f"{left:,} left"
        _draw_text(draw, margin + 46 * s, y + 37 * s, detail[:52], f_sub, p.text_3)

        if isinstance(progress, float) or isinstance(progress, int):
            _draw_bar(draw, margin + 414 * s, y + 20 * s, 170 * s, 8 * s,
                      float(progress), p.text_2 if isinstance(balance, int) else p.text_3,
                      p.hairline)
            _draw_text(draw, margin + 414 * s, y + 40 * s, f"{float(progress) * 100:.1f}%",
                       f_mono12, p.text_3)
        else:
            _draw_text(draw, margin + 414 * s, y + 20 * s, "—", f_mono12, p.text_3)

        if pace:
            _draw_text(draw, margin + 644 * s, y + 8 * s, str(pace.get("claim", "—")),
                       _font(MONO_BOLD, 15 * s), p.text_2)
            if status:
                _draw_text(draw, margin + 644 * s, y + 36 * s, status.upper(),
                           _font(SANS_BOLD, 10 * s), status_colour, track=0.6 * s)
        else:
            _draw_text(draw, margin + 644 * s, y + 10 * s, "—", f_mono12, p.text_3)

        _draw_text(draw, col_delta_x, y + 20 * s, _delta_text(delta), f_delta, delta_colour, align="r")
        _draw_text(draw, right, y + 6 * s, _balance_text(balance), f_bal,
                   p.text if isinstance(balance, int) else p.text_3, align="r")
        y += 86 * s
        draw.line((margin, y, right, y), fill=p.hairline, width=hair)

    # ------------------------------------------------------------- weekly pace
    pace = data.get("pace") if isinstance(data.get("pace"), dict) else {}
    pace_list = [row for row in (pace.get("rows") or []) if isinstance(row, dict)]
    if pace_list:
        y += 44 * s
        _draw_text(draw, margin, y, "WEEKLY PACE", f_sec, p.text, track=1.0 * s)
        review = str(pace.get("review", "")).strip()
        if review:
            _draw_text(draw, right, y + 2 * s, review, f_small, p.text_3, align="r")
        y += 32 * s
        for row in pace_list:
            claim = str(row.get("claim", "")).strip()
            done_text, _, plan_text = claim.partition("/")
            done = int(done_text) if done_text.isdigit() else 0
            plan = int(plan_text) if plan_text.isdigit() else 0
            status = str(row.get("status", "")).strip()
            _draw_text(draw, margin, y + 2 * s, str(row.get("name", "")), _font(SANS_BOLD, 15 * s),
                       p.text, track=0.3 * s)
            dot_x = margin + 250 * s
            for index in range(min(plan, 8)):
                filled = index < done
                colour = tone(row.get("tone", "muted")) if filled else p.hairline
                draw.ellipse((dot_x + index * 17 * s, y + 5 * s,
                              dot_x + index * 17 * s + 10 * s, y + 15 * s), fill=colour)
            _draw_text(draw, dot_x + min(plan, 8) * 17 * s + 10 * s, y + 2 * s, claim or "—",
                       f_mono12, p.text_3)
            if status:
                _draw_text(draw, right, y + 2 * s, status.upper(), _font(SANS_BOLD, 11 * s),
                           tone(row.get("tone", "muted")), align="r", track=0.6 * s)
            y += 28 * s
        draw.line((margin, y + 6 * s, right, y + 6 * s), fill=p.hairline, width=hair)

    # ---------------------------------------------------------------- rotation
    facts = [f for f in (rotation.get("facts") or []) if isinstance(f, dict)]
    assignments = [a for a in (rotation.get("assignments") or []) if isinstance(a, dict)]
    if facts:
        y += 40 * s
        _draw_text(draw, margin, y, "ROTATION", f_sec, p.text, track=1.0 * s)
        caption = str(rotation.get("caption", "")).strip()
        if caption:
            _draw_text(draw, right, y + 2 * s, caption.upper(), f_tiny, p.text_3, align="r")
        y += 30 * s
        slot_w = (right - margin) / max(1, len(facts))
        for index, fact in enumerate(facts):
            fx = margin + index * slot_w
            _draw_text(draw, fx, y, str(fact.get("label", "")).upper(), f_col, p.text_3, track=1.2 * s)
            _draw_text(draw, fx, y + 18 * s, str(fact.get("value", "—")), f_fact,
                       tone(fact.get("tone", "info")))
        y += 50 * s
        if assignments:
            first, second = assignments[0], (assignments[1] if len(assignments) > 1 else {})
            line = f"{first.get('month', '—')} · {first.get('account', '—')} {first.get('role', '')}".strip()
            if second:
                line += f"   ·   {second.get('account', '—')} {second.get('role', '')}".strip()
            _draw_text(draw, margin, y, line, f_tiny, p.text_3)
        draw.line((margin, y + 26 * s, right, y + 26 * s), fill=p.hairline, width=hair)

    # ------------------------------------------------------------------ system
    rows: list[tuple[str, str, str]] = []
    if ledger:
        rows.append(("Claim release", str(ledger.get("release", "—")), tone(ledger.get("release_tone", "warn"))))
        rows.append(("Global release switch", str(ledger.get("switch", "—")), tone(ledger.get("switch_tone", "warn"))))
        rows.append(("Credit-ledger forecast", str(ledger.get("ready", "—")), tone(ledger.get("ready_tone", "warn"))))
    for fact in alerts.get("facts") or []:
        if isinstance(fact, dict):
            rows.append((str(fact.get("label", "")), str(fact.get("value", "—")), tone(fact.get("tone", "info"))))
    warnings = str(alerts.get("warnings", "")).strip()
    if warnings:
        rows.append(("Policy warnings", warnings, p.green if warnings.startswith("0") else p.amber))
    slots = str(ledger.get("slots", "")).strip()
    if slots:
        rows.append(("Slots today", slots, tone(ledger.get("slots_tone", "warn"))))

    if rows:
        y += 46 * s
        _draw_text(draw, margin, y, "SYSTEM", f_sec, p.text, track=1.0 * s)
        y += 28 * s
        for label, value_text, colour in rows:
            _draw_text(draw, margin, y, label, f_small, p.text_2)
            _draw_text(draw, right, y, value_text, _font(SANS_BOLD, 13 * s), colour, align="r")
            y += 25 * s
            draw.line((margin, y, right, y), fill=p.hairline, width=hair)
            y += 10 * s

    footnote = "Claim permission and annual credit-ledger forecasting are separate."
    y += 12 * s
    _draw_text(draw, margin, y, footnote, f_tiny, p.text_3)

    # ------------------------------------------------------------------ footer
    footer_y = height - 92 * s
    draw.line((margin, footer_y, right, footer_y), fill=p.hairline, width=hair)
    _draw_text(draw, margin, footer_y + 14 * s, str(data.get("footer", "")), f_tiny, p.text_3)
    generated = str(data.get("generated", "") or "")
    if generated:
        _draw_text(draw, right, footer_y + 14 * s, generated, f_tiny, p.text_3, align="r")

    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()

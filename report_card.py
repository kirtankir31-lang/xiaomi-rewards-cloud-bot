"""Draw the daily operations report as a dashboard card.

Presentation only. It receives the numbers the text report already shows and
draws them; it never computes, repairs or invents a value, so the picture and
the Telegram text cannot disagree.

Three looks are available so the owner can choose one:

``violet``   dark navy with a violet-to-blue header (metric tiles, account rows)
``emerald``  deep green-teal with a hero points ticker and account tiles
``paper``    light, printable statement look with the hero ticker
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# ------------------------------------------------------------------ tones ---

GREEN = "#22C55E"
AMBER = "#F5A524"
RED = "#F0554B"
BLUE = "#4C8DFF"
VIOLET = "#8B5CF6"
CYAN = "#22D3EE"
TEAL = "#14B8A6"

BASE_TONES = {
    "good": GREEN,
    "warn": AMBER,
    "bad": RED,
    "info": BLUE,
    "brand": VIOLET,
    "calm": CYAN,
    "muted": "#6B7C99",
}


@dataclass(frozen=True)
class Theme:
    bg: str
    panel: str
    panel_alt: str
    border: str
    text: str
    muted: str
    faint: str
    head_from: str
    head_to: str
    track: str
    tones: dict[str, str]


THEMES: dict[str, Theme] = {
    "violet": Theme(
        bg="#0A0F1E",
        panel="#121A2E",
        panel_alt="#17213A",
        border="#233050",
        text="#E9EFFA",
        muted="#8DA0C2",
        faint="#5B6C8C",
        head_from=VIOLET,
        head_to=BLUE,
        track="#1B2540",
        tones=BASE_TONES,
    ),
    "emerald": Theme(
        bg="#04100E",
        panel="#0B1B18",
        panel_alt="#102522",
        border="#1C3A34",
        text="#E8F6F1",
        muted="#8BB0A7",
        faint="#5C7F77",
        head_from="#059669",
        head_to="#0EA5E9",
        track="#122B27",
        tones={**BASE_TONES, "brand": TEAL},
    ),
    "paper": Theme(
        bg="#EEF2F8",
        panel="#FFFFFF",
        panel_alt="#F6F9FE",
        border="#DCE4F0",
        text="#0E1729",
        muted="#45587A",
        faint="#6F82A0",
        head_from="#1E2B45",
        head_to="#33507F",
        track="#E4EAF4",
        tones={
            "good": "#15803D",
            "warn": "#B45309",
            "bad": "#B91C1C",
            "info": "#1D4ED8",
            "calm": "#0E7490",
            "brand": "#6D28D9",
            "muted": "#64748B",
        },
    ),
}

FONT_ROOT = "/usr/share/fonts/truetype/dejavu/"
SANS = (
    FONT_ROOT + "DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
)
SANS_BOLD = (
    FONT_ROOT + "DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
)

WIDTH = 1400


# -------------------------------------------------------------- utilities ---


def _rgb(value: str | tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(value, tuple):
        return value
    value = value.lstrip("#")
    return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _mix(first: str | tuple[int, int, int], second: str | tuple[int, int, int], ratio: float) -> tuple[int, int, int]:
    a, b = _rgb(first), _rgb(second)
    return tuple(round(a[i] + (b[i] - a[i]) * ratio) for i in range(3))  # type: ignore[return-value]


def _font(paths: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont:
    for path in paths:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise RuntimeError("A TrueType font is required to draw the report card.")


def _vertical_gradient(size: tuple[int, int], top: str, bottom: str) -> Image.Image:
    mask = Image.linear_gradient("L").resize(size)
    return Image.composite(Image.new("RGB", size, _rgb(bottom)), Image.new("RGB", size, _rgb(top)), mask)


def _horizontal_gradient(size: tuple[int, int], left: str, right: str) -> Image.Image:
    mask = Image.linear_gradient("L").rotate(270, expand=True).resize(size)
    return Image.composite(Image.new("RGB", size, _rgb(right)), Image.new("RGB", size, _rgb(left)), mask)


def _bar(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    fraction: float,
    colour: str,
    track: str,
) -> None:
    x0, y0, x1, y1 = box
    radius = max(1, (y1 - y0) // 2)
    ImageDraw.Draw(canvas).rounded_rectangle(box, radius=radius, fill=_rgb(track))
    fraction = 0.0 if fraction < 0 else (1.0 if fraction > 1 else fraction)
    filled = round((x1 - x0) * fraction)
    if filled < radius * 2:
        if filled > 0:
            ImageDraw.Draw(canvas).rounded_rectangle(
                (x0, y0, x0 + radius * 2, y1), radius=radius, fill=_rgb(colour)
            )
        return
    piece = _horizontal_gradient((filled, y1 - y0), colour, _mix(colour, "#FFFFFF", 0.30)).convert("RGBA")
    mask = Image.new("L", (filled, y1 - y0), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, filled - 1, y1 - y0 - 1), radius=radius, fill=255)
    canvas.paste(piece, (x0, y0), mask)


# ------------------------------------------------------------------ card ---


def render_card(
    data: dict[str, Any],
    *,
    scale: int = 2,
    theme: str = "violet",
    layout: str = "rows",
) -> bytes:
    """Render the whole report as one PNG card."""
    if type(scale) is not int or scale not in (1, 2):
        raise ValueError("Report render scale must be 1 or 2.")
    if theme not in THEMES:
        raise ValueError(f"Unknown report theme: {theme}")
    if layout not in {"rows", "tiles"}:
        raise ValueError(f"Unknown account layout: {layout}")

    t = THEMES[theme]
    tone_of = lambda name: t.tones.get(str(name), t.tones["info"])  # noqa: E731

    s = scale
    width = WIDTH * s
    margin = 26 * s
    pad = 22 * s
    panel_w = width - 2 * margin
    inner_x = margin + pad
    inner_right = margin + panel_w - pad

    f_brand = _font(SANS_BOLD, 30 * s)
    f_title = _font(SANS_BOLD, 15 * s)
    f_meta = _font(SANS, 14 * s)
    f_label = _font(SANS_BOLD, 12 * s)
    f_value = _font(SANS_BOLD, 34 * s)
    f_name = _font(SANS_BOLD, 19 * s)
    f_small = _font(SANS, 13 * s)
    f_tiny = _font(SANS_BOLD, 11 * s)
    f_row_value = _font(SANS_BOLD, 22 * s)
    f_pill = _font(SANS_BOLD, 13 * s)

    canvas = Image.new("RGBA", (width, 3200 * s), _rgb(t.bg) + (255,))
    draw = ImageDraw.Draw(canvas)

    def section(y: int, number: str, title: str) -> int:
        accent = {"01": BLUE, "02": GREEN, "03": VIOLET, "04": CYAN, "05": AMBER, "06": RED}.get(number, BLUE)
        draw.rounded_rectangle((28 * s, y + 6 * s, 34 * s, y + 28 * s), radius=3 * s, fill=_rgb(accent))
        draw.text((46 * s, y), number, font=_font(SANS_BOLD, 20 * s), fill=_rgb(accent))
        draw.text((86 * s, y), title.upper(), font=_font(SANS_BOLD, 20 * s), fill=_rgb(t.text))
        return y + 38 * s

    y = margin

    # ---- header band --------------------------------------------------
    header_h = 112 * s
    band = _vertical_gradient((panel_w, header_h), t.head_from, t.head_to).convert("RGBA")
    mask = Image.new("L", band.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, panel_w - 1, header_h - 1), radius=18 * s, fill=255)
    canvas.paste(band, (margin, y), mask)

    draw.text((inner_x, y + 22 * s), str(data.get("brand", "XIAOMI REWARDS")), font=f_brand, fill=(255, 255, 255))
    draw.text((inner_x, y + 62 * s), str(data.get("title", "")), font=f_title, fill=(255, 255, 255, 225))
    draw.text((inner_x, y + 84 * s), str(data.get("subtitle", "")), font=f_meta, fill=(255, 255, 255, 195))

    status_text = str(data.get("status_text", ""))
    status_tone = tone_of(data.get("status_tone", "good"))
    pill_w = int(draw.textlength(status_text, font=f_pill)) + 46 * s
    pill_h = 36 * s
    pill_x, pill_y = inner_right - pill_w, y + 26 * s
    plate = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(plate).rounded_rectangle(
        (pill_x, pill_y, inner_right, pill_y + pill_h),
        radius=pill_h // 2,
        fill=(255, 255, 255, 46),
        outline=(255, 255, 255, 120),
        width=1 * s,
    )
    canvas.alpha_composite(plate)
    draw.ellipse((pill_x + 14 * s, pill_y + 13 * s, pill_x + 24 * s, pill_y + 23 * s), fill=_rgb(status_tone))
    draw.text((pill_x + 32 * s, pill_y + 10 * s), status_text, font=f_pill, fill=(255, 255, 255))

    y += header_h + 16 * s

    # ---- optional hero ticker -----------------------------------------
    hero = data.get("headline") or {}
    if hero:
        hero_h = 104 * s
        draw.rounded_rectangle(
            (margin, y, margin + panel_w, y + hero_h), radius=16 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
        )
        draw.text((inner_x, y + 18 * s), str(hero.get("label", "")).upper(), font=f_label, fill=_rgb(t.faint))
        draw.text(
            (inner_x, y + 36 * s),
            str(hero.get("value", "")),
            font=_font(SANS_BOLD, 46 * s),
            fill=_rgb(tone_of(hero.get("tone", "good"))),
        )
        draw.text(
            (inner_x + int(draw.textlength(str(hero.get("value", "")), font=_font(SANS_BOLD, 46 * s))) + 12 * s,
             y + 62 * s),
            str(hero.get("unit", "")),
            font=f_small,
            fill=_rgb(t.muted),
        )
        for index, chip in enumerate(hero.get("chips") or []):
            text = f"{chip.get('label', '')} {chip.get('value', '')}".strip()
            tone = tone_of(chip.get("tone", "info"))
            cw = int(draw.textlength(text, font=f_pill)) + 34 * s
            cx = inner_right - cw - index * 0
            if index == 0:
                cx -= 0
            cy = y + 22 * s + index * 30 * s
            draw.rounded_rectangle((cx, cy, cx + cw, cy + 26 * s), radius=13 * s, fill=_mix(t.panel, tone, 0.18))
            draw.text((cx + 17 * s, cy + 6 * s), text, font=f_pill, fill=_rgb(tone))
        y += hero_h + 16 * s

    # ---- KPI tiles -----------------------------------------------------
    kpis = list(data.get("kpis") or [])
    if kpis:
        cols, gap, tile_h = 3, 14 * s, 102 * s
        tile_w = (panel_w - gap * (cols - 1)) // cols
        rows = (len(kpis) + cols - 1) // cols
        for index, kpi in enumerate(kpis):
            row, col = divmod(index, cols)
            x = margin + col * (tile_w + gap)
            ty = y + row * (tile_h + gap)
            draw.rounded_rectangle(
                (x, ty, x + tile_w, ty + tile_h), radius=14 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
            )
            tone = tone_of(kpi.get("tone", "info"))
            draw.rounded_rectangle((x, ty + 16 * s, x + 4 * s, ty + tile_h - 16 * s), radius=2 * s, fill=_rgb(tone))
            draw.text((x + 22 * s, ty + 18 * s), str(kpi.get("label", "")).upper(), font=f_label, fill=_rgb(t.muted))
            draw.text(
                (x + 22 * s, ty + 34 * s),
                str(kpi.get("value", "—")),
                font=_font(SANS_BOLD, 31 * s),
                fill=_rgb(t.text),
            )
            if kpi.get("detail"):
                draw.text((x + 22 * s, ty + 74 * s), str(kpi["detail"]), font=f_small, fill=_rgb(t.muted))
        y += rows * (tile_h + gap) + 10 * s

    # ---- accounts ------------------------------------------------------
    accounts = list(data.get("accounts") or [])
    if accounts:
        y = section(y, "02", "Account progress")
        if layout == "tiles":
            cols, gap = 3, 14 * s
            tile_w = (panel_w - gap * (cols - 1)) // cols
            tile_h = 104 * s
            rows = (len(accounts) + cols - 1) // cols
            for index, account in enumerate(accounts):
                row, col = divmod(index, cols)
                x = margin + col * (tile_w + gap)
                ty = y + row * (tile_h + gap)
                draw.rounded_rectangle(
                    (x, ty, x + tile_w, ty + tile_h), radius=14 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
                )
                tone = tone_of(account.get("tone", "good"))
                draw.rounded_rectangle((x + 18 * s, ty + 16 * s, x + 62 * s, ty + 40 * s), radius=8 * s, fill=_mix(t.panel, VIOLET, 0.22))
                draw.text((x + 40 * s, ty + 21 * s), str(account.get("slot", "")), font=f_tiny, fill=_rgb(t.muted), anchor="ma")
                draw.text((x + 74 * s, ty + 16 * s), str(account.get("name", "")), font=f_name, fill=_rgb(t.text))
                draw.text((x + 74 * s, ty + 38 * s), str(account.get("state", "")), font=_font(SANS, 11 * s), fill=_rgb(t.faint))
                draw.text(
                    (x + tile_w - 18 * s, ty + 14 * s),
                    f"{int(account.get('balance', 0)):,}",
                    font=_font(SANS_BOLD, 26 * s),
                    fill=_rgb(tone),
                    anchor="ra",
                )
                draw.text(
                    (x + tile_w - 18 * s, ty + 46 * s),
                    f"{int(account.get('left', 0)):,} to go",
                    font=_font(SANS, 11 * s),
                    fill=_rgb(t.faint),
                    anchor="ra",
                )
                fraction = float(account.get("progress", 0.0) or 0.0)
                _bar(
                    canvas,
                    (x + 18 * s, ty + 76 * s, x + tile_w - 18 * s, ty + 84 * s),
                    fraction,
                    AMBER if fraction < 0.12 else GREEN,
                    t.track,
                )
                draw.text((x + 18 * s, ty + 88 * s), f"{fraction * 100:.1f}% of 5,000", font=_font(SANS, 10 * s), fill=_rgb(t.faint))
            y += rows * (tile_h + gap) + 18 * s
        else:
            head_h, row_h = 30 * s, 58 * s
            panel_h = head_h + row_h * len(accounts) + 14 * s
            draw.rounded_rectangle(
                (margin, y, margin + panel_w, y + panel_h), radius=16 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
            )
            bar_x0, bar_x1 = inner_x + 470 * s, inner_x + 830 * s
            draw.text((inner_x + 74 * s, y + 12 * s), "ACCOUNT", font=f_label, fill=_rgb(t.faint))
            draw.text((bar_x0, y + 12 * s), "PROGRESS TO 5,000", font=f_label, fill=_rgb(t.faint))
            draw.text((inner_right, y + 12 * s), "BALANCE", font=f_label, fill=_rgb(t.faint), anchor="ra")
            for index, account in enumerate(accounts):
                ry = y + head_h + index * row_h
                if index % 2 == 1:
                    draw.rounded_rectangle(
                        (inner_x - 8 * s, ry - 2 * s, inner_right + 8 * s, ry + row_h - 6 * s),
                        radius=10 * s,
                        fill=_rgb(t.panel_alt),
                    )
                tone = tone_of(account.get("tone", "good"))
                draw.rounded_rectangle(
                    (inner_x, ry + 12 * s, inner_x + 52 * s, ry + 40 * s), radius=8 * s, fill=_mix(t.panel, VIOLET, 0.22)
                )
                draw.text((inner_x + 26 * s, ry + 18 * s), str(account.get("slot", "")), font=f_tiny, fill=_rgb(t.muted), anchor="ma")
                draw.text((inner_x + 66 * s, ry + 12 * s), str(account.get("name", "")), font=f_name, fill=_rgb(t.text))
                draw.text((inner_x + 66 * s, ry + 34 * s), str(account.get("state", "")), font=f_small, fill=_rgb(t.faint))
                fraction = float(account.get("progress", 0.0) or 0.0)
                _bar(
                    canvas,
                    (bar_x0, ry + 24 * s, bar_x1, ry + 32 * s),
                    fraction,
                    AMBER if fraction < 0.12 else GREEN,
                    t.track,
                )
                draw.text((bar_x1 + 14 * s, ry + 16 * s), f"{fraction * 100:4.1f}%", font=f_small, fill=_rgb(t.muted))
                draw.text(
                    (bar_x1 + 14 * s, ry + 32 * s),
                    f"{int(account.get('left', 0)):,} left",
                    font=_font(SANS, 11 * s),
                    fill=_rgb(t.faint),
                )
                draw.text(
                    (inner_right, ry + 10 * s),
                    f"{int(account.get('balance', 0)):,}",
                    font=f_row_value,
                    fill=_rgb(tone),
                    anchor="ra",
                )
                draw.text((inner_right, ry + 34 * s), "Mi Points", font=_font(SANS, 11 * s), fill=_rgb(t.faint), anchor="ra")
            y += panel_h + 20 * s

    # ---- rotation ------------------------------------------------------
    rotation = data.get("rotation") or {}
    if rotation:
        y = section(y, "03", "Fixed monthly rotation")
        facts = rotation.get("facts") or []
        chips = rotation.get("assignments") or []
        chip_cols, chip_h, chip_gap = 4, 34 * s, 10 * s
        chip_w = (panel_w - pad * 2 - chip_gap * (chip_cols - 1)) // chip_cols
        rows = (len(chips) + chip_cols - 1) // chip_cols
        panel_h = 22 * s + 54 * s + rows * (chip_h + chip_gap) + 10 * s
        draw.rounded_rectangle(
            (margin, y, margin + panel_w, y + panel_h), radius=16 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
        )
        col_w = (panel_w - pad * 2) // max(1, len(facts))
        for i, fact in enumerate(facts):
            fx = inner_x + i * col_w
            draw.text((fx, y + 18 * s), str(fact.get("label", "")).upper(), font=f_label, fill=_rgb(t.faint))
            draw.text(
                (fx, y + 36 * s),
                str(fact.get("value", "—")),
                font=_font(SANS_BOLD, 20 * s),
                fill=_rgb(tone_of(fact.get("tone", "info"))),
            )
        cy = y + 76 * s
        for index, chip in enumerate(chips):
            row, col = divmod(index, chip_cols)
            cx = inner_x + col * (chip_w + chip_gap)
            ccy = cy + row * (chip_h + chip_gap)
            role = str(chip.get("role", ""))
            tone = GREEN if role.lower().startswith("primary") else (CYAN if role.lower().startswith("backup") else t.muted)
            draw.rounded_rectangle(
                (cx, ccy, cx + chip_w, ccy + chip_h),
                radius=10 * s,
                fill=_rgb(t.panel_alt),
                outline=_mix(t.panel_alt, tone, 0.45),
                width=1 * s,
            )
            draw.text((cx + 14 * s, ccy + 9 * s), str(chip.get("month", "")), font=_font(SANS_BOLD, 12 * s), fill=_rgb(t.muted))
            draw.text((cx + 78 * s, ccy + 9 * s), str(chip.get("account", "")), font=_font(SANS_BOLD, 12 * s), fill=_rgb(t.text))
            draw.text(
                (cx + chip_w - 14 * s, ccy + 9 * s), role.upper(), font=_font(SANS_BOLD, 10 * s), fill=_rgb(tone), anchor="ra"
            )
        y += panel_h + 20 * s

    # ---- pace ----------------------------------------------------------
    pace = data.get("pace") or {}
    if pace:
        y = section(y, "04", "Independent weekly pace")
        rows_data = list(pace.get("rows") or [])
        per_col = (len(rows_data) + 1) // 2 if rows_data else 0
        row_h = 40 * s
        panel_h = 30 * s + per_col * row_h + 44 * s
        draw.rounded_rectangle(
            (margin, y, margin + panel_w, y + panel_h), radius=16 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
        )
        draw.text((inner_x, y + 12 * s), str(pace.get("cycle", "")), font=f_label, fill=_rgb(t.faint))
        draw.text((inner_right, y + 12 * s), str(pace.get("review", "")), font=f_label, fill=_rgb(t.faint), anchor="ra")
        gap = 34 * s
        col_w = (panel_w - pad * 2 - gap) // 2
        tick_w = 54 * s
        for index, row in enumerate(rows_data):
            col, within = divmod(index, per_col)
            rx = inner_x + col * (col_w + gap)
            right = rx + col_w
            ry = y + 30 * s + within * row_h
            tone = tone_of(row.get("tone", "info"))
            draw.text((rx, ry + 10 * s), str(row.get("name", "")), font=_font(SANS_BOLD, 13 * s), fill=_rgb(t.text))
            chip_x = rx + 118 * s
            draw.rounded_rectangle((chip_x, ry + 8 * s, chip_x + tick_w, ry + 30 * s), radius=6 * s, fill=_rgb(t.panel_alt))
            draw.text(
                (chip_x + tick_w // 2, ry + 12 * s),
                str(row.get("claim", "")),
                font=_font(SANS_BOLD, 11 * s),
                fill=_rgb(t.muted),
                anchor="ma",
            )
            badge = str(row.get("status", "")).replace("_", " ").upper()
            badge_font = _font(SANS_BOLD, 10 * s)
            badge_w = int(draw.textlength(badge, font=badge_font)) + 20 * s
            badge_x1 = right - 62 * s
            draw.rounded_rectangle(
                (badge_x1 - badge_w, ry + 9 * s, badge_x1, ry + 29 * s), radius=10 * s, fill=_mix(t.panel, tone, 0.18)
            )
            draw.text(((badge_x1 - badge_w + badge_x1) / 2, ry + 13 * s), badge, font=badge_font, fill=_rgb(tone), anchor="ma")
            draw.text((right, ry + 12 * s), "verified", font=_font(SANS, 11 * s), fill=_rgb(t.faint), anchor="ra")
        if pace.get("note"):
            draw.text((inner_x, y + panel_h - 30 * s), str(pace["note"]), font=f_small, fill=_rgb(t.faint))
        y += panel_h + 20 * s

    # ---- ledger --------------------------------------------------------
    ledger = data.get("ledger") or {}
    if ledger:
        y = section(y, "05", "Claim release & credit ledger")
        panel_h = 96 * s
        draw.rounded_rectangle(
            (margin, y, margin + panel_w, y + panel_h), radius=16 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
        )
        facts = [
            ("Daily check-in release", str(ledger.get("release", "—")), tone_of(ledger.get("release_tone", "good"))),
            ("Global release switch", str(ledger.get("switch", "—")), tone_of(ledger.get("switch_tone", "good"))),
            ("Credit-ledger ready", str(ledger.get("ready", "—")), tone_of(ledger.get("ready_tone", "warn"))),
        ]
        col_w = (panel_w - pad * 2) // len(facts)
        for i, (label, value, tone) in enumerate(facts):
            fx = inner_x + i * col_w
            draw.text((fx, y + 20 * s), label.upper(), font=f_label, fill=_rgb(t.faint))
            cw = int(draw.textlength(value, font=f_pill)) + 34 * s
            draw.rounded_rectangle((fx, y + 42 * s, fx + cw, y + 72 * s), radius=15 * s, fill=_mix(t.panel, tone, 0.20))
            draw.text((fx + 17 * s, y + 50 * s), value, font=f_pill, fill=_rgb(tone))
        if ledger.get("note"):
            draw.text((inner_x, y + panel_h - 22 * s), str(ledger["note"]), font=_font(SANS, 11 * s), fill=_rgb(t.faint))
        y += panel_h + 20 * s

    # ---- health --------------------------------------------------------
    alerts = data.get("alerts") or {}
    if alerts:
        y = section(y, "06", "Alerts & system health")
        facts = alerts.get("facts") or []
        panel_h = 118 * s
        draw.rounded_rectangle(
            (margin, y, margin + panel_w, y + panel_h), radius=16 * s, fill=_rgb(t.panel), outline=_rgb(t.border), width=1 * s
        )
        col_w = (panel_w - pad * 2) // max(1, len(facts))
        for i, fact in enumerate(facts):
            fx = inner_x + i * col_w
            tone = tone_of(fact.get("tone", "good"))
            draw.ellipse((fx, y + 26 * s, fx + 9 * s, y + 35 * s), fill=_rgb(tone))
            draw.text((fx + 18 * s, y + 22 * s), str(fact.get("label", "")).upper(), font=f_label, fill=_rgb(t.muted))
            draw.text((fx + 18 * s, y + 40 * s), str(fact.get("value", "—")), font=_font(SANS_BOLD, 19 * s), fill=_rgb(tone))
            if fact.get("detail"):
                draw.text((fx + 18 * s, y + 66 * s), str(fact["detail"]), font=_font(SANS, 11 * s), fill=_rgb(t.faint))
        if alerts.get("note"):
            draw.text((inner_x, y + panel_h - 30 * s), str(alerts["note"]), font=_font(SANS, 12 * s), fill=_rgb(t.muted))
        y += panel_h + 16 * s

    draw.text((width // 2, y + 6 * s), str(data.get("footer", "")), font=_font(SANS, 12 * s), fill=_rgb(t.faint), anchor="ma")
    y += 40 * s

    card = canvas.crop((0, 0, width, min(y, canvas.height)))
    buffer = BytesIO()
    card.convert("RGB").save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()

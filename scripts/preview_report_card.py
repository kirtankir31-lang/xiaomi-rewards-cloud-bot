"""Render design previews of the report card from one saved daily report.

    python scripts/preview_report_card.py --sheet          # all three looks, stacked
    python scripts/preview_report_card.py --theme paper --layout rows
"""

from __future__ import annotations

import argparse
import json
import sys
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import report_card  # noqa: E402

SAMPLE = {
    "brand": "XIAOMI REWARDS",
    "title": "Daily Operations Report",
    "subtitle": "Tuesday, 29 December 2026 · final report",
    "status_text": "9/9 HEALTHY",
    "status_tone": "good",
    "headline": {
        "label": "Fleet balance today",
        "value": "6,680",
        "unit": "Mi Points across nine accounts",
        "tone": "good",
        "chips": [
            {"label": "today", "value": "+90", "tone": "good"},
            {"label": "claims", "value": "9/9", "tone": "info"},
        ],
    },
    "kpis": [
        {"label": "Check-ins", "value": "9/9", "tone": "good", "detail": "0 automatic clicks"},
        {"label": "Browser", "value": "0/9", "tone": "info", "detail": "9 reused sessions"},
        {"label": "Already claimed", "value": "8", "tone": "calm", "detail": "overlap is expected"},
        {"label": "Healthy sessions", "value": "9/9", "tone": "good", "detail": "no expiring session"},
        {"label": "Balance change", "value": "—", "tone": "warn", "detail": "0 of 9 measured"},
        {"label": "Run errors", "value": "0", "tone": "good", "detail": "no failed accounts"},
    ],
    "accounts": [
        {"slot": "A2", "name": "KIRTAN", "balance": 1280, "progress": 0.256, "left": 3720, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A1", "name": "PANAK", "balance": 960, "progress": 0.192, "left": 4040, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A3", "name": "MAYUR", "balance": 690, "progress": 0.138, "left": 4310, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A4", "name": "DEV", "balance": 890, "progress": 0.178, "left": 4110, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A5", "name": "MAHENDRA", "balance": 680, "progress": 0.136, "left": 4320, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A6", "name": "HIRAL", "balance": 530, "progress": 0.106, "left": 4470, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A7", "name": "VITAL", "balance": 550, "progress": 0.110, "left": 4450, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A8", "name": "VIKAS", "balance": 550, "progress": 0.110, "left": 4450, "state": "verified · reused · healthy", "tone": "good"},
        {"slot": "A9", "name": "DHAVAL", "balance": 550, "progress": 0.110, "left": 4450, "state": "verified · reused · healthy", "tone": "good"},
    ],
    "rotation": {
        "facts": [
            {"label": "Status", "value": "NOT STARTED", "tone": "calm"},
            {"label": "Current month", "value": "December 2026", "tone": "info"},
            {"label": "Rotation begins", "value": "2027-06", "tone": "brand"},
            {"label": "First primary", "value": "KIRTAN (A2)", "tone": "good"},
            {"label": "First backup", "value": "PANAK (A1)", "tone": "calm"},
        ],
        "assignments": [
            {"month": "2027-06", "account": "KIRTAN A2", "role": "PRIMARY"},
            {"month": "2027-06", "account": "PANAK A1", "role": "BACKUP"},
            {"month": "2027-07", "account": "MAYUR A3", "role": "BACKUP"},
            {"month": "2027-08", "account": "DEV A4", "role": "BACKUP"},
            {"month": "2027-09", "account": "MAHENDRA A5", "role": "BACKUP"},
            {"month": "2027-10", "account": "HIRAL A6", "role": "BACKUP"},
            {"month": "2027-11", "account": "VITAL A7", "role": "BACKUP"},
            {"month": "2027-12", "account": "VIKAS A8", "role": "BACKUP"},
            {"month": "2028-01", "account": "DHAVAL A9", "role": "BACKUP"},
        ],
    },
    "pace": {
        "cycle": "CYCLE 29-04 JANUARY 2027",
        "review": "NEXT REVIEW 2027-01-05",
        "rows": [
            {"name": "KIRTAN", "claim": "1/7", "status": "AT_RISK", "tone": "warn"},
            {"name": "PANAK", "claim": "1/7", "status": "AT_RISK", "tone": "warn"},
            {"name": "MAYUR", "claim": "1/7", "status": "AT_RISK", "tone": "warn"},
            {"name": "DEV", "claim": "1/7", "status": "ON_TRACK", "tone": "info"},
            {"name": "MAHENDRA", "claim": "1/6", "status": "AHEAD", "tone": "good"},
            {"name": "HIRAL", "claim": "1/6", "status": "AHEAD", "tone": "good"},
            {"name": "VITAL", "claim": "1/6", "status": "AHEAD", "tone": "good"},
            {"name": "VIKAS", "claim": "1/6", "status": "AHEAD", "tone": "good"},
            {"name": "DHAVAL", "claim": "1/6", "status": "AHEAD", "tone": "good"},
        ],
        "note": "Actual versus planned claims stay separate; a TARGET REACHED day never disables the daily activity.",
    },
    "ledger": {
        "release": "RELEASED",
        "release_tone": "good",
        "switch": "ON",
        "switch_tone": "good",
        "ready": "8/9",
        "ready_tone": "warn",
        "note": "Daily claim permission and annual credit-ledger forecasting are separate; claims stay released while forecasting is unverified.",
    },
    "alerts": {
        "facts": [
            {"label": "Session health", "value": "9/9 HEALTHY", "tone": "good", "detail": "Nine accounts checked"},
            {"label": "Account errors", "value": "0 errors | 0 run", "tone": "good", "detail": "no failed accounts"},
            {"label": "Ledger / policy", "value": "0 warnings", "tone": "good", "detail": "no policy drift"},
        ],
        "note": "Only real warnings are listed. Detailed account problems and fleet-level issues are sent separately.",
    },
    "footer": "Xiaomi Rewards · Nine-account operations · Asia/Kolkata",
}

VARIANTS = [
    ("violet", "rows", "A · Violet (dark, metric tiles, account rows)"),
    ("emerald", "tiles", "B · Emerald (dark, points ticker, account tiles)"),
    ("paper", "rows", "C · Paper (light, points ticker, account rows)"),
]


def build_sheet(crops: list[tuple[str, Image.Image]]) -> bytes:
    """Stack previews vertically with a caption bar above each."""
    sheet_w = 1000
    label_h = 44
    gap = 18
    scaled = []
    for caption, image in crops:
        ratio = sheet_w / image.width
        scaled.append((caption, image.resize((sheet_w, int(image.height * ratio)), Image.Resampling.LANCZOS)))

    total_h = sum(label_h + im.height + gap for _, im in scaled)
    sheet = Image.new("RGB", (sheet_w, total_h), (18, 20, 28))
    canvas = ImageDraw.Draw(sheet)
    font = ImageFont.truetype(report_card.FONT_ROOT + "DejaVuSans-Bold.ttf", 22)
    y = 0
    for caption, image in scaled:
        canvas.rectangle((0, y, sheet_w, y + label_h - 8), fill=(30, 34, 46))
        canvas.text((18, y + 9), caption, font=font, fill=(232, 238, 250))
        y += label_h
        sheet.paste(image, (0, y))
        y += image.height + gap
    buffer = BytesIO()
    sheet.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="artifacts/report_card_preview.png")
    parser.add_argument("--scale", type=int, default=1, choices=(1, 2))
    parser.add_argument("--theme", default="violet", choices=sorted(report_card.THEMES))
    parser.add_argument("--layout", default="rows", choices=("rows", "tiles"))
    parser.add_argument("--data", help="Optional JSON file to render instead of the sample")
    parser.add_argument("--sheet", action="store_true", help="Render all three looks into one comparison image")
    args = parser.parse_args()

    data = SAMPLE
    if args.data:
        data = json.loads(Path(args.data).read_text(encoding="utf-8"))

    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)

    if args.sheet:
        crops = []
        for theme, layout, caption in VARIANTS:
            png = report_card.render_card(data, scale=1, theme=theme, layout=layout)
            image = Image.open(BytesIO(png)).convert("RGB")
            crops.append((caption, image.crop((0, 0, image.width, min(image.height, 1260)))))
        payload = build_sheet(crops)
    else:
        payload = report_card.render_card(data, scale=args.scale, theme=args.theme, layout=args.layout)

    out.write_bytes(payload)
    print(f"wrote {out} ({len(payload):,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

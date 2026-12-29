"""Render design previews of the report card from one saved daily report.

    python scripts/preview_report_card.py                        # graphite, 1x
    python scripts/preview_report_card.py --palette ivory --scale 2
    python scripts/preview_report_card.py --sheet                # both palettes stacked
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
    "subtitle": "Tuesday, 29 December 2026 · final report",
    "subtitle_env": "Nine accounts · Asia/Kolkata",
    "status_text": "9/9 HEALTHY",
    "status_tone": "good",
    "headline": {
        "label": "Fleet balance",
        "value": "6,680",
        "unit": "Mi Points across nine accounts",
        "tone": "good",
        "chips": [{"label": "today", "value": "+90", "tone": "good"}],
        "stats": [
            {"label": "Claims", "value": "9/9", "detail": "all signed"},
            {"label": "Sessions", "value": "9/9", "detail": "healthy"},
            {"label": "Errors", "value": "0", "detail": "this run"},
        ],
    },
    "accounts_note": "target 5,000 Mi Points each",
    "accounts": [
        {"slot": "A2", "name": "KIRTAN", "balance": 1280, "progress": 0.256, "left": 3720, "today": 10, "state": "verified · reused"},
        {"slot": "A1", "name": "PANAK", "balance": 960, "progress": 0.192, "left": 4040, "today": 10, "state": "verified · reused"},
        {"slot": "A3", "name": "MAYUR", "balance": 690, "progress": 0.138, "left": 4310, "today": 10, "state": "verified · reused"},
        {"slot": "A4", "name": "DEV", "balance": 890, "progress": 0.178, "left": 4110, "today": 10, "state": "verified · reused"},
        {"slot": "A5", "name": "MAHENDRA", "balance": 680, "progress": 0.136, "left": 4320, "today": 10, "state": "verified · reused"},
        {"slot": "A6", "name": "HIRAL", "balance": 530, "progress": 0.106, "left": 4470, "today": 10, "state": "verified · reused"},
        {"slot": "A7", "name": "VITAL", "balance": 550, "progress": 0.110, "left": 4450, "today": 10, "state": "verified · reused"},
        {"slot": "A8", "name": "VIKAS", "balance": 550, "progress": 0.110, "left": 4450, "today": 10, "state": "verified · reused"},
        {"slot": "A9", "name": "DHAVAL", "balance": 550, "progress": 0.110, "left": 4450, "today": 10, "state": "verified · reused"},
    ],
    "pace": {
        "review": "review 2027-01-05",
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
        "note": "Planned claims and actual claims are tracked separately.",
    },
    "rotation": {
        "caption": "next assignments",
        "facts": [
            {"label": "Current month", "value": "December 2026", "tone": "info"},
            {"label": "Rotation begins", "value": "2027-06", "tone": "brand"},
        ],
        "assignments": [
            {"month": "2027-06", "account": "KIRTAN A2", "role": "PRIMARY"},
            {"month": "2027-06", "account": "PANAK A1", "role": "BACKUP"},
            {"month": "2027-07", "account": "MAYUR A3", "role": "BACKUP"},
            {"month": "2027-08", "account": "DEV A4", "role": "BACKUP"},
        ],
    },
    "ledger": {"release": "RELEASED", "release_tone": "good", "switch": "ON", "ready": "8/9"},
    "alerts": {
        "facts": [
            {"label": "Session health", "value": "9/9 HEALTHY", "tone": "good", "detail": "nine accounts checked"},
            {"label": "Account errors", "value": "0 errors", "tone": "good", "detail": "no failed account"},
        ],
    },
    "footer": "Xiaomi Rewards · nine-account operations · Asia/Kolkata",
    "generated": "generated 29 Dec 2026, 00:09 IST",
}


def build_sheet(crops: list[tuple[str, Image.Image]]) -> bytes:
    """Stack previews vertically with a caption bar above each."""
    sheet_w = 1100
    label_h = 46
    gap = 16
    scaled = []
    for caption, image in crops:
        ratio = sheet_w / image.width
        scaled.append((caption, image.resize((sheet_w, int(image.height * ratio)), Image.Resampling.LANCZOS)))
    total_h = sum(label_h + im.height + gap for _, im in scaled)
    sheet = Image.new("RGB", (sheet_w, total_h), (12, 14, 20))
    canvas = ImageDraw.Draw(sheet)
    font = ImageFont.truetype(report_card.FONT_ROOT + "DejaVuSans-Bold.ttf", 22)
    y = 0
    for caption, image in scaled:
        canvas.rectangle((0, y, sheet_w, y + label_h - 8), fill=(24, 28, 38))
        canvas.text((18, y + 10), caption, font=font, fill=(235, 240, 250))
        y += label_h
        sheet.paste(image, (0, y))
        y += image.height + gap
    buffer = BytesIO()
    sheet.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="artifacts/report_card_preview.png")
    parser.add_argument("--scale", type=int, default=1, choices=(1, 2, 3))
    parser.add_argument("--palette", default="graphite", choices=sorted(report_card.PALETTES))
    parser.add_argument("--data", help="Optional JSON file to render instead of the sample")
    parser.add_argument("--sheet", action="store_true", help="Render both palettes into one comparison image")
    args = parser.parse_args()

    data = SAMPLE
    if args.data:
        data = json.loads(Path(args.data).read_text(encoding="utf-8"))

    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)

    if args.sheet:
        crops = []
        for name in ("graphite", "ivory"):
            png = report_card.render_card(data, scale=1, palette=name)
            image = Image.open(BytesIO(png)).convert("RGB")
            crops.append((f"{name.upper()} · dark" if name == "graphite" else f"{name.upper()} · light", image))
        payload = build_sheet(crops)
    else:
        payload = report_card.render_card(data, scale=args.scale, palette=args.palette)

    out.write_bytes(payload)
    print(f"wrote {out} ({len(payload):,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Generate the app-icon family from knulli-logo.png.

Writes three tracked assets next to the logo:

  knulli-icon.png   1024 px rounded-square icon (window/Dock/desktop icon)
  knulli-icon.ico   16..256 px multi-size ICO (Windows exe icon)
  knulli-icon.icns  Apple ICNS (macOS exe icon), built by hand from PNGs

Run:  .venv/bin/python tools/make_icons.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
LOGO = ROOT / "knulli-logo.png"
SIZE = 1024
BG = (20, 22, 26)          # same dark disc colour as the header badge
BORDER = (46, 51, 58)     # badge rim colour


def base_icon(size: int) -> Image.Image:
    logo = Image.open(LOGO).convert("RGBA")
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    pad = size // 10
    r = size // 5
    # Rounded square (squircle-ish): platforms clip icons to a circle or
    # rounded rect anyway, so the visible shape matches the badge style.
    draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=r,
                           fill=BG, outline=BORDER, width=max(2, size // 256))
    mark = logo.resize((int(size * 0.72), int(size * 0.72 * logo.height / logo.width)),
                       Image.LANCZOS)
    canvas.paste(mark, ((size - mark.width) // 2, (size - mark.height) // 2), mark)
    return canvas


def write_png(path: Path) -> None:
    base_icon(SIZE).save(path)


def write_ico(path: Path) -> None:
    base = base_icon(SIZE)
    sizes = [(16, 16), (32, 32), (64, 64), (128, 128), (256, 256)]
    import io
    blobs = []
    for s in sizes:
        buf = io.BytesIO()
        base.resize(s, Image.LANCZOS).save(buf, format="PNG")
        blobs.append(buf.getvalue())
    # ICO container (PNG payloads are valid inside ICO and understood by
    # Windows Explorer, the taskbar, and every browser). Each entry is 16
    # bytes: width, height, colour count, reserved, planes, bit count,
    # data size, data offset.
    out = bytearray(b"\x00\x00\x01\x00" + len(blobs).to_bytes(2, "little"))
    offset = 6 + 16 * len(blobs)
    for (w, h), blob in zip(sizes, blobs):
        out += bytes([w % 256, h % 256, 0, 0])
        out += (1).to_bytes(2, "little")   # colour planes
        out += (32).to_bytes(2, "little")  # bits per pixel
        out += len(blob).to_bytes(4, "little")
        out += offset.to_bytes(4, "little")
        offset += len(blob)
    for blob in blobs:
        out += blob
    path.write_bytes(bytes(out))


def write_icns(path: Path) -> None:
    """ICNS is 'iCNS' + total length, then 'type' + length + PNG payload."""
    base = base_icon(SIZE)
    entries = []
    for kind, px in ((b"ic07", 128), (b"ic08", 256), (b"ic09", 512), (b"ic10", 1024)):
        import io
        buf = io.BytesIO()
        base.resize((px, px), Image.LANCZOS).save(buf, format="PNG")
        data = buf.getvalue()
        entries.append(kind + len(data).to_bytes(4, "big") + data)
    body = b"".join(entries)
    with open(path, "wb") as fh:
        fh.write(b"iCNS" + (8 + len(body)).to_bytes(4, "big") + body)


if __name__ == "__main__":
    write_png(ROOT / "knulli-icon.png")
    write_ico(ROOT / "knulli-icon.ico")
    write_icns(ROOT / "knulli-icon.icns")
    print("wrote knulli-icon.png / .ico / .icns")

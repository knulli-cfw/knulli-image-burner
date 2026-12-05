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
    """Build the ICNS with Apple's own iconutil.

    The container used to be assembled by hand; that produced a file iconutil
    (and therefore LaunchServices/Finder) would not accept, so the app showed
    a generic icon. Generating an iconset and letting iconutil pack it is the
    supported route and guarantees a valid result. iconutil needs the exact
    filenames below to map each PNG to its icon type.
    """
    import io
    import shutil
    import subprocess
    import tempfile

    base = base_icon(SIZE)
    # iconset filename -> pixel size; iconutil derives the icNS type from it.
    named = {
        "icon_16x16.png": 16, "icon_16x16@2x.png": 32,
        "icon_32x32.png": 32, "icon_32x32@2x.png": 64,
        "icon_128x128.png": 128, "icon_128x128@2x.png": 256,
        "icon_256x256.png": 256, "icon_256x256@2x.png": 512,
        "icon_512x512.png": 512, "icon_512x512@2x.png": 1024,
    }
    with tempfile.TemporaryDirectory() as td:
        iconset = Path(td) / "icon.iconset"
        iconset.mkdir()
        for fname, px in named.items():
            buf = io.BytesIO()
            base.resize((px, px), Image.LANCZOS).save(buf, format="PNG")
            (iconset / fname).write_bytes(buf.getvalue())
        if shutil.which("iconutil") is None:
            raise SystemExit("iconutil not found — this must run on macOS")
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(path)],
                       check=True)


if __name__ == "__main__":
    write_png(ROOT / "knulli-icon.png")
    write_ico(ROOT / "knulli-icon.ico")
    write_icns(ROOT / "knulli-icon.icns")
    print("wrote knulli-icon.png / .ico / .icns")

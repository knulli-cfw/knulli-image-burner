"""KNULLI device model database.

Mirrors board/allwinner/h700/fsoverlay/usr/share/knulli/h700-devices.conf and
h700-panels.conf from the knulli-linux rework. The logo dimension is the panel
resolution used by the boot logo (bootlogo-<WxH>.bmp on the boot partition).
"""

from __future__ import annotations

H700_DEVICES = [
    # slug, display label, class, panel resolution
    ("rg35xx-plus", "Anbernic RG35XX Plus", "35xx", "640x480"),
    ("rg35xx-h", "Anbernic RG35XX H", "35xx", "640x480"),
    ("rg35xx-pro", "Anbernic RG35XX Pro", "35xx", "640x480"),
    ("rg35xx-sp", "Anbernic RG35XX SP", "35xx-sp", "640x480"),
    ("rg40xx-h", "Anbernic RG40XX H", "40xx", "640x480"),
    ("rg40xx-v", "Anbernic RG40XX V", "40xx", "640x480"),
    ("rg34xx", "Anbernic RG34XX", "34xx", "720x480"),
    ("rg34xx-sp", "Anbernic RG34XX SP", "34xx-sp", "720x480"),
    ("rg-sp", "Anbernic RG-SP", "34xx-sp", "720x480"),
    ("rg-cubexx", "Anbernic RG CubeXX", "cubexx", "720x720"),
    ("rg28xx", "Anbernic RG28XX", "28xx", "480x640"),
]

SELECT = "select"  # no model pinned: onboard device switcher decides

# Full knulli device catalog: slug, manufacturer, model, SoC. Slugs match the
# knulli release asset naming (knulli-<chip>-<slug>-<codename>-<date>.img.gz)
# as published in knulli-cfw/knulli-linux releases.
DEVICE_CATALOG = [
    # Allwinner H700 (the board-model pin selector applies to these)
    ("rg35xx-plus", "Anbernic", "RG35XX Plus (2024)", "h700"),
    ("rg35xx-h", "Anbernic", "RG35XX H", "h700"),
    ("rg35xx-sp", "Anbernic", "RG35XX SP", "h700"),
    ("rg35xx-pro", "Anbernic", "RG35XX Pro", "h700"),
    ("rg40xx-h", "Anbernic", "RG40XX H", "h700"),
    ("rg40xx-v", "Anbernic", "RG40XX V", "h700"),
    ("rg34xx", "Anbernic", "RG34XX", "h700"),
    ("rg34xx-sp", "Anbernic", "RG34XX SP", "h700"),
    ("rg-sp", "Anbernic", "RG-SP", "h700"),
    ("rg-cubexx", "Anbernic", "RG CubeXX", "h700"),
    ("rg28xx", "Anbernic", "RG28XX", "h700"),
    # Allwinner A133
    ("trimui-brick", "TrimUI", "Brick", "a133"),
    ("trimui-brick-pro", "TrimUI", "Brick Pro", "a133"),
    ("trimui-smart-pro", "TrimUI", "Smart Pro", "a133"),
    ("powkiddy-v20", "Powkiddy", "V20", "a133"),
    ("powkiddy-v90s", "Powkiddy", "V90S", "a133"),
    ("magicx-zero28", "MagicX", "Zero 28", "a133"),
    ("magicx-zero40", "MagicX", "Zero 40", "a133"),
    ("magicx-xu20", "MagicX", "Xu20", "a133"),
    # TrimUI Smart Pro S (chip named in the release assets)
    ("trimui-smart-pro-s", "TrimUI", "Smart Pro S", "t527"),
    ("helegaly-action-pi", "Generic", "Helegaly Action Pi", "t527"),
    # Rockchip RK3568 / RK3566 (managed identically; see CHIP_FAMILIES)
    ("miyoo-flip", "Miyoo", "Flip", "rk3568"),
    ("powkiddy-x55", "Powkiddy", "X55", "rk3568"),
    ("powkiddy-rgb30", "Powkiddy", "RGB30", "rk3568"),
    ("rg-arc-s", "Anbernic", "RG Arc S", "rk3568"),
    ("rg-arc-d", "Anbernic", "RG ARC D", "rk3568"),
    ("rg-ds", "Anbernic", "RG DS", "rk3568"),
    ("rg-ds-plus", "Anbernic", "RG DS Plus", "rk3568"),
    ("miniloong", "Generic", "Miniloong", "rk3568"),
    # Rockchip RK3576 / RK3128
    ("rg-vita-pro", "Anbernic", "Vita Pro", "rk3576"),
    ("ps5000", "Generic", "PS5000", "rk3128"),
    ("ps7000", "Generic", "PS7000", "rk3128"),
    ("powkiddy-a13", "Powkiddy", "A13", "rk3128"),
    # Rockchip RK3326
    ("r36s", "Generic", "R36S", "rk3326"),
    ("r36pro", "Generic", "R36 Pro", "rk3326"),
    ("r36max", "Generic", "R36 Max", "rk3326"),
    ("g350", "BattleXP", "G350", "rk3326"),
    ("pixel2", "GKD", "Pixel 2", "rk3326"),
    ("magicx-mini-m", "MagicX", "Mini M", "rk3326"),
    ("mymini", "MagicX", "MyMini", "rk3326"),
    ("xf40h", "Generic", "XF40H", "rk3326"),
    ("retro-pixel-pocket", "Generic", "Retro Pixel Pocket", "rk3326"),
    # Qualcomm (SMGEN covers every Snapdragon handheld; SM6115 is its own chip)
    ("rp5", "Retroid", "Pocket 5", "smgen"),
    ("flip2", "Retroid", "Flip 2", "smgen"),
    ("mini", "Retroid", "Mini", "smgen"),
    ("miniv2", "Retroid", "Mini V2", "smgen"),
    ("pocket-classic", "Retroid", "Pocket Classic", "smgen"),
    ("nova", "Retroid", "Nova", "smgen"),
    ("rg55g1", "Anbernic", "RG55G1", "smgen"),
    ("hammer-pro-u", "TrimUI", "Hammer Pro U", "smgen"),
    ("mangmi-air-x", "Mangmi", "Air X", "sm6115"),
    # Allwinner T618
    ("rg-rotate", "Anbernic", "RG Rotate", "t618"),
    # Actions Semi ATM7039: the original RG35XX (2022) — NOT an H700 device;
    # knulli builds it as its own target (board/actions/atm7039/rg35xx). The
    # later "RG35XX (2024)" is a different, H700-based revision.
    ("rg35xx", "Anbernic", "RG35XX (2022)", "atm7039"),
]

# Chips knulli manages identically: an image built for one works on the other,
# so matching treats them as a single family (the global rk3566-rk3568 devel
# image covers every device of both).
CHIP_FAMILIES = {"rk3566": "rk3568"}


def chip_family(chip):
    """Canonical family key for a chip name (rk3566 and rk3568 are one)."""
    return CHIP_FAMILIES.get((chip or "").lower(), (chip or "").lower())


# Release assets whose device token stands for several catalog devices, e.g.
# knulli-a133-trimui-devel covers both TrimUI Bricks. Keys are (chip, token);
# tokens with underscores are normalised to dashes before lookup.
DEVICE_IMAGE_ALIASES = {
    ("a133", "trimui"): ["trimui-brick", "trimui-brick-pro"],
    ("a133", "tsp"): ["trimui-smart-pro"],
    ("a133", "powkiddy"): ["powkiddy-v90s", "powkiddy-v20"],
    ("a133", "magicx"): ["magicx-zero28", "magicx-zero40", "magicx-xu20"],
    # one release misspells the device; both spellings must resolve
    ("t527", "helegany-action-pi"): ["helegaly-action-pi"],
}


def catalog_chip(slug):
    for s, _maker, _model, chip in DEVICE_CATALOG:
        if s == slug:
            return chip
    return None


def asset_covers(asset, slug):
    """True when this image can be flashed to the given catalog device.

    Three cases are covered: a per-device asset whose token equals the slug (or
    an alias entry), a universal board image for the same chip family, and a
    board image whose device token names another chip of the same family — the
    global rk3566-rk3568 devel image is tagged `rk3568` with device `rk3566`.
    """
    chip = (asset.get("chip") or "").lower()
    dev = (asset.get("device") or "").replace("_", "-").lower()
    target = catalog_chip(slug)
    if not dev:
        # universal board image: every device of the same chip family
        return bool(target) and chip_family(chip) == chip_family(target)
    for covered in DEVICE_IMAGE_ALIASES.get((chip, dev), ()):
        if covered == slug:
            return True
    if dev == slug:
        return True
    # a token that is itself a chip name marks a universal board image
    if dev in CHIP_LABELS or dev in CHIP_FAMILIES:
        return bool(target) and chip_family(dev) == chip_family(target)
    return False

CHIP_LABELS = {
    "h700": "Allwinner H700",
    "a133": "Allwinner A133",
    "rk3566": "Rockchip RK3566",
    "rk3568": "Rockchip RK3568",
    "rk3566": "Rockchip RK3566",
    "rk3326": "Rockchip RK3326",
    "rk3128": "Rockchip RK3128",
    "t527": "T527",
    "atm7039": "Actions ATM7039",
}


def architecture(chip):
    return CHIP_LABELS.get((chip or "").lower(), (chip or "unknown").upper())


def device_labels():
    return {slug: label for slug, label, _cls, _logo in H700_DEVICES}


def logo_for(slug):
    for dev_slug, _label, _cls, logo in H700_DEVICES:
        if dev_slug == slug:
            return logo
    return None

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
    ("rg35xx", "Anbernic", "RG35XX (2021)", "h700"),
    ("rg40xx-h", "Anbernic", "RG40XX H", "h700"),
    ("rg40xx-v", "Anbernic", "RG40XX V", "h700"),
    ("rg34xx", "Anbernic", "RG34XX", "h700"),
    ("rg34xx-sp", "Anbernic", "RG34XX SP", "h700"),
    ("rg-sp", "Anbernic", "RG-SP", "h700"),
    ("rg-cubexx", "Anbernic", "RG CubeXX", "h700"),
    ("rg28xx", "Anbernic", "RG28XX", "h700"),
    # Allwinner A133
    ("trimui-brick", "TrimUI", "Brick", "a133"),
    ("trimui-smart-pro", "TrimUI", "Smart Pro", "a133"),
    ("powkiddy-v20", "Powkiddy", "V20", "a133"),
    ("powkiddy-v90s", "Powkiddy", "V90S", "a133"),
    # TrimUI Smart Pro S (chip named in the release assets)
    ("trimui-smart-pro-s", "TrimUI", "Smart Pro S", "t527"),
    # Rockchip
    ("miyoo-flip", "Miyoo", "Flip", "rk3568"),
    ("powkiddy-x55", "Powkiddy", "X55", "rk3568"),
    ("powkiddy-rgb30", "Powkiddy", "RGB30", "rk3568"),
    ("rg-arc-s", "Anbernic", "RG Arc S", "rk3568"),
    ("r36s", "Generic", "R36S", "rk3326"),
    ("g350", "BattleXP", "G350", "rk3326"),
    ("pixel2", "GKD", "Pixel 2", "rk3326"),
    ("magicx-mini-m", "MagicX", "Mini M", "rk3326"),
]

CHIP_LABELS = {
    "h700": "Allwinner H700",
    "a133": "Allwinner A133",
    "rk3568": "Rockchip RK3568",
    "rk3566": "Rockchip RK3566",
    "rk3326": "Rockchip RK3326",
    "rk3128": "Rockchip RK3128",
    "t527": "T527",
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

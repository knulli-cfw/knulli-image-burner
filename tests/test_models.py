"""Device catalog and image-coverage rules."""

from burner.models import DEVICE_CATALOG, asset_covers, catalog_chip, chip_family


def test_original_rg35xx_is_actions_atm7039_not_h700():
    """The 2022 RG35XX runs an Actions Semi ATM7039; only the later XX
    revisions (Plus/H/Pro/SP/2024) are Allwinner H700."""
    assert catalog_chip("rg35xx") == "atm7039"
    h700_slugs = {s for s, _m, _mod, chip in DEVICE_CATALOG if chip == "h700"}
    assert "rg35xx" not in h700_slugs
    # an atm7039 board image must not leak onto H700 devices and vice versa
    atm = {"chip": "atm7039", "device": None, "universal": True}
    assert asset_covers(atm, "rg35xx")
    assert not asset_covers(atm, "rg35xx-plus")
    h700 = {"chip": "h700", "device": None, "universal": True}
    assert not asset_covers(h700, "rg35xx")


def test_chip_family_merges_rk3566_and_rk3568():
    assert chip_family("rk3566") == "rk3568"
    assert chip_family("rk3568") == "rk3568"
    assert chip_family("h700") == "h700"


def test_universal_board_image_covers_its_chip_family():
    uni = {"chip": "h700", "device": None, "universal": True}
    assert asset_covers(uni, "rg35xx-plus")
    assert not asset_covers(uni, "r36s")

    rk = {"chip": "rk3326", "device": "", "universal": True}
    assert asset_covers(rk, "r36pro")
    assert not asset_covers(rk, "rg-ds-plus")


def test_global_rk3566_rk3568_image_covers_both_chips():
    # knulli-rk3568-rk3566-devel: chip token rk3568, device token rk3566
    glob = {"chip": "rk3568", "device": "rk3566"}
    assert asset_covers(glob, "rg-ds-plus")
    assert asset_covers(glob, "miyoo-flip")
    assert not asset_covers(glob, "r36s")


def test_multi_device_aliases():
    trimui = {"chip": "a133", "device": "trimui"}
    assert asset_covers(trimui, "trimui-brick")
    assert asset_covers(trimui, "trimui-brick-pro")
    assert not asset_covers(trimui, "powkiddy-v20")

    magicx = {"chip": "a133", "device": "magicx"}
    assert asset_covers(magicx, "magicx-zero40")

    tsp = {"chip": "a133", "device": "tsp"}
    assert asset_covers(tsp, "trimui-smart-pro")


def test_token_normalisation_and_misspellings():
    # underscores in release tokens normalise to dashes
    a13 = {"chip": "rk3128", "device": "powkiddy_a13"}
    assert asset_covers(a13, "powkiddy-a13")
    # one release misspells helegaly; the canonical slug still matches
    helegany = {"chip": "t527", "device": "helegany-action-pi"}
    assert asset_covers(helegany, "helegaly-action-pi")


def test_per_device_token_matches_only_its_slug():
    rgds = {"chip": "rk3568", "device": "rg-ds"}
    assert asset_covers(rgds, "rg-ds")
    assert not asset_covers(rgds, "rg-ds-plus")

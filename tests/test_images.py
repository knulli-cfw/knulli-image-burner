import hashlib
import os
import pathlib
import tempfile

from burner.images import (
    DownloadError,
    classify_asset,
    download_image,
    local_images,
    sidecar_checksum,
    verify_file,
)


def test_classify_asset():
    chip, device, universal, codename, date = classify_asset(
        "knulli-h700-rg40xx-v-scarab-20260511.img.gz")
    assert (chip, device, universal) == ("h700", "rg40xx-v", False)
    assert (codename, date) == ("scarab", "20260511")
    chip, device, universal, codename, date = classify_asset(
        "knulli-h700-universal-608f2ee-20261201.img.gz")
    assert (chip, device, universal) == ("h700", None, True)
    chip, device, universal, codename, date = classify_asset(
        "knulli-h700-devel-608f2ee-20261201.img.gz")
    assert (chip, device, universal, codename) == ("h700", None, True, "devel")
    chip, _d, universal, _c, _dt = classify_asset(
        "knulli-rk3568-rg-arc-s-scarab-20260510.img.gz")
    assert chip == "rk3568" and not universal
    # knulli-h700-rg35xx-sp-scarab-20260511.img.gz parses the multi-token slug
    chip, device, universal, codename, date = classify_asset(
        "knulli-h700-rg35xx-sp-scarab-20260511.img.gz")
    assert (device, codename, date) == ("rg35xx-sp", "scarab", "20260511")
    # nulli-a133-trimui-brick-scarab-20260511.img.gz
    chip, device, universal, codename, date = classify_asset(
        "knulli-a133-trimui-brick-scarab-20260511.img.gz")
    assert (chip, device, universal) == ("a133", "trimui-brick", False)


def test_version_label():
    from burner.images import version_label
    assert version_label({"codename": "scarab", "date": "20260511",
                          "release": "20260511"}) == "Knulli Scarab (20260511)"
    assert version_label({"codename": "beta", "date": "20261201",
                          "release": ""}) == "Knulli Beta (Internal)"
    assert version_label({"codename": "devel", "release": "internal"}) == \
        "Knulli Dev Preview (Internal)"


def test_local_images_paths_are_absolute():
    """The GUI hands the image path to the elevated flash child, which does not
    inherit the GUI's working directory, so a relative --local-dir must still
    yield absolute paths."""
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "knulli-h700-universal-20261201.img"), "wb") as fh:
            fh.write(b"x")
        original = os.getcwd()
        os.chdir(tmp)
        try:
            found = local_images("knulli-images")  # does not exist -> []
            assert found == []
            imgs = local_images(".")
            assert len(imgs) == 1
            assert os.path.isabs(imgs[0]["path"])
            assert os.path.exists(imgs[0]["path"])
        finally:
            os.chdir(original)


def test_release_type_uses_codename_then_folder_hints():
    from burner.images import release_type

    # codename in the file name wins
    assert release_type("knulli-h700-beta-20260919.img.gz") == "beta"
    assert release_type("knulli-h700-devel-608f2ee-20261201.img") == "development"
    assert release_type("knulli-h700-universal-scarab-20260511.img.gz") == "stable"
    # otherwise the folders it lives in decide: a release codename inside a
    # beta_images/ directory is still a beta build
    assert release_type("knulli-rk3128-powkiddy_a13-scarab-20260511.img.gz",
                        "beta_images") == "beta"
    assert release_type("knulli-a133-magicx-devel-608f2ee-20261202.img.gz",
                        os.path.join("dev_images")) == "development"


def test_local_images_recurses_subdirectories():
    """Beta and dev builds live in their own folders under one root, so a scan
    of the root must find images nested below it."""
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "beta"))
        os.makedirs(os.path.join(tmp, "dev", "deep"))
        for rel in ("knulli-h700-beta-20261201.img.gz",
                    os.path.join("dev", "knulli-h700-devel-20261201.img"),
                    os.path.join("dev", "deep", "knulli-h700-scarab-20260510.img")):
            with open(os.path.join(tmp, rel), "wb") as fh:
                fh.write(b"x")
        # hidden directories stay out of the scan
        os.makedirs(os.path.join(tmp, ".cache"))
        with open(os.path.join(tmp, ".cache", "knulli-h700-hidden-20260101.img"), "wb") as fh:
            fh.write(b"x")

        imgs = local_images(tmp)
        assert sorted(i["name"] for i in imgs) == [
            "knulli-h700-beta-20261201.img.gz",
            "knulli-h700-devel-20261201.img",
            "knulli-h700-scarab-20260510.img"]
        assert all(os.path.isabs(i["path"]) for i in imgs)


def test_local_images_and_sidecar():
    with tempfile.TemporaryDirectory() as tmp:
        data = b"hello knulli\n"
        img = os.path.join(tmp, "knulli-h700-universal-20261201.img")
        with open(img, "wb") as fh:
            fh.write(data)
        with open(img + ".sha256", "w") as fh:
            fh.write(hashlib.sha256(data).hexdigest() + "  knulli-h700-universal-20261201.img\n")
        # a non-image file and a non-knulli image must be ignored
        open(os.path.join(tmp, "notes.txt"), "w").write("x")
        open(os.path.join(tmp, "other.img"), "w").write("x")

        imgs = local_images(tmp)
        assert len(imgs) == 1
        a = imgs[0]
        assert a["sidecar"] == ("sha256", hashlib.sha256(data).hexdigest())
        assert a["universal"] is True
        assert verify_file(img, "sha256", a["sidecar"][1])


def test_download_and_checksum():
    data = b"Z" * 5_000_000
    digest = hashlib.sha256(data).hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.img.gz")
        with open(src, "wb") as fh:
            fh.write(data)
        dest = os.path.join(tmp, "cache", "src.img.gz")

        # as_uri(), not "file://" + src: on Windows the latter yields an
        # invalid URL (the drive letter parses as a host) and urlopen fails.
        path, n = download_image(pathlib.Path(src).as_uri(), dest,
                                 expected=("sha256", digest))
        assert n == len(data)
        assert verify_file(path, "sha256", digest)
        assert not os.path.exists(dest + ".part")


def test_download_resume():
    data = b"abcdefgh" * 100_000
    digest = hashlib.sha256(data).hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.img")
        with open(src, "wb") as fh:
            fh.write(data)
        dest = os.path.join(tmp, "src.img")
        part = dest + ".part"
        # simulate an interrupted download (first third already saved)
        cut = len(data) // 3
        with open(part, "wb") as fh:
            fh.write(data[:cut])
        path, n = download_image(pathlib.Path(src).as_uri(), dest,
                                 expected=("sha256", digest))
        assert n == len(data)
        assert open(path, "rb").read() == data


def test_download_bad_checksum():
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.img")
        with open(src, "wb") as fh:
            fh.write(b"not what you expected")
        dest = os.path.join(tmp, "cache", "src.img")
        try:
            download_image(pathlib.Path(src).as_uri(), dest,
                           expected=("sha256", "0" * 64))
        except DownloadError:
            assert not os.path.exists(dest)
            assert not os.path.exists(dest + ".part")
        else:
            raise AssertionError("checksum check should have failed")


def test_release_list_cache_is_served():
    import json
    import time

    from burner.images import list_release_images

    with tempfile.TemporaryDirectory() as tmp:
        cache = os.path.join(tmp, "releases.json")
        asset = {
            "name": "knulli-h700-rg-cubexx-scarab-20260511.img.gz",
            "url": "https://example.invalid/a.img.gz",
            "size": 10,
            "release": "20260511",
            "chip": "h700",
            "device": "rg-cubexx",
            "universal": False,
            "codename": "scarab",
            "date": "20260511",
            "sidecar": None,
        }
        with open(cache, "w") as fh:
            json.dump({"fetched_at": time.time(), "assets": [asset]}, fh)
        # A fresh cache must be returned without any network access.
        assert list_release_images(cache_path=cache) == [asset]
        # An expired cache triggers a refetch; when the network is unavailable
        # the stale cache is served instead of raising.
        out = list_release_images(cache_path=cache, max_age=0)
        assert isinstance(out, list) and out

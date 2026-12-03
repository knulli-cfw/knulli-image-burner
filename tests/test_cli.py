import pytest

from burner import cli


def test_ensure_unmounted_auto_unmounts(monkeypatch):
    mounts = [("/dev/disk15s1", "/Volumes/KNULLI")]

    def mounted(target):
        return list(mounts)

    def unmount(target):
        out = [m for _d, m in mounts]
        mounts.clear()
        return out

    monkeypatch.setattr(cli, "mounted_devices_for", mounted)
    monkeypatch.setattr(cli, "unmount_device", unmount)
    cli.ensure_unmounted("/dev/disk15")
    assert not mounts
    # file targets are skipped entirely
    assert cli.ensure_unmounted("/tmp/card.bin") is None


def test_ensure_unmounted_exits_when_busy(monkeypatch):
    monkeypatch.setattr(cli, "mounted_devices_for",
                        lambda target: [("/dev/disk15s1", "/Volumes/KNULLI")])
    monkeypatch.setattr(cli, "unmount_device", lambda target: [])
    with pytest.raises(SystemExit):
        cli.ensure_unmounted("/dev/disk15")


def test_resolve_image_url_downloads_to_cache(monkeypatch, tmp_path):
    url = ("https://github.com/knulli-cfw/knulli-linux/releases/download/"
           "20260511/knulli-h700-rg-cubexx-scarab-20260511.img.gz")
    dest = tmp_path / "knulli-h700-rg-cubexx-scarab-20260511.img.gz"

    calls = []

    def fake_download(u, d, expected=None, size_hint=None, progress=None):
        calls.append((u, d, expected, size_hint))
        with open(d, "wb") as fh:
            fh.write(b"imaginary-image")
        return d, 15

    monkeypatch.setattr(cli, "DEFAULT_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "download_image", fake_download)
    monkeypatch.setattr(cli, "list_release_images",
                        lambda: [{"url": url, "size": 15, "sidecar": None}])

    path = cli.resolve_image(url)
    assert path == str(dest)
    assert open(path, "rb").read() == b"imaginary-image"
    assert calls == [(url, str(dest), None, 15)]

    # second time uses the cache, no re-download
    cli.resolve_image(url)
    assert len(calls) == 1


def test_images_command_survives_rate_limit(monkeypatch, capsys):
    import argparse

    import burner.cli as c

    def boom(*a, **k):
        raise OSError("HTTP Error 403: rate limit exceeded")

    monkeypatch.setattr(c, "list_release_images", boom)
    c.cmd_images(argparse.Namespace(local_dir=None, all=True))
    out = capsys.readouterr()
    assert "could not list releases" in out.err
    assert "No images found." in out.out


def test_open_target_retries_when_busy(monkeypatch):
    import builtins
    import os
    import tempfile

    import burner.cli as c

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "t.bin")
        with builtins.open(path, "wb") as fh:
            fh.write(b"seed")

        state = {"n": 0}
        real_open = builtins.open

        def flaky(p, mode="r"):
            state["n"] += 1
            if state["n"] == 1:
                raise OSError(16, "Resource busy")
            return real_open(p, mode)

        monkeypatch.setattr(builtins, "open", flaky)
        fh = c.open_target(path)
        fh.close()
        assert state["n"] == 2  # first attempt busy, second succeeds

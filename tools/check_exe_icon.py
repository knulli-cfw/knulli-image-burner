"""Verify a frozen Windows exe carries a usable icon resource.

PyInstaller embeds the spec's `icon=` file into the PE resource section
(RT_GROUP_ICON + RT_ICON) via UpdateResource; this checks that Windows itself
can see and render it — the same code path Explorer, the taskbar and shortcut
dialogs use. Run after every rebuild:

    python tools/check_exe_icon.py dist/knulli-burner.exe
    python tools/check_exe_icon.py dist/knulli-burner.exe --save-dir C:/tmp/icons

Exit status is 0 when an icon group is present, 1 otherwise. `--save-dir`
additionally writes the extracted large/small icons as PNGs for eyeballing.
Windows-only (uses ExtractIconExW / LoadImageW).
"""
from __future__ import annotations

import argparse
import sys

# The guard must run before the Windows-only ctypes imports below: on Linux/macOS
# `ctypes` exposes neither `wintypes` nor `WINFUNCTYPE`, so importing them first
# would crash with an ImportError instead of reaching the clean message.
if sys.platform != "win32":
    raise SystemExit("this tool only checks Windows executables")

import ctypes
from ctypes import wintypes, WINFUNCTYPE

shell32 = ctypes.windll.shell32
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

ENUMRESPROC = WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.LPARAM)

# 64-bit handles: without explicit restype/argtypes ctypes truncates them to
# c_int and every call fails with a bogus error code.
kernel32.LoadLibraryExW.restype = wintypes.HMODULE
kernel32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE, wintypes.DWORD]
kernel32.EnumResourceNamesW.restype = wintypes.BOOL
kernel32.EnumResourceNamesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p,
                                        ENUMRESPROC, wintypes.LPARAM]
kernel32.FreeLibrary.argtypes = [wintypes.HMODULE]


def icon_group_ids(hmod: int) -> list[int]:
    """RT_GROUP_ICON resource ids Windows can see in the module (best effort)."""
    found: list[int] = []

    def cb(_hm, _type, name, _lp):
        # EnumResNameProc gets (hModule, lpszType, lpszName, lParam); integer
        # names arrive as MAKEINTRESOURCE values.
        if isinstance(name, int) and name < 0x10000:
            found.append(name)
        return True

    kernel32.EnumResourceNamesW(hmod, ctypes.c_void_p(14), ENUMRESPROC(cb), 0)
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("exe", help="path to the frozen knulli-burner.exe")
    ap.add_argument("--save-dir", help="write extracted large/small icons here as PNG")
    args = ap.parse_args()

    shell32.ExtractIconExW.restype = wintypes.UINT
    shell32.ExtractIconExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
                                       ctypes.POINTER(wintypes.HICON),
                                       ctypes.POINTER(wintypes.HICON), wintypes.UINT]

    count = shell32.ExtractIconExW(args.exe, 0, None, None, 0)
    print(f"icon groups in {args.exe}: {count}")
    if not count:
        print("FAIL: no icon resource — the exe will show the generic default")
        return 1

    large = (wintypes.HICON * count)()
    small = (wintypes.HICON * count)()
    got = shell32.ExtractIconExW(args.exe, 0, large, small, count)
    print(f"extracted {got} icon handle(s)")

    hmod = kernel32.LoadLibraryExW(args.exe, None, 0x00000002)  # AS_DATAFILE
    if hmod:
        ids = icon_group_ids(hmod)
        print("RT_GROUP_ICON resource ids:", ids or "(enumeration failed)")
        kernel32.FreeLibrary(ctypes.c_void_p(hmod))

    if args.save_dir:
        import os
        from PIL import Image  # dev-only dependency, same as tools/make_icons.py

        os.makedirs(args.save_dir, exist_ok=True)
        for i in range(count):
            for name, handles in (("large", large), ("small", small)):
                h = handles[i]
                if not h:
                    continue
                out = os.path.join(args.save_dir, f"icon-{name}-{i}.png")
                _save_hicon_png(h, out)
                print("wrote", out)

    print("OK: Windows can see and render the exe icon")
    return 0


def _save_hicon_png(hicon: int, out_path: str) -> None:
    """Render an HICON to PNG via GetIconInfo + GetDIBits."""
    from PIL import Image

    class ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                    ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HBITMAP),
                    ("hbmColor", wintypes.HBITMAP)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 4)]

    user32.GetIconInfo.restype = wintypes.BOOL
    user32.GetIconInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(ICONINFO)]
    gdi32 = ctypes.windll.gdi32
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT,
                                wintypes.UINT, ctypes.c_void_p,
                                ctypes.POINTER(BITMAPINFO), wintypes.UINT]

    ii = ICONINFO()
    if not user32.GetIconInfo(hicon, ctypes.byref(ii)) or not ii.hbmColor:
        raise SystemExit(f"GetIconInfo failed for {out_path}")
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    # width/height come from the bitmap; ask GetDIBits with a top-down 32-bit DIB
    class _BM(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.INT),
                    ("bmHeight", wintypes.INT), ("bmWidthBytes", wintypes.LONG),
                    ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p)]

    bm = _BM()
    gdi32.GetObjectW.restype = ctypes.c_int
    gdi32.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW(ii.hbmColor, ctypes.sizeof(bm), ctypes.byref(bm))
    bmi.bmiHeader.biWidth = bm.bmWidth
    bmi.bmiHeader.biHeight = -bm.bmHeight  # top-down
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    buf = ctypes.create_string_buffer(bm.bmWidth * bm.bmHeight * 4)
    hdc = gdi32.CreateCompatibleDC(None)
    gdi32.GetDIBits(hdc, ii.hbmColor, 0, bm.bmHeight, buf, ctypes.byref(bmi), 0)
    gdi32.DeleteDC(hdc)
    Image.frombytes("RGBA", (bm.bmWidth, bm.bmHeight), buf.raw).save(out_path)


if __name__ == "__main__":
    sys.exit(main())
# -*- coding: utf-8 -*-
"""Windows 窗口捕获：枚举窗口、按句柄抓图（PrintWindow，被遮挡也能抓）。

对 DWM 合成的窗口用 PW_RENDERFULLCONTENT；抓到全黑时回退到屏幕 BitBlt。
"""

from __future__ import annotations

import ctypes
import io
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

PW_RENDERFULLCONTENT = 2
SRCCOPY = 0x00CC0020


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def _window_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _process_name(hwnd: int) -> str:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    try:
        import psutil

        return psutil.Process(pid.value).name()
    except Exception:  # noqa: BLE001
        return ""


def _rect(hwnd: int) -> tuple[int, int]:
    r = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return 0, 0
    return r.right - r.left, r.bottom - r.top


def is_alive(hwnd: int) -> bool:
    """窗口句柄是否还有效（存在且未销毁）。"""
    if not hwnd:
        return False
    return bool(user32.IsWindow(int(hwnd)))


def list_windows(min_width: int = 320, min_height: int = 200) -> list[dict]:
    """列出可见的顶层窗口（带标题、进程名、尺寸）。"""
    result: list[dict] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.IsIconic(hwnd):
            return True
        title = _window_text(hwnd).strip()
        if not title:
            return True
        w, h = _rect(hwnd)
        if w < min_width or h < min_height:
            return True
        result.append(
            {
                "hwnd": int(hwnd),
                "title": title[:80],
                "proc": _process_name(hwnd),
                "width": w,
                "height": h,
            }
        )
        return True

    user32.EnumWindows(_cb, 0)
    result.sort(key=lambda x: (-x["width"] * x["height"]))
    return result


def _grab(hwnd: int, use_printwindow: bool):
    from PIL import Image

    w, h = _rect(hwnd)
    if w <= 0 or h <= 0:
        return None

    hwnd_dc = user32.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    if not mem_dc or not bmp:
        user32.ReleaseDC(hwnd, hwnd_dc)
        return None
    gdi32.SelectObject(mem_dc, bmp)

    try:
        if use_printwindow:
            ok = user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
        else:
            src_dc = user32.GetDC(0)
            ok = gdi32.BitBlt(mem_dc, 0, 0, w, h, src_dc, 0, 0, SRCCOPY)
            user32.ReleaseDC(0, src_dc)
        if not ok:
            return None

        bi = BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = w
        bi.bmiHeader.biHeight = -h  # 负数 = 自上而下
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = 0

        buf = ctypes.create_string_buffer(w * h * 4)
        got = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bi), 0)
        if not got:
            return None
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)


def _is_blank(img) -> bool:
    small = img.convert("L").resize((24, 16))
    px = list(small.getdata())
    return max(px) < 12


def capture_window(hwnd: int, max_width: int = 1024, quality: int = 74) -> bytes | None:
    """抓指定窗口，返回 JPEG 字节；失败返回 None。"""
    img = None
    try:
        img = _grab(hwnd, True)
    except Exception:  # noqa: BLE001
        img = None

    if img is None or _is_blank(img):
        # 很多游戏用独立渲染，PrintWindow 会全黑；退回到"窗口可见时从屏幕抠"
        try:
            alt = _grab(hwnd, False)
        except Exception:  # noqa: BLE001
            alt = None
        if alt is not None and not _is_blank(alt):
            img = alt

    if img is None:
        return None

    w, h = img.size
    if w > max_width:
        img = img.resize((max_width, int(h * max_width / w)))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()

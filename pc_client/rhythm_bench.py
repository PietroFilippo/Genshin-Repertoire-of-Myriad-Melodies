# pc_client/rhythm_bench.py
"""Measure how fast the rhythm detector can actually sample the game.

Read-only: it never sends a key or a click. Run it with Genshin open on
the rhythm minigame (ideally while a song plays, so the numbers include
the game's real GPU load):

    python pc_client/rhythm_bench.py            # 5 s per method
    python pc_client/rhythm_bench.py --seconds 10

It compares two ways of reading the hit-line samples of all six lanes:

  pixel  the detector's method: 6 threads, each GetDC + one GetPixel per
         Y_SAMPLE_OFFSETS entry + ReleaseDC, every KEY_POLL_DELAY_S.
  strip  one thread, one BitBlt of the thin hit-line strip into a DIB
         section, then all 24 samples read from memory.

For each it prints the per-lane sample interval (p50 / p95 / max ms) and
the cost of one capture. A lane interval much above one game frame
(16.7 ms at 60 fps) means fast notes can slip between samples. It also
checks that the strip capture sees the same colours as GetPixel (some
DirectX windows hand BitBlt a black or stale surface).

Why this exists: on a plain desktop DC, GetPixel was measured at ~12 ms
per call and effectively serialised across threads (~320 ms per lane
with 6 lanes), while a strip BitBlt delivered all 24 samples every
~13 ms. The game window's DC can behave very differently, so this
measures it in place.
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import statistics
import sys
import threading
import time

from config import KEYS, KEY_POLL_DELAY_S, Y_SAMPLE_OFFSETS
from game_window import find_game_window, read_game_geometry, scaled_layout
from system_setup import boost_timer, restore_timer, set_dpi_aware

# Private DLL handles: prototypes bound here must not leak onto the
# process-global ctypes.windll functions other modules use.
_user32 = ctypes.WinDLL('user32', use_last_error=True)
_gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)

_user32.GetDC.argtypes = [wt.HWND]
_user32.GetDC.restype = wt.HDC
_user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
_user32.ReleaseDC.restype = ctypes.c_int
_gdi32.GetPixel.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
_gdi32.GetPixel.restype = wt.DWORD
_gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
_gdi32.CreateCompatibleDC.restype = wt.HDC
_gdi32.DeleteDC.argtypes = [wt.HDC]
_gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
_gdi32.SelectObject.restype = wt.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
_gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, wt.HDC, ctypes.c_int, ctypes.c_int,
                          wt.DWORD]
_gdi32.BitBlt.restype = wt.BOOL
_gdi32.GdiFlush.restype = wt.BOOL

CLR_INVALID = 0xFFFFFFFF
SRCCOPY = 0x00CC0020


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [('biSize', wt.DWORD), ('biWidth', wt.LONG),
                ('biHeight', wt.LONG), ('biPlanes', wt.WORD),
                ('biBitCount', wt.WORD), ('biCompression', wt.DWORD),
                ('biSizeImage', wt.DWORD), ('biXPelsPerMeter', wt.LONG),
                ('biYPelsPerMeter', wt.LONG), ('biClrUsed', wt.DWORD),
                ('biClrImportant', wt.DWORD)]


_gdi32.CreateDIBSection.argtypes = [
    wt.HDC, ctypes.POINTER(BITMAPINFOHEADER), wt.UINT,
    ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
_gdi32.CreateDIBSection.restype = wt.HBITMAP


def _summary(values_ms):
    if not values_ms:
        return 'no samples'
    vals = sorted(values_ms)
    p95 = vals[min(len(vals) - 1, int(0.95 * len(vals)))]
    return (f"p50 {statistics.median(vals):6.2f}  p95 {p95:6.2f}  "
            f"max {vals[-1]:6.2f}  (n={len(vals)})")


def bench_pixel(hwnd, cols, hit_y, seconds):
    """The detector's method, 6 concurrent lanes."""
    ys = [hit_y + dy for dy in Y_SAMPLE_OFFSETS]
    stop = threading.Event()
    intervals = {k: [] for k in KEYS}
    costs = {k: [] for k in KEYS}
    failures = {k: 0 for k in KEYS}

    def lane(key, cx):
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(KEY_POLL_DELAY_S)
            t0 = time.perf_counter()
            hdc = _user32.GetDC(hwnd)
            try:
                for y in ys:
                    if _gdi32.GetPixel(hdc, cx, y) == CLR_INVALID:
                        failures[key] += 1
            finally:
                _user32.ReleaseDC(hwnd, hdc)
            t1 = time.perf_counter()
            costs[key].append((t1 - t0) * 1000.0)
            intervals[key].append((t1 - last) * 1000.0)
            last = t1

    threads = [threading.Thread(target=lane, args=(k, cols[i]), daemon=True)
               for i, k in enumerate(KEYS)]
    for t in threads:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in threads:
        t.join(2.0)
    return intervals, costs, failures


class StripGrabber:
    """One BitBlt of the hit-line strip into a persistent DIB section."""

    def __init__(self, hwnd, cols, hit_y):
        self.hwnd = hwnd
        self.x0 = min(cols)
        self.y0 = hit_y + min(Y_SAMPLE_OFFSETS)
        self.w = max(cols) - self.x0 + 1
        self.h = max(Y_SAMPLE_OFFSETS) - min(Y_SAMPLE_OFFSETS) + 1
        self.points = [(cx - self.x0, hit_y + dy - self.y0)
                       for cx in cols for dy in Y_SAMPLE_OFFSETS]
        hdc = _user32.GetDC(hwnd)
        try:
            self.mem = _gdi32.CreateCompatibleDC(hdc)
        finally:
            _user32.ReleaseDC(hwnd, hdc)
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = self.w
        bmi.biHeight = -self.h            # top-down rows
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        if not self.mem:
            raise OSError('CreateCompatibleDC failed')
        bits = ctypes.c_void_p()
        self.bmp = _gdi32.CreateDIBSection(self.mem, ctypes.byref(bmi), 0,
                                           ctypes.byref(bits), None, 0)
        if not self.bmp or not bits.value:
            if self.bmp:
                _gdi32.DeleteObject(self.bmp)
            _gdi32.DeleteDC(self.mem)
            raise OSError('CreateDIBSection failed')
        self.old = _gdi32.SelectObject(self.mem, self.bmp)
        self.buf = (ctypes.c_uint32 * (self.w * self.h)).from_address(
            bits.value)

    def grab(self):
        """Blue value of every (lane, offset) sample, or None on failure."""
        hdc = _user32.GetDC(self.hwnd)
        try:
            ok = _gdi32.BitBlt(self.mem, 0, 0, self.w, self.h, hdc,
                               self.x0, self.y0, SRCCOPY)
        finally:
            _user32.ReleaseDC(self.hwnd, hdc)
        if not ok:
            return None
        _gdi32.GdiFlush()
        buf, w = self.buf, self.w
        # DIB pixels are 0x00RRGGBB: blue is the low byte.
        return [buf[y * w + x] & 0xFF for x, y in self.points]

    def close(self):
        _gdi32.SelectObject(self.mem, self.old)
        _gdi32.DeleteObject(self.bmp)
        _gdi32.DeleteDC(self.mem)


def bench_strip(grabber, seconds):
    intervals, costs, failures = [], [], 0
    end = time.perf_counter() + seconds
    last = time.perf_counter()
    while time.perf_counter() < end:
        time.sleep(KEY_POLL_DELAY_S)
        t0 = time.perf_counter()
        if grabber.grab() is None:
            failures += 1
        t1 = time.perf_counter()
        costs.append((t1 - t0) * 1000.0)
        intervals.append((t1 - last) * 1000.0)
        last = t1
    return intervals, costs, failures


def compare_methods(hwnd, cols, hit_y, grabber, rounds=20):
    """Fraction of samples where strip and GetPixel agree (±8 blue)."""
    agree = total = 0
    for _ in range(rounds):
        strip = grabber.grab()
        if strip is None:
            continue
        hdc = _user32.GetDC(hwnd)
        try:
            pix = [(_gdi32.GetPixel(hdc, cx, hit_y + dy) >> 16) & 0xFF
                   for cx in cols for dy in Y_SAMPLE_OFFSETS]
        finally:
            _user32.ReleaseDC(hwnd, hdc)
        for a, b in zip(strip, pix):
            total += 1
            agree += abs(a - b) <= 8
        time.sleep(0.02)
    return agree, total


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    ap.add_argument('--seconds', type=float, default=5.0,
                    help='measurement time per method (default 5)')
    args = ap.parse_args(argv)

    set_dpi_aware()
    hwnd = find_game_window(verbose=True)
    if not hwnd:
        print("Genshin Impact window not found - open the game first.")
        return 1
    geo = read_game_geometry(hwnd)
    if geo is None:
        print("Game window is minimized or too small - restore it first.")
        return 1
    _region, sx, sy = geo
    cols, hit_y = scaled_layout(sx, sy)
    print(f"lanes x={cols} hit line y={hit_y} offsets={Y_SAMPLE_OFFSETS}")

    boost_timer()
    try:
        print(f"\n[pixel] detector method, 6 lanes, {args.seconds:.0f} s ...")
        intervals, costs, failures = bench_pixel(hwnd, cols, hit_y,
                                                 args.seconds)
        all_iv = [v for k in KEYS for v in intervals[k]]
        all_cost = [v for k in KEYS for v in costs[k]]
        print(f"  lane interval ms : {_summary(all_iv)}")
        print(f"  capture cost ms  : {_summary(all_cost)}")
        print(f"  failed reads     : {sum(failures.values())}")

        print(f"\n[strip] one BitBlt for all lanes, {args.seconds:.0f} s ...")
        try:
            grabber = StripGrabber(hwnd, cols, hit_y)
        except OSError as e:
            print(f"  strip capture unavailable: {e}")
            return 0
        try:
            iv, cost, fails = bench_strip(grabber, args.seconds)
            print(f"  lane interval ms : {_summary(iv)}")
            print(f"  capture cost ms  : {_summary(cost)}")
            print(f"  failed grabs     : {fails}")
            agree, total = compare_methods(hwnd, cols, hit_y, grabber)
            if total:
                print(f"  matches GetPixel : {agree}/{total} samples "
                      f"({100.0 * agree / total:.0f}%)")
        finally:
            grabber.close()
    finally:
        restore_timer()

    frame_ms = 1000.0 / 60.0
    p95 = sorted(all_iv)[int(0.95 * len(all_iv))] if all_iv else 0
    print()
    if p95 > frame_ms:
        print(f"Detector lanes are sampled every {p95:.1f} ms at p95 - slower "
              "than one 60 fps frame. Please share this output.")
    else:
        print(f"Detector lanes are sampled every {p95:.1f} ms at p95 - "
              "faster than one 60 fps frame. Sampling is not the bottleneck.")
    return 0


if __name__ == '__main__':
    sys.exit(main())

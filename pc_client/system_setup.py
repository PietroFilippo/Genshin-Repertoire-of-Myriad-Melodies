# pc_client/system_setup.py
"""Process-wide Windows setup the rhythm runner needs before any
detector thread starts.

- DPI awareness: GDI `GetPixel` calls in the detector use raw pixel
  coords. Without `SetProcessDPIAware` the OS auto-scales them on
  high-DPI displays and the per-key polls land on the wrong pixels.
- Multimedia timer: the per-key polls use `time.sleep(0.005)`. The
  Windows scheduler quantum is ~15.6 ms by default, so without
  `timeBeginPeriod(1)` the 5 ms cadence collapses to ~16 ms and the
  detector misses notes. `timeBeginPeriod` / `timeEndPeriod` are
  reference-counted by the OS so calling them once per UI session is
  fine.
- Macro playback: `precise_playback()` keeps a late input from being our
  own fault for the few seconds a macro runs.
"""
import contextlib
import ctypes
import gc
import sys
import threading


def boost_timer():
    """Boost system timer to 1ms. Returns True if successful."""
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
        return True
    except Exception as e:
        print(f"[warn] timeBeginPeriod failed: {e}")
        return False


def restore_timer():
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass


def set_dpi_aware():
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception as e:
        print(f"[warn] SetProcessDPIAware failed: {e}")


# --- macro playback ----------------------------------------------------------

# How long a busy Python thread may keep the interpreter before another one
# gets a turn. The 5 ms default was the main cause of late macro inputs:
# with the UI thread busy, one input in ten went out 3.7 ms late or worse
# (measured 2026-12-22); at 0.5 ms that is 0.01 ms.
_PLAYBACK_SWITCH_S = 0.0005
_THREAD_PRIORITY_TIME_CRITICAL = 15

_playback_lock = threading.Lock()
_playback_users = 0
_playback_saved = None


def _set_thread_priority(value):
    """Set the calling thread's priority; returns the old one or None."""
    try:
        k32 = ctypes.WinDLL('kernel32')
        k32.GetCurrentThread.restype = ctypes.c_void_p
        k32.GetThreadPriority.argtypes = [ctypes.c_void_p]
        k32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        handle = k32.GetCurrentThread()
        old = k32.GetThreadPriority(handle)
        return old if k32.SetThreadPriority(handle, value) else None
    except Exception:
        return None


@contextlib.contextmanager
def precise_playback():
    """Run the calling thread with as little scheduling delay as we can.

    Raises its Windows priority, shortens Python's thread switch interval
    and holds off garbage collection (a full collection stops every thread
    for tens of ms). The last two are process-wide, so they are counted:
    the first user saves them and the last one puts them back."""
    global _playback_users, _playback_saved
    with _playback_lock:
        if _playback_users == 0:
            _playback_saved = (sys.getswitchinterval(), gc.isenabled())
            sys.setswitchinterval(_PLAYBACK_SWITCH_S)
            gc.disable()
        _playback_users += 1
    old_priority = _set_thread_priority(_THREAD_PRIORITY_TIME_CRITICAL)
    try:
        yield
    finally:
        if old_priority is not None:
            _set_thread_priority(old_priority)
        with _playback_lock:
            _playback_users -= 1
            if _playback_users == 0:
                interval, collecting = _playback_saved
                sys.setswitchinterval(interval)
                if collecting:
                    gc.enable()

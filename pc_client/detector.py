# pc_client/detector.py
#
# Pixel-polling note detector.
#
# The original approach was a complex computer vision engine that converted the screen
# to HSV and used contour shape analysis (circularity, aspect ratio, density) to
# differentiate single taps, double taps, and holds. This was necessary because the 
# game's default (water/blue) theme is highly translucent and visually noisy. When notes
# are hit in the default theme, massive yellow glowing explosions obscure incoming notes,
# leading to complex edge cases (e.g., dropped holds, phantom taps from glow).
#
# By equipping the Hu Tao theme (costs 600 in-game currency), it bypasses
# the need for shape recognition entirely. The Hu Tao theme has a very specific visual 
# property: the hit-line background is a bright, solid color with an extremely high 
# Blue channel value (~230+). 
# 
# When ANY note (tap or hold) passes over the hit line in this theme, it is opaque and 
# completely blocks the background, causing the Blue channel to instantly drop below 200.
# Because of this, it no longer cares *what* shape the note is. It just asks: "Is the 
# background currently being blocked?"
#
# One simple rule handles all note types natively:
#   - pixel_blue < threshold  ->  background blocked (note present) -> KEY_DOWN
#   - pixel_blue >= threshold ->  background visible (note passed)  -> KEY_UP
#
# Taps produce a brief dark flash (quick DOWN/UP). Holds sustain the dark
# pixel (sustained DOWN). Consecutive holds create dark->bright->dark (DOWN->UP->DOWN).
#
# Release hysteresis (hold notes): a held key is released when
# RELEASE_MIN_BRIGHT (2) samples read bright in one poll, or when a single
# bright sample persists SINGLE_BRIGHT_RELEASE_S. The old "any one sample
# bright" rule let a one-frame glint on a single pixel break a hold
# mid-slider. GetPixel failures (CLR_INVALID, which would decode as blue
# 255) never count as bright. See config.py for the reasoning.
#
# Hot-path hygiene: the six key loops never print. Edges are queued and
# printed by the focus thread; per-lane poll-interval stats are summarised
# in the log when the detector stops; an opt-in per-poll CSV trace
# (config.RHYTHM_TRACE / GENSHIN_BOT_RHYTHM_TRACE) records raw samples so
# a missed note can be diagnosed from data.
# Over 400 lines of complex shape-detection logic, lockouts, and timers were 
# removed in favor of this simple, robust binary sensor.
#
# Foreground gate: HID/SendInput keystrokes go to whatever window has
# keyboard focus, and GetPixel happily reads a game that's visible on a
# second monitor while another app is focused — so without a gate the bot
# types "asdjkl" into that other app. One extra thread polls
# GetForegroundWindow every FOCUS_POLL_S and flips a plain bool; the six
# per-key 5 ms loops only read that bool (no extra Win32 calls on the hot
# path). While the game isn't foreground, held keys are released and no
# KEY_DOWN is issued. The debug-viz OpenCV window belongs to OUR process;
# standalone_runner makes it non-activating and hands focus back to the
# game if it ever takes the foreground, because while it's focused the
# gate (correctly) pauses input — keystrokes would land in the viz window,
# not the game.

import collections
import ctypes
import gc
import ctypes.wintypes
import os
import sys
import threading
import time
from pathlib import Path

from config import (KEYS, PIXEL_THRESHOLD, KEY_POLL_DELAY_S, Y_SAMPLE_OFFSETS,
                    RELEASE_MIN_BRIGHT, SINGLE_BRIGHT_RELEASE_S, RHYTHM_TRACE,
                    LOG_KEY_EDGES, GC_FREEZE_DURING_PLAY, MIN_PRESS_S)
from game_window import same_hwnd

_user32 = ctypes.windll.user32
_gdi32 = ctypes.windll.gdi32

_user32.GetDC.argtypes = [ctypes.wintypes.HWND]
_user32.GetDC.restype = ctypes.wintypes.HDC
_user32.ReleaseDC.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int
_gdi32.GetPixel.argtypes = [ctypes.wintypes.HDC, ctypes.c_int, ctypes.c_int]
_gdi32.GetPixel.restype = ctypes.wintypes.DWORD

# Foreground-gate poll interval. Worst-case "keys still flowing into the
# other app" window after an alt-tab is this plus one KEY_POLL_DELAY_S.
FOCUS_POLL_S = 0.05

# GetPixel's failure return. Its "blue byte" is 0xFF, so decoding it as a
# colour would read as bright — a failed read could end a hold. Failed
# reads are ignored instead (no press, no release)...
CLR_INVALID = 0xFFFFFFFF
# ...unless every read of a held lane keeps failing this long (the window
# became unreadable): then the key is released rather than stuck down.
INVALID_HOLD_RELEASE_S = 0.10

# Poll-interval histogram: 1 ms buckets, the last one is ">= 100 ms".
_HIST_BUCKETS = 101
# A poll gap at least this long counts as a stall in the summary.
_STALL_MS = 20
# Below this many polls per lane the stop-time summary isn't worth a line.
_STATS_MIN_POLLS = 100

# Opt-in per-poll trace. Bounded per lane (~20 min at 200 polls/s).
TRACE_ENV = 'GENSHIN_BOT_RHYTHM_TRACE'
TRACE_MAX_ROWS_PER_LANE = 250_000
# Trace row event codes.
_EV_NONE, _EV_DOWN, _EV_UP_BRIGHT, _EV_UP_LONE, _EV_UP_INVALID, \
    _EV_UP_FOCUS, _EV_UP_STOP = range(7)
_EV_NAMES = ('', 'DOWN', 'UP', 'UP_LONE', 'UP_INVALID', 'UP_FOCUS',
             'UP_STOP')


def _blue(colorref):
    # COLORREF layout: 0x00BBGGRR
    return (colorref >> 16) & 0xFF


# GetForegroundWindow / GetWindowThreadProcessId are deliberately left at
# ctypes' default prototypes: `ctypes.windll.user32` is process-global, and
# ui_core's hotkey gate compares GetForegroundWindow's default c_int result
# against a cached HWND. Changing restype here would change it there too.
# So GetForegroundWindow returns a signed c_int while our hwnd may come from
# an HWND-typed FindWindowW (ui.py binds that restype): compare them only
# through game_window.same_hwnd (low 32 bits), never with a raw `==`.


def _foreground_hwnd():
    return _user32.GetForegroundWindow() or 0


# The most recently started NoteDetector that hasn't been stopped — the
# UI's live lane strip reads it via `active_lanes()`. Plain module global:
# set in start(), cleared in stop() only if it still points at that
# detector, so when detectors are recycled (pause/resume, geometry
# rebuild) and two exist briefly, the newest wins.
_active_detector = None


def active_lanes():
    """Live held state of the six lanes, in KEYS order (a s d j k l), from
    the currently running detector; all False when none is running.

    Called by the UI drain every ~50 ms. Lock-free and Win32-free: one
    global read plus six dict lookups of bools the key threads write — it
    adds nothing to the per-key 5 ms loops."""
    det = _active_detector
    if det is None:
        return [False] * len(KEYS)
    pressed = det.pressed
    return [bool(pressed.get(k, False)) for k in KEYS]


def _window_pid(hwnd):
    """Owning process id of `hwnd`, 0 on failure. Doesn't message the
    window, so it can't block on a busy game."""
    if not hwnd:
        return 0
    pid = ctypes.wintypes.DWORD(0)
    try:
        _user32.GetWindowThreadProcessId(ctypes.wintypes.HWND(hwnd),
                                         ctypes.byref(pid))
    except Exception:
        return 0
    return pid.value


def trace_dir():
    """Directory for per-poll traces, or None when tracing is off.

    On when config.RHYTHM_TRACE is True or GENSHIN_BOT_RHYTHM_TRACE is set
    to a truthy value ('1' / 'true' / 'yes' / 'on') — those use the
    default directory, `rhythm_traces` beside ui_settings.json
    (%APPDATA%\\GenshinRhythmBot when frozen, pc_client/ in dev). Any
    other non-empty value is used as the directory itself; '0' / 'false'
    / 'no' / 'off' force tracing off even if the config flag is set."""
    env = os.environ.get(TRACE_ENV, '').strip()
    low = env.lower()
    if low in ('0', 'false', 'no', 'off'):
        return None
    if not env and not RHYTHM_TRACE:
        return None
    if env and low not in ('1', 'true', 'yes', 'on'):
        return Path(env)
    if getattr(sys, 'frozen', False):
        base = os.environ.get('APPDATA')
        root = (Path(base) if base
                else Path.home() / 'AppData' / 'Roaming')
        return root / 'GenshinRhythmBot' / 'rhythm_traces'
    return Path(__file__).parent / 'rhythm_traces'


# --- garbage-collector guard + GC pause telemetry -----------------------------
#
# Refcounted across detectors (pause / resize recycling briefly overlaps
# two): freeze on the first start, unfreeze when the last one stops.
_gc_lock = threading.Lock()
_gc_users = 0
# Pause telemetry, collected by one gc callback while any detector runs:
# {generation: [count, total_ms, max_ms]}. Each detector snapshots it at
# start and reports the difference at stop.
_gc_stats = {0: [0, 0.0, 0.0], 1: [0, 0.0, 0.0], 2: [0, 0.0, 0.0]}
_gc_t0 = [0.0]


def _gc_callback(phase, info):
    if phase == 'start':
        _gc_t0[0] = time.perf_counter()
        return
    ms = (time.perf_counter() - _gc_t0[0]) * 1000.0
    st = _gc_stats.get(info.get('generation', 2))
    if st is not None:
        st[0] += 1
        st[1] += ms
        if ms > st[2]:
            st[2] = ms


def _gc_guard_enter():
    global _gc_users
    with _gc_lock:
        _gc_users += 1
        if _gc_users != 1:
            return
        if _gc_callback not in gc.callbacks:
            gc.callbacks.append(_gc_callback)
        if GC_FREEZE_DURING_PLAY:
            # Before the lane threads start: notes don't arrive in the
            # first moments of a run, and this is the one big collection.
            t0 = time.perf_counter()
            gc.collect()
            gc.freeze()
            print(f"[detector] GC guard: collected in "
                  f"{(time.perf_counter() - t0) * 1000.0:.0f} ms, froze "
                  f"{gc.get_freeze_count()} objects for the run")


def _gc_guard_exit():
    global _gc_users
    with _gc_lock:
        if _gc_users == 0:
            return
        _gc_users -= 1
        if _gc_users:
            return
        if GC_FREEZE_DURING_PLAY:
            gc.unfreeze()
        try:
            gc.callbacks.remove(_gc_callback)
        except ValueError:
            pass


class _LaneStats:
    """Per-lane counters. Written only by that lane's thread; read after
    the thread is joined (stop-time summary)."""

    __slots__ = ('hist', 'invalid', 'glints', 'presses', 'stretched')

    def __init__(self):
        self.hist = [0] * _HIST_BUCKETS
        self.invalid = 0      # GetPixel failures
        self.glints = 0       # lone bright samples ignored during a hold
        self.presses = 0
        self.stretched = 0    # presses held up to MIN_PRESS_S

    def percentile(self, q):
        total = sum(self.hist)
        if not total:
            return 0
        target = q * total
        seen = 0
        for ms, n in enumerate(self.hist):
            seen += n
            if seen >= target:
                return ms
        return _HIST_BUCKETS - 1

    def max_ms(self):
        for ms in range(_HIST_BUCKETS - 1, -1, -1):
            if self.hist[ms]:
                return ms
        return 0


class NoteDetector:
    def __init__(self, hwnd, column_centers, hit_line_y, controller, pid=0):
        """
        Args:
            hwnd: HWND of the game window (used for GetDC and for the
                foreground gate — input pauses while it isn't focused).
            column_centers: list of 6 X-coords in client-area coordinates.
            hit_line_y: Y-coord of hit line in client-area coordinates.
            controller: ArduinoHIDController instance — key_down/key_up
                are called from worker threads (the controller already
                serializes serial writes via its internal write lock).
            pid: the game process the run is anchored to (runners pass
                it); 0 = read it from `hwnd` at start(). The foreground
                gate only accepts windows of this process.
        """
        self.hwnd = hwnd
        self._anchor_pid = pid or 0
        self.column_centers = column_centers
        self.hit_line_y = hit_line_y
        self.controller = controller
        self.threshold = PIXEL_THRESHOLD
        self.poll_delay = KEY_POLL_DELAY_S
        self.y_offsets = list(Y_SAMPLE_OFFSETS)
        self.release_min_bright = RELEASE_MIN_BRIGHT
        self.single_bright_release_s = SINGLE_BRIGHT_RELEASE_S
        self.min_press_s = MIN_PRESS_S
        # Edges queued by the key loops, printed by the focus thread
        # (deque append / popleft are thread-safe).
        self._edges = collections.deque()
        self._stats = {key: _LaneStats() for key in KEYS}
        self._trace_dir = trace_dir()
        self._trace = None
        self._t0 = 0.0
        self._stats_reported = False
        self._log_edges = LOG_KEY_EDGES
        self._gc_entered = False
        self._gc_base = None
        # Focus-thread heartbeat: a pure-Python 50 ms loop. A stall here
        # too means the whole process froze (GIL: GC or another thread);
        # lanes stalling alone points at the GDI / screen-read path.
        self._hb_stalls = 0
        self._hb_max_ms = 0.0

        self._stop = threading.Event()
        self._threads = []
        # Per-key state - read by debug visualization in main thread.
        self.pressed = {key: False for key in KEYS}
        # Foreground gate — written only by the focus thread, read (plain
        # attribute load, no lock, no Win32) by the six key loops.
        self._game_focused = False
        self._game_pid = 0

    def start(self):
        global _active_detector
        self._stop.clear()
        _active_detector = self
        if not self._gc_entered:
            self._gc_entered = True
            _gc_guard_enter()
        self._gc_base = {g: list(v) for g, v in _gc_stats.items()}
        self._t0 = time.perf_counter()
        if self._trace_dir is not None:
            self._trace = {
                key: collections.deque(maxlen=TRACE_MAX_ROWS_PER_LANE)
                for key in KEYS}
            print(f"[detector] per-poll trace ON -> {self._trace_dir}")
        # Resolve the initial focus state synchronously so the key loops
        # never see a stale default before the focus thread's first tick.
        self._game_pid = self._anchor_pid or _window_pid(self.hwnd)
        focused = self._is_game_foreground()
        self._game_focused = bool(focused)
        if not self._game_focused:
            print("[detector] game not focused — input paused until "
                  "Genshin is the foreground window")
        ft = threading.Thread(target=self._focus_loop, daemon=True,
                              name="detect-focus")
        ft.start()
        self._threads.append(ft)
        for i, key in enumerate(KEYS):
            cx = self.column_centers[i]
            t = threading.Thread(
                target=self._key_loop,
                args=(key, cx),
                daemon=True,
                name=f"detect-{key}",
            )
            t.start()
            self._threads.append(t)

    def stop(self):
        global _active_detector
        self._stop.set()
        # Unregister first so the lane strip goes dark immediately instead
        # of showing stale lanes during the joins. Only if we're still the
        # newest — a replacement may already have registered itself.
        if _active_detector is self:
            _active_detector = None
        for t in self._threads:
            t.join(timeout=0.5)
        lingering = any(t.is_alive() for t in self._threads)
        self._threads.clear()
        # Safety: release any key still down. Threads in mid-press exit
        # via the `_stop` check inside their inner loop and fire KEY_UP
        # themselves, but the controller-level all-keys-up in close()
        # is the final fallback.
        for key in list(self.pressed.keys()):
            if self.pressed[key]:
                self.controller.key_up(key)
                self.pressed[key] = False
        self._flush_edges()
        self._report_stats()
        if lingering:
            # A lane outlived its join and may still append to the trace
            # deques — don't iterate them under its feet.
            if self._trace:
                print("[detector] trace skipped: a lane thread is still "
                      "running")
            self._trace = None
        self._dump_trace()
        if self._gc_entered:
            self._gc_entered = False
            _gc_guard_exit()

    # --- logging / diagnostics (never on the key-loop hot path) -----------

    def _flush_edges(self):
        edges = self._edges
        log = self._log_edges
        while edges:
            try:
                ts, key, kind = edges.popleft()
            except IndexError:
                break
            if log:
                print(f"[{ts:.3f}] {key.upper()} {kind}")

    def _report_stats(self):
        # Once per detector (stop() may run twice: runner + cleanup).
        if self._stats_reported:
            return
        self._stats_reported = True
        stats = self._stats
        polls = min(sum(st.hist) for st in stats.values())
        if polls < _STATS_MIN_POLLS:
            return
        lanes = ' '.join(
            f"{k}={stats[k].percentile(0.5)}/{stats[k].percentile(0.95)}/"
            f"{stats[k].max_ms()}" for k in KEYS)
        invalid = sum(st.invalid for st in stats.values())
        glints = sum(st.glints for st in stats.values())
        presses = sum(st.presses for st in stats.values())
        stretched = sum(st.stretched for st in stats.values())
        # A gap this long is > 1 frame with no sample at all: a note can
        # be pressed late or skipped. The worst lane's count is shown —
        # a process-wide freeze hits every lane at once.
        stalls = max(sum(st.hist[_STALL_MS:]) for st in stats.values())
        print(f"[detector] poll interval ms p50/p95/max: {lanes}")
        print(f"[detector] {presses} presses ({stretched} held to the "
              f"{self.min_press_s * 1000:.0f} ms minimum); {glints} single-pixel "
              f"glints ignored during holds; {invalid} failed pixel reads; "
              f"{stalls} stalls >= {_STALL_MS} ms")
        worst = max(stats[k].percentile(0.95) for k in KEYS)
        base = self._gc_base or {}
        gcs = []
        for g in (0, 1, 2):
            n0, t0, _ = base.get(g, (0, 0.0, 0.0))
            n, t, mx = _gc_stats[g]
            if n - n0:
                gcs.append(f"gen{g} x{n - n0} max {mx:.0f} ms")
        print(f"[detector] process heartbeat: {self._hb_stalls} stalls "
              f">= {_STALL_MS} ms (max {self._hb_max_ms:.0f} ms); GC: "
              f"{', '.join(gcs) if gcs else 'none'}"
              f"{' (frozen)' if GC_FREEZE_DURING_PLAY else ''}")
        if worst >= 15:
            print("[detector] WARNING: lanes are sampled slower than one "
                  "game frame (p95 >= 15 ms) — fast notes can be missed. "
                  "Close overlays / screen recorders, or check CPU load.")

    def _dump_trace(self):
        trace, self._trace = self._trace, None
        if not trace or self._trace_dir is None:
            return
        offsets = list(self.y_offsets)
        meta = (f"# threshold={self.threshold} y_offsets={offsets} "
                f"hit_line_y={self.hit_line_y} "
                f"columns={list(self.column_centers)} "
                f"release_min_bright={self.release_min_bright} "
                f"single_bright_release_s={self.single_bright_release_s} "
                f"poll_delay_s={self.poll_delay}")
        name = time.strftime('rhythm_trace_%Y%m%d_%H%M%S') + \
            f"_{id(self) & 0xFFFF:04x}.csv"
        path = Path(self._trace_dir) / name
        t0 = self._t0

        def write():
            try:
                rows = []
                for key, lane_rows in trace.items():
                    for row in lane_rows:
                        rows.append((row[0], key) + row[1:])
                if not rows:
                    return
                rows.sort(key=lambda r: r[0])
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, 'w', encoding='utf-8', newline='') as f:
                    f.write(meta + '\n')
                    f.write('t_ms,lane,held,event,'
                            + ','.join(f"b{dy}" for dy in offsets) + '\n')
                    for t, key, held, ev, *vals in rows:
                        blues = ','.join(
                            '-1' if v == CLR_INVALID else str(_blue(v))
                            for v in vals)
                        f.write(f"{(t - t0) * 1000.0:.2f},{key},{held},"
                                f"{_EV_NAMES[ev]},{blues}\n")
                print(f"[detector] trace saved: {path} ({len(rows)} polls)")
            except Exception as e:
                print(f"[detector] trace write failed: {e}")

        # Off the caller's thread (flatten, sort and write): a long song is
        # ~100k+ rows, and stop() sits on the pause / resize / album
        # hand-off path. Non-daemon so a CLI exit right after a run still
        # gets its file; the lane threads are joined, so nothing appends.
        threading.Thread(target=write, name='detect-trace-dump',
                         daemon=False).start()

    # --- foreground gate ----------------------------------------------------

    def _is_game_foreground(self):
        """True if Genshin (or another window owned by the game process,
        e.g. an in-game overlay) is foreground, False if some other app
        is, None if there is no foreground window right now (transient,
        mid alt-tab). Runs on the focus thread (and once in start()),
        never on the per-key hot path."""
        fg = _foreground_hwnd()
        if not fg:
            return None
        if same_hwnd(fg, self.hwnd):
            # Recycled-HWND guard: if Genshin closed and Windows handed
            # its handle to another app's window, the owning PID differs.
            # Only a KNOWN mismatch rejects — an unknown PID (lookup
            # failed) keeps the HWND-only answer, so a failed lookup can
            # never lock the real game out (same rule as ui_core's gate).
            if self._game_pid:
                live = _window_pid(fg)
                if live and live != self._game_pid:
                    return False
            return True
        if self._game_pid and _window_pid(fg) == self._game_pid:
            return True
        return False

    def _focus_loop(self):
        last = time.perf_counter()
        while not self._stop.wait(FOCUS_POLL_S):
            now = time.perf_counter()
            late_ms = (now - last - FOCUS_POLL_S) * 1000.0
            last = now
            if late_ms >= _STALL_MS:
                self._hb_stalls += 1
            if late_ms > self._hb_max_ms:
                self._hb_max_ms = late_ms
            self._flush_edges()
            try:
                focused = self._is_game_foreground()
            except Exception:
                continue
            if focused is None:
                # No foreground window (alt-tab in flight) — keep the last
                # state rather than flapping a held note on a transient.
                continue
            if focused == self._game_focused:
                continue
            self._game_focused = focused
            if focused:
                print("[detector] game regained focus — resuming input")
            else:
                print("[detector] game lost focus — pausing input")

    def _key_loop(self, key, cx):
        """One lane: poll the hit-line strip, press on all-dark, release
        per the hysteresis rule (module header / config.py).

        Hot path: local-bound Win32 calls, no prints, no locks, no Win32
        focus calls — the focus thread owns `_game_focused`."""
        delay = self.poll_delay
        hwnd = self.hwnd
        threshold = self.threshold
        ys = tuple(self.hit_line_y + dy for dy in self.y_offsets)
        n_samples = len(ys)
        min_bright = max(1, min(int(self.release_min_bright), n_samples))
        lone_s = self.single_bright_release_s
        min_press = self.min_press_s
        get_dc = _user32.GetDC
        release_dc = _user32.ReleaseDC
        get_pixel = _gdi32.GetPixel
        perf = time.perf_counter
        wall = time.time
        sleep = time.sleep
        stop = self._stop
        edges = self._edges
        controller = self.controller
        pressed = self.pressed
        st = self._stats[key]
        hist = st.hist
        top = _HIST_BUCKETS - 1
        trace = self._trace
        trace_append = trace[key].append if trace else None

        held = False
        down_at = 0.0         # perf time of the current press
        lone_since = 0.0      # start of the current lone-bright run (0: none)
        lone_idx = -1         # which offset that run is on
        invalid_since = 0.0   # start of the current failed-read run (0: none)
        last = perf()

        while not stop.is_set():
            sleep(delay)
            now = perf()
            gap = int((now - last) * 1000.0 + 0.5)
            last = now
            hist[gap if gap < top else top] += 1

            # Foreground gate: never press (and stop holding) while another
            # app has focus.
            if not self._game_focused:
                if held:
                    controller.key_up(key)
                    held = False
                    pressed[key] = False
                    lone_since = invalid_since = 0.0
                    edges.append((wall(), key, 'UP'))
                    if trace_append is not None:
                        trace_append((now, 0, _EV_UP_FOCUS)
                                     + (CLR_INVALID,) * n_samples)
                continue

            bright = 0
            invalid = 0
            bright_idx = -1       # index of the last bright offset
            vals = None
            hdc = get_dc(hwnd)
            try:
                if trace_append is not None:
                    vals = tuple(get_pixel(hdc, cx, y) for y in ys)
                    for i, c in enumerate(vals):
                        if c == CLR_INVALID:
                            invalid += 1
                        elif (c >> 16) & 0xFF >= threshold:
                            bright += 1
                            bright_idx = i
                elif not held:
                    # Press check: stop at the first sample that isn't dark.
                    for y in ys:
                        c = get_pixel(hdc, cx, y)
                        if c == CLR_INVALID:
                            invalid += 1
                            break
                        if (c >> 16) & 0xFF >= threshold:
                            bright += 1
                            break
                else:
                    for i in range(n_samples):
                        c = get_pixel(hdc, cx, ys[i])
                        if c == CLR_INVALID:
                            invalid += 1
                        elif (c >> 16) & 0xFF >= threshold:
                            bright += 1
                            bright_idx = i
                            if bright >= min_bright:
                                break
            finally:
                release_dc(hwnd, hdc)
            if invalid:
                st.invalid += invalid

            event = _EV_NONE
            if not held:
                if not bright and not invalid and self._game_focused:
                    controller.key_down(key)
                    held = True
                    down_at = now
                    pressed[key] = True
                    st.presses += 1
                    lone_since = invalid_since = 0.0
                    edges.append((wall(), key, 'DOWN'))
                    event = _EV_DOWN
            else:
                if bright >= min_bright:
                    event = _EV_UP_BRIGHT
                elif bright:
                    # Lone bright sample: a glint unless the SAME offset
                    # stays bright (a glint hopping between offsets
                    # restarts the run).
                    if not lone_since or bright_idx != lone_idx:
                        if lone_since:
                            st.glints += 1
                        lone_since = now
                        lone_idx = bright_idx
                    elif now - lone_since >= lone_s - 1e-6:
                        event = _EV_UP_LONE
                elif lone_since:
                    st.glints += 1
                    lone_since = 0.0
                # Release on failed reads only when the lane is entirely
                # unreadable — valid dark samples still confirm the hold.
                if invalid == n_samples:
                    if not invalid_since:
                        invalid_since = now
                    elif (event == _EV_NONE and
                          now - invalid_since >= INVALID_HOLD_RELEASE_S - 1e-6):
                        event = _EV_UP_INVALID
                else:
                    invalid_since = 0.0
                if event != _EV_NONE:
                    # Minimum press: a note that crossed the strip in about
                    # one frame must still be held long enough for the
                    # game to sample it. Sleeping here only pauses this
                    # lane, which is releasing anyway (the next note in a
                    # lane is >= 35 ms away in practice).
                    short = min_press - (perf() - down_at)
                    if short > 0 and not stop.is_set():
                        st.stretched += 1
                        sleep(short)
                    controller.key_up(key)
                    held = False
                    pressed[key] = False
                    lone_since = invalid_since = 0.0
                    edges.append((wall(), key, 'UP'))

            if trace_append is not None:
                trace_append((now, int(held), event) + vals)

        if held:
            controller.key_up(key)
            pressed[key] = False
            edges.append((wall(), key, 'UP'))
            if trace_append is not None:
                trace_append((perf(), 0, _EV_UP_STOP)
                             + (CLR_INVALID,) * n_samples)

# pc_client/ui_core.py
"""
UI-agnostic logic shared by any front-end. Holds the bot orchestration
(`BotController`), keybind plumbing (`KeybindManager`), settings
persistence, admin check, foreground gate, and a thread-safe
stdout/stderr queue redirector. The PyWebView entry point in `ui.py`
consumes this module; no Tk dependency.

Admin elevation is now handled by the PyInstaller-embedded UAC manifest
(`uac-admin`), so the runtime no longer self-elevates. Dev launches via
`python ui.py` show a warning message box if not admin.
"""
import contextlib
import ctypes
import ctypes.wintypes
import inspect
import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

import keyboard
import mouse

from album import AlbumRunner
from config import (ALBUM_DIFFICULTY, ALBUM_SONG_COUNT, GAME_WINDOW_TITLE,
                    INPUT_BACKEND_DEFAULT, KEYS, UI_KEYBINDS_DEFAULT)
from config import ALBUM_DIFFICULTY_COORDS
from macro_checks import check_events, hotkey_clashes, pressed_inputs
from macro_engine import LATE_MS, MacroEngine
from macro_runs import (BAD, FILE_NAME as RUN_TALLY_FILE, GOOD, RESULTS,
                        RunTally, macro_key)
from standalone_runner import run_standalone
from system_setup import boost_timer, restore_timer, set_dpi_aware


APP_VERSION = '1.7.0-beta'
# Bumped by hand on every build that goes to the user. Printed at startup
# and stamped into the window title so "which build is running" is never
# a guess — a whole debugging round was lost to that ambiguity.
UI_WINDOW_TITLE = 'Genshin Rhythm Bot'
MACRO_SLOT_COUNT = 18


def is_frozen():
    """True when running from a PyInstaller bundle."""
    return getattr(sys, 'frozen', False)


def _appdata_settings_dir():
    """`%APPDATA%\\GenshinRhythmBot` (Roaming). Falls back to
    `~/AppData/Roaming/GenshinRhythmBot` if APPDATA is unset."""
    base = os.environ.get('APPDATA')
    if base:
        return Path(base) / 'GenshinRhythmBot'
    return Path.home() / 'AppData' / 'Roaming' / 'GenshinRhythmBot'


def settings_path():
    """User-writable settings file. For the bundled .exe, live under
    `%APPDATA%\\GenshinRhythmBot` so the download folder stays clean and
    settings survive a re-extract / move of the .exe. For dev launches,
    sit next to the source script (gitignored)."""
    if is_frozen():
        path = _appdata_settings_dir() / 'ui_settings.json'
        _migrate_legacy_settings(path)
        return path
    return Path(__file__).parent / 'ui_settings.json'


def _migrate_legacy_settings(new_path):
    """One-shot move: pre-AppData builds wrote `ui_settings.json` next to
    the .exe. If that legacy file exists and the new location does not,
    move it so existing users keep their keybinds without re-binding."""
    try:
        legacy = Path(sys.executable).parent / 'ui_settings.json'
        if legacy.exists() and not new_path.exists():
            new_path.parent.mkdir(parents=True, exist_ok=True)
            legacy.replace(new_path)
            print(f"[ui] migrated settings: {legacy} -> {new_path}")
    except Exception as e:
        print(f"[ui] settings migration skipped: {e}")


# MessageBoxW flags.
_MB_OK = 0x0
_MB_ICONWARNING = 0x30


# --- admin check ------------------------------------------------------------
#
# Genshin Impact's anti-cheat (mhyprot) blocks low-level keyboard hooks
# coming from non-elevated processes. Without admin, the `keyboard`
# package's hotkeys silently drop while Genshin owns the foreground.
# The bundled .exe carries a `requireAdministrator` manifest so UAC fires
# on launch — by the time we reach Python, we are guaranteed admin. For
# dev launches (`python ui.py`) we just check + warn.

def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _message_box(text, title, flags=_MB_ICONWARNING | _MB_OK):
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, flags)
    except Exception:
        pass


def warn_if_not_admin():
    """Surface a native message box if we're not running as admin. The
    bundled .exe never reaches this path (manifest enforces elevation).
    Dev launches without admin still get a visible warning."""
    if is_admin():
        return
    _message_box(
        "Not running as administrator — Genshin's anti-cheat blocks "
        "hotkeys from non-admin processes, so the configured hotkeys "
        "will not work while the game is focused.\n\n"
        "Close this window and relaunch as administrator (right-click "
        "the launcher → \"Run as administrator\").\n\n"
        "The UI buttons still respond, but the game runs elevated, so "
        "Windows also blocks Software-backend keypresses and clicks "
        "from reaching it: the bot and macros will appear to run while "
        "the game ignores them. (The Arduino backend sends real USB "
        "input and is not affected by this — hotkeys still are.)",
        'Administrator required')


# Action names — used as dict keys in keybinds + UI labels.
ACTION_START_STOP = 'start_stop'
ACTION_PAUSE = 'pause'
ACTION_DEBUG = 'debug'
ACTION_MACRO_RECORD = 'macro_record'
ACTION_MACRO_PLAY = 'macro_play'
ACTION_MACRO_STOP = 'macro_stop'
ACTION_MACRO_SAVE = 'macro_save'
ACTION_MACRO_LOAD = 'macro_load'
ACTION_MACRO_GOOD = 'macro_good'
ACTION_MACRO_BAD = 'macro_bad'
ACTION_LABELS = {
    ACTION_START_STOP:   'Start / Stop',
    ACTION_PAUSE:        'Pause / Resume',
    ACTION_DEBUG:        'Toggle Debug',
    ACTION_MACRO_RECORD: 'Record / Stop',
    ACTION_MACRO_PLAY:   'Play Macro',
    ACTION_MACRO_STOP:   'Stop Playback',
    ACTION_MACRO_SAVE:   f'Save Slot (1-{MACRO_SLOT_COUNT})',
    ACTION_MACRO_LOAD:   f'Load Slot (1-{MACRO_SLOT_COUNT})',
    ACTION_MACRO_GOOD:   'Last run worked',
    ACTION_MACRO_BAD:    'Last run failed',
}
# Bot hotkeys — fire while Genshin OR the UI is focused.
BOT_ACTIONS = (ACTION_START_STOP, ACTION_PAUSE, ACTION_DEBUG)
# Macro hotkeys — fire only while Genshin is focused (per spec).
MACRO_ACTIONS = (ACTION_MACRO_RECORD, ACTION_MACRO_PLAY, ACTION_MACRO_STOP,
                 ACTION_MACRO_SAVE, ACTION_MACRO_LOAD,
                 ACTION_MACRO_GOOD, ACTION_MACRO_BAD)


def macros_dir():
    """Where macro slot files live. Mirror settings_path semantics:
    `%APPDATA%\\GenshinRhythmBot\\macros\\` for the bundled .exe (so a
    re-extract of the onedir doesn't wipe slots), `pc_client/macros/` in
    dev. Distinct from the standalone macro_tool.py's slot dir
    (`pc_client/macro_<n>.json` next to the script) so the two tools
    don't stomp each other's saves."""
    if is_frozen():
        return _appdata_settings_dir() / 'macros'
    return Path(__file__).parent / 'macros'


# --- settings persistence ---------------------------------------------------

_VALID_BACKENDS = ('arduino', 'software')
ACTIVE_MACRO_COUNT = 3
MACRO_CONFLICT_IGNORE = 'ignore'
MACRO_CONFLICT_INTERRUPT = 'interrupt'
_VALID_MACRO_CONFLICT_POLICIES = (
    MACRO_CONFLICT_IGNORE,
    MACRO_CONFLICT_INTERRUPT,
)


def _normalize_backend(name):
    name = str(name or '').strip().lower()
    return name if name in _VALID_BACKENDS else INPUT_BACKEND_DEFAULT


def _default_active_macros():
    return [{'slot': 0, 'hotkey': ''} for _ in range(ACTIVE_MACRO_COUNT)]


def _validate_saved_binding(action, raw):
    """validate_hotkey for a binding read from disk — never raises.
    Returns (canonical or None, reason or None)."""
    try:
        return validate_hotkey(action, raw)
    except Exception:
        return None, HOTKEY_REASON_UNSUPPORTED


def _canonical_or_raw(hotkey):
    try:
        return normalize_hotkey(hotkey)
    except Exception:
        return str(hotkey or '').strip().lower()


def _sanitize_keybinds(saved):
    """Validate persisted bot/macro keybinds against the current rules
    (validate_hotkey): a binding that is no longer usable — the reserved
    'mouse:left', an unparseable / unmappable key, a bare rhythm key on a
    bot action — falls back to that action's UI_KEYBINDS_DEFAULT value,
    with a log line. Duplicates are compared in canonical form (first
    action in default order keeps it). An explicitly empty binding stays
    unbound. Unknown action keys are carried through untouched. Never
    raises — a hand-edited settings file must not brick the launch."""
    kb = dict(UI_KEYBINDS_DEFAULT)
    if not isinstance(saved, dict):
        return kb
    used = set()
    for action, default in UI_KEYBINDS_DEFAULT.items():
        default = str(default or '')
        raw = saved.get(action, default)
        raw = raw.strip() if isinstance(raw, str) else default
        if not raw:
            kb[action] = ''
            continue
        canonical, reason = _validate_saved_binding(action, raw)
        if canonical is not None and canonical not in used:
            used.add(canonical)
            kb[action] = canonical
            continue
        why = (f'duplicates another binding ({canonical!r})'
               if canonical is not None else f'is not usable ({reason})')
        fallback, _ = (_validate_saved_binding(action, default)
                       if default else (None, None))
        if fallback is not None and fallback not in used:
            used.add(fallback)
            kb[action] = fallback
            print(f"[ui] settings: {action} binding {raw!r} {why} — "
                  f"reset to default {fallback!r}")
        else:
            kb[action] = ''
            print(f"[ui] settings: {action} binding {raw!r} {why} — "
                  "left unbound")
    for action, raw in saved.items():
        if action not in kb and isinstance(action, str):
            kb[action] = raw if isinstance(raw, str) else ''
    return kb


def _normalize_active_macros(value, reserved_hotkeys=()):
    out = _default_active_macros()
    if not isinstance(value, list):
        return out
    # Duplicates are compared in canonical form ('Control+A' == 'ctrl+a').
    used_hotkeys = {
        _canonical_or_raw(h) for h in reserved_hotkeys if h
    }
    for i, item in enumerate(value[:ACTIVE_MACRO_COUNT]):
        if not isinstance(item, dict):
            continue
        try:
            slot = int(item.get('slot') or 0)
        except (TypeError, ValueError):
            slot = 0
        if not (1 <= slot <= MACRO_SLOT_COUNT):
            slot = 0
        hotkey = str(item.get('hotkey') or '').strip().lower()
        if hotkey:
            canonical, reason = _validate_saved_binding(
                f'macro_active_{i + 1}', hotkey)
            if canonical is None:
                print(f"[ui] settings: active macro {i + 1} hotkey "
                      f"{hotkey!r} is not usable ({reason}) — cleared")
                hotkey = ''
            elif canonical in used_hotkeys:
                print(f"[ui] settings: active macro {i + 1} hotkey "
                      f"{hotkey!r} duplicates another binding — cleared")
                hotkey = ''
            else:
                hotkey = canonical
        if hotkey:
            used_hotkeys.add(hotkey)
        out[i] = {'slot': slot, 'hotkey': hotkey}
    return out


def _normalize_macro_conflict_policy(value):
    value = str(value or '').strip().lower()
    if value in _VALID_MACRO_CONFLICT_POLICIES:
        return value
    return MACRO_CONFLICT_IGNORE


# Main-tab run options persisted across launches (`bot_options` key in
# ui_settings.json). `debug` is deliberately NOT persisted — the viz
# window costs CPU and should only open when asked for in this session.
BOT_MODES = ('standalone', 'album')
_PERSISTED_BOT_OPTION_KEYS = ('mode', 'songs', 'difficulty', 'replay_canorus')


def normalize_difficulty(d):
    """Canonicalize a difficulty selection to a non-empty list in card
    order (normal → hard → pro → legendary). Accepts a list/tuple of
    names, the legacy 'all' shortcut, or a single name. Returns None when
    nothing valid is left so callers can reject instead of guessing."""
    order = list(ALBUM_DIFFICULTY_COORDS)
    if isinstance(d, (list, tuple)):
        seen = {x for x in d if isinstance(x, str) and x in order}
        if not seen:
            return None
        return [name for name in order if name in seen]
    if d == 'all':
        return list(order)
    if isinstance(d, str) and d in order:
        return [d]
    return None


def clamp_song_count(n):
    """int-ify + clamp to 1..ALBUM_SONG_COUNT. None on garbage (incl.
    bools, which int() would happily turn into 0/1)."""
    if isinstance(n, bool):
        return None
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    return max(1, min(ALBUM_SONG_COUNT, n))


def default_bot_options():
    return {
        'mode': 'standalone',
        'songs': ALBUM_SONG_COUNT,
        'difficulty': normalize_difficulty(ALBUM_DIFFICULTY) or ['legendary'],
        'replay_canorus': False,
    }


def normalize_bot_options(value):
    """Validate a persisted `bot_options` dict field-by-field; anything
    missing or malformed falls back to its default so a hand-edited
    settings file can't brick the Main tab."""
    out = default_bot_options()
    if not isinstance(value, dict):
        return out
    mode = str(value.get('mode') or '').strip().lower()
    if mode in BOT_MODES:
        out['mode'] = mode
    songs = clamp_song_count(value.get('songs'))
    if songs is not None:
        out['songs'] = songs
    diff = normalize_difficulty(value.get('difficulty'))
    if diff:
        out['difficulty'] = diff
    if isinstance(value.get('replay_canorus'), bool):
        out['replay_canorus'] = value['replay_canorus']
    return out


def bot_options_for_settings(opts):
    """The persisted subset of the live Main-tab `_opts` dict."""
    return normalize_bot_options(
        {k: opts.get(k) for k in _PERSISTED_BOT_OPTION_KEYS})


# Window chrome persisted across launches: the page theme (`theme`) and
# the frameless window's restored geometry (`window_rect`, in logical
# 96-DPI pixels — the units webview.create_window takes) plus whether it
# was maximized (`window_maximized`). ui.py owns the Win32 side (the
# on-screen check at launch, the resize loop, the work-area maximize);
# these helpers only sanitize what a hand-edited file may contain.
UI_THEMES = ('score', 'light', 'dark', 'system')
UI_THEME_DEFAULT = 'score'
# Logical px. UI_WINDOW_MIN_SIZE is create_window's min_size (WinForms
# MinimumSize) and the floor of the manual resize loop in ui.py.
UI_WINDOW_MIN_SIZE = (640, 600)
UI_WINDOW_DEFAULT_SIZE = (720, 720)
# Anything bigger is a corrupt value, not a window.
UI_WINDOW_MAX_DIM = 10000
# |x| / |y| bound for a saved position (virtual desktops span negative
# coordinates when a monitor sits left of / above the primary one).
UI_WINDOW_MAX_COORD = 100000


def normalize_theme(value):
    """One of UI_THEMES; anything else (unknown name, wrong type) is the
    default 'score' theme."""
    if isinstance(value, str):
        value = value.strip().lower()
        if value in UI_THEMES:
            return value
    return UI_THEME_DEFAULT


def _rect_number(value):
    """int for a finite JSON number (bool refused — int(True) is 1),
    else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            return None
        value = round(value)
    return int(value)


def normalize_window_rect(value):
    """Sanitize a persisted `window_rect` ({x, y, width, height}, logical
    px). Returns a fresh dict of ints or None (no usable rect → the
    default size, centered). Width / height below UI_WINDOW_MIN_SIZE are
    raised to it (DPI rounding can land a pixel under); above
    UI_WINDOW_MAX_DIM, or a coordinate beyond UI_WINDOW_MAX_COORD, the
    whole rect is garbage. Whether the rect is actually on a monitor is
    decided at launch by ui.py, not here."""
    if not isinstance(value, dict):
        return None
    nums = {k: _rect_number(value.get(k))
            for k in ('x', 'y', 'width', 'height')}
    if any(v is None for v in nums.values()):
        return None
    if (nums['width'] > UI_WINDOW_MAX_DIM
            or nums['height'] > UI_WINDOW_MAX_DIM
            or abs(nums['x']) > UI_WINDOW_MAX_COORD
            or abs(nums['y']) > UI_WINDOW_MAX_COORD):
        return None
    nums['width'] = max(nums['width'], UI_WINDOW_MIN_SIZE[0])
    nums['height'] = max(nums['height'], UI_WINDOW_MIN_SIZE[1])
    return nums


def default_settings():
    """A fresh settings dict with every field at its default."""
    return {
        'keybinds': dict(UI_KEYBINDS_DEFAULT),
        'input_backend': INPUT_BACKEND_DEFAULT,
        'macro_active_macros': _default_active_macros(),
        'macro_conflict_policy': MACRO_CONFLICT_IGNORE,
        'bot_options': default_bot_options(),
        'prereq_tip_dismissed': False,
        'theme': UI_THEME_DEFAULT,
        'window_rect': None,
        'window_maximized': False,
    }


def load_settings():
    """Load UI settings (keybinds, input_backend, macro / Main-tab
    options, theme, window geometry). Every field is sanitized; falls
    back to defaults on a missing file or parse errors. Never raises."""
    p = settings_path()
    if not p.exists():
        return default_settings()
    try:
        with p.open('r', encoding='utf-8') as fh:
            data = json.load(fh)
        kb = _sanitize_keybinds(data.get('keybinds'))
        backend = _normalize_backend(data.get('input_backend'))
        active = _normalize_active_macros(
            data.get('macro_active_macros'), reserved_hotkeys=kb.values())
        policy = _normalize_macro_conflict_policy(
            data.get('macro_conflict_policy'))
        return {
            'keybinds': kb,
            'input_backend': backend,
            'macro_active_macros': active,
            'macro_conflict_policy': policy,
            'bot_options': normalize_bot_options(data.get('bot_options')),
            # Main-tab prerequisites tip (Hu Tao theme / English UI)
            # hidden for good once dismissed. Strict bool only.
            'prereq_tip_dismissed':
                data.get('prereq_tip_dismissed') is True,
            'theme': normalize_theme(data.get('theme')),
            'window_rect': normalize_window_rect(data.get('window_rect')),
            # Strict bool, like prereq_tip_dismissed.
            'window_maximized': data.get('window_maximized') is True,
        }
    except Exception as e:
        print(f"[ui] failed to load settings: {e} — using defaults")
        return default_settings()


def _accepts_kwarg(fn, name):
    """True if `fn` can be called with keyword `name` (explicitly or via
    **kwargs). Used to stay compatible with providers / constructors
    that predate an optional keyword."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params.values())


def make_input_backend(name, cancel_evt=None):
    """Factory: build the chosen input backend. 'arduino' uses real USB
    HID via the Leonardo; 'software' uses synthetic Win32 input
    (keybd_event / mouse_event / SetCursorPos) — no hardware, but no
    combat anti-cheat bypass either (see `software_input.py` header).
    An unknown or empty name means config.INPUT_BACKEND_DEFAULT
    ('software' as shipped). Imports are inside the function so a
    missing pyserial / missing keyboard / missing mouse package only
    breaks the backend that needs it, not the whole UI.

    `cancel_evt` is forwarded to the Arduino constructor so a Stop
    during its ~2 s post-open settle aborts the build (it raises
    `ArduinoConnectionError` then). Arduino failures raise
    `ArduinoConnectionError` (a RuntimeError) with a user-facing
    message — callers catch it."""
    backend = _normalize_backend(name)
    if backend == 'software':
        from software_input import SoftwareInputController
        return SoftwareInputController()
    from controller import ArduinoHIDController
    if _accepts_kwarg(ArduinoHIDController, 'cancel_evt'):
        return ArduinoHIDController(cancel_evt=cancel_evt)
    return ArduinoHIDController()


try:
    from macro_engine import atomic_write_json as _atomic_write_json
except ImportError:
    _atomic_write_json = None


def _atomic_write_json_fallback(path, obj, **json_kwargs):
    """Same temp-file + os.replace pattern as macro_engine's helper, for
    builds where it isn't available. A crash / power cut mid-write leaves
    either the old file or the new one — never a truncated JSON that
    would silently reset every keybind on next launch."""
    path = Path(path)
    tmp = path.with_name(
        f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as fh:
            json.dump(obj, fh, **json_kwargs)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def save_settings(settings):
    p = settings_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        writer = _atomic_write_json or _atomic_write_json_fallback
        writer(p, settings, indent=2)
    except Exception as e:
        print(f"[ui] failed to save settings: {e}")


# --- log pane plumbing ------------------------------------------------------

class _LineStamper:
    """Prefixes every log LINE with local `HH:MM:SS ` (24 h + one space) —
    the format the Logs tab parses (`^(\\d\\d:\\d\\d:\\d\\d) (?:\\[tag\\])?`).
    Tracks whether the stream is at the start of a line across writes, so
    print()'s separate arg / sep / '\\n' writes and multi-line strings
    are stamped exactly once per line. One instance per queue (stdout and
    stderr feed the same pane, so they must share line state)."""

    __slots__ = ('lock', 'at_line_start')

    def __init__(self):
        self.lock = threading.Lock()
        self.at_line_start = True

    def stamp(self, s, now=None):
        """Return `s` with a timestamp inserted at every line start.
        Caller holds `self.lock`."""
        ts = time.strftime('%H:%M:%S ', time.localtime(now))
        parts = s.split('\n')
        last = len(parts) - 1
        out = []
        at_start = self.at_line_start
        for i, part in enumerate(parts):
            if i < last:
                if at_start:
                    out.append(ts)
                out.append(part)
                out.append('\n')
                at_start = True
            elif part:
                if at_start:
                    out.append(ts)
                out.append(part)
                at_start = False
        self.at_line_start = at_start
        return ''.join(out)


def _stamper_for(q):
    """The shared _LineStamper for queue `q` (created on first use and
    parked on the queue object itself, so every QueueWriter on the same
    queue — stdout AND stderr — shares one line-start state)."""
    stamper = getattr(q, '_ui_line_stamper', None)
    if stamper is None:
        stamper = _LineStamper()
        try:
            q._ui_line_stamper = stamper
        except Exception:
            pass
    return stamper


class QueueWriter:
    """File-like object that pushes writes onto a thread-safe queue. The UI
    drain loop pops from this queue and forwards to the JS log pane via
    evaluate_js. Avoids any UI-thread coupling — every worker thread
    (detector, album loop, keyboard package listener) writes here. Each
    line gets a local `HH:MM:SS ` prefix (see _LineStamper); the only
    lock held is around the stamp + non-blocking put, never around the
    console mirror (which can block in a --windowed build)."""

    def __init__(self, q, mirror=None):
        self._q = q
        # mirror lets us tee to the real stdout/stderr too — handy when
        # ui.py is launched from a console for live debugging.
        self._mirror = mirror
        self._stamper = _stamper_for(q)

    def write(self, s):
        if not s:
            return 0
        stamper = self._stamper
        # Stamp + enqueue under one lock so the line-start state follows
        # the exact order chunks land in the queue.
        with stamper.lock:
            text = stamper.stamp(s)
            try:
                self._q.put_nowait(text)
            except queue.Full:
                pass
        if self._mirror is not None:
            try:
                self._mirror.write(text)
            except Exception:
                pass
        return len(s)

    def flush(self):
        if self._mirror is not None:
            try:
                self._mirror.flush()
            except Exception:
                pass

    def isatty(self):
        return False


# --- foreground-window gate -------------------------------------------------

def _foreground_hwnd():
    return ctypes.windll.user32.GetForegroundWindow()


def _window_title(hwnd):
    """Read a window's title text. Empty string on failure."""
    if not hwnd:
        return ''
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ''
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


# Genshin's pause menu doesn't change the window title, but in some cases
# (alt-tab from pause, overlay popups) the focused HWND temporarily belongs
# to a child/overlay window with a different title. The process exe is the
# stable identifier across all of these.
_GAME_EXE_NAMES = {'GenshinImpact.exe', 'YuanShen.exe'}


def _foreground_process_name():
    """Best-effort: return the exe basename of the process that owns the
    foreground window. Empty string on any failure (used for fallback
    matching, so silent failure is fine)."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    fg = user32.GetForegroundWindow()
    if not fg:
        return ''
    pid = ctypes.wintypes.DWORD()
    user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
    if not pid.value:
        return ''
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False,
                             pid.value)
    if not h:
        return ''
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = ctypes.wintypes.DWORD(len(buf))
        ok = kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        if not ok:
            return ''
        return os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(h)


def is_allowed_foreground(ui_hwnd):
    """Hotkey gate: pass if the focused window is the Genshin client OR
    the bot UI itself. Falls back to process-exe match so the gate keeps
    passing while Genshin is paused / showing an overlay (the focused
    HWND may not have the "Genshin Impact" title in those states)."""
    fg = _foreground_hwnd()
    if not fg:
        return False
    # _same_hwnd, not ==: GetForegroundWindow returns a signed c_int while
    # the UI HWND comes from an HWND-typed FindWindowW (unsigned) — a
    # handle with bit 31 set would never compare equal raw.
    if ui_hwnd and _same_hwnd(fg, ui_hwnd):
        return True
    # Common case for F8/F9/F10 in-game: the cached Genshin HWND + PID
    # (see refresh_game_hwnd) answer cheaply on the hotkey hot path, so
    # the title / process lookups below only run for some other
    # foreground window. Both must match: if Genshin closed and Windows
    # recycled its HWND for another window before the next refresh, the
    # owning PID differs and we fall through to the full checks.
    with _game_hwnd_lock:
        cached, cached_pid = _game_hwnd, _game_pid
    if (cached and cached_pid and _same_hwnd(fg, cached)
            and _window_pid(fg) == cached_pid):
        return True
    title = _window_title(fg)
    if title == UI_WINDOW_TITLE:
        return True
    if title in GAME_WINDOW_TITLE:
        return True
    proc = _foreground_process_name()
    return proc in _GAME_EXE_NAMES


# Genshin's HWND, refreshed off the hot path.
#
# WHY THIS CACHE EXISTS: is_allowed_game_only() runs for every hotkey
# press and every recorded input event, on the keyboard / mouse packages'
# event-processing threads (the handlers registered with keyboard.hook /
# mouse.hook run there, fed by the WH_KEYBOARD_LL / WH_MOUSE_LL callbacks
# through a FIFO queue) -- and, for the slot picker's SUPPRESSING hook,
# inside the WH_KEYBOARD_LL callback itself. Those threads process events
# one at a time, so anything slow there delays every later hotkey and
# recording event queued behind it; inside the LL callback it can also
# overrun LowLevelHooksTimeout. Title / process lookups don't belong on
# that path: process-name matching costs an OpenProcess +
# QueryFullProcessImageNameW + CloseHandle round of kernel calls per
# event, and GetWindowTextW is only a cheap caption read for another
# process's window -- for a window of THIS process it sends WM_GETTEXT and
# waits on that window's thread. FindWindowW / the PID lookup therefore
# run on the 1 s refresher thread; the gate itself only does
# GetForegroundWindow, GetWindowThreadProcessId and integer compares,
# none of which sends a window message.
_game_hwnd_lock = threading.Lock()
_game_hwnd = 0
# PID owning _game_hwnd (0 = unknown), refreshed with it.
_game_pid = 0


def _window_pid(hwnd):
    """PID of the process owning `hwnd` (0 on failure).
    GetWindowThreadProcessId reads the window object; it does not send
    the window a message, so it cannot block on a busy game."""
    if not hwnd:
        return 0
    try:
        pid = ctypes.wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value or 0)
    except Exception:
        return 0


def refresh_game_hwnd():
    """Re-resolve Genshin's HWND (and the PID owning it). Safe to call
    from a background thread; must never be called from a hook callback."""
    global _game_hwnd, _game_pid
    hwnd = 0
    try:
        user32 = ctypes.windll.user32
        titles = GAME_WINDOW_TITLE
        if isinstance(titles, str):
            titles = (titles,)
        for title in titles:
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                break
    except Exception:
        hwnd = 0
    pid = _window_pid(hwnd) if hwnd else 0
    with _game_hwnd_lock:
        _game_hwnd = hwnd or 0
        _game_pid = pid
    return _game_hwnd


_refresher_started = False


def _start_game_hwnd_refresher(period=1.0):
    global _refresher_started
    if _refresher_started:
        return
    _refresher_started = True

    def loop():
        while True:
            refresh_game_hwnd()
            time.sleep(period)
    threading.Thread(target=loop, daemon=True,
                     name='game-hwnd-refresh').start()


def is_allowed_game_only():
    """Stricter gate — only Genshin's window passes. Used for macro
    hotkeys + macro recording capture: the macro tool should not arm or
    record while the user is in another app.

    HOT PATH — runs on the input packages' event threads for every
    hotkey press / recorded event, and inside the WH_KEYBOARD_LL callback
    for the slot picker's suppressing hook. Only GetForegroundWindow,
    GetWindowThreadProcessId and integer compares; nothing here may send
    a window message or open a process handle (see the note above)."""
    fg = _foreground_hwnd()
    if not fg:
        return False
    with _game_hwnd_lock:
        cached, cached_pid = _game_hwnd, _game_pid
    # _same_hwnd (pure int masking, hook-safe), not ==: FindWindowW may be
    # bound to return HWND (unsigned) while GetForegroundWindow returns a
    # signed c_int, so a handle with bit 31 set never matched raw and the
    # game counted as "not in front".
    if not _same_hwnd(fg, cached):
        return False
    # Recycled-HWND guard (see is_allowed_foreground): GetWindowThreadProcessId
    # doesn't message the window. Only a KNOWN mismatch rejects; an unknown
    # cached or live PID keeps the HWND-only answer so a failed lookup can
    # never lock the real game out of its own macro hotkeys.
    if not cached_pid:
        return True
    live = _window_pid(fg)
    return not live or live == cached_pid


FOCUS_GAME_NOT_FOUND = 'game_not_found'
FOCUS_GAME_FAILED = 'focus_failed'
FOCUS_GAME_STOPPED = 'stopped'


def _same_hwnd(a, b):
    """HWND equality that survives ctypes restype differences: some call
    sites bind FindWindowW.restype = HWND (int / None), others use the
    default c_int (sign-truncated). HWNDs only carry 32 significant bits,
    so compare the low 32. Every HWND comparison in this module goes
    through here (is_allowed_foreground / is_allowed_game_only included);
    don't reintroduce a raw `==`."""
    try:
        a = int(a or 0)
        b = int(b or 0)
    except (TypeError, ValueError):
        return False
    return bool(a) and bool(b) and (a & 0xFFFFFFFF) == (b & 0xFFFFFFFF)


def focus_game_window_ex(timeout=1.0, stop_evt=None):
    """Bring Genshin to the foreground and VERIFY it got there. Returns
    `(hwnd, reason)`: `(hwnd, '')` once GetForegroundWindow() is the game,
    else `(0, FOCUS_GAME_NOT_FOUND | FOCUS_GAME_FAILED | FOCUS_GAME_STOPPED)`.

    Used by UI buttons that fire input into the game (macro Play) so the
    user doesn't have to alt-tab between clicking and the keys arriving.
    The verification matters: when Genshin isn't running, or the shell
    refuses the focus change, playback used to start anyway and type the
    macro into whatever window was in front (usually this UI).

    Three-step dance because Win32 fights us on each step:
      1. ShowWindow(SW_RESTORE) — un-minimize.
      2. BringWindowToTop — raise Z-order (cosmetic without focus).
      3. SetForegroundWindow — actual focus. Windows blocks this from
         background processes; the UI is the foreground app at the
         moment the user clicks, so the call is allowed. If it still
         returns 0 (some shell states refuse), fall back to the
         undocumented SwitchToThisWindow which the alt-tab dialog uses
         and which has fewer restrictions.
    Then poll GetForegroundWindow for up to `timeout` seconds (the switch
    is asynchronous); `stop_evt` (e.g. app shutdown) aborts the wait."""
    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    titles = GAME_WINDOW_TITLE
    if isinstance(titles, str):
        titles = (titles,)
    hwnd = 0
    try:
        for title in titles:
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                break
    except Exception as e:
        print(f"[ui] focus_game_window lookup error: {e}")
        hwnd = 0
    if not hwnd:
        return 0, FOCUS_GAME_NOT_FOUND
    if _same_hwnd(_foreground_hwnd(), hwnd):
        return hwnd, ''
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.BringWindowToTop(hwnd)
        ok = user32.SetForegroundWindow(hwnd)
        if not ok and hasattr(user32, 'SwitchToThisWindow'):
            user32.SwitchToThisWindow(hwnd, True)
    except Exception as e:
        print(f"[ui] focus_game_window error: {e}")
    deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
    while True:
        if _same_hwnd(_foreground_hwnd(), hwnd):
            return hwnd, ''
        if stop_evt is not None and stop_evt.is_set():
            return 0, FOCUS_GAME_STOPPED
        if time.monotonic() >= deadline:
            return 0, FOCUS_GAME_FAILED
        time.sleep(0.02)


def focus_game_window(timeout=1.0, stop_evt=None):
    """Back-compat wrapper: the game HWND once it is verifiably the
    foreground window, else 0 (not found / focus refused / stopped). Use
    `focus_game_window_ex` when the caller needs the reason."""
    return focus_game_window_ex(timeout=timeout, stop_evt=stop_evt)[0]


# --- keybind manager --------------------------------------------------------

# Modifier name (as the keyboard package spells it) -> Win32 virtual keys
# that GetAsyncKeyState reports for it. Left/right Ctrl and Alt share a
# scan code, so either side's VK counts. 'alt gr' is LCtrl+RAlt.
_MODIFIER_VKS_BY_NAME = (
    ('left shift', (0xA0,)), ('right shift', (0xA1,)),
    ('left ctrl', (0xA2, 0xA3)), ('right ctrl', (0xA2, 0xA3)),
    ('left alt', (0xA4, 0xA5)), ('right alt', (0xA4, 0xA5)),
    ('left windows', (0x5B,)), ('right windows', (0x5C,)),
    ('alt gr', (0xA5,)),
)
_get_async_key_state = None


def _now_wall():
    """Wall clock in the same base as keyboard / mouse event `.time` (both
    packages stamp events with time.time() inside the hook callback).
    Indirected so tests can drive it."""
    return time.time()


def _modifier_vks_by_scan_code():
    """{scan code: VKs} for every modifier, resolved through the keyboard
    package's own name tables. Built off the hot path (bind time)."""
    out = {}
    for name, vks in _MODIFIER_VKS_BY_NAME:
        try:
            codes = keyboard.key_to_scan_codes(name)
        except Exception:
            continue
        for code in codes:
            out[code] = tuple(sorted(set(out.get(code, ())) | set(vks)))
    return out


def _async_key_down(vk):
    """True / False from GetAsyncKeyState's high bit, None if unknown.
    Safe on the hook thread: it reads the input state and sends no window
    message, so it cannot block on another process."""
    global _get_async_key_state
    try:
        fn = _get_async_key_state
        if fn is None:
            fn = ctypes.WINFUNCTYPE(ctypes.c_short, ctypes.c_int)(
                ('GetAsyncKeyState', ctypes.windll.user32))
            _get_async_key_state = fn
        return bool(fn(vk) & 0x8000)
    except Exception:
        return None


class KeybindManager:
    """Global hotkeys with foreground gating and rebind support. Each
    action has at most one binding. Bindings starting with 'mouse:<btn>'
    get a per-binding button filter on the mouse listener (see
    `_mouse_press_handler`); everything else is matched by this class on
    ONE non-suppressing `keyboard.hook` (see `_on_kb_event` for why
    `keyboard.add_hotkey` is no longer used)."""

    # A hotkey callback must NEVER run on the listener thread.
    # `mouse.on_button` and `keyboard` hooks invoke handlers inline on
    # the package's own listener thread, so any blocking work in a callback
    # stalls ALL input hook processing for its duration. `play_slot` can
    # join a winding-down worker for up to 2 s while holding its command
    # lock — which froze the hooks for 2 s, swallowed every press that
    # arrived meanwhile, and produced the reported "spamming the hotkey
    # does nothing, wait a moment and it works". Callbacks are handed to a
    # single dispatcher thread instead: the listener returns immediately
    # and ordering between triggers is preserved.
    _DISPATCH_MAX = 8

    # Capture prompts suspend every hotkey (capture_begin in ui.py). This
    # caps how long a suspension can outlive a page that never sends the
    # matching resume (lost bridge call, reload, crash) -- the JS prompt
    # gives up slightly earlier so the two never disagree.
    CAPTURE_SUSPEND_MAX_S = 15.0

    # A KEY_DOWN for a key that is already held is OS auto-repeat and must
    # not re-fire the binding. Exception: when that key's previous DOWN is
    # older than this, its KEY_UP was lost (secure desktop, hook installed
    # mid-press) and this is a real new press. Windows auto-repeat ticks
    # are <= ~1 s apart even at the slowest typematic settings; measured
    # hook delivery stalls reach ~2.6 s (see the note below).
    _KB_STALE_HOLD_S = 3.0

    # Lost modifier releases (see `_audit_held_modifiers`). The press being
    # matched ALWAYS uses the event-stream modifier state -- Windows'
    # current state can postdate a release that is still queued behind
    # that press (hold Ctrl, press F8, let go of Ctrl 10 ms later, F8
    # processed 20 ms late: Windows already says "Ctrl up"). A release is
    # only declared lost by a low-rate audit, when Windows has reported the
    # key up on samples spanning _KB_MOD_LOST_CONFIRM_S with no stream event
    # for it in between and its last stream event is at least that old.
    # Longer than any measured delivery stall (~2.6 s), so a queued release
    # is always processed first.
    _KB_MOD_LOST_CONFIRM_S = 3.0
    _KB_MOD_AUDIT_PERIOD_S = 1.0

    # Closed suspension windows kept for late-delivered presses (see
    # `_in_suspension_window`).
    _SUSPENSION_WINDOWS_KEPT = 8
    _SUSPENSION_WINDOW_TTL_S = 60.0

    def __init__(self, ui_hwnd_provider):
        # ui_hwnd_provider() returns the current UI HWND. Called per-key
        # so it stays correct if the underlying window is recreated.
        self._ui_hwnd_provider = ui_hwnd_provider
        self._mouse_hooks = {}   # action -> mouse hook handle
        self._bindings = {}      # action -> hotkey string
        self._callbacks = {}     # action -> python callable
        self._scopes = {}        # action -> 'app' | 'game'
        # Keyboard matcher state. `_kb_entries` / `_kb_index` are replaced
        # wholesale under `_bind_lock` (never mutated in place) so the hook
        # thread reads them without taking a lock. `_kb_held` is only ever
        # touched by the hook thread.
        self._bind_lock = threading.Lock()
        self._apply_lock = threading.RLock()   # serializes apply()
        self._kb_hook = None     # remover returned by keyboard.hook
        self._kb_entries = {}    # action -> (action, requirements, main codes, gate)
        self._kb_index = {}      # scan code -> tuple of entries
        self._kb_held = {}       # scan code -> time of its latest KEY_DOWN
        self._kb_mod_vks = {}    # modifier scan code -> VKs (see HK5 note)
        # Lost-release audit (see _audit_held_modifiers). `_mod_suspects`
        # belongs to the audit thread; `_kb_mod_drop` is written by it and
        # applied / popped by the hook thread (single dict ops).
        self._mod_audit_thread = None
        self._mod_suspects = {}  # scan code -> (stream time, first "up")
        self._kb_mod_drop = {}   # scan code -> (stream time, decided at)
        # Post-capture latches (see latch_until_release): key / button ->
        # wall time of the latch. Written by bridge threads, read and
        # popped by the hook threads (single dict ops, GIL-atomic).
        self._kb_latched = {}    # scan code -> latch time
        self._mouse_latched = {}  # button -> latch time
        # Capture suspension (see suspend/resume). Tokens order the
        # begin/end bridge calls, which pywebview runs on separate threads;
        # `_capture_lock` makes each check-and-update atomic. The gate only
        # READS `_suspended_until` (one float) and `_susp_windows` (an
        # immutable tuple swapped whole), lock-free.
        self._capture_lock = threading.Lock()
        self._susp_windows = ()  # ((wall start, wall end), ...) newest last
        self._suspended_until = 0.0
        self._capture_token = 0
        self._capture_ended_token = 0
        self._dispatch_q = queue.Queue(maxsize=self._DISPATCH_MAX)
        self._dispatch_thread = threading.Thread(
            target=self._dispatch_loop, daemon=True, name='hotkey-dispatch')
        self._dispatch_thread.start()
        self._last_hook_event = time.monotonic()
        refresh_game_hwnd()            # prime it before any press arrives
        _start_game_hwnd_refresher()

    # NO all-events mouse hook here, and no dead-hook watchdog.
    #
    # Both were built on a theory the harness disproved. tools/hook_diag.py,
    # 10 minutes, 207,613 events: the hook "died" 15 times and RECOVERED ON
    # ITS OWN every time, with a max callback of 1.4 ms. A hook Windows
    # unhooks for overrunning LowLevelHooksTimeout never comes back -- so
    # that was never the mechanism. What actually happens is transient
    # 1-2.6 s stalls in event DELIVERY: presses arrive late, not lost.
    #
    # Against that, both mitigations were net harmful:
    #   * the probe hooked EVERY mouse event -- ~345 Python callbacks per
    #     second on the listener thread, which is itself delivery load
    #   * the watchdog could not tell a stall from a dead hook, and each
    #     re-registration is a window where a real press IS lost
    #
    # Hotkeys therefore only do work for the bound keys/buttons themselves
    # and cost next to nothing between presses.
    #
    # Keyboard bindings moved from keyboard.add_hotkey to one
    # keyboard.hook + `_on_kb_event` (see there). That is a per-KEY-event
    # Python call, but the keyboard package already runs Python for every
    # key event (direct_callback + pre_process_event) whether or not we
    # hook, and key events are a few per second -- not the ~345/s of mouse
    # moves above.
    #
    # Update 2: mouse bindings register `_mouse_press_handler` through
    # mouse.hook instead of mouse.on_button. That is NOT an extra per-event
    # cost: mouse.on_button is itself `_listener.add_handler(handler)` with
    # a handler called for every mouse event (moves included) that filters
    # on ButtonEvent -- exactly what this does. The difference is that
    # on_button calls back WITHOUT the event, and the gate needs the
    # event's own timestamp (see `_in_suspension_window`). One handler per
    # bound button, as before; nothing is hooked until a mouse binding is
    # set.

    def _dispatch_loop(self):
        while True:
            action, callback, refused = self._dispatch_q.get()
            if callback is None:
                print(f"[hotkey] {action} ignored - {refused}")
                self._dispatch_q.task_done()
                continue
            print(f"[hotkey] {action} pressed")
            t0 = time.monotonic()
            try:
                callback()
            except Exception as e:
                print(f"[ui] hotkey callback error ({action}): {e}")
            finally:
                took = (time.monotonic() - t0) * 1000
                if took > 100:
                    # Worth seeing: this is time the OLD code spent
                    # blocking the input listener.
                    print(f"[ui] hotkey {action} handler took {took:.0f} ms")
                self._dispatch_q.task_done()

    @staticmethod
    def _is_mouse(binding):
        return isinstance(binding, str) and binding.lower().startswith('mouse:')

    @staticmethod
    def _mouse_button(binding):
        return binding.split(':', 1)[1].lower()

    def set(self, action, hotkey, callback, scope='app'):
        """Bind (or rebind) `action` to `hotkey`. Replaces any existing
        binding. `scope` controls the foreground gate: 'app' allows
        Genshin or the UI (default), 'game' is Genshin-only.

        Returns True when installed (or when `hotkey` is empty, which just
        unbinds). A binding `validate_hotkey` refuses -- left click, a key
        the `keyboard` package cannot map, a rhythm key on a bot action --
        returns False and leaves the action's CURRENT binding installed."""
        if not hotkey:
            self.clear(action)
            return True
        canonical, reason = validate_hotkey(action, hotkey)
        parsed = None
        if reason is None and not self._is_mouse(canonical):
            try:
                parsed = parse_keyboard_hotkey(canonical)
            except Exception:
                reason = HOTKEY_REASON_UNSUPPORTED
        if reason is not None:
            print(f"[ui] not binding {hotkey!r} to {action}: "
                  f"{HOTKEY_REASON_TEXT.get(reason, reason)}")
            return False
        wrapped = self._gate(callback, scope, action)
        # Install the new hook BEFORE dropping the old binding, so an
        # install failure (hook can't start) leaves the old one working.
        handle = None
        try:
            if parsed is None:
                handle = mouse.hook(self._mouse_press_handler(
                    self._mouse_button(canonical), wrapped))
            else:
                with self._bind_lock:
                    self._ensure_kb_hook_locked()
        except Exception as e:
            print(f"[ui] failed to bind {hotkey!r} for {action}: {e}")
            return False
        self.clear(action)
        if parsed is None:
            self._mouse_hooks[action] = handle
        else:
            _canon, requirements, main_codes = parsed
            with self._bind_lock:
                entries = dict(self._kb_entries)
                entries[action] = (action, requirements, main_codes, wrapped)
                self._publish_kb_locked(entries)
        self._bindings[action] = canonical
        self._callbacks[action] = callback
        self._scopes[action] = scope
        return True

    def clear(self, action):
        if action in self._kb_entries:
            with self._bind_lock:
                entries = dict(self._kb_entries)
                entries.pop(action, None)
                self._publish_kb_locked(entries)
        h = self._mouse_hooks.pop(action, None)
        if h is not None:
            try:
                mouse.unhook(h)
            except (KeyError, ValueError):
                pass
        self._bindings.pop(action, None)
        self._callbacks.pop(action, None)
        self._scopes.pop(action, None)

    def clear_all(self):
        for action in list(self._bindings):
            self.clear(action)

    def apply(self, desired):
        """Make the installed bindings match `desired`, transactionally.

        `desired` is {action: (hotkey, callback, scope)}. Actions absent
        from it (or with an empty hotkey) are cleared; an action whose
        canonical binding AND scope are already installed is left exactly
        as it is (its callback is equivalent across reinstalls); every
        other action goes through set(), which installs the new hook
        before removing the old one. So a failing hook install -- even a
        persistent one -- never takes down a binding that was working,
        unlike the old clear_all()-then-set() reinstall. Returns True when
        every desired binding is installed. Concurrent calls (API thread
        vs hotkey dispatcher) are serialized."""
        with self._apply_lock:
            for action in list(self._bindings):
                entry = desired.get(action)
                if not entry or not entry[0]:
                    self.clear(action)
            ok = True
            for action, (hotkey, callback, scope) in desired.items():
                if not hotkey:
                    continue
                canonical, reason = validate_hotkey(action, hotkey)
                if (reason is None
                        and self._bindings.get(action) == canonical
                        and self._scopes.get(action) == scope):
                    continue
                if not self.set(action, hotkey, callback, scope):
                    ok = False
            return ok

    def latch_until_release(self, action):
        """Ignore `action`'s main key / button for any press made at or
        before now -- i.e. the press the capture prompt just recorded.

        Called right after rebind / macro_set_active_hotkey installs a
        binding. If that press is still in the listener backlog it would
        otherwise reach the new binding and fire it (F8 captured -> F8
        processed late -> Start/Stop). Presses stamped after the latch are
        unaffected, and auto-repeats of the latched press are already
        ignored by the held-key latch, so this can never swallow a NEW
        press; the latch clears on the key's / button's release."""
        binding = self._bindings.get(action)
        if not binding:
            return False
        now = _now_wall()
        if self._is_mouse(binding):
            self._mouse_latched[self._mouse_button(binding)] = now
            return True
        entry = self._kb_entries.get(action)
        if entry is None:
            return False
        for code in entry[2]:
            self._kb_latched[code] = now
        return True

    def _mouse_press_handler(self, button, wrapped):
        """Per-binding mouse listener callback (installed with mouse.hook).
        Same filter as mouse.on_button(buttons=[button],
        types=['down', 'double']), but it hands the event's own timestamp
        to the gate.

        'down' AND 'double': the mouse package rewrites a press that lands
        within the double-click interval of the previous button event --
        ANY button, press or release -- into 'double' INSTEAD of 'down'
        (never both; see mouse/_winmouse.py), so 'down' alone silently
        ignored e.g. Stop on Mouse 5 right after an attack click. Release
        never fires (it would double-fire toggles); it only clears a
        post-capture latch.

        HOT PATH (mouse listener thread, every mouse event): isinstance +
        compares only. Returns None so later handlers still run."""
        latched = self._mouse_latched
        button_event = mouse.ButtonEvent
        press_types = (mouse.DOWN, mouse.DOUBLE)

        def handler(event):
            if not isinstance(event, button_event) or event.button != button:
                return None
            if event.event_type not in press_types:
                if event.event_type == mouse.UP:
                    latched.pop(button, None)
                return None
            since = latched.get(button)
            if since is not None:
                if event.time <= since:
                    return None          # the press the capture recorded
                latched.pop(button, None)  # its release never reached us
            wrapped(event.time)
            return None
        handler.button = button          # for logs / tests
        return handler

    def get_bindings(self):
        """Return {action: binding} snapshot — used by MacroController to
        build its excluded-keys set (so the record hotkey itself isn't
        captured into the macro)."""
        return dict(self._bindings)

    # ---- capture suspension ----
    #
    # While the UI's capture prompt is open the user is PICKING a key, not
    # issuing a command: pressing F8 to try it as a binding used to stop
    # the bot, F10 toggled the debug window. suspend() makes the gate DROP
    # every press (not queue it -- a queued F8 would fire the moment the
    # prompt closed). It auto-expires after CAPTURE_SUSPEND_MAX_S.
    #
    # `token` orders the begin/end pair: pywebview runs each bridge call
    # on its own thread, so "cancel capture A, arm capture B" can arrive
    # as begin(B) then end(A). A resume only lifts the suspension it
    # belongs to (or an older one); a begin whose token was already ended
    # is ignored. Calls without a token act unconditionally.
    #
    # Each check-and-write runs under `_capture_lock`: unlocked, resume(A)
    # could pass its token check, suspend(B) install B's suspension, and
    # then A's write of 0.0 leave B's prompt open with hotkeys live. The
    # gate never takes this lock -- it only reads `_suspended_until` and
    # the `_susp_windows` tuple.
    #
    # Suspension is judged by WHEN THE PRESS HAPPENED, not only when it is
    # processed. The browser sees F8 at once, the rebind completes and
    # capture_end resumes hotkeys -- while the keyboard listener may still
    # hold that same native F8 DOWN in its backlog. Each suspension is
    # therefore also recorded as a wall-clock window, and a press whose
    # event timestamp falls inside any recent window is dropped even if it
    # is processed after resume.

    def suspend(self, token=None, seconds=None):
        limit = self.CAPTURE_SUSPEND_MAX_S
        try:
            secs = limit if seconds is None else max(
                0.0, min(float(seconds), limit))
        except (TypeError, ValueError):
            secs = limit
        with self._capture_lock:
            if token is not None:
                if token <= self._capture_ended_token:
                    return False
                self._capture_token = max(self._capture_token, token)
            now = _now_wall()
            windows = list(self._susp_windows)
            if time.monotonic() < self._suspended_until and windows:
                # Re-armed while open: extend the current window.
                windows[-1] = (windows[-1][0], now + secs)
            else:
                windows.append((now, now + secs))
            self._publish_windows_locked(windows, now)
            self._suspended_until = time.monotonic() + secs
        return True

    def resume(self, token=None):
        with self._capture_lock:
            if token is not None:
                self._capture_ended_token = max(
                    self._capture_ended_token, token)
                if token < self._capture_token:
                    return False
            now = _now_wall()
            windows = list(self._susp_windows)
            if windows and windows[-1][1] > now:
                windows[-1] = (windows[-1][0], now)   # closes now
                self._publish_windows_locked(windows, now)
            self._suspended_until = 0.0
        return True

    def _publish_windows_locked(self, windows, now):
        cutoff = now - self._SUSPENSION_WINDOW_TTL_S
        self._susp_windows = tuple(
            w for w in windows[-self._SUSPENSION_WINDOWS_KEPT:]
            if w[1] >= cutoff)

    def _in_suspension_window(self, event_time):
        """True when a press stamped `event_time` happened while a capture
        prompt had hotkeys suspended. Lock-free: one tuple read, <= 8
        compares, and only for presses of bound keys / buttons."""
        for start, end in self._susp_windows:
            if start <= event_time <= end:
                return True
        return False

    def is_suspended(self):
        return time.monotonic() < self._suspended_until

    # ---- keyboard matcher ----

    def _ensure_kb_hook_locked(self):
        if self._kb_hook is None:
            # Non-suppressing: the key still reaches the game / every other
            # app. Never Win32 RegisterHotKey, which reserves the key
            # system-wide until the process exits.
            self._kb_hook = keyboard.hook(self._on_kb_event, suppress=False)
            self._start_mod_audit()

    def _publish_kb_locked(self, entries):
        if not self._kb_mod_vks and entries:
            # Bind time, not the hot path: resolve modifier VKs and create
            # the GetAsyncKeyState prototype once.
            self._kb_mod_vks = _modifier_vks_by_scan_code()
            _async_key_down(0x10)
        index = {}
        for entry in entries.values():
            for code in entry[2]:
                index.setdefault(code, []).append(entry)
        self._kb_entries = entries
        self._kb_index = {code: tuple(v) for code, v in index.items()}

    # ---- lost modifier releases ----
    #
    # A release that happens on the secure desktop (UAC prompt,
    # Ctrl+Alt+Del, lock screen) never reaches a low-level hook, so Ctrl
    # would stay "held" in `_kb_held` forever and plain F8 would keep
    # resolving to a 'ctrl+f8' binding. Asking Windows while matching a
    # press is wrong (that press may be backlogged and Ctrl's release
    # queued right behind it), so the decision is taken at a boundary that
    # cannot see a queued chord:
    #
    #   1. a 1 s audit thread -- never the per-event path -- samples
    #      GetAsyncKeyState for modifiers the stream says are held (usually
    #      none, so usually zero calls);
    #   2. a release is declared lost only when Windows says "up" on
    #      samples spanning _KB_MOD_LOST_CONFIRM_S with no stream event for
    #      that key in between, and its last stream event is at least that
    #      old. A queued release is processed within the backlog (<= ~2.6 s
    #      measured), which resets the stream state long before that;
    #   3. the hook thread applies the drop only to events STAMPED AFTER
    #      the decision. The listener is FIFO, so by then every
    #      earlier-stamped event -- including a queued release -- has been
    #      processed; any stream event for that key voids the decision.
    #
    # The reported case (hold Ctrl 2 s, press F8, release Ctrl 10 ms later,
    # F8 processed 20 ms late) can't hit this: F8 is matched on the stream
    # (Ctrl held), and Windows' "Ctrl up" lasts 20 ms before the queued
    # release clears it -- nowhere near 3 s of confirmation.

    def _start_mod_audit(self):
        if self._mod_audit_thread is not None:
            return
        self._mod_audit_thread = threading.Thread(
            target=self._mod_audit_loop, daemon=True,
            name='hotkey-modifier-audit')
        self._mod_audit_thread.start()

    def _mod_audit_loop(self):
        while True:
            time.sleep(self._KB_MOD_AUDIT_PERIOD_S)
            try:
                self._audit_held_modifiers()
            except Exception:
                pass

    def _audit_held_modifiers(self, now=None):
        """One audit sample (see the note above). Runs on the audit thread;
        reads a copy of `_kb_held` and only ever posts drop decisions."""
        now = _now_wall() if now is None else now
        held = self._kb_held.copy()
        suspects = self._mod_suspects
        for code in list(suspects):
            if code not in held:
                suspects.pop(code, None)
        confirm = self._KB_MOD_LOST_CONFIRM_S
        for code, since in held.items():
            vks = self._kb_mod_vks.get(code)
            if not vks:
                continue                 # not a modifier
            states = [_async_key_down(vk) for vk in vks]
            if None in states or any(states):
                suspects.pop(code, None)  # held, or Windows can't tell
                continue
            first = suspects.get(code)
            if first is None or first[0] != since:
                suspects[code] = (since, now)   # first "up" sample
                continue
            if now - first[1] >= confirm and now - since >= confirm:
                self._kb_mod_drop[code] = (since, now)
                suspects.pop(code, None)

    def _apply_mod_drops(self, held, t):
        """Hook thread: apply audit decisions to an event stamped `t`."""
        drops = self._kb_mod_drop
        for code, (since, decided) in list(drops.items()):
            if held.get(code) != since:
                drops.pop(code, None)    # the stream moved on: void
            elif t > decided:
                held.pop(code, None)
                drops.pop(code, None)

    def _on_kb_event(self, event):
        """Match one key event against the keyboard bindings.

        Why not keyboard.add_hotkey: it fires only when the set of ALL
        currently-pressed keys equals the hotkey exactly. While the bot (or
        a macro) holds a rhythm key / W / shift -- Arduino HID and software
        input both reach the hook -- F8 was seen as {a, f8} and never
        fired. And it fired on every OS auto-repeat KEY_DOWN, so holding Y
        restarted recording (wiping the buffer) and holding F9 flapped
        Pause/Resume.

        Rules here:
          * fire on the KEY_DOWN of a binding's main key, once per physical
            press -- auto-repeat DOWNs of a held key are ignored and the
            key re-arms on its KEY_UP (`_KB_STALE_HOLD_S` covers a lost UP)
          * every modifier the binding names must be held (left/right
            variants + aliases resolved the way the keyboard package does,
            via key_to_scan_codes); extra held keys -- rhythm keys, W,
            extra modifiers -- do not block it
          * if several bindings match, the most specific wins: with both
            'f8' and 'shift+f8' bound, shift+F8 fires only 'shift+f8'

        HOT PATH: runs on the keyboard package's event thread. Dict lookups
        only -- no locks, no print, no I/O, and no GetAsyncKeyState: the
        press is always matched on the event-stream modifier state (lost
        releases are handled by `_audit_held_modifiers`, whose rare
        decisions are applied here by `_apply_mod_drops`). Must return a
        falsy value: GenericListener.invoke_handlers stops at the first
        truthy handler, which would starve MacroController's recording
        hook."""
        try:
            code = event.scan_code
            held = self._kb_held
            if self._kb_mod_drop:
                self._apply_mod_drops(held, event.time or _now_wall())
            if event.event_type == keyboard.KEY_UP:
                held.pop(code, None)
                self._kb_latched.pop(code, None)
                return None
            if event.event_type != keyboard.KEY_DOWN:
                return None
            t = event.time or _now_wall()
            last = held.get(code)
            held[code] = t
            since = self._kb_latched.get(code)
            if since is not None:
                if t <= since:
                    return None          # the press a capture just recorded
                self._kb_latched.pop(code, None)
            if last is not None and (t - last) < self._KB_STALE_HOLD_S:
                return None              # auto-repeat of a held key
            entries = self._kb_index.get(code)
            if not entries:
                return None
            best = []
            best_n = -1
            for entry in entries:
                requirements = entry[1]
                n = len(requirements)
                if n < best_n:
                    continue
                for req in requirements:
                    if req.isdisjoint(held):
                        break
                else:
                    if n > best_n:
                        best_n = n
                        best = [entry]
                    else:
                        best.append(entry)
            for entry in best:
                entry[3](t)
        except Exception:
            pass
        return None

    def _gate(self, callback, scope, action='?'):
        # `event_time`: the press's own hook timestamp (time.time() base),
        # passed by the keyboard matcher and the mouse handler. None means
        # "now" (direct calls).
        def wrapper(event_time=None, *_args, **_kwargs):
            # NOTHING slow may happen here. This runs on the keyboard /
            # mouse package's event-processing thread (not inside the LL
            # hook callback itself), which handles events one at a time:
            # any stall delays every later hotkey press and recording event
            # queued behind it -- the "spamming does nothing, wait a moment
            # and it works" failure. In particular NO print() here: print
            # goes through QueueWriter, which mirrors to the original
            # stdout, and in a --windowed build that is not a real console.
            self._last_hook_event = time.monotonic()
            if self._last_hook_event < self._suspended_until:
                # Capture prompt open: dropped, not queued (see suspend).
                return
            if (event_time is not None
                    and self._in_suspension_window(event_time)):
                # Pressed while a prompt was open, processed after it
                # closed (listener backlog): still the key being captured.
                return
            if scope == 'game':
                ok = is_allowed_game_only()
                why = 'Genshin not foreground'
            else:
                try:
                    ui_hwnd = self._ui_hwnd_provider()
                except Exception:
                    ui_hwnd = 0
                ok = is_allowed_foreground(ui_hwnd)
                why = 'app not foreground'
            try:
                self._dispatch_q.put_nowait(
                    (action, callback if ok else None, None if ok else why))
            except queue.Full:
                pass
        return wrapper


# --- JS keydown -> `keyboard` package hotkey string -------------------------

# DOM key names that are pure modifiers — wait for the actual key.
_MODIFIER_KEYS = {'Shift', 'Control', 'Alt', 'Meta', 'AltGraph', 'OS'}

# Map a few special DOM key names to what the `keyboard` package expects.
# Most keys (letters, digits, F-keys lowercased) work as-is; this handles
# the ones that don't.
_KEY_NAME_FIXUPS = {
    ' ': 'space',
    'Spacebar': 'space',
    'Escape': 'esc',
    'Esc': 'esc',
    'Enter': 'enter',
    'Return': 'enter',
    'Tab': 'tab',
    'Backspace': 'backspace',
    'Delete': 'delete',
    'Del': 'delete',
    'Insert': 'insert',
    'Ins': 'insert',
    'Home': 'home',
    'End': 'end',
    'PageUp': 'page up',
    'PageDown': 'page down',
    'ArrowUp': 'up',
    'ArrowDown': 'down',
    'ArrowLeft': 'left',
    'ArrowRight': 'right',
    'CapsLock': 'caps lock',
    'NumLock': 'num lock',
    'ScrollLock': 'scroll lock',
    'PrintScreen': 'print screen',
    'Pause': 'pause',
    'ContextMenu': 'menu',
    # A literal '+' / ',' can't sit inside a 'shift+...' string (Shift+'='
    # used to save as the unbindable 'shift++'); these are the names the
    # keyboard package documents for them.
    '+': 'plus',
    ',': 'comma',
}


def js_event_to_hotkey(payload):
    """Translate a JS keydown / mousedown payload to a hotkey string.
    Keyboard payload: {'key': str, 'code': str, 'ctrlKey': bool, ...} →
    'ctrl+f8' / 'alt+t' style. Mouse payload: {'mouseButton': str} →
    'mouse:<btn>' (btn ∈ left/right/middle/x/x2). Returns None on a
    pure-modifier press or unrecognized button."""
    if not isinstance(payload, dict):
        return None
    mb = payload.get('mouseButton')
    if mb:
        mb = str(mb).lower()
        if mb in ('left', 'right', 'middle', 'x', 'x2'):
            return f'mouse:{mb}'
        return None
    key = payload.get('key', '')
    if not key or key in _MODIFIER_KEYS:
        return None
    # Letter / digit: lowercase. F-keys: 'F8' -> 'f8'. Punctuation passes
    # through and is fixed up via the table below.
    norm = _KEY_NAME_FIXUPS.get(key, key)
    if len(norm) == 1:
        norm = norm.lower()
    elif norm.startswith('F') and norm[1:].isdigit():
        norm = norm.lower()
    parts = []
    if payload.get('ctrlKey'):
        parts.append('ctrl')
    if payload.get('altKey'):
        parts.append('alt')
    if payload.get('shiftKey'):
        parts.append('shift')
    parts.append(norm)
    return '+'.join(parts)


# --- hotkey validation + parsing --------------------------------------------

# Refusal reasons, returned to the UI as {'ok': False, 'reason': ...}.
HOTKEY_REASON_LEFT_CLICK = 'left_click_reserved'
HOTKEY_REASON_UNSUPPORTED = 'unsupported_key'
HOTKEY_REASON_RHYTHM_KEY = 'rhythm_key'
HOTKEY_REASON_TEXT = {
    HOTKEY_REASON_LEFT_CLICK:
        'left click is every attack in Genshin and every album click',
    HOTKEY_REASON_UNSUPPORTED:
        'the keyboard package cannot map that key on this layout',
    HOTKEY_REASON_RHYTHM_KEY:
        'the bot presses a s d j k l itself, so every note would trigger it',
}

# Left click is every attack in Genshin and every album-automation click:
# bound to Play it replayed the macro on each attack, bound to Start/Stop
# it toggled the bot on each click. It is also what people press
# "somewhere else" to abandon a capture prompt, which is how it got bound
# by accident. No action may use it.
_FORBIDDEN_BINDINGS = frozenset({'mouse:left'})
_MOUSE_BINDING_BUTTONS = ('left', 'right', 'middle', 'x', 'x2')

# Bot controls can't be a bare rhythm key: the bot presses those itself
# (Arduino HID and software input both reach the hook), so an A note would
# toggle Pause.
_RHYTHM_KEY_NAMES = frozenset(str(k).strip().lower() for k in KEYS)

_LITERAL_KEY_NAMES = {'+': 'plus', ',': 'comma'}

# Stable modifier order so 'shift+ctrl+f8' and 'ctrl+shift+f8' compare
# (and are stored) the same.
_MODIFIER_ORDER = {'ctrl': 0, 'alt': 1, 'alt gr': 1, 'shift': 2,
                   'windows': 3}

# AltGr reaches the hook as the keyboard package's 'alt gr' (scan code
# 541) while Chromium reports it as ctrlKey+altKey, so an AltGr capture is
# stored as 'ctrl+alt+<key>'. Let 541 satisfy plain 'ctrl' / 'alt'.
_ALTGR_SCAN_CODE = 541


def _modifier_kind(name):
    for prefix in ('left ', 'right '):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _split_hotkey(text):
    s = str(text or '').strip().lower()
    if not s:
        return []
    if s == '+':
        return ['+']
    if s.endswith('++'):                 # legacy 'shift++'
        head = s[:-2]
        return (head.split('+') if head else []) + ['+']
    return s.split('+')


def _canonical_key_name(token):
    # keyboard.normalize_name: 'control' -> 'ctrl', 'win' -> 'windows',
    # 'escape' -> 'esc', 'plus' -> '+' ... (raises on an empty token).
    name = keyboard.normalize_name(token.strip())
    return _LITERAL_KEY_NAMES.get(name, name)


def parse_keyboard_hotkey(hotkey):
    """Resolve a keyboard binding for `KeybindManager`'s matcher.

    Returns (canonical, requirements, main_codes):
      canonical    -- normalized string ('ctrl+shift+f8'), modifiers in a
                      fixed order
      requirements -- tuple of frozensets of scan codes, one per modifier;
                      each is satisfied by ANY of its codes being held
      main_codes   -- frozenset of scan codes of the last (main) key

    Names resolve through keyboard.key_to_scan_codes, so left/right
    variants, aliases and layout-specific punctuation behave exactly as
    they did under keyboard.add_hotkey. Raises ValueError for anything the
    package can't map on this layout (dead keys, media keys,
    'unidentified', 'process', ...)."""
    tokens = _split_hotkey(hotkey)
    if not tokens:
        raise ValueError('empty hotkey')
    names = [_canonical_key_name(t) for t in tokens]
    main = names[-1]
    mods = sorted(set(names[:-1]),
                  key=lambda n: (_MODIFIER_ORDER.get(_modifier_kind(n), 9), n))
    requirements = []
    for name in mods:
        codes = set(keyboard.key_to_scan_codes(name))
        if name in ('ctrl', 'alt'):
            codes.add(_ALTGR_SCAN_CODE)
        requirements.append(frozenset(codes))
    main_codes = frozenset(keyboard.key_to_scan_codes(main))
    if not main_codes:
        raise ValueError(f'{main!r} has no scan code')
    return '+'.join(mods + [main]), tuple(requirements), main_codes


def validate_hotkey(action, hotkey):
    """Check a binding before it is saved or installed.

    Returns (canonical_binding, None) when usable, (None, reason) when not;
    reason is one of the HOTKEY_REASON_* codes."""
    raw = str(hotkey or '').strip().lower()
    if not raw:
        return None, HOTKEY_REASON_UNSUPPORTED
    if raw.startswith('mouse:'):
        canonical = 'mouse:' + raw.split(':', 1)[1].strip()
        if canonical in _FORBIDDEN_BINDINGS:
            return None, HOTKEY_REASON_LEFT_CLICK
        if canonical.split(':', 1)[1] not in _MOUSE_BINDING_BUTTONS:
            return None, HOTKEY_REASON_UNSUPPORTED
        return canonical, None
    try:
        canonical, requirements, _main = parse_keyboard_hotkey(raw)
    except Exception:
        return None, HOTKEY_REASON_UNSUPPORTED
    if (action in BOT_ACTIONS and not requirements
            and canonical in _RHYTHM_KEY_NAMES):
        return None, HOTKEY_REASON_RHYTHM_KEY
    return canonical, None


def normalize_hotkey(hotkey):
    """Canonical form for equality checks (duplicate detection). Falls
    back to the stripped/lowercased text when it doesn't parse."""
    raw = str(hotkey or '').strip().lower()
    if not raw:
        return ''
    if raw.startswith('mouse:'):
        return 'mouse:' + raw.split(':', 1)[1].strip()
    try:
        return parse_keyboard_hotkey(raw)[0]
    except Exception:
        return raw


# --- bot orchestration ------------------------------------------------------

# AlbumRunner's "couldn't start" error (user-facing message). Imported
# defensively; an empty tuple in an `except` clause catches nothing.
try:
    from album import AlbumSetupError as _AlbumSetupError
    _ALBUM_SETUP_ERRORS = (_AlbumSetupError,)
except ImportError:
    _ALBUM_SETUP_ERRORS = ()


class BotController:
    """Owns the bot worker thread and the events it watches. Exposes
    start / pause / resume / stop / toggle_debug methods called from the
    UI thread (or from hotkey callbacks on KeybindManager's
    hotkey-dispatch worker thread)."""

    STATE_IDLE = 'idle'
    STATE_RUNNING = 'running'
    STATE_PAUSED = 'paused'
    STATE_STOPPING = 'stopping'

    # Shown in the Status card when a run ends on an exception with no
    # more specific `last_error` reported by the runner itself.
    CRASH_MESSAGE = 'Bot stopped unexpectedly — see Logs'
    ALBUM_FAILED_MESSAGE = 'Album run failed — see Logs'
    BACKEND_UNAVAILABLE_PREFIX = 'Input backend unavailable — '

    def __init__(self, on_status, controller_provider=None):
        self._on_status = on_status
        # Optional callable returning the long-lived InputBackend shared
        # with the macro tool. If it accepts a `cancel_evt` keyword it
        # gets this controller's stop event, so a Stop during a slow
        # backend build (Arduino's ~2 s settle) is honored. When a
        # provider is configured, a None return / exception is a hard,
        # user-visible failure — the runners are never allowed to fall
        # back to building their own ArduinoHIDController (that fallback
        # ignores the selected Input backend and would race the macro
        # tool for the COM port). Without a provider (CLI-style use) the
        # runners still build their own.
        self._controller_provider = controller_provider
        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()
        self._debug_evt = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        # Serializes restart_in_mode against itself so rapid mode-radio
        # toggles don't interleave a stop+start with another stop+start.
        self._restart_lock = threading.Lock()
        # Command generation, bumped (under _lock) by every stop(). A
        # restart_in_mode that is blocked joining the old worker re-checks
        # it before starting the new mode, so a user Stop that lands
        # during that join wins instead of being silently undone.
        self._generation = 0
        # True once anything reported a non-empty `last_error` during the
        # current run — the crash fallback must not clobber a specific
        # message (e.g. "Not on album page") with the generic one.
        self._run_error_reported = False
        # Last merged album_progress dict (None = no album run yet / reset
        # by Start). See _merge_album_progress.
        self._album_progress = None
        # True from Start until the worker's finalizer has published
        # 'idle'. Every state transition (Start, Stop, Pause, worker
        # finalization) sets `state` AND emits it while holding `_lock`,
        # and Stop / Pause decide on this flag (not thread liveness, which
        # stays True for a moment after the finalizer ran). Otherwise
        # Stop could publish 'stopping' after the finalizer's 'idle' (UI
        # stuck on "Stopping…"), or Pause could publish 'paused' for a
        # run that already ended.
        self._run_active = False
        self._timer_boosted = False
        self.state = self.STATE_IDLE
        self._mode = ''
        self._mode_options = {}

    def is_running(self):
        return self._thread is not None and self._thread.is_alive()

    def is_stopping(self):
        """Worker still alive but a stop has been requested."""
        return self.is_running() and self._stop_evt.is_set()

    @property
    def generation(self):
        return self._generation

    @property
    def debug_enabled(self):
        return self._debug_evt.is_set()

    def start(self, mode, options):
        """Spawn the worker. mode: 'standalone' | 'album'.
        options for album: {'songs': int, 'difficulty': str,
        'replay_canorus': bool, 'debug': bool}."""
        with self._lock:
            return self._start_locked(mode, options)

    def _start_locked(self, mode, options):
        if self.is_running():
            return False
        self._stop_evt.clear()
        self._pause_evt.clear()
        if options.get('debug', False):
            self._debug_evt.set()
        else:
            self._debug_evt.clear()

        self._mode = mode
        self._mode_options = dict(options)
        self._run_error_reported = False
        self._run_active = True
        self.state = self.STATE_RUNNING
        # A new Start clears whatever the previous run reported:
        # last_error, the album progress strip (the album runner re-emits
        # it from index 0) and the elapsed-clock origin (set again once
        # the run actually begins, see _mark_run_started).
        self._emit({'state': self.state, 'mode': mode,
                    'debug': self._debug_evt.is_set(),
                    'last_error': '',
                    'album_progress': None,
                    'run_started_at': 0})

        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f'bot-{mode}')
        self._thread.start()
        return True

    def stop(self):
        """Request stop. Never blocks on anything but the short state lock
        (never on a worker join). Returns the new command generation (see
        restart_in_mode)."""
        with self._lock:
            self._generation += 1
            return self._stop_locked()

    def _stop_if_generation(self, expected):
        """restart_in_mode's internal stop: bump + stop ONLY if no other
        stop() happened since `expected` was observed (checked and bumped
        under one _lock hold). Returns the new generation, or None when an
        external Stop got in first — the caller must abort."""
        with self._lock:
            if self._generation != expected:
                return None
            self._generation += 1
            return self._stop_locked()

    def _stop_locked(self):
        """Stop body; caller holds _lock and already bumped the generation.
        Returns the current generation."""
        gen = self._generation
        if not self._run_active:
            # Nothing running — or the worker already published its
            # final 'idle'; don't overwrite that with 'stopping'.
            self.state = self.STATE_IDLE
            self._emit({'state': self.state})
            return gen
        # Reflect "stopping" immediately so the UI updates on the next
        # status tick instead of waiting for the worker thread to
        # actually exit (which can take 100ms+ if it has to tear down a
        # cv2 window or finish the current detector poll).
        self._stop_evt.set()
        self._pause_evt.clear()  # unblock any pause-waiters
        self.state = self.STATE_STOPPING
        self._emit({'state': self.state})
        return gen

    def pause_toggle(self):
        # Ignore while stopping (flipping the pause event / publishing
        # "paused" would only confuse the UI — the run is on its way out)
        # and once the worker finalized. Decided under the state lock so
        # a Pause can't lose a race to Stop + exit and publish 'paused'
        # for a run that already ended.
        with self._lock:
            if not self._run_active or self._stop_evt.is_set():
                return
            if self._pause_evt.is_set():
                self._pause_evt.clear()
                self.state = self.STATE_RUNNING
            else:
                self._pause_evt.set()
                self.state = self.STATE_PAUSED
            self._emit({'state': self.state})

    def set_debug(self, enabled):
        """Explicitly set (not toggle) the debug-viz flag. Safe while idle
        — the value is then just the preset the next run starts with
        (start() re-derives it from its options). Returns the new value."""
        enabled = bool(enabled)
        if enabled:
            self._debug_evt.set()
        else:
            self._debug_evt.clear()
        self._emit({'debug': enabled})
        return enabled

    def toggle_debug(self):
        """Flip the debug-viz flag. Returns the new value."""
        return self.set_debug(not self._debug_evt.is_set())

    def restart_in_mode(self, mode, options, expected_generation=None):
        """Live mode switch. Stops the running worker (blocking up to 5s
        for clean exit), then starts a fresh one in `mode`. Returns True
        on successful start. Used by the UI's mode radio when toggled
        while the bot is running so the user doesn't have to manually
        Stop → flip → Start. Serialized via _restart_lock so rapid
        toggles don't race two stop+start sequences against each other.

        Refuses (returns False) when a Stop is already in flight at entry,
        or when ANY other stop() lands after the request was made — before
        our own internal stop, while we join the old worker, or right
        before the new start. The user's Stop always wins over a pending
        mode switch.

        `expected_generation` is the command generation observed when the
        switch was requested (the bridge captures it before it waits for
        its engine lock); None = capture it here at entry. It is validated
        atomically (under _lock) together with our internal stop's bump,
        and again together with the new start — so there is no gap in
        which a Stop could be absorbed into the restart's own generation."""
        with self._restart_lock:
            with self._lock:
                entry_gen = (self._generation if expected_generation is None
                             else expected_generation)
                if self._generation != entry_gen:
                    return False
            if self.is_running():
                if self._stop_evt.is_set():
                    return False
                gen = self._stop_if_generation(entry_gen)
                if gen is None:
                    return False
                t = self._thread
                if t is not None:
                    t.join(timeout=5.0)
            else:
                gen = entry_gen
            with self._lock:
                if self._generation != gen:
                    return False
                return self._start_locked(mode, options)

    def shutdown(self):
        """Final teardown — called on UI close. Stop the bot and wait."""
        self.stop()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        if self._timer_boosted:
            restore_timer()
            self._timer_boosted = False

    def _emit(self, update):
        # Runners report failures through this same callback
        # ({'last_error': ...}); remember that one was reported so the
        # generic crash message below doesn't overwrite it. An empty
        # string is a runner CLEARING its earlier error (e.g. the
        # minimized-window wait ended) — re-arm the fallback then.
        if isinstance(update, dict) and 'last_error' in update:
            self._run_error_reported = bool(update.get('last_error'))
        if isinstance(update, dict) and 'album_progress' in update:
            update = dict(update)
            update['album_progress'] = self._merge_album_progress(
                update['album_progress'])
        try:
            self._on_status(update)
        except Exception:
            pass

    def _merge_album_progress(self, value):
        """album_progress updates from the runner: None resets; a dict is
        merged over the previous value (the runner normally sends the full
        object, a partial one still works). Lists are copied — the runner
        may keep mutating its own `results` list, and the drain's
        change-detection compares against the previous snapshot by value,
        so an aliased list would hide the change."""
        if not isinstance(value, dict):
            self._album_progress = None
            return None
        merged = dict(self._album_progress or {})
        for k, v in value.items():
            merged[k] = list(v) if isinstance(v, (list, tuple)) else v
        self._album_progress = merged
        return dict(merged)

    def _mark_run_started(self):
        """Elapsed-clock origin for the UI (`run_started_at`, epoch secs):
        set once the run actually begins (backend built, runner about to
        start); 0 from Start until then. Kept after the run ends so the
        UI can show the final elapsed; the next Start resets it."""
        self._emit({'run_started_at': time.time()})

    def _report_error(self, message):
        """Surface `message` as last_error unless this run already
        reported something more specific. Returns True if it was set."""
        if self._run_error_reported:
            return False
        self._emit({'last_error': message})
        return True

    def report_error(self, message):
        """Public hook for the UI layer (e.g. a backend that died mid-run):
        same first-error-wins rule as the runners' own reports."""
        return self._report_error(message)

    def _report_crash(self):
        # A stop-triggered abort (e.g. "album-init aborted by stop_evt")
        # is the user's own Stop, not a failure worth flagging.
        if self._stop_evt.is_set():
            return
        self._report_error(self.CRASH_MESSAGE)

    def _resolve_controller(self):
        """Call the provider → (controller or None, failure detail)."""
        provider = self._controller_provider
        try:
            if _accepts_kwarg(provider, 'cancel_evt'):
                ctrl = provider(cancel_evt=self._stop_evt)
            else:
                ctrl = provider()
        except SystemExit as e:
            print(f"[ui] input backend init exited ({e.code!r})")
            return None, ''
        except Exception as e:
            print(f"[ui] controller_provider failed: {e}")
            return None, str(e)
        return ctrl, ''

    def _ensure_system_setup(self):
        """One-time DPI + timer boost. Idempotent across runs because
        timeBeginPeriod/EndPeriod are reference-counted by the OS."""
        set_dpi_aware()
        if not self._timer_boosted:
            self._timer_boosted = boost_timer()

    def _run(self):
        try:
            self._ensure_system_setup()
            ctrl = None
            if self._controller_provider is not None:
                ctrl, detail = self._resolve_controller()
                if ctrl is None:
                    # Hard failure — never let the runners fall back to
                    # building their own backend. Silent if the user hit
                    # Stop while the backend was still being built.
                    if not self._stop_evt.is_set():
                        msg = (self.BACKEND_UNAVAILABLE_PREFIX
                               + (detail or 'see Logs'))
                        print(f"[ui] {msg}")
                        self._report_error(msg)
                    return
            if self._stop_evt.is_set():
                return
            if self._mode in ('standalone', 'album'):
                self._mark_run_started()
            if self._mode == 'standalone':
                run_standalone(self._stop_evt, self._debug_evt,
                               status_cb=self._emit,
                               pause_evt=self._pause_evt,
                               controller=ctrl)
                # run_standalone only returns without a stop request when
                # it couldn't find (or lost) the game window. The runner
                # normally says which via last_error; this is the floor.
                if not self._stop_evt.is_set():
                    self._report_error(self.CRASH_MESSAGE)
            elif self._mode == 'album':
                opts = self._mode_options
                runner = AlbumRunner(replay_canorus=opts.get('replay_canorus', False),
                                     difficulty=opts.get('difficulty', ALBUM_DIFFICULTY),
                                     mid_song_start=opts.get('mid_song_start', False),
                                     stop_evt=self._stop_evt,
                                     pause_evt=self._pause_evt,
                                     debug_evt=self._debug_evt,
                                     status_cb=self._emit,
                                     controller=ctrl)
                try:
                    result = runner.run(
                        songs_count=opts.get('songs', ALBUM_SONG_COUNT))
                finally:
                    runner.close()
                # The runner reports its own specific reason on failure;
                # this is the floor if it somehow didn't.
                if result == 'failed' and not self._stop_evt.is_set():
                    self._report_error(self.ALBUM_FAILED_MESSAGE)
            else:
                print(f"[ui] unknown mode: {self._mode}")
                self._report_error(self.CRASH_MESSAGE)
        except _ALBUM_SETUP_ERRORS as e:
            # Expected setup failure (game window missing / closed, stop
            # during the window wait). Message is user-facing; the runner
            # usually reported it already — don't log it as a crash.
            print(f"[ui] album setup: {e}")
            if not self._stop_evt.is_set():
                self._report_error(str(e) or self.ALBUM_FAILED_MESSAGE)
        except SystemExit as e:
            # Defensive: the bundled runners and backends no longer
            # sys.exit() (ArduinoConnectionError / AlbumSetupError replaced
            # it), but an older or third-party adapter might. In a worker
            # thread that silently ends the thread and the UI just flips
            # to idle; make it visible.
            # Deliberately SystemExit only, not BaseException:
            # KeyboardInterrupt is only ever raised in the main thread,
            # so there is nothing else here worth swallowing.
            print(f"[ui] worker exited via sys.exit({e.code!r})")
            self._report_crash()
        except Exception as e:
            if self._stop_evt.is_set():
                # Abort raised by the user's own Stop (e.g. "album-init
                # aborted by stop_evt") — not a crash, no traceback.
                print(f"[ui] worker stopped: {e}")
            else:
                print(f"[ui] worker crashed: {e}")
                try:
                    traceback.print_exc()
                except Exception:
                    pass
            self._report_crash()
        finally:
            # Final state under the state lock (see _run_active): after
            # this, Stop / Pause see the run as over and can't publish a
            # stale 'stopping' / 'paused' on top of this 'idle'.
            with self._lock:
                self._run_active = False
                self.state = self.STATE_IDLE
                # Re-emit debug too: after the run it is just the preset
                # for the next Start (the viz window itself is gone).
                self._emit({'state': self.state, 'fps': 0.0, 'song': '',
                            'debug': self._debug_evt.is_set()})


# --- macro tool -------------------------------------------------------------

class MacroResult(dict):
    """Outcome of a MacroController command: a plain dict for the JS
    bridge (`{'ok': bool, 'reason': str, 'message': str, ...}`) that is
    also truthy/falsy on `ok`, so callers and tests written against the
    old bool returns keep working unchanged."""

    def __bool__(self):
        return bool(self.get('ok'))


def _macro_ok(**extra):
    return MacroResult(ok=True, **extra)


def _macro_refused(reason, message='', **extra):
    return MacroResult(ok=False, reason=reason, message=message, **extra)


def _play_alert_sound():
    """Short system 'attention' sound for in-game feedback, where the game
    window covers this app's UI. Fire-and-forget on a daemon thread so a
    hotkey dispatcher is never delayed; never raises (no sound device,
    non-Windows, ...)."""
    def run():
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass
    try:
        threading.Thread(target=run, daemon=True, name='macro-beep').start()
    except Exception:
        pass


# (frequency Hz, length ms): a rising note for "worked", a low one for
# "failed", so the user can tell in game which one was counted.
_RESULT_TONES = {'good': ((988, 60), (1319, 90)), 'bad': ((330, 160),)}


def _play_result_sound(result):
    """Confirm an in-game worked / failed press. Same rules as
    _play_alert_sound: off-thread, never raises."""
    def run():
        try:
            import winsound
            for frequency, length in _RESULT_TONES.get(result, ()):
                winsound.Beep(frequency, length)
        except Exception:
            pass
    try:
        threading.Thread(target=run, daemon=True, name='macro-tone').start()
    except Exception:
        pass


# Hotkey-string modifier names -> the names the `keyboard` package reports
# in hook events (left/right variants differ).
_CHORD_KEY_ALIASES = {
    'ctrl': {'ctrl', 'left ctrl', 'right ctrl', 'control'},
    'control': {'ctrl', 'left ctrl', 'right ctrl', 'control'},
    'shift': {'shift', 'left shift', 'right shift'},
    'alt': {'alt', 'left alt', 'right alt', 'alt gr'},
    'windows': {'windows', 'left windows', 'right windows'},
}


def _kb_name_variants(name):
    """{name, keyboard-canonical name}. Stored bindings use hotkey-string
    spellings ('plus', 'comma', 'escape') while hook events report the
    key's own name ('+', ',', 'esc'); comparing both forms keeps those
    keys matched."""
    name = (name or '').strip().lower()
    if not name:
        return set()
    out = {name}
    try:
        out.add(str(keyboard.normalize_name(name)).lower())
    except Exception:
        pass
    return out


def _hotkey_chord_parts(binding):
    """{part: event-name aliases} for a modifier chord like 'ctrl+y'.
    Empty for mouse bindings and single keys — those are filtered whole
    by the recorder's exclusion sets instead."""
    b = (binding or '').strip().lower()
    if not b or b.startswith('mouse:') or '+' not in b:
        return {}
    parts = {}
    for part in b.split('+'):
        part = part.strip()
        if part:
            names = set(_CHORD_KEY_ALIASES.get(part, {part}))
            names |= _kb_name_variants(part)
            parts[part] = names
    return parts


class MacroController:
    """Standalone-of-macro_tool.py adapted for the UI. Records keyboard
    keys + mouse BUTTONS (no cursor movement, no wheel) from inside
    Genshin (foreground-gated), replays them via the shared input
    backend, and persists numbered slots under `macros_dir()`.

    Three states: idle / recording / playing. Mutually exclusive with the
    rhythm bot — the UI confirms with the user before stopping one to
    start the other (see BridgeApi).

    Commands return `MacroResult` (truthy on success). User-actionable
    failures also land in `snapshot()['macro_error']` until the next
    successful command, so the Macros tab can show them even when the
    command came from an in-game hotkey."""

    STATE_IDLE = 'idle'
    STATE_RECORDING = 'recording'
    STATE_PLAYING = 'playing'

    SLOT_TIMEOUT_S = 4.0
    TRIGGER_DEBOUNCE_S = 0.25
    # Live event count pushed while recording (the full snapshot reads
    # every slot file, so the ticker sends only this one field).
    LIVE_COUNT_INTERVAL_S = 0.25
    # Slot picker polls the foreground at this cadence and cancels as
    # soon as the user leaves the game.
    SLOT_FOCUS_POLL_S = 0.1

    def __init__(self, controller_provider, on_status):
        # Shared with BotController so we don't fight for the COM port.
        self._controller_provider = controller_provider
        self._on_status = on_status
        self._lock = threading.Lock()
        # Serialize whole user commands (play active, interrupt, stop).
        # `_lock` only protects field snapshots and is released while an
        # interrupted worker joins. Without this outer lock, a stop hotkey
        # can target the old worker during that hand-off and miss the new
        # playback that starts immediately after.
        self._command_lock = threading.Lock()
        # Last trigger time per playback source. Repeated callbacks refresh
        # the timestamp so holding/spamming a macro hotkey cannot restart it
        # as soon as the current playback exits. Protected by _command_lock.
        self._last_play_trigger_ts = {}
        self._state = self.STATE_IDLE
        # Event buffer + auto-repeat suppression + playback timing live
        # in MacroEngine. We own the state machine, hooks, foreground
        # gating, slot-picker, and exclusion filter — see macro_engine.py
        # for the contract split.
        self._engine = MacroEngine()
        self._kb_hook = None
        self._mouse_hook = None
        self._play_thread = None
        self._stop_play_evt = threading.Event()
        self._playing_slot = None
        self._playing_name = ''
        self._playing_source = ''
        # Bumped by every playback start (status `macro_play_gen`), so the
        # UI sees a new playback even when the drain coalesces an
        # interrupt into "still playing" — same slot included.
        self._play_gen = 0
        # Bindings reserved as macro hotkeys — filtered out of capture so
        # the user pressing the record-stop key doesn't end up inside the
        # macro itself.
        self._excluded_kb = set()
        self._excluded_mouse = set()
        # Slot-pending state — armed for SLOT_TIMEOUT_S after a save/load
        # hotkey fires. Only one pending action at a time; re-arming
        # cancels the prior one.
        self._pending_action = None
        self._pending_slot_bank = 0
        self._pending_lock = threading.Lock()
        # Set to cancel the current picker's watcher thread (timeout +
        # leave-the-game). One Event per armed picker.
        self._pending_cancel_evt = None
        # Buffer revision when the picker was armed (None = not armed).
        self._pending_rev = None
        # Suppressing keyboard hook for the picker + scan codes whose
        # press it swallowed -> monotonic time swallowed (their repeats /
        # release are swallowed too, until PICKER_SWALLOW_MAX_S).
        self._picker_hook = None
        self._picker_swallowed = {}
        self._picker_expiry_timer = None
        # Two-press guard for in-game Record / Load hotkeys over an
        # unsaved buffer: (action, armed_at, hint) or None.
        self._discard_armed = None
        # Recording-session guard. Hook callbacks are installed with the
        # id of the session they belong to and append only while that id
        # is the live session, under `_rec_lock` — which start / stop take
        # too. A callback that was paused inside the hook therefore can't
        # append after the recording ended (or into the next recording),
        # and stop waits for an append already in progress.
        self._rec_lock = threading.Lock()
        self._rec_session = 0            # last session id handed out
        self._rec_live_session = None    # id of the recording in progress
        # key id -> the recorded 'down' event dict of a key still held.
        self._rec_down_objs = {}
        # Record-hotkey chord (e.g. ctrl+y) as hook event names, and the
        # exact event dicts of EVERY press of it since recording started
        # (+ their releases): each one is a record-hotkey trigger, and with
        # the dispatcher delayed two presses can both land before the first
        # queued Stop runs — that Stop removes them all. See
        # _note_chord_press_locked.
        self._rec_chord_mod_parts = []   # one alias set per modifier part
        self._rec_chord_mods = set()
        self._rec_chord_main = set()
        self._rec_chord_presses = []     # [{'objs': [...], 'key_ids': set()}]
        # Status publication order: every snapshot / live-count push gets
        # a generation under `_lock`; `_publish` drops anything older than
        # what was already handed to on_status.
        self._status_gen = 0
        self._published_gen = 0          # in-memory field group
        self._published_slots_gen = 0    # slot-file field group
        self._publish_lock = threading.Lock()
        # Set by shutdown() under `_lock`; record / play / picker starts
        # refuse with reason 'closing' once it is set.
        self._shut_down = False
        # Buffer revision — bumped whenever the buffer's contents or the
        # slot it belongs to change (record start/stop, load, editor
        # apply, loaded slot cleared). The JS events editor pins the
        # revision it fetched and the bridge refuses a stale editor Save,
        # so edits made against slot A can never be written into slot B
        # after B was loaded (equal event counts used to hide that).
        self._buffer_rev = 0
        # Last user-actionable failure for the Macros status pill.
        # Cleared by the next successful command.
        self._error = ''
        # Inputs pressed during the current recording: key id -> recorded
        # name, and mouse buttons. A release is recorded only if its press
        # was (see _on_kb_event).
        self._rec_held_keys = {}
        self._rec_held_mouse = set()
        # Chord parts (record hotkey, e.g. ctrl+y) still physically held
        # when recording started — their presses/releases are dropped
        # until the key comes up once.
        self._rec_ignore_parts = {}
        self._rec_ticker_stop = None
        # Event count of the macro currently playing (an active slot's
        # count can differ from the working buffer's).
        self._playing_events = 0
        # {label: binding} of hotkeys a replayed input could trigger; see
        # set_hotkeys.
        self._hotkeys = {}
        # Worked / failed counts per macro contents, and the last run they
        # apply to (a dict once anything has been played).
        self._tally = RunTally(macros_dir() / RUN_TALLY_FILE)
        self._last_run = None
        # Slot files as last read: {n: ((mtime, size), info)}. The status
        # snapshot needs every slot; only changed files are parsed again.
        self._slot_cache = {}
        self._slot_cache_lock = threading.Lock()
        # Contents of the loaded slot's file when the buffer last matched
        # it. A different key on disk means something else rewrote it.
        self._loaded_key = ''
        self._disk_newer = False
        self._polled_grid = None
        # Checks for the working macro: (what they were computed for,
        # sentences, inputs it presses).
        self._buffer_checks = (None, [], set())

    # ---- introspection ----

    def state(self):
        return self._state

    def is_busy(self):
        return self._state != self.STATE_IDLE

    def list_slots(self):
        d = macros_dir()
        if not d.exists():
            return []
        return [n for n in range(1, MACRO_SLOT_COUNT + 1)
                if (d / f'macro_{n}.json').exists()]

    def slot_names(self):
        """Return {slot_n: name} for occupied slots. Names live inside
        each slot file's `name` field; legacy bare-list files (from any
        v1 saves before names landed) report '' so the UI shows the
        generic 'saved' tag instead of a missing-name placeholder."""
        d = macros_dir()
        names = {}
        if not d.exists():
            return names
        for n in range(1, MACRO_SLOT_COUNT + 1):
            info = self._slot_info(n)
            if info is not None:
                names[n] = info['name']
        return names

    def _slot_info(self, n):
        """What slot n's file holds: {name, key, events, duration, inputs,
        checks}; None when the slot is empty. `key` is '' for a file that
        can't be read. Parsed once per file change."""
        path = macros_dir() / f'macro_{n}.json'
        try:
            st = path.stat()
        except OSError:
            with self._slot_cache_lock:
                self._slot_cache.pop(n, None)
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        with self._slot_cache_lock:
            cached = self._slot_cache.get(n)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        info = {'name': '', 'key': '', 'events': 0, 'duration': 0.0,
                'inputs': set(), 'checks': []}
        try:
            events, name = MacroEngine.read(path)
            info.update(name=name, key=macro_key(events),
                        events=len(events),
                        duration=max((float(e.get('time') or 0.0)
                                      for e in events), default=0.0),
                        inputs=pressed_inputs(events),
                        checks=check_events(events, name))
        except Exception:
            pass
        with self._slot_cache_lock:
            self._slot_cache[n] = (stamp, info)
        return info

    def slot_details(self):
        """{slot: {events, duration, good, bad, checks}} for the grid."""
        hotkeys = self._hotkeys
        out = {}
        for n in range(1, MACRO_SLOT_COUNT + 1):
            info = self._slot_info(n)
            if info is None:
                continue
            good, bad = self._tally.counts(info['key'])
            out[n] = {
                'events': info['events'],
                'duration': round(info['duration'], 3),
                'good': good, 'bad': bad,
                'checks': (info['checks']
                           + hotkey_clashes(info['inputs'], hotkeys)),
            }
        return out

    def set_hotkeys(self, hotkeys):
        """Tell the checks which hotkeys a replayed input could trigger:
        {label: binding}, or {} for a backend whose inputs never reach our
        listener (Arduino)."""
        hotkeys = dict(hotkeys or {})
        if hotkeys != self._hotkeys:
            self._hotkeys = hotkeys
            self._emit()

    # Slot-grid fields come from slot files, read outside `_lock`; every
    # other status field is in-memory state (see _core_status_locked).
    _SLOT_STATUS_FIELDS = ('macro_slots', 'macro_slot_names',
                           'macro_slot_info')

    def snapshot(self):
        """Status fields the UI drain pushes to JS.

        Every in-memory state field is read together under `_lock` and
        stamped with a fresh `macro_status_gen`; the slot-file reads (grid
        names) come after, outside the lock. `_emit` publishes through
        `_publish`, which drops field groups older than ones already
        published — so a 'recording' snapshot that lost the race to the
        slot-file reads can never land after (and stick over) the newer
        'idle' one."""
        with self._lock:
            snap = self._core_status_locked()
        snap['macro_slots'] = self.list_slots()
        snap['macro_slot_names'] = self.slot_names()
        snap['macro_slot_info'] = self.slot_details()
        return snap

    def _core_status_locked(self):
        """All in-memory status fields + a new generation. Caller holds
        `_lock`. The live-count ticker publishes this whole group (not
        just the count), so a newer tick can never supersede a stalled
        full snapshot's state / rev / dirty / loaded with nothing."""
        self._status_gen += 1
        pending, hint = self._pending_status_locked()
        return {
            'macro_status_gen': self._status_gen,
            'macro_state': self._state,
            'macro_events': self._engine.event_count(),
            'macro_loaded': self._engine.loaded_slot() or 0,
            'macro_dirty': self._engine.is_dirty(),
            # 'save' / 'load' (slot picker armed) or 'confirm_record' /
            # 'confirm_load' (hotkey discard guard armed); '' = none.
            'macro_pending': pending,
            # Ready-to-show text for macro_pending ('' = none).
            'macro_pending_hint': hint,
            'macro_playing_slot': self._playing_slot or 0,
            'macro_playing_name': self._playing_name,
            'macro_playing_source': self._playing_source,
            # Events in the macro that is playing — an active slot's
            # count differs from the working buffer's. 0 when idle.
            'macro_playing_events': self._playing_events,
            # Playback generation (see __init__).
            'macro_play_gen': self._play_gen,
            # Buffer revision for the events editor (see __init__).
            'macro_rev': self._buffer_rev,
            # Last user-actionable failure ('' = none).
            'macro_error': self._error,
            # The run the worked / failed marks apply to (None = nothing
            # played yet) and what to know about the working macro.
            'macro_last_run': self._last_run_status_locked(),
            'macro_checks': self._buffer_checks_locked(),
            # The loaded slot's file was rewritten by something else while
            # the working macro has unsaved changes.
            'macro_disk_newer': bool(self._disk_newer
                                     and self._engine.is_dirty()),
        }

    def _buffer_checks_locked(self):
        if self._state == self.STATE_RECORDING:
            return []
        loaded = self._engine.loaded_slot()
        info = self._slot_info(loaded) if loaded else None
        name = info['name'] if info else ''
        subject = (self._buffer_rev, name)
        if self._buffer_checks[0] != subject:
            events = self._engine.events
            self._buffer_checks = (subject, check_events(events, name),
                                   pressed_inputs(events))
        return (self._buffer_checks[1]
                + hotkey_clashes(self._buffer_checks[2], self._hotkeys))

    def _pending_status_locked(self):
        action = self._pending_action
        if action:
            label = 'Save' if action == 'save' else 'Load'
            return action, (f'{label} (in Genshin): 1-9 picks slots 1-9; '
                            f'0 then 1-9 picks 10-18. Esc or leaving the '
                            f'game cancels.')
        armed = self._discard_armed
        if armed and time.monotonic() - armed[1] <= self.DISCARD_CONFIRM_S:
            return f'confirm_{armed[0]}', armed[2]
        return '', ''

    def event_count(self):
        return self._engine.event_count()

    def error(self):
        return self._error

    def set_error(self, message):
        """Publish a user-actionable failure detected outside the
        controller (bridge level: game window missing / focus refused,
        bot hand-off timed out, ...) so every macro error surfaces in
        the same status field. '' clears it."""
        message = str(message or '').strip()
        changed = message != self._error
        self._error = message
        if message:
            print(f"[macro] {message}")
        if changed:
            self._emit()

    def clear_error(self):
        self.set_error('')

    def _fail(self, reason, message, **extra):
        """Refusal the user can act on: logged, stored for the status
        pill, returned to the bridge. Never emits — callers emit after
        releasing `_lock` (the snapshot reads every slot file)."""
        self._error = message
        print(f"[macro] {message}")
        return _macro_refused(reason, message, **extra)

    def _succeed(self, **extra):
        self._error = ''
        return _macro_ok(**extra)

    @staticmethod
    def _closing_refusal():
        print("[macro] start refused - the app is closing")
        return _macro_refused('closing', 'The app is closing.')

    def _finish(self, result, err_before):
        """Emit after a command — outside every lock — when something the
        UI shows changed: success, or a new / cleared error. Plain
        refusals (debounce, already playing) stay silent so hotkey spam
        doesn't re-read every slot file."""
        if result or self._error != err_before:
            self._emit()
        return result

    def get_events(self):
        """Copy of the buffer for the JS event editor. Each event is
        shallow-copied so JS edits to one don't smear into our state."""
        return [dict(ev) for ev in self._engine.events]

    def get_events_snapshot(self):
        """Buffer copy plus the revision / loaded slot it belongs to,
        read together so the editor pins exactly what it is editing."""
        with self._lock, self._rec_lock:
            return {
                'events': [dict(ev) for ev in self._engine.events],
                'rev': self._buffer_rev,
                'loaded': self._engine.loaded_slot() or 0,
                'dirty': self._engine.is_dirty(),
                'state': self._state,
            }

    def set_events(self, events):
        """Replace the buffer with a JS-edited list (no revision check,
        no persistence). The editor's Save uses `apply_events`."""
        return self.apply_events(events)

    def apply_events(self, events, expected_rev=None, expected_slot=None,
                     persist=False):
        """Replace the buffer with a JS-edited list. Engine handles
        per-event validation + sort. Serialized with every other buffer /
        slot command, and refused ('stale', no error set — the editor
        asks the user) when the buffer moved on since the editor fetched:
          - `expected_rev` must equal the current buffer revision;
          - `expected_slot` (> 0) must still be the loaded slot, so edits
            made to slot A never land in slot B.
        With `persist`, the cleaned events are also written back to the
        loaded slot (keeping its name) inside the same command hold, so
        nothing can interleave between apply and save. An all-empty
        result is never persisted — the buffer is left untouched and
        the caller offers Clear slot instead ('empty').

        Result extras: rev, count, dropped, applied, saved_slot, loaded."""
        err_before = self._error
        result = self._apply_events(events, expected_rev, expected_slot,
                                    persist)
        return self._finish(result, err_before)

    def _apply_events(self, events, expected_rev, expected_slot, persist):
        with self._command('apply edited events',
                           timeout=self._SLOT_CMD_WAIT_S) as ok:
            if not ok:
                return self._fail('busy', 'Another macro command is still '
                                          'running - try again.')
            if self._state != self.STATE_IDLE:
                return self._fail(self._state, f"Can't change the macro "
                                               f"while {self._state}.")
            if not isinstance(events, list):
                return self._fail('bad_payload', 'Edited events were not a '
                                                 'list - nothing applied.')
            loaded = self._engine.loaded_slot() or 0
            stale = self._stale_check(expected_rev, expected_slot, loaded)
            if stale is not None:
                return stale
            # Validate on a scratch engine first: an empty result must not
            # replace the buffer when the caller wanted it persisted.
            cleaned = MacroEngine().replace_events(events) or []
            dropped = len(events) - len(cleaned)
            target = loaded if persist else 0
            if target and not cleaned:
                print(f"[macro] edit refused - every event was removed; "
                      f"slot {target} left unchanged")
                return _macro_refused(
                    'empty', f'Every event was removed - slot {target} '
                             'was not changed.',
                    rev=self._buffer_rev, loaded=loaded, dropped=dropped)
            with self._lock:
                self._engine.replace_events(cleaned)
                self._buffer_rev += 1
                rev = self._buffer_rev
            print(f"[macro] events replaced - {len(cleaned)} valid"
                  + (f", {dropped} dropped" if dropped else ''))
            extra = {'rev': rev, 'count': len(cleaned), 'dropped': dropped,
                     'applied': True}
            if target:
                written = self._write_slot_locked(target, None)
                if not written:
                    written.update(extra, saved_slot=0, loaded=loaded)
                    return written
            result = self._succeed(saved_slot=target, loaded=loaded, **extra)
            if dropped:
                self._error = (f"{dropped} invalid event"
                               f"{'s were' if dropped != 1 else ' was'} "
                               f"dropped - see the Logs tab.")
            return result

    def _stale_check(self, expected_rev, expected_slot, loaded):
        """None when the caller's view of the buffer is current, else a
        'stale' refusal carrying the current rev / loaded slot."""
        if expected_rev is not None:
            try:
                rev_ok = int(expected_rev) == self._buffer_rev
            except (TypeError, ValueError):
                rev_ok = False
            if not rev_ok:
                print(f"[macro] edit refused - the macro changed since the "
                      f"editor loaded it (rev {expected_rev} -> "
                      f"{self._buffer_rev})")
                return _macro_refused(
                    'stale', 'The macro changed since the editor loaded it.',
                    rev=self._buffer_rev, loaded=loaded)
        # expected_slot is checked whenever given — 0 included: an editor
        # opened on an unassigned buffer must not persist=False over a
        # buffer that has since been tied to a slot (Save-to-slot from the
        # grid), or that slot silently keeps its old events.
        if expected_slot is not None:
            try:
                expected = int(expected_slot)
            except (TypeError, ValueError):
                expected = None
            if expected != loaded:
                was = (f'slot {expected_slot}' if expected
                       else 'an unsaved macro')
                now = f'slot {loaded}' if loaded else 'no slot'
                print(f"[macro] edit refused - editor was showing {was}, "
                      f"{now} is loaded now")
                return _macro_refused(
                    'stale', f'The editor was showing {was}, but {now} is '
                             f'loaded now.',
                    rev=self._buffer_rev, loaded=loaded)
        return None

    # ---- record ----

    def start_record(self, excluded_kb, excluded_mouse, chord=None,
                     track_chord=None):
        """Install the capture hooks and start a fresh buffer.

        `chord` is the record hotkey when recording was started FROM it
        (e.g. 'ctrl+y'): chord keys still held right now are ignored until
        they come up, so the hotkey itself never lands in the macro.
        `track_chord` (defaults to `chord`) is the record hotkey binding
        whichever way recording started: its presses during the recording
        are tracked so a hotkey Stop can remove exactly the press that
        stopped it (see stop_record)."""
        err_before = self._error
        return self._finish(
            self._start_record(excluded_kb, excluded_mouse, chord,
                               chord if track_chord is None else track_chord),
            err_before)

    def _start_record(self, excluded_kb, excluded_mouse, chord, track_chord):
        with self._command('record start',
                           timeout=self._SLOT_CMD_WAIT_S) as ok:
            if not ok:
                return self._fail('busy', 'Another macro command is still '
                                          'running - try again.')
            hook_error = None
            with self._lock:
                if self._shut_down:
                    return self._closing_refusal()
                if self._state != self.STATE_IDLE:
                    print(f"[macro] cannot record — state is {self._state}")
                    return _macro_refused(
                        self._state, f"Can't record while {self._state}.")
                discarded = (self._engine.event_count()
                             if self._engine.is_dirty() else 0)
                # Both spellings of each excluded key: bindings are stored
                # canonical ('plus'), hook events say '+'.
                self._excluded_kb = set()
                for b in excluded_kb:
                    self._excluded_kb |= _kb_name_variants(b)
                self._excluded_mouse = {b.lower() for b in excluded_mouse if b}
                self._rec_session += 1
                sid = self._rec_session
                try:
                    # Each callback carries its session id (see __init__).
                    self._kb_hook = keyboard.hook(
                        lambda e, sid=sid: self._on_kb_event(e, sid))
                    self._mouse_hook = mouse.hook(
                        lambda e, sid=sid: self._on_mouse_event(e, sid))
                except Exception as e:
                    hook_error = e
                    self._unhook()
                if hook_error is None:
                    mod_parts, main = self._split_chord(track_chord)
                    with self._rec_lock:
                        self._rec_held_keys = {}
                        self._rec_held_mouse = set()
                        self._rec_down_objs = {}
                        # Computed after the hooks are in, so a chord key
                        # released in between is seen as up, not left
                        # pending.
                        self._rec_ignore_parts = self._held_chord_parts(chord)
                        self._rec_chord_mod_parts = mod_parts
                        self._rec_chord_mods = (set().union(*mod_parts)
                                                if mod_parts else set())
                        self._rec_chord_main = main
                        self._rec_chord_presses = []
                        # Engine clears the buffer, resets the start
                        # timestamp, and detaches loaded-slot — see
                        # MacroEngine.begin_record.
                        self._engine.begin_record()
                        self._rec_live_session = sid
                    self._buffer_rev += 1
                    self._state = self.STATE_RECORDING
                    self._discard_armed = None
                    self._start_record_ticker_locked()
            if hook_error is not None:
                return self._fail('hook_failed', f"Couldn't start recording "
                                                 f"(input hook failed: "
                                                 f"{hook_error}).")
            # A slot picker armed before this recording refers to the old
            # buffer: picking a slot after the recording would load over
            # (or save) the new, unsaved one without the discard guard.
            self._cancel_pending('cancelled - recording started')
        if discarded:
            # The UI confirms first; an in-game hotkey needs a second press
            # (confirm_discard_hotkey) — log it either way.
            print(f"[macro] warning: recording replaced {discarded} "
                  f"unsaved event{'s' if discarded != 1 else ''}")
        print("[macro] recording started (capture only inside Genshin)")
        return self._succeed()

    def stop_record(self, chord=None):
        """Remove the hooks and finish the buffer. Pass `chord` (the
        record hotkey) when the stop came FROM that hotkey: every press
        of it recorded since the recording started — key-downs and any
        releases that already arrived — is removed, so playback never
        re-presses the hotkey. Other uses of the same keys are kept."""
        err_before = self._error
        return self._finish(self._stop_record(chord), err_before)

    def _stop_record(self, chord):
        with self._command('record stop',
                           timeout=self._SLOT_CMD_WAIT_S) as ok:
            if not ok:
                return self._fail('busy', 'Another macro command is still '
                                          'running - try again.')
            with self._lock:
                if self._state != self.STATE_RECORDING:
                    return _macro_refused('not_recording')
                self._stop_record_ticker_locked()
                with self._rec_lock:
                    # From here on every in-flight hook callback drops its
                    # event; one that was mid-append has finished (we hold
                    # its lock), so the buffer below is final.
                    self._rec_live_session = None
                    stripped = (self._strip_record_chord_locked(chord)
                                if chord else 0)
                    # Engine marks the buffer dirty if anything was
                    # captured.
                    self._engine.end_record()
                    count = self._engine.event_count()
                self._unhook()
                self._buffer_rev += 1
                self._state = self.STATE_IDLE
        if stripped:
            print(f"[macro] dropped {stripped} record-hotkey "
                  f"event{'s' if stripped != 1 else ''}")
        print(f"[macro] stopped recording — {count} events")
        return self._succeed(count=count)

    def toggle_record(self, excluded_kb=(), excluded_mouse=(), chord=None,
                      track_chord=None):
        if self._state == self.STATE_RECORDING:
            return self.stop_record(chord=chord)
        if self._state == self.STATE_IDLE:
            return self.start_record(excluded_kb, excluded_mouse, chord=chord,
                                     track_chord=track_chord)
        print(f"[macro] cannot toggle record — state is {self._state}")
        return _macro_refused(self._state, f"Can't record while {self._state}.")

    @staticmethod
    def _held_chord_parts(chord):
        """{part: aliases} for the parts of `chord` physically down now."""
        held = {}
        for part, names in _hotkey_chord_parts(chord).items():
            try:
                down = keyboard.is_pressed(part)
            except Exception:
                # Unknown to the keyboard package -> can't appear in hook
                # events either; never ignore real presses on a guess.
                down = False
            if down:
                held[part] = names
        return held

    @staticmethod
    def _split_chord(chord):
        """([alias set per modifier part], main-key event names) of a
        chord binding; ([], set()) for single keys / mouse bindings."""
        parts = _hotkey_chord_parts(chord)
        mods, main = [], set()
        items = list(parts.items())
        if items and not any(p not in _CHORD_KEY_ALIASES for p, _ in items):
            # Modifier-only chord: treat its last part as the trigger.
            main = set(items[-1][1])
            items = items[:-1]
        for part, names in items:
            if part in _CHORD_KEY_ALIASES:
                mods.append(set(names))
            else:
                main.update(names)
        return mods, main

    def _note_chord_press_locked(self, key_id, obj):
        """Hook thread, `_rec_lock` held. A record-chord main key was just
        recorded going down (`obj`). If every chord modifier is held right
        now this IS a press of the record hotkey: remember exactly it —
        the main key's down plus the chord-modifier downs recorded
        immediately before it that are still held — so a hotkey Stop can
        remove them (and their releases, attached in _on_kb_event) by
        identity. A bare press of the main key is an unrelated use and is
        not tracked; neither are modifier downs separated from the main
        key by any other event (e.g. Ctrl held for a Ctrl+click)."""
        if self._rec_chord_mod_parts:
            held = set(self._rec_held_keys.values())
            for names in self._rec_ignore_parts.values():
                held |= names        # held since before the recording
            if not all(names & held for names in self._rec_chord_mod_parts):
                return
        events = self._engine.events
        held = {id(o): kid for kid, o in self._rec_down_objs.items()}
        objs, kids = [obj], {key_id}
        i = len(events) - 2
        while i >= 0:
            ev = events[i]
            kid = held.get(id(ev))
            if (kid is None or ev.get('device') != 'keyboard'
                    or ev.get('event_type') != 'down'
                    or ev.get('key') not in self._rec_chord_mods):
                break
            objs.append(ev)
            kids.add(kid)
            i -= 1
        self._rec_chord_presses.append({'objs': objs, 'key_ids': kids})

    def _attach_chord_release_locked(self, key_id, obj):
        """A tracked chord key came up (`obj` = its recorded release):
        it belongs to the latest tracked press still waiting for it."""
        for press in reversed(self._rec_chord_presses):
            if key_id in press['key_ids']:
                press['objs'].append(obj)
                press['key_ids'].discard(key_id)
                return

    def _strip_record_chord_locked(self, chord):
        """`_rec_lock` held, recording just ended by the hotkey `chord`.
        Removes (1) EVERY tracked press of the chord since recording
        started — downs and the ups that already arrived; with a delayed
        dispatcher two presses can be recorded before the first queued
        Stop runs, and both are hotkey triggers — and (2) any trailing
        chord-key downs that are still held: the hotkey callback can run
        before the recorder sees the chord's main key, leaving just the
        modifier at the end. Returns the number of events removed. Edits
        the engine's buffer in place (no engine API for trimming yet)."""
        events = self._engine.events
        drop = set()
        presses = self._rec_chord_presses
        self._rec_chord_presses = []
        for press in presses:
            drop.update(id(o) for o in press['objs'])
        names = self._rec_chord_mods | self._rec_chord_main
        if not names:
            # Recording started without a tracked chord: fall back to the
            # stop chord's own key names.
            for aliases in _hotkey_chord_parts(chord).values():
                names |= aliases
        held_ids = {id(o) for o in self._rec_down_objs.values()}
        for ev in reversed(events):
            if id(ev) in drop:
                continue
            if (id(ev) in held_ids and ev.get('device') == 'keyboard'
                    and ev.get('event_type') == 'down'
                    and ev.get('key') in names):
                drop.add(id(ev))
                continue
            break
        if not drop:
            return 0
        kept = [ev for ev in events if id(ev) not in drop]
        removed = len(events) - len(kept)
        events[:] = kept
        return removed

    def _start_record_ticker_locked(self):
        stop = threading.Event()
        self._rec_ticker_stop = stop
        threading.Thread(target=self._record_ticker, args=(stop,),
                         daemon=True, name='macro-rec-count').start()

    def _stop_record_ticker_locked(self):
        if self._rec_ticker_stop is not None:
            self._rec_ticker_stop.set()
            self._rec_ticker_stop = None

    def _record_ticker(self, stop):
        """Live event count while recording. Publishes the whole
        in-memory status group (_core_status_locked) whenever the count
        changes — not the count alone: a tick carries a newer generation
        than a full snapshot still stalled on slot-file reads, and a
        count-only tick used to win that race and leave the UI showing
        'idle' for the whole recording. Skips the slot files (those reads
        are the expensive part). A tick computed before stop_record can
        never be published after stop's final snapshot (older gen)."""
        last = -1
        while not stop.wait(self.LIVE_COUNT_INTERVAL_S):
            with self._lock:
                if stop.is_set():
                    return
                n = self._engine.event_count()
                if n == last:
                    continue
                last = n
                update = self._core_status_locked()
            self._publish(update)

    # ---- playback ----

    # Playback start order (both entry points): resolve the input backend
    # FIRST — the first Arduino connect can take ~2 s — and only then, as
    # the very last check before the worker starts, verify Genshin is the
    # foreground window when `require_foreground` is set (UI buttons after
    # their focus switch, in-game hotkeys after waiting for the engine
    # lock). Otherwise an alt-tab during the connect, or while a hotkey
    # waited, typed the macro into whatever app was in front.

    _NOT_FOREGROUND_MSG = ("Genshin isn't the active window - playback was "
                           "not started.")

    def prepare_backend(self):
        """Build / fetch the input backend ahead of a playback (may block
        ~2 s on a first Arduino connect). Lets the bridge do the slow part
        before it switches focus to the game."""
        err_before = self._error
        if self._resolve_controller() is None:
            return self._finish(self._fail('no_backend', self._NO_BACKEND_MSG),
                                err_before)
        return _macro_ok()

    @staticmethod
    def _game_is_foreground():
        if is_allowed_game_only():
            return True
        # The cached HWND refreshes once a second; a just-(re)started game
        # may not be in it yet. Not a hook thread, so FindWindowW is fine.
        refresh_game_hwnd()
        return is_allowed_game_only()

    def play(self, require_foreground=False):
        err_before = self._error
        return self._finish(self._play_buffer(require_foreground), err_before)

    def _play_buffer(self, require_foreground):
        with self._command('play (buffer)') as ok:
            if not ok:
                return _macro_refused('busy')
            if self._is_repeated_play_trigger_locked(('buffer', None)):
                return _macro_refused('debounce')
            self._follow_disk_locked()
            # Wait out a pending stop so the buffer Play button behaves
            # like the slot hotkeys — see the docstring above.
            with self._lock:
                winding_down = (self._state == self.STATE_PLAYING
                                and self._stop_play_evt.is_set())
                old_thread = self._play_thread if winding_down else None
            if old_thread is not None:
                old_thread.join(timeout=2.0)
            with self._lock:
                if self._shut_down:
                    return self._closing_refusal()
                if self._state == self.STATE_PLAYING:
                    return _macro_refused('playing')
                if self._state != self.STATE_IDLE:
                    print(f"[macro] cannot play - state is {self._state}")
                    return _macro_refused(self._state)
                if self._engine.event_count() == 0:
                    return self._fail('empty_buffer', 'Nothing to play - '
                                      'record or load a macro first.')
            # Slow part outside `_lock`; the command hold keeps the buffer
            # and state from changing meanwhile.
            controller = self._resolve_controller()
            if controller is None:
                return self._fail('no_backend', self._NO_BACKEND_MSG)
            if require_foreground and not self._game_is_foreground():
                return self._fail('not_foreground', self._NOT_FOREGROUND_MSG)
            with self._lock:
                if self._shut_down:
                    return self._closing_refusal()
                if self._state != self.STATE_IDLE:
                    return _macro_refused(self._state)
                events = [dict(ev) for ev in self._engine.events]
                self._start_playback_locked(
                    controller, events, slot=None, name='', source='buffer')
        return self._succeed()

    def play_slot(self, n, conflict_policy=MACRO_CONFLICT_IGNORE,
                  require_foreground=False):
        err_before = self._error
        return self._finish(
            self._play_slot(n, conflict_policy, require_foreground),
            err_before)

    def _play_slot(self, n, conflict_policy, require_foreground=False):
        with self._command(f'play slot {n}') as ok:
            if not ok:
                return _macro_refused('busy')
            n_int = self._slot_number(n)
            if n_int is None:
                return _macro_refused('bad_slot')
            if self._is_repeated_play_trigger_locked(('slot', n_int)):
                return _macro_refused('debounce')
            path = macros_dir() / f'macro_{n_int}.json'
            if not path.exists():
                return self._fail('empty_slot', f'Active macro slot {n_int} '
                                                'is empty.')
            try:
                events, name = MacroEngine.read(path)
            except ValueError as e:
                return self._fail('malformed', f'Slot {n_int} is malformed: '
                                               f'{e}')
            except Exception as e:
                return self._fail('read_failed', f"Couldn't read slot "
                                                 f"{n_int}: {e}")
            if not events:
                return self._fail('empty_slot', f'Slot {n_int} has no '
                                                'events.')
            controller = self._resolve_controller()
            if controller is None:
                return self._fail('no_backend', self._NO_BACKEND_MSG)

            conflict_policy = _normalize_macro_conflict_policy(conflict_policy)
            while True:
                old_thread = None
                with self._lock:
                    if self._shut_down:
                        return self._closing_refusal()
                    if self._state == self.STATE_RECORDING:
                        print("[macro] cannot play active slot while recording")
                        return _macro_refused('recording')
                    if self._state == self.STATE_PLAYING:
                        if self._stop_play_evt.is_set():
                            # A stop is already in flight — the worker is
                            # winding down (safety sweep). Wait for it
                            # instead of refusing, otherwise
                            # stop-then-restart is a race the user has to
                            # time by hand. Deliberately does NOT stamp
                            # the debounce: this press is not spam.
                            old_thread = self._play_thread
                        elif self._playing_slot == n_int:
                            print(f"[macro] slot {n_int} ignored - it is "
                                  "already the macro that is playing")
                            return _macro_refused('already_playing')
                        elif conflict_policy != MACRO_CONFLICT_INTERRUPT:
                            print(f"[macro] slot {n_int} ignored - another macro "
                                  "is already playing")
                            return _macro_refused('playing')
                        else:
                            old_thread = self._play_thread
                            print(f"[macro] interrupting slot "
                                  f"{self._playing_slot} for slot {n_int}")
                            self._stop_play_evt.set()
                    else:
                        # Last check before starting — after the backend
                        # resolve and any interrupt hand-off wait above.
                        if (require_foreground
                                and not self._game_is_foreground()):
                            return self._fail('not_foreground',
                                              self._NOT_FOREGROUND_MSG)
                        self._start_playback_locked(
                            controller, [dict(ev) for ev in events],
                            slot=n_int, name=name, source='active')
                        break
                if old_thread is None:
                    continue
                joined_at = time.monotonic()
                old_thread.join(timeout=1.0)
                if old_thread.is_alive():
                    return self._fail(
                        'interrupt_timeout', 'The previous macro did not stop '
                        f'within 1 s - slot {n_int} was not started.')
                print(f"[macro] previous playback ended in "
                      f"{(time.monotonic() - joined_at) * 1000:.0f} ms")
        return self._succeed()

    def stop_play(self):
        with self._command_lock:
            with self._lock:
                if self._state != self.STATE_PLAYING:
                    print(f"[macro] stop ignored - nothing is playing "
                          f"(state {self._state})")
                    return _macro_refused('not_playing')
                stop_evt = self._stop_play_evt
                # An explicit stop is a deliberate "I want to re-trigger"
                # signal, so clear the debounce rather than making the
                # user wait it out before starting again.
                self._last_play_trigger_ts.clear()
            stop_evt.set()
        return _macro_ok()

    def _start_playback_locked(self, controller, events, slot, name, source):
        self._stop_play_evt = threading.Event()
        self._state = self.STATE_PLAYING
        self._play_gen += 1
        self._playing_slot = slot
        self._playing_name = name or ''
        self._playing_source = source
        self._playing_events = len(events)
        if source == 'buffer':
            # For the result strip: where the working macro came from.
            slot_shown = self._engine.loaded_slot() or 0
            info = self._slot_info(slot_shown) if slot_shown else None
            name_shown = info['name'] if info else ''
        else:
            slot_shown, name_shown = slot or 0, name or ''
        run = {
            'gen': self._play_gen, 'slot': slot_shown, 'name': name_shown,
            # Edited since it was loaded: not what the slot holds.
            'edited': source == 'buffer' and self._engine.is_dirty(),
            'key': macro_key(events), 'mark': '', 'active': True,
            'planned': len(events), 'sent': 0, 'completed': False,
            'worst_ms': None, 'late': 0,
        }
        self._last_run = run
        self._play_thread = threading.Thread(
            target=self._play_run,
            args=(controller, events, self._stop_play_evt, slot, name, source,
                  run),
            daemon=True, name='macro-play')
        self._play_thread.start()

    def _play_run(self, controller, events, stop_evt, slot, name, source,
                  run):
        label = f"slot {slot}"
        if name:
            label += f" ({name!r})"
        if source == 'buffer':
            label = 'current buffer'
        print(f"[macro] playing {len(events)} events from {label}")
        report = None
        try:
            # Engine iterates events, sleeps cancellably, dispatches to
            # the controller, and releases held macro inputs on exit.
            report = MacroEngine.play_events(
                events, controller, stop_evt=stop_evt, rhythm_keys=KEYS)
        except Exception as e:
            print(f"[macro] playback error: {e}")
        finally:
            with self._lock:
                run['active'] = False
                if isinstance(report, dict):
                    for field in ('sent', 'completed', 'worst_ms', 'late'):
                        run[field] = report.get(field, run[field])
                if self._stop_play_evt is stop_evt:
                    self._state = self.STATE_IDLE
                    self._playing_slot = None
                    self._playing_name = ''
                    self._playing_source = ''
                    self._playing_events = 0
            if report is not None:
                print(f"[macro] {self._timing_line(report, events)}")
            print("[macro] playback finished")
            self._emit()

    @staticmethod
    def _timing_line(report, events):
        """One log line saying whether the inputs went out on time, so a
        failed run can be blamed on the right side."""
        planned = report.get('planned') or len(events)
        board = report.get('scheduler') == 'board'
        if not report.get('completed'):
            if board:
                return 'timing: the Arduino did not finish the macro'
            line = (f"timing: stopped after {report.get('sent', 0)} of "
                    f"{planned} inputs")
        else:
            line = f"timing: {planned} inputs{' (Arduino)' if board else ''}"
        worst = report.get('worst_ms')
        if worst is None:
            return line + ', no timing data'
        if worst < LATE_MS:
            return line + f", all on time (latest {worst:.1f} ms late)"
        where = ''
        index = report.get('worst_index')
        if isinstance(index, int) and 0 <= index < len(events):
            ev = events[index]
            where = (f" at {float(ev.get('time') or 0.0):.3f} s "
                     f"({ev.get('key')} {ev.get('event_type')})")
        late = report.get('late') or 1
        return line + (f", {late} LATE by {LATE_MS:.0f} ms or more; the worst "
                       f"was {worst:.1f} ms{where}")

    # ---- did it work? ----

    def _last_run_status_locked(self):
        run = self._last_run
        if run is None:
            return None
        out = {k: v for k, v in run.items() if k != 'key'}
        out['good'], out['bad'] = self._tally.counts(run['key'])
        return out

    def mark_run(self, result, toggle=False, sound=False):
        """Count the last run as 'good' (worked) or 'bad' (failed).

        One result per run: marking it again with the other result moves
        it, so a slip is fixed by pressing the right key. The same result
        twice changes nothing, unless `toggle` (the UI buttons) is set,
        which takes the mark back. While a macro plays, the last run is
        the one playing."""
        if result not in RESULTS:
            return _macro_refused('bad_result')
        with self._lock:
            run = self._last_run
            if run is None:
                print("[macro] nothing to count yet - play a macro first")
                return _macro_refused('no_run', 'Nothing to count yet. Play '
                                                'a macro first.')
            old = run['mark']
            new = result
            if old == result:
                if not toggle:
                    new = old
                else:
                    new = ''
            run['mark'] = new
            good, bad = self._tally.move(run['key'], old, new,
                                         name=run['name'])
            slot = run['slot']
        if sound:
            _play_result_sound(result)
        where = f"slot {slot}" if slot else 'the macro'
        said = {GOOD: 'worked', BAD: 'failed', '': 'not counted'}[new]
        print(f"[macro] last run of {where}: {said} - "
              f"{good} of {good + bad} worked")
        self._emit()
        return _macro_ok(mark=new, good=good, bad=bad)

    def reset_tally(self, n=None):
        """Forget the counts of slot n's macro, or of the last run's."""
        if n is None:
            with self._lock:
                key = self._last_run['key'] if self._last_run else ''
        else:
            n_int = self._slot_number(n)
            info = self._slot_info(n_int) if n_int else None
            key = info['key'] if info else ''
        if not key:
            return _macro_refused('no_run')
        with self._lock:
            self._tally.reset(key)
            if self._last_run is not None and self._last_run['key'] == key:
                self._last_run['mark'] = ''
        print("[macro] run counts reset")
        self._emit()
        return _macro_ok()

    # ---- following slot files changed by something else ----

    def _follow_disk_locked(self):
        """The loaded slot's file was rewritten outside the app: take the
        new version, unless that would drop unsaved changes. Caller holds
        `_command_lock`; only acts while idle. True if it reloaded."""
        with self._lock:
            slot = self._engine.loaded_slot()
            if self._state != self.STATE_IDLE or not slot:
                self._disk_newer = False
                return False
        info = self._slot_info(slot)
        # '' = missing or unreadable (perhaps being written right now).
        if info is None or not info['key'] or info['key'] == self._loaded_key:
            if info is not None and info['key']:
                self._disk_newer = False
            return False
        with self._lock:
            if self._engine.is_dirty():
                if not self._disk_newer:
                    print(f"[macro] slot {slot} changed on disk - keeping "
                          "your unsaved version; Load the slot to get the "
                          "new one")
                self._disk_newer = True
                return False
            try:
                self._engine.load(macros_dir() / f'macro_{slot}.json',
                                  slot=slot)
            except Exception as e:
                print(f"[macro] couldn't reload slot {slot}: {e}")
                return False
            self._loaded_key = macro_key(self._engine.events)
            self._disk_newer = False
            self._buffer_rev += 1
            count = self._engine.event_count()
        print(f"[macro] slot {slot} changed on disk - reloaded, {count} "
              "events")
        return True

    def poll_disk(self):
        """Called about once a second by the UI: pick up slot files that
        changed outside the app. Cheap when nothing did (18 stats), never
        waits for a running command."""
        folder = macros_dir()
        grid = []
        for n in range(1, MACRO_SLOT_COUNT + 1):
            try:
                st = (folder / f'macro_{n}.json').stat()
                grid.append((n, st.st_mtime_ns, st.st_size))
            except OSError:
                pass
        if grid == self._polled_grid or self._state != self.STATE_IDLE:
            return False
        if not self._command_lock.acquire(blocking=False):
            return False                # next poll
        try:
            self._follow_disk_locked()
        finally:
            self._command_lock.release()
        self._polled_grid = grid
        self._emit()
        return True

    # ---- slots ----

    # Every buffer- or slot-changing command below runs under
    # `_command_lock` (the same hold play / interrupt / stop use), so a
    # save can't interleave with an editor apply, a rename can't overwrite
    # a concurrent save of the same slot, and a load can't land mid-save.

    def save_slot(self, n, name=None, expected_rev=None):
        """Persist the current buffer to slot n. If `name` is None, the
        existing slot's name is preserved (so a quick re-save doesn't
        wipe a previously-set name); pass an explicit '' to clear the
        name. `expected_rev` (optional) refuses with 'stale' if the
        buffer changed since the caller looked at it."""
        err_before = self._error
        return self._finish(self._save_slot(n, name, expected_rev),
                            err_before)

    def _save_slot(self, n, name, expected_rev):
        n_int = self._slot_number(n)
        if n_int is None:
            return self._fail('bad_slot', f'Invalid slot {n!r}.')
        with self._command(f'save slot {n_int}',
                           timeout=self._SLOT_CMD_WAIT_S) as ok:
            if not ok:
                return self._fail('busy', 'Another macro command is still '
                                          'running - try again.')
            if self._state != self.STATE_IDLE:
                return self._fail(self._state, f"Can't save while "
                                               f"{self._state} - stop first.")
            if self._engine.event_count() == 0:
                return self._fail('empty_buffer', 'Nothing to save - record '
                                                  'or load a macro first.')
            stale = self._stale_check(expected_rev, None,
                                      self._engine.loaded_slot() or 0)
            if stale is not None:
                return stale
            return self._write_slot_locked(n_int, name)

    def _write_slot_locked(self, n_int, name):
        """Write the buffer to slot n_int. Caller holds `_command_lock`.
        Marks the buffer clean only if the revision it wrote is still the
        current one. The engine's write is atomic (temp + replace), so a
        failure leaves the previous slot file intact."""
        path = macros_dir() / f'macro_{n_int}.json'
        if name is None:
            final_name = self._read_slot_name(n_int)
        else:
            final_name = self._normalize_name(name)
        with self._lock:
            rev = self._buffer_rev
            count = self._engine.event_count()
        try:
            # Contract (macro_engine): returns None, raises on failure.
            self._engine.save(path, name=final_name)
        except Exception as e:
            return self._fail('save_failed', f"Couldn't save slot {n_int}: "
                                             f"{e}")
        with self._lock:
            if rev == self._buffer_rev:
                prev = self._engine.loaded_slot() or 0
                self._engine.mark_saved(n_int)
                self._loaded_key = macro_key(self._engine.events)
                self._disk_newer = False
                if prev != n_int:
                    # The buffer now belongs to another slot: that is a
                    # buffer-identity change, so an editor pinned to the
                    # old association must re-pin.
                    self._buffer_rev += 1
        label = f' as {final_name!r}' if final_name else ''
        print(f"[macro] saved {count} events to slot {n_int}{label}")
        return self._succeed(slot=n_int, name=final_name, count=count,
                             rev=self._buffer_rev)

    def load_slot(self, n, expected_rev=None):
        """Load slot n into the buffer. `expected_rev` (the hotkey slot
        picker passes the revision it was armed with) refuses with
        'stale' if the buffer changed since — checked inside the
        serialized command, so nothing can slip in between."""
        err_before = self._error
        return self._finish(self._load_slot(n, expected_rev), err_before)

    def _load_slot(self, n, expected_rev=None):
        n_int = self._slot_number(n)
        if n_int is None:
            return self._fail('bad_slot', f'Invalid slot {n!r}.')
        with self._command(f'load slot {n_int}',
                           timeout=self._SLOT_CMD_WAIT_S) as ok:
            if not ok:
                return self._fail('busy', 'Another macro command is still '
                                          'running - try again.')
            if self._state != self.STATE_IDLE:
                return self._fail(self._state, f"Can't load while "
                                               f"{self._state} - stop first.")
            stale = self._stale_check(expected_rev, None,
                                      self._engine.loaded_slot() or 0)
            if stale is not None:
                return stale
            path = macros_dir() / f'macro_{n_int}.json'
            if not path.exists():
                return self._fail('empty_slot', f'Slot {n_int} is empty.')
            with self._lock:
                discarded = (self._engine.event_count()
                             if self._engine.is_dirty() else 0)
                prev = self._engine.loaded_slot() or 0
                try:
                    name = self._engine.load(path, slot=n_int)
                except ValueError as e:
                    load_error = ('malformed', f'Slot {n_int} is malformed: '
                                               f'{e}')
                except Exception as e:
                    load_error = ('load_failed', f"Couldn't load slot "
                                                 f"{n_int}: {e}")
                else:
                    load_error = None
                    self._loaded_key = macro_key(self._engine.events)
                    self._disk_newer = False
                    self._buffer_rev += 1
                    self._discard_armed = None
                    count = self._engine.event_count()
            if load_error is not None:
                return self._fail(*load_error)
        if discarded:
            # The UI confirms first; an in-game hotkey can't, so say it.
            src = f' (slot {prev}*)' if prev else ''
            print(f"[macro] warning: discarded {discarded} unsaved "
                  f"event{'s' if discarded != 1 else ''}{src} by loading "
                  f"slot {n_int}")
        label = f' ({name!r})' if name else ''
        print(f"[macro] loaded slot {n_int}{label} — {count} events")
        return self._succeed(slot=n_int, name=name, count=count,
                             rev=self._buffer_rev)

    def clear_slot(self, n):
        err_before = self._error
        return self._finish(self._clear_slot(n), err_before)

    def _clear_slot(self, n):
        n_int = self._slot_number(n)
        if n_int is None:
            return self._fail('bad_slot', f'Invalid slot {n!r}.')
        with self._command(f'clear slot {n_int}',
                           timeout=self._SLOT_CMD_WAIT_S) as ok:
            if not ok:
                return self._fail('busy', 'Another macro command is still '
                                          'running - try again.')
            path = macros_dir() / f'macro_{n_int}.json'
            try:
                if path.exists():
                    path.unlink()
                    print(f"[macro] cleared slot {n_int}")
                else:
                    print(f"[macro] slot {n_int} already empty")
            except Exception as e:
                return self._fail('clear_failed', f"Couldn't clear slot "
                                                  f"{n_int}: {e}")
            detached = False
            with self._lock:
                # If the cleared slot was the one in memory, drop the
                # loaded tag — the buffer's events still exist but no
                # longer correspond to any saved slot, so they are now
                # unsaved work (and the editor must re-pin).
                if (self._engine.loaded_slot() or 0) == n_int:
                    self._engine.detach_slot(n_int)
                    if self._engine.event_count():
                        self._engine.mark_dirty()
                    self._buffer_rev += 1
                    detached = True
        return self._succeed(slot=n_int, detached=detached)

    def rename_slot(self, n, name):
        """Update slot n's name in place. Does not touch events. Refuses
        on empty slot (nothing to rename)."""
        err_before = self._error
        return self._finish(self._rename_slot(n, name), err_before)

    def _rename_slot(self, n, name):
        n_int = self._slot_number(n)
        if n_int is None:
            return self._fail('bad_slot', f'Invalid slot {n!r}.')
        with self._command(f'rename slot {n_int}',
                           timeout=self._SLOT_CMD_WAIT_S) as ok:
            if not ok:
                return self._fail('busy', 'Another macro command is still '
                                          'running - try again.')
            path = macros_dir() / f'macro_{n_int}.json'
            if not path.exists():
                return self._fail('empty_slot', f'Slot {n_int} is empty - '
                                                'nothing to rename.')
            new_name = self._normalize_name(name)
            try:
                # Atomic rewrite keeping the events (macro_engine); raises
                # on a missing / malformed file or a failed write, leaving
                # the old file intact.
                MacroEngine.rename_slot(path, new_name)
            except Exception as e:
                return self._fail('rename_failed', f"Couldn't rename slot "
                                                   f"{n_int}: {e}")
            print(f"[macro] renamed slot {n_int} -> {new_name!r}"
                  if new_name else f"[macro] cleared name on slot {n_int}")
        return self._succeed(slot=n_int, name=new_name)

    @staticmethod
    def _slot_number(n):
        """int slot in 1..MACRO_SLOT_COUNT, else None."""
        try:
            n_int = int(n)
        except (TypeError, ValueError):
            return None
        return n_int if 1 <= n_int <= MACRO_SLOT_COUNT else None

    @staticmethod
    def _read_slot_name(n_int):
        """Name stored in slot n_int ('' if empty / legacy / unreadable).
        One file, not the whole grid (slot_names reads all 18)."""
        path = macros_dir() / f'macro_{n_int}.json'
        if not path.exists():
            return ''
        try:
            return MacroEngine.read(path)[1]
        except Exception:
            return ''

    @staticmethod
    def _normalize_name(name):
        """Strip whitespace + cap length so a runaway paste can't bloat
        a slot file. 80 chars is enough for human-readable labels and
        keeps the slot button from blowing out in the UI."""
        if name is None:
            return ''
        return str(name).strip()[:80]

    # ---- in-game discard guard (Record / Load hotkeys) ----

    # Same window as the slot picker (SLOT_TIMEOUT_S): the user is in the
    # game, so the arm is signalled by a system sound only; a first-timer
    # needs a moment to connect "beep" with "press again", and one
    # "you have 4 s" rule for every in-game macro prompt is easier to
    # learn than two different windows.
    DISCARD_CONFIRM_S = 4.0

    def confirm_discard_hotkey(self, action, key_label=''):
        """Two-press guard for the in-game Record / Load hotkeys, which
        can't show a dialog. Returns True when `action` ('record' /
        'load') may go ahead: nothing unsaved in the buffer, or this is
        the second press of the same action within DISCARD_CONFIRM_S.
        Otherwise it only ARMS: plays a short system sound (the game
        covers the UI, so without it the press looked ignored), logs
        "press <key> again...", publishes it as macro_pending
        'confirm_<action>' + macro_pending_hint, and returns False. UI
        buttons don't use this (they confirm in-app)."""
        now = time.monotonic()
        verb = 'record over it' if action == 'record' else 'load a slot'
        with self._lock:
            unsaved = (self._state == self.STATE_IDLE
                       and self._engine.is_dirty()
                       and self._engine.event_count() > 0)
            armed = self._discard_armed
            fresh = (armed is not None and armed[0] == action
                     and now - armed[1] <= self.DISCARD_CONFIRM_S)
            if not unsaved or fresh:
                self._discard_armed = None
                token = None
            else:
                n = self._engine.event_count()
                hint = (f"Unsaved macro ({n} event{'s' if n != 1 else ''}) - "
                        f"press {key_label or 'the hotkey'} again within "
                        f"{self.DISCARD_CONFIRM_S:g} s to discard it and "
                        f"{verb}.")
                token = (action, now, hint)
                self._discard_armed = token
        if token is None:
            if fresh:
                print(f"[macro] second press - discarding the unsaved macro "
                      f"to {verb}")
            if armed is not None:
                self._emit()             # clear the hint
            return True
        _play_alert_sound()              # non-blocking, own thread
        print(f"[macro] {token[2]}")
        t = threading.Timer(self.DISCARD_CONFIRM_S + 0.05,
                            self._expire_discard_guard, args=(token,))
        t.daemon = True
        t.start()
        self._emit()
        return False

    def _expire_discard_guard(self, token):
        with self._lock:
            if self._discard_armed is not token:
                return
            self._discard_armed = None
        self._emit()

    # ---- save/load slot picker (driven by hotkeys) ----

    def begin_save_pending(self):
        """Arm a 4-second slot picker — 1-9 select the first bank and
        0 then 1-9 select slots 10-18. ESC cancels. Called from the
        macro_save hotkey; UI buttons call save_slot directly."""
        if self._state != self.STATE_IDLE:
            print(f"[macro] cannot save while {self._state}")
            return _macro_refused(self._state)
        if self._engine.event_count() == 0:
            err_before = self._error
            return self._finish(
                self._fail('empty_buffer', 'Nothing to save - record or '
                                           'load a macro first.'),
                err_before)
        if not self._set_pending('save'):
            return _macro_refused('closing', 'The app is closing.')
        return _macro_ok()

    def begin_load_pending(self):
        if self._state != self.STATE_IDLE:
            print(f"[macro] cannot load while {self._state}")
            return _macro_refused(self._state)
        if not self._set_pending('load'):
            return _macro_refused('closing', 'The app is closing.')
        return _macro_ok()

    # The picker listens with ONE suppressing `keyboard.hook` instead of
    # per-digit `keyboard.add_hotkey`s. add_hotkey matches the full set of
    # held keys, so a digit pressed while walking (W held) never matched
    # and leaked into the game; it also re-fired on auto-repeat. The hook
    # looks only at the event's own key, KEY_DOWN only, and ignores
    # repeats.
    #
    # A suppressing hook runs INSIDE the WH_KEYBOARD_LL callback and its
    # return value is the verdict (truthy = let the key through, falsy =
    # swallow), so `_picker_key_hook` must stay hook-safe —
    # is_allowed_game_only is just GetForegroundWindow +
    # GetWindowThreadProcessId + int compares, none of which sends a
    # window message — and offload everything else to threads. A slow
    # callback here overruns LowLevelHooksTimeout.
    #
    # Keys only count while Genshin is the foreground window: a digit
    # typed after alt-tabbing into chat used to be swallowed AND
    # overwrite the slot. Outside the game the key passes through
    # untouched and the picker cancels; the watcher thread also cancels
    # it within SLOT_FOCUS_POLL_S of the user leaving the game. In game
    # the chosen key is swallowed (down, repeats and its release) so the
    # digit doesn't also switch party members.

    _PICKER_KEYS = frozenset({'0', '1', '2', '3', '4', '5', '6', '7', '8',
                              '9', 'esc'})

    def _set_pending(self, action):
        with self._pending_lock:
            if self._shut_down:
                # shutdown() latches the flag before it clears the picker
                # under this lock, so no picker hook can outlive it.
                print("[macro] slot picker ignored - the app is closing")
                return False
            self._clear_pending_locked()
            self._pending_action = action
            self._pending_slot_bank = 0
            # The buffer the user armed the picker for: the save / load
            # command re-checks it under the command lock and refuses if
            # the buffer changed meanwhile (see _handle_slot_choice).
            self._pending_rev = self._buffer_rev
            if self._picker_hook is None:
                try:
                    self._picker_hook = keyboard.hook(self._picker_key_hook,
                                                      suppress=True)
                except Exception as e:
                    print(f"[macro] slot picker hook failed: {e}")
            cancel_evt = threading.Event()
            self._pending_cancel_evt = cancel_evt
            threading.Thread(
                target=self._pending_watch,
                args=(cancel_evt, time.monotonic() + self.SLOT_TIMEOUT_S),
                daemon=True, name='macro-slot-picker').start()
        print(f"[macro] {action}: press 1-9 for slots 1-9, "
              f"0 then 1-9 for slots 10-18, "
              f"ESC to cancel ({int(self.SLOT_TIMEOUT_S)}s, in Genshin only)")
        self._emit()
        return True

    def _clear_pending_locked(self):
        if self._pending_cancel_evt is not None:
            self._pending_cancel_evt.set()
            self._pending_cancel_evt = None
        self._pending_action = None
        self._pending_slot_bank = 0
        self._pending_rev = None
        # Keep the hook until every key it swallowed has been released,
        # so the game never sees a lone release or the auto-repeat of the
        # chosen digit; the hook drops itself after that last release, or
        # the expiry timer drops it if a release never shows up.
        if self._picker_swallowed:
            self._arm_picker_expiry_locked()
        else:
            self._drop_picker_hook_locked()

    # A swallowed key whose release never arrives (focus games, a lost
    # hook event) must not stay swallowed forever.
    PICKER_SWALLOW_MAX_S = 5.0

    def _drop_picker_hook_locked(self):
        h = self._picker_hook
        self._picker_hook = None
        if self._picker_expiry_timer is not None:
            self._picker_expiry_timer.cancel()
            self._picker_expiry_timer = None
        if h is not None:
            try:
                keyboard.unhook(h)
            except Exception:
                pass

    def _arm_picker_expiry_locked(self):
        if self._picker_expiry_timer is not None:
            self._picker_expiry_timer.cancel()
        t = threading.Timer(self.PICKER_SWALLOW_MAX_S + 0.05,
                            self._expire_picker_swallow)
        t.daemon = True
        self._picker_expiry_timer = t
        t.start()

    def _expire_picker_swallow(self):
        with self._pending_lock:
            self._picker_expiry_timer = None
            now = time.monotonic()
            for scan, at in list(self._picker_swallowed.items()):
                if now - at >= self.PICKER_SWALLOW_MAX_S:
                    self._picker_swallowed.pop(scan, None)
            if self._pending_action is None:
                if self._picker_swallowed:
                    self._arm_picker_expiry_locked()
                else:
                    self._drop_picker_hook_locked()

    def _drop_idle_picker_hook(self):
        with self._pending_lock:
            if self._pending_action is None and not self._picker_swallowed:
                self._drop_picker_hook_locked()

    def _picker_key_hook(self, event):
        # HOOK THREAD (see above). True = let the key through.
        scan = event.scan_code
        swallowed = self._picker_swallowed
        # Keys this hook already swallowed come FIRST and are matched by
        # scan code only: Shift pressed before the release turns '1' into
        # '!', and a name filter used to let that release through while
        # the scan code stayed "swallowed" — eating the next '1' anywhere.
        at = swallowed.get(scan)
        if at is not None:
            if time.monotonic() - at < self.PICKER_SWALLOW_MAX_S:
                if event.event_type == 'up':
                    swallowed.pop(scan, None)
                    if not swallowed and self._pending_action is None:
                        # Unhooking from inside the hook would mutate the
                        # list the package is iterating — do it off-thread.
                        threading.Thread(target=self._drop_idle_picker_hook,
                                         daemon=True).start()
                return False         # its auto-repeat or its release
            swallowed.pop(scan, None)    # expired: treat as a fresh key
        if event.event_type == 'up':
            return True
        # Names only decide what a NEW press means.
        name = (event.name or '').lower() if event.name else ''
        if name not in self._PICKER_KEYS:
            return True
        if self._pending_action is None:
            return True
        try:
            # Already down before this event (held since before the
            # picker armed) -> auto-repeat, not a choice.
            if keyboard.is_pressed(scan):
                return True
        except Exception:
            pass
        if not is_allowed_game_only():
            self._slot_left_game_async()
            return True
        swallowed[scan] = time.monotonic()
        if name == 'esc':
            self._slot_cancel_async()
        elif name == '0':
            self._slot_high_bank_async()
        else:
            self._slot_chosen_async(int(name))
        return False

    def _pending_watch(self, cancel_evt, deadline):
        """Ends the picker on timeout or as soon as Genshin loses the
        foreground. Exits quietly once `cancel_evt` is set (choice made,
        Esc, re-armed, shutdown)."""
        while not cancel_evt.wait(self.SLOT_FOCUS_POLL_S):
            if time.monotonic() >= deadline:
                self._end_pending(cancel_evt, 'timed out')
                return
            if not is_allowed_game_only():
                self._end_pending(cancel_evt, 'cancelled - left the game')
                return

    def _end_pending(self, cancel_evt, why):
        with self._pending_lock:
            if self._pending_cancel_evt is not cancel_evt:
                return              # a newer picker (or none) owns it now
            action = self._pending_action
            self._clear_pending_locked()
        if action:
            print(f"[macro] {action} {why}")
        self._emit()

    def _slot_chosen_async(self, digit):
        # keyboard package fires this on its listener thread; offload so
        # we don't block the listener on file IO.
        threading.Thread(target=self._handle_slot_choice,
                         args=(digit,), daemon=True).start()

    def _slot_left_game_async(self):
        evt = self._pending_cancel_evt
        if evt is not None:
            threading.Thread(target=self._end_pending,
                             args=(evt, 'cancelled - left the game'),
                             daemon=True).start()

    def _handle_slot_choice(self, digit):
        with self._pending_lock:
            action = self._pending_action
            rev = self._pending_rev
            slot = self._pending_slot_bank + digit
            self._clear_pending_locked()
        # `rev` = the buffer the picker was armed for. The save / load
        # command re-checks it inside its serialized hold: if the buffer
        # changed meanwhile (a recording, an editor apply, ...) nothing is
        # replaced or written, and the user has to press the hotkey again
        # — which goes back through the discard guard if it's unsaved.
        pinned = {} if rev is None else {'expected_rev': rev}
        result = None
        if action == 'save':
            # No confirm dialog is possible from an in-game hotkey; keep
            # the overwrite but make it unmistakable in the log.
            path = macros_dir() / f'macro_{slot}.json'
            if path.exists():
                old = self._read_slot_name(slot)
                print(f"[macro] overwriting slot {slot}"
                      + (f" ({old!r})" if old else '')
                      + " from the in-game save hotkey")
            result = self.save_slot(slot, **pinned)
        elif action == 'load':
            result = self.load_slot(slot, **pinned)
        if isinstance(result, dict) and result.get('reason') == 'stale':
            verb = 'saved' if action == 'save' else 'loaded'
            self.set_error(f'The macro changed after {action.capitalize()} '
                           f'was armed - nothing was {verb}. Press the '
                           f'hotkey again.')
        self._emit()

    def _cancel_pending(self, why):
        with self._pending_lock:
            action = self._pending_action
            if action is None:
                return
            self._clear_pending_locked()
        print(f"[macro] {action} {why}")

    def _slot_high_bank_async(self):
        # This runs on the keyboard listener. A single atomic assignment
        # preserves 0 -> digit ordering without blocking or off-thread races.
        # The following digit callback offloads the actual file IO.
        if self._pending_action is not None:
            self._pending_slot_bank = 9

    def _slot_cancel_async(self):
        threading.Thread(target=self._handle_slot_cancel,
                         daemon=True).start()

    def _handle_slot_cancel(self):
        with self._pending_lock:
            action = self._pending_action
            self._clear_pending_locked()
        if action:
            print(f"[macro] {action} cancelled")
        self._emit()

    # ---- shutdown ----

    def shutdown(self):
        self._stop_play_evt.set()
        with self._lock:
            # Latched under `_lock`: every record / play start checks it
            # under the same lock, so a start queued behind app teardown
            # can't install hooks or spawn a worker afterwards. A start
            # that won the lock just before us is stopped by the event
            # below (it may have replaced the one set above).
            self._shut_down = True
            self._stop_play_evt.set()
            self._stop_record_ticker_locked()
            with self._rec_lock:
                self._rec_live_session = None
            self._unhook()
            self._state = self.STATE_IDLE
            self._playing_slot = None
            self._playing_name = ''
            self._playing_source = ''
            self._playing_events = 0
        with self._pending_lock:
            self._clear_pending_locked()
            self._picker_swallowed.clear()
            self._drop_picker_hook_locked()
        if self._play_thread is not None:
            self._play_thread.join(timeout=2.0)

    # ---- internal ----

    _COMMAND_LOCK_WAIT_S = 0.4
    # Buffer / slot commands (UI buttons, the slot picker, record toggle)
    # are deliberate one-shot actions, not spam-prone triggers: wait longer
    # than an interrupt hand-off (play_slot may hold the lock ~1 s while
    # the old worker joins) before reporting "busy".
    _SLOT_CMD_WAIT_S = 2.5

    _NO_BACKEND_MSG = ('Input backend unavailable - check the Arduino '
                       'connection or switch Input to Software at the top of the window.')

    @contextlib.contextmanager
    def _command(self, what, timeout=None):
        """Acquire the command lock or give up.

        A trigger that cannot get the lock promptly is STALE by the time it
        would run — the user has usually pressed again — so drop it with a
        log line instead of queueing. Combined with the off-listener
        dispatch in KeybindManager, this is what makes spamming a hotkey
        behave: presses either act now or say why they did not."""
        if timeout is None:
            timeout = self._COMMAND_LOCK_WAIT_S
        if not self._command_lock.acquire(timeout=timeout):
            print(f"[macro] {what} dropped - another command still running")
            yield False
            return
        try:
            yield True
        finally:
            self._command_lock.release()

    def _is_repeated_play_trigger_locked(self, trigger_key):
        """True if `trigger_key` fired within TRIGGER_DEBOUNCE_S. A press
        that passes refreshes the window, so a held hotkey cannot
        relaunch the instant playback exits.

        This used to also swallow the press right after an explicit stop:
        the previous worker was still winding down, so the press stamped
        the window here and was then refused by the state check below,
        killing every press for the next 250 ms. That was the "stop the
        macro, press play once, nothing happens" bug. The fix is in
        `play_slot` / `play`, which now wait the winding-down worker out
        and start, so no refusal reaches this stamp."""
        now = time.monotonic()
        last = self._last_play_trigger_ts.get(trigger_key)
        if last is not None and now - last < self.TRIGGER_DEBOUNCE_S:
            print(f"[macro] {trigger_key[0]} {trigger_key[1] or ''} ignored - "
                  f"debounce ({(now - last) * 1000:.0f} ms since last, "
                  f"need {self.TRIGGER_DEBOUNCE_S * 1000:.0f})")
            return True
        self._last_play_trigger_ts[trigger_key] = now
        return False

    def _resolve_controller(self):
        if self._controller_provider is None:
            return None
        try:
            return self._controller_provider()
        except Exception as e:
            print(f"[macro] controller provider failed: {e}")
            return None

    def _unhook(self):
        if self._kb_hook is not None:
            try:
                keyboard.unhook(self._kb_hook)
            except Exception:
                pass
            self._kb_hook = None
        if self._mouse_hook is not None:
            try:
                mouse.unhook(self._mouse_hook)
            except Exception:
                pass
            self._mouse_hook = None

    # Recording filter rules (both devices):
    #   * PRESSES are captured only while Genshin is the foreground
    #     window — anything typed in another app (browser, terminal, the
    #     UI) is dropped.
    #   * RELEASES are captured iff their press was captured in this
    #     recording — even if Genshin lost focus in between (press W in
    #     game, alt-tab, release W: the release used to be dropped, so the
    #     next W press was swallowed as auto-repeat and the macro held W
    #     to the end). Releases of keys pressed BEFORE recording started
    #     (e.g. the record hotkey itself) are never captured.

    def _chord_part_for(self, name):
        for part, names in self._rec_ignore_parts.items():
            if name in names:
                return part
        return None

    # Session guard: `session` is the id the hook was installed with
    # (None = "the live one", for direct calls / tests). Everything that
    # reads or writes recording state runs under `_rec_lock` after the
    # session check; the foreground probe (GetForegroundWindow + an int
    # compare) runs before it so the lock is held only for the append.

    def _rec_session_ok_locked(self, session):
        live = self._rec_live_session
        return live is not None and (session is None or session == live)

    def _append_locked(self, record, key, etype):
        """Call an engine record_* and return the event dict it appended
        (None when it dropped the event, e.g. an auto-repeat down)."""
        events = self._engine.events
        before = len(events)
        record(key, etype)
        return events[-1] if len(events) > before else None

    def _on_kb_event(self, event, session=None):
        if self._state != self.STATE_RECORDING:
            return
        name = (event.name or '').lower() if event.name else ''
        if not name or name in self._excluded_kb:
            return
        etype = event.event_type
        # Key identity by scan code so a release whose name changed with
        # Shift ('1' down, '!' up) still matches its press.
        scan = getattr(event, 'scan_code', None)
        key_id = (scan, bool(getattr(event, 'is_keypad', False))) if scan \
            else name
        in_game = etype == 'up' or is_allowed_game_only()
        with self._rec_lock:
            if not self._rec_session_ok_locked(session):
                return
            if self._rec_ignore_parts:
                # Record-hotkey chord keys still held from the press that
                # started this recording: ignore until they come up once.
                part = self._chord_part_for(name)
                if part is not None:
                    if etype == 'up':
                        self._rec_ignore_parts.pop(part, None)
                    return
            if etype == 'up':
                recorded = self._rec_held_keys.pop(key_id, None)
                if recorded is None:
                    return
                self._rec_down_objs.pop(key_id, None)
                obj = self._append_locked(self._engine.record_keyboard,
                                          recorded, 'up')
                if obj is not None and self._rec_chord_presses:
                    # Release of a key from a tracked hotkey press?
                    self._attach_chord_release_locked(key_id, obj)
                return
            if not in_game:
                return
            recorded = self._rec_held_keys.setdefault(key_id, name)
            # Engine applies the auto-repeat suppression rule + timestamp.
            obj = self._append_locked(self._engine.record_keyboard,
                                      recorded, etype)
            if obj is None:
                return
            self._rec_down_objs.setdefault(key_id, obj)
            if recorded in self._rec_chord_main:
                self._note_chord_press_locked(key_id, obj)

    def _on_mouse_event(self, event, session=None):
        if self._state != self.STATE_RECORDING:
            return
        # Buttons only: cursor movement (MoveEvent) and the wheel
        # (WheelEvent) are never recorded — playback has no cursor model.
        if not isinstance(event, mouse.ButtonEvent):
            return
        btn = (event.button or '').lower()
        if not btn or btn in self._excluded_mouse:
            return
        etype = event.event_type
        in_game = etype == 'up' or is_allowed_game_only()
        with self._rec_lock:
            if not self._rec_session_ok_locked(session):
                return
            if etype == 'up':
                if btn in self._rec_held_mouse:
                    self._rec_held_mouse.discard(btn)
                    self._engine.record_mouse(btn, 'up')
                return
            if not in_game:
                return
            self._rec_held_mouse.add(btn)        # 'down' or 'double'
            self._engine.record_mouse(btn, etype)

    def _emit(self):
        try:
            snap = self.snapshot()
        except Exception:
            return
        self._publish(snap)

    def _publish(self, update):
        """Hand a status update to on_status, per field group: the
        in-memory group and the slot-file group (_SLOT_STATUS_FIELDS) each
        go out only if no newer generation of THAT group already did. A
        group-wide check would let a newer in-memory tick suppress an
        older snapshot's (still newest) slot list, or vice versa."""
        gen = update.get('macro_status_gen', 0)
        slots = {k: update[k] for k in self._SLOT_STATUS_FIELDS
                 if k in update}
        core = {k: v for k, v in update.items()
                if k not in self._SLOT_STATUS_FIELDS}
        with self._publish_lock:
            out = {}
            if slots and gen >= self._published_slots_gen:
                self._published_slots_gen = gen
                out.update(slots)
            if core and gen >= self._published_gen:
                self._published_gen = gen
                out.update(core)
            if not out:
                return
            try:
                self._on_status(out)
            except Exception:
                pass

"""Regression tests for the hotkey hot path.

Every test here guards a rule that was broken in production and cost an
in-game debugging round. The shared rule they enforce:

    Code that runs inside a WH_MOUSE_LL / WH_KEYBOARD_LL callback must be
    fast and must never block.

Windows silently and permanently unhooks a low-level hook whose callback
overruns LowLevelHooksTimeout. When that happens hotkeys stop working with
no error anywhere -- the failure mode is a user reporting "I press it and
nothing happens, I have to wait a bit". Three separate things put blocking
work on that callback:

  * GetWindowTextW against the foreground window (a cross-process
    WM_GETTEXT that blocks on the game's message loop)
  * print() -> QueueWriter -> mirror to a stdout that is not a console in
    a --windowed build
  * MacroController.play_slot joining a winding-down worker for up to 2 s

Run:  python -m unittest discover -s tests -v
"""
import io
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pc_client'))

import ui_core                                          # noqa: E402
from ui_core import KeybindManager, MacroController     # noqa: E402


class ForegroundGateHotPath(unittest.TestCase):
    """is_allowed_game_only() runs on the hook callback."""

    def test_does_not_query_foreign_window_text(self):
        """GetWindowTextW on another process's window sends WM_GETTEXT and
        blocks until that process answers. It must not be on this path."""
        with mock.patch.object(ui_core, '_foreground_hwnd', return_value=4242), \
             mock.patch.object(ui_core, '_window_title') as title, \
             mock.patch.object(ui_core, '_foreground_process_name') as proc:
            ui_core._game_hwnd = 4242
            self.assertTrue(ui_core.is_allowed_game_only())
            title.assert_not_called()
            proc.assert_not_called()

    def test_rejects_when_foreground_is_not_the_game(self):
        with mock.patch.object(ui_core, '_foreground_hwnd', return_value=1):
            ui_core._game_hwnd = 4242
            self.assertFalse(ui_core.is_allowed_game_only())

    def test_rejects_when_game_hwnd_unknown(self):
        with mock.patch.object(ui_core, '_foreground_hwnd', return_value=1):
            ui_core._game_hwnd = 0
            self.assertFalse(ui_core.is_allowed_game_only())

    def test_refresh_uses_findwindow_not_messaging(self):
        """FindWindowW does not message the target, so the refresher cannot
        block on a busy game."""
        fake = mock.MagicMock()
        fake.FindWindowW.return_value = 777
        with mock.patch.object(ui_core.ctypes, 'windll') as windll:
            windll.user32 = fake
            self.assertEqual(ui_core.refresh_game_hwnd(), 777)
        self.assertTrue(fake.FindWindowW.called)


class GateWrapperHotPath(unittest.TestCase):
    """KeybindManager._gate's wrapper IS the hook callback."""

    def setUp(self):
        self.km = KeybindManager(lambda: 0)

    def test_wrapper_returns_immediately_when_callback_is_slow(self):
        started = threading.Event()

        def slow():
            started.set()
            time.sleep(0.5)

        wrapper = self.km._gate(slow, 'app', 'slow_action')
        with mock.patch.object(ui_core, 'is_allowed_foreground',
                               return_value=True):
            t0 = time.perf_counter()
            wrapper()
            elapsed = time.perf_counter() - t0
        # The 2 s join that used to run here is what killed the hook.
        self.assertLess(elapsed, 0.05,
                        f"gate blocked the listener for {elapsed * 1000:.0f} ms")
        self.assertTrue(started.wait(1.0), "callback never ran off-thread")

    def test_wrapper_does_not_write_to_stdout(self):
        """print() on the callback goes through QueueWriter, which mirrors
        to a stdout that is not a console in a --windowed build."""
        wrapper = self.km._gate(lambda: None, 'app', 'quiet_action')
        buf = io.StringIO()
        with mock.patch.object(ui_core, 'is_allowed_foreground',
                               return_value=True):
            real, sys.stdout = sys.stdout, buf
            try:
                wrapper()
            finally:
                sys.stdout = real
        self.assertEqual(buf.getvalue(), '',
                         "gate printed on the listener thread")

    def test_refusal_still_reaches_the_log(self):
        """Moving logging off the callback must not make refusals silent --
        a silent refusal is indistinguishable from a dead hook."""
        wrapper = self.km._gate(lambda: None, 'app', 'refused_action')
        buf = io.StringIO()
        with mock.patch.object(ui_core, 'is_allowed_foreground',
                               return_value=False):
            real, sys.stdout = sys.stdout, buf
            try:
                wrapper()
                time.sleep(0.2)          # dispatcher does the printing
            finally:
                sys.stdout = real
        self.assertIn('refused_action', buf.getvalue())
        self.assertIn('ignored', buf.getvalue())

    def test_full_queue_does_not_block(self):
        """A backed-up dispatcher must make the callback drop the press, not
        wait for room -- waiting is what kills the hook."""
        blocked = threading.Event()
        self.km._dispatch_q.put_nowait(
            ('block', lambda: blocked.wait(2.0), None))
        while True:                       # fill it to the brim
            try:
                self.km._dispatch_q.put_nowait(('x', lambda: None, None))
            except Exception:
                break
        wrapper = self.km._gate(lambda: None, 'app', 'flood')
        with mock.patch.object(ui_core, 'is_allowed_foreground',
                               return_value=True):
            t0 = time.perf_counter()
            wrapper()
            self.assertLess(time.perf_counter() - t0, 0.05)


class NoPerEventPythonWork(unittest.TestCase):
    """The app must not hook every mouse event.

    A 10-minute measurement saw ~345 mouse events/second. A
    hook on all of them is that many Python callbacks per second on the
    listener thread, which contributes to the delivery stalls it was
    added to detect. Nothing is hooked until a mouse binding is set; each
    mouse binding then adds one button filter -- the same per-event cost
    mouse.on_button had (it is _listener.add_handler underneath), now
    registered via mouse.hook so the gate can see the event timestamp."""

    def test_keybind_manager_installs_no_global_mouse_hook(self):
        with mock.patch.object(ui_core.mouse, 'hook') as hook:
            KeybindManager(lambda: 0)
        self.assertFalse(
            hook.called,
            "KeybindManager must not hook every mouse event")

    def test_no_dead_hook_watchdog(self):
        """The watchdog could not distinguish a stall from a dead hook, and
        every spurious re-registration drops a real press."""
        self.assertFalse(hasattr(KeybindManager, '_hook_watchdog'))


class NonSuppressingKeyboardHotkeys(unittest.TestCase):
    """Keyboard bindings may observe F globally but must never reserve it.

    RegisterHotKey makes a binding unavailable to every other application
    until this process exits. The v1.5.0 behavior used a non-suppressing
    keyboard hook and then foreground-gated the callback, so F still reached
    whichever unrelated application was active.
    """

    # Intentional change: keyboard bindings no longer go through
    # keyboard.add_hotkey (exact-set matching broke every hotkey while the
    # bot held a rhythm key, and it re-fired on auto-repeat). They are
    # matched on ONE keyboard.hook instead -- still non-suppressing, which
    # is the rule these tests guard. See tests/test_ux_hotkeys.py.
    def test_keyboard_binding_uses_non_suppressing_hook(self):
        with mock.patch.object(
            ui_core.keyboard,
            'hook',
            return_value='hook-handle',
        ) as hook, mock.patch.object(
            ui_core.keyboard, 'add_hotkey') as add_hotkey:
            km = KeybindManager(lambda: 0)
            km.set('macro_active_3', 'f', lambda: None, scope='game')

        hook.assert_called_once()
        _args, kwargs = hook.call_args
        self.assertFalse(kwargs.get('suppress', False))
        add_hotkey.assert_not_called()
        self.assertIn('macro_active_3', km.get_bindings())

    def test_keyboard_binding_does_not_create_native_global_registration(self):
        with mock.patch.object(
            ui_core.keyboard,
            'hook',
            return_value='hook-handle',
        ):
            km = KeybindManager(lambda: 0)
            km.set('macro_active_3', 'f', lambda: None, scope='game')

        self.assertFalse(hasattr(km, '_native_hotkeys'))
        self.assertFalse(hasattr(ui_core, '_NativeHotkeyDispatcher'))


class TriggerDebounce(unittest.TestCase):
    def setUp(self):
        self.mc = MacroController(lambda: None, lambda: None)

    def test_second_press_inside_window_is_refused(self):
        key = ('slot', 1)
        self.assertFalse(self.mc._is_repeated_play_trigger_locked(key))
        self.assertTrue(self.mc._is_repeated_play_trigger_locked(key))

    def test_refused_press_does_not_extend_the_window(self):
        """A refusal that re-stamped the window would make spamming
        permanently self-defeating."""
        key = ('slot', 1)
        self.mc._is_repeated_play_trigger_locked(key)
        first = self.mc._last_play_trigger_ts[key]
        self.mc._is_repeated_play_trigger_locked(key)
        self.assertEqual(self.mc._last_play_trigger_ts[key], first)

    def test_stop_clears_the_debounce(self):
        """Stop is a deliberate 're-trigger' signal; the user must not have
        to wait the window out afterwards."""
        self.mc._is_repeated_play_trigger_locked(('slot', 1))
        self.mc._state = self.mc.STATE_PLAYING
        self.mc._stop_play_evt = threading.Event()
        self.mc.stop_play()
        self.assertEqual(self.mc._last_play_trigger_ts, {})


if __name__ == '__main__':
    unittest.main()

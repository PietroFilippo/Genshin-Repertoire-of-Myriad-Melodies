import sys
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'pc_client'))

import controller as controller_module  # noqa: E402
from macro_engine import MacroEngine  # noqa: E402


def _event(t, device, key, event_type):
    return {
        'time': t,
        'device': device,
        'key': key,
        'event_type': event_type,
    }


class TimedController:
    def __init__(self, handled):
        self.handled = handled
        self.timed_calls = []
        self.calls = []

    def play_timed_macro(self, events, stop_evt=None):
        self.timed_calls.append((list(events), stop_evt))
        return self.handled

    def key_down(self, key):
        self.calls.append(('key_down', key))

    def key_up(self, key):
        self.calls.append(('key_up', key))

    def mouse_down(self, button):
        self.calls.append(('mouse_down', button))

    def mouse_up(self, button):
        self.calls.append(('mouse_up', button))


class FakeFirmwareSerial:
    """Small synchronous v2/v3 sketch model for host-protocol tests."""

    def __init__(self, version=2):
        self.is_open = True
        self.version = version
        self.writes = []
        self._responses = bytearray()
        self._count = 0
        self._crc = 0

    @property
    def in_waiting(self):
        return len(self._responses)

    def reset_input_buffer(self):
        self._responses.clear()

    def read(self, count):
        result = bytes(self._responses[:count])
        del self._responses[:count]
        return result

    def write(self, payload):
        command = payload.decode('ascii').strip()
        self.writes.append(command)
        if command == 'V':
            self._reply(f'V:{self.version}:TM:160')
        elif command.startswith('L:'):
            _, count, crc = command.split(':')
            self._count = int(count)
            self._crc = int(crc)
            self._reply('L:OK')
        elif command == 'C':
            self._reply(f'R:{self._count}:{self._crc}')
        elif command == 'S':
            # Deliberately coalesce START and DONE to verify the host does
            # not discard a later line from the same USB read.
            self._reply('S:OK')
            if self.version >= 3:
                values = ':'.join(str(10 + index)
                                  for index in range(self._count))
                self._reply(f'T:{self._count}:{values}')
            self._reply(f'D:{self._count}:80:20:0:0:0')
        elif command == 'A':
            self._reply('A:OK')
        return len(payload)

    def _reply(self, line):
        self._responses.extend((line + '\n').encode('ascii'))


class ScheduledMacroRoutingTests(unittest.TestCase):
    def test_timed_backend_owns_event_dispatch_when_supported(self):
        engine = MacroEngine()
        engine.replace_events([
            _event(0.0, 'keyboard', 'e', 'down'),
            _event(0.01, 'keyboard', 'e', 'up'),
        ])
        stop_evt = threading.Event()
        ctrl = TimedController(handled=True)

        engine.play(ctrl, stop_evt=stop_evt, rhythm_keys=('a',))

        self.assertEqual(1, len(ctrl.timed_calls))
        self.assertIs(stop_evt, ctrl.timed_calls[0][1])
        self.assertNotIn(('key_down', 'e'), ctrl.calls)
        self.assertNotIn(('key_up', 'e'), ctrl.calls)
        self.assertIn(('key_up', 'a'), ctrl.calls)
        self.assertIn(('mouse_up', 'left'), ctrl.calls)
        self.assertIn(('mouse_up', 'right'), ctrl.calls)

    def test_host_scheduler_remains_the_compatibility_fallback(self):
        engine = MacroEngine()
        engine.replace_events([
            _event(0.0, 'keyboard', 'q', 'down'),
            _event(0.0, 'keyboard', 'q', 'up'),
        ])
        ctrl = TimedController(handled=False)

        engine.play(ctrl)

        self.assertEqual(1, len(ctrl.timed_calls))
        self.assertEqual(
            [('key_down', 'q'), ('key_up', 'q')],
            [call for call in ctrl.calls if call[1] == 'q'],
        )


class ScheduledMacroEncodingTests(unittest.TestCase):
    def test_event_lateness_trace_requires_matching_event_count(self):
        self.assertEqual(
            [11, 22, 33],
            controller_module._parse_event_lateness_trace(
                'T:3:11:22:33',
                3,
            ),
        )
        self.assertIsNone(
            controller_module._parse_event_lateness_trace(
                'T:2:11:22',
                3,
            )
        )

    def test_compiler_preserves_order_and_encodes_milliseconds(self):
        packed, crc = controller_module._compile_timed_macro_events([
            _event(0.0004, 'keyboard', 'e', 'down'),
            _event(0.0016, 'keyboard', 'e', 'up'),
            _event(0.0016, 'mouse', 'right', 'double'),
            _event(0.0500, 'mouse', 'right', 'up'),
        ])

        self.assertEqual([
            (0, controller_module._TIMED_KEY_DOWN, ord('e')),
            (2, controller_module._TIMED_KEY_UP, ord('e')),
            (2, controller_module._TIMED_MOUSE_DOWN, 2),
            (50, controller_module._TIMED_MOUSE_UP, 2),
        ], packed)
        self.assertEqual(self._reference_crc(packed), crc)

    def test_compiler_rejects_inputs_the_firmware_cannot_represent(self):
        with self.assertRaises(ValueError):
            controller_module._compile_timed_macro_events([
                _event(0.0, 'mouse', 'x', 'down'),
            ])

    def test_controller_negotiates_uploads_and_reuses_committed_buffer(self):
        ctrl = controller_module.ArduinoHIDController.__new__(
            controller_module.ArduinoHIDController)
        ctrl.ser = FakeFirmwareSerial()
        ctrl._write_lock = threading.Lock()
        ctrl._macro_lock = threading.Lock()
        ctrl._rx_buffer = bytearray()
        ctrl._pending_response_lines = []
        ctrl._timed_macro_supported = None
        ctrl._timed_macro_max_events = 0
        ctrl._loaded_timed_signature = None
        events = [
            _event(0.0, 'keyboard', 'e', 'down'),
            _event(0.0, 'keyboard', 'e', 'up'),
        ]

        self.assertTrue(ctrl.play_timed_macro(events))
        first_writes = list(ctrl.ser.writes)
        self.assertEqual('V', first_writes[0])
        self.assertTrue(any(line.startswith('L:2:') for line in first_writes))
        self.assertEqual(2, sum(line.startswith('E:') for line in first_writes))
        self.assertEqual('S', first_writes[-1])

        self.assertTrue(ctrl.play_timed_macro(events))
        second_writes = ctrl.ser.writes[len(first_writes):]
        self.assertEqual(['S'], second_writes)

    def test_controller_accepts_v3_and_reports_board_timings(self):
        ctrl = controller_module.ArduinoHIDController.__new__(
            controller_module.ArduinoHIDController)
        ctrl.ser = FakeFirmwareSerial(version=3)
        ctrl._write_lock = threading.Lock()
        ctrl._macro_lock = threading.Lock()
        ctrl._rx_buffer = bytearray()
        ctrl._pending_response_lines = []
        ctrl._timed_macro_supported = None
        ctrl._timed_macro_protocol_version = 0
        ctrl._timed_macro_max_events = 0
        ctrl._loaded_timed_signature = None
        events = [
            _event(1.000, 'mouse', 'left', 'down'),
            _event(1.200, 'keyboard', 'left shift', 'down'),
            _event(1.291, 'keyboard', 'left shift', 'up'),
            _event(1.351, 'mouse', 'left', 'up'),
            _event(1.401, 'mouse', 'left', 'down'),
            _event(1.601, 'keyboard', 'left shift', 'down'),
            _event(1.692, 'keyboard', 'left shift', 'up'),
            _event(1.709, 'mouse', 'left', 'up'),
        ]

        output = StringIO()
        with redirect_stdout(output):
            self.assertTrue(ctrl.play_timed_macro(events))

        log = output.getvalue()
        self.assertIn('firmware v3', log)
        # The fake board reports 80 us worst case and event n late by 10+n us.
        self.assertEqual(
            {'completed': True, 'sent': 8, 'worst_ms': 0.08, 'late': 0,
             'worst_index': 7},
            ctrl.last_timed_report)

    def test_controller_does_not_delay_start_with_visual_sync(self):
        ctrl = controller_module.ArduinoHIDController.__new__(
            controller_module.ArduinoHIDController)
        ctrl.ser = FakeFirmwareSerial()
        ctrl._write_lock = threading.Lock()
        ctrl._macro_lock = threading.Lock()
        ctrl._rx_buffer = bytearray()
        ctrl._pending_response_lines = []
        ctrl._timed_macro_supported = None
        ctrl._timed_macro_max_events = 0
        ctrl._loaded_timed_signature = None

        sync_calls = []

        def forbidden_frame_sync(stop_evt=None):
            sync_calls.append(stop_evt)
            return {
                'synced': False,
                'wait_ms': 840.0,
                'polls': 0,
                'changed_pixels': 0,
                'reason': 'timeout',
            }

        # Keep the failed v1.5.1 hook name as a tripwire. Playback must ignore
        # it and send START immediately after upload/commit.
        ctrl._timed_start_sync = forbidden_frame_sync
        events = [
            _event(0.0, 'keyboard', 'e', 'down'),
            _event(0.01, 'keyboard', 'e', 'up'),
        ]

        self.assertTrue(ctrl.play_timed_macro(events))
        self.assertEqual([], sync_calls)
        self.assertEqual('S', ctrl.ser.writes[-1])

    @staticmethod
    def _reference_crc(events):
        crc = 0xFFFF
        for at_ms, op, code in events:
            payload = at_ms.to_bytes(4, 'little') + bytes((op, code))
            for value in payload:
                crc ^= value << 8
                for _ in range(8):
                    if crc & 0x8000:
                        crc = ((crc << 1) ^ 0x1021) & 0xFFFF
                    else:
                        crc = (crc << 1) & 0xFFFF
        return crc


if __name__ == '__main__':
    unittest.main()

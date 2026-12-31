import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'pc_client'))

import ui_core  # noqa: E402


class MacroCapacityTests(unittest.TestCase):
    def test_settings_normalize_three_active_macros_through_slot_18(self):
        active = ui_core._normalize_active_macros([
            {'slot': 1, 'hotkey': 'f1'},
            {'slot': 10, 'hotkey': 'f2'},
            {'slot': 18, 'hotkey': 'f3'},
            {'slot': 7, 'hotkey': 'f4'},
        ])

        self.assertEqual(3, ui_core.ACTIVE_MACRO_COUNT)
        self.assertEqual(18, ui_core.MACRO_SLOT_COUNT)
        self.assertEqual(
            [
                {'slot': 1, 'hotkey': 'f1'},
                {'slot': 10, 'hotkey': 'f2'},
                {'slot': 18, 'hotkey': 'f3'},
            ],
            active,
        )

    def test_controller_can_save_load_rename_and_clear_slot_18(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(ui_core, 'macros_dir', return_value=Path(td)):
            macro = ui_core.MacroController(lambda: None, lambda _data: None)
            macro.set_events([
                {'time': 0.0, 'device': 'keyboard', 'key': 'e',
                 'event_type': 'down'},
                {'time': 0.03, 'device': 'keyboard', 'key': 'e',
                 'event_type': 'up'},
            ])

            self.assertTrue(macro.save_slot(18, 'eighteen'))
            self.assertEqual([18], macro.list_slots())
            self.assertTrue(macro.load_slot(18))
            self.assertTrue(macro.rename_slot(18, 'last slot'))
            payload = json.loads(
                (Path(td) / 'macro_18.json').read_text(encoding='utf-8'))
            self.assertEqual('last slot', payload['name'])
            self.assertTrue(macro.clear_slot(18))
            self.assertEqual([], macro.list_slots())

    def test_zero_then_nine_selects_slot_18(self):
        macro = ui_core.MacroController(lambda: None, lambda _data: None)
        chosen = []
        macro._pending_action = 'load'
        macro._slot_high_bank_async()

        with mock.patch.object(
                macro, 'load_slot', side_effect=lambda slot: chosen.append(slot)):
            macro._handle_slot_choice(9)

        self.assertEqual([18], chosen)

    def test_frontend_exposes_three_active_rows_and_eighteen_slots(self):
        html = (ROOT / 'pc_client' / 'web' / 'index.html').read_text(
            encoding='utf-8')
        active = re.findall(r'class="active-macro-row" data-active="(\d+)"', html)
        slots = re.findall(r'class="slot" data-slot="(\d+)"', html)

        self.assertEqual(['1', '2', '3'], active)
        self.assertEqual([str(n) for n in range(1, 19)], slots)


if __name__ == '__main__':
    unittest.main()

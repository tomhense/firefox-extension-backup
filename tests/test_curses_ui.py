import curses
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from firefox_extension_backup import ui


class FakeWindow:
    def __init__(self, keys, height=20, width=80):
        self.keys = iter(keys)
        self.height = height
        self.width = width
        self.draws = []

    def keypad(self, value):
        pass

    def erase(self):
        pass

    def getmaxyx(self):
        return self.height, self.width

    def addnstr(self, row, col, text, width, attr):
        self.draws.append(text[:width])

    def move(self, row, col):
        pass

    def refresh(self):
        pass

    def get_wch(self):
        return next(self.keys)


class CursesUITests(unittest.TestCase):
    def setUp(self):
        self.cursor_patch = patch.object(ui, '_cursor')
        self.cursor_patch.start()
        self.addCleanup(self.cursor_patch.stop)

    def test_profiles_arrows_and_manual_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'extensions.json').write_text('{}')
            window = FakeWindow([curses.KEY_DOWN, '\n', *str(path), '\n'])
            chosen = ui._choose_profile(window, [('first', Path('/first'))])
            self.assertEqual(chosen, path.resolve())
            self.assertTrue(any('Enter profile directory' in text for text in window.draws))

    def test_invalid_manual_path_retries_and_escape_returns_to_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'extensions.json').write_text('{}')
            invalid = str(path / 'missing')
            window = FakeWindow(['\n', *invalid, '\n', '\x15', *str(path), '\n'])
            self.assertEqual(ui._choose_profile(window, []), path.resolve())
            self.assertTrue(any('must contain extensions.json' in text for text in window.draws))
            window = FakeWindow(['\n', '\x1b', 'q'])
            self.assertIsNone(ui._choose_profile(window, []))

    def test_multiselect_and_cancellation(self):
        items = [
            {'id': 'first', 'user_disabled': False, 'metadata': {'defaultLocale': {'name': 'First'}}},
            {'id': 'second', 'user_disabled': True, 'metadata': {}},
            {'id': 'third', 'metadata': {'userDisabled': False}},
        ]
        window = FakeWindow([' ', curses.KEY_DOWN, curses.KEY_DOWN, ' ', '\n'])
        self.assertEqual(ui._choose_extensions(window, items, 'Choose extensions'), [items[0], items[2]])
        self.assertTrue(any('disabled' in text for text in window.draws))
        self.assertIsNone(ui._choose_extensions(FakeWindow(['q']), items, 'Choose'))
        self.assertEqual(ui._choose_extensions(FakeWindow(['\n']), items, 'Choose'), [])
        self.assertEqual(ui._choose_extensions(FakeWindow(['a', '\n']), items, 'Choose'), items)
        self.assertEqual(ui._choose_extensions(FakeWindow(['a', 'a', '\n']), items, 'Choose'), [])

    def test_lists_scroll_and_show_current_item(self):
        labels = [f'item {i}' for i in range(30)]
        window = FakeWindow([curses.KEY_END, '\n'], height=8)
        self.assertEqual(ui._menu(window, 'Choose', labels), 29)
        self.assertTrue(any('item 29' in text for text in window.draws))

    def test_confirmation_defaults_to_no_and_shows_all_material_warnings(self):
        one = {'id': 'one@example', 'metadata': {'userDisabled': False}}
        two = {'id': 'two@example', 'metadata': {'userDisabled': True}}
        window = FakeWindow(['\n'], height=40)
        self.assertFalse(ui._confirm_restore(window, Path('/a/profile'), [one, two], [two]))
        text = '\n'.join(window.draws)
        for value in ('/a/profile', 'one@example', 'two@example', 'closed', 'replaced', 'not restored'):
            self.assertIn(value, text)
        self.assertTrue(ui._confirm_restore(FakeWindow([curses.KEY_RIGHT, '\n']), Path('/a'), [one], []))
        self.assertTrue(ui._confirm_restore(FakeWindow(['y']), Path('/a'), [one], []))
        self.assertFalse(ui._confirm_restore(FakeWindow(['q']), Path('/a'), [one], []))

    def test_small_terminal_cannot_select_or_confirm_unseen_options(self):
        window = FakeWindow(['\n', 'q'], height=2, width=10)
        self.assertIsNone(ui._menu(window, 'Choose', ['one']))
        window = FakeWindow(['y', 'q'], height=6, width=15)
        self.assertFalse(ui._confirm_restore(window, Path('/a'), [], []))
        self.assertTrue(any('Resize' in text for text in window.draws))

    def test_public_wrappers_and_empty_extension_list(self):
        self.assertEqual(ui.choose_extensions([], 'Choose'), [])
        with patch.object(curses, 'wrapper', return_value='selected') as wrapped:
            self.assertEqual(ui.choose_profile([('x', Path('/x'))]), 'selected')
            self.assertEqual(wrapped.call_args.args[0], ui._choose_profile)


if __name__ == '__main__':
    unittest.main()

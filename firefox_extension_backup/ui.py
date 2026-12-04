"""Terminal menus for selecting Firefox profiles and extensions."""

from pathlib import Path
import textwrap

try:
    import curses
except ImportError:  # Windows needs the optional windows-curses package.
    curses = None


def _wrap(callback, *args):
    if curses is None:
        raise RuntimeError('The curses interface is unavailable; install windows-curses on Windows.')
    try:
        return curses.wrapper(callback, *args)
    except curses.error as exc:
        raise RuntimeError('The interactive interface requires a usable terminal.') from exc


def _cursor(visible):
    try:
        curses.curs_set(1 if visible else 0)
    except curses.error:
        pass


def _draw(screen, row, col, text, width, attr=0):
    if width <= 0:
        return
    # Text can contain newlines or controls from extension-provided metadata.
    text = ''.join(char if char.isprintable() else ' ' for char in str(text))
    try:
        screen.addnstr(row, col, text, width, attr)
    except curses.error:
        # Writing the lower-right cell or a wide character can raise on curses.
        pass


def _screen(screen, title, hint):
    screen.erase()
    height, width = screen.getmaxyx()
    if height and width:
        _draw(screen, 0, 0, title, max(0, width - 1), curses.A_BOLD)
    if height > 1:
        _draw(screen, height - 1, 0, hint, max(0, width - 1))
    return height, width


def _menu(screen, title, labels, multi=False):
    """Return selected indices, or None on cancellation."""
    _cursor(False)
    screen.keypad(True)
    cursor = 0
    top = 0
    selected = set()
    while True:
        hint = ('Up/Down: move  Space: toggle  A: all  Enter: continue  Q: cancel' if multi
                else 'Up/Down: move  Enter: choose  Q: cancel')
        height, width = _screen(screen, title, hint)
        capacity = max(0, height - 3) if width >= 20 else 0
        if capacity:
            if cursor < top:
                top = cursor
            elif cursor >= top + capacity:
                top = cursor - capacity + 1
            top = max(0, min(top, max(0, len(labels) - capacity)))
            for row, index in enumerate(range(top, min(len(labels), top + capacity)), 2):
                mark = ('[x] ' if index in selected else '[ ] ') if multi else ''
                prefix = '> ' if index == cursor else '  '
                attr = curses.A_REVERSE if index == cursor else 0
                _draw(screen, row, 0, prefix + mark + labels[index], max(0, width - 1), attr)
        elif height > 1:
            _draw(screen, 1, 0, 'Resize the terminal to see the choices.', max(0, width - 1))
        screen.refresh()
        key = screen.get_wch()
        if key in ('q', 'Q', '\x1b'):
            return None
        if capacity == 0:
            continue
        if key in (curses.KEY_UP, 'k'):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, 'j'):
            cursor = min(len(labels) - 1, cursor + 1)
        elif key == curses.KEY_HOME:
            cursor = 0
        elif key == curses.KEY_END:
            cursor = len(labels) - 1
        elif key == curses.KEY_PPAGE:
            cursor = max(0, cursor - max(1, capacity))
        elif key == curses.KEY_NPAGE:
            cursor = min(len(labels) - 1, cursor + max(1, capacity))
        elif multi and key == ' ':
            if cursor in selected:
                selected.remove(cursor)
            else:
                selected.add(cursor)
        elif multi and key in ('a', 'A'):
            selected = set() if len(selected) == len(labels) else set(range(len(labels)))
        elif key in ('\n', '\r', curses.KEY_ENTER):
            return sorted(selected) if multi else cursor


def _path_prompt(screen):
    text = []
    position = 0
    message = ''
    _cursor(True)
    try:
        while True:
            height, width = _screen(screen, 'Enter profile directory', 'Enter: choose  Esc: back  Ctrl-U: clear')
            prompt = 'Path: '
            if height > 2:
                available = max(1, width - len(prompt) - 2)
                start = max(0, position - available + 1)
                displayed = ''.join(text[start:start + available])
                _draw(screen, 2, 0, prompt + displayed, max(0, width - 1))
                if height > 4 and message:
                    _draw(screen, 4, 0, message, max(0, width - 1), curses.A_BOLD)
                try:
                    screen.move(2, min(max(0, width - 1), len(prompt) + position - start))
                except curses.error:
                    pass
            if (height < 5 or width < 20) and height > 1:
                _draw(screen, 1, 0, 'Resize the terminal to enter a path.', max(0, width - 1))
            screen.refresh()
            key = screen.get_wch()
            if key == '\x1b':
                return None
            if height < 5 or width < 20:
                continue
            if key in ('\n', '\r', curses.KEY_ENTER):
                if not text:
                    message = 'Enter a directory path.'
                    continue
                try:
                    path = Path(''.join(text)).expanduser()
                    if path.is_dir() and (path / 'extensions.json').is_file():
                        return path.resolve()
                except (OSError, RuntimeError, ValueError):
                    pass
                message = 'Directory must contain extensions.json.'
            elif key in (curses.KEY_BACKSPACE, '\b', '\x7f'):
                if position:
                    position -= 1
                    del text[position]
            elif key == curses.KEY_DC:
                if position < len(text):
                    del text[position]
            elif key == curses.KEY_LEFT:
                position = max(0, position - 1)
            elif key == curses.KEY_RIGHT:
                position = min(len(text), position + 1)
            elif key == curses.KEY_HOME:
                position = 0
            elif key == curses.KEY_END:
                position = len(text)
            elif key == '\x15':
                text.clear()
                position = 0
            elif isinstance(key, str) and key.isprintable():
                text.insert(position, key)
                position += len(key)
    finally:
        _cursor(False)


def _choose_profile(screen, profiles):
    labels = [f'{name} ({path})' for name, path in profiles]
    labels.append('Enter a profile directory...')
    while True:
        index = _menu(screen, 'Choose a Firefox or LibreWolf profile', labels)
        if index is None:
            return None
        if index < len(profiles):
            return profiles[index][1]
        path = _path_prompt(screen)
        if path is not None:
            return path


def choose_profile(profiles):
    """Choose a discovered profile or enter a custom directory; None cancels."""
    return _wrap(_choose_profile, list(profiles))


def _extension_label(item):
    metadata = item.get('metadata') or {}
    locale = metadata.get('defaultLocale') or {} if isinstance(metadata, dict) else {}
    name = locale.get('name') if isinstance(locale, dict) else None
    addon_id = item.get('id', '')
    value = item.get('user_disabled')
    if not isinstance(value, bool) and isinstance(metadata, dict):
        value = metadata.get('userDisabled')
    state = 'disabled' if value is True else 'enabled' if value is False else 'state unknown'
    return f'{name or addon_id} ({addon_id}; {state})'


def _choose_extensions(screen, items, title):
    indices = _menu(screen, title, [_extension_label(item) for item in items], multi=True)
    return None if indices is None else [items[index] for index in indices]


def choose_extensions(items, title):
    """Select zero or more extensions, preserving input order; None cancels."""
    items = list(items)
    if not items:
        return []
    return _wrap(_choose_extensions, items, title)


def _confirm_restore(screen, profile, install, data):
    _cursor(False)
    screen.keypad(True)
    confirmed = False
    scroll = 0
    while True:
        height, width = _screen(screen, 'Confirm restore', 'Up/Down: scroll  Left/Right: choose  Enter: confirm  Q: cancel')
        lines = ['Target profile: ' + str(profile), '', 'Install:']
        lines.extend('  ' + _extension_label(item) for item in install) if install else lines.append('  (none)')
        lines.extend(['', 'Restore data:'])
        lines.extend('  ' + _extension_label(item) for item in data) if data else lines.append('  (none)')
        if data:
            lines.extend(['', 'Shared extension settings/stores and legacy storage.sync are not restored.'])
        lines.extend(['', 'Firefox or LibreWolf must be closed.', 'Existing selected packages and data will be replaced.'])
        wrapped = []
        for line in lines:
            wrapped.extend(textwrap.wrap(line, width=max(1, width - 2), replace_whitespace=False,
                                         drop_whitespace=False) or [''])
        capacity = max(0, height - 5)
        scroll = min(scroll, max(0, len(wrapped) - capacity))
        for row, line in enumerate(wrapped[scroll:scroll + capacity], 2):
            _draw(screen, row, 0, line, max(0, width - 1))
        if height >= 3:
            _draw(screen, height - 3, 0, 'Proceed with restore?', max(0, width - 1), curses.A_BOLD)
        if height >= 2:
            _draw(screen, height - 2, 0, ('  No    [Yes]' if confirmed else '[No]     Yes'), max(0, width - 1), curses.A_REVERSE)
        if (height < 8 or width < 30) and height > 1:
            _draw(screen, 1, 0, 'Resize the terminal to confirm.', max(0, width - 1))
        screen.refresh()
        key = screen.get_wch()
        if key in ('q', 'Q', '\x1b', 'n', 'N'):
            return False
        if height < 8 or width < 30:
            continue
        if key in ('y', 'Y'):
            return True
        if key in (curses.KEY_LEFT, curses.KEY_RIGHT, '\t'):
            confirmed = not confirmed
        elif key == curses.KEY_UP:
            scroll = max(0, scroll - 1)
        elif key == curses.KEY_DOWN:
            scroll = min(max(0, len(wrapped) - capacity), scroll + 1)
        elif key == curses.KEY_PPAGE:
            scroll = max(0, scroll - max(1, capacity))
        elif key == curses.KEY_NPAGE:
            scroll = min(max(0, len(wrapped) - capacity), scroll + max(1, capacity))
        elif key in ('\n', '\r', curses.KEY_ENTER):
            return confirmed


def confirm_restore(profile, install, data):
    """Show the restore summary and ask for confirmation, defaulting to No."""
    return _wrap(_confirm_restore, profile, list(install), list(data))

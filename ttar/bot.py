import json
import re
import html

from .core import balance_reached, elo

from .webhook import chat_of
from .photo import fingerprints
from .recognizer import PARSER_VERSION
from .operations import COMMANDS as OWNER_COMMANDS, enqueue as enqueue_operation

ROSTER = [('М', 'Максим'), ('И', 'Илья'), ('Р', 'Рома'), ('В', 'Валя')]
MENU_COMMANDS = [
    {'command': command, 'description': description} for command, description in [
        ('confirm', 'Подтвердить последний список партий'),
        ('stat', 'Последние N партий, по умолчанию 1000'),
        ('graph', 'Графики Elo по датам, партиям и последнему фото'),
        ('spreadsheet', 'Таблица со всей историей партий'),
        ('work', 'Вопрос о теннисе; доработки — только Илья'),
        ('create_booking', 'Для Ильи: забронировать зал'),
        ('cancel_booking', 'Для Ильи: отменить нашу бронь'),
    ]
]
HELP = ('Пришли фото, проверь список и нажми «Подтвердить». Нужны 2 разных участника.\n'
        '/stat N — последние N партий. По умолчанию N = 1000.\n'
        '/graph — Эло по датам, партиям и за сегодня/последнее фото.\n'
        '/spreadsheet — таблица со всей историей партий.\n'
        '/elo_chase — сколько побед подряд нужно Илье над Максом для обгона в Elo.\n'
        '/work вопрос — для всех; доработки бота — только для Ильи.\n'
        'Для Ильи:\n'
        '/create_booking ГГГГ-ММ-ДД ЧЧ:ММ [минуты] — забронировать зал.\n'
        '/cancel_booking ГГГГ-ММ-ДД [ЧЧ:ММ] — отменить нашу бронь.')


def parse_window(value, default=1000):
    if not value:
        return default
    if not value.isdigit() or not 1 <= int(value) <= 100000:
        raise ValueError('Укажи число партий: /stat 1000')
    return int(value)


def stats_button(store):
    return {'inline_keyboard': [[{'text': 'Посчитать статистику',
                                 'callback_data': 'stats:' + store.setting('stats_window')}]]}


def draft_footer(store, pid):
    photo = store.photo(pid)
    if photo['status'] == 'cancelled':
        return 'Фотография отменена. Партии не учитываются.', stats_button(store)
    games = json.loads(photo['proposal'])
    if not games and photo['status'] == 'draft':
        return 'Завершённых партий на фото не нашёл.', stats_button(store)
    votes = store.vote_count(pid)
    buttons = [[{'text': f'Подтвердить · {votes}/2',
                 'callback_data': f"confirm:{pid}:{photo['revision']}"}]]
    if photo['status'] == 'confirmed':
        text = f'Учтено партий: {len(games)}.'
        if votes:
            text += f' Подтвердили: {votes}/2.'
    else:
        text = f'Подтвердили: {votes}/2.\nЕсли всё верно, нажми «Подтвердить» ниже. Нужны 2 разных участника.'
        if games:
            text += '\nElo рассчитан предварительно; будет учтён после подтверждения.'
    summary = elo_summary(store, pid)
    if summary:
        text += '\n\n' + summary
    buttons.extend(stats_button(store)['inline_keyboard'])
    return text, {'inline_keyboard': buttons}


def elo_summary(store, pid):
    """Sum unrounded changes for this photo."""
    totals = {}
    game_lines(store, pid, totals=totals)
    if not totals:
        return ''
    return 'Суммарный дифф Elo за фото:\n' + '\n'.join(
        f'{html.escape(store.name(player))}: {delta:+.0f}'
        for player, delta in totals.items())


def game_lines(store, pid, *, budget=False, include_elo=True, totals=None):
    photo = store.photo(pid)
    games = json.loads(photo['proposal'])
    recorded = {row['ordinal']: row for row in store.db.execute(
        'SELECT * FROM games WHERE photo_id=?', (pid,))}
    ratings = {}
    if photo['status'] == 'draft':
        # Replay only earlier confirmed games: an old photo can be submitted
        # after newer games have already affected the current ratings.
        for row in store.db.execute(
                'SELECT g.*, p.message_id FROM games g JOIN photos p ON p.id=g.photo_id '
                'WHERE g.active=1 ORDER BY g.occurred_at,p.message_id,g.ordinal,g.id'):
            if (row['occurred_at'], row['message_id'], row['photo_id']) >= (
                    photo['occurred_at'], photo['message_id'], pid):
                continue
            a, b = row['a'], row['b']
            ratings[a], ratings[b] = elo(ratings.get(a, 0.), ratings.get(b, 0.),
                                       0 if row['score_a'] > row['score_b'] else 1,
                                       float(store.setting('k')))
    lines = []
    for i, (a, b, sa, sb) in enumerate(games, 1):
        na, nb = html.escape(store.name(a)), html.escape(store.name(b))
        if sa > sb:
            na = f'<u>{na}</u>'
        else:
            nb = f'<u>{nb}</u>'
        change_a = change_b = ''
        da = db = 0.
        if photo['status'] == 'draft':
            before_a, before_b = ratings.get(a, 0.), ratings.get(b, 0.)
            ratings[a], ratings[b] = elo(before_a, before_b, 0 if sa > sb else 1,
                                       float(store.setting('k')))
            da, db = ratings[a] - before_a, ratings[b] - before_b
            change_a, change_b = f' {da:+.0f}', f' {db:+.0f}'
        elif i - 1 in recorded and recorded[i - 1]['active']:
            row = recorded[i - 1]
            da = row['rating_a_after'] - row['rating_a_before']
            db = row['rating_b_after'] - row['rating_b_before']
            change_a, change_b = f' {da:+.0f}', f' {db:+.0f}'
        if totals is not None:
            totals[a] = totals.get(a, 0.) + da
            totals[b] = totals.get(b, 0.) + db
        if budget:
            # A single Elo change is bounded by K. Reserve the same width for
            # every state, even if ratings change while the photo is reviewed.
            width = max(len(f'{float(store.setting("k")):+.0f}'), len('-0'))
            change_a = change_b = ' ' + '0' * width
        if not include_elo:
            change_a = change_b = ''
        lines.append(f'{i}. {na}{change_a} — {nb}{change_b} {sa}:{sb}')
    return lines


def draft(store, pid):
    lines = game_lines(store, pid)
    footer, keyboard = draft_footer(store, pid)
    return '\n'.join(lines + ['\n' + footer]), keyboard


def draft_pages(store, pid):
    if store.photo(pid)['status'] == 'cancelled':
        text, keyboard = draft_footer(store, pid)
        return [text], keyboard
    # Boundaries depend on names/scores and maximum delta width, never on votes
    # or the current rating. Never split a game line or its HTML tags.
    lines = game_lines(store, pid)
    footer, keyboard = draft_footer(store, pid)
    limit = min(3500, max(1000, 3900 - len(footer) - 100))
    pages, current, size = [], [], 0
    for line, reserve in zip(lines, game_lines(store, pid, budget=True)):
        if current and size + len(reserve) + 1 > limit:
            pages.append('\n'.join(current))
            current, size = [], 0
        current.append(line)
        size += len(reserve) + 1
    pages.append('\n'.join(current))
    footer, keyboard = draft_footer(store, pid)
    pages[-1] = (pages[-1] + '\n\n' + footer).lstrip('\n')
    return pages, keyboard


def queue_draft(store, pid, key):
    pages, keyboard = draft_pages(store, pid)
    photo = store.photo(pid)
    for i, page in enumerate(pages):
        payload = {'chat_id': photo['chat_id'], 'text': page, 'parse_mode': 'HTML',
                   '_draft_id': pid, '_draft_revision': photo['revision'], '_draft_page': i}
        if i == len(pages) - 1:
            payload.update(reply_markup=keyboard)
        store.send(f'{key}:{i}', 'sendMessage', payload)


def card_update(store, card):
    photo = store.photo(card['photo_id'])
    if photo['status'] == 'cancelled':
        text, keyboard = draft_footer(store, card['photo_id'])
    elif photo['revision'] != card['revision']:
        text, keyboard = 'Список обновлён. Посмотри последний ответ бота.', stats_button(store)
    else:
        pages, keyboard = draft_pages(store, card['photo_id'])
        if card['kind'] == 'text':
            # Cards sent before Elo support only registered their last page.
            # Preserve their original boundaries; new cards track every page.
            lines = game_lines(store, card['photo_id'], include_elo=False)
            pages = split_message('\n'.join(lines), limit=3700) if lines else ['']
            footer, keyboard = draft_footer(store, card['photo_id'])
            pages[-1] = (pages[-1] + '\n\n' + footer).lstrip('\n')
        index = int(card['kind'].split(':')[1]) if card['kind'].startswith('text:') else len(pages) - 1
        if index >= len(pages):
            text, keyboard = 'Список обновлён.', {'inline_keyboard': []}
        else:
            text = pages[index]
            if index != len(pages) - 1:
                keyboard = {'inline_keyboard': []}
    text = split_message(text)[-1]
    return 'editMessageText', {
        'chat_id': card['chat_id'], 'message_id': card['message_id'], 'text': text,
        'parse_mode': 'HTML', 'reply_markup': keyboard}


def matrix_values(store, window):
    ids = []
    for initial, _ in ROSTER:
        row = store.db.execute('SELECT player_id FROM aliases WHERE alias=?', (initial.casefold(),)).fetchone()
        ids.append(row[0] if row else None)
    index = {pid: i for i, pid in enumerate(ids) if pid is not None}
    wins = [[0] * 4 for _ in range(4)]
    balance = [0] * 4
    games = store.recent_games(window)
    for game in games:
        if game['a'] not in index or game['b'] not in index:
            continue
        winner, loser = (game['a'], game['b']) if game['score_a'] > game['score_b'] else (game['b'], game['a'])
        w, l = index[winner], index[loser]
        wins[w][l] += 1
        balance[w] += 1
        if not balance_reached(game['score_a'], game['score_b']):
            balance[l] -= 1
    ratings = []
    for i, pid in enumerate(ids):
        wins[i][i] = balance[i]
        row = store.db.execute('SELECT rating FROM ratings WHERE player_id=?', (pid,)).fetchone()
        ratings.append(row[0] if row else 0.)
    return wins, ratings, len(games)


def statistics(store, window=1000):
    values, ratings, count = matrix_values(store, window)
    names = [name for _, name in ROSTER]
    cells = [[''] + names] + [[name] + [str(n) for n in row] for name, row in zip(names, values)]
    widths = [max(len(row[col]) for row in cells) for col in range(5)]
    table = '\n'.join(' '.join(cell.ljust(widths[i]) if i == 0 else cell.rjust(widths[i])
                              for i, cell in enumerate(row)).rstrip() for row in cells)
    text = f'Последние {window} партий · учтено {count}\n<pre>{html.escape(table)}</pre>'
    text += '\nСтрока — победитель, столбец — проигравший. Диагональ — баланс игрока: победы минус поражения; поражения в партиях с балансом (например, 12:10 или 22:20) не вычитаются.'
    from .elo_graph import game_history, elo_averages
    averages = elo_averages(game_history(store, ROSTER), len(ROSTER))
    text += '\n\nElo · вся история · старт 0\n' + '\n'.join(
        f'{name}: {rating:.0f} · средний Elo: {average:.0f}'
        for name, rating, average in zip(names, ratings, averages))
    text += ('\nСредний Elo — среднее рейтингов после каждой общей партии за всю историю; '
             'начальная нулевая точка не учитывается. Округлено до целого.')
    return text, None


def elo_chase(store):
    if store.setting('configured') != 'true':
        raise ValueError('Модель рейтинга ещё не настроена')
    ratings = []
    for alias in ('И', 'М'):
        pid = store.player(alias)
        row = store.db.execute('SELECT rating FROM ratings WHERE player_id=?', (pid,)).fetchone()
        ratings.append(row[0] if row else 0.)
    ilya, max_rating = ratings
    wins = 0
    k = float(store.setting('k'))
    while ilya <= max_rating:
        ilya, max_rating = elo(ilya, max_rating, 0, k)
        wins += 1
    if wins == 0:
        return 'Илья уже выше Макса в Elo: дополнительных побед для обгона нужно 0.', None
    return (f'Илье нужно побед подряд над Максом: {wins}, чтобы строго обогнать его в Elo.\n'
            f'Текущий Elo: Илья {ratings[0]:.2f}, Макс {ratings[1]:.2f}.\n'
            f'После этих побед: Илья {ilya:.2f}, Макс {max_rating:.2f}.\n'
            'Расчёт предполагает, что между победами других партий не будет.', None)


def split_message(text, limit=3900):
    parts, lines = [], []
    for line in text.splitlines():
        if len(line) > limit:
            raise ValueError('Слишком длинная строка результата')
        if lines and len('\n'.join(lines + [line])) > limit:
            parts.append('\n'.join(lines))
            lines = []
        lines.append(line)
    if lines:
        parts.append('\n'.join(lines))
    return parts or ['Завершённых партий на фото не нашёл.']


class Bot:
    def __init__(self, store, telegram, recognize, allowed_chat, *, spreadsheet_id=None):
        self.store, self.telegram, self.recognize, self.allowed_chat = store, telegram, recognize, allowed_chat
        self.spreadsheet_id = spreadsheet_id

    def handle(self, job):
        update = json.loads(job['payload'])
        if chat_of(update) != self.allowed_chat:
            with self.store.transaction():
                self.store.db.execute("UPDATE jobs SET status='done' WHERE id=?", (job['id'],))
            return
        callback = update.get('callback_query')
        cloud_ack = update.get('_cloud_callback_acknowledged', False)
        message = callback.get('message', {}) if callback else update.get('message', {})
        actor = (callback or message).get('from', {}).get('id', 0)
        text = message.get('text', '') if not callback else ''
        command = text.split(maxsplit=1)[0].split('@')[0].lower() if text.startswith('/') else ''
        if re.fullmatch(r'(?:посчитать\s+)?стат[ау](?:\s+\d+)?', text.strip(), re.I):
            command = '/stat'
            numbers = re.findall(r'\d+', text)
            text = '/stat' + (' ' + numbers[0] if numbers else '')
        if text.strip().casefold() == 'подтвердить':
            command, text = '/confirm', '/confirm'
        # Resolve membership using trusted Telegram API, never message claims.
        stats_callback = callback and callback.get('data', '').startswith('stats:')
        needs_member = (callback and callback.get('data', '').startswith('confirm:')) or command == '/confirm'
        member = (not (callback or message).get('from', {}).get('is_bot', False)
                  and self.telegram.member(self.allowed_chat, actor)) if needs_member else False
        image = None
        raw = None
        if message.get('photo') and not callback:
            photo = max(message['photo'], key=lambda p: p.get('file_size', p['width'] * p['height']))
            old = self.store.db.execute('SELECT * FROM photos WHERE chat_id=? AND file_unique_id=?',
                (self.allowed_chat, photo['file_unique_id'])).fetchone()
            refresh = old and old['status'] == 'draft' and json.loads(old['raw']).get('_parser_version', 0) < PARSER_VERSION
            if not old or refresh:
                image = self.telegram.download(photo['file_id'])
                digest, pixel_digest = fingerprints(image)
                by_hash = self.store.db.execute('SELECT * FROM photos WHERE chat_id=? AND (sha256=? OR pixel_sha256=?)',
                    (self.allowed_chat, digest, pixel_digest)).fetchone()
                old = old or by_hash
                refresh = old and old['status'] == 'draft' and json.loads(old['raw']).get('_parser_version', 0) < PARSER_VERSION
                if not old or refresh:
                    raw = self.recognize(image)
                    raw['_parser_version'] = PARSER_VERSION
        with self.store.transaction():
            try:
                keyboard = None
                if stats_callback:
                    window = callback['data'].split(':')[-1]
                    response, keyboard = statistics(self.store, parse_window(window))
                    if not cloud_ack:
                        self.store.send(f"callback:{job['id']}", 'answerCallbackQuery', {'callback_query_id': callback['id']})
                elif callback:
                    match = re.fullmatch(r'confirm:(\d+):(\d+)', callback.get('data', ''))
                    if not match:
                        raise ValueError('Неизвестная кнопка')
                    pid, revision = int(match[1]), int(match[2])
                    self.store.confirm(pid, revision, actor, member)
                    if message.get('message_id'):
                        self.store.register_card(pid, revision, self.allowed_chat, message['message_id'], 'text')
                    self.store.update_cards(pid, f"vote:{job['id']}")
                    status, _ = draft_footer(self.store, pid)
                    if not cloud_ack:
                        self.store.send(f"callback:{job['id']}", 'answerCallbackQuery',
                                        {'callback_query_id': callback['id'], 'text': status.splitlines()[0]})
                    response = None
                elif message.get('photo'):
                    if old:
                        pid, new = old[0], False
                        if raw is not None:
                            self.store.replace_recognition(pid, raw)
                    else:
                        pid, new = self.store.put_photo(self.allowed_chat, message['message_id'], photo['file_unique_id'], digest,
                                                       message['date'], actor, raw, pixel_digest)
                    self.store.update_cards(pid, f"refresh:{job['id']}")
                    queue_draft(self.store, pid, f"reply:{job['id']}")
                    self.queue_graphs(f"photo:{job['id']}", pid)
                    response = None
                else:
                    response, keyboard = self.command(command, text, actor, member, f"command:{job['id']}")
            except (ValueError, IndexError) as error:
                response, keyboard = str(error), None
                if callback:
                    if not cloud_ack:
                        self.store.send(f"callback:{job['id']}", 'answerCallbackQuery', {'callback_query_id': callback['id'], 'text': response[:190], 'show_alert': True})
                        response = None
            # Save mutation + outbox + completion atomically. Telegram retries cannot repeat a mutation.
            parts = split_message(response) if response is not None else []
            for i, part in enumerate(parts):
                payload = {'chat_id': self.allowed_chat, 'text': part}
                if stats_callback or command == '/stat':
                    payload['parse_mode'] = 'HTML'
                if i == len(parts) - 1 and keyboard:
                    payload['reply_markup'] = keyboard
                key = f"reply:{job['id']}" + (f':{i}' if i else '')
                self.store.send(key, 'sendMessage', payload)
            self.store.db.execute("UPDATE jobs SET status='done',last_error=NULL WHERE id=?", (job['id'],))

    def queue_graphs(self, key, photo_id=None):
        import base64
        from .elo_graph import daily_history, game_history, render_graph, session_history

        photo = self.store.photo(photo_id) if photo_id is not None else None
        preview = photo is not None and photo['status'] == 'draft'
        if photo is not None and photo['status'] == 'cancelled':
            return False
        if preview and not json.loads(photo['proposal']):
            return False
        # Include the draft only while calculating the graphs; confirmation remains
        # the sole way to persist games and change ratings.
        self.store.db.execute('SAVEPOINT graph_preview')
        try:
            if preview:
                for ordinal, (a, b, sa, sb) in enumerate(json.loads(photo['proposal'])):
                    self.store.db.execute(
                        'INSERT INTO games(photo_id,ordinal,occurred_at,a,b,score_a,score_b) VALUES (?,?,?,?,?,?,?)',
                        (photo_id, ordinal, photo['occurred_at'], a, b, sa, sb))
            history = daily_history(self.store, ROSTER)
            if not history:
                return False
            recent, players, is_today = session_history(self.store, ROSTER)
            images = [
                render_graph(history),
                render_graph(game_history(self.store, ROSTER), by_game=True),
                render_graph(recent, by_game=True, players=players, all_points=True,
                             title='Elo / today' if is_today else 'Elo / last photo'),
            ]
        finally:
            self.store.db.execute('ROLLBACK TO graph_preview')
            self.store.db.execute('RELEASE graph_preview')
        media = [{'type': 'photo', 'photo_base64': base64.b64encode(image).decode()}
                 for image in images]
        if preview:
            media[0]['caption'] = 'Предварительные графики: партии с фото ещё не подтверждены.'
        self.store.send(key + ':graph', 'sendMediaGroup', {
            'chat_id': self.allowed_chat, 'media': media,
        })
        return True

    def command(self, command, text, actor, member, key='command'):
        if command in OWNER_COMMANDS:
            return enqueue_operation(self.store, command, text, actor, self.allowed_chat, key)
        args = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ''
        if command in ('/spreadsheet', '/spredsheet'):
            if not self.spreadsheet_id:
                return 'Таблица истории пока не подключена.', None
            return 'Все партии, счёт и изменения Elo:\nhttps://docs.google.com/spreadsheets/d/' + self.spreadsheet_id + '/edit', None
        if command == '/stat':
            return statistics(self.store, parse_window(args, int(self.store.setting('stats_window'))))
        if command in ('/elo_graph', '/graph'):
            if args:
                raise ValueError('Используй /elo_graph без аргументов')
            if not self.queue_graphs(key):
                return 'Пока нет подтверждённых партий для графика Эло.', None
            return None, None
        if command == '/elo_chase':
            return elo_chase(self.store)
        if command == '/confirm':
            if args:
                pid, revision = map(int, args.split())
            else:
                photo = self.store.db.execute("SELECT * FROM photos WHERE status='draft' AND chat_id=? ORDER BY id DESC LIMIT 1", (self.allowed_chat,)).fetchone()
                if photo is None:
                    raise ValueError('Нет неподтверждённых партий.')
                pid, revision = photo['id'], photo['revision']
            self.store.confirm(pid, revision, actor, member)
            self.store.update_cards(pid, key)
            return draft_footer(self.store, pid)
        return HELP, None

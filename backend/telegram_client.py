import os
import requests

from constants import CLIENT_PROFILE_FIELDS
from formatters import extract_json_object, format_routine_for_telegram, strip_markdown_for_telegram

TELEGRAM_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
SESSION_TOKENS: dict = {}
DEFAULT_TOKENS = 1024
TELEGRAM_MAX_LENGTH = 4096

TELEGRAM_BOT_COMMANDS = [
    {'command': 'menu', 'description': 'Open coaching action menu'},
    {'command': 'clients', 'description': 'List all clients'},
    {'command': 'select', 'description': 'Set active client by ID'},
    {'command': 'client_profile', 'description': 'Show active client profile'},
    {'command': 'client_brain', 'description': 'Summarize client state and risks'},
    {'command': 'log', 'description': 'Log completed session notes'},
    {'command': 'today_session', 'description': "Plan today's session (session not yet done)"},
    {'command': 'next_session', 'description': 'Plan next workout from memory'},
    {'command': 'review', 'description': 'Review week or month progress'},
    {'command': 'routine', 'description': 'Generate a training program'},
    {'command': 'active_routine', 'description': 'View or set active routine'},
    {'command': 'memory', 'description': 'Show planning memory'},
    {'command': 'progress', 'description': 'View workout logs and notes'},
    {'command': 'adjust', 'description': 'Adjust current plan intelligently'},
    {'command': 'track', 'description': 'Log workout data'},
    {'command': 'miss', 'description': 'Log a cancelled session with a reason (weather, illness, etc.)'},
    {'command': 'help', 'description': 'Show commands'},
]

EDIT_FIELD_MAP = CLIENT_PROFILE_FIELDS


def send_telegram_message(chat_id: int, text: str, reply_markup: dict = None):
    url = f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage'
    if any(marker in str(text) for marker in ('```json', '"weekly_schedule"', '"sessions"', '"program_name"', '"program_title"')):
        parsed = extract_json_object(text)
        if parsed:
            text = format_routine_for_telegram(text)
    text = strip_markdown_for_telegram(text)
    chunks = [text[i:i + TELEGRAM_MAX_LENGTH] for i in range(0, len(text), TELEGRAM_MAX_LENGTH)]
    for index, chunk in enumerate(chunks):
        payload = {'chat_id': chat_id, 'text': chunk}
        if reply_markup and index == len(chunks) - 1:
            payload['reply_markup'] = reply_markup
        try:
            requests.post(url, json=payload, timeout=10)
        except Exception as e:
            print(f"Telegram error: {e}")


def sync_telegram_commands() -> bool:
    if not TELEGRAM_TOKEN:
        return False
    url = f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/setMyCommands'
    try:
        response = requests.post(url, json={'commands': TELEGRAM_BOT_COMMANDS}, timeout=10)
        return response.ok
    except Exception as e:
        print(f"Telegram command sync error: {e}")
        return False


def answer_callback_query(callback_id: str, text: str = ""):
    url = f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery'
    try:
        requests.post(url, json={'callback_query_id': callback_id, 'text': text}, timeout=10)
    except Exception as e:
        print(f"Telegram callback error: {e}")


def inline_keyboard(rows: list) -> dict:
    return {'inline_keyboard': rows}


def button(label: str, callback_data: str) -> dict:
    return {'text': label, 'callback_data': callback_data}


def main_menu_markup() -> dict:
    return inline_keyboard([
        [button('Clients', 'cmd:clients'), button('Profile', 'cmd:client_profile')],
        [button('Log Session', 'cmd:session_help'), button('Next Session', 'cmd:next_session')],
        [button('Generate Routine', 'cmd:routine'), button('Active Routine', 'cmd:active_routine')],
        [button('Client Brain', 'cmd:client_brain'), button('Review Week', 'cmd:review_week')],
        [button('Adjust Plan', 'cmd:adjust_help'), button('Memory', 'cmd:memory')],
        [button('Help', 'cmd:help')],
    ])


def active_client_menu_markup() -> dict:
    return inline_keyboard([
        [button("Today's Session", 'cmd:today_session'), button('Next Session', 'cmd:next_session')],
        [button('Client Brain', 'cmd:client_brain'), button('Memory', 'cmd:memory')],
        [button('Generate Routine', 'cmd:routine'), button('Active Routine', 'cmd:active_routine')],
        [button('Log Session', 'cmd:session_help'), button('Review Week', 'cmd:review_week')],
        [button('Clients', 'cmd:clients'), button('Help', 'cmd:help')],
    ])


def clients_markup(clients: list) -> dict:
    rows = []
    for client in clients[:20]:
        rows.append([button(f"{client.get('id')}: {client.get('name')}", f"select:{client.get('id')}")])
    rows.append([button('Menu', 'cmd:menu')])
    return inline_keyboard(rows)


def active_routine_markup() -> dict:
    return inline_keyboard([
        [button('Set Latest Active', 'cmd:active_latest'), button('Clear Active', 'cmd:active_clear')],
        [button('Generate Routine', 'cmd:routine'), button('Next Session', 'cmd:next_session')],
        [button('Menu', 'cmd:menu')],
    ])


def callback_to_text(data: str) -> str:
    mapping = {
        'cmd:menu': '/menu',
        'cmd:help': '/help',
        'cmd:clients': '/clients',
        'cmd:client_profile': '/client_profile',
        'cmd:client_brain': '/client_brain',
        'cmd:memory': '/memory',
        'cmd:today_session': '/today_session',
        'cmd:next_session': '/next_session',
        'cmd:review_week': '/review week',
        'cmd:review_month': '/review month',
        'cmd:routine': '/routine 4 weeks',
        'cmd:active_routine': '/active_routine',
        'cmd:active_latest': '/active_routine latest',
        'cmd:active_clear': '/active_routine clear',
        'cmd:session_help': '/session',
        'cmd:adjust_help': '/adjust',
    }
    if data.startswith('select:'):
        return f"/select {data.split(':', 1)[1]}"
    return mapping.get(data, '/menu')

import re
from datetime import datetime

from constants import WEEKDAY_NAMES


def shorten_text(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


def clean_note_for_display(notes: str) -> str:
    text = (notes or '').strip()
    text = re.sub(r'^/log\s+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^/track\s+', '', text, flags=re.IGNORECASE)
    return text


def split_log_entries(text: str) -> list:
    body = (text or '').strip()
    if body.lower().startswith('/log'):
        body = body[4:].strip()
    parts = re.split(r'(?:^|\n)\s*/log\s+', body, flags=re.IGNORECASE)
    return [part.strip() for part in parts if part and part.strip()]


def is_model_error_text(text: str) -> bool:
    lowered = str(text or '').lower()
    error_markers = (
        '[openrouter error]',
        '[error with openrouter]',
        'key limit exceeded',
        'error:',
        'code: 403',
        'api key',
    )
    return any(marker in lowered for marker in error_markers)


def sanitize_error_text(text: str) -> str:
    text = re.sub(r'https?://\S+', '[url redacted]', str(text or ''))
    text = re.sub(r'\b[A-Fa-f0-9]{32,}\b', '[key redacted]', text)
    return text[:400].strip()


def is_valid_saved_routine(routine: dict) -> bool:
    formatted = routine.get('formatted') or ''
    if is_model_error_text(formatted):
        return False
    return len(formatted.strip()) >= 200


def normalize_exercise_name(value: str) -> str:
    value = re.sub(r'^\d+[\).\s-]*', '', str(value or '')).strip()
    value = re.sub(r'\bfeedback\b', '', value, flags=re.IGNORECASE)
    value = re.sub(r'\s+', ' ', value)
    return value.strip(' :-')


def is_probable_exercise_name(name: str) -> bool:
    clean = normalize_exercise_name(name)
    lower = clean.lower()
    if len(clean) < 4:
        return False
    blocked = (
        'date', 'week', 'warm', 'warm-up', 'warm up', 'main work', 'notes',
        'session log', 'ann', 'ann-marie', 'ann marie', 'jeffery', 'jeffery manieson',
        'client', 'main', 'work'
    )
    if lower in blocked or any(token in lower for token in ('session log', 'date:', 'warm-up')):
        return False
    return bool(re.search(
        r'\b(squat|deadlift|rdl|press|row|pull|pulldown|push|lunge|bridge|swing|clean|snatch|windmill|hinge|carry|pallof|halo|slingshot|curl|dip|plank|bug|walk|extension|kickback|thruster|calf|bike|stretch|incline|goblet|turkish|getup|get-up|step|raise|fly|flye|crunch|sit-up|situp|chop|rotation|twist|farmer|sled|band|cable|box|jump|hop|sprint|run|jog|slam|throw|toss|press)\b',
        lower,
    ))


def normalize_match_token(value: str) -> str:
    return re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).strip()


def exercise_name_matches(planned_name: str, completed_name: str) -> bool:
    planned = normalize_match_token(planned_name)
    completed = normalize_match_token(completed_name)
    if not planned or not completed:
        return False
    if planned in completed or completed in planned:
        return True
    planned_terms = {term for term in planned.split() if len(term) >= 4}
    completed_terms = {term for term in completed.split() if len(term) >= 4}
    if not planned_terms or not completed_terms:
        return False
    overlap = planned_terms.intersection(completed_terms)
    return len(overlap) >= min(2, len(planned_terms), len(completed_terms))


def humanize_key(key: str) -> str:
    return str(key).replace("_", " ").replace("-", " ").strip().title()


def normalize_incoming_text(text: str) -> str:
    text = (text or '').strip()
    if not text.startswith('/'):
        return text

    select_client_match = re.match(r'^/select\s+client\s+(\d+)\s*$', text, flags=re.IGNORECASE)
    if select_client_match:
        return f"/select {select_client_match.group(1)}"

    select_joined_match = re.match(r'^/select(\d+)\s*$', text, flags=re.IGNORECASE)
    if select_joined_match:
        return f"/select {select_joined_match.group(1)}"

    parts = text.split(' ', 1)
    command = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ''
    return f"{command} {rest}".strip()


def current_runtime_context() -> str:
    today = datetime.now().date()
    weekday = WEEKDAY_NAMES[today.weekday()]
    return (
        "\n\n--- RUNTIME CONTEXT ---"
        f"\nToday's date: {today.isoformat()} ({weekday})"
        "\nCRITICAL: Today's session has NOT yet occurred unless a feedback/session log dated today already exists OR the user explicitly says it happened."
        "\nDo NOT mark today's scheduled session as missed. If today is a training day and no log exists yet, plan FOR today's session."
        "\nWhen calculating training duration, use today's date above and the actual dates in logs."
        "\nIf the user asks about the latest or most recent session, prioritize the newest dated feedback/session log."
        "\nFor Telegram, answer with a direct coaching conclusion first, then concise evidence and next action."
    )

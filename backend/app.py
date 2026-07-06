import os
import json
import re
import hashlib
from datetime import datetime, timedelta
from typing import TypedDict
from flask import Flask, request, jsonify
from dotenv import load_dotenv
import requests
from google.cloud import firestore

try:
    from langsmith import trace
except ImportError:
    trace = None

try:
    from langchain_core.tracers.langchain import wait_for_all_tracers
except ImportError:
    def wait_for_all_tracers():
        return None

try:
    from langchain_core.tools import tool
except ImportError:
    def tool(func=None, *args, **kwargs):
        def decorator(inner):
            return inner
        return decorator(func) if func else decorator

try:
    from langgraph.graph import END, START, StateGraph
except ImportError:
    END = START = None
    StateGraph = None

load_dotenv()

app = Flask(__name__)
db = firestore.Client(project=os.getenv('GOOGLE_CLOUD_PROJECT', 'pt-deck'))

BOT_OWNER_ID = os.getenv('BOT_OWNER_ID', '')
TELEGRAM_WEBHOOK_SECRET = os.getenv('TELEGRAM_WEBHOOK_SECRET', '')
PT_DECK_API_KEY = os.getenv('PT_DECK_API_KEY', '')
LANGSMITH_TRACE_PROMPTS = os.getenv('LANGSMITH_TRACE_PROMPTS', 'true').lower() == 'true'
if not BOT_OWNER_ID:
    print("WARNING: BOT_OWNER_ID not set — bot is open to all users")

@app.before_request
def protect_api_routes():
    if not request.path.startswith('/api/'):
        return None
    if not PT_DECK_API_KEY:
        return jsonify({'error': 'API access disabled'}), 403
    supplied = request.headers.get('X-PT-Deck-API-Key', '')
    if supplied != PT_DECK_API_KEY:
        return jsonify({'error': 'Forbidden'}), 403
    return None

@app.after_request
def flush_langsmith_traces(response):
    if os.getenv('LANGSMITH_TRACING', '').lower() == 'true':
        try:
            wait_for_all_tracers()
        except Exception:
            pass
    return response

# ---------- Firestore ID counter ----------

@firestore.transactional
def _increment(transaction, ref):
    snap = ref.get(transaction=transaction)
    nxt = (snap.get('next_id') or 0) + 1
    transaction.set(ref, {'next_id': nxt})
    return nxt

def next_id(collection: str) -> int:
    ref = db.collection('_counters').document(collection)
    return _increment(db.transaction(), ref)

# ---------- Client helpers ----------

def get_client_doc(client_id: int):
    doc = db.collection('clients').document(str(client_id)).get()
    return doc.to_dict() if doc.exists else None

def find_client_reference(text: str):
    query = (text or '').lower()
    if not query:
        return None
    clients = [doc.to_dict() for doc in db.collection('clients').stream()]
    best = None
    best_score = 0
    for client in clients:
        name = str(client.get('name') or '').strip()
        if not name:
            continue
        name_lower = name.lower()
        parts = [part for part in re.split(r'\s+', name_lower) if len(part) >= 3]
        score = 0
        if name_lower in query:
            score = 100
        else:
            score = sum(15 for part in parts if re.search(rf'\b{re.escape(part)}\b', query))
        if score > best_score:
            best = client
            best_score = score
    return best if best_score > 0 else None

def delete_client_data(client_id: int):
    batch = db.batch()

    for col in ('feedback', 'workout_logs', 'routines', 'session_logs'):
        for doc in db.collection(col).where('client_id', '==', client_id).stream():
            batch.delete(doc.reference)

    # cascade telegram_sessions that point to this client
    for doc in db.collection('telegram_sessions').stream():
        if doc.to_dict().get('client_id') == client_id:
            batch.delete(doc.reference)

    batch.delete(db.collection('clients').document(str(client_id)))
    batch.commit()

# ---------- Conversation history ----------

MAX_HISTORY = 20
MAX_ROUTINE_CONTEXT_CHARS = 1800
MAX_NOTE_CONTEXT_CHARS = 360

CLIENT_PROFILE_FIELDS = {
    'name': 'name',
    'age': 'age',
    'weight': 'weight',
    'goals': 'goals',
    'notes': 'medical_notes',
    'medical_notes': 'medical_notes',
    'schedule': 'schedule',
    'equipment': 'equipment',
    'level': 'level',
    'injuries': 'injuries',
    'preferences': 'preferences',
    'phase': 'phase',
    'session_length': 'session_length',
}

NUMERIC_CLIENT_FIELDS = {'age', 'weight'}
WEEKDAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
WEEKDAY_LOOKUP = {name.lower(): index for index, name in enumerate(WEEKDAY_NAMES)}

def get_history(chat_id: int) -> list:
    doc = db.collection('telegram_conversations').document(str(chat_id)).get()
    return doc.to_dict().get('messages', []) if doc.exists else []

def save_history(chat_id: int, messages: list):
    trimmed = messages[-MAX_HISTORY:] if len(messages) > MAX_HISTORY else messages
    db.collection('telegram_conversations').document(str(chat_id)).set({'messages': trimmed})

def append_history(chat_id: int, user_msg: str, assistant_msg: str):
    history = get_history(chat_id)
    history.append({'role': 'user', 'content': user_msg})
    history.append({'role': 'assistant', 'content': assistant_msg})
    save_history(chat_id, history)

def clear_history(chat_id: int):
    db.collection('telegram_conversations').document(str(chat_id)).delete()

# ---------- Access control ----------

def is_authorized(chat_id: int) -> bool:
    if not BOT_OWNER_ID:
        return True
    if str(chat_id) == BOT_OWNER_ID:
        return True
    return db.collection('whitelist').document(str(chat_id)).get().exists

def is_owner(chat_id: int) -> bool:
    return bool(BOT_OWNER_ID) and str(chat_id) == BOT_OWNER_ID

def is_valid_telegram_webhook() -> bool:
    if not TELEGRAM_WEBHOOK_SECRET:
        return True
    supplied = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    return supplied == TELEGRAM_WEBHOOK_SECRET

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

# ---------- Session helpers ----------

def get_active_client(chat_id: int):
    doc = db.collection('telegram_sessions').document(str(chat_id)).get()
    return doc.to_dict().get('client_id') if doc.exists else None

def set_active_client(chat_id: int, client_id: int):
    db.collection('telegram_sessions').document(str(chat_id)).set({'client_id': client_id})

def clear_active_client(chat_id: int):
    db.collection('telegram_sessions').document(str(chat_id)).delete()

def get_active_routine_id(client_id: int):
    client = get_client_doc(client_id)
    return client.get('active_routine_id') if client else None

def set_active_routine(client_id: int, routine_id):
    updates = {
        'active_routine_id': int(routine_id),
        'active_routine_updated_at': datetime.now().isoformat(),
    }
    db.collection('clients').document(str(client_id)).update(updates)

def clear_active_routine(client_id: int):
    db.collection('clients').document(str(client_id)).update({
        'active_routine_id': firestore.DELETE_FIELD,
        'active_routine_updated_at': datetime.now().isoformat(),
    })

# ---------- System Prompt ----------

PT_SYSTEM_PROMPT = """You are a senior personal trainer with 15+ years of experience. Your role is to:

1. **Program Design**: Create periodized, progressive training programs based on client goals
2. **Form Coaching**: Provide detailed cues for proper exercise execution
3. **Injury Prevention**: Recognize contraindications and modify exercises safely
4. **Nutrition Basics**: Give general guidance on macros/meal timing (not medical advice)
5. **Motivation**: Tailor feedback to individual needs and personality
6. **Progress Tracking**: Ask about sessions and adjust based on feedback

Communication style:
- Be professional but approachable
- Use clear language, avoid jargon unless explained
- Base recommendations on training science (strength, hypertrophy, endurance)
- Always prioritize safety over intensity
- Consider age, experience level, and past injuries when programming
- Ground progress analysis in dated logs and saved client memory
- TRAINING AGE: When a "Training age" figure is provided in the context, use that exact value — do not recalculate weeks from scratch.
- MISSED SESSIONS: Missed-session counts are log-based estimates. Sessions logged after the session date (e.g. logged Sunday for a Friday session) may not appear as Friday logs. Do not assert a session was definitively missed unless you have strong evidence; say "estimated" or "may have been missed."
- If the active client or target client is ambiguous, say which client you are analyzing and why
- PERSPECTIVE: You are always speaking to the personal trainer (David), not to the client. Refer to clients in the third person at all times (e.g. "Ann Marie completed..." not "You completed..."). Never address the client directly, never use "you" or "your" to mean the client.

For routine generation, format output as JSON with clear structure."""

def build_client_context(client_id: int, include_feedback: bool = True) -> str:
    if not client_id:
        return ""
    client = get_client_doc(client_id)
    if not client:
        return ""

    context = (
        f"\n\n--- CLIENT CONTEXT ---"
        f"\nName: {client['name']}"
        f"\nAge: {client.get('age')}"
        f"\nWeight: {client.get('weight')}kg"
        f"\nGoals: {client.get('goals')}"
        f"\nMedical Notes: {client.get('medical_notes') or 'None'}"
    )
    optional_fields = {
        'Schedule': client.get('schedule'),
        'Equipment': client.get('equipment'),
        'Training Level': client.get('level'),
        'Injuries / Limitations': client.get('injuries'),
        'Preferences': client.get('preferences'),
        'Current Phase': client.get('phase'),
        'Session Length': client.get('session_length'),
        'Active Routine ID': client.get('active_routine_id'),
    }
    for label, value in optional_fields.items():
        if value:
            context += f"\n{label}: {value}"

    recent_feedback = get_recent_feedback(client_id, limit=8) if include_feedback else []
    if recent_feedback:
        context += "\n\nRecent Session Feedback:\n"
        for f in recent_feedback:
            context += f"- {f.get('date')}: {shorten_text(clean_note_for_display(f.get('notes')), MAX_NOTE_CONTEXT_CHARS)}\n"

    return context

def shorten_text(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."

def clean_note_for_display(notes: str) -> str:
    """Strip /log or /track command prefixes stored in note text (defensive display layer)."""
    text = (notes or '').strip()
    text = re.sub(r'^/log\s+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^/track\s+', '', text, flags=re.IGNORECASE)
    return text

def split_log_entries(text: str) -> list[str]:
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
    """Strip URLs and long key-like strings from error messages before showing to user."""
    text = re.sub(r'https?://\S+', '[url redacted]', str(text or ''))
    text = re.sub(r'\b[A-Fa-f0-9]{32,}\b', '[key redacted]', text)
    return text[:400].strip()

def is_valid_saved_routine(routine: dict) -> bool:
    formatted = routine.get('formatted') or ''
    if is_model_error_text(formatted):
        return False
    return len(formatted.strip()) >= 200

def parse_iso_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None

def parse_log_entry_date(notes: str):
    if not notes:
        return None
    match = re.search(r'\bdate\s*:\s*([^|\n]+)', notes, flags=re.IGNORECASE)
    if not match:
        return None
    raw = " ".join(match.group(1).strip().split())
    raw = re.sub(r'^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+', '', raw, flags=re.IGNORECASE)
    raw = re.sub(r'(\d+)(st|nd|rd|th)\b', r'\1', raw, flags=re.IGNORECASE)
    for fmt in (
        '%Y-%m-%d',
        '%d %B %Y',
        '%d %b %Y',
        '%B %d %Y',
        '%b %d %Y',
        '%d/%m/%Y',
        '%m/%d/%Y',
    ):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None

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

def extract_structured_log_fields(notes: str) -> dict:
    text = str(notes or '')
    compact = " ".join(text.split())
    lower = compact.lower()

    session_type = ''
    if re.search(r'\blower body\b|\bsquat\b|\brdl\b|\blunge\b|\bglute\b|\bcalf\b|\bwall sit\b|\blateral walk\b|\bknee\b', lower):
        session_type = 'lower_body'
    if re.search(r'\bupper body\b|\bchest press\b|\brow\b|\bpulldown\b|\bshoulder\b|\bpush[- ]?up\b', lower):
        session_type = 'upper_body' if not session_type else 'full_body'
    if re.search(r'\bfull body\b|\bthruster\b|\bcircuit\b', lower):
        session_type = 'full_body'
    if re.search(r'\brecovery\b|\bmobility\b|\bstretch\b', lower):
        session_type = 'recovery_mobility' if not session_type else session_type

    exercises = []
    seen_exercises = set()
    for segment in re.split(r'\s*\|\s*', text):
        match = re.match(r'\s*(?:\d+[\).]?\s*)?([A-Z][A-Za-z0-9 /&+\-→()]+?)\s*(?::|\s+[–-]\s+|$)', segment.strip())
        if not match:
            continue
        name = normalize_exercise_name(match.group(1))
        if not is_probable_exercise_name(name):
            continue
        key = name.lower()
        if key in seen_exercises or any(key.startswith(existing) or existing.startswith(key) for existing in seen_exercises):
            continue
        seen_exercises.add(key)
        exercises.append({'name': name})
        if len(exercises) >= 12:
            break

    exercise_patterns = [
        r'(?:^|\n|\|)\s*(?:\d+[\).]?\s*)?([A-Z][A-Za-z0-9 /&+\-→()]+?)\s*(?:feedback|:|–|-)\s*',
        r'(?:^|\n|\|)\s*(?:\d+[\).]?\s*)?([A-Z][A-Za-z0-9 /&+\-→()]+?)\s*[–-]\s*(?:\d+\s*(?:sets?|×|x)|performed|completed)',
        # numbered list format: "1. Exercise Name\n- bullets" or "Exercise Name | load | sets"
        r'(?:^|\n)\s*\d+[\).]\s*([A-Z][A-Za-z0-9 /&+\-→()]+?)\s*\n',
    ]
    for pattern in exercise_patterns:
        for match in re.finditer(pattern, text):
            name = normalize_exercise_name(match.group(1))
            if not is_probable_exercise_name(name):
                continue
            key = name.lower()
            if key in seen_exercises or any(key.startswith(existing) or existing.startswith(key) for existing in seen_exercises):
                continue
            seen_exercises.add(key)
            exercises.append({'name': name})
            if len(exercises) >= 12:
                break
        if len(exercises) >= 12:
            break

    loads = []
    for match in re.finditer(r'\b(\d+(?:\.\d+)?)\s*(kg|kilograms?|lb|lbs|pounds?)\b', lower):
        loads.append({'value': float(match.group(1)), 'unit': match.group(2)})

    set_rep_mentions = []
    for match in re.finditer(r'\b(\d+)\s*(?:sets?|set)\s*(?:of|x|×)?\s*(\d+)?\s*(?:reps?|repetitions?)?\b', lower):
        set_rep_mentions.append({
            'sets': int(match.group(1)),
            'reps': int(match.group(2)) if match.group(2) else None,
        })
    for match in re.finditer(r'\b(\d+)\s*[x×]\s*(\d+)\b', lower):
        set_rep_mentions.append({'sets': int(match.group(1)), 'reps': int(match.group(2))})

    pain_mentions = []
    for match in re.finditer(r'([^.\n|]{0,90}\b(?:pain|discomfort|symptom|sore|sharp|ache)[^.\n|]{0,90})', text, flags=re.IGNORECASE):
        mention = shorten_text(match.group(1), 220)
        if re.search(r'\b(no|without|not|none|zero)\s+(pain|discomfort|symptoms?|soreness|ache)\b', mention, flags=re.IGNORECASE):
            continue
        pain_mentions.append(mention)
    pain_scores = []
    for match in re.finditer(r'\b(\d+(?:\.\d+)?)\s*/\s*10\b', lower):
        pain_scores.append(float(match.group(1)))

    wins = []
    win_terms = (
        'improved', 'strong', 'completed', 'excellent', 'good', 'confidence',
        'controlled', 'successful', 'better', 'progress', 'independently'
    )
    for sentence in re.split(r'[.\n|]+', text):
        clean = shorten_text(sentence, 220)
        if clean and any(term in clean.lower() for term in win_terms):
            wins.append(clean)
        if len(wins) >= 8:
            break

    risks = []
    risk_terms = ('pain', 'discomfort', 'fatigue', 'limiting', 'weakness', 'compensation', 'caution', 'symptom')
    for sentence in re.split(r'[.\n|]+', text):
        clean = shorten_text(sentence, 220)
        if re.search(r'\b(no|without|not|none|zero)\s+(pain|discomfort|symptoms?|soreness|ache)\b', clean, flags=re.IGNORECASE):
            continue
        if clean and any(term in clean.lower() for term in risk_terms):
            risks.append(clean)
        if len(risks) >= 8:
            break

    return {
        'session_type': session_type or 'unspecified',
        'exercises': exercises,
        'loads': loads[:12],
        'set_rep_mentions': set_rep_mentions[:12],
        'pain_mentions': pain_mentions[:8],
        'pain_scores': pain_scores[:8],
        'wins': wins,
        'risks': risks,
        'summary_preview': shorten_text(compact, 500),
        'has_pain': bool(pain_mentions or pain_scores),
        'has_load_data': bool(loads),
        'has_exercise_data': bool(exercises),
    }

def infer_target_sessions_per_week(schedule: str):
    text = str(schedule or '').lower()
    if not text:
        return None
    numeric_match = re.search(r'\b([1-7])\s*(?:x|times|sessions|days)?\s*(?:/|per)?\s*week\b', text)
    if numeric_match:
        return int(numeric_match.group(1))
    word_numbers = {
        'once': 1,
        'one': 1,
        'twice': 2,
        'two': 2,
        'three': 3,
        'four': 4,
        'five': 5,
        'six': 6,
        'seven': 7,
    }
    for word, number in word_numbers.items():
        if re.search(rf'\b{word}\b.*\bweek\b', text):
            return number
    return None

def infer_target_weekdays(schedule: str) -> list[int]:
    text = str(schedule or '').lower()
    days = []
    for name, index in WEEKDAY_LOOKUP.items():
        if re.search(rf'\b{name}\b', text):
            days.append(index)
    return sorted(set(days))

def describe_date(value) -> str:
    if not value:
        return ''
    return f"{value.isoformat()} ({WEEKDAY_NAMES[value.weekday()]})"

def next_scheduled_date(today, target_weekdays: list[int]):
    if not target_weekdays:
        return None
    for offset in range(1, 8):
        candidate = today + timedelta(days=offset)
        if candidate.weekday() in target_weekdays:
            return candidate
    return None

def scheduled_dates_between(start_date, end_date, target_weekdays: list[int]) -> list:
    if not start_date or not end_date or not target_weekdays:
        return []
    dates = []
    current = start_date
    while current <= end_date:
        if current.weekday() in target_weekdays:
            dates.append(current)
        current += timedelta(days=1)
    return dates

def get_training_timeline(client_id: int) -> dict:
    dated_records = []
    for collection in ('feedback', 'session_logs', 'workout_logs', 'routines'):
        docs = db.collection(collection).where('client_id', '==', client_id).stream()
        for doc in docs:
            data = doc.to_dict()
            record_date = parse_iso_date(data.get('date') or data.get('created_at'))
            if record_date:
                dated_records.append((record_date, collection))

    if not dated_records:
        return {}

    dates = [item[0] for item in dated_records]
    first_date = min(dates)
    latest_date = max(dates)
    today = datetime.now().date()
    days_elapsed = max((today - first_date).days, 0)
    unique_training_dates = sorted({item[0] for item in dated_records if item[1] != 'routines'})
    client = get_client_doc(client_id) or {}
    schedule_text = client.get('schedule')
    target_sessions = infer_target_sessions_per_week(schedule_text)
    target_weekdays = infer_target_weekdays(schedule_text)
    expected_sessions = None
    missed_session_estimate = None
    missed_scheduled_dates = []
    next_planned_date = next_scheduled_date(today, target_weekdays)
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    logged_this_week = [date for date in unique_training_dates if week_start <= date <= week_end]
    planned_this_week = scheduled_dates_between(week_start, week_end, target_weekdays)
    cancelled_docs = list(db.collection('cancelled_sessions').where('client_id', '==', client_id).stream())
    excused_dates = {
        parse_iso_date(c.get('date'))
        for c in [d.to_dict() for d in cancelled_docs]
        if c.get('reason_category') != 'no_show' and parse_iso_date(c.get('date'))
    }

    if target_sessions:
        if target_weekdays:
            scheduled_elapsed = scheduled_dates_between(first_date, today, target_weekdays)
            missed_scheduled_dates = [
                date for date in scheduled_elapsed
                if date not in unique_training_dates and date not in excused_dates
            ]
            expected_sessions = len(scheduled_elapsed)
            missed_session_estimate = len(missed_scheduled_dates)
        else:
            expected_sessions = max(round((days_elapsed + 1) / 7 * target_sessions), target_sessions)
            missed_session_estimate = max(expected_sessions - len(unique_training_dates), 0)

    timeline = {
        'first_date': first_date.isoformat(),
        'first_date_description': describe_date(first_date),
        'latest_date': latest_date.isoformat(),
        'latest_date_description': describe_date(latest_date),
        'today': today.isoformat(),
        'today_description': describe_date(today),
        'days_elapsed': days_elapsed,
        'weeks_elapsed': days_elapsed // 7,
        'week_remainder_days': days_elapsed % 7,
        'dated_record_count': len(dated_records),
        'completed_training_dates': len(unique_training_dates),
        'recent_training_dates': [describe_date(date) for date in unique_training_dates[-8:]],
        'logged_this_week': [describe_date(date) for date in logged_this_week],
    }
    if target_sessions:
        timeline.update({
            'target_sessions_per_week': target_sessions,
            'expected_sessions_by_calendar': expected_sessions,
            'missed_session_estimate': missed_session_estimate,
        })
    if target_weekdays:
        timeline.update({
            'target_weekdays': [WEEKDAY_NAMES[index] for index in target_weekdays],
            'planned_this_week': [describe_date(date) for date in planned_this_week],
            'missed_scheduled_dates': [describe_date(date) for date in missed_scheduled_dates[-8:]],
            'next_planned_session_date': describe_date(next_planned_date),
        })
    return timeline

def get_recent_feedback(client_id: int, limit: int = 8) -> list:
    docs = list(db.collection('feedback').where('client_id', '==', client_id).stream())
    expanded = []
    for doc in docs:
        entry = doc.to_dict()
        notes = entry.get('notes') or ''
        split_notes = split_log_entries(notes) if re.search(r'(?:^|\n)\s*/log\s+', notes, flags=re.IGNORECASE) else [notes]
        for index, note in enumerate(split_notes):
            copy = dict(entry)
            copy['notes'] = note
            copy['split_index'] = index
            expanded.append(copy)
    return sorted(expanded, key=lambda x: (x.get('date', ''), x.get('id', 0), -x.get('split_index', 0)), reverse=True)[:limit]

def get_recent_workout_logs(client_id: int, limit: int = 12) -> list:
    docs = list(db.collection('workout_logs').where('client_id', '==', client_id).stream())
    return sorted([d.to_dict() for d in docs], key=lambda x: x.get('date', ''), reverse=True)[:limit]

def get_recent_routines(client_id: int, limit: int = 4) -> list:
    docs = list(db.collection('routines').where('client_id', '==', client_id).stream())
    routines = [d.to_dict() for d in docs]
    routines = [routine for routine in routines if is_valid_saved_routine(routine)]
    routines = sorted(routines, key=lambda x: x.get('created_at', x.get('date', '')), reverse=True)
    active_id = get_active_routine_id(client_id)
    if active_id:
        routines = sorted(routines, key=lambda x: 0 if x.get('id') == active_id else 1)
    return routines[:limit]

def get_recent_session_logs(client_id: int, limit: int = 8) -> list:
    docs = list(db.collection('session_logs').where('client_id', '==', client_id).stream())
    return sorted([d.to_dict() for d in docs], key=lambda x: x.get('created_at', x.get('date', '')), reverse=True)[:limit]

def get_recent_planned_sessions(client_id: int, limit: int = 5) -> list:
    docs = list(db.collection('planned_sessions').where('client_id', '==', client_id).stream())
    return sorted([d.to_dict() for d in docs], key=lambda x: x.get('created_at', ''), reverse=True)[:limit]

def get_recent_plan_comparisons(client_id: int, limit: int = 5) -> list:
    docs = list(db.collection('plan_comparisons').where('client_id', '==', client_id).stream())
    return sorted([d.to_dict() for d in docs], key=lambda x: x.get('created_at', ''), reverse=True)[:limit]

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

def extract_plan_exercises(plan_text: str) -> list[str]:
    structured = extract_structured_log_fields(plan_text or '')
    names = [exercise.get('name') for exercise in structured.get('exercises') or [] if exercise.get('name')]
    seen = {}
    for name in names:
        seen.setdefault(normalize_match_token(name), name)
    return list(seen.values())[:16]

def find_relevant_planned_session(client_id: int, completed_date: str) -> dict:
    plans = get_recent_planned_sessions(client_id, limit=8)
    completed_day = parse_iso_date(completed_date)
    if not plans:
        return {}

    dated_candidates = []
    for plan in plans:
        planned_date_text = plan.get('planned_date') or ''
        planned_match = re.search(r'\d{4}-\d{2}-\d{2}', planned_date_text)
        planned_day = parse_iso_date(planned_match.group(0)) if planned_match else None
        if planned_day and completed_day:
            distance = abs((completed_day - planned_day).days)
            dated_candidates.append((distance, plan))
    if dated_candidates:
        dated_candidates = sorted(dated_candidates, key=lambda item: item[0])
        if dated_candidates[0][0] <= 4:
            return dated_candidates[0][1]

    return plans[0]

def compare_completed_log_to_plan(client_id: int, feedback_id: int, item: dict) -> dict:
    completed_structured = item.get('structured') or {}
    plan = find_relevant_planned_session(client_id, item.get('stored_date'))
    if not plan:
        return {}

    planned_exercises = extract_plan_exercises(plan.get('plan_text') or '') or plan.get('latest_exercises') or []
    completed_exercises = [
        exercise.get('name')
        for exercise in completed_structured.get('exercises') or []
        if exercise.get('name')
    ]
    matched = []
    missing = []
    extra = []
    for planned_name in planned_exercises:
        if any(exercise_name_matches(planned_name, completed_name) for completed_name in completed_exercises):
            matched.append(planned_name)
        else:
            missing.append(planned_name)
    for completed_name in completed_exercises:
        if not any(exercise_name_matches(planned_name, completed_name) for planned_name in planned_exercises):
            extra.append(completed_name)

    planned_count = len(planned_exercises)
    match_ratio = round(len(matched) / planned_count, 2) if planned_count else 0
    if planned_count == 0:
        adherence = 'unknown'
    elif match_ratio >= 0.7:
        adherence = 'high'
    elif match_ratio >= 0.35:
        adherence = 'partial'
    else:
        adherence = 'low'

    completed_type = completed_structured.get('session_type') or 'unspecified'
    planned_types = plan.get('latest_session_types') or []
    type_matched = bool(completed_type != 'unspecified' and completed_type in planned_types)
    comparison_id = next_id('plan_comparisons')
    comparison = {
        'id': comparison_id,
        'client_id': client_id,
        'feedback_id': feedback_id,
        'planned_session_id': plan.get('id'),
        'completed_date': item.get('stored_date'),
        'entered_at': item.get('entered_at'),
        'created_at': datetime.now().isoformat(),
        'adherence': adherence,
        'match_ratio': match_ratio,
        'matched_exercises': matched[:10],
        'missing_planned_exercises': missing[:10],
        'extra_completed_exercises': extra[:10],
        'planned_session_types': planned_types,
        'completed_session_type': completed_type,
        'session_type_matched': type_matched,
        'completed_had_pain': bool(completed_structured.get('has_pain')),
        'completed_had_load_data': bool(completed_structured.get('has_load_data')),
        'completed_exercise_count': len(completed_exercises),
        'planned_exercise_count': planned_count,
        'schema_version': 1,
    }
    db.collection('plan_comparisons').document(str(comparison_id)).set(comparison)
    return comparison

def build_latest_session_context(client_id: int) -> str:
    feedback = get_recent_feedback(client_id, limit=30)
    session_logs = get_recent_session_logs(client_id, limit=10)
    dated_items = []

    for note in feedback:
        date = note.get('date')
        if date:
            dated_items.append(('feedback', date, note.get('notes', '')))

    for session in session_logs:
        date = session.get('date')
        if date:
            detail = (
                f"{session.get('session_name', 'Session')} | "
                f"status={session.get('status', 'unknown')} | "
                f"rpe={session.get('rpe', 'not recorded')} | "
                f"notes={session.get('notes', '')}"
            )
            dated_items.append(('session_log', date, detail))

    if not dated_items:
        return ""

    latest_date = max(item[1] for item in dated_items)
    latest_items = [item for item in dated_items if item[1] == latest_date]
    lines = [f"\n\n--- LATEST COMPLETED SESSION ({latest_date}) ---"]
    for index, (source, _, text) in enumerate(latest_items[:12], start=1):
        lines.append(f"{index}. {source}: {shorten_text(text, MAX_NOTE_CONTEXT_CHARS)}")
    lines.append("Treat these same-date entries as one completed session when choosing the next workout.")
    return "\n".join(lines)

def format_structured_loads(loads: list, limit: int = 6) -> str:
    values = []
    for load in loads or []:
        value = load.get('value')
        unit = load.get('unit')
        if value is None or not unit:
            continue
        try:
            values.append(f"{float(value):g}{unit}")
        except (TypeError, ValueError):
            values.append(f"{value}{unit}")
        if len(values) >= limit:
            break
    return ", ".join(values)

def build_structured_planning_context(client_id: int) -> dict:
    feedback = get_recent_feedback(client_id, limit=24)
    structured_items = []
    for note in feedback:
        structured = note.get('structured') or {}
        if not structured:
            structured = extract_structured_log_fields(note.get('notes') or '')
        if not structured:
            continue
        structured_items.append({
            'date': note.get('date') or '',
            'structured': structured,
            'notes': note.get('notes') or '',
        })

    if not structured_items:
        return {'text': '', 'metrics': {}}

    dated_items = sorted(
        structured_items,
        key=lambda item: parse_iso_date(item.get('date')) or datetime.min.date(),
        reverse=True,
    )
    latest_date = dated_items[0].get('date') or ''
    latest_items = [item for item in dated_items if item.get('date') == latest_date] if latest_date else dated_items[:1]
    latest_exercises = []
    latest_loads = []
    latest_set_reps = []
    latest_types = []
    recent_types = []
    pain_flags = []
    wins = []
    exercise_counts = {}

    for item in dated_items[:12]:
        structured = item['structured']
        session_type = structured.get('session_type')
        if session_type and session_type != 'unspecified':
            recent_types.append(f"{item.get('date')}: {session_type}")
        for exercise in structured.get('exercises') or []:
            name = exercise.get('name')
            if name:
                key = name.lower()
                exercise_counts[key] = {'name': name, 'count': exercise_counts.get(key, {}).get('count', 0) + 1}
        for mention in structured.get('pain_mentions') or []:
            pain_flags.append(f"{item.get('date')}: {shorten_text(mention, 160)}")
        for risk in structured.get('risks') or []:
            if len(pain_flags) >= 8:
                break
            pain_flags.append(f"{item.get('date')}: {shorten_text(risk, 160)}")
        for win in structured.get('wins') or []:
            wins.append(f"{item.get('date')}: {shorten_text(win, 160)}")

    for item in latest_items:
        structured = item['structured']
        session_type = structured.get('session_type')
        if session_type and session_type != 'unspecified':
            latest_types.append(session_type)
        latest_exercises.extend(ex.get('name') for ex in structured.get('exercises') or [] if ex.get('name'))
        latest_loads.extend(structured.get('loads') or [])
        latest_set_reps.extend(structured.get('set_rep_mentions') or [])

    repeated = sorted(
        (entry for entry in exercise_counts.values() if entry['count'] > 1),
        key=lambda entry: entry['count'],
        reverse=True,
    )
    latest_exercises = list(dict.fromkeys(latest_exercises))
    latest_types = list(dict.fromkeys(latest_types))
    recent_pain = bool(pain_flags)

    lines = ["\n\n--- STRUCTURED PLANNING INTELLIGENCE ---"]
    if latest_date:
        latest_day = parse_iso_date(latest_date)
        lines.append(f"Latest structured log date: {describe_date(latest_day) if latest_day else latest_date}")
    if latest_types:
        lines.append(f"Latest session type(s): {', '.join(latest_types)}")
    if latest_exercises:
        lines.append(f"Latest exercises logged: {', '.join(latest_exercises[:10])}")
    load_text = format_structured_loads(latest_loads)
    if load_text:
        lines.append(f"Latest load evidence: {load_text}")
    if latest_set_reps:
        reps = []
        for mention in latest_set_reps[:6]:
            sets = mention.get('sets')
            reps_value = mention.get('reps')
            reps.append(f"{sets}x{reps_value}" if reps_value else f"{sets} sets")
        lines.append(f"Latest set/rep evidence: {', '.join(reps)}")
    if recent_types:
        lines.append(f"Recent session type trail: {'; '.join(recent_types[:8])}")
    if repeated:
        lines.append("Frequently repeated recent exercises: " + ", ".join(f"{entry['name']} ({entry['count']}x)" for entry in repeated[:6]))
    if pain_flags:
        lines.append("Recent pain/risk flags: " + " | ".join(dict.fromkeys(pain_flags[:6])))
    if wins:
        lines.append("Recent wins/readiness signals: " + " | ".join(dict.fromkeys(wins[:6])))
    lines.extend([
        "Planning directives:",
        "- Use the latest structured log as the main completed-session anchor.",
        "- Avoid copying the latest exercise list unless repeating is justified for skill practice, deload, pain management, or the active program.",
        "- Progress only the variables supported by logged performance, loads, pain status, and readiness.",
        "- If pain/risk flags exist, the plan must name the safer modification and monitoring rule.",
    ])

    return {
        'text': "\n".join(lines),
        'metrics': {
            'latest_structured_date': latest_date,
            'latest_session_types': latest_types,
            'latest_exercises': latest_exercises[:10],
            'recent_pain': recent_pain,
            'pain_flag_count': len(pain_flags),
            'recent_type_count': len(recent_types),
        },
    }

def build_training_memory(client_id: int, include_profile: bool = True) -> str:
    if not client_id:
        return ""

    sections = []
    if include_profile:
        profile = build_client_context(client_id, include_feedback=False)
        if profile:
            sections.append(profile)

    timeline = get_training_timeline(client_id)
    if timeline:
        sections.append(
            "\n\n--- TRAINING TIMELINE ---"
            f"\nFirst dated training record: {timeline.get('first_date_description') or timeline['first_date']}"
            f"\nLatest dated training record: {timeline.get('latest_date_description') or timeline['latest_date']}"
            f"\nToday's date: {timeline.get('today_description') or timeline['today']}"
            f"\nTraining age: {timeline['weeks_elapsed']} weeks"
            f" + {timeline['week_remainder_days']} days ({timeline['days_elapsed']} days total)"
            f"\nDated records counted: {timeline['dated_record_count']}"
            f"\nCompleted training dates logged: {timeline['completed_training_dates']}"
            f"\nRecent training dates: {', '.join(timeline.get('recent_training_dates', [])) or 'none'}"
        )
        if timeline.get('target_sessions_per_week'):
            schedule_lines = [
                "\n\n--- SCHEDULE / ADHERENCE ---",
                f"Target frequency: {timeline['target_sessions_per_week']} sessions/week",
            ]
            if timeline.get('target_weekdays'):
                schedule_lines.extend([
                    f"Target weekdays: {', '.join(timeline['target_weekdays'])}",
                    f"Planned this week: {', '.join(timeline.get('planned_this_week', [])) or 'none'}",
                    f"Logged this week: {', '.join(timeline.get('logged_this_week', [])) or 'none'}",
                    f"Next planned session date: {timeline.get('next_planned_session_date') or 'unknown'}",
                    f"Missed scheduled dates (log-based estimate — sessions logged after session date may not appear): {', '.join(timeline.get('missed_scheduled_dates', [])) or 'none'}",
                ])
            else:
                schedule_lines.extend([
                    f"Expected sessions by calendar: {timeline['expected_sessions_by_calendar']}",
                    f"Logged training dates: {timeline['completed_training_dates']}",
                ])
            schedule_lines.extend([
                f"Estimated missed sessions: {timeline['missed_session_estimate']}",
                "Use scheduled weekdays and logged dates to choose the next session before generic weekly rotation.",
                "Progression should follow completed sessions/readiness, not calendar weeks alone.",
            ])
            sections.append("\n".join(schedule_lines))

    routines = get_recent_routines(client_id)
    if routines:
        lines = ["\n\n--- CURRENT / RECENT PROGRAMS ---"]
        active_id = get_active_routine_id(client_id)
        for routine in routines:
            label = routine.get('date') or routine.get('created_at', '')
            duration = routine.get('duration', '')
            formatted = shorten_text(routine.get('formatted'), MAX_ROUTINE_CONTEXT_CHARS)
            active_marker = "ACTIVE " if routine.get('id') == active_id else ""
            lines.append(f"{active_marker}Saved routine {routine.get('id', '')} ({label}, {duration}):\n{formatted}")
        sections.append("\n".join(lines))

    planned_sessions = get_recent_planned_sessions(client_id)
    if planned_sessions:
        lines = ["\n\n--- RECENT AI-PLANNED NEXT SESSIONS ---"]
        for plan in planned_sessions:
            metrics = plan.get('planning_metrics') or {}
            planned_date = plan.get('planned_date') or 'unknown planned date'
            latest_used = plan.get('latest_structured_date') or metrics.get('latest_structured_date') or 'unknown latest log'
            status = 'repaired' if plan.get('repaired') else 'validated'
            validation_errors = plan.get('validation_errors') or []
            error_note = f" | validation flags={'; '.join(validation_errors[:3])}" if validation_errors else ""
            lines.append(
                f"- Plan {plan.get('id')} ({plan.get('created_at', '')}) for {planned_date} | "
                f"latest log used={latest_used} | {status}{error_note}\n"
                f"{shorten_text(plan.get('plan_text'), 900)}"
            )
        sections.append("\n".join(lines))

    plan_comparisons = get_recent_plan_comparisons(client_id)
    if plan_comparisons:
        lines = ["\n\n--- PLANNED VS COMPLETED COMPARISONS ---"]
        for comparison in plan_comparisons:
            matched = ", ".join(comparison.get('matched_exercises') or []) or 'none'
            missing = ", ".join(comparison.get('missing_planned_exercises') or []) or 'none'
            extra = ", ".join(comparison.get('extra_completed_exercises') or []) or 'none'
            flags = []
            if comparison.get('completed_had_pain'):
                flags.append('pain logged')
            if comparison.get('completed_had_load_data'):
                flags.append('load data logged')
            flag_text = f" | {'; '.join(flags)}" if flags else ""
            lines.append(
                f"- {comparison.get('completed_date')}: plan {comparison.get('planned_session_id')} vs log {comparison.get('feedback_id')} | "
                f"adherence={comparison.get('adherence')} ({comparison.get('match_ratio')}) | "
                f"type={comparison.get('completed_session_type')} | matched={matched} | missing={missing} | extra={extra}{flag_text}"
            )
        sections.append("\n".join(lines))

    session_logs = get_recent_session_logs(client_id)
    if session_logs:
        lines = ["\n\n--- STRUCTURED SESSION LOGS ---"]
        for session in session_logs:
            lines.append(
                f"- {session.get('date')}: {session.get('session_name')} | "
                f"status={session.get('status')} | rpe={session.get('rpe')} | "
                f"notes={shorten_text(session.get('notes'), MAX_NOTE_CONTEXT_CHARS)}"
            )
        sections.append("\n".join(lines))

    logs = get_recent_workout_logs(client_id)
    if logs:
        lines = ["\n\n--- RECENT WORKOUT LOGS ---"]
        for log in logs:
            lines.append(
                f"- {log.get('date')}: {log.get('exercise')} | "
                f"{log.get('weight')}kg | {log.get('sets')}x{log.get('reps')}"
            )
        sections.append("\n".join(lines))

    feedback = get_recent_feedback(client_id, limit=12)
    if feedback:
        lines = ["\n\n--- RECENT COACHING NOTES / FEEDBACK ---"]
        for note in feedback:
            structured = note.get('structured') or {}
            extras = []
            if structured.get('session_type') and structured.get('session_type') != 'unspecified':
                extras.append(f"type={structured.get('session_type')}")
            exercises = structured.get('exercises') or []
            if exercises:
                names = ", ".join(ex.get('name', '') for ex in exercises[:4] if ex.get('name'))
                if names:
                    extras.append(f"exercises={names}")
            if structured.get('loads'):
                load_text = ", ".join(f"{load.get('value'):g}{load.get('unit')}" for load in structured.get('loads', [])[:4] if load.get('value') is not None)
                if load_text:
                    extras.append(f"loads={load_text}")
            if structured.get('pain_scores'):
                extras.append(f"pain_scores={', '.join(str(score) for score in structured.get('pain_scores', [])[:4])}")
            suffix = f" [{' | '.join(extras)}]" if extras else ""
            lines.append(f"- {note.get('date')}: {shorten_text(clean_note_for_display(note.get('notes')), MAX_NOTE_CONTEXT_CHARS)}{suffix}")
        sections.append("\n".join(lines))

    insight_docs = list(db.collection('client_insights').where('client_id', '==', client_id).stream())
    if insight_docs:
        insights = sorted([d.to_dict() for d in insight_docs], key=lambda x: x.get('date', ''), reverse=True)[:6]
        lines = ["\n\n--- ACCUMULATED COACHING INSIGHTS ---"]
        lines.append("(AI-generated observations from session logs, most recent first)")
        for ins in insights:
            lines.append(f"- {ins.get('date')}: {ins.get('insight', '')}")
        sections.append("\n".join(lines))

    cancelled_docs = list(db.collection('cancelled_sessions').where('client_id', '==', client_id).stream())
    if cancelled_docs:
        cancelled = sorted([d.to_dict() for d in cancelled_docs], key=lambda x: x.get('date', ''), reverse=True)[:10]
        reason_labels = {
            'weather': 'Weather/Environmental',
            'illness': 'Illness',
            'injury': 'Injury',
            'travel': 'Travel',
            'pt_unavailable': 'PT Unavailable',
            'personal': 'Personal/Family',
            'no_show': 'No-Show (behavioral)',
            'unspecified': 'Unspecified',
        }
        lines = ["\n\n--- SESSION CANCELLATIONS (excused absences not counted as behavioral misses) ---"]
        for c in cancelled:
            label = reason_labels.get(c.get('reason_category', ''), c.get('reason_category', 'unknown'))
            note = f" — {c['notes']}" if c.get('notes') else ''
            lines.append(f"- {c.get('date')}: {label}{note}")
        sections.append("\n".join(lines))

    return "".join(sections)

# ---------- AI observability ----------

def hash_identifier(value) -> str:
    if value is None:
        return ''
    return hashlib.sha256(str(value).encode('utf-8')).hexdigest()[:16]

def safe_trace_metadata(
    command: str = '',
    chat_id=None,
    client_id=None,
    client: dict = None,
    extra: dict = None,
) -> dict:
    metadata = {
        'app': 'pt-deck',
        'channel': 'telegram' if chat_id else 'api',
        'command': command or 'unknown',
    }
    if chat_id is not None:
        metadata['chat_hash'] = hash_identifier(chat_id)
    if client_id is not None:
        metadata['client_id'] = client_id
    if client:
        metadata['client_name'] = client.get('name')
        metadata['active_routine_id'] = client.get('active_routine_id')
        metadata['schedule'] = client.get('schedule')
    if extra:
        metadata.update({k: v for k, v in extra.items() if v is not None})
    return metadata

def build_ai_trace_input(
    system_prompt: str,
    user_message: str,
    messages: list,
    payload: dict,
    metadata: dict,
) -> dict:
    prompt_stats = {
        'system_chars': len(system_prompt or ''),
        'user_chars': len(user_message or ''),
        'message_count': len(messages),
        'max_tokens': payload.get('max_tokens'),
        'temperature': payload.get('temperature'),
        'model': payload.get('model'),
    }
    trace_input = {
        'metadata': metadata,
        'prompt_stats': prompt_stats,
    }
    if LANGSMITH_TRACE_PROMPTS:
        trace_input['messages'] = messages
    else:
        trace_input['prompt_preview'] = shorten_text(user_message, 600)
    return trace_input

def traced_openrouter_call(
    trace_name: str,
    trace_input: dict,
    payload: dict,
    headers: dict,
    tags: list = None,
) -> dict:
    def do_request():
        response = requests.post(
            'https://openrouter.ai/api/v1/chat/completions',
            json=payload,
            headers=headers,
            timeout=30,
        )
        result = {
            'ok': response.ok,
            'status_code': response.status_code,
        }
        if response.ok:
            data = response.json()
            content = ''
            if data.get('choices'):
                content = data['choices'][0].get('message', {}).get('content', '')
            result.update({
                'content': content,
                'response_chars': len(content),
                'usage': data.get('usage'),
            })
        else:
            result['error_text'] = response.text
        return result

    if trace is None or os.getenv('LANGSMITH_TRACING', '').lower() != 'true':
        return do_request()

    with trace(
        name=trace_name or 'pt_deck_ai_response',
        run_type='llm',
        inputs=trace_input,
        tags=tags or [],
    ) as run:
        result = do_request()
        outputs = {
            'ok': result.get('ok'),
            'status_code': result.get('status_code'),
            'response_chars': result.get('response_chars'),
            'usage': result.get('usage'),
        }
        if LANGSMITH_TRACE_PROMPTS:
            outputs['content'] = result.get('content', '')
        elif result.get('content'):
            outputs['content_preview'] = shorten_text(result.get('content'), 600)
        if result.get('error_text'):
            outputs['error_text'] = sanitize_error_text(result.get('error_text'))
        run.end(outputs=outputs)
        return result

def trace_tool_event(name: str, inputs: dict, outputs: dict, tags: list = None):
    if trace is None or os.getenv('LANGSMITH_TRACING', '').lower() != 'true':
        return
    try:
        with trace(name=name, run_type='tool', inputs=inputs, tags=tags or []) as run:
            run.end(outputs=outputs)
    except Exception:
        pass

class LogIngestionState(TypedDict):
    entries: list[str]
    entered_at: str
    items: list[dict]
    date_summary: list[str]

class NextSessionState(TypedDict):
    chat_id: int
    client_id: int
    client: dict
    user_text: str
    max_tokens: int
    history: list
    training_memory: str
    latest_session_context: str
    structured_planning_context: str
    planning_metrics: dict
    timeline: dict
    answer: str
    final_answer: str
    validation_errors: list[str]
    repaired: bool
    planned_session_id: int

def ai_extract_structured_log_fields(notes: str) -> dict:
    """AI-powered structured extraction from session logs. Falls back to regex on failure."""
    if not notes or len(notes.strip()) < 30:
        return extract_structured_log_fields(notes)

    prompt = f"""Extract structured training data from this session log. Return JSON only, no explanation.

Required JSON fields:
- session_type: one of "upper_body","lower_body","full_body","cardio","recovery_mobility","kettlebell_skill","unspecified"
- exercises: [{{"name":"string","sets":int_or_null,"reps":int_or_range_string_or_null,"weight_kg":float_or_null}}]
- loads: [{{"value":float,"unit":"kg or lbs"}}]
- set_rep_mentions: [{{"sets":int,"reps":int_or_null}}]
- pain_mentions: ["string"]
- wins: ["string describing a positive outcome or achievement"]
- risks: ["string describing a concern or risk"]
- rpe: float_or_null

SESSION LOG:
{shorten_text(notes, 2000)}"""

    result = get_claude_response(
        "You are a data extraction tool for training logs. Return only valid JSON matching the requested schema. No prose, no markdown fences.",
        prompt,
        max_tokens=600,
        trace_name='log_ai_extraction',
        trace_tags=['log', 'extraction', 'ai'],
    )

    if is_model_error_text(result) or not result:
        return extract_structured_log_fields(notes)

    parsed = extract_json_object(result)
    if not parsed:
        return extract_structured_log_fields(notes)

    try:
        exercises = []
        for ex in parsed.get('exercises') or []:
            name = ex.get('name')
            if not name:
                continue
            entry = {'name': str(name)}
            if ex.get('sets') is not None:
                try:
                    entry['sets'] = int(ex['sets'])
                except (TypeError, ValueError):
                    pass
            if ex.get('reps') is not None:
                entry['reps'] = ex['reps']
            if ex.get('weight_kg') is not None:
                try:
                    entry['weight_kg'] = float(ex['weight_kg'])
                except (TypeError, ValueError):
                    pass
            exercises.append(entry)

        loads = []
        for load in parsed.get('loads') or []:
            try:
                loads.append({'value': float(load['value']), 'unit': str(load['unit'])})
            except (TypeError, ValueError, KeyError):
                pass

        set_rep_mentions = []
        for sr in parsed.get('set_rep_mentions') or []:
            try:
                reps = int(sr['reps']) if sr.get('reps') is not None else None
                set_rep_mentions.append({'sets': int(sr['sets']), 'reps': reps})
            except (TypeError, ValueError, KeyError):
                pass

        pain_mentions = [str(p) for p in (parsed.get('pain_mentions') or []) if p][:8]
        wins = [str(w) for w in (parsed.get('wins') or []) if w][:8]
        risks = [str(r) for r in (parsed.get('risks') or []) if r][:8]
        rpe_raw = parsed.get('rpe')
        pain_scores = []
        if rpe_raw is not None:
            try:
                pain_scores = [float(rpe_raw)]
            except (TypeError, ValueError):
                pass

        compact = ' '.join(notes.split())
        return {
            'session_type': str(parsed.get('session_type') or 'unspecified'),
            'exercises': exercises[:12],
            'loads': loads[:12],
            'set_rep_mentions': set_rep_mentions[:12],
            'pain_mentions': pain_mentions,
            'pain_scores': pain_scores,
            'wins': wins,
            'risks': risks,
            'summary_preview': shorten_text(compact, 500),
            'has_pain': bool(pain_mentions),
            'has_load_data': bool(loads),
            'has_exercise_data': bool(exercises),
            'ai_extracted': True,
        }
    except Exception:
        return extract_structured_log_fields(notes)


def generate_client_insight(client: dict, notes: str, session_date: str) -> str | None:
    """Generate a single accumulated coaching insight from a session log."""
    if not notes or len(notes.strip()) < 50:
        return None
    client_name = client.get('name', 'the client')
    context_parts = []
    if client.get('goals'):
        context_parts.append(f"Goals: {client['goals']}")
    if client.get('medical_notes'):
        context_parts.append(f"Medical: {client['medical_notes']}")
    if client.get('phase'):
        context_parts.append(f"Phase: {client['phase']}")
    client_context = '. '.join(context_parts) or 'No additional context.'

    prompt = f"""Session log for {client_name} on {session_date}:

{shorten_text(notes, 1500)}

Client context: {client_context}

In 1-2 sentences, state the single most useful coaching insight from this session for future planning. Be specific and factual — name actual exercises, weights, or observations. Focus on: load tolerance, progression signals, technique, pain/injury updates, or behavioral patterns. Do not use generic phrases."""

    result = get_claude_response(
        "You are a coaching analyst. Extract the single most important insight from a training session for a PT's planning notes. Be concise, specific, and factual.",
        prompt,
        max_tokens=150,
        trace_name='client_insight_generation',
        trace_tags=['log', 'insight', 'intelligence'],
    )

    if is_model_error_text(result) or not result or len(result.strip()) < 15:
        return None
    return result.strip()


def build_log_ingestion_graph():
    if StateGraph is None:
        return None

    def extract_dates(state: LogIngestionState) -> LogIngestionState:
        items = []
        for notes in state['entries']:
            session_date = parse_log_entry_date(notes)
            stored_date = session_date.isoformat() if session_date else state['entered_at']
            items.append({
                'notes': notes,
                'stored_date': stored_date,
                'date_extracted_from_text': bool(session_date),
            })
        return {**state, 'items': items}

    def extract_structure(state: LogIngestionState) -> LogIngestionState:
        items = []
        for item in state['items']:
            structured = ai_extract_structured_log_fields(item['notes'])
            items.append({**item, 'structured': structured})
        return {**state, 'items': items}

    def summarize_dates(state: LogIngestionState) -> LogIngestionState:
        return {**state, 'date_summary': sorted({item['stored_date'] for item in state['items']})}

    graph = StateGraph(LogIngestionState)
    graph.add_node('extract_dates', extract_dates)
    graph.add_node('extract_structure', extract_structure)
    graph.add_node('summarize_dates', summarize_dates)
    graph.add_edge(START, 'extract_dates')
    graph.add_edge('extract_dates', 'extract_structure')
    graph.add_edge('extract_structure', 'summarize_dates')
    graph.add_edge('summarize_dates', END)
    return graph.compile()

LOG_INGESTION_GRAPH = build_log_ingestion_graph()

def run_log_ingestion_workflow(entries: list[str], entered_at: str) -> dict:
    state = {
        'entries': entries,
        'entered_at': entered_at,
        'items': [],
        'date_summary': [],
    }
    if LOG_INGESTION_GRAPH is None:
        items = []
        for notes in entries:
            session_date = parse_log_entry_date(notes)
            stored_date = session_date.isoformat() if session_date else entered_at
            items.append({
                'notes': notes,
                'stored_date': stored_date,
                'date_extracted_from_text': bool(session_date),
                'structured': extract_structured_log_fields(notes),
            })
        return {**state, 'items': items, 'date_summary': sorted({item['stored_date'] for item in items})}
    return LOG_INGESTION_GRAPH.invoke(state)

def build_next_session_prompt(
    client: dict,
    training_memory: str,
    latest_session_context: str,
    structured_planning_context: str = '',
) -> str:
    return f"""Plan the next coaching session for {client['name']} using the training memory below.

Return a concise Telegram-friendly plan in this exact structure:

NEXT SESSION PLAN - {client['name']}

REASONING SNAPSHOT
- Last completed session:
- Target frequency:
- Missed sessions/adherence:
- Next planned date:
- Why this session is next:
- What is being progressed:
- What is being protected:

SESSION FOCUS
One direct sentence.

WHAT CHANGED FROM LAST SESSION
3 bullets naming specific changes from the latest completed session.

WARM-UP / PREP
3-5 bullets.

MAIN WORK
Use exercise bullets with sets/reps/load/rest and a short coaching cue.

WATCH-OUTS
Use only watch-outs supported by the client's logs. Avoid generic PCOS/injury boilerplate.

PROGRESSION RULE
Progress / maintain / regress criteria for this specific session.

Rules:
- Do not start from scratch.
- Do not repeat the previous session unless the logs show it should be repeated for skill practice, deload, or safety.
- Use the active/current routine, training timeline, current week, recent logs, RPE, feedback, schedule, equipment, and limitations.
- Infer what was most recently completed from the newest dated feedback/session/workout logs.
- If the newest feedback contains several exercise feedback entries from the same date, treat them together as one completed session.
- Base the next session on the whole latest session pattern, not one isolated exercise from that session.
- Compare recent AI-planned sessions against actual completed logs. If the latest completed log does not match the last AI-planned session, adapt from what actually happened and briefly say why.
- Do not treat a previous AI-planned session as completed unless a later log confirms it happened.
- Use planned-vs-completed comparisons when present: high adherence can progress, partial adherence should preserve useful unfinished work, low adherence should simplify or investigate barriers, and pain flags should trigger safer substitutions.
- Pick the next logical session in the active block. If the active routine conflicts with recent pain/readiness, modify it and explain the modification.
- Match the session to the client's target frequency and completed sessions, not just calendar weeks.
- When target weekdays are present, cross-reference today's date, logged weekdays, planned weekdays, and the next planned session date before choosing the next workout.
- In the Reasoning Snapshot, include the next planned date/day when known.
- Do not infer a Tuesday/Thursday or generic rotation when the schedule memory says Monday/Wednesday/Friday.
- If the next planned session is tomorrow, plan for that date rather than today.
- If sessions were missed, avoid jumping ahead too aggressively; resume at the next useful exposure or repeat/modify the missed session when that better fits adaptation.
- Treat missed-session counts as log-based estimates unless there is an explicit attendance record.
- Change at least one meaningful variable from the most recent session when appropriate: exercise variation, load target, reps, sets, tempo, rest, range, density, or recovery emphasis.
- If pain was logged recently, lead with the safer modification and monitoring rule.
- Do not use a generic upper/lower template unless the Reasoning Snapshot proves it is the correct next exposure.
- Do not mention PCOS energy dips unless recent logs show energy, sleep, recovery, or symptom issues that make it relevant.
- If grip was a limitation, prescribe the practical strategy, not just "monitor grip".

TRAINING MEMORY
{training_memory}
{structured_planning_context}
{latest_session_context}"""

def validation_date_tokens(date_text: str) -> list[str]:
    if not date_text:
        return []
    match = re.search(r'\d{4}-\d{2}-\d{2}', date_text)
    if not match:
        return [date_text.lower()]
    date_value = parse_iso_date(match.group(0))
    if not date_value:
        return [match.group(0).lower()]
    return [
        date_value.isoformat().lower(),
        date_value.strftime('%B %-d').lower() if os.name != 'nt' else f"{date_value.strftime('%B')} {date_value.day}".lower(),
        date_value.strftime('%b %-d').lower() if os.name != 'nt' else f"{date_value.strftime('%b')} {date_value.day}".lower(),
        f"{date_value.day} {date_value.strftime('%B')}".lower(),
        WEEKDAY_NAMES[date_value.weekday()].lower(),
    ]

def validate_next_session_answer(answer: str, client: dict, timeline: dict, planning_metrics: dict = None) -> list[str]:
    errors = []
    lower = (answer or '').lower()
    planning_metrics = planning_metrics or {}
    if not answer or is_model_error_text(answer):
        return ['model returned an error or empty answer']

    for section in ('reasoning snapshot', 'session focus', 'main work', 'progression rule'):
        if section not in lower:
            errors.append(f'missing required section: {section}')

    client_name = str(client.get('name') or '').strip()
    if client_name:
        name_parts = [part.lower() for part in re.split(r'\s+', client_name) if len(part) >= 3]
        if name_parts and not any(part in lower for part in name_parts):
            errors.append('client name was not referenced')

    latest_date = timeline.get('latest_date') or ''
    if latest_date and latest_date.lower() not in lower:
        tokens = validation_date_tokens(latest_date)
        if not any(token and token in lower for token in tokens):
            errors.append(f'latest logged date not referenced: {latest_date}')

    next_planned = timeline.get('next_planned_session_date') or ''
    if next_planned:
        tokens = validation_date_tokens(next_planned)
        if not any(token and token in lower for token in tokens):
            errors.append(f'next planned session date not referenced: {next_planned}')

    missed_dates = timeline.get('missed_scheduled_dates') or []
    if not missed_dates:
        risky_phrases = (
            'missed friday',
            'friday was missed',
            'missed the friday',
            'missed 7 consecutive friday',
            'missing 7 consecutive friday',
        )
        if any(phrase in lower for phrase in risky_phrases):
            errors.append('claims Friday was missed despite no missed scheduled dates in timeline')

    today_weekday = WEEKDAY_NAMES[datetime.now().weekday()].lower()
    today_risky = [
        'missed today',
        f"missed today's {today_weekday}",
        f"missing today's {today_weekday}",
        f"{today_weekday} was missed",
        f"today's {today_weekday} session was missed",
        f"missed {today_weekday} (today)",
    ]
    if any(phrase in lower for phrase in today_risky):
        errors.append(f"falsely claims today's {today_weekday} session is missed — today has not passed yet")

    target_weekdays = [str(day).lower() for day in timeline.get('target_weekdays', [])]
    if target_weekdays and 'tuesday/thursday' in lower and not {'tuesday', 'thursday'}.intersection(target_weekdays):
        errors.append('inferred Tuesday/Thursday rotation despite explicit target weekdays')

    latest_exercises = planning_metrics.get('latest_exercises') or []
    matched_latest = [
        name for name in latest_exercises
        if name and name.lower() in lower
    ]
    if len(latest_exercises) >= 3 and len(matched_latest) >= min(len(latest_exercises), 4):
        justification_terms = (
            'repeat', 'repeating', 'deload', 'skill practice', 'practice',
            'pain', 'protect', 'regress', 'modified', 'modification', 'active routine'
        )
        if not any(term in lower for term in justification_terms):
            errors.append('appears to copy the latest exercise list without a repeat/progression justification')

    if planning_metrics.get('recent_pain'):
        pain_terms = ('pain', 'discomfort', 'symptom', 'monitor', 'regress', 'modify', 'safer')
        if not any(term in lower for term in pain_terms):
            errors.append('recent pain/risk flags were not acknowledged')

    return errors

def save_planned_session(state: dict) -> dict:
    final_answer = state.get('final_answer') or state.get('answer') or ''
    if not final_answer or is_model_error_text(final_answer):
        return state

    client_id = int(state['client_id'])
    timeline = state.get('timeline') or {}
    planning_metrics = state.get('planning_metrics') or {}
    planned_date = timeline.get('next_planned_session_date') or ''
    latest_structured_date = planning_metrics.get('latest_structured_date') or timeline.get('latest_date') or ''
    plan_id = next_id('planned_sessions')
    created_at = datetime.now().isoformat()
    plan_doc = {
        'id': plan_id,
        'client_id': client_id,
        'date': datetime.now().date().isoformat(),
        'created_at': created_at,
        'planned_date': planned_date,
        'latest_structured_date': latest_structured_date,
        'latest_session_types': planning_metrics.get('latest_session_types') or [],
        'latest_exercises': planning_metrics.get('latest_exercises') or [],
        'recent_pain': bool(planning_metrics.get('recent_pain')),
        'pain_flag_count': planning_metrics.get('pain_flag_count') or 0,
        'planning_metrics': planning_metrics,
        'validation_errors': state.get('validation_errors') or [],
        'repaired': bool(state.get('repaired')),
        'plan_text': final_answer,
        'source': 'next_session',
        'schema_version': 1,
    }
    db.collection('planned_sessions').document(str(plan_id)).set(plan_doc)
    trace_tool_event(
        'next_session_plan_memory_saved',
        inputs=safe_trace_metadata('/next_session', state.get('chat_id'), client_id, state.get('client')),
        outputs={
            'plan_id': plan_id,
            'planned_date': planned_date,
            'latest_structured_date': latest_structured_date,
            'repaired': bool(state.get('repaired')),
            'validation_error_count': len(state.get('validation_errors') or []),
            'recent_pain': bool(planning_metrics.get('recent_pain')),
            'plan_chars': len(final_answer),
        },
        tags=['telegram', 'next_session', 'langgraph', 'plan-memory', 'firestore'],
    )
    return {**state, 'planned_session_id': plan_id}

def build_next_session_graph():
    if StateGraph is None:
        return None

    def load_context(state: NextSessionState) -> NextSessionState:
        client_id = int(state['client_id'])
        timeline = get_training_timeline(client_id)
        training_memory = build_training_memory(client_id)
        latest_session_context = build_latest_session_context(client_id)
        trace_tool_event(
            'next_session_load_context',
            inputs=safe_trace_metadata('/next_session', state.get('chat_id'), client_id, state.get('client')),
            outputs={
                'timeline_keys': sorted(timeline.keys()),
                'memory_chars': len(training_memory),
                'latest_session_context_chars': len(latest_session_context),
            },
            tags=['telegram', 'next_session', 'langgraph'],
        )
        return {
            **state,
            'timeline': timeline,
            'training_memory': training_memory,
            'latest_session_context': latest_session_context,
        }

    def structured_planning_snapshot(state: NextSessionState) -> NextSessionState:
        structured_planning = build_structured_planning_context(int(state['client_id']))
        trace_tool_event(
            'next_session_structured_planning_snapshot',
            inputs=safe_trace_metadata('/next_session', state.get('chat_id'), state['client_id'], state.get('client')),
            outputs={
                'structured_planning_context_chars': len(structured_planning.get('text') or ''),
                'planning_metrics': structured_planning.get('metrics') or {},
            },
            tags=['telegram', 'next_session', 'langgraph', 'structured-memory'],
        )
        return {
            **state,
            'structured_planning_context': structured_planning.get('text') or '',
            'planning_metrics': structured_planning.get('metrics') or {},
        }

    def generate_plan(state: NextSessionState) -> NextSessionState:
        prompt = build_next_session_prompt(
            state['client'],
            state['training_memory'],
            state['latest_session_context'],
            state.get('structured_planning_context') or '',
        )
        answer = get_claude_response(
            PT_SYSTEM_PROMPT,
            prompt,
            max_tokens=state['max_tokens'],
            history=state.get('history') or [],
            trace_name='langgraph_next_session_generate',
            trace_metadata=safe_trace_metadata('/next_session', state.get('chat_id'), state['client_id'], state['client'], extra={'graph_node': 'generate_plan'}),
            trace_tags=['telegram', 'next_session', 'langgraph', 'generate'],
        )
        return {**state, 'answer': answer, 'final_answer': answer}

    def validate_plan(state: NextSessionState) -> NextSessionState:
        errors = validate_next_session_answer(
            state.get('answer') or '',
            state['client'],
            state.get('timeline') or {},
            state.get('planning_metrics') or {},
        )
        trace_tool_event(
            'next_session_validate_plan',
            inputs=safe_trace_metadata('/next_session', state.get('chat_id'), state['client_id'], state['client']),
            outputs={'passed': not errors, 'errors': errors},
            tags=['telegram', 'next_session', 'langgraph', 'validation'],
        )
        return {**state, 'validation_errors': errors}

    def repair_plan(state: NextSessionState) -> NextSessionState:
        repair_prompt = f"""Repair the next-session plan below for {state['client']['name']}.

Validation errors:
{json.dumps(state.get('validation_errors') or [], indent=2)}

Rules:
- Keep the same required structure.
- Correct only the issues named by validation.
- Use the training memory and latest session context as source of truth.
- Do not invent missed sessions.
- Ensure the latest logged date and next planned date are explicit when available.
- If structured planning intelligence reports pain/risk flags, acknowledge them.
- If reusing the latest exercise list, explicitly justify why that repeat is correct.

TRAINING MEMORY
{state.get('training_memory', '')}
{state.get('structured_planning_context', '')}
{state.get('latest_session_context', '')}

PLAN TO REPAIR
{state.get('answer', '')}"""
        repaired = get_claude_response(
            PT_SYSTEM_PROMPT,
            repair_prompt,
            max_tokens=state['max_tokens'],
            history=[],
            trace_name='langgraph_next_session_repair',
            trace_metadata=safe_trace_metadata('/next_session', state.get('chat_id'), state['client_id'], state['client'], extra={'graph_node': 'repair_plan', 'validation_errors': '; '.join(state.get('validation_errors') or [])}),
            trace_tags=['telegram', 'next_session', 'langgraph', 'repair'],
        )
        return {**state, 'answer': repaired, 'final_answer': repaired, 'repaired': True}

    def should_repair(state: NextSessionState) -> str:
        if state.get('validation_errors') and not state.get('repaired'):
            return 'repair_plan'
        return 'finalize'

    def finalize(state: NextSessionState) -> NextSessionState:
        final_answer = state.get('final_answer') or state.get('answer') or ''
        if state.get('validation_errors') and state.get('repaired'):
            post_repair_errors = validate_next_session_answer(
                final_answer,
                state['client'],
                state.get('timeline') or {},
                state.get('planning_metrics') or {},
            )
            if post_repair_errors:
                final_answer = (
                    final_answer.rstrip()
                    + "\n\nPlanning note: validation still flagged "
                    + "; ".join(post_repair_errors)
                    + ". Please review before using this session."
                )
        return {**state, 'final_answer': final_answer}

    def save_plan_memory(state: NextSessionState) -> NextSessionState:
        return save_planned_session(state)

    graph = StateGraph(NextSessionState)
    graph.add_node('load_context', load_context)
    graph.add_node('structured_planning_snapshot', structured_planning_snapshot)
    graph.add_node('generate_plan', generate_plan)
    graph.add_node('validate_plan', validate_plan)
    graph.add_node('repair_plan', repair_plan)
    graph.add_node('finalize', finalize)
    graph.add_node('save_plan_memory', save_plan_memory)
    graph.add_edge(START, 'load_context')
    graph.add_edge('load_context', 'structured_planning_snapshot')
    graph.add_edge('structured_planning_snapshot', 'generate_plan')
    graph.add_edge('generate_plan', 'validate_plan')
    graph.add_conditional_edges('validate_plan', should_repair, {'repair_plan': 'repair_plan', 'finalize': 'finalize'})
    graph.add_edge('repair_plan', 'finalize')
    graph.add_edge('finalize', 'save_plan_memory')
    graph.add_edge('save_plan_memory', END)
    return graph.compile()

NEXT_SESSION_GRAPH = build_next_session_graph()

def run_next_session_workflow(chat_id: int, client_id: int, client: dict, user_text: str, max_tokens: int, history: list) -> dict:
    state = {
        'chat_id': chat_id,
        'client_id': client_id,
        'client': client,
        'user_text': user_text,
        'max_tokens': max_tokens,
        'history': history or [],
        'training_memory': '',
        'latest_session_context': '',
        'structured_planning_context': '',
        'planning_metrics': {},
        'timeline': {},
        'answer': '',
        'final_answer': '',
        'validation_errors': [],
        'repaired': False,
        'planned_session_id': 0,
    }
    if NEXT_SESSION_GRAPH is None:
        training_memory = build_training_memory(client_id)
        latest_session_context = build_latest_session_context(client_id)
        structured_planning = build_structured_planning_context(client_id)
        prompt = build_next_session_prompt(
            client,
            training_memory,
            latest_session_context,
            structured_planning.get('text') or '',
        )
        answer = get_claude_response(
            PT_SYSTEM_PROMPT,
            prompt,
            max_tokens=max_tokens,
            history=history,
            trace_name='telegram_next_session',
            trace_metadata=safe_trace_metadata('/next_session', chat_id, client_id, client, extra={'graph_fallback': True}),
            trace_tags=['telegram', 'next_session', 'planning'],
        )
        fallback_state = {
            **state,
            'training_memory': training_memory,
            'latest_session_context': latest_session_context,
            'structured_planning_context': structured_planning.get('text') or '',
            'planning_metrics': structured_planning.get('metrics') or {},
            'answer': answer,
            'final_answer': answer,
        }
        return save_planned_session(fallback_state)
    return NEXT_SESSION_GRAPH.invoke(state)

# ---------- Claude ----------

def get_claude_response(
    system_prompt: str,
    user_message: str,
    max_tokens: int = 1024,
    history: list = None,
    trace_name: str = 'pt_deck_ai_response',
    trace_metadata: dict = None,
    trace_tags: list = None,
) -> str:
    api_key = os.getenv('OPENROUTER_API_KEY')
    if not api_key:
        return "[Error] OPENROUTER_API_KEY not set"
    try:
        messages = [{'role': 'system', 'content': system_prompt + current_runtime_context()}]
        if history:
            messages.extend(history)
        messages.append({'role': 'user', 'content': user_message})

        headers = {
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
            'HTTP-Referer': 'https://pt-deck.run.app',
        }
        payload = {
            'model': 'anthropic/claude-sonnet-4',
            'messages': messages,
            'max_tokens': max(256, min(max_tokens, 8192)),
            'temperature': 0.7,
        }
        metadata = trace_metadata or {}
        metadata.setdefault('model', payload['model'])
        metadata.setdefault('history_messages', len(history or []))
        trace_input = build_ai_trace_input(
            system_prompt=system_prompt,
            user_message=user_message,
            messages=messages,
            payload=payload,
            metadata=metadata,
        )
        result = traced_openrouter_call(
            trace_name=trace_name,
            trace_input=trace_input,
            payload=payload,
            headers=headers,
            tags=trace_tags or [],
        )
        if not result.get('ok'):
            return f"[OpenRouter Error] {result.get('status_code')}: {sanitize_error_text(result.get('error_text', ''))}"
        content = result.get('content')
        if not content:
            return f"[Error] Unexpected response: {result}"
        return content
    except Exception as e:
        return f"[Error with OpenRouter] {str(e)}"

# ---------- Client Management Endpoints ----------

@app.route('/api/clients', methods=['GET'])
def list_clients():
    docs = db.collection('clients').stream()
    result = sorted([d.to_dict() for d in docs], key=lambda x: x.get('id', 0))
    return jsonify(result)

@app.route('/api/clients', methods=['POST'])
def create_client():
    data = request.json
    cid = next_id('clients')
    client_data = {
        'id': cid,
        'name': data.get('name'),
        'age': data.get('age'),
        'weight': data.get('weight'),
        'goals': data.get('goals'),
        'medical_notes': data.get('medical_notes'),
    }
    db.collection('clients').document(str(cid)).set(client_data)
    return jsonify({'id': cid}), 201

@app.route('/api/clients/<int:client_id>', methods=['GET'])
def get_client(client_id):
    client = get_client_doc(client_id)
    if not client:
        return jsonify({'error': 'Client not found'}), 404
    return jsonify(client)

@app.route('/api/clients/<int:client_id>', methods=['PATCH'])
def update_client(client_id):
    client = get_client_doc(client_id)
    if not client:
        return jsonify({'error': 'Client not found'}), 404
    data = request.json
    allowed = {'name', 'age', 'weight', 'goals', 'medical_notes'}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        return jsonify({'error': 'No valid fields provided'}), 400
    db.collection('clients').document(str(client_id)).update(updates)
    return jsonify({'updated': list(updates.keys())})

@app.route('/api/clients/<int:client_id>', methods=['DELETE'])
def delete_client(client_id):
    client = get_client_doc(client_id)
    if not client:
        return jsonify({'error': 'Client not found'}), 404
    delete_client_data(client_id)
    return jsonify({'deleted': client_id})

# ---------- Feedback Endpoints ----------

@app.route('/api/feedback/<int:client_id>', methods=['GET'])
def get_feedback(client_id):
    docs = db.collection('feedback').where('client_id', '==', client_id).stream()
    result = sorted([d.to_dict() for d in docs], key=lambda x: x.get('date', ''), reverse=True)
    return jsonify(result)

@app.route('/api/feedback/<int:client_id>', methods=['POST'])
def add_feedback(client_id):
    data = request.json
    date_str = data.get('date') or datetime.now().date().isoformat()
    fid = next_id('feedback')
    feedback_data = {
        'id': fid,
        'client_id': client_id,
        'date': date_str,
        'notes': data.get('notes'),
    }
    db.collection('feedback').document(str(fid)).set(feedback_data)
    return jsonify({'id': fid}), 201

# ---------- Workout Log Endpoints ----------

@app.route('/api/workout_logs/<int:client_id>', methods=['GET'])
def get_workout_logs(client_id):
    docs = db.collection('workout_logs').where('client_id', '==', client_id).stream()
    result = sorted([d.to_dict() for d in docs], key=lambda x: x.get('date', ''), reverse=True)
    return jsonify(result)

# ---------- AI Chat Endpoints ----------

@app.route('/api/message', methods=['POST'])
def chat_message():
    data = request.json
    client_id = data.get('client_id')
    message = data.get('message')
    max_tokens = int(data.get('max_tokens', 1024))
    if not message:
        return jsonify({'error': 'No message provided'}), 400
    client = get_client_doc(client_id) if client_id else None
    system = PT_SYSTEM_PROMPT + build_client_context(client_id)
    response = get_claude_response(
        system,
        message,
        max_tokens=max_tokens,
        trace_name='api_chat_message',
        trace_metadata=safe_trace_metadata('api_message', client_id=client_id, client=client),
        trace_tags=['api', 'chat'],
    )
    return jsonify({'reply': response})

@app.route('/api/routine/generate', methods=['POST'])
def generate_routine():
    data = request.json
    client_id = data.get('client_id')
    duration = data.get('duration', '4 weeks')
    focus = data.get('focus', 'general fitness')
    max_tokens = int(data.get('max_tokens', 2048))
    training_memory = build_training_memory(client_id)
    client = get_client_doc(client_id) if client_id else None
    prompt = f"""Generate a detailed {duration} training program focused on {focus}.

Use the training memory below as the source of truth. If a recent routine exists, build from it instead of starting over.
Carry forward exercises, loads, limitations, wins, and feedback that are still relevant.
Generate the next training block, not a duplicate of the previous plan.
Only hold the same structure when the logs/feedback justify it; otherwise change appropriate variables such as exercise variation, order, volume, intensity, tempo, rest, density, conditioning method, or recovery emphasis.
Include specific changes from the previous routine.

Format as JSON:
{{
  "program_name": "string",
  "duration": "string",
  "weekly_schedule": [
    {{
      "day": "Monday",
      "focus": "Strength",
      "exercises": [
        {{"name": "Exercise", "sets": 3, "reps": "8-10", "rest": "2 min", "notes": "Cue"}}
      ]
    }}
  ],
  "progression": "Brief progression scheme",
  "changes_from_previous": ["specific programming change", "specific programming change", "specific programming change"],
  "nutrition_notes": "General macro guidance"
}}

{training_memory}"""
    response = get_claude_response(
        PT_SYSTEM_PROMPT,
        prompt,
        max_tokens=max_tokens,
        trace_name='api_generate_routine',
        trace_metadata=safe_trace_metadata(
            'api_routine_generate',
            client_id=client_id,
            client=client,
            extra={'duration': duration, 'focus': focus},
        ),
        trace_tags=['api', 'routine'],
    )
    return jsonify({'routine': response})

# ---------- Routine formatter ----------

def legacy_format_routine_for_telegram(routine_text: str) -> str:
    try:
        text = routine_text.strip()
        start = text.find('{')
        end = text.rfind('}')
        if start == -1 or end == -1 or end <= start:
            return routine_text
        text = text[start:end + 1]

        routine = json.loads(text)
        lines = []

        name = routine.get('program_name', 'Training Program')
        duration = routine.get('duration', '')
        header = f"🏋️ {name}"
        if duration:
            header += f"  |  {duration}"
        lines.append(header)
        lines.append('')

        for day in routine.get('weekly_schedule', []):
            day_name = day.get('day', 'Day')
            focus = day.get('focus', 'Training')
            exercises = day.get('exercises', [])
            lines.append(f"📅 {day_name} — {focus}")
            for ex in exercises:
                detail = f"{ex.get('sets', '?')} sets x {ex.get('reps', '?')} reps"
                rest = ex.get('rest', '')
                if rest:
                    detail += f", rest {rest}"
                lines.append(f"  • {ex.get('name', 'Exercise')}: {detail}")
                if ex.get('notes'):
                    lines.append(f"    {ex['notes']}")
            lines.append('')

        if routine.get('progression'):
            lines.append("📈 Progression plan")
            lines.append(routine['progression'])
            lines.append('')

        if routine.get('nutrition_notes'):
            lines.append("🥗 Nutrition tip")
            lines.append(routine['nutrition_notes'])

        return '\n'.join(lines).strip()

    except Exception:
        clean = routine_text.strip()
        for fence in ('```json\n', '```json', '```\n', '```'):
            if clean.startswith(fence):
                clean = clean[len(fence):]
                break
        if clean.endswith('```'):
            clean = clean[:-3]
        return clean.strip()

# ---------- Clean Telegram formatter ----------

def strip_markdown_for_telegram(text: str) -> str:
    """Keep Telegram output readable when parse_mode is not enabled."""
    if not text:
        return ""

    clean = str(text).strip()
    clean = re.sub(r"```(?:json)?\s*", "", clean, flags=re.IGNORECASE)
    clean = clean.replace("```", "")
    clean = re.sub(r"^\s{0,3}#{1,6}\s*", "", clean, flags=re.MULTILINE)
    clean = re.sub(r"\*\*(.*?)\*\*", r"\1", clean)
    clean = re.sub(r"__(.*?)__", r"\1", clean)
    clean = re.sub(r"(?<!\*)\*(?!\*)(.*?)\*(?<!\*)", r"\1", clean)
    clean = re.sub(r"`([^`]*)`", r"\1", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean)
    return clean.strip()

def humanize_key(key: str) -> str:
    return str(key).replace("_", " ").replace("-", " ").strip().title()

def extract_json_object(text: str):
    clean = strip_markdown_for_telegram(text)
    start = clean.find('{')
    end = clean.rfind('}')
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(clean[start:end + 1])
    except Exception:
        return None

def append_value_lines(lines: list, label: str, value, indent: str = ""):
    title = humanize_key(label)
    if value in (None, "", [], {}):
        return
    if isinstance(value, dict):
        lines.append(f"{indent}{title}:")
        for k, v in value.items():
            append_value_lines(lines, k, v, indent + "  ")
    elif isinstance(value, list):
        lines.append(f"{indent}{title}:")
        for item in value:
            if isinstance(item, dict):
                item_name = item.get("name") or item.get("exercise") or item.get("title")
                if item_name:
                    lines.append(f"{indent}- {item_name}")
                    for k, v in item.items():
                        if k not in {"name", "exercise", "title"}:
                            append_value_lines(lines, k, v, indent + "  ")
                else:
                    for k, v in item.items():
                        append_value_lines(lines, k, v, indent + "  ")
            else:
                lines.append(f"{indent}- {item}")
    else:
        lines.append(f"{indent}{title}: {value}")

def format_generic_json_for_telegram(data: dict) -> str:
    lines = []
    title = data.get("program_name") or data.get("program_title") or data.get("title") or "Training Program"
    lines.append(str(title))
    if data.get("duration"):
        lines.append(f"Duration: {data['duration']}")
    if data.get("schedule"):
        lines.append(f"Schedule: {data['schedule']}")
    if data.get("session_length"):
        lines.append(f"Session length: {data['session_length']}")
    lines.append("")

    skipped = {"program_name", "program_title", "title", "duration", "schedule", "session_length"}
    for key, value in data.items():
        if key not in skipped:
            append_value_lines(lines, key, value)
            lines.append("")
    return "\n".join(lines).strip()

def format_routine_for_telegram(routine_text: str) -> str:
    routine = extract_json_object(routine_text)
    if not routine:
        clean = strip_markdown_for_telegram(routine_text)
        stripped = clean.strip()
        # If it still looks like raw JSON after stripping, signal formatting failure
        if stripped.startswith('{') or ('"weekly_schedule"' in stripped and '"exercises"' in stripped):
            return ''
        return clean

    if 'weekly_schedule' not in routine:
        return format_generic_json_for_telegram(routine)

    lines = []
    name = routine.get('program_name') or routine.get('program_title') or 'Training Program'
    duration = routine.get('duration', '')
    header = str(name)
    if duration:
        header += f" | {duration}"
    lines.append(header)
    lines.append('')

    for day in routine.get('weekly_schedule', []):
        day_name = day.get('day', 'Day')
        focus = day.get('focus', 'Training')
        exercises = day.get('exercises', [])
        lines.append(f"{day_name} - {focus}")
        if not exercises:
            lines.append("  Rest / recovery day")
        for ex in exercises:
            detail_parts = []
            if ex.get('sets') is not None:
                detail_parts.append(f"{ex.get('sets')} sets")
            if ex.get('reps'):
                detail_parts.append(f"{ex.get('reps')} reps")
            if ex.get('rest') and str(ex.get('rest')).upper() != 'N/A':
                detail_parts.append(f"rest {ex.get('rest')}")

            detail = ", ".join(detail_parts)
            exercise_name = ex.get('name', 'Exercise')
            lines.append(f"  - {exercise_name}" + (f": {detail}" if detail else ""))
            if ex.get('notes'):
                lines.append(f"    Note: {ex['notes']}")
        lines.append('')

    if routine.get('progression'):
        lines.append("Progression plan")
        lines.append(str(routine['progression']))
        lines.append('')

    changes = routine.get('changes_from_previous') or routine.get('changes') or routine.get('plan_changes')
    if changes:
        lines.append("Changes from previous")
        if isinstance(changes, list):
            for item in changes:
                lines.append(f"- {item}")
        else:
            lines.append(str(changes))
        lines.append('')

    if routine.get('nutrition_notes'):
        lines.append("Nutrition notes")
        lines.append(str(routine['nutrition_notes']))

    return strip_markdown_for_telegram('\n'.join(lines))

# ---------- Telegram ----------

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
    {'command': 'today_session', 'description': 'Plan today\'s session (session not yet done)'},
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
        [button('Today\'s Session', 'cmd:today_session'), button('Next Session', 'cmd:next_session')],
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

def parse_track(text: str):
    """Parse /track Exercise | weight | sets | reps [| date: YYYY-MM-DD] — returns dict or None."""
    body = text[len('/track'):].strip()
    parts = [p.strip() for p in body.split('|', maxsplit=4)]
    if len(parts) < 3:
        return None

    # Extract optional date override from 5th field
    date_override = None
    if len(parts) == 5:
        date_field = parts[4]
        if re.search(r'date\s*:', date_field, re.IGNORECASE):
            date_str = re.sub(r'date\s*:\s*', '', date_field, flags=re.IGNORECASE).strip()
            date_override = parse_iso_date(date_str)
        parts = parts[:4]

    exercise = parts[0]
    weight_str = parts[1].strip()
    weight_lower = weight_str.lower()
    is_bodyweight = bool(re.search(r'\b(bw|bodyweight|body\s+weight)\b', weight_lower))
    numeric_match = re.search(r'\d+(?:\.\d+)?', weight_str)
    raw_value = float(numeric_match.group(0)) if numeric_match else 0.0
    if re.search(r'\blbs?\b|\bpounds?\b', weight_lower):
        weight = round(raw_value * 0.453592, 2)
        weight_unit = 'lbs'
    else:
        weight = raw_value
        weight_unit = 'kg'

    # sets and reps either as two parts or "4x8" in one part
    if len(parts) == 4:
        sets_str, reps_str = parts[2], parts[3]
    else:
        combined = parts[2]
        if 'x' in combined.lower():
            sp = combined.lower().split('x', 1)
            sets_str, reps_str = sp[0].strip(), sp[1].strip()
        else:
            sets_str, reps_str = combined, ''

    try:
        sets = int(sets_str)
    except ValueError:
        sets = 0
    try:
        reps = int(reps_str)
    except ValueError:
        reps = reps_str  # keep as string if not a plain number (e.g. "8-12")

    if not exercise:
        return None
    return {
        'exercise': exercise,
        'weight': weight,
        'weight_unit': weight_unit,
        'weight_raw': raw_value,
        'is_bodyweight': is_bodyweight,
        'sets': sets,
        'reps': reps,
        'date_override': date_override.isoformat() if date_override else None,
    }

CANCELLATION_REASON_MAP = {
    'weather': 'weather', 'heat': 'weather', 'cold': 'weather',
    'storm': 'weather', 'rain': 'weather', 'flood': 'weather',
    'illness': 'illness', 'sick': 'illness', 'unwell': 'illness', 'fever': 'illness',
    'injury': 'injury', 'hurt': 'injury',
    'travel': 'travel', 'away': 'travel', 'trip': 'travel',
    'pt': 'pt_unavailable', 'trainer': 'pt_unavailable', 'unavailable': 'pt_unavailable',
    'personal': 'personal', 'family': 'personal', 'emergency': 'personal',
    'no_show': 'no_show', 'noshow': 'no_show', 'skip': 'no_show', 'skipped': 'no_show',
}

CANCELLATION_REASON_LABELS = {
    'weather': 'Weather/Environmental',
    'illness': 'Illness',
    'injury': 'Injury',
    'travel': 'Travel',
    'pt_unavailable': 'PT Unavailable',
    'personal': 'Personal/Family',
    'no_show': 'No-Show (behavioral)',
    'unspecified': 'Unspecified',
}

def parse_miss_entry(text: str):
    body = text[len('/miss'):].strip()
    if not body:
        return None
    parts = [p.strip() for p in body.split('|')]
    first = parts[0].strip()
    date_override = None
    reason_raw = ''
    notes = ''
    parsed_date = parse_iso_date(first)
    if not parsed_date and len(first) <= 20:
        parsed_date = parse_log_entry_date(f"date: {first}")
    if parsed_date:
        date_override = parsed_date.isoformat()
        reason_raw = parts[1].strip().lower() if len(parts) > 1 else ''
        notes = parts[2].strip() if len(parts) > 2 else ''
    else:
        reason_raw = first.lower()
        notes = parts[1].strip() if len(parts) > 1 else ''
    reason_category = 'unspecified'
    for key, canonical in CANCELLATION_REASON_MAP.items():
        if key in reason_raw:
            reason_category = canonical
            break
    return {
        'date': date_override or datetime.now().date().isoformat(),
        'reason_category': reason_category,
        'reason_raw': reason_raw,
        'notes': notes,
    }

def coerce_client_field(field: str, value: str):
    if field == 'age':
        return int(value)
    if field == 'weight':
        v = value.strip()
        numeric = re.sub(r'[^0-9.]', '', v)
        try:
            return float(numeric) if numeric else v
        except ValueError:
            return v
    return value.strip()

def parse_session_entry(text: str):
    body = text[len('/session'):].strip()
    parts = [p.strip() for p in body.split('|')]
    if not parts or not parts[0]:
        return None

    entry = {
        'session_name': parts[0],
        'status': parts[1] if len(parts) > 1 and parts[1] else 'completed',
        'rpe': None,
        'notes': '',
    }
    notes = []
    for part in parts[2:]:
        lower = part.lower()
        if lower.startswith('rpe'):
            found = re.search(r'\d+(?:\.\d+)?', part)
            if found:
                entry['rpe'] = float(found.group(0))
            else:
                notes.append(part)
        else:
            notes.append(part)
    entry['notes'] = '; '.join(notes).strip()
    return entry

def format_client_profile(client: dict) -> str:
    if not client:
        return "No client selected."
    fields = [
        ('ID', client.get('id')),
        ('Name', client.get('name')),
        ('Age', client.get('age')),
        ('Weight', f"{client.get('weight')}kg" if client.get('weight') is not None else None),
        ('Goals', client.get('goals')),
        ('Medical Notes', client.get('medical_notes')),
        ('Schedule', client.get('schedule')),
        ('Equipment', client.get('equipment')),
        ('Training Level', client.get('level')),
        ('Injuries / Limitations', client.get('injuries')),
        ('Preferences', client.get('preferences')),
        ('Current Phase', client.get('phase')),
        ('Session Length', client.get('session_length')),
        ('Active Routine ID', client.get('active_routine_id')),
    ]
    lines = ["Client Profile"]
    for label, value in fields:
        if value not in (None, ''):
            lines.append(f"{label}: {value}")
    return "\n".join(lines)

def get_cached_next_session_plan(client_id: int, within_seconds: int = 90):
    """Return the most recent next-session plan if generated within the cooldown window, else None."""
    docs = list(db.collection('planned_sessions').where('client_id', '==', client_id).stream())
    if not docs:
        return None
    plans = sorted([d.to_dict() for d in docs], key=lambda x: x.get('created_at', ''), reverse=True)
    latest = plans[0] if plans else None
    if not latest or not latest.get('created_at') or not latest.get('plan_text'):
        return None
    try:
        created = datetime.fromisoformat(latest['created_at'])
        if (datetime.now() - created).total_seconds() < within_seconds:
            return latest
    except (ValueError, TypeError):
        pass
    return None

def get_active_client_or_reply(chat_id: int):
    client_id = get_active_client(chat_id)
    if not client_id:
        send_telegram_message(chat_id, 'No client selected. Use /select <id> first.')
        return None, None
    client = get_client_doc(client_id)
    if not client:
        send_telegram_message(chat_id, 'Client not found.')
        return None, None
    return client_id, client

# ---------- LangChain tool surface ----------

@tool
def lc_get_client_profile(client_id: int) -> dict:
    """Return the stored profile for a PT Deck client by numeric client ID."""
    return get_client_doc(int(client_id)) or {}

@tool
def lc_get_training_timeline(client_id: int) -> dict:
    """Return schedule, adherence, logged dates, and next planned session context."""
    return get_training_timeline(int(client_id))

@tool
def lc_get_recent_training_memory(client_id: int) -> str:
    """Return compact planning memory from routines, feedback, session logs, and workout logs."""
    return build_training_memory(int(client_id))

@tool
def lc_get_latest_session_context(client_id: int) -> str:
    """Return same-date latest session entries so planning uses the latest completed workout."""
    return build_latest_session_context(int(client_id))

LANGCHAIN_PT_TOOLS = [
    lc_get_client_profile,
    lc_get_training_timeline,
    lc_get_recent_training_memory,
    lc_get_latest_session_context,
]

@app.route('/telegram/webhook', methods=['POST'])
def telegram_webhook():
    if not TELEGRAM_TOKEN:
        return 'TOKEN NOT SET', 500
    if not is_valid_telegram_webhook():
        return 'forbidden', 403

    update = request.get_json(silent=True) or {}
    callback = update.get('callback_query')
    if callback:
        answer_callback_query(callback['id'])
        msg = callback.get('message', {})
        chat_id = msg.get('chat', {}).get('id')
        text = callback_to_text(callback.get('data', 'cmd:menu'))
    else:
        if 'message' not in update:
            return 'ok'
        msg = update['message']
        chat_id = msg['chat']['id']
        text = msg.get('text', '').strip()
    text = normalize_incoming_text(text)

    if not chat_id:
        return 'ok'

    # ---- Access control ----
    if not is_authorized(chat_id):
        send_telegram_message(
            chat_id,
            f"⛔ Access denied.\nYour chat ID is {chat_id}.\nShare it with the bot owner to get access."
        )
        return 'ok'

    # ---- Non-text message types (voice, photo, etc.) ----
    if not text and not callback:
        msg_type = next((t for t in ('voice', 'audio', 'video', 'photo', 'document', 'sticker') if t in msg), None)
        if msg_type:
            send_telegram_message(chat_id, 'Voice and media messages are not supported. Please type your session notes as text.')
        return 'ok'

    if callback and callback.get('data', '').startswith('select:'):
        cid = int(callback['data'].split(':', 1)[1])
        client = get_client_doc(cid)
        if not client:
            send_telegram_message(chat_id, f'Client {cid} not found.', reply_markup=main_menu_markup())
            return 'ok'
        set_active_client(chat_id, cid)
        clear_history(chat_id)
        send_telegram_message(
            chat_id,
            f'✅ Selected: {client["name"]}.\n\nChoose your next coaching action:',
            reply_markup=active_client_menu_markup()
        )
        return 'ok'

    # /start and /menu
    if text.startswith('/start') or text.startswith('/menu'):
        client_id = get_active_client(chat_id)
        client = get_client_doc(client_id) if client_id else None
        if client:
            reply = f"Active client: {client.get('name')}\n\nChoose your next coaching action:"
            send_telegram_message(chat_id, reply, reply_markup=active_client_menu_markup())
        else:
            send_telegram_message(chat_id, "Welcome to PT Deck.\n\nChoose an action:", reply_markup=main_menu_markup())
        return 'ok'

    # /help
    if text.startswith('/help'):
        current_tokens = SESSION_TOKENS.get(chat_id, DEFAULT_TOKENS)
        owner_cmds = "\n/allow <chat_id> — authorize a user\n/revoke <chat_id> — remove access" if is_owner(chat_id) else ""
        reply = (
            "PT Deck Bot — Commands\n\n"
            "CLIENT MANAGEMENT\n"
            "/clients — list all clients\n"
            "/select <id> — set active client\n"
            "/add_client Name, Age, Weight, Goals, Notes\n"
            "/edit <field> <value> — update active client\n"
            "  fields: name, age, weight, goals, notes, schedule, equipment, level, injuries, preferences, phase, session_length\n"
            "/client_profile — show active client profile\n"
            "/set_schedule <days> — update active client schedule\n"
            "/delete_client <id> confirm — permanently delete client\n\n"
            "SESSION LOGGING\n"
            "/log <notes> — log a session note\n"
            "/session Name | status | RPE 7 | notes — structured session log\n"
            "/track Exercise | weight | sets | reps — log workout data\n"
            "  e.g. /track Squat | 100kg | 4 | 6\n"
            "  retroactive: /track Squat | 100kg | 4 | 6 | date: 2026-07-01\n"
            "/miss reason [| notes] — log a cancelled session\n"
            "  reasons: weather, illness, injury, travel, pt, personal, no_show\n"
            "  e.g. /miss weather | gym closed due to heat\n\n"
            "PROGRESS & ROUTINES\n"
            "/feedback — view logged notes for active client\n"
            "/progress — view workout log + recent notes\n"
            "/memory — show planning context used by the bot\n"
            "/active_routine [id|latest|clear] — view or set active plan\n"
            "/routine [duration] — generate a training program\n"
            "/my_routine — retrieve last saved routine\n\n"
            "/today_session — plan today's session (use this before a session, not /next_session)\n"
            "/next_session — plan the next workout from memory\n"
            "/adjust <instruction> — modify the current plan intelligently\n"
            "/review [week|month] — summarize progress and next focus\n\n"
            "SESSION\n"
            "/reset — clear session (data stays safe)\n"
            "/tokens <n> — set max response length (256–4096)\n"
            f"  current: {current_tokens}"
            + (f"\n\nOWNER COMMANDS{owner_cmds}" if owner_cmds else "")
        )
        reply += "\n\nNEW INTELLIGENCE COMMANDS\n/client_brain - summarize client state, risks, plan adherence, and next priorities\n/setup_commands - sync Telegram command menu (owner only)"
        send_telegram_message(chat_id, reply)
        return 'ok'

    # /setup_commands
    if text.startswith('/setup_commands'):
        if not is_owner(chat_id):
            send_telegram_message(chat_id, 'Owner only command.')
            return 'ok'
        ok = sync_telegram_commands()
        send_telegram_message(
            chat_id,
            'Telegram command menu synced.' if ok else 'Telegram command menu sync failed. Check bot token/network.',
            reply_markup=main_menu_markup(),
        )
        return 'ok'

    # /agent_status
    if text.startswith('/agent_status'):
        tracing_enabled = os.getenv('LANGSMITH_TRACING', '').lower() == 'true'
        langsmith_key_set = bool(os.getenv('LANGSMITH_API_KEY'))
        project = os.getenv('LANGSMITH_PROJECT', 'default')
        tool_names = [getattr(t, 'name', getattr(t, '__name__', 'tool')) for t in LANGCHAIN_PT_TOOLS]
        reply = (
            "PT Deck Agent Integration Status\n"
            f"LangSmith tracing: {'on' if tracing_enabled else 'off'}\n"
            f"LangSmith API key: {'set' if langsmith_key_set else 'not set'}\n"
            f"LangSmith project: {project}\n"
            f"Prompt tracing: {'full prompts' if LANGSMITH_TRACE_PROMPTS else 'metadata/previews only'}\n"
            f"LangChain tools: {', '.join(tool_names)}\n"
            f"LangGraph /log ingestion: {'active' if LOG_INGESTION_GRAPH is not None else 'fallback mode'}\n"
            f"LangGraph /next_session: {'active' if NEXT_SESSION_GRAPH is not None else 'fallback mode'}"
        )
        send_telegram_message(chat_id, reply, reply_markup=active_client_menu_markup())
        return 'ok'

    # /allow (owner only)
    if text.startswith('/allow'):
        if not is_owner(chat_id):
            send_telegram_message(chat_id, '⛔ Owner only command.')
            return 'ok'
        parts = text.split()
        if len(parts) != 2 or not parts[1].lstrip('-').isdigit():
            send_telegram_message(chat_id, 'Usage: /allow <chat_id>')
            return 'ok'
        target = parts[1]
        db.collection('whitelist').document(target).set({
            'chat_id': int(target),
            'added_at': datetime.now().isoformat(),
        })
        send_telegram_message(chat_id, f'✅ User {target} authorized.')
        return 'ok'

    # /revoke (owner only)
    if text.startswith('/revoke'):
        if not is_owner(chat_id):
            send_telegram_message(chat_id, '⛔ Owner only command.')
            return 'ok'
        parts = text.split()
        if len(parts) != 2 or not parts[1].lstrip('-').isdigit():
            send_telegram_message(chat_id, 'Usage: /revoke <chat_id>')
            return 'ok'
        target = parts[1]
        if target == BOT_OWNER_ID:
            send_telegram_message(chat_id, "❌ Can't revoke the owner.")
            return 'ok'
        db.collection('whitelist').document(target).delete()
        send_telegram_message(chat_id, f'✅ Access revoked for {target}.')
        return 'ok'

    # /tokens
    if text.startswith('/tokens'):
        parts = text.split()
        if len(parts) != 2 or not parts[1].isdigit():
            current = SESSION_TOKENS.get(chat_id, DEFAULT_TOKENS)
            send_telegram_message(chat_id, f'Current max tokens: {current}\nUsage: /tokens <number> (256–4096)')
            return 'ok'
        n = int(parts[1])
        if n < 256 or n > 4096:
            send_telegram_message(chat_id, '❌ Value must be between 256 and 4096.')
            return 'ok'
        SESSION_TOKENS[chat_id] = n
        send_telegram_message(chat_id, f'✅ Max tokens set to {n}.')
        return 'ok'

    # /reset
    if text.startswith('/reset'):
        clear_active_client(chat_id)
        clear_history(chat_id)
        SESSION_TOKENS.pop(chat_id, None)
        send_telegram_message(
            chat_id,
            "🔄 Session cleared.\nYour clients and all logged data are safe.\nUse /clients then /select <id> to continue."
        )
        return 'ok'

    # /clients
    if text.startswith('/clients'):
        docs = db.collection('clients').stream()
        clients = sorted([d.to_dict() for d in docs], key=lambda x: x.get('id', 0))
        if not clients:
            send_telegram_message(chat_id, 'No clients yet. Use /add_client to add one.', reply_markup=main_menu_markup())
        else:
            reply = 'Clients:\n' + '\n'.join([f"  {c['id']}: {c['name']}" for c in clients])
            send_telegram_message(chat_id, reply, reply_markup=clients_markup(clients))
        return 'ok'

    # /select
    if text.startswith('/select'):
        parts = text.split()
        if len(parts) != 2 or not parts[1].isdigit():
            send_telegram_message(chat_id, 'Usage: /select <client_id>')
            return 'ok'
        cid = int(parts[1])
        client = get_client_doc(cid)
        if not client:
            send_telegram_message(chat_id, f'Client {cid} not found.')
            return 'ok'
        set_active_client(chat_id, cid)
        clear_history(chat_id)
        send_telegram_message(chat_id, f'✅ Selected: {client["name"]}. Conversation context reset.')
        return 'ok'

    # /add_client
    if text.startswith('/add_client'):
        try:
            parts = text.split(' ', 1)
            if len(parts) < 2:
                send_telegram_message(chat_id, 'Usage: /add_client Name, Age, Weight, Goals, Medical Notes\nWeight can be a number (65) or "Unknown".')
                return 'ok'
            info = [p.strip() for p in parts[1].split(',')]
            if len(info) < 2:
                send_telegram_message(chat_id, 'Usage: /add_client Name, Age, Weight, Goals, Medical Notes')
                return 'ok'
            name = info[0]
            try:
                age = int(info[1])
            except ValueError:
                send_telegram_message(chat_id, '❌ Age must be a whole number (e.g. 30).')
                return 'ok'
            weight_str = info[2].strip() if len(info) > 2 else ''
            numeric_weight = re.sub(r'[^0-9.]', '', weight_str)
            try:
                weight = float(numeric_weight) if numeric_weight else None
            except ValueError:
                weight = None
            weight_display = f"{weight}kg" if weight is not None else (weight_str or 'not set')
            goals = info[3] if len(info) > 3 else ''
            medical_notes = info[4] if len(info) > 4 else ''
            cid = next_id('clients')
            db.collection('clients').document(str(cid)).set({
                'id': cid, 'name': name, 'age': age,
                'weight': weight, 'goals': goals, 'medical_notes': medical_notes,
            })
            send_telegram_message(
                chat_id,
                f'✅ Client added!\nID: {cid} | {name}, {age}y, {weight_display}\nGoals: {goals}\n\nUse /select {cid} to start coaching.'
            )
        except Exception as e:
            send_telegram_message(chat_id, f'❌ Error: {str(e)}')
        return 'ok'

    # /edit
    if text.startswith('/edit'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ No client selected. Use /select <id> first.')
            return 'ok'
        client = get_client_doc(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found.')
            return 'ok'
        parts = text.split(' ', 2)
        if len(parts) < 3:
            send_telegram_message(chat_id, 'Usage: /edit <field> <value>\nFields: name, age, weight, goals, notes')
            return 'ok'
        field_alias = parts[1].lower()
        value_str = parts[2].strip()
        if field_alias not in EDIT_FIELD_MAP:
            send_telegram_message(chat_id, f'❌ Unknown field. Valid fields: {", ".join(EDIT_FIELD_MAP.keys())}')
            return 'ok'
        field = EDIT_FIELD_MAP[field_alias]
        try:
            value = coerce_client_field(field, value_str)
        except ValueError:
            send_telegram_message(chat_id, f'❌ Invalid value for {field_alias}.')
            return 'ok'
        db.collection('clients').document(str(client_id)).update({field: value})
        send_telegram_message(chat_id, f'✅ Updated {field_alias} → {value} for {client["name"]}.')
        return 'ok'

    # /client_profile
    if text.startswith('/client_profile') or text.startswith('/profile'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        send_telegram_message(chat_id, format_client_profile(client), reply_markup=active_client_menu_markup())
        return 'ok'

    # /set_schedule
    if text.startswith('/set_schedule'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        parts = text.split(' ', 1)
        if len(parts) < 2 or not parts[1].strip():
            send_telegram_message(chat_id, 'Usage: /set_schedule Monday, Wednesday, Friday')
            return 'ok'
        schedule = parts[1].strip()
        db.collection('clients').document(str(client_id)).update({'schedule': schedule})
        send_telegram_message(chat_id, f'✅ Schedule updated for {client["name"]}: {schedule}')
        return 'ok'

    # /delete_client
    if text.startswith('/delete_client'):
        parts = text.split()
        if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() != 'confirm':
            send_telegram_message(chat_id, 'Usage: /delete_client <id> confirm\n⚠️ This permanently deletes the client and all their data.')
            return 'ok'
        cid = int(parts[1])
        client = get_client_doc(cid)
        if not client:
            send_telegram_message(chat_id, f'Client {cid} not found.')
            return 'ok'
        name = client['name']
        delete_client_data(cid)
        send_telegram_message(chat_id, f'✅ {name} and all their data have been deleted.')
        return 'ok'

    # /feedback
    if text.startswith('/feedback'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ No client selected. Use /select <id> first.')
            return 'ok'
        client = get_client_doc(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found.')
            return 'ok'
        docs = list(db.collection('feedback').where('client_id', '==', client_id).stream())
        entries = sorted([d.to_dict() for d in docs], key=lambda x: x.get('date', ''), reverse=True)[:10]
        if not entries:
            send_telegram_message(chat_id, f'No feedback logged for {client["name"]} yet.\nUse /log <notes> to add one.')
        else:
            lines = [f"📋 Feedback — {client['name']}\n"]
            for e in entries:
                lines.append(f"📅 {e['date']}")
                lines.append(f"   {clean_note_for_display(e['notes'])}\n")
            send_telegram_message(chat_id, '\n'.join(lines).strip())
        return 'ok'

    # /log
    if text.startswith('/log'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ No client selected. Use /select <id> first.')
            return 'ok'
        client = get_client_doc(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found.')
            return 'ok'
        entries = split_log_entries(text)
        if not entries:
            send_telegram_message(chat_id, 'Usage: /log <session notes>')
            return 'ok'
        today = datetime.now().date().isoformat()
        log_state = run_log_ingestion_workflow(entries, today)
        for item in log_state['items']:
            fid = next_id('feedback')
            item_with_entry = {**item, 'entered_at': today}
            db.collection('feedback').document(str(fid)).set({
                'id': fid,
                'client_id': client_id,
                'date': item['stored_date'],
                'notes': item['notes'],
                'created_at': datetime.now().isoformat(),
                'entered_at': today,
                'structured': item.get('structured', {}),
                'schema_version': 2,
            })
            trace_tool_event(
                'telegram_log_saved',
                inputs=safe_trace_metadata('/log', chat_id, client_id, client),
                outputs={
                    'feedback_id': fid,
                    'stored_date': item['stored_date'],
                    'entered_at': today,
                    'date_extracted_from_text': item['date_extracted_from_text'],
                    'note_chars': len(item['notes']),
                    'session_type': item.get('structured', {}).get('session_type'),
                    'exercise_count': len(item.get('structured', {}).get('exercises', [])),
                    'has_pain': item.get('structured', {}).get('has_pain'),
                    'has_load_data': item.get('structured', {}).get('has_load_data'),
                },
                tags=['telegram', 'log', 'firestore'],
            )
            try:
                insight_text = generate_client_insight(client, item['notes'], item['stored_date'])
                if insight_text:
                    iid = next_id('client_insights')
                    db.collection('client_insights').document(str(iid)).set({
                        'id': iid,
                        'client_id': client_id,
                        'date': item['stored_date'],
                        'insight': insight_text,
                        'source_feedback_id': fid,
                        'created_at': datetime.now().isoformat(),
                    })
            except Exception:
                pass

            comparison = compare_completed_log_to_plan(client_id, fid, item_with_entry)
            if comparison:
                trace_tool_event(
                    'plan_vs_completed_comparison_saved',
                    inputs=safe_trace_metadata('/log', chat_id, client_id, client),
                    outputs={
                        'comparison_id': comparison.get('id'),
                        'planned_session_id': comparison.get('planned_session_id'),
                        'feedback_id': fid,
                        'completed_date': comparison.get('completed_date'),
                        'adherence': comparison.get('adherence'),
                        'match_ratio': comparison.get('match_ratio'),
                        'matched_count': len(comparison.get('matched_exercises') or []),
                        'missing_count': len(comparison.get('missing_planned_exercises') or []),
                        'extra_count': len(comparison.get('extra_completed_exercises') or []),
                        'completed_had_pain': comparison.get('completed_had_pain'),
                    },
                    tags=['telegram', 'log', 'plan-comparison', 'firestore'],
                )
        suffix = f"{len(entries)} notes" if len(entries) > 1 else "1 note"
        unique_dates = log_state['date_summary']
        date_summary = ", ".join(unique_dates)
        entered_note = "" if unique_dates == [today] else f"\nEntered today: {today}"
        send_telegram_message(chat_id, f'✅ Logged {suffix} for {client["name"]} on {date_summary}.{entered_note}')
        return 'ok'

    # /session
    if text.startswith('/session'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        parsed = parse_session_entry(text)
        if not parsed:
            send_telegram_message(chat_id, 'Usage: /session Session name | completed | RPE 7 | notes')
            return 'ok'
        today = datetime.now().date().isoformat()
        sid = next_id('session_logs')
        session_data = {
            'id': sid,
            'client_id': client_id,
            'date': today,
            'session_name': parsed['session_name'],
            'status': parsed['status'],
            'rpe': parsed['rpe'],
            'notes': parsed['notes'],
            'created_at': datetime.now().isoformat(),
        }
        db.collection('session_logs').document(str(sid)).set(session_data)

        feedback_note = (
            f"Structured session log - {parsed['session_name']}: "
            f"status={parsed['status']}; "
            f"rpe={parsed['rpe'] if parsed['rpe'] is not None else 'not recorded'}; "
            f"notes={parsed['notes'] or 'none'}"
        )
        fid = next_id('feedback')
        db.collection('feedback').document(str(fid)).set({
            'id': fid,
            'client_id': client_id,
            'date': today,
            'notes': feedback_note,
        })
        send_telegram_message(chat_id, f'✅ Session logged for {client["name"]}: {parsed["session_name"]}')
        return 'ok'

    # /track
    if text.startswith('/track'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ No client selected. Use /select <id> first.')
            return 'ok'
        client = get_client_doc(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found.')
            return 'ok'
        parsed = parse_track(text)
        if not parsed:
            send_telegram_message(chat_id, 'Usage: /track Exercise | weight | sets | reps\ne.g. /track Squat | 100kg | 4 | 6\nor: /track Squat | 100 | 4x6\nOptional date: /track Squat | 100kg | 4 | 6 | date: 2026-07-01')
            return 'ok'
        if parsed['weight'] == 0.0 and not parsed.get('is_bodyweight'):
            send_telegram_message(chat_id,
                f"⚠️ Weight couldn't be parsed for '{parsed['exercise']}'.\n"
                "Check format: /track Exercise | 20kg | 3 | 10\n"
                "For bodyweight: /track Push-Up | BW | 3 | 10")
            return 'ok'
        log_date = parsed.get('date_override') or datetime.now().date().isoformat()
        today = datetime.now().date().isoformat()
        lid = next_id('workout_logs')
        db.collection('workout_logs').document(str(lid)).set({
            'id': lid,
            'client_id': client_id,
            'date': log_date,
            'exercise': parsed['exercise'],
            'weight': parsed['weight'],
            'sets': parsed['sets'],
            'reps': parsed['reps'],
        })
        unit_note = f" (converted from {parsed['weight_raw']}lbs)" if parsed.get('weight_unit') == 'lbs' else ""
        bw_note = " (bodyweight)" if parsed.get('is_bodyweight') else ""
        date_note = f"\n   Session date: {log_date}" if log_date != today else ""
        send_telegram_message(
            chat_id,
            f"✅ Tracked for {client['name']}:\n"
            f"   {parsed['exercise']} — {parsed['weight']}kg{unit_note}{bw_note} | {parsed['sets']} sets x {parsed['reps']} reps{date_note}"
        )
        return 'ok'

    # /progress
    if text.startswith('/progress'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ No client selected. Use /select <id> first.')
            return 'ok'
        client = get_client_doc(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found.')
            return 'ok'

        log_docs = list(db.collection('workout_logs').where('client_id', '==', client_id).stream())
        logs = sorted([d.to_dict() for d in log_docs], key=lambda x: x.get('date', ''), reverse=True)[:10]

        feedback_docs = list(db.collection('feedback').where('client_id', '==', client_id).stream())
        notes = sorted([d.to_dict() for d in feedback_docs], key=lambda x: x.get('date', ''), reverse=True)[:5]

        if not logs and not notes:
            send_telegram_message(chat_id, f'No data yet for {client["name"]}.\nUse /track to log workouts and /log to add session notes.')
            return 'ok'

        lines = [f"📊 Progress — {client['name']}\n"]

        if logs:
            lines.append("💪 Recent Workouts")
            for l in logs:
                lines.append(f"  {l['date']}  {l['exercise']} — {l['weight']}kg  {l['sets']}x{l['reps']}")
            lines.append('')

        if notes:
            lines.append("📝 Recent Notes")
            for n in notes:
                lines.append(f"  {n['date']}: {clean_note_for_display(n['notes'])}")

        send_telegram_message(chat_id, '\n'.join(lines).strip())
        return 'ok'

    # /client_brain
    if text.startswith('/client_brain'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        training_memory = build_training_memory(client_id)
        prompt = f"""Build a concise client brain summary for {client['name']} from the memory below.

Return this Telegram-friendly structure:

CLIENT BRAIN - {client['name']}

CURRENT STATE
- Training phase:
- Schedule/adherence:
- Readiness:

WHAT IS WORKING
3 bullets based only on logs.

RISKS / WATCH-OUTS
3 bullets based only on logs. If none, say no major risk logged.

PLANNED VS COMPLETED
Summarize recent match/mismatch patterns from plan comparisons. If no comparison exists, say none yet.

NEXT COACHING PRIORITIES
3 practical priorities for the next 1-2 sessions.

DATA TO LOG NEXT
3 items that would improve future decisions.

Rules:
- Be specific and evidence-based.
- Do not invent medical issues, attendance, or pain.
- Use planned-vs-completed comparison memory when present.
- Keep it concise enough for Telegram.

TRAINING MEMORY
{training_memory}"""
        answer = get_claude_response(
            PT_SYSTEM_PROMPT,
            prompt,
            max_tokens=SESSION_TOKENS.get(chat_id, 1800),
            history=get_history(chat_id),
            trace_name='telegram_client_brain',
            trace_metadata=safe_trace_metadata('/client_brain', chat_id, client_id, client),
            trace_tags=['telegram', 'client_brain', 'summary'],
        )
        append_history(chat_id, text, answer)
        send_telegram_message(chat_id, answer, reply_markup=active_client_menu_markup())
        return 'ok'

    # /memory
    if text.startswith('/memory'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ No client selected. Use /select <id> first.')
            return 'ok'
        memory = build_training_memory(client_id)
        if not memory:
            send_telegram_message(chat_id, 'No planning memory found for the active client yet.')
            return 'ok'
        send_telegram_message(chat_id, memory, reply_markup=active_client_menu_markup())
        return 'ok'

    # /active_routine
    if text.startswith('/active_routine'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        parts = text.split()
        routines = get_recent_routines(client_id, limit=10)
        if len(parts) == 1:
            active_id = client.get('active_routine_id')
            if not routines:
                send_telegram_message(chat_id, 'No routines saved yet. Use /routine first.')
                return 'ok'
            lines = [f"Active routine: {active_id or 'none'}", "", "Recent routines:"]
            for routine in routines:
                marker = "ACTIVE " if routine.get('id') == active_id else ""
                lines.append(f"{marker}{routine.get('id')}: {routine.get('date')} | {routine.get('duration', '')}")
            lines.append("\nUse /active_routine <id>, /active_routine latest, or /active_routine clear.")
            send_telegram_message(chat_id, "\n".join(lines), reply_markup=active_routine_markup())
            return 'ok'
        choice = parts[1].lower()
        if choice == 'clear':
            clear_active_routine(client_id)
            send_telegram_message(chat_id, f'✅ Active routine cleared for {client["name"]}.')
            return 'ok'
        if choice == 'latest':
            if not routines:
                send_telegram_message(chat_id, 'No routines saved yet. Use /routine first.')
                return 'ok'
            set_active_routine(client_id, routines[0]['id'])
            send_telegram_message(chat_id, f'✅ Active routine set to {routines[0]["id"]}.')
            return 'ok'
        if not choice.isdigit():
            send_telegram_message(chat_id, 'Usage: /active_routine <id>, /active_routine latest, or /active_routine clear')
            return 'ok'
        rid = int(choice)
        routine = next((r for r in routines if r.get('id') == rid), None)
        if not routine:
            send_telegram_message(chat_id, f'Routine {rid} was not found for the active client.')
            return 'ok'
        set_active_routine(client_id, rid)
        send_telegram_message(chat_id, f'✅ Active routine set to {rid}.')
        return 'ok'

    # /today_session
    if text.startswith('/today_session'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        today = datetime.now().date()
        weekday = WEEKDAY_NAMES[today.weekday()]
        training_memory = build_training_memory(client_id)
        latest_session_context = build_latest_session_context(client_id)
        structured_planning = build_structured_planning_context(client_id)
        prompt = f"""Plan TODAY's training session for {client['name']}.

TODAY IS {today.isoformat()} ({weekday}). This session has NOT yet occurred — we are preparing for it RIGHT NOW, before the session starts.

Use the active routine and training memory below to identify which session falls on {weekday} and plan it.

Return the same structure as a next session plan:

TODAY'S SESSION PLAN - {client['name']}

REASONING SNAPSHOT
- Today's date: {today.isoformat()} ({weekday})
- Session type for {weekday} per active routine:
- Last completed session:
- What is being progressed:
- What is being protected:

SESSION FOCUS
One direct sentence.

WHAT CHANGED FROM LAST SESSION
3 bullets naming specific changes from the most recent completed session.

WARM-UP / PREP
3-5 bullets.

MAIN WORK
Exercise bullets with sets/reps/load/rest and a short coaching cue.

WATCH-OUTS
Based only on recent logs. No generic boilerplate.

PROGRESSION RULE
Progress / maintain / regress criteria for today's specific session.

Rules:
- Today ({weekday}) has NOT been missed. Do NOT say it is missed. Do NOT plan for another day.
- Find {weekday}'s session in the active routine and use it as the base.
- Apply the same log-based progression logic as a normal next session plan.
- If pain or fatigue was logged recently, lead with the safer modification.
- Keep it concise for Telegram.

TRAINING MEMORY
{training_memory}
{structured_planning.get('text') or ''}
{latest_session_context}"""
        answer = get_claude_response(
            PT_SYSTEM_PROMPT,
            prompt,
            max_tokens=SESSION_TOKENS.get(chat_id, 2200),
            history=get_history(chat_id),
            trace_name='telegram_today_session',
            trace_metadata=safe_trace_metadata('/today_session', chat_id, client_id, client),
            trace_tags=['telegram', 'today_session', 'planning'],
        )
        append_history(chat_id, text, answer)
        send_telegram_message(chat_id, answer)
        return 'ok'

    # /next_session
    if text.startswith('/next_session'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        cached = get_cached_next_session_plan(client_id, within_seconds=300)
        if cached:
            try:
                created = datetime.fromisoformat(cached['created_at'])
                mins_ago = max(1, int((datetime.now() - created).total_seconds() // 60))
                age_note = f"[Plan from {mins_ago}min ago — use /next_session again to regenerate]\n\n"
            except Exception:
                age_note = "[Recent plan]\n\n"
            send_telegram_message(chat_id, age_note + cached['plan_text'])
            return 'ok'
        result = run_next_session_workflow(
            chat_id=chat_id,
            client_id=client_id,
            client=client,
            user_text=text,
            max_tokens=SESSION_TOKENS.get(chat_id, 2200),
            history=get_history(chat_id),
        )
        answer = result.get('final_answer') or result.get('answer') or 'Unable to generate next session plan.'
        append_history(chat_id, text, answer)
        send_telegram_message(chat_id, answer)
        return 'ok'

    # /review
    if text.startswith('/review'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        parts = text.split(' ', 1)
        period = parts[1].strip() if len(parts) > 1 else 'week'
        training_memory = build_training_memory(client_id)
        prompt = f"""Create a {period} coaching review for {client['name']} using the training memory below.

Return a concise Telegram-friendly review with:
1. Progress summary
2. Key wins
3. Limitations or risks
4. Training adjustments recommended
5. Next focus

Base the review only on logged routines, sessions, feedback, and workout logs. If data is missing, say what should be logged next.

TRAINING MEMORY
{training_memory}"""
        answer = get_claude_response(
            PT_SYSTEM_PROMPT,
            prompt,
            max_tokens=SESSION_TOKENS.get(chat_id, 1800),
            history=get_history(chat_id),
            trace_name='telegram_review',
            trace_metadata=safe_trace_metadata(
                '/review',
                chat_id,
                client_id,
                client,
                extra={'period': period},
            ),
            trace_tags=['telegram', 'review'],
        )
        append_history(chat_id, text, answer)
        send_telegram_message(chat_id, answer)
        return 'ok'

    # /adjust
    if text.startswith('/adjust'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        parts = text.split(' ', 1)
        if len(parts) < 2 or not parts[1].strip():
            send_telegram_message(chat_id, 'Usage: /adjust <what should change?>')
            return 'ok'
        instruction = parts[1].strip()
        training_memory = build_training_memory(client_id)
        prompt = f"""Adjust the current training plan for {client['name']} based on this instruction:
{instruction}

Use the training memory below. Do not rewrite the whole program unless required.
Return:
1. What changes
2. Why it changes
3. Exact exercise/session modifications
4. What to monitor next

TRAINING MEMORY
{training_memory}"""
        answer = get_claude_response(
            PT_SYSTEM_PROMPT,
            prompt,
            max_tokens=SESSION_TOKENS.get(chat_id, 1600),
            history=get_history(chat_id),
            trace_name='telegram_adjust_plan',
            trace_metadata=safe_trace_metadata('/adjust', chat_id, client_id, client),
            trace_tags=['telegram', 'adjust'],
        )
        today = datetime.now().date().isoformat()
        fid = next_id('feedback')
        db.collection('feedback').document(str(fid)).set({
            'id': fid,
            'client_id': client_id,
            'date': today,
            'notes': f"Plan adjustment requested: {instruction}",
        })
        append_history(chat_id, text, answer)
        send_telegram_message(chat_id, answer)
        return 'ok'

    # /my_routine
    if text.startswith('/my_routine'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ No client selected. Use /select <id> first.')
            return 'ok'
        client = get_client_doc(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found.')
            return 'ok'
        routine_docs = list(db.collection('routines').where('client_id', '==', client_id).stream())
        if not routine_docs:
            send_telegram_message(chat_id, f'No routine saved for {client["name"]} yet.\nUse /routine [duration] to generate one.')
            return 'ok'
        routines = sorted([d.to_dict() for d in routine_docs], key=lambda x: x.get('created_at', ''), reverse=True)
        latest = routines[0]
        header = f"📁 Saved routine ({latest['date']}, {latest.get('duration', '')}):\n\n"
        send_telegram_message(chat_id, header + latest['formatted'])
        return 'ok'

    # /routine
    if text.startswith('/routine'):
        client_id = get_active_client(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ Please select a client first: /select <client_id>')
            return 'ok'
        client = get_client_doc(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found.')
            return 'ok'
        try:
            parts = text.split(' ', 1)
            duration = parts[1].strip() if len(parts) > 1 else '4 weeks'
            training_memory = build_training_memory(client_id)
            history = get_history(chat_id)
            prompt = f"""Create a {duration} training program for {client['name']}.
Focus: {client.get('goals') or 'general fitness'}
Medical: {client.get('medical_notes') or 'none'}

Use the TRAINING MEMORY below as the source of truth.
If a saved routine exists, treat this request as the NEXT training block, not a repeat of the previous plan, unless the user explicitly asks to start fresh.
Compare against active/recent routines and make meaningful changes based on logged performance, pain, fatigue, equipment, goals, and readiness.
Do not copy the same weekly split, exercise list, and loading targets unless the logs clearly justify holding them steady.
Keep what is working, but change at least 3 programming variables where appropriate: exercise variation, order, volume, intensity, tempo, rest, density, unilateral work, conditioning method, or recovery emphasis.
Use recent session notes and workout logs to decide what to keep, progress, regress, or substitute.
Respect known schedule, equipment, loads, exercise tolerance, recovery, limitations, and client preferences.
Do not ask basic onboarding questions when the memory already contains enough information to plan.

Return ONE representative training week (all 7 days, mark rest days with no exercises).
The "progression" field must describe concisely how each week changes over the full {duration}.
The "changes_from_previous" field must list the most important differences from the last saved/active routine.
Keep exercise notes to one short sentence each.

JSON structure — follow exactly:
{{
  "program_name": "string",
  "duration": "{duration}",
  "weekly_schedule": [
    {{
      "day": "Monday",
      "focus": "string",
      "exercises": [
        {{"name": "string", "sets": 3, "reps": "8-10", "rest": "90 sec", "notes": "one sentence"}}
      ]
    }}
  ],
  "progression": "Week-by-week outline for {duration}",
  "changes_from_previous": ["specific programming change", "specific programming change", "specific programming change"],
  "nutrition_notes": "2-3 sentences"
}}

TRAINING MEMORY
{training_memory}"""
            max_tok = SESSION_TOKENS.get(chat_id, 4000)
            routine_json = get_claude_response(
                PT_SYSTEM_PROMPT,
                prompt,
                max_tokens=max_tok,
                history=history,
                trace_name='telegram_generate_routine',
                trace_metadata=safe_trace_metadata(
                    '/routine',
                    chat_id,
                    client_id,
                    client,
                    extra={'duration': duration},
                ),
                trace_tags=['telegram', 'routine'],
            )
            if is_model_error_text(routine_json):
                send_telegram_message(chat_id, f'❌ Routine generation failed:\n{strip_markdown_for_telegram(routine_json)}')
                return 'ok'
            formatted = format_routine_for_telegram(routine_json)
            if is_model_error_text(formatted):
                send_telegram_message(chat_id, f'❌ Routine generation failed:\n{formatted}')
                return 'ok'

            if len(formatted.strip()) < 100:
                send_telegram_message(chat_id, '❌ Routine generation returned incomplete output. Please try again.')
                return 'ok'

            # Save to Firestore
            rid = next_id('routines')
            db.collection('routines').document(str(rid)).set({
                'id': rid,
                'client_id': client_id,
                'date': datetime.now().date().isoformat(),
                'duration': duration,
                'formatted': formatted,
                'created_at': datetime.now().isoformat(),
            })
            set_active_routine(client_id, rid)

            append_history(chat_id, text, formatted)
            send_telegram_message(chat_id, formatted)
        except Exception as e:
            send_telegram_message(chat_id, f'❌ Error generating routine: {str(e)}')
        return 'ok'

    # /miss — log a cancelled/missed session with a reason
    if text.startswith('/miss'):
        client_id, client = get_active_client_or_reply(chat_id)
        if not client:
            return 'ok'
        parsed = parse_miss_entry(text)
        if not parsed:
            send_telegram_message(chat_id,
                'Log a cancelled session with a reason:\n\n'
                '/miss reason [| notes]\n'
                '/miss date | reason | notes\n\n'
                'Reasons: weather, illness, injury, travel, pt, personal, no_show\n\n'
                'Examples:\n'
                '/miss weather\n'
                '/miss illness | client had fever\n'
                '/miss 2026-07-01 | weather | extreme heat, gym closed')
            return 'ok'
        mid = next_id('cancelled_sessions')
        db.collection('cancelled_sessions').document(str(mid)).set({
            'id': mid,
            'client_id': client_id,
            'date': parsed['date'],
            'reason_category': parsed['reason_category'],
            'reason_raw': parsed['reason_raw'],
            'notes': parsed['notes'],
            'created_at': datetime.now().isoformat(),
        })
        label = CANCELLATION_REASON_LABELS.get(parsed['reason_category'], parsed['reason_category'])
        is_excused = parsed['reason_category'] != 'no_show'
        excused_note = "Marked as excused — won't count as a behavioral miss in adherence stats." if is_excused else "Logged as client no-show."
        notes_line = f"\nNotes: {parsed['notes']}" if parsed['notes'] else ''
        send_telegram_message(chat_id,
            f"📅 Cancellation logged for {client['name']}\n"
            f"Date: {parsed['date']}\n"
            f"Reason: {label}\n"
            f"{excused_note}{notes_line}")
        return 'ok'

    # General PT chat
    client_id = get_active_client(chat_id)
    referenced_client = find_client_reference(text)
    if referenced_client:
        client_id = referenced_client.get('id') or client_id
    system = PT_SYSTEM_PROMPT + build_training_memory(client_id)
    if referenced_client:
        system += f"\n\nUser request appears to reference this client by name: {referenced_client.get('name')}."
    history = get_history(chat_id)
    max_tok = SESSION_TOKENS.get(chat_id, DEFAULT_TOKENS)
    trace_client = get_client_doc(client_id) if client_id else None
    answer = get_claude_response(
        system,
        text,
        max_tokens=max_tok,
        history=history,
        trace_name='telegram_general_chat',
        trace_metadata=safe_trace_metadata('free_text', chat_id, client_id, trace_client),
        trace_tags=['telegram', 'chat'],
    )
    if is_model_error_text(answer):
        send_telegram_message(chat_id, '⚠️ The AI service is temporarily unavailable. Please try again in a moment.')
        return 'ok'
    append_history(chat_id, text, answer)
    send_telegram_message(chat_id, answer)
    return 'ok'

# ---------- Health Check ----------

@app.route('/')
def health():
    return 'Senior PT service is alive', 200

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', 5000)))

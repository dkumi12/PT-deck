import re
from datetime import datetime, timedelta

from constants import WEEKDAY_NAMES, WEEKDAY_LOOKUP, CANCELLATION_REASON_MAP
from utils import shorten_text, normalize_exercise_name, is_probable_exercise_name, normalize_match_token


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


def parse_track(text: str):
    """Parse /track Exercise | weight | sets | reps [| date: YYYY-MM-DD] — returns dict or None."""
    body = text[len('/track'):].strip()
    parts = [p.strip() for p in body.split('|', maxsplit=4)]
    if len(parts) < 3:
        return None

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
    if re.search(r'lbs?\b|\bpounds?\b', weight_lower):
        weight = round(raw_value * 0.453592, 2)
        weight_unit = 'lbs'
    else:
        weight = raw_value
        weight_unit = 'kg'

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
        reps = reps_str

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


def infer_target_sessions_per_week(schedule: str):
    text = str(schedule or '').lower()
    if not text:
        return None
    numeric_match = re.search(r'\b([1-7])\s*(?:x|times|sessions|days)?\s*(?:/|per)?\s*week\b', text)
    if numeric_match:
        return int(numeric_match.group(1))
    word_numbers = {
        'once': 1, 'one': 1, 'twice': 2, 'two': 2,
        'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7,
    }
    for word, number in word_numbers.items():
        if re.search(rf'\b{word}\b.*\bweek\b', text):
            return number
    return None


def infer_target_weekdays(schedule: str) -> list:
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


def next_scheduled_date(today, target_weekdays: list):
    if not target_weekdays:
        return None
    for offset in range(1, 8):
        candidate = today + timedelta(days=offset)
        if candidate.weekday() in target_weekdays:
            return candidate
    return None


def scheduled_dates_between(start_date, end_date, target_weekdays: list) -> list:
    dates = []
    current = start_date
    while current <= end_date:
        if current.weekday() in target_weekdays:
            dates.append(current)
        current += timedelta(days=1)
    return dates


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


def extract_plan_exercises(plan_text: str) -> list:
    structured = extract_structured_log_fields(plan_text or '')
    names = [exercise.get('name') for exercise in structured.get('exercises') or [] if exercise.get('name')]
    seen = {}
    for name in names:
        seen.setdefault(normalize_match_token(name), name)
    return list(seen.values())[:16]

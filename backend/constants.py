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

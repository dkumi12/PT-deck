import json
import re

from utils import humanize_key


def strip_markdown_for_telegram(text: str) -> str:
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

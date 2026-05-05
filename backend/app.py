import os
import json
from datetime import datetime
from flask import Flask, request, jsonify
from flask_sqlalchemy import SQLAlchemy
from dotenv import load_dotenv
import requests

load_dotenv()

app = Flask(__name__)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, 'pt_dashboard.db')
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{DB_PATH}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)

# ---------- Models ----------
class Client(db.Model):
    __tablename__ = 'clients'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    age = db.Column(db.Integer)
    weight = db.Column(db.Float)
    goals = db.Column(db.Text)
    medical_notes = db.Column(db.Text)
    feedback = db.relationship('SessionFeedback', backref='client', lazy=True)

class SessionFeedback(db.Model):
    __tablename__ = 'feedback'
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey('clients.id'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    notes = db.Column(db.Text, nullable=False)

with app.app_context():
    try:
        db.create_all()
    except Exception:
        pass

# ---------- System Prompts ----------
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

For routine generation, format output as JSON with clear structure."""

def build_client_context(client_id: int) -> str:
    """Build contextual prompt based on client data and history."""
    if not client_id:
        return ""

    client = Client.query.get(client_id)
    if not client:
        return ""

    context = f"\n\n--- CLIENT CONTEXT ---\nName: {client.name}\nAge: {client.age}\nWeight: {client.weight}kg\nGoals: {client.goals}\nMedical Notes: {client.medical_notes or 'None'}"

    recent = SessionFeedback.query.filter_by(client_id=client_id).order_by(SessionFeedback.date.desc()).limit(3).all()
    if recent:
        context += "\n\nRecent Session Feedback:\n"
        for f in recent:
            context += f"- {f.date}: {f.notes}\n"

    return context

def get_claude_response(system_prompt: str, user_message: str) -> str:
    """Call Claude via OpenRouter and return the assistant's reply."""
    api_key = os.getenv('OPENROUTER_API_KEY')
    if not api_key:
        return "[Error] OPENROUTER_API_KEY not set"

    try:
        headers = {
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
            'HTTP-Referer': 'https://pt-deck.run.app',
        }
        payload = {
            'model': 'anthropic/claude-sonnet-4',
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_message}
            ],
            'max_tokens': 1024,
            'temperature': 0.7,
        }
        resp = requests.post('https://openrouter.ai/api/v1/chat/completions', json=payload, headers=headers, timeout=30)
        if not resp.ok:
            return f"[OpenRouter Error] {resp.status_code}: {resp.text}"
        data = resp.json()
        if 'choices' not in data or not data['choices']:
            return f"[Error] Unexpected response: {data}"
        return data['choices'][0]['message']['content']
    except Exception as e:
        return f"[Error with OpenRouter] {str(e)}"

# ---------- Client Management Endpoints ----------
@app.route('/api/clients', methods=['GET'])
def list_clients():
    clients = Client.query.all()
    result = [{
        'id': c.id,
        'name': c.name,
        'age': c.age,
        'weight': c.weight,
        'goals': c.goals,
        'medical_notes': c.medical_notes,
    } for c in clients]
    return jsonify(result)

@app.route('/api/clients', methods=['POST'])
def create_client():
    data = request.json
    client = Client(
        name=data.get('name'),
        age=data.get('age'),
        weight=data.get('weight'),
        goals=data.get('goals'),
        medical_notes=data.get('medical_notes'),
    )
    db.session.add(client)
    db.session.commit()
    return jsonify({'id': client.id}), 201

@app.route('/api/clients/<int:client_id>', methods=['GET'])
def get_client(client_id):
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Client not found'}), 404
    return jsonify({
        'id': client.id,
        'name': client.name,
        'age': client.age,
        'weight': client.weight,
        'goals': client.goals,
        'medical_notes': client.medical_notes,
    })

# ---------- Feedback Endpoints ----------
@app.route('/api/feedback/<int:client_id>', methods=['GET'])
def get_feedback(client_id):
    feedbacks = SessionFeedback.query.filter_by(client_id=client_id).all()
    result = [{'id': f.id, 'date': f.date.isoformat(), 'notes': f.notes} for f in feedbacks]
    return jsonify(result)

@app.route('/api/feedback/<int:client_id>', methods=['POST'])
def add_feedback(client_id):
    data = request.json
    feedback = SessionFeedback(
        client_id=client_id,
        date=datetime.fromisoformat(data.get('date')) if data.get('date') else datetime.now(),
        notes=data.get('notes'),
    )
    db.session.add(feedback)
    db.session.commit()
    return jsonify({'id': feedback.id}), 201

# ---------- AI Chat Endpoints ----------
@app.route('/api/message', methods=['POST'])
def chat_message():
    """Web UI chat endpoint."""
    data = request.json
    client_id = data.get('client_id')
    message = data.get('message')

    if not message:
        return jsonify({'error': 'No message provided'}), 400

    system = PT_SYSTEM_PROMPT + build_client_context(client_id)
    response = get_claude_response(system, message)

    return jsonify({'reply': response})

@app.route('/api/routine/generate', methods=['POST'])
def generate_routine():
    """Generate a structured workout routine."""
    data = request.json
    client_id = data.get('client_id')
    duration = data.get('duration', '4 weeks')
    focus = data.get('focus', 'general fitness')

    client_context = build_client_context(client_id)
    prompt = f"""Generate a detailed {duration} training program focused on {focus}.

Format the response as a JSON object with this structure:
{{
  "program_name": "string",
  "duration": "string",
  "weekly_schedule": [
    {{
      "day": "Monday",
      "focus": "Strength",
      "exercises": [
        {{
          "name": "Exercise Name",
          "sets": 3,
          "reps": "5-8",
          "rest": "3 min",
          "notes": "Form cues and tips"
        }}
      ]
    }}
  ],
  "progression": "Brief progression scheme for next phase",
  "nutrition_notes": "General macro guidance"
}}

{client_context}"""

    response = get_claude_response(PT_SYSTEM_PROMPT, prompt)
    return jsonify({'routine': response})

def format_routine_for_telegram(routine_text: str) -> str:
    """Format routine JSON or text cleanly for Telegram display."""
    try:
        text = routine_text.strip()

        # Remove markdown code blocks if present
        if text.startswith('```json'):
            text = text[7:]
        if text.startswith('```'):
            text = text[3:]
        if text.endswith('```'):
            text = text[:-3]
        text = text.strip()

        # Try to parse JSON
        if text.startswith('{'):
            routine = json.loads(text)
            output = f"📋 {routine.get('program_name', 'Training Program')}\n"
            output += f"⏱️  Duration: {routine.get('duration', 'N/A')}\n"
            output += "=" * 50 + "\n\n"

            for day in routine.get('weekly_schedule', []):
                output += f"📅 {day.get('day', 'Day')} - {day.get('focus', 'Training')}\n"
                output += "-" * 40 + "\n"

                for exercise in day.get('exercises', []):
                    output += f"\n💪 {exercise.get('name', 'Exercise')}\n"
                    output += f"   Sets: {exercise.get('sets', 'N/A')} | Reps: {exercise.get('reps', 'N/A')} | Rest: {exercise.get('rest', 'N/A')}\n"
                    if exercise.get('notes'):
                        output += f"   💡 {exercise['notes']}\n"

                output += "\n"

            output += "=" * 50 + "\n"
            if routine.get('progression'):
                output += f"\n📈 Progression:\n{routine['progression']}\n"
            if routine.get('nutrition_notes'):
                output += f"\n🍗 Nutrition:\n{routine['nutrition_notes']}\n"

            return output
        else:
            return routine_text
    except Exception as e:
        return routine_text

# ---------- Telegram Webhook ----------
TELEGRAM_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
ACTIVE_CLIENTS = {}

def send_telegram_message(chat_id: int, text: str):
    url = f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage'
    payload = {'chat_id': chat_id, 'text': text}
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"Telegram error: {e}")

@app.route('/telegram/webhook', methods=['POST'])
def telegram_webhook():
    if not TELEGRAM_TOKEN:
        return 'TOKEN NOT SET', 500

    update = request.get_json()
    if 'message' not in update:
        return 'ok'

    msg = update['message']
    chat_id = msg['chat']['id']
    text = msg.get('text', '').strip()

    if text.startswith('/clients'):
        clients = Client.query.all()
        reply = 'Clients:\n' + '\n'.join([f"{c.id}: {c.name}" for c in clients])
        send_telegram_message(chat_id, reply)
        return 'ok'

    if text.startswith('/select'):
        parts = text.split()
        if len(parts) != 2 or not parts[1].isdigit():
            send_telegram_message(chat_id, 'Usage: /select <client_id>')
            return 'ok'
        cid = int(parts[1])
        client = Client.query.get(cid)
        if not client:
            send_telegram_message(chat_id, f'Client {cid} not found')
            return 'ok'
        ACTIVE_CLIENTS[chat_id] = cid
        send_telegram_message(chat_id, f'Selected client: {client.name}')
        return 'ok'

    if text.startswith('/add_client'):
        try:
            parts = text.split(' ', 1)
            if len(parts) < 2:
                send_telegram_message(chat_id, 'Usage: /add_client Name, Age, Weight, Goals, Medical Notes')
                return 'ok'

            client_info = parts[1].split(',')
            if len(client_info) < 3:
                send_telegram_message(chat_id, 'Usage: /add_client Name, Age, Weight, Goals, Medical Notes')
                return 'ok'

            name = client_info[0].strip()
            age = int(client_info[1].strip())
            weight = float(client_info[2].strip())
            goals = client_info[3].strip() if len(client_info) > 3 else ''
            medical_notes = client_info[4].strip() if len(client_info) > 4 else ''

            new_client = Client(
                name=name,
                age=age,
                weight=weight,
                goals=goals,
                medical_notes=medical_notes
            )
            db.session.add(new_client)
            db.session.commit()

            send_telegram_message(chat_id, f'✅ Client added!\n\nID: {new_client.id}\nName: {new_client.name}\nAge: {new_client.age}\nWeight: {new_client.weight}kg\nGoals: {new_client.goals}\n\nUse /select {new_client.id} to start coaching!')
            return 'ok'
        except ValueError:
            send_telegram_message(chat_id, '❌ Error: Age and weight must be numbers. Usage: /add_client Name, Age, Weight, Goals, Medical Notes')
            return 'ok'
        except Exception as e:
            send_telegram_message(chat_id, f'❌ Error adding client: {str(e)}')
            return 'ok'

    if text.startswith('/routine'):
        client_id = ACTIVE_CLIENTS.get(chat_id)
        if not client_id:
            send_telegram_message(chat_id, '❌ Please select a client first: /select <client_id>')
            return 'ok'

        client = Client.query.get(client_id)
        if not client:
            send_telegram_message(chat_id, '❌ Client not found')
            return 'ok'

        try:
            parts = text.split(' ', 1)
            duration = parts[1] if len(parts) > 1 else '4 weeks'

            client_context = build_client_context(client_id)
            prompt = f"""Generate a detailed {duration} training program for {client.name}.

Focus on: {client.goals or 'general fitness'}
Medical considerations: {client.medical_notes or 'none'}

Format as JSON with this structure:
{{
  "program_name": "string",
  "duration": "{duration}",
  "weekly_schedule": [
    {{
      "day": "Monday",
      "focus": "string",
      "exercises": [
        {{
          "name": "Exercise Name",
          "sets": 3,
          "reps": "5-8",
          "rest": "2 min",
          "notes": "Form tips"
        }}
      ]
    }}
  ],
  "progression": "string",
  "nutrition_notes": "string"
}}"""

            routine_json = get_claude_response(PT_SYSTEM_PROMPT, prompt)
            formatted = format_routine_for_telegram(routine_json)
            send_telegram_message(chat_id, formatted)
            return 'ok'
        except Exception as e:
            send_telegram_message(chat_id, f'❌ Error generating routine: {str(e)}')
            return 'ok'

    client_id = ACTIVE_CLIENTS.get(chat_id)
    system = PT_SYSTEM_PROMPT + build_client_context(client_id)
    answer = get_claude_response(system, text)
    send_telegram_message(chat_id, answer)
    return 'ok'

# ---------- Health Check ----------
@app.route('/')
def health():
    return 'Senior PT service is alive', 200

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', 5000)))

# PT Deck 🏋️

A senior personal trainer AI assistant with Telegram integration and Claude-powered coaching. Log client details, get workout recommendations, and manage training programs—all through Telegram or web UI.

## Features

✨ **AI-Powered Coaching**
- Claude 3.5 Sonnet via OpenRouter API
- Senior PT expertise for safe, effective programming
- Client-aware recommendations (personalized context)

📱 **Multi-Channel Access**
- **Web UI**: Chat interface at `/`
- **Telegram Bot**: `/clients`, `/select <id>`, then chat
- **REST API**: Programmatic access to clients, feedback, routines

📊 **Client Management**
- Store client profiles (age, weight, goals, medical notes)
- Track session feedback and progress
- Generate periodized training programs (4-week, 8-week, etc.)

🚀 **Cloud-Ready**
- Dockerized for Google Cloud Run
- Runs on free tier (2M requests/month)
- Scales automatically with demand

## Quick Start

### Local Development

```bash
# 1. Copy environment template
copy backend\.env.example backend\.env

# 2. Add your API keys to backend\.env:
# OPENROUTER_API_KEY=sk-or-v1-xxxxx
# TELEGRAM_BOT_TOKEN=123456:xxxx

# 3. Install dependencies
cd backend
pip install -r requirements.txt
cd ..

# 4. Run Flask
python -m flask --app backend.app run --port 5000
```

Web UI: http://localhost:5000

### Deploy to Google Cloud Run

```bash
# 1. Build and push
gcloud builds submit --tag gcr.io/$PROJECT_ID/pt-deck

# 2. Deploy
gcloud run deploy pt-deck `
  --image gcr.io/$PROJECT_ID/pt-deck `
  --platform managed `
  --region us-central1 `
  --allow-unauthenticated `
  --set-env-vars OPENROUTER_API_KEY=sk-or-v1-xxxxx,TELEGRAM_BOT_TOKEN=123456:xxxx

# 3. Set Telegram webhook
curl "https://api.telegram.org/botYOUR_TOKEN/setWebhook?url=https://pt-deck-xxxxx.run.app/telegram/webhook"
```

See [SETUP.md](SETUP.md) for detailed instructions.

## API Endpoints

### Clients
- `GET /api/clients` — List all clients
- `POST /api/clients` — Create new client
- `GET /api/clients/<id>` — Get client details

### Feedback
- `GET /api/feedback/<client_id>` — Get session feedback
- `POST /api/feedback/<client_id>` — Log session feedback

### Chat & Routines
- `POST /api/message` — Chat with PT coach
- `POST /api/routine/generate` — Generate training program

### Telegram
- `POST /telegram/webhook` — Telegram webhook (auto-registered)

## Costs

**Cloud Run (Free Tier)**
- 2M requests/month
- Personal PT use = ~5k requests/month ✓ Free

**OpenRouter API**
- Depends on usage
- Typical: $1-3/month for solo PT
- Monitor at: https://openrouter.ai/account/usage

**Total: Essentially free** 🎉

## Tech Stack

- **Backend**: Flask 3.0 + SQLAlchemy
- **Database**: SQLite (local) / Cloud SQL (optional at scale)
- **AI**: Claude 3.5 Sonnet via OpenRouter
- **Deployment**: Google Cloud Run
- **Integration**: Telegram Bot API

## Project Structure

```
pt_deck/
├── backend/
│   ├── app.py              # Flask app + routes
│   ├── models.py           # Database models
│   ├── requirements.txt     # Dependencies
│   └── .env.example        # Environment template
├── static/
│   ├── index.html          # Web UI
│   ├── style.css
│   └── app.js
├── Dockerfile              # Container config
├── docker-compose.yml      # Local dev setup
├── SETUP.md               # Deployment guide
└── README.md              # This file
```

## Usage

### Web UI
1. Open http://localhost:5000 (or your Cloud Run URL)
2. Type a question → get PT coaching
3. Side panel for notes

### Telegram Bot
```
/clients          — List all clients
/select <id>      — Choose active client
Any message       — Get PT coaching for selected client
```

Example:
```
You: /clients
Bot: Clients:
     1: John (Strength)
     2: Sarah (Weight Loss)

You: /select 1
Bot: Selected client: John

You: What should I do for chest today?
Bot: [Claude generates personalized chest workout for John]
```

## Environment Variables

```env
# Required
OPENROUTER_API_KEY=sk-or-v1-xxxxx   # Get from https://openrouter.ai
TELEGRAM_BOT_TOKEN=123456:xxxx       # Get from BotFather on Telegram

# Optional
FLASK_ENV=production
PORT=8080
```

## Monitoring

```bash
# View Cloud Run logs
gcloud run logs read pt-deck --limit=50

# View OpenRouter usage
# Dashboard: https://openrouter.ai/account/usage

# Check service health
gcloud run services describe pt-deck
```

## Agent Observability

PT Deck now includes the first LangChain/LangSmith integration layer:

- LangSmith traces wrap the OpenRouter model call used by Telegram and API workflows.
- Trace metadata includes workflow name, hashed Telegram chat ID, client ID, client name, schedule, active routine ID, model, and prompt-size stats.
- LangChain tool wrappers expose Firestore-backed client profile, timeline, memory, and latest-session context for agent workflows.
- LangGraph now runs `/log` date extraction and `/next_session` planning with validation/repair before Telegram receives the plan.
- New `/log` entries are saved with structured fields such as session type, exercises, loads, set/rep mentions, pain scores, wins, and risks.
- `/next_session` now builds a deterministic structured planning snapshot from recent logs before generation, so the model sees latest exercises, load evidence, pain/risk flags, repeated movements, readiness wins, and session-type patterns.
- `/next_session` saves every generated plan to Firestore `planned_sessions`, giving the bot memory of what it prescribed versus what was later logged.
- `/log` now compares completed session notes against the most relevant AI-planned session and stores adherence/mismatch data in Firestore `plan_comparisons`.
- `/client_brain` summarizes the active client's current state, risks, planned-vs-completed patterns, next priorities, and data gaps.
- `/setup_commands` syncs the Telegram command menu from the app's command registry.

Current `/log` graph:

```text
extract_dates -> extract_structure -> summarize_dates -> compare_plan_to_completed_log
```

Current `/next_session` graph:

```text
load_context -> structured_planning_snapshot -> generate_plan -> validate_plan -> repair_plan if needed -> finalize -> save_plan_memory
```

Enable tracing locally or in Cloud Run:

```env
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=lsv2_your-langsmith-key
LANGSMITH_PROJECT=pt-deck-production
LANGCHAIN_CALLBACKS_BACKGROUND=false
LANGSMITH_TRACE_PROMPTS=true
```

Set `LANGSMITH_TRACE_PROMPTS=false` if you want LangSmith to store metadata and previews without full client prompts/responses.

## Troubleshooting

**Telegram not responding?**
- Check webhook is registered: `curl https://api.telegram.org/bot{TOKEN}/getWebhookInfo`
- Verify Cloud Run service is running: `gcloud run services list`

**OpenRouter errors?**
- Verify API key in Cloud Run env vars
- Check account has credits: https://openrouter.ai/account/usage

**Flask errors locally?**
- Ensure `.env` file exists with valid keys
- Check Python 3.11+ is installed

## Future Enhancements

- [ ] Firestore integration for scalability
- [ ] Video form analysis (upload workout video → get form feedback)
- [ ] Progress charts and metrics dashboard
- [ ] Integration with Google Calendar for scheduling
- [ ] WhatsApp bot integration
- [ ] Mobile app (React Native)

## License

MIT

## Support

For issues or questions:
1. Check [SETUP.md](SETUP.md) for deployment help
2. View Cloud Run logs: `gcloud run logs read pt-deck`
3. Check OpenRouter status: https://openrouter.ai

---

**Ready to coach?** Deploy to Cloud Run and start using with Telegram! 🚀

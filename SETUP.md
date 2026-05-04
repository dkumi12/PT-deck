# PT Deck - Local Setup & Cloud Run Deployment

## Prerequisites

1. **OpenRouter Account** - Get API key at https://openrouter.ai
   - Sign up (free)
   - Create API key
   - Add $5 credit
   
2. **Telegram Bot** - Create via BotFather
   - Open Telegram → search "BotFather"
   - `/newbot` → name your bot → copy token

3. **Google Cloud Account** (for Cloud Run)
   - Free tier available

---

## Local Testing (Windows)

### 1. Setup Environment Variables

Copy `backend/.env.example` to `backend/.env`:
```bash
OPENROUTER_API_KEY=sk-or-v1-xxxxx  # Your OpenRouter key
TELEGRAM_BOT_TOKEN=123456:xxxx     # Your Telegram bot token
```

### 2. Install Dependencies

```bash
cd backend
pip install -r requirements.txt
```

### 3. Run Flask Locally

```bash
# From project root
python -m flask --app backend.app run --port 5000
```

Web UI: `http://localhost:5000`

### 4. Test Chat

- Open http://localhost:5000 in browser
- Type a message to the PT coach
- Get Claude-powered responses!

### 5. Test with Telegram (Local)

For local testing without Cloud Run:
- You can't use webhooks (no public URL)
- Instead, use `python backend/local_test.py` to test Telegram commands

Or skip to Cloud Run deployment to use webhooks.

---

## Deploy to Google Cloud Run

### 1. Create Google Cloud Project

```bash
# Create project
gcloud projects create pt-deck-123

# Set as default
gcloud config set project pt-deck-123

# Enable required APIs
gcloud services enable cloudbuild.googleapis.com run.googleapis.com
```

### 2. Build & Push Container

```bash
# Build
gcloud builds submit --tag gcr.io/pt-deck-123/pt-deck

# Output: gcr.io/pt-deck-123/pt-deck (note this URL)
```

### 3. Deploy to Cloud Run

```bash
gcloud run deploy pt-deck \
  --image gcr.io/pt-deck-123/pt-deck \
  --platform managed \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars OPENROUTER_API_KEY=sk-or-v1-xxxxx,TELEGRAM_BOT_TOKEN=123456:xxxx
```

Output will show:
```
Service URL: https://pt-deck-xxxxx.run.app
```

### 4. Register Telegram Webhook

```bash
# Replace with your actual token and Cloud Run URL
curl "https://api.telegram.org/bot{YOUR_BOT_TOKEN}/setWebhook?url=https://pt-deck-xxxxx.run.app/telegram/webhook"

# Should return: {"ok":true,"result":...}
```

### 5. Test End-to-End

Message your Telegram bot:
- `/clients` → lists all clients (should be empty)
- Type a message → gets PT coaching via Claude

Done! Your bot now runs on Cloud Run.

---

## Cost Monitoring

### Free Tier Limits
- **Cloud Run**: 2M requests/month, 360k GB-seconds
- **OpenRouter**: Your $5 credit = ~$5 worth of Claude API

### Monitor Usage

```bash
# View Cloud Run logs
gcloud run logs read pt-deck --limit=50

# View OpenRouter usage
# Dashboard: https://openrouter.ai/account/usage
```

---

## Troubleshooting

**Container won't build:**
- Check requirements.txt syntax
- Run `docker build .` locally first

**Telegram webhook fails:**
- Verify bot token is correct
- Ensure Cloud Run URL is accessible
- Check `/telegram/webhook` route exists in Flask

**OpenRouter errors:**
- Verify API key in Cloud Run env vars
- Check OpenRouter account has credits
- Look at Cloud Run logs: `gcloud run logs read pt-deck`

**No response from Claude:**
- Check logs for API errors
- Verify OPENROUTER_API_KEY is set
- Test with simpler message first

---

## Next Steps

1. ✅ Local testing
2. ✅ Telegram webhook setup
3. 🔄 Cloud Run deployment
4. 📊 Add database migration (Firestore optional for scale)
5. 🎨 Enhance web UI with client selector

Ready to deploy? Start with step 1!

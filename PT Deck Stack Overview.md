# PT Deck Stack Overview

## What This App Is

PT Deck is your personal training AI assistant running inside Telegram.

In plain language, it helps you manage clients, remember their training history, generate next-session plans, review progress, and compare what the AI planned against what actually happened in real sessions.

It is no longer just a chatbot. It is now a small vertical AI product built around your real coaching workflow.

## The User Interface

The frontend is Telegram.

You use the bot through:

- typed commands like `/log`, `/next_session`, `/client_brain`, `/routine`
- inline buttons like Next Session, Review Week, Client Brain, Memory, Clients
- the Telegram command menu synced through BotFather/Telegram

This means you do not need to build a separate mobile app right now. Telegram is acting as the app interface.

## The Backend

The backend is a Python Flask app.

This is the part that receives Telegram messages, understands commands, talks to the AI model, reads and writes client data, and sends responses back to Telegram.

The main app currently lives in:

`backend/app.py`

That file contains most of the bot logic, AI workflow, Firestore access, Telegram handlers, and LangGraph workflows.

## Hosting

The app is deployed on Google Cloud Run.

Live URL:

`https://pt-deck-86593780543.us-central1.run.app`

Cloud Run runs your Python app as a container. When Telegram sends a message to your bot, Telegram calls your Cloud Run webhook, and Cloud Run handles the request.

## Database

The database is Google Firestore.

Firestore stores:

- clients
- active client sessions
- feedback and session logs
- workout logs
- saved routines
- AI-planned next sessions
- planned-vs-completed comparisons
- Telegram conversation history

This is the long-term memory of the app.

## AI Model

The app calls an AI model through OpenRouter.

Current model:

`anthropic/claude-sonnet-4`

The AI model is used for tasks like:

- generating next-session plans
- reviewing client progress
- adjusting routines
- creating training programs
- summarizing the Client Brain

Not every part of the app uses the AI model. Some parts are deterministic code, which keeps cost lower and behavior more reliable.

## LangSmith

LangSmith is the observability layer.

In plain language, LangSmith lets you see what the AI system is doing behind the scenes.

It records things like:

- when a workflow starts
- what model call happened
- which client was involved
- whether validation passed
- whether the plan needed repair
- whether plan memory was saved
- whether planned-vs-completed comparison was saved

This is very important because it turns the project from “AI output appeared somehow” into a traceable AI engineering system.

## LangGraph

LangGraph is used to structure the app’s AI workflows into steps.

Instead of one giant prompt doing everything, the app now has workflow nodes.

### `/log` Workflow

The `/log` workflow has 3 LangGraph nodes:

1. `extract_dates`
2. `extract_structure`
3. `summarize_dates`

This workflow does not call the AI model. It uses code to extract useful information from your coaching notes.

It pulls out things like:

- session date
- session type
- exercises
- loads
- set and rep mentions
- pain mentions
- wins
- risks

### `/next_session` Workflow

The `/next_session` workflow has 7 LangGraph nodes:

1. `load_context`
2. `structured_planning_snapshot`
3. `generate_plan`
4. `validate_plan`
5. `repair_plan`
6. `finalize`
7. `save_plan_memory`

Normally only `generate_plan` calls the AI model.

If the first plan has problems, `repair_plan` may call the model again.

So a normal `/next_session` usually costs 1 AI call. If repair is needed, it costs 2 AI calls.

## The Intelligence Loop

This is the most important part of the app.

The app now has a coaching memory loop:

1. You generate a next-session plan.
2. The app saves what it prescribed.
3. You later log what actually happened.
4. The app compares the plan against the completed session.
5. Future plans use that comparison.

That means the app can reason about:

- what was planned
- what was actually completed
- what exercises matched
- what was missed
- what extra work happened
- whether pain was logged
- whether load data was recorded
- whether the next plan should progress, repeat, regress, or change direction

This is the point where the bot becomes more like a coaching assistant than a normal chatbot.

## Client Brain

The `/client_brain` command gives a high-level summary of the active client.

It looks at the training memory and summarizes:

- current training state
- what is working
- risks and watch-outs
- planned-vs-completed patterns
- next coaching priorities
- what data should be logged next

This is useful before a session because it gives you a fast coaching briefing.

## Security

The app has several safety layers:

- Telegram webhook secret protection
- API key protection for `/api` routes
- owner/whitelist checks for bot users
- Google Secret Manager for sensitive values
- Cloud Run environment variables
- no public unauthenticated access to client API data

The public health URL returns a simple alive message, but protected data routes reject unauthorized access.

## Cost

The main cost comes from AI model calls.

The current model is priced around:

- $3 per 1 million input tokens
- $15 per 1 million output tokens

In practical terms, one `/next_session` generation will often cost a few cents, depending on how much memory is loaded and how long the answer is.

The deterministic workflow steps, Firestore reads/writes, and Telegram buttons are much cheaper compared to model calls.

## Current Stack Summary

- Frontend: Telegram
- Bot setup: BotFather / Telegram Bot API
- Backend: Python Flask
- Hosting: Google Cloud Run
- Database: Google Firestore
- Secrets: Google Secret Manager and Cloud Run env vars
- AI model access: OpenRouter
- Model: Claude Sonnet 4
- Agent workflow: LangGraph
- AI observability: LangSmith
- Memory: Firestore collections
- Deployment: Google Cloud Build + Cloud Run

## What Makes This Strong

The strength of this project is that it is built around a real business workflow.

It is not a demo where someone chats with an AI for fun. It solves a real personal trainer problem:

- remembering client history
- planning the next session
- adapting based on real logs
- tracking missed work
- comparing planned vs completed training
- giving the coach a quick summary before decisions

That makes it a strong AI engineering portfolio project because it shows product thinking, backend engineering, cloud deployment, data modeling, AI workflow design, and observability.

## What Still Needs Improvement

The biggest technical improvement is structure.

Most of the logic is still inside one large `backend/app.py` file. It works, but over time it should be split into smaller modules:

- Telegram handlers
- Firestore services
- LangGraph workflows
- AI/model calls
- formatting helpers
- security/auth helpers

The matching between planned exercises and completed exercises can also be improved over time.

Right now it is practical and useful, but later it could become more advanced with better exercise normalization or embeddings.

## Simple Explanation

If someone asks what you built, you can say:

“I built a Telegram-based AI coaching assistant for personal trainers. It runs on Google Cloud Run, stores client memory in Firestore, uses LangGraph to structure AI workflows, LangSmith to trace and debug the AI system, and OpenRouter/Claude for generation. It can log sessions, generate next-session plans, remember what it prescribed, compare that against what actually happened, and use that feedback to improve future plans.”

That is the clean story.


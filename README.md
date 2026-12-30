# Finovo

AI budget planner. Sign up, track expenses and savings goals, get an AI-generated monthly budget plan, and chat with an AI advisor (Aria).

**Stack:** FastAPI · SQLite · Google Gemini API · JWT login (bcrypt) · plain HTML/CSS/JS frontend

## Features
- Email + password accounts with JWT tokens; every request is checked so users can only see their own data
- Input validation, per-user rate limits on AI endpoints, clean error messages (AI errors never leak details)
- Automated tests (pytest) and a GitHub Actions workflow
- Dockerfile for deployment

## Run it locally

```bash
cd backend
python -m venv venv
venv\Scripts\activate            # Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
copy .env.example .env           # Mac/Linux: cp .env.example .env
```

Edit `backend/.env` and set `GEMINI_API_KEY` (free: https://aistudio.google.com/apikey) and `JWT_SECRET`
(generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"`).

```bash
python -m uvicorn main:app --reload
```

API docs: http://127.0.0.1:8000/docs

Frontend (second terminal):

```bash
cd frontend
python -m http.server 5500
```

Open http://localhost:5500

## Tests

```bash
cd backend
pip install -r requirements-dev.txt
pytest
```

## Deploy

**Backend (Render / Railway / Fly.io):** build from `backend/Dockerfile` (or run `uvicorn main:app --host 0.0.0.0 --port $PORT`). Set these environment variables in the host's dashboard:

| Variable | Value |
|---|---|
| `ENVIRONMENT` | `production` |
| `JWT_SECRET` | long random string (32+ chars) |
| `GEMINI_API_KEY` | your key |
| `ALLOWED_ORIGINS` | your frontend URL, e.g. `https://finovo.netlify.app` |
| `TRUST_PROXY` | `1` |
| `DATABASE_PATH` | a path on a persistent disk, e.g. `/data/budget.db` |

Health check URL: `/health`

**Frontend (Netlify):** drag the `frontend` folder onto Netlify. Before deploying, set the backend address at the top of `frontend/app.js` (`const API = ...`).

## Known limitations / next steps
- SQLite on one server: move to PostgreSQL (+ Alembic migrations) before many users
- Rate limits are in memory, so they reset on restart and aren't shared between servers (use Redis)
- No email verification or password reset yet
- Login token is kept in `localStorage`; httpOnly cookies would be safer
- AI output is general guidance, not professional financial advice

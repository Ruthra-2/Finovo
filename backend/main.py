"""Finovo API — AI budget planner (FastAPI + SQLite + Google Gemini)."""
import asyncio
import json
import logging
import os
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Literal, Optional

import bcrypt
import httpx
import jwt
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

load_dotenv()  # read backend/.env (real environment variables win)

# ── Config ────────────────────────────────────────────────────────────────────
ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
IS_PROD = ENVIRONMENT == "production"
DB_PATH = os.getenv("DATABASE_PATH", "budget.db")
ALLOWED_ORIGINS = [o.strip() for o in os.getenv(
    "ALLOWED_ORIGINS", "http://localhost:5500,http://127.0.0.1:5500").split(",") if o.strip()]
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
AI_RATE_LIMIT_PER_MIN = int(os.getenv("AI_RATE_LIMIT_PER_MIN", "10"))
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "12"))

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("finovo")

JWT_SECRET = os.getenv("JWT_SECRET", "")
if IS_PROD and len(JWT_SECRET) < 32:
    raise RuntimeError("JWT_SECRET must be set to a random string of 32+ characters in production")
if not JWT_SECRET:
    JWT_SECRET = secrets.token_urlsafe(32)
    log.warning("JWT_SECRET is not set: using a temporary one. Logins reset on every restart. "
                "Add JWT_SECRET to backend/.env")

# Optional error tracking: `pip install sentry-sdk` and set SENTRY_DSN
if os.getenv("SENTRY_DSN"):
    try:
        import sentry_sdk
        sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], environment=ENVIRONMENT)
    except ImportError:
        log.warning("SENTRY_DSN is set but sentry-sdk is not installed")

app = FastAPI(
    title="AI Budget Planner API",
    docs_url=None if IS_PROD else "/docs",
    redoc_url=None,
    openapi_url=None if IS_PROD else "/openapi.json",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,  # we use a bearer token header, not cookies
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

# ── Database ──────────────────────────────────────────────────────────────────
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                monthly_income REAL NOT NULL,
                currency TEXT DEFAULT 'USD',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                amount REAL NOT NULL,
                description TEXT,
                date TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                target_amount REAL NOT NULL,
                saved_amount REAL DEFAULT 0,
                deadline TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS budget_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                plan_json TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
        """)
        # Small migration so databases created before login existed keep working
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "email" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
        if "password_hash" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
        conn.executescript("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email);
            CREATE INDEX IF NOT EXISTS idx_expenses_user ON expenses(user_id);
            CREATE INDEX IF NOT EXISTS idx_goals_user ON goals(user_id);
            CREATE INDEX IF NOT EXISTS idx_plans_user ON budget_plans(user_id);
        """)


init_db()

# ── Rate limiting (in memory, per process) ────────────────────────────────────
_hits: dict = defaultdict(deque)


def rate_limit(key: str, limit: int, window: int = 60):
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Too many requests. Please wait a minute and try again.")
    q.append(now)


def client_ip(request: Request) -> str:
    # Behind a proxy (Render, Railway...) set TRUST_PROXY=1 to use X-Forwarded-For
    if os.getenv("TRUST_PROXY") == "1":
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

# ── Auth ──────────────────────────────────────────────────────────────────────
bearer = HTTPBearer(auto_error=False)
_DUMMY_HASH = bcrypt.hashpw(b"not-a-real-password", bcrypt.gensalt())


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


def check_password(pw: str, hashed: Optional[str]) -> bool:
    raw = pw.encode()
    if len(raw) > 72:  # bcrypt limit; signup never allows this
        return False
    target = hashed.encode() if hashed else _DUMMY_HASH  # same work if the user doesn't exist
    ok = bcrypt.checkpw(raw, target)
    return ok and bool(hashed)


def make_token(user_id: int) -> str:
    exp = datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRE_HOURS)
    return jwt.encode({"sub": str(user_id), "exp": exp}, JWT_SECRET, algorithm="HS256")


def current_user(creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> dict:
    unauthorized = HTTPException(401, "Please log in.", headers={"WWW-Authenticate": "Bearer"})
    if not creds:
        raise unauthorized
    try:
        payload = jwt.decode(creds.credentials, JWT_SECRET, algorithms=["HS256"])
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise unauthorized
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise unauthorized
    return dict(row)


def ai_limited_user(user: dict = Depends(current_user)) -> dict:
    rate_limit(f"ai:{user['id']}", AI_RATE_LIMIT_PER_MIN)
    return user


def public_user(u: dict) -> dict:
    return {"id": u["id"], "name": u["name"], "email": u.get("email"),
            "monthly_income": u["monthly_income"], "currency": u["currency"]}

# ── Models (input validation) ─────────────────────────────────────────────────
EMAIL_RE = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
ShortText = Annotated[str, Field(min_length=1, max_length=40)]


class _Stripped(BaseModel):
    """Base model: trims whitespace from every string field before validating."""
    @field_validator("*", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v


class SignupIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    email: str = Field(max_length=254, pattern=EMAIL_RE)
    password: str = Field(min_length=8, max_length=72)
    monthly_income: float = Field(gt=0, lt=1e9)
    currency: str = Field("USD", pattern=r"^[A-Z]{3}$")

    @field_validator("name", "currency", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v  # (passwords are kept exactly as typed)

    @field_validator("email", mode="before")
    @classmethod
    def _lower(cls, v):
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("password")
    @classmethod
    def _bytes_ok(cls, v):
        if len(v.encode()) > 72:
            raise ValueError("password is too long")
        return v


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


class ExpenseIn(_Stripped):
    category: str = Field(min_length=1, max_length=40)
    amount: float = Field(gt=0, lt=1e9)
    description: str = Field("", max_length=200)


class GoalIn(_Stripped):
    title: str = Field(min_length=1, max_length=80)
    target_amount: float = Field(gt=0, lt=1e12)
    saved_amount: float = Field(0, ge=0, lt=1e12)
    deadline: Optional[str] = Field(None, pattern=DATE_RE)


class GoalUpdate(BaseModel):
    saved_amount: float = Field(ge=0, lt=1e12)


class BudgetRequest(_Stripped):
    lifestyle: Literal["frugal", "balanced", "comfortable"]
    priorities: List[ShortText] = Field(min_length=1, max_length=10)


class HistoryItem(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class ChatIn(_Stripped):
    message: str = Field(min_length=1, max_length=1000)
    history: List[HistoryItem] = Field(default_factory=list, max_length=20)

# ── Health ────────────────────────────────────────────────────────────────────
@app.get("/health")
def health():
    with db() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}

# ── Auth endpoints ────────────────────────────────────────────────────────────
@app.post("/auth/signup")
def signup(data: SignupIn, request: Request):
    rate_limit(f"signup:{client_ip(request)}", 5)
    pw_hash = hash_password(data.password)
    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO users (name, email, password_hash, monthly_income, currency) VALUES (?,?,?,?,?)",
                (data.name, data.email, pw_hash, data.monthly_income, data.currency))
            user_id = cur.lastrowid
            row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "An account with this email already exists.")
    return {"token": make_token(user_id), "user": public_user(dict(row))}


@app.post("/auth/login")
def login(data: LoginIn, request: Request):
    rate_limit(f"login:{client_ip(request)}", 10)
    email = data.email.strip().lower()
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    user = dict(row) if row else None
    if not check_password(data.password, user["password_hash"] if user else None):
        raise HTTPException(401, "Incorrect email or password.")
    return {"token": make_token(user["id"]), "user": public_user(user)}


@app.get("/users/me")
def me(user: dict = Depends(current_user)):
    return public_user(user)

# ── Expenses ──────────────────────────────────────────────────────────────────
@app.post("/expenses")
def add_expense(data: ExpenseIn, user: dict = Depends(current_user)):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO expenses (user_id, category, amount, description) VALUES (?,?,?,?)",
            (user["id"], data.category, data.amount, data.description))
        exp_id = cur.lastrowid
    return {"id": exp_id, **data.model_dump()}


@app.get("/expenses")
def get_expenses(limit: int = Query(200, ge=1, le=1000), user: dict = Depends(current_user)):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM expenses WHERE user_id=? ORDER BY date DESC, id DESC LIMIT ?",
            (user["id"], limit)).fetchall()
    return [dict(r) for r in rows]


@app.delete("/expenses/{expense_id}")
def delete_expense(expense_id: int, user: dict = Depends(current_user)):
    with db() as conn:
        cur = conn.execute("DELETE FROM expenses WHERE id=? AND user_id=?", (expense_id, user["id"]))
    if cur.rowcount == 0:
        raise HTTPException(404, "Expense not found")
    return {"deleted": expense_id}

# ── Goals ─────────────────────────────────────────────────────────────────────
@app.post("/goals")
def add_goal(data: GoalIn, user: dict = Depends(current_user)):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO goals (user_id, title, target_amount, saved_amount, deadline) VALUES (?,?,?,?,?)",
            (user["id"], data.title, data.target_amount, data.saved_amount, data.deadline))
        goal_id = cur.lastrowid
    return {"id": goal_id, **data.model_dump()}


@app.get("/goals")
def get_goals(user: dict = Depends(current_user)):
    with db() as conn:
        rows = conn.execute("SELECT * FROM goals WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
    return [dict(r) for r in rows]


@app.patch("/goals/{goal_id}")
def update_goal(goal_id: int, data: GoalUpdate, user: dict = Depends(current_user)):
    with db() as conn:
        cur = conn.execute("UPDATE goals SET saved_amount=? WHERE id=? AND user_id=?",
                           (data.saved_amount, goal_id, user["id"]))
    if cur.rowcount == 0:
        raise HTTPException(404, "Goal not found")
    return {"updated": goal_id, "saved_amount": data.saved_amount}


@app.delete("/goals/{goal_id}")
def delete_goal(goal_id: int, user: dict = Depends(current_user)):
    with db() as conn:
        cur = conn.execute("DELETE FROM goals WHERE id=? AND user_id=?", (goal_id, user["id"]))
    if cur.rowcount == 0:
        raise HTTPException(404, "Goal not found")
    return {"deleted": goal_id}

# ── Gemini ────────────────────────────────────────────────────────────────────
class AIError(Exception):
    """Any failure talking to the AI service. Details are logged, never shown to users."""


RETRY_STATUS = {429, 500, 502, 503, 504}


async def call_gemini(messages: list, system: str = "", json_mode: bool = False) -> str:
    """Call the Gemini REST API. `messages` use {"role": "user"|"assistant", "content": str}."""
    if not GEMINI_API_KEY:
        raise AIError("GEMINI_API_KEY is not set")

    contents = [
        {"role": "model" if m.get("role") == "assistant" else "user",
         "parts": [{"text": m.get("content", "")}]}
        for m in messages
    ]
    gen_config = {"maxOutputTokens": 4096}
    if "gemini-2.5" in GEMINI_MODEL:
        # 2.5 models use a token budget; 0 turns "thinking" off so it can't eat the answer
        gen_config["thinkingConfig"] = {"thinkingBudget": 0}
    # Gemini 3.x models use thinking *levels* (default is fine), so we send nothing for them
    if json_mode:
        gen_config["responseMimeType"] = "application/json"
    body = {"contents": contents, "generationConfig": gen_config}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    data = None
    async with httpx.AsyncClient(timeout=30) as client:
        for attempt in (1, 2):  # one retry for temporary failures
            try:
                resp = await client.post(url, headers={"x-goog-api-key": GEMINI_API_KEY}, json=body)
            except httpx.HTTPError as e:
                if attempt == 2:
                    raise AIError(f"network error: {e!r}")
                await asyncio.sleep(1)
                continue
            if resp.status_code == 200:
                data = resp.json()
                break
            if resp.status_code in RETRY_STATUS and attempt == 1:
                await asyncio.sleep(1.5)
                continue
            raise AIError(f"Gemini API {resp.status_code}: {resp.text[:300]}")
    try:
        candidate = data["candidates"][0]
        # An answer can arrive split over several parts: join all the visible text
        text = "".join(p.get("text", "") for p in candidate["content"]["parts"] if not p.get("thought"))
    except (KeyError, IndexError, TypeError, AttributeError):
        raise AIError(f"Gemini returned no text: {str(data)[:300]}")
    if not text.strip():
        raise AIError(f"Gemini returned empty text: {str(data)[:300]}")
    reason = candidate.get("finishReason")
    if reason and reason != "STOP":
        log.warning("Gemini finished early (finishReason=%s)", reason)
    return text


def parse_json_reply(text: str):
    """Parse JSON even if the model wrapped it in ```json fences."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return json.loads(text)


def ai_unavailable(e: Exception) -> HTTPException:
    log.error("AI request failed: %s", e)
    if isinstance(e, AIError):
        return HTTPException(502, "The AI service is unavailable right now. Please try again in a moment.")
    return HTTPException(502, "The AI returned an unexpected answer. Please try again.")

# ── AI Budget Plan ────────────────────────────────────────────────────────────
@app.post("/ai/budget-plan")
async def generate_budget_plan(data: BudgetRequest, user: dict = Depends(ai_limited_user)):
    with db() as conn:
        expenses = conn.execute(
            "SELECT category, SUM(amount) as total FROM expenses WHERE user_id=? GROUP BY category",
            (user["id"],)).fetchall()
    expense_summary = {r["category"]: r["total"] for r in expenses}
    total_expenses = sum(expense_summary.values())

    system = """You are an expert personal finance advisor. Generate a detailed, personalized monthly budget plan.
Always respond with ONLY valid JSON in this exact format:
{
  "summary": "2-3 sentence overview",
  "total_income": number,
  "recommended_allocations": [
    {"category": "string", "amount": number, "percentage": number, "tip": "string"}
  ],
  "savings_rate": number,
  "monthly_savings": number,
  "insights": ["insight1", "insight2", "insight3"],
  "action_items": ["action1", "action2", "action3"]
}"""

    prompt = f"""Create a budget plan for:
- Name: {user['name']}
- Monthly Income: {user['currency']} {user['monthly_income']}
- Lifestyle: {data.lifestyle}
- Priorities: {', '.join(data.priorities)}
- Current Monthly Expenses: {json.dumps(expense_summary)}
- Total Current Expenses: {user['currency']} {total_expenses}

Generate a realistic, actionable budget plan tailored to their lifestyle and priorities."""

    try:
        result = await call_gemini([{"role": "user", "content": prompt}], system, json_mode=True)
        plan = parse_json_reply(result)
        if not isinstance(plan, dict):
            raise ValueError("plan is not a JSON object")
    except (AIError, ValueError) as e:  # json.JSONDecodeError is a ValueError
        raise ai_unavailable(e)

    with db() as conn:
        conn.execute("INSERT INTO budget_plans (user_id, plan_json) VALUES (?,?)",
                     (user["id"], json.dumps(plan)))
    return plan


@app.get("/ai/budget-plan/latest")
def get_latest_plan(user: dict = Depends(current_user)):
    with db() as conn:
        row = conn.execute(
            "SELECT plan_json, created_at FROM budget_plans WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (user["id"],)).fetchone()
    if not row:
        return None
    return {**json.loads(row["plan_json"]), "created_at": row["created_at"]}

# ── AI Chat ───────────────────────────────────────────────────────────────────
@app.post("/ai/chat")
async def chat(data: ChatIn, user: dict = Depends(ai_limited_user)):
    with db() as conn:
        expenses = conn.execute(
            "SELECT category, SUM(amount) as total FROM expenses WHERE user_id=? GROUP BY category",
            (user["id"],)).fetchall()
        goals = conn.execute("SELECT title, target_amount, saved_amount, deadline FROM goals WHERE user_id=?",
                             (user["id"],)).fetchall()
    expense_summary = {r["category"]: r["total"] for r in expenses}
    goals_list = [dict(g) for g in goals]

    system = f"""You are a friendly, expert personal finance advisor named Aria.
You are helping {user['name']} manage their finances.

Their financial profile:
- Monthly Income: {user['currency']} {user['monthly_income']}
- Current Expenses by category: {json.dumps(expense_summary)}
- Savings Goals: {json.dumps(goals_list)}

Rules:
- Answer only what the user asked. For a greeting or small talk ("hi", "thanks"), reply in one or two short sentences and ask how you can help. Do not summarise their finances unless asked.
- Keep replies under about 120 words unless they ask for detail. Be warm and specific, using their actual numbers only when relevant.
- Always finish your last sentence.
This is general guidance, not professional financial advice."""

    messages = [h.model_dump() for h in data.history] + [{"role": "user", "content": data.message}]
    try:
        reply = await call_gemini(messages, system)
    except AIError as e:
        raise ai_unavailable(e)
    return {"reply": reply}

# ── Analytics ─────────────────────────────────────────────────────────────────
@app.get("/analytics")
def get_analytics(user: dict = Depends(current_user)):
    with db() as conn:
        by_category = conn.execute(
            "SELECT category, SUM(amount) as total, COUNT(*) as count FROM expenses WHERE user_id=? GROUP BY category",
            (user["id"],)).fetchall()
        total_spent = conn.execute(
            "SELECT COALESCE(SUM(amount),0) as total FROM expenses WHERE user_id=?", (user["id"],)
        ).fetchone()["total"]
    income = user["monthly_income"]
    remaining = income - total_spent
    return {
        "income": income,
        "total_spent": total_spent,
        "remaining": remaining,
        "savings_rate": round((remaining / income * 100) if income > 0 else 0, 1),
        "by_category": [dict(r) for r in by_category],
        "currency": user["currency"],
    }

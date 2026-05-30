from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional
import sqlite3
import json
import os
import httpx
from datetime import datetime

app = FastAPI(title="AI Budget Planner API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Database ──────────────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect("budget.db", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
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
    conn.commit()
    conn.close()

init_db()

# ── Models ────────────────────────────────────────────────────────────────────
class UserCreate(BaseModel):
    name: str
    monthly_income: float
    currency: str = "USD"

class ExpenseCreate(BaseModel):
    user_id: int
    category: str
    amount: float
    description: Optional[str] = ""

class GoalCreate(BaseModel):
    user_id: int
    title: str
    target_amount: float
    saved_amount: float = 0
    deadline: Optional[str] = None

class GoalUpdate(BaseModel):
    saved_amount: float

class BudgetRequest(BaseModel):
    user_id: int
    lifestyle: str  # "frugal" | "balanced" | "comfortable"
    priorities: List[str]  # e.g. ["savings", "travel", "food"]

class ChatMessage(BaseModel):
    user_id: int
    message: str
    history: List[dict] = []

# ── Users ─────────────────────────────────────────────────────────────────────
@app.post("/users")
def create_user(data: UserCreate):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO users (name, monthly_income, currency) VALUES (?,?,?)",
        (data.name, data.monthly_income, data.currency)
    )
    conn.commit()
    user_id = cur.lastrowid
    conn.close()
    return {"id": user_id, "name": data.name, "monthly_income": data.monthly_income, "currency": data.currency}

@app.get("/users/{user_id}")
def get_user(user_id: int):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    if not user:
        raise HTTPException(404, "User not found")
    return dict(user)

# ── Expenses ──────────────────────────────────────────────────────────────────
@app.post("/expenses")
def add_expense(data: ExpenseCreate):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO expenses (user_id, category, amount, description) VALUES (?,?,?,?)",
        (data.user_id, data.category, data.amount, data.description)
    )
    conn.commit()
    exp_id = cur.lastrowid
    conn.close()
    return {"id": exp_id, **data.dict()}

@app.get("/expenses/{user_id}")
def get_expenses(user_id: int):
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM expenses WHERE user_id=? ORDER BY date DESC", (user_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.delete("/expenses/{expense_id}")
def delete_expense(expense_id: int):
    conn = get_db()
    conn.execute("DELETE FROM expenses WHERE id=?", (expense_id,))
    conn.commit()
    conn.close()
    return {"deleted": expense_id}

# ── Goals ─────────────────────────────────────────────────────────────────────
@app.post("/goals")
def add_goal(data: GoalCreate):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO goals (user_id, title, target_amount, saved_amount, deadline) VALUES (?,?,?,?,?)",
        (data.user_id, data.title, data.target_amount, data.saved_amount, data.deadline)
    )
    conn.commit()
    goal_id = cur.lastrowid
    conn.close()
    return {"id": goal_id, **data.dict()}

@app.get("/goals/{user_id}")
def get_goals(user_id: int):
    conn = get_db()
    rows = conn.execute("SELECT * FROM goals WHERE user_id=?", (user_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.patch("/goals/{goal_id}")
def update_goal(goal_id: int, data: GoalUpdate):
    conn = get_db()
    conn.execute("UPDATE goals SET saved_amount=? WHERE id=?", (data.saved_amount, goal_id))
    conn.commit()
    conn.close()
    return {"updated": goal_id, "saved_amount": data.saved_amount}

@app.delete("/goals/{goal_id}")
def delete_goal(goal_id: int):
    conn = get_db()
    conn.execute("DELETE FROM goals WHERE id=?", (goal_id,))
    conn.commit()
    conn.close()
    return {"deleted": goal_id}

# ── AI Budget Plan ────────────────────────────────────────────────────────────
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

async def call_claude(messages: list, system: str = "") -> str:
    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": "claude-sonnet-4-20250514",
        "max_tokens": 1500,
        "system": system,
        "messages": messages,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post("https://api.anthropic.com/v1/messages", headers=headers, json=body)
        resp.raise_for_status()
        return resp.json()["content"][0]["text"]

@app.post("/ai/budget-plan")
async def generate_budget_plan(data: BudgetRequest):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (data.user_id,)).fetchone()
    expenses = conn.execute(
        "SELECT category, SUM(amount) as total FROM expenses WHERE user_id=? GROUP BY category",
        (data.user_id,)
    ).fetchall()
    conn.close()

    if not user:
        raise HTTPException(404, "User not found")

    user = dict(user)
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
        result = await call_claude([{"role": "user", "content": prompt}], system)
        plan = json.loads(result)

        conn = get_db()
        conn.execute(
            "INSERT INTO budget_plans (user_id, plan_json) VALUES (?,?)",
            (data.user_id, json.dumps(plan))
        )
        conn.commit()
        conn.close()
        return plan
    except Exception as e:
        raise HTTPException(500, f"AI error: {str(e)}")

@app.get("/ai/budget-plan/{user_id}/latest")
def get_latest_plan(user_id: int):
    conn = get_db()
    row = conn.execute(
        "SELECT plan_json, created_at FROM budget_plans WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
        (user_id,)
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {**json.loads(row["plan_json"]), "created_at": row["created_at"]}

# ── AI Chat ───────────────────────────────────────────────────────────────────
@app.post("/ai/chat")
async def chat(data: ChatMessage):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (data.user_id,)).fetchone()
    expenses = conn.execute(
        "SELECT category, SUM(amount) as total FROM expenses WHERE user_id=? GROUP BY category",
        (data.user_id,)
    ).fetchall()
    goals = conn.execute("SELECT * FROM goals WHERE user_id=?", (data.user_id,)).fetchall()
    conn.close()

    if not user:
        raise HTTPException(404, "User not found")

    user = dict(user)
    expense_summary = {r["category"]: r["total"] for r in expenses}
    goals_list = [dict(g) for g in goals]

    system = f"""You are a friendly, expert personal finance advisor named Aria.
You are helping {user['name']} manage their finances.

Their financial profile:
- Monthly Income: {user['currency']} {user['monthly_income']}
- Current Expenses by category: {json.dumps(expense_summary)}
- Savings Goals: {json.dumps(goals_list)}

Be concise, warm, and actionable. Give specific advice based on their actual numbers."""

    messages = data.history + [{"role": "user", "content": data.message}]

    try:
        reply = await call_claude(messages, system)
        return {"reply": reply}
    except Exception as e:
        raise HTTPException(500, f"AI error: {str(e)}")

# ── Analytics ─────────────────────────────────────────────────────────────────
@app.get("/analytics/{user_id}")
def get_analytics(user_id: int):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    by_category = conn.execute(
        "SELECT category, SUM(amount) as total, COUNT(*) as count FROM expenses WHERE user_id=? GROUP BY category",
        (user_id,)
    ).fetchall()
    total_spent = conn.execute(
        "SELECT COALESCE(SUM(amount),0) as total FROM expenses WHERE user_id=?", (user_id,)
    ).fetchone()["total"]
    conn.close()

    if not user:
        raise HTTPException(404, "User not found")

    user = dict(user)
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
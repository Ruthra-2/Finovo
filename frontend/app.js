// ============================================================
// Finovo frontend — talks to the FastAPI backend
// ============================================================
const API = window.FINOVO_API || "http://127.0.0.1:8000";   // change this when you host the backend

const $ = (s) => document.querySelector(s);
const state = { user: null, history: [] };

// ---------- helpers ----------
function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function money(n) {
  const cur = (state.user && state.user.currency) || "USD";
  try {
    return new Intl.NumberFormat(undefined, { style: "currency", currency: cur, maximumFractionDigits: 0 }).format(n || 0);
  } catch { return cur + " " + Math.round(n || 0); }
}

let toastTimer;
function toast(msg, ok = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (ok ? " ok" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 5000);
}

const getToken = () => localStorage.getItem("finovo-token");

async function api(path, options = {}) {
  let res;
  const headers = { "Content-Type": "application/json" };
  if (getToken()) headers.Authorization = "Bearer " + getToken();
  try {
    res = await fetch(API + path, {
      headers,
      ...options,
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
  } catch {
    throw new Error("Can't reach the backend. Is it running at " + API + " ?");
  }
  const data = await res.json().catch(() => null);
  if (res.status === 401 && !path.startsWith("/auth/")) {
    showSetup();
    throw new Error("Your session expired. Please log in again.");
  }
  if (!res.ok) {
    let detail = data && data.detail;
    if (Array.isArray(detail)) {
      detail = detail.map((d) => (d.loc ? d.loc[d.loc.length - 1] + ": " : "") + d.msg).join(", ");
    }
    throw new Error(detail || "Request failed (" + res.status + ")");
  }
  return data;
}

async function run(btn, fn) {
  if (btn) btn.disabled = true;
  try { await fn(); } catch (e) { toast(e.message); }
  finally { if (btn) btn.disabled = false; }
}

// ---------- views ----------
function showSetup() {
  state.user = null;
  localStorage.removeItem("finovo-token");
  $("#setupView").hidden = false;
  $("#appView").hidden = true;
  $("#topbarRight").hidden = true;
}

async function startSession() {
  const user = await api("/users/me");
  state.user = user;
  state.history = [];
  $("#userLabel").textContent = user.name;
  $("#topbarRight").hidden = false;
  $("#setupView").hidden = true;
  $("#appView").hidden = false;
  await refreshAll();
  loadLatestPlan();
}

async function refreshAll() {
  await Promise.all([loadOverview(), loadExpenses(), loadGoals()]);
}

// ---------- tabs ----------
$("#tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tab]");
  if (!b) return;
  document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("active", x === b));
  document.querySelectorAll(".tab").forEach((t) => (t.hidden = t.id !== "tab-" + b.dataset.tab));
});

// ---------- sign up / log in ----------
$("#authTabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-auth]");
  if (!b) return;
  document.querySelectorAll("#authTabs button").forEach((x) => x.classList.toggle("active", x === b));
  $("#signupForm").hidden = b.dataset.auth !== "signup";
  $("#loginForm").hidden = b.dataset.auth !== "login";
});

async function finishAuth(data) {
  localStorage.setItem("finovo-token", data.token);
  await startSession();
}

$("#signupForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  run(f.querySelector("button"), async () => {
    const data = await api("/auth/signup", {
      method: "POST",
      body: {
        name: f.name.value.trim(),
        email: f.email.value.trim(),
        password: f.password.value,
        monthly_income: parseFloat(f.monthly_income.value),
        currency: f.currency.value,
      },
    });
    f.reset();
    await finishAuth(data);
  });
});

$("#loginForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  run(f.querySelector("button"), async () => {
    const data = await api("/auth/login", {
      method: "POST",
      body: { email: f.email.value.trim(), password: f.password.value },
    });
    f.reset();
    await finishAuth(data);
  });
});

$("#logoutBtn").addEventListener("click", showSetup);

// ---------- overview ----------
async function loadOverview() {
  const a = await api("/analytics");
  $("#stIncome").textContent = money(a.income);
  $("#stSpent").textContent = money(a.total_spent);
  const rem = $("#stRemaining");
  rem.textContent = money(a.remaining);
  rem.classList.toggle("neg", a.remaining < 0);
  $("#stRate").textContent = a.savings_rate + "%";

  const max = Math.max(...a.by_category.map((c) => c.total), 1);
  $("#catBars").innerHTML = a.by_category.length
    ? a.by_category
        .sort((x, y) => y.total - x.total)
        .map((c) => `
          <div class="bar-row">
            <div class="bar-head"><span>${esc(c.category)} <span class="muted">(${c.count})</span></span><span>${money(c.total)}</span></div>
            <div class="bar"><span style="width:${(c.total / max) * 100}%"></span></div>
          </div>`).join("")
    : '<p class="empty">No expenses yet. Add some in the Expenses tab.</p>';
}

// ---------- expenses ----------
async function loadExpenses() {
  const list = await api("/expenses");
  $("#expenseList").innerHTML = list.length
    ? list.map((x) => `
        <div class="list-item">
          <div class="li-main">
            <div class="li-title"><span class="pill">${esc(x.category)}</span>${money(x.amount)}</div>
            <div class="li-sub">${esc(x.description || "")} ${x.description ? "· " : ""}${esc((x.date || "").slice(0, 10))}</div>
          </div>
          <button class="btn btn-danger btn-sm" data-del-expense="${Number(x.id)}">Delete</button>
        </div>`).join("")
    : '<p class="empty">No expenses yet.</p>';
}

$("#expenseForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  run(f.querySelector("button"), async () => {
    await api("/expenses", {
      method: "POST",
      body: {
        category: f.category.value.trim(),
        amount: parseFloat(f.amount.value),
        description: f.description.value.trim(),
      },
    });
    f.reset();
    await Promise.all([loadExpenses(), loadOverview()]);
  });
});

$("#expenseList").addEventListener("click", (e) => {
  const b = e.target.closest("[data-del-expense]");
  if (!b) return;
  run(b, async () => {
    await api("/expenses/" + b.dataset.delExpense, { method: "DELETE" });
    await Promise.all([loadExpenses(), loadOverview()]);
  });
});

// ---------- goals ----------
async function loadGoals() {
  const goals = await api("/goals");
  $("#goalList").innerHTML = goals.length
    ? goals.map((g) => {
        const pct = Math.min(100, g.target_amount > 0 ? (g.saved_amount / g.target_amount) * 100 : 0);
        return `
        <div class="card goal">
          <div class="list-item" style="border:none;padding:0">
            <div class="li-main">
              <div class="li-title">${esc(g.title)}</div>
              <div class="li-sub">${money(g.saved_amount)} of ${money(g.target_amount)} · ${Math.round(pct)}%${g.deadline ? " · by " + esc(g.deadline) : ""}</div>
            </div>
            <button class="btn btn-danger btn-sm" data-del-goal="${Number(g.id)}">Delete</button>
          </div>
          <div class="bar"><span style="width:${pct}%"></span></div>
          <div class="goal-actions">
            <input type="number" min="0" step="any" placeholder="New saved amount" data-goal-input="${Number(g.id)}">
            <button class="btn btn-ghost btn-sm" data-upd-goal="${Number(g.id)}">Update saved</button>
          </div>
        </div>`;
      }).join("")
    : '<div class="card"><p class="empty">No goals yet.</p></div>';
}

$("#goalForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  run(f.querySelector("button"), async () => {
    await api("/goals", {
      method: "POST",
      body: {
        title: f.title.value.trim(),
        target_amount: parseFloat(f.target_amount.value),
        saved_amount: parseFloat(f.saved_amount.value || 0),
        deadline: f.deadline.value || null,
      },
    });
    f.reset();
    f.saved_amount.value = 0;
    await loadGoals();
  });
});

$("#goalList").addEventListener("click", (e) => {
  const del = e.target.closest("[data-del-goal]");
  const upd = e.target.closest("[data-upd-goal]");
  if (del) {
    run(del, async () => { await api("/goals/" + del.dataset.delGoal, { method: "DELETE" }); await loadGoals(); });
  } else if (upd) {
    const input = document.querySelector(`[data-goal-input="${upd.dataset.updGoal}"]`);
    if (input.value === "") return toast("Enter the new saved amount first.");
    run(upd, async () => {
      await api("/goals/" + upd.dataset.updGoal, { method: "PATCH", body: { saved_amount: parseFloat(input.value) } });
      await loadGoals();
    });
  }
});

// ---------- AI plan ----------
function renderPlan(p) {
  const allocs = (p.recommended_allocations || []).map((a) => `
    <div class="alloc">
      <b>${esc(a.category)}</b>
      ${money(a.amount)} <span class="muted">· ${esc(a.percentage)}%</span>
      <div class="tip">${esc(a.tip)}</div>
    </div>`).join("");
  const li = (arr) => (arr || []).map((x) => `<li>${esc(x)}</li>`).join("");
  $("#planResult").innerHTML = `
    <div class="card plan">
      <h3>Your budget plan</h3>
      <p>${esc(p.summary)}</p>
      <div class="stats">
        <div class="stat"><div class="stat-label">Savings rate</div><div class="stat-value">${esc(p.savings_rate)}%</div></div>
        <div class="stat"><div class="stat-label">Monthly savings</div><div class="stat-value">${money(p.monthly_savings)}</div></div>
      </div>
      <div class="plan-grid">${allocs}</div>
      <h3 style="margin-top:20px">Insights</h3><ul>${li(p.insights)}</ul>
      <h3 style="margin-top:20px">Action items</h3><ul>${li(p.action_items)}</ul>
      ${p.created_at ? `<p class="muted" style="margin-top:16px;font-size:13px">Generated ${esc(p.created_at)} (UTC)</p>` : ""}
    </div>`;
}

async function loadLatestPlan() {
  try {
    const p = await api("/ai/budget-plan/latest");
    if (p) renderPlan(p);
    else $("#planResult").innerHTML = "";
  } catch { /* no plan yet */ }
}

$("#planForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  const btn = $("#planBtn");
  run(btn, async () => {
    btn.textContent = "Generating…";
    try {
      const plan = await api("/ai/budget-plan", {
        method: "POST",
        body: {
          lifestyle: f.lifestyle.value,
          priorities: f.priorities.value.split(",").map((s) => s.trim()).filter(Boolean),
        },
      });
      renderPlan(plan);
    } finally { btn.textContent = "Generate plan"; }
  });
});

// ---------- chat ----------
function addMsg(role, text) {
  const d = document.createElement("div");
  d.className = "msg " + (role === "user" ? "user" : "bot");
  d.textContent = text;          // textContent = safe, no HTML injection
  $("#chatLog").appendChild(d);
  $("#chatLog").scrollTop = $("#chatLog").scrollHeight;
}

$("#chatForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  const text = f.message.value.trim();
  if (!text) return;
  addMsg("user", text);
  f.reset();
  run($("#chatBtn"), async () => {
    const data = await api("/ai/chat", {
      method: "POST",
      body: { message: text, history: state.history },
    });
    state.history.push({ role: "user", content: text }, { role: "assistant", content: data.reply });
    addMsg("bot", data.reply);
  });
});

// ---------- start ----------
(async function init() {
  if (getToken()) {
    try { await startSession(); return; } catch { /* token expired or backend down */ }
  }
  showSetup();
})();

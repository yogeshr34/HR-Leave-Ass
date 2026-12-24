"use strict";
/* HR Leave Assistant web app. Vanilla JS, no build step.
 * Security notes:
 * - The session JWT is in an HttpOnly cookie; this script never sees it.
 * - Every state-changing request echoes the CSRF cookie in X-CSRF-Token.
 * - All dynamic text is inserted with textContent (via h()), never innerHTML.
 */

const app = document.getElementById("app");
const toasts = document.getElementById("toasts");
const state = { user: null, chatSession: null, chatLog: [], pendingCount: 0 };

// ---------- tiny DOM helper ----------
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

const SVG_NS = "http://www.w3.org/2000/svg";
const ICONS = {
  home: "M3 10.5 12 4l9 6.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z",
  chat: "M4 5h16v11H8l-4 4z",
  list: "M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01",
  check: "M4 12.5l5 5L20 6.5",
  users: "M16 19v-1a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v1M9.5 10a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM21 19v-1a4 4 0 0 0-3-3.87M15.5 4.13a3 3 0 0 1 0 5.74",
  logout: "M15 4h4v16h-4M10 8l-4 4 4 4M6 12h10",
  menu: "M4 6h16M4 12h16M4 18h16",
  inbox: "M4 13l2.5-7h11L20 13v6H4zM4 13h5l1 2h4l1-2h5",
  key: "M20 8.5a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0zM12.3 11.7 4 20M7 17l2 2M9.5 14.5l2 2",
  calendar: "M4 6h16v14H4zM4 10.5h16M8.5 3v5M15.5 3v5",
};
function icon(name) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

// ---------- formatting ----------
const weekdayFmt = new Intl.DateTimeFormat("en-GB", { weekday: "short", timeZone: "UTC" });
const shortFmt = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
const monthFmt = new Intl.DateTimeFormat("en-GB", { month: "short", timeZone: "UTC" });
const stampFmt = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const asDate = (iso) => new Date(iso + "T00:00:00Z");
// "Tue 29 Dec" / "Tue 29 Dec 2026"
const fmtDay = (iso, withYear) => {
  const d = asDate(iso);
  return `${weekdayFmt.format(d)} ${shortFmt.format(d)}${withYear ? " " + d.getUTCFullYear() : ""}`;
};
const fmtDate = (iso) => fmtDay(iso, true);
const fmtRange = (a, b) => {
  if (a === b) return fmtDate(a);
  const sameYear = a.slice(0, 4) === b.slice(0, 4);
  return `${fmtDay(a, !sameYear)} – ${fmtDay(b, true)}`;
};
const fmtStamp = (iso) => stampFmt.format(new Date(iso.endsWith("Z") ? iso : iso + "Z"));
const firstName = (name) => name.replace(/\s*\(fictional\)\s*/i, "").split(" ")[0];
const initials = (name) => firstName(name).slice(0, 2).toUpperCase();
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const ROLE_LABEL = { employee: "Employee", manager: "Manager", hr: "HR" };
const STATUS_LABEL = { submitted: "Pending", approved: "Approved", rejected: "Rejected", cancelled: "Cancelled" };
const todayIso = () => { const d = new Date(); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 10); };
const newId = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random()).replace(/[^A-Za-z0-9]/g, "").slice(0, 32);

const signed = (n) => (n > 0 ? `+${n}` : n < 0 ? `−${-n}` : "0");
// "Fri 25 Dec (Christmas Day), 2 weekend days" for the days a request does not deduct.
function notCounted(days) {
  const holidays = days.filter((d) => d.label !== "Weekend").map((d) => `${fmtDay(d.date)} (${d.label})`);
  const weekend = days.length - holidays.length;
  return holidays.concat(weekend ? [plural(weekend, "weekend day")] : []).join(", ");
}

const pill = (status) => h("span", { class: `pill pill-${status}` }, STATUS_LABEL[status] || status);
const roleBadge = (role) => h("span", { class: `badge badge-role-${role}` }, ROLE_LABEL[role] || role);

// ---------- API ----------
class ApiError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.code = code; }
}
function readCookie(name) {
  const row = document.cookie.split("; ").find((r) => r.startsWith(name + "="));
  return row ? decodeURIComponent(row.slice(name.length + 1)) : "";
}
async function api(path, { method = "GET", body, headers = {} } = {}) {
  const options = { method, headers: { Accept: "application/json", ...headers }, credentials: "same-origin" };
  if (body !== undefined) { options.headers["Content-Type"] = "application/json"; options.body = JSON.stringify(body); }
  if (method !== "GET") options.headers["X-CSRF-Token"] = readCookie("hr_csrf");
  let response;
  try { response = await fetch(path, options); }
  catch { throw new ApiError(0, "NETWORK", "Can't reach the server. Check that it is running."); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    let message = data.message;
    if (!message && Array.isArray(data.detail)) {
      message = data.detail.map((d) => `${d.loc.filter((p) => p !== "body").join(".")}: ${d.msg}`).join("; ");
    }
    const error = new ApiError(response.status, data.error_code || (response.status === 422 ? "VALIDATION_ERROR" : "ERROR"),
      message || "Something went wrong. Please try again.");
    if (response.status === 401 && state.user) { resetSession(); renderLogin(error.message); }
    if (error.code === "PASSWORD_CHANGE_REQUIRED" && state.user) { state.user.must_change_password = true; renderForcedChange(); }
    throw error;
  }
  return data;
}

function toast(message, kind = "info") {
  const el = h("div", { class: `toast toast-${kind}` }, message);
  toasts.append(el);
  setTimeout(() => el.remove(), kind === "error" ? 6000 : 3500);
}

function busy(button, on, label) {
  if (on) {
    button.dataset.label = button.textContent;
    button.disabled = true;
    button.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), label || button.textContent);
  } else {
    button.disabled = false;
    button.replaceChildren(button.dataset.label || "");
  }
}

function dialog({ title, message, confirmLabel = "Confirm", danger = false, withNote = false }) {
  return new Promise((resolve) => {
    const note = withNote ? h("textarea", { class: "input", rows: 3, maxlength: 300, placeholder: "Optional note for the employee", "aria-label": "Note" }) : null;
    const dlg = h("dialog", { "aria-labelledby": "dlg-title" },
      h("form", { method: "dialog" },
        h("div", { class: "dialog-body" }, h("h2", { id: "dlg-title" }, title), h("p", { class: "muted" }, message), note),
        h("div", { class: "dialog-actions" },
          h("button", { class: "btn", value: "cancel" }, "Cancel"),
          h("button", { class: `btn ${danger ? "btn-danger" : "btn-primary"}`, value: "ok" }, confirmLabel))));
    dlg.addEventListener("close", () => {
      resolve(dlg.returnValue === "ok" ? { ok: true, note: note ? note.value.trim() || null : null } : { ok: false });
      dlg.remove();
    });
    document.body.append(dlg);
    dlg.showModal();
  });
}

function resetSession() {
  state.user = null;
  state.chatSession = null;
  state.chatLog = [];
  Object.keys(sessionStorage).filter((k) => k.startsWith("hr_chat_session:")).forEach((k) => sessionStorage.removeItem(k));
}

// ---------- login ----------
async function renderLogin(message, kind = "error") {
  document.title = "Sign in · HR Leave Assistant";
  const error = h("div", { class: `alert alert-${kind}`, role: "alert", hidden: !message }, message || "");
  const username = h("input", { class: "input", id: "username", name: "username", autocomplete: "username", required: true, placeholder: "E101 or name@example.invalid" });
  const password = h("input", { class: "input", id: "password", name: "password", type: "password", autocomplete: "current-password", required: true });
  const reveal = h("button", { type: "button", class: "btn btn-ghost btn-sm reveal", "aria-label": "Show password" }, "Show");
  reveal.addEventListener("click", () => {
    const show = password.type === "password";
    password.type = show ? "text" : "password";
    reveal.textContent = show ? "Hide" : "Show";
    reveal.setAttribute("aria-label", show ? "Hide password" : "Show password");
  });
  const submit = h("button", { class: "btn btn-primary btn-block", type: "submit" }, "Sign in");

  const form = h("form", { class: "login-form", novalidate: true },
    error,
    h("div", { class: "field" }, h("label", { for: "username" }, "Employee ID or email"), username),
    h("div", { class: "field" }, h("label", { for: "password" }, "Password"),
      h("div", { class: "input-group" }, password, reveal)),
    submit);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    error.className = "alert alert-error";
    username.setAttribute("aria-invalid", String(!username.value.trim()));
    password.setAttribute("aria-invalid", String(!password.value));
    if (!username.value.trim() || !password.value) {
      error.textContent = "Enter your employee ID or email and your password.";
      error.hidden = false;
      return;
    }
    busy(submit, true, "Signing in…");
    try {
      const data = await api("/auth/login", { method: "POST", body: { username: username.value.trim(), password: password.value } });
      state.user = data.user;
      state.chatSession = chatSessionFor(data.user, true);  // a new sign-in starts a new conversation
      location.hash = "#/overview";
      if (data.user.must_change_password) renderForcedChange(); else renderShell();
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
      password.value = "";
      password.focus();
    } finally {
      busy(submit, false);
    }
  });

  const demo = h("section", { class: "demo-accounts", hidden: true, "aria-labelledby": "demo-title" });
  const page = h("div", { class: "login" },
    h("section", { class: "login-brand" },
      h("div", { class: "brand-mark" }, h("span", { class: "brand-logo" }, "HR"), "Northstar Labs"),
      h("div", {},
        h("h1", {}, "Leave, policies, and approvals in one place."),
        h("p", {}, "Check your balance, request time off with a clear preview, ask the handbook questions with cited answers, and review your team's requests."),
        h("ul", { class: "feature-list" },
          h("li", {}, "Nothing is submitted until you confirm the preview"),
          h("li", {}, "Policy answers quote the handbook with sources"),
          h("li", {}, "Managers and HR approve requests in one queue"))),
      h("p", { class: "demo-note" }, "Learning prototype. Every person, balance, and policy here is fictional.")),
    h("main", { class: "login-panel" },
      h("div", { class: "login-card" },
        h("header", {}, h("h2", { class: "sr-only" }, "Sign in"), h("h1", {}, "Welcome back"),
          h("p", { class: "muted" }, "Sign in to manage your leave.")),
        form,
        demo)));
  app.replaceChildren(page);
  username.focus();

  try {
    const info = await api("/auth/demo-accounts");
    demo.append(
      h("h2", { id: "demo-title" }, "Demo accounts"),
      h("p", { class: "faint" }, `All use the password “${info.password}”. Choose one to fill the form.`),
      h("div", { class: "demo-grid" }, info.accounts.map((a) =>
        h("button", {
          type: "button", class: "demo-btn",
          onclick: () => { username.value = a.employee_id; password.value = info.password; submit.focus(); },
        }, h("strong", {}, `${firstName(a.name)} · ${a.employee_id}`), h("span", {}, ROLE_LABEL[a.role])))));
    demo.hidden = false;
  } catch { /* demo accounts disabled */ }
}

// ---------- passwords ----------
const MIN_PASSWORD = 12;
const PASSWORD_HINT = `At least ${MIN_PASSWORD} characters. A few unrelated words work well.`;

function passwordInput(id, label, autocomplete, hint) {
  const input = h("input", { class: "input", id, name: id, type: "password", autocomplete, required: true, maxlength: 200 });
  const reveal = h("button", { type: "button", class: "btn btn-ghost btn-sm reveal", "aria-label": `Show ${label.toLowerCase()}` }, "Show");
  reveal.addEventListener("click", () => {
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    reveal.textContent = show ? "Hide" : "Show";
    reveal.setAttribute("aria-label", `${show ? "Hide" : "Show"} ${label.toLowerCase()}`);
  });
  if (hint) input.setAttribute("aria-describedby", hint.id);
  return { input, field: h("div", { class: "field" }, h("label", { for: id }, label), h("div", { class: "input-group" }, input, reveal), hint || null) };
}

function passwordChangeForm({ currentLabel = "Current password", submitLabel = "Change password", onChanged }) {
  const hint = h("span", { class: "hint", id: "pw-hint" }, PASSWORD_HINT);
  const current = passwordInput("pw-current", currentLabel, "current-password");
  const next = passwordInput("pw-new", "New password", "new-password", hint);
  const again = passwordInput("pw-again", "Confirm new password", "new-password");
  const error = h("div", { class: "alert alert-error", role: "alert", hidden: true });
  const submit = h("button", { class: "btn btn-primary", type: "submit" }, submitLabel);

  next.input.addEventListener("input", () => {
    const n = next.input.value.length;
    hint.textContent = n === 0 ? PASSWORD_HINT : n < MIN_PASSWORD ? `${plural(MIN_PASSWORD - n, "more character")} needed.` : "Length looks good.";
    hint.classList.toggle("ok", n >= MIN_PASSWORD);
  });

  const form = h("form", { class: "pw-form", novalidate: true }, error, current.field, next.field, again.field,
    h("div", { class: "form-actions" }, submit));
  const fail = (message, field) => { error.textContent = message; error.hidden = false; if (field) field.focus(); };

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    if (!current.input.value) return fail(`Enter your ${currentLabel.toLowerCase()}.`, current.input);
    if (next.input.value.length < MIN_PASSWORD) return fail(`Your new password needs at least ${MIN_PASSWORD} characters.`, next.input);
    if (next.input.value !== again.input.value) return fail("The two new passwords don't match.", again.input);
    if (next.input.value === current.input.value) return fail("Choose a password different from your current one.", next.input);
    busy(submit, true, "Saving…");
    try {
      const data = await api("/auth/password", { method: "POST", body: { current_password: current.input.value, new_password: next.input.value } });
      form.reset();
      onChanged(data.user);
    } catch (err) {
      if (err.code === "WRONG_PASSWORD") { current.input.value = ""; fail(err.message, current.input); }
      else if (err.code === "WEAK_PASSWORD") fail(err.message, next.input);
      else fail(err.message);
    } finally {
      busy(submit, false);
    }
  });
  return form;
}

async function signOut(message, kind) {
  try { await api("/auth/logout", { method: "POST" }); } catch { /* already signed out */ }
  resetSession();
  location.hash = "";
  renderLogin(message, kind);
}

function renderForcedChange() {
  document.title = "Set a new password · HR Leave Assistant";
  const form = passwordChangeForm({
    currentLabel: "Temporary password", submitLabel: "Set password and continue",
    onChanged: (user) => {
      state.user = user;
      toast("Password set. You're signed in.", "success");
      location.hash = "#/overview";
      renderShell();
    },
  });
  const leave = h("button", { type: "button", class: "btn btn-ghost btn-sm" }, "Sign out instead");
  leave.addEventListener("click", () => signOut());
  app.replaceChildren(h("main", { class: "login-solo" },
    h("div", { class: "login-card" },
      h("div", { class: "brand-mark" }, h("span", { class: "brand-logo" }, "HR"), "Leave Assistant"),
      h("header", {}, h("h1", {}, "Set a new password"),
        h("p", { class: "muted" }, `Hi ${firstName(state.user.name)}. HR reset your password, so choose your own to continue. The temporary password stops working once you do.`)),
      form,
      h("div", { class: "center" }, leave))));
  document.getElementById("pw-current").focus();
}

// ---------- shell & routing ----------
const VIEWS = {
  overview: { title: "Overview", icon: "home", roles: ["employee", "manager", "hr"], render: renderOverview },
  assistant: { title: "Assistant", icon: "chat", roles: ["employee", "manager", "hr"], render: renderAssistant },
  requests: { title: "My requests", icon: "list", roles: ["employee", "manager", "hr"], render: renderMyRequests },
  holidays: { title: "Holidays", icon: "calendar", roles: ["employee", "manager", "hr"], render: renderHolidays },
  approvals: { title: "Approvals", icon: "check", roles: ["manager", "hr"], render: renderApprovals },
  people: { title: "People", icon: "users", roles: ["manager", "hr"], render: renderPeople },
  account: { title: "Account", icon: "key", roles: ["employee", "manager", "hr"], render: renderAccount },
};

function currentView() {
  const name = location.hash.replace(/^#\/?/, "") || "overview";
  const view = VIEWS[name];
  return view && view.roles.includes(state.user.role) ? name : "overview";
}

function renderShell() {
  const user = state.user;
  const navLinks = Object.entries(VIEWS)
    .filter(([, v]) => v.roles.includes(user.role))
    .map(([key, v]) => h("a", { href: `#/${key}`, "data-view": key }, icon(v.icon), v.title,
      key === "approvals" ? h("span", { class: "count", hidden: true, "aria-label": "pending approvals" }) : null));
  const signOutButton = h("button", { class: "btn btn-ghost btn-sm btn-block" }, icon("logout"), "Sign out");
  signOutButton.addEventListener("click", () => signOut());
  const sidebar = h("aside", { class: "sidebar" },
    h("div", { class: "brand-mark" }, h("span", { class: "brand-logo" }, "HR"), "Leave Assistant"),
    h("nav", { class: "nav", "aria-label": "Main" }, h("div", { class: "nav-label" }, "Workspace"), navLinks),
    h("div", { class: "user-card" },
      h("div", { class: "user-row" }, h("span", { class: "avatar", "aria-hidden": "true" }, initials(user.name)),
        h("div", { class: "who" }, h("strong", {}, user.name), h("span", {}, `${user.employee_id} · ${ROLE_LABEL[user.role]}`))),
      signOutButton));
  const shell = h("div", { class: "shell" });
  const menu = h("button", { class: "btn btn-ghost btn-sm", "aria-label": "Open menu" }, icon("menu"));
  menu.addEventListener("click", () => shell.classList.toggle("nav-open"));
  const content = h("div", { class: "content", id: "content" });
  shell.append(sidebar, h("div", { class: "main" },
    h("header", { class: "topbar" }, menu, h("strong", {}, "Leave Assistant")), content));
  sidebar.addEventListener("click", (e) => { if (e.target.closest("a")) shell.classList.remove("nav-open"); });
  app.replaceChildren(shell);
  route();
  refreshPendingCount();
}

let routeSeq = 0;
async function route() {
  if (!state.user) return;
  const name = currentView();
  const view = VIEWS[name];
  document.title = `${view.title} · HR Leave Assistant`;
  document.querySelectorAll(".nav a").forEach((a) => { if (a.dataset.view !== name) a.removeAttribute("aria-current"); else a.setAttribute("aria-current", "page"); });
  const content = document.getElementById("content");
  if (!content) return;
  // Render off-screen and show the result only if no newer navigation started meanwhile,
  // so a slow page can never replace the one the user moved on to.
  const seq = ++routeSeq;
  const page = h("div", { class: "view" });
  content.replaceChildren(h("div", { class: "empty" }, "Loading…"));
  try {
    await view.render(page);
    if (seq !== routeSeq) return;
    content.replaceChildren(page);
  } catch (err) {
    if (err.status === 401 || seq !== routeSeq) return;
    content.replaceChildren(h("div", { class: "alert alert-error", role: "alert" }, err.message));
  }
  const heading = content.querySelector("h1");
  if (heading) { heading.setAttribute("tabindex", "-1"); heading.focus({ preventScroll: true }); }
}
window.addEventListener("hashchange", route);

async function refreshPendingCount() {
  if (!state.user || state.user.role === "employee") return;
  try {
    const team = await api("/leave-requests?scope=team");
    const count = team.filter((r) => r.can_decide).length;
    const badge = document.querySelector(".nav .count");
    if (badge) { badge.textContent = String(count); badge.hidden = count === 0; }
  } catch { /* non-critical */ }
}

const pageHead = (title, subtitle, ...actions) =>
  h("div", { class: "page-head" }, h("div", {}, h("h1", {}, title), subtitle ? h("p", { class: "muted" }, subtitle) : null),
    actions.length ? h("div", {}, actions) : null);

function emptyState(text, sub) {
  return h("div", { class: "empty" }, icon("inbox"), h("strong", {}, text), sub ? h("span", { class: "faint" }, sub) : null);
}

// ---------- overview ----------
async function renderOverview(root) {
  const [balance, mine] = await Promise.all([api("/me/balance"), api("/leave-requests?scope=mine")]);
  const today = todayIso();
  const pending = mine.filter((r) => r.status === "submitted");
  const upcoming = mine.filter((r) => ["submitted", "approved"].includes(r.status) && r.start_date >= today)
    .sort((a, b) => a.start_date.localeCompare(b.start_date));
  const reserved = mine.filter((r) => ["submitted", "approved"].includes(r.status)).reduce((s, r) => s + r.days, 0);
  const total = balance.leave_balance + reserved;
  const hour = new Date().getHours();
  const greeting = hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";

  const meter = h("span");
  meter.style.width = total ? `${Math.round((balance.leave_balance / total) * 100)}%` : "0%";
  const stats = h("div", { class: "grid-stats" },
    h("div", { class: "card stat" }, h("span", { class: "label" }, "Available to book"),
      h("span", { class: "value" }, balance.leave_balance, h("small", {}, balance.leave_balance === 1 ? "day" : "days")),
      h("div", { class: "meter", role: "img", "aria-label": `${balance.leave_balance} of ${total} days still available` }, meter),
      h("span", { class: "sub" }, balance.carry_over_days
        ? `Includes ${plural(balance.carry_over_days, "carried-over day")} to use by ${fmtDate(balance.carry_over_expires_on)}`
        : `${plural(reserved, "day")} reserved in active requests`)),
    h("div", { class: "card stat" }, h("span", { class: "label" }, "Waiting for approval"),
      h("span", { class: "value" }, pending.length, h("small", {}, pending.length === 1 ? "request" : "requests")),
      h("span", { class: "sub" }, pending.length ? `${plural(pending.reduce((s, r) => s + r.days, 0), "day")} on hold` : "Nothing pending")),
    h("div", { class: "card stat" }, h("span", { class: "label" }, "Next time off"),
      h("span", { class: "value" }, upcoming.length ? shortFmt.format(asDate(upcoming[0].start_date)) : "—"),
      h("span", { class: "sub" }, upcoming.length ? `${plural(upcoming[0].days, "day")} · ${STATUS_LABEL[upcoming[0].status]}` : "No upcoming leave")));

  const formCard = h("section", { class: "card", "aria-labelledby": "req-title" });
  const upcomingCard = h("section", { class: "card", "aria-labelledby": "up-title" },
    h("div", { class: "card-head" }, h("h2", { id: "up-title" }, "Upcoming"), h("a", { href: "#/requests", class: "btn btn-ghost btn-sm" }, "View all")),
    h("div", { class: upcoming.length ? "card-body flush" : "card-body" },
      upcoming.length ? h("div", { class: "list" }, upcoming.slice(0, 5).map(requestListItem)) : emptyState("No upcoming leave", "Requests you submit will appear here.")));

  root.replaceChildren(
    pageHead(`${greeting}, ${firstName(state.user.name)}`, "Here's your leave at a glance.", roleBadge(state.user.role)),
    stats,
    h("div", { class: "grid-2" }, formCard, upcomingCard));
  renderRequestForm(formCard, balance.leave_balance);
}

function requestListItem(r) {
  const d = asDate(r.start_date);
  return h("div", { class: "list-item" },
    h("div", { class: "date-chip", "aria-hidden": "true" }, h("span", { class: "m" }, monthFmt.format(d)), h("span", { class: "d" }, d.getUTCDate())),
    h("div", { class: "main-text" }, h("strong", {}, fmtRange(r.start_date, r.end_date)),
      h("span", {}, `${plural(r.days, "day")} · ${r.reason}`)),
    pill(r.status));
}

function renderRequestForm(card, available, values = {}) {
  const today = todayIso();
  const start = h("input", { class: "input", id: "start", type: "date", min: today, required: true, value: values.start_date || "" });
  const days = h("input", { class: "input num", id: "days", type: "number", min: 1, max: 10, step: 1, required: true, value: values.days || 1, inputmode: "numeric" });
  const reason = h("input", { class: "input", id: "reason", maxlength: 200, required: true, placeholder: "e.g. Family wedding", value: values.reason || "" });
  const error = h("div", { class: "alert alert-error", role: "alert", hidden: true });
  const submit = h("button", { class: "btn btn-primary", type: "submit" }, "Review request");
  const form = h("form", { class: "card-body", novalidate: true },
    h("div", { class: "form-grid" },
      h("div", { class: "field" }, h("label", { for: "start" }, "First day"), start),
      h("div", { class: "field" }, h("label", { for: "days" }, "Working days"), days),
      h("div", { class: "field full" }, h("label", { for: "reason" }, "Reason"), reason,
        h("span", { class: "hint" }, `You have ${plural(available, "day")} available. Weekends and public holidays aren't deducted. Up to 10 working days per request.`)),
      h("div", { class: "full" }, error)),
    h("div", { class: "form-actions" }, submit));

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    const body = { employee_id: state.user.employee_id, start_date: start.value, days: Number(days.value), reason: reason.value.trim() };
    const problems = [];
    if (!body.start_date) problems.push("choose a first day");
    if (!Number.isInteger(body.days) || body.days < 1 || body.days > 10) problems.push("days must be a whole number from 1 to 10");
    if (body.reason.length < 3) problems.push("add a reason of at least 3 characters");
    if (problems.length) { error.textContent = `Please ${problems.join(", ")}.`; error.hidden = false; return; }
    busy(submit, true, "Checking…");
    try {
      const preview = await api("/leave-requests/preview", { method: "POST", body });
      renderReview(card, body, preview, available);
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
      busy(submit, false);
    }
  });

  card.replaceChildren(
    h("div", { class: "card-head" }, h("h2", { id: "req-title" }, "Request leave")),
    form);
}

function renderReview(card, body, preview, available) {
  const idempotencyKey = newId();  // reused if the user retries this exact submission
  const confirm = h("button", { class: "btn btn-primary" }, "Confirm and submit");
  const edit = h("button", { class: "btn" }, "Edit");
  const error = h("div", { class: "alert alert-error", role: "alert", hidden: true });
  edit.addEventListener("click", () => renderRequestForm(card, available, body));
  confirm.addEventListener("click", async () => {
    error.hidden = true;
    busy(confirm, true, "Submitting…");
    edit.disabled = true;
    try {
      const result = await api("/leave-requests", {
        method: "POST", headers: { "Idempotency-Key": idempotencyKey },
        body: { ...body, confirmation_token: preview.confirmation_token },
      });
      toast(`Request submitted: ${fmtRange(result.start_date, result.end_date)}. Your manager will review it.`, "success");
      route();
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
      busy(confirm, false);
      edit.disabled = false;
    }
  });
  card.replaceChildren(
    h("div", { class: "card-head" }, h("h2", { id: "req-title" }, "Review your request")),
    h("div", { class: "card-body review" },
      h("p", { class: "muted" }, "Check the details. Nothing is submitted until you confirm."),
      h("dl", {},
        h("dt", {}, "Dates"), h("dd", {}, fmtRange(preview.start_date, preview.end_date)),
        h("dt", {}, "Deducted"), h("dd", { class: "num" }, plural(preview.days, "working day")),
        preview.non_working_days.length ? [h("dt", {}, "Not counted"), h("dd", {}, notCounted(preview.non_working_days))] : null,
        h("dt", {}, "Reason"), h("dd", {}, preview.reason),
        h("dt", {}, "Balance"), h("dd", { class: "balance-change num" },
          h("span", {}, plural(preview.balance_before, "day")), h("span", { "aria-hidden": "true" }, "→"),
          h("span", { class: "sr-only" }, "after submitting:"), h("strong", { class: "to" }, plural(preview.balance_after, "day")))),
      h("p", { class: "faint" }, "Only working days are deducted. Weekends and public holidays in between are free."),
      error,
      h("div", { class: "form-actions" }, edit, confirm)));
  confirm.focus();
}

// ---------- my requests ----------
async function renderMyRequests(root) {
  const [rows, history] = await Promise.all([api("/leave-requests?scope=mine"), api("/me/ledger")]);
  const table = rows.length ? h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, ["Dates", "Days", "Reason", "Status", "Submitted", ""].map((t) => h("th", { scope: "col" }, t)))),
    h("tbody", {}, rows.map((r) => {
      const actions = h("td", { class: "actions" });
      if (r.can_cancel) {
        const btn = h("button", { class: "btn btn-sm btn-danger" }, "Cancel");
        btn.addEventListener("click", async () => {
          const answer = await dialog({ title: "Cancel this leave?", danger: true, confirmLabel: "Cancel leave",
            message: `${fmtRange(r.start_date, r.end_date)} (${plural(r.days, "day")}) will be cancelled and the days returned to your balance.` });
          if (!answer.ok) return;
          busy(btn, true);
          try { await api(`/leave-requests/${r.request_id}/cancel`, { method: "POST" }); toast("Leave cancelled. The days are back in your balance.", "success"); route(); }
          catch (err) { toast(err.message, "error"); busy(btn, false); }
        });
        actions.append(btn);
      }
      return h("tr", {},
        h("td", {}, fmtRange(r.start_date, r.end_date)),
        h("td", { class: "num" }, r.days),
        h("td", {}, h("span", { class: "reason", title: r.reason }, r.reason),
          r.decision_note ? h("span", { class: "faint" }, `Note: ${r.decision_note}`) : null),
        h("td", {}, pill(r.status)),
        h("td", { class: "muted num" }, fmtStamp(r.created_at)),
        actions);
    })))) : emptyState("No leave requests yet", "Request leave from the overview or ask the assistant.");
  root.replaceChildren(
    pageHead("My requests", "Everything you've requested, newest first.", h("a", { href: "#/overview", class: "btn btn-primary" }, "Request leave")),
    h("section", { class: "card" }, table),
    h("section", { class: "card", "aria-labelledby": "history-title" },
      h("div", { class: "card-head" }, h("div", {}, h("h2", { id: "history-title" }, "Balance history"),
        h("p", { class: "faint" }, "Every change to your annual leave balance, newest first."))),
      ledgerTable(history)));
}

const LEDGER_LABEL = { opening: "Opening balance", leave: "Leave booked", refund: "Days returned", year_end: "Year closed",
  carry_over: "Carried over", allowance: "New allowance", expiry: "Carry-over expired" };

function ledgerTable(entries) {
  if (!entries.length) return emptyState("No balance changes yet");
  return h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, ["When", "Change", "What", "Balance"].map((t) => h("th", { scope: "col" }, t)))),
    h("tbody", {}, entries.map((e) => {
      const label = LEDGER_LABEL[e.entry_type] || e.entry_type;
      return h("tr", {},
      h("td", { class: "muted num" }, fmtStamp(e.created_at)),
      h("td", { class: `num delta ${e.change > 0 ? "delta-pos" : e.change < 0 ? "delta-neg" : ""}` }, signed(e.change)),
      h("td", {}, h("strong", { class: "ledger-type" }, label),
        e.description !== label ? h("span", { class: "faint" }, e.description) : null),
      h("td", { class: "num" }, h("strong", {}, plural(e.balance_after, "day"))));
    }))));
}

// ---------- holidays ----------
async function renderHolidays(root) {
  const holidays = await api("/holidays");
  const today = todayIso();
  const isHr = state.user.role === "hr";
  const years = [...new Set(holidays.map((d) => d.date.slice(0, 4)))];

  const removeButton = (d) => {
    const button = h("button", { class: "btn btn-sm btn-danger", "aria-label": `Remove ${d.name}` }, "Remove");
    button.addEventListener("click", async () => {
      const { ok } = await dialog({ title: `Remove ${d.name}?`, danger: true, confirmLabel: "Remove holiday",
        message: `${fmtDate(d.date)} becomes a working day again, so leave booked from now on will count it.` });
      if (!ok) return;
      busy(button, true);
      try { await api(`/holidays/${d.date}`, { method: "DELETE" }); toast(`${d.name} removed.`, "success"); route(); }
      catch (err) { toast(err.message, "error"); busy(button, false); }
    });
    return button;
  };

  const yearCards = years.length ? years.map((year) => h("section", { class: "card", "aria-labelledby": `hol-${year}` },
    h("div", { class: "card-head" }, h("h2", { id: `hol-${year}` }, year)),
    h("div", { class: "card-body flush" }, h("div", { class: "list" },
      holidays.filter((d) => d.date.startsWith(year)).map((d) => {
        const date = asDate(d.date);
        const past = d.date < today;
        const weekend = [0, 6].includes(date.getUTCDay());
        return h("div", { class: `list-item${past ? " is-past" : ""}` },
          h("div", { class: "date-chip", "aria-hidden": "true" }, h("span", { class: "m" }, monthFmt.format(date)), h("span", { class: "d" }, date.getUTCDate())),
          h("div", { class: "main-text" }, h("strong", {}, d.name),
            h("span", {}, `${fmtDate(d.date)}${weekend ? " · falls on a weekend" : ""}${past ? " · passed" : ""}`)),
          isHr && !past ? removeButton(d) : null);
      }))))) : [h("section", { class: "card" }, emptyState("No public holidays yet"))];

  root.replaceChildren(
    pageHead("Public holidays", "These days are never deducted from your leave balance."),
    isHr ? holidayForm() : null,
    ...yearCards);

  function holidayForm() {
    const date = h("input", { class: "input", id: "hol-date", type: "date", min: today, required: true });
    const name = h("input", { class: "input", id: "hol-name", maxlength: 100, required: true, placeholder: "e.g. Founders' Day" });
    const error = h("div", { class: "alert alert-error", role: "alert", hidden: true });
    const submit = h("button", { class: "btn btn-primary", type: "submit" }, "Add holiday");
    const form = h("form", { class: "card-body stack", novalidate: true },
      h("div", { class: "form-row" },
        h("div", { class: "field" }, h("label", { for: "hol-date" }, "Date"), date),
        h("div", { class: "field" }, h("label", { for: "hol-name" }, "Name"), name),
        submit),
      error,
      h("p", { class: "faint" }, "Holidays can't be changed on dates that someone's active leave already covers, because that would change what the leave cost."));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      error.hidden = true;
      if (!date.value || name.value.trim().length < 2) { error.textContent = "Choose a date and enter a name."; error.hidden = false; return; }
      busy(submit, true, "Adding…");
      try {
        await api("/holidays", { method: "POST", body: { date: date.value, name: name.value.trim() } });
        toast(`${name.value.trim()} added.`, "success");
        route();
      } catch (err) { error.textContent = err.message; error.hidden = false; busy(submit, false); }
    });
    return h("section", { class: "card", "aria-labelledby": "hol-add" },
      h("div", { class: "card-head" }, h("h2", { id: "hol-add" }, "Add a holiday")), form);
  }
}

// ---------- approvals ----------
async function renderApprovals(root, tab = "pending") {
  const rows = await api("/leave-requests?scope=team");
  const pending = rows.filter((r) => r.can_decide);
  const history = rows.filter((r) => !r.can_decide);
  const tabs = h("div", { class: "tabs", role: "tablist" },
    [["pending", `Pending (${pending.length})`], ["history", "History"]].map(([key, label]) => {
      const b = h("button", { role: "tab", "aria-selected": String(tab === key) }, label);
      b.addEventListener("click", () => renderApprovals(root, key));
      return b;
    }));

  let body;
  if (tab === "pending") {
    body = pending.length ? h("div", {}, pending.map((r) => approvalItem(r))) :
      emptyState("You're all caught up", "New requests from your team will appear here.");
  } else {
    body = history.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Employee", "Dates", "Days", "Status", "Decided", "Note"].map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, history.map((r) => h("tr", {},
        h("td", {}, h("strong", {}, firstName(r.employee_name)), h("span", { class: "faint" }, ` ${r.employee_id}`)),
        h("td", {}, fmtRange(r.start_date, r.end_date)),
        h("td", { class: "num" }, r.days),
        h("td", {}, pill(r.status)),
        h("td", { class: "muted num" }, r.decided_at ? fmtStamp(r.decided_at) : "—"),
        h("td", { class: "muted" }, r.decision_note || "—")))))) : emptyState("No decisions yet");
  }
  const scope = state.user.role === "hr" ? "Requests from everyone in the organization." : "Requests from your direct reports.";
  root.replaceChildren(pageHead("Approvals", scope, tabs), h("section", { class: "card" }, body));
  refreshPendingCount();

  function approvalItem(r) {
    const approve = h("button", { class: "btn btn-sm btn-success" }, "Approve");
    const reject = h("button", { class: "btn btn-sm btn-danger" }, "Reject");
    async function decide(kind) {
      const answer = await dialog({
        title: kind === "approve" ? `Approve ${firstName(r.employee_name)}'s leave?` : `Reject ${firstName(r.employee_name)}'s leave?`,
        message: `${fmtRange(r.start_date, r.end_date)} · ${plural(r.days, "day")}${kind === "reject" ? ". The days return to their balance." : "."}`,
        confirmLabel: kind === "approve" ? "Approve" : "Reject", danger: kind === "reject", withNote: true });
      if (!answer.ok) return;
      const button = kind === "approve" ? approve : reject;
      busy(button, true);
      try {
        await api(`/leave-requests/${r.request_id}/${kind}`, { method: "POST", body: { note: answer.note } });
        toast(kind === "approve" ? "Leave approved." : "Leave rejected; the days were returned.", "success");
        renderApprovals(root, "pending");
      } catch (err) { toast(err.message, "error"); busy(button, false); }
    }
    approve.addEventListener("click", () => decide("approve"));
    reject.addEventListener("click", () => decide("reject"));
    return h("div", { class: "approval" },
      h("span", { class: "avatar", "aria-hidden": "true" }, initials(r.employee_name)),
      h("div", {},
        h("strong", {}, `${r.employee_name} · ${r.employee_id}`),
        h("div", { class: "meta" }, h("span", {}, fmtRange(r.start_date, r.end_date)), h("span", { class: "num" }, plural(r.days, "day")),
          h("span", {}, `Submitted ${fmtStamp(r.created_at)}`)),
        h("p", { class: "quote" }, `“${r.reason}”`)),
      h("div", { class: "btns" }, reject, approve));
  }
}

// ---------- people ----------
async function renderPeople(root) {
  const isHr = state.user.role === "hr";
  const [people, leaveYear] = await Promise.all([api("/employees"), isHr ? api("/leave-years/current") : null]);
  const nameOf = Object.fromEntries(people.map((p) => [p.employee_id, p.name]));
  const headings = ["Name", "ID", "Role", "Manager", "Available"].concat(isHr ? ["Password"] : []);
  const resetCell = (p) => {
    if (p.employee_id === state.user.employee_id) return h("td", { class: "faint" }, "You");
    const button = h("button", { class: "btn btn-sm", "aria-label": `Reset password for ${p.name}` }, "Reset");
    button.addEventListener("click", () => resetPassword(p, button));
    return h("td", {}, button);
  };
  root.replaceChildren(
    pageHead("People", isHr ? "Everyone in the organization." : "Your direct reports."),
    h("section", { class: "card" }, people.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, headings.map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, people.map((p) => h("tr", {},
        h("td", {}, h("div", { class: "user-row" }, h("span", { class: "avatar", "aria-hidden": "true" }, initials(p.name)),
          h("div", { class: "who" }, h("strong", {}, p.name), h("span", {}, p.email)))),
        h("td", { class: "num muted" }, p.employee_id),
        h("td", {}, roleBadge(p.role)),
        h("td", { class: "muted" }, p.manager_id ? (nameOf[p.manager_id] ? firstName(nameOf[p.manager_id]) : p.manager_id) : "—"),
        h("td", { class: "num" }, h("strong", {}, plural(p.leave_balance, "day"))),
        isHr ? resetCell(p) : null))))) : emptyState("No one to show")),
    leaveYear && leaveYear.open_year ? yearEndCard(leaveYear) : null);
}

function yearEndCard(status) {
  const year = status.open_year;
  const limit = status.carry_over_limit;
  const button = h("button", { class: "btn btn-primary", disabled: !status.can_close }, `Close ${year}`);
  button.addEventListener("click", async () => {
    const { ok } = await dialog({
      title: `Close the ${year} leave year?`, confirmLabel: `Close ${year}`,
      message: `For everyone: up to ${limit} unused days carry over (to use by 31 March ${year + 1}), the rest are forfeited, and the ${year + 1} allowance of ${status.annual_allowance} days is added. This can't be undone.`,
    });
    if (!ok) return;
    busy(button, true, "Closing…");
    try {
      const out = await api(`/leave-years/${year}/close`, { method: "POST" });
      toast(out.closed ? `${year} closed for ${out.closed} ${out.closed === 1 ? "person" : "people"}.` : `${year} was already closed for everyone.`, "success");
      await renderPeople(document.getElementById("content"));
      if (out.employees.length) {
        document.getElementById("year-result").replaceChildren(h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ["Name", "Unused", "Carried over", "Forfeited", "New balance"].map((t) => h("th", { scope: "col" }, t)))),
          h("tbody", {}, out.employees.map((r) => h("tr", {},
            h("td", {}, firstName(r.name), h("span", { class: "faint" }, ` ${r.employee_id}`)),
            h("td", { class: "num" }, r.unused), h("td", { class: "num" }, r.carried_over),
            h("td", { class: "num" }, r.forfeited), h("td", { class: "num" }, h("strong", {}, plural(r.new_balance, "day")))))))));
      }
    } catch (err) { toast(err.message, "error"); busy(button, false); }
  });
  return h("section", { class: "card", "aria-labelledby": "year-title" },
    h("div", { class: "card-head" }, h("h2", { id: "year-title" }, "Leave year")),
    h("div", { class: "card-body stack" },
      h("p", { class: "muted" }, `Balances are for ${year}. Closing the year keeps up to ${limit} unused days per person (to use by 31 March ${year + 1}), forfeits the rest, and adds the ${year + 1} allowance of ${status.annual_allowance} days.`),
      status.can_close ? null : h("p", { class: "faint" }, `You can close ${year} from 1 January ${year + 1}.`),
      h("div", {}, button)),
    h("div", { id: "year-result" }));
}

async function resetPassword(person, button) {
  const who = firstName(person.name);
  const { ok } = await dialog({
    title: `Reset ${who}'s password?`,
    message: `${who} will be signed out everywhere and must choose a new password at their next sign-in. You'll see a temporary password once.`,
    confirmLabel: "Reset password", danger: true,
  });
  if (!ok) return;
  busy(button, true, "Resetting…");
  try {
    const result = await api(`/employees/${encodeURIComponent(person.employee_id)}/reset-password`, { method: "POST" });
    showTemporaryPassword(who, result.temporary_password);
  } catch (err) {
    toast(err.message, "error");
  } finally {
    busy(button, false);
  }
}

function showTemporaryPassword(who, temporary) {
  const code = h("code", { class: "temp-password", id: "temp-password" }, temporary);
  const copy = h("button", { type: "button", class: "btn btn-sm" }, "Copy");
  copy.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(temporary); copy.textContent = "Copied"; }
    catch { getSelection().selectAllChildren(code); copy.textContent = "Press Ctrl+C"; }
  });
  const dlg = h("dialog", { "aria-labelledby": "tmp-title" },
    h("form", { method: "dialog" },
      h("div", { class: "dialog-body" },
        h("h2", { id: "tmp-title" }, "Temporary password"),
        h("p", { class: "muted" }, `Give this to ${who} in person or by phone, not by email. It's shown only once, and it only lets ${who} set a new password.`),
        h("div", { class: "temp-row" }, code, copy)),
      h("div", { class: "dialog-actions" }, h("button", { class: "btn btn-primary", value: "ok" }, "Done"))));
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
}

// ---------- account ----------
async function renderAccount(root) {
  const user = state.user;
  const everywhere = h("button", { class: "btn btn-danger" }, "Sign out everywhere");
  everywhere.addEventListener("click", async () => {
    const { ok } = await dialog({
      title: "Sign out everywhere?",
      message: "This ends every session for your account, on this device and any other, including API tokens. You'll need to sign in again.",
      confirmLabel: "Sign out everywhere", danger: true,
    });
    if (!ok) return;
    busy(everywhere, true, "Signing out…");
    try {
      const result = await api("/auth/logout-all", { method: "POST" });
      resetSession();
      location.hash = "";
      renderLogin(`Signed out everywhere (${plural(result.sessions_ended, "session")} ended).`, "info");
    } catch (err) {
      toast(err.message, "error");
      busy(everywhere, false);
    }
  });

  root.replaceChildren(
    pageHead("Account", `${user.name} · ${user.employee_id} · ${ROLE_LABEL[user.role]}`),
    h("div", { class: "account-grid" },
      h("section", { class: "card", "aria-labelledby": "pw-title" },
        h("div", { class: "card-head" }, h("h2", { id: "pw-title" }, "Change password")),
        h("div", { class: "card-body" }, passwordChangeForm({
          onChanged: (updated) => {
            state.user = updated;
            toast("Password changed. Your other devices were signed out.", "success");
          },
        }))),
      h("section", { class: "card", "aria-labelledby": "sessions-title" },
        h("div", { class: "card-head" }, h("h2", { id: "sessions-title" }, "Sessions")),
        h("div", { class: "card-body stack" },
          h("p", { class: "muted" }, "You stay signed in for 30 minutes, or until you sign out."),
          h("p", { class: "muted" }, "Lost a device, or think someone else knows your password? Sign out everywhere, then change your password."),
          h("div", {}, everywhere)))));
}

// ---------- assistant ----------
const SUGGESTIONS = ["How many leave days can I carry over?", "What is my leave balance?",
  "I need 2 days off next Monday for a family event", "Do I need a medical certificate for sick leave?"];

async function renderAssistant(root) {
  const log = h("div", { class: "chat-log", role: "log", "aria-live": "polite", "aria-label": "Conversation" });
  const input = h("textarea", { class: "input", rows: 1, maxlength: 1000, placeholder: "Ask about leave policy, your balance, or request time off…", "aria-label": "Message" });
  const send = h("button", { class: "btn btn-primary", type: "submit" }, "Send");
  const form = h("form", { class: "composer" }, input, send);

  const autosize = () => { input.style.height = "auto"; input.style.height = `${Math.min(input.scrollHeight, 160)}px`; };
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); } });
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text || send.disabled) return;  // one message at a time
    input.value = "";
    autosize();
    sendMessage(text);
  });

  function scroll() { log.scrollTop = log.scrollHeight; }
  function addUser(text) { log.append(h("div", { class: "msg msg-user" }, h("div", { class: "bubble" }, text))); scroll(); }
  function addBot(children, isError = false) {
    const el = h("div", { class: `msg msg-bot${isError ? " is-error" : ""}` }, h("span", { class: "bot-icon", "aria-hidden": "true" }, "AI"),
      h("div", { class: "msg-body" }, children));
    log.append(el); scroll(); return el;
  }

  // Only the newest confirm card has live buttons: the server keeps one pending request per chat.
  let activeCard = null;
  function retireCard(label) {
    if (activeCard) { activeCard.retire(label); activeCard = null; }
  }

  function confirmCard(p) {
    const ok = h("button", { class: "btn btn-primary btn-sm" }, "Confirm and submit");
    const no = h("button", { class: "btn btn-sm" }, "Cancel");
    const btns = h("div", { class: "btns" }, no, ok);
    const card = h("div", { class: "confirm-card" },
      h("strong", {}, "Confirm this request"),
      h("dl", {}, h("dt", {}, "Dates"), h("dd", {}, fmtRange(p.start_date, p.end_date)),
        h("dt", {}, "Deducted"), h("dd", {}, plural(p.days, "working day")),
        p.non_working_days && p.non_working_days.length ? [h("dt", {}, "Not counted"), h("dd", {}, notCounted(p.non_working_days))] : null,
        h("dt", {}, "Reason"), h("dd", {}, p.reason),
        h("dt", {}, "Balance after"), h("dd", {}, plural(p.balance_after, "day"))),
      btns);
    const handle = { retire: (label) => btns.replaceChildren(h("span", { class: "faint" }, label)) };
    const answer = async (path, button, label) => {
      ok.disabled = true; no.disabled = true;
      if (button === ok) busy(ok, true, "Submitting…");
      try {
        const r = await api(path, { method: "POST", body: { session_id: state.chatSession } });
        retireCard(label);
        renderReply(r);
      } catch (err) {
        if (button === ok) busy(ok, false);
        ok.disabled = false; no.disabled = false;
        addBot(err.message, true);
      }
    };
    ok.addEventListener("click", () => answer("/chat/confirm", ok, "Confirmed"));
    no.addEventListener("click", () => answer("/chat/cancel", no, "Cancelled"));
    retireCard("Shown again below");
    activeCard = handle;
    return card;
  }

  function renderReply(reply) {
    const isError = ["model_error", "model_unavailable", "model_output_rejected", "rejected"].includes(reply.status);
    const parts = [h("div", { class: "bubble" }, reply.message)];
    if (reply.citations && reply.citations.length) {
      parts.push(h("div", { class: "citations", "aria-label": "Sources" }, reply.citations.map((c) =>
        h("span", { class: "citation", title: c.document }, h("b", {}, `Source ${c.source_id}`), c.section.split(" > ").slice(1).join(" › ") || c.section))));
    }
    // A preview to confirm, or one still waiting after the assistant answered another question.
    const preview = reply.status === "awaiting_confirmation" ? reply.preview : reply.pending_preview;
    if (preview) parts.push(confirmCard(preview));
    else if (["submitted", "cancelled"].includes(reply.status)) retireCard(reply.status === "submitted" ? "Confirmed" : "Cancelled");
    else if (reply.status === "rejected") retireCard("No longer pending");
    addBot(parts, isError);
    if (reply.status === "submitted") refreshPendingCount();
  }

  // The chat session is saved on the server, so a reload can pick up where it stopped.
  async function restore() {
    try {
      const s = await api(`/chat/state?session_id=${encodeURIComponent(state.chatSession)}`);
      if (s.status === "awaiting_confirmation") {
        addBot([h("div", { class: "bubble" }, "You have a leave request waiting for confirmation."), confirmCard(s.preview)]);
      } else if (s.status === "collecting") {
        addBot(h("div", { class: "bubble" }, `You were requesting leave. I still need: ${s.missing.join(", ")}.`));
      }
    } catch { /* nothing to restore */ }
  }

  async function sendMessage(text) {
    addUser(text);
    const typing = addBot(h("div", { class: "bubble typing", "aria-label": "Assistant is typing" }, h("span"), h("span"), h("span")));
    send.disabled = true;
    try {
      const reply = await api("/chat", { method: "POST", body: { session_id: state.chatSession, message: text } });
      typing.remove();
      renderReply(reply);
    } catch (err) {
      typing.remove();
      if (err.status !== 401) addBot(err.message, true);
    } finally {
      send.disabled = false;
      input.focus();
    }
  }

  addBot([h("div", { class: "bubble" }, `Hi ${firstName(state.user.name)}! I can answer leave-policy questions from the handbook, check your balance, and prepare leave requests for you to confirm.`),
    h("div", { class: "suggestions" }, SUGGESTIONS.map((s) => h("button", { class: "suggestion", type: "button", onclick: () => sendMessage(s) }, s)))]);

  root.replaceChildren(
    pageHead("Assistant", "Answers quote the handbook. Leave is only submitted after you confirm."),
    h("section", { class: "card chat" }, log, form));
  input.focus();
  await restore();
}

// One chat session per signed-in employee and browser tab, kept across reloads.
function chatSessionFor(user, fresh = false) {
  const key = `hr_chat_session:${user.employee_id}`;
  let id = fresh ? null : sessionStorage.getItem(key);
  if (!id) { id = newId(); sessionStorage.setItem(key, id); }
  return id;
}

// ---------- boot ----------
(async function boot() {
  try {
    const data = await api("/auth/me");
    state.user = data.user;
    state.chatSession = chatSessionFor(data.user);
    if (data.user.must_change_password) renderForcedChange(); else renderShell();
  } catch {
    renderLogin();
  }
})();

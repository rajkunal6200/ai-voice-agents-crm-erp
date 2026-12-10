import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import type { Room } from "livekit-client";
import { ApiError, api } from "./api";
import type { AgentTestSnapshot, AuditEvent, Call, CallEvent, Company, CustomerFeedback, DashboardUser, HumanAgent, Order, Outcome, PhoneRoute, Product, Stats, UnansweredQuestion } from "./types";

const POLL_MS = 5000;

type View = "overview" | "knowledge" | "inventory" | "appointments" | "conversations" | "escalations" | "availability" | "audit" | "company" | "team";

function barWidth(ms: number): number {
  return Math.max(2, Math.min(120, Math.round((ms / 1500) * 120)));
}

function clockTime(iso: string): string {
  return new Date(iso).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function relativeTime(iso: string): string {
  const seconds = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return new Date(iso).toLocaleDateString([], { month: "short", day: "numeric" });
}

function calendarText(company: Company | null): string {
  const weekdayNames = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const calendars = company?.google_calendars?.length
    ? company.google_calendars
    : company?.google_calendar_id
      ? [{ name: "Team", calendar_id: company.google_calendar_id }]
      : [];
  return calendars.map((item) => {
    const days = (item.working_days ?? [0, 1, 2, 3, 4])
      .map((day) => weekdayNames[day])
      .filter(Boolean)
      .join(",");
    return `${item.name} | ${item.calendar_id} | days=${days} | hours=${item.start_time ?? "09:00"}-${item.end_time ?? "17:00"}`;
  }).join("\n");
}

function duration(call: Call): string {
  if (!call.ended_at) return "live";
  const ms = new Date(call.ended_at).getTime() - new Date(call.started_at).getTime();
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}

function phoneNumber(call: Call): string {
  return call.direction === "inbound"
    ? (call.from_number ?? "unknown caller")
    : (call.to_number ?? "unknown number");
}

function who(call: Call): string {
  return call.crm_name ?? call.caller_name ?? phoneNumber(call);
}

function numberChangedSince(call: Call): boolean {
  return Boolean(call.crm_phone && call.crm_phone !== phoneNumber(call));
}

const OUTCOME_LABELS: Record<string, string> = {
  order_placed: "order",
  purchase_interest: "opportunity",
  appointment_booked: "booking",
};

const INDUSTRY_TEMPLATES = [
  { id: "clinic", label: "Clinic", instructions: "Clinic workflow starter: Use only verified service, provider, hours, and appointment facts from this company's knowledge base. Do not diagnose, prescribe, interpret test results, or promise outcomes. For urgent symptoms, tell the caller to contact local emergency services and alert authorized staff. Collect only the details needed to route or book the request." },
  { id: "real-estate", label: "Real estate", instructions: "Real-estate workflow starter: Ask about location, property type, budget range, and preferred viewing time. Use verified listing details only; do not promise availability, price, ownership, financing, or legal outcomes. Offer a viewing only after checking a configured staff calendar." },
  { id: "education", label: "Education", instructions: "Education workflow starter: Identify the course or program, learner's age group when relevant, and preferred campus or schedule. Use verified admission dates, fees, eligibility, and program details only. Do not guarantee admission or results; route sensitive student records to authorized staff." },
  { id: "ecommerce", label: "E-commerce", instructions: "E-commerce workflow starter: Use the company catalogue and order records for product, stock, delivery, and order questions. Follow only the published returns, warranty, and refund policies in the knowledge base. Do not claim a refund or payment is complete without a verified system status." },
  { id: "car-service", label: "Car service", instructions: "Car-service workflow starter: Collect vehicle make/model, service requested, and preferred appointment time. Do not diagnose a vehicle fault or declare a vehicle safe to drive. For immediate safety concerns, advise the customer to stop driving and contact qualified roadside assistance; notify authorized staff." },
  { id: "travel", label: "Travel", instructions: "Travel workflow starter: Collect destination, dates, party size, and booking reference when relevant. Use verified itinerary and policy information only. Do not guarantee fares, availability, visa eligibility, refunds, or travel outcomes; escalate urgent disruption requests to authorized staff." },
  { id: "legal-office", label: "Legal office", instructions: "Legal-office workflow starter: Do not provide legal advice, interpret law, assess a case, or promise an outcome. Collect the caller's preferred contact method and scheduling needs, then route the request to authorized legal staff. Do not collect sensitive case details unless explicitly required by the company's approved process." },
  { id: "it-support", label: "IT support", instructions: "IT-support workflow starter: Collect the affected service, device, error description, and business impact. Never ask for passwords, one-time codes, or recovery secrets. Use only approved troubleshooting steps in the knowledge base; escalate account access, security incidents, and suspected data exposure immediately." },
];

function OutcomeChips({ outcomes }: { outcomes: Outcome[] }) {
  if (!outcomes || outcomes.length === 0) return null;
  return (
    <span style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
      {outcomes.map((outcome, index) => (
        <span className="tag outcome" key={`${outcome.kind}-${index}`}>
          {OUTCOME_LABELS[outcome.kind] ?? outcome.kind}
          {outcome.order_ref ? ` ${outcome.order_ref}` : ""}
        </span>
      ))}
    </span>
  );
}

function formatArgs(payload: Record<string, unknown>): string {
  const entries = Object.entries(payload).filter(
    ([key]) => !["outcome", "result", "reason", "type"].includes(key),
  );
  if (entries.length === 0) return "";
  return entries.map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(" ");
}

export default function App() {
  const [user, setUser] = useState<DashboardUser | null>(null);
  const [ready, setReady] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const signOut = useCallback((message?: string) => {
    setUser(null);
    setAuthError(message ?? null);
  }, []);
  useEffect(() => {
    void api.me().then(setUser)
      .catch((err: unknown) => setAuthError(err instanceof Error ? err.message : "Could not check sign-in."))
      .finally(() => setReady(true));
  }, []);
  if (!ready) return <div className="auth-shell"><p>Loading Agent Operations…</p></div>;
  if (!user) return <LoginPanel onLogin={(nextUser) => { setAuthError(null); setUser(nextUser); }} initialError={authError} />;
  return <DashboardApp user={user} onSignOut={signOut} />;
}

function LoginPanel({
  onLogin,
  initialError,
}: {
  onLogin: (user: DashboardUser) => void;
  initialError: string | null;
}) {
  const [mode, setMode] = useState<"login" | "signup">(() =>
    window.location.pathname === "/signup" ? "signup" : "login",
  );
  const [otpSent, setOtpSent] = useState(false);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [workspaceName, setWorkspaceName] = useState("");
  const [error, setError] = useState<string | null>(initialError);
  const [info, setInfo] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    function syncModeFromPath() {
      setMode(window.location.pathname === "/signup" ? "signup" : "login");
      setOtpSent(false);
      setCode("");
    }
    window.addEventListener("popstate", syncModeFromPath);
    return () => window.removeEventListener("popstate", syncModeFromPath);
  }, []);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const result = await api.login(email, password);
      onLogin(result.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not sign in.");
    } finally { setBusy(false); }
  }
  async function requestCode() {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      const result = await api.requestSignupOtp(email);
      setOtpSent(true);
      setInfo(result.message);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not send a verification code.");
    } finally { setBusy(false); }
  }
  async function sendCode(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await requestCode();
  }
  async function finishSignup(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const result = await api.signup(email, code, password, workspaceName);
      window.history.replaceState({}, "", "/");
      onLogin(result.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create your account.");
    } finally { setBusy(false); }
  }
  function switchMode(nextMode: "login" | "signup") {
    window.history.pushState({}, "", nextMode === "signup" ? "/signup" : "/");
    setMode(nextMode);
    setError(null);
    setInfo(null);
    setOtpSent(false);
    setCode("");
  }
  return (
    <main className="auth-shell">
      {mode === "login" ? <form className="auth-card" onSubmit={(event) => void submit(event)}>
        <span className="eyebrow">Private operations workspace</span>
        <h1>Agent Operations</h1>
        <p>Sign in with your dashboard account.</p>
        <p className="help-copy">Sign in with the email and password for your dashboard account.</p>
        {error ? <p className="state error">{error}</p> : null}
        <label>Email<input type="email" autoComplete="username" value={email} onChange={(event) => setEmail(event.target.value)} required /></label>
        <label>Password<input type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} required /></label>
        <button className="primary-button" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
        <p className="auth-switch">New here? <button type="button" onClick={() => switchMode("signup")}>Create an account</button></p>
      </form> : <>
        {!otpSent ? <form className="auth-card" onSubmit={(event) => void sendCode(event)}>
          <span className="eyebrow">Private operations workspace</span>
          <h1>Create your account</h1>
          <p>Your workspace and dashboard data will be private to your account.</p>
          {error ? <p className="state error">{error}</p> : null}
          <label>Email<input type="email" autoComplete="email" value={email} onChange={(event) => setEmail(event.target.value)} maxLength={254} required /></label>
          <button className="primary-button" disabled={busy}>{busy ? "Sending code…" : "Email me a code"}</button>
          <p className="help-copy">We’ll email you a six-digit verification code. Check your spam folder if it doesn’t arrive.</p>
          <p className="auth-switch">Already have an account? <button type="button" onClick={() => switchMode("login")}>Sign in</button></p>
        </form> : <form className="auth-card" onSubmit={(event) => void finishSignup(event)}>
          <span className="eyebrow">Email verification</span>
          <h1>Finish signup</h1>
          <p>Enter the six-digit code sent to <strong>{email}</strong>.</p>
          {error ? <p className="state error">{error}</p> : null}
          {info ? <p className="auth-info">{info}</p> : null}
          <label>Verification code<input type="text" inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}" maxLength={6} value={code} onChange={(event) => setCode(event.target.value.replace(/\D/g, "").slice(0, 6))} required /></label>
          <label>Workspace name<input type="text" autoComplete="organization" maxLength={120} value={workspaceName} onChange={(event) => setWorkspaceName(event.target.value)} required /></label>
          <label>Password<input type="password" autoComplete="new-password" minLength={12} maxLength={128} value={password} onChange={(event) => setPassword(event.target.value)} required /><span className="field-hint">Use at least 12 characters.</span></label>
          <button className="primary-button" disabled={busy || code.length !== 6}>{busy ? "Creating workspace…" : "Create account"}</button>
          <p className="auth-switch"><button type="button" disabled={busy} onClick={() => void requestCode()}>Resend code</button> · <button type="button" disabled={busy} onClick={() => { setOtpSent(false); setCode(""); setError(null); setInfo(null); }}>Change email</button></p>
        </form>}
      </>}
    </main>
  );
}

function DashboardApp({
  user,
  onSignOut,
}: {
  user: DashboardUser;
  onSignOut: (message?: string) => void;
}) {
  const [stats, setStats] = useState<Stats | null>(null);
  const [calls, setCalls] = useState<Call[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [events, setEvents] = useState<CallEvent[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [companies, setCompanies] = useState<Company[]>([]);
  const [selectedCompany, setSelectedCompany] = useState(user.company_id ?? "default");
  const [creatingCompany, setCreatingCompany] = useState(false);
  const [changingPassword, setChangingPassword] = useState(false);
  const [view, setView] = useState<View>("overview");
  const [notice, setNotice] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      const [s, c, companyRows] = await Promise.all([
        api.stats(selectedCompany),
        api.calls(selectedCompany),
        api.companies(),
      ]);
      setStats(s);
      setCalls(c);
      setCompanies(companyRows);
      setLoadError(null);
      setSelected((current) =>
        current && c.some((call) => call.call_id === current)
          ? current
          : c[0]?.call_id ?? null,
      );
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onSignOut();
      setLoadError(err instanceof ApiError ? err.message : "Something went wrong.");
    }
  }, [selectedCompany, onSignOut]);

  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    if (!selected) return;
    let cancelled = false;
    void api
      .events(selected, selectedCompany)
      .then((rows) => !cancelled && setEvents(rows))
      .catch(() => !cancelled && setEvents([]));
    return () => {
      cancelled = true;
    };
  }, [selected, selectedCompany, calls]);

  const current = calls.find((c) => c.call_id === selected) ?? null;
  const canManage = user.role === "owner" || user.role === "manager";
  const navItems: [View, string][] = [
    ["overview", "Overview"], ["knowledge", "Knowledge base"],
    ["inventory", "Inventory & orders"],
    ["appointments", "Appointments"], ["conversations", "Conversations"],
    ["escalations", "Escalations"],
    ...(user.role !== "auditor" ? [["availability", "Staff availability"] as [View, string]] : []),
    ...(canManage ? [["company", "Company setup"] as [View, string], ["team", "Team access"] as [View, string], ["audit", "Audit log"] as [View, string]] : []),
  ];

  return (
    <div className="shell">
      <header className="masthead">
        <h1>Agent Operations</h1>
        <span className="sub">Voice · WhatsApp · CRM · Scheduling</span>
        <label className="company-select">
          Company
          <select
            value={selectedCompany}
            onChange={(event) => {
              setSelectedCompany(event.target.value);
              setCreatingCompany(false);
            }}
          >
            {companies.map((company) => (
              <option value={company.id} key={company.id}>{company.name}</option>
            ))}
          </select>
        </label>
        {user.role === "owner" ? <button className="quiet-button" type="button" onClick={() => { setCreatingCompany(true); setView("company"); }}>Add company</button> : null}
        <span className="account-chip">{user.email} · {user.role}</span>
        <button className="quiet-button" type="button" onClick={() => setChangingPassword(true)}>Change password</button>
        <button className="quiet-button" type="button" onClick={() => { void api.logout().finally(onSignOut); }}>Sign out</button>
      </header>

      <nav className="primary-nav" aria-label="Workspace sections">
        {navItems.map(([key, label]) => (
          <button
            type="button"
            key={key}
            className={`nav-tab ${view === key ? "active" : ""}`}
            aria-current={view === key ? "page" : undefined}
            onClick={() => setView(key)}
          >
            {label}
          </button>
        ))}
      </nav>

      {notice ? <p className="notice">{notice}</p> : null}

      {loadError ? (
        <p className="state error">
          {loadError}
        </p>
      ) : null}

      {view === "overview" ? (
        <>
          <Figures stats={stats} />
          <div className="panes">
            <section>
              <h2 className="pane-title">Calls</h2>
              {calls.length === 0 && !loadError ? (
                <p className="state">
                  No calls yet. New calls will appear here.
                </p>
              ) : (
                <ul className="call-list">
                  {calls.map((call) => (
                    <li key={call.call_id}>
                      <button
                        type="button"
                        className="call-row"
                        aria-current={call.call_id === selected}
                        onClick={() => setSelected(call.call_id)}
                      >
                        <span className="line-1">
                          <span className="who">{who(call)}</span>
                          <span className="when">{relativeTime(call.started_at)}</span>
                        </span>
                        <span className="line-1" style={{ marginTop: 6 }}>
                          <span style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                            <span className={`tag ${call.status}`}>
                              {call.status.replace("_", " ")}
                            </span>
                            <span className="tag dir">{call.direction}</span>
                            <OutcomeChips outcomes={call.outcomes} />
                          </span>
                          <span className="when">{duration(call)}</span>
                        </span>
                        {call.summary ? <span className="line-2">{call.summary}</span> : null}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </section>
            <section>
              <h2 className="pane-title">Transcript &amp; actions</h2>
              <CallDetail call={current} events={events} />
            </section>
          </div>
        </>
      ) : null}
      {view === "knowledge" ? <KnowledgePanel companyId={selectedCompany} onNotice={setNotice} readOnly={!canManage} canResolve={user.role !== "auditor"} /> : null}
      {view === "inventory" ? <InventoryPanel companyId={selectedCompany} canManage={canManage} /> : null}
      {view === "appointments" ? <AppointmentsPanel companyId={selectedCompany} canManage={canManage} /> : null}
      {view === "conversations" ? <ConversationsPanel companyId={selectedCompany} onNotice={setNotice} canTakeOver={user.role !== "auditor"} /> : null}
      {view === "escalations" ? <EscalationsPanel companyId={selectedCompany} role={user.role} /> : null}
      {view === "availability" && user.role !== "auditor" ? <HumanAvailabilityPanel companyId={selectedCompany} canManage={canManage} /> : null}
      {view === "overview" ? <FeedbackPanel companyId={selectedCompany} /> : null}
      {view === "audit" && canManage ? <AuditPanel companyId={selectedCompany} /> : null}
      {view === "company" ? (
        <CompanyPanel
          key={creatingCompany ? "new-company" : selectedCompany}
          company={creatingCompany ? null : companies.find((company) => company.id === selectedCompany) ?? null}
          onSaved={async (company) => {
            setCreatingCompany(false);
            await refresh();
            setSelectedCompany(company.id);
            setNotice(`${company.name} settings saved.`);
          }}
        />
      ) : null}
      {view === "team" && canManage ? <TeamPanel companyId={selectedCompany} role={user.role} currentUserId={user.id} /> : null}
      {changingPassword ? <PasswordPanel onClose={() => setChangingPassword(false)} onChanged={() => onSignOut("Password changed. Sign in with your new password.")} /> : null}
    </div>
  );
}

function InventoryPanel({ companyId, canManage }: { companyId: string; canManage: boolean }) {
  const [products, setProducts] = useState<Product[]>([]);
  const [orders, setOrders] = useState<Order[]>([]);
  const [sku, setSku] = useState("");
  const [name, setName] = useState("");
  const [price, setPrice] = useState("");
  const [stock, setStock] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refresh = useCallback(async () => {
    const [productRows, orderRows] = await Promise.all([
      api.products(companyId),
      api.orders(companyId),
    ]);
    setProducts(productRows);
    setOrders(orderRows);
  }, [companyId]);
  useEffect(() => {
    let cancelled = false;
    void refresh().catch((err: unknown) => {
      if (!cancelled) setError(err instanceof Error ? err.message : "Could not load inventory.");
    });
    return () => { cancelled = true; };
  }, [refresh]);
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const parsedPrice = Number(price);
    const parsedStock = Number(stock);
    if (!Number.isFinite(parsedPrice) || !Number.isInteger(parsedStock) || parsedPrice < 0 || parsedStock < 0) {
      setError("Enter a non-negative price and a whole-number stock count.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.saveProduct(companyId, {
        sku: sku.trim().toUpperCase(), name: name.trim(),
        price_cents: Math.round(parsedPrice * 100), stock_qty: parsedStock,
      });
      setSku(""); setName(""); setPrice(""); setStock("");
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not save product."); }
    finally { setBusy(false); }
  }
  async function remove(product: Product) {
    if (!window.confirm(`Remove ${product.name} (${product.sku}) from this company's catalogue?`)) return;
    setBusy(true); setError(null);
    try {
      await api.deleteProduct(companyId, product.sku);
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not remove product."); }
    finally { setBusy(false); }
  }
  async function savePayment(event: FormEvent<HTMLFormElement>, order: Order) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const status = form.get("payment_status");
    const invoiceUrl = form.get("invoice_url");
    if (typeof status !== "string" || typeof invoiceUrl !== "string") return;
    setBusy(true); setError(null);
    try {
      await api.updateOrderPayment(
        companyId,
        order.order_ref,
        status as Order["payment_status"],
        invoiceUrl.trim(),
      );
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not update payment details."); }
    finally { setBusy(false); }
  }
  async function saveOrderStatus(event: FormEvent<HTMLFormElement>, order: Order) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const status = form.get("order_status");
    if (typeof status !== "string") return;
    setBusy(true); setError(null);
    try {
      await api.updateOrderStatus(companyId, order.order_ref, status as Order["status"]);
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not update order status."); }
    finally { setBusy(false); }
  }
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Company ERP</span><h2>Inventory &amp; orders</h2></div><span className="count-badge">{products.length} products · {orders.length} recent orders</span></div>
      <p className="help-copy">Each company's catalogue, stock counts, and order history are stored separately. Orders placed by the agent reserve stock immediately.</p>
      {error ? <p className="state error">{error}</p> : null}
      {canManage ? <form className="editor-form inventory-form" onSubmit={(event) => void save(event)}>
        <label>SKU<input value={sku} onChange={(event) => setSku(event.target.value)} required maxLength={64} /></label>
        <label>Product name<input value={name} onChange={(event) => setName(event.target.value)} required maxLength={200} /></label>
        <label>Price<input type="number" min="0" step="0.01" value={price} onChange={(event) => setPrice(event.target.value)} required /></label>
        <label>Stock quantity<input type="number" min="0" step="1" value={stock} onChange={(event) => setStock(event.target.value)} required /></label>
        <button className="primary-button" disabled={busy}>{busy ? "Saving…" : "Save product"}</button>
      </form> : null}
      <h3 className="subsection-title">Catalogue</h3>
      {products.length === 0 ? <p className="state">No products configured for this company.</p> : <div className="table-wrap"><table><thead><tr><th>SKU</th><th>Product</th><th>Price</th><th>Stock</th>{canManage ? <th>Action</th> : null}</tr></thead><tbody>
        {products.map((product) => <tr key={product.sku}><td>{product.sku}</td><td>{product.name}</td><td>${(product.price_cents / 100).toFixed(2)}</td><td>{product.stock_qty}</td>{canManage ? <td><button className="quiet-button danger-text" type="button" disabled={busy} onClick={() => void remove(product)}>Remove</button></td> : null}</tr>)}
      </tbody></table></div>}
      <h3 className="subsection-title">Recent orders</h3>
      <p className="help-copy">Your team maintains fulfilment and payment status. Status changes and invoice updates are emailed to the company's alert address when email is configured.</p>
      {orders.length === 0 ? <p className="state">No orders yet.</p> : <div className="table-wrap"><table><thead><tr><th>Reference</th><th>Order status</th><th>Total</th><th>ETA</th><th>Tracking</th><th>Payment &amp; invoice</th></tr></thead><tbody>
        {orders.map((order) => <tr key={order.order_ref}><td>{order.order_ref}</td><td>{canManage ? <form className="order-status-form" onSubmit={(event) => void saveOrderStatus(event, order)}>
          <select name="order_status" aria-label={`Order status for ${order.order_ref}`} defaultValue={order.status} disabled={busy}>
            <option value="processing">Processing</option><option value="shipped">Shipped</option><option value="delivered">Delivered</option><option value="cancelled">Cancelled</option>
          </select>
          <button className="quiet-button" type="submit" disabled={busy}>{busy ? "Saving…" : "Save"}</button>
        </form> : <span className={`tag ${order.status}`}>{order.status}</span>}</td><td>${(order.total_cents / 100).toFixed(2)}</td><td>{order.eta ?? "—"}</td><td>{order.tracking_ref ?? "—"}</td><td>{canManage ? <form className="payment-form" onSubmit={(event) => void savePayment(event, order)}>
          <select name="payment_status" aria-label={`Payment status for ${order.order_ref}`} defaultValue={order.payment_status} disabled={busy}>
            <option value="unpaid">Unpaid</option><option value="pending">Pending</option><option value="paid">Paid</option><option value="refunded">Refunded</option>
          </select>
          <input name="invoice_url" type="url" aria-label={`Invoice URL for ${order.order_ref}`} placeholder="https://invoice…" defaultValue={order.invoice_url ?? ""} maxLength={2048} disabled={busy} />
          <button className="quiet-button" type="submit" disabled={busy}>{busy ? "Saving…" : "Save"}</button>
        </form> : <><span className={`tag ${order.payment_status}`}>{order.payment_status}</span>{order.invoice_url ? <a className="invoice-link" href={order.invoice_url} target="_blank" rel="noreferrer">Invoice</a> : null}</>}</td></tr>)}
      </tbody></table></div>}
    </section>
  );
}

function PasswordPanel({ onClose, onChanged }: { onClose: () => void; onChanged: () => void }) {
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.changePassword(currentPassword, newPassword);
      onChanged();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not change password."); }
    finally { setBusy(false); }
  }
  return (
    <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <form className="auth-card password-dialog" role="dialog" aria-modal="true" aria-labelledby="password-title" onSubmit={(event) => void submit(event)}>
        <span className="eyebrow">Account security</span>
        <h2 id="password-title">Change password</h2>
        <label>Current password<input type="password" autoComplete="current-password" autoFocus value={currentPassword} onChange={(event) => setCurrentPassword(event.target.value)} required /></label>
        <label>New password<input type="password" autoComplete="new-password" value={newPassword} onChange={(event) => setNewPassword(event.target.value)} minLength={12} required /></label>
        {error ? <p className="state error">{error}</p> : null}
        <div className="password-actions"><button className="primary-button" disabled={busy}>{busy ? "Updating…" : "Update password"}</button><button className="quiet-button" type="button" onClick={onClose}>Cancel</button></div>
        <p className="help-copy">Changing your password signs out all dashboard sessions. Sign in again with the new password.</p>
      </form>
    </div>
  );
}

function Figures({ stats }: { stats: Stats | null }) {
  const items: { label: string; value: string; tone?: string; detail?: string }[] = stats
    ? [
        { label: "Calls 24h", value: String(stats.calls_24h) },
        { label: "Calls 30d", value: String(stats.calls_30d) },
        { label: "Bookings", value: String(stats.bookings_30d), detail: "Last 30 days" },
        { label: "Upcoming", value: String(stats.upcoming_appointments) },
        { label: "Orders", value: String(stats.orders_30d), detail: "Last 30 days" },
        { label: "Sales", value: `$${(stats.sales_cents_30d / 100).toLocaleString([], { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`, detail: "Last 30 days" },
        { label: "Open follow-ups", value: String(stats.open_escalations + stats.unresolved_conversations), tone: stats.open_escalations + stats.unresolved_conversations > 0 ? "is-alert" : "" },
        { label: "Satisfaction", value: stats.feedback_30d ? `${Number(stats.average_satisfaction_30d).toFixed(1)} / 5` : "No ratings", detail: `Live now: ${stats.active_calls}`, tone: stats.active_calls > 0 ? "is-live" : "" },
      ]
    : [];

  return (
    <div className="figures">
      {items.map((item) => (
        <div className={`figure ${item.tone ?? ""}`} key={item.label}>
          <div className="value">{item.value}</div>
          <div className="label">{item.label}{item.detail ? ` · ${item.detail}` : ""}</div>
        </div>
      ))}
    </div>
  );
}

function FeedbackPanel({ companyId }: { companyId: string }) {
  const [feedback, setFeedback] = useState<CustomerFeedback[]>([]);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    const load = () => void api.customerFeedback(companyId)
      .then((rows) => { if (!cancelled) { setFeedback(rows); setError(null); } })
      .catch((err: unknown) => { if (!cancelled) setError(err instanceof Error ? err.message : "Could not load customer feedback."); });
    load();
    const timer = window.setInterval(load, POLL_MS);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [companyId]);
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Customer experience</span><h2>Recent feedback</h2></div><span className="count-badge">{feedback.length} ratings</span></div>
      <p className="help-copy">Callers are asked once for an optional rating at the end of routine calls. Emergency and handoff calls skip the survey.</p>
      {error ? <p className="state error">{error}</p> : null}
      {feedback.length === 0 ? <p className="state">No customer ratings recorded yet.</p> : <div className="table-wrap"><table><thead><tr><th>Rating</th><th>Customer</th><th>Comment</th><th>When</th><th>Call</th></tr></thead><tbody>
        {feedback.slice(0, 30).map((row) => <tr key={row.id}><td><span className={`tag ${row.rating <= 2 ? "failed" : "dir"}`}>{row.rating} / 5</span></td><td>{row.caller_name ?? row.from_number ?? "Caller"}</td><td>{row.comment ?? "—"}</td><td>{relativeTime(row.created_at)}</td><td>{row.call_id}</td></tr>)}
      </tbody></table></div>}
    </section>
  );
}

function HumanAvailabilityPanel({ companyId, canManage }: { companyId: string; canManage: boolean }) {
  const [agents, setAgents] = useState<HumanAgent[]>([]);
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [email, setEmail] = useState("");
  const [busyId, setBusyId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refresh = useCallback(async () => setAgents(await api.humanAgents(companyId)), [companyId]);
  useEffect(() => {
    let cancelled = false;
    void api.humanAgents(companyId).then((rows) => { if (!cancelled) setAgents(rows); })
      .catch((err: unknown) => { if (!cancelled) setError(err instanceof Error ? err.message : "Could not load staff availability."); });
    return () => { cancelled = true; };
  }, [companyId]);
  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError(null);
    try {
      await api.addHumanAgent(companyId, name.trim(), phone.trim(), email.trim());
      setName(""); setPhone(""); setEmail("");
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not add staff member."); }
    finally { setBusy(false); }
  }
  async function changeAvailability(agent: HumanAgent, availability: HumanAgent["availability"]) {
    setBusyId(agent.id); setError(null);
    try {
      await api.setHumanAgentAvailability(companyId, agent.id, availability);
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not update availability."); }
    finally { setBusyId(null); }
  }
  async function remove(agent: HumanAgent) {
    if (!window.confirm(`Remove ${agent.name} from the handoff roster?`)) return;
    setBusyId(agent.id); setError(null);
    try { await api.removeHumanAgent(companyId, agent.id); await refresh(); }
    catch (err) { setError(err instanceof Error ? err.message : "Could not remove staff member."); }
    finally { setBusyId(null); }
  }
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Human handoff roster</span><h2>Staff availability</h2></div><span className="count-badge">{agents.filter((agent) => agent.availability === "available").length} available</span></div>
      <p className="help-copy">Mark a person available when they can accept a warm transfer. The agent calls an available person first and falls back to the company escalation number if nobody is available. Status is manual and should be kept current.</p>
      {error ? <p className="state error">{error}</p> : null}
      {canManage ? <form className="editor-form team-form" onSubmit={(event) => void add(event)}>
        <label>Name<input value={name} onChange={(event) => setName(event.target.value)} maxLength={120} required /></label>
        <label>Phone<input type="tel" value={phone} onChange={(event) => setPhone(event.target.value)} placeholder="+1 415 555 0199" required /></label>
        <label>Email for alerts<input type="email" value={email} onChange={(event) => setEmail(event.target.value)} /></label>
        <button className="primary-button" disabled={busy}>{busy ? "Adding…" : "Add staff member"}</button>
      </form> : null}
      {agents.length === 0 ? <p className="state">No handoff staff added for this company.</p> : <div className="table-wrap"><table><thead><tr><th>Name</th><th>Phone</th><th>Email</th><th>Availability</th>{canManage ? <th /> : null}</tr></thead><tbody>
        {agents.map((agent) => <tr key={agent.id}><td>{agent.name}</td><td>{agent.phone}</td><td>{agent.email ?? "—"}</td><td><select aria-label={`Availability for ${agent.name}`} value={agent.availability} disabled={busyId === agent.id} onChange={(event) => void changeAvailability(agent, event.target.value as HumanAgent["availability"])}><option value="available">Available</option><option value="busy">Busy</option><option value="offline">Offline</option></select></td>{canManage ? <td><button className="quiet-button danger-text" type="button" disabled={busyId === agent.id} onClick={() => void remove(agent)}>Remove</button></td> : null}</tr>)}
      </tbody></table></div>}
    </section>
  );
}

function CallDetail({ call, events }: { call: Call | null; events: CallEvent[] }) {
  if (!call) {
    return <div className="detail"><p className="state">Select a call to see what happened.</p></div>;
  }

  return (
    <div className="detail">
      <div className="detail-head">
        <h2>{who(call)}</h2>
        <div className="detail-meta">
          <span title="The number this call came from, as it was at the time">
            called from {phoneNumber(call)}
          </span>
          {numberChangedSince(call) ? (
            <span
              title="The contact's number in the CRM today. It has changed since this call."
              style={{ color: "var(--warn)" }}
            >
              CRM now {call.crm_phone}
            </span>
          ) : null}
          <span>{call.direction}</span>
          <span>{duration(call)}</span>
          {call.hubspot_contact_id ? <span>CRM {call.hubspot_contact_id}</span> : <span>no CRM match</span>}
          <span className={`tag ${call.status}`}>{call.status.replace("_", " ")}</span>
          <OutcomeChips outcomes={call.outcomes} />
        </div>
        <div className="detail-meta" style={{ color: "var(--ink-faint)" }}>
          <span>{call.call_id}</span>
        </div>
      </div>

      {call.summary ? (
        <div className="detail-summary">
          <span className="eyebrow">Summary written by the agent</span>
          {call.summary}
        </div>
      ) : null}

      {events.length === 0 ? (
        <p className="state">Nothing recorded on this call yet.</p>
      ) : (
        <div className="timeline">
          {events.map((event) => (
            <Turn key={event.id} event={event} />
          ))}
        </div>
      )}
    </div>
  );
}

function KnowledgePanel({
  companyId,
  onNotice,
  readOnly,
  canResolve,
}: {
  companyId: string;
  onNotice: (message: string | null) => void;
  readOnly: boolean;
  canResolve: boolean;
}) {
  const [documents, setDocuments] = useState<import("./types").KnowledgeDocument[]>([]);
  const [questions, setQuestions] = useState<UnansweredQuestion[]>([]);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const refresh = useCallback(async () => {
    try {
      const [documentRows, questionRows] = await Promise.all([
        api.documents(companyId), api.unansweredQuestions(companyId),
      ]);
      setDocuments(documentRows);
      setQuestions(questionRows);
      setError(null);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not load the knowledge base.");
    }
  }, [companyId]);
  useEffect(() => { void refresh(); }, [refresh]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    try {
      await api.createDocument(companyId, { title: title.trim(), body: body.trim() });
      setTitle("");
      setBody("");
      await refresh();
      onNotice("Document added to this company's knowledge base.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not add document.");
    } finally {
      setBusy(false);
    }
  }

  async function remove(documentId: number) {
    try {
      await api.deleteDocument(companyId, documentId);
      await refresh();
      onNotice("Document removed from this company’s knowledge base.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not remove document.");
    }
  }

  async function resolveQuestion(questionId: number) {
    try {
      await api.resolveUnansweredQuestion(companyId, questionId);
      await refresh();
      onNotice("Question marked resolved.");
    } catch (err) { setError(err instanceof Error ? err.message : "Could not update the question."); }
  }

  return (
    <section className="workspace-panel">
      <div className="section-heading">
        <div><span className="eyebrow">Company-only source material</span><h2>Knowledge base</h2></div>
        <span className="count-badge">{documents.length} documents</span>
      </div>
      <p className="help-copy">Answers are retrieved only from documents attached to the selected company. Add policies, services, hours, FAQs, and escalation rules.</p>
      {error ? <p className="state error">{error}</p> : null}
      <div className="section-heading nested-heading">
        <div><span className="eyebrow">Knowledge gaps</span><h3>Unanswered questions</h3></div>
        <span className="count-badge">{questions.filter((question) => question.status === "open").length} open</span>
      </div>
      <p className="help-copy">Questions that were not covered by this company's verified information appear here for follow-up and knowledge-base updates.</p>
      {questions.length === 0 ? <p className="state">No unanswered questions have been flagged.</p> : <div className="table-wrap"><table><thead><tr><th>Question</th><th>Source</th><th>When</th><th>Reference</th><th>Status</th></tr></thead><tbody>
        {questions.map((question) => <tr key={question.id}><td>{question.question}</td><td>{question.source}</td><td>{relativeTime(question.created_at)}</td><td>{question.call_id ?? question.conversation_id ?? "—"}</td><td>{question.status === "open" && canResolve ? <button className="quiet-button" type="button" onClick={() => void resolveQuestion(question.id)}>Mark resolved</button> : question.status}</td></tr>)}
      </tbody></table></div>}
      {!readOnly ? <form className="editor-form" onSubmit={(event) => void save(event)}>
        <label>Document title<input value={title} onChange={(event) => setTitle(event.target.value)} required maxLength={160} /></label>
        <label>Company information<textarea value={body} onChange={(event) => setBody(event.target.value)} required rows={6} /></label>
          <button className="primary-button" disabled={busy}>{busy ? "Adding…" : "Add to knowledge base"}</button>
      </form> : null}
      <div className="document-list">
        {documents.length === 0 ? <p className="state">No company documents yet.</p> : documents.map((document) => (
          <article className="document-row" key={document.id}>
            <div><h3>{document.title}</h3><p>{document.body}</p><small>Added {relativeTime(document.indexed_at)}</small></div>
            {!readOnly ? <button className="quiet-button danger-text" type="button" onClick={() => void remove(document.id)}>Remove</button> : null}
          </article>
        ))}
      </div>
    </section>
  );
}

function AppointmentsPanel({ companyId, canManage }: { companyId: string; canManage: boolean }) {
  const [appointments, setAppointments] = useState<import("./types").Appointment[]>([]);
  const [rescheduleTarget, setRescheduleTarget] = useState<number | null>(null);
  const [slots, setSlots] = useState<import("./types").AppointmentSlot[]>([]);
  const [slotChoice, setSlotChoice] = useState("");
  const [busyId, setBusyId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const rows = await api.appointments(companyId);
        if (!cancelled) { setAppointments(rows); setError(null); }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : "Could not load appointments.");
      }
    }
    void load();
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [companyId]);
  async function beginReschedule(appointmentId: number) {
    setError(null);
    setBusyId(appointmentId);
    try {
      const available = await api.appointmentSlots(companyId);
      setSlots(available);
      setRescheduleTarget(appointmentId);
      setSlotChoice(available[0]?.starts_at ?? "");
      if (available.length === 0) setError("No available appointment slots were returned.");
    } catch (err) { setError(err instanceof Error ? err.message : "Could not load available slots."); }
    finally { setBusyId(null); }
  }
  async function cancelBooking(appointmentId: number) {
    if (!window.confirm("Cancel this appointment?")) return;
    setBusyId(appointmentId);
    setError(null);
    try {
      await api.cancelAppointment(companyId, appointmentId);
      setAppointments(await api.appointments(companyId));
    }
    catch (err) { setError(err instanceof Error ? err.message : "Could not cancel appointment."); }
    finally { setBusyId(null); }
  }
  async function recordNoShow(appointmentId: number) {
    setBusyId(appointmentId);
    setError(null);
    try {
      await api.markNoShow(companyId, appointmentId);
      setAppointments(await api.appointments(companyId));
    } catch (err) { setError(err instanceof Error ? err.message : "Could not record the no-show."); }
    finally { setBusyId(null); }
  }
  async function confirmReschedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!rescheduleTarget || !slotChoice) return;
    setBusyId(rescheduleTarget);
    setError(null);
    try {
      const chosen = slots.find((slot) => slot.starts_at === slotChoice);
      await api.rescheduleAppointment(companyId, rescheduleTarget, slotChoice, chosen?.calendar_id, chosen?.calendar_name);
      setRescheduleTarget(null);
      setSlots([]);
      setAppointments(await api.appointments(companyId));
    } catch (err) { setError(err instanceof Error ? err.message : "Could not reschedule appointment."); }
    finally { setBusyId(null); }
  }
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Company calendar</span><h2>Appointments</h2></div><span className="count-badge">{appointments.length} bookings</span></div>
      {error ? <p className="state error">{error}</p> : null}
      {appointments.length === 0 ? <p className="state">No appointments are booked yet.</p> : (
        <div className="table-wrap"><table><thead><tr><th>When</th><th>Staff calendar</th><th>Customer</th><th>Contact</th><th>Duration</th><th>Status</th><th>Notes</th>{canManage ? <th>Actions</th> : null}</tr></thead>
          <tbody>{appointments.map((appointment) => (
            <tr key={appointment.id}>
              <td>{new Date(appointment.starts_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short", timeZone: appointment.timezone ?? undefined })}<small>{appointment.timezone}</small></td>
              <td>{appointment.calendar_name ?? "—"}</td>
              <td>{appointment.customer_name ?? "—"}</td><td>{appointment.customer_phone ?? appointment.customer_email ?? "—"}</td>
              <td>{appointment.duration_minutes} min</td><td><span className={`tag ${appointment.status}`}>{appointment.status}</span></td><td>{appointment.notes ?? "—"}</td>
              {canManage ? <td>{appointment.status === "confirmed" ? <div className="appointment-actions">{new Date(appointment.starts_at).getTime() < Date.now() ? <button className="quiet-button" type="button" disabled={busyId === appointment.id} onClick={() => void recordNoShow(appointment.id)}>Mark no-show</button> : null}<button className="quiet-button" type="button" disabled={busyId === appointment.id} onClick={() => void beginReschedule(appointment.id)}>Reschedule</button><button className="quiet-button danger-text" type="button" disabled={busyId === appointment.id} onClick={() => void cancelBooking(appointment.id)}>Cancel</button></div> : "—"}</td> : null}
            </tr>
          ))}</tbody></table></div>
      )}
      {rescheduleTarget ? <form className="reply-form reschedule-form" onSubmit={(event) => void confirmReschedule(event)}><label>Choose a new slot<select value={slotChoice} onChange={(event) => setSlotChoice(event.target.value)} required><option value="" disabled>Select a time</option>{slots.map((slot) => <option key={slot.starts_at} value={slot.starts_at}>{slot.when}</option>)}</select></label><button className="primary-button" disabled={busyId === rescheduleTarget || !slotChoice}>{busyId === rescheduleTarget ? "Rescheduling…" : "Confirm new time"}</button><button className="quiet-button" type="button" onClick={() => setRescheduleTarget(null)}>Keep current booking</button></form> : null}
    </section>
  );
}

function ConversationsPanel({
  companyId,
  onNotice,
  canTakeOver,
}: {
  companyId: string;
  onNotice: (message: string | null) => void;
  canTakeOver: boolean;
}) {
  const [conversations, setConversations] = useState<import("./types").Conversation[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [messages, setMessages] = useState<import("./types").ConversationMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refresh = useCallback(async () => {
    const rows = await api.conversations(companyId);
    setConversations(rows);
    setSelected((current) => current && rows.some((row) => row.id === current) ? current : rows[0]?.id ?? null);
  }, [companyId]);
  useEffect(() => {
    const load = () => void refresh().catch((err: unknown) => setError(err instanceof Error ? err.message : "Could not load conversations."));
    load();
    const timer = window.setInterval(load, POLL_MS);
    return () => window.clearInterval(timer);
  }, [refresh]);
  useEffect(() => {
    if (!selected) { setMessages([]); return; }
    const conversationId = selected;
    let cancelled = false;
    async function load() {
      try {
        const rows = await api.messages(companyId, conversationId);
        if (!cancelled) { setMessages(rows); setError(null); }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : "Could not load messages.");
      }
    }
    void load();
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [companyId, selected]);
  const current = conversations.find((conversation) => conversation.id === selected) ?? null;
  const humanTakeover = Boolean(current?.human_takeover);

  async function toggleTakeover() {
    if (!selected) return;
    try {
      await api.takeover(companyId, selected, !humanTakeover);
      await refresh();
      onNotice(humanTakeover ? "AI replies resumed for this conversation." : "Human takeover enabled. New WhatsApp messages will wait for staff.");
    } catch (err) { setError(err instanceof Error ? err.message : "Could not change takeover state."); }
  }
  async function sendReply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selected || !draft.trim()) return;
    setBusy(true);
    try {
      const result = await api.reply(companyId, selected, draft.trim());
      setDraft("");
      await refresh();
      setMessages(await api.messages(companyId, selected));
      onNotice(`Reply delivery: ${result.status}.`);
    } catch (err) { setError(err instanceof Error ? err.message : "Could not send reply."); }
    finally { setBusy(false); }
  }

  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Phone and WhatsApp thread history</span><h2>Conversations</h2></div><span className="count-badge">{conversations.length} threads</span></div>
      {error ? <p className="state error">{error}</p> : null}
      <div className="conversation-layout">
        <div className="thread-list">
          {conversations.length === 0 ? <p className="state">No conversations recorded yet.</p> : conversations.map((conversation) => (
            <button className={`thread-row ${conversation.id === selected ? "selected" : ""}`} type="button" key={conversation.id} onClick={() => setSelected(conversation.id)}>
              <span className="line-1"><strong>{conversation.customer_name ?? conversation.customer_phone ?? "Unknown customer"}</strong><small>{relativeTime(conversation.updated_at)}</small></span>
              <span className="line-1"><span className="tag dir">{conversation.channel}</span><span className="tag">{conversation.status}</span></span>
              <span className="thread-preview">{conversation.last_message ?? "No messages yet"}</span>
            </button>
          ))}
        </div>
        <div className="message-view">
          {current ? <>
            <div className="message-head"><div><strong>{current.customer_name ?? current.customer_phone ?? "Customer"}</strong><small>{current.customer_phone} · {current.language}</small></div>{canTakeOver ? <button className={humanTakeover ? "quiet-button" : "secondary-button"} type="button" onClick={() => void toggleTakeover()}>{humanTakeover ? "Resume AI" : "Take over"}</button> : null}</div>
            <div className="message-list">{messages.map((message) => <article className={`message-bubble ${message.direction}`} key={message.id}><small>{message.sender} · {clockTime(message.created_at)}</small><p>{message.body}</p></article>)}</div>
            {canTakeOver ? <form className="reply-form" onSubmit={(event) => void sendReply(event)}><textarea value={draft} onChange={(event) => setDraft(event.target.value)} rows={2} placeholder="Write a WhatsApp reply…" required /><button className="primary-button" disabled={busy}>{busy ? "Sending…" : "Send reply"}</button></form> : null}
          </> : <p className="state">Choose a conversation to review its messages.</p>}
        </div>
      </div>
    </section>
  );
}

function EscalationsPanel({ companyId, role }: { companyId: string; role: DashboardUser["role"] }) {
  const [escalations, setEscalations] = useState<import("./types").Escalation[]>([]);
  const [notifications, setNotifications] = useState<import("./types").Notification[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<number | null>(null);
  const canUpdateEscalations = role !== "auditor";
  const canRetryNotifications = role === "owner" || role === "manager";
  const refresh = useCallback(async () => {
    const [rows, notices] = await Promise.all([api.escalations(companyId), api.notifications(companyId)]);
    setEscalations(rows);
    setNotifications(notices);
  }, [companyId]);
  useEffect(() => {
    let cancelled = false;
    const load = () => void refresh()
      .then(() => { if (!cancelled) setError(null); })
      .catch((err: unknown) => { if (!cancelled) setError(err instanceof Error ? err.message : "Could not load follow-ups."); });
    load();
    const timer = window.setInterval(load, POLL_MS);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [refresh]);
  async function changeStatus(id: number, status: string) {
    setBusyId(id);
    setError(null);
    try {
      await api.setEscalationStatus(companyId, id, status);
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not update escalation."); }
    finally { setBusyId(null); }
  }
  async function retryNotification(id: number) {
    setBusyId(-id);
    setError(null);
    try {
      const result = await api.retryNotification(companyId, id);
      await refresh();
      if (result.status === "queued") setError("This notification is queued until its provider is configured.");
    } catch (err) { setError(err instanceof Error ? err.message : "Could not retry notification."); }
    finally { setBusyId(null); }
  }
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Human follow-up queue</span><h2>Escalations</h2></div><span className="count-badge">{escalations.filter((row) => row.status !== "resolved").length} open</span></div>
      {error ? <p className="state error">{error}</p> : null}
      {escalations.length === 0 ? <p className="state">No callback requests or escalations.</p> : <div className="table-wrap"><table><thead><tr><th>Priority</th><th>Customer</th><th>Reason</th><th>Call / thread</th><th>Created</th><th>Status</th></tr></thead><tbody>
        {escalations.map((row) => <tr key={row.id}><td><span className={`tag ${row.urgent ? "failed" : "dir"}`}>{row.urgent ? "urgent" : "normal"}</span></td><td>{row.caller_name ?? "Unknown"}<small>{row.caller_phone}</small></td><td>{row.reason}</td><td>{row.call_id ?? row.conversation_id}</td><td>{relativeTime(row.created_at)}</td><td><select aria-label={`Status for escalation ${row.id}`} value={row.status} disabled={!canUpdateEscalations || busyId === row.id} onChange={(event) => void changeStatus(row.id, event.target.value)}><option value="open">Open</option><option value="assigned">Assigned</option><option value="resolved">Resolved</option></select></td></tr>)}
      </tbody></table></div>}
      <div className="section-heading nested-heading"><div><span className="eyebrow">Outbound delivery queue</span><h3>Notifications</h3></div></div>
      {notifications.length === 0 ? <p className="state">No notifications queued.</p> : <div className="table-wrap"><table><thead><tr><th>Channel</th><th>Recipient</th><th>Message</th><th>Created</th><th>Status</th></tr></thead><tbody>
        {notifications.slice(0, 30).map((row) => <tr key={row.id}><td>{row.channel}</td><td>{row.recipient}</td><td>{row.subject ?? row.body}</td><td>{relativeTime(row.created_at)}</td><td><span className={`tag ${row.status === "failed" ? "failed" : "dir"}`}>{row.status}</span>{row.error ? <small>{row.error}</small> : null}{canRetryNotifications && row.status === "failed" ? <button className="quiet-button" type="button" disabled={busyId === -row.id} onClick={() => void retryNotification(row.id)}>{busyId === -row.id ? "Retrying…" : "Retry"}</button> : null}</td></tr>)}
      </tbody></table></div>}
    </section>
  );
}

function AuditPanel({ companyId }: { companyId: string }) {
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const rows = await api.audit(companyId);
        if (!cancelled) { setEvents(rows); setError(null); }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : "Could not load the audit log.");
      }
    }
    void load();
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [companyId]);
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Owner and manager activity</span><h2>Audit log</h2></div><span className="count-badge">{events.length} recent changes</span></div>
      <p className="help-copy">Dashboard changes are recorded for review. Passwords and message contents are never included.</p>
      {error ? <p className="state error">{error}</p> : null}
      {events.length === 0 ? <p className="state">No dashboard changes have been recorded yet.</p> : <div className="table-wrap"><table><thead><tr><th>When</th><th>Who</th><th>Action</th><th>Target</th><th>Result</th></tr></thead><tbody>
        {events.map((event) => <tr key={event.id}><td>{relativeTime(event.created_at)}</td><td>{event.actor_email}</td><td>{event.action}</td><td>{event.path}</td><td><span className={`tag ${event.status_code >= 400 ? "failed" : "dir"}`}>{event.status_code}</span></td></tr>)}
      </tbody></table></div>}
    </section>
  );
}

function CompanyPanel({
  company,
  onSaved,
}: {
  company: Company | null;
  onSaved: (company: Company) => Promise<void>;
}) {
  const [form, setForm] = useState({
    id: company?.id ?? "", name: company?.name ?? "", slug: company?.slug ?? "",
    industry: company?.industry ?? "general", phone_number: company?.phone_number ?? "",
    whatsapp_number: company?.whatsapp_number ?? "", whatsapp_phone_number_id: company?.whatsapp_phone_number_id ?? "",
    google_calendars: calendarText(company),
    appointment_location: company?.appointment_location ?? "",
    meeting_url: company?.meeting_url ?? "",
    timezone: company?.timezone ?? "Asia/Kolkata", languages: company?.languages.join(", ") ?? "en, hi",
    greeting: company?.greeting ?? "", instructions: company?.instructions ?? "",
    escalation_phone: company?.escalation_phone ?? "", escalation_email: company?.escalation_email ?? "",
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [phoneRoutes, setPhoneRoutes] = useState<PhoneRoute[]>([]);
  const [routeNumber, setRouteNumber] = useState("");
  const [routeBusy, setRouteBusy] = useState(false);
  const [routeError, setRouteError] = useState<string | null>(null);
  const [routeNotice, setRouteNotice] = useState<string | null>(null);
  const [templateId, setTemplateId] = useState("");
  const companyCalendars = calendarText(company);
  const companyLanguages = company?.languages.join(", ") ?? "en, hi";
  const settingsSaved = Boolean(company)
    && form.id === company?.id
    && form.name.trim() === company?.name
    && form.slug.trim() === company?.slug
    && form.industry === company?.industry
    && (form.phone_number.trim() || null) === company?.phone_number
    && (form.whatsapp_number.trim() || null) === company?.whatsapp_number
    && (form.whatsapp_phone_number_id.trim() || null) === company?.whatsapp_phone_number_id
    && form.google_calendars === companyCalendars
    && (form.appointment_location.trim() || null) === company?.appointment_location
    && (form.meeting_url.trim() || null) === company?.meeting_url
    && form.timezone.trim() === company?.timezone
    && form.languages.split(",").map((language) => language.trim()).filter(Boolean).join(",") === company?.languages.join(",")
    && (form.greeting || null) === company?.greeting
    && form.instructions === company?.instructions
    && (form.escalation_phone.trim() || null) === company?.escalation_phone
    && (form.escalation_email.trim() || null) === company?.escalation_email;
  useEffect(() => {
    setForm({
      id: company?.id ?? "", name: company?.name ?? "", slug: company?.slug ?? "",
      industry: company?.industry ?? "general", phone_number: company?.phone_number ?? "",
      whatsapp_number: company?.whatsapp_number ?? "", whatsapp_phone_number_id: company?.whatsapp_phone_number_id ?? "",
      google_calendars: companyCalendars,
      appointment_location: company?.appointment_location ?? "",
      meeting_url: company?.meeting_url ?? "",
      timezone: company?.timezone ?? "Asia/Kolkata", languages: companyLanguages,
      greeting: company?.greeting ?? "", instructions: company?.instructions ?? "",
      escalation_phone: company?.escalation_phone ?? "", escalation_email: company?.escalation_email ?? "",
    });
  }, [
    company?.id,
    company?.name,
    company?.slug,
    company?.industry,
    company?.phone_number,
    company?.whatsapp_number,
    company?.whatsapp_phone_number_id,
    company?.google_calendar_id,
    companyCalendars,
    company?.appointment_location,
    company?.meeting_url,
    company?.timezone,
    companyLanguages,
    company?.greeting,
    company?.instructions,
    company?.escalation_phone,
    company?.escalation_email,
  ]);
  useEffect(() => {
    let cancelled = false;
    if (!company?.id) {
      setPhoneRoutes([]);
      return;
    }
    void api.phoneRoutes(company.id)
      .then((rows) => !cancelled && setPhoneRoutes(rows))
      .catch((err: unknown) => {
        if (!cancelled) setRouteError(err instanceof Error ? err.message : "Could not load phone routes.");
      });
    return () => { cancelled = true; };
  }, [company?.id]);
  function update(key: keyof typeof form, value: string) {
    setForm((current) => ({ ...current, [key]: value }));
  }
  function addIndustryTemplate() {
    const template = INDUSTRY_TEMPLATES.find((item) => item.id === templateId);
    if (!template) return;
    setForm((current) => ({
      ...current,
      industry: template.id,
      instructions: current.instructions.includes(template.instructions)
        ? current.instructions
        : [current.instructions.trim(), template.instructions].filter(Boolean).join("\n\n"),
    }));
  }
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const googleCalendars = form.google_calendars
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean)
        .map((line) => {
          const parts = line.split("|");
          const hasName = parts.length > 1;
          const name = hasName ? parts.shift()?.trim() ?? "" : line;
          const calendarId = hasName ? parts.shift()?.trim() ?? "" : parts[0].trim();
          let working_days = [0, 1, 2, 3, 4];
          let start_time = "09:00";
          let end_time = "17:00";
          for (const option of parts) {
            const value = option.trim();
            if (value.startsWith("days=")) {
              const weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
              working_days = value.slice(5).split(",")
                .map((day) => weekdays.indexOf(day.trim().slice(0, 3).toLowerCase()))
                .filter((day) => day >= 0);
            } else if (value.startsWith("hours=")) {
              const match = value.slice(6).match(/^(\d{2}:\d{2})-(\d{2}:\d{2})$/);
              if (match) { start_time = match[1]; end_time = match[2]; }
            }
          }
          return { name: name || calendarId, calendar_id: calendarId, working_days, start_time, end_time };
        });
      const saved = await api.createCompany({
        ...form,
        id: form.id.trim(), name: form.name.trim(), slug: form.slug.trim(),
        languages: form.languages.split(",").map((language) => language.trim()).filter(Boolean),
        phone_number: form.phone_number || null,
        whatsapp_number: form.whatsapp_number || null,
        whatsapp_phone_number_id: form.whatsapp_phone_number_id || null,
        google_calendar_id: googleCalendars[0]?.calendar_id ?? null,
        google_calendars: googleCalendars,
        appointment_location: form.appointment_location || null,
        meeting_url: form.meeting_url || null,
        greeting: form.greeting || null,
        escalation_phone: form.escalation_phone || null,
        escalation_email: form.escalation_email || null,
      });
      await onSaved(saved);
    } catch (err) { setError(err instanceof Error ? err.message : "Could not save company."); }
    finally { setBusy(false); }
  }
  async function addPhoneRoute(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!company?.id) return;
    setRouteBusy(true);
    setRouteError(null);
    setRouteNotice(null);
    try {
      const route = await api.addPhoneRoute(company.id, routeNumber);
      setPhoneRoutes((current) => current.some((item) => item.id === route.id)
        ? current
        : [...current, route].sort((a, b) => a.phone_number.localeCompare(b.phone_number)));
      setRouteNumber("");
      setRouteNotice(`${route.phone_number} is routed to ${company.name}.`);
    } catch (err) {
      setRouteError(err instanceof Error ? err.message : "Could not configure this phone number.");
    } finally { setRouteBusy(false); }
  }
  async function removePhoneRoute(route: PhoneRoute) {
    if (!company?.id || !route.removable) return;
    if (!window.confirm(`Remove ${route.phone_number}? Inbound calls to this number will stop.`)) return;
    setRouteBusy(true);
    setRouteError(null);
    setRouteNotice(null);
    try {
      await api.removePhoneRoute(company.id, route.id);
      setPhoneRoutes((current) => current.filter((item) => item.id !== route.id));
      setRouteNotice(`${route.phone_number} was removed.`);
    } catch (err) {
      setRouteError(err instanceof Error ? err.message : "Could not remove this phone number.");
    } finally { setRouteBusy(false); }
  }
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Company details and phone setup</span><h2>{company ? `Configure ${company.name}` : "Create a company"}</h2></div></div>
      <p className="help-copy">Each company has its own greeting, instructions, languages, knowledge base, appointment slots, conversation history, and escalation contacts. Save company settings, then add inbound numbers below to route calls for this company.</p>
      <p className="integration-status"><strong>HubSpot CRM:</strong> {company?.crm_configured ? "Connected for this company." : "Not connected for this company."}</p>
      {error ? <p className="state error">{error}</p> : null}
      <form className="editor-form company-form" onSubmit={(event) => void save(event)}>
        <label>Company ID<input value={form.id} onChange={(event) => update("id", event.target.value)} required pattern="[a-zA-Z0-9_-]+" disabled={Boolean(company)} /></label>
        <label>Company name<input value={form.name} onChange={(event) => update("name", event.target.value)} required /></label>
        <label>Company web address<input value={form.slug} onChange={(event) => update("slug", event.target.value)} required /></label>
        <label>Industry<input value={form.industry} onChange={(event) => update("industry", event.target.value)} /></label>
        <div className="template-picker"><label>Industry starter<select value={templateId} onChange={(event) => setTemplateId(event.target.value)}><option value="">Choose a starter…</option>{INDUSTRY_TEMPLATES.map((template) => <option key={template.id} value={template.id}>{template.label}</option>)}</select></label><button className="quiet-button" type="button" disabled={!templateId} onClick={addIndustryTemplate}>Add starter rules</button><small>Starter rules are generic. Add the company's verified policies and approved procedures to its knowledge base.</small></div>
        <label>Business phone number<input type="tel" autoComplete="tel" value={form.phone_number} onChange={(event) => update("phone_number", event.target.value)} placeholder="+1 415 555 0199" /></label>
        <label>WhatsApp business number<input value={form.whatsapp_number} onChange={(event) => update("whatsapp_number", event.target.value)} /></label>
        <label>WhatsApp phone number ID<input value={form.whatsapp_phone_number_id} onChange={(event) => update("whatsapp_phone_number_id", event.target.value)} /></label>
        <p className="full-field help-copy">Auto-replies use your company’s verified information to answer questions, handle appointment bookings, and send customer follow-ups. An active WhatsApp Business connection is required.</p>
        <label className="full-field">Staff calendars<textarea value={form.google_calendars} onChange={(event) => update("google_calendars", event.target.value)} rows={5} placeholder={"Front desk | team@example.com | days=Mon,Tue,Wed,Thu,Fri | hours=09:00-17:00\nDr. Rao | primary calendar ID | days=Mon,Tue,Wed,Thu,Fri | hours=10:00-18:00"} /><small>Add one person per line: name | calendar name or ID | working days | hours. Times use the company’s timezone.</small></label>
        <label>Appointment address<input value={form.appointment_location} onChange={(event) => update("appointment_location", event.target.value)} placeholder="Office address or branch" /></label>
        <label>Meeting link<input type="url" value={form.meeting_url} onChange={(event) => update("meeting_url", event.target.value)} placeholder="https://meet.example.com/…" /></label>
        <label>Business timezone<input value={form.timezone} onChange={(event) => update("timezone", event.target.value)} placeholder="Asia/Kolkata" required /></label>
        <label>Languages<input value={form.languages} onChange={(event) => update("languages", event.target.value)} placeholder="en, hi, ta" /><small>Enter language codes separated by commas, such as en for English or hi for Hindi.</small></label>
        <label>Greeting<input value={form.greeting} onChange={(event) => update("greeting", event.target.value)} /></label>
        <label>Escalation phone<input value={form.escalation_phone} onChange={(event) => update("escalation_phone", event.target.value)} /></label>
        <label>Email for booking and status updates<input type="email" value={form.escalation_email} onChange={(event) => update("escalation_email", event.target.value)} /></label>
        <p className="full-field help-copy">Appointment bookings, order payment updates, and escalations are emailed here when email notifications are available.</p>
        <label className="full-field">Agent instructions<textarea value={form.instructions} onChange={(event) => update("instructions", event.target.value)} rows={5} placeholder="Policies, tone, services, things the agent must always or never do…" /></label>
        <div className="full-field form-actions"><button className="primary-button" disabled={busy}>{busy ? "Saving…" : "Save company settings"}</button><span>Use the knowledge base tab for verified facts the agent should cite.</span></div>
      </form>
      {company ? <AgentTestPanel companyId={company.id} disabled={busy || !settingsSaved} /> : null}
      {company ? <section className="phone-route-panel">
        <div className="section-heading"><div><span className="eyebrow">LiveKit inbound calling</span><h3>Phone numbers</h3></div><span className="count-badge">{phoneRoutes.length} configured</span></div>
        <div className="phone-setup-guide">
          <h4>Connect your phone number (about 2 minutes)</h4>
          <ol>
            <li><strong>Buy a number:</strong> Sign in to your <strong>Twilio</strong> (or Telnyx) account and buy a local phone number, such as <code>+1</code> for the US or <code>+44</code> for the UK.</li>
            <li><strong>Connect it to LiveKit:</strong> In Twilio, open <strong>Elastic SIP Trunks</strong> and create a trunk. Paste your LiveKit SIP address into the Origination URI field. Find it in LiveKit Project Settings; it looks like <code>sip:your-project.sip.livekit.cloud</code>. Then assign your new phone number to the trunk.</li>
            <li><strong>Add your number here:</strong> Enter the full phone number, including its country code (for example, <code>+14155550199</code>), then click <strong>Add Route</strong>. Numbers from other countries are supported too.</li>
          </ol>
        </div>
        {routeError ? <p className="state error">{routeError}</p> : null}
        {routeNotice ? <p className="auth-info">{routeNotice}</p> : null}
        <form className="phone-route-form" onSubmit={(event) => void addPhoneRoute(event)}>
          <label>Phone number with country code<input type="tel" autoComplete="tel" inputMode="tel" value={routeNumber} onChange={(event) => setRouteNumber(event.target.value)} placeholder="+1 415 555 0199" required /></label>
          <button className="primary-button" disabled={routeBusy || !routeNumber.trim()}>{routeBusy ? "Configuring…" : "Add Route"}</button>
        </form>
        {phoneRoutes.length ? <div className="phone-route-list">{phoneRoutes.map((route) => <div className="phone-route-row" key={route.id}><span><strong>{route.phone_number}</strong><small>{route.removable ? "Managed from this dashboard" : "Existing LiveKit route"}</small></span>{route.removable ? <button className="quiet-button" type="button" disabled={routeBusy} onClick={() => void removePhoneRoute(route)}>Remove</button> : null}</div>)}</div> : <p className="state">No inbound phone numbers configured for this workspace.</p>}
      </section> : <p className="help-copy">Save this company before adding its inbound phone number.</p>}
    </section>
  );
}

function formatTestTime(iso: string, timezone?: string | null): string {
  return new Date(iso).toLocaleString([], {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    ...(timezone ? { timeZone: timezone } : {}),
  });
}

function formatTestDuration(seconds: number): string {
  const safe = Math.max(0, seconds);
  return `${Math.floor(safe / 60)}:${String(safe % 60).padStart(2, "0")}`;
}

function AgentTestPanel({ companyId, disabled }: { companyId: string; disabled: boolean }) {
  const [snapshot, setSnapshot] = useState<AgentTestSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [connected, setConnected] = useState(false);
  const roomRef = useRef<Room | null>(null);
  const audioHost = useRef<HTMLDivElement>(null);

  const refresh = useCallback(async () => {
    try {
      const latest = await api.agentTest(companyId);
      setSnapshot(latest);
      setError(null);
      return latest;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load test-call status.");
      return null;
    }
  }, [companyId]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), snapshot?.active ? 1000 : POLL_MS);
    return () => window.clearInterval(timer);
  }, [refresh, snapshot?.active]);

  useEffect(() => {
    if (snapshot?.active || !roomRef.current) return;
    const room = roomRef.current;
    roomRef.current = null;
    setConnected(false);
    void room.disconnect().catch(() => undefined);
  }, [snapshot?.active]);

  useEffect(() => () => {
    const room = roomRef.current;
    roomRef.current = null;
    if (room) void room.disconnect().catch(() => undefined);
  }, [companyId]);

  async function startCall() {
    setBusy(true);
    setError(null);
    let room: Room | null = null;
    let reserved = false;
    try {
      const credentials = await api.startAgentTest(companyId);
      reserved = true;
      const { createLocalAudioTrack, Room: LiveKitRoom, RoomEvent, Track } = await import("livekit-client");
      room = new LiveKitRoom();
      room.on(RoomEvent.TrackSubscribed, (track) => {
        if (track.kind !== Track.Kind.Audio) return;
        const element = track.attach();
        element.autoplay = true;
        audioHost.current?.appendChild(element);
      });
      room.on(RoomEvent.TrackUnsubscribed, (track) => {
        for (const element of track.detach()) element.remove();
      });
      room.on(RoomEvent.Disconnected, () => {
        if (roomRef.current === room) roomRef.current = null;
        audioHost.current?.replaceChildren();
        setConnected(false);
      });
      roomRef.current = room;
      await room.connect(credentials.livekit_url, credentials.token);
      const microphone = await createLocalAudioTrack({
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      });
      await room.localParticipant.publishTrack(microphone);
      await room.startAudio().catch(() => undefined);
      setConnected(true);
      await refresh();
    } catch (err) {
      if (roomRef.current === room) roomRef.current = null;
      if (room) await room.disconnect().catch(() => undefined);
      if (reserved) await api.stopAgentTest(companyId).catch(() => undefined);
      setConnected(false);
      setError(err instanceof Error ? err.message : "Could not connect your microphone to the agent.");
      await refresh();
    } finally {
      setBusy(false);
    }
  }

  async function stopCall() {
    setBusy(true);
    setError(null);
    try {
      await api.stopAgentTest(companyId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not stop the test call.");
    } finally {
      const room = roomRef.current;
      roomRef.current = null;
      if (room) await room.disconnect().catch(() => undefined);
      setConnected(false);
      await refresh();
      setBusy(false);
    }
  }

  const session = snapshot?.session;
  const usedPercent = snapshot
    ? Math.min(100, Math.round((snapshot.used_seconds / snapshot.limit_seconds) * 100))
    : 0;
  const actionEvents = (session?.events ?? []).filter((event) =>
    event.kind === "tool_result" && ["order_placed", "purchase_interest"].includes(event.name ?? ""),
  );

  return (
    <section className="agent-test-panel" aria-labelledby="agent-test-title">
      <div className="agent-test-heading">
        <div>
          <span className="eyebrow">Browser microphone · isolated test data</span>
          <h3 id="agent-test-title">Test Your Agent</h3>
        </div>
        <span className={`tag ${connected ? "is-live" : "dir"}`}>{connected ? "Live call" : session?.status ?? "Ready"}</span>
      </div>
      <p className="help-copy">Talk to the agent with your browser mic. Test bookings, orders, and tickets appear below; they stay in a private test copy and do not change live records or send customer messages. Each started call uses at least 15 seconds of the shared five-minute allowance.</p>
      <div className="agent-test-controls">
        <button
          className={snapshot?.active ? "quiet-button" : "primary-button"}
          type="button"
          disabled={busy || (snapshot?.active ? false : disabled || !snapshot || snapshot.remaining_seconds <= 0)}
          onClick={() => void (snapshot?.active ? stopCall() : startCall())}
        >
          {busy ? "Connecting…" : snapshot?.active ? "End Test Call" : "Start Test Call"}
        </button>
        <span className="test-time-remaining">
          {snapshot?.active
            ? `${formatTestDuration(session?.remaining_seconds ?? snapshot.remaining_seconds)} remaining`
            : `${formatTestDuration(snapshot?.remaining_seconds ?? 300)} free`}
        </span>
        <span className="test-mic-status">{connected ? "Microphone connected" : "Microphone starts when you begin"}</span>
      </div>
      {disabled && snapshot?.remaining_seconds !== 0 ? <p className="field-hint">Save company settings before starting the test call.</p> : null}
      {error ? <p className="state error">{error}</p> : null}
      <div className="test-quota" aria-label={`${snapshot?.used_seconds ?? 0} seconds used of ${snapshot?.limit_seconds ?? 300}`}>
        <div className="test-quota-track"><span style={{ width: `${usedPercent}%` }} /></div>
        <small>{formatTestDuration(snapshot?.used_seconds ?? 0)} used of 5:00 total · {formatTestDuration(snapshot?.remaining_seconds ?? 300)} left</small>
      </div>
      <div className="test-preview-grid">
        <div className="test-preview-column">
          <h4>Saved actions</h4>
          {session?.appointments.map((appointment) => (
            <div className="test-action" key={`appointment-${appointment.id}`}>
              <span className="tag outcome">Appointment</span>
              <span>{formatTestTime(appointment.starts_at, appointment.timezone)}{appointment.calendar_name ? ` · ${appointment.calendar_name}` : ""}</span>
              <small>{appointment.status} · test copy</small>
            </div>
          ))}
          {session?.escalations.map((escalation) => (
            <div className="test-action" key={`escalation-${escalation.id}`}>
              <span className={`tag ${escalation.urgent ? "failed" : "dir"}`}>{escalation.urgent ? "Urgent ticket" : "Ticket"}</span>
              <span>{escalation.reason}</span>
              <small>{escalation.status} · test copy</small>
            </div>
          ))}
          {actionEvents.map((event) => (
            <div className="test-action" key={`event-${event.id}`}>
              <span className="tag outcome">{event.name === "order_placed" ? "Test order" : "Purchase interest"}</span>
              <span>{String(event.payload.product ?? event.payload.sku ?? event.payload.order_ref ?? "Action saved")}</span>
              <small>{String(event.payload.order_ref ?? "Saved to test copy")}</small>
            </div>
          ))}
          {!session || (session.appointments.length + session.escalations.length + actionEvents.length === 0)
            ? <p className="state">Actions the agent takes will appear here.</p>
            : null}
        </div>
        <div className="test-preview-column">
          <h4>Live thread</h4>
          {session?.events.length ? (
            <div className="test-thread">
              {session.events.slice(-25).map((event) => <Turn event={event} key={event.id} />)}
            </div>
          ) : <p className="state">Your conversation will appear here while you talk.</p>}
        </div>
      </div>
      <div className="test-audio-host" ref={audioHost} aria-hidden="true" />
    </section>
  );
}

function TeamPanel({
  companyId,
  role: currentRole,
  currentUserId,
}: {
  companyId: string;
  role: DashboardUser["role"];
  currentUserId: number;
}) {
  const [users, setUsers] = useState<DashboardUser[]>([]);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<"manager" | "support" | "auditor">("support");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const refresh = useCallback(async () => setUsers(await api.users(companyId)), [companyId]);
  useEffect(() => {
    let cancelled = false;
    void api.users(companyId).then((rows) => { if (!cancelled) setUsers(rows); })
      .catch((err: unknown) => { if (!cancelled) setError(err instanceof Error ? err.message : "Could not load team access."); });
    return () => { cancelled = true; };
  }, [companyId]);
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.createUser(companyId, email, password, role);
      setEmail("");
      setPassword("");
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not create account."); }
    finally { setBusy(false); }
  }
  async function toggle(user: DashboardUser) {
    try {
      await api.setUserActive(companyId, user.id, !user.active);
      await refresh();
    } catch (err) { setError(err instanceof Error ? err.message : "Could not update account."); }
  }
  return (
    <section className="workspace-panel">
      <div className="section-heading"><div><span className="eyebrow">Company access</span><h2>Team members</h2></div><span className="count-badge">{users.filter((member) => member.active).length} active</span></div>
      <p className="help-copy">Managers configure company information and assign access. Support staff can take over WhatsApp conversations and update escalations. Auditors can review records without making changes.</p>
      {error ? <p className="state error">{error}</p> : null}
      <form className="editor-form team-form" onSubmit={(event) => void create(event)}>
        <label>Email<input type="email" value={email} onChange={(event) => setEmail(event.target.value)} required /></label>
        <label>Initial password<input type="password" autoComplete="new-password" value={password} onChange={(event) => setPassword(event.target.value)} minLength={12} required /></label>
        <label>Role<select value={role} onChange={(event) => setRole(event.target.value as typeof role)}><option value="support">Support</option><option value="auditor">Auditor</option>{currentRole === "owner" ? <option value="manager">Manager</option> : null}</select></label>
        <button className="primary-button" disabled={busy}>{busy ? "Creating…" : "Add team member"}</button>
      </form>
      {users.length === 0 ? <p className="state">No team accounts for this company yet.</p> : <div className="table-wrap"><table><thead><tr><th>Email</th><th>Role</th><th>Created</th><th>Status</th><th /></tr></thead><tbody>
        {users.map((member) => <tr key={member.id}><td>{member.email}{member.id === currentUserId ? " (you)" : ""}</td><td>{member.role}</td><td>{member.created_at ? relativeTime(member.created_at) : "—"}</td><td>{member.active ? "Active" : "Disabled"}</td><td><button className="quiet-button" type="button" disabled={member.id === currentUserId || (currentRole === "manager" && member.role === "manager")} onClick={() => void toggle(member)}>{member.active ? "Disable" : "Enable"}</button></td></tr>)}
      </tbody></table></div>}
    </section>
  );
}

function Turn({ event }: { event: CallEvent }) {
  const time = clockTime(event.created_at);

  if (event.kind === "user_speech" || event.kind === "agent_speech") {
    const isUser = event.kind === "user_speech";
    return (
      <div className={`turn speech ${isUser ? "user" : "agent"}`}>
        <div className="gutter">{time}</div>
        <div className="body">
          <div className="speaker">{isUser ? "Caller" : "Agent"}</div>
          <div className="said">{String(event.payload.text ?? "")}</div>
        </div>
      </div>
    );
  }

  const isError =
    event.kind === "error" || event.payload.outcome === "user_error";
  const args = formatArgs(event.payload);
  const latency = event.latency_ms;

  return (
    <div className={`turn machine ${isError ? "is-error" : ""}`}>
      <div className="gutter">{time}</div>
      <div className="body">
        <span className="tool-name">
          {event.kind === "tool_call" ? "→" : isError ? "✕" : "←"} {event.name ?? event.kind}
        </span>
        {args ? <span className="args">{args}</span> : null}
        {isError && event.payload.reason ? (
          <span className="args">{String(event.payload.reason)}</span>
        ) : null}
        {latency != null ? (
          <span className={`latency ${latency > 1000 ? "slow" : ""}`}>
            <span className="bar" style={{ width: barWidth(latency) }} />
            {latency}ms
          </span>
        ) : null}
      </div>
    </div>
  );
}

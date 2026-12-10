import type {
  Appointment,
  AppointmentSlot,
  AgentTestCredentials,
  AgentTestSnapshot,
  Call,
  CallEvent,
  Company,
  Conversation,
  ConversationMessage,
  DashboardUser,
  ErrorRow,
  Escalation,
  HumanAgent,
  KnowledgeDocument,
  Notification,
  Order,
  Product,
  Stats,
  UnansweredQuestion,
} from "./types";

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/+$/, "");

function apiUrl(path: string): string {
  return `${API_BASE_URL}${path}`;
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

function includesInternalSetupDetails(message: string): boolean {
  return /\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b/.test(message);
}

function displayErrorMessage(detail: string | undefined): string {
  if (!detail) return "Something went wrong. Please try again.";
  return includesInternalSetupDetails(detail)
    ? "This feature isn’t available right now. Please contact your workspace administrator."
    : detail;
}

async function get<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(apiUrl(path), { credentials: "include" });
  } catch {
    throw new ApiError("We couldn’t connect just now. Please try again in a moment.", 0);
  }
  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new ApiError(displayErrorMessage(payload?.detail), response.status);
  }
  return (await response.json()) as T;
}

async function mutate<T>(path: string, method: "POST" | "DELETE", body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(apiUrl(path), {
      method,
      credentials: "include",
      headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError("We couldn’t connect just now. Please try again in a moment.", 0);
  }
  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new ApiError(displayErrorMessage(payload?.detail), response.status);
  }
  return (await response.json()) as T;
}

function tenant(companyId: string): string {
  return `company_id=${encodeURIComponent(companyId)}`;
}

export const api = {
  me: () => get<DashboardUser | null>("/api/auth/me"),
  login: (email: string, password: string) =>
    mutate<{ user: DashboardUser }>("/api/auth/login", "POST", { email, password }),
  requestSignupOtp: async (email: string) => {
    const result = await mutate<{ status: string; message: string }>(
      "/api/auth/signup/otp",
      "POST",
      { email },
    );
    return {
      ...result,
      message: includesInternalSetupDetails(result.message)
        ? "We couldn’t send a verification code right now. Please try again later."
        : result.message,
    };
  },
  signup: (email: string, code: string, password: string, workspaceName: string) =>
    mutate<{ user: DashboardUser }>("/api/auth/signup", "POST", {
      email,
      code,
      password,
      workspace_name: workspaceName,
    }),
  logout: () => mutate<{ status: string }>("/api/auth/logout", "POST"),
  changePassword: (currentPassword: string, newPassword: string) =>
    mutate<{ status: string }>("/api/auth/password", "POST", {
      current_password: currentPassword,
      new_password: newPassword,
    }),
  users: (companyId: string) => get<DashboardUser[]>(`/api/auth/users?${tenant(companyId)}`),
  createUser: (companyId: string, email: string, password: string, role: string) =>
    mutate<DashboardUser>(`/api/auth/users?${tenant(companyId)}`, "POST", { company_id: companyId, email, password, role }),
  setUserActive: (companyId: string, userId: number, active: boolean) =>
    mutate<{ active: boolean }>(`/api/auth/users/${userId}/active?${tenant(companyId)}`, "POST", { active }),
  stats: (companyId: string) => get<Stats>(`/api/stats?${tenant(companyId)}`),
  calls: (companyId: string) => get<Call[]>(`/api/calls?limit=100&${tenant(companyId)}`),
  call: (id: string, companyId: string) =>
    get<Call>(`/api/calls/${encodeURIComponent(id)}?${tenant(companyId)}`),
  events: (id: string, companyId: string) =>
    get<CallEvent[]>(`/api/calls/${encodeURIComponent(id)}/events?${tenant(companyId)}`),
  errors: (companyId: string) => get<ErrorRow[]>(`/api/errors?${tenant(companyId)}`),
  companies: () => get<Company[]>("/api/companies"),
  createCompany: (company: Partial<Company> & Pick<Company, "id" | "name" | "slug">) =>
    mutate<Company>("/api/companies", "POST", company),
  documents: (companyId: string) =>
    get<KnowledgeDocument[]>(`/api/companies/${encodeURIComponent(companyId)}/documents`),
  createDocument: (companyId: string, document: Pick<KnowledgeDocument, "title" | "body">) =>
    mutate<{ status: string }>(`/api/companies/${encodeURIComponent(companyId)}/documents`, "POST", document),
  deleteDocument: (companyId: string, documentId: number) =>
    mutate<{ deleted: boolean }>(`/api/companies/${encodeURIComponent(companyId)}/documents/${documentId}`, "DELETE"),
  phoneRoutes: (companyId: string) =>
    get<import("./types").PhoneRoute[]>(`/api/companies/${encodeURIComponent(companyId)}/phone-routes`),
  addPhoneRoute: (companyId: string, phoneNumber: string) =>
    mutate<import("./types").PhoneRoute>(`/api/companies/${encodeURIComponent(companyId)}/phone-routes`, "POST", { phone_number: phoneNumber }),
  removePhoneRoute: (companyId: string, routeId: number) =>
    mutate<{ removed: boolean }>(`/api/companies/${encodeURIComponent(companyId)}/phone-routes/${routeId}`, "DELETE"),
  agentTest: (companyId: string) =>
    get<AgentTestSnapshot>(`/api/companies/${encodeURIComponent(companyId)}/agent-test`),
  startAgentTest: (companyId: string) =>
    mutate<AgentTestCredentials>(`/api/companies/${encodeURIComponent(companyId)}/agent-test/start`, "POST"),
  stopAgentTest: (companyId: string) =>
    mutate<{ stopped: boolean }>(`/api/companies/${encodeURIComponent(companyId)}/agent-test/stop`, "POST"),
  products: (companyId: string) =>
    get<Product[]>(`/api/companies/${encodeURIComponent(companyId)}/products`),
  saveProduct: (companyId: string, product: Product) =>
    mutate<Product>(`/api/companies/${encodeURIComponent(companyId)}/products`, "POST", product),
  deleteProduct: (companyId: string, sku: string) =>
    mutate<{ deleted: boolean }>(`/api/companies/${encodeURIComponent(companyId)}/products/${encodeURIComponent(sku)}`, "DELETE"),
  orders: (companyId: string) =>
    get<Order[]>(`/api/companies/${encodeURIComponent(companyId)}/orders`),
  updateOrderPayment: (companyId: string, orderRef: string, paymentStatus: Order["payment_status"], invoiceUrl: string) =>
    mutate<Order>(
      `/api/companies/${encodeURIComponent(companyId)}/orders/${encodeURIComponent(orderRef)}/payment`,
      "POST",
      { payment_status: paymentStatus, invoice_url: invoiceUrl || null },
    ),
  updateOrderStatus: (companyId: string, orderRef: string, status: Order["status"]) =>
    mutate<Order>(
      `/api/companies/${encodeURIComponent(companyId)}/orders/${encodeURIComponent(orderRef)}/status`,
      "POST",
      { status },
    ),
  appointments: (companyId: string) =>
    get<Appointment[]>(`/api/appointments?${tenant(companyId)}`),
  appointmentSlots: (companyId: string) =>
    get<AppointmentSlot[]>(`/api/appointments/slots?${tenant(companyId)}`),
  cancelAppointment: (companyId: string, appointmentId: number) =>
    mutate<{ cancelled: boolean }>(`/api/appointments/${appointmentId}/cancel?${tenant(companyId)}`, "POST"),
  markNoShow: (companyId: string, appointmentId: number) =>
    mutate<{ no_show: boolean }>(`/api/appointments/${appointmentId}/no-show?${tenant(companyId)}`, "POST"),
  rescheduleAppointment: (companyId: string, appointmentId: number, startsAt: string, calendarId?: string | null, calendarName?: string | null) =>
    mutate<{ appointment_id: number; starts_at: string; calendar_name: string | null }>(`/api/appointments/${appointmentId}/reschedule?${tenant(companyId)}`, "POST", { starts_at: startsAt, calendar_id: calendarId, calendar_name: calendarName }),
  conversations: (companyId: string) =>
    get<Conversation[]>(`/api/conversations?${tenant(companyId)}`),
  messages: (companyId: string, conversationId: string) =>
    get<ConversationMessage[]>(`/api/conversations/${encodeURIComponent(conversationId)}/messages?${tenant(companyId)}`),
  takeover: (companyId: string, conversationId: string, enabled: boolean) =>
    mutate<{ human_takeover: boolean }>(`/api/conversations/${encodeURIComponent(conversationId)}/takeover?${tenant(companyId)}`, "POST", { enabled }),
  reply: (companyId: string, conversationId: string, body: string) =>
    mutate<{ status: string; conversation_id: string }>(`/api/conversations/${encodeURIComponent(conversationId)}/messages?${tenant(companyId)}`, "POST", { body }),
  escalations: (companyId: string) =>
    get<Escalation[]>(`/api/escalations?${tenant(companyId)}`),
  setEscalationStatus: (companyId: string, escalationId: number, status: string) =>
    mutate<{ status: string }>(`/api/escalations/${escalationId}/status?${tenant(companyId)}`, "POST", { status }),
  notifications: (companyId: string) =>
    get<Notification[]>(`/api/notifications?${tenant(companyId)}`),
  audit: (companyId: string) =>
    get<import("./types").AuditEvent[]>(`/api/audit?${tenant(companyId)}`),
  retryNotification: (companyId: string, notificationId: number) =>
    mutate<{ status: string }>(`/api/notifications/${notificationId}/retry?${tenant(companyId)}`, "POST"),
  humanAgents: (companyId: string) =>
    get<HumanAgent[]>(`/api/human-agents?${tenant(companyId)}`),
  addHumanAgent: (companyId: string, name: string, phone: string, email: string) =>
    mutate<HumanAgent>(`/api/human-agents?${tenant(companyId)}`, "POST", { name, phone, email }),
  setHumanAgentAvailability: (companyId: string, agentId: number, availability: HumanAgent["availability"]) =>
    mutate<HumanAgent>(`/api/human-agents/${agentId}/availability?${tenant(companyId)}`, "POST", { availability }),
  removeHumanAgent: (companyId: string, agentId: number) =>
    mutate<{ deleted: boolean }>(`/api/human-agents/${agentId}?${tenant(companyId)}`, "DELETE"),
  unansweredQuestions: (companyId: string) =>
    get<UnansweredQuestion[]>(`/api/unanswered-questions?${tenant(companyId)}`),
  resolveUnansweredQuestion: (companyId: string, questionId: number) =>
    mutate<{ resolved: boolean }>(`/api/unanswered-questions/${questionId}/resolve?${tenant(companyId)}`, "POST"),
  customerFeedback: (companyId: string) =>
    get<import("./types").CustomerFeedback[]>(`/api/customer-feedback?${tenant(companyId)}`),
};

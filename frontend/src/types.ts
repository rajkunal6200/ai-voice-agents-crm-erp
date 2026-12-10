export type CallStatus = "in_progress" | "completed" | "failed";

export interface Call {
  call_id: string;
  direction: "inbound" | "outbound";
  from_number: string | null;
  to_number: string | null;
  hubspot_contact_id: string | null;

  caller_name: string | null;
  status: CallStatus;
  summary: string | null;
  started_at: string;
  ended_at: string | null;

  outcomes: Outcome[];


  crm_phone: string | null;
  crm_name: string | null;
}

export interface Outcome {
  kind: "order_placed" | "purchase_interest" | "appointment_booked";
  order_ref?: string;
  sku?: string;
  quantity?: number;
  deal_id?: string | null;
  amount_cents?: number;
  [key: string]: unknown;
}

export type EventKind =
  | "user_speech"
  | "agent_speech"
  | "tool_call"
  | "tool_result"
  | "error";

export interface CallEvent {
  id: number;
  kind: EventKind;
  name: string | null;
  payload: Record<string, unknown>;
  latency_ms: number | null;
  created_at: string;
}

export interface AgentTestAppointment {
  id: number;
  starts_at: string;
  duration_minutes: number;
  calendar_name: string | null;
  timezone: string | null;
  status: string;
}

export interface AgentTestEscalation {
  id: number;
  reason: string;
  urgent: boolean;
  status: string;
  created_at: string;
}

export interface AgentTestSession {
  id: string;
  room_name: string;
  status: "starting" | "active" | "completed" | "expired" | "failed";
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  remaining_seconds: number;
  events: CallEvent[];
  appointments: AgentTestAppointment[];
  escalations: AgentTestEscalation[];
}

export interface AgentTestSnapshot {
  limit_seconds: number;
  used_seconds: number;
  remaining_seconds: number;
  active: boolean;
  session: AgentTestSession | null;
}

export interface AgentTestCredentials {
  session_id: string;
  room_name: string;
  token: string;
  livekit_url: string;
  remaining_seconds: number;
}

export interface Stats {
  total_calls: number;
  active_calls: number;
  failed_calls: number;
  calls_24h: number;
  calls_30d: number;
  errors_24h: number;
  bookings_30d: number;
  upcoming_appointments: number;
  no_shows_30d: number;
  orders_30d: number;
  sales_cents_30d: number;
  open_escalations: number;
  unresolved_conversations: number;
  unanswered_questions_open: number;
  feedback_30d: number;
  average_satisfaction_30d: number;

  avg_turn_latency_ms: number;
  p95_turn_latency_ms: number;


  avg_tool_latency_ms: number;
  p95_tool_latency_ms: number;
}

export interface ErrorRow {
  id: number;
  call_id: string;
  name: string | null;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface AuditEvent {
  id: number;
  company_id: string | null;
  actor_email: string;
  action: string;
  http_method: string;
  path: string;
  status_code: number;
  created_at: string;
}

export interface Company {
  id: string;
  name: string;
  slug: string;
  industry: string;
  phone_number: string | null;
  whatsapp_number: string | null;
  whatsapp_phone_number_id: string | null;
  google_calendar_id: string | null;
  google_calendars: GoogleCalendarOption[];
  appointment_location: string | null;
  meeting_url: string | null;
  crm_configured?: boolean;
  timezone: string;
  languages: string[];
  greeting: string | null;
  instructions: string;
  escalation_phone: string | null;
  escalation_email: string | null;
  active: boolean;
}

export interface PhoneRoute {
  id: number;
  company_id: string;
  phone_number: string;
  created_at: string;
  removable: boolean;
}

export interface GoogleCalendarOption {
  name: string;
  calendar_id: string;
  working_days?: number[];
  start_time?: string;
  end_time?: string;
}

export interface Product {
  sku: string;
  name: string;
  price_cents: number;
  stock_qty: number;
}

export interface Order {
  order_ref: string;
  status: "processing" | "shipped" | "delivered" | "cancelled";
  total_cents: number;
  tracking_ref: string | null;
  eta: string | null;
  payment_status: "unpaid" | "pending" | "paid" | "refunded";
  invoice_url: string | null;
}

export interface DashboardUser {
  id: number;
  email: string;
  role: "owner" | "manager" | "support" | "auditor";
  company_id: string | null;
  active?: boolean;
  created_at?: string;
}

export interface HumanAgent {
  id: number;
  company_id: string;
  name: string;
  phone: string;
  email: string | null;
  availability: "available" | "busy" | "offline";
  updated_at: string;
}

export interface UnansweredQuestion {
  id: number;
  call_id: string | null;
  conversation_id: string | null;
  source: "phone" | "whatsapp";
  question: string;
  status: "open" | "resolved";
  created_at: string;
  resolved_at: string | null;
}

export interface CustomerFeedback {
  id: number;
  call_id: string;
  rating: number;
  comment: string | null;
  created_at: string;
  caller_name: string | null;
  from_number: string | null;
}

export interface KnowledgeDocument {
  id: number;
  title: string;
  body: string;
  indexed_at: string;
}

export interface Appointment {
  id: number;
  call_id: string | null;
  starts_at: string;
  duration_minutes: number;
  notes: string | null;
  customer_name: string | null;
  customer_phone: string | null;
  customer_email: string | null;
  timezone: string | null;
  calendar_name: string | null;
  status: string;
  created_at: string;
}

export interface AppointmentSlot {
  slot_id: number;
  when: string;
  starts_at: string;
  calendar_id: string | null;
  calendar_name: string | null;
}

export interface Conversation {
  id: string;
  channel: "phone" | "whatsapp" | "web" | "multichannel";
  customer_name: string | null;
  customer_phone: string | null;
  customer_email: string | null;
  language: string;
  status: string;
  human_takeover: boolean;
  summary: string | null;
  started_at: string;
  updated_at: string;
  last_message: string | null;
}

export interface ConversationMessage {
  id: number;
  direction: "inbound" | "outbound";
  sender: string;
  body: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface Escalation {
  id: number;
  call_id: string | null;
  conversation_id: string | null;
  caller_name: string | null;
  caller_phone: string | null;
  reason: string;
  urgent: boolean;
  status: string;
  created_at: string;
  resolved_at: string | null;
}

export interface Notification {
  id: number;
  appointment_id: number | null;
  channel: "email" | "sms" | "whatsapp";
  recipient: string;
  subject: string | null;
  body: string;
  status: "queued" | "sending" | "sent" | "failed";
  error: string | null;
  created_at: string;
  sent_at: string | null;
}

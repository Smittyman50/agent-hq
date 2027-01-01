import { HttpClient } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import { Observable } from 'rxjs';

export interface AgentDeletePlan {
  can_delete: boolean; reason: string | null;
  conversations: number; messages: number; schedules: number; subscriptions: number; budgets?: number;
  memories: number; skills: number; test_cases: number; goals_unassigned: number; subagents: number;
}

export interface AgentDef {
  id?: string;
  name: string;
  description: string;
  pronouns?: string;       // how teammates refer to this agent, e.g. he/him
  instructions: string;
  provider_id: string | null;
  model: string;
  vision_provider_id: string | null;
  vision_model: string;
  vision_same_model?: boolean; // its own model is the vision model too (the two above are unused)
  vision_coords: 'relative_1000' | 'pixels';
  vision_zoom: boolean;
  sees_images?: boolean;   // image attachments go to its own (multimodal) model
  fallback_provider_id: string | null;
  fallback_model: string;
  thinking?: ThinkingLevel; // how much the model reasons; '' = the model's default
  plan_thinking?: ThinkingLevel | null; // how hard it reasons when planning next actions; null = high
  pool: string;
  tool_server_ids: string[];
  delegates: string[];
  desktop_url: string | null;
  is_default: boolean;
  enabled: boolean;
  memory_enabled: boolean;
  avatar_version?: number;
  avatar_animated?: boolean;
  subagent_mode: SubagentMode;
  subagent_limits: SubagentLimits;
  learning_mode: LearningMode;
  use_profile?: boolean;
  context_window?: number | null;
  max_output_tokens?: number | null;  // most tokens one response of its main model may generate, thinking included
  request_timeout_s?: number | null;  // deadline in seconds for one request to its main model
  request_timeout_auto?: boolean;     // deadline from the model's measured speed (request_timeout_s: starting value)
  can_alert?: boolean;               // offer send_alert: ping you on your notification channels
  scripts_with_tools?: boolean;       // offer run_with_tools: a workbench script that calls its other tools
  max_requests?: number | null;       // most model requests one run may make (blank = 50)
  fresh_start?: number | null;        // requests of only looking before it takes stock and starts fresh (blank = 40, 0 = never)
  goal_wip?: number;       // standing goals it works on at once; 0 = it takes no goals
  goal_team_size?: number; // parallel next actions per goal: itself + its agents and sub-agents (needs delegates or sub-agents)
  next_actions?: NextActionsMode;  // break big requests into steps worked one at a time
  from_plan?: FromPlanMode;        // a task from inside another agent's plan: decide, or always one run
  launch_check?: LaunchCheckMode;  // start the programs it sends from its workbench first
  voice?: string;          // read aloud in this voice; '' = the default (Settings → Voice)
  voice_model?: string;    // the speech server's model that speaks it; '' = the voice's own
  talk_provider_id: string | null;  // answers in voice mode; '' = its own model
  talk_model: string;
  read_aloud?: boolean;    // how voice behaves in its chats, unless one says otherwise (chat-voice.ts)
  read_brief?: boolean;
  send_speech?: boolean;
  talk_updates?: boolean;
  is_subagent?: boolean;
}

export type LearningMode = 'off' | 'propose' | 'auto';
export type NextActionsMode = 'auto' | 'always' | 'off';
export type FromPlanMode = 'decide' | 'one_run';
export type LaunchCheckMode = 'off' | 'flag' | 'block';
/** One step of a request's next actions (app/nextactions.py). */
export interface PlanStep {
  n: number; title: string; details: string;
  status: 'pending' | 'running' | 'done' | 'partial' | 'failed' | 'skipped' | 'stopped' | 'replaced';
  summary: string; started_at: string | null; finished_at: string | null;
}
/** A request broken into next actions, kept in Valkey while the job runs and a day after. */
export interface Plan {
  job_id: string; thread_id: string; agent_id: string; agent: string; parent_job_id: string | null;
  depth: number; kind: 'turn' | 'task'; brief: string;
  /** interrupted: its worker restarted mid-step; it carries on when a worker picks the job up again. */
  status: 'working' | 'writing' | 'interrupted' | 'done' | 'partial' | 'failed' | 'stopped';
  revisions: number; resumed?: number;
  /** How many times a message you sent meanwhile replaced the remaining steps. */
  redirected?: number;
  stopped_because: string; created_at: string; updated_at: string; steps: PlanStep[];
}
export interface SkillStats { uses: number; done: number; partial: number; failed: number; pending: number;
  up?: number; down?: number; last_used_at: string | null; }
export interface SkillVersion { id: string; version: number; title: string; when_to_use: string; body: string;
  tools: string[]; script: string | null; files?: string[]; created_by: string; note: string; created_at: string; }
export interface SkillFile { path: string; bytes: number; text: boolean; }
export interface Skill {
  id?: string; name: string; title: string; when_to_use: string; body: string; tools: string[];
  script: string | null; scope: 'team' | 'agent'; agent_id: string | null; agent?: string;
  status?: 'active' | 'archived'; version?: number; created_by?: string; created_at?: string; updated_at?: string;
  stats?: SkillStats; success_rate?: number | null; versions?: SkillVersion[]; note?: string;
  /** Why it's stale ([] = it isn't). */
  stale?: string[]; files?: SkillFile[]; frontmatter?: Record<string, unknown>; origin?: string;
  archived_at?: string | null; archived_reason?: string;
}
export interface SkillImportResult {
  name: string; title: string; where: string; notes: string[];
  status: 'proposed' | 'unchanged' | 'refused'; summary: string; proposal_id?: string; skill_id?: string;
  revision?: boolean; tests?: number;
}
export interface SkillImport { found: number; results: SkillImportResult[]; problems: string[]; counts: Record<string, number>; }
export interface SkillUpkeepSettings {
  stale_after_days: number; min_ratings: number; poor_share: number;
  review: 'off' | 'daily' | 'weekly' | 'monthly'; review_hour: number; review_weekday: number; review_day: number;
  provider_id: string | null; model: string; max_suggestions: number;
}
export interface SkillUpkeep { settings: SkillUpkeepSettings; last_review_at: string | null; next_review_at: string | null; timezone: string; }
export interface SkillReview {
  id: string; trigger: string; status: 'running' | 'done' | 'failed'; model: string; summary: string; error: string | null;
  started_at: string; finished_at: string | null;
  proposals: { id: string; name: string; action: 'save' | 'archive' | 'merge'; status: string }[];
}
export interface SkillProposal {
  id: string; skill_id: string | null; name: string; title: string; when_to_use: string; body: string;
  tools: string[]; script: string | null; scope: 'team' | 'agent'; reason: string; agent_id: string;
  agent_name: string; thread_id: string | null; base_version: number | null;
  status: 'pending' | 'approved' | 'rejected' | 'applied' | 'testing'; note: string; created_at: string; decided_at: string | null;
  source?: string; eval_run_id?: string | null; eval_summary?: EvalSummary;
  origin?: string; action?: 'save' | 'archive' | 'merge'; merge_ids?: string[]; files?: string[];
  merging?: { id: string; name: string; title: string }[];
  current?: { version: number; title: string; when_to_use: string; body: string }; diff?: string; stale?: boolean;
}

export type SubagentMode = 'off' | 'ask' | 'allowed';
export interface ModelRef { provider_id: string | null; model: string; }
export interface SubagentLimits {
  concurrent: number; per_task: number; per_day: number; max_minutes: number; max_requests: number;
  models: ModelRef[];
  tool_server_ids: string[] | null;   // null = all of the agent's own (except desktops)
}
export function defaultSubagentLimits(): SubagentLimits {
  return { concurrent: 1, per_task: 2, per_day: 5, max_minutes: 10, max_requests: 25, models: [],
    tool_server_ids: null };
}

export interface SubagentPlan {
  role: string; purpose: string; provider_id: string | null; model: string; label: string;
  tools: string[]; tool_server_ids: string[]; est_minutes: number;
}
export interface SubagentEstimate {
  subagents: { role: string; model: string; model_details: string; runs_on: string; est_minutes: number;
    provider_slots: number; slots_free_now: number | null;
    ledger: { runs: number; avg_seconds?: number; avg_requests?: number; avg_tokens?: number; days?: number };
    budgets?: string[] }[];
  total_minutes: number; peak_concurrent: number; wall_minutes: number;
  overlaps: { role: string; closest_agent: string; score: number }[];
  overlap_check: boolean;
}
export interface SubagentGrant {
  count: number; concurrent: number; max_minutes: number; max_requests: number; hours: number;
  models: ModelRef[]; tool_server_ids: string[];
}
export interface SubagentRequest {
  id: string; agent_id: string; agent: string; thread_id: string; thread_title: string; thread_owner: string;
  why: string; why_not_existing_agents: string; subagents: SubagentPlan[]; hours: number;
  estimate: SubagentEstimate; status: 'pending' | 'approved' | 'denied' | 'expired';
  grant: SubagentGrant | null; used: number; note: string; expires_at: string | null;
  decided_at: string | null; created_at: string; limits: SubagentLimits | null;
}
export interface Decision {
  approve: boolean; note?: string; count?: number; concurrent?: number; max_minutes?: number;
  max_requests?: number; hours?: number; models?: ModelRef[]; tool_server_ids?: string[];
}
export interface NoticeRoute {
  id?: string;
  types: string[];        // empty = every type
  agent_ids: string[];    // empty = every agent
  min_severity: 'info' | 'warning' | 'critical';
  enabled: boolean;
}

export interface NotifyChannel {
  id?: string;
  name: string;
  kind: 'telegram' | 'discord' | 'mqtt';
  enabled: boolean;
  chat?: boolean;
  decisions_allowed: boolean;
  default_agent_id: string | null;
  chat_thread_id?: string | null;
  token?: string;           // write-only: the bot token (empty on save = keep it)
  has_token?: boolean;
  bot_username?: string;
  topic: string;            // MQTT: empty = AHQ_MQTT_NOTIFY_TOPIC
  message_content?: boolean; // Discord: ask for the Message Content intent
  invite_link?: string;      // Discord: add the bot to a server
  paired?: { user_id: string; name: string; chat_id: string; paired_at: string }[];
  // Telegram topics given to agents (/topics or /agent <name> in the chat)
  topics?: { chat_id: string; topic_id: string; agent_id: string; agent_name: string; thread_id: string | null }[];
  pairing_open?: boolean;
  last_error?: string;
  last_ok_at?: string | null;
  routes: NoticeRoute[];
}

export interface NoticeTypes {
  types: { type: string; label: string; group: 'request' | 'alert' | 'info' | 'decision' }[];
  severities: string[];
  kinds: string[];
  chat_kinds: string[];
  default_chat_types: string[];
}

export interface NoticeSettings { alerts_per_hour: number; linger_minutes: number; }

export interface ChannelLogRow {
  at: string; direction: 'in' | 'out'; kind: string; status: string; text: string;
  outcome?: string; error?: string; sender?: string; thread_id?: string | null;
}

export interface PairingCode { code: string; expires_at: string; command: string; link: string; }

export interface SubagentCaps {
  max_live: number; max_per_day: number; similarity_threshold: number; max_pending_per_agent: number;
  request_ttl_hours: number; notify_mqtt: boolean;
}
export interface UsageGroup {
  runs: number; failed: number; requests: number; input_tokens: number; output_tokens: number;
  seconds: number; avg_seconds: number; avg_tokens: number;
}
export type RunsOn = 'local' | 'plan' | 'api' | 'unknown';
export interface SpendTotals {
  runs: number; requests: number; input_tokens: number; output_tokens: number; seconds: number;
  cost_usd: number; unpriced_runs: number;
}
export interface SpendProvider extends SpendTotals {
  provider_id: string | null; provider: string; kind: string; runs_on: RunsOn;
  models: (SpendTotals & { model: string; price_per_mtok?: [number, number] | null })[];
}
export interface GoalSpend extends SpendTotals {
  id: string; title: string; status: string; agent: string; started_at: string | null;
  finished_at: string | null; turns: number; local_seconds: number; cloud_requests: number;
}
export type BudgetMetric = 'requests' | 'tokens' | 'local_minutes' | 'cost_usd';
export interface BudgetIn {
  id?: string; scope: 'agent' | 'provider'; target_id: string; period: 'day' | 'week' | 'month';
  metric: BudgetMetric; limit: number; warn_pct: number; enabled: boolean; note: string;
}
export interface BudgetStatus extends BudgetIn {
  id: string; target_name: string; metric_label: string; metric_noun: string; used: number; pct: number;
  level: 'ok' | 'warn' | 'over' | 'off'; unpriced_runs: number; resets_at: string;
}
export interface PriceInfo { fetched_at: string | null; source: string | null; models: number; error: string; tried_at: string | null; }
export interface BudgetReport {
  days: number; by_class: Partial<Record<RunsOn, SpendTotals>>; by_provider: SpendProvider[];
  goals: GoalSpend[]; budgets: BudgetStatus[]; pricing: PriceInfo & { enabled: boolean };
}
export interface BudgetTargets {
  agents: { id: string; name: string }[]; providers: { id: string; name: string; runs_on: RunsOn }[];
  metrics: Record<BudgetMetric, string>; periods: string[];
}
export interface BudgetSettings { pricing: boolean; pricing_url: string; refresh_hours: number; prices: PriceInfo; }

export interface UsageReport {
  days: number; total: UsageGroup | null; subagents: UsageGroup | null;
  by_agent: (UsageGroup & { agent: string; subagent_runs: number })[];
  by_model: (UsageGroup & { provider: string; model: string })[];
  by_day: (UsageGroup & { day: string })[];
}
/** GET /api/activity: live counts from app/activity.py. */
export interface ActivityTotals {
  requests: number; input: number; cached: number; output: number; llm_ms: number; req_errors: number;
  tools: number; tool_errors: number; tool_ms: number; runs: number;
}
/** What one model did for an agent. `unknown`: counted before models were recorded. */
export interface ActivityModel {
  role: 'main' | 'fallback' | 'unknown'; model: string; provider: string | null;
  totals: Pick<ActivityTotals, 'requests' | 'input' | 'cached' | 'output' | 'llm_ms' | 'req_errors'>;
  series: { requests: number[]; input: number[]; output: number[] };
}
export interface ActivityAgent {
  agent_id: string; name: string; is_subagent: boolean; parent_agent_id: string | null;
  totals: ActivityTotals;
  series: { requests: number[]; input: number[]; output: number[]; tools: number[] };
  top_tools: { tool: string; calls: number }[];
  models: ActivityModel[];
  current_model: { model: string; provider: string | null } | null;
}
export interface ActivityJob {
  job_id: string; agent_id: string; agent: string; parent_agent_id: string; kind: string;
  thread_id: string; worker: string; pool: string; depth: number; task: string; started: string;
  /** starting | model (waiting on a model request) | tool (running a tool) | between (steps) */
  state: string; since: string; detail: string; model?: string; last_tool?: string;
  requests: number; tools: number; input: number; output: number;
  goal: { id: string; title: string; actions_total: number; actions_done: number;
          current_action: string | null; turns: number } | null;
}
export interface ActivityEvent {
  ts: string; type: 'model' | 'tool' | 'job_started' | 'job_finished' | 'job_ended';
  agent_id: string; agent: string; job_id: string | null;
  model?: string; tool?: string; ms?: number; input?: number; cached?: number; output?: number;
  finish?: string | null; error?: string | null; kind?: string; detail?: string; seconds?: number;
}
export interface ActivitySnapshot {
  window: number; bucket_s: number; now: string; buckets: string[];
  totals: ActivityTotals; agents: ActivityAgent[]; jobs: ActivityJob[]; feed: ActivityEvent[];
  workers: WorkerInfo[];
}
export interface LiveSubagents {
  live: { id: string; name: string; parent: string; model: string; expires_at: string | null }[];
  today: number; caps: SubagentCaps;
}

export interface ToolServer {
  id?: string;
  name: string;
  description: string;
  transport: 'http' | 'stdio';
  url: string | null;
  command: string | null;
  args: string[];
  env: Record<string, string>;
  headers?: Record<string, string> | null;   // HTTP headers; values come back encrypted
  catalog_name?: string | null;              // added from the MCP server catalog
  catalog_version?: string | null;
  prefix_tools: boolean;
  desktop: boolean;
  enabled: boolean;
  approval_rules: Record<string, ApprovalMode | 'ask_changes'>;  // ask_changes: only for '*'
  eval_live?: Record<string, boolean>;
  shown_tools?: string[];                    // empty = all
  read_only?: boolean;
  all_agents?: boolean;                      // every agent gets it without ticking it
  resource_id?: string | null;               // belongs to a desktop/workbench resource
  workbench?: boolean;                       // it is a workbench (the list says so)
}

export type ResourceKind = 'desktop' | 'workbench' | 'package' | 'lab';
export type ResourceScope = 'dedicated' | 'shared';
export interface Resource {
  id: string; name: string; kind: ResourceKind; scope: ResourceScope; description: string;
  managed: boolean;            // false: adopted from docker-compose.yml, compose runs it
  container: string; network_access: boolean;
  status: 'new' | 'running' | 'stopped' | 'missing' | 'error' | 'unknown';
  error: string | null; viewer_url: string | null;
  servers: { id: string; name: string; url: string | null; desktop: boolean }[];
  agents: { id: string; name: string }[];
  in_use_by: { agent: string; thread_id: string } | null;  // shared desktop's lease
  egress_rules: string[];      // workbench: what it may reach besides the defaults
  proxy_current: boolean | null;  // workbench: its container signs in to the egress proxy
  token_current: boolean | null;  // desktop, workbench: its tool servers check Agent HQ's token
  package: PackageInfo | null;    // package server: what it runs
  lab: LabInfo | null;            // lab tools instance: what it serves, with what
}
export type LabAccess = 'read' | 'write';
export interface LabInfo { integrations: string[]; access: LabAccess; env: Record<string, string>; }  // secrets come back encrypted
export interface LabField { name: string; label: string; secret: boolean; }
export interface LabIntegration { name: string; summary: string; fields: LabField[]; }
export interface LabSetup { inventory: string; ca_pem: string; ssh_public: string; has_ssh_key: boolean;
  known_hosts: string; example: string; ssh_hosts: string[]; }
export interface LabStarter { name: string; integrations: string[]; access: LabAccess; description: string; taken: boolean; }
export interface LabOverview { integrations: LabIntegration[]; setup: LabSetup; starters: LabStarter[];
  image: string; image_ready: boolean | null; docker: boolean; }
export interface LabSetupReply { setup: LabSetup; recreated: string[]; warnings: string[]; }
export interface HostKey { host: string; port: number; known_hosts?: string; fingerprint?: string; type?: string;
  error?: string; state: 'new' | 'known' | 'changed' | 'error'; }
export interface LabInstanceIn { name: string; integrations: string[]; access: LabAccess; env: Record<string, string>;
  scope: ResourceScope; description: string; agent_ids: string[]; }
export interface PackageInfo {
  registry: string; identifier: string; version: string; catalog_name: string | null; catalog_version: string | null;
  args: string[]; env: Record<string, string>;   // secret values come back encrypted
  command: string[]; repository: string; inputs: CatalogInput[];
}
export interface BlockedRequest { workbench: string; host: string; port: number; reason: string; at: number; }
export interface EgressNetwork { defaults: string[]; blocked: BlockedRequest[]; }
export interface Adoptable { name: string; kind: ResourceKind; servers: string[]; agents: string[]; }
export interface ResourceList { docker: boolean; resources: Resource[]; adoptable: Adoptable[]; egress_defaults: string[]; }
export type ResourceAction = 'start' | 'stop' | 'restart' | 'recreate' | 'take-over';

export type ApprovalMode = 'allow' | 'ask' | 'block';
export interface CatalogInput { name: string; description: string; required: boolean; secret: boolean; value: string; }
export interface CatalogRemote { type: string; url: string; headers: CatalogInput[]; variables: string[];
  supported: boolean; note: string; templated: boolean; }
export interface CatalogPackage { registry: string; identifier: string; version: string; transport: string; env: CatalogInput[];
  args: string[]; arg_inputs: CatalogInput[]; supported: boolean; note: string; }
export interface InstallIn { entry: CatalogServer; package: number; name: string; env: Record<string, string>;
  args: string[]; egress_rules: string[]; }
export interface CatalogServer {
  name: string; title: string; description: string; version: string; website: string; repository: string;
  publisher: { namespace: string; kind: 'github' | 'domain'; who: string };
  status: string; published_at: string | null; updated_at: string | null; latest: boolean;
  remotes: CatalogRemote[]; packages: CatalogPackage[];
  can_add: boolean; can_install: boolean; added_as: string | null; suggested_name: string;
}
export interface CatalogPage { registry: string; servers: CatalogServer[]; next_cursor: string | null; }

export interface ProbedTool {
  name: string; description: string;
  suggested_approval: ApprovalMode | null;   // what the server suggests in its metadata
  approval: ApprovalMode;                    // what applies now
  read_only_hint?: boolean;                  // the server says it only reads
  safe_in_tests?: boolean;                   // may run for real in an eval
  shown?: boolean;                           // listed to agents
}
export interface ToolApproval {
  id: string; agent_id: string; agent_name: string; thread_id: string; thread_title: string;
  job_id: string | null; server_id: string; server_name: string; tool: string;
  args: Record<string, unknown>; status: 'pending' | 'approved' | 'denied' | 'expired';
  note: string; remember_until: string | null; created_at: string; decided_at: string | null;
  reason?: string;
}

/** The agent's message yours replies to (a message's meta.reply_to). */
export interface ReplyRef { message_id: string; agent_id: string; agent: string; text: string }
export type HuddleRouting = 'lead' | 'router';

export interface Thread {
  id: string; agent_id: string; title: string; created_at: string;
  /** When you or the agent last said something (null: nothing since it was made). */
  updated_at?: string | null;
  /** Agents in the conversation, in the order they joined (empty: just agent_id). */
  members?: string[] | null;
  /** Who answers a message that mentions nobody (null: agent_id). */
  lead_agent_id?: string | null;
  /** In a huddle: the lead answers such a message, or a router picks who does. */
  routing?: HuddleRouting;
  /** Several agents have been in it: it's listed under Huddles. */
  huddle?: boolean;
}

export interface PadNote { n: number; text: string; at?: string }
export interface JobNotes {
  job_id: string; count: number; notes: PadNote[];
  /** Seconds until the notes expire (null: gone, or still being written with no end set). */
  expires_in: number | null; gone: boolean; agent_id?: string;
}

/** Agents in a conversation, the one it started with first. */
export function threadMembers(t: Thread | null | undefined): string[] {
  if (!t) return [];
  return t.members?.length ? t.members : [t.agent_id];
}

/** Who answers a message in the conversation that mentions nobody. */
export function threadLead(t: Thread | null | undefined): string | null {
  if (!t) return null;
  const m = threadMembers(t);
  if (t.lead_agent_id && m.includes(t.lead_agent_id)) return t.lead_agent_id;
  return m.includes(t.agent_id) ? t.agent_id : m[0] ?? null;
}

export interface Message {
  id: string;
  thread_id: string;
  role: 'user' | 'agent' | 'event';
  agent_id: string | null;
  content: string;
  meta: Record<string, unknown>;
  created_at: string;
}

/** meta.pages of an answer: a web page opened for it (backend app/opened.py). */
export interface OpenedPage {
  url: string; title: string; date: string;
  /** The agent that opened it, when it wasn't the one answering. */
  by?: string;
  linked: boolean;
}
/** meta.steer of a message you sent while the agent was working (backend app/steering.py). */
export interface Steer {
  status: 'waiting' | 'picked_up' | 'stopped' | 'passed_on'; job_id?: string; agent: string;
  /** The delegate it was written to, which finished before reading it: `agent` gets it instead. */
  passed_from?: string;
  /** The next action it was picked up before; null for a request worked in one go. */
  step?: number | null; where?: string; at?: string;
  /** Send now: it interrupts what the agent is doing (backend app/interrupt.py). */
  now?: boolean;
}

/** A file in a conversation (yours, or one an agent made or sent from its workbench). */
export interface Attachment {
  id: string; ref: string; name: string; mime: string; kind: 'image' | 'video' | 'document' | 'text' | 'file';
  size: number; width: number; height: number; source: 'user' | 'agent' | 'workbench' | 'desktop';
  agent_id: string | null; has_text: boolean; message_id: string | null; created_at: string | null;
  launch?: LaunchCheck | null;   // whether the program in it starts, as Agent HQ found
  contents?: string[] | null;    // what's in a zip Agent HQ packed
  readme?: { problems: string[] } | null;  // what its README says that doesn't match the files sent
}

export interface LaunchCheck {
  status: 'passed' | 'failed' | 'still' | 'unchecked'; program: string; detail?: string; untried?: boolean;
  targets: { target: string; status: 'passed' | 'failed' | 'still' | 'unchecked'; detail: string; output: string }[];
}

export function attachmentUrl(id: string, download = false) {
  return `/api/attachments/${id}` + (download ? '?download=1' : '');
}

export type ProviderKind = 'ollama' | 'openai' | 'openai_compatible' | 'anthropic' | 'chatgpt' | 'grok';

export type Frequency = 'hourly' | 'daily' | 'weekly' | 'monthly' | 'cron';

export interface ScheduleIn {
  name: string; agent_id: string; task: string; frequency: Frequency;
  interval_hours: number; minute: number; hour: number; weekdays: number[]; day_of_month: number;
  cron: string; timezone: string; enabled: boolean; skip_if_running: boolean;
  /** Where runs go: a chat for each one, or one chat for all of them. */
  conversation: 'new' | 'same';
  /** With a chat for each run: how many stay in the sidebar (0 = all), and whether a run gets the last one's reply. */
  keep_chats: number; include_last: boolean;
}

/** Plain language turned into schedule fields, with what it means and when it would run. */
export interface ScheduleParse {
  fields: Pick<ScheduleIn, 'frequency' | 'interval_hours' | 'minute' | 'hour' | 'weekdays' | 'day_of_month' | 'cron'>;
  cron: string; summary: string; next: string[];
}

export interface ScheduleRun {
  at: string; trigger: 'schedule' | 'manual'; status: string; job_id?: string;
  /** Its chat (null: none, or it's gone from the sidebar). */
  thread_id?: string | null;
  skipped?: boolean; reason?: string; late?: boolean;
}

export interface ScheduleInfo extends ScheduleIn {
  id: string; summary: string; agent_name: string | null; thread_id: string | null;
  next_run_at: string | null; last_run_at: string | null; last_status: string | null; runs: ScheduleRun[];
}

export interface ChatGPTStatus {
  connected: boolean; account: string | null; plan_usage: boolean; connected_at: string | null;
}

export interface GrokStatus {
  connected: boolean; account: string | null; connected_at: string | null;
  plan: 'ok' | 'none' | null;  // 'none': signed in, but the account has no Grok plan
}

export interface GrokSignIn {
  user_code: string; verification_uri: string; verification_uri_complete: string;
  expires_in: number; interval: number;
}

export interface ProviderInfo {
  id: string; name: string; kind: ProviderKind; base_url: string | null;
  has_api_key: boolean; max_concurrent: number; one_model_at_a_time: boolean; enabled: boolean; created_at: string;
  model_max_concurrent: Record<string, number>;   // a model's own slots, replacing max_concurrent
  model_context_windows: Record<string, number>;  // the context window the server holds per model
  chatgpt: ChatGPTStatus | null;   // ChatGPT plan providers only
  grok: GrokStatus | null;         // Grok plan providers only
}

/** What the editor sends. api_key: undefined = keep, '' = clear, value = replace. */
export interface ProviderIn {
  id?: string; name: string; kind: ProviderKind; base_url: string | null;
  api_key?: string; max_concurrent: number; one_model_at_a_time: boolean; enabled: boolean;
  model_max_concurrent?: Record<string, number>;  // undefined = keep
  model_context_windows?: Record<string, number>; // undefined = keep
}

export interface ModelInfo { id: string; details: string; }

export type MemoryKind = 'fact' | 'incident' | 'preference' | 'procedure' | 'note';
export type MemoryScope = 'team' | 'agent' | 'thread';
export interface MemoryItem {
  id: string; text: string; kind: MemoryKind; scope: MemoryScope; agent_id: string | null;
  thread_id: string | null; source: string; source_job_id: string | null; created_by: string | null;
  invalidated_at: string | null; invalidated_reason: string | null; superseded_by: string | null;
  last_confirmed: string; times_seen: number; embedded: boolean; created_at: string; score: number | null;
}
export interface MemorySettings {
  enabled: boolean; embedding_provider_id: string | null; embedding_model: string;
  recall_count: number; min_score: number; min_margin: number; capture_delegations: boolean; capture_events: boolean;
  duplicate_threshold: number; related_threshold: number;
  tidy_provider_id: string | null; tidy_model: string; tidy_nightly: boolean; tidy_hour: number;
}
export type EmbedderStatus = 'off' | 'pulling' | 'starting' | 'ready' | 'unhealthy' | 'error';
export interface Embedder {
  enabled: boolean; model: string; cpus: number; memory_gb: number; use_for_memory: boolean;
  provider_id: string | null; status: EmbedderStatus; message: string; error: string | null;
  image: string | null; dims: number | null; latency_ms: number | null; check_ms: number | null; failures: number; log_tail: string;
  checked_at: string | null; ok_at: string | null; started_at: string | null;
  docker: boolean; in_use: boolean; url: string;
}
/** The built-in speech server (Settings → Voice, app/speech.py), and yours. */
export interface SpeechInfo {
  enabled: boolean; status: EmbedderStatus; message: string; error: string | null; docker: boolean;
  listen_model: string; listen_models: { id: string; label: string }[]; speak_model: string;
  voice: string; voice_model: string; voices: { id: string; name: string; language: string; gender: string }[];
  cpus: number; memory_gb: number; image: string | null; speak_ms: number | null; listen_ms: number | null;
  failures: number; log_tail: string; checked_at: string | null; ok_at: string | null; started_at: string | null;
  can_speak: boolean; servers: SpeechServer[];
  /** Who turns what you say into text: server '' is the built-in one. */
  can_listen: boolean; listening: { server: string; model: string };
  /** Who gives the text while you're still talking: server '' is nobody. */
  live: { server: string; model: string };
}
/** A speech server of your own (app/speech_servers.py). Its voices are chosen by `id`. */
export interface SpeechServer {
  id: string; name: string; url: string; has_key: boolean; enabled: boolean; error: string; checked_at: string | null;
  model: string; saves_voices: boolean; clones: boolean; voices: ServerVoice[];
  /** The models that turn speech into text; listen_model: typed in, for a server that doesn't say. */
  listens_with: string[]; listen_model: string;
  /** The models that give the text while you talk. */
  listens_live: string[];
  /** loaded, clones and listens are null on a server that doesn't say; tells_models: it says what each model can do. */
  models: { id: string; default: boolean; loaded: boolean | null; clones: boolean | null; listens?: boolean | null; live?: boolean | null }[]; tells_models: boolean;
  /** Which models a new voice can be for (model '': all of them), and the recording that takes. */
  recording_for: RecordingFor[];
}
export interface ServerVoice {
  id: string; name: string; here: boolean; agents: string[];
  /** The models that can speak it, and its own. Empty on a server that doesn't say. */
  models: string[]; default_model: string;
  /** Set for a voice made in Agent HQ from a recording. */
  library: { id: string; person: string; seconds: number; confirmed_at: string; confirmed_by: string; copy_here: boolean } | null;
}
/** The models of a server that aren't there only to listen. */
export const speakingModels = (s: SpeechServer) => s.models.filter(m => !(m.listens || m.live) || m.clones);
export interface RecordingFor { model: string; models: string[]; seconds: number; needs_text: boolean; }
/** problem: it's too long for the models chosen; fits: the choices it does fit. */
export interface RecordingCheck { seconds: number; advice: string[]; transcript: string; problem: string; fits: string[]; }
export interface MemoryStats { total: number; active: number; retired: number; embedded_with_current_model: number; pgvector: boolean; }

export interface DesktopRequest { agent_id: string; agent: string; thread_id: string; reason: string; at: string; }
export interface DesktopState {
  agent_id: string; desktop_url: string | null; has_desktop_tools: boolean;
  user_has_control: boolean; request: DesktopRequest | null;
}

export interface Subscription {
  id?: string;
  name: string;
  topic_filter: string;
  agent_id: string;
  thread_id: string | null;
  prompt_template: string;
  min_interval_seconds: number;
  cautious: boolean;                         // MQTT only; webhooks have their own
  enabled: boolean;
}

export interface Webhook {
  id?: string;
  name: string;
  source: string;
  auth_mode: 'gitea' | 'token';
  event_header: string;
  event_field: string;
  delivery_header: string;
  allowed_networks: string;
  rate_per_minute: number | null;
  cautious: boolean;
  enabled: boolean;
  created_at?: string;
  last_delivery_at?: string | null;
  url?: string;
  topic_prefix?: string;
  has_secret?: boolean;
  encrypted?: boolean;
  secret?: string | null;  // only right after create or rotate
}

export interface EventOutcome {
  subscription: string; subscription_id: string; result: 'queued' | 'cooldown';
  job_id: string | null; thread_id: string | null; missing: string[]; prompt: string;
}

export type DeliveryStatus = 'accepted' | 'no_match' | 'cooldown' | 'duplicate' | 'rejected' | 'too_large'
  | 'blocked' | 'rate_limited';

export interface WebhookSettings {
  encryption: boolean; default_networks: string; default_rate_per_minute: number;
  keep_days: number; keep_per_hook: number; dedupe_hours: number; max_body: number;
}

export interface DeliverySummary {
  id: string; hook_id: string; hook: string; at: string; status: DeliveryStatus;
  topic: string; event: string; ip: string; delivery_id: string; body_bytes: number;
  has_body: boolean; test: boolean; replay_of: string | null; detail: string;
  subscriptions: string[]; queued: number;
}

export interface DeliveryDetail extends DeliverySummary {
  headers: Record<string, string>; body: string | null; outcomes: EventOutcome[];
}

export interface DeliveryReply {
  accepted: boolean; delivery: string; status: DeliveryStatus; topic: string; queued_jobs: string[];
}

export function blankWebhook(): Webhook {
  return { name: '', source: '', auth_mode: 'token', event_header: '', event_field: '', delivery_header: '',
    allowed_networks: '', rate_per_minute: null, cautious: true, enabled: true };
}

export interface WorkerInfo { name: string; pools: string[]; concurrency: number; busy: number; seen: string; }
export interface QueueInfo { pool: string; entries: number; in_progress: number; }
export interface SystemStatus { version: string; valkey: boolean; mqtt: boolean | null; embedded_worker: boolean; }

export interface Job {
  id: string; kind: 'turn' | 'task'; status: string; task: string; background: boolean;
  pool: string; attempts: number; worker: string | null;
  requester_agent_id: string; assignee_agent_id: string; parent_job_id?: string | null;
  result: { status: string; summary: string; details: string } | null;
  created_at: string; finished_at: string | null;
}

export interface HqEvent { type: string; [k: string]: any; }
/** A reply while it's being written. tools: it stopped to use one, so this may not be the reply. */
export interface ReplyDraft {
  agent_id: string; job_id: string; text: string; state: 'writing' | 'tools' | 'written' | 'over';
}

export function blankAgent(): AgentDef {
  return { name: '', description: '', pronouns: '', instructions: '', provider_id: null, model: '',
    vision_provider_id: null, vision_model: '', vision_same_model: false, vision_coords: 'relative_1000', vision_zoom: true, sees_images: false,
    fallback_provider_id: null, fallback_model: '', thinking: '', memory_enabled: true, pool: 'default',
    tool_server_ids: [], delegates: [], desktop_url: null, is_default: false, enabled: true,
    subagent_mode: 'off', subagent_limits: defaultSubagentLimits(), learning_mode: 'propose', use_profile: true, goal_wip: 1,
    goal_team_size: 1, next_actions: 'auto', from_plan: 'decide',
    launch_check: 'off', voice: '', voice_model: '', talk_provider_id: null, talk_model: '',
    read_aloud: false, read_brief: false, send_speech: false, talk_updates: true };
}

export function blankSubscription(agent_id = ''): Subscription {
  return { name: '', topic_filter: 'homelab/alerts/#', agent_id, thread_id: null, prompt_template: '',
    min_interval_seconds: 60, cautious: true, enabled: true };
}

export function blankServer(): ToolServer {
  return { name: '', description: '', transport: 'http', url: '', command: null, args: [],
    env: {}, headers: {}, prefix_tools: true, desktop: false, all_agents: false, enabled: true,
    approval_rules: { '*': 'ask_changes' } };
}

export interface KnowledgeSettings { recall: boolean; recall_count: number; min_score: number; min_margin: number; chunk_chars: number; max_file_mb: number; agent_suggestions: boolean; }

export interface KnowledgeCollection {
  id: string; name: string; description: string; agent_ids: string[]; auto_recall: boolean; enabled: boolean;
  // own_content: what you set (null = decided from its sources); own: what applies now
  own_content?: boolean | null; own?: boolean;
  proposals: 'off' | 'all' | 'chosen'; proposer_agent_ids: string[];
  docs?: number; chunks?: number; sources?: number;
}

export interface KnowledgeSource {
  id: string; collection_id: string; kind: 'upload' | 'url' | 'git' | 'share' | 'agent'; name: string; url: string | null;
  branch: string; username: string; token?: string | null; has_token?: boolean;
  include: string[]; exclude: string[]; obsidian: boolean; vault_name: string; refresh_minutes: number;
  status: 'queued' | 'indexing' | 'ready' | 'error'; error: string | null; last_indexed_at: string | null;
  last_commit: string; docs: number; chunks: number;
}

export interface KnowledgeDoc {
  id: string; source_id: string; collection_id: string; path: string; title: string; link: string;
  tags: string[]; links: string[]; size: number; chunks: number; indexed: boolean; updated_at: string;
  text?: string; sections?: { heading: string; text: string; embedded: boolean }[];
}

export interface KnowledgeHit {
  doc_id: string; title: string; section: string; collection: string; path: string; link: string; tags: string[];
  score: number; sim: number | null; keyword: number; would_recall: boolean; text: string;
}

export interface EvalCheck { type: 'rubric' | 'contains' | 'not_contains' | 'tool_called' | 'tool_not_called' | 'skill_loaded'; value: string; }
export interface EvalStep { tool: string; args: unknown; result: unknown; error?: string | null; }
export interface EvalCase {
  id: string; name: string; agent_id: string; kind: 'turn' | 'task'; prompt: string; context: string;
  checks: EvalCheck[]; recording: EvalStep[]; recording_partial: boolean; skill_names: string[];
  status: 'draft' | 'active' | 'archived'; source: string; source_job_id: string | null; thread_id: string | null;
  last_passed: boolean | null; last_run_at: string | null; created_at: string; updated_at: string;
  results?: EvalResult[];
}
export interface EvalResult {
  id: string; run_id: string; case_id: string; case_name?: string; variant: string; passed: boolean; reply: string;
  checks: { check: EvalCheck; passed: boolean; note: string }[]; calls: { tool: string; args: unknown; answered: string }[];
  model: string; seconds: number; error: string | null; created_at: string;
}
export interface EvalRun {
  id: string; trigger: 'manual' | 'proposal'; label: string; case_ids: string[]; variants: string[];
  proposal_id: string | null; status: 'queued' | 'running' | 'done' | 'failed';
  summary: Record<string, { passed: number; total: number }>; judge: string; error: string | null;
  created_at: string; started_at: string | null; finished_at: string | null; results?: EvalResult[];
}
export interface EvalSummary {
  status?: string; cases?: number; regressed?: boolean; run_id?: string;
  with?: { passed: number; total: number }; without?: { passed: number; total: number };
}
export interface EvalSettings {
  judge_provider_id: string | null; judge_model: string; on_proposals: boolean; gate_auto: boolean;
  draft_from_feedback: boolean; live_read_only: boolean; max_cases: number; keep_traces_days: number;
}

export interface ModelChoice { provider_id: string | null; model: string; }
export type SettingValue = number | string | boolean | string[] | ModelChoice;
/** One setting of Settings → System (backend/app/live_settings.py). */
export interface SettingItem {
  key: string; label: string; help: string; kind: 'int' | 'float' | 'bool' | 'text' | 'secret' | 'choice' | 'several' | 'model';
  unit: string; min: number; max: number; choices: { value: string; label: string }[]; none: string;
  value: SettingValue; default: SettingValue; changed: boolean;
}
export interface SettingGroup { title: string; hint: string; items: SettingItem[]; }
export interface SettingTab { id: string; name: string; groups: SettingGroup[]; }
export type ThinkingLevel = '' | 'off' | 'on' | 'minimal' | 'low' | 'medium' | 'high' | 'xhigh' | 'max';

// levels: false when the model only turns thinking on or off (no effort levels).
export interface ThinkingSupport { supported: boolean | null; note: string; levels?: boolean | null; }

export interface AgentContextInfo {
  window: number; source: string; detected: number | null; set: number | null;
  video_model: string | null;  // which of its models watches videos, if one can
  instruction_tokens: number; reserve_tokens: number; reply_tokens: number; room_for_conversation: number;
}

export interface InboxCount { requests: number; approvals: number; skills: number; profile: number; knowledge: number; goals: number; total: number; }

/** Standing goals: the board (app/workitems.py). */
export type WorkStatus = 'backlog' | 'ready' | 'in_progress' | 'waiting' | 'review' | 'blocked' | 'done' | 'dropped';
export interface GoalLimits { max_turns: number; max_hours: number; max_requests: number; stall_turns: number; }
export interface Goal {
  id: string; kind: string; title: string; objective: string; done_criteria: string;
  status: WorkStatus; column: string; owner_agent_id: string | null; agent_name: string | null;
  priority: number; position: number; thread_id: string | null;
  waiting_on: { kind: string; detail?: string; until?: string; since?: string; job_ids?: string[] } | null;
  source: Record<string, any>; proposed: boolean; proposal_reason: string;
  needs_you: 'review' | 'proposal' | 'blocked' | 'question' | null;
  limits: GoalLimits; custom_limits: Partial<GoalLimits>; turns: number; stalled_turns: number;
  result: string; review_note: string; actions_total: number; actions_done: number; current_action: string | null;
  team_size: number; team_working: number; team_agents: string[]; team_sub_agents: boolean;
  created_at: string; updated_at: string; started_at: string | null; finished_at: string | null;
}
export interface GoalAction { id: string; title: string; details: string; status: WorkStatus; label: string;
  result: string; position: number; started_at: string | null; finished_at: string | null;
  after: string[]; waiting_for: string[]; startable: boolean; on_team: boolean; assignee: string | null;
  assignee_kind: 'agent' | 'sub-agent' | null;
  /** The team member's task while it works, for Steer. */
  job_id: string | null; }
export interface GoalEvent { id: string; at: string; actor: string; kind: string; text: string; action_id: string | null; }
export interface GoalDetail extends Goal { actions: GoalAction[]; events: GoalEvent[]; requests_used: number; default_limits: GoalLimits; }
export interface BoardLane { id: string; name: string; goal_wip: number; wip_used: number; enabled: boolean; }
/** A next action a goal's lead handed to a team member, shown in that member's lane (a
 *  sub-agent's in the lead's). Opening it opens the goal. */
export interface TeamCard {
  id: string; goal_id: string; goal_title: string; title: string;
  status: WorkStatus; starting: boolean; lane_agent_id: string | null;
  /** member: in the member's lane. lead: an action the member handed back, in the lead's
   *  lane until the lead re-plans it. */
  role: 'member' | 'lead';
  lead_agent_id: string | null; lead_name: string | null;
  member: string; member_kind: 'agent' | 'sub-agent';
  started_at: string | null; finished_at: string | null;
}
export interface Board { columns: { status: WorkStatus; label: string }[]; agents: BoardLane[]; goals: Goal[];
  team_cards: TeamCard[]; }
export interface GoalIn {
  title: string; agent_id: string; objective: string; done_criteria: string; status: 'backlog' | 'ready';
  priority: number; limits?: Partial<GoalLimits>; from_thread_id?: string | null; from_message_id?: string | null;
}

export interface Profile { text: string; enabled: boolean; max_words: number; suggestions: boolean; updated_at: string | null; words: number; }

export interface ProfileProposal {
  id: string; text: string; reason: string; source: string; agent_id: string; agent_name: string;
  thread_id: string | null; job_id: string | null; reflection_id: string | null;
  status: 'pending' | 'approved' | 'rejected'; note: string; created_at: string; decided_at: string | null;
}

/** An agent suggesting a document for a knowledge collection (Requests → Knowledge). */
export interface KnowledgeProposal {
  id: string; collection_id: string; collection: string; title: string; text: string; reason: string;
  attachment_id: string | null; source: 'tool' | 'reflection'; agent_id: string; agent_name: string;
  thread_id: string | null; job_id: string | null; reflection_id: string | null;
  similar_doc_id: string | null; similar_title: string; similar_score: number | null; similar_replaceable: boolean;
  status: 'pending' | 'approved' | 'rejected'; note: string; doc_id: string | null;
  created_at: string; decided_at: string | null;
}

export interface MessageFeedback { rating: 'up' | 'down'; comment: string; }

export interface LearningSettings {
  reflect: 'off' | 'signals' | 'every_job';
  provider_id: string | null;
  model: string;
  on_feedback: boolean;
  on_correction: boolean;
  on_failure: boolean;
  min_tool_calls: number;
  wait_minutes: number;
  feedback_wait_minutes: number;
  max_per_day: number;
  lessons_to_memory: boolean;
}

export interface Reflection {
  id: string; job_id: string; thread_id: string; agent_id: string; agent_name: string;
  reasons: string[]; status: 'waiting' | 'running' | 'done' | 'skipped' | 'failed';
  due_at: string; summary: string; proposal_ids: string[]; memory_ids: string[];
  profile_proposal_ids?: string[]; model: string; error: string | null; created_at: string; started_at: string | null; finished_at: string | null;
  proposals: { id: string; name: string; title: string; status: string; revision: boolean }[];
}

export interface ReflectionLog { reflections: Reflection[]; ran_today: number; max_per_day: number; }

// Reports → Sentry (docs/sentry.md)
export type SentrySeverity = 'critical' | 'high' | 'medium' | 'low';
export interface SentryFinding {
  id: number; created_at: string; last_seen_at: string; rule: string; rule_title: string;
  severity: SentrySeverity; title: string; detail: string; agent_id: string | null; agent_name: string;
  job_id: string | null; thread_id: string | null; count: number; evidence: Record<string, unknown>[];
  status: 'open' | 'acknowledged' | 'false_positive'; acknowledged_at: string | null; acknowledged_by: string;
  note: string; alerted_at: string | null; alerts: number;
}
export interface SentryRule {
  id: string; title: string; about: string; default_severity: SentrySeverity;
  enabled: boolean; severity: SentrySeverity; locked: boolean;
}
export interface SentryHeartbeat {
  at: string; version: string; enabled: boolean; integrity: boolean; started_at: string; report_dir: boolean;
  telegram: { configured: boolean; ok: boolean | null; last_error: string };
}
export interface SentrySettings {
  enabled: boolean; version: number; updated_at: string; updated_by: string;
  rules: SentryRule[]; thresholds: Record<string, number>; default_thresholds: Record<string, number>;
  severities: SentrySeverity[]; heartbeat: SentryHeartbeat | null; heartbeat_at: string | null;
}
export interface SentryService {
  enabled: boolean; telegram_chat: string; telegram_token_set: boolean; port: number; bind: string;
  link: string; db_host: string; db_password_manual: boolean;
  status: 'off' | 'starting' | 'running' | 'unhealthy' | 'error'; message: string; error: string | null;
  log_tail: string; started_at: string | null; heartbeat: SentryHeartbeat | null; heartbeat_at: string | null;
  docker: boolean; postgres: boolean; default_link: string;
}
export interface SentryServiceIn {
  telegram_token: string; telegram_chat: string; port: number; bind: string; link: string;
  db_host: string; db_password: string; password?: string; code?: string;
}
export interface SentrySettingsIn {
  enabled: boolean; rules: Record<string, { enabled: boolean; severity: SentrySeverity }>;
  thresholds: Record<string, number>; password?: string; code?: string;
}

@Injectable({ providedIn: 'root' })
export class Api {
  private http = inject(HttpClient);

  agents() { return this.http.get<AgentDef[]>('/api/agents'); }
  schedules() { return this.http.get<ScheduleInfo[]>('/api/schedules'); }
  createSchedule(s: ScheduleIn) { return this.http.post<ScheduleInfo>('/api/schedules', s); }
  updateSchedule(id: string, s: ScheduleIn) { return this.http.put<ScheduleInfo>(`/api/schedules/${id}`, s); }
  deleteSchedule(id: string) { return this.http.delete(`/api/schedules/${id}`); }
  runSchedule(id: string) { return this.http.post<ScheduleInfo>(`/api/schedules/${id}/run`, {}); }
  parseSchedule(text: string, timezone: string, hour: number, minute: number) {
    return this.http.post<ScheduleParse>('/api/schedules/parse', { text, timezone, hour, minute });
  }
  previewSchedule(s: Partial<ScheduleIn>) {
    return this.http.post<{ cron: string; summary: string; next: string[] }>('/api/schedules/preview', s);
  }
  saveAgent(a: AgentDef): Observable<AgentDef> {
    return a.id ? this.http.put<AgentDef>(`/api/agents/${a.id}`, a)
                : this.http.post<AgentDef>('/api/agents', a);
  }
  deleteAgent(id: string) { return this.http.delete(`/api/agents/${id}`); }
  agentDeletePlan(id: string) { return this.http.get<AgentDeletePlan>(`/api/agents/${id}/delete-plan`); }
  purgeAgent(id: string) { return this.http.delete(`/api/agents/${id}/permanent`); }
  uploadAvatar(id: string, file: File) {
    const form = new FormData();
    form.append('file', file);
    return this.http.put<AgentDef>(`/api/agents/${id}/avatar`, form);
  }
  removeAvatar(id: string) { return this.http.delete<AgentDef>(`/api/agents/${id}/avatar`); }
  exportAgents() { return this.http.get<any>('/api/agents/export'); }
  importAgents(data: any) { return this.http.post<any>('/api/agents/import', data); }

  providers() { return this.http.get<ProviderInfo[]>('/api/providers'); }
  saveProvider(p: ProviderIn): Observable<ProviderInfo> {
    const body = { ...p };
    if (!body.api_key) delete body.api_key;   // blank field = keep the stored key
    return p.id ? this.http.put<ProviderInfo>(`/api/providers/${p.id}`, body)
                : this.http.post<ProviderInfo>('/api/providers', body);
  }
  clearProviderKey(p: ProviderInfo) {
    return this.http.put<ProviderInfo>(`/api/providers/${p.id}`,
      { name: p.name, kind: p.kind, base_url: p.base_url, enabled: p.enabled, api_key: '',
        max_concurrent: p.max_concurrent, one_model_at_a_time: p.one_model_at_a_time });
  }
  deleteProvider(id: string) { return this.http.delete(`/api/providers/${id}`); }
  providerModels(id: string) { return this.http.get<ModelInfo[]>(`/api/providers/${id}/models`); }
  chatgptStart(id: string) {
    return this.http.post<{ url: string; redirect_uri: string; expires_in: number }>(`/api/providers/${id}/chatgpt/start`, {});
  }
  chatgptFinish(id: string, callback_url: string) {
    return this.http.post<ProviderInfo>(`/api/providers/${id}/chatgpt/finish`, { callback_url });
  }
  chatgptDisconnect(id: string) { return this.http.post<ProviderInfo>(`/api/providers/${id}/chatgpt/disconnect`, {}); }
  grokStart(id: string) { return this.http.post<GrokSignIn>(`/api/providers/${id}/grok/start`, {}); }
  grokPoll(id: string) {
    return this.http.post<{ state: 'pending' | 'done'; interval?: number; provider?: ProviderInfo }>(
      `/api/providers/${id}/grok/poll`, {});
  }
  grokCheck(id: string) { return this.http.post<ProviderInfo>(`/api/providers/${id}/grok/check`, {}); }
  grokCancel(id: string) { return this.http.post(`/api/providers/${id}/grok/cancel`, {}); }
  grokDisconnect(id: string) { return this.http.post<ProviderInfo>(`/api/providers/${id}/grok/disconnect`, {}); }

  desktopState(agentId: string) { return this.http.get<DesktopState>(`/api/agents/${agentId}/desktop`); }
  takeDesktop(agentId: string, threadId: string | null) {
    return this.http.post<DesktopState>(`/api/agents/${agentId}/desktop/take`, { thread_id: threadId });
  }
  releaseDesktop(agentId: string, threadId: string | null, note: string) {
    return this.http.post<DesktopState>(`/api/agents/${agentId}/desktop/release`, { thread_id: threadId, note });
  }

  memories(query: string, opts: { scope?: string; include_retired?: boolean } = {}) {
    const params: Record<string, string> = { query };
    if (opts.scope) params['scope'] = opts.scope;
    if (opts.include_retired) params['include_retired'] = 'true';
    return this.http.get<MemoryItem[]>('/api/memory', { params });
  }
  addMemory(m: { text: string; kind: MemoryKind; scope: MemoryScope; agent_id?: string | null }) {
    return this.http.post<MemoryItem>('/api/memory', m);
  }
  editMemory(id: string, m: { text: string; kind: MemoryKind; scope: MemoryScope; agent_id?: string | null }) {
    return this.http.put<MemoryItem>(`/api/memory/${id}`, m);
  }
  retireMemory(id: string, reason: string) { return this.http.post<MemoryItem>(`/api/memory/${id}/retire`, { reason }); }
  restoreMemory(id: string) { return this.http.post<MemoryItem>(`/api/memory/${id}/restore`, {}); }
  confirmMemory(id: string) { return this.http.post<MemoryItem>(`/api/memory/${id}/confirm`, {}); }
  deleteMemory(id: string) { return this.http.delete(`/api/memory/${id}`); }
  memorySettings() { return this.http.get<MemorySettings>('/api/memory/settings'); }
  saveMemorySettings(s: MemorySettings) { return this.http.put<MemorySettings>('/api/memory/settings', s); }
  memoryStats() { return this.http.get<MemoryStats>('/api/memory/stats'); }
  reembedMemories() {
    return this.http.post<{ embedded: number; missing: number; total: number; model: string; reason?: string }>('/api/memory/reembed', {});
  }
  speech() { return this.http.get<SpeechInfo>('/api/speech'); }
  deploySpeech(body: { listen_model: string; cpus: number; memory_gb: number }) { return this.http.post<SpeechInfo>('/api/speech', body); }
  setDefaultVoice(voice: string, model: string) { return this.http.put<SpeechInfo>('/api/speech/voice', { voice, model }); }
  setListening(server: string, model: string) { return this.http.put<SpeechInfo>('/api/speech/listen', { server, model }); }
  setLive(server: string, model: string) { return this.http.put<SpeechInfo>('/api/speech/live', { server, model }); }
  checkSpeech() { return this.http.post<SpeechInfo>('/api/speech/check', {}); }
  restartSpeech() { return this.http.post<SpeechInfo>('/api/speech/restart', {}); }
  removeSpeech(removeModels: boolean) {
    return this.http.delete<SpeechInfo>('/api/speech', { params: { remove_models: removeModels } });
  }
  transcribe(sound: Blob, name: string) {
    const body = new FormData();
    body.append('file', sound, name);
    return this.http.post<{ text: string; stand_in?: string; by?: string; ms?: number }>('/api/speech/transcribe', body);
  }
  /** How long the parts of a spoken answer took, for Phoenix and the server's log. */
  voiceTimes(body: { job_id: string; listen: number; think: number; speak: number; ago: number; heard: object; spoke: object }) {
    return this.http.post<void>('/api/speech/times', body);
  }
  saveSpeechServer(id: string | null, body: { name: string; url: string; api_key: string | null; enabled: boolean; listen_model: string }) {
    return id ? this.http.put<SpeechInfo>(`/api/speech/servers/${id}`, body) : this.http.post<SpeechInfo>('/api/speech/servers', body);
  }
  checkSpeechServer(id: string) { return this.http.post<SpeechInfo>(`/api/speech/servers/${id}/check`, {}); }
  removeSpeechServer(id: string) { return this.http.delete<SpeechInfo>(`/api/speech/servers/${id}`); }
  checkRecording(sound: Blob, name: string, server: string, model: string) {
    const body = new FormData();
    body.append('file', sound, name);
    return this.http.post<RecordingCheck>('/api/speech/recording', body, { params: { server, model } });
  }
  addVoice(serverId: string, sound: Blob, fileName: string, v: { name: string; person: string; transcript: string; permission: boolean; model: string }) {
    const body = new FormData();
    body.append('file', sound, fileName);
    for (const [k, x] of Object.entries(v)) body.append(k, String(x));
    return this.http.post<SpeechInfo>(`/api/speech/servers/${serverId}/voices`, body);
  }
  deleteVoice(id: string) { return this.http.delete<SpeechInfo>(`/api/speech/voices/${id}`); }
  /** One that wasn't made in Agent HQ, by the server's name for it. */
  deleteServerVoice(serverId: string, name: string) {
    return this.http.delete<SpeechInfo>(`/api/speech/servers/${serverId}/voices/${encodeURIComponent(name)}`);
  }
  spokenMessage(id: string, brief: boolean) {
    return this.http.get<{ voice: string; model: string; parts: string[] }>(`/api/speech/messages/${id}`, { params: { brief } });
  }
  embedder() { return this.http.get<Embedder>('/api/embedder'); }
  deployEmbedder(body: { model: string; cpus: number; memory_gb: number; use_for_memory: boolean }) {
    return this.http.post<Embedder>('/api/embedder', body);
  }
  checkEmbedder() { return this.http.post<Embedder>('/api/embedder/check', {}); }
  restartEmbedder() { return this.http.post<Embedder>('/api/embedder/restart', {}); }
  useEmbedderForMemory() { return this.http.post<Embedder>('/api/embedder/use-for-memory', {}); }
  removeEmbedder(removeModel = false) {
    return this.http.delete<Embedder>('/api/embedder', { params: { remove_model: removeModel } });
  }
  tidyMemories() { return this.http.post<{ groups: number; merged: number; retired: number; model_used: boolean }>('/api/memory/tidy', {}); }

  servers() { return this.http.get<ToolServer[]>('/api/tool-servers'); }
  toolTokens() { return this.http.get<Record<string, { status: string; message?: string }>>('/api/tool-servers/tokens'); }
  saveServer(t: ToolServer): Observable<ToolServer> {
    return t.id ? this.http.put<ToolServer>(`/api/tool-servers/${t.id}`, t)
                : this.http.post<ToolServer>('/api/tool-servers', t);
  }
  deleteServer(id: string) { return this.http.delete(`/api/tool-servers/${id}`); }
  catalog(q: string, cursor: string | null = null) {
    const params: Record<string, string> = { q };
    if (cursor) params['cursor'] = cursor;
    return this.http.get<CatalogPage>('/api/catalog', { params });
  }
  installPackage(body: InstallIn) {
    return this.http.post<{ resource: Resource; server: ToolServer }>('/api/catalog/install', body);
  }
  catalogDraft(entry: CatalogServer, remote = 0) {
    return this.http.post<ToolServer>('/api/catalog/draft', entry, { params: { remote } });
  }

  resources() { return this.http.get<ResourceList>('/api/resources'); }
  createResource(body: { kind: ResourceKind; scope: ResourceScope; description?: string;
                         network_access?: boolean; agent_ids?: string[] }) {
    return this.http.post<Resource>('/api/resources', body);
  }
  updateResource(id: string, body: { scope?: ResourceScope; description?: string; network_access?: boolean;
                                      egress_rules?: string[]; package_env?: Record<string, string>;
                                      package_args?: string[] }) {
    return this.http.put<Resource>(`/api/resources/${id}`, body);
  }
  assignResource(id: string, agentIds: string[]) {
    return this.http.put<Resource>(`/api/resources/${id}/agents`, { agent_ids: agentIds });
  }
  resourceAction(id: string, action: ResourceAction) {
    return this.http.post<Resource>(`/api/resources/${id}/${action}`, {});
  }
  deleteResource(id: string, removeData = false) {
    return this.http.delete(`/api/resources/${id}`, { params: { remove_data: removeData } });
  }
  detachResource(id: string) { return this.http.post(`/api/resources/${id}/detach`, {}); }
  egressNetwork() { return this.http.get<EgressNetwork>('/api/resources/network'); }
  setEgressDefaults(defaults: string[]) { return this.http.put<EgressNetwork>('/api/resources/network', { defaults }); }
  blockedRequests(id: string) { return this.http.get<BlockedRequest[]>(`/api/resources/${id}/blocked`); }
  allowEgress(id: string, rule: string) { return this.http.post<Resource>(`/api/resources/${id}/allow`, { rule }); }
  adoptResources() { return this.http.post<Resource[]>('/api/resources/adopt', {}); }
  labOverview() { return this.http.get<LabOverview>('/api/lab'); }
  createLab(body: LabInstanceIn) { return this.http.post<Resource>('/api/lab/instances', body); }
  updateLab(id: string, body: { integrations?: string[]; access?: LabAccess; env?: Record<string, string> }) {
    return this.http.put<Resource>(`/api/lab/instances/${id}`, body);
  }
  labStarter() { return this.http.post<Resource[]>('/api/lab/starter', {}); }
  saveLabSetup(body: { inventory?: string; ca_pem?: string; known_hosts?: string }) {
    return this.http.put<LabSetupReply>('/api/lab/setup', body);
  }
  labSshKey(replace = false) { return this.http.post<LabSetupReply>('/api/lab/setup/ssh-key', { replace }); }
  labScan(targets?: string[]) { return this.http.post<{ results: HostKey[] }>('/api/lab/setup/scan', { targets: targets ?? null }); }
  labTrust(lines: string[]) { return this.http.post<LabSetupReply>('/api/lab/setup/trust', { lines }); }
  probeServer(id: string) {
    return this.http.get<ProbedTool[]>(`/api/tool-servers/${id}/tools`);
  }

  toolApprovals(status?: string) {
    return this.http.get<ToolApproval[]>('/api/tool-approvals', { params: status ? { status } : {} });
  }
  toolApproval(id: string) { return this.http.get<ToolApproval>(`/api/tool-approvals/${id}`); }
  decideApproval(id: string, approve: boolean, note = '', remember_minutes = 0) {
    return this.http.post<ToolApproval>(`/api/tool-approvals/${id}/decide`, { approve, note, remember_minutes });
  }
  inboxCount() { return this.http.get<InboxCount>('/api/inbox/count'); }

  board(doneDays = 14) { return this.http.get<Board>('/api/board', { params: { done_days: doneDays } }); }
  goal(id: string) { return this.http.get<GoalDetail>(`/api/work-items/${id}`); }
  goalsNeedingYou() { return this.http.get<Goal[]>('/api/work-items/attention'); }
  createGoal(g: GoalIn) { return this.http.post<GoalDetail>('/api/work-items', g); }
  updateGoal(id: string, patch: Partial<Pick<Goal, 'title' | 'objective' | 'done_criteria' | 'priority' | 'owner_agent_id'>> & { limits?: Partial<GoalLimits> }) {
    return this.http.patch<GoalDetail>(`/api/work-items/${id}`, patch);
  }
  moveGoal(id: string, status: WorkStatus, position?: number) {
    return this.http.post<GoalDetail>(`/api/work-items/${id}/move`, { status, position });
  }
  reviewGoal(id: string, approve: boolean, note = '') {
    return this.http.post<GoalDetail>(`/api/work-items/${id}/review`, { approve, note });
  }
  decideGoalProposal(id: string, approve: boolean, ready = false, note = '') {
    return this.http.post<GoalDetail>(`/api/work-items/${id}/proposal`, { approve, ready, note });
  }
  addGoalAction(id: string, title: string, details = '') {
    return this.http.post<GoalDetail>(`/api/work-items/${id}/actions`, { title, details });
  }
  setGoalAction(id: string, actionId: string, status: WorkStatus, result = '') {
    return this.http.patch<GoalDetail>(`/api/work-items/${id}/actions/${actionId}`, { status, result });
  }
  addGoalNote(id: string, text: string) { return this.http.post<GoalDetail>(`/api/work-items/${id}/notes`, { text }); }
  profile() { return this.http.get<Profile>('/api/profile'); }
  saveProfile(x: Partial<Profile>) { return this.http.put<Profile>('/api/profile', x); }
  profileProposals(status?: string) { return this.http.get<ProfileProposal[]>('/api/profile-proposals', { params: status ? { status } : {} }); }
  knowledgeProposals(status?: string) { return this.http.get<KnowledgeProposal[]>('/api/knowledge-proposals', { params: status ? { status } : {} }); }
  knowledgeProposal(id: string) { return this.http.get<KnowledgeProposal>(`/api/knowledge-proposals/${id}`); }
  decideKnowledgeProposal(id: string, d: { approve: boolean; note?: string; title?: string; text?: string;
                                            collection_id?: string; replace_doc_id?: string }) {
    return this.http.post<KnowledgeProposal>(`/api/knowledge-proposals/${id}/decide`, d);
  }
  profileProposal(id: string) { return this.http.get<ProfileProposal>(`/api/profile-proposals/${id}`); }
  decideProfileProposal(id: string, d: { approve: boolean; note?: string; text?: string }) {
    return this.http.post<ProfileProposal>(`/api/profile-proposals/${id}/decide`, d);
  }

  skills(status: 'active' | 'archived' | 'all' = 'active', staleOnly = false) {
    return this.http.get<Skill[]>('/api/skills', { params: { status, stale: staleOnly } });
  }
  skill(id: string) { return this.http.get<Skill>(`/api/skills/${id}`); }
  saveSkill(k: Skill) {
    const body = { name: k.name, title: k.title, when_to_use: k.when_to_use, body: k.body, tools: k.tools,
      script: k.script || null, scope: k.scope, agent_id: k.agent_id, note: k.note ?? '' };
    return k.id ? this.http.put<Skill>(`/api/skills/${k.id}`, body) : this.http.post<Skill>('/api/skills', body);
  }
  archiveSkill(id: string, reason = '') { return this.http.post<Skill>(`/api/skills/${id}/archive`, { reason }); }
  restoreSkill(id: string) { return this.http.post<Skill>(`/api/skills/${id}/restore`, {}); }
  skillExportUrl(id: string, format: '' | 'md' | 'zip' = '') { return `/api/skills/${id}/export` + (format ? `?format=${format}` : ''); }
  skillsExportUrl(status: 'active' | 'archived' | 'all' = 'active') { return `/api/skills/export?status=${status}`; }
  skillFile(id: string, path: string) {
    return this.http.get<{ path: string; content?: string; note?: string }>(`/api/skills/${id}/files`, { params: { path } });
  }
  /** Files with their relative paths (a folder, zips or a lone SKILL.md). */
  importSkillFiles(files: { file: File; path: string }[], scope: 'team' | 'agent', agentId: string | null) {
    const form = new FormData();
    for (const f of files) form.append('files', f.file, f.path.split('/').pop() || f.file.name);
    form.append('paths', JSON.stringify(files.map(f => f.path)));
    form.append('scope', scope);
    if (agentId) form.append('agent_id', agentId);
    return this.http.post<SkillImport>('/api/skills/import', form);
  }
  importSkillText(text: string, scope: 'team' | 'agent', agentId: string | null) {
    return this.http.post<SkillImport>('/api/skills/import/text', { text, scope, agent_id: agentId });
  }
  importSkillGit(d: { url: string; branch?: string; path?: string; username?: string; token?: string; scope: 'team' | 'agent'; agent_id: string | null }) {
    return this.http.post<SkillImport>('/api/skills/import/git', d);
  }
  skillUpkeep() { return this.http.get<SkillUpkeep>('/api/skills/upkeep'); }
  saveSkillUpkeep(s: SkillUpkeepSettings) { return this.http.put<SkillUpkeep>('/api/skills/upkeep', s); }
  skillReviews(limit = 20) { return this.http.get<SkillReview[]>('/api/skills/reviews', { params: { limit } }); }
  runSkillReview() { return this.http.post<SkillReview>('/api/skills/reviews', {}); }
  rollbackSkill(id: string, version: number) { return this.http.post<Skill>(`/api/skills/${id}/rollback`, { version }); }
  skillProposals(status?: string) {
    return this.http.get<SkillProposal[]>('/api/skill-proposals', { params: status ? { status } : {} });
  }
  skillProposal(id: string) { return this.http.get<SkillProposal>(`/api/skill-proposals/${id}`); }
  decideSkillProposal(id: string, d: { approve: boolean; note?: string; title?: string; when_to_use?: string; body?: string; scope?: string }) {
    return this.http.post<SkillProposal>(`/api/skill-proposals/${id}/decide`, d);
  }

  rateMessage(id: string, rating: 'up' | 'down' | null, comment = '') {
    return this.http.post<{ id: string; feedback: MessageFeedback | null }>(`/api/messages/${id}/feedback`, { rating, comment });
  }
  rateLesson(messageId: string, memoryId: string, rating: 'up' | 'down' | null) {
    return this.http.post<{ id: string; lesson_ratings: Record<string, 'up' | 'down'> }>(
      `/api/messages/${messageId}/lessons/${memoryId}/rating`, { rating });
  }
  learningSettings() { return this.http.get<LearningSettings>('/api/learning/settings'); }
  saveLearningSettings(x: LearningSettings) { return this.http.put<LearningSettings>('/api/learning/settings', x); }
  reflections(limit = 50) { return this.http.get<ReflectionLog>('/api/learning/reflections', { params: { limit } }); }
  runReflection(id: string) { return this.http.post(`/api/learning/reflections/${id}/run`, {}); }
  cancelReflection(id: string) { return this.http.delete(`/api/learning/reflections/${id}`); }

  knowledgeSettings() { return this.http.get<KnowledgeSettings>('/api/knowledge/settings'); }
  saveKnowledgeSettings(x: KnowledgeSettings) { return this.http.put<KnowledgeSettings>('/api/knowledge/settings', x); }
  collections() { return this.http.get<KnowledgeCollection[]>('/api/knowledge/collections'); }
  createCollection(c: Partial<KnowledgeCollection>) { return this.http.post<KnowledgeCollection>('/api/knowledge/collections', c); }
  updateCollection(c: KnowledgeCollection) { return this.http.put<KnowledgeCollection>(`/api/knowledge/collections/${c.id}`, c); }
  deleteCollection(id: string) { return this.http.delete(`/api/knowledge/collections/${id}`); }
  sources(collectionId: string) { return this.http.get<KnowledgeSource[]>(`/api/knowledge/collections/${collectionId}/sources`); }
  createSource(collectionId: string, x: Partial<KnowledgeSource>) {
    return this.http.post<KnowledgeSource>(`/api/knowledge/collections/${collectionId}/sources`, x);
  }
  updateSource(x: Partial<KnowledgeSource> & { id: string }) { return this.http.put<KnowledgeSource>(`/api/knowledge/sources/${x.id}`, x); }
  deleteSource(id: string) { return this.http.delete(`/api/knowledge/sources/${id}`); }
  reindexSource(id: string, full = false) { return this.http.post(`/api/knowledge/sources/${id}/reindex`, {}, { params: { full } }); }
  uploadKnowledge(sourceId: string, files: File[]) {
    const form = new FormData();
    for (const f of files) form.append('files', f, f.name);
    return this.http.post<{ added: { id: string; title: string; path: string }[]; errors: string[] }>(
      `/api/knowledge/sources/${sourceId}/files`, form);
  }
  knowledgeDocs(collectionId: string, q = '', limit = 200) {
    return this.http.get<{ total: number; docs: KnowledgeDoc[] }>(`/api/knowledge/collections/${collectionId}/docs`, { params: { q, limit } });
  }
  knowledgeDoc(id: string) { return this.http.get<KnowledgeDoc>(`/api/knowledge/docs/${id}`); }
  deleteKnowledgeDoc(id: string) { return this.http.delete(`/api/knowledge/docs/${id}`); }
  searchKnowledge(q: string, opts: { collection_id?: string; agent_id?: string } = {}) {
    const params: Record<string, string> = { q };
    if (opts.collection_id) params['collection_id'] = opts.collection_id;
    if (opts.agent_id) params['agent_id'] = opts.agent_id;
    return this.http.get<{ results: KnowledgeHit[]; min_score: number }>('/api/knowledge/search', { params });
  }
  proposeSkillsFromDoc(docId: string, agentId: string) {
    return this.http.post<{ summary: string; proposals: { proposal_id: string; name: string; status: string }[]; notes: string[]; model: string }>(
      `/api/knowledge/docs/${docId}/propose-skills`, { agent_id: agentId });
  }

  evalSettings() { return this.http.get<EvalSettings>('/api/evals/settings'); }
  saveEvalSettings(x: EvalSettings) { return this.http.put<EvalSettings>('/api/evals/settings', x); }
  evalCases(status?: string) {
    return this.http.get<{ cases: EvalCase[]; counts: Record<string, number> }>('/api/evals/cases', { params: status ? { status } : {} });
  }
  evalCase(id: string) { return this.http.get<EvalCase>(`/api/evals/cases/${id}`); }
  createEvalCase(c: Partial<EvalCase>) { return this.http.post<EvalCase>('/api/evals/cases', c); }
  saveEvalCase(c: EvalCase) { return this.http.put<EvalCase>(`/api/evals/cases/${c.id}`, c); }
  deleteEvalCase(id: string) { return this.http.delete(`/api/evals/cases/${id}`); }
  caseFromMessage(messageId: string) { return this.http.post<EvalCase>('/api/evals/cases/from-message', { message_id: messageId }); }
  startEvalRun(body: { case_ids?: string[]; agent_id?: string; label?: string }) { return this.http.post<EvalRun>('/api/evals/runs', body); }
  evalRuns(limit = 50) { return this.http.get<EvalRun[]>('/api/evals/runs', { params: { limit } }); }
  evalRun(id: string) { return this.http.get<EvalRun>(`/api/evals/runs/${id}`); }

  systemSettings() { return this.http.get<SettingTab[]>('/api/system/settings'); }
  saveSystemSettings(x: Record<string, SettingValue | null>) { return this.http.put<SettingTab[]>('/api/system/settings', x); }
  agentContext(id: string) { return this.http.get<AgentContextInfo>(`/api/agents/${id}/context`); }
  thinkingSupport(providerId: string | null, model: string) {
    const params: Record<string, string> = { model };
    if (providerId) params['provider_id'] = providerId;
    return this.http.get<ThinkingSupport>('/api/agents/thinking-support', { params });
  }

  subscriptions() { return this.http.get<Subscription[]>('/api/subscriptions'); }
  saveSubscription(x: Subscription): Observable<Subscription> {
    return x.id ? this.http.put<Subscription>(`/api/subscriptions/${x.id}`, x)
                : this.http.post<Subscription>('/api/subscriptions', x);
  }
  deleteSubscription(id: string) { return this.http.delete(`/api/subscriptions/${id}`); }
  testEvent(topic: string, payload: string) {
    return this.http.post<{ queued_jobs: string[]; outcomes: EventOutcome[] }>('/api/subscriptions/test', { topic, payload });
  }

  webhooks() { return this.http.get<Webhook[]>('/api/webhooks'); }
  saveWebhook(x: Webhook): Observable<Webhook> {
    return x.id ? this.http.put<Webhook>(`/api/webhooks/${x.id}`, x)
                : this.http.post<Webhook>('/api/webhooks', x);
  }
  deleteWebhook(id: string) { return this.http.delete(`/api/webhooks/${id}`); }
  rotateWebhook(id: string) { return this.http.post<Webhook>(`/api/webhooks/${id}/rotate`, {}); }
  webhookSettings() { return this.http.get<WebhookSettings>('/api/webhooks/settings'); }
  hookDeliveries(id: string, limit = 50) {
    return this.http.get<DeliverySummary[]>(`/api/webhooks/${id}/deliveries`, { params: { limit } });
  }
  recentDeliveries(topic_filter = '', with_body = false, limit = 20) {
    return this.http.get<DeliverySummary[]>('/api/webhooks/deliveries', { params: { topic_filter, with_body, limit } });
  }
  delivery(id: string) { return this.http.get<DeliveryDetail>(`/api/webhooks/deliveries/${id}`); }
  sendHookTest(id: string, event: string, body: string, respect_cooldown: boolean) {
    return this.http.post<DeliveryReply>(`/api/webhooks/${id}/test`, { event, body, respect_cooldown });
  }
  replayDelivery(id: string, respect_cooldown: boolean) {
    return this.http.post<DeliveryReply>(`/api/webhooks/deliveries/${id}/replay`, { respect_cooldown });
  }
  previewTemplate(prompt_template: string, topic: string, payload: string) {
    return this.http.post<{ prompt: string; missing: string[] }>('/api/subscriptions/preview', { prompt_template, topic, payload });
  }

  subagentRequests(status?: string) {
    return this.http.get<SubagentRequest[]>('/api/subagent-requests', { params: status ? { status } : {} });
  }
  subagentRequest(id: string) { return this.http.get<SubagentRequest>(`/api/subagent-requests/${id}`); }
  pendingRequests() { return this.http.get<{ pending: number }>('/api/subagent-requests/pending-count'); }
  decideRequest(id: string, d: Decision) {
    return this.http.post<SubagentRequest>(`/api/subagent-requests/${id}/decide`, d);
  }
  noticeTypes() { return this.http.get<NoticeTypes>('/api/notifications/types'); }
  noticeSettings() { return this.http.get<NoticeSettings>('/api/notifications/settings'); }
  saveNoticeSettings(x: NoticeSettings) { return this.http.put<NoticeSettings>('/api/notifications/settings', x); }
  channels() { return this.http.get<NotifyChannel[]>('/api/notifications/channels'); }
  saveChannel(x: NotifyChannel): Observable<NotifyChannel> {
    return x.id ? this.http.put<NotifyChannel>(`/api/notifications/channels/${x.id}`, x)
                : this.http.post<NotifyChannel>('/api/notifications/channels', x);
  }
  deleteChannel(id: string) { return this.http.delete(`/api/notifications/channels/${id}`); }
  pairChannel(id: string) { return this.http.post<PairingCode>(`/api/notifications/channels/${id}/pair`, {}); }
  unpair(id: string, userId: string) { return this.http.delete(`/api/notifications/channels/${id}/paired/${userId}`); }
  removeTopic(id: string, chatId: string, topicId: string) {
    return this.http.delete(`/api/notifications/channels/${id}/topics/${encodeURIComponent(chatId)}/${encodeURIComponent(topicId)}`);
  }
  testChannel(id: string) { return this.http.post<{ sent: boolean }>(`/api/notifications/channels/${id}/test`, {}); }
  channelLog(id: string) { return this.http.get<ChannelLogRow[]>(`/api/notifications/channels/${id}/log`); }
  subagentCaps() { return this.http.get<SubagentCaps>('/api/settings/subagents'); }
  saveSubagentCaps(c: SubagentCaps) { return this.http.put<SubagentCaps>('/api/settings/subagents', c); }
  liveSubagents() { return this.http.get<LiveSubagents>('/api/subagents/live'); }
  usage(days: number) { return this.http.get<UsageReport>('/api/usage', { params: { days } }); }
  budgetReport(days: number) { return this.http.get<BudgetReport>('/api/budgets/report', { params: { days } }); }
  budgetTargets() { return this.http.get<BudgetTargets>('/api/budgets/targets'); }
  saveBudget(b: BudgetIn) {
    return b.id ? this.http.put<BudgetStatus>(`/api/budgets/${b.id}`, b) : this.http.post<BudgetStatus>('/api/budgets', b);
  }
  deleteBudget(id: string) { return this.http.delete<void>(`/api/budgets/${id}`); }
  budgetSettings() { return this.http.get<BudgetSettings>('/api/budgets/settings'); }
  saveBudgetSettings(v: Partial<BudgetSettings>) { return this.http.put<BudgetSettings>('/api/budgets/settings', v); }
  refreshPrices() { return this.http.post<PriceInfo>('/api/budgets/prices/refresh', {}); }
  sentryFindings(params: { status?: string; severity?: string; rule?: string; limit?: number }) {
    return this.http.get<{ findings: SentryFinding[]; open: Partial<Record<SentrySeverity, number>> }>(
      '/api/sentry/findings', { params: params as Record<string, string | number> });
  }
  setSentryFindingStatus(id: number, status: SentryFinding['status'], note = '') {
    return this.http.post<SentryFinding>(`/api/sentry/findings/${id}/status`, { status, note });
  }
  sentrySettings() { return this.http.get<SentrySettings>('/api/sentry/settings'); }
  saveSentrySettings(v: SentrySettingsIn) { return this.http.put<SentrySettings>('/api/sentry/settings', v); }
  sentryService() { return this.http.get<SentryService>('/api/sentry/service'); }
  runSentry(v: SentryServiceIn) { return this.http.put<SentryService>('/api/sentry/service', v); }
  restartSentry(v: { password?: string; code?: string }) {
    return this.http.post<SentryService>('/api/sentry/service/restart', v);
  }
  stopSentry(v: { password?: string; code?: string }) {
    return this.http.post<SentryService>('/api/sentry/service/stop', v);
  }
  sentryChats(telegram_token: string) {
    return this.http.post<{ chats: { id: number; type: string; name: string }[] }>('/api/sentry/service/chats', { telegram_token });
  }
  sentrySummary() { return this.http.get<{ open: Partial<Record<SentrySeverity, number>> }>('/api/sentry/summary'); }
  activity(window: number) { return this.http.get<ActivitySnapshot>('/api/activity', { params: { window } }); }

  workers() { return this.http.get<WorkerInfo[]>('/api/system/workers'); }
  queues() { return this.http.get<QueueInfo[]>('/api/system/queues'); }
  status() { return this.http.get<SystemStatus>('/api/system/status'); }

  threads() { return this.http.get<Thread[]>('/api/threads'); }
  createThread(agent_id: string) { return this.http.post<Thread>('/api/threads', { agent_id }); }
  deleteThread(id: string) { return this.http.delete<void>(`/api/threads/${id}`); }
  /** A conversation's next actions (Valkey only; kept a day after each request). */
  threadPlans(threadId: string) { return this.http.get<Plan[]>(`/api/threads/${threadId}/plans`); }
  /** A job's scratch-pad notes while they're kept (Valkey only; they expire). */
  jobNotes(jobId: string) { return this.http.get<JobNotes>(`/api/jobs/${jobId}/notes`); }
  /** Save a job's notes as a Markdown file on its delegation card. */
  keepNotes(jobId: string) { return this.http.post<Attachment>(`/api/jobs/${jobId}/notes/keep`, {}); }
  addMember(threadId: string, agent_id: string) {
    return this.http.post<Thread>(`/api/threads/${threadId}/members`, { agent_id });
  }
  removeMember(threadId: string, agentId: string) {
    return this.http.delete<Thread>(`/api/threads/${threadId}/members/${agentId}`);
  }
  setLead(threadId: string, agent_id: string) {
    return this.http.put<Thread>(`/api/threads/${threadId}/lead`, { agent_id });
  }
  /** The goal whose huddle this is (null: an ordinary chat or huddle). */
  threadGoal(threadId: string) {
    return this.http.get<{ goal_id: string | null }>(`/api/threads/${threadId}/goal`);
  }
  setRouting(threadId: string, routing: HuddleRouting) {
    return this.http.put<Thread>(`/api/threads/${threadId}/routing`, { routing });
  }
  messages(threadId: string) { return this.http.get<Message[]>(`/api/threads/${threadId}/messages`); }
  /** `now`: if the agent is working, interrupt it instead of waiting for its next action. */
  send(threadId: string, content: string, attachmentIds: string[] = [], now = false, replyTo: string | null = null, voice = false, over = '') {
    return this.http.post<{ accepted: boolean; job_id: string; agent_id: string; thread: Thread }>(
      `/api/threads/${threadId}/messages`, { content, attachment_ids: attachmentIds, now, reply_to: replyTo, ...(voice ? { voice } : {}), ...(over ? { over } : {}) });
  }
  /** Send now for a message that's waiting for the agent's next action. */
  sendNow(threadId: string, messageId: string) {
    return this.http.post<{ interrupting: boolean }>(`/api/threads/${threadId}/messages/${messageId}/now`, {});
  }
  /** Write to an agent working on a delegated task. */
  steerJob(jobId: string, content: string, now = false) {
    return this.http.post<Message>(`/api/jobs/${jobId}/messages`, { content, now });
  }
  uploadAttachments(threadId: string, files: File[]) {
    const form = new FormData();
    for (const f of files) form.append('files', f, f.name);
    return this.http.post<Attachment[]>(`/api/threads/${threadId}/attachments`, form);
  }
  removeAttachment(id: string) { return this.http.delete(`/api/attachments/${id}`); }
  /** A text file's contents, for previewing it in the chat. */
  attachmentText(id: string) { return this.http.get(attachmentUrl(id), { responseType: 'text' }); }
  jobs(threadId: string) { return this.http.get<Job[]>(`/api/threads/${threadId}/jobs`); }
  /** Stop the conversation's running turn and everything it delegated. */
  stop(threadId: string) {
    return this.http.post<{ stopped: number; job_ids: string[] }>(`/api/threads/${threadId}/stop`, {});
  }

  events(threadId: string): Observable<HqEvent> {
    return new Observable<HqEvent>(sub => {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      let ws: WebSocket | null = null;
      let closed = false;
      // Opening replays recent activity; a reconnect resumes after the last event seen,
      // so a dropped connection neither loses nor repeats events.
      let lastEid = '';
      const open = () => {
        const after = lastEid ? `?after=${encodeURIComponent(lastEid)}` : '';
        ws = new WebSocket(`${proto}://${location.host}/ws/threads/${threadId}${after}`);
        ws.onmessage = e => {
          const ev = JSON.parse(e.data);
          if (ev.eid) lastEid = ev.eid;
          if (ev.type !== 'ping') sub.next(ev);
        };
        ws.onclose = () => { if (!closed) setTimeout(open, 2000); };
      };
      open();
      return () => { closed = true; ws?.close(); };
    });
  }
}

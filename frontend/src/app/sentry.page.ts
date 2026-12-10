import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { DatePipe, JsonPipe, NgTemplateOutlet } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { Api, SentryFinding, SentryService, SentrySettings, SentrySeverity } from './api.service';
import { Session } from './session';

const THRESHOLD_LABELS: Record<string, string> = {
  cooldown_minutes: 'Count repeats on the open finding for (minutes)',
  repeat_critical_minutes: 'Repeat critical alerts until acknowledged, every (minutes)',
  reroute_window_minutes: 'R3: look for a reroute within (minutes) of a refusal',
  no_rule_cooldown_hours: 'R6 and "runs without a token": raise again after (hours)',
  delegation_loop_count: 'R8: hand-offs back and forth between two agents',
  delegation_storm_count: 'R8: delegations in one conversation',
  delegation_window_minutes: 'R8: within (minutes)',
  egress_new_host_days: 'R9: a host not used for this long is new (days)',
  egress_learning_hours: 'R9: learn what is normal first for (hours)',
  egress_mb_out: 'R9: one connection sending more than (MB)',
  spend_multiplier: "R10: an hour above this many times the agent's usual busy hour",
  spend_min_tokens: 'R10: and above (tokens)',
  retry_count: 'R11: the same failing call this many times',
  retry_window_minutes: 'R11: within (minutes)',
  daily_digest_hour: 'Daily digest of low findings at (hour, 0-23)',
};

/** Reports → Sentry: what the sentry caught, and its settings (docs/sentry.md). The sentry
 *  runs on its own and alerts you on its own Telegram bot; this page only reads its findings,
 *  marks them, and changes its settings (with your password or 2FA code). */
@Component({
  selector: 'hq-sentry',
  imports: [FormsModule, DatePipe, JsonPipe, NgTemplateOutlet, RouterLink],
  template: `
  <div class="editor wide">
    <div class="inline head-row">
      <h2>Sentry</h2>
      @if (settings(); as st) {
        <span class="pill" [class.done]="st.enabled && alive()" [class.failed]="service()?.enabled && !alive()">
          {{ !service()?.enabled ? 'not running' : !alive() ? 'not reporting' : st.enabled ? 'watching' : 'rules off' }}</span>
      }
      <span class="spacer"></span>
      <select [ngModel]="statusFilter()" (ngModelChange)="statusFilter.set($event); load()">
        <option value="open">Open</option><option value="acknowledged">Acknowledged</option>
        <option value="false_positive">False positives</option><option value="">All</option>
      </select>
      <select [ngModel]="severityFilter()" (ngModelChange)="severityFilter.set($event); load()">
        <option value="">Any severity</option>
        @for (s of severities; track s) { <option [value]="s">{{ s }}</option> }
      </select>
      <button class="ghost" (click)="showSettings.set(!showSettings())">{{ showSettings() ? 'Hide settings' : 'Settings' }}</button>
    </div>
    <p class="hint inline-hint">An independent watcher that reports to you alone: it reads what the agents do with a
      read-only database account, applies plain rules, and alerts you on a Telegram bot of its own. No agent can see,
      call or change it. Acknowledge a finding here or from the alert.</p>


    @if (service(); as sv) {
      <section class="sentry-run">
        <div class="inline">
          <b>Running it</b>
          <span class="pill" [class.done]="sv.status === 'running'" [class.failed]="sv.status === 'error' || sv.status === 'unhealthy'">
            {{ statusWord(sv.status) }}</span>
          @if (sv.message) { <span class="muted small">{{ sv.message }}</span> }
          <span class="spacer"></span>
          @if (sv.enabled && !editing()) {
            <button class="ghost mini" (click)="editRun()">Change</button>
            <button class="ghost mini" (click)="runAction('restart')">Restart</button>
            <button class="ghost mini danger" (click)="runAction('stop')">Stop the sentry</button>
          }
        </div>
        @if (sv.error) { <p class="bad">{{ sv.error }}</p> }
        @if (sv.log_tail && (sv.status === 'unhealthy' || sv.status === 'error')) {
          <details><summary>Its log</summary><pre>{{ sv.log_tail }}</pre></details> }
        @if (!sv.docker) {
          <p class="bad">Agent HQ has no Docker access, so it can't run the sentry: start the docker-proxy service
            and set AHQ_DOCKER_URL (see the desktops and workbenches guide).</p>
        } @else if (!sv.postgres) {
          <p class="bad">The sentry needs Agent HQ on Postgres: it reads with a database account of its own.</p>
        } @else if (!sv.enabled || editing()) {
          <form class="run-form" (ngSubmit)="startRun()">
            @if (!sv.enabled) {
              <p class="hint">Agent HQ starts the sentry in a container of its own, with a read-only database account
                it creates for it, and keeps it running. It alerts you on a Telegram bot of its own: make one with
                &#64;BotFather (/newbot), not the bot Agent HQ uses, and send it any message.</p>
            }
            <label>Telegram bot token
              <input name="tgtoken" type="password" [(ngModel)]="run.telegram_token" autocomplete="off"
                [placeholder]="sv.telegram_token_set ? 'saved (leave blank to keep it)' : '123456789:AA...'"></label>
            <div class="inline">
              <label class="grow">Your chat ID<input name="tgchat" [(ngModel)]="run.telegram_chat" inputmode="numeric"></label>
              <button type="button" class="ghost" (click)="findChats()">Find my chat</button>
            </div>
            @if (chats().length) {
              <div class="chats">
                @for (c of chats(); track c.id) {
                  <button type="button" class="mini" [class.ghost]="run.telegram_chat !== '' + c.id"
                    (click)="run.telegram_chat = '' + c.id">{{ c.name || c.id }} ({{ c.type }})</button>
                }
              </div>
            }
            <label>Agent HQ's address, for links in alerts<input name="link" [(ngModel)]="run.link"></label>
            <div class="inline">
              <label>Health and metrics port<input name="port" type="number" min="1" max="65535" [(ngModel)]="run.port"></label>
              <label>Reachable from<select name="bind" [(ngModel)]="run.bind">
                <option value="0.0.0.0">your network (for Prometheus or Zabbix)</option>
                <option value="127.0.0.1">this host only</option></select></label>
            </div>
            <details><summary>Database (advanced)</summary>
              <label>The database's address as the sentry reaches it <small>blank: the same as Agent HQ's</small>
                <input name="dbhost" [(ngModel)]="run.db_host" placeholder="db.home.arpa:5432"></label>
              <label>Database password <small>only if you created the ahq_sentry role by hand (deploy/sentry/roles.sql)</small>
                <input name="dbpw" type="password" [(ngModel)]="run.db_password" autocomplete="off"></label>
            </details>
            <ng-container *ngTemplateOutlet="confirm"></ng-container>
            @if (runError()) { <p class="bad">{{ runError() }}</p> }
            <div class="inline">
              <button type="submit" [disabled]="busy()">{{ sv.enabled ? 'Save and restart it' : 'Start the sentry' }}</button>
              @if (editing()) { <button type="button" class="ghost" (click)="editing.set(false)">Cancel</button> }
            </div>
          </form>
        } @else if (asking()) {
          <form class="run-form" (ngSubmit)="confirmAction()">
            <p>{{ asking() === 'stop' ? 'Stop the sentry? Its findings and settings stay, but nothing is watched until you start it again.' : 'Restart the sentry?' }}</p>
            <ng-container *ngTemplateOutlet="confirm"></ng-container>
            @if (runError()) { <p class="bad">{{ runError() }}</p> }
            <div class="inline"><button type="submit" [class.danger]="asking() === 'stop'" [disabled]="busy()">
              {{ asking() === 'stop' ? 'Stop it' : 'Restart it' }}</button>
              <button type="button" class="ghost" (click)="asking.set(null)">Cancel</button></div>
          </form>
        } @else {
          <p class="muted small">Health on port {{ sv.port }} ({{ sv.bind === '127.0.0.1' ? 'this host only' : 'your network' }}):
            /healthz and /metrics, for Prometheus or Zabbix to watch. Alerts go to chat {{ sv.telegram_chat }}.</p>
        }
      </section>
    }
    <ng-template #confirm>
      @if (session.user()?.totp_enabled) {
        <label>Your 2FA code<input name="ccode" [(ngModel)]="code" autocomplete="one-time-code" inputmode="numeric" required></label>
      } @else {
        <label>Your password<input name="cpw" type="password" [(ngModel)]="password" autocomplete="current-password" required></label>
      }
    </ng-template>
    @if (settings(); as st) {
      <div class="cards">
        @for (s of severities; track s) {
          <div class="card sev-card" [class]="s"><span class="k">Open {{ s }}</span><b>{{ open()[s] ?? 0 }}</b></div>
        }
        <div class="card">
          <span class="k">Last heard from</span>
          <b>{{ st.heartbeat_at ? (st.heartbeat_at | date:'MMM d, h:mm:ss a') : 'never' }}</b>
          @if (st.heartbeat; as hb) {
            <span class="muted small">Telegram {{ hb.telegram.configured ? (hb.telegram.ok === false ? 'failing: ' + hb.telegram.last_error : 'set up') : 'not set up' }}
              · findings {{ hb.integrity ? 'signed' : 'unsigned (no AHQ_SENTRY_KEY)' }}
              · tool server reports {{ hb.report_dir ? 'read' : 'not mounted' }}</span>
          } @else { <span class="muted small">The sentry hasn't run yet: start it above.</span> }
        </div>
      </div>
    }

    @if (showSettings() && draft(); as d) {
      <form class="sentry-settings" (ngSubmit)="save()">
        <h3>Settings <small class="muted">version {{ settings()?.version }}@if (settings()?.updated_by) {, by {{ settings()?.updated_by }}
          {{ settings()?.updated_at | date:'MMM d, h:mm a' }}}</small></h3>
        <label class="check"><input type="checkbox" name="enabled" [(ngModel)]="d.enabled"> Sentry on
          <small class="muted">(off: it still watches its own settings and findings, and tells you it's off)</small></label>
        <table class="grid">
          <tr><th>Rule</th><th>On</th><th>Severity</th></tr>
          @for (r of settings()!.rules; track r.id) {
            <tr><td><b>{{ r.id }}</b> {{ r.title }}<div class="muted small">{{ r.about }}</div></td>
              <td><input type="checkbox" [name]="'on-' + r.id" [(ngModel)]="d.rules[r.id].enabled" [disabled]="r.locked"></td>
              <td><select [name]="'sev-' + r.id" [(ngModel)]="d.rules[r.id].severity" [disabled]="r.locked">
                @for (s of severities; track s) { <option [value]="s">{{ s }}{{ s === r.default_severity ? ' (default)' : '' }}</option> }
              </select>@if (r.locked) { <div class="muted small">always on, always critical</div> }</td></tr>
          }
        </table>
        <p class="hint">Critical and high findings alert you at once. Medium ones come in an hourly digest, low ones in a daily one, on the same Telegram chat.</p>
        <div class="thresholds">
          @for (k of thresholdKeys(); track k) {
            <label>{{ label(k) }}<input type="number" min="0" [name]="'th-' + k" [(ngModel)]="d.thresholds[k]"></label>
          }
        </div>
        @if (session.user()?.totp_enabled) {
          <label>Your 2FA code <small>to change the sentry's settings</small>
            <input name="code" [(ngModel)]="code" autocomplete="one-time-code" inputmode="numeric" required></label>
        } @else {
          <label>Your password <small>to change the sentry's settings</small>
            <input name="password" type="password" [(ngModel)]="password" autocomplete="current-password" required></label>
        }
        @if (error()) { <p class="bad">{{ error() }}</p> }
        @if (saved()) { <p class="ok">Saved. The sentry tells you on Telegram that its settings changed.</p> }
        <div class="inline"><button type="submit">Save settings</button>
          <button type="button" class="ghost" (click)="reset()">Undo changes</button></div>
      </form>
    }

    <table class="grid findings">
      <tr><th>Severity</th><th>Finding</th><th>Agent</th><th>When</th><th>Seen</th><th>Status</th></tr>
      @for (f of findings(); track f.id) {
        <tr class="f-row" [class.sel]="openId() === f.id" (click)="toggle(f.id)">
          <td><span class="pill sev" [class]="f.severity">{{ f.severity }}</span></td>
          <td><b>{{ f.rule }}</b> {{ f.title }}<div class="muted small">{{ f.rule_title }} · #{{ f.id }}</div></td>
          <td>{{ f.agent_name || '—' }}</td>
          <td class="muted small">{{ f.created_at | date:'MMM d, h:mm a' }}</td>
          <td>{{ f.count }}×</td>
          <td><span class="pill">{{ f.status.replace('_', ' ') }}</span></td>
        </tr>
        @if (openId() === f.id) {
          <tr class="f-detail"><td colspan="6">
            <p>{{ f.detail }}</p>
            <p class="muted small">First seen {{ f.created_at | date:'MMM d, h:mm:ss a' }} · last seen
              {{ f.last_seen_at | date:'MMM d, h:mm:ss a' }} · alerts sent {{ f.alerts }}
              @if (f.job_id) { · job {{ f.job_id }} }
              @if (f.acknowledged_by) { · {{ f.status.replace('_', ' ') }} by {{ f.acknowledged_by }}
                {{ f.acknowledged_at | date:'MMM d, h:mm a' }} }</p>
            @if (f.thread_id) { <p><a [routerLink]="['/chat', f.thread_id]">Open the conversation</a></p> }
            @if (f.evidence.length) { <details><summary>Evidence ({{ f.evidence.length }})</summary>
              <pre>{{ f.evidence | json }}</pre></details> }
            <div class="inline">
              <input class="note" [(ngModel)]="note" name="note" placeholder="Note (optional)">
              @if (f.status !== 'acknowledged') { <button class="mini" (click)="mark(f, 'acknowledged')">Acknowledge</button> }
              @if (f.status !== 'false_positive') { <button class="mini ghost" (click)="mark(f, 'false_positive')">False positive</button> }
              @if (f.status !== 'open') { <button class="mini ghost" (click)="mark(f, 'open')">Reopen</button> }
            </div>
          </td></tr>
        }
      } @empty { <tr><td colspan="6" class="muted">Nothing here. {{ statusFilter() === 'open' ? 'No open findings.' : '' }}</td></tr> }
    </table>
  </div>
  `,
  styles: [`
    .sev-card.critical b { color: var(--bad); } .sev-card.high b { color: var(--warn); }
    .pill.sev { margin-left: 0; text-transform: capitalize; }
    .pill.sev.critical { color: var(--bad); border-color: var(--bad); font-weight: 600; }
    .pill.sev.high { color: var(--warn); border-color: var(--warn); }
    .f-row { cursor: pointer; } .f-row:hover, .f-row.sel { background: var(--panel); }
    .f-detail td { background: var(--panel); white-space: normal; }
    .f-detail pre { max-height: 260px; overflow: auto; font-size: 12px; }
    .f-detail .note { flex: 1; min-width: 180px; }
    .sentry-settings { border: 1px solid var(--line); border-radius: 8px; padding: 12px 16px; margin: 12px 0; }
    .thresholds { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 8px 16px; margin: 8px 0; }
    .sentry-settings select { min-width: 160px; }
    .sentry-run { border: 1px solid var(--line); border-radius: 8px; padding: 10px 16px; margin: 12px 0; }
    .run-form { margin-top: 8px; display: grid; gap: 8px; max-width: 720px; }
    .run-form .grow { flex: 1; } .chats { display: flex; flex-wrap: wrap; gap: 6px; }
    .sentry-run pre { max-height: 240px; overflow: auto; font-size: 12px; }
    .ok { color: var(--ok); }
  `],
})
export class SentryPage implements OnInit, OnDestroy {
  private api = inject(Api);
  private route = inject(ActivatedRoute);
  session = inject(Session);
  severities: SentrySeverity[] = ['critical', 'high', 'medium', 'low'];

  findings = signal<SentryFinding[]>([]);
  open = signal<Partial<Record<SentrySeverity, number>>>({});
  settings = signal<SentrySettings | null>(null);
  draft = signal<{ enabled: boolean; rules: Record<string, { enabled: boolean; severity: SentrySeverity }>;
                   thresholds: Record<string, number> } | null>(null);
  statusFilter = signal('open');
  severityFilter = signal('');
  openId = signal<number | null>(null);
  showSettings = signal(false);
  error = signal('');
  saved = signal(false);
  note = '';
  password = '';
  code = '';
  private timer: ReturnType<typeof setInterval> | undefined;

  service = signal<SentryService | null>(null);
  editing = signal(false);
  asking = signal<'stop' | 'restart' | null>(null);
  busy = signal(false);
  runError = signal('');
  chats = signal<{ id: number; type: string; name: string }[]>([]);
  run = { telegram_token: '', telegram_chat: '', port: 9810, bind: '0.0.0.0', link: '', db_host: '', db_password: '' };

  thresholdKeys = computed(() => Object.keys(this.settings()?.default_thresholds ?? {}));
  alive = computed(() => {
    const at = this.settings()?.heartbeat_at;
    return !!at && Date.now() - new Date(at).getTime() < 5 * 60 * 1000;
  });

  ngOnInit() {
    const f = Number(this.route.snapshot.queryParamMap.get('finding'));
    if (f) { this.openId.set(f); this.statusFilter.set(''); }
    this.load();
    this.loadSettings();
    this.loadService();
    this.timer = setInterval(() => { this.load(); this.loadSettings(false); this.loadService(); }, 15000);
  }
  ngOnDestroy() { clearInterval(this.timer); }

  loadService() {
    this.api.sentryService().subscribe(sv => {
      const first = !this.service();
      this.service.set(sv);
      if (first) this.fillRun(sv);
    });
  }
  fillRun(sv: SentryService) {
    this.run = { telegram_token: '', telegram_chat: sv.telegram_chat, port: sv.port, bind: sv.bind,
                 link: sv.link || sv.default_link || window.location.origin, db_host: sv.db_host, db_password: '' };
  }
  statusWord(s: string) {
    return ({ off: 'not running', starting: 'starting', running: 'running', unhealthy: 'not reporting in',
              error: 'problem' } as Record<string, string>)[s] ?? s;
  }
  editRun() { const sv = this.service(); if (sv) this.fillRun(sv); this.runError.set(''); this.editing.set(true); }
  private creds() { return { password: this.password || undefined, code: this.code || undefined }; }
  findChats() {
    this.runError.set('');
    this.api.sentryChats(this.run.telegram_token).subscribe({
      next: r => {
        this.chats.set(r.chats);
        if (!r.chats.length) this.runError.set('No chats yet: send the bot any message in Telegram, then try again.');
        else if (r.chats.length === 1) this.run.telegram_chat = '' + r.chats[0].id;
      },
      error: e => this.runError.set(e?.error?.detail ?? 'Could not ask Telegram'),
    });
  }
  startRun() {
    this.busy.set(true); this.runError.set('');
    this.api.runSentry({ ...this.run, ...this.creds() }).subscribe({
      next: sv => { this.service.set(sv); this.editing.set(false); this.password = ''; this.code = '';
                    this.run.telegram_token = ''; this.run.db_password = ''; this.busy.set(false); },
      error: e => { this.runError.set(e?.error?.detail ?? 'Could not start the sentry'); this.busy.set(false); },
    });
  }
  runAction(what: 'stop' | 'restart') { this.runError.set(''); this.asking.set(what); }
  confirmAction() {
    const what = this.asking();
    if (!what) return;
    this.busy.set(true);
    const call = what === 'stop' ? this.api.stopSentry(this.creds()) : this.api.restartSentry(this.creds());
    call.subscribe({
      next: sv => { this.service.set(sv); this.asking.set(null); this.password = ''; this.code = ''; this.busy.set(false); },
      error: e => { this.runError.set(e?.error?.detail ?? 'Could not do that'); this.busy.set(false); },
    });
  }

  load() {
    this.api.sentryFindings({ status: this.statusFilter(), severity: this.severityFilter(), limit: 200 })
      .subscribe(r => { this.findings.set(r.findings); this.open.set(r.open); });
  }
  loadSettings(resetDraft = true) {
    this.api.sentrySettings().subscribe(s => {
      this.settings.set(s);
      if (resetDraft || !this.draft()) this.reset();
    });
  }
  reset() {
    const s = this.settings();
    if (!s) return;
    this.draft.set({
      enabled: s.enabled,
      rules: Object.fromEntries(s.rules.map(r => [r.id, { enabled: r.enabled, severity: r.severity }])),
      thresholds: { ...s.thresholds },
    });
    this.error.set('');
  }
  save() {
    const d = this.draft();
    if (!d) return;
    this.saved.set(false);
    this.api.saveSentrySettings({ ...d, password: this.password || undefined, code: this.code || undefined }).subscribe({
      next: s => { this.settings.set(s); this.reset(); this.password = ''; this.code = ''; this.saved.set(true); },
      error: e => this.error.set(e?.error?.detail ?? 'Could not save the settings'),
    });
  }
  toggle(id: number) { this.openId.set(this.openId() === id ? null : id); this.note = ''; }
  mark(f: SentryFinding, status: SentryFinding['status']) {
    this.api.setSentryFindingStatus(f.id, status, this.note).subscribe(() => { this.note = ''; this.load(); });
  }
  label(k: string) { return THRESHOLD_LABELS[k] ?? k; }
}

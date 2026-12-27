import { Component, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { AgentDef, Api, ChannelLogRow, NoticeRoute, NoticeSettings, NoticeTypes, NotifyChannel, PairingCode } from './api.service';
import { FormSave, Saving, leaveUnsaved } from './saving';

const KIND_LABEL: Record<string, string> = { telegram: 'Telegram', discord: 'Discord', mqtt: 'MQTT' };

function blankRoute(types: string[] = []): NoticeRoute {
  return { types: [...types], agent_ids: [], min_severity: 'info', enabled: true };
}

/** Where requests and alerts reach you (MQTT, Telegram, Discord), which ones, and who may answer. */
@Component({
  selector: 'hq-notifications',
  imports: [FormsModule, DatePipe, RouterLink, FormSave],
  template: `
  <div class="split">
    <aside class="list">
      <div class="list-head"><h2>Channels</h2>
        <select [ngModel]="''" (ngModelChange)="add($event)" name="addkind">
          <option value="">+ New…</option>
          <option value="telegram">Telegram bot</option>
          <option value="discord">Discord bot</option>
          <option value="mqtt">MQTT topic</option>
        </select>
      </div>
      @for (c of channels(); track c.id) {
        <button class="row" [class.active]="draft()?.id === c.id" [class.muted]="!c.enabled" (click)="pick(c)">
          <span class="name">{{ c.name }} <span class="pill">{{ kind(c.kind) }}</span>
            @if (c.last_error) { <span class="pill missing">error</span> }</span>
          <span class="sub">
            @if (c.chat) { {{ c.paired?.length || 0 }} paired · {{ c.decisions_allowed ? 'decisions on' : 'link only' }} }
            @else { {{ c.topic || 'agent-hq/notifications' }} }
          </span>
        </button>
      } @empty { <p class="hint">Get requests and alerts on your phone, and answer them there.</p> }

      <div class="list-head"><h2>Settings</h2></div>
      @if (cfg(); as s) {
        <form class="pad" (ngSubmit)="saveCfg()">
          <label>Alerts per agent per hour <small>send_alert calls beyond this are refused; 0 = no cap</small>
            <input type="number" min="0" name="aph" [(ngModel)]="s.alerts_per_hour"></label>
          <label>Follow-ups for (minutes) <small>after you answer from a chat, the conversation's background reports go there too</small>
            <input type="number" min="0" name="ling" [(ngModel)]="s.linger_minutes"></label>
          <hq-form-save [of]="savingCfg" [changed]="savingCfg.changed()" [submit]="true" [flat]="true" (cancel)="cfg.set(savingCfg.original())" />
        </form>
      }
    </aside>

    @if (draft(); as d) {
      <form class="editor" (ngSubmit)="save()">
        <h2>{{ d.id ? d.name : 'New ' + kind(d.kind) + ' channel' }}</h2>
        @if (d.last_error) { <p class="error">{{ d.last_error }}</p> }
        <label>Name<input name="name" [(ngModel)]="d.name" required placeholder="Phone"></label>

        @if (d.kind !== 'mqtt') {
          <label>Bot token <small>
            @if (d.kind === 'telegram') { from &#64;BotFather (/newbot). }
            @else { Developer Portal → New Application → Bot → Reset Token. }
            @if (d.has_token) { Saved{{ d.bot_username ? ' for @' + d.bot_username : '' }}: leave empty to keep it. }
            Checked with {{ kind(d.kind) }} when you save; stored encrypted when AHQ_SECRET_KEY is set.</small>
            <input name="token" type="password" autocomplete="off" [(ngModel)]="d.token"
              [placeholder]="d.has_token ? '••••••••' : (d.kind === 'telegram' ? '123456789:AA…' : 'MTA…')"></label>
          @if (d.kind === 'discord') {
            <label class="check"><input type="checkbox" name="mc" [(ngModel)]="d.message_content">
              <span>Message Content <small>lets you write in a paired server channel without &#64;mentioning the bot.
                Not needed for DMs, mentions or replies. Turn it on for the bot in the Developer Portal too
                (Bot → Privileged Gateway Intents), or Discord refuses the connection.</small></span></label>
            @if (d.invite_link) {
              <p class="hint inline-hint spaced">Add the bot to a server you're in (Discord only lets you DM a bot you share
                a server with): <a [href]="d.invite_link" target="_blank" rel="noopener">invite link</a>.</p>
            }
          }
          <label class="check"><input type="checkbox" name="dec" [(ngModel)]="d.decisions_allowed">
            <span>Decide from the chat <small>buttons and approve/deny replies. Off: requests arrive with a link, and
              you decide them in Agent HQ, behind its sign-in and two-factor.</small></span></label>
          <label>Default agent <small>messages that aren't a reply to a notice go to this agent, in a conversation of the channel's own</small>
            <select name="agent" [(ngModel)]="d.default_agent_id">
              <option [ngValue]="null">None (only replies to notices)</option>
              @for (a of agents(); track a.id) { <option [ngValue]="a.id">{{ a.name }}</option> }
            </select></label>
        } @else {
          <label>Topic <small>empty = AHQ_MQTT_NOTIFY_TOPIC (agent-hq/notifications), on the broker in AHQ_MQTT_URL.
            The payload is the event's JSON, as before.</small>
            <input name="topic" [(ngModel)]="d.topic" placeholder="agent-hq/notifications"></label>
        }
        <label class="check"><input type="checkbox" name="enabled" [(ngModel)]="d.enabled"> Enabled</label>

        <h3>What it gets</h3>
        <p class="hint inline-hint">A notice goes to this channel when any rule matches. Leave types or agents empty for all.</p>
        @for (r of d.routes; track $index; let i = $index) {
          <fieldset class="route">
            <legend>Rule {{ i + 1 }}
              <button type="button" class="ghost small" (click)="d.routes.splice(i, 1)">Remove</button></legend>
            <div class="type-grid">
              @for (g of groups; track g.key) {
                <div>
                  <strong class="small">{{ g.label }}</strong>
                  @for (t of typesIn(g.key); track t.type) {
                    <label class="check"><input type="checkbox" [checked]="r.types.includes(t.type)"
                      (change)="toggle(r.types, t.type)"> {{ t.label }}</label>
                  }
                </div>
              }
            </div>
            <label>Agents <small>none ticked = every agent</small></label>
            <div class="chips">
              @for (a of agents(); track a.id) {
                <label class="check"><input type="checkbox" [checked]="r.agent_ids.includes(a.id!)"
                  (change)="toggle(r.agent_ids, a.id!)"> {{ a.name }}</label>
              }
            </div>
            @if (!r.types.length || r.types.includes('agent_alert')) {
              <label class="narrow">Alerts from severity
                <select [(ngModel)]="r.min_severity" [name]="'sev' + i">
                  <option value="info">info and up</option>
                  <option value="warning">warning and up</option>
                  <option value="critical">critical only</option>
                </select></label>
            }
            <label class="check"><input type="checkbox" [(ngModel)]="r.enabled" [name]="'ren' + i"> Rule on</label>
          </fieldset>
        }
        <div class="actions"><button type="button" class="ghost" (click)="d.routes.push(newRoute(d))">+ Rule</button></div>

        @if (error()) { <p class="error">{{ error() }}</p> }
        <hq-form-save [of]="saving" [changed]="saving.changed()" [label]="d.id ? 'Save' : 'Create'" [submit]="true" (cancel)="cancel()">
          @if (d.id) {
            <button type="button" class="ghost" (click)="test(d)">Send a test</button>
            <button type="button" class="danger" (click)="remove(d)">Delete</button>
          }
        </hq-form-save>
        @if (msg()) { <p class="hint">{{ msg() }}</p> }

        @if (d.id && d.chat) {
          <h3>Who can use it</h3>
          <p class="hint inline-hint">Only paired accounts get notices and can answer. Anyone else who finds the bot
            is ignored (and logged below).</p>
          <table class="grid">
            @for (p of d.paired; track p.user_id) {
              <tr><td>{{ p.name || p.user_id }}</td><td class="muted small">since {{ p.paired_at | date:'d MMM y' }}</td>
                <td><button type="button" class="ghost small" (click)="unpair(d, p.user_id)">Remove</button></td></tr>
            } @empty { <tr><td class="muted">Nobody yet.</td></tr> }
          </table>
          <div class="actions"><button type="button" class="ghost" (click)="pair(d)">Pair an account</button></div>
          @if (code(); as c) {
            @if (d.kind === 'discord') {
              <p>Within 10 minutes, DM the bot <code>{{ c.command }}</code> to get notices in your DMs, or post
                <code>&#64;{{ d.bot_username }} {{ c.command }}</code> in the server channel they should go to.
                @if (c.link) { Not in a server with the bot yet? <a [href]="c.link" target="_blank" rel="noopener">Add it first</a>. }</p>
            } @else {
              <p>Within 10 minutes, open
                @if (c.link) { <a [href]="c.link" target="_blank" rel="noopener">{{ c.link }}</a> and tap Start, or }
                send the bot <code>{{ c.command }}</code>.</p>
            }
          }
          @if (d.default_agent_id && d.chat_thread_id) {
            <p class="hint inline-hint"><a [routerLink]="['/chat', d.chat_thread_id]">Open the chat conversation</a>.
              {{ d.kind === 'discord' ? '!new' : '/new' }} in the chat starts another.</p>
          }
          @if (d.kind === 'telegram') {
            <h3>Agent topics</h3>
            <p class="hint inline-hint">Give each agent a topic of its own: in a group with Topics turned on (bot paired
              there and made an admin that can manage topics), send <code>/topics</code> to make one per agent, or
              <code>/agent &lt;name&gt;</code> inside a topic. Writing in a topic talks to its agent, and that agent's
              notices arrive there.</p>
            <table class="grid">
              @for (t of d.topics ?? []; track t.chat_id + '/' + t.topic_id) {
                <tr><td>{{ t.agent_name || 'agent' }}</td><td class="muted small">topic {{ t.topic_id }}</td>
                  <td>@if (t.thread_id) { <a [routerLink]="['/chat', t.thread_id]">Conversation</a> }</td>
                  <td><button type="button" class="ghost small" (click)="removeTopic(d, t.chat_id, t.topic_id)">Remove</button></td></tr>
              } @empty { <tr><td class="muted">No topics yet.</td></tr> }
            </table>
          }
        }

        @if (d.id) {
          <h3>Recent activity</h3>
          <table class="grid deliveries">
            @for (x of log(); track $index) {
              <tr>
                <td class="muted small">{{ x.at | date:'d MMM HH:mm:ss' }}</td>
                <td>{{ x.direction === 'out' ? '→' : '←' }} <span class="pill" [class]="x.status">{{ x.kind }}</span></td>
                <td>{{ x.text }}@if (x.sender) { <span class="muted small"> · {{ x.sender }}</span> }
                  @if (x.outcome) { <span class="muted small"> · {{ x.outcome }}</span> }
                  @if (x.error) { <span class="error small"> {{ x.error }}</span> }</td>
              </tr>
            } @empty { <tr><td class="muted">Nothing yet.</td></tr> }
          </table>
        }
      </form>
    } @else {
      <div class="editor">
        <h2>Notifications</h2>
        <p>Requests for you (tool approvals, sub-agent requests, proposals, goals to confirm, questions) and agents'
          alerts appear in the Requests inbox. Channels send them to you as well:</p>
        <ul>
          <li><strong>Telegram:</strong> make a bot with &#64;BotFather, add it here, then pair your account. Tap the buttons
            to decide, reply to a notice to answer or continue its conversation, or just write to talk to the default agent.</li>
          <li><strong>Discord:</strong> make an application with a bot in the Developer Portal, add it here, invite it to
            a server you're in, then pair your account by DM (or in a server channel). Buttons, replies and messages
            work as on Telegram.</li>
          <li><strong>MQTT:</strong> the event JSON on a topic, for dashboards and automations.</li>
        </ul>
        <p class="hint inline-hint">Agent HQ polls Telegram and keeps a connection open to Discord, so nothing has to
          reach it from the internet. Let agents send alerts under Settings → Agents (Alerts).</p>
      </div>
    }
  </div>`,
  styles: [`
    .pad { padding: 8px 12px; }
    .spaced { margin: 6px 0 10px; }
    .type-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 4px 16px; }
    .chips { display: flex; flex-wrap: wrap; gap: 0 16px; }
    fieldset.route legend { display: flex; gap: 8px; align-items: center; }
  `],
})
export class NotificationsPage implements OnInit {
  private api = inject(Api);
  channels = signal<NotifyChannel[]>([]);
  agents = signal<AgentDef[]>([]);
  types = signal<NoticeTypes | null>(null);
  cfg = signal<NoticeSettings | null>(null);
  draft = signal<NotifyChannel | null>(null);
  saving = new Saving<NotifyChannel>(() => this.draft(), ['chat', 'chat_thread_id', 'has_token', 'bot_username', 'invite_link',
    'paired', 'topics', 'pairing_open', 'last_error', 'last_ok_at']);
  savingCfg = new Saving<NoticeSettings>(() => this.cfg());
  leave() {
    return leaveUnsaved(this.saving.changed(), this.draft()?.name || 'the new channel') && leaveUnsaved(this.savingCfg.changed(), 'the notification settings');
  }
  /** Another channel. The settings under the list stay as they are. */
  pick(c: NotifyChannel) { if (leaveUnsaved(this.saving.changed(), this.draft()?.name || 'the new channel')) this.edit(c); }
  cancel() { this.draft.set(this.draft()?.id ? this.saving.original() : null); }
  log = signal<ChannelLogRow[]>([]);
  code = signal<PairingCode | null>(null);
  error = signal('');
  msg = signal('');
  groups = [
    { key: 'request', label: 'Requests' }, { key: 'alert', label: 'Alerts' },
    { key: 'info', label: 'For your information' }, { key: 'decision', label: 'Decision echoes' },
  ];
  typesIn = (g: string) => (this.types()?.types ?? []).filter(t => t.group === g);

  ngOnInit() {
    this.api.noticeTypes().subscribe(t => this.types.set(t));
    this.api.noticeSettings().subscribe(s => { this.cfg.set(s); this.savingCfg.start(); });
    this.api.agents().subscribe(a => this.agents.set(a.filter(x => x.enabled)));
    this.reload();
  }

  reload(keep?: string) {
    this.api.channels().subscribe(cs => {
      this.channels.set(cs);
      const id = keep ?? this.draft()?.id;
      const again = cs.find(c => c.id === id);
      if (again) { this.edit(again, false); }
    });
  }

  kind(k: string) { return KIND_LABEL[k] ?? k; }

  add(kind: string) {
    if (!kind || !leaveUnsaved(this.saving.changed(), this.draft()?.name || 'the new channel')) { return; }
    const chat = kind !== 'mqtt';
    this.code.set(null); this.error.set(''); this.msg.set(''); this.log.set([]);
    this.draft.set({ name: KIND_LABEL[kind] ?? kind, message_content: false, kind: kind as NotifyChannel['kind'], enabled: true,
      decisions_allowed: chat, default_agent_id: null, topic: '', token: '',
      routes: [blankRoute(chat ? this.types()?.default_chat_types : [])] });
    this.saving.start(true);
  }

  edit(c: NotifyChannel, reset = true) {
    if (reset) { this.code.set(null); this.error.set(''); this.msg.set(''); }
    const now = structuredClone({ ...c, token: '' });
    if (reset) { this.draft.set(now); this.saving.start(!c.id); }
    else { this.draft.set(this.saving.changed() ? this.saving.merge(now) : now); this.saving.rebase(now); }
    if (c.id) { this.api.channelLog(c.id).subscribe(l => this.log.set(l)); }
  }

  newRoute(d: NotifyChannel) { return blankRoute(d.kind === 'mqtt' ? [] : this.types()?.default_chat_types); }

  toggle(list: string[], v: string) {
    const i = list.indexOf(v);
    if (i >= 0) { list.splice(i, 1); } else { list.push(v); }
  }

  save() {
    const d = this.draft()!;
    this.error.set(''); this.msg.set('');
    this.saving.run(this.api.saveChannel(d), c => {
      this.draft.set(structuredClone({ ...c, token: '' }));
      this.reload(c.id);
      return !d.id && c.chat ? 'Now pair your account.' : '';
    });
  }

  remove(d: NotifyChannel) {
    if (!confirm(`Delete ${d.name}? Its notices stop at once.`)) { return; }
    this.api.deleteChannel(d.id!).subscribe(() => { this.draft.set(null); this.reload(); });
  }

  test(d: NotifyChannel) {
    this.msg.set(''); this.error.set('');
    this.api.testChannel(d.id!).subscribe({
      next: () => { this.msg.set('Sent.'); this.reload(d.id); },
      error: e => this.error.set(e.error?.detail ?? 'Not sent'),
    });
  }

  pair(d: NotifyChannel) {
    this.api.pairChannel(d.id!).subscribe({
      next: c => { this.code.set(c); this.watchPairing(d.id!, (d.paired ?? []).length); },
      error: e => this.error.set(e.error?.detail ?? 'Could not make a code'),
    });
  }

  /** Refresh until someone pairs (or the code lapses), so the list shows them. */
  private watchPairing(id: string, before: number, tries = 0) {
    if (tries > 120) { return; }
    setTimeout(() => this.api.channels().subscribe(cs => {
      const c = cs.find(x => x.id === id);
      if (c && (c.paired?.length ?? 0) > before) {
        this.channels.set(cs); this.code.set(null); this.msg.set('Paired.');
        if (this.draft()?.id === id) { this.edit(c, false); }
      } else if (c?.pairing_open) { this.watchPairing(id, before, tries + 1); }
    }), 5000);
  }

  removeTopic(d: NotifyChannel, chatId: string, topicId: string) {
    this.api.removeTopic(d.id!, chatId, topicId).subscribe(() => this.reload(d.id));
  }

  unpair(d: NotifyChannel, userId: string) {
    this.api.unpair(d.id!, userId).subscribe(() => this.reload(d.id));
  }

  saveCfg() {
    this.savingCfg.run(this.api.saveNoticeSettings(this.cfg()!), s => this.cfg.set(s));
  }
}

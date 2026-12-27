import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { toSignal } from '@angular/core/rxjs-interop';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { map } from 'rxjs';
import { AnimateMode, AvatarSettings } from './avatar';
import { Api, ProviderInfo, QueueInfo, SettingGroup, SettingTab, SystemStatus, WorkerInfo } from './api.service';
import { SettingEdits, SettingRows, SettingSave } from './setting-rows';
import { leaveUnsaved, notSaved, savedAt } from './saving';

/** This browser's own setting, shown among the others (it isn't stored on the server). */
const AVATARS = 'avatars';

/** Settings → System: how it's running, and the settings every agent shares, on tabs (?tab=files). */
@Component({
  selector: 'hq-system',
  imports: [DatePipe, FormsModule, RouterLink, SettingRows, SettingSave],
  template: `
  <div class="editor wide">
    <div class="sys-head">
      <h2>System</h2>
      <input type="search" aria-label="Find a setting" placeholder="Find a setting" [ngModel]="query()" (ngModelChange)="query.set($event)">
    </div>
    <nav class="sys-tabs" aria-label="System">
      @for (t of names(); track t.id) {
        <a [routerLink]="[]" [queryParams]="{ tab: t.id }" [class.on]="!find() && t.id === tab()"
          [attr.aria-current]="!find() && t.id === tab() ? 'page' : null" (click)="query.set('')">{{ t.name }}</a>
      }
    </nav>

    @if (!find() && tab() === 'status') {
      @if (status(); as s) {
        <div class="cards">
          <div class="card"><span class="k">Version</span><span>{{ s.version }}</span></div>
          <div class="card"><span class="k">Valkey</span><span [class]="s.valkey ? 'ok' : 'bad'">{{ s.valkey ? 'connected' : 'unreachable' }}</span></div>
          <div class="card"><span class="k">MQTT bridge</span>
            <span [class]="s.mqtt === null ? 'muted' : s.mqtt ? 'ok' : 'bad'">{{ s.mqtt === null ? 'disabled' : s.mqtt ? 'connected' : 'reconnecting' }}</span></div>
          @if (showEmbedded()) {
            <div class="card"><span class="k">Embedded worker</span><span class="muted">{{ s.embedded_worker ? 'on' : 'off' }}</span></div>
          }
        </div>
        @if (showEmbedded()) {
          <p class="hint inline-hint embedded-tip">An embedded worker runs agents' work inside the main Agent HQ process. It suits one small machine; separate
            workers keep heavy work away from this page. It's set with <code>AHQ_EMBED_WORKER</code> in <code>.env</code>.</p>
        }
      }
      <h3>Live workers</h3>
      <table class="grid">
        <tr><th>Name</th><th>Pools</th><th>Busy / slots</th><th>Last heartbeat</th></tr>
        @for (w of workers(); track w.name) {
          <tr><td>{{ w.name }}</td><td>{{ w.pools.join(', ') }}</td><td>{{ w.busy }} / {{ w.concurrency }}</td>
            <td>{{ w.seen | date:'HH:mm:ss' }}</td></tr>
        } @empty { <tr><td colspan="4" class="muted">No workers running. Start one with <code>python -m app.worker</code>.</td></tr> }
      </table>

      <h3>Queues</h3>
      <table class="grid">
        <tr><th>Pool</th><th>Entries</th><th>In progress</th><th></th></tr>
        @for (q of queues(); track q.pool) {
          <tr><td>{{ q.pool }}</td><td>{{ q.entries }}</td><td>{{ q.in_progress }}</td>
            <td class="muted">@if (q.entries > 0 && !served(q.pool)) { no live worker serves this pool }</td></tr>
        }
      </table>
    } @else {
      <hq-setting-rows [groups]="groups()" [providers]="providers()" [(edits)]="edits" />
      @if (find() && !groups().length) { <p class="muted">No setting matches that. Try another word, such as file, wait or webhook.</p> }
    }
    @if (count() || groups().length || error()) {
      <hq-setting-save [count]="count()" [busy]="busy()" [note]="note()" [error]="error()" (save)="save()" (cancel)="cancel()" />
    }
  </div>`,
  styles: [`
    .editor { overflow: visible; padding-bottom: 0; }  /* the page scrolls, so the Save bar sticks to it */
    .sys-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px 24px; }
    .sys-head h2 { margin: 0; }
    .sys-head input { width: 260px; }
    .sys-tabs { display: flex; flex-wrap: wrap; gap: 0 4px; margin: 14px 0 18px; border-bottom: 1px solid var(--line); }
    .sys-tabs a { padding: 11px 14px; color: var(--muted); text-decoration: none; }
    .sys-tabs a:hover { color: var(--text); }
    .sys-tabs a.on { color: var(--text); box-shadow: inset 0 -2px 0 var(--accent); }
    .cards { flex-wrap: wrap; }
    .embedded-tip { margin: 0 0 12px; }
  `],
})
export class SystemPage implements OnInit, OnDestroy {
  private api = inject(Api);
  private avatars = inject(AvatarSettings);
  private timer?: ReturnType<typeof setInterval>;
  workers = signal<WorkerInfo[]>([]);
  queues = signal<QueueInfo[]>([]);
  status = signal<SystemStatus | null>(null);
  private workersRead = signal(false);
  /** Only worth showing when it's on, or when nothing is there to do the work. */
  showEmbedded = computed(() => !!this.status()?.embedded_worker || (this.workersRead() && !this.workers().length));

  tabs = signal<SettingTab[]>([]);
  providers = signal<ProviderInfo[]>([]);
  edits = signal<SettingEdits>({});
  count = computed(() => Object.keys(this.edits()).length);
  busy = signal(false);
  note = signal('');
  error = signal('');
  query = signal('');
  find = computed(() => this.query().trim().toLowerCase());

  names = computed(() => [{ id: 'status', name: 'Status' }, ...this.tabs().map(t => ({ id: t.id, name: t.name }))]);
  private asked = toSignal(inject(ActivatedRoute).queryParamMap.pipe(map(p => p.get('tab') ?? '')), { initialValue: '' });
  tab = computed(() => this.names().some(t => t.id === this.asked()) ? this.asked() : 'status');

  /** The open tab's groups, or every setting the search matches. */
  groups = computed<SettingGroup[]>(() => {
    const q = this.find();
    if (!q) return this.tabs().find(t => t.id === this.tab())?.groups ?? [];
    return this.tabs().flatMap(t => t.groups.map(g => ({
      title: t.name === g.title ? g.title : `${t.name} › ${g.title}`, hint: '',
      items: g.items.filter(i => `${i.label} ${i.help} ${g.title}`.toLowerCase().includes(q)),
    }))).filter(g => g.items.length);
  });

  /** The server's tabs (Security's own are on that page), with this browser's setting under General. */
  private show(tabs: SettingTab[]) {
    const mine: SettingGroup = { title: 'Display', hint: 'For this browser only.', items: [{
      key: AVATARS, label: 'Animated avatars', help: "When agents' animated pictures move. Hover over a still one to play it.",
      kind: 'choice', unit: '', min: 0, max: 0, none: '', value: this.avatars.mode(), default: this.avatars.start,
      changed: this.avatars.mode() !== this.avatars.start, choices: [
        { value: 'always', label: 'Always animate' }, { value: 'active', label: 'Only while the agent is working' },
        { value: 'never', label: 'Never' }] }] };
    this.tabs.set(tabs.filter(t => t.id !== 'security').map(t => t.id !== 'general' ? t
      : { ...t, groups: [t.groups[0], mine, ...t.groups.slice(1)] }));
  }

  leave() { return leaveUnsaved(this.count() > 0, 'System'); }
  cancel() { this.edits.set({}); this.note.set(''); this.error.set(''); }
  save() {
    const { [AVATARS]: avatars, ...rest } = this.edits();
    this.busy.set(true); this.note.set(''); this.error.set('');
    this.api.saveSystemSettings(rest).subscribe({
      next: t => {
        if (avatars !== undefined) this.avatars.set((avatars ?? this.avatars.start) as AnimateMode);
        this.show(t); this.edits.set({}); this.busy.set(false); this.note.set(savedAt());
      },
      error: e => { this.busy.set(false); this.error.set(notSaved(e)); },
    });
  }

  ngOnInit() {
    this.refresh(); this.timer = setInterval(() => this.refresh(), 5000);
    this.api.systemSettings().subscribe({ next: t => this.show(t), error: () => this.error.set('The settings couldn\'t be loaded.') });
    this.api.providers().subscribe(p => this.providers.set(p));
  }
  ngOnDestroy() { clearInterval(this.timer); }

  served(pool: string) { return this.workers().some(w => w.pools.includes(pool)); }

  refresh() {
    this.api.workers().subscribe(w => { this.workers.set(w); this.workersRead.set(true); });
    this.api.queues().subscribe(q => this.queues.set(q));
    this.api.status().subscribe(s => this.status.set(s));
  }
}

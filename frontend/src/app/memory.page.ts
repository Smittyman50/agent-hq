import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { DatePipe, DecimalPipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { AgentDef, Api, Embedder, MemoryItem, MemoryKind, MemoryScope, MemorySettings, MemoryStats, ProviderInfo } from './api.service';
import { ModelPicker } from './model-picker';
import { FormSave, Saving, leaveUnsaved } from './saving';

interface Draft { id?: string; text: string; kind: MemoryKind; scope: MemoryScope; agent_id: string | null; }

@Component({
  selector: 'hq-memory',
  imports: [FormsModule, DatePipe, DecimalPipe, ModelPicker, FormSave],
  template: `
  <div class="memory-layout">
    <section class="mem-main">
      <div class="mem-toolbar">
        <input class="grow" [(ngModel)]="query" (keyup.enter)="load()" placeholder="Search memory, e.g. pve1 disk, how we patch OPNsense">
        <select [(ngModel)]="scope" (ngModelChange)="load()">
          <option value="">All scopes</option><option value="team">Team</option>
          <option value="agent">Agent</option><option value="thread">Conversation</option>
        </select>
        <label class="check"><input type="checkbox" [(ngModel)]="showRetired" (ngModelChange)="load()"> Show retired</label>
        <button (click)="load()">Search</button>
        <button class="ghost" (click)="newMemory()">+ Add</button>
      </div>

      @if (draft(); as d) {
        <form class="mem-card editing" (ngSubmit)="saveDraft()">
          <textarea name="text" rows="3" [(ngModel)]="d.text" placeholder="One clear, self-contained statement"></textarea>
          <div class="inline">
            <select name="kind" [(ngModel)]="d.kind">
              @for (k of kinds; track k) { <option [value]="k">{{ k }}</option> }
            </select>
            <select name="scope" [(ngModel)]="d.scope">
              <option value="team">Team (every agent)</option><option value="agent">One agent</option>
            </select>
            @if (d.scope === 'agent') {
              <select name="agent" [(ngModel)]="d.agent_id">
                @for (a of agents(); track a.id) { <option [value]="a.id">{{ a.name }}</option> }
              </select>
            }
          </div>
          <hq-form-save [of]="savingDraft" [changed]="savingDraft.changed()" [label]="d.id ? 'Save' : 'Add memory'" [submit]="true"
            [flat]="true" [closable]="true" (cancel)="draft.set(null)" />
        </form>
      }

      @for (m of items(); track m.id) {
        <div class="mem-card" [class.retired]="m.invalidated_at">
          <div class="mem-text">{{ m.text }}</div>
          <div class="mem-meta">
            <span class="pill">{{ m.kind }}</span>
            <span class="pill">{{ scopeLabel(m) }}</span>
            <span class="muted">{{ sourceLabel(m) }}</span>
            <span class="muted">· confirmed {{ m.last_confirmed | date:'MMM d, y' }}</span>
            @if (m.times_seen > 1) { <span class="muted">· seen {{ m.times_seen }}×</span> }
            @if (!m.embedded) { <span class="muted" title="Keyword search only until re-embedded">· not embedded</span> }
            @if (m.score !== null) { <span class="muted">· match {{ m.score | number:'1.2-2' }}</span> }
            <span class="spacer"></span>
            @if (m.invalidated_at) {
              <span class="pill bad-pill" [title]="m.invalidated_reason ?? ''">retired: {{ m.invalidated_reason }}</span>
              <button class="link" (click)="restore(m)">Restore</button>
            } @else {
              <button class="link" (click)="confirm(m)">Confirm</button>
              <button class="link" (click)="edit(m)">Edit</button>
              <button class="link" (click)="retire(m)">Retire</button>
            }
            <button class="link danger-link" (click)="remove(m)">Delete</button>
          </div>
        </div>
      } @empty {
        <p class="hint">{{ query ? 'No memories match.' : 'No memories yet. Agents add them as they work, or add one yourself.' }}</p>
      }
    </section>

    <aside class="mem-side">
      <h2>Memory settings</h2>
      @if (stats(); as st) {
        <p class="hint inline-hint">{{ st.active }} active · {{ st.retired }} retired ·
          @if (cfg()?.embedding_model) { {{ st.embedded_with_current_model }} of {{ st.total }} embedded with the current model }
          @else { keyword search only }
          · {{ st.pgvector ? 'Postgres + pgvector' : 'basic search (no pgvector)' }}</p>
      }
      @if (cfg(); as c) {
        <label class="check"><input type="checkbox" [(ngModel)]="c.enabled"> Long-term memory on</label>
        <h3>Embeddings</h3>
        <p class="hint inline-hint">Used for meaning-based search. Without one, search uses keywords only.
          A small model such as nomic-embed-text runs fine on CPU.</p>
        <label>Embedding model provider
          <select [ngModel]="source()" (ngModelChange)="setSource($event)">
            <option [ngValue]="null">None (keywords only)</option>
            <option [ngValue]="LOCAL">Local embedder (runs on this server)</option>
            @for (p of otherEmbedProviders(); track p.id) {
              <option [ngValue]="p.id">{{ p.name }}{{ p.enabled ? '' : ' (disabled)' }}</option>
            }
            @if (missingProvider()) { <option [ngValue]="c.embedding_provider_id">A provider that no longer exists</option> }
          </select></label>
        @if (source() === LOCAL) {
          <div class="embedder">
            @if (emb(); as e) {
              @if (!e.enabled) {
                <p class="hint inline-hint">Agent HQ runs an embedding model on this server's CPU, in a container it
                  deploys, checks and restarts for you. Memory switches to it once it's ready.</p>
                <label>Model <small>a Hugging Face model ID</small><input [(ngModel)]="embForm.model"></label>
                <div class="inline">
                  <label>CPUs<input type="number" min="0.5" max="64" step="0.5" [(ngModel)]="embForm.cpus"></label>
                  <label>Memory (GB)<input type="number" min="1" max="64" [(ngModel)]="embForm.memory_gb"></label>
                </div>
                @if (!e.docker) {
                  <p class="hint inline-hint">Agent HQ has no Docker access, so it can't run it: start the
                    <code>docker-proxy</code> service and set <code>AHQ_DOCKER_URL</code>.</p>
                }
                <div class="actions"><button (click)="deployEmbedder()" [disabled]="!e.docker || embBusy()">Deploy</button></div>
              } @else {
                <p><span class="pill" [class.done]="e.status === 'ready'"
                    [class.failed]="e.status === 'error' || e.status === 'unhealthy'">{{ e.status }}</span>&nbsp;<code>{{ e.model }}</code>
                  @if (e.in_use) { &nbsp;<span class="pill">memory uses it</span> }</p>
                @if (e.message) { <p class="hint inline-hint">{{ e.message }}</p> }
                @if (e.error) { <p class="error">{{ e.error }}</p> }
                @if (e.log_tail) {
                  <details [open]="e.status === 'error'"><summary>Its last log lines</summary><pre class="log">{{ e.log_tail }}</pre></details>
                }
                <p class="hint inline-hint">
                  @if (e.dims) { {{ e.dims }} dimensions · embeds in {{ e.latency_ms }} ms
                    @if (e.check_ms) { (whole check {{ e.check_ms }} ms) } · }
                  @if (e.ok_at) { last worked {{ e.ok_at | date:'MMM d, h:mm:ss a' }} } @else { hasn't passed a check yet }
                  @if (e.checked_at) { · checked {{ e.checked_at | date:'h:mm:ss a' }} }
                  · {{ e.cpus }} CPUs, {{ e.memory_gb }} GB</p>
                @if (e.status === 'ready' && !e.in_use) {
                  <p class="hint inline-hint">Save to switch memory to it.</p>
                }
                <div class="actions">
                  <button class="ghost" (click)="embAct('check')" [disabled]="embBusy()">Check now</button>
                  <button class="ghost" (click)="embAct('restart')" [disabled]="embBusy()">Restart</button>
                  <button class="ghost" (click)="editEmbedder = !editEmbedder">Settings</button>
                  <button class="danger" (click)="removeEmbedder()" [disabled]="embBusy()">Remove</button>
                </div>
                @if (editEmbedder) {
                  <label>Model<input [(ngModel)]="embForm.model"></label>
                  <div class="inline">
                    <label>CPUs<input type="number" min="0.5" max="64" step="0.5" [(ngModel)]="embForm.cpus"></label>
                    <label>Memory (GB)<input type="number" min="1" max="64" [(ngModel)]="embForm.memory_gb"></label>
                  </div>
                  <p class="hint inline-hint">Applying recreates its container. A model it already downloaded is kept.</p>
                  <div class="actions"><button (click)="deployEmbedder()" [disabled]="embBusy()">Apply</button></div>
                }
              }
              @if (embNotice()) { <p class="hint inline-hint">{{ embNotice() }}</p> }
            }
          </div>
        } @else if (source()) {
          <hq-model-picker label="Embedding model" [providers]="embedProviders()" [optional]="true" [showProvider]="false"
            [providerId]="c.embedding_provider_id" [(modelName)]="c.embedding_model" />
        }
        <h3>Recall</h3>
        <div class="inline">
          <label>Memories per job<input type="number" min="0" max="20" [(ngModel)]="c.recall_count"></label>
          <label>Minimum match<input type="number" min="0" max="1" step="0.05" [(ngModel)]="c.min_score"></label>
          <label>Stand-out margin<input type="number" min="0" max="1" step="0.01" [(ngModel)]="c.min_margin"></label>
        </div>
        <p class="hint inline-hint">A memory comes up by itself only if it matches the question this much better than unrelated text does, or shares a host name or several telling words with it. Raise it if unrelated memories still come up; lower it if useful ones are missed.</p>
        <h3>Automatic capture</h3>
        <label class="check"><input type="checkbox" [(ngModel)]="c.capture_delegations"> Results of delegated work</label>
        <label class="check"><input type="checkbox" [(ngModel)]="c.capture_events"> How MQTT events were handled</label>
        <h3>Tidy-up</h3>
        <p class="hint inline-hint">Merges duplicates. With a model, it also merges related memories and retires ones a newer memory contradicts.</p>
        <hq-model-picker label="Tidy-up model" [providers]="providers()" [optional]="true" noneLabel="None (duplicates only)"
          [(providerId)]="c.tidy_provider_id" [(modelName)]="c.tidy_model" />
        <div class="inline">
          <label class="check"><input type="checkbox" [(ngModel)]="c.tidy_nightly"> Run nightly at</label>
          <select [(ngModel)]="c.tidy_hour">
            @for (h of hours; track h) { <option [ngValue]="h">{{ h.toString().padStart(2, '0') }}:00</option> }
          </select>
        </div>
        @if (notice()) { <p class="hint">{{ notice() }}</p> }
        <hq-form-save [of]="saving" [changed]="saving.changed()" (save)="saveSettings()" (cancel)="cancelSettings()">
          <button class="ghost" (click)="reembed()" [disabled]="!cfg()?.embedding_model"
            title="Embed the memories that don't have an embedding from the current model yet. Ones that already do are left alone.">Embed missing</button>
          <button class="ghost" (click)="tidy()">Tidy up now</button>
        </hq-form-save>
      }
    </aside>
  </div>`,
})
export class MemoryPage implements OnInit, OnDestroy {
  private api = inject(Api);
  kinds: MemoryKind[] = ['fact', 'incident', 'preference', 'procedure', 'note'];
  hours = Array.from({ length: 24 }, (_, i) => i);
  items = signal<MemoryItem[]>([]);
  agents = signal<AgentDef[]>([]);
  providers = signal<ProviderInfo[]>([]);
  embedProviders = computed(() => this.providers().filter(p => p.kind !== 'anthropic' && p.kind !== 'chatgpt' && p.kind !== 'grok'));
  cfg = signal<MemorySettings | null>(null);
  stats = signal<MemoryStats | null>(null);
  draft = signal<Draft | null>(null);
  savingDraft = new Saving<Draft>(() => this.draft());
  saving = new Saving<MemorySettings>(() => this.toSave());
  leave() { return this.leaveDraft() && leaveUnsaved(this.saving.changed(), 'the memory settings'); }
  private leaveDraft() { return leaveUnsaved(this.savingDraft.changed(), this.draft()?.id ? 'this memory' : 'the new memory'); }
  notice = signal('');
  query = '';
  scope = '';
  showRetired = false;

  readonly LOCAL = '__local__';
  /** The settings as last loaded or saved, to tell whether Save changed the embedding model. */
  private savedCfg: MemorySettings | null = null;
  /** What the provider dropdown shows: null (none), LOCAL, or another provider's id. */
  source = signal<string | null>(null);
  otherEmbedProviders = computed(() => {
    const local = this.emb()?.provider_id;
    return this.embedProviders().filter(p => p.id !== local && p.name !== 'Local embedder');
  });
  missingProvider = computed(() => {
    const id = this.cfg()?.embedding_provider_id;
    return !!id && this.source() === id && this.providers().length > 0 && !this.providers().some(p => p.id === id);
  });
  emb = signal<Embedder | null>(null);
  embBusy = signal(false);
  embNotice = signal('');
  embForm = { model: 'nomic-ai/nomic-embed-text-v1.5', cpus: 4, memory_gb: 2, use_for_memory: true };
  editEmbedder = false;
  private embTimer?: ReturnType<typeof setTimeout>;

  ngOnInit() {
    this.loadEmbedder();
    this.load();
    this.api.agents().subscribe(a => this.agents.set(a));
    this.api.providers().subscribe(p => this.providers.set(p));
    this.api.memorySettings().subscribe(c => this.showSettings(c));
    this.loadStats();
  }

  ngOnDestroy() { clearTimeout(this.embTimer); }

  /** The embedder's state; looked at every few seconds while it downloads or starts. */
  loadEmbedder() {
    clearTimeout(this.embTimer);
    this.api.embedder().subscribe({
      next: e => this.showEmbedder(e),
      error: () => this.emb.set(null),
    });
  }
  private showSettings(c: MemorySettings) {
    this.cfg.set(c); this.savedCfg = { ...c };
    this.saving.start(false, c);
    this.syncSource();
  }
  /** What Save sends: with the local embedder, once it's ready, if that's what's chosen. */
  private toSave(): MemorySettings | null {
    const c = this.cfg(), e = this.emb();
    return c && this.source() === this.LOCAL && e?.enabled && e.status === 'ready' && e.provider_id && !e.in_use
      ? { ...c, embedding_provider_id: e.provider_id, embedding_model: e.model } : c;
  }
  cancelSettings() {
    const c = this.saving.original(), id = c.embedding_provider_id;
    this.cfg.set(c);
    this.source.set(id && id === this.emb()?.provider_id ? this.LOCAL : id);
  }
  /** Show the provider memory actually uses (the local embedder's as "Local embedder"). */
  private syncSource() {
    const id = this.cfg()?.embedding_provider_id ?? null, e = this.emb();
    const local = (id && e?.provider_id && id === e.provider_id)
      || (e?.enabled && e.use_for_memory);  // deployed for memory, and not ready yet
    this.source.set(local ? this.LOCAL : id);
  }
  setSource(v: string | null) {
    this.source.set(v);
    const c = this.cfg()!, e = this.emb();
    if (v === this.LOCAL) {
      // Ready: Save switches memory to it. Not yet: memory switches when it's ready.
      if (e?.enabled && e.status === 'ready' && e.provider_id) { c.embedding_provider_id = e.provider_id; c.embedding_model = e.model; }
    } else if (v === null) {
      c.embedding_provider_id = null; c.embedding_model = '';
    } else if (v !== c.embedding_provider_id) {
      c.embedding_provider_id = v; c.embedding_model = '';
    }
  }

  private showEmbedder(e: Embedder) {
    const was = this.emb();
    this.emb.set(e);
    if (!was) this.syncSource();
    if (!was || !was.enabled) {
      this.embForm = { model: e.model, cpus: e.cpus, memory_gb: e.memory_gb, use_for_memory: true };
    }
    if (was && was.in_use !== e.in_use) {  // it switched memory over: show the new choice
      this.api.memorySettings().subscribe(c => this.showSettings(c));
      this.api.providers().subscribe(p => this.providers.set(p));
      this.loadStats();
    }
    if (e.enabled && (e.status === 'pulling' || e.status === 'starting')) {
      this.embTimer = setTimeout(() => this.loadEmbedder(), 3000);
    } else if (this.embNotice().startsWith('Deploying')) {
      this.embNotice.set('');  // done: the status says the rest
    }
  }
  deployEmbedder() {
    this.embBusy.set(true);
    this.embNotice.set('');
    this.api.deployEmbedder(this.embForm).subscribe({
      next: e => { this.embBusy.set(false); this.editEmbedder = false; this.showEmbedder(e);
        this.embNotice.set('Deploying. The first start downloads the image and the model, which takes a few minutes.'); },
      error: err => { this.embBusy.set(false); this.embNotice.set(err.error?.detail ?? 'Deploy failed'); },
    });
  }
  embAct(what: 'check' | 'restart' | 'use') {
    this.embBusy.set(true);
    this.embNotice.set(what === 'check' ? 'Checking…' : '');
    const req = what === 'check' ? this.api.checkEmbedder() : what === 'restart' ? this.api.restartEmbedder()
      : this.api.useEmbedderForMemory();
    req.subscribe({
      next: e => { this.embBusy.set(false); this.showEmbedder(e);
        this.embNotice.set(what === 'use' ? 'Memory now uses it. Memories and knowledge documents are being re-embedded.' : ''); },
      error: err => { this.embBusy.set(false); this.embNotice.set(err.error?.detail ?? 'That didn\'t work'); },
    });
  }
  removeEmbedder() {
    const e = this.emb()!;
    const note = e.in_use ? ' Memory uses it, so search falls back to keywords until you pick another embedding model.' : '';
    if (!confirm('Remove the local embedder?' + note)) return;
    const removeModel = confirm('Also delete the model it downloaded? (OK deletes it; Cancel keeps it for next time.)');
    this.embBusy.set(true);
    this.api.removeEmbedder(removeModel).subscribe({
      next: x => { this.embBusy.set(false); this.showEmbedder(x); this.embNotice.set('Removed.');
        this.api.providers().subscribe(p => this.providers.set(p)); },
      error: err => { this.embBusy.set(false); this.embNotice.set(err.error?.detail ?? 'Remove failed'); },
    });
  }

  load() {
    this.api.memories(this.query, { scope: this.scope, include_retired: this.showRetired })
      .subscribe(m => this.items.set(m));
  }
  loadStats() { this.api.memoryStats().subscribe(s => this.stats.set(s)); }

  agentName(id: string | null) { return this.agents().find(a => a.id === id)?.name ?? 'an agent'; }
  scopeLabel(m: MemoryItem) {
    return m.scope === 'team' ? 'team' : m.scope === 'agent' ? `only ${this.agentName(m.agent_id)}` : 'one conversation';
  }
  sourceLabel(m: MemoryItem) {
    switch (m.source) {
      case 'auto:delegation': return 'captured from delegated work';
      case 'auto:event': return 'captured from an MQTT event';
      case 'agent': return `saved by ${this.agentName(m.created_by)}`;
      case 'tidy': return 'merged by tidy-up';
      default: return 'added by you';
    }
  }

  newMemory() {
    if (!this.leaveDraft()) return;
    this.draft.set({ text: '', kind: 'fact', scope: 'team', agent_id: null });
    this.savingDraft.start(true);
  }
  edit(m: MemoryItem) {
    if (this.leaveDraft()) this.showDraft(m);
  }
  private showDraft(m: MemoryItem) {
    const d: Draft = { id: m.id, text: m.text, kind: m.kind, scope: m.scope, agent_id: m.agent_id };
    this.draft.set({ ...d, scope: d.scope === 'thread' ? 'team' : d.scope });
    this.savingDraft.start(false, d);  // saving one conversation's memory gives it to the team, which is a change
  }

  saveDraft() {
    const d = this.draft()!;
    const body = { text: d.text, kind: d.kind, scope: d.scope, agent_id: d.scope === 'agent' ? d.agent_id : null };
    const req = d.id ? this.api.editMemory(d.id, body) : this.api.addMemory(body);
    this.savingDraft.run(req, m => { this.showDraft(m); this.load(); this.loadStats(); });
  }

  confirm(m: MemoryItem) { this.api.confirmMemory(m.id).subscribe(() => this.load()); }
  retire(m: MemoryItem) {
    const reason = prompt('Why is this no longer true?', 'outdated');
    if (reason === null) return;
    this.api.retireMemory(m.id, reason || 'retired by user').subscribe(() => { this.load(); this.loadStats(); });
  }
  restore(m: MemoryItem) { this.api.restoreMemory(m.id).subscribe(() => { this.load(); this.loadStats(); }); }
  remove(m: MemoryItem) {
    if (!confirm('Delete this memory permanently? (Retire keeps it as history.)')) return;
    this.api.deleteMemory(m.id).subscribe(() => { this.load(); this.loadStats(); });
  }

  saveSettings() {
    const before = this.embeddingKey(this.savedCfg);
    this.notice.set('');
    this.saving.run(this.api.saveMemorySettings(this.toSave()!), c => {
      const changed = before !== this.embeddingKey(c);
      this.cfg.set(c); this.savedCfg = { ...c };
      this.loadStats();
      if (!changed) return '';
      return c.embedding_model ? `Memories and knowledge documents are being embedded with ${c.embedding_model} in the background.`
        : 'Search now uses keywords only.';
    });
  }
  reembed() {
    this.notice.set('Embedding the memories that need it…');
    this.api.reembedMemories().subscribe({
      next: r => { this.notice.set(this.reembedMessage(r)); this.loadStats(); this.load(); },
      error: e => this.notice.set(e.error?.detail ?? 'Embedding failed'),
    });
  }
  private reembedMessage(r: { embedded: number; missing: number; total: number; model: string; reason?: string }) {
    const n = (k: number, what = 'memory') => `${k} ${k === 1 ? what : what.replace(/y$/, 'ies')}`;
    if (!r.model) return r.reason ?? 'There is no embedding model, so there is nothing to embed.';
    if (r.missing === 0) {
      return r.total ? `Nothing to do: ${r.total === 1 ? 'the 1 memory is' : `all ${r.total} memories are`} already embedded with ${r.model}.`
        : 'There are no memories yet.';
    }
    if (r.embedded < r.missing) {
      return `Embedded ${r.embedded} of the ${n(r.missing)} that needed it; the rest couldn't be (${r.reason ?? 'the embedding model failed'}).`;
    }
    return `Embedded ${n(r.embedded)} that didn't have an embedding from ${r.model}. All ${r.total} are now embedded with it.`;
  }
  private embeddingKey(c: MemorySettings | null) { return c ? `${c.embedding_provider_id ?? ''}|${c.embedding_model ?? ''}` : ''; }
  tidy() {
    this.notice.set('Tidying up…');
    this.api.tidyMemories().subscribe({
      next: r => { this.notice.set(`Reviewed ${r.groups} group(s): merged ${r.merged}, retired ${r.retired}${r.model_used ? '' : ' (duplicates only)'}.`); this.load(); this.loadStats(); },
      error: e => this.notice.set(e.error?.detail ?? 'Tidy-up failed'),
    });
  }
}

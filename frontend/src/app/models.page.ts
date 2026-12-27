import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Api, GrokSignIn, ModelInfo, ProviderIn, ProviderInfo, ProviderKind } from './api.service';
import { FormSave, Saving, leaveUnsaved } from './saving';

const KINDS: { kind: ProviderKind; label: string; url: string; urlHint: string; keyHint: string }[] = [
  { kind: 'ollama', label: 'Ollama', url: 'http://ollama-host:11434',
    urlHint: 'your Ollama server (with or without /v1)', keyHint: 'usually not needed' },
  { kind: 'openai', label: 'OpenAI', url: '',
    urlHint: 'optional; leave empty for api.openai.com', keyHint: 'or set OPENAI_API_KEY on the workers' },
  { kind: 'openai_compatible', label: 'OpenAI-compatible (vLLM, LM Studio, LiteLLM…)', url: 'http://host:8000/v1',
    urlHint: 'required; the server\'s /v1 URL', keyHint: 'only if the server requires one' },
  { kind: 'anthropic', label: 'Anthropic', url: '',
    urlHint: 'optional; leave empty for api.anthropic.com', keyHint: 'or set ANTHROPIC_API_KEY on the workers' },
  { kind: 'chatgpt', label: 'ChatGPT plan (Plus/Pro, Sign in with ChatGPT)', url: '', urlHint: '', keyHint: '' },
  { kind: 'grok', label: 'Grok plan (SuperGrok / X Premium+, Sign in with xAI)', url: '', urlHint: '', keyHint: '' },
];

const SIGN_IN_KINDS: ProviderKind[] = ['chatgpt', 'grok'];

@Component({
  selector: 'hq-models',
  imports: [FormsModule, FormSave],
  template: `
  <div class="split">
    <aside class="list">
      <div class="list-head"><h2>Model providers</h2><button (click)="pick(null)">+ New</button></div>
      @for (p of providers(); track p.id) {
        <button class="row" [class.active]="draft()?.id === p.id" [class.muted]="!p.enabled" (click)="pick(p)">
          <span class="name">{{ p.name }} <span class="pill">{{ kindLabel(p.kind) }}</span></span>
          <span class="sub">@if (p.max_concurrent) { {{ p.max_concurrent }} slot{{ p.max_concurrent === 1 ? '' : 's' }} · }@if (p.one_model_at_a_time) { one model at a time · }@if (limitCount(p)) { {{ limitCount(p) }} per-model limit{{ limitCount(p) === 1 ? '' : 's' }} · }{{ signedInKind(p.kind)
            ? (signIn(p)?.connected ? signIn(p)?.account || 'signed in' : 'not signed in')
            : (p.base_url || 'default endpoint') }}</span>
        </button>
      } @empty { <p class="hint">Add a provider (e.g. your Ollama server), then pick its models on each agent.</p> }
    </aside>

    @if (draft(); as d) {
      <form class="editor" (ngSubmit)="save()">
        <h2>{{ d.id ? 'Edit ' + d.name : 'New model provider' }}</h2>
        <label>Name<input name="name" [(ngModel)]="d.name" placeholder="Ollama (GPU server)" required></label>
        <label>Kind
          <select name="kind" [(ngModel)]="d.kind">
            @for (k of kinds; track k.kind) { <option [value]="k.kind">{{ k.label }}</option> }
          </select></label>
        @if (d.kind === 'chatgpt') {
          <p class="hint inline-hint">Runs agents on your ChatGPT Plus or Pro plan instead of an API key.
            Usage counts against your plan's limits (on Plus, a five-hour window shared with every app you've
            connected). Give agents on this provider a local fallback model for when the plan runs out.
            @if (!d.id) { Save, then sign in. }</p>
        } @else if (d.kind === 'grok') {
          <p class="hint inline-hint">Runs agents on your SuperGrok subscription (or X Premium+ on a linked X account)
            instead of an xAI API key. Usage counts against your subscription's limits, shared with Grok Build and
            the other apps you've signed in to. Give agents on this provider a local fallback model for when it runs out.
            @if (!d.id) { Save, then sign in. }</p>
        } @else {
          <label>Base URL <small>{{ kindInfo(d.kind).urlHint }}</small>
            <input name="url" [(ngModel)]="d.base_url" [placeholder]="kindInfo(d.kind).url"></label>
          <label>API key <small>{{ kindInfo(d.kind).keyHint }}</small>
            <input name="key" type="password" autocomplete="new-password" [(ngModel)]="d.api_key"
              [placeholder]="current()?.has_api_key ? 'stored (leave blank to keep)' : ''"></label>
          @if (current()?.has_api_key) {
            <p class="hint inline-hint">A key is stored. <a href="" (click)="$event.preventDefault(); clearKey()">Remove it</a></p>
          }
          @if (d.kind === 'ollama') {
            <p class="hint inline-hint">Ollama's context window is set on its server (OLLAMA_CONTEXT_LENGTH, or num_ctx in a
              Modelfile; otherwise 4K, 32K or 256K depending on GPU memory). Agent HQ can't change it per request, only
              fit into it.</p>
          }
        }
        <label>Max concurrent requests <small>slots: how many model calls may run at once across all workers (0 = no limit)</small>
          <input name="slots" type="number" min="0" max="64" [(ngModel)]="d.max_concurrent"></label>
        <p class="hint inline-hint">Extra requests wait their turn. Set it to what this server's GPU can serve at once
          (often 1–2 for a single Ollama box) so sub-agents can't swamp it.</p>
        <label class="check"><input type="checkbox" name="oneModel" [(ngModel)]="d.one_model_at_a_time">
          One model at a time</label>
        <p class="hint inline-hint">For a server that loads one model at once (a single GPU behind a model router).
          The slots all go to the model that's running; a request for another model waits until that model's
          requests are done instead of making the server switch back and forth.</p>
        <h3>Per-model limits</h3>
        <p class="hint inline-hint">A model's own number of slots, in place of the one above (e.g. a router whose
          models each have a different number of slots). @if (d.one_model_at_a_time) { The running model gets its own
          number. } @else { Its requests also count toward the provider's limit, if set. }</p>
        @for (r of modelLimits; track $index) {
          <div class="actions">
            <input [name]="'lm' + $index" [(ngModel)]="r.model" placeholder="model name" list="provider-models">
            <input [name]="'ln' + $index" type="number" min="1" max="64" [(ngModel)]="r.n" style="width: 5em">
            <button type="button" class="ghost" (click)="modelLimits.splice($index, 1)">Remove</button>
          </div>
        }
        <datalist id="provider-models">@for (m of models(); track m.id) { <option [value]="m.id"></option> }</datalist>
        <div class="actions">
          <button type="button" class="ghost" (click)="modelLimits.push({ model: '', n: 1 })">+ Add model limit</button>
          @if (d.id && !models().length) { <button type="button" class="ghost" (click)="test()">List models</button> }
        </div>
        <h3>Per-model context windows</h3>
        <p class="hint inline-hint">The context window the server holds for each model, in tokens, for a server whose
          models run with different sizes. Agents on that model use it unless their own Context window is set. When the
          server refuses a request that's too long and says its limit, Agent HQ saves that limit here.</p>
        @for (r of modelWindows; track $index) {
          <div class="actions">
            <input [name]="'wm' + $index" [(ngModel)]="r.model" placeholder="model name" list="provider-models">
            <input [name]="'wn' + $index" type="number" min="1024" step="1024" [(ngModel)]="r.n" style="width: 7em">
            <button type="button" class="ghost" (click)="modelWindows.splice($index, 1)">Remove</button>
          </div>
        }
        <div class="actions">
          <button type="button" class="ghost" (click)="modelWindows.push({ model: '', n: 32768 })">+ Add model window</button>
        </div>
        @if (d.id && current()?.kind === 'chatgpt') {
          <div class="signin">
            @if (current()?.chatgpt?.connected) {
              <p><span class="dot ok"></span> Signed in as <b>{{ current()?.chatgpt?.account || 'your ChatGPT account' }}</b></p>
              <div class="actions">
                <button type="button" class="ghost" (click)="startSignIn()">Sign in again</button>
                <button type="button" class="ghost" (click)="disconnect()">Disconnect</button>
              </div>
            } @else if (!signinUrl()) {
              <p><span class="dot"></span> Not signed in.</p>
              <div class="actions"><button type="button" (click)="startSignIn()">Sign in with ChatGPT</button></div>
            }
            @if (signinUrl()) {
              <ol class="steps">
                <li>Approve Agent HQ in the OpenAI tab that just opened
                  (<a [href]="signinUrl()" target="_blank" rel="noopener">open it again</a>).
                  Allow it to use your ChatGPT plan.</li>
                <li>Your browser then goes to <code>127.0.0.1:1455</code> and shows a
                  “can't connect” page. That's expected: Agent HQ runs on a different machine.</li>
                <li>Copy the whole address from that tab's address bar and paste it here.</li>
              </ol>
              <label>Address from the address bar
                <input name="callback" [(ngModel)]="callback" placeholder="http://127.0.0.1:1455/auth/callback?code=…"></label>
              <div class="actions">
                <button type="button" (click)="finishSignIn()" [disabled]="!callback.trim()">Finish sign-in</button>
                <button type="button" class="ghost" (click)="signinUrl.set('')">Cancel</button>
              </div>
            }
          </div>
        }
        @if (d.id && current()?.kind === 'grok') {
          <div class="signin">
            @if (current()?.grok?.connected) {
              @if (current()?.grok?.plan === 'none') {
                <p><span class="dot warn"></span> Signed in as <b>{{ current()?.grok?.account || 'your xAI account' }}</b>,
                  but this account has no Grok plan</p>
                <p class="hint">xAI gives it a request limit of 0, so agents on this provider can't run. The Grok plan
                  provider needs an active SuperGrok subscription, or X Premium+ on a linked X account. Sign in again
                  with an account that has one, or use an xAI API key with prepaid credits through an
                  OpenAI-compatible provider. Subscribed since? Choose Check again.</p>
              } @else {
                <p><span class="dot ok"></span> Signed in as <b>{{ current()?.grok?.account || 'your xAI account' }}</b></p>
              }
              <div class="actions">
                @if (current()?.grok?.plan === 'none') {
                  <button type="button" class="ghost" [disabled]="checkingGrok()" (click)="checkGrokPlan()">
                    {{ checkingGrok() ? 'Checking…' : 'Check again' }}</button>
                }
                <button type="button" class="ghost" (click)="startGrokSignIn()">Sign in again</button>
                <button type="button" class="ghost" (click)="disconnectGrok()">Disconnect</button>
              </div>
            } @else if (!grokSignIn()) {
              <p><span class="dot"></span> Not signed in.</p>
              <div class="actions"><button type="button" (click)="startGrokSignIn()">Sign in with xAI</button></div>
            }
            @if (grokSignIn(); as g) {
              <ol class="steps">
                <li>In the xAI tab that just opened (<a [href]="g.verification_uri_complete" target="_blank"
                  rel="noopener">open it again</a>), sign in with the account that has your subscription.</li>
                <li>Check the code matches <b class="code">{{ g.user_code }}</b>, then approve.
                  (The approval page may call the app Grok CLI: that's the sign-in Agent HQ uses.)</li>
                <li>That's it: this page finishes by itself once you've approved.</li>
              </ol>
              <p class="hint">Waiting for approval…</p>
              <div class="actions"><button type="button" class="ghost" (click)="cancelGrokSignIn()">Cancel</button></div>
            }
          </div>
        }
        <label class="check"><input type="checkbox" name="enabled" [(ngModel)]="d.enabled"> Enabled</label>
        @if (error()) { <p class="error">{{ error() }}</p> }
        <hq-form-save [of]="saving" [changed]="saving.changed()" [submit]="true" (cancel)="cancel()">
          @if (d.id) {
            <button type="button" class="ghost" (click)="test()">List models</button>
            <button type="button" class="danger" (click)="remove()">Delete</button>
          }
        </hq-form-save>
        @if (testing()) { <p class="hint">{{ testing() }}</p> }
        @if (models().length) {
          <h3>Available models ({{ models().length }})</h3>
          <table class="grid">
            <tr><th>Model</th><th>Details</th></tr>
            @for (m of models(); track m.id) { <tr><td><code>{{ m.id }}</code></td><td class="muted">{{ m.details }}</td></tr> }
          </table>
        }
      </form>
    } @else { <div class="empty">Select a provider or add one.</div> }
  </div>`,
})
export class ModelsPage implements OnInit, OnDestroy {
  private api = inject(Api);
  kinds = KINDS;
  providers = signal<ProviderInfo[]>([]);
  current = signal<ProviderInfo | null>(null);
  draft = signal<ProviderIn | null>(null);
  models = signal<ModelInfo[]>([]);
  testing = signal('');
  error = signal('');
  signinUrl = signal('');
  callback = '';
  grokSignIn = signal<GrokSignIn | null>(null);
  checkingGrok = signal(false);
  modelLimits: { model: string; n: number }[] = [];
  modelWindows: { model: string; n: number }[] = [];
  saving = new Saving<{ draft: ProviderIn; limits: { model: string; n: number }[]; windows: { model: string; n: number }[] }>(() => {
    const draft = this.draft();
    return draft && { draft, limits: this.modelLimits, windows: this.modelWindows };
  });
  leave() { return leaveUnsaved(this.saving.changed(), this.draft()?.name || 'the new provider'); }
  pick(p: ProviderInfo | null) { if (this.leave()) this.edit(p); }
  cancel() {
    if (!this.draft()?.id) { this.draft.set(null); return; }
    const was = this.saving.original();
    this.modelLimits = was.limits; this.modelWindows = was.windows;
    this.draft.set(was.draft);
  }
  private grokTimer: ReturnType<typeof setTimeout> | null = null;

  ngOnInit() { this.load(); }
  ngOnDestroy() { this.stopGrokPolling(); }
  signedInKind(k: ProviderKind) { return SIGN_IN_KINDS.includes(k); }
  signIn(p: ProviderInfo) { return p.kind === 'grok' ? p.grok : p.chatgpt; }
  load() { this.api.providers().subscribe(p => this.providers.set(p)); }
  kindInfo(k: ProviderKind) { return KINDS.find(x => x.kind === k)!; }
  kindLabel(k: ProviderKind) { return this.kindInfo(k).label.split(' (')[0]; }
  limitCount(p: ProviderInfo) { return Object.keys(p.model_max_concurrent ?? {}).length; }

  edit(p: ProviderInfo | null) {
    this.error.set(''); this.testing.set(''); this.models.set([]);
    this.signinUrl.set(''); this.callback = '';
    this.stopGrokPolling(); this.grokSignIn.set(null);
    this.current.set(p);
    this.modelLimits = Object.entries(p?.model_max_concurrent ?? {}).map(([model, n]) => ({ model, n }));
    this.modelWindows = Object.entries(p?.model_context_windows ?? {}).map(([model, n]) => ({ model, n }));
    this.draft.set(p ? { id: p.id, name: p.name, kind: p.kind, base_url: p.base_url, enabled: p.enabled, api_key: '',
                         max_concurrent: p.max_concurrent ?? 0, one_model_at_a_time: !!p.one_model_at_a_time }
                     : { name: '', kind: 'ollama', base_url: '', enabled: true, api_key: '', max_concurrent: 0,
                         one_model_at_a_time: false });
    this.saving.start(!p);
  }

  save() {
    const model_max_concurrent: Record<string, number> = {};
    for (const r of this.modelLimits) {
      if (r.model?.trim() && r.n > 0) model_max_concurrent[r.model.trim()] = Math.floor(r.n);
    }
    const model_context_windows: Record<string, number> = {};
    for (const r of this.modelWindows) {
      if (r.model?.trim() && r.n >= 1024) model_context_windows[r.model.trim()] = Math.floor(r.n);
    }
    this.error.set('');
    this.saving.run(this.api.saveProvider({ ...this.draft()!, model_max_concurrent, model_context_windows }), p => {
      this.load(); this.edit(p);
      if (!this.signedInKind(p.kind) || this.signIn(p)?.connected) this.test();
    });
  }

  test() {
    const id = this.draft()?.id;
    if (!id) return;
    this.models.set([]); this.testing.set('Asking the provider for its models…');
    this.api.providerModels(id).subscribe({
      next: m => { this.models.set(m); this.testing.set(m.length ? '' : 'Connected, but it offers no models.'); },
      error: e => this.testing.set(e.error?.detail ?? 'Could not reach the provider'),
    });
  }

  startSignIn() {
    const id = this.current()?.id;
    if (!id) return;
    this.error.set('');
    // Open the tab first (inside the click), then point it at OpenAI: avoids popup blockers.
    const tab = window.open('', '_blank');
    this.api.chatgptStart(id).subscribe({
      next: r => {
        this.signinUrl.set(r.url); this.callback = '';
        if (tab) { tab.opener = null; tab.location.href = r.url; }
      },
      error: e => { tab?.close(); this.error.set(e.error?.detail ?? 'Could not start the sign-in'); },
    });
  }

  finishSignIn() {
    const id = this.current()?.id;
    if (!id) return;
    this.error.set(''); this.testing.set('Finishing sign-in…');
    this.api.chatgptFinish(id, this.callback).subscribe({
      next: p => { this.load(); this.edit(p); this.test(); },
      error: e => { this.testing.set(''); this.error.set(e.error?.detail ?? 'Sign-in failed'); },
    });
  }

  disconnect() {
    const p = this.current();
    if (!p || !confirm(`Disconnect ${p.name} from your ChatGPT account? Agents using it will stop working ` +
                       `until you sign in again. (To revoke access entirely, also remove Agent HQ in your ChatGPT settings.)`)) return;
    this.api.chatgptDisconnect(p.id).subscribe(x => { this.load(); this.edit(x); });
  }

  startGrokSignIn() {
    const id = this.current()?.id;
    if (!id) return;
    this.error.set(''); this.stopGrokPolling();
    const tab = window.open('', '_blank');  // opened inside the click, so popup blockers allow it
    this.api.grokStart(id).subscribe({
      next: g => {
        this.grokSignIn.set(g);
        if (tab) { tab.opener = null; tab.location.href = g.verification_uri_complete; }
        this.pollGrok(id, g.interval);
      },
      error: e => { tab?.close(); this.error.set(e.error?.detail ?? 'Could not start the sign-in'); },
    });
  }

  private pollGrok(id: string, interval: number) {
    this.grokTimer = setTimeout(() => {
      this.api.grokPoll(id).subscribe({
        next: r => {
          if (r.state === 'done' && r.provider) { this.load(); this.edit(r.provider); this.test(); }
          else if (this.grokSignIn()) this.pollGrok(id, r.interval ?? interval);
        },
        error: e => { this.grokSignIn.set(null); this.error.set(e.error?.detail ?? 'Sign-in failed'); },
      });
    }, Math.max(interval, 2) * 1000);
  }

  private stopGrokPolling() {
    if (this.grokTimer) { clearTimeout(this.grokTimer); this.grokTimer = null; }
  }

  cancelGrokSignIn() {
    const id = this.current()?.id;
    this.stopGrokPolling(); this.grokSignIn.set(null);
    if (id) this.api.grokCancel(id).subscribe();
  }

  checkGrokPlan() {
    const id = this.current()?.id;
    if (!id) return;
    this.error.set(''); this.checkingGrok.set(true);
    this.api.grokCheck(id).subscribe({
      next: x => { this.checkingGrok.set(false); this.load(); this.edit(x); },
      error: e => { this.checkingGrok.set(false); this.error.set(e.error?.detail ?? 'Could not check the plan'); },
    });
  }

  disconnectGrok() {
    const p = this.current();
    if (!p || !confirm(`Disconnect ${p.name} from your xAI account? Agents using it will stop working ` +
                       `until you sign in again.`)) return;
    this.api.grokDisconnect(p.id).subscribe(x => { this.load(); this.edit(x); });
  }

  clearKey() {
    const p = this.current();
    if (!p || !confirm(`Remove the stored API key for ${p.name}?`)) return;
    this.api.clearProviderKey(p).subscribe(x => { this.load(); this.edit(x); });
  }

  remove() {
    const d = this.draft()!;
    if (!confirm(`Delete provider ${d.name}?`)) return;
    this.api.deleteProvider(d.id!).subscribe({
      next: () => { this.draft.set(null); this.current.set(null); this.load(); },
      error: e => this.error.set(e.error?.detail ?? 'Delete failed'),
    });
  }
}

import { Component, OnDestroy, OnInit, computed, inject, signal, viewChild } from '@angular/core';
import { firstValueFrom } from 'rxjs';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { Api, SpeechInfo } from './api.service';
import { Icon } from './icon';
import { SettingSave } from './setting-rows';
import { leaveUnsaved, savedAt } from './saving';
import { Voice } from './voice';
import { VoicePicker, builtInVoices } from './voice-picker';
import { SpeechServers } from './speech-servers';

/** What was changed and not saved yet. */
interface Edits { listen?: string; live?: string; speak?: { voice: string; model: string }; }

/** The saved choice under Listen with, as the key of its entry: '' is the built-in server. */
function listenedWith(i: SpeechInfo | null): string {
  return i?.listening?.server ? `${i.listening.server}:${i.listening.model}` : '';
}

/** The same for Show words while I talk: '' is off. */
function liveWith(i: SpeechInfo | null): string { return i?.live?.server ? `${i.live.server}:${i.live.model}` : ''; }

/** Settings → Voice: the speech servers, which of them listens and speaks. How voice behaves is set per agent. */
@Component({
  selector: 'hq-voice',
  imports: [FormsModule, DatePipe, RouterLink, Icon, VoicePicker, SpeechServers, SettingSave],
  template: `
  <div class="voice-page embedder">
    <h2>Voice</h2>
    <p class="hint">Talk to agents with the microphone in a chat, and have their replies read aloud. It all runs on
      your own servers: what you say is turned into text and dropped, and nothing goes to a cloud service.</p>

    @if (info(); as i) {
      <h3>Speech servers</h3>
      <p class="hint inline-hint">They turn what you say into text and read replies aloud. Agent HQ looks after the built-in one. Add your own
        for other models and voices, such as one made from a recording.</p>
      <section class="speech-server">
        <div class="speech-head">
          <strong>Built in</strong>
          <span class="pill" [class.done]="i.enabled && i.status === 'ready'"
            [class.failed]="i.enabled && (i.status === 'error' || i.status === 'unhealthy')">{{ i.enabled ? i.status : 'off' }}</span>
          <span class="muted speech-url">this server's CPU</span>
          @if (i.enabled) {
            <span class="speech-acts">
              <button type="button" class="ghost" (click)="act('check')" [disabled]="busy()">Check now</button>
              <button type="button" class="ghost" (click)="act('restart')" [disabled]="busy()">Restart</button>
              <button type="button" class="ghost" (click)="editing.set(!editing())">Settings</button>
              <button type="button" class="danger" (click)="remove()" [disabled]="busy()">Remove</button></span>
          }
        </div>
        @if (i.enabled) {
          @if (i.message) { <p class="hint inline-hint">{{ i.message }}</p> }
          @if (i.error) { <p class="error">{{ i.error }}</p> }
          @if (i.log_tail) {
            <details [open]="i.status === 'error'"><summary>Its last log lines</summary><pre class="log">{{ i.log_tail }}</pre></details>
          }
          <p class="hint inline-hint speech-models">Listens with <span class="pill" [class.done]="i.status === 'ready'">Whisper · {{ listenLabel() }}</span></p>
          <p class="hint inline-hint speech-models">Speaks with <span class="pill" [class.done]="i.status === 'ready'">Kokoro</span></p>
          @if (i.voices.length) {
            <details class="speech-stock"><summary>{{ i.voices.length }} voices</summary>
              @for (g of stock(); track g.name) {
                <p class="hint inline-hint">{{ g.name }}</p>
                <div class="speech-chips">
                  @for (v of g.voices; track v.id) {
                    <button type="button" class="ghost" (click)="voice.sample('stock/' + v.id, 'Hello. This is how I sound when I read a reply to you.', v.id)"
                            [attr.aria-label]="'Hear ' + v.name" [disabled]="!i.can_speak">
                      <hq-icon [name]="voice.reading() === 'stock/' + v.id ? 'square' : 'speaker'" [size]="13" /> {{ v.name }}</button>
                  }
                </div>
              }
            </details>
          }
          @if (i.ok_at) {
            <p class="hint inline-hint">Last checked by speaking a sentence ({{ i.speak_ms }} ms) and transcribing it
              ({{ i.listen_ms }} ms), {{ i.ok_at | date:'MMM d, h:mm a' }}.</p>
          }
        } @else {
          <p class="hint inline-hint">Listens with Whisper and speaks with Kokoro, in a container Agent HQ deploys, checks and
            restarts for you. The first start downloads about 1 GB for the image, plus the two models.</p>
          @if (!i.docker) {
            <p class="hint inline-hint">Agent HQ has no Docker access, so it can't run it: start the
              <code>docker-proxy</code> service and set <code>AHQ_DOCKER_URL</code>.</p>
          }
        }
        @if (!i.enabled || editing()) {
          <label>Listening model <small>what turns your speech into text</small>
            <select name="listen" [(ngModel)]="form.listen_model">
              @for (m of i.listen_models; track m.id) { <option [value]="m.id">{{ m.label }}</option> }
            </select></label>
          <p class="hint inline-hint">The accurate ones take about three times as long. Try the fast one first: it gets your
            agents' names as a hint, so it spells them right.</p>
          <div class="inline">
            <label>CPUs<input name="cpus" type="number" min="0.5" max="64" step="0.5" [(ngModel)]="form.cpus"></label>
            <label>Memory (GB)<input name="mem" type="number" min="2" max="64" [(ngModel)]="form.memory_gb"></label>
          </div>
          <p class="hint inline-hint">More CPUs make it answer sooner. In a virtual machine, a CPU type that passes AVX2
            through (Proxmox: <em>host</em>) helps more.</p>
          <div class="actions"><button (click)="deploy()" [disabled]="busy() || !i.docker">{{ i.enabled ? 'Apply' : 'Turn on voice' }}</button></div>
        }
        @if (notice()) { <p class="hint inline-hint">{{ notice() }}</p> }
      </section>

      <hq-speech-servers />

      @if (listeners().length) {
        <h3>Listen with</h3>
        <select class="listen-with" name="listenwith" aria-label="Listen with" [ngModel]="listenKey()" (ngModelChange)="edit({ listen: $event })">
          @for (l of listeners(); track l.key) { <option [value]="l.key">{{ l.label }}</option> }
        </select>
        <p class="hint inline-hint">Turns what you say into text.{{ i.enabled && listenKey() ? ' The built-in server listens instead when this one is away.' : '' }}
          {{ listeners().length === 1 && i.enabled ? 'A speech server of yours that can listen shows up here too.' : '' }}</p>
      }
      @if (liveModels().length) {
        <h3>Show words while I talk</h3>
        <select class="listen-with" name="livewith" aria-label="Show words while I talk" [ngModel]="liveKey()" (ngModelChange)="edit({ live: $event })">
          <option value="">Off</option>
          @for (l of liveModels(); track l.key) { <option [value]="l.key">{{ l.label }}</option> }
        </select>
        <p class="hint inline-hint">For the microphone in a chat: your words appear in the message box as you say them. {{ i.can_listen
          ? 'Voice mode and recordings keep using Listen with, and so does the microphone when this fails.'
          : 'The microphone also needs something to listen with, for when this fails: turn on the built-in server, or add one that takes recordings.' }}</p>
      }
      @if (i.can_speak) {
        <h3>Speak with</h3>
        <hq-voice-picker label="Default voice" [voice]="speak().voice" [voiceModel]="speak().model" (picked)="edit({ speak: $event })" />
        <p class="hint inline-hint">The default voice, for agents without one of their own. Give an agent one on
          <a routerLink="/settings/agents">Agents</a>.</p>
      }
      @if (i.can_speak || i.can_listen) {
        <p class="hint inline-hint">How voice behaves (reading replies aloud, sending what you say right away, updates while it works)
          and which model answers in voice mode are set for each agent, under <strong>Voice</strong> on <a routerLink="/settings/agents">Agents</a>.</p>
        @if (i.can_listen) {
        <h3>Try the microphone</h3>
        @if (edits().listen !== undefined) { <p class="hint inline-hint">This uses the saved choice under Listen with.</p> }
        @if (voice.micProblem(); as p) { <p class="hint inline-hint">{{ p }}.</p> }
        @else {
          <div class="actions"><button class="ghost" (click)="tryMic()" [disabled]="voice.transcribing() || !voice.usable()">
            <hq-icon [name]="voice.recording() ? 'square' : 'mic'" [size]="15" />
            {{ voice.recording() ? 'Stop' : voice.transcribing() ? 'Listening…' : 'Record' }}</button></div>
          @if (heard()) { <p>It heard: <em>{{ heard() }}</em></p> }
        }
        }
        @if (voice.standIn(); as n) { <p class="hint inline-hint needs-hint">{{ n }}</p> }
        @if (voice.error()) { <p class="error">{{ voice.error() }}</p> }
        <hq-setting-save [count]="count()" [busy]="saving()" [note]="saved()" [error]="failed()" (save)="save()" (cancel)="undo()" />
      }
    }
  </div>`,
})
export class VoicePage implements OnInit, OnDestroy {
  private api = inject(Api);
  voice = inject(Voice);
  info = this.voice.info;
  busy = signal(false);
  editing = signal(false);
  notice = signal('');
  heard = signal('');
  stock = computed(() => builtInVoices(this.info()));
  listenLabel = computed(() => this.info()?.listen_models.find(m => m.id === this.info()?.listen_model)?.label ?? this.info()?.listen_model);
  /** Everything that can turn speech into text; '' is the built-in server. */
  listeners = computed(() => {
    const i = this.info();
    return [...(i?.enabled ? [{ key: '', label: 'Whisper (built in)' }] : []),
      ...(i?.servers ?? []).filter(s => s.enabled).flatMap(s => s.listens_with.map(m => ({
        key: `${s.id}:${m}`, label: `${m} (${s.name}${s.error ? ', not answering' : ''})` })))];
  });
  /** Everything that can give the text while you talk. */
  liveModels = computed(() => (this.info()?.servers ?? []).filter(s => s.enabled).flatMap(s => s.listens_live.map(m => ({
    key: `${s.id}:${m}`, label: `${m} (${s.name}${s.error ? ', not answering' : ''})` }))));
  // ---- the choices below the servers: kept here until Save
  edits = signal<Edits>({});
  saving = signal(false);
  saved = signal('');
  failed = signal('');
  listenKey = computed(() => this.edits().listen ?? listenedWith(this.info()));
  liveKey = computed(() => this.edits().live ?? liveWith(this.info()));
  speak = computed(() => this.edits().speak ?? { voice: this.info()?.voice ?? '', model: this.info()?.voice_model ?? '' });
  count = computed(() => Object.keys(this.edits()).length);

  /** A choice you changed. Back to what it was isn't a change. */
  edit(change: Edits) {
    const i = this.info(), next = { ...this.edits(), ...change };
    if (next.listen === listenedWith(i)) delete next.listen;
    if (next.live === liveWith(i)) delete next.live;
    if (next.speak && next.speak.voice === i?.voice && next.speak.model === i?.voice_model) delete next.speak;
    this.edits.set(next);
    this.saved.set('');
    this.failed.set('');
  }
  undo() { this.edits.set({}); this.saved.set(''); this.failed.set(''); }

  /** Save, then read the settings back: only what the server really has counts as saved. */
  async save() {
    const e = this.edits();
    this.saving.set(true);
    this.saved.set('');
    this.failed.set('');
    const wrong: string[] = [], left: Edits = {};
    const failure = (what: string, err: unknown) => wrong.push(`${what}: ${(err as { error?: { detail?: unknown } })?.error?.detail ?? 'Agent HQ didn\'t answer'}`);
    try {
      if (e.listen !== undefined) {
        const at = e.listen.indexOf(':');
        await firstValueFrom(at < 0 ? this.api.setListening('', '') : this.api.setListening(e.listen.slice(0, at), e.listen.slice(at + 1)));
      }
    } catch (err) { failure('Listen with wasn\'t saved', err); left.listen = e.listen; }
    try {
      if (e.live !== undefined) {
        const at = e.live.indexOf(':');
        await firstValueFrom(at < 0 ? this.api.setLive('', '') : this.api.setLive(e.live.slice(0, at), e.live.slice(at + 1)));
      }
    } catch (err) { failure('Show words while I talk wasn\'t saved', err); left.live = e.live; }
    try { if (e.speak) await firstValueFrom(this.api.setDefaultVoice(e.speak.voice, e.speak.model)); }
    catch (err) { failure('Speak with wasn\'t saved', err); left.speak = e.speak; }
    if (e.listen !== undefined || e.live !== undefined || e.speak) {
      try {
        const now = await firstValueFrom(this.api.speech());
        if (e.listen !== undefined && left.listen === undefined && listenedWith(now) !== e.listen) { wrong.push('Listen with didn\'t change'); left.listen = e.listen; }
        if (e.live !== undefined && left.live === undefined && liveWith(now) !== e.live) { wrong.push('Show words while I talk didn\'t change'); left.live = e.live; }
        if (e.speak && !left.speak && (now.voice !== e.speak.voice || now.voice_model !== e.speak.model)) { wrong.push('Speak with didn\'t change'); left.speak = e.speak; }
        this.show(now);
      } catch (err) { if (!wrong.length) failure('Couldn\'t check that it was saved', err); left.listen ??= e.listen; left.live ??= e.live; left.speak ??= e.speak; }
    }
    for (const k of Object.keys(left) as (keyof Edits)[]) if (left[k] === undefined) delete left[k];
    this.edits.set(left);
    this.saving.set(false);
    if (wrong.length) this.failed.set(wrong.join('. ') + '.');
    else this.saved.set(savedAt());
  }
  private servers = viewChild(SpeechServers);
  leave() { return leaveUnsaved(this.count() > 0, 'Voice') && (this.servers()?.leave() ?? true); }

  form = { listen_model: '', cpus: 4, memory_gb: 3 };
  private timer?: ReturnType<typeof setTimeout>;

  ngOnInit() { this.load(true); }
  ngOnDestroy() { clearTimeout(this.timer); this.voice.drop(); this.voice.quiet(); }

  private load(first = false) {
    this.api.speech().subscribe({ next: i => this.show(i, first), error: () => { this.timer = setTimeout(() => this.load(first), 5000); } });
  }
  private show(i: SpeechInfo, fill = false) {
    clearTimeout(this.timer);
    this.info.set(i);
    if (fill) this.form = { listen_model: i.listen_model, cpus: i.cpus, memory_gb: i.memory_gb };
    if (i.enabled && (i.status === 'pulling' || i.status === 'starting')) this.timer = setTimeout(() => this.load(), 3000);
    else if (i.enabled) this.notice.set('');
  }
  private run(req: ReturnType<Api['speech']>, after = '') {
    this.busy.set(true);
    this.notice.set('');
    req.subscribe({
      next: i => { this.busy.set(false); this.notice.set(after); this.show(i); },
      error: e => { this.busy.set(false); this.notice.set(e.error?.detail ?? 'That didn\'t work'); },
    });
  }
  deploy() { this.editing.set(false); this.run(this.api.deploySpeech(this.form), 'The first start takes a few minutes.'); }
  act(what: 'check' | 'restart') { this.run(what === 'check' ? this.api.checkSpeech() : this.api.restartSpeech()); }
  remove() {
    if (!confirm('Turn off and remove the built-in speech server?')) return;
    const models = confirm('Also delete the models it downloaded? (OK deletes them; Cancel keeps them for next time.)');
    this.run(this.api.removeSpeech(models), 'Removed.');
  }
  tryMic() {
    if (this.voice.recording()) { this.voice.finish(); return; }
    this.heard.set('');
    this.voice.record(text => this.heard.set(text));
  }
}

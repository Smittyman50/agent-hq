import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { Api, SpeechInfo } from './api.service';
import { Icon } from './icon';
import { Voice } from './voice';
import { VoicePicker } from './voice-picker';
import { SpeechServers } from './speech-servers';

/** Settings → Voice: the speech service, the default voice, and how voice behaves in this browser. */
@Component({
  selector: 'hq-voice',
  imports: [FormsModule, DatePipe, RouterLink, Icon, VoicePicker, SpeechServers],
  template: `
  <div class="voice-page embedder">
    <h2>Voice</h2>
    <p class="hint">Talk to agents with the microphone in a chat, and have their replies read aloud. It all runs on
      your own servers: what you say is turned into text and dropped, and nothing goes to a cloud service.</p>

    @if (info(); as i) {
      <h3>Speech service</h3>
      @if (i.enabled) {
        <p><span class="pill" [class.done]="i.status === 'ready'"
             [class.failed]="i.status === 'error' || i.status === 'unhealthy'">{{ i.status }}</span></p>
        @if (i.message) { <p class="hint inline-hint">{{ i.message }}</p> }
        @if (i.error) { <p class="error">{{ i.error }}</p> }
        @if (i.log_tail) {
          <details [open]="i.status === 'error'"><summary>Its last log lines</summary><pre class="log">{{ i.log_tail }}</pre></details>
        }
        @if (i.ok_at) {
          <p class="hint inline-hint">Last checked by speaking a sentence ({{ i.speak_ms }} ms) and transcribing it
            ({{ i.listen_ms }} ms), {{ i.ok_at | date:'MMM d, h:mm a' }}.</p>
        }
        <div class="actions">
          <button class="ghost" (click)="act('check')" [disabled]="busy()">Check now</button>
          <button class="ghost" (click)="act('restart')" [disabled]="busy()">Restart</button>
          <button class="ghost" (click)="editing.set(!editing())">Settings</button>
          <button class="danger" (click)="remove()" [disabled]="busy()">Remove</button>
        </div>
      } @else {
        <p class="hint inline-hint">Agent HQ runs it on this server's CPU, in a container it deploys, checks and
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

      <hq-speech-servers />

      @if (i.can_speak) {
        <h3>Default voice</h3>
        <hq-voice-picker label="Default voice" [voice]="i.voice" [voiceModel]="i.voice_model" (picked)="setVoice($event)" />
        <p class="hint inline-hint">For agents without a voice of their own. Give an agent one on
          <a routerLink="/settings/agents">Agents</a>.</p>

        <h3>In this browser</h3>
        <label class="check"><input type="checkbox" [ngModel]="voice.readAloud()" (ngModelChange)="voice.setReadAloud($event)">
          Read new replies aloud <small>in the chat you have open</small></label>
        <label class="check"><input type="checkbox" [ngModel]="voice.brief()" (ngModelChange)="voice.setBrief($event)">
          Only the start of long ones <small>about 600 characters; the speaker under a reply always reads all of it</small></label>
        <label class="check"><input type="checkbox" [ngModel]="voice.sendAtOnce()" (ngModelChange)="voice.setSendAtOnce($event)">
          Send what I say right away <small>off: it lands in the message box, so you can check it first</small></label>
        @if (i.enabled) {
        <h3>Try the microphone</h3>
        @if (voice.micProblem(); as p) { <p class="hint inline-hint">{{ p }}.</p> }
        @else {
          <div class="actions"><button class="ghost" (click)="tryMic()" [disabled]="voice.transcribing() || !voice.usable()">
            <hq-icon [name]="voice.recording() ? 'square' : 'mic'" [size]="15" />
            {{ voice.recording() ? 'Stop' : voice.transcribing() ? 'Listening…' : 'Record' }}</button></div>
          @if (heard()) { <p>It heard: <em>{{ heard() }}</em></p> }
        }
        }
        @if (voice.error()) { <p class="error">{{ voice.error() }}</p> }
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
  setVoice(v: { voice: string; model: string }) { this.run(this.api.setDefaultVoice(v.voice, v.model)); }
  remove() {
    if (!confirm('Turn voice off and remove the speech service?')) return;
    const models = confirm('Also delete the models it downloaded? (OK deletes them; Cancel keeps them for next time.)');
    this.run(this.api.removeSpeech(models), 'Removed.');
  }
  tryMic() {
    if (this.voice.recording()) { this.voice.finish(); return; }
    this.heard.set('');
    this.voice.record(text => this.heard.set(text));
  }
}

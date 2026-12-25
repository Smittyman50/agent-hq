import { DatePipe } from '@angular/common';
import { Component, OnDestroy, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Api, RecordingCheck, ServerVoice, SpeechInfo, SpeechServer } from './api.service';
import { Icon } from './icon';
import { Voice } from './voice';

interface NewVoice {
  server: string; name: string; person: string; transcript: string; permission: boolean;
  sound: Blob | null; file: string; url: string; check: RecordingCheck | null;
}

/** Settings → Voice: your own speech servers, and voices made from recordings on them. */
@Component({
  selector: 'hq-speech-servers',
  imports: [FormsModule, DatePipe, Icon],
  template: `
    <h3>Speech servers</h3>
    <p class="hint inline-hint">Voices from a speech server of your own, such as Qwen3-TTS, which can also make a voice
      from a recording. Wherever you choose a voice, you pick
      a speech model first and then see the voices it has.</p>
    @for (s of voice.info()?.servers ?? []; track s.id) {
      <section class="speech-server">
        <div class="speech-head">
          <strong>{{ s.name }}</strong>
          <span class="pill" [class.done]="s.enabled && !s.error" [class.failed]="s.enabled && s.error">
            {{ !s.enabled ? 'off' : s.error ? 'not answering' : 'ready' }}</span>
          <span class="muted speech-url" [title]="s.url + (s.model ? ' · ' + s.model : '')">{{ s.url }}@if (s.model && s.models.length < 2) { · {{ s.model }} }</span>
          <span class="speech-acts"><button type="button" class="ghost" (click)="run(api.checkSpeechServer(s.id))" [disabled]="busy()">Check now</button>
          <button type="button" class="ghost" (click)="edit(s)">Edit</button>
          <button type="button" class="danger" (click)="remove(s)" [disabled]="busy()">Remove</button></span>
        </div>
        @if (s.error && s.enabled) { <p class="error">{{ s.error }}. Until it's back, a stock voice reads instead.</p> }
        @if (s.models.length > 1) {
          <p class="hint inline-hint speech-models">Models
            @for (m of s.models; track m.id) {
              <span class="pill" [class.done]="m.loaded" [title]="m.loaded ? 'Loaded: speaks right away' : m.loaded === false ? 'Loaded by the first request for it, which takes several seconds' : ''">
                {{ m.id }}{{ m.default ? ' · default' : '' }}{{ m.loaded ? ' · loaded' : m.loaded === false ? ' · loads when needed' : '' }}</span>
            }</p>
        }
        @for (v of s.voices; track v.id) {
          <div class="speech-voice">
            <span class="speech-name"><strong>{{ v.name }}</strong>
              @if (!v.here) { <span class="pill failed">missing on the server</span> }
              <span class="muted">
                @if (v.library; as l) { {{ l.person }} · agreed {{ l.confirmed_at | date:'MMM d, y' }} }
                @else { added on the server }
                @if (s.models.length > 1 && v.models.length === 1) { · {{ v.models[0] }} only }
                @if (v.agents.length) { · used by {{ v.agents.join(', ') }} }
              </span></span>
            @for (m of v.models.length > 1 ? v.models : ['']; track m) {
              <button type="button" class="ghost" (click)="hear(v, m)" [disabled]="!v.here || !s.enabled">
                <hq-icon [name]="voice.reading() === v.id + '/' + m ? 'square' : 'speaker'" [size]="14" />
                {{ voice.reading() === v.id + '/' + m ? 'Stop' : m ? 'Hear ' + m : 'Hear it' }}</button>
            }
            @if (v.library) { <button type="button" class="danger" (click)="deleteVoice(v)" [disabled]="busy()">Delete</button> }
          </div>
        } @empty { <p class="hint inline-hint">No voices on it yet.</p> }
        @if (s.clones && s.enabled && !s.error) {
          <p class="hint inline-hint">{{ s.saves_voices ? 'Recordings are kept on this server only.'
            : 'This server forgets its voices when it restarts, so Agent HQ keeps the recordings and adds them again.' }}</p>
          @if (draft(); as d) { @if (d.server === s.id) {
            <form class="speech-new" (ngSubmit)="add(d)">
              <h3>New voice</h3>
              <p class="hint inline-hint">Use 10 to 15 seconds of one person talking naturally, in a quiet room. To record it here,
                this is about the right length to read out:</p>
              <blockquote>{{ script }}</blockquote>
              @if (s.tells_models) {
                <p class="hint inline-hint">This server takes up to 60 seconds. More speech can carry more of someone's accent and
                  the ways their voice rises and falls, but some of its models only take 30. After you add the voice, you see which ones speak it.</p>
              }
              <div class="actions">
                <label class="ghost file">Choose a file<input type="file" accept="audio/*,video/*" (change)="pick(d, $event)"></label>
                @if (!voice.micProblem()) {
                  <button type="button" class="ghost" (click)="record(d)" [disabled]="voice.transcribing()">
                    <hq-icon [name]="voice.recording() ? 'square' : 'mic'" [size]="15" /> {{ voice.recording() ? 'Finish' : 'Record' }}</button>
                }
                @if (checking()) { <span class="muted">Listening to it…</span> }
              </div>
              @if (voice.error()) { <p class="error">{{ voice.error() }}</p> }
              @if (d.check; as c) {
                <audio controls [src]="d.url"></audio>
                <p class="hint inline-hint">{{ c.seconds }} seconds of speech.@if (!c.advice.length) { It sounds good. }</p>
                @for (a of c.advice; track a) { <p class="hint inline-hint needs-hint">{{ a }}</p> }
                <label>What's said in it <small>word for word: correct it if it's wrong{{ s.tells_models ? ', or leave it empty for only the models that don\\'t need it' : '' }}</small>
                  <textarea name="transcript" rows="3" [(ngModel)]="d.transcript"></textarea></label>
                <div class="inline">
                  <label>Name of the voice<input name="voicename" [(ngModel)]="d.name" maxlength="64" autocomplete="off"></label>
                  <label>Whose voice it is<input name="person" [(ngModel)]="d.person" maxlength="120" autocomplete="off"></label>
                </div>
                <label class="check"><input type="checkbox" name="permission" [(ngModel)]="d.permission">
                  This person agreed to have their voice used here <small>your name and today's date are kept with it</small></label>
              }
              <div class="actions">
                <button type="submit" [disabled]="busy() || !d.check || !d.permission || !d.name.trim() || !d.person.trim() || (!s.tells_models && !d.transcript.trim())">
                  {{ busy() ? 'Making it…' : 'Make the voice' }}</button>
                <button type="button" class="ghost" (click)="close()">Cancel</button>
              </div>
            </form>
          } } @else { <div class="actions"><button type="button" class="ghost" (click)="open(s)">+ New voice from a recording</button></div> }
        }
      </section>
    }
    @if (form(); as f) {
      <form class="speech-server" (ngSubmit)="save(f)">
        <div class="inline">
          <label>Name<input name="srvname" [(ngModel)]="f.name" maxlength="60" autocomplete="off"></label>
          <label>Address<input name="srvurl" [(ngModel)]="f.url" placeholder="http://speech.example.com:8880" autocomplete="off"></label>
        </div>
        <label>API key <small>{{ f.has_key ? 'set; leave empty to keep it' : 'if it needs one' }}</small>
          <input name="srvkey" type="password" [(ngModel)]="f.key" autocomplete="new-password"></label>
        <label class="check"><input type="checkbox" name="srvon" [(ngModel)]="f.enabled"> On</label>
        <div class="actions">
          <button type="submit" [disabled]="busy() || !f.name.trim() || !f.url.trim()">{{ busy() ? 'Trying it…' : 'Save' }}</button>
          <button type="button" class="ghost" (click)="form.set(null)">Cancel</button>
        </div>
      </form>
    } @else { <div class="actions"><button type="button" class="ghost" (click)="edit(null)">+ Add speech server</button></div> }
    @if (problem()) { <p class="error">{{ problem() }}</p> }`,
})
export class SpeechServers implements OnDestroy {
  api = inject(Api);
  voice = inject(Voice);
  busy = signal(false);
  problem = signal('');
  checking = signal(false);
  form = signal<{ id: string | null; name: string; url: string; key: string; has_key: boolean; enabled: boolean } | null>(null);
  draft = signal<NewVoice | null>(null);
  readonly script = 'Good morning. I had a look at everything before breakfast, and it all seems to be running well. '
    + 'There was one small thing in the kitchen, but I fixed it myself. Shall we go over the rest together this afternoon?';

  ngOnDestroy() { this.close(); }

  run(req: ReturnType<Api['speech']>, then?: () => void) {
    this.busy.set(true);
    this.problem.set('');
    req.subscribe({
      next: i => { this.busy.set(false); this.voice.info.set(i); then?.(); },
      error: e => { this.busy.set(false); this.problem.set(typeof e.error?.detail === 'string' ? e.error.detail : 'That didn\'t work'); },
    });
  }
  edit(s: SpeechServer | null) {
    this.problem.set('');
    this.form.set(s ? { id: s.id, name: s.name, url: s.url, key: '', has_key: s.has_key, enabled: s.enabled }
      : { id: null, name: '', url: '', key: '', has_key: false, enabled: true });
  }
  save(f: NonNullable<ReturnType<typeof this.form>>) {
    this.run(this.api.saveSpeechServer(f.id, { name: f.name, url: f.url, api_key: f.key || null, enabled: f.enabled }), () => this.form.set(null));
  }
  remove(s: SpeechServer) {
    const copies = s.voices.filter(v => v.library?.copy_here).length;
    if (confirm(`Remove ${s.name}? Its voices stay on the server, and agents that use them go back to the default voice.`
      + (copies ? ` The recordings Agent HQ keeps for it (${copies}) are deleted.` : ''))) this.run(this.api.removeSpeechServer(s.id));
  }
  hear(v: ServerVoice, model: string) { this.voice.sample(v.id + '/' + model, 'Hello. This is how I sound when I read a reply to you.', v.id, model); }
  deleteVoice(v: ServerVoice) {
    const used = v.agents.length ? ` ${v.agents.join(', ')} will use the default voice.` : '';
    if (confirm(`Delete the voice ${v.name} and its recording? This can't be undone.${used}`)) this.run(this.api.deleteVoice(v.library!.id));
  }

  open(s: SpeechServer) {
    this.close();
    this.draft.set({ server: s.id, name: '', person: '', transcript: '', permission: false, sound: null, file: '', url: '', check: null });
  }
  close() {
    const d = this.draft();
    if (d?.url) URL.revokeObjectURL(d.url);
    if (this.voice.recording()) this.voice.drop();
    this.draft.set(null);
    this.problem.set('');
  }
  pick(d: NewVoice, e: Event) {
    const input = e.target as HTMLInputElement, f = input.files?.[0];
    input.value = '';
    if (f) this.take(d, f, f.name);
  }
  record(d: NewVoice) {
    if (this.voice.recording()) { this.voice.finish(); return; }
    this.voice.capture(async (sound, name) => this.take(d, sound, name), true);
  }
  private take(d: NewVoice, sound: Blob, file: string) {
    if (this.draft()?.server !== d.server) return;
    if (d.url) URL.revokeObjectURL(d.url);
    this.problem.set('');
    this.checking.set(true);
    this.draft.set({ ...d, sound: null, url: '', check: null });
    this.api.checkRecording(sound, file, d.server).subscribe({
      next: check => {
        this.checking.set(false);
        this.draft.update(x => x && { ...x, sound, file, url: URL.createObjectURL(sound), check, transcript: check.transcript, permission: false });
      },
      error: e => { this.checking.set(false); this.problem.set(typeof e.error?.detail === 'string' ? `That recording can't be used: ${e.error.detail}` : 'Could not read the recording'); },
    });
  }
  add(d: NewVoice) {
    if (!d.sound) return;
    this.run(this.api.addVoice(d.server, d.sound, d.file, { name: d.name, person: d.person, transcript: d.transcript, permission: d.permission }),
      () => this.close());
  }
}

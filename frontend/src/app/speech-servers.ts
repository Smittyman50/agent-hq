import { DatePipe } from '@angular/common';
import { Component, OnDestroy, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Api, RecordingCheck, RecordingFor, ServerVoice, SpeechServer, speakingModels } from './api.service';
import { Icon } from './icon';
import { FormSave, Saving, leaveUnsaved } from './saving';
import { Voice } from './voice';

interface NewVoice {
  server: string; model: string; name: string; person: string; transcript: string; permission: boolean;
  sound: Blob | null; file: string; url: string; check: RecordingCheck | null;
}

interface ServerForm { id: string | null; name: string; url: string; key: string; has_key: boolean; enabled: boolean; listen_model: string; }

/** Settings → Voice: your own speech servers, after the built-in one, and voices made from recordings on them. */
@Component({
  selector: 'hq-speech-servers',
  imports: [FormsModule, DatePipe, Icon, FormSave],
  template: `
    @for (s of voice.info()?.servers ?? []; track s.id) {
      <section class="speech-server">
        <div class="speech-head">
          <strong>{{ s.name }}</strong>
          <span class="pill" [class.done]="s.enabled && !s.error" [class.failed]="s.enabled && s.error">
            {{ !s.enabled ? 'off' : s.error ? 'not answering' : 'ready' }}</span>
          <span class="muted speech-url" [title]="s.url">{{ s.url }}</span>
          <span class="speech-acts"><button type="button" class="ghost" (click)="run(api.checkSpeechServer(s.id))" [disabled]="busy()">Check now</button>
          <button type="button" class="ghost" (click)="leave() && edit(s)">Edit</button>
          <button type="button" class="danger" (click)="remove(s)" [disabled]="busy()">Remove</button></span>
        </div>
        @if (s.error && s.enabled) { <p class="error">{{ s.error }}. Until it's back, the built-in server stands in, if it's on.</p> }
        @if (s.listens_with.length) {
          <p class="hint inline-hint speech-models">Listens with
            @for (m of listening(s); track m.id) {
              <span class="pill" [class.done]="m.loaded" [title]="m.loaded ? 'Loaded: listens right away' : m.loaded === false ? 'Loaded by the first request for it, which takes several seconds' : ''">
                {{ m.id }}{{ m.loaded ? ' · loaded' : m.loaded === false ? ' · loads when needed' : '' }}</span>
            }</p>
        }
        @if (s.listens_live.length) {
          <p class="hint inline-hint speech-models">Listens live with
            @for (m of listening(s, s.listens_live); track m.id) {
              <span class="pill" [class.done]="m.loaded" title="Gives the text while you're still talking">
                {{ m.id }}{{ m.loaded ? ' · loaded' : m.loaded === false ? ' · loads when needed' : '' }}</span>
            }</p>
        }
        @if (speaking(s).length) {
          <p class="hint inline-hint speech-models">Speaks with
            @for (m of speaking(s); track m.id) {
              <span class="pill" [class.done]="m.loaded" [title]="m.loaded ? 'Loaded: speaks right away' : m.loaded === false ? 'Loaded by the first request for it, which takes several seconds' : ''">
                {{ m.id }}{{ m.default && speaking(s).length > 1 ? ' · default' : '' }}{{ m.loaded ? ' · loaded' : m.loaded === false ? ' · loads when needed' : '' }}</span>
            }</p>
        }
        @for (v of s.voices; track v.id) {
          <div class="speech-voice">
            <span class="speech-name"><strong>{{ v.name }}</strong>
              @if (!v.here) { <span class="pill failed">missing on the server</span> }
              <span class="muted">
                @if (v.library; as l) { {{ l.person }} · agreed {{ l.confirmed_at | date:'MMM d, y' }} }
                @else { added on the server }
                @if (speaking(s).length > 1 && v.models.length === 1) { · {{ v.models[0] }} only }
                @if (v.agents.length) { · used by {{ v.agents.join(', ') }} }
              </span></span>
            @for (m of v.models.length > 1 ? v.models : ['']; track m) {
              <button type="button" class="ghost" (click)="hear(v, m)" [disabled]="!v.here || !s.enabled">
                <hq-icon [name]="voice.reading() === v.id + '/' + m ? 'square' : 'speaker'" [size]="14" />
                {{ voice.reading() === v.id + '/' + m ? 'Stop' : m ? 'Hear ' + m : 'Hear it' }}</button>
            }
            @if (v.library || (s.clones && s.enabled)) { <button type="button" class="danger" (click)="deleteVoice(s, v)" [disabled]="busy()">Delete</button> }
          </div>
        } @empty { @if (speaking(s).length || s.clones) { <p class="hint inline-hint">No voices on it yet.</p> } }
        @if (s.clones && s.enabled && !s.error) {
          <p class="hint inline-hint">{{ s.saves_voices ? 'Recordings are kept on this server only.'
            : 'This server forgets its voices when it restarts, so Agent HQ keeps the recordings and adds them again.' }}</p>
          @if (draft(); as d) { @if (d.server === s.id) { @let f = takes(s, d.model);
            <form class="speech-new" (ngSubmit)="add(d)">
              <h3>New voice</h3>
              @if (s.recording_for.length > 1) {
                <p class="inline-hint">Which speech models should speak it?</p>
                @for (c of s.recording_for; track c.model) {
                  <label class="check"><input type="radio" name="recordingfor" [value]="c.model" [checked]="c === f" [disabled]="checking() || voice.recording()"
                      (change)="choose(d, c.model)">
                    {{ named(c) }} <small>up to {{ c.seconds }} seconds{{ c.needs_text ? ', with a transcript' : ', transcript optional' }}</small></label>
                }
              }
              @if (f.seconds > 30) {
                <p class="hint inline-hint">Use {{ f.seconds / 2 }} to {{ f.seconds }} seconds of one person talking naturally, in a quiet room. More speech can
                  carry more of their accent and the way their voice rises and falls. The first words of a reply can then take longer to start.
                  Tell a story of your own, or read {{ f.seconds >= 55 ? 'this' : 'something like this' }} the way you'd say it to a friend:</p>
              } @else {
                <p class="hint inline-hint">Use 10 to 20 seconds of one person talking naturally, in a quiet room. To record it here,
                  this is about the right length to read out:</p>
              }
              <blockquote>{{ f.seconds >= 55 ? longScript : script }}</blockquote>
              <div class="actions">
                <label class="ghost file">Choose a file<input type="file" accept="audio/*,video/*" (change)="pick(d, $event)"></label>
                @if (!voice.micProblem()) {
                  <button type="button" class="ghost" (click)="record(d)" [disabled]="voice.transcribing()">
                    <hq-icon [name]="voice.recording() ? 'square' : 'mic'" [size]="15" /> {{ voice.recording() ? 'Finish' : 'Record' }}</button>
                }
                @if (voice.recording()) { <span class="muted">{{ spoken() }} of {{ f.seconds }} seconds</span> }
                @if (checking()) { <span class="muted">Listening to it…</span> }
              </div>
              @if (voice.error()) { <p class="error">{{ voice.error() }}</p> }
              @if (d.check; as c) {
                <audio controls [src]="d.url"></audio>
                @if (c.problem) {
                  <p class="error">{{ c.problem }} Use a shorter one{{ c.fits.length ? ', or make the voice for:' : '.' }}</p>
                  <div class="actions">
                    @for (m of c.fits; track m) { <button type="button" class="ghost" (click)="choose(d, m)">{{ named(takes(s, m)) }}</button> }
                  </div>
                } @else {
                <p class="hint inline-hint">{{ c.seconds }} seconds of speech.@if (!c.advice.length) { It sounds good. }</p>
                @for (a of c.advice; track a) { <p class="hint inline-hint needs-hint">{{ a }}</p> }
                <label>What's said in it <small>word for word: correct it if it's wrong{{ f.needs_text ? '' : ', or leave it empty' }}</small>
                  <textarea name="transcript" rows="3" [(ngModel)]="d.transcript"></textarea></label>
                <div class="inline">
                  <label>Name of the voice<input name="voicename" [(ngModel)]="d.name" maxlength="64" autocomplete="off"></label>
                  <label>Whose voice it is<input name="person" [(ngModel)]="d.person" maxlength="120" autocomplete="off"></label>
                </div>
                <label class="check"><input type="checkbox" name="permission" [(ngModel)]="d.permission">
                  This person agreed to have their voice used here <small>your name and today's date are kept with it</small></label>
                }
              }
              <div class="actions">
                <button type="submit" [disabled]="busy() || !d.check || !!d.check.problem || !d.permission || !d.name.trim() || !d.person.trim() || (f.needs_text && !d.transcript.trim())">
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
        <label>Listening model <small>only for a server that turns speech into text and doesn't say with which model</small>
          <input name="srvlisten" [(ngModel)]="f.listen_model" maxlength="200" autocomplete="off"></label>
        <label class="check"><input type="checkbox" name="srvon" [(ngModel)]="f.enabled"> On</label>
        <hq-form-save [of]="saving" [changed]="saving.changed()" [submit]="true" [flat]="true" [closable]="true"
          [blocked]="busy() || !f.name.trim() || !f.url.trim()" (cancel)="form.set(null)" />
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
  form = signal<ServerForm | null>(null);
  draft = signal<NewVoice | null>(null);
  saving = new Saving<ServerForm>(() => this.form());
  leave() { return leaveUnsaved(this.saving.changed(), this.form()?.name || 'the new speech server'); }
  readonly script = 'Good morning. I had a look at everything before breakfast, and it all seems to be running well. '
    + 'There was one small thing in the kitchen, but I fixed it myself. Shall we go over the rest together this afternoon?';

  /** Most of a minute, with the turns a voice takes: calm, curious, pleased, annoyed, warm. */
  readonly longScript = 'Good morning! I was up at six, put the coffee on, and stood at the window for a while. It rained all night, so the '
    + 'yard\'s a mess again. Wait, did you hear that? What was it? It sounded like it came from the roof. Never mind, it\'s only the wind. '
    + 'Anyway, I finally fixed that old radio. I plugged it in, the light came on, and it worked the first time! I couldn\'t believe it. '
    + 'The bill, though, was another story: two hundred and eighty-five dollars, and nobody could tell me why. That\'s not what I asked for. '
    + 'Still, it\'s been a good week. Call me when you\'re ready, and we\'ll go over the rest together this afternoon.';
  /** How long you've been recording, in seconds. */
  spoken = signal(0);
  private counter?: ReturnType<typeof setInterval>;

  ngOnDestroy() { this.close(); }

  /** The models it listens with, and whether each is loaded (null: it doesn't say). */
  listening = (s: SpeechServer, models = s.listens_with) => models.map(id => ({ id, loaded: s.models.find(m => m.id === id)?.loaded ?? null }));
  speaking = speakingModels;
  /** The recording a choice of models takes. */
  takes(s: SpeechServer, model: string): RecordingFor { return s.recording_for.find(c => c.model === model) ?? s.recording_for[0]; }
  named(c: RecordingFor) {
    return c.model ? `${c.model} only` : c.models.length > 1 ? `${c.models.slice(0, -1).join(', ')} and ${c.models.at(-1)}` : c.models[0] ?? 'This server';
  }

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
    this.form.set(s ? { id: s.id, name: s.name, url: s.url, key: '', has_key: s.has_key, enabled: s.enabled, listen_model: s.listen_model }
      : { id: null, name: '', url: '', key: '', has_key: false, enabled: true, listen_model: '' });
    this.saving.start(!s);
  }
  save(f: ServerForm) {
    this.problem.set('');
    this.saving.run(this.api.saveSpeechServer(f.id, { name: f.name, url: f.url, api_key: f.key || null, enabled: f.enabled, listen_model: f.listen_model }), i => {
      this.voice.info.set(i);
      const s = i.servers.find(x => f.id ? x.id === f.id : x.name === f.name.trim());
      if (s) this.edit(s); else this.form.set(null);
    });
  }
  remove(s: SpeechServer) {
    const copies = s.voices.filter(v => v.library?.copy_here).length;
    if (confirm(`Remove ${s.name}? Its voices stay on the server, and agents that use them go back to the default voice.`
      + (copies ? ` The recordings Agent HQ keeps for it (${copies}) are deleted.` : ''))) this.run(this.api.removeSpeechServer(s.id));
  }
  hear(v: ServerVoice, model: string) { this.voice.sample(v.id + '/' + model, 'Hello. This is how I sound when I read a reply to you.', v.id, model); }
  deleteVoice(s: SpeechServer, v: ServerVoice) {
    const used = v.agents.length ? ` ${v.agents.join(', ')} will use the default voice.` : '';
    const elsewhere = v.library ? '' : ` It wasn't made in this Agent HQ, so something else may use it too.`;
    if (!confirm(`Delete the voice ${v.name} and its recording from ${s.name}? This can't be undone.${used}${elsewhere}`)) return;
    this.run(v.library ? this.api.deleteVoice(v.library.id) : this.api.deleteServerVoice(s.id, v.id.slice(s.id.length + 1)));
  }

  open(s: SpeechServer) {
    this.close();
    this.draft.set({ server: s.id, model: '', name: '', person: '', transcript: '', permission: false, sound: null, file: '', url: '', check: null });
  }
  close() {
    clearInterval(this.counter);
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
    this.voice.capture(async (sound, name) => this.take(this.draft() ?? d, sound, name), true);
    clearInterval(this.counter);
    this.spoken.set(0);
    let since = 0;  // the browser may ask about the microphone first
    this.counter = setInterval(() => {
      if (this.voice.recording()) this.spoken.set(Math.floor((Date.now() - (since ||= Date.now())) / 1000));
      else if (since) clearInterval(this.counter);
    }, 250);
  }
  /** Make it for other models. A recording that's there is looked at again, and what you typed stays. */
  choose(d: NewVoice, model: string) {
    const next = { ...d, model };
    this.draft.set(next);
    if (d.sound) this.take(next, d.sound, d.file, true);
  }
  private take(d: NewVoice, sound: Blob, file: string, again = false) {
    if (this.draft()?.server !== d.server) return;
    if (d.url) URL.revokeObjectURL(d.url);
    this.problem.set('');
    this.checking.set(true);
    this.draft.set({ ...d, sound: null, url: '', check: null });
    this.api.checkRecording(sound, file, d.server, d.model).subscribe({
      next: check => {
        this.checking.set(false);
        this.draft.update(x => x && { ...x, sound, file, url: URL.createObjectURL(sound), check,
          transcript: again && x.transcript || check.transcript, permission: again && x.permission });
      },
      error: e => { this.checking.set(false); this.problem.set(typeof e.error?.detail === 'string' ? `That recording can't be used: ${e.error.detail}` : 'Could not read the recording'); },
    });
  }
  add(d: NewVoice) {
    if (!d.sound) return;
    this.run(this.api.addVoice(d.server, d.sound, d.file, { name: d.name, person: d.person, transcript: d.transcript, permission: d.permission, model: d.model }),
      () => this.close());
  }
}

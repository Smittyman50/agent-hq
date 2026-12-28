import { HttpErrorResponse } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { Subscription } from 'rxjs';
import { Api, HqEvent, Message } from './api.service';
import { Turns, echo, unfinished, wav } from './turns';
import { Feed, Voice } from './voice';

const UPDATE = 'update:';     // starts the id of an update being read (voice.ts)
const CHECK = 3;             // seconds of what seems to be talk, after which there should be words
const LATE = 8;              // seconds an update can wait for a quiet moment
const FORGOTTEN = 10 * 60;   // seconds without a word, after which the microphone is closed

/** What the chat page does for a conversation. */
export interface Host {
  /** Send what you said. now: interrupt the agent for it. over: the agent you talked over. */
  send(text: string, now: boolean, over: string): void;
  busy(): boolean;
  /** Whether you want to hear now and then where this agent is. */
  updates(agentId: string): boolean;
}

/** How long each part of the last answer took, in seconds. */
export interface Times { listen: number; think: number; speak: number; total: number; }

/**
 * Voice mode: talk with an agent hands-free (backend app/spoken.py).
 *
 * The microphone stays open while it's on. turns.ts hears when you start and stop. What you said
 * is written down and sent, and the reply is spoken sentence by sentence as the agent writes it.
 * When you talk over it, the speech is held at once. If there were words in it, it stops for good
 * and yours are sent; if it was only a cough, it goes on where it was.
 *
 * The microphone hears a little of the agent too, and the room. When that was taken for you, it
 * takes a louder voice next time (Turns.guard), so an agent can't keep interrupting itself. What goes
 * on for some seconds without words is noise, and doesn't hold up the agent.
 *
 * While the agent works, short updates say where it is (backend app/spoken_updates.py). One waits
 * a few seconds while you talk or something is being said, and is then left out. Talking over one doesn't interrupt the work.
 */
@Injectable({ providedIn: 'root' })
export class Conversation {
  private api = inject(Api);
  private voice = inject(Voice);

  on = signal(false);
  starting = signal(false);
  muted = signal(false);
  /** You're talking. */
  hearing = signal(false);
  /** What you said is being written down. */
  writing = signal(false);
  level = signal(0);
  error = signal('');
  times = signal<Times | null>(null);
  state = computed<'muted' | 'hearing' | 'writing' | 'speaking' | 'listening'>(() =>
    this.muted() ? 'muted' : this.hearing() ? 'hearing' : this.writing() ? 'writing'
      : this.voice.reading() && !this.voice.held() ? 'speaking' : 'listening');

  /** The agent that's talking: in a huddle there are several. */
  private whose = signal(new Map<string, string>());  // what's read → agent
  speaker = computed(() => this.whose().get(this.voice.reading() ?? '') ?? '');

  private host?: Host;
  private stream?: MediaStream;
  private ctx?: AudioContext;
  private turns?: Turns;
  private session = 0;
  private lock?: { release(): Promise<void> };
  private lastWord = 0;
  private guess?: { sub: Subscription; answer: Promise<Heard> };
  private overAgent = false;     // you began while an agent was speaking…
  private check?: Subscription;  // for words in what goes on and on…
  private checkAt = 0;           // …next at this time (performance.now())
  private late?: { job: string; ev: HqEvent; at: number };  // an update that waits for a quiet moment
  private overUpdate = false;    // …and it was only saying how the work is going
  private feeds = new Map<string, { feed: Feed; n: number }>();
  private skip = new Map<string, number>();  // job → the model request whose words you cut off
  private said: { text: string; at: number }[] = [];
  private marks = { quiet: 0, sent: 0, said: 0 };
  private heardBy = { by: '', ms: 0, seconds: 0 };

  /** From your click. */
  async start(host: Host) {
    if (this.on() || this.starting()) return;
    const problem = this.voice.micProblem() || (typeof AudioWorkletNode === 'undefined' ? 'This browser is too old for voice mode' : '');
    this.error.set(problem);
    if (problem) return;
    const session = ++this.session;
    this.starting.set(true);
    this.host = host;
    this.voice.talk(true);
    try {
      const stream = await navigator.mediaDevices.getUserMedia(
        { audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      if (session !== this.session) { stream.getTracks().forEach(t => t.stop()); return; }
      this.stream = stream;
      stream.getAudioTracks()[0].onended = () => this.lost('The microphone was taken away or unplugged');
      const ctx = this.ctx = new AudioContext();
      await ctx.audioWorklet.addModule('/mic.js');
      if (session !== this.session) return;
      await ctx.resume();
      this.turns = new Turns(ctx.sampleRate);
      const mic = new AudioWorkletNode(ctx, 'mic', { numberOfOutputs: 1 });
      mic.port.onmessage = e => { if (session === this.session) this.piece(e.data as Float32Array); };
      ctx.createMediaStreamSource(stream).connect(mic).connect(ctx.destination);  // it puts out silence
      this.lastWord = performance.now();
      this.on.set(true);
      this.stayAwake();
    } catch (e) {
      if (session !== this.session) return;
      this.stop();
      this.error.set((e as DOMException)?.name === 'NotAllowedError'
        ? 'The microphone is blocked for this site: allow it in the browser\'s site settings'
        : 'No microphone could be opened');
    } finally { if (session === this.session) this.starting.set(false); }
  }

  stop() {
    this.session++;
    this.dropGuess();
    this.dropCheck();
    this.late = undefined;
    this.stream?.getTracks().forEach(t => { t.onended = null; t.stop(); });
    this.ctx?.close().catch(() => {});
    this.lock?.release().catch(() => {});
    this.stream = this.ctx = this.turns = this.lock = this.host = undefined;
    for (const f of this.feeds.values()) f.feed.close();
    this.feeds.clear();
    this.skip.clear();
    this.said = [];
    const was = this.on() || this.starting();
    for (const s of [this.on, this.starting, this.muted, this.hearing, this.writing]) s.set(false);
    this.times.set(null);
    if (was) { this.voice.quiet(); this.voice.talk(false); }
  }
  private lost(why: string) { this.stop(); this.error.set(why); }

  mute(on: boolean) {
    this.muted.set(on);
    this.stream?.getAudioTracks().forEach(t => t.enabled = !on);
    this.turns?.reset();
    this.dropGuess();
    this.dropCheck();
    this.hearing.set(false);
    this.level.set(0);
    this.voice.release();
    this.lastWord = performance.now();
  }

  /** You tapped: stop the one talking, and let the next one that waits begin. */
  next() {
    const job = this.voice.reading()?.replace(/^talk:/, '') ?? '', f = this.feeds.get(job);
    if (f) { this.skip.set(job, f.n); f.feed.close(); this.feeds.delete(job); }
    this.voice.skip();
  }

  /** Stop everything that's said: you talked over it. */
  hush() {
    for (const [job, f] of this.feeds) { this.skip.set(job, f.n); f.feed.close(); }
    this.feeds.clear();
    this.voice.quiet();
  }

  // ---- hearing you

  private piece(sound: Float32Array) {
    const turns = this.turns;
    if (!turns || this.muted()) return;
    turns.talkedOver = !!this.voice.reading() && !this.voice.held();
    const event = turns.push(sound);
    this.level.set(turns.level);
    const now = performance.now();
    switch (event) {
      case 'start':
        this.over();
        if (this.overAgent) this.voice.hold();
        this.hearing.set(true);
        this.checkAt = now + CHECK * 1000;
        break;
      case 'pause': this.write(turns); break;     // it's ready by the time the pause is long enough
      case 'on': this.dropGuess(); turns.patience = 0.8; break;
      case 'drop': this.nothing(this.overAgent); break;
      case 'end':
        this.dropCheck();
        this.marks.quiet = now - turns.quietFor * 1000;
        this.lastWord = now;
        this.hearing.set(false);
        void this.ended(turns, this.overAgent);
        break;
    }
    if (turns.active && now > this.checkAt) this.anyWords(turns);
    if (this.late && !turns.active) this.sayLate(now);
    if (!turns.active && !this.voice.reading() && !this.host?.busy() && now - this.lastWord > FORGOTTEN * 1000)
      this.lost('Voice mode went off after ten minutes without a word');
  }

  private over() {
    const id = this.voice.reading();
    this.overAgent = !!id;
    this.overUpdate = !!id?.startsWith(UPDATE);
  }

  private write(turns: Turns) {
    this.dropGuess();
    let sub!: Subscription;
    const sound = wav(turns.said, this.ctx!.sampleRate);
    const seconds = (sound.size - 44) / 32_000;  // 16 kHz, 16-bit
    const answer = new Promise<Heard>(done => {
      sub = this.api.transcribe(sound, 'speech.wav').subscribe({
        next: r => done({ text: r.text, standIn: r.stand_in ?? '', by: r.by, ms: r.ms, seconds }),
        error: (e: HttpErrorResponse) => done({ text: '', error: typeof e.error?.detail === 'string' ? e.error.detail : 'Could not write down what you said' }),
      });
    });
    const guess = this.guess = { sub, answer };
    void answer.then(h => {
      if (this.guess !== guess) return;
      if (!h.text && !h.error && this.overAgent && turns.active) {  // nobody spoke: the agent goes on right away
        turns.reset();
        this.nothing(true);
        return;
      }
      turns.patience = h.text && unfinished(h.text) ? 1.6 : 0.7;
    });
  }
  /** Someone seems to be talking for a while: if there's no word in it, it's the room. */
  private anyWords(turns: Turns) {
    this.checkAt = Infinity;
    this.check = this.api.transcribe(wav(turns.said, this.ctx!.sampleRate), 'speech.wav').subscribe({
      next: r => {
        this.check = undefined;
        if (r.text || !turns.active) return;
        turns.settle();
        this.nothing(this.overAgent);
      },
      error: () => { this.check = undefined; },
    });
  }
  private dropCheck() { this.check?.unsubscribe(); this.check = undefined; this.checkAt = Infinity; }
  private dropGuess() { this.guess?.sub.unsubscribe(); this.guess = undefined; }

  private async ended(turns: Turns, over: boolean) {
    if (!this.guess) this.write(turns);
    const { answer } = this.guess!, session = this.session;
    this.guess = undefined;       // a new sentence has its own
    turns.reset();
    turns.patience = 0.8;
    this.writing.set(true);
    const heard = await answer;
    if (session !== this.session) return;
    this.writing.set(false);
    if (heard.error) { this.error.set(heard.error); this.voice.release(); return; }
    this.voice.standIn.set(heard.standIn ? `The built-in server listened: ${heard.standIn} (Settings → Voice)` : '');
    const recent = this.said.filter(s => performance.now() - s.at < 30_000).map(s => s.text).join(' ');
    if (!heard.text || (over && echo(heard.text, recent))) { this.nothing(over); return; }
    this.error.set('');
    if (over) turns.meant();
    // It was still writing what you heard: have it read this now. Work that goes on in silence isn't cut off.
    const now = over && !this.overUpdate && !!this.host?.busy();
    const whom = over ? this.speaker() : '';
    if (over) this.hush();
    this.marks.sent = performance.now();
    this.heardBy = { by: heard.by ?? '', ms: heard.ms ?? 0, seconds: heard.seconds ?? 0 };
    this.marks.said = 0;
    this.host?.send(heard.text, now, whom);
  }

  /** It wasn't anything said: go on. over: it paused an agent. */
  private nothing(over: boolean) {
    this.dropGuess();
    this.dropCheck();
    if (over) this.turns?.fooled();
    this.hearing.set(false);
    if (this.turns && !this.turns.active) { this.turns.reset(); this.voice.release(); }
  }

  // ---- the agent's side

  /** Everything that happens in the chat while voice mode is on. */
  event(ev: HqEvent) {
    if (!this.on() || ev['replay']) return;
    const job = String(ev['job_id'] ?? '');
    if (ev.type === 'reply_say') this.says(job, ev);
    else if (ev.type === 'reply_waits') this.close(job);
    else if (ev.type === 'say_update') this.update(job, ev);
    else if (ev.type === 'reply_draft' && ev['state'] === 'over') this.close(job);
    else if (ev.type === 'message') {
      const m = ev['message'] as Message;
      // Not made in voice mode, such as a report from work done in the background: read it too.
      if (m.role === 'agent' && !m.meta?.['voice']) { this.names(m.id, m.agent_id); this.voice.next(m.id); }
    }
  }

  private says(job: string, ev: HqEvent) {
    const n = Number(ev['n']), cut = this.skip.get(job);
    if (cut !== undefined && n <= cut) return;
    let f = this.feeds.get(job);
    if (ev['done']) { this.close(job); return; }
    this.late = undefined;  // the agent itself has something to say
    if (!f) {
      const mark = this.marks;
      if (mark.sent && !mark.said) mark.said = performance.now();
      f = { feed: new Feed(), n };
      this.feeds.set(job, f);
      this.names(`talk:${job}`, ev['agent_id']);
      this.voice.follow(`talk:${job}`, String(ev['voice']), String(ev['model']), f.feed, at => this.sounds(at, job));
      if (this.hearing()) { this.over(); this.voice.hold(); }  // you're talking: it waits
    }
    f.n = n;
    f.feed.add(String(ev['text']));
    this.said = [...this.said.slice(-40), { text: String(ev['text']), at: performance.now() }];
  }
  /** An update that came while you talked or something was said, if it's still news. */
  private sayLate(now: number) {
    const { job, ev, at } = this.late!;
    if (now - at > LATE * 1000 || !this.host?.busy()) { this.late = undefined; return; }
    if (this.hearing() || this.writing() || this.voice.reading()) return;
    this.late = undefined;
    this.update(job, ev);
  }
  /** Where the work is: soon or not at all, unless you asked. */
  private update(job: string, ev: HqEvent) {
    // An agent that needs you is always heard, like an answer to "how's it going?".
    const answer = !!ev['answer'], asked = answer || !!ev['ask'], text = String(ev['text']);
    if (!asked && !this.host?.updates(String(ev['agent_id']))) return;
    if (!asked && (this.hearing() || this.writing() || this.voice.reading())) { this.late = { job, ev, at: performance.now() }; return; }
    this.late = undefined;
    if (answer && this.marks.sent && !this.marks.said) this.marks.said = performance.now();
    const feed = new Feed();
    feed.add(text);
    feed.close();
    this.names(UPDATE + job, ev['agent_id']);
    this.voice.follow(UPDATE + job, String(ev['voice']), String(ev['model']), feed, at => { if (answer) this.sounds(at); });
    if (this.hearing()) { this.over(); this.voice.hold(); }
    this.said = [...this.said.slice(-40), { text, at: performance.now() }];
  }
  private names(id: string, agent: unknown) {
    this.whose.update(m => new Map([...[...m].slice(-20), [id, String(agent ?? '')]]));
  }
  private close(job: string) { this.feeds.get(job)?.feed.close(); this.feeds.delete(job); }

  /** The first sound of an answer. */
  private sounds(at: number, job = '') {
    const m = this.marks;
    if (!m.sent || !m.said) return;
    const s = (ms: number) => Math.max(0, ms) / 1000;
    const t = { listen: s(m.sent - m.quiet), think: s(m.said - m.sent), speak: s(at - m.said), total: s(at - m.quiet) };
    this.times.set(t);
    if (job) this.api.voiceTimes({ job_id: job, listen: t.listen, think: t.think, speak: t.speak, ago: (performance.now() - at) / 1000,
      heard: this.heardBy, spoke: this.voice.spoke }).subscribe({ error: () => {} });  // for troubleshooting: nothing waits for it
    m.sent = 0;
  }

  // ---- a phone's screen going dark would close the microphone

  private async stayAwake() {
    const session = this.session;
    try {
      const lock = await (navigator as unknown as { wakeLock?: { request(t: string): Promise<{ release(): Promise<void> }> } }).wakeLock?.request('screen');
      if (session === this.session) this.lock = lock; else await lock?.release();
    } catch { /* not allowed, or low on battery */ }
  }
  constructor() {
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState !== 'visible' || !this.on()) return;
      void this.stayAwake();
      void this.ctx?.resume();
    });
  }
}

interface Heard { text: string; standIn?: string; error?: string; by?: string; ms?: number; seconds?: number; }

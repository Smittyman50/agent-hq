import { HttpErrorResponse } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { firstValueFrom } from 'rxjs';
import { Api, SpeechInfo } from './api.service';

const RATE = 24_000;     // of the sound that comes: 16-bit little-endian mono (backend app/speech_servers.py)
const LEAD = 0.25;       // seconds held back before sound starts, so a slow moment isn't heard
const LEAD_TALKING = 0.1;  // in voice mode, where every moment counts
const AHEAD = 20;        // seconds of sound made ahead of what's playing
const PAUSED = 'Reading stopped: the browser or device paused the sound. Click the speaker to start again';
const nap = (ms: number) => new Promise<void>(r => setTimeout(r, ms));

const LONGEST = 5 * 60_000;  // a recording stops by itself after this

function kept(key: string): boolean {
  try { return localStorage.getItem(key) === '1'; } catch { return false; }
}
function keep(key: string, on: boolean) {
  try { localStorage.setItem(key, on ? '1' : '0'); } catch { /* private window */ }
}
/** Whether this browser keeps settings: it may not in a private window. */
export function keeps(): boolean {
  try { localStorage.setItem('ahq.try', '1'); localStorage.removeItem('ahq.try'); return true; } catch { return false; }
}

/** What went wrong with a request. */
async function reason(e: unknown, fallback: string): Promise<string> {
  if (!(e instanceof HttpErrorResponse)) return e instanceof Error && e.message ? e.message : fallback;
  const body = e.error;
  return typeof body?.detail === 'string' ? body.detail : fallback;
}

interface Reading {
  id: string;
  get: () => Promise<{ voice: string; model: string; parts: Iterable<string> | AsyncIterable<string> }>;
  /** Told when its first sound is heard (performance.now()). */
  began?: (at: number) => void;
}

/** What to say, while it's still being written: more can be added until it's closed. */
export class Feed implements AsyncIterable<string> {
  private texts: string[] = [];
  private closed = false;
  private wake?: () => void;
  add(text: string) { if (!this.closed) this.texts.push(text); this.wake?.(); }
  close() { this.closed = true; this.wake?.(); }
  async *[Symbol.asyncIterator]() {
    for (;;) {
      if (this.texts.length) { yield this.texts.shift()!; continue; }
      if (this.closed) return;
      await new Promise<void>(r => this.wake = r);
    }
  }
}

/** The microphone and the speaker: recording you, and reading replies aloud (backend app/speech.py). */
@Injectable({ providedIn: 'root' })
export class Voice {
  private api = inject(Api);
  info = signal<SpeechInfo | null>(null);
  /** Something can listen: you can talk. */
  usable = computed(() => !!this.info()?.can_listen);
  /** Something can speak: the built-in speech server, or one of yours. */
  canSpeak = computed(() => !!this.info()?.can_speak);
  error = signal('');
  /** Set while the built-in server stands in for one of yours, with why. */
  standIn = signal('');

  /** Read new replies aloud, and send what you say without a look first. Kept per browser. */
  readAloud = signal(kept('ahq.readAloud'));
  sendAtOnce = signal(kept('ahq.voiceSend'));
  /** Read only the start of a long new reply. */
  brief = signal(kept('ahq.readBrief'));
  /** In voice mode, hear now and then where the work is. On unless you turned it off. */
  updates = signal(!kept('ahq.noVoiceUpdates'));

  constructor() {
    // Browsers start sound only after a click: with Read aloud on from last time, take the first one.
    if (this.readAloud()) document.addEventListener('pointerdown', () => this.unlock(), { once: true, capture: true });
  }

  load() { this.api.speech().subscribe({ next: i => this.info.set(i), error: () => {} }); }

  setReadAloud(on: boolean) {
    this.readAloud.set(on);
    keep('ahq.readAloud', on);
    if (on) this.unlock(); else this.quiet();
  }
  setBrief(on: boolean) { this.brief.set(on); keep('ahq.readBrief', on); }
  setUpdates(on: boolean) { this.updates.set(on); keep('ahq.noVoiceUpdates', !on); }
  setSendAtOnce(on: boolean) { this.sendAtOnce.set(on); keep('ahq.voiceSend', on); }

  // ---- recording
  recording = signal(false);
  transcribing = signal(false);
  private recorder?: MediaRecorder;
  private asking = false;
  private dropped = false;
  private timer?: ReturnType<typeof setTimeout>;

  /** Why this page can't use the microphone, or ''. */
  micProblem(): string {
    if (!window.isSecureContext) return 'Browsers only allow the microphone over HTTPS';
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') return 'This browser can\'t record sound';
    return '';
  }

  /** Start recording; `done` gets what you said once you stop. */
  record(done: (text: string) => void) {
    return this.capture(async (sound, name) => {
      try {
        const { text, stand_in } = await firstValueFrom(this.api.transcribe(sound, name));
        if (this.dropped) return;
        this.standIn.set(stand_in ? `The built-in server listened: ${stand_in} (Settings → Voice)` : '');
        if (text) done(text); else this.error.set('Didn\'t hear anything');
      } catch (e) { this.error.set(await reason(e, 'Could not transcribe that')); }
    });
  }

  /** Start recording; `done` gets the sound once you stop. plain: as the microphone hears it, for a voice. */
  async capture(done: (sound: Blob, name: string) => Promise<void>, plain = false) {
    if (this.recording() || this.asking || this.transcribing()) return;
    const problem = this.micProblem();
    if (problem) { this.error.set(problem); return; }
    this.error.set('');
    this.quiet();
    this.unlock();
    this.asking = true;
    this.dropped = false;
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: !plain, noiseSuppression: !plain, autoGainControl: !plain } });
    } catch (e) {
      this.error.set((e as DOMException)?.name === 'NotAllowedError'
        ? 'The microphone is blocked for this site: allow it in the browser\'s site settings'
        : 'No microphone could be opened');
      return;
    } finally { this.asking = false; }
    const close = () => stream.getTracks().forEach(t => t.stop());
    if (this.dropped) { close(); return; }  // you left the chat while the browser was asking
    const type = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/ogg;codecs=opus'].find(t => MediaRecorder.isTypeSupported(t));
    const chunks: Blob[] = [];
    let rec: MediaRecorder;
    try { rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined); }
    catch { close(); this.error.set('This browser can\'t record sound'); return; }
    this.recorder = rec;
    rec.ondataavailable = e => { if (e.data.size) chunks.push(e.data); };
    rec.onstop = async () => {
      clearTimeout(this.timer);
      close();
      this.recording.set(false);
      if (this.dropped || !chunks.length) return;
      this.transcribing.set(true);
      try {
        const mime = (rec.mimeType || type || 'audio/webm').split(';')[0];
        await done(new Blob(chunks, { type: mime }), `speech.${mime.split('/')[1]}`);
      } finally { this.transcribing.set(false); }
    };
    rec.start();
    this.recording.set(true);
    this.timer = setTimeout(() => this.finish(), LONGEST);
  }
  /** Stop recording and transcribe it. */
  finish() { if (this.recorder?.state === 'recording') this.recorder.stop(); }
  /** Stop recording and throw it away. */
  drop() { this.dropped = true; this.finish(); }

  // ---- speaking
  /** What's being read: a message's id, or the name of a sample. */
  reading = signal<string | null>(null);
  private queue: Reading[] = [];
  private turn = 0;  // goes up when what's playing should stop
  private ctx?: AudioContext;
  private at = 0;    // when the sound lined up so far ends, on ctx's clock
  private lined = new Set<AudioBufferSourceNode>();
  private request?: AbortController;
  private began?: (at: number) => void;

  /** Browsers play sound only after a click: this is called from one. */
  private unlock() {
    if (!this.ctx) {
      // The rate of the sound that comes, so pieces join without a click between them.
      this.ctx = new AudioContext({ sampleRate: RATE });
      // An iPhone's mute switch silences web sound unless the page says it plays media.
      this.session('playback');
    }
    if (this.ctx.state !== 'running') this.ctx.resume().catch(() => {});
  }

  // ---- voice mode (conversation.ts)
  /** Paused where it is, because you may be talking over it. */
  held = signal(false);
  private talking = false;

  /** Voice mode is on, from your click: it decides what's read, and the microphone stays open. */
  talk(on: boolean) {
    if (on) { this.drop(); this.quiet(); this.unlock(); }
    this.talking = on;
    this.session(on ? 'play-and-record' : 'playback');
  }
  private session(type: string) {
    const s = (navigator as { audioSession?: { type: string } }).audioSession;
    if (s) s.type = type;
  }
  hold() { if (this.reading() && !this.held()) { this.held.set(true); this.ctx?.suspend().catch(() => {}); } }
  release() { if (this.held()) { this.held.set(false); this.ctx?.resume().catch(() => {}); } }
  /** Say what comes into `feed`, after whatever is being said now. */
  follow(id: string, voice: string, model: string, feed: Feed, began: (at: number) => void) {
    this.lineUp({ id, get: async () => ({ voice, model, parts: feed }), began });
  }
  /** Read this message after whatever is being said now. */
  next(id: string) { this.lineUp(this.message(id, true)); }
  private lineUp(r: Reading) { if (this.reading()) this.queue.push(r); else void this.start(r, false); }

  private message(id: string, brief: boolean): Reading {
    return { id, get: () => firstValueFrom(this.api.spokenMessage(id, brief)) };
  }
  /** Your click on a reply's speaker: read it, or stop if it's the one being read. */
  toggle(id: string) {
    const same = this.reading() === id;
    this.quiet();
    if (!same) this.start(this.message(id, false));
  }
  /** Say some text in a voice (Settings), with one of its speech server's models or the voice's own (''). */
  sample(id: string, text: string, voice: string, model = '') {
    const same = this.reading() === id;
    this.quiet();
    if (!same) this.start({ id, get: async () => ({ voice, model, parts: [text] }) });
  }
  /** A new reply came in: read it after whatever is being read now. Not while you're talking. */
  arrived(id: string) {
    if (this.talking || !this.readAloud() || !this.canSpeak() || this.recording() || this.transcribing()) return;
    this.lineUp(this.message(id, this.brief()));
  }
  /** Stop reading, and forget what was waiting. */
  quiet() {
    this.turn++;
    this.queue = [];
    this.reading.set(null);
    this.request?.abort();
    for (const n of this.lined) { n.onended = null; n.stop(); }
    this.lined.clear();
    this.at = 0;
    this.release();
  }

  private async start(first: Reading, clicked = true) {
    this.error.set('');
    this.standIn.set('');
    if (clicked || !this.ctx) this.unlock();
    const turn = ++this.turn;
    for (let next: Reading | undefined = first; next && turn === this.turn; next = this.queue.shift()) {
      this.reading.set(next.id);
      this.began = next.began;
      try {
        const { voice, model, parts } = await next.get();
        await this.running(turn);
        for await (const text of parts) {
          if (turn !== this.turn) return;
          await this.part(text, voice, model, turn);
          await this.until(turn, () => this.at - this.ctx!.currentTime < AHEAD);
        }
        await this.until(turn, () => this.ctx!.currentTime >= this.at);
      } catch (e) {
        if (turn !== this.turn) return;
        this.quiet();
        this.error.set(await reason(e, 'Could not read that aloud'));
        return;
      }
    }
    if (turn === this.turn) this.reading.set(null);
  }

  /** The browser lets this page make sound, or an error that says what to do. */
  private async running(turn: number) {
    for (let i = 0; this.ctx!.state !== 'running'; i++) {
      if (turn !== this.turn) return;
      if (this.held()) i = 0;
      if (i > 10) throw new Error('The browser won\'t play sound until you click on the page. Click the speaker to hear this');
      await nap(50);
    }
  }

  /** Wait for the sound to get somewhere. Sound that stands still says so: the browser or device took it away. */
  private async until(turn: number, there: () => boolean) {
    let at = -1, since = Date.now();
    while (turn === this.turn && !there()) {
      if (this.held() || this.ctx!.currentTime !== at) { at = this.ctx!.currentTime; since = Date.now(); }
      else if (Date.now() - since > 8000) throw new Error(PAUSED);
      await nap(100);
    }
  }

  /** One part: asked for, and lined up piece by piece as it comes. Before any sound a failure is tried once more. */
  private async part(text: string, voice: string, model: string, turn: number, again = true): Promise<void> {
    let heard = false;
    this.request = new AbortController();
    try {
      const r = await fetch('/api/speech/say', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: this.request.signal,
        body: JSON.stringify({ text, voice: voice || null, model }),
      });
      if (!r.ok || !r.body) {
        const detail = (await r.json().catch(() => null))?.detail;
        throw new Error(typeof detail === 'string' ? detail : 'Could not read that aloud');
      }
      if (voice.includes(':') && r.headers.get('X-Voice') !== voice) {
        const why = decodeURIComponent(r.headers.get('X-Stand-In') ?? '') || 'Its speech server isn\'t answering';
        this.standIn.set(`A stock voice is reading: ${why} (Settings → Voice)`);
      }
      const reader = r.body.getReader();
      let odd: number | null = null;  // half a sample, left over from the last piece
      for (;;) {
        const { done, value } = await reader.read();
        if (done || turn !== this.turn) break;
        const bytes: Uint8Array = odd === null ? value : new Uint8Array([odd, ...value]);
        odd = bytes.length % 2 ? bytes[bytes.length - 1] : null;
        if (bytes.length > 1) { this.line(bytes.subarray(0, bytes.length - bytes.length % 2)); heard = true; }
      }
    } catch (e) {
      if (turn !== this.turn || heard) return;  // cut off part way: go on with the next part
      if (!again) throw e;
      await nap(1000);
      if (turn === this.turn) await this.part(text, voice, model, turn, false);
    }
  }

  /** Play these samples right after what's lined up. */
  private line(bytes: Uint8Array) {
    const ctx = this.ctx!, view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const buf = ctx.createBuffer(1, bytes.length / 2, RATE), out = buf.getChannelData(0);
    for (let i = 0; i < out.length; i++) out[i] = view.getInt16(i * 2, true) / 32768;
    if (this.at < ctx.currentTime + 0.01) this.at = ctx.currentTime + (this.talking ? LEAD_TALKING : LEAD);
    this.began?.(performance.now() + (this.at - ctx.currentTime) * 1000);
    this.began = undefined;
    const node = ctx.createBufferSource();
    node.buffer = buf;
    node.connect(ctx.destination);
    node.onended = () => this.lined.delete(node);
    this.lined.add(node);
    node.start(this.at);
    this.at += buf.duration;
  }
}

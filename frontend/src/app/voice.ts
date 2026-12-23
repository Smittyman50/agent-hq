import { HttpErrorResponse } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { firstValueFrom } from 'rxjs';
import { Api, SpeechInfo } from './api.service';

const LONGEST = 5 * 60_000;  // a recording stops by itself after this

function kept(key: string): boolean {
  try { return localStorage.getItem(key) === '1'; } catch { return false; }
}
function keep(key: string, on: boolean) {
  try { localStorage.setItem(key, on ? '1' : '0'); } catch { /* private window */ }
}

/** What went wrong with a request, also when the answer was going to be a sound file. */
async function reason(e: unknown, fallback: string): Promise<string> {
  if (!(e instanceof HttpErrorResponse)) return e instanceof Error && e.message ? e.message : fallback;
  let body = e.error;
  if (body instanceof Blob) { try { body = JSON.parse(await body.text()); } catch { body = null; } }
  return typeof body?.detail === 'string' ? body.detail : fallback;
}

/** A moment of silence, to get the browser's leave to play sound from a click. */
function silence(): Blob {
  const n = 800, b = new DataView(new ArrayBuffer(44 + n));
  const text = (at: number, s: string) => [...s].forEach((c, i) => b.setUint8(at + i, c.charCodeAt(0)));
  text(0, 'RIFF'); b.setUint32(4, 36 + n, true); text(8, 'WAVEfmt '); b.setUint32(16, 16, true);
  b.setUint16(20, 1, true); b.setUint16(22, 1, true); b.setUint32(24, 8000, true); b.setUint32(28, 8000, true);
  b.setUint16(32, 1, true); b.setUint16(34, 8, true); text(36, 'data'); b.setUint32(40, n, true);
  for (let i = 0; i < n; i++) b.setUint8(44 + i, 128);
  return new Blob([b.buffer], { type: 'audio/wav' });
}

interface Reading { id: string; get: () => Promise<{ voice: string; parts: string[] }>; }

/** The microphone and the speaker: recording you, and reading replies aloud (backend app/speech.py). */
@Injectable({ providedIn: 'root' })
export class Voice {
  private api = inject(Api);
  info = signal<SpeechInfo | null>(null);
  /** Set up and answering. */
  usable = computed(() => ['ready', 'unhealthy'].includes(this.info()?.status ?? ''));
  error = signal('');

  /** Read new replies aloud, and send what you say without a look first. Kept per browser. */
  readAloud = signal(kept('ahq.readAloud'));
  sendAtOnce = signal(kept('ahq.voiceSend'));
  /** Read only the start of a long new reply. */
  brief = signal(kept('ahq.readBrief'));

  load() { this.api.speech().subscribe({ next: i => this.info.set(i), error: () => {} }); }

  setReadAloud(on: boolean) {
    this.readAloud.set(on);
    keep('ahq.readAloud', on);
    if (on) this.unlock(); else this.quiet();
  }
  setBrief(on: boolean) { this.brief.set(on); keep('ahq.readBrief', on); }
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
  async record(done: (text: string) => void) {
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
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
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
        const { text } = await firstValueFrom(this.api.transcribe(new Blob(chunks, { type: mime }), `speech.${mime.split('/')[1]}`));
        if (this.dropped) return;
        if (text) done(text); else this.error.set('Didn\'t hear anything');
      } catch (e) {
        this.error.set(await reason(e, 'Could not transcribe that'));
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
  private audio?: HTMLAudioElement;
  private ended?: () => void;

  /** Browsers play sound by themselves only on an element a click has played on before. */
  private unlock() {
    if (this.audio) return;
    this.audio = new Audio();
    const url = URL.createObjectURL(silence());
    this.audio.src = url;
    this.audio.play().catch(() => {}).finally(() => URL.revokeObjectURL(url));
  }

  private message(id: string, brief: boolean): Reading {
    return { id, get: () => firstValueFrom(this.api.spokenMessage(id, brief)) };
  }
  /** Your click on a reply's speaker: read it, or stop if it's the one being read. */
  toggle(id: string) {
    const same = this.reading() === id;
    this.quiet();
    if (!same) this.start(this.message(id, false));
  }
  /** Say some text in a voice (Settings). */
  sample(id: string, text: string, voice: string) {
    const same = this.reading() === id;
    this.quiet();
    if (!same) this.start({ id, get: async () => ({ voice, parts: [text] }) });
  }
  /** A new reply came in: read it after whatever is being read now. Not while you're talking. */
  arrived(id: string) {
    if (!this.readAloud() || !this.usable() || this.recording() || this.transcribing()) return;
    const next = this.message(id, this.brief());
    if (this.reading()) this.queue.push(next); else this.start(next, false);
  }
  /** Stop reading, and forget what was waiting. */
  quiet() {
    this.turn++;
    this.queue = [];
    this.reading.set(null);
    this.audio?.pause();
    this.ended?.();
  }

  /** One part as sound. A failure is tried once more, so a hiccup doesn't end the reading. */
  private async sound(text: string, voice: string): Promise<Blob> {
    try { return await firstValueFrom(this.api.say(text, voice)); }
    catch {
      await new Promise(r => setTimeout(r, 1000));
      return firstValueFrom(this.api.say(text, voice));
    }
  }

  private async start(first: Reading, clicked = true) {
    if (clicked) this.unlock();
    this.audio ??= new Audio();
    this.error.set('');
    const turn = ++this.turn;
    for (let next: Reading | undefined = first; next && turn === this.turn; next = this.queue.shift()) {
      this.reading.set(next.id);
      try {
        const { voice, parts } = await next.get();
        // Up to three parts ahead, made one at a time so each gets the whole speech service.
        const made: Promise<Blob>[] = [];
        const make = (upTo: number) => {
          while (made.length < Math.min(upTo, parts.length)) {
            const text = parts[made.length], before = made.at(-1) ?? Promise.resolve(null);
            const next = before.catch(() => null).then(() => {
              if (turn !== this.turn) throw new Error('Stopped');
              return this.sound(text, voice);
            });
            next.catch(() => {});  // reported when its turn comes
            made.push(next);
          }
        };
        for (let i = 0; i < parts.length && turn === this.turn; i++) {
          make(i + 4);
          const sound = await made[i];
          if (turn !== this.turn) return;
          await this.playOne(sound);
        }
      } catch (e) {
        if (turn !== this.turn) return;
        this.error.set((e as DOMException)?.name === 'NotAllowedError'
          ? 'The browser won\'t play sound until you click on the page: turn Read aloud off and on'
          : await reason(e, 'Could not read that aloud'));
        this.queue = [];
      }
    }
    if (turn === this.turn) this.reading.set(null);
  }

  private async playOne(sound: Blob) {
    const audio = this.audio!, url = URL.createObjectURL(sound);
    let watch: ReturnType<typeof setInterval> | undefined;
    try {
      audio.src = url;
      const over = new Promise<void>((ok, bad) => {
        this.ended = ok;
        audio.onended = () => ok();
        audio.onerror = () => bad(new Error('The browser couldn\'t play the next part'));
        // Sound that stops moving without ending (the device or browser took it away) says so.
        let at = -1, still = 0;
        watch = setInterval(() => {
          still = audio.currentTime === at ? still + 1 : 0;
          at = audio.currentTime;
          if (still >= 8) bad(new Error('Reading stopped: the browser or device paused the sound. Click the speaker to start again'));
        }, 1000);
      });
      over.catch(() => {});
      await audio.play().catch(e => { if (e?.name !== 'AbortError') throw e; });  // AbortError: you stopped it
      await over;
    } finally {
      clearInterval(watch);
      audio.onended = audio.onerror = null;
      URL.revokeObjectURL(url);
    }
  }
}

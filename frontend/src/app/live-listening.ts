/**
 * Your words while you talk: the microphone's sound goes to Agent HQ in small pieces, and text
 * comes back (backend app/live_listening.py).
 *
 * It's an extra beside the recording (voice.ts). Whatever goes wrong here, `finish` gives null,
 * and the recording is written down instead.
 */
const SEND = 0.1;          // seconds of sound in one message
const BEHIND = 30;         // seconds of sound that may wait to be sent
const LOST = 0.3;          // seconds of sound that may be missing: more, and it may have been a word
const DEAD = 5000;         // ms without any at all: it won't come
const OPEN = 10_000;       // ms for the connection to open…
const REST = 10_000;       // …and for the rest of the text, once you've stopped
const LAST = 80;           // ms for the last pieces to get here from the browser's audio thread

/** A lower (or higher) rate for sound that comes in pieces. What's left of one is carried over to
 *  the next, so there are no clicks where they meet and the speed doesn't drift. */
export class Resampler {
  private step: number;
  private sum = 0;       // of what the next sample covers so far…
  private covered = 0;   // …and how much that is
  constructor(from: number, to: number) { this.step = from / to; }

  /** The average of what each new sample covers, as 16-bit numbers. */
  push(piece: Float32Array): number[] {
    const out: number[] = [];
    for (const x of piece) {
      let left = 1;
      while (this.covered + left >= this.step) {
        const part = this.step - this.covered;
        out.push(Math.round(Math.max(-1, Math.min(1, (this.sum + x * part) / this.step)) * 32767));
        left -= part;
        this.sum = this.covered = 0;
      }
      this.sum += x * left;
      this.covered += left;
    }
    return out;
  }
}

/** Where the sound comes in. It stays for the next time: some browsers (Firefox) can take a second or
 *  two to start one, and what's said meanwhile would be missing. */
let input: { ctx: AudioContext; ready: Promise<void> } | undefined;
function openInput() {
  if (input) return input;
  const ctx = new AudioContext();
  input = { ctx, ready: ctx.audioWorklet.addModule('/mic.js') };
  input.ready.catch(() => dropInput());   // start() tells
  return input;
}
function dropInput() {
  input?.ctx.close().catch(() => {});
  input = undefined;
}

export class LiveEar {
  /** What was said so far. */
  text = '';
  private input?: typeof input;
  private nodes: AudioNode[] = [];
  private rate = 24_000;
  private lower?: Resampler;
  private samples: number[] = [];
  private socket?: WebSocket;
  private waiting: (ArrayBuffer | string)[] = [];   // until the connection is open
  private heard = 0;       // seconds of sound that got here
  private began = 0;
  private ended = 0;
  private timer?: ReturnType<typeof setTimeout>;
  private over = false;
  private settle!: (text: string | null) => void;
  private result = new Promise<string | null>(r => this.settle = r);

  /** From your click, before the microphone is open. words: all of them so far. trouble: why no more will come. */
  constructor(private words: (text: string) => void, private trouble: (why: string) => void) {
    try {
      this.input = openInput();
      this.input.ctx.resume().catch(() => {});   // one that never runs shows in finish()
    } catch { /* start() tells */ }
  }

  /** The microphone is open, and being recorded. */
  async start(stream: MediaStream) {
    this.began = performance.now();
    if (!this.input) return this.fail('this browser can\'t listen live');
    const { ctx, ready } = this.input;
    if (ctx.sampleRate < this.rate) this.rate = 16_000;
    this.lower = new Resampler(ctx.sampleRate, this.rate);
    this.connect();
    try {
      await ready;
      if (this.over) return;
      const mic = new AudioWorkletNode(ctx, 'mic', { numberOfOutputs: 1 });
      mic.port.onmessage = e => this.piece(e.data as Float32Array, ctx.sampleRate);
      const from = ctx.createMediaStreamSource(stream);
      from.connect(mic).connect(ctx.destination);  // it puts out silence
      this.nodes = [from, mic];
    } catch { this.fail('this browser can\'t listen live'); }
  }

  /** You stopped: wait for the last of the sound, before the microphone is closed. */
  async last() {
    this.ended = performance.now();
    if (!this.over) await new Promise(r => setTimeout(r, LAST));
  }

  /** All you said, or null: the recording has to be written down. */
  finish(): Promise<string | null> {
    if (this.over) return this.result;
    if ((this.ended - this.began) / 1000 - this.heard > LOST) {
      // Starting slowly is no reason for a new one next time. Not starting at all is.
      if (!this.heard && this.ended - this.began > DEAD) dropInput();
      this.fail('some of the sound got lost');
    } else {
      this.pass(this.samples.length);
      this.send(JSON.stringify({ type: 'stop' }));
      clearTimeout(this.timer);
      this.timer = setTimeout(() => this.fail('the text took too long'), REST);
    }
    return this.result;
  }

  /** Stop at once, and let the server go. */
  close() { this.end(null); }

  private fail(why: string) {
    if (this.over) return;
    this.end(null);
    this.trouble(why);
  }

  private end(text: string | null) {
    if (this.over) return;
    this.over = true;
    clearTimeout(this.timer);
    if (this.socket) { this.socket.onopen = this.socket.onmessage = this.socket.onclose = null; this.socket.close(); }
    for (const n of this.nodes) n.disconnect();
    this.waiting = [];
    this.samples = [];
    this.settle(text);
  }

  private connect() {
    const ws = this.socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/speech/listen?rate=${this.rate}`);
    this.timer = setTimeout(() => this.fail('Agent HQ didn\'t answer in time'), OPEN);
    ws.onopen = () => {
      clearTimeout(this.timer);
      if (this.ended) this.timer = setTimeout(() => this.fail('the text took too long'), REST);
      for (const m of this.waiting.splice(0)) ws.send(m);
    };
    ws.onclose = () => this.fail('the connection was lost');
    ws.onmessage = e => {
      const m = JSON.parse(e.data) as { type: string; text?: string; detail?: string };
      if (m.type === 'text') { this.text += m.text ?? ''; this.words(this.text); }
      else if (m.type === 'done') this.end(m.text ?? '');
      else if (m.type === 'error') this.fail(m.detail || 'it stopped without a reason');
    };
  }

  private piece(sound: Float32Array, rate: number) {
    if (this.over) return;
    this.heard += sound.length / rate;
    for (const x of this.lower!.push(sound)) this.samples.push(x);
    const size = this.rate * SEND;
    while (this.samples.length >= size) this.pass(size);
  }

  private pass(count: number) {
    if (!count) return;
    const out = new DataView(new ArrayBuffer(count * 2));
    this.samples.splice(0, count).forEach((x, i) => out.setInt16(i * 2, x, true));
    this.send(out.buffer);
  }

  private send(what: ArrayBuffer | string) {
    const ws = this.socket!;
    if (ws.readyState === WebSocket.OPEN) ws.send(what); else this.waiting.push(what);
    if (this.waiting.length * SEND > BEHIND || ws.bufferedAmount > BEHIND * this.rate * 2) this.fail('the connection is too slow');
  }
}

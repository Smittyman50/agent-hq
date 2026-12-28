/**
 * When someone starts and stops talking, from the loudness of the microphone.
 *
 * It follows how loud the room is and listens for what stands out from it. That's cheap, and it
 * runs in the browser, so nothing is sent while nobody talks. It can take a cough or a door for
 * speech: what's sent is checked for words afterwards, and without any nothing happens.
 */
const FRAME = 0.02;          // seconds in one piece of sound (public/mic.js)
const BEFORE = 0.4;          // kept from before the start, so the first word isn't cut
const ABOVE = 7;             // dB over the room that count as speech…
const ABOVE_TALKING = 12;    // …and while an agent speaks, of which the microphone hears a little
const QUIETEST = -55, QUIETEST_TALKING = -45;  // dB; anything softer never counts
const GUARD_STEP = 6, GUARD_MOST = 30;         // dB more, each time an agent's own voice was taken for yours
const AGAIN = 15, FORGET = 300;                // seconds: this soon after the last time counts; so long without, and it starts over
const LEARNING = 4, LEARNING_ABOVE = 15;        // the first seconds of an agent's voice, and dB more it takes then
const PAUSE = 0.34;          // of silence, after which writing down can begin
const LONGEST = 120;         // seconds in one go

/** start: talking. pause: may be done. on: talking again. end: done. drop: it was nothing. */
export type TurnEvent = 'start' | 'pause' | 'on' | 'end' | 'drop';

export class Turns {
  /** Seconds of silence that end what you say. */
  patience = 0.8;
  /** An agent is speaking: it takes a louder voice to count. */
  talkedOver = false;
  /** More dB it takes then, because it was fooled before: some of the agent's voice gets back in. */
  guard = 0;
  /** 0 to 1, for showing that you're heard. */
  level = 0;

  private fooledAt = -Infinity;  // frames
  private spoken = 0;            // frames an agent has spoken, since voice mode began
  private room = -50;      // dB at its quietest…
  private usual = -60;     // …and usually, when nobody talks: a restless room varies
  private lately: number[] = [];
  private frames = 0;
  private recent: boolean[] = [];
  private sound: Float32Array[] = [];
  private talking = false;
  private paused = false;
  private voiced = 0;      // frames
  private silent = 0;      // frames
  private streak = 0;      // loud frames in a row
  private last = 0;        // for the filter
  private lastIn = 0;

  constructor(private rate: number) {}

  /** What was said so far, or since `start`. */
  get said(): Float32Array[] { return this.sound; }
  get active() { return this.talking; }
  /** Seconds since you were last heard. */
  get quietFor() { return this.silent * FRAME; }

  /** It was fooled while an agent spoke: it takes more from now on, so it can't go on like that. */
  fooled() {
    // Once may be a cough. Again so soon is most likely the agent itself.
    if (this.frames - this.fooledAt < AGAIN / FRAME) this.guard = Math.min(GUARD_MOST, this.guard + GUARD_STEP);
    this.fooledAt = this.frames;
  }
  /** You did talk over it: a bit less will do. */
  meant() { this.guard = Math.max(0, this.guard - GUARD_STEP / 2); }

  /** What it hears has no words in it: that's how loud the room is now. */
  settle() {
    const mid = [...this.lately].sort((a, b) => a - b)[this.lately.length >> 1] ?? this.room;
    this.room = Math.min(-25, Math.max(this.room, mid - 2));
    this.usual = Math.max(this.usual, mid);
    this.reset();
  }

  reset() {
    this.talking = this.paused = false;
    this.voiced = this.silent = this.streak = 0;
    this.recent = [];
    this.sound = [];
  }

  push(piece: Float32Array): TurnEvent | null {
    const db = this.loudness(piece);
    if (this.guard && this.frames - this.fooledAt > FORGET / FRAME) this.guard = 0;
    // The browser needs some seconds of an agent's voice to learn to take it out of what the
    // microphone hears. Until then more of it gets through, so only a clearly louder voice counts.
    if (this.talkedOver) this.spoken++;
    const guard = Math.max(this.guard, this.spoken < LEARNING / FRAME ? LEARNING_ABOVE : 0);
    const above = this.talkedOver ? ABOVE_TALKING + guard : ABOVE;
    const line = Math.max(this.room + above, this.usual + above - 1.5, this.talkedOver ? QUIETEST_TALKING + guard : QUIETEST);
    // A word trails off: once talking, a bit less is enough.
    const loud = db > (this.talking ? line - 3 : line);
    this.level = Math.max(0, Math.min(1, (db - this.room) / 40));
    this.learn(db);
    // (Not while an agent speaks: what's heard of it isn't the room, and would drown you out.)
    if (!loud && !this.talking && !this.talkedOver) this.usual += (db - this.usual) * (this.frames < 25 ? 0.3 : 0.02);

    this.sound.push(piece);
    if (!this.talking) {
      const keep = Math.round(BEFORE / FRAME) + 15;
      if (this.sound.length > keep) this.sound.shift();
      this.recent.push(loud);
      if (this.recent.length > 15) this.recent.shift();
      // Pausing an agent takes 0.2 s of voice, so a click or a cup put down doesn't.
      const heard = (this.talkedOver ? this.recent : this.recent.slice(-10)).filter(Boolean).length;
      if (heard < (this.talkedOver ? 10 : 6) || this.frames < 15) return null;  // it gets to know the room first
      this.talking = true;
      this.paused = false;
      this.voiced = heard;
      this.silent = 0;
      this.recent = [];
      return 'start';
    }
    this.streak = loud ? this.streak + 1 : 0;
    if (loud) this.voiced++;
    // After a pause a single loud moment may be a click: three in a row go on.
    if (loud && (!this.paused || this.streak >= 3)) {
      this.silent = 0;
      if (this.paused) { this.paused = false; return 'on'; }
    } else {
      this.silent++;
      if (this.silent * FRAME >= this.patience) return this.finish();
      if (!this.paused && this.silent * FRAME >= PAUSE) { this.paused = true; return this.voiced >= 9 ? 'pause' : null; }
    }
    return this.sound.length * FRAME > LONGEST ? this.finish() : null;
  }

  /** How loud the room is: its quietest moments lately. Speech has gaps and a fan doesn't, so a fan
   *  that comes on is part of the room after some seconds, and someone talking on isn't. */
  private learn(db: number) {
    this.lately.push(db);
    if (this.lately.length > 150) this.lately.shift();
    if (this.frames++ % 5) return;
    const low = [...this.lately].sort((a, b) => a - b)[Math.floor(this.lately.length * 0.08)];
    const step = low < this.room || this.frames < 25 ? 0.5 : 0.08;
    this.room = Math.max(-75, Math.min(-25, this.room + (low - this.room) * step));
  }

  private finish(): TurnEvent {
    const words = this.voiced >= 9;  // less than 0.2 s of voice isn't a word
    this.talking = this.paused = false;
    this.recent = [];
    if (!words) this.sound = [];
    return words ? 'end' : 'drop';
  }

  /** In dB, without the rumble under 120 Hz that fans and desks make. */
  private loudness(piece: Float32Array): number {
    const a = 1 / (1 + 2 * Math.PI * 120 / this.rate);
    let sum = 0;
    for (const x of piece) {
      this.last = a * (this.last + x - this.lastIn);
      this.lastIn = x;
      sum += this.last * this.last;
    }
    return 10 * Math.log10(sum / piece.length + 1e-10);
  }
}

/** A WAV file, 16 kHz, 16-bit, mono, of these pieces of sound. */
export function wav(pieces: Float32Array[], rate: number): Blob {
  const all = new Float32Array(pieces.reduce((n, p) => n + p.length, 0));
  let at = 0;
  for (const p of pieces) { all.set(p, at); at += p.length; }
  const step = rate / 16_000, n = Math.floor(all.length / step);
  const out = new DataView(new ArrayBuffer(44 + n * 2));
  const text = (o: number, s: string) => { for (let i = 0; i < s.length; i++) out.setUint8(o + i, s.charCodeAt(i)); };
  text(0, 'RIFF'); out.setUint32(4, 36 + n * 2, true); text(8, 'WAVEfmt ');
  out.setUint32(16, 16, true); out.setUint16(20, 1, true); out.setUint16(22, 1, true);
  out.setUint32(24, 16_000, true); out.setUint32(28, 32_000, true); out.setUint16(32, 2, true); out.setUint16(34, 16, true);
  text(36, 'data'); out.setUint32(40, n * 2, true);
  for (let i = 0; i < n; i++) {  // the average of what one new sample covers
    const from = Math.floor(i * step), to = Math.max(from + 1, Math.floor((i + 1) * step));
    let sum = 0;
    for (let j = from; j < to; j++) sum += all[j];
    out.setInt16(44 + i * 2, Math.round(Math.max(-1, Math.min(1, sum / (to - from))) * 32767), true);
  }
  return new Blob([out.buffer], { type: 'audio/wav' });
}

/** It sounds as if there's more to come: a comma, "and", "um". */
export function unfinished(text: string): boolean {
  const t = text.trim().toLowerCase();
  return /(?:[,:;–-]|\.\.\.|…)$/.test(t)
    || /\b(?:and|but|or|so|because|if|then|the|a|an|to|of|with|for|um|uh|er)[.…]*$/.test(t);
}

/** These words are what an agent just said, picked up from the speaker. */
export function echo(text: string, said: string): boolean {
  const words = (s: string) => s.toLowerCase().match(/[\p{L}\p{N}']+/gu) ?? [];
  const heard = words(text), spoken = new Set(words(said));
  return heard.length >= 3 && heard.filter(w => spoken.has(w)).length / heard.length >= 0.85;
}

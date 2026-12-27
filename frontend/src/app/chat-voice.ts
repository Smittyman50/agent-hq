import { signal } from '@angular/core';
import { AgentDef } from './api.service';

/** How voice behaves in a chat. Each agent has its own (Settings → Agents), and a chat can differ. */
export type VoiceOption = 'read_aloud' | 'read_brief' | 'send_speech' | 'talk_updates';

export const VOICE_OPTIONS: { key: VoiceOption; label: string; hint: string }[] = [
  { key: 'read_aloud', label: 'Read new replies aloud', hint: 'in the chat you have open' },
  { key: 'read_brief', label: 'Only the start of long ones', hint: 'about 600 characters; the speaker under a reply always reads all of it' },
  { key: 'send_speech', label: 'Send what I say right away', hint: 'off: it lands in the message box, so you can check it first' },
  { key: 'talk_updates', label: 'Short updates while it works', hint: 'in voice mode, after about 10 seconds of silence' },
];

const KEY = 'ahq.chatVoice';
const MOST = 200;  // chats remembered

type Own = Partial<Record<VoiceOption, boolean>>;

function all(): [string, Own][] {
  try { const v = JSON.parse(localStorage.getItem(KEY) ?? '[]'); return Array.isArray(v) ? v : []; } catch { return []; }
}

/** What you changed in the open chat. Kept in this browser: whether sound suits you depends on where you are. */
export class ChatVoice {
  private id: string | null = null;
  own = signal<Own>({});

  open(id: string | null) {
    this.id = id;
    this.own.set(all().find(([k]) => k === id)?.[1] ?? {});
  }
  get(key: VoiceOption, agent: AgentDef | undefined): boolean {
    return this.own()[key] ?? agent?.[key] ?? key === 'talk_updates';
  }
  set(key: VoiceOption, on: boolean) { this.save({ ...this.own(), [key]: on }); }
  /** Back to how the agents are set. */
  reset() { this.save({}); }
  changed() { return Object.keys(this.own()).length > 0; }

  private save(own: Own) {
    this.own.set(own);
    if (!this.id) return;
    const rest = all().filter(([k]) => k !== this.id);
    const next = Object.keys(own).length ? [[this.id, own] as [string, Own], ...rest] : rest;
    try { localStorage.setItem(KEY, JSON.stringify(next.slice(0, MOST))); } catch { /* private window: until you reload */ }
  }
}

import { Component, computed, inject, input, output } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { SpeechInfo, speakingModels } from './api.service';
import { Icon } from './icon';
import { Voice } from './voice';

const LANGUAGES: Record<string, string> = {
  'en-us': 'American English', 'en-gb': 'British English', es: 'Spanish', 'fr-fr': 'French', hi: 'Hindi',
  it: 'Italian', ja: 'Japanese', 'pt-br': 'Brazilian Portuguese', zh: 'Chinese',
};

interface Group { name: string; voices: { id: string; name: string }[]; }
/** A speech model and the voices it speaks. `model`: what a request names; '' where there's nothing to name. */
interface Source { key: string; label: string; model: string; loads: boolean; groups: Group[]; }

/** Choose a speech model, then one of the voices it speaks, and hear it. */
@Component({
  selector: 'hq-voice-picker',
  imports: [FormsModule, Icon],
  template: `
    <span class="voice-pick">
      <label>Speech model
        <select name="speechmodel" [attr.aria-label]="label() + ': speech model'" [ngModel]="source()?.key ?? (voice() ? 'gone' : '')"
                (ngModelChange)="choose($event)" [ngModelOptions]="{ standalone: true }">
          @if (none()) { <option value="">{{ none() }}</option> }
          @if (voice() && !source()) { <option value="gone">{{ voice() }} (not available now)</option> }
          @for (s of sources(); track s.key) {
            <option [value]="s.key" [disabled]="!s.groups.length">{{ s.label }}{{ s.groups.length ? '' : ' (no voices yet)' }}</option>
          }
        </select></label>
      @if (source(); as s) {
        <label>Voice
          <select name="voice" [attr.aria-label]="label() + ': voice'" [ngModel]="voice()"
                  (ngModelChange)="picked.emit({ voice: $event, model: s.model })" [ngModelOptions]="{ standalone: true }">
            @for (g of s.groups; track g.name) {
              @if (g.name) {
                <optgroup [label]="g.name">
                  @for (v of g.voices; track v.id) { <option [value]="v.id">{{ v.name }}</option> }
                </optgroup>
              } @else { @for (v of g.voices; track v.id) { <option [value]="v.id">{{ v.name }}</option> } }
            }
          </select></label>
      }
      <button type="button" class="ghost" (click)="hear()" [disabled]="!speech.canSpeak()"
              [title]="speech.canSpeak() ? 'Hear this voice' : 'Voice isn\\'t running (Settings → Voice)'">
        <hq-icon [name]="speech.reading() === sampleId() ? 'square' : 'speaker'" [size]="15" />
        {{ speech.reading() === sampleId() ? 'Stop' : 'Hear it' }}</button>
      @if (source()?.loads) { <small class="muted">This model is loaded when it's needed, so the first words can take several seconds.</small> }
    </span>`,
})
export class VoicePicker {
  speech = inject(Voice);
  voice = input.required<string>();
  /** The speech server's model that speaks it; empty: the voice's own. */
  voiceModel = input('');
  picked = output<{ voice: string; model: string }>();
  label = input('Voice');
  /** The entry for no choice of its own; empty: there isn't one. */
  none = input('');
  says = input('Hello. This is how I sound when I read a reply to you.');
  sampleId = computed(() => `sample:${this.label()}`);

  /** Every model there is: those of your speech servers, then the built-in one. */
  sources = computed<Source[]>(() => {
    const info = this.speech.info(), out: Source[] = [];
    for (const s of (info?.servers ?? []).filter(x => x.enabled)) {
      const at = s.name + (s.error ? ', not answering' : ''), here = s.voices.filter(v => v.here);
      const group = (voices: typeof here) => voices.length ? [{ name: '', voices: voices.map(v => ({ id: v.id, name: v.name })) }] : [];
      if (s.tells_models || here.some(v => v.models.length)) {
        for (const m of speakingModels(s)) {
          out.push({ key: `${s.id}:${m.id}`, label: `${m.id} (${at})`, model: m.id, loads: m.loaded === false,
            groups: group(here.filter(v => v.models.includes(m.id))) });
        }
      } else if (here.length || speakingModels(s).length) {  // it doesn't say which model speaks what: its default one speaks them all
        out.push({ key: s.id, label: s.model ? `${s.model} (${at})` : at, model: '', loads: false, groups: group(here) });
      }
    }
    const groups = builtInVoices(info);
    if (groups.length) out.push({ key: 'builtin', label: 'Kokoro (built in)', model: '', loads: false, groups });
    return out;
  });
  /** The model that speaks the voice now: the one chosen for it if it can, else the voice's own. */
  source = computed<Source | null>(() => {
    const id = this.voice(), can = this.sources().filter(s => has(s, id));
    const own = this.speech.info()?.servers.flatMap(s => s.voices).find(v => v.id === id)?.default_model;
    return can.find(s => s.model && s.model === this.voiceModel()) ?? can.find(s => s.model === own) ?? can[0] ?? null;
  });

  /** Another model: with the same voice if it speaks that, else with its first one. */
  choose(key: string) {
    const s = this.sources().find(x => x.key === key);
    if (s) this.picked.emit({ voice: has(s, this.voice()) ? this.voice() : s.groups[0].voices[0].id, model: s.model });
    else if (!key) this.picked.emit({ voice: '', model: '' });
  }
  hear() { this.speech.sample(this.sampleId(), this.says(), this.voice(), this.source()?.model ?? ''); }
}

/** The built-in server's voices by language, English first. */
export function builtInVoices(info: SpeechInfo | null): Group[] {
  const by = new Map<string, Group>(), rank = (l: string) => l === 'en-us' ? 0 : l.startsWith('en') ? 1 : 2;
  for (const v of [...info?.voices ?? []].sort((a, b) => rank(a.language) - rank(b.language) || a.language.localeCompare(b.language))) {
    const g = by.get(v.language) ?? { name: LANGUAGES[v.language] ?? (v.language || 'Other'), voices: [] };
    g.voices.push({ id: v.id, name: v.name + (v.gender ? ` (${v.gender})` : '') });
    by.set(v.language, g);
  }
  return [...by.values()];
}

function has(s: Source, voice: string): boolean { return s.groups.some(g => g.voices.some(v => v.id === voice)); }

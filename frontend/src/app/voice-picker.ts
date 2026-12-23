import { Component, computed, inject, input, model } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Icon } from './icon';
import { Voice } from './voice';

const LANGUAGES: Record<string, string> = {
  'en-us': 'American English', 'en-gb': 'British English', es: 'Spanish', 'fr-fr': 'French', hi: 'Hindi',
  it: 'Italian', ja: 'Japanese', 'pt-br': 'Brazilian Portuguese', zh: 'Chinese',
};

/** Choose one of the speech service's voices, and hear it. */
@Component({
  selector: 'hq-voice-picker',
  imports: [FormsModule, Icon],
  template: `
    <span class="voice-pick">
      <select name="voice" [attr.aria-label]="label()" [ngModel]="voice()" (ngModelChange)="voice.set($event)" [ngModelOptions]="{ standalone: true }">
        @if (none()) { <option value="">{{ none() }}</option> }
        @if (missing()) { <option [value]="voice()">{{ voice() }} (not available now)</option> }
        @for (g of groups(); track g.name) {
          <optgroup [label]="g.name">
            @for (v of g.voices; track v.id) { <option [value]="v.id">{{ v.name }}{{ v.gender ? ' (' + v.gender + ')' : '' }}</option> }
          </optgroup>
        }
      </select>
      <button type="button" class="ghost" (click)="hear()" [disabled]="!speech.canSpeak()"
              [title]="speech.canSpeak() ? 'Hear this voice' : 'Voice isn\\'t running (Settings → Voice)'">
        <hq-icon [name]="speech.reading() === sampleId() ? 'square' : 'speaker'" [size]="15" />
        {{ speech.reading() === sampleId() ? 'Stop' : 'Hear it' }}</button>
    </span>`,
})
export class VoicePicker {
  speech = inject(Voice);
  voice = model.required<string>();
  label = input('Voice');
  /** The entry for no choice of its own; empty: there isn't one. */
  none = input('');
  says = input('Hello. This is how I sound when I read a reply to you.');
  sampleId = computed(() => `sample:${this.label()}`);

  private voices = computed(() => this.speech.info()?.voices ?? []);
  missing = computed(() => !!this.voice() && !this.groups().some(g => g.voices.some(v => v.id === this.voice())));
  groups = computed(() => {
    const by = new Map<string, { id: string; name: string; gender: string }[]>();
    for (const v of this.voices()) by.set(v.language, [...(by.get(v.language) ?? []), v]);
    const rank = (l: string) => l.startsWith('en') ? 0 : 1;
    const own = (this.speech.info()?.servers ?? []).filter(s => s.enabled).map(s => ({
      name: s.name + (s.error ? ' (not answering)' : ''),
      voices: s.voices.filter(v => v.here).map(v => ({ id: v.id, name: v.name, gender: '' })) })).filter(g => g.voices.length);
    return own.concat([...by].sort(([a], [b]) => rank(a) - rank(b) || (a === 'en-us' ? -1 : b === 'en-us' ? 1 : a.localeCompare(b)))
      .map(([l, voices]) => ({ name: LANGUAGES[l] ?? (l || 'Other'), voices })));
  });
  hear() { this.speech.sample(this.sampleId(), this.says(), this.voice()); }
}

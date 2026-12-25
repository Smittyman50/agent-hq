import { Component, computed, inject, input, output } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Icon } from './icon';
import { Voice } from './voice';

const LANGUAGES: Record<string, string> = {
  'en-us': 'American English', 'en-gb': 'British English', es: 'Spanish', 'fr-fr': 'French', hi: 'Hindi',
  it: 'Italian', ja: 'Japanese', 'pt-br': 'Brazilian Portuguese', zh: 'Chinese',
};

/** Choose a voice, and the model that speaks it where its speech server has several, and hear it. */
@Component({
  selector: 'hq-voice-picker',
  imports: [FormsModule, Icon],
  template: `
    <span class="voice-pick">
      <select name="voice" [attr.aria-label]="label()" [ngModel]="voice()" (ngModelChange)="picked.emit({ voice: $event, model: '' })" [ngModelOptions]="{ standalone: true }">
        @if (none()) { <option value="">{{ none() }}</option> }
        @if (missing()) { <option [value]="voice()">{{ voice() }} (not available now)</option> }
        @for (g of groups(); track g.name) {
          <optgroup [label]="g.name">
            @for (v of g.voices; track v.id) { <option [value]="v.id">{{ v.name }}{{ v.gender ? ' (' + v.gender + ')' : '' }}</option> }
          </optgroup>
        }
      </select>
      @if (chosen(); as c) { @if (c.models.length > 1 || voiceModel()) {
        <select name="voicemodel" [attr.aria-label]="label() + ' model'" title="The speech model that speaks this voice"
                [ngModel]="voiceModel()" (ngModelChange)="picked.emit({ voice: voice(), model: $event })" [ngModelOptions]="{ standalone: true }">
          <option value="">Its usual model{{ c.default_model ? ' (' + c.default_model + ')' : '' }}</option>
          @if (voiceModel() && !c.models.includes(voiceModel())) { <option [value]="voiceModel()">{{ voiceModel() }} (not available now)</option> }
          @for (m of c.models; track m) { <option [value]="m">{{ m }}</option> }
        </select>
      } }
      <button type="button" class="ghost" (click)="hear()" [disabled]="!speech.canSpeak()"
              [title]="speech.canSpeak() ? 'Hear this voice' : 'Voice isn\\'t running (Settings → Voice)'">
        <hq-icon [name]="speech.reading() === sampleId() ? 'square' : 'speaker'" [size]="15" />
        {{ speech.reading() === sampleId() ? 'Stop' : 'Hear it' }}</button>
      @if (loads(); as m) { <small class="muted">{{ m }} is loaded when it's needed, so the first words can take several seconds.</small> }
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

  private servers = computed(() => (this.speech.info()?.servers ?? []).filter(s => s.enabled));
  private voices = computed(() => this.speech.info()?.voices ?? []);
  missing = computed(() => !!this.voice() && !this.groups().some(g => g.voices.some(v => v.id === this.voice())));
  groups = computed(() => {
    const by = new Map<string, { id: string; name: string; gender: string }[]>();
    for (const v of this.voices()) by.set(v.language, [...(by.get(v.language) ?? []), v]);
    const rank = (l: string) => l.startsWith('en') ? 0 : 1;
    const own = this.servers().map(s => ({
      name: s.name + (s.error ? ' (not answering)' : ''),
      voices: s.voices.filter(v => v.here).map(v => ({ id: v.id, name: v.name, gender: '' })) })).filter(g => g.voices.length);
    return own.concat([...by].sort(([a], [b]) => rank(a) - rank(b) || (a === 'en-us' ? -1 : b === 'en-us' ? 1 : a.localeCompare(b)))
      .map(([l, voices]) => ({ name: LANGUAGES[l] ?? (l || 'Other'), voices })));
  });
  /** The chosen voice, when it's a speech server's. */
  chosen = computed(() => this.servers().flatMap(s => s.voices).find(v => v.here && v.id === this.voice()) ?? null);
  /** The model that will speak, when it isn't loaded now. */
  loads = computed(() => {
    const c = this.chosen(), id = c && (c.models.includes(this.voiceModel()) ? this.voiceModel() : c.default_model);
    const at = this.servers().find(s => s.voices.some(v => v.id === c?.id));
    return id && at?.models.some(m => m.id === id && m.loaded === false) ? id : '';
  });
  hear() { this.speech.sample(this.sampleId(), this.says(), this.voice(), this.voiceModel()); }
}

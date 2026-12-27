import { Component, computed, input, model, output } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { ModelChoice, ProviderInfo, SettingGroup, SettingItem, SettingValue } from './api.service';
import { ModelPicker } from './model-picker';

/** What was changed and not saved yet: a value, or null for a reset. */
export type SettingEdits = Record<string, SettingValue | null>;

/**
 * Settings as labelled rows with a tip, in groups (Settings → System, and the sign-in lengths on
 * Security). The rows come from backend/app/live_settings.py. Nothing is saved here: changes
 * collect in `edits`, which the page sends.
 */
@Component({
  selector: 'hq-setting-rows',
  imports: [FormsModule, ModelPicker],
  template: `
    @for (g of groups(); track g.title) {
      <section class="set-group">
        <h3>{{ g.title }}</h3>
        @if (g.hint) { <p class="set-tip">{{ g.hint }}</p> }
        @for (i of g.items; track i.key) {
          <div class="set-row">
            <div>
              @if (i.kind === 'several' || i.kind === 'model') { <span class="set-label">{{ i.label }}</span> }
              @else { <label class="set-label" [attr.for]="id(i)">{{ i.label }}</label> }
              <span class="set-tip" [id]="id(i) + '-tip'">{{ i.help }}</span>
            </div>
            <div class="set-control">
              @switch (i.kind) {
                @case ('bool') {
                  <input type="checkbox" [id]="id(i)" [attr.aria-describedby]="id(i) + '-tip'" [ngModel]="now(i)" (ngModelChange)="set(i, $event)">
                }
                @case ('choice') {
                  <select [id]="id(i)" [attr.aria-describedby]="id(i) + '-tip'" [ngModel]="now(i)" (ngModelChange)="set(i, $event)">
                    @for (c of i.choices; track c.value) { <option [value]="c.value">{{ c.label }}</option> }
                  </select>
                }
                @case ('several') {
                  <div role="group" [attr.aria-label]="i.label">
                    @for (c of i.choices; track c.value) {
                      <label class="check"><input type="checkbox" [ngModel]="has(i, c.value)" (ngModelChange)="toggle(i, c.value, $event)"> {{ c.label }}</label>
                    }
                  </div>
                }
                @case ('model') {
                  <hq-model-picker label="Model" [providers]="providers()" [optional]="true" [noneLabel]="i.none"
                    [providerId]="choice(i).provider_id" (providerIdChange)="set(i, { provider_id: $event, model: choice(i).model })"
                    [modelName]="choice(i).model" (modelNameChange)="set(i, { provider_id: choice(i).provider_id, model: $event })" />
                }
                @case ('text') {
                  <input type="text" [id]="id(i)" [attr.aria-describedby]="id(i) + '-tip'" [ngModel]="now(i)" (ngModelChange)="set(i, $event)" spellcheck="false">
                }
                @case ('secret') {
                  <!-- An address with its password masked: leave the dots to keep the password, or type a new one. -->
                  <input type="text" [id]="id(i)" [attr.aria-describedby]="id(i) + '-tip'" [ngModel]="now(i)" (ngModelChange)="set(i, $event)"
                    spellcheck="false" autocomplete="off" data-1p-ignore data-lpignore="true">
                }
                @default {
                  <span class="set-number"><input type="number" [id]="id(i)" [attr.aria-describedby]="id(i) + '-tip'" [min]="i.min" [max]="i.max" step="any"
                    [ngModel]="now(i)" (ngModelChange)="set(i, $event)"> {{ i.unit }}</span>
                }
              }
              @if (!same(now(i), i.default)) {
                <span class="set-tip">Starts at {{ shown(i, i.default) }}.
                  <button type="button" class="link" [attr.aria-label]="'Reset ' + i.label" (click)="reset(i)">Reset</button></span>
              }
            </div>
          </div>
        }
      </section>
    }`,
  styles: [`
    .set-group { border: 1px solid var(--line); border-radius: 8px; padding: 12px 16px 4px; margin: 0 0 16px; }
    .set-group h3 { margin: 0; }
    .set-tip { display: block; margin: 2px 0 0; max-width: 72ch; color: var(--muted); font-size: 12.5px; }
    .set-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 6px 24px; align-items: start; padding: 12px 0; }
    .set-row + .set-row { border-top: 1px solid var(--line); }
    .set-label { display: block; margin: 0; color: var(--text); }
    .set-control { min-width: 0; }
    .set-control > input[type=text], .set-control > select { display: block; max-width: 360px; margin: 0; }
    .set-control > input[type=checkbox] { display: block; width: 18px; height: 18px; margin: 1px 0 0; }
    .set-number { display: flex; align-items: center; gap: 8px; color: var(--muted); }
    .set-number input { width: 110px; margin: 0; }
  `],
})
export class SettingRows {
  groups = input.required<SettingGroup[]>();
  providers = input<ProviderInfo[]>([]);
  edits = model.required<SettingEdits>();

  id(i: SettingItem) { return 'set-' + i.key.replace(/\W/g, '-'); }
  now(i: SettingItem): SettingValue {
    const e = this.edits();
    return i.key in e ? e[i.key] ?? i.default : i.value;
  }
  choice(i: SettingItem) { return this.now(i) as ModelChoice; }
  same(a: unknown, b: unknown) { return JSON.stringify(a) === JSON.stringify(b); }
  private without(i: SettingItem): SettingEdits {
    const { [i.key]: _, ...rest } = this.edits();
    return rest;
  }
  /** An emptied number is kept as an empty text, so it isn't taken for a reset: saving it says a number is needed. */
  set(i: SettingItem, v: SettingValue | null) {
    this.edits.set(this.same(v, i.value) ? this.without(i) : { ...this.without(i), [i.key]: v ?? '' });
  }
  reset(i: SettingItem) {
    this.edits.set(i.changed ? { ...this.without(i), [i.key]: null } : this.without(i));
  }
  has(i: SettingItem, v: string) { return (this.now(i) as string[]).includes(v); }
  toggle(i: SettingItem, v: string, on: boolean) {
    const have = this.now(i) as string[];
    this.set(i, i.choices.map(c => c.value).filter(c => c === v ? on : have.includes(c)));
  }
  shown(i: SettingItem, v: SettingValue): string {
    const name = (x: unknown) => i.choices.find(c => c.value === x)?.label ?? String(x);
    if (i.kind === 'bool') return v ? 'on' : 'off';
    if (i.kind === 'model') return (v as ModelChoice).model || i.none;
    if (Array.isArray(v)) return v.map(name).join(', ') || 'none';
    if (v === '') return 'empty';
    return name(v) + (i.unit ? ' ' + i.unit : '');
  }
}

/** The bar with Save, the same on every settings page: greyed out until something changed, then
 *  what happened. Stays in view while the page scrolls. More buttons go inside it, on the right. */
@Component({
  selector: 'hq-setting-save',
  host: { '[class.flat]': 'flat()' },
  template: `
    <div class="actions">
      <button [type]="submit() ? 'submit' : 'button'" (click)="submit() || save.emit()"
        [disabled]="!(open() || isNew()) || busy() || blocked()">{{ label() }}</button>
      @if (open() || isNew() || closable()) {
        <button type="button" class="ghost" (click)="cancel.emit()" [disabled]="busy()">{{ open() || isNew() ? 'Cancel' : 'Close' }}</button>
      }
      @if (error()) { <span class="says error" role="alert">{{ error() }}</span> }
      @else { <span class="says muted" role="status" [class.saved]="done()">{{ done() ? '✓ ' : '' }}{{ says() }}</span> }
      <span class="more"><ng-content /></span>
    </div>`,
  styles: [`
    :host { display: block; position: sticky; bottom: 0; z-index: 1; background: var(--bg); border-top: 1px solid var(--line); }
    :host(.flat) { position: static; background: none; border: 0; }
    .actions { flex-wrap: wrap; align-items: center; gap: 12px; margin: 0; padding: 12px 0 16px; }
    :host(.flat) .actions { padding: 4px 0; }
    .says { font-size: 12.5px; }
    .saved { color: var(--ok); font-size: 14px; }
    .more { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-left: auto; }
    .more:empty { display: none; }
  `],
})
export class SettingSave {
  /** How many changes, where the page counts them; otherwise `changed`. */
  count = input(0);
  changed = input(false);
  /** Not saved for the first time yet, so it can be saved without a change. */
  isNew = input(false);
  busy = input(false);
  /** Something else is going on, or something needed is missing. */
  blocked = input(false);
  note = input('');
  error = input('');
  label = input('Save');
  /** Its form saves (ngSubmit), so Enter in a field does too. */
  submit = input(false);
  /** Offer Close when there's nothing to cancel. */
  closable = input(false);
  /** Inside a card: part of it, instead of a bar at the bottom of the page. */
  flat = input(false);
  idle = input('Changes reach every agent within a few seconds, without a restart.');
  save = output();
  cancel = output();
  open = computed(() => this.count() > 0 || this.changed());
  done = computed(() => !this.busy() && !this.open() && !this.isNew() && !!this.note());
  says = computed(() => this.busy() ? 'Saving…'
    : this.count() ? `${this.count()} unsaved change${this.count() === 1 ? '' : 's'}.`
    : this.changed() ? 'Unsaved changes.'
    : this.isNew() ? 'Not saved yet.'
    : this.note() || this.idle());
}

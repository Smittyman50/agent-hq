import { Component, Input } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { LabAccess, LabField, LabIntegration, Resource } from './api.service';

const SEALED = 'enc:v1:';

/** What the form holds for a lab tools instance. `saved` is what the server has (secrets
 *  encrypted); `values` is what you typed; a saved secret you clear is in `cleared`. */
export interface LabForm {
  integrations: string[]; access: LabAccess;
  values: Record<string, string>; saved: Record<string, string>; cleared: string[];
}

export function newLabForm(r?: Resource | null): LabForm {
  const saved = { ...(r?.lab?.env ?? {}) };
  const values: Record<string, string> = {};
  for (const [k, v] of Object.entries(saved)) if (!v.startsWith(SEALED)) values[k] = v;
  return { integrations: [...(r?.lab?.integrations ?? [])], access: r?.lab?.access ?? 'read', values, saved, cleared: [] };
}

export function labFields(form: LabForm, catalog: LabIntegration[]): LabField[] {
  return catalog.filter(i => form.integrations.includes(i.name)).flatMap(i => i.fields);
}

/** The credentials to send: what you typed, else the saved (encrypted) value unless cleared. */
export function labEnv(form: LabForm, catalog: LabIntegration[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const f of labFields(form, catalog)) {
    const typed = (form.values[f.name] ?? '').trim();
    if (typed) out[f.name] = typed;
    else if (f.secret && form.saved[f.name] && !form.cleared.includes(f.name)) out[f.name] = form.saved[f.name];
  }
  return out;
}

export function labDirty(form: LabForm, r: Resource, catalog: LabIntegration[]): boolean {
  const lab = r.lab; if (!lab) return false;
  const env = labEnv(form, catalog), saved = lab.env;
  const same = (a: string[], b: string[]) => a.length === b.length && a.every(x => b.includes(x));
  return !same(form.integrations, lab.integrations) || form.access !== lab.access
    || Object.keys(env).length !== Object.keys(saved).length || Object.entries(env).some(([k, v]) => saved[k] !== v);
}

/** Integrations, read or write, and the credentials the chosen integrations need. */
@Component({
  selector: 'hq-lab-fields',
  imports: [FormsModule],
  template: `
  <fieldset><legend>Integrations</legend>
    @for (i of catalog; track i.name) {
      <label class="check" [title]="i.summary"><input type="checkbox" [checked]="form.integrations.includes(i.name)"
        (change)="toggle(i.name)"> <b>{{ i.name }}</b> <span class="muted small">{{ i.summary }}</span></label>
    }
  </fieldset>
  <label>Access
    <select [name]="prefix + 'access'" [(ngModel)]="form.access">
      <option value="read">Read: look only. It can't change anything, whatever an alert says.</option>
      <option value="write">Write: read tools plus write tools, each asking you first</option>
    </select></label>
  @if (form.access === 'write') {
    <p class="hint inline-hint">Give a write instance its own narrow write credentials, and only to the agent that applies fixes.
      @if (form.integrations.includes('ssh')) { It uses the SSH key and known hosts from <b>Lab setup</b>. }</p>
  }
  @if (fields().length) {
    <fieldset><legend>Credentials <small class="muted">secrets are stored encrypted</small></legend>
      @for (f of fields(); track f.name) {
        <label>{{ f.label }} <small><code>{{ f.name }}</code></small>
          @if (f.secret) {
            <input type="password" autocomplete="new-password" [name]="prefix + f.name" [(ngModel)]="form.values[f.name]"
              [placeholder]="isSaved(f.name) ? 'saved (encrypted): type to replace' : ''">
          } @else {
            <input [name]="prefix + f.name" [(ngModel)]="form.values[f.name]" autocomplete="off">
          }
        </label>
        @if (f.secret && isSaved(f.name)) {
          <button type="button" class="ghost small-btn" (click)="clear(f.name)">Remove saved {{ f.label.toLowerCase() }}</button>
        }
      }
    </fieldset>
  } @else if (form.integrations.length) {
    <p class="hint inline-hint">These integrations need no credentials.</p>
  }`,
  styles: [`.small-btn { padding: 2px 8px; font-size: 12px; margin: -4px 0 8px; }
            label.check b { margin-right: 4px; }`],
})
export class LabFieldsComponent {
  @Input({ required: true }) form!: LabForm;
  @Input({ required: true }) catalog: LabIntegration[] = [];
  @Input() prefix = 'lab-';

  fields() { return labFields(this.form, this.catalog); }
  isSaved(name: string) { return !!this.form.saved[name] && this.form.saved[name].startsWith(SEALED) && !this.form.cleared.includes(name); }
  clear(name: string) { this.form.cleared = [...this.form.cleared, name]; this.form.values[name] = ''; }
  toggle(name: string) {
    const l = this.form.integrations;
    this.form.integrations = l.includes(name) ? l.filter(x => x !== name)
      : this.catalog.map(i => i.name).filter(n => n === name || l.includes(n));
  }
}

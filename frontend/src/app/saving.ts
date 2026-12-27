import { Component, input, output, signal } from '@angular/core';
import { Observable } from 'rxjs';
import { SettingSave } from './setting-rows';

/** What the Save bar says once something is saved, with anything worth adding. */
export function savedAt(more = ''): string {
  return `Saved at ${new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}.${more ? ' ' + more : ''}`;
}

/** Ask before unsaved changes are lost. */
export function leaveUnsaved(changed: boolean, what: string): boolean {
  return !changed || confirm(`Leave without saving your changes to ${what}?`);
}

/** Why a save failed, from the server's answer. */
export function notSaved(e: { status?: number; error?: { detail?: unknown } }): string {
  const why = e.error?.detail;
  if (typeof why === 'string') return `Not saved: ${why}`;
  if (Array.isArray(why) && why[0]?.msg) return `Not saved: ${String(why[0].loc?.at(-1) ?? 'a field').replaceAll('_', ' ')}: ${why[0].msg}`;
  return e.status ? `Not saved (error ${e.status}).` : 'Not saved: Agent HQ didn\'t answer.';
}

/** Lists whose order means nothing: ticking a box off and on again isn't a change. */
const UNORDERED = /_ids$|^delegates$|^types$/;

/** A value as text to compare: keys sorted, and empty, null and missing are the same thing. */
function plain(v: unknown): string {
  const tidy = (x: unknown, key = ''): unknown => {
    if (Array.isArray(x)) { const l = x.map(y => tidy(y)); return UNORDERED.test(key) ? l.sort() : l; }
    if (x && typeof x === 'object') {
      return Object.fromEntries(Object.entries(x).map(([k, y]) => [k, tidy(y, k)] as const)
        .filter(([, y]) => y !== null).sort(([a], [b]) => a < b ? -1 : 1));
    }
    return x === '' || x === undefined ? null : x;
  };
  return JSON.stringify(tidy(v));
}

/**
 * What a settings form had when it was loaded or last saved, so its Save button (hq-form-save)
 * is only offered when something changed, and says when it was saved.
 *
 * `now` gives what's in the form (null: it isn't open). `skip` are fields the server reports
 * and the form doesn't edit, such as when something last ran.
 */
export class Saving<T extends object> {
  busy = signal(false);
  note = signal('');
  error = signal('');
  /** Not saved for the first time yet: it can be saved as it is. */
  isNew = signal(false);
  private base: Partial<T> | null = null;
  private was = '';

  constructor(private now: () => T | null | undefined, private skip: (keyof T)[] = []) {}

  private edited(v: T): Partial<T> {
    const x: Partial<T> = { ...v };
    for (const k of this.skip) delete x[k];
    return x;
  }

  /** The form was opened. `saved`: what the server has, if that's not what the form shows. */
  start(isNew = false, saved?: T) {
    this.isNew.set(isNew);
    this.note.set('');
    this.error.set('');
    this.rebase(saved);
  }

  /** What's in the form is what the server has. */
  rebase(saved?: T) {
    const v = saved ?? this.now();
    this.base = v ? structuredClone(this.edited(v)) : null;
    this.was = plain(this.base);
  }

  /** What the server reports now, with your changes kept. */
  merge(fresh: T): T {
    const out = { ...this.now()! };
    for (const k of this.skip) out[k] = fresh[k];
    return out;
  }

  changed(): boolean {
    const v = this.now();
    return !!v && !!this.base && plain(this.edited(v)) !== this.was;
  }

  /** The form as it was saved, for Cancel. */
  original(): T {
    const out = { ...structuredClone(this.base) } as T, v = this.now();
    for (const k of this.skip) if (v && k in v) out[k] = v[k];
    this.error.set('');
    return out;
  }

  /** Something the server changed by itself while the form is open: not a change of yours. */
  absorb(change: (saved: T) => void) {
    if (!this.base) return;
    change(this.base as T);
    this.was = plain(this.base);
  }

  /** Save. `done` puts the server's answer in the form, and may return something to add to the note. */
  run<R>(req: Observable<R>, done: (r: R) => string | void) {
    this.busy.set(true);
    this.note.set('');
    this.error.set('');
    req.subscribe({
      next: r => {
        const more = done(r);
        this.busy.set(false);
        this.isNew.set(false);
        this.rebase();
        this.note.set(savedAt(more || ''));
      },
      error: e => {
        this.busy.set(false);
        this.error.set(notSaved(e));
      },
    });
  }
}

/** The Save bar for a form tracked by a Saving. More buttons go inside it. */
@Component({
  selector: 'hq-form-save',
  imports: [SettingSave],
  template: `
    <hq-setting-save [changed]="changed()" [isNew]="of().isNew()" [busy]="of().busy()" [note]="of().note()" [error]="of().error()"
      [label]="label()" [submit]="submit()" [closable]="closable()" [flat]="flat()" [blocked]="blocked()" idle=""
      (save)="save.emit()" (cancel)="cancel.emit()"><ng-content /></hq-setting-save>`,
  styles: [':host { display: contents; }'],
})
export class FormSave {
  of = input.required<Pick<Saving<object>, 'isNew' | 'busy' | 'note' | 'error'>>();
  changed = input.required<boolean>();
  label = input('Save');
  submit = input(false);
  closable = input(false);
  flat = input(false);
  blocked = input(false);
  save = output();
  cancel = output();
}

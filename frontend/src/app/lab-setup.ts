import { Component, EventEmitter, Input, OnInit, Output, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Api, HostKey, LabOverview, LabSetup, LabSetupReply } from './api.service';
import { SettingSave } from './setting-rows';
import { leaveUnsaved, notSaved, savedAt } from './saving';

/** Lab setup: what every lab tools instance shares. The inventory, your CA certificate, the
 *  SSH key Agent HQ made for the ssh integration, and the host keys you trust. */
@Component({
  selector: 'hq-lab-setup',
  imports: [FormsModule, SettingSave],
  template: `
  <form class="editor" (ngSubmit)="save()">
    <h2>Lab setup</h2>
    <p class="hint inline-hint">Every lab tools instance reads these. Saving restarts the instances Agent HQ runs
      (a few seconds each) so they pick the changes up. Nothing here is a secret except the SSH key, which is stored encrypted.</p>
    @if (overview?.image_ready === false) {
      <p class="error">The image <code>{{ overview?.image }}</code> isn't on this host yet. The next deploy builds it, or run
        <code>docker compose --profile images build labtools-image</code>.</p>
    }

    <label>Inventory <small>YAML: devices, service addresses and SSH allow-lists. No secrets.</small>
      <textarea name="inventory" rows="22" spellcheck="false" [(ngModel)]="inventory"
        placeholder="mikrotik:&#10;  - name: crs-core&#10;    host: crs-core.home.arpa"></textarea></label>
    @if (!inventory.trim()) {
      <button type="button" class="ghost small-btn" (click)="inventory = setup().example">Start from the example</button>
    }
    <label>CA certificate <small>PEM, e.g. your step-ca root_ca.crt, so HTTPS to your systems is verified</small>
      <textarea name="ca" rows="4" spellcheck="false" [(ngModel)]="ca" placeholder="-----BEGIN CERTIFICATE-----"></textarea></label>
    @for (w of warnings(); track w) { <p class="hint inline-hint">⚠ {{ w }}</p> }
    @if (note()) { <p class="hint inline-hint">{{ note() }}</p> }
    @if (error()) { <p class="error">{{ error() }}</p> }
    <hq-setting-save class="save-row" [submit]="true" [changed]="dirty()" [busy]="saving() === 'setup'" [blocked]="busy()"
      [note]="saved().setup" [error]="failed().setup" idle="" (cancel)="revert(); failed.set(none)" />

    <fieldset><legend>SSH key</legend>
      <p class="hint inline-hint">For the <b>ssh</b> integration of write instances: restarting allow-listed services and
        containers on the inventory's <code>ssh_hosts</code>. Add the public key to the SSH user's
        <code>~/.ssh/authorized_keys</code> on each host, and a sudoers line for exactly the allowed restarts
        (docs/labtools.md).</p>
      @if (setup().has_ssh_key) {
        <label>Public key <textarea name="pub" rows="2" readonly [ngModel]="setup().ssh_public"></textarea></label>
        <div class="actions">
          <button type="button" class="ghost" (click)="copy(setup().ssh_public)">{{ copied() ? 'Copied' : 'Copy' }}</button>
          <button type="button" class="ghost" (click)="makeKey(true)" [disabled]="busy()">Replace key</button>
        </div>
      } @else {
        <button type="button" (click)="makeKey(false)" [disabled]="busy()">Make a key</button>
      }
    </fieldset>

    <fieldset><legend>Trusted host keys</legend>
      <p class="hint inline-hint">The ssh integration refuses hosts whose key isn't here. <b>Scan</b> reads the key each
        <code>ssh_hosts</code> host presents (nothing logs in); check the fingerprints against the hosts
        (<code>ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</code>) before you trust them.</p>
      <div class="actions">
        <button type="button" class="ghost" (click)="scan()" [disabled]="busy() || !setup().ssh_hosts.length"
          [title]="setup().ssh_hosts.join(', ')">{{ scanning() ? 'Scanning…' : 'Scan ' + setup().ssh_hosts.length + ' host' + (setup().ssh_hosts.length === 1 ? '' : 's') }}</button>
      </div>
      @if (!setup().ssh_hosts.length) { <p class="hint inline-hint">Add <code>ssh_hosts</code> to the inventory (and save) to scan them.</p> }
      @for (k of keys(); track k.host + k.port) {
        <div class="hostkey">
          @if (k.state === 'new' || k.state === 'changed') {
            <label class="check"><input type="checkbox" [checked]="picked.has(k.known_hosts!)" (change)="pick(k.known_hosts!)">
              <code>{{ k.host }}{{ k.port !== 22 ? ':' + k.port : '' }}</code></label>
          } @else { <code>{{ k.host }}{{ k.port !== 22 ? ':' + k.port : '' }}</code> }
          @if (k.error) { <span class="error small">{{ k.error }}</span> }
          @else {
            <span class="small"><span class="muted">{{ k.type }}</span> {{ k.fingerprint }}
              <span class="pill" [class.done]="k.state === 'known'" [class.failed]="k.state === 'changed'">{{
                k.state === 'known' ? 'trusted' : k.state === 'changed' ? 'key changed' : 'new' }}</span></span>
          }
        </div>
      }
      @if (picked.size) {
        <div class="actions"><button type="button" (click)="trust()" [disabled]="busy()">Trust {{ picked.size }} key{{ picked.size === 1 ? '' : 's' }}</button></div>
      }
      <details><summary class="muted small">known_hosts</summary>
        <textarea name="known" rows="5" spellcheck="false" [(ngModel)]="known"></textarea>
        <hq-setting-save [flat]="true" [changed]="known !== setup().known_hosts" [busy]="saving() === 'known'" [blocked]="busy()"
          [note]="saved().known" [error]="failed().known" idle="" (save)="saveKnown()" (cancel)="known = setup().known_hosts; failed.set(none)" />
      </details>
    </fieldset>
  </form>`,
  styles: [`.save-row { margin-bottom: 12px; }
            .small-btn { padding: 2px 8px; font-size: 12px; margin: -4px 0 10px; }
            .hostkey { display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: baseline; padding: 4px 0; }
            .hostkey label.check { margin: 0; }
            .small { font-size: 12px; }
            details { margin-top: 10px; }`],
})
export class LabSetupComponent implements OnInit {
  private api = inject(Api);
  @Input() overview: LabOverview | null = null;
  /** Instances were restarted (their status may have changed). */
  @Output() changed = new EventEmitter<string[]>();

  setup = signal<LabSetup>({ inventory: '', ca_pem: '', ssh_public: '', has_ssh_key: false, known_hosts: '', example: '', ssh_hosts: [] });
  inventory = ''; ca = ''; known = '';
  busy = signal(false); scanning = signal(false); copied = signal(false);
  error = signal(''); note = signal(''); warnings = signal<string[]>([]);
  keys = signal<HostKey[]>([]);
  picked = new Set<string>();
  /** The two Save buttons: which is saving, when each was saved, and why it wasn't. */
  readonly none = { setup: '', known: '' };
  saving = signal<'' | 'setup' | 'known'>('');
  saved = signal(this.none);
  failed = signal(this.none);
  leave() { return leaveUnsaved(this.dirty() || this.known !== this.setup().known_hosts, 'Lab setup'); }

  ngOnInit() {
    if (this.overview) this.apply(this.overview.setup);
    else this.api.labOverview().subscribe({ next: o => this.apply(o.setup), error: this.fail });
  }

  /** What the server has now. What you're still editing stays, except what was just saved. */
  private apply(s: LabSetup, saved = '') {
    const editing = this.dirty() && saved !== 'setup', known = this.known !== this.setup().known_hosts && saved !== 'known';
    this.setup.set(s);
    if (!editing) this.revert();
    if (!known) this.known = s.known_hosts;
  }
  revert() { const s = this.setup(); this.inventory = s.inventory; this.ca = s.ca_pem; }
  dirty() { const s = this.setup(); return this.inventory !== s.inventory || this.ca.trim() !== s.ca_pem.trim(); }

  private fail = (e: any) => { this.busy.set(false); this.scanning.set(false); this.error.set(e.error?.detail ?? 'That didn\'t work'); };
  private done = (r: LabSetupReply) => {
    this.busy.set(false); this.apply(r.setup); this.warnings.set(r.warnings);
    this.note.set(r.recreated.length ? `Saved. Restarted ${r.recreated.join(', ')}.` : 'Saved.');
    this.restarted(r);
  };
  private restarted(r: LabSetupReply) {
    if (r.recreated.length) this.changed.emit(r.recreated);
  }
  private start() { this.busy.set(true); this.error.set(''); this.note.set(''); }

  save() {
    const s = this.setup(), body: { inventory?: string; ca_pem?: string } = {};
    if (this.inventory !== s.inventory) body.inventory = this.inventory;
    if (this.ca.trim() !== s.ca_pem.trim()) body.ca_pem = this.ca;
    this.send('setup', body);
  }

  private send(what: 'setup' | 'known', body: { inventory?: string; ca_pem?: string; known_hosts?: string }) {
    this.start();
    this.saving.set(what); this.saved.set(this.none); this.failed.set(this.none);
    this.api.saveLabSetup(body).subscribe({
      next: r => {
        this.busy.set(false); this.saving.set(''); this.apply(r.setup, what); this.warnings.set(r.warnings);
        this.saved.set({ ...this.none, [what]: savedAt(r.recreated.length ? `Restarted ${r.recreated.join(', ')}.` : '') });
        this.restarted(r);
      },
      error: e => { this.busy.set(false); this.saving.set(''); this.failed.set({ ...this.none, [what]: notSaved(e) }); },
    });
  }

  saveKnown() { this.send('known', { known_hosts: this.known }); }

  makeKey(replace: boolean) {
    if (replace && !confirm('Replace the SSH key? Hosts that trust the old public key must be given the new one.')) return;
    this.start();
    this.api.labSshKey(replace).subscribe({ next: this.done, error: this.fail });
  }

  copy(text: string) {
    navigator.clipboard?.writeText(text).then(() => { this.copied.set(true); setTimeout(() => this.copied.set(false), 1500); });
  }

  scan() {
    this.scanning.set(true); this.busy.set(true); this.error.set(''); this.picked.clear();
    this.api.labScan().subscribe({
      next: r => { this.scanning.set(false); this.busy.set(false); this.keys.set(r.results); },
      error: this.fail,
    });
  }

  pick(line: string) { this.picked.has(line) ? this.picked.delete(line) : this.picked.add(line); }

  trust() {
    const lines = [...this.picked];
    const changed = this.keys().filter(k => k.state === 'changed' && lines.includes(k.known_hosts!));
    if (changed.length && !confirm(`${changed.map(k => k.host).join(', ')} now present${changed.length === 1 ? 's' : ''} a different key than the one trusted. ` +
                                   'Trust the new one only if you know why it changed (a reinstall, say).')) return;
    this.start();
    this.api.labTrust(lines).subscribe({
      next: r => { this.done(r); this.picked.clear();
                   this.keys.update(l => l.map(k => lines.includes(k.known_hosts ?? '') ? { ...k, state: 'known' } : k)); },
      error: this.fail,
    });
  }
}

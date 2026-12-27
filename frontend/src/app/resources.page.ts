import { Component, OnInit, computed, inject, signal, viewChild } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { DatePipe } from '@angular/common';
import { AgentDef, Adoptable, Api, BlockedRequest, LabOverview, Resource, ResourceAction, ResourceKind, ResourceScope } from './api.service';
import { LabFieldsComponent, LabForm, labDirty, labEnv, newLabForm } from './lab-fields';
import { LabSetupComponent } from './lab-setup';
import { SettingSave } from './setting-rows';
import { leaveUnsaved, notSaved, savedAt } from './saving';

const SEALED = 'enc:v1:';
const KEPT = '(saved, encrypted)';

interface NewResource { kind: ResourceKind; scope: ResourceScope; description: string; network_access: boolean; agent_ids: string[];
                        name: string; lab: LabForm; }

/** Desktops, workbenches, package servers and lab tools: create them, give them to agents, run their containers. */
@Component({
  selector: 'hq-resources',
  imports: [FormsModule, RouterLink, DatePipe, LabFieldsComponent, LabSetupComponent, SettingSave],
  template: `
  <div class="split">
    <aside class="list">
      <div class="list-head"><h2>Resources</h2></div>
      @if (!docker()) {
        <p class="hint">Agent HQ has no Docker access, so it can register a resource's tool servers but not
          run its container. Start the <code>docker-proxy</code> service and set <code>AHQ_DOCKER_URL</code>
          (see docs/desktops-and-workbenches.md).</p>
      }
      @if (adoptable().length) {
        <div class="adopt">
          <p class="hint">Found in docker-compose.yml: <b>{{ adoptNames() }}</b>. Import them to give them to agents here.</p>
          <button (click)="adopt()">Import</button>
        </div>
      }
      @for (group of groups(); track group.kind) {
        <div class="group-head">
          <span class="side-label">{{ group.label }}</span>
          <span class="group-actions">
            @switch (group.kind) {
              @case ('desktop') {
                <button class="small-btn" (click)="startNew('desktop')" title="A desktop with Chromium, driven by its MCP servers">+ New</button>
              }
              @case ('workbench') {
                <button class="ghost small-btn" [class.active]="network()" (click)="openNetwork()"
                        title="What every workbench and package server may reach, and what was blocked">Network</button>
                <button class="small-btn" (click)="startNew('workbench')" title="Python, Go and Rust, files and shell">+ New</button>
              }
              @case ('package') {
                <a class="small-link" routerLink="/settings/tools" title="Install a package server from Tool servers → Catalog">Catalog</a>
              }
              @case ('lab') {
                <button class="ghost small-btn" [class.active]="labSetup()" (click)="openLabSetup()"
                        title="What every lab tools instance shares: inventory, CA, SSH key, host keys">Setup</button>
                <button class="small-btn" (click)="startNew('lab')" title="MCP tools for your lab's systems: the integrations you pick, read or write">+ New</button>
              }
            }
          </span>
        </div>
        @for (r of group.items; track r.id) {
          <button class="row" [class.active]="selected()?.id === r.id" (click)="select(r)">
            <span class="name">{{ r.name }} <span class="pill">{{ r.scope }}</span>
              <span class="pill" [class.done]="r.status === 'running'" [class.failed]="r.status === 'error' || r.status === 'missing'">{{ r.status }}</span>
              @if (!r.managed) { <span class="pill">compose</span> }</span>
            <span class="sub">{{ agentNames(r) || 'no agent yet' }}@if (r.description) { · {{ r.description }} }</span>
          </button>
        } @empty {
          <!-- Same bottom line as a row, so an empty section is divided from the next like the others. -->
          <div class="empty-group">
            @if (group.kind === 'lab') {
              <p class="hint">None yet. Create one with <b>+ New</b>, or the starter set: {{ starterNames() }}
                (read-only network, systems and monitoring, plus a write instance for fixes).</p>
              @if (starterNames()) { <button class="ghost small-btn starter" (click)="createStarters()" [disabled]="busy()">Create the starter set</button> }
            } @else {
              <p class="hint">{{ group.kind === 'package' ? 'Install one from Tool servers → Catalog.' : 'None yet.' }}</p>
            }
          </div>
        }
      }
    </aside>

    @if (network()) {
      <form class="editor" (ngSubmit)="saveDefaults()">
        <h2>Workbench network</h2>
        <p class="hint inline-hint">Workbenches and package servers reach the network only through the egress proxy. Each one may reach the
          hosts below, plus its own extra rules (on its page). Ticking <b>Internet and LAN access</b> on a workbench
          lets it reach everything. Changes apply within seconds, without a restart.</p>
        <label>Every workbench and package server may reach <small>one rule per line</small>
          <textarea name="defaults" rows="6" [(ngModel)]="defaultsText"></textarea></label>
        <p class="hint inline-hint">{{ RULES_HELP }}</p>
        @if (error()) { <p class="error">{{ error() }}</p> }
        <hq-setting-save class="save-row" [submit]="true" [changed]="defaultsText !== savedDefaults" [busy]="saving()" [blocked]="busy()"
          [note]="saved()" [error]="failed()" idle="" (cancel)="defaultsText = savedDefaults; failed.set('')" />
        <fieldset><legend>Blocked lately <button type="button" class="ghost small-btn" (click)="openNetwork()">Refresh</button></legend>
          @for (b of allBlocked(); track b.workbench + b.host + b.port) {
            <div class="blocked">
              <span><code>{{ b.host }}:{{ b.port }}</code> <span class="muted small">{{ b.workbench }} · {{ b.at * 1000 | date:'MMM d, h:mm a' }}</span></span>
              <span class="inline">
                @if (byName(b.workbench); as w) {
                  <button type="button" class="ghost" (click)="allow(w, b)">Allow for {{ w.name }}</button>
                }
                <button type="button" class="ghost" (click)="allowForAll(b)">Allow for all</button>
              </span>
            </div>
          } @empty { <p class="hint inline-hint">Nothing blocked lately.</p> }
        </fieldset>
      </form>
    } @else if (labSetup()) {
      <hq-lab-setup [overview]="labOverview()" (changed)="load()" />
    } @else if (creating(); as n) {
      <form class="editor" (ngSubmit)="create()">
        <h2>New {{ n.kind === 'lab' ? 'lab tools instance' : n.kind }}</h2>
        <p class="hint inline-hint">
          @if (n.kind === 'lab') { An MCP server for your lab's systems, with the integrations, access and credentials you
            give it. It reads the shared inventory from <a href="" (click)="$event.preventDefault(); openLabSetup()">Lab setup</a>.
            Only Agent HQ can call it; agents' desktops and workbenches can't reach it. }
          @else if (n.kind === 'desktop') { A webtop desktop with Chromium. Agents get its screen tools and its browser
            (Playwright) tools, plus <code>ask_user_to_take_over</code>. They need a vision model. }
          @else { Its own Python venv, Go and Rust, files and shell. Network: PyPI, crates.io and the Go module proxy only (through the egress proxy) unless you allow more. }
        </p>
        @if (n.kind === 'lab') {
          <label>Name <small>its tool server's name, and how it signs the changes it makes (e.g. lab-network)</small>
            <input name="labname" [(ngModel)]="n.name" required pattern="[a-z][a-z0-9-]{1,40}" autocomplete="off"></label>
        }
        <label>Description <small>optional{{ n.kind === 'lab' ? '' : ", e.g. what it's logged in to" }}</small><input name="desc" [(ngModel)]="n.description"></label>
        @if (n.kind === 'lab') { <hq-lab-fields [form]="n.lab" [catalog]="labCatalog()" prefix="new-" /> }
        <label>Scope
          <select name="scope" [(ngModel)]="n.scope" (ngModelChange)="n.agent_ids = n.agent_ids.slice(0, 1)">
            <option value="dedicated">Dedicated: one agent's own</option>
            <option value="shared">Shared: several agents{{ n.kind === 'desktop' ? ', one conversation at a time' : '' }}</option>
          </select></label>
        @if (n.kind === 'workbench') {
          <label class="check"><input type="checkbox" name="net" [(ngModel)]="n.network_access"> Internet and LAN access</label>
        }
        <fieldset><legend>Give it to</legend>
          @if (n.scope === 'dedicated') {
            <select name="owner" [ngModel]="n.agent_ids[0] ?? ''" (ngModelChange)="n.agent_ids = $event ? [$event] : []">
              <option value="">Nobody yet</option>
              @for (a of agents(); track a.id) { <option [value]="a.id">{{ a.name }}</option> }
            </select>
          } @else {
            @for (a of agents(); track a.id) {
              <label class="check"><input type="checkbox" [checked]="n.agent_ids.includes(a.id!)"
                (change)="toggle(n.agent_ids, a.id!)"> {{ a.name }}</label>
            }
          }
        </fieldset>
        @if (error()) { <p class="error">{{ error() }}</p> }
        <div class="actions">
          <button type="submit" [disabled]="busy() || (n.kind === 'lab' && (!n.name.trim() || !n.lab.integrations.length))">{{ busy() ? 'Creating…' : 'Create' }}</button>
          <button type="button" class="ghost" (click)="creating.set(null)">Cancel</button>
        </div>
      </form>
    } @else if (selected(); as r) {
      <form class="editor" (ngSubmit)="save(r)">
        <h2>{{ r.name }} <span class="pill">{{ r.kind === 'lab' ? 'lab tools' : r.kind }}</span>
          <span class="pill" [class.done]="r.status === 'running'" [class.failed]="r.status === 'error' || r.status === 'missing'">{{ r.status }}</span></h2>
        @if (r.error) { <p class="error">{{ r.error }}</p> }
        @if (error()) { <p class="error">{{ error() }}</p> }

        <label>Description<input name="desc" [(ngModel)]="edit.description"></label>
        @if (r.lab) {
          <p class="hint inline-hint">Lab tools {{ r.lab.access === 'write' ? '(read and write)' : '(read-only)' }}, reading the
            inventory from <a href="" (click)="$event.preventDefault(); openLabSetup()">Lab setup</a>.
            @if (r.managed) { Saving a change to its integrations, access or credentials restarts its container. }
            @else { docker compose runs it with its own settings until you <b>Take over</b> (below); changes here apply then. }</p>
          <hq-lab-fields [form]="labForm" [catalog]="labCatalog()" prefix="edit-" />
        }
        @if (r.package; as p) {
          <fieldset><legend>Package</legend>
            <p class="hint inline-hint">Runs <code>{{ p.command.join(' ') }}</code>
              @if (p.catalog_name) { (from the catalog: <code>{{ p.catalog_name }}</code>) }
              @if (p.repository) { · <a [href]="p.repository" target="_blank" rel="noopener">repository</a> }</p>
            <label>Environment <small>NAME=value, one per line; values are stored encrypted. Saving a change recreates the container.</small>
              <textarea name="penv" rows="3" [(ngModel)]="edit.env_text"></textarea></label>
            <label>Arguments <small>one per line</small>
              <textarea name="pargs" rows="2" [(ngModel)]="edit.args_text"></textarea></label>
            @for (i of p.inputs; track i.name) {
              <p class="hint inline-hint"><b>{{ i.name }}</b>{{ i.required ? ' (required)' : '' }}: {{ i.description || 'see the repository' }}</p>
            }
          </fieldset>
        }
        <label>Scope
          <select name="scope" [(ngModel)]="edit.scope" (ngModelChange)="edit.scope === 'dedicated' && (edit.agent_ids = edit.agent_ids.slice(0, 1))">
            <option value="dedicated">Dedicated: one agent's own</option>
            <option value="shared">Shared: several agents{{ r.kind === 'desktop' ? ', one conversation at a time' : '' }}</option>
          </select></label>
        <fieldset><legend>Agents</legend>
          @if (edit.scope === 'dedicated') {
            <select name="owner" [ngModel]="edit.agent_ids[0] ?? ''" (ngModelChange)="edit.agent_ids = $event ? [$event] : []">
              <option value="">Nobody</option>
              @for (a of agents(); track a.id) { <option [value]="a.id">{{ a.name }}</option> }
            </select>
          } @else {
            @for (a of agents(); track a.id) {
              <label class="check"><input type="checkbox" [checked]="edit.agent_ids.includes(a.id!)"
                (change)="toggle(edit.agent_ids, a.id!)"> {{ a.name }}</label>
            }
            @if (r.kind === 'desktop') {
              <p class="hint inline-hint">One conversation uses it at a time; others wait for it (up to 10 minutes by default).
                @if (r.in_use_by) { <b>In use by {{ r.in_use_by.agent }}.</b> } @else { Free right now. }</p>
            }
          }
          @if (r.kind === 'desktop') {
            <p class="hint inline-hint">Agents with this desktop need a vision model (Settings → Agents).</p>
          }
        </fieldset>

        @if (hasEgress(r)) {
          <fieldset><legend>Network</legend>
            <label class="check" title="Everything, not only what the rules allow">
              <input type="checkbox" name="net" [(ngModel)]="edit.network_access"> Internet and LAN access</label>
            @if (edit.network_access) {
              <p class="hint inline-hint">It reaches everything directly; the rules below don't apply.</p>
            } @else {
              <p class="hint inline-hint">Every {{ r.kind === 'package' ? 'package server' : 'workbench' }} may reach <code>{{ defaults().join(', ') || 'nothing' }}</code>
                (<a href="" (click)="$event.preventDefault(); openNetwork()">change</a>).</p>
              <label>This one may also reach <small>one rule per line</small>
                <textarea name="rules" rows="4" [(ngModel)]="edit.egress_text"
                  placeholder="gitea.home.arpa:3000&#10;*.github.com&#10;192.168.10.0/24:443"></textarea></label>
              <p class="hint inline-hint">{{ RULES_HELP }}</p>
            }
            @if (r.proxy_current === false) {
              <p class="error">Its container was made before it had its own rules, so it gets only the defaults.
                <b>Recreate</b> it (below) to apply them; its files are kept.</p>
            }
            <div class="blocked-head"><b>Blocked lately</b>
              <button type="button" class="ghost small-btn" (click)="loadBlocked(r)">Refresh</button></div>
            @for (b of blocked(); track b.host + b.port) {
              <div class="blocked">
                <span><code>{{ b.host }}:{{ b.port }}</code> <span class="muted small">{{ b.at * 1000 | date:'MMM d, h:mm a' }}</span></span>
                <button type="button" class="ghost" (click)="allow(r, b)" [disabled]="busy()">Allow</button>
              </div>
            } @empty { <p class="hint inline-hint">Nothing blocked lately.</p> }
          </fieldset>
        }

        <hq-setting-save class="save-row" [submit]="true" [changed]="dirty(r)" [busy]="saving()" [blocked]="busy()"
          [note]="saved()" [error]="failed()" idle="" (cancel)="revert(r); failed.set('')" />

        <fieldset><legend>Container</legend>
          @if (r.managed && r.token_current === false) {
            <p class="error">Its container was made before it checked who is calling, so other containers that can
              reach it could use its tools{{ r.kind === 'desktop' ? ' and its viewer' : '' }}. Agent HQ recreates it by itself once
              it's idle{{ r.kind === 'desktop' ? ' for a while and nobody has its viewer open (that closes its browser)' : '' }};
              its files are kept. <b>Recreate</b> (below) does it now.</p>
          }
          <p class="hint inline-hint">
            @if (r.managed) { Agent HQ runs <code>{{ r.container || 'no container yet' }}</code>. <b>Recreate</b> makes a new
              container from the current image (after <code>docker compose --profile images build</code>)@if (r.kind === 'lab') {;
              it keeps nothing of its own, so nothing is lost.} @else { and keeps its data.}
              @if (r.kind === 'package') { The first start downloads the package, which can take a minute before
                <b>Test connection</b> on Tool servers lists its tools. }}
            @else { docker compose runs <code>{{ r.container || r.name + ' (not found)' }}</code>. To manage it here, click
              <b>Take over</b>: Agent HQ replaces it with its own container on the same data. Then delete its block from
              docker-compose.yml before your next <code>docker compose up</code>. }
          </p>
          <div class="actions">
            @if (r.viewer_url) { <button type="button" class="ghost" (click)="openViewer(r.viewer_url)">Open viewer</button> }
            @if (r.status === 'running') {
              <button type="button" class="ghost" (click)="act(r, 'restart')" [disabled]="busy()">Restart</button>
              <button type="button" class="ghost" (click)="act(r, 'stop')" [disabled]="busy()">Stop</button>
            } @else if (r.container && r.status !== 'missing') {
              <button type="button" (click)="act(r, 'start')" [disabled]="busy()">Start</button>
            }
            @if (r.managed) {
              <button type="button" class="ghost" (click)="act(r, 'recreate')" [disabled]="busy()">Recreate</button>
            } @else {
              <button type="button" (click)="takeOver(r)" [disabled]="busy()">Take over</button>
            }
          </div>
        </fieldset>

        <fieldset><legend>Tool servers</legend>
          <ul class="servers">
            @for (t of r.servers; track t.id) {
              <li><code>{{ t.name }}</code><span class="muted small">{{ t.url }}</span></li>
            }
          </ul>
          <p class="hint inline-hint">Set their approvals and shown tools on <a routerLink="/settings/tools">Tool servers</a>.</p>
        </fieldset>

        <div class="actions">
          @if (!r.managed) {
            <button type="button" class="ghost" (click)="detach(r)">Detach</button>
          }
          <button type="button" class="danger" (click)="remove(r)">Delete</button>
        </div>
      </form>
    } @else {
      <div class="empty">Select a desktop, workbench, package server or lab tools instance, or create one. Each is a
        container of its own, dedicated to one agent or shared by several. Package servers come from Tool servers → Catalog.</div>
    }
  </div>`,
  styles: [`/* The list is as wide as its contents need (header buttons, pills), within limits. */
            .split { grid-template-columns: max-content minmax(0, 1fr); }
            .list { min-width: 300px; max-width: 460px; overflow-x: hidden; }
            /* Each section carries its own buttons, so the top row never runs out of room. */
            .group-head { display: flex; align-items: center; justify-content: space-between; gap: 8px;
                          padding: 10px 12px 2px 0; }
            .group-head .side-label { padding-top: 0; padding-bottom: 0; }
            .group-actions { display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
            .group-actions button { white-space: nowrap; }
            .small-link { font-size: 12px; white-space: nowrap; }
            .starter { margin: 0 18px 8px; }
            .empty-group { border-bottom: 1px solid var(--line); padding-bottom: 4px; }
            .save-row { margin-bottom: 12px; }
            .blocked { display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 4px 0; }
            .blocked .inline { display: flex; gap: 6px; }
            .blocked-head { display: flex; align-items: center; gap: 10px; margin: 12px 0 4px; }
            .small-btn { padding: 2px 8px; font-size: 12px; }
            button.active { border-color: var(--accent, #4a9eff); }
            .servers { list-style: none; margin: 4px 0 10px; padding: 0; display: flex; flex-direction: column; gap: 8px; }
            .servers li { display: flex; flex-direction: column; gap: 2px; }
            fieldset .inline-hint { margin-top: 8px; }
            .adopt { display: flex; gap: 8px; align-items: center; margin: 6px 0 10px; }
            .adopt .hint { margin: 0; flex: 1; }
`],
})
export class ResourcesPage implements OnInit {
  private api = inject(Api);
  list = signal<Resource[]>([]);
  adoptable = signal<Adoptable[]>([]);
  docker = signal(true);
  agents = signal<AgentDef[]>([]);
  selectedId = signal<string | null>(null);
  labOverview = signal<LabOverview | null>(null);
  labCatalog = computed(() => this.labOverview()?.integrations ?? []);
  starterNames = computed(() => (this.labOverview()?.starters ?? []).filter(s => !s.taken).map(s => s.name).join(', '));
  labSetup = signal(false);
  /** The selected lab tools instance's integrations, access and credentials, until Save. */
  labForm: LabForm = newLabForm();
  creating = signal<NewResource | null>(null);
  busy = signal(false);
  error = signal('');
  /** The form: nothing changes until Save. */
  edit: { description: string; scope: ResourceScope; network_access: boolean; agent_ids: string[]; egress_text: string;
          env_text: string; args_text: string } =
    { description: '', scope: 'dedicated', network_access: false, agent_ids: [], egress_text: '', env_text: '', args_text: '' };
  /** For the Save bar of the open form: being saved, when it was, and why it wasn't. */
  saving = signal(false);
  saved = signal('');
  failed = signal('');
  private setup = viewChild(LabSetupComponent);
  /** Ask before unsaved changes are lost: to the open resource, the network rules or Lab setup. */
  leave() {
    const r = this.selected();
    if (!leaveUnsaved(!!r && this.dirty(r), r?.name ?? '') || !leaveUnsaved(this.network() && this.defaultsText !== this.savedDefaults, 'the workbench network')
      || !(this.setup()?.leave() ?? true)) return false;
    this.saved.set(''); this.failed.set('');
    return true;
  }
  readonly RULES_HELP = 'A host (pypi.org: ports 80 and 443), *.domain (it and its subdomains), host:port '
    + '(or host:* for any port), an address (192.168.10.5) or a network (192.168.10.0/24:443; names that '
    + 'resolve into it count too).';
  network = signal(false);
  defaults = signal<string[]>([]);
  defaultsText = '';
  savedDefaults = '';
  allBlocked = signal<BlockedRequest[]>([]);
  blocked = signal<BlockedRequest[]>([]);

  selected = computed(() => this.list().find(r => r.id === this.selectedId()) ?? null);
  groups = computed(() => [
    { kind: 'desktop', label: 'Desktops', items: this.list().filter(r => r.kind === 'desktop') },
    { kind: 'workbench', label: 'Workbenches', items: this.list().filter(r => r.kind === 'workbench') },
    { kind: 'package', label: 'Package servers', items: this.list().filter(r => r.kind === 'package') },
    { kind: 'lab', label: 'Lab tools', items: this.list().filter(r => r.kind === 'lab') },
  ]);
  adoptNames = computed(() => this.adoptable().map(a => a.name).join(', '));

  ngOnInit() {
    this.load();
    this.loadLab();
    this.api.agents().subscribe(a => this.agents.set(a.filter(x => !x.is_subagent)));
  }

  load(then?: () => void) {
    this.api.resources().subscribe({
      next: l => { this.list.set(l.resources); this.adoptable.set(l.adoptable); this.docker.set(l.docker);
                   this.defaults.set(l.egress_defaults ?? []); then?.(); },
      error: e => this.error.set(e.error?.detail ?? 'Could not load resources'),
    });
  }

  loadLab() {
    this.api.labOverview().subscribe({ next: o => this.labOverview.set(o), error: () => {} });
  }

  openLabSetup() {
    if (!this.leave()) return;
    this.selectedId.set(null); this.creating.set(null); this.network.set(false); this.error.set('');
    this.labOverview.set(null);
    this.api.labOverview().subscribe({ next: o => { this.labOverview.set(o); this.labSetup.set(true); }, error: this.fail });
  }

  createStarters() {
    if (!confirm(`Create ${this.starterNames()}? They start with no credentials: fill those in on each one, and the inventory under Lab setup.`)) return;
    this.busy.set(true); this.error.set('');
    this.api.labStarter().subscribe({
      next: made => { this.busy.set(false); made.forEach(r => this.put(r)); this.loadLab(); if (made[0]) this.select(made[0]); },
      error: this.fail,
    });
  }

  private put(r: Resource) {
    this.list.update(l => l.some(x => x.id === r.id) ? l.map(x => x.id === r.id ? r : x) : [...l, r]);
  }

  select(r: Resource) {
    if (!this.leave()) return;
    this.creating.set(null); this.network.set(false); this.labSetup.set(false); this.error.set('');
    this.selectedId.set(r.id);
    this.revert(r);
    this.blocked.set([]);
    if (this.hasEgress(r)) this.loadBlocked(r);
  }

  private lines(text: string) { return text.split('\n').map(x => x.trim()).filter(Boolean); }
  private sameRules(a: string[], b: string[]) { return a.length === b.length && a.every((x, i) => x === b[i]); }

  loadBlocked(r: Resource) {
    this.api.blockedRequests(r.id).subscribe({ next: b => this.blocked.set(b), error: () => {} });
  }

  /** Allow a blocked request: stored at once, and kept in the form you're editing. */
  allow(r: Resource, b: BlockedRequest) {
    const rule = `${b.host}:${b.port}`;
    this.busy.set(true); this.error.set('');
    this.api.allowEgress(r.id, rule).subscribe({
      next: x => {
        this.busy.set(false); this.put(x);
        if (this.selectedId() === x.id && !this.lines(this.edit.egress_text).includes(rule)) {
          this.edit.egress_text = [...this.lines(this.edit.egress_text), rule].join('\n');
        }
        this.blocked.update(l => l.filter(y => !(y.host === b.host && y.port === b.port)));
        this.allBlocked.update(l => l.filter(y => !(y.workbench === b.workbench && y.host === b.host && y.port === b.port)));
      },
      error: this.fail,
    });
  }

  byName(name: string) { return this.list().find(r => r.name === name && this.hasEgress(r)) ?? null; }
  hasEgress(r: Resource) { return r.kind === 'workbench' || r.kind === 'package'; }

  private envText(env: Record<string, string>) {
    return Object.entries(env).map(([k, v]) => `${k}=${v.startsWith(SEALED) ? KEPT : v}`).join('\n');
  }
  private envFrom(text: string, r: Resource): Record<string, string> {
    const saved = r.package?.env ?? {};
    return Object.fromEntries(this.lines(text).map(l => {
      const i = l.indexOf('='); const k = (i < 0 ? l : l.slice(0, i)).trim(), v = i < 0 ? '' : l.slice(i + 1);
      return [k, v === KEPT ? (saved[k] ?? '') : v];
    }).filter(([k]) => k));
  }
  private packageDirty(r: Resource) {
    if (!r.package) return false;
    const env = this.envFrom(this.edit.env_text, r), saved = r.package.env;
    return !this.sameRules(this.lines(this.edit.args_text), r.package.args)
      || Object.keys(env).length !== Object.keys(saved).length || Object.entries(env).some(([k, v]) => saved[k] !== v);
  }

  openNetwork() {
    if (!this.leave()) return;
    this.selectedId.set(null); this.creating.set(null); this.labSetup.set(false); this.error.set('');
    this.network.set(true);
    this.api.egressNetwork().subscribe({
      next: n => { this.applyNetwork(n.defaults); this.allBlocked.set(n.blocked); }, error: this.fail,
    });
  }

  private applyNetwork(defaults: string[]) {
    this.defaults.set(defaults);
    this.defaultsText = this.savedDefaults = defaults.join('\n');
  }

  saveDefaults() {
    this.saving.set(true); this.saved.set(''); this.failed.set('');
    this.api.setEgressDefaults(this.lines(this.defaultsText)).subscribe({
      next: n => { this.saving.set(false); this.applyNetwork(n.defaults); this.allBlocked.set(n.blocked); this.saved.set(savedAt()); },
      error: e => { this.saving.set(false); this.failed.set(notSaved(e)); },
    });
  }

  allowForAll(b: BlockedRequest) {
    const rule = `${b.host}:${b.port}`;
    const rules = [...this.lines(this.savedDefaults), rule];
    this.api.setEgressDefaults(rules).subscribe({
      next: n => { this.applyNetwork(n.defaults);
                   this.allBlocked.set(n.blocked.filter(y => !(y.host === b.host && y.port === b.port))); },
      error: this.fail,
    });
  }

  revert(r: Resource) {
    this.edit = { description: r.description, scope: r.scope, network_access: r.network_access,
                  agent_ids: r.agents.map(a => a.id), egress_text: (r.egress_rules ?? []).join('\n'),
                  env_text: this.envText(r.package?.env ?? {}), args_text: (r.package?.args ?? []).join('\n') };
    this.labForm = newLabForm(r);
  }

  dirty(r: Resource) {
    const e = this.edit, ids = r.agents.map(a => a.id);
    return e.description !== r.description || e.scope !== r.scope || e.network_access !== r.network_access
      || e.agent_ids.length !== ids.length || e.agent_ids.some(i => !ids.includes(i))
      || (this.hasEgress(r) && !this.sameRules(this.lines(e.egress_text), r.egress_rules ?? []))
      || this.packageDirty(r) || this.labChanged(r);
  }

  labChanged(r: Resource) { return !!r.lab && labDirty(this.labForm, r, this.labCatalog()); }

  startNew(kind: ResourceKind) {
    if (!this.leave()) return;
    this.error.set(''); this.selectedId.set(null); this.network.set(false); this.labSetup.set(false);
    if (kind === 'lab' && !this.labOverview()) this.loadLab();
    this.creating.set({ kind, scope: kind === 'lab' ? 'shared' : 'dedicated', description: '', network_access: false,
                        agent_ids: [], name: '', lab: newLabForm() });
  }

  openViewer(url: string) { window.open(url, '_blank', 'noopener'); }

  agentNames(r: Resource) { return r.agents.map(a => a.name).join(', '); }
  toggle(list: string[], id: string) { const i = list.indexOf(id); i >= 0 ? list.splice(i, 1) : list.push(id); }

  private fail = (e: any) => { this.busy.set(false); this.error.set(e.error?.detail ?? 'That didn\'t work'); };

  create() {
    const n = this.creating()!;
    this.busy.set(true); this.error.set('');
    const req = n.kind === 'lab'
      ? this.api.createLab({ name: n.name.trim(), integrations: n.lab.integrations, access: n.lab.access,
                             env: labEnv(n.lab, this.labCatalog()), scope: n.scope, description: n.description,
                             agent_ids: n.agent_ids })
      : this.api.createResource({ kind: n.kind, scope: n.scope, description: n.description,
                                  network_access: n.network_access, agent_ids: n.agent_ids });
    req.subscribe({
      next: r => { this.busy.set(false); this.creating.set(null); this.put(r); this.select(r); },
      error: this.fail,
    });
  }

  /** Save the form. Going shared, the scope changes before more agents are added; going
   *  dedicated, the extra agents are taken off first. */
  save(r: Resource) {
    const e = { ...this.edit, agent_ids: [...this.edit.agent_ids] };
    const details = { description: e.description, scope: e.scope, network_access: e.network_access,
                      ...(this.hasEgress(r) ? { egress_rules: this.lines(e.egress_text) } : {}),
                      ...(this.packageDirty(r) ? { package_env: this.envFrom(e.env_text, r),
                                                   package_args: this.lines(e.args_text) } : {}) };
    const ids = r.agents.map(a => a.id);
    const agentsChanged = e.agent_ids.length !== ids.length || e.agent_ids.some(i => !ids.includes(i));
    const update = () => this.api.updateResource(r.id, details);
    const assign = () => this.api.assignResource(r.id, e.agent_ids);
    const [first, second] = e.scope === 'shared' ? [update, assign] : [assign, update];
    const steps = agentsChanged ? [first, second] : [update];
    if (this.labChanged(r)) {
      const f = this.labForm;
      steps.unshift(() => this.api.updateLab(r.id, { integrations: f.integrations, access: f.access,
                                                      env: labEnv(f, this.labCatalog()) }));
    }
    this.saving.set(true); this.busy.set(true); this.error.set(''); this.saved.set(''); this.failed.set('');
    const run = (i: number, last: Resource) => {
      if (i === steps.length) {
        this.saving.set(false); this.busy.set(false); this.put(last); this.revert(last); this.saved.set(savedAt());
        return;
      }
      steps[i]().subscribe({ next: x => run(i + 1, x), error: err => { this.saving.set(false); this.busy.set(false); this.failed.set(notSaved(err)); this.load(); } });
    };
    run(0, r);
  }

  act(r: Resource, action: ResourceAction) {
    this.busy.set(true); this.error.set('');
    this.api.resourceAction(r.id, action).subscribe({
      next: x => { this.busy.set(false); this.put(x); }, error: e => { this.fail(e); this.load(); },
    });
  }

  takeOver(r: Resource) {
    const lab = r.kind === 'lab';
    if (!confirm(`Take over ${r.name}? Its compose container is replaced by one Agent HQ runs` +
                 (lab ? ', with the settings shown here and a new token. ' : ', on the same data. ') +
                 `Afterwards, delete its block from ${lab ? 'your copy of deploy/lab/compose.example.yml' : 'docker-compose.yml'} ` +
                 'before your next `docker compose up`, or compose starts a second one.')) return;
    this.act(r, 'take-over');
  }

  adopt() {
    this.api.adoptResources().subscribe({ next: () => this.load(), error: this.fail });
  }

  detach(r: Resource) {
    if (!confirm(`Stop tracking ${r.name} here? Its tool servers stay as plain tool servers.`)) return;
    this.api.detachResource(r.id).subscribe({ next: () => { this.selectedId.set(null); this.load(); }, error: this.fail });
  }

  remove(r: Resource) {
    if (!confirm(`Delete ${r.name}? It is taken from ${r.agents.length ? this.agentNames(r) : 'no agents'} and its tool servers go too.` +
                 (r.managed ? ' Its container is removed.' : ' docker compose keeps running its container.'))) return;
    const data = r.managed && r.kind !== 'lab' && confirm(`Also delete ${r.name}'s data (its files, browser profile and logins)? ` +
                                      'Cancel keeps it for a new ' + r.kind + ' with the same name.');
    this.api.deleteResource(r.id, data).subscribe({ next: () => { this.selectedId.set(null); this.load(); }, error: this.fail });
  }
}

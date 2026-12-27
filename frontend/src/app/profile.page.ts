import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { Api, Profile, ProfileProposal } from './api.service';
import { ProfileProposalCard } from './profile-proposal-card';
import { FormSave, Saving, leaveUnsaved } from './saving';
import { Workspace } from './workspace';

const STARTER = `## Who I am
- Name:
- What I do:

## How I like things done
- 

## My environment
- `;

/** Settings → Profile: what every agent always knows about you. */
@Component({
  selector: 'hq-profile',
  imports: [FormsModule, DatePipe, RouterLink, ProfileProposalCard, FormSave],
  template: `
  <div class="memory-layout">
    <section class="mem-main profile-main">
      <div class="mem-toolbar">
        <h2 class="grow">Your profile</h2>
        <span class="muted small" [class.over]="words() > (p()?.max_words ?? 600)">{{ words() }} / {{ p()?.max_words }} words</span>
        @if (p()?.updated_at) { <span class="muted small">· saved {{ p()!.updated_at | date:'MMM d, h:mm a' }}</span> }
      </div>
      <p class="hint inline-hint">Goes into every agent's instructions, every time: who you are, how you like things done,
        your environment. Keep it short; anything past the word limit is cut. Details only some tasks need belong in
        memory instead. Markdown is fine.</p>
      @if (p(); as c) {
        <textarea class="mono profile-text" [(ngModel)]="text" (ngModelChange)="live.set($event)"
          [placeholder]="starter"></textarea>
        <hq-form-save [of]="saving" [changed]="saving.changed()" (save)="save()" (cancel)="setText(saving.original().text)">
          @if (!text.trim()) { <button type="button" class="ghost" (click)="setText(starter)">Start from a template</button> }
        </hq-form-save>
      }
    </section>

    <aside class="mem-side">
      @if (p(); as c) {
        <h2>Settings</h2>
        <label class="check"><input type="checkbox" [(ngModel)]="c.enabled"> Give agents my profile</label>
        <p class="hint inline-hint">Each agent can opt out under Settings → Agents → Learning.</p>
        <label>Word limit <small>what goes into instructions is cut here</small>
          <input type="number" min="50" max="5000" [(ngModel)]="c.max_words"></label>
        <label class="check"><input type="checkbox" [(ngModel)]="c.suggestions">
          Agents may suggest additions</label>
        <p class="hint inline-hint">When a reflection (Settings → Learning) finds a standing preference, such as
          “from now on…”, the agent suggests a line. Nothing is added until you approve it.</p>
        <hq-form-save [of]="savingSettings" [changed]="savingSettings.changed()" [flat]="true" (save)="saveSettings()" (cancel)="cancelSettings()" />
      }
      <h3>Suggestions waiting @if (pending().length) { ({{ pending().length }}) }</h3>
      @for (s of pending(); track s.id) {
        <hq-profile-proposal-card [proposalId]="s.id" (decided)="reload()" />
      } @empty { <p class="hint">None right now. <a routerLink="/requests/profile">History in Requests</a></p> }
    </aside>
  </div>`,
})
export class ProfilePage implements OnInit {
  private api = inject(Api);
  private ws = inject(Workspace);
  p = signal<Profile | null>(null);
  all = signal<ProfileProposal[]>([]);
  pending = computed(() => this.all().filter(x => x.status === 'pending'));
  saving = new Saving<{ text: string }>(() => ({ text: this.text }));
  savingSettings = new Saving<Pick<Profile, 'enabled' | 'max_words' | 'suggestions'>>(() => {
    const p = this.p();
    return p && { enabled: p.enabled, max_words: p.max_words, suggestions: p.suggestions };
  });
  leave() { return leaveUnsaved(this.saving.changed(), 'your profile') && leaveUnsaved(this.savingSettings.changed(), 'the profile settings'); }
  text = '';
  starter = STARTER;
  live = signal('');
  words = computed(() => (this.live().trim() ? this.live().trim().split(/\s+/).length : 0));

  ngOnInit() {
    this.reload();
  }

  reload() {
    this.api.profileProposals('pending').subscribe(x => this.all.set(x));
    // An approved suggestion changes the text: pick it up unless you're mid-edit.
    this.api.profile().subscribe(p => {
      if (!this.savingSettings.changed()) { this.p.set(p); this.savingSettings.rebase(); }
      if (!this.saving.changed()) { this.setText(p.text); this.saving.rebase(); }
    });
    this.ws.refreshPending();
  }

  setText(t: string) { this.text = t; this.live.set(t); }

  save() {
    this.saving.run(this.api.saveProfile({ text: this.text }), p => {
      this.p.update(x => ({ ...p, enabled: x!.enabled, max_words: x!.max_words, suggestions: x!.suggestions }));  // those have their own Save
      this.setText(p.text);
      return 'Agents use it from their next message.';
    });
  }

  saveSettings() {
    const c = this.p()!;
    this.savingSettings.run(this.api.saveProfile({ enabled: c.enabled, max_words: c.max_words, suggestions: c.suggestions }), p => this.p.set(p));
  }

  cancelSettings() { const was = this.savingSettings.original(); this.p.update(x => x && { ...x, ...was }); }
}

import { Component, inject, input, output, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Api } from './api.service';

/** Write to an agent working on a delegated task, a sub-agent or a goal team's action: it picks
 *  the message up at its next action, or right away with Send now (backend app/steering.py). */
@Component({
  selector: 'hq-steer-box',
  imports: [FormsModule],
  template: `
    <form class="steer-box" (ngSubmit)="send(false)">
      <input name="steer" [(ngModel)]="text" [placeholder]="'Steer ' + agent() + '…'" [attr.aria-label]="'Message to ' + agent()"
             autocomplete="off" (keydown.control.enter)="$event.preventDefault(); send(true)"
             (keydown.meta.enter)="$event.preventDefault(); send(true)">
      <button type="submit" class="mini" [disabled]="!text.trim() || sending()"
              [title]="agent() + ' reads it at its next action'">Send</button>
      <button type="button" class="mini ghost" [disabled]="!text.trim() || sending()" (click)="send(true)"
              title="Interrupt what it's doing to read this now (Ctrl+Enter)">Send now</button>
    </form>
    @if (note(); as n) { <div class="steer-result" role="status" [class.err]="failed()">{{ n }}</div> }
  `,
})
export class SteerBox {
  private api = inject(Api);
  jobId = input.required<string>();
  agent = input.required<string>();
  /** Say here that it was sent: for places that don't show the message itself. */
  confirm = input(false);
  sent = output<void>();
  text = '';
  sending = signal(false);
  failed = signal(false);
  note = signal('');

  send(now: boolean) {
    const text = this.text.trim();
    if (!text || this.sending()) return;
    this.sending.set(true);
    this.note.set('');
    this.api.steerJob(this.jobId(), text, now).subscribe({
      next: () => {
        this.sending.set(false);
        this.failed.set(false);
        this.text = '';
        if (this.confirm()) this.note.set(now ? `Interrupting ${this.agent()}…` : `Sent. ${this.agent()} reads it at its next action.`);
        this.sent.emit();
      },
      error: e => {  // what you wrote stays in the box
        this.sending.set(false);
        this.failed.set(true);
        this.note.set(typeof e.error?.detail === 'string' ? e.error.detail : 'Could not send');
      },
    });
  }
}

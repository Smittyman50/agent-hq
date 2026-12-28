import { Component, computed, inject, input } from '@angular/core';
import { DecimalPipe } from '@angular/common';
import { Conversation } from './conversation';
import { Icon } from './icon';
import { Voice } from './voice';

/** Voice mode in a chat: what's going on, mute and end. The chat stays in view above it. */
@Component({
  selector: 'hq-voice-bar',
  imports: [Icon, DecimalPipe],
  template: `
    <div class="voice-bar" [attr.data-state]="look()">
      <button type="button" class="orb" [style.--level]="talk.level()" (click)="talk.next()" [disabled]="look() !== 'speaking'"
              [attr.aria-label]="look() === 'speaking' ? stopLabel() : words()" [title]="look() === 'speaking' ? stopLabel() : ''">
        <hq-icon [name]="look() === 'speaking' ? 'square' : talk.muted() ? 'mic-off' : 'mic'" [size]="20" /></button>
      <div class="voice-words">
        <strong role="status">{{ words() }}</strong>
        @if (talk.error(); as e) { <span class="upload-note err">{{ e }}</span> }
        @else if (talk.times(); as t) {
          <span class="muted" title="From when you stopped talking to the first sound of the last answer">
            Last answer after {{ t.total | number:'1.1-1' }} s: listening {{ t.listen | number:'1.1-1' }}, thinking {{ t.think | number:'1.1-1' }}, speaking {{ t.speak | number:'1.1-1' }}</span>
        } @else { <span class="muted">Pause when you're done. Talk over it to interrupt.</span> }
      </div>
      <button type="button" class="ghost" [class.on]="talk.muted()" [attr.aria-pressed]="talk.muted()" (click)="talk.mute(!talk.muted())">
        {{ talk.muted() ? 'Unmute' : 'Mute' }}</button>
      <button type="button" class="danger" (click)="talk.stop()">End</button>
    </div>`,
})
export class VoiceBar {
  talk = inject(Conversation);
  voice = inject(Voice);
  /** Who's at work ("Duke is", "Duke and Scarlett are"), and who is talking. */
  working = input('');
  speaker = input('');
  busy = input(false);
  look = computed(() => {
    const s = this.talk.state();
    return s === 'listening' && this.busy() ? 'thinking' : s;
  });
  stopLabel = computed(() => this.voice.waiting() ? 'Skip to the next one' : 'Stop talking');
  words = computed(() => ({
    muted: 'Muted', hearing: 'Listening…', writing: 'Writing down what you said…', listening: 'Go ahead, I\'m listening',
    thinking: `${this.working() || 'The agent is'} thinking…`, speaking: `${this.speaker() || 'The agent'} is talking`,
  })[this.look()]);
}

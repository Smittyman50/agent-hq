// The microphone's sound, passed to the page in pieces of about 20 ms (src/app/conversation.ts).
// It runs in the browser's audio thread, which loads it from a file of its own.
class Mic extends AudioWorkletProcessor {
  constructor() {
    super();
    this.size = Math.round(sampleRate / 50);
    this.piece = new Float32Array(this.size);
    this.at = 0;
  }
  process(inputs) {
    const sound = inputs[0] && inputs[0][0];
    if (sound) {
      for (let i = 0; i < sound.length; i++) {
        this.piece[this.at++] = sound[i];
        if (this.at === this.size) {
          this.port.postMessage(this.piece, [this.piece.buffer]);
          this.piece = new Float32Array(this.size);
          this.at = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor('mic', Mic);

/* Resamples the microphone to 16 kHz mono and posts 80 ms frames of s16le PCM (what ears.py takes),
   with each frame's RMS level for the meter. The input is low-passed before it gets here. */
class MicTap extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / 16000; // input samples per output sample
    this.pos = 0;                   // fractional read position; -1..0 means between `prev` and this block
    this.prev = 0;
    this.out = new Int16Array(1280);
    this.n = 0;
    this.sq = 0;
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    const len = ch.length;
    let pos = this.pos;
    while (pos < len - 1) {
      const i = Math.floor(pos), f = pos - i;
      const a = i < 0 ? this.prev : ch[i];
      const v = Math.max(-1, Math.min(1, a + (ch[i + 1] - a) * f));
      this.out[this.n++] = v * 32767;
      this.sq += v * v;
      if (this.n === this.out.length) {
        const frame = this.out;
        this.port.postMessage({ pcm: frame.buffer, rms: Math.sqrt(this.sq / frame.length) }, [frame.buffer]);
        this.out = new Int16Array(1280);
        this.n = 0;
        this.sq = 0;
      }
      pos += this.step;
    }
    this.pos = pos - len;
    this.prev = ch[len - 1];
    return true;
  }
}

registerProcessor("mic-tap", MicTap);

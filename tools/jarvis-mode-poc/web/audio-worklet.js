// Audio worklets for the call page.
// mic-capture: microphone (context rate) -> PCM16 mono frames at targetRate, posted as ArrayBuffers.
// pcm-player: PCM16 mono at sourceRate (ArrayBuffers) -> speakers, with a small jitter buffer and instant flush.

class MicCapture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const o = options.processorOptions || {};
    this.targetRate = o.targetRate || 16000;
    this.step = sampleRate / this.targetRate;
    this.frame = Math.round(this.targetRate * (o.frameMs || 40) / 1000);
    this.buf = new Int16Array(this.frame);
    this.n = 0;
    this.pos = 0;   // read position relative to the current block (may be in [-1, 0))
    this.last = 0;  // last sample of the previous block
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input.length || !input[0].length) return true;
    const x = input[0];
    let p = this.pos;
    while (p < x.length - 1) {
      const i = Math.floor(p);
      const a = i < 0 ? this.last : x[i];
      const b = x[i + 1];
      let v = a + (b - a) * (p - i);
      v = v > 1 ? 1 : v < -1 ? -1 : v;
      this.buf[this.n++] = v < 0 ? v * 0x8000 : v * 0x7fff;
      if (this.n === this.frame) {
        this.port.postMessage(this.buf.buffer, [this.buf.buffer]);
        this.buf = new Int16Array(this.frame);
        this.n = 0;
      }
      p += this.step;
    }
    this.pos = p - x.length;
    this.last = x[x.length - 1];
    return true;
  }
}

class PcmPlayer extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const o = options.processorOptions || {};
    this.step = (o.sourceRate || 24000) / sampleRate;
    this.prebuffer = Math.round((o.sourceRate || 24000) * (o.prebufferMs || 90) / 1000);
    this.chunks = [];
    this.buffered = 0;   // samples queued (source rate)
    this.pos = 0;        // fractional read position in chunks[0]
    this.started = false;
    this.waitingSince = 0;
    this.playing = false;
    this.emptyBlocks = 0;
    this.port.onmessage = (e) => {
      if (e.data === 'clear') { // barge-in: drop everything not yet played
        this.chunks = [];
        this.buffered = 0;
        this.pos = 0;
        this.started = false;
        return;
      }
      const i16 = new Int16Array(e.data);
      const f = new Float32Array(i16.length);
      for (let i = 0; i < i16.length; i++) f[i] = i16[i] / 32768;
      if (!this.chunks.length) this.waitingSince = currentTime;
      this.chunks.push(f);
      this.buffered += f.length;
    };
  }

  sampleAt(k) {
    // sample k positions after floor(pos), across chunk boundaries
    let c = 0;
    let idx = Math.floor(this.pos) + k;
    while (c < this.chunks.length && idx >= this.chunks[c].length) {
      idx -= this.chunks[c].length;
      c++;
    }
    return c < this.chunks.length ? this.chunks[c][idx] : null;
  }

  process(inputs, outputs) {
    const out = outputs[0][0];
    if (!this.started && this.chunks.length &&
        (this.buffered >= this.prebuffer || currentTime - this.waitingSince > 0.15)) {
      this.started = true;
    }
    for (let i = 0; i < out.length; i++) {
      const a = this.started ? this.sampleAt(0) : null;
      if (a === null) {
        out[i] = 0;
        continue;
      }
      const b = this.sampleAt(1);
      const frac = this.pos - Math.floor(this.pos);
      out[i] = b === null ? a : a + (b - a) * frac;
      this.pos += this.step;
      while (this.chunks.length && this.pos >= this.chunks[0].length) {
        this.pos -= this.chunks[0].length;
        this.buffered -= this.chunks[0].length;
        this.chunks.shift();
      }
    }
    if (!this.chunks.length) {
      this.started = false;
      this.buffered = 0;
    }
    for (let ch = 1; ch < outputs[0].length; ch++) outputs[0][ch].set(out);
    // report playing/idle, with a short hangover so gaps between chunks don't flap
    if (this.chunks.length) {
      this.emptyBlocks = 0;
      if (!this.playing && this.started) {
        this.playing = true;
        this.port.postMessage({ playing: true });
      }
    } else if (this.playing && ++this.emptyBlocks > 25) {
      this.playing = false;
      this.port.postMessage({ playing: false });
    }
    return true;
  }
}

registerProcessor('mic-capture', MicCapture);
registerProcessor('pcm-player', PcmPlayer);

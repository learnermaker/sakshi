// Turns the microphone into 100 ms blocks of 16-bit PCM (the context runs at 16 kHz).
class PcmChunks extends AudioWorkletProcessor {
  constructor() {
    super();
    this.block = new Int16Array(1600);
    this.used = 0;
  }
  process(inputs) {
    for (const sample of inputs[0][0] || []) {
      this.block[this.used++] = Math.max(-1, Math.min(1, sample)) * 0x7fff;
      if (this.used === this.block.length) {
        this.port.postMessage(this.block.slice().buffer);
        this.used = 0;
      }
    }
    return true;
  }
}
registerProcessor("pcm-chunks", PcmChunks);

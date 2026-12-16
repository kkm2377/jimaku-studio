// 팝업에서 요청한 7초만 측정합니다. 원본 샘플은 저장하지 않습니다.
class JimakuSyncMeter extends AudioWorkletProcessor {
  constructor() {
    super();
    this.block = Math.round(sampleRate / 50);
    this.count = 0;
    this.power = 0;
    this.levels = [];
  }

  process(inputs) {
    const samples = inputs[0]?.[0];
    if (!samples) return true;
    for (let i = 0; i < samples.length; i++) {
      this.power += samples[i] * samples[i];
      if (++this.count < this.block) continue;
      this.levels.push(Math.round(10 * Math.log10(Math.max(this.power / this.block, 1e-8))));
      this.count = 0;
      this.power = 0;
      if (this.levels.length === 350) {
        this.port.postMessage(this.levels);
        return false;
      }
    }
    return true;
  }
}

registerProcessor("jimaku-sync-meter", JimakuSyncMeter);

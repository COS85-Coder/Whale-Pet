"""voice_rec.py — 从麦克风录一段话（按空格说话那种用法）。

用法：
  python voice_rec.py <out.wav> [maxSeconds] [deviceNameKeyword]

策略：录到 maxSeconds 为止；中途检测到「连续 1.2 秒没声音」就提前收工。
输出：16kHz 单声道 PCM16 WAV（ASR 需要的格式）。
"""
import sys, time, wave, os
import numpy as np
import soundcard as sc

def pick_mic(keyword: str):
    mics = sc.all_microphones(include_loopback=False)
    if not mics:
        raise SystemExit("没有找到麦克风")
    if keyword:
        for m in mics:
            if keyword.lower() in m.name.lower():
                return m
    try:
        return sc.default_microphone()
    except Exception:
        return mics[0]

def main():
    out = sys.argv[1]
    max_s = float(sys.argv[2]) if len(sys.argv) > 2 else 8.0
    kw = sys.argv[3] if len(sys.argv) > 3 else ""
    rate = 16000
    block = 0.05  # 50ms
    mic = pick_mic(kw)

    frames = []
    silence_run = 0.0
    spoke = False
    started = time.time()
    with mic.recorder(samplerate=rate, channels=1, blocksize=int(rate * block)) as rec:
        while True:
            chunk = rec.record(numframes=int(rate * block))
            if chunk.ndim > 1:
                chunk = chunk[:, 0]
            mono = chunk.astype(np.float32)
            frames.append(mono)
            rms = float(np.sqrt(np.mean(mono ** 2)) + 1e-9)
            if rms > 0.006:
                spoke = True
                silence_run = 0.0
            elif spoke:
                silence_run += block
            elapsed = time.time() - started
            if spoke and silence_run >= 1.2:
                break
            if elapsed >= max_s:
                break

    audio = np.concatenate(frames) if frames else np.zeros(1, dtype=np.float32)
    peak = float(np.abs(audio).max()) if len(audio) else 0.0
    pcm = np.clip(audio, -1.0, 1.0)
    pcm16 = (pcm * 32767.0).astype(np.int16)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16.tobytes())
    print("OK %.2fs peak=%.4f spoke=%s device=%s" % (len(audio) / rate, peak, spoke, mic.name))

if __name__ == "__main__":
    main()

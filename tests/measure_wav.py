"""
Mede o sistema com uma gravação, em tempo real, SEM enviar nada ao ProPresenter.
Usa a chave do .env (pode ter custo).

    python tests/measure_wav.py pregacao.wav [segundos]

O WAV precisa ser PCM de 16 bits.
"""
import asyncio
import os
import sys
import time
import wave

WAV = os.path.abspath(sys.argv[1])
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else None
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main
from audio_input import MicCapture


class WavStream:
    """Imita o microfone: entrega o áudio no ritmo real e depois silêncio."""

    def __init__(self, path):
        self.wav = wave.open(path)
        if self.wav.getsampwidth() != 2:
            raise SystemExit("O WAV precisa ser PCM de 16 bits")
        self.rate, self.channels = self.wav.getframerate(), self.wav.getnchannels()
        self.seconds = min(self.wav.getnframes() / self.rate, SECONDS or float('inf'))
        self.begin, self.read_frames = None, 0

    def read(self, frames, exception_on_overflow=False):
        self.begin = self.begin or time.monotonic()
        data = b'' if self.read_frames / self.rate > self.seconds else self.wav.readframes(frames)
        self.read_frames += frames
        time.sleep(max(0, self.begin + self.read_frames / self.rate - time.monotonic()))
        return data.ljust(frames * self.channels * 2, b'\0')


async def run():
    stream = WavStream(WAV)
    mic = MicCapture(stream, stream.rate, stream.channels, stream.rate // 10)
    if main.AI_ENGINE == "gemini":
        system = main.GeminiCaptionSystem(mic, main.create_client(main.GEMINI_API_KEY))
    else:
        main.find_credentials()
        system = main.CaptionSystem(mic, main.speech.SpeechAsyncClient(),
                                    main.translate.TranslationServiceAsyncClient())
    loud = [time.monotonic()]
    put = mic._put

    def watch_level(data, level):
        if level > main.SILENCE_THRESHOLD:
            loud[0] = time.monotonic()
        put(data, level)
    mic._put = watch_level

    def screen(text):
        if text:
            print(f"[TELA SIMULADA] {time.monotonic() - stream.begin:.1f}s, "
                  f"{time.monotonic() - loud[0]:.1f}s após a última fala: {text!r}")
        return True
    main.send_text_to_presenter = screen

    async def finish():
        await asyncio.sleep(stream.seconds + 6)
        system.stop.set()
    asyncio.create_task(finish())
    await system.run()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    asyncio.run(run())

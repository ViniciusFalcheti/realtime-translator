"""Captura do microfone em thread própria, para nada do resto do sistema fazê-lo perder áudio."""
import asyncio
import threading

import numpy as np

TARGET_RATE = 16000


class Resampler:
    """
    Converte para 16 kHz mono mantendo o estado entre blocos. O filtro remove o
    que está acima de 8 kHz, que de outra forma viraria ruído na faixa da voz.
    """

    def __init__(self, rate, channels, pick=0):
        """`pick`: usa só esse canal (1, 2...); 0 mistura todos."""
        self.channels = channels
        self.pick = pick
        self.step = rate / TARGET_RATE
        self.position = 0.0
        self.tail = np.zeros(0)
        self.kernel = None
        if rate > TARGET_RATE:
            taps = 101
            n = np.arange(taps) - (taps - 1) / 2
            cutoff = 0.45 * TARGET_RATE / rate
            kernel = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(taps)
            self.kernel = kernel / kernel.sum()
            self.history = np.zeros(taps - 1)

    def process(self, data):
        samples = np.frombuffer(data, dtype=np.int16).astype(np.float64)
        if self.channels > 1:
            samples = samples[:len(samples) // self.channels * self.channels]
            samples = samples.reshape(-1, self.channels)
            samples = samples[:, self.pick - 1] if self.pick else samples.mean(axis=1)
        if self.kernel is not None:
            padded = np.concatenate([self.history, samples])
            self.history = padded[len(padded) - len(self.history):]
            samples = np.convolve(padded, self.kernel, mode='valid')
        if self.step != 1:
            samples = np.concatenate([self.tail, samples])
            positions = np.arange(self.position, len(samples) - 1, self.step)
            output = np.interp(positions, np.arange(len(samples)), samples)
            following = positions[-1] + self.step if len(positions) else self.position
            keep = min(int(following), len(samples))
            self.tail = samples[keep:]
            self.position = following - keep
            samples = output
        return np.clip(np.round(samples), -32768, 32767).astype(np.int16)


def list_inputs(audio):
    """[(índice, nome)] das entradas de áudio do Windows."""
    api = audio.get_host_api_info_by_index(0)
    devices = [audio.get_device_info_by_host_api_device_index(0, i) for i in range(api['deviceCount'])]
    return [(d['index'], d['name']) for d in devices if d['maxInputChannels'] > 0]


def find_input(audio, name, index=None):
    """O índice muda quando se conecta outro aparelho; o nome, não."""
    matches = [i for i, n in list_inputs(audio) if n == name]
    if not matches:
        raise RuntimeError(f"Entrada de áudio '{name}' não encontrada")
    return index if index in matches else matches[0]


def rms(samples):
    if len(samples) == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)) / 32768.0)


class MicCapture:
    """Lê o microfone sem parar e entrega (bytes, rms) em uma fila assíncrona."""

    def __init__(self, stream, rate, channels, chunk, max_seconds=15, pick=0):
        self.stream = stream
        self.chunk = chunk
        self.resampler = Resampler(rate, channels, pick)
        self.level = 0.0
        self.max_chunks = max(1, int(max_seconds * rate / chunk))
        self.queue = asyncio.Queue()
        self.enabled = True
        self.dropped = 0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def clear(self):
        while not self.queue.empty():
            self.queue.get_nowait()

    def _run(self):
        failing = False
        while not self._stop.is_set():
            try:
                samples = self.resampler.process(
                    self.stream.read(self.chunk, exception_on_overflow=False))
                failing = False
            except Exception as e:
                if not failing:
                    print(f"\n[ERRO ÁUDIO] {type(e).__name__}: {e}")
                failing = True
                self._stop.wait(0.5)
                continue
            if len(samples):
                try:
                    self._loop.call_soon_threadsafe(self._put, samples.tobytes(), rms(samples))
                except RuntimeError:  # loop já encerrado
                    return

    def _put(self, data, level):
        self.level = level
        if not self.enabled:
            return
        # Sem conexão por muito tempo: descarta o áudio mais antigo
        if self.queue.qsize() >= self.max_chunks:
            self.queue.get_nowait()
            self.dropped += 1
        self.queue.put_nowait((data, level))

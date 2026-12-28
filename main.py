import asyncio
import os
import sys
import threading
import time

import pyaudio
from dotenv import load_dotenv

# No executável do PyInstaller (--onefile), .env e credenciais ficam ao lado do .exe
if getattr(sys, 'frozen', False):
    application_path = os.path.dirname(sys.executable)
else:
    application_path = os.path.dirname(os.path.abspath(__file__))
os.chdir(application_path)
load_dotenv()

from google.cloud import speech_v1p1beta1 as speech
from google.cloud import translate
from google.genai import types as genai_types

from audio_input import TARGET_RATE, MicCapture, Resampler, find_input, rms
from captions import (BOOKS, PhraseCommitter, PhraseJoiner, paginate, postprocess_biblical_references,
                      preprocess_biblical_references, reading_time)
from gemini_engine import (GeminiTranslator, SpeechGate, LeftoverFilter, create_client,
                           live_config)
from presenter_api import send_text_to_presenter

ENV_PATH = os.path.join(application_path, ".env")


def load_settings():
    """Lê as configurações do ambiente. A janela chama de novo depois de salvar."""
    global CHANNELS, RATE, CHUNK, INPUT_CHANNEL, INPUT_DEVICE_NAME, INPUT_DEVICE_INDEX
    global SILENCE_THRESHOLD, PAUSE_DETECTION_TIME, MAX_WORDS_BEFORE_COMMIT, OPERATION_MODE
    global STT_MODEL, GCP_PROJECT_ID, SEND_TO_PRESENTER, CLEAR_AFTER
    global GEMINI_API_KEY, AI_ENGINE, GEMINI_STT_MODEL, GEMINI_TRANSLATE_MODEL, GEMINI_BACKUP_MODEL

    # Qual canal usar de uma entrada estéreo, como as do Dante: 1, 2 ou 0 para misturar
    INPUT_CHANNEL = int(os.getenv("INPUT_CHANNEL") or 0)
    CHANNELS = max(int(os.getenv("CHANNELS") or 1), INPUT_CHANNEL, 2 if INPUT_CHANNEL else 1)
    RATE = int(os.getenv("RATE") or 16000)
    CHUNK = int(os.getenv("CHUNK") or 1600)
    # O nome vale mais que o índice, que muda quando se conecta outro aparelho
    INPUT_DEVICE_NAME = os.getenv("INPUT_DEVICE_NAME") or ""
    index = os.getenv("INPUT_DEVICE_INDEX") or ""
    INPUT_DEVICE_INDEX = int(index) if index.isdigit() else None
    SILENCE_THRESHOLD = float(os.getenv("SILENCE_THRESHOLD") or 0.015)
    PAUSE_DETECTION_TIME = float(os.getenv("PAUSE_DETECTION_TIME") or 1.0)
    MAX_WORDS_BEFORE_COMMIT = int(os.getenv("MAX_WORDS_BEFORE_COMMIT") or 15)
    OPERATION_MODE = (os.getenv("OPERATION_MODE") or "interpreter").lower()
    STT_MODEL = os.getenv("STT_MODEL") or "latest_long"
    GCP_PROJECT_ID = os.getenv("GCP_PROJECT_ID")
    SEND_TO_PRESENTER = (os.getenv("SEND_TO_PRESENTER") or "1") != "0"
    # Segundos sem fala nem legenda nova para limpar a tela; 0 = nunca
    CLEAR_AFTER = float(os.getenv("CLEAR_AFTER") or 8)
    GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
    # "gemini" ou "google"; sem definir, usa o Gemini se houver chave
    AI_ENGINE = (os.getenv("AI_ENGINE") or ("gemini" if GEMINI_API_KEY else "google")).lower()
    GEMINI_STT_MODEL = os.getenv("GEMINI_STT_MODEL") or "gemini-transcribe-live-1"
    GEMINI_TRANSLATE_MODEL = os.getenv("GEMINI_TRANSLATE_MODEL") or "gemini-3.1-flash-lite"
    GEMINI_BACKUP_MODEL = os.getenv("GEMINI_BACKUP_MODEL") or "gemini-3.5-flash-lite"


load_settings()

# O Google encerra cada conexão em ~5 min (o Gemini, em 10). Trocamos antes, de
# preferência em uma pausa.
ROTATE_AFTER = 240
ROTATE_LIMIT = 285
DRAIN_TIMEOUT = 5
NO_RESPONSE_TIMEOUT = 20
MAX_BACKOFF = 5

SPEECH_PHRASES = list(BOOKS) + [
    "Jesus", "Christ", "God", "Lord", "Holy Spirit", "Bible", "Gospel", "Faith", "Prayer",
    "Amen", "Hallelujah", "Song of Solomon", "chapter", "verse", "verses",
]


def words_limit(mode):
    """Sem as pausas do intérprete, divide antes para a legenda não atrasar."""
    return MAX_WORDS_BEFORE_COMMIT if mode == "interpreter" else max(6, MAX_WORDS_BEFORE_COMMIT * 2 // 3)


def recognition_config():
    return speech.StreamingRecognitionConfig(
        config=speech.RecognitionConfig(
            encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
            sample_rate_hertz=TARGET_RATE,
            language_code="en-US",
            enable_automatic_punctuation=True,
            model=STT_MODEL,
            speech_contexts=[speech.SpeechContext(phrases=SPEECH_PHRASES, boost=15.0)],
        ),
        interim_results=True,
    )


class CaptionSystem:
    """
    Quatro etapas independentes ligadas por filas:
    microfone -> transcrição -> tradução -> tela.
    Transcreve e traduz com o Google Cloud; GeminiCaptionSystem troca essas duas etapas.
    """

    drain_timeout = DRAIN_TIMEOUT

    def __init__(self, mic, speech_client, translate_client):
        self.mic = mic
        self.speech_client = speech_client
        self.translate_client = translate_client
        self.mode = OPERATION_MODE
        self.committer = PhraseCommitter(words_limit(self.mode), PAUSE_DETECTION_TIME)
        self.joiner = PhraseJoiner()
        self.stop = asyncio.Event()
        self.running = asyncio.Event()
        self.running.set()
        self.phrases = asyncio.Queue()
        self.pages = asyncio.Queue()
        self.screen_lock = asyncio.Lock()
        self.generation = 0  # muda ao limpar a tela, para descartar traduções em andamento
        self.started = time.monotonic()
        self.showing = False
        self.last_activity = 0.0  # última fala reconhecida ou legenda mostrada
        self.on_screen = None  # a janela acompanha por aqui o que está na tela
        self.stats = {'transcritas': 0, 'traduzidas': 0, 'erros_traducao': 0, 'reconexoes': 0}

    # --- Transcrição ---

    def commit(self, text):
        if text:
            self._translate_later(self.joiner.add(text, time.monotonic()))

    def _translate_later(self, phrase):
        if phrase:
            self.stats['transcritas'] += 1
            print(f"\n[PREGADOR] {phrase[0]}")
            self.phrases.put_nowait(phrase)

    def _end_connection(self):
        """O que faltava enviar não se perde na troca de conexão."""
        self.commit(self.committer.flush())
        self._translate_later(self.joiner.flush())

    def heard(self, seconds, loud):
        """Chamado a cada bloco de áudio enviado."""

    async def _audio(self, state):
        """Áudio de uma conexão, até a hora de trocá-la, pausar ou sair."""
        while not self.stop.is_set() and self.running.is_set():
            age = time.monotonic() - state['opened']
            if age > ROTATE_LIMIT or state.get('rotate'):
                break
            try:
                data, level = await asyncio.wait_for(self.mic.queue.get(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            if level > SILENCE_THRESHOLD:
                state['loud'] = time.monotonic()
            self.heard(len(data) / 2 / TARGET_RATE, level > SILENCE_THRESHOLD)
            # O silêncio também é enviado: é com ele que o serviço percebe o fim da frase
            yield data
            if age > ROTATE_AFTER and time.monotonic() - state['loud'] > 0.5:
                break
        state['drain'] = time.monotonic()

    async def _requests(self, state):
        yield speech.StreamingRecognizeRequest(streaming_config=recognition_config())
        async for data in self._audio(state):
            yield speech.StreamingRecognizeRequest(audio_content=data)

    async def _watch(self, call, state):
        """Fecha frases na pausa do pregador e derruba conexões que pararam de responder."""
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            self.commit(self.committer.tick(now))
            self._translate_later(self.joiner.tick(now))
            draining = state['drain'] and now - state['drain'] > self.drain_timeout
            # Houve fala depois da última resposta e nada voltou
            stalled = (state['loud'] > state['response']
                       and now - state['response'] > NO_RESPONSE_TIMEOUT)
            if draining or stalled:
                state['cancelled'] = True
                call.cancel()
                return

    def _handle(self, response):
        interim = []
        for result in response.results:
            if not result.alternatives:
                continue
            text = result.alternatives[0].transcript.strip()
            if result.is_final:
                self.commit(self.committer.final(text))
            elif text:
                interim.append(text)
        self._interim(' '.join(interim))

    def _interim(self, text):
        if text:
            now = time.monotonic()
            self.last_activity = now
            self.joiner.speaking(now)
            self.commit(self.committer.interim(text, now))
            print(f"[•••] {text[-60:]:<60}", end='\r')

    async def _run_connection(self, state):
        now = time.monotonic()
        state.update(opened=now, loud=now, response=now, drain=None, cancelled=False)
        call = await self.speech_client.streaming_recognize(
            requests=self._requests(state), timeout=ROTATE_LIMIT + 20)
        watcher = asyncio.create_task(self._watch(call, state))
        try:
            async for response in call:
                state['response'] = time.monotonic()
                state['ok'] = True
                self._handle(response)
        except asyncio.CancelledError:
            if not state['cancelled']:
                raise
        finally:
            watcher.cancel()
            call.cancel()
            self._end_connection()

    async def transcribe(self):
        failures = 0
        while not self.stop.is_set():
            await self.running.wait()
            if self.stop.is_set():
                break
            state = {'ok': False}
            try:
                await self._run_connection(state)
                failures = 0
            except Exception as e:
                # Nunca desiste: durante o culto, uma queda de internet precisa se resolver sozinha
                failures = 1 if state['ok'] else failures + 1
                self.stats['reconexoes'] += 1
                wait = min(MAX_BACKOFF, 0.5 * 2 ** min(failures - 1, 5))
                print(f"\n[CONEXÃO] {type(e).__name__}: {str(e)[:200]}")
                print(f"[CONEXÃO] Reconectando em {wait:.1f}s (tentativa {failures})...")
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass

    # --- Tradução ---

    async def translate(self, text):
        response = await self.translate_client.translate_text(
            request={
                "parent": f"projects/{GCP_PROJECT_ID}/locations/global",
                "contents": [preprocess_biblical_references(text)],
                "source_language_code": "en",
                "target_language_code": "pt-BR",
                "mime_type": "text/plain",
            },
            timeout=5.0,
        )
        return postprocess_biblical_references(response.translations[0].translated_text)

    async def translate_worker(self):
        while True:
            text, since = await self.phrases.get()
            # Se acumulou, traduz tudo junto para alcançar o pregador
            while not self.phrases.empty():
                text += ' ' + self.phrases.get_nowait()[0]
            generation = self.generation
            begin = time.monotonic()
            try:
                translated = await self.translate(text)
                self.stats['traduzidas'] += 1
            except Exception as e:
                self.stats['erros_traducao'] += 1
                print(f"\n[ERRO TRADUÇÃO] {type(e).__name__}: {str(e)[:200]}")
                print("[AVISO] Usando texto em inglês")
                translated = text
            if generation != self.generation:
                continue
            if not translated:
                print(f"\n[FILTRO] Ignorado na tradução: {text}")
                continue
            print(f"[LEGENDA] {translated}  (tradução: {time.monotonic() - begin:.1f}s)")
            for page in paginate(translated):
                self.pages.put_nowait((page, since))
                since = None

    # --- Tela ---

    async def show(self, text):
        async with self.screen_lock:
            if self.on_screen:
                self.on_screen(text)
            if not SEND_TO_PRESENTER:
                return True
            return await asyncio.to_thread(send_text_to_presenter, text)

    async def _next_page(self):
        while True:
            try:
                return await asyncio.wait_for(self.pages.get(), timeout=0.25)
            except asyncio.TimeoutError:
                if (self.showing and CLEAR_AFTER
                        and time.monotonic() - self.last_activity >= CLEAR_AFTER):
                    self.showing = False
                    await self.show("")

    async def display_worker(self):
        while True:
            page, since = await self._next_page()
            generation = self.generation
            shown = await self.show(page)
            self.showing = True
            self.last_activity = time.monotonic()
            if generation != self.generation:
                continue
            if shown and since:
                print(f"[TELA] ✓ {time.monotonic() - since:.1f}s após o fim da frase")
            # Dá tempo de ler; com muitas telas na fila, acelera
            pause = reading_time(page) if self.pages.qsize() < 3 else 1.0
            await asyncio.sleep(pause)

    async def clear_screen(self):
        self.generation += 1
        self.joiner.flush()
        for queue in (self.phrases, self.pages):
            while not queue.empty():
                queue.get_nowait()
        return await self.show("")

    # --- Controles ---

    def print_stats(self):
        mins, secs = divmod(int(time.monotonic() - self.started), 60)
        print("\n" + "=" * 60)
        print(f"  Modo: {self.mode.upper()}")
        print(f"  Tempo decorrido: {mins}min {secs}s")
        print(f"  Frases transcritas: {self.stats['transcritas']}")
        print(f"  Traduções: {self.stats['traduzidas']}  (erros: {self.stats['erros_traducao']})")
        print(f"  Reconexões por erro: {self.stats['reconexoes']}")
        print(f"  Blocos de áudio descartados: {self.mic.dropped}")
        print("=" * 60)

    async def handle_key(self, key):
        if key == "q":
            print("\n[SISTEMA] Encerrando...")
            self.stop.set()
            self.running.set()
        elif key == "p":
            if self.running.is_set():
                self.running.clear()
                self.mic.enabled = False
                self.mic.clear()
                print("\n[SISTEMA] ⏸ PAUSADO - 'p' + ENTER para retomar")
            else:
                self.mic.enabled = True
                self.running.set()
                print("\n[SISTEMA] ▶ RETOMADO")
        elif key == "c":
            print("\n[SISTEMA] " + ("✓ Tela limpa" if await self.clear_screen() else "✗ Falha ao limpar"))
        elif key == "s":
            self.print_stats()
        elif key == "m":
            self.mode = "continuous" if self.mode == "interpreter" else "interpreter"
            self.committer.max_words = words_limit(self.mode)
            print(f"\n[SISTEMA] Modo: {self.mode.upper()}")
        elif key:
            print(f"[AVISO] Comando '{key}' não reconhecido. Use: p, c, s, m ou q")

    async def keyboard(self):
        loop = asyncio.get_running_loop()
        keys = asyncio.Queue()

        def read():
            try:
                while True:
                    loop.call_soon_threadsafe(keys.put_nowait, input().strip().lower())
            except (EOFError, RuntimeError):
                pass

        # Thread daemon: um input() pendente não impede o programa de fechar
        threading.Thread(target=read, daemon=True).start()
        while True:
            await self.handle_key(await keys.get())

    async def run(self, keyboard=True):
        self.mic.start()
        steps = [self.transcribe(), self.translate_worker(), self.display_worker()]
        if keyboard:
            steps.append(self.keyboard())
        workers = [asyncio.create_task(step) for step in steps]
        stopper = asyncio.create_task(self.stop.wait())
        try:
            done, _ = await asyncio.wait([stopper, *workers], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()  # não esconde falha inesperada de uma etapa
        finally:
            self.stop.set()
            for task in (stopper, *workers):
                task.cancel()
            await asyncio.gather(stopper, *workers, return_exceptions=True)
            self.mic.stop()
            await self.clear_screen()
            self.print_stats()


class GeminiCaptionSystem(CaptionSystem):
    drain_timeout = 2  # o resultado final chega ~1,2s depois da fala

    def __init__(self, mic, client):
        super().__init__(mic, None, None)
        self.client = client
        self.translator = GeminiTranslator(client, GEMINI_TRANSLATE_MODEL, GEMINI_BACKUP_MODEL)
        self.leftover = LeftoverFilter()
        self.gate = SpeechGate()

    def heard(self, seconds, loud):
        self.gate.heard(seconds, loud)

    async def _send(self, session, state):
        async for data in self._audio(state):
            await session.send_realtime_input(
                audio=genai_types.Blob(data=data, mime_type=f"audio/pcm;rate={TARGET_RATE}"))
        await session.send_realtime_input(audio_stream_end=True)

    async def _receive(self, session, state):
        while True:
            async for message in session.receive():
                if message.go_away:
                    state['rotate'] = True
                content = message.server_content
                if not content:
                    continue
                state['response'] = time.monotonic()
                state['ok'] = True
                interim, final = content.interim_input_transcription, content.input_transcription
                if interim and interim.text and self.gate.interim(interim.text):
                    self._interim(self.leftover.interim(interim.text))
                if final and final.text:
                    if self.gate.final(final.text):
                        self.leftover.final(final.text)
                        self.commit(self.committer.final(final.text))
                    else:
                        print(f"\n[FILTRO] Ignorado na transcrição: {final.text}")
                        self.commit(self.committer.flush())
                    if state['drain']:
                        return

    async def _run_connection(self, state):
        tasks = []
        try:
            async with asyncio.timeout(15) as connecting:
                async with self.client.aio.live.connect(
                        model=GEMINI_STT_MODEL, config=live_config(SPEECH_PHRASES)) as session:
                    connecting.reschedule(None)
                    now = time.monotonic()
                    state.update(opened=now, loud=now, response=now, drain=None, cancelled=False)
                    sender = asyncio.create_task(self._send(session, state))
                    receiver = asyncio.create_task(self._receive(session, state))
                    tasks = [sender, receiver, asyncio.create_task(self._watch(receiver, state))]
                    await asyncio.wait([sender, receiver], return_when=asyncio.FIRST_COMPLETED)
                    if sender.done():
                        sender.result()
                    try:
                        await receiver
                    except asyncio.CancelledError:
                        if not state['cancelled']:
                            raise
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._end_connection()

    async def translate(self, text):
        translated = await self.translator.translate(preprocess_biblical_references(text))
        return postprocess_biblical_references(translated)


def find_credentials():
    name = os.getenv('GOOGLE_APPLICATION_CREDENTIALS', 'credenciais_google.json')
    path = os.path.join(application_path, name)
    if not os.path.exists(path):
        return None
    os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = path
    return path


def open_stream(audio, index, channels):
    return audio.open(format=pyaudio.paInt16, channels=channels, rate=RATE, input=True,
                      input_device_index=index, frames_per_buffer=CHUNK)


def open_microphone(audio):
    index = INPUT_DEVICE_INDEX
    if INPUT_DEVICE_NAME:
        index = find_input(audio, INPUT_DEVICE_NAME, index)
    try:
        print(f"  Dispositivo: [{index}] {audio.get_device_info_by_index(index)['name']}")
    except Exception as e:
        print(f"  Dispositivo: padrão do sistema ({e})")
        index = None
    stream = open_stream(audio, index, CHANNELS)
    level = rms(Resampler(RATE, CHANNELS, INPUT_CHANNEL).process(
        stream.read(CHUNK, exception_on_overflow=False)))
    channel = f"canal {INPUT_CHANNEL}" if INPUT_CHANNEL else f"{CHANNELS} canal(is)"
    print(f"  Captura: {RATE} Hz, {channel}, nível inicial {level:.4f} (limiar {SILENCE_THRESHOLD})")
    return stream


def config_error():
    if AI_ENGINE not in ("gemini", "google"):
        return f"AI_ENGINE={AI_ENGINE} inválido no .env. Use gemini ou google"
    if AI_ENGINE == "gemini":
        return None if GEMINI_API_KEY else "GEMINI_API_KEY não configurado no .env"
    if not GCP_PROJECT_ID:
        return "GCP_PROJECT_ID não configurado no .env"
    if not find_credentials():
        return f"Arquivo de credenciais do Google não encontrado em {application_path}"
    return None


async def main(on_ready=None, keyboard=True):
    print("=" * 60)
    print("  SISTEMA DE TRANSCRIÇÃO E TRADUÇÃO EM TEMPO REAL")
    print("=" * 60)

    error = config_error()
    if error:
        print(f"\n[ERRO] {error}")
        return

    gemini = AI_ENGINE == "gemini"
    audio = pyaudio.PyAudio()
    stream = None
    try:
        stream = open_microphone(audio)
        print(f"  Modo: {OPERATION_MODE.upper()} | Modelo: {GEMINI_STT_MODEL if gemini else STT_MODEL} | "
              f"Pausa: {PAUSE_DETECTION_TIME}s | Limite: {words_limit(OPERATION_MODE)} palavras")
        if not SEND_TO_PRESENTER:
            print("  MODO DE TESTE: nada será enviado ao ProPresenter")
        if keyboard:
            print("\n  Comandos (+ ENTER): p pausar | c limpar tela | s estatísticas | m modo | q sair\n")
        mic = MicCapture(stream, RATE, CHANNELS, CHUNK, pick=INPUT_CHANNEL)
        if gemini:
            system = GeminiCaptionSystem(mic, create_client(GEMINI_API_KEY))
        else:
            system = CaptionSystem(mic, speech.SpeechAsyncClient(),
                                   translate.TranslationServiceAsyncClient())
        if on_ready:
            on_ready(system)
        await system.run(keyboard)
    finally:
        if stream:
            stream.close()
        audio.terminate()


if __name__ == "__main__":
    # Console do Windows pode não aceitar todos os símbolos; não deve derrubar o programa
    sys.stdout.reconfigure(errors="replace")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[SISTEMA] Interrompido (Ctrl+C)")
    except Exception as e:
        print(f"\n[ERRO CRÍTICO] {type(e).__name__}: {e}")
    if getattr(sys, 'frozen', False):
        input("Pressione ENTER para sair...")

"""Janela do sistema: configurações, entrada de áudio e acompanhamento das legendas."""
import asyncio
import ctypes
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import pyaudio

import main
from audio_input import Resampler, list_inputs, rms
from presenter_api import check_presenter
from settings import save_env

CHANNELS = ("Misturar os canais", "Canal 1 (esquerdo)", "Canal 2 (direito)")
MODES = {"Intérprete (o pregador pausa)": "interpreter", "Contínuo (sem pausas)": "continuous"}
TARGETS = {"Telão (saída principal)": "audience", "Tela de palco": "stage"}
ENGINES = {"Gemini": "gemini", "Google Cloud": "google"}
MAX_LOG_LINES = 1000
START_WARNING = 10  # segundos


class LogStream:
    """Recebe os print() do sistema. O texto parcial termina em \\r; o resto, em \\n."""

    def __init__(self, events):
        self.events = events
        self.pending = ''
        self.lock = threading.Lock()

    def write(self, text):
        with self.lock:
            parts = re.split(r'([\r\n])', self.pending + text)
            self.pending = parts.pop()
            for line, end in zip(parts[::2], parts[1::2]):
                if line.strip():
                    self.events.put(('live' if end == '\r' else 'log', line.rstrip()))
        return len(text)

    def flush(self):
        pass


class Preview(threading.Thread):
    """
    Mede o nível da entrada escolhida enquanto o sistema está parado. Nada é enviado.
    Abrir a entrada pode demorar: o antivírus segura o programa até alguém autorizar o
    microfone. Por isso cada uso do áudio espera o anterior (`before`) terminar.
    """

    def __init__(self, index, pick, events, before=None):
        super().__init__(daemon=True)
        self.before = before
        self.index, self.pick, self.events = index, pick, events
        self.level = 0.0
        self.done = threading.Event()

    def run(self):
        if self.before:
            self.before.join()
            self.before = None
        if self.done.is_set():
            return
        audio = pyaudio.PyAudio()
        stream = None
        try:
            channels = 2 if self.pick else 1
            resampler = Resampler(main.RATE, channels, self.pick)
            stream = main.open_stream(audio, self.index, channels)
            while not self.done.is_set():
                self.level = rms(resampler.process(stream.read(main.CHUNK, exception_on_overflow=False)))
        except Exception as e:
            self.level = 0.0
            self.events.put(('log', f"[ERRO ÁUDIO] Não foi possível abrir a entrada: {e}"))
        finally:
            if stream:
                stream.close()
            audio.terminate()

    def stop(self):
        self.done.set()


class App:
    def __init__(self, root, start=False):
        self.root = root
        self.events = queue.Queue()
        self.system = self.loop = self.thread = self.preview = None
        self.last_preview = None  # pode ainda estar fechando a entrada
        self.closing = self.searching = False
        self.start_when_ready = start
        self.inputs = []
        root.title("Tradução da pregação")
        root.minsize(980, 640)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        self.load()
        self.refresh_inputs()
        self.poll()

    # --- Montagem ---

    def build(self):
        root = self.root
        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)
        side = ttk.Frame(root, padding=12)
        side.grid(row=0, column=0, sticky='ns')
        self.fields = []

        audio = self.group(side, "Áudio")
        self.device = self.combo(audio, "Entrada", [])
        self.device.bind('<<ComboboxSelected>>', lambda _: self.restart_preview())
        self.channel = self.combo(audio, "Canal", CHANNELS)
        self.channel.bind('<<ComboboxSelected>>', lambda _: self.restart_preview())
        self.meter = ttk.Progressbar(audio, maximum=100)
        self.row(audio, "Nível", self.meter)
        self.meter_text = ttk.Label(audio)
        self.row(audio, "", self.meter_text)
        refresh = ttk.Button(audio, text="Atualizar lista", command=self.refresh_inputs)
        self.row(audio, "", refresh)
        self.fields.append((refresh, 'normal'))

        speech = self.group(side, "Tradução")
        self.engine = self.combo(speech, "Serviço", list(ENGINES))
        self.key = self.entry(speech, "Chave do Gemini", secret=True)
        self.mode = self.combo(speech, "Modo", list(MODES))
        self.pause = self.entry(speech, "Pausa (segundos)")
        self.words = self.entry(speech, "Máx. de palavras")

        self.clear_after = self.entry(speech, "Sumir após (segundos)")

        presenter = self.group(side, "ProPresenter")
        self.send = tk.BooleanVar()
        check = ttk.Checkbutton(presenter, text="Enviar legendas ao ProPresenter", variable=self.send)
        check.grid(row=0, column=0, columnspan=2, sticky='w', pady=3)
        self.fields.append((check, 'normal'))
        self.target = self.combo(presenter, "Mostrar em", list(TARGETS))
        self.ip = self.entry(presenter, "IP")
        self.port = self.entry(presenter, "Porta")
        self.password = self.entry(presenter, "Senha", secret=True)
        self.check_button = ttk.Button(presenter, text="Testar conexão", command=self.check)
        self.row(presenter, "", self.check_button)
        self.fields.append((self.check_button, 'normal'))

        body = ttk.Frame(root, padding=(0, 12, 12, 12))
        body.grid(row=0, column=1, sticky='nsew')
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        bar = ttk.Frame(body)
        bar.grid(row=0, column=0, sticky='ew')
        self.start_button = ttk.Button(bar, text="Iniciar", command=self.toggle)
        self.pause_button = ttk.Button(bar, text="Pausar", command=self.toggle_pause, state='disabled')
        self.clear_button = ttk.Button(bar, text="Limpar tela", command=lambda: self.key_press('c'),
                                       state='disabled')
        for button in (self.start_button, self.pause_button, self.clear_button):
            button.pack(side='left', padx=(0, 8))
        self.status = ttk.Label(bar, text="Parado")
        self.status.pack(side='left', padx=8)

        self.screen = tk.Label(body, bg='#111', fg='white', font=('Segoe UI', 13), height=4,
                               wraplength=640, justify='center')
        self.screen.grid(row=1, column=0, sticky='ew', pady=(12, 4))
        self.screen.bind('<Configure>', lambda e: self.screen.config(wraplength=e.width - 24))
        self.live = ttk.Label(body, foreground='#666')
        self.live.grid(row=2, column=0, sticky='ew', pady=(0, 6))
        frame = ttk.Frame(body)
        frame.grid(row=3, column=0, sticky='nsew')
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.log = tk.Text(frame, wrap='word', state='disabled', font=('Consolas', 10), width=60, height=10)
        self.log.grid(row=0, column=0, sticky='nsew')
        scroll = ttk.Scrollbar(frame, command=self.log.yview)
        scroll.grid(row=0, column=1, sticky='ns')
        self.log.config(yscrollcommand=scroll.set)
        self.log.tag_config('LEGENDA', foreground='#0a6b2d')
        self.log.tag_config('FILTRO', foreground='#8a5a00')
        self.log.tag_config('ERRO', foreground='#b00020')

    def group(self, parent, title):
        frame = ttk.LabelFrame(parent, text=title, padding=8)
        frame.pack(fill='x', pady=(0, 10))
        frame.columnconfigure(1, weight=1)
        return frame

    def row(self, parent, label, widget):
        row = parent.grid_size()[1]
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky='w', padx=(0, 8), pady=3)
        widget.grid(row=row, column=1, sticky='ew', pady=3)

    def combo(self, parent, label, values):
        widget = ttk.Combobox(parent, values=values, state='readonly', width=32)
        self.row(parent, label, widget)
        self.fields.append((widget, 'readonly'))
        return widget

    def entry(self, parent, label, secret=False):
        widget = ttk.Entry(parent, show='•' if secret else '')
        self.row(parent, label, widget)
        self.fields.append((widget, 'normal'))
        return widget

    # --- Configurações ---

    def load(self):
        env = main.os.getenv
        name = lambda options, value: next((k for k, v in options.items() if v == value), list(options)[0])
        self.engine.set(name(ENGINES, main.AI_ENGINE if main.GEMINI_API_KEY or env("AI_ENGINE")
                                                        or main.GCP_PROJECT_ID else "gemini"))
        self.mode.set(name(MODES, main.OPERATION_MODE))
        self.channel.current(main.INPUT_CHANNEL if main.INPUT_CHANNEL < len(CHANNELS) else 0)
        self.send.set(main.SEND_TO_PRESENTER)
        self.target.set(name(TARGETS, env("PROPRESENTER_TARGET")))
        for widget, value in ((self.key, main.GEMINI_API_KEY), (self.pause, main.PAUSE_DETECTION_TIME),
                              (self.words, main.MAX_WORDS_BEFORE_COMMIT),
                              (self.clear_after, f"{main.CLEAR_AFTER:g}"),
                              (self.ip, env("PROPRESENTER_IP") or "127.0.0.1"),
                              (self.port, env("PROPRESENTER_PORT") or "20562"),
                              (self.password, env("PROPRESENTER_PASSWORD") or "")):
            widget.insert(0, str(value))

    def values(self):
        """Configurações da tela, ou ValueError com a explicação."""
        try:
            pause = float(self.pause.get().replace(',', '.'))
            words = int(self.words.get())
            port = int(self.port.get())
            clear_after = float(self.clear_after.get().replace(',', '.'))
        except ValueError:
            raise ValueError("Pausa, máximo de palavras, sumir após e porta precisam ser números.") from None
        if not (clear_after == 0 or 2 <= clear_after <= 600):
            raise ValueError("Em sumir após, use de 2 a 600 segundos, ou 0 para a legenda não sumir.")
        if not 0.3 <= pause <= 10 or not 5 <= words <= 60 or not 1 <= port <= 65535:
            raise ValueError("Use pausa de 0,3 a 10 segundos, de 5 a 60 palavras e porta de 1 a 65535.")
        if self.device.current() < 0:
            raise ValueError("Escolha a entrada de áudio.")
        index, name = self.inputs[self.device.current()]
        return {
            "INPUT_DEVICE_NAME": name, "INPUT_DEVICE_INDEX": index, "INPUT_CHANNEL": self.channel.current(),
            "AI_ENGINE": ENGINES[self.engine.get()], "GEMINI_API_KEY": self.key.get().strip(),
            "OPERATION_MODE": MODES[self.mode.get()], "PAUSE_DETECTION_TIME": pause,
            "MAX_WORDS_BEFORE_COMMIT": words, "SEND_TO_PRESENTER": int(self.send.get()),
            "CLEAR_AFTER": f"{clear_after:g}",
            "PROPRESENTER_TARGET": TARGETS[self.target.get()],
            "PROPRESENTER_IP": self.ip.get().strip(), "PROPRESENTER_PORT": port,
            "PROPRESENTER_PASSWORD": self.password.get(),
        }

    def save(self):
        try:
            save_env(main.ENV_PATH, self.values())
            main.load_settings()
            return True
        except (ValueError, OSError) as e:
            messagebox.showerror("Configurações", str(e), parent=self.root)
            return False

    # --- Áudio ---

    def refresh_inputs(self):
        self.stop_preview()
        if self.last_preview and self.last_preview.is_alive():
            self.root.after(100, self.refresh_inputs)
            return
        if self.thread or self.searching:
            return
        # Fora da janela: o antivírus pode segurar o áudio até alguém autorizar
        self.start_button.config(state='disabled')
        self.status.config(text="Procurando entradas de áudio... Se o antivírus pedir, autorize.")

        def search():
            inputs = []
            try:
                audio = pyaudio.PyAudio()
                try:
                    inputs = list_inputs(audio)
                finally:
                    audio.terminate()
            except Exception as e:
                self.events.put(('log', f"[ERRO ÁUDIO] {e}"))
            self.events.put(('inputs', inputs))
        self.searching = True
        threading.Thread(target=search, daemon=True).start()

    def show_inputs(self, inputs):
        self.searching = False
        self.inputs = inputs
        selected = self.device.get()
        self.start_button.config(state='normal')
        self.status.config(text="Parado")
        names = [name for _, name in self.inputs]
        self.device['values'] = names
        wanted = selected or main.INPUT_DEVICE_NAME
        by_index = [i for i, (index, name) in enumerate(self.inputs)
                    if index == main.INPUT_DEVICE_INDEX and name == (wanted or name)]
        if by_index:
            self.device.current(by_index[0])
        elif wanted in names:
            self.device.current(names.index(wanted))
        else:
            self.device.set('')
            if wanted:
                self.write_log(f"[AVISO] A entrada '{wanted}' não está conectada. Escolha outra.")
        if self.start_when_ready:
            self.start_when_ready = False
            self.toggle()
        else:
            self.restart_preview()

    def restart_preview(self):
        self.stop_preview()
        if self.device.current() >= 0 and not self.thread and not self.searching:
            self.preview = Preview(self.inputs[self.device.current()][0], self.channel.current(), self.events,
                                   before=self.last_preview)
            self.last_preview = self.preview
            self.preview.start()

    def stop_preview(self):
        if self.preview:
            self.preview.stop()
            self.preview = None

    # --- Execução ---

    def toggle(self):
        if self.thread:
            self.start_button.config(state='disabled')
            self.status.config(text="Encerrando...")
            self.key_press('q')
        elif self.save():
            self.stop_preview()
            self.set_running(True)
            self.thread = threading.Thread(target=self.work, daemon=True)
            self.thread.start()
            self.root.after(START_WARNING * 1000, self.warn_if_stuck, self.thread)

    def warn_if_stuck(self, thread):
        if self.thread is thread and not self.system:
            self.write_log("[ERRO] A entrada de áudio não respondeu. Veja se o antivírus está pedindo "
                           "autorização para o microfone. Se não, confira o aparelho e reabra o programa.")

    def work(self):
        if self.last_preview:
            self.last_preview.join()

        async def go():
            self.loop = asyncio.get_running_loop()

            def ready(system):
                system.on_screen = lambda text: self.events.put(('screen', text))
                self.system = system
                self.events.put(('ready', None))
            await main.main(ready, keyboard=False)
        try:
            asyncio.run(go())
        except Exception as e:
            print(f"[ERRO] {type(e).__name__}: {e}")
        finally:
            self.system = self.loop = None
            self.events.put(('stopped', None))

    def key_press(self, key):
        system, loop = self.system, self.loop
        if system and loop:
            asyncio.run_coroutine_threadsafe(system.handle_key(key), loop)

    def toggle_pause(self):
        paused = self.pause_button['text'] == "Pausar"
        self.pause_button.config(text="Retomar" if paused else "Pausar")
        self.status.config(text="Pausado" if paused else self.running_text())
        self.key_press('p')

    def running_text(self):
        return "Em execução" if main.SEND_TO_PRESENTER else "Em teste: nada vai ao ProPresenter"

    def set_running(self, running):
        for widget, state in self.fields:
            widget.config(state='disabled' if running else state)
        self.start_button.config(text="Parar" if running else "Iniciar",
                                 state='disabled' if running else 'normal')
        for button in (self.pause_button, self.clear_button):
            button.config(state='disabled')
        self.pause_button.config(text="Pausar")
        self.status.config(text="Iniciando..." if running else "Parado")

    def check(self):
        if not self.save():
            return
        self.check_button.config(state='disabled')

        def ask():
            try:
                text = f"[PROPRESENTER] Conectado: {check_presenter()}"
            except Exception as e:
                text = f"[ERRO] O ProPresenter não respondeu em {main.os.getenv('PROPRESENTER_IP')}:" \
                       f"{main.os.getenv('PROPRESENTER_PORT')} ({type(e).__name__})"
            self.events.put(('checked', text))
        threading.Thread(target=ask, daemon=True).start()

    # --- Tela ---

    def write_log(self, line):
        tag = re.match(r'\s*\[(LEGENDA|FILTRO|ERRO)', line)
        at_end = self.log.yview()[1] > 0.99
        self.log.config(state='normal')
        self.log.insert('end', line + '\n', tag[1] if tag else ())
        extra = int(self.log.index('end-1c').split('.')[0]) - MAX_LOG_LINES
        if extra > 0:
            self.log.delete('1.0', f'{extra + 1}.0')
        self.log.config(state='disabled')
        if at_end:
            self.log.see('end')

    def show_level(self):
        source = self.system.mic if self.system else self.preview
        level = source.level if source else 0.0
        self.meter['value'] = min(100, level / 0.2 * 100)
        heard = level > main.SILENCE_THRESHOLD
        self.meter_text.config(text="Som chegando" if heard else "Sem som ou muito baixo")

    def poll(self):
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            if kind == 'log':
                self.write_log(value)
            elif kind == 'live':
                self.live.config(text=value.replace('[•••]', '').strip())
            elif kind == 'screen':
                self.screen.config(text=value)
            elif kind == 'ready':
                self.status.config(text=self.running_text())
                for button in (self.start_button, self.pause_button, self.clear_button):
                    button.config(state='normal')
            elif kind == 'inputs':
                self.show_inputs(value)
            elif kind == 'checked':
                self.write_log(value)
                if not self.thread:
                    self.check_button.config(state='normal')
            elif kind == 'stopped':
                self.thread = None
                if self.closing:
                    self.root.destroy()
                    return
                self.set_running(False)
                self.live.config(text='')
                self.restart_preview()
        self.show_level()
        self.root.after(100, self.poll)

    def close(self):
        """Encerra o sistema antes, para a última legenda não ficar na tela."""
        self.stop_preview()
        if not self.thread:
            self.root.destroy()
            return
        self.closing = True
        self.status.config(text="Encerrando...")
        self.key_press('q')
        self.root.after(8000, self.root.destroy)


def run():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    app = App(root, start="--iniciar" in sys.argv)
    sys.stdout = sys.stderr = LogStream(app.events)
    root.mainloop()


if __name__ == "__main__":
    run()

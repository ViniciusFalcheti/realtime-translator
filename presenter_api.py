"""Envio das legendas ao ProPresenter 7 pela API de rede."""
import os

import requests
from dotenv import load_dotenv

load_dotenv()

# Mensagem usada no telão. O programa só a cria se não existir; o tema dela pode ser
# trocado no ProPresenter à vontade.
MESSAGE_NAME = "Legenda da tradução"
TOKEN = "Legenda"
THEME = ("Black Box", "Two Lines")

# Reaproveita a conexão entre legendas
session = requests.Session()
_message = {}  # endereço do ProPresenter -> id da mensagem


def base_url():
    return f"http://{os.getenv('PROPRESENTER_IP', '127.0.0.1')}:{os.getenv('PROPRESENTER_PORT', '20562')}"


def _call(method, path, **kwargs):
    response = session.request(method, base_url() + path, timeout=2,
                               auth=("pro", os.getenv("PROPRESENTER_PASSWORD", "")), **kwargs)
    response.raise_for_status()
    return response


def _find_theme(group):
    """Procura o slide de tema nos grupos e subgrupos. Sem ele, o ProPresenter usa o padrão."""
    for theme in group.get("themes", []):
        for slide in theme["slides"]:
            if (theme["id"]["name"], slide["id"]["name"]) == THEME:
                return slide["id"]
    for child in group.get("groups", []):
        found = _find_theme(child)
        if found:
            return found
    return None


def _message_id():
    url = base_url()
    if url not in _message:
        existing = [m["id"]["uuid"] for m in _call("GET", "/v1/messages").json()
                    if m["id"]["name"] == MESSAGE_NAME]
        if not existing:
            theme = _find_theme(_call("GET", "/v1/themes").json()) or {"name": "", "uuid": "", "index": 0}
            created = _call("POST", "/v1/messages", json={
                "id": {"name": MESSAGE_NAME, "uuid": "", "index": 0},
                "message": "{%s}" % TOKEN,
                "tokens": [{"name": TOKEN, "text": {"text": ""}}],
                "theme": theme, "visible_on_network": True, "is_active": False})
            existing = [created.json()["id"]["uuid"]]
        _message[url] = existing[0]
    return _message[url]


def _show_on_audience(text):
    for attempt in range(2):
        path = f"/v1/message/{_message_id()}"
        try:
            if text:
                # Sem as nossas quebras: o tema decide onde quebrar a linha
                _call("POST", path + "/trigger",
                      json=[{"name": TOKEN, "text": {"text": ' '.join(text.split())}}])
            else:
                _call("GET", path + "/clear")
            return
        except requests.HTTPError:
            # A mensagem pode ter sido apagada no ProPresenter: procura ou cria de novo
            _message.pop(base_url(), None)
            if attempt:
                raise


def send_text_to_presenter(text):
    """Mostra o texto no telão ou na tela de palco (PROPRESENTER_TARGET). Vazio limpa."""
    try:
        if os.getenv("PROPRESENTER_TARGET") == "stage":
            _call("PUT", "/v1/stage/message", json=text)
        else:
            _show_on_audience(text)
        return True
    except requests.HTTPError as e:
        print(f"[ERRO] ProPresenter recusou: {e.response.status_code} {e.response.text[:200]}")
    except requests.RequestException as e:
        print(f"[ERRO] ProPresenter não respondeu em {base_url()} ({type(e).__name__})")
    except (KeyError, ValueError) as e:
        print(f"[ERRO] Resposta inesperada do ProPresenter: {type(e).__name__} {e}")
    return False


def check_presenter():
    """Consulta a versão, sem mostrar nada na tela. Levanta exceção se não responder."""
    response = requests.get(f"{base_url()}/version", timeout=3)
    response.raise_for_status()
    return response.json().get("host_description", "ProPresenter")

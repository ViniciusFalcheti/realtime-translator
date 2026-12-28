"""ProPresenter simulado por um servidor local."""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import presenter_api
from presenter_api import MESSAGE_NAME, send_text_to_presenter


class Fake(BaseHTTPRequestHandler):
    def reply(self, code, body=None):
        self.send_response(code)
        data = json.dumps(body).encode() if body is not None else b''
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self):
        s = self.server
        size = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(size)) if size else None
        s.calls.append((self.command, self.path, body))
        if self.path == '/v1/messages' and self.command == 'GET':
            return self.reply(200, s.messages)
        if self.path == '/v1/messages':
            body['id']['uuid'] = f"id{len(s.calls)}"
            s.messages.append(body)
            return self.reply(200, body)
        if self.path == '/v1/themes':
            slide = {"id": {"name": "Two Lines", "uuid": "tema", "index": 0}}
            theme = {"id": {"name": "Black Box"}, "slides": [slide]}
            return self.reply(200, {"groups": [{"groups": [], "themes": [theme]}], "themes": []})
        if self.path == '/v1/stage/message':
            return self.reply(204)
        known = any(f"/v1/message/{m['id']['uuid']}/" in self.path for m in s.messages)
        return self.reply(204 if known else 404)

    do_GET = do_POST = do_PUT = handle_any

    def log_message(self, *_):
        pass


class PresenterTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(('127.0.0.1', 0), Fake)
        self.server.calls, self.server.messages = [], []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        env = mock.patch.dict(os.environ, PROPRESENTER_IP='127.0.0.1', PROPRESENTER_TARGET='audience',
                              PROPRESENTER_PORT=str(self.server.server_port))
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(presenter_api.session.close)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        presenter_api.session = presenter_api.requests.Session()
        presenter_api._message.clear()

    def test_creates_once_with_theme_and_updates_text(self):
        self.assertTrue(send_text_to_presenter("Deus é\nbom"))
        self.assertTrue(send_text_to_presenter("Amém"))
        self.assertEqual([m['theme']['uuid'] for m in self.server.messages], ["tema"])
        texts = [b[0]['text']['text'] for _, p, b in self.server.calls if p.endswith('/trigger')]
        self.assertEqual(texts, ["Deus é bom", "Amém"])

    def test_uses_existing_message_and_clears(self):
        self.server.messages.append({"id": {"name": MESSAGE_NAME, "uuid": "minha"}})
        self.assertTrue(send_text_to_presenter(""))
        self.assertEqual(self.server.calls[-1][:2], ('GET', '/v1/message/minha/clear'))
        self.assertEqual(len(self.server.messages), 1)

    def test_message_deleted_during_service_is_recreated(self):
        send_text_to_presenter("a")
        self.server.messages.clear()
        self.assertTrue(send_text_to_presenter("b"))
        self.assertEqual(len(self.server.messages), 1)

    def test_stage_target(self):
        with mock.patch.dict(os.environ, PROPRESENTER_TARGET='stage'):
            self.assertTrue(send_text_to_presenter("oi"))
        self.assertEqual(self.server.calls, [('PUT', '/v1/stage/message', "oi")])


if __name__ == "__main__":
    unittest.main()

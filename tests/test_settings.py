import os
import sys
import tempfile
import unittest
from unittest import mock

from dotenv import dotenv_values

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from audio_input import find_input
from settings import save_env


class SaveEnvTest(unittest.TestCase):
    def test_only_requested_lines_change(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ):
            path = os.path.join(folder, '.env')
            with open(path, 'w', encoding='utf-8', newline='') as f:
                f.write('# Áudio\r\nRATE=16000      # taxa\r\nIP="10.0.0.1"   # Mude aqui\r\nKEY=abc\r\n')
            save_env(path, {'IP': '127.0.0.1', 'NOVA': '1'})
            with open(path, encoding='utf-8', newline='') as f:
                self.assertEqual(f.read(), '# Áudio\r\nRATE=16000      # taxa\r\n'
                                           'IP=127.0.0.1   # Mude aqui\r\nKEY=abc\r\nNOVA=1\r\n')

    def test_special_values_survive(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ):
            path = os.path.join(folder, '.env')
            values = {'A': 'exemplo@1', 'B': "a#b 'c' \\d", 'C': 'Microfone (Áudio #1)', 'D': '', 'E': 'x "y" #z'}
            for _ in range(2):  # cria e depois regrava por cima
                save_env(path, values)
                self.assertEqual(dict(dotenv_values(path)), values)


class FindInputTest(unittest.TestCase):
    def test_name_wins_over_index(self):
        names = ['Mic', 'DVS Receive 1-2', 'Mic']
        audio = mock.Mock()
        audio.get_host_api_info_by_index.return_value = {'deviceCount': 3}
        audio.get_device_info_by_host_api_device_index.side_effect = \
            lambda _, i: {'index': i, 'name': names[i], 'maxInputChannels': 2}
        self.assertEqual(find_input(audio, 'DVS Receive 1-2', 0), 1)
        self.assertEqual(find_input(audio, 'Mic', 2), 2)
        with self.assertRaises(RuntimeError):
            find_input(audio, 'Outro')


if __name__ == "__main__":
    unittest.main()

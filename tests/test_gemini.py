"""Sessão e respostas do Gemini simuladas: não usa rede nem a chave."""
import asyncio
import os
import sys
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gemini_engine
import main
from gemini_engine import GeminiTranslator, LeftoverFilter, SpeechGate


def message(interim=None, final=None, go_away=None):
    text = lambda t: NS(text=t) if t else None
    return NS(go_away=go_away, server_content=NS(
        interim_input_transcription=text(interim), input_transcription=text(final)))


class FakeSession:
    """Entrega `script` e, ao receber o fim do áudio, `at_end`."""

    def __init__(self, script, at_end=(), error=None):
        self.script, self.at_end, self.error = script, at_end, error
        self.audio, self.ended = [], asyncio.Event()

    async def send_realtime_input(self, audio=None, audio_stream_end=None):
        if audio:
            self.audio.append(audio.data)
        if audio_stream_end:
            self.ended.set()

    async def receive(self):
        for m in self.script:
            yield m
        self.script = []
        if self.error:
            raise self.error
        await self.ended.wait()
        for m in self.at_end:
            yield m
        self.at_end = []
        await asyncio.sleep(0.01)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass


def system_with(*sessions):
    sessions = list(sessions)
    client = NS(aio=NS(live=NS(connect=lambda **_: sessions.pop(0))))
    mic = NS(queue=asyncio.Queue(), dropped=0)
    return main.GeminiCaptionSystem(mic, client)


def phrases(system):
    return [system.phrases.get_nowait()[0] for _ in range(system.phrases.qsize())]


class ConnectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_leftover_of_previous_segment_is_not_repeated(self):
        s = system_with(FakeSession([
            message(interim="Good to be with you tonight."),
            message(final="Good to be with you tonight."),
            message(interim=" tonight."),
            message(interim=" tonight. Please open your Bibles. Let us"),
            message(final=" Please open your Bibles. Let us read.")], error=OSError("fim")))
        with self.assertRaises(OSError):
            await s._run_connection({'ok': False})
        self.assertEqual(phrases(s), ["Good to be with you tonight.",
                                      "Please open your Bibles.", "Let us read."])

    async def test_rotation_waits_for_last_final(self):
        session = FakeSession([message(interim="God is", go_away=NS())],
                              at_end=[message(final="God is good.")])
        s = system_with(session)
        s.mic.queue.put_nowait((b'xx', 0.5))
        await asyncio.wait_for(s._run_connection({'ok': False}), 2)
        self.assertEqual(phrases(s), ["God is good."])

    async def test_drain_without_final_keeps_text(self):
        s = system_with(FakeSession([message(interim="God is", go_away=NS())]))
        s.drain_timeout = 0.2
        await asyncio.wait_for(s._run_connection({'ok': False}), 2)
        self.assertEqual(phrases(s), ["God is"])

    async def test_fragments_are_translated_together(self):
        s = system_with(FakeSession([message(final="And then I changed the title to"),
                                     message(final="the"), message(final="Key to Becoming.")],
                                    error=OSError("fim")))
        with self.assertRaises(OSError):
            await s._run_connection({'ok': False})
        self.assertEqual(phrases(s), ["And then I changed the title", "to the Key to Becoming."])

    async def test_drop_reconnects_and_keeps_text(self):
        s = system_with(FakeSession([message(interim="come holy spirit")], error=OSError("queda")),
                        FakeSession([message(final="Fill this place.")]))
        task = asyncio.create_task(s.transcribe())
        await asyncio.sleep(0.9)
        s.stop.set()
        s.drain_timeout = 0.1
        await asyncio.wait_for(task, 3)
        self.assertEqual(phrases(s), ["come holy spirit", "Fill this place."])
        self.assertEqual(s.stats['reconexoes'], 1)


    async def test_invented_text_never_reaches_the_screen(self):
        invented = '* **The "Why":** The "Why" is the most important part. It is the core of teaching'
        fluent = ("We can use a recursive function to generate all possible paths and count the valid "
                  "ones. To optimize, we can use memoization to store the results")
        s = system_with(FakeSession([
            message(interim="God is"), message(interim=invented), message(interim=fluent),
            message(interim="God is good"), message(final="God is good."), message(final=fluent)],
            error=OSError("fim")))
        with self.assertRaises(OSError):
            await s._run_connection({'ok': False})
        self.assertEqual(phrases(s), ["God is good."])

    async def test_skipped_translation_is_not_shown(self):
        s = system_with()
        s.translator.translate = mock.AsyncMock(side_effect=["", "Deus é bom."])
        worker = asyncio.create_task(s.translate_worker())
        for text in ("recursive function", "God is good."):
            s.phrases.put_nowait((text, 0))
            await asyncio.sleep(0.02)
        worker.cancel()
        self.assertEqual([s.pages.get_nowait()[0] for _ in range(s.pages.qsize())], ["Deus é bom."])


class ClearTest(unittest.IsolatedAsyncioTestCase):
    async def run_display(self, clear_after, talk):
        """Mostra uma legenda; o pregador fala por `talk` segundos e depois se cala."""
        s, shown = system_with(), []

        async def show(text):
            shown.append((text, time.monotonic()))
            return True
        s.show = show
        with mock.patch.object(main, 'CLEAR_AFTER', clear_after), \
                mock.patch.object(main, 'reading_time', lambda _: 0):
            worker = asyncio.create_task(s.display_worker())
            s.pages.put_nowait(("a", None))
            begin = time.monotonic()
            while time.monotonic() - begin < talk:
                s._interim("God is")
                await asyncio.sleep(0.05)
            await asyncio.sleep(1.3)
            s.pages.put_nowait(("b", None))
            await asyncio.sleep(0.1)
            worker.cancel()
        return [t for t, _ in shown], [round(at - begin, 1) for _, at in shown]

    async def test_clears_once_after_silence_and_shows_again(self):
        self.assertEqual((await self.run_display(0.5, 0))[0], ["a", "", "b"])

    async def test_waits_while_preacher_speaks(self):
        texts, times = await self.run_display(0.5, 1)
        self.assertEqual(texts, ["a", "", "b"])
        self.assertGreaterEqual(times[1], 1.4)

    async def test_zero_never_clears(self):
        self.assertEqual((await self.run_display(0, 0))[0], ["a", "b"])


class GateTest(unittest.TestCase):
    def test_fast_speech_passes(self):
        words = ("and " * 60).split()
        for level in (True, False):  # mesmo com o volume abaixo do limiar
            gate = SpeechGate()
            for i in range(1, len(words) + 1, 4):  # 4 palavras a cada 0,8s = 300 por minuto
                gate.heard(0.8, level)
                self.assertTrue(gate.interim(' '.join(words[:i])))
            self.assertTrue(gate.final(' '.join(words)))

    def test_burst_is_rejected_even_after_silence(self):
        gate = SpeechGate()
        gate.heard(30, False)
        self.assertFalse(gate.interim("word " * 20))


class TranslatorTest(unittest.IsolatedAsyncioTestCase):
    def translator(self, answers):
        self.asked = []

        async def generate(model, contents, config):
            self.asked.append((model, contents))
            delay, answer = answers[model]
            await asyncio.sleep(delay)
            if isinstance(answer, Exception):
                raise answer
            return NS(text=answer)
        return GeminiTranslator(NS(aio=NS(models=NS(generate_content=generate))), "a", "b")

    async def test_backup_only_when_needed(self):
        with mock.patch.object(gemini_engine, 'HEDGE_AFTER', 0.1):
            for a, b, expected, used in [((0, "A"), (0, "B"), "A", 1),
                                         ((1, "A"), (0, "B"), "B", 2),
                                         ((0.15, "A"), (1, "B"), "A", 2),
                                         ((0, OSError()), (0, "B"), "B", 2),
                                         ((0, None), (0, "B"), "B", 2)]:
                t = self.translator({"a": a, "b": b})
                begin = time.monotonic()
                self.assertEqual(await t.translate("x"), expected)
                self.assertLess(time.monotonic() - begin, 0.5)
                self.assertEqual(len(self.asked), used)

    async def test_skip_becomes_empty_and_leaves_no_context(self):
        t = self.translator({"a": (0, "[SKIP]"), "b": (0, "B")})
        self.assertEqual(await t.translate("recursive function"), "")
        self.assertEqual(len(t.context), 0)

    async def test_error_when_both_fail(self):
        with self.assertRaises(OSError):
            await self.translator({"a": (0, OSError()), "b": (0, OSError())}).translate("x")

    async def test_context_has_previous_phrases_only(self):
        t = self.translator({"a": (0, "A"), "b": (0, "B")})
        await t.translate("first")
        await t.translate("second")
        self.assertNotIn("Previous", self.asked[0][1])
        self.assertIn("first\n\nTranslate only this:\nsecond", self.asked[1][1])


class LeftoverTest(unittest.TestCase):
    def test_leftover_is_removed_until_the_final(self):
        for previous, first, later, expected in [
                ("with you tonight.", "tonight.", "tonight. Please open", "Please open"),
                ("to submit ourselves afresh to God.", "ourselves.", "ourselves and encouraged", "and encouraged"),
                ("and we pray for you", "we pray", "we pray that", "we pray that"),
                ("", "Hello", "Hello church", "Hello church")]:
            f = LeftoverFilter()
            f.final(previous)
            f.interim(first)
            self.assertEqual(f.interim(later), expected)

    def test_short_leftover_with_period_is_removed(self):
        f = LeftoverFilter()
        f.final("I can identify with him.")
        self.assertEqual(f.interim("him. But what"), "But what")
        f.final("But what happens to him.")
        self.assertEqual(f.interim("him and I"), "him and I")

    def test_symbols_only_are_rejected(self):
        self.assertFalse(SpeechGate().interim("③③③"))
        self.assertTrue(SpeechGate().interim("20%"))


if __name__ == "__main__":
    unittest.main()

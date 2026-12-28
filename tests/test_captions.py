import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from audio_input import Resampler
from captions import (PhraseCommitter, PhraseJoiner, ends_sentence, paginate, postprocess_biblical_references,
                      preprocess_biblical_references)

LONG = ("the holy spirit is moving in this place tonight and I want you to open your heart "
        "because god is going to touch every single person in this room and heal the sick")


def feed(committer, text):
    words = text.split()
    out = [committer.interim(' '.join(words[:i]), i * 0.3) for i in range(1, len(words) + 1)]
    return [c for c in out if c]


class CommitterTest(unittest.TestCase):
    def test_long_phrase_is_sent_once_and_complete(self):
        c = PhraseCommitter(max_words=12)
        chunks = feed(c, LONG) + [c.final(LONG)]
        self.assertGreater(len(chunks), 1)
        self.assertEqual(' '.join(chunks), LONG)

    def test_pause_commits_and_final_does_not_repeat(self):
        c = PhraseCommitter(pause_time=1.0)
        self.assertIsNone(c.interim("God is good", 0))
        self.assertIsNone(c.tick(0.5))
        self.assertEqual(c.tick(1.1), "God is good")
        self.assertIsNone(c.tick(5))
        self.assertIsNone(c.final("God is good."))

    def test_sentence_end_commits(self):
        c = PhraseCommitter()
        self.assertEqual(c.interim("God is so good. He is here", 0), "God is so good.")
        self.assertEqual(c.final("God is so good. He is here now."), "He is here now.")

    def test_revision_that_changes_word_count(self):
        c = PhraseCommitter()
        c.interim("some body here needs healing", 0)
        c.tick(2)
        self.assertEqual(c.final("somebody here needs healing right now"), "right now")

    def test_flush_returns_what_was_missing(self):
        c = PhraseCommitter()
        c.interim("come holy spirit", 0)
        self.assertEqual(c.flush(), "come holy spirit")
        self.assertIsNone(c.flush())


class JoinerTest(unittest.TestCase):
    def test_fragment_waits_for_the_rest(self):
        j = PhraseJoiner()
        self.assertIsNone(j.add("And I", 0))
        j.speaking(1)
        self.assertIsNone(j.tick(2))
        self.assertEqual(j.add("believe in this story of the", 2.2), ("And I believe in this story", 0))
        self.assertEqual(j.tick(4), ("of the", 2.2))

    def test_nothing_waits_forever(self):
        j = PhraseJoiner()
        j.add("Then", 0)
        for now in (1, 2, 3, 4):
            j.speaking(now)
            self.assertIsNone(j.tick(now))
        j.speaking(5)
        self.assertEqual(j.tick(5), ("Then", 0))
        self.assertIsNone(j.tick(9))

    def test_short_complete_sentence_goes_at_once(self):
        self.assertEqual(PhraseJoiner().add("Amen.", 0), ("Amen.", 0))


class AbbreviationTest(unittest.TestCase):
    def test_abbreviation_does_not_end_the_phrase(self):
        c = PhraseCommitter(max_words=15, pause_time=1.0)
        self.assertIsNone(c.interim("he says he is from St. Louis and his", 0))
        self.assertIsNone(c.interim("I asked Mr. Johnson to pray", 0))

    def test_real_end_still_counts(self):
        for word in ("him.", 'me."', "first.", "I.", "lost.", "Why?"):
            self.assertTrue(ends_sentence(word), word)
        for word in ("St.", "Dr.", '"Mrs.', "J."):
            self.assertFalse(ends_sentence(word), word)

    def test_pause_after_abbreviation_waits_for_the_name(self):
        j = PhraseJoiner()
        self.assertEqual(j.add("This leader also told me from St.", 0)[0], "This leader also told me")
        self.assertEqual(j.add("Louis he was there.", 1)[0], "from St. Louis he was there.")


class TextTest(unittest.TestCase):
    def test_pagination_keeps_everything(self):
        pages = paginate(LONG * 2)
        self.assertEqual(' '.join(' '.join(pages).split()), LONG * 2)
        self.assertTrue(all(len(p.split('\n')) <= 2 for p in pages))

    def test_references(self):
        for text, expected in [("John three sixteen", "John 3:16"),
                               ("Romans eight twenty eight says", "Romans 8:28 says"),
                               ("Psalm twenty-three four", "Psalm 23:4"),
                               ("the numbers are good", "the numbers are good")]:
            self.assertEqual(preprocess_biblical_references(text), expected)
        self.assertEqual(postprocess_biblical_references("em Romans 8:28"), "em Romanos 8:28")


class ResamplerTest(unittest.TestCase):
    def tone(self, rate, freq, channels=1):
        t = np.arange(rate) / rate
        s = (10000 * np.sin(2 * np.pi * freq * t)).astype(np.int16)
        s = np.repeat(s, channels)
        r = Resampler(rate, channels)
        size = 1000 * channels
        return np.concatenate([r.process(s[i:i + size].tobytes()) for i in range(0, len(s), size)])

    def test_voice_passes_without_clicks_between_chunks(self):
        for rate, channels in [(48000, 2), (44100, 1), (16000, 1)]:
            out = self.tone(rate, 1000, channels)
            self.assertAlmostEqual(len(out), 16000, delta=2)
            spectrum = np.abs(np.fft.rfft(out[500:15500] * np.hanning(15000))) ** 2
            peak = spectrum.argmax()
            self.assertAlmostEqual(peak * 16000 / 15000, 1000, delta=2)
            self.assertLess(1 - spectrum[peak - 5:peak + 6].sum() / spectrum.sum(), 1e-3)

    def test_picks_one_channel(self):
        stereo = np.column_stack([np.full(1600, 1000), np.full(1600, 3000)]).astype(np.int16)
        for pick, expected in [(0, 2000), (1, 1000), (2, 3000)]:
            out = Resampler(16000, 2, pick).process(stereo.tobytes())
            self.assertTrue((out == expected).all())

    def test_above_8khz_is_removed(self):
        self.assertLess(np.abs(self.tone(48000, 12000)[500:]).max(), 200)


if __name__ == "__main__":
    unittest.main()

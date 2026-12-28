"""Lógica de legendas, sem áudio nem rede: quando fechar uma frase e como paginá-la."""
import re
import textwrap

SENTENCE_END = ('.', '?', '!')
CLAUSE_END = (',', ';', ':')
CONJUNCTIONS = {'and', 'but', 'because', 'so', 'when', 'if', 'that', 'which', 'who', 'or', 'then', 'while'}

# As últimas palavras de um resultado parcial ainda costumam mudar
UNSTABLE_WORDS = 2
MIN_SENTENCE_WORDS = 3


# "St. Louis", "Dr. King", "J. R. Smith": o ponto não termina a frase
_ABBREVIATION = re.compile(r"\W*(?:(?:st|dr|mr|mrs|ms|rev|prof)\.|(?-i:[A-HJ-Z])\.)", re.IGNORECASE)


def _norm(word):
    return re.sub(r"[^\w']", '', word).lower()


def is_abbreviation(word):
    return bool(_ABBREVIATION.fullmatch(word))


def ends_sentence(word):
    return word.rstrip('"\'”’)').endswith(SENTENCE_END) and not is_abbreviation(word)


class PhraseCommitter:
    """
    Recebe os resultados parciais e finais da transcrição e devolve cada trecho
    para tradução uma única vez, sem repetir o que já foi enviado.
    """

    def __init__(self, max_words=15, pause_time=1.0):
        self.max_words = max_words
        self.pause_time = pause_time
        self._reset()

    def _reset(self):
        self._words = []
        self._sent = []
        self._last_change = None

    def _offset(self, words):
        """
        Onde termina, em `words`, o que já foi enviado. O reconhecedor pode juntar
        ou separar palavras ao revisar o texto, então procura as últimas enviadas
        por perto em vez de confiar só na contagem.
        """
        n = len(self._sent)
        if n == 0:
            return 0
        tail = [_norm(w) for w in self._sent[-3:]]
        normalized = [_norm(w) for w in words]
        for size in range(len(tail), 0, -1):
            for shift in (0, -1, 1, -2, 2, -3, 3):
                end = n + shift
                if end - size >= 0 and end <= len(words) and normalized[end - size:end] == tail[-size:]:
                    return end
        return min(n, len(words))

    def _commit(self, start, end):
        chunk = self._words[start:end]
        self._sent = self._words[:end]
        return ' '.join(chunk)

    def _find_cut(self, pending):
        """Quantas palavras de `pending` já podem ser enviadas (0 = esperar)."""
        stable = len(pending) - UNSTABLE_WORDS

        for i in range(stable, MIN_SENTENCE_WORDS - 1, -1):
            if ends_sentence(pending[i - 1]):
                return i

        if stable < self.max_words:
            return 0

        # Frase longa: corta na vírgula ou conjunção para não quebrar a ideia
        minimum = max(MIN_SENTENCE_WORDS, self.max_words // 2)
        for i in range(stable, minimum - 1, -1):
            if pending[i - 1].endswith(CLAUSE_END):
                return i
        for i in range(stable, minimum - 1, -1):
            if _norm(pending[i]) in CONJUNCTIONS:
                return i
        return stable if stable >= self.max_words * 1.5 else 0

    def interim(self, text, now):
        words = text.split()
        if [_norm(w) for w in words] != [_norm(w) for w in self._words]:
            self._last_change = now
        self._words = words
        start = self._offset(words)
        cut = self._find_cut(words[start:])
        return self._commit(start, start + cut) if cut else None

    def tick(self, now):
        """Fecha a frase quando o texto parou de mudar, ou seja, o pregador pausou."""
        if self._last_change is None or now - self._last_change < self.pause_time:
            return None
        self._last_change = None
        start = self._offset(self._words)
        return self._commit(start, len(self._words)) or None

    def final(self, text):
        self._words = text.split()
        chunk = self._commit(self._offset(self._words), len(self._words))
        self._reset()
        return chunk or None

    def flush(self):
        """Devolve o que faltava enviar quando a conexão termina sem resultado final."""
        return self.final(' '.join(self._words))


DANGLING = set("a an the to of and or but in on at for with from by that which who is are was were "
               "my your his her our their this so if when because as i we he she they".split())


class PhraseJoiner:
    """
    Segura pedaços curtos ("to", "And I") para traduzi-los junto com o que vem depois.
    Devolve (texto, quando o primeiro pedaço chegou) ou None.
    """

    def __init__(self, min_words=5, wait=1.5, limit=5):
        self.min_words, self.wait, self.limit = min_words, wait, limit
        self._held = ''
        self._since = self._deadline = None

    def add(self, text, now):
        since = self._since if self._held else now
        words = f"{self._held} {text}".split()
        cut = len(words)
        while cut and (is_abbreviation(words[cut - 1]) or words[cut - 1].lower() in DANGLING):
            cut -= 1
        if cut < self.min_words and not (cut and ends_sentence(words[cut - 1])):
            cut = 0
        self._held = ' '.join(words[cut:])
        self._since = since if cut == 0 else now
        self._deadline = now + self.wait
        return (' '.join(words[:cut]), since) if cut else None

    def speaking(self, now):
        """O pregador continua falando: espera o próximo trecho, até o limite."""
        if self._held:
            self._deadline = min(max(self._deadline, now + self.wait), self._since + self.limit)

    def tick(self, now):
        return self.flush() if self._held and now >= self._deadline else None

    def flush(self):
        held, self._held = self._held, ''
        return (held, self._since) if held else None


def paginate(text, max_chars_per_line=55, max_lines=2):
    """Divide o texto em telas. Nada é descartado."""
    lines = textwrap.wrap(' '.join(text.split()), max_chars_per_line)
    return ['\n'.join(lines[i:i + max_lines]) for i in range(0, len(lines), max_lines)]


def reading_time(page, chars_per_second=20, minimum=1.2):
    return max(minimum, len(page) / chars_per_second)


# --- Referências bíblicas ---------------------------------------------------

UNITS = {w: i for i, w in enumerate(
    'one two three four five six seven eight nine ten eleven twelve thirteen fourteen '
    'fifteen sixteen seventeen eighteen nineteen'.split(), start=1)}
TENS = {w: i * 10 for i, w in enumerate(
    'twenty thirty forty fifty sixty seventy eighty ninety'.split(), start=2)}

BOOKS = {
    'Genesis': 'Gênesis', 'Exodus': 'Êxodo', 'Leviticus': 'Levítico', 'Numbers': 'Números',
    'Deuteronomy': 'Deuteronômio', 'Joshua': 'Josué', 'Judges': 'Juízes', 'Ruth': 'Rute',
    'Samuel': 'Samuel', 'Kings': 'Reis', 'Chronicles': 'Crônicas', 'Ezra': 'Esdras',
    'Nehemiah': 'Neemias', 'Esther': 'Ester', 'Job': 'Jó', 'Psalms': 'Salmos', 'Psalm': 'Salmo',
    'Proverbs': 'Provérbios', 'Ecclesiastes': 'Eclesiastes', 'Isaiah': 'Isaías',
    'Jeremiah': 'Jeremias', 'Lamentations': 'Lamentações', 'Ezekiel': 'Ezequiel',
    'Daniel': 'Daniel', 'Hosea': 'Oseias', 'Joel': 'Joel', 'Amos': 'Amós', 'Obadiah': 'Obadias',
    'Jonah': 'Jonas', 'Micah': 'Miqueias', 'Nahum': 'Naum', 'Habakkuk': 'Habacuque',
    'Zephaniah': 'Sofonias', 'Haggai': 'Ageu', 'Zechariah': 'Zacarias', 'Malachi': 'Malaquias',
    'Matthew': 'Mateus', 'Mark': 'Marcos', 'Luke': 'Lucas', 'John': 'João', 'Acts': 'Atos',
    'Romans': 'Romanos', 'Corinthians': 'Coríntios', 'Galatians': 'Gálatas',
    'Ephesians': 'Efésios', 'Philippians': 'Filipenses', 'Colossians': 'Colossenses',
    'Thessalonians': 'Tessalonicenses', 'Timothy': 'Timóteo', 'Titus': 'Tito',
    'Philemon': 'Filemom', 'Hebrews': 'Hebreus', 'James': 'Tiago', 'Peter': 'Pedro',
    'Jude': 'Judas', 'Revelation': 'Apocalipse',
}

_units = '|'.join(sorted(UNITS, key=len, reverse=True))
_digits = '|'.join(list(UNITS)[:9])
_tens = '|'.join(TENS)
_number = rf'(?:(?:{_tens})[ -](?:{_digits})|{_tens}|{_units}|\d+)'
_REFERENCE = re.compile(rf"\b({'|'.join(BOOKS)})\s+({_number})\s+({_number})\b", re.IGNORECASE)
_TRANSLATED = re.compile(rf"\b({'|'.join(BOOKS)})\s+(\d+:\d+)\b", re.IGNORECASE)


def words_to_number(text):
    if text.isdigit():
        return int(text)
    return sum(TENS.get(w) or UNITS[w] for w in re.split(r'[ -]', text.lower()))


def preprocess_biblical_references(text):
    """'Romans eight twenty eight' -> 'Romans 8:28'"""
    return _REFERENCE.sub(
        lambda m: f'{m[1].title()} {words_to_number(m[2])}:{words_to_number(m[3])}', text)


def postprocess_biblical_references(text):
    """Traduz nomes de livros que a tradução deixou em inglês."""
    return _TRANSLATED.sub(lambda m: f'{BOOKS[m[1].title()]} {m[2]}', text)

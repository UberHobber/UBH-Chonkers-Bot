# Native Stuff
import html,re,threading
from collections import Counter
from typing import Any

"""
Language-aware statistics and vocabulary for one subtitle track's cues: what
subtitle_track_stats and subtitle_terms hold. Used at ingest (Classes.Get_Native_Subtitles) and by
build_subtitle_stats.py for backfills and recomputes.

Tokenizers load lazily, on the first track that needs them, so importing this module costs
nothing: Main.py imports Classes but never analyzes a track, and never loads the ~260 MB Japanese
dictionary.

- ja: fugashi + unidic-lite (MeCab). Tokens are every word except punctuation, symbols and
  whitespace; terms are content words (nouns, verbs, adjectives, na-adjectives; not numbers or
  auxiliaries) in dictionary form, so 言った and 言う count as one term. OOV = the share of tokens
  the dictionary doesn't know.
- everything else: a Unicode word regex (letters, with inner apostrophes). Terms are lowercased
  words of 2+ letters, minus a stopword list for en and id. OOV (en, id only) = the share of words
  wordfreq doesn't list.

The glossary's dictionary terms (modules/SubtitleGlossary.py, Glossary.dictionary) fill the
tokenizers' gaps. unidic splits names (ぺこら -> ぺ|こら, ホロライブ -> ホロ|ライブ, and ころね
even across its edge: ころ|ねと), and MeCab user dictionaries need a compile tool the wheels don't
ship, so for 'ja' terms of 3+ characters are cut out of the text before tagging and counted as one
known noun each; shorter ones are joined when the tagger splits them on their edges. Elsewhere a
dictionary term counts as a known word for the OOV rate.

Bump STATS_METHOD whenever a change here changes the numbers, so build_subtitle_stats.py knows
which rows to recompute.
"""

STATS_METHOD = 2
_MAX_JOIN = 4

_TAG = re.compile(r"\[[^\]]*\]")
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")
_CHAR = re.compile(r"[^\W_]")

_JA_SKIP_POS = {"補助記号","記号","空白"}
_JA_TERM_POS = {"名詞","動詞","形容詞","形状詞"}
_JA_NON_TERM_POS2 = {"非自立可能","数詞"}
_OOV_LANGUAGES = {"en","id"}

_STOPWORDS = {
    "en": set("""a about after again all also am an and any are as at be been before being but by can could did do does doing
don't down for from get got had has have having he her here him his how i i'm if in into is it it's its just know like me
more my no not now of oh off ok okay on one only or other our out over really right said say see she so some than that
that's the their them then there they this to too up us very was we well were what when where which who why will with
would yeah yes you you're your um uh""".split()),
    "id": set("""ada adalah agar aja akan aku apa atau bahwa banget belum bisa buat dalam dan dari deh di dia dong engga enggak
gak ga gitu gue habis harus ini itu iya jadi juga kalau kamu kan karena ke kita kok lagi lah loh lu mau masih memang mereka
nah nanti nya oke pada para saja sama saya sekarang sih sudah tapi tau tidak udah untuk wah ya yang yah""".split()),
}

_lock = threading.Lock()
_tagger = None
_wordlists:dict[str,frozenset[str]] = {}

def _ja_tagger():
    global _tagger
    with _lock:
        if _tagger is None:
            import fugashi
            _tagger = fugashi.Tagger()
        return _tagger

def _wordlist(language:str) -> frozenset[str]:
    with _lock:
        if language not in _wordlists:
            from wordfreq import get_frequency_dict
            _wordlists[language] = frozenset(get_frequency_dict(language))
        return _wordlists[language]

def clean(text:str) -> str:
    """Cue text as spoken: HTML entities unescaped (&gt;&gt; is YouTube's speaker-change marker,
    in older tracks stored escaped), sound tags such as [Music] or [拍手] and >> removed."""
    return _TAG.sub(" ",html.unescape(text)).replace(">>"," ")

def speech_ms(cues:list[dict[str,Any]]) -> int:
    """Total time covered by cues, overlaps counted once."""
    total = 0
    end = -1
    for start_ms,end_ms in sorted((c["start_ms"],c["end_ms"]) for c in cues):
        if end_ms <= end:
            continue
        total += end_ms - max(start_ms,end)
        end = end_ms
    return total

def _segments(text:str,presegment:'re.Pattern|None'):
    """Splits text into (piece, is_dictionary_term) around the dictionary terms the regex finds."""
    if presegment is None:
        yield text,False
        return
    last = 0
    for m in presegment.finditer(text):
        if m.start() > last:
            yield text[last:m.start()],False
        yield m.group(0),True
        last = m.end()
    if last < len(text):
        yield text[last:],False

def _ja_words(tagger,text:str,dictionary:frozenset[str]):
    """Tagger output as (surface, pos1, pos2, base, is_unk), with runs of up to _MAX_JOIN tokens
    whose text is a dictionary term joined into one known noun."""
    words = list(tagger(text))
    i = 0
    while i < len(words):
        span = min(len(words),i + _MAX_JOIN) if dictionary else i
        for j in range(span,i,-1):
            joined = "".join(w.surface for w in words[i:j])
            if joined in dictionary:
                yield joined,"名詞","固有名詞",joined,False
                i = j
                break
        else:
            w = words[i]
            yield w.surface,w.feature.pos1,w.feature.pos2,w.feature.orthBase or w.surface,bool(w.is_unk)
            i += 1

def analyze(cues:list[dict[str,Any]],language:str,duration_s:float|None,dictionary:'tuple[frozenset[str],re.Pattern|None]|None'=None) -> tuple[dict[str,Any],Counter]:
    """
    Statistics and term counts for one track.

    :param cues: The track's {start_ms, end_ms, text} cues (corrected text, if there's a glossary).
    :param language: subtitle_tracks.language (primary subtag).
    :param duration_s: The video's length in seconds, if known (for the coverage %).
    :param dictionary: Glossary.dictionary(channel_id, language) for this track, if any.
    :return: (a subtitle_track_stats row without track_id or glossary_hash, Counter of term -> uses).
    """
    tokens = chars = unknown = 0
    terms:Counter = Counter()
    dict_terms,presegment = dictionary if dictionary is not None else (frozenset(),None)
    if language == "ja":
        tagger = _ja_tagger()
        for cue in cues:
            text = clean(cue["text"])
            chars += len(_CHAR.findall(text))
            for piece,is_term in _segments(text,presegment):
                if is_term:
                    tokens += 1
                    terms[piece] += 1
                    continue
                for surface,pos1,pos2,base,is_unk in _ja_words(tagger,piece,dict_terms):
                    if pos1 in _JA_SKIP_POS:
                        continue
                    tokens += 1
                    unknown += is_unk
                    if pos1 in _JA_TERM_POS and pos2 not in _JA_NON_TERM_POS2:
                        terms[base] += 1
    else:
        known = _wordlist(language) if language in _OOV_LANGUAGES else None
        stopwords = _STOPWORDS.get(language,set())
        for cue in cues:
            text = clean(cue["text"])
            chars += len(_CHAR.findall(text))
            for word in _WORD.findall(text):
                lower = word.lower().replace("’","'")
                tokens += 1
                if known is not None and lower not in known and lower not in dict_terms:
                    unknown += 1
                if len(lower) >= 2 and lower not in stopwords:
                    terms[lower] += 1
    spoken = speech_ms(cues)
    oov_tracked = language == "ja" or language in _OOV_LANGUAGES
    stats = {
        "stats_method": STATS_METHOD,
        "cue_count": len(cues),
        "speech_ms": spoken,
        "duration_s": int(duration_s) if duration_s else None,
        "speech_coverage_pct": round(100.0 * spoken / (duration_s * 1000),2) if duration_s else None,
        "tokens": tokens,
        "chars": chars,
        "oov_pct": round(100.0 * unknown / tokens,2) if oov_tracked and tokens else None,
        "tokens_per_speech_min": round(tokens / (spoken / 60000),2) if spoken else None,
    }
    return stats,terms

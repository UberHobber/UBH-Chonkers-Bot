# Native Stuff
import re
from dataclasses import dataclass,field
from typing import Any

"""
The subtitle glossary (subtitle_glossary, subtitle_corrections; see sql/subtitle_glossary.sql):
correct terms and the rules that fix YouTube's consistent mis-hearings in caption text.

One glossary feeds two things:
- Corrections: replace rules rewrite a wrong form (cronie -> Kronii) in the stored cue text;
  drop rules remove cues that are pure ASR noise (a music hallucination such as "Heat. Heat.").
  The S3 JSON stays YouTube's raw transcript, so any correction can be redone or undone from it.
- The tokenizer dictionary: terms with in_dictionary keep their tokens whole when
  modules/SubtitleText.py counts them (ぺこら, ホロライブ), and count as known words for the
  out-of-vocabulary rate.

Everything here is pure Python on rows already read: load() reads the two small tables, and the
Glossary it returns is applied in memory, at ingest (Classes.Get_Native_Subtitles) and on the PC
(subtitle_glossary.py, build_subtitle_stats.py).

glossary_hash identifies the glossary's content (everything that changes corrected text or
tokenization; not notes or dates). subtitle_tracks.glossary_hash and
subtitle_track_stats.glossary_hash record which glossary a track's text and stats were made
with, so the maintenance scripts know what to redo after an edit, however it was made.
"""

# Languages written without spaces between words: patterns match anywhere in the text there,
# and as whole words elsewhere.
_NO_SPACE_LANGUAGES = {"ja","zh"}
# Terms at least this long are marked in the text before tokenizing (see SubtitleText); shorter
# ones only when the tokenizer already splits them on their edges, since a 2-character kana
# name is too often part of another word.
DICTIONARY_PRESEGMENT_MIN_CHARS = 3

_HASH_SQL = """
    SELECT left(md5(coalesce(string_agg(x, E'\\n' ORDER BY x), '')), 12) FROM (
        SELECT concat_ws(E'\\t', 'g', g.term_id, g.language, g.channel_id, g.term, g.in_dictionary) AS x
        FROM public.subtitle_glossary g
        UNION ALL
        SELECT concat_ws(E'\\t', 'r', r.rule_id, r.action, r.term_id, r.language, r.channel_id, r.pattern, r.is_regex)
        FROM public.subtitle_corrections r WHERE r.enabled
    ) s
"""

@dataclass
class Rule:
    rule_id:int
    action:str            # 'replace' or 'drop'
    language:str
    channel_id:str|None
    pattern:str
    is_regex:bool
    term:str|None         # the replacement (the glossary term); None for drop
    regex:re.Pattern = field(init=False,repr=False)

    def __post_init__(self):
        self.regex = compile_pattern(self.pattern,self.is_regex,self.language,self.action)

def compile_pattern(pattern:str,is_regex:bool,language:str,action:str="replace") -> re.Pattern:
    """
    A rule's regex. Plain patterns are case-insensitive, any run of spaces in them matches any
    whitespace, and outside Japanese/Chinese they match whole words only, with an optional
    possessive 's after them (so "crony" also fixes "crony's"). Regex patterns are used as written
    (case-sensitive unless they say (?i)), so they can be as narrow as needed.

    Drop rules always match the whole cue (after SubtitleText.clean and trimming), never part of
    one, so they can't cut words out of real speech.
    """
    if is_regex:
        body = pattern
        flags = 0
    else:
        body = r"\s+".join(re.escape(part) for part in pattern.split())
        flags = re.IGNORECASE
        if action == "replace" and language not in _NO_SPACE_LANGUAGES:
            body = rf"(?<![\w'’]){body}(?:['’]s)?(?![\w'’])"
    if action == "drop":
        body = rf"\s*(?:{body})\s*"
    return re.compile(body,flags)

class Glossary:
    def __init__(self,hash_:str,terms:list[dict[str,Any]],rules:list[Rule]):
        self.hash = hash_
        self.terms = terms
        self.rules = rules
        self._rule_cache:dict[tuple[str|None,str],tuple[list[Rule],list[Rule]]] = {}
        self._dict_cache:dict[tuple[str|None,str],tuple[frozenset[str],re.Pattern|None]] = {}

    @staticmethod
    def _applies(language:str|None,channel_id:str|None,track_language:str,track_channel:str|None) -> bool:
        return (language is None or language == track_language) and (channel_id is None or channel_id == track_channel)

    def rules_for(self,channel_id:str|None,language:str) -> tuple[list[Rule],list[Rule]]:
        """(replace rules, drop rules) for one track: global and that channel's, of its language.
        Longer patterns first, so "holla council" wins over a rule for "holla" alone."""
        key = (channel_id,language)
        if key not in self._rule_cache:
            rules = [r for r in self.rules if self._applies(r.language,r.channel_id,language,channel_id)]
            rules.sort(key=lambda r: (r.channel_id is None,-len(r.pattern),r.rule_id))
            self._rule_cache[key] = ([r for r in rules if r.action == "replace"],[r for r in rules if r.action == "drop"])
        return self._rule_cache[key]

    def dictionary(self,channel_id:str|None,language:str) -> tuple[frozenset[str],re.Pattern|None]:
        """
        The tokenizer dictionary for one track: (every in_dictionary term, a regex matching the
        ones long enough to mark in the text before tokenizing). Terms are as written for 'ja'
        and lowercased elsewhere (the word tokenizer lowercases).
        """
        key = (channel_id,language)
        if key not in self._dict_cache:
            terms = {t["term"] for t in self.terms
                     if t["in_dictionary"] and self._applies(t["language"],t["channel_id"],language,channel_id)}
            if language not in _NO_SPACE_LANGUAGES:
                terms = {t.lower() for t in terms}
            long_terms = sorted((t for t in terms if len(t) >= DICTIONARY_PRESEGMENT_MIN_CHARS),key=lambda t: (-len(t),t))
            regex = re.compile("|".join(map(re.escape,long_terms))) if long_terms and language in _NO_SPACE_LANGUAGES else None
            self._dict_cache[key] = (frozenset(terms),regex)
        return self._dict_cache[key]

    def correct(self,cues:list[dict[str,Any]],channel_id:str|None,language:str) -> tuple[list[dict[str,Any]],dict[int,int],int]:
        """
        Applies the track's rules to its raw cues.

        :param cues: Raw {seq, start_ms, end_ms, text} cues (as parsed / as on S3).
        :return: (corrected cues -- new dicts; dropped cues left out, seq kept as it was, so the
            rows line up with the raw ones --, {rule_id: cues it changed or dropped}, cues
            changed or dropped in all; subtitle_tracks.corrected_cues).
        """
        from modules.SubtitleText import clean
        replace,drop = self.rules_for(channel_id,language)
        if not replace and not drop:
            return [dict(c) for c in cues],{},0
        hits:dict[int,int] = {}
        out:list[dict[str,Any]] = []
        changed = 0
        for cue in cues:
            text = cue["text"]
            if drop:
                spoken = clean(text).strip()
                rule = next((r for r in drop if r.regex.fullmatch(spoken)),None)
                if rule is not None:
                    hits[rule.rule_id] = hits.get(rule.rule_id,0) + 1
                    changed += 1
                    continue
            for rule in replace:
                new = rule.regex.sub(lambda m,term=rule.term: _replacement(m.group(0),term),text)
                if new != text:
                    hits[rule.rule_id] = hits.get(rule.rule_id,0) + 1
                    text = new
            changed += text != cue["text"]
            out.append({**cue,"text":text})
        return out,hits,changed

def _replacement(matched:str,term:str) -> str:
    """The glossary term, keeping a possessive the match had ("rainy's" -> "Reine's")."""
    for suffix in ("'s","’s"):
        if matched.lower().endswith(suffix) and not term.lower().endswith(suffix):
            return term + suffix
    return term

def current_hash(cursor) -> str:
    cursor.execute(_HASH_SQL)
    return cursor.fetchone()[0]

def load(cursor) -> Glossary:
    """Reads the glossary and its enabled rules. Raises if the tables don't exist (callers that
    must not fail, such as ingest, catch that and store text uncorrected)."""
    hash_ = current_hash(cursor)
    cursor.execute("SELECT term_id, language, channel_id, term, in_dictionary FROM public.subtitle_glossary")
    terms = [dict(zip(("term_id","language","channel_id","term","in_dictionary"),row)) for row in cursor.fetchall()]
    by_id = {t["term_id"]:t["term"] for t in terms}
    cursor.execute("""SELECT rule_id, action, language, channel_id, pattern, is_regex, term_id
                      FROM public.subtitle_corrections WHERE enabled ORDER BY rule_id""")
    rules = [Rule(rule_id,action,language,channel_id,pattern,is_regex,by_id.get(term_id))
             for rule_id,action,language,channel_id,pattern,is_regex,term_id in cursor.fetchall()]
    return Glossary(hash_,terms,rules)

class GlossaryCache:
    """
    Keeps one Glossary for a long run (the subtitle pass), re-reading it only when its hash
    changes, so an edit made mid-pass applies from the next video on. Never raises: if the
    tables can't be read the run carries on uncorrected (get() returns None) and says so once.
    """
    def __init__(self,logger=None):
        self._glossary:Glossary|None = None
        self._logger = logger
        self._warned = False

    def get(self,cursor) -> Glossary|None:
        cursor.execute("SAVEPOINT glossary")
        try:
            hash_ = current_hash(cursor)
            if self._glossary is None or self._glossary.hash != hash_:
                self._glossary = load(cursor)
            cursor.execute("RELEASE SAVEPOINT glossary")
            return self._glossary
        except Exception as e:
            cursor.execute("ROLLBACK TO SAVEPOINT glossary")
            if not self._warned and self._logger is not None:
                self._logger.warning(f"Subtitle glossary unavailable ({type(e).__name__}: {e}); storing caption text uncorrected. Not repeated this run.")
                self._warned = True
            return None

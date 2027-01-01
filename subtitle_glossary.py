# Native Stuff
import argparse,csv,os,random,re,sys,time
from collections import Counter,defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.append(os.getcwd())

# Third Party
import psycopg2.extras

# Other Project Files
import modules.Settings as CFG
import modules.Database as DB
import modules.SubtitleGlossary as SG
from build_subtitle_stats import s3_client,fetch_raw_cues

"""
Maintenance script (permanent, run on the PC): edits the subtitle glossary and applies its
corrections to stored caption text. See modules/SubtitleGlossary.py for what the glossary does and
sql/subtitle_glossary.sql for the tables.

    python subtitle_glossary.py export [DIR]           glossary -> DIR/subtitle_glossary.csv and DIR/subtitle_corrections.csv
    python subtitle_glossary.py import [DIR] [--prune] [--yes]
                                                       those files -> the glossary (shows the changes; writes only with --yes)
    python subtitle_glossary.py check [filters]        dry run of every enabled rule on the raw text (S3) of native tracks
    python subtitle_glossary.py apply [filters] [--yes]
                                                       re-derive stored text for tracks made with another glossary
                                                       (shows the writes it would make; writes only with --yes)
    python subtitle_glossary.py facts [--channel NAME] [--refresh]
                                                       talents' fan names, nicknames, greetings and catchphrases from
                                                       fan wikis -> DIR/talent_facts.json (used by review)
    python subtitle_glossary.py review [options]       suggest new rules and terms: rare words in the captions,
                                                       judged by local models (Ollama) -> DIR/review_<hash>.csv

    filters: --channel NAME (channel_directory.name), --language xx, --rule ID (check only), --limit N
             (N tracks, picked at random)

DIR defaults to CHONKERS_DATA_DIR/subtitle_glossary. The glossary is content, not code, so it lives in
the database, and the CSVs are a working copy for editing in a spreadsheet:

- subtitle_glossary.csv: term, language (blank = every language), channel (blank = everyone),
  kind (name, fan_term, game, slang, other), reading, in_dictionary, note.
- subtitle_corrections.csv: pattern, action (replace, drop), term (for replace: the glossary term it
  becomes, matched by text, the most specific language/channel first), language, channel,
  is_regex, enabled, note. Plain patterns are case-insensitive whole words (any substring in
  Japanese) and also fix a possessive 's; regex patterns are used as written. Drop rules match
  whole cues only. Turning a rule off (enabled false) and applying restores the raw text it changed.

Import matches rows on (language, channel, term) and (language, channel, pattern) and updates them
in place; rows missing from the files are kept unless --prune.

Check reads each in-scope track's raw cue JSON from S3 (never subtitle_cues), applies the rules in
memory and reports, per rule, the cues and tracks it would change with sample before/after lines;
the full sample list goes to DIR/check_<hash>.csv. Run it after every edit, before apply. A rule that
hits real speech gets narrowed (a channel, a regex) or switched off.

Apply works on native 'ok' tracks whose glossary_hash differs from the current glossary. Each is
re-derived from its raw S3 JSON and compared with what the database holds:
- nothing to change, and nothing changed before (corrected_cues 0): only the track's glossary_hash
  is updated, in batches; its cues aren't read
- otherwise, and always for a track never corrected (no glossary_hash: e.g. a pre-2026-12 track
  that was classified later, whose stored rows can still hold HTML entities such as &gt;&gt;), its
  cue rows are read (a primary-key range) and only the differing rows are written.
One transaction per track, safe while the subtitle pass runs, and safe to stop and re-run. A big
apply (thousands of rewritten tracks) is heavy on the database server's disk: run it with the fan
on. Then run build_subtitle_stats.py, which recomputes stats and vocabulary with the glossary.

Facts reads each talent's page on the fan wikis in FACT_WIKIS (hololive.wiki, then the Virtual
YouTuber fandom wiki) through their MediaWiki API, one request a second, and keeps: full names, fan
names, nicknames, greetings and catchphrases, in DIR/talent_facts.json (the raw page text in
DIR/talent_wiki/, so re-runs only fetch talents without a saved page; --refresh fetches all again).
Pages are found by the talent's full name from the glossary, then by search; a wrong or missing
match is fixed by editing that talent's "pages" in the JSON and re-running. It also writes
DIR/facts_suggestions.csv: fan names and nicknames that aren't glossary terms yet, as glossary rows
to pick from (rough: check each before pasting).

Review finds words for the glossary; it changes nothing. It reads no caption text from the database:
1. Candidates come from build_subtitle_stats.py's local term cache (its last run's per-track term
   counts; tracks fetched since aren't in it): native en, ja and id tracks, wrong-language tracks
   left out, words used --min-uses times in --min-tracks videos that are rare in ordinary language
   (wordfreq Zipf < 3; Japanese: 3+ characters, katakana or unknown to wordfreq) and not already
   settled -- glossary terms and their words, rule patterns, talent names, nicknames, and
   DIR/review_ignore.csv (word, language, note: words you've judged fine but don't want in the
   glossary). Ranked by uses x the top talent's share squared (mis-hearings cluster on one talent,
   everyday words don't), doubled when the spelling is close to a known term
   (l/r, c/k, v/b... treated as alike).
2. Sample lines: the tracks that use each word most, read from S3, with the current corrections.
3. Each local model (--models, Ollama at OLLAMA_HOST, default localhost:11434; thinking on) is given
   the word, its samples, the known terms and the talent's wiki facts (if talent_facts.json exists),
   and judges every word: fix (with the correct form), correct or unsure. One model at a time, since two
   26-27B models don't fit in a 24 GB GPU together; about 15 s per word per model (300 words, the
   default, take about 2.5 hours). Answers are
   cached in DIR/review_answers.jsonl, so a stopped review resumes and a repeat costs nothing.
4. The sheet, DIR/review_<hash>.csv, lists "fix: both agree" first (in the pilot those were nearly
   always right), then fixes only one model made or where they differ, unsure, and words both call
   correct. Each row has a ready glossary_row and/or rule_row to paste into the two CSVs (the rule
   is limited to the top talent when they have 60%+ of the uses; blank its channel to apply it to
   everyone), plus sample lines with links. Nothing is added until you paste rows, import and check.
   A fix whose rule would also change correct text (in Japanese a pattern matches inside words:
   ちゃま -> はあちゃま would rewrite every はあちゃま) gets no rule_row, only a warning; import
   refuses such a rule too.
"""

DEFAULT_DIR = os.path.join(CFG.DATA_DIRECTORY,"subtitle_glossary")
GLOSSARY_FIELDS = ["term","language","channel","kind","reading","in_dictionary","note"]
CORRECTION_FIELDS = ["pattern","action","term","language","channel","is_regex","enabled","note"]
SAMPLES_PER_RULE = 25
SAMPLES_SHOWN = 3
FETCH_THREADS = 16
STAMP_BATCH = 1000

# ---- helpers ---------------------------------------------------------------------------------

def _channels(cursor) -> tuple[dict[str,str],dict[str,str]]:
    cursor.execute("SELECT user_id, name FROM public.channel_directory")
    rows = cursor.fetchall()
    return {u:n for u,n in rows},{n.lower():u for u,n in rows}

def _bool(value:str,default:bool) -> bool:
    value = (value or "").strip().lower()
    if not value:
        return default
    if value in ("true","t","yes","y","1"):
        return True
    if value in ("false","f","no","n","0"):
        return False
    raise ValueError(f"not a true/false value: {value!r}")

def _blank(value:str|None) -> str|None:
    value = (value or "").strip()
    return value or None

def _raw(track:dict,s3) -> list[dict]:
    """A track's raw cues, as the parser made them, from its S3 JSON."""
    return [{"seq":c["seq"],"start_ms":c["start_ms"],"end_ms":c["end_ms"],"text":c["text"]} for c in fetch_raw_cues(s3,track)]

def _tracks(cursor,args,stale_hash:str|None=None) -> list[dict]:
    query = """
        SELECT t.track_id, t.video_id, t.channel_id, t.kind, t.language, t.s3_key, t.glossary_hash, t.corrected_cues,
               cd.db_suffix, cd.name
        FROM public.subtitle_tracks t JOIN public.channel_directory cd ON cd.user_id = t.channel_id
        WHERE t.kind = 'native' AND t.status = 'ok' AND t.s3_key IS NOT NULL
    """
    values:list = []
    if args.channel:
        query += " AND lower(cd.name) = lower(%s)"
        values.append(args.channel)
    if args.language:
        query += " AND t.language = %s"
        values.append(args.language)
    if stale_hash is not None:
        query += " AND t.glossary_hash IS DISTINCT FROM %s"
        values.append(stale_hash)
    cursor.execute(query,values)
    columns = [d[0] for d in cursor.description]
    tracks = [dict(zip(columns,row)) for row in cursor.fetchall()]
    random.Random(0).shuffle(tracks)
    return tracks[:args.limit] if args.limit else tracks

def _scan(tracks:list[dict],glossary:SG.Glossary,handle) -> None:
    """Fetches tracks' raw cues from S3 on a thread pool and hands each (track, raw cues) to
    handle() in this thread, with progress lines."""
    s3 = s3_client()
    started = time.time()
    errors = 0
    with ThreadPoolExecutor(max_workers=FETCH_THREADS) as pool:
        for chunk_start in range(0,len(tracks),200):
            chunk = tracks[chunk_start:chunk_start + 200]
            futures = [(t,pool.submit(_raw,t,s3)) for t in chunk]
            for track,future in futures:
                try:
                    raw = future.result()
                except Exception as e:
                    errors += 1
                    if errors <= 20:
                        print(f"  track {track['track_id']} ({track['s3_key']}): {type(e).__name__}: {e}",flush=True)
                    continue
                handle(track,raw)
            done = chunk_start + len(chunk)
            rate = done / max(time.time() - started,0.001)
            print(f"  {done:,}/{len(tracks):,} track(s) ({rate:.0f}/s, ~{(len(tracks) - done) / rate / 60:.0f} min left), {errors:,} error(s)",flush=True)

def _plan(track:dict,raw:list[dict],derived:list[dict]) -> tuple[bool,int]:
    """
    (whether the track's stored cues must be read and rewritten, its new corrected_cues: derived
    cues that differ from the raw ones, changed or dropped). Only the hash needs updating when
    nothing differs now and the stored rows are known to be raw: corrected before with a glossary
    that changed nothing. A track never corrected (no glossary_hash) is always read and compared:
    its rows may predate the parser's HTML unescaping (rows copied from the pre-2026-12 table).
    """
    by_seq = {c["seq"]:c["text"] for c in derived}
    diff = sum(1 for c in raw if by_seq.get(c["seq"]) != c["text"])
    if diff or track["glossary_hash"] is None:
        return True,diff
    return track["corrected_cues"] != 0,0

# ---- export / import -------------------------------------------------------------------------

def cmd_export(args) -> None:
    folder = args.dir or DEFAULT_DIR
    os.makedirs(folder,exist_ok=True)
    db = DB.PostgresClass()
    names,_ = _channels(db.cursor)
    db.cursor.execute("""SELECT term, language, channel_id, kind, reading, in_dictionary, note FROM public.subtitle_glossary
                         ORDER BY language NULLS FIRST, channel_id NULLS FIRST, kind, term""")
    glossary_rows = db.cursor.fetchall()
    db.cursor.execute("""SELECT r.pattern, r.action, g.term, r.language, r.channel_id, r.is_regex, r.enabled, r.note
                         FROM public.subtitle_corrections r LEFT JOIN public.subtitle_glossary g ON g.term_id = r.term_id
                         ORDER BY r.language, r.channel_id NULLS FIRST, r.action, lower(r.pattern)""")
    correction_rows = db.cursor.fetchall()
    db.database.commit()
    with open(os.path.join(folder,"subtitle_glossary.csv"),"w",encoding="utf-8-sig",newline="") as f:
        writer = csv.writer(f)
        writer.writerow(GLOSSARY_FIELDS)
        for term,language,channel_id,kind,reading,in_dictionary,note in glossary_rows:
            writer.writerow([term,language or "",names.get(channel_id,"") if channel_id else "",kind,reading or "",
                             str(in_dictionary).lower(),note or ""])
    with open(os.path.join(folder,"subtitle_corrections.csv"),"w",encoding="utf-8-sig",newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CORRECTION_FIELDS)
        for pattern,action,term,language,channel_id,is_regex,enabled,note in correction_rows:
            writer.writerow([pattern,action,term or "",language,names.get(channel_id,"") if channel_id else "",
                             str(is_regex).lower(),str(enabled).lower(),note or ""])
    print(f"Exported {len(glossary_rows):,} term(s) and {len(correction_rows):,} rule(s) to {folder}.")
    db.Close()

def _read_csv(path:str,fields:list[str]) -> list[dict[str,str]]:
    with open(path,encoding="utf-8-sig",newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in fields if c not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(f"{path}: missing column(s) {', '.join(missing)}")
        return [row for row in reader if any((v or "").strip() for v in row.values())]

def rule_breaks(pattern:str,is_regex:bool,language:str,term:str,others:list[str]) -> list[str]:
    """
    Correct text a replace rule would change: its own term (in Japanese a pattern matches inside
    words, so ちゃま -> はあちゃま would turn every はあちゃま into はあはあちゃま) and the other
    glossary terms given. Empty when the rule is safe that way.
    """
    regex = SG.compile_pattern(pattern,is_regex,language,"replace")
    hits = []
    for text in [term] + [t for t in others if t != term]:
        if regex.sub(lambda m: SG._replacement(m.group(0),term),text) != text:
            hits.append(text)
    return hits

def cmd_import(args) -> None:
    folder = args.dir or DEFAULT_DIR
    glossary_csv = _read_csv(os.path.join(folder,"subtitle_glossary.csv"),GLOSSARY_FIELDS)
    corrections_csv = _read_csv(os.path.join(folder,"subtitle_corrections.csv"),CORRECTION_FIELDS)
    db = DB.PostgresClass()
    cursor = db.cursor
    _,ids = _channels(cursor)
    problems:list[str] = []

    def channel(value:str,line:str) -> str|None:
        value = _blank(value)
        if value is None:
            return None
        if value.lower() not in ids:
            problems.append(f"{line}: unknown channel {value!r}")
        return ids.get(value.lower())

    terms = {}
    for i,row in enumerate(glossary_csv,start=2):
        line = f"subtitle_glossary.csv line {i}"
        try:
            key = (_blank(row["language"]),channel(row["channel"],line),row["term"].strip())
            if not key[2]:
                problems.append(f"{line}: empty term")
                continue
            if key in terms:
                problems.append(f"{line}: duplicate of an earlier row")
            terms[key] = {"kind":_blank(row["kind"]) or "other","reading":_blank(row["reading"]),
                          "in_dictionary":_bool(row["in_dictionary"],True),"note":_blank(row["note"])}
        except ValueError as e:
            problems.append(f"{line}: {e}")

    rules = {}
    for i,row in enumerate(corrections_csv,start=2):
        line = f"subtitle_corrections.csv line {i}"
        try:
            language = _blank(row["language"])
            if language is None:
                problems.append(f"{line}: a rule needs a language")
                continue
            key = (language,channel(row["channel"],line),row["pattern"].strip())
            action = _blank(row["action"]) or "replace"
            is_regex = _bool(row["is_regex"],False)
            SG.compile_pattern(key[2],is_regex,language,action)
            term = _blank(row["term"])
            if action == "replace":
                # The most specific glossary row with that text: same channel, then everyone; same
                # language, then every language.
                candidates = [k for k in terms if k[2] == term and k[0] in (language,None) and k[1] in (key[1],None)]
                candidates.sort(key=lambda k: (k[1] is None,k[0] is None))
                if not candidates:
                    problems.append(f"{line}: term {term!r} isn't in subtitle_glossary.csv for that language/channel")
                    continue
                term_key = candidates[0]
            elif action == "drop":
                term_key = None
            else:
                problems.append(f"{line}: action must be replace or drop")
                continue
            if key in rules:
                problems.append(f"{line}: duplicate of an earlier row")
            rules[key] = {"action":action,"term_key":term_key,"is_regex":is_regex,
                          "enabled":_bool(row["enabled"],True),"note":_blank(row["note"])}
        except (ValueError,re.error) as e:
            problems.append(f"{line}: {e}")
    # A replace rule must not change correct text: its own term, or another glossary term it
    # applies to (same language or every language; same channel or everyone).
    for (language,channel_id,pattern),rule in rules.items():
        if rule["action"] != "replace" or not rule["enabled"]:
            continue
        others = [k[2] for k in terms if k[0] in (language,None) and (k[1] is None or channel_id is None or k[1] == channel_id)]
        broken = rule_breaks(pattern,rule["is_regex"],language,rule["term_key"][2],others)
        if broken:
            problems.append(f"subtitle_corrections.csv rule {pattern!r} -> {rule['term_key'][2]!r} [{language}] would also change "
                            f"correct text: {', '.join(map(repr,broken[:3]))}. Use a longer pattern, or a regex that excludes it")
    if problems:
        print("Nothing imported:\n  " + "\n  ".join(problems))
        sys.exit(1)

    cursor.execute("SELECT term_id, language, channel_id, term, kind, reading, in_dictionary, note FROM public.subtitle_glossary")
    current_terms = {(l,c,t):{"term_id":i,"kind":k,"reading":r,"in_dictionary":d,"note":n} for i,l,c,t,k,r,d,n in cursor.fetchall()}
    cursor.execute("""SELECT r.rule_id, r.language, r.channel_id, r.pattern, r.action, g.language, g.channel_id, g.term,
                             r.is_regex, r.enabled, r.note
                      FROM public.subtitle_corrections r LEFT JOIN public.subtitle_glossary g ON g.term_id = r.term_id""")
    current_rules = {(l,c,p):{"rule_id":i,"action":a,"term_key":(gl,gc,gt) if gt is not None else None,"is_regex":x,"enabled":e,"note":n}
                     for i,l,c,p,a,gl,gc,gt,x,e,n in cursor.fetchall()}

    def strip(d:dict,drop:str) -> dict:
        return {k:v for k,v in d.items() if k != drop}
    term_adds = [k for k in terms if k not in current_terms]
    term_changes = [k for k in terms if k in current_terms and strip(current_terms[k],"term_id") != terms[k]]
    term_removes = [k for k in current_terms if k not in terms] if args.prune else []
    rule_adds = [k for k in rules if k not in current_rules]
    rule_changes = [k for k in rules if k in current_rules and strip(current_rules[k],"rule_id") != rules[k]]
    rule_removes = [k for k in current_rules if k not in rules] if args.prune else []
    kept_terms = [k for k in current_terms if k not in terms and not args.prune]
    kept_rules = [k for k in current_rules if k not in rules and not args.prune]
    print(f"Terms: {len(term_adds):,} new, {len(term_changes):,} changed, {len(term_removes):,} removed"
          + (f", {len(kept_terms):,} not in the file (kept; --prune removes them)" if kept_terms else "") + ".")
    print(f"Rules: {len(rule_adds):,} new, {len(rule_changes):,} changed, {len(rule_removes):,} removed"
          + (f", {len(kept_rules):,} not in the file (kept; --prune removes them)" if kept_rules else "") + ".")
    for label,keys in (("+ term",term_adds),("~ term",term_changes),("- term",term_removes),
                       ("+ rule",rule_adds),("~ rule",rule_changes),("- rule",rule_removes)):
        for k in keys[:15]:
            print(f"  {label} {k[2]!r} ({k[0] or 'any language'}, {'channel ' + k[1] if k[1] else 'everyone'})")
        if len(keys) > 15:
            print(f"  {label} ... and {len(keys) - 15:,} more")
    if not any((term_adds,term_changes,term_removes,rule_adds,rule_changes,rule_removes)):
        print("Nothing to change.")
        db.Close()
        return
    if not args.yes:
        print("Dry run: nothing written. Re-run with --yes to import.")
        db.database.rollback()
        db.Close()
        return

    if term_removes:
        blocked = [k for k in term_removes for r in rules.values() if r["term_key"] == k]
        if blocked:
            raise SystemExit(f"Can't remove term(s) still used by a rule: {sorted({k[2] for k in blocked})}")
    for k in rule_removes:
        cursor.execute("DELETE FROM public.subtitle_corrections WHERE rule_id = %s",(current_rules[k]["rule_id"],))
    for k in term_removes:
        cursor.execute("DELETE FROM public.subtitle_glossary WHERE term_id = %s",(current_terms[k]["term_id"],))
    term_ids = {k:v["term_id"] for k,v in current_terms.items() if k not in term_removes}
    for k in term_adds + term_changes:
        v = terms[k]
        cursor.execute("""INSERT INTO public.subtitle_glossary (language, channel_id, term, kind, reading, in_dictionary, note)
                          VALUES (%s, %s, %s, %s, %s, %s, %s)
                          ON CONFLICT (language, channel_id, term) DO UPDATE SET kind = EXCLUDED.kind, reading = EXCLUDED.reading,
                              in_dictionary = EXCLUDED.in_dictionary, note = EXCLUDED.note
                          RETURNING term_id""",(k[0],k[1],k[2],v["kind"],v["reading"],v["in_dictionary"],v["note"]))
        term_ids[k] = cursor.fetchone()[0]
    for k in rule_adds + rule_changes:
        v = rules[k]
        cursor.execute("""INSERT INTO public.subtitle_corrections (language, channel_id, pattern, action, term_id, is_regex, enabled, note)
                          VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                          ON CONFLICT (language, channel_id, pattern) DO UPDATE SET action = EXCLUDED.action,
                              term_id = EXCLUDED.term_id, is_regex = EXCLUDED.is_regex, enabled = EXCLUDED.enabled, note = EXCLUDED.note""",
                       (k[0],k[1],k[2],v["action"],term_ids[v["term_key"]] if v["term_key"] else None,v["is_regex"],v["enabled"],v["note"]))
    db.database.commit()
    print(f"Imported. Glossary is now {SG.current_hash(cursor)}. Next: check, then apply.")
    db.database.commit()
    db.Close()

# ---- check / apply ---------------------------------------------------------------------------

def _rule_label(rule:SG.Rule,names:dict[str,str]) -> str:
    scope = f"{rule.language}, {names.get(rule.channel_id,rule.channel_id) if rule.channel_id else 'everyone'}"
    target = f"-> {rule.term}" if rule.action == "replace" else "(drop cue)"
    return f"#{rule.rule_id} {'regex ' if rule.is_regex else ''}{rule.pattern!r} {target} [{scope}]"

def cmd_check(args) -> None:
    db = DB.PostgresClass()
    names,_ = _channels(db.cursor)
    glossary = SG.load(db.cursor)
    if args.rule:
        glossary = SG.Glossary(glossary.hash,glossary.terms,[r for r in glossary.rules if r.rule_id == args.rule])
        if not glossary.rules:
            raise SystemExit(f"No enabled rule #{args.rule}.")
    scopes = {(r.language,r.channel_id) for r in glossary.rules}
    tracks = [t for t in _tracks(db.cursor,args)
              if any(language == t["language"] and channel in (None,t["channel_id"]) for language,channel in scopes)]
    db.database.commit()
    print(f"Glossary {glossary.hash}: {len(glossary.rules):,} enabled rule(s). Checking {len(tracks):,} native track(s) in their scope (raw text from S3).")
    cue_hits:Counter = Counter()
    track_hits:Counter = Counter()
    samples:dict[int,list] = defaultdict(list)
    tally = {"tracks":0,"stamp":0,"sync":0,"cues":0}

    def handle(track,raw):
        derived,hits,_ = glossary.correct(raw,track["channel_id"],track["language"])
        tally["tracks"] += 1
        if track["glossary_hash"] != glossary.hash:
            sync,diff = _plan(track,raw,derived)
            if sync:
                tally["sync"] += 1
                tally["cues"] += diff
            else:
                tally["stamp"] += 1
        if not hits:
            return
        by_seq = {c["seq"]:c["text"] for c in derived}
        for rule_id,n in hits.items():
            cue_hits[rule_id] += n
            track_hits[rule_id] += 1
        rules_by_id = {r.rule_id:r for r in glossary.rules}
        for cue in raw:
            after = by_seq.get(cue["seq"])
            if after == cue["text"]:
                continue
            for rule_id in hits:
                rule = rules_by_id[rule_id]
                single,one_hit,_ = SG.Glossary(glossary.hash,[],[rule]).correct([cue],track["channel_id"],track["language"])
                if one_hit and len(samples[rule_id]) < SAMPLES_PER_RULE:
                    samples[rule_id].append((track["name"],f"https://youtu.be/{track['video_id']}?t={cue['start_ms'] // 1000}",
                                             cue["text"].replace("\n"," "),single[0]["text"].replace("\n"," ") if single else "(dropped)"))
    _scan(tracks,glossary,handle)

    print()
    for rule in sorted(glossary.rules,key=lambda r: -cue_hits[r.rule_id]):
        print(f"{_rule_label(rule,names)}: {cue_hits[rule.rule_id]:,} cue(s) in {track_hits[rule.rule_id]:,} track(s)")
        for name,url,before,after in samples[rule.rule_id][:SAMPLES_SHOWN]:
            print(f"    {name} {url}\n      {before[:110]}\n    → {after[:110]}")
    folder = args.dir or DEFAULT_DIR
    os.makedirs(folder,exist_ok=True)
    path = os.path.join(folder,f"check_{glossary.hash}.csv")
    with open(path,"w",encoding="utf-8-sig",newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["rule_id","rule","cues","tracks","talent","link","before","after"])
        for rule in glossary.rules:
            for name,url,before,after in samples[rule.rule_id] or [("","","","")]:
                writer.writerow([rule.rule_id,_rule_label(rule,names),cue_hits[rule.rule_id],track_hits[rule.rule_id],name,url,before,after])
    print(f"\nSamples: {path}")
    if not args.rule:
        print(f"Apply would, on these {tally['tracks']:,} track(s): stamp {tally['stamp']:,} without reading their cues, "
              f"and rewrite ~{tally['cues']:,} cue row(s) in {tally['sync']:,} track(s).")
    db.Close()

def cmd_apply(args) -> None:
    db = DB.PostgresClass()
    cursor = db.cursor
    glossary = SG.load(cursor)
    tracks = _tracks(cursor,args,stale_hash=glossary.hash)
    db.database.commit()
    mode = "Applying" if args.yes else "Dry run (nothing written; --yes applies)"
    print(f"{mode}: glossary {glossary.hash}, {len(tracks):,} native track(s) made with another glossary.")
    tally = {"stamped":0,"synced":0,"rows":0,"skipped":0}
    pending:list[tuple[int,str|None]] = []

    def flush_stamps():
        if not pending or not args.yes:
            pending.clear()
            return
        psycopg2.extras.execute_values(cursor,
            """UPDATE public.subtitle_tracks t SET glossary_hash = v.new_hash, corrected_cues = 0
               FROM (VALUES %s) AS v(track_id, old_hash, new_hash)
               WHERE t.track_id = v.track_id AND t.glossary_hash IS NOT DISTINCT FROM v.old_hash""",
            [(track_id,old_hash,glossary.hash) for track_id,old_hash in pending],
            template="(%s::int4, %s::text, %s::text)",page_size=STAMP_BATCH)
        db.database.commit()
        pending.clear()

    def handle(track,raw):
        derived,_,_ = glossary.correct(raw,track["channel_id"],track["language"])
        sync,diff = _plan(track,raw,derived)
        if not sync:
            tally["stamped"] += 1
            pending.append((track["track_id"],track["glossary_hash"]))
            if len(pending) >= STAMP_BATCH:
                flush_stamps()
            return
        if not args.yes:
            tally["synced"] += 1
            tally["rows"] += diff
            return
        cursor.execute("""SELECT 1 FROM public.subtitle_tracks
                          WHERE track_id = %s AND kind = 'native' AND status = 'ok' AND glossary_hash IS NOT DISTINCT FROM %s
                          FOR UPDATE""",(track["track_id"],track["glossary_hash"]))
        if cursor.fetchone() is None:
            # Changed since it was listed (re-fetched, or applied by another run): leave it.
            db.database.rollback()
            tally["skipped"] += 1
            return
        stored = DB.GetTrackCues(cursor,track["track_id"])
        written = DB.SyncTrackCues(cursor,track["track_id"],stored,derived)
        cursor.execute("UPDATE public.subtitle_tracks SET glossary_hash = %s, corrected_cues = %s WHERE track_id = %s",
                       (glossary.hash,diff,track["track_id"]))
        db.database.commit()
        tally["synced"] += 1
        tally["rows"] += written

    _scan(tracks,glossary,handle)
    flush_stamps()
    if args.yes:
        print(f"Done: {tally['stamped']:,} track(s) stamped, {tally['synced']:,} rewritten ({tally['rows']:,} cue row(s) written), "
              f"{tally['skipped']:,} skipped (changed meanwhile). Next: build_subtitle_stats.py.")
    else:
        print(f"Would stamp {tally['stamped']:,} track(s) and rewrite {tally['synced']:,} (~{tally['rows']:,} cue row(s) differ from raw; "
              f"tracks corrected before are read and compared, so the real count can be lower).")
    db.Close()

# ---- facts -----------------------------------------------------------------------------------

# Fan wikis with a MediaWiki API, in order of preference for each field.
FACT_WIKIS = [
    ("hololive.wiki","https://hololive.wiki/w/api.php"),
    ("fandom","https://virtualyoutuber.fandom.com/api.php"),
]
_WIKI_AGENT = "subtitle-glossary-facts/1.0"
_WIKI_DELAY = 1.0            # seconds between requests: be gentle with volunteer-run wikis
_wiki_last = [0.0]

def _wiki_get(api:str,**params) -> dict:
    import json,urllib.parse,urllib.request
    wait = _wiki_last[0] + _WIKI_DELAY - time.time()
    if wait > 0:
        time.sleep(wait)
    params.update(format="json",formatversion="2")
    request = urllib.request.Request(f"{api}?{urllib.parse.urlencode(params)}",headers={"User-Agent":_WIKI_AGENT})
    try:
        with urllib.request.urlopen(request,timeout=30) as response:
            return json.load(response)
    finally:
        _wiki_last[0] = time.time()

def _wiki_page(api:str,title:str) -> tuple[str,str]|None:
    """(resolved title, wikitext) of a page with a talent infobox, or None."""
    data = _wiki_get(api,action="parse",page=title,prop="wikitext",redirects="1")
    if "parse" not in data:
        return None
    text = data["parse"]["wikitext"]
    if not re.search(r"\{\{\s*(Infobox VTuber|Character)\s*\n",text):
        return None
    return data["parse"]["title"],text

def _wiki_clean(text:str) -> str:
    """Wikitext -> plain text, good enough for short infobox values and bullet lines."""
    text = re.sub(r"<ref[^>/]*/>|<ref[^>]*>.*?</ref>","",text,flags=re.S)
    for _ in range(3):
        text = re.sub(r"\{\{[^{}]*\}\}","",text)
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]",r"\1",text)
    text = re.sub(r"\[https?://\S+\s+([^\]]*)\]",r"\1",text)
    text = re.sub(r"\[https?://\S+\]","",text)
    text = re.sub(r"<br\s*/?>","\n",text)
    text = re.sub(r"<[^>]+>|'{2,}","",text)
    return re.sub(r"[ \t]+"," ",text).strip()

def _wiki_field(text:str,*names:str) -> list[str]:
    """An infobox field's values (split on line breaks), first name that has any."""
    for name in names:
        m = re.search(rf"^\s*\|\s*{re.escape(name)}\s*=(.*)$",text,re.M)
        if m:
            values = [re.sub(r"\s*\((?:by|with) [^)]*\)","",v).strip(" ,") for v in _wiki_clean(m.group(1)).split("\n")]
            values = [v for v in values if v]
            if values:
                return values
    return []

def _wiki_section(text:str,*titles:str) -> list[str]:
    """The bullet lines of a section (plain text, the explanation after ' - ' cut off)."""
    for title in titles:
        m = re.search(rf"\n=+\s*{re.escape(title)}\s*=+[ \t]*\n(.*?)(?=\n=+[^=\n]+=+[ \t]*\n|\Z)",text,re.S)
        if m:
            lines = []
            for line in m.group(1).splitlines():
                if line.startswith("*"):
                    line = re.split(r"\s+[-–—:]\s+",_wiki_clean(line.lstrip("*").strip()),maxsplit=1)[0]
                    if line:
                        lines.append(line[:100])
            if lines:
                return lines
    return []

def _wiki_facts(pages:dict[str,str]) -> dict:
    """The facts the review uses, from each wiki's page text (hololive.wiki first)."""
    hw,fd = pages.get("hololive.wiki",""),pages.get("fandom","")
    def merged(*lists) -> list[str]:
        seen,out = set(),[]
        for values in lists:
            for v in values:
                for part in re.split(r"[、,]\s*",v) if not re.search(r"\(",v) else [v]:
                    part = part.strip()
                    if part and part.casefold() not in seen:
                        seen.add(part.casefold())
                        out.append(part)
        return out
    greetings = []
    box = re.search(r"\{\{Streaming Information Box(.*?)\n\}\}",hw,re.S)
    if box:
        params = dict(re.findall(r"\|\s*([^=|]+?)\s*=\s*([^|]*)",box.group(1)))
        for key,value in params.items():
            m = re.fullmatch(r"S (Greetings|Introduction|Farewell)( \d+)? Lines",key)
            if m and value.strip():
                romaji = params.get(key.replace("Lines","Romaji"),"").strip()
                greetings.append(_wiki_clean(value)[:80] + (f" ({_wiki_clean(romaji)[:80]})" if romaji else ""))
    fans = ""
    m = re.search(r"\n=+\s*Fans\s*=+[ \t]*\n(.*?)(?=\n=|\Z)",hw,re.S)
    if m:
        first = re.split(r"(?<=[.!?])\s",_wiki_clean(m.group(1).split("\n\n")[0]),maxsplit=1)[0]
        fans = first[:200]
    return {
        "japanese_name":(_wiki_field(hw,"Japanese Name") or _wiki_field(fd,"original_name") or [""])[0],
        "english_name":(_wiki_field(hw,"English Name") or _wiki_field(fd,"title1") or [""])[0],
        "fan_names":merged(_wiki_field(hw,"Fan Name"),_wiki_field(fd,"fan_name")),
        "fans":fans,
        "nicknames":merged(_wiki_field(hw,"Japanese Nicknames"),_wiki_field(hw,"English Nicknames"),
                           _wiki_field(hw,"Indonesian Nicknames"),_wiki_section(hw,"Nicknames/Other Names","Nicknames"),
                           _wiki_field(fd,"nick_name")),
        "greetings":greetings,
        "catchphrases":merged(_wiki_section(hw,"Catchphrases")),
    }

def _facts_block(facts:dict|None,name:str) -> str:
    """The talent's facts as a few prompt lines (lists capped, so the prompt stays short)."""
    if not facts:
        return ""
    lines = [f"About {name}, from fan wikis (these spellings are correct):"]
    names = ", ".join(x for x in (facts.get("english_name"),facts.get("japanese_name")) if x)
    if names:
        lines.append(f"- full name: {names}")
    for label,key,cap in (("fan name","fan_names",4),("nicknames","nicknames",14),("greetings","greetings",4),("catchphrases","catchphrases",6)):
        if facts.get(key):
            lines.append(f"- {label}: " + "; ".join(facts[key][:cap]))
    if facts.get("fans"):
        lines.append(f"- fans: {facts['fans']}")
    return "\n".join(lines) if len(lines) > 1 else ""

def cmd_facts(args) -> None:
    import json
    folder = args.dir or DEFAULT_DIR
    raw_folder = os.path.join(folder,"talent_wiki")
    os.makedirs(raw_folder,exist_ok=True)
    path = os.path.join(folder,"talent_facts.json")
    old = {}
    if os.path.exists(path):
        with open(path,encoding="utf-8") as f:
            old = json.load(f)
    db = DB.PostgresClass()
    db.cursor.execute("SELECT user_id, name, db_suffix FROM public.channel_directory WHERE channel_type = 'talent' ORDER BY name")
    talents = db.cursor.fetchall()
    glossary = SG.load(db.cursor)
    # Latin name forms per talent from the seed glossary (notes "talent name (X)"), to find their pages.
    db.cursor.execute("SELECT term, note FROM public.subtitle_glossary WHERE kind = 'name' AND note LIKE 'talent name (%%)'")
    latin_names = defaultdict(list)
    for term,note in db.cursor.fetchall():
        if re.fullmatch(r"[A-Za-z][\w .'’+-]*",term):
            latin_names[note[len("talent name ("):-1]].append(term)
    db.database.commit()
    db.Close()
    if args.channel:
        talents = [t for t in talents if t[1].casefold() == args.channel.casefold()]
        if not talents:
            raise SystemExit(f"No talent channel {args.channel!r}.")
    found = missing = 0
    for user_id,name,db_suffix in talents:
        entry = old.get(name,{}) if not args.refresh else {}
        pages = dict(entry.get("pages",{}))   # wiki -> page title; edit the file to fix a wrong match
        texts = {}
        fetched_now = False
        for wiki,api in FACT_WIKIS:
            raw_path = os.path.join(raw_folder,f"{wiki}_{db_suffix}.txt")
            if not args.refresh and os.path.exists(raw_path) and pages.get(wiki):
                with open(raw_path,encoding="utf-8") as f:
                    texts[wiki] = f.read()
                continue
            result = None
            try:
                if pages.get(wiki):
                    result = _wiki_page(api,pages[wiki])
                # The page another wiki already found is usually titled the same (search alone picks
                # namesakes: another "Kira" or "Sora").
                for title in dict.fromkeys(pages.values()):
                    if result:
                        break
                    result = _wiki_page(api,title)
                names = sorted(set(latin_names.get(name,[])),key=lambda t: (-len(t.split()),-len(t)))
                for title in [t for t in names if " " in t][:3]:
                    if result:
                        break
                    result = _wiki_page(api,title)
                for query in ([names[0]] if names else []) + [name]:
                    if result:
                        break
                    hits = _wiki_get(api,action="query",list="search",srsearch=query,srlimit="5",srnamespace="0")
                    for hit in hits.get("query",{}).get("search",[]):
                        if "/" in hit["title"]:
                            continue
                        page = _wiki_page(api,hit["title"])
                        if page is None:
                            continue
                        heading = " ".join(_wiki_field(page[1],"English Name","title1","nick_name","English Nicknames") + [page[0]]).casefold()
                        if any(tok.startswith(name.casefold()) for tok in re.findall(r"\w+",heading)) \
                                or any(n.casefold() in heading for n in names):
                            result = page
                            break
            except Exception as e:
                print(f"  {name} ({wiki}): {type(e).__name__}: {e}",flush=True)
            if result:
                fetched_now = True
                pages[wiki] = result[0]
                texts[wiki] = result[1]
                with open(raw_path,"w",encoding="utf-8") as f:
                    f.write(result[1])
            else:
                pages.pop(wiki,None)
        facts = _wiki_facts(texts)
        old[name] = {"pages":pages,"fetched":time.strftime("%Y-%m-%d") if fetched_now else entry.get("fetched"),**facts}
        if texts:
            found += 1
            print(f"  {name}: " + ", ".join(f"{w} '{t}'" for w,t in pages.items())
                  + (f"; fans {', '.join(facts['fan_names'][:2])}" if facts["fan_names"] else "") + f"; {len(facts['nicknames'])} nickname(s)",flush=True)
        else:
            missing += 1
            print(f"  {name}: no page found (add \"pages\": {{\"hololive.wiki\": \"<title>\"}} to its entry and re-run)",flush=True)
    with open(path,"w",encoding="utf-8") as f:
        json.dump(old,f,ensure_ascii=False,indent=1)
    # Fan names and nicknames that aren't glossary terms yet, as rows to consider.
    known = {t["term"].casefold() for t in glossary.terms}
    suggestions = []
    for name,facts in old.items():
        for kind,values in (("fan_term",facts.get("fan_names",[])),("name",facts.get("nicknames",[]))):
            for value in values:
                term = re.sub(r"\s*\([^)]*\)","",value).strip()
                if not term or term.casefold() in known or len(term) > 40:
                    continue
                language = "ja" if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]",term) else ""
                suggestions.append([term,language,name,kind,"","true",f"wiki ({name})"])
    suggestions_path = os.path.join(folder,"facts_suggestions.csv")
    with open(suggestions_path,"w",encoding="utf-8-sig",newline="") as f:
        writer = csv.writer(f)
        writer.writerow(GLOSSARY_FIELDS)
        writer.writerows(suggestions)
    print(f"\n{found:,} talent(s) with facts, {missing:,} without. Facts: {path}\n"
          f"{len(suggestions):,} fan name(s)/nickname(s) not in the glossary, as glossary rows to pick from: {suggestions_path}")

# ---- review ----------------------------------------------------------------------------------

REVIEW_MODELS = "qwen3.8:27b,gemma4:26b"
REVIEW_LANGUAGES = {"en":"English","ja":"Japanese","id":"Indonesian"}
REVIEW_MAX_ZIPF = 3.0        # wordfreq Zipf below this = rare in ordinary language
REVIEW_SAMPLES = 3
REVIEW_NEAR = 0.8            # spelling similarity that counts as "sounds like a known term"
REVIEW_SCOPE_SHARE = 0.6     # a suggested rule is limited to the top talent when they have this share of uses
_REVIEW_SCHEMA = {
    "type":"object",
    "properties":{
        "verdict":{"type":"string","enum":["fix","correct","unsure"]},
        "fix":{"type":"string"},
        "pattern":{"type":"string"},
        "kind":{"type":"string","enum":["name","fan_term","game","slang","other"]},
        "reason":{"type":"string"},
    },
    "required":["verdict","fix","pattern","kind","reason"],
}
_REVIEW_SYSTEM = """You review YouTube's automatic captions of Hololive VTuber streams.
A word appears often in a talent's captions but is rare in ordinary {language}. Decide whether it is a
mis-hearing by YouTube's speech recognition, using the sample lines (the word is marked «like this»).

Answer in JSON:
- verdict "fix": the captions are wrong; the speaker said a different word or name (often a talent
  name, nickname, fan term or game term). fix = the correct form, spelled the way the community
  writes it. pattern = the wrong form exactly as the captions write it: the word, or a 2-3 word phrase
  if the mis-hearing spans words (e.g. "hol life" for hololive).
- verdict "correct": the word is right as written (a real name, fan term, game term, slang, an
  ordinary word, or another language). fix = "" and pattern = "".
- verdict "unsure": the samples don't show which. fix and pattern may hold your best guess.
kind: what the correct term is: name, fan_term, game, slang or other.
reason: one short sentence.

Say "fix" only when the samples support it. The known terms below, and the talent's fan name,
nicknames, greetings and catchphrases from fan wikis when given, are correct spellings; a fix is
often one of them, but doesn't have to be. A word that is one of them, or a plural or possessive of
one, is "correct" unless it's misspelled (then "fix" to the wiki's spelling)."""

def _ollama(url:str,model:str,system:str,prompt:str,think:bool=True) -> dict:
    """One structured answer. think=False is the fallback: a model sometimes spends its whole
    answer on thinking and returns empty content, and at temperature 0 a plain retry does the same."""
    import json,urllib.request
    body = {"model":model,"stream":False,"think":think,"format":_REVIEW_SCHEMA,"keep_alive":"15m",
            "options":{"temperature":0,"num_ctx":16384},
            "messages":[{"role":"system","content":system},{"role":"user","content":prompt}]}
    request = urllib.request.Request(f"{url}/api/chat",json.dumps(body).encode(),{"Content-Type":"application/json"})
    with urllib.request.urlopen(request,timeout=900) as response:
        answer = json.loads(json.load(response)["message"]["content"])
    if answer.get("verdict") not in ("fix","correct","unsure"):
        raise ValueError(f"no verdict in {answer!r}")
    return answer

def _loose(word:str) -> str:
    """A spelling that ignores the usual mis-hearing swaps (l/r, c/k, v/b...) and doubled letters;
    kana as katakana."""
    word = "".join(chr(ord(ch) + 0x60) if "ぁ" <= ch <= "ゖ" else ch for ch in word.casefold())
    for a,b in (("ph","f"),("ck","k"),("c","k"),("q","k"),("v","b"),("l","r"),("z","s"),("y","i"),("ー","")):
        word = word.replace(a,b)
    word = re.sub(r"[^\w]","",word)
    return re.sub(r"(.)\1+",r"\1",word)

def _nearest(word:str,known:list[tuple[str,str]]) -> tuple[str,float]:
    """The known term (display form) whose loose spelling is closest to word's."""
    from difflib import SequenceMatcher
    target = _loose(word)
    best,score = "",0.0
    matcher = SequenceMatcher(None,"",target,autojunk=False)
    for display,loose in known:
        matcher.set_seq1(loose)
        if matcher.real_quick_ratio() <= score or matcher.quick_ratio() <= score:
            continue
        ratio = matcher.ratio()
        if ratio > score:
            best,score = display,ratio
    return best,score

def _norm_fix(value:str) -> str:
    value = re.sub(r"['’]s$","",(value or "").strip().casefold())
    return re.sub(r"[\s\-'’・]","",value)

def _csv_line(values:list) -> str:
    import io
    out = io.StringIO()
    csv.writer(out,lineterminator="").writerow(values)
    return out.getvalue()

def cmd_review(args) -> None:
    import hashlib,json,math,tempfile
    import duckdb
    from wordfreq import get_frequency_dict
    import modules.SubtitleText as ST_TEXT
    from build_subtitle_stats import CACHE_FILE,_tsv,WRONG_LANGUAGE_FACTOR,WRONG_LANGUAGE_MIN_SPEECH_MS

    folder = args.dir or DEFAULT_DIR
    os.makedirs(folder,exist_ok=True)
    languages = [args.language] if args.language else list(REVIEW_LANGUAGES)
    unknown = [l for l in languages if l not in REVIEW_LANGUAGES]
    if unknown:
        raise SystemExit(f"review handles {', '.join(REVIEW_LANGUAGES)} only (no word list for {', '.join(unknown)}).")
    models = [] if args.no_models else [m.strip() for m in args.models.split(",") if m.strip()]
    url = os.environ.get("OLLAMA_HOST","http://localhost:11434").rstrip("/")
    if "://" not in url:
        url = "http://" + url
    if models:
        import urllib.request
        try:
            with urllib.request.urlopen(f"{url}/api/tags",timeout=10) as response:
                installed = {m["name"] for m in json.load(response)["models"]}
        except Exception as e:
            raise SystemExit(f"Ollama isn't reachable at {url} ({type(e).__name__}: {e}). Start it, or use --no-models.")
        missing = [m for m in models if m not in installed]
        if missing:
            raise SystemExit(f"Model(s) not in Ollama: {', '.join(missing)} (ollama pull <model>, or --models).")

    # Everything the database contributes: small tables, plus the native track list.
    db = DB.PostgresClass()
    cursor = db.cursor
    glossary = SG.load(cursor)
    cursor.execute('SELECT user_id, name, branch, "group" FROM public.channel_directory')
    channels = {u:{"name":n,"branch":b,"group":g} for u,n,b,g in cursor.fetchall()}
    cursor.execute("SELECT channel_id, nickname FROM public.nicknames")
    nicknames:dict[str,list[str]] = defaultdict(list)
    for channel_id,nickname in cursor.fetchall():
        nicknames[channel_id].append(nickname)
    cursor.execute("SELECT language, median_oov_pct FROM public.subtitle_language_baseline WHERE median_oov_pct IS NOT NULL")
    oov_medians = [(l,float(m)) for l,m in cursor.fetchall()]
    cursor.execute("""SELECT t.track_id, t.video_id, t.channel_id, t.language, t.s3_key, cd.db_suffix
                      FROM public.subtitle_tracks t JOIN public.channel_directory cd ON cd.user_id = t.channel_id
                      WHERE t.kind = 'native' AND t.status = 'ok' AND t.s3_key IS NOT NULL AND t.language = ANY(%s)""",(languages,))
    columns = [d[0] for d in cursor.description]
    tracks = {row[0]:dict(zip(columns,row)) for row in cursor.fetchall()}
    db.database.commit()
    db.Close()
    names_lower = {v["name"].casefold():u for u,v in channels.items()}
    channel_filter = None
    if args.channel:
        channel_filter = names_lower.get(args.channel.casefold())
        if channel_filter is None:
            raise SystemExit(f"Unknown channel {args.channel!r}.")

    facts_path = os.path.join(folder,"talent_facts.json")
    talent_facts = {}
    if os.path.exists(facts_path):
        with open(facts_path,encoding="utf-8") as f:
            talent_facts = json.load(f)
    else:
        print("No talent_facts.json: the models get no wiki facts (run the facts command first).",flush=True)

    # Words already settled: glossary terms (and their words), rule patterns, names, nicknames, the ignore list.
    ignore_path = os.path.join(folder,"review_ignore.csv")
    if not os.path.exists(ignore_path):
        with open(ignore_path,"w",encoding="utf-8-sig",newline="") as f:
            csv.writer(f).writerow(["word","language","note"])
    known_words:dict[str,set[str]] = {l:set() for l in languages}
    known_terms:dict[str,list[tuple[str,str]]] = {l:[] for l in languages}   # (display, loose) for the sound-alike hint
    def add_known(language:str|None,text:str,display:bool=True) -> None:
        for l in ([language] if language else languages):
            if l not in known_words:
                continue
            folded = text.casefold()
            known_words[l].add(folded)
            known_words[l].update(re.findall(r"[^\W\d_]+",folded) if l != "ja" else [])
            if display:
                known_terms[l].append((text,_loose(text)))
    for term in glossary.terms:
        add_known(term["language"],term["term"])
    for rule in glossary.rules:
        if not rule.is_regex:
            add_known(rule.language,rule.pattern,display=False)
    for channel in channels.values():
        add_known(None,channel["name"])
    for channel_id,names in nicknames.items():
        for nickname in names:
            add_known(None,nickname)
    for row in _read_csv(ignore_path,["word","language"]):
        if row["word"].strip():
            add_known(_blank(row["language"]),row["word"].strip(),display=False)

    # Candidates from the local term cache (build_subtitle_stats.py): no S3 or database reads.
    if not os.path.exists(CACHE_FILE):
        raise SystemExit(f"No term cache at {CACHE_FILE}: run build_subtitle_stats.py first.")
    con = duckdb.connect()
    try:
        con.execute(f"ATTACH '{CACHE_FILE}' AS cache (READ_ONLY)")
    except duckdb.Error as e:
        raise SystemExit(f"Can't open the term cache ({e}); is build_subtitle_stats.py running?")
    stale = con.execute("SELECT count(*) FROM cache.track_cache WHERE coalesce(glossary_hash, '') <> ?",[glossary.hash]).fetchone()[0]
    with tempfile.TemporaryDirectory() as tmpdir:
        meta_path = os.path.join(tmpdir,"meta.tsv")
        _tsv([(t["track_id"],t["channel_id"],t["language"]) for t in tracks.values()],meta_path)
        con.execute("CREATE TEMP TABLE meta (track_id INTEGER, channel_id VARCHAR, language VARCHAR)")
        con.execute(f"COPY meta FROM '{meta_path}' (DELIMITER '\t', HEADER false)")
    con.execute("CREATE TEMP TABLE oov (language VARCHAR, median DOUBLE)")
    if oov_medians:
        con.executemany("INSERT INTO oov VALUES (?, ?)",oov_medians)
    print(f"Glossary {glossary.hash}. Counting rare words in {len(tracks):,} native track(s) from the local cache"
          + (f" ({stale:,} cached track(s) were analyzed with another glossary)" if stale else "") + "...",flush=True)
    con.execute(f"""
        CREATE TEMP TABLE per_channel AS
        SELECT m.channel_id, m.language, tt.term, sum(tt.uses)::BIGINT AS uses, count(*)::BIGINT AS tracks
        FROM cache.track_terms tt
        JOIN meta m USING (track_id)
        JOIN cache.track_cache c USING (track_id)
        LEFT JOIN oov o ON o.language = m.language
        WHERE NOT (c.oov_pct IS NOT NULL AND o.median IS NOT NULL
                   AND c.oov_pct > {WRONG_LANGUAGE_FACTOR} * o.median AND c.speech_ms >= {WRONG_LANGUAGE_MIN_SPEECH_MS})
        GROUP BY ALL""")
    rows = con.execute("""
        SELECT language, term, sum(uses)::BIGINT, sum(tracks)::BIGINT, count(*)::BIGINT,
               arg_max(channel_id, uses), max(uses)::BIGINT
        FROM per_channel GROUP BY language, term
        HAVING sum(uses) >= ? AND sum(tracks) >= ?""",[args.min_uses,args.min_tracks]).fetchall()

    frequencies = {l:get_frequency_dict(l) for l in languages}
    english = frequencies.get("en") or get_frequency_dict("en")
    pool = []
    for language,term,uses,n_tracks,n_channels,top_channel,top_uses in rows:
        folded = term.casefold()
        if folded in known_words[language]:
            continue
        if channel_filter and top_channel != channel_filter:
            continue
        frequency = frequencies[language].get(folded,0.0)
        zipf = math.log10(frequency) + 9 if frequency else 0.0
        if zipf >= REVIEW_MAX_ZIPF:
            continue
        if language == "id" and math.log10(english.get(folded,0.0) or 1e-9) + 9 >= REVIEW_MAX_ZIPF:
            continue   # English words in Indonesian streams
        if language == "ja":
            if len(term) < 3 or not (re.search(r"[ァ-ヺ]",term) or not frequency):
                continue
        elif len(term) < 3:
            continue
        pool.append({"language":language,"word":term,"uses":uses,"tracks":n_tracks,"channels":n_channels,
                     "channel_id":top_channel,"share":top_uses / uses,"zipf":zipf})
    print(f"{len(rows):,} frequent word(s); {len(pool):,} rare and not in the glossary.",flush=True)
    for cand in pool:
        cand["nearest"],cand["similarity"] = _nearest(cand["word"],known_terms[cand["language"]])
        # uses x share squared: a mis-hearing clusters on the talent whose name or terms it garbles,
        # while everyday words and interjections are spread across everyone.
        cand["score"] = cand["uses"] * cand["share"] ** 2 * (2 if cand["similarity"] >= REVIEW_NEAR else 1)
    pool.sort(key=lambda c: (-c["score"],c["language"],c["word"]))
    candidates = pool[:args.max]
    if not candidates:
        print("Nothing to review.")
        return

    # Sample lines: the tracks that use each word most, top talent first, from S3 (current corrections applied).
    # Ties go to the lowest track_id, so a re-run builds the same prompts and reuses the cached answers.
    con.execute("CREATE TEMP TABLE cand (idx INTEGER, language VARCHAR, term VARCHAR, channel_id VARCHAR)")
    con.executemany("INSERT INTO cand VALUES (?, ?, ?, ?)",[(i,c["language"],c["word"],c["channel_id"]) for i,c in enumerate(candidates)])
    hits = con.execute("""
        SELECT cand.idx, tt.track_id, m.channel_id = cand.channel_id AS top, tt.uses
        FROM cache.track_terms tt JOIN cand ON cand.term = tt.term JOIN meta m ON m.track_id = tt.track_id AND m.language = cand.language
        QUALIFY row_number() OVER (PARTITION BY cand.idx ORDER BY top DESC, tt.uses DESC, tt.track_id) <= ?""",[REVIEW_SAMPLES]).fetchall()
    con.close()
    sample_tracks:dict[int,list[int]] = defaultdict(list)
    for idx,track_id,_,_ in sorted(hits,key=lambda h: (h[0],not h[2],-h[3],h[1])):
        sample_tracks[idx].append(track_id)
    needed = sorted({t for ids in sample_tracks.values() for t in ids})
    print(f"Fetching {len(needed):,} track(s) from S3 for sample lines...",flush=True)
    s3 = s3_client()
    cues_by_track:dict[int,list[dict]] = {}
    with ThreadPoolExecutor(max_workers=FETCH_THREADS) as pool_:
        futures = {pool_.submit(_raw,tracks[t],s3):t for t in needed}
        for future,track_id in futures.items():
            try:
                track = tracks[track_id]
                cues_by_track[track_id],_,_ = glossary.correct(future.result(),track["channel_id"],track["language"])
            except Exception as e:
                print(f"  track {track_id}: {type(e).__name__}: {e}",flush=True)
    for i,cand in enumerate(candidates):
        cand["samples"] = []
        word = cand["word"]
        regex = re.compile(rf"(?<![\w'’]){re.escape(word)}(?![\w'’])",re.IGNORECASE) if cand["language"] != "ja" else None
        for track_id in sample_tracks.get(i,[]):
            cues = cues_by_track.get(track_id)
            if not cues:
                continue
            texts = [ST_TEXT.clean(c["text"]).replace("\n"," ").strip() for c in cues]
            found = None
            for n,text in enumerate(texts):
                m = regex.search(text) if regex else (re.search(re.escape(word),text))
                if m:
                    found = (n,m.start(),m.end())
                    break
            if found is None and cand["language"] == "ja":
                tagger = ST_TEXT._ja_tagger()
                for n,text in enumerate(texts):
                    position = 0
                    for w in tagger(text):
                        start = text.find(w.surface,position)
                        position = start + len(w.surface) if start >= 0 else position
                        if (w.feature.orthBase or w.surface) == word and start >= 0:
                            found = (n,start,start + len(w.surface))
                            break
                    if found:
                        break
            if found is None:
                continue
            n,start,end = found
            line = texts[n][:start] + "«" + texts[n][start:end] + "»" + texts[n][end:]
            context = " ".join(x for x in (texts[n - 1] if n else "",line,texts[n + 1] if n + 1 < len(texts) else "") if x)
            track = tracks[track_id]
            cand["samples"].append({"text":context,"surface":texts[n][start:end],"talent":channels[track["channel_id"]]["name"],
                                    "link":f"https://youtu.be/{track['video_id']}?t={cues[n]['start_ms'] // 1000}"})

    # The models: each runs over every candidate in turn (two 26-27B models don't fit in GPU memory
    # together). Answers are cached in the folder, so an interrupted or repeated review resumes.
    answers_path = os.path.join(folder,"review_answers.jsonl")
    answers:dict[str,dict] = {}
    if os.path.exists(answers_path):
        with open(answers_path,encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    answers[entry["key"]] = entry["answer"]
                except (ValueError,KeyError):
                    continue
    def prompt_for(cand:dict) -> tuple[str,str]:
        language = cand["language"]
        channel = channels[cand["channel_id"]]
        known = sorted({t["term"] for t in glossary.terms if t["language"] in (language,None)
                        and t["channel_id"] in (None,cand["channel_id"])} | {c["name"] for c in channels.values()}
                       | set(nicknames.get(cand["channel_id"],[])))
        lines = [f"Talent: {channel['name']} (Hololive {channel['branch']}, {channel['group']}). Caption language: {REVIEW_LANGUAGES[language]}.",
                 f"Word: {cand['word']}",
                 f"Used {cand['uses']:,} times in {cand['tracks']:,} videos; {cand['share']:.0%} of the uses are in {channel['name']}'s captions"
                 + (f", the rest across {cand['channels'] - 1} other talent(s)." if cand["channels"] > 1 else ".")]
        if cand["similarity"] >= REVIEW_NEAR:
            lines.append(f"Closest known term by spelling (may be unrelated): {cand['nearest']}")
        block = _facts_block(talent_facts.get(channel["name"]),channel["name"])
        if block:
            lines.append(block)
        lines.append("Sample lines:")
        lines += [f"- [{s['talent']}] {s['text'][:400]}" for s in cand["samples"]] or ["- (none found)"]
        lines.append("Known terms: " + ", ".join(known))
        return _REVIEW_SYSTEM.format(language=REVIEW_LANGUAGES[language]),"\n".join(lines)
    with open(answers_path,"a",encoding="utf-8") as cache_file:
        for model in models:
            todo = []
            for cand in candidates:
                system,prompt = prompt_for(cand)
                key = hashlib.sha1(f"{model}\n{system}\n{prompt}".encode()).hexdigest()
                cand.setdefault("keys",{})[model] = key
                if key not in answers:
                    todo.append((cand,system,prompt,key))
            print(f"{model}: {len(candidates) - len(todo):,} answer(s) cached, {len(todo):,} to ask.",flush=True)
            started,errors = time.time(),0
            for n,(cand,system,prompt,key) in enumerate(todo,start=1):
                for attempt in (1,2):
                    try:
                        answers[key] = _ollama(url,model,system,prompt,think=attempt == 1)
                        cache_file.write(json.dumps({"key":key,"model":model,"word":cand["word"],"answer":answers[key]},ensure_ascii=False) + "\n")
                        cache_file.flush()
                        break
                    except Exception as e:
                        if attempt == 2:
                            errors += 1
                            print(f"  {cand['word']}: {type(e).__name__}: {e}",flush=True)
                if n % 10 == 0 or n == len(todo):
                    rate = (time.time() - started) / n
                    print(f"  {n:,}/{len(todo):,} ({rate:.1f} s each, ~{(len(todo) - n) * rate / 60:.0f} min left), {errors:,} error(s)",flush=True)

    # Combine the answers into one review sheet.
    today = time.strftime("%Y-%m-%d")
    glossary_lower = {(t["language"],t["term"].casefold()) for t in glossary.terms}
    def preferred(language:str) -> list[str]:
        # The pilot: Gemma was better on English, Qwen on Japanese.
        first = "qwen" if language == "ja" else "gemma"
        return sorted(models,key=lambda m: not m.startswith(first))
    ranks = {"fix: both agree":0,"fix: one model":1,"fix: models differ":1,"unsure":2,"correct term":3,"no answer":4,"not reviewed":5}
    for cand in candidates:
        got = {m:answers.get(cand.get("keys",{}).get(m,"")) for m in models}
        valid = {m:a for m,a in got.items() if a}
        # A "fix" that only changes capitalization isn't a mis-hearing.
        for a in valid.values():
            if a["verdict"] == "fix" and _norm_fix(a["fix"]) in ("",_norm_fix(cand["word"])):
                a["verdict"] = "correct"
        fixes = {m:a for m,a in valid.items() if a["verdict"] == "fix"}
        if not models:
            status = "not reviewed"
        elif not valid:
            status = "no answer"
        elif fixes and len(fixes) == len(models) and len({_norm_fix(a["fix"]) for a in fixes.values()}) == 1:
            status = "fix: both agree"
        elif len(fixes) > 1:
            status = "fix: models differ"
        elif fixes:
            status = "fix: one model"
        elif len(valid) == len(models) and all(a["verdict"] == "correct" for a in valid.values()):
            status = "correct term"
        else:
            status = "unsure"
        cand["status"],cand["answers"] = status,got
        cand["glossary_row"] = cand["rule_row"] = cand["warning"] = ""
        language = cand["language"]
        scope = channels[cand["channel_id"]]["name"] if cand["share"] >= REVIEW_SCOPE_SHARE else ""
        if fixes:
            chosen = next(fixes[m] for m in preferred(language) if m in fixes)
            fix = chosen["fix"].strip()
            pattern = (chosen.get("pattern") or "").strip()
            sample_text = " ".join(s["text"].replace("«","").replace("»","") for s in cand["samples"]).casefold()
            if not pattern or cand["word"].casefold() not in pattern.casefold() or pattern.casefold() not in sample_text:
                pattern = cand["word"]
            kind = chosen.get("kind") or "other"
            if (language,fix.casefold()) not in glossary_lower and (None,fix.casefold()) not in glossary_lower:
                cand["glossary_row"] = _csv_line([fix,"" if kind == "name" else language,"",kind,"","true",f"review {today}"])
            others = [t["term"] for t in glossary.terms if t["language"] in (language,None)
                      and (t["channel_id"] is None or not scope or t["channel_id"] == cand["channel_id"])]
            broken = rule_breaks(pattern,False,language,fix,others)
            if broken:
                cand["warning"] = (f"no rule_row: {pattern} -> {fix} would also change correct text "
                                   f"({', '.join(broken[:3])}); write a longer pattern or a regex by hand")
            else:
                cand["rule_row"] = _csv_line([pattern,"replace",fix,language,scope,"false","true",f"review {today}"])
        elif status == "correct term":
            kinds = Counter(a.get("kind") or "other" for a in valid.values())
            surfaces = Counter(s["surface"] for s in cand["samples"])
            word = surfaces.most_common(1)[0][0] if surfaces else cand["word"]
            cand["glossary_row"] = _csv_line([word,language,scope,kinds.most_common(1)[0][0],"","true",f"review {today}"])
    candidates.sort(key=lambda c: (ranks[c["status"]],-c["score"]))

    path = os.path.join(folder,f"review_{glossary.hash}.csv")
    with open(path,"w",encoding="utf-8-sig",newline="") as f:
        writer = csv.writer(f)
        header = ["status","language","word","uses","videos","talent","talent_share","other_talents","closest_known","similarity"]
        for m in models:
            short = m.split(":")[0]
            header += [f"{short}_verdict",f"{short}_fix",f"{short}_reason"]
        header += ["glossary_row","rule_row","warning"]
        for n in range(1,REVIEW_SAMPLES + 1):
            header += [f"sample_{n}",f"link_{n}"]
        writer.writerow(header)
        for c in candidates:
            row = [c["status"],c["language"],c["word"],c["uses"],c["tracks"],channels[c["channel_id"]]["name"],f"{c['share']:.0%}",
                   c["channels"] - 1,c["nearest"] if c["similarity"] >= REVIEW_NEAR else "",f"{c['similarity']:.2f}"]
            for m in models:
                a = c["answers"].get(m) or {}
                row += [a.get("verdict",""),a.get("fix",""),a.get("reason","")]
            row += [c["glossary_row"],c["rule_row"],c["warning"]]
            for n in range(REVIEW_SAMPLES):
                s = c["samples"][n] if n < len(c["samples"]) else {}
                row += [s.get("text",""),s.get("link","")]
            writer.writerow(row)
    counts = Counter(c["status"] for c in candidates)
    print("\n" + ", ".join(f"{counts[s]:,} {s}" for s in sorted(counts,key=ranks.get)))
    print(f"Review sheet: {path}")

def main() -> None:
    # Names and samples are often Japanese: never crash on an output that can't show them (a pipe on Windows).
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,"reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Edit the subtitle glossary and apply its corrections (see the module docstring).")
    sub = parser.add_subparsers(dest="command",required=True)
    for name in ("export","import"):
        p = sub.add_parser(name)
        p.add_argument("dir",nargs="?",help=f"folder for the CSVs (default {DEFAULT_DIR})")
        if name == "import":
            p.add_argument("--prune",action="store_true",help="remove terms and rules that aren't in the files")
            p.add_argument("--yes",action="store_true",help="write the changes (default: show them only)")
    for name in ("check","apply"):
        p = sub.add_parser(name)
        p.add_argument("--channel",help="only this channel_directory.name")
        p.add_argument("--language",help="only tracks in this language")
        p.add_argument("--limit",type=int,help="only this many tracks, picked at random")
        p.add_argument("--dir",help=f"folder for the samples CSV (default {DEFAULT_DIR})")
        if name == "check":
            p.add_argument("--rule",type=int,help="only this rule_id")
        else:
            p.add_argument("--yes",action="store_true",help="write the changes (default: dry run)")
    p = sub.add_parser("facts")
    p.add_argument("--channel",help="only this talent (channel_directory.name)")
    p.add_argument("--refresh",action="store_true",help="fetch every page again (default: only talents without a saved page)")
    p.add_argument("--dir",help=f"folder for talent_facts.json (default {DEFAULT_DIR})")
    p = sub.add_parser("review")
    p.add_argument("--channel",help="only words whose top talent is this channel_directory.name")
    p.add_argument("--language",help=f"only this language ({', '.join(REVIEW_LANGUAGES)})")
    p.add_argument("--max",type=int,default=300,help="review at most this many words, highest ranked first (default 300)")
    p.add_argument("--min-uses",type=int,default=10,help="a word needs this many uses in all (default 10)")
    p.add_argument("--min-tracks",type=int,default=3,help="... in this many videos (default 3)")
    p.add_argument("--models",default=REVIEW_MODELS,help=f"Ollama models, comma-separated (default {REVIEW_MODELS})")
    p.add_argument("--no-models",action="store_true",help="list candidates and samples only, without asking the models")
    p.add_argument("--dir",help=f"folder for the review sheet (default {DEFAULT_DIR})")
    args = parser.parse_args()
    {"export":cmd_export,"import":cmd_import,"check":cmd_check,"apply":cmd_apply,"facts":cmd_facts,"review":cmd_review}[args.command](args)

if __name__ == "__main__":
    main()

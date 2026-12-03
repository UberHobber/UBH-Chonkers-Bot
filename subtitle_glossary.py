# Native Stuff
import argparse,csv,html,os,random,re,sys,time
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
re-derived from its raw S3 JSON (legacy-format objects also get the HTML unescaping the old parser
skipped) and compared with what the database holds:
- nothing to change, and nothing changed before (corrected_cues 0, or raw text): only the track's
  glossary_hash is updated, in batches; its cues aren't read
- otherwise its cue rows are read (a primary-key range) and only the differing rows are written.
One transaction per track, safe while the subtitle pass runs, and safe to stop and re-run. The
first apply rewrites many legacy rows (their &gt;&gt; markers): run it with the database server's
fan on. Then run build_subtitle_stats.py, which recomputes stats and vocabulary with the glossary.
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

def _is_legacy_key(s3_key:str) -> bool:
    return "/" not in s3_key.split("/",1)[1]

def _raw(track:dict,s3) -> tuple[list[dict],int]:
    """
    A track's raw cues as the parser would make them today, and how many cues that changes from
    the JSON: legacy-format JSON (and the legacy rows copied from it) predates the parser's HTML
    unescaping (&gt;&gt;, YouTube's speaker-change marker).
    """
    cues = [{"seq":c["seq"],"start_ms":c["start_ms"],"end_ms":c["end_ms"],"text":c["text"]} for c in fetch_raw_cues(s3,track)]
    unescaped = 0
    if _is_legacy_key(track["s3_key"]):
        for c in cues:
            text = html.unescape(c["text"])
            unescaped += text != c["text"]
            c["text"] = text
    return cues,unescaped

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
                    raw,unescaped = future.result()
                except Exception as e:
                    errors += 1
                    if errors <= 20:
                        print(f"  track {track['track_id']} ({track['s3_key']}): {type(e).__name__}: {e}",flush=True)
                    continue
                handle(track,raw,unescaped)
            done = chunk_start + len(chunk)
            rate = done / max(time.time() - started,0.001)
            print(f"  {done:,}/{len(tracks):,} track(s) ({rate:.0f}/s, ~{(len(tracks) - done) / rate / 60:.0f} min left), {errors:,} error(s)",flush=True)

def _plan(track:dict,raw:list[dict],unescaped:int,derived:list[dict]) -> tuple[bool,int]:
    """
    (whether the track's stored cues must be read and rewritten, its new corrected_cues: derived
    cues that differ from the raw ones, changed or dropped). Only the hash needs updating when
    nothing differs now and the stored rows are known to be raw: corrected with nothing before,
    or never corrected and not a legacy object with escaped entities.
    """
    by_seq = {c["seq"]:c["text"] for c in derived}
    diff = sum(1 for c in raw if by_seq.get(c["seq"]) != c["text"])
    if diff:
        return True,diff
    if track["glossary_hash"] is None:
        return unescaped > 0,0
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

    def handle(track,raw,unescaped):
        derived,hits,_ = glossary.correct(raw,track["channel_id"],track["language"])
        tally["tracks"] += 1
        if track["glossary_hash"] != glossary.hash:
            sync,diff = _plan(track,raw,unescaped,derived)
            if sync:
                tally["sync"] += 1
                tally["cues"] += diff + (unescaped if track["glossary_hash"] is None else 0)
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

    def handle(track,raw,unescaped):
        derived,_,_ = glossary.correct(raw,track["channel_id"],track["language"])
        sync,diff = _plan(track,raw,unescaped,derived)
        if not sync:
            tally["stamped"] += 1
            pending.append((track["track_id"],track["glossary_hash"]))
            if len(pending) >= STAMP_BATCH:
                flush_stamps()
            return
        if not args.yes:
            tally["synced"] += 1
            tally["rows"] += diff + (unescaped if track["glossary_hash"] is None else 0)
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

def main() -> None:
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
    args = parser.parse_args()
    {"export":cmd_export,"import":cmd_import,"check":cmd_check,"apply":cmd_apply}[args.command](args)

if __name__ == "__main__":
    main()

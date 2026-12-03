# Native Stuff
import argparse,csv,json,os,sys,tempfile,time
from concurrent.futures import ProcessPoolExecutor,as_completed

sys.path.append(os.getcwd())

# Third Party
import boto3
import duckdb
import psycopg2
from botocore.config import Config as BotocoreConfig

# Other Project Files
import modules.Settings as CFG
import modules.Database as DB
import modules.SubtitleText as ST_TEXT
import modules.SubtitleGlossary as SG

"""
Maintenance script (permanent): fills and refreshes the subtitle statistics that the subtitle
pass doesn't compute itself, from the parsed cue JSON on S3 rather than by reading subtitle_cues on
the database server.

    python build_subtitle_stats.py                 everything below
    python build_subtitle_stats.py --no-terms      stats and baseline only
    python build_subtitle_stats.py --limit 200     a test run on 200 tracks

1. Every 'ok' track whose analysis isn't cached locally yet (or whose S3 key, cue count,
   SubtitleText.STATS_METHOD or glossary changed) is fetched from S3, corrected with the subtitle
   glossary (native tracks; modules/SubtitleGlossary.py) and analyzed with its dictionary
   (modules/SubtitleText.py) in worker processes. Results go to a local DuckDB cache in
   CHONKERS_DATA_DIR (subtitle_stats_cache.duckdb): the stats, and each track's term counts.
   Any glossary edit changes its hash, so every track is analyzed again (about an hour).
2. subtitle_track_stats rows are written for tracks with no row, an older stats_method or another
   glossary_hash -- the legacy tracks, anything fetched before the subtitle pass computed stats
   itself, and everything after a glossary edit -- in batches.
3. subtitle_language_baseline is refreshed: per language, the native tracks' median tokens per
   speech minute (the pace index divides by it) and median oov_pct (the wrong-language flag uses
   3x it).
4. subtitle_terms is rebuilt from the cache: native tracks only, wrong-language tracks left out,
   per channel, language and year, terms used 3+ times. Replaced in one transaction (TRUNCATE +
   COPY), so readers see the old table or the new one, never a half-built one.

The first run analyzes every track (hours; it's resumable, the cache keeps what's done). Later
runs only analyze new tracks. Step 4 writes a few million rows to the database: run it with the
database server's fan on, like other heavy one-offs. Safe while the subtitle pass runs; tracks it
adds meanwhile are picked up next time.
"""

CACHE_FILE = os.path.join(CFG.DATA_DIRECTORY,"subtitle_stats_cache.duckdb")
MIN_TERM_USES = 3
WRONG_LANGUAGE_FACTOR = 3
WRONG_LANGUAGE_MIN_SPEECH_MS = 10 * 60 * 1000
STATS_FIELDS = ["cue_count","speech_ms","duration_s","speech_coverage_pct","tokens","chars","oov_pct","tokens_per_speech_min"]

_TRACKS_SQL = """
    SELECT t.track_id, t.video_id, t.channel_id, t.kind, t.language, t.s3_key, t.cue_count, cd.db_suffix,
           coalesce(v.duration, v.content_duration) AS duration_s,
           extract(year FROM coalesce(v.start_time, v.publishedat))::int AS year,
           s.stats_method, s.glossary_hash AS stats_glossary_hash
    FROM public.subtitle_tracks t
    JOIN public.channel_directory cd ON cd.user_id = t.channel_id
    JOIN public.videos v ON v.id = t.video_id
    LEFT JOIN public.subtitle_track_stats s ON s.track_id = t.track_id
    WHERE t.status = 'ok' AND t.s3_key IS NOT NULL
"""

# ---- worker processes ------------------------------------------------------------------------

_s3 = None
_glossary:SG.Glossary|None = None

def _worker_init(glossary:SG.Glossary|None=None):
    global _s3,_glossary
    _glossary = glossary
    _s3 = s3_client()

def s3_client():
    return boto3.client("s3",endpoint_url=CFG.ENDPOINT_URL,aws_access_key_id=CFG.ENDPOINT_ID,
                        aws_secret_access_key=CFG.ENDPOINT_KEY,region_name=CFG.ENDPOINT_REGION,
                        # See H3Client: this S3 store's CRC32 for multipart objects never matches.
                        config=BotocoreConfig(response_checksum_validation="when_required"))

def fetch_raw_cues(s3,track:dict) -> list[dict]:
    """One track's raw cues from its S3 JSON (track: s3_key, db_suffix, kind, language). Legacy
    objects (subtitles/{id}.json) hold every language the old code fetched in one list, so only
    this track's language is kept."""
    body = s3.get_object(Bucket=track["db_suffix"],Key=track["s3_key"])["Body"].read()
    cues = json.loads(body)
    if track["kind"] != "native" or "/" not in track["s3_key"].split("/",1)[1]:
        cues = [c for c in cues if c.get("language",track["language"]) == track["language"]]
    return cues

def _analyze_track(track:dict) -> tuple[int,dict|None,list[tuple[str,int]],str|None]:
    """Fetches one track's raw cues, corrects them (native tracks only: a translation is YouTube's
    own output) and analyzes them."""
    try:
        cues = fetch_raw_cues(_s3,track)
        dictionary = None
        if _glossary is not None:
            if track["kind"] == "native":
                cues,_,_ = _glossary.correct(cues,track["channel_id"],track["language"])
            dictionary = _glossary.dictionary(track["channel_id"],track["language"])
        stats,terms = ST_TEXT.analyze(cues,track["language"],track["duration_s"],dictionary)
        return track["track_id"],stats,list(terms.items()),None
    except Exception as e:
        return track["track_id"],None,[],f"{type(e).__name__}: {e}"

# ---- main process ----------------------------------------------------------------------------

def _open_cache() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(CACHE_FILE)
    con.execute("""CREATE TABLE IF NOT EXISTS track_cache (
        track_id INTEGER PRIMARY KEY, s3_key VARCHAR, cue_count INTEGER, stats_method INTEGER, language VARCHAR,
        cue_count_parsed INTEGER, speech_ms BIGINT, duration_s BIGINT, speech_coverage_pct DOUBLE, tokens INTEGER,
        chars INTEGER, oov_pct DOUBLE, tokens_per_speech_min DOUBLE)""")
    con.execute("ALTER TABLE track_cache ADD COLUMN IF NOT EXISTS glossary_hash VARCHAR")
    con.execute("CREATE TABLE IF NOT EXISTS track_terms (track_id INTEGER, term VARCHAR, uses INTEGER)")
    return con

def _tsv(rows,path:str) -> None:
    with open(path,"w",encoding="utf-8",newline="") as f:
        writer = csv.writer(f,delimiter="\t",quoting=csv.QUOTE_MINIMAL,lineterminator="\n")
        writer.writerows(rows)

def _flush(con,results:list,glossary_hash:str|None,tmpdir:str) -> None:
    """Moves a batch of worker results into the cache (replacing any older analysis of those tracks)."""
    if not results:
        return
    ids = [r[0]["track_id"] for r in results]
    con.execute(f"DELETE FROM track_cache WHERE track_id IN ({','.join(map(str,ids))})")
    con.execute(f"DELETE FROM track_terms WHERE track_id IN ({','.join(map(str,ids))})")
    cache_rows,term_rows = [],[]
    for track,stats,terms in results:
        cache_rows.append([track["track_id"],track["s3_key"],track["cue_count"],stats["stats_method"],track["language"],
                           stats["cue_count"]] + [("" if stats[k] is None else stats[k]) for k in STATS_FIELDS[1:]]
                          + [glossary_hash or ""])
        term_rows.extend((track["track_id"],term.replace("\t"," ").replace("\n"," "),uses) for term,uses in terms)
    for table,rows in (("track_cache",cache_rows),("track_terms",term_rows)):
        path = os.path.join(tmpdir,f"{table}.tsv")
        _tsv(rows,path)
        con.execute(f"COPY {table} FROM '{path}' (DELIMITER '\t', HEADER false, NULLSTR '', QUOTE '\"')")

def analyze_tracks(con,tracks:list[dict],glossary:SG.Glossary|None,workers:int,tmpdir:str) -> None:
    glossary_hash = glossary.hash if glossary is not None else None
    cached = {row[0]:row[1:] for row in con.execute(
        "SELECT track_id, s3_key, cue_count, stats_method, nullif(glossary_hash, '') FROM track_cache").fetchall()}
    todo = [t for t in tracks if cached.get(t["track_id"]) != (t["s3_key"],t["cue_count"],ST_TEXT.STATS_METHOD,glossary_hash)]
    print(f"Analyze: {len(todo):,} of {len(tracks):,} track(s) need analysis ({workers} worker(s)).",flush=True)
    if not todo:
        return
    by_id = {t["track_id"]:t for t in todo}
    batch,errors,done,started = [],0,0,time.time()
    with ProcessPoolExecutor(max_workers=workers,initializer=_worker_init,initargs=(glossary,)) as pool:
        # Submitted in chunks: as_completed keeps every future (and its result) it was given until
        # it's exhausted, so one big submit would hold all term lists in memory at once.
        for chunk_start in range(0,len(todo),2000):
            futures = [pool.submit(_analyze_track,t) for t in todo[chunk_start:chunk_start + 2000]]
            for future in as_completed(futures):
                track_id,stats,terms,error = future.result()
                done += 1
                if error:
                    errors += 1
                    if errors <= 20:
                        print(f"  track {track_id} ({by_id[track_id]['s3_key']}): {error}",flush=True)
                else:
                    batch.append((by_id[track_id],stats,terms))
                if len(batch) >= 500:
                    _flush(con,batch,glossary_hash,tmpdir)
                    batch = []
            del futures
            rate = done / (time.time() - started)
            print(f"  {done:,}/{len(todo):,} ({rate:.1f}/s, ~{(len(todo) - done) / rate / 60:.0f} min left), {errors:,} error(s)",flush=True)
    _flush(con,batch,glossary_hash,tmpdir)
    print(f"Analyze: done, {errors:,} error(s).",flush=True)

def write_stats(con,db,tracks:list[dict],glossary_hash:str|None) -> None:
    stale = [t["track_id"] for t in tracks if t["stats_method"] is None or t["stats_method"] < ST_TEXT.STATS_METHOD
             or t["stats_glossary_hash"] != glossary_hash]
    if not stale:
        print("Stats: every track has a current row.")
        return
    con.execute("CREATE OR REPLACE TEMP TABLE stale (track_id INTEGER)")
    con.executemany("INSERT INTO stale VALUES (?)",[(i,) for i in stale])
    rows = con.execute(f"""SELECT track_id, stats_method, cue_count_parsed, {', '.join(STATS_FIELDS[1:])}, nullif(glossary_hash, '')
                           FROM track_cache JOIN stale USING (track_id)
                           WHERE stats_method = {ST_TEXT.STATS_METHOD} AND coalesce(glossary_hash, '') = ?""",
                       [glossary_hash or ""]).fetchall()
    columns = ["track_id","stats_method"] + STATS_FIELDS + ["glossary_hash"]
    written = 0
    for i in range(0,len(rows),1000):
        DB.UpsertTrackStats(db.cursor,[dict(zip(columns,r)) for r in rows[i:i + 1000]])
        db.database.commit()
        written += len(rows[i:i + 1000])
    print(f"Stats: {written:,} row(s) written ({len(stale) - written:,} stale track(s) had no analysis).")

def refresh_baseline(db) -> dict[str,float]:
    db.cursor.execute("""
        INSERT INTO public.subtitle_language_baseline (language, tracks, median_tokens_per_speech_min, median_oov_pct, updated_at)
        SELECT t.language, count(*),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY s.tokens_per_speech_min),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY s.oov_pct), now()
        FROM public.subtitle_track_stats s JOIN public.subtitle_tracks t ON t.track_id = s.track_id
        WHERE t.kind = 'native' AND t.status = 'ok'
        GROUP BY t.language
        ON CONFLICT (language) DO UPDATE SET tracks = EXCLUDED.tracks,
            median_tokens_per_speech_min = EXCLUDED.median_tokens_per_speech_min,
            median_oov_pct = EXCLUDED.median_oov_pct, updated_at = EXCLUDED.updated_at
        RETURNING language, tracks, median_tokens_per_speech_min, median_oov_pct""")
    rows = db.cursor.fetchall()
    db.database.commit()
    print("Baseline: " + ", ".join(f"{l} {n:,} tracks (pace median {p}, OOV median {o})" for l,n,p,o in sorted(rows,key=lambda r: -r[1])))
    return {l:float(o) for l,_,_,o in rows if o is not None}

def rebuild_terms(con,db,tracks:list[dict],oov_medians:dict[str,float],tmpdir:str) -> None:
    meta_path = os.path.join(tmpdir,"meta.tsv")
    _tsv([(t["track_id"],t["channel_id"],t["language"],"" if t["year"] is None else t["year"],t["kind"]) for t in tracks],meta_path)
    con.execute("CREATE OR REPLACE TEMP TABLE meta (track_id INTEGER, channel_id VARCHAR, language VARCHAR, year INTEGER, kind VARCHAR)")
    con.execute(f"COPY meta FROM '{meta_path}' (DELIMITER '\t', HEADER false, NULLSTR '')")
    con.execute("CREATE OR REPLACE TEMP TABLE oov_median (language VARCHAR, median DOUBLE)")
    con.executemany("INSERT INTO oov_median VALUES (?, ?)",list(oov_medians.items()))
    out_path = os.path.join(tmpdir,"terms.tsv")
    con.execute(f"""
        COPY (
            -- Backslashes would be read as escapes by Postgres's COPY text format.
            SELECT m.channel_id, m.language, m.year, replace(tt.term, '\\', '') AS term,
                   sum(tt.uses)::INTEGER AS uses, count(*)::INTEGER AS videos
            FROM track_terms tt
            JOIN meta m USING (track_id)
            JOIN track_cache c USING (track_id)
            LEFT JOIN oov_median o ON o.language = m.language
            WHERE m.kind = 'native' AND m.year IS NOT NULL
              AND NOT (c.oov_pct IS NOT NULL AND o.median IS NOT NULL
                       AND c.oov_pct > {WRONG_LANGUAGE_FACTOR} * o.median AND c.speech_ms >= {WRONG_LANGUAGE_MIN_SPEECH_MS})
            GROUP BY ALL
            HAVING sum(tt.uses) >= {MIN_TERM_USES}
        ) TO '{out_path}' (DELIMITER '\t', HEADER false, QUOTE '', ESCAPE '')""")
    with open(out_path,"rb") as f:
        rows = sum(1 for _ in f)
    with open(out_path,"r",encoding="utf-8") as f:
        db.cursor.execute("SET LOCAL lock_timeout = '30s'")
        db.cursor.execute("TRUNCATE public.subtitle_terms")
        db.cursor.copy_expert("COPY public.subtitle_terms (channel_id, language, year, term, uses, videos) FROM STDIN",f)
    db.database.commit()
    print(f"Terms: subtitle_terms replaced with {rows:,} row(s).")

def main() -> None:
    parser = argparse.ArgumentParser(description="Fill and refresh subtitle statistics from S3 (see the module docstring).")
    parser.add_argument("--no-terms",action="store_true",help="skip rebuilding subtitle_terms")
    parser.add_argument("--workers",type=int,default=max(1,min(8,(os.cpu_count() or 2) - 2)))
    parser.add_argument("--limit",type=int,help="only analyze this many tracks (testing); implies --no-terms")
    args = parser.parse_args()

    db = DB.PostgresClass()
    db.cursor.execute(_TRACKS_SQL)
    columns = [d[0] for d in db.cursor.description]
    tracks = [dict(zip(columns,row)) for row in db.cursor.fetchall()]
    db.database.commit()
    if args.limit:
        tracks = tracks[:args.limit]
    try:
        glossary = SG.load(db.cursor)
        print(f"Glossary {glossary.hash}: {len(glossary.terms):,} term(s), {len(glossary.rules):,} enabled rule(s).")
    except Exception as e:
        db.database.rollback()
        glossary = None
        print(f"Glossary unavailable ({type(e).__name__}: {e}); analyzing raw text without a dictionary.")
    db.database.commit()
    con = _open_cache()
    with tempfile.TemporaryDirectory() as tmpdir:
        analyze_tracks(con,tracks,glossary,args.workers,tmpdir)
        write_stats(con,db,tracks,glossary.hash if glossary is not None else None)
        oov_medians = refresh_baseline(db)
        if not (args.no_terms or args.limit):
            rebuild_terms(con,db,tracks,oov_medians,tmpdir)
    con.close()
    db.Close()

if __name__ == "__main__":
    main()

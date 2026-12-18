# Native Stuff
import argparse,json,os,sys,time
from collections import Counter

sys.path.append(os.getcwd())

# Other Project Files
import modules.Database as DB

"""
One-off repair script (temporary: delete it once its work is verified). Sends native subtitle
tracks that hold the wrong track back to the subtitle pass, to be fetched again.

    python requeue_subtitle_tracks.py TRACKS.json                 dry run: what would change
    python requeue_subtitle_tracks.py TRACKS.json --yes           do it

TRACKS.json is a JSON list of subtitle_tracks.track_id. Why: until the 2026-12-17 fix in
_pick_native_track (modules/Classes.py), auto-dubbed videos could get one of YouTube's dub
translations stored as their native track (English on Japanese streams, Arabic or Bengali on
English ones). Those dub caption files also indent their repeated lines, which the old parser
didn't dedupe, so tracks with duplicated cues are a reliable list of them.

For each listed track that is still a native 'ok' track, in one transaction per batch:
- the track is deleted (its subtitle_cues and subtitle_track_stats rows go with it, ON DELETE
  CASCADE), which puts the video back in DB.GetSubtitleQueue;
- a 'translated' track the dub made out of the video's pre-track English track (source_language =
  the dub's language) becomes 'legacy' again, so the next fetch classifies it afresh: native
  English is then reused as it is, with nothing downloaded;
- the dub's video_subtitle_stats row (en/id only) is deleted and videos.caption_source_language
  cleared; the next fetch sets it again.

**Run it only after the fixed subtitle code is deployed on the server**: the old code would
pick the same dubs again. The next subtitle run re-fetches the videos (~8-9 s each). The dub's S3
objects (subtitles/{id}/native.{lang}.json and .vtt.gz) are left in place and listed in
TRACKS.s3_orphans.tsv for cleanup. Deletes a few million subtitle_cues rows in all, in batches
with pauses: run it with the database server's fan on. Safe to stop and re-run: tracks already
done no longer match and are skipped.
"""

BATCH_TRACKS = 50
PAUSE_SECONDS = 2.0

_TRACKS_SQL = """
    SELECT t.track_id, t.video_id, t.language, t.language_tag, t.cue_count, t.s3_key, cd.db_suffix, cd.branch,
           tr.track_id AS translated_track_id,
           EXISTS (SELECT 1 FROM public.video_subtitle_stats s WHERE s.video_id = t.video_id AND s.language = t.language) AS has_video_stats
    FROM public.subtitle_tracks t
    JOIN public.channel_directory cd ON cd.user_id = t.channel_id
    LEFT JOIN public.subtitle_tracks tr ON tr.video_id = t.video_id AND tr.kind = 'translated' AND tr.source_language = t.language
    WHERE t.track_id = ANY(%s) AND t.kind = 'native' AND t.status = 'ok'
"""

def _requeue(cursor,track:dict) -> bool:
    """Requeues one track (caller commits). False if it changed since it was listed."""
    cursor.execute("""DELETE FROM public.subtitle_tracks
                      WHERE track_id = %s AND kind = 'native' AND status = 'ok' AND s3_key IS NOT DISTINCT FROM %s""",
                   (track["track_id"],track["s3_key"]))
    if cursor.rowcount == 0:
        return False
    if track["translated_track_id"] is not None:
        cursor.execute("""UPDATE public.subtitle_tracks SET kind = 'legacy', source_language = NULL
                          WHERE track_id = %s AND kind = 'translated'""",(track["translated_track_id"],))
    if track["language"] in ("en","id"):
        DB.DeleteSubtitleStats(cursor,track["video_id"],track["language"])
    cursor.execute("UPDATE public.videos SET caption_source_language = NULL WHERE id = %s",(track["video_id"],))
    return True

def main() -> None:
    parser = argparse.ArgumentParser(description="Send wrong native subtitle tracks back to the subtitle pass (see the module docstring).")
    parser.add_argument("tracks_file",help="JSON list of subtitle_tracks.track_id")
    parser.add_argument("--yes",action="store_true",help="write (default: dry run)")
    parser.add_argument("--batch",type=int,default=BATCH_TRACKS,help=f"tracks per transaction (default {BATCH_TRACKS})")
    parser.add_argument("--pause",type=float,default=PAUSE_SECONDS,help=f"seconds between batches (default {PAUSE_SECONDS})")
    args = parser.parse_args()

    with open(args.tracks_file,encoding="utf-8") as f:
        track_ids = sorted({int(i) for i in json.load(f)})
    db = DB.PostgresClass()
    db.cursor.execute(_TRACKS_SQL,(track_ids,))
    columns = [d[0] for d in db.cursor.description]
    tracks = [dict(zip(columns,row)) for row in db.cursor.fetchall()]
    db.database.commit()

    print(f"{len(track_ids):,} track id(s) listed; {len(tracks):,} still native 'ok' (the rest were requeued or changed already).")
    if not tracks:
        db.Close()
        return
    by_group = Counter((t["branch"],t["language_tag"]) for t in tracks)
    print("  by branch and language: " + ", ".join(f"{b} {l} {n:,}" for (b,l),n in by_group.most_common()))
    print(f"  {sum(t['cue_count'] for t in tracks):,} cue row(s) to delete (from cue_count); "
          f"{sum(t['translated_track_id'] is not None for t in tracks):,} translated track(s) back to legacy; "
          f"{sum(t['has_video_stats'] for t in tracks):,} video_subtitle_stats row(s) to delete.")

    orphans = os.path.splitext(args.tracks_file)[0] + ".s3_orphans.tsv"
    if not args.yes:
        print(f"Dry run: nothing written. --yes requeues them and lists their S3 objects in {orphans}.")
        db.Close()
        return

    done = skipped = 0
    started = time.time()
    with open(orphans,"a",encoding="utf-8",newline="\n") as orphan_file:
        for start in range(0,len(tracks),args.batch):
            batch = tracks[start:start + args.batch]
            requeued = [t for t in batch if _requeue(db.cursor,t)]
            db.database.commit()
            for t in requeued:
                for key in (t["s3_key"],t["s3_key"][:-len(".json")] + ".vtt.gz"):
                    orphan_file.write(f"{t['db_suffix']}\t{key}\n")
            orphan_file.flush()
            done += len(requeued)
            skipped += len(batch) - len(requeued)
            print(f"  {start + len(batch):,}/{len(tracks):,}: {done:,} requeued, {skipped:,} skipped ({time.time() - started:.0f} s)",flush=True)
            if start + args.batch < len(tracks):
                time.sleep(args.pause)
    print(f"Done: {done:,} track(s) requeued, {skipped:,} skipped (changed meanwhile). The next subtitle run fetches them again.")
    db.Close()

if __name__ == "__main__":
    main()

# Native Stuff
import os,sys,shutil,time
from datetime import datetime,timedelta,timezone

sys.path.append(os.getcwd())

# Other Project Files
import modules.Settings as CFG
import modules.logconfig as LOG
import modules.Classes as C
import modules.Database as DB
import modules.Status as ST
import modules.Alerts as AL

"""
Runs the subtitle pass: fetches each public video's native auto-caption track (YouTube's
transcript in the language it transcribed the video in) into subtitle_tracks/subtitle_cues,
independent of chat/video processing.

Subtitle downloads used to run inline inside Main.py's per-video worker pool. Because subtitle
requests are paced by a single AdaptiveRateLimiter (a real gap enforced globally, backing off
from CFG.SUBTITLE_REQUEST_DELAY up to CFG.SUBTITLE_REQUEST_DELAY_CEILING under throttling), a
worker waiting on it was a worker not fetching the next video's chat. So this is its own pass,
driven by subtitle_tracks: a video is queued while it has no native track row, or one whose
last run failed (see DB.GetSubtitleQueue). Two ways to run it:

    1. In-process, as the last step of Main.py (honors CFG.SKIP_SUBTITLE_DOWNLOAD). Module-level
       code here is side-effect-free (no top-level DB/S3 connections) since Main.py imports
       this module and reuses its already-open db/s3/yt.
    2. Standalone: `python Subtitles.py` (on a server: deploy/chonkers-subtitles.service, on its
       own timer). Ignores CFG.SKIP_SUBTITLE_DOWNLOAD (running this script at all is the
       opt-in), so Main.py can run with subtitles skipped while this fills them in separately --
       either on its own or at the same time as Main.py. Covers every channel in
       channel_directory, including ones with process = false; Main.py's in-process pass only
       covers the channels it processes.

One queue spans every channel in channel_names: streams, then uploads, then Shorts, newest
first, so a long backlog fills in what people search most first. Each channel's S3 bucket is
opened once and cached. Videos that still have a pre-track English ('legacy') track are
classified by the same request (native English, or a translation of the native track).

Running alongside Main.py is safe: this pass only writes subtitle_tracks, subtitle_cues,
subtitle_track_stats and videos.caption_source_language, none of which Main.py writes, and it
stages files under its own local folder (see _local_root) so Main.py's end-of-channel rmtree
can't delete its in-flight files. Don't run two subtitle passes at once (e.g. this script plus
Main.py with SKIP_SUBTITLE_DOWNLOAD = False) -- they'd share that folder and race on the same
videos. Members-only videos are never queued; a members chat pass (CFG.GET_MEMBERS_CHAT) skips
this pass entirely.
"""

def _local_root(db_suffix:str) -> str:
    """
    Local staging folder for one channel's subtitle files. Outside CFG.LOCAL_DATA_PATH, since
    Main.py rmtree's that folder at the end of each channel and this pass may be running
    concurrently in another process.
    """
    return f"{CFG.DATA_DIRECTORY}/_{CFG.SUBTITLE_TAG}_staging/{db_suffix}"

def run(db:DB.PostgresClass, s3:C.H3Client, yt:C.YT_API, channel_names:list[str], force:bool=False) -> dict[str,int]|None:
    """
    Subtitle pass over every channel in channel_names, as one queue.

    Processes videos one at a time on the calling thread -- the shared AdaptiveRateLimiter
    already serializes every fetch to one every CFG.SUBTITLE_REQUEST_DELAY (or more) seconds,
    so extra workers would add no throughput. Staying on the calling thread also means Ctrl+C
    stops the run right away; each video is written in one transaction, so at most the video in
    progress is left undone, and it's simply queued again next run.

    :param force: Run even if CFG.SKIP_SUBTITLE_DOWNLOAD is set. Used by the standalone entry point.
    :returns: The pass's counts for the status file -- {"queued": n, **tally}, plain numbers only --
        or None when the pass was skipped.
    :type force: Boolean
    """
    if CFG.SKIP_SUBTITLE_DOWNLOAD and not force:
        LOG.logger.info("Skipping subtitle pass (CFG.SKIP_SUBTITLE_DOWNLOAD).")
        return
    if CFG.GET_MEMBERS_CHAT:
        LOG.logger.info("Skipping subtitle pass: it covers public videos only, and this is a members chat pass.")
        return

    channels = {CFG.CHANNEL_DIRECTORY[name]["user_id"]:name for name in channel_names}
    videos = DB.GetSubtitleQueue(db.cursor,list(channels))
    db.database.commit()
    LOG.logger.info(f"Subtitle pass: {len(videos):,} video(s) queued across {len(channels)} channel(s).")
    tally = {"fetched":0,"classified":0,"translated":0,"no_captions":0,"gone":0,"deferred":0,"failed":0,"gave_up":0,"skipped":0,"bot_checks":0}
    if not videos:
        return {"queued":0,**tally} # same fields every run, so a quiet day still reads as zeros

    rate_limiter = C.AdaptiveRateLimiter(CFG.SUBTITLE_REQUEST_DELAY,CFG.SUBTITLE_REQUEST_DELAY_CEILING)
    breaker = C.SubtitleCircuitBreaker(CFG.SUBTITLE_CIRCUIT_BREAKER_THRESHOLD)
    worker_db = DB.PostgresClass()
    buckets:dict[str,C.H3Bucket|None] = {}
    BAR_POSITION = 1
    block_pause = CFG.SUBTITLE_BLOCK_PAUSE_MINUTES

    def bucket_for(channel_id:str) -> C.H3Bucket|None:
        if channel_id not in buckets:
            db_suffix = CFG.CHANNEL_DIRECTORY[channels[channel_id]]["db_suffix"]
            try:
                buckets[channel_id] = C.H3Bucket(s3.client,db_suffix,_local_root(db_suffix))
            except C.BucketUnavailableError:
                LOG.logger.error(f"Subtitle pass: {channels[channel_id]}'s bucket is unavailable, skipping its videos.")
                buckets[channel_id] = None
        return buckets[channel_id]

    def process_subtitle(video:dict) -> bool:
        """Fetches one video. False = YouTube's bot check blocked it: nothing was recorded, and
        the caller pauses and tries the same video again."""
        video_id,channel_id = video["id"],video["channel_id"]
        bucket = bucket_for(channel_id)
        if bucket is None:
            tally["skipped"] += 1
            return True
        ST.set_task(BAR_POSITION,video_id)
        # YouTube may not have finished generating auto-captions the instant a video stops being
        # live: within CFG.SUBTITLE_GRACE_HOURS, no captions means "try again next run".
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        recently_ended = video["end_time"] is not None and (now_utc - video["end_time"]) < timedelta(hours=CFG.SUBTITLE_GRACE_HOURS)
        try:
            outcome = yt.Get_Native_Subtitles(video_id,channel_id,bucket,db=worker_db,rate_limiter=rate_limiter,
                                              legacy_track_id=video["legacy_track_id"],recently_ended=recently_ended,
                                              bar_position=BAR_POSITION)
            breaker.record_success()
            tally[outcome] += 1
        except C.SubtitleBlocked as e:
            # IP-wide, so not this video's fault: no failed run recorded against it.
            worker_db.database.rollback()
            tally["bot_checks"] += 1
            LOG.logger.error(f"YouTube bot check, pausing the subtitle pass for {block_pause} min. ({e})")
            return False
        except Exception as e:
            throttled = isinstance(e,C.SubtitleThrottled)
            if throttled:
                breaker.record_throttle()
                LOG.logger.warning(f"{video_id}: Subtitle download throttled, giving up on this video for this run.")
            elif isinstance(e,C.SubtitleTransientError):
                LOG.logger.warning(f"{e} Retrying next run.")
            else:
                LOG.logger.error(f"{video_id}: Subtitle download error: {e}")
            worker_db.database.rollback()
            gave_up = DB.RecordSubtitleTrackFailure(worker_db.cursor,video_id,channel_id,CFG.SUBTITLE_GIVEUP_AFTER_RUNS)
            worker_db.database.commit()
            tally["gave_up" if gave_up else "failed"] += 1
            if gave_up:
                LOG.logger.warning(f"{video_id}: Failed on {CFG.SUBTITLE_GIVEUP_AFTER_RUNS} separate runs now -- giving up on this video's subtitles.")
        finally:
            ST.set_task(BAR_POSITION,None)
        return True

    ST.set_info(channel="All channels",channel_progress="",phase="Subtitle pass")
    try:
        with LOG.TQDM_Logging():
            with ST.Bar(desc='Subtitles Processed',total=len(videos),bar_format='{desc}: {n_fmt}/{total_fmt}',ncols=80,position=0,leave=False) as bar:
                for video in videos:
                    if breaker.tripped:
                        LOG.logger.warning(f"Circuit breaker tripped -- skipping the remaining {len(videos) - bar.n:,} video(s) this run.")
                        break
                    # A bot check pauses the pass, then retries the same video; each block in a
                    # row doubles the pause. Ctrl+C/SIGTERM interrupts the sleep as usual.
                    while not process_subtitle(video):
                        resume = datetime.now() + timedelta(minutes=block_pause)
                        ST.set_info(phase=f"Paused: YouTube bot check, retrying at {resume:%H:%M}")
                        time.sleep(block_pause * 60)
                        ST.set_info(phase="Subtitle pass")
                        block_pause = min(block_pause * 2,CFG.SUBTITLE_BLOCK_PAUSE_MAX_MINUTES)
                    block_pause = CFG.SUBTITLE_BLOCK_PAUSE_MINUTES
                    bar.update(1)
    finally:
        shutil.rmtree(f"{CFG.DATA_DIRECTORY}/_{CFG.SUBTITLE_TAG}_staging",ignore_errors=True)
        worker_db.Close()

    LOG.logger.info("Subtitle pass complete: " + ", ".join(f"{count:,} {name.replace('_',' ')}" for name,count in tally.items() if count) + f" out of {len(videos):,} video(s).\n")
    return {"queued":len(videos),**tally}

if __name__ == "__main__":
    # Standalone invocation needs its own bootstrap, same as Main.py's top.
    ST.start("Subtitles",LOG.logger)
    AL.start("Subtitles",LOG.logger)
    ST.set_info(phase="Starting up")
    db = DB.PostgresClass()
    DB.EnsureSchema(db.cursor)
    db.database.commit()
    CFG.load_channel_directory(db.cursor)
    s3 = C.H3Client()
    yt = C.YT_API(db)
    # Every channel, including ones no longer processed for chat (channel_directory.process =
    # false, e.g. graduated talents): their videos still need native captions, and their older
    # English tracks still need classifying. PROCESS_ALL = False limits it to CHANNEL_SELECTION.
    channel_names = list(CFG.CHANNEL_DIRECTORY) if CFG.PROCESS_ALL else [CFG.CHANNEL_SELECTION]
    results = run(db,s3,yt,channel_names,force=True)
    if results is not None:
        ST.set_info(results=results) # read by monitoring; written to status_Subtitles.json on exit

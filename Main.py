# Native Stuff
import os,sys,shutil,time,threading
from concurrent.futures import Future,ThreadPoolExecutor,as_completed
from datetime import datetime,timedelta,timezone

sys.path.append(os.getcwd())

# Installed Stuff
from tqdm import tqdm

# Other Project Files
import modules.Settings as CFG
import modules.logconfig as LOG
# chat-downloader's last release needs a fix from patches/ -- applied here, before anything imports it
import modules.Patches as PATCH
_patch_results = PATCH.ensure_chat_downloader()
import chat_downloader
import chat_downloader.errors
import modules.Classes as C
import modules.Database as DB
import modules.Status as ST
import modules.ChannelArchiver as CA
import modules.AudienceDeltas as AD
import modules.Alerts as AL

"""
---------------
About This Tool
---------------

NOTE: THIS WILL NOT DOWNLOAD THE VIDEOS THEMSELVES! Use something like YT-DLP for that.

This tool is designed to download the following from every publically available YT video on a channel:
    1. Video Metadata (Upload Date, Unique ID, Title, etc.)
    2. Video Thumbnail (Best quality it's able to find)
    3. Every Chat, Superchat, Member's Message, and Super Sticker sent in:
        - Livestream VODs (If they haven't been edited and the chat thrown out as concequence)
        - Video Premieres
        - Pre/Post-chat if the stream is currently live, waiting to start, or has just finished
          (only with SKIP_LIVESTREAMS off -- by default those are left for a later run)

Members-only video metadata and thumbnails are collected on every run (they're publicly visible),
but not their chat. Set GET_MEMBERS_CHAT to run a members-only chat pass instead, for channels
flagged members_chat in channel_directory -- chat goes to per-channel *_members tables. (SEE SETTINGS)

----------------
Steps to Operate
----------------

1. Missing database tables are created on first run from the DDLs in sql/ (see sql/README.md).
2. Create an app from the Google Cloud Console and get Oauth 2.0 setup. Download the secrets JSON for it.
3. Make sure all required dependancies are installed from requirements.txt.
4. Read through Settings.py and do the following minimum requirements:
    a. Set the data and secrets folders (QUICK_SETTINGS_DATA / QUICK_SETTINGS_SECRET, or the
       CHONKERS_DATA_DIR / CHONKERS_SECRETS_DIR environment variables).
    b. Fill in DB_Settings.json, S3_Settings.json and Settings.json and place them in your secrets folder.
    c. Pick PROCESS_ALL (every channel_directory row with process = true) or CHANNEL_SELECTION (one channel).
    d. For members-only chat, set up cookies: COOKIES_FROM_BROWSER, or a cookies.txt (READ THE NOTE IN SETTINGS).
5. Start this script (Launch.bat on Windows; see deploy/README.md for an unattended Linux setup).

-------
Credits
-------

xenova created the amazing tool that near effortlessly downloads all the messages from a chat.
I never made it far enough to figure out how and judging by how infinitely better that program is, I probably would've given up.

https://github.com/xenova/chat-downloader

"""

# Live status for Monitor.py (see modules/Status.py)
ST.start("Main",LOG.logger)
# Optional Discord alerts for unattended runs (see modules/Alerts.py)
AL.start("Main",LOG.logger)
for _level,_message in _patch_results:
    LOG.logger.log(_level,_message)
ST.set_info(phase="Starting up")

# Initialize database connection and setup the API calls (shared across all channels)
db = DB.PostgresClass()
DB.EnsureSchema(db.cursor)
db.database.commit()
CFG.load_channel_directory(db.cursor)

def fold_audience(when:str) -> None:
    """Moves staged audience deltas into the rollups (modules/Database.py FoldAudience). Only
    called while no ingestion workers are running."""
    ST.set_info(phase=f"Folding audience stats ({when})")
    counts = DB.FoldAudience(db.database)
    LOG.logger.info(f"Audience fold ({when}): " + ", ".join(f"{k} {v:,}" for k,v in counts.items()))

# Whatever a killed run left staged is folded first, so this run starts from exact rollups.
fold_audience("start of run")
s3 = C.H3Client()
user_bucket = C.H3Bucket(s3.client,CFG.USER_DATA_NAME,CFG.LOCAL_USER_PATH)
yt = C.YT_API(db)

##################################
### THREAD POOL INFRASTRUCTURE ###
##################################
# Channel-independent, shared by every process_channel() run.

tqdm.set_lock(threading.RLock())  # make tqdm bar updates thread-safe

_thread_local = threading.local()
user_id_lock = threading.Lock()
_available_positions = list(range(1, CFG.WORKER_COUNT + 1))  # one bar slot per worker
_position_lock = threading.Lock()
PARSE_RETRY_DELAY = 10  # seconds to wait before retrying a video whose YouTube page came back unparseable

def get_thread_db():
    """Returns a per-thread DB connection. Assigns a stable tqdm bar position on first call."""
    if not hasattr(_thread_local,'db'):
        with _position_lock:
            _thread_local.bar_position = _available_positions.pop(0)
        _thread_local.db = DB.PostgresClass()
    return _thread_local.db

class _RateLimiter:
    """Enforces a minimum gap between chat-download starts across all worker threads."""
    def __init__(self,delay:float):
        self._lock = threading.Lock()
        self._last = 0.0
        self._delay = delay
    def wait(self):
        if self._delay <= 0:
            return
        with self._lock:
            elapsed = time.monotonic() - self._last
            if elapsed < self._delay:
                time.sleep(self._delay - elapsed)
            self._last = time.monotonic()

rate_limiter = _RateLimiter(CFG.REQUEST_DELAY)

# Users have to be done in batches of 50 manually because the API call does not give a "next page" item like the videos....
def Batch_Users(users):
    """Yeilds users in batches of 50"""
    for i in range(0,len(users),50):
        yield users[i:i + 50]

def process_channel(channel_name:str,current_channel:int,channels_total:int) -> int:
    """
    Runs the full video/chat/user pipeline for whichever channel CFG.select_channel() last selected.
    Returns how many errors the channel hit (video errors, failed video detail fetches, an
    unavailable bucket) -- only a channel with 0 is handed to the background compress/archive.
    """

    LOG.logger.info(f"\n{'='*20} Processing channel: {channel_name} | Channel: {current_channel}/{channels_total} | {LOG.TimeCurrent()} | Elapsed: {LOG.TimeDurration()} {'='*20}")
    ST.set_info(channel=channel_name,channel_progress=f"{current_channel}/{channels_total}",phase="Fetching video list")

    # Create the data paths if they don't exist
    for d_path in CFG.DATA_PATHS:
        if os.path.isdir(d_path):
            pass
        else:
            os.makedirs(d_path)

    try:
        channel_bucket = C.H3Bucket(s3.client,CFG.CHANNEL_SUFFIX,CFG.LOCAL_DATA_PATH)
    except C.BucketUnavailableError:
        LOG.logger.error(f"Skipping channel {channel_name}: bucket unavailable.")
        return 1

    #################################
    ### VIDEO AND CHAT PROCESSING ###
    #################################

    # Used for tracking video, chat, and user stats to be output at program completion.
    vid_stats = C.VideoStats()
    all_chat_stats = C.ChatStats()

    LOG.logger.info("\nObtaining all videos from Youtube API...")
    try:
        video_members = yt.Get_All_Videos(channel_bucket) # {video_id: members}
    except Exception as e:
        # A persistent YouTube API failure for one channel shouldn't kill the rest of the run.
        LOG.logger.error(f"Skipping channel {channel_name}: could not fetch video list ({type(e).__name__}: {e}).")
        return 1
    video_ids = list(video_members)
    members_ids = {vid_id for vid_id,members in video_members.items() if members}
    LOG.logger.info(f"Total of {len(video_ids):,} video(s) aquired ({len(members_ids):,} members-only).")

    LOG.logger.info("Pre-loading database state...")
    all_video_records = DB.GetEntries(db.cursor,CFG.DB_TABLES["videos"],"id,processed,login_required,livestream",{"channel_id":CFG.YT_USER_ID})
    video_db_status = {r["id"]: r["processed"] for r in all_video_records}
    LOG.logger.info(f"  {len(video_db_status):,} video record(s) loaded from database.")
    # Videos an earlier run found need a login (age-restricted, members-only, private) can't
    # succeed without cookies, so don't spend API quota or chat requests on them this run.
    login_required_ids = {r["id"] for r in all_video_records if r["login_required"]} if CFG.COOKIES is None else set()
    # A public run only stores members-only videos' details (no chat), and they stay unprocessed so
    # a members chat pass can still pick them up. Once a row exists and the video isn't an
    # upcoming/live stream its details are final -- skip it rather than re-fetching it every run.
    if not CFG.GET_MEMBERS_CHAT:
        members_details_done = {r["id"] for r in all_video_records if r["id"] in members_ids and r["livestream"] is not True}
    else:
        members_details_done = set()

    # known_emote_ids/sorted_nicknames (and the run-wide known_user_ids) are only ever consumed by
    # Get_Messages() below, which never runs when CFG.SKIP_CHAT_DOWNLOAD is set -- skip loading
    # them in that mode.
    if CFG.SKIP_CHAT_DOWNLOAD:
        known_emote_ids:set = set()
        sorted_nicknames:list[str] = []
    else:
        # Public mode's "emotes" table is shared across every channel (PK is channel_id+id), so it
        # must be filtered to this channel; members-only mode already uses a per-channel table.
        emote_filter = {"channel_id":CFG.YT_USER_ID} if CFG.GET_MEMBERS_CHAT is False else None
        known_emote_ids:set = set(r["id"] for r in DB.GetEntries(db.cursor,CFG.DB_TABLES["emotes"],"id",emote_filter))
        LOG.logger.info(f"  {len(known_emote_ids):,} known emote(s) loaded.")

        nickname_entries = DB.GetEntries(db.cursor,CFG.DB_TABLES["nicknames"],"nickname",{"channel_id":CFG.YT_USER_ID})
        sorted_nicknames:list[str] = sorted([e["nickname"] for e in nickname_entries], key=len, reverse=True)
        LOG.logger.info(f"  {len(sorted_nicknames):,} nickname(s) loaded.")

    # End the read-only transaction the preload SELECTs opened -- otherwise this connection sits
    # "idle in transaction" (holding its table locks) for the whole worker phase below.
    db.database.commit()

    unprocessed_ids = [vid_id for vid_id in video_ids if video_db_status.get(vid_id) is not True and vid_id not in login_required_ids and vid_id not in members_details_done]
    LOG.logger.info(f"  {len(unprocessed_ids):,} unprocessed video(s) to fetch.")
    if login_required_ids:
        LOG.logger.info(f"  {len(login_required_ids):,} login-required video(s) skipped (no cookies provided).")
    if members_details_done:
        LOG.logger.info(f"  {len(members_details_done):,} members-only video(s) skipped (details already stored, chat not collected this run).")

    LOG.logger.info("Fetching video details in batches of 50...")
    ST.set_info(phase="Fetching video details")
    video_info_cache:dict[str,C.VideoClass] = {}
    fetch_errors = 0 # Videos whose details couldn't be fetched (not ones the API just doesn't return)
    with LOG.TQDM_Logging():
        with ST.Bar(desc='Video Info Fetched',total=len(unprocessed_ids),bar_format='{desc}: {n_fmt}/{total_fmt}',ncols=80,position=0,leave=False) as fetchbar:
            for i in range(0,len(unprocessed_ids),50):
                batch = unprocessed_ids[i:i+50]
                try:
                    batch_result = yt.Get_Videos_Info_Batch(batch,channel_bucket,members_ids)
                    video_info_cache.update(batch_result)
                except Exception as e:
                    LOG.logger.error(f"Batch fetch failed for {len(batch)} video(s), falling back to individual fetch: {e}",exc_info=True)
                    for vid_id in batch:
                        try:
                            vid = yt.Get_Video_Info(vid_id,channel_bucket,vid_id in members_ids)
                            if vid:
                                video_info_cache[vid_id] = vid
                        except Exception as e2:
                            fetch_errors += 1
                            LOG.logger.error(f"Individual fetch failed for {vid_id}: {e2}",exc_info=True)
                fetchbar.update(len(batch))
    LOG.logger.info(f"{len(video_info_cache):,} video(s) ready for processing.")

    def process_video(video_id:str) -> tuple[C.VideoStats, C.ChatStats]:
        """
        Processes a single video: thumbnail, DB insert/update, chat messages.
        Designed to run in a worker thread — uses its own DB connection via get_thread_db().
        Returns (local_vid_stats, local_chat_stats) so the main thread can aggregate them.
        """
        thread_db = get_thread_db()
        vid = video_info_cache[video_id]
        ST.set_task(_thread_local.bar_position,f"{video_id} {getattr(vid,'title',None) or ''}")
        try:
            return _process_video(video_id,vid,thread_db)
        finally:
            ST.set_task(_thread_local.bar_position,None)

    def _process_video(video_id:str,vid:C.VideoClass,thread_db:DB.PostgresClass) -> tuple[C.VideoStats, C.ChatStats]:
        video_exists = video_id in video_db_status
        local_vid_stats = C.VideoStats()
        local_chat_stats = C.ChatStats()

        #-------------------------#
        #-- GET VIDEO THUMBNAIL --#
        #-------------------------#

        with C.Stage_Bar("Fetching thumbnail",_thread_local.bar_position):
            vid.Get_Thumbnail(channel_bucket)

        #---------------------------------------#
        #-- INSERT/UPDATE VIDEO INTO DATABASE --#
        #---------------------------------------#

        # Shorts can't have a live chat, so there's never a chat log to download -- mark them
        # processed along with the video record itself instead of sending them through Get_Messages.
        is_short = vid.video_type == "short"
        video_entry = {**vid.entry,"processed":True} if is_short else vid.entry

        with C.Stage_Bar("Updating video record",_thread_local.bar_position):
            try:
                if not video_exists:
                    DB.InsertEntries(cursor=thread_db.cursor,table=CFG.DB_TABLES["videos"],data_list=[video_entry])
                else:
                    # A None video_type means this run's Shorts check was inconclusive -- don't let
                    # that wipe out a type an earlier run already worked out.
                    update_data = {k: v for k, v in video_entry.items() if k != "id" and not (k == "video_type" and v is None)}
                    DB.UpdateEntries(thread_db.cursor,CFG.DB_TABLES["videos"],update_data,"id",video_id)
                DB.ReplaceVideoTags(thread_db.cursor,CFG.DB_TABLES["tags"],video_id,vid.entry["channel_id"],vid.tags)
                thread_db.database.commit()
            except Exception:
                # Roll back so a failed insert doesn't leave this worker's connection aborted for
                # every video it processes afterward (a query failure poisons the whole transaction
                # until rolled back -- the connection is reused across videos and channels).
                thread_db.database.rollback()
                raise

        #-----------------------------#
        #-- GET VIDEO CHAT MESSAGES --#
        #-----------------------------#

        if CFG.SKIP_CHAT_DOWNLOAD:
            local_vid_stats.success_videos = 1
        elif vid.members and not CFG.GET_MEMBERS_CHAT:
            # Members-only chat is only collected by a members chat pass (into the *_members
            # tables). Left unprocessed so that pass still picks it up.
            local_vid_stats.success_videos = 1
            LOG.logger.debug(f"{video_id}: Members-only, details stored, chat skipped.")
        elif is_short:
            local_vid_stats.success_videos = 1
            LOG.logger.debug(f"{video_id}: Short, no chat to download.")
        else:
            if CFG.SKIP_LIVESTREAMS and vid.livestream == True:
                local_vid_stats.success_videos = 1
                LOG.logger.info(f"{video_id}: Skipping livestream.")
                rate_limiter.wait()  # Stagger download starts by REQUEST_DELAY across all workers
            else:
                def _mark_processed(compressed:bool=False):
                    """
                    :param compressed: Also set raw_chat_compressed -- only when this download wrote
                        every one of the video's rows (see ChatStats.preexisting_rows), so there's
                        nothing for compress_raw_chat.py to convert or correct.
                    """
                    fields = {"processed":True,"login_required":False}
                    if compressed:
                        fields["raw_chat_compressed"] = True
                    try:
                        DB.UpdateEntries(thread_db.cursor,CFG.DB_TABLES["videos"],fields,"id",video_id)
                        # duration (and therefore messages_per_min) is only known once the video
                        # has actually finished, which is exactly the condition under which
                        # _mark_processed() gets called.
                        DB.FinalizeVideoMessageRate(thread_db.cursor,video_id)
                        thread_db.database.commit()
                    except Exception:
                        thread_db.database.rollback()
                        raise

                try:
                    try:
                        message_stats = yt.Get_Messages(vid,channel_bucket,known_user_ids,sorted_nicknames,db=thread_db,user_id_lock=user_id_lock,known_emote_ids=known_emote_ids,bar_position=_thread_local.bar_position)
                    except chat_downloader.errors.ParsingError:
                        # YouTube occasionally serves a watch page without its ytInitialData (a
                        # throttling/"unusual traffic" interstitial or a truncated response). It's
                        # raised while get_chat() loads the page, before any messages are read or
                        # written, so a single retry after a short wait is safe.
                        LOG.logger.debug(f"{video_id}: Unparseable YouTube page, retrying in {PARSE_RETRY_DELAY}s.")
                        time.sleep(PARSE_RETRY_DELAY)
                        message_stats = yt.Get_Messages(vid,channel_bucket,known_user_ids,sorted_nicknames,db=thread_db,user_id_lock=user_id_lock,known_emote_ids=known_emote_ids,bar_position=_thread_local.bar_position)
                    message_stats.append_all(local_chat_stats)
                    if vid.livestream == False:
                        _mark_processed(compressed=message_stats.preexisting_rows == 0)
                    local_vid_stats.success_videos = 1
                    if vid.livestream == True:
                        local_vid_stats.still_live = 1
                except (chat_downloader.errors.NoChatReplay,chat_downloader.errors.ChatDisabled) as e:
                    # YouTube's API reports a stream as no-longer-live before its chat replay has
                    # actually finished generating -- a NoChatReplay seen too soon after the
                    # stream ended likely means "not ready yet", not "never will exist". Give it
                    # a grace period before treating it as permanent (see CHAT_REPLAY_GRACE_HOURS).
                    # ChatDisabled ("Chat Replay is disabled for this Premiere") is permanent for a
                    # finished video; it's also raised for offline/upcoming streams, but those have
                    # livestream == True and so are left unprocessed for a later run.
                    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
                    recently_ended = vid.actual_end is not None and (now_utc - vid.actual_end) < timedelta(hours=CFG.CHAT_REPLAY_GRACE_HOURS)
                    if vid.livestream == False and not recently_ended:
                        _mark_processed()
                    local_vid_stats.no_chat_videos = 1
                    LOG.logger.warning(f"{video_id}: No Chat Replay available. ({e})")
                    rate_limiter.wait()  # Stagger download starts by REQUEST_DELAY across all workers
                except (chat_downloader.errors.VideoUnplayable,chat_downloader.errors.VideoUnavailable) as e:
                    # VideoUnavailable covers deleted/private videos plus any playability status
                    # chat_downloader doesn't recognise (reported as "<STATUS>: <reason>"). Left
                    # unprocessed -- deleted videos drop out of the channel's video list anyway.
                    local_vid_stats.unavailable_videos = 1
                    LOG.logger.warning(f"{video_id}: Video inaccessible, skipping. ({e})")
                except chat_downloader.errors.LoginRequired as e:
                    if C.is_bot_check(e):
                        # YouTube's bot check also comes back as LOGIN_REQUIRED, but it blocks this
                        # IP, not the video: left unprocessed and not flagged, so the next run retries it.
                        local_vid_stats.error_videos = 1
                        LOG.logger.warning(f"{video_id}: YouTube bot check, will retry next run. ({e})")
                    else:
                        # Age-restricted ("Sign in to confirm your age"), members-only and private videos
                        # all come back as LOGIN_REQUIRED. Left unprocessed since a later run with
                        # suitable cookies (CFG.COOKIES) may be able to get the chat, but flagged so
                        # runs without cookies skip it up front.
                        try:
                            DB.UpdateEntry(thread_db.cursor,CFG.DB_TABLES["videos"],"login_required",True,"id",video_id)
                            thread_db.database.commit()
                        except Exception as db_err:
                            thread_db.database.rollback()
                            LOG.logger.error(f"{video_id}: Failed to flag video as login-required: {db_err}",exc_info=True)
                        local_vid_stats.unavailable_videos = 1
                        LOG.logger.warning(f"{video_id}: Login required, skipping. ({e})")
                    rate_limiter.wait()  # Stagger download starts by REQUEST_DELAY across all workers
                except chat_downloader.errors.ParsingError:
                    # Failed again after the retry above. Not marked processed, so the next run
                    # picks it up; only worth investigating if the same video keeps failing.
                    local_vid_stats.error_videos = 1
                    LOG.logger.warning(f"{video_id}: YouTube returned an unparseable page, will retry next run.")
                    rate_limiter.wait()  # Stagger download starts by REQUEST_DELAY across all workers
                except Exception as u:
                    # Get_Messages (or _mark_processed above) may have left the transaction
                    # aborted -- roll back so this worker's connection is usable for the next video.
                    thread_db.database.rollback()
                    local_vid_stats.error_videos = 1
                    LOG.logger.error(f"{video_id}: Unknown error: {u}",exc_info=True)
                    rate_limiter.wait()  # Stagger download starts by REQUEST_DELAY across all workers

        return local_vid_stats,local_chat_stats

    #################################
    ### VIDEO AND CHAT PROCESSING ###
    #################################

    # Each channel spins up a brand-new ThreadPoolExecutor below, which means brand-new worker
    # threads that have never called get_thread_db() before. Refill the bar-position pool here
    # so those threads have slots to claim — the pool from the previous channel's threads was
    # already fully drained via .pop(0) and never replenished.
    global _available_positions
    _available_positions = list(range(1, CFG.WORKER_COUNT + 1))

    LOG.logger.info(f"Processing videos with {CFG.WORKER_COUNT} worker(s)...")
    ST.set_info(phase="Processing videos")
    with LOG.TQDM_Logging():
        with ST.Bar(desc='Videos Processed',total=len(video_ids),bar_format='{desc}: {n_fmt}/{total_fmt} {postfix}',ncols=80,postfix="",position=0,leave=False) as vidbar:

            def Update_Postfix_Videos():
                return f"Successful: {vid_stats.success_videos:,} | Skipped: {vid_stats.skipped_videos:,} | No Chat: {vid_stats.no_chat_videos:,} | Unavailable: {vid_stats.unavailable_videos:,} | Errors: {vid_stats.error_videos:,}"

            with ThreadPoolExecutor(max_workers=CFG.WORKER_COUNT) as executor:
                futures:dict[Future[tuple[C.VideoStats, C.ChatStats]], str] = {}

                # Pre-skip already-processed or unavailable videos without entering the pool
                for video_id in video_ids:
                    if video_db_status.get(video_id) is True or video_info_cache.get(video_id) is None:
                        vid_stats.skipped_videos += 1
                        vidbar.update(1)
                    else:
                        futures[executor.submit(process_video,video_id)] = video_id

                vidbar.set_postfix_str(Update_Postfix_Videos())

                # Collect results as each worker finishes
                for future in as_completed(futures):
                    video_id = futures[future]
                    try:
                        local_vid_stats,local_chat_stats = future.result()
                        vid_stats.success_videos += local_vid_stats.success_videos
                        vid_stats.no_chat_videos += local_vid_stats.no_chat_videos
                        vid_stats.unavailable_videos += local_vid_stats.unavailable_videos
                        vid_stats.error_videos += local_vid_stats.error_videos
                        vid_stats.still_live += local_vid_stats.still_live
                        local_chat_stats.append_all(all_chat_stats)
                    except Exception as e:
                        vid_stats.error_videos += 1
                        LOG.logger.error(f"Uncaught error for video {video_id}: {e}",exc_info=True)
                    vidbar.set_postfix_str(Update_Postfix_Videos())
                    vidbar.update(1)

    LOG.logger.info("Video and chat processing complete.\n")
    for field in ("success_videos","no_chat_videos","unavailable_videos","error_videos"):
        setattr(run_vid_stats,field,getattr(run_vid_stats,field) + getattr(vid_stats,field))

    #######################
    ### USER PROCESSING ###
    #######################

    # Unprocessed users only ever come from Get_Messages(), which doesn't run when
    # CFG.SKIP_CHAT_DOWNLOAD is set. Any stragglers left over from an earlier interrupted run are
    # picked up by the next run that does download chat (the query isn't channel-scoped).
    if CFG.SKIP_CHAT_DOWNLOAD:
        user_list:list[str] = []
        LOG.logger.info("Skipping user processing (chat download skipped).")
    else:
        LOG.logger.info("Obtaining all unprocessed users from database...")
        ST.set_info(phase="Processing users")
        # Get fresh users from the DB
        unique_users = DB.GetEntries(db.cursor,CFG.DB_TABLES["user_ids"],"id",{"processed":False})
        db.database.commit()  # same reason as after the preload above
        LOG.logger.info(f"Total of {len(unique_users):,} unique user(s) aquired.")

        # List of IDs
        user_list = [str(v) for d in unique_users for v in d.values()]

    if len(user_list) > 0:

        def Update_Postfix_Users():
            return f"Skipped: {all_chat_stats.invalid_users:,}"

        with LOG.TQDM_Logging():
            with ST.Bar(total=len(user_list),desc='Users Processed',bar_format='{desc}: {n_fmt}/{total_fmt} {postfix}',ncols=80,postfix=Update_Postfix_Users(),position=0,leave=False) as userbar:
                for users in Batch_Users(user_list):
                    all_chat_stats.invalid_users += yt.Get_User_Batch(users,user_bucket)
                    userbar.set_postfix_str(Update_Postfix_Users())
                    userbar.update(len(users))

    LOG.logger.info("User processing complete.\n")

    LOG.logger.info("Cleaning up local folders")
    shutil.rmtree(channel_bucket.local_root)
    shutil.rmtree(user_bucket.local_root)
    LOG.logger.info("Local folders deleted")

    LOG.logger.info(f"""
---VIDEO STATISTICS ({channel_name})---

Total Videos:   {len(video_ids):,}
Existing:       {vid_stats.skipped_videos:,}
New/Updated:    {vid_stats.success_videos:,}
Still Live:     {vid_stats.still_live:,}
No Chat:        {vid_stats.no_chat_videos:,}
Unavailable:    {vid_stats.unavailable_videos:,}
Errors:         {vid_stats.error_videos:,}

---CHAT STATISTICS---

To Process:     {all_chat_stats.total_messages:,}
New:            {all_chat_stats.new_messages:,}
Existing:       {all_chat_stats.existing_messages:,}

---USER STATISTICS---

Unique Users:   {len(all_chat_stats.new_user_ids | all_chat_stats.exist_user_ids):,}
New:            {len(all_chat_stats.new_user_ids):,}
Existing:       {len(all_chat_stats.exist_user_ids - all_chat_stats.new_user_ids):,}
Invalid:        {all_chat_stats.invalid_users:,}
""")

    return vid_stats.error_videos + fetch_errors

# Compresses and archives each channel that finishes cleanly in a background thread while the
# next channel processes -- see modules/ChannelArchiver.py. Its status slot sits after the workers'.
archiver = CA.ChannelArchiver(CFG.WORKER_COUNT + 1) if CFG.AUTO_ARCHIVE and not CFG.GET_MEMBERS_CHAT else None

# Every user ID already in user_ids, loaded once per run (not per channel: it's a full read of a
# multi-million-row table). Safe to keep across channels because it only grows -- Get_Messages()
# adds each user it inserts, under user_id_lock, after the row is committed. A user some other
# process inserted meanwhile just makes that insert an ON CONFLICT no-op (and counts as "new" in
# this run's stats). Read through a plain cursor rather than GetEntries so it doesn't build a dict
# per row first. Not needed when chat download is skipped (see process_channel). Named directly:
# CFG.DB_TABLES only exists once select_channel() runs, and user_ids is shared by every channel
# in both public and members mode anyway.
known_user_ids:set = set()
if not CFG.SKIP_CHAT_DOWNLOAD:
    ST.set_info(phase="Loading known user IDs")
    db.cursor.execute("SELECT id FROM user_ids")
    known_user_ids = {row[0] for row in db.cursor}
    db.database.commit()  # don't leave this connection idle in transaction
    LOG.logger.info(f"{len(known_user_ids):,} known user ID(s) loaded.")

channels_with_errors:dict[str,int] = {} # For the end-of-run summary
run_vid_stats = C.VideoStats() # Video counts over every channel, for the status file's results
for channel_index,channel_name in enumerate(CFG.CHANNELS_TO_PROCESS):
    CFG.select_channel(channel_name)
    if not CFG.GET_MEMBERS_CHAT:
        DB.EnsureMessagesPartition(db.cursor,CFG.DB_TABLES["messages"],CFG.YT_USER_ID)
    else:
        DB.EnsureMembersTables(db.cursor,CFG.CHANNEL_SUFFIX)
    AD.TOP_THRESHOLDS[CFG.YT_USER_ID] = DB.GetTopThreshold(db.cursor,CFG.YT_USER_ID)
    db.database.commit()
    channel_errors = process_channel(channel_name,channel_index + 1,len(CFG.CHANNELS_TO_PROCESS))
    if channel_errors:
        channels_with_errors[channel_name] = channel_errors
    # Pre-generated audience stats: this channel's workers are done, so fold what they staged.
    fold_audience(channel_name)
    if archiver is not None:
        if channel_errors == 0:
            archiver.submit(channel_name)
        else:
            LOG.logger.warning(f"{channel_name}: {channel_errors:,} error(s) this run -- skipping compress/archive until a clean run.")

# Subtitle downloading runs as its own pass, after every channel's chat/video processing is
# done, rather than inline per-video -- see Subtitles.py module docstring for why (subtitle
# rate-limit waits used to stall chat throughput on the same worker pool). Reuses this
# process's already-open db/s3/yt so it doesn't re-open connections or re-fire CFG's
# interactive prompts the way a fresh subprocess would.
import Subtitles
subtitle_results = Subtitles.run(db,s3,yt,CFG.CHANNELS_TO_PROCESS)

if archiver is not None:
    ST.set_info(channel=None,channel_progress=None,phase="Waiting for archive")
    archiver.finish()

# The archiver's badge fixes stage moderator deltas too (compress_raw_chat._recompute_pending),
# so fold once more after it has drained.
fold_audience("end of run")

# One-glance summary for the log and the alert webhook (if set) -- the per-channel details are above.
summary_lines = [f"Run finished in {LOG.TimeDurration()}: {len(CFG.CHANNELS_TO_PROCESS):,} channel(s)."]
if channels_with_errors:
    summary_lines.append(f"Channels with errors: " + ", ".join(f"{name} ({count:,})" for name,count in channels_with_errors.items()))
if archiver is not None:
    summary_lines.append(f"Archived: {len(archiver.done):,} channel(s), {archiver.rows:,} message(s)." + (f" Failed: {', '.join(archiver.failed)}" if archiver.failed else ""))
if AL.alert_count():
    summary_lines.append(f"{AL.alert_count():,} error line(s) were posted as alerts during the run.")
run_summary = "\n".join(summary_lines)

# The same, as plain numbers in status_Main.json for monitoring (no names or IDs). A run that
# crashes before here has no results; its state already says so. The in-process subtitle pass's
# counts get their own field so they don't overwrite these.
results = {
    "channels":len(CFG.CHANNELS_TO_PROCESS),
    "channels_with_errors":len(channels_with_errors),
    "videos_ok":run_vid_stats.success_videos,
    "videos_no_chat":run_vid_stats.no_chat_videos,
    "videos_unavailable":run_vid_stats.unavailable_videos,
    "videos_error":run_vid_stats.error_videos,
    "alerts":AL.alert_count() # 0 when no alert webhook is set
}
if archiver is not None:
    results["messages_archived"] = archiver.rows
    results["channels_archive_failed"] = len(archiver.failed)
ST.set_info(results=results)
if subtitle_results is not None:
    ST.set_info(subtitle_results=subtitle_results)
LOG.logger.info(f"\n{run_summary}")
AL.summary(run_summary,problems=bool(channels_with_errors or (archiver is not None and archiver.failed) or AL.alert_count()))
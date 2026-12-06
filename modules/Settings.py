# Native Stuff
import json,os
from sys import exit
from psycopg2.extensions import cursor

##############################
### USER EDITABLE SETTINGS ###
##############################

PROCESS_ALL = True
CHANNEL_SELECTION = "Kiara"
USE_COOKIES = False

# Where cookies come from when they're needed (a members chat pass, or USE_COOKIES): read
# straight from a browser profile at startup as (browser, profile name or path), e.g.
# ("firefox", "ChonkersBot"). None falls back to a hand-exported cookies.txt in the secrets
# folder. Use a Firefox profile only the bot uses -- sign into YouTube there once, then close
# it and leave it closed. Chrome/Edge can't be read on Windows. See modules/BrowserCookies.py.
COOKIES_FROM_BROWSER:tuple[str,str|None]|None = ("firefox", "ChonkersBot")

# Seconds to wait between starting each chat download. The rate limiter enforces this
# gap even across concurrent workers so YouTube isn't hit simultaneously. 0 to disable.
REQUEST_DELAY = 2.0

# Just process video/chat data and skip fetching auto-generated subtitles.
SKIP_SUBTITLE_DOWNLOAD = True

# Caption tracks the subtitle pass fetches per video. "native" is YouTube's auto-caption track
# in the language it transcribed the video in (yt-dlp's "<lang>-orig"), which isn't throttled
# the way translated tracks are. A translated-English pass ("translated:en") may come later.
SUBTITLE_TRACKS = ["native"]

# Starting point (floor) for the adaptive gap between starting one video's subtitle fetch and
# the next -- separate budget from REQUEST_DELAY above, since yt-dlp and chat_downloader are
# different clients hitting YouTube at different points in the pipeline. Only a starting
# point: AdaptiveRateLimiter (modules/Classes.py) grows it whenever a throttle is observed, and
# slowly relaxes it back down after a long clean streak. 8s drew no 429s over 300 videos
# (1,500 requests) in a 2026-12 test; one video's fetch itself takes about 7s.
SUBTITLE_REQUEST_DELAY = 8.0

# yt-dlp's sleep before each of the ~5 requests one video's fetch makes (watch page, player
# calls, caption file), with SUBTITLE_REQUEST_JITTER on top. Kept small on purpose: the gap
# between videos above is the throttle budget. When this was the same 22s as that gap, each
# video took about two minutes.
SUBTITLE_EXTRACT_SLEEP = 1.0

# Upper bound the adaptive delay above is allowed to grow to, no matter how much throttling
# is observed -- a sanity cap so a very strict period slows the run down rather than
# growing the gap indefinitely. Raised from 90s after a real backfill run showed throttling
# still occurring even once the delay had climbed all the way to that ceiling -- anonymous
# (no-cookies) requests appear to need more room than that to fully clear.
SUBTITLE_REQUEST_DELAY_CEILING = 180.0

# Fraction of extra random jitter added on top of SUBTITLE_EXTRACT_SLEEP before it's handed to
# yt-dlp's sleep_interval_requests option, e.g. 0.2 turns 1s into a random value in [1s, 1.2s].
# yt-dlp has no range support for that option and would otherwise sleep the exact same number
# of seconds every time, which is itself a pattern YouTube's throttling can key off of.
# 0 to disable.
SUBTITLE_REQUEST_JITTER = 0.2

# Number of attempts for a subtitle download before giving up -- only retried when the
# failure looks like YouTube throttling (see _is_throttled in Classes.py), not for
# videos that simply have no auto-captions.
SUBTITLE_MAX_ATTEMPTS = 5

# Base for the exponential backoff between throttled subtitle download retries
# (wait = SUBTITLE_BACKOFF_BASE ** attempt).
SUBTITLE_BACKOFF_BASE = 5

# Consecutive throttle-exhausted videos (within one subtitle pass) before giving up on
# subtitles for the rest of that pass, so a blocked IP doesn't get hammered further.
SUBTITLE_CIRCUIT_BREAKER_THRESHOLD = 3

# YouTube's bot check ("Sign in to confirm you're not a bot") blocks every video from this IP,
# so the subtitle pass pauses this many minutes, then tries the same video again. Each block in
# a row doubles the pause, up to SUBTITLE_BLOCK_PAUSE_MAX_MINUTES. Blocked videos aren't
# charged a failed run (SUBTITLE_GIVEUP_AFTER_RUNS).
SUBTITLE_BLOCK_PAUSE_MINUTES = 30
SUBTITLE_BLOCK_PAUSE_MAX_MINUTES = 120

# Separate failed *runs* (throttle-exhausted or an unexpected error; not retries within one
# run) a single video can rack up before it's given up on permanently (its native
# subtitle_tracks row goes from status 'failed' to 'gave_up'). Some videos (seen on a YouTube
# Short) get a real, consistent 429 from YouTube's caption endpoint on every attempt regardless
# of pacing/backoff -- not a transient rate limit at all, just a dead end for that one video --
# so without this they'd be retried, and burn through SUBTITLE_MAX_ATTEMPTS' worth of backoff,
# forever.
SUBTITLE_GIVEUP_AFTER_RUNS = 3

# Number of videos to process in parallel. Download starts are still spaced REQUEST_DELAY apart
# across all workers; lower this if YouTube starts throttling or temporarily blocking requests.
WORKER_COUNT = 6

# Number of users to process in parallel WITHIN each batch of 50. This only parallelizes
# file I/O (PFP downloads, S3 uploads) — the YouTube API call stays one-per-batch and
# sequential, so raising this value does NOT increase API call rate.
USER_WORKER_COUNT = 10

# Hours to keep retrying a just-ended livestream after chat_downloader reports NoChatReplay
# before giving up and marking it processed. YouTube's API flips a stream to "not live"
# before its chat replay actually finishes generating on their end, so a NoChatReplay seen
# too soon after the stream ended doesn't mean the replay will never exist -- it means it
# isn't ready yet. Videos that were never a livestream aren't affected by this grace period
# (a NoChatReplay for those is always permanent).
CHAT_REPLAY_GRACE_HOURS = 24

# Same idea as CHAT_REPLAY_GRACE_HOURS above, but for auto-generated (ASR) subtitles --
# YouTube may not have finished processing captions for a video the instant it stops being
# live, so a video that comes back with no captions this soon after ending gets no
# subtitle_tracks row yet; it's left for a later run to retry. A separate setting
# from CHAT_REPLAY_GRACE_HOURS since caption finalization timing isn't necessarily the same
# as chat replay finalization timing.
SUBTITLE_GRACE_HOURS = 24

# After a channel finishes with no errors, compress (compress_raw_chat.py) and then archive
# (archive_chat.py) its chat in a background thread while the bot moves on to the next channel.
# Channels that had errors are left for a later clean run. Public mode only.
AUTO_ARCHIVE = True
ARCHIVE_COMPRESS_WORKERS = 2 # Parallel S3 conversions in the compress step (each holds one video's chat in memory)
ARCHIVE_MAX_ROWS = 10_000_000 # Messages per Parquet file (~250MB)

# Do not prompt for directories or options, just run the file.
QUICK_SETTINGS = True
# Set these two folders here, or with the CHONKERS_DATA_DIR / CHONKERS_SECRETS_DIR environment variables,
# which win when set -- handy for a server's systemd unit (see deploy/) or to keep a clone unedited.
QUICK_SETTINGS_DATA = os.environ.get("CHONKERS_DATA_DIR") or "path/to/data"
QUICK_SETTINGS_SECRET = os.environ.get("CHONKERS_SECRETS_DIR") or "path/to/secrets"
QUICK_SETTINGS_LOG = False # Write the log to a file (always on when CHONKERS_LOG_DIR is set)

# No screen or person at the keyboard (a server/systemd run): never prompt with dialogs or open a
# browser for the YouTube sign-in -- fail with a logged error instead of waiting forever. Set
# CHONKERS_HEADLESS=1, or it's assumed on Linux/macOS when there's no display.
HEADLESS = os.environ.get("CHONKERS_HEADLESS","").lower() in ("1","true","yes") or     (os.name != "nt" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))

# Database Configuration settngs
DB_VERBOSE = False

# Logging Configuration
DEBUG_LOG_FILE = os.environ.get("CHONKERS_LOG_FILE") or 'Chat_Process_Log' # Used when CONTINUOUS_LOG is set to True. Each service needs its own (two processes can't rotate one file)
LOG_VERBOSE = False # Any debug messages will appear
LOG_NAME = "LOG" # Log file prefix
CONTINUOUS_LOG = True # Create one continuous log file and not separate ones per-run
LOG_DIRECTORY = os.environ.get("CHONKERS_LOG_DIR") or "" # Folder for log files. Blank = the folder the bot was launched from
LOG_RETENTION_DAYS = 30 # CONTINUOUS_LOG starts a new file each midnight and keeps this many old ones

# Alerts (see modules/Alerts.py): posted to the optional "alert_webhook" URL in the secrets folder's
# Settings.json (a Discord webhook). No URL = no alerts.
ALERT_LEVEL = "ERROR" # Lowest log level that gets posted
ALERT_BATCH_SECONDS = 60 # Gather alert lines for this long and post them as one message (CRITICAL posts at once)
ALERT_RUN_SUMMARY = True # Also post a one-message summary when a Main.py run finishes

# Status Display (see modules/Status.py)
# Run "Launch.bat Monitor.py" in a second window to watch the bot -- it reads the status file below.
PROGRESS_BARS = False # Also draw tqdm progress bars in the bot's own console (prone to spamming lines on Windows)
STATUS_INTERVAL = 2.0 # Seconds between status file writes
STATUS_DIRECTORY = os.environ.get("CHONKERS_STATUS_DIR") or "" # Folder for status_<script>.json files. Blank = the folder the bot was launched from

# File Object Prefixes
MEMBERS_ONLY_FLAG = "_members"
DETAIL_TAG = "details"
THUMBNAIL_TAG= "thumbnails"
MESSAGES_TAG = "messages"
SUBTITLE_TAG = "subtitles"
PFP_TAG = "pfp"

if QUICK_SETTINGS is False and HEADLESS:
    exit("QUICK_SETTINGS is False, but there's no screen to show its dialogs on (headless run). Set QUICK_SETTINGS = True.")

if QUICK_SETTINGS is True:
    # Create a log file (In LOG_DIRECTORY)
    LOG = QUICK_SETTINGS_LOG or bool(os.environ.get("CHONKERS_LOG_DIR"))
    # Sets the working directories at launch. I don't recommend keeping secret stuff in the same spot as the data.
    DATA_DIRECTORY = QUICK_SETTINGS_DATA
    SECRETS_DIRECTORY = QUICK_SETTINGS_SECRET
    # Members-only video details are always collected (they're public). Set this to run a
    # members-only CHAT pass instead: only channels with channel_directory.members_chat = true,
    # only their members-only videos, chat written to the *_<suffix>_members tables. Needs cookies.
    GET_MEMBERS_CHAT = False
    # Just process video data and not chat messages
    SKIP_CHAT_DOWNLOAD = False
    # Allow the scraper to timeout if no new messages arrive (False: Good for sitting on a waiting room or stream)
    TIMEOUT = True
    # Don't process currently live or stream reservation chats (Sometimes TIMEOUT being True isn't enough to skip a waiting room or a livestream)
    SKIP_LIVESTREAMS = True
else:
    from tkinter import filedialog,messagebox # Only needed here; servers often don't have tkinter installed
    # Create a log file (In LOG_DIRECTORY)
    LOG = messagebox.askyesno("Logging","Do you want to write the console log to file?")
    # Sets the working directories at launch. I don't recommend keeping secret stuff in the same spot as the data.
    DATA_DIRECTORY = filedialog.askdirectory(title="Specify directory for data to be downloaded to")
    SECRETS_DIRECTORY = filedialog.askdirectory(title="Specify directory where Secrets and/or Cookies are")
    # Members-only video details are always collected. This runs a members-only CHAT pass instead (see above).
    GET_MEMBERS_CHAT = messagebox.askyesno("Members-Only Chat","Run a Members-Only chat pass? (Only channels flagged members_chat. BE SURE COOKIES ARE UP-TO-DATE)")
    # Just process video data and not chat messages
    SKIP_CHAT_DOWNLOAD = messagebox.askyesno("Skip Chat Download","Process only video data and not the chat messages?")
    # Allow the scraper to timeout if no new messages arrive (False: Good for sitting on a waiting room or stream)
    TIMEOUT = messagebox.askyesno("Chat Timeout","Do you want the chat scraper to timeout?\n(Pick no if you want it to keep watching a livestream.)")
    # Don't process currently live or stream reservation chats (Sometimes TIMEOUT being True isn't enough to skip a waiting room or a livestream)
    SKIP_LIVESTREAMS = messagebox.askyesno("Skip Livestreams","Do you want to skip any livestreams or waiting rooms?")

#####################################
### OTHER SETTINGS (DO NOT TOUCH) ###
#####################################

# Will exit if either folder dialog boxes were closed
if DATA_DIRECTORY == "" or SECRETS_DIRECTORY == "":
    exit()
if not os.path.isdir(SECRETS_DIRECTORY):
    exit(f"Secrets folder not found: {SECRETS_DIRECTORY}. Set QUICK_SETTINGS_SECRET in modules/Settings.py or the CHONKERS_SECRETS_DIR environment variable.")

# Settings for the Oauth 2.0 Configuration used by the YT_API Class.
CLIENT_SECRETS_FILE = f'{SECRETS_DIRECTORY}/client_secret.json'  # Download this from Google Cloud Console
TOKEN_PICKLE_FILE = f'{SECRETS_DIRECTORY}/token.pickle'# Will be created on first launch

with open(f"{SECRETS_DIRECTORY}/Settings.json",'r') as file:
    gen_settings = json.load(file)

USER_DATA_NAME = gen_settings["user_data_name"]
ALERT_WEBHOOK:str = gen_settings.get("alert_webhook") or ""

# Needed to access chat messages from member's only videos. Either read from a browser profile
# (COOKIES_FROM_BROWSER, above) or a cookies.txt exported by hand with a browser addin.
# NOTE: Once you've exported the cookies, CLOSE that browser (or user agent) and do not open/use until this program finishes.
# Keeping the browser open tends to make the YT cookies reset and break the access to member's only videos.
if GET_MEMBERS_CHAT is False and USE_COOKIES is False:
    COOKIES = None
elif COOKIES_FROM_BROWSER is not None:
    from modules.BrowserCookies import export_browser_cookies
    try:
        COOKIES = export_browser_cookies(*COOKIES_FROM_BROWSER)
    except RuntimeError as e:
        exit(f"COOKIES_FROM_BROWSER: {e}")
else:
    COOKIES = f"{SECRETS_DIRECTORY}/cookies.txt"

# These folders will be automatically created if they don't exist. It's where the JSON files and thumbnails will be saved to.
LOCAL_USER_PATH = f"{DATA_DIRECTORY}/{USER_DATA_NAME}"

# Video details/thumbnails go to details/ + thumbnails/ for public videos and details_members/ +
# thumbnails_members/ for members-only ones, per video (every run collects both kinds now).
def video_detail_tag(members:bool) -> str:
    return f"{DETAIL_TAG}{MEMBERS_ONLY_FLAG}" if members else DETAIL_TAG

def video_thumbnail_tag(members:bool) -> str:
    return f"{THUMBNAIL_TAG}{MEMBERS_ONLY_FLAG}" if members else THUMBNAIL_TAG

# User details keep their old split: details_members/ in the user bucket during a members chat pass.
USER_DETAIL_TAG = DETAIL_TAG if GET_MEMBERS_CHAT is False else f"{DETAIL_TAG}{MEMBERS_ONLY_FLAG}"

# Edit the template provided and stuff it in your secrets folder
with open(f"{SECRETS_DIRECTORY}/DB_Settings.json",'r') as file:
    db_settings = json.load(file)

# Auto-filled out data from the settings file and other settings
DB_USR = db_settings["DB_USR"]
DB_PASS = db_settings["DB_PASS"]
DB_HOST = db_settings["DB_HOST"]
DB_PORT = db_settings["DB_PORT"]
DB_NAME = db_settings["db_name"]

# Populated by load_channel_directory() once a DB connection exists (see Main.py).
CHANNEL_DIRECTORY:dict[str,dict[str,str]] = {}
CHANNELS_TO_PROCESS:list[str] = []

def load_channel_directory(cursor:cursor) -> None:
    """
    Loads channel metadata from the channel_directory table (replaces the old settings.json
    channel_directory section) and computes which channels to process this run. Call once with
    an open DB cursor before select_channel().
    """
    global CHANNEL_DIRECTORY,CHANNELS_TO_PROCESS

    # Processing order: by branch (branches.sort_order), talents before that branch's official
    # channels, then oldest debut first. name is a final tiebreak so same-day debuts stay stable.
    # Mirrored by the processed_status view's processing_order -- keep the two in sync.
    cursor.execute('''
        SELECT cd.name, cd.user_id, cd.db_suffix, cd."group", cd.process, cd.members_chat
        FROM channel_directory cd
        JOIN branches b ON b.name = cd.branch
        ORDER BY b.sort_order, (cd.channel_type = 'official'), cd.debut, cd.name
    ''')
    rows = cursor.fetchall()
    CHANNEL_DIRECTORY = {name:{"user_id":user_id,"db_suffix":db_suffix,"group":group,"members_chat":members_chat} for name,user_id,db_suffix,group,process,members_chat in rows}

    # PROCESS_ALL loops over every entry in CHANNEL_DIRECTORY flagged "process" instead of just CHANNEL_SELECTION.
    # A members chat pass is further limited to channels flagged members_chat (ones you hold a
    # membership for) -- every other channel's members-only videos would just fail with LoginRequired.
    if PROCESS_ALL:
        CHANNELS_TO_PROCESS = [name for name,_,_,_,process,members_chat in rows if process and (members_chat or not GET_MEMBERS_CHAT)]
    else:
        if GET_MEMBERS_CHAT and not CHANNEL_DIRECTORY[CHANNEL_SELECTION]["members_chat"]:
            exit(f"{CHANNEL_SELECTION} isn't flagged members_chat in channel_directory -- nothing to do in a members chat pass.")
        CHANNELS_TO_PROCESS = [CHANNEL_SELECTION]

def select_channel(channel_name:str) -> None:
    """Recomputes all channel-specific derived settings (paths, DB tables, YT IDs) for the given channel."""
    global CHANNEL_SELECTION,CHANNEL_SELECTOR,CHANNEL_SUFFIX,LOCAL_DATA_PATH,DATA_PATHS
    global DB_TABLES,YT_USER_ID,YT_CHANNEL_ID,UPLOAD_PLAYLIST,MEMBERS_ONLY_PLAYLIST,PLAYLISTS

    CHANNEL_SELECTION = channel_name
    CHANNEL_SELECTOR = CHANNEL_DIRECTORY[CHANNEL_SELECTION]
    CHANNEL_SUFFIX = CHANNEL_SELECTOR["db_suffix"]

    # The main data path used elsewhere in code
    LOCAL_DATA_PATH = f"{DATA_DIRECTORY}/{CHANNEL_SUFFIX}"

    DATA_PATHS = [
        f"{LOCAL_DATA_PATH}/{video_detail_tag(False)}",
        f"{LOCAL_DATA_PATH}/{video_detail_tag(True)}",
        f"{LOCAL_DATA_PATH}/{video_thumbnail_tag(False)}",
        f"{LOCAL_DATA_PATH}/{video_thumbnail_tag(True)}",
        f"{LOCAL_DATA_PATH}/{MESSAGES_TAG}",
        f"{LOCAL_DATA_PATH}/{SUBTITLE_TAG}",
        f"{LOCAL_USER_PATH}/{USER_DETAIL_TAG}",
        f"{LOCAL_USER_PATH}/{PFP_TAG}"
    ]

    # emotes, nicknames, and nickname_matches were merged from per-channel
    # emotes_<suffix>/nicknames_<suffix>/nickname_matches_<suffix> tables into single
    # channel_id-keyed tables. The *_members variants were not part of that merge and
    # still use the old per-channel naming.
    #
    # videos was already fully merged (earlier, separately) into one channel_id-keyed
    # table for BOTH public and members-only videos, distinguished by its "members"
    # column -- there's no separate videos_<suffix>_members table at all anymore.
    if GET_MEMBERS_CHAT is False:
        DB_TABLES = {
            "emotes":"emotes",
            "messages":f"messages_{CHANNEL_SUFFIX}",
            "nickname_matches":"nickname_matches",
            "nicknames":"nicknames",
            "videos":"videos",
            "tags":"tags",
            "user_ids":"user_ids",
            "subtitles":"subtitles"
        }
    else:
        DB_TABLES = {
            "emotes":f"emotes_{CHANNEL_SUFFIX}{MEMBERS_ONLY_FLAG}",
            "messages":f"messages_{CHANNEL_SUFFIX}{MEMBERS_ONLY_FLAG}",
            "nickname_matches":f"nickname_matches_{CHANNEL_SUFFIX}{MEMBERS_ONLY_FLAG}",
            "nicknames":"nicknames",
            "videos":"videos",
            "tags":"tags",
            "user_ids":"user_ids",
            "subtitles":f"subtitles_{CHANNEL_SUFFIX}{MEMBERS_ONLY_FLAG}"
        }

    # Auto-filled out data for Youtube data
    YT_USER_ID = CHANNEL_SELECTOR["user_id"] # UserID of the selected member
    YT_CHANNEL_ID = "UC" + YT_USER_ID
    UPLOAD_PLAYLIST = "UU" + YT_USER_ID # Hidden playlist containing ALL publically accessible Youtube Videos, Livestream VODs, and Shorts.
    MEMBERS_ONLY_PLAYLIST = "UUMO" + YT_USER_ID # Hiiden playlist containing ALL non-privated member's only Youtube Videos, Livestream VODs, and Shorts.

    # (playlist_id, members) pairs Get_All_Videos reads. A public run reads both, since members-only
    # video details are public; a members chat pass only needs the members-only videos.
    PLAYLISTS = [(UPLOAD_PLAYLIST,False),(MEMBERS_ONLY_PLAYLIST,True)] if GET_MEMBERS_CHAT is False else [(MEMBERS_ONLY_PLAYLIST,True)]

def channel_targets(channel_name:str) -> tuple[str,str,str]:
    """
    (channel_id, public messages partition, S3 bucket) for a channel, without touching the
    globals select_channel() sets -- safe to call from a background thread while the main
    thread is working on a different channel. Public mode naming only.
    """
    entry = CHANNEL_DIRECTORY[channel_name]
    return entry["user_id"],f"messages_{entry['db_suffix']}",entry["db_suffix"]

if os.path.exists(f"{SECRETS_DIRECTORY}/S3_Settings.json"):
    # Edit the template provided and stuff it in your secrets folder
    with open(f"{SECRETS_DIRECTORY}/S3_Settings.json",'r') as file:
        s3_settings = json.load(file)

    # Auto-filled out data from the settings file and other settings
    ENDPOINT_URL = s3_settings["endpoint_url"]
    ENDPOINT_ID = s3_settings["aws_access_key_id"]
    ENDPOINT_KEY = s3_settings["aws_secret_access_key"]
    ENDPOINT_REGION = s3_settings["region_name"]

    S3_ENABLED = True
else:
    S3_ENABLED = False
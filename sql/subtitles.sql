-- Generated from the live database schema by the maintainer's schema export script --
-- do not hand-edit. Change the database, then re-export, or edits are lost on the next export.
-- See sql/README.md for the order these files must be run in on a fresh database.

-- pg_trgm: the trigram operator class behind idx_subtitle_cues_text_trgm (text search in any
-- language). It's a trusted extension: a role with CREATE on the database can create it,
-- otherwise run this line once as a superuser before the bot's first start.
CREATE EXTENSION IF NOT EXISTS pg_trgm;


-- One row per (video, caption track): what was fetched and what it is. Replaced the flat
-- subtitles table on 2026-12-02 (renamed subtitles_legacy, dropped 2026-12-20; subtitles is a view).
-- kind: 'native' = YouTube's auto-caption track in the language it transcribed the video in
-- (yt-dlp's '<lang>-orig'; never throttled); 'translated' = YouTube's machine translation of
-- it (e.g. English from Japanese; source_language says from what); 'legacy' = an English track
-- fetched before tracks existed, until the native pass classifies it as native or translated.
-- language is the primary subtag ('en' for en-US), language_tag the full code YouTube gave.
-- status: 'ok' (cues stored), 'no_captions', 'failed' (the last run was throttled or hit an
-- error; fail_count counts such runs), 'gave_up' (CFG.SUBTITLE_GIVEUP_AFTER_RUNS failed runs),
-- 'gone' (private, removed, members-only or age-restricted). Subtitles.py queues a video while
-- it has no native row or its native row is 'failed' (DB.GetSubtitleQueue). A video whose
-- captions aren't ready yet after it ends gets no row, so it's simply queued again.
-- s3_key is the parsed cue JSON on S3, subtitles/<id>/<kind>.<language>.json: one language,
-- YouTube's raw text, HTML-unescaped (pre-2026-12 subtitles/<id>.json objects were rewritten
-- into this layout on 2026-12-23). At most one native track per video.
-- cue_count counts the cues in that JSON; the stored rows can be fewer (drop corrections).
-- glossary_hash: the subtitle glossary the stored cue text was corrected with (see
-- subtitle_glossary; NULL = raw YouTube text, as stored before Phase 4b). corrected_cues: how
-- many stored cues differ from the raw JSON (changed or dropped). subtitle_glossary.py apply
-- re-derives tracks whose hash differs from the current glossary's.
-- Off-language native tracks are kept as they are: when YouTube transcribed a video in a
-- language other than its channel's (e.g. a Japanese stream as Korean or Thai: a wrong guess,
-- or the talent really speaking it), that is the only transcript YouTube has. Analyses filter
-- them out: keep native tracks in their branch's language (JP/Stars 'ja', EN/Stars_EN 'en',
-- ID 'id'; ID talents also stream in English, so add 'en' there when English streams count),
-- or use the wrong-language flag in subtitle_track_stats.

-- public.subtitle_tracks definition

-- Drop table

-- DROP TABLE public.subtitle_tracks;

CREATE TABLE public.subtitle_tracks (
	track_id int4 GENERATED ALWAYS AS IDENTITY NOT NULL,
	video_id text NOT NULL,
	channel_id text NOT NULL,
	kind text NOT NULL,
	language text NULL,
	language_tag text NULL,
	source_language text NULL,
	status text NOT NULL,
	fail_count int4 DEFAULT 0 NOT NULL,
	cue_count int4 DEFAULT 0 NOT NULL,
	fetched_at timestamptz NULL,
	ytdlp_version text NULL,
	s3_key text NULL,
	glossary_hash text NULL,
	corrected_cues int4 NULL,
	CONSTRAINT pk_subtitle_tracks PRIMARY KEY (track_id),
	CONSTRAINT subtitle_tracks_video_kind_language_key UNIQUE NULLS NOT DISTINCT (video_id, kind, language),
	CONSTRAINT subtitle_tracks_channel_directory_fk FOREIGN KEY (channel_id) REFERENCES public.channel_directory(user_id),
	CONSTRAINT subtitle_tracks_video_id_fk FOREIGN KEY (video_id) REFERENCES public.videos(id),
	CONSTRAINT subtitle_tracks_kind_check CHECK ((kind = ANY (ARRAY['native'::text, 'translated'::text, 'legacy'::text]))),
	CONSTRAINT subtitle_tracks_language_check CHECK (((status <> 'ok'::text) OR (language IS NOT NULL))),
	CONSTRAINT subtitle_tracks_status_check CHECK ((status = ANY (ARRAY['ok'::text, 'no_captions'::text, 'failed'::text, 'gave_up'::text, 'gone'::text])))
);
CREATE INDEX idx_subtitle_tracks_channel ON public.subtitle_tracks USING btree (channel_id, kind, language);
CREATE UNIQUE INDEX idx_subtitle_tracks_one_native ON public.subtitle_tracks USING btree (video_id) WHERE (kind = 'native'::text);


-- Caption cues, one row per cue of a subtitle_tracks row, in seq order. The old table's FTS
-- index was dropped (10 scans ever, useless for Japanese). idx_subtitle_cues_text_trgm (pg_trgm
-- GIN) serves LIKE/ILIKE '%...%' text search in any language, Japanese included (3+ characters):
-- built CONCURRENTLY on 2026-12-20, after the native backfill (47 min, 11 GB for 257M cues, about
-- 0.035 GB per 1,000 hours). Join subtitle_tracks and filter by channel and kind, as the subtitles
-- view does. Without the trigram index the key alone is about 0.09 GB per 1,000 hours. A first,
-- identical build attempt the same evening coincided with the database server's NVMe dropping off
-- the bus; don't rebuild it casually. Don't aggregate this table on
-- the server: statistics come from the per-track rollups, and recomputes run on the PC from S3.

-- public.subtitle_cues definition

-- Drop table

-- DROP TABLE public.subtitle_cues;

CREATE TABLE public.subtitle_cues (
	track_id int4 NOT NULL,
	seq int4 NOT NULL,
	start_ms int4 NOT NULL,
	end_ms int4 NOT NULL,
	text text NOT NULL,
	CONSTRAINT pk_subtitle_cues PRIMARY KEY (track_id, seq),
	CONSTRAINT subtitle_cues_track_id_fk FOREIGN KEY (track_id) REFERENCES public.subtitle_tracks(track_id) ON DELETE CASCADE
);
CREATE INDEX idx_subtitle_cues_text_trgm ON public.subtitle_cues USING gin (text gin_trgm_ops);


-- public.subtitles definition

-- Compatibility view: the old subtitles columns (channel_id, video_id, language, seq,
-- start_ms, end_ms, text) plus kind and source_language, over every track with status 'ok'.
-- Old queries keep working, but a video can now have several tracks (e.g. native Japanese and
-- translated English), so filter on language and kind: kind = 'native' is what was actually
-- said. Read-only; the fetch code writes subtitle_tracks and subtitle_cues. The members-only
-- subtitles_<talent>_members tables are separate and unchanged.


CREATE OR REPLACE VIEW public.subtitles AS
SELECT t.channel_id,
    t.video_id,
    t.language,
    c.seq,
    (c.start_ms)::bigint AS start_ms,
    (c.end_ms)::bigint AS end_ms,
    c.text,
    t.kind,
    t.source_language
   FROM (subtitle_cues c
     JOIN subtitle_tracks t ON ((t.track_id = c.track_id)))
  WHERE (t.status = 'ok'::text);

-- Generated from the live database schema by the maintainer's schema export script --
-- do not hand-edit. Change the database, then re-export, or edits are lost on the next export.
-- See sql/README.md for the order these files must be run in on a fresh database.

-- Per-track speech statistics, one row per 'ok' subtitle_tracks row of any kind (filter on
-- subtitle_tracks.kind = 'native' for what the talent said). Written at ingest by
-- Get_Native_Subtitles from the cues in memory; backfills and recomputes (stats_method below
-- modules/SubtitleText.STATS_METHOD) by build_subtitle_stats.py on the PC, from the S3 JSON --
-- never by aggregating subtitle_cues on the server. Measures (modules/SubtitleText.py):
-- speech_ms is the union of cue intervals; tokens are words (Japanese: MeCab/unidic tokens
-- without punctuation); tokens_per_speech_min is the speaking pace; oov_pct is the share of
-- tokens the dictionary (ja) or wordfreq (en, id) doesn't know, NULL for other languages.
-- Pace index = tokens_per_speech_min / subtitle_language_baseline.median_tokens_per_speech_min.
-- Wrong-language track: oov_pct > 3x its language's median_oov_pct with 10+ minutes of speech
-- (e.g. a stream YouTube transcribed as Japanese that isn't). Tiny tracks give silly rates (a
-- few words in seconds of speech): filter on speech_ms (e.g. 5+ minutes) before averaging.
-- glossary_hash: the glossary whose corrections and tokenizer dictionary the counts used
-- (NULL = none); build_subtitle_stats.py recomputes rows made with another one.

-- public.subtitle_track_stats definition

-- Drop table

-- DROP TABLE public.subtitle_track_stats;

CREATE TABLE public.subtitle_track_stats (
	track_id int4 NOT NULL,
	stats_method int2 NOT NULL,
	cue_count int4 NOT NULL,
	speech_ms int8 NOT NULL,
	duration_s int8 NULL,
	speech_coverage_pct numeric(8,2) NULL,
	tokens int4 NOT NULL,
	chars int4 NOT NULL,
	oov_pct numeric(6,2) NULL,
	tokens_per_speech_min numeric(8,2) NULL,
	computed_at timestamptz DEFAULT now() NOT NULL,
	glossary_hash text NULL,
	CONSTRAINT pk_subtitle_track_stats PRIMARY KEY (track_id),
	CONSTRAINT subtitle_track_stats_track_id_fk FOREIGN KEY (track_id) REFERENCES public.subtitle_tracks(track_id) ON DELETE CASCADE
);


-- Per-language medians over native tracks' subtitle_track_stats, refreshed by
-- build_subtitle_stats.py: the denominator of the pace index and the yardstick of the
-- wrong-language flag (see subtitle_track_stats). A few rows; safe to join anywhere.

-- public.subtitle_language_baseline definition

-- Drop table

-- DROP TABLE public.subtitle_language_baseline;

CREATE TABLE public.subtitle_language_baseline (
	language text NOT NULL,
	tracks int4 NOT NULL,
	median_tokens_per_speech_min numeric(8,2) NULL,
	median_oov_pct numeric(6,2) NULL,
	updated_at timestamptz DEFAULT now() NOT NULL,
	CONSTRAINT pk_subtitle_language_baseline PRIMARY KEY (language)
);


-- Vocabulary rollup: how often each talent used each term, per caption language and year,
-- over native tracks (wrong-language tracks left out), terms used 3+ times. Rebuilt in one
-- transaction by build_subtitle_stats.py from its local cache of per-track term counts, not
-- maintained at ingest (that would be ~1-2k upserts per video on the database disk), so it's as
-- fresh as its last rebuild. Terms (modules/SubtitleText.py): Japanese content words in
-- dictionary form (MeCab/unidic: nouns, verbs, adjectives; the glossary's dictionary terms,
-- e.g. talent names, counted whole); other languages lowercased words, minus en/id stopwords.
-- videos = how many native tracks used the term that year. Read by channel_id (the key's
-- leading column), never aggregated across the whole table in a dashboard.

-- public.subtitle_terms definition

-- Drop table

-- DROP TABLE public.subtitle_terms;

CREATE TABLE public.subtitle_terms (
	channel_id text NOT NULL,
	language text NOT NULL,
	year int2 NOT NULL,
	term text NOT NULL,
	uses int4 NOT NULL,
	videos int4 NOT NULL,
	CONSTRAINT pk_subtitle_terms PRIMARY KEY (channel_id, language, year, term),
	CONSTRAINT subtitle_terms_channel_directory_fk FOREIGN KEY (channel_id) REFERENCES public.channel_directory(user_id)
);

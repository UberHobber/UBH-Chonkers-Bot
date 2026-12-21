-- Generated from the live database schema by the maintainer's schema export script --
-- do not hand-edit. Change the database, then re-export, or edits are lost on the next export.
-- See sql/README.md for the order these files must be run in on a fresh database.

-- RETIRED: no longer written since 2026-12-20, and nothing reads it; it is dropped, with
-- record_subtitle_stats(), in the subtitles cleanup. Use subtitle_track_stats instead, which
-- covers every language. It held per-video, per-language totals from the old English-only
-- pass: cue count, whitespace word count (meaningless for Japanese, so only native 'en' and
-- 'id' tracks were recorded at the end) and summed cue duration.

-- public.video_subtitle_stats definition

-- Drop table

-- DROP TABLE public.video_subtitle_stats;

CREATE TABLE public.video_subtitle_stats (
	video_id text NOT NULL,
	channel_id text NOT NULL,
	language text NOT NULL,
	total_subtitles int8 DEFAULT 0 NOT NULL,
	total_words int8 DEFAULT 0 NOT NULL,
	speech_duration_ms int8 DEFAULT 0 NOT NULL,
	subtitles_per_min numeric NULL,
	words_per_min numeric NULL,
	speech_coverage_pct numeric NULL,
	CONSTRAINT video_subtitle_stats_pkey PRIMARY KEY (video_id, language),
	CONSTRAINT video_subtitle_stats_channel_directory_fk FOREIGN KEY (channel_id) REFERENCES public.channel_directory(user_id),
	CONSTRAINT video_subtitle_stats_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.videos(id)
);


-- public.record_subtitle_stats definition

-- RETIRED with video_subtitle_stats (see above): the bot no longer calls it.

CREATE OR REPLACE FUNCTION public.record_subtitle_stats(p_video_id text, p_channel_id text, p_language text, p_total_subtitles bigint, p_total_words bigint, p_speech_duration_ms bigint)
 RETURNS void
 LANGUAGE sql
AS $function$
    INSERT INTO public.video_subtitle_stats
        (video_id, channel_id, language, total_subtitles, total_words, speech_duration_ms,
         subtitles_per_min, words_per_min, speech_coverage_pct)
    SELECT p_video_id, p_channel_id, p_language, p_total_subtitles, p_total_words, p_speech_duration_ms,
        ROUND((p_total_subtitles / (NULLIF(v.duration,0) / 60.0))::numeric, 2),
        ROUND((p_total_words / (NULLIF(v.duration,0) / 60.0))::numeric, 2),
        ROUND((p_speech_duration_ms / 1000.0 / NULLIF(v.duration,0) * 100)::numeric, 2)
    FROM public.videos v
    WHERE v.id = p_video_id
    ON CONFLICT (video_id, language) DO UPDATE
    SET channel_id = EXCLUDED.channel_id,
        total_subtitles = EXCLUDED.total_subtitles,
        total_words = EXCLUDED.total_words,
        speech_duration_ms = EXCLUDED.speech_duration_ms,
        subtitles_per_min = EXCLUDED.subtitles_per_min,
        words_per_min = EXCLUDED.words_per_min,
        speech_coverage_pct = EXCLUDED.speech_coverage_pct;
$function$;

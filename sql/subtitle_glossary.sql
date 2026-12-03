-- Generated from the live database schema by the maintainer's schema export script --
-- do not hand-edit. Change the database, then re-export, or edits are lost on the next export.
-- See sql/README.md for the order these files must be run in on a fresh database.

-- The subtitle glossary (modules/SubtitleGlossary.py): correct terms -- talent names and
-- nicknames, fan terms, game and slang terms -- one row per term. It feeds two things: the
-- tokenizer dictionary (in_dictionary: kept whole and counted as known when
-- modules/SubtitleText.py counts tokens and terms; off for names that are also ordinary words,
-- such as まつり) and the targets of subtitle_corrections. language NULL = every language;
-- channel_id NULL = everyone's tracks. kind: name, fan_term, game, slang, other. Content, not
-- code: edited with subtitle_glossary.py (export to CSV, edit, import), and the user decides
-- what goes in. Any change to it or to the rules changes the glossary hash
-- (SubtitleGlossary.current_hash), which subtitle_tracks.glossary_hash and
-- subtitle_track_stats.glossary_hash are compared with.

-- public.subtitle_glossary definition

-- Drop table

-- DROP TABLE public.subtitle_glossary;

CREATE TABLE public.subtitle_glossary (
	term_id int4 GENERATED ALWAYS AS IDENTITY NOT NULL,
	language text NULL,
	channel_id text NULL,
	term text NOT NULL,
	reading text NULL,
	kind text DEFAULT 'other'::text NOT NULL,
	in_dictionary bool DEFAULT true NOT NULL,
	note text NULL,
	added_at timestamptz DEFAULT now() NOT NULL,
	CONSTRAINT pk_subtitle_glossary PRIMARY KEY (term_id),
	CONSTRAINT subtitle_glossary_term_key UNIQUE NULLS NOT DISTINCT (language, channel_id, term),
	CONSTRAINT subtitle_glossary_channel_directory_fk FOREIGN KEY (channel_id) REFERENCES public.channel_directory(user_id),
	CONSTRAINT subtitle_glossary_kind_check CHECK ((kind = ANY (ARRAY['name'::text, 'fan_term'::text, 'game'::text, 'slang'::text, 'other'::text])))
);


-- Rules that fix YouTube's consistent mis-hearings in stored caption text, one per wrong form.
-- action 'replace': pattern -> the subtitle_glossary term (term_id); plain patterns are
-- case-insensitive whole words (any substring in ja/zh), keep a possessive 's, and spaces match
-- any whitespace; is_regex patterns are used as written (case-sensitive unless (?i)). action
-- 'drop': the cue is removed when the whole cue (sound tags removed) matches -- for ASR noise
-- such as the 'Heat. Heat.' music hallucination; term_id is NULL. Scoped by language and
-- channel_id (NULL = everyone). enabled false turns a rule off: the next apply restores the raw
-- text it had changed, since text is always re-derived from the raw S3 JSON. Applied at ingest
-- (Get_Native_Subtitles) and by subtitle_glossary.py apply; check it with subtitle_glossary.py
-- check (a dry run with sample cues) before applying. Native tracks only: translations are
-- YouTube's own output.

-- public.subtitle_corrections definition

-- Drop table

-- DROP TABLE public.subtitle_corrections;

CREATE TABLE public.subtitle_corrections (
	rule_id int4 GENERATED ALWAYS AS IDENTITY NOT NULL,
	action text DEFAULT 'replace'::text NOT NULL,
	term_id int4 NULL,
	language text NOT NULL,
	channel_id text NULL,
	pattern text NOT NULL,
	is_regex bool DEFAULT false NOT NULL,
	enabled bool DEFAULT true NOT NULL,
	note text NULL,
	added_at timestamptz DEFAULT now() NOT NULL,
	CONSTRAINT pk_subtitle_corrections PRIMARY KEY (rule_id),
	CONSTRAINT subtitle_corrections_pattern_key UNIQUE NULLS NOT DISTINCT (language, channel_id, pattern),
	CONSTRAINT subtitle_corrections_channel_directory_fk FOREIGN KEY (channel_id) REFERENCES public.channel_directory(user_id),
	CONSTRAINT subtitle_corrections_term_fk FOREIGN KEY (term_id) REFERENCES public.subtitle_glossary(term_id),
	CONSTRAINT subtitle_corrections_action_check CHECK ((action = ANY (ARRAY['replace'::text, 'drop'::text]))),
	CONSTRAINT subtitle_corrections_term_check CHECK (((action = 'replace'::text) = (term_id IS NOT NULL)))
);

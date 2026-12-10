-- =============================================================================
-- Build the pre-computed edge summary used by graph creation.
--
-- Run ONLY against the DEV database first (shishito), never straight on prod:
--
--   psql -h <dev-host> -p <dev-port> -U <user> -d causalehr \
--        -v src=public.predication -v min_pmids=5 \
--        -f doc/perf/01_build_edge_summary.sql
--
-- Variables (optional):
--   src        source predication table        (default: public.predication)
--   min_pmids  smallest evidence threshold kept (default: 5)
--              Graph requests whose min_pmids_degreeN is below this value
--              automatically fall back to the old (slow) query path.
--
-- What it creates (all new objects; nothing existing is altered or dropped
-- except a previous edge_summary built by this same script):
--   public.edge_summary        materialized view, one row per (subject, object, predicate)
--   public.edge_summary_meta   one-row table recording how the view was built
--   indexes on the view, plus one index on the source table used to load
--   evidence sentences when a user clicks an edge.
--
-- Takes a while on 130M rows. It disables the statement timeout for THIS
-- session only; the server-wide setting is not changed.
-- Undo with doc/perf/99_drop_edge_summary.sql.
-- =============================================================================

\set ON_ERROR_STOP on
\if :{?src}
\else
  \set src public.predication
\endif
\if :{?min_pmids}
\else
  \set min_pmids 5
\endif

\echo Building edge_summary from :src with min_pmids >= :min_pmids

SET statement_timeout = 0;          -- this session only
SET work_mem = '1GB';               -- this session only, speeds up the GROUP BY
SET maintenance_work_mem = '2GB';   -- this session only, speeds up index builds

\timing on

DROP MATERIALIZED VIEW IF EXISTS public.edge_summary;

CREATE MATERIALIZED VIEW public.edge_summary AS
SELECT
    p.subject_cui,
    p.object_cui,
    p.predicate,
    MODE() WITHIN GROUP (ORDER BY p.subject_name) AS subject_name,
    MODE() WITHIN GROUP (ORDER BY p.object_name)  AS object_name,
    COUNT(DISTINCT p.pmid)::int                   AS n_pmids,
    ARRAY_AGG(DISTINCT p.pmid ORDER BY p.pmid)    AS pmids
FROM :src p
WHERE p.subject_cui IS NOT NULL
  AND p.object_cui  IS NOT NULL
GROUP BY p.subject_cui, p.object_cui, p.predicate
HAVING COUNT(DISTINCT p.pmid) >= :min_pmids
WITH DATA;

-- Unique key: lets the view be refreshed with REFRESH ... CONCURRENTLY later.
CREATE UNIQUE INDEX edge_summary_spo_uidx
    ON public.edge_summary (subject_cui, object_cui, predicate);

-- One index per direction: each BFS hop looks up edges by subject OR by object.
CREATE INDEX edge_summary_subject_idx
    ON public.edge_summary (subject_cui, predicate, n_pmids);
CREATE INDEX edge_summary_object_idx
    ON public.edge_summary (object_cui, predicate, n_pmids);

ANALYZE public.edge_summary;

CREATE TABLE IF NOT EXISTS public.edge_summary_meta (
    id           int PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    source_table text        NOT NULL,
    min_pmids    int         NOT NULL,
    edge_count   bigint      NOT NULL,
    built_at     timestamptz NOT NULL DEFAULT now()
);

INSERT INTO public.edge_summary_meta (id, source_table, min_pmids, edge_count, built_at)
SELECT 1, :'src', :min_pmids, COUNT(*), now() FROM public.edge_summary
ON CONFLICT (id) DO UPDATE
   SET source_table = EXCLUDED.source_table,
       min_pmids    = EXCLUDED.min_pmids,
       edge_count   = EXCLUDED.edge_count,
       built_at     = EXCLUDED.built_at;

-- Index on the source table so "load evidence for this edge" is a quick lookup.
-- CONCURRENTLY: readers and writers of the source table are not blocked.
CREATE INDEX CONCURRENTLY IF NOT EXISTS predication_spo_idx
    ON :src (subject_cui, object_cui, predicate);

ANALYZE :src;

SELECT * FROM public.edge_summary_meta;

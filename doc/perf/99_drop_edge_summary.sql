-- =============================================================================
-- Undo doc/perf/01_build_edge_summary.sql.
-- After this, graph creation automatically uses the old query path again.
--
--   psql ... -v src=public.predication -f doc/perf/99_drop_edge_summary.sql
-- =============================================================================

\set ON_ERROR_STOP on
\if :{?src}
\else
  \set src public.predication
\endif

SET statement_timeout = 0;

DROP MATERIALIZED VIEW IF EXISTS public.edge_summary;
DROP TABLE IF EXISTS public.edge_summary_meta;

-- predication_spo_idx lives in the source table's schema.
SELECT format('DROP INDEX CONCURRENTLY IF EXISTS %I.predication_spo_idx',
              split_part(:'src', '.', 1)) AS drop_stmt \gset
:drop_stmt;

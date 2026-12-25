-- Finds Blockscout consensus blocks that differ from the canonical chain in /tmp/canonical.csv
-- ("number,\x<hash>" rows: 2000 canonical blocks below each known break). Read-only: only temp tables.
\set ON_ERROR_STOP on
\pset footer off

CREATE TEMP TABLE canon(number bigint PRIMARY KEY, hash bytea NOT NULL);
\copy canon FROM '/tmp/canonical.csv' WITH (FORMAT csv)

CREATE TEMP TABLE wrong AS
SELECT b.number, b.hash
FROM blocks b JOIN canon c USING (number)
WHERE b.consensus AND b.hash <> c.hash;

-- Contiguous ranges of canonical.csv; an orphan run starting at a window's first block may be deeper than the window.
CREATE TEMP TABLE windows AS
SELECT min(number) AS first, max(number) AS last
FROM (SELECT number, number - row_number() OVER (ORDER BY number) AS grp FROM canon) t
GROUP BY grp;

\echo
\echo '== Wrong consensus blocks, per orphan run'
SELECT r.first, r.last, r.blocks,
       CASE WHEN w.first IS NOT NULL THEN 'reaches window start: may be deeper' ELSE '' END AS note
FROM (SELECT min(number) AS first, max(number) AS last, count(*) AS blocks
      FROM (SELECT number, number - row_number() OVER (ORDER BY number) AS grp FROM wrong) t
      GROUP BY grp) r
LEFT JOIN windows w ON w.first = r.first
ORDER BY r.first;

\echo
\echo '== Total'
SELECT count(*) AS wrong_blocks FROM wrong;

\echo
\echo '== Argument for Explorer.Chain.Block.set_refetch_needed/1'
\pset tuples_only on
\pset format unaligned
SELECT '[' || coalesce(string_agg(number::text, ', ' ORDER BY number), '') || ']' FROM wrong;

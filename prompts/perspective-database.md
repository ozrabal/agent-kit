## Focus: database
This change touches migrations or the schema. Review it as a database specialist; leave general style aside.
Check: data loss (dropped or narrowed columns, destructive defaults), reversibility (a working down
migration or a stated reason), locking and long rewrites on large tables, backfills done in one transaction,
indexes for new foreign keys and queries, NOT NULL without a default on existing rows, and code that reads
the new schema before the migration has run (deploy order).

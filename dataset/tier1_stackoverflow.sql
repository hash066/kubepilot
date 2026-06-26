-- Tier 1b — Stack Overflow public dump on BigQuery.
-- Google hosts the full SO corpus at `bigquery-public-data.stackoverflow`. This query
-- pulls questions tagged with framework/k8s tags that contain a fenced <code> block big
-- enough to be a real log dump, preferring questions with an accepted answer (the answer
-- text is a strong weak-signal for the eventual `reason` label).
--
-- Run with: python -m dataset.tier1_stackoverflow   (wraps this query; see that file)
-- Cost note: scans the posts table — use --dry-run first to see bytes billed.

SELECT
  q.id                                   AS question_id,
  q.title                                AS title,
  q.tags                                 AS tags,
  -- first fenced code block in the body (the log dump)
  REGEXP_EXTRACT(q.body, r'(?s)<code>(.*?)</code>') AS code_block,
  a.body                                 AS accepted_answer_html,
  CONCAT('https://stackoverflow.com/q/', CAST(q.id AS STRING)) AS url
FROM `bigquery-public-data.stackoverflow.posts_questions` AS q
LEFT JOIN `bigquery-public-data.stackoverflow.posts_answers` AS a
  ON a.id = q.accepted_answer_id
WHERE
  q.tags IS NOT NULL
  AND (
    REGEXP_CONTAINS(q.tags, r'(spring-boot|node\.js|django|flask|ruby-on-rails|go|\.net|postgresql|redis|nginx|kubernetes|jvm)')
  )
  -- must contain something log-shaped inside a code block
  AND REGEXP_CONTAINS(q.body, r'(?i)(Exception|Traceback|panic:|FATAL|\bERROR\b|caused by|stack trace|SIGSEGV|OOM|nil pointer|EADDRINUSE)')
  AND LENGTH(REGEXP_EXTRACT(q.body, r'(?s)<code>(.*?)</code>')) BETWEEN 120 AND 6000
  AND q.creation_date > TIMESTAMP('2019-01-01')
ORDER BY q.score DESC
LIMIT @row_limit

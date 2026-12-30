"""Flink job: 1-minute tumbling windows over finished tailorings.

Reads tailoring.completed and upserts one row per user per minute, plus a row
for all users, into tailoring_window_stats: tailorings, p95 latency (request to
saved resume) and mean ATS score. Part of the local streaming experiment
(PLAN_STREAMING.md); the app doesn't depend on it.

Windows use the time in the event, so replaying the topic gives the same rows.
A window is written once an event at least 5 seconds past its end arrives, so
the newest one waits for the next tailoring. --bounded reads what's in the topic
now, writes every window and exits.

Setup, from streaming/ (macOS or x86 Linux; PyFlink has no Linux ARM build).
Needs Java 17, with JAVA_HOME set:

  uv venv --python 3.11 .venv
  echo 'setuptools<81' > .venv/build.txt
  uv pip install --python .venv/bin/python -b .venv/build.txt apache-flink==2.2.2
  M=https://repo1.maven.org/maven2 F=$M/org/apache/flink
  curl --create-dirs --output-dir jars --remote-name-all \
    $F/flink-sql-connector-kafka/5.1.0-2.2/flink-sql-connector-kafka-5.1.0-2.2.jar \
    $F/flink-connector-jdbc-core/4.1.0-2.2/flink-connector-jdbc-core-4.1.0-2.2.jar \
    $F/flink-connector-jdbc-postgres/4.1.0-2.2/flink-connector-jdbc-postgres-4.1.0-2.2.jar \
    $M/io/openlineage/openlineage-java/1.32.0/openlineage-java-1.32.0.jar \
    $M/io/openlineage/openlineage-sql-java/1.32.0/openlineage-sql-java-1.32.0.jar \
    $M/org/postgresql/postgresql/42.7.15/postgresql-42.7.15.jar

Run. The table is created when the API starts with STREAMING_TAILORING=true:

  .venv/bin/python window_stats.py --db localhost:5432/jobtracker --user app --password app
"""

import argparse
import os
from pathlib import Path

os.environ["TZ"] = "UTC"  # the JDBC sink writes window_start in the JVM's time zone

from pyflink.table import EnvironmentSettings, TableEnvironment  # noqa: E402

SOURCE = """
CREATE TABLE completed (
  user_id STRING,
  latency_s DOUBLE,
  ats_score INT,
  completed_at TIMESTAMP_LTZ(3),
  WATERMARK FOR completed_at AS completed_at - INTERVAL '5' SECOND
) WITH (
  'connector' = 'kafka',
  'topic' = 'tailoring.completed',
  'properties.bootstrap.servers' = '{kafka}',
  'properties.group.id' = 'window-stats',
  'scan.startup.mode' = 'earliest-offset',
  {bounded}
  'format' = 'json',
  'json.timestamp-format.standard' = 'ISO-8601'
)"""

SINK = """
CREATE TABLE window_stats (
  window_start TIMESTAMP(3),
  user_id STRING,
  tailorings INT,
  p95_latency_s DOUBLE,
  avg_ats_score DOUBLE,
  PRIMARY KEY (window_start, user_id) NOT ENFORCED
) WITH (
  'connector' = 'jdbc',
  'url' = 'jdbc:postgresql://{db}',
  'table-name' = 'tailoring_window_stats',
  'username' = '{user}',
  'password' = '{password}'
)"""

# PERCENTILE interpolates between the two nearest values.
QUERY = """
INSERT INTO window_stats
SELECT window_start, COALESCE(user_id, 'all'), CAST(COUNT(*) AS INT),
       PERCENTILE(latency_s, 0.95), AVG(CAST(ats_score AS DOUBLE))
FROM TABLE(TUMBLE(TABLE completed, DESCRIPTOR(completed_at), INTERVAL '1' MINUTE))
GROUP BY window_start, window_end, GROUPING SETS ((user_id), ())"""


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--kafka", default="localhost:19092")
    p.add_argument("--db", required=True, help="host:port/database")
    p.add_argument("--user", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--bounded", action="store_true")
    a = p.parse_args()

    env = TableEnvironment.create(EnvironmentSettings.in_streaming_mode())
    config = env.get_config()
    jars = sorted((Path(__file__).parent / "jars").resolve().glob("*.jar"))
    config.set("pipeline.jars", ";".join(j.as_uri() for j in jars))
    config.set("table.local-time-zone", "UTC")
    config.set("parallelism.default", "1")
    # A partition with no events must not hold every window open.
    config.set("table.exec.source.idle-timeout", "5 s")

    env.execute_sql(SOURCE.format(
        kafka=a.kafka, bounded="'scan.bounded.mode' = 'latest-offset'," if a.bounded else ""))
    env.execute_sql(SINK.format(db=a.db, user=a.user, password=a.password))
    env.execute_sql(QUERY).wait()


if __name__ == "__main__":
    main()

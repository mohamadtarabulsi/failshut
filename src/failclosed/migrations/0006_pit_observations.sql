-- A bitemporal series: every version of every observation is kept.
-- A restatement is a new row with the same event_time and a later knowledge_time.
CREATE TABLE IF NOT EXISTS pit_observations (
    series_id      text        NOT NULL,
    event_time     timestamptz NOT NULL,
    knowledge_time timestamptz NOT NULL,
    value          numeric     NOT NULL,
    PRIMARY KEY (series_id, event_time, knowledge_time),
    CHECK (knowledge_time >= event_time)
);
CREATE INDEX IF NOT EXISTS pit_observations_known_idx ON pit_observations (series_id, knowledge_time);

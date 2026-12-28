-- On-demand, single snapshot of the collector and the read-only attached application database.
WITH admitted AS MATERIALIZED (
    SELECT m.created_at,
           CASE
             WHEN k.msg_id IS NULL OR k.content IS NOT m.content
               OR json_extract(k.source_json,'$.talker') IS NOT m.talker
               OR json_extract(k.source_json,'$.created_at') IS NOT m.created_at
               OR json_extract(k.source_json,'$.is_send') IS NOT m.is_send THEN 0
             WHEN json_array_length(k.ids)=0 OR EXISTS (
               SELECT 1 FROM json_each(k.ids) j
               LEFT JOIN appstate.knowledge_shadow s ON s.space=k.space AND s.id=j.value
               WHERE s.id IS NULL OR s.revision<=0 OR s.conflict_id IS NOT NULL
                  OR json_extract(s.payload,'$.deleted') IS NOT 0
                  OR EXISTS (SELECT 1 FROM appstate.knowledge_outbox o
                             WHERE o.space=k.space AND o.id=s.id)
             ) THEN 1 ELSE 2
           END AS stage
    FROM messages m
    LEFT JOIN appstate.knowledge_sources k
      ON k.space=:space AND k.account_id=m.account_id AND k.msg_id=m.msg_id
    WHERE m.type=1
      AND NOT EXISTS (SELECT 1 FROM appstate.conversation_exclusions e
                      WHERE e.account_id=m.account_id AND e.talker=m.talker)
      AND NOT EXISTS (SELECT 1 FROM appstate.knowledge_meta p
                      WHERE p.space=:space AND p.key='withdrawal:'||m.account_id||':'||m.msg_id)
), totals AS (
    SELECT count(*) AS allowed,count(*) FILTER (WHERE stage=0) AS waiting,
           min(created_at) FILTER (WHERE stage=0) AS oldest,
           count(*) FILTER (WHERE stage=2) AS confirmed
    FROM admitted
), media AS (
    SELECT count(*) FILTER (WHERE type=34) AS voice,count(*) FILTER (WHERE type=3) AS images,
           count(*) FILTER (WHERE type=43) AS video,count(*) FILTER (WHERE type=49) AS mixed
    FROM messages m WHERE type IN (3,34,43,49)
      AND NOT EXISTS (SELECT 1 FROM appstate.conversation_exclusions e
                      WHERE e.account_id=m.account_id AND e.talker=m.talker)
)
SELECT totals.*,media.*,unixepoch()*1000 AS checked,
    (SELECT max(last_success)*1000 FROM collection_state) AS collected,
    (SELECT value FROM appstate.knowledge_meta WHERE space=:space AND key='last_selection') AS selected,
    (SELECT value FROM appstate.knowledge_meta WHERE space=:space AND key='last_confirmation') AS received,
    (SELECT value FROM appstate.knowledge_meta WHERE space=:space AND key='supports_source_withdrawal') AS supported,
    (SELECT count(*) FROM appstate.knowledge_outbox o JOIN appstate.knowledge_shadow s
        ON s.space=o.space AND s.id=o.id WHERE o.space=:space
        AND (s.conflict_id IS NULL OR o.action='withdraw')) AS queued,
    (SELECT count(*) FROM appstate.knowledge_outbox WHERE space=:space AND action='withdraw') AS withdrawals,
    (SELECT count(*) FROM appstate.knowledge_rooms WHERE space=:space AND desired IS NOT NULL) AS policies,
    (SELECT count(*) FROM appstate.knowledge_shadow WHERE space=:space AND conflict_id IS NOT NULL) AS conflicts,
    (SELECT count(*) FROM appstate.knowledge_ack_outbox WHERE space=:space) AS acknowledgements
FROM totals,media;

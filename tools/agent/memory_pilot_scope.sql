-- Run locally on the device with both inputs opened read-only. The main database
-- supplies messages. Attach the inbox database AS appstate before reading this file.
-- Use SQLite list mode, "|" separator, headers off and bail on error. Pipe directly
-- into audit_memory_pilot.py --phone-scope - without persisting per-source metadata.
PRAGMA query_only=ON;
PRAGMA temp_store=MEMORY;
BEGIN;

WITH current_space AS (
    SELECT CASE WHEN count(*)=1 THEN max(space) END AS space
    FROM appstate.knowledge_meta WHERE key='cursor'
), legacy AS (
    SELECT m.account_id,m.msg_id,m.talker,m.is_send,m.created_at,
        CASE WHEN s.base_ref IS NULL THEN 'u'
             WHEN s.talker IS NOT m.talker OR s.content IS NOT m.content
                OR count(q.ref)=0 OR min(q.segment)<>0 OR max(q.segment)+1<>count(q.ref)
                OR count(DISTINCT q.segment)<>count(q.ref)
                OR sum(length(json_extract(q.source_json,'$.content'))) IS NOT length(m.content)
                OR sum(q.created_at IS NOT m.created_at
                    OR json_extract(q.source_json,'$.is_send') IS NOT m.is_send
                    OR q.state NOT IN ('done','pending','failed'))>0 THEN 'x'
             WHEN count(q.ref)=sum(q.state='done') THEN 'd'
             WHEN sum(q.state='failed')>0 THEN 'f'
             WHEN sum(q.state='pending')>0 THEN 'p'
             ELSE 'x' END AS status
    FROM messages m
    LEFT JOIN appstate.source_snapshots s ON s.account_id=m.account_id AND s.msg_id=m.msg_id
    LEFT JOIN appstate.queued_sources q ON q.base_ref=s.base_ref AND q.revision=s.revision
    WHERE m.type=1 AND NOT EXISTS (
        SELECT 1 FROM appstate.conversation_exclusions e
        WHERE e.account_id=m.account_id AND e.talker=m.talker
    )
    GROUP BY m.account_id,m.msg_id
)
SELECT CASE WHEN part.value IS NULL THEN '-' ELSE substr(lower(hex(sha3(part.value,256))),1,24) END,
       CASE WHEN h.revision>0 AND h.conflict_id IS NULL AND o.id IS NULL
             AND r.remote_excluded=0 AND r.desired IS NULL AND r.operation IS NULL
             AND k.content=m.content AND json_extract(k.source_json,'$.talker')=t.talker
             AND json_extract(k.source_json,'$.is_send')=t.is_send
             AND json_extract(k.source_json,'$.created_at')=t.created_at
             AND json_extract(h.payload,'$.revision')=h.revision
             AND json_extract(h.payload,'$.record_id')=part.value
             AND json_extract(h.payload,'$.occurred_at')=t.created_at
             AND json_extract(h.payload,'$.sent_by_owner')=t.is_send
             AND json_extract(h.payload,'$.deleted')=0
             AND json_extract(h.payload,'$.state')='active'
            THEN t.status ELSE 'x' END,
       coalesce(length(json_extract(h.payload,'$.text')),0),
       CASE WHEN r.room_id IS NULL THEN '-' ELSE substr(lower(hex(sha3(r.room_id,256))),1,24) END,
       coalesce(h.revision,0),t.talker LIKE '%@chatroom'
FROM legacy t CROSS JOIN current_space a
JOIN messages m ON m.account_id=t.account_id AND m.msg_id=t.msg_id
LEFT JOIN appstate.knowledge_sources k
 ON k.space=a.space AND k.account_id=t.account_id AND k.msg_id=t.msg_id
LEFT JOIN json_each(k.ids) part
LEFT JOIN appstate.knowledge_shadow h ON h.space=a.space AND h.id=part.value
LEFT JOIN appstate.knowledge_rooms r ON r.space=a.space
 AND r.room_id=json_extract(h.payload,'$.room_id')
 AND r.account_id=t.account_id AND r.talker=t.talker
LEFT JOIN appstate.knowledge_outbox o ON o.space=a.space AND o.id=part.value;

SELECT 'meta',unixepoch(),count(*),coalesce(sum(type=1),0),
    (SELECT count(*) FROM appstate.conversation_exclusions),
    (SELECT count(*) FROM appstate.knowledge_sources),
    (SELECT count(*) FROM appstate.knowledge_outbox),
    (SELECT value FROM appstate.knowledge_meta WHERE key='epoch'
        AND space=(SELECT CASE WHEN count(*)=1 THEN max(space) END
                   FROM appstate.knowledge_meta WHERE key='cursor'))
FROM messages;
ROLLBACK;

"""Execute the shipped collector SQL against synthetic plaintext source databases."""

import pathlib
import sqlite3
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]


class ImportedHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.source = pathlib.Path(self.directory.name) / "source.db"
        self.cache = pathlib.Path(self.directory.name) / "cache.db"
        self.src = sqlite3.connect(self.source)
        self.columns = [
            "msgId",
            "msgSvrId",
            "type",
            "status",
            "isSend",
            "isShowTimer",
            "createTime",
            "talker",
            "content",
            "imgPath",
            "reserved",
            "lvbuffer",
            "transContent",
            "transBrandWording",
            "talkerId",
            "bizClientMsgId",
            "bizChatId",
            "bizChatUserId",
            "msgSeq",
            "flag",
            "solitaireFoldInfo",
            "historyId",
        ]
        self.src.execute(
            "CREATE TABLE message("
            + ",".join(x + (" INTEGER PRIMARY KEY" if x == "msgId" else "") for x in self.columns)
            + ")"
        )
        self.src.execute("CREATE TABLE rcontact(username,nickname,conRemark,type)")
        self.addCleanup(self.src.close)

    def add(self, key: int, text: str = "合成资料", when: int = 1700000000000) -> None:
        data: list[int | str | None] = [None] * len(self.columns)
        for name, value in [
            ("msgId", key),
            ("msgSvrId", key + 10000),
            ("type", 1),
            ("isSend", 1),
            ("createTime", when),
            ("talker", "fixture-room"),
            ("content", text),
        ]:
            data[self.columns.index(name)] = value
        self.src.execute("INSERT INTO message VALUES(" + ",".join("?" for _ in data) + ")", data)
        self.src.commit()

    def collect(self, full: bool = False) -> None:
        script = (ROOT / "assets/collector.sh").read_text()
        sql = script.split('cat > "$SQL_FILE" <<SQL\n', 1)[1].split("\nSQL\n", 1)[0]
        sql = (
            sql.replace(" KEY '$DB_KEY'", "")
            .replace("$SOURCE_DB", str(self.source))
            .replace("$ACCOUNT_ID", "a" * 32)
            .replace("$FULL_RESCAN", "1" if full else "0")
        )
        sql = "\n".join(x for x in sql.splitlines() if not x.startswith("."))
        with sqlite3.connect(self.cache, uri=True) as c:
            c.executescript(sql)

    def count(self):
        with sqlite3.connect(self.cache) as c:
            return c.execute("SELECT count(*) FROM messages").fetchone()[0]

    def test_progress_uses_current_versions_and_every_receipt(self):
        for key in range(1, 6):
            self.add(key)
        self.collect()
        with sqlite3.connect(self.cache) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                ATTACH ':memory:' AS appstate;
                CREATE TABLE appstate.knowledge_sources(
                    space,account_id,msg_id,content,source_json,ids);
                CREATE TABLE appstate.knowledge_shadow(space,id,revision,conflict_id,payload);
                CREATE TABLE appstate.knowledge_outbox(space,id,action);
                CREATE TABLE appstate.knowledge_rooms(space,desired);
                CREATE TABLE appstate.knowledge_meta(space,key,value);
                CREATE TABLE appstate.knowledge_ack_outbox(space,id);
                CREATE TABLE appstate.conversation_exclusions(account_id,talker);
                UPDATE messages SET type=34 WHERE msg_id=4;
                UPDATE messages SET talker='private' WHERE msg_id=5;
                INSERT INTO appstate.conversation_exclusions
                    SELECT account_id,talker FROM messages WHERE msg_id=5;
                INSERT INTO appstate.knowledge_sources
                    SELECT 'owner',account_id,msg_id,content,
                    json_object('talker',talker,'is_send',is_send,'created_at',created_at),
                    CASE WHEN msg_id=1 THEN '["a","b"]' ELSE '["c"]' END
                    FROM messages WHERE msg_id IN (1,2);
                INSERT INTO appstate.knowledge_shadow VALUES
                    ('owner','a',1,NULL,'{"deleted":false}'),('owner','b',0,NULL,'{}'),
                    ('owner','c',2,NULL,'{"deleted":false}');
                INSERT INTO appstate.knowledge_outbox VALUES ('owner','b','upsert');
                INSERT INTO appstate.knowledge_ack_outbox VALUES ('owner','c'),('other','d');
            """)
            sql = (ROOT / "assets/knowledge-progress.sql").read_text()
            progress = db.execute(sql, {"space": "owner"}).fetchone()
            self.assertEqual(
                (progress["allowed"], progress["confirmed"], progress["waiting"]), (3, 1, 1)
            )
            self.assertEqual(
                (progress["voice"], progress["queued"], progress["acknowledgements"]), (1, 1, 1)
            )
            db.execute("UPDATE messages SET is_send=0 WHERE msg_id=2")
            changed = db.execute(sql, {"space": "owner"}).fetchone()
            self.assertEqual((changed["waiting"], changed["confirmed"]), (2, 0))

    def test_large_restore_after_high_water_mark(self):
        self.add(1)
        self.add(2)
        self.collect()
        for key in range(3, 1503):
            self.add(key, "历史导入", 1600000000000 + key)
        self.collect()
        self.assertEqual(self.count(), 1502)
        self.collect()
        self.assertEqual(self.count(), 1502)

    def test_capture_mode_tracks_collection_not_later_sync_time(self):
        self.add(100)
        self.collect()
        with sqlite3.connect(self.cache) as c:
            c.execute("UPDATE collection_state SET last_success=1800000000")
        self.add(101, "实时新增", 1800000001000)
        self.add(102, "源端延迟", 1700000000000)
        self.add(2, "回填旧记录", 1500000000000)
        self.collect()
        with sqlite3.connect(self.cache) as c:
            modes = dict(c.execute("SELECT msg_id,capture_mode FROM message_capture"))
            times = dict(c.execute("SELECT msg_id,created_at FROM messages"))
        self.assertEqual(modes, {100: "historical", 101: "live", 102: "delayed", 2: "historical"})
        self.assertEqual(times[102], 1700000000000)
        self.collect(full=True)
        with sqlite3.connect(self.cache) as c:
            self.assertEqual(
                dict(c.execute("SELECT msg_id,capture_mode FROM message_capture")), modes
            )

    def test_restore_finds_old_id_below_checkpoint_without_manual_rescan(self):
        self.add(1)
        self.add(100)
        self.collect()
        self.add(2, "旧消息", 1500000000000)
        self.collect()
        self.assertEqual(self.count(), 3)
        self.collect(full=True)
        self.assertEqual(self.count(), 3)

    def test_forced_rescan_refreshes_old_revision_with_unchanged_count(self):
        self.add(1, "旧版本")
        self.add(100)
        self.collect()
        self.src.execute("UPDATE message SET content='修订' WHERE msgId=1")
        self.src.commit()
        self.collect()
        with sqlite3.connect(self.cache) as c:
            self.assertEqual(
                c.execute("SELECT content FROM messages WHERE msg_id=1").fetchone()[0], "旧版本"
            )
        self.collect(full=True)
        with sqlite3.connect(self.cache) as c:
            self.assertEqual(
                c.execute("SELECT content FROM messages WHERE msg_id=1").fetchone()[0], "修订"
            )

    def test_rescan_preserves_archived_originals_and_updates_current_versions(self):
        self.add(1, "保留原文")
        self.add(2, "旧版本")
        self.collect()
        self.src.execute("DELETE FROM message WHERE msgId=1")
        self.src.execute("UPDATE message SET content='修订' WHERE msgId=2")
        self.src.commit()
        self.collect(full=True)
        with sqlite3.connect(self.cache) as c:
            self.assertEqual(
                c.execute("SELECT msg_id,content FROM messages ORDER BY msg_id").fetchall(),
                [(1, "保留原文"), (2, "修订")],
            )


if __name__ == "__main__":
    unittest.main()

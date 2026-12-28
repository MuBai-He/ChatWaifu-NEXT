package com.mubai.infoinbox;

import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import java.util.UUID;
import org.json.JSONArray;
import org.json.JSONObject;

/** A withdrawal is a durable use restriction. The original archive and manual edits stay local. */
final class SourceWithdrawal {
  private SourceWithdrawal() {}

  // Reserved non-hash metadata spaces are device-wide. Changing servers cannot revive a message.
  static boolean blocked(SQLiteDatabase db, String base) {
    try (Cursor c = db.rawQuery("SELECT 1 FROM knowledge_meta WHERE space='withdrawn' AND key=?",
        new String[] {base})) {
      return c.moveToFirst();
    }
  }

  static boolean hidden(SQLiteDatabase db, String local) {
    try (Cursor c = db.rawQuery("SELECT 1 FROM knowledge_meta WHERE space='withdrawn_local' AND key=?",
        new String[] {local})) {
      return c.moveToFirst();
    }
  }

  static boolean contains(SQLiteDatabase db, JSONObject source) throws Exception {
    if (source.has("account_id") && source.has("talker") && source.has("msg_id")
        && blocked(db, MemoryStore.reference(new JSONObject(source,
            new String[] {"account_id", "talker", "msg_id"})))) return true;
    JSONArray evidence = source.optJSONArray("evidence");
    if (evidence != null)
      for (int i = 0; i < evidence.length(); i++)
        if (contains(db, evidence.getJSONObject(i))) return true;
    return false;
  }

  static boolean blockedRef(SQLiteDatabase db, String id) {
    int end = id.lastIndexOf(":part:");
    return end > 0 && blocked(db, id.substring(0, end));
  }

  static void mark(SQLiteDatabase db, String base) {
    db.execSQL("INSERT OR IGNORE INTO knowledge_meta VALUES('withdrawn',?,?)",
        new Object[] {base, System.currentTimeMillis()});
    db.execSQL("UPDATE queued_sources SET state='withdrawn',run_id=NULL WHERE base_ref=?"
        + " AND state IN ('pending','leased','failed','excluded')", new Object[] {base});
  }

  static void hideProjections(SQLiteDatabase db) throws Exception {
    try (Cursor rows = db.rawQuery("SELECT ref,source_json FROM memories UNION ALL"
        + " SELECT id,source_json FROM work_items", null)) {
      while (rows.moveToNext()) {
        KnowledgeSync.checkInterrupted();
        if (contains(db, new JSONObject(rows.getString(1)))) hide(db, rows.getString(0));
      }
    }
    try (Cursor rows = db.rawQuery("SELECT local_id,payload FROM knowledge_shadow"
        + " WHERE local_id<>'' AND revision>0", null)) {
      while (rows.moveToNext()) {
        KnowledgeSync.checkInterrupted();
        hideIfLinked(db, rows.getString(0), new JSONObject(rows.getString(1)));
      }
    }
  }

  static void hideIfLinked(SQLiteDatabase db, String local, JSONObject record) throws Exception {
    if (local.isEmpty()) return;
    JSONArray refs = record.optJSONArray("source_refs");
    if (refs != null)
      for (int i = 0; i < refs.length(); i++)
        if (blockedRef(db, refs.getJSONObject(i).getString("record_id"))) {
          hide(db, local);
          return;
        }
  }

  private static void hide(SQLiteDatabase db, String local) {
    db.execSQL("INSERT OR IGNORE INTO knowledge_meta VALUES('withdrawn_local',?,?)",
        new Object[] {local, System.currentTimeMillis()});
  }

  static String scanSql(String space) {
    // Read no withdrawn body into the app. Require a typed notice and an original text snapshot.
    return "SELECT m.account_id,m.talker,m.msg_id,m.server_id,m.type FROM messages m"
        + " LEFT JOIN appstate.knowledge_sources k ON k.space=" + SourceRules.sqlQuote(space)
        + " AND k.account_id=m.account_id AND k.msg_id=m.msg_id"
        + " LEFT JOIN appstate.source_snapshots s ON s.account_id=m.account_id AND s.msg_id=m.msg_id"
        + " WHERE m.type=268445456 AND (instr(m.content,'撤回')>0"
        + " OR instr(lower(m.content),'recalled a message')>0)"
        + " AND (k.msg_id IS NOT NULL OR s.talker=m.talker)"
        + " AND NOT EXISTS(SELECT 1 FROM appstate.knowledge_meta p WHERE p.space="
        + SourceRules.sqlQuote(space) + " AND p.key='withdrawal:'||m.account_id||':'||m.msg_id)"
        + " LIMIT 100;";
  }

  static void capture(KnowledgeStore store, JSONArray notices) throws Exception {
    if (notices.length() == 0) return;
    SQLiteDatabase db = store.db;
    synchronized (ReminderScheduler.LOCK) {
      synchronized (ConversationPolicy.SEND_LOCK) {
        db.beginTransactionNonExclusive();
        try {
          boolean changed = false;
          for (int i = 0; i < notices.length(); i++) {
            KnowledgeSync.checkInterrupted();
            JSONObject notice = notices.getJSONObject(i);
            if (notice.optInt("type") != 268445456) continue;
            String key = "withdrawal:" + notice.getString("account_id") + ":" + notice.getLong("msg_id");
            if (!store.meta(key, "").isEmpty()) continue;
            String base = MemoryStore.reference(notice);
            try (Cursor c = db.rawQuery("SELECT source_json,ids FROM knowledge_sources"
                + " WHERE space=? AND account_id=? AND msg_id=? UNION ALL"
                + " SELECT q.source_json,'[]' FROM source_snapshots s JOIN queued_sources q"
                + " ON q.base_ref=s.base_ref AND q.revision=s.revision AND q.segment=0"
                + " WHERE s.base_ref=? LIMIT 1",
                new String[] {store.space, notice.getString("account_id"), notice.getString("msg_id"), base})) {
              if (!c.moveToFirst()) continue;
              JSONObject prior = new JSONObject(c.getString(0));
              String server = prior.optString("server_id", "");
              if (prior.optInt("type") != 1 || !notice.getString("talker").equals(prior.getString("talker"))
                  || !notice.getString("account_id").equals(prior.getString("account_id"))
                  || notice.getLong("msg_id") != prior.getLong("msg_id")
                  || (!server.isEmpty() && !server.equals("0") && !server.equals(notice.optString("server_id"))))
                continue;
              mark(db, base);
              JSONArray ids = new JSONArray(c.getString(1));
              for (int n = 0; n < ids.length(); n++) {
                String id = base + ":part:" + n;
                if (!id.equals(ids.getString(n))) throw new IllegalStateException("撤回来源映射不匹配");
                JSONObject shadow = store.shadow(id);
                if (shadow == null) throw new IllegalStateException("缺少来源版本，请重新同步");
                JSONObject old = new JSONObject(shadow.getString("payload"));
                if (old.optBoolean("deleted")) continue;
                String room = KnowledgeWire.room(prior);
                if (shadow.getLong("revision") > 0 && !room.equals(old.getString("room_id")))
                  throw new IllegalStateException("撤回会话不匹配");
                JSONObject draft = KnowledgeWire.draft(id, "source", room, prior.getLong("created_at"));
                enqueue(store, draft, shadow.getLong("revision"));
              }
              store.putMeta(key, base);
              changed = true;
            }
          }
          if (changed) hideProjections(db);
          db.setTransactionSuccessful();
        } finally {
          db.endTransaction();
        }
      }
      ReminderScheduler.reconcile(store.memory.applicationContext());
    }
  }

  private static void enqueue(KnowledgeStore store, JSONObject draft, long expected) throws Exception {
    // Supersede an unsent (or uncertain) upload without ever retrying its body.
    store.db.execSQL("INSERT OR REPLACE INTO knowledge_outbox VALUES(?,?,?,?,'withdraw',?,?,'source')",
        new Object[] {store.space, draft.getString("record_id"), UUID.randomUUID().toString(),
            expected, draft.toString(), KnowledgeWire.fingerprint(draft)});
  }

  static void reconcile(KnowledgeStore store, JSONObject flight, JSONObject current)
      throws Exception {
    JSONObject draft = new JSONObject(flight.getString("payload"));
    String id = draft.getString("record_id");
    long revision = current.getLong("revision");
    if (!id.equals(current.getString("record_id")) || !"source".equals(current.getString("kind"))
        || !draft.getString("room_id").equals(current.getString("room_id"))
        || revision <= flight.getLong("expected_revision"))
      throw new IllegalStateException("撤回回执与来源版本不匹配");
    if (current.getBoolean("deleted")) {
      if (!current.optString("text").isEmpty()) throw new IllegalStateException("撤回回执包含正文");
      store.applyRecord(current, true);
    } else {
      // A concurrent upload won the CAS. Rebase only the content-free marker.
      enqueue(store, draft, revision);
    }
  }
}

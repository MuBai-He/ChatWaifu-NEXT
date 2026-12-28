package com.mubai.infoinbox;

import android.content.Context;
import android.database.Cursor;
import android.content.ContentValues;
import org.json.JSONArray;
import org.json.JSONObject;

/** Durable native-to-Runtime handoff. Source snapshots and receipts stay on this device. */
public final class RuntimeProcessing {
  private RuntimeProcessing() {}
  private static final Object ACTIVITY_LOCK=new Object();
  private static final Object ACTIVITY_WAIT=new Object();

  static void createTables(android.database.sqlite.SQLiteDatabase db) {
    RuntimeActions.createTables(db);
    boolean dueDate=false;
    try(Cursor columns=db.rawQuery("PRAGMA table_info(work_items)",null)){while(columns.moveToNext())if("due_date".equals(columns.getString(1)))dueDate=true;}
    if(!dueDate)db.execSQL("ALTER TABLE work_items ADD COLUMN due_date TEXT");
    db.execSQL("CREATE TABLE IF NOT EXISTS runtime_activity_ack(space TEXT NOT NULL,sequence INTEGER NOT NULL,state TEXT NOT NULL,PRIMARY KEY(space,sequence))");
    db.execSQL("CREATE TABLE IF NOT EXISTS runtime_processed(space TEXT NOT NULL,reference TEXT NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(space,reference,revision))");
  }

  static void progress(KnowledgeStore store,RuntimeBackendClient client,BackendSettings backend) throws Exception {
    long cursor=Long.parseLong(store.meta("processing_cursor","0"));
    JSONObject page=client.request("/v1/personal-information/processing/progress?session_id="+backend.session()+"&after="+cursor,null);
    if (!KnowledgeSync.enabled(store.memory.applicationContext())) throw new InterruptedException();
    applyProgress(store, page);
    replayReceipts(store);
  }

  // Versions already received by pre-upgrade clients may still have failed native segments.
  // Bound the one-time repair by receipt count, not by the size of the source archive.
  static void replayReceipts(KnowledgeStore store) throws Exception {
    String after = store.meta("replayed_receipt", "0");
    if (after.equals("done")) return;
    store.db.beginTransactionNonExclusive();
    try (Cursor c = store.db.rawQuery("SELECT rowid,reference,revision FROM runtime_processed"
        + " WHERE space=? AND rowid>? ORDER BY rowid LIMIT 100", new String[] {store.space, after})) {
      int count = 0;
      while (c.moveToNext()) {
        KnowledgeSync.checkInterrupted();
        after = c.getString(0);
        reconcileProgress(store, c.getString(1), c.getLong(2));
        count++;
      }
      store.putMeta("replayed_receipt", count < 100 ? "done" : after);
      store.db.setTransactionSuccessful();
    } finally {
      store.db.endTransaction();
    }
  }

  static void applyProgress(KnowledgeStore store, JSONObject page) throws Exception {
    JSONArray receipts = page.getJSONArray("items");
    if (receipts.length() == 0) return;
    store.db.beginTransactionNonExclusive();
    try {
      long cursor = Long.parseLong(store.meta("processing_cursor", "0"));
      if (page.getLong("next_cursor") <= cursor) return;
      for(int i=0;i<receipts.length();i++) {
        KnowledgeSync.checkInterrupted();
        JSONObject value=receipts.getJSONObject(i);
        store.db.execSQL("INSERT OR IGNORE INTO runtime_processed VALUES(?,?,?)",new Object[]{store.space,value.getString("reference"),value.getInt("revision")});
        reconcileProgress(store, value.getString("reference"), value.getLong("revision"));
      }
      store.putMeta("processing_cursor",Long.toString(page.getLong("next_cursor")));
      store.db.setTransactionSuccessful();
    }finally{store.db.endTransaction();}
  }

  // Start from one receipt, never from the entire pending analysis queue. A newer native
  // version, partial upload, exclusion or deletion must not inherit an earlier completion.
  static void reconcileProgress(KnowledgeStore store, String reference, long revision)
      throws Exception {
    try (Cursor c = store.db.rawQuery(
        "SELECT s.base_ref,s.revision,s.content,q.source_json,k.source_json,k.ids"
            + " FROM runtime_processed p CROSS JOIN knowledge_source_refs r"
            + " CROSS JOIN knowledge_sources k CROSS JOIN source_snapshots s CROSS JOIN queued_sources q"
            + " WHERE p.space=? AND p.reference=? AND p.revision=?"
            + " AND r.space=p.space AND r.id=p.reference AND k.space=r.space"
            + " AND k.account_id=r.account_id AND k.msg_id=r.msg_id"
            + " AND s.account_id=k.account_id AND s.msg_id=k.msg_id AND s.content=k.content"
            + " AND q.base_ref=s.base_ref AND q.revision=s.revision AND q.segment=0",
        new String[] {store.space, reference, Long.toString(revision)})) {
      if (!c.moveToFirst()) return;
      JSONObject nativeSource = new JSONObject(c.getString(3)).put("content", c.getString(2));
      if (!sameNativeVersion(nativeSource, new JSONObject(c.getString(4)))
          || store.excluded(KnowledgeWire.room(nativeSource))) return;
      JSONArray ids = new JSONArray(c.getString(5));
      if (ids.length() == 0 || SourceWithdrawal.blocked(store.db, c.getString(0))) return;
      JSONArray drafts = KnowledgeWire.sourceRecords(new JSONObject(c.getString(4)));
      if (drafts.length() != ids.length()) return;
      for (int i = 0; i < ids.length(); i++) {
        try (Cursor part = store.db.rawQuery(
            "SELECT s.payload FROM knowledge_shadow s JOIN runtime_processed p"
                + " ON p.space=s.space AND p.reference=s.id AND p.revision=s.revision"
                + " WHERE s.space=? AND s.id=? AND s.revision>0 AND s.conflict_id IS NULL"
                + " AND NOT EXISTS(SELECT 1 FROM knowledge_outbox o WHERE o.space=s.space AND o.id=s.id)",
            new String[] {store.space, ids.getString(i)})) {
          if (!part.moveToFirst()) return;
          JSONObject remote = new JSONObject(part.getString(0)), local = drafts.getJSONObject(i);
          if (remote.getBoolean("deleted") || !"source".equals(remote.optString("kind"))
              || !ids.getString(i).equals(local.getString("record_id"))
              || !ids.getString(i).equals(remote.getString("record_id"))
              || !local.getString("room_id").equals(remote.getString("room_id"))
              || !local.getString("text").equals(remote.getString("text"))
              || local.getLong("occurred_at") != remote.getLong("occurred_at")
              || local.getBoolean("sent_by_owner") != remote.getBoolean("sent_by_owner")) return;
        }
      }
      store.db.execSQL("UPDATE queued_sources SET state='done' WHERE base_ref=? AND revision=? AND state IN ('pending','failed')",
          new Object[] {c.getString(0), c.getString(1)});
    }
  }

  private static void retireReviews(KnowledgeStore store,String room) throws Exception {
    // A large result spans several CursorWindows. Updating its WHERE column mid-scan
    // shifts the next window and may skip reviews or invalidate the cursor.
    java.util.ArrayList<String> refs = new java.util.ArrayList<>();
    try (Cursor c = store.db.rawQuery("SELECT ref,item_json FROM ai_reviews WHERE state='pending'", null)) {
      while (c.moveToNext()) {
        KnowledgeSync.checkInterrupted();
        // Never retire a new or skipped review just because its room was activated.
        String key = "review_sent:" + AnalysisContract.hash(c.getString(0));
        if (store.meta(key, "").equals(room + ":" + AnalysisContract.hash(c.getString(1))))
          refs.add(c.getString(0));
      }
    }
    for (String ref : refs) {
      KnowledgeSync.checkInterrupted();
      store.db.execSQL("UPDATE ai_reviews SET state='migrated' WHERE ref=? AND state='pending'",
          new Object[] {ref});
    }
  }

  public static boolean owns(Context context) {
    android.content.SharedPreferences prefs = context.getSharedPreferences("runtime-processing", Context.MODE_PRIVATE);
    String base = new BackendSettings(context).base(), state = prefs.getString(base, "");
    return state.equals("runtime") || (!state.isEmpty() && !prefs.getBoolean("granular:" + base, false));
  }

  static String ownedRoomsSql(MemoryStore memory, boolean attached) throws Exception {
    String base = new BackendSettings(memory.applicationContext()).base();
    String prefix = attached ? "appstate." : "";
    return "SELECT k.account_id,k.talker FROM " + prefix + "knowledge_rooms k JOIN " + prefix
        + "knowledge_meta p ON p.space=k.space AND p.key='processing_owner:'||k.room_id"
        + " WHERE k.space=" + SourceRules.sqlQuote(AnalysisContract.hash(base))
        + " AND p.value IN ('preparing','runtime')" + (base.isEmpty() ? " AND 0" : "");
  }

  static void rememberOwnership(Context context, KnowledgeStore store, BackendSettings backend,
      JSONArray states) throws Exception {
    store.db.beginTransactionNonExclusive();
    try {
      for (int i=0;i<states.length();i++) {
        JSONObject state=states.getJSONObject(i);String room=state.getString("room_id");
        String next = state.getString("state");
        int epoch = state.getInt("epoch");
        if (!next.matches("runtime|preparing|native") || epoch < 0)
          throw new IllegalStateException("未知的会话处理状态");
        int previous = Integer.parseInt(store.meta("processing_epoch:" + room, "0"));
        String previousOwner = store.meta("processing_owner:" + room, "native");
        if (epoch < previous || (epoch == previous && !next.equals(previousOwner)
            && (next.equals("native") || previousOwner.equals("runtime"))))
          throw new IllegalStateException("会话处理版本已过期");
        store.putMeta("processing_owner:"+room,next);
        store.putMeta("processing_epoch:"+room,Integer.toString(state.getInt("epoch")));
      }
      store.db.setTransactionSuccessful();
    } finally { store.db.endTransaction(); }
    boolean complete;
    try (Cursor count=store.db.rawQuery("SELECT count(*),sum(CASE WHEN p.value='runtime' THEN 1 ELSE 0 END)"
        + " FROM knowledge_rooms k LEFT JOIN knowledge_meta p ON p.space=k.space"
        + " AND p.key='processing_owner:'||k.room_id WHERE k.space=? AND coalesce(k.remote_excluded,0)=0",
        new String[] {store.space})) {
      count.moveToFirst();complete=count.getInt(0)>0&&count.getInt(0)==count.getInt(1);
    }
    context.getSharedPreferences("runtime-processing",Context.MODE_PRIVATE).edit()
        .putBoolean("granular:"+backend.base(),true)
        .putString(backend.base(),complete?"runtime":"").apply();
  }

  private static boolean activeLease(KnowledgeStore store, String room, long cutoff) throws Exception {
    try (Cursor leases=store.db.rawQuery("SELECT input_json FROM analysis_runs WHERE state='running' AND lease_until>?",
        new String[] {Long.toString(cutoff)})) {
      while(leases.moveToNext()) {
        JSONArray sources=new JSONArray(leases.getString(0));
        for(int i=0;i<sources.length();i++)if(KnowledgeWire.room(sources.getJSONObject(i)).equals(room))return true;
      }
    }
    return false;
  }

  static JSONArray prepareRequests(BackendSettings backend, KnowledgeStore store, JSONArray rooms)
      throws Exception {
    JSONArray requests=new JSONArray();
    for(int offset=0;offset<rooms.length();offset+=100) {
      JSONArray batch=new JSONArray();
      for(int n=offset;n<Math.min(offset+100,rooms.length());n++)batch.put(rooms.getString(n));
      requests.put(request(backend,store,batch,"prepare",0));
    }
    return requests;
  }

  private static boolean sameNativeVersion(JSONObject a,JSONObject b) {
    return a.optString("content").equals(b.optString("content"))
        &&a.optLong("created_at")==b.optLong("created_at")&&a.optInt("type",1)==b.optInt("type",1)
        &&a.optInt("is_send")==b.optInt("is_send")&&a.optString("talker").equals(b.optString("talker"));
  }

  static JSONObject completedSourcesPage(KnowledgeStore store,String room,String after) throws Exception {
    String account,talker;
    try(Cursor mapping=store.db.rawQuery("SELECT account_id,talker FROM knowledge_rooms WHERE space=? AND room_id=?",new String[]{store.space,room})) {
      if(!mapping.moveToFirst())return null;
      account=mapping.getString(0);talker=mapping.getString(1);
    }
    JSONArray sources=new JSONArray();String next=after;
    try(Cursor rows=store.db.rawQuery("SELECT s.base_ref,q.source_json,s.content FROM source_snapshots s INDEXED BY source_snapshot_scope"
        + " CROSS JOIN queued_sources q INDEXED BY queue_version_states"
        + " WHERE s.account_id=? AND s.talker=? AND s.base_ref>? AND q.base_ref=s.base_ref"
        + " AND q.revision=s.revision AND q.segment=0 AND q.state='done'"
        + " AND NOT EXISTS(SELECT 1 FROM queued_sources other WHERE other.base_ref=q.base_ref"
        + " AND other.revision=q.revision AND other.state!='done') ORDER BY s.base_ref LIMIT 100",new String[]{account,talker,after})) {
      while(rows.moveToNext()) {
        next=rows.getString(0);
        JSONObject original=new JSONObject(rows.getString(1)).put("content",rows.getString(2));
        for(String key:new String[]{"_base_ref","_revision","segment","segments_estimate","quote_truncated","previous_segment_context"})original.remove(key);
        sources.put(original);
      }
    }
    return new JSONObject().put("sources",sources).put("after",next).put("complete",sources.length()<100);
  }

  static java.util.Set<String> handoffRooms(KnowledgeStore store, JSONObject status)
      throws Exception {
    // A registered room may have only pending uploads, a policy or deleted records.
    // Older servers omit this hint and still enforce eligibility on every POST.
    java.util.Set<String> eligible = new java.util.HashSet<>();
    if (status.has("eligible_room_ids")) {
      JSONArray ids = status.getJSONArray("eligible_room_ids");
      for (int i = 0; i < ids.length(); i++) eligible.add(ids.getString(i));
    }
    java.util.Set<String> rooms = new java.util.LinkedHashSet<>();
    try (Cursor c = store.db.rawQuery(
        "SELECT k.room_id FROM knowledge_rooms k WHERE k.space=? AND k.remote_excluded=0"
            + " AND k.desired IS NULL AND k.account_id<>'' AND k.talker<>''"
            + " AND NOT EXISTS(SELECT 1 FROM conversation_exclusions e"
            + " WHERE e.account_id=k.account_id AND e.talker=k.talker) ORDER BY k.room_id",
        new String[] {store.space})) {
      while (c.moveToNext()) {
        String room = c.getString(0);
        if (!status.has("eligible_room_ids") || eligible.contains(room)) rooms.add(room);
      }
    }
    return rooms;
  }

  static void synchronize(Context context, KnowledgeStore store, RuntimeBackendClient client,
      BackendSettings backend, boolean modelAvailable) throws Exception {
    JSONObject status = client.request("/v1/personal-information/processing?session_id="
        + backend.session() + "&include_eligible_rooms=true", null);
    store.putMeta("owner_review_supported", Boolean.toString(status.optBoolean("owner_review_supported")));
    JSONArray states = status.getJSONArray("items");
    rememberOwnership(context,store,backend,states);
    java.util.Set<String> eligible = handoffRooms(store, status);
    java.util.Set<String> enrolled = new java.util.HashSet<>();
    for (int i = 0; i < states.length(); i++) enrolled.add(states.getJSONObject(i).getString("room_id"));
    JSONArray rooms = new JSONArray();
    // Do not transfer a large archive in one job or grow a new processing queue during a 429.
    final int pageBudget = 8;
    if (modelAvailable) for (String room : eligible) {
      if (!enrolled.contains(room)) rooms.put(room);
      if (rooms.length() == pageBudget) break;
    }
    JSONArray preparations=prepareRequests(backend,store,rooms);
    for (int offset=0;offset<preparations.length();offset++) {
      JSONObject preparation = preparations.getJSONObject(offset);
      synchronized (ConversationPolicy.SEND_LOCK) {
        for (int n = 0; n < preparation.getJSONArray("room_ids").length(); n++) {
          String room = preparation.getJSONArray("room_ids").getString(n);
          // Persist the fence before the POST. A lost response is not permission to resume.
          store.putMeta("processing_owner:" + room, "preparing");
        }
      }
      handoff(context, store, client, backend, preparation);
      states = client.request("/v1/personal-information/processing?session_id=" + backend.session(), null).getJSONArray("items");
      rememberOwnership(context,store,backend,states);
    }
    int nextRoom=Integer.parseInt(store.meta("handoff_next_room","0"));
    long leaseCutoff = 0;
    int pages = 0;
    handoff: for (int step=0;step<states.length();step++) {
      KnowledgeSync.checkInterrupted();
      int i=(nextRoom+step)%states.length();
      JSONObject state = states.getJSONObject(i);
      String room = state.getString("room_id");
      if (!eligible.contains(room) || store.excluded(room)) continue;
      boolean runtime=state.getString("state").equals("runtime");
      boolean mine=state.getString("device_id").equals(store.device());
      if(runtime&&(mine||store.meta("joined:"+state.getString("room_id"),"").equals(Integer.toString(state.getInt("epoch"))))) {
        store.putMeta("processing_epoch", Integer.toString(state.getInt("epoch")));
        if (!store.meta("retired:" + room, "").equals(state.getString("epoch"))) {
          retireReviews(store,room);
          store.putMeta("retired:" + room, state.getString("epoch"));
        }
        continue;
      }
      if (!modelAvailable) continue;
      if (!(runtime||state.getString("state").equals("preparing")&&mine)) continue;
      if (leaseCutoff == 0) {
        leaseCutoff = System.currentTimeMillis();
        OrganizerStore.expireLeases(store.db, leaseCutoff);
      }
      if (activeLease(store, state.getString("room_id"), leaseCutoff)) continue;
      JSONArray one = new JSONArray().put(state.getString("room_id"));
      String cursorKey="handoff_done:"+state.getString("room_id")+":"+state.getInt("epoch");
      String after=store.meta(cursorKey,"");
      boolean complete=false;
      while (!complete) {
        if (pages++ >= pageBudget) {
          store.putMeta("handoff_next_room", Integer.toString(i));
          break handoff;
        }
        JSONObject snapshot=request(backend,store,one,"prepare",state.getInt("epoch"));
        JSONArray done=new JSONArray();
        JSONObject page=completedSourcesPage(store,state.getString("room_id"),after);
        if(page==null)return;
        JSONArray sources=page.getJSONArray("sources");
        after=page.getString("after");complete=page.getBoolean("complete");
        JSONArray missing=new JSONArray();boolean waiting=false;
        for(int row=0;row<sources.length();row++) {
          JSONObject original=sources.getJSONObject(row),known=null;
          if (!new ConversationPolicy(store.memory).allowsAiSource(original)) continue;
          try(Cursor local=store.db.rawQuery("SELECT source_json,ids FROM knowledge_sources WHERE space=? AND account_id=? AND msg_id=?",
              new String[]{store.space,original.getString("account_id"),original.getString("msg_id")})) {
            if(local.moveToFirst()) {
              known=new JSONObject(local.getString(0));
              if(!sameNativeVersion(original,known))continue; // A newer source was never covered by the old analysis.
              JSONArray ids=new JSONArray(local.getString(1));
              for(int part=0;part<ids.length();part++) {
                String id=ids.getString(part);
                try(Cursor unsent=store.db.rawQuery("SELECT 1 FROM knowledge_outbox WHERE space=? AND id=?",new String[]{store.space,id})) {
                  if(unsent.moveToFirst())waiting=true;
                }
                JSONObject shadow=store.shadow(id);
                if(shadow==null||shadow.getLong("revision")==0||!shadow.isNull("conflict_id"))waiting=true;
              }
            }
          }
          if(known==null) {missing.put(original);waiting=true;continue;}
          if(waiting)continue;
          JSONArray refs=store.sourceRefs(original);
          for(int r=0;r<refs.length();r++) {
            JSONObject ref=refs.getJSONObject(r);
            done.put(new JSONObject().put("kind","knowledge").put("reference",ref.getString("record_id")).put("revision",ref.getInt("revision")));
          }
        }
        if(missing.length()>0) {
          store.intake(missing);
          for(int row=0;row<missing.length();row++) {
            JSONObject source=missing.getJSONObject(row);
            store.db.execSQL("INSERT OR IGNORE INTO knowledge_priority VALUES(?,?,?)",new Object[]{store.space,source.getString("account_id"),source.getLong("msg_id")});
          }
        }
        if(waiting) {store.putMeta("handoff_waiting","source_sync");store.putMeta("handoff_next_room",Integer.toString((i+1)%states.length()));break handoff;}
        snapshot.put("completed_sources",done);
        handoff(context, store, client, backend, snapshot);
        store.putMeta(cursorKey,after);
      }
      JSONArray pending=new JSONArray();
      java.util.Map<String,String> submitted = new java.util.LinkedHashMap<>();
      try(Cursor c=store.db.rawQuery("SELECT ref,item_json FROM ai_reviews WHERE state='pending' ORDER BY ref",null)) {
        while(c.moveToNext()) {
          JSONObject proposal=new JSONObject(c.getString(1)), source=proposal.getJSONObject("source");
          if(!KnowledgeWire.room(source).equals(state.getString("room_id")))continue;
          if (!new ConversationPolicy(store.memory).allowsProposal(proposal)) continue;
          new OrganizerStore(store.memory).verifySourceRevisions(source);
          String reviewHash = AnalysisContract.hash(c.getString(0));
          String fingerprint = room + ":" + AnalysisContract.hash(c.getString(1));
          if (store.meta("review_sent:" + reviewHash, "").equals(fingerprint)) continue;
          JSONArray refs=store.reviewRefs(source), evidence=new JSONArray();
          if(refs.length()==0) {
            store.putMeta("handoff_next_room", Integer.toString((i+1)%states.length()));
            break handoff;
          }
          for(int r=0;r<refs.length();r++) evidence.put(new JSONObject().put("kind","knowledge").put("reference",refs.getJSONObject(r).getString("record_id")).put("revision",refs.getJSONObject(r).getInt("revision")));
          String kind=proposal.optString("kind","reference");
          if(!kind.matches("todo|event|memory|decision|reference"))kind="reference";
          JSONObject mapping=new JSONObject();String targetId=proposal.optString("target_id","");
          if(!targetId.isEmpty()) {
            int localRevision=0;try(Cursor local=store.db.rawQuery("SELECT revision FROM work_items WHERE id=?",new String[]{targetId})){if(local.moveToFirst())localRevision=local.getInt(0);}
            try(Cursor shadow=store.db.rawQuery("SELECT id,revision,payload FROM knowledge_shadow WHERE space=? AND local_id=? AND local_id<>'' AND revision>0",new String[]{store.space,targetId})){
              if(localRevision>0&&shadow.moveToFirst())mapping.put("record_id",shadow.getString(0)).put("record_revision",shadow.getInt(1)).put("native_revision",localRevision).put("expected_native_revision",proposal.optInt("expected_revision",0));
            }
          }
          submitted.put("review_sent:" + reviewHash, fingerprint);
          pending.put(new JSONObject().put("migration_target",mapping).put("work_item_id","legacy-review:"+reviewHash)
              .put("room_id",state.getString("room_id")).put("kind",kind).put("title",proposal.optString("title","待核对信息"))
              .put("details",proposal.optString("details",proposal.optString("reason")))
              .put("state","proposed").put("acceptance","pending").put("evidence",evidence)
              .put("involvement",proposal.optString("involvement","unclear"))
              .put("operation",proposal.optString("operation","create")).put("legacy_review",true)
              .put("due_at",proposal.opt("due_at")).put("starts_at",proposal.opt("starts_at")).put("ends_at",proposal.opt("ends_at"))
              .put("updated_at",java.time.Instant.now().toString()));
          if(pending.length()==100) {
            handoff(context, store, client, backend, request(backend,store,one,"prepare",state.getInt("epoch")).put("pending_reviews",pending));
            submitted.forEach(store::putMeta);
            submitted.clear();
            pending=new JSONArray();
          }
        }
      }
      if (pending.length() > 0) {
        handoff(context, store, client, backend, request(backend,store,one,"prepare",state.getInt("epoch"))
            .put("pending_reviews", pending));
        submitted.forEach(store::putMeta);
      }
      JSONObject activated=handoff(context, store, client, backend, request(backend,store,one,"activate",state.getInt("epoch")).put("drained",true));
      if (!"runtime".equals(activated.getString("state")) || activated.getInt("epoch") < state.getInt("epoch"))
        throw new IllegalStateException("未收到有效交接回执");
      store.putMeta("processing_epoch",Integer.toString(activated.getInt("epoch")));
      store.putMeta("joined:"+state.getString("room_id"),Integer.toString(activated.getInt("epoch")));
      store.putMeta("processing_owner:"+state.getString("room_id"),"runtime");
      store.putMeta("processing_epoch:"+state.getString("room_id"),Integer.toString(activated.getInt("epoch")));
      retireReviews(store,state.getString("room_id"));
      store.putMeta("retired:" + room, activated.getString("epoch"));
    }
    rememberOwnership(context,store,backend,new JSONArray());
    RuntimeActions.flush(store,client,backend);
    progress(store,client,backend);
    notifyChanges(context,store,client,backend);
    RuntimeMessageService.ensureStarted(context);
  }

  private static JSONObject handoff(Context context, KnowledgeStore store, RuntimeBackendClient client,
      BackendSettings backend, JSONObject request) throws Exception {
    return client.request("/v1/personal-information/processing", request, write -> {
      synchronized (ConversationPolicy.SEND_LOCK) {
        KnowledgeSync.checkInterrupted();
        if (!KnowledgeSync.enabled(context) || AnalysisRouting.localOnly(context)
            || !backend.session().equals(request.getString("session_id"))
            || store.withdrawals().length() > 0)
          throw new IllegalStateException("处理权限已变化，暂停交接");
        JSONArray rooms = request.getJSONArray("room_ids");
        for (int n = 0; n < rooms.length(); n++) {
          String room = rooms.getString(n);
          if (store.excluded(room)
              || !store.meta("processing_epoch:" + room, "0").equals(request.getString("expected_epoch")))
            throw new IllegalStateException("会话状态已变化，暂停交接");
        }
        write.run();
      }
    });
  }

  static void acknowledge(KnowledgeStore store,RuntimeBackendClient client,BackendSettings backend,long sequence,String state) throws Exception {
    store.db.execSQL("INSERT INTO runtime_activity_ack VALUES(?,?,?) ON CONFLICT(space,sequence) DO UPDATE SET state=excluded.state",new Object[]{store.space,sequence,state});
    flushAcknowledgements(store,client,backend);
  }

  private static void flushAcknowledgements(KnowledgeStore store,RuntimeBackendClient client,BackendSettings backend) throws Exception {
    try(Cursor c=store.db.rawQuery("SELECT sequence,state FROM runtime_activity_ack WHERE space=? ORDER BY sequence LIMIT 100",new String[]{store.space})) {
      while(c.moveToNext()) {
        client.request("/v1/agent/activity/"+c.getLong(0)+"/ack",new JSONObject().put("session_id",backend.session()).put("device_id",store.device()).put("state",c.getString(1)));
        store.db.execSQL("DELETE FROM runtime_activity_ack WHERE space=? AND sequence=? AND state=?",new Object[]{store.space,c.getLong(0),c.getString(1)});
      }
    }
  }

  static boolean receiveActivity(Context context) throws Exception {
    return receiveActivity(context,true);
  }

  static void wakeActivityPoll() {
    synchronized(ACTIVITY_WAIT) { ACTIVITY_WAIT.notifyAll(); }
  }

  static boolean receiveActivity(Context context,boolean wait) throws Exception {
    BackendSettings backend=new BackendSettings(context);
    try(MemoryStore memory=new MemoryStore(context)) {
      KnowledgeStore store=new KnowledgeStore(memory,backend.base());
      synchronized(ACTIVITY_LOCK) {
        String before=store.meta("activity_cursor","");
        notifyChanges(context,store,backend.client(),backend,wait);
        return !before.equals(store.meta("activity_cursor",""));
      }
    }
  }

  static void notifyChanges(Context context,KnowledgeStore store,RuntimeBackendClient client,BackendSettings backend) throws Exception {
    synchronized(ACTIVITY_LOCK) {notifyChanges(context,store,client,backend,false);}
  }

  private static java.util.Set<Long> validActivity(KnowledgeStore store,RuntimeBackendClient client,
      BackendSettings backend,java.util.Collection<Long> sequences) throws Exception {
    java.util.List<Long> ids=new java.util.ArrayList<>(new java.util.LinkedHashSet<>(sequences));
    java.util.Set<Long> valid=new java.util.HashSet<>();
    for(int offset=0;offset<ids.size();offset+=200) {
      JSONArray batch=new JSONArray();
      for(int i=offset;i<Math.min(offset+200,ids.size());i++)batch.put(ids.get(i));
      JSONArray accepted=client.request("/v1/agent/activity/validate",new JSONObject()
          .put("session_id",backend.session()).put("sequences",batch)).getJSONArray("valid_sequences");
      for(int i=0;i<accepted.length();i++)valid.add(accepted.getLong(i));
    }
    return valid;
  }

  private static JSONArray keepValidActivity(KnowledgeStore store,RuntimeBackendClient client,
      BackendSettings backend,JSONArray entries) throws Exception {
    java.util.List<Long> ids=new java.util.ArrayList<>();
    for(int i=0;i<entries.length();i++)ids.add(entries.getJSONObject(i).getLong("sequence"));
    java.util.Set<Long> valid=validActivity(store,client,backend,ids);
    JSONArray kept=new JSONArray();
    for(int i=0;i<entries.length();i++) {
      JSONObject entry=entries.getJSONObject(i);long sequence=entry.getLong("sequence");
      if(valid.contains(sequence))kept.put(entry);
      else acknowledge(store,client,backend,sequence,"withdrawn");
    }
    return kept;
  }

  private static void activityPause(boolean wait) throws InterruptedException {
    if(wait)synchronized(ACTIVITY_WAIT){ACTIVITY_WAIT.wait(25000);}
  }

  private static void notifyChanges(Context context,KnowledgeStore store,RuntimeBackendClient client,BackendSettings backend,boolean wait) throws Exception {
    flushAcknowledgements(store,client,backend);
    String previous=store.meta("activity_cursor","");
    JSONObject page=client.request("/v1/agent/activity?session_id="+backend.session()+"&after="+(previous.isEmpty()?0:previous)+(wait&&!previous.isEmpty()?"&wait_seconds=25":""),null);
    String epoch=page.optString("context_epoch","");
    boolean validate=page.optBoolean("delivery_validation_supported");
    JSONArray ordinary=new JSONArray(store.meta("activity_pending_summaries","[]"));
    boolean contextChanged=!epoch.equals(store.meta("activity_context_epoch",""));
    android.app.NotificationManager notices=context.getSystemService(android.app.NotificationManager.class);
    if(validate) {
      java.util.List<Long> ids=new java.util.ArrayList<>();
      for(android.service.notification.StatusBarNotification shown:notices.getActiveNotifications())
        if("ningning-action".equals(shown.getTag()))ids.add(shown.getNotification().extras.getLong("activity_sequence",shown.getId()));
      java.util.Set<Long> valid=validActivity(store,client,backend,ids);
      for(android.service.notification.StatusBarNotification shown:notices.getActiveNotifications())if("ningning-action".equals(shown.getTag())) {
        long sequence=shown.getNotification().extras.getLong("activity_sequence",shown.getId());
        if(!valid.contains(sequence)){notices.cancel(shown.getTag(),shown.getId());acknowledge(store,client,backend,sequence,"withdrawn");}
      }
      ordinary=keepValidActivity(store,client,backend,ordinary);
    } else if(contextChanged) {
      ordinary=new JSONArray();
      for(android.service.notification.StatusBarNotification shown:notices.getActiveNotifications())if("ningning-action".equals(shown.getTag()))notices.cancel(shown.getTag(),shown.getId());
    }
    store.putMeta("activity_pending_summaries",ordinary.toString());
    if(contextChanged) {
      store.putMeta("harness_snapshot","");
      store.putMeta("activity_context_epoch",epoch);
    }
    if(page.optBoolean("quiet")&&!previous.isEmpty()){activityPause(wait);return;}
    JSONArray values=page.getJSONArray("items");
    java.util.List<Long> deliveryIds=new java.util.ArrayList<>();
    for(int i=0;i<values.length();i++) {
      JSONObject entry=values.getJSONObject(i);String kind=entry.getString("kind");
      if(kind.startsWith("action.")||kind.equals("waiting"))deliveryIds.add(entry.getLong("sequence"));
    }
    java.util.Set<Long> deliverable=validate?validActivity(store,client,backend,deliveryIds):null;
    long nextCursor=page.getLong("next_cursor");boolean backpressure=false;
    for(int i=0;i<values.length();i++) {
      JSONObject entry=values.getJSONObject(i);String kind=entry.getString("kind");
      if(previous.isEmpty()||!(kind.startsWith("action.")||kind.equals("waiting")))continue;
      if(entry.optBoolean("redacted")||(deliverable!=null&&!deliverable.contains(entry.getLong("sequence")))){acknowledge(store,client,backend,entry.getLong("sequence"),"withdrawn");continue;}
      long created=java.time.Instant.parse(entry.getString("created_at")).toEpochMilli();
      if(System.currentTimeMillis()-created>86400000)continue;
      boolean important=kind.equals("action.event")||kind.equals("waiting")||!entry.getString("state").equals("verified");
      if(important) {
        String state=postNotice(context,store,client,backend,entry,entry.getString("summary"));
        if(state.equals("blocked")) {
          store.putMeta("activity_pending_summaries",ordinary.toString());
          store.putMeta("activity_cursor",Long.toString(entry.getLong("sequence")-1));
          activityPause(wait);return;
        }
      } else if(ordinary.length()<100)ordinary.put(entry);
      else {
        store.putMeta("activity_pending_summaries",ordinary.toString());
        nextCursor=entry.getLong("sequence")-1;backpressure=true;
        // Keep this page queued until the current digest can be delivered.
        break;
      }
    }
    if(validate)ordinary=keepValidActivity(store,client,backend,ordinary);
    long last=Long.parseLong(store.meta("activity_summary_at","0"));
    if(ordinary.length()>0&&System.currentTimeMillis()-last>=300000) {
      JSONObject entry=ordinary.getJSONObject(ordinary.length()-1);
      String state=postNotice(context,store,client,backend,entry,"已完成 "+ordinary.length()+" 项处理，可打开查看详情。");
      if(!state.equals("blocked")) {
        for(int i=0;i<ordinary.length()-1;i++)acknowledge(store,client,backend,ordinary.getJSONObject(i).getLong("sequence"),state);
        ordinary=new JSONArray();store.putMeta("activity_summary_at",Long.toString(System.currentTimeMillis()));
      }
    }
    store.putMeta("activity_pending_summaries",ordinary.toString());
    store.putMeta("activity_cursor",Long.toString(nextCursor));
    if(backpressure||(ordinary.length()>0&&!ReminderScheduler.notificationsAllowed(context)))activityPause(wait);
  }

  private static String postNotice(Context context,KnowledgeStore store,RuntimeBackendClient client,BackendSettings backend,JSONObject entry,String summary) throws Exception {
    long sequence=entry.getLong("sequence");String key="activity_notice:"+sequence;
    String state=store.meta(key,"");
    android.app.NotificationManager manager=context.getSystemService(android.app.NotificationManager.class);
    if(state.equals("blocked")&&ReminderScheduler.notificationsAllowed(context))state="";
    if(state.equals("posting")) {
      state="unknown";
      for(android.service.notification.StatusBarNotification visible:manager.getActiveNotifications())if("ningning-action".equals(visible.getTag())&&visible.getId()==(int)(sequence%Integer.MAX_VALUE))state="presented";
    }
    if(state.isEmpty()) {
      state="blocked";
      if(ReminderScheduler.notificationsAllowed(context)) {
        android.app.NotificationChannel channel=new android.app.NotificationChannel("ningning-actions","宁宁的重要变化",android.app.NotificationManager.IMPORTANCE_DEFAULT);
        channel.setLockscreenVisibility(android.app.Notification.VISIBILITY_PRIVATE);manager.createNotificationChannel(channel);
        android.content.Intent open=new android.content.Intent(context,HarnessActivity.class).putExtra("activity_sequence",sequence);
        android.app.PendingIntent pending=android.app.PendingIntent.getActivity(context,(int)(sequence%Integer.MAX_VALUE),open,android.app.PendingIntent.FLAG_UPDATE_CURRENT|android.app.PendingIntent.FLAG_IMMUTABLE);
        store.putMeta(key,"posting");
        android.os.Bundle extras=new android.os.Bundle();extras.putLong("activity_sequence",sequence);
        try {
          manager.notify("ningning-action",(int)(sequence%Integer.MAX_VALUE),new android.app.Notification.Builder(context,"ningning-actions").setSmallIcon(com.mubai.infoinbox.R.drawable.app_icon).setContentTitle("宁宁的处理进展").setContentText(summary).setExtras(extras).setVisibility(android.app.Notification.VISIBILITY_PRIVATE).setContentIntent(pending).setAutoCancel(true).setOnlyAlertOnce(true).build());
        } catch(SecurityException permissionChanged) {
          store.putMeta(key,"blocked");acknowledge(store,client,backend,sequence,"blocked");return "blocked";
        }
        state="accepted";
        for(android.service.notification.StatusBarNotification visible:manager.getActiveNotifications())if("ningning-action".equals(visible.getTag())&&visible.getId()==(int)(sequence%Integer.MAX_VALUE))state="presented";
      }
    }
    store.putMeta(key,state);acknowledge(store,client,backend,sequence,state);return state;
  }

  private static JSONObject request(BackendSettings backend,KnowledgeStore store,JSONArray rooms,String action,int epoch) throws Exception {
    JSONObject watermarks=new JSONObject();
    for(int i=0;i<rooms.length();i++)watermarks.put(rooms.getString(i),System.currentTimeMillis());
    return new JSONObject().put("session_id",backend.session()).put("device_id",store.device())
        .put("room_ids",rooms).put("action",action).put("expected_epoch",epoch).put("watermarks",watermarks);
  }
}

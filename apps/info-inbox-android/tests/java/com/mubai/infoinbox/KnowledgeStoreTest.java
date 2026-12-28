package com.mubai.infoinbox;

import static org.junit.Assert.*;

import android.app.Application;
import android.content.Context;
import android.database.Cursor;
import java.util.UUID;
import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.RuntimeEnvironment;
import org.robolectric.annotation.Config;

@RunWith(RobolectricTestRunner.class)
@Config(sdk = 33, application = Application.class)
public class KnowledgeStoreTest {
  private Context context;
  private MemoryStore memory;
  private KnowledgeStore store;
  private String name;

  @Before
  public void setup() throws Exception {
    context = RuntimeEnvironment.getApplication();
    name = "knowledge-test-" + UUID.randomUUID() + ".db";
    memory = new MemoryStore(context, name);
    store = new KnowledgeStore(memory, "https://fixture.invalid");
  }

  @After
  public void cleanup() {
    memory.close();
    context.deleteDatabase(name);
  }

  private void readyRuntimeConnection(boolean timely) {
    context.getSharedPreferences("knowledge", Context.MODE_PRIVATE).edit()
        .putBoolean("enabled", true).commit();
    context.getSharedPreferences("backend", Context.MODE_PRIVATE).edit()
        .putString("base", "https://fixture.invalid").putBoolean("configured", true)
        .putString("model", "runtime-connection").putBoolean("connected", true)
        .putString("owner_session", UUID.randomUUID().toString()).commit();
    context.getSharedPreferences("runtime-processing", Context.MODE_PRIVATE).edit()
        .putString("https://fixture.invalid", "runtime")
        .putBoolean("message_connection", timely).commit();
  }

  @Test
  public void completedHandoffPagesContainOnlyTheirRoomAndPreserveCursor() throws Exception {
    JSONObject first=source("已完成资料").put("type",1).put("talker","handoff-target");
    String room=store.registerRoom(first);
    JSONArray all=new JSONArray();
    for(int i=0;i<400;i++)all.put(source("已完成资料 "+i).put("type",1).put("msg_id",1000+i).put("talker",i<150?"handoff-target":"handoff-other"));
    String longText="长".repeat(6501);
    JSONObject longSource=source(longText).put("type",1).put("msg_id",999).put("talker","handoff-target");
    all.put(longSource);
    OrganizerStore organizer=new OrganizerStore(memory);organizer.enqueue(all);
    memory.getWritableDatabase().execSQL("UPDATE queued_sources SET state='done'");
    memory.getWritableDatabase().execSQL("UPDATE queued_sources SET state='pending' WHERE segment=2 AND base_ref=?",new Object[]{MemoryStore.reference(longSource)});
    java.util.Set<Long> seen=new java.util.HashSet<>();String after="";int pages=0;
    while(true) {
      JSONObject page=RuntimeProcessing.completedSourcesPage(store,room,after);
      assertNotNull(page);pages++;
      JSONArray sources=page.getJSONArray("sources");
      assertTrue(sources.length()<=100);
      for(int i=0;i<sources.length();i++) {
        JSONObject item=sources.getJSONObject(i);
        assertEquals("handoff-target",item.getString("talker"));
        assertTrue(seen.add(item.getLong("msg_id")));
      }
      after=page.getString("after");
      if(page.getBoolean("complete"))break;
      assertTrue(pages<4);
    }
    assertEquals(2,pages);assertEquals(150,seen.size());
    memory.getWritableDatabase().execSQL("UPDATE queued_sources SET state='done' WHERE base_ref=?",new Object[]{MemoryStore.reference(longSource)});
    after="";boolean foundLong=false;
    do {
      JSONObject page=RuntimeProcessing.completedSourcesPage(store,room,after);assertNotNull(page);
      JSONArray sources=page.getJSONArray("sources");
      for(int i=0;i<sources.length();i++)if(sources.getJSONObject(i).getLong("msg_id")==999) {
        foundLong=true;assertEquals(longText,sources.getJSONObject(i).getString("content"));
      }
      after=page.getString("after");if(page.getBoolean("complete"))break;
    }while(true);
    assertTrue(foundLong);
    assertNull(RuntimeProcessing.completedSourcesPage(store,"unknown-room",""));
  }

  @Test
  public void blockedDeliverySurvivesReopenAndRevocationWithdrawsOnlyItsNotice() throws Exception {
    java.net.ServerSocket server=new java.net.ServerSocket(0,20,java.net.InetAddress.getByName("127.0.0.1"));
    java.util.concurrent.atomic.AtomicReference<JSONObject> response=new java.util.concurrent.atomic.AtomicReference<>();
    java.util.concurrent.atomic.AtomicReference<Throwable> failure=new java.util.concurrent.atomic.AtomicReference<>();
    java.util.concurrent.atomic.AtomicReference<JSONArray> validIds=new java.util.concurrent.atomic.AtomicReference<>(new JSONArray().put(2).put(3).put(4));
    Thread endpoint=new Thread(()->{
      while(!server.isClosed())try(java.net.Socket socket=server.accept()) {
        java.io.InputStream input=socket.getInputStream();
        java.io.ByteArrayOutputStream headers=new java.io.ByteArrayOutputStream();
        String text="";
        while(!text.endsWith("\r\n\r\n")) {int value=input.read();if(value<0)throw new java.io.EOFException();headers.write(value);text=headers.toString("UTF-8");}
        int length=0;
        for(String line:text.split("\r\n"))if(line.toLowerCase(java.util.Locale.ROOT).startsWith("content-length:"))length=Integer.parseInt(line.substring(line.indexOf(':')+1).trim());
        input.readNBytes(length);
        JSONObject body=text.startsWith("GET ")?response.get():text.contains("/validate ")
            ?new JSONObject().put("valid_sequences",validIds.get()):new JSONObject();
        byte[] bytes=body.toString().getBytes(java.nio.charset.StandardCharsets.UTF_8);
        socket.getOutputStream().write(("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "+bytes.length+"\r\n\r\n").getBytes(java.nio.charset.StandardCharsets.US_ASCII));
        socket.getOutputStream().write(bytes);socket.getOutputStream().flush();
      } catch(Exception error) {if(!server.isClosed())failure.set(error);}
    });
    endpoint.setDaemon(true);endpoint.start();
    try {
      String base="http://127.0.0.1:"+server.getLocalPort();
      context.getSharedPreferences("backend",Context.MODE_PRIVATE).edit().clear()
          .putString("base",base).putString("owner_session",UUID.randomUUID().toString()).commit();
      BackendSettings backend=new BackendSettings(context);
      RuntimeBackendClient client=backend.client();store=new KnowledgeStore(memory,base);
      android.app.NotificationManager manager=context.getSystemService(android.app.NotificationManager.class);
      org.robolectric.Shadows.shadowOf((Application)context).grantPermissions(android.Manifest.permission.POST_NOTIFICATIONS);
      org.robolectric.Shadows.shadowOf(manager).setNotificationsEnabled(false);
      store.putMeta("activity_cursor","1");
      JSONObject ordinary=new JSONObject().put("sequence",2).put("kind","action.todo").put("state","verified")
          .put("created_at",java.time.Instant.now().toString()).put("summary","合成待办已核验");
      JSONObject page=new JSONObject().put("context_epoch","owner:0").put("delivery_validation_supported",true)
          .put("next_cursor",2).put("items",new JSONArray().put(ordinary));
      response.set(page);RuntimeProcessing.notifyChanges(context,store,client,backend);
      assertEquals("2",store.meta("activity_cursor",""));
      assertEquals(1,new JSONArray(store.meta("activity_pending_summaries","[]")).length());
      assertEquals(0,manager.getActiveNotifications().length);
      memory.close();memory=new MemoryStore(context,name);store=new KnowledgeStore(memory,base);
      org.robolectric.Shadows.shadowOf(manager).setNotificationsEnabled(true);
      response.set(new JSONObject(page.toString()).put("items",new JSONArray()));
      RuntimeProcessing.notifyChanges(context,store,client,backend);
      assertEquals(0,new JSONArray(store.meta("activity_pending_summaries","[]")).length());
      assertEquals(1,manager.getActiveNotifications().length);
      JSONObject important=new JSONObject(ordinary.toString()).put("sequence",3).put("kind","action.event");
      response.set(new JSONObject(page.toString()).put("next_cursor",3).put("items",new JSONArray().put(important)));
      org.robolectric.Shadows.shadowOf(manager).setNotificationsEnabled(false);
      RuntimeProcessing.notifyChanges(context,store,client,backend);
      assertEquals("2",store.meta("activity_cursor",""));
      org.robolectric.Shadows.shadowOf(manager).setNotificationsEnabled(true);
      RuntimeProcessing.notifyChanges(context,store,client,backend);
      assertEquals("3",store.meta("activity_cursor",""));assertEquals(2,manager.getActiveNotifications().length);
      validIds.set(new JSONArray().put(2).put(4));
      store.putMeta("activity_pending_summaries",new JSONArray().put(new JSONObject(ordinary.toString()).put("sequence",4)).toString());
      response.set(new JSONObject(page.toString()).put("next_cursor",3).put("items",new JSONArray()).put("context_epoch","owner:0"));
      RuntimeProcessing.notifyChanges(context,store,client,backend);
      assertEquals(1,manager.getActiveNotifications().length);
      assertEquals(2,manager.getActiveNotifications()[0].getNotification().extras.getLong("activity_sequence"));
      assertEquals(1,new JSONArray(store.meta("activity_pending_summaries","[]")).length());
      assertNull(failure.get());
    } finally {server.close();endpoint.join(5000);}
  }

  @Test
  public void cachedLocalCaptureStillPropagatesExclusionAndReinclusion() throws Exception {
    JSONObject room = source("合成范围变更");
    store.registerRoom(room);
    store.captureLocalState();
    store.captureLocalState();
    assertEquals(0, store.policies().length());
    ConversationPolicy policy = new ConversationPolicy(memory);
    policy.set(room, true);
    store.captureLocalState();
    assertEquals(1, store.policies().length());
    assertTrue(store.policies().getJSONObject(0).getBoolean("excluded"));
    assertFalse(HistoryImport.drained(new JSONObject(), store));
    assertTrue(store.excluded(KnowledgeWire.room(room)));
    policy.set(room, false);
    store.captureLocalState();
    assertEquals(1, store.policies().length());
    assertFalse(store.policies().getJSONObject(0).getBoolean("excluded"));
    assertFalse(store.excluded(KnowledgeWire.room(room)));
  }

  @Test
  public void localOnlyAnalysisPauseIsScopedToTheCurrentConnection() throws Exception {
    String session = UUID.randomUUID().toString();
    BackendSettings backend = new BackendSettings(context);
    backend.connected(session);
    context.getSharedPreferences("knowledge", Context.MODE_PRIVATE).edit()
        .putString("local_only_session", session).commit();
    assertTrue(AnalysisRouting.localOnly(context));
    assertEquals(0, AnalysisEngine.runWave(context, true));
    assertTrue(AnalysisEngine.run(context).contains("已暂停"));
    backend.connected(UUID.randomUUID().toString());
    assertFalse(AnalysisRouting.localOnly(context));
    assertTrue(backend.rememberMode(backend.session(), new JSONObject()));
    assertTrue(AnalysisRouting.localOnly(context));
    long epoch = backend.modeEpoch();
    assertFalse(backend.rememberMode(backend.session(), new JSONObject().put("local_only", false)));
    assertTrue(backend.modeEpoch() > epoch);
    assertThrows(IllegalStateException.class,
        () -> backend.rememberMode(session, new JSONObject().put("local_only", false)));
  }

  @Test
  public void collectedRuntimeSourceUsesTimelyConnectionWithoutLegacyIntake() {
    readyRuntimeConnection(true);
    new CollectorReceiver().onReceive(context,
        new android.content.Intent("com.mubai.infoinbox.COLLECTED"));
    android.content.Intent started = org.robolectric.Shadows.shadowOf((Application) context)
        .getNextStartedService();
    assertNotNull(started);
    assertEquals(RuntimeMessageService.class.getName(), started.getComponent().getClassName());
    assertEquals("sync", started.getAction());
    android.app.job.JobScheduler jobs=context.getSystemService(android.app.job.JobScheduler.class);
    assertNull(jobs.getPendingJob(8803));
    assertNull(jobs.getPendingJob(8811));
    assertTrue(context.getSharedPreferences("collector-events", Context.MODE_PRIVATE)
        .getLong("dirty_at", 0) > 0);
  }

  @Test
  public void disabledTimelyConnectionKeepsDurableSyncFallbackWithoutLocalAiIntake() {
    readyRuntimeConnection(false);
    new CollectorReceiver().onReceive(context,
        new android.content.Intent("com.mubai.infoinbox.COLLECTED"));
    android.app.job.JobScheduler jobs=context.getSystemService(android.app.job.JobScheduler.class);
    assertNotNull(jobs.getPendingJob(8811));
    assertNull(jobs.getPendingJob(8803));
  }

  @Test
  public void manualRuntimeAnalysisReportsActualScheduling() throws Exception {
    readyRuntimeConnection(false);
    android.app.job.JobScheduler jobs = context.getSystemService(android.app.job.JobScheduler.class);
    android.content.SharedPreferences sync = context.getSharedPreferences("knowledge", Context.MODE_PRIVATE);
    sync.edit().putBoolean("enabled", false).commit();
    assertTrue(AnalysisEngine.run(context).contains("同步已关闭"));
    assertNull(jobs.getPendingJob(8811));
    assertFalse(KnowledgeSync.enabled(context));
    sync.edit().putBoolean("enabled", true).commit();
    assertTrue(AnalysisEngine.run(context).contains("已排队"));
    assertNotNull(jobs.getPendingJob(8811));
    jobs.cancel(8811);
    org.robolectric.Shadows.shadowOf(jobs).failOnJob(8811);
    assertTrue(AnalysisEngine.run(context).contains("未能安排"));
    assertNull(jobs.getPendingJob(8811));
  }

  @Test
  public void localEditsAndControlOutboxWakeTheTimelyConnection() throws Exception {
    readyRuntimeConnection(true);
    try (MemoryStore main = new MemoryStore(context)) {
      main.save(source("本地确认的合成事实"), "合成记忆", "fact");
      android.content.Intent started=org.robolectric.Shadows.shadowOf((Application) context)
          .getNextStartedService();
      assertNotNull(started);
      assertEquals("sync", started.getAction());
      assertEquals(RuntimeMessageService.class.getName(), started.getComponent().getClassName());
      assertNull(context.getSystemService(android.app.job.JobScheduler.class).getPendingJob(8811));
      KnowledgeStore mainStore = new KnowledgeStore(main, "https://fixture.invalid");
      RuntimeActions.enqueue(mainStore, "/v1/agent/intents/"+UUID.randomUUID(),
          new JSONObject().put("expected_revision", 1).put("action", "pause"), "合成暂停");
      assertEquals("sync", org.robolectric.Shadows.shadowOf((Application) context)
          .getNextStartedService().getAction());
      assertEquals(1, RuntimeActions.list(mainStore).length());
    } finally {
      context.deleteDatabase("information.db");
    }
  }

  @Test
  public void rejectedTimelyServiceStartRetainsJobAndSkipsOldAiQueue() throws Exception {
    readyRuntimeConnection(true);
    Context restricted = new android.content.ContextWrapper(context) {
      @Override public android.content.ComponentName startForegroundService(android.content.Intent intent) {
        throw new IllegalStateException("background_service_restricted");
      }
    };
    new CollectorReceiver().onReceive(restricted,
        new android.content.Intent("com.mubai.infoinbox.COLLECTED"));
    android.app.job.JobScheduler jobs=context.getSystemService(android.app.job.JobScheduler.class);
    assertNotNull(jobs.getPendingJob(8811));
    assertNull(jobs.getPendingJob(8803));
    assertEquals(0, AnalysisEngine.intake(restricted, true));
  }

  @Test
  public void oneSystemWakeDrainsAllDueRulesWithoutDuplicateDelivery() throws Exception {
    org.robolectric.Shadows.shadowOf((Application) context)
        .grantPermissions(android.Manifest.permission.POST_NOTIFICATIONS);
    android.app.NotificationManager notices =
        context.getSystemService(android.app.NotificationManager.class);
    try (MemoryStore main = new MemoryStore(context)) {
      OrganizerStore organizer = new OrganizerStore(main);
      long due = System.currentTimeMillis() - 1000;
      String[] ids = new String[3];
      for (int i = 0; i < ids.length; i++) {
        JSONObject original = source("合成到期提醒").put("msg_id", 700 + i);
        JSONObject proposal = organizer.manual(original, "todo", "到期事项 " + i);
        JSONObject edited = new JSONObject().put("title", "到期事项 " + i)
            .put("state", "open").put("involvement", "self")
            .put("timezone", "Asia/Shanghai").put("due_at", due)
            .put("starts_at", JSONObject.NULL).put("ends_at", JSONObject.NULL);
        ids[i] = organizer.confirm(proposal, edited, due, due - 1000);
      }
      ReminderScheduler.onAlarm(context, ids[0], 1, due);
      for (String id : ids) assertEquals("posted", organizer.reminder(id).getString("state"));
      assertEquals(3, org.robolectric.Shadows.shadowOf(notices).getAllNotifications().size());
      ReminderScheduler.onAlarm(context, ids[0], 1, due);
      assertEquals(3, org.robolectric.Shadows.shadowOf(notices).getAllNotifications().size());
      try (android.database.Cursor rows = main.getReadableDatabase()
          .rawQuery("SELECT count(*) FROM delivery_history", null)) {
        assertTrue(rows.moveToFirst());
        assertEquals(3, rows.getInt(0));
      }
    } finally {
      notices.cancelAll();
      context.deleteDatabase("information.db");
    }
  }

  @Test
  public void schemaFourUpgradePreservesExistingConfirmedMemory() throws Exception {
    memory.save(source("历史原文"), "已有的长期记忆", "fact");
    for (String table :
        new String[] {
          "knowledge_meta",
          "knowledge_shadow",
          "knowledge_outbox",
          "knowledge_sources",
          "knowledge_rooms",
          "knowledge_source_refs",
          "knowledge_priority",
          "knowledge_ack_outbox"
        }) {
      memory.getWritableDatabase().execSQL("DROP TABLE " + table);
    }
    memory.getWritableDatabase().setVersion(4);
    memory.close();
    memory = new MemoryStore(context, name);
    store = new KnowledgeStore(memory, "https://fixture.invalid");
    assertEquals(10, memory.getReadableDatabase().getVersion());
    assertEquals("已有的长期记忆", memory.list().getJSONObject(0).getString("title"));
    assertEquals(0, store.mutations().length());
  }

  @Test
  public void schemaNineUpgradeIndexesLocalLookupsWithoutLosingPendingSources() throws Exception {
    store.intake(new JSONArray().put(source("升级前待同步")));
    String operation = store.mutations().getJSONObject(0).getString("operation_id");
    memory.getWritableDatabase().execSQL("DROP INDEX knowledge_shadow_local");
    memory.getWritableDatabase().execSQL("DROP INDEX knowledge_outbox_priority");
    memory.getWritableDatabase().setVersion(9);
    memory.close();
    memory = new MemoryStore(context, name);
    store = new KnowledgeStore(memory, "https://fixture.invalid");
    assertEquals(operation, store.mutations().getJSONObject(0).getString("operation_id"));
    try (android.database.Cursor plan = store.db.rawQuery(
        "EXPLAIN QUERY PLAN SELECT payload FROM knowledge_shadow WHERE space=? AND local_id=?"
            + " AND local_id<>'' AND revision>0 LIMIT 1", new String[] {store.space, "missing"})) {
      assertTrue(plan.moveToFirst());
      assertTrue(plan.getString(3).contains("knowledge_shadow_local"));
    }
  }

  @Test
  public void unavailableServicePreservesRetryBudgetAndBacksOffOncePerWave() throws Exception {
    OrganizerStore organizer = new OrganizerStore(memory);
    long now = System.currentTimeMillis();
    organizer.enqueue(new JSONArray().put(source("待整理").put("type", 1)));
    store.db.execSQL("UPDATE queued_sources SET retries=4");
    for (int minutes : new int[] {5, 10, 20, 40, 60, 60}) {
      JSONObject batch = organizer.claim(now, 0);
      organizer.fail(batch.getString("id"), now, false, "model_unavailable");
      AnalysisEngine.deferService(context, now);
      AnalysisEngine.deferService(context, now + 50);
      assertEquals(minutes * 60000L, AnalysisEngine.retryDelay(context, now));
      now += minutes * 60000L;
      assertEquals(0, AnalysisEngine.retryDelay(context, now));
    }
    try (Cursor c = store.db.rawQuery("SELECT state,retries FROM queued_sources", null)) {
      assertTrue(c.moveToFirst());
      assertEquals("pending", c.getString(0));
      assertEquals(4, c.getInt(1));
    }
    AnalysisEngine.resetBackoff(context);
    AnalysisEngine.deferService(context, now);
    assertEquals(300000L, AnalysisEngine.retryDelay(context, now));
    AnalysisEngine.resetBackoff(context);
  }

  @Test
  public void modelLimitWaitsWithoutChargingTheSourceOrConfusingOwnership() throws Exception {
    RuntimeBackendClient.AnalysisFailure limited =
        RuntimeBackendClient.unavailable("information_model_rate_limited", 420);
    assertEquals("model_rate_limited", limited.code);
    AnalysisEngine.deferService(context, 1000, limited.retryAfterMs);
    assertEquals(420000L, AnalysisEngine.retryDelay(context, 1000));
    assertEquals("backend_unavailable", RuntimeBackendClient.unavailable("proxy text", 0).code);
    assertThrows(RuntimeBackendClient.AnalysisBusy.class,
        () -> RuntimeBackendClient.unavailable("information_analysis_busy", 0));
    OrganizerStore organizer = new OrganizerStore(memory);
    organizer.enqueue(new JSONArray().put(source("待整理").put("type", 1)));
    long now = System.currentTimeMillis();
    for (String code : new String[] {limited.code,
        RuntimeBackendClient.unavailable("information_processing_moved", 0).code}) {
      JSONObject batch = organizer.claim(now, 0);
      organizer.fail(batch.getString("id"), now, false, code);
      now += 60000;
    }
    assertEquals(0, android.database.DatabaseUtils.longForQuery(store.db,
        "SELECT retries FROM queued_sources", null));
    AnalysisEngine.resetBackoff(context);
  }

  @Test
  public void staleReceiptNeedsAnExactLiveReadbackBeforeAdvancing() throws Exception {
    store.intake(new JSONArray().put(source("不可替换的原文")));
    JSONObject op = store.mutations().getJSONObject(0);
    JSONObject current = new JSONObject(op.getJSONObject("record").toString())
        .put("revision", 1).put("deleted", false).put("updated_at", 100)
        .put("due_date", JSONObject.NULL).put("sync", new JSONObject());
    assertFalse(store.reconcileSource(op, new JSONObject(current.toString()).put("text", "另一版本")));
    assertThrows(IllegalStateException.class, () -> store.receiveReceipt(new JSONObject()
        .put("status", "accepted").put("operation_id", op.getString("operation_id"))
        .put("record_id", current.getString("record_id"))
        .put("record", new JSONObject(current.toString()).put("text", "错配回执"))));
    assertFalse(store.reconcileSource(op, new JSONObject(current.toString()).put("revision", 2)));
    assertFalse(store.reconcileSource(op, new JSONObject(current.toString()).put("deleted", true)));
    assertFalse(store.reconcileSource(new JSONObject(op.toString()).put("operation_id", "later"), current));
    assertEquals(op.getString("operation_id"), store.mutations().getJSONObject(0).getString("operation_id"));
    KnowledgeSync.CatchUp progress = new KnowledgeSync.CatchUp();
    progress.checkReceipt(store, op);
    assertFalse("A rejected readback must not extend the job", progress.advanced);
    assertTrue(store.reconcileSource(op, current));
    progress.checkReceipt(store, op);
    assertTrue("A verified prefix permits another bounded cycle", progress.advanced);
    assertEquals(0, store.mutations().length());
    assertEquals(1, store.applied().length());
    assertEquals(1, store.shadow(current.getString("record_id")).getInt("revision"));
  }

  @Test
  public void interruptedHistoryBatchRollsBackAndResumesOnce() throws Exception {
    JSONObject first = source("旧消息一").put("msg_id", 111);
    JSONObject second = source("旧消息二").put("msg_id", 112);
    JSONArray interrupted = new JSONArray() {
      @Override public JSONObject getJSONObject(int index) throws org.json.JSONException {
        if (index == 0) Thread.currentThread().interrupt();
        return super.getJSONObject(index);
      }
    };
    interrupted.put(first).put(second);
    try {
      store.intake(interrupted);
      fail("interrupted intake committed");
    } catch (InterruptedException expected) {
      // The transaction includes the native locator as well as the outbox operation.
    } finally {
      Thread.interrupted();
    }
    assertEquals(0, store.mutations().length());
    assertEquals(0, android.database.DatabaseUtils.queryNumEntries(store.db, "knowledge_sources"));
    JSONArray resumed = new JSONArray().put(first).put(second);
    assertTrue(store.intake(resumed));
    store.intake(resumed);
    assertEquals(2, store.mutations().length());
    assertEquals(2, android.database.DatabaseUtils.queryNumEntries(store.db, "knowledge_sources"));
  }

  @Test
  public void cancelledKnowledgeCycleDoesNotResumeSyncAfterJobStop() throws Exception {
    readyRuntimeConnection(false);
    java.util.concurrent.atomic.AtomicReference<Throwable> failure = new java.util.concurrent.atomic.AtomicReference<>();
    Thread task = new Thread(() -> {
      Thread.currentThread().interrupt();
      try { KnowledgeSync.runCycle(context, false); }
      catch (Throwable interrupted) { failure.set(interrupted); }
    });
    task.start(); task.join(2000);
    assertFalse(task.isAlive());
    assertTrue(failure.get() instanceof InterruptedException);
    assertEquals("0", store.meta("last_sync", "0"));
  }

  @Test
  public void schemaEightUpgradeKeepsConfirmedDataAndIndexesCrossSpaceForgetChecks() throws Exception {
    JSONObject original = source("保留原文");
    memory.save(original, "用户已确认", "fact");
    memory.getWritableDatabase().execSQL("DROP INDEX knowledge_shadow_source");
    memory.getWritableDatabase().execSQL("DROP INDEX knowledge_outbox_source");
    memory.getWritableDatabase().setVersion(8);
    memory.close();
    memory = new MemoryStore(context, name);
    store = new KnowledgeStore(memory, "https://fixture.invalid");
    assertEquals(10, memory.getReadableDatabase().getVersion());
    assertEquals("用户已确认", memory.list().getJSONObject(0).getString("title"));
    String base = MemoryStore.reference(original);
    memory.getWritableDatabase().execSQL(
        "INSERT INTO knowledge_shadow(space,id,payload) VALUES(?,?,?)",
        new Object[] {"another-server", base + ":part:12", "{\"deleted\":true}"});
    assertFalse(new ConversationPolicy(memory).allowsAiSource(original));
    assertTrue(new ConversationPolicy(memory).allowsAiSource(source("其他消息").put("msg_id", 999)));
    memory.getWritableDatabase().delete("knowledge_shadow", null, null);
    memory.getWritableDatabase().execSQL(
        "INSERT INTO knowledge_outbox(space,id,action) VALUES(?,?,?)",
        new Object[] {"another-server", base + ":part:2", "forget"});
    assertFalse(new ConversationPolicy(memory).allowsAiSource(original));
    try (Cursor plan = memory.getReadableDatabase().rawQuery(
        "EXPLAIN QUERY PLAN SELECT payload FROM knowledge_shadow WHERE id>=? AND id<?",
        new String[] {base + ":part:", base + ":part;"})) {
      assertTrue(plan.moveToFirst());
      assertTrue(plan.getString(3).contains("knowledge_shadow_source"));
    }
  }

  @Test
  public void runtimeDecisionsKeepStableReceiptsInAnOfflineOutbox() throws Exception {
    JSONObject body=new JSONObject().put("session_id","fixture").put("decision","keep_server").put("expected_revision",7);
    RuntimeActions.enqueue(store,"/v1/agent/review/sync/conflict",body,"保留服务端版本");
    JSONObject saved=RuntimeActions.list(store).getJSONObject(0);
    assertEquals(saved.getString("operation"),saved.getJSONObject("payload").getString("operation_id"));
    assertEquals(7,saved.getJSONObject("payload").getInt("expected_revision"));
    memory.close();memory=new MemoryStore(context,name);store=new KnowledgeStore(memory,"https://fixture.invalid");
    assertEquals(saved.getString("operation"),RuntimeActions.list(store).getJSONObject(0).getString("operation"));
    RuntimeActions.discard(store,saved.getString("operation"));assertEquals(0,RuntimeActions.list(store).length());
  }

  @Test
  public void externalMatterEditsUseRuntimeActionsInsteadOfOverwritingKnowledge() throws Exception {
    JSONObject record=KnowledgeWire.draft("fixture:external","todo","manual",1791800000000L).put("title","原待办").put("confirmed",true).put("state","open").put("revision",1).put("deleted",false).put("updated_at",1791800000000L)
        .put("origin",new JSONObject().put("source_type","agent_harness").put("work_item_id","work:external").put("work_revision",1).put("external_bound",true));
    store.applyRecord(record,false);
    String local;
    try(android.database.Cursor row=store.db.rawQuery("SELECT local_id FROM knowledge_shadow WHERE space=? AND id=?",new String[]{store.space,"fixture:external"})){assertTrue(row.moveToFirst());local=row.getString(0);}
    store.db.execSQL("UPDATE work_items SET title='修改后的待办',revision=revision+1 WHERE id=?",new Object[]{local});
    JSONObject draft=store.localRecord(local,"todo");store.queue(draft,local,"upsert");store.queue(draft,local,"upsert");
    assertEquals(0,store.mutations().length());
    JSONArray actions=RuntimeActions.list(store);assertEquals(1,actions.length());
    assertEquals(1,actions.getJSONObject(0).getJSONObject("payload").getInt("expected_revision"));
    assertEquals("修改后的待办",actions.getJSONObject(0).getJSONObject("payload").getJSONObject("changes").getString("title"));
  }

  private JSONObject source(String text) throws Exception {
    return new JSONObject()
        .put("account_id", "test-owner")
        .put("msg_id", 1)
        .put("talker", "test-person")
        .put("content", text)
        .put("created_at", 1791800000000L)
        .put("is_send", 0)
        .put("conversation_title", "合成会话");
  }

  @Test
  public void chargedArchiveRespectsUploadLimitAndExclusionWithoutAcknowledgingRows()
      throws Exception {
    JSONArray batch = new JSONArray();
    for (int i = 1; i <= 105; i++) batch.put(source("补录").put("msg_id", i));
    assertTrue(store.intake(batch));
    assertEquals(30, store.mutations(true, false).length());
    JSONArray fast = store.mutations(true, false, true);
    assertEquals(100, fast.length());
    assertEquals(fast.getJSONObject(0).getString("operation_id"),
        store.mutations(true, false, true).getJSONObject(0).getString("operation_id"));
    new ConversationPolicy(memory).set(source("补录"), true);
    assertEquals(0, store.mutations(true, false, true).length());
  }

  @org.junit.Test
  public void handoffUsesOnlyMappedLiveRoomsAndHonorsLocalExclusion() throws Exception {
    JSONObject included = source("已同步"), denied = source("排除").put("talker", "denied");
    String room = store.registerRoom(included);
    String blocked = store.registerRoom(denied);
    store.registerRoom(source("未同步").put("talker", "pending"));
    new ConversationPolicy(memory).set(denied, true);
    JSONObject status = new JSONObject().put("eligible_room_ids",
        new JSONArray().put(room).put(blocked).put("unknown"));
    assertEquals(java.util.Collections.singleton(room), RuntimeProcessing.handoffRooms(store, status));
    assertTrue(RuntimeProcessing.handoffRooms(store,
        new JSONObject().put("eligible_room_ids", new JSONArray())).isEmpty());
    assertEquals(2, RuntimeProcessing.handoffRooms(store, new JSONObject()).size());
  }

  @Test
  public void processingReceiptRequiresEveryUploadedPartOfTheSameNativeVersion() throws Exception {
    JSONObject original = source("长".repeat(60001)).put("type", 1);
    OrganizerStore organizer = new OrganizerStore(memory);
    organizer.enqueue(new JSONArray().put(original));
    store.intake(new JSONArray().put(original));
    JSONArray batch = store.mutations();
    assertEquals(2, batch.length());
    for (int i = 0; i < 2; i++) {
      JSONObject op = batch.getJSONObject(i);
      JSONObject receipt = new JSONObject().put("revision", 1)
          .put("reference", op.getJSONObject("record").getString("record_id"));
      RuntimeProcessing.applyProgress(store, new JSONObject().put("next_cursor", i + 1)
          .put("items", new JSONArray().put(receipt)));
      assertEquals(0, organizer.queueStats().optInt("done"));
      accept(op, 1);
    }
    assertEquals(21, organizer.queueStats().getInt("done"));
    store.db.execSQL("UPDATE queued_sources SET state='failed',retries=4 WHERE segment=0");
    RuntimeProcessing.replayReceipts(store);
    assertEquals(21, organizer.queueStats().getInt("done"));
    organizer.enqueue(new JSONArray().put(source("新版本").put("type", 1)));
    JSONObject late = new JSONObject().put("revision", 1)
        .put("reference", batch.getJSONObject(0).getJSONObject("record").getString("record_id"));
    RuntimeProcessing.applyProgress(store, new JSONObject().put("next_cursor", 3)
        .put("items", new JSONArray().put(late)));
    assertEquals(1, organizer.queueStats().getInt("pending"));
    assertEquals("3", store.meta("processing_cursor", "0"));
  }

  @org.junit.Test
  public void partialOwnershipStopsOnlyPreparedOrRuntimeSources() throws Exception {
    String base="https://fixture.invalid";
    context.getSharedPreferences("backend",Context.MODE_PRIVATE).edit()
        .putString("base",base).putString("owner_session",UUID.randomUUID().toString()).commit();
    JSONObject runtime=source("已交接").put("type",1).put("talker","runtime-room").put("msg_id",41);
    JSONObject preparing=source("正在交接").put("type",1).put("talker","preparing-room").put("msg_id",42);
    JSONObject nativeSource=source("尚未交接").put("type",1).put("talker","native-room").put("msg_id",43);
    String runtimeRoom=store.registerRoom(runtime), preparingRoom=store.registerRoom(preparing);
    String nativeRoom=store.registerRoom(nativeSource);
    BackendSettings backend=new BackendSettings(context);
    JSONObject status;
    try (java.io.InputStream fixture = getClass().getResourceAsStream("/processing-status.json")) {
      assertNotNull(fixture);
      status = new JSONObject(new String(fixture.readAllBytes(), java.nio.charset.StandardCharsets.UTF_8));
    }
    assertTrue(status.getBoolean("owner_review_supported"));
    JSONArray states = status.getJSONArray("items");
    assertEquals(0, states.length());
    RuntimeProcessing.rememberOwnership(context, store, backend, states
        .put(new JSONObject().put("room_id",runtimeRoom).put("state","runtime").put("epoch",2))
        .put(new JSONObject().put("room_id",preparingRoom).put("state","preparing").put("epoch",3)));
    assertFalse(RuntimeProcessing.owns(context));
    assertEquals("2",store.meta("processing_epoch:"+runtimeRoom,"0"));
    assertEquals("3",store.meta("processing_epoch:"+preparingRoom,"0"));
    OrganizerStore organizer=new OrganizerStore(memory);
    organizer.enqueue(new JSONArray().put(runtime).put(preparing).put(nativeSource));
    JSONObject batch=organizer.claim(System.currentTimeMillis(),0,false);
    assertNotNull(batch);
    assertEquals(1,batch.getJSONArray("sources").length());
    assertEquals("native-room",batch.getJSONArray("sources").getJSONObject(0).getString("talker"));
    RuntimeProcessing.rememberOwnership(context,store,backend,new JSONArray()
        .put(new JSONObject().put("room_id",preparingRoom).put("state","runtime").put("epoch",3))
        .put(new JSONObject().put("room_id",nativeRoom).put("state","runtime").put("epoch",4)));
    assertTrue(RuntimeProcessing.owns(context));
    assertNull(organizer.claim(System.currentTimeMillis(),0,false));
    assertThrows(IllegalStateException.class, () -> organizer.requireActiveBatch(batch, System.currentTimeMillis()));
    assertThrows(IllegalStateException.class, () -> RuntimeProcessing.rememberOwnership(context, store, backend,
        new JSONArray().put(new JSONObject().put("room_id",nativeRoom).put("state","native").put("epoch",2))));
  }

  @org.junit.Test
  public void prepareAll137SourcesPreservesScopeWithinTheProtocolBatchLimit() throws Exception {
    String session=UUID.randomUUID().toString();
    context.getSharedPreferences("backend",Context.MODE_PRIVATE).edit()
        .putString("base","https://fixture.invalid").putString("owner_session",session).commit();
    JSONArray rooms=new JSONArray();
    for(int i=0;i<137;i++)rooms.put("source-room-"+i);
    JSONArray requests=RuntimeProcessing.prepareRequests(new BackendSettings(context),store,rooms);
    assertEquals(2,requests.length());
    java.util.Set<String> seen=new java.util.HashSet<>();
    for(int i=0;i<requests.length();i++) {
      JSONObject request=requests.getJSONObject(i);JSONArray batch=request.getJSONArray("room_ids");
      assertTrue(batch.length()>0&&batch.length()<=100);
      assertEquals(session,request.getString("session_id"));
      assertEquals(store.device(),request.getString("device_id"));
      assertEquals(batch.length(),request.getJSONObject("watermarks").length());
      for(int n=0;n<batch.length();n++)assertTrue(seen.add(batch.getString(n)));
    }
    assertEquals(137,seen.size());
    for(int i=0;i<rooms.length();i++)assertTrue(seen.contains(rooms.getString(i)));
  }

  @org.junit.Test
  public void delayedLiveCaptureKeepsItsOriginalTimeAndNeverBecomesBackfill() throws Exception {
    long original=1500000000000L;
    JSONObject message=source("延迟同步的新指令").put("created_at",original)
        .put("_capture_mode","live").put("_captured_at",System.currentTimeMillis()-3600000);
    store.intake(new JSONArray().put(message));
    JSONObject record=store.mutations().getJSONObject(0).getJSONObject("record");
    assertEquals(original,record.getLong("occurred_at"));
    assertEquals("live",record.getJSONObject("origin").getString("capture_mode"));
    assertEquals(message.getLong("_captured_at"),record.getJSONObject("origin").getLong("captured_at"));
  }

  @org.junit.Test
  public void delayedCurrentInputPrecedesFailedHistoryWithoutChangingMessageTime() throws Exception {
    long now=System.currentTimeMillis(), original=1500000000000L;
    JSONObject history=source("历史积压").put("type",1).put("msg_id",71).put("_capture_mode","historical");
    JSONObject fresh=source("延迟到达的当前输入").put("type",1).put("msg_id",72)
        .put("created_at",original).put("_capture_mode","delayed");
    OrganizerStore organizer=new OrganizerStore(memory);
    organizer.enqueue(new JSONArray().put(history).put(fresh));
    memory.getWritableDatabase().execSQL("UPDATE queued_sources SET state='failed' WHERE base_ref=?",
        new Object[] {MemoryStore.reference(history)});
    JSONObject batch=organizer.claim(now,now-7L*86400000L,true);
    assertNotNull(batch);
    assertEquals(0,batch.getInt("priority"));
    assertEquals(1,batch.getJSONArray("sources").length());
    assertEquals(original,batch.getJSONArray("sources").getJSONObject(0).getLong("created_at"));
    assertEquals("延迟到达的当前输入",batch.getJSONArray("sources").getJSONObject(0).getString("content"));
  }

  @org.junit.Test
  public void explicitConflictRebaseKeepsOriginalAndUsesNewOperationAndVersion() throws Exception {
    RuntimeActions.enqueue(store,"/v1/personal-assistant/work-items/fixture",
        new JSONObject().put("action","edit").put("expected_revision",2)
            .put("changes",new JSONObject().put("title","本机修改")),"修改事项");
    JSONObject original=RuntimeActions.list(store).getJSONObject(0);
    String operation=original.getString("operation");
    store.db.execSQL("UPDATE runtime_actions SET state='conflict' WHERE space=? AND operation=?",
        new Object[]{store.space,operation});
    RuntimeActions.rebase(store,operation,7);
    JSONArray active=RuntimeActions.list(store);
    assertEquals(1,active.length());
    JSONObject current=active.getJSONObject(0),payload=current.getJSONObject("payload");
    assertNotEquals(operation,current.getString("operation"));
    assertEquals(operation,payload.getString("_replaces_operation"));
    assertEquals(7,payload.getInt("expected_revision"));
    assertEquals("本机修改",payload.getJSONObject("changes").getString("title"));
    try(Cursor row=store.db.rawQuery("SELECT state,payload FROM runtime_actions WHERE space=? AND operation=?",
        new String[]{store.space,operation})) {
      assertTrue(row.moveToFirst());assertEquals("superseded",row.getString(0));
      assertEquals(2,new JSONObject(row.getString(1)).getInt("expected_revision"));
    }
    assertThrows(IllegalStateException.class,()->RuntimeActions.rebase(store,operation,8));
    assertEquals(1,RuntimeActions.list(store).length());
  }

  private JSONObject received(JSONObject draft, int revision) throws Exception {
    return new JSONObject(draft.toString())
        .put("revision", revision)
        .put("deleted", false)
        .put("updated_at", 1791800000000L + revision);
  }

  private void accept(JSONObject operation, int revision) throws Exception {
    store.receiveReceipt(
        new JSONObject()
            .put("operation_id", operation.getString("operation_id"))
            .put("record_id", operation.getJSONObject("record").getString("record_id"))
            .put("status", "accepted")
            .put("record", received(operation.getJSONObject("record"), revision)));
  }

  private JSONObject pull(String kind, JSONObject value, int cursor) throws Exception {
    return new JSONObject()
        .put("policies", new JSONArray())
        .put("policy_epoch", 0)
        .put("cursor", cursor)
        .put(
            "changes", new JSONArray().put(new JSONObject().put("kind", kind).put("value", value)));
  }

  @Test
  public void pulledSourceBeforeRetriedReceiptIsAcknowledgedOnlyAfterCommit() throws Exception {
    store.intake(new JSONArray().put(source("确认原文")));
    JSONObject op = store.mutations().getJSONObject(0);
    JSONObject server = received(op.getJSONObject("record"), 1).put("due_date", JSONObject.NULL);
    store.applyPull(pull("record", server, 1));
    assertEquals(0, store.applied().length());
    assertEquals(1, store.mutations().length());
    memory.close();
    memory = new MemoryStore(context, name);
    store = new KnowledgeStore(memory, "https://fixture.invalid");
    accept(op, 1);
    JSONArray applied = store.applied();
    assertEquals(1, applied.length());
    assertEquals(server.getString("record_id"), applied.getJSONObject(0).getString("record_id"));
    assertEquals(1, applied.getJSONObject(0).getLong("revision"));
    store.acknowledged(applied);
    assertEquals(0, store.applied().length());
  }

  @Test
  public void immutableOperationSurvivesDatabaseReopen() throws Exception {
    store.intake(new JSONArray().put(source("周四开会")));
    JSONObject first = store.mutations().getJSONObject(0);
    memory.close();
    memory = new MemoryStore(context, name);
    store = new KnowledgeStore(memory, "https://fixture.invalid");
    assertEquals(
        KnowledgeWire.canonical(first),
        KnowledgeWire.canonical(store.mutations().getJSONObject(0)));
    accept(first, 1);
    assertEquals(0, store.mutations().length());
    store.intake(new JSONArray().put(source("周四开会")));
    assertEquals(0, store.mutations().length());
  }

  @Test
  public void manualPdfKeepsOneSourceRevisionAndHonorsRevocation() throws Exception {
    JSONObject input = source("本机附件消息").put("type", 49);
    String id = KnowledgeSync.preparePdf(store, input, "会议.pdf");
    JSONObject op = store.mutations().getJSONObject(0);
    assertEquals(id, op.getJSONObject("record").getString("record_id"));
    assertThrows(IllegalStateException.class,
        () -> KnowledgeSync.preparePdf(store, input, "其他.pdf"));
    assertEquals(op.getString("operation_id"), store.pending(id).getString("operation"));
    accept(op, 1);
    input.put("conversation_title", "新备注");
    assertEquals(id, KnowledgeSync.preparePdf(store, input, "会议.pdf"));
    assertNull(store.pending(id));
    assertEquals(1, store.shadow(id).getLong("revision"));
    new ConversationPolicy(memory).set(input, true);
    assertThrows(IllegalStateException.class,
        () -> KnowledgeSync.preparePdf(store, input, "会议.pdf"));
    assertEquals("本机附件消息", store.localSource(id).getString("content"));
  }

  @Test
  public void changedSourceWaitsForOldReceiptWithoutLosingNewText() throws Exception {
    store.intake(new JSONArray().put(source("周四开会")));
    JSONObject old = store.mutations().getJSONObject(0);
    store.intake(new JSONArray().put(source("改到周五")));
    assertEquals(
        old.getString("operation_id"),
        store.mutations().getJSONObject(0).getString("operation_id"));
    accept(old, 1);
    store.intake(new JSONArray().put(source("改到周五")));
    JSONObject next = store.mutations().getJSONObject(0);
    assertEquals(1, next.getInt("expected_revision"));
    assertEquals("改到周五", next.getJSONObject("record").getString("text"));
  }

  @Test
  public void projectedWorkRevisionDoesNotEchoOrHideAnOfflineEdit() throws Exception {
    JSONObject work = KnowledgeWire.draft("work:project", "todo", "manual", 1791800000000L)
        .put("title", "整理").put("state", "open").put("confirmed", true)
        .put("origin", new JSONObject().put("source_type", "web_manual").put("work_revision", 1));
    store.applyPull(pull("record", received(work, 1), 1));
    store.db.execSQL("UPDATE work_items SET title='整理照片' WHERE id='work:project'");
    store.captureConfirmed();
    JSONObject sent = store.mutations().getJSONObject(0);
    JSONObject accepted = received(sent.getJSONObject("record"), 2).put("due_date", JSONObject.NULL);
    accepted.getJSONObject("origin").put("work_revision", 2);
    store.receiveReceipt(new JSONObject().put("status", "accepted")
        .put("record_id", "work:project").put("operation_id", sent.getString("operation_id"))
        .put("record", accepted));
    store.captureConfirmed();
    assertEquals(0, store.mutations().length());
    store.db.execSQL("UPDATE work_items SET title='重新整理' WHERE id='work:project'");
    store.captureConfirmed();
    JSONObject next = store.mutations().getJSONObject(0);
    assertEquals(2, next.getInt("expected_revision"));
    assertEquals("重新整理", next.getJSONObject("record").getString("title"));
    assertEquals(2, next.getJSONObject("record").getJSONObject("origin").getInt("work_revision"));
  }

  @Test
  public void remoteWorkRescheduleAndCancelUpdateNativeReminderRevision() throws Exception {
    JSONObject draft =
        KnowledgeWire.draft("work:fixture", "todo", "fixture:web-origin", 1791800000000L)
            .put("origin", new JSONObject().put("source_type", "web_manual"))
            .put("title", "项目评审")
            .put("confirmed", true)
            .put("state", "open")
            .put("remind_at", 1791900000000L);
    store.applyPull(pull("record", received(draft, 1), 1));
    store.captureConfirmed();
    assertEquals("First remote creation must not echo", 0, store.mutations().length());
    JSONObject initial = new OrganizerStore(memory).reminder("work:fixture");
    assertEquals(1791900000000L, initial.getLong("due_at"));
    draft.put("remind_at", 1792000000000L);
    store.applyPull(pull("record", received(draft, 2), 2));
    store.captureConfirmed();
    assertEquals("Remote reschedule must not echo", 0, store.mutations().length());
    JSONObject later = new OrganizerStore(memory).reminder("work:fixture");
    assertEquals(1792000000000L, later.getLong("due_at"));
    assertTrue(later.getInt("revision") > initial.getInt("revision"));
    draft.put("state", "cancelled");
    store.applyPull(pull("record", received(draft, 3), 3));
    assertEquals(
        "cancelled", new OrganizerStore(memory).reminder("work:fixture").getString("state"));
    store.captureConfirmed();
    assertEquals("Remote application must not echo into outbox", 0, store.mutations().length());
  }

  @Test
  public void offlineEditIsPreservedUntilExplicitConflictResolution() throws Exception {
    store.intake(new JSONArray().put(source("原始约定")));
    accept(store.mutations().getJSONObject(0), 1);
    memory.save(source("原始约定"), "本机事项信息", "fact");
    store.captureConfirmed();
    JSONObject first = store.mutations().getJSONObject(0);
    accept(first, 1);
    memory.save(source("原始约定"), "手机离线修改", "fact");
    store.captureConfirmed();
    JSONObject offline = store.mutations().getJSONObject(0),
        remote = received(first.getJSONObject("record"), 2).put("title", "网页修改");
    JSONObject idle = new OrganizerStore(memory).queueStats();
    assertFalse(HistoryImport.drained(idle, store));
    store.applyPull(pull("record", remote, 1));
    assertEquals("手机离线修改", memory.list().getJSONObject(0).getString("title"));
    String conflict = UUID.randomUUID().toString();
    store.receiveReceipt(
        new JSONObject()
            .put("record_id", remote.getString("record_id"))
            .put("operation_id", offline.getString("operation_id"))
            .put("status", "conflict")
            .put("conflict_id", conflict));
    assertEquals(0, store.mutations().length());
    assertFalse(HistoryImport.drained(idle, store));
    store.applyPull(
        pull(
            "conflict_resolved",
            new JSONObject().put("record", remote).put("conflict_id", conflict),
            2));
    assertEquals("网页修改", memory.list().getJSONObject(0).getString("title"));
    store.captureConfirmed();
    assertEquals(0, store.mutations().length());
    assertTrue(HistoryImport.drained(idle, store));
  }

  @Test
  public void echoedExclusionsPreserveNamesAndOriginalTime() throws Exception {
    JSONObject room = source("原文");
    ConversationPolicy policy = new ConversationPolicy(memory);
    policy.set(room, true);
    memory.getWritableDatabase().execSQL("UPDATE conversation_exclusions SET created_at=123");
    String roomId = store.registerRoom(room);
    JSONObject pending = store.policies().getJSONObject(0);
    store.receiveReceipt(
        new JSONObject()
            .put("operation_id", pending.getString("operation_id"))
            .put("room_id", roomId)
            .put("excluded", true)
            .put("status", "accepted")
            .put("revision", 1));
    JSONObject remote =
        new JSONObject()
            .put("room_id", roomId)
            .put("revision", 1)
            .put("excluded", true)
            .put("label", "服务器名称");
    JSONObject batch =
        new JSONObject()
            .put("policy_epoch", 1)
            .put("cursor", 1)
            .put("changes", new JSONArray())
            .put("policies", new JSONArray().put(remote));
    store.applyPull(batch);
    assertEquals("合成会话", policy.list().getJSONObject(0).getString("title"));
    try (android.database.Cursor c =
        memory
            .getReadableDatabase()
            .rawQuery("SELECT created_at FROM conversation_exclusions", null)) {
      assertTrue(c.moveToFirst());
      assertEquals(123, c.getLong(0));
    }
    remote.put("revision", 2).put("excluded", false);
    store.applyPull(batch);
    assertFalse(policy.excluded(room));
    remote.put("revision", 3).put("excluded", true);
    store.applyPull(batch);
    assertTrue(policy.excluded(room));
    assertEquals("服务器名称", policy.list().getJSONObject(0).getString("title"));
  }

  @Test
  public void localExclusionImmediatelyStopsPendingSourceUpload() throws Exception {
    JSONObject input = source("应保留在本机");
    store.intake(new JSONArray().put(input));
    assertEquals(1, store.mutations().length());
    new ConversationPolicy(memory).set(input, true);
    assertEquals(0, store.mutations().length());
    assertEquals(1, store.policies().length());
    assertEquals(
        "应保留在本机",
        store
            .localSource(KnowledgeWire.sourceRecords(input).getJSONObject(0).getString("record_id"))
            .getString("content"));
  }

  @Test
  public void deferredArchiveDoesNotHideReadyEditsOrRewindTheCursor() throws Exception {
    store.queue(KnowledgeWire.draft("note:ready", "memory", "room", 1).put("title", "已确认"),
        "local", "upsert");
    JSONArray archive = new JSONArray();
    for (int i = 0; i < 101; i++)
      archive.put(source("历史原文").put("msg_id", i + 1).put("created_at", 1));
    store.intake(archive);
    JSONArray ready = store.mutations(false);
    assertEquals(1, ready.length());
    assertEquals("note:ready", ready.getJSONObject(0).getJSONObject("record").getString("record_id"));
    assertEquals(102, android.database.DatabaseUtils.queryNumEntries(store.db, "knowledge_outbox"));
    assertEquals("source", store.mutations(true, false).getJSONObject(0)
        .getJSONObject("record").getString("kind"));
    store.meta("cursor", 99);
    JSONObject stale = new JSONObject().put("cursor", 90).put("more", false)
        .put("policy_epoch", 2).put("policies", new JSONArray()).put("changes", new JSONArray());
    assertThrows(IllegalStateException.class, () -> store.applyPull(stale));
    assertEquals("99", store.meta("cursor", "0"));
  }

  @Test
  public void typedWithdrawalBlocksUseBeforeUploadAndOnlyRebasesTheMarker() throws Exception {
    JSONObject original = source("敏感原文").put("type", 1);
    store.intake(new JSONArray().put(original));
    JSONObject op = store.mutations().getJSONObject(0);
    accept(op, 1);
    String id = op.getJSONObject("record").getString("record_id");
    memory.save(original, "合成记录", "fact");
    store.captureConfirmed();
    store.db.execSQL("CREATE TABLE messages(account_id,msg_id INTEGER,talker,type INTEGER,is_send INTEGER,"
        + " created_at INTEGER,server_id,content)");
    store.db.execSQL("INSERT INTO messages VALUES('test-owner',1,'test-person',1,0,1791800000000,'','敏感原文'),"
        + "('test-owner',2,'test-person',1,0,1000,'','撤回了一条消息'),"
        + "('test-owner',3,'test-person',34,0,2000,'','语音'),"
        + "('test-owner',4,'excluded',1,0,3000,'','排除')");
    store.db.execSQL("INSERT INTO conversation_exclusions VALUES('test-owner','excluded','',1)");
    String scan = SourceWithdrawal.scanSql(store.space).replace("appstate.", "");
    try (Cursor c = store.db.rawQuery(scan, null)) { assertFalse(c.moveToFirst()); }
    String conflict = UUID.randomUUID().toString();
    store.db.execSQL("UPDATE knowledge_shadow SET conflict_id=? WHERE id=?", new Object[] {conflict, id});
    String room = KnowledgeWire.room(original);
    store.putMeta("processing_epoch:" + room, "1");
    new ConversationPolicy(memory).set(original, true);
    store.db.execSQL("UPDATE messages SET type=268445456,content='撤回了一条消息' WHERE msg_id=1");
    JSONArray notices = new JSONArray();
    try (Cursor c = store.db.rawQuery(scan, null)) {
      while (c.moveToNext()) notices.put(KnowledgeStore.row(c));
    }
    assertEquals(1, notices.length());
    SourceWithdrawal.capture(store, notices);
    assertFalse(new ConversationPolicy(memory).allowsAiSource(original));
    assertEquals(0, memory.memoryPage("", "全部", 0, 10).getInt("total"));
    assertEquals(0, store.mutations().length());
    assertFalse(HistoryImport.drained(new JSONObject(), store));
    JSONObject marker = store.withdrawals().getJSONObject(0);
    assertEquals("withdraw", marker.getString("action"));
    assertEquals(1, marker.getInt("expected_revision"));
    assertFalse(marker.toString().contains("敏感原文"));
    assertFalse(marker.toString().contains("合成会话"));
    SourceWithdrawal.capture(store, notices);
    assertEquals(marker.getString("operation_id"), store.withdrawals().getJSONObject(0).getString("operation_id"));
    JSONObject current = received(marker.getJSONObject("record"), 2);
    store.applyPull(pull("conflict_resolved", new JSONObject().put("conflict_id", conflict)
        .put("record", current), 1));
    new ConversationPolicy(memory).set(original, false);
    assertFalse(new ConversationPolicy(memory).allowsAiSource(original));
    JSONObject rebased = store.withdrawals().getJSONObject(0);
    assertEquals(2, rebased.getInt("expected_revision"));
    assertNotEquals(marker.getString("operation_id"), rebased.getString("operation_id"));
    JSONObject tombstone = received(rebased.getJSONObject("record"), 3).put("deleted",true);
    tombstone.getJSONObject("origin").put("withdrawn", true);
    store.applyPull(pull("record", tombstone, 2));
    store.intake(new JSONArray().put(original));
    assertEquals(0, store.withdrawals().length());
    assertEquals(0, store.mutations().length());
    assertEquals("敏感原文", store.localSource(id).getString("content"));
    assertTrue(new JSONObject(store.shadow(id).getString("payload")).getBoolean("deleted"));
  }

  @Test
  public void withdrawalOfUncertainFirstUploadRefusesWrongRoomAndAbsorbsLateReceipts() throws Exception {
    JSONObject original = source("未确认上传").put("type", 1);
    store.intake(new JSONArray().put(original));
    JSONObject upload = store.mutations().getJSONObject(0);
    JSONObject notice = new JSONObject(original, new String[] {"account_id", "talker", "msg_id"});
    SourceWithdrawal.capture(store, new JSONArray().put(notice.put("type", 1)));
    assertEquals(0, store.withdrawals().length());
    SourceWithdrawal.capture(store, new JSONArray().put(notice.put("type", 268445456)));
    JSONObject marker = store.withdrawals().getJSONObject(0);
    assertEquals(0, marker.getInt("expected_revision"));
    accept(upload, 1);
    JSONObject current = received(marker.getJSONObject("record"), 1);
    JSONObject conflict = new JSONObject().put("status","conflict").put("record_id",current.getString("record_id"))
        .put("operation_id",marker.getString("operation_id"));
    assertThrows(IllegalStateException.class, () -> store.receiveReceipt(conflict.put("current",
        new JSONObject(current.toString()).put("room_id", "other"))));
    store.receiveReceipt(conflict.put("current", current));
    JSONObject retry = store.withdrawals().getJSONObject(0);
    assertEquals(1, retry.getInt("expected_revision"));
    assertFalse(retry.toString().contains("未确认上传"));
    store.receiveReceipt(new JSONObject().put("status","accepted").put("record_id",current.getString("record_id"))
        .put("operation_id",retry.getString("operation_id")).put("record",
            received(retry.getJSONObject("record"), 2).put("deleted",true)));
    assertEquals(0, store.withdrawals().length());
    assertFalse(new ConversationPolicy(memory).allowsAiSource(original));
  }

  @Test
  public void rejectedUploadStaysPendingUntilAnExactTombstoneIsReceived() throws Exception {
    JSONObject input = source("本地原文");
    store.intake(new JSONArray().put(input));
    JSONObject op = store.mutations().getJSONObject(0);
    JSONObject record = received(op.getJSONObject("record"), 1);
    String id = record.getString("record_id");
    JSONObject reply = new JSONObject().put("operation_id", op.getString("operation_id"))
        .put("record_id", id).put("status", "blocked").put("reason", "conversation_excluded");
    store.receiveReceipt(reply);
    reply.put("status", "conflict").put("discarded", "forgotten_source").put("current", record);
    assertThrows(IllegalStateException.class, () -> store.receiveReceipt(reply));
    assertEquals(op.getString("operation_id"), store.pending(id).getString("operation"));
    record.put("deleted", true).put("text", "");
    store.receiveReceipt(reply);
    store.intake(new JSONArray().put(input));
    assertEquals(0, store.mutations().length());
    assertEquals("本地原文", store.localSource(id).getString("content"));
  }

  @Test
  public void oldUploadsWaitForWifiButConfirmedEvidenceCanProceed() throws Exception {
    JSONObject input =
        source("历史原文").put("created_at", System.currentTimeMillis() - 60L * 86400000L);
    store.intake(new JSONArray().put(input));
    JSONObject pending = store.mutations().getJSONObject(0);
    assertEquals(0, store.mutations(false).length());
    memory
        .getWritableDatabase()
        .execSQL(
            "INSERT INTO knowledge_priority VALUES(?,?,?)",
            new Object[] {store.space, "test-owner", 1});
    assertEquals(
        pending.getString("operation_id"),
        store.mutations(false).getJSONObject(0).getString("operation_id"));
  }

  @Test
  public void ordinaryClaimDoesNotConsumePausedHistory() throws Exception {
    OrganizerStore organizer = new OrganizerStore(memory);
    long now = System.currentTimeMillis();
    organizer.enqueue(
        new JSONArray()
            .put(
                source("十年前的原文")
                    .put("type", 1)
                    .put("is_send", 0)
                    .put("created_at", now - 3650L * 86400000L)));
    assertNull(organizer.claim(now, now - 7L * 86400000L));
    JSONObject full = organizer.claim(now, 0);
    assertNotNull(full);
    assertEquals("十年前的原文", full.getJSONArray("sources").getJSONObject(0).getString("content"));
  }

  @Test
  public void analysisBatchKeepsOneConversationAndContinuousTimeWindow() throws Exception {
    long now = 1791800000000L;
    OrganizerStore organizer = new OrganizerStore(memory);
    JSONObject old =
        source("很早的另一个话题").put("type", 1).put("msg_id", 1).put("created_at", now - 7200000);
    JSONObject other =
        source("另一个会话")
            .put("type", 1)
            .put("msg_id", 2)
            .put("talker", "other-room")
            .put("created_at", now - 100);
    JSONObject current = source("这次的当前对话").put("type", 1).put("msg_id", 3);
    organizer.enqueue(new JSONArray().put(old).put(other).put(current));
    JSONArray batch = organizer.claim(now).getJSONArray("sources");
    assertEquals(1, batch.length());
    assertEquals(3, batch.getJSONObject(0).getInt("msg_id"));
  }

  @Test
  public void completeMemorySummarySyncsWithoutReplacingOriginalEvidence() throws Exception {
    String summary = "本人原定周五提交，后与对方明确改为下周一；这是暂定安排，尚待最终确认。";
    JSONObject raw = source("改到下周一吧").put("_information_summary", summary);
    memory.save(raw, "提交安排", "记忆");
    JSONObject saved = memory.list().getJSONObject(0);
    assertEquals(summary, saved.getString("summary"));
    assertEquals("改到下周一吧", saved.getJSONObject("source").getString("content"));
    assertEquals(summary, store.localRecord(saved.getString("ref"), "memory").getString("text"));
  }

  @Test
  public void contextWindowKeepsOldProgressAndRetainsBothSidesAsEvidence() throws Exception {
    long now = 1791800000000L;
    OrganizerStore organizer = new OrganizerStore(memory);
    JSONObject old = source("周五交").put("type", 1).put("msg_id", 1).put("created_at", now - 2000);
    JSONObject current =
        source("改成周一").put("type", 1).put("msg_id", 2).put("created_at", now - 1000);
    JSONObject later = source("先取消吧").put("type", 1).put("msg_id", 3).put("created_at", now);
    organizer.enqueue(new JSONArray().put(old).put(current));
    memory
        .getWritableDatabase()
        .execSQL(
            "UPDATE queued_sources SET state='done' WHERE base_ref=?",
            new Object[] {MemoryStore.reference(old)});
    JSONObject batch = organizer.claim(now, 0);
    organizer.expandContext(batch, new JSONArray().put(later).put(old).put(current), now, 0);
    AnalysisPayload input =
        AnalysisPayload.prepare(
            batch.getJSONArray("sources"), new JSONArray(), new JSONArray(), "Asia/Shanghai");
    assertEquals(3, input.allowed.size());
    assertEquals(2, input.references().length());
    JSONArray refs = new JSONArray();
    for (String ref : input.allowed.keySet()) refs.put(ref);
    JSONObject suggestion =
        new JSONObject()
            .put("title", "提交安排已取消")
            .put("kind", "reference")
            .put("importance", "medium")
            .put("involvement", "self")
            .put("reason", "后文明确取消")
            .put("details", "原计划周五，随后改为周一，最终明确取消，当前无需提交。")
            .put("source_refs", refs);
    JSONObject result = input.validate(new JSONArray().put(suggestion));
    organizer.finish(batch, result, now);
    assertEquals(3, organizer.queueStats().getInt("done"));
    JSONArray evidence =
        memory.suggestions().getJSONObject(0).getJSONObject("source").getJSONArray("evidence");
    assertEquals("周五交", evidence.getJSONObject(0).getString("content"));
    assertEquals("先取消吧", evidence.getJSONObject(2).getString("content"));
    JSONObject savedProposal = memory.suggestions().getJSONObject(0);
    organizer.confirmMemory(savedProposal, "提交安排已取消", "资料");
    JSONObject saved = memory.list().getJSONObject(0);
    assertEquals(suggestion.getString("details"), saved.getString("summary"));
    assertNull(store.localRecord(saved.getString("ref"), "memory"));
    store.intake(new JSONArray().put(old).put(current).put(later));
    JSONArray sourceMutations = store.mutations();
    for (int i = 0; i < sourceMutations.length(); i++) accept(sourceMutations.getJSONObject(i), 1);
    JSONObject record = store.localRecord(saved.getString("ref"), "memory");
    assertEquals(suggestion.getString("details"), record.getString("text"));
    assertEquals(3, record.getJSONArray("source_refs").length());
  }

  @Test
  public void changedContextFencesSendingAndFailureKeepsOldMessagesDone() throws Exception {
    long now = 1791800000000L;
    OrganizerStore organizer = new OrganizerStore(memory);
    JSONObject old = source("原约定").put("type", 1).put("msg_id", 1).put("created_at", now - 1000);
    JSONObject current = source("新的回复").put("type", 1).put("msg_id", 2);
    organizer.enqueue(new JSONArray().put(old).put(current));
    memory
        .getWritableDatabase()
        .execSQL(
            "UPDATE queued_sources SET state='done' WHERE base_ref=?",
            new Object[] {MemoryStore.reference(old)});
    JSONObject batch = organizer.claim(now, 0);
    organizer.expandContext(batch, new JSONArray().put(old).put(current), now, 0);
    organizer.fail(batch.getString("id"), now, false);
    assertEquals(1, organizer.queueStats().getInt("done"));
    JSONObject retry = organizer.claim(now + 61000, 0);
    organizer.expandContext(retry, new JSONArray().put(old).put(current), now + 61000, 0);
    organizer.enqueue(new JSONArray().put(new JSONObject(old.toString()).put("content", "原文已修正")));
    try {
      organizer.requireActiveBatch(retry, now + 61000);
      fail("Changed context must invalidate the run");
    } catch (IllegalStateException expected) {
      assertTrue(expected.getMessage().contains("变化"));
    }
  }

  @Test
  public void forgottenNeighborNeverEntersTheContextWindow() throws Exception {
    long now = 1791800000000L;
    OrganizerStore organizer = new OrganizerStore(memory);
    JSONObject current = source("当前消息").put("type", 1).put("msg_id", 1);
    JSONObject forgotten = source("已遗忘的相邻消息").put("type", 1).put("msg_id", 2);
    memory
        .getWritableDatabase()
        .execSQL(
            "INSERT INTO knowledge_shadow(space,id,revision,hash,payload,local_id)"
                + " VALUES(?,?,1,'','{\"deleted\":true}','')",
            new Object[] {"fixture", MemoryStore.reference(forgotten) + ":part:0"});
    organizer.enqueue(new JSONArray().put(current));
    JSONObject batch = organizer.claim(now, 0);
    organizer.expandContext(batch, new JSONArray().put(forgotten), now, 0);
    assertEquals(1, batch.getJSONArray("sources").length());
  }

  @Test
  public void pendingNewContextDoesNotForgetAnExistingSyncedMemory() throws Exception {
    JSONObject original = source("原约定");
    memory.save(original, "原结论", "记忆");
    store.intake(new JSONArray().put(original));
    accept(store.mutations().getJSONObject(0), 1);
    store.captureConfirmed();
    accept(store.mutations().getJSONObject(0), 1);
    JSONObject later = source("后续修正").put("msg_id", 2);
    JSONObject updated =
        new JSONObject(original.toString())
            .put("_analysis_context_version", "1.2")
            .put("_information_summary", "原约定已有明确修正，当前仍需核对。")
            .put("evidence", new JSONArray().put(original).put(later));
    memory.save(updated, "修正后的结论", "记忆");
    store.captureConfirmed();
    assertEquals(0, store.mutations().length());
    assertEquals(1, memory.list().length());
    store.intake(new JSONArray().put(later));
    accept(store.mutations().getJSONObject(0), 1);
    store.captureConfirmed();
    JSONObject operation = store.mutations().getJSONObject(0);
    assertEquals("upsert", operation.getString("action"));
    assertEquals(2, operation.getJSONObject("record").getJSONArray("source_refs").length());
  }

  @Test
  public void importedMemoryKeepsFullTextWhenItsOriginalIsNotOnThisPhone() throws Exception {
    JSONObject record =
        received(
            KnowledgeWire.draft("memory:remote-fixture", "memory", "remote-room", 1791800000000L)
                .put("title", "跨端确认内容")
                .put("text", "网页已确认的完整结论，包含条件与未确定事项。")
                .put("confirmed", true),
            1);
    store.applyRecord(record, false);
    JSONObject local = memory.list().getJSONObject(0);
    assertEquals(record.getString("text"), local.getString("summary"));
    assertEquals(
        record.getString("record_id"), local.getJSONObject("source").getString("_knowledge_id"));
    assertEquals(
        record.getString("text"),
        store.localRecord(local.getString("ref"), "memory").getString("text"));
    memory.save(
        local.getJSONObject("source").put("_information_summary", "跨端记忆在本机核对后的完整结论。"),
        "本机核对标题",
        "记忆");
    assertEquals(1, memory.list().length());
    assertEquals(
        "跨端记忆在本机核对后的完整结论。", store.localRecord(local.getString("ref"), "memory").getString("text"));
  }

  @Test
  public void leaseExpiryReturnsOnlyDueSourcesAndClearsTheirTemporaryInput() throws Exception {
    OrganizerStore queue = new OrganizerStore(memory);
    queue.enqueue(new JSONArray().put(source("到期原文").put("type", 1).put("created_at", 2))
        .put(source("活跃原文").put("type", 1).put("talker", "other").put("msg_id", 2).put("created_at", 1)));
    JSONObject due = queue.claim(100);
    JSONObject live = queue.claim(101);
    long cutoff = 100 + 6L * 60000L;
    OrganizerStore.expireLeases(store.db, cutoff);
    assertEquals(1, queue.queueStats().getInt("pending"));
    assertEquals(1, queue.queueStats().getInt("leased"));
    queue.requireActiveBatch(live, cutoff);
    try (Cursor row = store.db.rawQuery("SELECT state,input_json FROM analysis_runs WHERE id=?",
        new String[] {due.getString("id")})) {
      assertTrue(row.moveToFirst());
      assertEquals("expired", row.getString(0));
      assertEquals("[]", row.getString(1));
    }
    assertEquals("到期原文", queue.claim(cutoff).getJSONArray("sources").getJSONObject(0).getString("content"));
    assertNull(queue.claim(cutoff));
  }

  @Test
  public void analysisParallelismIsBoundedAndSameRoomCannotOvertake() throws Exception {
    OrganizerStore organizer = new OrganizerStore(memory);
    long now = 1791800000000L;
    JSONArray rows = new JSONArray();
    for (int i = 0; i < 5; i++)
      rows.put(
          source("合成历史 " + i)
              .put("type", 1)
              .put("msg_id", 100 + i)
              .put("talker", "room-" + i)
              .put("created_at", now + i));
    organizer.enqueue(rows);
    java.util.Set<String> rooms = new java.util.HashSet<>();
    for (int i = 0; i < 4; i++) {
      JSONObject batch = organizer.claim(now + 100, 0, true);
      assertNotNull(batch);
      rooms.add(batch.getJSONArray("sources").getJSONObject(0).getString("talker"));
    }
    assertEquals(4, rooms.size());
    assertNull(organizer.claim(now + 100, 0, true));
  }

  @Test
  public void chronologicalRetryBlocksLaterMessagesOnlyInItsOwnRoom() throws Exception {
    OrganizerStore organizer = new OrganizerStore(memory);
    long now = 1791800000000L;
    organizer.enqueue(
        new JSONArray()
            .put(source("早期前提").put("type", 1).put("created_at", now).put("msg_id", 101))
            .put(
                source("一小时后的修正")
                    .put("type", 1)
                    .put("created_at", now + 3600000)
                    .put("msg_id", 102))
            .put(
                source("另一会话")
                    .put("type", 1)
                    .put("created_at", now + 1)
                    .put("msg_id", 103)
                    .put("talker", "other-room")));
    JSONObject first = organizer.claim(now + 4000000, 0, true);
    assertEquals(101, first.getJSONArray("sources").getJSONObject(0).getLong("msg_id"));
    JSONObject other = organizer.claim(now + 4000000, 0, true);
    assertEquals("other-room", other.getJSONArray("sources").getJSONObject(0).getString("talker"));
    assertNull(organizer.claim(now + 4000000, 0, true));
    organizer.fail(first.getString("id"), now + 4000000, false);
    assertNull(organizer.claim(now + 4001000, 0, true));
    JSONObject retry = organizer.claim(now + 4061000, 0, true);
    assertEquals(101, retry.getJSONArray("sources").getJSONObject(0).getLong("msg_id"));
  }

  @Test
  public void earlierKnowledgeKeepsReviewStateScopeAndInvalidatesAfterEdit() throws Exception {
    OrganizerStore organizer = new OrganizerStore(memory);
    JSONObject earlier =
        source("旧原文")
            .put("msg_id", 201)
            .put("created_at", 1000)
            .put("_information_summary", "已确认的旧结论");
    memory.save(earlier, "已确认安排", "记忆");
    memory.save(source("未来原文").put("msg_id", 202).put("created_at", 10000), "未来信息", "记忆");
    memory.save(
        source("其他会话").put("talker", "other-room").put("msg_id", 203).put("created_at", 1000),
        "不能跨会话使用",
        "记忆");
    JSONObject proposed =
        new JSONObject()
            .put("review_ref", "ai:" + AnalysisContract.hash("earlier-summary"))
            .put("title", "待核对安排")
            .put("kind", "memory")
            .put("importance", "low")
            .put("reason", "待核对")
            .put("details", "旧讨论的猜测仍待核对")
            .put("source", source("旧讨论").put("msg_id", 204).put("created_at", 2000));
    android.content.ContentValues values = new android.content.ContentValues();
    values.put("ref", proposed.getString("review_ref"));
    values.put("title", "待核对安排");
    values.put("kind", "memory");
    values.put("importance", "low");
    values.put("reason", "待核对");
    values.put("item_json", proposed.toString());
    values.put("created_at", 2000);
    values.put("state", "pending");
    memory.getWritableDatabase().insertOrThrow("ai_reviews", null, values);
    organizer.enqueue(
        new JSONArray()
            .put(source("后续消息").put("type", 1).put("msg_id", 205).put("created_at", 5000)));
    JSONObject batch = organizer.claim(6000, 0, true);
    JSONArray context = organizer.analysisContext(batch);
    assertEquals(2, context.length());
    assertEquals("confirmed", context.getJSONObject(0).getString("state"));
    assertEquals("pending_review", context.getJSONObject(1).getString("state"));
    AnalysisPayload prepared =
        AnalysisPayload.prepare(
            batch.getJSONArray("sources"), new JSONArray(), context, "Asia/Shanghai");
    JSONObject payload = prepared.input;
    assertEquals(2, payload.getJSONArray("prior_knowledge").length());
    assertFalse(payload.getJSONArray("prior_knowledge").getJSONObject(0).has("_context_source"));
    JSONObject answer =
        new JSONObject()
            .put("title", "后续新结论")
            .put("kind", "memory")
            .put("importance", "medium")
            .put("reason", "依照当前原文核对")
            .put("details", "完整的新结论，仍需核对。")
            .put("involvement", "unclear")
            .put("source_refs", new JSONArray().put(prepared.references().getString(0)));
    JSONObject validated =
        prepared.validate(new JSONArray().put(answer)).getJSONArray("items").getJSONObject(0);
    assertEquals(3, validated.getJSONObject("source").getJSONArray("evidence").length());
    assertEquals(2, validated.getJSONObject("source").getJSONArray("_prior_knowledge").length());
    organizer.requireActiveBatch(batch, 6000);
    String forgotten = MemoryStore.reference(earlier) + ":part:1";
    memory
        .getWritableDatabase()
        .execSQL(
            "INSERT INTO knowledge_outbox(space,id,action) VALUES(?,?,'forget')",
            new Object[] {store.space, forgotten});
    assertFalse(new ConversationPolicy(memory).allowsProposal(validated));
    memory
        .getWritableDatabase()
        .delete("knowledge_outbox", "space=? AND id=?", new String[] {store.space, forgotten});
    memory.save(earlier, "用户已经更正", "记忆");
    assertThrows(IllegalStateException.class, () -> organizer.requireActiveBatch(batch, 6000));
  }

  @Test
  public void backgroundWithTooManySourcesIsSkippedWithoutLosingProvenance() throws Exception {
    JSONArray evidence = new JSONArray();
    for (int i = 0; i < 30; i++)
      evidence.put(source("历史依据").put("msg_id", 300 + i).put("created_at", 1000 + i));
    memory.save(
        source("旧结论").put("msg_id", 300).put("created_at", 1000).put("evidence", evidence),
        "已确认历史结论",
        "记忆");
    OrganizerStore organizer = new OrganizerStore(memory);
    organizer.enqueue(
        new JSONArray()
            .put(source("新消息").put("type", 1).put("msg_id", 400).put("created_at", 5000)));
    JSONObject batch = organizer.claim(6000, 0, true);
    assertEquals(0, organizer.analysisContext(batch).length());
    assertTrue(batch.getJSONArray("sources").getJSONObject(0).getBoolean("_context_incomplete"));
  }

  @Test
  public void discoveringUnqueuedHistoryYieldsTheNewerLeaseWithoutAdvancingIt() throws Exception {
    OrganizerStore organizer = new OrganizerStore(memory);
    long now = 1791800000000L;
    organizer.enqueue(
        new JSONArray()
            .put(source("先入队的新消息").put("type", 1).put("msg_id", 501).put("created_at", now)));
    JSONObject newer = organizer.claim(now + 1, 0, true);
    organizer.yieldToEarlierSources(
        newer,
        new JSONArray()
            .put(
                source("补发现的早期前提")
                    .put("type", 1)
                    .put("msg_id", 500)
                    .put("created_at", now - 3600000)),
        now + 2);
    JSONObject earlier = organizer.claim(now + 3, 0, true);
    assertEquals(500, earlier.getJSONArray("sources").getJSONObject(0).getLong("msg_id"));
    assertEquals(0, organizer.queueStats().optInt("done"));
    assertThrows(IllegalStateException.class, () -> organizer.requireActiveBatch(newer, now + 3));
  }
}

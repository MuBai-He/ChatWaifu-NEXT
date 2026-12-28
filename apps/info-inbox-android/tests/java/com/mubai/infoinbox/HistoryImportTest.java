package com.mubai.infoinbox;

import static org.junit.Assert.*;

import android.app.Application;
import android.content.Context;
import android.net.ConnectivityManager;
import android.net.NetworkCapabilities;
import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.Robolectric;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.RuntimeEnvironment;
import org.robolectric.annotation.Config;

@RunWith(RobolectricTestRunner.class)
@Config(sdk = 33, application = Application.class)
public class HistoryImportTest {
  @org.robolectric.annotation.Implements(value = RootGateway.class, isInAndroidSdk = false)
  public static class EmptyArchive {
    static JSONArray pending = new JSONArray(), uploads = new JSONArray(), nearby = new JSONArray();

    @org.robolectric.annotation.Implementation
    protected JSONArray pendingSources(MemoryStore memory, long floor) {
      return pending;
    }

    @org.robolectric.annotation.Implementation
    protected JSONArray knowledgeCandidates(MemoryStore memory, String space, boolean history) {
      return uploads;
    }

    @org.robolectric.annotation.Implementation
    protected JSONArray contextAround(JSONArray sources, MemoryStore memory) {
      return nearby;
    }

    @org.robolectric.annotation.Implementation
    protected JSONArray query(String sql) {
      return new JSONArray();
    }

    @org.robolectric.annotation.Implementation
    protected void ensureCaptureMetadata() {}

    @org.robolectric.annotation.Implementation
    protected JSONArray knowledgeCandidates(MemoryStore memory, String space, boolean history, boolean charging) {
      return new JSONArray();
    }
  }

  @org.robolectric.annotation.Implements(value = AnalysisRouting.class, isInAndroidSdk = false)
  public static class AnalysisBackend {
    static boolean sent;
    static Runnable beforeSend, afterSend;

    @org.robolectric.annotation.Implementation
    protected static boolean ready(Context context) {
      return true;
    }

    @org.robolectric.annotation.Implementation
    protected static JSONObject analyze(Context context, String id, JSONArray sources,
        JSONArray known, JSONArray prior, AnalysisSendGate gate) throws Exception {
      if (beforeSend != null) beforeSend.run();
      gate.send(() -> sent = true);
      if (afterSend != null) afterSend.run();
      return new JSONObject().put("items", new JSONArray()).put("processed_refs",
          new JSONArray().put(MemoryStore.reference(sources.getJSONObject(0))));
    }
  }

  @org.robolectric.annotation.Implements(value = RuntimeBackendClient.class, isInAndroidSdk = false)
  public static class ReadOnlyRuntime {
    static boolean fail, readReceipts;
    static int requests;

    @org.robolectric.annotation.Implementation
    protected JSONObject request(String path, JSONObject body, AnalysisSendGate gate) throws Exception {
      requests++;
      if (path.equals("/v1/personal-information/status")) {
        if (fail) throw new java.io.IOException("offline");
        return new JSONObject().put("runtime_processing_supported", true).put("model_ready", true)
            .put("local_only", true);
      }
      if (path.startsWith("/v1/personal-information/processing/progress?")) {
        readReceipts = true;
        return new JSONObject().put("items", new JSONArray()).put("next_cursor", 0);
      }
      if (path.startsWith("/v1/personal-information/processing?"))
        return new JSONObject().put("items", new JSONArray());
      if (path.startsWith("/v1/personal-information/sync/pull?"))
        return new JSONObject().put("changes", new JSONArray()).put("policies", new JSONArray())
            .put("cursor", 0).put("policy_epoch", 0).put("more", false);
      if (path.startsWith("/v1/knowledge/status?")) return new JSONObject();
      if (path.equals("/v1/personal-information/sync/ack")) {
        assertEquals(0, body.getJSONArray("applied").length());
        gate.send(() -> {});
        return new JSONObject();
      }
      throw new AssertionError("Unexpected analysis, transfer or upload");
    }
  }

  @Test
  @Config(shadows = {EmptyArchive.class, ReadOnlyRuntime.class},
      instrumentedPackages = "com.mubai.infoinbox")
  public void disabledSyncIsSilentAndLocalOnlyReadsProgressWithoutInvokingAnalysis() throws Exception {
    Context context = RuntimeEnvironment.getApplication();
    context.getSharedPreferences("backend", Context.MODE_PRIVATE).edit()
        .putString("base", "https://fixture.invalid").putBoolean("configured", true)
        .putString("model", "runtime-connection").putBoolean("connected", true)
        .putString("owner_session", java.util.UUID.randomUUID().toString()).commit();
    assertFalse(KnowledgeSync.runCycle(context, false));
    assertEquals(0, ReadOnlyRuntime.requests);
    context.getSharedPreferences("knowledge", Context.MODE_PRIVATE).edit().putBoolean("enabled", true).commit();
    assertFalse(KnowledgeSync.runCycle(context, false));
    assertTrue(ReadOnlyRuntime.readReceipts);
    assertTrue(AnalysisRouting.localOnly(context));
    ReadOnlyRuntime.fail = true;
    assertThrows(java.io.IOException.class, () -> KnowledgeSync.runCycle(context, false));
    assertTrue(AnalysisRouting.localOnly(context));
    assertEquals(0, AnalysisEngine.runWave(context, false));
  }

  private void setWifi(Context context, boolean enabled) {
    ConnectivityManager network = context.getSystemService(ConnectivityManager.class);
    NetworkCapabilities caps = org.robolectric.shadows.ShadowNetworkCapabilities.newInstance();
    if (enabled) org.robolectric.Shadows.shadowOf(caps).addTransportType(NetworkCapabilities.TRANSPORT_WIFI);
    org.robolectric.Shadows.shadowOf(network).setNetworkCapabilities(network.getActiveNetwork(), caps);
    assertEquals(enabled, KnowledgeSync.wifi(context));
  }

  @Test
  @Config(shadows = {EmptyArchive.class, AnalysisBackend.class},
      instrumentedPackages = "com.mubai.infoinbox")
  public void pauseFencesClaimedHistoryInEitherOrder() throws Exception {
    Context context = RuntimeEnvironment.getApplication();
    Runnable pause = () -> HistoryImport.pause(context, "暂停");
    Runnable resume = () -> { pause.run(); HistoryImport.request(context); };
    try (MemoryStore memory = new MemoryStore(context)) {
      OrganizerStore queue = new OrganizerStore(memory);
      JSONObject history = new JSONObject().put("type", 1).put("talker", "room")
          .put("account_id", "owner").put("msg_id", 1).put("is_send", 0).put("created_at", 1)
          .put("_capture_mode", "historical").put("content", "历史资料");
      queue.enqueue(new JSONArray().put(history));
      for (boolean oldest : new boolean[] {false, true}) {
        setWifi(context, true);
        HistoryImport.request(context, oldest);
        expectCancelled(context, pause, null);
        expectCancelled(context, null, pause);
        expectCancelled(context, null, resume);
        expectCancelled(context, () -> setWifi(context, false), null);
        assertEquals(1, queue.queueStats().getInt("pending"));
      }
      setWifi(context, true);
      queue.enqueue(new JSONArray().put(new JSONObject(history.toString())
          .put("msg_id", 2).put("_capture_mode", "delayed")));
      EmptyArchive.nearby = new JSONArray().put(history);
      expectCancelled(context, pause, null);
      EmptyArchive.nearby = new JSONArray();
      HistoryImport.request(context);
      AnalysisBackend.beforeSend = pause;
      AnalysisBackend.afterSend = null;
      AnalysisEngine.run(context, true);
      assertEquals(1, queue.queueStats().getInt("done"));
      assertEquals(1, queue.queueStats().getInt("pending"));
    }
  }

  private void expectCancelled(Context context, Runnable before, Runnable after) {
    HistoryImport.request(context);
    AnalysisBackend.sent = false;
    AnalysisBackend.beforeSend = before;
    AnalysisBackend.afterSend = after;
    try {
      assertThrows(InterruptedException.class, () -> AnalysisEngine.run(context, true));
    } finally {
      Thread.interrupted();
    }
    assertEquals(before == null, AnalysisBackend.sent);
  }

  @Test
  public void pauseRetainsIntentAndLateCompletionCannotReplaceIt() {
    Context context = RuntimeEnvironment.getApplication();
    HistoryImport.request(context);
    assertTrue(HistoryImport.requested(context));
    long run = HistoryImport.epoch(context);
    HistoryImport.pause(context, "暂停，保留进度");
    HistoryImport.complete(context, run);
    assertFalse(HistoryImport.requested(context));
    assertEquals("暂停，保留进度", HistoryImport.status(context));
    HistoryImport.request(context);
    HistoryImport.complete(context, run);
    assertTrue(HistoryImport.requested(context));
  }

  @Test
  @Config(shadows = EmptyArchive.class, instrumentedPackages = "com.mubai.infoinbox")
  public void partialOrFailedQueuesNeverClaimComplete() throws Exception {
    Context context = RuntimeEnvironment.getApplication();
    setWifi(context, true);
    HistoryImport.request(context);
    try (MemoryStore memory = new MemoryStore(context)) {
      KnowledgeStore store = new KnowledgeStore(memory, "https://fixture.invalid");
      for (String state : new String[] {"failed", "leased", "pending"})
        assertFalse(HistoryImport.drained(new JSONObject().put(state, 1), store));
      JSONObject idle = new JSONObject();
      EmptyArchive.pending = new JSONArray().put(1);
      HistoryImport.maybeComplete(context, idle, store);
      assertTrue(HistoryImport.requested(context));
      EmptyArchive.pending = new JSONArray();
      EmptyArchive.uploads = new JSONArray().put(1);
      HistoryImport.maybeComplete(context, idle, store);
      assertTrue(HistoryImport.requested(context));
      EmptyArchive.uploads = new JSONArray();
      HistoryImport.maybeComplete(context, idle, store);
      assertFalse(HistoryImport.requested(context));
    }
  }

  @Test
  public void platformTimeoutPausesAndPreservesResumePath() {
    Context context = RuntimeEnvironment.getApplication();
    HistoryImport.request(context);
    org.robolectric.android.controller.ServiceController<HistoryImportService> controller =
        Robolectric.buildService(HistoryImportService.class).create();
    controller.get().onTimeout(1, 1);
    assertTrue(HistoryImport.requested(context));
    assertTrue(HistoryImport.status(context).contains("进度已保留"));
    controller.destroy();
    HistoryImport.request(context);
    assertTrue(HistoryImport.requested(context));
  }

  @Test
  public void currentPhaseClearsOldConnectionWarningAndKeepsHistoryOrder() {
    Context context = RuntimeEnvironment.getApplication();
    HistoryImport.request(context, true);
    HistoryImport.phase(context, "analysis", "正在按历史顺序整理");
    HistoryImport.failure(context, new java.net.SocketTimeoutException());
    assertFalse(HistoryImport.status(context).contains("连接"));
    HistoryImport.phase(context, "analysis", "正在继续整理");
    assertEquals("正在继续整理", HistoryImport.status(context));
    assertTrue(HistoryImport.oldestFirst(context));
    long beforePause = HistoryImport.epoch(context);
    HistoryImport.request(context, true);
    assertEquals(beforePause, HistoryImport.epoch(context));
    HistoryImport.pause(context, "暂时暂停");
    HistoryImport.phase(context, "analysis", "迟到状态");
    assertEquals("暂时暂停", HistoryImport.status(context));
    assertTrue(HistoryImport.epoch(context) > beforePause);
  }
}

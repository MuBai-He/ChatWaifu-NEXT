package com.mubai.infoinbox;

import android.content.Context;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorCompletionService;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import org.json.JSONArray;
import org.json.JSONObject;

public final class AnalysisEngine {
  private static final Object INTAKE_LOCK = new Object();

  public static int intake(Context context) throws Exception {
    return intake(context, false);
  }

  public static int intake(Context context, boolean fullHistory) throws Exception {
    if (RuntimeProcessing.owns(context)) {
      if (!RuntimeMessageService.requestSync(context)) KnowledgeJob.enqueueNow(context);
      return 0;
    }
    synchronized (INTAKE_LOCK) {
      if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
      try (MemoryStore memory = new MemoryStore(context)) {
        OrganizerStore store = new OrganizerStore(memory);
        RootGateway root = new RootGateway(context);
        root.captureWithdrawals(new KnowledgeStore(memory, new BackendSettings(context).base()));
        JSONArray sources =
            root.pendingSources(
                memory,
                fullHistory ? 0 : store.intakeFloor(),
                fullHistory && HistoryImport.oldestFirst(context));
        if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
        store.enqueue(sources);
        return sources.length();
      }
    }
  }

  public static String run(Context context) throws Exception {
    return run(context, false);
  }

  public static String run(Context context, boolean fullHistory) throws Exception {
    boolean paused = AnalysisRouting.localOnly(context);
    if (paused || RuntimeProcessing.owns(context)) {
      switch (KnowledgeJob.enqueueNow(context)) {
        case DISABLED: return (paused ? "AI 整理已暂停，" : "") + "知识库同步已关闭，资料保留在本机";
        case QUEUED: return paused ? "AI 整理已暂停，知识库同步已排队"
            : "知识库同步已排队，可在持续协助中查看整理进度";
        default: return (paused ? "AI 整理已暂停，" : "") + "系统未能安排同步，资料已保留，请稍后重试";
      }
    }
    intake(context, fullHistory);
    JSONObject result = runBatch(context, fullHistory);
    return result == null
        ? "暂无可处理资料，或同一会话正在整理"
        : "已整理 "
            + result.getJSONArray("processed_refs").length()
            + " 段资料，生成 "
            + result.getJSONArray("items").length()
            + " 条待确认建议";
  }

  /** One bounded wave; the store serializes each room and enforces the global lease cap. */
  public static int runWave(Context context, boolean fullHistory) throws Exception {
    if (AnalysisRouting.localOnly(context)) return 0;
    if (RuntimeProcessing.owns(context)) { KnowledgeJob.enqueueNow(context); return 0; }
    // Intake belongs to jobs 8801/8803 or the foreground history loop.
    if (retryDelay(context, System.currentTimeMillis()) > 0) return 0;
    ExecutorService pool = Executors.newFixedThreadPool(OrganizerStore.MAX_CONCURRENCY);
    List<Future<JSONObject>> tasks = new ArrayList<>();
    ExecutorCompletionService<JSONObject> completed = new ExecutorCompletionService<>(pool);
    int limit = fullHistory ? 32 : 8, submitted = 0, processed = 0;
    long deadline = System.nanoTime() + (fullHistory ? 120_000_000_000L : 30_000_000_000L);
    Exception failure = null;
    try {
      for (int i = 0; i < OrganizerStore.MAX_CONCURRENCY; i++) {
        tasks.add(completed.submit(() -> runBatch(context, fullHistory)));
        submitted++;
      }
      while (!tasks.isEmpty()) {
        Future<JSONObject> task = completed.take();
        tasks.remove(task);
        boolean progressed = false;
        try {
          JSONObject result = task.get();
          if (result != null) {
            processed += result.getJSONArray("processed_refs").length();
            progressed = true;
          }
        } catch (ExecutionException error) {
          if (error.getCause() instanceof Exception) failure = (Exception) error.getCause();
          else throw error;
        }
        if (progressed
            && retryDelay(context, System.currentTimeMillis()) == 0
            && submitted < limit
            && System.nanoTime() < deadline
            && !Thread.currentThread().isInterrupted()) {
          tasks.add(completed.submit(() -> runBatch(context, fullHistory)));
          submitted++;
        }
      }
      if (processed == 0
          && failure != null
          && !(failure instanceof RuntimeBackendClient.AnalysisBusy)) throw failure;
      return processed;
    } catch (InterruptedException stopped) {
      Thread.currentThread().interrupt();
      throw stopped;
    } finally {
      for (Future<JSONObject> task : tasks) task.cancel(true);
      pool.shutdownNow();
    }
  }

  private static JSONObject runBatch(Context context, boolean fullHistory) throws Exception {
    if (AnalysisRouting.localOnly(context)) return null;
    JSONObject batch = null;
    final long epoch = HistoryImport.epoch(context);
    BackendSettings backend = new BackendSettings(context);
    long modeEpoch = backend.modeEpoch();
    String session = backend.session();
    try (MemoryStore memory = new MemoryStore(context)) {
      OrganizerStore store = new OrganizerStore(memory);
      if (!AnalysisRouting.ready(context)) throw new IllegalStateException("请先连接宁宁后端");
      RootGateway root = new RootGateway(context);
      boolean oldest = fullHistory && HistoryImport.oldestFirst(context);
      for (int attempt = 0; attempt < 4; attempt++) {
        if (fullHistory) HistoryImport.requireCurrent(context, epoch);
        batch =
            store.claim(System.currentTimeMillis(), fullHistory ? 0 : store.intakeFloor(), oldest);
        if (batch == null) return null;
        if (!oldest || batch.getInt("priority") < 2) break;
        JSONArray earlier =
            root.earlierPendingSources(memory, batch.getJSONArray("sources").getJSONObject(0));
        if (earlier.length() == 0) break;
        // A partially populated queue cannot establish historical order by itself.
        store.yieldToEarlierSources(batch, earlier, System.currentTimeMillis());
        batch = null;
      }
      if (batch == null) return null;
      batch.put("_mode_epoch", modeEpoch).put("_owner_session", session);
      boolean includesHistory = store.expandContext(
          batch,
          root.contextAround(batch.getJSONArray("sources"), memory),
          System.currentTimeMillis(),
          fullHistory ? 0 : store.intakeFloor());
      boolean needsHistory = fullHistory && includesHistory;
      JSONArray background = store.analysisContext(batch);
      JSONObject response =
          AnalysisRouting.analyze(
              context,
              batch.getString("id"),
              batch.getJSONArray("sources"),
              store.workItems(false),
              background,
              historyGate(
                  context, needsHistory, epoch, new ConversationPolicy(memory).gate(store, batch)));
      if (needsHistory) HistoryImport.requireCurrent(context, epoch);
      if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
      synchronized (ConversationPolicy.SEND_LOCK) {
        store.finish(batch, response, System.currentTimeMillis(), needsHistory ? epoch : null);
      }
      // A successful parallel request cannot cancel a newer rate-limit signal.
      synchronized (AnalysisEngine.class) {
        if (retryDelay(context, System.currentTimeMillis()) == 0) resetBackoff(context);
      }
      try {
        if (fullHistory && HistoryImport.requested(context)) {
          KnowledgeStore knowledge =
              new KnowledgeStore(memory, new BackendSettings(context).base());
          HistoryImport.progress(
              context, store.queueStats(), new JSONObject(knowledge.meta("status", "{}")));
        }
      } catch (Exception unavailable) {
        /* Completed proposals do not depend on a status refresh. */
      }
      context
          .getSharedPreferences("analysis", Context.MODE_PRIVATE)
          .edit()
          .putLong("last_success", System.currentTimeMillis())
          .putString("last_error", "")
          .putString("last_error_code", "")
          .apply();
      return response;
    } catch (Exception error) {
      boolean stopped =
          error instanceof InterruptedException || Thread.currentThread().isInterrupted();
      boolean modelBusy = error instanceof RuntimeBackendClient.AnalysisBusy;
      boolean storageBusy = isStorageBusy(error);
      boolean busy = modelBusy || storageBusy;
      String failureCode = failureCode(error);
      if (!stopped && serviceUnavailable(failureCode)) {
        long minimum = error instanceof RuntimeBackendClient.AnalysisFailure
            ? ((RuntimeBackendClient.AnalysisFailure) error).retryAfterMs : 0;
        deferService(context, System.currentTimeMillis(), minimum);
      }
      if (!stopped && "processing_moved".equals(failureCode)) KnowledgeJob.enqueue(context);
      if (batch != null)
        try (MemoryStore memory = new MemoryStore(context)) {
          new OrganizerStore(memory)
              .fail(batch.getString("id"), System.currentTimeMillis(), stopped || busy, failureCode);
        } catch (android.database.sqlite.SQLiteDatabaseLockedException stillBusy) {
          // The durable lease expires normally; a failed cleanup must not charge
          // a model failure or claim that its local result was committed.
          android.util.Log.w("InboxAnalysis", "failure_checkpoint_deferred storage_busy");
        } catch (android.database.sqlite.SQLiteTableLockedException stillBusy) {
          android.util.Log.w("InboxAnalysis", "failure_checkpoint_deferred storage_busy");
        }
      context
          .getSharedPreferences("analysis", Context.MODE_PRIVATE)
          .edit()
          .putString("last_error", modelBusy ? "其他会话正在整理，稍后继续" : failureMessage(failureCode))
          .putString("last_error_code", failureCode)
          .apply();
      if (stopped) {
        Thread.currentThread().interrupt();
        throw new InterruptedException();
      }
      if (busy) throw error;
      throw new IllegalStateException("本轮整理未完成，资料和进度已保留", error);
    }
  }

  static boolean serviceUnavailable(String code) {
    return "model_unavailable".equals(code) || "backend_unavailable".equals(code)
        || "model_rate_limited".equals(code) || "model_not_ready".equals(code)
        || "network_timeout".equals(code) || "connection_failed".equals(code);
  }

  private static final long MAX_BACKOFF = 60 * 60_000L;

  static long retryDelay(Context context, long now) {
    long until = context.getSharedPreferences("analysis", Context.MODE_PRIVATE)
        .getLong("retry_after", 0);
    long delay = until - now;
    return delay > 0 && delay <= MAX_BACKOFF ? delay : 0;
  }

  static void deferService(Context context, long now) {
    deferService(context, now, 0);
  }

  static synchronized void deferService(Context context, long now, long minimum) {
    // Parallel failures in a wave count as one outage, including across process restarts.
    android.content.SharedPreferences prefs =
        context.getSharedPreferences("analysis", Context.MODE_PRIVATE);
    long remaining = retryDelay(context, now);
    if (remaining > 0) {
      if (minimum > remaining) prefs.edit().putLong("retry_after", now + minimum).apply();
      return;
    }
    int step = Math.min(4, prefs.getInt("backoff_step", 0));
    long delay = Math.min(MAX_BACKOFF, Math.max(minimum, 5 * 60_000L << step));
    prefs.edit().putLong("retry_after", now + delay).putInt("backoff_step", step + 1).apply();
  }

  static synchronized void resetBackoff(Context context) {
    context.getSharedPreferences("analysis", Context.MODE_PRIVATE).edit()
        .remove("retry_after").remove("backoff_step").apply();
  }

  static String failureCode(Exception error) {
    if (isStorageBusy(error)) return "storage_busy";
    if (error instanceof RuntimeBackendClient.AnalysisFailure)
      return ((RuntimeBackendClient.AnalysisFailure) error).code;
    if (error instanceof java.net.SocketTimeoutException) return "network_timeout";
    if (error instanceof java.io.IOException) return "connection_failed";
    if (error instanceof RuntimeBackendClient.StateConflict) return "source_changed";
    if (error instanceof org.json.JSONException || error instanceof IllegalArgumentException)
      return "result_validation_failed";
    return "analysis_failed";
  }

  private static boolean isStorageBusy(Exception error) {
    return error instanceof android.database.sqlite.SQLiteDatabaseLockedException
        || error instanceof android.database.sqlite.SQLiteTableLockedException;
  }

  public static String failureMessage(String code) {
    switch (code) {
      case "storage_busy": return "本地资料库正忙，稍后会自动重试，原文与处理进度保留。";
      case "model_output_invalid": return "模型结果未通过格式或出处校验，可重试失败资料。";
      case "model_unavailable": return "整理模型暂不可用，恢复后重试失败资料。";
      case "model_rate_limited": return "整理模型触发限流，稍后自动重试。知识同步不受影响。";
      case "model_not_ready": return "后端尚未启用整理模型，知识同步不受影响。";
      case "processing_moved": return "该会话已交给后端整理，正在更新同步状态。";
      case "backend_unavailable": return "后端或网关暂不可用，恢复连接后重试。";
      case "network_timeout": return "连接超时，可在网络稳定后重试。";
      case "connection_failed": return "连接中断，可在网络恢复后重试。";
      case "analysis_request_invalid": return "资料批次未通过接入校验，需要重新核对来源。";
      case "source_changed": return "来源或版本发生变化，请刷新后重试。";
      case "result_validation_failed": return "返回结果未通过本机核对，可重试失败资料。";
      default: return "这条记录未记录具体原因，可重试失败资料，原有结果保留。";
    }
  }

  private static AnalysisSendGate historyGate(
      Context context, boolean needsHistory, long epoch, AnalysisSendGate delegate) {
    if (!needsHistory) return delegate;
    // A pause can arrive while the conversation gate waits for the send lock.
    return write -> delegate.send(() -> {
      HistoryImport.requireCurrent(context, epoch);
      if (!KnowledgeSync.wifi(context)) throw new InterruptedException();
      write.run();
    });
  }
}

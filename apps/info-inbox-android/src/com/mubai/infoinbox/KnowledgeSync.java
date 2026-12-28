package com.mubai.infoinbox;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.NetworkCapabilities;
import org.json.JSONArray;
import org.json.JSONObject;

/** One bounded sync cycle. The durable cursor only advances after local application succeeds. */
public final class KnowledgeSync {
  private static final java.util.concurrent.locks.ReentrantLock LOCK =
      new java.util.concurrent.locks.ReentrantLock();

  private KnowledgeSync() {}

  static void checkInterrupted() throws InterruptedException {
    if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
  }

  public static boolean enabled(Context context) {
    return context
        .getSharedPreferences("knowledge", Context.MODE_PRIVATE)
        .getBoolean("enabled", false);
  }

  static boolean wifi(Context context) {
    ConnectivityManager network = context.getSystemService(ConnectivityManager.class);
    NetworkCapabilities caps = network.getNetworkCapabilities(network.getActiveNetwork());
    return caps != null && caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI);
  }

  public static void run(Context context) throws Exception {
    run(context, false);
  }

  public static void run(Context context, boolean fullHistory) throws Exception {
    runCycle(context, fullHistory);
  }

  /** True means a bounded cycle committed progress and still has work to drain. */
  static boolean runCycle(Context context, boolean fullHistory) throws Exception {
    return runCycle(context, fullHistory, null);
  }

  static final class CatchUp {
    boolean advanced;
    boolean liveBacklog;

    void checkReceipt(KnowledgeStore store, JSONObject attempted) throws Exception {
      // A split recovery may hit its request budget after committing only a prefix.
      // Conflicts remain queued, and a new operation for the same ID is not a receipt.
      if (advanced) return;
      String id = attempted.getJSONObject("record").getString("record_id");
      if (store.pending(id) != null) return;
      JSONObject current = store.shadow(id);
      advanced = current != null && current.isNull("conflict_id")
          && current.getLong("revision") > attempted.getLong("expected_revision");
    }

    static boolean available(Context context) {
      if (!enabled(context) || !wifi(context)
          || !context.getSharedPreferences("knowledge", Context.MODE_PRIVATE)
              .getBoolean("history", true)) return false;
      android.os.BatteryManager battery = context.getSystemService(android.os.BatteryManager.class);
      android.os.PowerManager power = context.getSystemService(android.os.PowerManager.class);
      return battery != null && battery.isCharging() && power != null && !power.isPowerSaveMode()
          && (android.os.Build.VERSION.SDK_INT < 29
              || power.getCurrentThermalStatus() < android.os.PowerManager.THERMAL_STATUS_MODERATE);
    }
  }

  static boolean runCycle(Context context, boolean fullHistory, CatchUp catchUp) throws Exception {
    if (catchUp != null) {
      catchUp.advanced = false;
      catchUp.liveBacklog = false;
    }
    LOCK.lockInterruptibly();
    try {
      BackendSettings backend = new BackendSettings(context);
      if (!enabled(context) || !backend.ready()) return false;
      try (MemoryStore memory = new MemoryStore(context)) {
        KnowledgeStore store = new KnowledgeStore(memory, backend.base());
        RuntimeBackendClient client = backend.client();
        RootGateway root = new RootGateway(context);
        root.ensureCaptureMetadata();
        root.captureWithdrawals(store);
        store.device();
        String session = backend.session();
        JSONObject capabilities = client.request("/v1/personal-information/status", null);
        requireSession(context, backend, session);
        boolean localOnly = backend.rememberMode(session, capabilities);
        boolean withdrawals = Boolean.TRUE.equals(capabilities.opt("supports_source_withdrawal"));
        store.putMeta("supports_source_withdrawal", Boolean.toString(withdrawals));
        boolean charging = catchUp != null && localOnly && CatchUp.available(context);
        if (capabilities.optBoolean("runtime_processing_supported")) {
          JSONObject ownership = client.request("/v1/personal-information/processing?session_id="
              + backend.session(), null);
          RuntimeProcessing.rememberOwnership(context, store, backend, ownership.getJSONArray("items"));
          store.putMeta("owner_review_supported", Boolean.toString(ownership.optBoolean("owner_review_supported")));
        }
        synchronized (ConversationPolicy.SEND_LOCK) {
          // Capture local edits before any remote version can replace their baseline.
          store.captureLocalState();
        }
        // Revocation must not wait behind a large historical pull or require Wi-Fi.
        if (store.policies().length() > 0) {
          try {
            push(client, backend, store, new JSONArray(), store.policies());
          } catch (RuntimeBackendClient.StateConflict stalePolicy) {
            if (!"policy_changed_pull_required".equals(stalePolicy.reason)) throw stalePolicy;
          }
        }
        if (withdrawals && store.withdrawals().length() > 0) {
          try {
            pushMutations(client, backend, store, store.withdrawals(), 20);
          } catch (RuntimeBackendClient.StateConflict stalePolicy) {
            if (!"policy_changed_pull_required".equals(stalePolicy.reason)) throw stalePolicy;
          }
        }
        int pages = charging ? 10 : 5;
        for (int page = 0; page < pages; page++) {
          checkInterrupted();
          long before = Long.parseLong(store.meta("cursor", "0"));
          JSONObject pull = pullPage(context, client, backend, store);
          if (!pull.getBoolean("more")) break;
          if (page + 1 == pages) {
            if (charging) catchUp.advanced = pull.getLong("cursor") > before;
            return true; // Catch up before writing against a stale baseline.
          }
        }
        JSONArray policies = store.policies();
        if (policies.length() > 0) push(client, backend, store, new JSONArray(), policies);
        if (store.policies().length() > 0) return true;
        if (withdrawals && store.withdrawals().length() > 0) {
          pushMutations(client, backend, store, store.withdrawals(), 20);
          if (store.withdrawals().length() > 0) return true;
        }
        boolean history =
            wifi(context)
                && (fullHistory
                    || context
                        .getSharedPreferences("knowledge", Context.MODE_PRIVATE)
                        .getBoolean("history", true));
        checkInterrupted();
        boolean advanced;
        charging = charging && history && CatchUp.available(context);
        long selectionStarted = System.currentTimeMillis();
        JSONArray sources = root.knowledgeCandidates(memory, store.space, history, charging);
        synchronized (ConversationPolicy.SEND_LOCK) {
          checkInterrupted();
          advanced = store.intake(sources);
          store.meta("last_selection", System.currentTimeMillis());
          if (history && sources.length() == 0) store.meta("metadata_checked", selectionStarted / 1000);
        }
        boolean liveBacklog = advanced && sources.length() >= 60
            && sources.getJSONObject(sources.length() - 1).optString("_capture_mode").matches("live|delayed");
        if (catchUp != null) catchUp.liveBacklog = liveBacklog;
        int recoveryBudget = 20;
        int batches = charging ? 10 : 3;
        for (int batch = 0; batch < batches && recoveryBudget > 0; batch++) {
          checkInterrupted();
          if (charging && !CatchUp.available(context)) break;
          JSONArray mutations = store.mutations(history, batch == batches - 1, charging);
          // A receipt can unlock dependent edits. Re-project only when the ready queue drains.
          if (batch > 0 && mutations.length() == 0) {
            synchronized (ConversationPolicy.SEND_LOCK) {
              store.captureConfirmed();
            }
            mutations = store.mutations(history, batch == batches - 1, charging);
          }
          if (mutations.length() == 0) break;
          checkInterrupted();
          recoveryBudget = pushMutations(client, backend, store, mutations, recoveryBudget);
          if (charging) catchUp.checkReceipt(store, mutations.getJSONObject(0));
        }
        checkInterrupted();
        boolean more = pullPage(context, client, backend, store).getBoolean("more");
        checkInterrupted();
        String processingWarning = null;
        requireSession(context, backend, session);
        if (localOnly && capabilities.optBoolean("runtime_processing_supported")) {
          // Read existing receipts without preparing, activating or submitting any AI work.
          RuntimeProcessing.progress(store, client, backend);
        } else if (capabilities.optBoolean("runtime_processing_supported")
            && store.withdrawals().length() == 0) {
          try {
            RuntimeProcessing.synchronize(context, store, client, backend,
                capabilities.optBoolean("model_ready")
                    && capabilities.optLong("model_retry_after_seconds") == 0);
          } catch (RuntimeBackendClient.ProcessingSourcesUnavailable unavailable) {
            // The server rejected the processing handoff, not the committed sync receipts.
            processingWarning = "知识库同步已完成，部分会话暂不能交给后端整理，下次同步时重试。";
          }
        }
        JSONObject status =
            client.request("/v1/knowledge/status?session_id=" + backend.session(), null);
        checkInterrupted();
        store.putMeta("status", status.toString());
        store.meta("last_sync", System.currentTimeMillis());
        // A replay can leave more verified acknowledgements than fit in the two regular pages.
        boolean moreAcks = store.applied().length() > 0;
        if (catchUp != null)
          catchUp.advanced = charging && (catchUp.advanced || moreAcks || (advanced && recoveryBudget > 0));
        boolean pending = more || moreAcks || liveBacklog || ((fullHistory || charging) && advanced)
            || store.mutations(history).length() > 0;
        context
            .getSharedPreferences("knowledge", Context.MODE_PRIVATE)
            .edit()
            .putString("history_status", history
                ? (pending || sources.length() > 0 ? "正在补齐文字历史" : "本轮未发现更多可同步的文字历史")
                : "旧文字历史在启用补齐并连接 Wi-Fi 后同步")
            .putInt("synced_records", status.optInt("records"))
            .putLong("history_checked", System.currentTimeMillis())
            .putString("history_session", backend.session())
            .remove("error")
            .remove("job_failure_site")
            .putString("processing_warning", processingWarning)
            .apply();
        return pending;
      }
    } finally {
      LOCK.unlock();
    }
  }

  private static void requireSession(Context context, BackendSettings backend, String session)
      throws InterruptedException {
    checkInterrupted();
    if (!enabled(context) || !backend.ready() || !backend.session().equals(session))
      throw new InterruptedException("同步已停用或连接已变化");
  }

  private static JSONObject pullPage(
      Context context, RuntimeBackendClient client, BackendSettings backend, KnowledgeStore store)
      throws Exception {
    checkInterrupted();
    String session = backend.session();
    requireSession(context, backend, session);
    String cursor = store.meta("cursor", "0");
    JSONObject pull =
        client.request(
            "/v1/personal-information/sync/pull?session_id="
                + backend.session()
                + "&device_id="
                + store.device()
                + "&after="
                + cursor,
            null);
    requireSession(context, backend, session);
    android.util.Log.i("InboxKnowledge", "pull_received changes="
        + pull.getJSONArray("changes").length());
    synchronized (ReminderScheduler.LOCK) {
      synchronized (ConversationPolicy.SEND_LOCK) {
        // A source-only page cannot replace a native memory or work item.
        JSONArray changes = pull.getJSONArray("changes");
        for (int i = 0; i < changes.length(); i++) {
          JSONObject change = changes.getJSONObject(i);
          if (!"record".equals(change.optString("kind"))
              || !"source".equals(change.getJSONObject("value").optString("kind"))) {
            store.captureConfirmed();
            break;
          }
        }
        checkInterrupted();
        store.applyPull(pull);
      }
      ReminderScheduler.reconcile(context);
    }
    android.util.Log.i("InboxKnowledge", "pull_applied");
    checkInterrupted();
    requireSession(context, backend, session);
    JSONArray applied = store.applied();
    client.request(
        "/v1/personal-information/sync/ack",
        new JSONObject()
            .put("session_id", backend.session())
            .put("device_id", store.device())
            .put("cursor", pull.getLong("cursor"))
            .put("applied", applied),
        write -> {
          requireSession(context, backend, session);
          write.run();
        });
    store.acknowledged(applied);
    if (applied.length() > 0) store.meta("last_confirmation", System.currentTimeMillis());
    android.util.Log.i("InboxKnowledge", "pull_acknowledged");
    return pull;
  }

  // A second selection must never rewrite the source of already indexed pages, or
  // send an unrelated operation that happens to be waiting for this message ID.
  static String preparePdf(KnowledgeStore store, JSONObject source, String name) throws Exception {
    String room = KnowledgeWire.room(source);
    if ((source.optInt("type") & 0xffff) != 49
        || !new ConversationPolicy(store.memory).allowsAiSource(source) || store.excluded(room))
      throw new IllegalStateException("该消息不允许导入附件。");
    JSONObject attachment = new JSONObject(source.toString()).put("_pdf_name", name);
    String id = KnowledgeWire.sourceRecords(attachment).getJSONObject(0).getString("record_id");
    JSONObject saved = store.shadow(id), queued = store.pending(id);
    if (saved == null && queued == null) {
      store.intake(new JSONArray().put(attachment));
    } else {
      if (saved == null || !saved.isNull("conflict_id")
          || (queued != null && !"upsert".equals(queued.getString("action"))))
        throw new IllegalStateException("附件消息正在移除或有冲突，请先同步核对。");
      JSONObject record = new JSONObject((queued == null ? saved : queued).getString("payload"));
      JSONObject origin = record.optJSONObject("origin");
      if (record.optBoolean("deleted") || !room.equals(record.optString("room_id"))
          || origin == null || !"wechat_pdf_message".equals(origin.optString("source_type"))
          || !name.equals(origin.optString("pdf_name")))
        throw new IllegalStateException("附件与已登记的消息不符，原资料已保留。");
    }
    return id;
  }

  static int importPdf(Context context, JSONObject source, String session, String name, byte[] pdf)
      throws Exception {
    LOCK.lockInterruptibly();
    try (MemoryStore memory = new MemoryStore(context)) {
      BackendSettings backend = new BackendSettings(context);
      if (!enabled(context) || !backend.ready())
        throw new IllegalStateException("请先连接宁宁并启用知识库同步。");
      if (!session.equals(backend.session()))
        throw new IllegalStateException("连接已变化，请重新选择附件。");
      RuntimeBackendClient client = backend.client();
      KnowledgeStore store = new KnowledgeStore(memory, backend.base());
      ConversationPolicy policy = new ConversationPolicy(memory);
      String id;
      String room = KnowledgeWire.room(source);
      synchronized (ConversationPolicy.SEND_LOCK) {
        id = preparePdf(store, source, name);
      }
      JSONArray policies = store.policies();
      if (policies.length() > 0) push(client, backend, store, new JSONArray(), policies);
      JSONObject pending = store.pending(id);
      if (pending != null) {
        if (!enabled(context) || !session.equals(backend.session())
            || !pending.getString("action").equals("upsert"))
          throw new IllegalStateException("资料权限已变化，停止上传。");
        push(client, backend, store, new JSONArray().put(new JSONObject()
                .put("operation_id", pending.getString("operation"))
                .put("expected_revision", pending.getLong("expected_revision"))
                .put("action", "upsert")
                .put("record", new JSONObject(pending.getString("payload")))),
            new JSONArray());
      }
      JSONObject saved = store.shadow(id);
      if (saved == null || saved.getLong("revision") < 1
          || store.pending(id) != null || !saved.isNull("conflict_id"))
        throw new IllegalStateException("附件消息尚未同步，请同步后再试。");
      JSONObject payload = new JSONObject()
          .put("session_id", session)
          .put("original", new JSONObject().put("record_id", id)
              .put("revision", saved.getLong("revision")))
          .put("name", name)
          .put("data", android.util.Base64.encodeToString(pdf, android.util.Base64.NO_WRAP));
      JSONObject result = client.request("/v1/personal-information/sync/attachment/pdf", payload,
          write -> {
            synchronized (ConversationPolicy.SEND_LOCK) {
              checkInterrupted();
              if (!enabled(context) || !session.equals(backend.session())
                  || !policy.allowsAiSource(source) || store.excluded(room))
                throw new IllegalStateException("资料权限已变化，停止上传。");
              write.run();
            }
          });
      return result.getInt("pages");
    } finally {
      LOCK.unlock();
    }
  }

  static void push(
      RuntimeBackendClient client,
      BackendSettings backend,
      KnowledgeStore store,
      JSONArray mutations,
      JSONArray policies)
      throws Exception {
    if (policies.length() > 0 || mutations.length() == 0)
      pushGroup(client, backend, store, new JSONArray(), policies, 0);
    pushMutations(client, backend, store, mutations, 20);
  }

  private static int pushMutations(RuntimeBackendClient client, BackendSettings backend,
      KnowledgeStore store, JSONArray mutations, int budget) throws Exception {
    java.util.LinkedHashMap<Integer, JSONArray> groups = new java.util.LinkedHashMap<>();
    for (int i = 0; i < mutations.length(); i++) {
      JSONObject mutation = mutations.getJSONObject(i);
      String room = mutation.getJSONObject("record").getString("room_id");
      int epoch = Integer.parseInt(store.meta("processing_epoch:" + room, "0"));
      groups.computeIfAbsent(epoch, ignored -> new JSONArray()).put(mutation);
    }
    for (java.util.Map.Entry<Integer, JSONArray> group : groups.entrySet()) {
      if (budget == 0) break;
      budget = pushRecords(client, backend, store, group.getValue(), group.getKey(), budget);
    }
    return budget;
  }

  // Count only additional requests during recovery. Unvisited operations stay in the outbox.
  private static int pushRecords(RuntimeBackendClient client, BackendSettings backend,
      KnowledgeStore store, JSONArray records, int epoch, int budget) throws Exception {
    try {
      pushGroup(client, backend, store, records, new JSONArray(), epoch);
      return budget;
    } catch (RuntimeBackendClient.StateConflict conflict) {
      if (!"operation_id_reused".equals(conflict.reason)) throw conflict;
      // A rejected push is atomic. Isolate a stale receipt without re-keying any operation.
      for (int i = 0; i < records.length(); i++) {
        JSONObject op = records.getJSONObject(i);
        if (!"upsert".equals(op.getString("action"))
            || !"source".equals(op.getJSONObject("record").getString("kind"))) throw conflict;
      }
      if (budget == 0) return 0;
      if (records.length() == 1) {
        JSONObject op = records.getJSONObject(0);
        String id = op.getJSONObject("record").getString("record_id");
        JSONObject current = client.request("/v1/knowledge/records/" + android.net.Uri.encode(id)
            + "?session_id=" + backend.session(), null);
        synchronized (ConversationPolicy.SEND_LOCK) {
          checkInterrupted();
          if (!store.reconcileSource(op, current)) throw conflict;
        }
        return budget - 1;
      }
      int middle = records.length() / 2;
      JSONArray left = new JSONArray(), right = new JSONArray();
      for (int i = 0; i < records.length(); i++)
        (i < middle ? left : right).put(records.getJSONObject(i));
      budget = pushRecords(client, backend, store, left, epoch, budget - 1);
      return budget == 0 ? 0 : pushRecords(client, backend, store, right, epoch, budget - 1);
    }
  }

  private static void pushGroup(RuntimeBackendClient client, BackendSettings backend,
      KnowledgeStore store, JSONArray mutations, JSONArray policies, int processingEpoch)
      throws Exception {
    JSONObject body =
        new JSONObject()
            .put("session_id", backend.session())
            .put("device_id", store.device())
            .put("policy_epoch", store.epoch())
            .put("mutations", mutations)
            .put("policies", policies);
    if(processingEpoch>0) body.put("device_label",android.os.Build.MANUFACTURER+" "+android.os.Build.MODEL).put("schema_version","1.1").put("processing_epoch",processingEpoch).put("ingestion_mode","historical");
    JSONObject response =
        client.request(
            "/v1/personal-information/sync/push",
            body,
            write -> {
              synchronized (ConversationPolicy.SEND_LOCK) {
                checkInterrupted();
                if (!enabled(store.memory.applicationContext()) || !backend.session().equals(body.getString("session_id")))
                  throw new IllegalStateException("同步设置或连接已变化，停止上传");
                if (policies.length() > 0) {
                  if (!KnowledgeWire.canonical(policies).equals(KnowledgeWire.canonical(store.policies())))
                    throw new IllegalStateException("排除范围发生变化，等待重新同步");
                  write.run();
                  return;
                }
                if (store.policies().length() > 0 && (mutations.length() == 0
                    || !"withdraw".equals(mutations.getJSONObject(0).getString("action"))))
                  throw new IllegalStateException("排除范围发生变化，等待重新同步");
                for (int i = 0; i < mutations.length(); i++) {
                  JSONObject mutation = mutations.getJSONObject(i);
                  JSONObject record = mutation.getJSONObject("record");
                  JSONObject queued = store.pending(record.getString("record_id"));
                  if (queued == null || !queued.getString("operation").equals(mutation.getString("operation_id"))
                      || ("upsert".equals(mutation.getString("action")) && !store.mayUpload(record)))
                    throw new IllegalStateException("来源或允许范围已变化，停止资料上传");
                }
                write.run();
              }
            });
    boolean blocked = false;
    store.db.beginTransactionNonExclusive();
    try {
      JSONArray receipts = response.getJSONArray("receipts");
      java.util.Set<String> expected = new java.util.HashSet<>();
      for (JSONArray sent : new JSONArray[] {policies, mutations})
        for (int i = 0; i < sent.length(); i++)
          expected.add(sent.getJSONObject(i).getString("operation_id"));
      for (int i = 0; i < receipts.length(); i++) {
        JSONObject receipt = receipts.getJSONObject(i);
        if (!expected.remove(receipt.getString("operation_id")))
          throw new IllegalStateException("同步回执不匹配，已保留待同步操作");
        String status = receipt.getString("status");
        blocked |= !status.equals("accepted") && !status.equals("conflict");
        store.receiveReceipt(receipt);
      }
      if (!expected.isEmpty()) throw new IllegalStateException("同步回执不完整，已保留待同步操作");
      store.meta("epoch", response.getLong("policy_epoch"));
      for (int i = 0; i < receipts.length(); i++)
        if ("accepted".equals(receipts.getJSONObject(i).getString("status"))) {
          store.meta("last_confirmation", System.currentTimeMillis());
          break;
        }
      // server_cursor is NOT a pull checkpoint: other devices may have written meanwhile.
      store.db.setTransactionSuccessful();
    } finally {
      store.db.endTransaction();
    }
    // Keep rejected operations and valid sibling receipts, without a tight replay loop.
    if (blocked) throw new IllegalStateException("部分操作未获接收，已保留本地资料和进度");
  }
}

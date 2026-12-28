package com.mubai.infoinbox;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import org.json.JSONArray;
import org.json.JSONObject;

/** Calls Ningning Runtime APIs; no provider endpoint, model or provider key is sent. */
public final class RuntimeBackendClient {
  static final class AnalysisFailure extends IllegalStateException {
    final String code;
    final long retryAfterMs;
    AnalysisFailure(String code) {
      this(code, 0);
    }
    AnalysisFailure(String code, long retryAfterMs) {
      super(AnalysisEngine.failureMessage(code));
      this.code = code;
      this.retryAfterMs = retryAfterMs;
    }
  }

  static AnalysisFailure unavailable(String detail, int retrySeconds) {
    switch (detail) {
      case "information_analysis_busy": throw new AnalysisBusy();
      case "information_processing_moved": return new AnalysisFailure("processing_moved");
      case "information_model_not_ready": return new AnalysisFailure("model_not_ready");
      case "information_model_unavailable": return new AnalysisFailure("model_unavailable");
      case "information_model_rate_limited":
        return new AnalysisFailure("model_rate_limited", Math.max(0, Math.min(3600, retrySeconds)) * 1000L);
      case "information_time_unavailable": return new AnalysisFailure("analysis_request_invalid");
      default: return new AnalysisFailure("backend_unavailable");
    }
  }
  static final class ProcessingSourcesUnavailable extends IllegalStateException {}
  static final class StateConflict extends IllegalStateException {
    final String reason;

    StateConflict(String detail) {
      super("资料或版本已变化，需要重新核对");
      // Retain protocol codes only. Never persist arbitrary server responses or message text.
      switch (detail) {
        case "operation_id_reused":
        case "policy_changed_pull_required":
        case "processing_epoch_changed":
        case "source_revision_changed":
        case "runtime_provenance_is_server_owned":
        case "formal_memory_use_memory_controls":
        case "invalid_ack_cursor":
        case "invalid_applied_revision":
          reason = detail;
          break;
        default:
          reason = "unknown_conflict";
      }
    }
  }
  static final class AnalysisBusy extends IllegalStateException {
    AnalysisBusy() {
      super("其他会话正在整理，稍后继续");
    }
  }

  private final BackendSettings settings;
  private final String boundBase,boundCredential;

  RuntimeBackendClient(BackendSettings settings) throws Exception {
    this.settings = settings;
    boundBase=settings.base();boundCredential=settings.credential();
  }

  JSONObject request(String path, JSONObject body) throws Exception {
    return request(path, body, AnalysisSendGate.DIRECT);
  }

  JSONObject request(String path, JSONObject body, AnalysisSendGate gate) throws Exception {
    KnowledgeSync.checkInterrupted();
    if(!boundBase.equals(settings.base())||!boundCredential.equals(settings.credential()))throw new IllegalStateException("连接已变化，请重新同步");
    HttpURLConnection connection =
        (HttpURLConnection)
            new URL(BackendSettings.normalize(boundBase) + path).openConnection();
    connection.setConnectTimeout(15000);
    connection.setReadTimeout(path.equals("/v1/personal-information/analyze") ? 180000 : 90000);
    connection.setInstanceFollowRedirects(false);
    connection.setRequestProperty("Authorization", "Bearer " + boundCredential);
    connection.setRequestProperty("Accept", "application/json");
    long deadline =
        System.nanoTime()
            + (path.equals("/v1/personal-information/analyze")
                ? 210_000_000_000L
                : 120_000_000_000L);
    try {
      if (body != null) {
        connection.setRequestMethod("POST");
        connection.setDoOutput(true);
        connection.setRequestProperty("Content-Type", "application/json; charset=utf-8");
        gate.send(
            () -> {
              try (java.io.OutputStream out = connection.getOutputStream()) {
                out.write(body.toString().getBytes(StandardCharsets.UTF_8));
              }
            });
      }
      int code = connection.getResponseCode();
      if (code == 409) throw new StateConflict(errorDetail(connection));
      if (path.equals("/v1/personal-information/sync/attachment/pdf")) {
        if (code == 413) throw new IllegalStateException("PDF 超过 4 MiB。");
        if (code == 422) throw new IllegalStateException("无法导入，请检查 PDF 格式、文字层和页数限制。");
      }
      if (code == 404) throw new IllegalStateException("宁宁的信息接入功能尚未就绪，资料继续保存在本机");
      if (code == 403 && path.equals("/v1/personal-information/processing") && body != null
          && "processing_sources_not_available".equals(errorDetail(connection)))
        throw new ProcessingSourcesUnavailable();
      if (code == 401 || code == 403) throw new IllegalStateException("宁宁后端拒绝连接，请检查连接凭据");
      if (path.equals("/v1/personal-information/analyze")) {
        if (code == 422) throw new AnalysisFailure("analysis_request_invalid");
        if (code == 503)
          throw unavailable(errorDetail(connection), connection.getHeaderFieldInt("Retry-After", 0));
        if (code == 502 && "information_model_output_invalid".equals(errorDetail(connection)))
          throw new AnalysisFailure("model_output_invalid");
        if (code == 429 || code >= 500) throw new AnalysisFailure("backend_unavailable");
      }
      if (code == 503) throw new IllegalStateException("宁宁的整理服务暂不可用，请稍后重试");
      if (code < 200 || code >= 300)
        throw new IllegalStateException("宁宁后端返回 HTTP " + code + "，资料和进度已保留");
      try (InputStream in = connection.getInputStream();
          ByteArrayOutputStream data = new ByteArrayOutputStream()) {
        byte[] buffer = new byte[8192];
        int n;
        while ((n = in.read(buffer)) != -1) {
          if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
          if (System.nanoTime() > deadline || data.size() + n > 1_000_000)
            throw new IllegalStateException("宁宁后端响应超时或过大");
          data.write(buffer, 0, n);
        }
        if(!boundBase.equals(settings.base())||!boundCredential.equals(settings.credential()))throw new IllegalStateException("连接已变化，旧响应已忽略");
        return new JSONObject(data.toString("UTF-8"));
      }
    } finally {
      connection.disconnect();
    }
  }

  private static String errorDetail(HttpURLConnection connection) throws java.io.IOException {
    try (InputStream error = connection.getErrorStream()) {
      if (error == null) return "";
      byte[] bytes = new byte[1024];
      int n = 0, read;
      while (n < bytes.length && (read = error.read(bytes, n, bytes.length - n)) > 0)
        n += read;
      if (n > 0 && n < bytes.length)
        return new JSONObject(new String(bytes, 0, n, StandardCharsets.UTF_8)).optString("detail");
    } catch (org.json.JSONException malformed) {
      // Non-protocol errors keep the generic failure path.
    }
    return "";
  }

  private static java.util.Set<String> referenceSet(JSONArray refs) throws Exception {
    java.util.Set<String> result = new java.util.HashSet<>();
    for (int i = 0; i < refs.length(); i++) result.add(refs.getString(i));
    return result;
  }

  public String connect() throws Exception {
    JSONObject status = request("/v1/personal-information/status", null);
    if (!status.optString("schema_version").equals("1.1")
        || !status.optString("model_owner").equals("chatwaifu_runtime")
        || status.optBoolean("provider_api_key_required_on_client", true))
      throw new IllegalStateException("宁宁后端的信息协议不兼容");
    String connected = !Boolean.FALSE.equals(status.opt("local_only"))
        ? "已连接宁宁，仅本地同步和检索，AI 整理已暂停"
        : !status.optBoolean("model_ready")
        ? "已连接宁宁，知识同步可用。请在后端检查整理模型"
        : status.optLong("model_retry_after_seconds") > 0
            ? "已连接宁宁，知识同步可用。整理模型限流中"
            : "已连接宁宁，使用后端现有整理模型";
    if (!settings.session().isEmpty()) {
      request("/v1/sessions/" + settings.session(), null);
      settings.connected(settings.session());
      settings.rememberMode(settings.session(), status);
      return connected;
    }
    JSONArray characters = request("/v1/characters", null).getJSONArray("items");
    if (characters.length() == 0) throw new IllegalStateException("宁宁后端尚未配置角色");
    String character = characters.getJSONObject(0).getString("character_id");
    for (int i = 0; i < characters.length(); i++)
      if (characters.getJSONObject(i).getString("character_id").equals("default"))
        character = "default";
    JSONObject session =
        request(
            "/v1/sessions",
            new JSONObject().put("character_id", character).put("participant_id", "local"));
    settings.connected(session.getString("session_id"));
    settings.rememberMode(session.getString("session_id"), status);
    return connected;
  }

  public JSONObject analyze(
      String requestId, JSONArray sources, JSONArray known, JSONArray context, String timezone)
      throws Exception {
    return analyze(requestId, sources, known, context, timezone, AnalysisSendGate.DIRECT);
  }

  public JSONObject analyze(
      String requestId,
      JSONArray sources,
      JSONArray known,
      JSONArray context,
      String timezone,
      AnalysisSendGate gate)
      throws Exception {
    if (!settings.ready()) throw new IllegalStateException("请先连接宁宁后端");
    String session = settings.session();
    JSONObject status = request("/v1/personal-information/status", null);
    if (settings.rememberMode(session, status) || !Boolean.TRUE.equals(status.opt("model_ready")))
      throw new AnalysisFailure("model_not_ready");
    long epoch = settings.modeEpoch();
    AnalysisPayload payload = AnalysisPayload.prepare(sources, known, context, timezone);
    JSONObject body =
        new JSONObject(payload.input.toString())
            .put("schema_version", "1.2")
            .put("session_id", settings.session())
            .put("request_id", requestId);
    JSONObject result = request("/v1/personal-information/analyze", body, write -> gate.send(() -> {
      if (!session.equals(settings.session()) || epoch != settings.modeEpoch())
        throw new InterruptedException();
      write.run();
    }));
    if (!session.equals(settings.session()) || epoch != settings.modeEpoch())
      throw new InterruptedException();
    if (!requestId.equals(result.optString("request_id"))
        || !result.optString("model_owner").equals("chatwaifu_runtime")
        || !result.optBoolean("requires_confirmation"))
      throw new IllegalStateException("宁宁返回的批次不匹配");
    JSONArray refs = result.getJSONArray("processed_refs");
    java.util.Set<String> received = new java.util.HashSet<>();
    for (int i = 0; i < refs.length(); i++) received.add(refs.getString(i));
    if (received.size() != refs.length() || !received.equals(referenceSet(payload.references())))
      throw new IllegalStateException("宁宁返回的处理进度不匹配");
    return payload.validate(result.getJSONArray("items"));
  }
}

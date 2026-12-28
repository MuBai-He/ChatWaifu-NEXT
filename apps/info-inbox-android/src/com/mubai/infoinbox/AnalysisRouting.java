package com.mubai.infoinbox;

import android.content.Context;
import org.json.JSONArray;
import org.json.JSONObject;

public final class AnalysisRouting {
  private AnalysisRouting() {}

  public static boolean ready(Context context) {
    return new BackendSettings(context).ready();
  }

  static boolean localOnly(Context context) {
    String session = new BackendSettings(context).session();
    return !session.isEmpty() && session.equals(context
        .getSharedPreferences("knowledge", Context.MODE_PRIVATE).getString("local_only_session", ""));
  }

  public static JSONObject analyze(
      Context context, String requestId, JSONArray sources, JSONArray known, JSONArray prior)
      throws Exception {
    return analyze(context, requestId, sources, known, prior, AnalysisSendGate.DIRECT);
  }

  public static JSONObject analyze(
      Context context,
      String requestId,
      JSONArray sources,
      JSONArray known,
      JSONArray prior,
      AnalysisSendGate gate)
      throws Exception {
    String timezone = new ApiSettings(context).timezone();
    return new BackendSettings(context)
        .client()
        .analyze(requestId, sources, known, prior, timezone, gate);
  }
}

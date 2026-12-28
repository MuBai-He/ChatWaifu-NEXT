package com.mubai.infoinbox;

import android.content.Context;
import android.content.SharedPreferences;
import org.json.JSONObject;

/** An explicit, read-only audit. Never put a full archive join on the periodic sync path. */
final class KnowledgeProgress {
  private KnowledgeProgress() {}

  private static String time(JSONObject status, String key) {
    long at = status.optLong(key);
    return at > 0 ? new java.text.SimpleDateFormat("MM-dd HH:mm", java.util.Locale.CHINA)
        .format(new java.util.Date(at)) : "暂无记录";
  }

  static String summary(Context context, JSONObject status) {
    SharedPreferences prefs = context.getSharedPreferences("knowledge", Context.MODE_PRIVATE);
    long age = Math.max(0, status.optLong("checked") - status.optLong("oldest")) / 60000;
    int waiting = status.optInt("waiting"), withdrawn = status.optInt("withdrawals");
    StringBuilder text = new StringBuilder("核对时间 ").append(time(status, "checked"))
        .append("\n允许文字 ").append(status.optInt("allowed")).append(" 条 · 已确认 ")
        .append(status.optInt("confirmed")).append(" 条 · 待选 ").append(waiting).append(" 条");
    if (waiting > 0) text.append("\n最早待选 ").append(time(status, "oldest")).append("（")
        .append(age >= 1440 ? age / 1440 + " 天前" : age >= 60 ? age / 60 + " 小时前" : age + " 分钟前")
        .append("）");
    text.append("\n待发操作 ").append(status.optInt("queued") + status.optInt("policies"))
        .append(" · 待确认回执 ").append(status.optInt("acknowledgements"))
        .append(" · 冲突 ").append(status.optInt("conflicts"))
        .append("\n最近采集 ").append(time(status, "collected")).append(" · 选择 ")
        .append(time(status, "selected")).append("\n最近服务端确认 ").append(time(status, "received"));
    if (withdrawn > 0) text.append("\n已在手机屏蔽，待同步撤回 ").append(withdrawn)
        .append(" 项").append(status.optBoolean("supported") ? "" : "，等待服务端支持");
    if (!KnowledgeSync.enabled(context)) text.append("\n知识库同步已关闭");
    else if (!new BackendSettings(context).ready()) text.append("\n等待连接宁宁后端");
    else if (context.getSystemService(android.net.ConnectivityManager.class).getActiveNetwork() == null)
      text.append("\n等待网络恢复");
    else if (prefs.contains("error")) text.append("\n同步未完成，已保留进度，请重试");
    else if (waiting > 0) {
      long selected = status.optLong("selected");
      if (status.optLong("checked") - selected > 30 * 60_000L)
        text.append("\n近期未完成选择，后台任务可能受系统限制，可点立即同步");
      if (!prefs.getBoolean("history", true) && !HistoryImport.requested(context))
        text.append("\n历史补齐已关闭");
      else if (!KnowledgeSync.wifi(context)) text.append("\n旧文字等待 Wi-Fi");
    }
    if (AnalysisRouting.localOnly(context)) text.append("\nAI 整理已暂停，原有进度保留");
    return text.append("\n非文字记录 · 语音 ").append(status.optInt("voice")).append(" · 图片 ")
        .append(status.optInt("images")).append(" · 视频 ").append(status.optInt("video"))
        .append(" · 混合消息 ").append(status.optInt("mixed")).append("（未读取附件）").toString();
  }
}

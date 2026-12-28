package com.mubai.infoinbox;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;

public final class KnowledgeJob extends JobService {
  // Both job IDs share one worker. A new edit during a cycle needs at most one follow-up.
  private static final Object GUARD = new Object();
  private static Thread active;
  private static boolean pendingEdit;
  private Thread owner;
  private int ownerId;

  public static void schedule(Context context) {
    JobScheduler jobs = context.getSystemService(JobScheduler.class);
    if (!KnowledgeSync.enabled(context)) {
      jobs.cancel(8810);
      jobs.cancel(8811);
      return;
    }
    if (jobs.getPendingJob(8810) == null)
      jobs.schedule(
          new JobInfo.Builder(8810, new ComponentName(context, KnowledgeJob.class))
              .setPeriodic(15 * 60 * 1000L)
              .setPersisted(true)
              .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
              .build());
  }

  public static void enqueue(Context context) {
    schedule(context);
    if (!KnowledgeSync.enabled(context)) return;
    JobScheduler jobs = context.getSystemService(JobScheduler.class);
    synchronized (GUARD) {
      if (active != null) {
        pendingEdit = true;
        return;
      }
      if (jobs.getPendingJob(8811) == null) scheduleOnce(context, 30000L);
    }
  }

  enum Scheduling { DISABLED, QUEUED, FAILED }

  static Scheduling enqueueNow(Context context) {
    schedule(context);
    if (!KnowledgeSync.enabled(context)) return Scheduling.DISABLED;
    synchronized (GUARD) {
      if (active != null) {
        pendingEdit = true;
        return Scheduling.QUEUED;
      }
      return scheduleOnce(context, 0L) ? Scheduling.QUEUED : Scheduling.FAILED;
    }
  }

  private static boolean scheduleOnce(Context context, long delay) {
    JobInfo.Builder job = new JobInfo.Builder(8811, new ComponentName(context, KnowledgeJob.class))
        .setMinimumLatency(delay)
        .setPersisted(true)
        .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY);
    // A ready one-shot can otherwise sit in the scheduler's batching window for minutes.
    // Recheck the network at dispatch since a deadline can lift scheduler constraints.
    if (delay > 0 && AnalysisRouting.localOnly(context) && KnowledgeSync.CatchUp.available(context))
      job.setOverrideDeadline(delay + 30000L);
    return context.getSystemService(JobScheduler.class).schedule(job.build()) == JobScheduler.RESULT_SUCCESS;
  }

  @Override
  public boolean onStartJob(JobParameters params) {
    synchronized (GUARD) {
      if (params.isOverrideDeadlineExpired()
          && getSystemService(android.net.ConnectivityManager.class).getActiveNetwork() == null) {
        scheduleOnce(this, 30000L);
        return false;
      }
      if (active != null) {
        pendingEdit = true;
        android.util.Log.i("InboxKnowledge", "job_merged id=" + params.getJobId());
        return false;
      }
      ownerId = params.getJobId();
      owner = active = new Thread(() -> execute(params), "knowledge-sync");
      owner.start();
      return true;
    }
  }

  private void execute(JobParameters params) {
    boolean retry = false;
    boolean follow = false;
    android.util.Log.i("InboxKnowledge", "job_started id=" + params.getJobId());
    try {
      boolean full = !AnalysisRouting.localOnly(this) && HistoryImport.requested(this) && KnowledgeSync.wifi(this);
      KnowledgeSync.CatchUp catchUp = new KnowledgeSync.CatchUp();
      long until = android.os.SystemClock.elapsedRealtime() + 240000L;
      boolean more;
      do {
        more = KnowledgeSync.runCycle(this, full, catchUp);
        KnowledgeSync.checkInterrupted();
      } while (!full && more && catchUp.advanced && KnowledgeSync.CatchUp.available(this)
          && android.os.SystemClock.elapsedRealtime() < until);
      KnowledgeSync.checkInterrupted();
      if (full && !more) HistoryImport.maybeComplete(this);
      follow = more && (full
          ? HistoryImport.requested(this) && KnowledgeSync.wifi(this)
          : catchUp.advanced && KnowledgeSync.CatchUp.available(this) || catchUp.liveBacklog);
    } catch (InterruptedException stopped) {
      Thread.currentThread().interrupt();
      retry = true;
    } catch (Exception error) {
      retry = true;
      android.util.Log.w("InboxKnowledge", "job_failed id=" + params.getJobId()
          + " type=" + error.getClass().getSimpleName());
      StringBuilder site = new StringBuilder(error.getClass().getSimpleName());
      if (error instanceof RuntimeBackendClient.StateConflict)
        site.append(" ").append(((RuntimeBackendClient.StateConflict) error).reason);
      for (StackTraceElement frame : error.getStackTrace()) {
        if (frame.getClassName().startsWith("com.mubai.infoinbox."))
          site.append(" ").append(frame.getMethodName()).append("@").append(frame.getLineNumber());
        if (site.length() > 120) break;
      }
      // Network I/O may consume the interrupt flag before throwing InterruptedIOException.
      synchronized (GUARD) {
        if (owner == Thread.currentThread())
          getSharedPreferences("knowledge", MODE_PRIVATE).edit()
            .putString("job_failure_site", site.toString())
            .putString("error", "同步暂未完成，本地修改和进度已保留").apply();
      }
    } finally {
      synchronized (GUARD) {
        active = null;
        boolean again = pendingEdit || follow;
        pendingEdit = false;
        if (owner == Thread.currentThread()) {
          owner = null;
          jobFinished(params, retry);
          // The finished one-shot may still be visible to getPendingJob until its callback runs.
          if (!retry && again && KnowledgeSync.enabled(this)) scheduleOnce(this, 30000L);
        }
      }
      android.util.Log.i("InboxKnowledge", "job_finished id=" + params.getJobId()
          + " retry=" + retry + " follow=" + follow);
    }
  }

  @Override
  public boolean onStopJob(JobParameters params) {
    synchronized (GUARD) {
      if (owner != null && ownerId == params.getJobId()) {
        owner.interrupt();
        owner = null;
      }
    }
    return true;
  }
}

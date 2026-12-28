package com.mubai.infoinbox;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;

/** Collection intake stays local; only explicitly enabled analysis uses the configured API. */
public final class AnalysisJob extends JobService {
  private static final int PERIODIC = 8801, ANALYZE = 8802, INTAKE = 8803;
  // Lifecycle callbacks and completion run on the main looper. Only the two workers do I/O.
  private Thread intakeWorker, analysisWorker;
  private int intakeId;
  private boolean analysisRequested;
  private final android.os.Handler main = new android.os.Handler(android.os.Looper.getMainLooper());

  public static void schedule(Context context, boolean enabled) {
    JobScheduler jobs = context.getSystemService(JobScheduler.class);
    if (jobs.getPendingJob(PERIODIC) == null)
      jobs.schedule(
          new JobInfo.Builder(PERIODIC, new ComponentName(context, AnalysisJob.class))
              .setPeriodic(15 * 60 * 1000L)
              .setPersisted(true)
              .build());
    if (!enabled && !HistoryImport.requested(context)) jobs.cancel(ANALYZE);
  }

  public static void enqueueIntake(Context context, long delay) {
    enqueueJob(context, INTAKE, delay, false);
  }

  public static void retryNow(Context context) {
    AnalysisEngine.resetBackoff(context);
    enqueue(context, 1000L, true);
  }

  private static void enqueue(Context context, long delay, boolean replace) {
    if (AnalysisRouting.localOnly(context)) return;
    if (RuntimeProcessing.owns(context)) {
      KnowledgeJob.enqueueNow(context);
      return;
    }
    if ((!new ApiSettings(context).automatic() && !HistoryImport.requested(context))
        || !AnalysisRouting.ready(context)) return;
    enqueueJob(context, ANALYZE, Math.max(delay, AnalysisEngine.retryDelay(context,
        System.currentTimeMillis())), replace);
  }

  private static synchronized void enqueueJob(Context context, int id, long delay, boolean replace) {
    JobScheduler jobs = context.getSystemService(JobScheduler.class);
    if (!replace && jobs.getPendingJob(id) != null) return;
    JobInfo.Builder job = new JobInfo.Builder(id, new ComponentName(context, AnalysisJob.class))
        .setMinimumLatency(delay).setPersisted(true);
    if (id == ANALYZE) job.setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY);
    jobs.schedule(job.build());
  }

  @Override
  public boolean onStartJob(JobParameters params) {
    int id = params.getJobId();
    if (id == ANALYZE) {
      if (AnalysisRouting.localOnly(this)) return false;
      if (analysisWorker != null) return false;
      analysisWorker = new Thread(() -> analyze(params), "inbox-job-" + id);
      analysisWorker.start();
    } else {
      if (intakeWorker != null) return false;
      intakeId = id;
      intakeWorker = new Thread(() -> intake(params), "inbox-job-" + id);
      intakeWorker.start();
    }
    return true;
  }

  private void intake(JobParameters params) {
    Thread owner = Thread.currentThread();
    long dirty = getSharedPreferences("collector-events", MODE_PRIVATE).getLong("dirty_at", 0);
    try {
      boolean full = HistoryImport.requested(this) && KnowledgeSync.wifi(this);
      int count = AnalysisEngine.intake(this, full);
      boolean more = count >= (full ? 100 : 20);
      if (full && !more) HistoryImport.maybeComplete(this);
      // Intake may be the first job the system releases after freezing the app.
      if (dirty > getSharedPreferences("knowledge", MODE_PRIVATE).getLong("history_checked", 0))
        KnowledgeJob.enqueue(this);
      main.post(() -> {
        if (intakeWorker != owner) return;
        intakeWorker = null;
        jobFinished(params, false);
        boolean changed = getSharedPreferences("collector-events", MODE_PRIVATE)
            .getLong("dirty_at", 0) != dirty;
        if (more || changed)
          enqueueJob(this, INTAKE, changed ? 30000L : 60000L, params.getJobId() == INTAKE);
        if (!RuntimeProcessing.owns(this)) {
          if (analysisWorker == null) enqueue(this, 1000L, false);
          else analysisRequested |= count > 0;
        }
      });
    } catch (Exception failure) {
      main.post(() -> {
        if (intakeWorker != owner) return;
        intakeWorker = null;
        jobFinished(params, true);
      });
    }
  }

  private void analyze(JobParameters params) {
    Thread owner = Thread.currentThread();
    long delay = AnalysisEngine.retryDelay(this, System.currentTimeMillis());
    try {
      boolean full = HistoryImport.requested(this) && KnowledgeSync.wifi(this);
      if (delay == 0 && (new ApiSettings(this).automatic() || full)) {
        int processed = AnalysisEngine.runWave(this, full);
        if (full) HistoryImport.maybeComplete(this);
        delay = AnalysisEngine.retryDelay(this, System.currentTimeMillis());
        // No eligible batch (leased, excluded, or deferred) must not cause a one-second spin.
        if (processed > 0 && delay == 0) delay = 1000L;
      }
    } catch (Exception failure) {
      delay = Math.max(60000L, AnalysisEngine.retryDelay(this, System.currentTimeMillis()));
    }
    long next = delay;
    main.post(() -> {
      if (analysisWorker != owner) return;
      analysisWorker = null;
      jobFinished(params, false);
      boolean again = analysisRequested || next > 0;
      analysisRequested = false;
      if (again && !AnalysisRouting.localOnly(this) && !RuntimeProcessing.owns(this) && AnalysisRouting.ready(this)
          && (new ApiSettings(this).automatic() || HistoryImport.requested(this)))
        enqueueJob(this, ANALYZE, Math.max(1000L, next), true);
    });
  }

  @Override
  public boolean onStopJob(JobParameters params) {
    if (params.getJobId() == ANALYZE) {
      if (analysisWorker != null) analysisWorker.interrupt();
      analysisWorker = null;
      analysisRequested = false;
    } else if (params.getJobId() == intakeId) {
      if (intakeWorker != null) intakeWorker.interrupt();
      intakeWorker = null;
    }
    return true;
  }
}

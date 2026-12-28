import { useCallback, useEffect, useRef, useState } from "react";
import { z } from "zod";
import { bootstrapRuntimeSession } from "../chat/chatSessionBootstrap";
import { readConversationScope } from "../chat/conversationScope";
import { SourceReference } from "./SourceReference";
import { KnowledgeDetail } from "./KnowledgeDetail";
import { KnowledgeCanvas } from "./KnowledgeCanvas";
import { RelationEditor } from "./RelationEditor";
import {
  answerSchema,
  citationSchema,
  conflictsSchema,
  graphSchema,
  kindLabels,
  predicateLabels,
  KnowledgeClient,
  KnowledgeConflictError,
  nodeSchema,
  recordSchema,
  stamp,
  statusSchema,
  type Citation,
  type KnowledgeAnswer,
  type KnowledgeEdge,
  type KnowledgeGraph,
  type KnowledgeNode,
  type KnowledgeRecord,
} from "./knowledgeClient";
import "./knowledge.css";

const emptyGraph: KnowledgeGraph = {
  nodes: [],
  edges: [],
  revision: 0,
  policy_epoch: 0,
  truncated: false,
};
const ok = z.object({}).passthrough();
const recordsPage = z.object({
  items: z.array(recordSchema),
  next_cursor: z.string().nullable().optional(),
  policy_epoch: z.number().optional(),
});
const recordKinds = ["memory", "reference", "todo", "event"];
const authors = {
  owner: "来自本人发言",
  others: "来自他人发言",
  mixed: "包含本人和他人的发言",
  unknown: "发言者待核对",
};

function SourceDetails({
  summary,
}: {
  summary: NonNullable<KnowledgeRecord["source_summary"]>;
}) {
  return (
    <div className="km-notice">
      <strong>
        {authors[summary.authors]} · {summary.count} 条出处
      </strong>
      {summary.cross_room && " · 跨会话"}
      {summary.earliest !== null && (
        <div>
          {stamp(summary.earliest)}
          {summary.latest !== null &&
            summary.latest !== summary.earliest &&
            ` 至 ${stamp(summary.latest)}`}
        </div>
      )}
      {summary.needs_review && (
        <div>请核对原话中的人物和时间，再判断是否适用于本人。</div>
      )}
      {summary.restricted && <div>资料或出处受限，仅供本地核对。</div>}
    </div>
  );
}
const stateLabels: Record<string, string> = {
  active: "有效",
  open: "待办",
  waiting: "等待",
  blocked: "受阻",
  completed: "已完成",
  cancelled: "已取消",
};

const localTime = (ms: number | null) =>
  ms === null
    ? ""
    : new Date(ms - new Date(ms).getTimezoneOffset() * 60000)
        .toISOString()
        .slice(0, 16);
const timestamp = (text: string) => (text ? new Date(text).getTime() : null);
type Conflict = z.infer<typeof conflictsSchema>["items"][number];

export function KnowledgePage({
  active = true,
  workspace = false,
  requestedTab,
  workspaceSessionId,
}: {
  active?: boolean;
  workspace?: boolean;
  requestedTab?: string | null;
  workspaceSessionId?: string | null;
} = {}) {
  const embedded =
    !workspace && new URLSearchParams(location.search).get("embedded") === "1";
  const [client, setClient] = useState<KnowledgeClient | null>(null);
  const [graph, setGraph] = useState(emptyGraph);
  const [status, setStatus] = useState<z.infer<typeof statusSchema> | null>(
    null,
  );
  const [records, setRecords] = useState<KnowledgeRecord[]>([]);
  const [conflicts, setConflicts] = useState<Conflict[]>([]);
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState("");
  const [at, setAt] = useState("");
  const [center, setCenter] = useState("");
  const [tab, setTab] = useState(() => {
    const requested = new URLSearchParams(location.search).get("tab");
    return requested &&
      ["map", "records", "ask", "conflicts"].includes(requested)
      ? requested
      : "records";
  });
  const [lastTarget, setLastTarget] = useState(requestedTab);
  if (lastTarget !== requestedTab) {
    setLastTarget(requestedTab);
    if (
      requestedTab &&
      ["map", "records", "ask", "conflicts"].includes(requestedTab)
    )
      setTab(requestedTab);
  }
  const [recordKind, setRecordKind] = useState("");
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [hasUpdates, setHasUpdates] = useState(false);
  const [record, setRecord] = useState<KnowledgeRecord | null>(null);
  const [discardPrompt, setDiscardPrompt] = useState(false);
  const discardPromptRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!discardPrompt) return;
    discardPromptRef.current?.scrollIntoView({ block: "nearest" });
    discardPromptRef.current?.querySelector("button")?.focus();
  }, [discardPrompt]);
  const originalDraft = useRef("");
  const activeOperation = useRef(false);
  const recordsRef = useRef(records);
  useEffect(() => {
    recordsRef.current = records;
  }, [records]);
  const [node, setNode] = useState<KnowledgeNode | null>(null);
  const [edge, setEdge] = useState<KnowledgeEdge | null>(null);
  const [refs, setRefs] = useState<Citation[]>([]);
  const [source, setSource] = useState<KnowledgeRecord | null>(null);
  const [draft, setDraft] = useState<KnowledgeRecord | null>(null);
  const [rename, setRename] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [lastMerge, setLastMerge] = useState<string | null>(null);
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState<KnowledgeAnswer | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const refreshSeq = useRef(0);
  const policyEpoch = useRef<number | null>(null);
  const selectSeq = useRef(0);
  const editOperation = useRef(crypto.randomUUID());
  const device = useRef<string>("");

  useEffect(() => {
    const controller = new AbortController();
    const initialize = async () => {
      if (workspace && !workspaceSessionId) return;
      device.current =
        localStorage.getItem("cw2.knowledge.device") || crypto.randomUUID();
      localStorage.setItem("cw2.knowledge.device", device.current);
      let session = new URLSearchParams(location.search).get("session_id");
      if (embedded) session = z.string().uuid().parse(session);
      else {
        const scope = await readConversationScope();
        if (scope.participant_id !== "local" || scope.scene_id !== null)
          throw new Error(
            "知识地图仅用于本人私有会话，请先在聊天页切换会话。 ",
          );
        session = workspace
          ? (workspaceSessionId ?? null)
          : (await bootstrapRuntimeSession(localStorage, controller.signal))
              .sessionId;
      }
      if (!controller.signal.aborted && session)
        setClient(new KnowledgeClient(session, embedded, controller.signal));
    };
    void initialize().catch((e: unknown) => {
      if (!controller.signal.aborted)
        setError(e instanceof Error ? e.message : "连接未完成");
    });
    return () => controller.abort();
  }, [embedded, workspace, workspaceSessionId]);

  const refresh = useCallback(
    async (background = false) => {
      if (!client) return;
      const sequence = ++refreshSeq.current;
      if (!background) setLoading(true);
      const params = new URLSearchParams({ q: query, hops: "2", limit: "200" });
      if (kind) params.set("kind", kind);
      if (center) params.set("center", center);
      if (at) params.set("at", String(timestamp(at)));
      const recordParams = new URLSearchParams({
        q: query,
        collection: "true",
        limit: "100",
      });
      if (recordKind) recordParams.set("kind", recordKind);
      const [g, s, r, c] = await Promise.all([
        tab === "map"
          ? client.request(`/graph?${params}`, graphSchema)
          : Promise.resolve(null),
        client.request("/status", statusSchema),
        tab === "records"
          ? client.request(`/records?${recordParams}`, recordsPage)
          : Promise.resolve(null),
        client.request("/conflicts", conflictsSchema),
      ]);
      if (sequence !== refreshSeq.current || client.signal.aborted) return;
      if (
        policyEpoch.current !== null &&
        policyEpoch.current !== s.policy_epoch
      ) {
        ++selectSeq.current;
        setNode(null);
        setEdge(null);
        setSource(null);
        setAnswer(null);
        setSelected([]);
        setDraft(null);
        setRecord(null);
        setRecords([]);
        setNextCursor(null);
        background = false;
      }
      if (
        (g && g.policy_epoch !== s.policy_epoch) ||
        (r?.policy_epoch !== undefined && r.policy_epoch !== s.policy_epoch)
      ) {
        setGraph(emptyGraph);
        setRecords([]);
        setNode(null);
        setEdge(null);
        setSource(null);
        setDraft(null);
        setRecord(null);
        setAnswer(null);
        setSelected([]);
        setNextCursor(null);
        throw new Error("资料权限已更新，请刷新后继续。");
      }
      policyEpoch.current = s.policy_epoch;
      if (g) setGraph(g);
      setStatus(s);
      if (r) {
        if (background) {
          const current = recordsRef.current.slice(0, r.items.length);
          if (JSON.stringify(current) !== JSON.stringify(r.items))
            setHasUpdates(true);
        } else {
          setRecords(r.items);
          setNextCursor(r.next_cursor ?? null);
          setHasUpdates(false);
        }
      }
      setLoading(false);
      setError("");
      setConflicts(c.items);
    },
    [client, query, kind, center, at, recordKind, tab],
  );

  useEffect(() => {
    ++refreshSeq.current;
    const timer = setTimeout(() => {
      void refresh().catch((e: unknown) => {
        if (!client?.signal.aborted) {
          setLoading(false);
          setError(e instanceof Error ? e.message : "加载失败");
        }
      });
    }, 250);
    return () => {
      clearTimeout(timer);
    };
  }, [refresh, client]);

  useEffect(() => {
    if (!client || !active) return;
    const timer = setInterval(() => {
      if (document.hidden || busy) return;
      void refresh(true).catch((e: unknown) => {
        if (!client.signal.aborted)
          setError(e instanceof Error ? e.message : "同步状态暂不可用");
      });
    }, 30_000);
    return () => clearInterval(timer);
  }, [client, refresh, busy, active]);

  async function run(action: () => Promise<void>) {
    if (activeOperation.current) return;
    activeOperation.current = true;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
    } catch (e) {
      if (!client?.signal.aborted)
        setError(e instanceof Error ? e.message : "操作未完成");
    } finally {
      activeOperation.current = false;
      if (!client?.signal.aborted) setBusy(false);
    }
  }
  async function openSource(ref: Citation) {
    if (!client) return;
    const current = ++selectSeq.current;
    const item = await client.request(
      `/records/${encodeURIComponent(ref.record_id)}?revision=${ref.revision}`,
      recordSchema,
    );
    if (current === selectSeq.current) setSource(item);
  }
  async function choose(id: string, isEdge: boolean) {
    if (!client) return;
    setSource(null);
    setDraft(null);
    setRecord(null);
    const current = ++selectSeq.current;
    if (isEdge) {
      const found = graph.edges.find((e) => e.relation_id === id) ?? null;
      setEdge(found);
      setNode(null);
      setRefs(found?.source_refs ?? []);
      return;
    }
    const result = await client.request(
      `/entities/${encodeURIComponent(id)}`,
      z.object({ node: nodeSchema, sources: z.array(citationSchema) }),
    );
    if (current !== selectSeq.current) return;
    setNode(result.node);
    setRename(result.node.label);
    setRefs(result.sources);
    setEdge(null);
  }
  const sourceButtons = (citations: Citation[]) =>
    client &&
    citations.map((ref) => (
      <SourceReference
        key={`${ref.record_id}:${ref.revision}`}
        client={client}
        citation={ref}
        onOpen={(item) => {
          ++selectSeq.current;
          setSource(item);
        }}
      />
    ));
  async function saveDraft() {
    if (!client || !draft || !status) return;
    const receipt = await client.save(
      draft,
      status.policy_epoch,
      device.current,
      editOperation.current,
    );
    // Conflict receipts are successful HTTP responses, but do not mean the edit was accepted.
    const outcome = receipt.receipts.find(
      (r) => r.operation_id === editOperation.current,
    )?.status;
    if (outcome === "conflict") {
      setNotice("另一端也修改了这项内容，双方版本已保留。请在冲突页核对。");
      setTab("conflicts");
      setDraft(null);
      setRecord(null);
      await refresh();
    } else if (outcome === "accepted") {
      setNotice("已保存。手机同步后会更新本地提醒。");
      const saved = await client.request(
        `/records/${encodeURIComponent(draft.record_id)}`,
        recordSchema,
      );
      setRecords((items) =>
        items.map((item) =>
          item.record_id === saved.record_id ? saved : item,
        ),
      );
      setRecord(null);
      setDraft(null);
    } else throw new Error("这项修改未被接受，请刷新后核对状态。");
    editOperation.current = crypto.randomUUID();
  }

  const dateField = (field: "due_at" | "starts_at" | "ends_at" | "remind_at") =>
    draft && (
      <label key={field}>
        {
          {
            due_at: "截止时间",
            starts_at: "开始时间",
            ends_at: "结束时间",
            remind_at: "提醒时间",
          }[field]
        }
        <input
          disabled={busy}
          type="datetime-local"
          value={localTime(draft[field])}
          onChange={(e) => {
            editOperation.current = crypto.randomUUID();
            setDraft({
              ...draft,
              [field]: timestamp(e.target.value),
            });
          }}
        />
      </label>
    );

  function closeDetail() {
    if (activeOperation.current) return;
    if (draft && JSON.stringify(draft) !== originalDraft.current) {
      setDiscardPrompt(true);
      return;
    }
    ++selectSeq.current;
    setNode(null);
    setEdge(null);
    setSource(null);
    setDraft(null);
    setRecord(null);
    setDiscardPrompt(false);
  }
  function editRecord(item: KnowledgeRecord) {
    originalDraft.current = JSON.stringify(item);
    editOperation.current = crypto.randomUUID();
    setDraft(item);
  }
  async function loadMore() {
    if (!client || !nextCursor) return;
    const sequence = refreshSeq.current;
    const params = new URLSearchParams({
      q: query,
      collection: "true",
      limit: "100",
      cursor: nextCursor,
    });
    if (recordKind) params.set("kind", recordKind);
    let result: z.infer<typeof recordsPage>;
    try {
      result = await client.request(`/records?${params}`, recordsPage);
    } catch (error) {
      if (sequence !== refreshSeq.current) return;
      if (error instanceof KnowledgeConflictError) {
        setRecords([]);
        setNextCursor(null);
        setNode(null);
        setEdge(null);
        setSource(null);
        setDraft(null);
        setRecord(null);
        setAnswer(null);
        setSelected([]);
        await refresh();
        return;
      }
      throw error;
    }
    if (sequence !== refreshSeq.current) return;
    setRecords((items) => [
      ...items,
      ...result.items.filter(
        (item) => !items.some((old) => old.record_id === item.record_id),
      ),
    ]);
    setNextCursor(result.next_cursor ?? null);
  }

  const detailRecord = source ?? draft ?? record;
  const possibleDuplicates =
    node?.kind === "person"
      ? graph.nodes.filter(
          (n) =>
            n.node_id !== node.node_id &&
            n.kind === "person" &&
            n.label.trim() === node.label.trim() &&
            (!n.stable_identity || !node.stable_identity),
        )
      : [];
  async function forgetRecord(record: KnowledgeRecord) {
    if (!client || !status) return;
    const receipt = await client.save(
      record,
      status.policy_epoch,
      device.current,
      crypto.randomUUID(),
      "forget",
    );
    if (receipt.receipts[0]?.status === "conflict") {
      setTab("conflicts");
      setNotice("资料已有新版本，请核对冲突后决定是否遗忘。");
    } else if (receipt.receipts[0]?.status === "accepted") {
      setNotice("已从知识库遗忘，本机微信原文保留。派生索引正在后台清理。");
    } else throw new Error("遗忘未被接受，请刷新后重试。");
    setSource(null);
    setDraft(null);
    setRecord(null);
    setNode(null);
    setEdge(null);
    await refresh();
  }

  const Container = workspace ? "section" : "main";
  return (
    <Container
      className="knowledge-page"
      data-workspace={workspace || undefined}
    >
      <div className="km-overview">
        <header className={`km-header${embedded ? " km-header-embedded" : ""}`}>
          <div>
            {!workspace && <span className="km-eyebrow">宁宁 · 个人资料</span>}
            {workspace ? <h2>个人资料</h2> : <h1>个人资料</h1>}
            <p>把人物、项目与约定连起来，每个结论都能回到原文。</p>
          </div>
          {!embedded && location.pathname === "/knowledge" && (
            <a href="/settings/knowledge">返回设置</a>
          )}
        </header>
        <details className="km-sync">
          <summary>
            同步与处理状态
            {status?.local_only
              ? " · 仅本地检索，图索引暂停"
              : status?.index.failed
                ? " · 索引需要重试"
                : ""}
          </summary>
          <div className="km-status">
            <span>
              已同步 <strong>{status?.records ?? "—"}</strong> 条
            </span>
            <span>
              图索引完成{" "}
              <strong>
                {status?.indexed_records ?? status?.index.done ?? 0}
              </strong>
            </span>
            <span>
              待索引 <strong>{status?.index.pending ?? 0}</strong>
            </span>
            <span>
              处理中 <strong>{status?.index.leased ?? 0}</strong>
            </span>
            {!!status?.index.failed && (
              <span>
                索引失败 <strong>{status.index.failed}</strong>
              </span>
            )}
            {!!status?.index.held && (
              <span>
                仅本地保留 <strong>{status.index.held}</strong>
              </span>
            )}
            {!!status?.index.failed && !status.local_only && (
              <button
                disabled={busy || !client}
                onClick={() =>
                  void run(async () => {
                    if (!client) return;
                    const result = await client.request(
                      "/index/retry",
                      z.object({
                        queued_count: z.number().int().nonnegative().optional(),
                      }),
                      { session_id: client.session },
                    );
                    await refresh();
                    if (
                      !client.signal.aborted &&
                      result.queued_count !== undefined
                    )
                      setNotice(
                        result.queued_count
                          ? `已重新排队 ${result.queued_count} 项，优先处理移除任务。`
                          : "没有需要重试的索引任务。",
                      );
                  })
                }
              >
                {status.index_retry_limit
                  ? `重试最多 ${Math.min(status.index.failed, status.index_retry_limit)} 项`
                  : "重试失败任务"}
              </button>
            )}
            <button
              disabled={busy || !client}
              onClick={() => void run(refresh)}
            >
              刷新
            </button>
          </div>
        </details>
      </div>
      {error && (
        <div className="km-alert" role="alert">
          {error}{" "}
          <button onClick={() => void run(() => refresh())}>重试</button>
        </div>
      )}
      {notice && (
        <div className="km-notice" role="status">
          {notice}
        </div>
      )}
      <nav className="km-tabs" aria-label="知识地图栏目">
        {[
          ["records", "记忆与事项"],
          ["map", "关系地图"],
          ["ask", "问宁宁"],
          [
            "conflicts",
            `修改冲突${conflicts.length ? ` (${conflicts.length})` : ""}`,
          ],
        ].map(([id, label]) => (
          <button
            key={id}
            aria-current={tab === id ? "page" : undefined}
            disabled={busy}
            onClick={() => {
              setTab(id);
              const url = new URL(location.href);
              url.searchParams.set("tab", id);
              history.replaceState(null, "", url);
            }}
          >
            {label}
          </button>
        ))}
      </nav>
      {(tab === "map" || tab === "records") && (
        <div className="km-filters">
          <label>
            搜索
            <input
              placeholder={
                tab === "map" ? "人物、项目或关键词" : "搜索标题或内容"
              }
              value={query}
              onChange={(e) => {
                ++refreshSeq.current;
                setLoading(true);
                setRecords([]);
                setNextCursor(null);
                setQuery(e.target.value);
                setCenter("");
              }}
            />
          </label>
          <label>
            类型
            <select
              aria-label={tab === "map" ? "实体类型" : "资料类型"}
              value={tab === "map" ? kind : recordKind}
              onChange={(e) => {
                ++refreshSeq.current;
                setLoading(true);
                if (tab === "map") setKind(e.target.value);
                else {
                  setRecordKind(e.target.value);
                  setRecords([]);
                  setNextCursor(null);
                }
              }}
            >
              <option value="">全部类型</option>
              {Object.entries(kindLabels)
                .filter(([id]) => tab === "map" || recordKinds.includes(id))
                .map(([id, label]) => (
                  <option value={id} key={id}>
                    {label}
                  </option>
                ))}
            </select>
          </label>
          {tab === "map" && (
            <details className="km-advanced">
              <summary>历史关系</summary>
              <label>
                查看当时的关系
                <input
                  type="datetime-local"
                  value={at}
                  onChange={(e) => setAt(e.target.value)}
                />
              </label>
            </details>
          )}
          {tab === "map" && (center || at) && (
            <button
              onClick={() => {
                setCenter("");
                setAt("");
              }}
            >
              回到当前全景
            </button>
          )}
        </div>
      )}
      {tab === "map" && (
        <>
          <div className="km-legend">
            <span>● 人物</span>
            <span>◆ 项目与事项</span>
            <span>实线：已确认</span>
            <span>虚线：待核实</span>
          </div>
          <KnowledgeCanvas
            graph={graph}
            onSelect={(id, isEdge) => void run(() => choose(id, isEdge))}
          />
          {graph.truncated && (
            <p role="status">
              当前只显示部分关系，请搜索或点击节点展开。单次最多 500 个节点。
            </p>
          )}
          <details
            className="km-node-list"
            open={selected.length > 0 || undefined}
          >
            <summary>节点列表与合并（{graph.nodes.length}）</summary>
            <p>
              只有确认是同一人物或对象时才合并。勾选顺序中的第一个名称将保留，单次最多
              20 个。
            </p>
            <div className="km-actions">
              <button
                disabled={busy || selected.length < 2}
                onClick={() =>
                  void run(async () => {
                    if (!client) return;
                    const operation = crypto.randomUUID();
                    await client.request("/entities/merge", ok, {
                      session_id: client.session,
                      operation_id: operation,
                      source_ids: selected,
                      target_id: selected[0],
                      expected_graph_revision: graph.revision,
                    });
                    setLastMerge(operation);
                    setSelected([]);
                    await refresh();
                  })
                }
              >
                合并所选 ({selected.length})
              </button>
              {lastMerge && (
                <button
                  disabled={busy}
                  onClick={() =>
                    void run(async () => {
                      if (!client) return;
                      await client.request("/entities/split", ok, {
                        session_id: client.session,
                        operation_id: lastMerge,
                        expected_graph_revision: graph.revision,
                      });
                      setLastMerge(null);
                      await refresh();
                    })
                  }
                >
                  撤销这次合并
                </button>
              )}
            </div>
            <ul>
              {graph.nodes.map((n) => (
                <li key={n.node_id}>
                  <input
                    aria-label={`选择 ${n.label}`}
                    type="checkbox"
                    checked={selected.includes(n.node_id)}
                    onChange={(e) =>
                      setSelected(
                        e.target.checked
                          ? [...selected, n.node_id]
                          : selected.filter((id) => id !== n.node_id),
                      )
                    }
                  />
                  <button
                    onClick={() => void run(() => choose(n.node_id, false))}
                  >
                    {n.label}
                  </button>
                  <small>{kindLabels[n.kind]}</small>
                </li>
              ))}
            </ul>
          </details>
          <details className="km-node-list km-edge-list">
            <summary>关系列表（{graph.edges.length}）</summary>
            {graph.edges.length > 200 && (
              <p>列表显示前 200 条关系，可用搜索缩小范围。</p>
            )}
            <ul>
              {graph.edges.slice(0, 200).map((relation) => (
                <li key={relation.relation_id}>
                  <button
                    type="button"
                    aria-label={`查看关系：${relation.description}`}
                    disabled={busy}
                    onClick={() =>
                      void run(() => choose(relation.relation_id, true))
                    }
                  >
                    {graph.nodes.find(
                      (item) => item.node_id === relation.source,
                    )?.label ?? relation.source}
                    {" → "}
                    {graph.nodes.find(
                      (item) => item.node_id === relation.target,
                    )?.label ?? relation.target}
                    {" · "}
                    {predicateLabels[relation.predicate] ?? relation.predicate}
                  </button>
                </li>
              ))}
            </ul>
          </details>
        </>
      )}
      {tab === "records" && (
        <section
          className="km-record-grid"
          aria-label="记忆与事项"
          aria-busy={loading}
        >
          {hasUpdates && (
            <div className="km-notice" role="status">
              有资料更新{" "}
              <button onClick={() => void run(() => refresh())}>
                更新列表
              </button>
            </div>
          )}
          {loading && !records.length && <p role="status">正在加载资料…</p>}
          {records.map((item) => (
            <article key={item.record_id}>
              <div className="km-record-heading">
                <button
                  className="km-record-title"
                  onClick={() => {
                    setRecord(item);
                    setDraft(null);
                    setSource(null);
                    setNode(null);
                    setEdge(null);
                  }}
                >
                  {item.title}
                </button>
                <span className="km-badge">
                  {kindLabels[item.kind]} ·{" "}
                  {item.confirmed ? "已确认" : "待确认"}
                </span>
              </div>
              {(item.starts_at || item.due_at) && (
                <p className="km-record-time">
                  {item.kind === "event" ? "开始" : "截止"} ·{" "}
                  {stamp(item.kind === "event" ? item.starts_at : item.due_at)}
                </p>
              )}
              <p className="km-record-preview">{item.text}</p>
              <small>
                {stateLabels[item.state] ?? item.state} ·{" "}
                {item.source_refs.length} 条来源 ·{" "}
                {item.sync?.applied_devices ? "手机已应用" : "等待手机同步"}
              </small>
              <div className="km-actions">
                <button
                  disabled={item.origin.source_type === "formal_memory"}
                  onClick={() => {
                    setRecord(item);
                    editRecord(item);
                    setSource(null);
                    setNode(null);
                    setEdge(null);
                  }}
                >
                  编辑
                </button>
                {!!item.source_refs.length && (
                  <button
                    onClick={() => {
                      setRecord(item);
                      setDraft(null);
                      setSource(null);
                      setNode(null);
                      setEdge(null);
                    }}
                  >
                    查看出处（{item.source_refs.length}）
                  </button>
                )}
              </div>
            </article>
          ))}
          {!loading && !error && !records.length && (
            <div className="km-notice">
              <p>
                {query || recordKind
                  ? "没有符合条件的资料。"
                  : "确认后的记忆、资料和事项会出现在这里。"}
              </p>
              {(query || recordKind) && (
                <button
                  onClick={() => {
                    ++refreshSeq.current;
                    setLoading(true);
                    setNextCursor(null);
                    setQuery("");
                    setRecordKind("");
                  }}
                >
                  清除筛选
                </button>
              )}
            </div>
          )}
          {nextCursor && (
            <button
              disabled={busy || loading}
              onClick={() => void run(loadMore)}
            >
              加载更多
            </button>
          )}
        </section>
      )}
      {tab === "ask" && (
        <section className="km-ask">
          <h2>从关系和原文里找答案</h2>
          <p>例如：青禾项目的交付时间改过几次？目前有哪些事项在等对方回复？</p>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void run(async () => {
                if (!client) return;
                setAnswer(null);
                setAnswer(
                  await client.request("/query", answerSchema, {
                    session_id: client.session,
                    question,
                    hops: 2,
                    answer: true,
                    at: null,
                  }),
                );
              });
            }}
          >
            <label>
              想了解什么
              <textarea
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                maxLength={2000}
                required
              />
            </label>
            <button disabled={busy || !client || !question.trim()}>
              {busy ? "正在核对资料…" : "检索并回答"}
            </button>
          </form>
          {answer && (
            <div aria-live="polite">
              {answer.degraded && (
                <p className="km-notice">
                  图索引暂不可用，本次结果包含可用的关键词与原文检索。
                </p>
              )}
              {answer.claims.map((claim, index) => (
                <article key={index}>
                  <span className="km-badge">
                    {claim.tentative ? "含待核实信息" : "已确认资料"}
                  </span>
                  <p>{claim.text}</p>
                  {sourceButtons(
                    claim.sources.flatMap((key) => {
                      const ref = answer.sources.find((s) => s.key === key);
                      return ref ? [ref] : [];
                    }),
                  )}
                </article>
              ))}
              {answer.limitations && (
                <p className="km-notice">{answer.limitations}</p>
              )}
            </div>
          )}
        </section>
      )}
      {tab === "conflicts" && (
        <section className="km-conflicts">
          <h2>双方修改都已保留</h2>
          {!conflicts.length && <p>当前没有待处理冲突。</p>}
          {conflicts.map((c) => (
            <article key={c.conflict_id}>
              <h3>{c.proposed.record.title || "资料修订"}</h3>
              <p>待提交版本：{c.proposed.record.text}</p>
              <p>服务器版本：{c.current_revision}</p>
              <div className="km-actions">
                <button
                  onClick={() =>
                    void run(() =>
                      openSource({
                        record_id: c.record_id,
                        revision: c.current_revision,
                      }),
                    )
                  }
                >
                  查看服务器版本
                </button>
                {[
                  [true, "采用待提交版本"],
                  [false, "保留服务器版本"],
                ].map(([keep, label]) => (
                  <button
                    key={String(keep)}
                    disabled={busy}
                    onClick={() =>
                      void run(async () => {
                        if (!client) return;
                        await client.request(
                          `/conflicts/${c.conflict_id}/resolve`,
                          ok,
                          {
                            session_id: client.session,
                            keep_local: keep,
                            operation_id: crypto.randomUUID(),
                            expected_revision: c.current_revision,
                          },
                        );
                        await refresh();
                      })
                    }
                  >
                    {label}
                  </button>
                ))}
              </div>
            </article>
          ))}
        </section>
      )}
      {active && (node || edge || source || draft || record) && (
        <KnowledgeDetail
          workspace={workspace}
          onClose={closeDetail}
          footer={
            source ? null : draft ? (
              <button
                disabled={busy || !draft.title.trim()}
                onClick={() => void run(saveDraft)}
              >
                {busy ? "正在保存…" : "保存修改"}
              </button>
            ) : record && record.origin.source_type !== "formal_memory" ? (
              <button onClick={() => editRecord(record)}>编辑内容</button>
            ) : null
          }
        >
          <button className="km-close" disabled={busy} onClick={closeDetail}>
            关闭详情 ×
          </button>
          {error && (
            <p role="alert" className="km-alert">
              {error}
            </p>
          )}
          {notice && (
            <p role="status" className="km-notice">
              {notice}
            </p>
          )}
          {discardPrompt && (
            <div ref={discardPromptRef} className="km-notice" role="alert">
              <p>修改尚未保存。</p>
              <button onClick={() => setDiscardPrompt(false)}>继续编辑</button>
              <button
                onClick={() => {
                  setDraft(null);
                  setRecord(null);
                  setSource(null);
                  setNode(null);
                  setEdge(null);
                  setDiscardPrompt(false);
                  ++selectSeq.current;
                }}
              >
                放弃修改
              </button>
            </div>
          )}
          {source && (record || draft || node || edge) && (
            <button
              onClick={() => {
                ++selectSeq.current;
                setSource(null);
              }}
            >
              返回详情
            </button>
          )}
          {source ? (
            <>
              <span className="km-badge">
                {source.kind === "source" ? "原始证据" : "确认记录"} · 版本{" "}
                {source.revision}
              </span>
              <h2>{source.title || "消息原文"}</h2>
              <p>
                {stamp(source.occurred_at)} · {source.sender_name}
              </p>
              <pre>{source.text}</pre>
              {sourceButtons(source.source_refs)}
              {embedded &&
                source.kind === "source" &&
                source.origin.source_type === "wechat_root" && (
                  <a
                    href={`infoinbox://source/${encodeURIComponent(source.record_id)}?revision=${source.revision}`}
                  >
                    在本机收件箱查看
                  </a>
                )}
            </>
          ) : draft ? (
            <>
              <h2>编辑{kindLabels[draft.kind]}</h2>
              <p>基于版本 {draft.revision}；原始证据保留。</p>
              <label>
                标题
                <input
                  disabled={busy}
                  value={draft.title}
                  onChange={(e) => {
                    editOperation.current = crypto.randomUUID();
                    setDraft({ ...draft, title: e.target.value });
                  }}
                />
              </label>
              <label>
                内容
                <textarea
                  disabled={busy}
                  value={draft.text}
                  onChange={(e) => {
                    editOperation.current = crypto.randomUUID();
                    setDraft({ ...draft, text: e.target.value });
                  }}
                />
              </label>
              <label>
                状态
                <select
                  disabled={busy}
                  value={draft.state}
                  onChange={(e) => {
                    editOperation.current = crypto.randomUUID();
                    setDraft({ ...draft, state: e.target.value });
                  }}
                >
                  {[
                    ["active", "有效"],
                    ["open", "待办"],
                    ["waiting", "等待"],
                    ["blocked", "受阻"],
                    ["completed", "完成"],
                    ["cancelled", "取消"],
                  ].map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              {draft.kind === "todo" && dateField("due_at")}
              {draft.kind === "event" && (
                <>
                  {dateField("starts_at")}
                  {dateField("ends_at")}
                </>
              )}
              <h3>来源证据</h3>
              {sourceButtons(draft.source_refs)}
              <details>
                <summary>更多时间与提醒</summary>
                {(["due_at", "starts_at", "ends_at", "remind_at"] as const)
                  .filter((field) =>
                    draft.kind === "event"
                      ? field !== "starts_at" && field !== "ends_at"
                      : draft.kind === "todo"
                        ? field !== "due_at"
                        : draft[field] !== null,
                  )
                  .map(dateField)}
                <small>时间按当前设备时区显示。手机同步后才会更新提醒。</small>
              </details>
            </>
          ) : record ? (
            <>
              <span className="km-badge">
                {kindLabels[record.kind]} ·{" "}
                {stateLabels[record.state] ?? record.state}
              </span>
              <h2>{record.title}</h2>
              <p className="km-full-text">{record.text}</p>
              {(["due_at", "starts_at", "ends_at", "remind_at"] as const).map(
                (field, i) =>
                  record[field] !== null && (
                    <p key={field}>
                      {["截止", "开始", "结束", "提醒"][i]}：
                      {stamp(record[field])}
                    </p>
                  ),
              )}
              <h3>来源证据</h3>
              {record.source_summary && (
                <SourceDetails summary={record.source_summary} />
              )}
              {sourceButtons(record.source_refs)}
              <small>
                版本 {record.revision} · {stamp(record.updated_at)}
              </small>
              {record.origin.source_type === "formal_memory" ? (
                <p>来自宁宁长期记忆，请在原有记忆设置中修改。</p>
              ) : null}
            </>
          ) : (
            <>
              <h2>{node?.label ?? edge?.description}</h2>
              {node && (
                <>
                  <p>{kindLabels[node.kind]}</p>
                  {possibleDuplicates.length > 0 && (
                    <div className="km-notice">
                      <p>
                        发现 {possibleDuplicates.length}{" "}
                        条同名人物记录，身份尚未关联，需要你核对。
                      </p>
                      <button
                        onClick={() => {
                          setSelected([
                            node.node_id,
                            ...possibleDuplicates
                              .slice(0, 19)
                              .map((n) => n.node_id),
                          ]);
                          setNotice(
                            "已勾选同名记录，请在节点列表核对后决定是否合并。",
                          );
                        }}
                      >
                        选择同名记录核对
                      </button>
                    </div>
                  )}
                  <label>
                    显示名称
                    <input
                      value={rename}
                      onChange={(e) => setRename(e.target.value)}
                    />
                  </label>
                  <div className="km-actions">
                    <button
                      disabled={busy || !rename.trim()}
                      onClick={() =>
                        void run(async () => {
                          if (!client) return;
                          await client.request(
                            `/entities/${encodeURIComponent(node.node_id)}`,
                            ok,
                            {
                              session_id: client.session,
                              expected_graph_revision: graph.revision,
                              label: rename,
                            },
                            "PATCH",
                          );
                          setNode({ ...node, label: rename });
                          await refresh();
                        })
                      }
                    >
                      保存名称
                    </button>
                    <button onClick={() => setCenter(node.node_id)}>
                      展开关联
                    </button>
                  </div>
                </>
              )}
              {edge && (
                <>
                  <p>
                    {edge.change_proposed
                      ? "原关系已确认，但新资料提出了变更，需再次核对"
                      : edge.status === "confirmed"
                        ? "已确认"
                        : "待核实"}
                  </p>
                  <p>
                    {stamp(edge.valid_from)} →{" "}
                    {edge.valid_to ? stamp(edge.valid_to) : "持续有效"}
                  </p>
                  <div className="km-actions">
                    {[
                      ["confirm", "确认关系"],
                      ["reject", "驳回关系"],
                    ].map(([decision, label]) => (
                      <button
                        disabled={busy}
                        key={decision}
                        onClick={() =>
                          void run(async () => {
                            if (!client) return;
                            await client.request(
                              `/relations/${encodeURIComponent(edge.relation_id)}/review`,
                              ok,
                              {
                                session_id: client.session,
                                expected_revision: edge.revision,
                                decision,
                              },
                            );
                            setEdge(null);
                            await refresh();
                          })
                        }
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                </>
              )}
              {edge && client && (
                <RelationEditor
                  key={edge.relation_id + ":" + edge.revision}
                  client={client}
                  edge={edge}
                  nodes={graph.nodes}
                  busy={busy}
                  run={run}
                  onSaved={async () => {
                    setEdge(null);
                    setNotice("关系已更正，原始证据和旧版本保留。");
                    await refresh();
                  }}
                />
              )}
              <h3>来源证据</h3>
              {sourceButtons(refs)}
            </>
          )}
          {detailRecord &&
            detailRecord.origin.source_type !== "formal_memory" && (
              <details className="km-forget">
                <summary>遗忘这项内容</summary>
                <p>
                  这会停止该内容的知识检索，并清理它的图谱与向量索引。原文的全部服务器版本都会遗忘，本机微信原始记录继续保留。
                </p>
                <button
                  disabled={busy}
                  onClick={() => void run(() => forgetRecord(detailRecord))}
                >
                  确认从知识库遗忘
                </button>
              </details>
            )}
        </KnowledgeDetail>
      )}
    </Container>
  );
}

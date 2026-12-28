import type {
  MemoryProposal,
  MemoryRecord,
  MemorySource,
} from "@chatwaifu/protocol";
import { useCallback, useEffect, useRef, useState } from "react";
import "./memory-control-center.css";
import {
  correctMemory,
  decideMemoryProposal,
  forgetMemory,
  getMemoryProposals,
  getMemoryRecords,
  getMemorySources,
  setMemoryPinned,
} from "./runtimeClient";

interface MemoryControlCenterProps {
  sessionId: string | null;
  active?: boolean;
}

interface EditState {
  memoryId: string;
  text: string;
}

export function MemoryControlCenter(props: MemoryControlCenterProps) {
  return <SessionMemoryCenter key={props.sessionId} {...props} />;
}

function SessionMemoryCenter({
  sessionId,
  active = true,
}: MemoryControlCenterProps) {
  const [records, setRecords] = useState<MemoryRecord[]>([]);
  const [proposals, setProposals] = useState<MemoryProposal[]>([]);
  const [sources, setSources] = useState<Record<string, MemorySource[]>>({});
  const [kind, setKind] = useState("");
  const [sensitivity, setSensitivity] = useState("");
  const [showHistory, setShowHistory] = useState(false);
  const [editing, setEditing] = useState<EditState | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const requests = useRef({ sequence: 0, visible: false });

  const clearSnapshot = useCallback(() => {
    // A draft can be shown again only after a fresh list confirms its record is active.
    setRecords([]);
    setProposals([]);
    setSources({});
  }, []);

  const refresh = useCallback(
    (afterWrite?: "confirmed" | "uncertain") => {
      const current = requests.current;
      if (!sessionId || !current.visible) return;
      const sequence = ++current.sequence;
      return Promise.all([
        getMemoryRecords({
          sessionId,
          includeTombstoned: showHistory,
          kind: kind || undefined,
          sensitivity: sensitivity || undefined,
        }),
        getMemoryProposals("pending", sessionId),
      ]).then(
        ([nextRecords, nextProposals]) => {
          if (sequence !== current.sequence) return;
          // Source lookups begun on the previous list must not reopen retired records.
          ++current.sequence;
          const activeIds = new Set(
            nextRecords
              .filter((item) => item.state === "active")
              .map((item) => item.memory_id),
          );
          setRecords(nextRecords);
          setProposals(nextProposals);
          setEditing((draft) =>
            draft && activeIds.has(draft.memoryId) ? draft : null,
          );
          setSources((current) =>
            Object.fromEntries(
              Object.entries(current).filter(([id]) => activeIds.has(id)),
            ),
          );
          setNeedsRefresh(false);
          if (afterWrite !== "uncertain") setNotice(null);
        },
        (error: unknown) => {
          if (sequence !== current.sequence) return;
          clearSnapshot();
          setNeedsRefresh(true);
          if (afterWrite === "confirmed")
            setNotice("修改已生效，但列表刷新失败，请重新读取。");
          else if (afterWrite === "uncertain")
            setNotice("操作结果未确认，请先重新读取记忆核对。");
          else setNotice(errorMessage(error));
        },
      );
    },
    [sessionId, kind, sensitivity, showHistory, clearSnapshot],
  );

  useEffect(() => {
    if (!active || !sessionId) return;
    const current = requests.current;
    current.visible = true;
    void refresh();
    return () => {
      current.visible = false;
      clearSnapshot();
      ++current.sequence;
    };
  }, [active, sessionId, refresh, clearSnapshot]);

  const blocked = busy || needsRefresh;
  const mutate = async (action: () => Promise<unknown>) => {
    if (blocked) return;
    ++requests.current.sequence;
    setBusy(true);
    setNotice(null);
    let outcome: "confirmed" | "uncertain" = "confirmed";
    try {
      await action();
    } catch (error) {
      outcome = "uncertain";
      setNotice(errorMessage(error));
    }
    await refresh(outcome);
    setBusy(false);
  };

  const hideSources = (memoryId: string) => {
    setSources((current) => {
      const next = { ...current };
      delete next[memoryId];
      return next;
    });
  };

  const retire = (memoryId: string) => {
    setEditing((draft) => (draft?.memoryId === memoryId ? null : draft));
    setRecords((current) =>
      current.filter((item) => item.memory_id !== memoryId),
    );
    hideSources(memoryId);
  };

  const decide = async (
    proposal: MemoryProposal,
    decision: "accept" | "reject",
  ) => {
    if (!sessionId) return;
    if (
      decision === "accept" &&
      proposal.candidate?.sensitivity === "sensitive" &&
      !window.confirm("这条建议包含敏感信息。确定允许保存到本地记忆吗？")
    )
      return;
    await mutate(() =>
      decideMemoryProposal(sessionId, proposal.proposal_id, decision),
    );
  };

  const loadSources = async (memoryId: string) => {
    if (!sessionId) return;
    if (sources[memoryId]) return hideSources(memoryId);
    const sequence = requests.current.sequence;
    try {
      const items = await getMemorySources(memoryId, sessionId);
      if (sequence === requests.current.sequence)
        setSources((current) => ({ ...current, [memoryId]: items }));
    } catch (error) {
      if (sequence === requests.current.sequence)
        setNotice(errorMessage(error));
    }
  };

  const saveCorrection = async () => {
    if (!sessionId || !editing?.text.trim()) return;
    await mutate(async () => {
      await correctMemory(sessionId, editing.memoryId, editing.text.trim());
      retire(editing.memoryId);
    });
  };

  const togglePinned = async (record: MemoryRecord) => {
    if (!sessionId) return;
    await mutate(() =>
      setMemoryPinned(sessionId, record.memory_id, !record.pinned),
    );
  };

  const remove = async (record: MemoryRecord) => {
    if (!sessionId) return;
    if (
      !window.confirm("确定忘记这条记忆吗？它会保留审计墓碑，但不会再被召回。")
    )
      return;
    await mutate(async () => {
      await forgetMemory(sessionId, record.memory_id);
      retire(record.memory_id);
    });
  };

  return (
    <section aria-label="宁宁的记忆">
      {notice ? (
        <div className="memory-notice" role="alert">
          {notice}
          {needsRefresh && (
            <button type="button" onClick={() => void refresh()}>
              重新读取
            </button>
          )}
        </div>
      ) : null}

      <div className="memory-center-grid">
        <div className="memory-column">
          <div className="memory-section-title">
            <strong>待审核建议</strong>
            <small>{proposals.length}</small>
          </div>
          {proposals.length ? (
            proposals.map((proposal) => (
              <article
                className="memory-proposal-card"
                key={proposal.proposal_id}
              >
                <div>
                  <span>{proposal.operation}</span>
                  <code>{proposal.candidate?.kind ?? "unknown"}</code>
                </div>
                <p>{proposal.candidate?.text ?? "无候选内容"}</p>
                <small>
                  {proposal.rationale} · {Math.round(proposal.confidence * 100)}
                  %
                </small>
                {proposal.candidate?.sensitivity === "sensitive" ? (
                  <strong className="sensitive-label">敏感信息</strong>
                ) : null}
                <div className="memory-card-actions">
                  <button
                    type="button"
                    disabled={blocked}
                    onClick={() => void decide(proposal, "accept")}
                  >
                    接受
                  </button>
                  <button
                    type="button"
                    className="danger"
                    disabled={blocked}
                    onClick={() => void decide(proposal, "reject")}
                  >
                    拒绝
                  </button>
                </div>
              </article>
            ))
          ) : (
            <p className="memory-empty">没有待审核建议。</p>
          )}
        </div>

        <div className="memory-column">
          <div className="memory-filters">
            <label>
              类型
              <select
                value={kind}
                disabled={busy}
                onChange={(event) => setKind(event.target.value)}
              >
                <option value="">全部</option>
                <option value="semantic.fact">事实</option>
                <option value="semantic.preference">偏好</option>
                <option value="procedural.preference">交互方式</option>
                <option value="prospective.commitment">承诺</option>
              </select>
            </label>
            <label>
              隐私
              <select
                value={sensitivity}
                disabled={busy}
                onChange={(event) => setSensitivity(event.target.value)}
              >
                <option value="">全部</option>
                <option value="private">私有</option>
                <option value="sensitive">敏感</option>
              </select>
            </label>
            <label>
              <input
                type="checkbox"
                checked={showHistory}
                disabled={busy}
                onChange={(event) => setShowHistory(event.target.checked)}
              />
              显示修订与遗忘历史
            </label>
            <small>{records.length} 条记忆</small>
          </div>

          {records.map((record) => (
            <article
              className="memory-record-card"
              key={record.memory_id}
              id={`memory-${record.memory_id}`}
            >
              <div className="memory-record-heading">
                <div>
                  <span>{record.pinned ? "核心" : record.kind}</span>
                  <code>{record.sensitivity}</code>
                  {record.state !== "active" ? (
                    <code>{record.state}</code>
                  ) : null}
                </div>
                <small>{Math.round(record.importance * 100)}%</small>
              </div>
              {record.state === "active" &&
              editing?.memoryId === record.memory_id ? (
                <div className="memory-edit">
                  <textarea
                    rows={3}
                    value={editing.text}
                    disabled={busy}
                    aria-label="修正记忆内容"
                    onChange={(event) =>
                      setEditing({
                        memoryId: record.memory_id,
                        text: event.target.value,
                      })
                    }
                  />
                  <button
                    type="button"
                    disabled={blocked}
                    onClick={() => void saveCorrection()}
                  >
                    保存修正
                  </button>
                  <button type="button" onClick={() => setEditing(null)}>
                    取消
                  </button>
                </div>
              ) : record.state === "tombstoned" ? (
                <p>已忘记的记忆不显示正文</p>
              ) : (
                <p>{record.text}</p>
              )}
              {record.supersedes ? (
                <small>
                  修订自：
                  {records.some(
                    (item) => item.memory_id === record.supersedes,
                  ) ? (
                    <a href={`#memory-${record.supersedes}`}>
                      {record.supersedes.slice(0, 8)}
                    </a>
                  ) : (
                    record.supersedes.slice(0, 8)
                  )}
                </small>
              ) : null}
              <div className="memory-card-actions">
                <button
                  type="button"
                  disabled={blocked || record.state !== "active"}
                  onClick={() =>
                    setEditing({
                      memoryId: record.memory_id,
                      text: record.text,
                    })
                  }
                >
                  修正
                </button>
                <button
                  type="button"
                  disabled={blocked || record.state !== "active"}
                  onClick={() => void togglePinned(record)}
                >
                  {record.pinned ? "取消核心" : "设为核心"}
                </button>
                <button
                  type="button"
                  disabled={blocked || record.state === "tombstoned"}
                  onClick={() => void loadSources(record.memory_id)}
                >
                  {sources[record.memory_id] ? "收起来源" : "查看来源"}
                </button>
                <button
                  className="danger"
                  type="button"
                  disabled={blocked || record.state !== "active"}
                  onClick={() => void remove(record)}
                >
                  忘记
                </button>
              </div>
              {record.state !== "tombstoned" && sources[record.memory_id] ? (
                <ul className="memory-sources">
                  {sources[record.memory_id]?.map((source) => (
                    <li key={source.source_id}>{formatMemorySource(source)}</li>
                  ))}
                </ul>
              ) : null}
            </article>
          ))}
          {!records.length ? (
            <p className="memory-empty">当前筛选下没有记忆。</p>
          ) : null}
        </div>
      </div>
    </section>
  );
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "记忆操作失败";
}

const PROVIDER_NAMES = new Map([["weixin_ilink", "微信"]]);

const CHAT_TYPE_NAMES = new Map([
  ["direct", "私聊"],
  ["group", "群聊"],
]);

function formatMemorySource(source: MemorySource): string {
  const attribution = source.channel_attribution;
  if (!attribution) {
    const turn = source.turn_id?.slice(0, 8) ?? "management";
    return `${source.source_kind} · event ${source.source_event_id.slice(0, 8)} · turn ${turn}`;
  }

  const provider = PROVIDER_NAMES.get(attribution.provider_id) ?? "外部渠道";
  const chatType = CHAT_TYPE_NAMES.get(attribution.chat_type) ?? "会话";
  const displayLabel =
    normalizeDisplayLabel(attribution.sender_display_name) ||
    normalizeDisplayLabel(attribution.conversation_label) ||
    null;
  const timestamp = formatReceivedAt(attribution.received_at);

  return [provider, chatType, timestamp, displayLabel]
    .filter(Boolean)
    .join(" · ");
}

function formatReceivedAt(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "时间未知"
    : date.toLocaleString("zh-CN");
}

function normalizeDisplayLabel(value: string | null | undefined): string {
  return value?.replace(/\s+/g, " ").trim() ?? "";
}

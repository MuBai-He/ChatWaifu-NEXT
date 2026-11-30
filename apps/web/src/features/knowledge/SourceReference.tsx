import { useEffect, useState } from "react";
import {
  KnowledgeClient,
  recordSchema,
  stamp,
  type Citation,
  type KnowledgeRecord,
} from "./knowledgeClient";

/** Exact-version sources are resolved only inside an open detail, not for every list row. */
export function SourceReference({
  client,
  citation,
  onOpen,
  disabled = false,
}: {
  disabled?: boolean;
  client: KnowledgeClient;
  citation: Citation;
  onOpen: (source: KnowledgeRecord) => void;
}) {
  const [source, setSource] = useState<KnowledgeRecord | null>(null);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let active = true;
    void client
      .request(
        `/records/${encodeURIComponent(citation.record_id)}?revision=${citation.revision}`,
        recordSchema,
      )
      .then((item) => {
        if (active) {
          setSource(item);
          setError("");
        }
      })
      .catch((reason: unknown) => {
        if (active && !client.signal.aborted)
          setError(reason instanceof Error ? reason.message : "原文暂不可用");
      });
    return () => {
      active = false;
    };
  }, [client, citation.record_id, citation.revision, retry]);
  return (
    <div className="km-source-reference">
      <button
        type="button"
        className="km-source-link"
        aria-label={`查看原文 · 版本 ${citation.revision}${source ? ` · ${source.title}` : ""}`}
        disabled={disabled || (!source && !error)}
        onClick={() =>
          source ? onOpen(source) : setRetry((value) => value + 1)
        }
      >
        {source
          ? source.title || "消息原文"
          : error
            ? "重试读取原文"
            : "正在读取出处…"}
        {source && (
          <small>
            {stamp(source.occurred_at)} · {source.sender_name || "消息出处"}
          </small>
        )}
        {source?.text && (
          <span className="km-source-preview">{source.text}</span>
        )}
      </button>
      {error && <small role="status">{error}</small>}
    </div>
  );
}

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  deleteLearnedSticker,
  fetchStickerImageUrl,
  getStickerLibrary,
  updateStickerLibrarySettings,
  type LearnedSticker,
  type StickerLibrarySnapshot,
} from "../chat/runtimeClient";
import type { StickerGroupScope } from "../chat/runtime-client/stickerLibraryClient";
import { StickerUsagePanel } from "./StickerUsagePanel";
import {
  getErrorMessage,
  isAbortError,
  isConflictError,
  PreviewDownloadPool,
  useMediaPreview,
} from "./mediaLibrary";
import { formatDate } from "./photoDateUtils";
import { SettingsToggle } from "../settings/SettingsPrimitives";

const EXPRESSION_LABELS: Record<LearnedSticker["expression"], string> = {
  neutral: "平静",
  happy: "开心",
  sad: "难过",
  angry: "生气",
  surprised: "惊讶",
  shy: "害羞",
  curious: "好奇",
};

interface StickerLibraryPanelProps {
  characterId: string;
  runtimeOnline: boolean;
  groupScope?: StickerGroupScope;
}

const previewDownloadPool = new PreviewDownloadPool();

export function StickerLibraryPanel(props: StickerLibraryPanelProps) {
  return (
    <ScopedStickerLibraryPanel
      key={`${props.characterId}:${props.groupScope?.routeId ?? "private"}:${props.groupScope?.sceneId ?? ""}`}
      {...props}
    />
  );
}

function ScopedStickerLibraryPanel({
  characterId,
  runtimeOnline,
  groupScope: suppliedGroupScope,
}: StickerLibraryPanelProps) {
  const routeId = suppliedGroupScope?.routeId;
  const sceneId = suppliedGroupScope?.sceneId;
  const groupScope = useMemo(
    () =>
      routeId !== undefined && sceneId !== undefined
        ? { routeId, sceneId }
        : undefined,
    [routeId, sceneId],
  );
  const [snapshot, setSnapshot] = useState<StickerLibrarySnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [savingSettings, setSavingSettings] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const lifecycle = useRef({
    mounted: false,
    request: 0,
    mutating: false,
    controller: null as AbortController | null,
  });

  useEffect(() => {
    const life = lifecycle.current;
    life.mounted = true;
    const request = ++life.request;
    const controller = new AbortController();
    life.controller = controller;
    void getStickerLibrary(characterId, controller.signal, groupScope)
      .then((data) => {
        if (life.mounted && request === life.request) setSnapshot(data);
      })
      .catch((err: unknown) => {
        if (life.mounted && request === life.request && !isAbortError(err))
          setError(getErrorMessage(err, "读取表情库失败"));
      })
      .finally(() => {
        if (life.mounted && request === life.request) setLoading(false);
      });
    return () => {
      life.mounted = false;
      ++life.request;
      life.controller?.abort();
    };
  }, [characterId, groupScope]);

  const loadLibrary = useCallback(
    async (retainedError: string | null = null) => {
      const life = lifecycle.current;
      if (!life.mounted) return;
      life.controller?.abort();
      const controller = new AbortController();
      life.controller = controller;
      const request = ++life.request;
      setLoading(true);
      setError(retainedError);
      try {
        const data = await getStickerLibrary(
          characterId,
          controller.signal,
          groupScope,
        );
        if (life.mounted && request === life.request) setSnapshot(data);
      } catch (err: unknown) {
        if (life.mounted && request === life.request && !isAbortError(err))
          setError(getErrorMessage(err, "读取表情库失败"));
      } finally {
        if (life.mounted && request === life.request) setLoading(false);
      }
    },
    [characterId, groupScope],
  );

  const handleManualRefresh = () => {
    if (!lifecycle.current.mutating && !loading && runtimeOnline)
      void loadLibrary();
  };

  const handleToggleLearning = async (enabled: boolean) => {
    const life = lifecycle.current;
    if (!snapshot || life.mutating || !runtimeOnline) return;
    life.mutating = true;
    ++life.request;
    life.controller?.abort();
    setSavingSettings(true);
    setError(null);
    try {
      const payload = {
        schema_version: "1.0" as const,
        learning_enabled: enabled,
        expected_revision: snapshot.settings.revision ?? 0,
      };
      const updated = await (groupScope
        ? updateStickerLibrarySettings(
            payload,
            characterId,
            undefined,
            groupScope,
          )
        : updateStickerLibrarySettings(payload, characterId));
      if (life.mounted) {
        setSnapshot((prev) => (prev ? { ...prev, settings: updated } : prev));
        await loadLibrary();
      }
    } catch (err: unknown) {
      if (life.mounted && !isAbortError(err)) {
        const message = getErrorMessage(err, "保存表情学习设置失败");
        setError(message);
        if (isConflictError(err)) await loadLibrary(message);
      }
    } finally {
      life.mutating = false;
      if (life.mounted) {
        setSavingSettings(false);
        setLoading(false);
      }
    }
  };

  const handleDelete = async (stickerId: string) => {
    const life = lifecycle.current;
    if (life.mutating || !runtimeOnline) return;
    life.mutating = true;
    ++life.request;
    life.controller?.abort();
    setDeletingId(stickerId);
    setError(null);
    try {
      const deleted = await (groupScope
        ? deleteLearnedSticker(stickerId, characterId, undefined, groupScope)
        : deleteLearnedSticker(stickerId, characterId));
      if (life.mounted) {
        // Invalidate history immediately, even if the subsequent snapshot read fails.
        setSnapshot((previous) => {
          if (!previous) return previous;
          const retained = (previous.items ?? []).filter(
            (item) => item.sticker_id !== stickerId,
          );
          return {
            ...previous,
            settings: { ...previous.settings, revision: deleted.revision },
            items: retained,
            total_bytes: retained.reduce(
              (total, item) => total + item.byte_size,
              0,
            ),
          };
        });
        await loadLibrary();
      }
    } catch (err: unknown) {
      if (life.mounted && !isAbortError(err))
        setError(getErrorMessage(err, "删除表情失败"));
    } finally {
      life.mutating = false;
      if (life.mounted) {
        setDeletingId(null);
        setLoading(false);
      }
    }
  };

  const learningEnabled = snapshot?.settings.learning_enabled ?? false;
  const items = snapshot?.items ?? [];
  const count = items.length;
  const capacity = snapshot?.capacity ?? 100;
  const isBusy = savingSettings || deletingId !== null;

  return (
    <div className="sticker-library-panel" data-testid="sticker-library-panel">
      <div className="sticker-library-toggle-section">
        <SettingsToggle
          label={groupScope ? "学习本群发来的表情" : "学习我发来的表情"}
          description={
            groupScope
              ? "仅筛选已授权成员 @ 宁宁发来的静态表情，保存在本群独立表情库。"
              : "开启后自动筛选并保存适合作表情的图片，普通照片不进入表情库。"
          }
          checked={learningEnabled}
          disabled={isBusy || !runtimeOnline || !snapshot}
          onChange={(enabled) => void handleToggleLearning(enabled)}
        />
        <div className="sticker-library-sub-notes">
          {groupScope ? (
            <small>普通照片不保存，私人表情库不会在本群中使用。</small>
          ) : (
            <small className="sticker-library-sub-copy">
              想让宁宁以后记得普通照片，请开启下方的“记住我发的照片”。
            </small>
          )}
          <small className="sticker-library-note-copy">
            已学习的表情会在开启“合适的时候发送表情”时由角色主动发出。
          </small>
        </div>
      </div>

      <div className="sticker-library-header">
        <div className="sticker-library-count">
          <h4>已学表情</h4>
          <span>
            {count} / {capacity}
          </span>
        </div>
        <button
          type="button"
          className="sticker-library-refresh-button"
          disabled={isBusy || !runtimeOnline}
          onClick={handleManualRefresh}
          aria-label="刷新表情库"
        >
          {loading ? "正在刷新…" : "刷新"}
        </button>
      </div>

      <StickerUsagePanel
        characterId={characterId}
        runtimeOnline={runtimeOnline}
        refreshToken={snapshot}
        groupScope={groupScope}
      />

      {error ? (
        <div className="sticker-library-error" role="alert">
          {error}
        </div>
      ) : null}

      {loading && !snapshot ? (
        <div className="sticker-library-loading" role="status">
          正在加载表情库…
        </div>
      ) : items.length === 0 ? (
        <div className="sticker-library-empty">
          <p>暂无已学习的表情</p>
          <small>
            {learningEnabled
              ? "在聊天中发送适合的表情图，宁宁会自动筛选并保存到这里。"
              : "开启“学习我发来的表情”后，发送的表情图经自动筛选后才会被收录。"}
          </small>
        </div>
      ) : (
        <div className="sticker-library-grid" role="list">
          {items.map((sticker) => (
            <StickerTile
              key={sticker.sticker_id}
              sticker={sticker}
              characterId={characterId}
              groupScope={groupScope}
              isDeleting={deletingId === sticker.sticker_id}
              disabled={!runtimeOnline || isBusy}
              onDelete={() => void handleDelete(sticker.sticker_id)}
            />
          ))}
        </div>
      )}
    </div>
  );
}

interface StickerTileProps {
  sticker: LearnedSticker;
  characterId: string;
  groupScope?: StickerGroupScope;
  isDeleting: boolean;
  disabled: boolean;
  onDelete: () => void;
}

function StickerTile({
  sticker,
  characterId,
  groupScope,
  isDeleting,
  disabled,
  onDelete,
}: StickerTileProps) {
  const loadPreview = useCallback(
    (signal: AbortSignal) =>
      fetchStickerImageUrl(sticker.sticker_id, {
        characterId,
        groupScope,
        signal,
      }),
    [characterId, groupScope, sticker.sticker_id],
  );
  const { containerRef, url: currentUrl } = useMediaPreview(
    previewDownloadPool,
    loadPreview,
  );

  return (
    <div
      ref={containerRef}
      className="sticker-library-tile"
      role="listitem"
      data-testid={`sticker-tile-${sticker.sticker_id}`}
    >
      <div className="sticker-library-thumbnail-wrap">
        {currentUrl === undefined ? (
          <div className="sticker-library-thumbnail-placeholder" role="status">
            加载中…
          </div>
        ) : !currentUrl ? (
          <div className="sticker-library-thumbnail-placeholder error">
            图片加载失败
          </div>
        ) : (
          <img
            src={currentUrl}
            alt={sticker.label}
            className="sticker-library-thumbnail"
          />
        )}
      </div>

      <div className="sticker-library-tile-info">
        <strong className="sticker-library-tile-label" title={sticker.label}>
          {sticker.label}
        </strong>
        <span className="sticker-library-tile-desc" title={sticker.description}>
          {sticker.description}
        </span>
        <div className="sticker-library-tile-meta">
          <span className="sticker-library-tile-expression">
            {EXPRESSION_LABELS[sticker.expression] ?? sticker.expression}
          </span>
          <span className="sticker-library-tile-date">
            {formatDate(sticker.learned_at)}
          </span>
        </div>
      </div>

      <button
        type="button"
        className="sticker-library-delete-button"
        disabled={disabled || isDeleting}
        onClick={onDelete}
        aria-label={`删除表情 ${sticker.label}`}
      >
        {isDeleting ? "删除中…" : "删除"}
      </button>
    </div>
  );
}

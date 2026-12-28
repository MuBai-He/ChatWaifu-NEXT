import {
  parsePhotoMemoryDeleteResult,
  parsePhotoMemorySettings,
  parsePhotoMemorySnapshot,
  type SavedPhoto,
  type PhotoMemoryDeleteResult,
  type PhotoMemorySettings,
  type PhotoMemorySettingsUpdate,
  type PhotoMemorySnapshot,
} from "@chatwaifu/protocol";

import { requestLibraryImage, requestRuntime, runtimeParser } from "./http";
import {
  readConversationScope,
  scopedSessionStorageKey,
} from "../conversationScope";
import { readRuntimeRequestContext } from "../runtimeEndpoint";

export type {
  SavedPhoto,
  PhotoMemoryDeleteResult,
  PhotoMemorySettings,
  PhotoMemorySettingsUpdate,
  PhotoMemorySnapshot,
};

const photoMemorySnapshotParser = runtimeParser(parsePhotoMemorySnapshot);
const photoMemorySettingsParser = runtimeParser(parsePhotoMemorySettings);
const photoMemoryDeleteResultParser = runtimeParser(
  parsePhotoMemoryDeleteResult,
);

async function photoQuery(characterId: string): Promise<URLSearchParams> {
  const query = new URLSearchParams({ character_id: characterId });
  const scope = await readConversationScope();
  if (scope.participant_id !== "local" || scope.scene_id) {
    const sessionId = localStorage.getItem(scopedSessionStorageKey(scope));
    if (!sessionId) throw new Error("请等待当前场景连接后再打开照片记忆");
    query.set("session_id", sessionId);
  }
  return query;
}

export async function getPhotoMemory(
  characterId = "default",
  signal?: AbortSignal,
): Promise<PhotoMemorySnapshot> {
  const expectedContext = await readRuntimeRequestContext();
  const query = await photoQuery(characterId);
  return requestRuntime(
    `/v1/photo-memory?${query.toString()}`,
    photoMemorySnapshotParser,
    { signal, expectedContext },
  );
}

export async function updatePhotoMemorySettings(
  update: PhotoMemorySettingsUpdate,
  characterId = "default",
  signal?: AbortSignal,
): Promise<PhotoMemorySettings> {
  const expectedContext = await readRuntimeRequestContext();
  const query = await photoQuery(characterId);
  return requestRuntime(
    `/v1/photo-memory/settings?${query.toString()}`,
    photoMemorySettingsParser,
    {
      method: "PUT",
      body: JSON.stringify(update),
      signal,
      expectedContext,
    },
  );
}

export async function deleteSavedPhoto(
  photoId: string,
  characterId = "default",
  signal?: AbortSignal,
): Promise<PhotoMemoryDeleteResult> {
  const expectedContext = await readRuntimeRequestContext();
  const query = await photoQuery(characterId);
  return requestRuntime(
    `/v1/photo-memory/${encodeURIComponent(photoId)}?${query.toString()}`,
    photoMemoryDeleteResultParser,
    {
      method: "DELETE",
      signal,
      expectedContext,
    },
  );
}

export interface FetchPhotoImageOptions {
  characterId?: string;
  signal?: AbortSignal;
  timeoutMs?: number;
}

export { LIBRARY_IMAGE_LIMIT as MAX_PHOTO_IMAGE_BYTE_SIZE } from "./http";

/**
 * Fetches the binary image for a saved photo using authenticated Bearer token (never query params)
 * and returns an object URL. The caller is responsible for revoking the returned URL.
 */
export async function fetchPhotoImageUrl(
  photoId: string,
  options: FetchPhotoImageOptions = {},
): Promise<string> {
  options.signal?.throwIfAborted();
  const context = await readRuntimeRequestContext();
  options.signal?.throwIfAborted();
  const query = await photoQuery(options.characterId ?? "default");
  return requestLibraryImage(
    context,
    `/v1/photo-memory/${encodeURIComponent(photoId)}/image?${query.toString()}`,
    "photo",
    options.signal,
    options.timeoutMs,
  );
}

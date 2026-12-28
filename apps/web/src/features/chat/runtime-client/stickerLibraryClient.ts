import {
  parseStickerLibraryDeleteResult,
  parseStickerLibrarySettings,
  parseStickerLibrarySnapshot,
  parseStickerUsageHistory,
  type StickerUsageHistory,
  type StickerUsageRecord,
  type LearnedSticker,
  type StickerLibraryDeleteResult,
  type StickerLibrarySettings,
  type StickerLibrarySettingsUpdate,
  type StickerLibrarySnapshot,
} from "@chatwaifu/protocol";

import { requestLibraryImage, requestRuntime, runtimeParser } from "./http";
import { readRuntimeRequestContext } from "../runtimeEndpoint";

export type {
  StickerUsageHistory,
  StickerUsageRecord,
  LearnedSticker,
  StickerLibraryDeleteResult,
  StickerLibrarySettings,
  StickerLibrarySettingsUpdate,
  StickerLibrarySnapshot,
};

export type StickerGroupScope = { routeId: string; sceneId: string };

function libraryQuery(characterId: string, groupScope?: StickerGroupScope) {
  const query = new URLSearchParams({ character_id: characterId });
  if (groupScope) {
    query.set("group_route_id", groupScope.routeId);
    query.set("group_scene_id", groupScope.sceneId);
  }
  return query;
}

const stickerLibrarySnapshotParser = runtimeParser(parseStickerLibrarySnapshot);
const stickerLibrarySettingsParser = runtimeParser(parseStickerLibrarySettings);
const stickerLibraryDeleteResultParser = runtimeParser(
  parseStickerLibraryDeleteResult,
);

export async function getStickerLibrary(
  characterId = "default",
  signal?: AbortSignal,
  groupScope?: StickerGroupScope,
): Promise<StickerLibrarySnapshot> {
  const query = libraryQuery(characterId, groupScope);
  const expectedContext = await readRuntimeRequestContext();
  return requestRuntime(
    `/v1/sticker-library?${query.toString()}`,
    stickerLibrarySnapshotParser,
    { signal, expectedContext },
  );
}

export async function updateStickerLibrarySettings(
  update: StickerLibrarySettingsUpdate,
  characterId = "default",
  signal?: AbortSignal,
  groupScope?: StickerGroupScope,
): Promise<StickerLibrarySettings> {
  const query = libraryQuery(characterId, groupScope);
  const expectedContext = await readRuntimeRequestContext();
  return requestRuntime(
    `/v1/sticker-library/settings?${query.toString()}`,
    stickerLibrarySettingsParser,
    {
      method: "PUT",
      body: JSON.stringify(update),
      signal,
      expectedContext,
    },
  );
}

export async function deleteLearnedSticker(
  stickerId: string,
  characterId = "default",
  signal?: AbortSignal,
  groupScope?: StickerGroupScope,
): Promise<StickerLibraryDeleteResult> {
  const query = libraryQuery(characterId, groupScope);
  const expectedContext = await readRuntimeRequestContext();
  return requestRuntime(
    `/v1/sticker-library/${encodeURIComponent(stickerId)}?${query.toString()}`,
    stickerLibraryDeleteResultParser,
    {
      method: "DELETE",
      signal,
      expectedContext,
    },
  );
}

export interface FetchStickerImageOptions {
  characterId?: string;
  groupScope?: StickerGroupScope;
  signal?: AbortSignal;
  timeoutMs?: number;
}

export { LIBRARY_IMAGE_LIMIT as MAX_STICKER_IMAGE_BYTE_SIZE } from "./http";

/**
 * Fetches the binary PNG for a learned sticker using authenticated Bearer token (never query params)
 * and returns an object URL. The caller is responsible for revoking the returned URL.
 */
export async function fetchStickerImageUrl(
  stickerId: string,
  options: FetchStickerImageOptions = {},
): Promise<string> {
  options.signal?.throwIfAborted();
  const context = await readRuntimeRequestContext();
  options.signal?.throwIfAborted();
  const query = libraryQuery(
    options.characterId ?? "default",
    options.groupScope,
  );
  return requestLibraryImage(
    context,
    `/v1/sticker-library/${encodeURIComponent(stickerId)}/image?${query.toString()}`,
    "sticker",
    options.signal,
    options.timeoutMs,
  );
}

export async function getStickerUsage(
  characterId = "default",
  signal?: AbortSignal,
  groupScope?: StickerGroupScope,
): Promise<StickerUsageHistory> {
  const query = libraryQuery(characterId, groupScope);
  const expectedContext = await readRuntimeRequestContext();
  return requestRuntime(
    `/v1/sticker-library/usage?${query.toString()}`,
    runtimeParser(parseStickerUsageHistory),
    { signal, expectedContext },
  );
}

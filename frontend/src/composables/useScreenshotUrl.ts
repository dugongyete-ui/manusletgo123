import { ref, watch } from 'vue';
import { getFileDownloadUrl, FileInfo } from '@/api/file';
import { API_CONFIG } from '@/api/client';

/**
 * Resolve a screenshot reference (GridFS file id, absolute API path, or full
 * URL) into a displayable image URL — with graceful degradation.
 *
 * Why this exists: browser screenshots are transient panel previews. The
 * backend keeps only a handful of the newest ones per session and deletes
 * older files (512 MB Atlas free-tier guard). Older timeline steps therefore
 * reference files that no longer exist. Without this composable the UI
 * rendered `<img src="<raw ObjectId>">` — a guaranteed broken-image icon —
 * or showed "Loading browser…" forever when the capture itself failed
 * (screenshot="" in the event).
 *
 * States:
 *  - imageUrl set     → render the <img>
 *  - unavailable=true → screenshot referenced but unresolvable (deleted /
 *                       expired / API failure) → show the placeholder card
 *  - neither          → no screenshot captured yet → keep the loading hint
 */
export function useScreenshotUrl(screenshotIdSource: () => string | undefined | null) {
  const imageUrl = ref('');
  const unavailable = ref(false);
  const loading = ref(false);

  // PERF: cache signed URL per screenshot id — the watch re-fires on any
  // toolContent update and on component re-mount; avoid re-fetching.
  const cache = new Map<string, string>();

  watch(
    screenshotIdSource,
    async (screenshotId) => {
      if (!screenshotId) {
        imageUrl.value = '';
        unavailable.value = false;
        loading.value = false;
        return;
      }
      const cached = cache.get(screenshotId);
      if (cached) {
        imageUrl.value = cached;
        unavailable.value = false;
        loading.value = false;
        return;
      }
      loading.value = true;
      unavailable.value = false;
      try {
        if (screenshotId.startsWith('http')) {
          imageUrl.value = screenshotId;
        } else if (screenshotId.startsWith('/')) {
          imageUrl.value = `${API_CONFIG.host}${screenshotId}`;
        } else {
          const url = await getFileDownloadUrl({ file_id: screenshotId } as FileInfo);
          imageUrl.value = url;
        }
        cache.set(screenshotId, imageUrl.value);
      } catch {
        // Signed-URL creation failed: the file was deleted (retention) or
        // the API errored. NEVER fall back to the raw id — that renders a
        // broken image. Show the dedicated placeholder instead.
        imageUrl.value = '';
        unavailable.value = true;
      } finally {
        loading.value = false;
      }
    },
    { immediate: true },
  );

  /** Attach to <img @error> — the signed URL resolved but the file is gone
   * (404) or the signature expired (401). Flip to the placeholder card. */
  const onImgError = () => {
    imageUrl.value = '';
    unavailable.value = true;
  };

  return { imageUrl, unavailable, loading, onImgError };
}

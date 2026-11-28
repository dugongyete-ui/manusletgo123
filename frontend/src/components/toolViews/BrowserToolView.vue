<template>
  <div
    class="h-[36px] flex items-center px-3 w-full bg-[var(--background-gray-main)] border-b border-[var(--border-main)] rounded-t-[12px] shadow-[inset_0px_1px_0px_0px#FFFFFF] dark:shadow-[inset_0px_1px_0px_0px#FFFFFF30]">
    <div class="flex-1 flex items-center justify-center">
      <div class="max-w-[250px] truncate text-[var(--text-tertiary)] text-sm font-medium text-center">
        {{ toolContent?.args?.url || 'Browser' }}
      </div>
    </div>
  </div>
  <div class="flex-1 min-h-0 w-full overflow-y-auto">
    <div class="px-0 py-0 flex flex-col relative h-full">
      <div class="w-full h-full object-cover flex items-center justify-center bg-[var(--fill-white)] relative">
        <div class="w-full h-full">
          <img
            v-if="imageUrl"
            alt="Browser Screenshot"
            class="cursor-pointer w-full"
            referrerpolicy="no-referrer"
            decoding="async"
            loading="lazy"
            :src="imageUrl"
            @error="onImgError"
          />
          <!-- Screenshot referenced but the file is gone (retention keeps only
               the newest previews) or the signed URL expired → clear card
               instead of a broken-image icon. -->
          <div
            v-else-if="unavailable"
            class="w-full h-full flex flex-col items-center justify-center gap-3 text-[var(--text-tertiary)] px-6"
          >
            <ImageOff :size="34" :stroke-width="1.5" />
            <div class="text-sm font-medium text-center">{{ t('Screenshot unavailable') }}</div>
            <div class="text-xs text-center leading-relaxed max-w-[300px]">
              {{ t('Older browser previews are removed to save storage — the newest steps always show a live view.') }}
            </div>
          </div>
          <!-- No screenshot captured (yet) → loading hint -->
          <div
            v-else
            class="w-full h-full flex items-center justify-center text-[var(--text-tertiary)] text-sm"
          >
            <span>{{ $t('Loading browser…') }}</span>
          </div>
        </div>
        <button
          v-if="!isShare"
          @click="takeOver"
          class="absolute right-[10px] bottom-[10px] z-10 min-w-10 h-10 flex items-center justify-center rounded-full bg-[var(--background-white-main)] text-[var(--text-primary)] border border-[var(--border-main)] shadow-[0px_5px_16px_0px_var(--shadow-S),0px_0px_1.25px_0px_var(--shadow-S)] backdrop-blur-3xl cursor-pointer hover:bg-[var(--text-brand)] hover:px-4 hover:text-[var(--text-white)] group transition-width duration-300">
          <TakeOverIcon />
          <span
            class="text-sm max-w-0 overflow-hidden whitespace-nowrap opacity-0 transition-all duration-300 group-hover:max-w-[200px] group-hover:opacity-100 group-hover:ml-1 group-hover:text-[var(--text-white)]">{{ t('Take Over') }}</span>
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ToolContent } from '@/types/message';
import { useI18n } from 'vue-i18n';
import { ImageOff } from 'lucide-vue-next';
import TakeOverIcon from '@/components/icons/TakeOverIcon.vue';
import { eventBus } from '@/utils/eventBus';
import { EVENT_TAKEOVER_START } from '@/constants/event';
import { useScreenshotUrl } from '@/composables/useScreenshotUrl';

const props = defineProps<{
  sessionId: string;
  toolContent: ToolContent;
  live: boolean;
  isShare: boolean;
}>();

const { t } = useI18n();
const { imageUrl, unavailable, onImgError } = useScreenshotUrl(
  () => props.toolContent?.content?.screenshot,
);

const takeOver = () => {
  // Tell every full-screen overlay (tool/file panel) to hide itself so the
  // live VNC is visible IMMEDIATELY — without this the takeover opens
  // BEHIND this panel on phones and the user must dismiss the panel first.
  eventBus.emit(EVENT_TAKEOVER_START);
  window.dispatchEvent(new CustomEvent('takeover', {
    detail: {
      sessionId: props.sessionId,
      active: true
    }
  }));
};
</script>

<style scoped>
</style>

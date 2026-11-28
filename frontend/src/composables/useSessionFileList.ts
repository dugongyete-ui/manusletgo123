import { ref } from 'vue';
import { pushOverlayEntry, releaseOverlayEntry } from '../utils/overlayHistory';

const visible = ref(false);
const shared = ref(false);

export function useSessionFileList() {
    const showSessionFileList = (isShared: boolean = false) => {
        if (visible.value) {
            shared.value = isShared;
            return;
        }
        visible.value = true;
        shared.value = isShared;
        // Push the shared overlay history entry so the phone/browser BACK
        // button closes this panel instead of leaving the chat page entirely.
        // (Reported bug: "klik tools search lalu kembali ke chat" — BACK from
        // this full-screen modal used to land on /chat and the user had to
        // re-open the session, which looked like the chat went blank.)
        pushOverlayEntry();
    }

    const hideSessionFileList = () => {
        if (!visible.value) return;
        visible.value = false;
        // Consume the entry we pushed. No-op when the close was triggered by
        // the phone BACK button (popstate already popped it) or when another
        // overlay released it (e.g. a file panel taking over the screen).
        releaseOverlayEntry();
    }

    return {
        visible,
        shared,
        showSessionFileList,
        hideSessionFileList
    }
}

<script setup>
import { computed, onMounted, ref, watch } from "vue";
import { storeToRefs } from "pinia";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";
import { useFamiliesStore } from "@/stores/families";
import { toast } from "@/composables/useToasts";
import Modal from "./Modal.vue";

// Create a named group room spanning 3+ families. The creator's family is
// pre-checked and locked in (the server enforces this too); the save button
// unlocks once two more families are picked and the name validates.
const props = defineProps({ open: { type: Boolean, default: false } });
const emit = defineEmits(["update:open", "created"]);

const auth = useAuthStore();
const chat = useChatStore();
const familiesStore = useFamiliesStore();
const { families } = storeToRefs(familiesStore);
const { me } = storeToRefs(auth);

// Mirrors the server's GROUP_ROOM_NAME_RE.
const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9 &''.!?-]{1,38}[A-Za-z0-9!?]$/;

const name = ref("");
const selected = ref([]);
const saving = ref(false);

const myFamilyId = computed(() => me.value?.family_id ?? null);
const nameValid = computed(() => NAME_RE.test(name.value.trim()));
const remaining = computed(() => Math.max(0, 3 - selected.value.length));
const canSave = computed(() => nameValid.value && remaining.value === 0);

function reset() {
  name.value = "";
  selected.value = myFamilyId.value ? [myFamilyId.value] : [];
  if (!families.value.length) familiesStore.load().catch(() => {});
}

watch(() => props.open, (open) => {
  if (open) reset();
});
onMounted(() => {
  if (!families.value.length) familiesStore.load().catch(() => {});
});

function toggle(id) {
  if (id === myFamilyId.value) return; // your family is always a member
  const i = selected.value.indexOf(id);
  if (i >= 0) selected.value.splice(i, 1);
  else selected.value.push(id);
}

async function save() {
  if (!canSave.value || saving.value) return;
  saving.value = true;
  try {
    const room = await chat.createGroupRoom(name.value.trim(), selected.value);
    emit("update:open", false);
    emit("created", room);
    toast(`Room "${room.name}" created`, "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <Modal :open="open" title="Create a group room" :max-width="460" @update:open="emit('update:open', $event)">
    <div class="new-room">
      <label>Room name
        <input v-model="name" maxlength="40" placeholder="e.g. Picnic Planning Crew" />
      </label>
      <p class="hint">3-40 characters: letters, numbers, spaces, and ' &amp; . - ? ! only.</p>

      <div class="family-list">
        <label
          v-for="f in families"
          :key="f.id"
          class="family-row"
          :class="{ self: f.id === myFamilyId }"
        >
          <input
            type="checkbox"
            :checked="f.id === myFamilyId || selected.includes(f.id)"
            :disabled="f.id === myFamilyId"
            @change="toggle(f.id)"
          />
          <span class="family-name">{{ f.name }}</span>
          <span v-if="f.id === myFamilyId" class="self-tag">your family</span>
        </label>
        <p v-if="!families.length" class="hint">No families to invite yet.</p>
      </div>

      <p class="hint">
        <template v-if="remaining > 0">Pick at least {{ remaining }} more {{ remaining === 1 ? "family" : "families" }}.</template>
        <template v-else>{{ selected.length }} families selected — ready.</template>
      </p>

      <button class="btn" :disabled="!canSave || saving" @click="save">
        {{ saving ? "Creating…" : "Create room" }}
      </button>
    </div>
  </Modal>
</template>

<style scoped>
.new-room {
  display: flex;
  flex-direction: column;
  gap: 10px;
  width: 100%;
}
.new-room label {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  color: var(--text-muted);
  font-weight: 500;
}
.hint { color: var(--text-muted); font-size: 12px; margin: 0; }
.family-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 220px;
  overflow-y: auto;
  padding: 10px;
  background: var(--bg-hover);
  border-radius: var(--radius-sm);
}
.family-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--text);
  font-weight: 400;
  cursor: pointer;
}
.family-row.self { opacity: 0.75; cursor: default; }
.self-tag {
  color: var(--text-muted);
  font-size: 11px;
  background: var(--bg);
  padding: 1px 8px;
  border-radius: 8px;
}
</style>

<template>
  <div>
    <BaseCardSectionTitle :title="$t('glossary.title')" />
    <p class="text-body-2 text-medium-emphasis mb-2">
      {{ $t("glossary.description") }}
    </p>
    <p class="text-caption text-medium-emphasis mb-4 d-flex align-center">
      <v-icon size="small" class="me-1">{{ $globals.icons.informationOutline }}</v-icon>
      {{ $t("glossary.scope-hint") }}
      <span v-if="version > 0" class="ms-2 font-weight-medium">
        ({{ $t("glossary.version", { version }) }})
      </span>
    </p>

    <v-skeleton-loader v-if="loading" type="article" />

    <template v-else>
      <div v-if="entries.length === 0" class="text-medium-emphasis text-body-2 mb-4">
        {{ $t("glossary.empty") }}
      </div>

      <div v-for="(entry, index) in entries" :key="index" class="glossary-row mb-3">
        <v-row dense align="center">
          <v-col cols="12" md="4">
            <v-text-field
              v-model="entry.sourceTerm"
              :label="$t('glossary.source-term')"
              variant="outlined"
              density="compact"
              hide-details
              :disabled="saving"
              :error="entryErrors[index]?.sourceTerm"
            />
          </v-col>
          <v-col cols="12" md="4">
            <v-text-field
              v-model="entry.targetTerm"
              :label="$t('glossary.target-term')"
              variant="outlined"
              density="compact"
              hide-details
              :disabled="saving"
              :error="entryErrors[index]?.targetTerm"
            />
          </v-col>
          <v-col cols="10" md="3">
            <v-text-field
              v-model="entry.language"
              :label="$t('glossary.language')"
              :hint="$t('glossary.language-hint')"
              persistent-hint
              variant="outlined"
              density="compact"
              hide-details
              :disabled="saving"
            />
          </v-col>
          <v-col cols="2" md="1" class="d-flex justify-end">
            <v-btn
              icon
              variant="text"
              :disabled="saving"
              :aria-label="$t('glossary.remove-entry')"
              @click="removeEntry(index)"
            >
              <v-icon>{{ $globals.icons.delete }}</v-icon>
            </v-btn>
          </v-col>
        </v-row>
        <v-text-field
          v-model="entry.note"
          :label="$t('glossary.note')"
          variant="outlined"
          density="compact"
          hide-details
          class="mt-1"
          :disabled="saving"
        />
      </div>

      <div class="d-flex flex-wrap align-center ga-2 mt-2">
        <BaseButton :icon="$globals.icons.create" variant="tonal" :disabled="saving" @click="addEntry">
          {{ $t("glossary.add-entry") }}
        </BaseButton>
        <BaseButton color="primary" :loading="saving" :disabled="saving" @click="handleSave">
          {{ $t("glossary.save") }}
        </BaseButton>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import type { GlossaryEntryCreate } from "~/lib/api/types/household";
import { useUserApi } from "~/composables/api";
import { alert } from "~/composables/use-toast";

const i18n = useI18n();
const api = useUserApi();

type EditableEntry = GlossaryEntryCreate & { note?: string | null };

const loading = ref(true);
const saving = ref(false);
const version = ref(0);
const entries = ref<EditableEntry[]>([]);
const entryErrors = ref<Record<number, { sourceTerm?: boolean; targetTerm?: boolean }>>({});

function blankEntry(): EditableEntry {
  return { sourceTerm: "", targetTerm: "", language: "", note: null };
}

function addEntry() {
  entries.value.push(blankEntry());
}

function removeEntry(index: number) {
  entries.value.splice(index, 1);
  delete entryErrors.value[index];
}

async function loadGlossary() {
  loading.value = true;
  try {
    const { data } = await api.households.getGlossary();
    version.value = data.version;
    entries.value = (data.entries as EditableEntry[]).map((entry) => ({
      sourceTerm: entry.sourceTerm,
      targetTerm: entry.targetTerm,
      language: entry.language ?? "",
      note: entry.note ?? null,
    }));
  }
  catch {
    alert.error(i18n.t("glossary.load-failed"));
  }
  finally {
    loading.value = false;
  }
}

function validate(): boolean {
  entryErrors.value = {};
  let valid = true;
  const seen = new Set<string>();

  entries.value.forEach((entry, index) => {
    const sourceTerm = entry.sourceTerm.trim();
    const targetTerm = entry.targetTerm.trim();
    const errors: { sourceTerm?: boolean; targetTerm?: boolean } = {};

    if (!sourceTerm) {
      errors.sourceTerm = true;
      valid = false;
    }
    if (!targetTerm) {
      errors.targetTerm = true;
      valid = false;
    }

    const key = `${sourceTerm.casefold()}::${(entry.language ?? "").trim().toLowerCase()}`;
    if (sourceTerm && seen.has(key)) {
      errors.sourceTerm = true;
      valid = false;
    }
    seen.add(key);

    if (Object.keys(errors).length > 0) {
      entryErrors.value[index] = errors;
    }

    entry.sourceTerm = sourceTerm;
    entry.targetTerm = targetTerm;
    entry.language = (entry.language ?? "").trim().toLowerCase().replace(/_/g, "-");
    entry.note = entry.note?.trim() || null;
  });

  return valid;
}

async function handleSave() {
  if (saving.value || !validate()) {
    return;
  }

  saving.value = true;
  try {
    const { data } = await api.households.saveGlossary({ entries: entries.value });
    version.value = data.version;
    entries.value = (data.entries as EditableEntry[]).map((entry) => ({
      sourceTerm: entry.sourceTerm,
      targetTerm: entry.targetTerm,
      language: entry.language ?? "",
      note: entry.note ?? null,
    }));
    entryErrors.value = {};
    alert.success(i18n.t("glossary.saved"));
  }
  catch {
    alert.error(i18n.t("glossary.save-failed"));
  }
  finally {
    saving.value = false;
  }
}

onMounted(loadGlossary);
</script>

<style scoped>
.glossary-row :deep(.v-field__hint) {
  font-size: 0.65rem;
}
</style>

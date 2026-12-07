<template>
  <v-card>
    <v-card-title class="headline">
      {{ $t("meal-plan.ingredient-exclusions") }}
    </v-card-title>
    <v-divider class="mx-2" />
    <v-card-text>
      <p class="text-body-2 text-medium-emphasis">
        {{ $t("meal-plan.ingredient-exclusions-description") }}
      </p>

      <v-autocomplete
        v-model="selectedFoods"
        :items="availableFoods"
        :label="$t('meal-plan.ingredient-exclusions-select-food')"
        item-title="name"
        item-value="id"
        chips
        closable-chips
        multiple
        return-object
        auto-select-first
        variant="outlined"
        :prepend-inner-icon="$globals.icons.foods"
        :loading="loading"
      />

      <div class="d-flex justify-end mt-3">
        <BaseButton
          create
          :text="$t('meal-plan.ingredient-exclusions-add')"
          :disabled="!selectedFoods.length || saving"
          :loading="saving"
          @click="addExclusions"
        />
      </div>

      <v-divider class="my-4" />

      <div v-if="excludedFoods.length">
        <v-chip
          v-for="food in excludedFoods"
          :key="food.id"
          class="ma-1"
          color="accent"
          variant="flat"
          label
          :text="food.name"
          closable
          :disabled="saving"
          @click:close="removeExclusion(food.id)"
        />
      </div>
      <v-alert
        v-else
        type="info"
        variant="tonal"
        :text="$t('meal-plan.ingredient-exclusions-empty')"
      />
    </v-card-text>
  </v-card>
</template>

<script setup lang="ts">
import { useUserApi } from "~/composables/api";
import type { IngredientFoodOut, IngredientFoodSummary } from "~/lib/api/types/recipe";

const api = useUserApi();

const loading = ref(false);
const saving = ref(false);
const allFoods = ref<IngredientFoodOut[]>([]);
const excludedFoods = ref<IngredientFoodSummary[]>([]);
const selectedFoods = ref<IngredientFoodOut[]>([]);

const excludedIds = computed(() => new Set(excludedFoods.value.map(food => food.id)));

const availableFoods = computed(() => allFoods.value.filter(food => !excludedIds.value.has(food.id)));

async function refresh() {
  loading.value = true;
  try {
    const [foodsResponse, exclusionsResponse] = await Promise.all([
      api.foods.getAll(1, -1),
      api.households.getIngredientExclusions(),
    ]);
    allFoods.value = foodsResponse.data?.items ?? [];
    excludedFoods.value = exclusionsResponse.data?.excludedFoods ?? [];
  }
  finally {
    loading.value = false;
  }
}

async function addExclusions() {
  if (!selectedFoods.value.length) {
    return;
  }

  saving.value = true;
  try {
    const { data } = await api.households.addIngredientExclusions({
      foodIds: selectedFoods.value.map(food => food.id),
    });
    if (data) {
      excludedFoods.value = data.excludedFoods;
    }
    selectedFoods.value = [];
  }
  finally {
    saving.value = false;
  }
}

async function removeExclusion(foodId: string) {
  saving.value = true;
  try {
    const { data } = await api.households.deleteIngredientExclusion(foodId);
    if (data) {
      excludedFoods.value = data.excludedFoods;
    }
  }
  finally {
    saving.value = false;
  }
}

onMounted(refresh);

defineExpose({ refresh });
</script>

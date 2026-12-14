<template>
  <div class="flex flex-col items-start gap-2">
    <p class="text-muted text-sm">{{ props.message }}</p>
    <button type="button" class="btn-secondary h-8 text-xs" @click="emit('retry')">
      <UIcon name="i-lucide-refresh-cw" class="mr-1 h-3.5 w-3.5" />
      Réessayer
    </button>
  </div>
</template>

<script lang="ts" setup>
import type { EmitFn } from 'vue'
import type { AssistantLoadFailureEmits, AssistantLoadFailureProps } from '../../types/AssistantLoadFailure'

const props: AssistantLoadFailureProps = defineProps({
  message: {
    type: String,
    required: true,
  },
})

const emit: EmitFn<AssistantLoadFailureEmits> = defineEmits<AssistantLoadFailureEmits>()
</script>

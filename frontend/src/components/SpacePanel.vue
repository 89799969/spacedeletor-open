<script setup>
import SpaceExplorer from './SpaceExplorer.vue';

defineProps({
  workspaceApi: {
    type: Object,
    default: null,
  },
});
</script>

<template>
  <SpaceExplorer :workspace-api="workspaceApi" />
</template>

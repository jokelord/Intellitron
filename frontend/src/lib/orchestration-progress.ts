import type { AgentStep } from './api.ts';

export function mergeOrchestrationProgress(steps: AgentStep[], event: AgentStep): AgentStep[] {
  // Journals predating plan IDs only contain updates to the most recent plan.
  const index = steps.findLastIndex((step) => step.orchestration_type === 'plan'
    && (!event.orchestration_id || step.orchestration_id === event.orchestration_id));
  if (index < 0) return steps;
  const plan = steps[index];
  const update = event.orchestration_update;
  let updated: AgentStep;
  if (event.orchestration_type === 'update' && update && plan.stages) {
    updated = { ...plan, stages: plan.stages.map((stage) => ({
      ...stage,
      tools: stage.tools.map((tool) => tool.call_id === update.call_id ? { ...tool, ...update } : tool),
    })) };
  } else if (event.orchestration_type === 'done' && event.orchestration_summary) {
    updated = { ...plan, orchestration_summary: event.orchestration_summary };
  } else {
    return steps;
  }
  return [...steps.slice(0, index), updated, ...steps.slice(index + 1)];
}

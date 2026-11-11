/** Display attribution from existing gateway arguments/results without changing call identity. */
function readObject(value: unknown): Record<string, unknown> | null {
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch {
      return null;
    }
  }
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

export function getAgentToolDisplayName(
  name: string | undefined,
  input?: unknown,
  result?: unknown,
): string | undefined {
  if (name === 'call_mcp_tool') {
    const args = readObject(input);
    if (typeof args?.server === 'string' && args.server && typeof args.name === 'string' && args.name) {
      return `${args.server}/${args.name}`;
    }
  }
  // Observation metadata names the actual target; target structuredContent stays untouched.
  if (name === 'call_mcp_tool' || name === undefined) {
    const observation = readObject(result);
    const server = observation?.server ?? observation?.server_name;
    const tool = observation?.name ?? observation?.tool_name;
    if (typeof server === 'string' && server && typeof tool === 'string' && tool) {
      return `${server}/${tool}`;
    }
  }
  return name;
}

export type ChatMessageRole = "user" | "assistant";

export function getChatMessageBubbleWidthClass(role: ChatMessageRole): string {
  return role === "assistant" ? "min-w-0 w-full" : "min-w-0 max-w-[80%]";
}

// Pi supplies a cloned transcript before each request. Only project text that
// remains available verbatim in this same request. Never replay or skip a tool.
export function compact(messages) {
  const calls = new Map();
  const seen = new Map();
  const written = new Map();
  return messages.map((message) => {
    if (message.role === "user") {
      calls.clear();
      written.clear();
      seen.clear();
    }
    if (message.role === "assistant" && Array.isArray(message.content)) {
      for (const part of message.content) {
        if (part.type === "toolCall") calls.set(part.id, part);
      }
    }
    if (message.role !== "toolResult") return message;
    const call = calls.get(message.toolCallId);
    if (!call || call.name !== message.toolName) return message;
    const args = call.arguments;
    if (call.name === "write" || call.name === "edit") {
      // Paths can alias. Invalidate even after an error or a partial edit.
      written.clear();
      seen.clear();
      if (call.name === "write" && message.isError === false && typeof args?.path === "string"
          && typeof args.content === "string") written.set(args.path, args.content);
      return message;
    }
    if (!["read", "grep", "find", "ls"].includes(call.name) || message.isError !== false
        || message.content?.length !== 1 || message.content[0].type !== "text"
        || message.structuredContent != null || message.details?.truncation) return message;
    const text = message.content[0].text;
    if (typeof text !== "string" || text.length < 256) return message;
    const key = JSON.stringify([call.name, args]);
    const echo = call.name === "read" && args?.offset == null && args?.limit == null
      && written.get(args?.path) === text;
    if (!echo && seen.get(key) !== text) {
      seen.set(key, text);
      return message;
    }
    const note = echo ? "[Read verified. Text identical to preceding write content.]"
                      : "[Identical result for the same tool and arguments above.]";
    return { ...message, content: [{ type: "text", text: note }] };
  });
}

export default function (pi) {
  // Opt in only for an operator-confirmed llama.cpp endpoint. No shared slots
  // or cache keys, and never override the provider's explicit preference.
  if (process.env.PAW_LLAMA_CPP_CACHE_PROMPT === "1") {
    pi.on("before_provider_request", ({ payload }) => {
      if (Array.isArray(payload?.messages) && !("cache_prompt" in payload)) {
        return { ...payload, cache_prompt: true };
      }
    });
  }
  pi.on("context", ({ messages }) => ({ messages: compact(messages) }));
}

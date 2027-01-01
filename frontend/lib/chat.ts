import { callApi } from "@/lib/api";

const POLL_MS = 2000;

export type Message = {
  role: "user" | "assistant";
  content: string; // empty when the agent only used tools
  tools_used?: string[];
};

type StartedRun = { run_id: string; chat_id: string };

type Run = {
  status: "running" | "done" | "failed" | "interrupted" | "cancelled";
  message?: string; // why there is no answer, for every end but "done"
};

type SavedMessage = Message & { seq: number };

type MessagePage = { messages: SavedMessage[]; has_more: boolean };

// Sends a message and returns at once, before there is an answer. Without a chatId the backend starts a new chat.
// `interrupt`: if the chat is still working on an answer, that one stops and this message takes over.
export async function startRun(prompt: string, chatId?: string): Promise<StartedRun> {
  return callApi<StartedRun>("POST", "/v1/runs", { prompt, chat_id: chatId, interrupt: true });
}

// Asks every 2 seconds until the run ends. It always ends: the backend fails a run that takes too long.
export async function waitForRun(runId: string): Promise<Run> {
  let run = await callApi<Run>("GET", `/v1/runs/${runId}`);
  while (run.status === "running") {
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    run = await callApi<Run>("GET", `/v1/runs/${runId}`);
  }
  return run;
}

export async function cancelRun(runId: string): Promise<void> {
  await callApi("POST", `/v1/runs/${runId}/cancel`);
}

// Every message of a chat, oldest first. The backend gives at most 200 at a time.
export async function loadMessages(chatId: string): Promise<Message[]> {
  const messages: Message[] = [];
  let after = 0;
  let hasMore = true;
  while (hasMore) {
    const page = await callApi<MessagePage>("GET", `/v1/chats/${chatId}/messages?after=${after}&limit=200`);
    messages.push(...page.messages);
    after = page.messages.at(-1)?.seq ?? after;
    hasMore = page.has_more;
  }
  return messages;
}

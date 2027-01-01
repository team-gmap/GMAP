import { callApi } from "@/lib/api";

const POLL_MS = 2000;

type StartedRun = { run_id: string; chat_id: string };

type Run = {
  chat_id: string;
  status: "running" | "done" | "failed" | "interrupted" | "cancelled";
  reply_seq?: number; // where the answer is in the chat, once the status is "done"
  message?: string; // why there is no answer, for every other end
};

type MessagePage = { messages: { content: string }[] };

// Sends a message and returns at once, before there is an answer. Without a chatId the backend starts a new chat.
export async function startRun(prompt: string, chatId?: string): Promise<StartedRun> {
  return callApi<StartedRun>("POST", "/v1/runs", { prompt, chat_id: chatId });
}

// Asks every 2 seconds until the run ends. It always ends: the backend fails a run that takes too long.
export async function waitForAnswer(runId: string): Promise<string> {
  let run = await callApi<Run>("GET", `/v1/runs/${runId}`);
  while (run.status === "running") {
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    run = await callApi<Run>("GET", `/v1/runs/${runId}`);
  }

  if (run.status !== "done") {
    throw new Error(run.message ?? `The run was ${run.status}.`);
  }

  // "after" means later than that number, so one less gives the answer itself.
  const after = run.reply_seq! - 1;
  const page = await callApi<MessagePage>("GET", `/v1/chats/${run.chat_id}/messages?after=${after}&limit=1`);
  return page.messages[0].content;
}

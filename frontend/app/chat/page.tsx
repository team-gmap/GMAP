"use client";

import { type SubmitEvent, Suspense, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { cancelRun, loadMessages, type Message, startRun, waitForRun } from "@/lib/chat";

type PageState =
  | { status: "loading" }
  | { status: "ready" }
  | { status: "sending" } // the backend has not given the run an id yet
  | { status: "thinking"; runId: string }
  | { status: "stopping" }
  | { status: "error"; message: string };

// Next.js needs Suspense around anything that reads the address, or the build fails.
export default function ChatPage() {
  return (
    <Suspense>
      <Chat />
    </Suspense>
  );
}

function Chat() {
  const chatId = useSearchParams().get("id") ?? undefined; // /chat?id=..., or just /chat for a new chat
  const [messages, setMessages] = useState<Message[]>([]);
  const [text, setText] = useState("");
  const [page, setPage] = useState<PageState>({ status: chatId ? "loading" : "ready" });
  const latestRunId = useRef<string>(undefined); // the run this page is waiting for
  const bottom = useRef<HTMLDivElement>(null);

  // 1. Show the earlier messages when an old chat is opened.
  useEffect(() => {
    async function loadChat(id: string) {
      try {
        const saved = await loadMessages(id);
        setMessages(saved);
        setPage({ status: "ready" });
      } catch (error) {
        setPage({ status: "error", message: (error as Error).message });
      }
    }
    // With a run, this page has just started the chat itself and already shows it.
    if (chatId && !latestRunId.current) {
      loadChat(chatId);
    }
  }, [chatId]);

  // 2. Keep the newest message in view.
  useEffect(() => {
    bottom.current?.scrollIntoView();
  }, [messages, page]);

  // 3. Send a message. This also works while an answer is being written: the new message takes over.
  async function handleSend(event: SubmitEvent) {
    event.preventDefault(); // otherwise the browser reloads the page

    latestRunId.current = undefined;
    setMessages((old) => [...old, { role: "user", content: text }]);
    setText("");
    setPage({ status: "sending" });

    try {
      const run = await startRun(text, chatId);
      latestRunId.current = run.run_id;
      // Put a new chat's id in the address, so that a refresh opens it. Not if the user has already left.
      const stillOnNewChat = window.location.pathname === "/chat" && window.location.search === "";
      if (stillOnNewChat) {
        window.history.replaceState(null, "", `/chat?id=${run.chat_id}`);
      }
      setPage({ status: "thinking", runId: run.run_id });

      const ended = await waitForRun(run.run_id);
      const saved = await loadMessages(run.chat_id);
      if (latestRunId.current !== run.run_id) {
        return; // a newer message took over, and its own handleSend updates the page
      }
      setMessages(saved);
      if (ended.status === "done") {
        setPage({ status: "ready" });
      } else {
        setPage({ status: "error", message: ended.message ?? `The run was ${ended.status}.` });
      }
    } catch (error) {
      setPage({ status: "error", message: (error as Error).message });
    }
  }

  // 4. Stop the answer. handleSend is still waiting for the run, so it sees the end and updates the page.
  async function handleStop(runId: string) {
    setPage({ status: "stopping" });
    try {
      await cancelRun(runId);
    } catch (error) {
      setPage({ status: "error", message: (error as Error).message });
    }
  }

  return (
    <main className="flex h-dvh flex-col gap-2 p-4">
      <Link href="/" className="underline">Back</Link>

      <div className="flex flex-1 flex-col gap-2 overflow-y-auto">
        {messages.map((message, index) => (
          <div key={index} className="wrap-anywhere whitespace-pre-wrap">
            <b>{message.role === "user" ? "You" : "GMAP"}:</b> {message.content}
            {message.tools_used && <i>(used {message.tools_used.join(", ")})</i>}
          </div>
        ))}
        {page.status === "loading" && <p>Loading...</p>}
        {(page.status === "sending" || page.status === "thinking") && <p>Thinking...</p>}
        {page.status === "stopping" && <p>Stopping...</p>}
        {page.status === "error" && <p className="text-red-600">{page.message}</p>}
        <div ref={bottom} />
      </div>

      <form onSubmit={handleSend} className="flex gap-2">
        <input
          value={text}
          onChange={(event) => setText(event.target.value)}
          placeholder="Message"
          required
          className="min-w-0 flex-1 border p-3"
        />
        {page.status === "thinking" && (
          <button type="button" onClick={() => handleStop(page.runId)} className="border p-3">Stop</button>
        )}
        <button disabled={page.status === "loading" || page.status === "sending"} className="border p-3">Send</button>
      </form>
    </main>
  );
}

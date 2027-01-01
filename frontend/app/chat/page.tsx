"use client";

import { type SubmitEvent, useState } from "react";
import Link from "next/link";
import { startRun, waitForAnswer } from "@/lib/chat";

type Message = { role: "user" | "assistant"; content: string };

type PageState =
  | { status: "ready" }
  | { status: "thinking" }
  | { status: "error"; message: string };

export default function ChatPage() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [chatId, setChatId] = useState<string>(); // undefined until the first message is sent
  const [text, setText] = useState("");
  const [page, setPage] = useState<PageState>({ status: "ready" });

  async function handleSend(event: SubmitEvent) {
    event.preventDefault(); // otherwise the browser reloads the page

    setMessages((old) => [...old, { role: "user", content: text }]);
    setText("");
    setPage({ status: "thinking" });

    try {
      const run = await startRun(text, chatId);
      setChatId(run.chat_id);
      const answer = await waitForAnswer(run.run_id);
      setMessages((old) => [...old, { role: "assistant", content: answer }]);
      setPage({ status: "ready" });
    } catch (error) {
      setPage({ status: "error", message: (error as Error).message });
    }
  }

  return (
    <main className="flex max-w-xl flex-col gap-2 p-8">
      <h1>Chat</h1>
      {messages.map((message, index) => (
        <p key={index} className="whitespace-pre-wrap">
          <b>{message.role === "user" ? "You" : "GMAP"}:</b> {message.content}
        </p>
      ))}
      {page.status === "thinking" && <p>Thinking...</p>}
      {page.status === "error" && <p className="text-red-600">{page.message}</p>}
      <form onSubmit={handleSend} className="flex gap-2">
        <input
          value={text}
          onChange={(event) => setText(event.target.value)}
          placeholder="Message"
          required
          className="flex-1 border p-2"
        />
        <button disabled={page.status === "thinking"} className="border p-2">Send</button>
      </form>
      <Link href="/" className="underline">Back</Link>
    </main>
  );
}

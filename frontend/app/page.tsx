"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { signOut } from "aws-amplify/auth";
import { callApi } from "@/lib/api";
import { getIdToken } from "@/lib/auth";

type Chat = { chat_id: string; title: string };

type ChatList = {
  chats: Chat[];
};

// Everything the page can be doing. Only "ready" has chats and only "error" has a message.
type PageState =
  | { status: "checkingSignIn" }
  | { status: "loadingChats" }
  | { status: "ready"; chats: Chat[] }
  | { status: "error"; message: string };

export default function HomePage() {
  const router = useRouter();
  // 1. one state for the whole page
  const [page, setPage] = useState<PageState>({ status: "checkingSignIn" });

  // 2. check if the user is signed in, then load the chats
  // Runs once when the page opens.
  useEffect(() => {
    async function loadPage() {
      const token = await getIdToken();
      if (!token) {
        router.replace("/login");
        return;
      }
      setPage({ status: "loadingChats" });

      try {
        const data = await callApi<ChatList>("GET", "/v1/chats?limit=100");
        setPage({ status: "ready", chats: data.chats });
      } catch (error) {
        setPage({ status: "error", message: (error as Error).message });
      }
    }
    loadPage();
  }, [router]);

  async function handleSignOut() {
    await signOut();
    router.replace("/login");
  }

  if (page.status === "checkingSignIn") {
    return <p className="p-4">Loading...</p>;
  }

  return (
    <main className="flex flex-col items-start gap-2 p-4">
      <h1>GMAP</h1>
      <Link href="/chat" className="border p-3">New chat</Link>
      {page.status === "loadingChats" && <p>Loading chats...</p>}
      {page.status === "ready" && page.chats.map((chat) => (
        <Link key={chat.chat_id} href={`/chat?id=${chat.chat_id}`} className="w-full truncate border p-3">
          {chat.title}
        </Link>
      ))}
      {page.status === "error" && <p className="text-red-600">{page.message}</p>}
      <Link href="/settings" className="py-2 underline">Settings</Link>
      <button onClick={handleSignOut} className="border p-3">Sign out</button>
    </main>
  );
}

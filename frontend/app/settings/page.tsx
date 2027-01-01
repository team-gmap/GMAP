"use client";

import { useActionState } from "react";
import Link from "next/link";
import { callApi } from "@/lib/api";

// "none" until the first save.
type SaveResult =
  | { status: "none" }
  | { status: "saved" }
  | { status: "error"; message: string };

// Runs when the form is sent. What it returns becomes the new `result` in the page below.
async function saveKey(previous: SaveResult, formData: FormData): Promise<SaveResult> {
  const typed = formData.get("key") as string;
  const key = typed.trim();

  try {
    await callApi("PUT", "/v1/settings/model-key", { provider: "deepseek", key });
    return { status: "saved" };
  } catch (error) {
    return { status: "error", message: (error as Error).message };
  }
}

export default function SettingsPage() {
  const [result, formAction, isSaving] = useActionState(saveKey, { status: "none" });

  return (
    <main className="p-8">
      <h1>Settings</h1>
      <form action={formAction} className="flex max-w-xs flex-col gap-2">
        <input
          name="key"
          type="password"
          placeholder="DeepSeek API key"
          autoComplete="off"
          required
          className="border p-2"
        />
        <button disabled={isSaving} className="border p-2">{isSaving ? "Saving..." : "Save"}</button>
      </form>
      {result.status === "saved" && <p>Saved.</p>}
      {result.status === "error" && <p className="text-red-600">{result.message}</p>}
      <Link href="/" className="underline">Back</Link>
    </main>
  );
}

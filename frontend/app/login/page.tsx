"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { signInWithPassword } from "@/lib/auth";

export default function LoginPage() {
  const router = useRouter();
  const [message, setMessage] = useState("");

  async function handleSignIn(formData: FormData) {
    const email = formData.get("email") as string;
    const password = formData.get("password") as string;

    try {
      const result = await signInWithPassword(email, password);
      if (result.isSignedIn) {
        router.replace("/");
      } else {
        // For example, Cognito wants a new password first. There is no page for that yet.
        setMessage(`Not supported yet: ${result.nextStep.signInStep}`);
      }
    } catch (error) {
      setMessage((error as Error).message);
    }
  }

  return (
    <main className="p-8">
      <h1>Sign in</h1>
      <form action={handleSignIn} className="flex max-w-xs flex-col gap-2">
        <input name="email" type="email" placeholder="Email" required className="border p-2" />
        <input name="password" type="password" placeholder="Password" required className="border p-2" />
        <button className="border p-2">Sign in</button>
      </form>
      <p>{message}</p>
    </main>
  );
}

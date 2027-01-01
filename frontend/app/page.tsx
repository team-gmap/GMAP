"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { signOut } from "aws-amplify/auth";
import { getIdToken } from "@/lib/auth";

export default function HomePage() {
  const router = useRouter();
  const [signedIn, setSignedIn] = useState(false);

  // Runs once when the page opens.
  useEffect(() => {
    async function checkSignIn() {
      const token = await getIdToken();
      if (token) {
        setSignedIn(true);
      } else {
        router.replace("/login");
      }
    }
    checkSignIn();
  }, [router]);

  async function handleSignOut() {
    await signOut();
    router.replace("/login");
  }

  if (!signedIn) {
    return <p className="p-8">Loading...</p>;
  }

  return (
    <main className="p-8">
      <h1>GMAP</h1>
      <p>You are signed in.</p>
      <button onClick={handleSignOut} className="border p-2">Sign out</button>
    </main>
  );
}

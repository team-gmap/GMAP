import { getIdToken } from "@/lib/auth";

// Calls our backend as the signed-in user. T is the shape of the answer, for example callApi<ChatList>(...).
export async function callApi<T>(method: string, path: string, body?: object): Promise<T> {
  const token = await getIdToken();
  if (!token) {
    throw new Error("Sign in first.");
  }

  const response = await fetch(path, {
    method,
    headers: {
      Authorization: token, // the token alone: API Gateway does not expect "Bearer " in front
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });

  // 204 means it worked and there is nothing to read.
  if (response.status === 204) {
    return undefined as T;
  }

  const data = await response.json();
  if (!response.ok) {
    // A few errors made by API Gateway itself have a title and no detail.
    throw new Error(data.detail ?? data.title);
  }
  return data;
}

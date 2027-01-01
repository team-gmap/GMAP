import { fetchAuthSession, signIn, type SignInOutput } from "aws-amplify/auth";

// Amplify uses SRP unless told otherwise, and the app client does not allow SRP yet (backend/infra/cognito-users.tf).
export async function signInWithPassword(email: string, password: string): Promise<SignInOutput> {
  return signIn({
    username: email,
    password,
    options: { authFlowType: "USER_PASSWORD_AUTH" },
  });
}

// The token API Gateway checks, or undefined when nobody is signed in. Amplify renews an expired one by itself.
export async function getIdToken(): Promise<string | undefined> {
  const session = await fetchAuthSession();
  return session.tokens?.idToken?.toString();
}

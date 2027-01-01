# GMAP web frontend

English | [中文](README-zh.md)

The web page for GMAP: sign in, save your model key, and chat with the agent. Built with Next.js (App Router), TypeScript and Tailwind CSS. Everything runs in the browser; the server side is the Python [backend](../backend/README.md).

> **Status: a first demo.** It is deployed to the test environment on AWS and also runs locally. The look is deliberately plain for now.

## Run it locally

You need Node.js 24, and Terraform with access to the AWS test environment (see [Setup in the backend README](../backend/README.md#setup)).

1. Install the packages:

   ```bash
   cd frontend
   npm install
   ```

2. Copy `.env.example` to `.env.local` and fill in the three values. Each one comes from Terraform; run this in `backend/infra`:

   ```bash
   terraform output -raw api_url
   terraform output -raw user_pool_id
   terraform output -raw user_pool_client_id
   ```

   `.env.local` is not committed.

3. Start it and open <http://localhost:3000>:

   ```bash
   npm run dev
   ```

4. Sign in. Only an administrator can create accounts for now, so use the test account. Its email and password are the Terraform outputs `smoke_test_username` and `smoke_test_password`.

5. Open **Settings** and save a DeepSeek API key. Without one the agent cannot answer.

Before you commit, run `npm run lint` and `npm run build`. There are no automated tests yet.

## Deploying

Terraform creates the S3 bucket and the CloudFront distribution for the page; see [Deploying in the backend README](../backend/README.md#deploying). Once they exist, run this from `frontend/` after each change to the page, with `AWS_PROFILE` set (on Windows, use Git Bash):

```bash
bash scripts/deploy.sh
```

It builds the page, uploads it to S3 and clears CloudFront's cache. The new version shows up in a minute or two. The script prints the address at the end; `terraform output -raw web_url` in `backend/infra` gives it too.

- The script uploads the code on your computer as it is, so pull the latest code first. `git push` does not update the live page.
- Every value it needs comes from Terraform, not from `.env.local`.

## What is where

| Path | What it does |
|---|---|
| `app/layout.tsx` | The frame around every page |
| `app/page.tsx` | `/`: the list of chats, and sign-out. Goes to `/login` when nobody is signed in |
| `app/login/page.tsx` | `/login`: email and password |
| `app/settings/page.tsx` | `/settings`: save the model key |
| `app/chat/page.tsx` | `/chat` for a new chat, `/chat?id=...` for an old one |
| `components/configure-amplify.tsx` | Tells Amplify which Cognito user pool to use |
| `lib/auth.ts` | Sign in, and get the token |
| `lib/api.ts` | `callApi()`: every request to the backend goes through it |
| `lib/chat.ts` | Send a message, wait for the answer, stop it, load a chat |
| `next.config.ts` | Forwards `/v1` to API Gateway during local development; makes the build export static files to `out/` |
| `scripts/deploy.sh` | Builds and deploys the page |

## How it works

- **Sign-in**: the page talks to Cognito through `aws-amplify`. The tokens stay in the browser's `localStorage`, and Amplify renews them.
- **Requests**: the page calls `/v1/...` on its own address, and that is forwarded to API Gateway, by `next dev` locally and by CloudFront once deployed, so the browser makes no cross-origin requests. The ID token goes into `Authorization` by itself, without `Bearer`.
- **The deployed page**: `npm run build` exports the page as static files. They sit in a private S3 bucket that only CloudFront can read. The file in S3 is called `chat.html`, so CloudFront adds `.html` to an address like `/chat`.
- **Answers**: sending a message returns a run ID at once. The page then asks every 2 seconds whether the run has ended, and loads the chat when it has.
- **Stop and interrupt**: Stop ends the answer that is being written. Sending another message does too, and the agent answers the new one. An answer that was cut off is not saved.

## Not built yet

- Sign-up and password reset pages.
- Text that appears while the agent writes it, and formatted Markdown.
- If you refresh while an answer is being written, the page does not show that it is still coming. Refresh again later to see it.
- Listing and downloading the Excel files that the agent makes.
- Deleting a chat, and a list of more than the newest 100.
- Our own 404 page for an unknown address on the deployed site. It shows a CloudFront 403 error for now.
- Our own domain. The page uses the address CloudFront provides.

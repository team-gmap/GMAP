# GMAP

English | [中文](README-zh.md)

A personal AI assistant that runs in the cloud. **No computer needs to stay on.** Users bring their own model API key (BYOK), send a request from their phone or computer, and the agent handles everyday tasks in the cloud through MCP and other tools: building spreadsheets, organizing information, or sending a scheduled summary as a push notification.

> **Status: early development.** Signing in and chatting with the agent works end to end in a test environment on AWS, using the user's own DeepSeek key. There is a simple web page for it, deployed to the same test environment. The agent can look up the time, and create, read and edit Excel files, which cannot be downloaded from the web page yet. MCP, schedules and other model providers are not built yet, so most of the everyday tasks above are the goal, not what it does today. See the [backend README](backend/README.md) and the [frontend README](frontend/README.md).

## Why

Local agents such as Claude Code need the computer to stay on, because the agent loop and the MCP calls run on that machine. The vendors' own cloud products, on the other hand, only run their own models. GMAP combines the two:

- **Fully cloud-hosted**: send a request from your phone while your computer is off
- **BYOK, multi-model**: users bring their own keys and can switch between Anthropic, OpenAI, Gemini and others
- **Three triggers**: a direct prompt, a user-defined schedule, and external events (webhooks, in a later phase)

## Technical direction

- **Backend**: Python on AWS
- **Web frontend**: Next.js and TypeScript, exported as static files and served from S3 through CloudFront
- **Agent loop**: Lambda Durable Functions, with checkpoints and pauses that are not billed while waiting for user approval
- **Entry points**: API Gateway (REST and WebSocket APIs) with Cognito sign-in
- **Schedules**: EventBridge Scheduler
- **Data**: DynamoDB (partitioned per user) and S3, with secrets encrypted by KMS
- **External tools**: the backend acts as an MCP client to remote MCP servers
- **Infrastructure**: Terraform

## Documents

Except for the backend and frontend READMEs, the documents are currently in Chinese.

| Document | Contents |
|---|---|
| [Backend README](backend/README.md) | Setup, tests, deployment, and the contract between the two Lambdas |
| [Frontend README](frontend/README.md) | Running the web page locally, deploying it, and where its code is |
| [Architecture design](architecture/personal-agent-architecture-zh.md) | Trigger flow, agent loop, tools and approvals, AWS architecture, user isolation, phased roadmap |
| [Multi-agent landscape](architecture/multi-agent-landscape-zh.md) | How Anthropic, OpenAI, Google and xAI approach multi-agent systems; background for this design |
| [Trigger flow diagram](architecture/trigger-flow-zh.png) | Three triggers feeding one agent loop ([draw.io source](architecture/trigger-flow-zh.drawio)) |
| [AWS architecture diagram](architecture/aws-architecture-zh.png) | The Python AWS stack ([draw.io source](architecture/aws-architecture-zh.drawio)) |

## Roadmap

1. **Foundation**: sign-in, API, per-user data isolation, BYOK key management
2. **Agent loop**: Durable Functions loop, internal tools, streamed replies
3. **MCP**: connecting external services, user approvals
4. **Schedules**: Scheduler and mobile push notifications
5. **Multi-model**: more model providers
6. **Webhooks**: external event triggers

# GMAP

[English](README.md) | 中文

一个跑在云端的个人 AI 助手：**不需要开电脑**，用户填入自己的模型 API key（BYOK），在手机或电脑上发一句话，agent 就在云端通过 MCP 等工具替你处理日常事务，比如生成 Excel、整理信息、按时汇总并推送通知。

> **状态：早期开发。** 登录后和 agent 对话已经在 AWS 的测试环境跑通，用的是用户自己的 DeepSeek key。有一个简单的网页可以用，也部署在测试环境里。agent 现在能查时间，也能生成、读取和修改 Excel 文件，不过网页上还不能下载。MCP、定时任务和其他模型厂商都还没做，所以上面说的日常事务大多还是目标，现在还做不到。见[后端 README](backend/README-zh.md) 和[前端 README](frontend/README-zh.md)。

## 为什么做这个

本地 agent（例如 Claude Code）需要电脑一直开着，因为 agent 循环和 MCP 调用都在本机运行；官方的云端产品则只能用自家模型。GMAP 想把这两点结合起来：

- **全部在云端运行**：手机发指令，电脑可以关着；
- **BYOK，多模型**：用户用自己的 key，可以在 Anthropic、OpenAI、Gemini 等模型之间切换；
- **三种触发方式**：用户直接输入、用户设置的定时任务，以及外部事件（webhook，后期再做）。

![三种触发，一条执行流程](architecture/trigger-flow-zh.png)

## 技术方向

- **后端**：Python，部署在 AWS 上
- **网页前端**：Next.js 和 TypeScript，导出成静态文件，用 S3 + CloudFront 部署
- **agent 循环**：Lambda Durable Functions，支持检查点和暂停，等待用户审批时不计费
- **入口**：API Gateway（REST API 和 WebSocket API）+ Cognito 登录
- **定时任务**：EventBridge Scheduler
- **数据**：DynamoDB（按用户分区）+ S3，密钥用 KMS 加密
- **外部工具**：后端作为 MCP 客户端，调用远程 MCP 服务器
- **基础设施**：Terraform

## 文档

| 文档 | 内容 |
|---|---|
| [后端 README](backend/README-zh.md) | 环境准备、测试、部署，以及两个 Lambda 之间的约定 |
| [前端 README](frontend/README-zh.md) | 在本地运行网页、部署网页，以及代码在哪 |
| [架构设计](architecture/personal-agent-architecture-zh.md) | 触发流程、agent 循环、工具与审批、AWS 架构、用户隔离、分阶段路线 |
| [多智能体架构全景](architecture/multi-agent-landscape-zh.md) | Anthropic、OpenAI、Google、xAI 的多智能体方案对比，是本设计的背景资料 |
| [AWS 架构图](architecture/aws-architecture-zh.png) | Python 版 AWS 架构（[draw.io 源文件](architecture/aws-architecture-zh.drawio)） |

## 路线

1. **地基**：登录、API、按用户隔离的数据存储、BYOK key 管理
2. **agent 循环**：Durable Functions 循环、内部工具、流式回复
3. **MCP**：连接外部服务、用户审批机制
4. **定时任务**：Scheduler 和手机推送
5. **多模型**：接入更多模型厂商
6. **Webhook**：外部事件触发

详见[架构设计第 10 节](architecture/personal-agent-architecture-zh.md#10-分阶段路线)。

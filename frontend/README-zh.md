# GMAP 网页前端

[English](README.md) | 中文

GMAP 的网页：登录、保存自己的模型 key、和 agent 对话。用 Next.js（App Router）、TypeScript 和 Tailwind CSS 写。代码都在浏览器里运行，服务端是 Python 写的[后端](../backend/README-zh.md)。

> **状态：第一个 demo。** 已部署到 AWS 的测试环境，也可以在本地运行。界面暂时故意做得很简单。

## 在本地运行

需要 Node.js 24，以及能访问 AWS 测试环境的 Terraform（见[后端 README](../backend/README-zh.md) 的环境准备）。

1. 安装依赖：

   ```bash
   cd frontend
   npm install
   ```

2. 把 `.env.example` 复制成 `.env.local`，填三个值。都从 Terraform 取，在 `backend/infra` 里运行：

   ```bash
   terraform output -raw api_url
   terraform output -raw user_pool_id
   terraform output -raw user_pool_client_id
   ```

   `.env.local` 不会提交。

3. 启动，然后打开 <http://localhost:3000>：

   ```bash
   npm run dev
   ```

4. 登录。现在只有管理员能建账号，所以用测试账号，邮箱和密码是 Terraform 的输出 `smoke_test_username` 和 `smoke_test_password`。

5. 打开 **Settings**，保存一个 DeepSeek API key。没有 key，agent 不能回答。

提交前运行 `npm run lint` 和 `npm run build`。还没有自动测试。

## 部署

放网页的 S3 bucket 和 CloudFront 由 Terraform 建，见[后端 README](../backend/README-zh.md) 的「部署」。建好以后，每次改完网页，先设好 `AWS_PROFILE`，再在 `frontend/` 下运行（Windows 上用 Git Bash）：

```bash
bash scripts/deploy.sh
```

脚本会打包网页、上传到 S3，再清掉 CloudFront 的缓存，一两分钟后就能看到新版本。最后会打印网址，也可以在 `backend/infra` 里用 `terraform output -raw web_url` 查。

- 脚本上传的是你电脑上现在的代码，所以先拉最新代码。`git push` 不会更新线上的网页。
- 需要的值都从 Terraform 取，不看 `.env.local`。

## 代码在哪

| 路径 | 做什么 |
|---|---|
| `app/layout.tsx` | 每个页面外面共用的框架 |
| `app/page.tsx` | `/`：对话列表和退出。没登录就跳到 `/login` |
| `app/login/page.tsx` | `/login`：邮箱和密码 |
| `app/settings/page.tsx` | `/settings`：保存模型 key |
| `app/chat/page.tsx` | `/chat` 是新对话，`/chat?id=...` 是旧对话 |
| `components/configure-amplify.tsx` | 告诉 Amplify 用哪个 Cognito user pool |
| `lib/auth.ts` | 登录、取 token |
| `lib/api.ts` | `callApi()`：所有发给后端的请求都经过它 |
| `lib/chat.ts` | 发消息、等回答、停止、读取对话 |
| `next.config.ts` | 本地开发时把 `/v1` 转发到 API Gateway；打包时导出静态文件到 `out/` |
| `scripts/deploy.sh` | 打包并部署网页 |

## 怎么工作

- **登录**：页面通过 `aws-amplify` 找 Cognito 登录。token 存在浏览器的 `localStorage` 里，由 Amplify 自动续期。
- **请求**：页面调用自己网址下的 `/v1/...`，本地由 `next dev` 转发到 API Gateway，线上由 CloudFront 转发，所以浏览器不会跨域。`Authorization` 里直接放 ID token，前面不加 `Bearer`。
- **线上的网页**：`npm run build` 把网页导出成静态文件，放在私有的 S3 bucket 里，只有 CloudFront 能读。S3 里的文件叫 `chat.html`，所以 CloudFront 会给 `/chat` 这样的网址补上 `.html`。
- **回答**：发消息后马上返回一个 run ID。页面每 2 秒问一次 run 结束了没有，结束后重新读取对话。
- **停止和打断**：Stop 会停掉正在写的回答。直接再发一条消息也会停掉它，agent 接着回答新消息。被停掉的回答不保存。

## 还没做的

- 注册和找回密码的页面。
- 边写边显示回答，以及 Markdown 排版。
- 回答还没写完时刷新页面，看不出它还在写。过一会儿再刷新就能看到。
- 查看和下载 agent 生成的 Excel 文件。
- 删除对话；对话列表只显示最新的 100 个。
- 线上打开不存在的网址时，显示自己的 404 页面。现在看到的是 CloudFront 的 403 报错。
- 自己的域名。现在用 CloudFront 自带的网址。

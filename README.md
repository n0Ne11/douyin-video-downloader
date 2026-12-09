# Douyin Link Downloader

跨客户端的 [Agent Skills](https://agentskills.io/specification)。从完整分享文案或链接下载公开抖音视频和图文，支持批量、同作品去重、原媒体格式保存和文件校验。所有入口共用 [一份 Skill](skills/douyin-link-downloader/SKILL.md)。

## 在本地 Agent 中安装

Claude Code、Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode、Windsurf、Cline、Qwen Code、Kimi Code CLI、Trae、Antigravity 等客户端，可用 Skills CLI 安装。其余客户端和安装路径见[完整支持列表](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)。

用 Node.js 22.20 或更新版本运行 Skills CLI。把 `OWNER/REPO` 换成发布后的 GitHub 仓库，在目标项目里运行。第一条交互选择客户端，第二条选择全部安装目标。`--copy` 使用文件副本，适用于 Windows 等不便创建符号链接的环境。[Skills CLI 安装文档](https://github.com/vercel-labs/skills/blob/main/docs/commands.md#skills-add)

```sh
npx skills add OWNER/REPO --skill douyin-link-downloader --copy
npx skills add OWNER/REPO --skill douyin-link-downloader --agent "*" --copy -y
```

全量命令会写入共享目录和已有的客户端项目目录。首次使用的客户端若没有自己的项目目录，可以单独指定它，例如 `npx skills add OWNER/REPO --skill douyin-link-downloader --agent windsurf --copy -y`。

也可以对解压后的仓库用本地路径安装。想关闭安装器的使用统计，可在 PowerShell 执行 `$env:DISABLE_TELEMETRY = "1"`，在 Bash 或 Zsh 执行 `export DISABLE_TELEMETRY=1`。[安装器的统计设置](https://github.com/vercel-labs/skills#telemetry)

```sh
npx skills add ./douyin-link-downloader --list
npx skills add ./douyin-link-downloader --skill douyin-link-downloader --copy
```

不使用 Node.js 时，把 `skills/douyin-link-downloader` 整个目录复制到客户端支持的项目 skills 路径。支持共享目录的客户端可放入 `.agents/skills/douyin-link-downloader`，Claude Code 可放入 `.claude/skills/douyin-link-downloader`。在对话中指定 `douyin-link-downloader`，附上分享文案和保存目录。[客户端目录对照](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)

## 在支持 ZIP 或插件的客户端中导入

| 入口 | 使用的文件 | 操作 |
| --- | --- | --- |
| Claude 网页端及有自定义 Skills 入口的 Claude 产品 | `douyin-link-downloader-skill.zip` | 在 Customize → Skills 中上传。 |
| OpenAI Responses API 的 Shell 工具 | `douyin-link-downloader-skill.zip` | 按 Skills API 文档上传并附加到执行环境。 |
| ChatGPT 工作区的 GitHub 插件导入 | 发布后的 GitHub 仓库 | 仓库自带可导入的独立插件清单。由工作区管理员在 Admin → Plugins 中导入仓库。 |

参考 [Claude 自定义 Skill](https://support.claude.com/en/articles/12512198-how-to-create-custom-skills)、[OpenAI API Skills](https://developers.openai.com/api/docs/guides/tools-skills) 和 [ChatGPT 工作区 GitHub 导入](https://learn.chatgpt.com/docs/enterprise/plugin-management)。

导入后，实际下载需要执行环境能运行 Python 和 Chromium，并访问抖音和媒体 CDN。例如 Claude API 的 Skill 执行环境没有网络访问，下载可在本地终端完成。[Claude Skill 运行环境](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview#runtime-environment-constraints)

## 在 Windows、macOS 或 Linux 上直接运行

下载器使用 Python 和 Playwright，适用于它们支持的系统。推荐 Python 3.12。第一次使用时，从仓库根目录执行安装脚本，它会在项目里创建独立环境并安装所需的 Chromium。将抖音分享文案保存成 UTF-8 的 `share.txt`。[Playwright 系统要求](https://playwright.dev/python/docs/intro#system-requirements)

**Windows PowerShell**

```powershell
py -3.12 skills/douyin-link-downloader/scripts/setup.py
& ".douyin-venv/Scripts/python.exe" -X utf8 "skills/douyin-link-downloader/scripts/download.py" --input "share.txt" --output "downloads"
```

**macOS / Linux**

```sh
python3.12 skills/douyin-link-downloader/scripts/setup.py
".douyin-venv/bin/python" -X utf8 "skills/douyin-link-downloader/scripts/download.py" --input "share.txt" --output "downloads"
```

已有依赖和 Chromium 的环境可以直接用其中的 Python 执行 `download.py`。Linux 如提示缺少浏览器系统依赖，在具备权限的环境中安装 Playwright 的 Chromium 系统依赖。[Chromium 安装说明](https://playwright.dev/python/docs/browsers#install-system-dependencies)

脚本按输入顺序输出逐条 JSON。视频抽查开头的画面和音频、接近结尾的画面。图文保留返回的图像格式并逐张解码。部分失败时，其余已经完成的文件可以继续使用。

## 隐私与发布

下载器使用独立临时 Chromium 会话。网站给该会话设置的 Cookie 随会话关闭而丢弃。下载器无需抖音帐号或浏览器登录资料。运行生成的环境、下载目录和常用分享文案文件已列入 `.gitignore`。

发布时，把这个仓库的源码提交到 GitHub。署名和授权许可由发布者选择。公开提交可使用你愿意展示的作者名，以及 GitHub 提供的 `noreply` 邮箱。[GitHub 提交邮箱说明](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address)

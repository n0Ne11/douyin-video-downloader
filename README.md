# Douyin Link Downloader

跨客户端的 [Agent Skills](https://agentskills.io/specification)。从完整分享文案或链接批量下载公开抖音视频和图文，保存原图及可下载的动态片段。同一目录再次运行时，可以校验并复用已有文件。所有入口共用 [一份 Skill](skills/douyin-link-downloader/SKILL.md)。

## 在本地 Agent 中安装

Claude Code、Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode、Windsurf、Cline、Qwen Code、Kimi Code CLI、Trae、Antigravity 等客户端，可用 Skills CLI 安装。其余客户端和安装路径见[完整支持列表](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)。

用 Node.js 22.20 或更新版本在目标项目里运行 Skills CLI。第一条交互选择客户端，第二条选择全部安装目标。`--copy` 使用文件副本，适用于 Windows 等不便创建符号链接的环境。[Skills CLI 安装文档](https://github.com/vercel-labs/skills/blob/main/docs/commands.md#skills-add)

```sh
npx skills add n0Ne11/douyin-video-downloader --skill douyin-link-downloader --copy
npx skills add n0Ne11/douyin-video-downloader --skill douyin-link-downloader --agent "*" --copy -y
```

全量命令会写入共享目录和已有的客户端项目目录。首次使用某个客户端时，可以指定 `--agent` 单独安装。通过 Skills CLI 安装后，可运行 `npx skills update douyin-link-downloader` 更新。[Skills CLI 更新文档](https://github.com/vercel-labs/skills/blob/main/docs/commands.md#skills-update)

也可以解压发布包后用本地路径安装。想关闭安装器的使用统计，可在 PowerShell 执行 `$env:DISABLE_TELEMETRY = "1"`，在 Bash 或 Zsh 执行 `export DISABLE_TELEMETRY=1`。[安装器的统计设置](https://github.com/vercel-labs/skills#telemetry)

```sh
npx skills add ./douyin-link-downloader --list
npx skills add ./douyin-link-downloader --skill douyin-link-downloader --copy
```

不使用 Node.js 时，把 `skills/douyin-link-downloader` 整个目录复制到客户端支持的项目 skills 路径。支持共享目录的客户端可放入 `.agents/skills/douyin-link-downloader`，Claude Code 可放入 `.claude/skills/douyin-link-downloader`。在对话中指定 `douyin-link-downloader`，附上分享文案和保存目录。[客户端目录对照](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)

## 在支持 ZIP 或插件的客户端中导入

从 [GitHub Releases](https://github.com/n0Ne11/douyin-video-downloader/releases/latest) 获取 `douyin-link-downloader-skill.zip`。

| 入口 | 使用的文件 | 操作 |
| --- | --- | --- |
| Claude 网页端及有自定义 Skills 入口的 Claude 产品 | `douyin-link-downloader-skill.zip` | 在 Customize → Skills 中上传。 |
| OpenAI Responses API 的 Shell 工具 | `douyin-link-downloader-skill.zip` | 按 Skills API 文档上传并附加到执行环境。 |
| ChatGPT 工作区的 GitHub 插件导入 | 发布后的 GitHub 仓库 | 仓库自带可导入的独立插件清单。由工作区管理员在 Admin → Plugins 中导入仓库。 |

参考 [Claude 自定义 Skill](https://support.claude.com/en/articles/12512198-how-to-create-custom-skills)、[OpenAI API Skills](https://developers.openai.com/api/docs/guides/tools-skills) 和 [ChatGPT 工作区 GitHub 导入](https://learn.chatgpt.com/docs/enterprise/plugin-management)。

实际下载需要执行环境可运行 Python 并访问抖音和媒体 CDN。分享页缺少媒体信息时，需要 Chromium。执行环境缺少网络访问时，可以在本地终端运行。[Claude Skill 运行环境](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview#runtime-environment-constraints)

## 在 Windows、macOS 或 Linux 上直接运行

推荐 Python 3.12。第一次使用时，从仓库根目录执行安装脚本。它会在项目里创建独立环境，按 SHA-256 校验已锁定的 Python 依赖，并安装 Chromium。将抖音分享文案保存成 UTF-8 的 `share.txt`。[Playwright 系统要求](https://playwright.dev/python/docs/intro#system-requirements)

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

已有 Python 依赖时，可以直接执行 `download.py`。加 `setup.py --no-browser` 可跳过 Chromium 下载，随后可用同一环境补装。Linux 如提示缺少浏览器系统依赖，请按 Playwright 的说明补齐。[Chromium 安装说明](https://playwright.dev/python/docs/browsers#install-system-dependencies)

## 下载结果与续跑

- 进度写入标准错误流，标准输出按输入顺序给出逐条 JSON。`same_as` 指向同批次首次出现的同一作品，`reused: true` 表示已校验并复用了文件。部分作品失败时，脚本仍返回所有条目的结果。
- 视频抽查开头和接近结尾的画面，并校验存在的音轨。脚本优先尝试带声音的候选，合规的无声 MP4 会返回 `audio: false`。
- 图文按原顺序保存，每张原图与它的动态 MP4 共用编号。`images`、`motion`、`slides` 分别记录图片数、动态片段数和图文页数。只需要静态图片时，用 `download.py --still-only`。
- 下载记录保存在输出目录的 `.douyin-history.sqlite3`。重跑时会核对记录中的文件内容。旧版命名的视频也会重新解码以供复用，旧图文需要核对当前作品的媒体列表。损坏或同名的已有文件会保留，新文件换名保存。分享短链需要先联网解析作品 ID。

安装依赖后，可以在仓库根目录用同一个 Python 执行 `python -B -X utf8 -m unittest discover -s tests -v`。回归测试使用本地生成的媒体样本。

## 隐私与发布

需要浏览器时，下载器新建临时 Chromium 会话。网站给该会话设置的 Cookie 随会话关闭而丢弃。下载器无需抖音帐号或本地浏览器登录资料。下载记录只存作品 ID、输出文件名、媒体信息和文件校验值。运行环境、下载记录、默认下载目录和常用分享文案文件已列入 `.gitignore`。

发布时，把这个仓库的源码提交到 GitHub。署名和授权许可由发布者选择。公开提交可使用你愿意展示的作者名，以及 GitHub 提供的 `noreply` 邮箱。[GitHub 提交邮箱说明](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address)

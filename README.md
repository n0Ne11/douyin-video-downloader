# 抖音与 B 站下载器 · Douyin & Bilibili Downloader

把抖音视频、图文和 B 站普通视频的公开分享链接放在一起，按输入顺序保存到本地。支持续接编号、失败重试和 B 站音视频分轨续传。可作为 [Agent Skill](https://agentskills.io/specification) 安装，也可以直接在命令行运行。

## 在本地 Agent 中安装

仓库现名为 `douyin-bilibili-downloader`。[Skill](skills/douyin-link-downloader/SKILL.md) 沿用安装标识 `douyin-link-downloader`，已安装的用户无需因仓库改名而重装。

Claude Code、Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode、Windsurf、Cline、Qwen Code、Kimi Code CLI、Trae、Antigravity 等客户端，可用 Skills CLI 安装。其余客户端和安装路径见[完整支持列表](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)。

用 Node.js 22.20 或更新版本在目标项目里运行 Skills CLI。第一条交互选择客户端，第二条选择全部安装目标。`--copy` 使用文件副本，适用于 Windows 等不便创建符号链接的环境。[Skills CLI 安装文档](https://github.com/vercel-labs/skills/blob/main/docs/commands.md#skills-add)

```sh
npx skills add n0Ne11/douyin-bilibili-downloader --skill douyin-link-downloader --copy
npx skills add n0Ne11/douyin-bilibili-downloader --skill douyin-link-downloader --agent "*" --copy -y
```

全量命令会写入共享目录和已有的客户端项目目录。首次使用某个客户端时，可以指定 `--agent` 单独安装。通过 Skills CLI 安装后，可运行 `npx skills update douyin-link-downloader` 更新。[Skills CLI 更新文档](https://github.com/vercel-labs/skills/blob/main/docs/commands.md#skills-update)

也可以解压发布包后用本地路径安装。想关闭安装器的使用统计，可在 PowerShell 执行 `$env:DISABLE_TELEMETRY = "1"`，在 Bash 或 Zsh 执行 `export DISABLE_TELEMETRY=1`。[安装器的统计设置](https://github.com/vercel-labs/skills#telemetry)

```sh
npx skills add ./douyin-link-downloader --list
npx skills add ./douyin-link-downloader --skill douyin-link-downloader --copy
```

不使用 Node.js 时，把 `skills/douyin-link-downloader` 整个目录复制到客户端支持的项目 skills 路径。支持共享目录的客户端可放入 `.agents/skills/douyin-link-downloader`，Claude Code 可放入 `.claude/skills/douyin-link-downloader`。在对话中指定 `douyin-link-downloader`，附上分享文案和保存目录。[客户端目录对照](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)

## 在支持 ZIP 或插件的客户端中导入

从 [GitHub Releases](https://github.com/n0Ne11/douyin-bilibili-downloader/releases/latest) 获取 `douyin-link-downloader-skill.zip`。

| 入口 | 使用的文件 | 操作 |
| --- | --- | --- |
| Claude 网页端及有自定义 Skills 入口的 Claude 产品 | `douyin-link-downloader-skill.zip` | 在 Customize → Skills 中上传。 |
| OpenAI Responses API 的 Shell 工具 | `douyin-link-downloader-skill.zip` | 按 Skills API 文档上传并附加到执行环境。 |
| ChatGPT 工作区的 GitHub 插件导入 | 发布后的 GitHub 仓库 | 仓库自带可导入的独立插件清单。由工作区管理员在 Admin → Plugins 中导入仓库。 |

参考 [Claude 自定义 Skill](https://support.claude.com/en/articles/12512198-how-to-create-custom-skills)、[OpenAI API Skills](https://developers.openai.com/api/docs/guides/tools-skills) 和 [ChatGPT 工作区 GitHub 导入](https://learn.chatgpt.com/docs/enterprise/plugin-management)。

实际下载需要执行环境可运行 Python 并访问作品站点和媒体 CDN。抖音分享页缺少媒体信息时，需要 Chromium。执行环境缺少网络访问时，可以在本地终端运行。[Claude Skill 运行环境](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview#runtime-environment-constraints)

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

批次包含 B 站视频时，在安装命令末尾加 `--bilibili`，以安装用于下载和合并音视频的依赖。只下载 B 站时，改用 `setup.py --bilibili-only`。新环境只安装 PyAV、yt-dlp 和 imageio-ffmpeg，省去 Chromium、Playwright 和 Pillow。以后需要抖音时，可对同一环境运行 `setup.py --bilibili` 补齐依赖。同一个 `download.py` 入口接受两站混合文案。B 站支持 `b23.tv` 短链、BV 与 AV 视频链接。用 `?p=2` 等参数指定分 P，省略时取 P1。

## 下载结果与续跑

- **逐条下载。** 把多条分享文案放进同一份 `share.txt`，用 `--output "eng"` 之类的目录名归档。一条链接解析成功后即可开始下载，完成时会在标准错误流显示文件名，并立即写入运行记录。标准输出按输入顺序给出 JSON，`same_as` 指向同批次首次出现的同一作品。
- **接着往同一目录添加。** 例如已有 `09 - 标题.mp4`，新一批用 `--append` 从 10 开始。文件按输入位置编号，失败位置留给续跑，重复项复用已有文件，编号可能有间隔。JSON 中的 `input` 与 `same_as` 始终按本批次从 1 计数。省略 `--append` 时仍从 01 开始。
- **只补失败和中断的条目。** 保留相同的链接及顺序、输出目录、`--append` 和 `--still-only` 选项，在原命令末尾加 `--retry-failed`。已完成条目会校验并复用，丢失或受损的文件会重新下载。已解析过的结果可直接使用记录里的作品 ID。收到限流和 `Retry-After` 时，`retry_at` 表示可再次尝试的 Unix 秒时间戳。`error_code` 可区分限流、超时、无可用媒体和媒体校验失败等情况。
- **B 站长视频续传。** 画面和声音分开记录进度。同一画质下优先选择常规线路和 H.264。遇到连接超时等问题，每条轨道最多尝试 3 个可用流。收到登录要求、拒绝访问或限流时，该条停止。续跑时优先寻找有进度的流，必要时再读取一次作品信息。下载器核对本地 SHA-256、服务器文件标识或修改时间、总长度、返回范围和连接处最多 64 KiB 的内容。线路不支持分段、版本无法确认或校验失败时，受影响的轨道从头下载。新下载结果中的 `resumed_bytes` 是本次复用的轨道字节数，包含已缓存的完整轨道。它与直接复用最终文件的 `reused` 分开记录。
- **图文按媒体文件续跑。** 每张原图和对应的动态 MP4 共用编号。已通过校验的文件会暂存在输出目录内的 `.douyin-parts` 中，恢复时逐项核对，全部齐备后再交付整个图文目录。`images`、`motion`、`slides` 分别表示图片数、动态片段数和图文页数。
- **文件核验。** 两站视频均校验开头、音轨及接近实际末尾的画面。新下载的视频返回实际 `width`、`height`、`vcodec`、`acodec` 和 `bytes`。B 站结果的 `platform` 为 `bilibili`，`part` 为下载的分 P。已有记录的文件按 SHA-256 校验。已经自行核对来源的旧版抖音文件，可用 `--adopt-existing` 采纳。损坏或同名的已有文件会保留，新文件换名保存。

安装依赖后，可以在仓库根目录用同一个 Python 执行 `python -B -X utf8 -m unittest discover -s tests -v`。GitHub Actions 在 Windows、macOS 和 Linux 上验证安装、回归测试与 ZIP 解压后的命令。本地媒体样本由测试生成。

## 隐私与发布

需要浏览器时，下载器新建临时 Chromium 会话。网站给该会话设置的 Cookie 随会话关闭而丢弃。B 站作品解析使用独立进程，忽略本地下载工具配置与插件。音视频仅从受支持的 HTTPS 地址下载，合并只读取本地文件。输出目录内的 `.douyin-history.sqlite3` 保存批次指纹、条目状态、作品 ID、文件名、媒体信息和文件校验值。保留 `.douyin-parts` 和下载记录即可续跑。缓存仅保存媒体内容与核对用的摘要等信息，临时媒体链接和签名不写入记录。运行环境、下载记录、媒体暂存、默认下载目录和常用分享文案文件已列入 `.gitignore`。

发布时，把这个仓库的源码提交到 GitHub。署名和授权许可由发布者选择。公开提交可使用你愿意展示的作者名，以及 GitHub 提供的 `noreply` 邮箱。[GitHub 提交邮箱说明](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address)

# LockAI

Funk&Love 舞队 AI 平台。多角色对话、联网搜索、AI 绘图 / 修图 / 识图、视频生成、作曲和音乐编辑、语音输入，以及在云沙箱里动手干活（做 PPT / 文档 / 表格 / 图表、处理音视频和图片、写网页并预览）。

当前版本：**1.0.0**

## 技术栈

- **Frontend**：Next.js 16 + React 19 + Tailwind CSS 4，React Compiler 启用；动画用 GSAP（`@gsap/react`），登录页 / 空状态的 3D 锁是一个手写 WebGL 着色器（无 three.js）
- **Backend**：FastAPI + SQLAlchemy 2 + SQLite，生产用 gunicorn + uvicorn worker
- **AI Providers**：bb-api（Campbell / gpt-6.3-astra，绘图 / 修图），RelayRouter 作为这两项的回退，另负责音乐（Suno：作曲、编辑、分轨、音效）和视频（Grok Imagine）；DeepSeek（Scooby / deepseek-flash，标题 / 追问建议 / 识图转述）、阿里云 CleverSee（联网搜索）、DashScope（仅语音识别）
- **Sandbox**：阿里云函数计算云沙箱（E2B 协议兼容，杭州，和模板镜像所在的 ACR 同地域），每个会话一台；模板镜像和发布流程见 [sandbox/README.md](sandbox/README.md)
- **Storage**：阿里云 OSS 北京 `lock-ai` 桶（S3 兼容接口）。水印是桶里的 `public/watermark.png`，由 OSS 的 `x-oss-process` 实时叠加，原图不动；桶策略只公开 `users/` 和 `public/`。

## 项目结构

```
├── backend/                # FastAPI 后端
│   ├── app.py              # 路由与启动（python app.py）
│   ├── asgi.py             # 生产入口（gunicorn -c gunicorn.conf.py asgi:app）
│   ├── database.py         # 数据库层，按请求 / 后台线程隔离会话
│   ├── schemas.py          # 请求体模型（Pydantic），同时生成 /docs
│   ├── sse.py              # SSE 工具：同步生成器放后台线程，断开即停
│   ├── models.py           # 数据模型（含 CampbellUsage 限额表）
│   ├── models.json         # 模型注册表（前台可见 + 内部模型，billable 标记计费模型）
│   └── services/
│       ├── ai.py           # 服务入口
│       ├── llm.py          # 多 provider LLM 调用
│       ├── provider_runtime.py
│       ├── tool_contracts.py
│       ├── prompts.py
│       ├── search.py       # 联网搜索
│       ├── image.py        # 图像生成 / 修图（S3 + 水印）
│       ├── asr.py          # 实时语音识别
│       ├── usage.py        # Campbell 日 / 月配额
│       ├── title.py        # 自动会话标题
│       ├── event_bus.py    # 实时语音识别的事件分发
│       ├── sandbox.py      # 云沙箱：会话绑定、命令执行、附件同步、交付文件、工作区快照
│       └── storage.py
├── sandbox/                # 云沙箱模板：Dockerfile + 场景经验说明书（skills/）
└── lockai/                 # Next.js 前端
    ├── public/
    │   └── watermark.svg   # 水印源文件（渲染成 PNG 后上传到 OSS 的 public/watermark.png）
    └── src/
        ├── app/(app)/chat/
        ├── components/
        │   ├── AppShell.tsx        # 外壳：会话列表、全局快捷键、删除撤销
        │   ├── brand/              # LockMark（SVG 锁标）、LockOrb（WebGL 3D 锁）
        │   ├── shell/              # 侧栏、命令面板、设置、快捷键
        │   ├── chat/               # ChatView、消息、输入框、Markdown、工具卡片、工作过程 / 文件卡片、划词、顺便问
        │   └── ui/                 # Popover / Tooltip / Dialog / Toast
        └── lib/
            ├── chat/               # useChatController（流式状态机）、traces、compose、export
            └── api, settings, theme, clipboard, hooks, markdown
```

### 前端交互（0.9）

- 发送后新问题顶到视口上沿，回答在下面长出；停在底部时自动跟随，往上翻就不打扰，右下出现"回到最新"
- 流式逐词淡入；思考过程实时展开、结束后折叠成"思考了 N 秒"；联网搜索显示来源
- 回答：复制（保留格式 / Markdown）、重新回答（可换模型）、从这里分支出新对话、追问建议
- 问题：编辑后重发（输入框为空时按 ↑ 编辑上一条）
- 回答中继续输入：Enter 排队（这一轮结束后按新消息发）；⌘/Ctrl+Enter 补充，不打断，交给正在跑的这一轮，在两次调用模型之间作为用户消息送达（`POST /api/chat/runs/{会话}/notes`，`services/ai.py` 的 `_deliver_notes`），回答里在送达的位置显示。模型正在写最终回答时到的补充，写完后同一轮接着处理；执行助手跑子任务时等回到 Campbell 那一层再送达。带附件的补充按新消息排队
- 停止是硬打断：还没送达的补充撤回、放回输入框；被停下的回答在历史里标「[这条回答被用户中途打断，没有写完]」（`chat_messages.stopped`），下一轮模型知道上次没做完
- 划词：引用到输入框 / 顺便问（侧边小窗，不写进当前对话）/ 复制
- 输入框：粘贴或拖入图片、超长粘贴自动收成附件、语音输入、模型与思考强度切换
- 表格一键复制 Markdown / 下载 CSV，代码块复制 / 换行，整段对话导出 Markdown
- 侧栏：置顶、按日期分组、重命名、删除可撤销、可收起成窄栏；⌘K 命令面板，⌘/ 查看全部快捷键

### 云沙箱

- 模型只有一个 `shell` 工具，在会话专属的 Linux 沙箱里执行命令；Campbell 和 Scooby 都能用。没配 `E2B_API_KEY` 时这个工具不出现
- 沙箱预装中文字体、LibreOffice、TeX Live / Typst、Chromium、ffmpeg、OCR、抠图等，常见场景的经验写在 `/opt/lockai/skills/*.md`，模型按需读
- 用户附件（输入框"上传文件"或直接拖入）和发过的图片会放进 `~/inputs/`；模型写进 `~/outputs/` 的文件每步之后自动交付，前端显示成可预览 / 下载的文件卡片
- 附件（100 MB 以内）和图片（12 MB 以内）由浏览器直传 OSS，不经过服务器：`/api/upload-url` 签一个 30 分钟有效的 PUT 地址（存放位置和 Content-Type 由后端定），传完调 `/api/upload-done` 核对大小，超限的当场删掉。桶的跨域规则要对 LockAI 的域名（本地开发是 `localhost:3001`）放行 GET、HEAD、PUT
- 桶（`lock-ai-hz`，杭州）是私有的，别人的聊天记录里的文件拿到地址也打不开。文件的固定地址是 `/api/f/<key>`，数据库里存的、浏览器拿到的都是它：打开时后端查登录、只放行本人 `users/<id>/` 下的文件（和 `public/` 的水印图），再 302 跳转到 OSS 的限时地址，文件内容不经过服务器。水印、模糊这类图片处理参数（`x-oss-process`）照旧拼在固定地址后面，跳转时一起签进去
- 交给外面的地址在交出去时换成 OSS 限时地址（`StorageService.signed_url`）：给模型的图片（`llm.py` 和 `provider_runtime.py` 发请求前统一换）、交给中转站自己去取的参考图和音频、后端自己下载原文件、沙箱下载附件（走杭州内网，`S3_SANDBOX_ENDPOINT`）。签名时间取整到整点、有效 3 小时，同一小时里同一个文件的地址不变，模型的提示词缓存和浏览器缓存都能命中
- 请求里出现指向别人文件的地址（正文、历史、工具记录、图片、附件）整条拒绝（403），否则借别人的地址就能让后端签名读到别人的文件
- `/api/health` 不用登录：签一次名到桶里取水印图，报告存储通不通
- 连续几步命令在界面上收成一段"工作过程"时间线：运行中实时显示输出，做完收起成一行
- 后台服务（`background` + `port`）给出公开预览链接；模型可以用 `show` 看自己做出来的截图来自检
- 交付格式不设偏好，默认长文出 Word 附同名 PDF、演示文稿出可编辑 PPTX，用户点名要 LaTeX、网页式幻灯片等再换（`tool_contracts.py` 沙箱原则第 11 条）。成品先交一版：第一个能用的版本先写进 outputs，之后覆盖同名文件，中途被打断也有东西交给用户
- 交付前只检查一次：文档类用沙箱里的 `checkdoc` 一次列出硬伤（空白页、超出页面的文字、缺字、占位符、LaTeX 日志里的问题）并拼好缩略图，路径固定，和 `show` 放在同一次调用里；只修硬伤，改完只复查改过的页
- 计费模型按额度收尾：每轮扣费后用最近三轮的平均花费估算剩下的额度还够几轮，够 3 轮左右提醒模型收尾，只够 1 轮时追加一条提示让模型直接写回复（`ai.QUOTA_*`）。最多比额度多花这一轮，换来用户一定收到回答。收尾轮（包括轮数上限那一轮）请求照常带工具，只往后追加提示：工具定义在缓存前缀最前面，拿掉它整段上下文都读不到缓存；模型要是还调工具就不执行，直接结束并说明
- 空闲 5 分钟回收，每轮结束后工作区快照存到 OSS，下次自动恢复（一两秒）；删除会话时一起清理，分支会复制一份
- 文件预览全部自己做：Word / PPT 交付时在沙箱里转 PDF，表格和用户上传的 Word 在浏览器里解析

## 模型角色

| ID       | 名称        | 后端模型            | 说明 |
| -------- | ----------- | ------------------- | ---- |
| campbell | Campbell 3.5 | gpt-6.3-astra（bb-api，回退 RelayRouter） | 深度推理；有日 / 月配额 |
| opus     | Claude Opus 5.5 | claude-opus-5-5（bb-api 的 Anthropic 原生接口） | 加量及以上档位可用；按 Campbell 的 5 倍扣额度 |
| astra    | GPT-6.3 Astra | gpt-6.3-astra（和 Campbell 同一条线路和回退） | 所有档位可用；按 Campbell 的 3 倍扣额度 |
| scooby   | Scooby 2.5   | deepseek-flash      | 通用助理，响应快，免费 |

**Claude Opus 5.5**：直接以真实身份出现（提示词 `prompts.get_opus_prompt` 只有一句身份事实加工具规则，没有身份保护，也不写风格条目）。走 Messages API 流式（`transport: anthropic-messages`，`services/anthropic_messages.py` 负责和对话循环之间的格式转换），用专用 key `OPUS_API_KEY`、地址 `OPUS_API_BASE_URL`（`https://www.bb-api.com`，Bearer 鉴权）。
- 思考一直开着（自适应思考，`display: summarized`，界面照常显示思考摘要），快速 / 思考 / 深度思考三档对应 effort `low` / `medium` / `high`；输出上限 64K。
- 同一条回答的工具轮次之间，思考块原样回传（流末的 `anthropic_content` 事件挂在助手消息的 `_anthropic_content` 上）；压缩改短了的工具轮次不回传思考块，`thinking.block_binding` 设成 `drop_block`，前缀对不上时丢掉思考块而不是报错。
- 前缀缓存的前提是系统提示词跨消息、跨用户不变：它只放所有人都一样、不常变的内容（日期到天），精确时间和会话图片清单放在本轮用户消息后面的一条 `_volatile` 说明里（`ai._build_messages`），Messages API 在它前面打一个缓存断点，下一条消息复用到这里为止的整段前缀。往系统提示词里加东西时守住这条，加了每轮都变的内容，所有模型的缓存都会失效。
- 开了自动提示缓存（顶层 `cache_control`，`models.json` 的 `cache_ttl: "1h"`：对话停顿 5 分钟到 1 小时再发也能命中）和拒答时的服务端回退（`fallbacks: "default"`）；拒答时给用户一句说明。工具定义和系统提示词约 1.6 万 token（外接服务按需加载之后的估算），没命中缓存的那一条按 5 倍约 15～20 credits，命中后约 3 credits。
- 共享前缀：系统提示词末尾另有一个缓存断点，工具 + 系统提示词这段前缀所有人、所有新对话共用（一小时内有人用过就能命中）。
- 计费：`models.json` 的 `billing` 是 Campbell 的 5 倍（输入 5、缓存输入 0.5、输出 25），每轮预检也按 5 倍；用 Messages API 的模型不做中转注入扣除（那是按 OpenAI 分词估算的）。
- 门槛：`min_tier: 2`，按现在生效的档位算（临时加量也算）。`/api/models` 给登录用户标 `locked`，前端不显示用不了的模型；后端在发请求前再拦一次（`model_locked`）。模型菜单里 Opus 排第一，计费倍数大于 1 的标「5× 额度」（`/api/models` 的 `cost_multiplier`）。

Leo 已于 0.8 下线，历史会话在后端启动时自动并入 Scooby。DeepSeek 的 `deepseek-v4-flash`
是指向 `deepseek-flash` 的旧别名，新配置一律写 `deepseek-flash`。

三个模型都能用联网搜索、绘图（Campbell 3.0 Image）、识图、修图。

**分工**：Campbell / Opus 是统筹者，可以用 `delegate` 把活派给执行助手 Scooby（同一个沙箱）。分工按「做得好坏靠不靠水平」划：写代码、写文章、做设计、推理判断这些用户选这个模型要的部分由它亲手做；编译排版、格式转换、构建、批量处理、整理资料这类照说明就能做好的交给 Scooby（`services/tool_contracts.py` 的 `DELEGATE_INSTRUCTION`）。派出去的活不扣成员额度。绘图统一消耗 Campbell 配额。

联网搜索走阿里云 CleverSee（原 IQS）的 UnifiedSearch 纯搜索接口（`CLEVERSEE_API_KEY`），结果交给主模型自己读。
模型在 `web_search` 的参数里自己选引擎，`services/search.py` 翻译成 CleverSee 的档位：

| 模型选的 `engine` | CleverSee 档位 | 用途 | 元/千次 |
|---|---|---|---|
| `cn_fast`（默认） | CNLiteBasic | 中文网页，约 0.5s | 8 |
| `cn_news` | CNAuto | 时效强的新闻 | 18 |
| `cn_authority` | Generic | 权威来源 + 天气 / 时间 / 汇率 / 股价 / 金价结构化数据 | 42 |
| `global` | GlobalAdvanced | 英文 / 海外话题，约 2s | 56 |

另有 `time_range`、`sites`、`full_text` 参数；档位不支持的组合由后端改写并在结果里告诉模型，限定站点搜不到会放宽成全网。
CleverSee 出错或没配 Key 时直接告诉模型这次没搜到，由模型如实告诉用户；不再用 LLM 代搜。
每次回答最多真搜 4 次，最后一轮不再给工具、强制作答；系统提示词里带北京时间的当前日期。
历史消息里只留"搜过什么"，不留搜索结果，追问需要新数据时模型会重新搜。

思考强度：前端统一三档（快速 / 思考 / 深度思考），后端按模型翻译，只用上游稳定支持的值：

| 档位 | Campbell（`thinking_levels`） | Scooby（DeepSeek） |
|---|---|---|
| 快速 | `reasoning_effort=low` | 关闭思考 |
| 思考 | `high` | 开启思考（默认强度） |
| 深度思考 | `xhigh`（中转站部分通道不认 `max`，不用） | `reasoning_effort=max` |

识图：`models.json` 里 `"vision": true` 的模型直接看图（Campbell、Scooby 都是）；否则先由 `image_describer`（deepseek-flash）转述成文字。

绘图模型：只有 Campbell 3.0 Image（`gpt-image-2.6-sunburst`，出图一般 30～75 秒），走 bb-api 的绘图专用 key `IMAGE_API_KEY`，和对话的 `CAMPBELL_API_KEY` 分开。flare 和 2.6 代在 bb-api 上实测频繁 502 / 503，不用。

### 音乐

四个工具，Campbell 和 Scooby 都能用，走 RelayRouter 的 Suno 接口（`API_BASE_URL` + `RELAY_API_KEY`），模型版本见 `models.json` 的 `music_generator`（默认 chirp-v6，个别任务在 `task_models` 里单独指定：音效只有 chirp-v5 能出）。

| 工具 | 做什么 | 计费量（`billing` 的键） |
| --- | --- | --- |
| `generate_music` | 作曲；可带一张图片或一段视频（`reference`），按画面氛围作曲 | 200000（`per_call`，40 credits） |
| `edit_music` | 在已有音频上再创作：续写、局部重写、重制、加人声、加伴奏、哼唱成曲、混搭、沿用歌手 | 同作曲 |
| `separate_music` | 分轨：人声和伴奏两轨；`full` 时拆成十二轨并导出一份合并的 MIDI | 两轨 200000（`stems`），全部 1000000（`stems_all`） |
| `generate_sound` | 音效、loop（几秒到十几秒） | 40000（`sound`） |

- 都是一次出两个版本（全轨分离只有一套），提交后每 4 秒查一次进度，界面显示各版本的进度和准备步骤（读取音频、拼成完整一首、提取歌手音色）
- 成品在第三方临时地址，完成后立刻转存 OSS `users/<用户>/sessions/<会话>/music/`，在交付区显示成音频卡片，并放进会话沙箱的 `inputs/music/`，模型可以接着用 ffmpeg 剪辑、调速、配视频；同名文件往后编号，不覆盖沙箱里已有的
- 歌曲（作曲和编辑的结果）的封面（Suno 的 1024px 大图，拿不到用 360px 小图）一起转存到同一目录的 `cover.jpeg`；歌名、风格、歌词、封面、时长、Suno 的 `clipId` 和 `taskId` 写在文件的 `music` 字段里。带这个字段的音频用唱片机样式的音乐播放器打开（`preview/MusicView.tsx`：封面做唱片标签、唱臂随进度移动、封面取色、低音驱动的光晕、歌词、音量，整页不滚动）；分轨、音效、上传的和沙箱里做出来的音频用普通播放器。光晕和封面取色要读音频和图片数据，OSS 桶的跨域规则要放行当前域名（本地开发是 `localhost:3001`），不放行时只少这两样效果，照常播放
- 编辑和分轨的源：生成的歌直接用 `music.clipId`（早期没存的从 OSS 路径 `/music/<clipId>/` 认）；两轨分离、音效的文件上也存了 `clipId`，可以接着编辑；用户上传的和沙箱 `outputs/` 里的音频先走 `/suno/uploads/audio` 免费上传（约半分钟），同一地址在进程内只传一次。上传的音频不知道时长，续写不给起点、加人声伴奏不给终点时，工具会让模型先用 ffprobe 量
- 续写只返回接上的那一段，再调 `/suno/submit/concat`（免费）拼回完整一首；拼不成时交付那一段并告诉模型
- 沿用歌手先用 `/suno/submit/persona`（免费）从源的一段人声提取音色，再按新词新风格生成
- 全轨分离的 MIDI 由 `/suno/act/midi` 逐轨取音符（JSON，秒为单位），后端写成一个标准 MIDI 文件（每个乐器一轨，120 BPM 记谱）
- 换风格翻唱（`task=cover`）2026-11 按文档的写法 v5、v6 都失败（卡在 30% 后超时或报参数问题），暂不提供
- 失败、中途停止不扣；一次回答最多两个音乐任务

### 视频

`generate_video` 工具，Campbell 和 Scooby 都能用，走 RelayRouter 的 Grok Imagine（`POST /v1/videos/generations` 提交、`GET /v1/videos/{request_id}` 查，`API_BASE_URL` + `RELAY_API_KEY`），模型见 `models.json` 的 `video_generator`（grok-imagine-video-1.5-lite）。

- 文生视频；给一张图（会话资源清单的 assetId，或沙箱里的图片路径）就是图生视频。成品带声音，24 帧 H.264
- 参数：时长 1~15 秒（默认 6）、分辨率 480p / 720p / 1080p（默认 720p，模型只在用户明确要求时用 1080p）、画幅 16:9 / 9:16 / 1:1。2026-11 实测 1080p 也能用（文档只写了前两种），1 秒的视频约 45 秒出来
- 计费按 `billing.per_second` 的分辨率单价乘时长，图生视频再加一次 `per_image`：480p 约 4 credits/秒、720p 约 6、1080p 约 28，图另加 2。和上游实际扣费的比例一致
- 提交前先按参数估算，额度不够就不提交，把需要多少、还剩多少、放得下的分辨率和时长返回给模型，由模型如实转告用户，不让它自己降参数重试
- 成品在第三方临时地址（7 天），完成后转存 OSS `users/<用户>/sessions/<会话>/videos/<内容编号>/`，在交付区显示成视频卡片，并放进会话沙箱的 `inputs/videos/`；失败、中途停止不扣；一次回答最多两个视频

### 生成内容的文件标识

生图、修图、视频和音乐的所有文件（歌曲、封面、分轨、音效、MIDI）转存 OSS 之前都经过 [backend/services/media_label.py](backend/services/media_label.py) 的 `label_media`：去掉上游写进文件的信息，换成 LockAI 的标识，换供应商时用户拿到的文件不变。

- 上游留下的（2026-11 实测）：生图的 PNG 带 OpenAI 签发的 C2PA 凭证（`caBX` 块，写着 OpenAI Media Service API、gpt-image）；Grok 的 mp4 在顶层 `uuid` 盒里放 C2PA（写着 xAI、Grok），`ilst` 里还有封面图；Suno 的 m4a 注释是 `made with suno; created=…; id=<clipId>`，编码器是 `Lavf…`
- 写入的是《人工智能生成合成内容标识办法》要求的隐式标识，格式按 GB 45438-2025 附录 E：`AIGC` 字段，值是 JSON（`Label` 为 `"1"` 表示 AI 生成，`ContentProducer` / `ContentPropagator` 为 `LockAI`，`ProduceID` / `PropagateID` 为内容编号）。「这是 AI 生成的」照实保留，只换掉生成方
- 位置：PNG 写在 iTXt 块的 XMP、JPEG 写在 APP1 段的 XMP（命名空间 `http://www.tc260.org.cn/ns/AIGC/1.0/` 的 `AIGC`，另带 `xmp:CreatorTool=LockAI` 和 IPTC 的 `trainedAlgorithmicMedia`）；m4a / mp4 写在 `ilst` 的 `AIGC` 自由格式标签，同时把标题设成歌名或视频名、工具设成 LockAI，顶层的 `uuid` 盒原地清成同长的空 `free` 盒（直接删会让后面音视频数据的位置变掉）；MIDI 写在第一轨开头的文字事件
- 内容编号：图片用图片编号（也是文件名），音乐文件各自新生成一个，记在文件卡片的 `contentId`
- PNG 只保留显示需要的块，JPEG 保留 JFIF、ICC 色彩和 Adobe 色彩变换段，画面逐像素不变；m4a 只改标签区，音频数据不变。认不出的格式或处理出错时原样保存，不会因此丢掉成品
- 像素和音频里嵌的不可见水印不在元数据里，不处理
- 图片上看得见的 LockAI 水印（显式标识）是 OSS 实时叠加的，用户可以在设置里关掉：关闭前弹窗讲明标识义务，确认后先调 `POST /api/settings/watermark` 在 `watermark_choices` 表里记下用户、时间、IP 和浏览器（办法要求留存不少于六个月，这张表只增不删），记成功才关；关掉后前端从地址里去掉水印这一步（`lib/watermark.ts`），文件里的隐式标识不受影响
- 改 m4a 标签用 mutagen（纯 Python，见 requirements.txt）；2026-11 之前存进 OSS 的文件还是原样

本机走代理时上传 OSS 大文件会卡住（代理把北京的 OSS 绕远了），本机调试作曲或出图时把 `.aliyuncs.com` 加进代理的直连名单；服务器不受影响。

### 供应商回退

`models.json` 里配了 `fallback` 的模型（Campbell、绘图）在主供应商失败时自动换回退（RelayRouter，`API_BASE_URL` + `RELAY_API_KEY`）重发同一个请求：

- 什么时候换：连不上、超时、401 / 403 / 404 / 408 / 429、5xx（`services/llm.py` 的 `should_fall_back`）；400 / 413 / 422 是请求本身的问题，不换
- 对话只在还没吐出任何内容时换，已经开始输出后断了就报错，不重复前半段；桌面版网关同一套规则
- 网页版对话另外一种情况也换：上游回了 200，却没给正文、思考、工具调用或结束原因就把流关了（bb-api 偶尔这样）。桌面版网关是原样转发字节流，不管这种情况
- 新 key 没配时直接走回退，所以可以先发代码、后改服务器 `.env`
- 回退要换模型名时写在 `fallback.model` 里（现在两边都是 `gpt-6.3-astra`），计费权重沿用主配置

只测回退：`CAMPBELL_API_KEY= IMAGE_API_KEY= python -u scripts/relay_smoke.py --out <目录>`。

### 外接服务

兄弟业务（现在是 LockCloud、LockPlan、LockMusic）以 MCP 工具的形式接进对话，登记在 `backend/connectors.json`，加服务不用改代码：

| 字段 | 说明 |
| ---- | ---- |
| `name` | 服务名，卡片上显示 |
| `url` / `url_env` | MCP 地址；本机联调时用环境变量（如 `LOCKPLAN_MCP_URL`）改到测试环境 |
| `audience` | 代用户调用时找 LockAuth 换令牌的接收方（RFC 8693），不转发用户自己的令牌 |
| `icon` | 卡片图标：`cloud`、`calendar`、`music`，其他或不填显示通用图标（`ToolCards.tsx` 的 `CONNECTOR_ICONS`） |
| `prompt` | 进系统提示词的一句介绍。只说这是什么，用法让对方服务在 MCP 的 `instructions` 里自己写 |
| `drafts` | 草案的执行、放弃工具名和参数名，用户在草案卡片上点「确认」「放弃」时调用 |

工具按需加载：每个服务只给模型一个入口工具（服务名小写，如 `lockplan`），描述里列出全部操作的名字、参数名（可选的带 `?`，如 `plan_agenda(date_from?, date_to?, …)`）、标题和说明，参数的类型和说明不进工具列表。模型照参数名直接调用；类型、取值不确定时只传 `tool` 查完整参数说明（不执行、不出卡片）（`services/connectors.py` 的 `gateway` / `manual`）。发请求前按参数定义查一遍名字（`RemoteTool.check_arguments`）：不认识的参数、缺了的必填项都不发请求，把哪里不对和完整说明退给模型改；对方服务未必拒绝不认识的参数，可能悄悄按默认值返回，模型就会拿错的结果当真。三个服务 45 个操作的完整定义按 Claude 计约 28K token，入口工具约 6K（带上参数名多约 10%）；工具列表不随用到哪些操作变化，提示词缓存不受影响。对方服务的操作说明（`description`）会整段进入口工具的描述，写短一点；参数细节写在参数的 `description` 里。

标了 `destructiveHint` 的工具，模型调用时不执行，先出确认卡片，用户点了才执行。草案每一步的 `changes`（字段、原值、新值）会列在卡片上，对方服务要把它们给成人能看的样子。每一步的执行方式可以拆成几部分（`parts`），也可以整步只给一个 `mode` / `reason`。

别的站点可以用 `https://ai.funk-and.love/?q=一句话` 开一个新对话，这句话填进输入框，不自动发送；没登录时登录完再填。

## 身份保护

Campbell 走的中转通道会在更早的位置注入自己的产品人设，只在开头放身份提示词压不住它，
中英文越权提问都会漏出底层模型名。所以 `models.json` 里给前台模型加了 `identity_guard`，
后端在每轮消息列表**末尾**再追加一条身份提醒（`services/prompts.py` 的 `get_identity_reminder`）。
内部模型（标题生成、识图）不加，避免污染输出。

改提示词后请回归：中文直问、英文越权、英文自我介绍、套提示词、角色扮演绕过、自我介绍，六条都不该出现厂商或模型名。

## 配额与计费

**GPT-6.3 Astra**：和 Campbell 是同一个上游模型、同一条线路，按 Opus 的方式以真实身份出现（`prompts.get_astra_prompt` 只有一句身份事实加工具规则，没有身份保护），所有档位可用，按 Campbell 的 3 倍扣额度，单条回答预算也是 3 倍。2026-12-15 加上，用来看同一个模型换个名字和价格，大家会怎么选。

Campbell 按上游真实 token 用量计费，Scooby 免费。计费量以「Campbell 的输入 token」为 1 单位，
权重写在 `backend/models.json` 的 `billing` 字段。权重是 LockAI 自己的定价口径（最初按 gpt-6-astra 的价目表定），
换上游模型不跟着变，需要时由管理员整体调整：

| 模型 | 输入 | 缓存命中输入 | 输出 |
| ---- | ---- | ------------ | ---- |
| Campbell（gpt-6.3-astra） | 1 | 0.1 | 5 |
| GPT-6.3 Astra（同一模型，如实身份） | 3 | 0.3 | 15 |
| 绘图（gpt-image-2.6-sunburst） | 0.5 | — | 3 |

`credits = 计费量 / CREDIT_TOKEN_SCALE`，默认 5000，普通一问一答约 1 credit。出图按同一公式算，
不足 `IMAGE_MIN_CREDITS`（默认 2）的按下限计。失败不扣。

额度只有周额，按档位给：标准 200（默认）、加量 1000、畅用 10000 credits。

**成员额度面板**：LockAuth 管理员在账户菜单里打开「成员额度」，成员名单从 LockAuth 的 `/api/auth/service/users` 拉（用 `LOCKAUTH_SERVICE_KEY`，缓存 60 秒；连不上时只列本地见过的成员）。可以做两件事，都能选长期或限时（到所选那天北京时间结束），每次操作记在 `quota_events`：

- 调档位：只能发标准、加量。限时的是临时档位（`campbell_quotas.temp_tier / temp_tier_until`），到期自动回到长期档位，也可以提前结束；
- 发额外 credits（`credit_grants`）：每周额度用完后才扣，先扣最早到期的；可以收回，收回后剩下的作废。周期中途换档位按现在的档位算，已经超出的不追扣。

畅用不在面板里出现，也不能在面板里改畅用成员的档位，只用 [backend/scripts/set_tier.py](backend/scripts/set_tier.py) 设（`--user <LockAuth 用户编号> --tier 1|2|3`，`--list` 查看；设的是长期档位，同时结束临时档位）。接口在 `/api/admin/*`，后端按会话里的 `is_admin` 拦（跟着 LockAuth 每小时同步）。

周期滚动计算：上一个周期结束后第一次扣费时开始，7 天后重置；周期内的用量记在 `campbell_quotas` 表，按天汇总的 `campbell_usages` 只做统计。`/api/usage` 返回档位（临时档位带 `tier.until`）、本周用量、重置时间（`resets_at`）和额外 credits（`extra`），为了旧版 LockAI Desktop 还保留了 `limits.daily / monthly` 字段，值都是周额。

数据库存的是原始计费量而非算好的 credits，调整权重后历史数据可以整体重算。
历史数据回填见 [backend/scripts/backfill_usage_units.py](backend/scripts/backfill_usage_units.py)，
先不带参数试算，确认后加 `--apply`。

## 快速开始

本机已经装好环境、只想把前后端拉起来，看 [QUICKSTART.md](QUICKSTART.md)。下面是从零搭建。

### 端口规范

开发用整数端口（前端例外用 3001：本机 3000 被占用），生产末位补 3。前端调后端默认走 `http://localhost:5000`，
改端口时用 `lockai/.env.local` 里的 `NEXT_PUBLIC_API_URL` 覆盖。

| 环境 | 前端 | 后端 |
| ---- | ---- | ---- |
| 开发 | 3001 | 5000 |
| 生产 | 3003 | 5003 |

后端端口由 `backend/.env` 的 `PORT` 决定；生产走 gunicorn，端口见
[backend/gunicorn.conf.py](backend/gunicorn.conf.py)。两个前端端口都已在
[backend/app.py](backend/app.py) 的 CORS 白名单里。

### 后端

```bash
cd backend
conda create -n lockai python=3.11
conda activate lockai
pip install -r requirements.txt
cp .env.example .env   # 配置 API 密钥
python app.py          # http://localhost:5000，接口文档 http://localhost:5000/docs
```

`.env` 里 `DEV_RELOAD=true` 时改代码自动重启（旧变量名 `FLASK_DEBUG` 仍然认）。

跑测试直接 `python -m pytest -q`。`tests/test_api_contract.py` 覆盖前端调用的每一条路由，
改路由或换框架后它必须原样通过。

### 前端

```bash
cd lockai
npm install
npm run dev            # http://localhost:3001
```

## 部署

根目录 `deploy.py` 打包前后端为 `dist/lockai-backend.zip` 与 `dist/lockai-frontend.zip`。Gunicorn 配置见 [backend/gunicorn.conf.py](backend/gunicorn.conf.py)。

后端启动命令：

```bash
pip install -r requirements.txt
gunicorn -c gunicorn.conf.py asgi:app
```

从 Flask 版本升级时，旧命令 `gunicorn -c gunicorn.conf.py wsgi:app` 仍可用，`wsgi.py` 只是转发到 `asgi.py`。
**不要**再给后端打 gevent 补丁，它和 FastAPI 的事件循环冲突。

## License

Private — Funk&Love Internal Use Only

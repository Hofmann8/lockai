// Chat messages
export interface SearchSource {
  title: string;
  url: string;
  site: string;
  icon?: string;
}

export interface SearchToolTrace {
  kind: 'search';
  query: string;
  /** 非默认引擎的简称（海外 / 新闻 / 权威），默认的中文网页搜索不带 */
  engine?: string;
  /** 模型调工具前说的那句"我去查一下…"，显示在卡片上方 */
  preamble?: string;
  status: 'running' | 'done';
  success?: boolean;
  startedAtMs?: number;
  durationSeconds?: number;
  sources?: SearchSource[];
}

export interface ImageGenRequest {
  subject?: string;
  details?: string;
  style?: string;
  composition?: string;
  camera?: string;
  lighting?: string;
  colorTone?: string;
  background?: string;
  textOverlay?: string;
  negativePrompt?: string;
  prompt?: string;
  imageConfig?: {
    aspectRatio?: string;
    imageSize?: string;
  };
}

export interface ImageEditRequest {
  instruction?: string;
  sourceImageId?: string;
  sourceScope?: 'current_upload' | 'latest_tool_image' | 'latest_user_upload' | 'latest_any';
  sourceHint?: string;
  sourceIndex?: number;
  preserve?: string;
  negativePrompt?: string;
  imageConfig?: {
    aspectRatio?: string;
    imageSize?: string;
  };
}

export interface ImageGenToolTrace {
  kind: 'image_gen';
  preamble?: string;
  assetId?: string;
  mode?: 'generate' | 'edit';
  prompt: string;
  status: 'running' | 'done';
  success?: boolean;
  startedAtMs?: number;
  durationSeconds?: number;
  request?: ImageGenRequest;
  editRequest?: ImageEditRequest;
  resolvedEditRequest?: ImageEditRequest;
  url?: string;
  blurredUrl?: string;
  sourceLabel?: string;
  sourceImageId?: string;
  sourceImageUrl?: string;
  outputWidth?: number;
  outputHeight?: number;
  outputAspectRatio?: string;
  modelLabel?: string;
}

/** 沙箱交付的成品文件 / 用户上传的附件 */
export interface FileArtifact {
  name: string;
  url?: string;
  size: number;
  mime?: string;
  /** 交付的成品：在沙箱 outputs/ 里的相对路径；用户上传的文件夹：在文件夹里的相对路径（沙箱 inputs/ 下同样的位置） */
  path?: string;
  /** Word / PPT 交付时额外转出来的 PDF，网页预览用 */
  preview?: string;
  error?: string;
  /** 作曲生成的歌：有这个就用音乐播放器打开 */
  music?: MusicMeta;
}

export interface MusicMeta {
  title: string;
  style?: string;
  instrumental?: boolean;
  /** 带 [Verse] / [Chorus] 这类段落标记 */
  lyrics?: string;
  cover?: string;
  duration?: number;
  /** Suno 里的编号：之后续写、分轨要用 */
  clipId?: string;
  /** 同一次作曲的第几个版本 */
  version?: number;
}

export interface ShellToolTrace {
  kind: 'shell';
  id: string;
  command: string;
  /** 模型给这一步起的简短标题 */
  title?: string;
  preamble?: string;
  status: 'running' | 'done';
  success?: boolean;
  background?: boolean;
  /** 这一步新开了环境（created）或从快照恢复了工作区（restored） */
  env?: 'created' | 'restored';
  output?: string;
  exitCode?: number;
  seconds?: number;
  files?: FileArtifact[];
  previewUrl?: string;
  shown?: number;
  startedAtMs?: number;
  durationSeconds?: number;
  /** 上一步结束到这一步开始之间模型准备它的时间（写命令和正文、等上游）和输出 token，不含思考 */
  prepSeconds?: number;
  prepTokens?: number;
  /** 执行助手做的步骤：属于哪一块派出去的工作（TaskToolTrace.id） */
  taskId?: string;
}

/** 统筹模型派给执行助手的一块工作；执行助手的每一步是带 taskId 的 ShellToolTrace */
export interface TaskToolTrace {
  kind: 'task';
  id: string;
  title: string;
  /** 统筹模型写的任务说明 */
  task: string;
  /** 执行助手的名字（Scooby 2.5） */
  model?: string;
  status: 'running' | 'done';
  success?: boolean;
  /** 执行助手交回的报告 */
  report?: string;
  seconds?: number;
  startedAtMs?: number;
}

/** 作曲的一个版本：一次提交出两个 */
export interface MusicTrackProgress {
  /** 0~100 */
  progress: number;
  done: boolean;
  /** 秒，完成后才有 */
  duration?: number;
}

/** 作曲、编辑（续写、局部重写…）、分轨、音效 */
export type MusicAction =
  | 'generate' | 'extend' | 'replace_section' | 'remaster' | 'add_vocals' | 'add_backing'
  | 'hum_to_song' | 'mashup' | 'same_voice' | 'stems' | 'stems_all' | 'sound';

export interface MusicToolTrace {
  kind: 'music';
  id: string;
  /** 没有时是作曲（早期的记录） */
  action?: MusicAction;
  /** 编辑、分轨的源文件（沙箱里的路径） */
  source?: string;
  /** 正式生成前后的准备步骤：读取音频、拼成完整一首… */
  phase?: string;
  title: string;
  /** 风格标签 */
  style?: string;
  instrumental?: boolean;
  preamble?: string;
  status: 'running' | 'done';
  success?: boolean;
  tracks?: MusicTrackProgress[];
  /** 转存好的音频，和沙箱交付的文件一起放在交付区 */
  files?: FileArtifact[];
  error?: string;
  modelLabel?: string;
  startedAtMs?: number;
  durationSeconds?: number;
}

export interface VideoToolTrace {
  kind: 'video';
  id: string;
  title: string;
  prompt?: string;
  resolution?: string;
  aspectRatio?: string;
  /** 视频时长（秒） */
  duration?: number;
  /** 图生视频用的图（assetId 或沙箱路径） */
  image?: string;
  /** 0~100 */
  progress?: number;
  preamble?: string;
  status: 'running' | 'done';
  success?: boolean;
  files?: FileArtifact[];
  error?: string;
  modelLabel?: string;
  startedAtMs?: number;
  durationSeconds?: number;
}

/** 外接服务（LockCloud 等）草案里的一步：direct 直接改，request 发修改申请，noop 已是这样，blocked 做不了 */
export interface ConnectorDraftPart {
  mode: string;
  reason?: string;
  count?: number;
  files?: string[];
}

/** 草案里一步改了哪个字段：字段名和前后的值由对方服务给成人能看的样子 */
export interface ConnectorDraftChange {
  field: string;
  before?: unknown;
  after?: unknown;
}

export interface ConnectorDraft {
  id: string;
  title: string;
  /** pending / expired / applying / applied / discarded / undoing / undone */
  status: string;
  link?: string;
  expires_at?: string;
  /** 一步可以拆成几部分（parts），也可以整步只有一个 mode / reason（LockMusic 这样给） */
  steps: { step: number; title: string; parts?: ConnectorDraftPart[]; mode?: string; reason?: string; changes?: ConnectorDraftChange[] }[];
  result?: { step: number; mode?: string; ok?: number; skipped?: number; failed?: string[]; note?: string }[];
  can_undo?: boolean;
}

export interface ConnectorPreview {
  url: string;
  link?: string;
  label?: string;
}

export interface ConnectorToolTrace {
  kind: 'connector';
  id: string;
  /** 服务名，如 LockCloud */
  service: string;
  /** 卡片图标名（connectors.json 的 icon） */
  icon?: string;
  tool: string;
  /** 工具的标题（annotations.title），如「列出活动」 */
  title: string;
  arguments?: Record<string, unknown>;
  status: 'running' | 'done';
  success?: boolean;
  error?: string;
  /** auth：登录过期；unavailable：服务连不上 */
  failure?: string;
  draft?: ConnectorDraft;
  previews?: ConnectorPreview[];
  /** 模型调了执行类的工具，还没执行，等用户在卡片上点确认 */
  confirm?: { tool: string };
  /** 用户在卡片上点过的 */
  decision?: 'confirmed' | 'cancelled';
  preamble?: string;
  startedAtMs?: number;
  durationSeconds?: number;
}

/** 用户在外接工具卡片上点确认 / 放弃 */
export interface CardAction {
  message_id: string;
  trace_index: number;
  choice: 'confirm' | 'cancel';
}

/** 回答进行中用户直接发的补充：在送达的位置显示（送达时模型正在两步之间） */
export interface NoteToolTrace {
  kind: 'note';
  id: string;
  text: string;
  status: 'done';
  success?: boolean;
}

export type ToolTrace = SearchToolTrace | ImageGenToolTrace | ShellToolTrace | TaskToolTrace | MusicToolTrace | VideoToolTrace | ConnectorToolTrace | NoteToolTrace;

export interface ChatMessage {
  id: string;
  /** 流式期间的临时 id；回答结束换成服务端 id 后仍用它做 React key，避免重挂载闪烁 */
  clientKey?: string;
  role: 'user' | 'assistant';
  content: string;
  images?: string[];
  files?: FileArtifact[];
  tool_trace?: ToolTrace[];
  /** 思考文字只在停止生成时随消息存档，界面不显示 */
  reasoning?: string;
  reasoning_seconds?: number;
  reasoning_tokens?: number;
  /** 模型自己选择不回复：正文为空，界面只留操作按钮 */
  silent?: boolean;
  /** 回答被停下的原因（user：用户点了停止），下一轮历史里据此告诉模型上次没做完 */
  stopped?: string;
  timestamp: Date;
}

// Chat session
export interface ChatSession {
  id: string;
  title: string;
  model_id: string;
  pinned?: boolean;
  /** 这段对话正在后台回答 */
  running?: boolean;
  messages: ChatMessage[];
  createdAt: Date;
  updatedAt: Date;
}

export type ThinkingLevel = 'fast' | 'standard' | 'deep';

export interface ChatModel {
  id: string;
  name: string;
  description: string;
  available: boolean;
  is_default: boolean;
  thinking_mode: 'always' | 'never' | 'optional';
  default_thinking?: boolean;
  tags?: string[];
  supports_reasoning_effort?: boolean;
  /** 至少要哪个额度档位（1 标准 / 2 加量 / 3 畅用） */
  min_tier?: number;
  /** 当前用户的档位还用不了 */
  locked?: boolean;
  locked_note?: string;
  /** 相对 Campbell 的计费倍数；大于 1 时菜单里标出来 */
  cost_multiplier?: number;
}

// Chat request/response
export interface ChatRequest {
  message: string;
  images?: string[];
  history?: ChatMessage[];
  model_id?: string;
  user_id?: string;
  session_id?: string;
  thinking?: boolean;
  reasoning_effort?: 'high' | 'max';
  current_message_id?: string;
  files?: FileArtifact[];
  /** 同时回答已满时，用户选了要停下的那段对话 */
  evict?: string;
  /** 用户在外接工具卡片上点了确认 / 放弃 */
  action?: CardAction;
}

export interface ChatResponse {
  message: string;
  error?: string;
}

export interface RealtimeAsrSessionResponse {
  session_id: string;
  sample_rate: number;
  format: string;
  error?: string;
}

export interface RealtimeAsrEvent {
  type: 'started' | 'partial' | 'final' | 'complete' | 'error' | 'heartbeat';
  text?: string;
  message?: string;
  ts?: number;
  session_id?: string;
}

// Streaming events
export interface StreamMessageStartEvent {
  type: 'message_start';
  message_id: string;
}

export interface StreamContentDeltaEvent {
  type: 'content_delta';
  delta: string;
}

export interface StreamReasoningDeltaEvent {
  type: 'reasoning_delta';
  delta: string;
}

/** 每轮结束后累计的思考用时和思考 token（上游报的，或按思考文字数的） */
export interface StreamReasoningStatsEvent {
  type: 'reasoning_stats';
  seconds: number;
  tokens: number;
}

export interface StreamSearchStartEvent {
  type: 'search_start';
  message_id?: string;
  query: string;
  engine?: string;
  preamble?: string;
}

export interface StreamSearchEndEvent {
  type: 'search_end';
  message_id?: string;
  query: string;
  success: boolean;
  sources?: SearchSource[];
}

export interface StreamImageGenStartEvent {
  type: 'image_gen_start';
  message_id?: string;
  preamble?: string;
  prompt: string;
  mode?: 'generate' | 'edit';
  assetId?: string;
  request?: ImageGenRequest;
  editRequest?: ImageEditRequest;
  modelLabel?: string;
}

export interface StreamImageGenEndEvent {
  type: 'image_gen_end';
  message_id?: string;
  prompt: string;
  mode?: 'generate' | 'edit';
  success: boolean;
  assetId?: string;
  url?: string;
  blurredUrl?: string;
  request?: ImageGenRequest;
  editRequest?: ImageEditRequest;
  resolvedEditRequest?: ImageEditRequest;
  sourceLabel?: string;
  sourceImageId?: string;
  sourceImageUrl?: string;
  outputWidth?: number;
  outputHeight?: number;
  outputAspectRatio?: string;
  modelLabel?: string;
}

export interface StreamTaskStartEvent {
  type: 'task_start';
  id: string;
  title: string;
  task: string;
  model?: string;
}

export interface StreamTaskEndEvent {
  type: 'task_end';
  id: string;
  success: boolean;
  report?: string;
  seconds?: number;
}

export interface StreamConnectorStartEvent {
  type: 'connector_start';
  message_id?: string;
  id: string;
  service: string;
  icon?: string;
  tool: string;
  title: string;
  arguments?: Record<string, unknown>;
  preamble?: string;
}

export interface StreamConnectorEndEvent {
  type: 'connector_end';
  message_id?: string;
  id: string;
  success: boolean;
  error?: string;
  failure?: string;
  draft?: ConnectorDraft;
  previews?: ConnectorPreview[];
  confirm?: { tool: string };
}

/** 卡片上的确认 / 放弃生效了（message_id 是那张卡片所在的消息） */
export interface StreamCardDecidedEvent {
  type: 'card_decided';
  message_id: string;
  trace_index: number;
  decision: 'confirmed' | 'cancelled';
}

export interface StreamVideoStartEvent {
  type: 'video_start';
  message_id?: string;
  id: string;
  title: string;
  prompt?: string;
  resolution?: string;
  aspectRatio?: string;
  duration?: number;
  modelLabel?: string;
  preamble?: string;
}

export interface StreamVideoProgressEvent {
  type: 'video_progress';
  message_id?: string;
  id: string;
  progress: number;
}

export interface StreamVideoEndEvent {
  type: 'video_end';
  message_id?: string;
  id: string;
  success: boolean;
  progress?: number;
  files?: FileArtifact[];
  error?: string;
}

export interface StreamMusicStartEvent {
  type: 'music_start';
  message_id?: string;
  id: string;
  action?: MusicAction;
  source?: string;
  title: string;
  style?: string;
  instrumental?: boolean;
  modelLabel?: string;
  preamble?: string;
}

export interface StreamMusicProgressEvent {
  type: 'music_progress';
  message_id?: string;
  id: string;
  tracks: MusicTrackProgress[];
  phase?: string;
}

export interface StreamMusicEndEvent {
  type: 'music_end';
  message_id?: string;
  id: string;
  success: boolean;
  tracks?: MusicTrackProgress[];
  files?: FileArtifact[];
  error?: string;
}

export interface StreamShellStartEvent {
  type: 'shell_start';
  message_id?: string;
  id: string;
  command: string;
  title?: string;
  taskId?: string;
  background?: boolean;
  preamble?: string;
  prepSeconds?: number;
  prepTokens?: number;
}

export interface StreamShellEnvEvent {
  type: 'shell_env';
  id: string;
  state: 'created' | 'restored';
}

export interface StreamShellOutputEvent {
  type: 'shell_output';
  id: string;
  delta: string;
}

export interface StreamShellEndEvent {
  type: 'shell_end';
  id: string;
  success: boolean;
  output?: string;
  exitCode?: number;
  seconds?: number;
  files?: FileArtifact[];
  previewUrl?: string;
  shown?: number;
}

export interface StreamMessageEndEvent {
  type: 'message_end';
  message_id: string;
  /** 中途停下的原因：user 用户停止 / evicted 被新回答挤掉 / timeout 超时 / discard / deleted */
  stopped?: string;
  /** 模型自己选择不回复 */
  silent?: boolean;
}

/** 补充送达：模型在两步之间收到了，界面在当前位置显示它 */
export interface StreamNoteDeliveredEvent {
  type: 'note_delivered';
  message_id?: string;
  id: string;
  text: string;
}

/** 回答结束时还没送达的补充：放回待发队列，按新消息发 */
export interface StreamNotesReturnedEvent {
  type: 'notes_returned';
  message_id?: string;
  notes: { id: string; text: string }[];
}

/** 回到正在后台回答的会话：先重放已有事件（resume … replay_done），再接实时的 */
export interface StreamResumeEvent {
  type: 'resume';
  /** 这一轮开始的时间（毫秒时间戳） */
  started_at: number;
  /** 服务端当前时间，用来把事件时间戳换算到本机时钟 */
  now: number;
}

export interface StreamReplayDoneEvent {
  type: 'replay_done';
}

/** 给用户的提示，比如同时回答的对话太多、有一条被停下了 */
export interface StreamNoticeEvent {
  type: 'notice';
  message: string;
}

export interface StreamTitleUpdateEvent {
  type: 'title_update';
  title: string;
}

export interface StreamErrorEvent {
  type: 'error';
  message: string;
  code?: string;
}

export type StreamEvent =
  | StreamMessageStartEvent
  | StreamContentDeltaEvent
  | StreamReasoningDeltaEvent
  | StreamReasoningStatsEvent
  | StreamSearchStartEvent
  | StreamSearchEndEvent
  | StreamImageGenStartEvent
  | StreamImageGenEndEvent
  | StreamShellStartEvent
  | StreamShellEnvEvent
  | StreamShellOutputEvent
  | StreamShellEndEvent
  | StreamTaskStartEvent
  | StreamTaskEndEvent
  | StreamMusicStartEvent
  | StreamMusicProgressEvent
  | StreamMusicEndEvent
  | StreamVideoStartEvent
  | StreamVideoProgressEvent
  | StreamVideoEndEvent
  | StreamConnectorStartEvent
  | StreamConnectorEndEvent
  | StreamCardDecidedEvent
  | StreamNoteDeliveredEvent
  | StreamNotesReturnedEvent
  | StreamMessageEndEvent
  | StreamTitleUpdateEvent
  | StreamResumeEvent
  | StreamReplayDoneEvent
  | StreamNoticeEvent
  | StreamErrorEvent;

/** 后台回答的事件都带服务端时间戳，重放时用它还原各步的起止时间 */
export type TimedStreamEvent = StreamEvent & { ts?: number };

// Auth state
export interface AuthState {
  isAuthenticated: boolean;
  user?: {
    id?: string;
    name: string;
    email: string;
    avatarUrl?: string;
    isAdmin?: boolean;
  };
}

// Chat page state
export interface ChatState {
  messages: ChatMessage[];
  isLoading: boolean;
  error: string | null;
}

// Errors
export interface ErrorResponse {
  error: string;
  code: string;
  details?: string;
}

/**
 * 一轮回答在本端的阶段：发出去 / 接上时 live，离开这段对话时 detached（后台照样做完），收尾时 end。
 * 侧栏的"在回答"取它和服务端列表的并集。
 */
export type RunPhase = 'live' | 'detached' | 'end';

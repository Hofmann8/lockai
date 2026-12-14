import {
  ChatModel,
  ChatRequest,
  ChatResponse,
  FileArtifact,
  RealtimeAsrEvent,
  RealtimeAsrSessionResponse,
  TimedStreamEvent,
} from '@/types';
import { authFetch } from './auth';

const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:5000';

/**
 * 直传 OSS：后端签一个限时上传地址，文件从浏览器直接进桶，不经过服务器；传完让后端核对大小。
 * 返回 /api/upload-done 的结果，失败时 null。
 */
async function directUpload<T>(
  blob: Blob,
  ticketBody: { kind: 'image' | 'file'; name?: string; mime?: string; session_id?: string; path?: string },
): Promise<T | null> {
  const ticketRes = await authFetch(`${API_BASE_URL}/api/upload-url`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...ticketBody, size: blob.size }),
  });
  if (!ticketRes.ok) return null;
  const ticket: { upload_url: string; key: string; content_type: string } = await ticketRes.json();
  // Content-Type 签进了地址，必须原样带上
  const put = await fetch(ticket.upload_url, { method: 'PUT', headers: { 'Content-Type': ticket.content_type }, body: blob });
  if (!put.ok) return null;
  const doneRes = await authFetch(`${API_BASE_URL}/api/upload-done`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key: ticket.key }),
  });
  if (!doneRes.ok) return null;
  return (await doneRes.json()) as T;
}

/**
 * 上传图片（直接给模型看），返回公开 URL
 */
export async function uploadImage(
  base64DataUrl: string,
  _userId?: string,
  sessionId?: string,
): Promise<string | null> {
  try {
    const blob = await (await fetch(base64DataUrl)).blob();
    const data = await directUpload<{ url?: string }>(blob, { kind: 'image', mime: blob.type, session_id: sessionId });
    return data?.url || null;
  } catch {
    return null;
  }
}

/**
 * 上传任意附件（文档、表格、音视频…），给沙箱处理。返回 {name, path?, url, size, mime}
 * path 是文件夹上传时在文件夹里的相对路径，沙箱 inputs/ 里按它还原目录结构。
 */
export async function uploadFile(file: File, _userId?: string, sessionId?: string, path?: string): Promise<FileArtifact | null> {
  try {
    const data = await directUpload<FileArtifact>(file, {
      kind: 'file', name: file.name, mime: file.type || undefined, session_id: sessionId, path: path || undefined,
    });
    return data?.url ? data : null;
  } catch {
    return null;
  }
}

export async function getModels(): Promise<ChatModel[]> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/models`);
    if (!res.ok) return [];
    const data = await res.json();
    return Array.isArray(data.models) ? data.models : [];
  } catch {
    return [];
  }
}

export interface CampbellUsage {
  /** 额度档位：1 标准 / 2 加量 / 3 畅用，由管理员设置；until 是临时档位的到期时间 */
  tier: { level: number; name: string; weekly: number; until?: string | null };
  /** 当前周期：上个周期结束后第一次扣费时开始，7 天后重置；还没开始时两个时间都是 null */
  week: { units: number; credits: number; started_at: string | null; resets_at: string | null };
  /** 管理员单独发的额外 credits：每周额度用完后才扣 */
  extra?: { balance: number; grants: Array<{ remaining: number; credits: number; expires_at: string | null }> };
  today: { day: string; chat_calls: number; image_calls: number; units: number; credits: number };
  month: { month: string; chat_calls: number; image_calls: number; units: number; credits: number };
  limits: { weekly: number; tokens_per_credit: number; image_min_credits: number };
  remaining: { weekly: number };
  resets_at: string | null;
}

export async function getUsage(userId: string): Promise<CampbellUsage | null> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/usage?user_id=${encodeURIComponent(userId)}`);
    if (!res.ok) return null;
    return (await res.json()) as CampbellUsage;
  } catch {
    return null;
  }
}

/* ---------------- 管理面板：成员档位与额外 credits ---------------- */

export interface TierInfo {
  level: number;
  name: string;
  weekly: number;
}

export interface AdminTier extends TierInfo {
  /** 临时档位的到期时间（那天结束时）；长期档位为 null */
  until: string | null;
  /** 长期档位 */
  base: TierInfo;
  /** 能不能在面板里调（畅用不能） */
  editable: boolean;
}

export interface AdminMember {
  id: string;
  name: string;
  email: string;
  avatar_url: string | null;
  is_admin: boolean;
  is_active: boolean;
  tier: AdminTier;
  week: { credits: number; limit: number; resets_at: string | null };
  extra: number;
}

export interface AdminMemberRow extends AdminMember {
  month_credits: number;
  /** 最近一次用 Campbell 的日期（YYYY-MM-DD） */
  last_used: string | null;
}

export interface AdminGrant {
  id: number;
  credits: number;
  used: number;
  remaining: number;
  expires_at: string | null;
  note: string | null;
  granted_by: string | null;
  created_at: string;
  revoked_at: string | null;
  status: 'active' | 'used_up' | 'expired' | 'revoked';
}

export interface AdminMemberDetail extends AdminMember {
  grants: AdminGrant[];
  events: Array<{ id: number; summary: string; admin: string | null; created_at: string }>;
  daily: Array<{ day: string; credits: number }>;
  grantable_tiers: TierInfo[];
}

export type AdminResult<T> = { ok: true; data: T } | { ok: false; error: string };

async function adminRequest<T>(path: string, init?: RequestInit): Promise<AdminResult<T>> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/admin${path}`, {
      ...init,
      headers: init?.body ? { 'Content-Type': 'application/json', ...init.headers } : init?.headers,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return { ok: false, error: (data as { error?: string }).error || '操作没有成功' };
    return { ok: true, data: data as T };
  } catch {
    return { ok: false, error: '网络不通，请稍后再试' };
  }
}

export const admin = {
  members: () =>
    adminRequest<{ members: AdminMemberRow[]; complete: boolean; grantable_tiers: TierInfo[] }>('/members'),
  member: (id: string) => adminRequest<AdminMemberDetail>(`/members/${encodeURIComponent(id)}`),
  /** until 为 'YYYY-MM-DD'（那天结束）或 null（长期） */
  setTier: (id: string, tier: number, until: string | null) =>
    adminRequest<AdminMemberDetail>(`/members/${encodeURIComponent(id)}/tier`, {
      method: 'PUT',
      body: JSON.stringify({ tier, until }),
    }),
  endTempTier: (id: string) =>
    adminRequest<AdminMemberDetail>(`/members/${encodeURIComponent(id)}/temp-tier`, { method: 'DELETE' }),
  grantCredits: (id: string, credits: number, until: string | null, note: string) =>
    adminRequest<AdminMemberDetail>(`/members/${encodeURIComponent(id)}/credits`, {
      method: 'POST',
      body: JSON.stringify({ credits, until, note }),
    }),
  revokeGrant: (id: string, grantId: number) =>
    adminRequest<AdminMemberDetail>(`/members/${encodeURIComponent(id)}/credits/${grantId}`, { method: 'DELETE' }),
};

/** 记下开关图片水印；记成功才算数（关闭水印要依法留存记录） */
export async function recordWatermarkChoice(userId: string, enabled: boolean): Promise<boolean> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/settings/watermark`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: userId, enabled }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

export async function createRealtimeAsrSession(): Promise<RealtimeAsrSessionResponse> {
  try {
    const response = await authFetch(`${API_BASE_URL}/api/asr/sessions`, {
      method: 'POST',
    });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      return {
        session_id: '',
        sample_rate: 16000,
        format: 'pcm',
        error: errorData.error || '创建实时语音会话失败',
      };
    }
    return response.json();
  } catch {
    return {
      session_id: '',
      sample_rate: 16000,
      format: 'pcm',
      error: '创建实时语音会话失败，请检查网络后重试',
    };
  }
}

export async function pushRealtimeAsrAudio(sessionId: string, audioChunk: ArrayBuffer): Promise<void> {
  const response = await authFetch(`${API_BASE_URL}/api/asr/sessions/${sessionId}/audio`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/octet-stream',
    },
    body: audioChunk,
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.error || '上传语音分片失败');
  }
}

export async function cancelRealtimeAsrSession(sessionId: string): Promise<void> {
  const response = await authFetch(`${API_BASE_URL}/api/asr/sessions/${sessionId}/cancel`, {
    method: 'POST',
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.error || '关闭实时语音会话失败');
  }
}

export function getRealtimeAsrStreamUrl(sessionId: string): string {
  return `${API_BASE_URL}/api/asr/sessions/${sessionId}/stream?history=1`;
}

export function parseRealtimeAsrEvent(eventData: MessageEvent<string>): RealtimeAsrEvent | null {
  try {
    return JSON.parse(eventData.data) as RealtimeAsrEvent;
  } catch {
    return null;
  }
}

/** 根据最后一轮问答要 3 条追问建议；失败时返回空数组 */
export async function fetchSuggestions(userMessage: string, assistantMessage: string, signal?: AbortSignal): Promise<string[]> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/chat/suggestions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_message: userMessage, assistant_message: assistantMessage }),
      signal,
    });
    if (!res.ok) return [];
    const data = await res.json();
    return Array.isArray(data.suggestions) ? data.suggestions.filter((s: unknown) => typeof s === 'string') : [];
  } catch {
    return [];
  }
}

export type StreamCallback = (event: TimedStreamEvent) => void;

function parseSSEChunk(buffer: string): { events: TimedStreamEvent[]; rest: string } {
  const normalized = buffer.replace(/\r/g, '');
  const blocks = normalized.split('\n\n');
  const rest = blocks.pop() || '';
  const events: TimedStreamEvent[] = [];

  for (const eventBlock of blocks) {
    if (!eventBlock.trim()) continue;
    const lines = eventBlock.split('\n');
    const dataLines = lines.filter((line) => line.startsWith('data: ')).map((line) => line.slice(6));
    if (dataLines.length === 0) continue;
    const dataLine = dataLines.join('\n').trim();
    if (!dataLine || dataLine === '[DONE]') continue;

    try {
      events.push(JSON.parse(dataLine) as TimedStreamEvent);
    } catch {
      // ignore malformed chunks
    }
  }

  return { events, rest };
}

/**
 * 流式发送聊天消息
 */
export async function sendChatMessageStream(
  request: ChatRequest,
  onEvent: StreamCallback,
  signal?: AbortSignal,
): Promise<void> {
  const response = await authFetch(`${API_BASE_URL}/api/chat/stream`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      message: request.message,
      images: request.images,
      files: request.files,
      history: request.history?.map((msg) => ({
        role: msg.role,
        content: msg.content,
        images: msg.images,
        files: msg.files,
        tool_trace: msg.tool_trace,
        silent: msg.silent,
        stopped: msg.stopped,
      })),
      model_id: request.model_id,
      user_id: request.user_id,
      session_id: request.session_id,
      thinking: request.thinking,
      reasoning_effort: request.reasoning_effort,
      current_message_id: request.current_message_id,
      evict: request.evict,
      action: request.action,
    }),
    signal,
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    onEvent({ type: 'error', message: errorData.error || '请求失败' });
    return;
  }
  await readEventStream(response, onEvent);
}

/** 逐条读出 SSE 事件 */
async function readEventStream(response: Response, onEvent: StreamCallback): Promise<void> {
  const reader = response.body?.getReader();
  if (!reader) {
    onEvent({ type: 'error', message: '无法读取响应' });
    return;
  }

  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (value) {
      buffer += decoder.decode(value, { stream: true });
    }

    const { events, rest } = parseSSEChunk(buffer);
    buffer = rest;

    for (const event of events) {
      onEvent(event);
    }

    if (done) break;
  }

  reader.releaseLock();

  if (buffer.trim()) {
    const { events } = parseSSEChunk(`${buffer}\n\n`);
    for (const event of events) {
      onEvent(event);
    }
  }
}

/**
 * 接上一段正在后台回答的对话：先重放已有的事件（resume … replay_done），再接实时的。
 * 这段对话已经没有在回答时返回 false。
 */
export async function resumeChatStream(sessionId: string, onEvent: StreamCallback, signal?: AbortSignal): Promise<boolean> {
  const response = await authFetch(`${API_BASE_URL}/api/chat/runs/${sessionId}/events`, { signal });
  if (response.status === 404) return false;
  if (!response.ok) {
    onEvent({ type: 'error', message: '没能接上正在进行的回答' });
    return true;
  }
  await readEventStream(response, onEvent);
  return true;
}

/** 停止正在后台回答的对话；discard 时连已写的部分也不保存（重新生成、编辑前用） */
export async function stopChatRun(sessionId: string, discard = false): Promise<void> {
  try {
    await authFetch(`${API_BASE_URL}/api/chat/runs/${sessionId}/stop`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ discard }),
      keepalive: true,
    });
  } catch {
    // 没停下来也不要紧：回答做完照样落库
  }
}

/**
 * 回答进行中直接发补充：不打断，等回答在两步之间送达。
 * 返回补充的 id；这一轮已经在收尾（closed）或网络不通（failed）时由调用方改成按新消息发
 */
export async function sendRunNote(sessionId: string, text: string): Promise<{ id: string } | 'closed' | 'failed'> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/chat/runs/${sessionId}/notes`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    });
    if (res.status === 409) return 'closed';
    if (!res.ok) return 'failed';
    const data = (await res.json()) as { id?: string };
    return data.id ? { id: data.id } : 'failed';
  } catch {
    return 'failed';
  }
}

/** 撤回还没送达的补充；已经送达的撤不回（返回 false） */
export async function withdrawRunNote(sessionId: string, noteId: string): Promise<boolean> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/chat/runs/${sessionId}/notes/${noteId}`, { method: 'DELETE' });
    if (!res.ok) return false;
    return Boolean(((await res.json()) as { withdrawn?: boolean }).withdrawn);
  } catch {
    return false;
  }
}

export interface RunningChat {
  session_id: string;
  title: string;
  /** 开始时间（毫秒时间戳） */
  started_at: number;
}

/** 正在后台回答的对话（跑得最久的在前）和同时回答的上限 */
export async function getRunningChats(userId: string): Promise<{ limit: number; runs: RunningChat[] }> {
  try {
    const res = await authFetch(`${API_BASE_URL}/api/chat/runs?user_id=${encodeURIComponent(userId)}`);
    if (!res.ok) return { limit: 3, runs: [] };
    return await res.json();
  } catch {
    return { limit: 3, runs: [] };
  }
}

/**
 * Send a chat message to the backend (非流式，保留兼容)
 */
export async function sendChatMessage(request: ChatRequest): Promise<ChatResponse> {
  const response = await authFetch(`${API_BASE_URL}/api/chat`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      message: request.message,
      images: request.images,
      history: request.history?.map((msg) => ({
        role: msg.role,
        content: msg.content,
        images: msg.images,
        tool_trace: msg.tool_trace,
        silent: msg.silent,
        stopped: msg.stopped,
      })),
      model_id: request.model_id,
      user_id: request.user_id,
      session_id: request.session_id,
      thinking: request.thinking,
      reasoning_effort: request.reasoning_effort,
      current_message_id: request.current_message_id,
    }),
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));

    if (response.status === 429) {
      return { message: '', error: 'AI 服务繁忙，请稍后重试' };
    }
    if (response.status === 503) {
      return { message: '', error: 'AI 服务暂时不可用，请稍后重试' };
    }
    if (response.status === 400) {
      return { message: '', error: errorData.error || '请求格式错误' };
    }

    return { message: '', error: errorData.error || '发送消息失败，请重试' };
  }

  return response.json();
}

/**
 * 生成会话标题
 */
export async function generateSessionTitle(
  sessionId: string,
  userMessage: string,
  assistantMessage: string,
): Promise<string | null> {
  try {
    const response = await authFetch(`${API_BASE_URL}/api/sessions/${sessionId}/generate-title`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        user_message: userMessage,
        assistant_message: assistantMessage,
      }),
    });

    if (response.ok) {
      const data = await response.json();
      return data.title;
    }
  } catch (e) {
    console.error('[API] 生成标题失败:', e);
  }
  return null;
}

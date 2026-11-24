import type { AuthState } from '@/types';

/**
 * 登录：LockAuth 的授权码流程整个在 LockAI 后端完成（OIDC + PKCE），浏览器里不出现 LockAuth 的令牌。
 * 后端登录成功后发一个 HttpOnly 的会话 cookie，页面只能问后端"现在登录的是谁"（/api/auth/me）。
 */

const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:5000';
const AUTH_CHANGE_EVENT = 'lockai_auth_change';
/** 旧版把 LockAuth 令牌存在 localStorage 里，换成会话 cookie 后清掉 */
const LEGACY_KEYS = ['lockai_token', 'lockai_auth'];

const signedOut: AuthState = { isAuthenticated: false };

let state: AuthState = signedOut;
let loading: Promise<AuthState> | null = null;

function setState(next: AuthState): void {
  state = next;
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent<AuthState>(AUTH_CHANGE_EVENT, { detail: next }));
}

function markSignedOut(): void {
  loading = Promise.resolve(signedOut);
  if (state.isAuthenticated) setState(signedOut);
}

/** 问后端当前登录的是谁；同一时刻只问一次，结果之后 getAuthState() 同步可取 */
export function loadAuth(force = false): Promise<AuthState> {
  if (loading && !force) return loading;
  if (typeof window !== 'undefined') for (const key of LEGACY_KEYS) localStorage.removeItem(key);
  loading = fetch(`${API_BASE_URL}/api/auth/me`, { credentials: 'include' })
    .then(async (res) => {
      if (!res.ok) return signedOut;
      const data = (await res.json()) as { user?: AuthState['user'] };
      return data.user ? { isAuthenticated: true, user: data.user } : signedOut;
    })
    .catch(() => signedOut)
    .then((next) => {
      setState(next);
      return next;
    });
  return loading;
}

/** 最近一次 loadAuth 的结果（AuthGuard 里的页面渲染时已经加载好） */
export function getAuthState(): AuthState {
  return state;
}

export function isAuthenticated(): boolean {
  return state.isAuthenticated;
}

/**
 * 去 LockAuth 登录（经 LockAI 后端），登录后回到 returnTo（站内路径，默认对话页）
 */
export function redirectToSSO(returnTo?: string): void {
  const next = returnTo?.startsWith('/') && !returnTo.startsWith('//') ? returnTo : '/chat';
  window.location.href = `${API_BASE_URL}/api/auth/login?next=${encodeURIComponent(next)}`;
}

/** 退出 LockAI（LockAuth 本身的登录不动） */
export async function logout(): Promise<void> {
  try {
    await fetch(`${API_BASE_URL}/api/auth/logout`, { method: 'POST', credentials: 'include' });
  } catch {
    // 网络不通也先在本地退出，会话 cookie 下次请求时由后端判断
  }
  markSignedOut();
}

/**
 * 调 LockAI 后端：带上会话 cookie。会话失效（401）就标成未登录，AuthGuard 会带回首页
 */
export async function authFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const res = await fetch(input, { ...init, credentials: 'include' });
  if (res.status === 401) markSignedOut();
  return res;
}

export function onAuthStateChange(callback: (state: AuthState) => void): () => void {
  const handle = (e: Event) => callback((e as CustomEvent<AuthState>).detail);
  window.addEventListener(AUTH_CHANGE_EVENT, handle);
  return () => window.removeEventListener(AUTH_CHANGE_EVENT, handle);
}

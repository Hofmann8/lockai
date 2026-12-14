/**
 * 别的站点带一句话进来开新对话：`/?q=…`。
 * 进站时先收起来并从地址栏去掉（登录要去 LockAuth 绕一圈，sessionStorage 在同一个标签页里跟着回来），
 * 到了新对话再填进输入框，不自动发送。刷新不会再填一次。
 */

const KEY = 'lockai-prefill';

export function capturePrefill(): void {
  if (typeof window === 'undefined') return;
  const url = new URL(window.location.href);
  const q = url.searchParams.get('q');
  if (q === null) return;
  try {
    if (q.trim()) sessionStorage.setItem(KEY, q);
  } catch {}
  url.searchParams.delete('q');
  history.replaceState(history.state, '', url.pathname + url.search + url.hash);
}

export function takePrefill(): string | null {
  try {
    const q = sessionStorage.getItem(KEY);
    if (q !== null) sessionStorage.removeItem(KEY);
    return q;
  } catch {
    return null;
  }
}

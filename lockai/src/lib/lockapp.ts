/**
 * LockApp 壳的类型声明和小工具，复制自 lockapp/web/lockapp.ts。
 * 约定见 lockapp/PWA_SPEC.md 和 lockapp/BRIDGE.md。
 *
 * closeOnBack 在原版上改了两处：叠在一起的弹层只关最上面那层；
 * 一个弹层关闭的同时打开另一个时，等前一个退掉历史记录再压入新的。
 */

export type HapticKind = 'light' | 'medium' | 'heavy' | 'selection' | 'success' | 'warning' | 'error';

export interface LockAppBridge {
  readonly version: string;
  readonly platform: 'android';
  readonly app: string;
  haptic(kind?: HapticKind): void;
  openExternal(url: string): void;
  home(): void;
  on(event: string, fn: (detail: unknown) => void): void;
  off(event: string, fn: (detail: unknown) => void): void;
}

declare global {
  interface Window {
    LockApp?: LockAppBridge;
  }
}

/** 是否运行在 LockApp 壳里。只用来调外观，不要用来分叉功能 */
export function inShell(): boolean {
  return typeof window !== 'undefined' && !!window.LockApp;
}

/** 是否以「应用」方式打开（壳，或 iOS / 安卓主屏幕上的 PWA） */
export function isStandalone(): boolean {
  if (typeof window === 'undefined') return false;
  return (
    inShell() ||
    window.matchMedia('(display-mode: standalone)').matches ||
    (navigator as Navigator & { standalone?: boolean }).standalone === true
  );
}

/** 触感反馈；没有壳时什么都不做 */
export function haptic(kind: HapticKind = 'light'): void {
  window.LockApp?.haptic(kind);
}

/** 正在进行的 history.back()；它落地之前不压入新记录，否则退掉的会是新记录 */
let pendingBack: Promise<void> | null = null;

function goBack(): void {
  const settled = new Promise<void>((resolve) => {
    const done = () => {
      window.removeEventListener('popstate', done);
      window.clearTimeout(timer);
      resolve();
    };
    // 没有可退的记录时不会有 popstate，不能一直等
    const timer = window.setTimeout(done, 400);
    window.addEventListener('popstate', done);
  });
  pendingBack = settled;
  void settled.then(() => {
    if (pendingBack === settled) pendingBack = null;
  });
  history.back();
}

/**
 * 弹层跟着返回键关闭（规范第 5 节）。打开时调用，返回的函数在弹层自己关闭时调用。
 *
 *   useEffect(() => { if (!open) return; return closeOnBack(() => setOpen(false)); }, [open]);
 */
export function closeOnBack(close: () => void): () => void {
  const key = `lockapp-layer-${Math.random().toString(36).slice(2)}`;
  let active = true;
  let pushed = false;
  let popped = false;
  const onPop = () => {
    // 记录还在，说明退掉的是叠在上面的弹层
    if (history.state?.[key]) return;
    popped = true;
    window.removeEventListener('popstate', onPop);
    close();
  };
  const push = () => {
    if (!active) return;
    history.pushState({ ...(history.state ?? {}), [key]: true }, '');
    pushed = true;
    window.addEventListener('popstate', onPop);
  };
  if (pendingBack) void pendingBack.then(push);
  else push();
  return () => {
    active = false;
    window.removeEventListener('popstate', onPop);
    if (pushed && !popped && history.state?.[key]) goBack();
  };
}

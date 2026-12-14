'use client';

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { createPortal } from 'react-dom';
import gsap from 'gsap';
import { useGSAP } from '@gsap/react';
import { ArrowUpRight, CalendarDays, ChevronDown, Clapperboard, Cloud, Download, Globe, ImageIcon, Loader2, Maximize2, Music, Plug, X, type LucideIcon } from 'lucide-react';
import type { CardAction, ConnectorDraftChange, ConnectorDraftPart,ConnectorPreview, ConnectorToolTrace, ImageGenToolTrace, MusicAction, MusicToolTrace, SearchSource, SearchToolTrace, VideoToolTrace } from '@/types';
import { cn } from '@/lib/cn';
import { generatedImageUrl, useWatermark } from '@/lib/watermark';
import { Collapse } from '@/components/ui/Collapse';
import { useHoldAnchor } from '@/lib/hooks/useScrollAnchor';
import { useCloseOnBack } from '@/lib/useCloseOnBack';

gsap.registerPlugin(useGSAP);

/* ------------------------------------------------------------------ */

/** 从 startedAt 开始计秒，只让用到它的小组件每秒重渲染 */
export function useElapsed(startedAtMs: number | undefined, running: boolean) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!running) return;
    // 重新开始计时时先对一下表，不然第一帧用的是上次停下时的旧时间
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);
  if (!running || !startedAtMs) return 0;
  return Math.max(0, Math.floor((now - startedAtMs) / 1000));
}

/** 42s · 3m32s · 1h05m */
export function formatSeconds(value: number): string {
  const s = Math.max(0, Math.round(value));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s`;
  return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`;
}

export function Seconds({ value }: { value: number }) {
  if (value <= 0) return null;
  return <span className="tabular-nums text-fg-faint">{formatSeconds(value)}</span>;
}

const playedPreambles = new Set<string>();

/**
 * 模型调工具前说的那句"我去查一下…"。流式时它先以正文出现，工具一开始就在原地
 * 从正文字号缩成卡片上方的一行说明。翻历史消息时直接是收好的样子。
 */
export function ToolPreamble({ text, live }: { text: string; live: boolean }) {
  const ref = useRef<HTMLParagraphElement>(null);
  // 同一句只演一次：单张卡片变成"搜索了 N 次"一组时会换组件重挂载，不能再演一遍
  const [play] = useState(() => live && !playedPreambles.has(text));
  useGSAP(() => {
    if (!play || !ref.current) return;
    playedPreambles.add(text);
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    // 起点和正文 .md 一致（15.5px / 1.78 行高 / 不透明），所以看起来是同一句话在收拢
    gsap.from(ref.current, {
      fontSize: '15.5px',
      lineHeight: '27.6px',
      opacity: 1,
      paddingLeft: 0,
      borderLeftWidth: 0,
      duration: 0.6,
      ease: 'power3.inOut',
    });
  }, { scope: ref });
  return (
    <p ref={ref} className="mb-1.5 border-l-2 border-line pl-2.5 text-[12.5px] leading-5 text-fg opacity-55">
      {text}
    </p>
  );
}

/* ------------------------------------------------------------------ */
/* 联网搜索 */
/* ------------------------------------------------------------------ */

function SourceIcon({ source, className }: { source: SearchSource; className?: string }) {
  const [failed, setFailed] = useState(false);
  const letter = (source.site || source.title || '?').replace(/^www\./, '').charAt(0).toUpperCase();
  if (source.icon && !failed) {
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        src={source.icon}
        alt=""
        onError={() => setFailed(true)}
        className={cn('h-4 w-4 rounded-full bg-surface object-cover ring-2 ring-bg', className)}
      />
    );
  }
  return (
    <span className={cn('flex h-4 w-4 items-center justify-center rounded-full bg-line-strong text-[9px] leading-none font-semibold text-fg ring-2 ring-bg', className)}>
      {letter}
    </span>
  );
}

export function SearchCard({ trace, settlingLabel }: { trace: SearchToolTrace; settlingLabel?: string }) {
  const running = trace.status === 'running';
  const elapsed = useElapsed(trace.startedAtMs, running);
  const [open, setOpen] = useState(false);
  const holdAnchor = useHoldAnchor();
  const sources = trace.sources ?? [];
  const query = trace.query.trim();

  return (
    <div className="my-3">
      {trace.preamble && <ToolPreamble text={trace.preamble} live={running} />}
      <div className="animate-rise">
        <div className="flex min-h-7 flex-wrap items-center gap-x-2 gap-y-1 text-[13.5px]">
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
          ) : (
            <Globe className={cn('h-3.5 w-3.5', trace.success === false ? 'text-danger' : 'text-fg-faint')} />
          )}
          <span className={cn(running || settlingLabel ? 'shimmer-text' : 'text-fg-soft')}>
            {running
              ? '正在搜索'
              : settlingLabel
                ? settlingLabel
                : trace.success === false
                  ? '搜索没有成功'
                  : '搜索了'}
          </span>
          {query && <span className="max-w-[22rem] truncate text-fg">{query}</span>}
          {trace.engine && (
            <span className="rounded-full border border-line px-1.5 text-[11px] leading-4.5 text-fg-faint">{trace.engine}</span>
          )}
          <Seconds value={running ? elapsed : trace.durationSeconds ?? 0} />
          {sources.length > 0 && (
            <button
              type="button"
              onClick={(e) => {
                holdAnchor(e.currentTarget);
                setOpen((v) => !v);
              }}
              aria-expanded={open}
              className="group/src ml-0.5 flex items-center gap-1.5 rounded-full border border-line py-0.5 pl-1 pr-2 text-xs text-fg-soft transition-colors hover:border-line-strong hover:text-fg"
            >
              <span className="flex -space-x-1.5">
                {sources.slice(0, 4).map((s, i) => (
                  <SourceIcon key={`${s.url}-${i}`} source={s} />
                ))}
              </span>
              <span>{sources.length} 个来源</span>
              <ChevronDown className={cn('h-3 w-3 transition-transform duration-200', open && 'rotate-180')} />
            </button>
          )}
        </div>
        <Collapse open={open && sources.length > 0}>
          <div className="mt-2 grid gap-1.5 sm:grid-cols-2">
            {sources.map((s, i) => (
              <a
                key={`${s.url}-${i}`}
                href={s.url}
                target="_blank"
                rel="noopener noreferrer"
                className="group/link flex min-w-0 items-start gap-2.5 rounded-xl border border-line bg-surface px-3 py-2 transition-colors hover:border-line-strong hover:bg-surface-2"
              >
                <span className="mt-0.5 text-[11px] tabular-nums text-fg-faint">{i + 1}</span>
                <span className="min-w-0 flex-1">
                  <span className="line-clamp-1 text-[13px] text-fg">{s.title || s.url}</span>
                  <span className="mt-0.5 flex items-center gap-1.5 text-[11.5px] text-fg-faint">
                    <SourceIcon source={s} className="h-3 w-3 ring-0" />
                    <span className="truncate">{s.site}</span>
                  </span>
                </span>
              </a>
            ))}
          </div>
        </Collapse>
      </div>
    </div>
  );
}

/** 连续多次搜索：收成一行"搜索了 N 次 · M 个来源"，点开看每一次 */
export function SearchGroup({ traces, settlingLabel }: { traces: SearchToolTrace[]; settlingLabel?: string }) {
  const [open, setOpen] = useState(false);
  const holdAnchor = useHoldAnchor();
  const running = traces.find((t) => t.status === 'running');
  const elapsed = useElapsed(running?.startedAtMs, Boolean(running));
  const sources = useMemo(() => {
    const seen = new Set<string>();
    return traces.flatMap((t) => t.sources ?? []).filter((s) => (seen.has(s.url) ? false : (seen.add(s.url), true)));
  }, [traces]);
  const totalSeconds = traces.reduce((sum, t) => sum + (t.durationSeconds ?? 0), 0);
  const allFailed = traces.every((t) => t.status === 'done' && t.success === false);
  // 收起时显示最新一步的说明；展开后每张卡片各自带着
  const preamble = [...traces].reverse().find((t) => t.preamble)?.preamble;

  return (
    <div className="my-3">
      {!open && preamble && <ToolPreamble key={preamble} text={preamble} live={Boolean(running)} />}
      <div className="animate-rise">
        <button
          type="button"
          onClick={(e) => {
            holdAnchor(e.currentTarget);
            setOpen((v) => !v);
          }}
          aria-expanded={open}
          className="group/sg flex min-h-7 max-w-full flex-wrap items-center gap-x-2 gap-y-1 text-left text-[13.5px]"
        >
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
          ) : (
            <Globe className={cn('h-3.5 w-3.5', allFailed ? 'text-danger' : 'text-fg-faint')} />
          )}
          {running ? (
            <>
              <span className="shimmer-text">正在搜索</span>
              <span className="max-w-[20rem] truncate text-fg">{running.query}</span>
              <Seconds value={elapsed} />
            </>
          ) : (
            <>
              <span className={cn(settlingLabel ? 'shimmer-text' : 'text-fg-soft group-hover/sg:text-fg')}>
                {settlingLabel ?? `搜索了 ${traces.length} 次`}
              </span>
              <Seconds value={totalSeconds} />
            </>
          )}
          {sources.length > 0 && (
            <span className="flex items-center gap-1.5 rounded-full border border-line py-0.5 pl-1 pr-2 text-xs text-fg-soft">
              <span className="flex -space-x-1.5">
                {sources.slice(0, 4).map((s, i) => (
                  <SourceIcon key={`${s.url}-${i}`} source={s} />
                ))}
              </span>
              {sources.length} 个来源
            </span>
          )}
          <ChevronDown className={cn('h-3.5 w-3.5 text-fg-faint transition-transform duration-200', open && 'rotate-180')} />
        </button>
        <Collapse open={open}>
          <div className="mt-1 border-l-2 border-line pl-4">
            {traces.map((t, i) => (
              <SearchCard key={`${t.query}-${i}`} trace={t} />
            ))}
          </div>
        </Collapse>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 图片生成 / 编辑 */
/* ------------------------------------------------------------------ */

function pickFirst(...values: Array<string | undefined>): string {
  for (const value of values) {
    const trimmed = value?.trim();
    if (trimmed) return trimmed;
  }
  return '';
}

function gcd(a: number, b: number): number {
  let x = Math.abs(a);
  let y = Math.abs(b);
  while (y > 0) [x, y] = [y, x % y];
  return x || 1;
}

function aspectLabel(trace: ImageGenToolTrace): string {
  const fromDims = trace.outputWidth && trace.outputHeight
    ? `${trace.outputWidth / gcd(trace.outputWidth, trace.outputHeight)}:${trace.outputHeight / gcd(trace.outputWidth, trace.outputHeight)}`
    : '';
  return pickFirst(
    trace.outputAspectRatio,
    trace.resolvedEditRequest?.imageConfig?.aspectRatio,
    trace.editRequest?.imageConfig?.aspectRatio,
    trace.request?.imageConfig?.aspectRatio,
    fromDims,
  );
}

function sizeLabel(trace: ImageGenToolTrace): string {
  return pickFirst(
    trace.resolvedEditRequest?.imageConfig?.imageSize,
    trace.editRequest?.imageConfig?.imageSize,
    trace.request?.imageConfig?.imageSize,
  );
}

async function downloadImage(url: string) {
  try {
    const res = await fetch(url, { mode: 'cors' });
    const blob = await res.blob();
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = blobUrl;
    a.download = `lockai-${Date.now()}.${(blob.type.split('/')[1] || 'png').split(';')[0]}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(blobUrl);
  } catch {
    window.open(url, '_blank', 'noopener');
  }
}

export function Lightbox({ url, alt, onClose }: { url: string; alt: string; onClose: () => void }) {
  const [busy, setBusy] = useState(false);
  useCloseOnBack(true, onClose);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [onClose]);

  return createPortal(
    <div className="fixed inset-0 z-[260] flex flex-col bg-scrim backdrop-blur-md animate-fade" onClick={onClose}>
      <div className="flex items-center justify-between gap-3 px-5 py-4" onClick={(e) => e.stopPropagation()}>
        <p className="min-w-0 truncate text-sm text-fg-soft">{alt}</p>
        <div className="flex shrink-0 items-center gap-1">
          <button
            type="button"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              await downloadImage(url);
              setBusy(false);
            }}
            className="flex h-9 items-center gap-2 whitespace-nowrap rounded-xl bg-surface px-3 text-[13px] text-fg shadow-soft transition-colors hover:bg-surface-2"
          >
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
            下载
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="flex h-9 w-9 items-center justify-center rounded-xl bg-surface text-fg shadow-soft transition-colors hover:bg-surface-2"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>
      <div className="flex min-h-0 flex-1 items-center justify-center p-4 pt-0">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img
          src={url}
          alt={alt}
          onClick={(e) => e.stopPropagation()}
          className="max-h-full max-w-full rounded-2xl object-contain shadow-pop animate-lock-in"
        />
      </div>
    </div>,
    document.body,
  );
}

function ImagePreview({
  url,
  blurredUrl,
  alt,
  blur,
  ratioStyle,
  placeholder,
}: {
  url?: string;
  blurredUrl?: string;
  alt: string;
  blur: boolean;
  ratioStyle?: CSSProperties;
  placeholder: string;
}) {
  const watermark = useWatermark();
  const shown = blur && blurredUrl ? blurredUrl : url;
  const src = shown ? generatedImageUrl(shown, watermark) : shown;
  const [loaded, setLoaded] = useState(false);
  const [measured, setMeasured] = useState<CSSProperties | undefined>(ratioStyle);
  const [lightbox, setLightbox] = useState(false);
  const [busy, setBusy] = useState(false);
  const ratioKey = ratioStyle?.aspectRatio ? String(ratioStyle.aspectRatio) : '';

  useEffect(() => {
    setLoaded(false);
    setMeasured(ratioKey ? { aspectRatio: ratioKey } : undefined);
  }, [ratioKey, src]);

  const attach = useCallback((node: HTMLImageElement | null) => {
    if (node?.complete && node.naturalWidth > 0) {
      setLoaded(true);
      if (!ratioKey) setMeasured({ aspectRatio: `${node.naturalWidth} / ${node.naturalHeight}` });
    }
  }, [ratioKey]);

  const locked = Boolean(measured?.aspectRatio);
  const interactive = Boolean(src) && loaded && !blur;

  return (
    <>
      <div
        className={cn(
          'group/img relative mt-3 w-full max-w-[440px] overflow-hidden rounded-2xl border border-line bg-surface-2',
          !locked && 'min-h-[240px]',
        )}
        style={measured}
      >
        {src && (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            ref={attach}
            src={src}
            alt={alt}
            onLoad={(e) => {
              if (!ratioKey) setMeasured({ aspectRatio: `${e.currentTarget.naturalWidth} / ${e.currentTarget.naturalHeight}` });
              setLoaded(true);
            }}
            onClick={() => interactive && setLightbox(true)}
            className={cn(
              'h-full w-full object-cover transition-[opacity,filter] duration-700 ease-out',
              locked ? 'absolute inset-0' : 'block max-h-[440px]',
              loaded ? 'opacity-100' : 'opacity-0',
              interactive && 'cursor-zoom-in',
            )}
          />
        )}
        {(!src || !loaded || blur) && (
          <div className="absolute inset-0 overflow-hidden">
            {/* 显影：一道很淡的光慢慢扫过 */}
            <div className="absolute inset-0 bg-[linear-gradient(100deg,transparent_30%,color-mix(in_oklch,var(--fg)_6%,transparent)_50%,transparent_70%)] bg-[length:250%_100%] animate-[shimmer-text_2.4s_linear_infinite]" />
            <div className="absolute inset-x-3 bottom-3 flex items-center gap-2 rounded-xl bg-surface/85 px-3 py-2 text-xs text-fg-soft backdrop-blur-sm">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              {placeholder}
            </div>
          </div>
        )}
        {interactive && (
          <div className="pointer-events-none absolute inset-x-0 bottom-0 flex justify-end gap-1.5 bg-linear-to-t from-black/40 to-transparent p-2 opacity-0 transition-opacity duration-200 group-hover/img:opacity-100">
            <button
              type="button"
              onClick={() => setLightbox(true)}
              aria-label="放大"
              className="pointer-events-auto flex h-8 w-8 items-center justify-center rounded-full bg-black/50 text-white backdrop-blur-sm transition hover:bg-black/70"
            >
              <Maximize2 className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={async () => {
                if (!src) return;
                setBusy(true);
                await downloadImage(src);
                setBusy(false);
              }}
              aria-label="下载"
              className="pointer-events-auto flex h-8 w-8 items-center justify-center rounded-full bg-black/50 text-white backdrop-blur-sm transition hover:bg-black/70"
            >
              {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Download className="h-3.5 w-3.5" />}
            </button>
          </div>
        )}
      </div>
      {lightbox && src && <Lightbox url={src} alt={alt} onClose={() => setLightbox(false)} />}
    </>
  );
}

function DetailGroup({ title, rows }: { title: string; rows: Array<{ label: string; value: string }> }) {
  if (rows.length === 0) return null;
  return (
    <div className="mt-3 first:mt-0">
      <div className="mb-1.5 text-[11px] tracking-wide text-fg-faint">{title}</div>
      <dl className="grid gap-x-4 gap-y-1.5 text-[13px] sm:grid-cols-[auto_1fr]">
        {rows.map((row) => (
          <div key={row.label} className="contents">
            <dt className="text-fg-faint">{row.label}</dt>
            <dd className="whitespace-pre-wrap break-words text-fg">{row.value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

type Row = { label: string; value: string } | null;
const rows = (list: Row[]) => list.filter((r): r is { label: string; value: string } => Boolean(r));

export function ImageCard({ trace, settlingLabel }: { trace: ImageGenToolTrace; settlingLabel?: string }) {
  const running = trace.status === 'running';
  const elapsed = useElapsed(trace.startedAtMs, running || Boolean(settlingLabel));
  const [showDetails, setShowDetails] = useState(false);
  const isEdit = trace.mode === 'edit';
  const subject = isEdit
    ? trace.editRequest?.instruction?.trim() || trace.prompt
    : trace.request?.subject?.trim() || trace.prompt;
  const ratio = aspectLabel(trace);
  const size = sizeLabel(trace);
  const canvas = trace.outputWidth && trace.outputHeight ? `${trace.outputWidth} × ${trace.outputHeight}` : '';
  const ratioStyle = useMemo<CSSProperties | undefined>(() => {
    if (trace.outputWidth && trace.outputHeight) return { aspectRatio: `${trace.outputWidth} / ${trace.outputHeight}` };
    return ratio.includes(':') ? { aspectRatio: ratio.replace(':', ' / ') } : undefined;
  }, [ratio, trace.outputHeight, trace.outputWidth]);

  const status = settlingLabel
    || (running
      ? (isEdit ? '正在修改图片' : '正在画')
      : trace.success
        ? (isEdit ? '改好了' : '画好了')
        : (isEdit ? '图片修改失败' : '图片生成失败'));

  const chips = [ratio, size, trace.request?.style?.trim()].filter(Boolean) as string[];
  const req = trace.request;
  const edit = trace.editRequest;
  const core = rows(isEdit
    ? [
        subject ? { label: '修改要求', value: subject } : null,
        trace.sourceLabel ? { label: '源图', value: trace.sourceLabel } : null,
        edit?.preserve?.trim() ? { label: '保留', value: edit.preserve.trim() } : null,
      ]
    : [
        subject ? { label: '主体', value: subject } : null,
        req?.details?.trim() ? { label: '细节', value: req.details.trim() } : null,
        req?.background?.trim() ? { label: '背景', value: req.background.trim() } : null,
        req?.textOverlay?.trim() ? { label: '图中文字', value: req.textOverlay.trim() } : null,
      ]);
  const visual = rows([
    req?.style?.trim() ? { label: '风格', value: req.style.trim() } : null,
    req?.composition?.trim() ? { label: '构图', value: req.composition.trim() } : null,
    req?.camera?.trim() ? { label: '镜头', value: req.camera.trim() } : null,
    req?.lighting?.trim() ? { label: '光线', value: req.lighting.trim() } : null,
    req?.colorTone?.trim() ? { label: '色调', value: req.colorTone.trim() } : null,
    ratio ? { label: '比例', value: ratio } : null,
    size ? { label: '分辨率', value: size } : null,
    canvas ? { label: '画布', value: canvas } : null,
  ]);
  const avoid = rows([
    (isEdit ? edit?.negativePrompt : req?.negativePrompt)?.trim()
      ? { label: '避免', value: ((isEdit ? edit?.negativePrompt : req?.negativePrompt) ?? '').trim() }
      : null,
  ]);
  const hasDetails = core.length + visual.length + avoid.length > 0;

  return (
    <div className="my-3">
      {trace.preamble && <ToolPreamble text={trace.preamble} live={running} />}
      <div className="animate-rise">
        <div className="flex min-h-7 flex-wrap items-center gap-x-2 gap-y-1 text-[13.5px]">
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
          ) : (
            <ImageIcon className={cn('h-3.5 w-3.5', trace.success === false ? 'text-danger' : 'text-fg-faint')} />
          )}
          <span className={cn(running || settlingLabel ? 'shimmer-text' : 'text-fg-soft')}>{status}</span>
          <Seconds value={running || settlingLabel ? (trace.durationSeconds ?? 0) + elapsed : trace.durationSeconds ?? 0} />
          {trace.modelLabel && (
            <span className="rounded-md border border-line px-1.5 py-px text-[10.5px] text-fg-faint">{trace.modelLabel}</span>
          )}
        </div>
        <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px]">
          <span className="line-clamp-2 text-fg">{subject}</span>
          {chips.map((chip, i) => (
            <span key={`${i}-${chip}`} className="rounded-full bg-surface-2 px-2 py-px text-[11.5px] text-fg-soft">{chip}</span>
          ))}
          {hasDetails && (
            <button
              type="button"
              onClick={() => setShowDetails((v) => !v)}
              className="flex items-center gap-0.5 text-[12px] text-fg-faint transition-colors hover:text-fg"
            >
              {showDetails ? '收起参数' : '参数'}
              <ChevronDown className={cn('h-3 w-3 transition-transform', showDetails && 'rotate-180')} />
            </button>
          )}
        </div>
        {showDetails && (
          <div className="mt-2 rounded-2xl border border-line bg-surface px-4 py-3 animate-fade">
            <DetailGroup title="内容" rows={core} />
            <DetailGroup title="画面" rows={visual} />
            <DetailGroup title="约束" rows={avoid} />
          </div>
        )}
        {(running || trace.url) && (
          <ImagePreview
            url={trace.url}
            blurredUrl={trace.blurredUrl}
            alt={subject || '生成的图片'}
            blur={Boolean(trace.url && settlingLabel)}
            ratioStyle={ratioStyle}
            placeholder={running ? (isEdit ? '正在渲染修改' : '正在显影') : settlingLabel || '加载中'}
          />
        )}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 作曲 */
/* ------------------------------------------------------------------ */

/** 2:12 */
function formatLength(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** 各动作的状态文案：[进行中, 完成, 失败] */
const MUSIC_STATUS: Record<MusicAction, [string, string, string]> = {
  generate: ['正在作曲', '作好了', '作曲没有成功'],
  extend: ['正在续写', '续写好了', '续写没有成功'],
  replace_section: ['正在重写这一段', '重写好了', '重写没有成功'],
  remaster: ['正在重制', '重制好了', '重制没有成功'],
  add_vocals: ['正在加人声', '人声加好了', '加人声没有成功'],
  add_backing: ['正在加伴奏', '伴奏加好了', '加伴奏没有成功'],
  hum_to_song: ['正在把哼唱做成歌', '做好了', '没有做成'],
  mashup: ['正在混搭', '混搭好了', '混搭没有成功'],
  same_voice: ['正在用同一个歌手演唱', '唱好了', '没有唱成'],
  stems: ['正在分离人声和伴奏', '分好了', '分轨没有成功'],
  stems_all: ['正在拆分全部分轨', '分好了', '分轨没有成功'],
  sound: ['正在做音效', '音效做好了', '音效没有做成'],
};

/** 分轨、音效交付的是一组文件，不是「几个版本」 */
const MUSIC_FILE_SETS = new Set<MusicAction>(['stems', 'stems_all', 'sound']);

function trackLabel(action: MusicAction, index: number): string {
  if (action === 'stems') return index === 0 ? '人声' : '伴奏';
  if (action === 'stems_all') return '分轨';
  return `版本 ${index + 1}`;
}

/** 生成中显示各版本的进度；做好的音频在下方交付区，点开就能听 */
export function MusicCard({ trace, settlingLabel }: { trace: MusicToolTrace; settlingLabel?: string }) {
  const running = trace.status === 'running';
  const elapsed = useElapsed(trace.startedAtMs, running);
  const action = trace.action ?? 'generate';
  const [runningText, doneText, failedText] = MUSIC_STATUS[action] ?? MUSIC_STATUS.generate;
  const tracks = trace.tracks ?? [];
  const lengths = tracks.map((t) => (t.duration ? formatLength(t.duration) : '')).filter(Boolean);
  const delivered = (trace.files ?? []).filter((f) => f.url && !f.error).length;
  const status = settlingLabel
    || (running ? (trace.phase || runningText) : trace.success ? doneText : failedText);
  const sourceName = trace.source?.split('/').pop() ?? '';
  const chips = [
    sourceName ? `来自 ${sourceName}` : '',
    action === 'sound' || MUSIC_FILE_SETS.has(action) || !trace.instrumental ? '' : '纯音乐',
    MUSIC_FILE_SETS.has(action) && action !== 'sound' ? '' : trace.style?.trim() ?? '',
  ].filter(Boolean);
  const placeholders = action === 'stems_all' ? 1 : 2;
  const summary = MUSIC_FILE_SETS.has(action)
    ? (delivered > 0 ? `${delivered} 个文件` : '')
    : (lengths.length > 0 ? `${lengths.length} 个版本 · ${lengths.join(' / ')}` : '');

  return (
    <div className="my-3">
      {trace.preamble && <ToolPreamble text={trace.preamble} live={running} />}
      <div className="animate-rise">
        <div className="flex min-h-7 flex-wrap items-center gap-x-2 gap-y-1 text-[13.5px]">
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
          ) : (
            <Music className={cn('h-3.5 w-3.5', trace.success === false ? 'text-danger' : 'text-fg-faint')} />
          )}
          <span className={cn(running || settlingLabel ? 'shimmer-text' : 'text-fg-soft')}>{status}</span>
          <Seconds value={running ? elapsed : trace.durationSeconds ?? 0} />
          {trace.modelLabel && (
            <span className="rounded-md border border-line px-1.5 py-px text-[10.5px] text-fg-faint">{trace.modelLabel}</span>
          )}
        </div>
        <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px]">
          <span className="line-clamp-1 text-fg">{trace.title}</span>
          {chips.map((chip, i) => (
            <span key={`${i}-${chip}`} className="max-w-[22rem] truncate rounded-full bg-surface-2 px-2 py-px text-[11.5px] text-fg-soft">{chip}</span>
          ))}
          {!running && trace.success && summary && (
            <span className="text-[12px] tabular-nums text-fg-faint">{summary}</span>
          )}
        </div>
        {running && (
          <div className="mt-2.5 grid max-w-[26rem] gap-2">
            {(tracks.length > 0 ? tracks : Array.from({ length: placeholders }, () => ({ progress: 0, done: false }))).map((t, i) => (
              <div key={i} className="flex items-center gap-2.5 text-[12px] text-fg-faint">
                <span className="w-9 shrink-0">{trackLabel(action, i)}</span>
                <div className="h-1 flex-1 overflow-hidden rounded-full bg-surface-2">
                  <div
                    className={cn('h-full rounded-full transition-[width] duration-700 ease-out', t.done ? 'bg-fg-faint' : 'bg-accent')}
                    style={{ width: `${Math.max(2, Math.min(100, t.progress))}%` }}
                  />
                </div>
                <span className="w-9 shrink-0 text-right tabular-nums">{t.done ? '好了' : `${t.progress}%`}</span>
              </div>
            ))}
          </div>
        )}
        {!running && trace.success === false && trace.error && (
          <p className="mt-1.5 text-[12.5px] text-danger">{trace.error}</p>
        )}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 视频 */
/* ------------------------------------------------------------------ */

/** 生成中显示进度；做好的视频在下方交付区，点开就能看 */
export function VideoCard({ trace, settlingLabel }: { trace: VideoToolTrace; settlingLabel?: string }) {
  const running = trace.status === 'running';
  const elapsed = useElapsed(trace.startedAtMs, running);
  const progress = trace.progress ?? 0;
  const status = settlingLabel || (running ? '正在生成视频' : trace.success ? '视频做好了' : '视频没有做成');
  const chips = [
    trace.image ? '图生视频' : '',
    trace.resolution ?? '',
    trace.duration ? `${trace.duration} 秒` : '',
    trace.aspectRatio ?? '',
  ].filter(Boolean);

  return (
    <div className="my-3">
      {trace.preamble && <ToolPreamble text={trace.preamble} live={running} />}
      <div className="animate-rise">
        <div className="flex min-h-7 flex-wrap items-center gap-x-2 gap-y-1 text-[13.5px]">
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
          ) : (
            <Clapperboard className={cn('h-3.5 w-3.5', trace.success === false ? 'text-danger' : 'text-fg-faint')} />
          )}
          <span className={cn(running || settlingLabel ? 'shimmer-text' : 'text-fg-soft')}>{status}</span>
          <Seconds value={running ? elapsed : trace.durationSeconds ?? 0} />
          {trace.modelLabel && (
            <span className="rounded-md border border-line px-1.5 py-px text-[10.5px] text-fg-faint">{trace.modelLabel}</span>
          )}
        </div>
        <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px]">
          <span className="line-clamp-1 text-fg">{trace.title}</span>
          {chips.map((chip, i) => (
            <span key={`${i}-${chip}`} className="rounded-full bg-surface-2 px-2 py-px text-[11.5px] tabular-nums text-fg-soft">{chip}</span>
          ))}
        </div>
        {running && (
          <div className="mt-2.5 flex max-w-[26rem] items-center gap-2.5 text-[12px] text-fg-faint">
            <div className="h-1 flex-1 overflow-hidden rounded-full bg-surface-2">
              <div
                className="h-full rounded-full bg-accent transition-[width] duration-700 ease-out"
                style={{ width: `${Math.max(2, Math.min(100, progress))}%` }}
              />
            </div>
            <span className="w-9 shrink-0 text-right tabular-nums">{progress}%</span>
          </div>
        )}
        {!running && trace.success === false && trace.error && (
          <p className="mt-1.5 text-[12.5px] text-danger">{trace.error}</p>
        )}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* 外接服务（LockCloud 等） */
/* ------------------------------------------------------------------ */

interface CardActions {
  act: (action: CardAction, label: string) => void;
  /** 正在回答时不能点（点了要作为新消息发出去） */
  busy: boolean;
}

/** 对话区提供：卡片上的确认 / 放弃交给 useChatController.cardAction */
export const CardActionContext = createContext<CardActions | null>(null);

const MODE_LABEL: Record<string, string> = {
  direct: '直接修改',
  request: '发修改申请',
  noop: '无需改动',
  blocked: '无法执行',
};

const DRAFT_STATUS: Record<string, string> = {
  pending: '待确认',
  expired: '已过期',
  applying: '执行中',
  applied: '已执行',
  discarded: '已放弃',
  undoing: '撤销中',
  undone: '已撤销',
};

/** 参数里短的值做成小标签（日期、关键词、名字），长的、结构化的不显示 */
function argumentChips(args: Record<string, unknown> | undefined): string[] {
  if (!args) return [];
  const chips: string[] = [];
  for (const value of Object.values(args)) {
    const text = (typeof value === 'string' && value.trim() && value.length <= 24) || typeof value === 'number' ? String(value) : '';
    // 起止是同一天之类的重复值只显示一次（也免得 React key 重复）
    if (text && !chips.includes(text)) chips.push(text);
    if (chips.length >= 3) break;
  }
  return chips;
}

/** connectors.json 里 icon 能填的名字；没填或不认识的用插头 */
const CONNECTOR_ICONS: Record<string, LucideIcon> = {
  cloud: Cloud,
  calendar: CalendarDays,
  music: Music,
};

/** 草案里改动前后的值：对方服务已给成人能看的样子，这里只把空值、是否、列表、带名字的对象变成文字 */
function changeValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '无';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (Array.isArray(value)) return value.length ? value.map(changeValue).join('、') : '无';
  if (typeof value === 'object') {
    const name = (value as Record<string, unknown>).name;
    return typeof name === 'string' && name ? name : JSON.stringify(value);
  }
  const text = String(value);
  return text.length > 60 ? `${text.slice(0, 60)}…` : text;
}

function ChangeList({ changes }: { changes: ConnectorDraftChange[] }) {
  return (
    <>
      {changes.map((c, i) => (
        <p key={i}>
          <span className="text-fg-faint">{c.field}：</span>
          <span className="text-fg-faint line-through decoration-fg-faint/40">{changeValue(c.before)}</span>
          <span className="text-fg-faint"> → </span>
          <span className="text-fg">{changeValue(c.after)}</span>
        </p>
      ))}
    </>
  );
}

function fileList(files: string[] | undefined, count: number | undefined): string {
  if (!files?.length) return '';
  const shown = files.slice(0, 3).join('、');
  const total = Math.max(count ?? files.length, files.length);
  return total > 3 ? `${shown} 等 ${total} 个` : shown;
}

export function ConnectorCard({ trace, messageId, traceIndex }: { trace: ConnectorToolTrace; messageId: string; traceIndex: number }) {
  const running = trace.status === 'running';
  const elapsed = useElapsed(trace.startedAtMs, running);
  const failed = !running && trace.success === false;
  const chips = argumentChips(trace.arguments);
  const label = `${trace.service} · ${trace.title}`;
  const Icon = CONNECTOR_ICONS[trace.icon ?? ''] ?? Plug;

  return (
    <div className="my-3">
      {trace.preamble && <ToolPreamble text={trace.preamble} live={running} />}
      <div className="animate-rise">
        <div className="flex min-h-7 flex-wrap items-center gap-x-2 gap-y-1 text-[13.5px]">
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
          ) : (
            <Icon className={cn('h-3.5 w-3.5', failed ? 'text-danger' : 'text-fg-faint')} />
          )}
          <span className={cn(running ? 'shimmer-text' : 'text-fg-soft')}>{label}</span>
          {chips.map((chip, i) => (
            <span key={`${i}-${chip}`} className="max-w-[12rem] truncate rounded-full bg-surface-2 px-2 py-px text-[11.5px] text-fg-soft">{chip}</span>
          ))}
          {running && <Seconds value={elapsed} />}
        </div>
        {failed && trace.error && (
          <p className="mt-1.5 text-[12.5px] text-danger">
            {trace.failure === 'auth' ? '登录已过期，重新登录后再试' : trace.error}
          </p>
        )}
        {trace.previews && trace.previews.length > 0 && <PreviewStrip previews={trace.previews} />}
        {!running && (trace.draft || trace.confirm) && (
          <DraftPanel trace={trace} messageId={messageId} traceIndex={traceIndex} />
        )}
      </div>
    </div>
  );
}

function PreviewStrip({ previews }: { previews: ConnectorPreview[] }) {
  return (
    <div className="mt-2 flex gap-1.5 overflow-x-auto pb-1 [scrollbar-width:thin]">
      {previews.map((p) => (
        <PreviewThumb key={p.url} preview={p} />
      ))}
    </div>
  );
}

function PreviewThumb({ preview }: { preview: ConnectorPreview }) {
  // 预览地址 1 小时后失效：坏了就不占位置
  const [broken, setBroken] = useState(false);
  if (broken) return null;
  const image = (
    // eslint-disable-next-line @next/next/no-img-element
    <img
      src={preview.url}
      alt={preview.label ?? ''}
      title={preview.label}
      loading="lazy"
      onError={() => setBroken(true)}
      className="h-16 w-auto min-w-12 max-w-28 shrink-0 rounded-lg bg-surface-2 object-cover transition-opacity hover:opacity-85"
    />
  );
  return preview.link ? (
    <a href={preview.link} target="_blank" rel="noreferrer" className="shrink-0">{image}</a>
  ) : image;
}

function DraftPanel({ trace, messageId, traceIndex }: { trace: ConnectorToolTrace; messageId: string; traceIndex: number }) {
  const actions = useContext(CardActionContext);
  const draft = trace.draft;
  // 能点的：模型调了执行类工具在等确认，或者是一份待确认的草案；点过的不再出按钮
  const holding = Boolean(trace.confirm);
  const actionable = !trace.decision && (holding || draft?.status === 'pending');
  const name = draft?.title ? `「${draft.title}」` : '';
  const status = holding
    ? trace.decision === 'confirmed' ? '已确认' : trace.decision === 'cancelled' ? '已取消' : '待确认'
    : trace.decision === 'cancelled' && draft?.status === 'pending' ? '已放弃' : DRAFT_STATUS[draft?.status ?? ''] ?? '';

  const act = (choice: 'confirm' | 'cancel') => {
    if (!actions) return;
    const verb = holding ? (choice === 'confirm' ? `确认${trace.title}` : `取消${trace.title}`) : (choice === 'confirm' ? '确认执行' : '放弃');
    actions.act({ message_id: messageId, trace_index: traceIndex, choice }, `${verb}${name}`);
  };

  return (
    <div className="mt-2.5 max-w-[34rem] rounded-xl border border-line bg-surface px-4 py-3">
      <div className="flex items-baseline justify-between gap-3">
        <span className="min-w-0 text-[14px] font-medium text-fg">
          {holding ? `${trace.title}${name}` : draft?.title}
        </span>
        {status && <span className="shrink-0 text-[12px] text-fg-faint">{status}</span>}
      </div>
      {draft && draft.steps.length > 0 && (
        <ol className="mt-2 space-y-2">
          {draft.steps.map((step) => (
            <li key={step.step} className="text-[13px]">
              <div className="flex gap-2">
                <span className="w-3 shrink-0 text-right tabular-nums text-fg-faint">{step.step}</span>
                <span className="text-fg">{step.title}</span>
              </div>
              <div className="ml-5 mt-0.5 space-y-0.5 text-[12.5px] text-fg-soft">
                {(step.parts ?? (step.mode ? [{ mode: step.mode, reason: step.reason }] : [])).map((part: ConnectorDraftPart, i) => (
                  <p key={i}>
                    <span className={cn(part.mode === 'blocked' ? 'text-danger' : part.mode === 'request' ? 'text-accent' : '')}>
                      {MODE_LABEL[part.mode] ?? part.mode}
                    </span>
                    {part.count ? <span className="tabular-nums"> {part.count} 个</span> : null}
                    {part.files?.length ? <span className="text-fg-faint">：{fileList(part.files, part.count)}</span> : null}
                    {part.reason && <span className="text-fg-faint">（{part.reason}）</span>}
                  </p>
                ))}
                {step.changes?.length ? <ChangeList changes={step.changes} /> : null}
              </div>
            </li>
          ))}
        </ol>
      )}
      {draft?.result && draft.result.length > 0 && (
        <div className="mt-2 space-y-0.5 border-t border-line pt-2 text-[12.5px] text-fg-soft">
          {draft.result.map((r) => (
            <p key={r.step}>
              第 {r.step} 步
              {r.ok ? <span className="tabular-nums">：完成{r.ok > 1 ? ` ${r.ok} 个` : ''}</span> : null}
              {r.skipped ? <span className="tabular-nums">，跳过 {r.skipped} 个</span> : null}
              {r.failed?.length ? <span className="text-danger">，失败：{r.failed.join('；')}</span> : null}
              {r.note && <span className="text-fg-faint">（{r.note}）</span>}
            </p>
          ))}
        </div>
      )}
      {(actionable || draft?.link) && (
        <div className="mt-3 flex items-center gap-1.5">
          {actionable && (
            <>
              <button
                type="button"
                disabled={!actions || actions.busy}
                onClick={() => act('confirm')}
                className="h-8 whitespace-nowrap rounded-lg bg-ink px-3.5 text-[13px] text-ink-fg transition-opacity disabled:opacity-40"
              >
                确认
              </button>
              <button
                type="button"
                disabled={!actions || actions.busy}
                onClick={() => act('cancel')}
                className="h-8 whitespace-nowrap rounded-lg px-3 text-[13px] text-fg-soft transition-colors hover:bg-surface-2 hover:text-fg disabled:opacity-40"
              >
                {holding ? '取消' : '放弃'}
              </button>
            </>
          )}
          {draft?.link && (
            <a
              href={draft.link}
              target="_blank"
              rel="noreferrer"
              className="ml-auto flex items-center gap-1 whitespace-nowrap text-[12.5px] text-fg-faint transition-colors hover:text-fg"
            >
              在 {trace.service} 查看
              <ArrowUpRight className="h-3.5 w-3.5" />
            </a>
          )}
        </div>
      )}
    </div>
  );
}

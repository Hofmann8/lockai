'use client';

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ChevronLeft, Search } from 'lucide-react';
import { Dialog } from '@/components/ui/Dialog';
import { Segmented } from '@/components/shell/SettingsDialog';
import { toast } from '@/components/ui/Toast';
import {
  admin,
  type AdminGrant,
  type AdminMember,
  type AdminMemberDetail,
  type AdminMemberRow,
  type AdminResult,
  type TierInfo,
} from '@/lib/api';
import { cn } from '@/lib/cn';

/* ------------------------------------------------------------------ 时间 */

type Span = 'forever' | '7' | '14' | '30' | 'custom';

const SPANS: Array<{ value: Span; label: string }> = [
  { value: 'forever', label: '长期' },
  { value: '7', label: '1 周' },
  { value: '14', label: '2 周' },
  { value: '30', label: '1 个月' },
  { value: 'custom', label: '自选' },
];

function isoDay(date: Date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

function dayAfter(days: number) {
  const d = new Date();
  d.setDate(d.getDate() + days);
  return isoDay(d);
}

/** 期限 → 后端要的到期日：null 长期，undefined 还没选好 */
function untilOf(span: Span, custom: string): string | null | undefined {
  if (span === 'forever') return null;
  if (span === 'custom') return custom || undefined;
  return dayAfter(Number(span));
}

/** 到期时间是那天结束时（次日零点），显示成那一天 */
function untilLabel(iso: string) {
  const d = new Date(new Date(iso).getTime() - 1000);
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}

function timeLabel(iso: string) {
  const d = new Date(iso);
  return `${d.getMonth() + 1}月${d.getDate()}日 ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function lastUsedLabel(day: string | null) {
  if (!day) return '没用过';
  const days = Math.round((new Date(`${isoDay(new Date())}T00:00:00`).getTime() - new Date(`${day}T00:00:00`).getTime()) / 86_400_000);
  if (days <= 0) return '今天用过';
  if (days === 1) return '昨天用过';
  if (days < 30) return `${days} 天前用过`;
  return `${day.slice(5).replace('-', '月')}日用过`;
}

function num(value: number) {
  return Math.abs(value - Math.round(value)) < 0.05 ? Math.round(value).toLocaleString() : value.toFixed(1);
}

/* ------------------------------------------------------------------ 小部件 */

function MemberAvatar({ member, size = 32 }: { member: Pick<AdminMember, 'avatar_url' | 'name'>; size?: number }) {
  const [failed, setFailed] = useState(false);
  if (member.avatar_url && !failed) {
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        src={member.avatar_url}
        alt=""
        onError={() => setFailed(true)}
        className="shrink-0 rounded-full object-cover"
        style={{ width: size, height: size }}
      />
    );
  }
  return (
    <span
      className="flex shrink-0 items-center justify-center rounded-full bg-surface-2 text-[12px] font-medium text-fg-soft"
      style={{ width: size, height: size }}
    >
      {(member.name || '?').charAt(0).toUpperCase()}
    </span>
  );
}

function TierPill({ member }: { member: AdminMember }) {
  const { tier } = member;
  if (tier.level === 1 && !tier.until) return null;
  return (
    <span
      className={cn(
        'shrink-0 rounded-full px-2 py-0.5 text-[11px]',
        tier.until ? 'border border-dashed border-accent/50 text-accent-ink' : 'bg-accent-soft text-accent-ink',
      )}
    >
      {tier.until ? `临时${tier.name}` : tier.name}
    </span>
  );
}

function WeekBar({ used, limit, className }: { used: number; limit: number; className?: string }) {
  const pct = limit > 0 ? Math.min(100, (used / limit) * 100) : 0;
  return (
    <div className={cn('h-1 overflow-hidden rounded-full bg-surface-2', className)}>
      <div
        className={cn('h-full rounded-full transition-[width] duration-700 ease-out', used >= limit ? 'bg-danger' : 'bg-accent')}
        style={{ width: `${pct}%` }}
      />
    </div>
  );
}

function Section({ title, aside, children }: { title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <section className="rounded-2xl border border-line p-4">
      <div className="mb-3 flex items-baseline justify-between gap-3">
        <h3 className="text-[13.5px] font-medium text-fg">{title}</h3>
        {aside}
      </div>
      {children}
    </section>
  );
}

function SpanPicker({ span, custom, onSpan, onCustom }: {
  span: Span;
  custom: string;
  onSpan: (s: Span) => void;
  onCustom: (v: string) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Segmented<Span> value={span} options={SPANS} onChange={(v) => onSpan(v)} />
      {span === 'custom' && (
        <input
          type="date"
          value={custom}
          min={dayAfter(0)}
          max={dayAfter(730)}
          onChange={(e) => onCustom(e.target.value)}
          className="h-8 rounded-xl border border-line bg-surface px-2.5 text-[12.5px] text-fg outline-none focus:border-line-strong"
        />
      )}
    </div>
  );
}

function PrimaryButton({ children, disabled, onClick }: { children: ReactNode; disabled?: boolean; onClick: () => void }) {
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      className="h-8 shrink-0 rounded-xl bg-ink px-4 text-[12.5px] text-ink-fg transition-opacity disabled:opacity-40"
    >
      {children}
    </button>
  );
}

/** 点一下变成「确认」，3 秒内再点才执行 */
function ConfirmButton({ label, confirmLabel, disabled, onConfirm }: {
  label: string;
  confirmLabel: string;
  disabled?: boolean;
  onConfirm: () => void;
}) {
  const [armed, setArmed] = useState(false);
  useEffect(() => {
    if (!armed) return;
    const timer = window.setTimeout(() => setArmed(false), 3000);
    return () => window.clearTimeout(timer);
  }, [armed]);
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={() => {
        if (armed) {
          setArmed(false);
          onConfirm();
        } else setArmed(true);
      }}
      className={cn(
        'h-7 shrink-0 rounded-lg px-2.5 text-[12px] transition-colors disabled:opacity-40',
        armed ? 'bg-danger-soft text-danger' : 'text-fg-faint hover:bg-surface-2 hover:text-fg',
      )}
    >
      {armed ? confirmLabel : label}
    </button>
  );
}

/* ------------------------------------------------------------------ 详情 */

function TierSection({ detail, busy, run }: {
  detail: AdminMemberDetail;
  busy: boolean;
  run: (task: () => Promise<AdminResult<AdminMemberDetail>>, done: string) => Promise<boolean>;
}) {
  const { tier } = detail;
  const [level, setLevel] = useState(tier.level);
  const [span, setSpan] = useState<Span>('forever');
  const [custom, setCustom] = useState('');
  const until = untilOf(span, custom);

  useEffect(() => {
    setLevel(tier.base.level === 1 ? 2 : tier.base.level);
    setSpan(tier.base.level === 1 ? '14' : 'forever');
    setCustom('');
  }, [detail.id, tier.base.level]);

  const unchanged = until === null && level === tier.base.level && !tier.until;
  const sameAsBase = until !== null && level === tier.base.level;

  return (
    <Section
      title="档位"
      aside={<span className="text-[12px] tabular-nums text-fg-faint">每周 {tier.weekly.toLocaleString()}</span>}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0 text-[13px] text-fg">
          {tier.name}
          {tier.until && (
            <span className="ml-2 text-[12px] text-fg-faint">
              {untilLabel(tier.until)}结束，之后回到{tier.base.name}
            </span>
          )}
        </div>
        {tier.until && tier.editable && (
          <ConfirmButton
            label="提前结束"
            confirmLabel="确认结束"
            disabled={busy}
            onConfirm={() => void run(() => admin.endTempTier(detail.id), '临时档位已结束')}
          />
        )}
      </div>

      {tier.editable ? (
        <div className="mt-3 space-y-2.5 border-t border-line pt-3">
          <div className="flex flex-wrap items-center gap-2">
            <Segmented<string>
              value={String(level)}
              options={detail.grantable_tiers.map((t: TierInfo) => ({ value: String(t.level), label: t.name }))}
              onChange={(v) => setLevel(Number(v))}
            />
            <SpanPicker span={span} custom={custom} onSpan={setSpan} onCustom={setCustom} />
          </div>
          <div className="flex items-center justify-between gap-3">
            <span className="text-[11.5px] text-fg-faint">
              {sameAsBase
                ? `长期档位已经是${tier.base.name}`
                : until === null
                  ? '改长期档位'
                  : until
                    ? `${untilLabel(`${until}T23:59:59`)}结束，之后回到${tier.base.name}`
                    : '选一个结束日期'}
            </span>
            <PrimaryButton
              disabled={busy || unchanged || sameAsBase || until === undefined}
              onClick={() => void run(() => admin.setTier(detail.id, level, until ?? null), '档位已更新')}
            >
              保存
            </PrimaryButton>
          </div>
        </div>
      ) : (
        <p className="mt-2 text-[11.5px] text-fg-faint">畅用不在这里调整</p>
      )}
    </Section>
  );
}

const GRANT_STATUS: Record<AdminGrant['status'], string> = {
  active: '',
  used_up: '已用完',
  expired: '已到期',
  revoked: '已收回',
};

function CreditsSection({ detail, busy, run }: {
  detail: AdminMemberDetail;
  busy: boolean;
  run: (task: () => Promise<AdminResult<AdminMemberDetail>>, done: string) => Promise<boolean>;
}) {
  const [amount, setAmount] = useState('');
  const [span, setSpan] = useState<Span>('30');
  const [custom, setCustom] = useState('');
  const [note, setNote] = useState('');
  const until = untilOf(span, custom);
  const value = Number(amount);
  const valid = Number.isFinite(value) && value > 0 && value <= 100_000 && until !== undefined;

  useEffect(() => {
    setAmount('');
    setNote('');
    setSpan('30');
    setCustom('');
  }, [detail.id]);

  const grant = async () => {
    const ok = await run(() => admin.grantCredits(detail.id, value, until ?? null, note.trim()), `已发放 ${num(value)} credits`);
    if (ok) {
      setAmount('');
      setNote('');
    }
  };

  return (
    <Section
      title="额外 credits"
      aside={
        <span className="text-[12px] tabular-nums text-fg-faint">
          剩 <span className="text-[15px] font-medium text-fg">{num(detail.extra)}</span>
        </span>
      }
    >
      <p className="-mt-1.5 mb-3 text-[11.5px] text-fg-faint">每周额度用完后才扣，先扣最早到期的</p>
      <div className="space-y-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <input
            inputMode="decimal"
            value={amount}
            onChange={(e) => setAmount(e.target.value.replace(/[^\d.]/g, ''))}
            placeholder="数量"
            className="h-8 w-24 rounded-xl border border-line bg-surface px-2.5 text-[12.5px] tabular-nums text-fg outline-none placeholder:text-fg-faint focus:border-line-strong"
          />
          {[100, 300, 1000].map((n) => (
            <button
              key={n}
              type="button"
              onClick={() => setAmount(String(n))}
              className={cn(
                'h-8 rounded-xl px-2.5 text-[12px] tabular-nums transition-colors',
                value === n ? 'bg-surface-2 text-fg' : 'text-fg-faint hover:bg-surface-2 hover:text-fg',
              )}
            >
              {n.toLocaleString()}
            </button>
          ))}
        </div>
        <SpanPicker span={span} custom={custom} onSpan={setSpan} onCustom={setCustom} />
        <div className="flex items-center gap-2">
          <input
            value={note}
            maxLength={100}
            onChange={(e) => setNote(e.target.value)}
            placeholder="备注（可选）"
            className="h-8 min-w-0 flex-1 rounded-xl border border-line bg-surface px-2.5 text-[12.5px] text-fg outline-none placeholder:text-fg-faint focus:border-line-strong"
          />
          <PrimaryButton disabled={busy || !valid} onClick={() => void grant()}>
            发放
          </PrimaryButton>
        </div>
      </div>

      {detail.grants.length > 0 && (
        <ul className="mt-4 divide-y divide-line border-t border-line">
          {detail.grants.map((g) => {
            const live = g.status === 'active';
            return (
              <li key={g.id} className={cn('flex items-center gap-3 py-2.5', !live && 'opacity-55')}>
                <div className="min-w-0 flex-1">
                  <div className="flex items-baseline gap-2">
                    <span className="text-[13px] font-medium tabular-nums text-fg">{num(g.credits)}</span>
                    {live ? (
                      <span className="text-[11.5px] tabular-nums text-fg-faint">剩 {num(g.remaining)}</span>
                    ) : (
                      <span className="text-[11.5px] text-fg-faint">{GRANT_STATUS[g.status]}</span>
                    )}
                    {g.note && <span className="truncate text-[11.5px] text-fg-soft">{g.note}</span>}
                  </div>
                  {live && <WeekBar used={g.used} limit={g.credits} className="mt-1.5 max-w-[220px]" />}
                  <div className="mt-1 flex flex-wrap gap-x-3 text-[11px] text-fg-faint">
                    <span>{g.expires_at ? `${untilLabel(g.expires_at)}到期` : '长期有效'}</span>
                    <span>{timeLabel(g.created_at)}{g.granted_by ? ` ${g.granted_by}发放` : ''}</span>
                  </div>
                </div>
                {g.status !== 'revoked' && g.status !== 'used_up' && (
                  <ConfirmButton
                    label="收回"
                    confirmLabel="确认收回"
                    disabled={busy}
                    onConfirm={() => void run(() => admin.revokeGrant(detail.id, g.id), '已收回')}
                  />
                )}
              </li>
            );
          })}
        </ul>
      )}
    </Section>
  );
}

function DailyChart({ daily }: { daily: AdminMemberDetail['daily'] }) {
  const max = Math.max(1, ...daily.map((d) => d.credits));
  const total = daily.reduce((s, d) => s + d.credits, 0);
  return (
    <Section title="近 28 天" aside={<span className="text-[12px] tabular-nums text-fg-faint">共 {num(total)}</span>}>
      <div className="flex h-14 items-end gap-[3px]">
        {daily.map((d) => (
          <div
            key={d.day}
            title={`${d.day.slice(5).replace('-', '月')}日 ${num(d.credits)}`}
            className={cn('flex-1 rounded-[2px]', d.credits > 0 ? 'bg-accent/70 hover:bg-accent' : 'bg-surface-2')}
            style={{ height: d.credits > 0 ? `${Math.max(8, (d.credits / max) * 100)}%` : '3px' }}
          />
        ))}
      </div>
      <div className="mt-1.5 flex justify-between text-[10.5px] tabular-nums text-fg-faint">
        <span>{daily[0]?.day.slice(5).replace('-', '/')}</span>
        <span>今天</span>
      </div>
    </Section>
  );
}

function MemberDetail({ detail, busy, run }: {
  detail: AdminMemberDetail;
  busy: boolean;
  run: (task: () => Promise<AdminResult<AdminMemberDetail>>, done: string) => Promise<boolean>;
}) {
  const { week } = detail;
  return (
    <div className="space-y-3 animate-rise">
      <div className="flex items-center gap-3 px-1 pb-1">
        <MemberAvatar member={detail} size={44} />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="truncate text-[15px] font-semibold text-fg">{detail.name}</span>
            {detail.is_admin && <span className="rounded-full bg-surface-2 px-2 py-0.5 text-[11px] text-fg-soft">管理员</span>}
            {!detail.is_active && <span className="rounded-full bg-danger-soft px-2 py-0.5 text-[11px] text-danger">已停用</span>}
          </div>
          <div className="truncate text-[12px] text-fg-faint">{detail.email}</div>
        </div>
      </div>

      <Section
        title="本周"
        aside={
          <span className="text-[12px] tabular-nums text-fg-faint">
            {week.resets_at ? `${timeLabel(week.resets_at)} 重置` : '还没开始'}
          </span>
        }
      >
        <div className="mb-1.5 flex items-baseline justify-between text-[12.5px] tabular-nums">
          <span className={week.credits >= week.limit ? 'text-danger' : 'text-fg'}>
            {num(Math.min(week.credits, week.limit))} <span className="text-fg-faint">/ {week.limit.toLocaleString()}</span>
          </span>
        </div>
        <WeekBar used={week.credits} limit={week.limit} className="h-1.5" />
      </Section>

      <TierSection detail={detail} busy={busy} run={run} />
      <CreditsSection detail={detail} busy={busy} run={run} />
      <DailyChart daily={detail.daily} />

      {detail.events.length > 0 && (
        <Section title="记录">
          <ul className="space-y-2">
            {detail.events.map((e) => (
              <li key={e.id} className="flex items-baseline justify-between gap-3 text-[12.5px]">
                <span className="min-w-0 text-fg-soft">{e.summary}</span>
                <span className="shrink-0 text-[11px] tabular-nums text-fg-faint">
                  {e.admin ? `${e.admin} ` : ''}
                  {timeLabel(e.created_at)}
                </span>
              </li>
            ))}
          </ul>
        </Section>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ 面板 */

type Filter = 'all' | 'adjusted';

export function AdminDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [rows, setRows] = useState<AdminMemberRow[] | null>(null);
  const [complete, setComplete] = useState(true);
  const [listError, setListError] = useState('');
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<Filter>('all');
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<AdminMemberDetail | null>(null);
  const [detailError, setDetailError] = useState('');
  const [busy, setBusy] = useState(false);
  const selectedRef = useRef<string | null>(null);

  const loadList = useCallback(async () => {
    const res = await admin.members();
    if (!res.ok) {
      setListError(res.error);
      return;
    }
    setListError('');
    setRows(res.data.members);
    setComplete(res.data.complete);
  }, []);

  useEffect(() => {
    if (!open) return;
    void loadList();
  }, [open, loadList]);

  useEffect(() => {
    if (!open) {
      setSelected(null);
      setDetail(null);
      setQuery('');
    }
  }, [open]);

  const select = useCallback(async (id: string) => {
    selectedRef.current = id;
    setSelected(id);
    setDetailError('');
    setDetail((d) => (d?.id === id ? d : null));
    const res = await admin.member(id);
    if (selectedRef.current !== id) return;
    if (res.ok) setDetail(res.data);
    else setDetailError(res.error);
  }, []);

  const run = useCallback(async (task: () => Promise<AdminResult<AdminMemberDetail>>, done: string) => {
    setBusy(true);
    const res = await task();
    setBusy(false);
    if (!res.ok) {
      toast(res.error, { tone: 'danger' });
      return false;
    }
    setDetail(res.data);
    toast(done);
    void loadList();
    return true;
  }, [loadList]);

  const visible = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (rows ?? []).filter((m) => {
      if (filter === 'adjusted' && m.tier.level === 1 && !m.tier.until && m.extra <= 0) return false;
      if (!q) return true;
      return m.name.toLowerCase().includes(q) || m.email.toLowerCase().includes(q);
    });
  }, [rows, query, filter]);

  return (
    <Dialog open={open} onClose={onClose} title="成员额度" className="max-w-[920px]">
      <div className="flex h-[min(680px,80dvh)] border-t border-line">
        {/* 名单 */}
        <div className={cn('flex w-full flex-col border-line md:w-[300px] md:shrink-0 md:border-r', selected && 'max-md:hidden')}>
          <div className="space-y-2 p-3">
            <label className="flex h-9 items-center gap-2 rounded-xl bg-surface-2 px-3">
              <Search className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索名字或邮箱"
                className="min-w-0 flex-1 bg-transparent text-[13px] text-fg outline-none placeholder:text-fg-faint"
              />
            </label>
            <Segmented<Filter>
              value={filter}
              options={[
                { value: 'all', label: '全部' },
                { value: 'adjusted', label: '已调整' },
              ]}
              onChange={(v) => setFilter(v)}
            />
            {!complete && <p className="px-1 text-[11.5px] text-danger">暂时连不上 LockAuth，名单可能不全</p>}
          </div>
          <ul className="min-h-0 flex-1 overflow-y-auto px-2 pb-3">
            {listError && <li className="px-3 py-6 text-center text-[12.5px] text-danger">{listError}</li>}
            {!rows && !listError &&
              Array.from({ length: 6 }).map((_, i) => (
                <li key={i} className="flex items-center gap-2.5 px-2.5 py-2.5">
                  <span className="h-8 w-8 animate-pulse rounded-full bg-surface-2" />
                  <span className="h-3 w-24 animate-pulse rounded-full bg-surface-2" />
                </li>
              ))}
            {rows && visible.length === 0 && <li className="px-3 py-6 text-center text-[12.5px] text-fg-faint">没有符合的成员</li>}
            {visible.map((m) => (
              <li key={m.id}>
                <button
                  type="button"
                  onClick={() => void select(m.id)}
                  className={cn(
                    'flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left transition-colors',
                    selected === m.id ? 'bg-surface-2' : 'hover:bg-surface-2/60',
                    !m.is_active && 'opacity-50',
                  )}
                >
                  <MemberAvatar member={m} />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate text-[13px] text-fg">{m.name}</span>
                      <TierPill member={m} />
                      {m.extra > 0 && (
                        <span className="shrink-0 text-[11px] tabular-nums text-accent-ink">+{num(m.extra)}</span>
                      )}
                    </div>
                    <div className="mt-1 flex items-center gap-2">
                      <WeekBar used={m.week.credits} limit={m.week.limit} className="flex-1" />
                      <span className="w-[68px] shrink-0 text-right text-[10.5px] tabular-nums text-fg-faint">
                        {lastUsedLabel(m.last_used)}
                      </span>
                    </div>
                  </div>
                </button>
              </li>
            ))}
          </ul>
        </div>

        {/* 详情 */}
        <div className={cn('min-w-0 flex-1 overflow-y-auto p-4 md:p-5', !selected && 'max-md:hidden')}>
          {selected && (
            <button
              type="button"
              onClick={() => setSelected(null)}
              className="-ml-1 mb-2 flex items-center gap-1 rounded-lg px-1.5 py-1 text-[12.5px] text-fg-faint transition-colors hover:text-fg md:hidden"
            >
              <ChevronLeft className="h-4 w-4" />
              成员
            </button>
          )}
          {!selected && (
            <div className="flex h-full items-center justify-center text-[12.5px] text-fg-faint">选一位成员</div>
          )}
          {selected && detailError && <p className="py-10 text-center text-[12.5px] text-danger">{detailError}</p>}
          {selected && !detail && !detailError && (
            <div className="space-y-3">
              {[56, 96, 140, 180].map((h, i) => (
                <div key={i} className="animate-pulse rounded-2xl bg-surface-2" style={{ height: h }} />
              ))}
            </div>
          )}
          {selected && detail && detail.id === selected && <MemberDetail detail={detail} busy={busy} run={run} />}
        </div>
      </div>
    </Dialog>
  );
}

"""
Campbell 配额用量服务

计费口径（2026-09 起）：按上游真实 token 用量折算，不再按调用次数。

计费量（units）以「Campbell 的输入 token」为 1 单位，各模型权重写在 models.json 的 billing 字段里。
权重是 LockAI 自己的定价口径（最初按 gpt-6-astra 的价目表定），换上游模型不跟着变，由管理员整体调整：

    Campbell           输入 1    缓存输入 0.1   输出 5
    绘图               输入 0.5  输出 3

    credits = units / TOKENS_PER_CREDIT

规则：
- 1 credit = 5000 units，普通一问一答约 1 credit
- 出图不足 IMAGE_MIN_CREDITS 的按下限计，因为一张图要占住 worker 数十秒
- Scooby 免费（models.json 未标 billable）
- 失败不扣
- 只有周额，按档位：标准 200（默认）、加量 1000、畅用 10000 credits
- 周期滚动计算：上一个周期结束后第一次扣费时开始，7 天后重置

管理员发放（管理面板，见 services/quota_admin.py）：
- 档位分长期和临时两层：临时档位到期前代替长期档位，到期后自动回到长期档位。
  面板只能发标准、加量（GRANTABLE_TIERS）；畅用只用 scripts/set_tier.py 设，面板也不能改畅用的人
- 额外 credits：一笔笔单独发，可以限时或长期有效。每周额度用完后才扣，先扣最早到期的；收回后剩下的作废
"""

from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from models import db, CampbellQuota, CampbellUsage, CreditGrant


SHANGHAI_TZ = timezone(timedelta(hours=8))

TOKENS_PER_CREDIT = float(os.getenv("CREDIT_TOKEN_SCALE", "5000"))
IMAGE_MIN_CREDITS = float(os.getenv("IMAGE_MIN_CREDITS", "2"))

# 档位：等级 → 名字和每周额度（credits）
TIERS: dict[int, dict] = {
    1: {"name": "标准", "weekly": 200},
    2: {"name": "加量", "weekly": 1000},
    3: {"name": "畅用", "weekly": 10000},
}
DEFAULT_TIER = 1
# 管理面板能发的档位
GRANTABLE_TIERS = (1, 2)
WINDOW = timedelta(days=7)
# 额外 credits 用到只剩这么点就当用完（浮点误差）
_EPS = 1e-6

# models.json 未配置 billing 时的兜底权重（按 gpt-6-astra）
DEFAULT_WEIGHTS = {"input": 1.0, "cached_input": 0.1, "output": 5.0}


def _now_sh() -> datetime:
    return datetime.now(SHANGHAI_TZ)


def _today_key() -> str:
    return _now_sh().strftime("%Y-%m-%d")


def _month_prefix() -> str:
    return _now_sh().strftime("%Y-%m")


def _iso_utc(value: datetime | None) -> str | None:
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if value else None


def _reset_label(resets_at: datetime) -> str:
    """给用户看的重置时间（北京时间）：11月20日 14:05"""
    local = resets_at.replace(tzinfo=timezone.utc).astimezone(SHANGHAI_TZ)
    return f"{local.month}月{local.day}日 {local:%H:%M}"


def tier_of(level: int | None) -> dict:
    level = level if level in TIERS else DEFAULT_TIER
    return {"level": level, **TIERS[level]}


def tier_state(row, now: datetime | None = None) -> tuple[int, int, datetime | None]:
    """(现在生效的档位, 长期档位, 临时档位的到期时间)；没有临时档位或已到期时到期时间为 None"""
    now = now or datetime.utcnow()
    base = row.tier if row is not None and row.tier in TIERS else DEFAULT_TIER
    if row is not None and row.temp_tier in TIERS and row.temp_tier_until and row.temp_tier_until > now:
        return row.temp_tier, base, row.temp_tier_until
    return base, base, None


def grant_remaining(grant: CreditGrant) -> float:
    return max(0.0, float(grant.credits or 0) - float(grant.used or 0))


def grant_status(grant: CreditGrant, now: datetime | None = None) -> str:
    """active 可用 / used_up 用完 / expired 到期 / revoked 收回"""
    now = now or datetime.utcnow()
    if grant.revoked_at:
        return "revoked"
    if grant_remaining(grant) <= _EPS:
        return "used_up"
    if grant.expires_at and grant.expires_at <= now:
        return "expired"
    return "active"


def live_grants_query(now: datetime):
    """还能用的额外 credits，按扣的顺序：先到期的在前，长期有效的最后"""
    return (
        CreditGrant.query
        .filter(CreditGrant.revoked_at.is_(None))
        .filter(or_(CreditGrant.expires_at.is_(None), CreditGrant.expires_at > now))
        .filter(CreditGrant.used < CreditGrant.credits - _EPS)
        .order_by(CreditGrant.expires_at.is_(None), CreditGrant.expires_at, CreditGrant.id)
    )


def parse_usage(raw: dict | None) -> dict[str, int]:
    """把上游返回的 usage 拆成 新增输入 / 缓存输入 / 输出 三段。"""
    if not isinstance(raw, dict):
        return {"new_input": 0, "cached_input": 0, "output": 0}
    prompt = int(raw.get("prompt_tokens") or raw.get("input_tokens") or 0)
    details = raw.get("prompt_tokens_details") or raw.get("input_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    # Anthropic 原生把缓存命中放在顶层 cache_read_input_tokens
    cached = cached or int(raw.get("cache_read_input_tokens") or 0)
    cached = max(0, min(cached, prompt))
    output = int(raw.get("completion_tokens") or raw.get("output_tokens") or 0)
    return {"new_input": prompt - cached, "cached_input": cached, "output": output}


def weights_of(model_cfg: dict | None) -> dict[str, float]:
    billing = (model_cfg or {}).get("billing")
    if not isinstance(billing, dict):
        return dict(DEFAULT_WEIGHTS)
    return {
        "input": float(billing.get("input", DEFAULT_WEIGHTS["input"])),
        "cached_input": float(billing.get("cached_input", 0.0)),
        "output": float(billing.get("output", DEFAULT_WEIGHTS["output"])),
    }


def units_of(usage: dict[str, int], weights: dict[str, float]) -> dict[str, float]:
    return {
        "new_input_units": usage["new_input"] * weights["input"],
        "cached_input_units": usage["cached_input"] * weights["cached_input"],
        "output_units": usage["output"] * weights["output"],
    }


def cost_multiplier(model_cfg: dict | None) -> float:
    """这个模型相对 Campbell 的计费倍数（按输入权重算；Opus 5.5 是 5）"""
    return max(1.0, weights_of(model_cfg)["input"] / DEFAULT_WEIGHTS["input"])


class QuotaError(Exception):
    def __init__(self, scope: str, message: str):
        super().__init__(message)
        self.scope = scope  # "weekly"


class UsageService:
    """配额查询 / 扣减 / 拦截。"""

    TOKENS_PER_CREDIT = TOKENS_PER_CREDIT
    IMAGE_MIN_CREDITS = IMAGE_MIN_CREDITS
    # 预检时假定的最小开销：聊天按一轮中位值，出图按下限
    CHAT_COST = 1.0
    IMAGE_COST = IMAGE_MIN_CREDITS

    @staticmethod
    def cost_multiplier(model_cfg: dict | None) -> float:
        return cost_multiplier(model_cfg)

    @staticmethod
    def tier_name(level: int) -> str:
        return tier_of(level)["name"]

    @staticmethod
    def credits_of(units: float) -> float:
        return round((units or 0.0) / TOKENS_PER_CREDIT, 2)

    def _day_row(self, user_id: str, day: str):
        return CampbellUsage.query.filter_by(user_id=user_id, day=day).first()

    def get_today(self, user_id: str) -> dict:
        day = _today_key()
        row = self._day_row(user_id, day)
        units = row.billed_units if row else 0.0
        return {
            "day": day,
            "chat_calls": row.chat_calls if row else 0,
            "image_calls": row.image_calls if row else 0,
            "units": round(units, 1),
            "credits": self.credits_of(units),
        }

    def get_month(self, user_id: str) -> dict:
        prefix = _month_prefix()
        row = (
            db.session.query(
                func.coalesce(func.sum(CampbellUsage.chat_calls), 0),
                func.coalesce(func.sum(CampbellUsage.image_calls), 0),
                func.coalesce(func.sum(CampbellUsage.new_input_units), 0.0),
                func.coalesce(func.sum(CampbellUsage.cached_input_units), 0.0),
                func.coalesce(func.sum(CampbellUsage.output_units), 0.0),
                func.coalesce(func.sum(CampbellUsage.floor_units), 0.0),
            )
            .filter(CampbellUsage.user_id == user_id)
            .filter(CampbellUsage.day.like(f"{prefix}-%"))
            .first()
        )
        units = float(row[2] or 0) + float(row[3] or 0) + float(row[4] or 0) + float(row[5] or 0)
        return {
            "month": prefix,
            "chat_calls": int(row[0] or 0),
            "image_calls": int(row[1] or 0),
            "units": round(units, 1),
            "credits": self.credits_of(units),
        }

    # ---------------- 周期额度 ----------------

    @staticmethod
    def _quota_row(user_id: str):
        return db.session.get(CampbellQuota, user_id)

    @staticmethod
    def _active_window(row, now: datetime) -> tuple[datetime | None, float]:
        """当前周期的开始时间和已用量；没有进行中的周期返回 (None, 0)"""
        if row is None or row.window_started_at is None or now >= row.window_started_at + WINDOW:
            return None, 0.0
        return row.window_started_at, float(row.window_units or 0.0)

    def get_tier(self, user_id: str) -> dict:
        """现在生效的档位；临时档位带上到期时间 until"""
        row = self._quota_row(user_id) if user_id else None
        level, _base, until = tier_state(row)
        return {**tier_of(level), "until": _iso_utc(until)}

    def weekly_limit(self, user_id: str) -> float:
        row = self._quota_row(user_id) if user_id else None
        return TIERS[tier_state(row)[0]]["weekly"]

    # ---------------- 额外 credits ----------------

    @staticmethod
    def live_grants(user_id: str, now: datetime | None = None) -> list[CreditGrant]:
        return live_grants_query(now or datetime.utcnow()).filter(CreditGrant.user_id == user_id).all()

    def extra_balance(self, user_id: str, now: datetime | None = None) -> float:
        return round(sum(grant_remaining(g) for g in self.live_grants(user_id, now)), 2) if user_id else 0.0

    def get_extra(self, user_id: str) -> dict:
        grants = self.live_grants(user_id) if user_id else []
        return {
            "balance": round(sum(grant_remaining(g) for g in grants), 2),
            "grants": [
                {"remaining": round(grant_remaining(g), 2), "credits": g.credits, "expires_at": _iso_utc(g.expires_at)}
                for g in grants
            ],
        }

    def _draw_grants(self, user_id: str, credits: float, now: datetime) -> None:
        """从额外 credits 里扣（先到期的先扣）；不够扣的部分就让周额超一点，和没有额外 credits 时一样"""
        for grant in self.live_grants(user_id, now):
            if credits <= _EPS:
                return
            take = min(grant_remaining(grant), credits)
            grant.used = float(grant.used or 0) + take
            credits -= take

    # ---------------- 管理员设置 ----------------

    def set_temp_tier(self, user_id: str, level: int, until: datetime) -> None:
        if level not in TIERS:
            raise ValueError(f"档位只能是 {sorted(TIERS)}")
        row = self._quota_row(user_id)
        if row is None:
            row = CampbellQuota(user_id=user_id, tier=DEFAULT_TIER, window_units=0.0)
            db.session.add(row)
        row.temp_tier, row.temp_tier_until = level, until
        db.session.commit()

    def end_temp_tier(self, user_id: str) -> None:
        row = self._quota_row(user_id)
        if row is not None:
            row.temp_tier, row.temp_tier_until = None, None
            db.session.commit()

    def grant_credits(self, user_id: str, credits: float, *, expires_at: datetime | None = None,
                      note: str | None = None, admin_id: str | None = None, admin_name: str | None = None) -> CreditGrant:
        grant = CreditGrant(user_id=user_id, credits=float(credits), used=0.0, expires_at=expires_at,
                            note=note or None, granted_by=admin_id, granted_by_name=admin_name)
        db.session.add(grant)
        db.session.commit()
        return grant

    def revoke_grant(self, grant: CreditGrant) -> None:
        grant.revoked_at = datetime.utcnow()
        db.session.commit()

    def get_week(self, user_id: str) -> dict:
        row = self._quota_row(user_id) if user_id else None
        started, units = self._active_window(row, datetime.utcnow())
        resets_at = started + WINDOW if started else None
        return {
            "units": round(units, 1),
            "credits": self.credits_of(units),
            "started_at": _iso_utc(started),
            "resets_at": _iso_utc(resets_at),
        }

    def set_tier(self, user_id: str, level: int) -> dict:
        """设长期档位，同时结束临时档位"""
        if level not in TIERS:
            raise ValueError(f"档位只能是 {sorted(TIERS)}")
        row = self._quota_row(user_id)
        if row is None:
            row = CampbellQuota(user_id=user_id, tier=level, window_units=0.0)
            db.session.add(row)
        else:
            row.tier = level
        row.temp_tier, row.temp_tier_until = None, None
        db.session.commit()
        return tier_of(level)

    def get_summary(self, user_id: str) -> dict:
        tier = self.get_tier(user_id)
        week = self.get_week(user_id)
        limit = tier["weekly"]
        remaining = max(0.0, round(limit - week["credits"], 2))
        return {
            "tier": tier,
            "week": week,
            "extra": self.get_extra(user_id),
            "today": self.get_today(user_id),
            "month": self.get_month(user_id),
            "limits": {
                "weekly": limit,
                # 旧版客户端（LockAI Desktop）还按日额 / 月额读：都给周额，免得报错
                "daily": limit,
                "monthly": limit,
                "tokens_per_credit": TOKENS_PER_CREDIT,
                "image_min_credits": IMAGE_MIN_CREDITS,
            },
            "remaining": {"weekly": remaining, "daily": remaining, "monthly": remaining},
            "resets_at": week["resets_at"],
        }

    def available(self, user_id: str) -> float:
        """现在还能花多少 credits：本周剩下的周额加上额外 credits"""
        now = datetime.utcnow()
        row = self._quota_row(user_id)
        limit = TIERS[tier_state(row, now)[0]]["weekly"]
        used = self.credits_of(self._active_window(row, now)[1])
        return round(max(0.0, limit - used) + self.extra_balance(user_id, now), 2)

    def check(self, user_id: str, cost: float = 0.0) -> tuple[bool, str | None, str | None]:
        """检查再花 cost credits 是否会超额。返回 (ok, scope, message)。"""
        if not user_id:
            return True, None, None
        now = datetime.utcnow()
        row = self._quota_row(user_id)
        limit = TIERS[tier_state(row, now)[0]]["weekly"]
        started, units = self._active_window(row, now)
        used = self.credits_of(units)
        if used + cost <= limit:
            return True, None, None
        # 周额不够的部分从额外 credits 里出
        if self.extra_balance(user_id, now) + max(0.0, limit - used) >= cost:
            return True, None, None
        when = f"{_reset_label(started + WINDOW)} 重置" if started else "额度不足"
        return False, "weekly", (
            f"本周 Campbell 额度已用完（{min(used, limit):g}/{limit}），{when}。你可以切换 Scooby 继续使用。"
        )

    def _charge_window(self, user_id: str, units: float) -> None:
        """记进当前周期；上一个周期已经结束（或从没开始）就从现在开始新周期。
        超出周额的部分从额外 credits 里扣（周期内中途换档位时，按现在的档位算，已经超出的不追扣）"""
        if units <= 0:
            return
        now = datetime.utcnow()
        row = self._quota_row(user_id)
        if row is None:
            row = CampbellQuota(user_id=user_id, tier=DEFAULT_TIER, window_units=0.0)
            db.session.add(row)
        if self._active_window(row, now)[0] is None:
            row.window_started_at = now
            row.window_units = 0.0
        limit_units = TIERS[tier_state(row, now)[0]]["weekly"] * TOKENS_PER_CREDIT
        before = row.window_units or 0.0
        row.window_units = before + units
        over = max(0.0, row.window_units - limit_units) - max(0.0, before - limit_units)
        if over > 0:
            self._draw_grants(user_id, over / TOKENS_PER_CREDIT, now)

    def _accumulate(
        self,
        user_id: str,
        *,
        chat_delta: int = 0,
        image_delta: int = 0,
        new_input_units: float = 0.0,
        cached_input_units: float = 0.0,
        output_units: float = 0.0,
        floor_units: float = 0.0,
    ) -> None:
        if not user_id:
            return
        total = new_input_units + cached_input_units + output_units + floor_units
        day = _today_key()
        for _ in range(2):
            # 周期用量和日汇总在同一次提交里；插入日汇总冲突回滚时两者一起撤销，重试时一起重记
            self._charge_window(user_id, total)
            row = self._day_row(user_id, day)
            if row is None:
                row = CampbellUsage(
                    user_id=user_id,
                    day=day,
                    chat_calls=max(0, chat_delta),
                    image_calls=max(0, image_delta),
                    new_input_units=new_input_units,
                    cached_input_units=cached_input_units,
                    output_units=output_units,
                    floor_units=floor_units,
                )
                db.session.add(row)
                try:
                    db.session.commit()
                    return
                except IntegrityError:
                    db.session.rollback()
                    continue
            row.chat_calls = (row.chat_calls or 0) + chat_delta
            row.image_calls = (row.image_calls or 0) + image_delta
            row.new_input_units = (row.new_input_units or 0.0) + new_input_units
            row.cached_input_units = (row.cached_input_units or 0.0) + cached_input_units
            row.output_units = (row.output_units or 0.0) + output_units
            row.floor_units = (row.floor_units or 0.0) + floor_units
            db.session.commit()
            return

    def record_chat_call(self, user_id: str, raw_usage: dict | None = None,
                         model_cfg: dict | None = None) -> float:
        """记一次计费聊天请求，返回本次消耗的 credits。"""
        units = units_of(parse_usage(raw_usage), weights_of(model_cfg))
        self._accumulate(user_id, chat_delta=1, **units)
        return self.credits_of(sum(units.values()))

    def record_fixed_call(self, user_id: str, units: float) -> float:
        """按次计价的调用（作曲）：固定计费量记在 floor_units，不占新表字段。返回本次消耗的 credits。"""
        units = max(0.0, float(units or 0))
        self._accumulate(user_id, floor_units=units)
        return self.credits_of(units)

    def record_image_call(self, user_id: str, raw_usage: dict | None = None,
                          model_cfg: dict | None = None) -> float:
        """记一次出图，不足下限的按下限补足，返回本次消耗的 credits。"""
        units = units_of(parse_usage(raw_usage), weights_of(model_cfg))
        total = sum(units.values())
        floor_units = max(0.0, IMAGE_MIN_CREDITS * TOKENS_PER_CREDIT - total)
        self._accumulate(user_id, image_delta=1, floor_units=floor_units, **units)
        return self.credits_of(total + floor_units)

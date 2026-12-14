"""管理面板：给成员调档位、发额外 credits（限时或长期），每次操作留记录。

成员名单来自 LockAuth 的 /api/auth/service/users（用 LockAI 的服务密钥，缓存 60 秒）；
LockAuth 暂时连不上时退回本地见过的成员（登录过或用过额度的），面板上会提示名单不全。
规则（档位怎么叠、credits 怎么扣）在 services/usage.py。
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import func

from models import AuthSession, CampbellQuota, CampbellUsage, CreditGrant, QuotaEvent, db
from services import lockauth
from services.usage import (
    GRANTABLE_TIERS,
    SHANGHAI_TZ,
    TIERS,
    UsageService,
    grant_remaining,
    grant_status,
    live_grants_query,
    tier_of,
    tier_state,
)

MEMBERS_TTL = 60
MAX_GRANT_CREDITS = 100_000
MAX_DAYS_AHEAD = 731
NOTE_MAX = 100
DAILY_DAYS = 28

_members: dict[str, Any] = {"at": 0.0, "users": None}


class AdminError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if value else None


def _day_label(value: datetime) -> str:
    local = value.replace(tzinfo=timezone.utc).astimezone(SHANGHAI_TZ)
    return f"{local.month}月{local.day}日"


def _credits_label(value: float) -> str:
    return f"{value:,.0f}" if abs(value - round(value)) < 0.05 else f"{value:,.1f}"


def parse_until(raw: str | None) -> datetime | None:
    """'YYYY-MM-DD' → 那天北京时间结束时（存 UTC）；空表示长期"""
    if not raw:
        return None
    try:
        day = date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise AdminError("日期格式不对") from exc
    today = datetime.now(SHANGHAI_TZ).date()
    if day < today:
        raise AdminError("到期日不能早于今天")
    if day > today + timedelta(days=MAX_DAYS_AHEAD):
        raise AdminError("到期日最多两年内；更久的请选长期")
    end = datetime(day.year, day.month, day.day, tzinfo=SHANGHAI_TZ) + timedelta(days=1)
    return end.astimezone(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- 成员

def _fetch_lockauth_members() -> list[dict] | None:
    now = time.time()
    if _members["users"] is not None and now - _members["at"] < MEMBERS_TTL:
        return _members["users"]
    try:
        response = httpx.get(
            f"{lockauth.ISSUER}/api/auth/service/users",
            params={"style": "avatarmd"},
            headers={"X-Service-Key": lockauth.client_secret()},
            timeout=10.0,
        )
        response.raise_for_status()
        users = [u for u in (response.json().get("users") or []) if isinstance(u, dict) and u.get("id") is not None]
    except (httpx.HTTPError, ValueError) as exc:
        print(f"[Admin] 拉 LockAuth 成员名单失败: {type(exc).__name__}: {exc}")
        return None
    _members.update(at=now, users=users)
    return users


def members() -> tuple[dict[str, dict], bool]:
    """{用户编号: 资料}，以及名单是否完整（来自 LockAuth）"""
    remote = _fetch_lockauth_members()
    result: dict[str, dict] = {}
    for u in remote or []:
        uid = str(u["id"])
        result[uid] = {
            "id": uid,
            "name": str(u.get("name") or ""),
            "email": str(u.get("email") or ""),
            "avatar_url": u.get("avatar_url") or None,
            "is_admin": bool(u.get("is_admin")),
            "is_active": bool(u.get("is_active", True)),
        }
    # 本地见过、LockAuth 名单里没有的（名单拿不到，或账号已删）也列出来，不然发出去的额度没处看
    seen = {r.user_id for r in CampbellQuota.query.with_entities(CampbellQuota.user_id)}
    seen |= {r.user_id for r in CreditGrant.query.with_entities(CreditGrant.user_id).distinct()}
    seen |= {r.user_id for r in CampbellUsage.query.with_entities(CampbellUsage.user_id).distinct()}
    names = {
        r.user_id: r
        for r in AuthSession.query.order_by(AuthSession.last_seen_at.asc()).all()
    }
    seen |= set(names)
    for uid in seen:
        if uid in result:
            continue
        s = names.get(uid)
        result[uid] = {
            "id": uid,
            "name": (s.name if s else "") or f"用户 {uid}",
            "email": (s.email if s else "") or "",
            "avatar_url": (s.picture if s else None) or None,
            "is_admin": bool(s.is_admin) if s else False,
            "is_active": remote is None,
        }
    return result, remote is not None


def _member_or_404(uid: str) -> dict:
    found = members()[0].get(str(uid))
    if not found:
        raise AdminError("没有这个成员", 404)
    return found


# ---------------------------------------------------------------- 列表与详情

def _tier_view(row, now: datetime) -> dict:
    level, base, until = tier_state(row, now)
    return {
        **tier_of(level),
        "until": _iso(until),
        "base": tier_of(base),
        "editable": base in GRANTABLE_TIERS,
    }


def _week_view(usage: UsageService, row, now: datetime) -> dict:
    started, units = usage._active_window(row, now)
    return {
        "credits": usage.credits_of(units),
        "resets_at": _iso(started + timedelta(days=7)) if started else None,
    }


def _since_day(days: int) -> str:
    return (datetime.now(SHANGHAI_TZ).date() - timedelta(days=days - 1)).isoformat()


def list_members(usage: UsageService) -> dict:
    now = datetime.utcnow()
    people, complete = members()
    quotas = {r.user_id: r for r in CampbellQuota.query.all()}
    balances: dict[str, float] = {}
    for g in live_grants_query(now).all():
        balances[g.user_id] = balances.get(g.user_id, 0.0) + grant_remaining(g)
    usage_cols = (
        CampbellUsage.new_input_units + CampbellUsage.cached_input_units
        + CampbellUsage.output_units + CampbellUsage.floor_units
    )
    month = dict(
        db.session.query(CampbellUsage.user_id, func.coalesce(func.sum(usage_cols), 0.0))
        .filter(CampbellUsage.day >= _since_day(30))
        .group_by(CampbellUsage.user_id)
        .all()
    )
    last_day = dict(
        db.session.query(CampbellUsage.user_id, func.max(CampbellUsage.day)).group_by(CampbellUsage.user_id).all()
    )
    rows = []
    for uid, person in people.items():
        row = quotas.get(uid)
        tier = _tier_view(row, now)
        rows.append({
            **person,
            "tier": tier,
            "week": {**_week_view(usage, row, now), "limit": tier["weekly"]},
            "extra": round(balances.get(uid, 0.0), 2),
            "month_credits": usage.credits_of(float(month.get(uid) or 0.0)),
            "last_used": last_day.get(uid),
        })
    # 最近用过的在前，没用过的按编号
    rows.sort(key=lambda r: (r["last_used"] is None, _neg_day(r["last_used"]), _num(r["id"])))
    return {"members": rows, "complete": complete, "grantable_tiers": [tier_of(t) for t in GRANTABLE_TIERS]}


def _neg_day(day: str | None) -> int:
    return -int(day.replace("-", "")) if day else 0


def _num(uid: str) -> tuple[int, str]:
    return (int(uid), "") if uid.isdigit() else (1 << 30, uid)


def _grant_view(g: CreditGrant, now: datetime) -> dict:
    return {
        "id": g.id,
        "credits": round(g.credits, 2),
        "used": round(min(g.used or 0.0, g.credits), 2),
        "remaining": round(grant_remaining(g), 2),
        "expires_at": _iso(g.expires_at),
        "note": g.note,
        "granted_by": g.granted_by_name,
        "created_at": _iso(g.created_at),
        "revoked_at": _iso(g.revoked_at),
        "status": grant_status(g, now),
    }


def member_detail(usage: UsageService, uid: str) -> dict:
    person = _member_or_404(uid)
    now = datetime.utcnow()
    row = db.session.get(CampbellQuota, person["id"])
    tier = _tier_view(row, now)
    grants = (
        CreditGrant.query.filter_by(user_id=person["id"]).order_by(CreditGrant.created_at.desc()).limit(50).all()
    )
    events = (
        QuotaEvent.query.filter_by(user_id=person["id"]).order_by(QuotaEvent.created_at.desc()).limit(30).all()
    )
    usage_cols = (
        CampbellUsage.new_input_units + CampbellUsage.cached_input_units
        + CampbellUsage.output_units + CampbellUsage.floor_units
    )
    by_day = dict(
        db.session.query(CampbellUsage.day, usage_cols)
        .filter(CampbellUsage.user_id == person["id"], CampbellUsage.day >= _since_day(DAILY_DAYS))
        .all()
    )
    start = datetime.now(SHANGHAI_TZ).date() - timedelta(days=DAILY_DAYS - 1)
    daily = []
    for i in range(DAILY_DAYS):
        day = (start + timedelta(days=i)).isoformat()
        daily.append({"day": day, "credits": usage.credits_of(float(by_day.get(day) or 0.0))})
    return {
        **person,
        "tier": tier,
        "week": {**_week_view(usage, row, now), "limit": tier["weekly"]},
        "extra": usage.extra_balance(person["id"], now),
        "grants": [_grant_view(g, now) for g in grants],
        "events": [
            {"id": e.id, "summary": e.summary, "admin": e.admin_name, "created_at": _iso(e.created_at)} for e in events
        ],
        "daily": daily,
        "grantable_tiers": [tier_of(t) for t in GRANTABLE_TIERS],
    }


# ---------------------------------------------------------------- 操作

def _log(uid: str, admin: lockauth.AuthUser, action: str, summary: str) -> None:
    db.session.add(QuotaEvent(user_id=uid, admin_id=admin.id, admin_name=admin.name or None,
                              action=action, summary=summary[:300]))
    db.session.commit()
    print(f"[Admin] {admin.name or admin.id} 给用户 {uid}：{summary}")


def set_tier(usage: UsageService, admin: lockauth.AuthUser, uid: str, level: int | None, until_raw: str | None) -> None:
    person = _member_or_404(uid)
    uid = person["id"]
    if level not in GRANTABLE_TIERS:
        raise AdminError("这个档位不能在这里发放")
    row = db.session.get(CampbellQuota, uid)
    _level, base, temp_until = tier_state(row)
    if base not in GRANTABLE_TIERS:
        raise AdminError("这位成员的档位不能在这里调整")
    name = TIERS[level]["name"]
    until = parse_until(until_raw)
    if until is None:
        if level == base and temp_until is None:
            raise AdminError(f"已经是长期「{name}」")
        usage.set_tier(uid, level)
        _log(uid, admin, "tier", f"长期档位改为「{name}」" + ("，临时档位同时结束" if temp_until else ""))
        return
    if level == base:
        raise AdminError(f"长期档位已经是「{name}」")
    usage.set_temp_tier(uid, level, until)
    _log(uid, admin, "temp_tier", f"临时「{name}」至 {_day_label(until - timedelta(seconds=1))}")


def end_temp_tier(usage: UsageService, admin: lockauth.AuthUser, uid: str) -> None:
    person = _member_or_404(uid)
    uid = person["id"]
    row = db.session.get(CampbellQuota, uid)
    level, base, until = tier_state(row)
    if until is None:
        raise AdminError("没有进行中的临时档位")
    if base not in GRANTABLE_TIERS:
        raise AdminError("这位成员的档位不能在这里调整")
    usage.end_temp_tier(uid)
    _log(uid, admin, "temp_tier_end", f"提前结束临时「{TIERS[level]['name']}」")


def grant_credits(usage: UsageService, admin: lockauth.AuthUser, uid: str, credits: float | None,
                  until_raw: str | None, note: str | None) -> CreditGrant:
    person = _member_or_404(uid)
    uid = person["id"]
    try:
        amount = round(float(credits or 0), 1)
    except (TypeError, ValueError) as exc:
        raise AdminError("credits 要是数字") from exc
    if amount <= 0:
        raise AdminError("credits 要大于 0")
    if amount > MAX_GRANT_CREDITS:
        raise AdminError(f"一次最多发 {MAX_GRANT_CREDITS:,} credits")
    note = (note or "").strip()[:NOTE_MAX] or None
    until = parse_until(until_raw)
    grant = usage.grant_credits(uid, amount, expires_at=until, note=note, admin_id=admin.id, admin_name=admin.name)
    span = f"至 {_day_label(until - timedelta(seconds=1))}" if until else "长期有效"
    _log(uid, admin, "credits", f"发放 {_credits_label(amount)} credits，{span}" + (f"（{note}）" if note else ""))
    return grant


def revoke_grant(usage: UsageService, admin: lockauth.AuthUser, grant_id: int) -> None:
    grant = db.session.get(CreditGrant, grant_id)
    if not grant:
        raise AdminError("没有这笔额度", 404)
    status = grant_status(grant)
    if status == "revoked":
        raise AdminError("这笔额度已经收回了")
    left = grant_remaining(grant) if status == "active" else 0.0
    usage.revoke_grant(grant)
    _log(grant.user_id, admin, "credits_revoke",
         f"收回 {_credits_label(grant.credits)} credits（剩余 {_credits_label(left)} 作废）")

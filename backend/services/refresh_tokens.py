"""Refresh token rotation, revocation and reuse detection (P0-2).

Before this module, ``POST /api/auth/refresh`` only verified the JWT
signature and issued a fresh 30-day refresh token. The old token stayed
valid until expiry, so a stolen refresh token meant permanent login, and
password changes / bans could not revoke outstanding sessions.

Now every refresh token carries a ``jti`` registered in a Redis allowlist:

* :func:`issue_refresh_token` mints a token and stores
  ``refresh_token:{jti} -> user_id`` (TTL = refresh token lifetime) plus
  membership in ``refresh_tokens:{user_id}`` (per-user index for revocation).
* :func:`consume_refresh_token` atomically consumes the ``jti`` (Lua
  check-and-delete). Presenting an already-consumed ``jti`` with an
  otherwise valid signature means the token was stolen and replayed, so
  it raises :class:`RefreshTokenReuse` and the caller revokes **all** of
  the user's sessions.
* **Reuse grace window (双 token 无感刷新）**: the same ``jti`` presented
  again within ``REUSE_GRACE_SECONDS`` of a legitimate rotation is
  treated as a concurrent refresh from another tab/device, not theft —
  it returns the payload so the caller issues a fresh token normally.
  Without this, two tabs refreshing at the same moment would look like
  token theft and log the user out everywhere. Past the window, reuse
  is still theft and still revokes all sessions.
* :func:`revoke_all_refresh_tokens` deletes every ``jti`` of a user; it is
  called on password change, password reset, ban and admin session revoke.
  It also clears that user's grace keys, so a revoked token cannot ride
  the grace window.

Tokens issued before this change have no ``jti``. They are accepted
**once** (legacy one-time exchange): the token's signature hash is recorded
in Redis, a fresh ``jti`` token is issued, and any later presentation of
the same legacy token is treated as reuse. This avoids forcing every user
to re-login on deploy day while closing the replay window within one use.
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from typing import Any

from core.redis import get_redis
from core.security import REFRESH_TOKEN_EXPIRE_MINUTES, create_refresh_token, decode_token

logger = logging.getLogger(__name__)

JTI_KEY_PREFIX = "refresh_token:"
USER_SET_PREFIX = "refresh_tokens:"
LEGACY_KEY_PREFIX = "refresh_token_legacy:"
GRACE_KEY_PREFIX = "refresh_token_grace:"
GRACE_SET_PREFIX = "refresh_token_grace_set:"
TOKEN_TTL_SECONDS = REFRESH_TOKEN_EXPIRE_MINUTES * 60
# 并发刷新宽限（秒）：轮换后同一 jti 在此时限内再次出现，视为多标签页
# 并发刷新而非盗用。10 秒足够覆盖同一次刷新的网络抖动，又短到盗用
# 者几乎无法利用（需与合法刷新同一秒重放）。
REUSE_GRACE_SECONDS = 10

# Atomically consume a jti only when it still belongs to this user, and in
# the same step record the reuse grace window (KEYS[3], ARGV[3] seconds).
# Returns 1 when consumed, 0 when already gone (reuse / revoked).
# 消费与记宽限必须在一段 Lua 里原子完成：否则两个并发刷新可能都走到
# “已消费”，第二个在第一个写宽限之前查宽限，仍被误判盗用。
# 宽限 jti 同时记进该用户的宽限集合（KEYS[4]，TTL 与宽限同长），
# 以便 revoke_all 能把已消费 token 的宽限 key 也清掉——只清用户
# 集合里的 jti 是不够的：已消费的 jti 早就被 SREM 出集合了。
_CONSUME_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[2] then
  redis.call('DEL', KEYS[1])
  redis.call('SREM', KEYS[2], ARGV[1])
  redis.call('SET', KEYS[3], '1', 'EX', ARGV[3])
  redis.call('SADD', KEYS[4], ARGV[1])
  redis.call('EXPIRE', KEYS[4], ARGV[3])
  return 1
else
  return 0
end
"""


class InvalidRefreshToken(Exception):
    """Signature invalid, expired, wrong type, or revoked without reuse signal."""


class RefreshTokenReuse(Exception):
    """A validly signed token was presented twice: likely stolen.

    Carries the ``user_id`` so the caller can revoke all of their sessions.
    """

    def __init__(self, user_id: str):
        super().__init__(f"refresh token reuse detected user={user_id}")
        self.user_id = user_id


def _jti_key(jti: str) -> str:
    return f"{JTI_KEY_PREFIX}{jti}"


def _user_set_key(user_id: str) -> str:
    return f"{USER_SET_PREFIX}{user_id}"


def _legacy_key(token_hash: str) -> str:
    return f"{LEGACY_KEY_PREFIX}{token_hash}"


def _grace_key(jti: str) -> str:
    return f"{GRACE_KEY_PREFIX}{jti}"


def _legacy_grace_key(token_hash: str) -> str:
    return f"{GRACE_KEY_PREFIX}legacy:{token_hash}"


def _grace_set_key(user_id: str) -> str:
    return f"{GRACE_SET_PREFIX}{user_id}"


def _grace_key_for_member(member: str) -> str:
    """宽限集合里的成员映射回宽限 key（legacy 成员带 legacy: 前缀）。"""
    if member.startswith("legacy:"):
        return _legacy_grace_key(member[len("legacy:"):])
    return _grace_key(member)


async def issue_refresh_token(
    user_id: str, legal_fingerprint: str | None = None
) -> str:
    jti = uuid.uuid4().hex
    token = create_refresh_token(user_id, legal_fingerprint, jti=jti)
    r = get_redis()
    pipe = r.pipeline()
    pipe.set(_jti_key(jti), user_id, ex=TOKEN_TTL_SECONDS)
    pipe.sadd(_user_set_key(user_id), jti)
    await pipe.execute()
    return token


async def revoke_all_refresh_tokens(user_id: str) -> int:
    """Revoke every refresh token of a user. Returns the number revoked."""
    r = get_redis()
    jtis = await r.smembers(_user_set_key(user_id))
    grace_members = await r.smembers(_grace_set_key(user_id))
    count = 0
    pipe = r.pipeline()
    for jti in jtis:
        member = jti.decode() if isinstance(jti, bytes) else str(jti)
        pipe.delete(_jti_key(member))
        pipe.delete(_grace_key(member))
        count += 1
    for member in grace_members:
        member = member.decode() if isinstance(member, bytes) else str(member)
        pipe.delete(_grace_key_for_member(member))
    pipe.delete(_user_set_key(user_id))
    pipe.delete(_grace_set_key(user_id))
    await pipe.execute()
    if count:
        logger.warning(
            "revoked %s refresh tokens user=%s", count, user_id
        )
    return count


async def consume_refresh_token(token: str) -> dict[str, Any]:
    """Validate a refresh token and consume it for rotation.

    Returns the JWT payload on success. Raises :class:`InvalidRefreshToken`
    for bad/expired/revoked tokens and :class:`RefreshTokenReuse` when a
    validly signed token is presented a second time.
    """
    payload = decode_token(token)
    if not payload or payload.get("type") != "refresh":
        raise InvalidRefreshToken("refresh token 无效或已过期")
    user_id = str(payload.get("sub") or "")
    if not user_id:
        raise InvalidRefreshToken("refresh token 无效或已过期")

    jti = payload.get("jti")
    if not jti:
        return await _consume_legacy_token(token, payload, user_id)

    r = get_redis()
    consumed = await r.eval(
        _CONSUME_LUA,
        4,
        _jti_key(str(jti)),
        _user_set_key(user_id),
        _grace_key(str(jti)),
        _grace_set_key(user_id),
        str(jti),
        user_id,
        str(REUSE_GRACE_SECONDS),
    )
    if consumed == 1:
        # 宽限已由 Lua 在消费的同时记下（原子），见 _CONSUME_LUA。
        return payload
    # 宽限期内再次出现：并发刷新，放行（调用方照常签发新 token）。
    if await r.get(_grace_key(str(jti))):
        return payload
    # Valid signature but the jti is already gone: the token was rotated
    # (and is being replayed) or the session was revoked. Treat replay of
    # a rotated token as theft; a merely-revoked token is indistinguishable
    # here, and revoking again is harmless.
    raise RefreshTokenReuse(user_id)


async def _consume_legacy_token(
    token: str, payload: dict[str, Any], user_id: str
) -> dict[str, Any]:
    """One-time exchange for pre-rotation tokens (no ``jti`` claim).

    The token's signature hash is recorded so a second presentation is
    detected as reuse. The hash marker lives at most the token's remaining
    lifetime (bounded by the 30-day TTL).
    """
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    key = _legacy_key(token_hash)
    r = get_redis()
    already_used = await r.set(key, user_id, ex=TOKEN_TTL_SECONDS, nx=True)
    if already_used is None:
        # 宽限期内再次出现：与 jti 路径一样，视为并发刷新而非盗用。
        if await r.get(_legacy_grace_key(token_hash)):
            return payload
        raise RefreshTokenReuse(user_id)
    await r.set(_legacy_grace_key(token_hash), "1", ex=REUSE_GRACE_SECONDS)
    await r.sadd(_grace_set_key(user_id), f"legacy:{token_hash}")
    await r.expire(_grace_set_key(user_id), REUSE_GRACE_SECONDS)
    return payload

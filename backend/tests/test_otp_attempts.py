"""OTP 连续输错作废 tests/test_otp_attempts.py（P1-5）。

旧实现：验证码 6 位数字、无单账号次数限制，5 分钟内可无限试错。
新规则：同一邮箱同一用途连续输错 5 次，当前验证码作废并抛
OTPAttemptsExceeded（400“请重新获取”）；验证成功清零计数；
不同用途的计数互不干扰。
"""

import pytest

from services import otp
from services.otp import OTPAttemptsExceeded, check_otp, verify_otp


class FakeRedis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value
        return True

    async def delete(self, *keys):
        n = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                n += 1
        return n

    async def eval(self, script, numkeys, *args):
        if "INCR" in script:
            key = args[0]
            val = int(self.store.get(key, 0)) + 1
            self.store[key] = str(val)
            return val
        # consume 脚本：值匹配才删除
        key, code = args[0], args[1]
        if self.store.get(key) == code:
            del self.store[key]
            return 1
        return 0


@pytest.fixture
def redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(otp, "get_redis", lambda: r)
    return r


async def _set_code(redis, purpose="login", email="u@example.com", code="123456"):
    await redis.set(f"otp:{purpose}:{email}", code)


async def test_four_wrong_then_correct_ok(redis):
    await _set_code(redis)
    for _ in range(4):
        assert await verify_otp("u@example.com", "000000", "login") is False
    assert await verify_otp("u@example.com", "123456", "login") is True


async def test_fifth_wrong_voids_code(redis):
    await _set_code(redis)
    for _ in range(4):
        assert await verify_otp("u@example.com", "000000", "login") is False
    with pytest.raises(OTPAttemptsExceeded):
        await verify_otp("u@example.com", "000000", "login")
    # 验证码已被作废，即使输对也验证失败
    assert await verify_otp("u@example.com", "123456", "login") is False
    assert "otp:login:u@example.com" not in redis.store


async def test_counter_resets_after_success(redis):
    await _set_code(redis)
    for _ in range(2):
        assert await verify_otp("u@example.com", "000000", "login") is False
    assert await verify_otp("u@example.com", "123456", "login") is True
    # 新验证码：计数已清零，可再错 4 次才作废
    await _set_code(redis)
    for _ in range(4):
        assert await verify_otp("u@example.com", "000000", "login") is False
    assert await verify_otp("u@example.com", "123456", "login") is True


async def test_check_otp_path_counts_too(redis):
    await _set_code(redis)
    for _ in range(4):
        assert await check_otp("u@example.com", "000000", "login") is False
    with pytest.raises(OTPAttemptsExceeded):
        await check_otp("u@example.com", "000000", "login")


async def test_no_code_no_counting(redis):
    # 无验证码时输错不计数（没有可爆破的目标），永远返回 False 不抛异常
    for _ in range(6):
        assert await verify_otp("u@example.com", "000000", "login") is False
    assert "otp_fail:login:u@example.com" not in redis.store


async def test_purpose_isolation(redis):
    await _set_code(redis, purpose="register")
    await _set_code(redis, purpose="login")
    for _ in range(4):
        assert await verify_otp("u@example.com", "000000", "register") is False
    # login 用途不受影响
    assert await verify_otp("u@example.com", "123456", "login") is True

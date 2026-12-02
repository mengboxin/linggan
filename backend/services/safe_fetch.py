"""服务端对外取图的统一安全入口（SSRF 防护）。

所有从上游/用户提供的 URL 下载内容的代码都必须走这里，禁止直接用
``httpx.get(url)``。

防护：
1. 只允许 https（http 明文、file://、data: 等一律拒绝），且只允许 443 端口。
2. 主机名解析后全部 IP 必须是公网地址（内网/回环/链路本地/保留段
   一律拒绝），从源头堵住对 169.254.169.254、localhost、内网服务的访问。
3. 重定向手动跟进（最多 3 跳），每一跳都重新做 1+2 校验，禁止重定向
   到内网地址。
4. 大小上限（默认 10MB）：先看 Content-Length，流式读取时累计计数，
   超限立即断开，避免大文件撑爆内存。
5. trust_env=False，不让环境变量里的代理配置改变出站流量。

残留风险：DNS 校验与实际建连之间存在短暂竞态窗口（DNS 重绑定）。
本模块在校验后立即建连，窗口极小；如需彻底消除，需要在传输层把
连接钉到已校验的 IP（自定义 httpx transport + SNI），后续按需升级。
"""

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import httpx

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3


class UnsafeURL(ValueError):
    """URL 不满足安全策略（协议/端口/IP 不合规）。"""


class FetchTooLarge(ValueError):
    """响应体超过大小上限。"""


async def _resolve_host(host: str) -> list[str]:
    """解析主机名，返回全部去重后的 IP 字符串。"""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            host, 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
        )
    except socket.gaierror as exc:
        raise UnsafeURL(f"无法解析主机名: {host}") from exc
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and sockaddr[0] not in ips:
            ips.append(sockaddr[0])
    if not ips:
        raise UnsafeURL(f"无法解析主机名: {host}")
    return ips


def _is_public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    # IPv4-mapped IPv6（如 ::ffff:10.0.0.1）按其内嵌的 IPv4 判断
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


async def _validate_url(url: str) -> str:
    """校验一个待请求的 URL，返回规范化后的 URL；不合规抛 UnsafeURL。"""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise UnsafeURL("只允许 https 协议的 URL")
    host = parsed.hostname
    if not host:
        raise UnsafeURL("URL 缺少主机名")
    port = parsed.port or 443
    if port != 443:
        raise UnsafeURL("只允许 443 端口")
    for ip in await _resolve_host(host):
        if not _is_public_ip(ip):
            raise UnsafeURL(f"主机 {host} 解析到非公网地址，拒绝访问")
    return url


async def fetch_url_bytes(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    transport: httpx.AsyncHTTPTransport | None = None,
) -> bytes:
    """安全地下载一个 URL 的响应体。

    ``transport`` 仅供测试注入（如 ``httpx.MockTransport``），生产调用
    不要传。
    """
    timeout = httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0)
    current = await _validate_url(url)
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, trust_env=False, transport=transport
    ) as client:
        for hop in range(max_redirects + 1):
            async with client.stream(
                "GET", current, headers={"User-Agent": "Linggan/1.0"}
            ) as resp:
                if 300 <= resp.status_code < 400:
                    location = resp.headers.get("location")
                    if not location:
                        raise RuntimeError(f"下载失败，状态码 {resp.status_code}")
                    if hop >= max_redirects:
                        raise UnsafeURL("重定向次数超过上限")
                    current = await _validate_url(urljoin(current, location))
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"下载失败，状态码 {resp.status_code}")
                content_length = resp.headers.get("content-length")
                if content_length:
                    try:
                        declared = int(content_length)
                    except ValueError as exc:
                        raise UnsafeURL("对方返回了异常的文件大小") from exc
                    if declared > max_bytes:
                        raise FetchTooLarge(
                            f"文件超过 {max_bytes // (1024 * 1024)}MB 上限"
                        )
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise FetchTooLarge(
                            f"文件超过 {max_bytes // (1024 * 1024)}MB 上限"
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
    raise RuntimeError("下载失败")

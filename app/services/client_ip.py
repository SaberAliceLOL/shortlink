"""真实客户端 IP 解析：从 X-Forwarded-For 里挑出客户端地址。

## 为什么需要它

服务在 Nginx 后面，`request.client.host` 永远是 Nginx 容器的内网 IP
（172.x.x.x）。要看"谁在访问"，只能从代理头里取。

## 为什么不是"取第一个"

`X-Forwarded-For` 是**客户端可伪造**的。格式是：

    X-Forwarded-For: <客户端可以随便写>, <Nginx 追加的真实 IP>

Nginx 的 `$proxy_add_x_forwarded_for` 是在**已有值后面追加** `$remote_addr`。
所以最左边那个 IP 完全不可信——攻击者可以发
`X-Forwarded-For: 1.2.3.4`，Nginx 追加后变成 `1.2.3.4, 真实IP`，
取第一个就拿到了伪造值。

## 正确做法：从右往左，跳过可信代理

从右往左扫，跳过所有**内网/私有地址**（那些是我们自己的代理链），
第一个非内网 IP 就是最靠近我们的、由我们自己的代理追加的可信值。
攻击者能伪造的只有更左边那些，而我们不看左边。

这是"信任边界"的标准处理：只信任我们自己的基础设施追加的跳数。

## 局限（必须知道）

如果攻击者直接连到服务（绕过 Nginx），或者攻击者本身就在内网，
这个方法会给出错误结果。所以生产上还要配合：
  - 只接受来自可信反代网段的连接（防火墙/安全组）
  - 或者用 PROXY protocol（TCP 层，无法伪造）

这里实现的是"在 Nginx 反代后面"这个前提下的正确解。
"""

from __future__ import annotations

import ipaddress
import logging

logger = logging.getLogger(__name__)

# 我们的代理链：内网段 + 回环。这些地址出现在 XFF 里只可能是中间代理追加的。
# 注意 172.16/12 覆盖 Docker 默认网段（172.17+）。
_PRIVATE_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),  # IPv6 唯一本地地址
    ipaddress.ip_network("fe80::/10"),  # IPv6 链路本地
]


def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """解析单个 IP。端口、空白、非法值都当无效。"""
    token = raw.strip()
    if not token:
        return None
    # Nginx 的 X-Real-IP 不带端口，但某些客户端会写 "1.2.3.4:5678"
    if token.startswith("[") and "]" in token:  # [::1]:8080
        token = token[1 : token.index("]")]
    elif token.count(":") == 1:  # IPv4:port
        token = token.split(":", 1)[0]
    try:
        return ipaddress.ip_address(token)
    except ValueError:
        return None


def _is_private(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip in net for net in _PRIVATE_NETS)


def client_ip_from_xff(xff: str | None, fallback: str | None = None) -> str:
    """从 XFF 取真实客户端 IP；取不到时返回 fallback（通常是直连地址）。

    从右往左找第一个非内网 IP——那是最后一个可信代理看到的客户端地址。
    全都解析失败时返回 fallback，绝不抛异常（这是热路径上的辅助信息，
    IP 解析失败不该让请求失败）。
    """
    if not xff:
        return fallback or "unknown"
    hops = [hop for hop in (_parse_ip(part) for part in xff.split(",")) if hop is not None]
    for ip in reversed(hops):
        if not _is_private(ip):
            return str(ip)
    # 全是内网/私网（比如内网直连）：返回最后一个，也就是最近的直连方
    if hops:
        return str(hops[-1])
    return fallback or "unknown"


def _selftest() -> None:
    """手工自检：`python -m app.services.client_ip`。"""
    cases = [
        # (XFF, 期望)
        ("203.0.113.7", "203.0.113.7"),
        # 客户端伪造 1.2.3.4，Nginx 追加真实 IP：从右扫跳过内网/不可信，取 203.0.113.9
        ("1.2.3.4, 203.0.113.9", "203.0.113.9"),
        # 多层代理：CDN → Nginx，最右是 Nginx 看到的 CDN 出口（公网）
        ("1.2.3.4, 198.51.100.2, 203.0.113.9", "203.0.113.9"),
        # 只有内网跳（内网直连）
        ("10.0.0.5, 172.17.0.1", "172.17.0.1"),
        # 带端口 / IPv6 / 空白
        ("203.0.113.5:4433", "203.0.113.5"),
        ("[2001:db8::1]:8080", "2001:db8::1"),
        ("", "unknown"),
        ("garbage, 203.0.113.8", "203.0.113.8"),
    ]
    for xff, expect in cases:
        got = client_ip_from_xff(xff)
        assert got == expect, f"{xff!r}: 期望 {expect}, 得到 {got}"
    # fallback
    assert client_ip_from_xff(None, "203.0.113.1") == "203.0.113.1"
    print(f"client_ip 自检通过：{len(cases)} 个用例")


if __name__ == "__main__":
    _selftest()

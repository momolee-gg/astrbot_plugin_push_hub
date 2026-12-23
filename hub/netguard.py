"""出网守卫（由 oil_price/modules/netguard.py 迁入）。

所有插件主动外联必须经此模块：先解析主机并校验全部解析结果均为公网地址，
再按校验后的 IP 直连、按原主机名做 SNI 与证书校验——同时阻断 SSRF 内网探测
与 DNS rebinding。主机白名单由调用方限定（如飞书 webhook 只认官方域）。
"""

from __future__ import annotations

import http.client
import ipaddress
import socket


class NetGuardError(RuntimeError):
    """出网守卫拒绝（解析失败 / 解析到非公网地址 / 无可用公网结果）。"""


class SNISafeConnection(http.client.HTTPSConnection):
    """按校验后的 IP 拨号、按原主机名做 SNI 与证书校验（防 DNS rebinding）。

    裸 HTTPSConnection(IP) 会把 IP 当 SNI/证书主机名，与 CDN 证书不匹配；
    connect() 覆写后 TCP 连 IP、TLS 校验原主机名。
    """

    def __init__(self, host: str, sni: str, **kw):
        super().__init__(host, **kw)
        self._sni = sni

    def connect(self):
        self.sock = self._create_connection((self.host, self.port), timeout=self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._sni)


def resolve_public_ip(host: str, port: int = 443) -> str:
    """解析主机并校验全部解析结果均为公网地址，返回首个公网 IP 用于直连。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise NetGuardError(f"{host} 解析失败: {e}") from e
    dial_ip = None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise NetGuardError(f"{host} 解析到非公网地址: {info[4][0]}")
        if dial_ip is None:
            dial_ip = info[4][0]
    if dial_ip is None:
        raise NetGuardError(f"{host} 无可用的公网解析结果")
    return dial_ip


def _request_headers(
    host: str, port: int, headers: dict[str, str] | None = None
) -> dict[str, str]:
    """合并请求头并保证 Host 为原始域名（非 443 端口带端口）。

    按校验后的 IP 直连时，http.client 默认会把 Host 生成为 IP；虚拟主机
    （飞书 webhook、图床 CDN 等）需要原始域名。调用方显式传入的 Host
    （大小写不敏感）优先，保留覆盖能力。
    """
    merged = dict(headers or {})
    if not any(str(key).lower() == "host" for key in merged):
        port_num = int(port or 443)
        merged["Host"] = host if port_num == 443 else f"{host}:{port_num}"
    return merged


def guarded_request(
    host: str,
    method: str,
    path: str,
    *,
    port: int = 443,
    timeout: float,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    resp_headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """经守卫发起一次 HTTPS 请求，返回 (HTTP 状态码, 响应体 bytes)。

    先解析校验（拒绝内网 / 非公网解析），再按校验后的 IP 直连（SNI/证书仍校验
    原主机名，阻断 DNS rebinding）；Host 头默认补回原始域名（调用方显式传入
    时以其为准）；网络层异常原样抛出，由调用方包装。
    resp_headers 不为空时把响应头（小写键名）填入该字典，供调用方处理重定向。
    """
    dial_ip = resolve_public_ip(host, port)
    conn = SNISafeConnection(dial_ip, sni=host, port=port, timeout=timeout)
    try:
        conn.request(
            method,
            path,
            body=body,
            headers=_request_headers(host, port, headers),
        )
        resp = conn.getresponse()
        raw = resp.read()
        if resp_headers is not None:
            resp_headers.update({k.lower(): v for k, v in resp.getheaders()})
        return resp.status, raw
    finally:
        conn.close()

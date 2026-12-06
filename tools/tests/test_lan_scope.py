"""LAN 监听范围与可信网段测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lan_api import LanAPI, interface_ipv4, resolve_host

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def main() -> int:
    for host in ("0.0.0.0", "::", ""):
        try:
            resolve_host(host, "wlan0")
            check(f"拒绝通配地址 {host!r}", False)
        except ValueError:
            check(f"拒绝通配地址 {host!r}", True)

    try:
        resolve_host("10.0.0.1", "wlan0")
        check("拒绝非本网卡地址", False)
    except ValueError:
        check("拒绝非本网卡地址", True)

    check("auto 使用指定网卡", resolve_host("auto", "wlan0") == interface_ipv4("wlan0"))

    class DummyService:
        pass

    api = LanAPI.__new__(LanAPI)
    api.allowed_networks = [__import__("ipaddress").ip_network("192.168.1.0/24")]
    check("loopback 允许", api.client_allowed("127.0.0.1"))
    check("可信网段允许", api.client_allowed("192.168.1.50"))
    check("其他网段拒绝", not api.client_allowed("192.168.2.50"))

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

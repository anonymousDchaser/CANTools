# tools/verify_diag_live.py
"""诊断页实车只读验证：在真实 CAN 通道上做最小化、非破坏性的 UDS 读取。

只发送以下请求（都可逆、不写任何数据、不复位、不解锁）：
    22 F1 90   读取 VIN
    10 03      进入扩展会话
    22 F1 90   再读 VIN
绝不发送 11(复位) / 27(安全访问) / 2E(写) / 31(例程) / 14(清故障码)。

用法::

    python tools/verify_diag_live.py                          # 默认 PEAK / USBBUS1 / 500k
    python tools/verify_diag_live.py --iface virtual          # 无硬件时自检链路
    python tools/verify_diag_live.py --req 0x700 --resp 0x708  # 指定其它 ECU

退出码：0 = 至少收到一个正响应；1 = 连接失败或无任何应答。
注意：PEAK 同一物理通道在同一时刻只能被一个进程初始化。若提示
「A PCAN Channel has not been initialized yet」，通常是 TSMaster 等工具
仍占用该通道——先关闭它（或在其中释放通道）再运行本脚本。
"""
import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.can_connection import CanConnectionManager          # noqa: E402
from core.uds_diag import (                                    # noqa: E402
    KIND_NORMAL, DiagParams, DiagSession, DiagStep,
)


def _hex_int(text: str) -> int:
    return int(str(text).replace("0x", "").replace("0X", ""), 16)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="诊断页只读实车验证")
    ap.add_argument("--iface", default="peak",
                    help="peak / vector / tosun / virtual（默认 peak）")
    ap.add_argument("--channel", default="PCAN_USBBUS1")
    ap.add_argument("--bitrate", default="500000")
    ap.add_argument("--req", default="0x7E0", help="物理请求 ID")
    ap.add_argument("--resp", default="0x7E8", help="物理应答 ID")
    ap.add_argument("--func", default="0x7DF", help="功能请求 ID")
    ap.add_argument("--timeout", default="1000", help="P2 超时 ms")
    a = ap.parse_args(argv)

    req = _hex_int(a.req)
    resp = _hex_int(a.resp)
    func = _hex_int(a.func)

    mgr = CanConnectionManager()
    bus, err = mgr.connect(a.iface, a.channel, int(a.bitrate))
    if bus is None:
        print(f"[失败] 连接 {a.iface}/{a.channel}: {err}")
        return 1
    print(f"[连接] {a.iface} / {a.channel} @ {a.bitrate}  OK")

    # 先静听 1 秒，确认物理链路是否真有帧在跑（只收不发）
    seen = {}

    def _spy(msg):
        seen[msg.arbitration_id] = seen.get(msg.arbitration_id, 0) + 1

    mgr.add_listener(_spy)
    time.sleep(1.0)
    mgr.remove_listener(_spy)
    print(f"[监听] 1 秒内收到 {len(seen)} 种仲裁 ID"
          f"（前几个: {', '.join('0x%03X' % k for k in list(seen)[:6])}）")

    params = DiagParams(phys_req_id=req, phys_resp_id=resp, func_req_id=func,
                        p2_ms=int(a.timeout))
    ok_count = 0
    with DiagSession(mgr, params) as sess:
        for name, sid, payload in [
            ("读取 VIN (22 F1 90)", 0x22, "F190"),
            ("进入扩展会话 (10 03)", 0x10, "03"),
            ("再读 VIN (22 F1 90)", 0x22, "F190"),
        ]:
            step = DiagStep(kind=KIND_NORMAL, func_id=name, name=name,
                            sid=sid, payload=payload)
            r = sess.execute(step)
            print(f"\n[{name}] {'通过' if r.ok else '失败'}  耗时 {r.elapsed_ms:.0f} ms")
            print(f"  发: {r.req_hex}")
            print(f"  收: {r.resp_hex or '<无应答>'}")
            if r.note:
                print(f"  说明: {r.note}")
            if r.ok:
                ok_count += 1
            if r.resp_hex.startswith("62 F1 90"):
                try:
                    vin = bytes.fromhex(r.resp_hex.replace(" ", ""))[3:]
                    print(f"  VIN: {vin.decode('ascii', 'replace')}")
                except ValueError:
                    pass

    mgr.disconnect()
    print()
    if ok_count == 0:
        print("[结论] 无任何正响应：检查通道/波特率，或确认诊断 ID（--req/--resp）是否匹配该 ECU。")
        return 1
    print(f"[结论] 收到 {ok_count} 个正响应，诊断链路可用。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

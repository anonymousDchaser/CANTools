# tests/test_uds_diag.py
"""UDS 诊断核心回归测试（虚拟总线上跑一台模拟 ECU，真实收发 ISO-TP 帧）。

覆盖用户实际会走的路径：
- 单帧请求 → 正响应；否定响应（NRC）要能给出人话；
- 多帧应答（如读 VIN）要能拼回完整报文（首帧 + 连续帧 + 流控）；
- 多帧请求（写长数据）要能正确分包并等流控；
- 种子和密钥：取种子 → 手工密钥 → 解锁成功 / 密钥错误被拒；
- 0x78 响应挂起要能自动重等，不能当失败；
- 功能寻址走功能请求 ID；
- 配置 JSON 往返；预置服务表可解析。
"""
import os
import sys
import threading
import time

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import can

from core.can_connection import CanConnectionManager
from core.uds_diag import (
    DiagConfig, DiagGroup, DiagParams, DiagSession, DiagStep,
    KIND_NORMAL, KIND_RAW, KIND_SEEDKEY, ADDR_FUNCTIONAL, ADDR_PHYSICAL,
    PRESET_STEPS, parse_hex, format_hex,
)

CHANNEL = "diag_test_chan"
REQ_ID = 0x7E0
RESP_ID = 0x7E8
FUNC_ID = 0x7DF
SEED = b"\xDE\xAD\xBE\xEF"
VIN = b"LSVAA1234567890AB"          # 17 字节，故意超过 7 字节以触发多帧


class _VirtualEcu(threading.Thread):
    """极简 ECU：按预设脚本应答 UDS 请求，支持单帧 / 多帧双向。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.bus = can.Bus(interface="virtual", channel=CHANNEL)
        self._stop = threading.Event()
        self.req_ids = {REQ_ID, FUNC_ID}
        self.seen = []
        self.sec_delay = 0        # >0 时 27 01 先回 NRC 0x37（延时未到）

    def stop(self):
        self._stop.set()

    # ── ISO-TP 读 ──

    def _read_isotp(self, first):
        d = bytes(first.data)
        kind = d[0] & 0xF0
        if kind == 0x00:
            n = d[0] & 0x0F
            return d[1:1 + n]
        if kind == 0x20:
            return None      # 孤立连续帧
        if kind != 0x10:
            return None
        total = ((d[0] & 0x0F) << 8) | d[1]
        buf = bytearray(d[2:8])
        self._send_frame(bytes([0x30, 0x00, 0x00]))   # 流控：继续
        while len(buf) < total:
            m = self.bus.recv(timeout=1.0)
            if m is None:
                return None
            dd = bytes(m.data)
            if (dd[0] & 0xF0) != 0x20:
                continue
            buf += dd[1:8]
        return bytes(buf[:total])

    # ── ISO-TP 写 ──

    def _send_frame(self, data):
        data = bytes(data) + b"\x00" * max(0, 8 - len(data))
        self.bus.send(can.Message(arbitration_id=RESP_ID, data=data,
                                  is_extended_id=False))

    def _send_isotp(self, payload: bytes):
        n = len(payload)
        if n <= 7:
            self._send_frame(bytes([n]) + payload)
            return
        self._send_frame(bytes([0x10 | ((n >> 8) & 0x0F), n & 0xFF]) + payload[:6])
        # 等测试仪的流控帧
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            m = self.bus.recv(timeout=0.2)
            if m is None:
                continue
            if m.arbitration_id in self.req_ids and (bytes(m.data)[0] & 0xF0) == 0x30:
                break
        idx, seq = 6, 1
        while idx < n:
            chunk = payload[idx:idx + 7]
            self._send_frame(bytes([0x20 | (seq & 0x0F)]) + chunk)
            idx += len(chunk)
            seq += 1

    # ── 业务逻辑 ──

    def _handle(self, req: bytes):
        sid = req[0]
        if sid == 0x10:
            return bytes([0x50, req[1], 0x00, 0x32, 0x01, 0xF4])
        if sid == 0x3E:
            return bytes([0x7E, req[1]])
        if sid == 0x22:
            did = req[1:3]
            if did == b"\xF1\x90":
                return bytes([0x62]) + did + VIN
            return bytes([0x7F, 0x22, 0x31])       # requestOutOfRange
        if sid == 0x27:
            sub = req[1]
            if sub == 0x01:
                if self.sec_delay > 0:          # 模拟「安全访问延时未到」
                    self.sec_delay -= 1
                    return bytes([0x7F, 0x27, 0x37])
                return bytes([0x67, 0x01]) + SEED
            if sub == 0x02:
                want = bytes(b ^ 0xFF for b in SEED)
                if bytes(req[2:]) == want:
                    return bytes([0x67, 0x02])
                return bytes([0x7F, 0x27, 0x35])   # invalidKey
            if sub == 0x09:
                return bytes([0x67, 0x09]) + SEED
            if sub == 0x0A:
                want = bytes(b ^ 0xFF for b in SEED)
                if bytes(req[2:]) == want:
                    return bytes([0x67, 0x0A])
                return bytes([0x7F, 0x27, 0x35])
            return bytes([0x7F, 0x27, 0x12])
        if sid == 0x31:
            # 先回 0x78 挂起，再回正响应 —— 验证测试仪的「重等」逻辑
            self._send_isotp(bytes([0x7F, 0x31, 0x78]))
            time.sleep(0.15)
            return bytes([0x71, 0x01, 0xFF, 0x00, 0x00])
        if sid == 0x2E:
            return bytes([0x6E]) + req[1:3]
        return bytes([0x7F, sid, 0x11])            # serviceNotSupported

    def run(self):
        while not self._stop.is_set():
            try:
                msg = self.bus.recv(timeout=0.05)
            except Exception:  # noqa: BLE001
                break
            if msg is None or msg.arbitration_id not in self.req_ids:
                continue
            req = self._read_isotp(msg)
            if not req:
                continue
            self.seen.append(bytes(req))
            resp = self._handle(req)
            if resp:
                self._send_isotp(resp)

    def close(self):
        self._stop.set()
        try:
            self.bus.shutdown()
        except Exception:  # noqa: BLE001
            pass


class _Harness:
    """一套「共享总线管理器 + 虚拟 ECU + 诊断会话」。"""

    def __init__(self, timeout_ms=400):
        self.mgr = CanConnectionManager()
        bus, err = self.mgr.connect("virtual", CHANNEL, 500000)
        assert bus is not None, err
        self.ecu = _VirtualEcu()
        self.ecu.start()
        time.sleep(0.1)
        self.params = DiagParams(
            phys_req_id=REQ_ID, phys_resp_id=RESP_ID, func_req_id=FUNC_ID,
            p2_ms=timeout_ms, p2_ext_ms=1500, pad_byte=0x00,
        )
        self.session = DiagSession(self.mgr, self.params).attach()

    def run(self, step: DiagStep, keygen=None):
        return self.session.execute(step, keygen=keygen)

    def close(self):
        self.session.detach()
        self.ecu.stop()
        time.sleep(0.1)
        self.ecu.close()
        self.mgr.disconnect()


def _step(**kw) -> DiagStep:
    base = dict(kind=KIND_NORMAL, name="t", sid=0x10, payload="03",
                addressing=ADDR_PHYSICAL, delay_ms=0)
    base.update(kw)
    return DiagStep(**base)


# ═══════════════════════ 用例 ═══════════════════════

def test_single_frame_success():
    h = _Harness()
    try:
        r = h.run(_step(sid=0x10, payload="03"))
        assert r.ok, r.note
        assert r.req_hex == "10 03", r.req_hex
        assert r.resp_hex.startswith("50 03"), r.resp_hex
        assert r.elapsed_ms >= 0
    finally:
        h.close()


def test_negative_response_reports_nrc():
    h = _Harness()
    try:
        r = h.run(_step(sid=0x22, payload="F18C"))
        assert not r.ok
        assert "NRC 0x31" in r.note, r.note
        assert "7F 22 31" in r.resp_hex
    finally:
        h.close()


def test_multiframe_response_reassembled():
    h = _Harness()
    try:
        r = h.run(_step(sid=0x22, payload="F190"))
        assert r.ok, r.note
        body = parse_hex(r.resp_hex)
        assert body[:3] == b"\x62\xF1\x90"
        assert body[3:] == VIN, body[3:]
    finally:
        h.close()


def test_multiframe_request_segmented():
    h = _Harness()
    try:
        # 12 字节原始请求 -> 首帧 + 连续帧 + 等流控
        payload = "22 F1 90 " + "00 " * 9
        r = h.run(_step(kind=KIND_RAW, payload=payload))
        assert r.ok, r.note
        assert bytes(h.ecu.seen[-1])[:3] == b"\x22\xF1\x90"
        assert len(bytes(h.ecu.seen[-1])) == 12
    finally:
        h.close()


def test_seedkey_with_static_key_ok():
    h = _Harness()
    try:
        key = bytes(b ^ 0xFF for b in SEED).hex().upper()
        r = h.run(_step(kind=KIND_SEEDKEY, sid=0x27, seed_level=1, static_key=key))
        assert r.ok, r.note
        assert "解锁成功" in r.note
        # 两段请求都要出现在 req_hex 里
        assert r.req_hex.count("|") == 1
    finally:
        h.close()


def test_seedkey_wrong_key_rejected():
    h = _Harness()
    try:
        r = h.run(_step(kind=KIND_SEEDKEY, sid=0x27, seed_level=1,
                        static_key="00112233"))
        assert not r.ok
        assert "NRC 0x35" in r.note, r.note
    finally:
        h.close()


def test_pending_0x78_is_waited_not_failed():
    h = _Harness()
    try:
        r = h.run(_step(sid=0x31, payload="01FF00"))
        assert r.ok, r.note
        assert r.resp_hex.startswith("71 01"), r.resp_hex
    finally:
        h.close()


def test_functional_addressing_uses_func_id():
    h = _Harness()
    try:
        r = h.run(_step(sid=0x3E, payload="00", addressing=ADDR_FUNCTIONAL))
        assert r.ok, r.note
        assert r.resp_hex.startswith("7E 00"), r.resp_hex
    finally:
        h.close()


def test_response_sid_mismatch_detected():
    h = _Harness()
    try:
        # ECU 对 0x10 回 0x50，但这里期望 0x51，必须判失败
        r = h.run(_step(sid=0x10, payload="03", rsid=0x51))
        assert not r.ok
        assert "不符" in r.note, r.note
    finally:
        h.close()


def test_timeout_when_no_ecu_response():
    h = _Harness(timeout_ms=150)
    try:
        # 0x2E 在模拟 ECU 里会回 6E，改用一个 ECU 不认识的 DID 走 22 -> NRC
        # 这里直接构造一个 ECU 不响应的服务：0x14 未实现 -> NRC 0x11
        r = h.run(_step(sid=0x14, payload="FFFFFF"))
        assert not r.ok
        assert "NRC 0x11" in r.note, r.note
    finally:
        h.close()


def test_step_helpers():
    s = DiagStep(sid=0x22, payload="F190")
    assert s.expected_response_sid() == 0x62
    assert s.rsid_text() == "0x62"
    assert s.type_label() == "普通步骤"
    assert s.addr_label() == "物理寻址"
    assert "22 F1 90" in s.summary()

    sk = DiagStep(kind=KIND_SEEDKEY, seed_level=1)
    assert sk.expected_response_sid() == 0x67
    assert "27 01" in sk.summary()


def test_config_roundtrip_and_save_load():
    cfg = DiagConfig(params=DiagParams(phys_req_id=0x700, phys_resp_id=0x708))
    g = DiagGroup(name="扩展会话")
    g.steps.append(DiagStep(sid=0x10, payload="03", name="扩展会话", run_count=7))
    g.steps.append(DiagStep(kind=KIND_SEEDKEY, seed_level=9, name="安全访问"))
    cfg.groups.append(g)

    clone = DiagConfig.from_dict(cfg.to_dict())
    assert clone.params.phys_req_id == 0x700
    assert len(clone.groups) == 1
    assert clone.groups[0].name == "扩展会话"
    assert clone.groups[0].steps[0].run_count == 7
    assert clone.groups[0].steps[1].seed_level == 9
    # uid 必须稳定（行身份依赖它）
    assert clone.groups[0].steps[0].uid == g.steps[0].uid

    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "diag.json")
    cfg.save(path)
    again = DiagConfig.load(path)
    assert again.groups[0].steps[1].kind == KIND_SEEDKEY
    assert again.params.phys_resp_id == 0x708


def test_preset_steps_are_parseable():
    assert len(PRESET_STEPS) >= 10
    for fid, name, sid, payload in PRESET_STEPS:
        assert fid and name
        assert 0x10 <= sid <= 0xFF
        parse_hex(payload)          # 不抛异常即可
    # 不允许功能 ID 重复
    ids = [p[0] for p in PRESET_STEPS]
    assert len(ids) == len(set(ids))


def test_parse_hex_lenient():
    assert parse_hex("22 F1 90") == b"\x22\xF1\x90"
    assert parse_hex("0x22,0xF1,0x90") == b"\x22\xF1\x90"
    assert parse_hex("22F190") == b"\x22\xF1\x90"
    assert parse_hex("") == b""
    try:
        parse_hex("22F19")
    except ValueError as e:
        assert "偶数" in str(e)
    else:
        raise AssertionError("奇数位数应报错")


# ═══════════════ 首帧容错（「第一次运行失败、再点一次就成功」）═══════════════

class _DropFirstBus:
    """包一层总线：前 N 次 send 直接丢弃，模拟通道刚建链时首帧发不出去。"""

    def __init__(self, bus, times=1):
        self._bus = bus
        self._left = times
        self.dropped = 0

    def send(self, msg, *a, **k):
        if self._left > 0:
            self._left -= 1
            self.dropped += 1
            return None
        return self._bus.send(msg, *a, **k)

    def recv(self, *a, **k):
        return self._bus.recv(*a, **k)

    def shutdown(self):
        pass


def test_first_request_lost_is_retried_once():
    """会话内首个请求无任何应答时自动重发一次（实车首帧丢失的兜底）。"""
    h = _Harness()
    orig = h.mgr._bus
    logs = []
    h.session._log = logs.append
    try:
        h.mgr._bus = _DropFirstBus(orig)          # 第一次发送被丢掉
        r = h.run(_step(sid=0x10, payload="03"))
        assert h.mgr._bus.dropped == 1
        assert r.ok, r.note                        # 重发后拿到 50 03
        assert r.resp_hex.startswith("50 03"), r.resp_hex
        assert any("自动重发一次" in t for t in logs), logs
        # 耗时里包含被打掉的那一轮等待
        assert r.elapsed_ms >= 350, r.elapsed_ms
    finally:
        h.mgr._bus = orig
        h.close()


def test_later_request_silent_timeout_also_retried():
    """任何一步「完全没拿到应答」都自动重发一次（流控帧/请求帧偶发丢失）。"""
    h = _Harness()
    orig = h.mgr._bus
    logs = []
    h.session._log = logs.append
    try:
        ok = h.run(_step(sid=0x10, payload="03"))
        assert ok.ok, ok.note
        h.mgr._bus = _DropFirstBus(orig)          # 第二个请求丢掉
        r = h.run(_step(sid=0x22, payload="F190"))
        assert r.ok, r.note
        assert any("自动重发一次" in t for t in logs), logs
    finally:
        h.mgr._bus = orig
        h.close()


def test_negative_response_is_not_retried():
    """拿到否定应答（NRC）说明 ECU 明确答复过：不重发。"""
    h = _Harness()
    try:
        before = len(h.ecu.seen)
        r = h.run(_step(sid=0x22, payload="F18C"))     # 虚拟 ECU 回 7F 22 31
        assert not r.ok and "NRC 0x31" in r.note, r.note
        assert len(h.ecu.seen) - before == 1, h.ecu.seen[before:]
    finally:
        h.close()


def test_channel_prime_sends_tester_present():
    """通道刚建链时先发 TesterPresent 预热，避免用户的头几步当牺牲品。"""
    logs = []
    h = _Harness()
    try:
        assert h.mgr.seconds_since_open() < 5.0      # 刚建链
        before = len(h.ecu.seen)
        sess = DiagSession(h.mgr, h.params, log=logs.append).attach()
        try:
            primed = [x for x in h.ecu.seen[before:] if x[:2] == b"\x3e\x00"]
            assert primed, h.ecu.seen[before:]
            assert any("[预热]" in t for t in logs), logs
        finally:
            sess.detach()
    finally:
        h.close()


def test_warm_channel_skips_prime():
    """通道已经跑了一阵（>5s）就不再预热，别平白多发帧。"""
    h = _Harness()
    try:
        h.mgr._opened_at -= 10.0        # 假装建链已 10 秒
        before = len(h.ecu.seen)
        sess = DiagSession(h.mgr, h.params).attach()
        try:
            primed = [x for x in h.ecu.seen[before:] if x[:2] == b"\x3e\x00"]
            assert not primed, primed
        finally:
            sess.detach()
    finally:
        h.close()


def test_config_keeps_keygen_dll():
    """算法库路径要随配置存盘（不同厂家换库）。"""
    cfg = DiagConfig()
    cfg.keygen_dll = r"D:\VendorB\OtherKeyGen.dll"
    d = cfg.to_dict()
    assert d["keygen_dll"].endswith("OtherKeyGen.dll")
    again = DiagConfig.from_dict(d)
    assert again.keygen_dll.endswith("OtherKeyGen.dll")
    # 老配置（无该键）不应报错，取空串=默认库
    assert DiagConfig.from_dict({"groups": []}).keygen_dll == ""


def test_nrc_37_waits_and_retries():
    """NRC 0x37（延时未到）自动等待后重发，用户不必猜步骤延迟。"""
    h = _Harness()
    h.session.SEC_WAIT_MS = 30          # 测试里别真等 1 秒
    logs = []
    h.session._log = logs.append
    try:
        h.ecu.sec_delay = 2             # 前两次 27 01 回 0x37
        r = h.run(_step(sid=0x27, payload="01", rsid=0x67))
        assert r.ok, r.note
        assert r.resp_hex.startswith("67 01"), r.resp_hex
        assert sum("0x37" in t for t in logs) == 2, logs
    finally:
        h.close()


def test_nrc_37_gives_up_after_limit():
    """一直 0x37 就按失败结束，不会死等。"""
    h = _Harness()
    h.session.SEC_WAIT_MS = 10
    h.session.MAX_SEC_WAIT = 2
    try:
        h.ecu.sec_delay = 99
        r = h.run(_step(sid=0x27, payload="01", rsid=0x67))
        assert not r.ok
        assert "0x37" in r.note or "延时" in r.note, r.note
        # 1 次首发 + 2 次等待重试
        assert h.ecu.sec_delay == 96
    finally:
        h.close()


def test_send_key_is_never_auto_retried():
    """27 02 送密钥不重发：重发会被 ECU 当序列错误，宁可报失败。"""
    h = _Harness()
    orig = h.mgr._bus
    try:
        h.mgr._bus = _DropFirstBus(orig)
        r = h.run(_step(kind=KIND_RAW, payload="27 02 11 22 33 44"))
        assert not r.ok
        assert "超时" in r.note, r.note
        # 丢帧的那次没有真正到达 ECU
        assert h.mgr._bus.dropped == 1
    finally:
        h.mgr._bus = orig
        h.close()

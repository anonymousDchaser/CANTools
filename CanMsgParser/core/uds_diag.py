# core/uds_diag.py
"""UDS 诊断核心：配置模型 + ISO-TP 收发 + 单步执行引擎。

本模块不依赖 Qt，可脱离界面直接测试（见 tests/test_uds_diag.py 用虚拟总线
模拟一台 ECU 做端到端验证）。

分层
----
1. **配置模型**：``DiagParams``（诊断参数）/ ``DiagStep``（单个诊断步骤）/
   ``DiagGroup``（UDS 测试流程分组）/ ``DiagConfig``（整页配置，可 JSON 存取）。
2. **传输层**：``DiagSession`` 负责把 UDS 报文按 ISO 15765-2（ISO-TP）装成
   单帧 / 多帧发出，并把应答拼回完整 UDS 报文（含流控帧处理与 0x78 挂起重等）。
3. **执行层**：``DiagSession.execute`` 按步骤类型（普通 / 种子和密钥 / 原始）
   组装请求、判定应答、生成人类可读结论。

约定
----
- 帧长按 **经典 CAN 8 字节** 组帧（UDS 的绝大多数场景）；实际总线若是 CAN FD
  也走 8 字节 padded 帧，ECU 普遍兼容。
- 地址：``physical`` 用「物理请求 ID / 物理应答 ID」，``functional`` 用
  「功能请求 ID + 物理应答 ID」（功能寻址的应答仍回到物理应答 ID）。
- 应答期望 SID 默认按 ``请求 SID + 0x40`` 推导，可被步骤上的「应答服务」覆盖。
"""
import json
import os
import queue
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import List, Optional

import can

# ── 步骤类型 ──
KIND_EXISTING = "existing"   # 选择已有配置
KIND_SEEDKEY = "seedkey"     # 种子和密钥（安全访问）
KIND_NORMAL = "normal"       # 普通步骤
KIND_RAW = "raw"             # 原始报文

KIND_LABELS = {
    KIND_EXISTING: "选择已有配置",
    KIND_SEEDKEY: "种子和密钥",
    KIND_NORMAL: "普通步骤",
    KIND_RAW: "原始报文",
}

# ── 寻址方式 ──
ADDR_PHYSICAL = "physical"
ADDR_FUNCTIONAL = "functional"
ADDR_LABELS = {ADDR_PHYSICAL: "物理寻址", ADDR_FUNCTIONAL: "功能寻址"}

# ── UDS 否定应答码（NRC）常用表 ──
NRC_TEXT = {
    0x10: "通用拒绝 generalReject",
    0x11: "服务不支持 serviceNotSupported",
    0x12: "子功能不支持 subFunctionNotSupported",
    0x13: "长度或格式错误 incorrectMessageLengthOrInvalidFormat",
    0x21: "忙·请重试 busyRepeatRequest",
    0x22: "条件不满足 conditionsNotCorrect",
    0x24: "请求顺序错误 requestSequenceError",
    0x25: "无响应 NoResponseFromSubnetComponent",
    0x26: "故障阻止执行 failurePreventsExecutionOfRequestedAction",
    0x31: "请求超出范围 requestOutOfRange",
    0x33: "安全访问被拒 securityAccessDenied",
    0x34: "认证被拒 authenticationRequired",
    0x35: "密钥无效 invalidKey",
    0x36: "尝试次数超限 exceedNumberOfAttempts",
    0x37: "延时未到 requiredTimeDelayNotExpired",
    0x71: "传输数据暂停 transferDataSuspended",
    0x72: "编程失败 generalProgrammingFailure",
    0x73: "块序号错误 wrongBlockSequenceCounter",
    0x78: "响应挂起 requestCorrectlyReceivedResponsePending",
    0x7E: "当前会话不支持该子功能 subFunctionNotSupportedInActiveSession",
    0x7F: "当前会话不支持该服务 serviceNotSupportedInActiveSession",
}

# ── 「选择已有配置」可选的预置服务（业内常用 UDS 服务） ──
PRESET_STEPS = [
    ("UDS_10_01", "诊断会话控制 · 默认会话", 0x10, "01"),
    ("UDS_10_02", "诊断会话控制 · 编程会话", 0x10, "02"),
    ("UDS_10_03", "诊断会话控制 · 扩展会话", 0x10, "03"),
    ("UDS_11_01", "ECU 复位 · 硬复位", 0x11, "01"),
    ("UDS_11_03", "ECU 复位 · 软复位", 0x11, "03"),
    ("UDS_22_F190", "读取数据 · VIN 码", 0x22, "F190"),
    ("UDS_22_F18C", "读取数据 · ECU 序列号", 0x22, "F18C"),
    ("UDS_22_F195", "读取数据 · 软件版本", 0x22, "F195"),
    ("UDS_19_02FF", "读取 DTC · 状态掩码 FF", 0x19, "02FF"),
    ("UDS_14_FFFFFF", "清除 DTC · 全组", 0x14, "FFFFFF"),
    ("UDS_3E_00", "TesterPresent · 保持会话", 0x3E, "00"),
    ("UDS_27_01", "安全访问 · 请求种子 L1", 0x27, "01"),
    ("UDS_28_03_01", "通信控制 · 关闭收发", 0x28, "0301"),
    ("UDS_28_00_01", "通信控制 · 恢复收发", 0x28, "0001"),
    ("UDS_85_02", "DTC 设置控制 · 关闭", 0x85, "02"),
    ("UDS_85_01", "DTC 设置控制 · 打开", 0x85, "01"),
    ("UDS_31_01FF00", "例程控制 · 启动 FF00", 0x31, "01FF00"),
    ("UDS_31_03FF00", "例程控制 · 查询结果 FF00", 0x31, "03FF00"),
]

# 「选择已有配置」下拉里的内置条目（func_id -> (名称, sid, payload)）
PRESET_BY_ID = {p[0]: {"name": p[1], "sid": p[2], "payload": p[3]} for p in PRESET_STEPS}


# ═══════════════════════ 十六进制工具 ═══════════════════════

def parse_hex(text) -> bytes:
    """宽松解析十六进制字符串：容忍空格/逗号/0x 前缀。空串返回 b""。"""
    if isinstance(text, (bytes, bytearray)):
        return bytes(text)
    s = str(text or "")
    for ch in ("0x", "0X", ",", "\t", "\n", "\r"):
        s = s.replace(ch, " ")
    s = "".join(s.split())
    if not s:
        return b""
    if len(s) % 2:
        raise ValueError(f"十六进制位数必须为偶数：{text!r}")
    try:
        return bytes.fromhex(s)
    except ValueError as e:
        raise ValueError(f"非法十六进制：{text!r}") from e


def format_hex(data) -> str:
    return " ".join(f"{b:02X}" for b in bytes(data))


def nrc_text(code: int) -> str:
    name = NRC_TEXT.get(code)
    return f"NRC 0x{code:02X} {name}" if name else f"NRC 0x{code:02X}"


# ═══════════════════════ 配置模型 ═══════════════════════

def _new_uid() -> str:
    return uuid.uuid4().hex[:10]


@dataclass
class DiagParams:
    """诊断参数（全局一份，所有步骤共用寻址 ID）。"""
    phys_req_id: int = 0x7E0
    phys_resp_id: int = 0x7E8
    func_req_id: int = 0x7DF
    p2_ms: int = 1000          # 收到首个应答的最长等待
    p2_ext_ms: int = 5000      # 收到 0x78 后的等待
    pad_byte: int = 0x00
    stmin_ms: int = 0          # 发多帧时两台帧之间的间隔
    ext_id: bool = False       # 是否 29 位扩展 ID

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict):
        out = cls()
        for k, v in (d or {}).items():
            if hasattr(out, k) and v is not None:
                try:
                    cur = getattr(out, k)
                    setattr(out, k, bool(v) if isinstance(cur, bool) else int(v))
                except (TypeError, ValueError):
                    pass
        return out


@dataclass
class DiagStep:
    """一个诊断步骤。

    ``sid`` / ``rsid`` 列在界面上是「请求服务(0x) / 应答服务(0x)」；``rsid < 0``
    表示自动按 ``sid + 0x40`` 推导。``payload`` 是 SID 之后的附加数据（如 DID）。
    """
    uid: str = ""
    enabled: bool = True
    kind: str = KIND_NORMAL
    func_id: str = ""
    name: str = ""
    addressing: str = ADDR_PHYSICAL
    sid: int = 0x22
    rsid: int = -1
    payload: str = ""
    delay_ms: int = 100
    attr: str = ""
    remark: str = ""
    # 种子和密钥专用
    seed_level: int = 1
    static_key: str = ""
    # 运行统计（实际运行次数）
    run_count: int = 0

    def __post_init__(self):
        if not self.uid:
            self.uid = _new_uid()

    # ── 校验 / 展示 ──

    def expected_response_sid(self) -> Optional[int]:
        """期望的应答 SID；返回 None 表示不做严格判定。"""
        if self.kind == KIND_SEEDKEY:
            return 0x67
        if self.rsid >= 0:
            return self.rsid
        if self.kind == KIND_RAW:
            return None
        return (self.sid + 0x40) & 0xFF

    def type_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    def addr_label(self) -> str:
        return ADDR_LABELS.get(self.addressing, self.addressing)

    def sid_text(self) -> str:
        return f"0x{self.sid:02X}"

    def rsid_text(self) -> str:
        r = self.expected_response_sid()
        return "自动" if r is None else f"0x{r:02X}"

    def payload_text(self) -> str:
        """附加数据列的展示文本：十六进制加空格，空值给占位符。"""
        if not self.payload:
            return "—"
        try:
            return format_hex(parse_hex(self.payload))
        except ValueError:
            return self.payload

    def summary(self) -> str:
        """一句话描述请求内容，用于日志/提示。"""
        if self.kind == KIND_SEEDKEY:
            return f"27 {self.seed_level:02X} -> 27 {self.seed_level + 1:02X} + key"
        try:
            body = format_hex(bytes([self.sid]) + parse_hex(self.payload))
        except ValueError:
            body = f"{self.sid:02X} ?"
        return body or f"{self.sid:02X}"

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict):
        out = cls()
        for k, v in (d or {}).items():
            if not hasattr(out, k) or v is None:
                continue
            cur = getattr(out, k)
            try:
                if isinstance(cur, bool):
                    setattr(out, k, bool(v))
                elif isinstance(cur, int):
                    setattr(out, k, int(v))
                else:
                    setattr(out, k, "" if v is None else str(v))
            except (TypeError, ValueError):
                pass
        if out.kind not in KIND_LABELS:
            out.kind = KIND_NORMAL
        if out.addressing not in ADDR_LABELS:
            out.addressing = ADDR_PHYSICAL
        if not out.uid:
            out.uid = _new_uid()
        return out


@dataclass
class DiagGroup:
    """UDS 测试流程分组：一组按顺序执行的步骤。"""
    uid: str = ""
    name: str = "默认流程"
    steps: List[DiagStep] = field(default_factory=list)

    def __post_init__(self):
        if not self.uid:
            self.uid = _new_uid()

    def to_dict(self):
        return {
            "uid": self.uid,
            "name": self.name,
            "steps": [s.to_dict() for s in self.steps],
        }

    @classmethod
    def from_dict(cls, d: dict):
        g = cls(uid=str(d.get("uid") or ""), name=str(d.get("name") or "流程"))
        g.steps = [DiagStep.from_dict(x) for x in (d.get("steps") or [])]
        if not g.uid:
            g.uid = _new_uid()
        return g


@dataclass
class DiagConfig:
    """整页配置：诊断参数 + 流程分组列表 + 密钥算法库路径。

    ``keygen_dll`` 留空表示用内置默认路径（``core.keygen_bridge.DEFAULT_DLL_PATH``）。
    不同 ECU 厂家的种子密钥算法各不相同，这里允许指向各自的 DLL。
    """
    params: DiagParams = field(default_factory=DiagParams)
    groups: List[DiagGroup] = field(default_factory=list)
    keygen_dll: str = ""

    def to_dict(self):
        return {
            "params": self.params.to_dict(),
            "groups": [g.to_dict() for g in self.groups],
            "keygen_dll": self.keygen_dll,
        }

    @classmethod
    def from_dict(cls, d: dict):
        d = d or {}
        return cls(
            params=DiagParams.from_dict(d.get("params") or {}),
            groups=[DiagGroup.from_dict(x) for x in (d.get("groups") or [])],
            keygen_dll=str(d.get("keygen_dll") or ""),
        )

    # ── 持久化 ──

    def save(self, path: str):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str):
        with open(path, "r", encoding="utf-8") as f:
            return cls.from_dict(json.load(f))

    def find_group(self, uid: str) -> Optional[DiagGroup]:
        for g in self.groups:
            if g.uid == uid:
                return g
        return None

    def all_func_ids(self) -> List[str]:
        """已有配置里出现过的功能 ID（供「选择已有配置」下拉使用）。"""
        seen, out = set(), []
        for g in self.groups:
            for s in g.steps:
                fid = (s.func_id or "").strip()
                if fid and fid not in seen:
                    seen.add(fid)
                    out.append(fid)
        return out


# ═══════════════════════ 执行结果 ═══════════════════════

@dataclass
class StepResult:
    ok: bool = False
    req_hex: str = ""
    resp_hex: str = ""
    elapsed_ms: float = 0.0
    note: str = ""

    def short(self) -> str:
        return "通过" if self.ok else (self.note or "失败")


class DiagError(RuntimeError):
    pass


# ═══════════════════════ ISO-TP 会话 ═══════════════════════

class DiagSession:
    """基于共享总线管理器的一次诊断会话（attach 期间收帧进本会话队列）。

    用法::

        with DiagSession(manager, params) as s:
            res = s.execute(step, keygen=get_service())

    ``manager`` 需提供 ``add_listener`` / ``remove_listener`` / ``get_bus`` /
    ``dispatch``（即 ``CanConnectionManager``）；测试可用同接口的替身。
    """

    # 单次等待 0x78 挂起的最大次数，避免 ECU 一直挂起导致死等
    MAX_PENDING = 40

    # NRC 0x37（requiredTimeDelayNotExpired）：ECU 明确要求「等一会儿再来」。
    # 本车实测：10 03 之后 100 ms 就发 27 01 会被回 7F 27 37。与其让用户去猜
    # 步骤延迟该填多少，不如拿到 0x37 就等一个周期再重发（最多 3 次）。
    SEC_WAIT_MS = 1000
    MAX_SEC_WAIT = 3

    def __init__(self, manager, params: DiagParams, log=None):
        self._mgr = manager
        self.p = params
        self._q = queue.Queue()
        self._attached = False
        self._log = log or (lambda s: None)
        self._first_req_done = False

    # ── 生命周期 ──

    def __enter__(self):
        self.attach()
        return self

    def __exit__(self, *exc):
        self.detach()
        return False

    def attach(self):
        if self._attached or self._mgr is None:
            return self
        self._mgr.add_listener(self._on_msg)
        self._attached = True
        self._prime()
        return self

    def detach(self):
        if self._attached:
            try:
                self._mgr.remove_listener(self._on_msg)
            except Exception:  # noqa: BLE001
                pass
            self._attached = False

    def _on_msg(self, msg):
        self._q.put(msg)

    # ── 基础收发 ──

    def _bus(self):
        bus = self._mgr.get_bus() if self._mgr is not None else None
        if bus is None:
            raise DiagError("CAN 未连接：请先在「连接状态」页连接设备")
        return bus

    def _pad(self, data: bytes) -> bytes:
        if len(data) >= 8:
            return data
        return data + bytes([self.p.pad_byte & 0xFF]) * (8 - len(data))

    def _send_raw_frame(self, arb_id: int, data: bytes):
        bus = self._bus()
        msg = can.Message(
            arbitration_id=arb_id, data=bytes(data),
            is_extended_id=bool(self.p.ext_id), is_fd=len(data) > 8,
        )
        bus.send(msg)
        # 主动 fan-out：硬件不回环自身帧，这样监控页/报文页也能看到测试仪发出的请求
        try:
            self._mgr.dispatch(msg)
        except Exception:  # noqa: BLE001
            pass

    def _wait(self, arb_id: int, timeout_ms: int):
        """在队列中等待指定仲裁 ID 的帧（丢弃其它帧）。"""
        deadline = time.monotonic() + max(timeout_ms, 1) / 1000.0
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                msg = self._q.get(timeout=min(left, 0.05))
            except queue.Empty:
                continue
            if msg.arbitration_id != arb_id:
                continue
            return msg

    def _drain(self):
        """清空队列里残留的帧（每次请求前调用，避免拿到上一步的应答）。"""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return

    # ── 建链预热 ──

    # 通道刚 Initialize 后头几帧可能发不出去（PEAK USB 实测：首个请求等满 P2
    # 无应答，重发即成功；有时要两帧才通）。运行开始前先用 TesterPresent
    # 把收发路径打通，避免用户的第 1、2 步当牺牲品。
    PRIME_FRAMES = 3
    PRIME_WINDOW_S = 5.0
    PRIME_WAIT_MS = 150

    def _prime(self):
        """通道「刚建链」时补几帧 TesterPresent 预热（失败静默，不影响流程）。"""
        try:
            cold = self._mgr.seconds_since_open() < self.PRIME_WINDOW_S
        except Exception:  # noqa: BLE001 — 测试替身可能没有该方法
            cold = False
        if not cold:
            return
        req, resp = self.p.phys_req_id, self.p.phys_resp_id
        sent = 0
        answered_at = 0
        for i in range(self.PRIME_FRAMES):
            try:
                self.send_payload(req, resp, b"\x3e\x00")
            except Exception:  # noqa: BLE001 — 预热失败不该挡住流程
                break
            sent += 1
            if self._wait(resp, self.PRIME_WAIT_MS) is not None:
                answered_at = i + 1
                break
        self._drain()
        if sent:
            tail = (f"，第 {answered_at} 帧起有应答" if answered_at
                    else "，尚未收到应答（后续每步仍会自动重发一次）")
            self._log(f"[预热] 通道刚建链，已发 {sent} 帧 TesterPresent 打通收发{tail}")

    # ── ISO-TP 发送 ──

    def send_payload(self, req_id: int, resp_id: int, payload: bytes):
        n = len(payload)
        if n == 0:
            raise DiagError("请求内容为空")
        if n <= 7:
            self._send_raw_frame(req_id, self._pad(bytes([n]) + payload))
            return
        if n > 0xFFF:
            raise DiagError(f"请求过长（{n} 字节，ISO-TP 上限 4095）")

        ff = bytes([0x10 | ((n >> 8) & 0x0F), n & 0xFF]) + payload[:6]
        self._send_raw_frame(req_id, ff)

        fc = self._wait(resp_id, max(self.p.p2_ms, 200))
        if fc is None:
            raise DiagError("多帧发送：等待 ECU 流控帧（FC）超时")
        d = bytes(fc.data)
        if (d[0] & 0xF0) != 0x30:
            # 0x31 = Wait，0x32 = Overflow
            raise DiagError(f"多帧发送：ECU 返回非继续流控帧 {format_hex(d)}")
        block = d[1] & 0xFF
        st = d[2] & 0xFF
        gap = st if st <= 0x7F else max(0, int((st - 0xF0) * 0.1))

        idx = 6
        seq = 1
        sent_in_block = 0
        while idx < n:
            chunk = payload[idx:idx + 7]
            self._send_raw_frame(req_id, self._pad(bytes([0x20 | (seq & 0x0F)]) + chunk))
            idx += len(chunk)
            seq += 1
            sent_in_block += 1
            if gap:
                time.sleep(gap / 1000.0)
            if block and sent_in_block >= block and idx < n:
                sent_in_block = 0
                fc2 = self._wait(resp_id, max(self.p.p2_ms, 200))
                if fc2 is None:
                    raise DiagError("多帧发送：等待下一轮流控帧超时")
                d2 = bytes(fc2.data)
                if (d2[0] & 0xF0) != 0x30:
                    raise DiagError(f"多帧发送：ECU 中断流控 {format_hex(d2)}")

    # ── ISO-TP 接收 ──

    def recv_payload(self, req_id: int, resp_id: int, timeout_ms: int):
        """返回 (payload, error)。error 为 None 表示成功。"""
        msg = self._wait(resp_id, timeout_ms)
        if msg is None:
            return None, "等待应答超时"
        d = bytes(msg.data)
        if not d:
            return None, "收到空帧"
        kind = d[0] & 0xF0
        if kind == 0x00:
            n = d[0] & 0x0F
            if n == 0 or n > len(d) - 1:
                return None, f"单帧长度非法: {format_hex(d)}"
            return d[1:1 + n], None
        if kind == 0x10:
            total = ((d[0] & 0x0F) << 8) | d[1]
            if total <= 7:
                return None, f"首帧长度非法: {format_hex(d)}"
            buf = bytearray(d[2:8])
            # 流控帧发到请求 ID（ECU 监听的 ID）
            self._send_raw_frame(req_id, self._pad(bytes([0x30, 0x00, 0x00])))
            expect_seq = 1
            while len(buf) < total:
                m2 = self._wait(resp_id, timeout_ms)
                if m2 is None:
                    return None, "多帧接收：等待连续帧超时"
                d2 = bytes(m2.data)
                if (d2[0] & 0xF0) != 0x20:
                    continue
                if (d2[0] & 0x0F) != (expect_seq & 0x0F):
                    return None, "多帧接收：连续帧序号错乱"
                buf += d2[1:8]
                expect_seq += 1
            return bytes(buf[:total]), None
        if kind == 0x30:
            return None, f"收到流控帧（非预期应答）: {format_hex(d)}"
        return None, f"非预期应答帧: {format_hex(d)}"

    def request(self, req_id: int, resp_id: int, payload: bytes, timeout_ms=None):
        """发一次 UDS 请求并取回应答（自动处理 0x78 挂起）。

        返回 (resp_bytes, error, elapsed_ms)。

        **无应答自动重发**：任何一步只要没拿到应答（纯超时、连续帧超时、甚至
        发送阶段就抛错），自动重发一次。原因有两个，都在实车上复现过：

        1. PEAK 等适配器在通道刚 Initialize 后头几帧可能发不出去，表现为
           「第一次运行失败、再点一次就正常」；
        2. 多帧接收时流控帧偶发丢失，ECU 就此不再发连续帧——重发请求即可重来。

        只在「完全没拿到应答」时重发：拿到否定应答（NRC）不重发，那是有意义的
        结果；``27 02`` 送密钥也不重发，重发会被 ECU 判序列错误。

        **NRC 0x37 自动等待**：ECU 回「requiredTimeDelayNotExpired」时，等
        ``SEC_WAIT_MS`` 再发（最多 ``MAX_SEC_WAIT`` 次）。这样步骤延迟不必靠猜。
        """
        timeout = int(timeout_ms or self.p.p2_ms)
        first = not self._first_req_done
        self._first_req_done = True
        allow_retry = not self._is_send_key(payload)
        t0 = time.monotonic()
        try:
            resp, err = self._request_once(req_id, resp_id, payload, timeout)
        except DiagError as e:
            if not allow_retry:
                raise
            self._log(f"[提示] 发送失败（{e}），自动重试一次")
            resp, err = self._request_once(req_id, resp_id, payload, timeout)
        if allow_retry and resp is None:
            why = err or "超时"
            extra = "建链后头几帧易丢失" if first else "可能是流控帧/请求帧偶发丢失"
            self._log(f"[提示] 本步未拿到应答（{why}；{extra}），自动重发一次")
            resp, err = self._request_once(req_id, resp_id, payload, timeout)

        # NRC 0x37：ECU 说「延时未到」，等一轮再发，最多 MAX_SEC_WAIT 次
        waits = 0
        while (resp is not None and len(resp) >= 3 and resp[0] == 0x7F
               and resp[2] == 0x37 and waits < self.MAX_SEC_WAIT):
            waits += 1
            self._log(f"[提示] ECU 返回 NRC 0x37（安全访问延时未到），"
                      f"等待 {self.SEC_WAIT_MS} ms 后重试（{waits}/{self.MAX_SEC_WAIT}）")
            time.sleep(self.SEC_WAIT_MS / 1000.0)
            resp, err = self._request_once(req_id, resp_id, payload, timeout)
        return resp, err, (time.monotonic() - t0) * 1000

    @staticmethod
    def _is_send_key(payload: bytes) -> bool:
        """27 (lv+1) 送密钥：重发会被 ECU 当序列错误，不做自动重发。"""
        return len(payload) >= 2 and payload[0] == 0x27 and payload[1] == 0x02

    def _request_once(self, req_id: int, resp_id: int, payload: bytes, timeout: int):
        """单次「发 + 收」，不含首帧重发。"""
        self._drain()
        self.send_payload(req_id, resp_id, payload)
        resp, err = self.recv_payload(req_id, resp_id, timeout)
        pending = 0
        while (resp is not None and len(resp) >= 3
               and resp[0] == 0x7F and resp[2] == 0x78):
            pending += 1
            if pending > self.MAX_PENDING:
                return resp, "ECU 连续返回 0x78 超过上限"
            resp, err = self.recv_payload(req_id, resp_id, int(self.p.p2_ext_ms))
        return resp, err

    # ── 地址解析 ──

    def ids_for(self, addressing: str):
        if addressing == ADDR_FUNCTIONAL:
            return self.p.func_req_id, self.p.phys_resp_id
        return self.p.phys_req_id, self.p.phys_resp_id

    # ── 步骤执行 ──

    def execute(self, step: DiagStep, keygen=None, stop=None) -> StepResult:
        """执行单个步骤，返回 StepResult（不抛异常，失败写进 note）。"""
        t0 = time.monotonic()
        req_id, resp_id = self.ids_for(step.addressing)
        try:
            if step.kind == KIND_SEEDKEY:
                return self._exec_seedkey(step, req_id, resp_id, keygen, stop, t0)
            if step.kind == KIND_RAW:
                return self._exec_raw(step, req_id, resp_id, t0)
            return self._exec_normal(step, req_id, resp_id, t0)
        except DiagError as e:
            return StepResult(False, "", "", (time.monotonic() - t0) * 1000, str(e))
        except Exception as e:  # noqa: BLE001 — 单步异常不应打断整轮流程
            return StepResult(False, "", "", (time.monotonic() - t0) * 1000,
                              f"执行异常：{e}")

    def _exec_normal(self, step, req_id, resp_id, t0):
        try:
            extra = parse_hex(step.payload)
        except ValueError as e:
            return StepResult(False, "", "", 0.0, str(e))
        payload = bytes([step.sid & 0xFF]) + extra
        resp, err, elapsed = self.request(req_id, resp_id, payload)
        req_hex = format_hex(payload)
        if resp is None:
            return StepResult(False, req_hex, "", elapsed, err or "无应答")
        resp_hex = format_hex(resp)
        expect = step.expected_response_sid()
        if resp[0] == 0x7F:
            code = resp[2] if len(resp) > 2 else 0
            return StepResult(False, req_hex, resp_hex, elapsed, nrc_text(code))
        if expect is not None and resp[0] != expect:
            return StepResult(
                False, req_hex, resp_hex, elapsed,
                f"应答 SID 0x{resp[0]:02X} 与期望 0x{expect:02X} 不符")
        return StepResult(True, req_hex, resp_hex, elapsed, "通过")

    def _exec_raw(self, step, req_id, resp_id, t0):
        try:
            payload = parse_hex(step.payload)
        except ValueError as e:
            return StepResult(False, "", "", 0.0, str(e))
        if not payload:
            return StepResult(False, "", "", 0.0, "原始报文为空")
        resp, err, elapsed = self.request(req_id, resp_id, payload)
        req_hex = format_hex(payload)
        if resp is None:
            return StepResult(False, req_hex, "", elapsed, err or "无应答")
        resp_hex = format_hex(resp)
        if resp[0] == 0x7F:
            code = resp[2] if len(resp) > 2 else 0
            return StepResult(False, req_hex, resp_hex, elapsed, nrc_text(code))
        if step.rsid >= 0 and resp[0] != step.rsid:
            return StepResult(
                False, req_hex, resp_hex, elapsed,
                f"应答 SID 0x{resp[0]:02X} 与期望 0x{step.rsid:02X} 不符")
        return StepResult(True, req_hex, resp_hex, elapsed, "通过")

    def _exec_seedkey(self, step, req_id, resp_id, keygen, stop, t0):
        """种子和密钥：27 lv 取种子 → 计算 key → 27 (lv+1) + key。"""
        level = int(step.seed_level) & 0xFF
        if level <= 0:
            return StepResult(False, "", "", 0.0, "种子级别必须大于 0")

        seed_req = bytes([0x27, level])
        resp, err, _ = self.request(req_id, resp_id, seed_req)
        req_hex = format_hex(seed_req)
        if resp is None:
            return StepResult(False, req_hex, "", (time.monotonic() - t0) * 1000,
                              f"请求种子失败：{err or '无应答'}")
        if resp[0] == 0x7F:
            code = resp[2] if len(resp) > 2 else 0
            return StepResult(False, req_hex, format_hex(resp),
                              (time.monotonic() - t0) * 1000, nrc_text(code))
        if resp[0] != 0x67 or len(resp) < 3:
            return StepResult(False, req_hex, format_hex(resp),
                              (time.monotonic() - t0) * 1000,
                              "应答不是 27 的正响应（0x67），无法取种子")

        seed = bytes(resp[2:])
        if not any(seed):
            # 全 0 种子通常表示已解锁
            return StepResult(True, req_hex, format_hex(resp),
                              (time.monotonic() - t0) * 1000,
                              "种子全 0（ECU 可能已处于解锁状态）")

        static = (step.static_key or "").strip()
        if static:
            try:
                key_bytes = parse_hex(static)
            except ValueError as e:
                return StepResult(False, req_hex, format_hex(resp),
                                  (time.monotonic() - t0) * 1000, str(e))
            key_note = "密钥来源：手工填写"
        else:
            if keygen is None:
                return StepResult(False, req_hex, format_hex(resp),
                                  (time.monotonic() - t0) * 1000,
                                  "未配置密钥生成器，且未填写静态密钥")
            try:
                key_hex = keygen.generate(level, seed)
            except Exception as e:  # noqa: BLE001
                return StepResult(False, req_hex, format_hex(resp),
                                  (time.monotonic() - t0) * 1000,
                                  f"密钥计算失败：{e}")
            key_bytes = parse_hex(key_hex)
            key_note = f"密钥来源：DLL（{key_hex}）"

        if stop is not None and stop.is_set():
            return StepResult(False, req_hex, format_hex(resp), 0.0, "已停止")

        key_req = bytes([0x27, (level + 1) & 0xFF]) + key_bytes
        resp2, err2, elapsed = self.request(req_id, resp_id, key_req)
        sent_hex = format_hex(seed_req) + "  |  " + format_hex(key_req)
        if resp2 is None:
            return StepResult(False, sent_hex, "", elapsed,
                              f"发送密钥失败：{err2 or '无应答'}（{key_note}）")
        resp2_hex = format_hex(resp2)
        if resp2[0] == 0x7F:
            code = resp2[2] if len(resp2) > 2 else 0
            return StepResult(False, sent_hex, resp2_hex, elapsed,
                              f"{nrc_text(code)}（{key_note}）")
        if resp2[0] != 0x67:
            return StepResult(False, sent_hex, resp2_hex, elapsed,
                              f"密钥应答 SID 0x{resp2[0]:02X} 非 0x67（{key_note}）")
        return StepResult(True, sent_hex, resp2_hex, elapsed, f"解锁成功（{key_note}）")

# tests/test_keygen_bridge.py
"""GenerateKeyEx.dll 桥接测试。

该 DLL 是 32 位构建，必须由 32 位 PowerShell 子进程承载调用；这里验证：
- 静态可用性检查能识别缺失的 DLL；
- 已知 seed 能算出稳定密钥（金标准值来自实测）；
- 不受支持的 SeedLevel 给出可读错误，而不是静默返回空。

DLL 或 32 位 PowerShell 不存在时自动跳过（不阻塞其它测试）。
"""
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import pytest

from core import keygen_bridge as kb


def _service_or_skip():
    svc = kb.get_service()
    ok, why = svc.available()
    if not ok:
        pytest.skip(why)
    return svc


def test_availability_reports_missing_dll():
    svc = kb.KeyGenService(dll=r"Z:\definitely\missing\GenerateKeyEx.dll")
    ok, why = svc.available()
    assert not ok
    assert "未找到密钥 DLL" in why


def test_bad_seed_raises_readable_error():
    svc = _service_or_skip()
    with pytest.raises(kb.KeyGenError) as ei:
        svc.generate(1, "")
    assert "seed 为空" in str(ei.value)


def test_known_seed_golden_key():
    """实测金标准：seed 1122334455667788 / level 1 -> F31C...356B5。"""
    svc = _service_or_skip()
    key = svc.generate(1, "1122334455667788")
    assert key == "F31CC276D9FFEC86AEA9E9B8C1C356B5", key
    assert len(key) == 32          # 16 字节


def test_second_level_0x09_supported():
    svc = _service_or_skip()
    key = svc.generate(0x09, "AABBCCDD")
    assert key == "0F3E444A7E123B0B8C23D346187A600F", key


def test_unsupported_level_raises():
    svc = _service_or_skip()
    with pytest.raises(kb.KeyGenError) as ei:
        svc.generate(2, "1122334455667788")
    assert "0x02" in str(ei.value)


def test_bytes_seed_accepted():
    svc = _service_or_skip()
    a = svc.generate(1, bytes.fromhex("1122334455667788"))
    b = svc.generate(1, "11 22 33 44 55 66 77 88")
    assert a == b

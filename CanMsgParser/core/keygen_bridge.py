# core/keygen_bridge.py
"""GenerateKeyEx.dll（32 位）密钥生成桥接层。

为什么必须走子进程
------------------
``GenerateKeyEx.dll`` 是 **x86 构建**（PE Machine = 0x14c），而本程序运行的 Python
是 64 位。Windows 不允许 64 位进程 LoadLibrary 一个 32 位 DLL，直接
``ctypes.WinDLL`` 只会得到 ``OSError: [WinError 193] 不是有效的 Win32 应用程序``。
机器上也没有 32 位 Python 可用。

因此这里用一个**常驻的 32 位 Windows PowerShell 子进程**承载 P/Invoke：
``C:\\Windows\\SysWOW64\\WindowsPowerShell\\v1.0\\powershell.exe`` 是 32 位进程，
用 ``Add-Type`` 声明 DllImport 后即可调用该 DLL。Python 侧通过 stdin/stdout
行协议与它通信。

协议（纯 ASCII，一行一条）
--------------------------
- 启动：子进程完成 ``Add-Type`` 编译后输出 ``READY``（约 3~4 秒，一次性开销）；
- 请求：``<securityLevel> <seedHex>``，例 ``1 1122334455667788``；
- 应答：``OK <ret> <keyHex>`` 或 ``ERR <说明>``（单次调用约 4~5 ms）；
- 退出：``QUIT``。

实测结论（本机 DLL）
--------------------
- 导出函数只有 ``GenerateKeyEx``（cdecl），签名::

      int GenerateKeyEx(const unsigned char* seed, unsigned int seedLen,
                        unsigned int level, const char* variant,
                        unsigned char* key, unsigned int keyMax, unsigned int* keyLen);

- 返回 0 = 成功；密钥固定 16 字节；
- 仅 security level **0x01 / 0x09** 有效，其余 level 返回 size=0；
- variant 参数对结果无影响（"0"/"1"/"" 结果相同）。

失败处理
--------
DLL 不存在、32 位 PowerShell 不存在、子进程崩溃或超时，都会返回可读错误文本，
并自动把子进程标记为待重启，下一次调用会重新拉起——不会让程序卡死。
"""
import atexit
import os
import subprocess
import sys
import tempfile
import threading

# 默认 DLL 路径（可用环境变量覆盖，便于换项目/换供应商）
DEFAULT_DLL_PATH = r"D:\WB101\GenerateKeyEx.dll"
DLL_ENV = "CANMSGPARSER_KEYGEN_DLL"

# 32 位 PowerShell（SysWOW64 下的是 32 位版本，这是本方案的关键）
_PS32 = r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"

# 单次调用的读超时（秒）。首次调用含 Add-Type 编译，给足时间。
_STARTUP_TIMEOUT = 60.0
_CALL_TIMEOUT = 15.0

# 子进程脚本：以环境变量传入 DLL 路径，避免源码里做路径转义
_HELPER_PS1 = r"""# GenerateKeyEx 常驻服务（由 canmsgparser 驱动，勿单独运行）
$ErrorActionPreference = 'Stop'

$src = @'
using System;
using System.Runtime.InteropServices;
public static class CanMsgParserKeyGen {
    [DllImport(@"__DLLPATH__", CallingConvention = CallingConvention.Cdecl, EntryPoint = "GenerateKeyEx")]
    public static extern int Gen(byte[] iSeedArray, uint iSeedArraySize, uint iSecurityLevel,
        string iVariant, byte[] ioKeyArray, uint iKeyArraySize, out uint oSize);
}
'@
$src = $src.Replace('__DLLPATH__', $env:CMP_KEYGEN_DLL)

Add-Type -TypeDefinition $src -Language CSharp

$out = [Console]::Out
$in = [Console]::In
$out.WriteLine('READY')
$out.Flush()

while ($true) {
    $line = $in.ReadLine()
    if ($null -eq $line) { break }
    $line = $line.Trim()
    if ($line -eq '') { continue }
    if ($line -eq 'QUIT') { break }
    $parts = $line.Split(' ')
    if ($parts.Length -lt 2) { $out.WriteLine('ERR bad-line'); $out.Flush(); continue }
    try {
        $lv = [Convert]::ToUInt32($parts[0])
        $hex = $parts[1]
        $n = [int]($hex.Length / 2)
        $seed = New-Object 'byte[]' $n
        for ($i = 0; $i -lt $n; $i++) {
            $seed[$i] = [Convert]::ToByte($hex.Substring($i * 2, 2), 16)
        }
        $key = New-Object 'byte[]' 64
        $size = 0
        $r = [CanMsgParserKeyGen]::Gen($seed, [uint32]$n, $lv, '0', $key, [uint32]64, [ref]$size)
        if ($size -gt 0) {
            $sb = New-Object System.Text.StringBuilder
            for ($i = 0; $i -lt $size; $i++) { [void]$sb.Append($key[$i].ToString('X2')) }
            $out.WriteLine('OK ' + $r + ' ' + $sb.ToString())
        }
        else {
            $out.WriteLine('ERR ' + $r + ' empty')
        }
    }
    catch {
        $out.WriteLine('ERR ' + $_.Exception.Message.Replace("`r", ' ').Replace("`n", ' '))
    }
    $out.Flush()
}
"""


def dll_path() -> str:
    """当前使用的 DLL 路径（环境变量优先）。"""
    return os.environ.get(DLL_ENV) or DEFAULT_DLL_PATH


def parse_hex(text: str) -> bytes:
    """把 ``"0x27 0x01"`` / ``"2701"`` / ``"27 01"`` 等解析为字节串。

    非法字符直接抛 ValueError，由调用方转成可读提示。
    """
    s = "".join(text.replace(",", " ").replace("0x", " ").replace("0X", " ").split())
    if not s:
        return b""
    if len(s) % 2:
        raise ValueError(f"十六进制位数必须为偶数：{text!r}")
    try:
        return bytes.fromhex(s)
    except ValueError as e:
        raise ValueError(f"非法十六进制：{text!r}") from e


def format_hex(data: bytes) -> str:
    """字节串格式化为大写空格分隔的十六进制。"""
    return " ".join(f"{b:02X}" for b in data)


class KeyGenError(RuntimeError):
    """密钥生成失败（携带可直接展示给用户的中文说明）。"""


class KeyGenService:
    """常驻 32 位 PowerShell 子进程的调用封装（线程安全）。"""

    def __init__(self, dll=None):
        self._dll = dll or dll_path()
        self._proc = None
        self._script_path = None
        self._lock = threading.Lock()
        self._starting = False
        atexit.register(self.close)

    # ── 可用性 ──

    def available(self):
        """返回 (可用?, 说明)。不启动子进程，仅做静态检查。"""
        if not os.path.isfile(self._dll):
            return False, f"未找到密钥 DLL：{self._dll}"
        if not os.path.isfile(_PS32):
            return False, (
                f"未找到 32 位 PowerShell：{_PS32}\n"
                f"该 DLL 是 32 位构建，必须由 32 位进程加载。"
            )
        return True, ""

    # ── 公开 API ──

    def generate(self, level: int, seed) -> str:
        """按安全级别把 seed 转成 key，返回大写十六进制字符串。

        :param level: security level（本 DLL 支持 0x01 / 0x09）
        :param seed: seed 字节串或十六进制字符串
        :raises KeyGenError: DLL 缺失、子进程异常、level 不受支持等
        """
        if isinstance(seed, str):
            seed_bytes = parse_hex(seed)
        else:
            seed_bytes = bytes(seed)
        if not seed_bytes:
            raise KeyGenError("seed 为空：请先填写种子数据")
        level = int(level)
        if level < 0 or level > 0xFF:
            raise KeyGenError(f"安全级别超出 0x00~0xFF：{level}")

        ok, why = self.available()
        if not ok:
            raise KeyGenError(why)

        with self._lock:
            self._ensure_started()
            line = f"{level} {seed_bytes.hex()}"
            try:
                self._proc.stdin.write(line + "\n")
                self._proc.stdin.flush()
                reply = self._readline(_CALL_TIMEOUT)
            except KeyGenError:
                self._kill_locked()
                raise
            except Exception as e:  # noqa: BLE001
                self._kill_locked()
                raise KeyGenError(f"与密钥子进程通信失败：{e}") from e

            if reply.startswith("OK "):
                parts = reply.split(" ")
                if len(parts) < 3:
                    raise KeyGenError(f"密钥子进程返回格式异常：{reply!r}")
                return parts[2].strip().upper()
            if reply.startswith("ERR "):
                body = reply[4:].strip()
                # "0 empty" = 返回成功但没产生密钥 → level 不受支持
                if body.endswith("empty"):
                    raise KeyGenError(
                        f"该安全级别（0x{level:02X}）无密钥输出。"
                        f"本 DLL 实测仅支持 0x01 / 0x09，请确认 SeedLevel。"
                    )
                raise KeyGenError(f"密钥生成失败：{body}")
            raise KeyGenError(f"密钥子进程返回未知内容：{reply!r}")

    def close(self):
        """关闭子进程并清理临时脚本（幂等）。"""
        with self._lock:
            self._kill_locked()

    # ── 内部实现 ──

    def _ensure_started(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        self._kill_locked()
        script = self._ensure_script()
        env = dict(os.environ)
        env["CMP_KEYGEN_DLL"] = self._dll
        try:
            self._proc = subprocess.Popen(
                [_PS32, "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", script],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env, text=True, bufsize=1,
                encoding="utf-8", errors="replace",
                # 隐藏控制台窗口：打包为 --noconsole 后仍会闪一个黑框
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:  # noqa: BLE001
            self._proc = None
            raise KeyGenError(f"无法启动 32 位密钥子进程：{e}") from e

        banner = self._readline(_STARTUP_TIMEOUT)
        if banner != "READY":
            self._kill_locked()
            raise KeyGenError(f"密钥子进程启动失败（未就绪）：{banner!r}")

    def _readline(self, timeout: float) -> str:
        """带超时的 readline（避免子进程卡死时冻结调用方）。"""
        box = {}

        def _worker():
            try:
                box["line"] = self._proc.stdout.readline()
            except Exception as e:  # noqa: BLE001
                box["err"] = e

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self._kill_locked()
            raise KeyGenError(f"密钥子进程 {timeout:.0f}s 内无响应，已终止")
        if "err" in box:
            raise KeyGenError(f"读取密钥子进程输出失败：{box['err']}")
        line = (box.get("line") or "").strip()
        if not line:
            raise KeyGenError("密钥子进程已退出（无输出）")
        return line

    def _ensure_script(self) -> str:
        if self._script_path and os.path.isfile(self._script_path):
            return self._script_path
        fd, path = tempfile.mkstemp(prefix="cmp_keygen_", suffix=".ps1")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(_HELPER_PS1)
        self._script_path = path
        return path

    def _kill_locked(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        proc.stdin.write("QUIT\n")
                        proc.stdin.flush()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        proc.wait(timeout=1.5)
                    except Exception:  # noqa: BLE001
                        proc.kill()
            except Exception:  # noqa: BLE001
                pass
        if self._script_path:
            try:
                os.remove(self._script_path)
            except OSError:
                pass
            self._script_path = None


# 进程级单例：子进程启动成本高（约 3~4 秒），不应每次点击都重启
_service = None
_service_lock = threading.Lock()


def get_service(dll=None) -> KeyGenService:
    """取进程内共享的 KeyGenService。

    ``dll`` 与当前服务不同则重建（不同厂家算法库的种子/密钥算法不一样，
    换库必须换子进程，否则 DLL 已被加载在子进程里改不掉）。旧子进程会被关闭。
    """
    global _service
    with _service_lock:
        if _service is not None and dll and _service._dll != dll:
            try:
                _service.close()
            except Exception:  # noqa: BLE001 — 关不掉也不该挡住换库
                pass
            _service = None
        if _service is None:
            _service = KeyGenService(dll)
        return _service


def current_dll() -> str:
    """当前生效的算法库路径（服务未创建时返回默认/环境变量路径）。"""
    with _service_lock:
        return _service._dll if _service is not None else dll_path()


def generate_key(level: int, seed, dll=None) -> str:
    """便捷函数：直接生成密钥（异常为 KeyGenError）。"""
    return get_service(dll).generate(level, seed)


def shutdown():
    """关闭共享子进程（程序退出时调用，幂等）。"""
    global _service
    with _service_lock:
        if _service is not None:
            _service.close()
            _service = None

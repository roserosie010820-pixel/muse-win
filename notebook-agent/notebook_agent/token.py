"""统一令牌 —— pin 版 MuseLink token.rs (v0.3.3, a1064b9) 的逐行移植。

来源：~/g0-muselink-v033/muse-connector/src-tauri/src/core/token.rs
  - generate()      L10-19：32 随机字节 → base64url 无填充 → 43 字符，首字符避开 '-'
  - load()          L21-27：读文件 + trim，空文件报错
  - save()          L30-32：轮换只写本机文件（原子写），绝不通过响应返回
  - constant_time_eq L48-51：长度不同直接 false，否则常数时间比较
  - check_auth_header L54-60：必须 "Bearer " 前缀（大小写敏感），值 trim 后比较

本文件是沙箱参考骨架的 Python 版：行为与 pin 版一字相同，正式的
Rust 实现在出货主进程里直接复用 pin 版 token.rs 原文，不经过本文件。
测试用例同样从 token.rs 的 #[cfg(test)] 逐条移植，见 tests/test_b1_9.py。
"""
from __future__ import annotations

import base64
import hmac
import os
import secrets
import stat
import tempfile
import threading

TOKEN_LENGTH = 43
_B64URL_ALPHABET = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)


def generate() -> str:
    """生成一个 43 字符 base64url 令牌（32 随机字节，首字符避开 '-'）。"""
    while True:
        buf = secrets.token_bytes(32)
        tok = base64.urlsafe_b64encode(buf).decode("ascii").rstrip("=")
        if not tok.startswith("-"):
            return tok  # 恒为 43 字符


def is_valid_shape(token: str) -> bool:
    """形状校验：43 字符、base64url 字母表、首字符不是 '-'。"""
    return (
        len(token) == TOKEN_LENGTH
        and not token.startswith("-")
        and all(c in _B64URL_ALPHABET for c in token)
    )


def load(path: str) -> str:
    """读令牌文件 + trim；空文件报错（对应 pin load()）。"""
    with open(path, "r", encoding="utf-8") as f:
        value = f.read().strip()
    if not value:
        raise ValueError("令牌文件为空")
    return value


def save(path: str, token: str) -> None:
    """原子写令牌文件（对应 pin save() → storage::atomic_write）。

    写临时文件 + os.replace，权限 0o600（仅属主可读）。
    """
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".token-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def display_token(token: str) -> str:
    """设置页显示用：只显前 4 位 + 省略号（方案 §③/§⑦②）。

    令牌原文绝不出现在界面、日志、响应里；显示只给前 4 位。
    """
    return token[:4] + "…"


class TokenStore:
    """本机令牌存储（单令牌，pin 版形态）。

    语义对 pin 版（B1-7 已核）：
      - rotate() 对应 api.rs rotate_token（L394）：先原子保存新令牌，
        保存成功才发布到内存；保存失败时旧令牌仍有效（抛错，不改内存）。
      - revoke() 对应 service.rs set_agent_access(false) →
        access.revoke_agent_token()：删文件 + 清内存，之后 current()
        返回 None，入口一律 401。
      - 轮换只写本机文件（0600），绝不通过任何响应返回新令牌；
        调用方（设置页 / 安装器）从本机文件读。
      - 多令牌不引入：pin 版是单令牌形态，HEAD 的 per-principal
        形态（agent_tokens.rs）不在本单范围（B1-7 §5 第 3 条）。
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._token: str | None = None
        if os.path.exists(path):
            value = load(path)
            if not is_valid_shape(value):
                raise ValueError("token file has invalid shape")
            self._token = value

    def current(self) -> str | None:
        """当前有效令牌；已吊销 / 未生成时返回 None。"""
        with self._lock:
            return self._token

    def ensure(self) -> str:
        """没有令牌时生成并保存一个（启动时用）；已有则返回现有值。"""
        with self._lock:
            if self._token is not None:
                return self._token
            token = generate()
            save(self.path, token)  # 保存失败时抛错，内存不改
            self._token = token
            return token

    def rotate(self) -> str:
        """轮换：生成新令牌并原子保存，成功后立即生效，旧令牌立即失效。

        保存失败时抛错，旧令牌仍有效（对应 pin rotate_token 的语义）。
        注意：子进程的 --auth-key 仍是旧值，须重启子进程换新 key
        （只走 ServiceHandle.rotate_token()，它全程持有轮换门锁，
        桌面线转发会等子进程就绪再发，轮换窗口期不再 401；不许
        直接调本方法轮换，见 B2-7）。
        """
        with self._lock:
            token = generate()
            save(self.path, token)  # 保存失败时抛错，内存不改
            self._token = token
            return token

    def revoke(self) -> None:
        """吊销：删令牌文件 + 清内存；之后 current() 为 None，入口一律 401。"""
        with self._lock:
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            self._token = None


def constant_time_eq(a: str, b: str) -> bool:
    """常数时间比较（对应 pin constant_time_eq；Rust 注释写明对应
    Python hmac.compare_digest，长度不同直接返回 False）。"""
    if len(a) != len(b):
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def check_auth_header(header_value: str | None, token: str) -> bool:
    """校验 Authorization 头（对应 pin check_auth_header）。

    规则：必须 "Bearer " 前缀（大小写敏感），值 trim 后常数时间比较。
    """
    if header_value is None:
        return False
    if not header_value.startswith("Bearer "):
        return False
    return constant_time_eq(header_value[len("Bearer "):].strip(), token)

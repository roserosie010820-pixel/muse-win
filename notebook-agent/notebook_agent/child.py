"""桌面子进程的启动命令 —— 出货形态与沙箱形态分开写死。

出货形态（Windows，B1-12 打包后）：
  windows-mcp.exe serve --transport streamable-http
      --host 127.0.0.1 --port <child_port>
      --auth-key <统一令牌>
      --ip-allowlist "127.0.0.1/32"
      --stateless-http
  - windows-mcp.exe 是 B1-6 定稿的打包产物：PyInstaller onefile +
    --collect-all（C1 spike 全绿，唯一通路；plain onefile 已证失败）。
  - 只听 loopback，不直接对外暴露端口（方案 §②写死）。
  - loopback 上走 plain HTTP：TLS 终结在 Tailscale Serve；
    pin 版 MuseLink serve() 本身也是 loopback plain HTTP
    （service.rs L757 bind 127.0.0.1，无 TLS 配置）。
  - --auth-key 就是统一令牌（B1-10 定稿，同值；见下）。
  - 不加 --ssl-certfile/--ssl-keyfile（那是 B1-8 W1 测试路径的
    TLS，与融合 loopback 路径无关）；绝不加 --allow-insecure-remote。

B1-10 定稿②：子进程 --auth-key 与统一令牌同值（不另发子进程内置 key）。
  理由三条：① 方案 §①/§③写死“一个令牌管文件 + 桌面两条线”，
  另发一个 key 就是第二个令牌，§⑨ 砍掉清单里“文件与桌面各发一个
  令牌的做法”已砍，不得加回；② 子进程只听 loopback、只接受入口
  这一个调用方，key 从不出本机、不经过任何第三方，另发 key 没有
  安全收益，只有轮换负担（两个 key 须同步换，换错一个就断一线）；
  ③ pin 版（v0.3.3）本身就是单令牌形态（set_agent_access 开关 +
  rotate_file_token），HEAD 的多令牌形态不在本单范围（B1-7 §5）。
  轮换顺序（B1-12 在 main 里接线）：TokenStore.rotate() 先换
  文件里的令牌（入口下一次校验即用新值，旧令牌立即失效）→
  监管器重启子进程并带新 --auth-key。B2-7 加轮换门：rotate_token()
  全程持有 entry_cfg.rotation_lock，桌面线转发先拿锁再发，轮换
  窗口期不再 401（见 entry.py）；直接调 TokenStore.rotate() 不走
  这道门——不许直接调，只走 ServiceHandle.rotate_token()。

沙箱形态（Linux，本骨架可跑）：
  python3 -m notebook_agent.stub_child --port <child_port> --token-file <...>
  stub 只实现 JSON-RPC 的 initialize / tools/list / tools/call 形状，
  不执行任何真实桌面操作（见 stub_child.py）。
"""
from __future__ import annotations

import os
import sys

DEFAULT_CHILD_PORT = 18080


def build_real_command(exe_path: str, *, port: int, token: str) -> list[str]:
    """出货形态的启动命令（Windows）。exe_path 是打包好的
    windows-mcp.exe（PyInstaller onefile + --collect-all）。"""
    return [
        exe_path, "serve",
        "--transport", "streamable-http",
        "--host", "127.0.0.1",
        "--port", str(port),
        "--auth-key", token,
        "--ip-allowlist", "127.0.0.1/32",
        "--stateless-http",
    ]


def build_stub_command(*, port: int, token_file: str) -> list[str]:
    """沙箱形态：stub 子进程（不执行真实桌面操作）。"""
    if getattr(sys, "frozen", False):
        # 打包好的 exe：frozen exe 不能 `python -m`，走 launcher 的
        # --stub-child 旗标（只供 packaging smoke 用；出货子进程是
        # windows-mcp.exe，见 build_real_command）。
        return [sys.executable, "--stub-child",
                "--port", str(port), "--token-file", token_file]
    return [
        sys.executable, "-m", "notebook_agent.stub_child",
        "--port", str(port),
        "--token-file", token_file,
    ]


def child_env(extra: dict | None = None) -> dict:
    """子进程环境：遥测默认关（方案 §③：ANONYMIZED_TELEMETRY=false；
    pin __main__.py L380 是环境变量，不是 config.toml 项，B1-8 已核）。
    另把本包的父目录写进 PYTHONPATH，保证 stub 子进程
    （python -m notebook_agent.stub_child）在任何工作目录下都能 import。"""
    env = dict(os.environ)
    env["ANONYMIZED_TELEMETRY"] = "false"
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    old = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = pkg_parent + (os.pathsep + old if old else "")
    if extra:
        env.update(extra)
    return env

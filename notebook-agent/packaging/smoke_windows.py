"""Windows 打包冒烟（B1-12）—— 对照 run_smoke.sh 的 14 项，urllib 实现。

跑法（Windows runner / 真机 Windows）：
  python packaging/smoke_windows.py --exe dist\\notebook-agent.exe
      [--results packaging/results/b1-12-windows-smoke.md]
不用 exe 时（本机 Windows 上验骨架逻辑）：
  python packaging/smoke_windows.py --module

Linux 沙箱上也能跑 --module（验脚本本身，不验 exe）：
  python3 packaging/smoke_windows.py --module
子进程是 stub（不执行真实桌面操作）；--child-exe 指
windows-mcp.exe 时才走真实桌面线，那是 B2 的活。

14 项：token 生成（43 字符）/ health / roots 无令牌 401 /
roots+list+read 有令牌 200 / write 落盘 / 根外写 403 /
tools/list 21 个工具含 Snapshot / 桌面线无令牌 401 /
杀子进程 → 监管器重启（日志有 restarted）且桌面线仍通 /
日志里无令牌原文 / seq 全局唯一且递增（B1-12）/
停服务后无残留子进程。任一项 FAIL 即 exit 1。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PORT = 18795
CHILD_PORT = 18080


def _req(method, url, token=None, body=None, timeout=10):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _find_stub_pids(child_port: int) -> list[int]:
    """找 stub 子进程的全部 PID：Windows 用 CIM 查命令行含 --stub-child
    的进程（与主进程同名 notebook-agent.exe，不能按镜像名杀）；
    Linux 用 pgrep -f。onefile 的 stub 也是 bootloader + Python 两层，
    两层的命令行里都有 stub 标记，都得找出来（只杀一层会漏另一层，
    另一层还占着 child_port，重启的新 stub 绑不上端口）。
    模式同时匹配两种写法：--module 的 stub_child 与打包 exe 的
    --stub-child。Windows 的 CIM 查询用正则 stub[-_]child（两种
    写法都命中；修前只写了 '--stub-child'，--module 的 stub 在
    Windows 上永远找不到——CI 第 8 跑 4 败的根因之一）。
    Windows 的 CIM 查询排除查询自身的 powershell
    （$PID：它的命令行里含查询文本本身，也会匹配上）。
    找不到返回 []。"""
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process | Where-Object { "
              "$_.CommandLine -match 'stub[-_]child' -and "
              "$_.ProcessId -ne $PID } | "
              "Select-Object -ExpandProperty ProcessId")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=15)
            return [int(line.strip()) for line in out.stdout.splitlines()
                    if line.strip().isdigit()]
        except (OSError, subprocess.TimeoutExpired):
            return []
    try:
        out = subprocess.run(["pgrep", "-f", f"stub[-_]child.*--port {child_port}"],
                             capture_output=True, text=True, timeout=10)
        return [int(line.strip()) for line in out.stdout.splitlines()
                if line.strip().isdigit()]
    except OSError:
        pass
    return []


def _find_service_pid(proc_pid: int) -> int | None:
    """找真正的服务进程：proc 的直接子进程里不是 stub 的那个。

    onefile exe 的结构：smoke 起的是 bootloader，真正的服务
    （main.py）是它的子进程（同名、同命令行）；stub 是服务的
    子进程（孙进程）。--module 模式下 proc 本身就是服务，没有
    符合条件的子进程，返回 None（调用方直接停 proc）。
    Windows 上 TerminateProcess 无法转发：杀 bootloader 杀不掉
    服务，服务不死 stub 就一直活着——CI 运行 #5 第 14 项就是
    这么败的（pid=6992）；必须停服务进程本身，stub 再靠
    supervisor 的 JobObject（KILL_ON_JOB_CLOSE）回收。"""
    if sys.platform == "win32":
        # 排除两种 stub 写法：stub_child（--module）与 --stub-child
        #（打包 exe）。修前只排除了 'stub-child'，--module 的 stub
        # 不会被滤掉——CI 第 8 跑里 test_stub_child_is_filtered_out
        # 的 assertIsNone 在 _find_stub_pids 修好后会在这里再败一次。
        # 另外补上 -ne $PID：查询自身的 powershell 也是调用方的子
        # 进程；旧写法里它的命令行含字面 'stub-child'，被 -notmatch
        # 顺带滤掉了，新正则 stub[-_]child 匹配不上字面文本
        # 'stub[-_]child'（[ 不在 [-_] 里），必须显式排除。
        ps = ("Get-CimInstance Win32_Process | Where-Object { "
              "$_.ParentProcessId -eq %d -and "
              "$_.CommandLine -notmatch 'stub[-_]child' -and "
              "$_.ProcessId -ne $PID } | "
              "Select-Object -ExpandProperty ProcessId" % proc_pid)
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=15)
            for line in out.stdout.splitlines():
                line = line.strip()
                if line.isdigit():
                    return int(line)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return None
    try:
        out = subprocess.run(["pgrep", "-P", str(proc_pid)],
                             capture_output=True, text=True, timeout=10)
        for line in out.stdout.splitlines():
            line = line.strip()
            if not line.isdigit():
                continue
            pid = int(line)
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmdline = f.read().decode("utf-8", "replace")
            except OSError:
                continue
            if "stub_child" in cmdline or "--stub-child" in cmdline:
                continue
            return pid
    except OSError:
        pass
    return None


def _terminate_service_pid(pid: int) -> None:
    """停服务进程：Windows 上 taskkill /F（硬杀，stub 靠 JobObject
    回收）；Linux 上 SIGTERM（服务优雅停机，supervisor 的 killpg
    回收 stub）。杀不掉（进程已死）不抛错。"""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=15)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def _kill_pid(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=15)
    else:
        os.kill(pid, signal.SIGKILL)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="smoke_windows")
    ap.add_argument("--exe", default=None, help="打包好的 notebook-agent.exe")
    ap.add_argument("--module", action="store_true",
                    help="不用 exe，跑 python -m notebook_agent.main（验脚本本身）")
    ap.add_argument("--base-dir", default=None)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--child-port", type=int, default=CHILD_PORT)
    ap.add_argument("--results", default=None, help="写结果 markdown 的路径")
    args = ap.parse_args(argv)
    if args.exe is None and not args.module:
        ap.error("--exe 或 --module 二选一")

    base_dir = args.base_dir or tempfile.mkdtemp(prefix="b1-12-smoke-")
    os.makedirs(os.path.join(base_dir, "roots", "demo"), exist_ok=True)
    # 二进制写：文本模式在 Windows 上会把 \n 写成 \r\n，raw=1 读回
    # 是原样字节，就对不上 b"hello smoke\n"（与 guide 种子文件同款问题）。
    with open(os.path.join(base_dir, "roots", "demo", "hello.txt"), "wb") as f:
        f.write(b"hello smoke\n")
    config = {"profile": "development", "port": args.port,
              "child_port": args.child_port,
              "token_file": os.path.join(base_dir, "token"),
              "log_file": os.path.join(base_dir, "audit.log"),
              "allowlist": ["127.0.0.1/32"],
              "roots": {"demo": {"path": os.path.join(base_dir, "roots", "demo"),
                                 "read": True, "write": True}}}
    with open(os.path.join(base_dir, "config.json"), "w") as f:
        json.dump(config, f)
    log_path = os.path.join(base_dir, "server.log")
    log_f = open(log_path, "w", encoding="utf-8")

    if args.module:
        env = dict(os.environ)
        pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = pkg_parent + (os.pathsep + env.get("PYTHONPATH", "")
                                          if env.get("PYTHONPATH") else "")
        cmd = [sys.executable, "-m", "notebook_agent.main",
               "--config", os.path.join(base_dir, "config.json"),
               "--base-dir", base_dir]
    else:
        env = None
        cmd = [os.path.abspath(args.exe),
               "--config", os.path.join(base_dir, "config.json"),
               "--base-dir", base_dir]
    proc = subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT,
                            env=env)
    base = f"http://127.0.0.1:{args.port}"
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" -> {detail}" if detail else ""))

    def wait_for(fn, timeout=10.0, step=0.1):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = fn()
            if value is not None:
                return value
            time.sleep(step)
        return None

    try:
        # 1. token 生成（43 字符）
        def _token():
            p = os.path.join(base_dir, "token")
            if os.path.exists(p):
                with open(p) as f:
                    return f.read().strip()
            return None
        token = wait_for(_token)
        check("token generated", bool(token) and len(token) == 43,
              f"{len(token) if token else 0} chars")

        # 2. health 免鉴权
        def _health():
            try:
                code, body = _req("GET", base + "/api/health", timeout=2)
                return body if code == 200 else None
            except OSError:
                return None
        body = wait_for(_health)
        check("health no-auth", body == b'{"status": "ok"}',
              (body or b"").decode("utf-8", "replace"))

        if not token:
            print("no token, aborting remaining checks")
        else:
            # 3. roots 无令牌 401
            code, _ = _req("GET", base + "/agent/v1/roots")
            check("roots without token -> 401", code == 401, str(code))
            # 4. roots 有令牌 200
            code, _ = _req("GET", base + "/agent/v1/roots", token=token)
            check("roots with token -> 200", code == 200, str(code))
            # 5. list
            code, body = _req("GET", base + "/agent/v1/list?root=demo&path=",
                              token=token)
            check("list demo -> hello.txt", code == 200
                  and b"hello.txt" in body, body.decode("utf-8", "replace")[:200])
            # 6. read（文件内容是 "hello smoke\n"，按写进去的原样断言）
            code, body = _req("GET", base + "/agent/v1/read?root=demo&path=hello.txt&raw=1",
                              token=token)
            check("read hello.txt -> content", code == 200
                  and body == b"hello smoke\n", body.decode("utf-8", "replace")[:100])
            # 7. write + 落盘
            code, _ = _req("POST", base + "/agent/v1/write", token=token,
                           body={"root": "demo", "path": "w.txt",
                                 "content": "smoke-write"})
            on_disk = ""
            p = os.path.join(base_dir, "roots", "demo", "w.txt")
            if os.path.exists(p):
                with open(p) as f:
                    on_disk = f.read()
            check("write w.txt -> disk", code == 200 and on_disk == "smoke-write",
                  f"code={code} disk={on_disk!r}")
            # 8. 根外写 403
            code, _ = _req("POST", base + "/agent/v1/write", token=token,
                           body={"root": "demo", "path": "../escape.txt",
                                 "content": "x"})
            check("write ../escape.txt -> 403", code == 403, str(code))
            # 9. tools/list 21 个工具含 Snapshot
            code, body = _req("POST", base + "/desktop/mcp", token=token,
                              body={"jsonrpc": "2.0", "id": 1,
                                    "method": "tools/list", "params": {}})
            n = -1
            has_snapshot = False
            if code == 200:
                try:
                    tools = json.loads(body)["result"]["tools"]
                    n = len(tools)
                    has_snapshot = any(t["name"] == "Snapshot" for t in tools)
                except (ValueError, KeyError):
                    pass
            check("desktop tools/list -> 21 tools", code == 200 and n == 21,
                  f"code={code} n={n}")
            check("tools/list contains Snapshot", has_snapshot)
            # 10. 桌面线无令牌 401
            code, _ = _req("POST", base + "/desktop/mcp",
                           body={"jsonrpc": "2.0", "id": 1,
                                 "method": "tools/list", "params": {}})
            check("desktop without token -> 401", code == 401, str(code))
            # 11. 杀子进程 → 监管器重启 + 桌面线仍通
            # stub 是两层（bootloader + Python），两层都杀干净再等重启，
            # 否则活着的那层还占着 child_port，新 stub 绑不上端口。
            stub_pids = _find_stub_pids(args.child_port)
            if not stub_pids:
                check("child killed -> supervisor restarted", False,
                      "stub child pid not found")
            else:
                for pid in stub_pids:
                    _kill_pid(pid)
                time.sleep(4)
                log_text = ""
                apath = os.path.join(base_dir, "audit.log")
                if os.path.exists(apath):
                    with open(apath, encoding="utf-8") as f:
                        log_text = f.read()
                check("child killed -> supervisor restarted",
                      "restarted" in log_text,
                      "restarted in audit.log" if "restarted" in log_text
                      else "no restart in audit log")
                code, _ = _req("POST", base + "/desktop/mcp", token=token,
                               body={"jsonrpc": "2.0", "id": 1,
                                     "method": "tools/list", "params": {}})
                check("desktop line works after restart", code == 200, str(code))
            # 12. 日志里无令牌原文
            log_text = ""
            apath = os.path.join(base_dir, "audit.log")
            if os.path.exists(apath):
                with open(apath, encoding="utf-8") as f:
                    log_text = f.read()
            check("token not in audit log", token not in log_text)
            # 13. seq 全局唯一且递增（B1-12）
            seqs = []
            for ln in log_text.splitlines():
                try:
                    row = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(row.get("seq"), int):
                    seqs.append(row["seq"])
            check("seq unique and increasing",
                  len(seqs) == len(set(seqs))
                  and seqs == sorted(seqs) and len(seqs) > 0,
                  f"{len(seqs)} entries, seq {seqs[:3]}...{seqs[-3:] if seqs else []}")
    finally:
        # 14. 停服务后无残留子进程
        # 停的是真正的服务进程，不是 bootloader（onefile 结构，见
        # _find_service_pid）：--exe 模式下 proc 是 bootloader，服务
        # 是它的子进程；--module 模式下 proc 本身就是服务。
        # Windows 上 TerminateProcess 无法转发，杀 bootloader 杀不掉
        # 服务（CI 运行 #5 的败因）；服务硬杀后 stub 靠 supervisor
        # 的 JobObject（KILL_ON_JOB_CLOSE）回收。Linux 上 SIGTERM
        # 走服务优雅停机（handle.stop() → killpg）。
        target = _find_service_pid(proc.pid)
        if target is not None:
            _terminate_service_pid(target)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        time.sleep(1)
        leftover = _find_stub_pids(args.child_port)
        check("no leftover stub child after stop", not leftover,
              f"pid={leftover}" if leftover else "")
        log_f.close()

    passed = sum(1 for _, ok, _ in results if ok)
    failed = len(results) - passed
    print("---")
    print(f"smoke: {passed} passed, {failed} failed")
    if args.results:
        os.makedirs(os.path.dirname(args.results) or ".", exist_ok=True)
        with open(args.results, "w", encoding="utf-8") as f:
            f.write("# B1-12 Windows smoke 结果\n\n")
            f.write(f"- exe: {args.exe or '(module mode)'}\n")
            f.write(f"- base_dir: {base_dir}\n")
            f.write(f"- 结果：{passed} 通过 / {failed} 失败\n\n")
            for name, ok, detail in results:
                f.write(f"- [{'x' if ok else ' '}] {name}"
                        + (f" — {detail}" if detail else "") + "\n")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

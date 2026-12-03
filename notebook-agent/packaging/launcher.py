"""PyInstaller 入口（打包用；沙箱里不用本文件，直接 python -m notebook_agent.main）。

双用途：
  - 默认：跑主进程（notebook_agent.main）。
  - 带 --stub-child：跑 stub 子进程（stub_child.main）——frozen exe
    不能 `python -m`，packaging smoke 用本旗标起 stub 验桌面线。
    出货时子进程是 windows-mcp.exe（--child-exe），不用本旗标。
"""
import sys

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--stub-child":
        from notebook_agent.stub_child import main as stub_main

        sys.argv = [sys.argv[0]] + sys.argv[2:]
        stub_main()
    else:
        from notebook_agent.main import main

        raise SystemExit(main())

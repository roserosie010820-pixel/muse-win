"""PyInstaller 入口（打包用；沙箱里不用本文件，直接 python -m notebook_agent.main）。

双用途：
  - 默认：跑主进程（notebook_agent.main）。
  - 带 --stub-child：跑 stub 子进程（stub_child.main）——frozen exe
    不能 `python -m`，packaging smoke 用本旗标起 stub 验桌面线。
    出货时子进程是 windows-mcp.exe（--child-exe），不用本旗标。
  - 带 --probe-frozen-imports（B2-6 新增）：跑冻结 import 探针
    （notebook_agent.probe_frozen_imports），逐项打印 comtypes /
    dxcam / pywin32 / Levenshtein / windows_mcp 的 import 结果后
    退出，不启动服务。探针是惰性 import（只在带旗标时才进），
    正常启动路径一行没动。
"""
import sys

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--probe-frozen-imports":
        # B2-6：冻结 exe 内逐项 import 探针。惰性 import，正常启动
        # 路径不受影响；探针本身不启动服务、不读写文件、不碰网络。
        from notebook_agent.probe_frozen_imports import main as probe_main

        raise SystemExit(probe_main())
    if len(sys.argv) > 1 and sys.argv[1] == "--stub-child":
        from notebook_agent.stub_child import main as stub_main

        sys.argv = [sys.argv[0]] + sys.argv[2:]
        stub_main()
    else:
        from notebook_agent.main import main

        raise SystemExit(main())

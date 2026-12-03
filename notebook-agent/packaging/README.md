# packaging/ —— Windows 打包与安装实测（B1-12）

## 文件

| 文件 | 干什么 |
|---|---|
| `launcher.py` | PyInstaller 入口：默认跑主进程；`--stub-child` 跑 stub 子进程（frozen exe 不能 `python -m`，smoke 用本旗标起 stub）。 |
| `notebook-agent.spec` | PyInstaller spec：onefile + `--collect-all notebook_agent`（B1-0 唯一通路）。 |
| `smoke_windows.py` | Windows 冒烟 14 项（对照 `run_smoke.sh`，urllib 实现；`--module` 模式可在 Linux 沙箱上验脚本本身）。 |
| `build-windows.yml` | GitHub Actions workflow：单测 → 打包 → 冒烟 → 安装计时 → 上传 Artifacts。 |
| `results/` | 跑完的结果文件落这里（smoke md + timing txt），目前是空的——没跑过。 |

## 怎么跑 Windows 实测（B2 / 发布库建好后）

1. 把 `build-windows.yml` 拷进发布库的 `.github/workflows/`（发布库是 B2 在他 GitHub 上建的那个，本单不建库、不推代码）。
2. Actions 里手动触发（workflow_dispatch），等跑完。
3. 下 Artifacts 里的 `b1-12-windows-results`：`b1-12-windows-smoke.md`（14 项）+ `b1-12-windows-timing.txt`（安装各步耗时）+ `notebook-agent.exe`。
4. 14 项全过 + 计时表有数，才算“Windows 上验证过”；把数字贴进 B1-12 交回。

本机 Windows 上手动跑（不用 Actions）：

```powershell
pyinstaller packaging/notebook-agent.spec --noconfirm --distpath dist --workpath build
python packaging/smoke_windows.py --exe dist/notebook-agent.exe --results packaging/results/b1-12-windows-smoke.md
python -m notebook_agent.installer timing --install-dir $env:TEMP\b1-12-install-test --payload dist/notebook-agent.exe
```

注意：本机手动跑安装计时时不要加 `--skip-tailscale-check`（那是 CI 专用）；没装 Tailscale 时 timing 会在第 1 步停住并报引导，这是对的——先装 Tailscale 再跑。

## 当前状态（B1-12 交回时）

**未在 Windows 上验证**：本单只准备了打包与实测的全部文件，Linux 沙箱上跑通了单测（73+ 新增）+ 冒烟（`run_smoke.sh`）+ 安装计时（dry-run）；Windows runner 实测须等发布库建好、workflow 推上去跑一轮，见交回“Windows 验证声明”一节。不许把本节写成“已验证”。

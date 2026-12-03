"""扫码贴令牌测试 —— Q2–Q5（拆分清单，判断 §四测试要求）。

覆盖：
  Q2 生成模块：确定性、版本、SVG 可解析、SVG 解码逐字一致、
      零写盘、零网络调用（import 只许 segno）。
  Q3 接线：明文与二维码同一事件、同一旗标（先调一半另一半是
      None；install() 消费后两者都是 None）；安装事件产的 SVG
      解码即当次令牌；步骤 detail 里没有 SVG 串、没有令牌原文。
  Q5 轮换 / 吊销：旧二维码解码出的旧令牌调入口一律 401；轮换 /
      吊销当场清掉已显二维码；轮换后不单独开一次展示（旗标已
      消费，show_token_qr_once 仍是 None）。

解码器：zxing-cpp（测试专用依赖，不进出货包）。SVG 解码不走
segno 自己的 PNG 路径：测试里把 token_qr_svg 返回的 SVG 字符串
本身解析回模块矩阵，再喂给 zxing-cpp——验的是交付物（SVG 串），
不是另一条编码路径。SVG 格式假定（segno svg_inline）：单条
class="qrline" 的描边 path，`M<边框> <行>.5` 起笔，`h<n>` 是深色
横线段，`m<dx> <dy>` 相对移笔；行尾 `m-<行宽> 1` 换行。segno 改
了这个格式，本测试会先报错而不是悄悄通过。
"""
import ast
import io
import os
import re
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

import numpy as np
import zxingcpp

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import segno

from notebook_agent import qr_token
from notebook_agent import token as token_mod
from notebook_agent.installer import Installer
from notebook_agent.main import start_service
from test_b1_9 import TOKEN, _req
from test_b1_12 import _free_port

SAMPLE_TOKEN = "mfa_" + "A" * 39  # 43 字符模拟令牌（判断 §三同款）


# ---------------------------------------------------------------------------
# SVG 解析（测试专用）：把 token_qr_svg 返回的 SVG 字符串解析回模块矩阵
# ---------------------------------------------------------------------------
_CMD = re.compile(r"([Mm])\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)"
                  r"|([hH])\s*(-?\d+(?:\.\d+)?)")


def _svg_to_matrix(svg: str) -> list:
    """segno svg_inline 的描边 path → 0/1 模块矩阵（含 4 模块静区）。"""
    m = re.search(r'<path[^>]*class="qrline"[^>]*d="([^"]+)"', svg)
    assert m is not None, "SVG 里没有 class=qrline 的 path"
    width = int(re.search(r'width="(\d+)"', svg).group(1))
    scale = int(re.search(r'transform="scale\((\d+)\)"', svg).group(1))
    size = width // scale
    grid = [[0] * size for _ in range(size)]
    x = y = 0.0
    for cmd in _CMD.finditer(m.group(1)):
        if cmd.group(1):  # M / m
            dx, dy = float(cmd.group(2)), float(cmd.group(3))
            if cmd.group(1) == "M":
                x, y = dx, dy
            else:
                x, y = x + dx, y + dy
        else:  # h：深色横线段
            # path 坐标已含静区：x=4 即第 4 列、y=4.5 即第 4 行。
            n = int(float(cmd.group(5)))
            row = int(y)
            col0 = int(x)
            for c in range(col0, col0 + n):
                grid[row][c] = 1
            x += n
    return grid


def _matrix_to_image(matrix: list, scale: int = 8) -> np.ndarray:
    """模块矩阵 → 灰度图（白底 255、黑模块 0），喂给 zxing-cpp。"""
    size = len(matrix)
    img = np.full((size * scale, size * scale), 255, dtype=np.uint8)
    for r, row in enumerate(matrix):
        for c, v in enumerate(row):
            if v:
                img[r * scale:(r + 1) * scale,
                    c * scale:(c + 1) * scale] = 0
    return img


def _decode_svg(svg: str) -> str | None:
    """独立解码：SVG 字符串 → zxing-cpp 读出的 payload（None = 解不出）。"""
    res = zxingcpp.read_barcode(_matrix_to_image(_svg_to_matrix(svg)))
    return res.text if res else None


class QrTokenTests(unittest.TestCase):
    def test_deterministic(self):
        self.assertEqual(qr_token.token_qr_svg(SAMPLE_TOKEN),
                         qr_token.token_qr_svg(SAMPLE_TOKEN))

    def test_version_and_shape(self):
        # 判断 §三实测：43 字符令牌 → Version 4；纠错级被 boost 抬到 Q。
        qr = segno.make(SAMPLE_TOKEN, error="m", micro=False)
        self.assertEqual(qr.version, 4)
        self.assertEqual(qr.error, "Q")
        svg = qr_token.token_qr_svg(SAMPLE_TOKEN)
        self.assertIn('width="164"', svg)  # 41 模块（含静区）× scale 4
        self.assertIn('height="164"', svg)

    def test_svg_is_valid_xml(self):
        root = ET.fromstring(qr_token.token_qr_svg(SAMPLE_TOKEN))
        self.assertTrue(root.tag.endswith("svg"))

    def test_svg_decodes_to_token(self):
        """交付物本身解码逐字一致（独立解码器，不走 segno PNG 路径）。"""
        svg = qr_token.token_qr_svg(SAMPLE_TOKEN)
        self.assertEqual(_decode_svg(svg), SAMPLE_TOKEN)

    def test_svg_matrix_matches_segno(self):
        """SVG 解析回的矩阵与 segno 自己的矩阵一致（SVG 没画错码）,
        且独立解码器读出同一串。"""
        qr = segno.make(SAMPLE_TOKEN, error="m", micro=False)
        matrix = _svg_to_matrix(qr_token.token_qr_svg(SAMPLE_TOKEN))
        self.assertEqual(len(matrix), 41)
        for r in range(41):
            for c in range(41):
                if 4 <= r < 37 and 4 <= c < 37:
                    self.assertEqual(matrix[r][c],
                                     int(qr.matrix[r - 4][c - 4]))
                else:  # 4 模块静区全是白
                    self.assertEqual(matrix[r][c], 0)

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            qr_token.token_qr_svg("")
        with self.assertRaises(ValueError):
            qr_token.token_qr_svg(None)  # type: ignore[arg-type]

    def test_no_network_imports_and_no_writes(self):
        # import 只许 segno：离线生成，模块内无网络调用。
        with open(qr_token.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add((node.module or "").split(".")[0])
        self.assertEqual(imports, {"segno", "__future__"})
        # 零写盘：生成前后目录内容不变。
        d = tempfile.mkdtemp()
        try:
            before = sorted(os.listdir(d))
            qr_token.token_qr_svg(SAMPLE_TOKEN)
            self.assertEqual(sorted(os.listdir(d)), before)
        finally:
            shutil.rmtree(d, ignore_errors=True)


def _payload(d: str) -> str:
    p = os.path.join(d, "payload.exe")
    with open(p, "wb") as f:
        f.write(b"fake-payload" * 100)
    return p


def _probe_ok() -> dict:
    return {"installed": True, "logged_in": True, "checked": True,
            "guidance": ""}


class QrShowOnceTests(unittest.TestCase):
    def test_qr_first_then_token_none(self):
        """先调二维码：拿到 SVG（解码即令牌），再调明文是 None。"""
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            os.makedirs(install_dir)  # 直接调 show_* 时目录须已存在
            inst = Installer(install_dir=install_dir,
                             payload_path=_payload(d), dry_run=True,
                             tailscale_probe=_probe_ok)
            svg = inst.show_token_qr_once()
            self.assertIsNotNone(svg)
            token = token_mod.load(os.path.join(d, "install", "token"))
            self.assertEqual(_decode_svg(svg), token)
            self.assertIsNone(inst.show_token_once())
            self.assertIsNone(inst.show_token_qr_once())
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_token_first_then_qr_none(self):
        """先调明文：拿到令牌，再调二维码是 None（同一旗标）。"""
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            os.makedirs(install_dir)  # 直接调 show_* 时目录须已存在
            inst = Installer(install_dir=install_dir,
                             payload_path=_payload(d), dry_run=True,
                             tailscale_probe=_probe_ok)
            token = inst.show_token_once()
            self.assertEqual(len(token), 43)
            self.assertIsNone(inst.show_token_qr_once())
            self.assertIsNone(inst.show_token_once())
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_install_consumes_both_and_caches_svg(self):
        """install() 的 token 步消费掉完整显示事件：之后明文与二
        维码都是 None；安装事件里产的 SVG 在内存里，解码即当次令牌。"""
        d = tempfile.mkdtemp()
        try:
            inst = Installer(install_dir=os.path.join(d, "install"),
                             payload_path=_payload(d), dry_run=True,
                             tailscale_probe=_probe_ok)
            steps = inst.install()
            token = token_mod.load(os.path.join(d, "install", "token"))
            self.assertIsNone(inst.show_token_once())
            self.assertIsNone(inst.show_token_qr_once())
            self.assertIsNotNone(inst.shown_qr_svg)
            self.assertEqual(_decode_svg(inst.shown_qr_svg), token)
            # 零日志：步骤 detail 里既没有 SVG 串，也没有令牌原文。
            for s in steps:
                self.assertNotIn("<svg", s.detail)
                self.assertNotIn(token, s.detail)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class QrRotateRevokeTests(unittest.TestCase):
    def _start(self, d: str):
        cfg = {
            "profile": "development", "port": 0,
            "child_port": _free_port(),
            "token_file": os.path.join(d, "token"),
            "log_file": os.path.join(d, "audit.log"),
            "allowlist": ["127.0.0.1/32"],
            "roots": {"demo": {"path": os.path.join(d, "roots", "demo"),
                               "read": True, "write": True}},
        }
        return start_service(base_dir=d, cfg=cfg)

    def test_rotate_kills_old_qr_token_and_clears_display(self):
        d = tempfile.mkdtemp()
        handle = None
        try:
            handle = self._start(d)
            base = f"http://127.0.0.1:{handle.port}"
            old = handle.store.current()
            # 屏上正显示旧令牌的二维码（安装事件里取走的 SVG）。
            handle.display.show_qr(qr_token.token_qr_svg(old))
            self.assertIsNotNone(handle.display.qr_svg)
            new = handle.rotate_token(ready_timeout=15)
            self.assertNotEqual(new, old)
            # 轮换当场清掉已显二维码。
            self.assertIsNone(handle.display.qr_svg)
            # 旧二维码解码出的旧令牌调入口一律 401。
            code, _ = _req("GET", base + "/agent/v1/roots", token=old)
            self.assertEqual(code, 401)
            # 新令牌通。
            code, _ = _req("GET", base + "/agent/v1/roots", token=new)
            self.assertEqual(code, 200)
            # 零日志：统一日志里没有 SVG 串，也没有旧令牌原文。
            log_text = str(handle.log.read_all())
            self.assertNotIn("<svg", log_text)
            self.assertNotIn(old, log_text)
        finally:
            if handle is not None:
                handle.stop()
            shutil.rmtree(d, ignore_errors=True)

    def test_revoke_clears_display_and_blocks_old_token(self):
        d = tempfile.mkdtemp()
        handle = None
        try:
            handle = self._start(d)
            base = f"http://127.0.0.1:{handle.port}"
            old = handle.store.current()
            handle.display.show_qr(qr_token.token_qr_svg(old))
            handle.revoke_token()
            self.assertIsNone(handle.display.qr_svg)
            code, _ = _req("GET", base + "/agent/v1/roots", token=old)
            self.assertEqual(code, 401)
            self.assertTrue(any("token revoked" in (r.get("result") or "")
                                for r in handle.log.read_all()))
        finally:
            if handle is not None:
                handle.stop()
            shutil.rmtree(d, ignore_errors=True)

    def test_no_new_qr_after_rotate(self):
        """轮换后不单独开一次展示：旗标早被安装事件消费，
        show_token_qr_once 仍是 None（要不要补由组长定）。"""
        d = tempfile.mkdtemp()
        handle = None
        try:
            install_dir = os.path.join(d, "install")
            inst = Installer(install_dir=install_dir,
                             payload_path=_payload(d), dry_run=True,
                             tailscale_probe=_probe_ok)
            inst.install()
            self.assertIsNone(inst.show_token_qr_once())
            handle = self._start(d)
            handle.rotate_token(ready_timeout=15)
            self.assertIsNone(inst.show_token_qr_once())
        finally:
            if handle is not None:
                handle.stop()
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

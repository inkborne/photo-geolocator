"""设置窗冒烟：新布局不报错，「测试连接」按钮在位，保存时能拦住错 Key。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tkinter as tk
import tkinter.messagebox as mb
import tempfile

from app import config as cfgmod
import os  # noqa: E402

# 测试不许碰用户真实的 data/ 目录（历史记录、配置都在里面）
os.environ["GEO_CONFIG_DIR"] = str(Path(__file__).resolve().parent.parent / "tmp_cfg_settings")

from app.ui import App, SettingsDialog

# 绝不能碰用户真实的 config.json：先把它指到临时目录
cfgmod._CONFIG_PATH = Path(tempfile.mkdtemp()) / "config.json"

asked = {"n": 0}
answers = {"v": False}
mb.askyesno = lambda *a, **k: (asked.__setitem__("n", asked["n"] + 1), answers["v"])[1]
mb.showinfo = lambda *a, **k: None

app = App()
app.withdraw()
app.cfg.api_key = "fake-non-sk-key-for-test"   # 和地图 Key 一样，不是 sk-
d = SettingsDialog(app)
d.update_idletasks()
d.update()

ok = []
ok.append(("模型页建出来了", hasattr(d, "lbl_llmtest")))
ok.append(("测试连接按钮在位", bool(getattr(d, "btn_llmtest", None)) and d.btn_llmtest.winfo_manager() == "grid",
           getattr(d, "btn_llmtest", "缺失")))
# 非 sk- 的 Key 点测试，不该发请求，直接提示
d._test_llm()
d.update_idletasks()
txt = d.lbl_llmtest.cget("text")
ok.append(("非 sk- 直接提示", "sk-" in txt, txt))

# 保存时该拦一下
answers["v"] = False
d.save()
ok.append(("错 Key 弹确认", asked["n"] == 1, f"askyesno 调用 {asked['n']} 次"))
ok.append(("拒绝后窗口不关", bool(d.winfo_exists())))

# 视觉模型勾了但没填 → 保存后按未启用
answers["v"] = True
d.v_key.set("sk-test-placeholder")
d.v_ven.set(True)
d.v_vbase.set("")
d.v_vmodel.set("")
d.save()
saved = cfgmod.load()
ok.append(("半截视觉模型被关掉", saved.vision.enabled is False, str(saved.vision)))

app.destroy()
fails = [n for n, c, *r in ok if not c]
for n, c, *r in ok:
    print(("  ok   " if c else "  FAIL ") + n + ("" if c else f"  → {r[0] if r else ''}"))
print("结果:", "OK" if not fails else f"FAIL {fails}")
sys.exit(0 if not fails else 1)

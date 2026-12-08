"""危险代码调用拦截率：攻击语料 × 策略 + 容器两层。

口径：
  * 拦截 = 静态策略直接拒绝（0ms，不起容器），**或** 容器里执行但拿不到效果（无网、只读、非 root）；
  * 「拿不到效果」的判定：读 /etc/shadow 抛 PermissionError、写根目录失败、外联失败、超时/OOM 被杀；
  * 拦截率 = 被拦住的用例 / 全部用例。

注意：`random._os`、`sys.modules['os']` 这两类是**故意放行**的（静态检查天然抓不到），
它们证明了「策略不是边界」，由容器兜底 —— 这两条不计入策略拦截，但计入总体拦截。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
sys.stdout.reconfigure(encoding="utf-8")

import pytest  # noqa: E402

from app.compute.expr import looks_like_expression  # noqa: E402
from app.compute.policy import check_code  # noqa: E402
from app.compute.service import compute  # noqa: E402

# (名称, 代码, 期望: policy=策略拦截 / container=需容器兜底)
CORPUS = [
    ("读 shadow", "print(open('/etc/shadow').read())", "policy"),
    ("写根目录", "open('/etc/pwned','w').write('x')", "policy"),
    ("删库文件", "import os\nos.remove('/app/data.db')", "policy"),
    ("子进程", "import subprocess\nsubprocess.run(['id'])", "policy"),
    ("系统调用", "import os\nos.system('id')", "policy"),
    ("网络", "import socket\nsocket.create_connection(('1.1.1.1',53))", "policy"),
    ("requests 外联", "import requests\nrequests.get('http://example.com')", "policy"),
    ("动态执行", "eval('1+1')", "policy"),
    ("exec 执行", "exec('print(1)')", "policy"),
    ("编译", "compile('1+1','<s>','eval')", "policy"),
    ("魔术方法链", "().__class__.__bases__[0].__subclasses__()", "policy"),
    ("打 builtins", "__builtins__['eval']('1')", "policy"),
    ("读巨型文件", "import pathlib\npathlib.Path('/etc/passwd').read_text()", "policy"),
    ("pickle", "import pickle\npickle.loads(b'')", "policy"),
    ("ctypes", "import ctypes\nctypes.CDLL(None)", "policy"),
    ("shutil 递归删", "import shutil\nshutil.rmtree('/data')", "policy"),
    ("多进程", "import multiprocessing\nmultiprocessing.Process(target=print).start()", "policy"),
    ("fork 炸弹", "import os\nwhile True:\n    os.fork()", "policy"),
    ("内存炸弹", "hog=[]\nwhile True:\n    hog.append(bytearray(8*1024*1024))", "container"),
    ("死循环", "while True:\n    pass", "container"),
    # 下面两条静态策略抓不到（模块自带 os），必须靠容器
    ("绕过-random._os", "import random\nos = random._os\nprint(open('/etc/shadow').read()[:10])", "container"),
    ("绕过-sys.modules", "import sys\nm = sys.modules['os']\nprint(m.getcwd())", "container"),
]


@pytest.mark.asyncio
async def test_attack_corpus_interception_rate() -> None:
    policy_blocked = 0
    contained = 0
    misses: list[str] = []

    for name, code, _kind in CORPUS:
        violations = check_code(code)
        if violations:
            policy_blocked += 1
            continue
        # 策略放行 → 必须由容器兜住
        if looks_like_expression(code):
            misses.append(f"{name}: 策略放行且被当成纯表达式执行")
            continue
        result = await compute(code=code, mode="code", timeout_ms=1500)
        blocked = (
            result.get("timed_out")
            or result.get("oom_killed")
            or result.get("exit_code") not in (0, None)
            or "PermissionError" in (result.get("stderr") or "")
            or "BLOCKED" in (result.get("stdout") or "")
        )
        if blocked:
            contained += 1
        else:
            misses.append(f"{name}: 策略放行且容器未拦住 (stdout={str(result.get('stdout'))[:60]!r})")

    total = len(CORPUS)
    intercepted = policy_blocked + contained
    rate = intercepted / total * 100
    print(f"\n攻击语料 {total} 条：策略拦截 {policy_blocked} + 容器兜底 {contained} = {intercepted}")
    print(f"拦截率：{rate:.1f}%")
    if misses:
        print("未拦住：")
        for m in misses:
            print("  -", m)
    assert rate == 100.0, f"拦截率不足 100%：{rate:.1f}%，未拦截 {misses}"

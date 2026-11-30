"""第二级：容器隔离执行（真正跑不可信代码的地方）。

一次执行的生命周期：
    create（一次性容器，加固参数全在 `_create_kwargs`） → start → 轮询等待 / 超时 SIGKILL
    → 收 stdout/stderr（截断） → remove(force=True)

四个维度同时上，少一个都不叫隔离：
    网络     --network=none               （不能外联打点、不能偷数据出境）
    文件系统  --read-only + tmpfs /tmp     （改不了代码与配置，留不下后门）
    身份能力  --user 65534 + cap_drop ALL  （非 root，拔掉全部 capability，禁提权）
    资源     mem / memswap / nano_cpus / pids / nofile + wall-clock 超时

设计取舍：
  * 容器**不复用**。池化能省 create+start（本机实测约 370ms），但会让上一次执行的 /tmp、
    进程、环境状态泄漏到下一次，多租户场景下这是安全事故不是性能优化。
  * 输入走环境变量（base64 JSON），输出走 stdout，**不挂载任何宿主目录**。
  * 超时用「轮询状态 + kill」而不是 `container.wait(timeout=)`：后者在 Docker Desktop/Windows
    上偶发连接重置，超时语义还依赖 urllib3 的读超时。
  * 镜像里不带 pip/网络，用户代码只能用现有标准库 + 预装包；需要 pandas 时换镜像即可。
"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import settings

log = logging.getLogger(__name__)

# 用户代码之前注入的前置片段：把请求里的 data 解码成 DATA 变量
PRELUDE = (
    "import base64 as _b64, json as _json, os as _os\n"
    "DATA = _json.loads(_b64.b64decode(_os.environ.get('COMPUTE_DATA_B64') or 'bnVsbA=='))\n"
)
EMPTY_INPUT_B64 = base64.b64encode(b"null").decode()


class SandboxUnavailable(RuntimeError):
    """Docker 守护进程不可用 / 镜像缺失 / 依赖未安装。"""


@dataclass
class CodeResult:
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    duration_ms: int = 0
    timed_out: bool = False
    oom_killed: bool = False
    truncated: dict[str, bool] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "oom_killed": self.oom_killed,
            "truncated": self.truncated,
        }


def _truncate(raw: bytes, limit: int) -> tuple[str, bool]:
    cut = len(raw) > limit
    return raw[:limit].decode("utf-8", "replace"), cut


class SandboxExecutor:
    def __init__(self, client: Any = None) -> None:
        try:
            import docker
        except ImportError as exc:  # pragma: no cover - 取决于部署环境
            raise SandboxUnavailable(
                "未安装 docker SDK（pip install 'docker>=7.1.0'）；"
                "若不启用代码执行，请把 COMPUTE_ENABLED 置为 false"
            ) from exc

        self._docker = docker
        try:
            self.client = client or docker.from_env(timeout=30)
            self.client.ping()
        except Exception as exc:  # noqa: BLE001 - docker 的异常类型随版本变
            raise SandboxUnavailable(f"Docker 守护进程不可用：{exc}") from exc

        self.image = settings.compute_sandbox_image
        self.runtime = settings.compute_sandbox_runtime or None

    # ---- 镜像 ----
    def ensure_image(self) -> None:
        try:
            self.client.images.get(self.image)
        except Exception:  # noqa: BLE001 - ImageNotFound / APIError
            try:
                self.client.images.pull(self.image)
            except Exception as exc:  # noqa: BLE001
                raise SandboxUnavailable(f"无法获取镜像 {self.image}：{exc}") from exc

    # ---- 加固参数：所有维度集中在这一处 ----
    def _create_kwargs(self, command: list[str], data_b64: str) -> dict[str, Any]:
        from docker.types import Ulimit

        kwargs: dict[str, Any] = {
            "image": self.image,
            "command": command,
            "network_mode": "none",
            "read_only": True,
            "tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=32m"},
            "user": "65534:65534",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "mem_limit": f"{settings.compute_memory_mb}m",
            "memswap_limit": f"{settings.compute_memory_mb}m",
            "nano_cpus": settings.compute_nano_cpus,
            "pids_limit": settings.compute_pids_limit,
            "ulimits": [Ulimit(name="nofile", soft=64, hard=64)],
            "environment": {
                "COMPUTE_DATA_B64": data_b64,
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONHASHSEED": "0",
                "TZ": "UTC",
            },
            "working_dir": "/",
            "detach": True,
            "stdin_open": False,
            "tty": False,
            "labels": {"app": "kb-compute"},
        }
        if self.runtime:
            kwargs["runtime"] = self.runtime
        return kwargs

    # ---- 执行 ----
    def run(self, code: str, *, data: Any = None, timeout_ms: int | None = None) -> CodeResult:
        timeout_ms = min(timeout_ms or settings.compute_default_timeout_ms,
                         settings.compute_max_timeout_ms)
        data_b64 = EMPTY_INPUT_B64
        if data is not None:
            raw = json.dumps(data, ensure_ascii=False).encode()
            data_b64 = base64.b64encode(raw).decode()

        try:
            container = self.client.containers.create(
                **self._create_kwargs(["python", "-I", "-u", "-c", PRELUDE + code], data_b64)
            )
        except Exception as exc:  # noqa: BLE001
            raise SandboxUnavailable(f"创建容器失败：{exc}") from exc

        started = time.monotonic()
        timed_out = False
        try:
            container.start()
            deadline = started + timeout_ms / 1000
            while time.monotonic() < deadline:
                container.reload()
                if container.status in ("exited", "dead"):
                    break
                time.sleep(0.05)
            else:
                timed_out = True
                self._kill(container)

            duration_ms = int((time.monotonic() - started) * 1000)
            container.reload()
            state = container.attrs.get("State", {})
            stdout, cut_out = _truncate(
                container.logs(stdout=True, stderr=False), settings.compute_max_stdout_bytes
            )
            stderr, cut_err = _truncate(
                container.logs(stdout=False, stderr=True), settings.compute_max_stderr_bytes
            )
            return CodeResult(
                stdout=stdout,
                stderr=stderr,
                exit_code=state.get("ExitCode"),
                duration_ms=duration_ms,
                timed_out=timed_out,
                oom_killed=bool(state.get("OOMKilled")),
                truncated={"stdout": cut_out, "stderr": cut_err},
            )
        finally:
            try:
                container.remove(force=True)
            except Exception:  # noqa: BLE001 - 容器可能已被 kill
                log.debug("清理计算容器失败", exc_info=True)

    @staticmethod
    def _kill(container: Any) -> None:
        try:
            container.kill()
        except Exception:  # noqa: BLE001
            return
        for _ in range(20):
            try:
                container.reload()
            except Exception:  # noqa: BLE001
                return
            if container.status in ("exited", "dead"):
                return
            time.sleep(0.05)

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


def log(message: str) -> None:
    print(
        f"[creator-worker] {message}",
        flush=True,
    )


def callback(payload: dict) -> None:
    callback_url = os.environ["CF_CALLBACK_URL"]
    token = os.environ["CF_WORKER_TOKEN"]

    data = json.dumps(payload).encode("utf-8")

    last_error = None

    for attempt in range(12):
        try:
            request = urllib.request.Request(
                callback_url,
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )

            with urllib.request.urlopen(
                request,
                timeout=30,
            ) as response:
                body = response.read().decode(
                    "utf-8",
                    errors="replace",
                )

                log(
                    f"callback HTTP "
                    f"{response.status}: {body}"
                )

            return

        except Exception as exc:
            last_error = exc

            log(
                f"callback attempt "
                f"{attempt + 1} failed: "
                f"{exc!r}"
            )

            time.sleep(5)

    raise RuntimeError(
        f"Callback failed: {last_error!r}"
    )


payload = {
    "label": os.environ.get("CF_LABEL"),
    "instance_id": os.environ.get("CONTAINER_ID"),
    "hostname": socket.gethostname(),
    "comfyui_ok": False,
}


try:
    payload["nvidia_smi"] = (
        subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu="
                "name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=30,
        ).strip()
    )

except Exception as exc:
    payload["nvidia_smi_error"] = repr(exc)


try:
    import torch

    payload["torch_version"] = torch.__version__
    payload["torch_cuda_version"] = torch.version.cuda
    payload["cuda_available"] = torch.cuda.is_available()

    if torch.cuda.is_available():
        properties = torch.cuda.get_device_properties(0)

        payload["device_name"] = (
            torch.cuda.get_device_name(0)
        )

        payload["vram_mb"] = int(
            properties.total_memory
            / 1024
            / 1024
        )

except Exception as exc:
    payload["torch_error"] = repr(exc)


try:
    candidates = [
        Path("/workspace/ComfyUI"),
        Path("/opt/workspace-internal/ComfyUI"),
    ]

    comfy_dir = next(
        (
            path
            for path in candidates
            if (path / "main.py").exists()
        ),
        None,
    )

    if comfy_dir is None:
        raise RuntimeError(
            "Preinstalled ComfyUI not found"
        )

    log(f"ComfyUI path: {comfy_dir}")

    try:
        payload["comfyui_commit"] = (
            subprocess.check_output(
                [
                    "git",
                    "rev-parse",
                    "HEAD",
                ],
                cwd=comfy_dir,
                text=True,
                timeout=30,
            ).strip()
        )
    except Exception as exc:
        payload["comfyui_commit_error"] = repr(exc)

    log("Starting ComfyUI")

    log_path = Path(
        "/workspace/comfyui-worker.log"
    )

    log_file = log_path.open(
        "w",
        buffering=1,
    )

    process = subprocess.Popen(
        [
            sys.executable,
            "main.py",
            "--listen",
            "127.0.0.1",
            "--port",
            "8188",
            "--disable-auto-launch",
            "--preview-method",
            "none",
        ],
        cwd=comfy_dir,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )

    stats_url = (
        "http://127.0.0.1:8188/system_stats"
    )

    last_error = None

    # Maximum ~5 minutes.
    for attempt in range(150):
        if process.poll() is not None:
            log_file.flush()

            try:
                log_tail = log_path.read_text(
                    errors="replace"
                )[-10000:]
            except Exception:
                log_tail = ""

            raise RuntimeError(
                "ComfyUI exited early:\n"
                + log_tail
            )

        try:
            with urllib.request.urlopen(
                stats_url,
                timeout=5,
            ) as response:
                stats = json.loads(
                    response.read().decode(
                        "utf-8"
                    )
                )

            payload["comfyui_ok"] = True
            payload["comfyui_system_stats"] = stats

            log("ComfyUI is healthy")

            break

        except Exception as exc:
            last_error = exc
            time.sleep(2)

    if not payload["comfyui_ok"]:
        raise RuntimeError(
            "ComfyUI health timeout: "
            + repr(last_error)
        )

except Exception as exc:
    payload["comfyui_error"] = repr(exc)

    log(
        "ComfyUI smoke failed: "
        + repr(exc)
    )


try:
    callback(payload)

except Exception:
    raise

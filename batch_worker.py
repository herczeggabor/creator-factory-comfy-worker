from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


VERSION = "0.3.0"
COMFY_URL = "http://127.0.0.1:8188"


def log(message: str) -> None:
    print(
        f"[batch-worker {VERSION}] {message}",
        flush=True,
    )


def env_required(name: str) -> str:
    value = os.environ.get(
        name,
        "",
    ).strip()

    if not value:
        raise RuntimeError(
            f"{name} is required"
        )

    return value


def http_json(
    url: str,
    *,
    method: str = "GET",
    data: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> Any:
    body = None

    if data is not None:
        body = json.dumps(
            data
        ).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers=headers or {},
    )

    try:
        with urllib.request.urlopen(
            request,
            timeout=timeout,
        ) as response:
            raw = response.read()

        if not raw:
            return {}

        return json.loads(
            raw.decode("utf-8")
        )

    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode(
            "utf-8",
            errors="replace",
        )

        raise RuntimeError(
            f"HTTP {exc.code} {url}: "
            f"{error_body}"
        ) from exc


def fetch_manifest() -> dict[str, Any]:
    url = env_required(
        "CF_BATCH_MANIFEST_URL"
    )

    log(
        "Downloading batch manifest"
    )

    manifest = http_json(
        url,
        timeout=60,
    )

    if not isinstance(
        manifest,
        dict,
    ):
        raise RuntimeError(
            "Manifest is not an object"
        )

    return manifest


def callback(payload: dict[str, Any]) -> None:
    callback_url = env_required(
        "CF_CALLBACK_URL"
    )

    token = env_required(
        "CF_WORKER_TOKEN"
    )

    body = json.dumps(
        payload
    ).encode("utf-8")

    last_error = None

    for attempt in range(12):
        try:
            request = urllib.request.Request(
                callback_url,
                data=body,
                method="POST",
                headers={
                    "Content-Type":
                        "application/json",
                    "Authorization":
                        f"Bearer {token}",
                },
            )

            with urllib.request.urlopen(
                request,
                timeout=30,
            ) as response:
                response_body = (
                    response.read().decode(
                        "utf-8",
                        errors="replace",
                    )
                )

                log(
                    "callback HTTP "
                    f"{response.status}: "
                    f"{response_body}"
                )

            return

        except Exception as exc:
            last_error = exc

            log(
                "callback attempt "
                f"{attempt + 1} failed: "
                f"{exc!r}"
            )

            time.sleep(5)

    raise RuntimeError(
        "Callback failed: "
        + repr(last_error)
    )


def download_verified(
    *,
    url: str,
    expected_sha256: str,
    destination: Path,
) -> dict[str, Any]:
    destination.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary = destination.with_suffix(
        destination.suffix + ".part"
    )

    temporary.unlink(
        missing_ok=True
    )

    expected_sha256 = (
        expected_sha256
        .strip()
        .lower()
    )

    if (
        len(expected_sha256) != 64
        or any(
            character
            not in "0123456789abcdef"
            for character in expected_sha256
        )
    ):
        raise RuntimeError(
            "Invalid expected SHA256 "
            f"for {destination.name}"
        )

    log(
        f"Downloading {destination.name}"
    )

    sha256 = hashlib.sha256()
    downloaded = 0
    next_report = 1024**3

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent":
                "creator-factory-batch-worker/"
                + VERSION,
        },
    )

    with urllib.request.urlopen(
        request,
        timeout=180,
    ) as response:
        with temporary.open(
            "wb"
        ) as output:
            while True:
                chunk = response.read(
                    8 * 1024 * 1024
                )

                if not chunk:
                    break

                output.write(
                    chunk
                )

                sha256.update(
                    chunk
                )

                downloaded += len(
                    chunk
                )

                if (
                    downloaded
                    >= next_report
                ):
                    log(
                        f"{destination.name}: "
                        f"{downloaded / 1024**3:.1f} GiB"
                    )

                    next_report += (
                        1024**3
                    )

    actual_sha256 = (
        sha256.hexdigest()
    )

    if (
        actual_sha256
        != expected_sha256
    ):
        temporary.unlink(
            missing_ok=True
        )

        raise RuntimeError(
            "SHA256 mismatch for "
            f"{destination.name}: "
            f"expected="
            f"{expected_sha256}, "
            f"actual="
            f"{actual_sha256}"
        )

    temporary.replace(
        destination
    )

    log(
        f"{destination.name}: "
        "SHA256 OK"
    )

    return {
        "filename":
            destination.name,
        "bytes":
            downloaded,
        "sha256":
            actual_sha256,
    }


def wait_for_comfy(
    process: subprocess.Popen,
    log_path: Path,
) -> dict[str, Any]:
    last_error = None

    for _ in range(180):
        if (
            process.poll()
            is not None
        ):
            try:
                tail = (
                    log_path
                    .read_text(
                        errors="replace"
                    )[-12000:]
                )
            except Exception:
                tail = ""

            raise RuntimeError(
                "ComfyUI exited early:\n"
                + tail
            )

        try:
            stats = http_json(
                COMFY_URL
                + "/system_stats",
                timeout=5,
            )

            if stats:
                return stats

        except Exception as exc:
            last_error = exc

        time.sleep(2)

    raise RuntimeError(
        "ComfyUI startup timeout: "
        + repr(last_error)
    )


def check_nodes() -> list[str]:
    required = [
        "UNETLoader",
        "CLIPLoader",
        "VAELoader",
        "CLIPTextEncode",
        "EmptyFlux2LatentImage",
        "RandomNoise",
        "KSamplerSelect",
        "Flux2Scheduler",
        "CFGGuider",
        "SamplerCustomAdvanced",
        "VAEDecode",
        "SaveImage",
    ]

    missing: list[str] = []

    for node in required:
        try:
            info = http_json(
                COMFY_URL
                + "/object_info/"
                + node,
                timeout=10,
            )

            if not info:
                missing.append(
                    node
                )

        except Exception:
            missing.append(
                node
            )

    if missing:
        raise RuntimeError(
            "Missing ComfyUI nodes: "
            + ", ".join(missing)
        )

    return required


def build_prompt(
    *,
    prompt_text: str,
    negative_prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    return {
        "1": {
            "class_type":
                "UNETLoader",
            "inputs": {
                "unet_name":
                    "flux-2-klein-9b-fp8.safetensors",
                "weight_dtype":
                    "default",
            },
        },

        "2": {
            "class_type":
                "CLIPLoader",
            "inputs": {
                "clip_name":
                    "qwen_3_8b_fp8mixed.safetensors",
                "type":
                    "flux2",
                "device":
                    "default",
            },
        },

        "3": {
            "class_type":
                "VAELoader",
            "inputs": {
                "vae_name":
                    "flux2-vae.safetensors",
            },
        },

        "4": {
            "class_type":
                "CLIPTextEncode",
            "inputs": {
                "clip": [
                    "2",
                    0,
                ],
                "text":
                    prompt_text,
            },
        },

        "5": {
            "class_type":
                "CLIPTextEncode",
            "inputs": {
                "clip": [
                    "2",
                    0,
                ],
                "text":
                    negative_prompt,
            },
        },

        "6": {
            "class_type":
                "EmptyFlux2LatentImage",
            "inputs": {
                "width":
                    width,
                "height":
                    height,
                "batch_size":
                    1,
            },
        },

        "7": {
            "class_type":
                "RandomNoise",
            "inputs": {
                "noise_seed":
                    seed,
            },
        },

        "8": {
            "class_type":
                "KSamplerSelect",
            "inputs": {
                "sampler_name":
                    "euler",
            },
        },

        "9": {
            "class_type":
                "Flux2Scheduler",
            "inputs": {
                "steps":
                    4,
                "width":
                    width,
                "height":
                    height,
            },
        },

        "10": {
            "class_type":
                "CFGGuider",
            "inputs": {
                "model": [
                    "1",
                    0,
                ],
                "positive": [
                    "4",
                    0,
                ],
                "negative": [
                    "5",
                    0,
                ],
                "cfg":
                    1.0,
            },
        },

        "11": {
            "class_type":
                "SamplerCustomAdvanced",
            "inputs": {
                "noise": [
                    "7",
                    0,
                ],
                "guider": [
                    "10",
                    0,
                ],
                "sampler": [
                    "8",
                    0,
                ],
                "sigmas": [
                    "9",
                    0,
                ],
                "latent_image": [
                    "6",
                    0,
                ],
            },
        },

        "12": {
            "class_type":
                "VAEDecode",
            "inputs": {
                "samples": [
                    "11",
                    0,
                ],
                "vae": [
                    "3",
                    0,
                ],
            },
        },

        "13": {
            "class_type":
                "SaveImage",
            "inputs": {
                "images": [
                    "12",
                    0,
                ],
                "filename_prefix":
                    filename_prefix,
            },
        },
    }


def run_prompt(
    prompt: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    response = http_json(
        COMFY_URL + "/prompt",
        method="POST",
        data={
            "prompt": prompt,
        },
        headers={
            "Content-Type":
                "application/json",
        },
        timeout=60,
    )

    prompt_id = response.get(
        "prompt_id"
    )

    if not prompt_id:
        raise RuntimeError(
            "ComfyUI returned no "
            f"prompt_id: {response}"
        )

    for _ in range(360):
        history = http_json(
            COMFY_URL
            + "/history/"
            + prompt_id,
            timeout=15,
        )

        entry = history.get(
            prompt_id
        )

        if entry:
            status = entry.get(
                "status",
                {},
            )

            if status.get(
                "completed"
            ):
                return (
                    prompt_id,
                    entry,
                )

            if (
                status.get(
                    "status_str"
                )
                == "error"
            ):
                raise RuntimeError(
                    "ComfyUI execution failed: "
                    + json.dumps(
                        entry
                    )[:10000]
                )

        time.sleep(2)

    raise RuntimeError(
        "ComfyUI generation timeout"
    )


def find_output(
    *,
    comfy_dir: Path,
    history: dict[str, Any],
) -> Path:
    outputs = history.get(
        "outputs",
        {},
    )

    node_output = outputs.get(
        "13",
        {},
    )

    images = node_output.get(
        "images",
        [],
    )

    if not images:
        raise RuntimeError(
            "SaveImage returned no image"
        )

    image = images[0]

    filename = image[
        "filename"
    ]

    subfolder = image.get(
        "subfolder",
        "",
    )

    output_path = (
        comfy_dir
        / "output"
        / subfolder
        / filename
    )

    if not output_path.is_file():
        raise RuntimeError(
            "Output file missing: "
            + str(output_path)
        )

    return output_path


def upload_output(
    *,
    path: Path,
    url: str,
) -> int:
    data = path.read_bytes()

    request = urllib.request.Request(
        url,
        data=data,
        method="PUT",
        headers={
            "Content-Type":
                "image/png",
        },
    )

    try:
        with urllib.request.urlopen(
            request,
            timeout=180,
        ) as response:
            response.read()

            if not (
                200
                <= response.status
                < 300
            ):
                raise RuntimeError(
                    "Output upload HTTP "
                    f"{response.status}"
                )

    except urllib.error.HTTPError as exc:
        error_body = (
            exc.read().decode(
                "utf-8",
                errors="replace",
            )
        )

        raise RuntimeError(
            "Output PUT failed: "
            f"HTTP {exc.code}: "
            f"{error_body}"
        ) from exc

    return len(data)


def validate_manifest(
    manifest: dict[str, Any],
) -> None:
    if manifest.get(
        "version"
    ) != 1:
        raise RuntimeError(
            "Unsupported manifest version"
        )

    models = manifest.get(
        "models"
    )

    if not isinstance(
        models,
        dict,
    ):
        raise RuntimeError(
            "Manifest models missing"
        )

    for key in [
        "flux",
        "qwen",
        "vae",
    ]:
        model = models.get(
            key
        )

        if not isinstance(
            model,
            dict,
        ):
            raise RuntimeError(
                f"Manifest model missing: {key}"
            )

        if not model.get(
            "url"
        ):
            raise RuntimeError(
                f"Model URL missing: {key}"
            )

        if not model.get(
            "sha256"
        ):
            raise RuntimeError(
                f"Model SHA256 missing: {key}"
            )

    items = manifest.get(
        "items"
    )

    if not isinstance(
        items,
        list,
    ):
        raise RuntimeError(
            "Manifest items missing"
        )

    if not (
        1
        <= len(items)
        <= 32
    ):
        raise RuntimeError(
            "Batch size must be 1..32"
        )

    for index, item in enumerate(
        items,
        start=1,
    ):
        if not isinstance(
            item,
            dict,
        ):
            raise RuntimeError(
                f"Item {index} invalid"
            )

        for required in [
            "asset_id",
            "prompt",
            "negative_prompt",
            "seed",
            "width",
            "height",
            "output_key",
            "output_put_url",
        ]:
            if required not in item:
                raise RuntimeError(
                    f"Item {index} missing "
                    f"{required}"
                )

        width = int(
            item["width"]
        )

        height = int(
            item["height"]
        )

        if (
            width % 16 != 0
            or height % 16 != 0
        ):
            raise RuntimeError(
                f"Item {index} dimensions "
                "must be divisible by 16"
            )


payload: dict[str, Any] = {
    "worker_version":
        VERSION,

    "label":
        os.environ.get(
            "CF_LABEL"
        ),

    "instance_id":
        os.environ.get(
            "CONTAINER_ID"
        ),

    "hostname":
        socket.gethostname(),

    "cuda_available":
        False,

    "comfyui_ok":
        False,

    "batch_ok":
        False,

    "completed_count":
        0,

    "failed_count":
        0,

    "results":
        [],
}


try:
    log(
        "Starting Creator Factory "
        "batch worker"
    )

    manifest = fetch_manifest()

    validate_manifest(
        manifest
    )

    payload["batch_id"] = (
        manifest.get(
            "batch_id"
        )
    )

    payload["persona_id"] = (
        manifest.get(
            "persona_id"
        )
    )

    payload["style_profile"] = (
        manifest.get(
            "style_profile"
        )
    )

    payload["requested_count"] = len(
        manifest["items"]
    )

    try:
        payload["nvidia_smi"] = (
            subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu="
                    "name,memory.total,"
                    "driver_version",
                    "--format="
                    "csv,noheader,nounits",
                ],
                text=True,
                timeout=30,
            ).strip()
        )

    except Exception as exc:
        payload[
            "nvidia_smi_error"
        ] = repr(exc)

    import torch

    payload["torch_version"] = (
        torch.__version__
    )

    payload[
        "torch_cuda_version"
    ] = torch.version.cuda

    payload["cuda_available"] = (
        torch.cuda.is_available()
    )

    if not payload[
        "cuda_available"
    ]:
        raise RuntimeError(
            "CUDA is not available"
        )

    payload["device_name"] = (
        torch.cuda.get_device_name(0)
    )

    payload["vram_mb"] = int(
        torch.cuda.get_device_properties(
            0
        ).total_memory
        / 1024
        / 1024
    )

    comfy_dir = Path(
        "/opt/workspace-internal/ComfyUI"
    )

    if not (
        comfy_dir / "main.py"
    ).is_file():
        raise RuntimeError(
            "ComfyUI installation missing"
        )

    models = manifest[
        "models"
    ]

    model_downloads = []

    model_downloads.append(
        download_verified(
            url=models[
                "flux"
            ]["url"],
            expected_sha256=models[
                "flux"
            ]["sha256"],
            destination=(
                comfy_dir
                / "models"
                / "diffusion_models"
                / "flux-2-klein-9b-fp8.safetensors"
            ),
        )
    )

    model_downloads.append(
        download_verified(
            url=models[
                "qwen"
            ]["url"],
            expected_sha256=models[
                "qwen"
            ]["sha256"],
            destination=(
                comfy_dir
                / "models"
                / "text_encoders"
                / "qwen_3_8b_fp8mixed.safetensors"
            ),
        )
    )

    model_downloads.append(
        download_verified(
            url=models[
                "vae"
            ]["url"],
            expected_sha256=models[
                "vae"
            ]["sha256"],
            destination=(
                comfy_dir
                / "models"
                / "vae"
                / "flux2-vae.safetensors"
            ),
        )
    )

    payload[
        "model_downloads"
    ] = model_downloads

    log_path = Path(
        "/workspace/"
        "comfyui-batch.log"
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

    payload[
        "comfyui_system_stats"
    ] = wait_for_comfy(
        process,
        log_path,
    )

    payload["comfyui_ok"] = True

    payload["nodes_checked"] = (
        check_nodes()
    )

    fail_fast = bool(
        manifest.get(
            "fail_fast",
            True,
        )
    )

    for position, item in enumerate(
        manifest["items"],
        start=1,
    ):
        asset_id = str(
            item["asset_id"]
        )

        result: dict[str, Any] = {
            "index":
                position,
            "asset_id":
                asset_id,
            "scene_id":
                item.get(
                    "scene_id"
                ),
            "title":
                item.get(
                    "title"
                ),
            "seed":
                int(
                    item["seed"]
                ),
            "width":
                int(
                    item["width"]
                ),
            "height":
                int(
                    item["height"]
                ),
            "output_key":
                item[
                    "output_key"
                ],
            "ok":
                False,
        }

        started = time.time()

        try:
            filename_prefix = (
                "creator_factory_batch_"
                f"{position:02d}_"
                + asset_id.replace(
                    "-",
                    "",
                )[:12]
            )

            prompt = build_prompt(
                prompt_text=(
                    item["prompt"]
                ),
                negative_prompt=(
                    item[
                        "negative_prompt"
                    ]
                ),
                width=result[
                    "width"
                ],
                height=result[
                    "height"
                ],
                seed=result[
                    "seed"
                ],
                filename_prefix=(
                    filename_prefix
                ),
            )

            log(
                f"Generating "
                f"{position}/"
                f"{len(manifest['items'])}: "
                f"{item.get('scene_id', '')}"
            )

            (
                prompt_id,
                history,
            ) = run_prompt(
                prompt
            )

            output_path = find_output(
                comfy_dir=comfy_dir,
                history=history,
            )

            output_bytes = (
                upload_output(
                    path=output_path,
                    url=item[
                        "output_put_url"
                    ],
                )
            )

            result[
                "prompt_id"
            ] = prompt_id

            result[
                "output_bytes"
            ] = output_bytes

            result[
                "generation_seconds"
            ] = round(
                time.time()
                - started,
                3,
            )

            result["ok"] = True

            payload[
                "completed_count"
            ] += 1

            log(
                f"Completed "
                f"{position}/"
                f"{len(manifest['items'])}"
            )

        except Exception as exc:
            result["error"] = repr(
                exc
            )

            result[
                "generation_seconds"
            ] = round(
                time.time()
                - started,
                3,
            )

            payload[
                "failed_count"
            ] += 1

            log(
                f"Item {position} failed: "
                f"{exc!r}"
            )

        payload["results"].append(
            result
        )

        if (
            not result["ok"]
            and fail_fast
        ):
            log(
                "Fail-fast enabled; "
                "stopping batch"
            )

            break

    payload["batch_ok"] = (
        payload[
            "completed_count"
        ]
        == payload[
            "requested_count"
        ]
        and payload[
            "failed_count"
        ]
        == 0
    )

    if payload[
        "batch_ok"
    ]:
        log(
            "Batch completed successfully"
        )

    else:
        log(
            "Batch completed with "
            "one or more failures"
        )

except Exception as exc:
    payload[
        "batch_error"
    ] = repr(exc)

    log(
        "Batch worker fatal error: "
        + repr(exc)
    )

    try:
        log_path = Path(
            "/workspace/"
            "comfyui-batch.log"
        )

        if log_path.is_file():
            payload[
                "comfyui_log_tail"
            ] = (
                log_path.read_text(
                    errors="replace"
                )[-12000:]
            )

    except Exception:
        pass


callback(
    payload
)

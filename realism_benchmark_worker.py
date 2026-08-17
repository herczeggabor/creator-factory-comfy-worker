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


VERSION = "0.8.0"
COMFY_URL = "http://127.0.0.1:8188"
MODE = "REALISM_RENDERER_GATE_V1"

MODEL_FILENAMES = {
    "distilled_9b": "flux-2-klein-9b-fp8.safetensors",
    "base_9b": "flux-2-klein-base-9b.safetensors",
    "qwen": "qwen_3_8b_fp8mixed.safetensors",
    "edit_vae": "full_encoder_small_decoder.safetensors",
}


def log(message: str) -> None:
    print(f"[realism-benchmark {VERSION}] {message}", flush=True)


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def http_json(
    url: str,
    *,
    method: str = "GET",
    data: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> Any:
    body = None if data is None else json.dumps(data).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers=headers or {},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
        return {} if not raw else json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {detail}") from exc


def progress(stage: str, **details: Any) -> None:
    url = os.environ.get("CF_PROGRESS_URL", "").strip()
    if not url:
        log(f"progress {stage}: CF_PROGRESS_URL unavailable")
        return

    token = os.environ.get("CF_WORKER_TOKEN", "").strip()
    payload = {
        "worker_version": VERSION,
        "label": os.environ.get("CF_LABEL", ""),
        "instance_id": os.environ.get("CONTAINER_ID"),
        "stage": stage,
        **details,
    }
    encoded = json.dumps(payload).encode("utf-8")

    for attempt in range(3):
        try:
            request = urllib.request.Request(
                url,
                data=encoded,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                response.read()
            log(f"progress: {stage}")
            return
        except Exception as exc:
            log(f"progress {stage} attempt {attempt + 1} failed: {exc!r}")
            time.sleep(2)

    log(f"progress {stage}: giving up")


def callback(payload: dict[str, Any]) -> None:
    url = required_env("CF_CALLBACK_URL")
    token = required_env("CF_WORKER_TOKEN")
    encoded = json.dumps(payload).encode("utf-8")
    last_error: Exception | None = None

    for attempt in range(12):
        try:
            request = urllib.request.Request(
                url,
                data=encoded,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                text = response.read().decode("utf-8", errors="replace")
                log(f"callback HTTP {response.status}: {text}")
            return
        except Exception as exc:
            last_error = exc
            log(f"callback attempt {attempt + 1} failed: {exc!r}")
            time.sleep(5)

    raise RuntimeError(f"Callback failed: {last_error!r}")


def fetch_manifest() -> dict[str, Any]:
    log("Downloading realism benchmark manifest")
    manifest = http_json(required_env("CF_CONTENT_MANIFEST_URL"), timeout=60)
    if not isinstance(manifest, dict):
        raise RuntimeError("Benchmark manifest is not an object")
    return manifest


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            chunk = source.read(16 * 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def download_verified(
    *,
    url: str,
    expected_sha256: str,
    expected_bytes: int,
    destination: Path,
    progress_name: str,
) -> dict[str, Any]:
    expected_sha256 = expected_sha256.strip().lower()
    expected_bytes = int(expected_bytes)

    if len(expected_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in expected_sha256
    ):
        raise RuntimeError(f"Invalid expected SHA256 for {destination.name}")
    if expected_bytes <= 0:
        raise RuntimeError(f"Invalid expected size for {destination.name}")

    destination.parent.mkdir(parents=True, exist_ok=True)

    if destination.is_file() and destination.stat().st_size == expected_bytes:
        progress(
            f"VERIFY_{progress_name}_EXISTING",
            filename=destination.name,
            downloaded_bytes=expected_bytes,
            total_bytes=expected_bytes,
        )
        existing_sha = hash_file(destination)
        if existing_sha == expected_sha256:
            log(f"{destination.name}: existing size + SHA256 OK")
            return {
                "filename": destination.name,
                "bytes": expected_bytes,
                "sha256": existing_sha,
                "reused": True,
                "http_requests": 0,
            }
        destination.unlink(missing_ok=True)

    temporary = destination.with_suffix(destination.suffix + ".part")
    temporary.unlink(missing_ok=True)

    chunk_size = 16 * 1024 * 1024
    max_requests = 20
    max_full_passes = 2

    for full_pass in range(1, max_full_passes + 1):
        temporary.unlink(missing_ok=True)
        downloaded = 0
        request_count = 0
        started_at = time.monotonic()
        last_progress_at = 0.0
        next_report = 256 * 1024 * 1024

        progress(
            f"DOWNLOAD_{progress_name}_START",
            filename=destination.name,
            downloaded_bytes=0,
            total_bytes=expected_bytes,
            message=f"pass {full_pass}/{max_full_passes}",
        )

        while downloaded < expected_bytes:
            request_count += 1
            if request_count > max_requests:
                raise RuntimeError(f"Too many download attempts for {destination.name}")

            headers = {
                "User-Agent": f"creator-factory-realism-benchmark/{VERSION}",
                "Accept-Encoding": "identity",
            }
            resume_from = downloaded
            if resume_from > 0:
                headers["Range"] = f"bytes={resume_from}-"

            request = urllib.request.Request(url, headers=headers)
            progress(
                f"DOWNLOAD_{progress_name}_CONNECT",
                filename=destination.name,
                downloaded_bytes=downloaded,
                total_bytes=expected_bytes,
                message=f"request={request_count} resume={resume_from}",
            )

            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    status = int(getattr(response, "status", 200))
                    content_range = response.headers.get("Content-Range", "") or ""

                    if resume_from > 0:
                        if status == 206:
                            expected_prefix = f"bytes {resume_from}-"
                            if not content_range.startswith(expected_prefix):
                                raise RuntimeError(
                                    f"Unexpected Content-Range: {content_range!r}"
                                )
                            if "/" in content_range:
                                remote_total = int(content_range.rsplit("/", 1)[1])
                                if remote_total != expected_bytes:
                                    raise RuntimeError(
                                        "Remote total changed during resume: "
                                        f"{remote_total} != {expected_bytes}"
                                    )
                            mode = "ab"
                        elif status == 200:
                            temporary.unlink(missing_ok=True)
                            downloaded = 0
                            resume_from = 0
                            mode = "wb"
                        else:
                            raise RuntimeError(
                                f"Unexpected HTTP status for resume: {status}"
                            )
                    else:
                        if status != 200:
                            raise RuntimeError(f"Unexpected initial HTTP status: {status}")
                        content_length = response.headers.get("Content-Length")
                        if content_length and int(content_length) != expected_bytes:
                            raise RuntimeError(
                                "Initial Content-Length mismatch: "
                                f"{content_length} != {expected_bytes}"
                            )
                        mode = "wb"

                    with temporary.open(mode) as output:
                        while True:
                            chunk = response.read(chunk_size)
                            if not chunk:
                                break
                            output.write(chunk)
                            downloaded += len(chunk)
                            if downloaded > expected_bytes:
                                raise RuntimeError("Downloaded more bytes than expected")

                            now = time.monotonic()
                            if downloaded >= next_report or now - last_progress_at >= 30:
                                elapsed = max(now - started_at, 0.001)
                                speed_mib_s = downloaded / 1024 / 1024 / elapsed
                                progress(
                                    f"DOWNLOAD_{progress_name}_PROGRESS",
                                    filename=destination.name,
                                    downloaded_bytes=downloaded,
                                    total_bytes=expected_bytes,
                                    message=f"{speed_mib_s:.2f} MiB/s",
                                )
                                last_progress_at = now
                                while downloaded >= next_report:
                                    next_report += 256 * 1024 * 1024

                if downloaded < expected_bytes:
                    progress(
                        f"DOWNLOAD_{progress_name}_RESUME",
                        filename=destination.name,
                        downloaded_bytes=downloaded,
                        total_bytes=expected_bytes,
                        message="clean EOF before expected size",
                    )
                    time.sleep(2)
                    continue

            except Exception as exc:
                progress(
                    f"DOWNLOAD_{progress_name}_RETRY",
                    filename=destination.name,
                    downloaded_bytes=downloaded,
                    total_bytes=expected_bytes,
                    message=f"{type(exc).__name__}: {exc}"[:500],
                )
                if request_count >= max_requests:
                    raise
                time.sleep(min(2 ** min(request_count, 4), 20))
                continue

        actual_size = temporary.stat().st_size
        if actual_size != expected_bytes:
            raise RuntimeError(
                f"Downloaded size mismatch for {destination.name}: "
                f"expected={expected_bytes}, actual={actual_size}"
            )

        progress(
            f"VERIFY_{progress_name}_START",
            filename=destination.name,
            downloaded_bytes=actual_size,
            total_bytes=expected_bytes,
        )
        actual_sha = hash_file(temporary)
        if actual_sha == expected_sha256:
            temporary.replace(destination)
            progress(
                f"DOWNLOAD_{progress_name}_DONE",
                filename=destination.name,
                downloaded_bytes=expected_bytes,
                total_bytes=expected_bytes,
                message="SHA256 OK",
            )
            log(f"{destination.name}: size + SHA256 OK")
            return {
                "filename": destination.name,
                "bytes": expected_bytes,
                "sha256": actual_sha,
                "reused": False,
                "http_requests": request_count,
                "full_pass": full_pass,
            }

        progress(
            f"VERIFY_{progress_name}_FAILED",
            filename=destination.name,
            downloaded_bytes=actual_size,
            total_bytes=expected_bytes,
            message=f"expected={expected_sha256} actual={actual_sha}"[:500],
        )
        if full_pass < max_full_passes:
            time.sleep(3)
            continue
        raise RuntimeError(
            f"SHA256 mismatch after {max_full_passes} passes for {destination.name}: "
            f"expected={expected_sha256}, actual={actual_sha}"
        )

    raise RuntimeError("Unexpected downloader state")


def validate_model_manifest(model_name: str, model: Any) -> dict[str, Any]:
    if not isinstance(model, dict):
        raise RuntimeError(f"Model missing: {model_name}")
    for field in ("url", "sha256", "bytes"):
        if not model.get(field):
            raise RuntimeError(f"Model {model_name} missing {field}")
    return model


def validate_manifest(manifest: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    if manifest.get("version") != 1:
        raise RuntimeError("Unsupported benchmark manifest version")
    if manifest.get("mode") != MODE:
        raise RuntimeError(f"Unsupported benchmark mode: {manifest.get('mode')!r}")

    items = manifest.get("items")
    if not isinstance(items, list) or len(items) != 4:
        raise RuntimeError("REALISM_RENDERER_GATE_V1 requires exactly 4 items")

    models = manifest.get("models")
    if not isinstance(models, dict):
        raise RuntimeError("Manifest models missing")
    for model_name in ("distilled_9b", "base_9b", "qwen", "edit_vae"):
        validate_model_manifest(model_name, models.get(model_name))

    anchors = manifest.get("anchors")
    if not isinstance(anchors, dict) or not anchors:
        raise RuntimeError("Manifest anchors missing")

    expected_variants = ["A", "B", "C", "D"]
    actual_variants: list[str] = []

    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise RuntimeError(f"Item {index} invalid")
        for field in (
            "asset_id",
            "variant",
            "scene_id",
            "instruction",
            "model_key",
            "steps",
            "cfg",
            "seed",
            "width",
            "height",
            "output_key",
            "output_put_url",
        ):
            if field not in item:
                raise RuntimeError(f"Item {index} missing {field}")

        variant = str(item["variant"]).upper()
        actual_variants.append(variant)

        model_key = str(item["model_key"])
        if model_key not in ("distilled_9b", "base_9b"):
            raise RuntimeError(f"Item {index}: invalid model_key {model_key!r}")
        if variant == "A" and model_key != "distilled_9b":
            raise RuntimeError("Variant A must use distilled_9b")
        if variant in ("B", "C", "D") and model_key != "base_9b":
            raise RuntimeError(f"Variant {variant} must use base_9b")

        steps = int(item["steps"])
        cfg = float(item["cfg"])
        width = int(item["width"])
        height = int(item["height"])
        if not 1 <= steps <= 100:
            raise RuntimeError(f"Item {index}: steps must be 1..100")
        if not 0.0 <= cfg <= 20.0:
            raise RuntimeError(f"Item {index}: cfg must be 0..20")
        if width <= 0 or height <= 0 or width % 16 or height % 16:
            raise RuntimeError(f"Item {index}: invalid dimensions")

        negative_mode = str(
            item.get(
                "negative_mode",
                "zero" if model_key == "distilled_9b" else "encode",
            )
        )
        if negative_mode not in ("zero", "encode"):
            raise RuntimeError(f"Item {index}: invalid negative_mode")
        if negative_mode == "zero" and str(item.get("negative_prompt", "")).strip():
            raise RuntimeError(
                f"Item {index}: negative_prompt requires negative_mode='encode'"
            )

        reference_keys = item.get("reference_keys")
        if not isinstance(reference_keys, list) or not 1 <= len(reference_keys) <= 4:
            raise RuntimeError(f"Item {index}: reference_keys must contain 1..4 items")
        if len(set(str(key) for key in reference_keys)) != len(reference_keys):
            raise RuntimeError(f"Item {index}: duplicate reference key")
        for reference_key in reference_keys:
            anchor = anchors.get(str(reference_key))
            if not isinstance(anchor, dict):
                raise RuntimeError(f"Item {index}: reference missing: {reference_key}")
            for field in ("url", "sha256", "bytes", "asset_id"):
                if not anchor.get(field):
                    raise RuntimeError(
                        f"Reference {reference_key} missing {field}"
                    )

    if actual_variants != expected_variants:
        raise RuntimeError(
            f"Benchmark item order must be A/B/C/D, got {actual_variants!r}"
        )

    seeds = {int(item["seed"]) for item in items}
    dimensions = {(int(item["width"]), int(item["height"])) for item in items}
    scene_ids = {str(item["scene_id"]) for item in items}
    reference_sets = {
        tuple(str(key) for key in item["reference_keys"])
        for item in items
    }
    if len(seeds) != 1:
        raise RuntimeError("A/B/C/D must use the same seed")
    if len(dimensions) != 1:
        raise RuntimeError("A/B/C/D must use the same output dimensions")
    if len(scene_ids) != 1:
        raise RuntimeError("A/B/C/D must use the same scene_id")
    if len(reference_sets) != 1:
        raise RuntimeError("A/B/C/D must use the same reference_keys")
    if not (items[0]["instruction"] == items[1]["instruction"] == items[2]["instruction"]):
        raise RuntimeError("Variants A/B/C must use the same baseline instruction")

    return items, models, anchors


def wait_for_comfy(process: subprocess.Popen[Any], log_path: Path) -> dict[str, Any]:
    last_error: Exception | None = None
    for _ in range(180):
        if process.poll() is not None:
            try:
                tail = log_path.read_text(errors="replace")[-12000:]
            except Exception:
                tail = ""
            raise RuntimeError("ComfyUI exited early:\n" + tail)
        try:
            stats = http_json(COMFY_URL + "/system_stats", timeout=5)
            if stats:
                return stats
        except Exception as exc:
            last_error = exc
        time.sleep(2)
    raise RuntimeError(f"ComfyUI startup timeout: {last_error!r}")


def check_nodes_and_models() -> list[str]:
    required = [
        "LoadImage",
        "ImageScaleToTotalPixels",
        "UNETLoader",
        "CLIPLoader",
        "VAELoader",
        "CLIPTextEncode",
        "ConditioningZeroOut",
        "VAEEncode",
        "ReferenceLatent",
        "CFGGuider",
        "RandomNoise",
        "KSamplerSelect",
        "Flux2Scheduler",
        "EmptyFlux2LatentImage",
        "SamplerCustomAdvanced",
        "VAEDecode",
        "SaveImage",
    ]
    missing = []
    for node in required:
        try:
            if not http_json(COMFY_URL + "/object_info/" + node, timeout=10):
                missing.append(node)
        except Exception:
            missing.append(node)
    if missing:
        raise RuntimeError("Missing ComfyUI core nodes: " + ", ".join(missing))

    unet_info = http_json(COMFY_URL + "/object_info/UNETLoader", timeout=10)
    try:
        available = set(
            unet_info["UNETLoader"]["input"]["required"]["unet_name"][0]
        )
    except Exception as exc:
        raise RuntimeError(f"Unable to inspect UNETLoader model list: {exc!r}") from exc

    expected = {
        MODEL_FILENAMES["distilled_9b"],
        MODEL_FILENAMES["base_9b"],
    }
    absent = sorted(expected - available)
    if absent:
        raise RuntimeError("UNETLoader cannot see model files: " + ", ".join(absent))
    return required


def build_prompt(
    *,
    model_filename: str,
    reference_filenames: list[str],
    instruction: str,
    negative_prompt: str,
    negative_mode: str,
    width: int,
    height: int,
    seed: int,
    steps: int,
    cfg: float,
    filename_prefix: str,
) -> dict[str, Any]:
    if not 1 <= len(reference_filenames) <= 4:
        raise RuntimeError("reference_filenames must contain 1..4 images")

    graph: dict[str, Any] = {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": model_filename,
                "weight_dtype": "default",
            },
        },
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": MODEL_FILENAMES["qwen"],
                "type": "flux2",
                "device": "default",
            },
        },
        "3": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": MODEL_FILENAMES["edit_vae"]},
        },
        "4": {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["2", 0], "text": instruction},
        },
    }

    if negative_mode == "zero":
        graph["5"] = {
            "class_type": "ConditioningZeroOut",
            "inputs": {"conditioning": ["4", 0]},
        }
    else:
        graph["5"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["2", 0], "text": negative_prompt},
        }

    positive_source = "4"
    negative_source = "5"

    for index, filename in enumerate(reference_filenames, start=1):
        base = 100 + index * 10
        load_id = str(base + 1)
        scale_id = str(base + 2)
        encode_id = str(base + 3)
        positive_ref_id = str(base + 4)
        negative_ref_id = str(base + 5)

        graph[load_id] = {
            "class_type": "LoadImage",
            "inputs": {"image": filename},
        }
        graph[scale_id] = {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {
                "image": [load_id, 0],
                "upscale_method": "lanczos",
                "megapixels": 1.0,
                "resolution_steps": 1,
            },
        }
        graph[encode_id] = {
            "class_type": "VAEEncode",
            "inputs": {"pixels": [scale_id, 0], "vae": ["3", 0]},
        }
        graph[positive_ref_id] = {
            "class_type": "ReferenceLatent",
            "inputs": {
                "conditioning": [positive_source, 0],
                "latent": [encode_id, 0],
            },
        }
        graph[negative_ref_id] = {
            "class_type": "ReferenceLatent",
            "inputs": {
                "conditioning": [negative_source, 0],
                "latent": [encode_id, 0],
            },
        }
        positive_source = positive_ref_id
        negative_source = negative_ref_id

    graph.update(
        {
            "20": {
                "class_type": "CFGGuider",
                "inputs": {
                    "model": ["1", 0],
                    "positive": [positive_source, 0],
                    "negative": [negative_source, 0],
                    "cfg": float(cfg),
                },
            },
            "21": {
                "class_type": "RandomNoise",
                "inputs": {"noise_seed": int(seed)},
            },
            "22": {
                "class_type": "KSamplerSelect",
                "inputs": {"sampler_name": "euler"},
            },
            "23": {
                "class_type": "Flux2Scheduler",
                "inputs": {
                    "steps": int(steps),
                    "width": int(width),
                    "height": int(height),
                },
            },
            "24": {
                "class_type": "EmptyFlux2LatentImage",
                "inputs": {
                    "width": int(width),
                    "height": int(height),
                    "batch_size": 1,
                },
            },
            "25": {
                "class_type": "SamplerCustomAdvanced",
                "inputs": {
                    "noise": ["21", 0],
                    "guider": ["20", 0],
                    "sampler": ["22", 0],
                    "sigmas": ["23", 0],
                    "latent_image": ["24", 0],
                },
            },
            "26": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["25", 0], "vae": ["3", 0]},
            },
            "27": {
                "class_type": "SaveImage",
                "inputs": {
                    "images": ["26", 0],
                    "filename_prefix": filename_prefix,
                },
            },
        }
    )
    return graph


def run_prompt(prompt: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    response = http_json(
        COMFY_URL + "/prompt",
        method="POST",
        data={"prompt": prompt},
        headers={"Content-Type": "application/json"},
        timeout=60,
    )
    prompt_id = response.get("prompt_id")
    if not prompt_id:
        raise RuntimeError("ComfyUI returned no prompt_id: " + repr(response))
    log(f"prompt_id={prompt_id}")

    for _ in range(1800):
        history = http_json(COMFY_URL + "/history/" + prompt_id, timeout=15)
        entry = history.get(prompt_id)
        if entry:
            status = entry.get("status", {})
            if status.get("completed"):
                return prompt_id, entry
            if status.get("status_str") == "error":
                raise RuntimeError(
                    "ComfyUI execution failed: " + json.dumps(entry)[:12000]
                )
        time.sleep(2)
    raise RuntimeError("ComfyUI generation timeout")


def find_output(
    *,
    comfy_dir: Path,
    history: dict[str, Any],
    save_node_id: str = "27",
) -> Path:
    images = history.get("outputs", {}).get(save_node_id, {}).get("images", [])
    if not images:
        raise RuntimeError(f"SaveImage returned no image for node {save_node_id}")
    item = images[0]
    path = comfy_dir / "output" / item.get("subfolder", "") / item["filename"]
    if not path.is_file():
        raise RuntimeError(f"Output file missing: {path}")
    return path


def upload_output(*, path: Path, url: str) -> int:
    data = path.read_bytes()
    request = urllib.request.Request(
        url,
        data=data,
        method="PUT",
        headers={"Content-Type": "image/png"},
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            response.read()
            if not 200 <= response.status < 300:
                raise RuntimeError(f"Output upload HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Output PUT failed: HTTP {exc.code}: {detail}") from exc
    return len(data)


def main() -> int:
    payload: dict[str, Any] = {
        "worker_version": VERSION,
        "mode": MODE,
        "label": os.environ.get("CF_LABEL"),
        "instance_id": os.environ.get("CONTAINER_ID"),
        "hostname": socket.gethostname(),
        "cuda_available": False,
        "comfyui_ok": False,
        "batch_ok": False,
        "completed_count": 0,
        "failed_count": 0,
        "results": [],
    }
    process: subprocess.Popen[Any] | None = None
    log_file = None

    try:
        log("Starting realism renderer gate worker")
        progress("WORKER_STARTED")

        manifest = fetch_manifest()
        items, models, anchors = validate_manifest(manifest)
        progress("MANIFEST_VALIDATED", message="A/B/C/D exactly 4 items")

        payload["batch_id"] = manifest.get("batch_id")
        payload["persona_id"] = manifest.get("persona_id")
        payload["requested_count"] = 4

        try:
            payload["nvidia_smi"] = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,driver_version",
                    "--format=csv,noheader,nounits",
                ],
                text=True,
                timeout=30,
            ).strip()
        except Exception as exc:
            payload["nvidia_smi_error"] = repr(exc)

        import torch

        payload["torch_version"] = torch.__version__
        payload["torch_cuda_version"] = torch.version.cuda
        payload["cuda_available"] = torch.cuda.is_available()
        if not payload["cuda_available"]:
            raise RuntimeError("CUDA is not available")
        payload["device_name"] = torch.cuda.get_device_name(0)
        payload["vram_mb"] = int(
            torch.cuda.get_device_properties(0).total_memory / 1024 / 1024
        )
        if payload["vram_mb"] < 45000:
            raise RuntimeError(
                "REALISM_RENDERER_GATE_V1 requires a 48 GB-class GPU; "
                f"detected {payload['vram_mb']} MiB"
            )
        progress("CUDA_READY", message=payload["device_name"])

        comfy_dir = Path("/opt/workspace-internal/ComfyUI")
        if not (comfy_dir / "main.py").is_file():
            raise RuntimeError("ComfyUI installation missing")

        downloads = []
        for model_key, subdir, progress_name in (
            ("distilled_9b", "diffusion_models", "FLUX_DISTILLED"),
            ("base_9b", "diffusion_models", "FLUX_BASE"),
            ("qwen", "text_encoders", "QWEN"),
            ("edit_vae", "vae", "EDIT_VAE"),
        ):
            model = models[model_key]
            downloads.append(
                download_verified(
                    url=model["url"],
                    expected_sha256=model["sha256"],
                    expected_bytes=model["bytes"],
                    destination=(
                        comfy_dir
                        / "models"
                        / subdir
                        / MODEL_FILENAMES[model_key]
                    ),
                    progress_name=progress_name,
                )
            )
        payload["model_downloads"] = downloads

        used_reference_keys = {
            str(key) for item in items for key in item["reference_keys"]
        }
        local_anchors: dict[str, str] = {}
        for reference_key in sorted(used_reference_keys):
            anchor = anchors[reference_key]
            safe_name = reference_key.lower().replace("/", "_")
            filename = "creator_factory_benchmark_" + safe_name + ".png"
            download_verified(
                url=anchor["url"],
                expected_sha256=anchor["sha256"],
                expected_bytes=anchor["bytes"],
                destination=comfy_dir / "input" / filename,
                progress_name="ANCHOR_" + reference_key,
            )
            local_anchors[reference_key] = filename

        log_path = Path("/workspace/comfyui-realism-benchmark.log")
        log_file = log_path.open("w", buffering=1)
        progress("COMFY_STARTING")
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
        payload["comfyui_system_stats"] = wait_for_comfy(process, log_path)
        payload["comfyui_ok"] = True
        progress("COMFY_READY")

        payload["nodes_checked"] = check_nodes_and_models()
        progress("LOADER_GATE_OK", message="distilled + full Base visible to UNETLoader")

        fail_fast = bool(manifest.get("fail_fast", True))
        for position, item in enumerate(items, start=1):
            variant = str(item["variant"]).upper()
            model_key = str(item["model_key"])
            negative_mode = str(
                item.get(
                    "negative_mode",
                    "zero" if model_key == "distilled_9b" else "encode",
                )
            )
            negative_prompt = str(item.get("negative_prompt", ""))
            result: dict[str, Any] = {
                "index": position,
                "asset_id": str(item["asset_id"]),
                "variant": variant,
                "scene_id": str(item["scene_id"]),
                "model_key": model_key,
                "model_filename": MODEL_FILENAMES[model_key],
                "steps": int(item["steps"]),
                "cfg": float(item["cfg"]),
                "negative_mode": negative_mode,
                "negative_prompt": negative_prompt,
                "seed": int(item["seed"]),
                "width": int(item["width"]),
                "height": int(item["height"]),
                "reference_keys": [str(key) for key in item["reference_keys"]],
                "output_key": item["output_key"],
                "ok": False,
            }
            started = time.time()

            try:
                filename_prefix = (
                    "creator_factory_realism_gate_"
                    + variant.lower()
                    + "_"
                    + result["asset_id"].replace("-", "")[:12]
                )
                progress(
                    "ITEM_START",
                    message=(
                        f"{variant} {model_key} steps={result['steps']} "
                        f"cfg={result['cfg']}"
                    ),
                )
                prompt = build_prompt(
                    model_filename=MODEL_FILENAMES[model_key],
                    reference_filenames=[
                        local_anchors[key] for key in result["reference_keys"]
                    ],
                    instruction=str(item["instruction"]),
                    negative_prompt=negative_prompt,
                    negative_mode=negative_mode,
                    width=result["width"],
                    height=result["height"],
                    seed=result["seed"],
                    steps=result["steps"],
                    cfg=result["cfg"],
                    filename_prefix=filename_prefix,
                )
                prompt_id, history = run_prompt(prompt)
                output_path = find_output(comfy_dir=comfy_dir, history=history)
                uploaded_bytes = upload_output(
                    path=output_path,
                    url=str(item["output_put_url"]),
                )
                result.update(
                    {
                        "ok": True,
                        "prompt_id": prompt_id,
                        "output_filename": output_path.name,
                        "uploaded_bytes": uploaded_bytes,
                        "elapsed_seconds": round(time.time() - started, 3),
                    }
                )
                payload["completed_count"] += 1
                progress(
                    "ITEM_DONE",
                    message=f"{variant} uploaded {uploaded_bytes} bytes",
                )
            except Exception as exc:
                result["error"] = repr(exc)
                result["elapsed_seconds"] = round(time.time() - started, 3)
                payload["failed_count"] += 1
                progress("ITEM_FAILED", message=f"{variant}: {exc!r}"[:500])
                if fail_fast:
                    payload["results"].append(result)
                    raise
            payload["results"].append(result)

        payload["batch_ok"] = (
            payload["completed_count"] == 4 and payload["failed_count"] == 0
        )
        progress(
            "BENCHMARK_DONE",
            message=(
                f"completed={payload['completed_count']} "
                f"failed={payload['failed_count']}"
            ),
        )

    except Exception as exc:
        payload["error"] = repr(exc)
        log("benchmark failed: " + repr(exc))
        progress("WORKER_FAILED", message=repr(exc)[:500])

    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
        if log_file is not None:
            log_file.close()

        callback(payload)

    return 0 if payload["batch_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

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


VERSION = "0.4.4"
COMFY_URL = "http://127.0.0.1:8188"


def log(message: str) -> None:
    print(
        f"[identity-edit {VERSION}] {message}",
        flush=True,
    )


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()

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
        body = json.dumps(data).encode("utf-8")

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
        body_text = exc.read().decode(
            "utf-8",
            errors="replace",
        )

        raise RuntimeError(
            f"HTTP {exc.code} {url}: "
            f"{body_text}"
        ) from exc


def fetch_manifest() -> dict[str, Any]:
    log("Downloading edit manifest")

    manifest = http_json(
        required_env(
            "CF_EDIT_MANIFEST_URL"
        ),
        timeout=60,
    )

    if not isinstance(manifest, dict):
        raise RuntimeError(
            "Edit manifest is not an object"
        )

    if manifest.get("version") != 1:
        raise RuntimeError(
            "Unsupported edit manifest version"
        )

    return manifest


def download_verified(
    *,
    url: str,
    expected_sha256: str,
    expected_bytes: int,
    destination: Path,
    progress_name: str,
) -> dict[str, Any]:
    expected_sha256 = (
        expected_sha256
        .strip()
        .lower()
    )

    expected_bytes = int(
        expected_bytes
    )

    if (
        len(expected_sha256) != 64
        or any(
            c not in "0123456789abcdef"
            for c in expected_sha256
        )
    ):
        raise RuntimeError(
            "Invalid expected SHA256 for "
            f"{destination.name}"
        )

    if expected_bytes <= 0:
        raise RuntimeError(
            "Invalid expected size for "
            f"{destination.name}: "
            f"{expected_bytes}"
        )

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

    chunk_size = (
        16 * 1024 * 1024
    )

    max_requests = 20
    max_full_passes = 2

    def hash_file(
        path: Path,
    ) -> str:
        digest = hashlib.sha256()

        with path.open("rb") as source:
            while True:
                chunk = source.read(
                    16 * 1024 * 1024
                )

                if not chunk:
                    break

                digest.update(chunk)

        return digest.hexdigest()

    for full_pass in range(
        1,
        max_full_passes + 1,
    ):
        temporary.unlink(
            missing_ok=True
        )

        downloaded = 0
        request_count = 0
        started_at = time.monotonic()
        last_progress_at = 0.0
        next_report = (
            256 * 1024 * 1024
        )

        progress(
            f"DOWNLOAD_{progress_name}_START",
            filename=destination.name,
            downloaded_bytes=0,
            total_bytes=expected_bytes,
            message=(
                f"pass {full_pass}/"
                f"{max_full_passes}"
            ),
        )

        while downloaded < expected_bytes:
            request_count += 1

            if request_count > max_requests:
                raise RuntimeError(
                    "Too many HTTP download "
                    "attempts for "
                    f"{destination.name}"
                )

            headers = {
                "User-Agent":
                    "creator-factory-"
                    "identity-edit/"
                    + VERSION,

                # Never allow an intermediary
                # to transform the payload.
                "Accept-Encoding":
                    "identity",
            }

            resume_from = downloaded

            if resume_from > 0:
                headers["Range"] = (
                    f"bytes={resume_from}-"
                )

            request = urllib.request.Request(
                url,
                headers=headers,
            )

            progress(
                f"DOWNLOAD_{progress_name}_CONNECT",
                filename=destination.name,
                downloaded_bytes=downloaded,
                total_bytes=expected_bytes,
                message=(
                    f"request={request_count} "
                    f"resume={resume_from}"
                ),
            )

            try:
                with urllib.request.urlopen(
                    request,
                    timeout=180,
                ) as response:

                    status = int(
                        getattr(
                            response,
                            "status",
                            200,
                        )
                    )

                    content_range = (
                        response.headers.get(
                            "Content-Range",
                            "",
                        )
                        or ""
                    )

                    if resume_from > 0:
                        if status == 206:
                            prefix = (
                                f"bytes "
                                f"{resume_from}-"
                            )

                            if not (
                                content_range
                                .startswith(prefix)
                            ):
                                raise RuntimeError(
                                    "Unexpected "
                                    "Content-Range: "
                                    f"{content_range!r}"
                                )

                            if "/" in content_range:
                                remote_total = int(
                                    content_range
                                    .rsplit(
                                        "/",
                                        1,
                                    )[1]
                                )

                                if (
                                    remote_total
                                    != expected_bytes
                                ):
                                    raise RuntimeError(
                                        "Remote total size "
                                        "changed during "
                                        "resume: "
                                        f"{remote_total} != "
                                        f"{expected_bytes}"
                                    )

                            mode = "ab"

                        elif status == 200:
                            # Server ignored Range.
                            # Safest option is to
                            # restart from byte zero
                            # using this full response.
                            log(
                                "Server ignored Range; "
                                "restarting current "
                                "download from byte 0"
                            )

                            temporary.unlink(
                                missing_ok=True
                            )

                            downloaded = 0
                            resume_from = 0
                            mode = "wb"

                        else:
                            raise RuntimeError(
                                "Unexpected HTTP status "
                                f"for resume: {status}"
                            )

                    else:
                        if status != 200:
                            raise RuntimeError(
                                "Unexpected initial "
                                "HTTP status: "
                                f"{status}"
                            )

                        content_length = (
                            response.headers.get(
                                "Content-Length"
                            )
                        )

                        if content_length:
                            response_size = int(
                                content_length
                            )

                            if (
                                response_size
                                != expected_bytes
                            ):
                                raise RuntimeError(
                                    "Initial HTTP "
                                    "Content-Length "
                                    "does not match S3 "
                                    "manifest: "
                                    f"{response_size} != "
                                    f"{expected_bytes}"
                                )

                        mode = "wb"

                    with temporary.open(
                        mode
                    ) as output:
                        while True:
                            chunk = response.read(
                                chunk_size
                            )

                            if not chunk:
                                break

                            output.write(chunk)
                            downloaded += len(
                                chunk
                            )

                            if (
                                downloaded
                                > expected_bytes
                            ):
                                raise RuntimeError(
                                    "Downloaded more "
                                    "bytes than expected"
                                )

                            now = (
                                time.monotonic()
                            )

                            if (
                                downloaded
                                >= next_report
                                or
                                now
                                - last_progress_at
                                >= 30
                            ):
                                elapsed = max(
                                    now
                                    - started_at,
                                    0.001,
                                )

                                speed_mib_s = (
                                    downloaded
                                    / 1024
                                    / 1024
                                    / elapsed
                                )

                                progress(
                                    f"DOWNLOAD_{progress_name}_PROGRESS",
                                    filename=(
                                        destination.name
                                    ),
                                    downloaded_bytes=(
                                        downloaded
                                    ),
                                    total_bytes=(
                                        expected_bytes
                                    ),
                                    message=(
                                        f"{speed_mib_s:.2f} "
                                        "MiB/s"
                                    ),
                                )

                                last_progress_at = (
                                    now
                                )

                                while (
                                    downloaded
                                    >= next_report
                                ):
                                    next_report += (
                                        256
                                        * 1024
                                        * 1024
                                    )

                if downloaded < expected_bytes:
                    progress(
                        f"DOWNLOAD_{progress_name}_RESUME",
                        filename=destination.name,
                        downloaded_bytes=downloaded,
                        total_bytes=expected_bytes,
                        message=(
                            "clean EOF before "
                            "expected size"
                        ),
                    )

                    time.sleep(2)

                    continue

            except Exception as exc:
                progress(
                    f"DOWNLOAD_{progress_name}_RETRY",
                    filename=destination.name,
                    downloaded_bytes=downloaded,
                    total_bytes=expected_bytes,
                    message=(
                        f"{type(exc).__name__}: "
                        f"{exc}"
                    )[:500],
                )

                if request_count >= max_requests:
                    raise

                time.sleep(
                    min(
                        2 ** min(
                            request_count,
                            4,
                        ),
                        20,
                    )
                )

                continue

        actual_size = (
            temporary.stat().st_size
        )

        if actual_size != expected_bytes:
            raise RuntimeError(
                "Downloaded size mismatch for "
                f"{destination.name}: "
                f"expected={expected_bytes}, "
                f"actual={actual_size}"
            )

        progress(
            f"VERIFY_{progress_name}_START",
            filename=destination.name,
            downloaded_bytes=actual_size,
            total_bytes=expected_bytes,
        )

        actual_sha256 = hash_file(
            temporary
        )

        if (
            actual_sha256
            == expected_sha256
        ):
            temporary.replace(
                destination
            )

            progress(
                f"DOWNLOAD_{progress_name}_DONE",
                filename=destination.name,
                downloaded_bytes=(
                    expected_bytes
                ),
                total_bytes=(
                    expected_bytes
                ),
                message="SHA256 OK",
            )

            log(
                f"{destination.name}: "
                "size + SHA256 OK"
            )

            return {
                "filename":
                    destination.name,

                "bytes":
                    expected_bytes,

                "sha256":
                    actual_sha256,

                "http_requests":
                    request_count,

                "full_pass":
                    full_pass,
            }

        progress(
            f"VERIFY_{progress_name}_FAILED",
            filename=destination.name,
            downloaded_bytes=actual_size,
            total_bytes=expected_bytes,
            message=(
                f"expected={expected_sha256} "
                f"actual={actual_sha256}"
            )[:500],
        )

        if (
            full_pass
            < max_full_passes
        ):
            log(
                "Full-size download had "
                "wrong SHA256; restarting "
                f"{destination.name} once"
            )

            time.sleep(3)
            continue

        raise RuntimeError(
            "SHA256 mismatch after "
            f"{max_full_passes} full "
            "download passes for "
            f"{destination.name}: "
            f"expected={expected_sha256}, "
            f"actual={actual_sha256}"
        )

    raise RuntimeError(
        "Unexpected downloader state"
    )


def progress(
    stage: str,
    **details: Any,
) -> None:
    url = os.environ.get(
        "CF_PROGRESS_URL",
        "",
    ).strip()

    if not url:
        log(
            f"progress {stage}: "
            "CF_PROGRESS_URL unavailable"
        )
        return

    token = os.environ.get(
        "CF_WORKER_TOKEN",
        "",
    ).strip()

    body = {
        "label":
            os.environ.get(
                "CF_LABEL",
                "",
            ),

        "instance_id":
            os.environ.get(
                "CONTAINER_ID"
            ),

        "worker_version":
            VERSION,

        "stage":
            stage,

        **details,
    }

    encoded = json.dumps(
        body
    ).encode("utf-8")

    for attempt in range(3):
        try:
            request = urllib.request.Request(
                url,
                data=encoded,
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
                timeout=20,
            ) as response:
                response.read()

            log(
                f"progress: {stage}"
            )

            return

        except Exception as exc:
            log(
                f"progress {stage} "
                f"attempt {attempt + 1} "
                f"failed: {exc!r}"
            )

            time.sleep(2)

    # Progress reporting must never
    # abort the actual generation.
    log(
        f"progress {stage}: giving up"
    )


def callback(
    payload: dict[str, Any],
) -> None:
    callback_url = required_env(
        "CF_CALLBACK_URL"
    )

    token = required_env(
        "CF_WORKER_TOKEN"
    )

    body = json.dumps(payload).encode(
        "utf-8"
    )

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
                text = (
                    response.read()
                    .decode(
                        "utf-8",
                        errors="replace",
                    )
                )

                log(
                    f"callback HTTP "
                    f"{response.status}: "
                    f"{text}"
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
        "Callback failed: "
        + repr(last_error)
    )


def wait_for_comfy(
    process: subprocess.Popen,
    log_path: Path,
) -> dict[str, Any]:
    last_error = None

    for _ in range(180):
        if process.poll() is not None:
            try:
                tail = log_path.read_text(
                    errors="replace"
                )[-12000:]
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
        "LoadImage",
        "ImageScaleToTotalPixels",
        "GetImageSize",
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
            info = http_json(
                COMFY_URL
                + "/object_info/"
                + node,
                timeout=10,
            )

            if not info:
                missing.append(node)

        except Exception:
            missing.append(node)

    if missing:
        raise RuntimeError(
            "Missing ComfyUI core nodes: "
            + ", ".join(missing)
        )

    return required


def build_prompt(
    *,
    anchor_filename: str,
    instruction: str,
    seed: int,
) -> dict[str, Any]:

    # Expanded API-format version of the
    # official Klein 9B distilled
    # single-reference image-edit workflow.

    return {
        "1": {
            "class_type": "LoadImage",
            "inputs": {
                "image":
                    anchor_filename,
            },
        },

        "2": {
            "class_type":
                "ImageScaleToTotalPixels",
            "inputs": {
                "image": [
                    "1",
                    0,
                ],
                "upscale_method":
                    "lanczos",
                "megapixels":
                    1.0,
                "resolution_steps":
                    1,
            },
        },

        "3": {
            "class_type":
                "GetImageSize",
            "inputs": {
                "image": [
                    "2",
                    0,
                ],
            },
        },

        "4": {
            "class_type":
                "UNETLoader",
            "inputs": {
                "unet_name":
                    "flux-2-klein-9b-fp8.safetensors",
                "weight_dtype":
                    "default",
            },
        },

        "5": {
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

        "6": {
            "class_type":
                "VAELoader",
            "inputs": {
                "vae_name":
                    "full_encoder_small_decoder.safetensors",
            },
        },

        "7": {
            "class_type":
                "CLIPTextEncode",
            "inputs": {
                "clip": [
                    "5",
                    0,
                ],
                "text":
                    instruction,
            },
        },

        "8": {
            "class_type":
                "ConditioningZeroOut",
            "inputs": {
                "conditioning": [
                    "7",
                    0,
                ],
            },
        },

        "9": {
            "class_type":
                "VAEEncode",
            "inputs": {
                "pixels": [
                    "2",
                    0,
                ],
                "vae": [
                    "6",
                    0,
                ],
            },
        },

        # positive + image reference
        "10": {
            "class_type":
                "ReferenceLatent",
            "inputs": {
                "conditioning": [
                    "7",
                    0,
                ],
                "latent": [
                    "9",
                    0,
                ],
            },
        },

        # zeroed negative + same image reference
        "11": {
            "class_type":
                "ReferenceLatent",
            "inputs": {
                "conditioning": [
                    "8",
                    0,
                ],
                "latent": [
                    "9",
                    0,
                ],
            },
        },

        "12": {
            "class_type":
                "CFGGuider",
            "inputs": {
                "model": [
                    "4",
                    0,
                ],
                "positive": [
                    "10",
                    0,
                ],
                "negative": [
                    "11",
                    0,
                ],
                "cfg":
                    1.0,
            },
        },

        "13": {
            "class_type":
                "RandomNoise",
            "inputs": {
                "noise_seed":
                    seed,
            },
        },

        "14": {
            "class_type":
                "KSamplerSelect",
            "inputs": {
                "sampler_name":
                    "euler",
            },
        },

        "15": {
            "class_type":
                "Flux2Scheduler",
            "inputs": {
                "steps":
                    4,
                "width": [
                    "3",
                    0,
                ],
                "height": [
                    "3",
                    1,
                ],
            },
        },

        "16": {
            "class_type":
                "EmptyFlux2LatentImage",
            "inputs": {
                "width": [
                    "3",
                    0,
                ],
                "height": [
                    "3",
                    1,
                ],
                "batch_size":
                    1,
            },
        },

        "17": {
            "class_type":
                "SamplerCustomAdvanced",
            "inputs": {
                "noise": [
                    "13",
                    0,
                ],
                "guider": [
                    "12",
                    0,
                ],
                "sampler": [
                    "14",
                    0,
                ],
                "sigmas": [
                    "15",
                    0,
                ],
                "latent_image": [
                    "16",
                    0,
                ],
            },
        },

        "18": {
            "class_type":
                "VAEDecode",
            "inputs": {
                "samples": [
                    "17",
                    0,
                ],
                "vae": [
                    "6",
                    0,
                ],
            },
        },

        "19": {
            "class_type":
                "SaveImage",
            "inputs": {
                "images": [
                    "18",
                    0,
                ],
                "filename_prefix":
                    "creator_factory_identity_edit",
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
            "ComfyUI returned no prompt_id: "
            + repr(response)
        )

    log(
        f"prompt_id={prompt_id}"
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
                    )[:12000]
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

    images = (
        outputs
        .get(
            "19",
            {},
        )
        .get(
            "images",
            [],
        )
    )

    if not images:
        raise RuntimeError(
            "SaveImage returned no image"
        )

    item = images[0]

    path = (
        comfy_dir
        / "output"
        / item.get(
            "subfolder",
            "",
        )
        / item["filename"]
    )

    if not path.is_file():
        raise RuntimeError(
            f"Output file missing: {path}"
        )

    return path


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
        body = exc.read().decode(
            "utf-8",
            errors="replace",
        )

        raise RuntimeError(
            "Output PUT failed: "
            f"HTTP {exc.code}: {body}"
        ) from exc

    return len(data)


payload: dict[str, Any] = {
    "worker_version":
        VERSION,

    "label":
        os.environ.get("CF_LABEL"),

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

    "identity_edit_ok":
        False,
}


try:
    log(
        "Starting identity edit worker"
    )

    progress("WORKER_STARTED")

    manifest = fetch_manifest()

    progress("MANIFEST_LOADED")

    payload["edit_id"] = (
        manifest.get("edit_id")
    )

    payload["persona_id"] = (
        manifest.get("persona_id")
    )

    payload["source_asset_id"] = (
        manifest.get(
            "source_asset_id"
        )
    )

    payload["output_asset_id"] = (
        manifest.get(
            "output_asset_id"
        )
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

    progress(
        "CUDA_READY",
        message=torch.cuda.get_device_name(0),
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

    models = manifest["models"]

    downloads = []

    downloads.append(
        download_verified(
            url=models["flux"]["url"],
            expected_sha256=(
                models["flux"]["sha256"]
            ),
            expected_bytes=(
                models["flux"]["bytes"]
            ),
            destination=(
                comfy_dir
                / "models"
                / "diffusion_models"
                / "flux-2-klein-9b-fp8.safetensors"
            ),
            progress_name="FLUX",
        )
    )

    downloads.append(
        download_verified(
            url=models["qwen"]["url"],
            expected_sha256=(
                models["qwen"]["sha256"]
            ),
            expected_bytes=(
                models["qwen"]["bytes"]
            ),
            destination=(
                comfy_dir
                / "models"
                / "text_encoders"
                / "qwen_3_8b_fp8mixed.safetensors"
            ),
            progress_name="QWEN",
        )
    )

    downloads.append(
        download_verified(
            url=models["edit_vae"]["url"],
            expected_sha256=(
                models["edit_vae"]["sha256"]
            ),
            expected_bytes=(
                models["edit_vae"]["bytes"]
            ),
            destination=(
                comfy_dir
                / "models"
                / "vae"
                / "full_encoder_small_decoder.safetensors"
            ),
            progress_name="EDIT_VAE",
        )
    )

    payload[
        "model_downloads"
    ] = downloads

    anchor_filename = (
        "creator_factory_"
        "face_anchor_front.png"
    )

    anchor_download = (
        download_verified(
            url=manifest["anchor"]["url"],
            expected_sha256=(
                manifest[
                    "anchor"
                ]["sha256"]
            ),
            expected_bytes=(
                manifest[
                    "anchor"
                ]["bytes"]
            ),
            destination=(
                comfy_dir
                / "input"
                / anchor_filename
            ),
            progress_name="ANCHOR",
        )
    )

    payload[
        "anchor_download"
    ] = anchor_download

    log_path = Path(
        "/workspace/"
        "comfyui-identity-edit.log"
    )

    log_file = log_path.open(
        "w",
        buffering=1,
    )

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

    payload[
        "comfyui_system_stats"
    ] = wait_for_comfy(
        process,
        log_path,
    )

    payload["comfyui_ok"] = True

    progress("COMFY_READY")

    payload["nodes_checked"] = (
        check_nodes()
    )

    progress("NODES_READY")

    prompt = build_prompt(
        anchor_filename=(
            anchor_filename
        ),
        instruction=(
            manifest["instruction"]
        ),
        seed=int(
            manifest["seed"]
        ),
    )

    started = time.time()

    progress("GENERATION_START")

    (
        prompt_id,
        history,
    ) = run_prompt(
        prompt
    )

    progress("GENERATION_DONE")

    output_path = find_output(
        comfy_dir=comfy_dir,
        history=history,
    )

    progress("OUTPUT_UPLOAD_START")

    output_bytes = upload_output(
        path=output_path,
        url=manifest[
            "output"
        ]["put_url"],
    )

    progress(
        "OUTPUT_UPLOAD_DONE",
        downloaded_bytes=output_bytes,
        total_bytes=output_bytes,
    )

    payload.update(
        {
            "prompt_id":
                prompt_id,

            "seed":
                int(
                    manifest["seed"]
                ),

            "generation_seconds":
                round(
                    time.time()
                    - started,
                    3,
                ),

            "output_key":
                manifest[
                    "output"
                ]["key"],

            "output_bytes":
                output_bytes,

            "identity_edit_ok":
                True,
        }
    )

    progress("FINAL_CALLBACK_READY")

    log(
        "Identity edit completed"
    )

except Exception as exc:
    payload[
        "identity_edit_error"
    ] = (
        f"{type(exc).__name__}: "
        f"{exc}"
    )

    log(
        "Identity edit failed: "
        + payload[
            "identity_edit_error"
        ]
    )

    try:
        log_path = Path(
            "/workspace/"
            "comfyui-identity-edit.log"
        )

        if log_path.is_file():
            payload[
                "comfyui_log_tail"
            ] = log_path.read_text(
                errors="replace"
            )[-12000:]

    except Exception:
        pass


callback(payload)

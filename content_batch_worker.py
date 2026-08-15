from __future__ import annotations

import hashlib
import json
import os
import socket
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter


VERSION = "0.7.0"
COMFY_URL = "http://127.0.0.1:8188"


def log(message: str) -> None:
    print(
        f"[content-batch {VERSION}] {message}",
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
    log("Downloading content batch manifest")

    manifest = http_json(
        required_env(
            "CF_CONTENT_MANIFEST_URL"
        ),
        timeout=60,
    )

    if not isinstance(manifest, dict):
        raise RuntimeError(
            "Content batch manifest is not an object"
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



def check_nodes(
    *,
    require_sam: bool = False,
) -> list[str]:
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

    if require_sam:
        required.extend(
            [
                "CheckpointLoaderSimple",
                "SAM3_Detect",
                "MaskToImage",
            ]
        )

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
                missing.append(
                    node
                )

        except Exception:
            missing.append(
                node
            )

    if missing:
        raise RuntimeError(
            "Missing ComfyUI core nodes: "
            + ", ".join(
                missing
            )
        )

    return required


def build_prompt(
    *,
    reference_filenames: list[str],
    instruction: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:

    if not (
        1 <= len(reference_filenames) <= 4
    ):
        raise RuntimeError(
            "reference_filenames must contain "
            "between 1 and 4 images"
        )

    graph: dict[str, Any] = {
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
                    "full_encoder_small_decoder.safetensors",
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
                    instruction,
            },
        },

        "5": {
            "class_type":
                "ConditioningZeroOut",
            "inputs": {
                "conditioning": [
                    "4",
                    0,
                ],
            },
        },
    }

    positive_source = "4"
    negative_source = "5"

    for index, filename in enumerate(
        reference_filenames,
        start=1,
    ):
        base = (
            100
            + index * 10
        )

        load_id = str(
            base + 1
        )

        scale_id = str(
            base + 2
        )

        encode_id = str(
            base + 3
        )

        positive_ref_id = str(
            base + 4
        )

        negative_ref_id = str(
            base + 5
        )

        graph[load_id] = {
            "class_type":
                "LoadImage",
            "inputs": {
                "image":
                    filename,
            },
        }

        graph[scale_id] = {
            "class_type":
                "ImageScaleToTotalPixels",
            "inputs": {
                "image": [
                    load_id,
                    0,
                ],
                "upscale_method":
                    "lanczos",
                "megapixels":
                    1.0,
                "resolution_steps":
                    1,
            },
        }

        graph[encode_id] = {
            "class_type":
                "VAEEncode",
            "inputs": {
                "pixels": [
                    scale_id,
                    0,
                ],
                "vae": [
                    "3",
                    0,
                ],
            },
        }

        graph[positive_ref_id] = {
            "class_type":
                "ReferenceLatent",
            "inputs": {
                "conditioning": [
                    positive_source,
                    0,
                ],
                "latent": [
                    encode_id,
                    0,
                ],
            },
        }

        graph[negative_ref_id] = {
            "class_type":
                "ReferenceLatent",
            "inputs": {
                "conditioning": [
                    negative_source,
                    0,
                ],
                "latent": [
                    encode_id,
                    0,
                ],
            },
        }

        positive_source = (
            positive_ref_id
        )

        negative_source = (
            negative_ref_id
        )

    graph.update(
        {
            "20": {
                "class_type":
                    "CFGGuider",
                "inputs": {
                    "model": [
                        "1",
                        0,
                    ],
                    "positive": [
                        positive_source,
                        0,
                    ],
                    "negative": [
                        negative_source,
                        0,
                    ],
                    "cfg":
                        1.0,
                },
            },

            "21": {
                "class_type":
                    "RandomNoise",
                "inputs": {
                    "noise_seed":
                        seed,
                },
            },

            "22": {
                "class_type":
                    "KSamplerSelect",
                "inputs": {
                    "sampler_name":
                        "euler",
                },
            },

            "23": {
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

            "24": {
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

            "25": {
                "class_type":
                    "SamplerCustomAdvanced",
                "inputs": {
                    "noise": [
                        "21",
                        0,
                    ],
                    "guider": [
                        "20",
                        0,
                    ],
                    "sampler": [
                        "22",
                        0,
                    ],
                    "sigmas": [
                        "23",
                        0,
                    ],
                    "latent_image": [
                        "24",
                        0,
                    ],
                },
            },

            "26": {
                "class_type":
                    "VAEDecode",
                "inputs": {
                    "samples": [
                        "25",
                        0,
                    ],
                    "vae": [
                        "3",
                        0,
                    ],
                },
            },

            "27": {
                "class_type":
                    "SaveImage",
                "inputs": {
                    "images": [
                        "26",
                        0,
                    ],
                    "filename_prefix":
                        filename_prefix,
                },
            },
        }
    )

    return graph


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
    save_node_id: str = "27",
) -> Path:
    outputs = history.get(
        "outputs",
        {},
    )

    images = (
        outputs
        .get(
            save_node_id,
            {},
        )
        .get(
            "images",
            [],
        )
    )

    if not images:
        raise RuntimeError(
            "SaveImage returned no image "
            f"for node {save_node_id}"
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



def build_sam_mask_prompt(
    *,
    candidate_filename: str,
    sam_prompt: str,
    filename_prefix: str,
) -> dict[str, Any]:
    return {
        "1": {
            "class_type":
                "CheckpointLoaderSimple",

            "inputs": {
                "ckpt_name":
                    "sam3.1_multiplex_fp16.safetensors",
            },
        },

        "2": {
            "class_type":
                "CLIPTextEncode",

            "inputs": {
                "clip": [
                    "1",
                    1,
                ],

                "text":
                    sam_prompt,
            },
        },

        "3": {
            "class_type":
                "LoadImage",

            "inputs": {
                "image":
                    candidate_filename,
            },
        },

        "4": {
            "class_type":
                "SAM3_Detect",

            "inputs": {
                "model": [
                    "1",
                    0,
                ],

                "image": [
                    "3",
                    0,
                ],

                "conditioning": [
                    "2",
                    0,
                ],

                "threshold":
                    0.5,

                "refine_iterations":
                    2,

                "individual_masks":
                    False,
            },
        },

        "5": {
            "class_type":
                "MaskToImage",

            "inputs": {
                "mask": [
                    "4",
                    0,
                ],
            },
        },

        "6": {
            "class_type":
                "SaveImage",

            "inputs": {
                "images": [
                    "5",
                    0,
                ],

                "filename_prefix":
                    filename_prefix,
            },
        },
    }


def composite_plate(
    *,
    plate_path: Path,
    candidate_path: Path,
    mask_path: Path,
    output_path: Path,
    dilation_px: int = 4,
    blur_px: float = 2.0,
) -> dict[str, Any]:
    with Image.open(
        plate_path
    ) as image:
        plate = image.convert(
            "RGB"
        )

    with Image.open(
        candidate_path
    ) as image:
        candidate = image.convert(
            "RGB"
        )

    with Image.open(
        mask_path
    ) as image:
        mask = image.convert(
            "L"
        )

    if candidate.size != plate.size:
        raise RuntimeError(
            "Candidate/plate dimension mismatch: "
            f"{candidate.size} != {plate.size}"
        )

    if mask.size != plate.size:
        mask = mask.resize(
            plate.size,
            Image.Resampling.BILINEAR,
        )

    mask = mask.point(
        lambda value:
            255
            if value >= 128
            else 0
    )

    dilation_px = max(
        0,
        int(
            dilation_px
        ),
    )

    if dilation_px > 0:
        kernel_size = (
            dilation_px * 2
            + 1
        )

        mask = mask.filter(
            ImageFilter.MaxFilter(
                kernel_size
            )
        )

    blur_px = max(
        0.0,
        float(
            blur_px
        ),
    )

    if blur_px > 0:
        mask = mask.filter(
            ImageFilter.GaussianBlur(
                radius=
                    blur_px
            )
        )

    final = Image.composite(
        candidate,
        plate,
        mask,
    )

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    final.save(
        output_path,
        format="PNG",
        compress_level=6,
    )

    return {
        "plate_size":
            list(
                plate.size
            ),

        "candidate_size":
            list(
                candidate.size
            ),

        "mask_size":
            list(
                mask.size
            ),

        "dilation_px":
            dilation_px,

        "blur_px":
            blur_px,
    }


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
        "Starting content batch worker"
    )

    progress(
        "WORKER_STARTED"
    )

    manifest = fetch_manifest()

    progress(
        "MANIFEST_LOADED"
    )

    if manifest.get("version") != 1:
        raise RuntimeError(
            "Unsupported manifest version"
        )

    if (
        manifest.get("mode")
        != "REFERENCE_CONTENT_BATCH"
    ):
        raise RuntimeError(
            "Unsupported content batch mode"
        )

    items = manifest.get(
        "items"
    )

    if (
        not isinstance(items, list)
        or not (1 <= len(items) <= 32)
    ):
        raise RuntimeError(
            "Content batch size must be 1..32"
        )

    anchors = manifest.get(
        "anchors"
    )

    if not isinstance(
        anchors,
        dict,
    ):
        raise RuntimeError(
            "Manifest anchors missing"
        )

    needs_plate_composite = any(
        str(
            item.get(
                "composite_mode"
            )
            or ""
        )
        == "PLATE_PRESERVE"
        for item in items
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

    required_model_names = [
        "flux",
        "qwen",
        "edit_vae",
    ]

    if needs_plate_composite:
        required_model_names.append(
            "sam3"
        )

    for model_name in (
        required_model_names
    ):
        model = models.get(
            model_name
        )

        if not isinstance(
            model,
            dict,
        ):
            raise RuntimeError(
                f"Model missing: "
                f"{model_name}"
            )

        for field in (
            "url",
            "sha256",
            "bytes",
        ):
            if not model.get(
                field
            ):
                raise RuntimeError(
                    f"Model "
                    f"{model_name} "
                    f"missing {field}"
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

        for field in (
            "asset_id",
            "scene_id",
            "source_anchor_type",
            "instruction",
            "seed",
            "width",
            "height",
            "output_key",
            "output_put_url",
        ):
            if field not in item:
                raise RuntimeError(
                    f"Item {index} "
                    f"missing {field}"
                )

        reference_keys = (
            item.get(
                "reference_keys"
            )
            or [
                item[
                    "source_anchor_type"
                ]
            ]
        )

        if (
            not isinstance(
                reference_keys,
                list,
            )
            or not (
                1
                <= len(reference_keys)
                <= 4
            )
        ):
            raise RuntimeError(
                f"Item {index}: "
                "reference_keys must "
                "contain 1..4 items"
            )

        if len(
            set(reference_keys)
        ) != len(reference_keys):
            raise RuntimeError(
                f"Item {index}: "
                "duplicate reference key"
            )

        for reference_key in (
            reference_keys
        ):
            anchor = anchors.get(
                reference_key
            )

            if not isinstance(
                anchor,
                dict,
            ):
                raise RuntimeError(
                    f"Item {index} "
                    f"reference missing: "
                    f"{reference_key}"
                )

            for field in (
                "url",
                "sha256",
                "bytes",
                "asset_id",
            ):
                if not anchor.get(
                    field
                ):
                    raise RuntimeError(
                        f"Reference "
                        f"{reference_key} "
                        f"missing {field}"
                    )

        if (
            str(
                item.get(
                    "composite_mode"
                )
                or ""
            )
            == "PLATE_PRESERVE"
        ):
            plate_reference_key = str(
                item.get(
                    "plate_reference_key"
                )
                or ""
            )

            if not plate_reference_key:
                raise RuntimeError(
                    "PLATE_PRESERVE item missing "
                    "plate_reference_key"
                )

            if (
                plate_reference_key
                not in reference_keys
            ):
                raise RuntimeError(
                    "plate_reference_key must "
                    "also appear in reference_keys"
                )

            if not str(
                item.get(
                    "sam_prompt"
                )
                or ""
            ).strip():
                raise RuntimeError(
                    "PLATE_PRESERVE item missing "
                    "sam_prompt"
                )

        width = int(
            item["width"]
        )

        height = int(
            item["height"]
        )

        if (
            width <= 0
            or height <= 0
            or width % 16 != 0
            or height % 16 != 0
        ):
            raise RuntimeError(
                f"Item {index}: "
                "invalid dimensions"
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

    payload[
        "content_class"
    ] = manifest.get(
        "content_class"
    )

    payload[
        "requested_count"
    ] = len(
        items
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
        torch.cuda.get_device_name(
            0
        )
    )

    payload["vram_mb"] = int(
        torch.cuda.get_device_properties(
            0
        ).total_memory
        / 1024
        / 1024
    )

    progress(
        "CUDA_READY",
        message=payload[
            "device_name"
        ],
    )

    comfy_dir = Path(
        "/opt/workspace-internal/"
        "ComfyUI"
    )

    if not (
        comfy_dir / "main.py"
    ).is_file():
        raise RuntimeError(
            "ComfyUI installation "
            "missing"
        )

    downloads = []

    downloads.append(
        download_verified(
            url=models[
                "flux"
            ]["url"],
            expected_sha256=models[
                "flux"
            ]["sha256"],
            expected_bytes=models[
                "flux"
            ]["bytes"],
            destination=(
                comfy_dir
                / "models"
                / "diffusion_models"
                / "flux-2-klein-9b-"
                  "fp8.safetensors"
            ),
            progress_name=
                "FLUX",
        )
    )

    downloads.append(
        download_verified(
            url=models[
                "qwen"
            ]["url"],
            expected_sha256=models[
                "qwen"
            ]["sha256"],
            expected_bytes=models[
                "qwen"
            ]["bytes"],
            destination=(
                comfy_dir
                / "models"
                / "text_encoders"
                / "qwen_3_8b_"
                  "fp8mixed.safetensors"
            ),
            progress_name=
                "QWEN",
        )
    )

    downloads.append(
        download_verified(
            url=models[
                "edit_vae"
            ]["url"],
            expected_sha256=models[
                "edit_vae"
            ]["sha256"],
            expected_bytes=models[
                "edit_vae"
            ]["bytes"],
            destination=(
                comfy_dir
                / "models"
                / "vae"
                / "full_encoder_"
                  "small_decoder."
                  "safetensors"
            ),
            progress_name=
                "EDIT_VAE",
        )
    )

    if needs_plate_composite:
        downloads.append(
            download_verified(
                url=models[
                    "sam3"
                ]["url"],

                expected_sha256=models[
                    "sam3"
                ]["sha256"],

                expected_bytes=models[
                    "sam3"
                ]["bytes"],

                destination=(
                    comfy_dir
                    / "models"
                    / "checkpoints"
                    / "sam3.1_multiplex_"
                      "fp16.safetensors"
                ),

                progress_name=
                    "SAM3",
            )
        )

    payload[
        "model_downloads"
    ] = downloads

    # Download each unique canonical
    # reference only once per rental.
    used_anchor_types: set[str] = set()

    for item in items:
        reference_keys = (
            item.get(
                "reference_keys"
            )
            or [
                item[
                    "source_anchor_type"
                ]
            ]
        )

        used_anchor_types.update(
            str(key)
            for key in reference_keys
        )

    local_anchors = {}

    for anchor_type in sorted(
        used_anchor_types
    ):
        anchor = anchors[
            anchor_type
        ]

        safe_name = (
            anchor_type
            .lower()
            .replace(
                "/",
                "_",
            )
        )

        filename = (
            "creator_factory_"
            + safe_name
            + ".png"
        )

        download_verified(
            url=anchor["url"],
            expected_sha256=(
                anchor["sha256"]
            ),
            expected_bytes=(
                anchor["bytes"]
            ),
            destination=(
                comfy_dir
                / "input"
                / filename
            ),
            progress_name=(
                "ANCHOR_"
                + anchor_type
            ),
        )

        local_anchors[
            anchor_type
        ] = filename

    log_path = Path(
        "/workspace/"
        "comfyui-content-batch.log"
    )

    log_file = log_path.open(
        "w",
        buffering=1,
    )

    progress(
        "COMFY_STARTING"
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

    payload["comfyui_ok"] = (
        True
    )

    progress(
        "COMFY_READY"
    )

    payload[
        "nodes_checked"
    ] = check_nodes(
        require_sam=
            needs_plate_composite,
    )

    progress(
        "NODES_READY"
    )

    fail_fast = bool(
        manifest.get(
            "fail_fast",
            False,
        )
    )

    for position, item in enumerate(
        items,
        start=1,
    ):
        asset_id = str(
            item["asset_id"]
        )

        anchor_type = str(
            item[
                "source_anchor_type"
            ]
        )

        reference_keys = [
            str(key)
            for key in (
                item.get(
                    "reference_keys"
                )
                or [
                    anchor_type
                ]
            )
        ]

        result: dict[str, Any] = {
            "index":
                position,

            "asset_id":
                asset_id,

            "scene_id":
                item.get(
                    "scene_id"
                ),

            "source_anchor_type":
                anchor_type,

            "reference_keys":
                reference_keys,

            "source_asset_id":
                anchors[
                    anchor_type
                ]["asset_id"],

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
                "creator_factory_"
                "content_"
                f"{position:02d}_"
                + asset_id.replace(
                    "-",
                    "",
                )[:12]
            )

            progress(
                "ITEM_START",
                message=(
                    f"{position}/"
                    f"{len(items)} "
                    f"{item['scene_id']}"
                ),
            )

            prompt = build_prompt(
                reference_filenames=[
                    local_anchors[
                        reference_key
                    ]
                    for reference_key
                    in reference_keys
                ],
                instruction=(
                    item[
                        "instruction"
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
                f"{len(items)}: "
                f"{item['scene_id']} "
                f"from {anchor_type}"
            )

            (
                prompt_id,
                history,
            ) = run_prompt(
                prompt
            )

            candidate_path = find_output(
                comfy_dir=comfy_dir,
                history=history,
            )

            output_path = (
                candidate_path
            )

            result[
                "prompt_id"
            ] = prompt_id

            result[
                "candidate_prompt_id"
            ] = prompt_id

            if (
                str(
                    item.get(
                        "composite_mode"
                    )
                    or ""
                )
                == "PLATE_PRESERVE"
            ):
                progress(
                    "ITEM_SEGMENTING",
                    message=(
                        f"{position}/"
                        f"{len(items)} "
                        f"{item['scene_id']}"
                    ),
                )

                candidate_input_name = (
                    "creator_factory_"
                    "candidate_"
                    + asset_id.replace(
                        "-",
                        "",
                    )[:12]
                    + ".png"
                )

                candidate_input_path = (
                    comfy_dir
                    / "input"
                    / candidate_input_name
                )

                shutil.copy2(
                    candidate_path,
                    candidate_input_path,
                )

                mask_prefix = (
                    "creator_factory_"
                    "mask_"
                    + asset_id.replace(
                        "-",
                        "",
                    )[:12]
                )

                sam_graph = (
                    build_sam_mask_prompt(
                        candidate_filename=
                            candidate_input_name,

                        sam_prompt=
                            str(
                                item.get(
                                    "sam_prompt"
                                )
                                or "human"
                            ),

                        filename_prefix=
                            mask_prefix,
                    )
                )

                (
                    sam_prompt_id,
                    sam_history,
                ) = run_prompt(
                    sam_graph
                )

                mask_path = find_output(
                    comfy_dir=
                        comfy_dir,

                    history=
                        sam_history,

                    save_node_id=
                        "6",
                )

                plate_reference_key = str(
                    item[
                        "plate_reference_key"
                    ]
                )

                plate_path = (
                    comfy_dir
                    / "input"
                    / local_anchors[
                        plate_reference_key
                    ]
                )

                final_path = (
                    comfy_dir
                    / "output"
                    / (
                        "creator_factory_"
                        "plate_composite_"
                        + asset_id.replace(
                            "-",
                            "",
                        )[:12]
                        + ".png"
                    )
                )

                progress(
                    "ITEM_COMPOSITING",
                    message=(
                        f"{position}/"
                        f"{len(items)} "
                        f"{item['scene_id']}"
                    ),
                )

                composite_info = (
                    composite_plate(
                        plate_path=
                            plate_path,

                        candidate_path=
                            candidate_path,

                        mask_path=
                            mask_path,

                        output_path=
                            final_path,

                        dilation_px=
                            int(
                                (
                                    item.get(
                                        "recipe"
                                    )
                                    or {}
                                ).get(
                                    "mask_dilate_px",
                                    4,
                                )
                            ),

                        blur_px=
                            float(
                                (
                                    item.get(
                                        "recipe"
                                    )
                                    or {}
                                ).get(
                                    "mask_blur_px",
                                    2.0,
                                )
                            ),
                    )
                )

                output_path = (
                    final_path
                )

                result[
                    "sam_prompt_id"
                ] = sam_prompt_id

                result[
                    "composite_mode"
                ] = "PLATE_PRESERVE"

                result[
                    "plate_reference_key"
                ] = plate_reference_key

                result[
                    "composite_info"
                ] = composite_info

            output_bytes = (
                upload_output(
                    path=output_path,
                    url=item[
                        "output_put_url"
                    ],
                )
            )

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

            progress(
                "ITEM_DONE",
                message=(
                    f"{position}/"
                    f"{len(items)} "
                    f"{item['scene_id']}"
                ),
            )

        except Exception as exc:
            result["error"] = (
                f"{type(exc).__name__}: "
                f"{exc}"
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
                f"Item {position} "
                f"failed: {exc!r}"
            )

            progress(
                "ITEM_FAILED",
                message=(
                    f"{position}/"
                    f"{len(items)}: "
                    f"{type(exc).__name__}: "
                    f"{exc}"
                )[:500],
            )

        payload[
            "results"
        ].append(
            result
        )

        if (
            not result["ok"]
            and fail_fast
        ):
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

    progress(
        "FINAL_CALLBACK_READY",
        message=(
            f"completed="
            f"{payload['completed_count']} "
            f"failed="
            f"{payload['failed_count']}"
        ),
    )

    if payload[
        "batch_ok"
    ]:
        log(
            "Content batch completed "
            "successfully"
        )

    else:
        log(
            "Content batch completed "
            "with failures"
        )

except Exception as exc:
    payload[
        "batch_error"
    ] = (
        f"{type(exc).__name__}: "
        f"{exc}"
    )

    log(
        "Content batch fatal error: "
        + payload[
            "batch_error"
        ]
    )

    try:
        log_path = Path(
            "/workspace/"
            "comfyui-content-batch.log"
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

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


COMFY_URL = "http://127.0.0.1:8188"


def log(message: str) -> None:
    print(
        f"[flux-worker] {message}",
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
    method: str = "GET",
    data=None,
    headers=None,
    timeout: int = 30,
):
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
            f"HTTP {exc.code} "
            f"{url}: {error_body}"
        ) from exc


def callback(payload: dict) -> None:
    callback_url = env_required(
        "CF_CALLBACK_URL"
    )

    token = env_required(
        "CF_WORKER_TOKEN"
    )

    data = json.dumps(
        payload
    ).encode("utf-8")

    last_error = None

    for attempt in range(12):
        try:
            request = urllib.request.Request(
                callback_url,
                data=data,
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
                body = response.read().decode(
                    "utf-8",
                    errors="replace",
                )

                log(
                    f"callback HTTP "
                    f"{response.status}: "
                    f"{body}"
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


def download_verified(
    url: str,
    expected_sha256: str,
    destination: Path,
) -> dict:
    destination.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temp = destination.with_suffix(
        destination.suffix + ".part"
    )

    temp.unlink(
        missing_ok=True
    )

    log(
        f"Downloading {destination.name}"
    )

    sha = hashlib.sha256()

    downloaded = 0
    next_report = 1024 ** 3

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent":
                "creator-factory-worker/0.2.0",
        },
    )

    with urllib.request.urlopen(
        request,
        timeout=120,
    ) as response:
        with temp.open("wb") as output:
            while True:
                chunk = response.read(
                    8 * 1024 * 1024
                )

                if not chunk:
                    break

                output.write(chunk)
                sha.update(chunk)

                downloaded += len(chunk)

                if downloaded >= next_report:
                    log(
                        f"{destination.name}: "
                        f"{downloaded / 1024**3:.1f} GiB"
                    )

                    next_report += (
                        1024 ** 3
                    )

    actual_sha256 = sha.hexdigest()

    if (
        actual_sha256.lower()
        != expected_sha256.lower()
    ):
        temp.unlink(
            missing_ok=True
        )

        raise RuntimeError(
            f"SHA256 mismatch for "
            f"{destination.name}: "
            f"expected={expected_sha256} "
            f"actual={actual_sha256}"
        )

    temp.replace(
        destination
    )

    log(
        f"{destination.name}: "
        f"SHA256 OK"
    )

    return {
        "name": destination.name,
        "bytes": downloaded,
        "sha256": actual_sha256,
    }


def wait_for_comfy(
    process,
    log_path: Path,
):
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
            return http_json(
                COMFY_URL
                + "/system_stats",
                timeout=5,
            )

        except Exception as exc:
            last_error = exc
            time.sleep(2)

    raise RuntimeError(
        "ComfyUI startup timeout: "
        + repr(last_error)
    )


def check_nodes():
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
            + ", ".join(missing)
        )

    return required


def build_prompt(
    prompt_text: str,
    width: int,
    height: int,
    seed: int,
):
    return {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name":
                    "flux-2-klein-9b-fp8.safetensors",
                "weight_dtype":
                    "default",
            },
        },

        "2": {
            "class_type": "CLIPLoader",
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
            "class_type": "VAELoader",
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
                    "",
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
                    "creator_factory_flux_smoke",
            },
        },
    }


def run_prompt(
    prompt: dict,
):
    result = http_json(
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

    prompt_id = result.get(
        "prompt_id"
    )

    if not prompt_id:
        raise RuntimeError(
            "ComfyUI returned no "
            f"prompt_id: {result}"
        )

    log(
        f"ComfyUI prompt_id="
        f"{prompt_id}"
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

            status_str = status.get(
                "status_str"
            )

            if status_str == "error":
                raise RuntimeError(
                    "ComfyUI execution "
                    f"failed: {entry}"
                )

        time.sleep(2)

    raise RuntimeError(
        "ComfyUI generation timeout"
    )


def find_output(
    comfy_dir: Path,
    history: dict,
):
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

    filename = image["filename"]
    subfolder = image.get(
        "subfolder",
        "",
    )

    path = (
        comfy_dir
        / "output"
        / subfolder
        / filename
    )

    if not path.is_file():
        raise RuntimeError(
            f"Output file missing: {path}"
        )

    return path


def upload_output(
    path: Path,
):
    url = env_required(
        "CF_OUTPUT_PUT_URL"
    )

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
            timeout=120,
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
            f"HTTP {exc.code}: "
            f"{body}"
        ) from exc

    return len(data)


payload = {
    "label":
        os.environ.get("CF_LABEL"),

    "instance_id":
        os.environ.get("CONTAINER_ID"),

    "hostname":
        socket.gethostname(),

    "comfyui_ok":
        False,

    "flux_ok":
        False,
}


try:
    log(
        "Creator Factory "
        "FLUX worker 0.2.0"
    )

    try:
        payload["nvidia_smi"] = (
            subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu="
                    "name,memory.total,driver_version",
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

    if not torch.cuda.is_available():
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

    model_results = []

    model_results.append(
        download_verified(
            env_required(
                "CF_FLUX_MODEL_URL"
            ),
            env_required(
                "CF_FLUX_MODEL_SHA256"
            ),
            comfy_dir
            / "models"
            / "diffusion_models"
            / "flux-2-klein-9b-fp8.safetensors",
        )
    )

    model_results.append(
        download_verified(
            env_required(
                "CF_QWEN_URL"
            ),
            env_required(
                "CF_QWEN_SHA256"
            ),
            comfy_dir
            / "models"
            / "text_encoders"
            / "qwen_3_8b_fp8mixed.safetensors",
        )
    )

    model_results.append(
        download_verified(
            env_required(
                "CF_VAE_URL"
            ),
            env_required(
                "CF_VAE_SHA256"
            ),
            comfy_dir
            / "models"
            / "vae"
            / "flux2-vae.safetensors",
        )
    )

    payload[
        "model_downloads"
    ] = model_results

    log_path = Path(
        "/workspace/"
        "comfyui-flux.log"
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

    stats = wait_for_comfy(
        process,
        log_path,
    )

    payload["comfyui_ok"] = True
    payload[
        "comfyui_system_stats"
    ] = stats

    payload["nodes_checked"] = (
        check_nodes()
    )

    prompt_text = os.environ.get(
        "CF_PROMPT",
        (
            "Editorial still-life photograph "
            "of a luxury perfume bottle on "
            "dark stone, soft window light, "
            "realistic glass reflections, "
            "high-end product photography"
        ),
    )

    width = int(
        os.environ.get(
            "CF_WIDTH",
            "1024",
        )
    )

    height = int(
        os.environ.get(
            "CF_HEIGHT",
            "1024",
        )
    )

    seed = int(
        os.environ.get(
            "CF_SEED",
            "424242",
        )
    )

    prompt = build_prompt(
        prompt_text,
        width,
        height,
        seed,
    )

    started = time.time()

    (
        prompt_id,
        history,
    ) = run_prompt(
        prompt
    )

    payload[
        "generation_seconds"
    ] = round(
        time.time() - started,
        3,
    )

    payload[
        "prompt_id"
    ] = prompt_id

    output_path = find_output(
        comfy_dir,
        history,
    )

    payload[
        "output_bytes"
    ] = upload_output(
        output_path
    )

    payload[
        "output_key"
    ] = env_required(
        "CF_OUTPUT_KEY"
    )

    payload["width"] = width
    payload["height"] = height
    payload["seed"] = seed

    payload["flux_ok"] = True

    log(
        "FLUX generation complete"
    )

except Exception as exc:
    payload["flux_error"] = repr(
        exc
    )

    log(
        "FLUX worker failed: "
        + repr(exc)
    )

    try:
        log_path = Path(
            "/workspace/"
            "comfyui-flux.log"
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

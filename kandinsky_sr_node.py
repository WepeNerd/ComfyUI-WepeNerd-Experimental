from pathlib import Path

import torch
from torch.nn import functional as F

import folder_paths
from comfy import model_management as mm
from comfy.utils import ProgressBar
from comfy_api.latest import io
from comfy_execution.graph_utils import GraphBuilder

NAME = "Kandinsky-ImageSR-2.0"
REPO = f"kandinskylab/{NAME}"
REVISION = "7b97cf49816622f60b1b5282dab0e1d24b553171"
WEIGHT_FILE = "diffusion_pytorch_model.safetensors"
INT8_FILE = f"{NAME}-INT8-ConvRot.safetensors"
SCALES = {"2x": 2, "4x": 4, "1x (enhance)": 1}
TILE = 1024
VAE_SCALE = 0.3611
Models = io.Custom("WN_KANDINSKY_SR_MODELS")


def model_paths(weights, download):
    if weights not in ("BF16", "INT8 ConvRot"):
        raise ValueError("Unknown KandinskySR weight format.")
    quantized = weights == "INT8 ConvRot"
    root = Path(folder_paths.models_dir) / "kandinsky_sr"
    roots = [Path(p) for p in folder_paths.folder_names_and_paths.get("kandinsky_sr", ([],))[0]]
    bundles = [p / NAME for p in [*roots, root]]
    transformer = folder_paths.get_full_path("diffusion_models", INT8_FILE if quantized else f"{NAME}-BF16.safetensors")
    vae = folder_paths.get_full_path("vae", f"{NAME}-VAE.safetensors")
    if not transformer and not quantized:
        transformer = next((p for b in bundles if (p := b / "transformer" / WEIGHT_FILE).is_file()), None)
    if not vae:
        vae = next((p for b in bundles if (p := b / "vae" / WEIGHT_FILE).is_file()), None)
    if quantized and not transformer:
        raise FileNotFoundError(f"Create {INT8_FILE} in models/diffusion_models using tools/convert_kandinsky_sr.py, or select BF16.")
    if not transformer or not vae:
        if not download:
            raise FileNotFoundError("KandinskySR weights are missing. Enable 'download missing weights' in advanced settings or install the files in the node guide.")
        from huggingface_hub import hf_hub_download

        target = root / NAME
        if not transformer:
            transformer = hf_hub_download(REPO, f"transformer/{WEIGHT_FILE}", revision=REVISION, local_dir=target)
        if not vae:
            vae = hf_hub_download(REPO, f"vae/{WEIGHT_FILE}", revision=REVISION, local_dir=target)
    return transformer, vae


def tile_starts(length, tile, stride):
    last = max(0, length - tile)
    return [*range(0, last, stride), last]


def blend_axis(starts, index, size, factor):
    # Taper only where another tile contributes. This also covers zero overlap.
    window = torch.hann_window(size, device="cpu")
    half = size // 2
    if index == 0 or (starts[index] - starts[index - 1]) * factor >= size:
        window[:half] = 1
    if index == len(starts) - 1 or (starts[index + 1] - starts[index]) * factor >= size:
        window[half:] = 1
    return window


def prepare_tiles(image, ys, xs, factor):
    tile = TILE // factor
    for y in ys:
        for x in xs:
            mm.throw_exception_if_processing_interrupted()
            pixels = image[None, y:y + tile, x:x + tile, :3].movedim(-1, 1).float()
            if pixels.shape[1] == 1:
                pixels = pixels.expand(-1, 3, -1, -1)
            h, w = pixels.shape[-2:]
            if (h, w) != (tile, tile):
                pixels = F.pad(pixels, (0, tile - w, 0, tile - h), mode="replicate")
            if factor != 1:
                pixels = F.interpolate(pixels, size=(TILE, TILE), mode="bicubic", align_corners=False)
            yield pixels.clamp(0, 1).movedim(1, -1)


def upscale_batch(image, factor, overlap, process_tiles):
    batch, height, width, channels = image.shape
    if channels not in (1, 3, 4):
        raise ValueError("KandinskySR expects a grayscale, RGB or RGBA image.")
    tile = TILE // factor
    stride = max(1, int(tile * (1 - overlap)))
    ys, xs = (tile_starts(length, tile, stride) for length in (height, width))
    wy, wx = ([blend_axis(starts, i, TILE, factor) for i in range(len(starts))] for starts in (ys, xs))
    oh, ow = height * factor, width * factor
    result = torch.empty((batch, oh, ow, 4 if channels == 4 else 3), device="cpu", dtype=torch.float32)
    # Overlap weights are separable. Store two vectors instead of a full output-size map.
    totals = []
    for length, starts, windows in ((oh, ys, wy), (ow, xs, wx)):
        total = torch.zeros(length)
        for start, window in zip(starts, windows):
            segment = total[start * factor:start * factor + TILE]
            segment.add_(window[:len(segment)])
        totals.append(total)
    pbar = ProgressBar(3 * batch * len(xs) * len(ys))
    for b in range(batch):
        rgb = result[b, :, :, :3]
        rgb.zero_()
        predictions = process_tiles(prepare_tiles(image[b], ys, xs, factor), pbar)
        for iy, y in enumerate(ys):
            for ix, x in enumerate(xs):
                mm.throw_exception_if_processing_interrupted()
                h, w = min(tile, height - y), min(tile, width - x)
                pred = next(predictions)[0, :h * factor, :w * factor].float().cpu()
                weight = wy[iy][:h * factor, None] * wx[ix][None, :w * factor]
                rgb[y * factor:(y + h) * factor, x * factor:(x + w) * factor].addcmul_(pred, weight[..., None])
                pbar.update(1)
        rgb.div_(totals[0][:, None, None]).div_(totals[1][None, :, None]).clamp_(0, 1)
        if channels == 4:
            alpha = image[b:b + 1, ..., 3:4].movedim(-1, 1).float()
            result[b, ..., 3] = F.interpolate(alpha, size=(oh, ow), mode="bilinear", align_corners=False)[0, 0]
    return result


def image_controls(raw_link=False):
    return [
        io.Image.Input("image", raw_link=raw_link),
        io.Combo.Input("scale", options=list(SCALES), default="2x"),
        io.Int.Input("creativity", default=4, min=0, max=8, tooltip="Lower values stay closer to the source. Higher values synthesize more texture."),
        io.Float.Input("overlap", default=0.25, min=0, max=0.75, step=0.05, advanced=True,
                       tooltip="Fraction shared between adjacent tiles. More overlap smooths seams and takes longer."),
    ]


def model_controls():
    return [
        io.Combo.Input("weights", options=["BF16", "INT8 ConvRot"], default="BF16", advanced=True),
        io.Boolean.Input("download_if_missing", display_name="download missing weights", default=False, advanced=True,
                         tooltip="Fetch the official transformer and VAE as needed (up to 7.54 GiB)."),
    ]


class WN_KandinskySRUpscale(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="WN_KandinskySRUpscale", display_name="KandinskySR Upscale (WepeNerd)",
            category="WepeNerd/Image", search_aliases=["Kandinsky ImageSR", "super resolution", "enhance"],
            description="Enhance or upscale an image with Kandinsky ImageSR 2.0. Large images are processed in overlapping tiles.",
            inputs=image_controls(raw_link=True) + model_controls(),
            outputs=[io.Image.Output()], enable_expand=True,
        )

    @classmethod
    def execute(cls, image, scale, creativity, weights="BF16", overlap=0.25, download_if_missing=False):
        # Give the executor a separately cacheable loader behind the one-node UI.
        graph = GraphBuilder()
        loader = graph.node("WN_KandinskySRLoad", weights=weights, download_if_missing=download_if_missing)
        run = graph.node("WN_KandinskySRRun", models=loader.out(0), image=image, scale=scale,
                         creativity=creativity, overlap=overlap)
        return io.NodeOutput(run.out(0), expand=graph.finalize())


class WN_KandinskySRLoad(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="WN_KandinskySRLoad", category="WepeNerd/Image", is_dev_only=True,
                         inputs=model_controls(), outputs=[Models.Output()])

    @classmethod
    def execute(cls, weights, download_if_missing):
        from .kandinsky_sr_model import load_models

        paths = model_paths(weights, download_if_missing)
        return io.NodeOutput(load_models(*paths, quantized=weights == "INT8 ConvRot"))


class WN_KandinskySRRun(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="WN_KandinskySRRun", category="WepeNerd/Image", is_dev_only=True,
                         inputs=[Models.Input("models"), *image_controls()], outputs=[io.Image.Output()])

    @classmethod
    def execute(cls, models, image, scale, creativity, overlap):
        from .kandinsky_sr_model import BAKED_TIMESTEPS, TIMESTEPS

        factor = SCALES[scale]
        if not 0 <= creativity <= 8 or not 0 <= overlap < 1:
            raise ValueError("Creativity must be 0–8 and tile overlap must be in [0, 1).")
        patcher, vae = models
        timestep = TIMESTEPS[factor][creativity]
        row = BAKED_TIMESTEPS.index(timestep)
        device = patcher.load_device

        def process_tiles(tiles, pbar):
            # Swap the VAE and transformer by phase rather than on every tile.
            latents = []
            for pixels in tiles:
                latents.append(vae.encode(pixels).to(device="cpu", dtype=torch.float32))
                pbar.update(1)
            mm.load_models_gpu([patcher], memory_required=1024 ** 3)
            for i, latent in enumerate(latents):
                mm.throw_exception_if_processing_interrupted()
                scaled = latent.to(device).mul_(VAE_SCALE)
                with torch.autocast("cuda", dtype=torch.bfloat16):
                    flow = patcher.model(scaled.bfloat16(), row)
                latents[i] = scaled.add_(flow.float(), alpha=-timestep).div_(VAE_SCALE).cpu()
                pbar.update(1)
            for latent in latents:
                mm.throw_exception_if_processing_interrupted()
                yield vae.decode(latent)

        return io.NodeOutput(upscale_batch(image, factor, overlap, process_tiles))

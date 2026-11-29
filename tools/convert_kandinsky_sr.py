"""Convert the official ImageSR 2.0 BF16 checkpoint to ComfyUI INT8 ConvRot."""

import argparse
import json
import os
from pathlib import Path
import tempfile

import torch
from comfy_kitchen.tensor.int8 import TensorWiseINT8Layout
from safetensors import safe_open
from safetensors.torch import save_file


PROJECTIONS = ("self_attention.to_query", "self_attention.to_key", "self_attention.to_value",
               "self_attention.out_layer", "feed_forward.in_layer", "feed_forward.out_layer")


def convert(source, output, device):
    if output.exists():
        raise FileExistsError(f"Choose a new output path. {output} already exists.")
    targets = {f"visual_transformer_blocks.{i}.{proj}.weight" for i in range(50) for proj in PROJECTIONS}
    marker = torch.tensor(list(json.dumps({"format": "int8_tensorwise", "convrot": True,
                                           "convrot_groupsize": 256}).encode()), dtype=torch.uint8)
    tensors = {}
    with safe_open(source, framework="pt", device="cpu") as checkpoint:
        if (not targets.issubset(checkpoint.keys()) or
                "visual_transformer_blocks.0.visual_modulation_table" not in checkpoint.keys()):
            raise ValueError("Expected the single-file, baked-modulation Kandinsky ImageSR 2.0 transformer.")
        for name in checkpoint.keys():
            weight = checkpoint.get_tensor(name)
            if name not in targets:
                tensors[name] = weight
                continue
            if weight.dtype != torch.bfloat16:
                raise ValueError(f"Expected BF16 for {name}, got {weight.dtype}.")
            data, params = TensorWiseINT8Layout.quantize(
                weight.to(device=device, dtype=torch.float32), per_channel=True, convrot=True, convrot_groupsize=256
            )
            prefix = name.removesuffix(".weight")
            tensors[name] = data.cpu()
            tensors[prefix + ".weight_scale"] = params.scale.cpu()
            tensors[prefix + ".comfy_quant"] = marker.clone()
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".partial", delete=False) as tmp:
            partial = Path(tmp.name)
        try:
            save_file(tensors, str(partial), metadata=checkpoint.metadata())
            os.link(partial, output)  # Publish a complete file without replacing an existing one.
        finally:
            partial.unlink(missing_ok=True)
    print(f"Converted {len(targets)} projections. {output} ({output.stat().st_size / 2**30:.2f} GiB)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = parser.parse_args()
    convert(args.source, args.output, args.device)

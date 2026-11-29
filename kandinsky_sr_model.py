"""ComfyUI adapter for the 26-timestep, baked-modulation ImageSR 2.0 weights."""

import torch
from torch import nn
from torch.nn import functional as F

import comfy.ops
import comfy.sd
import comfy.utils
from comfy import model_management as mm, model_patcher, model_prefetch
from comfy.ldm.flux.layers import EmbedND
from comfy.ldm.flux.math import apply_rope1
from comfy.ldm.kandinsky5.model import FeedForward, Modulation, SelfAttention, VisualEmbeddings


TIMESTEPS = {
    1: (.005, .015, .025, .035, .05, .07, .086, .10, .118),
    2: (.07, .086, .118, .134, .15, .18, .21, .27, .30),
    4: (.17, .1885, .207, .2255, .244, .278, .312, .346, .38),
}
# The released tables include two extra rows from the original 1x calibration.
BAKED_TIMESTEPS = sorted({.01, .02}.union(*TIMESTEPS.values()))


class ImageSRAttention(SelfAttention):
    def _compute_qk(self, x, freqs, proj_fn, norm_fn):
        qk = proj_fn(x).reshape(*x.shape[:-1], self.num_heads, self.head_dim)
        return apply_rope1(norm_fn(qk.float()).to(x.dtype), freqs)


class BakedBlock(nn.Module):
    def __init__(self, settings):
        super().__init__()
        self.self_attention = ImageSRAttention(2560, 128, settings)
        self.feed_forward = FeedForward(2560, 10240, settings)
        self.register_buffer("visual_modulation_table", torch.empty(len(BAKED_TIMESTEPS), 6 * 2560))
        self.register_buffer("xattn_bias_table", torch.empty(len(BAKED_TIMESTEPS), 2560))

    def forward(self, x, row, rope):
        attn_shift, attn_scale, attn_gate, ff_shift, ff_scale, ff_gate = (
            self.visual_modulation_table[row].to(device=x.device, dtype=torch.float32).chunk(6)
        )
        norm = F.layer_norm(x.float(), (x.shape[-1],))
        h = self.self_attention(torch.addcmul(attn_shift, norm, attn_scale + 1).to(x.dtype), rope)
        x = torch.addcmul(x.float(), attn_gate, h.float()).to(x.dtype)
        x = (x.float() + self.xattn_bias_table[row].to(x.device)).to(x.dtype)
        norm = F.layer_norm(x.float(), (x.shape[-1],))
        h = self.feed_forward(torch.addcmul(ff_shift, norm, ff_scale + 1).to(x.dtype))
        return torch.addcmul(x.float(), ff_gate, h.float()).to(x.dtype)


class OutputLayer(nn.Module):
    def __init__(self, settings):
        super().__init__()
        self.modulation = Modulation(512, 2560, 2, settings)
        self.out_layer = settings["operations"].Linear(2560, 64)

    def forward(self, x, time_embed):
        shift, scale = self.modulation(time_embed).float().chunk(2, dim=-1)
        norm = F.layer_norm(x.float(), (x.shape[-1],))
        x = self.out_layer(torch.addcmul(shift, norm, scale + 1).to(x.dtype))
        b, _, h, w, _ = x.shape
        return x.reshape(b, h, w, 16, 2, 2).permute(0, 3, 1, 4, 2, 5).reshape(b, 16, h * 2, w * 2)


class KandinskySRTransformer(nn.Module):
    def __init__(self, block_ops, quantized):
        super().__init__()
        settings = {"operations": comfy.ops.manual_cast}
        self.visual_embeddings = VisualEmbeddings(64, 2560, (1, 2, 2), settings)
        # Quantized Linear reads its weight onto its explicit factory device at load.
        block_settings = {"operations": block_ops, "device": "cpu" if quantized else "meta"}
        self.visual_transformer_blocks = nn.ModuleList(BakedBlock(block_settings) for _ in range(50))
        self.out_layer = OutputLayer(settings)
        self.rope = EmbedND(128, 10000, [32, 48, 48])
        self.register_buffer("time_embed_table", torch.empty(len(BAKED_TIMESTEPS), 512))

    def forward(self, latent, row):
        x = self.visual_embeddings(latent.unsqueeze(2))
        shape = x.shape
        t, y, z = (torch.arange(n, device=x.device) for n in shape[1:4])
        coords = torch.stack(torch.meshgrid(t, y, z, indexing="ij"), dim=-1).reshape(1, -1, 3)
        rope = self.rope(coords).movedim(1, 2)
        x = x.flatten(1, 3)
        queue = model_prefetch.make_prefetch_queue(list(self.visual_transformer_blocks), x.device, {})
        for block in self.visual_transformer_blocks:
            model_prefetch.prefetch_queue_pop(queue, x.device, block, x.dtype)
            x = block(x, row, rope)
        model_prefetch.prefetch_queue_pop(queue, x.device, None)
        return self.out_layer(x.reshape(shape), self.time_embed_table[row:row + 1].to(x.device))


def load_models(transformer_path, vae_path, quantized):
    device = mm.get_torch_device()
    if device.type != "cuda" or not mm.should_use_bf16(device):
        raise RuntimeError("Kandinsky ImageSR 2.0 requires a GPU with CUDA-compatible BF16 support.")
    if quantized and not mm.supports_int8_compute(device):
        raise RuntimeError("This GPU cannot run native INT8 ConvRot. Select BF16 weights.")
    ops = comfy.ops.mixed_precision_ops(compute_dtype=torch.bfloat16) if quantized else comfy.ops.manual_cast
    sd = comfy.utils.load_torch_file(str(transformer_path))
    if sd.get("visual_transformer_blocks.0.visual_modulation_table", torch.empty(0)).shape != (26, 15360):
        raise ValueError("Use the 26-timestep baked Kandinsky ImageSR 2.0 transformer. See the node guide.")
    with torch.device("meta"):
        model = KandinskySRTransformer(ops, quantized)
    model.load_state_dict(sd, assign=True, strict=True)
    patcher = model_patcher.ModelPatcher(model.eval(), device, mm.unet_offload_device())
    vae = comfy.sd.VAE(sd=comfy.utils.load_torch_file(str(vae_path)), dtype=torch.bfloat16)
    return patcher, vae

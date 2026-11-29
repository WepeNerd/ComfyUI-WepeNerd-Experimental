import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
import comfy.cli_args
comfy.cli_args.args.cpu = True

import kandinsky_sr_node as sr


class KandinskySRTests(unittest.TestCase):
    def test_creativity_changes_only_the_render_inputs(self):
        for creativity in (0, 8):
            plan = sr.WN_KandinskySRUpscale.execute(["source", 0], "4x", creativity, "INT8 ConvRot")
            loader, run = plan.expand.values()
            self.assertEqual(loader["inputs"], {"weights": "INT8 ConvRot", "download_if_missing": False})
            self.assertEqual(run["inputs"]["image"], ["source", 0])
            self.assertEqual(run["inputs"]["creativity"], creativity)
            self.assertIn(run["inputs"]["models"][0], plan.expand)
            self.assertEqual(plan.expand[plan.result[0][0]], run)

    def test_constant_tiles_cover_edges_and_preserve_batch(self):
        for factor, overlap in ((1, 0.25), (2, 0), (4, 0.5)):
            with self.subTest(factor=factor), patch.object(sr, "TILE", 16):
                images = torch.tensor([0.25, 0.8]).view(2, 1, 1, 1).expand(2, 7, 35, 3)
                out = sr.upscale_batch(images, factor, overlap, lambda tiles, pbar: tiles)
                self.assertEqual(out.shape, (2, 7 * factor, 35 * factor, 3))
                torch.testing.assert_close(out, images[:, :1, :1].expand_as(out))

    def test_identity_preserves_odd_sized_nonuniform_image(self):
        with patch.object(sr, "TILE", 16):
            image = torch.rand(1, 23, 37, 3)
            torch.testing.assert_close(sr.upscale_batch(image, 1, .25, lambda tiles, pbar: tiles), image)

    def test_alpha_and_grayscale(self):
        with patch.object(sr, "TILE", 16):
            gray = torch.rand(1, 1, 3, 1)
            out = sr.upscale_batch(gray, 1, .25, lambda tiles, pbar: tiles)
            torch.testing.assert_close(out, gray.expand_as(out))
            rgba = torch.rand(1, 5, 7, 4)
            out = sr.upscale_batch(rgba, 4, .25, lambda tiles, pbar: map(torch.zeros_like, tiles))
            alpha = torch.nn.functional.interpolate(rgba[..., 3:4].movedim(-1, 1), scale_factor=4,
                                                    mode="bilinear", align_corners=False)
            torch.testing.assert_close(out[..., 3], alpha[:, 0])
            self.assertEqual(out[..., :3].count_nonzero(), 0)

    def test_offline_lookup_and_missing_quant(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sr.folder_paths, "models_dir", tmp), \
                patch.object(sr.folder_paths, "folder_names_and_paths", {}), \
                patch.object(sr.folder_paths, "get_full_path", return_value=None):
            with self.assertRaisesRegex(FileNotFoundError, "download"):
                sr.model_paths("BF16", False)
            with self.assertRaisesRegex(FileNotFoundError, "convert"):
                sr.model_paths("INT8 ConvRot", True)
            paths = [Path(tmp, "kandinsky_sr", sr.NAME, part, sr.WEIGHT_FILE) for part in ("transformer", "vae")]
            for path in paths:
                path.parent.mkdir(parents=True)
                path.touch()
            self.assertEqual(sr.model_paths("BF16", False), tuple(paths))

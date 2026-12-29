# locmodel-image 5.1.0

Reference edits that actually work on reference-only recipes, and one version string everywhere.

## Why this release exists

5.0 could not edit an image on flux3-klein / flux2-klein without lying to you. The recipe
reports `init_image=false`, so the mask-less `edit_image` call was posted to `/sdcpp/v1/img_gen`,
the engine ignored `init_image`, and the request quietly became a plain text-to-image render —
same prompt, different person. On top of that, `ref_edit` — the tool that does work — declared
`ref_images` in `required` but not in `properties`, so any schema-validating MCP client refused to
send it at all.

## What changed

| Area | Before | 5.1.0 |
| --- | --- | --- |
| Mask-less `edit_image` on a ref recipe | posted `init_image`, engine ignored it, subject drifted | routes to `ref_images`, response says `channel=ref_images`, `guard=G1-autoswitch` |
| `ref_edit` contract | `ref_images` missing from `properties` | declared, plus `ref_fit` / `ref_max_pixels` |
| Channel decision inputs | hard-coded constants, empty on a cold process | live recipe via `effective_features`, adopted by the edit itself |
| `channel="img2img"` on an `init_image=false` recipe | degraded into text-to-image | `ref_images` + `guard=G1-explicit-override`, or `not_supported` when neither works |
| Output location | inside the MCP install dir | `~/Pictures/LocModel-MCP` (`output.dir` still wins) |
| Version | 4 constants, one stale at 2024-11-05 | `VERSION` file only, reported by every module |
| Recipe cache | permanent in-process | 300 s TTL, or explicit refresh |

## The four guards

1. **Capability first.** The channel comes from the running recipe, never from a release-time list.
2. **Explicit wins, but never degrades silently.** An explicit channel that the recipe cannot
   honour is either remapped with a reason, or refused with `not_supported`.
3. **No fallback.** A `ref_images` failure raises `edit_failed`. It is not retried as a masked or
   text-only render — that is how a face gets replaced.
4. **Nothing is dropped in the dark.** Every parameter that does not apply (`strength`,
   `mask_image`, `mask_blur`, `inpaint_padding`) is listed in `dropped_params`.

## Upgrading

- Callers that watched for `an edit needs a mask` should read `channel` / `guard` instead. The
  error is gone on reference-only recipes by design.
- If you relied on outputs landing in the install folder, set `output.dir` explicitly.
- Everything else is backward compatible; 24 tools, same names.

## Verification notes

- Contract: `tools/list` now exposes `ref_images` for `ref_edit`; `edit_image` and
  `redraw_image` accept `channel="ref_images"`.
- Channel matrix (stubbed recipe flags): 7/7 cases behave as specified, including the refusal path.
- Live engine (flux3-klein, `init_image=false`, `ref_images=true`): cold process, `edit_image` and
  `redraw_image` both resolve to `ref_images` with `G1-autoswitch`; a 512×512 / 4-step ref render
  completes in ~5 s and keeps the subject. 768×768 and larger failed on this 8 GB card while the
  engine held ~7.7 GB — free VRAM, not the code path.

---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 798659b1f59514cb753b383c1f423b09_eb10a0dd00e811f2912e5254009b0b6d
    ReservedCode1: yx6Qz4Hqrz0SUndu3ownZiwPNqPA7ywaihjKbFBptJMI+AoYTGIJJj+NPBoJUaFdtQVsqe6xdRkIKbfdYG3SSXFZ8ZpAbcWBpIGLchlkj66FXvKHKLHYaztY3FKorrJu1qcbeGZpcb66Q5OYAwjqnD5BuEVHytZetM7RqwQE1M3mpyBn0Axo4nkgx3Q=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 798659b1f59514cb753b383c1f423b09_eb10a0dd00e811f2912e5254009b0b6d
    ReservedCode2: yx6Qz4Hqrz0SUndu3ownZiwPNqPA7ywaihjKbFBptJMI+AoYTGIJJj+NPBoJUaFdtQVsqe6xdRkIKbfdYG3SSXFZ8ZpAbcWBpIGLchlkj66FXvKHKLHYaztY3FKorrJu1qcbeGZpcb66Q5OYAwjqnD5BuEVHytZetM7RqwQE1M3mpyBn0Axo4nkgx3Q=
---

# locmodel-image-MCP v5.0.0 — release notes

**Synced with LocModel 3.9.0** (sd-server `master-1173-95bb623-cuda`). Nothing in the previous 19
tools changed name or meaning. Five read/write paths were added, and the parameter ranges now come
from the engine instead of from 3.6-era constants.

---

## 中文摘要

v5.0.0 是对 LocModel 3.9 的适配版。3.9 做了三件影响本桥接器的事：删掉了 4.1 还在探测的
`/models/load`、`/models/switch` 接口；在二进制里把 `sample_steps` 收紧到 1–100、`batch_count`
收紧到 1–8；`/sdcpp/v1/capabilities` 开始上报实时上限。

因此 v5.0.0 的核心变化是：**参数上限不再靠猜，模式切换不再只能靠手点 GUI。**

| 变化 | 影响的工具 | 说明 |
| --- | --- | --- |
| 步数上限钳制 | `generate_image` / `edit_image` / `redraw_image` / `ref_edit` / `generate_video` | `steps`、`hires_steps`、`high_noise_steps` 超过 100 会被钳到 100，并回告 `clamped: steps 150 -> 100 (engine range 1 .. 100)` |
| 上限改由引擎提供 | 全部 | `min/max_width`、`min/max_height`、`max_batch_count`、`max_upscale_*` 从 `engine_capabilities` 读取 |
| 模式切换可编程 | 新增 `switch_mode` | `plan` 只读、`auto` 杀进程重启到目标模型（需 `confirm=true`，失败回滚）、`manual` 只给 GUI 步骤 |
| `load_model` 语义化 | `load_model` | 签名不变，不再打 4 个在 3.9 上返回 404 的接口；改为如实告知"已加载 / 需 `switch_mode`" |
| 能力与权重可自检 | 新增 `engine_capabilities`、`list_model_files`、`refresh_models` | 引擎 `/model-files` 恒返回空时，回退扫描引擎自己的 `--model-dir` 并标注来源 |
| DGL 只读 | 新增 `list_dgl_scripts` | 只列脚本；脚本执行是代码路径而非参数，留到 5.1 |

升级方式：替换仓库后重跑安装脚本即可，无需改 MCP 配置；已有 19 个工具调用方式完全不变。

---

## English summary

| Change | Affected tools | Notes |
| --- | --- | --- |
| Step ceiling enforced | `generate_image`, `edit_image`, `redraw_image`, `ref_edit`, `generate_video` | `steps` / `hires_steps` / `high_noise_steps` clamp at 100 and report `clamped: steps 150 -> 100 (engine range 1 .. 100)` |
| Limits read from the engine | all | `engine_limits()` reports `64 .. 4096`, `max_batch_count 8`, `max_upscale 8192` as resolved from `/sdcpp/v1/capabilities` |
| Programmatic mode switch | new `switch_mode` | `plan` (read-only) / `auto` (restart engine, needs `confirm=true`, rolls back) / `manual` (GUI steps) |
| Honest `load_model` | `load_model` | same signature, no more 404 probes; says whether the model is already active and points at `switch_mode` |
| Introspection | new `engine_capabilities`, `list_model_files`, `refresh_models` | falls back to scanning the engine's `--model-dir` and labels `source` when `/model-files` returns empty |
| DGL read-only | new `list_dgl_scripts` | listing only; execution is a code path, deferred to 5.1 |

---

## Tool surface: 19 → 24

```
generate_image   ref_edit          edit_image        redraw_image
list_edit_models load_model        locmodel_status   list_models
engine_doctor    engine_discover   set_workflow_params
get_workflow_params                reset_workflow_params
generate_video   job_status        cancel_job        list_recipes
lipsync_status   lipsync_generate
-- new in 5.0.0 --
switch_mode      list_dgl_scripts  engine_capabilities
list_model_files refresh_models
```

## Parameter surface: 68 keys

`locmodel_workflow.SPEC` now carries 66 keys with a payload path (68 entries total, two are
aliases). The 14 added in this release: `ip_adapter_strength`, `upscale_repeats`, `fps`,
`video_frames`, `moe_boundary`, `vace_strength`, `embed_image_metadata`, and the eight
`high_noise_*` knobs used by the noise-refiner pipelines.

Keys the engine does not accept are stripped before the request leaves the bridge, and every
stripped or clamped key is reported back — no silent downgrades.

## Upgrade notes

- **No MCP config change.** The stdio entry point and env vars are untouched.
- **Existing calls keep working.** Old parameter names are still accepted; out-of-range values are
  clamped instead of rejected, so a saved `steps=150` workflow now renders at 100 and tells you so.
- **`switch_mode(action="auto")` kills the running engine.** It stops whatever is sampling or
  queued, restarts on the target model, and rolls back to the previous command line if the new
  engine never reports ready. Always run `plan` first — the first `auto` call without `confirm=true`
  returns the plan instead of acting.
- **Video still needs a `vid_gen` engine.** The difference is that the bridge can now switch it:
  `switch_mode(plan)` → `switch_mode(auto, confirm=true)` instead of "go click in the GUI".

## Verification on this machine

| Item | Result |
| --- | --- |
| `locmodel_status` | `version` 5.0.0, model `z_image_turbo-Q4_K`, `current_mode=img_gen` |
| `engine_capabilities` | `supported_modes=["img_gen"]`, `max_batch_count=8`, steps `1..100` |
| `generate_image` `steps=150` | clamped to 100, `clamped` line present |
| `generate_image` `count=20` | rejected, `exceeds the maximum batch count 8` |
| `generate_image` `width=1001` | aligned to 1000, `size aligned to a multiple of 8` |
| `load_model` | returns `already_loaded: true`, no 404 probes |
| `list_dgl_scripts` | `scripts=[]`, `why: the engine was started without --dgl-dir` |
| `switch_mode(action=auto)` without confirm | error, tells you to run `plan` then `confirm=true` |
| `switch_mode(action=manual)` | GUI steps, touches nothing |
*（内容由AI生成，仅供参考）*

---
name: micro-expression-video-generator
description: |
  根据角色图、分镜或情绪线索设计分时微表情，支持分镜提示词成稿后的表演复核与最小改动建议。
metadata:
  trigger-words: [micro-expression, character acting prompt, nuanced emotion performance, character performance, acting prompt, emotional acting, tearful composure]
---

# Micro-expression Performance

Use this Skill when the user wants a character's emotional acting to feel more natural, layered, and cinematic.

## Input Modes

- **Image mode**  a character image to continue from.
- **Script mode**  a script, shot prompt, or storyboard to enhance only the acting layer.
- **Emotion phrase mode**  a short feeling or scene cue.

## References

Start with the current shot, its trigger, and its duration. For a revision, reuse the confirmed acting notes and open only the reference needed for the unresolved question (for example, the tempo guide for a pause or the muscle library for a visible reaction). Consult additional references when the shot calls for them:

- `references/source-notes.md`
- `references/performance-prototype-library.md`
- `references/emotion-route-library.md`
- `references/muscle-dispatch-library.md`
- `references/video-prompt-guardrails.md`
- `references/tempo-density-guide.md`
- `references/climax-reset-patterns.md`

<a id="sd25-review"></a>

## 分镜提示词完成后的微表情复核

本插件的 sd25-pe 和 minimax-h3-design 分镜入口共用本流程。H3 以完成目标入口的素材、时长、声音及分镜自检的稿件为底稿，合并相关技能的表演检查，整轮只复核一次。先核对情绪是否有明确触发点、可见反应是否符合景别和镜头时长，再决定是否值得改。只读复核沿用已经确定的角色、表演强度和时长。空镜、纯道具镜头或表演已经合适时直接结束检查。

有具体建议时，在提示词正文之外逐处列出镜头时间、当前措辞、建议替换的最短文本和理由。随后用宿主的提问工具询问是否应用，可让用户选全部、指定条目或保留当前稿；没有提问工具时直接询问。等待用户明确选择。确认前交付的提示词及文件使用复核前的文本，不能先套用建议再问。收到同意后只替换获准的表演措辞，沿用原有对白、机位、时长、走位与素材职责及编号；如用户要求调整建议，先给修订建议再确认。此复核只处理文本。

有本地底稿文件时，用 `propose_prompt_patches` 提供原文件和各条 `{before, after, reason}`。用返回的补丁编号展示建议，收到用户明确选择后，以原话和获准编号调用 `approve_prompt_patches`。再用 `apply_prompt_patches` 交付新版本。工具会核对底稿指纹并保留未批准的文本字节；底稿已经修改时重新提出建议并复核。

## Workflow

1. Read the user input and preserve existing character, scene, dialogue, and camera intent.
2. Ask for shot time if missing, then ask for performance intensity if missing.
3. Draft a concise prompt pack and present it for review. Continue to an optional performance clip only after confirmation. Prefer MiniMax H3 because it supports the required image, audio, and acting-control workflow. Honor another user-selected model if it meets the confirmed requirements; if it does not, explain the capability difference and let the user choose an equivalent.

## Boundaries

This Skill focuses on acting prompts and performance direction. It does not replace full scriptwriting, facial rigging, lip-sync editing, or final compositing.

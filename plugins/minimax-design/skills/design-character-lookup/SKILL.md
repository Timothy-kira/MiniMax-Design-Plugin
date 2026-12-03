---
name: design-character-lookup
description: Resolve character aliases and original character sheets for storyboards and asset assignments. Use also when fitting a new outfit to an established character, preparing a masked turnaround, or saving the finished look to the Design canvas.
---

# 查找画布角色与素材

1. 用户使用了尚未确认英文名的角色代称时，先用 `ensure_design` 核对连接，打开对应项目。以用户的原话搜索画布角色资产。完整代称无结果时，再用有辨识度的共同词干搜索。优先核对角色标注中的「外号」「别名」和角色名称。
2. 对匹配的角色读取 Composition 详情，用画布标注确定代称与英文名的对应关系，并取出本次实际需要的角色参考版本。存在多个同名结果时，用项目、来源和角色关系核对。画布仍无法消歧时，只询问尚未确定的对应关系。
3. 分镜、提示词和素材职责统一使用已核实的英文名。按实际引用顺序给素材连续编号，每张图注明负责哪个角色或场景、参考哪些特征。沿用用户已明确指定的角色或素材版本。

在已确认的造型上换鞋、换单品或只改右侧三视图，使用[局部换装](../partial-wardrobe/SKILL.md)，从用户指定的当前造型取原像素。

衣物参考、整套角色换装或三视图头像打码，按[角色换装与三视图](references/wardrobe-turnaround.md)处理。角色姓名相符之后，还要核对所用图片确实是该角色的原始设定图。

用户说「按规则换到角色身上」时，将清晰、未打码的原始角色设定图与本次确认的衣物图交给生成工具，沿用原图脸型、发型发色、耳形、身形和三视图排版。先在清晰的换装结果中核对五官、耳形和服装，再用本地像素工具另存交付副本，只给右侧正面和侧面全身像的整颗头打满马赛克，保留独立大头像与背面视图。若用户另行指定打码范围，则按当次要求执行。

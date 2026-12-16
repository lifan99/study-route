"""Choose a controlled transfer prompt without disclosing the scoring rule."""

TRANSFER_QUESTION = "请自己选一个和刚才不同的具体情境，先描述发生了什么，再用这个例子独立解释本次学习目标中的同一概念，并说明理由。"


def transfer_question(goal: str, previous: str, quotes: list[str]) -> str:
    # 学生先前看过的例子不可作为新情境再用。自编题干只陈述条件，不附判据。
    direction_in_source = any("方向" in quote for quote in quotes)
    same_concept = "速度" in goal and any(
        term in goal for term in ("转弯", "速率", "速度方向", "速度的方向", "速度矢量", "行进方向")
    )
    if same_concept and "平均速度" not in goal and "加速度" not in goal and direction_in_source:
        examples = (
            (
                "旋转木马",
                "自编新情境：旋转木马匀速转过四分之一圈。一位乘客在这段开始和结束时的速度相同吗？请解释。",
            ),
            (
                "轮渡",
                "自编新情境：轮渡往返经过同一浮标，两次经过时船上速度表读数相同。比较两次经过浮标时轮渡的速度，并说明理由。",
            ),
        )
        for subject, prompt in examples:
            if subject not in previous:
                return prompt
    return "自选新情境：" + TRANSFER_QUESTION

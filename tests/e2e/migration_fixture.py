"""Script only structured model replies. All cards, citations, events and files use product code."""

from study_route.agent.runtime import TutorReply


class MigrationTutor:
    configured = True
    status = "迁移验收用固定模型"

    def reply(self, *, answer, passages, **kwargs):
        ref = self.reference(passages)
        return TutorReply(
            "sufficient",
            answer,
            "请在新情境说明依据。",
            "clarification",
            [],
            "换一个观察条件，哪些结论仍有依据？",
            {},
            support=[ref],
            coverage="full",
        )

    @staticmethod
    def reference(passages):
        source = passages[0]
        return {"passage_id": source["id"], "quote": source["text"].splitlines()[0][:100]}

    def compose(self, *, name, context, instructions, schema):
        if name == "activity_chat" and context.get("phase") == "verify_support":
            return {
                "answers_question": True,
                "checks": [
                    {"claim": i, "verdict": "supported", "sources": [0]}
                    for i, claim in enumerate(context["claims"])
                    if claim == "先读原始记录，再比较观测条件。"
                ],
            }
        if name == "activity_chat" and context.get("phase") == "reformulate":
            return {
                "kind": "search",
                "query": "观测" if context["prompt"] == "咋琢磨呀" else "恒星物种",
            }
        if name == "note_rewrite":
            return {"text": context["text"] + "（已核对）"}
        if name == "activity_chat" and context["prompt"] == "这指的是哪一处？":
            if not context.get("clarifications"):
                return {"kind": "clarification", "text": "请指明要核对的条件。", "sources": []}
        ref = self.reference(context["passages"])
        quote = ref["quote"]
        if name == "quiz_question":
            kind = context["question_type"]
            return {
                "prompt": "原文标签是 ____。"
                if kind == "fill_in_blank"
                else f"{kind} · 哪一项与材料相符？",
                "options": [quote, "合成干扰项乙", "合成干扰项丙", "合成干扰项丁"]
                if kind == "choice"
                else [],
                "answers": {"choice": ["A"], "concept": ["true"], "fill_in_blank": ["观测"]}.get(
                    kind, []
                ),
                "rubric": "检查学习者是否使用了材料中的观测条件。",
                "source_id": ref["passage_id"],
                "quote": quote,
            }
        if name == "learning_lesson":
            return {
                "text": "根据本次观测比较条件与结果。",
                "coverage": "partial",
                "gap": "还需要第二次观测。",
                "sources": [ref],
            }
        if name == "book_outline":
            return {"title": "观测手册", "chapters": ["第一次观测"]}
        if name in ("book_chapter", "activity_chat"):
            return {"text": "先读原始记录，再比较观测条件。", "sources": [ref]}
        if name == "solve_plan":
            return {"steps": ["找到条件", "核对记录"]}
        if name == "solve_step":
            return {"text": "本步核对 " + context["current"], "sources": [ref], "remaining": []}
        if name == "research_plan":
            return {"task": "核对两项观测", "topics": ["原件对照", "仍需的数据"]}
        if name == "research_section":
            refs = [self.reference([p]) for p in context["passages"]]
            return (
                {"text": "分别核对各份原件的观测结果。", "sources": refs, "gap": ""}
                if context["topic"] == "原件对照"
                else {"text": "", "sources": [], "gap": "缺少第二次观测"}
            )
        if name == "teaching_diagram":
            return {
                "title": "观测关系",
                "nodes": [{"text": "条件", "sources": [ref]}, {"text": "结果", "sources": [ref]}],
                "edges": [[0, 1]],
            }
        if name == "audio_overview":
            return {
                "title": "Observation notes",
                "lines": [
                    {"speaker": "host", "text": "Which condition was observed?", "sources": [ref]},
                    {
                        "speaker": "tutor",
                        "text": "Read both observations and compare the results.",
                        "sources": [ref],
                    },
                ],
            }
        raise AssertionError(name)

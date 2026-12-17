"""Chinese search terms shared by the standalone and StudyRoute FTS indexes."""

import jieba

_STOP_WORDS = frozenset(
    "的 了 着 过 在 也 又 是 有 和 与 或 就 我 你 他 它 这 那 把 被 从 对 请 吗 呢 啊 "
    "什么 怎么 怎样 如何 为什么 哪些 这个 那个 一个 我们 你们 它们 讲解 解释 一下 "
    "意思 请问 有没有 是不是 能不能 到底 什么意思".split()
)


def tokens(text: str) -> list[str]:
    return [
        word.casefold()
        for word in jieba.cut_for_search(text)
        if word.isalnum() and word not in _STOP_WORDS
    ]

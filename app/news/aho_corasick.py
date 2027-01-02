"""여러 검색어를 본문 한 번 순회로 찾는 Aho-Corasick 자동자. 만든 뒤에는 바뀌지 않는다."""

from collections import deque
from collections.abc import Iterable, Iterator


class Automaton:
    def __init__(self, terms: Iterable[str]):
        # 상태 0이 루트다. 상태마다 다음 글자표, 실패 시 돌아갈 상태, 여기서 끝나는 검색어 길이를 둔다.
        self._next: list[dict[str, int]] = [{}]
        self._fail = [0]
        self._lengths: list[tuple[int, ...]] = [()]
        for term in terms:
            self._insert(term)
        self._link()

    def _insert(self, term: str) -> None:
        state = 0
        for char in term:
            following = self._next[state].get(char)
            if following is None:
                following = len(self._next)
                self._next[state][char] = following
                self._next.append({})
                self._fail.append(0)
                self._lengths.append(())
            state = following
        if state:
            self._lengths[state] = (len(term),)

    def _link(self) -> None:
        """얕은 상태부터 실패 링크를 채운다. 접미사인 검색어의 길이도 이때 물려받는다."""
        queue = deque(self._next[0].values())
        while queue:
            state = queue.popleft()
            for char, child in self._next[state].items():
                fallback = self._step(self._fail[state], char)
                self._fail[child] = fallback
                self._lengths[child] += self._lengths[fallback]
                queue.append(child)

    def _step(self, state: int, char: str) -> int:
        while state and char not in self._next[state]:
            state = self._fail[state]
        return self._next[state].get(char, 0)

    def finditer(self, text: str) -> Iterator[tuple[int, int]]:
        """겹치는 것까지 모든 일치를 반열림 구간 [start, end)로 낸다."""
        state = 0
        for index, char in enumerate(text):
            state = self._step(state, char)
            for length in self._lengths[state]:
                yield index + 1 - length, index + 1

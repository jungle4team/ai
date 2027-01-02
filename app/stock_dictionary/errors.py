class DictionaryError(Exception):
    """code는 호출자가 분기하는 고정 값이다."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class NotReady(DictionaryError):
    """한 번도 정상 버전을 만들지 못했다. 빈 사전과 다르다."""

    def __init__(self):
        super().__init__("NOT_READY", "사용할 수 있는 종목 사전이 아직 없습니다.")


class RefreshError(DictionaryError):
    """갱신 실패. 활성 버전은 바뀌지 않는다."""

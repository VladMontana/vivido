class MediaExtractionError(Exception):
    def __init__(self, message: str, *, user_message: str | None = None) -> None:
        super().__init__(message)
        self.user_message = user_message or message


class MediaLimitError(MediaExtractionError):
    """Превышен лимит длительности или размера медиа (не ретраить, не искать фото)."""

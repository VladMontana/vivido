from pydantic import BaseModel, Field


class MediaResult(BaseModel):
    media_type: str = "video"  # "video", "photo", "photos", "audio"
    file_path: str | None = None
    file_paths: list[str] = Field(default_factory=list)
    thumbnail_path: str | None = None
    video_url: str | None = None
    caption: str = ""
    title: str = ""
    performer: str | None = None
    uploader: str = ""
    duration: int | None = None

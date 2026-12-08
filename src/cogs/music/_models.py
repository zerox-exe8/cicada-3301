from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class Track:
    """Represents a playable audio track."""
    title: str
    author: str
    url: str
    stream_url: str = ""
    duration: int = 0  # in seconds
    thumbnail: Optional[str] = None
    requester: str = "DJ / AutoPlay"
    requester_id: Optional[int] = None
    is_autoplay: bool = False
    query: Optional[str] = None

    @property
    def uri(self) -> str:
        return self.url

    @property
    def formatted_duration(self) -> str:
        if self.duration <= 0:
            return "Live Stream"
        dur = self.duration
        # Handle durations accidentally passed in milliseconds (> 86400 seconds)
        if dur > 86400 and dur > 100000:
            dur = dur // 1000
        h = dur // 3600
        m = (dur % 3600) // 60
        s = dur % 60
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"

    def to_dict(self) -> dict[str, Any]:
        """Serialize Track metadata cleanly for persistent queue snapshots."""
        return {
            "title": self.title,
            "author": self.author,
            "url": self.url,
            "stream_url": self.stream_url,
            "duration": int(self.duration or 0),
            "thumbnail": self.thumbnail,
            "requester": self.requester,
            "requester_id": self.requester_id,
            "is_autoplay": bool(self.is_autoplay),
            "query": self.query,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Track:
        """Reconstruct a Track from a persisted session snapshot."""
        req_id = data.get("requester_id")
        return cls(
            title=str(data.get("title") or "Unknown Track"),
            author=str(data.get("author") or "Unknown Artist"),
            url=str(data.get("url") or ""),
            stream_url=str(data.get("stream_url") or ""),
            duration=int(data.get("duration") or 0),
            thumbnail=data.get("thumbnail"),
            requester=str(data.get("requester") or "DJ / AutoPlay"),
            requester_id=int(req_id) if req_id is not None else None,
            is_autoplay=bool(data.get("is_autoplay", False)),
            query=data.get("query"),
        )


@dataclass
class PlaylistTrackItem:
    """Represents an item in an external playlist before stream resolution."""
    title: str
    author: str
    query: str
    duration: int = 0
    url: Optional[str] = None
    thumbnail: Optional[str] = None


@dataclass
class PlaylistResult:
    """Represents a loaded external playlist collection."""
    title: str
    author: str
    url: str
    tracks: list[PlaylistTrackItem]
    thumbnail: Optional[str] = None
    requester: str = "DJ / AutoPlay"
    requester_id: Optional[int] = None

    @property
    def track_count(self) -> int:
        return len(self.tracks)

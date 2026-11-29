from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class MatchStatus(str, Enum):
    PENDING = "PENDING"
    MATCHED = "MATCHED"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_FOUND = "NOT_FOUND"


@dataclass
class YandexTrack:
    ym_id: str
    album_id: str | None
    title: str
    version: str | None
    artists: list[str]
    album: str | None
    duration_ms: int | None
    year: int | None = None

    @property
    def full_title(self) -> str:
        # В Яндексе приписки типа Remix/Live лежат отдельно в поле version
        if self.version and self.version.lower() not in self.title.lower():
            return f"{self.title} ({self.version})"
        return self.title

    @property
    def artists_str(self) -> str:
        return ", ".join(self.artists) if self.artists else "Unknown Artist"

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""


@dataclass
class YandexPlaylist:
    playlist_key: str
    title: str
    description: str
    tracks: list[YandexTrack] = field(default_factory=list)


@dataclass
class AppleSongCandidate:
    apple_id: str
    title: str
    artist_name: str
    album_name: str
    duration_ms: int | None
    release_year: int | None = None
    isrc: str | None = None
    url: str | None = None
    content_rating: str | None = None


@dataclass
class MatchResult:
    ym_track: YandexTrack
    status: MatchStatus
    apple_song: AppleSongCandidate | None = None
    score: float = 0.0
    notes: str = ""

from __future__ import annotations

from typing import Callable
from yandex_music import Client, Track

from src.models import YandexPlaylist, YandexTrack


class YandexMusicExporter:
    def __init__(self, token: str) -> None:
        if not token:
            raise ValueError(
                "Не указан YANDEX_MUSIC_TOKEN в .env. См. README.md."
            )
        self.token = token
        self.client: Client | None = None

    def connect(self) -> str:
        self.client = Client(self.token).init()
        account = self.client.me.account
        if account:
            return account.display_name or account.login or str(account.uid)
        return "Yandex User"

    def _ensure_client(self) -> Client:
        if self.client is None:
            self.connect()
        assert self.client is not None
        return self.client

    @staticmethod
    def _convert_track(raw_track: Track) -> YandexTrack | None:
        title = getattr(raw_track, "title", None)
        if not title:
            return None

        track_id = str(raw_track.id)
        version = getattr(raw_track, "version", None)

        artists: list[str] = []
        for artist in getattr(raw_track, "artists", []) or []:
            if getattr(artist, "name", None):
                artists.append(str(artist.name))

        album_title: str | None = None
        album_id: str | None = None
        year: int | None = None
        albums = getattr(raw_track, "albums", []) or []
        if albums:
            first_album = albums[0]
            album_title = getattr(first_album, "title", None)
            if getattr(first_album, "id", None) is not None:
                album_id = str(first_album.id)
            year = getattr(first_album, "year", None)

        duration_ms = getattr(raw_track, "duration_ms", None)

        return YandexTrack(
            ym_id=track_id,
            album_id=album_id,
            title=str(title).strip(),
            version=str(version).strip() if version else None,
            artists=artists,
            album=str(album_title).strip() if album_title else None,
            duration_ms=int(duration_ms) if duration_ms else None,
            year=int(year) if year else None,
        )

    def _fetch_tracks_by_ids(
        self,
        track_keys: list[str],
        batch_size: int = 150,
        on_batch_progress: Callable[[int, int], None] | None = None,
    ) -> list[YandexTrack]:
        client = self._ensure_client()
        result: list[YandexTrack] = []
        total = len(track_keys)

        # Забираем полные метаданные пачками, иначе по одному треку будет тянуться вечность
        for start in range(0, total, batch_size):
            chunk = track_keys[start : start + batch_size]
            raw_tracks = client.tracks(chunk)
            for raw in raw_tracks:
                converted = self._convert_track(raw)
                if converted is not None:
                    result.append(converted)
            if on_batch_progress:
                on_batch_progress(min(start + batch_size, total), total)

        return result

    def fetch_liked_tracks(
        self,
        batch_size: int = 150,
        on_batch_progress: Callable[[int, int], None] | None = None,
    ) -> YandexPlaylist:
        client = self._ensure_client()
        likes_list = client.users_likes_tracks()
        if not likes_list or not likes_list.tracks:
            return YandexPlaylist(
                playlist_key="likes",
                title="Любимое из Яндекс Музыки",
                description="Перенесено из Яндекс Музыки",
                tracks=[],
            )

        track_keys: list[str] = []
        for short_track in likes_list.tracks:
            if short_track.album_id:
                track_keys.append(f"{short_track.id}:{short_track.album_id}")
            else:
                track_keys.append(str(short_track.id))

        tracks = self._fetch_tracks_by_ids(
            track_keys,
            batch_size=batch_size,
            on_batch_progress=on_batch_progress,
        )

        return YandexPlaylist(
            playlist_key="likes",
            title="Любимое из Яндекс Музыки",
            description="Перенесено из Яндекс Музыки",
            tracks=tracks,
        )

    def fetch_user_playlists(
        self,
        batch_size: int = 150,
    ) -> list[YandexPlaylist]:
        client = self._ensure_client()
        raw_playlists = client.users_playlists_list()
        playlists: list[YandexPlaylist] = []

        for pl in raw_playlists:
            kind = pl.kind
            title = pl.title or f"Плейлист {kind}"
            description = getattr(pl, "description", "") or "Перенесено из Яндекс Музыки"

            full_pl = client.users_playlists(kind)
            if isinstance(full_pl, list):
                full_pl = full_pl[0] if full_pl else pl

            short_tracks = getattr(full_pl, "tracks", []) or []
            if not short_tracks:
                continue

            tracks: list[YandexTrack] = []
            missing_keys: list[str] = []

            for st in short_tracks:
                embedded = getattr(st, "track", None)
                if embedded is not None and getattr(embedded, "title", None):
                    conv = self._convert_track(embedded)
                    if conv:
                        tracks.append(conv)
                else:
                    t_id = getattr(st, "id", None)
                    a_id = getattr(st, "album_id", None)
                    if t_id is not None:
                        missing_keys.append(f"{t_id}:{a_id}" if a_id else str(t_id))

            if missing_keys:
                tracks.extend(
                    self._fetch_tracks_by_ids(missing_keys, batch_size=batch_size)
                )

            playlists.append(
                YandexPlaylist(
                    playlist_key=f"playlist_{kind}",
                    title=title,
                    description=description,
                    tracks=tracks,
                )
            )

        return playlists

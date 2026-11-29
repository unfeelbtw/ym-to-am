from __future__ import annotations

import asyncio
import time
from typing import Any
import httpx

from src.models import AppleSongCandidate


class AppleMusicAuthError(RuntimeError):
    pass


class AppleMusicClient:
    BASE_URL = "https://amp-api.music.apple.com"
    EDGE_URL = "https://amp-api-edge.music.apple.com"
    ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

    def __init__(
        self,
        bearer_token: str,
        media_user_token: str,
        storefront: str | None = None,
        max_concurrency: int = 4,
        requests_per_second: float = 6.0,
    ) -> None:
        if not bearer_token or not media_user_token:
            raise AppleMusicAuthError(
                "Не заданы APPLE_BEARER_TOKEN или APPLE_MEDIA_USER_TOKEN в .env."
            )

        self.bearer_token = bearer_token
        self.media_user_token = media_user_token
        self.storefront = storefront
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self._min_interval = 1.0 / requests_per_second
        self._rate_lock = asyncio.Lock()
        self._last_request_ts = 0.0
        self._cooldown_until = 0.0
        self._pool_blocked_until: dict[str, float] = {
            "edge": 0.0,
            "itunes": 0.0,
            "amp": 0.0,
        }
        self._search_counter = 0

        # Media-User-Token в дефолтные заголовки не ставим: если слать его при поиске
        # по каталогу, Apple считает запросы в личный лимит (~120 поисков/час) и банит 429.
        # Поэтому передаём его только в /v1/me/...
        self._client = httpx.AsyncClient(
            base_url=self.BASE_URL,
            headers={
                "Authorization": f"Bearer {self.bearer_token}",
                "Origin": "https://music.apple.com",
                "Referer": "https://music.apple.com/",
                "Accept": "application/json",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            },
            timeout=httpx.Timeout(25.0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _throttle(self) -> None:
        async with self._rate_lock:
            now = time.monotonic()
            if now < self._cooldown_until:
                await asyncio.sleep(self._cooldown_until - now)
                now = time.monotonic()

            elapsed = now - self._last_request_ts
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)

            self._last_request_ts = time.monotonic()

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        include_user_token: bool | None = None,
        max_retries: int = 8,
    ) -> httpx.Response:
        if include_user_token is None:
            include_user_token = url.startswith("/v1/me") or "/v1/me/" in url

        req_headers = (
            {"Media-User-Token": self.media_user_token} if include_user_token else None
        )

        async with self.semaphore:
            for attempt in range(1, max_retries + 1):
                await self._throttle()
                target_url = (
                    f"{self.EDGE_URL}{url}"
                    if (attempt % 2 == 0 and url.startswith("/"))
                    else url
                )
                try:
                    response = await self._client.request(
                        method,
                        target_url,
                        params=params,
                        json=json_body,
                        headers=req_headers,
                    )
                except httpx.RequestError as exc:
                    if attempt == max_retries:
                        raise RuntimeError(f"Ошибка сети при запросе к Apple Music: {exc}") from exc
                    await asyncio.sleep(2.0 * attempt)
                    continue

                if response.status_code == 401:
                    raise AppleMusicAuthError(
                        "401 Unauthorized от Apple Music. Проверьте токены в .env."
                    )
                if response.status_code == 403:
                    raise AppleMusicAuthError(
                        "403 Forbidden от Apple Music. Проверьте Media-User-Token и наличие подписки."
                    )

                if response.status_code == 429:
                    if attempt == max_retries:
                        response.raise_for_status()
                    if attempt == 1:
                        continue
                    retry_header = response.headers.get("Retry-After")
                    if retry_header and retry_header.isdigit():
                        wait_sec = float(retry_header) + 1.0
                    else:
                        wait_sec = min(6.0 * (1.5 ** (attempt - 2)), 40.0)
                    self._cooldown_until = max(
                        self._cooldown_until, time.monotonic() + wait_sec
                    )
                    continue

                if response.status_code in (500, 502, 503, 504):
                    if attempt == max_retries:
                        response.raise_for_status()
                    await asyncio.sleep(min(2.0 * attempt, 15.0))
                    continue

                return response

        raise RuntimeError(f"Не удалось выполнить запрос {method} {url}")

    async def ensure_storefront(self) -> str:
        resp = await self._request("GET", "/v1/me/storefront")
        if resp.status_code >= 400:
            raise AppleMusicAuthError(
                f"Не удалось получить регион аккаунта (HTTP {resp.status_code}): {resp.text}"
            )
        payload = resp.json()
        data = payload.get("data", [])
        if data and isinstance(data, list) and data[0].get("id"):
            detected = str(data[0]["id"]).lower()
            if not self.storefront:
                self.storefront = detected
            return self.storefront
        if not self.storefront:
            self.storefront = "ru"
        return self.storefront

    @staticmethod
    def _parse_amp_candidates(data: dict[str, Any]) -> list[AppleSongCandidate]:
        songs_data = data.get("results", {}).get("songs", {}).get("data", [])
        candidates: list[AppleSongCandidate] = []

        for item in songs_data:
            song_id = str(item.get("id", ""))
            attrs = item.get("attributes", {})
            if not song_id or not attrs:
                continue

            release_date = str(attrs.get("releaseDate", ""))
            release_year: int | None = None
            if len(release_date) >= 4 and release_date[:4].isdigit():
                release_year = int(release_date[:4])

            duration_ms = attrs.get("durationInMillis")
            candidates.append(
                AppleSongCandidate(
                    apple_id=song_id,
                    title=str(attrs.get("name", "")).strip(),
                    artist_name=str(attrs.get("artistName", "")).strip(),
                    album_name=str(attrs.get("albumName", "")).strip(),
                    duration_ms=int(duration_ms) if duration_ms is not None else None,
                    release_year=release_year,
                    isrc=attrs.get("isrc"),
                    url=attrs.get("url"),
                    content_rating=attrs.get("contentRating"),
                )
            )
        return candidates

    @staticmethod
    def _parse_itunes_candidates(data: dict[str, Any]) -> list[AppleSongCandidate]:
        results = data.get("results", [])
        candidates: list[AppleSongCandidate] = []
        for item in results:
            track_id = item.get("trackId")
            if not track_id:
                continue
            release_date = str(item.get("releaseDate", ""))
            release_year = (
                int(release_date[:4])
                if len(release_date) >= 4 and release_date[:4].isdigit()
                else None
            )
            duration_ms = item.get("trackTimeMillis")
            candidates.append(
                AppleSongCandidate(
                    apple_id=str(track_id),
                    title=str(item.get("trackName", "")).strip(),
                    artist_name=str(item.get("artistName", "")).strip(),
                    album_name=str(item.get("collectionName", "")).strip(),
                    duration_ms=int(duration_ms) if duration_ms is not None else None,
                    release_year=release_year,
                    url=item.get("trackViewUrl"),
                    content_rating=item.get("trackExplicitness"),
                )
            )
        return candidates

    async def _query_single_search_pool(
        self, pool: str, query: str, storefront: str, limit: int
    ) -> list[AppleSongCandidate] | None:
        await self._throttle()
        try:
            if pool == "edge":
                resp = await self._client.get(
                    f"{self.EDGE_URL}/v1/catalog/{storefront}/search",
                    params={"term": query, "types": "songs", "limit": str(limit)},
                )
            elif pool == "amp":
                resp = await self._client.get(
                    f"{self.BASE_URL}/v1/catalog/{storefront}/search",
                    params={"term": query, "types": "songs", "limit": str(limit)},
                )
            else:
                resp = await self._client.get(
                    self.ITUNES_SEARCH_URL,
                    params={
                        "term": query,
                        "country": storefront,
                        "media": "music",
                        "entity": "song",
                        "limit": str(limit),
                    },
                    headers={"Authorization": ""},
                )
        except httpx.RequestError:
            self._pool_blocked_until[pool] = time.monotonic() + 15.0
            return None

        if resp.status_code == 429:
            self._pool_blocked_until[pool] = time.monotonic() + 60.0
            return None

        if resp.status_code != 200:
            return None

        payload = resp.json()
        if pool == "itunes":
            return self._parse_itunes_candidates(payload)
        return self._parse_amp_candidates(payload)

    async def search_songs(
        self, query: str, limit: int = 10
    ) -> list[AppleSongCandidate]:
        # Чередуем edge CDN, itunes search и обычный amp-api, чтобы не упираться в 429
        storefront = self.storefront or await self.ensure_storefront()
        clean_query = query.strip()
        if not clean_query:
            return []

        self._search_counter += 1
        if self._search_counter % 3 == 0:
            pool_order = ["itunes", "edge", "amp"]
        else:
            pool_order = ["edge", "itunes", "amp"]

        async with self.semaphore:
            for round_idx in range(4):
                now = time.monotonic()
                available_pools = [
                    p for p in pool_order if now >= self._pool_blocked_until.get(p, 0.0)
                ]
                if not available_pools:
                    earliest = min(self._pool_blocked_until.values())
                    wait_time = max(1.0, min(earliest - now, 10.0))
                    await asyncio.sleep(wait_time)
                    available_pools = pool_order

                for pool in available_pools:
                    result = await self._query_single_search_pool(
                        pool, clean_query, storefront, limit
                    )
                    if result is not None:
                        return result

                await asyncio.sleep(1.5 * (round_idx + 1))

        return []

    async def create_playlist(self, name: str, description: str = "") -> str:
        resp = await self._request(
            "POST",
            "/v1/me/library/playlists",
            json_body={
                "attributes": {
                    "name": name,
                    "description": description,
                }
            },
        )
        if resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Ошибка создания плейлиста «{name}» (HTTP {resp.status_code}): {resp.text}"
            )
        data = resp.json().get("data", [])
        if not data or not data[0].get("id"):
            raise RuntimeError(f"Apple Music не вернул ID плейлиста: {resp.text}")
        return str(data[0]["id"])

    async def add_tracks_to_playlist(
        self, playlist_id: str, song_ids: list[str]
    ) -> None:
        if not song_ids:
            return
        resp = await self._request(
            "POST",
            f"/v1/me/library/playlists/{playlist_id}/tracks",
            json_body={
                "data": [{"id": sid, "type": "songs"} for sid in song_ids],
            },
        )
        if resp.status_code not in (200, 201, 202, 204):
            raise RuntimeError(
                f"Ошибка добавления треков в плейлист {playlist_id} "
                f"(HTTP {resp.status_code}): {resp.text}"
            )

    async def add_tracks_to_library(self, song_ids: list[str]) -> None:
        if not song_ids:
            return
        resp = await self._request(
            "POST",
            "/v1/me/library",
            params={"ids[songs]": ",".join(song_ids)},
        )
        if resp.status_code not in (200, 201, 202, 204):
            raise RuntimeError(
                f"Ошибка добавления в медиатеку (HTTP {resp.status_code}): {resp.text}"
            )

    async def favorite_song(self, song_id: str) -> None:
        # Начиная с iOS 17.1+ за плейлист Favourite Songs на айфоне отвечает /v1/me/favorites,
        # а старый /v1/me/ratings/songs ставит лайк только в веб-плеере
        resp = await self._request(
            "POST",
            "/v1/me/favorites",
            params={"ids[songs]": song_id},
        )
        if resp.status_code not in (200, 201, 202, 204):
            await self._request(
                "PUT",
                f"/v1/me/ratings/songs/{song_id}",
                json_body={
                    "type": "rating",
                    "attributes": {"value": 1},
                },
            )

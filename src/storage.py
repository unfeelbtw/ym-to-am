from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable

from src.models import (
    AppleSongCandidate,
    MatchResult,
    MatchStatus,
    YandexTrack,
)


class StateStorage:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tracks (
                    ym_id TEXT PRIMARY KEY,
                    album_id TEXT,
                    title TEXT NOT NULL,
                    version TEXT,
                    artists_json TEXT NOT NULL,
                    album TEXT,
                    duration_ms INTEGER,
                    year INTEGER,
                    match_status TEXT NOT NULL DEFAULT 'PENDING',
                    apple_id TEXT,
                    apple_title TEXT,
                    apple_artist TEXT,
                    apple_album TEXT,
                    apple_duration_ms INTEGER,
                    match_score REAL DEFAULT 0.0,
                    match_notes TEXT DEFAULT '',
                    added_to_library INTEGER NOT NULL DEFAULT 0,
                    favorited_in_apple INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS playlists (
                    playlist_key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    apple_playlist_id TEXT
                );

                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    playlist_key TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    ym_id TEXT NOT NULL,
                    added_to_apple INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (playlist_key, position, ym_id)
                );
                """
            )
            cols = [
                r["name"]
                for r in self.conn.execute("PRAGMA table_info(tracks)").fetchall()
            ]
            if "favorited_in_apple" not in cols:
                self.conn.execute(
                    "ALTER TABLE tracks ADD COLUMN favorited_in_apple INTEGER NOT NULL DEFAULT 0"
                )

    def upsert_yandex_tracks(self, tracks: Iterable[YandexTrack]) -> None:
        with self.conn:
            for t in tracks:
                self.conn.execute(
                    """
                    INSERT INTO tracks (
                        ym_id, album_id, title, version, artists_json, album, duration_ms, year
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ym_id) DO UPDATE SET
                        album_id = excluded.album_id,
                        title = excluded.title,
                        version = excluded.version,
                        artists_json = excluded.artists_json,
                        album = excluded.album,
                        duration_ms = excluded.duration_ms,
                        year = excluded.year
                    """,
                    (
                        t.ym_id,
                        t.album_id,
                        t.title,
                        t.version,
                        json.dumps(t.artists, ensure_ascii=False),
                        t.album,
                        t.duration_ms,
                        t.year,
                    ),
                )

    def save_playlist_structure(
        self, playlist_key: str, title: str, tracks: list[YandexTrack]
    ) -> None:
        self.upsert_yandex_tracks(tracks)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO playlists (playlist_key, title)
                VALUES (?, ?)
                ON CONFLICT(playlist_key) DO UPDATE SET title = excluded.title
                """,
                (playlist_key, title),
            )
            for idx, track in enumerate(tracks):
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO playlist_tracks (playlist_key, position, ym_id)
                    VALUES (?, ?, ?)
                    """,
                    (playlist_key, idx, track.ym_id),
                )

    def get_cached_match(self, ym_track: YandexTrack) -> MatchResult | None:
        row = self.conn.execute(
            "SELECT * FROM tracks WHERE ym_id = ?", (ym_track.ym_id,)
        ).fetchone()
        if not row or row["match_status"] == MatchStatus.PENDING.value:
            return None

        status = MatchStatus(row["match_status"])
        apple_song = None
        if row["apple_id"]:
            apple_song = AppleSongCandidate(
                apple_id=row["apple_id"],
                title=row["apple_title"] or "",
                artist_name=row["apple_artist"] or "",
                album_name=row["apple_album"] or "",
                duration_ms=row["apple_duration_ms"],
            )
        return MatchResult(
            ym_track=ym_track,
            status=status,
            apple_song=apple_song,
            score=float(row["match_score"] or 0.0),
            notes=row["match_notes"] or "",
        )

    def save_match_result(self, result: MatchResult) -> None:
        song = result.apple_song
        with self.conn:
            self.conn.execute(
                """
                UPDATE tracks SET
                    match_status = ?,
                    apple_id = ?,
                    apple_title = ?,
                    apple_artist = ?,
                    apple_album = ?,
                    apple_duration_ms = ?,
                    match_score = ?,
                    match_notes = ?
                WHERE ym_id = ?
                """,
                (
                    result.status.value,
                    song.apple_id if song else None,
                    song.title if song else None,
                    song.artist_name if song else None,
                    song.album_name if song else None,
                    song.duration_ms if song else None,
                    round(result.score, 2),
                    result.notes,
                    result.ym_track.ym_id,
                ),
            )

    def get_apple_playlist_id(self, playlist_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT apple_playlist_id FROM playlists WHERE playlist_key = ?",
            (playlist_key,),
        ).fetchone()
        return row["apple_playlist_id"] if row and row["apple_playlist_id"] else None

    def set_apple_playlist_id(self, playlist_key: str, apple_playlist_id: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE playlists SET apple_playlist_id = ? WHERE playlist_key = ?",
                (apple_playlist_id, playlist_key),
            )

    def get_unadded_playlist_tracks(
        self, playlist_key: str
    ) -> list[tuple[int, str, str]]:
        rows = self.conn.execute(
            """
            SELECT pt.position, pt.ym_id, t.apple_id
            FROM playlist_tracks pt
            JOIN tracks t ON t.ym_id = pt.ym_id
            WHERE pt.playlist_key = ?
              AND pt.added_to_apple = 0
              AND t.match_status = 'MATCHED'
              AND t.apple_id IS NOT NULL
            ORDER BY pt.position ASC
            """,
            (playlist_key,),
        ).fetchall()
        return [(int(r["position"]), str(r["ym_id"]), str(r["apple_id"])) for r in rows]

    def mark_playlist_tracks_added(
        self, playlist_key: str, positions: list[int]
    ) -> None:
        if not positions:
            return
        with self.conn:
            self.conn.executemany(
                """
                UPDATE playlist_tracks
                SET added_to_apple = 1
                WHERE playlist_key = ? AND position = ?
                """,
                [(playlist_key, pos) for pos in positions],
            )

    def get_unadded_library_tracks(self, ym_ids: list[str]) -> list[tuple[str, str]]:
        if not ym_ids:
            return []
        placeholders = ",".join("?" for _ in ym_ids)
        rows = self.conn.execute(
            f"""
            SELECT ym_id, apple_id
            FROM tracks
            WHERE ym_id IN ({placeholders})
              AND match_status = 'MATCHED'
              AND apple_id IS NOT NULL
              AND added_to_library = 0
            """,
            ym_ids,
        ).fetchall()
        row_map = {str(r["ym_id"]): str(r["apple_id"]) for r in rows}
        return [(yid, row_map[yid]) for yid in ym_ids if yid in row_map]

    def mark_library_tracks_added(self, ym_ids: list[str]) -> None:
        if not ym_ids:
            return
        with self.conn:
            self.conn.executemany(
                "UPDATE tracks SET added_to_library = 1 WHERE ym_id = ?",
                [(yid,) for yid in ym_ids],
            )

    def get_unfavorited_liked_tracks(self) -> list[tuple[str, str]]:
        # Сортируем от старых к новым (position DESC), чтобы в Favourite Songs новые оказались сверху
        rows = self.conn.execute(
            """
            SELECT pt.ym_id, t.apple_id
            FROM playlist_tracks pt
            JOIN tracks t ON t.ym_id = pt.ym_id
            WHERE pt.playlist_key = 'likes'
              AND t.match_status = 'MATCHED'
              AND t.apple_id IS NOT NULL
              AND t.favorited_in_apple = 0
            ORDER BY pt.position DESC
            """
        ).fetchall()
        return [(str(r["ym_id"]), str(r["apple_id"])) for r in rows]

    def mark_tracks_favorited(self, ym_ids: list[str]) -> None:
        if not ym_ids:
            return
        with self.conn:
            self.conn.executemany(
                "UPDATE tracks SET favorited_in_apple = 1 WHERE ym_id = ?",
                [(yid,) for yid in ym_ids],
            )

    def get_all_tracks_for_report(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tracks ORDER BY rowid ASC"
        ).fetchall()

    def close(self) -> None:
        self.conn.close()

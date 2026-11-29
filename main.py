from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.prompt import Prompt
from rich.table import Table

from src.apple_client import AppleMusicAuthError, AppleMusicClient
from src.config import AppConfig, load_config
from src.matcher import match_track_in_apple_music
from src.models import MatchResult, MatchStatus, YandexPlaylist, YandexTrack
from src.storage import StateStorage
from src.yandex_client import YandexMusicExporter

console = Console()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Перенос треков и плейлистов из Яндекс Музыки в Apple Music"
    )
    parser.add_argument(
        "--check-auth",
        action="store_true",
        help="Только проверить токены Яндекс Музыки и Apple Music",
    )
    parser.add_argument(
        "--mode",
        choices=["all", "likes", "playlists"],
        default=None,
        help="Что переносить: all (всё), likes (только Мне нравится), playlists (только плейлисты)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Только найти треки и сохранить CSV-отчёт без добавления в медиатеку",
    )
    parser.add_argument(
        "--no-library",
        action="store_true",
        help="Не добавлять лайкнутые треки в медиатеку и Favourite Songs",
    )
    parser.add_argument(
        "--no-likes-playlist",
        action="store_true",
        help="Не создавать отдельный плейлист «Любимое из Яндекс Музыки»",
    )
    parser.add_argument(
        "--include-ambiguous",
        action="store_true",
        help="Также добавлять сомнительные совпадения (AMBIGUOUS, score >= 55)",
    )
    parser.add_argument(
        "--rematch",
        action="store_true",
        help="Повторить поиск для ранее не найденных треков",
    )
    return parser.parse_args()


async def verify_connections(
    cfg: AppConfig,
) -> tuple[YandexMusicExporter, AppleMusicClient, str, str]:
    ym_exporter = YandexMusicExporter(cfg.yandex_token)
    ym_user = ym_exporter.connect()

    apple_client = AppleMusicClient(
        bearer_token=cfg.apple_bearer_token,
        media_user_token=cfg.apple_media_user_token,
        storefront=cfg.apple_storefront,
        max_concurrency=4,
        requests_per_second=6.0,
    )
    storefront = await apple_client.ensure_storefront()
    return ym_exporter, apple_client, ym_user, storefront


async def match_tracks_batch(
    tracks: list[YandexTrack],
    storage: StateStorage,
    apple_client: AppleMusicClient,
    threshold: float,
    rematch: bool = False,
) -> list[MatchResult]:
    unique_by_id: dict[str, YandexTrack] = {}
    for t in tracks:
        if t.ym_id not in unique_by_id:
            unique_by_id[t.ym_id] = t

    results_map: dict[str, MatchResult] = {}
    to_search: list[YandexTrack] = []

    for ym_id, track in unique_by_id.items():
        cached = storage.get_cached_match(track)
        if cached is not None:
            if rematch and cached.status in (MatchStatus.NOT_FOUND, MatchStatus.AMBIGUOUS):
                to_search.append(track)
            else:
                results_map[ym_id] = cached
        else:
            to_search.append(track)

    if not to_search:
        console.print("[green]✓ Все треки уже сопоставлены (взяты из локальной базы).[/green]")
        return [results_map[t.ym_id] for t in tracks]

    console.print(
        f"[cyan]Поиск в Apple Music: {len(to_search)} треков "
        f"(в кэше уже есть {len(results_map)})...[/cyan]"
    )

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )

    with progress:
        task_id = progress.add_task("Поиск треков в Apple Music...", total=len(to_search))

        async def _worker(track: YandexTrack) -> None:
            res = await match_track_in_apple_music(
                ym_track=track,
                apple_client=apple_client,
                threshold=threshold,
            )
            storage.save_match_result(res)
            results_map[track.ym_id] = res
            progress.advance(task_id, 1)

        chunk_size = 25
        for i in range(0, len(to_search), chunk_size):
            chunk = to_search[i : i + chunk_size]
            await asyncio.gather(*(_worker(tr) for tr in chunk))

    return [results_map[t.ym_id] for t in tracks]


async def sync_playlist_to_apple(
    playlist: YandexPlaylist,
    storage: StateStorage,
    apple_client: AppleMusicClient,
    include_ambiguous: bool = False,
) -> None:
    if not playlist.tracks:
        return

    if include_ambiguous:
        with storage.conn:
            storage.conn.execute(
                """
                UPDATE tracks
                SET match_status = 'MATCHED'
                WHERE match_status = 'AMBIGUOUS' AND apple_id IS NOT NULL
                """
            )

    unadded = storage.get_unadded_playlist_tracks(playlist.playlist_key)
    if not unadded:
        console.print(
            f"[green]✓ Плейлист «{playlist.title}»: все найденные треки уже добавлены.[/green]"
        )
        return

    apple_pl_id = storage.get_apple_playlist_id(playlist.playlist_key)
    if not apple_pl_id:
        console.print(f"[cyan]Создаю плейлист «{playlist.title}»...[/cyan]")
        apple_pl_id = await apple_client.create_playlist(
            name=playlist.title,
            description=playlist.description,
        )
        storage.set_apple_playlist_id(playlist.playlist_key, apple_pl_id)

    batch_size = 50
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(
            f"Добавление в плейлист «{playlist.title}»...", total=len(unadded)
        )
        for start in range(0, len(unadded), batch_size):
            batch = unadded[start : start + batch_size]
            positions = [item[0] for item in batch]
            apple_ids = [item[2] for item in batch]

            await apple_client.add_tracks_to_playlist(apple_pl_id, apple_ids)
            storage.mark_playlist_tracks_added(playlist.playlist_key, positions)
            progress.advance(task_id, len(batch))


async def sync_likes_to_library(
    likes_playlist: YandexPlaylist,
    storage: StateStorage,
    apple_client: AppleMusicClient,
    favorite_likes: bool = True,
) -> None:
    ym_ids = [t.ym_id for t in likes_playlist.tracks]
    unadded = storage.get_unadded_library_tracks(ym_ids)
    if unadded:
        batch_size = 25
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
        ) as progress:
            task_id = progress.add_task(
                "Добавление треков в медиатеку...", total=len(unadded)
            )
            for start in range(0, len(unadded), batch_size):
                batch = unadded[start : start + batch_size]
                batch_ym_ids = [item[0] for item in batch]
                batch_apple_ids = [item[1] for item in batch]

                await apple_client.add_tracks_to_library(batch_apple_ids)
                storage.mark_library_tracks_added(batch_ym_ids)
                progress.advance(task_id, len(batch))
    else:
        console.print("[green]✓ Любимые треки уже добавлены в медиатеку.[/green]")

    if not favorite_likes:
        return

    unfavorited = storage.get_unfavorited_liked_tracks()
    if not unfavorited:
        console.print("[green]✓ Любимые треки уже добавлены в «Favourite Songs».[/green]")
        return

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(
            "Добавление в «Favourite Songs» (★)...",
            total=len(unfavorited),
        )
        chunk_size = 2
        for start in range(0, len(unfavorited), chunk_size):
            chunk = unfavorited[start : start + chunk_size]
            await asyncio.gather(*(apple_client.favorite_song(aid) for _, aid in chunk))
            storage.mark_tracks_favorited([yid for yid, _ in chunk])
            progress.advance(task_id, len(chunk))


def export_csv_reports(storage: StateStorage, reports_dir: Path) -> tuple[Path, Path]:
    rows = storage.get_all_tracks_for_report()
    full_report_path = reports_dir / "migration_full_report.csv"
    unmatched_report_path = reports_dir / "unmatched_tracks.csv"

    headers = [
        "status",
        "score",
        "yandex_artist",
        "yandex_title",
        "yandex_version",
        "yandex_album",
        "apple_artist",
        "apple_title",
        "apple_album",
        "apple_id",
        "notes",
    ]

    with (
        full_report_path.open("w", encoding="utf-8-sig", newline="") as f_full,
        unmatched_report_path.open("w", encoding="utf-8-sig", newline="") as f_unm,
    ):
        w_full = csv.writer(f_full)
        w_unm = csv.writer(f_unm)
        w_full.writerow(headers)
        w_unm.writerow(headers)

        for r in rows:
            artists = ", ".join(json.loads(r["artists_json"]))
            record = [
                r["match_status"],
                r["match_score"],
                artists,
                r["title"],
                r["version"] or "",
                r["album"] or "",
                r["apple_artist"] or "",
                r["apple_title"] or "",
                r["apple_album"] or "",
                r["apple_id"] or "",
                r["match_notes"] or "",
            ]
            w_full.writerow(record)
            if r["match_status"] != MatchStatus.MATCHED.value:
                w_unm.writerow(record)

    return full_report_path, unmatched_report_path


def print_summary(storage: StateStorage, full_csv: Path, unmatched_csv: Path) -> None:
    rows = storage.get_all_tracks_for_report()
    total = len(rows)
    matched = sum(1 for r in rows if r["match_status"] == MatchStatus.MATCHED.value)
    ambiguous = sum(1 for r in rows if r["match_status"] == MatchStatus.AMBIGUOUS.value)
    not_found = sum(1 for r in rows if r["match_status"] == MatchStatus.NOT_FOUND.value)

    table = Table(title="Итоги")
    table.add_column("Статус", style="bold")
    table.add_column("Кол-во", justify="right")
    table.add_column("Доля", justify="right")

    pct = lambda n: f"{(n / total * 100):.1f}%" if total else "0%"
    table.add_row("[green]Найдено (MATCHED)[/green]", str(matched), pct(matched))
    table.add_row("[yellow]Под вопросом (AMBIGUOUS)[/yellow]", str(ambiguous), pct(ambiguous))
    table.add_row("[red]Не найдено (NOT_FOUND)[/red]", str(not_found), pct(not_found))
    table.add_row("[bold]Всего[/bold]", str(total), "100%")

    console.print()
    console.print(table)
    console.print(f"\nПолный отчёт: {full_csv}")
    console.print(f"Ненайденные треки: {unmatched_csv}")


async def async_main() -> int:
    args = parse_args()
    cfg = load_config()

    console.print(
        Panel.fit(
            "[bold]Yandex Music -> Apple Music[/bold]",
            border_style="cyan",
        )
    )

    try:
        ym_exporter, apple_client, ym_user, storefront = await verify_connections(cfg)
    except (ValueError, AppleMusicAuthError) as exc:
        console.print(f"\n[bold red]Ошибка авторизации:[/bold red] {exc}")
        return 1
    except Exception as exc:
        console.print(f"\n[bold red]Ошибка подключения:[/bold red] {exc}")
        return 1

    console.print(f"[green]✓ Яндекс Музыка:[/green] [bold]{ym_user}[/bold]")
    console.print(
        f"[green]✓ Apple Music:[/green] регион [bold]{storefront.upper()}[/bold]"
    )

    if args.check_auth:
        await apple_client.close()
        return 0

    mode = args.mode
    if not mode:
        mode = Prompt.ask(
            "\nЧто переносить?",
            choices=["all", "likes", "playlists"],
            default="all",
        )

    storage = StateStorage(cfg.db_path)
    try:
        playlists_to_process: list[YandexPlaylist] = []
        likes_playlist: YandexPlaylist | None = None

        if mode in ("all", "likes"):
            console.print("\n[cyan]Выгружаю «Мне нравится» из Яндекс Музыки...[/cyan]")
            likes_playlist = ym_exporter.fetch_liked_tracks()
            console.print(
                f"[green]✓ Треков в «Мне нравится»:[/green] [bold]{len(likes_playlist.tracks)}[/bold]"
            )
            storage.save_playlist_structure(
                likes_playlist.playlist_key,
                likes_playlist.title,
                likes_playlist.tracks,
            )
            playlists_to_process.append(likes_playlist)

        if mode in ("all", "playlists"):
            console.print("\n[cyan]Выгружаю плейлисты из Яндекс Музыки...[/cyan]")
            user_playlists = ym_exporter.fetch_user_playlists()
            console.print(
                f"[green]✓ Найдено плейлистов:[/green] [bold]{len(user_playlists)}[/bold]"
            )
            for pl in user_playlists:
                console.print(f"  • {pl.title} ({len(pl.tracks)})")
                storage.save_playlist_structure(pl.playlist_key, pl.title, pl.tracks)
                playlists_to_process.append(pl)

        all_tracks: list[YandexTrack] = []
        for pl in playlists_to_process:
            all_tracks.extend(pl.tracks)

        if not all_tracks:
            console.print("[yellow]Нет треков для переноса.[/yellow]")
            return 0

        console.print()
        await match_tracks_batch(
            tracks=all_tracks,
            storage=storage,
            apple_client=apple_client,
            threshold=cfg.match_threshold,
            rematch=args.rematch,
        )

        if args.dry_run:
            console.print("\n[yellow]Режим --dry-run: изменения в Apple Music не вносились.[/yellow]")
        else:
            console.print()
            if likes_playlist and likes_playlist.tracks:
                if not args.no_likes_playlist:
                    await sync_playlist_to_apple(
                        playlist=likes_playlist,
                        storage=storage,
                        apple_client=apple_client,
                        include_ambiguous=args.include_ambiguous,
                    )
                if not args.no_library:
                    await sync_likes_to_library(
                        likes_playlist=likes_playlist,
                        storage=storage,
                        apple_client=apple_client,
                        favorite_likes=True,
                    )

            for pl in playlists_to_process:
                if pl.playlist_key == "likes":
                    continue
                await sync_playlist_to_apple(
                    playlist=pl,
                    storage=storage,
                    apple_client=apple_client,
                    include_ambiguous=args.include_ambiguous,
                )

        full_csv, unmatched_csv = export_csv_reports(storage, cfg.reports_dir)
        print_summary(storage, full_csv, unmatched_csv)
        return 0
    finally:
        storage.close()
        await apple_client.close()


def main() -> None:
    try:
        exit_code = asyncio.run(async_main())
    except KeyboardInterrupt:
        console.print(
            "\n[yellow]Остановлено. Прогресс сохранён в migration_state.db — "
            "при повторном запуске продолжит с того же места.[/yellow]"
        )
        exit_code = 130
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

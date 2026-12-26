"""Merge already-downloaded episodes into one movie per show.

Older versions of this tool kept every episode as a separate file. Turning the
merge feature on afterwards would only take effect for shows that get synced
again, which is slow (a sync re-walks the whole site) and pointless when all the
bytes are already on disk.

This module works purely from the local library: it walks every album folder,
collects the episode files that are already there, merges them, and deletes the
per-episode files the same way a normal sync would. No network access at all, so
it is safe to run against a library whose site has moved or gone away.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json
import logging
import os
import re
import shutil
import subprocess

from .core import sanitize_filename, write_movie_nfo
from .download import merge_videos


LOG = logging.getLogger('HGXZ')
ALBUM_PATTERN = re.compile(r'^(?P<title>.+?) \[huangguo-(?P<id>\d+)\]$')
EPISODE_PATTERN = re.compile(r'\.S(\d+)E(\d+)\.(?:mp4|mkv|ts)$', re.I)


@dataclass
class LocalEpisode:
    number: int
    path: Path


def _collect_episodes(album_dir: Path) -> list[LocalEpisode]:
    """Episode files under an album folder, ordered by episode number.

    Handles both ``Season 01/`` and a flat folder, because older versions of
    the tool (and manual edits) left files in either layout.
    """
    found: dict[int, Path] = {}
    for path in album_dir.rglob('*'):
        if not path.is_file():
            continue
        match = EPISODE_PATTERN.search(path.name)
        if not match:
            continue
        number = int(match.group(2))
        # Prefer the largest file if duplicates exist in both layouts.
        current = found.get(number)
        if current is None or path.stat().st_size > current.stat().st_size:
            found[number] = path
    return [LocalEpisode(n, found[n]) for n in sorted(found)]


def _read_title(album_dir: Path) -> tuple[str, int]:
    name = album_dir.name
    match = ALBUM_PATTERN.match(name)
    if match:
        return match.group('title'), int(match.group('id'))
    return name, 0


def _plan_merge(album_dir: Path, title: str, episodes: list[LocalEpisode]) -> dict:
    """Decide how the loose episode files relate to an existing merged movie.

    Modes:
      fresh       no movie yet -> merge every loose episode file
      incremental a movie exists and loose files extend it contiguously
      leftovers   the movie already contains every loose file (duplicates)
      waiting     loose files start after a gap and cannot be appended yet
    """
    from .core import movie_target
    existing = find_existing_movie(album_dir.parent, title)
    if existing is None:
        numbers = sorted(e.number for e in episodes)
        n = max(numbers)
        _dir, target = movie_target(title, n, album_dir.parent)
        return {'mode': 'fresh', 'target': target, 'prefix': None,
                'leftovers': [], 'sources': sorted(episodes, key=lambda e: e.number),
                'covered': set(numbers), 'n': n, 'deferred': []}
    k = episode_count_from_name(existing.stem)
    leftovers = [e for e in episodes if e.number <= k]
    newer = sorted((e for e in episodes if e.number > k), key=lambda e: e.number)
    contiguous: list[LocalEpisode] = []
    expect = k + 1
    for ep in newer:
        if ep.number == expect:
            contiguous.append(ep)
            expect += 1
        else:
            break
    deferred = newer[len(contiguous):]
    if contiguous:
        n = contiguous[-1].number
        _dir, target = movie_target(title, n, album_dir.parent)
        covered = set(range(1, k + 1)) | {e.number for e in contiguous}
        return {'mode': 'incremental', 'target': target, 'prefix': existing,
                'leftovers': leftovers, 'sources': contiguous,
                'covered': covered, 'n': n, 'deferred': deferred}
    if leftovers:
        return {'mode': 'leftovers', 'target': existing, 'prefix': None,
                'leftovers': leftovers, 'sources': [],
                'covered': set(range(1, k + 1)), 'n': k, 'deferred': deferred}
    return {'mode': 'waiting', 'target': existing, 'prefix': None,
            'leftovers': [], 'sources': [], 'covered': set(), 'n': k,
            'deferred': deferred}


def merge_library(root: Path, *, delete_episodes: bool = True,
                  dry_run: bool = False, force: bool = False,
                  state=None) -> dict:
    """Merge every album folder under ``root`` that still has loose episodes.

    ``force`` rebuilds a movie from its loose episode files only when they
    cover it completely. A movie is never rebuilt from a partial set of
    leftovers, and the movie file is never one of its own merge inputs.
    """
    result = {'albums': 0, 'merged': 0, 'skipped': 0, 'failed': 0, 'details': []}
    # Older merges recorded merged_episodes=0, which makes episode_done think
    # every episode is missing and re-downloads whole shows. Repair first.
    if state is not None and not dry_run:
        try:
            repair_merge_counts(state)
        except Exception as exc:
            LOG.debug('merge count repair failed: %s', exc)
    if not root.is_dir():
        raise FileNotFoundError(f'media root not found: {root}')

    if not dry_run:
        _migrate_legacy_flat_movies(root)
        if state is not None:
            _backfill_merge_table(root, state)

    album_dirs = sorted(p.parent for p in root.rglob('tvshow.nfo'))
    # A folder that only has episodes (no tvshow.nfo) still deserves merging.
    for path in root.rglob('*'):
        if path.is_dir() and ALBUM_PATTERN.match(path.name) and path not in album_dirs:
            album_dirs.append(path)

    for album_dir in album_dirs:
        episodes = _collect_episodes(album_dir)
        if not episodes:
            continue
        result['albums'] += 1
        title, album_id = _read_title(album_dir)
        plan = _plan_merge(album_dir, title, episodes)
        mode = plan['mode']
        target: Path = plan['target']

        if mode == 'leftovers' and force:
            # --force-merge: rebuild when the loose files still cover the whole
            # movie (e.g. the per-episode files were kept on purpose).
            numbers = sorted(e.number for e in plan['leftovers'])
            if numbers == list(range(1, plan['n'] + 1)):
                plan = {'mode': 'fresh', 'target': target, 'prefix': None,
                        'leftovers': [],
                        'sources': sorted(plan['leftovers'], key=lambda e: e.number),
                        'covered': set(numbers), 'n': plan['n'], 'deferred': []}
                mode = 'fresh'

        if mode == 'waiting':
            result['skipped'] += 1
            result['details'].append({'dir': str(album_dir), 'status': 'waiting-gap'})
            LOG.warning('%s: 已有合并电影 %s，但残留分集 %s 与集序不连续，暂不合并',
                        album_dir.name, target.name,
                        sorted(e.number for e in episodes)[:10])
            continue

        if mode == 'leftovers':
            result['skipped'] += 1
            result['details'].append({'dir': str(album_dir), 'status': 'already-merged'})
            LOG.info('skip %s: %s already exists', album_dir.name, target.name)
            prev = state.merged_covered(album_id) if (state is not None and album_id) else set()
            base_covered = set(prev) if prev else set(plan['covered'])
            # A loose episode number that the ledger does not place inside the
            # movie is not a duplicate: it is an episode that was omitted from
            # an earlier merge (e.g. it had failed back then) and succeeded
            # later. It cannot be appended in episode order, so keep its file
            # instead of deleting it and claiming the movie contains it.
            in_movie = [e for e in plan['leftovers'] if e.number in base_covered]
            holes = [e for e in plan['leftovers'] if e.number not in base_covered]
            covered_set = base_covered | {e.number for e in in_movie}
            if holes:
                LOG.warning('%s: 第 %s 集不在已合并电影 %s 中，无法按集序追加，已保留分集文件；'
                            '请执行 --redownload %s 重下重修',
                            album_dir.name, [e.number for e in holes][:10],
                            target.name, album_id or 'ID')
                result['details'][-1]['holes'] = [e.number for e in holes]
            # The movie exists, but stale episode files may still be on disk
            # (e.g. re-downloaded after an older bug). Point the episode rows at
            # the movie and, if asked, delete the duplicates so the next sync
            # does not treat them as missing and fetch the show again.
            if state is not None and album_id and not dry_run:
                try:
                    # The movie name is authoritative: a leftover folder may
                    # hold only a few episodes of a much longer merged movie.
                    movie_bytes = int(target.stat().st_size)
                    covered = max(covered_set) if covered_set else plan['n']
                    state.mark_merge(album_id, str(target), covered, movie_bytes,
                                     covered_episodes=sorted(covered_set) if covered_set else None)
                    share = movie_bytes // max(1, len(covered_set) or covered)
                    for ep in in_movie:
                        try:
                            state.mark_episode(album_id, ep.number, str(target),
                                               'done', share)
                        except Exception:
                            pass
                except Exception as exc:
                    LOG.debug('cannot repoint skipped merge %s: %s', album_id, exc)
            # Rescue the poster before pruning the old show folder: _prune
            # deletes album_dir/poster.jpg unconditionally, and this skip branch
            # never ran _write_sidecars, so without this the cover would be lost.
            if not dry_run:
                try:
                    poster = album_dir / 'poster.jpg'
                    movie_poster = target.parent / f'{target.stem}-poster.jpg'
                    if poster.is_file() and not movie_poster.is_file():
                        poster.replace(movie_poster)
                except OSError as exc:
                    LOG.warning('cannot move poster for %s: %s', album_dir.name, exc)
            if delete_episodes and not dry_run:
                for episode in in_movie:
                    try:
                        episode.path.unlink()
                        episode.path.with_suffix('.nfo').unlink(missing_ok=True)
                    except OSError as exc:
                        LOG.warning('cannot delete %s: %s', episode.path, exc)
                kept = holes + plan['deferred']
                if kept:
                    LOG.warning('%s: 分集 %s 不在电影覆盖范围内或与集序不连续，已保留',
                                album_dir.name,
                                sorted(e.number for e in kept))
                else:
                    _prune(album_dir)
            continue

        if dry_run:
            result['details'].append({
                'dir': str(album_dir), 'status': 'would-merge',
                'episodes': len(plan['sources']), 'target': str(target)})
            LOG.info('[dry-run] would merge %d episode(s) of %s -> %s',
                     len(plan['sources']), album_dir.name, target.name)
            continue

        inputs: list[Path] = ([plan['prefix']] if plan['prefix'] is not None else []) + \
                             [e.path for e in plan['sources']]
        covered_set = set(plan['covered'])
        base_covered = set(covered_set)
        if mode == 'incremental':
            # Prefer the exact set recorded in state: a movie built with an
            # omitted episode (hole) must not gain that episode in its ledger.
            prev = state.merged_covered(album_id) if (state is not None and album_id) else set()
            if prev:
                base_covered = set(prev)
                covered_set = prev | {e.number for e in plan['sources']}
        # Leftover episode files whose numbers the movie does not cover are
        # omitted episodes that were downloaded later (a hole). They cannot be
        # inserted into an already ordered movie: keep them and never mark them
        # as covered.
        safe_leftovers = [e for e in plan['leftovers'] if e.number in base_covered]
        hole_leftovers = [e for e in plan['leftovers'] if e.number not in base_covered]
        if hole_leftovers:
            LOG.warning('%s: 第 %s 集不在已合并电影中，无法按集序追加，已保留分集文件',
                        album_dir.name, [e.number for e in hole_leftovers][:10])
        n_total = max(covered_set) if covered_set else plan['n']
        if n_total != plan['n']:
            from .core import movie_target
            _dir, target = movie_target(title, n_total, album_dir.parent)

        LOG.info('merging %d file(s) of %s -> %s',
                 len(inputs), album_dir.name, target.name)
        try:
            info = merge_videos(inputs, target)
        except Exception as exc:
            result['failed'] += 1
            result['details'].append({'dir': str(album_dir), 'status': 'failed',
                                      'error': str(exc)[:300]})
            LOG.error('merge failed for %s: %s', album_dir.name, exc)
            continue

        _write_sidecars(album_dir, target, title, album_id, n_total, info)
        prune_stale_movie_folders(target.parent.parent, title, target.parent,
                                  dry_run=dry_run)
        if state is not None and album_id:
            try:
                movie_bytes = int((info or {}).get('size', 0))
                state.mark_merge(album_id, str(target), n_total, movie_bytes,
                                 covered_episodes=sorted(covered_set) if covered_set else None)
                # Repoint every episode record that is now inside the movie so
                # future syncs do not treat the episodes as missing and
                # re-download them.
                share = movie_bytes // max(1, len(covered_set) or n_total)
                for rec in state.episode_rows(album_id):
                    if int(rec['episode']) in covered_set:
                        try:
                            state.mark_episode(album_id, rec['episode'], str(target),
                                               'done', share)
                        except Exception:
                            pass
            except Exception as exc:
                LOG.debug('cannot record merge for %s: %s', album_id, exc)
        result['merged'] += 1

        if delete_episodes:
            for episode in safe_leftovers + plan['sources']:
                try:
                    episode.path.unlink()
                    episode.path.with_suffix('.nfo').unlink(missing_ok=True)
                except OSError as exc:
                    LOG.warning('cannot delete %s: %s', episode.path, exc)
            kept = hole_leftovers + plan['deferred']
            if kept:
                LOG.warning('%s: 分集 %s 不在电影覆盖范围内或与集序不连续，已保留',
                            album_dir.name,
                            sorted(e.number for e in kept))
            else:
                _prune(album_dir)

        detail = {'dir': str(album_dir), 'status': 'merged',
                  'episodes': len(plan['sources']), 'target': str(target)}
        if hole_leftovers:
            detail['holes'] = [e.number for e in hole_leftovers]
        result['details'].append(detail)
        LOG.info('merged %s (%d 集, %.1f MB)', target.name, n_total,
                 (info.get('size') or 0) / 1024 / 1024)
    return result


def _migrate_legacy_flat_movies(root: Path) -> int:
    """Move already-merged movies that were written flat next to every other
    show into their own folder, matching the current Emby-movie layout.

    Older versions (and early adopters of the merge feature) left
    ``剧名 (全N集).mp4`` directly under the library root. We relocate each such
    file together with its ``.nfo`` and ``-poster.jpg`` into a dedicated
    ``剧名 (全N集)/`` folder. Already-folded movies are skipped, and any file
    still paired with a live ``[huangguo-id]`` source folder is left alone.
    """
    pattern = re.compile(r'^(?P<name>.+?) \(全\d+集\)\.mp4$')
    moved = 0
    try:
        for child in root.rglob('*.mp4'):
            match = pattern.match(child.name)
            if not match:
                continue
            # Relocate only files that sit directly in a library folder (e.g.
            # /media/AI成人短剧/剧名 (全N集).mp4), and only if they are not
            # already inside a same-named show folder. The folded file is
            # <root>/剧名 (全N集)/剧名 (全N集).mp4, so its parent directory
            # name equals the file stem -- comparing against the title alone
            # missed that and re-nested already-folded movies whenever root
            # itself was a library directory (--merge-existing /media/.../分类).
            if child.parent.name == child.stem:
                continue
            dest_dir = child.parent / child.stem
            if dest_dir == child.parent:
                continue
            dest_dir.mkdir(parents=True, exist_ok=True)
            for src in (child, child.with_suffix('.nfo')):
                if src.is_file():
                    src.replace(dest_dir / src.name)
            poster = child.with_name(f'{child.stem}-poster.jpg')
            if poster.is_file():
                poster.replace(dest_dir / poster.name)
            moved += 1
    except OSError as exc:
        LOG.warning('movie migration interrupted: %s', exc)
    if moved:
        LOG.info('migrated %d legacy flat movie(s) into per-show folders', moved)
    return moved




MOVIE_FOLDER = re.compile(r'^(?P<title>.+?) \(全(?P<count>\d+)集\)$')


def episode_count_from_name(name: str) -> int:
    """Read N out of ``剧名 (全N集)``; 0 when the name has no such suffix."""
    m = re.search(r'\(全(\d+)集\)', name)
    return int(m.group(1)) if m else 0


def repair_merge_counts(state, *, dry_run: bool = False) -> int:
    """Fix merges rows whose merged_episodes does not match the movie name.

    ``mark_merge`` used to be called with a hard-coded 0 while backfilling, so
    every backfilled show claimed to cover zero episodes. ``episode_done``
    relies on that number to decide an episode already lives inside the merged
    movie, so a 0 made the whole show look un-downloaded and re-downloaded it.
    """
    fixed = 0
    try:
        rows = state.merge_rows_with_titles()
    except Exception as exc:
        LOG.warning('cannot read merges: %s', exc)
        return fixed
    for row in rows:
        path = row.get('path') or ''
        if not path:
            continue
        movie = Path(path)
        # Older rows still hold the flat layout path
        # (库/剧名 (全N集).mp4) while the file now lives inside a folder
        # (库/剧名 (全N集)/剧名 (全N集).mp4). Follow the move.
        relocated = None
        if not movie.is_file():
            for cand in (movie.parent / movie.stem / movie.name,
                         find_existing_movie(movie.parent, row.get('title') or '')):
                if cand and cand.is_file():
                    relocated = cand
                    break
        if relocated is not None:
            LOG.info('relocate merge row %s: %s -> %s',
                     row.get('title'), path, relocated)
            movie = relocated
            path = str(relocated)
        want = episode_count_from_name(movie.stem)
        have = int(row.get('merged_episodes') or 0)
        size_have = int(row.get('size_bytes') or 0)
        size_want = 0
        try:
            size_want = movie.stat().st_size if movie.is_file() else 0
        except OSError:
            size_want = 0
        covered = state.merged_covered(row['album_id'], row)
        if covered:
            # The highest episode actually inside the movie is the authoritative
            # count; the name may have been derived from a count that ignored
            # gaps (an omitted failed episode number).
            target_count = max(covered)
            count_ok = target_count == have
        else:
            target_count = want if want > 0 else have
            count_ok = want <= 0 or want == have
        size_ok = not size_want or size_want == size_have
        # A relocation must be persisted even when count and size already agree:
        # otherwise the corrected path is recomputed and thrown away every run,
        # leaving the row pointing at a file that no longer exists.
        if count_ok and size_ok and relocated is None:
            continue
        if dry_run:
            LOG.info('[dry-run] would fix merge row %s: episodes %s -> %s, size %s -> %s',
                     row.get('title'), have, target_count, size_have, size_want)
            fixed += 1
            continue
        try:
            state.mark_merge(row['album_id'], path, target_count, size_want,
                             covered_episodes=sorted(covered) if covered else None)
            fixed += 1
            LOG.info('fixed merge row %s: episodes %s -> %s, size %s -> %s',
                     row.get('title'), have, target_count, size_have, size_want)
        except Exception as exc:
            LOG.warning('cannot fix merge row %s: %s', row.get('album_id'), exc)
    return fixed


def _backfill_merge_table(root: Path, state) -> int:
    """Record already-merged movies into the merges table.

    Older manual merges never called mark_merge, so the WebUI's poster endpoint
    (which reads merges.path) could not find their cover. We walk every album in
    the state DB, and if its merged movie file already exists on disk but the
    merges table has no path for it, we upsert the path so the cover resolves.
    """
    pathed = 0
    # Directory listings are cached per library folder: an unmerged album used
    # to re-scan the whole library (thousands of entries, one stat each) for
    # every row, which took minutes on a NAS.
    folder_names: dict[Path, list[str]] = {}

    def cached_folders(lib_root: Path) -> list[str]:
        if lib_root not in folder_names:
            names: list[str] = []
            try:
                with os.scandir(lib_root) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                names.append(entry.name)
                        except OSError:
                            continue
            except OSError:
                names = []
            folder_names[lib_root] = names
        return folder_names[lib_root]

    try:
        for row in state.all_albums():
            album_id = row['id']
            if state.merge_row(album_id):
                continue
            directory = row.get('directory') or ''
            if not directory:
                continue
            lib_root = Path(directory).parent
            if not lib_root.is_dir():
                continue
            title = row['title']
            count = int(row.get('episode_count') or 0)
            movie = None
            # The merged file name uses the actual episode count; try the
            # declared count and a few neighbours in case it differs slightly.
            for n in (count, count - 1, count + 1):
                if n <= 0:
                    continue
                folder = lib_root / f'{sanitize_filename(title)} (全{n}集)'
                cand = folder / f'{folder.name}.mp4'
                if cand.is_file():
                    movie = cand
                    break
            if movie is None:
                # Fallback: any "全N集" folder whose name starts with the title.
                # glob would treat [huangguo-...] as a character class, and the
                # title itself may contain brackets, so match names by hand.
                prefix = f'{sanitize_filename(title)} (全'
                folders = [lib_root / folder for folder in cached_folders(lib_root)
                           if folder.startswith(prefix) and MOVIE_FOLDER.match(folder)]
                for folder in folders:
                    cand = folder / f'{folder.name}.mp4'
                    if cand.is_file():
                        movie = cand
                        break
            if movie is None:
                continue
            # The count must come from the movie name: recording 0 made every
            # episode look un-downloaded, which re-downloaded whole shows.
            covered = episode_count_from_name(movie.stem)
            state.mark_merge(album_id, str(movie), covered,
                             int(movie.stat().st_size))
            pathed += 1
    except Exception as exc:
        LOG.debug('merge table backfill interrupted: %s', exc)
    if pathed:
        LOG.info('backfilled %d merged movie(s) into merges table', pathed)
    return pathed

def find_existing_movie(lib_root: Path, title: str) -> Path | None:
    """The existing merged movie for ``title`` with the highest episode count."""
    name = sanitize_filename(title)
    best: Path | None = None
    best_count = -1
    try:
        folders = [d for d in lib_root.iterdir()
                   if d.is_dir() and d.name.startswith(f'{name} (全')
                   and MOVIE_FOLDER.match(d.name)]
    except OSError:
        return None
    for folder in folders:
        movie = folder / f'{folder.name}.mp4'
        if not movie.is_file():
            continue
        count = episode_count_from_name(movie.stem)
        if count > best_count:
            best, best_count = movie, count
    return best


def prune_stale_movie_folders(lib_root: Path, title: str, keep_dir: Path,
                              *, dry_run: bool = False) -> list[str]:
    """Delete older ``剧名 (全N集)/`` folders for the same show.

    Incremental merges append new episodes and produce a new file name whose
    episode count differs (``(全1集)`` -> ``(全2集)`` -> ...). The previous
    folder is only removed by the sync path, so a manual ``--merge-existing``
    run left every earlier count behind, which looks like duplicated downloads
    in Emby and the file manager. Anything strictly older than ``keep_dir`` is a
    prefix of it and therefore safe to drop.
    """
    removed: list[str] = []
    name = sanitize_filename(title)
    keep_count = episode_count_from_name(keep_dir.name)
    try:
        candidates = [d for d in lib_root.iterdir()
                      if d.is_dir() and d != keep_dir
                      and d.name.startswith(f'{name} (全')
                      and MOVIE_FOLDER.match(d.name)
                      # Never remove a folder covering MORE episodes: it may be
                      # the complete movie while we are holding only leftovers.
                      and episode_count_from_name(d.name) < keep_count]
    except OSError:
        return removed
    for folder in candidates:
        if dry_run:
            LOG.info('[dry-run] would remove stale movie folder %s', folder)
            removed.append(str(folder))
            continue
        try:
            shutil.rmtree(folder)
            removed.append(str(folder))
            LOG.info('removed stale movie folder %s', folder)
        except OSError as exc:
            LOG.warning('cannot remove %s: %s', folder, exc)
    return removed


def _keyframe_sizes(path: Path, *, duration: float = 0.0,
                    episodes: int = 0,
                    limit: int | None = None) -> list[str] | None:
    """Distinct frame sizes among sampled video frames.

    A file merged with stream copy from episodes of different resolutions keeps
    one declared size in its header but carries frames of the other sizes; that
    mismatch is what breaks playback. Decoding every keyframe of a 1-2 hour
    movie takes tens of seconds per file on a NAS (an audit of hundreds of
    shows took hours), so probe a bounded set of positions with fast seeks
    instead: a uniform grid plus the middle of each episode when the count is
    known. Returns None when the video cannot be decoded at all (itself a sign
    of a corrupted merge).
    """
    times: list[float] = []
    if duration > 0:
        points = {duration * (i + 0.5) / 12 for i in range(12)}
        if 1 < episodes <= 32:
            points.update(duration * (k + 0.5) / episodes
                          for k in range(episodes))
        times = sorted(t for t in points if 0 <= t < duration)
    if times:
        intervals = ','.join(f'{t:.3f}%+#1' for t in times)
        cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
               '-skip_frame', 'nokey', '-show_entries', 'frame=width,height',
               '-of', 'csv=p=0', '-read_intervals', intervals, str(path)]
        timeout = 120
    else:
        # Duration unknown: fall back to scanning the whole file.
        cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
               '-skip_frame', 'nokey', '-show_entries', 'frame=width,height',
               '-of', 'csv=p=0', str(path)]
        timeout = 600
    try:
        result = subprocess.run(cmd, check=True, capture_output=True,
                                text=True, timeout=timeout)
    except Exception as exc:
        LOG.debug('cannot scan %s: %s', path, exc)
        return None
    sizes = []
    for line in (result.stdout or '').splitlines():
        parts = [x for x in line.strip().split(',') if x.strip()]
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            size = f'{parts[0]}x{parts[1]}'
            if size not in sizes:
                sizes.append(size)
                if limit and len(sizes) > limit:
                    break
    return sizes


def _fps_value(text) -> float:
    try:
        num, _, den = str(text).partition('/')
        denominator = float(den) if den else 1.0
        value = float(num) / denominator if denominator else 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0
    return value if value > 0 else 0.0


def audit_merged(root: Path, state, *, limit: int | None = None) -> dict:
    """Find merged movies whose streams were corrupted by stream copying.

    Only files that still exist are inspected. Nothing is modified: the report
    is meant to be turned into ``--redownload`` calls, because the per-episode
    files are gone and the merge cannot be repaired in place.
    """
    report = {'checked': 0, 'suspicious': [], 'missing': 0}
    try:
        rows = state.merge_rows_with_titles()
    except Exception as exc:
        LOG.warning('cannot read merges: %s', exc)
        return report
    LOG.info('audit merged: inspecting %d merge record(s)%s',
             len(rows), f' (limit {limit})' if limit else '')
    for row in rows:
        if limit is not None and report['checked'] >= limit:
            break
        path = row.get('path') or ''
        if not path:
            continue
        movie = Path(path)
        if not movie.is_file():
            report['missing'] += 1
            continue
        report['checked'] += 1
        if report['checked'] % 100 == 0:
            LOG.info('audit merged: %d checked, %d suspicious',
                     report['checked'], len(report['suspicious']))
        reasons: list[str] = []
        duration = 0.0
        video_dur = audio_dur = 0.0
        meta_ok = False
        try:
            probe = subprocess.run([
                'ffprobe', '-v', 'error', '-show_entries',
                'format=duration:stream=codec_type,duration,r_frame_rate,avg_frame_rate',
                '-of', 'json', str(movie)],
                check=True, capture_output=True, text=True, timeout=120)
            payload = json.loads(probe.stdout)
            try:
                duration = float((payload.get('format') or {}).get('duration') or 0)
            except (TypeError, ValueError):
                duration = 0.0
            r_fps = avg_fps = 0.0
            for stream in payload.get('streams') or []:
                kind = stream.get('codec_type')
                try:
                    value = float(stream.get('duration') or 0)
                except (TypeError, ValueError):
                    value = 0.0
                if kind == 'video':
                    if not video_dur:
                        video_dur = value
                    if not r_fps:
                        r_fps = _fps_value(stream.get('r_frame_rate'))
                    if not avg_fps:
                        avg_fps = _fps_value(stream.get('avg_frame_rate'))
                elif kind == 'audio' and not audio_dur:
                    audio_dur = value
            meta_ok = True
            if video_dur and audio_dur and abs(video_dur - audio_dur) > 0.5:
                reasons.append(f'音视频流时长差 {abs(video_dur - audio_dur):.1f} 秒')
            if r_fps and avg_fps and abs(avg_fps - r_fps) / r_fps > 0.05:
                reasons.append(f'帧率异常（标称 {r_fps:.2f}，实际 {avg_fps:.2f}）')
        except Exception as exc:
            LOG.debug('cannot probe %s: %s', movie, exc)
            reasons.append('无法读取流信息（文件可能已损坏）')
        if meta_ok:
            episodes = int(row.get('merged_episodes') or 0)
            if not episodes:
                episodes = episode_count_from_name(movie.stem)
            sizes = _keyframe_sizes(movie, duration=duration or video_dur,
                                    episodes=episodes)
            if sizes is None:
                reasons.append('无法解码视频关键帧（文件可能已损坏）')
            elif len(sizes) > 1:
                reasons.append('分辨率不一致: ' + ' / '.join(sizes))
        if reasons:
            report['suspicious'].append({
                'album_id': row.get('album_id'),
                'title': row.get('title'),
                'path': str(movie),
                'reasons': reasons,
            })
            LOG.warning('可疑 %s [%s]: %s', row.get('album_id'),
                        row.get('title'), '；'.join(reasons))
    return report


def _contains_mp4(directory: Path) -> bool:
    """True when the tree still has an .mp4 file (os.walk avoids per-file stats)."""
    try:
        for _root, _dirs, files in os.walk(directory):
            for filename in files:
                if filename.lower().endswith('.mp4'):
                    return True
    except OSError:
        return True
    return False


def cleanup_merged(root: Path, state, *, dry_run: bool = False) -> dict:
    """Tidy up leftovers around already-merged shows.

    A merged show should only exist as ``剧名 (全N集)/``. Older versions of the
    sync recreated the TV layout (``剧名 [huangguo-id]/Season 01/`` plus
    ``tvshow.nfo``) on every run even after the episodes were merged away, so
    libraries ended up with an empty show folder next to the movie. This removes
    those empty leftovers (after rescuing any cover they still hold) and reports
    duplicate movie folders for the same show.

    Nothing is deleted when the show folder still contains videos: those are
    real downloads, not leftovers.
    """
    from .core import sanitize_filename
    result = {'removed': 0, 'rescued_posters': 0, 'duplicates': [],
              'removed_duplicates': 0, 'skipped': 0}
    try:
        rows = state.merge_rows_with_titles()
    except Exception as exc:
        LOG.warning('cannot read merges: %s', exc)
        return result

    # Cache each library folder's entries once. Scanning the directory for
    # every album (thousands of entries, a stat per entry) made cleanup take
    # 10-20 seconds per show on a NAS.
    dir_cache: dict[Path, list[tuple[Path, str]]] = {}

    def cached_dirs(lib_dir: Path) -> list[tuple[Path, str]]:
        if lib_dir not in dir_cache:
            entries: list[tuple[Path, str]] = []
            try:
                with os.scandir(lib_dir) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                entries.append((Path(entry.path), entry.name))
                        except OSError:
                            continue
            except OSError:
                entries = []
            dir_cache[lib_dir] = entries
        return dir_cache[lib_dir]

    LOG.info('cleanup merged: inspecting %d merge record(s)%s',
             len(rows), ' (dry-run)' if dry_run else '')
    for index, row in enumerate(rows, 1):
        if index % 100 == 0:
            LOG.info('cleanup merged: %d/%d', index, len(rows))
        movie = Path(row['path'])
        if not movie.is_file():
            continue
        lib = movie.parent.parent
        title = (row.get('title') or '').strip()
        if not title or not lib.is_dir():
            continue
        name = sanitize_filename(title)
        entries = cached_dirs(lib)
        # Pick the folder with the highest episode count as the keeper: an
        # incremental merge always contains every earlier episode, so the
        # smaller folders are strict prefixes and safe to drop.
        all_folders = [d for d, folder_name in entries
                       if folder_name.startswith(f'{name} (全')
                       and MOVIE_FOLDER.match(folder_name)]
        def _count(folder: Path) -> int:
            m = MOVIE_FOLDER.match(folder.name)
            return int(m.group('count')) if m else -1
        if all_folders:
            keep_dir = max(all_folders, key=_count)
            others = [d for d in all_folders if d != keep_dir]
            if others:
                result['duplicates'].append(
                    {'title': title, 'keep': str(keep_dir),
                     'others': [str(d) for d in others]})
                for folder in others:
                    if dry_run:
                        LOG.info('[dry-run] would remove duplicate movie folder %s',
                                 folder)
                        continue
                    if not folder.exists():
                        continue
                    try:
                        shutil.rmtree(folder)
                        result['removed_duplicates'] = \
                            result.get('removed_duplicates', 0) + 1
                        LOG.info('removed duplicate movie folder %s', folder)
                    except OSError as exc:
                        LOG.warning('cannot remove %s: %s', folder, exc)
            movie = keep_dir / f'{keep_dir.name}.mp4'
            # If the merge row pointed at a smaller folder that was just
            # removed, repoint it at the kept movie; otherwise the next sync
            # sees a missing movie, treats every episode as un-downloaded and
            # fetches the whole show again.
            if (not dry_run and movie.is_file()
                    and str(movie) != (row.get('path') or '')):
                try:
                    keep_count = _count(keep_dir)
                    covered = state.merged_covered(row['album_id'], row)
                    ledger = (set(range(1, keep_count + 1))
                              if keep_count > 0 else covered)
                    merged_count = (keep_count if keep_count > 0
                                    else (max(covered) if covered else 0))
                    state.mark_merge(row['album_id'], str(movie), merged_count,
                                     movie.stat().st_size,
                                     covered_episodes=sorted(ledger) if ledger else None)
                    LOG.info('updated merge row %s: %s -> %s',
                             row['album_id'], row.get('path'), movie)
                except Exception as exc:
                    LOG.warning('cannot update merge row %s: %s',
                                row['album_id'], exc)
        movie_poster = movie.parent / f'{movie.stem}-poster.jpg'
        # NOTE: glob treats [huangguo-*] as a character class, so match the
        # show folder names with the ALBUM_PATTERN regex instead.
        candidates = [d for d, folder_name in entries
                      if folder_name.startswith(f'{name} [huangguo-')
                      and ALBUM_PATTERN.match(folder_name)]
        for show_dir in candidates:
            if not show_dir.is_dir():
                continue
            has_video = _contains_mp4(show_dir)
            if has_video:
                result['skipped'] += 1
                continue
            # Rescue a cover that only lives in the show folder.
            poster = show_dir / 'poster.jpg'
            if poster.is_file() and not movie_poster.is_file():
                if dry_run:
                    result['rescued_posters'] += 1
                else:
                    try:
                        poster.replace(movie_poster)
                        result['rescued_posters'] += 1
                    except OSError as exc:
                        LOG.warning('cannot move poster for %s: %s', title, exc)
            if dry_run:
                result['removed'] += 1
                LOG.info('[dry-run] would remove leftover %s', show_dir)
                continue
            try:
                shutil.rmtree(show_dir)
                result['removed'] += 1
                LOG.info('removed leftover show folder %s', show_dir)
            except OSError as exc:
                LOG.warning('cannot remove %s: %s', show_dir, exc)
    if result['duplicates']:
        for item in result['duplicates']:
            LOG.warning('duplicate movie folders for %s: keep %s, also %s',
                        item['title'], item['keep'], item['others'])
    return result


def preview_library(root: Path) -> dict:
    """Cheap count of albums that still have loose episodes.

    Only stats the filesystem, so the WebUI can show "N 部待合并" on the button
    without kicking off a merge.
    """
    if not root.is_dir():
        return {'albums': 0, 'episodes': 0, 'pending': 0, 'merged': 0}
    album_dirs = sorted(p.parent for p in root.rglob('tvshow.nfo'))
    for path in root.rglob('*'):
        if path.is_dir() and ALBUM_PATTERN.match(path.name) and path not in album_dirs:
            album_dirs.append(path)

    total_episodes = 0
    pending = 0
    already = 0
    for album_dir in album_dirs:
        episodes = _collect_episodes(album_dir)
        if not episodes:
            continue
        title, _ = _read_title(album_dir)
        plan = _plan_merge(album_dir, title, episodes)
        if plan['mode'] == 'leftovers':
            already += 1
            continue
        if plan['mode'] == 'waiting':
            continue
        pending += 1
        total_episodes += len(plan['sources'])
    return {'albums': len(album_dirs), 'episodes': total_episodes,
            'pending': pending, 'merged': already}


def _write_sidecars(album_dir: Path, target: Path, title: str, album_id: int,
                    episode_count: int, info: dict) -> None:
    """Reuse whatever metadata the old episode layout already had."""
    plot = ''
    year = None
    genres: list[str] = []
    tvshow = album_dir / 'tvshow.nfo'
    if tvshow.is_file():
        try:
            text = tvshow.read_text(encoding='utf-8', errors='replace')
            import xml.etree.ElementTree as ET
            root = ET.fromstring(text)
            plot = (root.findtext('plot') or '').strip()
            year_text = (root.findtext('year') or '').strip()
            year = int(year_text) if year_text.isdigit() else None
            genres = [(g.text or '').strip() for g in root.findall('genre') if g.text]
        except Exception as exc:
            LOG.debug('cannot read %s: %s', tvshow, exc)

    class _Meta:
        pass

    meta = _Meta()
    meta.title = title
    meta.plot = plot
    meta.year = year
    # Empty strings would be written as <genre /> / <plot />, which Emby shows
    # as blank entries; leave them out entirely instead.
    meta.category = genres[0] if genres else None
    meta.tags = genres[1:]
    meta.id = album_id
    write_movie_nfo(target.with_suffix('.nfo'), meta, episode_count,
                    info.get('duration', 0))

    poster = album_dir / 'poster.jpg'
    movie_poster = target.parent / f'{target.stem}-poster.jpg'
    if poster.is_file() and not movie_poster.is_file():
        try:
            poster.replace(movie_poster)
        except OSError as exc:
            LOG.warning('cannot move poster: %s', exc)


def _prune(album_dir: Path) -> None:
    try:
        season = album_dir / 'Season 01'
        if season.is_dir() and not any(season.iterdir()):
            season.rmdir()
        for name in ('tvshow.nfo', 'poster.jpg'):
            (album_dir / name).unlink(missing_ok=True)
        if album_dir.is_dir() and not any(album_dir.iterdir()):
            album_dir.rmdir()
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        description='把已经下载好的分集合并成单文件电影（不联网）')
    parser.add_argument('root', help='媒体根目录，例如 /media/黄果')
    parser.add_argument('--keep-episodes', action='store_true',
                        help='保留分集，只生成合并文件')
    parser.add_argument('--dry-run', action='store_true', help='只列出会做什么')
    parser.add_argument('--force', action='store_true', help='已有合并文件也重新合并')
    parser.add_argument('--json', action='store_true', help='输出 JSON')
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        result = merge_library(Path(args.root),
                               delete_episodes=not args.keep_episodes,
                               dry_run=args.dry_run, force=args.force)
    except FileNotFoundError as exc:
        print(f'错误：{exc}')
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"扫描专辑 {result['albums']} 个，"
              f"合并 {result['merged']} 个，跳过 {result['skipped']} 个，"
              f"失败 {result['failed']} 个")
    return 0 if result['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())

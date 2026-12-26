from __future__ import annotations

from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time


LOG = logging.getLogger(__name__)

_HEADERS_UA = 'Mozilla/5.0'
_SEGMENT_ATTEMPTS = 3


def probe_media(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(path)
    result = subprocess.run([
        'ffprobe', '-v', 'error', '-show_entries',
        'format=duration,size:stream=codec_type', '-of', 'json', str(path)
    ], check=True, capture_output=True, text=True)
    payload = json.loads(result.stdout)
    streams = payload.get('streams') or []
    return {
        'duration': float((payload.get('format') or {}).get('duration') or 0),
        'size': int((payload.get('format') or {}).get('size') or path.stat().st_size),
        'video': sum(1 for x in streams if x.get('codec_type') == 'video'),
        'audio': sum(1 for x in streams if x.get('codec_type') == 'audio'),
    }


def validate_media(info: dict, minimum_duration: float = 3.0) -> bool:
    return bool(info.get('duration', 0) >= minimum_duration and info.get('video', 0) >= 1)


def _fetch(url: str, referer: str, timeout: float,
           extra: dict | None = None) -> bytes:
    headers = {'User-Agent': _HEADERS_UA, 'Referer': referer}
    # The CDN rejects the playlist and every segment unless the auth header
    # handed out by the playback handshake is repeated on each request.
    headers.update(extra or {})
    req = Request(url, headers=headers)
    with urlopen(req, timeout=timeout) as response:
        return response.read()


def _attrs(line: str) -> dict:
    attrs = {}
    for match in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)', line):
        attrs[match.group(1)] = match.group(3) if match.group(3) is not None else match.group(2)
    return attrs


def _parse_m3u8(text: str, playlist_url: str) -> dict:
    """Parse a media playlist; keys may change mid-stream so each segment
    remembers the key that was active when it was listed."""
    key_uri = None
    iv = None
    sequence = 0
    segments: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith('#EXT-X-MEDIA-SEQUENCE:'):
            sequence = int(line.split(':', 1)[1])
        elif line.startswith('#EXT-X-KEY:'):
            attrs = _attrs(line)
            method = attrs.get('METHOD', 'NONE')
            if method == 'NONE':
                key_uri, iv = None, None
            elif method == 'AES-128':
                uri = attrs.get('URI', '')
                if not uri:
                    raise RuntimeError('AES-128 key without URI')
                key_uri = urljoin(playlist_url, uri)
                raw_iv = attrs.get('IV')
                iv = bytes.fromhex(raw_iv[2:]) if raw_iv else None
            else:
                raise RuntimeError(f'unsupported key method: {method}')
        elif not line.startswith('#'):
            segments.append({
                'url': urljoin(playlist_url, line),
                'key_uri': key_uri,
                'iv': iv if iv is not None else sequence.to_bytes(16, 'big'),
            })
            sequence += 1
    return {'segments': segments}


def _resolve_media_playlist(url: str, referer: str, timeout: float,
                            *, headers: dict | None = None) -> tuple[str, str]:
    """Follow master playlists (multiple variants) down to a media playlist."""
    playlist_url = url
    for _ in range(3):
        text = _fetch(playlist_url, referer, timeout, headers).decode('utf-8', errors='replace')
        if '#EXT-X-STREAM-INF' not in text:
            return playlist_url, text
        lines = text.splitlines()
        variant, best_bw = None, -1
        for index, line in enumerate(lines):
            if line.startswith('#EXT-X-STREAM-INF'):
                bandwidth = int(_attrs(line).get('BANDWIDTH', '0') or 0)
                if bandwidth >= best_bw and index + 1 < len(lines):
                    variant, best_bw = lines[index + 1].strip(), bandwidth
        if not variant:
            raise RuntimeError('master playlist has no variant')
        playlist_url = urljoin(playlist_url, variant)
    raise RuntimeError('too many playlist levels')


def _decrypt_segment(data: bytes, key: bytes, iv: bytes) -> bytes:
    if len(data) % 16:
        raise RuntimeError(f'segment size {len(data)} not AES block aligned')
    # Decrypt via openssl (like cover.py) and strip PKCS#7 padding manually:
    # the last byte tells how many padding bytes to drop.
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / 'seg.bin'
        dst = Path(td) / 'seg.ts'
        src.write_bytes(data)
        proc = subprocess.run([
            'openssl', 'enc', '-d', '-aes-128-cbc', '-nopad',
            '-K', key.hex(), '-iv', iv.hex(),
            '-in', str(src), '-out', str(dst),
        ], capture_output=True)
        if proc.returncode:
            raise RuntimeError('segment AES decryption failed')
        plain = dst.read_bytes()
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    return plain


def download_hls(url: str, destination: Path, referer: str, minimum_duration: float = 3.0, timeout: float | None = 1800.0, *, headers: dict | None = None) -> dict:
    # Fetch every HLS segment as its own short-lived request with retries
    # instead of one long ffmpeg stream: the CDN resets long connections
    # mid-transfer, but a few megabytes per request survive that fine.
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + '.part')
    partial.unlink(missing_ok=True)
    deadline = None if timeout is None else time.monotonic() + timeout
    fetch_timeout = 30.0
    try:
        playlist_url, playlist_text = _resolve_media_playlist(
            url, referer, fetch_timeout, headers=headers)
        parsed = _parse_m3u8(playlist_text, playlist_url)
        segments = parsed['segments']
        if not segments:
            raise RuntimeError('playlist has no segments')
        LOG.info('HLS playlist parsed: %d segments', len(segments))
        playlist_referer = f'{urlsplit(playlist_url).scheme}://{urlsplit(playlist_url).netloc}/'
        keys: dict[str, bytes] = {}
        workdir = Path(tempfile.mkdtemp(prefix='hls-'))
        try:
            listing = workdir / 'concat.txt'
            with listing.open('w') as fh:
                for index, segment in enumerate(segments):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError(f'HLS download exceeded {timeout}s')
                    key_uri = segment['key_uri']
                    if key_uri and key_uri not in keys:
                        keys[key_uri] = _fetch(key_uri, playlist_referer,
                                               fetch_timeout, headers)
                    data = None
                    last_error: Exception | None = None
                    for attempt in range(1, _SEGMENT_ATTEMPTS + 1):
                        remaining = None if deadline is None else deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            raise TimeoutError(f'HLS download exceeded {timeout}s')
                        try:
                            data = _fetch(segment['url'], playlist_referer,
                                          fetch_timeout if remaining is None else min(fetch_timeout, remaining),
                                          headers)
                            if key_uri:
                                data = _decrypt_segment(data, keys[key_uri], segment['iv'])
                            break
                        except Exception as exc:
                            last_error = exc
                            if attempt < _SEGMENT_ATTEMPTS:
                                LOG.warning('segment %d/%d attempt %d failed: %s', index + 1, len(segments), attempt, exc)
                                time.sleep(2 * attempt)
                    else:
                        raise RuntimeError(f'segment {index + 1}/{len(segments)} failed after {_SEGMENT_ATTEMPTS} attempts: {last_error}')
                    seg_path = workdir / f'{index:05d}.ts'
                    seg_path.write_bytes(data)
                    fh.write(f"file '{seg_path}'\n")
                    if (index + 1) % 10 == 0 or (index + 1) == len(segments):
                        LOG.info('downloaded segments %d/%d', index + 1, len(segments))
            LOG.info('merging %d segments with ffmpeg...', len(segments))
            base_cmd = [
                'ffmpeg', '-hide_banner', '-loglevel', 'warning', '-y',
                '-analyzeduration', '100M', '-probesize', '100M',
                '-fflags', '+igndts+genpts',
                '-f', 'concat', '-safe', '0', '-i', str(listing),
                '-avoid_negative_ts', 'make_zero',
                '-map', '0',
            ]
            cmd = base_cmd + ['-c', 'copy', '-movflags', '+faststart', '-f', 'mp4', str(partial)]
            try:
                result = subprocess.run(cmd, check=True, capture_output=True, text=True,
                                        timeout=None if deadline is None else max(1.0, deadline - time.monotonic()))
                stderr = result.stderr or ''
                if 'failed too many times, skipping' in stderr.lower():
                    raise RuntimeError('concat reported skipped segments')
            except subprocess.CalledProcessError as exc:
                LOG.warning('ffmpeg copy mode failed, retrying with audio transcode: %s', (exc.stderr or '').strip()[-200:])
                cmd_fallback = base_cmd + ['-c:v', 'copy', '-c:a', 'aac', '-movflags', '+faststart', '-f', 'mp4', str(partial)]
                try:
                    result = subprocess.run(cmd_fallback, check=True, capture_output=True, text=True,
                                            timeout=None if deadline is None else max(1.0, deadline - time.monotonic()))
                except subprocess.CalledProcessError as exc2:
                    stderr = (exc2.stderr or '').strip()
                    raise RuntimeError(f'ffmpeg exited with {exc2.returncode}: {stderr[-800:]}') from exc2
        finally:
            for child in workdir.iterdir():
                child.unlink(missing_ok=True)
            workdir.rmdir()
        info = probe_media(partial)
        if not validate_media(info, minimum_duration):
            raise RuntimeError(f'invalid media: {info}')
        os.replace(partial, destination)
        return info
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def _stream_signature(path: Path) -> dict:
    """The parameters the concat demuxer cannot convert when stream-copying."""
    try:
        result = subprocess.run([
            'ffprobe', '-v', 'error', '-show_entries',
            'stream=codec_type,codec_name,width,height,pix_fmt,sample_rate,channels',
            '-of', 'json', str(path)
        ], check=True, capture_output=True, text=True)
        payload = json.loads(result.stdout)
    except Exception as exc:
        LOG.debug('cannot probe %s: %s', path, exc)
        return {'audio': None, 'video': None}
    audio = video = None
    for stream in payload.get('streams') or []:
        kind = stream.get('codec_type')
        if kind == 'audio' and audio is None:
            audio = (stream.get('codec_name'),
                     str(stream.get('sample_rate') or ''),
                     str(stream.get('channels') or ''))
        elif kind == 'video' and video is None:
            video = (stream.get('codec_name'),
                     str(stream.get('width') or ''),
                     str(stream.get('height') or ''))
    return {'audio': audio, 'video': video}


def _duration_of(path: Path) -> float:
    try:
        result = subprocess.run([
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=nw=1:nk=1', str(path)
        ], check=True, capture_output=True, text=True)
        return float(result.stdout.strip() or 0)
    except Exception:
        return 0.0


def _concat_listing(paths: list[Path], listing: Path) -> Path:
    with listing.open('w', encoding='utf-8') as fh:
        for path in paths:
            # The concat demuxer treats ' as a quote delimiter.
            escaped = str(path.resolve()).replace("'", "'\\''")
            fh.write(f"file '{escaped}'\n")
    return listing


def merge_videos(sources: list[Path], destination: Path,
                 timeout: float | None = None) -> dict:
    """Concatenate several videos into one file, keeping A/V in sync.

    Stream copy is only safe when every source truly shares the same audio and
    video parameters. A show whose episodes were uploaded at different times can
    mix 48kHz and 44.1kHz audio; the concat demuxer then mis-times the audio,
    each such episode shrinks by about 8% and the picture drifts further out of
    sync, while ffmpeg still exits 0 and only prints "Non-monotonous DTS". The
    old failure-driven fallback therefore never ran and the broken file was kept.

    Mismatched sources are normalised one at a time first (video copied, audio
    re-encoded to the first episode's rate/layout), and only then concatenated.
    Normalising per file is what keeps the timeline correct: passing mixed audio
    straight to the concat demuxer corrupts it even with -c:a on the output.

    Every plan that uses stream copy is verified afterwards against the summed
    input duration, because timestamp corruption does not raise an error.
    """
    if not sources:
        raise ValueError('merge needs at least one source')
    for src in sources:
        if not src.is_file():
            raise FileNotFoundError(src)

    destination.parent.mkdir(parents=True, exist_ok=True)
    workdir = destination.parent / f'.merge-{os.getpid()}'
    try:
        workdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        workdir = Path(tempfile.mkdtemp(prefix='merge-'))
    partial = workdir / 'partial.mp4'

    signatures = [_stream_signature(src) for src in sources]
    audio_sig = next((x['audio'] for x in signatures if x['audio']), None)
    video_sig = next((x['video'] for x in signatures if x['video']), None)
    audio_ok = all(x['audio'] in (None, audio_sig) for x in signatures)
    video_ok = all(x['video'] in (None, video_sig) for x in signatures)
    if not audio_ok:
        LOG.warning('merge: 音频参数不一致（首集 %s），先逐集归一化再拼接，'
                    '否则音画会逐渐错位', audio_sig)
    if not video_ok:
        LOG.warning('merge: 视频参数不一致（首集 %s），需要重编码视频', video_sig)

    def audio_args() -> list[str]:
        args = ['-c:a', 'aac', '-b:a', '192k']
        if audio_sig:
            rate, channels = audio_sig[1], audio_sig[2]
            if rate.isdigit():
                args += ['-ar', rate]
            if channels.isdigit():
                args += ['-ac', channels]
        return args

    def video_args() -> list[str]:
        args = ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
                '-pix_fmt', 'yuv420p']
        if video_sig and video_sig[1].isdigit() and video_sig[2].isdigit():
            args += ['-vf', f'scale={video_sig[1]}:{video_sig[2]},setsar=1']
        return args

    expected = sum(_duration_of(src) for src in sources)
    tolerance = max(2.0, expected * 0.01)
    tail = ['-movflags', '+faststart', '-f', 'mp4', str(partial)]

    def normalize_sources() -> list[Path]:
        """Re-time each episode on its own so the concat list stays uniform."""
        out: list[Path] = []
        total = len(sources)
        for index, src in enumerate(sources, 1):
            # Re-encoding video takes about a minute per episode, so report
            # progress: otherwise the merge looks hung for half an hour.
            if index == 1 or index % 5 == 0 or index == total:
                LOG.info('归一化 %d/%d 集（统一音频%s）', index, total,
                         '与分辨率' if not video_ok else '')
            norm = workdir / f'norm-{index:03d}.mp4'
            cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'warning', '-y',
                   '-i', str(src), '-map', '0:v:0', '-map', '0:a:0?']
            cmd += ['-c:v', 'copy'] if video_ok else video_args()
            cmd += audio_args()
            cmd += ['-fflags', '+genpts', '-avoid_negative_ts', 'make_zero',
                    '-movflags', '+faststart', '-f', 'mp4', str(norm)]
            subprocess.run(cmd, check=True, capture_output=True, text=True,
                           timeout=timeout)
            out.append(norm)
        return out

    def run_plan(label: str, inputs: list[Path]) -> bool:
        listing = _concat_listing(inputs, workdir / f'list-{label}.txt')
        partial.unlink(missing_ok=True)
        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'warning', '-y',
               '-analyzeduration', '100M', '-probesize', '100M',
               '-f', 'concat', '-safe', '0', '-i', str(listing),
               '-map', '0', '-c', 'copy'] + tail
        try:
            result = subprocess.run(cmd, check=True, capture_output=True,
                                    text=True, timeout=timeout)
        except subprocess.CalledProcessError as exc:
            LOG.warning('merge plan %s failed: %s', label,
                        (exc.stderr or '').strip()[-300:])
            return False
        return _validate(result.stderr or '')

    def run_encode_fallback(label: str) -> bool:
        listing = workdir / 'list-fallback.txt'
        with listing.open('w', encoding='utf-8') as fh:
            for src in sources:
                escaped = str(src.resolve()).replace("'", "'\\''")
                fh.write(f"file '{escaped}'\n")
        partial.unlink(missing_ok=True)
        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'warning', '-y',
               '-analyzeduration', '100M', '-probesize', '100M',
               '-f', 'concat', '-safe', '0', '-i', str(listing), '-map', '0',
               *video_args(), *audio_args()] + tail
        try:
            result = subprocess.run(cmd, check=True, capture_output=True,
                                    text=True, timeout=timeout)
        except subprocess.CalledProcessError as exc:
            LOG.warning('merge plan %s failed: %s', label,
                        (exc.stderr or '').strip()[-300:])
            return False
        return _validate(result.stderr or '', check_copy=False)

    def _validate(stderr: str, *, check_copy: bool = True) -> bool:
        if not partial.is_file():
            LOG.warning('merge produced no output file')
            return False
        if check_copy and 'non-monotonous dts' in stderr.lower():
            # AAC priming makes this warning show up even for perfectly
            # synced, identical episodes, so it is only worth a note: the
            # definitive parameter check above decides whether copy is safe.
            LOG.debug('merge: non-monotonic DTS while concatenating (harmless '
                      'when audio parameters match)')
        actual = _duration_of(partial)
        if expected > 0 and abs(actual - expected) > tolerance:
            LOG.warning('合并结果时长 %.1fs 与预期 %.1fs 不符，判定失败重试',
                        actual, expected)
            return False
        return True

    try:
        done = False
        if audio_ok and video_ok:
            done = run_plan('copy', sources)
            if not done:
                LOG.info('merge: 直接拼接失败，改为逐集归一化后拼接')
        if not done:
            try:
                normalized = normalize_sources()
            except subprocess.CalledProcessError as exc:
                LOG.warning('normalize failed: %s',
                            (exc.stderr or '').strip()[-300:])
            else:
                done = run_plan('normalized', normalized)
        if not done:
            done = run_encode_fallback('reencode')
        if not done:
            raise RuntimeError('merge failed: every plan produced an unusable file')

        info = probe_media(partial)
        if not info.get('video'):
            raise RuntimeError(f'merged file has no video stream: {info}')
        try:
            os.replace(partial, destination)
        except OSError as exc:
            if getattr(exc, 'errno', None) == 18:  # EXDEV: cross-device
                shutil.move(str(partial), str(destination))
            else:
                raise
        return info
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

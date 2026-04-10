import asyncio
import logging
import os
import subprocess
import time
import uuid
from pathlib import Path

import aiofiles
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

import yt_dlp

logger = logging.getLogger(__name__)

# ffmpeg yolunu PATH'e ekle
_FFMPEG_DIR = Path(os.environ.get('LOCALAPPDATA', '')) / 'Microsoft/WinGet/Packages'
_ffmpeg_candidates = list(_FFMPEG_DIR.glob('Gyan.FFmpeg_*/ffmpeg-*/bin')) if _FFMPEG_DIR.exists() else []
if _ffmpeg_candidates:
    os.environ['PATH'] = str(_ffmpeg_candidates[0]) + os.pathsep + os.environ.get('PATH', '')

app = FastAPI(title='YouTube Downloader')

DOWNLOADS_DIR = Path(__file__).parent / 'downloads'
DOWNLOADS_DIR.mkdir(exist_ok=True)

download_status: dict[str, dict] = {}
_tasks: set = set()

_AUDIO_FORMATS = {
    '__mp3_320__': ('mp3', '320'),
    '__mp3_128__': ('mp3', '128'),
    '__m4a__':     ('m4a', '0'),
}

_MEDIA_TYPES = {
    '.mp4': 'video/mp4', '.webm': 'video/webm', '.mkv': 'video/x-matroska',
    '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.opus': 'audio/ogg',
}


class VideoInfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    format_id: str
    title: str = ''


class ClipRequest(BaseModel):
    filename: str
    start_time: str
    end_time: str


def _parse_time(t: str) -> float:
    t = t.strip()
    if not t:
        return 0.0
    parts = t.split(':')
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except ValueError:
        return 0.0


def _cleanup_old_statuses():
    cutoff = time.time() - 86400  # 24 saat
    stale = [tid for tid, s in download_status.items() if s.get('_ts', 0) < cutoff]
    for tid in stale:
        del download_status[tid]


@app.get('/favicon.ico')
async def favicon():
    return Response(content=b'', media_type='image/x-icon', status_code=204)


@app.get('/', response_class=HTMLResponse)
async def root():
    html_path = Path(__file__).parent / 'static' / 'index.html'
    async with aiofiles.open(html_path, encoding='utf-8') as f:
        content = await f.read()
    return HTMLResponse(content=content, headers={
        'Cache-Control': 'no-store, no-cache, must-revalidate',
        'Pragma': 'no-cache',
    })


@app.post('/api/info')
async def get_video_info(req: VideoInfoRequest):
    try:
        opts = {'quiet': True, 'no_warnings': True, 'skip_download': True}
        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(None, _extract_info, opts, req.url)

        best_by_height: dict[int, dict] = {}
        for fmt in info.get('formats', []):
            if not fmt.get('url') and not fmt.get('manifest_url'):
                continue
            if fmt.get('vcodec', 'none') == 'none':
                continue
            height = fmt.get('height')
            if not height:
                continue
            ext = fmt.get('ext', '')
            filesize = fmt.get('filesize') or fmt.get('filesize_approx')
            fps = fmt.get('fps') or 0
            fmt_id = fmt.get('format_id', '')

            prev = best_by_height.get(height)
            if prev is None:
                best_by_height[height] = {'id': fmt_id, 'ext': ext, 'filesize': filesize, 'fps': fps}
            else:
                prefer_mp4 = ext == 'mp4' and prev['ext'] != 'mp4'
                same_ext_bigger = ext == prev['ext'] and (filesize or 0) > (prev['filesize'] or 0)
                if prefer_mp4 or same_ext_bigger:
                    best_by_height[height] = {'id': fmt_id, 'ext': ext, 'filesize': filesize, 'fps': fps}

        formats = []
        for height in sorted(best_by_height.keys(), reverse=True):
            f = best_by_height[height]
            size_str = f'~{f["filesize"] / 1024 / 1024:.0f}MB' if f['filesize'] else ''
            fps_str = f'{int(f["fps"])}fps' if f['fps'] and int(f['fps']) > 30 else ''
            parts = [f'{height}p', fps_str, f['ext'].upper(), size_str]
            label = ' | '.join(p for p in parts if p)
            formats.append({
                'format_id': f'{f["id"]}+bestaudio[ext=m4a]/bestaudio',
                'label': f'🎬 {label}',
            })

        formats = [
            {'format_id': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best',
             'label': '⭐ En Yüksek Kalite (Otomatik)'},
            *formats,
            {'format_id': '__mp3_320__', 'label': '🎵 MP3 — 320kbps'},
            {'format_id': '__mp3_128__', 'label': '🎵 MP3 — 128kbps'},
            {'format_id': '__m4a__',     'label': '🎵 M4A (AAC) — En iyi kalite'},
        ]

        return {
            'title': info.get('title', ''),
            'duration': info.get('duration'),
            'uploader': info.get('uploader', ''),
            'thumbnail': info.get('thumbnail', ''),
            'formats': formats,
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


def _extract_info(opts: dict, url: str) -> dict:
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


# ─── İndirme (her zaman tam video) ───────────────────────────────

@app.post('/api/download')
async def start_download(req: DownloadRequest):
    _cleanup_old_statuses()
    task_id = str(uuid.uuid4())
    download_status[task_id] = {
        'status': 'waiting', 'progress': 0,
        'speed': '', 'eta': '', 'filename': '', 'error': '',
        '_ts': time.time(),
    }
    task = asyncio.create_task(_run_download(task_id, req))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {'task_id': task_id}


async def _run_download(task_id: str, req: DownloadRequest):
    try:
        download_status[task_id]['status'] = 'starting'
        safe_title = ''.join(c for c in req.title if c.isalnum() or c in ' ._-')[:60].strip()
        output_tpl = str(DOWNLOADS_DIR / f'{safe_title or "video"}_%(id)s.%(ext)s')

        captured: dict = {}

        def hook(d):
            st = d.get('status')
            if st == 'downloading':
                total = d.get('total_bytes') or d.get('total_bytes_estimate') or 1
                pct = int(d.get('downloaded_bytes', 0) / total * 100)
                download_status[task_id].update({
                    'status': 'downloading', 'progress': pct,
                    'speed': d.get('_speed_str', '').strip(),
                    'eta': d.get('_eta_str', '').strip(),
                })
            elif st == 'finished':
                captured['filename'] = d.get('filename', '')
                download_status[task_id].update({'status': 'processing', 'progress': 100})
            elif st == 'error':
                download_status[task_id].update({'status': 'error', 'error': str(d.get('error', ''))})

        def pp_hook(d):
            pp_status = d.get('status')
            if pp_status == 'started':
                download_status[task_id].update({'status': 'processing', 'progress': 100})
            elif pp_status == 'finished':
                info = d.get('info_dict', {})
                fp = info.get('filepath') or info.get('filename')
                if fp:
                    captured['pp_filepath'] = fp

        common = {
            'outtmpl': output_tpl,
            'progress_hooks': [hook],
            'postprocessor_hooks': [pp_hook],
            'quiet': True,
            'no_warnings': True,
        }

        if req.format_id in _AUDIO_FORMATS:
            codec, quality = _AUDIO_FORMATS[req.format_id]
            ydl_opts = {
                'format': 'bestaudio/best',
                'postprocessors': [{'key': 'FFmpegExtractAudio',
                                    'preferredcodec': codec, 'preferredquality': quality}],
                **common,
            }
        else:
            ydl_opts = {
                'format': req.format_id,
                'merge_output_format': 'mp4',
                'postprocessors': [],
                **common,
            }

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _do_download, ydl_opts, req.url)

        # Dosya ismini bul
        filename = _find_output_file(captured, safe_title)

        if filename:
            download_status[task_id].update({'status': 'done', 'progress': 100, 'filename': filename})
        else:
            logger.error('Download completed but no file found! captured=%s', captured)
            download_status[task_id].update({
                'status': 'error',
                'error': 'İndirme tamamlandı ancak dosya bulunamadı. Lütfen tekrar deneyin.',
            })
    except Exception as e:
        logger.exception('Download failed for task %s', task_id)
        download_status[task_id].update({'status': 'error', 'error': str(e)})


def _do_download(opts: dict, url: str):
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])


def _find_output_file(captured: dict, safe_title: str) -> str:
    """İndirme sonrası çıktı dosyasını bul."""
    filename = ''

    if captured.get('pp_filepath'):
        p = Path(captured['pp_filepath'])
        if p.exists():
            return p.name

    if captured.get('filename'):
        p = Path(captured['filename'])
        if p.exists():
            return p.name
        # .part olarak kalmış olabilir
        part_p = Path(str(p) + '.part')
        if part_p.exists():
            try:
                part_p.rename(p)
                return p.name
            except OSError:
                pass

    # Glob ile bul
    prefix = safe_title or 'video'
    matches = sorted(
        [f for f in DOWNLOADS_DIR.glob(f'{prefix}_*')
         if f.suffix.lower() in _MEDIA_TYPES and not f.name.endswith('.part')],
        key=lambda fp: fp.stat().st_mtime, reverse=True,
    )
    if matches:
        return matches[0].name

    return ''


# ─── Kırpma (indirilen dosyadan) ─────────────────────────────────

@app.post('/api/clip')
async def clip_file(req: ClipRequest):
    """İndirilmiş dosyadan aralık kırp (ffmpeg stream copy — anlık)."""
    safe_name = Path(req.filename).name
    source = DOWNLOADS_DIR / safe_name
    if not source.exists():
        raise HTTPException(status_code=404, detail='Kaynak dosya bulunamadı')

    start_s = _parse_time(req.start_time)
    end_s = _parse_time(req.end_time)

    if end_s <= start_s:
        raise HTTPException(status_code=400, detail='Bitiş zamanı başlangıçtan büyük olmalı')

    duration = end_s - start_s
    stem = source.stem
    clip_name = f'{stem}_clip_{int(start_s)}-{int(end_s)}{source.suffix}'
    clip_path = DOWNLOADS_DIR / clip_name

    cmd = [
        'ffmpeg', '-y',
        '-ss', str(start_s),
        '-t', str(duration),
        '-i', str(source),
        '-c', 'copy',
        '-avoid_negative_ts', 'make_zero',
        '-movflags', '+faststart',
        str(clip_path),
    ]

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None, lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    )

    if result.returncode != 0:
        raise HTTPException(status_code=500, detail=f'Kırpma hatası: {result.stderr[-200:]}')

    return {'filename': clip_name}


# ─── Durum ve dosya servisi ───────────────────────────────────────

@app.get('/api/status/{task_id}')
async def get_status(task_id: str):
    if task_id not in download_status:
        raise HTTPException(status_code=404, detail='Task bulunamadı')
    return download_status[task_id]


@app.get('/api/file/{filename}')
async def serve_file(filename: str):
    safe_name = Path(filename).name
    file_path = DOWNLOADS_DIR / safe_name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail='Dosya bulunamadı')
    media_type = _MEDIA_TYPES.get(file_path.suffix.lower(), 'application/octet-stream')
    return FileResponse(path=file_path, filename=safe_name, media_type=media_type)


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=8000)

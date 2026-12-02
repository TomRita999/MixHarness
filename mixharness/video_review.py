"""本地视频的视觉证据：只在内存中保留采样画面，不生成临时媒体文件。"""
import base64
import math
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from threading import Lock

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .attachments import MAX_IMAGE, VIDEO_TYPES, video_mime

IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}
CONTACT_SHEET_WIDTH, CONTACT_SHEET_COLS, CONTACT_SHEET_ROWS = 1600, 4, 3
DETAIL_FRAME_WIDTH, MAX_DETAIL_FRAMES = 1280, 6
THUMB_MAX_WIDTH, THUMB_MAX_HEIGHT = 144, 96
_CACHE_LOCK = Lock()
_SHEET_CACHE = {}


def is_image_path(path):
    return Path(path).suffix.lower() in IMAGE_SUFFIXES


def is_video_path(path):
    return Path(path).suffix.lower() in VIDEO_TYPES


def file_stamp(path):
    s = Path(path).stat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def cached_contact_sheet(cache_key):
    with _CACHE_LOCK:
        return _SHEET_CACHE.get(cache_key)


def format_timestamp(seconds):
    n = round(max(0, seconds) * 100) if math.isfinite(seconds) else 0
    minutes, cs = divmod(n, 6000)
    hours, minutes = divmod(minutes, 60)
    return (f'{hours}:' if hours else '') + f'{minutes:02}:{cs // 100:02}.{cs % 100:02}'


def _draw_timestamp_badge(img, text):
    draw = ImageDraw.Draw(img, 'RGBA')
    try:
        font = ImageFont.load_default(size=16)
    except TypeError:
        font = ImageFont.load_default()
    left, top, right, bottom = draw.textbbox((8, 7), text, font=font)
    draw.rounded_rectangle((left-3, top-2, right+3, bottom+2), radius=3, fill=(0, 0, 0, 195))
    draw.text((8, 7), text, font=font, fill='white')
    return img


def _encode_jpeg(img, quality=85, max_bytes=MAX_IMAGE):
    while True:
        out = BytesIO()
        img.save(out, format='JPEG', quality=quality)
        if out.tell() <= max_bytes:
            return out.getvalue()
        if quality <= 40:
            raise ValueError('采样图像超出大小限制')
        quality = max(40, quality - 10)


@contextmanager
def _open_av(source, *, name=''):
    import av

    def reject_external(*_):
        raise ValueError('视频必须包含本地媒体数据')

    memory = isinstance(source, (bytes, bytearray))
    with (BytesIO(source) if memory else Path(source).open('rb')) as stream:
        mime = video_mime(name or ('' if memory else source))
        if not mime:
            fmt = 'matroska' if stream.read(4) == b'\x1aE\xdf\xa3' else 'mov'
            stream.seek(0)
        else:
            fmt = 'matroska' if mime == 'video/webm' else 'mov'
        with av.open(stream, mode='r', format=fmt, io_open=reject_external,
                     options={'enable_drefs': '0', 'use_absolute_path': '0'}) as media:
            track = next((s for s in media.streams.video if s.width and s.height and
                          not s.disposition & av.stream.Disposition.attached_pic), None)
            if track is None or track.width * track.height > 36_000_000:
                raise ValueError('没有可安全解码的视频画面')
            yield media, track


def _points(first, last, count):
    return [first + (last-first) * i / max(1, count-1) for i in range(count)]


def _decode(source, choose, width, name):
    from av import time_base

    # 先用轨道时间基换算为相对视频起点的秒数；仅选中的帧转成 RGB。
    with _open_av(source, name=name) as (media, track):
        origin = float((track.start_time or 0) * track.time_base)
        duration = float(track.duration * track.time_base) if track.duration else (media.duration or 0)/time_base
        fps = float(track.average_rate or track.guessed_rate or 0)
        def timed(frames):
            for frame in frames:
                if frame.pts is not None:
                    yield max(0., float(frame.pts * frame.time_base) - origin), frame
        if duration <= 0:
            # 缺少时长的容器流式测量最后一个 PTS，而不是把整段原帧留在内存。
            last = None
            for ts, _ in timed(media.decode(track)):
                last = ts
            if last is None:
                raise ValueError('缺少有效的视频时间戳')
            duration = last + (1/fps if fps else 0.)
            media.seek(int(origin / float(track.time_base)), stream=track)
        targets = choose(duration)
        def scaled(frame):
            # 竖屏同样限制长边，避免异常宽高比造成过量内存分配。
            factor = min(1., width/frame.width, width/frame.height)
            return frame.reformat(width=max(1, round(frame.width*factor)),
                                  height=max(1, round(frame.height*factor)), format='rgb24').to_image()
        chosen = {}
        def keep(ts, frame):
            if ts not in chosen:
                chosen[ts] = scaled(frame)
        if duration <= 4:
            i, previous = 0, None
            for ts, frame in timed(media.decode(track)):
                while i < len(targets) and ts >= targets[i]:
                    keep(*(previous if previous and targets[i]-previous[0] < ts-targets[i] else (ts, frame)))
                    i += 1
                if i == len(targets):
                    break
                previous = (ts, frame)
            if i < len(targets) and previous:
                keep(*previous)
        else:
            for target in targets:
                # 不 seek 到 EOF；朝前解码，用实际命中的 PTS 标注近似位置。
                pos = min(target, max(0., duration - (1/fps if fps else .05))) + origin
                media.seek(int(pos / float(track.time_base)), stream=track, backward=True)
                last = None
                for i, (ts, frame) in enumerate(timed(media.decode(track))):
                    if ts >= target or i >= 149:
                        if last is None or abs(ts-target) < abs(last[0]-target):
                            last = (ts, frame)
                        break
                    last = (ts, frame)
                if last:
                    keep(*last)
        if not chosen:
            raise ValueError('未取得带时间戳的视频帧')
        return dict(duration_sec=round(duration, 4), width=track.width, height=track.height,
                    fps=round(fps, 4), frame_count=track.frames or None), sorted(chosen.items())


def _thumb(img, width=THUMB_MAX_WIDTH, height=THUMB_MAX_HEIGHT):
    img = img.copy()
    img.thumbnail((width, height))
    return dict(mime='image/jpeg', b64=base64.b64encode(_encode_jpeg(img.convert('RGB'), 78)).decode('ascii'),
                width=img.width, height=img.height)


def make_thumbnail_data(source, *, kind='image', max_width=THUMB_MAX_WIDTH, max_height=THUMB_MAX_HEIGHT, name=''):
    try:
        if kind == 'video':
            meta, frames = _decode(source, lambda d: [d*.15], max_width*2, name)
            return dict(_thumb(frames[0][1], max_width, max_height), duration_sec=meta['duration_sec'])
        with Image.open(BytesIO(source) if isinstance(source, (bytes, bytearray)) else source,
                        formats=['PNG', 'JPEG', 'WEBP', 'GIF', 'BMP']) as image:
            if image.width * image.height > 36_000_000:
                return None
            image.thumbnail((max_width, max_height))
            return _thumb(ImageOps.exif_transpose(image), max_width, max_height)
    except (ValueError, OSError, Image.DecompressionBombError, OverflowError):
        return None


def build_media_previews(paths, *, max_items=6):
    previews = []
    for path in dict.fromkeys(map(Path, paths)):
        kind = 'video' if is_video_path(path) else 'image' if is_image_path(path) else None
        if not kind:
            continue
        try:
            stamp = file_stamp(path)
            thumb = make_thumbnail_data(path, kind=kind)
            if thumb and stamp == file_stamp(path):
                previews.append(dict(kind=kind, name=path.name, label=path.name, path=str(path), stamp=stamp,
                                     thumb_b64=thumb['b64'], **{k: v for k, v in thumb.items() if k == 'duration_sec'}))
        except OSError:
            continue
        if len(previews) >= max_items:
            break
    return previews


def _segments(intervals, minimum=0):
    merged = []
    for start, end in intervals:
        if merged and merged[-1][1] >= start:
            merged[-1][1] = end
        else:
            merged.append([start, end])
    return [[round(a, 3), round(b, 3)] for a, b in merged if b-a >= minimum]


def probe_and_contact_sheet(source, *, name='', cols=CONTACT_SHEET_COLS, rows=CONTACT_SHEET_ROWS,
                            sheet_width=CONTACT_SHEET_WIDTH, cache_key=None):
    path = Path(source).resolve() if isinstance(source, (Path, str)) else None
    if not (1 <= cols <= 4 and 1 <= rows <= 3 and 80 <= sheet_width <= CONTACT_SHEET_WIDTH):
        raise ValueError('总览图尺寸超出限制')
    stamp = file_stamp(path) if path else None
    key = cache_key or ((str(path), *stamp, cols, rows, sheet_width) if path else None)
    if key and (cached := cached_contact_sheet(key)):
        return cached
    name = name or (path.name if path else '视频')
    cell = sheet_width//cols
    meta, frames = _decode(source, lambda d: _points(0., max(0., d-.001), 24), cell, name)
    black, static, motion = [], [], []
    last_vec, last_ts = None, 0.
    for ts, image in frames:
        vec = image.convert('L').resize((32, 18)).tobytes()
        diff = sum(abs(a-b) for a,b in zip(vec, last_vec))/len(vec) if last_vec else 0.
        if sum(vec)/len(vec) < 12:
            black.append((last_ts if black and black[-1][1] == last_ts else ts, ts))
        if last_vec and diff < 2.5:
            static.append((last_ts, ts))
        motion.append(diff)
        last_ts, last_vec = ts, vec
    slots = rows * cols
    selected = list(range(len(frames)))
    if len(frames) > slots:
        selected = [0]
        for i in range(slots-2):
            start = 1 + i*(len(frames)-2)//(slots-2)
            end = 1 + (i+1)*(len(frames)-2)//(slots-2)
            selected.append(max(range(start,end), key=motion.__getitem__))
        if slots > 1:
            selected.append(len(frames)-1)
    cell_h = max(60, min(cell, round(cell * meta['height']/meta['width'])))
    sheet = Image.new('RGB', (sheet_width, math.ceil(len(selected)/cols)*cell_h), '#141414')
    for i, idx in enumerate(selected):
        ts, image = frames[idx]
        fit = ImageOps.contain(image, (cell-8, cell_h-8))
        tile = Image.new('RGB', (cell, cell_h), '#141414')
        tile.paste(fit, ((cell-fit.width)//2, (cell_h-fit.height)//2))
        sheet.paste(_draw_timestamp_badge(tile, format_timestamp(ts)), ((i%cols)*cell, (i//cols)*cell_h))
    result = dict(meta, name=name, path=str(path) if path else '', stamp=stamp,
                  sampled_timestamps=[round(frames[i][0], 4) for i in selected],
                  black_segments=_segments(black), static_segments=_segments(static, 1.),
                  note='稀疏采样，仅供定位疑似区间；不能证明连续动作、帧率或音频状况。',
                  contact_sheet=dict(name='视频关键帧总览 · '+name, mime='image/jpeg', data=_encode_jpeg(sheet)),
                  thumbnail=_thumb(sheet))
    if path and stamp != file_stamp(path):
        raise ValueError('视频在抽帧期间发生变化')
    if key:
        with _CACHE_LOCK:
            if key not in _SHEET_CACHE and len(_SHEET_CACHE) >= 24:
                del _SHEET_CACHE[next(iter(_SHEET_CACHE))]
            _SHEET_CACHE[key] = result
    return result


def extract_video_frames(source, start_sec, end_sec, *, count=MAX_DETAIL_FRAMES, max_width=DETAIL_FRAME_WIDTH, name=''):
    start, end = float(start_sec), float(end_sec)
    if not all(map(math.isfinite, (start, end))):
        raise ValueError('时间范围必须是有限秒数')
    count = max(1, min(int(count), MAX_DETAIL_FRAMES))
    def targets(duration):
        a = min(duration, max(start, 0.))
        b = max(a, min(duration, end if end > a else a + (2 if count > 1 else 0)))
        return _points(a, b, count)
    path = Path(source) if isinstance(source, (str, Path)) else None
    name = name or (path.name if path else '视频')
    meta, samples = _decode(source, targets, min(DETAIL_FRAME_WIDTH, max(1, max_width)), name)
    frames = []
    for ts, img in samples:
        label = f'{name} @ {format_timestamp(ts)}'
        image = _draw_timestamp_badge(img, format_timestamp(ts))
        frames.append(dict(timestamp_sec=round(ts, 4), label=label, name='视频帧 · '+label, mime='image/jpeg',
                           data=_encode_jpeg(image, 88), thumb_b64=_thumb(image)['b64']))
    return dict(name=name, path=str(path) if path else '', duration_sec=meta['duration_sec'],
                start_sec=frames[0]['timestamp_sec'], end_sec=frames[-1]['timestamp_sec'], frames=frames)

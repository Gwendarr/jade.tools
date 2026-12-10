# -*- coding: utf-8 -*-
"""Инструмент «Нарезка»: обрезка аудио и видео по таймингам.

Источник — загруженный файл (аудио или видео) или ссылка (YouTube и другие
сайты, которые поддерживает yt-dlp — тогда ролик сначала скачивается во
временную папку в выбранном разрешении). Дальше
строится огибающая волны и, для видео, полоса кадров (видеоряд); пользователь
выбирает фрагмент (поля таймингов + перетаскиваемые ручки, превью на плеере) и
сохраняет его. Для видео-источника на выходе — видео-фрагмент (mp4) или только
звук (mp3/m4a/wav/opus); для аудио — соответствующий аудиоформат.

На краях реза накладывается микро-fade (убирает щелчки). Из одного источника
можно нарезать несколько фрагментов — оригинал живёт до авто-очистки.
"""

import os
import array
import uuid
import shutil
import threading
import subprocess
import time
import urllib.request
from pathlib import Path

from flask import (Blueprint, render_template, request, jsonify, send_file,
                   abort)

import core

bp = Blueprint("trim", __name__, url_prefix="/trim")

TOOL = {
    "id": "trim",
    "name": "нарезать",
    "desc": "вырезать фрагмент из аудио или видео",
    "url": "/trim/",
    "icon": ('<svg viewBox="0 0 24 24"><circle cx="6" cy="6" r="3"/>'
             '<circle cx="6" cy="18" r="3"/>'
             '<path d="M20 4L8.12 15.88M14.47 14.48L20 20M8.12 8.12L12 12"/></svg>'),
}

# Форматы вывода. Видео-источник можно сохранить как видео (mp4) или как звук.
AUDIO_FORMATS = {
    "mp3":  {"ext": "mp3",  "label": "MP3"},
    "m4a":  {"ext": "m4a",  "label": "M4A / AAC"},
    "wav":  {"ext": "wav",  "label": "WAV (без потерь)"},
    "opus": {"ext": "opus", "label": "Opus"},
}
VIDEO_FORMATS = {
    "mp4":  {"ext": "mp4",  "label": "MP4 (видео)"},
}

_PEAK_BUCKETS = 1600
_PEAK_SR = 8000
# Полоса кадров: кадров много (для зума), фронт рисует их в натуральных
# пропорциях, выбирая ближайший по времени — поэтому кадры не сжимаются.
_FILMSTRIP_FRAMES = 120
_FILMSTRIP_HEIGHT = 90       # высота кадра полосы, px

# Общие с compress.py параметры расчёта размера и микро-fade на краях реза.
_SIZE_OVERHEAD = 0.97
_MIN_VIDEO_KBPS = 50
_FADE_SECONDS = 0.012


# --- Анализ источника --------------------------------------------------------

def _generate_peaks(path, audio_index=0, buckets=_PEAK_BUCKETS, duration=0.0):
    """Огибающая громкости выбранной аудиодорожки: значения 0..1 (пусто без звука).

    Вывод ffmpeg читается потоково (OPT-2) — весь PCM в память не кладётся,
    только чанк и текущая корзина. Размер корзины берётся из duration (при
    неизвестной — секунда), чтобы число точек осталось примерно как раньше."""
    try:
        proc = subprocess.Popen(
            [core.FFMPEG_BIN, "-v", "error", "-i", str(path),
             "-map", f"0:a:{audio_index}?",
             "-ac", "1", "-ar", str(_PEAK_SR), "-f", "s16le", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=core._NO_WINDOW,
        )
    except Exception:
        return []

    bucket = max(1, int(duration * _PEAK_SR) // buckets) if duration > 0 else _PEAK_SR
    peaks = []
    buf = array.array("h")     # текущая неполная корзина
    pending = b""              # непарный байт между чанками (s16le)
    try:
        while True:
            chunk = proc.stdout.read(1 << 16)
            if not chunk:
                break
            data = pending + chunk
            usable = len(data) - (len(data) % 2)
            pending = data[usable:]
            if usable:
                buf.frombytes(data[:usable])
                while len(buf) >= bucket:
                    part = buf[:bucket]
                    del buf[:bucket]
                    peaks.append(max(max(part), -min(part)))
        if pending:
            buf.frombytes(pending[: len(pending) - (len(pending) % 2)])
        if len(buf):
            peaks.append(max(max(buf), -min(buf)))
    except Exception:
        return []
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    if not peaks:
        return []
    mx = max(peaks) or 1
    return [round(p / mx, 3) for p in peaks]


def _has_real_video(path):
    """True, если в файле есть НАСТОЯЩИЙ видеопоток (а не обложка-картинка)."""
    try:
        proc = subprocess.run(
            [core.FFPROBE_BIN, "-v", "error", "-select_streams", "v",
             "-show_entries", "stream_disposition=attached_pic",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=core._NO_WINDOW,
        )
    except Exception:
        return False
    # по строке на видеопоток: "1" = обложка, "0" = реальное видео
    return any(line.strip() == "0" for line in proc.stdout.splitlines())


def _ffprobe_audio_tracks(path):
    """Список аудиодорожек: [{index, label}]. index — порядковый (0-based) среди
    аудиопотоков (для ffmpeg -map 0:a:index), label — название/язык, если есть."""
    try:
        import json as _json
        proc = subprocess.run(
            [core.FFPROBE_BIN, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index:stream_tags=language,title",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=core._NO_WINDOW,
        )
        streams = (_json.loads(proc.stdout or "{}")).get("streams", [])
    except Exception:
        return []
    out = []
    for i, s in enumerate(streams):
        tags = s.get("tags") or {}
        label = (tags.get("title") or "").strip()
        if not label:
            lang = (tags.get("language") or "").strip()
            if lang and lang.lower() != "und":   # "und" = язык не указан
                label = lang
        out.append({"index": i, "label": label})
    return out


def _ffprobe_fps(path):
    """Частота кадров видео (float). 0.0, если определить не удалось."""
    try:
        proc = subprocess.run(
            [core.FFPROBE_BIN, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=core._NO_WINDOW,
        )
        val = proc.stdout.strip()
        if "/" in val:
            a, b = val.split("/")
            return float(a) / float(b) if float(b) else 0.0
        return float(val) if val else 0.0
    except Exception:
        return 0.0


_STRIP_LONG_RANGE_S = 120.0   # длиннее — полный прогон декода слишком дорог
_STRIP_OVERALL_S = 240.0      # общий предел на покадровый путь


def _extract_frames_per_seek(src, tmp, a, b, n, height):
    """n кадров в точных моментах через быстрый seek (-ss до -i): декодируется
    только от ближайшего ключевого кадра до момента, а не весь участок.
    True, если извлечены все кадры."""
    tmp.mkdir(parents=True, exist_ok=True)
    step = (b - a) / n
    t_start = time.monotonic()
    for i in range(n):
        if time.monotonic() - t_start > _STRIP_OVERALL_S:
            core.logger.warning("Нарезать: покадровая полоса не уложилась в %.0fс",
                                _STRIP_OVERALL_S)
            return False
        t = a + i * step
        cmd = [core.FFMPEG_BIN, "-v", "error", "-y", "-ss", f"{t:.3f}",
               "-i", str(src), "-frames:v", "1", "-vf", f"scale=-1:{height}",
               "-q:v", "4", str(tmp / f"f_{i:04d}.jpg")]
        proc = subprocess.run(cmd, capture_output=True, timeout=30,
                              creationflags=core._NO_WINDOW)
        if proc.returncode != 0:
            return False
    return True


def _make_filmstrip(src, out, a, b, n, height=_FILMSTRIP_HEIGHT):
    """Полоса из n кадров для участка [a, b] видео. Путь или None.

    Короткий участок — один прогон с fps-фильтром (дёшево и точно). Длинный —
    покадровый seek: fps-фильтр вынужден декодировать ВЕСЬ участок (час 1080p
    при открытии редактора = минуты на 100% CPU), а seek декодирует только до
    ближайшего ключевого кадра. Результат пишется атомарно (.part → replace):
    прерванный прогон не оставляет битый файл в кэше полос."""
    dur = b - a
    if dur <= 0 or n < 1:
        return None
    tmp = out.parent / f"strip_tmp_{uuid.uuid4().hex[:8]}"
    # .part.jpg (а не .jpg.part): ffmpeg выводит формат из РАСШИРЕНИЯ имени,
    # поэтому временный файл обязан заканчиваться на .jpg
    part = out.with_name(out.stem + ".part" + out.suffix)
    try:
        if dur > _STRIP_LONG_RANGE_S:
            if not _extract_frames_per_seek(src, tmp, a, b, n, height):
                return None
            cmd = [core.FFMPEG_BIN, "-v", "error", "-y", "-framerate", "1",
                   "-i", str(tmp / "f_%04d.jpg"), "-vf", f"tile={n}x1",
                   "-frames:v", "1", str(part)]
        else:
            fps = n / dur
            vf = f"fps={fps:.6f},scale=-1:{height},tile={n}x1"
            cmd = [core.FFMPEG_BIN, "-v", "error", "-y", "-ss", f"{a:.3f}",
                   "-i", str(src), "-t", f"{dur:.3f}", "-vf", vf,
                   "-frames:v", "1", str(part)]
        subprocess.run(cmd, capture_output=True, timeout=300,
                       creationflags=core._NO_WINDOW)
        if part.is_file():
            os.replace(part, out)
            return str(out)
        return None
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass


def _analyze_source(job, src):
    """Заполнить job данными источника: длительность, волна, видео, видеоряд."""
    src = Path(src)
    duration = core.ffprobe_duration(src)
    has_video = _has_real_video(src)
    w, h = core.ffprobe_resolution(src) if has_video else (0, 0)
    fps = _ffprobe_fps(src) if has_video else 0.0
    peaks = _generate_peaks(src, duration=duration)
    audio_tracks = _ffprobe_audio_tracks(src)
    # Полосу кадров генерим не заранее, а по запросу под видимый участок (зум).

    job.pop("peaks_cache", None)   # источник мог смениться — кэш волны невалиден
    job["src_path"] = str(src)
    job["duration"] = duration
    job["has_video"] = has_video
    job["audio_tracks"] = audio_tracks
    job["info"] = {
        "title": job.get("title") or src.stem,
        "duration": duration,
        "peaks": peaks,
        "has_video": has_video,
        "width": w,
        "height": h,
        "fps": round(fps, 3),
        "filmstrip": has_video,   # видеоряд доступен (строится по запросу)
        "audio_tracks": audio_tracks,
    }


# --- YouTube: метаданные и скачивание во временную папку ----------------------

def _summarize_heights(info):
    """Список доступных высот видео (по убыванию) из метаданных yt-dlp."""
    heights = set()
    for f in info.get("formats", []) or []:
        if (f.get("vcodec") or "none") != "none" and f.get("height"):
            heights.add(int(f["height"]))
    return sorted(heights, reverse=True)


def _prepare_thread(job_id, job, url, height):
    """Скачать ролик во временную папку и проанализировать (волна + видеоряд)."""
    work = core.job_dir(job_id)
    try:
        # Кэш: тот же ролик в той же спецификации уже качался — не качаем заново.
        vid = job.get("video_id") or ""
        spec = ("v" + str(height)) if job.get("has_video") else "a"
        ckey = f"{vid}|trim|{spec}" if vid else ""
        cached = core.cache_get(ckey) if ckey else None
        if cached:
            core.logger.info("Нарезать: источник из кэша -> %s", Path(cached).name)
            job["status"] = "processing"
            job["stage"] = "Из кэша · анализ (волна и кадры)…"
            job["progress"] = 100.0
            if not job.get("title"):
                job["title"] = Path(cached).stem
            _analyze_source(job, cached)
            job["stage"] = ""
            job["status"] = "ready"
            return

        job["status"] = "downloading"
        job["stage"] = "Скачивание во временную папку…"
        job["progress"] = 0.0
        core.logger.info("Нарезать: скачивание начато (%s), height=%s", url, height)

        out_tmpl = str(work / "%(title).150B.%(ext)s")
        if job.get("has_video"):
            sel = (f"bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b"
                   if height else "bv*+ba/b")
            build_cmd = lambda cookies: core.ytdlp_cmd(
                "-f", sel, "--merge-output-format", "mp4",
                "-o", out_tmpl, "--newline", "--progress", url, cookies=cookies,
                fragments=core.CONCURRENT_FRAGMENTS)
        else:
            build_cmd = lambda cookies: core.ytdlp_cmd(
                "-f", "bestaudio/best",
                "-o", out_tmpl, "--newline", "--progress", url, cookies=cookies,
                fragments=core.CONCURRENT_FRAGMENTS)

        rc, err_tail = core.run_ytdlp_download(
            build_cmd, job, work, core.parse_dl_progress,
            err_needle=("error", "ffmpeg"), tail_len=300,
        )
        if rc is None:
            shutil.rmtree(work, ignore_errors=True)
            return
        if rc != 0:
            job["status"] = "error"
            job["error"] = (core.friendly_ytdlp_error("\n".join(err_tail))
                            if err_tail else f"yt-dlp exit code {rc}")
            return

        files = [p for p in work.glob("*") if p.is_file()
                 and p.suffix.lower() != ".jpg"]   # .jpg — это полосы кадров
        if not files:
            job["status"] = "error"
            job["error"] = "Файл не найден после скачивания."
            return
        src = max(files, key=lambda p: p.stat().st_mtime)
        if ckey:
            core.cache_put(ckey, src)     # сохраняем для повторного использования

        job["status"] = "processing"
        job["stage"] = "Анализ (волна и кадры)…"
        if not job.get("title"):
            job["title"] = src.stem
        _analyze_source(job, src)

        job["progress"] = 100.0
        job["stage"] = ""
        job["status"] = "ready"
        core.logger.info("Нарезать: источник готов (%s)", job.get("title"))
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"
        core.logger.error("Нарезать: исключение при подготовке (%s): %s", url, e)


def _analyze_upload_thread(job_id, job, dst):
    """Анализ загруженного файла в фоне (волна + видеоряд могут быть долгими)."""
    try:
        job["status"] = "processing"
        job["stage"] = "Анализ (волна и кадры)…"
        job["progress"] = 0.0
        _analyze_source(job, dst)
        if not job["info"]["peaks"] and not job["info"]["has_video"]:
            job["status"] = "error"
            job["error"] = "Не удалось прочитать файл (проверьте формат и ffmpeg)."
            return
        job["progress"] = 100.0
        job["stage"] = ""
        job["status"] = "ready"
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"


# --- Обрезка -----------------------------------------------------------------

def _audio_codec_args(out_format):
    if out_format == "m4a":
        return ["-c:a", "aac", "-b:a", "192k"]
    if out_format == "wav":
        return ["-c:a", "pcm_s16le"]
    if out_format == "opus":
        return ["-c:a", "libopus", "-b:a", "160k"]
    return ["-c:a", "libmp3lame", "-q:a", "2"]   # mp3 (дефолт)


def _tag(seconds):
    """Метка времени для имени файла (двоеточие в именах Windows запрещено)."""
    s = int(round(seconds))
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return (f"{h}h{m:02d}m{sec:02d}s" if h else f"{m}m{sec:02d}s")


# --- Аппаратное кодирование видео при нарезке (GPU-энкодеры) -----------------
# libx264 на длинных роликах грузит все ядра CPU (100% загрузка, приложение
# виснет). Если на машине доступен аппаратный энкодер (core.hw_encoder_status()
# — детект пробным мини-энкоддом, фаза 1), видео-нарезка кодируется им.
# Аргументы подобраны по синтаксису каждого энкодера (NVENC vbr/cq ≈ CRF-режим
# x264; AMF QVBR; QSV ICQ). Если hw-прогон упал (другая сборка ffmpeg, драйвер,
# ограничения) — best-effort лестница: GPU-декод+кодирование → GPU-кодирование
# (софтверный декод) → libx264. Декод на GPU (-hwaccel d3d11va) снимает и
# процессорную нагрузку на декодирование; режим «сжать + обрезать» кодируется
# тем же энкодером (NVENC, целевой битрейт), AMF/QSV-сжатие оставлено на x264.

_HW_WAIT_SECONDS = 15.0   # запас на фоновый пробник (обычно <1с; без GPU
                          # кандидаты падают быстро, таймаут каждого — в core)

_HW_VIDEO_ENCODER_ARGS = {
    "h264_nvenc": ["-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"],
    "h264_amf": ["-usage", "transcoding", "-rc", "qvbr", "-qvbr_quality_level", "20"],
    "h264_qsv": ["-preset", "veryfast", "-global_quality", "21"],
}

# Декод на GPU: д3d11va доступен на Windows с любой современной видеокартой
# (NVIDIA/AMD/Intel); для источников, чей декод не поддерживает GPU (например
# AV1 на картах без AV1-декода), прогон падает и лестница переходит на
# программный декод. Без -hwaccel_output_format кадры возвращаются в системную
# память — поэтому filtergraph (scale в сжатии) работает как обычно.
_HW_DECODE_PREFIX = ["-hwaccel", "d3d11va"]

# Целевой битрейт для «сжать + обрезать» (двухпроходный). Пока только NVENC —
# аргументы проверены; AMF/QSV оставлены на x264 (точность попадания в целевой
# размер важнее скорости, а их целевой битрейт не проверен на реальном железе).
_HW_VIDEO_BITRATE_ARGS = {
    "h264_nvenc": ["-rc", "vbr"],
}


def _hw_video_encoder_args(enabled=True):
    """(имя энкодера, его аргументы) или (None, None) — тогда кодирование
    программное (libx264). enabled=False — выключено пользователем (чекбокс в
    UI / настройка hw_encoding). Ждёт фоновый пробник до _HW_WAIT_SECONDS; при
    неизвестном энкодере/неизвестных аргументах — тоже (None, None)."""
    if not enabled:
        return None, None
    st = core.hw_encoder_status()
    deadline = time.monotonic() + _HW_WAIT_SECONDS
    while st["state"] == "pending" and time.monotonic() < deadline:
        time.sleep(0.25)
        st = core.hw_encoder_status()
    if st["state"] != "done" or not st.get("encoder"):
        return None, None
    args = _HW_VIDEO_ENCODER_ARGS.get(st["encoder"])
    if args is None:
        return None, None
    return st["encoder"], list(args)


def _fetch_cover(url, dst):
    """Скачать обложку и привести к JPEG (Pillow — уже зависимость проекта)
    для надёжного встраивания в аудио любым источником (webp/png/...).
    True при успехе, False — best-effort, не должно ронять экспорт."""
    if not core.is_supported_url(url):
        return False   # не http(s) — не ходим (SSRF/file://, см. SEC-11)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "jade.tools"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read()
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(data)).convert("RGB")
        img.save(str(dst), "JPEG", quality=90)
        return True
    except Exception as e:
        core.logger.warning("Нарезать: не удалось подготовить обложку: %s", e)
        return False


def _trim_thread(job_id, job):
    work = core.job_dir(job_id)
    try:
        src = Path(job["src_path"])
        if not src.is_file():
            job["status"] = "error"
            job["error"] = "Исходный файл недоступен."
            return

        start = float(job["start"])
        end = float(job["end"])
        dur = end - start
        mode = job["out_mode"]            # "video" | "audio"
        out_format = job["out_format"]
        aidx = int(job.get("audio_index") or 0)
        base = core.safe_filename(src.stem)

        job["status"] = "processing"
        job["stage"] = "Нарезка…"
        job["progress"] = 0.0
        core.logger.info("Нарезать: начата обрезка (%s) %.1f-%.1fс mode=%s compress=%s",
                         job.get("title"), start, end, mode, bool(job.get("compress")))

        # Микро-fade аудио на краях — убирает щелчки.
        fade = _FADE_SECONDS
        afade = (f"afade=t=in:st=0:d={fade},afade=t=out:st={dur - fade:.3f}:d={fade}"
                 if dur > 4 * fade else None)

        do_compress = mode == "video" and job.get("compress")
        ext = "mp4" if mode == "video" else AUDIO_FORMATS.get(
            out_format, AUDIO_FORMATS["mp3"])["ext"]
        suffix = f" {job['target_mb']:g}MB" if do_compress else ""
        out = work / f"{base} [{_tag(start)}-{_tag(end)}]{suffix}.{ext}"
        seek = ["-ss", f"{start:.3f}", "-i", str(src)]

        # Метаданные (название, канал) — только для результатов скачивания по
        # ссылке (job["url"]), не для локально загруженных файлов (там нет
        # осмысленных title/uploader). Обложка — только в аудио, встраивается
        # ниже отдельным входом ffmpeg (не для видео — см. _format_args в
        # tools/youtube.py, та же логика и то же обоснование).
        embed = core.get_settings().get("embed_metadata", True) and bool(job.get("url"))
        meta_args = []
        if embed:
            if job.get("title"):
                meta_args += ["-metadata", f"title={job['title']}"]
            if job.get("uploader"):
                meta_args += ["-metadata", f"artist={job['uploader']}"]

        if do_compress:
            # Нарезка + сжатие под целевой размер: двухпроходный x264.
            target_mb = float(job["target_mb"])
            audio_kbps = int(job.get("audio_kbps") or 128)
            c_height = int(job.get("c_height") or 0)
            total_kbps = (target_mb * 8192) / dur * _SIZE_OVERHEAD
            video_kbps = total_kbps - audio_kbps
            if video_kbps < _MIN_VIDEO_KBPS:
                job["status"] = "error"
                job["error"] = ("Целевой размер слишком мал для длины фрагмента. "
                                "Увеличьте размер или уменьшите битрейт звука.")
                return
            passlog = str(work / "ffpass")
            bw = f"{int(video_kbps)}k"
            # База без кодировщика: вход, тайминг, маппинг, пикс-формат
            # (scale-фильтр добавляется к этой базе ниже, если задано разрешение).
            common = seek + ["-t", f"{dur:.3f}", "-map", "0:v:0", "-map", f"0:a:{aidx}?",
                             "-pix_fmt", "yuv420p"]
            if c_height > 0:
                common += ["-vf", f"scale=-2:trunc(min(ih\\,{c_height})/2)*2"]

            hw_enc, _ = _hw_video_encoder_args(bool(job.get("hw", True)))
            hw_bitrate = _HW_VIDEO_BITRATE_ARGS.get(hw_enc) if hw_enc else None
            # Сжатие под целевой размер: GPU-энкодер (NVENC) двухпроходно, без
            # hwaccel-декода; при сбое — программный x264 (точный размер).
            attempts = []
            if hw_bitrate:
                # Без hwaccel-декода: связка -hwaccel + -pass на NVENC капризна
                # (падала в тестах), а софтверный декод здесь терпим — основной
                # расход это двойной проход кодирования. maxrate/bufsize притягивают
                # итоговый размер к целевому.
                attempts.append(["-c:v", hw_enc] + hw_bitrate + ["-b:v", bw,
                                "-maxrate", bw, "-bufsize", f"{int(video_kbps) * 2}k"])
            attempts.append(["-c:v", "libx264", "-b:v", bw, "-preset", "fast"])

            rc, errs = 1, ["не удалось начать сжатие"]
            for enc in attempts:
                full = common + enc
                job["stage"] = "Сжатие — проход 1 из 2…"
                rc, errs = core.run_ffmpeg_progress(
                    full + ["-pass", "1", "-passlogfile", passlog, "-an",
                            "-f", "null", os.devnull], job, dur, base=0.0, span=50.0)
                if job["status"] == "canceled":
                    return
                if rc != 0:
                    core.logger.warning("Нарезать: сжатие (%s) — проход 1 не удался, "
                                        "следующая попытка", enc[enc.index("-c:v") + 1])
                    continue
                job["stage"] = "Сжатие — проход 2 из 2…"
                p2 = full + ["-pass", "2", "-passlogfile", passlog,
                             "-c:a", "aac", "-b:a", f"{audio_kbps}k"]
                if afade:
                    p2 += ["-af", afade]
                p2 += meta_args + ["-movflags", "+faststart", str(out)]
                rc, errs = core.run_ffmpeg_progress(p2, job, dur, base=50.0, span=50.0)
                if job["status"] == "canceled":
                    return
                if rc == 0:
                    break
                core.logger.warning("Нарезать: сжатие (%s) — проход 2 не удался, "
                                    "следующая попытка", enc[enc.index("-c:v") + 1])
        elif mode == "video":
            head = seek + ["-t", f"{dur:.3f}", "-map", "0:v:0", "-map", f"0:a:{aidx}?"]
            tail = ["-c:a", "aac", "-b:a", "192k"]
            if afade:
                tail += ["-af", afade]
            tail += meta_args + ["-movflags", "+faststart", str(out)]
            sw = ["-c:v", "libx264", "-preset", "veryfast",
                  "-crf", "20", "-pix_fmt", "yuv420p"]

            hw_enc, hw_args = _hw_video_encoder_args(bool(job.get("hw", True)))
            if hw_enc:
                job["stage"] = "Нарезка… (аппаратное кодирование GPU)"
                enc_args = ["-c:v", hw_enc] + hw_args + ["-pix_fmt", "yuv420p"]
                # Попытка 1: декод И кодирование на GPU (-hwaccel d3d11va).
                rc, errs = core.run_ffmpeg_progress(
                    _HW_DECODE_PREFIX + head + enc_args + tail, job, dur)
                if rc != 0 and job["status"] != "canceled":
                    # Попытка 2: кодирование на GPU, декод программный — для
                    # источников, чей декод не поддерживает GPU (AV1 на картах
                    # без AV1-декода и т.п.).
                    core.logger.warning("Нарезать: GPU-декод не удался, повтор с "
                                        "программным декодом (%s)", job.get("title"))
                    rc, errs = core.run_ffmpeg_progress(head + enc_args + tail, job, dur)
                if rc != 0 and job["status"] != "canceled":
                    # Попытка 3: всё программное (run_ffmpeg_progress кладёт -y,
                    # поэтому частичный файл предыдущего прогона перезапишется).
                    core.logger.warning("Нарезать: аппаратный энкодер (%s) не удался, "
                                        "повтор программным x264 (%s)",
                                        hw_enc, job.get("title"))
                    rc, errs = core.run_ffmpeg_progress(head + sw + tail, job, dur)
            else:
                rc, errs = core.run_ffmpeg_progress(head + sw + tail, job, dur)
        else:
            # Аудио: обложка + метаданные, best-effort. WAV не поддерживает
            # встраивание вовсе (ни то, ни другое — формат ограничен) — не
            # пытаемся; Opus — как получится (тот же контейнер, что и в
            # tools/youtube.py).
            audio_meta_args = meta_args if out_format != "wav" else []
            cover = None
            if embed and out_format != "wav" and job.get("thumbnail"):
                cand = work / "cover.jpg"
                if _fetch_cover(job["thumbnail"], cand):
                    cover = cand

            args = list(seek)
            if cover:
                args += ["-i", str(cover)]
            args += ["-t", f"{dur:.3f}", "-map", f"0:a:{aidx}?"]
            if cover:
                args += ["-map", "1:v", "-c:v:1", "copy", "-disposition:v:1", "attached_pic"]
            args += _audio_codec_args(out_format)
            args += audio_meta_args
            if afade:
                args += ["-af", afade]
            args += [str(out)]
            rc, errs = core.run_ffmpeg_progress(args, job, dur)
            if rc != 0 and cover and job["status"] != "canceled":
                # Обложка — best-effort: если из-за неё сорвался весь экспорт,
                # повторяем без неё, а не проваливаем нарезку целиком.
                core.logger.warning("Нарезать: экспорт с обложкой не удался, "
                                    "повтор без неё (%s)", job.get("title"))
                args = list(seek) + ["-t", f"{dur:.3f}", "-map", f"0:a:{aidx}?"]
                args += _audio_codec_args(out_format)
                args += audio_meta_args
                if afade:
                    args += ["-af", afade]
                args += [str(out)]
                rc, errs = core.run_ffmpeg_progress(args, job, dur)

        if job["status"] == "canceled":
            return
        if rc != 0 or not out.is_file():
            job["status"] = "error"
            job["error"] = "; ".join(errs[-2:]) or f"ffmpeg exit code {rc}"
            return

        size_mb = out.stat().st_size / (1024 * 1024)
        job["filename"] = str(out)
        job["download_name"] = out.name
        job["result_size_mb"] = round(size_mb, 2)
        job["progress"] = 100.0
        job["stage"] = f"Готово — {size_mb:.1f} МБ"
        job["status"] = "done"
        core.logger.info("Нарезать: готово (%s) -> %s (%.1f МБ)",
                         job.get("title"), out.name, size_mb)
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"
        core.logger.error("Нарезать: исключение при обрезке (%s): %s", job.get("title"), e)


# --- Роуты -------------------------------------------------------------------

@bp.route("/")
def page():
    return render_template("trim.html")


@bp.route("/api/formats")
def api_formats():
    return jsonify({
        "audio": [{"key": k, "label": v["label"]} for k, v in AUDIO_FORMATS.items()],
        "video": [{"key": k, "label": v["label"]} for k, v in VIDEO_FORMATS.items()],
    })


@bp.route("/api/upload", methods=["POST"])
def api_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "Файл не выбран"}), 400
    dep_err = core.missing_dependencies_payload("trim")
    if dep_err:
        return jsonify(dep_err), 400
    temp_err = core.temp_blocked_error()
    if temp_err:
        return jsonify({"error": temp_err}), 400

    job_id = uuid.uuid4().hex[:12]
    work = core.job_dir(job_id)
    stem, ext = os.path.splitext(f.filename)
    safe = core.safe_filename(stem) + core.safe_ext(ext)
    dst = work / safe
    try:
        f.save(str(dst))
    except OSError as e:
        core.logger.warning("Нарезать: не удалось сохранить загруженный файл: %s", e)
        return jsonify({"error": "Не удалось сохранить загруженный файл."}), 400

    core.cleanup_old_jobs()
    with core.JOBS_LOCK:
        job = core.new_job({"status": "pending", "title": f.filename})
        core.JOBS[job_id] = job

    t = threading.Thread(target=_analyze_upload_thread,
                         args=(job_id, job, dst), daemon=True)
    t.start()
    return jsonify({"job_id": job_id})


def _info_thread(job_id, job, url):
    """Фоновая добыча метаданных для /trim/api/info (см. п.1)."""
    try:
        is_pl, info, err = core.resolve_video_or_playlist(url)
        if err:
            with core.JOBS_LOCK:
                job["status"] = "error"
                job["error"] = err
            return
        if is_pl:
            with core.JOBS_LOCK:
                job["status"] = "error"
                job["error"] = ("Ссылки на плейлисты поддерживаются только "
                                "в разделе «скачать».")
            return
        if not info:
            with core.JOBS_LOCK:
                job["status"] = "error"
                job["error"] = "Не удалось получить информацию."
            return
        heights = _summarize_heights(info)
        with core.JOBS_LOCK:
            job.update({
                "status": "ready", "stage": "",
                "title": info.get("title") or "media",
                "url": url, "duration": info.get("duration") or 0,
                "has_video": bool(heights), "video_id": info.get("id") or "",
                "uploader": info.get("uploader") or "",
                "thumbnail": info.get("thumbnail") or "",
                "heights": heights,
            })
    except Exception as e:
        core.logger.error("Нарезать: исключение при получении информации (%s): %s", url, e)
        with core.JOBS_LOCK:
            job["status"] = "error"
            job["error"] = f"{type(e).__name__}: {e}"


@bp.route("/api/info", methods=["POST"])
def api_info():
    """Метаданные YouTube-ролика (без скачивания): тип, длительность, высоты.

    Само получение — в фоне (см. п.1): запрос возвращает job_id, фронт
    опрашивает /api/status и забирает результат из /api/info_result."""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "URL не указан"}), 400
    if not core.is_supported_url(url):
        return jsonify({"error": "Поддерживаются только ссылки http:// или https://."}), 400

    job_id = uuid.uuid4().hex[:12]
    core.cleanup_old_jobs()
    job = core.new_job({"status": "fetching", "title": "", "url": url,
                        "stage": "Получаю информацию…"})
    with core.JOBS_LOCK:
        core.JOBS[job_id] = job
    threading.Thread(target=_info_thread, args=(job_id, job, url), daemon=True).start()
    return jsonify({"job_id": job_id, "pending": True})


@bp.route("/api/info_result/<job_id>")
def api_info_result(job_id):
    """Результат фонового получения метаданных (см. /trim/api/info)."""
    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job:
            return jsonify({"error": "not found"}), 404
        status = job.get("status")
        if status == "error":
            return jsonify({"error": job.get("error") or "Не удалось получить информацию."}), 400
        if status == "canceled":
            return jsonify({"error": "Отменено."}), 400
        if status != "ready":
            return jsonify({"error": "Информация ещё не готова.", "pending": True}), 202
        return jsonify({
            "job_id": job_id,
            "title": job.get("title") or "media",
            "duration": job.get("duration") or 0,
            "has_video": bool(job.get("has_video")),
            "heights": job.get("heights") or [],
        })


@bp.route("/api/prepare", methods=["POST"])
def api_prepare():
    """Скачать YouTube-ролик во временную папку и проанализировать."""
    data = request.get_json(silent=True) or {}
    job_id = (data.get("job_id") or "").strip()
    height = core.parse_int(data.get("height"), 0)
    dep_err = core.missing_dependencies_payload("trim")
    if dep_err:
        return jsonify(dep_err), 400
    temp_err = core.temp_blocked_error()
    if temp_err:
        return jsonify({"error": temp_err}), 400

    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job or not job.get("url"):
            return jsonify({"error": "Сначала получите информацию о ролике."}), 404
        if job["status"] in ("downloading", "processing"):
            return jsonify({"error": "Уже выполняется."}), 409
        url = job["url"]
        job.update({"status": "pending", "progress": 0.0, "error": ""})

    t = threading.Thread(target=_prepare_thread,
                         args=(job_id, job, url, height), daemon=True)
    t.start()
    return jsonify({"ok": True, "job_id": job_id})


@bp.route("/api/data/<job_id>")
def api_data(job_id):
    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job or not job.get("info"):
            return jsonify({"error": "Данные не готовы"}), 404
        return jsonify({"job_id": job_id, **job["info"]})


@bp.route("/api/media/<job_id>")
def api_media(job_id):
    """Исходник для плеера (<audio>/<video>) — inline, с поддержкой range.

    Параметр a=<index> отдаёт версию с выбранной аудиодорожкой (быстрый ремукс
    без перекодирования) — чтобы в предпросмотре звучала именно она."""
    a = request.args.get("a", type=int) or 0
    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job or not job.get("src_path"):
            abort(404)
        src = Path(job["src_path"])
    if not src.is_file():
        abort(404)

    if a == 0:
        return send_file(str(src), as_attachment=False, conditional=True)

    out = src.parent / f"preview_a{a}{src.suffix.lower()}"
    if not out.is_file():
        maps = ["-map", "0:v:0?", "-map", f"0:a:{a}"]
        extra = (["-movflags", "+faststart"]
                 if src.suffix.lower() == ".mp4" else [])
        try:
            subprocess.run(
                [core.FFMPEG_BIN, "-v", "error", "-y", "-i", str(src)] + maps
                + ["-c", "copy"] + extra + [str(out)],
                capture_output=True, timeout=300, creationflags=core._NO_WINDOW,
            )
        except Exception:
            abort(500)
        if not out.is_file():
            abort(500)
    return send_file(str(out), as_attachment=False, conditional=True)


@bp.route("/api/peaks/<job_id>")
def api_peaks(job_id):
    """Волна (огибающая) выбранной аудиодорожки — для обновления при смене дорожки."""
    a = request.args.get("a", type=int) or 0
    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job or not job.get("src_path"):
            abort(404)
        src = Path(job["src_path"])
        duration = float(job.get("duration") or 0)
        cached = (job.get("peaks_cache") or {}).get(a)
    if not src.is_file():
        abort(404)
    if cached is not None:
        return jsonify({"peaks": cached})
    # Считаем ВНЕ лока: декодирование ffmpeg не должно блокировать /api/status.
    peaks = _generate_peaks(src, a, duration=duration)
    with core.JOBS_LOCK:
        if core.JOBS.get(job_id) is job:
            job.setdefault("peaks_cache", {})[a] = peaks
    return jsonify({"peaks": peaks})


@bp.route("/api/filmstrip/<job_id>")
def api_filmstrip(job_id):
    """Полоса из n кадров для участка [a, b] (под текущий зум). С кэшем на диске."""
    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job or not job.get("src_path"):
            abort(404)
        src = Path(job["src_path"])
        duration = float(job.get("duration") or 0)

    a = request.args.get("a", type=float)
    b = request.args.get("b", type=float)
    n = request.args.get("n", type=int)
    if a is None or b is None or not n:
        abort(404)
    a = max(0.0, a)
    b = min(b, duration) if duration else b
    if b - a < 0.05:
        abort(404)
    n = max(1, min(n, 160))

    out = src.parent / f"strip_{a:.1f}_{b:.1f}_{n}.jpg"
    if not out.is_file() and not _make_filmstrip(src, out, a, b, n):
        abort(500)
    return send_file(str(out), as_attachment=False, conditional=True)


@bp.route("/api/start", methods=["POST"])
def api_start():
    data = request.get_json(silent=True) or {}
    job_id = (data.get("job_id") or "").strip()
    out_mode = (data.get("mode") or "audio").strip()
    out_format = (data.get("format") or "mp3").strip()
    audio_index = core.parse_int(data.get("audio"), 0)
    do_compress = bool(data.get("compress"))
    try:
        target_mb = float(data.get("target_mb") or 0)
    except (TypeError, ValueError):
        target_mb = 0
    c_height = core.parse_int(data.get("resolution"), 0)     # 0 = исходное
    audio_kbps = core.parse_int(data.get("audio_kbps"), 128)
    # Аппаратное кодирование: флаг из запроса; если клиент его не прислал —
    # значение общей настройки hw_encoding (DEFAULT_SETTINGS). Действует только
    # на видео без сжатия (см. _hw_video_encoder_args).
    hw_flag = data.get("hw")
    hw = (bool(core.get_settings().get("hw_encoding", True))
          if hw_flag is None else bool(hw_flag))
    try:
        start = float(data.get("start"))
        end = float(data.get("end"))
    except (TypeError, ValueError):
        return jsonify({"error": "Неверные тайминги."}), 400

    if out_mode not in ("audio", "video"):
        return jsonify({"error": "Неизвестный режим."}), 400
    if out_mode == "audio" and out_format not in AUDIO_FORMATS:
        return jsonify({"error": "Неподдерживаемый аудиоформат."}), 400
    dep_err = core.missing_dependencies_payload("trim")
    if dep_err:
        return jsonify(dep_err), 400
    temp_err = core.temp_blocked_error()
    if temp_err:
        return jsonify({"error": temp_err}), 400

    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job or not job.get("src_path"):
            return jsonify({"error": "Источник не готов. Загрузите заново."}), 404
        if core.is_job_active(job):
            return jsonify({"error": "Эта задача уже выполняется."}), 409
        if out_mode == "video" and not job.get("has_video"):
            return jsonify({"error": "В источнике нет видео."}), 400

        duration = float(job.get("duration") or 0)
        start = max(0.0, start)
        end = min(end, duration) if duration else end
        if end - start < 0.05:
            return jsonify({"error": "Слишком короткий фрагмент."}), 400

        tracks = job.get("audio_tracks") or []
        if tracks and not (0 <= audio_index < len(tracks)):
            audio_index = 0

        compress = do_compress and out_mode == "video"
        if compress and target_mb <= 0:
            return jsonify({"error": "Укажите целевой размер (МБ) для сжатия."}), 400

        job.update({
            "status": "pending", "progress": 0.0, "error": "", "stage": "",
            "filename": "", "download_name": "", "result_size_mb": None,
            "start": start, "end": end,
            "out_mode": out_mode, "out_format": out_format,
            "audio_index": audio_index,
            "compress": compress, "target_mb": target_mb,
            "c_height": c_height, "audio_kbps": audio_kbps,
            "hw": hw,
        })

    t = threading.Thread(target=_trim_thread, args=(job_id, job), daemon=True)
    t.start()
    return jsonify({"ok": True, "job_id": job_id})


@bp.route("/api/result/<job_id>")
def api_result(job_id):
    """Отдаёт нарезанный фрагмент. Уборку не форсируем — чтобы из одного
    источника можно было нарезать несколько фрагментов (оригинал доживёт до
    авто-очистки по таймауту)."""
    with core.JOBS_LOCK:
        job = core.JOBS.get(job_id)
        if not job or job.get("status") != "done" or not job.get("filename"):
            abort(404)
        path = job["filename"]
        dl_name = job["download_name"]
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=dl_name)

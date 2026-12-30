"""ffmpeg-рушій монтажу: сцени → проміжні кліпи → xfade-переходи → фінал
(прогрес-бар у кольорах чакр, зерно, віньєтка)."""

from pipeline import cancel
import json
import logging
import os
import subprocess
import uuid

from PIL import Image

from pipeline.caption_style import CAPTION_Y, dim_png
from pipeline.ffmpeg_processor import audio_stream_index
from config import TMP_DIR
from pipeline.montage import art

logger = logging.getLogger(__name__)

W, H, FPS = art.W, art.H, art.FPS

# тип переходу плану → xfade, тривалість
TRANSITIONS = {
    "zoom": ("zoomin", 0.5),
    "flash": ("fadewhite", 0.35),
    "slide": ("smoothleft", 0.45),
    "circle": ("circleopen", 0.55),
    "fade": ("fade", 0.4),
    "wipe": ("wipeleft", 0.45),
}
DEFAULT_TRANSITION = "fade"


def _tmp(ext: str) -> str:
    return os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_mt.{ext}")


def _run(cmd: list, what: str) -> None:
    r = cancel.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        tail = "\n".join(r.stderr.strip().splitlines()[-8:])
        raise RuntimeError(f"ffmpeg ({what}): {tail}")


def probe(path: str) -> dict:
    """{'duration','width','height','has_audio','audio' (номер доріжки)} — для кліпів і проміжних файлів."""
    r = cancel.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,width,height:format=duration", "-of", "json", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe: {r.stderr.strip()}")
    j = json.loads(r.stdout)
    audio = audio_stream_index(path)
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), {})
    return {
        "duration": float(j["format"].get("duration") or 0),
        "width": v.get("width", 0), "height": v.get("height", 0),
        "has_audio": audio is not None, "audio": audio,
    }


# ── Проміжні сцени ───────────────────────────────────────────────────────────

def _fit_chain(w: int, h: int, mode: str, dur: float, label_in: str, label_out: str) -> str:
    """Підганяє кадр до 1080×1920: cover (обрізка) або fit на розмитому фоні;
    плюс повільне наближення протягом сцени."""
    zoom = f"scale=w='{W}*(1+0.05*t/{dur:.2f})':h='{H}*(1+0.05*t/{dur:.2f})':eval=frame,crop={W}:{H}"
    if mode == "blur" or (w and h and w / h > 0.8):     # горизонтальні/квадратні — fit на розмитому тлі
        return (f"[{label_in}]split[a][b];"
                f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=40:6[bg];"
                f"[b]scale={W}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,{zoom},fps={FPS},format=yuv420p[{label_out}]")
    return (f"[{label_in}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,"
            f"{zoom},fps={FPS},format=yuv420p[{label_out}]")


def _plate_chain(vin: str, idx: int, dur: float, vout: str, at: float = 0.3,
                 length: float = None, y=None) -> str:
    """Плашка м'яко з'являється (0.15 с) і гасне наприкінці сцени (або через length с)."""
    y = CAPTION_Y if y is None else y          # одразу під субтитрами, над інтерфейсом платформ
    if length:
        out_st = min(at + length, dur) - 0.35
        fade = f"fade=t=in:st={at:.2f}:d=0.15:alpha=1,fade=t=out:st={out_st:.2f}:d=0.3:alpha=1"
    else:
        fade = f"fade=t=in:st={at:.2f}:d=0.15:alpha=1,fade=t=out:st={max(0.5, dur - 0.35):.2f}:d=0.3:alpha=1"
    return (f"[{idx}:v]format=rgba,{fade}[pl];"
            f"[{vin}][pl]overlay=x=0:y={y}:format=auto[{vout}]")


def _ass_secs(t: str) -> float:
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def zoom_moments(ass_text: str, dur: float, min_gap: float = 2.5) -> list:
    """Моменти (с) появи акцентних субтитрів — у них робимо короткий наїзд камери.
    Береться початок репліки з виділеним словом; між наїздами ≥ min_gap, не на самому краю відео."""
    from pipeline.transcriber import ACCENT
    out = []
    for line in ass_text.splitlines():
        if not line.startswith("Dialogue:") or ACCENT not in line:
            continue
        try:
            t = _ass_secs(line.split(",", 3)[1].strip())
        except (ValueError, IndexError):
            continue
        if 0.5 <= t <= dur - 1.0 and (not out or t - out[-1] >= min_gap):
            out.append(round(t, 2))
    return out


def enhance_speech(path: str, subs: bool = True, illustrate: bool = True, zoom: bool = True) -> None:
    """Для роликів із мовою: розпізнає її в готовому відео, додає анімовані
    ілюстрації-вставки на ключові думки (як у звичайному пайплайні) і субтитри."""
    from config import BROLL_ENABLED
    from pipeline.transcriber import transcribe_words, build_ass_for_style, save_ass
    from pipeline.ffmpeg_processor import burn_subtitles
    from pipeline import broll as broll_mod

    words, segments, _ = transcribe_words(path)
    if not words and not segments:
        return
    dur = probe(path)["duration"]
    items = None
    if illustrate and BROLL_ENABLED and words:
        try:
            items = broll_mod.build_broll(words, dur, max_n=min(6, 2 + int(dur // 30)), window_end=max(30.0, dur - 4))
        except Exception as e:
            logger.warning(f"Ілюстрації не вдалось зробити: {e}")
    full = build_ass_for_style(words, segments, "tiktok") if words else ""
    pulses = zoom_moments(full, dur) if zoom and full else []
    ass = save_ass(full if subs and full else build_ass_for_style([], segments if subs else [], "tiktok"))
    out = None
    try:
        if not subs and not items and not pulses:
            return
        out = burn_subtitles(path, ass, broll=items, zoom=pulses, dim=False)   # затемнення вже в сценах, під плашками
        os.replace(out, path)
    finally:
        broll_mod.cleanup_broll(items)
        for p in (ass, out):
            if p and os.path.exists(p):
                os.remove(p)


def _audio_args(src_idx: int, audio, dur: float, keep: bool):
    """Фрагмент фільтра для аудіо сцени або None (якщо звук не потрібен)."""
    if not keep:
        return None
    if audio is not None:
        return f"[{src_idx}:{audio}]aresample=48000,aformat=channel_layouts=stereo,atrim=0:{dur:.2f},asetpts=PTS-STARTPTS[a]"
    return f"anullsrc=r=48000:cl=stereo,atrim=0:{dur:.2f}[a]"


def _encode_args(out: str, audio: bool, dur: float) -> list:
    a = ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"] if audio else ["-an"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "15", "-pix_fmt", "yuv420p",
            "-r", str(FPS), *a, "-t", f"{dur:.2f}", out]


def render_clip_scene(scene: dict, clip: dict, keep_audio: bool) -> str:
    dur = scene["duration"]
    out = _tmp("mp4")
    info = clip["info"]
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{scene['start']:.2f}", "-t", f"{dur + 0.1:.2f}",
           "-i", clip["path"]]
    plate_png = None
    if scene.get("plate"):
        plate_png = art.make_plate(scene["plate"].get("kicker", ""), scene["plate"].get("text", ""))
        cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur + 0.1:.2f}", "-i", plate_png]
    parts = [_fit_chain(info["width"], info["height"], scene.get("fit", "auto"), dur, "0:v", "fit")]
    last = "fit"
    if plate_png or scene.get("dim"):
        cmd += ["-i", dim_png()]
        parts.append(f"[fit][{2 if plate_png else 1}:v]overlay=0:0:format=auto[dm]")
        last = "dm"
    if plate_png:
        parts.append(_plate_chain(last, 1, dur, "pl", scene.get("plate_at", 0.3),
                                  scene.get("plate_len"), scene.get("plate_y")))
        last = "pl"
    a = _audio_args(0, info["audio"], dur, keep_audio)
    if a:
        parts.append(a)
    cmd += ["-filter_complex", ";".join(parts), "-map", f"[{last}]"]
    if a:
        cmd += ["-map", "[a]"]
    cmd += _encode_args(out, bool(a), dur)
    try:
        _run(cmd, "clip")
    finally:
        if plate_png and os.path.exists(plate_png):
            os.remove(plate_png)
    return out


def render_split_scene(scene: dict, clips: dict, keep_audio: bool) -> str:
    """Два кліпи один над одним (ДЕНЬ/НІЧ тощо) з підписами-мітками."""
    dur = scene["duration"]
    out = _tmp("mp4")
    halves = [scene["top"], scene["bottom"]]
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    parts, labels, pngs = [], [], []
    for i, hv in enumerate(halves):
        c = clips[hv["clip"]]
        cmd += ["-ss", f"{hv.get('start', 0):.2f}", "-t", f"{dur + 0.1:.2f}", "-i", c["path"]]
        parts.append(f"[{i}:v]scale={W}:{H // 2}:force_original_aspect_ratio=increase,crop={W}:{H // 2},"
                     f"setsar=1,fps={FPS}[h{i}]")
        labels.append(f"[h{i}]")
    parts.append(f"{''.join(labels)}vstack=inputs=2,format=yuv420p[st]")
    last, n = "st", 2
    for i, hv in enumerate(halves):
        lab = (hv.get("label") or "").strip()
        if not lab:
            continue
        png = art.make_plate("", lab)
        pngs.append(png)
        cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur + 0.1:.2f}", "-i", png]
        y = 40 if i == 0 else H // 2 + 40
        parts.append(f"[{n}:v]format=rgba[lb{n}];[{last}][lb{n}]overlay=x=0:y={y}[sp{n}]")
        last = f"sp{n}"
        n += 1
    cmd += ["-filter_complex", ";".join(parts), "-map", f"[{last}]"]
    cmd += _encode_args(out, False, dur)
    try:
        _run(cmd, "split")
    finally:
        for p in pngs:
            if os.path.exists(p):
                os.remove(p)
    return out


def render_ai_scene(scene: dict, image: Image.Image) -> str:
    """Згенероване зображення → кліп із повільним наближенням і плашкою."""
    dur = scene["duration"]
    n = int(dur * FPS)
    png, out = _tmp("png"), _tmp("mp4")
    image.convert("RGB").resize((1080, 1920), Image.LANCZOS).save(png)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", png]
    plate_png = None
    if scene.get("plate"):
        plate_png = art.make_plate(scene["plate"].get("kicker", ""), scene["plate"].get("text", ""))
        cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur + 0.1:.2f}", "-i", plate_png]
    parts = [f"[0:v]scale=2160:3840:flags=lanczos,zoompan=z='1+0.12*on/{n}':x='iw/2-(iw/zoom/2)':"
             f"y='ih/2-(ih/zoom/2)':d={n}:s={W}x{H}:fps={FPS},setsar=1,format=yuv420p[ai]"]
    last = "ai"
    if plate_png:
        cmd += ["-i", dim_png()]
        parts.append("[ai][2:v]overlay=0:0:format=auto[dm]")
        parts.append(_plate_chain("dm", 1, dur, "pl"))
        last = "pl"
    cmd += ["-filter_complex", ";".join(parts), "-map", f"[{last}]"]
    cmd += _encode_args(out, False, dur)
    try:
        _run(cmd, "ai")
    finally:
        for p in (png, plate_png):
            if p and os.path.exists(p):
                os.remove(p)
    return out


def render_generated_scene(scene: dict, keep_audio: bool) -> str:
    out = _tmp("mp4")
    art.render_generated(scene["type"], scene, scene["duration"], out)
    return out


# ── Фінальна збірка ──────────────────────────────────────────────────────────

def _rainbow_bar() -> str:
    path = _tmp("png")
    img = Image.new("RGB", (W, 10))
    seg = W / len(art.CHAKRA)
    px = img.load()
    for x in range(W):
        col = art.CHAKRA[min(int(x / seg), len(art.CHAKRA) - 1)]
        for y in range(10):
            px[x, y] = col
    img.save(path)
    return path


def probe_duration(path: str) -> float:
    r = cancel.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def assemble(segments: list, transitions: list, keep_audio: bool, out_path: str,
             voice_path: str = None) -> float:
    """
    segments: шляхи проміжних mp4 (1080×1920, 30fps); transitions[i] — тип
    переходу МІЖ segments[i-1] і segments[i] (для i=0 ігнорується).
    Повертає тривалість фінального відео.
    """
    infos = [probe(p) for p in segments]
    durs = [i["duration"] for i in infos]
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for p in segments:
        cmd += ["-i", p]
    bar = _rainbow_bar()
    cmd += ["-loop", "1", "-framerate", str(FPS), "-i", bar]
    bar_idx = len(segments)

    # у режимі зі звуком сцени без аудіо (вставки, спліт) отримують тишу
    aidx = {}
    if keep_audio:
        extra = 0
        for i, inf in enumerate(infos):
            if inf["has_audio"]:
                aidx[i] = i
            else:
                cmd += ["-f", "lavfi", "-t", f"{inf['duration']:.2f}", "-i", "anullsrc=r=48000:cl=stereo"]
                aidx[i] = bar_idx + 1 + extra
                extra += 1
    parts = [f"[{i}:v]settb=AVTB,fps={FPS},format=yuv420p,setsar=1[v{i}]" for i in range(len(segments))]
    cur, length = "v0", durs[0]
    ad = []
    for i in range(1, len(segments)):
        name, d = TRANSITIONS.get(transitions[i], TRANSITIONS[DEFAULT_TRANSITION])
        d = min(d, durs[i] / 2.2, length / 2.2)
        off = max(0.0, length - d)
        parts.append(f"[{cur}][v{i}]xfade=transition={name}:duration={d:.2f}:offset={off:.3f}[x{i}]")
        cur = f"x{i}"
        length = length + durs[i] - d
        ad.append(d)

    total = length
    if voice_path:
        # озвучка не має обрізатись: якщо відео коротше — тримаємо останній кадр
        total = max(length, probe_duration(voice_path) + 0.4)
        if total > length:
            parts.append(f"[{cur}]tpad=stop_mode=clone:stop_duration={total - length:.2f}[held]")
            cur = "held"
    # зерно + віньєтка; прогрес-бар: веселкова смужка + «шторка», що від'їжджає вправо
    parts.append(f"[{cur}]noise=alls=5:allf=t,vignette=PI/6[g]")
    parts.append(f"[{bar_idx}:v]format=rgba[bar]")
    parts.append(f"color=c=black@0.7:s={W}x10:r={FPS},format=rgba[trk]")
    parts.append("[g][bar]overlay=0:0:shortest=0[gb]")
    parts.append(f"[gb][trk]overlay=x='W*t/{total:.2f}':y=0:eof_action=pass,format=yuv420p[outv]")

    maps = ["-map", "[outv]"]
    if keep_audio:
        for i in range(len(segments)):
            parts.append(f"[{aidx[i]}:a]aresample=48000,asetpts=PTS-STARTPTS[a{i}]")
        acur = "a0"
        for i in range(1, len(segments)):
            parts.append(f"[{acur}][a{i}]acrossfade=d={ad[i - 1]:.2f}:c1=tri:c2=tri[ax{i}]")
            acur = f"ax{i}"
        if voice_path:                       # звук кліпів тихо під озвучкою
            n_in = cmd.count("-i")
            cmd += ["-i", voice_path]
            parts.append(f"[{acur}]volume=0.2[bg];[{n_in}:a]aresample=48000,apad[vo];"
                         "[bg]apad[bgp];[vo][bgp]amix=inputs=2:duration=first:normalize=0[mix]")
            acur = "mix"
        maps += ["-map", f"[{acur}]"]
        audio_enc = ["-c:a", "aac", "-b:a", "160k"]
    elif voice_path:
        n_in = cmd.count("-i")
        cmd += ["-i", voice_path]
        parts.append(f"[{n_in}:a]aresample=48000,aformat=channel_layouts=stereo,apad[vo]")
        maps += ["-map", "[vo]"]
        audio_enc = ["-c:a", "aac", "-b:a", "160k"]
    else:
        cmd += ["-f", "lavfi", "-t", f"{total + 1:.2f}", "-i", "anullsrc=r=48000:cl=stereo"]
        maps += ["-map", f"{bar_idx + 1}:a"]
        audio_enc = ["-c:a", "aac", "-b:a", "96k"]

    cmd += ["-filter_complex", ";".join(parts), *maps,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", *audio_enc,
            "-t", f"{total:.2f}", "-movflags", "+faststart", out_path]
    try:
        _run(cmd, "assemble")
    finally:
        if os.path.exists(bar):
            os.remove(bar)
    return total

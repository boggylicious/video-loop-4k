#!/usr/bin/env python3
"""Video Loop 4K — fill a whole song with 1-4 slowed, seamlessly looped clips.

Each clip is slowed (50% / 75% / 100%), optionally given motion-interpolated
in-between frames (the ffmpeg equivalent of DaVinci's Optical Flow), scaled to
3840x2160 and encoded ONCE. Depending on the chosen loop mode (Seamless
Crossfade, Ping-Pong / Boomerang, Dip to Black, or Cut), a single seamless
cycle is built and cached, then repeated by stream copy until it covers the
song, and the audio is muxed in.
"""
import base64
import hashlib
import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.realpath(__file__))
IS_MAC = sys.platform == "darwin"

W, H = 3840, 2160
MAX_CLIPS = 4
CACHE_DIR = (
    os.path.join(os.path.expanduser("~/Library/Caches"), "video-loop-4k")
    if IS_MAC else
    os.path.join(os.path.expanduser("~/.cache"), "video-loop-4k")
)
# Bump when the per-clip pipeline changes, so old cache files are not reused.
PIPELINE_VERSION = 2
# With an effect, only about this many seconds are rendered with fresh
# scratches/grain; that stretch is then repeated by stream copy.
VINTAGE_SEGMENT = 120
VIDEO_PATTERNS = ["*.mp4", "*.mov", "*.m4v", "*.mkv", "*.avi", "*.webm", "*.mts", "*.MP4", "*.MOV"]
AUDIO_PATTERNS = ["*.wav", "*.WAV", "*.aif", "*.aiff", "*.flac", "*.mp3", "*.m4a"]


def find_tool(name):
    """Locate ffmpeg/ffprobe, including Homebrew paths when launched from Finder on macOS."""
    found = shutil.which(name)
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


FFMPEG = find_tool("ffmpeg") or "ffmpeg"
FFPROBE = find_tool("ffprobe") or "ffprobe"

LOOP_MODES = {
    "crossfade": ("Crossfade seamless (dizolvare invizibilă)", "XFADE"),
    "pingpong":  ("Ping-Pong / Boomerang (înainte → înapoi)", "PING-PONG"),
    "fadeblack": ("Fade prin negru (dip to black)", "FADE BLK"),
    "cut":       ("Tăietură simplă (fără tranziție)", "CUT"),
}
XFADE_DURATIONS = [0.75, 1.0, 1.5, 2.0, 3.0]


# --- ffmpeg helpers ---------------------------------------------------------

def probe(path):
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height,r_frame_rate",
         "-of", "json", path],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    info = {"duration": float(data["format"].get("duration") or 0)}
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and "width" not in info:
            num, _, den = s.get("r_frame_rate", "0/1").partition("/")
            info.update(width=s["width"], height=s["height"],
                        fps=float(num) / float(den or 1) if float(num) else 0)
    return info


def video_encoder():
    encoders = subprocess.run([FFMPEG, "-hide_banner", "-encoders"],
                              capture_output=True, text=True).stdout
    if "libx264" in encoders:
        # Measured on this i5-4670 at 4K with the vintage look: veryfast
        # 3.8 s per second of video, medium 10 s. The bitrate cap keeps grain
        # (which barely compresses) from ballooning the file: ~18 GB/hour max.
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-maxrate", "40M", "-bufsize", "80M"]
    if IS_MAC and "h264_videotoolbox" in encoders:
        return ["-c:v", "h264_videotoolbox", "-b:v", "40M", "-maxrate", "45M"]
    # Fedora's ffmpeg-free ships no x264; openh264 is rate-based and needs a
    # generous bitrate to hold up at 4K.
    return ["-c:v", "libopenh264", "-b:v", "45M", "-maxrate", "45M"]


def _post_scale_chain(speed, smooth, fps, fill):
    chain = []
    if speed != 1.0:
        chain.append(f"setpts=PTS/{speed}")
    if smooth and speed < 1.0:
        chain.append(f"minterpolate=fps={fps}:mi_mode=mci:mc_mode=aobmc"
                     ":me_mode=bidir:vsbmc=1")
    else:
        chain.append(f"fps={fps}")
    if fill:
        chain.append(f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos")
        chain.append(f"crop={W}:{H}")
    else:
        chain.append(f"scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos")
        chain.append(f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2")
    chain += ["setsar=1", "format=yuv420p"]
    return chain


def _clamp_trim(duration, trim_start=0.0, trim_end=0.0):
    """Clamp start/end trim seconds so at least 0.5s of footage remains."""
    ts = max(0.0, float(trim_start or 0.0))
    te = max(0.0, float(trim_end or 0.0))
    max_cut = max(0.0, float(duration) - 0.5)
    if ts + te > max_cut:
        if ts > max_cut:
            ts = max_cut
            te = 0.0
        else:
            te = max(0.0, max_cut - ts)
    eff = max(0.5, float(duration) - ts - te)
    return round(ts, 3), round(te, 3), eff


def clip_filter(info, speed, smooth, fps, fill, trim_start=0.0, trim_end=0.0):
    chain = []
    ts, te, eff = _clamp_trim(info.get("duration", 0.0), trim_start, trim_end)
    if ts > 0.0 or te > 0.0:
        chain.append(f"trim=start={ts:.3f}:duration={eff:.3f},setpts=PTS-STARTPTS")
    if smooth and speed < 1.0 and info.get("height", 0) > 1080:
        # Motion search cost grows with pixels; 1080p is plenty for the
        # vectors, and the result is upscaled to 4K anyway.
        chain.append("scale=-2:1080:flags=lanczos")
    chain += _post_scale_chain(speed, smooth, fps, fill)
    return ",".join(chain)


def clip_pingpong_graph(info, speed, smooth, fps, fill, trim_start=0.0, trim_end=0.0):
    """Build a seamless forward->reverse clip before upscaling to 4K so
    `reverse` buffers at <=1080p (4x less RAM) and trims 1 frame at each end
    of the reversed pass so neither the turnaround nor the loop seam stutters."""
    ts, te, eff = _clamp_trim(info.get("duration", 0.0), trim_start, trim_end)
    trim_prefix = (
        f"trim=start={ts:.3f}:duration={eff:.3f},setpts=PTS-STARTPTS,"
        if (ts > 0.0 or te > 0.0) else ""
    )
    pre = "scale=-2:1080:flags=lanczos," if info.get("height", 0) > 1080 else ""
    post = ",".join(_post_scale_chain(speed, smooth, fps, fill))
    return (
        f"[0:v]{trim_prefix}{pre}split[f][r];"
        "[r]trim=start_frame=1,setpts=PTS-STARTPTS,reverse,"
        "trim=start_frame=1,setpts=PTS-STARTPTS[rb];"
        f"[f][rb]concat=n=2:v=1:a=0,{post}[v]"
    )


def build_seamless_cycle_graph(processed, transition, xfade_dur, fps):
    """Build an ffmpeg filter_complex graph that produces a single seamless
    looping cycle from 1..N processed clips using `xfade`.

    Clip 0 is split at its midpoint: the cycle starts at `mid0`, transitions
    through clip 1..N-1 and back into the first half of clip 0, ending at
    `mid0`. Repeating the resulting file by stream copy joins mid0 -> mid0
    with exact frame continuity and zero visible seam."""
    min_dur = min(d for _, d in processed)
    xf = min(xfade_dur, min_dur * 0.4)
    if xf < 0.1:
        return None, 0.0, 0.0

    k = len(processed)
    dur0 = processed[0][1]
    mid0 = dur0 / 2.0

    parts = [
        "[0:v]split[c0a][c0b]",
        f"[c0b]trim=start={mid0:.6f},setpts=PTS-STARTPTS,fps={fps},settb=AVTB,format=yuv420p[s0]",
        f"[c0a]trim=end={mid0:.6f},setpts=PTS-STARTPTS,fps={fps},settb=AVTB,format=yuv420p[s_last]",
    ]
    seg_labels = ["s0"]
    seg_durs = [dur0 - mid0]

    for i in range(1, k):
        parts.append(
            f"[{i}:v]setpts=PTS-STARTPTS,fps={fps},settb=AVTB,format=yuv420p[s{i}]"
        )
        seg_labels.append(f"s{i}")
        seg_durs.append(processed[i][1])

    seg_labels.append("s_last")
    seg_durs.append(mid0)

    acc = seg_durs[0]
    prev = seg_labels[0]
    for idx in range(1, len(seg_labels)):
        nxt = seg_labels[idx]
        out_lbl = "v" if idx == len(seg_labels) - 1 else f"xf{idx}"
        offset = max(0.0, acc - xf)
        parts.append(
            f"[{prev}][{nxt}]xfade=transition={transition}"
            f":duration={xf:.4f}:offset={offset:.4f}[{out_lbl}]"
        )
        acc = offset + seg_durs[idx]
        prev = out_lbl

    return ";".join(parts), acc, xf


def _sparse(size, fps, cut, label, rate=6):
    """A layer that is 255 on a sparse, random, ever-changing set of pixels."""
    def one(seed, tag):
        return (f"color=c=gray:s={size}:r={rate},format=gray,"
                f"noise=c0s=100:c0f=t+u:all_seed={seed},"
                f"lut=y='if(gte(val\\,{cut})\\,255\\,0)'[{tag}];")
    return (one(11 + len(label), label + "a") + one(97 + len(label), label + "b")
            + f"[{label}a][{label}b]blend=all_mode=multiply,fps={fps}[{label}];")


LUMA_ONLY = ":c1_mode=normal:c1_opacity=1:c2_mode=normal:c2_opacity=1:shortest=1"


def _keep_colour(mode, opacity):
    """Blend only the brightness plane; opacity 1 on the colour planes keeps the
    picture's own colour (an overlay layer's grey chroma would wash it out)."""
    return f"blend=c0_mode={mode}:c0_opacity={min(opacity, 1):.3f}" + LUMA_ONLY


def _flicker(amount):
    """Slow, smooth brightness breathing (never random per frame: that strobes)."""
    return (f"eq=brightness='{0.012 * amount:.4f}*sin(2*PI*t*0.7)"
            f"+{0.008 * amount:.4f}*sin(2*PI*t*1.9)':eval=frame")


def _scratches_and_dust(fps, s, after):
    """Film damage on top of [base]: vertical scratches + dark dust specks."""
    return (
        _sparse(f"{W}x1", fps, 176, "s")
        + f"[s]scale={W}:{H}:flags=neighbor,format=yuv420p[scr];"
        + _sparse("480x270", fps, 177, "d")
        + f"[d]negate,scale={W}:{H}:flags=bicubic,format=yuv420p[dust];"
        f"[base][scr]{_keep_colour('screen', 0.45 * s)}[s1];"
        f"[s1][dust]{_keep_colour('multiply', 0.85 * min(s, 1.2))}{after}"
    )


def fx_film(fps, s):
    """Old colour film: faded warm colour, grain, flicker, vignette, damage."""
    return (f"[0:v]curves=preset=vintage,eq=saturation={1 - 0.25 * s:.2f},"
            f"noise=alls={round(8 * s)}:allf=t+u,vignette=PI/5,{_flicker(s)}[base];"
            + _scratches_and_dust(fps, s, ",format=yuv420p[v]"))


def fx_bw(fps, s):
    """Black-and-white film: contrasty monochrome, heavier grain, damage."""
    return (f"[0:v]hue=s=0,eq=contrast={1 + 0.15 * s:.2f}:gamma=0.95,"
            f"noise=alls={round(11 * s)}:allf=t+u,vignette=PI/4.5,{_flicker(1.3 * s)}[base];"
            + _scratches_and_dust(fps, s, ",format=yuv420p[v]"))


def fx_super8(fps, s):
    """Home-movie Super 8: warm colour, strong vignette, gentle projector
    wobble and a slowly drifting light leak."""
    m = 10 * s  # wobble margin in pixels (4K)
    return (
        f"[0:v]colortemperature=temperature={max(3800, round(6500 - 1100 * s))}:mix=0.7,"
        f"crop=w=iw-{4 * m:.0f}:h=ih-{4 * m:.0f}"
        f":x='{2 * m:.0f}+{m:.1f}*sin(t*1.7)+{0.6 * m:.1f}*sin(t*4.1)'"
        f":y='{2 * m:.0f}+{0.8 * m:.1f}*sin(t*2.3)',"
        f"scale={W}:{H}:flags=bilinear,noise=alls={round(6 * s)}:allf=t+u,"
        f"vignette=PI/{max(3.0, 4.6 - 0.6 * s):.1f},{_flicker(1.4 * s)}[base];"
        f"color=c=black:s=384x216:r={fps},format=gray,"
        "geq=lum='255*exp(-(pow(X-W*(0.5+0.45*sin(T*0.23))\\,2)+pow(Y-H*(0.35+0.25*sin(T*0.17))\\,2))"
        "/(2*pow(W*0.33\\,2)))',"
        f"scale={W}:{H}:flags=bicubic,format=yuv420p[leak];"
        f"[base][leak]{_keep_colour('screen', 0.22 * s)},format=yuv420p[v]"
    )


def fx_vhs(fps, s):
    """VHS tape: low detail, colour bleeding sideways, boosted colour, grain
    and the odd horizontal tracking streak."""
    lw, lh = (1280, 720) if s < 1.2 else (960, 540)
    shift = max(2, round(3 * s))
    return (
        f"[0:v]scale={lw}:{lh}:flags=bilinear,chromashift=cbh={-shift}:crh={shift},"
        f"eq=saturation={1 + 0.25 * s:.2f}:contrast=1.06:gamma=1.04,"
        f"noise=c0s={round(9 * s)}:c0f=t+u,scale={W}:{H}:flags=bicubic[base];"
        + _sparse("270x1", fps, 176, "t", rate=8)
        + f"[t]transpose=1,scale={W}:{H}:flags=neighbor,format=yuv420p[trk];"
        f"[base][trk]{_keep_colour('screen', 0.28 * s)},format=yuv420p[v]"
    )


def fx_tv(fps, s):
    """Old CRT television: snow ("purici"), scanlines, a slow rolling bar."""
    return (
        f"[0:v]eq=saturation={1 - 0.2 * s:.2f}:contrast=1.1,vignette=PI/4,{_flicker(1.6 * s)}[base];"
        f"color=c=gray:s=960x540:r={fps},format=gray,noise=c0s=100:c0f=t+u,"
        f"scale={W}:{H}:flags=neighbor,format=yuv420p[snow];"
        f"color=c=black:s=1x1080:r={fps},format=gray,geq=lum='if(mod(Y\\,2)\\,255\\,150)',"
        f"scale={W}:{H}:flags=neighbor,format=yuv420p[lines];"
        f"color=c=black:s=1x270:r={fps},format=gray,"
        "geq=lum='255*exp(-pow((Y-mod(T*35\\,H+80)+40)/16\\,2))',"
        f"scale={W}:{H}:flags=bicubic,format=yuv420p[roll];"
        f"[base][snow]{_keep_colour('overlay', 0.28 * s)}[t1];"
        f"[t1][lines]{_keep_colour('multiply', 0.55 * s)}[t2];"
        f"[t2][roll]{_keep_colour('screen', 0.14 * s)},format=yuv420p[v]"
    )


def fx_dream(fps, s):
    """Dreamy lo-fi: soft glow, lifted blacks, pastel colour."""
    return (
        "[0:v]split[a][b];"
        f"[b]scale=480:270:flags=bilinear,gblur=sigma={4 + 3 * s:.1f},"
        f"scale={W}:{H}:flags=bicubic[glow];"
        f"[a]curves=all='0/{0.06 * s:.3f} 0.5/0.53 1/0.96',eq=saturation={1 - 0.2 * s:.2f},"
        f"noise=alls={round(4 * s)}:allf=t+u[base];"
        f"[base][glow]{_keep_colour('screen', 0.45 * s)},format=yuv420p[v]"
    )


EFFECTS = {
    "none":   ("Fără efect", None),
    "film":   ("Film vechi (zgârieturi, praf, culori decolorate)", fx_film),
    "bw":     ("Film alb-negru (zgârieturi, grain, contrast)", fx_bw),
    "super8": ("Super 8 nostalgic (cald, tremur de proiector, lumini)", fx_super8),
    "vhs":    ("Casetă VHS (moale, culori decalate, dungi de bandă)", fx_vhs),
    "tv":     ("Televizor vechi (purici, linii, bandă care trece)", fx_tv),
    "dream":  ("Vis / lo-fi (moale, luminos, pastel)", fx_dream),
}
STRENGTHS = {"Ușor": 0.6, "Mediu": 1.0, "Puternic": 1.5}
EFFECT_COST = {"film": 4, "bw": 3.5, "super8": 4.5, "vhs": 2.5, "tv": 3.8, "dream": 3}


def effect_graph(effect, fps, strength=1.0):
    return EFFECTS[effect][1](fps, strength)


def vintage_graph(fps):
    """Kept for compatibility: the original "vintage" look."""
    return fx_film(fps, 1.0)


def cache_size():
    total = 0
    for root, _, files in os.walk(CACHE_DIR):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def cache_path(path, speed, smooth, fps, fill, encoder, pingpong=False,
               trim_start=0.0, trim_end=0.0):
    st = os.stat(path)
    parts = [PIPELINE_VERSION, os.path.abspath(path), st.st_size,
             st.st_mtime, speed, smooth, fps, fill, encoder]
    if pingpong:
        parts.append("pingpong")
    if trim_start > 0.0 or trim_end > 0.0:
        parts.append(["trim", round(trim_start, 3), round(trim_end, 3)])
    key = json.dumps(parts)
    return os.path.join(CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".mp4")


def cycle_cache_path(processed_paths, loop_mode, xfade_dur, fps, encoder):
    key = json.dumps([PIPELINE_VERSION, "cycle", processed_paths,
                      loop_mode, round(xfade_dur, 3), fps, encoder])
    return os.path.join(CACHE_DIR, "cycle_" + hashlib.sha1(key.encode()).hexdigest() + ".mp4")


def run_ffmpeg(args, duration, on_progress, should_stop):
    """Run ffmpeg, reporting 0..1 progress from its -progress output."""
    proc = subprocess.Popen(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostats",
         "-progress", "pipe:1", "-y", *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    for line in proc.stdout:
        if should_stop():
            proc.terminate()
            proc.wait()
            raise Cancelled()
        if line.startswith("out_time_us=") and duration > 0:
            try:
                on_progress(min(1.0, int(line.split("=")[1]) / 1e6 / duration))
            except ValueError:
                pass
    err = proc.stderr.read()
    if proc.wait() != 0:
        raise RuntimeError(err.strip() or f"ffmpeg exited with {proc.returncode}")


class Cancelled(Exception):
    pass


def render(audio, clips, speed, smooth, fps, fill, out, log, progress,
           should_stop=lambda: False, vintage=False, effect=None, strength=1.0,
           loop_mode="cut", xfade_dur=1.5, trims=None):
    """The whole job. `progress` gets 0..1 overall, `log` gets text lines.

    `effect` is a key of EFFECTS ("none", "film", "vhs", ...); `vintage=True`
    is the old way of asking for "film" and still works.
    `loop_mode` is one of LOOP_MODES ("crossfade", "pingpong", "fadeblack", "cut").
    `trims` is an optional list of (trim_start_sec, trim_end_sec) per clip."""
    effect = effect or ("film" if vintage else "none")
    has_fx = effect != "none"
    fx_label = EFFECTS[effect][0].split(" (")[0]
    is_pingpong = loop_mode == "pingpong"
    needs_cycle = loop_mode in ("crossfade", "fadeblack")
    smooth_active = smooth and speed < 1.0

    os.makedirs(CACHE_DIR, exist_ok=True)
    song = probe(audio)["duration"]
    if song <= 0:
        raise RuntimeError("Nu pot citi durata fișierului audio.")
    infos = [probe(c) for c in clips]
    clip_trims = [
        _clamp_trim(i["duration"], *(trims[idx] if trims and idx < len(trims) else (0.0, 0.0)))
        for idx, i in enumerate(infos)
    ]
    enc = video_encoder()

    pp_mult = 2.0 if is_pingpong else 1.0
    weights = [eff * pp_mult / speed * (12 if smooth_active else 3) for _, _, eff in clip_trims]
    cycle_weight = (sum(eff for _, _, eff in clip_trims) / speed * 2.5) if needs_cycle else 0.0
    if needs_cycle:
        weights.append(cycle_weight)
    weights.append(min(song, VINTAGE_SEGMENT * 1.5) * EFFECT_COST.get(effect, 4) if has_fx
                   else max(1.0, sum(weights) * 0.03))
    total = sum(weights)
    done = 0.0

    processed = []
    for n, (clip, info, (ts, te, eff_dur)) in enumerate(zip(clips, infos, clip_trims), 1):
        target = cache_path(
            clip, speed, smooth_active, fps, fill, enc,
            pingpong=is_pingpong, trim_start=ts, trim_end=te,
        )
        name = os.path.basename(clip)
        trim_note = ""
        if ts > 0.0 or te > 0.0:
            bits = []
            if ts > 0.0:
                bits.append(f"+{ts:g}s")
            if te > 0.0:
                bits.append(f"-{te:g}s")
            trim_note = f" [trim {' / '.join(bits)}]"
        if os.path.exists(target):
            log(f"[{n}/{len(clips)}] {name}{trim_note}: din cache" + (" (ping-pong)" if is_pingpong else ""))
        else:
            steps = []
            if ts > 0.0 or te > 0.0:
                steps.append(f"trim {eff_dur:.1f}s")
            if is_pingpong:
                steps.append("ping-pong")
            if speed < 1.0:
                steps.append(f"încetinesc {int(round(speed * 100))}%")
            if smooth_active:
                steps.append("optical flow")
            steps.append("4K")
            log(f"[{n}/{len(clips)}] {name}: " + " + ".join(steps) + "…")
            tmp = target + ".part.mp4"
            base = done
            try:
                if is_pingpong:
                    ff_args = [
                        "-i", clip, "-an",
                        "-filter_complex", clip_pingpong_graph(info, speed, smooth_active, fps, fill, ts, te),
                        "-map", "[v]", "-r", str(fps), *enc,
                        "-g", str(int(round(fps * 2))), tmp,
                    ]
                else:
                    ff_args = [
                        "-i", clip, "-an",
                        "-vf", clip_filter(info, speed, smooth_active, fps, fill, ts, te),
                        "-r", str(fps), *enc,
                        "-g", str(int(round(fps * 2))), tmp,
                    ]
                run_ffmpeg(
                    ff_args,
                    eff_dur * pp_mult / speed,
                    lambda p: progress((base + p * weights[n - 1]) / total),
                    should_stop,
                )
            except BaseException:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise
            os.replace(tmp, target)
        done += weights[n - 1]
        progress(done / total)
        processed.append((target, probe(target)["duration"]))

    # Optional seamless cycle build (crossfade / fadeblack), cached once.
    if needs_cycle:
        transition = "fade" if loop_mode == "crossfade" else "fadeblack"
        graph, expected_dur, actual_xf = build_seamless_cycle_graph(
            processed, transition, xfade_dur, fps
        )
        if graph:
            cyc_target = cycle_cache_path(
                [p for p, _ in processed], loop_mode, actual_xf, fps, enc
            )
            if os.path.exists(cyc_target):
                log(f"Ciclu seamless ({LOOP_MODES[loop_mode][1]} {actual_xf:.2g}s): din cache")
            else:
                log(f"Construiesc ciclu seamless ({LOOP_MODES[loop_mode][1]} {actual_xf:.2g}s, "
                    f"{expected_dur:.1f}s)…")
                tmp_cyc = cyc_target + ".part.mp4"
                base = done
                in_args = []
                for p, _ in processed:
                    in_args += ["-i", p]
                try:
                    run_ffmpeg(
                        [*in_args, "-an", "-filter_complex", graph,
                         "-map", "[v]", "-r", str(fps), *enc,
                         "-g", str(int(round(fps * 2))), tmp_cyc],
                        expected_dur,
                        lambda p: progress((base + p * cycle_weight) / total),
                        should_stop,
                    )
                except BaseException:
                    if os.path.exists(tmp_cyc):
                        os.remove(tmp_cyc)
                    raise
                os.replace(tmp_cyc, cyc_target)
            processed = [(cyc_target, probe(cyc_target)["duration"])]
        else:
            log("Clip prea scurt pentru crossfade — continui fără tranziție.")
        done += cycle_weight
        progress(done / total)

    def covering(items, length):
        """Paths from `items` ([(path, dur)]) in order, repeated to cover length."""
        seq, covered = [], 0.0
        while covered < length:
            for path, dur in items:
                seq.append(path)
                covered += dur
                if covered >= length:
                    break
        return seq

    temps = []

    def write_list(paths):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as lst:
            for path in paths:
                lst.write("file '" + path.replace("'", "'\\''") + "'\n")
        temps.append(lst.name)
        return lst.name

    base = done
    final_weight = weights[-1]
    tmp_out = out + ".part.mp4"
    try:
        cycle = sum(d for _, d in processed)
        if has_fx and song > VINTAGE_SEGMENT * 1.5:
            cycles = max(1, round(VINTAGE_SEGMENT / cycle))
            seg_len = cycles * cycle
            log(f"Efect „{fx_label}”: randez {seg_len:.0f}s, apoi le repet"
                f" până la {song:.0f}s…")
            seg = os.path.join(CACHE_DIR, f".efect-{os.getpid()}.mp4")
            temps.append(seg)
            run_ffmpeg(
                ["-f", "concat", "-safe", "0",
                 "-i", write_list([p for p, _ in processed] * cycles),
                 "-filter_complex", effect_graph(effect, fps, strength), "-map", "[v]", *enc,
                 "-g", str(int(round(fps * 2))), "-t", f"{seg_len:.3f}", seg],
                seg_len,
                lambda p: progress((base + p * final_weight * 0.97) / total),
                should_stop,
            )
            video_in = write_list(covering([(seg, probe(seg)["duration"])], song))
            video_opts = ["-map", "0:v:0", "-c:v", "copy"]
            mux_len = song
        else:
            sequence = covering(processed, song)
            log(f"Piesa are {song:.1f}s → {len(sequence)} bucăți de ciclu, apoi export"
                + (f" cu efect „{fx_label}”…" if has_fx else "…"))
            video_in = write_list(sequence)
            video_opts = (["-filter_complex", effect_graph(effect, fps, strength), "-map", "[v]", *enc,
                           "-g", str(int(round(fps * 2)))]
                          if has_fx else ["-map", "0:v:0", "-c:v", "copy"])
            mux_len = song
        base = done + (final_weight * 0.97 if has_fx and song > VINTAGE_SEGMENT * 1.5 else 0)
        rest = total - base
        run_ffmpeg(
            ["-f", "concat", "-safe", "0", "-i", video_in, "-i", audio,
             *video_opts, "-map", "1:a:0",
             "-c:a", "aac", "-b:a", "320k", "-t", f"{mux_len:.3f}",
             "-movflags", "+faststart", tmp_out],
            mux_len,
            lambda p: progress((base + p * rest) / total),
            should_stop,
        )
        os.replace(tmp_out, out)
    finally:
        for path in temps + [tmp_out]:
            if os.path.exists(path):
                os.remove(path)
    progress(1.0)
    log(f"Gata: {out}")


def fmt(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


# --- Cross-Platform Hardware Studio GUI (Linux GTK3+WebKit2 / macOS pywebview)

class UIController:
    """Shared state & workflow controller for both Linux (GTK3+WebKit2GTK)
    and macOS (pywebview / native WKWebView) backends."""

    def __init__(self, backend):
        self.b = backend
        self.ui_ready = False
        self.audio = None  # {"path", "name", "duration"}
        self.clips = []    # [{"path", "name", "duration", "width", "height", "fps"}]
        self.opts = {
            "speed_pct": 50,
            "smooth": True,
            "fill": True,
            "fps_choice": "auto",
            "loop_mode": "crossfade",
            "xfade_dur": 1.5,
            "effect": "none",
            "strength": "Mediu",
        }
        self.running = False
        self.stop_flag = False
        self.last_log = ""

    def js_eval(self, script):
        if self.ui_ready:
            self.b.js_eval(script)

    def _resolved_fps(self):
        choice = self.opts["fps_choice"]
        if choice.isdigit():
            return int(choice)
        return round(self.clips[0]["fps"], 3) if self.clips and self.clips[0]["fps"] else 25

    def _state_payload(self):
        speed = self.opts["speed_pct"] / 100.0
        fps = self._resolved_fps()
        smooth_on = self.opts["smooth"] and speed < 1.0
        lmode = self.opts["loop_mode"]
        xf = self.opts["xfade_dur"]
        uses_xf = lmode in ("crossfade", "fadeblack")
        fx_key = self.opts["effect"]

        loop_tag = f"{LOOP_MODES[lmode][1]} {xf:g}s" if uses_xf else LOOP_MODES[lmode][1]
        spd_tag = f"{self.opts['speed_pct']}%" + (" · FLOW" if smooth_on else "")
        fx_tag = "NONE" if fx_key == "none" else f"{fx_key.upper()} ({self.opts['strength'][:3].upper()})"

        if self.running:
            title = "RENDERING · 4K UHD"
            sub = self.last_log or "Procesare ffmpeg…"
        elif self.audio and self.clips:
            title = f"READY · {self.audio['name']}"
            sub = f"{len(self.clips)} CLIP(URI) · {fmt(self.audio['duration'])} AUDIO · {fps:g} FPS"
        elif self.clips:
            title = "READY · ALEGE PIESA AUDIO"
            sub = f"{len(self.clips)} CLIP(URI) ÎNCĂRCATE · 3840×2160 UHD"
        else:
            title = "STANDBY · ADAUGĂ CLIPURI & AUDIO"
            sub = "3840×2160 UHD · SEAMLESS LOOP ENGINE"

        if not self.clips:
            summary = "Adaugă cel puțin un clip video și o piesă audio."
        else:
            eff_durs = [
                _clamp_trim(c["duration"], c.get("trim_start", 0.0), c.get("trim_end", 0.0))[2]
                for c in self.clips
            ]
            pp_mult = 2.0 if lmode == "pingpong" else 1.0
            raw_loop = sum(eff_durs) * pp_mult / speed
            if uses_xf:
                min_d = min(eff_durs) / speed
                eff_xf = min(xf, min_d * 0.4)
                loop = max(0.5, raw_loop - len(self.clips) * eff_xf)
            else:
                loop = raw_loop
            work = raw_loop * (12 if smooth_on else 3) + (raw_loop * 2.5 if uses_xf else 0)
            line1 = (f"Ciclu loop ({html.escape(loop_tag)}): <b>{fmt(loop)}</b> · "
                     f"Procesare inițială: ~{fmt(work)} (apoi din cache)")
            extras = []
            if self.audio and fx_key != "none":
                fx_est = min(self.audio["duration"], VINTAGE_SEGMENT * 1.5) * EFFECT_COST.get(fx_key, 4)
                extras.append(f"Efect: ~{fmt(fx_est)}")
            if self.audio:
                extras.append(f"Repetare: ~{self.audio['duration'] / loop:.1f}× pentru {fmt(self.audio['duration'])}")
            summary = line1 + ("<br>" + " · ".join(extras) if extras else "")

        return {
            "audio": self.audio,
            "clips": self.clips,
            **self.opts,
            "running": self.running,
            "cache_gb": f"{cache_size() / 1e9:.2f} GB",
            "cache_dir": CACHE_DIR,
            "summary_html": summary,
            "oled": {
                "title": title, "sub": sub,
                "loop_tag": loop_tag, "spd_tag": spd_tag, "fx_tag": fx_tag,
            },
        }

    def push_state(self):
        self.js_eval(f"window.onState({json.dumps(self._state_payload())});")

    def push_log(self, line, is_err=False, clear=False):
        if line:
            self.last_log = line
        self.js_eval(f"window.onLog({json.dumps(line)}, {json.dumps(is_err)}, {json.dumps(clear)});")

    def notice(self, title, msg, confirm_cmd=None):
        self.js_eval(
            f"window.onNotice({json.dumps(title)}, {json.dumps(msg)}, {json.dumps(confirm_cmd)});"
        )

    def handle_msg(self, raw):
        try:
            msg = json.loads(raw)
        except Exception:
            return
        cmd = msg.get("cmd")

        if cmd == "ready":
            self.ui_ready = True
            meta = {
                "loop_modes": [[k, v[0]] for k, v in LOOP_MODES.items()],
                "xfade_durations": XFADE_DURATIONS,
                "effects": [[k, v[0]] for k, v in EFFECTS.items()],
                "strengths": list(STRENGTHS.keys()),
            }
            self.js_eval(f"window.onInit({json.dumps(meta)}, {json.dumps(self._state_payload())});")
            return

        if cmd == "set":
            key, val = msg.get("key"), msg.get("val")
            if key in self.opts:
                self.opts[key] = val
                self.push_state()
            return

        if cmd == "pick_audio":
            self.pick_audio()
        elif cmd == "add_clips":
            self.add_clips()
        elif cmd == "remove_clip":
            idx = int(msg.get("index", -1))
            if 0 <= idx < len(self.clips):
                self.clips.pop(idx)
                self.push_state()
        elif cmd == "move_clip":
            idx = int(msg.get("index", -1))
            delta = int(msg.get("delta", 0))
            dest = idx + delta
            if 0 <= idx < len(self.clips) and 0 <= dest < len(self.clips):
                item = self.clips.pop(idx)
                self.clips.insert(dest, item)
                self.push_state()
        elif cmd == "set_clip_trim":
            idx = int(msg.get("index", -1))
            if 0 <= idx < len(self.clips):
                c = self.clips[idx]
                ts, te, eff = _clamp_trim(
                    c["duration"],
                    msg.get("trim_start", c.get("trim_start", 0.0)),
                    msg.get("trim_end", c.get("trim_end", 0.0)),
                )
                c["trim_start"] = ts
                c["trim_end"] = te
                c["eff_duration"] = eff
                self.push_state()
        elif cmd == "clear_cache":
            if self.running:
                self.notice("Cache", "Așteaptă să termine exportul.")
            else:
                self.notice(
                    "Golește cache-ul?",
                    f"Șterg tot din {CACHE_DIR}?\nExporturile tale nu sunt atinse; doar"
                    " clipurile procesate, care se refac la nevoie.",
                    confirm_cmd="do_clear_cache",
                )
        elif cmd == "do_clear_cache":
            if not self.running:
                shutil.rmtree(CACHE_DIR, ignore_errors=True)
                self.push_state()
        elif cmd == "preview":
            self.preview()
        elif cmd == "export":
            self.start_export()
        elif cmd == "stop":
            self.stop_flag = True

    def pick_audio(self):
        path = self.b.pick_audio_dialog()
        if not path:
            return
        try:
            dur = probe(path)["duration"]
        except Exception:
            self.notice("Audio", "Nu pot citi fișierul ales.")
            return
        self.audio = {"path": path, "name": os.path.basename(path), "duration": dur}
        self.push_state()

    def add_clips(self):
        room = MAX_CLIPS - len(self.clips)
        if room <= 0:
            self.notice("Clipuri", f"Maxim {MAX_CLIPS} clipuri.")
            return
        paths = self.b.pick_clips_dialog() or []
        for path in paths[:room]:
            try:
                info = probe(path)
                if "width" not in info:
                    raise ValueError
            except Exception:
                self.notice("Clip", f"Nu pot citi: {os.path.basename(path)}")
                continue
            self.clips.append({
                "path": path, "name": os.path.basename(path),
                "duration": info["duration"], "eff_duration": info["duration"],
                "trim_start": 0.0, "trim_end": 0.0,
                "width": info["width"], "height": info["height"], "fps": info["fps"],
            })
        if len(paths) > room:
            self.notice("Clipuri", f"Am păstrat doar primele {room} (maxim {MAX_CLIPS}).")
        self.push_state()

    def preview(self):
        if not self.clips:
            self.notice("Previzualizare", "Adaugă întâi un clip video.")
            return
        clip = self.clips[0]
        key = self.opts["effect"]
        fill = self.opts["fill"]
        strength = STRENGTHS[self.opts["strength"]]
        title = EFFECTS[key][0].split(" (")[0]
        self.push_log(f"Generez previzualizare 4K ({title})…")

        def work():
            fit = (f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H}"
                   if fill else
                   f"scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,"
                   f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2")
            pre = f"[0:v]{fit},setsar=1,format=yuv420p"
            if key == "none":
                graph = pre + ",scale=1280:-2[o]"
            else:
                fx = effect_graph(key, 25, strength)
                graph = pre + "[pre];" + fx.replace("[0:v]", "[pre]", 1) + ";[v]scale=1280:-2[o]"
            out = os.path.join(tempfile.gettempdir(), f"video-loop-4k-preview-{os.getpid()}.png")
            ts, _, eff = _clamp_trim(clip["duration"], clip.get("trim_start", 0.0), clip.get("trim_end", 0.0))
            at = f"{ts + min(1.5, max(0.0, eff / 2)):.2f}"
            try:
                r = subprocess.run(
                    [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                     "-ss", at, "-i", clip["path"], "-filter_complex", graph,
                     "-map", "[o]", "-frames:v", "1", out],
                    capture_output=True, text=True, timeout=120,
                )
                if r.returncode or not os.path.exists(out):
                    err = r.stderr.strip()[-400:] or "eroare necunoscută"
                    self.b.run_on_main(lambda: self.notice(
                        "Previzualizare", f"Nu am putut face previzualizarea:\n{err}"
                    ))
                    return
                with open(out, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode("ascii")
                url = "data:image/png;base64," + b64
                self.b.run_on_main(lambda: self.js_eval(
                    f"window.onPreview({json.dumps(title)}, {json.dumps(url)});"
                ))
            finally:
                if os.path.exists(out):
                    try:
                        os.remove(out)
                    except OSError:
                        pass

        threading.Thread(target=work, daemon=True).start()

    def start_export(self):
        if self.running:
            return
        if not self.audio:
            self.notice("Lipsește", "Alege întâi piesa audio.")
            return
        if not self.clips:
            self.notice("Lipsește", "Adaugă cel puțin un clip video.")
            return
        suggested = os.path.splitext(self.audio["path"])[0] + "_4k.mp4"
        out = self.b.save_video_dialog(suggested)
        if not out:
            return
        if not out.lower().endswith(".mp4"):
            out += ".mp4"

        job = dict(
            audio=self.audio["path"],
            clips=[c["path"] for c in self.clips],
            trims=[(c.get("trim_start", 0.0), c.get("trim_end", 0.0)) for c in self.clips],
            speed=self.opts["speed_pct"] / 100.0,
            smooth=self.opts["smooth"],
            fps=self._resolved_fps(),
            fill=self.opts["fill"],
            out=out,
            effect=self.opts["effect"],
            strength=STRENGTHS[self.opts["strength"]],
            loop_mode=self.opts["loop_mode"],
            xfade_dur=self.opts["xfade_dur"],
        )
        self.running = True
        self.stop_flag = False
        self.push_log("", clear=True)
        self.js_eval("window.onProgress(0);")
        self.push_state()

        def worker():
            def on_log(line):
                def _ui():
                    self.push_log(line)
                    self.push_state()
                self.b.run_on_main(_ui)

            def on_prog(p):
                self.b.run_on_main(lambda: self.js_eval(f"window.onProgress({float(p):.4f});"))

            try:
                render(**job, log=on_log, progress=on_prog,
                       should_stop=lambda: self.stop_flag)
                def _ok():
                    self.running = False
                    self.js_eval("window.onProgress(1);")
                    self.push_state()
                    self.notice("Export finalizat", f"Video salvat:\n{out}")
                self.b.run_on_main(_ok)
            except Cancelled:
                def _cancel():
                    self.running = False
                    self.js_eval("window.onProgress(0);")
                    self.push_log("Oprit.", is_err=True)
                    self.push_state()
                self.b.run_on_main(_cancel)
            except Exception as exc:
                err = str(exc)
                def _fail():
                    self.running = False
                    self.js_eval("window.onProgress(0);")
                    self.push_log("EROARE: " + err, is_err=True)
                    self.push_state()
                self.b.run_on_main(_fail)

        threading.Thread(target=worker, daemon=True).start()


def run_gui_gtk():
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import Gtk, Gdk, GLib, WebKit2

    class GtkBackend(Gtk.Window):
        def __init__(self):
            super().__init__(title="Video Loop 4K · Studio Console")
            self.set_default_size(1020, 640)
            self.set_size_request(880, 560)
            icon_path = os.path.join(HERE, "icon.png")
            if os.path.exists(icon_path):
                try:
                    self.set_icon_from_file(icon_path)
                except Exception:
                    pass
            self.ctrl = UIController(self)
            self.connect("destroy", self._on_destroy)

            ucm = WebKit2.UserContentManager()
            ucm.register_script_message_handler("vloop")
            ucm.connect("script-message-received::vloop",
                        lambda _u, res: self.ctrl.handle_msg(res.get_js_value().to_string()))

            self.wv = WebKit2.WebView.new_with_user_content_manager(ucm)
            self.wv.connect("context-menu", lambda *a: True)
            self.wv.set_background_color(Gdk.RGBA(0.07, 0.08, 0.09, 1.0))

            ui_path = os.path.join(HERE, "ui.html")
            self.wv.load_uri(GLib.filename_to_uri(ui_path, None))
            self.add(self.wv)

        def _on_destroy(self, *_):
            self.ctrl.stop_flag = True
            Gtk.main_quit()

        def js_eval(self, script):
            self.wv.evaluate_javascript(script, -1, None, None, None, None, None)

        def run_on_main(self, fn):
            GLib.idle_add(lambda: (fn(), False)[1])

        def _make_filter(self, name, patterns):
            flt = Gtk.FileFilter()
            flt.set_name(name)
            for pat in patterns:
                flt.add_pattern(pat)
            return flt

        def pick_audio_dialog(self):
            dlg = Gtk.FileChooserDialog(
                title="Alege piesa audio", parent=self,
                action=Gtk.FileChooserAction.OPEN,
                buttons=(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                         Gtk.STOCK_OPEN, Gtk.ResponseType.OK),
            )
            music_dir = os.path.expanduser("~/Music")
            if os.path.isdir(music_dir):
                dlg.set_current_folder(music_dir)
            dlg.add_filter(self._make_filter("Audio (WAV, FLAC, MP3, M4A)", AUDIO_PATTERNS))
            path = dlg.get_filename() if dlg.run() == Gtk.ResponseType.OK else None
            dlg.destroy()
            return path

        def pick_clips_dialog(self):
            dlg = Gtk.FileChooserDialog(
                title="Alege clipuri video", parent=self,
                action=Gtk.FileChooserAction.OPEN,
                buttons=(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                         Gtk.STOCK_OPEN, Gtk.ResponseType.OK),
            )
            dlg.set_select_multiple(True)
            vid_dir = os.path.expanduser("~/Videos")
            if os.path.isdir(vid_dir):
                dlg.set_current_folder(vid_dir)
            dlg.add_filter(self._make_filter("Video (MP4, MOV, MKV…)", VIDEO_PATTERNS))
            paths = dlg.get_filenames() if dlg.run() == Gtk.ResponseType.OK else []
            dlg.destroy()
            return paths

        def save_video_dialog(self, suggested):
            dlg = Gtk.FileChooserDialog(
                title="Salvează video 4K", parent=self,
                action=Gtk.FileChooserAction.SAVE,
                buttons=(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                         Gtk.STOCK_SAVE, Gtk.ResponseType.OK),
            )
            dlg.set_do_overwrite_confirmation(True)
            dlg.set_current_folder(os.path.dirname(suggested))
            dlg.set_current_name(os.path.basename(suggested))
            dlg.add_filter(self._make_filter("MP4 (*.mp4)", ["*.mp4"]))
            out = dlg.get_filename() if dlg.run() == Gtk.ResponseType.OK else None
            dlg.destroy()
            return out

    win = GtkBackend()
    win.show_all()
    Gtk.main()


def run_gui_macos():
    try:
        import webview
    except ImportError:
        sys.exit(
            "pywebview lipsește pe macOS.\n"
            "Rulează ./install-mac.sh sau: pip3 install pywebview"
        )

    open_dlg = getattr(getattr(webview, "FileDialog", None), "OPEN", None) or webview.OPEN_DIALOG
    save_dlg = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or webview.SAVE_DIALOG

    class MacBackend:
        def __init__(self):
            self.window = None
            self.ctrl = UIController(self)

        def js_eval(self, script):
            if self.window is not None:
                self.window.evaluate_js(script)

        def run_on_main(self, fn):
            # pywebview's evaluate_js is thread-safe on Cocoa WKWebView
            fn()

        def pick_audio_dialog(self):
            music_dir = os.path.expanduser("~/Music")
            res = self.window.create_file_dialog(
                open_dlg,
                directory=music_dir if os.path.isdir(music_dir) else os.path.expanduser("~"),
                allow_multiple=False,
                file_types=(f"Audio ({';'.join(AUDIO_PATTERNS)})", "All files (*.*)"),
            )
            return res[0] if res else None

        def pick_clips_dialog(self):
            vid_dir = os.path.expanduser("~/Movies")
            res = self.window.create_file_dialog(
                open_dlg,
                directory=vid_dir if os.path.isdir(vid_dir) else os.path.expanduser("~"),
                allow_multiple=True,
                file_types=(f"Video ({';'.join(VIDEO_PATTERNS)})", "All files (*.*)"),
            )
            return list(res) if res else []

        def save_video_dialog(self, suggested):
            res = self.window.create_file_dialog(
                save_dlg,
                directory=os.path.dirname(suggested),
                save_filename=os.path.basename(suggested),
                file_types=("MP4 Video (*.mp4)",),
            )
            if isinstance(res, (list, tuple)):
                return res[0] if res else None
            return res or None

    backend = MacBackend()

    class JsApi:
        def dispatch(self, payload):
            backend.ctrl.handle_msg(payload)

    def _apply_mac_dock_icon():
        try:
            import AppKit
            from PyObjCTools import AppHelper
            icon_candidates = [
                os.path.join(HERE, "AppIcon.icns"),
                os.path.join(HERE, "AppIcon.png"),
                os.path.abspath(os.path.join(HERE, "..", "Resources", "AppIcon.icns")),
            ]
            icon_path = next((p for p in icon_candidates if os.path.isfile(p)), None)
            if icon_path:
                def _set():
                    img = AppKit.NSImage.alloc().initWithContentsOfFile_(icon_path)
                    if img:
                        AppKit.NSApplication.sharedApplication().setApplicationIconImage_(img)
                AppHelper.callAfter(_set)
        except Exception:
            pass

    ui_path = os.path.join(HERE, "ui.html")
    win = webview.create_window(
        "Video Loop 4K · Studio Console",
        url=ui_path,
        js_api=JsApi(),
        width=1020,
        height=640,
        min_size=(880, 560),
        background_color="#111316",
    )
    backend.window = win
    win.events.closed += lambda: setattr(backend.ctrl, "stop_flag", True)
    webview.start(_apply_mac_dock_icon)


def run_gui():
    if IS_MAC:
        run_gui_macos()
    else:
        run_gui_gtk()


def main():
    for tool in ("ffmpeg", "ffprobe"):
        if not find_tool(tool):
            sys.exit(f"{tool} lipsește (pe macOS: brew install ffmpeg)")
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        # video-loop-4k --cli SONG SPEED SMOOTH(0/1) EFECT[:INTENSITATE] FPS OUT CLIP…
        # Optional env: LOOP_MODE=crossfade|pingpong|fadeblack|cut XFADE_DUR=1.5
        _, _, audio, speed, smooth, fxarg, fps, out, *clips = sys.argv
        fxkey, _, fxs = fxarg.partition(":")
        fxkey = {"0": "none", "1": "film"}.get(fxkey, fxkey)
        render(audio, clips, float(speed), smooth == "1", float(fps), True, out,
               log=print, progress=lambda p: None, effect=fxkey,
               strength=float(fxs) if fxs else 1.0,
               loop_mode=os.environ.get("LOOP_MODE", "cut"),
               xfade_dur=float(os.environ.get("XFADE_DUR", "1.5")))
        return
    run_gui()


if __name__ == "__main__":
    main()

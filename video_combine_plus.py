import json
import os
import struct
import subprocess
import tempfile
import shutil
from collections.abc import Mapping
import numpy as np
import folder_paths

try:
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False


def get_ffmpeg():
    for cmd in ("ffmpeg", "ffmpeg.exe"):
        try:
            r = subprocess.run([cmd, "-version"], capture_output=True, timeout=5)
            if r.returncode == 0:
                return cmd
        except Exception:
            pass
    return None

FFMPEG = get_ffmpeg()

SUPPORTED_FORMATS = ["mp4", "webm", "mov", "avi", "gif"]


def write_wav(path, waveform, sample_rate):
    """
    Write a WAV file from a waveform tensor.

    waveform: torch.Tensor or np.ndarray, shape (channels, samples) or (samples,)
              Values expected in [-1.0, 1.0] float range.
    sample_rate: int
    """
    if hasattr(waveform, "cpu"):
        waveform = waveform.cpu().numpy()
    else:
        waveform = np.asarray(waveform, dtype=np.float32)

    if waveform.ndim == 1:
        waveform = waveform[np.newaxis, :]

    num_channels = waveform.shape[0]

    interleaved = waveform.T.astype(np.float32)
    pcm_int16   = (interleaved * 32767).clip(-32768, 32767).astype(np.int16)
    raw_bytes   = pcm_int16.tobytes()

    bits_per_sample = 16
    byte_rate       = sample_rate * num_channels * bits_per_sample // 8
    block_align     = num_channels * bits_per_sample // 8
    data_size       = len(raw_bytes)
    riff_size       = 36 + data_size

    with open(path, "wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", riff_size))
        f.write(b"WAVE")
        f.write(b"fmt ")
        f.write(struct.pack("<I", 16))
        f.write(struct.pack("<H", 1))
        f.write(struct.pack("<H", num_channels))
        f.write(struct.pack("<I", sample_rate))
        f.write(struct.pack("<I", byte_rate))
        f.write(struct.pack("<H", block_align))
        f.write(struct.pack("<H", bits_per_sample))
        f.write(b"data")
        f.write(struct.pack("<I", data_size))
        f.write(raw_bytes)


def extract_audio_to_wav(audio, tmp_dir):
    if audio is None:
        return None

    if isinstance(audio, (str, bytes, os.PathLike)):
        p = str(audio)
        if os.path.isfile(p):
            return p
        return None

    if isinstance(audio, Mapping):
        if "path" in audio and isinstance(audio["path"], str):
            p = audio["path"]
            if os.path.isfile(p):
                return p

        if "waveform" in audio and "sample_rate" in audio:
            waveform    = audio["waveform"]
            sample_rate = int(audio["sample_rate"])

            if hasattr(waveform, "ndim"):
                if waveform.ndim == 3:
                    waveform = waveform[0]
            elif hasattr(waveform, "cpu"):
                waveform = waveform.cpu()
                if waveform.ndim == 3:
                    waveform = waveform[0]

            wav_path = os.path.join(tmp_dir, "audio_input.wav")
            write_wav(wav_path, waveform, sample_rate)
            return wav_path

    return None


def _encoder_args(encoder):
    """
    Return codec-only CLI args for a given GPU encoder.
    Uses conservative presets compatible with all driver/SDK versions.
    Pixel-format filter is added separately by the caller.
    """
    if encoder == "h264_nvenc":
        # -preset medium + -rc:v vbr_hq works on all NVENC SDK versions (4+).
        # Avoid p-presets (p1-p7): require NVENC SDK 11+ / driver 471+.
        return ["-c:v", encoder, "-preset", "medium",
                "-rc:v", "vbr_hq", "-cq:v", "19", "-b:v", "0"]
    elif encoder == "h264_amf":
        return ["-c:v", encoder, "-quality", "balanced",
                "-rc", "cqp", "-qp_i", "19", "-qp_p", "21"]
    elif encoder == "h264_qsv":
        return ["-c:v", encoder, "-preset", "medium",
                "-global_quality", "19", "-look_ahead", "1"]
    elif encoder == "h264_videotoolbox":
        return ["-c:v", encoder, "-q:v", "50"]
    return None


def _gpu_candidates():
    """Return GPU encoder names compiled into this ffmpeg build, in priority order."""
    if not FFMPEG:
        return []
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=10)
        compiled = r.stdout
    except Exception:
        return []
    order = ["h264_nvenc", "h264_amf", "h264_qsv", "h264_videotoolbox"]
    return [e for e in order if e in compiled]


# Lazy GPU state — set on first real encode attempt, not at startup
_GPU_ENCODER = None          # confirmed working encoder, or "libx264"
_GPU_REMAINING = None        # candidates not yet tried (None = not initialised)


def _get_encoder():
    """Return the cached encoder name, or None if discovery hasn't run yet."""
    return _GPU_ENCODER


def _send_progress(node_id, value, max_value, text=""):
    """Send a progress update to the ComfyUI frontend via PromptServer."""
    try:
        from server import PromptServer
        PromptServer.instance.send_sync("vcp_progress", {
            "node": str(node_id),
            "value": value,
            "max": max_value,
            "text": text,
        })
    except Exception:
        pass




def frames_to_video(frames, fps, output_path, audio_path=None, volume=1.0, fmt="mp4",
                    pingpong=False, node_id=None):
    if not FFMPEG:
        raise RuntimeError("ffmpeg not found. Install ffmpeg and make sure it is on your PATH.")
    if not PIL_AVAILABLE:
        raise RuntimeError("Pillow is required. Run: pip install Pillow")

    # ── Build frame list (apply pingpong if needed) ───────────────────────────
    if hasattr(frames, "cpu"):
        frames_np = frames.cpu().numpy()
    else:
        frames_np = np.asarray(frames)

    total_frames = len(frames_np)

    if pingpong and total_frames > 2:
        frames_np = np.concatenate(
            [frames_np, frames_np[-2:0:-1]], axis=0
        )

    total_encode_frames = len(frames_np)

    # ── Lazy GPU encoder discovery + encode with automatic fallback ───────────
    # We never pre-test encoders at startup (synthetic tests fail on Windows).
    # Instead, we try each candidate on the first real encode and permanently
    # cache the result.  If a GPU encoder fails mid-job we fall back to CPU.
    global _GPU_ENCODER, _GPU_REMAINING

    if _GPU_ENCODER is None and _GPU_REMAINING is None:
        # First ever call — seed the candidate list
        _GPU_REMAINING = _gpu_candidates()
        if _GPU_REMAINING:
            print(f"[VideoCombinePlus] GPU candidates: {_GPU_REMAINING}")

    def _try_encode(encoder):
        """Run the full ffmpeg encode with the given encoder. Returns True on success."""
        nonlocal node_id

        is_gpu    = encoder != "libx264"
        enc_label = f"GPU ({encoder})" if is_gpu else "CPU (libx264)"
        gpu_vf    = "scale=iw:ih,format=yuv420p" if is_gpu else None

        if node_id:
            _send_progress(node_id, 0, total_encode_frames,
                           f"Encoding… 0/{total_encode_frames} [{enc_label}]")
        print(f"[VideoCombinePlus] Encoding {total_encode_frames} frames [{enc_label}]")

        first = frames_np[0]
        if first.dtype != np.uint8:
            first = (first * 255).clip(0, 255).astype(np.uint8)
        h, w = first.shape[:2]

        cmd = [
            FFMPEG, "-y",
            "-f", "rawvideo", "-vcodec", "rawvideo",
            "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
            "-i", "pipe:0",
        ]

        if has_audio and audio_supported:
            cmd += ["-i", audio_path]

        if fmt == "gif":
            cmd += ["-vf", "fps=15,scale=480:-1:flags=lanczos,"
                           "split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse"]
        elif fmt == "webm":
            cmd += ["-c:v", "libvpx-vp9", "-crf", "33", "-b:v", "0", "-pix_fmt", "yuv420p"]
        elif fmt in ("mp4", "mov"):
            if is_gpu:
                cmd += _encoder_args(encoder)
            else:
                cmd += ["-c:v", "libx264", "-crf", "18", "-preset", "faster",
                        "-threads", "0", "-pix_fmt", "yuv420p"]
            if fmt == "mp4":
                cmd += ["-movflags", "+faststart"]
        elif fmt == "avi":
            cmd += ["-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p"]
        else:
            cmd += ["-c:v", "libx264", "-crf", "18", "-preset", "faster",
                    "-threads", "0", "-pix_fmt", "yuv420p"]

        # Audio + pixel-format filter graph
        AUDIO_CODEC = {"mp4": ("aac","192k"), "mov": ("aac","192k"),
                       "avi": ("libmp3lame","192k"), "webm": ("libopus","128k")}
        if has_audio and audio_supported:
            a_codec, a_bitrate = AUDIO_CODEC.get(fmt, ("aac", "192k"))
            if gpu_vf and fmt not in ("gif", "webm", "avi"):
                cmd += ["-filter_complex",
                        f"[0:v]{gpu_vf}[vout];[1:a]volume={volume:.4f}[aout]",
                        "-map", "[vout]", "-map", "[aout]"]
            else:
                cmd += ["-filter_complex", f"[1:a]volume={volume:.4f}[aout]",
                        "-map", "0:v", "-map", "[aout]"]
            cmd += ["-c:a", a_codec, "-b:a", a_bitrate, "-shortest"]
        else:
            if gpu_vf and fmt not in ("gif", "webm", "avi"):
                cmd += ["-vf", gpu_vf]
            cmd += ["-an"]

        tmp_dir = tempfile.mkdtemp()
        progress_file = os.path.join(tmp_dir, "progress.txt")
        cmd += ["-nostats", "-progress", progress_file, output_path]

        popen_kw = dict(stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, bufsize=0)
        if os.name == "nt":
            popen_kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

        proc = subprocess.Popen(cmd, **popen_kw)

        import threading, time
        feed_exc    = [None]
        frames_fed  = [0]          # written by feeder, read by progress loop
        CHUNK       = 256 * 1024   # 256 KB pipe write chunks — stays well under OS buffer

        def _to_rgb24(arr):
            if arr.dtype != np.uint8:
                arr = (arr * 255).clip(0, 255).astype(np.uint8)
            if arr.ndim == 2:
                arr = np.stack([arr] * 3, axis=-1)
            elif arr.shape[2] == 4:
                arr = arr[:, :, :3]
            if not arr.flags["C_CONTIGUOUS"]:
                arr = np.ascontiguousarray(arr)
            return arr

        def _feed():
            try:
                for frame in frames_np:
                    data = _to_rgb24(frame).tobytes()
                    # Write in small chunks so the OS pipe buffer never stalls
                    for offset in range(0, len(data), CHUNK):
                        proc.stdin.write(data[offset:offset + CHUNK])
                    frames_fed[0] += 1
            except Exception as e:
                feed_exc[0] = e
            finally:
                try: proc.stdin.close()
                except Exception: pass

        feeder = threading.Thread(target=_feed, daemon=True)
        feeder.start()

        try:
            last_reported = -1
            while feeder.is_alive() or proc.poll() is None:
                if node_id:
                    encoded = _read_progress_file(progress_file)
                    # Fall back to feeder count if ffmpeg hasn't written progress yet
                    display = encoded if encoded is not None else frames_fed[0]
                    if display != last_reported:
                        last_reported = display
                        phase = "Encoding" if encoded is not None else "Feeding"
                        _send_progress(node_id, display, total_encode_frames,
                                       f"{phase}… {display}/{total_encode_frames} [{enc_label}]")
                time.sleep(0.25)

            feeder.join()
            stderr_out = proc.stderr.read()
            proc.wait()

            if proc.returncode != 0:
                msg = stderr_out.decode("utf-8", errors="replace")
                print(f"[VideoCombinePlus] ✗ {enc_label} failed (code {proc.returncode})")
                # Print the most useful error line
                bad_lines = [l.strip() for l in msg.splitlines()
                             if any(x in l for x in ["error","Error","Invalid","Cannot","failed"])
                             and "Conversion failed" not in l]
                if bad_lines:
                    print(f"[VideoCombinePlus]   reason: {bad_lines[-1]}")
                return False

            if node_id:
                _send_progress(node_id, total_encode_frames, total_encode_frames,
                               "Encoding complete ✓")
            return True

        except Exception:
            proc.kill()
            return False
        finally:
            try: proc.stdin.close()
            except Exception: pass
            shutil.rmtree(tmp_dir, ignore_errors=True)




    has_audio       = audio_path and os.path.isfile(audio_path)
    audio_supported = fmt != "gif"

    # ── Lazy encoder discovery: try GPU candidates, fall back to CPU ──────────
    if _GPU_ENCODER is not None:
        # Already confirmed — use it directly
        if not _try_encode(_GPU_ENCODER):
            raise RuntimeError(f"ffmpeg failed with confirmed encoder {_GPU_ENCODER}")
    else:
        # Work through remaining candidates; first success wins and gets cached
        while _GPU_REMAINING:
            candidate = _GPU_REMAINING.pop(0)
            print(f"[VideoCombinePlus] Trying encoder: {candidate}…")
            if _try_encode(candidate):
                _GPU_ENCODER = candidate
                print(f"[VideoCombinePlus] ✓ Encoder confirmed and cached: {candidate}")
                return  # success
            print(f"[VideoCombinePlus] ✗ {candidate} failed, trying next…")

        # All GPU candidates exhausted (or none existed) — use CPU
        if _GPU_ENCODER is None:
            _GPU_ENCODER = "libx264"
            print("[VideoCombinePlus] Using CPU encoder: libx264")
        if not _try_encode("libx264"):
            raise RuntimeError("ffmpeg CPU encoding failed — check your ffmpeg installation")


def _read_progress_file(path):
    """
    Read ffmpeg's -progress output file and return the latest frame count, or None.
    The file contains lines like 'frame=42\\n' written incrementally by ffmpeg.
    """
    try:
        with open(path, "r", errors="replace") as f:
            content = f.read()
        # Find the last 'frame=' entry
        last = None
        for line in content.splitlines():
            if line.startswith("frame="):
                try:
                    last = int(line.split("=", 1)[1].strip())
                except ValueError:
                    pass
        return last
    except Exception:
        return None


def save_metadata_png(frames, out_folder, base_name, counter, prompt, extra_pnginfo):
    """
    Save the first frame as a PNG with the ComfyUI workflow + prompt embedded
    in its tEXt chunks — identical to how the built-in SaveImage node does it.
    Drag the PNG back into ComfyUI to restore the full workflow.

    Returns the saved filename (basename only) or None on failure.
    """
    if not PIL_AVAILABLE:
        print("[VideoCombinePlus] Warning: Pillow not available, cannot save metadata PNG.")
        return None

    try:
        png_meta = PngInfo()

        # extra_pnginfo contains the "workflow" key (the visual graph JSON)
        if extra_pnginfo is not None:
            for k, v in extra_pnginfo.items():
                png_meta.add_text(k, json.dumps(v) if not isinstance(v, str) else v)

        # prompt contains the node execution data (API format)
        if prompt is not None:
            png_meta.add_text("prompt", json.dumps(prompt))

        # Use the first frame as the thumbnail image
        first = np.array(frames[0])
        if first.dtype != np.uint8:
            first = (first * 255).clip(0, 255).astype(np.uint8)
        if first.ndim == 2:
            first = np.stack([first] * 3, axis=-1)

        meta_name = f"{base_name}_{counter:05d}.png"
        meta_path = os.path.join(out_folder, meta_name)
        Image.fromarray(first).save(meta_path, pnginfo=png_meta)
        print(f"[VideoCombinePlus] Metadata PNG saved: {meta_path}")
        return meta_name

    except Exception as e:
        print(f"[VideoCombinePlus] Warning: could not save metadata PNG: {e}")
        return None


class VideoCombinePlus:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "frame_rate": ("FLOAT", {
                    "default": 24.0, "min": 1.0, "max": 120.0, "step": 0.1,
                }),
                "format": (SUPPORTED_FORMATS, {"default": "mp4"}),
                "filename_prefix": ("STRING", {"default": "VideoCombinePlus"}),
            },
            "optional": {
                "audio": ("AUDIO",),
                "volume": ("FLOAT", {
                    "default": 1.0, "min": 0.0, "max": 2.0, "step": 0.05,
                    "tooltip": "Audio volume multiplier (1.0 = original, 0.0 = mute, 2.0 = double)",
                }),
                "pingpong": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Append frames in reverse to create a boomerang loop",
                }),
                "save_metadata": ("BOOLEAN", {
                    "default": True,
                    "tooltip": (
                        "Save a companion PNG alongside the video with the full ComfyUI "
                        "workflow embedded as metadata. Drag the PNG back into ComfyUI "
                        "to restore the workflow."
                    ),
                }),
            },
            "hidden": {
                "vae": "VAE",
                "meta_batch": "VHS_BatchManager",
                "prompt": "PROMPT",
                "extra_pnginfo": "EXTRA_PNGINFO",
                "unique_id": "UNIQUE_ID",
            },
        }

    RETURN_TYPES = ("VHS_FILENAMES",)
    RETURN_NAMES = ("Filenames",)
    OUTPUT_NODE = True
    CATEGORY = "Video Helper Suite 🎥🅥🅗🅢"
    FUNCTION = "combine_video"

    def combine_video(
        self,
        images,
        frame_rate,
        format="mp4",
        filename_prefix="VideoCombinePlus",
        audio=None,
        volume=1.0,
        pingpong=False,
        save_metadata=True,
        vae=None,
        meta_batch=None,
        prompt=None,
        extra_pnginfo=None,
        unique_id=None,
    ):
        save_output = True

        # Sanitise format
        if format not in SUPPORTED_FORMATS:
            format = "mp4"

        output_dir = folder_paths.get_output_directory()

        (full_folder, filename, counter, subfolder, _) = folder_paths.get_save_image_path(
            filename_prefix, output_dir
        )

        out_name = f"{filename}_{counter:05d}.{format}"
        out_path = os.path.join(full_folder, out_name)

        frames = images.cpu().numpy() if hasattr(images, "cpu") else np.array(images)

        tmp_audio_dir = tempfile.mkdtemp()
        try:
            audio_path = extract_audio_to_wav(audio, tmp_audio_dir)
            frames_to_video(
                frames=frames,
                fps=frame_rate,
                output_path=out_path,
                audio_path=audio_path,
                volume=volume,
                fmt=format,
                pingpong=pingpong,
                node_id=unique_id,
            )
        finally:
            shutil.rmtree(tmp_audio_dir, ignore_errors=True)

        # ── Companion metadata PNG ────────────────────────────────────────────
        meta_png_name = None
        if save_metadata:
            meta_png_name = save_metadata_png(
                frames=frames,
                out_folder=full_folder,
                base_name=filename,
                counter=counter,
                prompt=prompt,
                extra_pnginfo=extra_pnginfo,
            )

        result_entry = {
            "filename": out_name,
            "subfolder": subfolder,
            "type": "output" if save_output else "temp",
            "format": format,
            "filename_prefix": filename_prefix,
            # Passed to the JS widget so it can show a metadata indicator
            "meta_png": meta_png_name,
        }

        filenames = (save_output, [out_path])

        return {"ui": {"gifs": [result_entry]}, "result": (filenames,)}


NODE_CLASS_MAPPINGS = {
    "VideoCombinePlus": VideoCombinePlus,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "VideoCombinePlus": "Video Combine Plus 🎥🔊⏯️",
}

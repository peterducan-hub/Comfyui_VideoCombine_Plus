import os
import subprocess
import folder_paths

# =========================
# 🔍 Check NVENC availability
# =========================
def has_nvenc():
    try:
        result = subprocess.run(
            ["ffmpeg", "-encoders"],
            capture_output=True,
            text=True
        )
        return "h264_nvenc" in result.stdout
    except:
        return False


# =========================
# 🎬 Convert Video
# =========================
def convert_video(input_path, output_path, use_gpu=True):

    if use_gpu and has_nvenc():
        codec = "h264_nvenc"
        preset = "p4"
    else:
        codec = "libx264"
        preset = "medium"

    cmd = [
        "ffmpeg",
        "-y",
        "-i", input_path,
        "-c:v", codec,
        "-preset", preset,
        "-pix_fmt", "yuv420p",
        output_path
    ]

    subprocess.run(cmd)


# =========================
# 🧠 Node Class
# =========================
class VideoCombineNVENC:

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "fps": ("INT", {"default": 24, "min": 1, "max": 120}),
                "filename_prefix": ("STRING", {"default": "video"}),
                "format": (["mp4","webm","gif","avi","mov","mkv"],),
            }
        }

    RETURN_TYPES = ("STRING",)
    FUNCTION = "run"
    CATEGORY = "video"

    def run(self, images, fps, filename_prefix, format):

        output_dir = folder_paths.get_output_directory()
        base_path = os.path.join(output_dir, filename_prefix)

        temp_video = base_path + "_temp.mp4"

        # =========================
        # 🧱 Save frames
        # =========================
        frame_dir = os.path.join(output_dir, "frames_tmp")
        os.makedirs(frame_dir, exist_ok=True)

        for i, img in enumerate(images):
            path = os.path.join(frame_dir, f"{i:05}.png")
            img.save(path)

        # =========================
        # 🎞 Create base MP4
        # =========================
        cmd = [
            "ffmpeg",
            "-y",
            "-framerate", str(fps),
            "-i", os.path.join(frame_dir, "%05d.png"),
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            temp_video
        ]
        subprocess.run(cmd)

        # =========================
        # 🎯 Convert to target format
        # =========================
        ext = format.lower()
        final_output = base_path + "." + ext

        if ext == "gif":
            cmd = [
                "ffmpeg", "-y", "-i", temp_video,
                "-vf", "fps=10,scale=512:-1:flags=lanczos",
                final_output
            ]
            subprocess.run(cmd)

        elif ext == "webm":
            cmd = [
                "ffmpeg", "-y", "-i", temp_video,
                "-c:v", "libvpx-vp9",
                "-b:v", "2M",
                final_output
            ]
            subprocess.run(cmd)

        elif ext in ["mp4", "mov", "mkv", "avi"]:
            convert_video(temp_video, final_output, use_gpu=True)

        else:
            final_output = temp_video

        # =========================
        # 🧹 Cleanup frames
        # =========================
        for f in os.listdir(frame_dir):
            os.remove(os.path.join(frame_dir, f))

        # =========================
        # 📦 Return to UI
        # =========================
        return {
            "ui": {
                "gifs": [{
                    "filename": os.path.basename(final_output),
                    "subfolder": "",
                    "type": "output"
                }]
            }
        }


# =========================
# 📌 Register Node
# =========================
NODE_CLASS_MAPPINGS = {
    "VideoCombineNVENC": VideoCombineNVENC
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "VideoCombineNVENC": "Video Combine (NVENC GPU)"
}
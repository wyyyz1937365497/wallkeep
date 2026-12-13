from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from . import db, paths, shell

VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".avi", ".mov"}
ANIMATED_EXTS = {".gif"}


def _desktop_env() -> dict[str, str]:
    env = os.environ.copy()
    runtime = shell.runtime_dir()
    if display := shell.wayland_display():
        env["WAYLAND_DISPLAY"] = display
        umbriel = runtime / f"umbriel-{display}.sock"
        if umbriel.is_socket():
            env.setdefault("UMBRIEL_SOCKET", str(umbriel))
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE") and (runtime / "hypr").is_dir():
        for directory in sorted((runtime / "hypr").iterdir()):
            if directory.is_dir() and (directory / ".socket.sock").exists():
                env["HYPRLAND_INSTANCE_SIGNATURE"] = directory.name
                break
    return env


def _run(command: list[str]) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=30, env=_desktop_env()
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    output = (result.stdout + result.stderr).strip()
    return result.returncode == 0, output


def monitor_size() -> tuple[int, int]:
    # Render a single canvas at the largest active output's physical resolution.
    for command in (["umbriel", "outputs", "--json"], ["hyprctl", "monitors", "-j"]):
        if not shutil.which(command[0]):
            continue
        ok, output = _run(command)
        if not ok:
            continue
        try:
            monitors = json.loads(output)
        except json.JSONDecodeError:
            continue
        sizes = []
        for monitor in monitors:
            if not monitor.get("enabled", True):
                continue
            if command[0] == "umbriel":
                logical = monitor["logical_size"]
                scale = monitor["scale"]
                size = (round(logical["width"] * scale), round(logical["height"] * scale))
            else:
                size = (monitor["width"], monitor["height"])
            if min(size) > 0:
                sizes.append(size)
        if sizes:
            return max(sizes, key=lambda size: size[0] * size[1])
    return 1920, 1080


def _noctalia(*args: str) -> str:
    ok, output = _run(["noctalia", "msg", *args])
    if not ok or output.startswith("error:"):
        raise RuntimeError(f"noctalia {args[0]}: {output or 'failed'}")
    return output


def _apply_noctalia(path: Path) -> None:
    settings = tomllib.loads(_noctalia("config-get", "wallpaper"))
    if not settings["enabled"]:
        _noctalia("config-set", "wallpaper.enabled", "true")
    if settings["fill_mode"] != "fit":
        _noctalia("config-set", "wallpaper.fill_mode", "'fit'")
    if settings["per_monitor_directories"]:
        _noctalia("config-set", "wallpaper.per_monitor_directories", "false")
    if settings["automation"]["enabled"] and db.get_setting("rotation_enabled", "0") == "1":
        _noctalia("config-set", "wallpaper.automation.enabled", "false")
    # Switch only the source, retaining the user's generator and light/dark mode.
    if not _noctalia("color-scheme-get").startswith("wallpaper "):
        _noctalia("config-set", "theme.source", "'wallpaper'")
    # Omitting the connector updates the default and every connected output.
    _noctalia("wallpaper-set", str(path))


def _fit_blur_size(screen: tuple[int, int] | None = None) -> tuple[int, int]:
    width, height = screen or monitor_size()
    try:
        zoom = float(shell.current().get("zoom", 1.07))
    except (TypeError, ValueError):
        zoom = 1.07
    # The shell displays the composite at 1:1 after accounting for parallax
    # zoom. Matching that size avoids a second, possibly unsmoothed, QML scale.
    factor = max(1.0, zoom)
    return max(1, round(width * factor)), max(1, round(height * factor))


def render_fit_blur(
    source: Path, size: tuple[int, int], foreground_size: tuple[int, int] | None = None
) -> Path:
    """Render a fit-with-blurred-background PNG on demand.

    The foreground is fitted inside ``foreground_size`` (the visible screen),
    while the canvas is the parallax-sized ``size``. Portrait images therefore
    keep their full height, with blurred space on the left and right.
    """
    directory = paths.CACHE_DIR / "wallpapers"
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"fit-blur-{time.time_ns()}.png"
    temporary = destination.with_name(destination.name + ".tmp")
    fit_size = foreground_size or size
    with Image.open(source) as original:
        image = ImageOps.exif_transpose(original).convert("RGB")
        foreground = ImageOps.contain(image, fit_size, Image.Resampling.LANCZOS)
        if foreground.size == size:
            canvas = foreground
        else:
            small = (max(1, size[0] // 4), max(1, size[1] // 4))
            canvas = ImageOps.fit(image, small, Image.Resampling.LANCZOS)
            radius = max(8, int(min(size) / 160))
            canvas = canvas.filter(ImageFilter.GaussianBlur(radius)).resize(
                size, Image.Resampling.BILINEAR
            )
            canvas.paste(
                foreground,
                ((size[0] - foreground.width) // 2, (size[1] - foreground.height) // 2),
            )
    canvas.save(temporary, "PNG", compress_level=6)
    temporary.replace(destination)
    return destination


def _cleanup_composites(keep: Path | None = None) -> None:
    directory = paths.CACHE_DIR / "wallpapers"
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        if not path.is_file() or (keep is not None and path == keep):
            continue
        if path.suffix.lower() in {".png", ".jpg"} or path.name.endswith(".tmp"):
            path.unlink(missing_ok=True)


def set_wallpaper(path: Path, fill_mode: str = "cover") -> str:
    """Apply a wallpaper through the running desktop stack.

    ``fit_blur`` is rendered at apply time as a PNG (no JPEG recompression);
    no wallpaper library is pre-generated. Switching away removes the old composite.
    """
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)

    suffix = path.suffix.lower()
    if shell.is_noctalia():
        if suffix in VIDEO_EXTS:
            raise RuntimeError("Noctalia does not support video wallpapers.")
        # Noctalia fits one image independently on each screen, without end-4 zoom.
        generated = None if suffix in ANIMATED_EXTS else render_fit_blur(path, monitor_size())
        try:
            _apply_noctalia(generated or path)
        except (RuntimeError, ValueError, KeyError):
            if generated is not None:
                generated.unlink(missing_ok=True)
            raise
        _cleanup_composites(generated)
        return "noctalia"

    apply_path = path
    generated: Path | None = None
    if fill_mode in {"auto", "cover"} and suffix not in VIDEO_EXTS and suffix not in ANIMATED_EXTS:
        # Fit every image, regardless of orientation. The foreground keeps its
        # aspect ratio; only the blurred background is cropped to fill.
        fill_mode = "fit_blur"
    if (
        fill_mode == "fit_blur"
        and suffix not in VIDEO_EXTS
        and suffix not in ANIMATED_EXTS
    ):
        try:
            screen = monitor_size()
            generated = render_fit_blur(path, _fit_blur_size(screen), screen)
            apply_path = generated
        except Exception:
            apply_path = path

    attempts: list[tuple[str, list[str]]] = [
        (
            "quickshell",
            ["qs", "-c", "ii", "ipc", "call", "wallpapers", "apply", str(apply_path)],
        ),
        ("swww", ["swww", "img", str(apply_path)]),
        ("hyprpaper", ["hyprctl", "hyprpaper", "wallpaper", f",{apply_path}"]),
    ]
    errors: list[str] = []
    for name, command in attempts:
        if shutil.which(command[0]) is None:
            continue
        ok, output = _run(command)
        if ok:
            if name == "quickshell":
                _cleanup_composites(generated)
            return name
        errors.append(f"{name}: {output or 'failed'}")
    if generated is not None:
        generated.unlink(missing_ok=True)
    if errors:
        raise RuntimeError("; ".join(errors))
    raise RuntimeError("no supported wallpaper backend found (noctalia, quickshell, swww, hyprpaper)")

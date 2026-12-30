import os
import sys
import json
import math
import time
import zipfile
import platform
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

import customtkinter as ctk
from tkinter import filedialog, messagebox
import tkinter as tk
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps, ImageEnhance
import piexif

# ドラッグ＆ドロップ対応
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_AVAILABLE = True
except ImportError:
    DND_AVAILABLE = False

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

# ==========================================
# OS判別 & .exe / .app (onedir・読み取り専用DMG対応) パス解決
# ==========================================
IS_WINDOWS = (platform.system() == "Windows")
IS_MAC = (platform.system() == "Darwin")


def _resolve_storage_dirs():
    """
    実行ファイル横のディレクトリを特定し、書き込み不可環境（読み取り専用DMG内や保護フォルダ）で
    起動された場合はOS標準のユーザーデータ領域へ安全にフォールバックする。
    """
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        bundle_parent = exe_path.parent
        if IS_MAC:
            for parent in exe_path.parents:
                if parent.suffix == ".app":
                    bundle_parent = parent.parent
                    break
    else:
        bundle_parent = Path(__file__).resolve().parent

    bundled_fonts = bundle_parent / "fonts"

    # 実行ファイル横に書き込み可能かテスト
    writable_base = None
    probe_file = bundle_parent / ".write_probe_tmp"
    try:
        if os.access(str(bundle_parent), os.W_OK):
            with open(probe_file, "w", encoding="utf-8") as f:
                f.write("")
            probe_file.unlink(missing_ok=True)
            (bundle_parent / "fonts").mkdir(exist_ok=True)
            writable_base = bundle_parent
    except OSError:
        try:
            probe_file.unlink(missing_ok=True)
        except OSError:
            pass

    # 読み取り専用環境（DMG直起動や/Applications配下など）の場合はユーザー領域を使用
    if writable_base is None:
        if IS_MAC:
            writable_base = Path.home() / "Library" / "Application Support" / "InstantDeliveryStudio"
        elif IS_WINDOWS:
            local_app = os.environ.get("LOCALAPPDATA")
            base_root = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
            writable_base = base_root / "InstantDeliveryStudio"
        else:
            writable_base = Path.home() / ".config" / "InstantDeliveryStudio"

        try:
            (writable_base / "fonts").mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    return bundle_parent, bundled_fonts, writable_base / "fonts", writable_base / "autosave_config.json"


BASE_APP_DIR, BUNDLED_FONTS_DIR, LOCAL_FONTS_DIR, AUTOSAVE_FILE = _resolve_storage_dirs()

_SYSTEM_FONTS_CACHE = None

# ==========================================
# Sleek Minimal カラーパレット & フォント定義
# ==========================================
FONT_FAMILY = "Yu Gothic UI" if IS_WINDOWS else ("Hiragino Sans" if IS_MAC else "Sans")
COLOR_BG = "#0e0f12"          # アプリ最背面
COLOR_SURFACE = "#16181d"     # パネル背景
COLOR_ELEVATED = "#1e2028"    # カード・入力セクション背景
COLOR_ACTIVE_ROW = "#252a3a"  # 選択中の行背景
COLOR_BORDER = "#282b36"      # 1px ボーダー
COLOR_INPUT = "#262934"       # プルダウン・入力欄背景
COLOR_INPUT_HOVER = "#323644" # ホバー時
COLOR_ACCENT = "#3b82f6"      # 選択アクセント

# ウォーターマークスロット数の下限・上限
WM_SLOT_MIN = 1
WM_SLOT_MAX = 20
COLOR_PRIMARY_BTN = "#2563eb" # メインアクションボタン
COLOR_PRIMARY_HOVER = "#1d4ed8"
COLOR_PRIMARY_PRESS = "#1e40af"
COLOR_INPUT_PRESS = "#1a1d24"
COLOR_TEXT_MAIN = "#f4f4f5"   # メイン文字
COLOR_TEXT_SUB = "#9ca3af"    # ラベル・補足文字
COLOR_TEXT_MUTED = "#6b7280"  # 非活性文字

def _hex_to_rgb(h: str):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


STAGE_BG_RGB = _hex_to_rgb(COLOR_SURFACE)
STAGE_SEL_RGB = _hex_to_rgb(COLOR_ACTIVE_ROW)
PREVIEW_ZOOM_MAX_EDGE = 4096
PREVIEW_ZOOM_FACTORS = {1: 0.5, 2: 1.0}


def ui_font(size: int = 12, weight: str = "normal"):
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


_INVALID_FS_CHARS = str.maketrans({ch: "_" for ch in '<>:"/\\|?*'})
_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _sanitize_fs_name(name: str, fallback: str = "Output") -> str:
    cleaned = "".join("_" if ord(c) < 32 else c for c in str(name)).translate(_INVALID_FS_CHARS)
    cleaned = cleaned.strip().rstrip(".")
    if not cleaned:
        return fallback
    if cleaned.split(".")[0].upper() in _WIN_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def open_folder(path_str: str):
    """Windows / Mac / Linux すべてで指定フォルダを開くクロスプラットフォーム関数"""
    try:
        target = Path(path_str)
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
        if IS_WINDOWS:
            os.startfile(str(target))
        elif IS_MAC:
            subprocess.run(["open", str(target)], check=False)
        else:
            subprocess.run(["xdg-open", str(target)], check=False)
    except Exception:
        pass


# ==========================================
# PC内フォントスキャン & 専用フォントピッカー
# ==========================================

def scan_pc_fonts(force_refresh: bool = False):
    global _SYSTEM_FONTS_CACHE
    if _SYSTEM_FONTS_CACHE is not None and not force_refresh:
        return _SYSTEM_FONTS_CACHE

    font_dirs = []
    for local_d in (LOCAL_FONTS_DIR, BUNDLED_FONTS_DIR):
        if local_d.exists() and local_d not in font_dirs:
            font_dirs.append(local_d)

    if IS_WINDOWS:
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        if local_appdata:
            user_font_dir = Path(local_appdata) / "Microsoft" / "Windows" / "Fonts"
            if user_font_dir.exists():
                font_dirs.append(user_font_dir)
        win_font_dir = Path("C:/Windows/Fonts")
        if win_font_dir.exists():
            font_dirs.append(win_font_dir)
    elif IS_MAC:
        for mac_p in [
            Path.home() / "Library" / "Fonts",
            Path("/Library/Fonts"),
            Path("/System/Library/Fonts"),
            Path("/System/Library/Fonts/Supplemental"),
        ]:
            if mac_p.exists():
                font_dirs.append(mac_p)
    else:
        for lin_p in [Path.home() / ".fonts", Path("/usr/share/fonts")]:
            if lin_p.exists():
                font_dirs.append(lin_p)

    valid_exts = {".ttf", ".otf", ".ttc"}
    results = []
    seen_paths = set()

    for d in font_dirs:
        try:
            for f in d.iterdir():
                if f.is_file() and f.suffix.lower() in valid_exts:
                    p_str = str(f)
                    if p_str in seen_paths:
                        continue
                    seen_paths.add(p_str)

                    display_name = f.name
                    try:
                        font_obj = ImageFont.truetype(p_str, 16)
                        family, style = font_obj.getname()
                        if family:
                            is_local = (d in (LOCAL_FONTS_DIR, BUNDLED_FONTS_DIR))
                            tag = " [Local]" if is_local else ""
                            display_name = f"{family} ({style})  -  {f.name}{tag}"
                    except Exception:
                        pass
                    results.append((display_name, p_str))
        except Exception:
            continue

    results.sort(key=lambda x: x[0].lower())
    _SYSTEM_FONTS_CACHE = results
    return results


class FontPickerDialog(ctk.CTkToplevel):
    def __init__(self, master, target_entry: ctk.CTkEntry, on_change_callback=None):
        super().__init__(master)
        self.title("Font Selector")
        self.geometry("680x520")
        self.configure(fg_color=COLOR_BG)
        self.attributes("-topmost", True)
        self.target_entry = target_entry
        self.on_change_callback = on_change_callback

        self.all_fonts = scan_pc_fonts()
        self.filtered_fonts = list(self.all_fonts)
        self.selected_path = ""

        top_row = ctk.CTkFrame(self, fg_color=COLOR_SURFACE, corner_radius=6, border_width=1, border_color=COLOR_BORDER)
        top_row.pack(fill="x", padx=12, pady=(12, 6))

        ctk.CTkLabel(top_row, text="検索:", font=ui_font(12), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(12, 6))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._filter_list())
        self.search_entry = ctk.CTkEntry(
            top_row, textvariable=self.search_var, width=220, height=26, corner_radius=4,
            fg_color=COLOR_INPUT, border_width=0, font=ui_font(12), placeholder_text="フォント名を入力..."
        )
        self.search_entry.pack(side="left", padx=4, pady=8)

        ctk.CTkButton(
            top_row, text="専用fontsフォルダ", width=130, height=26, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(11),
            command=lambda: open_folder(str(LOCAL_FONTS_DIR))
        ).pack(side="right", padx=8)

        ctk.CTkButton(
            top_row, text="更新", width=64, height=26, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(11), command=self._rescan
        ).pack(side="right", padx=2)

        prev_frame = ctk.CTkFrame(self, fg_color=COLOR_SURFACE, corner_radius=6, border_width=1, border_color=COLOR_BORDER)
        prev_frame.pack(fill="x", padx=12, pady=4)
        self.preview_img_label = ctk.CTkLabel(
            prev_frame, text="リストからフォントを選択するとプレビューが表示されます",
            height=80, font=ui_font(12), text_color=COLOR_TEXT_MUTED
        )
        self.preview_img_label.pack(fill="x", padx=8, pady=6)

        list_frame = ctk.CTkFrame(self, fg_color=COLOR_SURFACE, corner_radius=6, border_width=1, border_color=COLOR_BORDER)
        list_frame.pack(fill="both", expand=True, padx=12, pady=6)

        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side="right", fill="y")

        self.listbox = tk.Listbox(
            list_frame, yscrollcommand=scrollbar.set,
            bg=COLOR_SURFACE, fg=COLOR_TEXT_MAIN, selectbackground=COLOR_ACCENT, selectforeground="#ffffff",
            font=(FONT_FAMILY, 10), borderwidth=0, highlightthickness=0
        )
        self.listbox.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        scrollbar.config(command=self.listbox.yview)

        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        self.listbox.bind("<Double-Button-1>", lambda e: self._confirm())

        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.pack(fill="x", padx=12, pady=(2, 12))

        ctk.CTkButton(
            btn_row, text="ファイルを直接指定 (.ttf / .otf)...", width=210, height=30, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(12), command=self._browse_direct_file
        ).pack(side="left")

        ctk.CTkButton(
            btn_row, text="適用する", width=140, height=30, corner_radius=4,
            fg_color=COLOR_PRIMARY_BTN, hover_color=COLOR_PRIMARY_HOVER,
            font=ui_font(12, "bold"), command=self._confirm
        ).pack(side="right")

        self._populate_listbox()
        self.search_entry.focus_set()

    def _populate_listbox(self):
        self.listbox.delete(0, "end")
        for disp, _ in self.filtered_fonts:
            self.listbox.insert("end", disp)

    def _filter_list(self):
        q = self.search_var.get().strip().lower()
        self.filtered_fonts = [item for item in self.all_fonts if q in item[0].lower()] if q else list(self.all_fonts)
        self._populate_listbox()

    def _rescan(self):
        self.all_fonts = scan_pc_fonts(force_refresh=True)
        self._filter_list()

    def _on_select(self, event):
        sel = self.listbox.curselection()
        if not sel:
            return
        _, path = self.filtered_fonts[sel[0]]
        self.selected_path = path
        self._render_font_preview(path)

    def _render_font_preview(self, font_path: str):
        w, h = 630, 74
        img = Image.new("RGB", (w, h), (22, 24, 29))
        draw = ImageDraw.Draw(img)
        try:
            f_large = ImageFont.truetype(font_path, 25)
            f_small = ImageFont.truetype(font_path, 14)
            draw.text((w // 2, 24), "Photo by POGO   |   2026.11.05", font=f_large, fill=(244, 244, 245), anchor="mm")
            draw.text((w // 2, 54), "LEICA M6  |  Summicron 35mm f/2  |  Kodak Tri-X 400", font=f_small, fill=(156, 163, 175), anchor="mm")
        except Exception:
            draw.text((w // 2, h // 2), "プレビュー非対応のフォントです", fill=(220, 100, 100), anchor="mm")

        ctk_img = ctk.CTkImage(light_image=img, dark_image=img, size=(w, h))
        self.preview_img_label.configure(text="", image=ctk_img)
        self.preview_img_label.image = ctk_img

    def _browse_direct_file(self):
        p = filedialog.askopenfilename(
            parent=self,
            filetypes=[("Font Files", "*.ttf *.otf *.ttc"), ("All", "*.*")]
        )
        if p:
            self.selected_path = p
            self._confirm()

    def _confirm(self):
        if not self.selected_path:
            return
        self.target_entry.delete(0, "end")
        self.target_entry.insert(0, self.selected_path)
        if self.on_change_callback:
            self.on_change_callback()
        self.destroy()


# ==========================================
# スリム・スライダー ⇔ 数値入力 連動ウィジェット
# ==========================================

class SliderEntryWidget(ctk.CTkFrame):
    def __init__(self, master, label_text: str, min_val: float, max_val: float, default_val: float, step: float, on_change_cb, label_width: int = 82):
        super().__init__(master, fg_color="transparent")
        self.min_val = min_val
        self.max_val = max_val
        self.step = step
        self.on_change_cb = on_change_cb
        self.is_int = (step >= 1.0 and float(step).is_integer())

        ctk.CTkLabel(
            self, text=label_text, width=label_width, height=22, anchor="w",
            font=ui_font(11), text_color=COLOR_TEXT_SUB
        ).pack(side="left")

        steps_count = max(1, int(round((max_val - min_val) / step)))
        self.slider = ctk.CTkSlider(
            self, from_=min_val, to=max_val, number_of_steps=steps_count,
            width=100, height=14, button_length=10,
            fg_color=COLOR_INPUT, progress_color=COLOR_ACCENT,
            button_color=COLOR_TEXT_MAIN, button_hover_color=COLOR_ACCENT,
            command=self._on_slider_move
        )
        self.slider.pack(side="left", fill="x", expand=True, padx=6)

        self.entry = ctk.CTkEntry(
            self, width=46, height=22, corner_radius=4, justify="right",
            fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11)
        )
        self.entry.pack(side="left")

        self.set(default_val, trigger=False)

        self.entry.bind("<KeyRelease>", self._on_entry_key)
        self.entry.bind("<FocusOut>", self._on_entry_focus_out)

    def _format(self, val: float) -> str:
        if self.is_int:
            return str(int(round(val)))
        return f"{val:.1f}".rstrip("0").rstrip(".") if f"{val:.1f}".endswith(".0") else f"{val:.1f}"

    def _on_slider_move(self, val):
        self.entry.delete(0, "end")
        self.entry.insert(0, self._format(val))
        if self.on_change_cb:
            self.on_change_cb()

    def _on_entry_key(self, event):
        txt = self.entry.get().strip()
        if txt in ("", "-", ".", "-."):
            return
        try:
            val = float(txt)
            clamped = max(self.min_val, min(self.max_val, val))
            self.slider.set(clamped)
            if self.on_change_cb:
                self.on_change_cb()
        except ValueError:
            pass

    def _on_entry_focus_out(self, event):
        self.set(self.get(), trigger=False)

    def get(self) -> float:
        try:
            return float(self.entry.get().strip())
        except ValueError:
            return float(self.slider.get())

    def set(self, val: float, trigger: bool = False):
        try:
            v = float(val)
        except ValueError:
            v = self.min_val
        clamped = max(self.min_val, min(self.max_val, v))
        self.slider.set(clamped)
        self.entry.delete(0, "end")
        self.entry.insert(0, self._format(v))
        if trigger and self.on_change_cb:
            self.on_change_cb()


# ==========================================
# 画像処理・新ブラーエンジン・EXIF処理
# ==========================================

_font_cache = {}


def load_font(font_path: str, size: int):
    cache_key = (font_path, int(size))
    cached = _font_cache.get(cache_key)
    if cached is not None:
        return cached

    candidates = []
    if font_path:
        if os.path.exists(font_path):
            candidates.append(font_path)
        else:
            fname = Path(font_path).name
            for font_dir in (LOCAL_FONTS_DIR, BUNDLED_FONTS_DIR):
                cand = font_dir / fname
                if cand.exists():
                    candidates.append(str(cand))

    candidates.extend([
        # Windows標準フォント
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/YuGothM.ttc",
        "C:/Windows/Fonts/meiryo.ttc",
        # Mac標準フォント
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
    ])
    for path in candidates:
        if os.path.exists(path):
            try:
                font_obj = ImageFont.truetype(path, max(10, int(size)))
                _font_cache[cache_key] = font_obj
                return font_obj
            except Exception:
                continue
    default_font = ImageFont.load_default()
    _font_cache[cache_key] = default_font
    return default_font


def create_sample_dummy_image(is_portrait: bool = False):
    w, h = (800, 1200) if is_portrait else (1200, 800)
    img = Image.new("RGB", (w, h), (20, 22, 34))
    draw = ImageDraw.Draw(img)

    for i in range(0, h, 4):
        r = int(20 + (i / h) * 40)
        g = int(24 + (i / h) * 22)
        b = int(40 + (1.0 - i / h) * 60)
        draw.line([(0, i), (w, i + 3)], fill=(r, g, b), width=4)

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.ellipse([int(w * 0.1), int(h * 0.08), int(w * 0.7), int(h * 0.75)], fill=(59, 130, 246, 75))
    odraw.ellipse([int(w * 0.35), int(h * 0.2), int(w * 0.92), int(h * 0.88)], fill=(236, 72, 153, 65))
    overlay = overlay.filter(ImageFilter.GaussianBlur(50))
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    draw = ImageDraw.Draw(img)
    f_title = load_font("", int(min(w, h) * 0.042))
    f_sub = load_font("", int(min(w, h) * 0.024))
    label = "PORTRAIT SAMPLE (2:3)" if is_portrait else "LANDSCAPE SAMPLE (3:2)"
    draw.text((w // 2, h // 2 - 16), label, font=f_title, fill=(240, 244, 255), anchor="mm")
    draw.text((w // 2, h // 2 + 22), "Drop folder or select images to preview", font=f_sub, fill=(160, 170, 190), anchor="mm")

    sample_meta = {
        "datetime": datetime.now(), "subsec": "000",
        "camera": "OLYMPUS E-M1X", "lens": "M.ZUIKO DIGITAL ED 12-40mm F2.8 PRO",
        "focal": "24mm", "fnumber": "f/2.8", "shutter": "1/80s", "iso": "ISO 3200",
        "date_str": datetime.now().strftime("%Y.%m.%d"), "raw_exif": None
    }
    return img, sample_meta


def _safe_decode_exif_str(raw_val, default: str = "") -> str:
    if isinstance(raw_val, bytes):
        return raw_val.decode("utf-8", "ignore").strip("\x00 ")
    if isinstance(raw_val, str):
        return raw_val.strip("\x00 ")
    return default


def extract_exif_metadata(img_path: str):
    meta = {
        "datetime": None, "subsec": "000", "camera": "", "lens": "",
        "focal": "", "fnumber": "", "shutter": "", "iso": "", "date_str": "", "raw_exif": None
    }
    try:
        exif_dict = piexif.load(img_path)
        meta["raw_exif"] = exif_dict
        zeroth = exif_dict.get("0th", {})
        exif = exif_dict.get("Exif", {})

        make = _safe_decode_exif_str(zeroth.get(piexif.ImageIFD.Make))
        model = _safe_decode_exif_str(zeroth.get(piexif.ImageIFD.Model))
        if model:
            if make and not model.upper().startswith(make.split()[0].upper()):
                meta["camera"] = f"{make.split()[0]} {model}"
            else:
                meta["camera"] = model

        meta["lens"] = _safe_decode_exif_str(exif.get(piexif.ExifIFD.LensModel))

        dt_raw = exif.get(piexif.ExifIFD.DateTimeOriginal) or zeroth.get(piexif.ImageIFD.DateTime)
        dt_str = _safe_decode_exif_str(dt_raw)
        if dt_str:
            try:
                dt_obj = datetime.strptime(dt_str, "%Y:%m:%d %H:%M:%S")
                meta["datetime"] = dt_obj
                meta["date_str"] = dt_obj.strftime("%Y.%m.%d")
            except ValueError:
                pass

        subsec = _safe_decode_exif_str(exif.get(piexif.ExifIFD.SubSecTimeOriginal), "000")
        meta["subsec"] = subsec if subsec.isdigit() else "000"

        fl = exif.get(piexif.ExifIFD.FocalLength)
        if isinstance(fl, tuple) and len(fl) == 2 and fl[1] != 0:
            val = fl[0] / fl[1]
            meta["focal"] = f"{int(val)}mm" if val.is_integer() else f"{val:.1f}mm"

        fn = exif.get(piexif.ExifIFD.FNumber)
        if isinstance(fn, tuple) and len(fn) == 2 and fn[1] != 0:
            val = fn[0] / fn[1]
            meta["fnumber"] = f"f/{val:.1f}".rstrip("0").rstrip(".") if val >= 10 else f"f/{val:.1f}"

        exp = exif.get(piexif.ExifIFD.ExposureTime)
        if isinstance(exp, tuple) and len(exp) == 2 and exp[1] != 0 and exp[0] != 0:
            val = exp[0] / exp[1]
            if val < 1.0 and round(1.0 / val) >= 2:
                meta["shutter"] = f"1/{int(round(1.0 / val))}s"
            else:
                meta["shutter"] = f"{val:.1f}".rstrip("0").rstrip(".") + "s"

        iso = exif.get(piexif.ExifIFD.ISOSpeedRatings)
        if isinstance(iso, (tuple, list)):
            iso = iso[0] if iso else None
        if iso is not None:
            meta["iso"] = f"ISO {iso}"
    except Exception:
        pass

    if meta["datetime"] is None:
        try:
            mtime = os.path.getmtime(img_path)
            meta["datetime"] = datetime.fromtimestamp(mtime)
        except OSError:
            meta["datetime"] = datetime.now()
        meta["date_str"] = meta["datetime"].strftime("%Y.%m.%d")

    return meta


def create_text_watermark(text: str, font_path: str, target_px_height: int, tracking_pct: float, invert_black: bool):
    font = load_font(font_path, target_px_height)
    tracking_px = int(target_px_height * (tracking_pct / 100.0))
    fill_color = (25, 25, 25, 255) if invert_black else (255, 255, 255, 255)

    dummy = Image.new("RGBA", (10, 10))
    d_draw = ImageDraw.Draw(dummy)
    char_widths = []
    max_h = target_px_height
    for ch in text:
        bbox = d_draw.textbbox((0, 0), ch, font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
        char_widths.append(w)
        if h > max_h:
            max_h = h

    total_w = sum(char_widths) + max(0, len(text) - 1) * tracking_px + int(target_px_height * 0.5)
    total_h = int(max_h * 1.6)

    wm_img = Image.new("RGBA", (max(1, total_w), max(1, total_h)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(wm_img)

    x_cursor = int(target_px_height * 0.2)
    y_pos = int(max_h * 0.2)
    for ch, w in zip(text, char_widths):
        draw.text((x_cursor, y_pos), ch, font=font, fill=fill_color)
        x_cursor += w + tracking_px

    bbox = wm_img.getbbox()
    if bbox:
        wm_img = wm_img.crop(bbox)
    return wm_img


def apply_drop_shadow(wm_rgba: Image.Image, strength: str):
    if strength == "なし":
        return wm_rgba, 0
    params = {
        "弱": (0.04, 0.40, 1),
        "中": (0.07, 0.62, 2),
        "強": (0.11, 0.85, 3),
    }.get(strength, (0.05, 0.5, 2))

    blur_ratio, opacity, offset_mul = params
    w, h = wm_rgba.size
    radius = max(2, int(min(w, h) * blur_ratio))
    pad = radius * 2 + 4

    canvas = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    alpha = wm_rgba.split()[3]
    shadow_alpha = alpha.point(lambda p: int(p * opacity))
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 255))
    shadow.putalpha(shadow_alpha)

    offset = max(1, offset_mul)
    canvas.paste(shadow, (pad + offset, pad + offset))
    canvas = canvas.filter(ImageFilter.GaussianBlur(radius))
    canvas.paste(wm_rgba, (pad, pad), wm_rgba)
    return canvas, pad


_logo_image_cache = {}


def _load_logo_image_cached(png_path: str) -> Image.Image:
    cached = _logo_image_cache.get(png_path)
    if cached is not None:
        return cached
    with Image.open(png_path) as raw_img:
        wm_rgba = raw_img.convert("RGBA")
    bbox = wm_rgba.getbbox()
    if bbox:
        wm_rgba = wm_rgba.crop(bbox)
    _logo_image_cache[png_path] = wm_rgba
    return wm_rgba


def paste_watermarks_on_surface(surface_img: Image.Image, wm_configs: list, reference_long_edge: int, invert_for_light_bg: bool):
    out = surface_img.convert("RGBA")
    surf_w, surf_h = out.size

    for cfg in wm_configs:
        if not cfg.get("enabled", False):
            continue

        mode = cfg.get("mode", "PNG")
        size_pct = float(cfg.get("size_pct", 12.0))
        margin_pct = float(cfg.get("margin_pct", 2.0))
        opacity_pct = float(cfg.get("opacity_pct", 90.0))
        shadow_mode = "なし" if invert_for_light_bg else cfg.get("shadow", "弱")
        pos = cfg.get("position", "右下")

        wm_rgba = None
        if mode == "PNG":
            png_path = cfg.get("path", "")
            if not png_path or not os.path.exists(png_path):
                continue
            try:
                wm_rgba = _load_logo_image_cached(png_path)
                if invert_for_light_bg:
                    r, g, b, a = wm_rgba.split()
                    dark = Image.new("L", wm_rgba.size, 30)
                    wm_rgba = Image.merge("RGBA", (dark, dark, dark, a))
                target_w = max(16, int(reference_long_edge * (size_pct / 100.0)))
                ratio = target_w / wm_rgba.width
                target_h = max(1, int(wm_rgba.height * ratio))
                wm_rgba = wm_rgba.resize((target_w, target_h), Image.Resampling.LANCZOS)
            except Exception:
                continue
        else:
            txt = cfg.get("text", "").strip()
            if not txt:
                continue
            target_h = max(12, int(reference_long_edge * (size_pct / 100.0) * 0.25))
            wm_rgba = create_text_watermark(
                txt, cfg.get("font_path", ""), target_h,
                float(cfg.get("tracking", 8.0)), invert_for_light_bg
            )

        if wm_rgba is None:
            continue

        if opacity_pct < 100.0:
            r, g, b, a = wm_rgba.split()
            a = a.point(lambda p: int(p * (opacity_pct / 100.0)))
            wm_rgba.putalpha(a)

        core_w, core_h = wm_rgba.size
        wm_rgba, pad = apply_drop_shadow(wm_rgba, shadow_mode)

        margin_px = int(min(surf_w, surf_h) * (margin_pct / 100.0))

        if pos == "右下":
            x = surf_w - core_w - margin_px - pad
            y = surf_h - core_h - margin_px - pad
        elif pos == "左下":
            x = margin_px - pad
            y = surf_h - core_h - margin_px - pad
        elif pos == "右上":
            x = surf_w - core_w - margin_px - pad
            y = margin_px - pad
        else:
            x = margin_px - pad
            y = margin_px - pad

        layer = Image.new("RGBA", (surf_w, surf_h), (0, 0, 0, 0))
        layer.paste(wm_rgba, (int(x), int(y)))
        out = Image.alpha_composite(out, layer)

    return out.convert("RGB")


def generate_blurred_background(base_img: Image.Image, canvas_w: int, canvas_h: int, frame_style: str, blur_strength_pct: float, blur_bright_offset: float):
    w, h = base_img.size
    crop_margin_x = int(w * 0.10)
    crop_margin_y = int(h * 0.10)
    center_cropped = base_img.crop((crop_margin_x, crop_margin_y, w - crop_margin_x, h - crop_margin_y))

    bg = ImageOps.fit(center_cropped, (canvas_w, canvas_h), method=Image.Resampling.BILINEAR)

    target_long = max(canvas_w, canvas_h)
    blur_r = max(8, int(target_long * 0.045 * (blur_strength_pct / 100.0)))
    bg = bg.filter(ImageFilter.GaussianBlur(blur_r))

    if frame_style == "ブラー(明・すりガラス)":
        bg = ImageEnhance.Color(bg).enhance(1.20)
        white_layer = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        bg = Image.blend(bg, white_layer, 0.28)
    elif frame_style == "ブラー(標準・そのまま)":
        bg = ImageEnhance.Color(bg).enhance(1.10)
    elif frame_style == "ブラー(暗・シネマ風)":
        dark_layer = Image.new("RGB", (canvas_w, canvas_h), (8, 8, 12))
        bg = Image.blend(bg, dark_layer, 0.32)

    if blur_bright_offset > 0:
        ratio = min(0.75, (blur_bright_offset / 100.0) * 1.1)
        white_layer = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        bg = Image.blend(bg, white_layer, ratio)
    elif blur_bright_offset < 0:
        ratio = min(0.75, (abs(blur_bright_offset) / 100.0) * 1.1)
        dark_layer = Image.new("RGB", (canvas_w, canvas_h), (0, 0, 0))
        bg = Image.blend(bg, dark_layer, ratio)

    return bg


def render_single_pattern(base_img: Image.Image, meta: dict, pattern: dict, wm_configs: list, caption_cfg: dict, preview_max_edge: int = None):
    orig_w, orig_h = base_img.size
    aspect_str = pattern.get("aspect", "元比率")
    frame_style = pattern.get("frame_style", "枠なし")
    pad_preset = pattern.get("padding", "なし(0%)")
    wm_place = pattern.get("wm_place", "写真の内側")
    exif_print = pattern.get("exif_print", "印字なし")
    res_str = pattern.get("resolution", "オリジナル")
    blur_bright = float(pattern.get("blur_bright", 0.0))
    blur_strength = float(pattern.get("blur_strength", 100.0))

    if frame_style == "背景ブラー":
        frame_style = "ブラー(標準・そのまま)"

    orig_long = max(orig_w, orig_h)
    if preview_max_edge:
        target_long = preview_max_edge
    elif res_str == "オリジナル":
        target_long = orig_long
    else:
        try:
            target_long = int(res_str.replace("px", "").strip())
        except ValueError:
            target_long = orig_long

    if aspect_str == "1:1":
        canvas_w, canvas_h = target_long, target_long
    elif aspect_str == "4:5":
        canvas_w, canvas_h = int(target_long * 0.8), target_long
    elif aspect_str == "9:16":
        canvas_w, canvas_h = int(target_long * 9 / 16), target_long
    else:
        scale = target_long / orig_long
        canvas_w, canvas_h = max(1, int(orig_w * scale)), max(1, int(orig_h * scale))

    pad_map = {"なし(0%)": 0.0, "小(4%)": 0.04, "中(7.5%)": 0.075, "大(12.5%)": 0.125}
    pad_ratio = pad_map.get(pad_preset, 0.0)

    if frame_style == "枠なし" and aspect_str == "元比率" and pad_ratio == 0.0 and exif_print == "印字なし":
        photo_w, photo_h = canvas_w, canvas_h
        img_resized = base_img.resize((photo_w, photo_h), Image.Resampling.LANCZOS)
        if wm_place != "WMなし":
            img_resized = paste_watermarks_on_surface(img_resized, wm_configs, max(photo_w, photo_h), False)
        return img_resized

    bottom_extra_pct = float(caption_cfg.get("bottom_space_pct", 5.0)) / 100.0
    bottom_extra_ratio = bottom_extra_pct if exif_print != "印字なし" else 0.0
    avail_w = max(10, int(canvas_w * (1.0 - pad_ratio * 2)))
    avail_h = max(10, int(canvas_h * (1.0 - pad_ratio * 2 - bottom_extra_ratio)))

    scale_inner = min(avail_w / orig_w, avail_h / orig_h)
    photo_w = max(1, int(orig_w * scale_inner))
    photo_h = max(1, int(orig_h * scale_inner))

    photo_img = base_img.resize((photo_w, photo_h), Image.Resampling.LANCZOS)

    if wm_place == "写真の内側":
        photo_img = paste_watermarks_on_surface(photo_img, wm_configs, max(photo_w, photo_h), False)

    if frame_style == "黒枠":
        canvas = Image.new("RGB", (canvas_w, canvas_h), (14, 14, 16))
    elif frame_style.startswith("ブラー"):
        canvas = generate_blurred_background(base_img, canvas_w, canvas_h, frame_style, blur_strength, blur_bright)
    else:
        canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))

    paste_x = (canvas_w - photo_w) // 2
    if exif_print != "印字なし":
        paste_y = int((canvas_h - canvas_h * bottom_extra_ratio - photo_h) // 2)
    else:
        paste_y = (canvas_h - photo_h) // 2

    canvas.paste(photo_img, (paste_x, paste_y))

    is_light_bg = (
        frame_style in ["白枠", "枠なし"]
        or (frame_style == "ブラー(明・すりガラス)" and blur_bright >= -10)
        or blur_bright >= 25
    )

    if wm_place == "枠の外側":
        canvas = paste_watermarks_on_surface(canvas, wm_configs, max(canvas_w, canvas_h), is_light_bg)

    if exif_print != "印字なし":
        draw = ImageDraw.Draw(canvas)
        main_color = (28, 28, 30) if is_light_bg else (240, 240, 245)
        sub_color = (95, 95, 105) if is_light_bg else (185, 185, 195)

        cam_name = meta.get("camera", "")
        lens_name = meta.get("lens", "")
        for rule in caption_cfg.get("replace_rules", "").splitlines():
            if "=" in rule:
                k, v = rule.split("=", 1)
                cam_name = cam_name.replace(k.strip(), v.strip())
                lens_name = lens_name.replace(k.strip(), v.strip())

        line1_parts = []
        if caption_cfg.get("show_camera", True) and cam_name:
            line1_parts.append(cam_name)
        if caption_cfg.get("show_lens", True) and lens_name:
            line1_parts.append(lens_name)
        custom_txt = caption_cfg.get("custom_text", "").strip()
        if custom_txt:
            line1_parts.append(custom_txt)

        line2_parts = []
        if caption_cfg.get("show_focal", False) and meta.get("focal"):
            line2_parts.append(meta["focal"])
        if caption_cfg.get("show_fnumber", False) and meta.get("fnumber"):
            line2_parts.append(meta["fnumber"])
        if caption_cfg.get("show_shutter", False) and meta.get("shutter"):
            line2_parts.append(meta["shutter"])
        if caption_cfg.get("show_iso", False) and meta.get("iso"):
            line2_parts.append(meta["iso"])
        if caption_cfg.get("show_date", False) and meta.get("date_str"):
            line2_parts.append(meta["date_str"])

        line1_str = "  |  ".join(line1_parts)
        line2_str = "   ".join(line2_parts)

        font_scale = float(caption_cfg.get("font_scale_pct", 100.0)) / 100.0
        bottom_space_top = paste_y + photo_h
        bottom_space_h = max(16, canvas_h - bottom_space_top)
        font_size_main = max(10, int(target_long * 0.0155 * font_scale))
        font_size_sub = max(8, int(target_long * 0.0125 * font_scale))
        f_main = load_font(caption_cfg.get("font_path", ""), font_size_main)
        f_sub = load_font(caption_cfg.get("font_path", ""), font_size_sub)

        if exif_print == "センター2段":
            if line1_str and line2_str:
                y1 = bottom_space_top + int(bottom_space_h * 0.33)
                y2 = y1 + int(font_size_main * 1.45)
                draw.text((canvas_w // 2, y1), line1_str, font=f_main, fill=main_color, anchor="mm")
                draw.text((canvas_w // 2, y2), line2_str, font=f_sub, fill=sub_color, anchor="mm")
            elif line1_str or line2_str:
                txt = line1_str or line2_str
                ym = bottom_space_top + bottom_space_h // 2
                draw.text((canvas_w // 2, ym), txt, font=f_main, fill=main_color, anchor="mm")
        else:
            ym = bottom_space_top + bottom_space_h // 2
            if line1_str:
                draw.text((paste_x, ym), line1_str, font=f_main, fill=main_color, anchor="lm")
            if line2_str:
                draw.text((paste_x + photo_w, ym), line2_str, font=f_sub, fill=sub_color, anchor="rm")

    return canvas


def place_on_fixed_stage(img: Image.Image, stage_w: int, stage_h: int, bg_rgb=(20, 22, 27)) -> Image.Image:
    working = img.copy()
    working.thumbnail((stage_w, stage_h), Image.Resampling.LANCZOS)
    stage = Image.new("RGB", (stage_w, stage_h), bg_rgb)
    ox = (stage_w - working.width) // 2
    oy = (stage_h - working.height) // 2
    stage.paste(working, (ox, oy))
    return stage


def _draw_preview_outline(stage_img: Image.Image, content_size) -> Image.Image:
    stage_w, stage_h = stage_img.size
    cw, ch = int(content_size[0]), int(content_size[1])
    if stage_w <= 0 or stage_h <= 0 or cw <= 0 or ch <= 0:
        return stage_img.copy()

    dummy = Image.new("RGB", (cw, ch))
    dummy.thumbnail((stage_w, stage_h), Image.Resampling.LANCZOS)
    tw, th = dummy.size
    dummy.close()

    if tw <= 0 or th <= 0:
        return stage_img.copy()

    ox = (stage_w - tw) // 2
    oy = (stage_h - th) // 2

    base_rgba = stage_img.convert("RGBA")
    overlay = Image.new("RGBA", (stage_w, stage_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    draw.rectangle(
        [ox, oy, ox + tw - 1, oy + th - 1],
        outline=(255, 255, 255, 26),
        width=1
    )
    composited = Image.alpha_composite(base_rgba, overlay)
    return composited.convert("RGB")


def make_simulated_opposite_orientation(img: Image.Image) -> Image.Image:
    w, h = img.size
    if w >= h:
        target_w = max(10, int(h * (2.0 / 3.0)))
        left = max(0, (w - target_w) // 2)
        return img.crop((left, 0, left + target_w, h))
    else:
        target_h = max(10, int(w * (2.0 / 3.0)))
        top = max(0, (h - target_h) // 2)
        return img.crop((0, top, w, top + target_h))


def build_filtered_exif_bytes(meta: dict, exif_mode: str, corrected_dt: datetime, copyright_str: str):
    """全モードを例外保護し、不正タグ混入時でも書き出しスレッドを止めない安全なEXIF再構築"""
    if exif_mode == "④全削除":
        return None

    try:
        dt_str = corrected_dt.strftime("%Y:%m:%d %H:%M:%S").encode("utf-8")
        subsec_bytes = str(meta.get("subsec", "000")).encode("utf-8")
        raw = meta.get("raw_exif")

        if exif_mode == "①納品最適(日時のみ)" or not raw:
            zeroth = {piexif.ImageIFD.Orientation: 1, piexif.ImageIFD.DateTime: dt_str}
            exif_ifd = {
                piexif.ExifIFD.DateTimeOriginal: dt_str,
                piexif.ExifIFD.DateTimeDigitized: dt_str,
                piexif.ExifIFD.SubSecTimeOriginal: subsec_bytes,
            }
            if copyright_str:
                c_bytes = copyright_str.encode("utf-8")
                zeroth[piexif.ImageIFD.Copyright] = c_bytes
                zeroth[piexif.ImageIFD.Artist] = c_bytes
            return piexif.dump({"0th": zeroth, "Exif": exif_ifd, "GPS": {}, "1st": {}, "thumbnail": None})

        if exif_mode == "②カメラ維持":
            orig_0th = raw.get("0th", {})
            orig_exif = raw.get("Exif", {})
            zeroth = {piexif.ImageIFD.Orientation: 1, piexif.ImageIFD.DateTime: dt_str}
            for tag in [piexif.ImageIFD.Make, piexif.ImageIFD.Model]:
                if tag in orig_0th:
                    zeroth[tag] = orig_0th[tag]
            if copyright_str:
                c_bytes = copyright_str.encode("utf-8")
                zeroth[piexif.ImageIFD.Copyright] = c_bytes
                zeroth[piexif.ImageIFD.Artist] = c_bytes

            exif_ifd = {
                piexif.ExifIFD.DateTimeOriginal: dt_str,
                piexif.ExifIFD.DateTimeDigitized: dt_str,
                piexif.ExifIFD.SubSecTimeOriginal: subsec_bytes,
            }
            for tag in [
                piexif.ExifIFD.ExposureTime, piexif.ExifIFD.FNumber,
                piexif.ExifIFD.ISOSpeedRatings, piexif.ExifIFD.FocalLength, piexif.ExifIFD.LensModel
            ]:
                if tag in orig_exif:
                    exif_ifd[tag] = orig_exif[tag]
            return piexif.dump({"0th": zeroth, "Exif": exif_ifd, "GPS": {}, "1st": {}, "thumbnail": None})

        # ③完全維持
        copied = dict(raw)
        copied["0th"] = dict(raw.get("0th", {}))
        copied["Exif"] = dict(raw.get("Exif", {}))
        copied["0th"][piexif.ImageIFD.Orientation] = 1
        copied["0th"][piexif.ImageIFD.DateTime] = dt_str
        copied["Exif"][piexif.ExifIFD.DateTimeOriginal] = dt_str
        if copyright_str:
            copied["0th"][piexif.ImageIFD.Copyright] = copyright_str.encode("utf-8")
        return piexif.dump(copied)
    except Exception:
        return None

def generate_contact_sheets(entries, delivery_root, event_name, total_count, earliest_dt=None) -> int:
    if not entries:
        return 0

    COLS = 6
    ROWS = 6
    PER_PAGE = COLS * ROWS
    CELL = 400
    LABEL_H = 36
    PHOTO_AREA_H = CELL - LABEL_H  # 364px
    PERF_BAND_H = 36
    HEADER_H = 100
    FOOTER_H = 60
    STRIP_H = PERF_BAND_H + CELL + PERF_BAND_H  # フィルム1本分（帯＋コマ＋帯）= 472px

    SHEET_W = COLS * CELL  # 2400px

    BG_COLOR = (11, 11, 11)          # #0b0b0b
    PERF_COLOR = (51, 51, 51)        # #333333
    GRID_LINE_COLOR = (58, 58, 58)   # #3a3a3a
    HEADER_MAIN_COLOR = (242, 242, 242)  # #f2f2f2
    HEADER_SUB_COLOR = (204, 204, 204)   # #cccccc
    AMBER_COLOR = (240, 161, 60)     # #f0a13c

    PHOTO_PAD = 8
    PHOTO_MAX_W = CELL - PHOTO_PAD * 2
    PHOTO_MAX_H = PHOTO_AREA_H - PHOTO_PAD * 2
    HEADER_PAD_X = 32

    # 日本語フォント候補（シート内の「全○枚」やイベント名が文字化けしないよう優先する）
    _JP_FONT_CANDIDATES = [
        # Windows標準の日本語フォント
        "C:/Windows/Fonts/YuGothM.ttc",
        "C:/Windows/Fonts/YuGothB.ttc",
        "C:/Windows/Fonts/meiryo.ttc",
        "C:/Windows/Fonts/msgothic.ttc",
        # macOS標準の日本語フォント
        "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        # Linux (Noto Sans CJK)
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    ]
    _jp_font_cache = {}

    def _safe_font(sz: int):
        if sz in _jp_font_cache:
            return _jp_font_cache[sz]
        font_obj = None
        for cand in _JP_FONT_CANDIDATES:
            if os.path.exists(cand):
                try:
                    font_obj = ImageFont.truetype(cand, max(10, int(sz)))
                    break
                except Exception:
                    continue
        if font_obj is None:
            try:
                font_obj = load_font("", sz)
            except Exception:
                font_obj = ImageFont.load_default()
        _jp_font_cache[sz] = font_obj
        return font_obj

    def _measure_text(draw_obj: ImageDraw.ImageDraw, txt: str, font_obj):
        bbox = draw_obj.textbbox((0, 0), txt, font=font_obj)
        return bbox[2] - bbox[0], bbox[3] - bbox[1]

    def _draw_anchored(draw_obj: ImageDraw.ImageDraw, xy, txt: str, font_obj, fill, anchor: str):
        try:
            draw_obj.text(xy, txt, font=font_obj, fill=fill, anchor=anchor)
        except ValueError:
            tw, th = _measure_text(draw_obj, txt, font_obj)
            x, y = xy
            if anchor.startswith("r"):
                x -= tw
            elif anchor.startswith("m"):
                x -= tw // 2
            if anchor.endswith("m"):
                y -= th // 2
            elif anchor.endswith("b"):
                y -= th
            draw_obj.text((x, y), txt, font=font_obj, fill=fill)

    def _fit_text(draw_obj: ImageDraw.ImageDraw, txt: str, max_w: int, start_sz: int, min_sz: int, step: int = 1):
        font_obj = _safe_font(min_sz)
        sz = start_sz
        while sz >= min_sz:
            cand_font = _safe_font(sz)
            tw, _ = _measure_text(draw_obj, txt, cand_font)
            if tw <= max_w:
                return txt, cand_font
            sz -= step
        font_obj = _safe_font(min_sz)
        tw, _ = _measure_text(draw_obj, txt, font_obj)
        if tw <= max_w:
            return txt, font_obj
        ellipsis = "..."
        trimmed = txt
        while trimmed:
            trimmed = trimmed[:-1]
            cand = trimmed + ellipsis
            cw, _ = _measure_text(draw_obj, cand, font_obj)
            if cw <= max_w:
                return cand, font_obj
        return ellipsis, font_obj

    def _draw_perf_band(draw_obj: ImageDraw.ImageDraw, band_top: int):
        hole_w, hole_h, hole_r = 26, 16, 5
        y0 = band_top + (PERF_BAND_H - hole_h) // 2
        y1 = y0 + hole_h - 1
        x = 26
        while x + hole_w <= SHEET_W:
            draw_obj.rounded_rectangle([x, y0, x + hole_w - 1, y1], radius=hole_r, fill=PERF_COLOR)
            x += 52

    root_path = Path(delivery_root)
    total_pages = (len(entries) + PER_PAGE - 1) // PER_PAGE
    ev_str = str(event_name or "")
    total_str = f"全{total_count}枚"

    for page_idx in range(total_pages):
        page_entries = entries[page_idx * PER_PAGE:(page_idx + 1) * PER_PAGE]
        rows_used = (len(page_entries) + COLS - 1) // COLS
        grid_top = HEADER_H + PERF_BAND_H
        grid_bottom = HEADER_H + rows_used * STRIP_H - PERF_BAND_H
        sheet_h = HEADER_H + rows_used * STRIP_H + FOOTER_H
        sheet = Image.new("RGB", (SHEET_W, sheet_h), BG_COLOR)
        try:
            draw = ImageDraw.Draw(sheet)

            # ヘッダー（左: イベント名 / 右: 総枚数）
            header_cy = HEADER_H // 2
            f_total = _safe_font(28)
            total_w, _ = _measure_text(draw, total_str, f_total)
            _draw_anchored(draw, (SHEET_W - HEADER_PAD_X, header_cy), total_str, f_total, HEADER_SUB_COLOR, "rm")

            avail_ev_w = max(120, SHEET_W - HEADER_PAD_X * 2 - total_w - 32)
            fitted_ev, f_ev = _fit_text(draw, ev_str, avail_ev_w, start_sz=46, min_sz=28, step=2)
            _draw_anchored(draw, (HEADER_PAD_X, header_cy), fitted_ev, f_ev, HEADER_MAIN_COLOR, "lm")

            # 写真のある行だけをフィルムの帯として描く（各行の上下にパーフォレーション帯）
            for r_idx in range(rows_used):
                strip_top = HEADER_H + r_idx * STRIP_H
                _draw_perf_band(draw, strip_top)
                _draw_perf_band(draw, strip_top + PERF_BAND_H + CELL)

            # 各セルの写真サムネイルと下部アンバー色ファイル名ラベル
            for slot_idx, (img_path, out_fname) in enumerate(page_entries):
                r_idx, c_idx = divmod(slot_idx, COLS)
                cell_x = c_idx * CELL
                cell_y = HEADER_H + r_idx * STRIP_H + PERF_BAND_H

                try:
                    with Image.open(img_path) as raw_im:
                        try:
                            raw_im.draft("RGB", (CELL, CELL))
                        except Exception:
                            pass
                        transposed = ImageOps.exif_transpose(raw_im)
                        try:
                            work_im = transposed.convert("RGB")
                        finally:
                            if transposed is not raw_im:
                                transposed.close()
                    try:
                        work_im.thumbnail((PHOTO_MAX_W, PHOTO_MAX_H), Image.Resampling.LANCZOS)
                        px = cell_x + (CELL - work_im.width) // 2
                        py = cell_y + (PHOTO_AREA_H - work_im.height) // 2
                        sheet.paste(work_im, (px, py))
                    finally:
                        work_im.close()
                except Exception:
                    pass

                label_txt = str(out_fname or "")
                fitted_lbl, f_lbl = _fit_text(draw, label_txt, CELL - 16, start_sz=21, min_sz=12, step=1)
                lbl_cx = cell_x + CELL // 2
                lbl_cy = cell_y + PHOTO_AREA_H + (LABEL_H - 2) // 2
                _draw_anchored(draw, (lbl_cx, lbl_cy), fitted_lbl, f_lbl, AMBER_COLOR, "mm")

            # セル区切り線（写真のある行の範囲だけ、幅2px）
            for r_idx in range(rows_used):
                y0 = HEADER_H + r_idx * STRIP_H + PERF_BAND_H
                draw.rectangle([0, y0, SHEET_W - 1, y0 + 1], fill=GRID_LINE_COLOR)
                y_edge = y0 + CELL - 2
                draw.rectangle([0, y_edge, SHEET_W - 1, y_edge + 1], fill=GRID_LINE_COLOR)

            draw.rectangle([0, grid_top, 1, grid_bottom - 1], fill=GRID_LINE_COLOR)
            for c_idx in range(COLS):
                x_edge = (c_idx + 1) * CELL - 2
                draw.rectangle([x_edge, grid_top, x_edge + 1, grid_bottom - 1], fill=GRID_LINE_COLOR)

            # フッター（ページ番号 1 / 3 形式）
            footer_cy = sheet_h - FOOTER_H // 2
            f_page = _safe_font(24)
            page_str = f"{page_idx + 1} / {total_pages}"
            _draw_anchored(draw, (SHEET_W // 2, footer_cy), page_str, f_page, HEADER_SUB_COLOR, "mm")

            out_sheet_path = root_path / f"000_contact_{page_idx + 1:02d}.jpg"
            sheet_dt = None
            if earliest_dt is not None:
                sheet_dt = earliest_dt - timedelta(seconds=10 * (total_pages - page_idx))
            saved = False
            if sheet_dt is not None:
                try:
                    dt_str = sheet_dt.strftime("%Y:%m:%d %H:%M:%S").encode("utf-8")
                    exif_bytes = piexif.dump({
                        "0th": {piexif.ImageIFD.DateTime: dt_str},
                        "Exif": {
                            piexif.ExifIFD.DateTimeOriginal: dt_str,
                            piexif.ExifIFD.DateTimeDigitized: dt_str,
                            piexif.ExifIFD.SubSecTimeOriginal: b"000",
                        },
                        "GPS": {}, "1st": {}, "thumbnail": None,
                    })
                    sheet.save(str(out_sheet_path), "JPEG", quality=88, exif=exif_bytes)
                    saved = True
                except Exception:
                    saved = False
            if not saved:
                sheet.save(str(out_sheet_path), "JPEG", quality=88)
            if sheet_dt is not None:
                try:
                    ts = sheet_dt.timestamp()
                    os.utime(out_sheet_path, (ts, ts))
                except Exception:
                    pass
        finally:
            sheet.close()

    return total_pages




# ==========================================
# GUI コンポーネント: スリム・パターン行アイテム
# ==========================================

BaseWindowClass = ctk.CTk
if DND_AVAILABLE:
    class DnDCTk(ctk.CTk, TkinterDnD.DnDWrapper):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.TkdndVersion = TkinterDnD._require(self)
    BaseWindowClass = DnDCTk


class PatternListItem(ctk.CTkFrame):
    def __init__(self, master, data: dict, on_select_cb, on_delete_cb):
        super().__init__(master, fg_color=COLOR_ELEVATED, corner_radius=5, border_width=1, border_color=COLOR_BORDER, height=28)
        self.pack_propagate(False)

        self.data = dict(data)
        self.data.setdefault("blur_bright", 0.0)
        self.data.setdefault("blur_strength", 100.0)
        self.on_select_cb = on_select_cb
        self.on_delete_cb = on_delete_cb

        self.enabled_var = ctk.BooleanVar(value=self.data.get("enabled", True))
        self.chk = ctk.CTkCheckBox(
            self, text="", variable=self.enabled_var, width=18, height=18,
            checkbox_width=15, checkbox_height=15, corner_radius=3,
            border_width=2, fg_color=COLOR_ACCENT, command=self._on_check_toggle
        )
        self.chk.pack(side="left", padx=(8, 6))

        self.folder_lbl = ctk.CTkLabel(
            self, text="", width=148, height=20, anchor="w",
            font=ui_font(12, "bold"), text_color=COLOR_TEXT_MAIN
        )
        self.folder_lbl.pack(side="left", padx=(0, 6))

        self.del_btn = ctk.CTkButton(
            self, text="×", width=22, height=20, corner_radius=4,
            fg_color="transparent", hover_color="#7f1d1d", text_color=COLOR_TEXT_MUTED,
            font=ui_font(12, "bold"), command=lambda: self.on_delete_cb(self)
        )
        self.del_btn.pack(side="right", padx=6)

        self.summary_lbl = ctk.CTkLabel(
            self, text="", height=20, anchor="w",
            font=ui_font(11), text_color=COLOR_TEXT_SUB
        )
        self.summary_lbl.pack(side="left", fill="x", expand=True, padx=4)

        for widget in (self, self.folder_lbl, self.summary_lbl):
            widget.bind("<Button-1>", lambda e: self.on_select_cb(self))

        self.refresh_labels()

    def _on_check_toggle(self):
        self.data["enabled"] = self.enabled_var.get()
        self.on_select_cb(self)

    def refresh_labels(self):
        d = self.data
        self.folder_lbl.configure(text=d.get("folder", "Output"))

        frame_short = {
            "枠なし": "枠なし",
            "白枠": "白枠",
            "黒枠": "黒枠",
            "ブラー(明・すりガラス)": "ブラー(明)",
            "ブラー(標準・そのまま)": "ブラー(標準)",
            "ブラー(暗・シネマ風)": "ブラー(暗)",
        }.get(d.get("frame_style", "枠なし"), d.get("frame_style", "枠なし"))

        pad_short = d.get("padding", "なし").split("(")[0]
        wm_short = {"WMなし": "WM:なし", "写真の内側": "WM:内側", "枠の外側": "WM:枠外"}.get(d.get("wm_place", ""), "WM:なし")
        exif_short = "" if d.get("exif_print", "印字なし") == "印字なし" else " · EXIF文字"

        summary = f"{d.get('aspect', '元比率')}  ·  {frame_short} (余白:{pad_short})  ·  {wm_short}{exif_short}  ·  {d.get('resolution', 'オリジナル')}"
        self.summary_lbl.configure(text=summary)

    def set_selected(self, selected: bool):
        if selected:
            self.configure(fg_color=COLOR_ACTIVE_ROW, border_color=COLOR_ACCENT)
        else:
            self.configure(fg_color=COLOR_ELEVATED, border_color=COLOR_BORDER)


# ==========================================
# メインウィンドウ (v4.7.2)
# ==========================================

class PhotoDeliveryApp(BaseWindowClass):
    def __init__(self):
        super().__init__()
        self.title("Instant Delivery & SNS Studio  —  v4.7.2")

        screen_w = max(800, int(self.winfo_screenwidth()))
        screen_h = max(600, int(self.winfo_screenheight()))
        init_w = min(1440, screen_w - 40) if screen_w > 1040 else max(800, screen_w - 16)
        init_h = min(880, screen_h - 80) if screen_h > 660 else max(560, screen_h - 48)
        self.geometry(f"{init_w}x{init_h}")

        min_w = min(1100, init_w)
        min_h = min(580, init_h)
        self.minsize(min_w, min_h)
        self.configure(fg_color=COLOR_BG)

        self.image_files = []
        self.pattern_items = []
        self.selected_item = None
        self._updating_inspector = False

        self.wm_slot_widgets = []
        self.wm_slot_frames = []
        self.camera_offset_widgets = {}

        self.preview_debounce_id = None
        self.single_preview_index = 0
        self.sample_landscape = create_sample_dummy_image(is_portrait=False)
        self.sample_portrait = create_sample_dummy_image(is_portrait=True)
        self._cached_dual_sources = None
        self._cached_single_source = None
        self._exif_cache = {}
        self._dual_land_index = 0
        self._dual_port_index = 0
        self._dual_active = "land"
        self._orientation_lists_cache = None
        self._last_preview_mode = "縦横向き比較"
        self._last_stage_size = (0, 0)
        self._zoom_level = 0
        self._zoom_center = (0.5, 0.5)
        self._zoom_cache_img = None
        self._zoom_cache_key = None
        self._zoom_stage_size = (0, 0)
        self._zoom_view_rect = (0.0, 0.0, 1.0, 1.0)
        self._pan_drag = None
        self._zoom_anim = None
        self._zoom_anim_id = None
        self._export_cancel_event = threading.Event()
        self._is_exporting = False

        self._build_ui()
        self.bind("<Left>", self._on_arrow_key)
        self.bind("<Right>", self._on_arrow_key)

        if not self._restore_autosave_if_exists():
            self._load_default_patterns()
        self._last_preview_mode = self.preview_layout_mode.get()

        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.schedule_preview_update()

    def _build_ui(self):
        top_bar = ctk.CTkFrame(self, height=36, fg_color=COLOR_SURFACE, corner_radius=0)
        top_bar.pack(fill="x", padx=0, pady=(0, 6))
        top_bar.pack_propagate(False)

        ctk.CTkLabel(
            top_bar, text="INSTANT DELIVERY & SNS STUDIO", height=24,
            font=ui_font(13, "bold"), text_color=COLOR_TEXT_MAIN
        ).pack(side="left", padx=16)

        ctk.CTkLabel(
            top_bar, text="v4.7.2", height=24, font=ui_font(11), text_color=COLOR_TEXT_MUTED
        ).pack(side="left")

        self.pro_mode_var = ctk.BooleanVar(value=True)
        ctk.CTkSwitch(
            top_bar, text="詳細パネル", variable=self.pro_mode_var,
            font=ui_font(11), width=40, height=20, progress_color=COLOR_ACCENT,
            command=self._toggle_ui_mode
        ).pack(side="right", padx=16)

        for label, cmd in [
            ("プリセット保存", self.save_preset),
            ("プリセット読込", self.load_preset),
            ("専用fontsフォルダ", lambda: open_folder(str(LOCAL_FONTS_DIR)))
        ]:
            ctk.CTkButton(
                top_bar, text=label, width=108, height=24, corner_radius=4,
                fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER,
                font=ui_font(11), command=cmd
            ).pack(side="right", padx=3)

        main_body = ctk.CTkFrame(self, fg_color="transparent")
        main_body.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        self.left_pane = ctk.CTkFrame(main_body, width=580, fg_color="transparent")
        self.left_pane.pack(side="left", fill="y", expand=False, padx=(0, 10))
        self.left_pane.pack_propagate(False)

        self.right_pane = ctk.CTkFrame(
            main_body, fg_color=COLOR_SURFACE, corner_radius=6, border_width=1, border_color=COLOR_BORDER
        )
        self.right_pane.pack(side="right", fill="both", expand=True)
        self.right_pane.pack_propagate(False)

        self._build_left_pane()
        self._build_right_preview_pane()
        self._register_drop_recursive(self)

    def _on_arrow_key(self, event):
        try:
            focused = self.focus_get()
        except Exception:
            focused = None

        if focused is not None:
            if isinstance(focused, (tk.Entry, tk.Text, ctk.CTkEntry, ctk.CTkTextbox, ctk.CTkComboBox)):
                return
            try:
                w_class = focused.winfo_class()
            except Exception:
                w_class = ""
            if "Entry" in w_class or "Text" in w_class or w_class in ("Spinbox", "TSpinbox", "TCombobox"):
                return

        if event.keysym == "Left":
            self._prev_photo()
        elif event.keysym == "Right":
            self._next_photo()

    def _register_drop_recursive(self, widget):
        if not DND_AVAILABLE or widget is None:
            return
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._on_drop_files)
        except Exception:
            pass
        try:
            children = widget.winfo_children()
        except Exception:
            children = []
        for child in children:
            self._register_drop_recursive(child)

    def _make_dropdown(self, parent, values, width=115, command=None):
        return ctk.CTkOptionMenu(
            parent, values=values, width=width, height=26, corner_radius=4,
            dynamic_resizing=False, fg_color=COLOR_INPUT,
            button_color=COLOR_INPUT, button_hover_color=COLOR_INPUT_HOVER,
            dropdown_fg_color=COLOR_ELEVATED, font=ui_font(11), dropdown_font=ui_font(11),
            command=command
        )

    def _bind_press_feedback(self, btn, normal_color: str, press_color: str):
        def _on_press(_event=None):
            try:
                if str(btn.cget("state")) == "disabled":
                    return
                if btn.cget("fg_color") != press_color:
                    btn.configure(fg_color=press_color)
            except Exception:
                pass

        def _on_release(_event=None):
            try:
                if str(btn.cget("state")) == "disabled":
                    return
                if btn.cget("fg_color") != normal_color:
                    btn.configure(fg_color=normal_color)
            except Exception:
                pass

        for target in (btn, getattr(btn, "_canvas", None), getattr(btn, "_text_label", None)):
            if target is None:
                continue
            try:
                target.bind("<ButtonPress-1>", _on_press, add="+")
                target.bind("<ButtonRelease-1>", _on_release, add="+")
                target.bind("<Leave>", _on_release, add="+")
            except Exception:
                pass

    def _build_left_pane(self):
        sec1 = ctk.CTkFrame(self.left_pane, fg_color=COLOR_SURFACE, corner_radius=6)
        sec1.pack(fill="x", pady=(0, 6))

        r_dnd = ctk.CTkFrame(sec1, fg_color="transparent")
        r_dnd.pack(fill="x", padx=10, pady=(6, 4))

        dnd_text = "フォルダまたは画像をここにドロップ" if DND_AVAILABLE else "右のボタンから写真を選択"
        self.drop_label = ctk.CTkLabel(
            r_dnd, text=dnd_text, height=28, fg_color=COLOR_BG, corner_radius=4,
            font=ui_font(11, "bold"), text_color=COLOR_TEXT_SUB
        )
        self.drop_label.pack(side="left", fill="x", expand=True, padx=(0, 6))

        if DND_AVAILABLE:
            self.drop_label.drop_target_register(DND_FILES)
            self.drop_label.dnd_bind("<<Drop>>", self._on_drop_files)

        folder_btn = ctk.CTkButton(
            r_dnd, text="フォルダ選択", width=92, height=28, corner_radius=4,
            fg_color=COLOR_PRIMARY_BTN, hover_color=COLOR_PRIMARY_HOVER, font=ui_font(11, "bold"),
            command=self.select_folder
        )
        self._bind_press_feedback(folder_btn, COLOR_PRIMARY_BTN, COLOR_PRIMARY_PRESS)
        folder_btn.pack(side="left", padx=2)
        file_btn = ctk.CTkButton(
            r_dnd, text="画像選択", width=74, height=28, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(11),
            command=self.select_files
        )
        self._bind_press_feedback(file_btn, COLOR_INPUT, COLOR_INPUT_PRESS)
        file_btn.pack(side="left", padx=(2, 0))

        r_opt = ctk.CTkFrame(sec1, fg_color="transparent")
        r_opt.pack(fill="x", padx=8, pady=(0, 6))

        ctk.CTkLabel(r_opt, text="イベント名", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(0, 3))
        self.event_name_entry = ctk.CTkEntry(
            r_opt, width=90, height=24, corner_radius=4,
            fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11)
        )
        self.event_name_entry.insert(0, f"{datetime.now().strftime('%Y%m%d')}_Event")
        self.event_name_entry.pack(side="left", padx=(0, 4))

        ctk.CTkLabel(r_opt, text="順序", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(0, 3))
        self.sort_mode_cb = self._make_dropdown(
            r_opt, ["EXIF撮影日時順(ズレ補正対応)", "元のファイル名順", "リネームしない(元名維持)"], width=168
        )
        self.sort_mode_cb.configure(height=24)
        self.sort_mode_cb.pack(side="left", padx=(0, 4))

        self.zip_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            r_opt, text="ZIP化", variable=self.zip_var, width=48, height=22,
            checkbox_width=15, checkbox_height=15, corner_radius=3, font=ui_font(11)
        ).pack(side="left", padx=2)

        self.contact_sheet_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            r_opt, text="コンタクトシート", variable=self.contact_sheet_var, width=96, height=22,
            checkbox_width=15, checkbox_height=15, corner_radius=3, font=ui_font(11)
        ).pack(side="left", padx=1)

        self.sync_time_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            r_opt, text="時刻同期", variable=self.sync_time_var, width=60, height=22,
            checkbox_width=15, checkbox_height=15, corner_radius=3, font=ui_font(11)
        ).pack(side="left", padx=(2, 0))

        sec2 = ctk.CTkFrame(self.left_pane, fg_color=COLOR_SURFACE, corner_radius=6)
        sec2.pack(fill="x", pady=(0, 6))

        l_head = ctk.CTkFrame(sec2, fg_color="transparent")
        l_head.pack(fill="x", padx=10, pady=(5, 2))
        ctk.CTkLabel(
            l_head, text="同時書き出しパターン", height=20, font=ui_font(12, "bold"), text_color=COLOR_TEXT_MAIN
        ).pack(side="left")
        ctk.CTkLabel(
            l_head, text="（行をクリックして編集）", height=20, font=ui_font(11), text_color=COLOR_TEXT_MUTED
        ).pack(side="left", padx=4)

        self.add_pat_btn = ctk.CTkButton(
            l_head, text="+ 追加", width=68, height=20, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(11, "bold"),
            command=self.add_empty_pattern
        )
        self.add_pat_btn.pack(side="right")

        self.list_scroll = ctk.CTkScrollableFrame(sec2, height=96, fg_color="transparent")
        # CTkScrollbar の既定長 (200) が一覧の高さを上書きしてしまうため、スクロールバー側にも同じ高さを指定する
        self.list_scroll._scrollbar.configure(height=96)
        self.list_scroll.pack(fill="x", padx=4, pady=(0, 4))

        self.inspector_tabs = ctk.CTkTabview(
            self.left_pane, fg_color=COLOR_SURFACE, corner_radius=6,
            segmented_button_fg_color=COLOR_BG,
            segmented_button_selected_color=COLOR_ACCENT,
            segmented_button_unselected_color=COLOR_ELEVATED
        )
        self.inspector_tabs.pack(fill="both", expand=True)

        tab_pat = self.inspector_tabs.add("パターン設定")
        tab_wm = self.inspector_tabs.add("ウォーターマーク")
        tab_cap = self.inspector_tabs.add("枠外EXIF印字")
        tab_cam = self.inspector_tabs.add("時刻補正・画質")

        self._build_pattern_inspector_tab(tab_pat)
        self._build_wm_tab(tab_wm)
        self._build_caption_tab(tab_cap)
        self._build_camera_tab(tab_cam)

    def _build_pattern_inspector_tab(self, parent):
        head_row = ctk.CTkFrame(parent, fg_color="transparent")
        head_row.pack(fill="x", padx=8, pady=(0, 3))

        ctk.CTkLabel(head_row, text="編集中:", height=18, font=ui_font(11), text_color=COLOR_TEXT_MUTED).pack(side="left")
        self.editing_title_lbl = ctk.CTkLabel(
            head_row, text="-", height=18, font=ui_font(12, "bold"), text_color=COLOR_ACCENT
        )
        self.editing_title_lbl.pack(side="left", padx=6)

        grid_card = ctk.CTkFrame(parent, fg_color=COLOR_ELEVATED, corner_radius=6)
        grid_card.pack(fill="x", padx=6, pady=2)

        for col in range(3):
            grid_card.grid_columnconfigure(col, weight=1, uniform="insp_col")

        def make_cell(r, c, label_txt):
            cell = ctk.CTkFrame(grid_card, fg_color="transparent")
            cell.grid(row=r, column=c, sticky="ew", padx=8, pady=3)
            ctk.CTkLabel(cell, text=label_txt, height=16, font=ui_font(11), text_color=COLOR_TEXT_SUB, anchor="w").pack(fill="x", pady=(0, 1))
            return cell

        c00 = make_cell(0, 0, "出力フォルダ名")
        self.insp_folder_entry = ctk.CTkEntry(
            c00, height=24, corner_radius=4, fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11)
        )
        self.insp_folder_entry.pack(fill="x")
        self.insp_folder_entry.bind("<KeyRelease>", lambda e: self._on_inspector_changed())

        c01 = make_cell(0, 1, "アスペクト比")
        self.insp_aspect_cb = self._make_dropdown(c01, ["元比率", "1:1", "4:5", "9:16"], command=lambda _: self._on_inspector_changed())
        self.insp_aspect_cb.configure(height=24)
        self.insp_aspect_cb.pack(fill="x")

        c02 = make_cell(0, 2, "出力解像度 (長辺)")
        self.insp_res_cb = self._make_dropdown(
            c02, ["オリジナル", "4096px", "3000px", "2160px", "1440px", "1080px"], command=lambda _: self._on_inspector_changed()
        )
        self.insp_res_cb.configure(height=24)
        self.insp_res_cb.pack(fill="x")

        c10 = make_cell(1, 0, "枠・背景スタイル")
        self.insp_frame_cb = self._make_dropdown(
            c10, ["枠なし", "白枠", "黒枠", "ブラー(明・すりガラス)", "ブラー(標準・そのまま)", "ブラー(暗・シネマ風)"],
            command=lambda _: self._on_inspector_changed()
        )
        self.insp_frame_cb.configure(height=24)
        self.insp_frame_cb.pack(fill="x")

        c11 = make_cell(1, 1, "四方余白 (マット幅)")
        self.insp_pad_cb = self._make_dropdown(
            c11, ["なし(0%)", "小(4%)", "中(7.5%)", "大(12.5%)"], command=lambda _: self._on_inspector_changed()
        )
        self.insp_pad_cb.configure(height=24)
        self.insp_pad_cb.pack(fill="x")

        c12 = make_cell(1, 2, "ロゴ(WM)の配置")
        self.insp_wm_cb = self._make_dropdown(
            c12, ["WMなし", "写真の内側", "枠の外側"], command=lambda _: self._on_inspector_changed()
        )
        self.insp_wm_cb.configure(height=24)
        self.insp_wm_cb.pack(fill="x")

        c20 = make_cell(2, 0, "枠外EXIF文字レイアウト")
        self.insp_exif_print_cb = self._make_dropdown(
            c20, ["印字なし", "センター2段", "左右スプリット"], command=lambda _: self._on_inspector_changed()
        )
        self.insp_exif_print_cb.configure(height=24)
        self.insp_exif_print_cb.pack(fill="x")

        c21 = make_cell(2, 1, "EXIFメタデータ保存")
        self.insp_exif_mode_cb = self._make_dropdown(
            c21, ["①納品最適(日時のみ)", "②カメラ維持", "③完全維持", "④全削除"], command=lambda _: self._on_inspector_changed()
        )
        self.insp_exif_mode_cb.configure(height=24)
        self.insp_exif_mode_cb.pack(fill="x")

        c22 = make_cell(2, 2, "ファイル名の印（任意）")
        self.insp_suffix_entry = ctk.CTkEntry(
            c22, height=24, corner_radius=4, fg_color=COLOR_INPUT,
            border_width=1, border_color=COLOR_BORDER, font=ui_font(11),
            placeholder_text="例: ロゴあり（空欄で付けない）"
        )
        self.insp_suffix_entry.pack(fill="x")
        self.insp_suffix_entry.bind("<KeyRelease>", lambda e: self._on_inspector_changed())

        blur_card = ctk.CTkFrame(parent, fg_color=COLOR_ELEVATED, corner_radius=6)
        blur_card.pack(fill="x", padx=6, pady=(5, 2))

        ctk.CTkLabel(
            blur_card, text="背景ブラー微調整 （枠・背景で『ブラー』選択時に有効）", height=16,
            font=ui_font(11, "bold"), text_color=COLOR_TEXT_SUB
        ).pack(anchor="w", padx=10, pady=(4, 1))

        b_row = ctk.CTkFrame(blur_card, fg_color="transparent")
        b_row.pack(fill="x", padx=10, pady=(1, 5))

        self.insp_blur_bright_slider = SliderEntryWidget(
            b_row, "明るさ(%)", min_val=-50.0, max_val=50.0, default_val=0.0,
            step=2.0, on_change_cb=self._on_inspector_changed, label_width=64
        )
        self.insp_blur_bright_slider.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self.insp_blur_strength_slider = SliderEntryWidget(
            b_row, "ぼかし量(%)", min_val=30.0, max_val=200.0, default_val=100.0,
            step=5.0, on_change_cb=self._on_inspector_changed, label_width=70
        )
        self.insp_blur_strength_slider.pack(side="left", fill="x", expand=True)

    def _build_wm_tab(self, parent):
        self._wm_slot_labels = []
        self._current_wm_idx = 0

        slot_bar = ctk.CTkFrame(parent, fg_color="transparent")
        slot_bar.pack(fill="x", padx=6, pady=(1, 4))

        bar_row1 = ctk.CTkFrame(slot_bar, fg_color="transparent")
        bar_row1.pack(fill="x")

        ctk.CTkLabel(bar_row1, text="編集スロット", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(2, 8))

        self.slot_selector = self._make_dropdown(
            bar_row1, values=["Slot 1"], width=185, command=self._switch_wm_slot_view
        )
        self.slot_selector.configure(height=24)
        self.slot_selector.set("Slot 1")
        self.slot_selector.pack(side="left", padx=(0, 4))

        ctk.CTkButton(
            bar_row1, text="+ 追加", width=54, height=24, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(11, "bold"),
            command=self._add_wm_slot
        ).pack(side="left", padx=2)

        ctk.CTkButton(
            bar_row1, text="削除", width=50, height=24, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color="#7f1d1d", font=ui_font(11),
            command=self._remove_current_wm_slot
        ).pack(side="left", padx=2)

        bar_row2 = ctk.CTkFrame(slot_bar, fg_color="transparent")
        bar_row2.pack(fill="x", pady=(4, 0))

        ctk.CTkLabel(bar_row2, text="名前", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(2, 8))

        self.wm_name_entry = ctk.CTkEntry(
            bar_row2, height=24, corner_radius=4, fg_color=COLOR_INPUT,
            border_width=1, border_color=COLOR_BORDER, font=ui_font(11),
            placeholder_text="スロット名（任意・イベント名など）"
        )
        self.wm_name_entry.pack(side="left", fill="x", expand=True)
        self.wm_name_entry.bind("<KeyRelease>", self._on_wm_name_edited)

        self.wm_panel_container = ctk.CTkFrame(parent, fg_color=COLOR_ELEVATED, corner_radius=6)
        self.wm_panel_container.pack(fill="both", expand=True, padx=6, pady=2)

        defaults = [
            {"enabled": True, "mode": "テキスト(フォント)", "text": "Photo by POGO", "pos": "右下", "size": 12.0, "margin": 2.0, "opacity": 90.0, "tracking": 8.0, "shadow": "弱"},
            {"enabled": False, "mode": "PNG", "text": "", "pos": "左下", "size": 10.0, "margin": 2.5, "opacity": 90.0, "tracking": 8.0, "shadow": "弱"},
            {"enabled": False, "mode": "PNG", "text": "", "pos": "右上", "size": 10.0, "margin": 2.5, "opacity": 90.0, "tracking": 8.0, "shadow": "なし"},
            {"enabled": False, "mode": "PNG", "text": "", "pos": "左上", "size": 10.0, "margin": 2.5, "opacity": 90.0, "tracking": 8.0, "shadow": "なし"},
        ]

        for d in defaults:
            self._create_wm_slot(d)

        self._refresh_wm_slot_labels()
        self._switch_wm_slot_view("Slot 1")

    def _create_wm_slot(self, d: dict):
        idx = len(self.wm_slot_widgets)
        slot_frame = ctk.CTkFrame(self.wm_panel_container, fg_color="transparent")
        self.wm_slot_frames.append(slot_frame)

        r1 = ctk.CTkFrame(slot_frame, fg_color="transparent")
        r1.pack(fill="x", padx=10, pady=(6, 3))

        en_var = ctk.BooleanVar(value=d.get("enabled", False))
        chk = ctk.CTkCheckBox(
            r1, text=f"Slot {idx+1} を有効化", variable=en_var, height=22,
            checkbox_width=16, checkbox_height=16, corner_radius=4,
            font=ui_font(12, "bold"), command=self.schedule_preview_update
        )
        chk.pack(side="left", padx=(0, 12))

        ctk.CTkLabel(r1, text="方式", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(4, 4))
        mode_cb = self._make_dropdown(r1, ["PNG", "テキスト(フォント)"], width=125)
        mode_cb.configure(height=24)
        mode_cb.set(d.get("mode", "PNG"))
        mode_cb.pack(side="left", padx=(0, 10))

        ctk.CTkLabel(r1, text="位置", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(4, 4))
        pos_cb = self._make_dropdown(r1, ["右下", "左下", "右上", "左上"], width=72, command=lambda _: self.schedule_preview_update())
        pos_cb.configure(height=24)
        pos_cb.set(d.get("position", d.get("pos", "右下")))
        pos_cb.pack(side="left", padx=(0, 10))

        ctk.CTkLabel(r1, text="影", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(4, 4))
        sh_cb = self._make_dropdown(r1, ["なし", "弱", "中", "強"], width=68, command=lambda _: self.schedule_preview_update())
        sh_cb.configure(height=24)
        sh_cb.set(d.get("shadow", "弱"))
        sh_cb.pack(side="left")

        r2 = ctk.CTkFrame(slot_frame, fg_color="transparent")
        r2.pack(fill="x", padx=10, pady=3)

        path_entry = ctk.CTkEntry(
            r2, width=180, height=24, corner_radius=4, fg_color=COLOR_INPUT,
            border_width=1, border_color=COLOR_BORDER, font=ui_font(11), placeholder_text="フォント / PNGパス"
        )
        path_entry.insert(0, d.get("path", d.get("font_path", "")))
        pick_btn = ctk.CTkButton(
            r2, text="フォント選択", width=96, height=24, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(11)
        )

        def on_mode_change(choice, btn=pick_btn):
            btn.configure(text="PNG参照" if choice == "PNG" else "フォント選択")
            self.schedule_preview_update()

        mode_cb.configure(command=on_mode_change)
        on_mode_change(mode_cb.get(), pick_btn)

        def handle_pick(entry=path_entry, m_cb=mode_cb):
            if m_cb.get() == "PNG":
                p = filedialog.askopenfilename(filetypes=[("PNG Image", "*.png"), ("All", "*.*")])
                if p:
                    entry.delete(0, "end")
                    entry.insert(0, p)
                    self.schedule_preview_update()
            else:
                FontPickerDialog(self, entry, on_change_callback=self.schedule_preview_update)

        pick_btn.configure(command=handle_pick)
        pick_btn.pack(side="left", padx=(0, 6))
        path_entry.pack(side="left", padx=(0, 10))
        path_entry.bind("<KeyRelease>", lambda e: self.schedule_preview_update())

        ctk.CTkLabel(r2, text="文字", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(2, 4))
        txt_entry = ctk.CTkEntry(
            r2, height=24, corner_radius=4, fg_color=COLOR_INPUT,
            border_width=1, border_color=COLOR_BORDER, font=ui_font(11), placeholder_text="Photo by ..."
        )
        txt_entry.insert(0, d.get("text", ""))
        txt_entry.pack(side="left", fill="x", expand=True)
        txt_entry.bind("<KeyRelease>", lambda e: self.schedule_preview_update())

        g_row1 = ctk.CTkFrame(slot_frame, fg_color="transparent")
        g_row1.pack(fill="x", padx=10, pady=(4, 2))

        size_slider = SliderEntryWidget(
            g_row1, "サイズ(%)", min_val=1.0, max_val=40.0, default_val=float(d.get("size_pct", d.get("size", 12.0))),
            step=0.5, on_change_cb=self.schedule_preview_update, label_width=68
        )
        size_slider.pack(side="left", fill="x", expand=True, padx=(0, 12))

        margin_slider = SliderEntryWidget(
            g_row1, "端余白(%)", min_val=-5.0, max_val=20.0, default_val=float(d.get("margin_pct", d.get("margin", 2.0))),
            step=0.5, on_change_cb=self.schedule_preview_update, label_width=68
        )
        margin_slider.pack(side="left", fill="x", expand=True)

        g_row2 = ctk.CTkFrame(slot_frame, fg_color="transparent")
        g_row2.pack(fill="x", padx=10, pady=(2, 6))

        opacity_slider = SliderEntryWidget(
            g_row2, "不透明度(%)", min_val=10.0, max_val=100.0, default_val=float(d.get("opacity_pct", 90.0)),
            step=1.0, on_change_cb=self.schedule_preview_update, label_width=68
        )
        opacity_slider.pack(side="left", fill="x", expand=True, padx=(0, 12))

        tracking_slider = SliderEntryWidget(
            g_row2, "文字間隔(%)", min_val=-5.0, max_val=50.0, default_val=float(d.get("tracking", 8.0)),
            step=1.0, on_change_cb=self.schedule_preview_update, label_width=68
        )
        tracking_slider.pack(side="left", fill="x", expand=True)

        self.wm_slot_widgets.append({
            "enabled": en_var, "mode": mode_cb, "path": path_entry, "text": txt_entry,
            "pos": pos_cb, "size": size_slider, "margin": margin_slider,
            "opacity": opacity_slider, "tracking": tracking_slider,
            "shadow": sh_cb, "pick_btn": pick_btn, "chk_label": chk,
            "name_var": ctk.StringVar(value=str(d.get("name", "")))
        })

    def _refresh_wm_slot_labels(self):
        labels = []
        seen = {}
        for i, w in enumerate(self.wm_slot_widgets):
            base = w["name_var"].get().strip() or f"Slot {i+1}"
            if base in seen:
                seen[base] += 1
                labels.append(f"{base} ({seen[base]})")
            else:
                seen[base] = 1
                labels.append(base)
        self._wm_slot_labels = labels
        self.slot_selector.configure(values=labels)
        for i, w in enumerate(self.wm_slot_widgets):
            w["chk_label"].configure(text=f"{labels[i]} を有効化")

    def _on_wm_name_edited(self, event=None):
        if not self.wm_slot_widgets:
            return
        idx = max(0, min(self._current_wm_idx, len(self.wm_slot_widgets) - 1))
        self.wm_slot_widgets[idx]["name_var"].set(self.wm_name_entry.get())
        self._refresh_wm_slot_labels()
        self.slot_selector.set(self._wm_slot_labels[idx])

    def _add_wm_slot(self):
        if len(self.wm_slot_widgets) >= WM_SLOT_MAX:
            messagebox.showwarning("上限", "ウォーターマークスロットは最大20枠までです。")
            return
        default_dict = {
            "enabled": False, "mode": "PNG", "text": "", "pos": "右下",
            "size_pct": 10.0, "margin_pct": 2.5, "opacity_pct": 90.0,
            "tracking": 8.0, "shadow": "弱", "path": "", "font_path": ""
        }
        self._create_wm_slot(default_dict)
        self._refresh_wm_slot_labels()
        new_label = self._wm_slot_labels[-1]
        self.slot_selector.set(new_label)
        self._switch_wm_slot_view(new_label)
        self.schedule_preview_update()

    def _remove_current_wm_slot(self):
        if len(self.wm_slot_widgets) <= WM_SLOT_MIN:
            messagebox.showwarning("確認", "最低1つのウォーターマークスロットが必要です。")
            return
        cur_val = self.slot_selector.get()
        if cur_val in self._wm_slot_labels:
            idx = self._wm_slot_labels.index(cur_val)
        else:
            idx = len(self.wm_slot_widgets) - 1

        idx = max(0, min(idx, len(self.wm_slot_widgets) - 1))

        self.wm_slot_frames[idx].destroy()
        self.wm_slot_frames.pop(idx)
        self.wm_slot_widgets.pop(idx)

        self._refresh_wm_slot_labels()
        target_idx = max(0, idx - 1)
        target_label = self._wm_slot_labels[target_idx]
        self.slot_selector.set(target_label)
        self._switch_wm_slot_view(target_label)
        self.schedule_preview_update()

    def _switch_wm_slot_view(self, selected_label: str):
        if selected_label in self._wm_slot_labels:
            idx = self._wm_slot_labels.index(selected_label)
        else:
            idx = 0
        idx = max(0, min(idx, len(self.wm_slot_frames) - 1))
        self._current_wm_idx = idx
        for i, frame in enumerate(self.wm_slot_frames):
            if i == idx:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        if hasattr(self, "wm_name_entry"):
            self.wm_name_entry.delete(0, "end")
            if self.wm_slot_widgets:
                name_val = self.wm_slot_widgets[idx]["name_var"].get()
                if name_val:
                    self.wm_name_entry.insert(0, name_val)

    def _build_caption_tab(self, parent):
        box = ctk.CTkFrame(parent, fg_color=COLOR_ELEVATED, corner_radius=6)
        box.pack(fill="both", expand=True, padx=6, pady=2)

        row1 = ctk.CTkFrame(box, fg_color="transparent")
        row1.pack(fill="x", padx=10, pady=(6, 4))

        ctk.CTkLabel(row1, text="印字項目", height=22, font=ui_font(11, "bold"), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(0, 8))
        self.cap_cam_var = ctk.BooleanVar(value=True)
        self.cap_lens_var = ctk.BooleanVar(value=True)
        self.cap_focal_var = ctk.BooleanVar(value=False)
        self.cap_fnum_var = ctk.BooleanVar(value=False)
        self.cap_ss_var = ctk.BooleanVar(value=False)
        self.cap_iso_var = ctk.BooleanVar(value=False)
        self.cap_date_var = ctk.BooleanVar(value=False)

        for label, var in [
            ("カメラ", self.cap_cam_var), ("レンズ", self.cap_lens_var),
            ("焦点距離", self.cap_focal_var), ("F値", self.cap_fnum_var),
            ("SS", self.cap_ss_var), ("ISO", self.cap_iso_var), ("日付", self.cap_date_var)
        ]:
            ctk.CTkCheckBox(
                row1, text=label, variable=var, width=56, height=22,
                checkbox_width=15, checkbox_height=15, corner_radius=3, font=ui_font(11),
                command=self.schedule_preview_update
            ).pack(side="left", padx=3)

        row2 = ctk.CTkFrame(box, fg_color="transparent")
        row2.pack(fill="x", padx=10, pady=4)

        ctk.CTkLabel(row2, text="自由追記", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(0, 4))
        self.cap_custom_entry = ctk.CTkEntry(
            row2, width=155, height=24, corner_radius=4, fg_color=COLOR_INPUT,
            border_width=1, border_color=COLOR_BORDER, font=ui_font(11), placeholder_text="例: Kodak Tri-X 400"
        )
        self.cap_custom_entry.pack(side="left", padx=(0, 10))
        self.cap_custom_entry.bind("<KeyRelease>", lambda e: self.schedule_preview_update())

        ctk.CTkLabel(row2, text="書体", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(0, 4))
        self.cap_font_entry = ctk.CTkEntry(
            row2, height=24, corner_radius=4, fg_color=COLOR_INPUT,
            border_width=1, border_color=COLOR_BORDER, font=ui_font(11), placeholder_text="システム標準欧文"
        )
        self.cap_font_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.cap_font_entry.bind("<KeyRelease>", lambda e: self.schedule_preview_update())

        ctk.CTkButton(
            row2, text="フォント選択", width=96, height=24, corner_radius=4,
            fg_color=COLOR_INPUT, hover_color=COLOR_INPUT_HOVER, font=ui_font(11),
            command=lambda: FontPickerDialog(self, self.cap_font_entry, on_change_callback=self.schedule_preview_update)
        ).pack(side="left")

        row_sliders = ctk.CTkFrame(box, fg_color="transparent")
        row_sliders.pack(fill="x", padx=10, pady=4)

        self.cap_font_scale_slider = SliderEntryWidget(
            row_sliders, "文字倍率(%)", min_val=50.0, max_val=200.0, default_val=100.0,
            step=5.0, on_change_cb=self.schedule_preview_update, label_width=72
        )
        self.cap_font_scale_slider.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self.cap_bottom_space_slider = SliderEntryWidget(
            row_sliders, "下余白(%)", min_val=2.0, max_val=12.0, default_val=5.0,
            step=0.5, on_change_cb=self.schedule_preview_update, label_width=64
        )
        self.cap_bottom_space_slider.pack(side="left", fill="x", expand=True)

        row3 = ctk.CTkFrame(box, fg_color="transparent")
        row3.pack(fill="x", padx=10, pady=(4, 6))
        ctk.CTkLabel(row3, text="表記置換", height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(0, 6))
        self.cap_replace_entry = ctk.CTkEntry(
            row3, height=24, corner_radius=4, fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11)
        )
        self.cap_replace_entry.insert(0, "OLYMPUS IMAGING CORP.=OLYMPUS")
        self.cap_replace_entry.pack(side="left", fill="x", expand=True)
        self.cap_replace_entry.bind("<KeyRelease>", lambda e: self.schedule_preview_update())

    def _build_camera_tab(self, parent):
        left = ctk.CTkFrame(parent, fg_color=COLOR_ELEVATED, corner_radius=6)
        left.pack(side="left", fill="both", expand=True, padx=(4, 4), pady=2)
        ctk.CTkLabel(left, text="カメラ別 時刻オフセット (分 / 秒)", font=ui_font(11, "bold"), text_color=COLOR_TEXT_SUB).pack(anchor="w", padx=10, pady=6)
        self.cam_list_frame = ctk.CTkScrollableFrame(left, height=130, fg_color="transparent")
        self.cam_list_frame._scrollbar.configure(height=130)
        self.cam_list_frame.pack(fill="both", expand=True, padx=4, pady=2)
        ctk.CTkLabel(self.cam_list_frame, text="写真読込時にカメラ機種を自動一覧化します", font=ui_font(11), text_color=COLOR_TEXT_MUTED).pack(anchor="w", padx=6, pady=6)

        right = ctk.CTkFrame(parent, width=210, fg_color=COLOR_ELEVATED, corner_radius=6)
        right.pack(side="right", fill="y", padx=(4, 4), pady=2)
        right.pack_propagate(False)
        ctk.CTkLabel(right, text="画質・メタデータ", font=ui_font(11, "bold"), text_color=COLOR_TEXT_SUB).pack(anchor="w", padx=10, pady=6)

        q_row = ctk.CTkFrame(right, fg_color="transparent")
        q_row.pack(fill="x", padx=10, pady=4)
        ctk.CTkLabel(q_row, text="JPEG品質", font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left")
        self.jpeg_q_entry = ctk.CTkEntry(q_row, width=50, height=26, corner_radius=4, fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11))
        self.jpeg_q_entry.insert(0, "95")
        self.jpeg_q_entry.pack(side="right")

        c_row = ctk.CTkFrame(right, fg_color="transparent")
        c_row.pack(fill="x", padx=10, pady=4)
        ctk.CTkLabel(c_row, text="Copyright", font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(anchor="w", pady=(2, 2))
        self.copyright_entry = ctk.CTkEntry(c_row, height=26, corner_radius=4, fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11))
        self.copyright_entry.insert(0, "Photo by POGO")
        self.copyright_entry.pack(fill="x")

    def _build_right_preview_pane(self):
        p_head = ctk.CTkFrame(self.right_pane, height=34, fg_color="transparent")
        p_head.pack(fill="x", padx=12, pady=(6, 2))
        p_head.pack_propagate(False)

        ctk.CTkLabel(
            p_head, text="PREVIEW", height=24, font=ui_font(12, "bold"), text_color=COLOR_TEXT_SUB
        ).pack(side="left")

        self.active_pattern_label = ctk.CTkLabel(
            p_head, text="", width=220, height=24, anchor="w", font=ui_font(12, "bold"), text_color=COLOR_TEXT_MAIN
        )
        self.active_pattern_label.pack(side="left", padx=10)

        self.preview_layout_mode = ctk.CTkSegmentedButton(
            p_head, values=["全パターン比較", "縦横向き比較", "1枚拡大"], width=270, height=26,
            font=ui_font(11, "bold"), fg_color=COLOR_BG, selected_color=COLOR_ACCENT,
            unselected_color=COLOR_ELEVATED, command=lambda _: self._on_preview_mode_changed()
        )
        self.preview_layout_mode.set("縦横向き比較")
        self.preview_layout_mode.pack(side="right")

        self.preview_stage = ctk.CTkFrame(self.right_pane, fg_color=COLOR_BG, corner_radius=6, border_width=1, border_color=COLOR_BORDER)
        self.preview_stage.pack(fill="both", expand=True, padx=12, pady=4)
        self.preview_stage.pack_propagate(False)
        self.preview_stage.bind("<Configure>", self._on_preview_stage_configure)

        # --- モード1: 全パターン比較 (2x2 グリッド) ---
        self.grid_stage = ctk.CTkFrame(self.preview_stage, fg_color="transparent")
        self.grid_stage.grid_columnconfigure(0, weight=1)
        self.grid_stage.grid_columnconfigure(1, weight=1)
        self.grid_stage.grid_rowconfigure(0, weight=1)
        self.grid_stage.grid_rowconfigure(1, weight=1)

        self.grid_cells = []
        for i in range(4):
            r_idx, c_idx = divmod(i, 2)
            cell = ctk.CTkFrame(self.grid_stage, fg_color=COLOR_SURFACE, corner_radius=5, border_width=1, border_color=COLOR_BORDER)
            cell.grid(row=r_idx, column=c_idx, padx=4, pady=4)
            cell.pack_propagate(False)

            title_l = ctk.CTkLabel(cell, text="", height=18, font=ui_font(11, "bold"), text_color=COLOR_TEXT_SUB)
            title_l.pack(fill="x", pady=(4, 2), padx=4)
            img_l = ctk.CTkLabel(cell, text="")
            img_l.pack(expand=True, pady=(0, 4))

            self.grid_cells.append({"frame": cell, "title": title_l, "img": img_l})

        # --- モード2: 縦横向き比較 (上下2段) ---
        self.dual_stage = ctk.CTkFrame(self.preview_stage, fg_color="transparent")

        self.land_card = ctk.CTkFrame(self.dual_stage, fg_color=COLOR_SURFACE, corner_radius=5, border_width=1, border_color=COLOR_BORDER)
        self.land_card.pack(expand=True, pady=(2, 3))
        self.land_card.pack_propagate(False)
        land_head = ctk.CTkFrame(self.land_card, fg_color="transparent", height=28)
        land_head.pack(fill="x", padx=6, pady=(3, 1))
        land_head.pack_propagate(False)
        self.dual_land_prev_btn = ctk.CTkButton(
            land_head, text="‹", width=34, height=24, corner_radius=4,
            fg_color="transparent", hover_color=COLOR_INPUT,
            font=ui_font(14, "bold"), text_color=COLOR_TEXT_SUB,
            command=lambda: self._step_dual("land", -1)
        )
        self.dual_land_prev_btn.pack(side="left")
        self.land_title = ctk.CTkLabel(land_head, text="LANDSCAPE", anchor="center", font=ui_font(11), text_color=COLOR_TEXT_SUB)
        self.land_title.pack(side="left", fill="x", expand=True, padx=2)
        self.dual_land_next_btn = ctk.CTkButton(
            land_head, text="›", width=34, height=24, corner_radius=4,
            fg_color="transparent", hover_color=COLOR_INPUT,
            font=ui_font(14, "bold"), text_color=COLOR_TEXT_SUB,
            command=lambda: self._step_dual("land", 1)
        )
        self.dual_land_next_btn.pack(side="right")
        self.land_img_lbl = ctk.CTkLabel(self.land_card, text="")
        self.land_img_lbl.pack(expand=True, pady=(0, 4))
        self.land_card.bind("<Button-1>", lambda _e: self._activate_dual_pane("land"))
        self.land_title.bind("<Button-1>", lambda _e: self._activate_dual_pane("land"))
        self.land_img_lbl.bind("<Button-1>", lambda _e: self._activate_dual_pane("land"))

        self.port_card = ctk.CTkFrame(self.dual_stage, fg_color=COLOR_SURFACE, corner_radius=5, border_width=1, border_color=COLOR_BORDER)
        self.port_card.pack(expand=True, pady=(3, 2))
        self.port_card.pack_propagate(False)
        port_head = ctk.CTkFrame(self.port_card, fg_color="transparent", height=28)
        port_head.pack(fill="x", padx=6, pady=(3, 1))
        port_head.pack_propagate(False)
        self.dual_port_prev_btn = ctk.CTkButton(
            port_head, text="‹", width=34, height=24, corner_radius=4,
            fg_color="transparent", hover_color=COLOR_INPUT,
            font=ui_font(14, "bold"), text_color=COLOR_TEXT_SUB,
            command=lambda: self._step_dual("port", -1)
        )
        self.dual_port_prev_btn.pack(side="left")
        self.port_title = ctk.CTkLabel(port_head, text="PORTRAIT", anchor="center", font=ui_font(11), text_color=COLOR_TEXT_SUB)
        self.port_title.pack(side="left", fill="x", expand=True, padx=2)
        self.dual_port_next_btn = ctk.CTkButton(
            port_head, text="›", width=34, height=24, corner_radius=4,
            fg_color="transparent", hover_color=COLOR_INPUT,
            font=ui_font(14, "bold"), text_color=COLOR_TEXT_SUB,
            command=lambda: self._step_dual("port", 1)
        )
        self.dual_port_next_btn.pack(side="right")
        self.port_img_lbl = ctk.CTkLabel(self.port_card, text="")
        self.port_img_lbl.pack(expand=True, pady=(0, 4))
        self.port_card.bind("<Button-1>", lambda _e: self._activate_dual_pane("port"))
        self.port_title.bind("<Button-1>", lambda _e: self._activate_dual_pane("port"))
        self.port_img_lbl.bind("<Button-1>", lambda _e: self._activate_dual_pane("port"))

        # --- モード3: 1枚拡大表示 ---
        self.single_stage = ctk.CTkFrame(self.preview_stage, fg_color="transparent")

        self.single_card = ctk.CTkFrame(self.single_stage, fg_color=COLOR_SURFACE, corner_radius=5, border_width=1, border_color=COLOR_BORDER)
        self.single_card.pack(expand=True, pady=4)
        self.single_card.pack_propagate(False)
        self.single_title = ctk.CTkLabel(self.single_card, text="", height=20, anchor="center", font=ui_font(11, "bold"), text_color=COLOR_TEXT_SUB)
        self.single_title.pack(fill="x", pady=(5, 2), padx=8)
        self.single_img_lbl = ctk.CTkLabel(self.single_card, text="")
        self.single_img_lbl.pack(expand=True, pady=(0, 5))
        self.single_img_lbl.bind("<Double-Button-1>", self._on_preview_double_click)
        self.single_img_lbl.bind("<ButtonPress-1>", self._on_preview_pan_start)
        self.single_img_lbl.bind("<B1-Motion>", self._on_preview_pan_drag)
        self.single_img_lbl.bind("<ButtonRelease-1>", self._on_preview_pan_end)
        self.single_img_lbl.bind("<Enter>", lambda _e: self._update_preview_cursor())

        footer_bar = ctk.CTkFrame(self.right_pane, height=46, fg_color="transparent")
        footer_bar.pack(fill="x", padx=12, pady=(2, 8))
        footer_bar.pack_propagate(False)

        nav_box = ctk.CTkFrame(footer_bar, fg_color=COLOR_BG, corner_radius=8, border_width=1, border_color=COLOR_BORDER)
        nav_box.pack(side="left", fill="y", pady=3)

        ctk.CTkButton(
            nav_box, text="‹ 前へ", width=58, height=24, corner_radius=4,
            fg_color="transparent", hover_color=COLOR_INPUT, font=ui_font(11), command=self._prev_photo
        ).pack(side="left", padx=4, pady=3)

        self.photo_counter_lbl = ctk.CTkLabel(nav_box, text="Sample", width=145, height=22, font=ui_font(11), text_color=COLOR_TEXT_SUB)
        self.photo_counter_lbl.pack(side="left", padx=4)

        ctk.CTkButton(
            nav_box, text="次へ ›", width=58, height=24, corner_radius=4,
            fg_color="transparent", hover_color=COLOR_INPUT, font=ui_font(11), command=self._next_photo
        ).pack(side="left", padx=4, pady=3)

        prog_box = ctk.CTkFrame(footer_bar, fg_color="transparent")
        prog_box.pack(side="left", fill="x", expand=True, padx=12, pady=4)
        self.status_label = ctk.CTkLabel(prog_box, text="Ready (Auto-save enabled)", height=18, anchor="w", font=ui_font(11), text_color=COLOR_TEXT_SUB)
        self.status_label.pack(fill="x")
        self.progress_bar = ctk.CTkProgressBar(prog_box, height=6, corner_radius=3, fg_color=COLOR_BG, progress_color=COLOR_ACCENT)
        self.progress_bar.pack(fill="x", pady=(4, 0))
        self.progress_bar.set(0)

        self.run_btn = ctk.CTkButton(
            footer_bar, text="全パターン一括書き出し", width=216, height=36, corner_radius=5,
            fg_color=COLOR_PRIMARY_BTN, hover_color=COLOR_PRIMARY_HOVER,
            font=ui_font(12, "bold"), command=self.start_batch_export
        )
        self._bind_press_feedback(self.run_btn, COLOR_PRIMARY_BTN, COLOR_PRIMARY_PRESS)
        self.run_btn.pack(side="right", pady=3)

    def _on_preview_stage_configure(self, event):
        if event.widget not in (self.preview_stage, getattr(self.preview_stage, "_canvas", None)):
            return
        new_size = (event.width, event.height)
        if new_size != self._last_stage_size:
            self._last_stage_size = new_size
            self.schedule_preview_update()

    # --- パターンリスト ⇔ インスペクター連動 ---
    def _toggle_ui_mode(self):
        if self.pro_mode_var.get():
            self.inspector_tabs.pack(fill="both", expand=True)
            self.add_pat_btn.pack(side="right")
        else:
            self.inspector_tabs.pack_forget()
            self.add_pat_btn.pack_forget()

    def _load_default_patterns(self):
        defaults = [
            {"enabled": True, "folder": "01_Original_NoWM", "filename_suffix": "", "aspect": "元比率", "frame_style": "枠なし", "padding": "なし(0%)", "wm_place": "WMなし", "exif_print": "印字なし", "resolution": "オリジナル", "exif_mode": "③完全維持", "blur_bright": 0.0, "blur_strength": 100.0},
            {"enabled": True, "folder": "02_Original_WM", "filename_suffix": "", "aspect": "元比率", "frame_style": "枠なし", "padding": "なし(0%)", "wm_place": "写真の内側", "exif_print": "印字なし", "resolution": "3000px", "exif_mode": "①納品最適(日時のみ)", "blur_bright": 0.0, "blur_strength": 100.0},
            {"enabled": True, "folder": "03_SNS_1x1_Blur", "filename_suffix": "", "aspect": "1:1", "frame_style": "ブラー(明・すりガラス)", "padding": "中(7.5%)", "wm_place": "写真の内側", "exif_print": "センター2段", "resolution": "2160px", "exif_mode": "①納品最適(日時のみ)", "blur_bright": 0.0, "blur_strength": 100.0},
        ]
        for d in defaults:
            self.add_pattern_item(d, select_now=False)
        if self.pattern_items:
            self.select_pattern_item(self.pattern_items[-1])

    def add_pattern_item(self, data: dict, select_now: bool = True):
        item = PatternListItem(self.list_scroll, data, on_select_cb=self.select_pattern_item, on_delete_cb=self.remove_pattern_item)
        item.pack(fill="x", padx=2, pady=2)
        self.pattern_items.append(item)
        if select_now:
            self.select_pattern_item(item)

    def add_empty_pattern(self):
        idx = len(self.pattern_items) + 1
        self.add_pattern_item({
            "enabled": True, "folder": f"0{idx}_SNS_Custom", "filename_suffix": "", "aspect": "4:5",
            "frame_style": "白枠", "padding": "中(7.5%)", "wm_place": "写真の内側",
            "exif_print": "センター2段", "resolution": "2160px", "exif_mode": "①納品最適(日時のみ)",
            "blur_bright": 0.0, "blur_strength": 100.0
        })

    def remove_pattern_item(self, item_widget):
        if len(self.pattern_items) <= 1:
            messagebox.showwarning("確認", "最低1つの出力パターンが必要です。")
            return
        self.pattern_items.remove(item_widget)
        item_widget.destroy()
        self.select_pattern_item(self.pattern_items[-1])

    def select_pattern_item(self, item_widget):
        self.selected_item = item_widget
        for it in self.pattern_items:
            it.set_selected(it == item_widget)

        self._updating_inspector = True
        d = item_widget.data
        if d.get("frame_style") == "背景ブラー":
            d["frame_style"] = "ブラー(標準・そのまま)"

        self.editing_title_lbl.configure(text=d.get("folder", ""))
        self.active_pattern_label.configure(text=f"—  {d.get('folder', '')}")

        self.insp_folder_entry.delete(0, "end")
        self.insp_folder_entry.insert(0, d.get("folder", "Output"))
        self.insp_suffix_entry.delete(0, "end")
        if d.get("filename_suffix", ""):
            self.insp_suffix_entry.insert(0, d.get("filename_suffix", ""))
        self.insp_aspect_cb.set(d.get("aspect", "元比率"))
        self.insp_frame_cb.set(d.get("frame_style", "枠なし"))
        self.insp_pad_cb.set(d.get("padding", "なし(0%)"))
        self.insp_wm_cb.set(d.get("wm_place", "写真の内側"))
        self.insp_exif_print_cb.set(d.get("exif_print", "印字なし"))
        self.insp_res_cb.set(d.get("resolution", "オリジナル"))
        self.insp_exif_mode_cb.set(d.get("exif_mode", "①納品最適(日時のみ)"))
        self.insp_blur_bright_slider.set(d.get("blur_bright", 0.0), trigger=False)
        self.insp_blur_strength_slider.set(d.get("blur_strength", 100.0), trigger=False)
        self._updating_inspector = False

        self._reset_preview_zoom()
        self.schedule_preview_update()

    def _on_inspector_changed(self):
        if self._updating_inspector or not self.selected_item:
            return
        d = self.selected_item.data
        d["folder"] = self.insp_folder_entry.get().strip() or "Output"
        d["filename_suffix"] = self.insp_suffix_entry.get().strip()
        d["aspect"] = self.insp_aspect_cb.get()
        d["frame_style"] = self.insp_frame_cb.get()
        d["padding"] = self.insp_pad_cb.get()
        d["wm_place"] = self.insp_wm_cb.get()
        d["exif_print"] = self.insp_exif_print_cb.get()
        d["resolution"] = self.insp_res_cb.get()
        d["exif_mode"] = self.insp_exif_mode_cb.get()
        d["blur_bright"] = self.insp_blur_bright_slider.get()
        d["blur_strength"] = self.insp_blur_strength_slider.get()

        self.editing_title_lbl.configure(text=d["folder"])
        self.active_pattern_label.configure(text=f"—  {d['folder']}")
        self.selected_item.refresh_labels()
        self.schedule_preview_update()

    # --- 3モード対応 リアルタイムプレビュー描画 ---
    def _on_preview_mode_changed(self):
        self._reset_preview_zoom()
        try:
            mode = self.preview_layout_mode.get()
        except Exception:
            mode = None
        if mode == "縦横向き比較" and self.image_files:
            land_paths, port_paths = self._get_orientation_lists()
            cur = self.image_files[max(0, min(self.single_preview_index, len(self.image_files) - 1))]
            if cur in land_paths:
                self._dual_land_index = land_paths.index(cur)
                self._dual_active = "land"
                self._cached_dual_sources = None
            elif cur in port_paths:
                self._dual_port_index = port_paths.index(cur)
                self._dual_active = "port"
                self._cached_dual_sources = None
        elif self._last_preview_mode == "縦横向き比較" and mode == "1枚拡大" and self.image_files:
            land_paths, port_paths = self._get_orientation_lists()
            target = None
            if self._dual_active == "land":
                if land_paths:
                    idx = max(0, min(self._dual_land_index, len(land_paths) - 1))
                    target = land_paths[idx]
                elif port_paths:
                    idx = max(0, min(self._dual_port_index, len(port_paths) - 1))
                    target = port_paths[idx]
            else:
                if port_paths:
                    idx = max(0, min(self._dual_port_index, len(port_paths) - 1))
                    target = port_paths[idx]
                elif land_paths:
                    idx = max(0, min(self._dual_land_index, len(land_paths) - 1))
                    target = land_paths[idx]
            if target is not None and target in self.image_files:
                self.single_preview_index = self.image_files.index(target)
                self._cached_single_source = None
        if mode is not None:
            self._last_preview_mode = mode
        self.schedule_preview_update()

    def _reset_preview_zoom(self):
        self._cancel_zoom_animation()
        self._zoom_level = 0
        self._zoom_center = (0.5, 0.5)
        self._zoom_cache_img = None
        self._zoom_cache_key = None
        self._zoom_view_rect = (0.0, 0.0, 1.0, 1.0)
        self._pan_drag = None
        self._update_preview_cursor()

    def schedule_preview_update(self):
        if self.preview_debounce_id is not None:
            self.after_cancel(self.preview_debounce_id)
        delay = 45
        try:
            if self._zoom_level > 0 and self.preview_layout_mode.get() == "1枚拡大":
                delay = 300
        except Exception:
            pass
        self.preview_debounce_id = self.after(delay, self._render_live_preview_now)

    def _prev_photo(self):
        if not self.image_files:
            return
        try:
            mode = self.preview_layout_mode.get()
        except Exception:
            mode = None
        if mode == "縦横向き比較":
            self._step_dual(self._dual_active, -1)
            return
        self.single_preview_index = (self.single_preview_index - 1) % len(self.image_files)
        self._cached_single_source = None
        self._cached_dual_sources = None
        self._reset_preview_zoom()
        self.schedule_preview_update()

    def _next_photo(self):
        if not self.image_files:
            return
        try:
            mode = self.preview_layout_mode.get()
        except Exception:
            mode = None
        if mode == "縦横向き比較":
            self._step_dual(self._dual_active, 1)
            return
        self.single_preview_index = (self.single_preview_index + 1) % len(self.image_files)
        self._cached_single_source = None
        self._cached_dual_sources = None
        self._reset_preview_zoom()
        self.schedule_preview_update()

    def _get_exif_cached(self, img_path: str):
        cached = self._exif_cache.get(img_path)
        if cached is not None:
            return cached
        meta = extract_exif_metadata(img_path)
        self._exif_cache[img_path] = meta
        return meta

    def _get_current_photo_source(self):
        if not self.image_files:
            im, meta = self.sample_landscape
            return im, meta, "Sample"

        self.single_preview_index = max(0, min(self.single_preview_index, len(self.image_files) - 1))
        if self._cached_single_source and self._cached_single_source[0] == self.single_preview_index:
            _, im, meta, name = self._cached_single_source
            return im, meta, name

        p = self.image_files[self.single_preview_index]
        with Image.open(p) as raw_im:
            base_im = ImageOps.exif_transpose(raw_im).convert("RGB")
            base_im.thumbnail((1100, 1100), Image.Resampling.LANCZOS)
        meta = self._get_exif_cached(p)
        name = Path(p).name
        self._cached_single_source = (self.single_preview_index, base_im, meta, name)
        return base_im, meta, name

    def _get_orientation_lists(self):
        if self._orientation_lists_cache is not None:
            return self._orientation_lists_cache
        land, port = [], []
        for p in self.image_files:
            try:
                with Image.open(p) as im:
                    w, h = im.size
                    try:
                        ori = im.getexif().get(274, 1)
                    except Exception:
                        ori = 1
                    if ori in (5, 6, 7, 8):
                        w, h = h, w
                    if w >= h:
                        land.append(p)
                    else:
                        port.append(p)
            except Exception:
                continue
        self._orientation_lists_cache = (land, port)
        return self._orientation_lists_cache

    def _load_dual_source(self, path):
        with Image.open(path) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert("RGB")
            im.thumbnail((1100, 1100), Image.Resampling.LANCZOS)
        return im, self._get_exif_cached(path), Path(path).name

    def _activate_dual_pane(self, which):
        if self._dual_active != which:
            self._dual_active = which
            self.schedule_preview_update()

    def _step_dual(self, which, delta):
        if not self.image_files:
            return
        land_paths, port_paths = self._get_orientation_lists()
        paths = land_paths if which == "land" else port_paths
        self._dual_active = which
        if len(paths) <= 1:
            return
        if which == "land":
            self._dual_land_index = (self._dual_land_index + delta) % len(paths)
        else:
            self._dual_port_index = (self._dual_port_index + delta) % len(paths)
        self._cached_dual_sources = None
        self.schedule_preview_update()

    def _get_dual_orientation_sources(self):
        if not self.image_files:
            l_im, l_meta = self.sample_landscape
            p_im, p_meta = self.sample_portrait
            return l_im, l_meta, "Landscape Sample", p_im, p_meta, "Portrait Sample"

        land_paths, port_paths = self._get_orientation_lists()
        if not land_paths and not port_paths:
            l_im, l_meta = self.sample_landscape
            p_im, p_meta = self.sample_portrait
            return l_im, l_meta, "Landscape Sample", p_im, p_meta, "Portrait Sample"

        if land_paths:
            self._dual_land_index = max(0, min(self._dual_land_index, len(land_paths) - 1))
        if port_paths:
            self._dual_port_index = max(0, min(self._dual_port_index, len(port_paths) - 1))

        key = (self._dual_land_index, self._dual_port_index, len(self.image_files))
        if self._cached_dual_sources and self._cached_dual_sources[0] == key:
            return self._cached_dual_sources[1:]

        land_im = port_im = None
        land_meta = port_meta = None
        land_name = port_name = ""
        if land_paths:
            land_im, land_meta, land_name = self._load_dual_source(land_paths[self._dual_land_index])
        if port_paths:
            port_im, port_meta, port_name = self._load_dual_source(port_paths[self._dual_port_index])
        if land_im is None and port_im is not None:
            land_im = make_simulated_opposite_orientation(port_im)
            land_meta = port_meta
            land_name = f"{port_name} (3:2 Crop)"
        if port_im is None and land_im is not None:
            port_im = make_simulated_opposite_orientation(land_im)
            port_meta = land_meta
            port_name = f"{land_name} (2:3 Crop)"

        result = (land_im, land_meta, land_name, port_im, port_meta, port_name)
        self._cached_dual_sources = (key, *result)
        return result

    def _get_stage_scaling(self) -> float:
        """CTkFrameウィジェット側のDPI拡大率を優先取得し、論理ピクセル変換の失敗を防ぐ"""
        for obj, attr in (
            (self.preview_stage, "_get_widget_scaling"),
            (self, "_get_widget_scaling"),
            (self, "_get_window_scaling"),
        ):
            fn = getattr(obj, attr, None)
            if callable(fn):
                try:
                    val = float(fn())
                    if val > 0:
                        return val
                except Exception:
                    continue
        return 1.0

    def _event_to_image_rel(self, event):
        img_w, img_h = self._zoom_stage_size
        if img_w <= 0 or img_h <= 0:
            return (0.5, 0.5)
        try:
            scaling = self._get_stage_scaling()
        except Exception:
            scaling = 1.0
        disp_w = img_w * scaling
        disp_h = img_h * scaling
        lw = self.single_img_lbl.winfo_width()
        lh = self.single_img_lbl.winfo_height()
        ox = (lw - disp_w) / 2.0
        oy = (lh - disp_h) / 2.0
        rx = (event.x - ox) / disp_w if disp_w > 0 else 0.5
        ry = (event.y - oy) / disp_h if disp_h > 0 else 0.5
        rx = min(1.0, max(0.0, rx))
        ry = min(1.0, max(0.0, ry))
        vx, vy, vw, vh = self._zoom_view_rect
        return (vx + rx * vw, vy + ry * vh)

    def _on_preview_double_click(self, event):
        if not self.selected_item:
            return
        try:
            if self.preview_layout_mode.get() != "1枚拡大":
                return
        except Exception:
            return
        ix, iy = self._event_to_image_rel(event)

        pattern = self.selected_item.data
        wm_cfgs = self._collect_wm_configs()
        cap_cfg = self._collect_caption_config()
        base_im, meta, name = self._get_current_photo_source()
        self._ensure_zoom_cache(base_im, meta, pattern, wm_cfgs, cap_cfg, name)

        disp = self._zoom_display_state()
        if disp is None:
            from_center, from_factor = (0.5, 0.5), self._fit_factor_for_cache()
        else:
            from_center, from_factor = disp

        self._zoom_level = (self._zoom_level + 1) % 3
        if self._zoom_level == 0:
            to_center = (0.5, 0.5)
            to_factor = self._fit_factor_for_cache()
            self._zoom_center = (0.5, 0.5)
            dur_ms = 150
        else:
            to_center = (ix, iy)
            to_factor = PREVIEW_ZOOM_FACTORS[self._zoom_level]
            self._zoom_center = to_center
            dur_ms = 180

        if self.preview_debounce_id is not None:
            try:
                self.after_cancel(self.preview_debounce_id)
            except Exception:
                pass
            self.preview_debounce_id = None
        self._start_zoom_animation(from_center, from_factor, to_center, to_factor, dur_ms)
        self._render_live_preview_now()

    def _on_preview_pan_start(self, event):
        if self._zoom_anim is not None:
            disp = self._zoom_display_state()
            self._cancel_zoom_animation()
            if self._zoom_level > 0 and disp is not None:
                self._zoom_center = disp[0]
                self._refresh_zoomed_single()
            else:
                self._pan_drag = None
                self._render_live_preview_now()
                return
        if self._zoom_level <= 0:
            self._pan_drag = None
            return
        self._pan_drag = (event.x, event.y, self._zoom_center)
        self._update_preview_cursor()

    def _on_preview_pan_drag(self, event):
        if self._pan_drag is None or self._zoom_level <= 0:
            return
        sx, sy, (cx0, cy0) = self._pan_drag
        img_w, img_h = self._zoom_stage_size
        if img_w <= 0 or img_h <= 0:
            return
        try:
            scaling = self._get_stage_scaling()
        except Exception:
            scaling = 1.0
        disp_w = img_w * scaling
        disp_h = img_h * scaling
        if disp_w <= 0 or disp_h <= 0:
            return
        _, _, vw, vh = self._zoom_view_rect
        dx = (event.x - sx) / disp_w * vw
        dy = (event.y - sy) / disp_h * vh
        ncx = cx0 - dx
        ncy = cy0 - dy
        ncx = min(1.0 - vw / 2.0, max(vw / 2.0, ncx)) if vw < 1.0 else 0.5
        ncy = min(1.0 - vh / 2.0, max(vh / 2.0, ncy)) if vh < 1.0 else 0.5
        self._zoom_center = (ncx, ncy)
        self._refresh_zoomed_single()

    def _compose_zoomed_single(self, rendered, img_w, img_h, center=None, factor=None):
        try:
            scaling = self._get_stage_scaling()
        except Exception:
            scaling = 1.0
        phys_w = max(1, int(img_w * scaling))
        phys_h = max(1, int(img_h * scaling))
        rw, rh = rendered.size
        if factor is None:
            factor = PREVIEW_ZOOM_FACTORS.get(self._zoom_level, 1.0)
        if center is None:
            center = self._zoom_center

        crop_w = phys_w / factor
        crop_h = crop_w * (phys_h / phys_w)
        crop_w = min(crop_w, float(rw))
        crop_h = min(crop_h, float(rh))

        cx_px = center[0] * rw
        cy_px = center[1] * rh
        x0 = min(max(cx_px - crop_w / 2.0, 0.0), max(rw - crop_w, 0.0))
        y0 = min(max(cy_px - crop_h / 2.0, 0.0), max(rh - crop_h, 0.0))

        self._zoom_view_rect = (x0 / rw, y0 / rh, crop_w / rw, crop_h / rh)

        box = (int(x0), int(y0), int(round(x0 + crop_w)), int(round(y0 + crop_h)))
        crop = rendered.crop(box)
        scaled = crop.resize(
            (max(1, int(round(crop_w * factor))), max(1, int(round(crop_h * factor)))),
            Image.Resampling.LANCZOS,
        )
        canvas = Image.new("RGB", (phys_w, phys_h), STAGE_BG_RGB)
        px = (phys_w - scaled.width) // 2
        py = (phys_h - scaled.height) // 2
        canvas.paste(scaled, (px, py))
        return canvas

    def _refresh_zoomed_single(self):
        if self._zoom_cache_img is None:
            return
        if self._zoom_level <= 0 and self._zoom_anim is None:
            return
        img_w, img_h = self._zoom_stage_size
        if img_w <= 0 or img_h <= 0:
            return
        disp = self._zoom_display_state()
        if disp is None:
            return
        d_center, d_factor = disp
        stage = self._compose_zoomed_single(
            self._zoom_cache_img, img_w, img_h, center=d_center, factor=d_factor
        )
        ctk_s = ctk.CTkImage(light_image=stage, dark_image=stage, size=(img_w, img_h))
        self.single_img_lbl.configure(image=ctk_s)
        self.single_img_lbl.image = ctk_s

    def _ensure_zoom_cache(self, base_im, meta, pattern, wm_cfgs, cap_cfg, name):
        key = (
            self.image_files[self.single_preview_index] if self.image_files else name,
            tuple(sorted(pattern.items())),
            repr(wm_cfgs),
            repr(cap_cfg),
        )
        if self._zoom_cache_img is not None and self._zoom_cache_key == key:
            return
        if self.image_files:
            src_path = self.image_files[self.single_preview_index]
            with Image.open(src_path) as raw_im:
                zoom_src = ImageOps.exif_transpose(raw_im).convert("RGB")
        else:
            zoom_src = base_im
        res_str = pattern.get("resolution", "オリジナル")
        if res_str == "オリジナル":
            natural_long = max(zoom_src.size)
        else:
            try:
                natural_long = int(res_str.replace("px", "").strip())
            except ValueError:
                natural_long = max(zoom_src.size)
        zoom_edge = max(800, min(PREVIEW_ZOOM_MAX_EDGE, natural_long))
        self._zoom_cache_img = render_single_pattern(
            zoom_src, meta, pattern, wm_cfgs, cap_cfg,
            preview_max_edge=zoom_edge
        )
        self._zoom_cache_key = key

    def _fit_factor_for_cache(self):
        if self._zoom_cache_img is None:
            return 1.0
        img_w, img_h = self._zoom_stage_size
        if img_w <= 0 or img_h <= 0:
            return 1.0
        try:
            scaling = self._get_stage_scaling()
        except Exception:
            scaling = 1.0
        phys_w = img_w * scaling
        phys_h = img_h * scaling
        rw, rh = self._zoom_cache_img.size
        return min(phys_w / rw, phys_h / rh)

    def _zoom_display_state(self):
        anim = self._zoom_anim
        if anim is not None:
            p = (time.monotonic() - anim["start"]) / anim["dur"]
            p = min(1.0, max(0.0, p))
            e = 1.0 - (1.0 - p) ** 3
            f = math.exp(
                math.log(anim["from_factor"])
                + (math.log(anim["to_factor"]) - math.log(anim["from_factor"])) * e
            )
            cx = anim["from_center"][0] + (anim["to_center"][0] - anim["from_center"][0]) * e
            cy = anim["from_center"][1] + (anim["to_center"][1] - anim["from_center"][1]) * e
            return ((cx, cy), f)
        if self._zoom_level > 0:
            return (self._zoom_center, PREVIEW_ZOOM_FACTORS[self._zoom_level])
        return None

    def _start_zoom_animation(self, from_center, from_factor, to_center, to_factor, dur_ms):
        self._cancel_zoom_animation()
        self._zoom_anim = {
            "start": time.monotonic(),
            "dur": max(0.01, dur_ms / 1000.0),
            "from_center": from_center,
            "from_factor": max(0.001, from_factor),
            "to_center": to_center,
            "to_factor": max(0.001, to_factor),
        }
        self._zoom_anim_id = self.after(16, self._zoom_anim_tick)

    def _cancel_zoom_animation(self):
        if self._zoom_anim_id is not None:
            try:
                self.after_cancel(self._zoom_anim_id)
            except Exception:
                pass
            self._zoom_anim_id = None
        self._zoom_anim = None

    def _zoom_anim_tick(self):
        if self._zoom_anim is None:
            self._zoom_anim_id = None
            return
        p = (time.monotonic() - self._zoom_anim["start"]) / self._zoom_anim["dur"]
        if p >= 1.0:
            self._zoom_anim = None
            self._zoom_anim_id = None
            self._render_live_preview_now()
            return
        self._refresh_zoomed_single()
        self._zoom_anim_id = self.after(16, self._zoom_anim_tick)

    def _update_preview_cursor(self):
        lbl = getattr(self, "single_img_lbl", None)
        if lbl is None:
            return
        if self._pan_drag is not None:
            cur = "fleur"
        elif self._zoom_level > 0:
            cur = "hand2"
        else:
            cur = "arrow"
        try:
            lbl.configure(cursor=cur)
        except Exception:
            pass

    def _on_preview_pan_end(self, event=None):
        self._pan_drag = None
        self._update_preview_cursor()

    def _render_live_preview_now(self):
        self.preview_debounce_id = None
        if not self.selected_item:
            return

        wm_cfgs = self._collect_wm_configs()
        cap_cfg = self._collect_caption_config()
        mode = self.preview_layout_mode.get()

        base_im, meta, name = self._get_current_photo_source()
        if self.image_files:
            self.photo_counter_lbl.configure(text=f"{name}  ({self.single_preview_index + 1}/{len(self.image_files)})")
        else:
            self.photo_counter_lbl.configure(text="Sample Preview")

        self.grid_stage.pack_forget()
        self.dual_stage.pack_forget()
        self.single_stage.pack_forget()

        raw_w = self.preview_stage.winfo_width()
        raw_h = self.preview_stage.winfo_height()
        if raw_w <= 10 or raw_h <= 10:
            self.update_idletasks()
            raw_w = self.preview_stage.winfo_width()
            raw_h = self.preview_stage.winfo_height()

        scaling = self._get_stage_scaling()
        logical_w = int(raw_w / scaling)
        logical_h = int(raw_h / scaling)
        stage_w = logical_w if logical_w > 50 else 640
        stage_h = logical_h if logical_h > 50 else 460

        if mode == "全パターン比較":
            self.grid_stage.pack(fill="both", expand=True, padx=4, pady=4)

            max_cell_w = max(130, (stage_w - 28) // 2)
            max_cell_h = max(105, (stage_h - 28) // 2)
            avail_img_w = max(100, max_cell_w - 12)
            avail_img_h = max(75, max_cell_h - 30)

            scale = min(1.0, avail_img_w / 350.0, avail_img_h / 275.0)
            img_w = max(100, int(350 * scale))
            img_h = max(75, int(275 * scale))
            cell_frame_w = img_w + 12
            cell_frame_h = img_h + 30
            max_edge = min(560, max(320, int(560 * scale)))

            for idx, cell in enumerate(self.grid_cells):
                cell["frame"].configure(width=cell_frame_w, height=cell_frame_h)
                if idx < len(self.pattern_items):
                    pat_item = self.pattern_items[idx]
                    pat_data = pat_item.data
                    is_sel = (pat_item == self.selected_item)

                    cell["frame"].configure(
                        border_color=COLOR_ACCENT if is_sel else COLOR_BORDER,
                        fg_color=COLOR_ACTIVE_ROW if is_sel else COLOR_SURFACE
                    )
                    rendered = render_single_pattern(base_im, meta, pat_data, wm_cfgs, cap_cfg, preview_max_edge=max_edge)
                    stage_img = place_on_fixed_stage(rendered, img_w, img_h, bg_rgb=STAGE_SEL_RGB if is_sel else STAGE_BG_RGB)
                    stage_img = _draw_preview_outline(stage_img, rendered.size)

                    state_dot = "• " if pat_data.get("enabled", True) else "(OFF) "
                    cell["title"].configure(
                        text=f"{state_dot}{pat_data['folder']}   [{pat_data['aspect']} / {pat_data['frame_style']}]",
                        text_color=COLOR_TEXT_MAIN if is_sel else COLOR_TEXT_SUB
                    )
                    ctk_im = ctk.CTkImage(light_image=stage_img, dark_image=stage_img, size=(img_w, img_h))
                    cell["img"].configure(image=ctk_im, text="")
                    cell["img"].image = ctk_im

                    for w in (cell["frame"], cell["title"], cell["img"]):
                        w.bind("<Button-1>", lambda e, it=pat_item: self.select_pattern_item(it))
                else:
                    cell["frame"].configure(border_color=COLOR_BG, fg_color=COLOR_BG)
                    cell["title"].configure(text="", text_color=COLOR_TEXT_MUTED)
                    cell["img"].configure(image=None, text="")
                    cell["img"].image = None
                    for w in (cell["frame"], cell["title"], cell["img"]):
                        w.bind("<Button-1>", lambda e: None)

        elif mode == "縦横向き比較":
            self.dual_stage.pack(fill="both", expand=True, padx=4, pady=4)
            pattern = self.selected_item.data
            land_im, land_meta, land_name, port_im, port_meta, port_name = self._get_dual_orientation_sources()

            max_card_w = max(180, stage_w - 20)
            max_card_h = max(110, (stage_h - 24) // 2)
            avail_img_w = max(160, max_card_w - 12)
            avail_img_h = max(80, max_card_h - 30)

            scale = min(1.0, avail_img_w / 580.0, avail_img_h / 295.0)
            img_w = max(160, int(580 * scale))
            img_h = max(80, int(295 * scale))
            card_frame_w = img_w + 12
            card_frame_h = img_h + 38
            max_edge = min(740, max(420, int(740 * scale)))

            self.land_card.configure(width=card_frame_w, height=card_frame_h)
            self.port_card.configure(width=card_frame_w, height=card_frame_h)
            self.land_card.configure(border_color=COLOR_ACCENT if self._dual_active == "land" else COLOR_BORDER)
            self.port_card.configure(border_color=COLOR_ACCENT if self._dual_active == "port" else COLOR_BORDER)
            _land_paths, _port_paths = self._get_orientation_lists()
            _land_state = "normal" if len(_land_paths) > 1 else "disabled"
            _port_state = "normal" if len(_port_paths) > 1 else "disabled"
            self.dual_land_prev_btn.configure(state=_land_state)
            self.dual_land_next_btn.configure(state=_land_state)
            self.dual_port_prev_btn.configure(state=_port_state)
            self.dual_port_next_btn.configure(state=_port_state)
            if not self.image_files:
                self.photo_counter_lbl.configure(text="Sample Preview")
            elif self._dual_active == "land" and _land_paths:
                self.photo_counter_lbl.configure(text=f"横 {self._dual_land_index + 1}/{len(_land_paths)}")
            elif self._dual_active == "port" and _port_paths:
                self.photo_counter_lbl.configure(text=f"縦 {self._dual_port_index + 1}/{len(_port_paths)}")
            elif _land_paths:
                self.photo_counter_lbl.configure(text=f"横 {self._dual_land_index + 1}/{len(_land_paths)}")
            elif _port_paths:
                self.photo_counter_lbl.configure(text=f"縦 {self._dual_port_index + 1}/{len(_port_paths)}")
            else:
                self.photo_counter_lbl.configure(text="Sample Preview")

            r_land = render_single_pattern(land_im, land_meta, pattern, wm_cfgs, cap_cfg, preview_max_edge=max_edge)
            r_port = render_single_pattern(port_im, port_meta, pattern, wm_cfgs, cap_cfg, preview_max_edge=max_edge)

            stage_land = place_on_fixed_stage(r_land, img_w, img_h, bg_rgb=STAGE_BG_RGB)
            stage_land = _draw_preview_outline(stage_land, r_land.size)
            stage_port = place_on_fixed_stage(r_port, img_w, img_h, bg_rgb=STAGE_BG_RGB)
            stage_port = _draw_preview_outline(stage_port, r_port.size)

            self.land_title.configure(text=f"横位置: {land_name}   ({pattern['aspect']} · {pattern['frame_style']})")
            ctk_l = ctk.CTkImage(light_image=stage_land, dark_image=stage_land, size=(img_w, img_h))
            self.land_img_lbl.configure(image=ctk_l)
            self.land_img_lbl.image = ctk_l

            self.port_title.configure(text=f"縦位置: {port_name}   ({pattern['aspect']} · {pattern['frame_style']})")
            ctk_p = ctk.CTkImage(light_image=stage_port, dark_image=stage_port, size=(img_w, img_h))
            self.port_img_lbl.configure(image=ctk_p)
            self.port_img_lbl.image = ctk_p

        else:  # 1枚拡大
            self.single_stage.pack(fill="both", expand=True, padx=4, pady=4)
            pattern = self.selected_item.data

            avail_img_w = max(180, stage_w - 38)
            avail_img_h = max(140, stage_h - 56)

            scale = min(1.0, avail_img_w / 680.0, avail_img_h / 580.0)
            img_w = max(180, int(680 * scale))
            img_h = max(140, int(580 * scale))
            card_frame_w = img_w + 16
            card_frame_h = img_h + 34
            max_edge = min(1000, max(520, int(1000 * scale)))

            self.single_card.configure(width=card_frame_w, height=card_frame_h)
            self._zoom_stage_size = (img_w, img_h)

            if self._zoom_level > 0 or self._zoom_anim is not None:
                self._ensure_zoom_cache(base_im, meta, pattern, wm_cfgs, cap_cfg, name)
                disp = self._zoom_display_state()
                if disp is not None:
                    d_center, d_factor = disp
                    stage_single = self._compose_zoomed_single(
                        self._zoom_cache_img, img_w, img_h, center=d_center, factor=d_factor
                    )
                else:
                    stage_single = self._compose_zoomed_single(self._zoom_cache_img, img_w, img_h)
                if self._zoom_level > 0:
                    title_suffix = f"  ·  {int(round(PREVIEW_ZOOM_FACTORS[self._zoom_level] * 100))}%"
                else:
                    title_suffix = ""
            else:
                rendered = render_single_pattern(base_im, meta, pattern, wm_cfgs, cap_cfg, preview_max_edge=max_edge)
                stage_single = place_on_fixed_stage(rendered, img_w, img_h, bg_rgb=STAGE_BG_RGB)
                stage_single = _draw_preview_outline(stage_single, rendered.size)
                self._zoom_view_rect = (0.0, 0.0, 1.0, 1.0)
                title_suffix = ""

            self.single_title.configure(text=f"{name}   —   {pattern['folder']}  ({pattern['aspect']} · {pattern['frame_style']}){title_suffix}")
            ctk_s = ctk.CTkImage(light_image=stage_single, dark_image=stage_single, size=(img_w, img_h))
            self.single_img_lbl.configure(image=ctk_s)
            self.single_img_lbl.image = ctk_s
            self._update_preview_cursor()

        self._register_drop_recursive(self.preview_stage)

    # --- ファイル読込とカメラ機種スキャン ---
    def _on_drop_files(self, event):
        raw_paths = self.tk.splitlist(event.data)
        self._register_input_paths(raw_paths)

    def select_folder(self):
        folder = filedialog.askdirectory(title="書き出し元フォルダを選択")
        if folder:
            self._register_input_paths([folder])

    def select_files(self):
        files = filedialog.askopenfilenames(filetypes=[("JPEG/PNG Images", "*.jpg *.jpeg *.png")])
        if files:
            self._register_input_paths(files)

    def _register_input_paths(self, paths):
        valid_exts = {".jpg", ".jpeg", ".png"}
        collected = []
        for p in paths:
            path_obj = Path(p)
            if path_obj.is_dir():
                for child in sorted(path_obj.iterdir()):
                    if child.is_file() and child.suffix.lower() in valid_exts:
                        collected.append(str(child))
            elif path_obj.is_file() and path_obj.suffix.lower() in valid_exts:
                collected.append(str(path_obj))

        if not collected:
            messagebox.showwarning("画像なし", "対応する画像ファイル(.jpg / .png)が見つかりませんでした。")
            return

        self.image_files = collected
        self.single_preview_index = 0
        self._cached_dual_sources = None
        self._cached_single_source = None
        self._dual_land_index = 0
        self._dual_port_index = 0
        self._dual_active = "land"
        self._orientation_lists_cache = None
        self._reset_preview_zoom()
        self._exif_cache.clear()

        parent_name = Path(collected[0]).parent.name
        self.drop_label.configure(text=f"{len(collected)} 枚読込済  ({parent_name})", text_color="#4ade80")
        self.status_label.configure(text=f"読込完了: {len(collected)}枚")
        self._scan_cameras_in_files()
        self.schedule_preview_update()
        self._register_drop_recursive(self.cam_list_frame)

    def _scan_cameras_in_files(self):
        for w in self.cam_list_frame.winfo_children():
            w.destroy()
        self.camera_offset_widgets.clear()

        counts = {}
        for img_p in self.image_files:
            meta = self._get_exif_cached(img_p)
            cam = meta["camera"] or "EXIFカメラ名なし"
            counts[cam] = counts.get(cam, 0) + 1

        for cam, cnt in counts.items():
            r = ctk.CTkFrame(self.cam_list_frame, fg_color="transparent")
            r.pack(fill="x", padx=4, pady=2)
            ctk.CTkLabel(r, text=f"{cam} ({cnt})", width=175, anchor="w", font=ui_font(11)).pack(side="left", padx=2)
            min_e = ctk.CTkEntry(r, width=42, height=24, corner_radius=4, fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11))
            min_e.insert(0, "0")
            min_e.pack(side="left", padx=2)
            ctk.CTkLabel(r, text="分", font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=(1, 4))
            sec_e = ctk.CTkEntry(r, width=42, height=24, corner_radius=4, fg_color=COLOR_INPUT, border_width=1, border_color=COLOR_BORDER, font=ui_font(11))
            sec_e.insert(0, "0")
            sec_e.pack(side="left", padx=2)
            ctk.CTkLabel(r, text="秒", font=ui_font(11), text_color=COLOR_TEXT_SUB).pack(side="left", padx=1)
            self.camera_offset_widgets[cam] = (min_e, sec_e)

    def _collect_wm_configs(self):
        configs = []
        for w in self.wm_slot_widgets:
            mode_val = "PNG" if w["mode"].get() == "PNG" else "TEXT"
            configs.append({
                "enabled": w["enabled"].get(),
                "name": w["name_var"].get(),
                "mode": mode_val,
                "path": w["path"].get().strip(),
                "font_path": w["path"].get().strip(),
                "text": w["text"].get(),
                "position": w["pos"].get(),
                "size_pct": w["size"].get(),
                "margin_pct": w["margin"].get(),
                "opacity_pct": w["opacity"].get(),
                "tracking": w["tracking"].get(),
                "shadow": w["shadow"].get()
            })
        return configs

    def _collect_caption_config(self):
        raw_rules = self.cap_replace_entry.get().replace(",", "\n")
        clean_rules = []
        for r_line in raw_rules.splitlines():
            if "=" in r_line:
                k_part, v_part = r_line.split("=", 1)
                if k_part.strip():
                    clean_rules.append(f"{k_part.strip()}={v_part.strip()}")
        rules = "\n".join(clean_rules)
        return {
            "show_camera": self.cap_cam_var.get(),
            "show_lens": self.cap_lens_var.get(),
            "show_focal": self.cap_focal_var.get(),
            "show_fnumber": self.cap_fnum_var.get(),
            "show_shutter": self.cap_ss_var.get(),
            "show_iso": self.cap_iso_var.get(),
            "show_date": self.cap_date_var.get(),
            "custom_text": self.cap_custom_entry.get(),
            "font_path": self.cap_font_entry.get().strip(),
            "font_scale_pct": self.cap_font_scale_slider.get(),
            "bottom_space_pct": self.cap_bottom_space_slider.get(),
            "replace_rules": rules
        }

    # --- スレッドセーフ & 例外復帰保証付き一括並列書き出し ---
    def _set_export_progress_ui(self, prog: float, text: str):
        self.progress_bar.set(prog)
        self.status_label.configure(text=text)

    def _update_running_progress_ui(self, prog: float, text: str):
        if self._export_cancel_event.is_set():
            return
        self._set_export_progress_ui(prog, text)

    def _on_cancel_export(self):
        if not self._is_exporting:
            return
        self._export_cancel_event.set()
        self.status_label.configure(text="中止中… 処理中の分を書き切っています")

    def _restore_run_btn_ui(self):
        self._is_exporting = False
        if self.winfo_exists():
            self.run_btn.configure(
                state="normal",
                text="全パターン一括書き出し",
                command=self.start_batch_export
            )

    def _write_export_log(
        self,
        delivery_root: Path,
        start_dt: datetime,
        end_dt: datetime,
        elapsed: float,
        event_base: str,
        pattern_names: list,
        total_count: int,
        succeeded_filenames: list,
        failed_list: list,
        cancelled: bool,
        zip_created: bool,
        contact_info: str = "なし",
    ):
        if not delivery_root.exists():
            return None
        log_path = delivery_root / "_export_log.txt"
        lines = [
            "==================================================",
            "Instant Delivery & SNS Studio - Export Report",
            "==================================================",
            f"開始日時: {start_dt.strftime('%Y-%m-%d %H:%M:%S')}",
            f"終了日時: {end_dt.strftime('%Y-%m-%d %H:%M:%S')}",
            f"所要時間: {elapsed:.2f} 秒",
            f"イベント名: {event_base}",
            f"出力パターン: {', '.join(pattern_names)}",
            f"中止: {'あり' if cancelled else 'なし'}",
            f"ZIP作成: {'あり' if zip_created else 'なし'}",
            f"コンタクトシート: {contact_info}",
            f"対象総数: {total_count} 枚",
            f"成功枚数: {len(succeeded_filenames)} 枚",
            f"失敗枚数: {len(failed_list)} 枚",
            "",
            f"[成功ファイル一覧 ({len(succeeded_filenames)}件)]",
        ]
        if succeeded_filenames:
            lines.extend(succeeded_filenames)
        else:
            lines.append("(なし)")

        lines.append("")
        lines.append(f"[失敗ファイル一覧 ({len(failed_list)}件)]")
        if failed_list:
            for orig_name, pat_name, reason in failed_list:
                lines.append(f"{orig_name}  [パターン: {pat_name}]  {reason}")
        else:
            lines.append("(なし)")
        lines.append("")

        try:
            with open(log_path, "w", encoding="utf-8") as lf:
                lf.write("\n".join(lines))
            return None
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"

    def _build_export_dialog_message(
        self,
        success_count: int,
        failed_list: list,
        cancelled: bool,
        elapsed: float,
        log_err: str = None,
        sheet_err: str = None,
    ) -> str:
        parts = []
        if cancelled:
            parts.append("中止しました。処理中の分まで書き出しています。ZIP は作成していません。")
            parts.append("")

        parts.append(f"成功: {success_count} 枚")
        parts.append(f"失敗: {len(failed_list)} 枚")
        parts.append(f"中止: {'あり' if cancelled else 'なし'}")
        parts.append(f"所要時間: {elapsed:.1f} 秒")

        if failed_list:
            parts.append("")
            parts.append("【失敗した写真と理由】")
            for orig_name, pat_name, reason in failed_list[:10]:
                parts.append(f"・{orig_name} [{pat_name}]: {reason}")
            rest = len(failed_list) - 10
            if rest > 0:
                parts.append(f"ほか {rest} 件（全件は _export_log.txt を参照）")

        if log_err:
            parts.append("")
            parts.append(f"※ 警告: _export_log.txt の書き込みに失敗しました ({log_err})")

        if sheet_err:
            parts.append("")
            parts.append(f"※ 警告: コンタクトシートの作成に失敗しました ({sheet_err})")

        return "\n".join(parts)

    def start_batch_export(self):
        if self._is_exporting:
            return

        if not self.image_files:
            messagebox.showwarning("未選択", "先に写真フォルダまたは画像ファイルを選択してください。")
            return

        active_patterns = [dict(it.data) for it in self.pattern_items if it.data.get("enabled", True)]
        if not active_patterns:
            messagebox.showwarning("パターン未選択", "少なくとも1つの出力パターンにチェックを入れてください。")
            return

        out_root = filedialog.askdirectory(title="書き出し先の親フォルダを選択してください")
        if not out_root:
            return

        self._save_state_to_file(AUTOSAVE_FILE)

        self._export_cancel_event.clear()
        self._is_exporting = True
        self.run_btn.configure(
            state="normal",
            text="中止",
            command=self._on_cancel_export
        )
        self.progress_bar.set(0)
        wm_cfgs = self._collect_wm_configs()
        for cfg in wm_cfgs:
            if cfg.get("enabled", False) and cfg.get("mode") == "PNG":
                png_path = cfg.get("path", "")
                if png_path and os.path.exists(png_path):
                    try:
                        _load_logo_image_cached(png_path)
                    except Exception:
                        pass
        cap_cfg = self._collect_caption_config()
        sort_mode = self.sort_mode_cb.get()
        event_base = _sanitize_fs_name(self.event_name_entry.get().strip(), "Event")

        used_folders = set()
        for pat in active_patterns:
            base_folder = _sanitize_fs_name(pat.get("folder", ""), "Output")
            cand_folder = base_folder
            suffix_n = 2
            while cand_folder.lower() in used_folders:
                cand_folder = f"{base_folder}_{suffix_n}"
                suffix_n += 1
            used_folders.add(cand_folder.lower())
            pat["folder"] = cand_folder

        used_tags = set()
        for pat in active_patterns:
            raw = str(pat.get("filename_suffix", "") or "").strip()
            base_tag = _sanitize_fs_name(raw, "") if raw else ""
            if not base_tag:
                pat["_fname_tag"] = ""
                continue
            cand_tag = base_tag
            tag_n = 2
            while cand_tag.lower() in used_tags:
                cand_tag = f"{base_tag}_{tag_n}"
                tag_n += 1
            used_tags.add(cand_tag.lower())
            pat["_fname_tag"] = cand_tag

        make_zip = self.zip_var.get()
        make_contact = self.contact_sheet_var.get()
        sync_time = self.sync_time_var.get()
        try:
            jpeg_q = max(1, min(100, int(self.jpeg_q_entry.get() or 95)))
        except ValueError:
            jpeg_q = 95
        copyright_str = self.copyright_entry.get().strip()
        files_snapshot = list(self.image_files)
        exif_snapshot = dict(self._exif_cache)
        cancel_event = self._export_cancel_event
        write_abort_event = threading.Event()

        cam_offsets = {}
        for cam, (m_e, s_e) in self.camera_offset_widgets.items():
            try:
                total_sec = int(m_e.get() or 0) * 60 + int(s_e.get() or 0)
            except ValueError:
                total_sec = 0
            cam_offsets[cam] = total_sec

        def worker():
            start_dt = datetime.now()
            start_t = time.time()
            delivery_root = Path(out_root) / f"{event_base}_Delivery"
            pattern_names = [pat["folder"] for pat in active_patterns]
            try:
                items = []
                for p in files_snapshot:
                    meta = exif_snapshot.get(p) or extract_exif_metadata(p)
                    cam = meta["camera"] or "EXIFカメラ名なし"
                    offset_sec = cam_offsets.get(cam, 0)
                    corr_dt = meta["datetime"] + timedelta(seconds=offset_sec)
                    items.append({"path": p, "meta": meta, "corrected_dt": corr_dt, "name": Path(p).stem})

                if sort_mode.startswith("EXIF撮影日時順"):
                    items.sort(key=lambda x: (x["corrected_dt"], x["meta"]["subsec"], x["name"]))
                else:
                    items.sort(key=lambda x: x["name"])

                delivery_root.mkdir(parents=True, exist_ok=True)
                for pat in active_patterns:
                    (delivery_root / pat["folder"]).mkdir(parents=True, exist_ok=True)

                total_count = len(items)
                digits = max(3, len(str(total_count)))

                used_filenames = set()
                for idx, item in enumerate(items):
                    if sort_mode.startswith("リネームしない"):
                        stem_clean = _sanitize_fs_name(item["name"], f"image_{idx + 1}")
                    else:
                        stem_clean = f"{event_base}_{str(idx + 1).zfill(digits)}"
                    cand_name = f"{stem_clean}.jpg"
                    dup_n = 2
                    while cand_name.lower() in used_filenames:
                        cand_name = f"{stem_clean}_{dup_n}.jpg"
                        dup_n += 1
                    used_filenames.add(cand_name.lower())
                    item["out_filename"] = cand_name

                def process_one(idx_and_item):
                    idx, item = idx_and_item
                    if cancel_event.is_set() or write_abort_event.is_set():
                        return ("skipped", idx, item, None)

                    p = item["path"]
                    orig_name = Path(p).name
                    meta = item["meta"]
                    corr_dt = item["corrected_dt"]
                    base_filename = item["out_filename"]
                    current_stage = "画像読込"
                    in_write_op = False
                    written_paths = []
                    current_out_path = None

                    try:
                        with Image.open(p) as raw_im:
                            icc = raw_im.info.get("icc_profile")
                            base_im = ImageOps.exif_transpose(raw_im).convert("RGB")

                        for pat in active_patterns:
                            current_stage = pat["folder"]
                            in_write_op = False
                            out_img = render_single_pattern(base_im, meta, pat, wm_cfgs, cap_cfg)
                            tag = pat.get("_fname_tag", "")
                            pat_filename = f"{base_filename[:-4]}_{tag}.jpg" if tag else base_filename
                            out_path = delivery_root / pat["folder"] / pat_filename
                            exif_bytes = build_filtered_exif_bytes(meta, pat["exif_mode"], corr_dt, copyright_str)

                            save_kwargs = {"quality": jpeg_q, "subsampling": 0}
                            if icc:
                                save_kwargs["icc_profile"] = icc
                            if exif_bytes:
                                save_kwargs["exif"] = exif_bytes

                            current_out_path = out_path
                            in_write_op = True
                            out_img.save(str(out_path), "JPEG", **save_kwargs)
                            in_write_op = False
                            current_out_path = None
                            written_paths.append(out_path)

                            if sync_time:
                                try:
                                    ts = corr_dt.timestamp()
                                    os.utime(str(out_path), (ts, ts))
                                except OSError:
                                    pass

                        return ("ok", idx, item, None)
                    except Exception as exc:
                        is_write_err = bool(in_write_op and isinstance(exc, OSError))
                        for wp in written_paths:
                            try:
                                wp.unlink(missing_ok=True)
                            except OSError:
                                pass
                        if current_out_path is not None:
                            try:
                                current_out_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        reason = f"{type(exc).__name__}: {exc}"
                        return ("error", idx, item, (orig_name, current_stage, reason, is_write_err))

                max_workers = min(8, (os.cpu_count() or 4))
                succeeded_records = []
                failed_records = []
                consecutive_write_errors = 0
                write_abort_msg = None
                cancelled = False
                processed_count = 0
                next_idx = 0

                with ThreadPoolExecutor(max_workers=max_workers) as ex:
                    in_flight = set()

                    while next_idx < total_count and len(in_flight) < max_workers:
                        if cancel_event.is_set():
                            cancelled = True
                            break
                        fut = ex.submit(process_one, (next_idx, items[next_idx]))
                        in_flight.add(fut)
                        next_idx += 1

                    if cancel_event.is_set() and not cancelled:
                        cancelled = True

                    if cancelled:
                        self.after(0, lambda: self.status_label.configure(
                            text="中止中… 処理中の分を書き切っています"
                        ))

                    while in_flight:
                        done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)

                        if cancel_event.is_set() and not cancelled:
                            cancelled = True
                            self.after(0, lambda: self.status_label.configure(
                                text="中止中… 処理中の分を書き切っています"
                            ))

                        for fut in done:
                            status, idx, item, err_info = fut.result()
                            if status == "skipped":
                                continue

                            processed_count += 1
                            if status == "ok":
                                succeeded_records.append((idx, item))
                                consecutive_write_errors = 0
                            elif status == "error":
                                orig_name, pat_name, reason, is_write_err = err_info
                                failed_records.append((idx, orig_name, pat_name, reason))
                                if is_write_err and write_abort_msg is None:
                                    consecutive_write_errors += 1
                                    if len(succeeded_records) == 0 and consecutive_write_errors >= 3:
                                        write_abort_event.set()
                                        write_abort_msg = (
                                            f"保存先への書き込みエラーが冒頭から{consecutive_write_errors}件連続したため中断しました:\n"
                                            f"{orig_name} [{pat_name}] — {reason}"
                                        )
                                    elif len(succeeded_records) >= 1 and consecutive_write_errors >= 10:
                                        write_abort_event.set()
                                        write_abort_msg = (
                                            f"保存先への書き込みエラーが{consecutive_write_errors}件連続したため中断しました"
                                            f"（成功済: {len(succeeded_records)}枚）:\n"
                                            f"{orig_name} [{pat_name}] — {reason}"
                                        )

                        if not cancelled and write_abort_msg is None:
                            prog = processed_count / max(1, total_count)
                            msg = f"Processing: {processed_count} / {total_count}"
                            self.after(0, self._update_running_progress_ui, prog, msg)

                            while next_idx < total_count and len(in_flight) < max_workers:
                                if cancel_event.is_set():
                                    cancelled = True
                                    self.after(0, lambda: self.status_label.configure(
                                        text="中止中… 処理中の分を書き切っています"
                                    ))
                                    break
                                fut = ex.submit(process_one, (next_idx, items[next_idx]))
                                in_flight.add(fut)
                                next_idx += 1

                succeeded_records.sort(key=lambda x: x[0])
                failed_records.sort(key=lambda x: x[0])

                success_count = len(succeeded_records)
                succeeded_filenames = [it["out_filename"] for _, it in succeeded_records]
                failed_list = [(orig_n, pat_n, rsn) for _, orig_n, pat_n, rsn in failed_records]
                failed_orig_filenames = [orig_n for orig_n, _, _ in failed_list]
                export_summary = (success_count, failed_list, failed_orig_filenames)

                if write_abort_msg is not None:
                    end_dt = datetime.now()
                    elapsed_abort = time.time() - start_t
                    self._write_export_log(
                        delivery_root, start_dt, end_dt, elapsed_abort,
                        event_base, pattern_names, total_count,
                        succeeded_filenames, failed_list, cancelled, False
                    )
                    raise OSError(write_abort_msg)

                zip_created = False
                if make_zip and not cancelled and succeeded_filenames:
                    self.after(0, lambda: self.status_label.configure(text="Creating ZIP archives..."))
                    for pat in active_patterns:
                        folder_path = delivery_root / pat["folder"]
                        zip_path = delivery_root / f"{pat['folder']}.zip"
                        tag = pat.get("_fname_tag", "")
                        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                            for fname in sorted(succeeded_filenames):
                                actual_fname = f"{fname[:-4]}_{tag}.jpg" if tag else fname
                                f = folder_path / actual_fname
                                if f.is_file():
                                    zf.write(f, arcname=actual_fname)
                    zip_created = True

                contact_info = "なし"
                sheet_err = None
                if make_contact and not cancelled and succeeded_records:
                    self.after(0, lambda: self.status_label.configure(text="コンタクトシート作成中..."))
                    try:
                        entries = [(item["path"], item["out_filename"]) for _, item in succeeded_records]
                        earliest_dt = min(
                            (item["corrected_dt"] for _, item in succeeded_records if item.get("corrected_dt") is not None),
                            default=None,
                        )
                        pages = generate_contact_sheets(entries, delivery_root, event_base, len(entries), earliest_dt=earliest_dt)
                        contact_info = f"作成 ({pages}シート)"
                    except Exception as exc:
                        sheet_err = f"{type(exc).__name__}: {exc}"
                        contact_info = "作成失敗"

                end_dt = datetime.now()
                elapsed = time.time() - start_t
                log_err = self._write_export_log(
                    delivery_root, start_dt, end_dt, elapsed,
                    event_base, pattern_names, total_count,
                    succeeded_filenames, failed_list, cancelled, zip_created,
                    contact_info=contact_info
                )

                acc_success, acc_failed, _ = export_summary
                dialog_msg = self._build_export_dialog_message(
                    acc_success, acc_failed, cancelled, elapsed, log_err,
                    sheet_err=sheet_err
                )
                target_dir_str = str(delivery_root)

                if cancelled:
                    if acc_failed:
                        done_msg = f"中止 (成功:{acc_success}枚 失敗:{len(acc_failed)}枚 / {elapsed:.1f}s)"
                    else:
                        done_msg = f"中止 ({acc_success}枚完了 / {elapsed:.1f}s)"
                    dlg_title = "書き出し中止"
                elif acc_failed:
                    done_msg = f"完了 (成功:{acc_success}枚 失敗:{len(acc_failed)}枚 × {len(active_patterns)}パターン / {elapsed:.1f}s)"
                    dlg_title = "書き出し完了（一部失敗あり）"
                else:
                    done_msg = f"完了 ({acc_success}枚 × {len(active_patterns)}パターン / {elapsed:.1f}s)"
                    dlg_title = "書き出し完了"

                has_warn = bool(acc_failed or log_err or sheet_err)

                def _on_export_finished_ui(
                    m=done_msg, d=target_dir_str, is_cancel=cancelled,
                    title=dlg_title, body=dialog_msg, warn=has_warn
                ):
                    self._restore_run_btn_ui()
                    if is_cancel:
                        self.status_label.configure(text=m)
                    else:
                        self._set_export_progress_ui(1.0, m)
                        open_folder(d)
                    if warn:
                        messagebox.showwarning(title, body)
                    else:
                        messagebox.showinfo(title, body)

                self.after(0, _on_export_finished_ui)
            except Exception as exc:
                err_msg = str(exc)

                def _on_export_error_ui(m=err_msg):
                    self._restore_run_btn_ui()
                    self.status_label.configure(text=f"エラー中断: {m}")
                    messagebox.showerror("書き出しエラー", f"処理中にエラーが発生しました:\n{m}")

                self.after(0, _on_export_error_ui)
            finally:
                self.after(0, self._restore_run_btn_ui)

        threading.Thread(target=worker, daemon=True).start()

    # ==========================================
    # プリセット保存・読込 & 自動オートセーブ機能
    # ==========================================

    def _build_state_dict(self) -> dict:
        sel_idx = 0
        if self.selected_item in self.pattern_items:
            sel_idx = self.pattern_items.index(self.selected_item)
        return {
            "event_name": self.event_name_entry.get(),
            "sort_mode": self.sort_mode_cb.get(),
            "zip": self.zip_var.get(),
            "contact_sheet": self.contact_sheet_var.get(),
            "sync_time": self.sync_time_var.get(),
            "jpeg_q": self.jpeg_q_entry.get(),
            "copyright": self.copyright_entry.get(),
            "pro_mode": self.pro_mode_var.get(),
            "preview_mode": self.preview_layout_mode.get(),
            "selected_pattern_index": sel_idx,
            "wm_configs": self._collect_wm_configs(),
            "caption_config": self._collect_caption_config(),
            "patterns": [it.data for it in self.pattern_items]
        }

    def _save_state_to_file(self, filepath: Path) -> bool:
        try:
            filepath.parent.mkdir(parents=True, exist_ok=True)
            data = self._build_state_dict()
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            return True
        except Exception:
            return False

    def _apply_state_dict(self, data: dict):
        if "event_name" in data:
            self.event_name_entry.delete(0, "end")
            self.event_name_entry.insert(0, data["event_name"])
        if "sort_mode" in data:
            self.sort_mode_cb.set(data["sort_mode"])
        if "zip" in data:
            self.zip_var.set(bool(data["zip"]))
        if "contact_sheet" in data:
            self.contact_sheet_var.set(bool(data["contact_sheet"]))
        if "sync_time" in data:
            self.sync_time_var.set(bool(data["sync_time"]))
        if "jpeg_q" in data:
            self.jpeg_q_entry.delete(0, "end")
            self.jpeg_q_entry.insert(0, str(data["jpeg_q"]))
        if "copyright" in data:
            self.copyright_entry.delete(0, "end")
            self.copyright_entry.insert(0, data["copyright"])
        if "preview_mode" in data and data["preview_mode"] in ["全パターン比較", "縦横向き比較", "1枚拡大"]:
            self.preview_layout_mode.set(data["preview_mode"])
        if "pro_mode" in data:
            self.pro_mode_var.set(bool(data["pro_mode"]))
            self._toggle_ui_mode()

        # wm_configs の復元（最大20枠対応）
        saved_wm_list = data.get("wm_configs", [])
        if saved_wm_list:
            target_count = max(WM_SLOT_MIN, min(WM_SLOT_MAX, len(saved_wm_list)))
            # 現在の枠数を target_count に調整
            while len(self.wm_slot_widgets) < target_count:
                default_dict = {
                    "enabled": False, "mode": "PNG", "text": "", "pos": "右下",
                    "size_pct": 10.0, "margin_pct": 2.5, "opacity_pct": 90.0,
                    "tracking": 8.0, "shadow": "弱", "path": "", "font_path": "",
                    "name": ""
                }
                self._create_wm_slot(default_dict)
            while len(self.wm_slot_widgets) > target_count:
                idx = len(self.wm_slot_widgets) - 1
                self.wm_slot_frames[idx].destroy()
                self.wm_slot_frames.pop(idx)
                self.wm_slot_widgets.pop(idx)
            self._refresh_wm_slot_labels()

            for w, saved_wm in zip(self.wm_slot_widgets, saved_wm_list):
                w["enabled"].set(saved_wm.get("enabled", False))
                w["name_var"].set(saved_wm.get("name", ""))
                m_str = "PNG" if saved_wm.get("mode") == "PNG" else "テキスト(フォント)"
                w["mode"].set(m_str)
                w["pick_btn"].configure(text="PNG参照" if m_str == "PNG" else "フォント選択")
                w["path"].delete(0, "end")
                w["path"].insert(0, saved_wm.get("path", saved_wm.get("font_path", "")))
                w["text"].delete(0, "end")
                w["text"].insert(0, saved_wm.get("text", ""))
                w["pos"].set(saved_wm.get("position", saved_wm.get("pos", "右下")))
                w["size"].set(saved_wm.get("size_pct", saved_wm.get("size", 12.0)))
                w["margin"].set(saved_wm.get("margin_pct", saved_wm.get("margin", 2.0)))
                w["opacity"].set(saved_wm.get("opacity_pct", 90.0))
                w["tracking"].set(saved_wm.get("tracking", 8.0))
                w["shadow"].set(saved_wm.get("shadow", "弱"))

            self._refresh_wm_slot_labels()
            cur_label = self._wm_slot_labels[max(0, min(self._current_wm_idx, len(self._wm_slot_labels) - 1))]
            self.slot_selector.set(cur_label)
            self._switch_wm_slot_view(cur_label)

        cap_saved = data.get("caption_config", {})
        if cap_saved:
            self.cap_cam_var.set(cap_saved.get("show_camera", True))
            self.cap_lens_var.set(cap_saved.get("show_lens", True))
            self.cap_focal_var.set(cap_saved.get("show_focal", False))
            self.cap_fnum_var.set(cap_saved.get("show_fnumber", False))
            self.cap_ss_var.set(cap_saved.get("show_shutter", False))
            self.cap_iso_var.set(cap_saved.get("show_iso", False))
            self.cap_date_var.set(cap_saved.get("show_date", False))

            self.cap_custom_entry.delete(0, "end")
            self.cap_custom_entry.insert(0, cap_saved.get("custom_text", ""))

            self.cap_font_entry.delete(0, "end")
            self.cap_font_entry.insert(0, cap_saved.get("font_path", ""))

            self.cap_font_scale_slider.set(cap_saved.get("font_scale_pct", 100.0))
            self.cap_bottom_space_slider.set(cap_saved.get("bottom_space_pct", 5.0))

            if "replace_rules" in cap_saved:
                self.cap_replace_entry.delete(0, "end")
                self.cap_replace_entry.insert(0, cap_saved["replace_rules"].replace("\n", ", "))

        patterns = data.get("patterns", [])
        if patterns:
            for it in list(self.pattern_items):
                it.destroy()
            self.pattern_items.clear()
            for pat in patterns:
                self.add_pattern_item(pat, select_now=False)

            sel_idx = int(data.get("selected_pattern_index", len(self.pattern_items) - 1))
            sel_idx = max(0, min(sel_idx, len(self.pattern_items) - 1))
            self.select_pattern_item(self.pattern_items[sel_idx])

    def _restore_autosave_if_exists(self) -> bool:
        if not AUTOSAVE_FILE.exists():
            return False
        try:
            with open(AUTOSAVE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._apply_state_dict(data)
            self.status_label.configure(text="前回の設定を自動復元しました")
            return True
        except Exception:
            return False

    def _on_close_window(self):
        self._save_state_to_file(AUTOSAVE_FILE)
        self.destroy()

    def save_preset(self):
        p = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON Preset", "*.json")])
        if not p:
            return
        if self._save_state_to_file(Path(p)):
            messagebox.showinfo("保存完了", "プリセットを保存しました。")
        else:
            messagebox.showerror("保存エラー", "プリセットの保存に失敗しました。保存先の権限や空き容量を確認してください。")

    def load_preset(self):
        p = filedialog.askopenfilename(filetypes=[("JSON Preset", "*.json")])
        if not p:
            return
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("プリセットの形式が不正です。")
            self._apply_state_dict(data)
            self.schedule_preview_update()
            messagebox.showinfo("読込完了", "プリセットを読み込みました。")
        except Exception as exc:
            messagebox.showerror("読込エラー", f"プリセットの読み込みに失敗しました:\n{exc}")


if __name__ == "__main__":
    app = PhotoDeliveryApp()
    app.mainloop()

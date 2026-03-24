# cSpell:disable
"""
╔══════════════════════════════════════════════════════════════════════════════╗
║   COBEDITPRO FREE BOT v3.1                                                   ║
║   Architecture: App ↔ Railway REST API (direct, no Telegram)                ║
║   No payment code, no premium tiers, no Telegram dependency                 ║
╚══════════════════════════════════════════════════════════════════════════════╝

ENVIRONMENT VARIABLES:
  REQUIRED:
    GOOGLE_API_KEY      → aistudio.google.com/apikey (free, ~500 edits/day)
    APP_API_SECRET      → any strong random string — secures your REST API

  OPTIONAL:
    GOOGLE_API_KEY_2 … _5  → extra keys for more daily quota
    HUGGINGFACE_API_KEY    → free fallback when Gemini is busy
    STABILITY_API_KEY      → extra free fallback
    ELEVENLABS_API_KEY     → voice cloning (10k chars/month free)

FREE TIER:
  Unlimited edits/day • Fast + Pro + Ultra quality • All features unlocked
"""

import os, io, json, base64, logging, tempfile, traceback, re, time
from datetime import datetime, timedelta
from pathlib import Path
import numpy as np
from PIL import (Image, ImageEnhance, ImageFilter, ImageOps,
                 ImageDraw, ImageChops, ImageColor)
import aiohttp
from aiohttp import web

# ═══════════════════════════════════════════════════════════════════════
#  TELEGRAM STUBS
# ═══════════════════════════════════════════════════════════════════════
try:
    from telegram import (
        InlineKeyboardMarkup, InlineKeyboardButton, InputFile, Update,
    )
    from telegram.ext import ContextTypes
    TELEGRAM_AVAILABLE = True
except ImportError:
    TELEGRAM_AVAILABLE = False

    class InlineKeyboardMarkup:
        def __init__(self, keyboard=None): self.keyboard = keyboard or []

    class InlineKeyboardButton:
        def __init__(self, text='', **kwargs): self.text = text

    class InputFile:
        def __init__(self, f=None, filename=''): self.f = f

    class _FakeMessage:
        async def reply_text(self, *a, **kw): pass
        async def edit_text(self, *a, **kw): pass
        async def delete(self, *a, **kw): pass

    class _FakeBot:
        async def send_video(self, *a, **kw): pass

    class _FakeContext:
        args = []
        bot  = _FakeBot()

    class _FakeUpdate:
        effective_user = type('U', (), {'id': 'free_user'})()
        effective_chat = type('C', (), {'id': 0})()
        message        = _FakeMessage()
        callback_query = None

    class ContextTypes:
        DEFAULT_TYPE = _FakeContext

# ═══════════════════════════════════════════════════════════════════════
#  CONFIG
# ═══════════════════════════════════════════════════════════════════════
TELEGRAM_TOKEN = ""
ANTHROPIC_KEY  = os.environ.get("ANTHROPIC_API_KEY",  "")
GROQ_KEY       = os.environ.get("GROQ_API_KEY",       "")
CUSTOM_URL     = os.environ.get("CUSTOM_MODEL_URL",   "")
CUSTOM_KEY     = os.environ.get("CUSTOM_MODEL_KEY",   "")
CUSTOM_NAME    = os.environ.get("CUSTOM_MODEL_NAME",  "custom-model")
ADMIN_ID       = int(os.environ.get("ADMIN_TELEGRAM_ID", "0"))
PORT           = int(os.environ.get("PORT", 8080))
WEBHOOK_URL    = os.environ.get("WEBHOOK_URL", "")
ELEVENLABS_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
STABILITY_KEY  = os.environ.get("STABILITY_API_KEY",  "").strip()
APP_API_SECRET = os.environ.get("APP_API_SECRET",     "").strip()

def _load_google_keys() -> list:
    keys = []
    single = os.environ.get("GOOGLE_API_KEY", "").strip()
    if single: keys.append(single)
    for i in range(1, 6):
        k = os.environ.get(f"GOOGLE_API_KEY_{i}", "").strip()
        if k and k not in keys: keys.append(k)
    return keys

GOOGLE_KEYS = _load_google_keys()
GOOGLE_KEY  = GOOGLE_KEYS[0] if GOOGLE_KEYS else ""
_gkey_index = 0
_gkey_lock  = __import__('threading').Lock()

def _next_google_key() -> str:
    global _gkey_index
    if not GOOGLE_KEYS: return ""
    with _gkey_lock:
        return GOOGLE_KEYS[_gkey_index % len(GOOGLE_KEYS)]

def _rotate_google_key():
    global _gkey_index
    with _gkey_lock:
        _gkey_index = (_gkey_index + 1) % max(len(GOOGLE_KEYS), 1)
    log.info(f"🔄 Google key rotated → slot {_gkey_index + 1}/{len(GOOGLE_KEYS)}")

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

def _load_hf_keys() -> list:
    keys = []
    single = os.environ.get("HUGGINGFACE_API_KEY", "").strip()
    if single: keys.append(single)
    for i in range(2, 6):
        k = os.environ.get(f"HUGGINGFACE_API_KEY_{i}", "").strip()
        if k and k not in keys: keys.append(k)
    return keys

HF_KEYS  = _load_hf_keys()
_hf_idx  = 0
_hf_lock = __import__('threading').Lock()

def _next_hf_key() -> str:
    global _hf_idx
    if not HF_KEYS: return ""
    with _hf_lock: return HF_KEYS[_hf_idx % len(HF_KEYS)]

def _rotate_hf_key():
    global _hf_idx
    with _hf_lock:
        _hf_idx = (_hf_idx + 1) % max(len(HF_KEYS), 1)
    log.info(f"🔄 HF key rotated → slot {_hf_idx + 1}/{len(HF_KEYS)}")

# ═══════════════════════════════════════════════════════════════════════
#  SUBSCRIPTION PLANS
#  ✅ FREE PLAN: Unlimited edits, all tiers (fast + pro + ultra)
# ═══════════════════════════════════════════════════════════════════════
ALL_TIERS = ["fast", "pro", "ultra"]

PLANS = {
    "free":  {"name": "🆓 Free",  "stars": 0,    "daily_edits": 99999, "tiers": ALL_TIERS, "desc": "Unlimited edits • All quality tiers"},
    "basic": {"name": "⭐ Basic", "stars": 500,   "daily_edits": 99999, "tiers": ALL_TIERS, "desc": "Unlimited edits • All quality tiers"},
    "pro":   {"name": "💫 Pro",   "stars": 1500,  "daily_edits": 99999, "tiers": ALL_TIERS, "desc": "Unlimited edits • All quality tiers"},
    "ultra": {"name": "💎 Ultra", "stars": 3000,  "daily_edits": 99999, "tiers": ALL_TIERS, "desc": "Unlimited edits • All quality tiers"},
}

TIERS = {
    "fast":  {"label": "⚡ Fast",  "models": ["gemini-3.1-flash-image-preview", "gemini-2.0-flash-exp", "gemini-2.0-flash-preview-image-generation"]},
    "pro":   {"label": "✨ Pro",   "models": ["gemini-2.5-flash-preview-05-20", "gemini-2.5-flash-image", "gemini-3.1-flash-image-preview", "gemini-2.0-flash-exp"]},
    "ultra": {"label": "💎 Ultra", "models": ["gemini-3.1-pro-image-preview", "gemini-2.5-flash-preview-05-20", "gemini-2.5-flash-image", "gemini-3.1-flash-image-preview", "gemini-2.0-flash-exp"]},
}

GRADE_MODELS = {
    "claude-sonnet":   ("Claude Sonnet 4 ⭐",  "anthropic", "claude-sonnet-4-20250514"),
    "claude-haiku":    ("Claude Haiku 4 ⚡",   "anthropic", "claude-haiku-4-5-20251001"),
    "gemini-20-flash": ("Gemini 2.0 Flash 🍌", "google",    "gemini-2.0-flash"),
    "groq-90b":        ("Llama 3.2 90B 🚀",    "groq",      "llama-3.2-90b-vision-preview"),
}
DEFAULT_GRADE_MODEL = "claude-sonnet"

STYLE_PRESETS = [
    ("🎬 Cinematic",   "Apply professional cinematic teal-orange color grading, crushed blacks, lifted shadows, film atmosphere"),
    ("🌅 Golden Hour", "Warm golden sunset light, soft amber glow, long shadows, dreamy atmosphere"),
    ("⚫ Film Noir",   "Classic black and white film noir, dramatic shadows, moody atmosphere, grain"),
    ("🌸 Anime",       "Transform to anime illustration style, clean outlines, vibrant colors, cel-shading"),
    ("🏮 Cyberpunk",   "Neon-lit cyberpunk, electric blue and magenta, rain reflections, dark shadows"),
    ("🧸 3D Figurine", "Transform subject to collectible vinyl toy figurine on a stand, studio product lighting"),
    ("🎨 Oil Paint",   "Rich classical oil painting, visible brushstrokes, textured canvas, gallery quality"),
    ("📷 Vintage",     "Authentic vintage film look, faded colors, light leaks, warm grain, analog feel"),
    ("❄️ Winter",      "Winter wonderland, snow, frost, cold blue-white light, breath mist"),
    ("🔥 Dramatic",    "Extreme contrast, vivid colors, god rays of light, epic cinematic atmosphere"),
    ("✨ Fantasy",     "Magical fantasy, glowing particles, mystical fog, enchanted ethereal lighting"),
    ("🤖 Futuristic",  "Sci-fi holographic overlays, blue tech glow, clean minimalist future"),
]

MODE_EDIT  = "edit"
MODE_GRADE = "grade"

# ═══════════════════════════════════════════════════════════════════════
#  USER DATABASE
# ═══════════════════════════════════════════════════════════════════════
user_db: dict[str, dict] = {}

def get_user(uid: str) -> dict:
    if uid not in user_db:
        user_db[uid] = {
            "plan": "free", "plan_expires": None,
            "edits_today": 0, "edit_date": None,
            "total_edits": 0,
            "joined": datetime.now().strftime("%Y-%m-%d"),
        }
    return user_db[uid]

def reset_daily_if_needed(uid: str):
    u     = get_user(uid)
    today = datetime.now().strftime("%Y-%m-%d")
    if u["edit_date"] != today:
        u["edits_today"] = 0
        u["edit_date"]   = today

def check_plan_expired(uid: str):
    # No-op in free version — all plans are perpetual free
    pass

def can_edit(uid: str) -> tuple:
    # ✅ Always allow — no limits in free version
    return True, ""

def use_edit(uid: str):
    reset_daily_if_needed(uid)
    u = get_user(uid)
    u["edits_today"] += 1
    u["total_edits"] += 1

def can_use_tier(uid: str, tier: str) -> bool:
    # ✅ All tiers available to everyone
    return True

def activate_plan(uid: str, plan_key: str):
    u = get_user(uid)
    u["plan"] = plan_key
    u["plan_expires"] = None   # no expiry in free version
    log.info(f"User {uid} plan set: {plan_key}")

sessions: dict[str, dict] = {}

def get_session(uid: str) -> dict:
    if uid not in sessions:
        sessions[uid] = {
            "image": None, "orig": None, "history": [],
            "video": None, "thumb": None,
            "mode": MODE_EDIT, "tier": "ultra",   # default to best tier
            "grade_model": DEFAULT_GRADE_MODEL,
            "edit_count": 0, "scenes": [],
            "scene_mode": False, "multi_images": [],
        }
    return sessions[uid]

# ═══════════════════════════════════════════════════════════════════════
#  SUBSCRIPTION UI
# ═══════════════════════════════════════════════════════════════════════
def subscription_keyboard():
    if TELEGRAM_AVAILABLE:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 My Usage", callback_data="myplan")],
        ])
    return {"myplan": "📊 My Usage"}

def plan_info_text(uid) -> str:
    reset_daily_if_needed(str(uid))
    u    = get_user(str(uid))
    used = u["edits_today"]
    return (
        f"👤 Plan: 🆓 Free (All features unlocked)\n"
        f"Today: {used} edits used (unlimited)\n"
        f"Tiers: Fast + Pro + Ultra ✅\n"
        f"Total edits: {u['total_edits']}\n"
        f"Member since: {u['joined']}"
    )

WELCOME = (
    "✨ CobeditPro — AI Photo & Video Editor\n\n"
    "All features free. Send a photo then describe the edit.\n"
    "Features: Photo edit, Video edit, Scene timeline, Voice dub, VCall face swap.\n"
    "Quality tiers: /fast · /pro · /ultra (all free)"
)

# ═══════════════════════════════════════════════════════════════════════
#  SMART PROMPT ENHANCER
# ═══════════════════════════════════════════════════════════════════════
def _detect_edit_type(prompt: str) -> str:
    p = prompt.lower()
    if any(w in p for w in ["remove", "delete", "erase", "clean up", "get rid", "take out", "wipe"]):
        return "removal"
    if any(w in p for w in ["upscale", "sharpen", "enhance", "restore", "denoise", "hd", "4k", "quality", "hdr", "resolution"]):
        return "enhancement"
    if any(w in p for w in ["anime", "cartoon", "painting", "sketch", "oil paint", "watercolor", "3d render", "art style", "illustration", "comic"]):
        return "style_transfer"
    if any(w in p for w in ["face", "skin", "eyes", "hair", "makeup", "beard", "wrinkle", "teeth", "smile",
                             "nose", "lips", "eyebrow", "chin", "jaw", "freckle", "scar", "acne", "complexion"]):
        return "face"
    if any(w in p for w in ["add ", "insert", "put ", "place ", "include ", "give me", "give him", "give her", "give them"]):
        return "addition"
    if any(w in p for w in ["color grade", "colour grade", "cinematic grade", "lut", "grade", "vintage", "filter",
                             "teal and orange", "warm tone", "cool tone", "cinematic look", "film look"]):
        return "color_grade"
    if any(w in p for w in ["color", "colour", "tone", "teal", "warm", "cool", "saturati", "contrast"]):
        return "color_grade"
    if any(w in p for w in ["light", "lighting", "shadow", "bright", "dark", "glow", "sunlight", "lamp", "exposure", "dramatic light"]):
        return "lighting"
    if any(w in p for w in ["shirt", "dress", "jacket", "outfit", "cloth", "wear", "costume", "shoes", "pants", "suit", "uniform", "top"]):
        return "clothing"
    if any(w in p for w in ["background", "backdrop", "behind me", "scene", "environment", "location", "wall", "floor", "ceiling", "set"]):
        return "background"
    return "general"

def _build_preservation_block(edit_type: str) -> str:
    base = (
        "PRESERVE EXACTLY (do not alter under any circumstances):\n"
        "• Subject's face: bone structure, eyes, nose, lips, skin tone, pores, age, expression\n"
        "• Subject's identity: must be recognisably the same person\n"
    )
    if edit_type == "background":
        return base + (
            "• Subject's full body, clothing, accessories, hair\n"
            "• Subject's position, pose, scale in frame\n"
            "• Foreground elements not mentioned\n"
        )
    if edit_type == "clothing":
        return base + (
            "• Background and environment exactly as-is\n"
            "• Body shape, pose, and proportions\n"
            "• Lighting direction and intensity\n"
        )
    if edit_type == "face":
        return base.replace(
            "face: bone structure, eyes, nose, lips, skin tone, pores, age, expression\n",
            "face EXCEPT the specific feature requested\n") + (
            "• Background, clothing, body exactly as-is\n"
        )
    if edit_type == "lighting":
        return base + (
            "• All objects, clothing, background content\n"
            "• Colours (only intensity/direction of light changes)\n"
        )
    if edit_type == "color_grade":
        return base + (
            "• All objects, people, background content\n"
            "• Sharpness and detail (only colour/tone changes)\n"
        )
    if edit_type == "removal":
        return base + (
            "• Everything in the image EXCEPT the specified object\n"
            "• Fill removed area with realistic background continuation\n"
        )
    if edit_type == "addition":
        return base + (
            "• All existing elements of the image\n"
            "• New element must integrate physically (lighting, shadows, perspective)\n"
        )
    if edit_type == "style_transfer":
        return (
            "PRESERVE (in style-adapted form):\n"
            "• Subject's recognisable identity and features\n"
            "• Composition and layout\n"
            "• Core content — adapt STYLE not CONTENT\n"
        )
    return base + "• All background elements\n• All non-requested elements\n"

def enhance_prompt(prompt: str, tier: str) -> str:
    base      = prompt.strip()
    edit_type = _detect_edit_type(base)
    preserve  = _build_preservation_block(edit_type)

    if tier == "fast":
        type_hints = {
            "background":    "New background must match subject's lighting and cast correct shadows on subject.",
            "face":          "Edit only the specific facial feature requested. All other face elements unchanged.",
            "clothing":      "New clothing must follow body shape, drape naturally, and match scene lighting.",
            "lighting":      "Adjust light naturally. Preserve all colours and materials.",
            "color_grade":   "Apply grade uniformly. Preserve sharpness and detail.",
            "removal":       "Fill removed area with seamless background continuation using correct perspective.",
            "addition":      "New element must cast shadows, receive light, and match scene depth.",
            "style_transfer":"Maintain subject identity in new art style.",
            "enhancement":   "Enhance resolution and detail. Do not alter composition or colours.",
            "general":       "Photorealistic result. Edit only what was requested.",
        }.get(edit_type, "")
        return (
            f"EDIT: {base}\n\n"
            f"{preserve}\n"
            f"QUALITY: Photorealistic. Natural. Seamless. {type_hints}"
        )

    elif tier == "pro":
        type_specific = {
            "background": (
                "BACKGROUND REPLACEMENT RULES:\n"
                "1. Extract subject with pixel-perfect edge masking — hair strands, fine edges included.\n"
                "2. New background must have correct depth of field matching original camera.\n"
                "3. Subject must cast correct shadows onto new background.\n"
                "4. Ambient light from new background must wrap onto subject edges (colour spill).\n"
                "5. Ground contact: correct shadow/reflection at subject's feet.\n"
            ),
            "face": (
                "FACIAL EDIT RULES:\n"
                "1. Surgical precision — alter ONLY the specified feature.\n"
                "2. Match surrounding skin texture, pores, and tone seamlessly.\n"
                "3. Preserve micro-expressions and natural asymmetry.\n"
                "4. New feature must receive identical lighting to rest of face.\n"
                "5. Zero uncanny valley — result must look naturally born that way.\n"
            ),
            "clothing": (
                "CLOTHING EDIT RULES:\n"
                "1. New clothing must follow body shape with realistic fabric physics.\n"
                "2. Correct wrinkles, folds, and drape for fabric type and body pose.\n"
                "3. Match scene lighting — shadows under arms, collar, waist.\n"
                "4. Correct fabric texture: cotton, silk, denim, leather behave differently.\n"
                "5. No clothing bleeding through body or floating away from it.\n"
            ),
            "removal": (
                "OBJECT REMOVAL RULES:\n"
                "1. Remove target completely — zero residual pixels.\n"
                "2. Fill with seamless background continuation using correct perspective.\n"
                "3. Reconstruct any occluded background elements realistically.\n"
                "4. Lighting and shadows in fill area must match surroundings.\n"
                "5. Texture in fill area must be continuous with adjacent regions.\n"
            ),
            "addition": (
                "OBJECT ADDITION RULES:\n"
                "1. New element must have correct perspective matching scene vanishing points.\n"
                "2. Cast accurate shadows from scene's light source direction.\n"
                "3. Receive ambient occlusion where it contacts other surfaces.\n"
                "4. Match scene colour temperature and white balance.\n"
                "5. Correct depth of field — if scene has bokeh, element at same depth shares it.\n"
            ),
            "style_transfer": (
                "STYLE TRANSFER RULES:\n"
                "1. Apply style consistently across entire image — no partial styling.\n"
                "2. Maintain subject's recognisable identity adapted to new style.\n"
                "3. Adapt lighting to style (anime = flat cel shading, oil = visible brush direction).\n"
                "4. Style must feel intentional and professional — not AI-filtered.\n"
            ),
            "lighting": (
                "LIGHTING EDIT RULES:\n"
                "1. New light source must be physically plausible and consistent.\n"
                "2. All surfaces receive correct diffuse + specular response to new light.\n"
                "3. Cast shadows follow scene geometry accurately.\n"
                "4. Subsurface scattering on skin where applicable.\n"
                "5. Colour temperature shift affects all elements equally.\n"
            ),
        }.get(edit_type, (
            "EDIT RULES:\n"
            "1. Maximum precision — alter only what was explicitly requested.\n"
            "2. All edits must be physically plausible and photorealistic.\n"
            "3. Seamless integration — no visible boundaries around edited regions.\n"
            "4. Match original camera characteristics throughout.\n"
        ))
        return (
            f"USER REQUEST: {base}\n\n"
            f"{preserve}\n"
            f"{type_specific}\n"
            "FINAL QUALITY STANDARD:\n"
            "• Cinema-grade photorealism — indistinguishable from an unedited photograph\n"
            "• Zero artifacts, halos, or seams at edit boundaries\n"
            "• Professional retouching quality — magazine/film production standard\n"
            "• High resolution, sharp detail, correct noise texture\n"
        )

    else:  # ultra
        type_specific = {
            "background": (
                "ULTRA BACKGROUND REPLACEMENT — CINEMA STANDARD:\n"
                "1. Alpha matte: sub-pixel precision on all edges including motion blur fringe, "
                "hair wisps, transparent fabrics, and glass reflections.\n"
                "2. Image-based lighting: sample new background's dominant light colours and "
                "direction, apply as environment light onto subject.\n"
                "3. Ground truth contact: correct shadow shape, penumbra softness, and contact "
                "occlusion darkening where subject meets new ground.\n"
                "4. Atmospheric perspective: if background has depth, apply correct haze/desaturation.\n"
                "5. Lens coherence: background bokeh radius must match subject's apparent focal length.\n"
                "6. Reflections: if subject has reflective surfaces, update reflections to show new background.\n"
            ),
            "face": (
                "ULTRA FACIAL EDIT — MEDICAL PRECISION:\n"
                "1. Alter ONLY the precisely specified feature — adjacent features unchanged at pixel level.\n"
                "2. Subsurface scattering: skin must show realistic light transmission at thin areas.\n"
                "3. Micro-detail continuity: pores, fine lines, skin texture must be seamless across edit boundary.\n"
                "4. Specular coherence: skin highlights on edited area must match scene's light direction.\n"
                "5. Natural imperfection: result must have the same natural asymmetry as the original.\n"
                "6. Zero uncanny valley — a forensic examiner must not be able to identify the edit.\n"
            ),
            "removal": (
                "ULTRA OBJECT REMOVAL — FORENSIC STANDARD:\n"
                "1. Target object removed completely — zero residual pixels, shadows, or reflections.\n"
                "2. Background reconstruction: generate plausible, detailed background behind removed object.\n"
                "3. Remove associated cast shadows and ambient occlusion from removed object.\n"
                "4. If removed object reflected in other surfaces, clean those reflections too.\n"
                "5. Texture synthesis in fill area must be indistinguishable from adjacent regions.\n"
            ),
            "addition": (
                "ULTRA OBJECT ADDITION — VFX STANDARD:\n"
                "1. New object rendered with physically-based materials matching scene lighting setup.\n"
                "2. Ray-accurate shadows: correct penumbra, self-shadowing, and shadow colour.\n"
                "3. Ambient occlusion: contact darkening where object meets other surfaces.\n"
                "4. Global illumination bounce: light reflected from new object onto surroundings.\n"
                "5. Correct depth of field integration — object blurs at same rate as scene depth.\n"
                "6. If object is near light sources, generate appropriate caustics or bloom.\n"
            ),
        }.get(edit_type, (
            "ULTRA PRECISION EDIT:\n"
            "1. Alter only the explicitly requested elements with surgical precision.\n"
            "2. Every pixel must be physically accurate and photorealistic.\n"
            "3. Full lighting simulation — shadows, reflections, ambient occlusion all correct.\n"
            "4. Sub-pixel edge quality — no halos, fringing, or compositing artifacts.\n"
            "5. Camera-accurate: match original lens distortion, chromatic aberration, and grain.\n"
        ))
        return (
            f"USER REQUEST: {base}\n\n"
            f"{preserve}\n"
            f"{type_specific}\n"
            "ULTRA QUALITY MANDATE:\n"
            "• Output must pass as an unedited RAW photograph from a professional camera\n"
            "• Award-winning commercial photography / Hollywood VFX standard\n"
            "• Every material physically accurate: skin, fabric, glass, metal, water, hair\n"
            "• Lighting simulation complete: direct, ambient, bounce, subsurface, caustic\n"
            "• Zero artifacts — a pixel-peeping expert must find no evidence of editing\n"
            "• Preserve original camera DNA: same focal length feel, noise character, colour science\n"
            "• If in doubt: err on the side of preservation — less is more\n"
        )

# ═══════════════════════════════════════════════════════════════════════
#  GEMINI IMAGE GENERATION ENGINE
# ═══════════════════════════════════════════════════════════════════════
def _call_gemini(api_key: str, model_name: str, enhanced: str, img_bytes: bytes):
    from google import genai
    from google.genai import types
    client   = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model    = model_name,
        contents = [enhanced, types.Part.from_bytes(data=img_bytes, mime_type="image/png")],
        config   = types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
    )
    desc = ""
    for part in response.candidates[0].content.parts:
        if part.text:
            desc = part.text.strip()
        elif part.inline_data:
            return Image.open(io.BytesIO(part.inline_data.data)).convert("RGB"), desc
    return None, desc

def run_gemini_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    if not GOOGLE_KEYS:
        return None, "❌ GOOGLE_API_KEY not set. Add it in Railway environment variables."
    enhanced   = enhance_prompt(prompt, tier)
    model_list = TIERS[tier]["models"]
    orig_size  = img.size
    MAX_SIDE   = {"fast": 1024, "pro": 1536, "ultra": 2048}.get(tier, 1024)
    send_img   = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    buf = io.BytesIO()
    send_img.save(buf, "PNG", optimize=True)
    img_bytes  = buf.getvalue()
    num_keys   = len(GOOGLE_KEYS)
    last_error = "Unknown"
    for key_attempt in range(num_keys):
        api_key = _next_google_key()
        for model_name in model_list:
            try:
                result_image, description = _call_gemini(api_key, model_name, enhanced, img_bytes)
                if result_image:
                    if result_image.size != orig_size:
                        result_image = result_image.resize(orig_size, Image.LANCZOS)
                    return result_image, description or "Edit complete."
                last_error = "Model returned no image"
            except Exception as e:
                last_error = str(e)
                e_l = last_error.lower()
                if "invalid" in e_l and "key" in e_l:
                    _rotate_google_key(); break
                if "safety" in e_l or "block" in e_l:
                    return None, "❌ Safety filter blocked this edit. Try rephrasing."
                if "quota" in e_l or "429" in last_error or "rate" in e_l:
                    _rotate_google_key(); time.sleep(1); break
                continue
        else:
            continue
    log.info("All keys exhausted, waiting 30s for quota reset...")
    time.sleep(30)
    api_key = _next_google_key()
    for model_name in model_list:
        try:
            result_image, description = _call_gemini(api_key, model_name, enhanced, img_bytes)
            if result_image:
                if result_image.size != orig_size:
                    result_image = result_image.resize(orig_size, Image.LANCZOS)
                return result_image, description or "Edit complete."
        except Exception:
            continue
    log.info("Gemini exhausted, falling back to Hugging Face...")
    return run_hf_edit(img, prompt, tier)

# ═══════════════════════════════════════════════════════════════════════
#  HUGGING FACE FALLBACK ENGINE
# ═══════════════════════════════════════════════════════════════════════
HF_MODELS = {
    "fast":  "black-forest-labs/FLUX.1-schnell",
    "pro":   "black-forest-labs/FLUX.1-dev",
    "ultra": "stabilityai/stable-diffusion-xl-base-1.0",
}

def run_hf_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    import urllib.request, urllib.error
    if not HF_KEYS:
        return None, (
            "⏳ Gemini quota reached and no Hugging Face key set.\n\n"
            "Add HUGGINGFACE_API_KEY in Railway for a free fallback."
        )
    orig_size = img.size
    enhanced  = f"Photo editing result: {prompt.strip()}. High quality, photorealistic, sharp."
    MAX_SIDE  = {"fast": 768, "pro": 1024, "ultra": 1024}.get(tier, 768)
    send_img  = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    model_id  = HF_MODELS.get(tier, HF_MODELS["fast"])
    model_ids = [model_id]
    if tier == "ultra": model_ids += ["black-forest-labs/FLUX.1-dev", "black-forest-labs/FLUX.1-schnell"]
    elif tier == "pro": model_ids += ["black-forest-labs/FLUX.1-schnell"]
    num_hf_keys = len(HF_KEYS)
    for key_attempt in range(num_hf_keys):
        hf_key = _next_hf_key()
        for mid in model_ids:
            try:
                url     = f"https://api-inference.huggingface.co/models/{mid}"
                payload = json.dumps({
                    "inputs": enhanced,
                    "parameters": {
                        "num_inference_steps": {"fast": 4, "pro": 20, "ultra": 30}.get(tier, 4),
                        "guidance_scale":      {"fast": 0, "pro": 3.5, "ultra": 7.0}.get(tier, 0),
                        "width":  send_img.width,
                        "height": send_img.height,
                    }
                }).encode()
                req = urllib.request.Request(
                    url, data=payload,
                    headers={
                        "Authorization": f"Bearer {hf_key}",
                        "Content-Type":  "application/json",
                        "x-wait-for-model": "true",
                    }, method="POST"
                )
                with urllib.request.urlopen(req, timeout=120) as resp:
                    raw = resp.read()
                result = Image.open(io.BytesIO(raw)).convert("RGB")
                if result.size != orig_size:
                    result = result.resize(orig_size, Image.LANCZOS)
                log.info(f"✅ HF fallback succeeded with {mid}")
                return result, f"✨ Edit complete (via Hugging Face {mid.split('/')[-1]})."
            except urllib.error.HTTPError as e:
                last_error = str(e)
                body = ""
                try: body = e.read().decode()[:200]
                except Exception: pass
                e_l = (last_error + body).lower()
                if "loading" in e_l or "503" in last_error:
                    time.sleep(20); continue
                if "429" in last_error or "quota" in e_l or "rate" in e_l:
                    _rotate_hf_key(); break
                if "401" in last_error or "403" in last_error:
                    _rotate_hf_key(); break
                continue
            except Exception:
                continue
        else:
            continue
    log.info("HF exhausted, trying Pollinations.AI...")
    result, desc = run_pollinations_edit(img, prompt, tier)
    if result: return result, desc
    log.info("Pollinations exhausted, trying Stability AI...")
    result, desc = run_stability_edit(img, prompt, tier)
    if result: return result, desc
    return None, "⏳ All AI engines are busy right now. Please try again in 1–2 minutes."

# ═══════════════════════════════════════════════════════════════════════
#  POLLINATIONS.AI FALLBACK ENGINE
# ═══════════════════════════════════════════════════════════════════════
def run_pollinations_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    import urllib.request, urllib.parse
    orig_size = img.size
    MAX_SIDE  = {"fast": 768, "pro": 1024, "ultra": 1024}.get(tier, 768)
    send_img  = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    model_map = {"fast": ["flux", "turbo"], "pro": ["flux-pro", "flux"], "ultra": ["flux-pro", "flux"]}
    models    = model_map.get(tier, ["flux"])
    enhanced  = f"{prompt.strip()}, high quality, photorealistic, sharp detail"
    for model in models:
        try:
            buf = io.BytesIO()
            send_img.save(buf, "JPEG", quality=85)
            img_b64 = base64.b64encode(buf.getvalue()).decode()
            payload = json.dumps({
                "prompt": enhanced, "model": model,
                "width": send_img.width, "height": send_img.height,
                "nologo": True, "private": True,
                "image": f"data:image/jpeg;base64,{img_b64}",
            }).encode()
            req = urllib.request.Request(
                "https://image.pollinations.ai/prompt/" + urllib.parse.quote(enhanced),
                data=payload,
                headers={"Content-Type": "application/json", "Accept": "image/jpeg"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw = resp.read()
            result = Image.open(io.BytesIO(raw)).convert("RGB")
            if result.size != orig_size: result = result.resize(orig_size, Image.LANCZOS)
            log.info(f"✅ Pollinations succeeded ({model})")
            return result, f"✨ Edit complete (via Pollinations {model})."
        except Exception as e:
            log.info(f"Pollinations {model} failed: {e}, trying GET...")
            try:
                url = (
                    "https://image.pollinations.ai/prompt/"
                    + urllib.parse.quote(enhanced)
                    + f"?model={model}&width={send_img.width}&height={send_img.height}"
                    + "&nologo=true&private=true"
                )
                req2 = urllib.request.Request(url, headers={"Accept": "image/jpeg"})
                with urllib.request.urlopen(req2, timeout=90) as resp2:
                    raw2 = resp2.read()
                result2 = Image.open(io.BytesIO(raw2)).convert("RGB")
                if result2.size != orig_size: result2 = result2.resize(orig_size, Image.LANCZOS)
                log.info(f"✅ Pollinations GET succeeded ({model})")
                return result2, f"✨ Edit complete (via Pollinations {model})."
            except Exception as e2:
                log.info(f"Pollinations GET failed: {e2}"); continue
    return None, ""

# ═══════════════════════════════════════════════════════════════════════
#  STABILITY AI FALLBACK ENGINE
# ═══════════════════════════════════════════════════════════════════════
def run_stability_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    import urllib.request, urllib.error
    if not STABILITY_KEY: return None, ""
    orig_size = img.size
    MAX_SIDE  = {"fast": 768, "pro": 1024, "ultra": 1024}.get(tier, 768)
    send_img  = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    w = (send_img.width  // 64) * 64
    h = (send_img.height // 64) * 64
    if w != send_img.width or h != send_img.height:
        send_img = send_img.resize((w, h), Image.LANCZOS)
    buf = io.BytesIO(); send_img.save(buf, "PNG"); img_bytes = buf.getvalue()
    enhanced  = f"{prompt.strip()}, photorealistic, high quality, sharp"
    endpoints = [
        ("https://api.stability.ai/v2beta/stable-image/generate/sd3", "sd3"),
        ("https://api.stability.ai/v1/generation/stable-diffusion-xl-1024-v1-0/image-to-image", "sdxl"),
    ]
    for url, model in endpoints:
        try:
            boundary = b"----ProEditorBotBoundary"
            def part(name, value, ct=None):
                h2 = b"--" + boundary + b"\r\n"
                h2 += b'Content-Disposition: form-data; name="' + name.encode() + b'"'
                if ct: h2 += b"; filename=\"image.png\"\r\nContent-Type: " + ct.encode()
                h2 += b"\r\n\r\n"
                return h2 + (value if isinstance(value, bytes) else value.encode()) + b"\r\n"
            if model == "sd3":
                body = (part("prompt", enhanced) + part("image", img_bytes, "image/png") +
                        part("mode", "image-to-image") + part("strength", "0.65") +
                        part("output_format", "png") + b"--" + boundary + b"--\r\n")
                headers = {"Authorization": f"Bearer {STABILITY_KEY}", "Accept": "image/*",
                           "Content-Type": f"multipart/form-data; boundary={boundary.decode()}"}
            else:
                strength = {"fast": "0.5", "pro": "0.65", "ultra": "0.75"}.get(tier, "0.65")
                body = (part("text_prompts[0][text]", enhanced) +
                        part("text_prompts[0][weight]", "1") +
                        part("init_image", img_bytes, "image/png") +
                        part("image_strength", strength) + part("samples", "1") +
                        part("steps", {"fast":"20","pro":"30","ultra":"40"}.get(tier,"20")) +
                        b"--" + boundary + b"--\r\n")
                headers = {"Authorization": f"Bearer {STABILITY_KEY}", "Accept": "application/json",
                           "Content-Type": f"multipart/form-data; boundary={boundary.decode()}"}
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read()
            if model == "sd3":
                result = Image.open(io.BytesIO(raw)).convert("RGB")
            else:
                j = json.loads(raw)
                result = Image.open(io.BytesIO(base64.b64decode(j["artifacts"][0]["base64"]))).convert("RGB")
            if result.size != orig_size: result = result.resize(orig_size, Image.LANCZOS)
            log.info(f"✅ Stability AI succeeded ({model})")
            return result, f"✨ Edit complete (via Stability AI {model.upper()})."
        except Exception as e:
            log.info(f"Stability {model} error: {e}"); continue
    return None, ""

# ═══════════════════════════════════════════════════════════════════════
#  VIDEO EDITING ENGINE
# ═══════════════════════════════════════════════════════════════════════
def run_gemini_video_edit(video_path: str, prompt: str, tier: str, out: str,
                          progress_cb=None) -> tuple:
    try:
        from moviepy.editor import VideoFileClip, ImageSequenceClip
        log.info("VIDEO EDIT: Extracting frames…")
        clip   = VideoFileClip(video_path)
        fps    = min(clip.fps, 30.0)
        total  = int(clip.duration * fps)
        W, H   = int(clip.size[0]), int(clip.size[1])
        frames = []
        for t in np.linspace(0, clip.duration - 1/fps, total):
            try: frames.append(clip.get_frame(t))
            except Exception:
                if frames: frames.append(frames[-1])
        clip.close()
        total = len(frames)
        if total == 0: return False, "❌ Could not read any frames from video."
        first_pil = Image.fromarray(frames[0]).convert("RGB")
        master_prompt = (
            f"VIDEO FRAME EDIT REQUEST: {prompt}\n\n"
            "FRAME CONSISTENCY RULES:\n"
            "1. Apply IDENTICAL edits across all frames.\n"
            "2. Subject's face, skin tone, body shape preserved EXACTLY.\n"
            "3. Added background/outfit must look IDENTICAL to frame 1.\n"
            "4. Same lighting direction, colour temperature, shadow positions.\n"
            "5. Same camera angle, depth of field, lens characteristics.\n"
            "6. No flickering, shifting, or changing between frames.\n"
            "7. Photorealistic. Cinema quality. Seamless edges."
        )
        log.info("VIDEO EDIT: Editing anchor frame…")
        anchor_result, anchor_desc = run_gemini_edit(first_pil, master_prompt, tier)
        if anchor_result is None: return False, f"❌ Anchor frame edit failed: {anchor_desc}"
        anchor_pil = anchor_result.resize((W, H), Image.LANCZOS)
        anchor_arr = np.array(anchor_pil)
        seconds_between = {"fast": 1.5, "pro": 1.0, "ultra": 0.5}.get(tier, 1.0)
        step = max(1, int(fps * seconds_between))
        edited_map = {0: anchor_arr}
        anchor_buf = io.BytesIO(); anchor_pil.save(anchor_buf, "PNG")
        consistency_prompt = (
            f"VIDEO FRAME: {prompt}\n\n"
            "MATCH THE ANCHOR FRAME EXACTLY:\n"
            "1. Background IDENTICAL to first edited frame.\n"
            "2. Clothing/outfit IDENTICAL — same colour, texture.\n"
            "3. Lighting matches anchor — same direction, intensity.\n"
            "4. Colour grading matches — same contrast, saturation.\n"
            "5. ONLY subject's natural body movement changes.\n"
            "6. Subject face IDENTICAL to original video.\n"
            "7. Photorealistic, cinema quality. Zero flicker."
        )
        keyframe_indices = list(range(step, total, step))
        log.info(f"VIDEO EDIT: Editing {len(keyframe_indices)} keyframes…")
        for idx, fi in enumerate(keyframe_indices):
            frame_pil = Image.fromarray(frames[fi]).convert("RGB")
            result, _ = run_gemini_edit(frame_pil, consistency_prompt, tier)
            if result:
                edited_map[fi] = np.array(result.resize((W, H), Image.LANCZOS))
            else:
                nearest = min(edited_map.keys(), key=lambda k: abs(k - fi))
                edited_map[fi] = edited_map[nearest]
            if progress_cb: progress_cb(fi, total)
            time.sleep(0.3)
        sorted_keys    = sorted(edited_map.keys())
        output_frames  = []
        for i in range(total):
            before_keys = [k for k in sorted_keys if k <= i]
            after_keys  = [k for k in sorted_keys if k >= i]
            if not before_keys:
                output_frames.append(edited_map[after_keys[0]])
            elif not after_keys:
                output_frames.append(edited_map[before_keys[-1]])
            else:
                kb = before_keys[-1]; ka = after_keys[0]
                if kb == ka:
                    output_frames.append(edited_map[kb])
                else:
                    alpha   = (i - kb) / (ka - kb)
                    fb      = edited_map[kb].astype(np.float32)
                    fa      = edited_map[ka].astype(np.float32)
                    blended = (fb * (1 - alpha) + fa * alpha).astype(np.uint8)
                    output_frames.append(blended)
        log.info(f"VIDEO EDIT: Reassembling {len(output_frames)} frames…")
        orig_clip   = VideoFileClip(video_path)
        output_clip = ImageSequenceClip(output_frames, fps=fps)
        if orig_clip.audio: output_clip = output_clip.set_audio(orig_clip.audio)
        output_clip.write_videofile(
            out, codec="libx264", audio_codec="aac", fps=fps, logger=None,
            ffmpeg_params=["-crf", "17", "-preset", "fast", "-pix_fmt", "yuv420p"])
        orig_clip.close(); output_clip.close()
        log.info(f"VIDEO EDIT: Complete. {len(edited_map)} frames edited.")
        return True, f"Edited {len(edited_map)} keyframes across {total} total frames."
    except ImportError:
        return False, "❌ moviepy is not installed. Add moviepy>=1.0.3 to requirements.txt."
    except Exception as e:
        log.error(f"Video edit error: {e}\n{traceback.format_exc()}")
        return False, f"❌ Video processing failed: {e}"

# ═══════════════════════════════════════════════════════════════════════
#  VOICE CLONING ENGINE
# ═══════════════════════════════════════════════════════════════════════
def extract_audio_from_video(video_path: str, audio_out: str) -> bool:
    try:
        from moviepy.editor import VideoFileClip
        clip = VideoFileClip(video_path)
        if clip.audio is None: clip.close(); return False
        clip.audio.write_audiofile(audio_out, fps=22050, nbytes=2,
                                   codec="pcm_s16le", logger=None)
        clip.close(); return True
    except Exception as e:
        log.error(f"Audio extract failed: {e}"); return False

def transcribe_audio(audio_path: str) -> str:
    try:
        import whisper
        model  = whisper.load_model("base")
        result = model.transcribe(audio_path)
        return result.get("text", "").strip()
    except ImportError:
        return "[Whisper not installed — original speech unknown]"
    except Exception as e:
        log.error(f"Transcribe failed: {e}"); return "[Transcription failed]"

def clone_and_synthesise_chatterbox(audio_ref: str, new_text: str, out_wav: str) -> bool:
    try:
        import torch
        from chatterbox.tts import ChatterboxTTS
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model  = ChatterboxTTS.from_pretrained(device=device)
        wav    = model.generate(new_text, audio_prompt_path=audio_ref)
        import torchaudio
        torchaudio.save(out_wav, wav, model.sr)
        log.info("Voice cloning: Chatterbox succeeded"); return True
    except ImportError:
        log.info("Chatterbox not installed"); return False
    except Exception as e:
        log.error(f"Chatterbox failed: {e}"); return False

def clone_and_synthesise_elevenlabs(audio_ref: str, new_text: str, out_wav: str) -> bool:
    if not ELEVENLABS_KEY: return False
    try:
        from elevenlabs.client import ElevenLabs as EL
        import uuid
        client     = EL(api_key=ELEVENLABS_KEY)
        voice_name = f"clone_{uuid.uuid4().hex[:8]}"
        with open(audio_ref, "rb") as f:
            voice = client.voices.ivc.create(name=voice_name, files=[f])
        audio_gen = client.text_to_speech.convert(
            voice_id=voice.voice_id, text=new_text,
            model_id="eleven_multilingual_v2", output_format="mp3_44100_128")
        mp3_tmp = out_wav.replace(".wav", "_tmp.mp3")
        with open(mp3_tmp, "wb") as f:
            for chunk in audio_gen:
                if isinstance(chunk, bytes): f.write(chunk)
        from pydub import AudioSegment
        AudioSegment.from_mp3(mp3_tmp).export(out_wav, format="wav")
        try: client.voices.delete(voice.voice_id)
        except: pass
        log.info("Voice cloning: ElevenLabs succeeded"); return True
    except ImportError:
        log.info("elevenlabs/pydub not installed"); return False
    except Exception as e:
        log.error(f"ElevenLabs failed: {e}"); return False

def clone_and_synthesise_xtts(audio_ref: str, new_text: str, out_wav: str) -> bool:
    try:
        from TTS.api import TTS
        tts = TTS("tts_models/multilingual/multi-dataset/xtts_v2", gpu=False)
        tts.tts_to_file(text=new_text, speaker_wav=audio_ref,
                        language="en", file_path=out_wav)
        log.info("Voice cloning: XTTS v2 succeeded"); return True
    except ImportError:
        log.info("TTS not installed"); return False
    except Exception as e:
        log.error(f"XTTS failed: {e}"); return False

def synthesise_gtts_fallback(new_text: str, out_wav: str) -> bool:
    try:
        from gtts import gTTS
        mp3_tmp = out_wav.replace(".wav", "_gtts.mp3")
        gTTS(text=new_text, lang="en").save(mp3_tmp)
        from pydub import AudioSegment
        AudioSegment.from_mp3(mp3_tmp).export(out_wav, format="wav")
        log.info("Voice synthesis: gTTS fallback succeeded"); return True
    except Exception as e:
        log.error(f"gTTS fallback failed: {e}"); return False

def synthesise_voice(audio_ref: str, new_text: str, out_wav: str) -> tuple:
    if clone_and_synthesise_chatterbox(audio_ref, new_text, out_wav):
        return True, "Chatterbox (free voice clone)"
    if clone_and_synthesise_elevenlabs(audio_ref, new_text, out_wav):
        return True, "ElevenLabs (premium voice clone)"
    if clone_and_synthesise_xtts(audio_ref, new_text, out_wav):
        return True, "XTTS v2 (free voice clone)"
    if synthesise_gtts_fallback(new_text, out_wav):
        return True, "gTTS (no voice clone — generic voice)"
    return False, "All voice engines failed"

def replace_video_audio(video_path: str, new_audio_wav: str, out_path: str,
                        original_duration: float) -> bool:
    try:
        from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_audioclips
        from moviepy.audio.AudioClip import AudioClip
        video     = VideoFileClip(video_path)
        new_audio = AudioFileClip(new_audio_wav)
        vid_dur   = video.duration; audio_dur = new_audio.duration
        if audio_dur < vid_dur:
            silence   = AudioClip(make_frame=lambda t: np.zeros((2,)),
                                  duration=vid_dur - audio_dur, fps=22050)
            new_audio = concatenate_audioclips([new_audio, silence])
        elif audio_dur > vid_dur:
            new_audio = new_audio.subclip(0, vid_dur)
        final = video.set_audio(new_audio)
        final.write_videofile(out_path, codec="libx264", audio_codec="aac",
            fps=video.fps, logger=None,
            ffmpeg_params=["-crf", "17", "-preset", "fast", "-pix_fmt", "yuv420p"])
        video.close(); new_audio.close(); final.close(); return True
    except Exception as e:
        log.error(f"Audio replacement failed: {e}"); return False

def run_voice_edit(video_path: str, new_text: str, tmp_dir: str) -> tuple:
    audio_ref  = os.path.join(tmp_dir, "voice_ref.wav")
    new_audio  = os.path.join(tmp_dir, "new_speech.wav")
    output_vid = os.path.join(tmp_dir, "voice_edited.mp4")
    log.info("VOICE EDIT: Extracting audio...")
    has_audio = extract_audio_from_video(video_path, audio_ref)
    if not has_audio:
        return False, "❌ This video has no audio track to clone.", "", ""
    log.info("VOICE EDIT: Transcribing original speech...")
    original_text = transcribe_audio(audio_ref)
    log.info(f"VOICE EDIT: Synthesising: {new_text[:60]}")
    ok, engine = synthesise_voice(audio_ref, new_text, new_audio)
    if not ok:
        return False, (
            "❌ Voice synthesis failed.\n\n"
            "Install voice engines:\n"
            "  pip install chatterbox-tts\n"
            "  pip install TTS\n"
            "  pip install gTTS pydub\n"
            "Or add ELEVENLABS_API_KEY for best quality."
        ), "", original_text
    log.info("VOICE EDIT: Replacing audio track...")
    from moviepy.editor import VideoFileClip
    clip = VideoFileClip(video_path); dur = clip.duration; clip.close()
    success = replace_video_audio(video_path, new_audio, output_vid, dur)
    if not success:
        return False, "❌ Failed to merge new audio into video.", engine, original_text
    log.info(f"VOICE EDIT: Complete. Engine: {engine}")
    return True, output_vid, engine, original_text

# ═══════════════════════════════════════════════════════════════════════
#  SCENE TIMELINE ENGINE
# ═══════════════════════════════════════════════════════════════════════
def parse_time(t: str) -> float:
    t = t.strip()
    if ":" in t:
        parts = t.split(":")
        if len(parts) == 2: return float(parts[0])*60 + float(parts[1])
        if len(parts) == 3: return float(parts[0])*3600 + float(parts[1])*60 + float(parts[2])
    m = re.match(r"(\d+)m(\d+)s", t)
    if m: return float(m.group(1))*60 + float(m.group(2))
    return float(t)

def parse_scene_prompt(text: str, video_duration: float) -> list:
    scenes  = []
    pattern = re.findall(
        r"([\d:m\.]+)\s*(?:-|to)\s*([\d:m\.s]+|end|finish|last)\s*[:\|]?\s*(.+?)(?=(?:[\d:m\.]+\s*(?:-|to)|$))",
        text, re.IGNORECASE | re.DOTALL
    )
    if pattern:
        for start_str, end_str, desc in pattern:
            try:
                end_str_clean = end_str.rstrip(":|-").strip()
                start = parse_time(start_str)
                end   = video_duration if end_str_clean.lower() in ("end","finish","last") \
                        else parse_time(end_str_clean)
                desc  = desc.strip().strip("\n").strip()
                if desc and end > start:
                    scenes.append({"start": start, "end": min(end, video_duration), "prompt": desc})
            except Exception: continue
    if not scenes and "|" in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) >= 2:
            seg = video_duration / len(parts)
            for i, p in enumerate(parts):
                scenes.append({"start": i*seg, "end": (i+1)*seg, "prompt": p})
    if not scenes:
        m1 = re.search(r"first\s+(\d+)\s*(?:seconds?|secs?|s)\s*[,:]?\s*(.+?)(?:,|;|\.|rest|remaining|then|after)", text, re.I)
        m2 = re.search(r"(?:rest|remaining|then|after)[^,;.]*?[,:]?\s*(.+)", text, re.I)
        if m1 and m2:
            boundary = float(m1.group(1))
            scenes.append({"start": 0, "end": boundary, "prompt": m1.group(2).strip()})
            scenes.append({"start": boundary, "end": video_duration, "prompt": m2.group(1).strip()})
    scenes.sort(key=lambda x: x["start"])
    if scenes and scenes[0]["start"] > 0.5:
        scenes.insert(0, {"start": 0, "end": scenes[0]["start"], "prompt": "keep original"})
    return scenes

def crossfade_frames(frames_a: list, frames_b: list, blend_count: int = 8) -> list:
    blend_count = min(blend_count, len(frames_a), len(frames_b))
    result = []
    for i in range(blend_count):
        alpha   = i / blend_count
        fa      = frames_a[-(blend_count - i)].astype(np.float32)
        fb      = frames_b[i].astype(np.float32)
        blended = (fa * (1.0 - alpha) + fb * alpha).astype(np.uint8)
        result.append(blended)
    return result

def run_scene_video_edit(video_path: str, scenes: list, tier: str,
                         out: str, progress_cb=None) -> tuple:
    try:
        from moviepy.editor import VideoFileClip, ImageSequenceClip
        if not scenes: return False, "❌ No scenes defined."
        clip     = VideoFileClip(video_path)
        fps      = min(clip.fps, 30.0)
        duration = clip.duration
        W, H     = int(clip.size[0]), int(clip.size[1])
        log.info(f"SCENE EDIT: {duration:.1f}s, {len(scenes)} scenes, {fps:.1f}fps")
        all_edited_frames = []
        prev_edited_end   = []
        for scene_idx, scene in enumerate(scenes):
            s_start  = max(0, scene["start"])
            s_end    = min(duration, scene["end"])
            s_prompt = scene["prompt"].strip()
            skip     = s_prompt.lower() in ("keep original","original","unchanged","keep")
            log.info(f"SCENE {scene_idx+1}/{len(scenes)}: {s_start:.1f}s–{s_end:.1f}s | {s_prompt[:60]}")
            n_frames   = max(1, int((s_end - s_start) * fps))
            timestamps = np.linspace(s_start, s_end - 1/fps, n_frames)
            seg_frames = []
            for t in timestamps:
                try: seg_frames.append(clip.get_frame(float(t)))
                except Exception:
                    if seg_frames: seg_frames.append(seg_frames[-1])
            if not seg_frames: continue
            if skip:
                edited_segment = seg_frames
            else:
                edited_segment = []
                seg_master_prompt = (
                    f"{s_prompt}. "
                    "CONSISTENCY: Apply this SAME edit to every frame. "
                    "Person's face, body, identity remain identical to original. "
                    "Background and environment match throughout. "
                    "Photorealistic, seamless, cinematic quality."
                )
                anchor_pil    = Image.fromarray(seg_frames[0]).convert("RGB")
                anchor_result, _ = run_gemini_edit(anchor_pil, seg_master_prompt, tier)
                if anchor_result is None:
                    log.warning(f"Scene {scene_idx+1} anchor failed, using originals")
                    edited_segment = seg_frames
                else:
                    anchor_arr = np.array(anchor_result.resize((W, H), Image.LANCZOS))
                    edited_map = {0: anchor_arr}
                    secs_between = {"fast": 1.5, "pro": 1.0, "ultra": 0.5}.get(tier, 1.0)
                    step         = max(1, int(fps * secs_between))
                    consistency_prompt = (
                        f"{s_prompt}. "
                        "Match EXACTLY: same scene, same background, same outfit as anchor frame. "
                        "Only natural subject movement changes. Photorealistic, seamless."
                    )
                    for fi in range(step, len(seg_frames), step):
                        frame_pil = Image.fromarray(seg_frames[fi]).convert("RGB")
                        result, _ = run_gemini_edit(frame_pil, consistency_prompt, tier)
                        if result:
                            edited_map[fi] = np.array(result.resize((W, H), Image.LANCZOS))
                        else:
                            nearest = min(edited_map.keys(), key=lambda k: abs(k - fi))
                            edited_map[fi] = edited_map[nearest]
                        time.sleep(0.3)
                        if progress_cb:
                            global_fi = int(s_start * fps) + fi
                            progress_cb(global_fi, int(duration * fps))
                    sorted_keys = sorted(edited_map.keys())
                    for i in range(len(seg_frames)):
                        before = [k for k in sorted_keys if k <= i]
                        after  = [k for k in sorted_keys if k >= i]
                        if not before:
                            edited_segment.append(edited_map[after[0]])
                        elif not after:
                            edited_segment.append(edited_map[before[-1]])
                        else:
                            kb = before[-1]; ka = after[0]
                            if kb == ka:
                                edited_segment.append(edited_map[kb])
                            else:
                                alpha   = (i - kb) / (ka - kb)
                                fb      = edited_map[kb].astype(np.float32)
                                fa      = edited_map[ka].astype(np.float32)
                                blended = (fb*(1-alpha) + fa*alpha).astype(np.uint8)
                                edited_segment.append(blended)
                log.info(f"Scene {scene_idx+1} done: {len(edited_segment)} frames")
            if prev_edited_end and edited_segment:
                transition = crossfade_frames(prev_edited_end, edited_segment, blend_count=8)
                if len(all_edited_frames) >= 4:
                    all_edited_frames = all_edited_frames[:-4]
                all_edited_frames.extend(transition[:4])
                remaining_segment = transition[4:] + edited_segment[4:]
                all_edited_frames.extend(remaining_segment)
            else:
                all_edited_frames.extend(edited_segment)
            prev_edited_end = edited_segment[-8:] if len(edited_segment) >= 8 else edited_segment
        clip.close()
        if not all_edited_frames: return False, "❌ No frames were produced."
        log.info(f"SCENE EDIT: Assembling {len(all_edited_frames)} frames…")
        orig_clip   = VideoFileClip(video_path)
        output_clip = ImageSequenceClip(all_edited_frames, fps=fps)
        if orig_clip.audio: output_clip = output_clip.set_audio(orig_clip.audio)
        output_clip.write_videofile(
            out, codec="libx264", audio_codec="aac", fps=fps, logger=None,
            ffmpeg_params=["-crf", "17", "-preset", "fast", "-pix_fmt", "yuv420p"])
        orig_clip.close(); output_clip.close()
        return True, f"✅ {len(scenes)} scenes edited with cinematic transitions."
    except ImportError:
        return False, "❌ moviepy not installed."
    except Exception as e:
        log.error(f"Scene edit error: {e}\n{traceback.format_exc()}")
        return False, f"❌ Scene edit failed: {e}"

# ═══════════════════════════════════════════════════════════════════════
#  GRADE ENGINE
# ═══════════════════════════════════════════════════════════════════════
GRADE_SYS = """You are a world-class professional colorist and photo editor. Return ONLY valid JSON — no markdown, no text outside the JSON object.

AVAILABLE PARAMETERS (use only what fits the request):
TONE: exposure(-2to2), brightness(0.1-3.0), contrast(0.1-3.0), shadows(-100to100), highlights(-100to100), blacks(-100to100), whites(-100to100), midtones(-100to100)
COLOUR: saturation(0-3.5), vibrance(0-100), temperature(-100to100), tint(-100to100), hue_shift(-180to180)
COLOUR GRADING: color_grade({"r":float,"g":float,"b":float}), split_shadow_color("#hex"), split_highlight_color("#hex"), split_tone_strength(0-100), duotone_shadow("#hex"), duotone_highlight("#hex"), color_overlay("#hex"), overlay_opacity(0-100)
SHARPNESS: clarity(0-100), texture(0-100), sharpness(0.1-5.0), blur(0-20), denoise(bool)
FILM EFFECTS: sepia(0-100), fade(0-100), bleach_bypass(0-100), orton_glow(0-100), hdr(0-100), dreamy_glow(0-100), neon_glow(0-100), halation(0-100)
LENS: vignette(0-100), vignette_color("black"/"white"), chromatic_aberration(0-8), lens_distortion(-100to100), grain(0-100)
TRANSFORMS: rotate(-180to180), flip_horizontal(bool), flip_vertical(bool)
DESTRUCTIVE: grayscale(bool), invert(bool), equalize(bool), autocontrast(bool), posterize(2-8), solarize(0-255)
SELECTIVE: selective_hue_target("red"/"orange"/"yellow"/"green"/"cyan"/"blue"/"purple"/"magenta"), selective_hue_shift(-180to180), selective_sat_shift(-100to100)
REQUIRED: description(string — describe what you did and why)

RULES:
- Be BOLD and DRAMATIC — push parameters further than you think
- Match the cinematic style of the request precisely
- Only include parameters you are actually changing
- description must be specific: mention colour palette, mood, and technique
- Use split toning and colour grading for cinematic looks"""

def _parse_json(text: str) -> dict:
    text = re.sub(r"```json\s*", "", text.strip())
    text = re.sub(r"```\s*", "", text).strip()
    m    = re.search(r"\{[\s\S]+\}", text)
    if m:
        try: return json.loads(m.group(0))
        except: pass
    return {}

def apply_grade(img: Image.Image, p: dict) -> Image.Image:
    img = img.convert("RGB")
    arr = np.array(img, dtype=np.float64)
    ev  = float(p.get("exposure", 0))
    if ev: arr *= 2.0 ** ev
    for key, shift in [("blacks", 32), ("whites", 38)]:
        v = float(p.get(key, 0)) / 100.0
        if v: arr = arr * (1 + v * 0.5) + v * shift
    sh = float(p.get("shadows", 0)) / 100.0
    hi = float(p.get("highlights", 0)) / 100.0
    if sh or hi:
        n = arr / 255.0
        arr += np.clip(1.0 - n * 2, 0, 1) * sh * 120
        arr += np.clip(n * 2 - 1.0, 0, 1) * hi * 120
    mid = float(p.get("midtones", 0)) / 100.0
    if mid:
        arr = (np.clip(arr, 0, 255) / 255.0) ** (1.0 / max(0.01, 1.0 + mid)) * 255.0
    arr = np.clip(arr, 0, 255).astype(np.uint8)
    img = Image.fromarray(arr)
    if p.get("grayscale"): img = ImageOps.grayscale(img).convert("RGB")
    for Cls, key, df in [(ImageEnhance.Brightness, "brightness", 1.0),
                         (ImageEnhance.Contrast,   "contrast",   1.0),
                         (ImageEnhance.Color,       "saturation", 1.0),
                         (ImageEnhance.Sharpness,   "sharpness",  1.0)]:
        v = float(p.get(key, df))
        if v != df: img = Cls(img).enhance(v)
    vib = float(p.get("vibrance", 0)) / 100.0
    if vib:
        arr  = np.array(img, dtype=np.float32) / 255.0
        cmax = arr.max(axis=2); cmin = arr.min(axis=2)
        sat  = np.where(cmax > 0, (cmax - cmin) / cmax, 0)
        boost = 1.0 + vib * (1.0 - sat) * 1.6
        mean  = arr.mean(axis=2, keepdims=True)
        img   = Image.fromarray(np.clip((mean + (arr - mean) * boost[:,:,np.newaxis]) * 255, 0, 255).astype(np.uint8))
    temp = float(p.get("temperature", 0)); tint = float(p.get("tint", 0))
    if temp or tint:
        arr = np.array(img, dtype=np.float32)
        arr[:,:,0] += temp * 0.9; arr[:,:,2] -= temp * 0.9
        arr[:,:,1] += tint * 0.5; arr[:,:,2] += tint * 0.3
        img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    hue = float(p.get("hue_shift", 0))
    if hue:
        h = np.array(img.convert("HSV"), dtype=np.int32)
        h[:,:,0] = (h[:,:,0] + int(hue / 360.0 * 255)) % 256
        img = Image.fromarray(h.astype(np.uint8), "HSV").convert("RGB")
    grade = p.get("color_grade", {})
    if grade:
        arr = np.array(img, dtype=np.float32)
        for i, ch in enumerate("rgb"):
            arr[:,:,i] *= float(grade.get(ch, 1.0))
        img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    sepia = float(p.get("sepia", 0)) / 100.0
    if sepia:
        arr = np.array(img, dtype=np.float32)
        r = arr[:,:,0]*(1-sepia)+(arr[:,:,0]*.393+arr[:,:,1]*.769+arr[:,:,2]*.189)*sepia
        g = arr[:,:,1]*(1-sepia)+(arr[:,:,0]*.349+arr[:,:,1]*.686+arr[:,:,2]*.168)*sepia
        b = arr[:,:,2]*(1-sepia)+(arr[:,:,0]*.272+arr[:,:,1]*.534+arr[:,:,2]*.131)*sepia
        img = Image.fromarray(np.clip(np.stack([r,g,b],-1), 0, 255).astype(np.uint8))
    fade = float(p.get("fade", 0)) / 100.0
    if fade:
        arr = np.array(img, dtype=np.float32)
        img = Image.fromarray(np.clip(arr*(1-fade*.4)+58*fade, 0, 255).astype(np.uint8))
    bleach = float(p.get("bleach_bypass", 0)) / 100.0
    if bleach:
        gray = ImageOps.grayscale(img).convert("RGB")
        ac   = np.array(img, dtype=np.float32); ag = np.array(gray, dtype=np.float32)
        img  = Image.fromarray(np.clip((ac*(1-bleach*.6)+ag*bleach*.6-128)*(1+bleach*.5)+128, 0, 255).astype(np.uint8))
    for key, rad in [("orton_glow", 8), ("hdr", 15), ("dreamy_glow", 6)]:
        v = float(p.get(key, 0)) / 100.0
        if v:
            bl  = img.filter(ImageFilter.GaussianBlur(rad))
            ao  = np.array(img, dtype=np.float32); ab = np.array(bl, dtype=np.float32)
            if key == "orton_glow": out2 = 255-(255-ao)*(255-ab)/255.0
            elif key == "hdr":      out2 = ao+(ao-ab)*v*1.8; v=1.0
            else:                   out2 = ao*.7+ab*.3
            img = Image.fromarray(np.clip(ao*(1-v)+out2*v, 0, 255).astype(np.uint8))
    neon = float(p.get("neon_glow", 0)) / 100.0
    if neon:
        ed  = img.filter(ImageFilter.FIND_EDGES).filter(ImageFilter.GaussianBlur(3))
        img = Image.fromarray(np.clip(np.array(img,dtype=np.float32)+np.array(ed,dtype=np.float32)*neon*2, 0, 255).astype(np.uint8))
    ds = p.get("duotone_shadow",""); dh = p.get("duotone_highlight","")
    if ds and dh:
        try:
            sc = ImageColor.getrgb(ds); hc = ImageColor.getrgb(dh)
            gr = np.array(ImageOps.grayscale(img), dtype=np.float32) / 255.0
            img = Image.fromarray(np.clip(np.stack([sc[i]+(hc[i]-sc[i])*gr for i in range(3)],-1),0,255).astype(np.uint8))
        except: pass
    sp = p.get("split_shadow_color",""); sp2 = p.get("split_highlight_color","")
    ss = float(p.get("split_tone_strength", 0)) / 100.0
    if ss and (sp or sp2):
        arr = np.array(img, dtype=np.float32); lum = arr.mean(axis=2) / 255.0
        for col, mf in [(sp, lambda l: np.clip(1.0-l*2,0,1)),
                        (sp2, lambda l: np.clip(l*2-1,0,1))]:
            if col:
                try:
                    c = np.array(ImageColor.getrgb(col), dtype=np.float32)
                    arr += c * mf(lum)[:,:,np.newaxis] * ss * 80
                except: pass
        img = Image.fromarray(np.clip(arr,0,255).astype(np.uint8))
    vc = p.get("color_overlay",""); vo = float(p.get("overlay_opacity",0))/100.0
    if vc and vo:
        try: img = Image.blend(img, Image.new("RGB", img.size, ImageColor.getrgb(vc)), vo)
        except: pass
    sel_target = p.get("selective_hue_target","")
    sel_hshift = float(p.get("selective_hue_shift", 0))
    sel_sshift = float(p.get("selective_sat_shift", 0))
    if sel_target and (sel_hshift or sel_sshift):
        hue_map = {"red":0,"orange":15,"yellow":30,"green":85,
                   "cyan":128,"blue":170,"purple":213,"magenta":234}
        target_h = hue_map.get(sel_target.lower(), 0)
        hsv      = np.array(img.convert("HSV"), dtype=np.float32)
        dist     = np.abs(hsv[:,:,0] - target_h)
        dist     = np.minimum(dist, 255 - dist)
        weight   = np.clip(1.0 - dist / 30.0, 0, 1)
        if sel_hshift: hsv[:,:,0] = (hsv[:,:,0] + sel_hshift / 360.0 * 255 * weight) % 256
        if sel_sshift: hsv[:,:,1] = np.clip(hsv[:,:,1] + sel_sshift * weight, 0, 255)
        img = Image.fromarray(hsv.astype(np.uint8), "HSV").convert("RGB")
    clarity = float(p.get("clarity", 0)) / 100.0
    if clarity: img = img.filter(ImageFilter.UnsharpMask(10, int(clarity*140), 2))
    texture = float(p.get("texture", 0)) / 100.0
    if texture: img = img.filter(ImageFilter.UnsharpMask(2, int(texture*100), 1))
    if p.get("edge_enhance"): img = img.filter(ImageFilter.EDGE_ENHANCE_MORE)
    if p.get("denoise"):      img = img.filter(ImageFilter.MedianFilter(3))
    blur = float(p.get("blur", 0))
    if blur > 0: img = img.filter(ImageFilter.GaussianBlur(blur))
    vig = float(p.get("vignette", 0)) / 100.0
    if vig > 0:
        w, h   = img.size
        mask   = Image.new("L", (w, h), 0)
        draw   = ImageDraw.Draw(mask)
        cx, cy = w//2, h//2; st = min(cx, cy)
        vc2    = (255,255,255) if p.get("vignette_color") == "white" else (0,0,0)
        for i in range(st, 0, -2):
            draw.ellipse([cx-i, cy-int(i*h/w), cx+i, cy+int(i*h/w)],
                         fill=int(255*vig*((1-i/st)**2.4)))
        mask = mask.filter(ImageFilter.GaussianBlur(min(w,h)//7))
        img  = Image.composite(Image.new("RGB",(w,h),vc2), img, mask)
    grain = float(p.get("grain", 0))
    if grain > 0:
        arr   = np.array(img, dtype=np.float32)
        noise = np.random.normal(0, grain*0.85, arr.shape)
        img   = Image.fromarray(np.clip(arr+noise, 0, 255).astype(np.uint8))
    ca = int(p.get("chromatic_aberration", 0))
    if ca > 0:
        r, g, b = img.split()
        img = Image.merge("RGB",(ImageChops.offset(r,ca,0), g, ImageChops.offset(b,-ca,0)))
    lens_dist = float(p.get("lens_distortion", 0)) / 100.0
    if lens_dist:
        try:
            w, h   = img.size
            arr    = np.array(img, dtype=np.float32)
            cx, cy = w / 2.0, h / 2.0
            Y, X   = np.mgrid[0:h, 0:w]
            nx     = (X - cx) / cx; ny = (Y - cy) / cy
            r2     = nx**2 + ny**2
            factor = 1.0 + lens_dist * r2
            src_x  = np.clip(nx * factor * cx + cx, 0, w - 1).astype(np.int32)
            src_y  = np.clip(ny * factor * cy + cy, 0, h - 1).astype(np.int32)
            img    = Image.fromarray(arr[src_y, src_x].astype(np.uint8))
        except Exception: pass
    halation = float(p.get("halation", 0)) / 100.0
    if halation > 0:
        arr    = np.array(img, dtype=np.float32)
        bright = np.clip((arr.max(axis=2)-180)/75.0, 0, 1)
        halo   = Image.fromarray(np.clip(bright*255,0,255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(12))
        ha     = np.array(halo, dtype=np.float32) / 255.0
        arr[:,:,0] = np.clip(arr[:,:,0]+ha*halation*80, 0, 255)
        arr[:,:,1] = np.clip(arr[:,:,1]+ha*halation*20, 0, 255)
        img = Image.fromarray(arr.astype(np.uint8))
    if p.get("invert"):       img = ImageOps.invert(img)
    if p.get("equalize"):     img = ImageOps.equalize(img)
    if p.get("autocontrast"): img = ImageOps.autocontrast(img)
    posterize = int(p.get("posterize", 0))
    if posterize >= 2: img = ImageOps.posterize(img, posterize)
    solarize = int(p.get("solarize", 256))
    if solarize < 256: img = ImageOps.solarize(img, solarize)
    rotate = float(p.get("rotate", 0))
    if rotate: img = img.rotate(rotate, expand=True)
    if p.get("flip_horizontal"): img = img.transpose(Image.FLIP_LEFT_RIGHT)
    if p.get("flip_vertical"):   img = img.transpose(Image.FLIP_TOP_BOTTOM)
    return img

def run_grade_ai(img: Image.Image, prompt: str, model_key: str) -> dict:
    buf  = io.BytesIO(); img.save(buf, "JPEG", quality=88)
    b64  = base64.b64encode(buf.getvalue()).decode(); mime = "image/jpeg"
    _, provider, model_id = GRADE_MODELS.get(model_key, GRADE_MODELS[DEFAULT_GRADE_MODEL])
    try:
        if provider == "anthropic":
            if not ANTHROPIC_KEY: return {"description": "❌ No Anthropic key", "_err": True}
            import anthropic as ant
            r = ant.Anthropic(api_key=ANTHROPIC_KEY).messages.create(
                model=model_id, max_tokens=1000, system=GRADE_SYS,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
                    {"type": "text",  "text": f'Edit: "{prompt}"'}
                ]}])
            return _parse_json(r.content[0].text)
        elif provider == "google":
            if not GOOGLE_KEY: return {"description": "❌ No Google key", "_err": True}
            import google.generativeai as genai
            genai.configure(api_key=GOOGLE_KEY)
            m2 = genai.GenerativeModel(model_id, system_instruction=GRADE_SYS)
            r  = m2.generate_content([{"mime_type": mime, "data": base64.b64decode(b64)},
                                       f'Edit: "{prompt}"'])
            return _parse_json(r.text)
        elif provider == "groq":
            if not GROQ_KEY: return {"description": "❌ No Groq key", "_err": True}
            from groq import Groq
            r = Groq(api_key=GROQ_KEY).chat.completions.create(
                model=model_id, max_tokens=1000,
                messages=[{"role": "system", "content": GRADE_SYS},
                          {"role": "user",   "content": [
                              {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                              {"type": "text",      "text": f'Edit: "{prompt}"'}
                          ]}])
            return _parse_json(r.choices[0].message.content)
    except Exception as e:
        return {"description": f"❌ {e}", "_err": True}
    return {}

def grade_summary(p: dict) -> str:
    skip    = {"description","color_grade","split_shadow_color","split_highlight_color",
               "duotone_shadow","duotone_highlight","color_overlay"}
    neutral = {"brightness":1.0,"contrast":1.0,"saturation":1.0,"sharpness":1.0,"solarize":256}
    parts   = []
    for k, v in p.items():
        if k in skip or not v: continue
        if isinstance(v, bool):
            if v: parts.append(k)
        elif isinstance(v, (int, float)):
            if v != neutral.get(k, 0):
                parts.append(f"{k}:{v:.1f}" if isinstance(v, float) else f"{k}:{v}")
    return "  ".join(parts[:8]) or "enhanced"

# ═══════════════════════════════════════════════════════════════════════
#  VCALL FACE SWAP ENGINE
# ═══════════════════════════════════════════════════════════════════════
_face_app      = None
_face_swapper  = None
_face_app_lock = __import__('threading').Lock()
_vcall_faces: dict[str, dict] = {}

def _has_gpu() -> bool:
    try:
        import onnxruntime as ort
        return "CUDAExecutionProvider" in ort.get_available_providers()
    except Exception: return False

def _download_inswapper(dest_path: str):
    import urllib.request
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    url = "https://huggingface.co/ezioruan/inswapper_128.onnx/resolve/main/inswapper_128.onnx"
    log.info("Downloading inswapper_128.onnx from HuggingFace...")
    urllib.request.urlretrieve(url, dest_path)
    log.info(f"✅ inswapper_128.onnx downloaded ({os.path.getsize(dest_path)//1024//1024}MB)")

def _init_face_engine() -> bool:
    global _face_app, _face_swapper
    with _face_app_lock:
        if _face_app is not None and _face_swapper is not None: return True
        try:
            from insightface.app import FaceAnalysis
            import insightface
            ctx      = 0 if _has_gpu() else -1
            _face_app = FaceAnalysis(
                name="buffalo_l", root=os.path.expanduser("~/.insightface"),
                providers=["CUDAExecutionProvider","CPUExecutionProvider"]
                          if ctx == 0 else ["CPUExecutionProvider"])
            _face_app.prepare(ctx_id=ctx, det_size=(640, 640))
            model_path = os.path.expanduser("~/.insightface/models/inswapper_128.onnx")
            if not os.path.exists(model_path): _download_inswapper(model_path)
            _face_swapper = insightface.model_zoo.get_model(
                model_path, download=False, download_zip=False)
            log.info("✅ Face swap engine ready (buffalo_l + inswapper_128)")
            return True
        except ImportError:
            log.warning("InsightFace not installed — face swap unavailable")
            return False
        except Exception as e:
            log.error(f"Face engine init failed: {e}"); return False

def vcall_set_face(device_id: str, face_img_bytes: bytes) -> tuple:
    if not _init_face_engine():
        return False, "Face swap engine not available."
    try:
        import cv2
        nparr    = np.frombuffer(face_img_bytes, np.uint8)
        face_bgr = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if face_bgr is None: return False, "Could not decode face image."
        faces = _face_app.get(face_bgr)
        if not faces:
            return False, "No face detected. Use a clear front-facing photo."
        source_face = sorted(faces, key=lambda f: f.bbox[2] * f.bbox[3], reverse=True)[0]
        _vcall_faces[device_id] = {"source_face": source_face, "face_img": face_bgr}
        log.info(f"✅ Face stored for {device_id[:12]}")
        return True, "Face ready! Activate VCall to go live."
    except Exception as e:
        log.error(f"vcall_set_face error: {e}")
        return False, f"Error processing face: {e}"

def vcall_swap_frame(device_id: str, frame_bytes: bytes):
    if device_id not in _vcall_faces: return None
    if _face_app is None or _face_swapper is None: return None
    try:
        import cv2
        nparr     = np.frombuffer(frame_bytes, np.uint8)
        frame_bgr = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if frame_bgr is None: return None
        target_faces = _face_app.get(frame_bgr)
        if not target_faces:
            _, enc = cv2.imencode(".jpg", frame_bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
            return enc.tobytes()
        source_face = _vcall_faces[device_id]["source_face"]
        result = frame_bgr.copy()
        for target_face in target_faces:
            result = _face_swapper.get(result, target_face, source_face, paste_back=True)
        _, enc = cv2.imencode(".jpg", result, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return enc.tobytes()
    except Exception as e:
        log.warning(f"Frame swap error: {e}"); return None

def vcall_clear_face(device_id: str):
    _vcall_faces.pop(device_id, None)

# ═══════════════════════════════════════════════════════════════════════
#  VCALL WEBRTC SIGNALLING
# ═══════════════════════════════════════════════════════════════════════
_peer_connections: dict[str, object] = {}
_peer_lock = __import__('threading').Lock()

class FaceSwapTrack:
    kind = "video"
    def __init__(self, track, device_id: str):
        self._track = track; self._device_id = device_id

    async def recv(self):
        import av, cv2
        frame = await self._track.recv()
        try:
            img_rgb = frame.to_ndarray(format="rgb24")
            img_bgr = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2BGR)
            _, jpg  = cv2.imencode(".jpg", img_bgr)
            swapped = vcall_swap_frame(self._device_id, jpg.tobytes())
            if swapped:
                nparr      = np.frombuffer(swapped, np.uint8)
                result_bgr = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
                result_rgb = cv2.cvtColor(result_bgr, cv2.COLOR_BGR2RGB)
                new_frame  = av.VideoFrame.from_ndarray(result_rgb, format="rgb24")
                new_frame.pts       = frame.pts
                new_frame.time_base = frame.time_base
                return new_frame
        except Exception as e:
            log.warning(f"FaceSwapTrack error: {e}")
        return frame

    @property
    def id(self):         return self._track.id
    @property
    def readyState(self): return self._track.readyState
    def stop(self):       self._track.stop()

async def vcall_ws_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    device_id = request.rel_url.query.get("device_id", f"anon_{id(ws)}")
    log.info(f"VCall WS connected: {device_id[:12]}")
    try:
        from aiortc import RTCPeerConnection, RTCSessionDescription
        pc = RTCPeerConnection()
        with _peer_lock: _peer_connections[device_id] = pc

        @pc.on("track")
        def on_track(track):
            if track.kind == "video":
                pc.addTrack(FaceSwapTrack(track, device_id))
                log.info(f"Video track active for {device_id[:12]}")

        @pc.on("icecandidate")
        async def on_ice(candidate):
            if candidate:
                await ws.send_str(json.dumps({"type": "ice", "candidate": {
                    "candidate":     candidate.candidate,
                    "sdpMid":        candidate.sdpMid,
                    "sdpMLineIndex": candidate.sdpMLineIndex,
                }}))

        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data     = json.loads(msg.data)
                msg_type = data.get("type")
                if msg_type == "offer":
                    await pc.setRemoteDescription(
                        RTCSessionDescription(sdp=data["sdp"], type="offer"))
                    answer = await pc.createAnswer()
                    await pc.setLocalDescription(answer)
                    await ws.send_str(json.dumps({
                        "type": "answer", "sdp": pc.localDescription.sdp}))
                    log.info(f"SDP answer sent to {device_id[:12]}")
                elif msg_type == "ice":
                    c = data.get("candidate", {})
                    if c and c.get("candidate"):
                        from aiortc import RTCIceCandidate
                        await pc.addIceCandidate(RTCIceCandidate(
                            candidate     = c["candidate"],
                            sdpMid        = c.get("sdpMid"),
                            sdpMLineIndex = c.get("sdpMLineIndex"),
                        ))
    except Exception as e:
        log.error(f"VCall WS error {device_id[:12]}: {e}")
    finally:
        with _peer_lock: _peer_connections.pop(device_id, None)
        vcall_clear_face(device_id)
        log.info(f"VCall WS closed: {device_id[:12]}")
    return ws

# ═══════════════════════════════════════════════════════════════════════
#  TELEGRAM CMD HANDLERS
# ═══════════════════════════════════════════════════════════════════════
async def cmd_voice(u, c):
    try:
        uid = u.effective_user.id; s = get_session(str(uid))
        s["mode"] = "voice"
        if not s.get("video"):
            await u.message.reply_text(
                "Voice Edit Mode ON\n\nSend a video first, then type what you want the person to say.")
            return
        await u.message.reply_text("Voice Edit Mode ON\n\nType what you want the person to say.")
    except Exception as e: log.error(f"cmd_voice: {e}")

async def cmd_voiceinfo(u, c):
    engines = []
    try:
        import chatterbox; engines.append("Chatterbox: ready")
    except ImportError: engines.append("Chatterbox: not installed")
    engines.append("ElevenLabs: ready" if ELEVENLABS_KEY else "ElevenLabs: no key")
    try:
        from TTS.api import TTS; engines.append("XTTS v2: ready")
    except ImportError: engines.append("XTTS v2: not installed")
    try:
        from gtts import gTTS; engines.append("gTTS: ready")
    except ImportError: engines.append("gTTS: not installed")
    await u.message.reply_text("Voice Engine Status\n\n" + "\n".join(engines))

async def _do_voice_edit(u, c, s, text, uid):
    try:
        if not s.get("video"):
            await u.message.reply_text("Send a video first."); return
        ok, reason = can_edit(str(uid))
        if not ok: await u.message.reply_text(reason); return
        msg = await u.message.reply_text("Cloning voice... please wait 1-3 minutes.")
        tmp = tempfile.mkdtemp()
        success, result, engine, original = run_voice_edit(s["video"], text, tmp)
        if not success: await msg.edit_text(result); return
        s["video"] = result; use_edit(str(uid))
        orig_preview = f"Original: {original[:80]}\n" if original and "[" not in original else ""
        caption = (f"Voice Edit Complete!\n\nNew speech: {text[:80]}\n"
                   f"{orig_preview}Engine: {engine}")
        if TELEGRAM_AVAILABLE:
            with open(result, "rb") as f:
                await c.bot.send_video(
                    chat_id=u.effective_chat.id,
                    video=InputFile(f, "voice_edit.mp4"),
                    caption=caption, supports_streaming=True)
        await msg.delete()
    except Exception as e:
        log.error(f"_do_voice_edit: {e}\n{traceback.format_exc()}")
        try: await u.message.reply_text("❌ An error occurred.")
        except Exception: pass

async def cmd_dubscene(u, c):
    uid  = u.effective_user.id; s = get_session(str(uid))
    text = " ".join(c.args) if c.args else ""
    if not s.get("video"): await u.message.reply_text("Send a video first."); return
    if not text: await u.message.reply_text("Format: /dubscene 0:00-0:30: your text here"); return
    m = re.match(r"([\d:m\.]+)\s*(?:-|to)\s*([\d:m\.s]+|end|finish)\s*[:\|]?\s*(.+)",
                 text.strip(), re.IGNORECASE)
    if not m: await u.message.reply_text("Format: /dubscene 0:00-0:30: your text here"); return
    start_str, end_str, line = m.group(1), m.group(2), m.group(3).strip()
    vid_duration = 60.0
    if s.get("video"):
        try:
            from moviepy.editor import VideoFileClip
            clip = VideoFileClip(s["video"]); vid_duration = clip.duration; clip.close()
        except Exception: pass
    try:
        start = parse_time(start_str)
        end   = vid_duration if end_str.lower() in ("end","finish","last") else parse_time(end_str)
    except Exception: await u.message.reply_text("Could not parse time."); return
    if "dub_scenes" not in s: s["dub_scenes"] = []
    s["dub_scenes"].append({"start": start, "end": end, "line": line})
    s["dub_scenes"].sort(key=lambda x: x["start"])
    await u.message.reply_text(f"Dub line {len(s['dub_scenes'])} added! Run /rundub to process.")

async def cmd_rundub(u, c):
    try:
        uid = u.effective_user.id; s = get_session(str(uid))
        if not s.get("video"): await u.message.reply_text("Send a video first."); return
        dub_scenes = s.get("dub_scenes", [])
        if not dub_scenes: await u.message.reply_text("No dub lines. Use /dubscene first."); return
        ok, reason = can_edit(str(uid))
        if not ok: await u.message.reply_text(reason); return
        msg = await u.message.reply_text(f"Dubbing {len(dub_scenes)} segment(s)...")
        tmp = tempfile.mkdtemp()
        audio_ref = os.path.join(tmp, "voice_ref.wav")
        if not extract_audio_from_video(s["video"], audio_ref):
            await msg.edit_text("Video has no audio."); return
        from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_audioclips
        from moviepy.audio.AudioClip import AudioClip
        clip = VideoFileClip(s["video"]); vid_dur = clip.duration; sr = 22050
        audio_segments = []; cursor = 0.0
        for dub in dub_scenes:
            if cursor < dub["start"]:
                audio_segments.append(clip.audio.subclip(cursor, dub["start"]))
            seg_wav = os.path.join(tmp, f"dub_{dub['start']:.0f}.wav")
            ok2, engine = synthesise_voice(audio_ref, dub["line"], seg_wav)
            if ok2:
                cloned  = AudioFileClip(seg_wav); seg_dur = dub["end"] - dub["start"]
                if cloned.duration > seg_dur: cloned = cloned.subclip(0, seg_dur)
                elif cloned.duration < seg_dur:
                    pad    = AudioClip(make_frame=lambda t: np.zeros((2,)),
                                       duration=seg_dur - cloned.duration, fps=sr)
                    cloned = concatenate_audioclips([cloned, pad])
                audio_segments.append(cloned)
            else:
                audio_segments.append(clip.audio.subclip(dub["start"], dub["end"]))
            cursor = dub["end"]
        if cursor < vid_dur:
            audio_segments.append(clip.audio.subclip(cursor, vid_dur))
        final_audio = concatenate_audioclips(audio_segments)
        out_path = os.path.join(tmp, "dubbed.mp4")
        final_vid = clip.set_audio(final_audio)
        final_vid.write_videofile(out_path, codec="libx264", audio_codec="aac",
            fps=clip.fps, logger=None,
            ffmpeg_params=["-crf","17","-preset","fast","-pix_fmt","yuv420p"])
        clip.close(); s["video"] = out_path; use_edit(str(uid))
        if TELEGRAM_AVAILABLE:
            with open(out_path, "rb") as f:
                await c.bot.send_video(
                    chat_id=u.effective_chat.id,
                    video=InputFile(f, "dubbed.mp4"),
                    caption=f"{len(dub_scenes)} dub segments complete!",
                    supports_streaming=True)
        await msg.delete()
    except Exception as e:
        log.error(f"cmd_rundub: {e}\n{traceback.format_exc()}")
        try: await u.message.reply_text("❌ An error occurred.")
        except Exception: pass

async def cmd_cleardub(u, c):
    try:
        s = get_session(str(u.effective_user.id))
        s["dub_scenes"] = []
        await u.message.reply_text("Dub lines cleared.")
    except Exception as e: log.error(f"cmd_cleardub: {e}")

async def cmd_scene(u, c):
    uid  = u.effective_user.id; s = get_session(str(uid))
    text = " ".join(c.args) if c.args else ""
    if not text: await _show_timeline(u, c, s); return
    m = re.match(r"([\d:m\.]+)\s*(?:-|to)\s*([\d:m\.s]+|end|finish)\s+(.+)",
                 text.strip(), re.IGNORECASE)
    if not m: await u.message.reply_text("Format: /scene START-END description"); return
    start_str, end_str, prompt = m.group(1), m.group(2), m.group(3).strip()
    vid_duration = 999.0
    if s.get("video"):
        try:
            from moviepy.editor import VideoFileClip
            clip = VideoFileClip(s["video"]); vid_duration = clip.duration; clip.close()
        except Exception: pass
    try:
        start = parse_time(start_str)
        end   = vid_duration if end_str.lower() in ("end","finish","last") else parse_time(end_str)
    except Exception: await u.message.reply_text("Could not parse time."); return
    if end <= start: await u.message.reply_text("End must be after start."); return
    s["scenes"].append({"start": start, "end": end, "prompt": prompt})
    s["scenes"].sort(key=lambda x: x["start"]); s["scene_mode"] = True
    await u.message.reply_text(f"Scene {len(s['scenes'])} added! Run /runscenes to process.")

async def cmd_scenes(u, c):
    try: await _show_timeline(u, c, get_session(str(u.effective_user.id)))
    except Exception as e: log.error(f"cmd_scenes: {e}")

async def _show_timeline(u, c, s):
    try:
        if not s["scenes"]:
            await u.message.reply_text(
                "Scene Timeline empty.\n\n"
                "Add scenes:\n/scene 0:00-1:30 boy on airplane\n"
                "/scene 1:30-end boy at Beijing airport\n\nThen /runscenes"); return
        lines = ["Current Scene Timeline\n"]
        for i, sc in enumerate(s["scenes"]):
            sm=int(sc["start"]//60); ss=int(sc["start"]%60)
            em=int(sc["end"]//60);   es=int(sc["end"]%60)
            lines.append(f"Scene {i+1}: {sm}:{ss:02d} to {em}:{es:02d}\n{sc['prompt'][:80]}\n")
        lines.append("\n/runscenes — process\n/clearscenes — reset")
        await u.message.reply_text("\n".join(lines))
    except Exception as e: log.error(f"_show_timeline: {e}")

async def cmd_clearscenes(u, c):
    try:
        s = get_session(str(u.effective_user.id))
        s["scenes"] = []; s["scene_mode"] = False
        await u.message.reply_text("Scenes cleared.")
    except Exception as e: log.error(f"cmd_clearscenes: {e}")

async def cmd_runscenes(u, c):
    try:
        uid = u.effective_user.id; s = get_session(str(uid))
        if not s.get("video"): await u.message.reply_text("Send a video first."); return
        if not s["scenes"]: await u.message.reply_text("No scenes. Use /scene first."); return
        ok, reason = can_edit(str(uid))
        if not ok: await u.message.reply_text(reason); return
        tier = s.get("tier","ultra")   # default to ultra since all tiers are free
        msg = await u.message.reply_text(f"Running {len(s['scenes'])} scene(s)... please wait.")
        tmp = tempfile.mkdtemp(); out = os.path.join(tmp, "scenes_out.mp4")
        ok2, result_msg = run_scene_video_edit(s["video"], s["scenes"], tier, out)
        if not ok2: await msg.edit_text(result_msg); return
        s["video"] = out; use_edit(str(uid))
        if TELEGRAM_AVAILABLE:
            with open(out, "rb") as f:
                await c.bot.send_video(
                    chat_id=u.effective_chat.id,
                    video=InputFile(f, "scene_edit.mp4"),
                    caption=f"{len(s['scenes'])} scenes complete!",
                    supports_streaming=True)
        await msg.delete()
    except Exception as e:
        log.error(f"cmd_runscenes: {e}\n{traceback.format_exc()}")
        try: await u.message.reply_text("❌ An error occurred.")
        except Exception: pass

async def cmd_quickscene(u, c):
    uid  = u.effective_user.id; s = get_session(str(uid))
    text = " ".join(c.args) if c.args else ""
    if not text:
        await u.message.reply_text(
            "Format: /quickscene 0:00-1:30: scene1 | 1:30-end: scene2"); return
    vid_duration = 180.0
    if s.get("video"):
        try:
            from moviepy.editor import VideoFileClip
            clip = VideoFileClip(s["video"]); vid_duration = clip.duration; clip.close()
        except Exception: pass
    scenes = parse_scene_prompt(text, vid_duration)
    if not scenes: await u.message.reply_text("Could not parse scenes."); return
    s["scenes"] = scenes; s["scene_mode"] = True
    lines = [f"{len(scenes)} scenes parsed!\n"]
    for i, sc in enumerate(scenes):
        lines.append(f"Scene {i+1}: {sc['start']:.0f}s-{sc['end']:.0f}s\n{sc['prompt'][:70]}\n")
    lines.append("\nRun /runscenes to process.")
    await u.message.reply_text("\n".join(lines))

# ═══════════════════════════════════════════════════════════════════════
#  REST API HELPERS
# ═══════════════════════════════════════════════════════════════════════
import uuid

def _ok(data: dict) -> web.Response:
    return web.Response(text=json.dumps({"ok": True, **data}),
                        content_type="application/json")

def _err(msg: str, status: int = 400) -> web.Response:
    return web.Response(text=json.dumps({"ok": False, "error": msg}),
                        content_type="application/json", status=status)

def _check_key(request: web.Request) -> bool:
    if not APP_API_SECRET: return True
    return request.headers.get("X-API-Key", "") == APP_API_SECRET

# ═══════════════════════════════════════════════════════════════════════
#  REST API ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════
async def api_user_register(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.json()
        device_id = str(data.get("device_id","")).strip()
        if not device_id: return _err("device_id required")
        u = get_user(device_id)
        reset_daily_if_needed(device_id)
        return _ok({"device_id": device_id, "plan": "free",
                    "plan_name": "🆓 Free", "edits_today": u["edits_today"],
                    "edits_limit": 99999, "tiers": ALL_TIERS})
    except Exception as e: return _err(str(e))

async def api_user_status(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    device_id = request.rel_url.query.get("device_id","").strip()
    if not device_id: return _err("device_id required")
    reset_daily_if_needed(device_id)
    u = get_user(device_id)
    return _ok({"plan": "free", "plan_name": "🆓 Free",
                "edits_today": u["edits_today"],
                "edits_limit": 99999, "tiers": ALL_TIERS})

async def api_edit_photo(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        prompt    = str(data.get("prompt","")).strip()
        # ✅ Accept any tier — all are free. Default to ultra.
        tier      = str(data.get("tier","ultra")).strip()
        img_file  = data.get("image")
        if not device_id: return _err("device_id required")
        if not prompt:    return _err("prompt required")
        if img_file is None: return _err("image required")
        if tier not in TIERS: tier = "ultra"
        img = Image.open(io.BytesIO(img_file.file.read())).convert("RGB")
        result, desc = run_gemini_edit(img, prompt, tier)
        if result is None: return _err(desc)
        use_edit(device_id)
        buf = io.BytesIO(); result.save(buf, "JPEG", quality=92)
        u = get_user(device_id)
        return _ok({"result_image": base64.b64encode(buf.getvalue()).decode(),
                    "format": "jpeg", "description": desc,
                    "edits_today": u["edits_today"],
                    "edits_limit": 99999})
    except Exception as e:
        log.error(f"api_edit_photo: {e}\n{traceback.format_exc()}")
        return _err(str(e), 500)

async def api_edit_photo_multi(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        prompt    = str(data.get("prompt","")).strip()
        tier      = str(data.get("tier","ultra")).strip()
        if not device_id or not prompt:
            return _err("device_id and prompt required")
        if tier not in TIERS: tier = "ultra"
        imgs = [Image.open(io.BytesIO(data[k].file.read())).convert("RGB")
                for k in sorted(data.keys()) if k.startswith("image")]
        if not imgs: return _err("at least one image required")
        result, desc = run_gemini_edit(imgs[0], prompt, tier)
        if result is None: return _err(desc)
        use_edit(device_id)
        buf = io.BytesIO(); result.save(buf, "JPEG", quality=92)
        return _ok({"result_image": base64.b64encode(buf.getvalue()).decode(),
                    "format": "jpeg", "description": desc})
    except Exception as e: return _err(str(e), 500)

async def api_edit_video(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        prompt    = str(data.get("prompt","")).strip()
        tier      = str(data.get("tier","pro")).strip()
        vid_file  = data.get("video")
        if not device_id or not prompt or vid_file is None:
            return _err("device_id, prompt, video required")
        if tier not in TIERS: tier = "pro"
        tmp = tempfile.mkdtemp()
        vid_path = os.path.join(tmp,"input.mp4")
        out_path = os.path.join(tmp,"output.mp4")
        with open(vid_path,"wb") as f: f.write(vid_file.file.read())
        success, msg = run_gemini_video_edit(vid_path, prompt, tier, out_path)
        if not success: return _err(msg)
        use_edit(device_id)
        with open(out_path,"rb") as f: result_b64 = base64.b64encode(f.read()).decode()
        import shutil; shutil.rmtree(tmp, ignore_errors=True)
        return _ok({"result_video": result_b64, "format": "mp4", "description": msg})
    except Exception as e: return _err(str(e), 500)

async def api_scene_add(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.json()
        device_id = str(data.get("device_id","")).strip()
        start  = float(data.get("start_secs", 0))
        end    = float(data.get("end_secs", 0))
        prompt = str(data.get("prompt","")).strip()
        if not device_id or not prompt or end <= start:
            return _err("device_id, prompt, valid start/end required")
        s = get_session(device_id)
        s["scenes"].append({"start": start, "end": end, "prompt": prompt})
        return _ok({"scenes": s["scenes"]})
    except Exception as e: return _err(str(e))

async def api_scene_list(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    device_id = request.rel_url.query.get("device_id","").strip()
    if not device_id: return _err("device_id required")
    return _ok({"scenes": get_session(device_id)["scenes"]})

async def api_scene_clear(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.json()
        device_id = str(data.get("device_id","")).strip()
        if not device_id: return _err("device_id required")
        get_session(device_id)["scenes"] = []
        return _ok({"cleared": True})
    except Exception as e: return _err(str(e))

async def api_scene_run(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        vid_file  = data.get("video")
        tier      = str(data.get("tier","pro")).strip()
        if not device_id or vid_file is None:
            return _err("device_id and video required")
        scenes = get_session(device_id).get("scenes",[])
        if not scenes: return _err("No scenes. Add scenes first.")
        if tier not in TIERS: tier = "pro"
        tmp = tempfile.mkdtemp()
        vid_path = os.path.join(tmp,"input.mp4")
        out_path = os.path.join(tmp,"output.mp4")
        with open(vid_path,"wb") as f: f.write(vid_file.file.read())
        success, msg = run_scene_video_edit(vid_path, scenes, tier, out_path)
        if not success: return _err(msg)
        use_edit(device_id)
        with open(out_path,"rb") as f: result_b64 = base64.b64encode(f.read()).decode()
        import shutil; shutil.rmtree(tmp, ignore_errors=True)
        return _ok({"result_video": result_b64, "format": "mp4", "description": msg})
    except Exception as e: return _err(str(e), 500)

async def api_voice_dub(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        new_text  = str(data.get("new_text","")).strip()
        vid_file  = data.get("video")
        if not device_id or not new_text or vid_file is None:
            return _err("device_id, new_text, video required")
        tmp = tempfile.mkdtemp()
        vid_path = os.path.join(tmp,"input.mp4")
        with open(vid_path,"wb") as f: f.write(vid_file.file.read())
        success, out_path, engine, transcript = run_voice_edit(vid_path, new_text, tmp)
        if not success: return _err(out_path)
        use_edit(device_id)
        with open(out_path,"rb") as f: result_b64 = base64.b64encode(f.read()).decode()
        import shutil; shutil.rmtree(tmp, ignore_errors=True)
        return _ok({"result_video": result_b64, "format": "mp4",
                    "engine_used": engine, "transcript": transcript})
    except Exception as e: return _err(str(e), 500)

# Payment endpoints — disabled, returns informative message
async def api_pay_stub(request: web.Request) -> web.Response:
    return _ok({"message": "All features are free. No payment required."})

# ═══════════════════════════════════════════════════════════════════════
#  VCALL REST ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════
_vcall_sessions: dict[str, dict] = {}

def _get_vcall_session(device_id: str) -> dict:
    if device_id not in _vcall_sessions:
        _vcall_sessions[device_id] = {
            "persona_active": False, "voice_file": None,
            "bg_prompt": None, "bg_file": None,
            "engine": "cpu_fast", "persona": None,
            "voice": None, "background": None,
            "full_body": False, "personas": [],
        }
    return _vcall_sessions[device_id]

async def api_vcall_setface(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data      = await request.post()
        device_id = request.rel_url.query.get("device_id","default")
        img_file  = data.get("photo")
        caption   = str(data.get("caption","VCall Face"))
        if img_file is None: return _err("photo required")
        ok, msg = vcall_set_face(device_id, img_file.file.read())
        if ok: _get_vcall_session(device_id)["persona"] = caption
        return _ok({"message": msg}) if ok else _err(msg)
    except Exception as e: return _err(str(e), 500)

async def api_vcall_setvoice(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data      = await request.post()
        device_id = request.rel_url.query.get("device_id","default")
        aud_file  = data.get("audio")
        caption   = str(data.get("caption","VCall Voice"))
        if aud_file is None: return _err("audio required")
        tmp = tempfile.mkdtemp()
        voice_path = os.path.join(tmp,"voice_ref.wav")
        with open(voice_path,"wb") as f: f.write(aud_file.file.read())
        s = _get_vcall_session(device_id)
        s["voice_file"] = voice_path; s["voice"] = caption
        return _ok({"message": f"✅ Voice sample stored: {caption}"})
    except Exception as e: return _err(str(e), 500)

async def api_vcall_setbg(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data      = await request.post()
        device_id = request.rel_url.query.get("device_id","default")
        s         = _get_vcall_session(device_id)
        img_file  = data.get("photo")
        caption   = str(data.get("caption",""))
        if img_file:
            tmp = tempfile.mkdtemp()
            bg_path = os.path.join(tmp,"bg.jpg")
            with open(bg_path,"wb") as f: f.write(img_file.file.read())
            s["bg_file"] = bg_path
            s["background"] = caption or "Custom background"
        elif caption:
            s["bg_prompt"] = caption; s["background"] = caption
        return _ok({"message": "✅ Background set."})
    except Exception as e: return _err(str(e), 500)

async def api_vcall_cmd(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.json()
        cmd  = str(data.get("cmd","")).strip()
        log.info(f"VCall cmd: {cmd[:60]}")
        return _ok({"received": cmd})
    except Exception as e: return _err(str(e), 500)

async def api_vcall_setbody(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data      = await request.post()
        device_id = request.rel_url.query.get("device_id","default")
        img_file  = data.get("photo")
        if img_file is None: return _err("photo required")
        ok, msg = vcall_set_face(device_id, img_file.file.read())
        _get_vcall_session(device_id)["full_body"] = True
        return _ok({"message": msg}) if ok else _err(msg)
    except Exception as e: return _err(str(e), 500)

async def api_vcall_personas(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        device_id = request.rel_url.query.get("device_id","default")
        _get_vcall_session(device_id)["personas"] = []
        return _ok({"message": "✅ Personas received."})
    except Exception as e: return _err(str(e), 500)

async def api_vcall_activate(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.json()
        device_id = str(data.get("device_id","")).strip()
        if not device_id:
            device_id = request.rel_url.query.get("device_id","default")
        s = _get_vcall_session(device_id)
        s["persona_active"] = True
        platform = data.get("platform","unknown")
        log.info(f"VCall activated for {device_id[:12]} on {platform}")
        return _ok({"activated": True, "engine": s["engine"]})
    except Exception as e: return _err(str(e), 500)

async def api_vcall_status(request: web.Request) -> web.Response:
    device_id = request.rel_url.query.get("device_id","default")
    s = _get_vcall_session(device_id)
    engine = "gpu_full" if _has_gpu() else "cpu_fast"
    s["engine"] = engine
    return _ok({
        "status":     "online",
        "engine":     engine,
        "face_ready": device_id in _vcall_faces,
        "persona":    s.get("persona"),
        "voice":      s.get("voice"),
        "background": s.get("background"),
        "full_body":  s.get("full_body", False),
    })

# ═══════════════════════════════════════════════════════════════════════
#  APP BUILDER
# ═══════════════════════════════════════════════════════════════════════
def build_aiohttp_app() -> web.Application:
    app = web.Application(client_max_size=512 * 1024 * 1024)
    # Core editing endpoints
    app.router.add_post("/api/v1/user/register",    api_user_register)
    app.router.add_get( "/api/v1/user/status",      api_user_status)
    app.router.add_post("/api/v1/edit/photo",        api_edit_photo)
    app.router.add_post("/api/v1/edit/photo/multi",  api_edit_photo_multi)
    app.router.add_post("/api/v1/edit/video",        api_edit_video)
    app.router.add_post("/api/v1/scene/add",         api_scene_add)
    app.router.add_get( "/api/v1/scene/list",        api_scene_list)
    app.router.add_post("/api/v1/scene/clear",       api_scene_clear)
    app.router.add_post("/api/v1/scene/run",         api_scene_run)
    app.router.add_post("/api/v1/voice/dub",         api_voice_dub)
    # Payment stubs — return success with "no payment needed" message
    app.router.add_post("/api/v1/pay/stars/initiate", api_pay_stub)
    app.router.add_post("/api/v1/pay/crypto/create",  api_pay_stub)
    app.router.add_get( "/api/v1/pay/crypto/status",  api_pay_stub)
    app.router.add_post("/api/v1/pay/bank/create",    api_pay_stub)
    # VCall endpoints
    app.router.add_post("/api/vcall/setface",        api_vcall_setface)
    app.router.add_post("/api/vcall/setvoice",       api_vcall_setvoice)
    app.router.add_post("/api/vcall/setbg",          api_vcall_setbg)
    app.router.add_post("/api/vcall/cmd",            api_vcall_cmd)
    app.router.add_post("/api/vcall/setbody",        api_vcall_setbody)
    app.router.add_post("/api/vcall/personas",       api_vcall_personas)
    app.router.add_post("/activate",                 api_vcall_activate)
    app.router.add_get( "/status",                   api_vcall_status)
    app.router.add_get( "/ws",                       vcall_ws_handler)
    # Health
    async def health(r): return web.Response(text="OK")
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    return app

def main():
    print("=" * 60)
    print("  CobeditPro — Fully Free, All Features Unlocked")
    print("=" * 60)
    if not GOOGLE_KEYS:
        print("  ⚠️  GOOGLE_API_KEY not set — photo editing won't work!")
    else:
        print(f"  ✅ Google: {len(GOOGLE_KEYS)} key(s)")
    if not APP_API_SECRET:
        print("  ⚠️  APP_API_SECRET not set — REST API is open")
    else:
        print("  ✅ REST API secured")
    print(f"  ✅ Telegram available: {TELEGRAM_AVAILABLE}")
    print(f"  ✅ Tiers: Fast + Pro + Ultra (all free, no limits)")
    print(f"  ✅ Daily limit: NONE")
    print(f"  Listening on PORT {PORT}")
    print("=" * 60)
    web.run_app(build_aiohttp_app(), host="0.0.0.0", port=PORT)

if __name__ == "__main__":
    main()

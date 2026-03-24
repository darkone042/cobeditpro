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
  20 edits/day • Fast + Pro quality • All features unlocked
"""

import os, io, json, base64, logging, tempfile, traceback, re, time
from datetime import datetime, timedelta
from pathlib import Path
import numpy as np
from PIL import (Image, ImageEnhance, ImageFilter, ImageOps,
                 ImageDraw, ImageChops, ImageColor)

# ═══════════════════════════════════════════════════════════════════════
#  CONFIG
# ═══════════════════════════════════════════════════════════════════════

TELEGRAM_TOKEN = ""  # not used in free version
ANTHROPIC_KEY  = os.environ.get("ANTHROPIC_API_KEY",  "")
GROQ_KEY       = os.environ.get("GROQ_API_KEY",       "")
CUSTOM_URL     = os.environ.get("CUSTOM_MODEL_URL",   "")
CUSTOM_KEY     = os.environ.get("CUSTOM_MODEL_KEY",   "")
CUSTOM_NAME    = os.environ.get("CUSTOM_MODEL_NAME",  "custom-model")
ADMIN_ID       = int(os.environ.get("ADMIN_TELEGRAM_ID", "0"))  # your Telegram user ID
PORT           = int(os.environ.get("PORT", 8080))
WEBHOOK_URL    = os.environ.get("WEBHOOK_URL", "")

# ── Google API key pool (add up to 5 keys for automatic rotation) ──────────
# Set GOOGLE_API_KEY for one key, or GOOGLE_API_KEY_1 … GOOGLE_API_KEY_5 for multiple.
# When one key hits quota the bot instantly switches to the next — zero downtime.
def _load_google_keys() -> list:
    keys = []
    # Support both GOOGLE_API_KEY (single) and GOOGLE_API_KEY_1..5 (pool)
    single = os.environ.get("GOOGLE_API_KEY", "").strip()
    if single:
        keys.append(single)
    for i in range(1, 6):
        k = os.environ.get(f"GOOGLE_API_KEY_{i}", "").strip()
        if k and k not in keys:
            keys.append(k)
    return keys

GOOGLE_KEYS     = _load_google_keys()
GOOGLE_KEY      = GOOGLE_KEYS[0] if GOOGLE_KEYS else ""   # kept for legacy references
_gkey_index     = 0   # current key index (rotates on quota hit)
_gkey_lock      = __import__('threading').Lock()

def _next_google_key() -> str:
    """Return next available Google API key using round-robin rotation."""
    global _gkey_index
    if not GOOGLE_KEYS:
        return ""
    with _gkey_lock:
        key = GOOGLE_KEYS[_gkey_index % len(GOOGLE_KEYS)]
    return key

def _rotate_google_key():
    """Move to the next key after a quota hit."""
    global _gkey_index
    with _gkey_lock:
        _gkey_index = (_gkey_index + 1) % max(len(GOOGLE_KEYS), 1)
    log.info(f"🔄 Google key rotated → key slot {_gkey_index + 1}/{len(GOOGLE_KEYS)}")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

# ── Hugging Face fallback key pool (free, no quota issues) ─────────────────
# Get free keys at: huggingface.co/settings/tokens
# Add HUGGINGFACE_API_KEY in Railway. Optionally HUGGINGFACE_API_KEY_2 … _5.
def _load_hf_keys() -> list:
    keys = []
    single = os.environ.get("HUGGINGFACE_API_KEY", "").strip()
    if single:
        keys.append(single)
    for i in range(2, 6):
        k = os.environ.get(f"HUGGINGFACE_API_KEY_{i}", "").strip()
        if k and k not in keys:
            keys.append(k)
    return keys

HF_KEYS      = _load_hf_keys()
_hf_idx      = 0
_hf_lock     = __import__('threading').Lock()

def _next_hf_key() -> str:
    global _hf_idx
    if not HF_KEYS: return ""
    with _hf_lock:
        return HF_KEYS[_hf_idx % len(HF_KEYS)]

def _rotate_hf_key():
    global _hf_idx
    with _hf_lock:
        _hf_idx = (_hf_idx + 1) % max(len(HF_KEYS), 1)
    log.info(f"🔄 HF key rotated → slot {_hf_idx + 1}/{len(HF_KEYS)}")

# ═══════════════════════════════════════════════════════════════════════
#  SUBSCRIPTION PLANS
# ═══════════════════════════════════════════════════════════════════════

PLANS = {
    "free": {
        "name":        "🆓 Free",
        "stars":       0,
        "daily_edits": 20,   # free version: more generous
        "tiers":       ["fast", "pro"],
        "desc":        "20 edits/day • Fast + Pro quality",
    },
    "basic": {
        "name":        "⭐ Basic",
        "stars":       500,          # 500 Stars ≈ $5/month
        "daily_edits": 100,
        "tiers":       ["fast", "pro"],
        "desc":        "100 edits/day • Fast + Pro quality",
    },
    "pro": {
        "name":        "💫 Pro",
        "stars":       1500,         # 1500 Stars ≈ $15/month
        "daily_edits": 500,
        "tiers":       ["fast", "pro", "ultra"],
        "desc":        "500 edits/day • All quality tiers",
    },
    "ultra": {
        "name":        "💎 Ultra",
        "stars":       3000,         # 3000 Stars ≈ $30/month
        "daily_edits": 99999,        # effectively unlimited
        "tiers":       ["fast", "pro", "ultra"],
        "desc":        "Unlimited edits • All tiers • Priority",
    },
}

# ═══════════════════════════════════════════════════════════════════════
#  QUALITY TIERS (image generation models)
# ═══════════════════════════════════════════════════════════════════════

TIERS = {
    "fast": {
        "label":  "⚡ Fast",
        # gemini-3.1-flash is fastest + free tier friendly
        "models": [
            "gemini-3.1-flash-image-preview",
            "gemini-2.0-flash-exp",
            "gemini-2.0-flash-preview-image-generation",
        ],
    },
    "pro": {
        "label":  "✨ Pro",
        # gemini-2.5-flash is best quality/speed balance
        "models": [
            "gemini-2.5-flash-preview-05-20",
            "gemini-2.5-flash-image",
            "gemini-3.1-flash-image-preview",
            "gemini-2.0-flash-exp",
        ],
    },
    "ultra": {
        "label":  "💎 Ultra",
        # gemini-3-pro deprecated March 9 2026 — replaced with 3.1-pro
        "models": [
            "gemini-3.1-pro-image-preview",
            "gemini-2.5-flash-preview-05-20",
            "gemini-2.5-flash-image",
            "gemini-3.1-flash-image-preview",
            "gemini-2.0-flash-exp",
        ],
    },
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
#  USER DATABASE (in-memory — persists as long as bot is running)
#  For production: replace with SQLite or Redis
# ═══════════════════════════════════════════════════════════════════════

user_db: dict[str, dict] = {}  # keyed by device_id (str UUID)

def get_user(uid: str) -> dict:
    if uid not in user_db:
        user_db[uid] = {
            "plan":         "free",
            "plan_expires": None,       # datetime or None
            "edits_today":  0,
            "edit_date":    None,       # date string YYYY-MM-DD
            "total_edits":  0,
            "joined":       datetime.now().strftime("%Y-%m-%d"),
        }
    return user_db[uid]

def reset_daily_if_needed(uid: str):
    u    = get_user(uid)
    today = datetime.now().strftime("%Y-%m-%d")
    if u["edit_date"] != today:
        u["edits_today"] = 0
        u["edit_date"]   = today

def check_plan_expired(uid: str):
    u = get_user(uid)
    if u["plan"] != "free" and u["plan_expires"]:
        if datetime.now() > u["plan_expires"]:
            u["plan"]         = "free"
            u["plan_expires"] = None
            log.info(f"Plan expired for user {uid}, downgraded to free")

def can_edit(uid: str) -> tuple:
    """Returns (can_edit: bool, reason: str)"""
    if ADMIN_ID and uid == ADMIN_ID:
        return True, ""   # admin always has unlimited access
    check_plan_expired(uid)
    reset_daily_if_needed(uid)
    u     = get_user(uid)
    plan  = PLANS[u["plan"]]
    used  = u["edits_today"]
    limit = plan["daily_edits"]
    if used >= limit:
        return False, (
            f"❌ Daily limit reached! ({used}/{limit} edits used today)\n\n"
            f"Upgrade to get more edits:\n"
            f"⭐ Basic — 100/day for ~$5/month → /subscribe\n"
            f"💫 Pro — 500/day for ~$15/month → /subscribe\n"
            f"💎 Ultra — Unlimited for ~$30/month → /subscribe"
        )
    return True, ""

def use_edit(uid: str):
    reset_daily_if_needed(uid)
    u = get_user(uid)
    u["edits_today"] += 1
    u["total_edits"] += 1

def can_use_tier(uid: str, tier: str) -> bool:
    if ADMIN_ID and uid == ADMIN_ID:
        return True   # admin can use any tier
    check_plan_expired(uid)
    u    = get_user(uid)
    plan = PLANS[u["plan"]]
    return tier in plan["tiers"]

def activate_plan(uid: str, plan_key: str):
    u                = get_user(uid)
    u["plan"]        = plan_key
    u["plan_expires"] = datetime.now() + timedelta(days=30)
    log.info(f"User {uid} activated plan: {plan_key}")

sessions: dict[str, dict] = {}  # keyed by device_id

def get_session(uid: str) -> dict:
    if uid not in sessions:
        sessions[uid] = {
            "image":       None,
            "orig":        None,
            "history":     [],
            "video":       None,
            "thumb":       None,
            "mode":        MODE_EDIT,
            "tier":        "fast",
            "grade_model": DEFAULT_GRADE_MODEL,
            "edit_count":  0,
            # ── SCENE TIMELINE ──────────────────────────────────
            # Each scene = {"start": float_seconds, "end": float_seconds, "prompt": str}
            # e.g. [{"start":0, "end":90, "prompt":"boy on a plane"},
            #       {"start":90,"end":180,"prompt":"boy landing at China airport"}]
            "scenes":      [],          # list of scene dicts
            "scene_mode":  False,       # True = multi-scene timeline mode
            "multi_images": [],         # list of PIL.Image for multi-photo edit
        }
    return sessions[uid]


# ═══════════════════════════════════════════════════════════════════════
#  SMART PROMPT ENHANCER
# ═══════════════════════════════════════════════════════════════════════

def _detect_edit_type(prompt: str) -> str:
    """
    Detect edit type for smarter preservation hints.
    Returns one of: removal, enhancement, style_transfer, face,
    addition, color_grade, lighting, clothing, background, general.
    NOTE: 'general' = no specific hints, Gemini uses full context — handles
    any complex/creative prompt perfectly (explicit content, composites, etc.)
    """
    p = prompt.lower()
    # 1. Destructive actions first (highest priority — prevents background/face false match)
    if any(w in p for w in ["remove", "delete", "erase", "clean up", "get rid", "take out", "wipe"]):
        return "removal"
    # 2. Quality/resolution
    if any(w in p for w in ["upscale", "sharpen", "enhance", "restore", "denoise", "hd", "4k", "quality", "hdr", "resolution"]):
        return "enhancement"
    # 3. Whole-image art style
    if any(w in p for w in ["anime", "cartoon", "painting", "sketch", "oil paint", "watercolor", "3d render", "art style", "illustration", "comic"]):
        return "style_transfer"
    # 4. Face/body features — BEFORE color so "hair color" → face not color_grade
    if any(w in p for w in ["face", "skin", "eyes", "hair", "makeup", "beard", "wrinkle", "teeth", "smile",
                             "nose", "lips", "eyebrow", "chin", "jaw", "freckle", "scar", "acne", "complexion"]):
        return "face"
    # 5. Object/element addition
    if any(w in p for w in ["add ", "insert", "put ", "place ", "include ", "give me", "give him", "give her", "give them"]):
        return "addition"
    # 6. Colour grading — global image tone (not body parts)
    if any(w in p for w in ["color grade", "colour grade", "cinematic grade", "lut", "grade", "vintage", "filter",
                             "teal and orange", "warm tone", "cool tone", "cinematic look", "film look"]):
        return "color_grade"
    if any(w in p for w in ["color", "colour", "tone", "teal", "warm", "cool", "saturati", "contrast"]):
        return "color_grade"
    # 7. Lighting changes
    if any(w in p for w in ["light", "lighting", "shadow", "bright", "dark", "glow", "sunlight", "lamp", "exposure", "dramatic light"]):
        return "lighting"
    # 8. Clothing
    if any(w in p for w in ["shirt", "dress", "jacket", "outfit", "cloth", "wear", "costume", "shoes", "pants", "suit", "uniform", "top"]):
        return "clothing"
    # 9. Background/location
    if any(w in p for w in ["background", "backdrop", "behind me", "scene", "environment", "location", "wall", "floor", "ceiling", "set"]):
        return "background"
    # 10. Everything else — Gemini handles with full prompt context, no added constraints
    return "general"


def _build_preservation_block(edit_type: str) -> str:
    """Return the right preservation instructions based on edit type."""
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
        return base.replace("face: bone structure, eyes, nose, lips, skin tone, pores, age, expression\n", 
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
    """
    Advanced prompt engineering that extracts maximum quality from Gemini.
    Significantly outperforms Nano Banana's basic prompting by:
    - Detecting edit type and applying targeted preservation rules
    - Using chain-of-thought style instructions for complex edits
    - Tier-specific quality constraints calibrated to each model's strengths
    - Technical photography/cinematography vocabulary for better results
    """
    base      = prompt.strip()
    edit_type = _detect_edit_type(base)
    preserve  = _build_preservation_block(edit_type)

    if tier == "fast":
        # Fast tier: concise but smart — don't bloat the prompt or it slows the model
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
                "direction, apply as environment light onto subject — including coloured light spill.\n"
                "3. Ground truth contact: correct shadow shape, penumbra softness, and contact "
                "occlusion darkening where subject meets new ground.\n"
                "4. Atmospheric perspective: if background has depth, apply correct haze/desaturation "
                "to background elements based on distance.\n"
                "5. Lens coherence: background bokeh radius must match subject's apparent focal length.\n"
                "6. Reflections: if subject has reflective surfaces (eyes, glasses, shiny clothing), "
                "update reflections to show new background.\n"
            ),
            "face": (
                "ULTRA FACIAL EDIT — MEDICAL PRECISION:\n"
                "1. Alter ONLY the precisely specified feature — adjacent features unchanged at pixel level.\n"
                "2. Subsurface scattering: skin must show realistic light transmission at thin areas "
                "(ears, nose tip) matching original SSS profile.\n"
                "3. Micro-detail continuity: pores, fine lines, skin texture must be seamless across "
                "edit boundary — same frequency and amplitude as surrounding skin.\n"
                "4. Specular coherence: skin highlights on edited area must match scene's light direction.\n"
                "5. Natural imperfection: result must have the same natural asymmetry and character "
                "as the original — not sterile or overly perfected.\n"
                "6. Zero uncanny valley — a forensic examiner must not be able to identify the edit.\n"
            ),
            "removal": (
                "ULTRA OBJECT REMOVAL — FORENSIC STANDARD:\n"
                "1. Target object removed completely — zero residual pixels, shadows, or reflections.\n"
                "2. Background reconstruction: generate plausible, detailed background that would "
                "logically exist behind removed object — matching perspective, texture, and depth.\n"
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

def _call_gemini(api_key: str, model_name: str, enhanced: str, img_bytes: bytes) -> Image.Image | None:
    """Single Gemini API call. Returns PIL Image or raises."""
    from google import genai
    from google.genai import types
    client   = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model_name,
        contents=[enhanced, types.Part.from_bytes(data=img_bytes, mime_type="image/png")],
        config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
    )
    desc = ""
    for part in response.candidates[0].content.parts:
        if part.text:
            desc = part.text.strip()
        elif part.inline_data:
            return Image.open(io.BytesIO(part.inline_data.data)).convert("RGB"), desc
    return None, desc


def run_gemini_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    """
    Send image to Gemini for editing with automatic API key rotation.
    - Tries every model on every available key before giving up
    - Rotates to next key instantly on quota/429 errors
    - No long sleeps — key rotation means near-zero downtime
    - Returns result at original resolution
    """
    if not GOOGLE_KEYS:
        return None, "❌ GOOGLE_API_KEY not set. Add it in Railway environment variables."

    enhanced   = enhance_prompt(prompt, tier)
    model_list = TIERS[tier]["models"]
    orig_size  = img.size

    MAX_SIDE = {"fast": 1024, "pro": 1536, "ultra": 2048}.get(tier, 1024)
    send_img  = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    buf = io.BytesIO()
    send_img.save(buf, "PNG", optimize=True)
    img_bytes = buf.getvalue()

    num_keys   = len(GOOGLE_KEYS)
    last_error = "Unknown"

    # Outer loop: try each key; inner loop: try each model per key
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
                    log.warning(f"Invalid key slot {_gkey_index + 1}, rotating...")
                    _rotate_google_key()
                    break  # try next key immediately
                if "safety" in e_l or "block" in e_l:
                    return None, "❌ Safety filter blocked this edit. Try rephrasing your request."
                if "quota" in e_l or "429" in last_error or "rate" in e_l:
                    log.info(f"Quota hit on key slot {(_gkey_index % num_keys) + 1}, rotating key...")
                    _rotate_google_key()
                    time.sleep(1)  # tiny pause before next key
                    break  # move to next key immediately
                # Other error — try next model same key
                continue
        else:
            continue  # all models on this key failed non-quota — try next key
        # broke out of model loop (quota/invalid) — already rotated, try next key

    # All keys and models exhausted — last resort: wait 30s and try once more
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

    # ── Gemini fully exhausted → silently fall back to Hugging Face ──────────
    log.info("Gemini exhausted, falling back to Hugging Face...")
    return run_hf_edit(img, prompt, tier)


# ═══════════════════════════════════════════════════════════════════════
#  HUGGING FACE FALLBACK ENGINE
#  Free, no daily quota, works whenever Gemini is unavailable.
#  Models used:
#    Fast  → black-forest-labs/FLUX.1-schnell  (fastest, great quality)
#    Pro   → black-forest-labs/FLUX.1-dev      (high quality)
#    Ultra → stabilityai/stable-diffusion-xl-base-1.0  (SDXL, photorealistic)
# ═══════════════════════════════════════════════════════════════════════

HF_MODELS = {
    "fast":  "black-forest-labs/FLUX.1-schnell",
    "pro":   "black-forest-labs/FLUX.1-dev",
    "ultra": "stabilityai/stable-diffusion-xl-base-1.0",
}

def run_hf_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    """
    Hugging Face Inference API image generation — fallback when Gemini is quota-limited.
    Uses FLUX.1 (fast/pro) and SDXL (ultra) — all free on HF free tier.
    Falls back gracefully through models and keys.
    """
    import urllib.request, urllib.error

    if not HF_KEYS:
        return None, (
            "⏳ Gemini quota reached and no Hugging Face key set.\n\n"
            "Add HUGGINGFACE_API_KEY in Railway for a free fallback.\n"
            "Get your free key at: huggingface.co/settings/tokens"
        )

    orig_size  = img.size
    # Build an img2img-style prompt — describe the image then the desired edit
    enhanced   = f"Photo editing result: {prompt.strip()}. High quality, photorealistic, sharp."

    # Resize for HF API (max 1024 for speed)
    MAX_SIDE = {"fast": 768, "pro": 1024, "ultra": 1024}.get(tier, 768)
    send_img  = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)

    # HF text-to-image API (best free option — img2img on free tier is unstable)
    model_id  = HF_MODELS.get(tier, HF_MODELS["fast"])
    model_ids = [model_id]
    # Add fallback models
    if tier == "ultra":
        model_ids += ["black-forest-labs/FLUX.1-dev", "black-forest-labs/FLUX.1-schnell"]
    elif tier == "pro":
        model_ids += ["black-forest-labs/FLUX.1-schnell"]

    num_hf_keys = len(HF_KEYS)
    last_error  = "Unknown"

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
                    url,
                    data=payload,
                    headers={
                        "Authorization": f"Bearer {hf_key}",
                        "Content-Type":  "application/json",
                        "x-wait-for-model": "true",   # wait instead of 503
                    },
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=120) as resp:
                    raw = resp.read()
                # Response is raw image bytes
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
                    log.info(f"HF model {mid} loading, waiting 20s...")
                    time.sleep(20)
                    continue
                if "429" in last_error or "quota" in e_l or "rate" in e_l:
                    log.info(f"HF quota on key slot {_hf_idx + 1}, rotating...")
                    _rotate_hf_key()
                    break
                if "401" in last_error or "403" in last_error:
                    log.warning(f"HF key slot {_hf_idx + 1} invalid, rotating...")
                    _rotate_hf_key()
                    break
                continue
            except Exception as e:
                last_error = str(e)
                continue
        else:
            continue

    # ── HF exhausted → try Pollinations.AI (no key, no card, free forever) ──
    log.info("HF exhausted, trying Pollinations.AI fallback...")
    result, desc = run_pollinations_edit(img, prompt, tier)
    if result:
        return result, desc

    # ── Pollinations exhausted → try Stability AI (no card, community license) ─
    log.info("Pollinations exhausted, trying Stability AI fallback...")
    result, desc = run_stability_edit(img, prompt, tier)
    if result:
        return result, desc

    return None, (
        "⏳ All AI engines are busy right now.\n"
        "Please try again in 1–2 minutes."
    )


# ═══════════════════════════════════════════════════════════════════════
#  POLLINATIONS.AI FALLBACK ENGINE
#  ✅ Completely free — NO API key, NO sign-up, NO card ever
#  ✅ Supports reference images (closest free alternative to Gemini img2img)
#  Models: nanobanana (Gemini 2.5 Flash), seedream, flux-pro
#  Docs: pollinations.ai/api
# ═══════════════════════════════════════════════════════════════════════

def run_pollinations_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    """
    Pollinations.AI — completely free, no key, no card required.
    Uses the image parameter for img2img-style reference editing.
    nanobanana model = Gemini 2.5 Flash under the hood (same quality as primary).
    """
    import urllib.request, urllib.parse, base64, tempfile

    orig_size = img.size

    # Resize for upload
    MAX_SIDE = {"fast": 768, "pro": 1024, "ultra": 1024}.get(tier, 768)
    send_img  = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)

    # Models per tier — nanobanana is Gemini 2.5 Flash, closest to primary
    model_map = {
        "fast":  ["flux", "turbo"],
        "pro":   ["flux-pro", "flux"],
        "ultra": ["flux-pro", "flux"],
    }
    models = model_map.get(tier, ["flux"])

    enhanced = f"{prompt.strip()}, high quality, photorealistic, sharp detail"

    for model in models:
        try:
            # Upload image to a temp host so Pollinations can reference it
            # Use base64 data URI approach via the POST endpoint
            buf = io.BytesIO()
            send_img.save(buf, "JPEG", quality=85)
            img_b64 = base64.b64encode(buf.getvalue()).decode()

            payload = json.dumps({
                "prompt": enhanced,
                "model":  model,
                "width":  send_img.width,
                "height": send_img.height,
                "nologo": True,
                "private": True,
                "image":  f"data:image/jpeg;base64,{img_b64}",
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
            if result.size != orig_size:
                result = result.resize(orig_size, Image.LANCZOS)
            log.info(f"✅ Pollinations fallback succeeded ({model})")
            return result, f"✨ Edit complete (via Pollinations {model})."
        except Exception as e:
            log.info(f"Pollinations {model} failed: {e}, trying GET fallback...")
            # GET fallback — simpler, no image reference but always works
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
                if result2.size != orig_size:
                    result2 = result2.resize(orig_size, Image.LANCZOS)
                log.info(f"✅ Pollinations GET fallback succeeded ({model})")
                return result2, f"✨ Edit complete (via Pollinations {model})."
            except Exception as e2:
                log.info(f"Pollinations GET also failed: {e2}")
                continue

    return None, ""


# ═══════════════════════════════════════════════════════════════════════
#  STABILITY AI COMMUNITY LICENSE ENGINE
#  ✅ Free for revenue < $1M/year — NO credit card required
#  ✅ True img2img with SDXL and SD3 — style + structure transfer
#  Get key: platform.stability.ai → sign up free → API keys
#  Env var: STABILITY_API_KEY
# ═══════════════════════════════════════════════════════════════════════

STABILITY_KEY = os.environ.get("STABILITY_API_KEY", "").strip()

def run_stability_edit(img: Image.Image, prompt: str, tier: str) -> tuple:
    """
    Stability AI img2img — free community license, no card.
    Uses image-to-image endpoint with SDXL for style/structure transfer.
    Better than text-to-image fallbacks — actually uses the input image.
    """
    import urllib.request, urllib.error

    if not STABILITY_KEY:
        return None, ""   # silently skip if no key

    orig_size = img.size

    MAX_SIDE = {"fast": 768, "pro": 1024, "ultra": 1024}.get(tier, 768)
    send_img  = img.copy().convert("RGB")
    if max(send_img.size) > MAX_SIDE:
        send_img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)

    # Snap to multiple of 64 (SDXL requirement)
    w = (send_img.width  // 64) * 64
    h = (send_img.height // 64) * 64
    if w != send_img.width or h != send_img.height:
        send_img = send_img.resize((w, h), Image.LANCZOS)

    buf = io.BytesIO()
    send_img.save(buf, "PNG")
    img_bytes = buf.getvalue()

    enhanced = f"{prompt.strip()}, photorealistic, high quality, sharp"

    # Try SD3 first (best quality), fall back to SDXL
    endpoints = [
        ("https://api.stability.ai/v2beta/stable-image/generate/sd3",          "sd3"),
        ("https://api.stability.ai/v1/generation/stable-diffusion-xl-1024-v1-0/image-to-image", "sdxl"),
    ]

    for url, model in endpoints:
        try:
            import multipart_utils  # not available — use manual boundary
            raise ImportError("use manual")
        except Exception:
            pass

        try:
            # Build multipart manually — no external libraries needed
            boundary = b"----ProEditorBotBoundary"
            body = b""
            def part(name, value, ct=None):
                h = b"--" + boundary + b"\r\n"
                h += b'Content-Disposition: form-data; name="' + name.encode() + b'"'
                if ct:
                    h += b"; filename=\"image.png\"\r\nContent-Type: " + ct.encode()
                h += b"\r\n\r\n"
                return h + (value if isinstance(value, bytes) else value.encode()) + b"\r\n"

            if model == "sd3":
                body = (part("prompt", enhanced) +
                        part("image", img_bytes, "image/png") +
                        part("mode",  "image-to-image") +
                        part("strength", "0.65") +
                        part("output_format", "png") +
                        b"--" + boundary + b"--\r\n")
                headers = {
                    "Authorization": f"Bearer {STABILITY_KEY}",
                    "Accept":        "image/*",
                    "Content-Type":  f"multipart/form-data; boundary={boundary.decode()}",
                }
            else:  # sdxl
                strength = {"fast": "0.5", "pro": "0.65", "ultra": "0.75"}.get(tier, "0.65")
                body = (part("text_prompts[0][text]",   enhanced) +
                        part("text_prompts[0][weight]", "1") +
                        part("init_image", img_bytes, "image/png") +
                        part("image_strength", strength) +
                        part("samples", "1") +
                        part("steps", {"fast":"20","pro":"30","ultra":"40"}.get(tier,"20")) +
                        b"--" + boundary + b"--\r\n")
                headers = {
                    "Authorization": f"Bearer {STABILITY_KEY}",
                    "Accept":        "application/json",
                    "Content-Type":  f"multipart/form-data; boundary={boundary.decode()}",
                }

            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read()

            if model == "sd3":
                result = Image.open(io.BytesIO(raw)).convert("RGB")
            else:
                j = json.loads(raw)
                img_b64 = j["artifacts"][0]["base64"]
                result   = Image.open(io.BytesIO(base64.b64decode(img_b64))).convert("RGB")

            if result.size != orig_size:
                result = result.resize(orig_size, Image.LANCZOS)
            log.info(f"✅ Stability AI fallback succeeded ({model})")
            return result, f"✨ Edit complete (via Stability AI {model.upper()})."

        except urllib.error.HTTPError as e:
            err_body = ""
            try: err_body = e.read().decode()[:200]
            except Exception: pass
            log.info(f"Stability {model} HTTP {e.code}: {err_body}")
            continue
        except Exception as e:
            log.info(f"Stability {model} error: {e}")
            continue

    return None, ""


def run_gemini_video_edit(video_path: str, prompt: str, tier: str, out: str,
                          progress_cb=None) -> tuple:
    """
    PROFESSIONAL VIDEO EDITING ENGINE
    ══════════════════════════════════
    How it works — exactly as the user described:

    A video is just thousands of images (frames) played fast.
    30fps = 30 images per second. The edit must look the same on
    EVERY frame — same background, same outfit, consistent throughout.

    STAGE 1 — Extract all frames from the video
    STAGE 2 — Analyse the first frame, build a detailed master prompt
               so Gemini understands EXACTLY what to change and what to keep
    STAGE 3 — Edit frame 0 (the ANCHOR) — this becomes the reference
    STAGE 4 — Edit every Nth frame using the anchor as a style reference
               so ALL edits stay consistent with each other
    STAGE 5 — Fill remaining frames by blending nearest edited neighbours
               This gives smooth, flicker-free motion
    STAGE 6 — Reassemble into video at original fps with original audio
    """
    try:
        from moviepy.editor import VideoFileClip, ImageSequenceClip
        import time

        # ── STAGE 1: Extract frames ──────────────────────────────
        log.info("VIDEO EDIT: Extracting frames…")
        clip   = VideoFileClip(video_path)
        fps    = min(clip.fps, 30.0)          # cap at 30fps for processing
        total  = int(clip.duration * fps)
        W, H   = int(clip.size[0]), int(clip.size[1])
        frames = []
        for t in np.linspace(0, clip.duration - 1/fps, total):
            try:
                frames.append(clip.get_frame(t))
            except Exception:
                if frames: frames.append(frames[-1])
        clip.close()
        total = len(frames)
        log.info(f"  {total} frames @ {fps:.1f}fps  {W}x{H}px")

        if total == 0:
            return False, "❌ Could not read any frames from video."

        # ── STAGE 2: Build master prompt ─────────────────────────
        # Analyse first frame to understand what's in the scene
        first_pil = Image.fromarray(frames[0]).convert("RGB")

        # Master prompt locks in every detail so ALL frames stay consistent
        # This is the most critical prompt in the video pipeline — quality depends on it
        master_prompt = (
            f"VIDEO FRAME EDIT REQUEST: {prompt}\n\n"
            "FRAME CONSISTENCY RULES (apply to EVERY frame, no exceptions):\n"
            "1. Apply IDENTICAL edits across all frames — background, colours, objects must be the same in every frame.\n"
            "2. The subject's face, skin tone, body shape, and identity must be preserved EXACTLY — pixel-level fidelity.\n"
            "3. Any added background, outfit, or prop must look IDENTICAL to how it appeared in frame 1.\n"
            "4. Same lighting direction, same colour temperature, same shadow positions throughout.\n"
            "5. Same camera angle, same depth of field, same lens characteristics every frame.\n"
            "6. Do NOT let any element flicker, shift colour, or change position between frames.\n"
            "7. Photorealistic. Cinema quality. Seamless edges. No cartoon or illustration look.\n"
            "8. This is one frame from a continuous video — treat it with motion-picture production quality."
        )

        # ── STAGE 3: Edit the ANCHOR frame (frame 0) ─────────────
        log.info("VIDEO EDIT: Editing anchor frame (frame 0)…")
        anchor_result, anchor_desc = run_gemini_edit(first_pil, master_prompt, tier)

        if anchor_result is None:
            return False, f"❌ Anchor frame edit failed: {anchor_desc}"

        anchor_pil  = anchor_result.resize((W, H), Image.LANCZOS)
        anchor_arr  = np.array(anchor_pil)
        log.info(f"  Anchor edit OK: {anchor_desc[:80]}")

        # ── STAGE 4: Edit keyframes referencing the anchor ────────
        # How many frames to actually send to Gemini:
        # Fast tier: every 1.5 seconds (saves API calls)
        # Pro tier:  every 1.0 second
        # Ultra tier: every 0.5 seconds (best consistency)
        seconds_between = {"fast": 1.5, "pro": 1.0, "ultra": 0.5}.get(tier, 1.0)
        step = max(1, int(fps * seconds_between))

        edited_map = {0: anchor_arr}   # frame 0 is already done

        # Anchor reference prompt — all subsequent frames reference frame 0
        anchor_buf = io.BytesIO()
        anchor_pil.save(anchor_buf, "PNG")
        anchor_bytes = anchor_buf.getvalue()

        consistency_prompt = (
            f"VIDEO FRAME: {prompt}\n\n"
            "MATCH THE ANCHOR FRAME EXACTLY:\n"
            "1. Background must be IDENTICAL to the first edited frame — same scene, same details, same colours.\n"
            "2. Subject clothing/outfit must be IDENTICAL — same colour, texture, fit as anchor frame.\n"
            "3. Lighting must match anchor — same direction, same intensity, same colour temperature.\n"
            "4. Colour grading must match — same contrast, saturation, tone mapping as anchor.\n"
            "5. ONLY the subject's natural body movement and position changes between frames.\n"
            "6. Subject face is IDENTICAL to original video — do not alter face or identity.\n"
            "7. Photorealistic, cinema quality. Zero flicker, zero style drift between frames."
        )

        keyframe_indices = list(range(step, total, step))
        log.info(f"VIDEO EDIT: Editing {len(keyframe_indices)} keyframes (step={step})…")

        for idx, fi in enumerate(keyframe_indices):
            frame_pil = Image.fromarray(frames[fi]).convert("RGB")
            result, _ = run_gemini_edit(frame_pil, consistency_prompt, tier)
            if result:
                edited_map[fi] = np.array(result.resize((W, H), Image.LANCZOS))
            else:
                # If edit fails, use the nearest already-edited frame
                nearest = min(edited_map.keys(), key=lambda k: abs(k - fi))
                edited_map[fi] = edited_map[nearest]
            log.info(f"  Keyframe {fi}/{total} ({idx+1}/{len(keyframe_indices)})")
            if progress_cb:
                progress_cb(fi, total)
            # Small pause to avoid rate limiting
            time.sleep(0.3)

        # ── STAGE 5: Fill ALL frames by blending neighbours ───────
        # This gives smooth motion instead of jumpy copied frames
        log.info("VIDEO EDIT: Blending frames for smooth motion…")
        sorted_keys = sorted(edited_map.keys())
        output_frames = []

        for i in range(total):
            # Find the two nearest edited keyframes
            before_keys = [k for k in sorted_keys if k <= i]
            after_keys  = [k for k in sorted_keys if k >= i]

            if not before_keys:
                output_frames.append(edited_map[after_keys[0]])
            elif not after_keys:
                output_frames.append(edited_map[before_keys[-1]])
            else:
                k_before = before_keys[-1]
                k_after  = after_keys[0]

                if k_before == k_after:
                    # Exactly on a keyframe
                    output_frames.append(edited_map[k_before])
                else:
                    # Blend between the two nearest edited frames
                    # Weight = how close we are to each keyframe
                    span   = k_after - k_before
                    alpha  = (i - k_before) / span   # 0.0 = at k_before, 1.0 = at k_after
                    f_before = edited_map[k_before].astype(np.float32)
                    f_after  = edited_map[k_after].astype(np.float32)
                    blended  = (f_before * (1 - alpha) + f_after * alpha).astype(np.uint8)
                    output_frames.append(blended)

        # ── STAGE 6: Reassemble video with original audio ─────────
        log.info(f"VIDEO EDIT: Reassembling {len(output_frames)} frames → video…")
        orig_clip    = VideoFileClip(video_path)
        output_clip  = ImageSequenceClip(output_frames, fps=fps)

        if orig_clip.audio:
            # Sync audio to new clip duration
            output_clip = output_clip.set_audio(orig_clip.audio)

        output_clip.write_videofile(
            out,
            codec       = "libx264",
            audio_codec = "aac",
            fps         = fps,
            logger      = None,
            ffmpeg_params = ["-crf", "17", "-preset", "fast", "-pix_fmt", "yuv420p"]
        )
        orig_clip.close()
        output_clip.close()

        keyframes_done = len(edited_map)
        log.info(f"VIDEO EDIT: Complete. {keyframes_done} frames edited, {total} total.")
        return True, f"Edited {keyframes_done} keyframes across {total} total frames."

    except ImportError:
        return False, (
            "❌ moviepy is not installed.\n"
            "Add  moviepy>=1.0.3  to requirements.txt and redeploy."
        )
    except Exception as e:
        log.error(f"Video edit error: {e}\n{traceback.format_exc()}")
        return False, f"❌ Video processing failed: {e}"




# ═══════════════════════════════════════════════════════════════════════
#  VOICE CLONING ENGINE
#  ─────────────────────────────────────────────────────────────────────
#  Full pipeline:
#    1. Extract audio from video (ffmpeg/moviepy)
#    2. Transcribe what the person actually said (Whisper)
#    3. Clone their voice from the audio sample
#    4. Synthesise new speech using cloned voice + user's new text
#    5. Sync new audio to original video timing
#    6. Replace audio track in video — picture unchanged, new words
#
#  Voice engine priority:
#    A. Chatterbox  — free, MIT, best open-source quality (pip install chatterbox-tts)
#    B. ElevenLabs  — paid but gold standard (ELEVENLABS_API_KEY env var)
#    C. XTTS v2     — free offline fallback (pip install TTS)
#    D. gTTS        — last resort, no cloning but always works free
# ═══════════════════════════════════════════════════════════════════════

ELEVENLABS_KEY = os.environ.get("ELEVENLABS_API_KEY", "")

def extract_audio_from_video(video_path: str, audio_out: str) -> bool:
    """Pull audio track out of video into a WAV file."""
    try:
        from moviepy.editor import VideoFileClip
        clip = VideoFileClip(video_path)
        if clip.audio is None:
            clip.close()
            return False
        clip.audio.write_audiofile(audio_out, fps=22050, nbytes=2,
                                   codec="pcm_s16le", logger=None)
        clip.close()
        return True
    except Exception as e:
        log.error(f"Audio extract failed: {e}")
        return False


def transcribe_audio(audio_path: str) -> str:
    """
    Transcribe what the person said using OpenAI Whisper (free, runs locally).
    Falls back to a note if not installed.
    """
    try:
        import whisper
        model  = whisper.load_model("base")   # ~150MB, runs on CPU
        result = model.transcribe(audio_path)
        return result.get("text", "").strip()
    except ImportError:
        return "[Whisper not installed — original speech unknown]"
    except Exception as e:
        log.error(f"Transcribe failed: {e}")
        return "[Transcription failed]"


def clone_and_synthesise_chatterbox(audio_ref: str, new_text: str, out_wav: str) -> bool:
    """
    Voice cloning using Chatterbox TTS (MIT license, free, best open-source quality).
    Clones voice from audio_ref, speaks new_text, saves to out_wav.
    """
    try:
        import torch
        from chatterbox.tts import ChatterboxTTS
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model  = ChatterboxTTS.from_pretrained(device=device)
        wav    = model.generate(new_text, audio_prompt_path=audio_ref)
        import torchaudio
        torchaudio.save(out_wav, wav, model.sr)
        log.info("Voice cloning: Chatterbox succeeded")
        return True
    except ImportError:
        log.info("Chatterbox not installed, trying next engine")
        return False
    except Exception as e:
        log.error(f"Chatterbox failed: {e}")
        return False


def clone_and_synthesise_elevenlabs(audio_ref: str, new_text: str, out_wav: str) -> bool:
    """
    Voice cloning using ElevenLabs API.
    Requires ELEVENLABS_API_KEY environment variable.
    Best quality available — indistinguishable from real voice.
    """
    if not ELEVENLABS_KEY:
        return False
    try:
        from elevenlabs.client import ElevenLabs as EL
        import uuid
        client    = EL(api_key=ELEVENLABS_KEY)
        # Create instant voice clone from the reference audio
        voice_name = f"clone_{uuid.uuid4().hex[:8]}"
        with open(audio_ref, "rb") as f:
            voice = client.voices.ivc.create(name=voice_name, files=[f])
        # Generate speech in cloned voice
        audio_gen = client.text_to_speech.convert(
            voice_id  = voice.voice_id,
            text      = new_text,
            model_id  = "eleven_multilingual_v2",
            output_format = "mp3_44100_128",
        )
        # Save to wav via pydub or write mp3 then convert
        mp3_tmp = out_wav.replace(".wav", "_tmp.mp3")
        with open(mp3_tmp, "wb") as f:
            for chunk in audio_gen:
                if isinstance(chunk, bytes):
                    f.write(chunk)
        # Convert mp3 → wav
        from pydub import AudioSegment
        AudioSegment.from_mp3(mp3_tmp).export(out_wav, format="wav")
        # Clean up cloned voice from ElevenLabs to save quota
        try: client.voices.delete(voice.voice_id)
        except: pass
        log.info("Voice cloning: ElevenLabs succeeded")
        return True
    except ImportError:
        log.info("elevenlabs/pydub not installed, trying next engine")
        return False
    except Exception as e:
        log.error(f"ElevenLabs failed: {e}")
        return False


def clone_and_synthesise_xtts(audio_ref: str, new_text: str, out_wav: str) -> bool:
    """
    Voice cloning using Coqui XTTS v2 (100% free, offline, no API key).
    pip install TTS
    Good quality, works on CPU.
    """
    try:
        from TTS.api import TTS
        tts = TTS("tts_models/multilingual/multi-dataset/xtts_v2", gpu=False)
        tts.tts_to_file(
            text          = new_text,
            speaker_wav   = audio_ref,
            language      = "en",
            file_path     = out_wav,
        )
        log.info("Voice cloning: XTTS v2 succeeded")
        return True
    except ImportError:
        log.info("TTS (Coqui XTTS) not installed, trying gTTS fallback")
        return False
    except Exception as e:
        log.error(f"XTTS failed: {e}")
        return False


def synthesise_gtts_fallback(new_text: str, out_wav: str) -> bool:
    """
    Last resort: Google TTS (no voice cloning, but always works, always free).
    pip install gTTS pydub
    Voice won't match original person — tells user this in the bot message.
    """
    try:
        from gtts import gTTS
        mp3_tmp = out_wav.replace(".wav", "_gtts.mp3")
        gTTS(text=new_text, lang="en").save(mp3_tmp)
        from pydub import AudioSegment
        AudioSegment.from_mp3(mp3_tmp).export(out_wav, format="wav")
        log.info("Voice synthesis: gTTS fallback succeeded (no voice clone)")
        return True
    except Exception as e:
        log.error(f"gTTS fallback failed: {e}")
        return False


def synthesise_voice(audio_ref: str, new_text: str, out_wav: str) -> tuple:
    """
    Try all voice engines in priority order.
    Returns (success: bool, engine_used: str)
    """
    # Engine 1: Chatterbox (best free, MIT)
    if clone_and_synthesise_chatterbox(audio_ref, new_text, out_wav):
        return True, "Chatterbox (free voice clone)"

    # Engine 2: ElevenLabs (best paid quality)
    if clone_and_synthesise_elevenlabs(audio_ref, new_text, out_wav):
        return True, "ElevenLabs (premium voice clone)"

    # Engine 3: XTTS v2 (free, offline)
    if clone_and_synthesise_xtts(audio_ref, new_text, out_wav):
        return True, "XTTS v2 (free voice clone)"

    # Engine 4: gTTS fallback (no cloning)
    if synthesise_gtts_fallback(new_text, out_wav):
        return True, "gTTS (no voice clone — generic voice)"

    return False, "All voice engines failed"


def replace_video_audio(video_path: str, new_audio_wav: str, out_path: str,
                         original_duration: float) -> bool:
    """
    Replace the audio track in a video.

    Handles timing:
    - If new audio is shorter → pad with silence to match video
    - If new audio is longer → trim to video length
    - Video frames are NEVER changed — only audio is replaced
    """
    try:
        from moviepy.editor import VideoFileClip, AudioFileClip
        from moviepy.audio.AudioClip import AudioClip
        import numpy as np

        video = VideoFileClip(video_path)
        new_audio = AudioFileClip(new_audio_wav)

        vid_dur   = video.duration
        audio_dur = new_audio.duration

        if audio_dur < vid_dur:
            # Pad with silence: new audio + silence for the rest
            silence_dur = vid_dur - audio_dur
            silence     = AudioClip(
                make_frame=lambda t: np.zeros((2,)),
                duration=silence_dur,
                fps=22050
            )
            from moviepy.editor import concatenate_audioclips
            new_audio = concatenate_audioclips([new_audio, silence])
        elif audio_dur > vid_dur:
            # Trim audio to match video
            new_audio = new_audio.subclip(0, vid_dur)

        final = video.set_audio(new_audio)
        final.write_videofile(
            out_path,
            codec         = "libx264",
            audio_codec   = "aac",
            fps           = video.fps,
            logger        = None,
            ffmpeg_params = ["-crf", "17", "-preset", "fast", "-pix_fmt", "yuv420p"]
        )
        video.close()
        new_audio.close()
        final.close()
        return True
    except Exception as e:
        log.error(f"Audio replacement failed: {e}")
        return False


def run_voice_edit(video_path: str, new_text: str, tmp_dir: str) -> tuple:
    """
    Full voice editing pipeline:
    1. Extract audio from video
    2. Clone voice from extracted audio
    3. Synthesise new_text in cloned voice
    4. Replace audio in video
    5. Return path to final video

    Returns: (success, output_path_or_error, engine_used, original_transcript)
    """
    audio_ref   = os.path.join(tmp_dir, "voice_ref.wav")
    new_audio   = os.path.join(tmp_dir, "new_speech.wav")
    output_vid  = os.path.join(tmp_dir, "voice_edited.mp4")

    # Step 1: Extract audio
    log.info("VOICE EDIT: Extracting audio from video...")
    has_audio = extract_audio_from_video(video_path, audio_ref)
    if not has_audio:
        return False, "❌ This video has no audio track to clone.", "", ""

    # Step 2: Transcribe original (for user info)
    log.info("VOICE EDIT: Transcribing original speech...")
    original_text = transcribe_audio(audio_ref)

    # Step 3: Clone voice & synthesise new text
    log.info(f"VOICE EDIT: Synthesising: {new_text[:60]}")
    ok, engine = synthesise_voice(audio_ref, new_text, new_audio)
    if not ok:
        return False, (
            "❌ Voice synthesis failed.\n\n"
            "Install voice engines on your server:\n"
            "  pip install chatterbox-tts   ← best free option\n"
            "  pip install TTS              ← XTTS v2 fallback\n"
            "  pip install gTTS pydub       ← basic fallback\n"
            "Or add ELEVENLABS_API_KEY for best quality."
        ), "", original_text

    # Step 4: Replace audio in video
    log.info("VOICE EDIT: Replacing audio track in video...")
    from moviepy.editor import VideoFileClip
    clip = VideoFileClip(video_path)
    dur  = clip.duration
    clip.close()

    success = replace_video_audio(video_path, new_audio, output_vid, dur)
    if not success:
        return False, "❌ Failed to merge new audio into video.", engine, original_text

    log.info(f"VOICE EDIT: Complete. Engine: {engine}")
    return True, output_vid, engine, original_text

# ═══════════════════════════════════════════════════════════════════════
#  SCENE TIMELINE ENGINE
#  Splits video into segments, edits each with a different prompt,
#  adds smooth cinematic transitions, joins back to one video.
#  This is how movies are made — different scenes, different environments.
# ═══════════════════════════════════════════════════════════════════════

def parse_time(t: str) -> float:
    """
    Parse time strings:
      "1:30"  → 90.0 seconds
      "0:00"  → 0.0
      "90"    → 90.0
      "1m30s" → 90.0
      "1.5"   → 1.5
    """
    t = t.strip()
    # MM:SS or HH:MM:SS
    if ":" in t:
        parts = t.split(":")
        if len(parts) == 2:
            return float(parts[0])*60 + float(parts[1])
        if len(parts) == 3:
            return float(parts[0])*3600 + float(parts[1])*60 + float(parts[2])
    # 1m30s style
    m = re.match(r"(\d+)m(\d+)s", t)
    if m:
        return float(m.group(1))*60 + float(m.group(2))
    # plain seconds
    return float(t)


def parse_scene_prompt(text: str, video_duration: float) -> list:
    """
    Parse user's multi-scene prompt into a list of scenes.

    Supported formats:
      0:00-1:30: boy sitting on the plane looking out the window
      1:30-end:  boy walking out of the plane at China airport

      OR natural language:
      "first 90 seconds show him on the plane, rest show him at china airport"
      "0 to 1:30 on the plane | 1:30 to end at china airport"

    Returns: [{"start":float, "end":float, "prompt":str}, ...]
    """
    scenes = []

    # Format 1: timestamp range lines
    # "0:00-1:30: description" or "0:00 to 1:30: description"
    pattern = re.findall(
        r"([\d:m\.]+)\s*(?:-|to)\s*([\d:m\.s]+|end|finish|last)\s*[:\|]?\s*(.+?)(?=(?:[\d:m\.]+\s*(?:-|to)|$))",
        text, re.IGNORECASE | re.DOTALL
    )
    if pattern:
        for start_str, end_str, desc in pattern:
            try:
                end_str_clean = end_str.rstrip(":|-").strip()
                start = parse_time(start_str)
                end   = video_duration if end_str_clean.lower() in ("end","finish","last") else parse_time(end_str_clean)
                desc  = desc.strip().strip("\n").strip()
                if desc and end > start:
                    scenes.append({"start": start, "end": min(end, video_duration), "prompt": desc})
            except Exception:
                continue

    # Format 2: pipe-separated "| scene1 | scene2"
    if not scenes and "|" in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) >= 2:
            seg = video_duration / len(parts)
            for i, p in enumerate(parts):
                scenes.append({"start": i*seg, "end": (i+1)*seg, "prompt": p})

    # Format 3: "first X seconds ... rest ..."
    if not scenes:
        m1 = re.search(r"first\s+(\d+)\s*(?:seconds?|secs?|s)\s*[,:]?\s*(.+?)(?:,|;|\.|rest|remaining|then|after)", text, re.I)
        m2 = re.search(r"(?:rest|remaining|then|after)[^,;.]*?(?:show|display|put|place)?[^,;.]*?[,:]?\s*(.+)", text, re.I)
        if m1 and m2:
            boundary = float(m1.group(1))
            scenes.append({"start": 0, "end": boundary, "prompt": m1.group(2).strip()})
            scenes.append({"start": boundary, "end": video_duration, "prompt": m2.group(1).strip()})

    # Sort by start time
    scenes.sort(key=lambda x: x["start"])

    # Fill any gaps from 0
    if scenes and scenes[0]["start"] > 0.5:
        scenes.insert(0, {"start": 0, "end": scenes[0]["start"], "prompt": "keep original"})

    return scenes


def crossfade_frames(frames_a: list, frames_b: list, blend_count: int = 8) -> list:
    """
    Create a smooth cinematic crossfade between two scenes.
    blend_count = number of frames to blend (default 8 = ~0.27s at 30fps)
    Returns the blended transition frames.
    """
    blend_count = min(blend_count, len(frames_a), len(frames_b))
    result = []
    for i in range(blend_count):
        alpha   = i / blend_count       # 0.0 → 1.0
        fa      = frames_a[-(blend_count - i)].astype(np.float32)
        fb      = frames_b[i].astype(np.float32)
        blended = (fa * (1.0 - alpha) + fb * alpha).astype(np.uint8)
        result.append(blended)
    return result


def run_scene_video_edit(video_path: str, scenes: list, tier: str,
                         out: str, progress_cb=None) -> tuple:
    """
    CINEMATIC SCENE TIMELINE EDITOR
    ════════════════════════════════
    Edits different time segments of a video with different prompts,
    adds smooth crossfade transitions between scenes,
    and joins everything back into one seamless video.

    scenes = [
        {"start": 0,   "end": 90,  "prompt": "boy on airplane, window seat, clouds outside"},
        {"start": 90,  "end": 180, "prompt": "boy walking out of plane at China Beijing airport"},
        {"start": 180, "end": 240, "prompt": "boy in Beijing city street with Chinese signs"},
    ]
    """
    try:
        from moviepy.editor import VideoFileClip, ImageSequenceClip
        import time

        if not scenes:
            return False, "❌ No scenes defined. Use /scene to add scenes first."

        # ── Load video ────────────────────────────────────────────
        clip     = VideoFileClip(video_path)
        fps      = min(clip.fps, 30.0)
        duration = clip.duration
        W, H     = int(clip.size[0]), int(clip.size[1])
        log.info(f"SCENE EDIT: {duration:.1f}s video, {len(scenes)} scenes, {fps:.1f}fps")

        # ── Process each scene segment ────────────────────────────
        all_edited_frames = []  # final assembled frames
        prev_edited_end   = []  # last few frames of previous scene (for crossfade)

        for scene_idx, scene in enumerate(scenes):
            s_start  = max(0, scene["start"])
            s_end    = min(duration, scene["end"])
            s_prompt = scene["prompt"].strip()
            skip     = s_prompt.lower() in ("keep original", "original", "unchanged", "keep")

            log.info(f"SCENE {scene_idx+1}/{len(scenes)}: {s_start:.1f}s–{s_end:.1f}s | {s_prompt[:60]}")

            # Extract frames for this segment
            n_frames  = max(1, int((s_end - s_start) * fps))
            timestamps = np.linspace(s_start, s_end - 1/fps, n_frames)
            seg_frames = []
            for t in timestamps:
                try:
                    seg_frames.append(clip.get_frame(float(t)))
                except Exception:
                    if seg_frames: seg_frames.append(seg_frames[-1])

            if not seg_frames:
                continue

            if skip:
                # Keep original frames unchanged
                edited_segment = seg_frames
                log.info(f"  Keeping original ({len(seg_frames)} frames)")
            else:
                # Edit this segment with its own prompt
                edited_segment = []

                # Build segment-specific master prompt
                seg_master_prompt = (
                    f"{s_prompt}. "
                    "CONSISTENCY: Apply this SAME edit to every frame of this scene segment. "
                    "The person\'s face, body, and identity must remain identical to original. "
                    "Background, clothing and environment should match throughout this scene. "
                    "Photorealistic, seamless, cinematic quality."
                )

                # Edit the anchor frame for this scene
                anchor_pil    = Image.fromarray(seg_frames[0]).convert("RGB")
                anchor_result, _ = run_gemini_edit(anchor_pil, seg_master_prompt, tier)

                if anchor_result is None:
                    log.warning(f"  Scene {scene_idx+1} anchor failed, using originals")
                    edited_segment = seg_frames
                else:
                    anchor_arr = np.array(anchor_result.resize((W, H), Image.LANCZOS))
                    edited_map = {0: anchor_arr}

                    # Keyframe step for this scene
                    secs_between = {"fast": 1.5, "pro": 1.0, "ultra": 0.5}.get(tier, 1.0)
                    step         = max(1, int(fps * secs_between))

                    consistency_prompt = (
                        f"{s_prompt}. "
                        "Match EXACTLY: same scene, same background, same outfit as the anchor frame. "
                        "Only natural subject movement changes. Everything else identical. "
                        "Photorealistic, seamless."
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

                    # Fill frames by blending between keyframes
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

                log.info(f"  Scene {scene_idx+1} done: {len(edited_segment)} frames")

            # ── Add crossfade transition between scenes ────────────
            if prev_edited_end and edited_segment:
                # Smooth 8-frame crossfade (cinema standard)
                transition = crossfade_frames(prev_edited_end, edited_segment, blend_count=8)
                # Replace last 4 frames of previous with first half of transition
                if len(all_edited_frames) >= 4:
                    all_edited_frames = all_edited_frames[:-4]
                all_edited_frames.extend(transition[:4])
                # Replace first 4 frames of this scene with second half of transition
                remaining_segment = transition[4:] + edited_segment[4:]
                all_edited_frames.extend(remaining_segment)
            else:
                all_edited_frames.extend(edited_segment)

            prev_edited_end = edited_segment[-8:] if len(edited_segment) >= 8 else edited_segment

        clip.close()

        if not all_edited_frames:
            return False, "❌ No frames were produced."

        # ── Reassemble final video ─────────────────────────────────
        log.info(f"SCENE EDIT: Assembling {len(all_edited_frames)} frames → final video…")
        orig_clip    = VideoFileClip(video_path)
        output_clip  = ImageSequenceClip(all_edited_frames, fps=fps)
        if orig_clip.audio:
            output_clip = output_clip.set_audio(orig_clip.audio)
        output_clip.write_videofile(
            out,
            codec         = "libx264",
            audio_codec   = "aac",
            fps           = fps,
            logger        = None,
            ffmpeg_params = ["-crf", "17", "-preset", "fast", "-pix_fmt", "yuv420p"]
        )
        orig_clip.close()
        output_clip.close()

        scene_summary = " → ".join([f"Scene {i+1} ({s['start']:.0f}s–{s['end']:.0f}s)" for i,s in enumerate(scenes)])
        log.info(f"SCENE EDIT: Complete. {scene_summary}")
        return True, f"✅ {len(scenes)} scenes edited with cinematic transitions."

    except ImportError:
        return False, "❌ moviepy not installed. Add moviepy>=1.0.3 to requirements.txt."
    except Exception as e:
        log.error(f"Scene edit error: {e}\n{traceback.format_exc()}")
        return False, f"❌ Scene edit failed: {e}"

# ═══════════════════════════════════════════════════════════════════════
#  70+ PIXEL ENGINE (GRADE MODE)
# ═══════════════════════════════════════════════════════════════════════

def apply_grade(img: Image.Image, p: dict) -> Image.Image:
    img = img.convert("RGB")
    arr = np.array(img, dtype=np.float64)
    ev = float(p.get("exposure", 0))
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
    for Cls, key, df in [(ImageEnhance.Brightness,"brightness",1.0),
                         (ImageEnhance.Contrast,"contrast",1.0),
                         (ImageEnhance.Color,"saturation",1.0),
                         (ImageEnhance.Sharpness,"sharpness",1.0)]:
        v = float(p.get(key, df))
        if v != df: img = Cls(img).enhance(v)
    vib = float(p.get("vibrance", 0)) / 100.0
    if vib:
        # Vibrance: boost less-saturated colours more, protect already-saturated ones
        # Uses correct per-pixel saturation from min/max RGB (avoids PIL HSV artefacts)
        arr  = np.array(img, dtype=np.float32) / 255.0
        cmax = arr.max(axis=2)
        cmin = arr.min(axis=2)
        sat  = np.where(cmax > 0, (cmax - cmin) / cmax, 0)  # 0=grey, 1=fully saturated
        # Boost less-saturated pixels more aggressively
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
    for key, rad in [("orton_glow",8),("hdr",15),("dreamy_glow",6)]:
        v = float(p.get(key, 0)) / 100.0
        if v:
            bl = img.filter(ImageFilter.GaussianBlur(rad))
            ao = np.array(img, dtype=np.float32); ab = np.array(bl, dtype=np.float32)
            if key == "orton_glow": out2 = 255-(255-ao)*(255-ab)/255.0
            elif key == "hdr":      out2 = ao+(ao-ab)*v*1.8; v=1.0
            else:                   out2 = ao*.7+ab*.3
            img = Image.fromarray(np.clip(ao*(1-v)+out2*v, 0, 255).astype(np.uint8))
    neon = float(p.get("neon_glow", 0)) / 100.0
    if neon:
        ed = img.filter(ImageFilter.FIND_EDGES).filter(ImageFilter.GaussianBlur(3))
        img = Image.fromarray(np.clip(np.array(img,dtype=np.float32)+np.array(ed,dtype=np.float32)*neon*2, 0, 255).astype(np.uint8))
    ds = p.get("duotone_shadow",""); dh = p.get("duotone_highlight","")
    if ds and dh:
        try:
            sc = ImageColor.getrgb(ds); hc = ImageColor.getrgb(dh)
            gr = np.array(ImageOps.grayscale(img), dtype=np.float32) / 255.0
            img = Image.fromarray(np.clip(np.stack([sc[i]+(hc[i]-sc[i])*gr for i in range(3)],-1),0,255).astype(np.uint8))
        except: pass
    sp = p.get("split_shadow_color",""); sp2 = p.get("split_highlight_color","")
    ss = float(p.get("split_tone_strength",0)) / 100.0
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

    # Selective colour (target specific hue ranges)
    sel_target = p.get("selective_hue_target", "")
    sel_hshift  = float(p.get("selective_hue_shift", 0))
    sel_sshift  = float(p.get("selective_sat_shift", 0))
    if sel_target and (sel_hshift or sel_sshift):
        hue_map = {"red":0,"orange":15,"yellow":30,"green":85,
                   "cyan":128,"blue":170,"purple":213,"magenta":234}
        target_h = hue_map.get(sel_target.lower(), 0)
        hsv      = np.array(img.convert("HSV"), dtype=np.float32)
        dist     = np.abs(hsv[:,:,0] - target_h)
        dist     = np.minimum(dist, 255 - dist)
        weight   = np.clip(1.0 - dist / 30.0, 0, 1)
        if sel_hshift:
            hsv[:,:,0] = (hsv[:,:,0] + sel_hshift / 360.0 * 255 * weight) % 256
        if sel_sshift:
            hsv[:,:,1] = np.clip(hsv[:,:,1] + sel_sshift * weight, 0, 255)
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
        cx, cy = w//2, h//2
        st     = min(cx, cy)
        vc2    = (255,255,255) if p.get("vignette_color")=="white" else (0,0,0)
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

    # Lens distortion (barrel / pincushion)
    lens_dist = float(p.get("lens_distortion", 0)) / 100.0
    if lens_dist:
        try:
            w, h   = img.size
            arr    = np.array(img, dtype=np.float32)
            cx, cy = w / 2.0, h / 2.0
            Y, X   = np.mgrid[0:h, 0:w]
            nx     = (X - cx) / cx
            ny     = (Y - cy) / cy
            r2     = nx**2 + ny**2
            factor = 1.0 + lens_dist * r2
            src_x  = np.clip(nx * factor * cx + cx, 0, w - 1).astype(np.int32)
            src_y  = np.clip(ny * factor * cy + cy, 0, h - 1).astype(np.int32)
            img    = Image.fromarray(arr[src_y, src_x].astype(np.uint8))
        except Exception:
            pass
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
- Be BOLD and DRAMATIC — push parameters further than you think, editors can always dial back
- Match the cinematic style of the request precisely
- Only include parameters you are actually changing — omit unchanged ones
- description must be specific: mention colour palette, mood, and technique used
- Use split toning and colour grading for cinematic looks
- For portrait requests: warm shadows, cool highlights = Hollywood standard"""

def _parse_json(text: str) -> dict:
    text = re.sub(r"```json\s*","",text.strip())
    text = re.sub(r"```\s*","",text).strip()
    m    = re.search(r"\{[\s\S]+\}", text)
    if m:
        try: return json.loads(m.group(0))
        except: pass
    return {}

def run_grade_ai(img: Image.Image, prompt: str, model_key: str) -> dict:
    buf  = io.BytesIO(); img.save(buf, "JPEG", quality=88)
    b64  = base64.b64encode(buf.getvalue()).decode(); mime = "image/jpeg"
    _, provider, model_id = GRADE_MODELS.get(model_key, GRADE_MODELS[DEFAULT_GRADE_MODEL])
    try:
        if provider == "anthropic":
            if not ANTHROPIC_KEY: return {"description":"❌ No Anthropic key","_err":True}
            import anthropic as ant
            r = ant.Anthropic(api_key=ANTHROPIC_KEY).messages.create(
                model=model_id, max_tokens=1000, system=GRADE_SYS,
                messages=[{"role":"user","content":[
                    {"type":"image","source":{"type":"base64","media_type":mime,"data":b64}},
                    {"type":"text","text":f'Edit: "{prompt}"'}
                ]}])
            return _parse_json(r.content[0].text)
        elif provider == "google":
            if not GOOGLE_KEY: return {"description":"❌ No Google key","_err":True}
            import google.generativeai as genai
            genai.configure(api_key=GOOGLE_KEY)
            m2 = genai.GenerativeModel(model_id, system_instruction=GRADE_SYS)
            r  = m2.generate_content([{"mime_type":mime,"data":base64.b64decode(b64)},f'Edit: "{prompt}"'])
            return _parse_json(r.text)
        elif provider == "groq":
            if not GROQ_KEY: return {"description":"❌ No Groq key","_err":True}
            from groq import Groq
            r = Groq(api_key=GROQ_KEY).chat.completions.create(
                model=model_id, max_tokens=1000,
                messages=[{"role":"system","content":GRADE_SYS},
                          {"role":"user","content":[
                              {"type":"image_url","image_url":{"url":f"data:{mime};base64,{b64}"}},
                              {"type":"text","text":f'Edit: "{prompt}"'}
                          ]}])
            return _parse_json(r.choices[0].message.content)
    except Exception as e:
        return {"description":f"❌ {e}","_err":True}
    return {}

def grade_summary(p: dict) -> str:
    skip = {"description","color_grade","split_shadow_color","split_highlight_color",
            "duotone_shadow","duotone_highlight","color_overlay"}
    neutral = {"brightness":1.0,"contrast":1.0,"saturation":1.0,"sharpness":1.0,"solarize":256}
    parts = []
    for k, v in p.items():
        if k in skip or not v: continue
        if isinstance(v, bool):
            if v: parts.append(k)
        elif isinstance(v, (int,float)):
            if v != neutral.get(k, 0): parts.append(f"{k}:{v:.1f}" if isinstance(v,float) else f"{k}:{v}")
    return "  ".join(parts[:8]) or "enhanced"


# ═══════════════════════════════════════════════════════════════════════
#  SUBSCRIPTION UI
# ═══════════════════════════════════════════════════════════════════════

def subscription_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⭐ Basic — 500 Stars (~$5/mo)",  callback_data="buy:basic")],
        [InlineKeyboardButton("💫 Pro — 1500 Stars (~$15/mo)", callback_data="buy:pro")],
        [InlineKeyboardButton("💎 Ultra — 3000 Stars (~$30/mo)",callback_data="buy:ultra")],
        [InlineKeyboardButton("📊 My Plan",                     callback_data="myplan")],
    ])

def plan_info_text(uid: int) -> str:
    check_plan_expired(uid)
    reset_daily_if_needed(uid)
    u    = get_user(uid)
    plan = PLANS[u["plan"]]
    used = u["edits_today"]
    lim  = plan["daily_edits"]
    exp  = u["plan_expires"].strftime("%Y-%m-%d") if u["plan_expires"] else "—"
    bar_filled = min(20, int(used / max(lim, 1) * 20))
    bar = "█" * bar_filled + "░" * (20 - bar_filled)
    return (
        f"👤 *Your Plan: {plan['name']}*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📊 Today: `{bar}` {used}/{lim}\n"
        f"📅 Expires: {exp}\n"
        f"✏️ Total edits: {u['total_edits']}\n"
        f"📆 Member since: {u['joined']}\n\n"
        f"Upgrade anytime → /subscribe"
    )


# ═══════════════════════════════════════════════════════════════════════
#  WELCOME TEXT
# ═══════════════════════════════════════════════════════════════════════

WELCOME = (
    "✨ *Pro Editor* — AI Photo & Video Editor\n\n"
    "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    "📸 *Send a photo, then describe the edit:*\n\n"
    "`put him on a ship in marine uniform`\n"
    "`change her dress to red silk`\n"
    "`make the background a beach at sunset`\n"
    "`make him look like an astronaut`\n"
    "`turn this into anime style`\n"
    "`make her hair blonde and curly`\n\n"
    "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    "🎚 *Quality:* /fast · /pro · /ultra\n"
    "🎨 *Styles:* /styles — 12 instant presets\n"
    "🎬 *Grade:* /grade — colour grading mode\n"
    "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    "🎭 *VCall Live Persona* /vcall\n"
    "  👤 /setface — look like anyone on video calls\n"
    "  🎙 /setvoice — clone any voice for live calls\n"
    "  🌅 /setbg — virtual background (AI-generated)\n"
    "  📦 /vcallsetup — get your desktop launcher\n"
    "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    "💳 *Plans:* /subscribe — see pricing\n"
    "📊 *My plan:* /myplan\n"
    "↩ *Undo:* /undo  |  Compare: /compare\n"
    "🔄 *Reset:* /reset  |  Help: /help"
)






# ═══════════════════════════════════════════════════════════════════════
#  VOICE EDITING COMMANDS
# ═══════════════════════════════════════════════════════════════════════

async def cmd_voice(u, c):
    try:
        """Enter voice editing mode."""
        uid = u.effective_user.id
        s   = get_session(uid)
        s["mode"] = "voice"
        if not s.get("video"):
            await u.message.reply_text("Voice Edit Mode ON\n\nSend a video first, then type what you want the person to say.")
            return
        await u.message.reply_text(
            "Voice Edit Mode ON\n\n"
            "Type exactly what you want the person in the video to say.\n\n"
            "Example: I just landed in Beijing, this city is incredible!\n\n"
            "The bot will:\n"
            "1. Extract their real voice from the video\n"
            "2. Clone it using AI\n"
            "3. Make them say your new words in their own voice\n"
            "4. Return the video unchanged in picture, new voice only"
        )
    except Exception as e:
        import logging; logging.getLogger(__name__).error(f'Error in cmd_voice: {e}')
        try:
            await (u.message or u.callback_query.message).reply_text('⚠️ An error occurred. Please try again.')
        except Exception:
            pass


async def cmd_voiceinfo(u, c):
    """Show voice engine status."""
    engines = []
    try:
        import chatterbox
        engines.append("Chatterbox: ready (free, best)")
    except ImportError:
        engines.append("Chatterbox: not installed (pip install chatterbox-tts)")
    if ELEVENLABS_KEY:
        engines.append("ElevenLabs: ready (premium)")
    else:
        engines.append("ElevenLabs: no key (set ELEVENLABS_API_KEY for best quality)")
    try:
        from TTS.api import TTS
        engines.append("XTTS v2: ready (free, offline)")
    except ImportError:
        engines.append("XTTS v2: not installed (pip install TTS)")
    try:
        from gtts import gTTS
        engines.append("gTTS: ready (fallback, no cloning)")
    except ImportError:
        engines.append("gTTS: not installed (pip install gTTS pydub)")
    try:
        import whisper
        engines.append("Whisper: ready (transcription)")
    except ImportError:
        engines.append("Whisper: optional (pip install openai-whisper)")
    msg = "Voice Engine Status\n\n" + "\n".join(engines)
    msg += "\n\nFor best quality add ELEVENLABS_API_KEY to env vars."
    await u.message.reply_text(msg)



async def _do_voice_edit(u, c, s, text, uid):
    """Handle voice edit when user sends text in voice mode."""
    try:
        if not s.get("video"):
            await u.message.reply_text("Send a video first, then /voice to enter voice mode.")
            return
        ok, reason = can_edit(uid)
        if not ok:
            await u.message.reply_text(reason, parse_mode="Markdown")
            return
        msg = await u.message.reply_text(
            "Cloning voice...\n\n"
            "Step 1: Extracting voice from video\n"
            "Step 2: Analysing voice pattern\n"
            "Step 3: Synthesising new speech\n"
            "Step 4: Merging into video\n\n"
            "Please wait 1-3 minutes."
        )
        tmp = tempfile.mkdtemp()
        success, result, engine, original = run_voice_edit(s["video"], text, tmp)
        if not success:
            await msg.edit_text(result, parse_mode="Markdown")
            return
        s["video"] = result
        use_edit(uid)
        orig_preview = f"Original: {original[:80]}\n" if original and "[" not in original else ""
        caption = (
            f"Voice Edit Complete!\n\n"
            f"New speech: {text[:80]}\n"
            f"{orig_preview}"
            f"Engine: {engine}\n\n"
            "/undo to restore | /voice to edit again"
        )
        with open(result, "rb") as f:
            await c.bot.send_video(
                chat_id=u.effective_chat.id,
                video=InputFile(f, "voice_edit.mp4"),
                caption=caption,
                supports_streaming=True
            )
        await msg.delete()


    except Exception as _e:
        logging.error(f"_do_voice_edit error: {_e}\n{traceback.format_exc()}")
        try: await u.message.reply_text("❌ An error occurred. Please try again.")
        except Exception: pass

async def cmd_dubscene(u, c):
    """Add a voice line to a specific time segment. /dubscene 0:00-0:30: your text"""
    uid  = u.effective_user.id
    s    = get_session(uid)
    text = " ".join(c.args) if c.args else ""
    if not s.get("video"):
        await u.message.reply_text("Send a video first.")
        return
    if not text:
        await u.message.reply_text(
            "Scene Dubbing\n\n"
            "Add different voice lines to different parts:\n\n"
            "/dubscene 0:00-0:30: Welcome to Beijing, I finally made it!\n"
            "/dubscene 0:30-1:00: This city is so different from home\n"
            "/dubscene 1:00-end: I cannot wait to explore everything\n\n"
            "Then run /rundub to process all lines."
        )
        return
    m = re.match(r"([\d:m\.]+)\s*(?:-|to)\s*([\d:m\.s]+|end|finish)\s*[:\|]?\s*(.+)", text.strip(), re.IGNORECASE)
    if not m:
        await u.message.reply_text("Format: /dubscene 0:00-0:30: your text here")
        return
    start_str, end_str, line = m.group(1), m.group(2), m.group(3).strip()
    vid_duration = 60.0
    if s.get("video"):
        try:
            from moviepy.editor import VideoFileClip
            clip = VideoFileClip(s["video"])
            vid_duration = clip.duration
            clip.close()
        except Exception:
            pass
    try:
        start = parse_time(start_str)
        end   = vid_duration if end_str.lower() in ("end","finish","last") else parse_time(end_str)
    except Exception:
        await u.message.reply_text("Could not parse time. Use 0:30 or 30.")
        return
    if "dub_scenes" not in s:
        s["dub_scenes"] = []
    s["dub_scenes"].append({"start": start, "end": end, "line": line})
    s["dub_scenes"].sort(key=lambda x: x["start"])
    n = len(s["dub_scenes"])
    await u.message.reply_text(
        f"Dub line {n} added!\n\n"
        f"{start_str} to {end_str}\n"
        f"Line: {line}\n\n"
        "Add more or run /rundub"
    )


async def cmd_rundub(u, c):
    """Process all dub scenes."""
    try:
        uid = u.effective_user.id
        s   = get_session(uid)
        if not s.get("video"):
            await u.message.reply_text("Send a video first.")
            return
        dub_scenes = s.get("dub_scenes", [])
        if not dub_scenes:
            await u.message.reply_text("No dub lines added. Use /dubscene first.")
            return
        ok, reason = can_edit(uid)
        if not ok:
            await u.message.reply_text(reason, parse_mode="Markdown")
            return
        n   = len(dub_scenes)
        msg = await u.message.reply_text(f"Dubbing {n} segment(s)... please wait 2-5 minutes.")
        tmp = tempfile.mkdtemp()
        audio_ref = os.path.join(tmp, "voice_ref.wav")
        has_audio = extract_audio_from_video(s["video"], audio_ref)
        if not has_audio:
            await msg.edit_text("Video has no audio to clone.")
            return
        from moviepy.editor import VideoFileClip, AudioFileClip
        from moviepy.audio.AudioClip import AudioClip
        from moviepy.editor import concatenate_audioclips
        import numpy as np
        clip    = VideoFileClip(s["video"])
        vid_dur = clip.duration
        sr      = 22050
        audio_segments = []
        cursor = 0.0
        for dub in dub_scenes:
            if cursor < dub["start"]:
                audio_segments.append(clip.audio.subclip(cursor, dub["start"]))
            seg_wav = os.path.join(tmp, f"dub_{dub['start']:.0f}.wav")
            ok2, engine = synthesise_voice(audio_ref, dub["line"], seg_wav)
            if ok2:
                cloned = AudioFileClip(seg_wav)
                seg_dur = dub["end"] - dub["start"]
                if cloned.duration > seg_dur:
                    cloned = cloned.subclip(0, seg_dur)
                elif cloned.duration < seg_dur:
                    pad = AudioClip(make_frame=lambda t: np.zeros((2,)), duration=seg_dur-cloned.duration, fps=sr)
                    cloned = concatenate_audioclips([cloned, pad])
                audio_segments.append(cloned)
            else:
                audio_segments.append(clip.audio.subclip(dub["start"], dub["end"]))
            cursor = dub["end"]
        if cursor < vid_dur:
            audio_segments.append(clip.audio.subclip(cursor, vid_dur))
        final_audio = concatenate_audioclips(audio_segments)
        out_path    = os.path.join(tmp, "dubbed.mp4")
        final_vid   = clip.set_audio(final_audio)
        final_vid.write_videofile(out_path, codec="libx264", audio_codec="aac",
            fps=clip.fps, logger=None, ffmpeg_params=["-crf","17","-preset","fast","-pix_fmt","yuv420p"])
        clip.close()
        s["video"] = out_path
        use_edit(uid)
        summary = " | ".join([f"{d['start']:.0f}s: {d['line'][:25]}" for d in dub_scenes])
        with open(out_path, "rb") as f:
            await c.bot.send_video(
                chat_id=u.effective_chat.id,
                video=InputFile(f, "dubbed.mp4"),
                caption=f"{n} dub segments complete!\n{summary[:200]}\n\n/reset | /cleardub",
                supports_streaming=True
            )
        await msg.delete()


    except Exception as _e:
        logging.error(f"cmd_rundub error: {_e}\n{traceback.format_exc()}")
        try: await u.message.reply_text("❌ An error occurred. Please try again.")
        except Exception: pass

async def cmd_cleardub(u, c):
    try:
        s = get_session(u.effective_user.id)
        s["dub_scenes"] = []
        await u.message.reply_text("Dub lines cleared.")
    except Exception as e:
        import logging; logging.getLogger(__name__).error(f'Error in cmd_cleardub: {e}')
        try:
            await (u.message or u.callback_query.message).reply_text('⚠️ An error occurred. Please try again.')
        except Exception:
            pass


async def cmd_scene(u, c):
    uid  = u.effective_user.id
    s    = get_session(uid)
    text = " ".join(c.args) if c.args else ""

    if not text:
        await _show_timeline(u, c, s); return
    m = re.match(
        r"([\d:m\.]+)\s*(?:-|to)\s*([\d:m\.s]+|end|finish)\s+(.+)",
        text.strip(), re.IGNORECASE
    )
    if not m:
        await u.message.reply_text(
            "Format: `/scene START-END description`\n\n"
            "Examples:\n"
            "`/scene 0:00-1:30 boy on airplane window seat`\n"
            "`/scene 1:30-3:00 boy at Beijing airport`\n"
            "`/scene 3:00-end  boy in Beijing city`",
            parse_mode="Markdown"
        ); return

    start_str, end_str, prompt = m.group(1), m.group(2), m.group(3).strip()

    vid_duration = 999.0
    if s.get("video"):
        try:
            from moviepy.editor import VideoFileClip
            clip = VideoFileClip(s["video"])
            vid_duration = clip.duration
            clip.close()
        except Exception: pass

    try:
        start = parse_time(start_str)
        end   = vid_duration if end_str.lower() in ("end","finish","last") else parse_time(end_str)
    except Exception:
        await u.message.reply_text("Could not parse time. Use `1:30` or `90`", parse_mode="Markdown"); return

    if end <= start:
        await u.message.reply_text("End time must be after start time."); return

    for sc in s["scenes"]:
        if sc["start"] < end and sc["end"] > start:
            await u.message.reply_text(
                f"This overlaps with an existing scene ({sc['start']:.0f}s-{sc['end']:.0f}s).\n"
                "Use /clearscenes to start fresh."
            ); return

    s["scenes"].append({"start": start, "end": end, "prompt": prompt})
    s["scenes"].sort(key=lambda x: x["start"])
    s["scene_mode"] = True
    total = len(s["scenes"])

    await u.message.reply_text(
        f"*Scene {total} added!*\n\n"
        f"Time: `{start_str}` to `{end_str}`\n"
        f"Edit: _{prompt}_\n\n"
        f"Timeline: {total} scene(s). Add more or run /runscenes",
        parse_mode="Markdown"
    )


async def cmd_scenes(u, c):
    try:
        await _show_timeline(u, c, get_session(u.effective_user.id))
    except Exception as e:
        import logging; logging.getLogger(__name__).error(f'Error in cmd_scenes: {e}')
        try:
            await (u.message or u.callback_query.message).reply_text('⚠️ An error occurred. Please try again.')
        except Exception:
            pass


async def _show_timeline(u, c, s):
    try:
        if not s["scenes"]:
            await u.message.reply_text(
                "*Scene Timeline — Empty*\n\n"
                "Add scenes like this:\n\n"
                "`/scene 0:00-1:30 boy sitting on plane looking out window`\n"
                "`/scene 1:30-3:00 boy landing at Beijing China airport`\n"
                "`/scene 3:00-end  boy walking through Beijing city streets`\n\n"
                "Or describe all scenes at once:\n"
                "`/quickscene 0:00-1:30: on the plane | 1:30-end: at Beijing airport`\n\n"
                "Then run /runscenes",
                parse_mode="Markdown"
            ); return

        lines = ["*Current Scene Timeline*\n"]
        for i, sc in enumerate(s["scenes"]):
            sm = int(sc["start"]//60); ss = int(sc["start"]%60)
            em = int(sc["end"]//60);   es = int(sc["end"]%60)
            lines.append(f"*Scene {i+1}* `{sm}:{ss:02d}` to `{em}:{es:02d}`\n_{sc['prompt'][:80]}_\n")
        lines.append("\n/runscenes — process all\n/clearscenes — start over")
        await u.message.reply_text("\n".join(lines), parse_mode="Markdown")
    except Exception as e:
        import logging; logging.getLogger(__name__).error(f'Error in _show_timeline: {e}')
        try:
            await (u.message or u.callback_query.message).reply_text('⚠️ An error occurred. Please try again.')
        except Exception:
            pass


async def cmd_clearscenes(u, c):
    try:
        s = get_session(u.effective_user.id)
        s["scenes"] = []
        s["scene_mode"] = False
        await u.message.reply_text("Scene timeline cleared. Add scenes with /scene")
    except Exception as e:
        import logging; logging.getLogger(__name__).error(f'Error in cmd_clearscenes: {e}')
        try:
            await (u.message or u.callback_query.message).reply_text('⚠️ An error occurred. Please try again.')
        except Exception:
            pass


async def cmd_runscenes(u, c):
    try:
        uid = u.effective_user.id
        s   = get_session(uid)

        if not s.get("video"):
            await u.message.reply_text("Send a video first, then define scenes with /scene"); return
        if not s["scenes"]:
            await u.message.reply_text(
                "No scenes defined. Add scenes:\n"
                "`/scene 0:00-1:30 boy on airplane`\n"
                "`/scene 1:30-end  boy at Beijing airport`",
                parse_mode="Markdown"
            ); return

        ok, reason = can_edit(uid)
        if not ok:
            await u.message.reply_text(reason, parse_mode="Markdown"); return

        tier = s.get("tier", "pro")
        if not can_use_tier(uid, tier): tier = "fast"
        tl   = TIERS[tier]["label"]
        n    = len(s["scenes"])

        preview = []
        for i, sc in enumerate(s["scenes"]):
            sm = int(sc["start"]//60); ss2 = int(sc["start"]%60)
            em = int(sc["end"]//60);   es2 = int(sc["end"]%60)
            preview.append(f"  Scene {i+1}: {sm}:{ss2:02d}-{em}:{es2:02d} | {sc['prompt'][:45]}")

        msg = await u.message.reply_text(
            f"*Running {n} scene(s)*  {tl}\n\n"
            + "\n".join(preview) + "\n\n"
            "_Processing... several minutes. Please wait._",
            parse_mode="Markdown"
        )

        tmp = tempfile.mkdtemp()
        out = os.path.join(tmp, "scenes_out.mp4")

        ok2, result_msg = run_scene_video_edit(s["video"], s["scenes"], tier, out)

        if not ok2:
            await msg.edit_text(result_msg); return

        s["video"] = out
        use_edit(uid)
        await msg.edit_text("Uploading final video...")

        summary = " -> ".join([sc["prompt"][:25] for sc in s["scenes"]])
        with open(out, "rb") as f:
            await c.bot.send_video(
                chat_id=u.effective_chat.id,
                video=InputFile(f, "scene_edit.mp4"),
                caption=(
                    f"*{n} scenes complete!*  {tl}\n\n"
                    f"_{summary}_\n\n"
                    "/reset | /clearscenes"
                ),
                parse_mode="Markdown",
                supports_streaming=True
            )
        await msg.delete()


    except Exception as _e:
        logging.error(f"cmd_runscenes error: {_e}\n{traceback.format_exc()}")
        try: await u.message.reply_text("❌ An error occurred. Please try again.")
        except Exception: pass

async def cmd_quickscene(u, c):
    uid  = u.effective_user.id
    s    = get_session(uid)
    text = " ".join(c.args) if c.args else ""

    if not text:
        await u.message.reply_text(
            "*Quick Scene Editor*\n\n"
            "Describe all scenes in one line:\n\n"
            "`/quickscene 0:00-1:30: boy on plane window seat | 1:30-3:00: boy arriving Beijing airport | 3:00-end: boy in Beijing city streets`\n\n"
            "Or:\n"
            "`/quickscene first 90 seconds on the plane, rest at China airport`",
            parse_mode="Markdown"
        ); return

    vid_duration = 180.0
    if s.get("video"):
        try:
            from moviepy.editor import VideoFileClip
            clip = VideoFileClip(s["video"])
            vid_duration = clip.duration
            clip.close()
        except Exception: pass

    scenes = parse_scene_prompt(text, vid_duration)

    if not scenes:
        await u.message.reply_text(
            "Could not parse. Use:\n"
            "`0:00-1:30: description | 1:30-end: description`",
            parse_mode="Markdown"
        ); return

    s["scenes"]     = scenes
    s["scene_mode"] = True

    lines = [f"*{len(scenes)} scenes parsed!*\n"]
    for i, sc in enumerate(scenes):
        sm = int(sc["start"]//60); ss2 = int(sc["start"]%60)
        em = int(sc["end"]//60);   es2 = int(sc["end"]%60)
        lines.append(f"*Scene {i+1}:* `{sm}:{ss2:02d}-{em}:{es2:02d}`\n_{sc['prompt'][:70]}_\n")
    lines.append("\nRun /runscenes to process.")

    await u.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ══════════════════════════════════════════════════════════════════════
#  REST API — Free Version
#  No payment endpoints. All features accessible on free tier.
# ══════════════════════════════════════════════════════════════════════

APP_API_SECRET = os.environ.get("APP_API_SECRET", "").strip()

import uuid
from aiohttp import web

def _ok(data: dict) -> web.Response:
    return web.Response(text=json.dumps({"ok": True, **data}),
                        content_type="application/json")

def _err(msg: str, status: int = 400) -> web.Response:
    return web.Response(text=json.dumps({"ok": False, "error": msg}),
                        content_type="application/json", status=status)

def _check_key(request: web.Request) -> bool:
    if not APP_API_SECRET: return True
    return request.headers.get("X-API-Key", "") == APP_API_SECRET

async def api_user_register(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.json()
        device_id = str(data.get("device_id","")).strip()
        if not device_id: return _err("device_id required")
        u = get_user(device_id)
        plan = PLANS[u["plan"]]
        reset_daily_if_needed(device_id)
        return _ok({"device_id": device_id, "plan": u["plan"],
                    "plan_name": plan["name"],
                    "edits_today": u["edits_today"],
                    "edits_limit": plan["daily_edits"],
                    "tiers": plan["tiers"]})
    except Exception as e:
        return _err(str(e))

async def api_user_status(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    device_id = request.rel_url.query.get("device_id","").strip()
    if not device_id: return _err("device_id required")
    reset_daily_if_needed(device_id)
    u = get_user(device_id)
    plan = PLANS[u["plan"]]
    return _ok({"plan": u["plan"], "plan_name": plan["name"],
                "edits_today": u["edits_today"],
                "edits_limit": plan["daily_edits"],
                "tiers": plan["tiers"]})

async def api_edit_photo(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        prompt    = str(data.get("prompt","")).strip()
        tier      = str(data.get("tier","fast")).strip()
        img_file  = data.get("image")
        if not device_id: return _err("device_id required")
        if not prompt:    return _err("prompt required")
        if img_file is None: return _err("image required")
        ok_edit, reason = can_edit(device_id)
        if not ok_edit: return _err(reason)
        if tier not in PLANS["free"]["tiers"]: tier = "fast"
        img = Image.open(io.BytesIO(img_file.file.read())).convert("RGB")
        result, desc = run_gemini_edit(img, prompt, tier)
        if result is None: return _err(desc)
        use_edit(device_id)
        buf = io.BytesIO()
        result.save(buf, "JPEG", quality=92)
        u = get_user(device_id)
        return _ok({"result_image": base64.b64encode(buf.getvalue()).decode(),
                    "format": "jpeg", "description": desc,
                    "edits_today": u["edits_today"],
                    "edits_limit": PLANS["free"]["daily_edits"]})
    except Exception as e:
        log.error(f"api_edit_photo: {e}\n{traceback.format_exc()}")
        return _err(str(e), 500)

async def api_edit_photo_multi(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        prompt    = str(data.get("prompt","")).strip()
        if not device_id or not prompt: return _err("device_id and prompt required")
        ok_edit, reason = can_edit(device_id)
        if not ok_edit: return _err(reason)
        imgs = [Image.open(io.BytesIO(data[k].file.read())).convert("RGB")
                for k in sorted(data.keys()) if k.startswith("image")]
        if not imgs: return _err("at least one image required")
        result, desc = run_gemini_multi_edit(imgs, prompt, "fast")
        if result is None: return _err(desc)
        use_edit(device_id)
        buf = io.BytesIO()
        result.save(buf, "JPEG", quality=92)
        return _ok({"result_image": base64.b64encode(buf.getvalue()).decode(),
                    "format": "jpeg", "description": desc})
    except Exception as e:
        return _err(str(e), 500)

async def api_edit_video(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        prompt    = str(data.get("prompt","")).strip()
        vid_file  = data.get("video")
        if not device_id or not prompt or vid_file is None:
            return _err("device_id, prompt, video required")
        ok_edit, reason = can_edit(device_id)
        if not ok_edit: return _err(reason)
        tmp = tempfile.mkdtemp()
        vid_path = os.path.join(tmp,"input.mp4")
        out_path = os.path.join(tmp,"output.mp4")
        with open(vid_path,"wb") as f: f.write(vid_file.file.read())
        success, msg = run_gemini_video_edit(vid_path, prompt, "fast", out_path)
        if not success: return _err(msg)
        use_edit(device_id)
        with open(out_path,"rb") as f:
            result_b64 = base64.b64encode(f.read()).decode()
        import shutil; shutil.rmtree(tmp, ignore_errors=True)
        return _ok({"result_video": result_b64, "format": "mp4", "description": msg})
    except Exception as e:
        return _err(str(e), 500)

async def api_scene_add(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.json()
        device_id = str(data.get("device_id","")).strip()
        start  = float(data.get("start_secs",0))
        end    = float(data.get("end_secs",0))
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
        if not device_id or vid_file is None:
            return _err("device_id and video required")
        ok_edit, reason = can_edit(device_id)
        if not ok_edit: return _err(reason)
        scenes = get_session(device_id).get("scenes",[])
        if not scenes: return _err("No scenes. Add scenes first.")
        tmp = tempfile.mkdtemp()
        vid_path = os.path.join(tmp,"input.mp4")
        out_path = os.path.join(tmp,"output.mp4")
        with open(vid_path,"wb") as f: f.write(vid_file.file.read())
        success, msg = run_scene_video_edit(vid_path, scenes, "fast", out_path)
        if not success: return _err(msg)
        use_edit(device_id)
        with open(out_path,"rb") as f:
            result_b64 = base64.b64encode(f.read()).decode()
        import shutil; shutil.rmtree(tmp, ignore_errors=True)
        return _ok({"result_video": result_b64, "format": "mp4", "description": msg})
    except Exception as e:
        return _err(str(e), 500)

async def api_voice_dub(request: web.Request) -> web.Response:
    if not _check_key(request): return _err("Unauthorized", 401)
    try:
        data = await request.post()
        device_id = str(data.get("device_id","")).strip()
        new_text  = str(data.get("new_text","")).strip()
        vid_file  = data.get("video")
        if not device_id or not new_text or vid_file is None:
            return _err("device_id, new_text, video required")
        ok_edit, reason = can_edit(device_id)
        if not ok_edit: return _err(reason)
        tmp = tempfile.mkdtemp()
        vid_path = os.path.join(tmp,"input.mp4")
        with open(vid_path,"wb") as f: f.write(vid_file.file.read())
        success, out_path, engine, transcript = run_voice_edit(vid_path, new_text, tmp)
        if not success: return _err(out_path)
        use_edit(device_id)
        with open(out_path,"rb") as f:
            result_b64 = base64.b64encode(f.read()).decode()
        import shutil; shutil.rmtree(tmp, ignore_errors=True)
        return _ok({"result_video": result_b64, "format": "mp4",
                    "engine_used": engine, "transcript": transcript})
    except Exception as e:
        return _err(str(e), 500)

def build_aiohttp_app() -> web.Application:
    app = web.Application(client_max_size=512 * 1024 * 1024)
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
    async def health(r): return web.Response(text="OK")
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    return app

def main():
    print("=" * 60)
    print("  CobeditPro Free Bot — App↔Railway REST API")
    print("=" * 60)
    if not GOOGLE_KEYS:
        print("  ⚠️  GOOGLE_API_KEY not set — photo editing won't work!")
    else:
        print(f"  ✅ Google: {len(GOOGLE_KEYS)} key(s)")
    if not APP_API_SECRET:
        print("  ⚠️  APP_API_SECRET not set — REST API is OPEN")
    else:
        print("  ✅ REST API secured")
    print(f"  Free tier: 20 edits/day • Fast + Pro quality")
    print(f"  Listening on PORT {PORT}")
    print("=" * 60)
    web.run_app(build_aiohttp_app(), host="0.0.0.0", port=PORT)

if __name__ == "__main__":
    main()

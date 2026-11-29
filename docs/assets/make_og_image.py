from PIL import Image, ImageDraw, ImageFont, ImageFilter
import sys

# Erzeugt docs/assets/og-image.png (1200x630) fuer LinkedIn „Im Fokus" + GitHub Social Preview.
# Aufruf: python make_og_image.py og-image.png   (Fonts: Poppins, Lato)

W, H = 1200, 630
SS = 2  # Supersampling fuer saubere Kanten
w, h = W * SS, H * SS

GF = "/usr/share/fonts/truetype/google-fonts/"
LF = "/usr/share/fonts/truetype/lato/"
def f(path, size): return ImageFont.truetype(path, size * SS)

# --- Hintergrund: dunkles Navy mit weichem Blau-Glow (Farbwelt der Landing Page) ---
bg = Image.new("RGB", (w, h), (11, 18, 32))
px = bg.load()
for y in range(h):
    t = y / h
    r = int(11 + (17 - 11) * t); g = int(18 + (28 - 18) * t); b = int(32 + (51 - 32) * t)
    for x in range(w):
        px[x, y] = (r, g, b)

glow = Image.new("RGB", (w, h), (0, 0, 0))
gd = ImageDraw.Draw(glow)
gd.ellipse([w*0.18, h*0.10, w*0.82, h*0.95], fill=(37, 99, 235))
glow = glow.filter(ImageFilter.GaussianBlur(170 * SS))
bg = Image.blend(bg, Image.eval(glow, lambda v: v), 0.22)

# dezentes Raster
grid = Image.new("RGBA", (w, h), (0, 0, 0, 0))
gr = ImageDraw.Draw(grid)
step = 48 * SS
for x in range(0, w, step): gr.line([(x, 0), (x, h)], fill=(255, 255, 255, 9), width=SS)
for y in range(0, h, step): gr.line([(0, y), (w, y)], fill=(255, 255, 255, 9), width=SS)
bg = Image.alpha_composite(bg.convert("RGBA"), grid)
d = ImageDraw.Draw(bg)

def center_x(text, font):
    l, t, r, b = d.textbbox((0, 0), text, font=font)
    return (w - (r - l)) // 2 - l

# --- Pill oben ---
pill_font = f(LF + "Lato-Semibold.ttf", 22)
pill_text = "Open Source  ·  Python  ·  PyQt6"
l, t, r, b = d.textbbox((0, 0), pill_text, font=pill_font)
pw, ph = (r - l) + 44 * SS, (b - t) + 22 * SS
px0 = (w - pw) // 2; py0 = 92 * SS
d.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=ph // 2,
                    fill=(22, 34, 58, 255), outline=(52, 78, 120, 255), width=SS * 2)
d.text((px0 + 22 * SS - l, py0 + 11 * SS - t), pill_text, font=pill_font, fill=(150, 180, 220))

# --- Headline Zeile 1 (weiss) ---
h1 = f(GF + "Poppins-Bold.ttf", 74)
line1 = "Vom YouTube-Video"
y1 = 168 * SS
d.text((center_x(line1, h1), y1), line1, font=h1, fill=(255, 255, 255))

# --- Headline Zeile 2 (Verlauf Teal -> Blau) ---
line2 = "zur geprüften Analyse"
y2 = 262 * SS
mask = Image.new("L", (w, h), 0)
ImageDraw.Draw(mask).text((center_x(line2, h1), y2), line2, font=h1, fill=255)
grad = Image.new("RGBA", (w, h))
gp = grad.load()
c1, c2 = (45, 212, 191), (96, 165, 250)  # teal-400 -> blue-400
for x in range(w):
    tt = x / w
    col = tuple(int(c1[i] + (c2[i] - c1[i]) * tt) for i in range(3)) + (255,)
    for y in range(y2, min(h, y2 + 130 * SS)):
        gp[x, y] = col
bg.paste(grad, (0, 0), mask)
d = ImageDraw.Draw(bg)

# --- Untertitel ---
sub = f(LF + "Lato-Regular.ttf", 30)
s1 = "SOMAS strukturiert Videos und prüft Behauptungen"
s2 = "mit Faktencheck Plus  –  200+ Modelle, 4 API-Provider"
d.text((center_x(s1, sub), 388 * SS), s1, font=sub, fill=(203, 213, 225))
d.text((center_x(s2, sub), 432 * SS), s2, font=sub, fill=(203, 213, 225))

# --- Badge-Zeile unten ---
badge = f(LF + "Lato-Bold.ttf", 23)
btxt = "ddumdi11/somas_prompt_generator  ·  Quellenbündel  ·  KI-gekennzeichnet"
d.text((center_x(btxt, badge), 528 * SS), btxt, font=badge, fill=(96, 165, 250))

out = bg.convert("RGB").resize((W, H), Image.LANCZOS)
out.save(sys.argv[1], "PNG", optimize=True)
print("ok", out.size)

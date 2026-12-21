"""Ajoute une icone alimentaire au catalogue (détourage + enregistrement).

Exemples :
    python scripts/add_food_icon.py "D:\\images\\cookie.jpg" --key cookie \
        --keywords cookie,biscuit --category Desserts --register
    python scripts/add_food_icon.py "D:\\images\\pizza.jpg" --key pizza --tol 24

Le script :
  1. detecte les couleurs du fond depuis les bords de l'image,
  2. rend transparents les pixels du fond connectes aux bords
     (damier, blanc, noir, degrade clair...),
  3. restaure les fines zones mangees a tort (seau blanc, reflets),
  4. supprime les poches de fond enfermees (ex. derriere les fils de fromage),
  5. erode legerement le contour (anti-halo), recadre, sauvegarde en PNG
     dans frontend/static/img/food/<cle>.png,
  6. avec --register : ajoute l'entree dans app.py (FOOD_ICONS, mots-cles
     dans food_icon_for, et categorie si --category est fourni).
"""
import argparse
import os
import re
import sys
from collections import Counter, deque

from PIL import Image, ImageFilter

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOOD_DIR = os.path.join(BASE_DIR, "frontend", "static", "img", "food")
APP_PY = os.path.join(BASE_DIR, "app.py")
MAX_SIZE = 720
ERODE = 2
RESTORE_WIN = 17
POCKET_MIN_AREA = 700


def flood(mask, w, h):
    """Pixels de `mask` connectes au bord de l'image."""
    seen = bytearray(w * h)
    q = deque()

    def push(i):
        if mask[i] and not seen[i]:
            seen[i] = 1
            q.append(i)

    for x in range(w):
        push(x)
        push((h - 1) * w + x)
    for y in range(h):
        push(y * w)
        push(y * w + w - 1)
    while q:
        i = q.popleft()
        y, x = divmod(i, w)
        if x > 0:
            push(i - 1)
        if x < w - 1:
            push(i + 1)
        if y > 0:
            push(i - w)
        if y < h - 1:
            push(i + w)
    return seen


def integral(mask, w, h):
    stride = w + 1
    integ = [0] * ((h + 1) * stride)
    for y in range(h):
        row_sum = 0
        base = y * w
        for x in range(w):
            row_sum += mask[base + x]
            integ[(y + 1) * stride + x + 1] = integ[y * stride + x + 1] + row_sum
    return integ, stride


def window_sum(integ, stride, w, h, x, y, r):
    x0 = max(0, x - r); x1 = min(w, x + r + 1)
    y0 = max(0, y - r); y1 = min(h, y + r + 1)
    s = (integ[y1 * stride + x1] - integ[y0 * stride + x1]
         - integ[y1 * stride + x0] + integ[y0 * stride + x0])
    return s, (y1 - y0) * (x1 - x0)


def restore_thin(opaque, w, h, win=RESTORE_WIN):
    """Rend opaques les transparents entoures d'opaque (>= 85 %)."""
    integ, stride = integral(opaque, w, h)
    r = win // 2
    out = bytearray(opaque)
    for y in range(h):
        for x in range(w):
            i = y * w + x
            if opaque[i]:
                continue
            s, total = window_sum(integ, stride, w, h, x, y, r)
            if s >= 0.85 * total:
                out[i] = 1
    return out


def remove_enclosed_pockets(opaque, candidate, bg_flooded, px, w, h, centers):
    """Rend transparents les amas de fond enfermes.

    Ne vise que les pixels neutres (type damier/blanc/noir) en amas assez
    grand, ne touchant pas le bord, et dont le contour ressemble au fond
    (pixels aux couleurs exactes du fond ou fond deja retire) — les zones
    alimentaires fermees (reflets, fromage, assiette) ont un contour chaud
    ou ombre, donc elles restent opaques.
    """
    def is_bgish(j):
        if bg_flooded[j]:
            return True
        r, g, b = px[j]
        if max(r, g, b) - min(r, g, b) > 16:
            return False
        return any(max(abs(r - cr), abs(g - cg), abs(b - cb)) <= 10
                   for cr, cg, cb in centers)

    strict = bytearray(w * h)
    for i, (r, g, b) in enumerate(px):
        if candidate[i] and max(r, g, b) - min(r, g, b) <= 12:
            strict[i] = 1
    seen = bytearray(w * h)
    out = bytearray(opaque)
    removed = 0
    for start in range(w * h):
        if seen[start] or not opaque[start] or not strict[start]:
            continue
        q = deque([start])
        seen[start] = 1
        comp = []
        touches = False
        while q:
            i = q.popleft()
            comp.append(i)
            y, x = divmod(i, w)
            if x == 0 or y == 0 or x == w - 1 or y == h - 1:
                touches = True
            for j in (i - 1 if x > 0 else -1, i + 1 if x < w - 1 else -1,
                      i - w if y > 0 else -1, i + w if y < h - 1 else -1):
                if j >= 0 and not seen[j] and opaque[j] and strict[j]:
                    seen[j] = 1
                    q.append(j)
        if touches or len(comp) < 500:
            continue
        # Poche de fond : pixels aux couleurs EXACTES du fond (damier...).
        # Les reflets alimentaires fermes (fromage, peau...) sont chauds :
        # leur correspondance exacte est faible, ils restent opaques.
        exact = 0
        for i in comp:
            r, g, b = px[i]
            if any(max(abs(r - cr), abs(g - cg), abs(b - cb)) <= 10
                   for cr, cg, cb in centers):
                exact += 1
        if exact >= 0.7 * len(comp):
            for i in comp:
                out[i] = 0
            removed += len(comp)
    return out, removed


def erode(opaque, w, h, r):
    integ, stride = integral(opaque, w, h)
    out = bytearray(w * h)
    for y in range(h):
        for x in range(w):
            s, total = window_sum(integ, stride, w, h, x, y, r)
            if s == total:
                out[y * w + x] = 1
    return out


def border_colors(px, w, h, step=16, max_centers=5):
    """Couleurs dominantes du bord (moyennes par cluster)."""
    samples = []
    for x in range(w):
        samples.append(px[x])
        samples.append(px[(h - 1) * w + x])
    for y in range(h):
        samples.append(px[y * w])
        samples.append(px[y * w + w - 1])
    clusters = {}
    for r, g, b in samples:
        key = (r // step, g // step, b // step)
        c = clusters.setdefault(key, [0, 0, 0, 0])
        c[0] += r; c[1] += g; c[2] += b; c[3] += 1
    ordered = sorted(clusters.values(), key=lambda c: -c[3])
    centers, covered = [], 0
    for sr, sg, sb, n in ordered:
        centers.append((sr // n, sg // n, sb // n))
        covered += n
        if covered >= 0.92 * len(samples) or len(centers) >= max_centers:
            break
    return centers


def cutout(image_path, tol, mode="border", sat_max=42, min_val=165, step=16, max_centers=5,
           erode_px=ERODE, restore_win=RESTORE_WIN):
    im = Image.open(image_path).convert("RGB")
    if max(im.size) > MAX_SIZE:
        scale = MAX_SIZE / max(im.size)
        im = im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
    w, h = im.size
    px = list(im.getdata())
    centers = border_colors(px, w, h, step, max_centers)

    candidate = bytearray(w * h)
    if mode == "sat":
        for i, (r, g, b) in enumerate(px):
            if max(r, g, b) - min(r, g, b) <= sat_max and min(r, g, b) >= min_val:
                candidate[i] = 1
    else:
        for i, (r, g, b) in enumerate(px):
            for cr, cg, cb in centers:
                if max(abs(r - cr), abs(g - cg), abs(b - cb)) <= tol:
                    candidate[i] = 1
                    break

    bg = flood(candidate, w, h)
    opaque = bytearray(0 if v else 1 for v in bg)
    opaque = restore_thin(opaque, w, h, restore_win)
    opaque, pocket_px = remove_enclosed_pockets(opaque, candidate, bg, px, w, h, centers)
    opaque = erode(opaque, w, h, erode_px)

    alpha = Image.new("L", (w, h))
    alpha.putdata([255 if v else 0 for v in opaque])
    alpha = alpha.filter(ImageFilter.GaussianBlur(0.7))

    out = im.convert("RGBA")
    out.putalpha(alpha)
    mask = Image.eval(alpha, lambda a: 255 if a > 12 else 0)
    bbox = mask.getbbox()
    if bbox:
        pad = 14
        x0 = max(0, bbox[0] - pad); y0 = max(0, bbox[1] - pad)
        x1 = min(w, bbox[2] + pad); y1 = min(h, bbox[3] + pad)
        out = out.crop((x0, y0, x1, y1))
    transparent_pct = sum(1 for v in opaque if not v) * 100 // (w * h)
    return out, centers, transparent_pct, pocket_px


def register(key, keywords, category, app_file):
    with open(app_file, encoding="utf-8") as fh:
        src = fh.read()
    rel = f"img/food/{key}.png"

    # 1) FOOD_ICONS : insertion avant la fermeture du dict.
    m = re.search(r"(FOOD_ICONS = \{.*?\n)\}", src, re.S)
    if not m:
        raise SystemExit("Bloc FOOD_ICONS introuvable dans app.py")
    block = m.group(1)
    if f'"{key}":' in block:
        block = re.sub(rf'"{re.escape(key)}": "[^"]*"', f'"{key}": "{rel}"', block)
    else:
        block = block + f'    "{key}": "{rel}",\n'
    src = src[:m.start(1)] + block + src[m.end(1):]

    # 2) Mots-cles dans food_icon_for (priorite la plus basse, avant return None).
    if keywords:
        cond = " or ".join(f'"{kw}" in text' for kw in keywords)
        snippet = f'    if {cond}:\n        return FOOD_ICONS["{key}"]\n    return None'
        if f'FOOD_ICONS["{key}"]' not in src.split("def food_icon_for")[1].split("return None")[0]:
            src = src.replace("    return None\n\n\ndef _food_icon_filter", snippet + "\n\n\ndef _food_icon_filter", 1)

    # 3) Categorie (optionnel).
    if category:
        m2 = re.search(r"(CATEGORY_ICON_IMAGES = \{.*?\n)\}", src, re.S)
        if m2:
            block2 = m2.group(1)
            line = f'    "{category}": FOOD_ICONS["{key}"],'
            if f'"{category}":' in block2:
                block2 = re.sub(rf'"{re.escape(category)}": [^\n]*', line, block2)
            else:
                block2 = block2 + line + "\n"
            src = src[:m2.start(1)] + block2 + src[m2.end(1):]

    with open(app_file, "w", encoding="utf-8") as fh:
        fh.write(src)
    print(f"app.py mis a jour : {key} -> {rel}"
          + (f", mots-cles {keywords}" if keywords else "")
          + (f", categorie {category}" if category else ""))


def slugify(name):
    name = re.sub(r"[^a-zA-Z0-9]+", "-", name.strip().lower()).strip("-")
    return name or "icone"


def main():
    parser = argparse.ArgumentParser(description="Detoure une image et l'ajoute au catalogue d'icones.")
    parser.add_argument("image", help="Chemin de l'image source (jpg/png/webp)")
    parser.add_argument("--key", help="Cle courte (ex. cookie) ; defaut : nom du fichier")
    parser.add_argument("--keywords", help="Mots-cles separes par des virgules (defaut : la cle)")
    parser.add_argument("--category", help="Categorie a associer (ex. Desserts)")
    parser.add_argument("--tol", type=int, default=20, help="Tolerance sur la couleur du fond (defaut 20)")
    parser.add_argument("--mode", choices=["border", "sat"], default="border",
                        help="border : couleurs du bord ; sat : fond clair peu sature (degrades)")
    parser.add_argument("--sat-max", type=int, default=42, help="Mode sat : ecart max entre canaux")
    parser.add_argument("--min-val", type=int, default=165, help="Mode sat : valeur min du canal le plus sombre")
    parser.add_argument("--step", type=int, default=16, help="Pas de quantification des couleurs de bord (degardes fins : 8)")
    parser.add_argument("--centers", type=int, default=5, help="Nombre max de couleurs de fond detectees")
    parser.add_argument("--erode", type=int, default=2, help="Erosion du contour en px (objets fins : 0 ou 1)")
    parser.add_argument("--restore-win", type=int, default=17,
                        help="Fenetre de restauration des fines zones (1 = desactive ; defaut 17)")
    parser.add_argument("--register", action="store_true", help="Enregistrer aussi dans app.py")
    parser.add_argument("--app-file", default=APP_PY, help="Fichier a mettre a jour (defaut : app.py du projet)")
    args = parser.parse_args()

    key = args.key or slugify(os.path.splitext(os.path.basename(args.image))[0])
    keywords = [k.strip() for k in args.keywords.split(",") if k.strip()] if args.keywords else [key]

    out, centers, pct, pocket_px = cutout(args.image, args.tol, args.mode, args.sat_max,
                                          args.min_val, args.step, args.centers,
                                          args.erode, args.restore_win)
    os.makedirs(FOOD_DIR, exist_ok=True)
    dest = os.path.join(FOOD_DIR, f"{key}.png")
    out.save(dest, optimize=True)
    print(f"{key} : {out.size}, fond transparent {pct} %, poches retirees {pocket_px} px, "
          f"{os.path.getsize(dest) // 1024} Ko -> {dest}")
    print(f"couleurs de fond detectees : {centers}")

    if args.register:
        register(key, keywords, args.category, args.app_file)
    else:
        print("Pensez a ajouter l'entree dans app.py (ou relancez avec --register).")


if __name__ == "__main__":
    main()

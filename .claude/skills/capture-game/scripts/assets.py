"""Quick asset pass: unpacks the pictures, sprites, sounds, fonts and models from a game that get_game.py downloaded.

  nice -n 15 python3 .claude/skills/capture-game/scripts/assets.py SLUG [--upload] [--keep]

Reads output/game-capture/SLUG/source-data/ and writes, in the same game folder:
  art/files/            pictures exactly as the game ships them (sprite sheets included)
  art/pieces/SHEET/     each sprite cut out of a sprite sheet that came with a map of its pieces (TexturePacker/Phaser JSON, Spine/libGDX .atlas, Cocos .plist)
  art/unity-sprites/    Unity sprites; art/unity-textures/ Unity textures
  art/flash/            Flash pictures, shapes (SVG) and sprites
  art/embedded/         pictures written inside the code as base64
  sounds/  fonts/  models/  text-assets/
  sounds/fmod-BANK/     sounds unpacked from FMOD sound banks (needs vgmstream-cli)
  defold-files/         every file inside a Defold archive, by its real path where it can be worked out
  godot-files/          every file inside a Godot .pck, by its real path (scenes, compiled scripts, resources); pictures, sounds and fonts also go to art/, sounds/, fonts/
  art/contact-sheet-N.jpg   every picture at a glance, on a checked background
  assets.json           what was found, where it came from, and what could not be unpacked
--upload  copies the results, the game's files and the store page to gdrive:Game Captures/<Game name>/ (folders of more than 100 files go up as one .zip each,
          listed in ZIPPED.txt; rclone checks every file as it uploads), then deletes the Mac copy (keeps progress.json).
--keep    with --upload, keeps the Mac copy too.
--upload-only  uploads what an earlier run unpacked, without unpacking again.
Names stay as the game has them; sorting into folders such as "towers" or "dragons" is left for later.
"""
import argparse, base64, hashlib, json, plistlib, re, shutil, subprocess, sys, io, os
from pathlib import Path
from PIL import Image

ROOT = Path(__file__).resolve().parents[4]; OUT = ROOT / "output/game-capture"
IMG = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".avif", ".ktx", ".ktx2", ".basis", ".astc", ".pvr", ".dds"}
SND = {".mp3", ".ogg", ".wav", ".m4a", ".aac", ".opus", ".flac", ".weba"}
FNT = {".ttf", ".otf", ".woff", ".woff2", ".fnt", ".eot"}
MOD = {".glb", ".gltf", ".babylon", ".obj", ".fbx", ".dae", ".3ds", ".stl", ".bin"}
FFDEC = Path(os.environ.get("FFDEC_JAR") or Path.home() / "game-tools/ffdec/ffdec-cli.jar")
JAVA = os.environ.get("JAVA_BIN") or ("/opt/homebrew/opt/openjdk/bin/java" if Path("/opt/homebrew/opt/openjdk/bin/java").exists() else "java")


def safe(name):
    return re.sub(r"[^\w.\-]+", "_", name).strip("_")[:120] or "x"


def fetch(url, referer=None, timeout=120):
    """download one file as the game would get it. Some servers send a compressed copy (brotli/gzip) even when not asked;
    undo that so the saved file is the real one. A file that is itself .br/.gz (Unity builds) keeps its own compression."""
    import urllib.request
    from urllib.parse import urlparse, quote, unquote
    u = urlparse(url); url = u._replace(path=quote(unquote(u.path))).geturl()
    h = {"User-Agent": "capture-game/1.0", "Accept-Encoding": "identity"}
    if referer: h["Referer"] = referer
    r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)
    data = r.read(); enc = (r.headers.get("Content-Encoding") or "").lower()
    if enc == "br": data = __import__("brotli").decompress(data)
    elif enc in ("gzip", "x-gzip"): data = __import__("gzip").decompress(data)
    elif not enc and url.lower().endswith((".json", ".js", ".html", ".txt", ".xml")) and data[:1] not in (b"{", b"[", b"<", b"/", b"v", b"f", b"(", b"!", b"\""):
        for undo in (lambda b: __import__("brotli").decompress(b), lambda b: __import__("gzip").decompress(b)):
            try: data = undo(data); break
            except Exception: pass
    return data


class Pass:
    def __init__(s, slug):
        s.slug = slug; s.g = OUT / slug; s.src = s.g / "source-data"
        if not s.src.is_dir():
            if not (s.g / "store-page").is_dir(): sys.exit(f"No {s.src}. Run get_game.py first.")
            s.src.mkdir()
        s.rep = dict(game=slug, from_files=0, art={}, sounds=0, fonts=0, models=0, text_assets=0, sheets_cut=[], not_unpacked=[], notes=[])
        s.seen = set()

    def put(s, data, rel, kind, dedupe=True):
        """write bytes once per unique content (dedupe=False: raw copies of an engine's files, which may repeat what art/ or sounds/ hold)"""
        h = hashlib.sha1(data).hexdigest()
        if dedupe and h in s.seen: return None
        if dedupe: s.seen.add(h)
        p = s.g / rel; p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists(): p = p.with_name(p.stem + "-" + h[:6] + p.suffix)
        p.write_bytes(data)
        if kind == "art": k = rel.split("/")[1]; s.rep["art"][k] = s.rep["art"].get(k, 0) + 1
        elif kind in ("sounds", "fonts", "models", "text_assets"): s.rep[kind] += 1
        else: s.rep[kind] = s.rep.get(kind, 0) + 1
        return p

    @staticmethod
    def audio_only(f):
        import imageio_ffmpeg
        r = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(f)], capture_output=True, text=True)
        return "Audio:" in r.stderr and "Video:" not in r.stderr

    def files(s):
        return [f for f in s.src.rglob("*") if f.is_file()]

    # ---------- the game's file list from CrazyGames' own page ----------
    def loader_files(s):
        """CrazyGames' page lists a Unity game's files in "loaderConfig" (Unity 5.6: a module .json that lists the rest).
        get_game.py sometimes gets none of them (bridge-race: "The game loaded no files"; old Unity 5.6: only the loader).
        Fetch every listed file that is missing."""
        import urllib.request
        from urllib.parse import urljoin, urlparse, unquote, quote
        cfg = None
        for pg in (s.g / "store-page" / "next-data.json", s.g / "store-page" / "page.html"):
            if not pg.exists(): continue
            txt = pg.read_text(errors="ignore"); i = re.search(r'"loaderConfig"\s*:\s*\{', txt)
            if not i: continue
            try: cfg = json.JSONDecoder().raw_decode(txt[i.end() - 1:])[0]; break
            except Exception: continue
        if not isinstance(cfg, dict): return
        urls = []
        def walk(x):
            if isinstance(x, dict): [walk(v) for v in x.values()]
            elif isinstance(x, list): [walk(v) for v in x]
            elif isinstance(x, str) and re.match(r"https?://", x): urls.append(x)
        walk(cfg)
        def get(url):
            u = urlparse(url); safe_url = u._replace(path=quote(unquote(u.path))).geturl()
            return fetch(url, timeout=600)
        def dest(url):
            parts = [x for x in unquote(urlparse(url).path).split("/") if x]
            if parts and parts[0] == s.slug: parts = parts[2:] if len(parts) > 2 else parts[1:]
            return s.src.joinpath(*parts) if parts else None
        have = {f.name for f in s.files() if f.stat().st_size}
        todo = list(urls)
        while todo:
            url = todo.pop(0); d = dest(url)
            if d is None or "/unityloaders/" in url: continue
            if d.name in have:
                data = None
            else:
                try: data = get(url)
                except Exception as e: s.rep["notes"].append(f"{d.name}: listed by CrazyGames' page, fetch failed ({e})"); continue
                d.parent.mkdir(parents=True, exist_ok=True); d.write_bytes(data); have.add(d.name)
                s.rep.setdefault("refilled", []).append(str(d.relative_to(s.src))); s.rep.setdefault("_from_page", []).append(d.name)
            if d.suffix.lower() == ".json" and "moduleJsonUrl" in json.dumps(cfg):
                try:
                    m = json.loads(data or d.read_bytes())
                    todo += [urljoin(url, v) for k, v in m.items() if isinstance(v, str) and k.lower().endswith("url")]
                except Exception: pass
        if s.rep.get("refilled"): s.rep["notes"].append(f"fetched {len(s.rep['refilled'])} files listed on CrazyGames' page that the browser download missed")

    # ---------- empty downloads ----------
    def refill(s):
        """get_game.py sometimes saves a file with 0 bytes (seen: Construct .webp sheets). Fetch those again from the game's own address."""
        dl = s.g / "download.json"
        if not dl.exists(): return
        import urllib.request
        d = json.loads(dl.read_text()); base = d.get("base") or ""
        for rel, info in (d.get("files") or {}).items():
            f = s.src / rel
            if not f.is_file() or f.stat().st_size: continue
            url = info.get("url") if isinstance(info, dict) else None
            if not url: continue
            try:
                data = fetch(url, referer=base + "index.html", timeout=60)
                if data: f.write_bytes(data); s.rep.setdefault("refilled", []).append(rel)
            except Exception as e: s.rep["notes"].append(f"{rel}: empty download, fetch again failed ({e})")
        # Flash games run in Ruffle, which may not have loaded the .swf when get_game.py stopped
        if not any(s.src.rglob("*.swf")):
            for h in s.src.rglob("*.htm*"):
                for url in set(re.findall(r'https?://[^"\'\s]+?\.swf', h.read_text(errors="ignore"))):
                    try:
                        data = fetch(url)
                        (s.src / Path(url).name).write_bytes(data); s.rep.setdefault("refilled", []).append(Path(url).name)
                    except Exception as e: s.rep["notes"].append(f"{url}: fetch failed ({e})")
        n_empty = sum(1 for x in s.rep.get("refilled", []) if not x.endswith(".swf")) - len(s.rep.get("_from_page", []))
        if n_empty > 0: s.rep["notes"].append(f"{n_empty} files were saved empty by get_game.py and fetched again")

    # ---------- plain files ----------
    def real_names(s):
        """PlayCanvas keeps files as files/assets/<id>/1/<name>; its config.json gives each one's real name and type"""
        from urllib.parse import unquote
        m = {}
        for c in s.src.rglob("config.json"):
            try: a = json.loads(c.read_bytes()).get("assets")
            except Exception: continue
            if not isinstance(a, dict): continue
            for v in a.values():
                url = ((v.get("file") or {}).get("url") or "").split("?")[0] if isinstance(v, dict) else ""
                if url: m[unquote(url)] = f"{v.get('type','')}-{Path(v.get('name') or url).stem}{Path(unquote(url)).suffix}"
        return m

    def plain(s):
        names = s.real_names()
        for f in s.files():
            s.rep["from_files"] += 1
            r0 = str(f.relative_to(s.src)); ext = f.suffix.lower()
            rel = safe(names[r0]) if r0 in names else safe(r0.replace("/", "__"))
            if ext in IMG: s.put(f.read_bytes(), f"art/files/{rel}", "art")
            elif ext in SND or (ext == ".webm" and s.audio_only(f)): s.put(f.read_bytes(), f"sounds/{rel}", "sounds")
            elif ext in FNT: s.put(f.read_bytes(), f"fonts/{rel}", "fonts")
            elif ext in MOD and (ext != ".bin" or any(f.parent.glob("*.gltf"))): s.put(f.read_bytes(), f"models/{rel}", "models")

    # ---------- base64 inside code ----------
    def embedded(s):
        pat = re.compile(rb"data:(image|audio|font|application/(?:font|x-font)[\w\-]*)/?([\w.+\-]*);base64,([A-Za-z0-9+/=]{200,})")
        n = 0
        for f in s.files():
            if f.suffix.lower() not in {".js", ".css", ".html", ".json", ".htm"} or f.stat().st_size > 60e6: continue
            for m in pat.finditer(f.read_bytes()):
                kind, sub, b64 = m.group(1).decode(), m.group(2).decode(), m.group(3)
                try: data = base64.b64decode(b64 + b"=" * (-len(b64) % 4))
                except Exception: continue
                ext = {"svg+xml": ".svg", "jpeg": ".jpg", "mpeg": ".mp3", "x-wav": ".wav"}.get(sub, "." + (sub or "bin"))
                n += 1; name = f"{safe(f.stem)}-{n:04d}{ext}"
                if kind == "image": s.put(data, f"art/embedded/{name}", "art")
                elif kind == "audio": s.put(data, f"sounds/embedded-{name}", "sounds")
                else: s.put(data, f"fonts/embedded-{name}", "fonts")

    # ---------- sprite sheets with a map ----------
    def find_image(s, near, name):
        for c in [near.parent / name, *s.src.rglob(Path(name).name)]:
            if c.is_file(): return c
        return s.fetch_beside(near, name)

    def fetch_beside(s, near, name):
        """a sheet map names a picture the game had not loaded yet: fetch it from the same folder on the game's server"""
        dl = s.g / "download.json"
        if not dl.exists() or not name: return None
        import urllib.request
        from urllib.parse import urljoin
        info = (json.loads(dl.read_text()).get("files") or {}).get(str(near.relative_to(s.src)))
        url = info.get("url") if isinstance(info, dict) else None
        if not url: return None
        dst = near.parent / name
        try:
            data = fetch(urljoin(url, name), timeout=60)
        except Exception: return None
        if not data: return None
        dst.parent.mkdir(parents=True, exist_ok=True); dst.write_bytes(data)
        s.rep.setdefault("refilled", []).append(str(dst.relative_to(s.src)))
        if dst.suffix.lower() in IMG: s.put(data, f"art/files/{safe(str(dst.relative_to(s.src)).replace('/', '__'))}", "art")
        return dst

    def cut(s, img, frames, sheet):
        """frames: list of dict(name,x,y,w,h,rot,ox,oy,sw,sh)"""
        try: im = Image.open(img).convert("RGBA")
        except Exception: return 0
        k = 0; d = f"art/pieces/{safe(sheet)}"
        for fr in frames:
            x, y, w, h = int(fr["x"]), int(fr["y"]), int(fr["w"]), int(fr["h"])
            if w <= 0 or h <= 0: continue
            if fr.get("rot"):
                piece = im.crop((x, y, x + h, y + w)).rotate(fr.get("rot_dir", 90), expand=True)
            else: piece = im.crop((x, y, x + w, y + h))
            sw, sh = int(fr.get("sw") or piece.width), int(fr.get("sh") or piece.height)
            if (sw, sh) != piece.size and sw >= piece.width and sh >= piece.height:
                full = Image.new("RGBA", (sw, sh), (0, 0, 0, 0)); full.paste(piece, (int(fr.get("ox", 0)), int(fr.get("oy", 0)))); piece = full
            b = io.BytesIO(); piece.save(b, "PNG")
            if s.put(b.getvalue(), f"{d}/{safe(fr['name'].rsplit('.',1)[0] if fr['name'].lower().endswith(('.png','.jpg','.webp')) else fr['name'])}.png", "art"): k += 1
        if k: s.rep["sheets_cut"].append(dict(sheet=sheet, image=str(img.relative_to(s.src)) if s.src in img.parents else sheet, pieces=k))
        return k

    def sheets(s):
        for f in s.files():
            ext = f.suffix.lower()
            try:
                if ext == ".json" and f.stat().st_size < 30e6:
                    j = json.loads(f.read_bytes())
                    groups = []
                    if isinstance(j, dict) and "frames" in j and isinstance(j.get("meta"), dict) and j["meta"].get("image"):
                        groups = [(j["meta"]["image"], j["frames"])]
                    elif isinstance(j, dict) and isinstance(j.get("textures"), list):
                        groups = [(t.get("image"), t.get("frames")) for t in j["textures"] if isinstance(t, dict) and t.get("image")]
                    for imgname, frames in groups:
                        img = s.find_image(f, imgname)
                        if not img: s.rep["not_unpacked"].append(f"{f.name}: sheet image {imgname} not downloaded"); continue
                        items = frames.items() if isinstance(frames, dict) else [(fr.get("filename") or fr.get("name") or str(i), fr) for i, fr in enumerate(frames or [])]
                        out = []
                        for name, fr in items:
                            r = fr.get("frame") or {}
                            if not r: continue
                            sss = fr.get("spriteSourceSize") or {}; ss = fr.get("sourceSize") or {}
                            out.append(dict(name=name, x=r["x"], y=r["y"], w=r["w"], h=r["h"], rot=bool(fr.get("rotated")), rot_dir=90,
                                            ox=sss.get("x", 0), oy=sss.get("y", 0), sw=ss.get("w"), sh=ss.get("h")))
                        s.cut(img, out, f"{f.stem}-{Path(imgname).stem}")
                elif ext == ".atlas":
                    s.spine(f)
                elif ext == ".plist":
                    p = plistlib.loads(f.read_bytes()); fr = p.get("frames"); meta = p.get("metadata") or {}
                    if not isinstance(fr, dict): continue
                    img = s.find_image(f, meta.get("textureFileName") or meta.get("realTextureFileName") or f.with_suffix(".png").name)
                    if not img: s.rep["not_unpacked"].append(f"{f.name}: sheet image not downloaded"); continue
                    nums = lambda t: [float(v) for v in re.findall(r"-?\d+\.?\d*", str(t))]
                    out = []
                    for name, d in fr.items():
                        r = nums(d.get("frame") or d.get("textureRect") or "")
                        if len(r) < 4: continue
                        src = nums(d.get("sourceSize") or d.get("spriteSourceSize") or "")
                        out.append(dict(name=name, x=r[0], y=r[1], w=r[2], h=r[3], rot=bool(d.get("rotated") or d.get("textureRotated")), rot_dir=90,
                                        sw=src[0] if src else None, sh=src[1] if src else None))
                    s.cut(img, out, f.stem)
            except Exception as e:
                if ext in (".atlas", ".plist"): s.rep["not_unpacked"].append(f"{f.name}: {str(e)[:80]}")

    # ---------- engine project data that maps pieces of a sheet ----------
    def engine_sheets(s):
        for f in s.files():
            if f.suffix.lower() != ".json" or f.stat().st_size > 60e6: continue
            try: j = json.loads(f.read_bytes())
            except Exception: continue
            try:
                if isinstance(j, dict) and isinstance(j.get("project"), list): s.construct(f, j["project"])
                elif isinstance(j, dict) and isinstance(j.get("assets"), dict): s.playcanvas(f, j["assets"])
                elif isinstance(j, list) and len(j) > 2 and isinstance(j[1], list) and "/import/" in str(f): s.cocos(f, j)
            except Exception as e: s.rep["notes"].append(f"{f.name}: sheet data not read ({str(e)[:80]})")

    def construct(s, f, proj):
        """Construct 3 data.json: object type = [name, plugin, ..., animations]; animation = [name, speed, loop, ..., frames];
        frame = [image path, size, x, y, w, h, ...]"""
        groups = {}
        def walk(x, owner, anim):
            if not isinstance(x, list): return
            if len(x) > 7 and isinstance(x[0], str) and isinstance(x[7], list) and x[7] and isinstance(x[7][0], list) and x[7][0] and isinstance(x[7][0][0], str) and x[7][0][0].startswith("images/"):
                for i, fr in enumerate(x[7]):
                    if len(fr) > 5 and all(isinstance(v, (int, float)) for v in fr[2:6]):
                        groups.setdefault(fr[0], []).append(dict(name=f"{owner}-{x[0]}-{i:02d}", x=fr[2], y=fr[3], w=fr[4], h=fr[5]))
                return
            name = x[0] if x and isinstance(x[0], str) and not x[0].startswith("images/") else owner
            for y in x: walk(y, name, anim)
        walk(proj, "x", None)
        for img, frames in groups.items():
            im = s.find_image(f, img)
            if im: s.cut(im, frames, "construct-" + Path(img).stem)
            else: s.rep["not_unpacked"].append(f"{img}: sheet image not downloaded")

    def playcanvas(s, f, assets):
        for a in assets.values():
            if not isinstance(a, dict) or a.get("type") != "textureatlas": continue
            fr = (a.get("data") or {}).get("frames") or {}
            if len(fr) < 2: continue
            url = ((a.get("file") or {}).get("url") or "").split("?")[0]
            from urllib.parse import unquote
            im = s.src / unquote(url)
            if not im.is_file(): im = s.find_image(f, Path(unquote(url)).name)
            if not im: s.rep["not_unpacked"].append(f"{a.get('name')}: atlas image not downloaded"); continue
            H = Image.open(im).height
            out = [dict(name=v.get("name") or k, x=v["rect"][0], y=H - v["rect"][1] - v["rect"][3], w=v["rect"][2], h=v["rect"][3]) for k, v in fr.items() if v.get("rect")]
            s.cut(im, out, "playcanvas-" + Path(a.get("name") or k).stem)

    def cocos(s, f, pack):
        """Cocos Creator 2.x packed import file: shared ids in pack[1]; a SpriteFrame is [[{name, rect, rotated, ...}], ..., [index of its texture]]"""
        B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"; V = {c: i for i, c in enumerate(B64)}; HX = "0123456789abcdef"
        def dec(u):
            if len(u) != 22: return u
            o = list(u[:2])
            for i in range(2, 22, 2):
                l, r = V[u[i]], V[u[i + 1]]; o += [HX[l >> 2], HX[((l & 3) << 2) | (r >> 4)], HX[r & 15]]
            h = "".join(o); return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
        ids = pack[1]; native = f.parents[2] / "native"; groups = {}
        def tex(k):
            if not isinstance(k, int) or k >= len(ids) or not isinstance(ids[k], str): return None
            u = dec(ids[k]); return next((c for c in native.glob(f"{u[:2]}/{u}*") if c.suffix.lower() in IMG), None)
        def walk(x):
            if not isinstance(x, list): return
            if x and isinstance(x[0], list) and x[0] and isinstance(x[0][0], dict) and "rect" in x[0][0] and "name" in x[0][0]:
                d = x[0][0]; last = x[-1] if isinstance(x[-1], list) and x[-1] else None
                im = tex(last[0]) if last else None
                if im and len(d["rect"]) == 4:
                    r = d["rect"]; osz = d.get("originalSize") or [None, None]
                    groups.setdefault(im, []).append(dict(name=d["name"], x=r[0], y=r[1], w=r[2], h=r[3], rot=bool(d.get("rotated")), rot_dir=90))
                return
            for y in x: walk(y)
        walk(pack)
        for im, frames in groups.items():
            if len(frames) > 1 or (frames and Image.open(im).size != (frames[0]["w"], frames[0]["h"])):
                s.cut(im, frames, "cocos-" + im.stem[:12])

    def spine(s, f):
        lines = f.read_text(errors="ignore").splitlines(); page = None; cur = None; out = []
        def flush():
            if page and out: s.cut(page, out, f"{f.stem}-{page.stem}")
        for raw in lines + [""]:
            line = raw.strip()
            if not line:
                continue
            if ":" not in line and not raw.startswith((" ", "\t")):
                if re.search(r"\.(png|jpg|webp)$", line, re.I):
                    flush(); out = []; page = s.find_image(f, line); cur = None
                else:
                    cur = dict(name=line, x=0, y=0, w=0, h=0); out.append(cur)
                continue
            k, v = [t.strip() for t in line.split(":", 1)]
            nums = [int(float(t)) for t in re.findall(r"-?\d+\.?\d*", v)]
            if cur is None: continue
            if k == "xy": cur["x"], cur["y"] = nums[:2]
            elif k == "size": cur["w"], cur["h"] = nums[:2]
            elif k == "bounds": cur["x"], cur["y"], cur["w"], cur["h"] = nums[:4]
            elif k == "rotate": cur["rot"] = v not in ("false", "0"); cur["rot_dir"] = -90 if v in ("true", "90") else (-int(nums[0]) if nums else -90)
            elif k == "orig" and len(nums) >= 2: cur["sw"], cur["sh"] = nums[:2]
            elif k == "offset" and len(nums) >= 2: cur["ox"], cur["oy"] = nums[0], 0
            elif k == "offsets" and len(nums) >= 4: cur["ox"], cur["oy"], cur["sw"], cur["sh"] = nums[:4]
        for fr in out:  # rotated regions are stored with width/height of the unrotated piece
            if fr.get("rot"): fr["w"], fr["h"] = fr["w"], fr["h"]
        flush()

    # ---------- Unity ----------
    def unity(s):
        cands = [f for f in s.files() if re.search(r"\.(data|unityweb|bundle|assets|unity3d)(\.br|\.gz)?$|\.data\.unityweb$", f.name, re.I)
                 and not re.search(r"\.(asm\.(code|memory|framework)|wasm\.(code|framework))\.unityweb$", f.name, re.I)]
        if not cands: return
        try:
            import UnityPy
        except ImportError:
            s.rep["not_unpacked"].append("Unity files found but UnityPy is not installed"); return
        import struct
        def inner(b):
            """a Unity web build's .data is a container (UnityWebData1.0) of many files; open each on its own,
            so one file newer than UnityPy can read does not lose the rest"""
            if not b.startswith(b"UnityWebData1.0"): return [b]
            hs = struct.unpack_from("<I", b, 16)[0]; p = 20; out = []
            while p < hs:
                off, size, nl = struct.unpack_from("<III", b, p); p += 12 + nl; out.append(b[off:off + size])
            return out
        for f in cands:
            data = f.read_bytes(); envs = []; failed = 0
            for dec in (lambda b: b, lambda b: __import__("brotli").decompress(b), lambda b: __import__("gzip").decompress(b)):
                try: raw = dec(data)
                except Exception: continue
                try:
                    env = UnityPy.load(raw)
                    if env.objects: envs = [env]; break
                except Exception: pass
                if raw.startswith(b"UnityWebData1.0"):
                    for part in inner(raw):
                        try:
                            e = UnityPy.load(part)
                            if e.objects: envs.append(e)
                        except Exception: failed += 1
                    if envs: break
            if not envs:
                s.rep["not_unpacked"].append(f"{f.name}: Unity file could not be opened"); continue
            if failed: s.rep["not_unpacked"].append(f"{f.name}: {failed} files inside could not be opened (often a Unity version newer than UnityPy reads)")
            n = 0
            for o in (o for e in envs for o in e.objects):
                t = o.type.name
                try:
                    if t in ("Sprite", "Texture2D"):
                        d = o.read(); name = safe(getattr(d, "m_Name", "") or getattr(d, "name", "") or f"{t}-{o.path_id}")
                        im = d.image
                        if im is None or im.width * im.height <= 4: continue
                        b = io.BytesIO(); im.save(b, "PNG")
                        s.put(b.getvalue(), f"art/unity-{'sprites' if t == 'Sprite' else 'textures'}/{name}.png", "art"); n += 1
                    elif t == "AudioClip":
                        d = o.read()
                        for nm, wav in d.samples.items(): s.put(wav, f"sounds/{safe(nm)}" + ("" if nm.lower().endswith(".wav") else ".wav"), "sounds")
                    elif t == "Font":
                        d = o.read(); fd = bytes(getattr(d, "m_FontData", b"") or b"")
                        if fd: s.put(fd, f"fonts/{safe(d.m_Name)}" + (".otf" if fd[:4] == b"OTTO" else ".ttf"), "fonts")
                    elif t == "TextAsset":
                        d = o.read(); sc = d.m_Script
                        data2 = sc.encode("utf-8", "surrogateescape") if isinstance(sc, str) else bytes(sc)
                        s.put(data2, f"text-assets/{safe(d.m_Name)}.txt", "text_assets")
                    elif t == "Mesh":
                        d = o.read(); obj = d.export()
                        if obj and len(obj) > 200: s.put(obj.encode(), f"models/{safe(d.m_Name)}.obj", "models")
                except Exception as e:
                    s.rep.setdefault("unity_errors", 0); s.rep["unity_errors"] += 1
            s.rep["notes"].append(f"Unity: {f.name} unpacked ({n} pictures)")

    # ---------- Flash ----------
    def flash(s):
        swfs = [f for f in s.files() if f.suffix.lower() == ".swf"]
        if not swfs: return
        if not FFDEC.exists(): s.rep["not_unpacked"].append("Flash .swf found but the JPEXS unpacker (~/game-tools/ffdec/ffdec-cli.jar, with Java from brew openjdk) is not installed"); return
        for f in swfs:
            tmp = s.g / "_ffdec" / safe(f.stem)
            env = {**os.environ, "PATH": (str(Path(JAVA).parent) + ":" if os.path.isabs(JAVA) else "") + os.environ.get("PATH", "")}
            fmt = "shape:svg,morphshape:svg,sprite:png,image:png_gif_jpeg,sound:mp3_wav,font:ttf,text:plain"
            # everything but animation frames first (quick); then every frame of every sprite, which can take an hour on big games
            for what, limit in (("image,shape,sound,font,text", 1800), ("sprite", 5400)):
                try: r = subprocess.run([JAVA, "-jar", str(FFDEC), "-format", fmt, "-export", what, str(tmp), str(f)], capture_output=True, text=True, timeout=limit, env=env)
                except subprocess.TimeoutExpired:
                    r = None; s.rep["not_unpacked"].append(f"{f.name}: JPEXS stopped after {limit // 60} min while exporting {what}; what it wrote before that is kept")
            if not tmp.exists(): s.rep["not_unpacked"].append(f"{f.name}: JPEXS failed: {((r.stderr or r.stdout) if r else '')[-200:]}"); continue
            for p in tmp.rglob("*"):
                if not p.is_file(): continue
                part = p.relative_to(tmp).parts[0]; ext = p.suffix.lower(); rel = safe("__".join(p.relative_to(tmp).parts[1:]))
                if ext in SND: s.put(p.read_bytes(), f"sounds/{safe(f.stem)}__{rel}", "sounds")
                elif ext in FNT: s.put(p.read_bytes(), f"fonts/{safe(f.stem)}__{rel}", "fonts")
                elif ext in IMG: s.put(p.read_bytes(), f"art/flash/{part}/{rel}", "art")
                elif ext == ".txt": s.put(p.read_bytes(), f"text-assets/{safe(f.stem)}__{rel}", "text_assets")
            shutil.rmtree(s.g / "_ffdec", ignore_errors=True)

    # ---------- Godot (.pck) ----------
    @staticmethod
    def _ogg_crc(data):
        crc = 0
        for byte in data:
            crc ^= byte << 24
            for _ in range(8): crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
        return crc

    def _ogg_from_pages(s, pages, granules):
        """Godot 4 keeps Ogg Vorbis as packets grouped by page plus each page's granule position: write them back as a real .ogg"""
        import struct
        out = bytearray(); serial = 0x47445043
        for n, (pk, gp) in enumerate(zip(pages, granules)):
            seg = []
            for p in pk: seg += [255] * (len(p) // 255) + [len(p) % 255]
            flags = (2 if n == 0 else 0) | (4 if n == len(pages) - 1 else 0)
            head = b"OggS" + bytes([0, flags]) + struct.pack("<qIII", gp, serial, n, 0) + bytes([len(seg)]) + bytes(seg)
            page = bytearray(head + b"".join(pk))
            page[22:26] = struct.pack("<I", s._ogg_crc(page)); out += page
        return bytes(out)

    def _godot4_ogg(s, d):
        import struct
        i = d.find(b"\x01vorbis")
        if i < 24: return None
        p = i - 24
        t, npages = struct.unpack_from("<II", d, p); p += 8
        pages = []
        for _ in range(npages):
            t, cnt = struct.unpack_from("<II", d, p); p += 8; pk = []
            for _ in range(cnt):
                t2, ln = struct.unpack_from("<II", d, p); p += 8; pk.append(d[p:p + ln]); p += ln + (-ln % 4)
            pages.append(pk)
        t, cnt = struct.unpack_from("<II", d, p)
        if cnt != npages: p += 4; t, cnt = struct.unpack_from("<II", d, p)    # skip the property-name index before granule_positions
        p += 8
        if cnt != npages: return None
        gran = list(struct.unpack_from(f"<{cnt}q", d, p))
        return s._ogg_from_pages(pages, gran)

    @staticmethod
    def _rscc(d):
        """Godot compressed resource: RSCC, mode, block size, total size, block sizes, blocks"""
        import struct, zlib
        mode, bs, total = struct.unpack_from("<III", d, 4); nb = total // bs + 1
        sizes = struct.unpack_from(f"<{nb}I", d, 16); p = 16 + 4 * nb; out = bytearray()
        for sz in sizes:
            blk = d[p:p + sz]; p += sz
            if mode == 2: import zstandard; out += zstandard.ZstdDecompressor().decompress(blk, max_output_size=bs)
            elif mode == 1: out += zlib.decompress(blk, -15) if blk[:1] != b"\x78" else zlib.decompress(blk)
            elif mode == 3: out += zlib.decompress(blk, 31)
            elif mode == 4: out += __import__("brotli").decompress(blk)
            else: raise ValueError(f"compression mode {mode}")
        return bytes(out[:total])

    def godot(s):
        import struct, gzip
        for f in s.files():
            if f.suffix.lower() != ".pck": continue
            b = f.read_bytes()
            if b[:2] == b"\x1f\x8b": b = gzip.decompress(b)
            if b[:4] != b"GDPC":
                j = b.rfind(b"GDPC")                      # a pack can sit at the end of an executable
                if j < 0: s.rep["not_unpacked"].append(f"{f.name}: not a Godot pack"); continue
                b = b[j:]
            ver, major, minor, patch = struct.unpack_from("<IIII", b, 4)
            if ver >= 2:
                flags, base = struct.unpack_from("<IQ", b, 20); p = 32 + 64
                if flags & 1: s.rep["not_unpacked"].append(f"{f.name}: Godot pack is encrypted"); continue
            else: flags, base, p = 0, 0, 16 + 64
            n = struct.unpack_from("<I", b, p)[0]; p += 4; ents = []
            for _ in range(n):
                ln = struct.unpack_from("<I", b, p)[0]; p += 4; path = b[p:p + ln].rstrip(b"\0").decode("utf-8", "replace"); p += ln
                off, size = struct.unpack_from("<QQ", b, p); p += 32
                if ver >= 2: p += 4
                ents.append((path, off + base, size))
            s.rep["notes"].append(f"{f.name}: Godot {major}.{minor}.{patch} pack, {n} files (all saved in godot-files/)")
            pics = snd = fonts = 0
            for path, off, size in ents:
                d = b[off:off + size]; rel = path.replace("res://", "").lstrip("/")
                s.put(d, f"godot-files/{rel}", "godot_files", dedupe=False)
                stem = re.sub(r"(\.\w+)?-[0-9a-f]{32}$", "", Path(rel).stem)      # "Bomb.webp-d801…" -> "Bomb"
                ext = Path(rel).suffix.lower()
                try:
                    if ext in (".ctex", ".stex", ".tex"):
                        for m in re.finditer(rb"RIFF(....)WEBP|\x89PNG\r\n\x1a\n|\xff\xd8\xff", d):
                            if m.group(0).startswith(b"RIFF"):
                                img = d[m.start():m.start() + 8 + struct.unpack("<I", m.group(1))[0]]; e = ".webp"
                            elif m.group(0).startswith(b"\x89PNG"):
                                img = d[m.start():d.find(b"IEND", m.start()) + 8]; e = ".png"
                            else: img = d[m.start():d.find(b"\xff\xd9", m.start()) + 2]; e = ".jpg"
                            if s.put(img, f"art/godot/{safe(stem)}{e}", "art"): pics += 1
                            break                                   # the first one is the full size; the rest are smaller mipmaps
                    elif ext == ".oggvorbisstr":
                        ogg = s._godot4_ogg(d)
                        if ogg and s.put(ogg, f"sounds/{safe(stem)}.ogg", "sounds"): snd += 1
                    elif ext in (".oggstr", ".mp3str") or (ext == ".res" and (b"OggS" in d or b"ID3" in d[:2000])):
                        i = d.find(b"OggS") if b"OggS" in d else d.find(b"ID3")
                        if i >= 0 and s.put(d[i:], f"sounds/{safe(stem)}{'.ogg' if d[i:i+4] == b'OggS' else '.mp3'}", "sounds"): snd += 1
                    elif ext == ".sample" or (b"RIFF" in d[:64] and b"WAVE" in d[:64]):
                        i = d.find(b"RIFF")
                        if i >= 0 and d[i + 8:i + 12] == b"WAVE" and s.put(d[i:], f"sounds/{safe(stem)}.wav", "sounds"): snd += 1
                    elif ext == ".fontdata" or ext in (".ttf", ".otf"):
                        dd = s._rscc(d) if d[:4] == b"RSCC" else d
                        # the font file is stored as a byte array: type 31, length, then the font itself
                        for m in re.finditer(rb"\x1f\x00\x00\x00(....)(\x00\x01\x00\x00|OTTO|true|wOFF|wOF2)", dd, re.S):
                            ln = struct.unpack("<I", m.group(1))[0]
                            if 100 < ln <= len(dd) - m.start(2):
                                e = {b"OTTO": ".otf", b"wOFF": ".woff", b"wOF2": ".woff2"}.get(m.group(2), ".ttf")
                                if s.put(dd[m.start(2):m.start(2) + ln], f"fonts/{safe(stem)}{e}", "fonts"): fonts += 1
                                break
                except Exception as e:
                    s.rep["notes"].append(f"{rel}: not unpacked ({str(e)[:60]})")
            s.rep["notes"].append(f"Godot: {pics} pictures, {snd} sounds, {fonts} fonts taken out of the pack's files")

    # ---------- Defold (game.arci + game.arcd + game.dmanifest) ----------
    @staticmethod
    def _pb(buf):
        """minimal protobuf reader: [(field, wiretype, value)]"""
        i = 0; out = []
        def var():
            nonlocal i; r = sh = 0
            while True:
                b = buf[i]; i += 1; r |= (b & 0x7f) << sh; sh += 7
                if b < 0x80: return r
        while i < len(buf):
            k = var(); f, w = k >> 3, k & 7
            if w == 0: out.append((f, w, var()))
            elif w == 2: l = var(); out.append((f, w, buf[i:i + l])); i += l
            elif w == 1: out.append((f, w, buf[i:i + 8])); i += 8
            elif w == 5: out.append((f, w, buf[i:i + 4])); i += 4
            else: raise ValueError(f"wire type {w}")
            if i > len(buf): raise ValueError("past the end")
        return out

    @staticmethod
    def _defold_hash(data):
        """Defold's dmHashString64 (incremental MurmurHash64A): how it names files once release builds drop the names"""
        M = 0xFFFFFFFFFFFFFFFF; m = 0xc6a4a7935bd1e995
        def mix(h, k):
            k = (k * m) & M; k ^= k >> 47; k = (k * m) & M; h = (h * m) & M; return h ^ k
        h = 0; n = len(data) // 8
        for i in range(n): h = mix(h, int.from_bytes(data[8 * i:8 * i + 8], "little"))
        h = mix(h, int.from_bytes(data[8 * n:], "little")); h = mix(h, len(data))
        h ^= h >> 47; h = (h * m) & M; return h ^ (h >> 47)

    def _defold_texture(s, d):
        """.texturec -> PIL image of the full-size picture, or a reason it could not be read"""
        import struct
        P = s._pb
        L = struct.unpack_from("<I", d)[0]
        if 0 < L < len(d) and d[4:5] == b"\x0a":                 # newer: header length, header, then the pixels
            img = dict(); offs = []; sizes = []
            for f, w, v in P(P(d[4:4 + L])[0][2]):
                if f == 8: offs.append(v)
                elif f == 9: sizes.append(v)
                elif f not in img: img[f] = v
            W, H, fmt, comp = img.get(1), img.get(2), img.get(7, 2), img.get(10, 0)
            body = d[4 + L:]; raw = body[(offs or [0])[0]:(offs or [0])[0] + (sizes or [len(body)])[0]]
        else:                                                    # older: everything in one protobuf
            img = {}
            for f, w, v in P(P(d)[0][2]):
                if f not in img: img[f] = v
            W, H, fmt, comp, raw = img.get(1), img.get(2), img.get(5, 2), img.get(9, 0), img.get(8, b"")
        up = Image.FLIP_TOP_BOTTOM                               # Defold stores pictures bottom row first, as the graphics card reads them
        if comp in (1, 2) or raw[:4] == b"RIFF": return Image.open(io.BytesIO(raw)).convert("RGBA").transpose(up)
        if comp in (3, 4): return f"Basis-compressed texture ({W}x{H})"
        mode = {0: ("L", 1), 1: ("RGB", 3), 2: ("RGBA", 4)}.get(fmt)
        if not mode: return f"GPU-compressed texture format {fmt} ({W}x{H})"
        if len(raw) < W * H * mode[1]: return f"texture data shorter than {W}x{H}"
        return Image.frombytes(mode[0], (W, H), raw[:W * H * mode[1]]).convert("RGBA").transpose(up)

    def defold(s):
        import struct
        P = s._pb
        idx = next((f for f in s.files() if re.fullmatch(r"game\d*\.arci", f.name)), None)
        if not idx: return
        folder = idx.parent; listing = folder / "archive_files.json"
        def whole(name):                                         # the loader may split a file into pieces
            if listing.exists():
                for c in json.loads(listing.read_text()).get("content", []):
                    if c.get("name") == name:
                        return b"".join((folder / p["name"]).read_bytes() for p in sorted(c["pieces"], key=lambda p: p["offset"]))
            f = folder / name
            return f.read_bytes() if f.exists() else b""
        arci, arcd, man = whole("game.arci") or idx.read_bytes(), whole("game.arcd"), whole("game.dmanifest")
        if not arcd: s.rep["not_unpacked"].append("Defold archive: game.arcd not downloaded"); return
        import lz4.block
        ver, _, _, n, eoff, hoff, hlen = struct.unpack_from(">IIQIIII", arci)
        slot = (eoff - hoff) // max(n, 1)
        by_sha = {}                                              # content hash -> path hash, from the manifest
        try:
            for f, w, v in P([v for f, w, v in P(man) if f == 1][0]):
                if f == 3:
                    e = P(v); dig = [x[2] for x in P([x[2] for x in e if x[0] == 1][0]) if x[0] == 1][0]
                    url = [x[2] for x in e if x[0] == 2]; uh = [x[2] for x in e if x[0] == 3]
                    by_sha[dig] = (url[0].decode() if url and url[0] else None, uh[0] if uh else None)
        except Exception: s.rep["notes"].append("Defold manifest not read; files keep their hash names")
        files = []; enc = 0
        for k in range(n):
            off, size, csize, flags = struct.unpack_from(">IIII", arci, eoff + 16 * k)
            dig = arci[hoff + slot * k:hoff + slot * k + hlen]
            if flags & 1: enc += 1; continue
            d = arcd[off:off + (csize if csize != 0xFFFFFFFF else size)]
            if csize != 0xFFFFFFFF and csize < size:
                try: d = lz4.block.decompress(d, uncompressed_size=size)
                except Exception: s.rep["notes"].append(f"Defold entry {k}: could not decompress"); continue
            files.append((dig, d))
        # names: hash every resource path mentioned anywhere and match it to the manifest's path hashes
        mentioned = set()
        for _, d in files: mentioned.update(re.findall(rb"/[\w./\-]+\.\w+c\b", d))
        by_hash = {s._defold_hash(p): p.decode() for p in mentioned}
        named = []
        for dig, d in files:
            url, uh = by_sha.get(dig, (None, None))
            named.append((url or by_hash.get(uh) or f"/_unnamed/{dig.hex()[:16]}", d))
        s.rep["notes"].append(f"Defold archive: {len(named)} files, {sum(1 for p, _ in named if not p.startswith('/_unnamed'))} with their real path" + (f"; {enc} encrypted files skipped" if enc else ""))
        textures = {}; pics = snd = 0
        for path, d in named:
            s.put(d, f"defold-files/{path.lstrip('/')}", "defold_files", dedupe=False)
            stem = safe(Path(path).stem)
            if d[:4] == b"OggS": snd += bool(s.put(d, f"sounds/{stem}.ogg", "sounds"))
            elif d[:4] == b"RIFF" and d[8:12] == b"WAVE": snd += bool(s.put(d, f"sounds/{stem}.wav", "sounds"))
            elif path.endswith(".texturec") or (path.startswith("/_unnamed") and len(d) > 4096 and d[4:5] == b"\x0a"):
                try: im = s._defold_texture(d)
                except Exception as e: im = f"not read ({str(e)[:60]})"
                if isinstance(im, str):
                    if not path.startswith("/_unnamed") or "compressed" in im: s.rep["not_unpacked"].append(f"{path}: {im}")
                    continue
                textures[path] = im; b = io.BytesIO(); im.save(b, "PNG")
                pics += bool(s.put(b.getvalue(), f"art/defold-textures/{stem}.png", "art"))
        # atlases: each animation's frames are rectangles on a texture
        for path, d in named:
            if not path.endswith(".texturesetc"): continue
            try:
                t = P(d); tex = next(v.decode() for f, w, v in t if f == 1 and w == 2)
                im = textures.get(tex)
                if im is None: continue
                uv = next((v for f, w, v in t if f == 14 and w == 2), b"")
                fidx = [v for f, w, v in t if f == 13 and w == 0]
                quads = [struct.unpack_from("<8f", uv, 32 * i) for i in range(len(uv) // 32)]
                k = 0; sheet = "defold-" + safe(Path(path).stem)
                for f, w, v in t:
                    if f != 5 or w != 2: continue
                    a = {}; aid = "x"
                    for x, wy, y in P(v):
                        if x == 1: aid = y.decode("utf-8", "replace")
                        else: a.setdefault(x, y)
                    st, en = a.get(4, 0), a.get(5, 0)
                    for j, fr in enumerate(range(st, en)):
                        q = quads[fidx[fr] if fr < len(fidx) else fr] if quads else None
                        if not q: continue
                        us, vs = q[0::2], q[1::2]
                        box = (round(min(us) * im.width), round((1 - max(vs)) * im.height), round(max(us) * im.width), round((1 - min(vs)) * im.height))
                        if box[2] <= box[0] or box[3] <= box[1]: continue
                        piece = im.crop(box)
                        if abs(q[0] - q[2]) > 1e-6: piece = piece.rotate(90, expand=True)   # packed sideways
                        b = io.BytesIO(); piece.save(b, "PNG")
                        k += bool(s.put(b.getvalue(), f"art/pieces/{sheet}/{safe(aid if en - st == 1 else f'{aid}-{j:02d}')}.png", "art"))
                if k: s.rep["sheets_cut"].append(dict(sheet=sheet, image=tex, pieces=k))
            except Exception as e:
                s.rep["notes"].append(f"{path}: atlas not cut ({str(e)[:60]})")
        s.rep["notes"].append(f"Defold: {pics} textures and {snd} sounds")

    # ---------- FMOD sound banks (many Unity games keep their sounds here, not in Unity's own files) ----------
    def fmod(s):
        banks = [f for f in s.files() if f.suffix.lower() in (".bank", ".fsb") and not f.name.lower().endswith(".strings.bank")]
        if not banks: return
        exe = os.environ.get("VGMSTREAM_CLI") or shutil.which("vgmstream-cli")
        if not exe:
            s.rep["not_unpacked"].append(f"{len(banks)} FMOD sound banks: vgmstream-cli is not installed"); return
        import tempfile
        for b in banks:
            with tempfile.TemporaryDirectory() as tmp:
                r = subprocess.run([exe, "-S", "0", "-o", f"{tmp}/?n.wav", str(b)], capture_output=True, text=True, timeout=1800)
                outs = sorted(Path(tmp).glob("*.wav"))
                if not outs:
                    s.rep["not_unpacked"].append(f"{b.name}: FMOD bank, no sounds came out ({(r.stderr or r.stdout).strip()[-80:]})"); continue
                for w in outs: s.put(w.read_bytes(), f"sounds/fmod-{safe(b.stem)}/{safe(w.name)}", "sounds")
                s.rep["notes"].append(f"{b.name}: {len(outs)} sounds out of an FMOD bank, saved as .wav with the names the game gives them")

    # ---------- other engines ----------
    def others(s):
        for f in s.files():
            if f.name == "game.unx" or f.suffix.lower() == ".unx": s.rep["not_unpacked"].append(f"{f.name}: GameMaker data; textures are usually also shipped as PNG files")

    # ---------- contact sheets ----------
    def sheets_view(s):
        pics = sorted(p for p in (s.g / "art").rglob("*") if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"} and not p.name.startswith("contact-sheet"))
        T, C, per = 128, 12, 144
        for i in range(0, len(pics), per):
            chunk = pics[i:i + per]; rows = (len(chunk) + C - 1) // C
            sheet = Image.new("RGB", (C * T, rows * (T + 14)), (128, 128, 128))
            chk = Image.new("RGB", (T, T), (150, 150, 150))
            for y in range(0, T, 16):
                for x in range(0, T, 16):
                    if (x // 16 + y // 16) % 2: chk.paste((110, 110, 110), (x, y, x + 16, y + 16))
            from PIL import ImageDraw
            d = ImageDraw.Draw(sheet)
            for j, p in enumerate(chunk):
                x, y = (j % C) * T, (j // C) * (T + 14)
                sheet.paste(chk, (x, y))
                try:
                    im = Image.open(p).convert("RGBA"); im.thumbnail((T - 4, T - 4))
                    sheet.paste(im, (x + (T - im.width) // 2, y + (T - im.height) // 2), im)
                except Exception: pass
                d.text((x + 2, y + T), p.stem[:20], fill=(255, 255, 255))
            sheet.save(s.g / f"art/contact-sheet-{i // per + 1}.jpg", quality=80)

    def run(s):
        for step in (s.loader_files, s.refill, s.plain, s.embedded, s.sheets, s.engine_sheets, s.unity, s.godot, s.defold, s.fmod, s.flash, s.others):
            step()
        if (s.g / "art").exists(): s.sheets_view()
        s.rep["art_total"] = sum(s.rep["art"].values())
        dl = s.g / "download.json"
        if dl.exists():
            d = json.loads(dl.read_text()); s.rep.update(game=d.get("game") or s.slug, made_with=d.get("made_with"), version=d.get("version") or d.get("build"))
        else:
            nd = s.g / "store-page" / "next-data.json"
            txt = nd.read_text(errors="ignore") if nd.exists() else ""
            nm = re.search(r'"name"\s*:\s*"([^"]+)"[^{}]*"slug"\s*:\s*"' + re.escape(s.slug) + '"', txt) or re.search(r'"slug"\s*:\s*"' + re.escape(s.slug) + r'"[^{}]*"name"\s*:\s*"([^"]+)"', txt)
            lt = re.search(r'"loaderTypeLabel"\s*:\s*"([^"]+)"', txt)
            s.rep.update(game=nm.group(1) if nm else s.slug, made_with=lt.group(1) if lt else None)
        s.rep.pop("_from_page", None)
        (s.g / "assets.json").write_text(json.dumps(s.rep, indent=1, ensure_ascii=False))
        return s.rep


ZIP_OVER = 100          # a folder holding more files than this goes up as one .zip
STORED = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp3", ".ogg", ".m4a", ".opus", ".webm", ".mp4", ".glb", ".zip", ".gz", ".br", ".unityweb", ".data", ".wasm", ".woff2"}
RCLONE_FAST = ["--transfers", "16", "--checkers", "16", "--drive-chunk-size", "64M", "--fast-list", "-q"]


def upload(slug, name, keep):
    """Drive accepts only a few new files a second, so thousands of small files are what make uploads slow.
    Every folder (art's subfolders counted one by one) with more than ZIP_OVER files goes up as one .zip;
    contact sheets, assets.json, download.json and small folders stay loose so they can be browsed in Drive.
    rclone checks each file's checksum as it uploads, so there is no second checking pass."""
    import zipfile
    g = OUT / slug; R = f"gdrive:Game Captures/{name}"; up = g / "_upload"
    shutil.rmtree(up, ignore_errors=True); up.mkdir()
    parts = [p for p in ("art", "sounds", "fonts", "models", "text-assets", "godot-files", "defold-files", "source-data", "store-page", "assets.json", "download.json") if (g / p).exists()]
    units = []                                                          # (relative path, is folder)
    for p in parts:
        q = g / p
        if q.is_file() or p != "art": units.append(p)
        else: units += [str(c.relative_to(g)) for c in sorted(q.iterdir())]
    zipped = []
    for u in units:
        q = g / u; dst = up / u; dst.parent.mkdir(parents=True, exist_ok=True)
        files = [f for f in q.rglob("*") if f.is_file()] if q.is_dir() else [q]
        if q.is_dir() and len(files) > ZIP_OVER:
            with zipfile.ZipFile(str(dst) + ".zip", "w") as z:
                for f in files:
                    z.write(f, f.relative_to(q), compress_type=zipfile.ZIP_STORED if f.suffix.lower() in STORED else zipfile.ZIP_DEFLATED)
            zipped.append(f"{u}.zip ({len(files)} files)")
        else:
            for f in files:
                d = up / f.relative_to(g); d.parent.mkdir(parents=True, exist_ok=True); os.link(f, d)
    if zipped:
        (up / "ZIPPED.txt").write_text("These folders had too many small files to upload one by one, so each is one .zip; unzip it to use it:\n" + "\n".join(zipped) + "\n")
    if subprocess.run(["rclone", "copy", str(up), R, *RCLONE_FAST]).returncode:
        sys.exit("upload failed (Mac copy kept)")
    shutil.rmtree(up)
    pj = g / "progress.json"
    if pj.exists():
        o = json.loads(pj.read_text()); o["drive"] = f"Game Captures/{name}"; pj.write_text(json.dumps(o, indent=1))
    if not keep:
        for p in parts:
            q = g / p; shutil.rmtree(q) if q.is_dir() else q.unlink()
        (g / "ON-DRIVE.txt").write_text(f"Files are in Google Drive: Game Captures/{name}\n")
    return R

if __name__ == "__main__":
    a = argparse.ArgumentParser(); a.add_argument("slug"); a.add_argument("--upload", action="store_true"); a.add_argument("--keep", action="store_true")
    a.add_argument("--upload-only", action="store_true", help="upload what an earlier run unpacked, without unpacking again"); a = a.parse_args()
    if a.upload_only: rep = json.loads((OUT / a.slug / "assets.json").read_text())
    else:
        rep = Pass(a.slug).run()
        print(json.dumps({k: rep.get(k) for k in ("game", "made_with", "art_total", "art", "sounds", "fonts", "models", "text_assets")}, ensure_ascii=False))
        print("sheets cut:", len(rep["sheets_cut"]), "| not unpacked:", rep["not_unpacked"][:6])
    if a.upload or a.upload_only:
        name = re.sub(" +", " ", re.sub(r'[\\/:*?"<>|]+', " ", str(rep["game"]))).strip()
        print("uploaded to", upload(a.slug, name, a.keep))

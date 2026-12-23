"""Checks a finished game folder for mistakes made before. Read only. track.py runs it and refuses "done" until it passes.

  python3 .claude/skills/capture-game/scripts/check.py SLUG

If a problem is really correct for this game (a silent clip, a small original picture), write it in FOLDER/check-ok.json:
  {"clips/menu.mp4: no sound": "The game has no sound in the menu"}     the key is the start of the problem line, the value is the reason"""
import json, re, subprocess, sys
from pathlib import Path
from urllib.parse import unquote
import imageio_ffmpeg
from PIL import Image
OUT=Path(__file__).resolve().parents[4]/"output/game-capture"; FF=imageio_ffmpeg.get_ffmpeg_exe()
SKIP={"source-data","store-page","lib","models","page-thumbs","review","posters","thumbs","node_modules"}
def inside(root,*ext): return [p for p in sorted(root.rglob("*")) if p.suffix.lower() in ext and not SKIP&set(p.relative_to(root).parts[:-1])]
def walk(o):
    if isinstance(o,dict):
        yield o
        for v in o.values(): yield from walk(v)
    elif isinstance(o,list):
        for v in o: yield from walk(v)
def check(root):
    root=Path(root); bad=[]; add=bad.append; rel=lambda p:str(p.relative_to(root)); here=lambda f:bool(f) and ((root/f).exists() or any(root.glob(f.rstrip("/"))))
    data={}
    for p in inside(root,".json"):
        try: data[rel(p)]=json.loads(p.read_text())
        except Exception as e: add(f"{rel(p)}: the file does not open ({str(e)[:60]})")
    # inventory
    inv=data.get("inventory.json"); items=inv.get("items",[]) if isinstance(inv,dict) else inv or []
    if not items: add("inventory.json: missing or empty")
    for i in items:
        n=i.get("name","?"); st=i.get("status"); f=i.get("files") or []; f=[f] if isinstance(f,str) else f
        if st=="done":
            if not f: add(f"inventory: {n}: done, but no files")
            for x in f:
                if not here(x): add(f"inventory: {n}: file is missing: {x}")
        elif st=="not possible":
            if not i.get("reason"): add(f"inventory: {n}: not possible, but no reason")
        else: add(f"inventory: {n}: still '{st}'")
    # screens
    S=[o for k,d in data.items() if k.startswith("screens/") for o in walk(d) if isinstance(o.get("file"),str) and o["file"].endswith((".png",".jpg"))]; listed={o["file"] for o in S}|{"screens/"+o["file"] for o in S}
    shots=[p for p in inside(root,".png",".jpg") if rel(p).startswith("screens/")]
    if not shots: add("screens: there are none")
    for p in shots:
        im=Image.open(p); w,h=im.size
        if im.convert("RGB").getcolors(16): add(f"{rel(p)}: looks blank. It was probably taken before the screen had finished appearing")
        if min(w,h)<1080: add(f"{rel(p)}: too small, {w} by {h}. The short side must be 1080 or more")
        if rel(p) not in listed: add(f"{rel(p)}: not named in a screens/*.json list")
    for o in S:
        if not isinstance(o.get("staged"),bool): add(f"{o['file']}: does not say staged true or false")
        t=o.get("name") or o.get("title") or ""
        if not t or t==Path(o["file"]).stem and re.search(r"[-_]",t): add(f"{o['file']}: needs a proper name")
    phone=[p for p in shots if re.search(r"phone|mobile",rel(p),re.I)]
    if shots and not phone: add("screens: no phone screens")
    # clips
    V=inside(root,".mp4",".mov",".webm")
    if not V: add("clips: there are none")
    if V and not any(re.search(r"phone|mobile",rel(p),re.I) for p in V): add("clips: no phone videos")
    for p in V:
        e=subprocess.run([FF,"-threads","2","-i",str(p),"-vn","-af","volumedetect","-f","null","-"],capture_output=True,text=True).stderr; d=re.search(r"Duration: (\d+):(\d+):([\d.]+)",e); z=re.search(r"Video:.*?(\d{3,5})x(\d{3,5})",e); m=re.search(r"max_volume: (\S+)",e)
        if not d or not z: add(f"{rel(p)}: does not open"); continue
        sec=int(d[1])*3600+int(d[2])*60+float(d[3])
        if sec<1: add(f"{rel(p)}: only {sec:.1f} seconds long")
        if min(int(z[1]),int(z[2]))<1080: add(f"{rel(p)}: too small, {z[1]} by {z[2]}. The short side must be 1080 or more")
        if not m or float(m[1])<-60: add(f"{rel(p)}: no sound")
    for p in sorted((root/"models").rglob("*.mp4")):
        e=subprocess.run([FF,"-i",str(p)],capture_output=True,text=True).stderr; d=re.search(r"Duration: (\d+):(\d+):([\d.]+)",e); sec=int(d[1])*3600+int(d[2])*60+float(d[3]) if d else 0
        if sec<1: add(f"{rel(p)}: only {sec:.1f} seconds long")
    # written parts
    rules=[(k,d) for k,d in data.items() if k.startswith("rules/")]; text=json.dumps([d for _,d in rules]).lower()
    if not rules: add("rules: there is no JSON file in rules/")
    else:
        for what,words in (("sizes and positions","size|width|position"),("colours","colou?r|#[0-9a-f]{6}"),("what is random and how it is chosen","random|shuffle|chance"),("how it feels and timing","feel|timing|ease|seconds|duration"),("controls","control|drag|press|key|tap"),("the saved game","save"),("what could not be found out","could_not|not_known|not known|unknown")):
            if not re.search(words,text): add(f"rules: nothing about {what}. If the game has none, say so in the rules")
    for d in ("words","sounds"):
        if not any(k.startswith(d+"/") for k in data): add(f"{d}: there is no JSON file in {d}/")
    if not (root/"README.md").exists(): add("README.md: missing")
    if not any((root/"source-data").rglob("*.js")) and not any((root/"source-data").rglob("*.html")): add("source-data: the game's own code is not saved")
    # page
    page=root/"index.html"
    if not page.exists(): add("index.html: missing")
    else:
        h=page.read_text()
        if not re.search(r"rules",h,re.I): add("index.html: no Rules and numbers tab")
        for u in sorted(set(re.findall(r'(?:src|href|data-v)="([^"#?]+)',h))):
            if not re.match(r"[a-z]+:|//",u) and not u.startswith("${") and not (root/unquote(u)).exists(): add(f"index.html: link to a missing file: {u}")
        for p in V:
            if p.name not in h: add(f"index.html: does not show {rel(p)}")
    fix=root/"fix-list.md"
    if fix.exists():
        for l in fix.read_text().splitlines():
            if re.match(r"\d+\. (?!\[done\])",l): add(f"fix-list.md: not done: {l[:90]}")
    r=data.get("review.json"); made=[p for p in inside(root,".json",".png",".jpg",".mp4") if rel(p).split("/")[0] in("rules","levels","words","sounds","screens","clips","art")]
    if not isinstance(r,dict) or r.get("left_to_fix")!=0 or not r.get("separate_from_maker"): add("review.json: no clean review yet. A separate agent that did not make this folder must follow .claude/skills/capture-game/review.md")
    elif made and max(p.stat().st_mtime for p in made)>(root/"review.json").stat().st_mtime+60: add("review.json: files changed after the review. Have it reviewed again")
    ok=data.get("check-ok.json") or {}; return [b for b in bad if not any(b.startswith(k) and str(v).strip() for k,v in ok.items())]
def find(slug):
    for f in OUT.glob("*/progress.json"):
        if json.loads(f.read_text()).get("slug")==slug: return f.parent
    return OUT/slug
if __name__=="__main__":
    if len(sys.argv)<2: raise SystemExit(__doc__)
    d=find(sys.argv[1])
    if not d.is_dir(): raise SystemExit(f"There is no folder {d}")
    b=check(d); print("\n".join("- "+x for x in b)); print(f"{len(b)} problems" if b else "All checks passed. Now look at the pictures and videos yourself, and compare the rules with the code."); sys.exit(bool(b))

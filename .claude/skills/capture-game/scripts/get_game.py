"""Opens a CrazyGames game, saves its store page and every file it loads, and says what the game is made with.

  nice -n 15 python3 .claude/skills/capture-game/scripts/get_game.py LINK_OR_SLUG [--wait 180] [--show] [--out FOLDER]

Saves in output/game-capture/SLUG/:
  source-data/                 the game's own files, laid out as on its server
  source-data/_other/HOST/     files the game loads from other servers
  store-page/                  page.html and next-data.json
  download.json                what the game is made with, its version, every file saved, everything that failed

Safe to run again: it adds new files and never replaces one that is already there. If the game was updated since, it stops.
It only gets what loads on the first screen. Files the game loads later must still be found in its code.
--wait  longest time in seconds to let the game load. --show  open a visible browser (try it if the game will not start)."""
import argparse, json, re, time
from pathlib import Path
from urllib.parse import unquote, urlparse
from playwright.sync_api import sync_playwright
from check import find

# ads, statistics and CrazyGames' own page: not part of the game
SKIP=re.compile(r"(^|\.)(doubleclick\.net|googlesyndication\.com|google-analytics\.com|googletagmanager\.com|googletagservices\.com|google\.com|adtrafficquality\.google|imasdk\.googleapis\.com|amazon-adsystem\.com|adnxs\.com|criteo\.(com|net)|pubmatic\.com|rubiconproject\.com|openx\.net|casalemedia\.com|facebook\.(com|net)|sentry\.io|cloudflareinsights\.com|hotjar\.com)$")
WRAP={"www.crazygames.com","games.crazygames.com","sdk.crazygames.com","builds.crazygames.com","api.crazygames.com","imgs.crazygames.com"}
KNOWN=dict(ruffle="Flash (runs in Ruffle)",cocos="Cocos",construct="Construct",godot="Godot",defold="Defold",gamemaker="GameMaker",playcanvas="PlayCanvas",gdevelop="GDevelop",layaair="LayaAir")
SIGNS=[("Unity",r"\.unityweb$|\.framework\.js(\.\w+)?$|\.data\.(br|gz)$|(^|/)Build/[^/]+\.(loader\.js|data)$|UnityLoader\.js$"),("Godot",r"\.pck$|godot[^/]*\.js$"),("Construct",r"(c3runtime|c2runtime)\.js$"),
 ("Cocos",r"cocos[^/]*\.js$|(^|/)cocos-js/"),("PlayCanvas",r"playcanvas[^/]*\.js$|__game-scripts\.js$"),("GDevelop",r"(^|/)runtimegame\.js$|gdjs"),("Defold",r"dmloader\.js$|\.arc[di]\d*$"),("GameMaker",r"html5game/|game\.unx$"),("Flash (runs in Ruffle)",r"\.swf$")]
LIBS=[("Phaser",rb"Phaser\.(Game|Scene|AUTO)"),("PixiJS",rb"PIXI\.|pixi\.js"),("Three.js",rb"THREE\.|__THREE__"),("Babylon.js",rb"BABYLON\.")]
HOW={"Unity":"Compiled. Art, sounds and models are inside the .data file and need an unpacking tool; numbers are hard to read. Tell the owner before spending hours on it.",
 "Flash (runs in Ruffle)":"Everything is inside the .swf file and needs a Flash unpacking tool.",
 "compiled code (.wasm)":"Hard to read. Look for pack files and .json next to it.",
 "readable JavaScript":"The normal method fits: read the code, then look in it for files loaded later."}
ENGINE="A known engine. Look for its project data (.json or pack files) first."

def engine(label,files,root):
    """(engine, libraries). The files decide; CrazyGames' own label is only used when they show nothing."""
    names=list(files); by=next((n for n,rx in SIGNS if any(re.search(rx,f,re.I) for f in names)),None)
    libs=[]
    if not by:
        js=[root/f for f in names if f.endswith((".js",".html"))]
        code=b"\n".join(p.read_bytes() for p in js if p.is_file()); libs=[n for n,rx in LIBS if re.search(rx,code)]
        l=(label or "").lower(); by="Unity" if l.startswith("unity") or re.match(r"5\.\d",l) else KNOWN.get(l)
        if not by: by="compiled code (.wasm)" if any(".wasm" in f for f in names) else "readable JavaScript" if js else "unknown"
    return by,libs

def base_of(cfg):
    """Web folder that holds the game's files."""
    u=cfg.get("unityLoaderUrl"); m=(cfg.get("unityConfigOptions") or {}).get("baseUrl")
    if m: return m.rstrip("/")+"/"
    u=u or cfg.get("url")
    if not u: return None
    p=urlparse(u); d=p.path.rsplit("/",1)[0]+"/"; return f"{p.scheme}://{p.netloc}"+re.sub(r"Build/$","",d)

def place(url,base,sd):
    """Where a file goes, or None if its address would leave the folder."""
    p=urlparse(url); path=unquote(p.path); b=urlparse(base) if base else None
    if b and p.netloc==b.netloc and path.startswith(unquote(b.path)): f=sd/path[len(unquote(b.path)):].lstrip("/")
    else: f=sd/"_other"/p.netloc.replace(":","_")/path.lstrip("/")
    if path.endswith("/") or f==sd: f=f/"index.html"
    return f if f.resolve().is_relative_to(sd.resolve()) else None

def main():
    a=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("game"); a.add_argument("--wait",type=int,default=180); a.add_argument("--show",action="store_true"); a.add_argument("--out",type=Path); a=a.parse_args()
    m=re.search(r"crazygames\.com/(?:[\w-]+/)?game/([\w.-]+)",a.game); slug=m[1] if m else a.game
    if not re.fullmatch(r"[\w][\w.-]*",slug): raise SystemExit("Give a crazygames.com/game/... link or the last part of one.")
    root=a.out or find(slug); sd=root/"source-data"; sp=root/"store-page"; link=f"https://www.crazygames.com/game/{slug}"
    files,failed,differs={}, {}, []; busy=set(); last=[time.time()]
    with sync_playwright() as p:
        # the game's address is needed before its first file arrives, so read it from the page's data before opening a browser
        base=[None]
        web=p.request.new_context(); r=web.get(link,timeout=60000)
        if not r.ok: raise SystemExit(f"CrazyGames answered {r.status} for {link}")
        html=r.text(); nd=re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',html,re.S); nd=json.loads(nd[1]) if nd else {}
        g=((nd.get("props") or {}).get("pageProps") or {}).get("game")
        if not g: raise SystemExit(f"No game found at {link}")
        cfg=g.get("loaderConfig") or {}; base[0]=base_of(cfg) or (g.get("desktopUrl") or "").rsplit("/",1)[0]+"/"
        old=json.loads((root/"download.json").read_text()) if (root/"download.json").exists() else {}
        if not old and (sp/"next-data.json").exists():   # folder made before this script
            try: o=json.loads((sp/"next-data.json").read_text())["props"]["pageProps"]["game"]; old=dict(base=base_of(o.get("loaderConfig") or {}))
            except Exception: pass
        if old.get("base") and old["base"]!=base[0]: raise SystemExit(f"The game was updated since this folder was made.\n  saved: {old['base']}\n  now:   {base[0]}\nNothing was changed. Use --out with a new folder to get the new version.")
        b=p.chromium.launch(headless=not a.show,args=["--mute-audio","--autoplay-policy=no-user-gesture-required"])
        pg=b.new_page(viewport=dict(width=1440,height=900),locale="en-US")
        def ours(r):
            """True for requests made by the game itself."""
            h=urlparse(r.url)
            if h.scheme not in("http","https") or SKIP.search(h.hostname or ""): return False
            if base[0] and r.url.startswith(base[0]): return True
            if h.hostname in WRAP: return False
            try: f=r.frame
            except Exception: return False
            gh=urlparse(base[0]).netloc if base[0] else None
            while f:
                if gh and urlparse(f.url).netloc==gh: return True
                f=f.parent_frame
            return False
        def start(r):
            if ours(r): busy.add(r); last[0]=time.time()
        def save(url,body):
            f=place(url,base[0],sd)
            if not f: failed[url]="address leaves the folder"; return
            k=str(f.relative_to(sd))
            try:
                if f.exists():
                    if f.read_bytes()!=body and k not in differs: differs.append(k)
                else: f.parent.mkdir(parents=True,exist_ok=True); t=f.with_name(f.name+".part"); t.write_bytes(body); t.rename(f)
                files[k]=dict(url=url,bytes=len(body)); failed.pop(url,None)
            except OSError as e: failed[url]=str(e)[:120]
        def done(r):
            busy.discard(r)
            if not ours(r) or r.method!="GET": return
            last[0]=time.time()
            try:
                s=r.response()
                if s.status in(204,301,302,303,307,308): return
                if s.status!=200: failed[r.url]=f"status {s.status}"; return
                save(r.url,s.body())
            except Exception as e: failed[r.url]=str(e).splitlines()[0][:120]
        def lost(r):
            busy.discard(r)
            if ours(r) and r.method=="GET": failed[r.url]=str(r.failure)
        for d in(sd,sp): d.mkdir(parents=True,exist_ok=True)
        for n,t in(("page.html",html),("next-data.json",json.dumps(nd,ensure_ascii=False))):
            if not (sp/n).exists(): (sp/n).write_text(t)
        pg.on("request",start); pg.on("requestfinished",done); pg.on("requestfailed",lost)
        pg.goto(link,wait_until="domcontentloaded",timeout=60000); t0=time.time(); clicked=False
        while time.time()-t0<a.wait:
            pg.wait_for_timeout(1000); t=time.time()
            if not files and not clicked and t-t0>12:
                clicked=True
                try: pg.get_by_role("button",name=re.compile(r"^play( now)?$",re.I)).first.click(timeout=3000)
                except Exception: pass
            if files and not busy and t-last[0]>15 and t-t0>30: break
        full=time.time()-t0>=a.wait
        # sound and video often arrive in pieces, and some bodies are dropped by the browser: ask once more for the whole file
        for u in [u for u,why in failed.items() if why=="status 206" or not why.startswith(("status","address"))]:
            try:
                r=pg.request.get(u,headers={"Referer":base[0]},timeout=60000)
                if r.status==200: save(u,r.body())
            except Exception: pass
        b.close()
    if not files: raise SystemExit("The game loaded no files. Try again with --show and watch what happens."+"".join(f"\n  {u}: {w}" for u,w in list(failed.items())[:10]))
    allf={**(old.get("files") or {}),**files}; kind,libs=engine(g.get("loaderType"),allf,sd)
    how=HOW.get(kind) or (ENGINE if kind!="unknown" else "Look at the files by hand.")
    out=dict(game=g.get("name"),slug=slug,link=link,base=base[0],downloaded=time.strftime("%Y-%m-%d %H:%M"),made_with=kind,libraries=libs,crazygames_label=g.get("loaderType"),how_to_read_it=how,
        stopped_while_loading=full,files=dict(sorted(allf.items())),failed=failed,different_from_saved=differs)
    (root/"download.json").write_text(json.dumps(out,indent=1,ensure_ascii=False))
    print(f"{g.get('name')}: {len(files)} files, {sum(x['bytes'] for x in files.values())/1e6:.1f} MB, in {sd}")
    print(f"Made with: {kind}{' + '+', '.join(libs) if libs else ''} (CrazyGames says: {g.get('loaderType')})\n{how}")
    if full: print(f"Still loading after {a.wait} seconds. Run again with a longer --wait.")
    if differs: print(f"{len(differs)} saved files differ from the server's and were kept:",*differs[:10])
    if failed: print(f"{len(failed)} files could not be saved (see download.json):",*[f"\n  {w}: {u[:140]}" for u,w in list(failed.items())[:10]])
if __name__=="__main__": main()

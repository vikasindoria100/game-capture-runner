#!/usr/bin/env python3
"""Capture whole websites by scrolling: section-aligned screens, mobile, up to 12 inner pages, 60 fps video.

Each page also gets a full-page image, and each screen its visible text, headings, page position and draft
section types (the library's own names). Open menus, the 404 page, fonts, colours and libraries are saved too.

Local only; writes no database or media storage. Reads a JSON list of {slug, name, url}.

  python3 scripts/capture_sites_scroll.py --sites <sites.json> --out <folder> [--only slug ...]
      [--stages desktop,mobile,inner,video] [--workers 2] [--max-pages 12] [--redo]

Each stage of each site is its own process, so one broken site can't stop the rest.
Rejected frames (blank, in-between) go to <stage>/dropped/ for checking, not deleted.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urldefrag, urlparse

import numpy as np
from PIL import Image
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

# Cloud machines have no graphics card, so 3D is drawn by the processor there.
GPU = ['--use-angle=metal', '--enable-gpu'] if sys.platform == 'darwin' else ['--use-angle=swiftshader', '--enable-unsafe-swiftshader']
STAGES = ('desktop', 'mobile', 'inner', 'video')
LIMITS = {'desktop': (32, 130), 'mobile': (24, 100), 'inner': (24, 90)}  # screens, seconds
TIMEOUT = {'desktop': 240, 'mobile': 210, 'inner': 1800, 'video': 200}
DECLINE = ('Reject all', 'Reject All', 'Decline all', 'Decline', 'Deny', 'Deny all', 'Refuse', 'Reject', 'Only necessary',
           'Necessary only', 'Essential only', 'Only essential', 'Continue without accepting')
ENTER = re.compile(r'^\W*(enter( (the )?(site|website|experience))?|start( (the )?experience)?|skip( intro)?|'
                   r'(enter |continue )?without (sound|audio)|no sound|explore|discover)\W*$', re.I)
KEYPAGES = ('about', 'work', 'project', 'pricing', 'contact', 'service', 'product', 'studio', 'case', 'shop', 'story',
            'team', 'collection', 'feature', 'solution', 'press', 'news', 'journal', 'blog', 'faq', 'career')
SKIP = re.compile(r'privacy|terms|legal|cookie|login|log-in|signin|sign-in|signup|account|cart|checkout|mailto:|'
                  r'\.(pdf|zip|jpg|png|mp4)$', re.I)

# What the visitor can read on screen right now, and where the screen sits on the page.
VISIBLE = """() => {
  const H = innerHeight, on = r => r.bottom > 4 && r.top < H - 4 && r.width > 1 && r.height > 1, seen = [], heads = [];
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const range = document.createRange(); let n, size = 0;
  while ((n = walk.nextNode()) && size < 3000) {
    const t = n.data.trim(); if (!t || !n.parentElement || /^(SCRIPT|STYLE|NOSCRIPT)$/.test(n.parentElement.tagName)) continue;
    range.selectNodeContents(n); if (!on(range.getBoundingClientRect())) continue;
    if (!n.parentElement.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
    seen.push(t); size += t.length;
  }
  for (const h of document.querySelectorAll('h1,h2,h3')) if (on(h.getBoundingClientRect()) && h.innerText.trim()) heads.push(h.innerText.trim().slice(0, 120));
  const f = [...document.querySelectorAll('footer')].some(e => { const r = e.getBoundingClientRect(); return Math.min(r.bottom, H) - Math.max(r.top, 0) > H * .4 });
  const inputs = [...document.querySelectorAll('input[type=email],textarea')].filter(e => on(e.getBoundingClientRect()));
  return {text: seen.join(' ').replace(/\\s+/g, ' '), headings: heads.slice(0, 6), footer: f, email: inputs.some(e => e.type === 'email'),
          textarea: inputs.some(e => e.tagName === 'TEXTAREA'), y0: Math.round(scrollY), y1: Math.round(scrollY + H)};
}"""

DESIGN = """() => {
  const fonts = {}, colours = {}, add = (o, k, n) => o[k] = (o[k] || 0) + n;
  for (const e of [...document.querySelectorAll('body *')].slice(0, 4000)) {
    const s = getComputedStyle(e), own = [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.data.trim()).join('').length;
    if (own) { add(fonts, s.fontFamily.split(',')[0].replace(/["']/g, ''), own); add(colours, s.color, own); }
    const r = e.getBoundingClientRect(); if (s.backgroundColor !== 'rgba(0, 0, 0, 0)') add(colours, s.backgroundColor, Math.min(r.width * r.height / 2000, 800));
  }
  const top = (o, n) => Object.entries(o).sort((a, b) => b[1] - a[1]).slice(0, n).map(x => x[0]);
  const src = [...document.scripts].map(x => x.src).join(' ') + ' ' + (document.querySelector('meta[name=generator]')?.content || '');
  const meta = q => document.querySelector(q)?.content || null;
  const uses = {'GSAP': window.gsap || /gsap/i.test(src), 'Three.js': window.THREE || window.__THREE__, 'Lenis': window.lenis || document.documentElement.classList.contains('lenis'),
    'Webflow': window.Webflow || /webflow/i.test(src), 'Next.js': window.__NEXT_DATA__ || /_next\\//.test(src), 'Nuxt': window.__NUXT__ || /_nuxt\\//.test(src),
    'Shopify': window.Shopify, 'WordPress': /wp-(content|includes)/.test(src), 'Framer': /framer/i.test(src), 'WebGL canvas': document.querySelector('canvas')};
  return {fonts: top(fonts, 5), colours: top(colours, 8), uses: Object.keys(uses).filter(k => uses[k]), description: meta('meta[name=description]'),
          language: document.documentElement.lang || null, page_height: document.documentElement.scrollHeight};
}"""

SECTION_RULES = (
    ('FAQ', r'\bfaqs?\b|frequently asked'), ('Pricing', r'\bpricing\b|per month|/mo\b|billed (monthly|annually)'),
    ('Social Proof', r'testimonial|trusted by|what (our )?(clients|customers|people) say|loved by|as seen (in|on)|our clients|brands that'),
    ('Newsletter', r'newsletter|subscribe|stay (in the loop|updated)'), ('How It Works', r'how it works'),
    ('Stats Section', r'by the numbers|numbers behind'), ('Downloads', r'download (the )?app|app store|google play'),
    ('Comparison', r'\bcompar(e|ison)\b'), ('Features', r'\bfeatures?\b'), ('CTA Section', r'get started|book a (call|demo)|let.s (talk|connect)|get in touch'))
PAGE_TYPES = {'about': 'About', 'contact': 'Contact', 'pricing': 'Pricing', 'news': 'Blog', 'journal': 'Blog', 'blog': 'Blog',
              'faq': 'FAQ', 'shop': 'Store', '404': '404', 'feature': 'Features'}


def section_types(seen, key, first):
    """Draft labels from the words on screen. A person or the tagging scripts confirm them later."""
    heads, found = ' '.join(seen['headings']).lower(), []
    if first and key == 'home':
        found.append('Hero Section')
    if first and key in PAGE_TYPES:
        found.append(PAGE_TYPES[key])
    found += [name for name, rule in SECTION_RULES if re.search(rule, heads)]
    if seen['email'] and re.search(r'newsletter|subscribe', seen['text'], re.I):
        found.append('Newsletter')
    if seen['textarea']:
        found.append('Contact')
    if seen['footer']:
        found.append('Footer Section')
    return list(dict.fromkeys(found))


HIDE_BANNERS = """() => {
  for (const e of document.querySelectorAll('[id*=cookie i],[class*=cookie i],[id*=consent i],[class*=consent i],[id*=onetrust i],[aria-label*=cookie i]')) {
    const s = getComputedStyle(e), r = e.getBoundingClientRect();
    if (e !== document.body && e !== document.documentElement && r.height && (s.position === 'fixed' || s.position === 'sticky'))
      e.style.setProperty('display', 'none', 'important');
  }
}"""

# Furthest section top that is already on screen: everything above it has been captured.
NEXT_SECTION = """() => {
  const H = innerHeight, W = innerWidth; let best = null;
  for (const e of document.querySelectorAll('section, footer, main > *, main > * > *, article, [class*=section i], [data-section]')) {
    const r = e.getBoundingClientRect();
    if (r.width < W * 0.85 || r.height < H * 0.35 || r.top < H * 0.35 || r.top > H * 1.03) continue;
    const s = getComputedStyle(e);
    if (s.position === 'fixed' || s.position === 'sticky' || s.visibility === 'hidden') continue;
    if (!best || r.top > best.top) best = {top: r.top, e};
  }
  window.__section = best && best.e;
  return best && best.top;
}"""


def grey(image, size=(160, 100)):
    return np.asarray(image.convert('L').resize(size, Image.BILINEAR), dtype=np.int16)


def changed(a, b):
    """Share of the picture that differs."""
    return float((np.abs(a - b) > 16).mean())


def same_scene(a, b):
    """True when two frames share a layout and only small parts move (idle 3D animation)."""
    a, b = (x.reshape(5, 20, 8, 20).mean(axis=(1, 3)).ravel() for x in (a, b))
    return a.std() > 2 and b.std() > 2 and float(np.corrcoef(a, b)[0, 1]) > .84


def detail(image):
    g = grey(image, (360, 225) if image.width > image.height else (195, 422))
    return float(((np.abs(np.diff(g, axis=1))[:-1] + np.abs(np.diff(g, axis=0))[:, :-1]) > 14).mean())


def shot(page):
    return Image.open(io.BytesIO(page.screenshot(timeout=25000))).convert('RGB')


def settled(page, tries=5, wait=350):
    """Wait for motion to end. Endless animation: return the most detailed frame seen."""
    best = previous = None
    for _ in range(tries):
        image = shot(page)
        small, score = grey(image), detail(image)
        if previous is not None and changed(previous, small) < 0.01:
            return image, score
        if best is None or score > best[1]:
            best = (image, score)
        previous = small
        page.wait_for_timeout(wait)
    return best


def clear_overlays(page):
    for label in DECLINE:
        try:
            button = page.get_by_role('button', name=label, exact=True).first
            if button.is_visible():
                button.click(timeout=1500)
                page.wait_for_timeout(500)
                break
        except PlaywrightError:
            continue
    page.evaluate(HIDE_BANNERS)


def open_page(page, url, first=True):
    response = page.goto(url, wait_until='domcontentloaded', timeout=45000)
    status = response.status if response else None
    if status in (429, 503):  # some hosts answer the first visit with a wait page
        page.wait_for_timeout(12000)
        status = page.evaluate("performance.getEntriesByType('navigation')[0]?.responseStatus") or status
    if status and status >= 400:
        raise RuntimeError(f'HTTP {status}')
    try:
        page.wait_for_load_state('load', timeout=20000)
    except PlaywrightError:
        pass
    page.wait_for_timeout(3500 if first else 2000)
    clear_overlays(page)
    end, entered = time.time() + (22 if first else 8), False
    while time.time() < end:  # intro loaders
        if not entered:
            for node in page.query_selector_all('button, a, [role=button]')[:80]:
                try:
                    if ENTER.match((node.inner_text() or '').strip()) and node.is_visible():
                        href = node.get_attribute('href')
                        if href and not href.startswith('#'):
                            continue
                        box = node.bounding_box()
                        if box and 0 <= box['y'] < page.viewport_size['height'] and page.evaluate(
                                'document.body.innerText.trim().length') < 400:
                            node.click(timeout=1500)
                            entered = True
                            page.wait_for_timeout(2500)
                            break
                except PlaywrightError:
                    continue
        a = shot(page)
        page.wait_for_timeout(900)
        b = shot(page)
        if detail(b) > 0.008 and changed(grey(a), grey(b)) < 0.05:
            break
    clear_overlays(page)
    return status


def wheel(page, distance):
    # Headless Chromium reports wheel movement divided by the pixel ratio. Native scrolling is unaffected,
    # but pages that scroll with their own script move too little, so make up the difference for them.
    page.mouse.wheel(0, 1)
    page.wait_for_timeout(30)
    distance *= page.evaluate('''() => window.__ownScroll || document.documentElement.scrollHeight <= innerHeight * 1.3
        ? devicePixelRatio : 1''')
    steps = max(1, round(abs(distance) / 90))
    for _ in range(steps):
        page.mouse.wheel(0, distance / steps)
        page.wait_for_timeout(16)


def scroll_capture(page, folder, max_screens, max_seconds, key='home'):
    if folder.exists():
        shutil.rmtree(folder)
    (folder / 'dropped').mkdir(parents=True)
    height = page.viewport_size['height']
    page.mouse.move(page.viewport_size['width'] * .5, height * .5)
    frames, start, idle, reason, left_opening, holding = [], time.time(), 0, 'limit', False, 0
    for step in range(max_screens * 2):
        image, score = settled(page)
        small = grey(image)
        seen = page.evaluate(VISIBLE)
        native = page.evaluate('document.documentElement.scrollHeight > innerHeight * 1.3')
        if frames and changed(small, frames[-1]['small']) < 0.01:
            idle += 1
        else:
            idle = 0
        # 3D pages that loop back to their opening scene
        distance = min((changed(small, f['small']) for f in frames[:3]), default=0)
        left_opening = left_opening or (len(frames) > 3 and distance > .55)
        if not native and left_opening and distance < .33:
            reason = 'looped'
            break
        held = not native and frames and same_scene(small, frames[-1]['small'])
        holding = holding + 1 if held else 0
        if holding >= 8:
            reason = 'end'
            break
        if not held and all(changed(small, f['small']) >= 0.03 for f in frames):
            frames.append({'image': image, 'small': small, 'score': score, 'seen': seen})
        bottom = native and page.evaluate('scrollY + innerHeight >= document.documentElement.scrollHeight - 4')
        if bottom or idle >= 3:
            reason = 'end'
            break
        if len(frames) >= max_screens or time.time() - start > max_seconds:
            break
        top = page.evaluate(NEXT_SECTION)
        wheel(page, top if top else height * .82)
        page.wait_for_timeout(500)
        if top:
            for _ in range(2):  # smooth scrolling can over- or undershoot
                off = page.evaluate('window.__section && window.__section.isConnected ? window.__section.getBoundingClientRect().top : 0')
                if not 6 < abs(off) < height * .6:
                    break
                wheel(page, off)
                page.wait_for_timeout(500)
    typical = float(np.median([f['score'] for f in frames]))
    kept = []
    for index, frame in enumerate(frames):
        weak = frame['score'] < 0.004 or frame['score'] < typical * .22
        if weak and len(frames) > 1:
            frame['image'].save(folder / 'dropped' / f'{index + 1:02d}.png')
            continue
        name = f'{len(kept) + 1:02d}.png'
        frame['image'].save(folder / name)
        seen = frame['seen']
        kept.append({'file': name, 'width': frame['image'].width, 'height': frame['image'].height, 'page_y_start': seen['y0'],
                     'page_y_end': seen['y1'], 'headings': seen['headings'], 'section_types_draft': section_types(seen, key, not index),
                     'text': seen['text'], 'detail': round(frame['score'], 4)})
    seconds = round(time.time() - start)
    design = page.evaluate(DESIGN)
    return {'title': page.title(), 'url': page.url, 'screens': kept, 'dropped': len(frames) - len(kept),
            'stopped': reason, 'seconds': seconds, 'design': design, 'full_page': full_page(page, folder)}


def full_page(page, folder):
    """One tall image of the page. Pages that scroll with their own script or 3D may only show part of it."""
    height = page.evaluate('document.documentElement.scrollHeight')
    ratio = page.evaluate('devicePixelRatio')
    if height <= page.viewport_size['height'] * 1.3:
        return None
    try:
        page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
        page.wait_for_timeout(1200)
        page.screenshot(path=folder / 'full-page.png', full_page=True, scale='device' if height * ratio < 16000 else 'css', timeout=40000)
        with Image.open(folder / 'full-page.png') as image:
            return {'file': 'full-page.png', 'width': image.width, 'height': image.height}
    except Exception as error:
        return {'error': str(error)[:150]}


def open_menu(page, folder):
    """Capture the navigation menu when it opens from a button."""
    page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
    page.wait_for_timeout(600)
    before = grey(shot(page))
    for node in page.query_selector_all('button, [role=button], [class*=burger i], [class*=menu-toggle i], [class*=menu-btn i], header a[href="#"]')[:60]:
        try:
            label = ' '.join(filter(None, (node.inner_text(), node.get_attribute('aria-label'), node.get_attribute('class')))).lower()
            box = node.bounding_box()
            if not re.search(r'menu|burger|navigation', label) or not node.is_visible() or not box or box['y'] > 200:
                continue
            node.click(timeout=1500)
            page.wait_for_timeout(1500)
            image, _ = settled(page)
            if changed(before, grey(image)) > .08:
                image.save(folder / 'menu.png')
                return {'file': 'menu.png', 'width': image.width, 'height': image.height, 'text': page.evaluate(VISIBLE)['text']}
        except PlaywrightError:
            continue
    return None


def inner_links(page, home, limit):
    host = urlparse(page.url).netloc.replace('www.', '')
    links = page.evaluate("""() => [...document.querySelectorAll('a[href]')].map(a =>
        [a.href, (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 50), !!a.closest('nav,header')])""")
    seen, ranked = {urldefrag(page.url)[0].rstrip('/'), home.rstrip('/')}, []
    base = urlparse(page.url).path.rstrip('/')
    for order, (href, text, nav) in enumerate(links):
        url = urldefrag(href)[0].split('?')[0].rstrip('/')
        parts = urlparse(url)
        if (url in seen or parts.scheme not in ('http', 'https') or parts.netloc.replace('www.', '') != host
                or SKIP.search(url) or re.fullmatch(r'/?[a-z]{2}(-[a-z]{2})?', parts.path)
                or (base.count('/') > 1 and not parts.path.startswith(base.rsplit('/', 1)[0]))):
            continue
        seen.add(url)
        words = (parts.path + ' ' + text).lower()
        key = next((k for k in KEYPAGES if k in words), None)
        ranked.append(((key is None, not nav, parts.path.count('/'), order), url, key or parts.path.strip('/').split('/')[-1]))
    # One page of each kind first, then more of the same kind (at most 3), so the set is varied.
    picked, uses, ranked = [], {}, sorted(ranked)
    for most in (1, 2, 3):
        for item in list(ranked):
            _, url, key = item
            key = re.sub(r'[^a-z0-9]+', '-', key.lower()).strip('-')[:40] or 'page'
            if len(picked) < limit and uses.get(key, 0) < most:
                uses[key] = uses.get(key, 0) + 1
                picked.append((key, f'{key}-{uses[key]}' if uses[key] > 1 else key, url))
                ranked.remove(item)
    return picked


def record_video(page, folder, seconds=30):
    """Smooth constant-speed scroll, recorded from the compositor and saved at 60 fps."""
    raw = folder / 'raw'
    if folder.exists():
        shutil.rmtree(folder)
    raw.mkdir(parents=True)
    cdp, stamps = page.context.new_cdp_session(page), []

    def frame(event):
        cdp.send('Page.screencastFrameAck', {'sessionId': event['sessionId']})
        (raw / f'{len(stamps):05d}.jpg').write_bytes(base64.b64decode(event['data']))
        stamps.append(event['metadata']['timestamp'])

    cdp.on('Page.screencastFrame', frame)
    size = page.viewport_size
    page.mouse.move(size['width'] * .5, size['height'] * .5)
    total = page.evaluate('document.documentElement.scrollHeight - innerHeight')
    speed = max(600, total / seconds) if total > 300 else 600
    cdp.send('Page.startScreencast', {'format': 'jpeg', 'quality': 92, 'maxWidth': size['width'], 'maxHeight': size['height'], 'everyNthFrame': 1})
    page.wait_for_timeout(1200)
    start = last = time.time()
    while time.time() - start < seconds:
        now = time.time()
        page.mouse.wheel(0, speed * (now - last))
        last = now
        page.wait_for_timeout(8)
        if total > 300 and int(now * 4) != int((now - .02) * 4) and page.evaluate(
                'scrollY + innerHeight >= document.documentElement.scrollHeight - 4'):
            break
    page.wait_for_timeout(1200)
    cdp.send('Page.stopScreencast')
    if len(stamps) < 10:
        raise RuntimeError(f'Only {len(stamps)} video frames')
    listing = []
    for index, stamp in enumerate(stamps):
        gap = stamps[index + 1] - stamp if index + 1 < len(stamps) else 1 / 60
        listing.append(f"file 'raw/{index:05d}.jpg'\nduration {max(gap, .001):.5f}")
    (folder / 'frames.ffconcat').write_text('ffconcat version 1.0\n' + '\n'.join(listing) + '\n')
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'concat', '-safe', '0', '-i', 'frames.ffconcat', '-vf', 'fps=60,format=yuv420p',
                    '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-movflags', '+faststart', 'scroll.mp4'], cwd=folder, check=True)
    shutil.rmtree(raw)
    (folder / 'frames.ffconcat').unlink()
    length = stamps[-1] - stamps[0]
    return {'url': page.url, 'file': 'scroll.mp4', 'seconds': round(length, 1), 'captured_fps': round(len(stamps) / length, 1)}


def run_stage(site, stage, out, max_pages):
    folder = out / site['slug']
    folder.mkdir(parents=True, exist_ok=True)
    began = time.time()
    result = {'stage': stage, 'captured_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    with sync_playwright() as p:
        browser = p.chromium.launch(args=['--mute-audio', *GPU])
        if stage == 'mobile':
            options = {**p.devices['iPhone 13'], 'viewport': {'width': 390, 'height': 844}, 'device_scale_factor': 2}
            options.pop('default_browser_type')
        else:
            options = {'viewport': {'width': 1440, 'height': 900}, 'device_scale_factor': 1 if stage == 'video' else 2}
        page = browser.new_context(locale='en-US', **options).new_page()
        page.on('dialog', lambda d: d.dismiss())
        page.add_init_script("addEventListener('wheel', e => setTimeout(() => { window.__ownScroll = e.defaultPrevented }), {passive: true})")
        try:
            result['status'] = open_page(page, site['url'])
            if stage == 'video':
                result.update(record_video(page, folder / 'video'))
            elif stage == 'inner':
                links = inner_links(page, site['url'], max_pages)
                if (folder / 'inner').exists():
                    shutil.rmtree(folder / 'inner')
                result['pages'] = []
                for kind, key, url in links:
                    try:
                        open_page(page, url, first=False)
                        result['pages'].append({'key': key, **scroll_capture(page, folder / 'inner' / key, *LIMITS['inner'], key=kind)})
                    except Exception as error:
                        result['pages'].append({'key': key, 'url': url, 'error': str(error)[:200]})
                try:  # the site's own "not found" page
                    parts = urlparse(site['url'])
                    response = page.goto(f'{parts.scheme}://{parts.netloc}/page-not-found-check', wait_until='load', timeout=30000)
                    if response and response.status == 404:
                        page.wait_for_timeout(2500)
                        clear_overlays(page)
                        result['pages'].append({'key': '404', **scroll_capture(page, folder / 'inner' / '404', 1, 10, key='404')})
                except Exception as error:
                    result['not_found_page'] = str(error)[:150]
            else:
                result.update(scroll_capture(page, folder / stage, *LIMITS[stage]))
                result['menu'] = open_menu(page, folder / stage)
        except Exception as error:
            result['error'] = str(error)[:300]
        browser.close()
    result['total_seconds'] = round(time.time() - began)
    (folder / f'{stage}.json').write_text(json.dumps(result, indent=1, ensure_ascii=False))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--sites', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--only', nargs='*')
    parser.add_argument('--stages', default=','.join(STAGES))
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--max-pages', type=int, default=12)
    parser.add_argument('--redo', action='store_true', help='Capture again even when a good result exists')
    parser.add_argument('--child', help=argparse.SUPPRESS)
    args = parser.parse_args()
    sites = [s for s in json.loads(args.sites.read_text()) if not args.only or s['slug'] in args.only]
    if args.child:
        run_stage(sites[0], args.child, args.out, args.max_pages)
        return 0
    jobs = []
    for stage in args.stages.split(','):
        for site in sites:
            done = args.out / site['slug'] / f'{stage}.json'
            if not args.redo and done.exists() and 'error' not in json.loads(done.read_text()):
                continue
            jobs.append((site, stage))

    def launch(job):
        site, stage = job
        path = args.out / site['slug'] / f'{stage}.json'
        path.unlink(missing_ok=True)
        try:
            run = subprocess.run([sys.executable, __file__, '--sites', str(args.sites), '--out', str(args.out), '--only', site['slug'],
                                  '--child', stage, '--max-pages', str(args.max_pages)], timeout=TIMEOUT[stage], capture_output=True, text=True)
            problem = run.stderr.strip()[-300:]
        except subprocess.TimeoutExpired:
            problem = 'Timed out'
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'stage': stage, 'error': problem or 'No result'}))
        return site['slug'], stage, json.loads(path.read_text())

    # Videos run last and two at a time, so other work doesn't lower their frame rate.
    failed = 0
    for group, workers in (([j for j in jobs if j[1] != 'video'], args.workers), ([j for j in jobs if j[1] == 'video'], min(2, args.workers))):
        with ThreadPoolExecutor(workers) as pool:
            for future in as_completed([pool.submit(launch, job) for job in group]):
                slug, stage, r = future.result()
                failed += 'error' in r
                count = len(r.get('screens', [])) or sum(len(p.get('screens', [])) for p in r.get('pages', []))
                print(f"{slug} {stage}: " + (f"ERROR {r['error'][:140]}" if 'error' in r else f"{r['captured_fps']} fps, {r['seconds']}s"
                      if stage == 'video' else f"{count} screens, {len(r.get('pages', []))} pages, {r.get('stopped', '')}, {r['total_seconds']}s"), flush=True)
    print(f'Finished: {len(jobs)} jobs, {failed} failed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Best-effort browser discovery for current Télé-Québec series pages.

Scans season links and expands episode lists. No DRM or authenticated API access.
"""
import re
from urllib.parse import urljoin, urlparse

BASE = 'https://telequebec.tv'
EP_RE = re.compile(r'/regarder/[^/?#]+/\d+/\d+/?$', re.I)
SERIES_RE = re.compile(r'^/contenu/([^/?#]+)/?(?:saison/(\d+)/?)?$', re.I)
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36'


def is_series(url):
    p = urlparse(url)
    return (p.hostname or '').lower() in ('telequebec.tv', 'www.telequebec.tv') and bool(SERIES_RE.fullmatch(p.path))


def is_episode(url):
    p = urlparse(url)
    return (p.hostname or '').lower() in ('telequebec.tv', 'www.telequebec.tv') and bool(EP_RE.fullmatch(p.path))


def url_kind(url):
    if is_episode(url):
        return 'Episode'
    if is_series(url):
        return 'Season' if SERIES_RE.fullmatch(urlparse(url).path).group(2) else 'Series'
    return None


def episode_links(html, fallback_slug, season=None):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, 'html.parser')
    result = []
    seen = set()
    for a in soup.select('a[href]'):
        href = urljoin(BASE, a.get('href', ''))
        if not EP_RE.search(urlparse(href).path) or href in seen:
            continue
        seen.add(href)
        text = a.get_text(' ', strip=True)
        m = re.search(r'/regarder/([^/]+)/(\d+)/(\d+)', urlparse(href).path)
        if not m:
            continue
        name = re.search(r'[ÉE]pisode\s*\d+\s*[-–:]\s*(.*?)(?:\s+\d+\s*min\b|$)', text, flags=re.I)
        result.append({'url': href, 'season': int(m.group(2)), 'number': int(m.group(3)),
                       'title': (name.group(1) if name else ''), 'slug': m.group(1)})
    return result


def discover(url, log=lambda message: None, stop=lambda: False, visible=False):
    from bs4 import BeautifulSoup
    if not is_series(url):
        raise ValueError('Enter a Télé-Québec series URL such as https://telequebec.tv/contenu/show-name')
    match = SERIES_RE.fullmatch(urlparse(url).path)
    slug = match.group(1)
    requested_season = int(match.group(2)) if match.group(2) else None
    series_root = f'{BASE}/contenu/{slug}'
    found = {}
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not visible)
        context = browser.new_context(user_agent=UA, viewport={'width': 1366, 'height': 900})
        page = context.new_page()
        try:
            page.goto(series_root, wait_until='domcontentloaded', timeout=45000)
            page.wait_for_timeout(1500)
            for selector in ('#didomi-notice-agree-button', 'button:has-text("Tout accepter")', 'button:has-text("Accepter")'):
                try:
                    button = page.locator(selector).first
                    if button.is_visible(timeout=350):
                        button.click(timeout=1200)
                        break
                except Exception:
                    pass
            # A season URL scans exactly that season, never the whole series.
            # Detect season tabs/links (including non-anchor buttons).
            initial = page.content()
            season_numbers = {int(n) for n in re.findall(r'[Ss]aison\s+(\d+)', BeautifulSoup(initial, 'html.parser').get_text(' ', strip=True))}
            for a in page.locator('a[href*="/saison/"]').all():
                try:
                    href = a.get_attribute('href') or ''
                    m = re.search(r'/saison/(\d+)', href)
                    if m:
                        season_numbers.add(int(m.group(1)))
                except Exception:
                    pass
            if requested_season is not None:
                season_numbers = {requested_season}
            elif not season_numbers:
                season_numbers.add(1)
            if len(season_numbers) > 100:
                raise RuntimeError('Unexpected number of seasons detected; refusing to scan.')
            log(f'Series: {slug} — detected seasons: {", ".join(map(str, sorted(season_numbers)))}')
            for season in sorted(season_numbers):
                if stop():
                    raise InterruptedError('Stopped during discovery')
                page.goto(f'{series_root}/saison/{season}', wait_until='domcontentloaded', timeout=45000)
                page.wait_for_timeout(900)
                # Click the "more episodes" button repeatedly to reveal all items.
                for _ in range(100):
                    if stop():
                        raise InterruptedError('Stopped during discovery')
                    more = page.get_by_text(re.compile(r'Voir plus d.[ée]pisodes', re.I)).first
                    try:
                        if not more.is_visible(timeout=250):
                            break
                        before = len(episode_links(page.content(), slug, season))
                        more.click(timeout=2200)
                        page.wait_for_timeout(450)
                        after = len(episode_links(page.content(), slug, season))
                        if after <= before:
                            # Could have been a navigation action or async loading.
                            page.wait_for_timeout(700)
                            if len(episode_links(page.content(), slug, season)) <= before:
                                break
                    except Exception:
                        break
                links = episode_links(page.content(), slug, season)
                log(f'Season {season}: found {len(links)} linked episodes')
                for item in links:
                    if item['season'] == season:
                        found[item['url']] = item
        finally:
            browser.close()
    result = sorted(found.values(), key=lambda x: (x['season'], x['number'], x['url']))
    if not result:
        raise RuntimeError('No episode links found. The website may have changed its navigation or loads episodes through an unsupported API.')
    return result

"""
Runs spotdl with one speed fix, without touching the installed packages.

spotdl (4.6+) reads Spotify through SpotipyFree -> spotapi. For every Spotify object
(track, artist, album ...) spotapi builds a fresh client that downloads ~80 web-player
JavaScript chunks *one by one* just to find GraphQL operation hashes: ~6-7 s per call,
~20 s before a single song even starts.

This wrapper patches spotapi.BaseClient.get_sha256_hash in this process only:
  - the chunks are fetched in parallel, and
  - the result is reused by every later client in the same run.
If anything about spotapi looks different (an update changed it), the original method is
used unchanged, so the worst case is the old speed, never a failure.

usage: python spotdl_fast.py <spotdl arguments...>
"""
import sys
import os
import re
import json
import hashlib

# The web-player bundle URL is versioned, so its operation hashes never change for that
# URL. Kept on disk, later runs skip the ~80 chunk downloads (~10 s) until Spotify ships a
# new web player. Only the "name","query|mutation","<sha256>" triples are stored (a few KB);
# spotapi's part_hash() finds them in that compact string exactly as in the full bundle.
_OP_RE = re.compile(r'"([A-Za-z0-9_]+)","(query|mutation)","([0-9a-f]{64})"')


def _cache_file(key):
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    d = os.path.join(base, 'Harbor', 'spotapi-cache')
    return d, os.path.join(d, hashlib.sha1(key.encode('utf-8')).hexdigest() + '.json')


def _compact(raw):
    ops = _OP_RE.findall(str(raw))
    if len(ops) < 10:  # unexpected shape: keep spotapi's full string
        return None
    return ''.join(f'"{n}","{k}","{h}"\n' for n, k, h in ops)


def _disk_load(key):
    try:
        _, f = _cache_file(key)
        with open(f, encoding='utf-8') as fh:
            data = json.load(fh)
        if data.get('key') == key and _OP_RE.search(data.get('ops', '')):
            return data['ops']
    except Exception:
        pass
    return None


def _disk_save(key, ops):
    try:
        d, f = _cache_file(key)
        os.makedirs(d, exist_ok=True)
        # Only the newest bundle is useful: drop older ones
        for old in os.listdir(d):
            if old.endswith('.json'):
                try:
                    os.remove(os.path.join(d, old))
                except OSError:
                    pass
        tmp = f + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump({'key': key, 'ops': ops}, fh)
        os.replace(tmp, f)
    except Exception:
        pass


def _patch_spotapi():
    try:
        from concurrent.futures import ThreadPoolExecutor
        import spotapi.client as sc
    except Exception:
        return

    base = getattr(sc, 'BaseClient', None)
    original = getattr(base, 'get_sha256_hash', None) if base else None
    needed = ('extract_mappings', 'combine_chunks', '_Undefined')
    if original is None or not all(hasattr(sc, n) for n in needed):
        return

    cache = {}

    def fast_get_sha256_hash(self):
        try:
            if self.js_pack is sc._Undefined:
                self.get_session()
            if self.js_pack is sc._Undefined:
                raise ValueError('no js pack')
            key = str(self.js_pack)
            if key in cache:
                self.raw_hashes = cache[key]
                return
            disk = _disk_load(key)
            if disk:
                cache[key] = disk
                self.raw_hashes = disk
                return

            resp = self.client.get(key)
            if resp.fail:
                raise ValueError('js pack request failed')
            main = resp.response
            str_mapping, hash_mapping = sc.extract_mappings(str(main))
            urls = [
                f'https://open.spotifycdn.com/cdn/build/web-player/{s}'
                for s in sc.combine_chunks(hash_mapping, str_mapping)
            ]

            # Public CDN files: one pooled session (kept-alive connections), 16 at a time
            import requests
            from requests.adapters import HTTPAdapter

            session = requests.Session()
            session.mount('https://', HTTPAdapter(pool_connections=1, pool_maxsize=16))

            def fetch(url):
                r = session.get(url, timeout=20)
                r.raise_for_status()
                return r.text

            with ThreadPoolExecutor(max_workers=16) as pool:
                parts = list(pool.map(fetch, urls))  # keeps the original order
            session.close()

            raw = main + ''.join(parts)
            compact = _compact(raw)
            if compact:
                _disk_save(key, compact)
                raw = compact
            cache[key] = raw
            self.raw_hashes = raw
        except Exception:
            # Unknown shape or a network hiccup: do exactly what spotapi would have done
            original(self)

    base.get_sha256_hash = fast_get_sha256_hash

    # Every spotapi object (track, artist, album ...) also opens its own web-player session:
    # the open.spotify.com page, an access token and a client token, ~4 s each time. Within
    # one run the first session is shared (tokens are refreshed by spotapi when they expire).
    import time as _time

    shared = {}
    fields = ('js_pack', 'client_version', 'server_cfg', 'device_id', 'access_token',
              'client_id', 'access_token_expires_at_ms')
    orig_session = getattr(base, 'get_session', None)
    orig_ctoken = getattr(base, 'get_client_token', None)
    if orig_session is None or orig_ctoken is None:
        return

    def fresh():
        exp = shared.get('access_token_expires_at_ms') or 0
        return 'access_token' in shared and (not exp or _time.time() * 1000 + 120_000 < exp)

    def shared_session(self):
        if fresh():
            try:
                for f in fields:
                    if f in shared:
                        setattr(self, f, shared[f])
                return
            except Exception:
                pass
        orig_session(self)
        try:
            for f in fields:
                v = getattr(self, f, sc._Undefined)
                if v is not sc._Undefined:
                    shared[f] = v
        except Exception:
            shared.clear()

    def shared_client_token(self):
        if fresh() and shared.get('client_token'):
            if self.access_token is sc._Undefined:
                shared_session(self)
            self.client_token = shared['client_token']
            return
        orig_ctoken(self)
        if self.client_token is not sc._Undefined:
            shared['client_token'] = self.client_token

    base.get_session = shared_session
    base.get_client_token = shared_client_token


def _patch_youtube_search():
    """
    spotDL's YouTube provider runs `ytsearch10:` as a full extraction: every one of the 10
    results is opened (player JS, JS challenge, formats), ~20 s per song. Matching only
    needs title / duration / uploader / views, which a flat search already returns.
    """
    try:
        from spotdl.providers.audio import youtube as yt_mod
        from yt_dlp import YoutubeDL as _YDL
    except Exception:
        return

    class FlatSearchYDL(_YDL):
        def __init__(self, params=None, *args, **kwargs):
            params = dict(params or {})
            if params.get('skip_download'):
                params['extract_flat'] = 'in_playlist'
            super().__init__(params, *args, **kwargs)

        def extract_info(self, url, *args, **kwargs):
            info = super().extract_info(url, *args, **kwargs)
            m = re.match(r'^ytsearch(\d*):(.+)$', str(url), re.S)
            if not m or (info and info.get('entries')):
                return info
            # For signed-out visitors YouTube sometimes hides a search behind "Confirm your
            # age - These results may be inappropriate for some users" and returns no results
            # at all (random per visitor: "ailey rain - wish" was hidden in about half the
            # tries). The same search with "audio" / "song" added was never hidden in tests.
            n = m.group(1)
            for extra in ('audio', 'song'):
                try:
                    alt = super().extract_info(f'ytsearch{n}:{m.group(2)} {extra}', *args, **kwargs)
                except Exception:
                    continue
                if alt and alt.get('entries'):
                    return alt
            return info

    if hasattr(yt_mod, 'YoutubeDL'):
        yt_mod.YoutubeDL = FlatSearchYDL

    # spotDL searches "<all artists> - <title>". With features ("micki jayy, alexis brooke -
    # mutual feelings") YouTube sometimes returns nothing at all, while "<main artist> -
    # <title>" finds the official upload first. Only on an empty result: search once more
    # with the main artist alone (the usual name / artist / duration checks still apply).
    provider = getattr(yt_mod, 'YouTube', None)
    orig_results = getattr(provider, 'get_results', None) if provider else None
    if orig_results is None:
        return

    def get_results(self, search_term, *args, **kwargs):
        results = orig_results(self, search_term, *args, **kwargs)
        if results:
            return results
        try:
            artists, sep, title = str(search_term).partition(' - ')
            if sep and ',' in artists:
                main = artists.split(',')[0].strip()
                if main:
                    return orig_results(self, f'{main} - {title}', *args, **kwargs)
        except Exception:
            pass
        return results

    provider.get_results = get_results


def _patch_artist_channel_match():
    """
    spotDL looks for the artist only in a YouTube result's *title*. When the title spells the
    artist another way (e.g. Cyrillic "Даница Црногорчевић", transliterated to "danitsa
    tsrnogorchevitsh") the official upload on the artist's own channel scores 0 % and the
    song ends in "LookupError: No results found". The channel name is just as strong a sign:
    if it contains the main artist ("Danica Crnogorčević", "Kansas - Topic"), the artist
    counts as matched. Name and duration checks stay exactly as they are.
    """
    try:
        from spotdl.utils import matching as m
        from slugify import slugify
    except Exception:
        return
    orig = getattr(m, 'calc_main_artist_match', None)
    if orig is None:
        return

    def compact(s):
        return slugify(s or '').replace('-', '')

    def main_artist_match(song, result):
        score = orig(song, result)
        try:
            if score < 70 and song.artists:
                artist = compact(song.artists[0])
                channel = compact(getattr(result, 'author', '') or '')
                if len(artist) >= 3 and artist in channel:
                    return 100.0
        except Exception:
            pass
        return score

    m.calc_main_artist_match = main_artist_match

    # Featured artists: spotDL takes them from result.artists, which YouTube results don't
    # have, so "Mutual Feelings (feat. Alexis Brooke)" scores 0 for Alexis Brooke and the
    # average drops to 50 %. Count a featured artist when the title or channel names them,
    # and all of them when the upload is on the main artist's own channel (official uploads
    # often leave "feat." out of the title).
    orig_others = getattr(m, 'calc_artists_match', None)
    if orig_others is None:
        return

    def artists_match(song, result):
        score = orig_others(song, result)
        try:
            others = list(song.artists[1:]) if song.artists else []
            if score >= 70 or not others or getattr(result, 'artists', None):
                return score
            channel = compact(getattr(result, 'author', '') or '')
            main = compact(song.artists[0])
            if len(main) >= 3 and main in channel:
                return 100.0
            text = compact(getattr(result, 'name', '') or '') + channel
            found = sum(1 for a in others if len(compact(a)) >= 3 and compact(a) in text)
            return max(score, 100.0 * found / len(others))
        except Exception:
            return score

    m.calc_artists_match = artists_match


if __name__ == '__main__':
    _patch_spotapi()
    _patch_youtube_search()
    _patch_artist_channel_match()
    from spotdl.console import console_entry_point

    sys.argv = ['spotdl'] + sys.argv[1:]
    sys.exit(console_entry_point())

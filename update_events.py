#!/usr/bin/env python3
"""Haalt open verkeersdata van NDW (opendata.ndw.nu) op en maakt er een klein JSON-bestand van
(data/events.json) dat de Autometer-app kan lezen.

Gebruik:
    python scripts/update_events.py              # downloadt van opendata.ndw.nu
    python scripts/update_events.py --local MAP  # leest dezelfde bestandsnamen uit een lokale map (testen)
"""
import datetime as dt
import gzip
import io
import json
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET

BASE = 'https://opendata.ndw.nu/'
SOURCES = [
    ('actueel_beeld', 'actueel_beeld.xml.gz'),
    ('srti', 'veiligheidsgerelateerde_informatie_srti.xml.gz'),
    ('afsluitingen', 'tijdelijke_verkeersmaatregelen_afsluitingen.xml.gz'),
    ('max_snelheden', 'tijdelijke_verkeersmaatregelen_maximum_snelheden.xml.gz'),
    ('brugopeningen', 'planningsfeed_brugopeningen.xml.gz'),
    ('werkzaamheden', 'planningsfeed_wegwerkzaamheden_en_evenementen.xml.gz'),
]
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data', 'events.json')
XSI_TYPE = '{http://www.w3.org/2001/XMLSchema-instance}type'
MAX_PER_SOURCE = {'actueel_beeld': 1500, 'werkzaamheden': 2500}
DEFAULT_MAX = 800


def local(tag):
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag


def parse_time(s):
    try:
        d = dt.datetime.fromisoformat(s.strip().replace('Z', '+00:00'))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d
    except Exception:
        return None


def in_nl(lat, lon):
    return 50.5 <= lat <= 53.8 and 3.0 <= lon <= 7.5


def pairs_from_poslist(text):
    nums = []
    for x in text.replace(',', ' ').split():
        try:
            nums.append(float(x))
        except ValueError:
            pass
    out = []
    for i in range(0, len(nums) - 1, 2):
        a, b = nums[i], nums[i + 1]
        if in_nl(a, b):
            out.append((a, b))
        elif in_nl(b, a):          # lon lat volgorde
            out.append((b, a))
    return out


def classify(typ, source, mobile, txt=''):
    t = typ.lower()
    x = (txt or '').lower()
    if source == 'brugopeningen' or 'bridge' in t:
        return 'brug'
    if 'spitsstrook' in x or 'hardshoulder' in t or 'rushhour' in t:
        return 'spits'
    if source == 'max_snelheden' or 'speedmanagement' in t:
        return 'snelheid'
    if source == 'afsluitingen' or 'roadorcarriagewayorlanemanagement' in t or 'closure' in t:
        return 'afsluiting'
    if 'maintenance' in t or 'construction' in t or 'roadworks' in t or source == 'werkzaamheden':
        return 'werk'
    if 'abnormaltraffic' in t:
        return 'file'
    if 'accident' in t:
        return 'ongeval'
    if 'obstruction' in t:
        return 'obstakel'
    return 'melding'


def extract(rec, source, now):
    typ = (rec.get(XSI_TYPE) or '').split(':')[-1]
    mob = txt = road = status = speed = None
    start = end = None
    lats, lons, poss = [], [], []
    for e in rec.iter():
        n = local(e.tag)
        t = (e.text or '').strip()
        if n == 'comment' and txt is None:
            for v in e.iter():
                if local(v.tag) == 'value' and (v.text or '').strip():
                    txt = v.text.strip()
                    break
        if not t:
            continue
        if n == 'mobilityType' and mob is None:
            mob = t
        elif n == 'roadNumber' and road is None:
            road = t
        elif n == 'overallStartTime' and start is None:
            start = parse_time(t)
        elif n == 'overallEndTime' and end is None:
            end = parse_time(t)
        elif n == 'validityStatus' and status is None:
            status = t
        elif n == 'latitude':
            try: lats.append(float(t))
            except ValueError: pass
        elif n == 'longitude':
            try: lons.append(float(t))
            except ValueError: pass
        elif n == 'posList':
            poss.append(t)
        elif n in ('speed', 'temporarySpeedLimit', 'speedLimit') and speed is None:
            speed = t
    pts = [(a, b) for a, b in zip(lats, lons) if in_nl(a, b)]
    for p in poss:
        pts.extend(pairs_from_poslist(p))
    info = {'type': typ, 'has_pos': bool(pts)}
    if status and status.lower() in ('suspended', 'cancelled'):
        return None, info
    horizon = dt.timedelta(minutes=120) if source == 'brugopeningen' else dt.timedelta(minutes=5)
    if start and start > now + horizon:
        return None, info
    if end and end < now:
        return None, info
    if not pts:
        return None, info
    # maximaal 10 punten bewaren (begin, einde en gelijkmatig ertussen)
    if len(pts) > 10:
        step = (len(pts) - 1) / 9.0
        pts = [pts[round(i * step)] for i in range(10)]
    kind = classify(typ, source, mob == 'mobile', txt)
    ev = {'i': (rec.get('id') or '')[:40], 'k': kind, 'lat': round(pts[0][0], 5), 'lon': round(pts[0][1], 5)}
    if len(pts) > 1:
        ev['p'] = [[round(a, 5), round(b, 5)] for a, b in pts]
    if mob == 'mobile':
        ev['m'] = 1
    if kind == 'brug':
        if start:
            ev['f'] = int(start.timestamp())
        if end:
            ev['u'] = int(end.timestamp())
    if txt:
        ev['t'] = txt[:100]
    if road:
        ev['r'] = road[:12]
    if speed:
        try:
            ev['s'] = int(float(speed))
        except ValueError:
            pass
    return ev, info


def open_source(filename, local_dir):
    if local_dir:
        return open(os.path.join(local_dir, filename), 'rb')
    req = urllib.request.Request(BASE + filename, headers={'User-Agent': 'Autometer/1.0 (github actions)'})
    return urllib.request.urlopen(req, timeout=120)


def process(source, filename, local_dir, now):
    events, types, no_pos = [], {}, 0
    cap = MAX_PER_SOURCE.get(source, DEFAULT_MAX)
    with open_source(filename, local_dir) as raw:
        gz = gzip.GzipFile(fileobj=raw) if filename.endswith('.gz') else raw
        for _, el in ET.iterparse(gz, events=('end',)):
            if local(el.tag) != 'situationRecord':
                continue
            ev, info = extract(el, source, now)
            types[info['type'] or '?'] = types.get(info['type'] or '?', 0) + 1
            if ev is None:
                if not info['has_pos']:
                    no_pos += 1
            elif len(events) < cap:
                events.append(ev)
            el.clear()
    return events, {'ok': True, 'n': len(events), 'types': types, 'no_pos': no_pos}


def main():
    local_dir = None
    if '--local' in sys.argv:
        local_dir = sys.argv[sys.argv.index('--local') + 1]
    now = dt.datetime.now(dt.timezone.utc)
    all_events, meta, any_ok = [], {}, False
    for source, filename in SOURCES:
        try:
            evs, m = process(source, filename, local_dir, now)
            all_events.extend(evs)
            meta[source] = m
            any_ok = True
        except Exception as e:                     # één kapotte bron mag de rest niet stoppen
            meta[source] = {'ok': False, 'err': (type(e).__name__ + ': ' + str(e))[:120]}
    if not any_ok:
        print('Alle bronnen mislukt:', json.dumps(meta), file=sys.stderr)
        sys.exit(1)
    # dubbele meldingen (zelfde id) eruit
    seen, uniq = set(), []
    for e in all_events:
        key = e['i'] or (e['lat'], e['lon'], e['k'])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    out = {'updated': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'sources': meta, 'events': uniq}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
    print('Klaar:', len(uniq), 'meldingen;', json.dumps({k: (v.get('n') if v.get('ok') else v.get('err')) for k, v in meta.items()}))


if __name__ == '__main__':
    main()

"""Build the Hill markets dashboard data (hill_clean.json) and the year x category cube (hill-cube.js)
straight from the three YouTube report workbooks. Reads only; nothing is written back to the workbooks."""
import json, re, sys, warnings, argparse
from datetime import datetime, timezone
import openpyxl, pandas as pd
warnings.filterwarnings('ignore')

CAT = {'homestay_hospitality': 'Homestay', 'general_travel_vlog': 'General travel', 'real_estate_land': 'Real estate',
       'coffee_estate_agriculture': 'Coffee estate', 'trekking_outdoor': 'Trekking', 'nature_wildlife': 'Nature',
       'off_topic': 'Off topic', 'festivals_culture': 'Festivals', 'food_dining': 'Food', 'news_current_events': 'News'}
UNCAT = 'Uncategorised'
NAMES = {'coorg': 'Coorg', 'chikmagalur': 'Chikmagalur', 'sakleshpur': 'Sakleshpur'}
cname = lambda s: CAT.get(str(s).strip(), None)

def sheet_rows(wb, name):
    return [[('' if c is None else c) for c in r] for r in wb[name].iter_rows(values_only=True)]
def find(rows, prefix, start=0):
    exact = prefix.endswith('=')
    p = prefix[:-1] if exact else prefix
    for i in range(start, len(rows)):
        c = str(rows[i][0]).strip()
        if (c == p) if exact else c.lower().startswith(p.lower()): return i
    raise KeyError(prefix)
def table(rows, hdr_prefix, start=0):
    """rows below the header row whose first cell starts with hdr_prefix, until a blank row"""
    h = find(rows, hdr_prefix, start); out = []
    for r in rows[h + 1:]:
        if str(r[0]).strip() == '' : break
        out.append(r)
    return h, out
def num(x):
    if isinstance(x, (int, float)): return x
    s = str(x).replace(',', '').replace('%', '').replace('x', '').strip()
    try: return float(s)
    except: return None
def i_or(x):
    n = num(x); return None if n is None else (int(round(n)) if abs(n - round(n)) < 1e-9 else n)
def qlab(q): return re.sub(r'(\d{4})Q(\d)', r'\1 Q\2', str(q))
def fmt_views(v):
    return f'{v/1e9:.1f}B' if v >= 1e9 else f'{v/1e6:.1f}M' if v >= 1e6 else f'{v/1e3:.1f}K'

TIERS = [('<100', ['<100']), ('100 to 1K', ['100-500', '500-1K']), ('1K to 10K', ['1K-5K', '5K-10K']),
         ('10K to 100K', ['10K-50K', '50K-100K']), ('100K+', ['100K-500K', '500K+'])]

def build(slug, path):
    print('reading', slug, flush=True)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    V = pd.read_excel(path, sheet_name='Videos Data'); C = pd.read_excel(path, sheet_name='Comments Data'); CH = pd.read_excel(path, sheet_name='Channels Data')
    V['year'] = V['published_at'].str[:4].astype(int)
    V['cat'] = V['category'].map(lambda c: CAT.get(c, UNCAT))
    gs = sheet_rows(wb, 'Growth Story'); fa = sheet_rows(wb, 'Format Analysis'); cb = sheet_rows(wb, 'Category Breakdown')
    cp = sheet_rows(wb, 'Channel Power Map'); ee = sheet_rows(wb, 'Engagement Efficiency'); sa = sheet_rows(wb, 'Sentiment Analysis')
    kn = sheet_rows(wb, 'Keywords & Network'); re_ = sheet_rows(wb, 'Real Estate Deep Dive'); ce = sheet_rows(wb, 'Comment Engagement'); dq = sheet_rows(wb, 'Data Quality')

    # years
    _, yr = table(gs, 'Year'); years = []
    for r in yr:
        if not re.fullmatch(r'\d{4}', str(r[0]).strip()): break
        if int(r[0]) >= 2017: years.append({'y': str(int(r[0])), 'n': i_or(r[1]), 'cum': i_or(r[2])})
    # surge
    si = find(gs, 'What drove the'); y2 = int(re.search(r'(\d{4}) inflection', gs[si][0]).group(1))
    _, sr = table(gs, 'Category=', si)
    surge = {'title': f'{y2-1} to {y2}', 'rows': [{'cat': cname(r[0]), 'n': i_or(r[1])} for r in sr if cname(r[0]) and (i_or(r[1]) or 0) > 0]}
    # categories
    _, cr = table(cb, 'Category=')
    cats = [{'cat': cname(r[0]), 'videos': i_or(r[1]), 'share': round(num(r[2]) * 100, 1), 'avg': i_or(r[3]) if num(r[3]) is not None else None, 'median': i_or(r[4]) if num(r[4]) is not None else None} for r in cr if cname(r[0])]
    di = find(cb, 'Single-channel')
    dominance = []
    for r in cb[di + 1:]:
        if str(r[0]).strip() == '': break
        if cname(r[0]): dominance.append({'cat': cname(r[0]), 'channel': str(r[1]).strip(), 'share': int(round(num(r[2]) * 100))})
    # channels
    _, tc = table(cp, 'Channel', find(cp, 'Top 15'))
    topChannels = [{'name': str(r[0]).strip(), 'views': i_or(r[3])} for r in tc[:5]]
    _, tr = table(cp, 'Subscriber tier'); tmap = {str(r[0]).strip(): (i_or(r[1]), i_or(r[2])) for r in tr}
    tiers = [{'tier': lab, 'channels': sum(tmap.get(k, (0, 0))[0] for k in ks), 'videos': sum(tmap.get(k, (0, 0))[1] for k in ks)} for lab, ks in TIERS]
    pi = find(ee, 'View concentration'); _, pr = table(ee, 'Percentile', pi)
    conc = [{'p': int(re.search(r'\d+', r[0]).group()), 'videos': i_or(r[1]), 'share': num(r[2])} for r in pr]
    _, er = table(ee, 'Category=')
    eff = [{'cat': cname(r[0]), 'ratio': num(r[2]), 'subs': i_or(r[3])} for r in er if cname(r[0])]
    dominance.sort(key=lambda d: -d['share']); dominance = dominance[:8]
    # sentiment
    _, so = table(sa, 'Label'); sd = {str(r[0]).strip(): (i_or(r[1]), num(r[2]) * 100) for r in so}
    sent = {'pos': round(sd['positive'][1], 1), 'neu': round(sd['neutral'][1], 1), 'neg': round(sd['negative'][1], 1), 'mix': round(sd['mixed'][1], 1), 'n': sum(v[0] for v in sd.values())}
    _, scr = table(sa, 'Category', find(sa, 'Sentiment by category'))
    sentCat = [{'cat': cname(r[0]), 'pos': num(r[2]), 'neu': num(r[4]), 'neg': num(r[3])} for r in scr if cname(r[0]) and (i_or(r[1]) or 0) >= 100]
    _, sq = table(sa, 'Quarter')
    sentTrend = [{'q': qlab(r[0]), 'pos': num(r[2]), 'neg': num(r[3])} for r in sq if (i_or(r[1]) or 0) >= 100]
    _, kr = table(kn, 'Keyword=')
    keywords = [{'k': str(r[0]), 'n': i_or(r[1]), 'cats': i_or(r[2])} for r in kr[:8]]
    _, rc = table(re_, 'Channel', find(re_, 'Top channels'))
    reChannels = [{'name': str(r[0]).strip(), 'videos': i_or(r[1]), 'views': i_or(r[2])} for r in rc[:5]]
    rv = V[V['category'] == 'real_estate_land'].groupby('year').size()
    last = sorted(V['year'].unique())[-5:]
    reYears = [{'y': str(y), 'n': int(rv.get(y, 0))} for y in last]
    _, cv = table(ce, 'Quarter')
    commentVol = [{'q': qlab(r[0]), 'n': i_or(r[1])} for r in cv][-8:]
    _, ev = table(ce, 'Category', find(ce, 'Evergreen'))
    evergreen = [{'cat': cname(r[0]), 'pct': num(r[2])} for r in ev if cname(r[0]) and (i_or(r[1]) or 0) >= 100]
    # format
    _, fr = table(fa, 'Format='); fd = {str(r[0]).strip(): i_or(r[1]) for r in fr}
    fmt = None
    if (fd.get('Shorts') or 0) > 0 and (fd.get('Long-form') or 0) > 0:
        tot = fd['Shorts'] + fd['Long-form']
        _, fe = table(fa, 'Category', find(fa, 'Like-to-view'))
        _, fdur = table(fa, 'Duration bucket')
        fmt = {'shorts': {'n': fd['Shorts'], 'pct': round(fd['Shorts'] / tot * 100, 1)}, 'long': {'n': fd['Long-form'], 'pct': round(fd['Long-form'] / tot * 100, 1)},
               'eng': [{'cat': cname(r[0]), 'shorts': num(r[1]), 'long': num(r[2])} for r in fe if cname(r[0])],
               'duration': [{'b': str(r[0]).replace('<=', 'Up to '), 'videos': i_or(r[1]), 'median': i_or(r[2])} for r in fdur if (i_or(r[1]) or 0) > 0]}
    views = float(V['view_count'].sum())
    mk = {'name': NAMES[slug], 'stats': {'videos': int(len(V)), 'channels': int(len(CH)), 'comments': int(len(C)), 'views': fmt_views(views), 'viewVideos': int(V['has_stats_snapshot'].sum())},
          'years': years, 'surge': surge, 'cats': cats, 'dominance': dominance, 'topChannels': topChannels, 'tiers': tiers, 'conc': conc, 'eff': eff, 'sent': sent,
          'sentCat': sentCat, 'sentTrend': sentTrend, 'keywords': keywords, 'reChannels': reChannels, 'reYears': reYears, 'commentVol': commentVol, 'evergreen': evergreen, 'format': fmt}
    notes = {str(r[0]).strip(): None for r in dq}
    dqt = [str(r[0]).strip() for r in dq if str(r[0]).strip()]
    mk['_dq'] = dqt; mk['_views'] = views; mk['_re_share'] = float((V['category'] == 'real_estate_land').mean())
    mk['_sheet_sub'] = {n: sheet_rows(wb, n)[1][0] for n in ['Growth Story', 'Channel Power Map', 'Engagement Efficiency', 'Keywords & Network', 'Content Gaps']}

    # cube pieces
    V['fmt'] = V['is_short'].map(lambda x: 2 if pd.isna(x) else (1 if x == 1 else 0))
    V['L'] = V['like_count'].notna()
    vagg = V.groupby(['year', 'cat', 'fmt']).agg(videos=('platform_id', 'count'), views=('view_count', 'sum'), likes=('like_count', 'sum'), comments=('comment_count', 'sum'), lw=('L', 'sum')).reset_index()
    vy = V.set_index('platform_id')[['year', 'cat']]
    C = C.join(vy, on='platform_id', rsuffix='_v')
    C = C[C['sentiment_label'].isin(['positive', 'neutral', 'mixed', 'negative']) & C['year'].notna()]
    sagg = C.groupby(['year', 'cat', 'sentiment_label']).size().reset_index(name='n')
    return mk, vagg, sagg, str(V['published_at'].max())[:10]

if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--coorg'); ap.add_argument('--chikmagalur'); ap.add_argument('--sakleshpur')
    ap.add_argument('--json', default='hill_clean_new.json'); ap.add_argument('--cube', default='hill-cube.js')
    a = ap.parse_args()
    out = {}; vaggs = {}; saggs = {}; asof = ''
    for slug in ['coorg', 'chikmagalur', 'sakleshpur']:
        mk, v, s, d = build(slug, getattr(a, slug)); out[slug] = mk; vaggs[slug] = v; saggs[slug] = s; asof = max(asof, d)
    # radar, same definitions as before
    vmax = max(m['stats']['videos'] for m in out.values()); wmax = max(m['_views'] for m in out.values()); rmax = max(m['_re_share'] for m in out.values())
    radar = {'axes': ['Content scale', 'Audience reach', 'Positive sentiment', 'Attention spread', 'Real-estate intent'],
             'v': {k: [round(m['stats']['videos'] / vmax * 100), round(m['_views'] / wmax * 100), round(m['sent']['pos']), round(100 - m['conc'][0]['share']), round(m['_re_share'] / rmax * 100)] for k, m in out.items()}}
    json.dump({'markets': out, 'radar': radar}, open(a.json, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    # cube
    cats = sorted(CAT.values()) + [UNCAT]
    ci = {c: i for i, c in enumerate(cats)}; LABELS = ['positive', 'neutral', 'mixed', 'negative']
    ys = sorted({int(y) for v in vaggs.values() for y in v['year']})
    vrows = []; srows = []
    for mi, slug in enumerate(['coorg', 'chikmagalur', 'sakleshpur']):
        for r in vaggs[slug].itertuples():
            vrows.append([mi, int(r.year), ci[r.cat], int(r.fmt), int(r.videos), int(r.views or 0), int(r.likes or 0), int(r.comments or 0), int(r.lw)])
        for r in saggs[slug].itertuples():
            srows.append([mi, int(r.year), ci[r.cat], LABELS.index(r.sentiment_label), int(r.n)])
    cube = {'generated': datetime.now(timezone.utc).strftime('%Y-%m-%d'), 'asof': asof, 'partialYear': int(asof[:4]),
            'markets': [{'id': k, 'name': NAMES[k]} for k in ['coorg', 'chikmagalur', 'sakleshpur']], 'cats': cats, 'years': ys, 'formats': ['long', 'short', 'unknown'], 'labels': LABELS,
            'videoCols': ['market', 'year', 'cat', 'format', 'videos', 'views', 'likes', 'comments', 'videosWithLikes'], 'videos': vrows,
            'sentCols': ['market', 'year', 'cat', 'label', 'comments'], 'sent': srows}
    with open(a.cube, 'w', encoding='utf-8') as f:
        f.write('/* Aggregate data cube for the Hill markets dashboard. Built from the three YouTube report workbooks. */\nwindow.HILL_CUBE=')
        json.dump(cube, f, separators=(',', ':')); f.write(';\n')
    for k, m in out.items(): print(k, m['stats'], 'sent', m['sent'], 'fmt', bool(m['format']), 'conc1', m['conc'][0])
    print('cube video rows', len(vrows), 'sent rows', len(srows), 'asof', asof, 'radar', radar['v'])

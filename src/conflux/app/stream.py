"""GET /stream: colección paralela, dedup, debrid-mark, url-health."""
# pylint: disable=broad-exception-caught,line-too-long
# broad-exception: resiliencia del agregador; line-too-long: regex/URLs/HTML embebido
import os
import re
import threading
import urllib.parse
from concurrent.futures import as_completed

from conflux.core import cfg, state as _st
from conflux.core.cfg import _eff_disabled_for, _es_pat, _pcfg, _strs, _PROF
from conflux.core.state import (
    _POOL,
    _POOL_BG,
    _POOL_WARM,
    _SERVED,
    COOLDOWN,
    COOLDOWN_T,
    FAIL_CD_T,
    FAIL_STREAK,
    HEALTH,
    SOURCES,
    STREAM_BUDGET,
    STREAM_TIMEOUT,
    _cache,
    _cget,
    _cset,
    _cswr,
    _health,
    log_ev,
    manifests,
)
from conflux.domain.lists import _M3U, _m3u_metas
from conflux.domain.sources import _id_alias, _resolve_sid
from conflux.domain.text import FLAGS, RANK, _ad_link, _disp_sig, _playable, _qscore, _skip_manifest, _spam, build_display, norm_stream
from conflux.infra.debrid import _db_cfgs, _debrid_mark
from conflux.infra.net import _session, fetch
from conflux.infra.easynews import _easynews
from conflux.infra.newznab import _newznab, _nntp_server
from conflux.infra.scrape import _scraper, _scraper_names
from conflux.infra.torrent_health import _hash_health
from conflux.infra.torznab import _torznab
from conflux.infra.zilean import _zilean

_inflight: dict = {}            # (stype,sid) -> estado compartido

_slock    = threading.Lock()

_RE_LIMIT  = re.compile(r'daily limit|limit reached|link limit|quota', re.IGNORECASE)

_WORTH_T       = 1.2    # tras esto solo se espera a fuentes que aportan
_WAIT_MIN_EWMA = 10.0   # ewma de filas únicas que hace a una fuente "esperable"

def _collect_skip(i, stype, sid, dis):
    """Por qué NO consultar la fuente i (skip blando), o None si toca fetch.
    dis viene capturado del hilo del request: _PROF es thread-local y los
    workers del pool verían siempre el set global."""
    name = SOURCES[i].name
    if name in dis:
        return 'deshabilitada'
    m = manifests[i] if i < len(manifests) else None
    r = _skip_manifest(m, stype, sid)
    if r:
        return r
    cd = COOLDOWN.get(name)
    if cd and _st.CLOCK.time() < cd[0]:                                # cuota o fallos: saltar
        return f'en espera ({cd[1]})'
    return None


def _quota_hit(ss):
    """La respuesta lleva aviso de cuota/rate-limit (disyuntor 12h)."""
    return any(isinstance(s, dict) and _RE_LIMIT.search(str(s.get('title') or '')) for s in ss)


def _collect_one(i, stype, sid, dis):
    """Fetch de una fuente -> (nombre, streams, usable). Health + disyuntores."""
    name = SOURCES[i].name
    skip = _collect_skip(i, stype, sid, dis)
    if skip:
        if skip != 'deshabilitada':
            _health(name, True, skip, 0)
        return name, [], 0
    name, d, ss = _collect_fetch(i, stype, sid)
    if _quota_hit(ss):
        COOLDOWN[name] = (_st.CLOCK.time() + COOLDOWN_T, 'cuota')       # disyuntor 12h
        _health(name, True, 'cuota agotada → espera 12h', 0)
        return name, [], 0
    good = _collect_health(name, d, ss)
    return name, good, len(good)

def _collect_health(name, d, ss):
    """Health + cooldown por racha de fallos (o nada si responde bien).
    -> lista usable: _skip_stream corre UNA vez aquí — el merge recibe
    checked=True y no la repite."""
    good = [s for s in ss if not _skip_stream(s)]
    _health(name, d is not None, '' if d is not None else 'timeout/error', len(good))
    if d is None and HEALTH[name]['streak'] >= FAIL_STREAK:        # racha de fallos: descanso
        COOLDOWN[name] = (_st.CLOCK.time() + FAIL_CD_T, 'fallos')
    return good


def _collect_fetch(i, stype, sid):
    """El fetch real de la fuente (post-guards)."""
    name, base = SOURCES[i]
    d = fetch(f"{base}/stream/{stype}/{urllib.parse.quote(sid, safe=':')}.json",
              cfg.CFG.get('source_timeout') or STREAM_TIMEOUT)
    ss = d.get('streams') if isinstance(d, dict) else None
    if not isinstance(ss, list):
        ss = []            # "streams":null, tipo raro o JSON no-dict
    return name, d, ss


def _merge_key(s):
    """Clave dedup del stream: infoHash (canónica) o URL — minúsculas."""
    k = s.get('infoHash') or s.get('url') or s.get('externalUrl') or s.get('ytId')
    return str(k).lower() if k else None          # infoHash: Ytztvio usa MAYÚSCULAS


def _skip_stream(s):
    """Filtro de entrada unificado (merge + contrib): no-dict, spam, promo
    externalUrl-only o stream sin localizador reproducible (STM-001)."""
    return not isinstance(s, dict) or _spam(s) or _ad_link(s) or not _playable(s)


def _collect_merge(state, name, streams, checked=False):
    """Merge dedup + norm de los streams de la fuente en state.
    checked=True: el caller (worker) ya filtró con _skip_stream — no repetir."""
    for s in streams:
        try:
            if not checked and _skip_stream(s):
                continue
            k = _merge_key(s)
            if not k or k in state['seen']:
                continue
            state['seen'].add(k)
            nr = norm_stream(s, name)
        except Exception:                             # noqa: BLE001 — un stream
            continue                                  # malformado no mata el batch
        state['rows'].append(nr)
        sv = _SERVED.setdefault(name, {'n': 0, 'res': {}})
        sv['n'] += 1                                    # 5.2: qué fuente aporta y en qué calidad
        sv['res'][nr[1] or 'SD'] = sv['res'].get(nr[1] or 'SD', 0) + 1


def _collect_tz(stype, sid):
    """Worker Torznab (indexer local): mismo contrato que _collect_one."""
    try:
        ss = _torznab(stype, sid)
    except Exception as e:                              # noqa: BLE001 — indexer local nunca tumba el collect
        log_ev('src_worker', err=repr(e)[:100])
        return 'Torznab', [], 0
    ss = [s for s in ss if not _skip_stream(s)]
    return 'Torznab', ss, len(ss)


def _collect_zl(stype, sid):
    """Worker Zilean (hashlists DMM ya cacheadas): mismo contrato que _collect_one."""
    try:
        ss = _zilean(stype, sid)
    except Exception as e:                              # noqa: BLE001 — indexer local nunca tumba el collect
        log_ev('src_worker', err=repr(e)[:100])
        return 'Zilean', [], 0
    ss = [s for s in ss if not _skip_stream(s)]
    return 'Zilean', ss, len(ss)


def _collect_nz(stype, sid, prof=None):
    """Worker Newznab (usenet via TorBox): mismo contrato que _collect_one.
    prof=(name,cfg,shared) capturado en el request: _PROF es thread-local —
    sin propagarlo, las claves debrid/nntp del link no aplicarían aquí y los
    secretos globales del admin sí llegarían a los streams de terceros."""
    prev = None
    if prof is not None:
        prev = (getattr(_PROF, 'name', None), getattr(_PROF, 'cfg', None),
                getattr(_PROF, 'shared', False))
        _PROF.name, _PROF.cfg, _PROF.shared = prof
    try:
        try:
            ss = _newznab(stype, sid)
        except Exception as e:                          # noqa: BLE001 — indexer nunca tumba el collect
            log_ev('src_worker', err=repr(e)[:100])
            return 'Newznab', [], 0
        ss = [s for s in ss if not _skip_stream(s)]
        return 'Newznab', ss, len(ss)
    finally:
        if prev is not None:
            _PROF.name, _PROF.cfg, _PROF.shared = prev


def _collect_en(stype, sid):
    """Worker Easynews (usenet directo): mismo contrato que _collect_one."""
    try:
        ss = _easynews(stype, sid)
    except Exception as e:                              # noqa: BLE001 — fuente nunca tumba el collect
        log_ev('src_worker', err=repr(e)[:100])
        return 'Easynews', [], 0
    ss = [s for s in ss if not _skip_stream(s)]
    return 'Easynews', ss, len(ss)


def _collect_sc(name, stype, sid):
    """Worker de scraper integrado (yts/eztv/nyaa): mismo contrato."""
    try:
        ss = _scraper(name, stype, sid)
    except Exception as e:                              # noqa: BLE001 — scraper nunca tumba el collect
        log_ev('src_worker', err=repr(e)[:100])
        return name, [], 0
    ss = [s for s in ss if not _skip_stream(s)]
    return name, ss, len(ss)


def _worth_wait(pend, stype):
    """¿Merece la pena esperar a lo pendiente? Solo si alguna fuente aún sin
    responder aporta históricamente filas únicas en este tipo (ewma por stype
    en _SERVED — una fuente movie-only no decae por collects de series).
    Las que nunca aportan (muertas, siempre-duplicadas, cold-start lento) no
    detienen el release — sus filas caen igualmente al caché para la
    siguiente vista. Formato viejo (float global) se lee tal cual."""
    for nm in tuple(pend.values()):           # copia: el loop popea a la vez
        ew = (_SERVED.get(nm) or {}).get('ewma', _WAIT_MIN_EWMA)
        e = ew.get(stype, _WAIT_MIN_EWMA) if isinstance(ew, dict) else ew
        if e >= _WAIT_MIN_EWMA:
            return True
    return False


def _collect(key, state):
    stype, sid, dis = key                     # dis: sources_disabled efectivo (perfil)
    sid = _resolve_sid(stype, sid)            # kitsu/mal -> imdb para las fuentes
    prof = state.get('prof')                  # este hilo no hereda _PROF: sin
    if prof is not None:                      # propagarlo los _cfgget/_pcfg del
        _PROF.name, _PROF.cfg, _PROF.shared = prof     # collect (norm_sig, es_pat,
    t = None                                           # pref_pat) leen el global
    try:
        jobs = [(SOURCES[i].name, _POOL.submit(_collect_one, i, stype, sid, dis))
                for i in range(len(SOURCES))]
        jobs += [('Torznab', _POOL.submit(_collect_tz, stype, sid)),
                 ('Zilean', _POOL.submit(_collect_zl, stype, sid)),
                 ('Newznab', _POOL.submit(_collect_nz, stype, sid, state.get('prof'))),
                 ('Easynews', _POOL.submit(_collect_en, stype, sid))]
        jobs += [(nm, _POOL.submit(_collect_sc, nm, stype, sid))
                 for nm in _scraper_names()]                   # scrapers integrados (yts/eztv/nyaa)
        futs = [f for _, f in jobs]
        pend = {f: nm for nm, f in jobs}                       # fut -> nombre: quién cuelga
        t0 = _st.CLOCK.time()

        def _early_done():                                     # ~1.2s: si solo cuelgan fuentes
            if not _worth_wait(pend, stype):                   # que no aportan, despertar —
                state['done'].set()                            # waiters ya tienen el grueso
        t = threading.Timer(_WORTH_T, _early_done)
        t.daemon = True
        t.start()
        for f in as_completed(futs):
            pend.pop(f, None)
            try:
                name, streams, usable = f.result()
            except Exception as e:                              # noqa: BLE001 — el worker puede lanzar cualquier cosa
                log_ev('src_worker', err=repr(e)[:100])
                continue
            state['contrib'][name] = usable                     # por collect: sin mezclas
            with state['lock']:
                n0 = len(state['rows'])
                _collect_merge(state, name, streams, checked=True)
                added = len(state['rows']) - n0                 # valor real: filas únicas
                sv = _SERVED.setdefault(name, {'n': 0, 'res': {}, 'ewma': {}})
                ew = sv.setdefault('ewma', {})                   # ewma por stype: un sid
                if not isinstance(ew, dict):                     # de series no devalúa lo que
                    ew = sv['ewma'] = {}                         # aporta la fuente en movies
                ew[stype] = round(0.7 * ew.get(stype, added) + 0.3 * added, 1)
            if _st.CLOCK.time() - t0 >= _WORTH_T:              # aportante grande recién
                _early_done()                                  # aterrizado -> soltar si queda paja
    finally:
        if t:                                                   # collect rápido: suelta el timer
            t.cancel()
        try:
            with state['lock']:
                pat = _pref_pat()                         # resuelto 1 vez: no por fila
                final = sorted(state['rows'],
                               key=lambda r: _rowkey(r, pat))  # filas: re-score por perfil
        except Exception as e:                             # noqa: BLE001 — un sort
            log_ev('collect_sort', err=repr(e)[:100])      # roto no envenena la
            with state['lock']:                            # key: degrada a rows sin
                final = list(state['rows'])                # ordenar, no muere
        with _slock:
            _cset(_cache, key, final)
            _inflight.pop(key, None)
        state['done'].set()          # despierta a handle_stream antes del budget
        _st.served_save()            # ewma persistido: el próximo arranque ya sabe quién aporta
        log_ev('collect_done', sid=key[1], contrib=state['contrib'])


def _ensure_collect(key):
    with _slock:
        state = _inflight.get(key)
        if state is None:
            state = {'rows': [], 'seen': set(), 'contrib': {}, 'done': threading.Event(), 'lock': threading.Lock(),
                     'prof': (getattr(_PROF, 'name', None), getattr(_PROF, 'cfg', None),
                              getattr(_PROF, 'shared', False))}
            _inflight[key] = state
            threading.Thread(target=_collect, args=(key, state), daemon=True).start()
        return state


_STREAM_TEXT = ('name', 'title', 'description')


def _ex_out(streams):
    """Filtro stream_exclude (estilo AIOStreams): fuera lo que matchee el regex
    en name/title/description — p.ej. 'cam,screener,ts' para no ver rips de cine."""
    if not streams:
        return streams
    pat = cfg._ex_pat()                                # override de perfil si lo hay
    return [s for s in streams if not pat.search(
        ' '.join(str(s.get(k) or '') for k in _STREAM_TEXT))]


def _adult_out(streams):
    """parental (perfil/global): fuera streams con etiquetas adultas."""
    en = (_pcfg() or {}).get('parental', cfg.CFG.get('parental'))
    if not streams or not en:
        return streams
    return [s for s in streams if not cfg.RE_ADULT.search(
        ' '.join(str(s.get(k) or '') for k in _STREAM_TEXT))]


_REX_C: dict = {}                       # (key, tuple(pats)) -> [compiled]


def _rex_pats(key):
    """stream_*_regex (perfil/global) -> compilados cacheados. Los patrones
    rotos se registran y se saltan — un regex malo del usuario no rompe el
    stream (comportamiento AIOStreams: avisar, no morir)."""
    pats = _strs((_pcfg() or {}).get(key))
    if pats is None:
        pats = _strs(cfg.CFG.get(key))
    if not pats:
        return []
    ck = (key, tuple(pats))
    out = _REX_C.get(ck)
    if out is None:
        out = []
        for p in pats:
            try:
                out.append(re.compile(p))
            except re.error as e:
                log_ev('regex_bad', key=key, pat=p[:60], err=str(e)[:80])
        _REX_C[ck] = out
    return out


def _rex_text(s):
    return ' '.join(str(s.get(k) or '') for k in _STREAM_TEXT)


def _rex_ex_out(streams):
    """stream_exclude_regex: fuera lo que matchee CUALQUIER patrón."""
    pats = _rex_pats('stream_exclude_regex')
    if not streams or not pats:
        return streams
    return [s for s in streams if not any(p.search(_rex_text(s)) for p in pats)]


def _rex_req_out(streams):
    """stream_required_regex: solo pasa lo que matchee ALGÚN patrón."""
    pats = _rex_pats('stream_required_regex')
    if not streams or not pats:
        return streams
    return [s for s in streams if any(p.search(_rex_text(s)) for p in pats)]


def _req_out(streams):
    """Filtro stream_required: solo sobrevive lo que matchee ALGÚN término
    (required de AIOStreams — p.ej. ['es','latino'] = solo audio ES)."""
    terms = _strs((_pcfg() or {}).get('stream_required'))
    if terms is None:
        terms = cfg.CFG.get('stream_required')
    if not streams or not terms:
        return streams
    pat = cfg._ex_re(terms)                            # mismas reglas: <=3 borde, >=4 substring
    return [s for s in streams if pat.search(
        ' '.join(str(s.get(k) or '') for k in _STREAM_TEXT))]


def _user_filters(streams):
    """Cadena exclude→adult→required con el texto por stream calculado UNA vez:
    los 5 filtros por separado re-construían el join name+title+description en
    cada pase (5 joins+búsquedas por fila). Si ningún filtro está activo no
    construye ni un texto."""
    if not streams:
        return streams
    ex = cfg._ex_pat()
    ad = cfg.RE_ADULT \
        if ((_pcfg() or {}).get('parental', cfg.CFG.get('parental'))) else None
    rex_ex = _rex_pats('stream_exclude_regex')
    rex_req = _rex_pats('stream_required_regex')
    terms = _strs((_pcfg() or {}).get('stream_required'))
    if terms is None:
        terms = cfg.CFG.get('stream_required')
    req = cfg._ex_re(terms) if terms else None
    ex_on = ex.pattern != '(?!)'                         # '(?!)' = filtro vacío (_ex_re/RE_EX)
    if not ex_on and ad is None and not rex_ex and not rex_req and req is None:
        return streams                                   # sin filtros activos: 0 regex, 0 joins
    out = []
    for s in streams:
        if not _user_drop(s, ex_on, ex, ad, rex_ex, rex_req, req):
            out.append(s)
    return out


def _user_drop(s, ex_on, ex, ad, rex_ex, rex_req, req):
    """True si el stream cae en algún filtro de usuario. El texto
    name+title+description se construye UNA vez por stream."""
    t = _rex_text(s)
    if (ex_on and ex.search(t)) or (ad is not None and ad.search(t)) \
            or any(p.search(t) for p in rex_ex):
        return True                                     # excluded: término, adulto o regex
    if req is not None and not req.search(t):
        return True                                     # required: no matchea -> fuera
    return bool(rex_req) and not any(p.search(t) for p in rex_req)


def _pref_pat():
    """stream_preferred -> patrón compilado (o None). Resolución UNA vez por
    request/sort — hacerlo por fila re-leía config y re-escapaba términos.
    Con términos no-vacíos el compile va memoizado (_ES_PAT_C) — con override
    de perfil cada request re-compilaba el mismo patrón."""
    terms = _strs((_pcfg() or {}).get('stream_preferred'))
    if terms is None:
        terms = cfg.CFG.get('stream_preferred')
    if not terms:
        return None
    k = ('pref',) + tuple(terms)
    p = cfg._ES_PAT_C.get(k)
    if p is None:
        if len(cfg._ES_PAT_C) > 64:
            cfg._ES_PAT_C.clear()
        p = cfg._ex_re(terms)
        cfg._ES_PAT_C[k] = p
    return p


def _pref_text(out):
    """Texto del stream sobre el que busca stream_preferred."""
    return ' '.join(str(out.get(k) or '') for k in _STREAM_TEXT)


_MIN_SEEDS = 10        # medido en vivo: <10 seeds = swarm no conectable
                       # (TTFB>50s); los reportados por tracker son optimistas

# Audio que el reproductor WEB no decodifica (verificado: MKV DD+ → vídeo
# sin sonido). El stack solo sirve la WebUI — un stream mudo es inviable
# aquí: pierde boosts y cae bajo los de audio AAC/compatible. Codecs que
# no aparecen en el título no se penalizan (desconocido != hostil).
_AUDIO_BAD = re.compile(
    r'\b(DDP?\+?|E-?AC-?3|AC-?3|DTS(-HD)?|TrueHD|Atmos|FLAC|PCM)\b', re.I)


def _audio_hostil(out):
    """Codec de audio que el player web no decodifica (DD+/AC3/DTS/…)."""
    if not isinstance(out, dict):
        return False
    return bool(_AUDIO_BAD.search(
        (out.get('title') or '') + ' ' + (out.get('name') or '')))


_MULTI_AUDIO = re.compile(r'\b(Multi|Dual)\b', re.I)


def _audio_multi(out):
    """Más de una pista de audio (Dual/Multi o ≥2 flags de idioma en la
    línea 🔊). Por transcode el player expone el selector de pistas —
    en reproducción directa el navegador solo oye la pista por defecto."""
    if not isinstance(out, dict):
        return False
    nm = out.get('name') or ''
    return bool(_MULTI_AUDIO.search(nm)) or len(FLAGS.findall(nm)) >= 2


def _transcode_on():
    """Transcode de audio hostil via engine /hlsv2 — requiere engine_url
    (interna, la resuelve el engine como mediaURL) y una base pública
    por la que el navegador alcance /hlsv2/."""
    return bool(cfg._cfgget('engine_transcode', True)
                and _engine_url() and _st._public_base())


def _rank_tier(out, seeds, cached):
    """0 = reproducible directo; 1 = audio hostil salvado por transcode
    (solo si el swarm vive — un transcode sobre torrent muerto no sirve);
    2 = inviable. Tiers: viables > transcodificables > inviables."""
    if (isinstance(out, dict) and out.get('infoHash')
            and _audio_hostil(out)):
        alive = seeds >= _MIN_SEEDS or (bool(cached) and bool(_db_cfgs()))
        return 1 if (alive and _transcode_on()) else 2
    return 0 if _viable_stream(out, seeds, cached) else 2


def _viable_stream(out, seeds, cached=0):
    """¿Puede reproducirse? url/directo siempre (sin swarm); torrent solo si
    reporta ≥_MIN_SEEDS o está cached CON debrid configurado — el flag '☁️'
    de upstream sin debrid no implica copia cacheada real. Un stream
    inviable no recibe boosts (ES/preferred): no debe vencer a uno sano."""
    if _audio_hostil(out):
        return False                                    # audio indecodificable
    if not (isinstance(out, dict) and out.get('infoHash')):
        return True                                     # http/usenet: sin P2P
    if _eng_dead(out['infoHash']):                      # engine no llega al swarm
        return False
    return seeds >= _MIN_SEEDS or (bool(cached) and bool(_db_cfgs()))


def _seed_score(r, pat=None):
    """seeds crudos + boosts de preferencia: idioma ES (+500) y
    stream_preferred (+300 si matchea el título). Solo en viables."""
    if not _viable_stream(r[0], r[2], r[4]):
        return r[2]
    if pat is None:
        pat = _pref_pat()
    return r[2] + 500 * (1 if r[5]['es'] else 0) + _pref_hit(r[0], pat)


def _pref_hit(out, pat):
    """+300 si el texto del stream matchea el patrón preferred ya compilado."""
    return 300 if pat is not None and pat.search(_pref_text(out)) else 0


def _pref_boost(out):
    """stream_preferred: boost (no filtro) — tercera pata de exclude/required/
    preferred de AIOStreams: 'remux,es' sube esos releases sin matar el resto."""
    return _pref_hit(out, _pref_pat())


_LIGHT_GB = 15.0   # <=15GB = stream "ligero" (STR-001): cabe en conexiones normales


def _size_band(sz):
    """Penalización de tamaño (STR-002) por bandas — un REMUX de 80GB no gana a
    un WEB-DL de 8GB solo por 'más bytes = más bitrate'. Dentro de la misma
    banda sigue ganando el mayor (proxy de bitrate); tamaño desconocido = 0.
    Sort ascendente -> penalización positiva: 0 ligero/desconocido, 1 medio,
    3 enorme."""
    if not sz:
        return 0
    if sz <= _LIGHT_GB:
        return 0
    if sz <= 40:
        return 1
    return 3


_SORT_FNS = {'res': lambda r: -RANK.get(r[1], 0), 'cached': lambda r: -r[4],
             'quality': lambda r: -r[5],
             'seeds': lambda r: -(r[2] + (_pref_boost(r[0])    # ES ya va en r[2]
                                        if _viable_stream(r[0], r[2], r[4])
                                        else 0)),
             'size': lambda r: (_size_band(r[3]), -r[3])}
_SORT_DEF = ('res', 'cached', 'quality', 'seeds', 'size')


def _sort_order():
    """stream_sort efectivo (perfil/global): criterios whitelistados; los no
    mencionados van detrás en orden por defecto. Vacío/raro -> default."""
    ov = _strs((_pcfg() or {}).get('stream_sort'))
    if ov is None:
        ov = _strs(cfg.CFG.get('stream_sort'))
    if not ov:
        return _SORT_DEF
    order = [x for x in ov if x in _SORT_FNS]
    return tuple(order + [x for x in _SORT_DEF if x not in order]) or _SORT_DEF


def _rowkey(r, pat=None):
    """Orden: viabilidad > resolución > debrid-cached > calidad >
    seeds(con boost es del global) > size (bandas). Un inviable NUNCA
    corona aunque tenga más seeds (STR-004/006)."""
    if pat is None:
        pat = _pref_pat()
    return (_rank_tier(r[0], r[2], r[4]),
            -RANK.get(r[1], 0), -r[4], -_qscore(r[5] if len(r) > 5 else {}),
            -_seed_score(r, pat), (_size_band(r[3]), -r[3]))


def _lang_rows(rows):
    """rows -> (out,res,seeds,size,cached,qscore) con el patrón de idioma
    EFECTIVO del request: un perfil con stream_langs distinto re-puntúa y
    re-etiqueta la entrada cacheada (el flag/seeds horneados son del global)."""
    pc = _pcfg()
    ovr = _strs(pc.get('stream_langs')) if isinstance(pc, dict) else None
    pat = _es_pat()
    dsig = _disp_sig()      # knobs de display efectivos: las filas comparten el
    rr = []                  # caché global — una firma distinta (horneada por
    for r in rows:           # otro perfil/hilo) exige re-etiquetar aquí
        if not isinstance(r, tuple):                     # entrada legacy: dict
            rr.append((r, 'SD', 0, 0, 0, 0))             # ya formateado
            continue
        out, res, seeds, size, cached, f, short = r
        es = bool(pat.search(f.get('text', ''))) if ovr else f['es']
        ih = out.get('infoHash') if isinstance(out, dict) else None
        espd = _eng_alive_speed(ih)
        ds = f.get('_dsig')                  # sin sello = fila legacy: conservar
        if es != f['es'] or (ds is not None and ds != dsig) \
                or f.get('_espd', 0) != espd:
            f = dict(f)
            f['es'] = es
            f['_dsig'] = dsig
            f['_espd'] = espd               # medición horneada en el patrón
            f['espeed'] = espd              # badge 🚀 MB/s en _display_t1
            out = dict(out)
            out['name'], out['title'] = build_display(f, short)
        idx = f.get('indexer')
        if ih and idx:
            if len(_IH_IDX) > _IDX_CAP:
                _IH_IDX.clear()
            _IH_IDX[ih.lower()] = idx        # el veredicto lo atribuye a la familia
        sc = seeds * _idx_factor(idx)        # familia muerta: seeds valen menos
        if ih and _eng_alive_ih(ih):
            sc += _ENG_ALIVE_BONUS + min(int(espd / 1000), _ENG_SPEED_CAP)
        sc += 500 if es and _viable_stream(out, sc, cached) else 0
        rr.append((out, res, sc, size, cached, _qscore(f)))
    return rr


def _light_pass(rr):
    """Pase ligero (STR-001): si el top-3 visible son solo archivos >15GB, el
    mejor stream ligero conocido sube al puesto 2 — el usuario ve una opción
    viable para conexiones limitadas sin perder el #1 de máxima calidad.
    Tamaño desconocido no cuenta como 'ligero' ni como 'pesado'.
    `stream_light: false` en config desactiva el pase."""
    if not cfg._cfgget('stream_light', True) or len(rr) < 3:
        return rr
    if not all(r[3] and r[3] > _LIGHT_GB for r in rr[:3]):
        return rr                                # ya hay ligero o desconocido arriba
    i = next((i for i, r in enumerate(rr) if r[3] and r[3] <= _LIGHT_GB), None)
    if i is None:
        return rr
    return rr[:1] + [rr[i]] + rr[1:i] + rr[i + 1:]


def _rows_out(rows):
    rr = _lang_rows(rows)
    if _ENG_DEAD:                                        # veredicto muerto:
        rr = [r for r in rr if not _eng_dead_gone(       # fuera del todo —
              r[0].get('infoHash') if isinstance(r[0], dict) else None)]
    mx = cfg._cfgget('stream_max_gb', 0) or 0              # 0 = sin límite; policy knob
    if mx:                                               # (un 4K de 80GB no siempre gana)
        rr = [r for r in rr if not r[3] or r[3] <= mx]   # size desconocido -> no castigar
    order = _sort_order()
    pat = _pref_pat()                                    # 1 vez por sort: antes por fila
    if order == _SORT_DEF:                               # caso común: key plana, sin dispatch
        rr.sort(key=lambda r: (_rank_tier(r[0], r[2], r[4]),
                               -RANK.get(r[1], 0), -r[4], -r[5],
                               -(r[2] + (_pref_hit(r[0], pat)
                                        if _viable_stream(r[0], r[2], r[4])
                                        else 0)),
                               (_size_band(r[3]), -r[3])))
    else:
        rr.sort(key=lambda r: (_rank_tier(r[0], r[2], r[4]),) + tuple(
            -(r[2] + (_pref_hit(r[0], pat)
                      if _viable_stream(r[0], r[2], r[4]) else 0))
            if o == 'seeds' else _SORT_FNS[o](r)
            for o in order))
    return [r[0] for r in _light_pass(rr)]


_OUT_C: dict = {}          # (key, sig) -> out filtrado+ordenado (pre-debrid)
_OUT_CAP = 200


def _sig_list(k):
    """Knob lista efectivo (perfil > global) como tupla para la firma."""
    v = _strs((_pcfg() or {}).get(k))
    if v is None:
        v = _strs(cfg.CFG.get(k))
    return tuple(v or ())


def _pipe_sig():
    """Firma de TODOS los knobs que afectan al pipeline post-collect
    (_lang_rows/_rows_out/_user_filters/_light_pass). MISMA salida si la
    firma coincide; un knob nuevo en el pipeline debe entrar aquí o los
    requests servirían resultados con la config anterior (stale)."""
    pc = _pcfg() or {}
    return (
        _sig_list('stream_exclude'), _sig_list('stream_exclude_regex'),
        _sig_list('stream_required'), _sig_list('stream_required_regex'),
        _sig_list('stream_preferred'), _sig_list('stream_sort'),
        tuple(_strs(pc.get('stream_langs')) or ()),       # langs: solo perfil
        bool((_pcfg() or {}).get('parental', cfg.CFG.get('parental'))),
        cfg._cfgget('stream_max_gb', 0) or 0,
        bool(cfg._cfgget('stream_light', True)),
        tuple(sorted(_ENG_DEAD)),      # veredictos: un ih muerto/vivo nuevo
        tuple(sorted(_ENG_ALIVE)),     # cambia filtrado y score — sin ellos el
        tuple(sorted((k, tuple(v)) for k, v in _IDX_V.items())),
        *_disp_sig(),                  # memo serviría score/lista stale hasta
    )                                   # el próximo collect


def _rows_pipe(rows, key):
    """_rows_out + _user_filters memoizados por (key, firma de config):
    el path warm recomponía el pipeline entero por request (~57ms a 2k
    filas con filtros); con firma igual es un hit de dict.
    Solo para rows FINALES (caché): el entry retiene la referencia a rows
    y verifica identidad — un collect nuevo (TTL) produce otro objeto ->
    miss -> recomputa (nunca stale por id() reciclado). Devuelve COPIA de
    la lista — _debrid_mark/_url_health mutan slots y contaminarían el
    caché compartido entre perfiles."""
    k = (key, _pipe_sig())
    ent = _OUT_C.get(k)
    if ent is not None and ent[1] is rows:
        return list(ent[0])
    out = _user_filters(_rows_out(rows))
    if len(_OUT_C) >= _OUT_CAP:            # acotado: ids×firmas; clear simple
        _OUT_C.clear()                     # (LRU fino no compensa a 200 entradas)
    _OUT_C[k] = (out, rows)
    return list(out)


def _nntp_mark(out):
    """Streams usenet-SN llevan el marcador '_nntp' en fila cacheada —
    'servers' se ata por request sobre COPIA con el servidor efectivo
    (perfil>global): hornear los creds en el caché compartido se los
    serviría a cualquier link /cfg/ que pida el mismo título."""
    marks = [i for i, s in enumerate(out) if '_nntp' in s]
    if not marks:
        return
    srv = _nntp_server()                              # efectivo; shared: solo link
    for i in marks:
        if srv is None:
            out[i] = None                             # sin nntp propio: fuera —
            continue                                  # no se le prestan los del admin
        s2 = dict(out[i])
        s2.pop('_nntp')
        s2['servers'] = [srv]
        out[i] = s2
    out[:] = [s for s in out if s is not None]


# ---- precalentado del engine P2P (STR-005): play casi instantáneo ----
_WARM_C: dict = {}            # (ih,fi) -> ts del último warm
_WARM_PEND: set = set()       # warms en vuelo — dedup entre requests seguidas
_WARM_TTL = 900               # 15min: el engine suelta torrents idle
_WARM_TIMEOUT = 25
_WARM_MAX_B = 4 << 20      # tope de lectura: el Range pide 1MB — un engine
                           # que lo ignore no puede hacer leer el fichero
                           # entero hasta el timeout (hasta 25s x velocidad)

# ---- veredicto engine (stats.json post-warm): swarm que el engine no sirve ----
_ENG_DEAD: dict = {}          # ih -> ts — engine intentó y apenas mueve bytes
_ENG_ALIVE: dict = {}         # ih -> (ts, speed B/s) — engine sirviendo probado
_ENG_DEAD_TTL = 1800          # 30min: los swarms reviven; un veredicto no condena
_ENG_CHECK_S = 20             # espera post-warm antes de leer stats.json
_ENG_MIN_TRIES = 10           # tries por debajo = engine aún arrancando: inconcluso
_ENG_MIN_SPEED = 200_000      # B/s — 1080p necesita ~250KB/s+; una sola muestra
_ENG_MIN_DELTA = 4_000_000    # B en 20s — ~<200KB/s sostenido = no reproduce
_ENG_FULL_FILE = 0.95         # file >=95% descargado: reproduce desde disco
                              #   aunque el swarm ya no entregue nada


def _eng_dead(ih):
    """¿Veredicto vigente de engine-incapaz para este infoHash? Solo se marca
    tras probarlo contra el engine real (warm): los 'seeds' que reporta el
    indexer no miden si ESTE engine llega a ese swarm (wire muerto / peers
    inalcanzables — caso real: 286 tries, 0 conns)."""
    ts = _ENG_DEAD.get(ih.lower() if isinstance(ih, str) else ih, 0)
    return bool(ts) and _st.CLOCK.time() - ts < _ENG_DEAD_TTL


def _eng_dead_gone(ih):
    """Veredicto DEAD vigente -> el stream sale de la lista del todo.
    Degradar no basta: el pin 'LAST USED' del cliente recorona el último
    pick si la card sigue servida (caso real: batch con 918 tries/0 conns
    repick cada episodio). El veredicto ya exige dos muestras reales contra
    el engine; un falso positivo solo oculta el ih por TTL (30min)."""
    return _eng_dead(ih)


def _eng_alive_ih(ih):
    """¿Veredicto ALIVE vigente? Un ih probado sirviendo (conns>2 o >=200KB/s)
    merece coronar sobre 'seeds' declarados — el indexer miente, stats.json no."""
    e = _ENG_ALIVE.get(ih.lower() if isinstance(ih, str) else ih, 0)
    ts = e[0] if isinstance(e, tuple) else e        # legacy: valor=ts suelto
    return bool(ts) and _st.CLOCK.time() - ts < _ENG_DEAD_TTL


def _eng_alive_speed(ih):
    """B/s medidos en el veredicto ALIVE vigente (0 sin medición fresca)."""
    e = _ENG_ALIVE.get(ih.lower() if isinstance(ih, str) else ih)
    if not e:
        return 0
    ts, sp = e if isinstance(e, tuple) else (e, 0)
    ok = _st.CLOCK.time() - ts < _ENG_DEAD_TTL and sp >= _ENG_MIN_SPEED
    return sp if ok else 0


# ---- familia medida: veredictos agregados por indexer ----------------------
# El ih cambia por torrent; el indexer repite (Rutracker/NyaaSi/…). Si los
# torrents de una familia mueren en el engine de forma sistemática, sus
# 'seeds' declarados valen menos en el orden — prior aprendido antes del warm.
_IH_IDX: dict = {}          # ih -> indexer (aprendido en _lang_rows)
_IDX_V: dict = {}           # indexer -> [alive, dead, ts]
_FAM_PEND: dict = {}        # indexer -> ts de sonda familiar en vuelo
_FAM_PEND_TTL = 300         # 5min: si el veredicto no llega, se re-sondea
_IDX_CAP = 4000             # cota _IH_IDX (misma escala que _NORM_C)
_IDX_TTL = 21600            # 6h: la memoria de familia caduca
_ENG_ALIVE_BONUS = 2000     # ih probado vivo: base de la corona viable
_ENG_SPEED_CAP = 4000       # tope del extra por velocidad medida (KB/s)


def _idx_verdict(ih, alive):
    """Atribuye el veredicto del ih a su indexer (si se conoce)."""
    idx = _IH_IDX.get(ih.lower() if isinstance(ih, str) else ih)
    if not idx:
        return
    if len(_IDX_V) > 500:
        for k in sorted(_IDX_V, key=lambda x: _IDX_V[x][2])[:250]:
            _IDX_V.pop(k, None)
    _FAM_PEND.pop(idx, None)                 # veredicto aterrizado
    v = _IDX_V.setdefault(idx, [0, 0, 0])
    v[0 if alive else 1] += 1
    v[2] = _st.CLOCK.time()


def _idx_factor(idx):
    """Multiplicador de confianza por indexer (0-1]: verdicts agregados.
    Familia con más muertes que vidas penaliza sus seeds declarados
    (caso real: Rutracker jura 186 -> engine 45KB/s); sin evidencia o
    evidencia empatada = 1.0. Caduca a _IDX_TTL — las familias se curan."""
    v = _IDX_V.get(idx) if idx else None
    if not v or _st.CLOCK.time() - v[2] > _IDX_TTL or not v[0] + v[1]:
        return 1.0
    return min(1.0, (v[0] + 1) / (v[1] + 1))


def _eng_stats(engine, ih, fi):
    """stats.json del engine -> (conns, tries, speed, down, reqs, found,
    file_down, file_len) o None (evictado / error / payload no-dict).
    reqs/found = total de numRequests/numFound de sus trackers — found==0
    tras anunciar es la firma de engine-sordo (o swarm realmente vacío:
    mismo veredicto). file_down/file_len = progreso del file pedido (0 si
    el engine no lo reporta — los callers lo tratan como 'sin info')."""
    try:
        u = f"{engine}/{ih}/{fi}/stats.json"
        d = _session(urllib.parse.urlsplit(u).netloc).get(u, timeout=6).json()
        if not isinstance(d, dict):
            return None                                     # 'null': evictado
        srcs = [x for x in (d.get('sources') or []) if isinstance(x, dict)]
        files = d.get('files') or []
        fent = files[fi] if isinstance(fi, int) and 0 <= fi < len(files) else {}
        return (d.get('swarmConnections') or 0,
                d.get('connectionTries') or 0,
                d.get('downloadSpeed') or 0,
                d.get('downloaded') or 0,
                sum(x.get('numRequests') or 0 for x in srcs),
                sum(x.get('numFoundUniq') or x.get('numFound') or 0
                    for x in srcs),
                fent.get('downloaded') or 0,
                fent.get('length') or 0)
    except Exception:                                # noqa: BLE001 — best-effort
        return None


def _eng_alive(s):
    """Muestra inequívocamente viva: bajando a >=200KB/s reales. Ya no
    basta conns>2 — un swarm con 3 conns y ~0 B/s (caso real: el ih
    coronó con 🚀 0.0 MB/s) no reproduce nada; sin velocidad cae al
    eval DEAD por delta y sale de la lista."""
    return s is not None and s[2] >= _ENG_MIN_SPEED


def _eng_prune():
    """Cota de los veredictos (dicts globales acotados, misma regla que
    _url_prune): purga la mitad más vieja de cada dict."""
    for d in (_ENG_DEAD, _ENG_ALIVE):
        for k in sorted(d, key=lambda k: d[k])[:len(d) // 2]:
            d.pop(k, None)


_ENG_PROBE_IH = 'dd8255ecdc7ca55fb0bbf81323d87062db1f6d1c'   # BBB ~500 seeds


_CTRL_C: dict = {}          # engine_url -> (ts, control_alive)
_CTRL_PEND: dict = {}       # engine_url -> Event — dedup de sondas en vuelo
_CTRL_LOCK = threading.Lock()
_CTRL_TTL = 120             # el estado sordo/oyente del engine es GLOBAL:
                            # una sonda responde por todos los ihs ~2min
_CTRL_WAIT = 35             # > GET(8s)+wait(15s)+stats(6s): cubrir la sonda


def _eng_control_alive(engine):
    """Wrapper con cache+dedup sobre _eng_control_probe: en una ráfaga de
    veredictos sordos (sordera global del engine marca MUCHOS ih a la vez)
    cada llamada creaba un engine BBB efímero + 15s de espera — la propia
    avalancha de sondas retroalimentaba la tormenta de announces que se
    estaba midiendo. Ahora una sonda en vuelo la comparten todas (esperan
    su veredicto) y el resultado se cachea _CTRL_TTL por engine_url."""
    now = _st.CLOCK.time()
    v = _CTRL_C.get(engine)
    if v and now - v[0] < _CTRL_TTL:
        return v[1]
    with _CTRL_LOCK:
        ev = _CTRL_PEND.get(engine)
        if ev is None:
            ev = threading.Event()
            _CTRL_PEND[engine] = ev
            mine = True
        else:
            mine = False
    if not mine:
        ev.wait(_CTRL_WAIT)                  # se suma a la sonda en vuelo
        v = _CTRL_C.get(engine)
        return bool(v and _st.CLOCK.time() - v[0] < _CTRL_TTL and v[1])
    try:
        ok = _eng_control_probe(engine)
    except Exception:                        # noqa: BLE001 — nunca al timer
        ok = False
    _CTRL_C[engine] = (_st.CLOCK.time(), ok)
    if len(_CTRL_C) > 50:                    # cota: engines configurados pocos
        for k in sorted(_CTRL_C, key=lambda k: _CTRL_C[k][0])[:25]:
            _CTRL_C.pop(k, None)
    ev.set()                                 # despierta a los que esperaban
    with _CTRL_LOCK:
        _CTRL_PEND.pop(engine, None)
    return ok


def _eng_control_probe(engine):
    """Control de sordera global (mismo truco que la sonda del watchdog):
    engine efímero en Big Buck Bunny + ~15s. conns>0 o found>0 = el engine
    OYE trackers -> una firma 'anunció y nadie respondió' en el sospechoso
    es real (su swarm está vacío); si el control tampoco oye nada es el
    engine entero el sordo — inconcluso (lo cubre el watchdog). Sin el
    control la sordera global marcaba DEAD hasta swarms de 500 seeds."""
    try:
        tr = ('tr=tracker%3Audp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce'
              '&tr=tracker%3Audp%3A%2F%2Fopen.stealth.si%3A80%2Fannounce')
        s = _session(urllib.parse.urlsplit(engine).netloc)
        s.get(f'{engine}/{_ENG_PROBE_IH}/0?{tr}',
              headers={'Range': 'bytes=0-1023'}, timeout=8).close()
        threading.Event().wait(15)
        st = _eng_stats(engine, _ENG_PROBE_IH, 0)
        return st is not None and (st[0] > 0 or st[5] > 0)
    except Exception:                                # noqa: BLE001 — best-effort
        return False


def _eng_stats_check(engine, ih, fi):
    """Veredicto por dos muestras de stats.json a +20s/+40s: ALIVE solo con
    velocidad real >=200KB/s (conns>2 ya no basta — un ih con 3 conns y
    0 B/s coronó con '🚀 0.0 MB/s'; sin speed cae al eval DEAD: tries>=10
    moviendo <4MB/20s = muerto funcional aunque esté 'conectado');
    DEAD si el engine hizo su parte y
    el stream no es reproducible — tries>=10 moviendo <4MB/20s (=<200KB/s
    sostenido; para 1080p hace falta ~250KB/s+, un swarm a 59KB/s nunca
    reproduce aunque baje), o anunció a sus trackers y NINGUNO devolvió
    peers — pero la firma sorda exige control (_eng_control_alive): durante
    la sordera global del engine TODOS los ihs la muestran (falso positivo
    masivo real — marcó DEAD hasta swarms sanos). tries<10, found>0 sin
    dial, stats ausente o control muerto = inconcluso.
    Las esperas van por Timer y no por el worker del pool: bajo ráfaga
    (ventana maratón + sondas, ~200 tareas en _POOL_WARM x4) el check
    bloqueado tardaba ~40min en correr y el veredicto llegaba tarde."""
    if len(_ENG_DEAD) + len(_ENG_ALIVE) > 2000:
        _eng_prune()
    _timer(_ENG_CHECK_S, _eng_check_s1, engine, ih, fi)


def _timer(delay, fn, *a):
    t = threading.Timer(delay, fn, args=a)
    t.daemon = True                 # veredictos best-effort: no retienen shutdown
    t.start()


def _eng_mark_alive(ih, speed=0):
    _ENG_ALIVE[ih.lower()] = (_st.CLOCK.time(), speed or 0)
    _ENG_DEAD.pop(ih.lower(), None)
    _idx_verdict(ih, True)


def _eng_check_s1(engine, ih, fi):
    s1 = _eng_stats(engine, ih, fi)
    if _eng_alive(s1):
        _eng_mark_alive(ih, s1[2])
        return
    _timer(_ENG_CHECK_S, _eng_check_s2, engine, ih, fi, s1)


def _eng_check_s2(engine, ih, fi, s1):
    s2 = _eng_stats(engine, ih, fi)
    if _eng_alive(s2):
        _eng_mark_alive(ih, s2[2])
        return
    if s2 is not None and len(s2) > 7 and s2[7] \
            and s2[6] >= s2[7] * _ENG_FULL_FILE:
        _eng_mark_alive(ih, s2[2])          # file ~completo: se sirve de disco
        return                              #   aunque el swarm esté muerto
    tried = (s1 is not None and s1[1] >= _ENG_MIN_TRIES) \
        or (s2 is not None and s2[1] >= _ENG_MIN_TRIES)
    deaf = s2 is not None and s2[4] > 0 and s2[5] == 0   # anunció: 0 peers
    # delta solo existe con AMBAS muestras: con s1 ausente no hay baseline —
    # stats ausente = inconcluso, no delta=0 (antes un s1 perdido + s2 con
    # tries>=10 condenaba sin medir un solo byte: falso positivo real si el
    # engine reinicia o evicta el torrent entre muestras). Negativo = contadores
    # reiniciados (engine recreó el torrent): la ventana no es medible.
    delta = (s2[3] - s1[3]) if s1 is not None and s2 is not None else None
    if deaf and not tried and not _eng_control_alive(engine):
        return                          # sordera probablemente global: inconcluso
    if (tried or deaf) and delta is not None \
            and 0 <= delta < _ENG_MIN_DELTA:
        _eng_mark_dead(ih, s1, s2, delta)


def _eng_mark_dead(ih, s1, s2, delta):
    """Veredicto DEAD: 30min fuera + penaliza a la familia indexer."""
    _ENG_DEAD[ih.lower()] = _st.CLOCK.time()
    _ENG_ALIVE.pop(ih.lower(), None)
    _idx_verdict(ih, False)
    log_ev('engine_dead', ih=ih[:12], delta=delta,
           tries=max(s1[1] if s1 else 0, s2[1] if s2 else 0))


def _engine_url():
    """cfg.engine_url (vacío = feature off); normalizada sin slash final."""
    return (cfg._cfgget('engine_url') or '').rstrip('/')


_ENG_MAX_TRS = 5            # cada fuente re-anuncia cada 30s+DNS: la tormenta
                            # de announces acumulados (engines x trackers) es lo
                            # que reincide la sordera global — 5 bastan: los
                            # top trackers llevan el grueso del swarm y dht:
                            # cubre el descubrimiento residual


def _engine_trackers(s):
    """tracker: sources saneados para el engine. Fuera dominios .local —
    nombres mDNS/LAN (retracker.local y similares) jamás resuelven desde
    fuera y su announce falla para siempre alimentando el peerSearch —
    y tope _ENG_MAX_TRS: el engine re-anuncia TODAS las fuentes cada 30s
    más DNS por cada una; con ~25 la tormenta de announces ahoga al
    propio engine (caso real: ~50 DNS q/s y engines nuevos sordos)."""
    out: list = []
    for u in (s.get('sources') or []):
        if not (isinstance(u, str) and u.startswith('tracker:')):
            continue
        try:
            host = urllib.parse.urlsplit(u[len('tracker:'):]).hostname or ''
        except Exception:                                   # noqa: BLE001
            host = ''
        if host.endswith('.local'):
            continue
        out.append(u)
        if len(out) >= _ENG_MAX_TRS:
            break
    return out


def _engine_media_url(engine, s):
    """/{ih}/{fi}?tr=…&tr=dht:<ih> — la url que el engine resuelve
    internamente para warm y transcode. Las fuentes dht: crean un canal
    DHT de descubrimiento de peers (server.js 58268) — segundo camino
    cuando los trackers no responden (engines por URL no traen DHT de
    serie: peerSearch.sources se sustituye por la lista tr=)."""
    ih, fi = s['infoHash'], s.get('fileIdx', 0)
    trs = '&'.join('tr=' + urllib.parse.quote(u)
                   for u in _engine_trackers(s))
    return f"{engine}/{ih}/{fi}?tr=dht%3A{ih}" + (f"&{trs}" if trs else '')


def _engine_warm_one(engine, s, delay=0):
    """GET Range ~1MB al engine leyéndolo entero: precalienta announce+
    conexiones+metadata, la cabecera del contenedor (moov) y las primeras
    piezas — al dar play el TTFB es ~1-2s en vez de 5-15s — Y mide el
    throughput real del wire (bytes/tiempo): >=200KB/s marca ALIVE con la
    velocidad medida (el 🚀 sale al instante y con el número real, no una
    proxy). Coste: ~1MB de bajada por warm (tope _WARM_MAX_B si el engine
    ignora el Range) — necesario en engines que
    solo bajan lo pedido (libtorrent): los 64B de antes dejaban
    downloadSpeed~0 en las muestras del veredicto -> inconcluso sin badge.
    La medida solo es honesta si las piezas venían DEL WIRE: compara
    files[fi].downloaded pre/post — un ih re-visitado con cabecera ya en
    disco 'mide' ~100MB/s de lectura local aunque su swarm esté muerto
    (caso real: 🚀 82.1 MB/s -> play estrellado). File ~completo sí vale:
    ahí el disco ES la reproducción.
    `delay` escalona el arranque (ver _warm_stagger): los announces se
    reparten en el tiempo en vez de salir en ráfaga."""
    ih, fi = s['infoHash'], s.get('fileIdx', 0)
    try:
        if delay > 0:
            threading.Event().wait(delay)
        u = _engine_media_url(engine, s)
        pre = _eng_stats(engine, ih, fi)   # files[fi].downloaded pre-fetch:
        t0 = _st.CLOCK.time()              # detecta si el MB medido venía del
        r = _session(urllib.parse.urlsplit(u).netloc).get(  # wire o del disco
            u, headers={'Range': 'bytes=0-1048575'},
            timeout=_WARM_TIMEOUT, stream=True)         # sesión por host: keep-alive entre warms
        try:
            got = 0
            for chunk in r.iter_content(65536):
                got += len(chunk)
                if got >= _WARM_MAX_B \
                        or _st.CLOCK.time() - t0 > _WARM_TIMEOUT:
                    break                               # engine vivo pero wire lento
        finally:
            r.close()
        log_ev('engine_warm_ok', ih=ih[:12])
        bps = got / max(_st.CLOCK.time() - t0, 0.01)
        post = _eng_stats(engine, ih, fi)
        # la piezas servidas desde disco no miden swarm: fresh = bytes que el
        # file ganó por el wire durante el fetch; si <mitad eran nuevos y el
        # file no está ~completo, bps describe al DISCO (caso real: 🚀 82MB/s
        # en un ih cuyo swarm iba a <200KB/s — el play se estrelló igual)
        has_f = (pre is not None and len(pre) > 7
                 and post is not None and len(post) > 7 and post[7])
        fresh = post[6] - pre[6] if has_f else got
        if got >= 1024 * 1024 and bps >= _ENG_MIN_SPEED and (
                fresh >= got // 2
                or (post is not None and len(post) > 7 and post[7]
                    and post[6] >= post[7] * _ENG_FULL_FILE)):
            _eng_mark_alive(ih, int(bps))
        # probe-priming: con las piezas de cabecera ya en disco, un GET al
        # probe del engine deja el resultado cacheado (probe_cache por
        # file_idx) — al dar play el master/variant no esperan el ffprobe
        # (~5-15s menos en el arranque en frío). Solo si el warm trajo datos:
        # sondear un torrent muerto quema ~25s de ffprobe en vano. Best-effort
        # total: el engine re-probea en el play si esto falla.
        if got >= 65536:
            try:
                media_q = urllib.parse.quote(u, safe='')
                pr = _session(urllib.parse.urlsplit(u).netloc).get(
                    f"{engine}/hlsv2/probe?mediaURL={media_q}",
                    timeout=_WARM_TIMEOUT)
                log_ev('engine_probe_prime', ih=ih[:12], code=pr.status_code)
                pr.close()
            except Exception as pe:                       # noqa: BLE001
                log_ev('engine_probe_prime_err', ih=ih[:12], err=repr(pe)[:60])
    except Exception as e:                            # noqa: BLE001 — best-effort
        log_ev('engine_warm_err', ih=ih[:12], err=repr(e)[:80])
    finally:
        _WARM_PEND.discard((ih, fi))
    try:
        _POOL_WARM.submit(_eng_stats_check, engine, ih, fi)  # veredicto en ~20s
    except Exception:                                 # noqa: BLE001 — pool cerrado
        pass


def _transcode_marks(streams):
    """Audio hostil + engine: añade al stream la playlist HLS del engine
    (/hlsv2/<id>/master.m3u8?mediaURL=…): sale h264+AAC fMP4 —
    el navegador lo decodifica todo. mediaURL usa engine_url (interna);
    el master lo pide el navegador por la base pública (nginx lo
    proxifica al engine). infoHash/sources SE CONSERVAN — el player
    (web worker) prefiere 'url' cuando existe, así el row sigue siendo
    el torrent para cualquier vista que filtre/agrupe por P2P
    (bingeGroup, selector P2P). Solo se quita notWebReady: el transcode
    sí es web-ready. Dict copiado: el caché comparte filas."""
    if not _transcode_on():
        return
    multi = bool(cfg._cfgget('engine_transcode_multi', False))
    engine, pub = _engine_url(), _st._public_base()
    for i, s in enumerate(streams):
        if not (isinstance(s, dict) and s.get('infoHash')
                and (_audio_hostil(s)
                     or (multi and _audio_multi(s)))):
            continue
        media = urllib.parse.quote(_engine_media_url(engine, s), safe='')
        s2 = dict(s)
        bh = s2.get('behaviorHints')
        if isinstance(bh, dict) and bh.get('notWebReady'):
            s2['behaviorHints'] = {k: v for k, v in bh.items()
                                   if k != 'notWebReady'}
        s2['url'] = (f"{pub}/hlsv2/t/master.m3u8?mediaURL={media}"
                     '&maxAudioChannels=2')
        s2['name'] = (s2.get('name') or '') + ' TC'
        streams[i] = s2
        log_ev('engine_transcode', ih=s['infoHash'][:12])


_WARM_TOP = 3               # torrents del top a precalentar (elección 1ª-3ª)
_WARM_FAM = 2               # sondas extra: un rep por familia indexer sin medir
_WARM_PEND_CAP = 6          # engines en vuelo -> saltan las sondas familiares
                            # (la presión de announces reincide la sordera del
                            # engine ~cada 15-20min; el top-warm se mantiene
                            # siempre — es el que calienta el play real)
_WARM_STAGGER_S = 6         # pacing global entre arranques de warm: ~15
_WARM_NEXT_T = 0.0          #   engines en <1min reincidieron la sordera a
                            #   los ~3min del burst (observado 2026-11-30:
                            #   6.7h limpio de noche, primera ráfaga de la
                            #   mañana -> sordo). Los announces se reparten.


def _warm_stagger():
    """Segundos a esperar antes de este warm — rate-limit GLOBAL de
    arranques de engines (todos los call sites: top, sondas, maratón).
    El primero de cada ráfaga entra al instante; el resto se reparte."""
    global _WARM_NEXT_T
    t = max(_st.CLOCK.time(), _WARM_NEXT_T)
    _WARM_NEXT_T = t + _WARM_STAGGER_S
    return max(0.0, t - _st.CLOCK.time())


def _engine_warm(streams, fam=True):
    """Encola el warm de los primeros _WARM_TOP torrents de la lista (ya
    ordenada por viabilidad): si elige entre los primeros el play entra
    caliente. Además sonda un representante por familia indexer sin
    evidencia fresca (_IDX_V): su veredicto re-puntúa TODA la familia.
    fam=False (collects internos de maratón) o >=_WARM_PEND_CAP engines
    en vuelo -> solo el top-warm: cada engine creado anuncia a ~11
    trackers cada 30s y la carga sostenida acelera la sordera global.
    Dedup (ih,fi) 15min + en vuelo. Off: engine_url vacío o
    engine_warm=false."""
    engine = _engine_url()
    if not engine or not cfg._cfgget('engine_warm', True):
        return
    now = _st.CLOCK.time()
    # cotas: entradas >TTL son peso muerto — purga la mitad más vieja
    if len(_WARM_C) > 4000:
        for k in sorted(_WARM_C, key=lambda k: _WARM_C[k])[:2000]:
            _WARM_C.pop(k, None)
    if len(_NEXT_C) > 1000:
        for k in sorted(_NEXT_C, key=lambda k: _NEXT_C[k])[:500]:
            _NEXT_C.pop(k, None)
    done = 0
    for s in streams[:_WARM_TOP * 4]:             # el top intercala http/usenet
        if done >= _WARM_TOP:
            break
        ih = s.get('infoHash')
        if not isinstance(ih, str) or len(ih) != 40:
            continue                                  # http/usenet: sin engine
        if _eng_dead(ih):
            continue                # probado inservible: no recrear el engine
        k = (ih.lower(), s.get('fileIdx', 0))
        if k in _WARM_PEND or now - _WARM_C.get(k, 0) < _WARM_TTL:
            continue                                  # ya caliente/en vuelo
        _WARM_C[k] = now
        _WARM_PEND.add(k)
        _POOL_WARM.submit(_engine_warm_one, engine, s,
                          _warm_stagger())  # pool propio: no ahoga el BG
        log_ev('engine_warm', ih=ih[:12])
        done += 1
    if not fam or len(_WARM_PEND) >= _WARM_PEND_CAP:
        return                                     # presión acotada: solo top-warm
    _engine_warm_fam(engine, streams, now)


def _engine_warm_fam(engine, streams, now):
    """Sonda un representante por familia indexer sin medir (_IDX_V): su
    veredicto re-puntúa TODA la familia. fam_seen cubre TODOS los indexers,
    no solo los que toca el top-N."""
    fam_done = 0
    fam_seen = set()
    for s in streams:
        if fam_done >= _WARM_FAM:
            break
        ih = s.get('infoHash')
        if not isinstance(ih, str) or len(ih) != 40:
            continue
        idx = _IH_IDX.get(ih.lower())
        if not idx or idx in fam_seen:
            continue
        v = _IDX_V.get(idx)
        if v and v[0] + v[1] and now - v[2] < _IDX_TTL:
            fam_seen.add(idx)                      # familia ya medida: cubierta
            continue
        if now - _FAM_PEND.get(idx, 0) < _FAM_PEND_TTL:
            fam_seen.add(idx)                  # sonda en vuelo (veredicto ~80s)
            continue
        if _eng_dead(ih):
            continue              # rep muerto: probar con otro de su familia
        k = (ih.lower(), s.get('fileIdx', 0))
        if k in _WARM_PEND or now - _WARM_C.get(k, 0) < _WARM_TTL:
            fam_seen.add(idx)                      # el top-N ya lo calienta
            continue
        fam_seen.add(idx)
        _FAM_PEND[idx] = now
        _WARM_C[k] = now
        _WARM_PEND.add(k)
        _POOL_WARM.submit(_engine_warm_one, engine, s, _warm_stagger())
        log_ev('engine_warm_fam', ih=ih[:12], idx=idx)
        fam_done += 1


_NEXT_C: dict = {}          # sid -> ts del último pre-collect de los eps siguientes
_NEXT_DEPTH = 3             # ventana de maratón: pre-colecta E+1..E+3


def _next_ep_warm(stype, sid, pre):
    """Maratón: lanza el collect+warm de los _NEXT_DEPTH episodios siguientes
    — al abrir S:E+n la lista sale del caché al instante, su top ya está
    caliente y las familias indexer ya evaluadas (handle_stream corre su
    propio _engine_warm dentro). Dedup 15min por sid origen. `pre` marca
    collect interno: no encadena otra ventana. Off con engine_warm=false."""
    if pre or stype != 'series' or not cfg._cfgget('engine_warm', True):
        return
    m = re.fullmatch(r'(tt\d+):(\d+):(\d+)', sid)
    if not m:
        return
    now = _st.CLOCK.time()
    if now - _NEXT_C.get(sid, 0) < _WARM_TTL:
        return
    _NEXT_C[sid] = now
    base, season, ep = m.group(1), m.group(2), int(m.group(3))
    try:
        for d in range(1, _NEXT_DEPTH + 1):
            _POOL_BG.submit(_next_ep_one, f'{base}:{season}:{ep + d}')
    except Exception:                               # noqa: BLE001 — pool cerrado
        _NEXT_C.pop(sid, None)


def _next_ep_one(nxt):
    try:
        handle_stream('series', nxt, _pre=True)
        log_ev('next_ep_warm', sid=nxt)
    except Exception as e:                          # noqa: BLE001 — best-effort
        log_ev('next_ep_err', sid=nxt, err=repr(e)[:80])


def handle_stream(stype, sid, _pre=False):
    """GET /stream — agrega fuentes (pool), dedup, ordena, marca debrid y filtra urls muertas."""
    sid = _id_alias(stype, sid)                  # imdb fantasma -> canónico (cfg)
    if sid.startswith('m3u:'):                              # canales M3U propios
        if not _M3U:
            _m3u_metas()
        u = _M3U.get(sid)
        return {'streams': [{'name': 'M3U', 'title': 'Canal propio', 'url': u}] if u else []}
    key = (stype, sid, tuple(sorted(_eff_disabled_for(stype))))  # off+groups por perfil
    hit = _cget(_cache, key)
    if hit is not None:
        out = _rows_pipe(hit, key)
        _debrid_mark(out)                          # debrid marca copias: fuera del caché
        _nntp_mark(out)                            # 'servers' efectivo por request
        _url_health(out)                           # veredicto muerto filtra también el caché
        _hash_health(out)                          # veredictos scrape: filtran también el caché
        _engine_warm(out, fam=not _pre)            # precalienta el top en el engine
        _next_ep_warm(stype, sid, _pre)            # maratón: ep+1 precaliente
        _transcode_marks(out)                      # audio hostil -> HLS del engine
        return {'streams': out}
    stale = _cswr(_cache, key)
    if stale is not None:
        # SWR: la lista expirada (<1h) se sirve ya y el collect revalida en
        # background — el usuario no paga los 3.2s de budget en cada revisita.
        _ensure_collect(key)
        out = _rows_pipe(stale, key)
        _debrid_mark(out)
        _nntp_mark(out)
        _url_health(out)                           # los veredictos malos filtran
        _hash_health(out)                          # también dentro del stale
        _engine_warm(out, fam=not _pre)
        _next_ep_warm(stype, sid, _pre)
        _transcode_marks(out)
        return {'streams': out}
    state = _ensure_collect(key)
    state['done'].wait(STREAM_BUDGET)
    hit = _cget(_cache, key)
    if hit is not None:
        # collect terminado: rows finales ya cacheados — la pipe memoiza y
        # TODOS los waiters comparten filtrado+sort en vez de re-ejecutarlo.
        out = _rows_pipe(hit, key)
    else:
        with state['lock']:
            # early-done: rows parciales en vuelo — no memoizar (siguen
            # llegando stragglers; el collect las ordenará al finalizar).
            out = _user_filters(_rows_out(state['rows']))            # filtros usuario tras dedup/rank
    _debrid_mark(out)                                        # si hay key: cache + resolve /r/
    _nntp_mark(out)                                          # 'servers' efectivo por request
    _url_health(out)                                         # HEAD async a streams http
    _hash_health(out)                                        # infoHash sin swarm ni hints fuera
    _engine_warm(out, fam=not _pre)                        # precalienta el top en el engine
    _next_ep_warm(stype, sid, _pre)                        # maratón: ep+1 precaliente
    _transcode_marks(out)                                    # audio hostil -> HLS del engine
    return {'streams': out}



# ---- health-check de streams HTTP (3.4): HEAD async, muertos filtrados ----
_URL_BAD: dict = {}        # url -> ts marcado muerto (reintento a los 30min)

_URL_OK: dict = {}        # url -> ts verificado vivo

_URLH_PATH = os.path.join(_st._STATE_DIR, '.url-health.json')   # veredictos persistidos


def _urlh_save():
    """Veredictos -> disco atómico (META-001): una url muerta no vuelve a
    servirse ni a costar otro HEAD en el arranque siguiente."""
    _st.health_save(_URLH_PATH, _URL_BAD, _URL_OK)

def _url_todo(streams, now):
    """urls externas http sin veredicto reciente -> candidatas a HEAD (máx 15).
    Las marcadas malas también reentran pasados 30min: un timeout transitorio
    o un 4xx de CDN caduco no condenan la url para siempre."""
    return [s['url'] for s in streams
            if s.get('url', '').startswith('http') and not _st._self_url(s['url'])
            and now - _URL_BAD.get(s['url'], (0, 0))[1] > 1800
            and now - _URL_OK.get(s['url'], 0) > 1800][:15]


_URL_PEND: set = set()      # HEADs en vuelo — sin dedup cada request re-encola
                            # las mismas 15 urls mientras el probe anterior corre


def _url_head(u):
    """HEAD async: <400 -> vivo; 4xx/5xx -> muerte segura; resto -> 1 strike."""
    try:
        r = _session(urllib.parse.urlsplit(u).netloc).head(u, timeout=3, allow_redirects=True)
        if r.status_code < 400:
            _URL_OK[u] = _st.CLOCK.time()
            _URL_BAD.pop(u, None)
        else:
            _URL_BAD[u] = (2, _st.CLOCK.time())                 # 4xx/5xx: muerte segura
    except Exception:                                    # noqa: BLE001 — timeout/SSL/cualquiera = strike
        st, _ = _URL_BAD.get(u, (0, 0))
        _URL_BAD[u] = (st + 1, _st.CLOCK.time())                # timeout: strike
    _URL_PEND.discard(u)
    _urlh_save()


def _url_prune():
    """Cota de memoria de los veredictos: purga la mitad más vieja de cada dict."""
    for u in sorted(_URL_BAD, key=lambda u: _URL_BAD[u][1])[:len(_URL_BAD) // 2]:
        _URL_BAD.pop(u, None)
    for u in sorted(_URL_OK, key=lambda u: _URL_OK[u])[:len(_URL_OK) // 2]:
        _URL_OK.pop(u, None)


def _url_health(streams):
    """Streams http: los confirmados muertos salen de la lista; los desconocidos
    se HEAD-encolan async (máx 15, 3s). Fallo transitorio (timeout) solo cuenta
    medio strike — 2 strikes o un 4xx/5xx confirman muerte."""
    now = _st.CLOCK.time()
    if len(_URL_BAD) + len(_URL_OK) > 2000:
        _url_prune()
    # Un pase: veredicto BAD resuelto una vez por url — antes _url_todo + filtro
    # lo consultaban dos veces. Los muertos vigentes no entran en todo (su ts
    # <1800 ya los excluye del criterio de antigüedad). `_URL_PEND` evita
    # re-encolar HEADs ya en vuelo (requests consecutivos con las mismas urls).
    out: list = []
    todo: list = []
    empty_bad = not _URL_BAD                  # sin malos: tras llenar el cupo
    for i, s in enumerate(streams):           # de probes el resto no filtra nada
        u = s.get('url')
        if isinstance(u, str) and u.startswith('http') and not _st._self_url(u):
            v = _URL_BAD.get(u)
            if v is not None and v[0] >= 2 and now - v[1] < 1800:
                continue                      # muerto confirmado y vigente: fuera
            if len(todo) < 15 and u not in _URL_PEND \
                    and (v is None or now - v[1] > 1800) \
                    and now - _URL_OK.get(u, 0) > 1800:
                todo.append(u)                # sin veredicto fresco: HEAD async
                _URL_PEND.add(u)
                if empty_bad and len(todo) == 15:
                    out.extend(streams[i + 1:])
                    break
        out.append(s)
    streams[:] = out
    for u in todo:
        try:
            _POOL_BG.submit(_url_head, u)
        except Exception:                                 # noqa: BLE001 — pool cerrado
            _URL_PEND.discard(u)


_st.health_load(_URLH_PATH, _URL_BAD, _URL_OK)   # veredictos del proceso anterior
_st.served_load()                                # ewma de contribución del proceso anterior

"""Manifests upstream, res_* e impedancia de ids (R1: parseo semántico)."""
# pylint: disable=broad-exception-caught,line-too-long
# broad-exception: resiliencia del agregador; line-too-long: regex/URLs/HTML embebido
import json
from contextlib import suppress

from conflux.core.cfg import _cfgget
from conflux.core.state import (
    CLOCK,
    _MF_CACHE,
    _POOL_BG,
    SOURCES,
    _atomic_json,
    _cset,
    _open,
    as_dict,
    manifests,
)
from conflux.infra.net import fetch


def _load_manifests_cache():
    """Manifests persistidos del arranque anterior: el proxy responde al instante
    y refresh_manifests() en background trae la versión fresca (ventana fría ~0).
    El caché va por NOMBRE de fuente — alinear por índice rompería el routing si
    sources.json cambia entre arranques (manifest[i] sería de otra fuente)."""
    with suppress(OSError, ValueError, AttributeError, TypeError):
        disk = json.load(_open(_MF_CACHE))
        if not isinstance(disk, dict):                    # formato viejo (lista posicional): no fiable
            return None
        out = [disk.get(s.name) for s in SOURCES]
        if sum(1 for m in out if m) >= len(SOURCES) // 2:
            return out
    return None


def _persist_manifests():
    """manifests[] -> {nombre: manifest} para _MF_CACHE (alineado por nombre)."""
    return {SOURCES[i].name: m for i, m in enumerate(manifests)
            if i < len(SOURCES) and isinstance(m, dict)}


def refresh_manifests():
    """Re-descarga manifests de todas las fuentes (reintenta cold-starts) y persiste."""
    try:
        from conflux.infra.mediafusion import provision    # local: domain->infra puntual
        provision()           # sync: mediafusion entra en SOURCES antes de enumerar
    except ImportError:                                      # módulo ausente: no bloquear
        pass
    try:
        fs = [_POOL_BG.submit(fetch, base + '/manifest.json', 10) for _, base in SOURCES]
    except RuntimeError:                     # pool ya cerrado en teardown del intérprete
        return
    manifests[:] = [f.result() for f in fs]
    try:
        retry = [(i, _POOL_BG.submit(fetch, SOURCES[i].base + '/manifest.json', 20))
                 for i, m in enumerate(manifests) if not m]
    except RuntimeError:                     # pool cerrado en teardown
        retry = []
    for i, f in retry:
        m = f.result()
        if m:
            manifests[i] = m                    # cold-start (vercel) al segundo intento
    with suppress(OSError, TypeError, ValueError):
        _atomic_json(_MF_CACHE, _persist_manifests())


def res_of(m):
    """Lista normalizada de recursos del manifest (str o dict -> nombre)."""
    return [r if isinstance(r, str) else r.get('name') or r.get('id', '')
            for r in (m or {}).get('resources', [])]


def res_types(m, res):
    """Tipos declarados para un recurso; None = sin restricción declarada."""
    for r in (m or {}).get('resources', []):
        if isinstance(r, dict) and (r.get('name') or r.get('id')) == res:
            return set(r.get('types') or []) or None
    return None


def res_prefixes(m, res):
    """idPrefixes declarados para un recurso; None = sin restricción declarada.
    Normaliza quitando ':' final — upstreams inconsistentes: DesiFlix declara
    'dsx:' y MediaFusion 'tmdb:'/'tvdb:'/'mal:' con colon mientras _id_prefix
    devuelve 'dsx'/'tmdb' sin él -> el gate los saltaba para sus propios ids."""
    for r in (m or {}).get('resources', []):
        if isinstance(r, dict) and (r.get('name') or r.get('id')) == res:
            return {str(p).rstrip(':') for p in (r.get('idPrefixes') or [])} or None
    return None


_idmap: dict = {}            # (pref, base_id) -> imdb cacheado

_PREFIX_SRC = {'kitsu': 'Kitsu', 'mal': 'Kitsu', 'anilist': 'Kitsu', 'anidb': 'Kitsu',
               'tmdb': 'TMDB'}   # fuente que resuelve la meta (lleva imdb_id) por prefijo


def _resolve_meta(stype, pref, base_id):
    """meta de la fuente que resuelve el prefijo -> (imdb_id, videos), cacheado:
    el ACIERTO sin TTL (el mapeo id->imdb es estable, años; _cset acota a 400)
    pero el FALLO se reintenta a los 5min — un upstream caído un instante no
    debe pinchar el mapeo vacío hasta el próximo reinicio/evicción."""
    key = (pref, base_id)
    ent = _idmap.get(key)
    if ent is None or (not ent[1][0] and CLOCK.time() - ent[0] > 300):
        base = next((b.base for b in SOURCES if b.name == _PREFIX_SRC[pref]), None)
        d = fetch(f'{base}/meta/{stype}/{pref}:{base_id}.json', 4) if base else None
        m = as_dict(d).get('meta') or {}
        val = (m.get('imdb_id') or '', m.get('videos') or [])
        _cset(_idmap, key, val)
        return val
    return ent[1]                              # entrada (ts, valor): sin TTL (estable)


def _video_se(v):
    """vídeo del meta -> ':S:E' por campos o por su propio id."""
    s, e = str(v.get('season') or ''), str(v.get('episode') or '')
    if s.isdigit() and e.isdigit():
        return f':{int(s)}:{int(e)}'
    vsid = str(v.get('id') or '').split(':')
    return ':' + ':'.join(vsid[-2:]) if len(vsid) >= 3 else None


def _abs_ep(ep, vs):
    """'kitsu:49847:2' -> ':S:E' vía videos del meta (autoridad upstream)."""
    segs = ep.strip(':').split(':') if ep else []
    if len(segs) != 1 or not segs[0].isdigit() or not vs:
        return ep
    n = int(segs[0])
    if not 0 < n <= len(vs):
        return ep
    return _video_se(vs[n - 1]) or ep


def _resolve_sid(stype, sid):
    """kitsu:7442:1:1 -> tt2560140:1:1 — las fuentes entienden imdb, no kitsu/mal.
    Formato episodio-absoluto (kitsu:49847:2) -> mapeado a :S:E vía videos del meta."""
    sid = _id_alias(stype, sid)               # id fantasma -> canónico (cfg)
    pref = sid.split(':', 1)[0]
    if pref not in _PREFIX_SRC or ':' not in sid:
        return sid                                    # bare 'kitsu': sin base_id
    rest = sid.split(':', 1)[1]
    base_id = rest.split(':', 1)[0]
    ep = rest[len(base_id):]
    imdb, vs = _resolve_meta(stype, pref, base_id)
    if not imdb:
        return sid
    return imdb + _abs_ep(ep, vs)


def _id_alias(stype, sid):
    """id conocido-malo -> canónico (cfg 'id_alias'). Un catálogo externo puede
    emitir un imdb duplicado/fantasma (p.ej. el de un episodio de otra serie):
    remapearlo en la entrada arregla meta+stream sin tocar el upstream.
    Claves: '<sid>' exacto, '<base>' (se conserva el sufijo :S:E / :ep), y con
    prefijo '<stype>:' delante en ambas formas (p.ej. 'series:tt1' solo aplica
    a series). La base de un id prefijado es 'pref:id' ('kitsu:48649:1' ->
    'kitsu:48649'); la de un tt es el propio tt ('tt1:2:1' -> 'tt1')."""
    amap = _cfgget('id_alias') or {}
    if not amap:
        return sid
    tgt = amap.get(f'{stype}:{sid}') or amap.get(sid)
    if tgt:
        return tgt
    pref, _, rest = sid.partition(':')
    if pref in _PREFIX_SRC and rest:
        bid, _, ep = rest.partition(':')
        base = f'{pref}:{bid}'
    else:
        base, ep = pref, rest
    tgt = amap.get(f'{stype}:{base}') or amap.get(base)
    if not tgt:
        return sid
    return f'{tgt}:{ep}' if ep else tgt

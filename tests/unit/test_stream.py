# pylint: disable=missing-docstring,protected-access,import-outside-toplevel,multiple-statements,unused-argument,invalid-name,redefined-outer-name,expression-not-assigned,too-many-public-methods,duplicate-code,non-ascii-name,wrong-import-position
"""Unit tests conflux.app.stream — /stream + collect."""
import collections
import threading
import time
import unittest
from unittest import mock

import conflux.app.stream as S
import conflux.core.state as st
from conflux.domain.text import RANK


class TestDedupYSort(unittest.TestCase):
    def test_dedup_case_insensitive(self):
        seen = set()
        h = 'ABCD' * 10
        for s in [{'infoHash': h}, {'infoHash': h.lower()}]:
            k = str(s['infoHash']).lower()
            seen.add(k)
        self.assertEqual(len(seen), 1)

    def test_cache_gana_en_sort(self):
        rows = [('a', '1080P', 50, 1.0, False), ('b', '1080P', 1, 1.0, True)]
        rows.sort(key=lambda r: (-RANK.get(r[1], 0), -r[4], -r[2], -r[3]))
        self.assertEqual(rows[0][0], 'b')


class TestMergeKey(unittest.TestCase):
    def test_infohash_lowercase(self):
        self.assertEqual(S._merge_key({'infoHash': 'ABCD'}), 'abcd')

    def test_url_fallback(self):
        self.assertEqual(S._merge_key({'url': 'HTTP://X/Y'}), 'http://x/y')

    def test_sin_clave_none(self):
        self.assertIsNone(S._merge_key({'title': 'x'}))


class TestCollectMerge(unittest.TestCase):
    def _state(self):
        return {'rows': [], 'seen': set(), 'contrib': {},
                'done': threading.Event(), 'lock': threading.Lock()}

    def test_merge_dedup_infohash(self):
        stt = self._state()
        h = 'a' * 40
        S._collect_merge(stt, 'Src', [{'infoHash': h, 'title': 'x 1080p'},
                                   {'infoHash': h, 'title': 'x 1080p'}])
        self.assertEqual(len(stt['rows']), 1)

    def test_spam_no_entra(self):
        stt = self._state()
        S._collect_merge(stt, 'Src', [{'title': 'upgrade your account to premium'}])
        self.assertEqual(len(stt['rows']), 0)


class TestHandleStream(unittest.TestCase):
    def test_cache_hit(self):
        key = ('movie', 'tt1', tuple(sorted(S._eff_disabled_for('movie'))))
        st._cset(S._cache, key, [{'name': 'x'}])
        self.assertEqual(S.handle_stream('movie', 'tt1'), {'streams': [{'name': 'x'}]})
        S._cache.clear()

    def test_id_alias_reescribe_sid_antes_de_cache(self):
        """id_alias: el sid fantasma se reescribe al canónico ANTES de la clave
        de caché — un hit del id real se sirve aunque el cliente pida el malo."""
        from tests import cfg_swap
        _, undo = cfg_swap(id_alias={'movie:ttMALO': 'ttBUENO'})
        key = ('movie', 'ttBUENO', tuple(sorted(S._eff_disabled_for('movie'))))
        st._cset(S._cache, key, [{'name': 'x'}])
        try:
            self.assertEqual(S.handle_stream('movie', 'ttMALO'),
                             {'streams': [{'name': 'x'}]})
        finally:
            undo()
            S._cache.clear()

    def test_cache_hit_filtra_urls_muertas(self):
        """El path cacheado también pasa _url_health: una url confirmada muerta
        no se sirve aunque la fila siga en _cache (antes solo filtraba el
        collect fresco — el veredicto se ignoraba hasta expirar el TTL)."""
        key = ('movie', 'tt1', tuple(sorted(S._eff_disabled_for('movie'))))
        st._cset(S._cache, key, [{'name': 'x', 'url': 'http://dead.cdn/f.mkv'},
                                {'name': 'y', 'url': 'http://ok.cdn/g.mkv'}])
        S._URL_BAD['http://dead.cdn/f.mkv'] = (2, time.time())
        try:
            d = S.handle_stream('movie', 'tt1')
        finally:
            S._cache.clear()
            S._URL_BAD.pop('http://dead.cdn/f.mkv', None)
        self.assertEqual([s['name'] for s in d['streams']], ['y'])

    def test_stale_sirve_y_revalida_bg(self):
        """SWR: fila expirada (<STREAM_STALE) se sirve al instante — sin pagar
        el budget del collect — y a la vez dispara _ensure_collect para
        revalidar en background. Pasada la ventana: cae al path normal."""
        key = ('movie', 'tt1', tuple(sorted(S._eff_disabled_for('movie'))))
        S._cache[key] = (time.time() - st.CACHE_TTL - 60, [{'name': 'v'}])
        try:
            with mock.patch.object(S, '_ensure_collect') as ec:
                d = S.handle_stream('movie', 'tt1')
                ec.assert_called_once_with(key)          # revalidación lanzada
            self.assertEqual(d, {'streams': [{'name': 'v'}]})
        finally:
            S._cache.clear()
        S._cache[key] = (time.time() - st.STREAM_STALE - 60, [{'name': 'v'}])
        try:
            with mock.patch.object(S, '_ensure_collect') as ec:
                ec.return_value = {'done': threading.Event(), 'rows': [],
                                   'seen': set(), 'contrib': {},
                                   'lock': threading.Lock(), 'prof': None}
                ec.return_value['done'].set()
                d = S.handle_stream('movie', 'tt1')      # fuera de ventana: path normal
                ec.assert_called_once_with(key)
            self.assertEqual(d, {'streams': []})
        finally:
            S._cache.clear()

    def test_cache_clave_discrimina_fuentes_desactivadas(self):
        """Un perfil con sources_disabled no puede servir el caché del base
        (ni envenenarlo): las claves difieren por el set efectivo."""
        from conflux.core.cfg import _PROF
        st._cset(S._cache, ('movie', 'tt1', ()), [{'name': 'base'}])
        _PROF.cfg = {'sources_disabled': ['Torrentio']}
        try:
            key_prof = ('movie', 'tt1', tuple(sorted(S._eff_disabled_for('movie'))))
        finally:
            _PROF.cfg = None
        self.assertNotEqual(('movie', 'tt1', ()), key_prof)
        self.assertNotIn('Torrentio', ())
        S._cache.clear()

    def test_m3u_channel(self):
        from conflux.domain.lists import _M3U
        _M3U['m3u:1'] = 'http://iptv/ch1'
        d = S.handle_stream('tv', 'm3u:1')
        self.assertEqual(d['streams'][0]['url'], 'http://iptv/ch1')
        _M3U.clear()

    def test_m3u_desconocido_vacio(self):
        self.assertEqual(S.handle_stream('tv', 'm3u:noexiste'), {'streams': []})


class TestQScore(unittest.TestCase):
    """Ranking consciente de calidad: remux/hdr/codec/audio puntúan entre
    cached y seeds — antes solo decoraban el display."""

    @staticmethod
    def _row(title):
        return S.norm_stream({'name': 'x', 'title': title}, 't')

    def test_remux_gana_a_webrip_misma_res(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_sort=[])          # orden por defecto: la config viva usa seeds primero
        try:
            rr = S._rows_out([self._row('F.2024.1080p.WEBRip.x264 200seeds'),
                              self._row('F.2024.1080p.REMUX.AV1 5seeds')])
            self.assertIn('REMUX', rr[0]['title'])
        finally:
            undo()

    def test_hdr_codec_audio_puntuan(self):
        rr = S._rows_out([self._row('F.2024.1080p.WEB-DL.x264.AAC 50seeds'),
                          self._row('F.2024.1080p.WEB-DL.H265.DV.AAC 50seeds')])
        self.assertIn('DV', rr[0]['name'])           # hdr va en la línea de nombre

    def test_cached_sigue_ganando(self):
        """qscore no tumba a cached: instant playback antes que remux uncached."""
        from tests import cfg_swap
        _, undo = cfg_swap(stream_sort=[])          # orden por defecto
        try:
            cached = S.norm_stream({'title': 'F.2024.1080p.WEBRip.x264 5seeds',
                                    'behaviorHints': {'cached': True}}, 't')
            rr = S._rows_out([self._row('F.2024.1080p.REMUX.AV1 5seeds'), cached])
            self.assertIn('⚡', rr[0]['title'])
        finally:
            undo()

    def test_res_sigue_mandando(self):
        """4K WEBRip sigue delante de 1080p REMUX — resolución primero."""
        rr = S._rows_out([self._row('F.2024.1080p.REMUX 50seeds'),
                          self._row('F.2024.2160p.WEBRip 50seeds')])
        self.assertIn('2160', rr[0]['name'])

    def test_qscore_campos(self):
        from conflux.domain.text import _qscore, extract_fields
        f = extract_fields({'title': 'F.2024.2160p.BluRay.REMUX.DV.Atmos.H265 10GB'})
        self.assertGreater(_qscore(f), 100)        # remux+dv+hevc+atmos
        f2 = extract_fields({'title': 'F.2024.720p.HDTV.x264'})
        self.assertLess(_qscore(f2), 40)


class TestSortStack(unittest.TestCase):
    """stream_sort: orden configurable (AIOStreams sort-stacks) — los criterios
    no mencionados van detrás en orden por defecto."""

    @staticmethod
    def _row(title, cached=False):
        s = {'name': 'x', 'title': title}
        if cached:
            s['behaviorHints'] = {'cached': True}
        return S.norm_stream(s, 't')

    def test_seeds_primero(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_sort=['seeds'])
        try:
            rr = S._rows_out([self._row('F.2024.1080p.WEBRip.x264 200seeds'),
                              self._row('F.2024.1080p.REMUX.AV1 5seeds')])
            self.assertIn('WEBRIP', rr[0]['title'])   # seeds>quality cuando manda seeds
        finally:
            undo()

    def test_default_res_cached_quality(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_sort=[])
        try:
            rr = S._rows_out([self._row('F.2024.1080p.WEBRip.x264 200seeds'),
                              self._row('F.2024.1080p.REMUX.AV1 5seeds')])
            self.assertIn('REMUX', rr[0]['title'])
        finally:
            undo()

    def test_perfil_override(self):
        from conflux.core.cfg import _PROF
        from tests import cfg_swap
        _, undo = cfg_swap(stream_sort=[])
        try:
            _PROF.cfg = {'stream_sort': ['quality']}
            self.assertEqual(S._sort_order()[0], 'quality')
            _PROF.cfg = None
        finally:
            undo()

    def test_basura_desconocida_ignorada(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_sort=['nonsense', 'seeds'])
        try:
            self.assertEqual(S._sort_order()[0], 'seeds')   # whitelist: solo keys válidas
        finally:
            undo()


class TestStreamRequired(unittest.TestCase):
    """stream_required: solo pasa lo que contiene algún término (required AIOStreams)."""

    def test_filtra_no_match(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_required=['es', 'latino'])
        try:
            out = S._req_out([{'name': 'a', 'title': 'movie spanish es'},
                              {'name': 'b', 'title': 'movie english'}])
            self.assertEqual([s['name'] for s in out], ['a'])
        finally:
            undo()

    def test_vacio_pasa_todo(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_required=[])
        try:
            self.assertEqual(len(S._req_out([{'name': 'a'}, {'name': 'b'}])), 2)
        finally:
            undo()


class TestZilean(unittest.TestCase):
    """infra.zilean — hashlists DMM -> streams cached; shape tolerante."""

    def _fake_get(self, payload):
        class R:
            def json(self_):
                return payload
        class S_:
            def get(self_, url, **kw):
                self.assertIn('/dmm/filtered', url)
                return R()
        return S_()

    def test_parseo(self):
        from unittest import mock
        from conflux.infra import zilean
        from tests import cfg_swap
        payload = [{'filename': 'F.2024.1080p', 'infoHash': 'A' * 40, 'filesize': '100'},
                   {'raw_title': 'x', 'info_hash': 'b' * 40, 'size': 200}]
        _, undo = cfg_swap(zilean_url='http://z:8181')
        try:
            with mock.patch.object(zilean, '_session', return_value=self._fake_get(payload)):
                ss = zilean._zilean('movie', 'tt0137523')
        finally:
            undo()
        self.assertEqual(len(ss), 2)
        self.assertEqual(ss[0]['infoHash'], 'a' * 40)
        self.assertTrue(ss[0]['behaviorHints']['cached'])       # DMM = ya en caché
        self.assertEqual(ss[0]['behaviorHints']['videoSize'], 100)

    def test_sin_url_vacio(self):
        from tests import cfg_swap
        from conflux.infra.zilean import _zilean
        _, undo = cfg_swap(zilean_url='')
        try:
            self.assertEqual(_zilean('movie', 'tt0137523'), [])
        finally:
            undo()

    def test_episode_params(self):
        from unittest import mock
        from conflux.infra import zilean
        from tests import cfg_swap
        seen = {}

        class S_:
            def get(self_, url, params=None, **kw):
                seen.update(params or {})
                class R:
                    def json(self_):
                        return []
                return R()
        _, undo = cfg_swap(zilean_url='http://z:8181')
        try:
            with mock.patch.object(zilean, '_session', return_value=S_()):
                zilean._zilean('series', 'tt0944947:2:5')
        finally:
            undo()
        self.assertEqual(seen['Season'], '2')
        self.assertEqual(seen['Episode'], '5')


class TestDebridProxy(unittest.TestCase):
    """debrid_proxy: /dp/ en vez de /r/ — la IP del cliente no toca el debrid."""

    def test_mark_emite_dp(self):
        from tests import cfg_swap
        from conflux.infra.debrid import _db_mark_one
        s = {'infoHash': 'a' * 40, 'name': 'x', 'fileIdx': 2}
        _, undo = cfg_swap(debrid_proxy=True)
        try:
            _db_mark_one('real-debrid', s)
            self.assertIn('/dp/', s['url'])
        finally:
            undo()

    def test_mark_emite_r_por_defecto(self):
        from tests import cfg_swap
        from conflux.infra.debrid import _db_mark_one
        s = {'infoHash': 'a' * 40, 'name': 'x'}
        _, undo = cfg_swap(debrid_proxy=False)
        try:
            _db_mark_one('real-debrid', s)
            self.assertIn('/r/', s['url'])
        finally:
            undo()


class TestStreamFormat(unittest.TestCase):
    """stream_format: template configurable del nombre (formatter AIOStreams)."""

    def test_template_render(self):
        from tests import cfg_swap
        from conflux.domain.text import _display_name, extract_fields
        f = extract_fields({'title': 'F.2024.1080p.BluRay.x265.DV.Atmos'})
        _, undo = cfg_swap(stream_format='{res} · {codec} · {hdr}')
        try:
            self.assertEqual(_display_name(f), '1080p · X265 · DV')
        finally:
            undo()

    def test_token_vacio_sin_separadores(self):
        from tests import cfg_swap
        from conflux.domain.text import _display_name, extract_fields
        f = extract_fields({'title': 'F.2024.1080p.WEB-DL'})
        _, undo = cfg_swap(stream_format='{res} · {hdr} · {audio}')
        try:
            self.assertEqual(_display_name(f), '1080p')
        finally:
            undo()

    def test_template_roto_cae_default(self):
        from tests import cfg_swap
        from conflux.domain.text import _display_name, extract_fields
        f = extract_fields({'title': 'F.2024.1080p'})
        _, undo = cfg_swap(stream_format='{{{')
        try:
            self.assertIn('1080p', _display_name(f))
        finally:
            undo()


class TestUxSepBudget(unittest.TestCase):
    """UX-001: separadores huérfanos · UX-006: stream_max_chars por línea."""

    def test_sep_orfano_borde_linea(self):
        """Token vacío junto a \\n o borde: el ' · ' NO queda colgado."""
        from conflux.domain.text import _strip_seps
        self.assertEqual(_strip_seps('A · \nB'), 'A\nB')
        self.assertEqual(_strip_seps(' · A'), 'A')
        self.assertEqual(_strip_seps('A · '), 'A')
        self.assertEqual(_strip_seps('A ·  · B'), 'A · B')
        self.assertEqual(_strip_seps('A\n\n\nB'), 'A\nB')
        self.assertEqual(_strip_seps(' · \n · '), '')

    def test_template_sep_orfano_medio(self):
        """'{res}\\n · {hdr} \\n· {audio}' con campos vacíos -> sin '· ' al
        inicio de línea ni líneas vacías de relleno."""
        from tests import cfg_swap
        from conflux.domain.text import _display_name, extract_fields
        f = extract_fields({'title': 'F.2024.1080p.WEB-DL'})
        _, undo = cfg_swap(stream_format='{res}\n · {hdr} \n· {audio}')
        try:
            self.assertEqual(_display_name(f), '1080p')
        finally:
            undo()

    def test_char_budget_corta_en_sep(self):
        """Línea > stream_max_chars corta en el último ' · ' (UX-006)."""
        from tests import cfg_swap
        from conflux.domain.text import _clip_lines
        ln = 'uno · dos · tres · cuatro · cinco · seis · siete · ocho · nueve'
        _, undo = cfg_swap(stream_max_chars=40)
        try:
            out = _clip_lines(ln, 40)
        finally:
            undo()
        self.assertLessEqual(len(out), 40)
        self.assertFalse(out.endswith('·'))
        self.assertEqual(_clip_lines(ln, 0), ln)          # 0 = sin presupuesto
        hard = 'x' * 300
        self.assertEqual(_clip_lines(hard, 60), 'x' * 59 + '…')

    def test_build_display_budget(self):
        """build_display aplica el presupuesto a name Y title."""
        from tests import cfg_swap
        from conflux.domain.text import build_display, extract_fields
        f = extract_fields({'title': 'x' * 250})
        _, undo = cfg_swap(stream_max_chars=60)
        try:
            _n, t = build_display(f, 'Src')
        finally:
            undo()
        for ln in t.split('\n'):
            self.assertLessEqual(len(ln), 61)            # +1 por '…' en corte duro


class TestNewznab(unittest.TestCase):
    """infra.newznab — items NZB -> streams /nzb/<b64>; gate torbox."""

    _XML = ('<rss><channel>'
            '<item><title>F.2024.1080p</title><link>https://idx/page/1</link>'
            '<enclosure url="https://idx/getnzb/1?apikey=k" length="1500"/>'
            '</item>'
            '<item><title>sin-enclosure</title><link>https://idx/page/2</link></item>'
            '</channel></rss>')

    def _sess(self, xml):
        class R:
            content = xml.encode()
        class S_:
            def get(self_, url, **kw):
                return R()
        return S_()

    def test_parseo_enclosure(self):
        import base64
        from unittest import mock
        from conflux.infra import newznab
        from tests import cfg_swap
        _, undo = cfg_swap(newznab_url='http://nz/api', newznab_key='k',
                           debrid_provider='torbox', debrid_key='tk')
        try:
            with mock.patch.object(newznab, '_session', return_value=self._sess(self._XML)):
                ss = newznab._newznab('movie', 'tt0137523')
        finally:
            undo()
        self.assertEqual(len(ss), 1)                       # item sin enclosure/link-http: fuera
        u = ss[0]['url']
        self.assertIn('/nzb/', u)
        b = u.rsplit('/nzb/', 1)[-1]
        self.assertEqual(base64.urlsafe_b64decode(b + '=' * (-len(b) % 4)).decode(),
                         'https://idx/getnzb/1?apikey=k')
        self.assertEqual(ss[0]['behaviorHints']['videoSize'], 1500)

    def test_gate_no_torbox(self):
        from unittest import mock
        from conflux.infra import newznab
        from tests import cfg_swap
        _, undo = cfg_swap(newznab_url='http://nz/api', newznab_key='k',
                           debrid_provider='real-debrid', debrid_key='tk')
        try:
            with mock.patch.object(newznab, '_session', return_value=self._sess(self._XML)):
                self.assertEqual(newznab._newznab('movie', 'tt0137523'), [])
        finally:
            undo()

    def test_episode_params(self):
        from unittest import mock
        from conflux.infra import newznab
        from tests import cfg_swap
        seen = {}

        class R:
            content = b'<rss><channel></channel></rss>'

        class S_:
            def get(self_, url, params=None, **kw):
                seen.update(params or {})
                return R()
        _, undo = cfg_swap(newznab_url='http://nz/api', newznab_key='k',
                           debrid_provider='torbox', debrid_key='tk')
        try:
            with mock.patch.object(newznab, '_session', return_value=S_()):
                newznab._newznab('series', 'tt0944947:2:5')
        finally:
            undo()
        self.assertEqual(seen['season'], '2')
        self.assertEqual(seen['ep'], '5')


class _UsenetS:
    """Sesión mínima del flujo TorBox usenet (reutilizable)."""
    def post(self_, url, data=None, **kw):
        class R:
            def json(self_):
                return {'data': {'usenetdownload_id': 7}}
        return R()

    def get(self_, url, params=None, **kw):
        class R:
            def json(self_):
                if 'mylist' in url:
                    return {'data': [{'usenetdownload_id': 7, 'files': [
                        {'id': 3, 'name': 'f.mkv', 'size': 9},
                        {'id': 4, 'name': 'nfo.txt', 'size': 1}]}]}
                return {'data': 'https://cdn.torbox/x.mkv'}
        return R()


class TestDbUsenet(unittest.TestCase):
    """_db_usenet — flujo TorBox usenet: create -> mylist -> requestdl."""

    def test_flujo(self):
        from unittest import mock
        from conflux.infra import debrid
        from tests import cfg_swap
        calls = []

        class S_:
            def post(self_, url, data=None, **kw):
                calls.append(('post', url, data))
                class R:
                    def json(self_):
                        return {'data': {'usenetdownload_id': 7}}
                return R()

            def get(self_, url, params=None, **kw):
                calls.append(('get', url, params))
                class R:
                    def json(self_):
                        if 'mylist' in url:
                            return {'data': [{'usenetdownload_id': 7, 'files': [
                                {'id': 3, 'name': 'f.mkv', 'size': 9},
                                {'id': 4, 'name': 'nfo.txt', 'size': 1}]}]}
                        return {'data': 'https://cdn.torbox/x.mkv'}
                return R()
        _, undo = cfg_swap(debrid_provider='torbox', debrid_key='tk')
        try:
            with mock.patch.object(debrid, '_session', return_value=S_()):
                out = debrid._db_usenet('https://idx/getnzb/1')
        finally:
            undo()
        self.assertEqual(out, 'https://cdn.torbox/x.mkv')
        self.assertIn('usenet/createusenetdownload', calls[0][1])
        req = calls[-1][2]
        self.assertEqual(req['file_id'], 3)            # mayor fichero de vídeo

    def test_gate_provider(self):
        from conflux.infra import debrid
        from tests import cfg_swap
        _, undo = cfg_swap(debrid_provider='real-debrid', debrid_key='k')
        try:
            self.assertIsNone(debrid._db_usenet('http://x/nzb'))
        finally:
            undo()

    def test_gate_multi_provider(self):
        """TorBox como SEGUNDO provider (debrid_providers) también sirve usenet."""
        from conflux.infra import debrid
        from tests import cfg_swap
        _, undo = cfg_swap(debrid_provider='real-debrid', debrid_key='k',
                           debrid_providers={'torbox': 'tk2'})
        try:
            with mock.patch.object(debrid, '_session', return_value=_UsenetS()) as ps:
                out = debrid._db_usenet('http://x/nzb')
        finally:
            undo()
        self.assertEqual(out, 'https://cdn.torbox/x.mkv')
        ps.assert_called()


class TestEasynews(unittest.TestCase):
    """infra.easynews — solr-search por título del meta cacheado -> /en/ b64."""

    def test_gate_sin_credenciales(self):
        from tests import cfg_swap
        from conflux.infra.easynews import _easynews
        _, undo = cfg_swap(easynews_user='', easynews_pass='')
        try:
            self.assertEqual(_easynews('movie', 'tt0137523'), [])
        finally:
            undo()

    def test_parseo(self):
        import base64
        from unittest import mock
        from conflux.infra import easynews
        from tests import cfg_swap
        st._cset(st._meta_c, ('movie', 'tt0137523'),
                 {'meta': {'name': 'Fight Club'}})
        payload = {'downURL': 'https://cdn.en.com', 'dlFarm': 'f1', 'dlPort': '443',
                   'data': [{'0': 'h1', '10': 'Fight.Club.1999.1080p', '11': '.mkv',
                             '4': '1000', 'type': 'VIDEO'},
                            {'0': 'h2', '10': 'clip', '11': '.mkv', 'type': 'VIDEO',
                             '14': '30s'}]}
        class R:
            def json(self_):
                return payload
        class S_:
            def get(self_, url, **kw):
                self.assertEqual(kw['params']['gps'], 'Fight Club')
                return R()
        _, undo = cfg_swap(easynews_user='u', easynews_pass='p')
        try:
            with mock.patch.object(easynews, '_session', return_value=S_()):
                ss = easynews._easynews('movie', 'tt0137523')
        finally:
            undo()
            st._meta_c.clear()
        self.assertEqual(len(ss), 1)                    # clip <5min fuera
        self.assertIn('/en/', ss[0]['url'])
        b = ss[0]['url'].rsplit('/en/', 1)[-1]
        link = base64.urlsafe_b64decode(b + '=' * (-len(b) % 4)).decode()
        self.assertEqual(link, 'https://cdn.en.com/f1/443/h1.mkv/Fight.Club.1999.1080p.mkv')  # noqa: E501

    def test_serie_query_s00e00(self):
        from unittest import mock
        from conflux.infra import easynews
        from tests import cfg_swap
        seen = {}
        st._cset(st._meta_c, ('series', 'tt0944947'), {'meta': {'name': 'Show'}})

        class R:
            def json(self_):
                return {'data': []}

        class S_:
            def get(self_, url, params=None, **kw):
                seen.update(params or {})
                return R()
        _, undo = cfg_swap(easynews_user='u', easynews_pass='p')
        try:
            with mock.patch.object(easynews, '_session', return_value=S_()):
                easynews._easynews('series', 'tt0944947:2:5')
        finally:
            undo()
            st._meta_c.clear()
        self.assertEqual(seen['gps'], 'Show s02e05')


class TestParental(unittest.TestCase):
    """parental: fuera streams/canales con etiquetas adultas inequívocas."""

    def test_streams_adultos_fuera(self):
        from tests import cfg_swap
        _, undo = cfg_swap(parental=True)
        try:
            out = S._adult_out([{'name': 'x', 'title': 'Movie XXX 1080p'},
                                {'name': 'y', 'title': 'Movie normal'},
                                {'name': 'z', 'title': 'Sex Education S01'}])
            self.assertEqual([s['name'] for s in out], ['y', 'z'])
        finally:
            undo()

    def test_off_pasa_todo(self):
        from tests import cfg_swap
        _, undo = cfg_swap(parental=False)
        try:
            self.assertEqual(len(S._adult_out([{'title': 'xxx'}])), 1)
        finally:
            undo()

    def test_m3u_canales_adultos_fuera(self):
        from tests import cfg_swap
        from conflux.domain import lists
        metas = [{'id': 'm3u:1', 'name': 'Canal X', 'description': 'Adult'},
                 {'id': 'm3u:2', 'name': 'BBC', 'description': 'News'}]
        _, undo = cfg_swap(parental=True)
        try:
            out = lists._m3u_out(metas)
            self.assertEqual([m['id'] for m in out], ['m3u:2'])
        finally:
            undo()


class TestExtraSources(unittest.TestCase):
    """extra_sources: addons arbitrarios por URL -> SOURCES (marketplace-lite)."""

    def test_aplica_y_limpia(self):
        from tests import cfg_swap
        from conflux.core.state import SOURCES, _SOURCES_BASE
        _, undo = cfg_swap(extra_sources=['https://addon.x.com/manifest.json',
                                          'notaurl',
                                          SOURCES[0].base])   # dupe ignorado
        try:
            from conflux.core.cfg import _apply_extra_sources
            _apply_extra_sources()
            # SOURCES = _SOURCES_BASE + extras: el config real puede traer
            # extras previos — nunca comparar contra len(SOURCES) de entrada
            self.assertEqual(len(SOURCES), len(_SOURCES_BASE) + 1)
            self.assertEqual(SOURCES[-1].base, 'https://addon.x.com')
            self.assertEqual(SOURCES[-1].name, 'addon.x.com')
        finally:
            undo()
            SOURCES[:] = _SOURCES_BASE

    def test_quitar_las_elimina(self):
        from tests import cfg_swap
        from conflux.core.cfg import _apply_extra_sources
        from conflux.core.state import SOURCES, _SOURCES_BASE
        _, undo = cfg_swap(extra_sources=['https://a.com'])
        try:
            _apply_extra_sources()
            self.assertTrue(any(s.base == 'https://a.com' for s in SOURCES))
            import conflux.core.state as st
            st.CFG['extra_sources'] = []
            _apply_extra_sources()
            self.assertFalse(any(s.base == 'https://a.com' for s in SOURCES))
        finally:
            undo()
            SOURCES[:] = _SOURCES_BASE


class TestStreamPreferred(unittest.TestCase):
    """stream_preferred: boost, no filtro — sube sin matar el resto."""

    def test_boost_mantiene_otros(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_preferred=['remux'])
        try:
            out = S._adult_out([{'title': 'x 1080p WEBRip'},
                                {'title': 'y 1080p REMUX'}])
            self.assertEqual(len(out), 2)                     # filtro nunca
            self.assertEqual(S._pref_boost({'title': 'x REMUX'}), 300)
            self.assertEqual(S._pref_boost({'title': 'x webrip'}), 0)
        finally:
            undo()

    def test_boost_ordena(self):
        from tests import cfg_swap
        rows = [S.norm_stream({'name': 'a', 'title': 'F.2024.1080p.WEBRip',
                               'url': 'http://x/low'}, 't'),        # 10 seeds implícitos
                S.norm_stream({'name': 'b', 'title': 'G.2024.1080p.WEBRip',
                               'url': 'http://x/high'}, 't')]
        _, undo = cfg_swap(stream_sort=['seeds'], stream_preferred=['F.2024'])
        try:
            rr = S._rows_out(rows)
            self.assertEqual(rr[0]['url'], 'http://x/low')         # preferred sube pese a seeds
        finally:
            undo()


class TestStreamMaxGb(unittest.TestCase):
    """stream_max_gb: policy mínima de ranking — un 4K de 80GB no siempre gana."""

    @staticmethod
    def _row(size):
        return ({'name': 'n', 'title': 't'}, '4K', 10, size, 0,
                {'es': False}, 's')                        # (out,res,seeds,gb,cached,f,short)

    def test_max_gb_filtra(self):
        from tests import cfg_swap
        rows = [self._row(85.0), self._row(8.0), self._row(0)]
        _, undo = cfg_swap(stream_max_gb=40)
        try:
            out = S._rows_out(rows)
            self.assertEqual(len(out), 2)              # 85GB fuera; size 0 = desconocido, pasa
        finally:
            undo()

    def test_cero_sin_limite(self):
        from tests import cfg_swap
        rows = [self._row(85.0), self._row(8.0)]
        _, undo = cfg_swap(stream_max_gb=0)
        try:
            self.assertEqual(len(S._rows_out(rows)), 2)
        finally:
            undo()


class TestLightPass(unittest.TestCase):
    """STR-001/002/003: bandas de tamaño + pase ligero <15GB en producto."""

    @staticmethod
    def _row(size, name='n', res='2160P', seeds=10):
        return ({'name': name, 'title': 't'}, res, seeds, size, 0,
                {'es': False}, 's')                        # (out,res,seeds,gb,cached,f,short)

    def test_banda_pesada_castiga(self):
        """60GB pierde contra 8GB a igualdad total de calidad (STR-002)."""
        rows = [self._row(60.0, 'big'), self._row(8.0, 'light')]
        self.assertEqual(S._rows_out(rows)[0]['name'], 'light')

    def test_dentro_de_banda_gana_mayor(self):
        """14GB vs 8GB (misma banda ≤15): gana el mayor (proxy de bitrate)."""
        rows = [self._row(8.0, 's8'), self._row(14.0, 's14')]
        self.assertEqual(S._rows_out(rows)[0]['name'], 's14')

    def test_size_desconocido_neutro(self):
        """Size 0/ausente no castiga: banda 0 por encima de >40GB."""
        rows = [self._row(0, 'unk'), self._row(60.0, 'big')]
        self.assertEqual(S._rows_out(rows)[0]['name'], 'unk')

    def test_banda_media_leve(self):
        """30GB (-1) gana a 60GB (-3) pero pierde contra 8GB (0)."""
        rows = [self._row(60.0, 'b60'), self._row(30.0, 'b30'),
                self._row(8.0, 'b8')]
        out = S._rows_out(rows)
        self.assertEqual([r['name'] for r in out], ['b8', 'b30', 'b60'])

    def test_light_pass_promociona_ligero(self):
        """Top-3 todo >15GB (porque ganan por res) -> mejor ≤15GB al puesto 2."""
        rows = [self._row(80.0, 'a'), self._row(70.0, 'b'),
                self._row(50.0, 'c'),
                self._row(10.0, 'light', res='1080P')]
        out = S._rows_out(rows)
        names = [r['name'] for r in out]
        self.assertEqual(names[0], 'a')        # el mejor pesado conserva el #1
        self.assertEqual(names[1], 'light')    # ligero promocionado
        self.assertEqual(names[2:], ['b', 'c'])

    def test_light_pass_noop_ligero_ya_visible(self):
        """Un ligero en top-3 por sort normal -> no se reordena nada."""
        rows = [self._row(80.0, 'a'), self._row(10.0, 'light'),
                self._row(70.0, 'b')]
        out = S._rows_out(rows)
        self.assertEqual([r['name'] for r in out], ['light', 'a', 'b'])

    def test_light_pass_noop_sin_ligeros(self):
        """Ningún stream ≤15GB conocido -> orden intacto."""
        rows = [self._row(80.0, 'a'), self._row(70.0, 'b'),
                self._row(50.0, 'c'), self._row(0, 'unk')]
        out = S._rows_out(rows)
        self.assertEqual([r['name'] for r in out[:3]], ['unk', 'a', 'b'])

    def test_light_pass_dos_filas_no_toca(self):
        rows = [self._row(80.0, 'a'), self._row(10.0, 'light')]
        out = S._rows_out(rows)
        self.assertEqual(len(out), 2)

    def test_stream_light_off_desactiva(self):
        """`stream_light: false` -> el ligero queda en su puesto por sort."""
        from tests import cfg_swap
        rows = [self._row(80.0, 'a'), self._row(70.0, 'b'),
                self._row(50.0, 'c'),
                self._row(10.0, 'light', res='1080P')]
        _, undo = cfg_swap(stream_light=False)
        try:
            out = S._rows_out(rows)
            self.assertEqual([r['name'] for r in out], ['a', 'b', 'c', 'light'])
        finally:
            undo()


_Src = collections.namedtuple('_Src', 'name base')


class TestCollectSkipGuard(unittest.TestCase):
    """_collect_skip: cada motivo de skip es un guarda distinto — los mutantes
    de comparación los funden; estos tests los separan."""

    def setUp(self):
        self._man = list(st.manifests)
        self._cd = dict(st.COOLDOWN)

    def tearDown(self):
        st.manifests[:] = self._man
        st.COOLDOWN.clear(); st.COOLDOWN.update(self._cd)

    def test_deshabilitada(self):
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_skip_manifest', return_value=None):
            r = S._collect_skip(0, 'movie', 'tt1', {'Foo'})
        self.assertEqual(r, 'deshabilitada')

    def test_manifest_mas_corto_no_indexa(self):
        """i >= len(manifests) -> m=None sin IndexError."""
        st.manifests[:] = []
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_skip_manifest', return_value=None) as sm:
            r = S._collect_skip(0, 'movie', 'tt1', set())
        sm.assert_called_once_with(None, 'movie', 'tt1')
        self.assertIsNone(r)

    def test_skip_manifest_gana(self):
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_skip_manifest', return_value='sin stream'):
            self.assertEqual(S._collect_skip(0, 'movie', 'tt1', set()), 'sin stream')

    def test_cooldown_vigente_salta(self):
        st.COOLDOWN['Foo'] = (time.time() + 60, 'cuota')
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_skip_manifest', return_value=None):
            self.assertEqual(S._collect_skip(0, 'movie', 'tt1', set()),
                             'en espera (cuota)')

    def test_cooldown_caducado_pasa(self):
        st.COOLDOWN['Foo'] = (time.time() - 1, 'cuota')   # ts pasado -> toca fetch
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_skip_manifest', return_value=None):
            self.assertIsNone(S._collect_skip(0, 'movie', 'tt1', set()))

    def test_cooldown_borde_justo_expira(self):
        """t == cd[0] -> expirado -> None (Lt@61: <= lo contaría vigente)."""
        now = time.time()
        st.COOLDOWN['Foo'] = (now, 'cuota')
        st.CLOCK.set(st.FakeClock(now))
        self.addCleanup(st.CLOCK.reset)
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_skip_manifest', return_value=None):
            self.assertIsNone(S._collect_skip(0, 'movie', 'tt1', set()))


class TestQuotaHit(unittest.TestCase):
    """_quota_hit: solo dicts con título que matchea el regex de cuota."""

    def test_titulo_cuota(self):
        self.assertTrue(S._quota_hit([{'title': 'Daily limit reached!'}]))
        self.assertTrue(S._quota_hit([{'title': 'quota'}]))

    def test_titulo_normal_no(self):
        self.assertFalse(S._quota_hit([{'title': 'F.2024.1080p.WEBRip'}]))

    def test_no_dict_y_sin_titulo(self):
        self.assertFalse(S._quota_hit(['no-dict', {'x': 1}, {'title': None}]))


class TestCollectOne(unittest.TestCase):
    """_collect_one: skip -> health solo si no es 'deshabilitada'; cuota ->
    disyuntor 12h; usable cuenta solo dicts no-spam."""

    def setUp(self):
        self._cd = dict(st.COOLDOWN)

    def tearDown(self):
        st.COOLDOWN.clear(); st.COOLDOWN.update(self._cd)

    def test_deshabilitada_sin_health(self):
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_collect_skip', return_value='deshabilitada'), \
             mock.patch.object(S, '_health') as h:
            self.assertEqual(S._collect_one(0, 'movie', 'tt1', set()), ('Foo', [], 0))
        h.assert_not_called()

    def test_skip_registra_health(self):
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_collect_skip', return_value='en espera (x)'), \
             mock.patch.object(S, '_health') as h:
            S._collect_one(0, 'movie', 'tt1', set())
        h.assert_called_once_with('Foo', True, 'en espera (x)', 0)

    def test_cuota_12h_y_cero_usable(self):
        t0 = time.time()
        ss = [{'title': 'daily limit reached'}, {'title': 'ok'}]
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_collect_skip', return_value=None), \
             mock.patch.object(S, '_collect_fetch', return_value=('Foo', {}, ss)), \
             mock.patch.object(S, '_health') as h:
            self.assertEqual(S._collect_one(0, 'movie', 'tt1', set()), ('Foo', [], 0))
        cd = st.COOLDOWN['Foo']
        self.assertEqual(cd[1], 'cuota')
        self.assertGreaterEqual(cd[0], t0 + st.COOLDOWN_T - 1)   # futuro, no pasado
        self.assertLessEqual(cd[0], time.time() + st.COOLDOWN_T + 1)
        h.assert_called_once_with('Foo', True, 'cuota agotada → espera 12h', 0)

    def test_usable_excluye_spam_y_no_dicts(self):
        ss = [{'title': 'ok 1080p', 'url': 'http://x/1'}, {'title': 'upgrade to premium'}, 'rueda', 7]
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_collect_skip', return_value=None), \
             mock.patch.object(S, '_collect_fetch', return_value=('Foo', {}, ss)), \
             mock.patch.object(S, '_health'):
            name, out, usable = S._collect_one(0, 'movie', 'tt1', set())
        self.assertEqual(usable, 1)
        self.assertEqual(out, [ss[0]])        # ya viene filtrada (checked=True al merge)


class TestCollectHealth(unittest.TestCase):
    """_collect_health: disyuntor solo si d is None Y streak >= FAIL_STREAK."""

    def setUp(self):
        self._cd, self._h = dict(st.COOLDOWN), dict(st.HEALTH)

    def tearDown(self):
        st.COOLDOWN.clear(); st.COOLDOWN.update(self._cd)
        st.HEALTH.clear(); st.HEALTH.update(self._h)

    def test_ok_reporta_y_no_cooldown(self):
        st.HEALTH['Foo'] = {'streak': 99}
        with mock.patch.object(S, '_health') as h:
            S._collect_health('Foo', {'streams': []},
                              [{'title': 'a', 'url': 'http://x/a'}, {'title': 'upgrade premium'}, 'x'])
        h.assert_called_once_with('Foo', True, '', 1)      # usable sin spam
        self.assertNotIn('Foo', st.COOLDOWN)               # d!=None: nunca cooldown

    def test_fallo_bajo_umbral_sin_cooldown(self):
        st.HEALTH['Foo'] = {'streak': 0}
        with mock.patch.object(S, '_health') as h:
            S._collect_health('Foo', None, [])
        h.assert_called_once_with('Foo', False, 'timeout/error', 0)
        self.assertNotIn('Foo', st.COOLDOWN)

    def test_fallo_en_umbral_dispara(self):
        st.HEALTH['Foo'] = {'streak': st.FAIL_STREAK}
        t0 = time.time()
        with mock.patch.object(S, '_health'):
            S._collect_health('Foo', None, [])
        cd = st.COOLDOWN['Foo']
        self.assertEqual(cd[1], 'fallos')
        self.assertGreaterEqual(cd[0], t0 + st.FAIL_CD_T - 1)


class TestCollectFetch(unittest.TestCase):
    """_collect_fetch: URL quoted con ':' safe, timeout configurable, ss robusto."""

    def test_url_y_timeout_config(self):
        from tests import cfg_swap
        _, undo = cfg_swap(source_timeout=9)
        try:
            with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
                 mock.patch.object(S, 'fetch', return_value={'streams': []}) as f:
                S._collect_fetch(0, 'movie', 'tt1:2:3')
            self.assertEqual(f.call_args[0][0],
                             'http://b/stream/movie/tt1:2:3.json')
            self.assertEqual(f.call_args[0][1], 9)
        finally:
            undo()

    def test_timeout_default(self):
        from tests import cfg_swap
        _, undo = cfg_swap(source_timeout=0)
        try:
            with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
                 mock.patch.object(S, 'fetch', return_value=None) as f:
                name, d, ss = S._collect_fetch(0, 'movie', 'tt1')
            self.assertEqual(f.call_args[0][1], S.STREAM_TIMEOUT)
            self.assertEqual(ss, [])
        finally:
            undo()

    def test_streams_no_lista_a_vacio(self):
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, 'fetch', return_value={'streams': 'str'}):
            self.assertEqual(S._collect_fetch(0, 'movie', 'tt1')[2], [])


class TestCollectMergeServed(unittest.TestCase):
    """_collect_merge: _SERVED contabiliza por resolución con fallback 'SD'."""

    def setUp(self):
        self._sv = dict(st._SERVED)
        st._SERVED.clear()

    def tearDown(self):
        st._SERVED.clear(); st._SERVED.update(self._sv)

    def _state(self):
        return {'rows': [], 'seen': set(), 'contrib': {},
                'done': threading.Event(), 'lock': threading.Lock()}

    def test_served_buckets(self):
        S._collect_merge(self._state(), 'Foo', [
            {'title': 'F 1080p x264', 'url': 'http://x/1'},
            {'title': 'F cam', 'url': 'http://x/2'}])
        sv = st._SERVED['Foo']
        self.assertEqual(sv['n'], 2)
        self.assertEqual(sv['res'].get('1080P'), 1)
        self.assertEqual(sv['res'].get('SD'), 1)       # sin res -> bucket SD, no ''

    def test_no_dict_ignorado(self):
        stt = self._state()
        S._collect_merge(stt, 'Foo', ['rueda', 7, {'title': 'ok', 'url': 'http://x'}])
        self.assertEqual(len(stt['rows']), 1)

    def test_stream_malformado_no_mata_batch(self):
        """Un stream que hace fallar norm_stream abortaba el merge ENTERO:
        los demás streams de la fuente se perdían. Ahora se salta solo ese."""
        stt = self._state()
        real = S.norm_stream
        def picky(s, name):
            if s.get('title') == 'boom':
                raise TypeError('upstream raro')
            return real(s, name)
        with mock.patch.object(S, 'norm_stream', picky):
            S._collect_merge(stt, 'Foo', [
                {'title': 'boom', 'url': 'http://x/0'},
                {'title': 'ok 1080p', 'url': 'http://x/1'},
                {'title': 'ok2 720p', 'url': 'http://x/2'}])
        self.assertEqual(len(stt['rows']), 2)
        self.assertEqual(st._SERVED['Foo']['n'], 2)

    def test_videosize_no_numerico_no_explota(self):
        """videoSize:'abc' upstream hacía 'abc'/1e9 -> TypeError en
        extract_fields (entraba al merge-killer de arriba)."""
        stt = self._state()
        S._collect_merge(stt, 'Foo', [
            {'title': 'ok', 'url': 'http://x/1',
             'behaviorHints': {'videoSize': 'abc'}}])
        self.assertEqual(len(stt['rows']), 1)
        self.assertIsNone(stt['rows'][0][5]['size'])   # f['size'] None, no crash


class TestCollectWorkers(unittest.TestCase):
    """_collect_tz/zl/nz/en: excepción -> (name, [], 0) + log truncado;
    éxito -> usable sin spam/no-dicts."""

    WORKERS = [('_collect_tz', '_torznab', 'Torznab'),
               ('_collect_zl', '_zilean', 'Zilean'),
               ('_collect_nz', '_newznab', 'Newznab'),
               ('_collect_en', '_easynews', 'Easynews')]

    def test_excepcion_aislada_y_log_truncado(self):
        for worker, dep, name in self.WORKERS:
            with self.subTest(worker=worker), \
                 mock.patch.object(S, dep, side_effect=RuntimeError('x' * 500)), \
                 mock.patch.object(S, 'log_ev') as lg:
                out = getattr(S, worker)('movie', 'tt1')
            self.assertEqual(out, (name, [], 0))
            self.assertEqual(len(lg.call_args[1]['err']), 100)   # repr[:100]

    def test_usable_sin_spam(self):
        ss = [{'title': 'ok', 'url': 'http://x/ok'}, {'title': 'free trial premium'}, 'x']
        for worker, dep, name in self.WORKERS:
            with self.subTest(worker=worker), \
                 mock.patch.object(S, dep, return_value=ss):
                self.assertEqual(getattr(S, worker)('m', 'i'), (name, ss[:1], 1))


class _Fut:
    def __init__(self, val=None, err=None):
        self._v, self._e = val, err

    def result(self):
        if self._e:
            raise self._e
        return self._v


class _SeqPool:
    """_POOL falso: futures pre-cocinados en orden de submit."""

    def __init__(self, results):
        self._r = list(results)

    def submit(self, fn, *a):
        return _Fut(self._r.pop(0))


class TestCollectInternals(unittest.TestCase):
    """_collect: timer casi-done, errores de worker tolerados, estado final."""

    def setUp(self):
        self._inf = dict(S._inflight)
        self._cc = dict(S._cache)

    def tearDown(self):
        S._inflight.clear(); S._inflight.update(self._inf)
        S._cache.clear(); S._cache.update(self._cc)

    def _state(self):
        return {'rows': [], 'seen': set(), 'contrib': {},
                'done': threading.Event(), 'lock': threading.Lock()}

    def test_worker_roto_log_y_continua(self):
        # 1 fuente + 4 workers = 5 submits; el 2º (tz) lanza -> log + continue
        futs = [_Fut(('Src0', [{'title': 'x', 'url': 'http://x'}], 1)),
                _Fut(err=RuntimeError('y' * 300)),
                _Fut(('Z', [], 0)), _Fut(('N', [], 0)), _Fut(('E', [], 0))]
        state = self._state()
        with mock.patch.object(S, 'SOURCES', [_Src('S0', 'http://b')]), \
             mock.patch.object(S, '_POOL'), \
             mock.patch.object(S, '_scraper_names', return_value=[]), \
             mock.patch.object(S, '_resolve_sid', side_effect=lambda t, i: i), \
             mock.patch.object(S._POOL, 'submit', side_effect=lambda *a: futs.pop(0)), \
             mock.patch.object(S, 'as_completed', side_effect=lambda fs, **k: list(fs)), \
             mock.patch.object(S, 'log_ev') as lg:
            S._collect(('movie', 'tt1', ()), state)
        self.assertTrue(state['done'].is_set())
        self.assertIn('Src0', state['contrib'])
        err = next(c[1]['err'] for c in lg.call_args_list
                   if c[0][0] == 'src_worker')
        self.assertEqual(len(err), 100)
        self.assertNotIn(('movie', 'tt1', ()), S._inflight)

    def test_early_done_solo_si_pendientes_no_aportan(self):
        """El timer suelta solo cuando ningún pendiente aporta (ewma baja en
        _SERVED): con una fuente valiosa aún colgando espera; sin ella, suelta
        aunque queden stragglers."""
        timers = []

        class FT:
            def __init__(self, d, fn):
                timers.append(fn)
                self.daemon = None
            def start(self):
                pass
            def cancel(self):
                pass

        results = [(f'S{i}', [], 1) for i in range(6)]   # 2 fuentes + 4 workers
        state = self._state()

        def fake_ac(fs, **k):
            cb = timers[0]
            for i, f in enumerate(fs):
                yield f
                if i == 3:                              # pend = [Newznab, Easynews]
                    cb()                                # Easynews aporta -> no despierta
                    self.assertFalse(state['done'].is_set())
                if i == 5:                              # pend vacío -> despierta
                    cb()
                    self.assertTrue(state['done'].is_set())

        sv = dict(S._SERVED)
        S._SERVED.update({'Newznab': {'n': 0, 'res': {}, 'ewma': {'movie': 0}},
                          'Easynews': {'n': 0, 'res': {}, 'ewma': 50},   # formato viejo: float
                          'Torznab': {'n': 0, 'res': {}, 'ewma': {'movie': 0}},
                          'Zilean': {'n': 0, 'res': {}, 'ewma': {'movie': 0}}})
        faketh = type('T', (), {'Timer': FT, 'Event': threading.Event,
                                'Lock': threading.Lock, 'Thread': threading.Thread})
        try:
            with mock.patch.object(S, 'SOURCES',
                                   [_Src('A', 'http://a'), _Src('B', 'http://b')]), \
                 mock.patch.object(S, 'threading', faketh), \
                 mock.patch.object(S, '_scraper_names', return_value=[]), \
                 mock.patch.object(S, '_resolve_sid', side_effect=lambda t, i: i), \
                 mock.patch.object(S._POOL, 'submit',
                                   side_effect=lambda *a: _Fut(results.pop(0))), \
                 mock.patch.object(S, 'as_completed', side_effect=fake_ac):
                S._collect(('movie', 'tt2', ()), state)
        finally:
            S._SERVED.clear(); S._SERVED.update(sv)
        self.assertTrue(state['done'].is_set())


class TestEnsureCollect(unittest.TestCase):
    """_ensure_collect: misma key -> mismo state; nueva -> state + hilo."""

    def setUp(self):
        self._inf = dict(S._inflight)

    def tearDown(self):
        S._inflight.clear(); S._inflight.update(self._inf)

    def test_misma_key_mismo_state(self):
        ev = threading.Event()
        with mock.patch.object(S, '_collect', side_effect=lambda *a: ev.set()):
            s1 = S._ensure_collect(('movie', 'tt9', ()))
            s2 = S._ensure_collect(('movie', 'tt9', ()))
            ev.wait(2)
        self.assertIs(s1, s2)
        self.assertEqual(len(S._inflight), 1)


class TestUrlTodo(unittest.TestCase):
    """_url_todo: http externo sin veredicto reciente -> candidata (cap 15)."""

    def setUp(self):
        self._bad, self._ok = dict(S._URL_BAD), dict(S._URL_OK)
        S._URL_BAD.clear(); S._URL_OK.clear()   # veredictos de otros tests fuera

    def tearDown(self):
        S._URL_BAD.clear(); S._URL_BAD.update(self._bad)
        S._URL_OK.clear(); S._URL_OK.update(self._ok)

    def _now(self):
        return time.time()

    def test_candidatas_basicas(self):
        now = self._now()
        out = S._url_todo([{'url': 'http://cdn.x/f.mkv'}], now)
        self.assertEqual(out, ['http://cdn.x/f.mkv'])

    def test_no_http_y_loopback_fuera(self):
        now = self._now()
        out = S._url_todo([{'url': 'magnet:?xt=x'},
                           {'url': 'http://127.0.0.1:9700/en/abc'}], now)
        self.assertEqual(out, [])

    def test_veredicto_reciente_bloquea(self):
        now = self._now()
        S._URL_BAD['http://a/1'] = (2, now - 1799)        # <1800s: no reintenta
        S._URL_BAD['http://a/2'] = (2, now - 1801)        # >1800s: reintenta
        S._URL_OK['http://a/3'] = now - 60                # OK reciente: no
        S._URL_OK['http://a/4'] = now - 1801              # OK viejo: sí
        out = S._url_todo([{'url': f'http://a/{i}'} for i in (1, 2, 3, 4)], now)
        self.assertEqual(out, ['http://a/2', 'http://a/4'])

    def test_cap_15(self):
        now = self._now()
        out = S._url_todo([{'url': f'http://a/{i}'} for i in range(20)], now)
        self.assertEqual(len(out), 15)


class TestUrlHead(unittest.TestCase):
    """_url_head: <400 vivo; >=400 muerte segura; excepción -> +1 strike."""

    def setUp(self):
        self._bad, self._ok = dict(S._URL_BAD), dict(S._URL_OK)
        S._URL_BAD.clear(); S._URL_OK.clear()   # veredictos de otros tests fuera

    def tearDown(self):
        S._URL_BAD.clear(); S._URL_BAD.update(self._bad)
        S._URL_OK.clear(); S._URL_OK.update(self._ok)

    def _sess(self, status):
        class R:
            status_code = status
        class Sn:
            def head(self_, u, **kw):
                self_.kw = kw
                return R()
        return Sn()

    def test_vivo_marca_ok(self):
        sn = self._sess(399)
        S._URL_BAD['http://a/x'] = (1, 1)
        with mock.patch.object(S, '_session', return_value=sn):
            S._url_head('http://a/x')
        self.assertIn('http://a/x', S._URL_OK)
        self.assertNotIn('http://a/x', S._URL_BAD)
        self.assertEqual(sn.kw, {'timeout': 3, 'allow_redirects': True})

    def test_400_muerte_segura(self):
        sn = self._sess(400)
        with mock.patch.object(S, '_session', return_value=sn):
            S._url_head('http://a/y')
        st_, _ = S._URL_BAD['http://a/y']
        self.assertEqual(st_, 2)                          # 4xx: muerte directa

    def test_excepcion_suma_strike(self):
        S._URL_BAD['http://a/z'] = (1, 0)
        with mock.patch.object(S, '_session', side_effect=TimeoutError):
            S._url_head('http://a/z')
        st_, _ = S._URL_BAD['http://a/z']
        self.assertEqual(st_, 2)                          # 1+1 strikes


class TestUrlPrune(unittest.TestCase):
    """_url_prune: elimina la mitad más vieja de cada veredicto."""

    def setUp(self):
        self._bad, self._ok = dict(S._URL_BAD), dict(S._URL_OK)
        S._URL_BAD.clear(); S._URL_OK.clear()   # veredictos de otros tests fuera

    def tearDown(self):
        S._URL_BAD.clear(); S._URL_BAD.update(self._bad)
        S._URL_OK.clear(); S._URL_OK.update(self._ok)

    def test_mitad_vieja_fuera(self):
        for i in range(4):
            S._URL_BAD[f'http://b{i}'] = (2, float(i))    # ts crecientes
            S._URL_OK[f'http://o{i}'] = float(i)
        S._url_prune()
        self.assertEqual(sorted(S._URL_BAD), ['http://b2', 'http://b3'])
        self.assertEqual(sorted(S._URL_OK), ['http://o2', 'http://o3'])


class TestUrlHealth(unittest.TestCase):
    """_url_health: muertos (st>=2, reciente) fuera; resto -> HEAD async."""

    def setUp(self):
        self._bad, self._ok = dict(S._URL_BAD), dict(S._URL_OK)
        S._URL_BAD.clear(); S._URL_OK.clear()   # veredictos de otros tests fuera

    def tearDown(self):
        S._URL_BAD.clear(); S._URL_BAD.update(self._bad)
        S._URL_OK.clear(); S._URL_OK.update(self._ok)

    def test_muerto_reciente_sale(self):
        now = time.time()
        S._URL_BAD['http://dead'] = (2, now)
        ss = [{'url': 'http://dead'}, {'url': 'magnet:?x'}]
        with mock.patch.object(S._POOL_BG, 'submit'):
            S._url_health(ss)
        self.assertEqual([s['url'] for s in ss], ['magnet:?x'])

    def test_muerto_viejo_o_strike_no_sale(self):
        now = time.time()
        S._URL_BAD['http://old'] = (2, now - 1801)        # veredicto caduco
        S._URL_BAD['http://half'] = (1, now)              # 1 strike: aún vivo
        ss = [{'url': 'http://old'}, {'url': 'http://half'}]
        with mock.patch.object(S._POOL_BG, 'submit'):
            S._url_health(ss)
        self.assertEqual(len(ss), 2)

    def test_poda_a_2001(self):
        """2001 entradas exactas > 2000 -> poda (2000+1@458: >2001 la saltaría)."""
        for i in range(1000):
            S._URL_BAD[f'http://b{i}'] = (1, 0.0)
        for i in range(1001):
            S._URL_OK[f'http://o{i}'] = 0.0               # 2001 total
        with mock.patch.object(S, '_url_prune') as p, \
             mock.patch.object(S._POOL_BG, 'submit'):
            S._url_health([])
        p.assert_called_once()

    def test_sin_poda_a_2000(self):
        for i in range(1000):
            S._URL_BAD[f'http://b{i}'] = (1, 0.0)
            S._URL_OK[f'http://o{i}'] = 0.0               # =2000: no poda
        with mock.patch.object(S, '_url_prune') as p, \
             mock.patch.object(S._POOL_BG, 'submit'):
            S._url_health([])
        p.assert_not_called()

    def test_candidatas_a_head(self):
        ss = [{'url': 'http://cdn/1'}, {'url': 'http://cdn/2'}]
        with mock.patch.object(S._POOL_BG, 'submit') as sb:
            S._url_health(ss)
        self.assertEqual(sb.call_count, 2)


class TestScoringContrato(unittest.TestCase):
    """Contrato numérico del ranking: cada constante/índice cuenta."""

    def test_seed_score_es_500(self):
        r = ({'title': 't'}, '1080P', 10, 1.0, False, {'es': True}, 's')
        self.assertEqual(S._seed_score(r), 510)
        r2 = ({'title': 't'}, '1080P', 10, 1.0, False, {'es': False}, 's')
        self.assertEqual(S._seed_score(r2), 10)

    def test_seed_score_preferred_300(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_preferred=['remux'])
        try:
            r = ({'title': 'x REMUX', 'name': 'n'}, '1080P', 10, 1.0, False,
                 {'es': False}, 's')
            self.assertEqual(S._seed_score(r), 310)
        finally:
            undo()

    def test_sort_seeds_usa_boost(self):
        from tests import cfg_swap
        def mk(t, s, u):
            return S.norm_stream({'title': t, 'url': u, 'name': 'x'}, 't')
        rows = [mk('G.2024.1080p', 0, 'http://x/a'),
                mk('F.2024.1080p', 0, 'http://x/b')]
        _, undo = cfg_swap(stream_sort=['seeds'], stream_preferred=['G.2024'])
        try:
            rr = S._rows_out(rows)
            self.assertEqual(rr[0]['url'], 'http://x/a')  # boost gana a seeds=0 igualados
        finally:
            undo()

    def test_sort_size_descendente(self):
        from tests import cfg_swap
        def mk(sz):
            return ({'name': 'x', 'title': 't', 'url': f'http://x/{sz}'},
                    '1080P', 0, sz, 0, {'es': False}, 's')
        _, undo = cfg_swap(stream_sort=['size'])
        try:
            rr = S._rows_out([mk(1.0), mk(9.0)])
            self.assertIn('9.0', rr[0]['url'])
        finally:
            undo()

    def test_sort_order_exacto(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_sort=['seeds'])
        try:
            self.assertEqual(S._sort_order(),
                             ('seeds', 'res', 'cached', 'quality', 'size'))
        finally:
            undo()

    def test_rowkey_tupla(self):
        f = {'es': True}
        r = ('out', '1080P', 7, 2.0, 1, f, 's')
        k = S._rowkey(r)
        self.assertFalse(k[0])                         # no-dict 'out' -> viable
        self.assertEqual(k[1], -RANK['1080P'])
        self.assertEqual(k[2], -1)                     # cached
        self.assertEqual(k[4], -(7 + 500))             # seeds + es boost
        self.assertEqual(k[5], (0, -2.0))              # size: (banda, -gb)

    def test_viable_stream(self):
        """STR-004: inviable = torrent con <_MIN_SEEDS (medido: TTFB>50s)."""
        ih = {'infoHash': 'a' * 40}
        self.assertTrue(S._viable_stream({'url': 'http://x'}, 0))      # http: sin swarm
        self.assertTrue(S._viable_stream('out', 7))                    # legado no-dict
        self.assertFalse(S._viable_stream(ih, 3))                      # torrent muerto
        self.assertFalse(S._viable_stream(ih, 9))
        self.assertTrue(S._viable_stream(ih, 10))                      # umbral
        self.assertTrue(S._viable_stream(ih, 500))

    def test_audio_hostil(self):
        """STR-006: audio que el web player no decodifica = inviable.
        El título sin codec (desconocido) NO penaliza."""
        for t in ['🔊 🇬🇧 · DD+', '🔊 DD+', '🔊 🇷🇺 · FLAC', 'EAC3',
                  'DTS-HD MA 5.1', 'TrueHD Atmos', '🔊 AC3 5.1']:
            s = {'infoHash': 'a' * 40, 'title': t}
            self.assertFalse(S._viable_stream(s, 500), t)
        for t in ['🔊 🇯🇵 · AAC', '🔊 AAC 2.0', '🔊 🇬🇧', '', None]:
            s = {'infoHash': 'a' * 40, 'title': t}
            self.assertTrue(S._viable_stream(s, 500), t)

    def test_boost_no_rescata_audio_hostil(self):
        """AAC 89-seeds vence a DD+ 514-seeds: el mudo no corona."""
        from tests import cfg_swap
        rows = [({'name': 'dd', 'title': '🔊 🇬🇧 · DD+', 'infoHash': 'a' * 40},
                 '1080P', 514, 1.0, 0, {'es': False}, 's'),
                ({'name': 'aac', 'title': '🔊 🇯🇵 · AAC', 'infoHash': 'b' * 40},
                 '1080P', 89, 1.0, 0, {'es': False}, 's')]
        _, undo = cfg_swap(stream_sort=['seeds'])
        try:
            self.assertEqual(S._rows_out(rows)[0]['name'], 'aac')
        finally:
            undo()

    def test_boost_no_rescata_muerto(self):
        """ES con 3 seeds NO recibe +500: un EN sano le gana en seeds-sort."""
        from tests import cfg_swap
        rows = [({'name': 'es', 'title': 'x', 'infoHash': 'a' * 40},
                 '1080P', 3, 1.0, 0, {'es': True}, 's'),
                ({'name': 'en', 'title': 'y', 'infoHash': 'b' * 40},
                 '720P', 60, 1.0, 0, {'es': False}, 's')]
        _, undo = cfg_swap(stream_sort=['seeds'])
        try:
            self.assertEqual(S._rows_out(rows)[0]['name'], 'en')
        finally:
            undo()

    def test_boost_es_vivo_intacto(self):
        """ES con swarm sano sigue ganando +500 sobre EN de menos seeds."""
        from tests import cfg_swap
        rows = [({'name': 'en', 'title': 'x', 'infoHash': 'a' * 40},
                 '1080P', 100, 1.0, 0, {'es': False}, 's'),
                ({'name': 'es', 'title': 'y', 'infoHash': 'b' * 40},
                 '720P', 20, 1.0, 0, {'es': True}, 's')]
        _, undo = cfg_swap(stream_sort=['seeds'])
        try:
            self.assertEqual(S._rows_out(rows)[0]['name'], 'es')   # 520 > 100
        finally:
            undo()


class TestLangRows(unittest.TestCase):
    """_lang_rows: sin override solo añade el es-boost horneado; con override
    re-evalúa el texto y re-etiqueta si cambió."""

    def test_sin_override_es_boost(self):
        r = S.norm_stream({'title': 'F.2024.1080p', 'url': 'http://x', 'name': 'n'},
                          't')
        out, res, seeds, size, cached, q = S._lang_rows([r])[0]
        f_es = dict(r[5]); f_es['es'] = True
        r2 = (r[0], r[1], r[2], r[3], r[4], f_es, r[6])
        self.assertEqual(S._lang_rows([r2])[0][2], r2[2] + 500)

    def test_dict_passthrough(self):
        out = S._lang_rows([{'name': 'x'}])[0]
        self.assertEqual(out[1:], ('SD', 0, 0, 0, 0))

    def test_override_recalcula_es(self):
        from conflux.core.cfg import _PROF
        r = S.norm_stream({'title': 'F.2024.LATINO.1080p', 'url': 'http://x',
                           'name': 'n'}, 't')
        _PROF.cfg = {'stream_langs': ['latino']}
        try:
            rr = S._lang_rows([r])[0]
            self.assertEqual(rr[2], r[2] + 500)         # 'latino' ahora ES
            self.assertIsNot(rr[0], r[0])               # re-etiquetado: out nuevo
        finally:
            _PROF.cfg = None

    def test_override_sin_cambio_no_reetiqueta(self):
        from conflux.core.cfg import _PROF
        r = S.norm_stream({'title': 'F.2024.1080p', 'url': 'http://x',
                           'name': 'n'}, 't')
        _PROF.cfg = {'stream_langs': ['es']}            # 'es' no está -> es=False=f['es']
        try:
            rr = S._lang_rows([r])[0]
            self.assertIs(rr[0], r[0])                  # mismo out: no rebuild
            self.assertEqual(rr[2], r[2])               # sin boost
        finally:
            _PROF.cfg = None

    def test_stream_format_perfil_reetiqueta(self):
        """El display horneado por norm_stream lleva la firma de knobs del
        hilo que lo produjo (el collect corre en hilo propio, sin _PROF ->
        formato GLOBAL). Bajo un perfil con stream_format propio la fila
        compartida debe re-etiquetarse — el formato global no puede llegar
        al link /p/x."""
        from tests import cfg_swap
        from conflux.core.cfg import _PROF
        _, undo = cfg_swap(stream_format='G:{title}')
        try:
            r = S.norm_stream({'title': 'F.2024.1080p', 'url': 'http://x',
                               'name': 'n'}, 't')
            self.assertTrue(r[0]['name'].startswith('G:'))
            _PROF.cfg = {'stream_format': 'P:{title}'}
            try:
                rr = S._lang_rows([r])[0]
                self.assertTrue(rr[0]['name'].startswith('P:'))  # no 'G:'
            finally:
                _PROF.cfg = None
        finally:
            undo()

    def test_rows_pipe_formato_no_memoiza_ajeno(self):
        """_OUT_C firma el pipeline de salida; stream_format/max_chars no
        estaban en _pipe_sig: el out formateado del perfil A se servía al
        perfil B por hit de firma (mismo key, mismas filas)."""
        from conflux.core.cfg import _PROF
        r = S.norm_stream({'title': 'F.2024.1080p', 'url': 'http://x',
                           'name': 'n'}, 't')
        rows = [r]
        key = ('movie', 'tt1', ())
        S._OUT_C.clear()
        _PROF.cfg = {'stream_format': 'A:{title}'}
        try:
            a = S._rows_pipe(rows, key)[0]['name']
            _PROF.cfg = {'stream_format': 'B:{title}'}
            b = S._rows_pipe(rows, key)[0]['name']
            self.assertNotEqual(a, b)
            self.assertTrue(b.startswith('B:'))
        finally:
            _PROF.cfg = None
            S._OUT_C.clear()


class TestRowsOutMaxGb(unittest.TestCase):
    """stream_max_gb en el borde: size<=mx pasa, 0/desconocido pasa, >mx no."""

    @staticmethod
    def _row(size):
        return ({'name': 'n', 'title': 't'}, '4K', 10, size, 0,
                {'es': False}, 's')

    def test_borde_exacto(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_max_gb=40)
        try:
            out = S._rows_out([self._row(40.0), self._row(40.1)])
            self.assertEqual(len(out), 1)               # 40.0 entra (<=), 40.1 no
        finally:
            undo()


class TestHandleStreamBordes(unittest.TestCase):
    """handle_stream: hit -> sin collect; miss -> _ensure_collect;
    m3u cargado no re-llena."""

    def setUp(self):
        self._m3u = dict(S._M3U)

    def tearDown(self):
        S._M3U.clear(); S._M3U.update(self._m3u)

    def test_m3u_cargado_no_rellena(self):
        S._M3U['m3u:1'] = 'http://iptv/ch'
        with mock.patch.object(S, '_m3u_metas') as mm:
            d = S.handle_stream('tv', 'm3u:1')
        mm.assert_not_called()
        self.assertEqual(d['streams'][0]['url'], 'http://iptv/ch')

    def test_m3u_vacio_rellena_una_vez(self):
        with mock.patch.object(S, '_m3u_metas') as mm:
            S.handle_stream('tv', 'm3u:x')
        mm.assert_called_once()

    def test_hit_no_collect_miss_si(self):
        key = ('movie', 'tt77', tuple(sorted(S._eff_disabled_for('movie'))))
        st._cset(S._cache, key, [])
        with mock.patch.object(S, '_ensure_collect') as ec, \
             mock.patch.object(S, '_debrid_mark'), \
             mock.patch.object(S, '_hash_health'):
            S.handle_stream('movie', 'tt77')
        ec.assert_not_called()
        S._cache.pop(key, None)
        stt = {'rows': [], 'seen': set(), 'contrib': {},
               'done': threading.Event(), 'lock': threading.Lock()}
        stt['done'].set()
        with mock.patch.object(S, '_ensure_collect', return_value=stt) as ec, \
             mock.patch.object(S, '_debrid_mark'), \
             mock.patch.object(S, '_hash_health'), \
             mock.patch.object(S, '_url_health'):
            S.handle_stream('movie', 'tt77')
        ec.assert_called_once_with(('movie', 'tt77', tuple(sorted(S._eff_disabled_for('movie')))))


class TestContratoFino(unittest.TestCase):
    """Última milla de mutación: bordes exactos y flags que los tests
    funcionales no distinguen."""

    def setUp(self):
        self._bad, self._ok = dict(S._URL_BAD), dict(S._URL_OK)
        S._URL_BAD.clear(); S._URL_OK.clear()   # veredictos de otros tests fuera
        self._sv = dict(st._SERVED)
        st._SERVED.clear()

    def tearDown(self):
        S._URL_BAD.clear(); S._URL_BAD.update(self._bad)
        S._URL_OK.clear(); S._URL_OK.update(self._ok)
        st._SERVED.clear(); st._SERVED.update(self._sv)

    def test_usable_solo_dicts_validos(self):
        ss = [{'title': 'ok1', 'url': 'http://x/1'}, {'title': 'ok2', 'url': 'http://x/2'}]  # playable: cuenta
        for worker, dep, name in TestCollectWorkers.WORKERS:
            with self.subTest(worker=worker), \
                 mock.patch.object(S, dep, return_value=ss):
                self.assertEqual(getattr(S, worker)('m', 'i'), (name, ss, 2))
        with mock.patch.object(S, '_health') as h:
            S._collect_health('X', {}, ss)
        self.assertEqual(h.call_args[0][3], 2)
        with mock.patch.object(S, 'SOURCES', [_Src('Foo', 'http://b')]), \
             mock.patch.object(S, '_collect_skip', return_value=None), \
             mock.patch.object(S, '_collect_fetch', return_value=('Foo', {}, ss)), \
             mock.patch.object(S, '_health'):
            self.assertEqual(S._collect_one(0, 'm', 'i', set())[2], 2)

    def test_timer_delay_y_daemon(self):
        timers = []

        class FT:
            def __init__(self, d, fn):
                self.d, self.daemon = d, None
                timers.append(self)
            def start(self):
                pass
            def cancel(self):
                pass

        faketh = type('T', (), {'Timer': FT, 'Event': threading.Event,
                                'Lock': threading.Lock, 'Thread': threading.Thread})
        state = {'rows': [], 'seen': set(), 'contrib': {},
                 'done': threading.Event(), 'lock': threading.Lock()}
        with mock.patch.object(S, 'SOURCES', [_Src('A', 'http://a')]), \
             mock.patch.object(S, 'threading', faketh), \
             mock.patch.object(S, '_resolve_sid', side_effect=lambda t, i: i), \
             mock.patch.object(S._POOL, 'submit', side_effect=lambda *a: _Fut(('x', [], 0))), \
             mock.patch.object(S, 'as_completed', side_effect=lambda fs, **k: fs):
            S._collect(('movie', 'tt5', ()), state)
        self.assertEqual(timers[0].d, S._WORTH_T)
        self.assertIs(timers[0].daemon, True)

    def test_thread_daemon(self):
        threads = []

        class FTh:
            def __init__(self, target=None, args=(), daemon=None):
                self.daemon = daemon
                threads.append(self)
            def start(self):
                pass

        faketh = type('T', (), {'Thread': FTh, 'Event': threading.Event,
                                'Lock': threading.Lock, 'Timer': threading.Timer})
        inf = dict(S._inflight)
        try:
            with mock.patch.object(S, 'threading', faketh):
                S._ensure_collect(('movie', 'tt6', ()))
        finally:
            S._inflight.clear(); S._inflight.update(inf)
        self.assertIs(threads[0].daemon, True)

    def test_ex_out_bordes(self):
        import conflux.core.cfg as cf
        old = cf.RE_EX
        cf.RE_EX = cf._ex_re(['cam'])                    # RE_EX no la toca cfg_swap
        try:
            self.assertIsNone(S._ex_out(None))
            self.assertEqual(S._ex_out([]), [])
            out = S._ex_out([{'name': 'n'}, {'title': 'movie cam 720p'}])
            self.assertEqual(out, [{'name': 'n'}])       # campo ausente -> ''
        finally:
            cf.RE_EX = old

    def test_sort_seeds_fn_numerico(self):
        """_SORT_FNS['seeds'] = -(seeds+boost): el boost RESTA la clave."""
        from tests import cfg_swap
        _, undo = cfg_swap(stream_preferred=['remux'])
        try:
            r = ({'title': 'x REMUX', 'name': 'n'}, 'SD', 0, 0, 0, {'es': 0}, 's')
            self.assertEqual(S._SORT_FNS['seeds'](r), -300)
            r2 = ({'title': 'y', 'name': 'n'}, 'SD', 10, 0, 0, {'es': 0}, 's')
            self.assertEqual(S._SORT_FNS['seeds'](r2), -10)
        finally:
            undo()

    def test_sort_size_cached_no_se_confunde(self):
        """'size' ordena por r[3], no por r[4] (cached)."""
        from tests import cfg_swap
        def mk(sz, ca):
            return ({'name': 'x', 'title': 't', 'url': f'http://x/{sz}'},
                    '1080P', 0, sz, ca, {'es': False}, 's')
        _, undo = cfg_swap(stream_sort=['size'])
        try:
            rr = S._rows_out([mk(1.0, 1), mk(9.0, 0)])  # cached del pequeño no le sube
            self.assertIn('9.0', rr[0]['url'])
        finally:
            undo()

    def test_rowkey_fila_corta(self):
        """len(r)>5 -> r[5] para _qscore (guarda defensiva: <5 rompe en seeds antes)."""
        k = S._rowkey(('out', '1080P', 7, 2.0, 1, {'es': False}))
        self.assertIsInstance(k, tuple)
        self.assertEqual(len(k), 6)

    def test_url_todo_borde_1800(self):
        now = time.time()
        S._URL_BAD['http://a/1'] = (2, now - 1800)       # exactamente 1800: NO reintenta
        S._URL_OK['http://a/2'] = now - 1800
        out = S._url_todo([{'url': 'http://a/1'}, {'url': 'http://a/2'}], now)
        self.assertEqual(out, [])

    def test_muerto_borde_1800_vive(self):
        now = time.time()
        S._URL_BAD['http://edge'] = (2, now - 1800)      # veredicto justo caducado
        ss = [{'url': 'http://edge'}]
        with mock.patch.object(S._POOL_BG, 'submit'):
            S._url_health(ss)
        self.assertEqual(len(ss), 1)

    def test_served_res_falsy_bucket_sd(self):
        stt = {'rows': [], 'seen': set(), 'contrib': {},
               'done': threading.Event(), 'lock': threading.Lock()}
        fake_row = ({'title': 'x'}, '', 0, 0, 0, {}, 's')   # res ''
        with mock.patch.object(S, 'norm_stream', return_value=fake_row):
            S._collect_merge(stt, 'Foo', [{'title': 'x', 'url': 'http://u'}])
        self.assertEqual(st._SERVED['Foo']['res'], {'SD': 1})


class TestRegexFilters(unittest.TestCase):
    """stream_exclude_regex / stream_required_regex (estilo AIOStreams)."""

    def test_exclude_regex(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_exclude_regex=[r'(?i)\bcam\b', r'\d{3,4}p.*ita'])
        try:
            out = S._rex_ex_out([{'title': 'Movie 1080p'},
                                 {'title': 'Movie cam 720p'},
                                 {'title': 'Film 1080p ita sub'}])
        finally:
            undo()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['title'], 'Movie 1080p')

    def test_required_regex(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_required_regex=[r'(?i)espa|latino'])
        try:
            out = S._rex_req_out([{'title': 'Movie ESPAÑOL 1080p'},
                                  {'title': 'Movie ENG 1080p'}])
        finally:
            undo()
        self.assertEqual(len(out), 1)

    def test_patron_roto_se_salta_no_muere(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_exclude_regex=['([unclosed', r'\bcam\b'])
        try:
            out = S._rex_ex_out([{'title': 'cam rip'}, {'title': 'ok 1080p'}])
        finally:
            undo()
        self.assertEqual(len(out), 1)               # el válido sigue filtrando
        self.assertEqual(out[0]['title'], 'ok 1080p')

    def test_vacios_noop(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_exclude_regex=[], stream_required_regex=[])
        try:
            ss = [{'title': 'x'}]
            self.assertIs(S._rex_ex_out(ss), ss)
            self.assertIs(S._rex_req_out(ss), ss)
        finally:
            undo()

    def test_nombre_y_descripcion_tambien_buscan(self):
        from tests import cfg_swap
        _, undo = cfg_swap(stream_exclude_regex=['(?i)hdcam'])
        try:
            out = S._rex_ex_out([{'name': 'release', 'description': 'HDCAM line'}])
        finally:
            undo()
        self.assertEqual(out, [])


class TestSourceGroups(unittest.TestCase):
    """source_groups — routing condicional por tipo (Groups de AIOStreams)."""

    def test_grupo_restringe_tipo(self):
        from conflux.core import cfg
        from tests import cfg_swap
        _, undo = cfg_swap(sources_disabled=[],
                           source_groups={'anime': [st.SOURCES[0].name]})
        old_dis = set(st._DISABLED)
        st._DISABLED.clear()                    # live config (LatinMovies off) no se filtra
        try:
            dis_anime = cfg._eff_disabled_for('anime')
            dis_movie = cfg._eff_disabled_for('movie')
        finally:
            st._DISABLED.clear(); st._DISABLED.update(old_dis)
            undo()
        self.assertEqual(dis_anime, {s.name for s in st.SOURCES[1:]})
        self.assertEqual(dis_movie, set())          # movie sin grupo: todas

    def test_sin_grupos_igual_que_disabled(self):
        from conflux.core import cfg
        old = set(st._DISABLED)
        st._DISABLED.clear(); st._DISABLED.add(st.SOURCES[0].name)
        try:
            self.assertEqual(cfg._eff_disabled_for('movie'),
                             {st.SOURCES[0].name})
        finally:
            st._DISABLED.clear(); st._DISABLED.update(old)

    def test_grupo_vacio_apaga_tipo(self):
        """grupo explícito []: ninguna fuente responde a ese tipo."""
        from conflux.core import cfg
        from tests import cfg_swap
        _, undo = cfg_swap(source_groups={'tv': []})
        try:
            self.assertEqual(cfg._eff_disabled_for('tv'),
                             {s.name for s in st.SOURCES})
        finally:
            undo()

    def test_key_de_cache_incluye_grupo(self):
        """La clave del collect discrimina por grupo efectivo."""
        from conflux.core import cfg
        from tests import cfg_swap
        _, undo = cfg_swap(source_groups={'series': [st.SOURCES[0].name]})
        try:
            d1 = tuple(sorted(cfg._eff_disabled_for('series')))
        finally:
            undo()
        _, undo = cfg_swap(source_groups={})
        try:
            d2 = tuple(sorted(cfg._eff_disabled_for('series')))
        finally:
            undo()
        self.assertNotEqual(d1, d2)


class TestMetrics(unittest.TestCase):
    def test_texto_prometheus(self):
        from conflux.web.metrics import _metrics_text
        body = _metrics_text()
        self.assertIn('# TYPE conflux_source_requests_total counter', body)
        self.assertIn('conflux_route_latency_ms', body)
        self.assertIn('conflux_cache_entries', body)
        self.assertIn('conflux_sources_total', body)


if __name__ == '__main__':
    unittest.main()


class TestCollectScMut(unittest.TestCase):
    """_collect_sc (scrapers integrados): except aislado + usable = no-spam."""

    def test_exception_repr_truncado_100(self):
        """log_ev err=repr(e)[:100] (100+1@173 -> 101 chars)."""
        with mock.patch.object(S, '_scraper',
                               side_effect=ValueError('x' * 200)), \
             mock.patch.object(S, 'log_ev') as le:
            name, ss, n = S._collect_sc('YTS', 'movie', 'tt1')
        self.assertEqual((name, ss, n), ('YTS', [], 0))
        self.assertEqual(le.call_args.kwargs.get('err')
                         or le.call_args[1].get('err'), repr(ValueError('x' * 200))[:100])
        self.assertEqual(len(le.call_args[1].get('err')), 100)

    def test_usable_filtra_spam_y_no_dicts(self):
        """sum(isinstance and not _spam): 2 ok / 1 spam / 1 str -> 2
        (not-elim@175 contaría el spam; And->Or@175 contaría los str)."""
        ss = [{'title': 'ok 1080p', 'url': 'http://x/1'}, {'title': 'ok2 720p', 'url': 'http://x/2'}, 'rueda',
              {'title': 'upgrade to premium'}]
        with mock.patch.object(S, '_scraper', return_value=ss):
            name, out, usable = S._collect_sc('YTS', 'movie', 'tt1')
        self.assertEqual((name, out), ('YTS', ss[:2]))   # filtrada una sola vez
        self.assertEqual(usable, 2)


class TestRexBadMut(unittest.TestCase):
    def test_pat_truncado_60(self):
        """log_ev pat=p[:60] (60+1@272 -> 61 chars en el log)."""
        from tests import cfg_swap
        _, undo = cfg_swap(k_mut_test=['(' + 'a' * 70])   # _strs exige lista
        try:
            with mock.patch.object(S, '_pcfg', return_value=None), \
                 mock.patch.object(S, 'log_ev') as le:
                S._rex_pats('k_mut_test')
            self.assertEqual(len(le.call_args[1].get('pat')), 60)
        finally:
            undo()


class TestRowkeyMut(unittest.TestCase):
    def test_k2_es_qscore_de_r5(self):
        """len(r)>5 -> _qscore(r[5]) en k[2] (5+1@350: >6 -> {} -> k[2]=0;
        Gt@350: la fila len-6 usa r[5] igual)."""
        from conflux.domain.text import _qscore
        f = {'codec': 'X265', 'es': False}   # 'es' lo exige _seed_score
        k = S._rowkey(('out', '1080P', 7, 2.0, 1, f))
        self.assertEqual(k[3], -_qscore(f))
        self.assertNotEqual(k[3], 0)


class TestCollectFinally(unittest.TestCase):
    """El finally de _collect ordena con _rowkey y LUEGO hace _inflight.pop +
    done.set(): si el sort lanza, la key queda en _inflight PARA SIEMPRE (sin
    TTL) con done sin set — cada request posterior a esa key espera el budget
    entero y sirve filas parciales stale. La limpieza debe sobrevivir al sort."""

    def _state(self):
        return {'rows': [], 'seen': set(), 'contrib': {},
                'done': threading.Event(), 'lock': threading.Lock()}

    class _Pool:
        """submit sin ejecutar nada: futures ya resueltos con aporte vacio."""
        def submit(self, _fn, *a, **k):
            import concurrent.futures as cf
            f = cf.Future()
            f.set_result(('fake', [], 0))
            return f

    def test_sort_roto_no_envenena_inflight(self):
        key = ('movie', 'tt_finally', ())
        stt = self._state()
        stt['rows'].append(('fila_malformada',))          # _rowkey -> IndexError
        S._inflight[key] = stt
        try:
            with mock.patch.object(S, '_POOL', self._Pool()), \
                 mock.patch.object(S, '_scraper_names', return_value=[]):
                S._collect(key, stt)
        except Exception:
            pass                                          # el fallo no debe propagarse
        self.assertNotIn(key, S._inflight)                  # pop siempre
        self.assertTrue(stt['done'].is_set())               # waiters despiertan
        S._inflight.pop(key, None)
        S._cache.pop(key, None)


class TestNntpMark(unittest.TestCase):
    """'servers' NNTP se ata por request sobre copia — las filas cacheadas
    llevan solo el marcador '_nntp' (sin creds horneadas)."""

    def test_ata_servers_efectivo(self):
        out = [{'name': 'Usenet SN', 'nzbUrl': 'u', '_nntp': True},
               {'name': 'x', 'url': 'v'}]
        with mock.patch.object(S, '_nntp_server',
                               return_value='nntps://u:p@h:563/5'):
            S._nntp_mark(out)
        self.assertEqual(out[0]['servers'], ['nntps://u:p@h:563/5'])
        self.assertNotIn('_nntp', out[0])
        self.assertEqual(out[1], {'name': 'x', 'url': 'v'})

    def test_sin_srv_descarta_variante(self):
        """Sin nntp efectivo (link /cfg/ sin claves propias): la variante SN
        es inútil -> fuera, no con los servers del admin."""
        out = [{'name': 'Usenet SN', 'nzbUrl': 'u', '_nntp': True}]
        with mock.patch.object(S, '_nntp_server', return_value=None):
            S._nntp_mark(out)
        self.assertEqual(out, [])

    def test_no_muta_la_fila_cacheada(self):
        """Attach sobre COPIA: las filas compartidas del _cache no se
        contaminan con servers del requester."""
        row = {'name': 'Usenet SN', 'nzbUrl': 'u', '_nntp': True}
        out = [row]
        with mock.patch.object(S, '_nntp_server',
                               return_value='nntps://u:p@h:563/5'):
            S._nntp_mark(out)
        self.assertIn('_nntp', row)               # la fila original intacta
        self.assertNotIn('servers', row)


class TestCollectNzPerfil(unittest.TestCase):
    """El worker nz corre en el pool (_PROF thread-local): sin propagar el
    perfil capturado en el request, las claves del link no aplicarían."""

    def tearDown(self):
        from conflux.core.cfg import _PROF
        _PROF.name, _PROF.cfg, _PROF.shared = None, None, False

    def test_worker_ve_perfil_propagado(self):
        seen = {}
        def _fake(*a):
            from conflux.core.cfg import _PROF
            seen.update(name=_PROF.name, cfg=_PROF.cfg,
                        shared=getattr(_PROF, 'shared', False))
            return []
        with mock.patch.object(S, '_newznab', side_effect=_fake):
            S._collect_nz('movie', 'tt1', ('cfg-z', {'nntp_host': 'h'}, True))
        self.assertEqual(seen, {'name': 'cfg-z', 'cfg': {'nntp_host': 'h'},
                                'shared': True})
        from conflux.core.cfg import _PROF          # y restaura tras el worker
        self.assertIsNone(_PROF.cfg)


class TestEngineWarm(unittest.TestCase):
    """STR-005: precalienta el stream top en el engine P2P — play ~1-2s."""

    def setUp(self):
        S._WARM_C.clear(); S._WARM_PEND.clear()
        self._ih_idx = dict(S._IH_IDX)
        self._idx_v = {k: list(v) for k, v in S._IDX_V.items()}
        self._dead = dict(S._ENG_DEAD)
        self._pend = dict(S._FAM_PEND)
        S._IH_IDX.clear(); S._IDX_V.clear(); S._ENG_DEAD.clear()
        S._FAM_PEND.clear()

    def tearDown(self):
        S._WARM_C.clear(); S._WARM_PEND.clear()
        S._IH_IDX.clear(); S._IH_IDX.update(self._ih_idx)
        S._IDX_V.clear(); S._IDX_V.update(self._idx_v)
        S._ENG_DEAD.clear(); S._ENG_DEAD.update(self._dead)
        S._FAM_PEND.clear(); S._FAM_PEND.update(self._pend)

    def _tor(self, ih='a' * 40, fi=0, idx=None):
        if idx:
            S._IH_IDX[ih.lower()] = idx
        return {'name': 't', 'title': 'x', 'infoHash': ih, 'fileIdx': fi,
                'sources': ['tracker:udp://t1:443/announce']}

    def test_off_sin_engine_url(self):
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='')
        try:
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm([self._tor()])
                m.assert_not_called()
        finally:
            undo()

    def test_encola_primer_torrent(self):
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                s = self._tor()
                S._engine_warm([{'url': 'http://x', 'name': 'h'}, s])
                m.assert_called_once()
                self.assertEqual(m.call_args.args[1], 'http://eng:8080')
                self.assertIs(m.call_args.args[2], s)
            self.assertIn(('a' * 40, 0), S._WARM_C)
        finally:
            undo()

    def test_dedup_ttl_y_toggle(self):
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm([self._tor()])
                S._engine_warm([self._tor()])          # misma (ih,fi): dedup
                self.assertEqual(m.call_count, 1)
            _, undo2 = cfg_swap(engine_warm=False)
            try:
                with mock.patch.object(S._POOL_WARM, 'submit') as m:
                    S._engine_warm([self._tor('b' * 40)])
                    m.assert_not_called()
            finally:
                undo2()
        finally:
            undo()

    def test_warm_stagger_escalona_arranques(self):
        """Cada warm recibe un delay creciente (rate-limit global de
        arranques de engine): el primero entra al instante, el resto se
        reparte a _WARM_STAGGER_S — una ráfaga de ~15 engines en <1min
        reincidió la sordera ~3min después (caso real 2026-11-30)."""
        from tests import cfg_swap
        S._WARM_NEXT_T = 0.0
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm([self._tor('a' * 40), self._tor('b' * 40),
                                self._tor('c' * 40), self._tor('d' * 40)])
                ds = [c.args[3] for c in m.call_args_list]
                self.assertAlmostEqual(ds[0], 0, places=3)      # el 1º al instante
                for a, b in zip(ds, ds[1:]):
                    self.assertAlmostEqual(b - a, S._WARM_STAGGER_S,
                                           delta=0.05)          # pacing global
                                                               # (scheduling ~ms)
        finally:
            undo()
            S._WARM_NEXT_T = 0.0

    def test_warm_one_respeta_delay(self):
        """El delay calculado por _warm_stagger se honra antes del GET."""
        ev = mock.Mock()
        with mock.patch.object(S.threading, 'Event',
                               return_value=type('E', (), {'wait': ev})), \
                mock.patch.object(S._POOL_WARM, 'submit'):
            S._engine_warm_one('http://eng:8080', self._tor(), delay=5)
            ev.assert_called_once_with(5)

    def test_warm_one_pide_range_y_trackers(self):
        """GET al engine lleva Range ~1MB + tr= de los trackers del stream."""
        seen = {}
        class _Raw:
            def read(self, n, decode_content=False): return b'x'
        class _R:
            raw = _Raw()
            def iter_content(self, n): return iter([b'x' * 1024])
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                if headers and 'Range' in headers:   # ignora los stats.json
                    seen['url'], seen['range'] = u, headers['Range']
                return _R()
        s = self._tor()
        with mock.patch.object(S, '_session', return_value=_Sess()), \
                mock.patch.object(S._POOL_WARM, 'submit'):   # no check real a eng:8080
            S._engine_warm_one('http://eng:8080', s)
        self.assertEqual(seen['range'], 'bytes=0-1048575')
        self.assertIn('/' + 'a' * 40 + '/0?', seen['url'])
        self.assertIn('tr=tracker%3A', seen['url'])
        self.assertNotIn(('a' * 40, 0), S._WARM_PEND)   # finally: desbloqueado

    def test_warm_one_marca_alive_con_velocidad_medida(self):
        """El warm lee el MB completo: >=200KB/s marca ALIVE con el bps
        real (engines 'a demanda' — libtorrent — no mantienen
        downloadSpeed tras servir, las muestras del veredicto quedaban
        inconclusas y el 🚀 nunca aparecía)."""
        from tests import cfg_swap
        chunks = [b'x' * 65536] * 16                    # 1MB exacto
        class _R:
            def iter_content(self, n): return iter(chunks)
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                return _R()
        ih = 'b' * 40
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            with mock.patch.object(S, '_session', return_value=_Sess()), \
                    mock.patch.object(S._POOL_WARM, 'submit'):
                S._engine_warm_one('http://eng:8080',
                                   {'infoHash': ih, 'fileIdx': 0})
            self.assertIn(ih, S._ENG_ALIVE)
            self.assertGreater(S._ENG_ALIVE[ih][1], S._ENG_MIN_SPEED)
        finally:
            S._ENG_ALIVE.pop(ih, None)
            undo()

    def test_warm_one_cached_no_marca(self):
        """MB servido desde DISCO (cabecera ya descargada) no mide swarm:
        fresh<mitad y file incompleto -> sin ALIVE; lo decide el check por
        delta (caso real: 🚀 82.1MB/s en ih con swarm a <200KB/s -> el
        play se estrelló igual)."""
        chunks = [b'x' * 65536] * 16                    # 1MB servido al instante
        class _R:
            def iter_content(self, n): return iter(chunks)
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                return _R()
        ih = 'd' * 40
        # pre/post stats: el file ya tenía 400/500MB; el fetch apenas suma
        # bytes verificados -> la velocidad medida era lectura de disco.
        st = [(0, 10, 0, 5_000_000, 4, 40, 400_000_000, 500_000_000),
              (0, 10, 0, 5_000_000, 4, 40, 400_300_000, 500_000_000)]
        try:
            with mock.patch.object(S, '_session', return_value=_Sess()), \
                    mock.patch.object(S, '_eng_stats', side_effect=st), \
                    mock.patch.object(S._POOL_WARM, 'submit'):
                S._engine_warm_one('http://eng:8080',
                                   {'infoHash': ih, 'fileIdx': 0})
            self.assertNotIn(ih, S._ENG_ALIVE)
        finally:
            S._ENG_ALIVE.pop(ih, None)

    def test_warm_one_file_completo_si_marca(self):
        """File ~completo: la velocidad de disco ES la de reproducción
        (nada depende del swarm) -> ALIVE con el bps medido."""
        chunks = [b'x' * 65536] * 16
        class _R:
            def iter_content(self, n): return iter(chunks)
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                return _R()
        ih = 'e' * 40
        st = [(0, 10, 0, 5_000_000, 4, 40, 490_000_000, 500_000_000),
              (0, 10, 0, 5_000_000, 4, 40, 490_300_000, 500_000_000)]
        try:
            with mock.patch.object(S, '_session', return_value=_Sess()), \
                    mock.patch.object(S, '_eng_stats', side_effect=st), \
                    mock.patch.object(S._POOL_WARM, 'submit'):
                S._engine_warm_one('http://eng:8080',
                                   {'infoHash': ih, 'fileIdx': 0})
            self.assertIn(ih, S._ENG_ALIVE)
        finally:
            S._ENG_ALIVE.pop(ih, None)

    def test_warm_one_lectura_parcial_no_marca(self):
        """Menos de 1MB servido (engine vivo, wire lento) -> sin ALIVE;
        queda para el stats-check (DEAD/inconcluso), no para el 🚀."""
        class _R:
            def iter_content(self, n): return iter([b'x' * 500])
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                return _R()
        ih = 'c' * 40
        with mock.patch.object(S, '_session', return_value=_Sess()), \
                mock.patch.object(S._POOL_WARM, 'submit'):
            S._engine_warm_one('http://eng:8080',
                               {'infoHash': ih, 'fileIdx': 0})
        self.assertNotIn(ih, S._ENG_ALIVE)

    def test_warm_one_acota_bytes_leidos(self):
        """Engine que ignora el Range no puede hacer leer el fichero entero
        hasta el timeout: el tope _WARM_MAX_B corta la lectura (antes un
        engine rápido sin Range bufaba hasta 25s x velocidad por warm)."""
        leidos = [0]
        class _R:
            def iter_content(self, n):
                while True:
                    leidos[0] += 1
                    yield b'x' * 65536
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                return _R()
        ih = 'f' * 40
        try:
            with mock.patch.object(S, '_session', return_value=_Sess()), \
                    mock.patch.object(S._POOL_WARM, 'submit'):
                S._engine_warm_one('http://eng:8080',
                                   {'infoHash': ih, 'fileIdx': 0})
            self.assertLessEqual(leidos[0],
                                 S._WARM_MAX_B // 65536 + 1)
        finally:
            S._ENG_ALIVE.pop(ih, None)

    def test_warm_one_prime_probe_tras_lectura(self):
        """Tras un warm con datos, GET /hlsv2/probe?mediaURL= al engine:
        las piezas de cabecera ya están en disco y el resultado queda en la
        probe_cache del engine — al dar play master/variant no re-probean
        (~5-15s menos de arranque en frío)."""
        urls = []
        chunks = [b'x' * 65536] * 16                    # 1MB -> got >= 64KB
        class _R:
            def __init__(self, body=b''): self._c = chunks if body is None else None
            def iter_content(self, n): return iter(chunks)
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                urls.append(u)
                return _R()
        ih = 'c' * 40
        try:
            with mock.patch.object(S, '_session', return_value=_Sess()), \
                    mock.patch.object(S._POOL_WARM, 'submit'):
                S._engine_warm_one('http://eng:8080',
                                   {'infoHash': ih, 'fileIdx': 0})
            probes = [u for u in urls if '/hlsv2/probe?mediaURL=' in u]
            self.assertEqual(len(probes), 1)
            self.assertIn('mediaURL=http', probes[0])
        finally:
            S._ENG_ALIVE.pop(ih, None)

    def test_warm_one_sin_datos_no_prime_probe(self):
        """Warm seco (torrent muerto, <64KB): sin probe — sondear muertos
        quema ~25s de ffprobe del engine en vano."""
        urls = []
        class _R:
            def iter_content(self, n): return iter([b'x' * 128])
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                urls.append(u)
                return _R()
        with mock.patch.object(S, '_session', return_value=_Sess()), \
                mock.patch.object(S._POOL_WARM, 'submit'):
            S._engine_warm_one('http://eng:8080',
                               {'infoHash': 'd' * 40, 'fileIdx': 0})
        self.assertFalse([u for u in urls if '/hlsv2/probe' in u])

    def test_warm_one_probe_error_no_rompe_warm(self):
        """Probe 500/timeout es best-effort: el warm completa igual (el
        engine re-probea en el play real)."""
        class _R:
            def iter_content(self, n): return iter([b'x' * 65536] * 16)
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False):
                if '/hlsv2/probe' in u:
                    raise RuntimeError('probe boom')
                return _R()
        ih = 'e' * 40
        try:
            with mock.patch.object(S, '_session', return_value=_Sess()), \
                    mock.patch.object(S._POOL_WARM, 'submit'):
                S._engine_warm_one('http://eng:8080',
                                   {'infoHash': ih, 'fileIdx': 0})   # no raise
            self.assertNotIn((ih, 0), S._WARM_PEND)
        finally:
            S._ENG_ALIVE.pop(ih, None)

    def test_warm_top3_torrents(self):
        """STR-005b: cubre el top-3 de torrents — elegir 1ª-3ª entra caliente;
        los http intercalados no cuentan."""
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm([{'url': 'http://x', 'name': 'h'},
                                self._tor('a' * 40), self._tor('b' * 40),
                                self._tor('c' * 40), self._tor('d' * 40)])
                self.assertEqual(m.call_count, 3)
        finally:
            undo()

    def test_warm_salta_engine_dead(self):
        """Un ih probado inservible (_ENG_DEAD) no recrea engine — no
        realimenta el flood del swarm débil; el resto del top sí calienta."""
        from tests import cfg_swap
        dead = dict(S._ENG_DEAD)
        S._ENG_DEAD.clear()
        S._ENG_DEAD['a' * 40] = S._st.CLOCK.time()
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm([self._tor('a' * 40), self._tor('b' * 40)])
                m.assert_called_once()
                self.assertIs(m.call_args.args[2]['infoHash'], 'b' * 40)
            self.assertNotIn(('a' * 40, 0), S._WARM_C)
        finally:
            undo()
            S._ENG_DEAD.clear(); S._ENG_DEAD.update(dead)

    def test_warm_sonda_familias_sin_medir(self):
        """STR-008b: además del top-N, sonda un representante por familia
        indexer sin evidencia fresca — el veredicto re-puntúa TODA la
        familia, no solo el ih tocado."""
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            rows = [self._tor('a' * 40, idx='FamA'), self._tor('b' * 40, idx='FamB'),
                    self._tor('c' * 40, idx='FamA'), self._tor('d' * 40, idx='FamC'),
                    self._tor('e' * 40, idx='FamD'), self._tor('f' * 40, idx='FamE'),
                    self._tor('0' * 40, idx='FamF')]
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm(rows)
                # top-3 (a,b,c) + sondas FamC/FamD (A y B ya calientes por
                # top; _WARM_FAM=2 acota — FamE/FamF quedan para otro collect)
                self.assertEqual(m.call_count, 3 + 2)
                fam_ihs = {c.args[2]['infoHash'] for c in m.call_args_list[3:]}
                self.assertEqual(fam_ihs, {'d' * 40, 'e' * 40})
        finally:
            undo()

    def test_warm_familia_ya_medida_no_sonda(self):
        """Familia con evidencia fresca en _IDX_V: no se gasta engine en
        re-sondearla — su _idx_factor ya corrige el ranking."""
        from tests import cfg_swap
        now = S._st.CLOCK.time()
        S._IDX_V['FamA'] = [0, 2, now]              # medida y muerta hace nada
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            rows = [self._tor('a' * 40, idx='FamA'), self._tor('b' * 40, idx='FamB'),
                    self._tor('c' * 40, idx='FamC'), self._tor('d' * 40, idx='FamA')]
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm(rows)
                self.assertEqual(m.call_count, 3)   # solo el top — FamA no se re-sondea
        finally:
            undo()

    def test_warm_familia_rep_muerto_prueba_siguiente(self):
        """Rep de familia muerto no bloquea la sonda: se intenta con el
        siguiente ih de la misma familia."""
        from tests import cfg_swap
        S._ENG_DEAD['a' * 40] = S._st.CLOCK.time()
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            rows = [self._tor('a' * 40, idx='FamA'), self._tor('b' * 40, idx='FamA')]
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm(rows)
                m.assert_called_once()
                self.assertEqual(m.call_args.args[2]['infoHash'], 'b' * 40)
        finally:
            undo()

    def test_warm_familia_sonda_en_vuelo_dedup(self):
        """La sonda tarda ~80s en dictaminar: un segundo collect en ráfaga no
        re-sondea la misma familia con otro ih (dedup _FAM_PEND)."""
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            rows1 = [self._tor('a' * 40, idx='FamA'), self._tor('b' * 40, idx='FamB'),
                     self._tor('c' * 40, idx='FamC'), self._tor('d' * 40, idx='FamD')]
            rows2 = [self._tor('e' * 40, idx='FamD'), self._tor('f' * 40, idx='FamD'),
                     self._tor('g' * 40, idx='FamE')]
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm(rows1)
                self.assertEqual(m.call_count, 4)        # 3 top + 1 sonda FamD
                self.assertIn('FamD', S._FAM_PEND)
                S._engine_warm(rows2)
                # 2ª llamada: top-3 nuevos sí; FamD no — sonda aún en vuelo
                self.assertEqual(m.call_count, 4 + 3)
        finally:
            undo()

    def test_warm_fam_cap_cota(self):
        """Las sondas familiares están acotadas por _WARM_FAM — un listado con
        muchas familias no dispara engines ilimitados."""
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            rows = [self._tor(f'{i:040d}', idx=f'Fam{i}') for i in range(10)]
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm(rows)
                self.assertEqual(m.call_count, 3 + S._WARM_FAM)
        finally:
            undo()

    def test_warm_fam_false_solo_top(self):
        """Collects internos (maratón _pre) llaman con fam=False: el top
        calienta pero NO se lanzan sondas familiares — cada engine creado
        anuncia a ~11 trackers cada 30s y la presión reincide la sordera."""
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            rows = [self._tor('a' * 40, idx='FamA'), self._tor('b' * 40, idx='FamB'),
                    self._tor('c' * 40, idx='FamC'), self._tor('d' * 40, idx='FamD')]
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm(rows, fam=False)
                self.assertEqual(m.call_count, 3)          # solo top-3
            self.assertFalse(S._FAM_PEND)                  # ninguna sonda en vuelo
        finally:
            undo()

    def test_warm_fam_cap_pendientes(self):
        """Con >=_WARM_PEND_CAP engines en vuelo las sondas familiares se
        saltan — autolimitación cuando el engine ya está creando swarms."""
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            for i in range(S._WARM_PEND_CAP):
                S._WARM_PEND.add((f'{i:040x}', 0))        # simula warms en curso
            rows = [self._tor('a' * 40, idx='FamA'), self._tor('b' * 40, idx='FamB'),
                    self._tor('c' * 40, idx='FamC'), self._tor('d' * 40, idx='FamD')]
            with mock.patch.object(S._POOL_WARM, 'submit') as m:
                S._engine_warm(rows)
                self.assertEqual(m.call_count, 3)          # top sí, sondas no
            self.assertFalse(S._FAM_PEND)
        finally:
            undo()

    def test_next_ep_precollect_sin_cascada(self):
        """Maratón: E -> pre-collect de E+1..E+DEPTH con _pre=True (no
        encadena otra ventana); dedup 15min por sid; solo series tt*."""
        from tests import cfg_swap
        S._NEXT_C.clear()
        seen = []
        _, undo = cfg_swap(engine_url='http://eng:8080')
        try:
            with mock.patch.object(S._POOL_BG, 'submit') as m, \
                    mock.patch.object(S, 'handle_stream',
                                      side_effect=lambda *a, **k: seen.append((a, k))):
                S._next_ep_warm('series', 'tt1:2:3', False)
                S._next_ep_warm('series', 'tt1:2:3', False)     # dedup
                self.assertEqual(m.call_count, S._NEXT_DEPTH)
                sids = [c.args[1] for c in m.call_args_list]
                self.assertEqual(sids, [f'tt1:2:{3 + d}' for d in range(1, S._NEXT_DEPTH + 1)])
                self.assertTrue(all(c.args[0] is S._next_ep_one for c in m.call_args_list))
                m.call_args_list[0].args[0](sids[0])             # ejecuta E+1
                self.assertEqual(seen, [(('series', 'tt1:2:4'),
                                         {'_pre': True})])
                S._next_ep_warm('series', 'tt1:2:3', True)       # pre: off
                S._next_ep_warm('movie', 'tt1:2:3', False)       # solo series
                self.assertEqual(m.call_count, S._NEXT_DEPTH)
        finally:
            S._NEXT_C.clear()
            undo()


class TestEngineVerdict(unittest.TestCase):
    """STR-008: veredicto engine por stats.json — torrent que el engine no
    consigue servir (swarm débil/wire muerto) se degrada aunque el indexer
    jure seeds. Caso real: batch con 186 seeds reportados y 59KB/s."""
    IH = 'a' * 40

    def setUp(self):
        self._d, self._a = dict(S._ENG_DEAD), dict(S._ENG_ALIVE)
        self._i, self._v = dict(S._IH_IDX), dict(S._IDX_V)
        self._cc, self._cp = dict(S._CTRL_C), dict(S._CTRL_PEND)
        S._ENG_DEAD.clear(); S._ENG_ALIVE.clear()
        S._IH_IDX.clear(); S._IDX_V.clear()
        S._CTRL_C.clear(); S._CTRL_PEND.clear()

    def tearDown(self):
        S._ENG_DEAD.clear(); S._ENG_DEAD.update(self._d)
        S._ENG_ALIVE.clear(); S._ENG_ALIVE.update(self._a)
        S._IH_IDX.clear(); S._IH_IDX.update(self._i)
        S._IDX_V.clear(); S._IDX_V.update(self._v)
        S._CTRL_C.clear(); S._CTRL_C.update(self._cc)
        S._CTRL_PEND.clear(); S._CTRL_PEND.update(self._cp)

    def _check(self, *samples, ctl=True):
        with mock.patch.object(S, '_timer',
                               side_effect=lambda d, f, *a: f(*a)), \
                mock.patch.object(S, '_eng_stats', side_effect=list(samples)), \
                mock.patch.object(S, '_eng_control_alive', return_value=ctl):
            S._eng_stats_check('http://eng:8080', self.IH, 0)

    def test_dead_no_viable(self):
        now = time.time()
        ih = {'infoHash': self.IH}
        S._ENG_DEAD[self.IH] = now
        self.assertFalse(S._viable_stream(ih, 500))          # seeds no rescata
        self.assertTrue(S._viable_stream({'infoHash': 'b' * 40}, 500))
        self.assertTrue(S._viable_stream({'url': 'http://x'}, 0))
        S._ENG_DEAD[self.IH] = now - 1801                    # veredicto caduco
        self.assertTrue(S._viable_stream(ih, 500))

    def test_dead_normaliza_case(self):
        S._ENG_DEAD[self.IH] = time.time()
        self.assertTrue(S._eng_dead(self.IH.upper()))

    def test_check_muerto_dos_muestras(self):
        """tries>=10 + ~0 bytes en 20s -> DEAD aunque conecte 1-2 peers."""
        self._check((1, 49, 59_000, 13_000_000, 4, 286),     # conns1 ~59KB/s
                    (1, 60, 61_000, 14_000_000, 5, 286))     # +1MB/20s
        self.assertIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)

    def test_check_sordo_muerto(self):
        """Anunció a sus trackers y ninguno devolvió peers (sordo / swarm
        vacío — caso real: 25 trackers, req>=4, found=0) -> DEAD aunque
        tries==0, SOLO si el control BBB confirma que el engine oye
        trackers. Control sordo = sordera global -> inconcluso (falso
        positivo masivo real: marcó DEAD hasta swarms de 500 seeds sanos).
        Peers encontrados pero sin marcar aún = inconcluso igualmente."""
        self._check((0, 0, 0, 0, 4, 0), (0, 0, 0, 0, 5, 0))      # ctl vivo
        self.assertIn(self.IH, S._ENG_DEAD)
        S._ENG_DEAD.clear()
        self._check((0, 0, 0, 0, 4, 0), (0, 0, 0, 0, 5, 0), ctl=False)
        self.assertNotIn(self.IH, S._ENG_DEAD)                  # global: fuera
        self._check((0, 2, 0, 0, 4, 57), (0, 4, 0, 0, 5, 57))  # found, sin dial
        self.assertNotIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)

    def test_check_vivo_primera_muestra(self):
        """speed>=200K en cualquier muestra -> ALIVE y limpia DEAD."""
        S._ENG_DEAD[self.IH] = time.time()
        with mock.patch.object(S, '_timer',
                               side_effect=lambda d, f, *a: f(*a)), \
                mock.patch.object(S, '_eng_stats',
                                  side_effect=[(7, 30, 4_000_000,
                                                5_000_000, 4, 300)]) as m:
            S._eng_stats_check('http://eng:8080', self.IH, 0)
        m.assert_called_once()                               # no hace falta 2ª
        self.assertIn(self.IH, S._ENG_ALIVE)
        self.assertNotIn(self.IH, S._ENG_DEAD)

    def test_check_conns_sin_speed_muere(self):
        """conns>2 pero velocidad <200KB/s sostenida -> ya no es ALIVE: un
        swarm 'conectado' que no baja (caso real — coronó con 🚀 0.0 MB/s)
        es funcionalmente muerto; con tries>=10 y delta<4MB/20s -> DEAD."""
        self._check((5, 20, 50_000, 1_000_000, 4, 30),       # 5 conns, 50KB/s
                    (5, 25, 60_000, 1_500_000, 5, 30))       # sigue sin bajar
        self.assertIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)

    def test_check_vivo_segunda_muestra(self):
        self._check((0, 5, 0, 0, 1, 0),                      # arrancando
                    (9, 30, 900_000, 3_000_000, 4, 200))     # despegó
        self.assertIn(self.IH, S._ENG_ALIVE)
        self.assertNotIn(self.IH, S._ENG_DEAD)

    def test_check_inconcluso_sin_marca(self):
        """tries<10 y sin anuncio completado -> inconcluso; stats ausente
        con proceso caído igual (se reevalúa en el siguiente warm)."""
        self._check((0, 3, 0, 0, 0, 0), (0, 8, 0, 0, 0, 0))
        self.assertNotIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)
        self._check(None, None)                              # proceso caído
        self.assertNotIn(self.IH, S._ENG_DEAD)

    def test_check_dropped_inconcluso(self):
        """Stats evictadas NO son firma de ih muerto: cuando el engine se
        ensordece global evicta TODO (falso positivo masivo real — marcó
        DEAD hasta swarms de 500 seeds sanos). Ausente = inconcluso; la
        sordera global la caza el watchdog, no el veredicto por-hash."""
        self._check(None, None)
        self.assertNotIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)

    def test_check_primera_muestra_ausente_inconcluso(self):
        """s1 ausente (stats caídas a +20s) + s2 con tries>=10 o firma sorda:
        sin baseline no hay delta medido — stats ausente = inconcluso. Antes
        delta=0 condenaba sin medir un byte (falso positivo real: el engine
        reinicia o evicta el torrent entre las dos muestras y el ih sano
        quedaba 30min fuera + penalizaba a su familia indexer)."""
        self._check(None, (1, 15, 0, 0, 5, 300))             # s2: tries>=10
        self.assertNotIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)
        self._check(None, (0, 0, 0, 0, 5, 0))                # s2: sordo puro
        self.assertNotIn(self.IH, S._ENG_DEAD)

    def test_check_delta_negativo_inconcluso(self):
        """downloaded decrece entre muestras = el engine recreó el torrent
        (contadores a cero): la ventana no es medible -> inconcluso, no DEAD
        aunque tries>=10 y el delta sea <4MB."""
        self._check((1, 15, 0, 5_000_000, 4, 30),            # 5MB bajados
                    (1, 16, 0, 1_000, 5, 30))                # reset -> 1KB
        self.assertNotIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)

    def test_check_delta_vivo_no_muere(self):
        """conns<=2 pero moviendo >=4MB/20s -> inconcluso, nunca DEAD."""
        self._check((2, 20, 150_000, 1_000_000, 4, 30),
                    (2, 25, 160_000, 6_000_000, 5, 30))      # +5MB/20s
        self.assertNotIn(self.IH, S._ENG_DEAD)
        self.assertNotIn(self.IH, S._ENG_ALIVE)

    def test_check_file_completo_alive(self):
        """File ~completo + swarm parado -> ALIVE: se sirve desde disco;
        delta≈0 ya no es firma de muerte para ese ih (caso real: ih con
        el episodio entero cacheado tras una sesión anterior)."""
        self._check((1, 20, 0, 601_000_000, 4, 50, 489_823_514, 489_823_514),
                    (1, 20, 0, 601_000_000, 4, 50, 489_823_514, 489_823_514))
        self.assertIn(self.IH, S._ENG_ALIVE)
        self.assertNotIn(self.IH, S._ENG_DEAD)

    def test_control_cache_ttl(self):
        """_eng_control_alive cachea por engine_url: dentro de _CTRL_TTL no
        re-sondea; pasada la ventana sí. El estado sordo/oyente del engine
        es global — una respuesta vale para todos los ihs."""
        eng = 'http://eng:8080'
        with mock.patch.object(S, '_eng_control_probe',
                               return_value=True) as p:
            self.assertTrue(S._eng_control_alive(eng))
            self.assertTrue(S._eng_control_alive(eng))
            p.assert_called_once()                       # 2ª = cache
        S._CTRL_C[eng] = (time.time() - S._CTRL_TTL - 1, True)  # caducado
        with mock.patch.object(S, '_eng_control_probe',
                               return_value=False) as p:
            self.assertFalse(S._eng_control_alive(eng))
            p.assert_called_once()                       # re-sondeó

    def test_control_dedup_en_vuelo(self):
        """Dos veredictos sordos concurrentes comparten UNA sonda BBB —
        antes cada uno creaba un engine efímero +15s y la avalancha de
        announces retroalimentaba la sordera medida."""
        eng = 'http://eng:8080'
        calls = []
        def slow(_engine):
            calls.append(1)
            time.sleep(0.5)
            return True
        res = []
        t = threading.Thread(
            target=lambda: res.append(S._eng_control_alive(eng)))
        with mock.patch.object(S, '_eng_control_probe', side_effect=slow):
            t.start()
            for _ in range(200):             # espera a que el 1º esté en probe
                if calls:
                    break
                time.sleep(0.01)
            self.assertTrue(calls)          # si no, el test sería inválido
            self.assertTrue(S._eng_control_alive(eng))   # se suma y hereda
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(calls, [1])         # una sola sonda para ambos
        self.assertEqual(res, [True])

    def test_stats_none_si_no_dict(self):
        class _R:
            def json(self): return None                      # 'null' evictado
        class _Sess:
            def get(self, u, timeout=0): return _R()
        with mock.patch.object(S, '_session', return_value=_Sess()):
            self.assertIsNone(S._eng_stats('http://eng:8080', self.IH, 0))
        with mock.patch.object(S, '_session', side_effect=OSError):
            self.assertIsNone(S._eng_stats('http://eng:8080', self.IH, 0))

    def test_prune_acota(self):
        for i in range(2100):
            S._ENG_DEAD[f'{i:040x}'] = float(i)
            S._ENG_ALIVE[f'{i:040x}'] = float(i)
        S._eng_prune()
        self.assertLessEqual(len(S._ENG_DEAD), 1050)
        self.assertLessEqual(len(S._ENG_ALIVE), 1050)
        self.assertIn(f'{2099:040x}', S._ENG_DEAD)           # conserva reciente

    def _tor_row(self, ih):
        return {'infoHash': ih, 'name': 'n', 'title': 'F.1080p.WEB-DL 300seeds'}

    def test_gone_filtra_veredicto_vivo(self):
        """Veredicto DEAD vigente -> el stream sale de la lista del todo:
        el pin LAST USED del cliente recorona el último pick si la card
        sigue servida (caso real: batch 918 tries/0 conns repick cada ep).
        Sin veredicto el ih sigue servido (degradado a lo sumo)."""
        dead = (1, 49, 59_000, 13_000_000, 4, 286)
        dead2 = (1, 60, 61_000, 14_000_000, 5, 286)
        rows = [self._tor_row(self.IH), {'url': 'http://a', 'name': 'ok',
                                         'title': 'G.1080p 50seeds'}]
        self.assertEqual(len(S._rows_out(rows)), 2)          # sin veredicto: 2
        self._check(dead, dead2)                             # veredicto DEAD
        self.assertTrue(S._eng_dead_gone(self.IH))
        out = S._rows_out(rows)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['name'], 'ok')

    def test_gone_expira_con_ttl_y_alive_limpia(self):
        """El filtro vive con el veredicto (TTL 30min) y un ALIVE lo limpia:
        un ih que revuelve no queda condenado para siempre."""
        S._ENG_DEAD[self.IH] = time.time() - 1801            # veredicto caduco
        self.assertFalse(S._eng_dead_gone(self.IH))          # TTL manda
        S._ENG_DEAD[self.IH] = time.time()
        self.assertTrue(S._eng_dead_gone(self.IH))
        self._check((7, 30, 4_000_000, 5_000_000, 4, 300))   # ALIVE 1ª muestra
        self.assertNotIn(self.IH, S._ENG_DEAD)
        self.assertFalse(S._eng_dead_gone(self.IH))

    def test_veredicto_invalida_memo_pipe(self):
        """Un veredicto nuevo entra en la firma del pipeline — sin él el memo
        _OUT_C serviría el ih muerto hasta el próximo collect."""
        s1 = S._pipe_sig()
        S._ENG_DEAD[self.IH] = time.time()
        self.assertNotEqual(s1, S._pipe_sig())

    def _r(self, ih, indexer_txt, seeds):
        return S.norm_stream({'name': 'n', 'infoHash': ih,
                              'title': f'F.1080p.WEB-DL ⚙️ {indexer_txt} {seeds}seeds'},
                             't')

    def test_idx_factor_familia_muerta_penaliza(self):
        """Los verdicts DEAD de un indexer penalizan los seeds declarados de
        TODA su familia (prior aprendido: Rutracker jura 300 -> engine 45KB/s)
        — el ih ni siquiera necesita haberse calentado todavía."""
        rutracker, nyaa = self._r(self.IH, 'Rutracker', 300), \
            self._r('b' * 40, 'NyaaSi', 150)
        rows = [rutracker, nyaa]
        out = S._rows_out(rows)
        self.assertEqual(out[0]['infoHash'], self.IH)          # 300 > 150: corona
        idx = rutracker[5]['indexer']
        self.assertEqual(S._idx_factor(idx), 1.0)              # sin evidencia
        S._IH_IDX[self.IH] = idx
        S._idx_verdict(self.IH, False)
        S._idx_verdict(self.IH, False)
        self.assertLess(S._idx_factor(idx), 0.5)               # 1/3 ≈ 0.33
        out = S._rows_out(rows)
        self.assertEqual(out[0]['infoHash'], 'b' * 40)         # 300*0.33 < 150
        # evidencia empatada o caduca: sin penalización
        S._idx_verdict(self.IH, True); S._idx_verdict(self.IH, True)
        self.assertEqual(S._idx_factor(idx), 1.0)
        S._IDX_V[idx][2] = time.time() - S._IDX_TTL - 1
        self.assertEqual(S._idx_factor(idx), 1.0)

    def test_alive_bonus_corona(self):
        """ih con veredicto ALIVE probado corona sobre 'seeds' declarados
        mayores sin probar — el indexer miente, stats.json no."""
        rutracker, nyaa = self._r(self.IH, 'Rutracker', 300), \
            self._r('b' * 40, 'NyaaSi', 150)
        S._ENG_ALIVE['b' * 40] = time.time()
        out = S._rows_out([rutracker, nyaa])
        self.assertEqual(out[0]['infoHash'], 'b' * 40)
        S._ENG_ALIVE['b' * 40] = time.time() - 1801            # veredicto caduco
        out = S._rows_out([rutracker, nyaa])
        self.assertEqual(out[0]['infoHash'], self.IH)

    def test_alive_speed_pesa_y_aparece_en_patron(self):
        """La velocidad medida pesa (bonus proporcional a los B/s del
        veredicto) y se hornea en el patrón: '🚀 X MB/s'. Caduca ->
        desaparece la marca y baja el ih."""
        slow = self._r(self.IH, 'Rutracker', 300)
        fast = self._r('b' * 40, 'NyaaSi', 50)
        S._ENG_ALIVE['b' * 40] = (time.time(), 3_800_000)       # 3.8MB/s medidos
        out = S._rows_out([slow, fast])
        self.assertEqual(out[0]['infoHash'], 'b' * 40)
        self.assertIn('🚀 3.8 MB/s', out[0]['title'])
        self.assertNotIn('🚀', out[1]['title'])
        S._ENG_ALIVE['b' * 40] = (time.time() - 1801, 3_800_000)  # caduco
        out = S._rows_out([slow, fast])
        self.assertEqual(out[0]['infoHash'], self.IH)
        self.assertNotIn('🚀', out[1]['title'])

    def test_media_url_inyecta_dht(self):
        """tr=dht:<ih> siempre — canal DHT de respaldo (los engines por URL
        no lo traen de serie); .local fuera (irresoluble, announce eterno);
        tope _ENG_MAX_TRS trackers (re-anuncian cada 30s + DNS por fuente
        — la tormenta acumulada reincide la sordera global del engine)."""
        s = {'infoHash': self.IH, 'fileIdx': 1,
             'sources': (['tracker:udp://retracker.local/announce']
                         + ['tracker:udp://t%d.example/announce' % i
                            for i in range(12)])}
        u = S._engine_media_url('http://eng:8080', s)
        self.assertIn(f'{self.IH}/1?tr=dht%3A{self.IH}', u)
        self.assertNotIn('retracker.local', u)
        self.assertEqual(u.count('tr=tracker%3A'), S._ENG_MAX_TRS)
        s2 = {'infoHash': self.IH, 'fileIdx': 0, 'sources': []}
        self.assertEqual(S._engine_media_url('http://eng:8080', s2),
                         f'http://eng:8080/{self.IH}/0?tr=dht%3A{self.IH}')

    def test_warm_encola_check(self):
        """_engine_warm_one, tras el warm, encola el veredicto en ~20s."""
        class _Raw:
            def read(self, n, decode_content=False): return b'x'
        class _R:
            raw = _Raw()
            def close(self): pass
        class _Sess:
            def get(self, u, headers=None, timeout=0, stream=False): return _R()
        s = {'infoHash': self.IH, 'fileIdx': 2, 'sources': []}
        with mock.patch.object(S, '_session', return_value=_Sess()), \
                mock.patch.object(S._POOL_WARM, 'submit') as m:
            S._engine_warm_one('http://eng:8080', s)
        m.assert_called_once()
        fn, eng, ih, fi = m.call_args.args
        self.assertIs(fn, S._eng_stats_check)
        self.assertEqual((eng, ih, fi), ('http://eng:8080', self.IH, 2))


class TestTranscodeMarks(unittest.TestCase):
    """STR-007: audio hostil -> HLS transcodificado del engine (/hlsv2)."""

    def test_tier_transcode_entre_viable_y_muerto(self):
        from tests import cfg_swap
        def mk(n, t, sd, ih):
            return ({'name': n, 'title': t, 'infoHash': ih},
                    '1080P', sd, 1.0, 0, {'es': False}, 's')
        rows = [mk('aac', 'AAC', 20, 'a' * 40),
                mk('dd', 'DD+', 500, 'b' * 40),          # hostil vivo -> tier1
                mk('dead', 'AAC', 3, 'c' * 40)]          # vivo? no -> tier2
        _, undo = cfg_swap(engine_url='http://eng:8080',
                           public_base='https://x', stream_sort=['seeds'])
        try:
            names = [s['name'] for s in S._rows_out(rows)]
            self.assertEqual(names, ['aac', 'dd', 'dead'])
        finally:
            undo()

    def test_hostil_muerto_sigue_tier2(self):
        """DD+ con 3 seeds: transcode no salva un swarm muerto."""
        from tests import cfg_swap
        _, undo = cfg_swap(engine_url='http://eng:8080',
                           public_base='https://x')
        try:
            s = {'infoHash': 'a' * 40, 'title': 'DD+'}
            self.assertEqual(S._rank_tier(s, 3, 0), 2)
            self.assertEqual(S._rank_tier(s, 500, 0), 1)
        finally:
            undo()

    def test_marks_reescribe_url_y_no_muta_cache(self):
        from tests import cfg_swap
        orig = {'name': 't', 'title': 'DD+', 'infoHash': 'a' * 40,
                'fileIdx': 3, 'sources': ['tracker:udp://t:1/a', 'peer:x'],
                'behaviorHints': {'bingeGroup': 'g1', 'notWebReady': True}}
        _, undo = cfg_swap(engine_url='http://eng:8080',
                           public_base='https://x')
        try:
            out = [orig]
            S._transcode_marks(out)
            s2 = out[0]
            self.assertEqual(s2['infoHash'], 'a' * 40)   # torrent intacto:
            self.assertIn('sources', s2)                 # el player prefiere url
            self.assertEqual(s2['behaviorHints'].get('bingeGroup'), 'g1')
            self.assertNotIn('notWebReady', s2['behaviorHints'])  # h264+AAC sí es web
            self.assertIn('/hlsv2/t/master.m3u8?mediaURL=', s2['url'])
            self.assertTrue(s2['url'].startswith('https://x/'))
            self.assertIn('tr%3Dtracker%253A', s2['url'])   # tr doble-encodeado
            self.assertIn('TC', s2['name'])
            self.assertEqual(orig.get('infoHash'), 'a' * 40)  # fila cache intacta
            self.assertNotIn('url', orig)
        finally:
            undo()

    def test_marks_off_sin_engine(self):
        s = {'infoHash': 'a' * 40, 'title': 'DD+', 'name': 'x'}
        S._transcode_marks([s])                          # engine_url vacío
        self.assertNotIn('url', s)

    def test_marks_multi_solo_con_knob(self):
        """engine_transcode_multi: dual/multi-audio también por HLS —
        el player expone el selector de pistas (STR-007b)."""
        from tests import cfg_swap
        base = {'name': 'x 🔊 Dual', 'title': 'AAC', 'infoHash': 'a' * 40}
        _, undo = cfg_swap(engine_url='http://eng:8080',
                           public_base='https://x',
                           engine_transcode_multi=False)
        try:
            out = [dict(base)]
            S._transcode_marks(out)
            self.assertNotIn('url', out[0])              # knob off: no toca
        finally:
            undo()
        _, undo = cfg_swap(engine_url='http://eng:8080',
                           public_base='https://x',
                           engine_transcode_multi=True)
        try:
            out = [dict(base)]
            S._transcode_marks(out)
            self.assertIn('/hlsv2/', out[0]['url'])
            self.assertEqual(out[0]['infoHash'], 'a' * 40)
        finally:
            undo()

# stremio-proxy — notas de proyecto

Proxy unificador de addons Stremio en `http://127.0.0.1:9700` (Windows: autostart
vía `Conflux.lnk` -> `start-conflux.bat` -> `.venv\Scripts\pythonw.exe proxy.py`;
en Linux iba como systemd user `stremio-proxy`).

## Comandos

```bash
python3 -m unittest discover -s tests -t .  # ~1650 tests (~60s): unit+integration+security+contract+property+resilience+regression+performance+e2e
python3 -m unittest discover -s tests/unit -t .       # solo unit (~5s)
scripts/test-docker.sh [args unittest]      # suite en la imagen docker (host sin venv/orjson);
                                             # instala freezegun+schemathesis en contenedor --rm
scripts/stress_seeds.py --seeds N           # suite barajada por seed (expone orden→flakes)
conflux.exe doctor [--json]                 # diagnóstico: config/puerto/addon/authkey/breakers
conflux.exe status                          # resumen: versión, fuentes degradadas, breakers
python3 scripts/test_times.py [N] [dir] [--all]      # timer+memoria+outcome por test, p50/p95/p99,
                                                     # agregado por paquete; --mem ranking memoria
python3 scripts/test_times.py --save base.json       # baseline; --compare base.json = regresiones
                                                     # (normaliza por factor de carga de la maquina)
python3 scripts/test_times.py --jobs 9               # paralelo por paquete (~10s wall vs 22s serial);
                                                     # guarda/compara baseline en el mismo modo
python3 scripts/test_times.py --nomem                # sin tracemalloc (~40% mas rapido)
python3 scripts/test_times.py --junit rep.xml        # JUnit XML (CI: trends, anotacion de fallos)
python3 scripts/test_times.py --history h.jsonl      # 1 fila/corrida (git+percentiles+per_test)
                                                     # + drift vs corrida anterior
# HYP_EXAMPLES=200 python3 -m unittest discover -s tests/property -t .  # property exhaustivo
# schemathesis e2e: tests/e2e/test_server_e2e.py::test_schemathesis_no_5xx fuzzea
#   docs/openapi.yaml (GETs; POST excluidos — mutan estado). SCHEM_TIME=30 para
#   mas casos. skip si schemathesis no esta instalado (requirements-dev.txt)
# freezegun: congelar tiempo en tests de cooldown/TTL (net._fails, TH._SEED._TTL)
# CONFLUX_LOG=<path>: fichero de log alternativo — tests usan tests/.test-conflux.log
#   (el handler de test compartiría conflux.log con el proxy real -> WinError 32)
coverage run -m unittest discover -s tests -t . && python3 scripts/cov_gate.py [80]
# cov_gate: CADA archivo src/ >= umbral (no media) — actual ~96% total
python3 scripts/mutation.py <modulo.py> [tests.py] [--max N] [--timeout S]
# mutation local Windows-safe (mutmut 3.x no va en Windows; en CI/Linux mutmut
# run sigue valiendo). Operadores: cmp/binop/boolop/not/const/return. Kill-rate
# real: cada mutante corre los tests enfocados (mapa FOCUS en el script)
scripts/check.sh                            # linters + suite + smoke endpoints + fuentes
python3 -m mypy                             # type-check (config en pyproject)
# CI: .github/workflows/ci.yml — lint + suites herméticas + coverage>=80
# (e2e se salta en CI: CI=true; verifica upstreams reales, o CONFLUX_E2E_LIVE=1)
# config.admin_token != '' -> /admin,/configure,POST /reload,/configure exigen
# ?token= o header X-Admin-Token (compare_digest; vacío = abierto, loopback)
# requirements.txt = lock con hashes (pip-compile desde requirements.in)
# escrituras de ficheros de estado SIEMPRE via _atomic_json (tmp+rename):
# config.json, .manifests-cache.json — un corte a mitad de write no corrompe
# binario frozen (PyInstaller, tag v* -> conflux.exe/conflux-linux/conflux-macos):
# self-install — se copia al dir de datos de la plataforma
# (%LOCALAPPDATA%\Conflux | ~/Library/Application Support/Conflux |
# ${XDG_DATA_HOME:-~/.local/share}/conflux), autostart por SO (Run key HKCU /
# LaunchAgent site.conflux.plist / systemd user unit con fallback XDG
# autostart), pidfile conflux.pid, registra addon en Stremio tras /health
# (marca addon.ok); `conflux uninstall|install|addon|serve`
# (conflux/app/install.py + conflux/infra/stremio.py)
# CI: matrix py3.11-3.13 + pip-audit + detect-secrets + SBOM + docker build
# e2e es VCR: replay de tests/fixtures/e2e_responses.json.gz (395 urls).
# Regenerar tras tocar routing: python3 scripts/record_e2e.py && gzip -9kf
# Live real: CONFLUX_E2E_LIVE=1 python3 -m unittest tests.e2e.test_server_e2e
# restart Windows: matar por cmdline y relanzar (ver R7 — nunca por nombre de proc)
#   Stop-Process pythonw con CommandLine like '*proxy.py*'; luego start-conflux.bat
systemctl --user restart stremio-proxy      # Linux: tras editar src/conflux/
./scripts/env_backup.sh                    # snapshot config*/sources.json → tar.gz
./scripts/setup.sh --env <tar.gz>          # otra máquina: mismo entorno exacto
scripts\setup_win.ps1                      # Windows: venv+deps+autostart (carpeta Inicio)+addon
python scripts/apply_env.py                # .env → config.json+sources.json (idempotente)
# .env (gitignored): DEBRID_*, TORZNAB_*, OPENSUBTITLES_KEY, MDBLIST_KEY,
# M3U_PATH, SOURCES_EXTRA="N|url;N2|url2", PROWLARR=1 (instala y autoconecta torznab)
# modo server (Pi/NAS/VPS): bind_host cfg | CONFLUX_BIND env -> interfaz de
#   escucha (imagen Docker: 0.0.0.0); public_base cfg | CONFLUX_BASE env ->
#   URL externa de las urls emitidas /r/,/dp/,/nzb/,/s/,/en/,/sab/ (sin ella
#   salen con 127.0.0.1 y el cliente remoto las resuelve contra SU loopback)
# CONFLUX_STATE env -> dir de estado durable (compose: /app/state montado a
#   ./state). Ahí van TODOS los .json que escribe la app (.manifests/.served/
#   url-iptv-poster-health, epg/seed/metrics/update). Sin env = _ROOT (efímero
#   en docker: cada rebuild borraba veredictos y el ewma de contribución).

## Estructura (src-layout estándar PyPA)

Repo (raíz del checkout — en Windows `C:\Users\alex0\conflux`):

- `src/conflux/`     paquete por capas (imports absolutos `from conflux.* import`)
- `proxy.py`         entry + fachada compat (inserta src/ en sys.path)
- `tests/`           unit/ integration/ security/ e2e/ + `fixtures/` (datos reales)
- `scripts/`         check.sh, setup.sh (--env restaura backup), setup_win.ps1 (Windows), apply_env.py (.env→config), install_addon.py, env_backup.sh, record_e2e.py, stremio-proxy.service, soak.py (carga sostenida acotada, `--light` cortés; fuga = reposo-vs-reposo PrivateMemorySize64, no pico), playback_check.py (infoHash→stremio-server :11470→bytes vídeo), ui_playback_check.py (Playwright→web.stremio.com real: instala addon → stream → `<video>` avanzando; requiere `pip install playwright && playwright install chromium` + runtime en :11470), ui_e2e_check.py (cobertura UI completa: install → TODOS los 36 catálogos → extras genre/year/skip → click-through meta → prefijos kitsu/yt_id/tmdb/mx/onepace/dsx/mf/dlstreams → búsqueda → playback movie+serie+anime → IPTV → biblioteca/lastvids → uninstall/reinstall; `UI_E2E_QUICK=1` solo 5 catálogos-tipo; capturas numeradas en `%TEMP%\conflux_ui_shots\` para revisión visual; cards=`a[class*="meta-item-link"]` ruta `#/detail/`; goto entre hash-routes necesita `about:blank` o el DOM queda obsoleto; esperar a que desaparezca "addons are still loading" antes de contar stream-cards — las externas (WatchHub) salen al instante; addon se llama "Streams Unificados" — tomar `name` del manifest; IPTV https-only por mixed-content; la decodificación IPTV se verifica con ffmpeg (imageio-ffmpeg, requirements-dev) — mismo motor que libmpv del desktop, el browser solo sirve para códecs web-safe), install_soak_task.ps1 (soak diario en Task Scheduler — multi-hora en la máquina de producción), upgrade_check.py (upgrade REAL wheel v_old→v_new en venv temporal: config.json+manifests-cache preservados, admin_token idéntico tras pip --upgrade; los .ps1 del repo DEBEN guardarse UTF-8 **con BOM** — sin él PS 5.1 lee ANSI y un '—' (0x94) se convierte en comilla que rompe el parser)
- `docs/`            openapi.yaml
- `pyproject.toml`   metadata PEP 621 + deps + config herramientas
- `requirements.in`/`requirements.txt`  deps directas → lock con hashes (pip-compile)
- `requirements-dev.txt`               herramientas dev pinned (coverage/mypy/hypothesis/mutmut)
- `.github/workflows/`  ci.yml (matrix SO×py: lint+tests+sbom+security+docker) / codeql.yml / scorecard.yml / release.yml (attestación+gh-release al taguear v*)
- `.github/dependabot.yml`  updates semanales pip+actions · `.pre-commit-config.yaml`  hooks ruff/mypy

- `tests/unit/`        un archivo por módulo (fixtures reales, mocks locales)
- `tests/integration/` flujos multi-módulo con `patch_fetch` global
- `tests/security/`    defusedxml/XXE, traversal, redirects, secretos
- `tests/contract/`    forma de payloads contra el protocolo Stremio (R3)
- `tests/property/`    hypothesis: invariantes de parsers sobre entrada generada
- `tests/resilience/`  matriz de upstreams degenerados → payload válido (R5)
- `tests/regression/`  bugs históricos fijados con su contexto
- `tests/performance/` presupuestos de latencia + fan-out concurrente
- `tests/e2e/`         servidor HTTP real en hilo: TODOS los endpoints
  (`test_server_e2e.py` contrato+interfaces; `test_perf_e2e.py` presupuestos
  de latencia por endpoint + concurrencia — mismo boot real, VCR o live)

Sub-paquetes por capa — cada uno solo depende "hacia abajo":

- `conflux/core/`   `state.py` (CFG/cachés/HEALTH/COOLDOWN/pools/log — nunca re-asignar
  nombres compartidos; mutar in situ: `manifests[:] =`, `_M3U.clear()`; solo `cfg.RE_ES`
  se rebindea) + `cfg.py` (config.json + perfiles)
- `conflux/infra/`  adaptadores externos: `net.py` (sesiones+fetch),
  `anilist.py`, `wikidata.py`, `debrid.py`, `torznab.py` (Prowlarr/Jackett, defusedxml),
  `zilean.py` (hashlists DMM self-hosted → streams `behaviorHints.cached`),
  `newznab.py`/`easynews.py` (Usenet), `scrape.py`/`mediafusion.py` (scrapers+provision),
  `epg.py` (XMLTV m3u↔programa), `stremio.py` (API/authKey), `torrent_health.py`
  (veredictos seed persistidos), `updater.py` (auto-update hash+sigstore verificado)
- `conflux/domain/` lógica Stremio: `text.py` (parseo streams, RANK), `sources.py`
  (manifests upstream, res_*, impedancia ids R1), `manifest.py` (contrato: `_UTYPE`/
  `_SYNTH`/`_YR_OPTS`/agrupación), `lists.py` (listas ext + M3U),
  `catalog.py` (routing /catalog), `metafix.py` (_fix_meta*)
- `conflux/app/`    casos de uso: `stream.py` (/stream: _collect* + url-health),
  `meta.py` (/meta race/fallback), `subs.py` (OpenSubtitles), `bg.py` (prefetch+refresher),
  `obs.py` (histórico diario de métricas, persistido), `doctor.py`/`install.py`
  (diagnóstico e instalación del entorno)
  · `_idmap` (sources): mapeo prefijo->imdb SIN TTL (estable; cap 400 vía _cset)
  · `_m3u_metas` (lists): re-parsea solo si cambia el contenido del .m3u
  · `?fi=` de /r/ se sanitiza a int en `_db_resolve` (malformado -> 0)
- `conflux/web/`    `pages.py` (HTML /configure /admin /health) + `server.py`
  (handler H + ROUTES + main()) + `metrics.py` (/metrics Prometheus + /admin/diag)
  + `torzapi.py` (indexer *arr: /torznab/api,
  /newznab/api — auth por torzapi_key|admin_token) + `metrics.py` (/metrics
  Prometheus)

Imports internos absolutos (`from conflux.infra.net import fetch`).
Get-Content conflux.log -Wait -Tail 40  # live; journalctl --user -u stremio-proxy en Linux
curl -s 127.0.0.1:9700/health            # err/usable/streak por fuente
```

**R7 · Windows: reiniciar de verdad — varios pythonw pueden convivir.**
`pythonw proxy.py` no lleva 'conflux' en su CommandLine → los kill por nombre
no lo alcanzan y el proceso viejo sigue en :9700 sirviendo código stale
(los nuevos mueren al bind sin rastro). Matar SIEMPRE por cmdline:
`Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | ? CommandLine -like '*proxy.py*'`
y comprobar el dueño del puerto: `Get-NetTCPConnection -LocalPort 9700 -State Listen`.
Si muere sin log, mirar `bind_fail` en conflux.log.

## Taxonomía de bugs (de los reales encontrados)

**R1 · Impedancia de IDs — parseo semántico, nunca posicional.**
Los ids stremio varían: `tt123:1:2` (S:E), `kitsu:49847:2` (episodio ABSOLUTO),
`mx:digits:slug`, `_onepace1`, `tmdb:550`. Nunca `split(':')[0]` para el prefijo:
los IMDb llevan `tt` pegado a dígitos → usar `_id_prefix()` (letras iniciales).
Episodio absoluto → `:S:E` vía `videos[]` del meta (autoridad upstream). `_resolve_sid`
traduce prefijos no-IMDb → `tt` usando `imdb_id` del meta de la fuente declarada en `_PREFIX_SRC`.

**R2 · El manifest miente — verificar datos, no declaraciones.**
Upstreams declaran catálogos vacíos, metas que dan 404, tipos falsos (anime como
`series`), `extraRequired` que no es requerido, imágenes 404. Samplear endpoints en
vivo; clasificar por contenido (`_ANIME_CAT`); verificar imágenes por HTTP, no por
presencia del campo. `metas:[]` ≠ roto: puede ser upstream muerto, params
requeridos, cuenta necesaria, contenido nuevo real o rate-limit — diagnosticar antes de quitar.
Posters 404 (metahub sin cobertura): `_posters_view` en metafix sustituye a la
salida por el placeholder imgur — sobre COPIA, el caché conserva la url; los
desconocidos se HEAD-verifican async (`_POSTER_BAD/OK/PEND`, misma semántica
que `_URL_BAD`). Las respuestas sintéticas (búsqueda) también pasan por la vista.

**R3 · El manifest es contrato — Stremio filtra en cliente.**
`types`/`idPrefixes`/`resources` se evalúan del lado cliente ANTES de pedir nada:
id no declarado → "No addons were requested" sin tocar el proxy. Declarar
exactamente la unión de prefijos/tipos que sirven los datos reales (auditar metas,
no manifests upstream). Al añadir fuentes con ids propios (`mx:`, `_onepace:`),
añadir su prefijo. **Auditar también los ids de las metas emitidas por catálogo**:
`dsx:`/`mf*` servían meta+streams pero sin prefijo declarado la ficha era
inabrible desde la UI (matching = `id.startsWith(prefix)` — `mf` cubre `mf1941277`).

**R4 · Skip blando ≠ éxito — medir esperado vs real.**
`prefijo/tipo no soportado`, `manifest sin stream` son skips legítimos (salen en
`/health` pero no en `fallos`). Una fuente que SÍ cubre (tipo,prefijo) y aporta 0
de forma sistemática es sospechosa, no "sin contenido". El bug de series
(`tt0903747` como prefijo) fue invisible porque las películas funcionaban:
verificar SIEMPRE un episodio de serie tras tocar routing.

**R5 · Ambiente variable — transitorio ≠ roto.**
Cold-starts (Vercel/workers >10s → `refresh_manifests` reintenta a 20s), cuotas
(`_RE_LIMIT` → cooldown 12h), 429 de imgur a IPs datacenter, consent walls.
Reintentar lo transitorio, disyuntor lo persistente, cachear lo caro.
Los manifests se persisten en `.manifests-cache.json`: al arrancar se sirven
cacheados y se refrescan en background — reinicios casi sin ventana fría
("Load failed" en el cliente suele ser marca de una petición en esa ventana,
se recupera al re-entrar a la vista).

**R6 · Una verdad, N copias — sync explícito + claves completas.**
El manifest va embebido en el descriptor: tras cambiarlo hay que actualizar el
perfil SQLite (`ItemTable key='profile'`, **BLOB UTF-16LE** — escribir TEXT
UTF-8 rompe la app con "Serialization error: expected value at line 1 column 1";
escribir con `json.dumps(prof).encode('utf-16-le')` como bytes) Y la colección remota.
**El remoto manda**: con usuario logueado, `addonCollectionSet` pisa el perfil
local al login — un write solo-local se pierde siempre. Y **matar de verdad**
la app antes de escribir sqlite: `taskkill /IM stremio*.exe /F` (o `flatpak kill`
+ `pgrep` en Linux) hasta 0 procesos, o
la app persiste su estado en memoria al cerrar y sobrescribe la edición.
(`api.strem.io/api/addonCollectionSet` con `authKey` del perfil). Las claves deben
codificar la tupla discriminadora `(fuente, tipo, id)` — el cid es
`s<fuente>_<tipo_upstream>_<id>` porque `tmdb.top` existe como movie Y series.

- `time.time()` (no monotonic) en TODOS los TTLs: los dicts comparten reloj y
  tests siembran tuplas `(epoch, val)` — una mezcla monotonic/epoch haría
  edades negativas gigantes (fresh/stale para siempre). Los persistidos
  (epg fetched) exigen epoch igualmente. Saltos NTP son raros y se
  autocurran por TTL.
- `_cfg_public(cfg)` redacta secretos para log/respuestas (`key|token|secret|
  pass|admin` -> `***`) — usar en todo volcado de CFG, nunca `CFG.copy()` crudo.
- `build_manifest` resetea `_SYNTH/_GRP/_UTYPE/_YR_OPTS/_REQ` bajo `_MF_LOCK`:
  los dicts de routing se reconstruyen por build — quien añada un dict global
  mutable derivado del build debe incluirlo en el reset.
- Caches con clave perfil-sensible: si una key de `/cfg/` o `/p/` cambia el
  resultado, va en la clave del cache (ver collect `dis`) o se
  aplica post-cache sobre copia (rpdb, debrid, stream_langs re-score).
- dicts con crecimiento no acotado prohibidos: `_SESS<=64`, `_fails<=200
  (podados por HOST_CD)`, `_DB_OK<=5000`, `_rtime<=64`, `_URL_*<=2000`,
  `_PROFILES<=32`, `_wd_c<=400`, `_PROFILES_LOCK` para pop+setdefault.
- auth admin: `?token=` NO existe — `X-Admin-Token` (API) o cookie
  `conflux_auth` HttpOnly+SameSite=Strict vía POST /login; el token jamás va
  en URL (historial/Referer/logs).
- SSRF: URLs remotas configurables (`epg_url`, `M3U_URL`) pasan `_public_url`
  (http(s); bloquea link-local/metadata, multicast, reserved — RFC1918/loopback
  OK para Prowlarr/NAS) y los redirects se revalidan (`_ChkRedirect` en epg).
  Torznab es local por diseño — exento.
- secretos: `"env:VAR"` en config.json resuelve del entorno en `load_config`;
  `_CFG_ENV_REF` re-emite la ref en `_save_cfg` (nunca el valor resuelto).
- ranking: `res > cached > _qscore(rip+hdr+codec+audio) > seeds(+500 ES) > size`
  — los campos de `extract_fields` ordenan, no solo decoran; `_lang_rows`
  devuelve 6-tupla `(out,res,seeds,size,cached,qscore)`. Los boosts (ES +500,
  stream_preferred +300) SOLO se aplican si `_viable_stream`: torrent con
  infoHash necesita ≥_MIN_SEEDS (10, medido: <10 = swarm no conectable,
  TTFB>50s) o cached CON debrid configurado (el '☁️' de upstream sin debrid
  no vale); url/http siempre viable. Un torrent inviable se ordena por seeds
  crudos — muere en el fondo, no en el top.
- **Veredicto engine** (`_ENG_DEAD`/`_ENG_ALIVE`, `_eng_stats_check` tras cada
  warm): los seeds del indexer no miden si ESTE engine sirve el swarm — caso
  real: 186 seeds reportados, engine a 38KB/s. Dos muestras a +20s/+40s de
  stats.json: ALIVE si conns>2 o speed≥200KB/s; DEAD si intentó (tries≥10) y
  movió <4MB/20s, o anunció y ningún tracker devolvió peers (sordo). tries<10,
  found>0 sin dial, o stats nulo = inconcluso. DEAD → `_viable_stream` False
  y además FILTRADO de `_rows_out` (degradar no bastaba: el pin 'LAST USED'
  del cliente recorona el último pick si la card sigue servida). Los veredictos
  entran en `_pipe_sig` → el filtro aplica al siguiente request, no al próximo
  collect. `_engine_warm` salta ih muertos (no realimentar descubrimiento).
  TTL 30min (swarms reviven); solo en memoria (reboot de conflux = slate limpio).
  La firma sorda exige `_eng_control_alive` (BBB probe): sordera global evicta
  todo → inconcluso, no DEAD en masa. Los veredictos alimentan el orden:
  `_IH_IDX` aprende ih→indexer (`f['indexer']`, del `⚙️ X` upstream) y
  `_IDX_V` agrega alive/dead por familia (TTL 6h); `_idx_factor` =
  min(1,(a+1)/(d+1)) penaliza los seeds declarados de familias que mueren
  (Rutracker "300 seeds"→105KB/s) y `_ENG_ALIVE_BONUS` corona ih probados.
  Ambos entran en `_pipe_sig` → re-score al siguiente request.
  `_engine_warm` no solo calienta el top-N: sonda un representante por
  familia indexer sin evidencia fresca (`_WARM_FAM`=2, `engine_warm_fam`) —
  al abrir una peli/episodio se van evaluando las familias presentes, no
  solo las que toca el usuario. Acotado por presión: cada engine anuncia
  a ~11 trackers cada 30s y la carga sostenida reincide la sordera global
  del engine (~15-20min, observado 2026-11-29) — por eso las sondas NO
  corren en collects internos (`fam=False` cuando `_pre`) y se saltan
  con >=`_WARM_PEND_CAP`=6 engines en vuelo. Y `_next_ep_warm` (maratón)
  pre-colecta una ventana `_NEXT_DEPTH`=3 (E+1..E+3): cada collect corre
  su top-warm (las sondas familiares las hace el request del usuario), así
  los siguientes episodios ya llegan con el top caliente — abrir un ep
  real desplaza la ventana (dedup 15min por sid origen).

## Decisiones vigentes

- **Multi-debrid**: `debrid_providers {nombre: key}` se fusiona con el singular
  `debrid_provider`/`debrid_key` en `_db_cfgs()`; `_db_key(p)` busca la key del
  provider entre todos. `_db_mark_one(p, s)` marca ⚡ con el provider ganador;
  las rutas `/r/<provider>/` y `/dp/<provider>/` llevan el nombre embebido —
  provider desconocido en la ruta -> None/404. `_db_usenet(url)` resuelve
  internamente `_db_key('torbox')` — la key de TorBox puede vivir en
  `debrid_providers` sin ser el provider principal.
- **Regex de stream**: `stream_exclude_regex`/`stream_required_regex` van por
  regex compilada cacheada (`_ex_re`); un patrón inválido se descarta con
  `log_ev('regex_bad')` — nunca rompe el collect. Son ADITIVAS a
  `stream_exclude`/`stream_required` de términos.
- **`source_groups {tipo: [fuentes]}`**: `cfg._eff_disabled_for(tipo)` — tipo
  con grupo solo consulta esas fuentes; sin grupo usa `sources_disabled`
  global; `[]` explícito apaga el tipo. La clave del collect lleva el grupo
  efectivo (`tuple(sorted(...))`) — mismo sid+tipo con grupos distintos no
  comparten caché. `meta.py` lo usa vía `_eff_disabled_for` igual que stream.
- **E2E aislamiento de estado de fallos**: `ServerE2E.setUp` limpia
  `COOLDOWN`/`HEALTH`/`_cache`/`_URL_BAD` por test. Sin ella, collects con
  sids basura (fuzzing schemathesis, prefetch meta, id_raro) dejaban TODAS
  las fuentes en COOLDOWN 15min (FAIL_STREAK=3) → los tests de stream
  posteriores veían 0 → fallo intermitente orden-dependiente (NO flaky:
  defecto de aislamiento real). Regresión: test_stream_0_veneno_cooldown.
- **Scrapers** (`infra/scrape.py`): YTS/EZTV/Nyaa/TPB sin addon upstream — son
  futures extra del `_collect` (mismo pool; aparecen en contrib/health).
  `scrapers` en cfg limita la lista; Nyaa/TPB necesitan el meta cacheado
  (título para la query) — sin él devuelven [] sin marcar fallo. `_scraper()`
  nunca propaga excepciones al collect.
- **Feeds RSS** (`scraper_rss`, URLs): workers dinámicos `RSS:<host>` vía
  `_rss_map()`+`_sc_rss` — magnets en link/enclosure/guid/magneturl,
  torznab `infohash` o `<ns:infoHash>`; items sin hash se descartan.
- **NNTP nativo**: `nntp_host/user/pass` -> streams Stremio NNTP
  (`nzbUrl`+`servers`+`fileMustInclude`) en newznab.py; sin ellos cae al
  flujo TorBox `/nzb/`. `_nntp_server()` devuelve None sin host+user.
- **SABnzbd**: `sabnzbd_url`+`sabnzbd_key` -> variante `SABnzbd` por item
  NZB; `/sab/<b64>` llama `mode=addurl` y redirige a la UI (descarga, no
  playback). `_sab_cfg()` también habilita la fuente usenet él solo.
- **Indexer *arr**: `/torznab/api` y `/newznab/api` -> `web/torzapi.py`
  (`t=caps|search|movie|tvsearch`). Auth: `torzapi_key` > `admin_token` >
  abierto si ambas vacías. Emite RSS newznab con `<enclosure magnet>` o
  `/r/<provider>/` si cacheado.
- **`/metrics`**: exposición Prometheus 0.0.4 del estado en memoria —
  HEALTH/COOLDOWN/_SERVED/_rtime/_fails/cachés. Sin labels con secretos.
- **Pool acotado**: `max_connections` (def 64) -> `threading.Semaphore` en la
  clase Srv dentro de main(); `request_queue_size=64` backlog — bursts no
  crean hilos ilimitados. Ojo en tests: parchear `srv.threading` exige
  exponer `Semaphore` en el fake.
- `catálogo.type='anime'` para catálogos movie/series con contenido anime
  (`_ANIME_CAT`); `_UTYPE[cid]` conserva el tipo real para la llamada upstream.
- `_NO_CATALOG`: fuentes cuyos catálogos son clones (Stravo⊂StravoII) o están
  rotos (Orion sin config) — siguen aportando streams.
- `_CAT_KEEP['AllIPTV']`: géneros + ES/EN/PT — el descriptor remoto rechaza >~140 cats.
- Cinemeta dentro del proxy (metas canónicos `tt:` + catálogos `Cinemeta · …`).
- `lastVideosIds`: `handle_catalog` traduce ids no-`tt` a `tt` vía `_resolve_sid`
  (pool paralelo) antes de llamar a Cinemeta — animes guardados por Kitsu
  aparecen en "continuar viendo". **Ojo**: reconstruir el extra con
  `urlencode(kv, safe=',')` — sin `safe` las comas se codifican `%2C`→`%252C`
  (doble encoding) y upstream recibe 1 solo id mutilado → `metasDetailed:[null]`.
- `scinemeta_movie_estrenos` (en `_SYNTH`): catálogo sintético = cinemeta
  `year`+`genre=<año actual>` — incluye no-estrenados del año; picker de años.
- **Trakt OAuth y calendario retirados**: sin `infra/trakt.py`, `domain/calendar.py`,
  `/auth/trakt*`, claves `trakt_*`/`calendar_months_ahead`, catálogos `*_recom`/
  `estrenoscal`, ni `trakt_sync` en bg. `catalog_lists` solo IMDb/MDBList
  (URL trakt.tv → ValueError explícito). `calendarVideosIds` ya no se traduce:
  el catálogo `calendar-videos` upstream sigue filtrándose como no-navegable
  (`extraRequired` no servible). Continue Watching (`lastVideosIds`) se queda.
- `scinemeta_series_lastvids`: Continue Watching — `lastVideosIds` requerido;
  la app envía los ids de la biblioteca, `_cat_xlate_ids` traduce no-tt→tt Y
  PELA el sufijo `:S:E` (Cinemeta last-videos no resuelve `tt:S:E` → null;
  solo acepta el id de serie) deduplicando por serie antes de reenviar. Los catálogos upstream de feed
  (`last-videos`, `calendar-videos`, `kitsu-anime-last-videos`) NUNCA se emiten
  como listas navegables: sin ids caen al mismo feed por defecto (duplicado
  entre sí y ruido en el picker) y como opción de `_GRP` no pueden recibir los
  extras. Lo mismo con `*_filter` upstream (StravoII): endpoint de filtro sin
  args = lista genérica redundante con las opciones del propio grupo.
  Regla en `_mf_one_cat`: `req ∩ _FEED_EXTRA` o `id endswith '_filter'` -> None.
- Streams: ranking `res>cached>_qscore>seeds(+500 ES)>size` reordenable por
  `stream_sort` (whitelist res/cached/quality/seeds/size); filtros
  `stream_exclude`/`stream_required`; `stream_format` = template del name
  (`{res} {hdr} {codec} {audio} {lang} {rip} {title} {es}`, `.get` seguro).
- `debrid_proxy` → `_db_mark_one` emite `/dp/` en vez de `/r/`: `_db_stream`
  abre requests stream + reenvía Range/If-*; `_db_proxy` copia 64KB y solo
  headers Content-* — túnel de salida (IP del servidor, no la del cliente).
- `zilean_url` (self-hosted :8181) → worker `_collect_zl` paralelo en `_collect`
  (como torznab): `/dmm/filtered?ImdbId=&Season=&Episode=` shape tolerante.
- `extra_sources` → `_apply_extra_sources` en load_config: URLs de addons →
  `SOURCES[:] = _SOURCES_BASE + extras` IN SITU (identidad); nombre=host; la
  whitelist /cfg/ NO la admite (son URLs — igual que torznab_url).
- `stream_preferred` (+300 boost, `_pref_boost` sobre out) — el ES-boost ya va
  horneado en r[2] tras `_lang_rows`: OJO la tupla post-lang es 6-campos con
  r[5]=qscore (no f) — `_seed_score` solo aplica a `_rowkey` pre-lang.
- `easynews` query = título del `_meta_c` (ficha cargada antes que streams);
  `/en/` re-inyecta user:pass@ en el 302 — creds fuera del manifest.
- Put.io cached = `transfers/list` con btih en `source` y COMPLETED/SEEDING
  (no hay instant-check público). Offcloud: `/api/cloud`+`explore`+`/api/cache`.
- `_Srv.server_bind`: en Windows `SO_REUSEADDR` actúa como SO_REUSEPORT →
  una 2ª instancia bindea el mismo puerto SIN error y comparte tráfico con
  código stale (la guarda `bind_fail` nunca podía disparar). En win32 se
  usa `SO_EXCLUSIVEADDRUSE` (+ `allow_reuse_address=False` antes de super —
  REUSEADDR tras EXCLUSIVE = EINVAL). Regresión: `TestDobleBind`.
- Disyuntor por host en `fetch()`: `_fails[host]=(strikes,ts)` cuenta fallos
  CONSECUTIVOS (éxito resetea); ≥HOST_OPEN (4) -> fail-fast HOST_CD (60s) sin
  tocar la red. Los hosts muertos (Fenix/Frost...) no cuestan timeout en
  refresh/búsqueda/meta/stream.
- `_collect` despierta `done` temprano: `Timer(2.0)` dispara si `pending<=3`
  (los últimos stragglers son típicamente fuentes muertas/cold-start). El
  bucle sigue para el caché completo — los waiters ven ~todo a los ~2s en
  vez del budget 3.2s. Torznab va como futuro paralelo (antes síncrono en
  `finally` retrasaba `done` hasta su timeout).
- Búsqueda: dedup por id CANÓNICO (`_search_key` — `_resolve_sid` solo para
  prefijos alien; tt es gratis). Kitsu:X y su tt resuelto no duplican.
- `_URL_BAD`/`_URL_OK` acotados (`_url_prune` a >2000).
- `torrent_health` (default on): pipeline por infoHash (`infra/torrent_health.py`,
  veredictos 6h en `_SEED`, persistidos `.seed-cache.json` atomic+throttle 60s):
  1) scrape UDP trackers públicos (tandas 20); 2) los 0-seed **con** hints
  `tracker:` en `sources` -> **announce** a sus propios trackers
  (`_announce_udp`/`_announce_http`, máx 6): swarm -> 99; >=2 responden sin
  swarm -> **-2** (announce-dead: si sus trackers no lo ven, el cliente tampoco
  puede unirse — se descarta aunque tenga hints); todo timeout -> 'unknown'
  (tracker caído != torrent muerto); 3) sin hints o announce-unknown ->
  **DHT get_peers** (bencode `_bdec/_benc`, bootstrap routers, budget 90s/
  worker; DHT sin respuesta = "no visto", nunca falso vivo). Regla: >0/99 vivo;
  -1 sin hints -> fuera; -1 con hints -> se mantiene pero al fondo; -2 -> fuera
  con o sin hints. Itera TODOS los items (los ausentes del scrape también se
  anuncian). Se aplica en ambos caminos de `handle_stream` (fresco y cacheado).
  `patch_fetch` neutraliza `_scrape_hashes`; en tests DHT/announce no corren.
- Cinemeta standalone NO se re-añade solo: su reaparición fue por editar el
  perfil SQLite con la app abierta (ésta lo persistía de vuelta al salir).
  **Siempre matar la app DE VERDAD antes de tocar localstorage** —
  `taskkill /IM stremio*.exe /F` en Windows, `flatpak kill` en Linux —
  o la app persiste su estado en memoria y sobrescribe la edición.

## Controles de calidad (todos en verde en CI)

- Linters: ruff (select E4/E7/E9/F explícito en pyproject — ruff>=0.15 amplía
  defaults si no se fija) · pylint ≥9.5 · xenon `--max-absolute C --max-modules B
  --max-average B` (ratchet — ningún bloque por encima de C y ningún módulo con
  media por encima de B tras extraer helpers de _zilean/_build/_cat_*/_hash_*/
  _cfg_form_fields/handle_catalog/_newznab/_en_*) ·
  mypy `check_untyped_defs` · bandit -ll
- Cobertura con `branch=true`: cov_gate reporta transiciones `linea->linea` sin
  ejercitar además del % por archivo
- Arquitectura: `lint-imports` con contrato de capas en `.importlinter`
  (`tests/contract/test_architecture.py`) — deriva web->app->domain->infra->core = fallo
- Fuzzing API: `test_schemathesis_no_5xx` genera ~2000 casos desde
  `docs/openapi.yaml` contra el server e2e (solo GET; `SCHEM_TIME` para budget)
- Hypothesis stateful: `tests/property/test_prop_stateful.py` modela el
  disyuntor por host (`RuleBasedStateMachine`) — secuencias fail/ok/tick
- Orden: `test_times.py --shuffle [--seed N]` aleatoriza clases+tests (estilo
  pytest-randomly); `--junit`/`--history` para tendencias en CI
- `pip install -r requirements-dev.txt` NO incluye el lock: requirements.txt va
  con hashes (`--require-hashes` se globaliza) — instalar en dos pasos
- Cobertura ≥80% gate (scripts/check.sh y CI; actual ~94%)
- Auth opcional: `admin_token` en config.json protege /admin /configure POST /reload
  (`?token=` o `X-Admin-Token`, compare_digest); vacío = abierto (loopback)
- TLS opcional: `tls_cert`+`tls_key` en config.json → wrap_socket en main()
- Shutdown limpio: SIGTERM persiste `.manifests-cache.json` (ev `{"ev":"shutdown"}`)
- Mutation testing opt-in: `mutmut run` (config en pyproject — copia src/tests/proxy.py
  y muta solo `only_mutate`; subs.py: 168 mutantes, ~64% killed)
- Auditoría de mutación local (scripts/mutation.py, todos los módulos src/conflux):
  ~100% efectivo tras el endurecimiento de tests. Supervivientes clasificados —
  equivalentes/inalcanzables: text `3+1@135` (group(3)/group(4) misma alternativa),
  manifest `In@199/207` (`while x in opts`→`not in` = hang, detectado por timeout),
  cfg `And@62`/`Add@89`, state `Gt@35` (crash de suite entera = detectado),
  stream `Or@125`/`80+1@272`/`Gt@350`, mediafusion `Or@59`, torzapi `2000+1@116`
  (rama stype=None), server `LtE@151` (no-op del runner) y `64+1@403` (Semaphore
  evaluado a import), torrent_health fallbacks randbytes (py≥3.9).
  Ojo con `cfg_swap`: hace merge — los defaults enmascarados por el
  CFG real hay que ejercitarlos con `CFG.pop` explícito.
- Scripts toolados: cov_gate 19/20 killed + `Eq@78` (__main__ corre main() al
  importar = crash de facto); apply_env 37/39 + `Or@85` equivalente (mkstemp
  `dir=''`≡`dir='.'` ambos = cwd) y `Eq@182` false-negative del runner
  (__main__→`!=` corre `sys.exit(main())` al importar: unittest sale 0 SIN
  correr tests — el runner lo lee como pass). SSRF guard de apply_env: literal
  IPv4 para mutantes de scheme ('localhost' resuelve ::1 = is_reserved y el
  guard real mata el mutante de gratis).
- e2e hermética: fixture VCR gzip; CI nunca toca la red
- Escrituras de estado atómicas (tmp+rename): config.json, .manifests-cache.json

## Verificación mínima tras tocar routing

```bash
curl -s '127.0.0.1:9700/stream/series/tt0944947%3A1%3A1.json'   # episodio tt → >200
curl -s '127.0.0.1:9700/stream/series/kitsu%3A49847%3A2.json'   # kitsu abs-ep → >100
curl -s '127.0.0.1:9700/stream/movie/tt0137523.json'            # película → >200
curl -s '127.0.0.1:9700/meta/series/mx%3A6429078990673560656%3Akagewani-gG7FoWufVE7.json'
```

## MediaFusion auto-provisionado

`mediafusion: true` (default) -> `infra/mediafusion.provision()` cifra una
config de catálogos regionales vía `POST {host}/encrypt-user-data` de la
instancia pública ElfHosted (sin cuenta — el secret_str va en la URL). Se
llama sync dentro de `refresh_manifests()` (ya background) ANTES de enumerar
SOURCES, y async desde `load_config` (maybe_provision) — R5: si se hiciera
solo async, `_load_manifests_cache` en main() puede pisar manifests[] tras
el append y la fuente queda en SOURCES sin manifest alineado. La instancia
pública NO sirve streams sin cuenta propia (0 aun con timeout largo):
aporta catálogos/metas regionales (tamil/hindi/telugu/kannada/malayalam/
bangla/punjabi + live TV, agrupados en 3 cats con ~700 géneros); streams
regionales reales los aporta DesiFlix.

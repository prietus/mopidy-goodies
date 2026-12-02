"""HTTP endpoints exposed by mopidy-goodies.

Routes mounted under ``/goodies/`` (Mopidy http convention takes the
ext_name as prefix). Three feature groups:

  Tidal favorites — requires mopidy-tidal logged in. 503 if the backend
  isn't loaded at all; 403 if it's loaded but the session is unauthenticated
  (the operator needs to play a Tidal track in mopidy to trigger login).

      POST   /goodies/favorites/albums          { "id": "12345" }
      DELETE /goodies/favorites/albums/12345
      GET    /goodies/favorites/albums

  Tidal credits — same requirements as favorites.

      GET    /goodies/tidal/albums/<id>/credits
      GET    /goodies/tidal/albums/<id>/review
      GET    /goodies/tidal/artists/<id>/bio
      GET    /goodies/tidal/isrc/<ISRC>
      GET    /goodies/tidal/radio?uri=<track or artist URI>&limit=100
      GET    /goodies/tidal/lyrics?uri=<track URI>

  Tidal playlists (fresh from Tidal on every call):

      GET    /goodies/tidal/playlists
      POST   /goodies/tidal/playlists                 { "name": "…" }
      GET    /goodies/tidal/playlists/<id>
      PATCH  /goodies/tidal/playlists/<id>            { "name": "…" }
      DELETE /goodies/tidal/playlists/<id>
      POST   /goodies/tidal/playlists/<id>/tracks     { "uris": ["tidal:track:…", "local:track:…"] }
      DELETE /goodies/tidal/playlists/<id>/tracks/<index>
      POST   /goodies/tidal/playlists/<id>/move       { "from": 3, "to": 0 }

  Stats — works for any backend (independent of mopidy-tidal).

      GET    /goodies/stats/recent?limit=50
      GET    /goodies/stats/most-played?limit=50&since=<unix>
      GET    /goodies/stats/top-artists?limit=10&since=<unix>
      GET    /goodies/stats/top-albums?limit=10&since=<unix>
      GET    /goodies/stats/by-genre?limit=10&since=<unix>
      GET    /goodies/stats/by-day-of-week?since=<unix>
      GET    /goodies/stats/by-hour?since=<unix>
      GET    /goodies/stats/totals?since=<unix>
      GET    /goodies/stats/top-labels?limit=10&since=<unix>

  Audio:

      GET    /goodies/audio/output
      GET    /goodies/audio/active

  Local album metadata — requires mopidy-local + mutagen. Tags read from the
  files (edition, credits) and a match to the same music on Tidal.

      GET    /goodies/local/album?uri=local:album:…
      DELETE /goodies/local/album/match?uri=local:album:…   (re-match next time)

  Local artists — mopidy-local has no artist images: the matching Tidal
  artist's portrait and bio (by ISRC of their files, else exact name).

      GET    /goodies/local/artist?uri=local:artist:…
      DELETE /goodies/local/artist/match?uri=local:artist:…
      GET    /goodies/local/artists        (which local artists are the same one)

  Local album artwork — the images embedded in the files and those in the
  album's folders (scans), and which one to show as the cover.

      GET    /goodies/local/album/artwork?uri=local:album:…
      PUT    /goodies/local/album/artwork?uri=local:album:…   { "url": "<one of its images>" }
      DELETE /goodies/local/album/artwork?uri=local:album:…   (back to mopidy-local's)
      GET    /goodies/local/artwork                           (every chosen cover)
      GET    /goodies/local/artwork/file?path=<relative to media_dir>

  Library — requires mopidy-local. Runs ``mopidy local scan`` in the background.

      POST   /goodies/library/scan              { "force": false }
      GET    /goodies/library/scan

  Discovery:

      GET    /goodies/_health
"""
import json
import logging
import sqlite3

from tornado.web import HTTPError, RequestHandler

from . import __version__, artwork, audio
from .credits import AlbumNotFound, album_credits
from .isrc import NoTracks, tracks_by_isrc
from . import playlists
from .radio import NoSeed
from .radio import radio as tidal_radio
from .feed import feed as tidal_feed
from .lyrics import LyricsNotFound
from .lyrics import lyrics as tidal_lyrics
from .texts import TextNotFound, album_review, artist_bio
from . import local
from .library import SCANNER, local_enabled
from .stats import db_path_from_config
from .tidal import TidalBackendMissing, TidalNotLoggedIn, TidalUnavailable, get_session
from .visualizer import VisualizerWebSocket, ensure_reader, visualizer_active, visualizer_transport

logger = logging.getLogger(__name__)

# Tidal entity kinds we expose. Each must map to:
#   - tidalapi.Favorites methods named add_<kind>, remove_<kind>, <kind>s
KINDS = ("album", "track", "artist", "playlist")


def factory(config, core):
    # Start the visualizer reader before GStreamer starts sending. For a FIFO
    # it must be: filesink can't open one that has no reader. (UDP doesn't
    # care, but the reader still has to be up to receive.)
    from tornado.ioloop import IOLoop
    ensure_reader(config, IOLoop.current())
    common = {"core": core, "config": config}
    return [
        (r"/_health", HealthHandler, common),
        (
            r"/favorites/(album|track|artist|playlist)s",
            FavoritesCollectionHandler,
            common,
        ),
        (
            r"/favorites/(album|track|artist|playlist)s/([^/]+)",
            FavoritesItemHandler,
            common,
        ),
        (r"/tidal/albums/(\d+)/credits", TidalAlbumCreditsHandler, common),
        (r"/tidal/albums/(\d+)/review", TidalAlbumReviewHandler, common),
        (r"/tidal/artists/(\d+)/bio", TidalArtistBioHandler, common),
        (r"/tidal/isrc/([A-Za-z0-9]{12})", TidalIsrcHandler, common),
        (r"/tidal/radio", TidalRadioHandler, common),
        (r"/tidal/lyrics", TidalLyricsHandler, common),
        (r"/tidal/feed", TidalFeedHandler, common),
        (r"/tidal/playlists", TidalPlaylistsHandler, common),
        (r"/tidal/playlists/([0-9a-fA-F-]{36})", TidalPlaylistHandler, common),
        (r"/tidal/playlists/([0-9a-fA-F-]{36})/tracks", TidalPlaylistTracksHandler, common),
        (r"/tidal/playlists/([0-9a-fA-F-]{36})/tracks/(\d+)", TidalPlaylistTrackHandler, common),
        (r"/tidal/playlists/([0-9a-fA-F-]{36})/move", TidalPlaylistMoveHandler, common),
        (r"/stats/recent", StatsRecentHandler, common),
        (r"/stats/most-played", StatsMostPlayedHandler, common),
        (r"/stats/top-artists", StatsTopArtistsHandler, common),
        (r"/stats/top-albums", StatsTopAlbumsHandler, common),
        (r"/stats/by-genre", StatsByGenreHandler, common),
        (r"/stats/by-day-of-week", StatsByDayOfWeekHandler, common),
        (r"/stats/by-hour", StatsByHourHandler, common),
        (r"/stats/totals", StatsTotalsHandler, common),
        (r"/stats/top-labels", StatsTopLabelsHandler, common),
        (r"/audio/output", AudioOutputHandler, common),
        (r"/audio/active", AudioActiveHandler, common),
        (r"/audio/visualizer", VisualizerWebSocket, common),
        (r"/library/scan", LibraryScanHandler, common),
        (r"/local/album", LocalAlbumHandler, common),
        (r"/local/album/match", LocalAlbumMatchHandler, common),
        (r"/local/artist", LocalArtistHandler, common),
        (r"/local/artist/match", LocalArtistMatchHandler, common),
        (r"/local/artists", LocalArtistGroupsHandler, common),
        (r"/local/album/artwork", LocalAlbumArtworkHandler, common),
        (r"/local/artwork", LocalArtworkChoicesHandler, common),
        (r"/local/artwork/file", LocalArtworkFileHandler, common),
    ]


class _Base(RequestHandler):
    def initialize(self, core, config):
        self.core = core
        self.config = config

    def write_error(self, status_code, **kwargs):
        self.set_header("Content-Type", "application/json")
        msg = self._reason
        # Tornado stores our HTTPError reason; surface it to clients as JSON.
        self.finish(json.dumps({"error": msg}))

    def _session(self):
        try:
            return get_session(self.core)
        except TidalNotLoggedIn as e:
            # 403 rather than 503: it's not a transient service-side outage,
            # it's that the upstream Tidal session is unauthenticated and the
            # operator has to trigger mopidy-tidal's login flow.
            raise HTTPError(403, reason=str(e))
        except TidalBackendMissing as e:
            raise HTTPError(503, reason=str(e))
        except TidalUnavailable as e:
            raise HTTPError(503, reason=str(e))

    def _stats_db(self):
        # Each request opens its own connection — SQLite is fine with that
        # under WAL, and Tornado handlers may run on the IOLoop thread which
        # is different from the actor's.
        path = db_path_from_config(self.config)
        return sqlite3.connect(str(path))


def _dist_version(name):
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(name)
    except PackageNotFoundError:
        return None


class HealthHandler(_Base):
    def get(self):
        try:
            get_session(self.core)
            tidal_session = "ok"
        except TidalNotLoggedIn:
            tidal_session = "logged_out"
        except TidalUnavailable:
            tidal_session = "missing"
        tidal_active = tidal_session == "ok"
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps({
            "version": __version__,
            "features": {
                "favorites": True,
                "favorites_active": tidal_active,
                "credits": True,
                "texts": True,
                "isrc": True,
                "radio": True,
                "lyrics": True,
                "feed": True,
                "playlists": True,
                "stats": True,
                "audio": True,
                "visualizer": visualizer_active(self.config),
                "visualizer_transport": visualizer_transport(self.config),
                "library_scan": local_enabled(self.config),
                "local_metadata": local.available(self.config),
                "local_artists": local.available(self.config),
                "local_artist_groups": local_enabled(self.config),
                "local_artwork": local.available(self.config),
            },
            # What the server runs for Tidal: when Tidal changes its API an old tidalapi
            # stops working, and clients can say "update" instead of showing nothing.
            "tidal": {
                "session": tidal_session,
                "mopidy_tidal": _dist_version("mopidy-tidal") or _dist_version("Mopidy-Tidal"),
                "tidalapi": _dist_version("tidalapi"),
            },
        }))


class FavoritesCollectionHandler(_Base):
    def get(self, kind):
        session = self._session()
        items = getattr(session.user.favorites, f"{kind}s")()
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps([_summarize(kind, x) for x in items]))

    def post(self, kind):
        session = self._session()
        try:
            body = json.loads(self.request.body or b"{}")
        except json.JSONDecodeError as e:
            raise HTTPError(400, reason=f"invalid JSON: {e}")
        item_id = body.get("id")
        if not item_id:
            raise HTTPError(400, reason="missing 'id' in body")
        getattr(session.user.favorites, f"add_{kind}")(item_id)
        self.set_status(204)


class FavoritesItemHandler(_Base):
    def delete(self, kind, item_id):
        session = self._session()
        getattr(session.user.favorites, f"remove_{kind}")(item_id)
        self.set_status(204)


class _TidalMetadataHandler(_Base):
    """Runs a blocking Tidal metadata fetch off the IOLoop thread and maps
    'not found' errors to 404."""

    async def _respond(self, fetch, item_id, not_found):
        from tornado.ioloop import IOLoop

        session = self._session()
        try:
            result = await IOLoop.current().run_in_executor(None, fetch, session, item_id)
        except (AlbumNotFound, TextNotFound, NoTracks):
            raise HTTPError(404, reason=not_found)
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(result))


class TidalAlbumCreditsHandler(_TidalMetadataHandler):
    """Per-track credits of a Tidal album: producers, composers, musicians
    and their instruments. Cached in memory (credits don't change)."""

    async def get(self, album_id):
        await self._respond(album_credits, album_id, f"Tidal album {album_id} not found")


class TidalAlbumReviewHandler(_TidalMetadataHandler):
    """Editorial review of a Tidal album (plain text + source for attribution)."""

    async def get(self, album_id):
        await self._respond(album_review, album_id, f"no review for Tidal album {album_id}")


class TidalIsrcHandler(_TidalMetadataHandler):
    """Tidal tracks for an ISRC (e.g. from a Shazam match), best album first."""

    async def get(self, isrc):
        await self._respond(tracks_by_isrc, isrc, f"no Tidal track with ISRC {isrc}")


class TidalRadioHandler(_Base):
    """Tidal radio (similar tracks) seeded from any track or artist URI, local or Tidal."""

    async def get(self):
        from tornado.ioloop import IOLoop

        uri = self.get_query_argument("uri", "")
        limit = _safe_int(self.get_query_argument("limit", "100"), 100, 1, 100)
        if not uri:
            raise HTTPError(400, reason="missing 'uri'")
        session = self._session()
        try:
            result = await IOLoop.current().run_in_executor(
                None, tidal_radio, session, self.core, self.config, uri, limit
            )
        except NoSeed:
            raise HTTPError(404, reason=f"couldn't find {uri} on Tidal")
        except Exception as e:  # ObjectNotFound for unknown ids, Tidal errors
            logger.warning("goodies: Tidal radio for %s failed: %s", uri, e)
            raise HTTPError(404, reason=f"no Tidal radio for {uri}")
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(result))


class TidalLyricsHandler(_Base):
    """Tidal's lyrics (plain text and LRC subtitles) for a track URI, local or Tidal."""

    async def get(self):
        from tornado.ioloop import IOLoop

        uri = self.get_query_argument("uri", "")
        if not uri:
            raise HTTPError(400, reason="missing 'uri'")
        session = self._session()
        try:
            result = await IOLoop.current().run_in_executor(
                None, tidal_lyrics, session, self.core, self.config, uri
            )
        except LyricsNotFound:
            raise HTTPError(404, reason=f"no Tidal lyrics for {uri}")
        except Exception as e:  # rate limits and other Tidal errors
            logger.warning("goodies: Tidal lyrics for %s failed: %s", uri, e)
            raise HTTPError(502, reason="Tidal lyrics lookup failed")
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(result))


class TidalFeedHandler(_Base):
    """Tidal's activity feed: releases by followed artists and history mixes."""

    async def get(self):
        from tornado.ioloop import IOLoop

        try:
            limit = int(self.get_query_argument("limit", "50"))
        except ValueError:
            raise HTTPError(400, reason="'limit' must be a number")
        session = self._session()
        try:
            result = await IOLoop.current().run_in_executor(None, tidal_feed, session, limit)
        except Exception as e:  # rate limits and other Tidal errors
            logger.warning("goodies: Tidal feed failed: %s", e)
            raise HTTPError(502, reason="Tidal feed lookup failed")
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(result))


class _PlaylistBase(_Base):
    """Runs a playlists.* call off the IOLoop and maps its errors to HTTP."""

    async def _run(self, fn, *args, status=200):
        from tornado.ioloop import IOLoop

        session = self._session()
        try:
            result = await IOLoop.current().run_in_executor(None, fn, session, *args)
        except playlists.NotFound as e:
            raise HTTPError(404, reason=f"not found: {e}")
        except playlists.NotEditable:
            raise HTTPError(403, reason="that playlist belongs to someone else")
        self.set_status(status)
        if result is not None and status != 204:
            self.set_header("Content-Type", "application/json")
            self.write(json.dumps(result))

    def _body(self):
        try:
            return json.loads(self.request.body or b"{}")
        except json.JSONDecodeError as e:
            raise HTTPError(400, reason=f"invalid JSON: {e}")


class TidalPlaylistsHandler(_PlaylistBase):
    async def get(self):
        await self._run(playlists.list_playlists)

    async def post(self):
        name = (self._body().get("name") or "").strip()
        if not name:
            raise HTTPError(400, reason="missing 'name'")
        await self._run(playlists.create_playlist, name, status=201)


class TidalPlaylistHandler(_PlaylistBase):
    async def get(self, playlist_id):
        await self._run(playlists.get_playlist, playlist_id)

    async def patch(self, playlist_id):
        name = (self._body().get("name") or "").strip()
        if not name:
            raise HTTPError(400, reason="missing 'name'")
        await self._run(playlists.rename_playlist, playlist_id, name)

    async def delete(self, playlist_id):
        await self._run(playlists.delete_playlist, playlist_id, status=204)


class TidalPlaylistTracksHandler(_PlaylistBase):
    async def post(self, playlist_id):
        uris = self._body().get("uris") or []
        if not isinstance(uris, list) or not uris:
            raise HTTPError(400, reason="missing 'uris'")
        # add_tracks needs core + config to match local files to Tidal.
        fn = lambda session, pid, u: playlists.add_tracks(session, self.core, self.config, pid, u)  # noqa: E731
        await self._run(fn, playlist_id, [str(u) for u in uris])


class TidalPlaylistTrackHandler(_PlaylistBase):
    async def delete(self, playlist_id, index):
        await self._run(playlists.remove_track, playlist_id, int(index), status=204)


class TidalPlaylistMoveHandler(_PlaylistBase):
    async def post(self, playlist_id):
        body = self._body()
        try:
            src, dst = int(body["from"]), int(body["to"])
        except (KeyError, TypeError, ValueError):
            raise HTTPError(400, reason="need integer 'from' and 'to'")
        await self._run(playlists.move_track, playlist_id, src, dst, status=204)


class TidalArtistBioHandler(_TidalMetadataHandler):
    """Name, picture and biography of a Tidal artist."""

    async def get(self, artist_id):
        await self._respond(artist_bio, artist_id, f"Tidal artist {artist_id} not found")


def _summarize(kind, x):
    """Tidalapi objects don't JSON-serialize cleanly; pull a small summary."""
    summary = {"id": str(getattr(x, "id", ""))}
    name = getattr(x, "name", None)
    if name:
        summary["name"] = name
    artist = getattr(x, "artist", None)
    if artist is not None:
        summary["artist"] = getattr(artist, "name", None)
    return summary


# ── stats ──────────────────────────────────────────────────────────────


class StatsRecentHandler(_Base):
    def get(self):
        limit = _safe_int(self.get_query_argument("limit", "50"), default=50, lo=1, hi=500)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                "SELECT played_at, track_uri, track_name, artist, album,"
                " duration_ms, played_ms, completed"
                " FROM plays ORDER BY played_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            conn.close()
        items = [
            {
                "played_at": r[0],
                "track_uri": r[1],
                "name": r[2],
                "artist": r[3],
                "album": r[4],
                "duration_ms": r[5],
                "played_ms": r[6],
                "completed": bool(r[7]),
            }
            for r in rows
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


class StatsMostPlayedHandler(_Base):
    def get(self):
        limit = _safe_int(self.get_query_argument("limit", "50"), default=50, lo=1, hi=500)
        since_arg = self.get_query_argument("since", None)
        params: list = []
        where = ""
        if since_arg:
            ts = _safe_int(since_arg, default=0, lo=0)
            if ts:
                where = "WHERE played_at >= ?"
                params.append(ts)
        params.append(limit)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                f"SELECT track_uri,"
                f" max(track_name), max(artist), max(album),"
                f" COUNT(*) as plays,"
                f" SUM(played_ms) as total_ms"
                f" FROM plays {where}"
                f" GROUP BY track_uri"
                f" ORDER BY plays DESC, total_ms DESC"
                f" LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()
        items = [
            {
                "track_uri": r[0],
                "name": r[1],
                "artist": r[2],
                "album": r[3],
                "plays": r[4],
                "total_played_ms": r[5] or 0,
            }
            for r in rows
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


class StatsTotalsHandler(_Base):
    def get(self):
        where, params = _since_clause(self)
        conn = self._stats_db()
        try:
            row = conn.execute(
                "SELECT COUNT(*),"
                " COALESCE(SUM(played_ms), 0),"
                " COUNT(DISTINCT track_uri),"
                " COUNT(DISTINCT artist),"
                " COUNT(DISTINCT artist || '|' || album),"
                " COALESCE(SUM(completed), 0)"
                f" FROM plays WHERE artist != '' {where}",
                params,
            ).fetchone()
        finally:
            conn.close()
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps({
            "total_plays": row[0],
            "total_played_ms": row[1],
            "unique_tracks": row[2],
            "unique_artists": row[3],
            "unique_albums": row[4],
            "completed_plays": row[5],
        }))


# ── grouped stats (top-artists / top-albums / by-genre / by-day / by-hour) ──


def _since_clause(self):
    """Returns (where_sql, params) for an optional ?since=<unix>. Empty when
    no/invalid ``since``."""
    raw = self.get_query_argument("since", None)
    if not raw:
        return "", []
    try:
        ts = int(raw)
        if ts <= 0:
            return "", []
        return "AND played_at >= ?", [ts]
    except ValueError:
        return "", []


class StatsTopArtistsHandler(_Base):
    def get(self):
        limit = _safe_int(self.get_query_argument("limit", "10"), 10, 1, 200)
        where, params = _since_clause(self)
        params.append(limit)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                f"SELECT artist,"
                f" COUNT(*) as plays,"
                f" SUM(played_ms) as total_ms,"
                f" MAX(album_uri) as sample_album_uri"
                f" FROM plays WHERE artist != '' {where}"
                f" GROUP BY artist"
                f" ORDER BY total_ms DESC, plays DESC"
                f" LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()
        items = [
            {
                "artist": r[0],
                "plays": r[1],
                "total_played_ms": r[2] or 0,
                "sample_album_uri": r[3],
            }
            for r in rows
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


class StatsTopAlbumsHandler(_Base):
    def get(self):
        limit = _safe_int(self.get_query_argument("limit", "10"), 10, 1, 200)
        where, params = _since_clause(self)
        params.append(limit)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                f"SELECT artist, album, MAX(album_uri) as album_uri,"
                f" COUNT(*) as plays, SUM(played_ms) as total_ms"
                f" FROM plays WHERE album != '' {where}"
                f" GROUP BY artist, album"
                f" ORDER BY total_ms DESC, plays DESC"
                f" LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()
        items = [
            {
                "artist": r[0],
                "album": r[1],
                "album_uri": r[2],
                "plays": r[3],
                "total_played_ms": r[4] or 0,
            }
            for r in rows
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


class StatsByGenreHandler(_Base):
    def get(self):
        limit = _safe_int(self.get_query_argument("limit", "20"), 20, 1, 200)
        where, params = _since_clause(self)
        params.append(limit)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                f"SELECT genre, COUNT(*) as plays, SUM(played_ms) as total_ms"
                f" FROM plays WHERE genre IS NOT NULL AND genre != '' {where}"
                f" GROUP BY genre"
                f" ORDER BY total_ms DESC, plays DESC"
                f" LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()
        items = [
            {"genre": r[0], "plays": r[1], "total_played_ms": r[2] or 0}
            for r in rows
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


class StatsTopLabelsHandler(_Base):
    """Record labels by listening time. Only plays with a known label (local
    files whose tags carry one) count."""

    def get(self):
        limit = _safe_int(self.get_query_argument("limit", "10"), 10, 1, 200)
        where, params = _since_clause(self)
        params.append(limit)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                f"SELECT label, COUNT(*) as plays, SUM(played_ms) as total_ms"
                f" FROM plays WHERE label IS NOT NULL AND label != '' {where}"
                f" GROUP BY label"
                f" ORDER BY total_ms DESC, plays DESC"
                f" LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()
        items = [
            {"label": r[0], "plays": r[1], "total_played_ms": r[2] or 0}
            for r in rows
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


class StatsByDayOfWeekHandler(_Base):
    """Bucketed by local-time day. 0=Sunday..6=Saturday (sqlite %w)."""

    def get(self):
        where, params = _since_clause(self)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                "SELECT CAST(strftime('%w', played_at, 'unixepoch', 'localtime') AS INTEGER) as dow,"
                " COUNT(*) as plays,"
                " COALESCE(SUM(played_ms), 0) as total_ms"
                f" FROM plays WHERE 1=1 {where}"
                " GROUP BY dow"
                " ORDER BY dow",
                params,
            ).fetchall()
        finally:
            conn.close()
        # Fill 0..6 with zeros for missing days.
        bucket = {int(r[0]): {"plays": r[1], "total_played_ms": r[2]} for r in rows}
        items = [
            {"dow": d, "plays": bucket.get(d, {}).get("plays", 0),
             "total_played_ms": bucket.get(d, {}).get("total_played_ms", 0)}
            for d in range(7)
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


class StatsByHourHandler(_Base):
    """Bucketed by local-time hour. 0..23."""

    def get(self):
        where, params = _since_clause(self)
        conn = self._stats_db()
        try:
            rows = conn.execute(
                "SELECT CAST(strftime('%H', played_at, 'unixepoch', 'localtime') AS INTEGER) as hour,"
                " COUNT(*) as plays,"
                " COALESCE(SUM(played_ms), 0) as total_ms"
                f" FROM plays WHERE 1=1 {where}"
                " GROUP BY hour"
                " ORDER BY hour",
                params,
            ).fetchall()
        finally:
            conn.close()
        bucket = {int(r[0]): {"plays": r[1], "total_played_ms": r[2]} for r in rows}
        items = [
            {"hour": h, "plays": bucket.get(h, {}).get("plays", 0),
             "total_played_ms": bucket.get(h, {}).get("total_played_ms", 0)}
            for h in range(24)
        ]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(items))


# ── audio ──────────────────────────────────────────────────────────────


class AudioOutputHandler(_Base):
    """Configured audio sink + (for ALSA) the human-readable card name."""

    def get(self):
        info = audio.describe(self.config.get("audio") if self.config else None)
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(info))


class AudioActiveHandler(_Base):
    """Runtime ALSA params + static chain analysis (bit-perfect or not).

    Combines ``/audio/output`` (config + card lookup) with the live PCM
    params from ``/proc/asound`` so a client can render a single
    "what's the DAC seeing right now" panel.
    """

    def get(self):
        cfg = self.config.get("audio") if self.config else None
        info = audio.runtime(cfg, track_uri=self._current_track_uri())
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(info))


    def _current_track_uri(self):
        """URI of the playing track, or ``None`` (nothing playing / no core)."""
        try:
            track = self.core.playback.get_current_track().get()
            return getattr(track, "uri", None)
        except Exception:
            return None


# ── library ────────────────────────────────────────────────────────────


class LibraryScanHandler(_Base):
    """Rescan mopidy-local's media dir without shelling into the host.

    POST starts ``mopidy local scan`` (``{"force": true}`` rescans every file)
    and answers 202 with the status, or 409 if a scan is already running.
    GET returns the status so clients can poll progress.
    """

    def get(self):
        self._write_status()

    def post(self):
        if not local_enabled(self.config):
            raise HTTPError(503, reason="mopidy-local is not enabled")
        try:
            body = json.loads(self.request.body or b"{}")
        except json.JSONDecodeError as e:
            raise HTTPError(400, reason=f"invalid JSON: {e}")
        started = SCANNER.start(force=bool(body.get("force", False)))
        self.set_status(202 if started else 409)
        self._write_status()

    def _write_status(self):
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(SCANNER.status()))


# ── local album metadata ──────────────────────────────────────────────


class _LocalBase(_Base):
    def _album_uri(self):
        return self._local_uri("local:album:")

    def _artist_uri(self):
        return self._local_uri("local:artist:")

    def _local_uri(self, prefix):
        uri = self.get_query_argument("uri", "")
        if not uri.startswith(prefix):
            raise HTTPError(400, reason=f"'uri' must be a {prefix} URI")
        if not local.available(self.config):
            raise HTTPError(503, reason="mopidy-local media dir or mutagen not available")
        return uri


class LocalAlbumHandler(_LocalBase):
    """Edition data + credits from the album's own tags, and its Tidal match
    (which clients use for the review / artist bio endpoints)."""

    async def get(self):
        from tornado.ioloop import IOLoop

        uri = self._album_uri()
        try:
            session = get_session(self.core)
        except TidalUnavailable:
            session = None  # still serve tags; just no Tidal match
        db = local.db_path_from_config(self.config)
        try:
            info = await IOLoop.current().run_in_executor(
                None, local.album_info, self.core, self.config, session, uri, db
            )
        except local.NotLocal:
            raise HTTPError(404, reason=f"no local files for {uri}")
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(info))


class LocalAlbumMatchHandler(_LocalBase):
    """Forget the stored Tidal match so the next GET matches again
    (e.g. after retagging the album)."""

    def delete(self):
        local.forget_match(local.db_path_from_config(self.config), self._album_uri())
        self.set_status(204)


class LocalArtistHandler(_LocalBase):
    """A local artist's Tidal match, portrait and bio (``image``/``text`` null
    when there's no match or Tidal has none)."""

    async def get(self):
        from tornado.ioloop import IOLoop

        uri = self._artist_uri()
        try:
            session = get_session(self.core)
        except TidalUnavailable:
            session = None  # still answer: name only, no match
        db = local.db_path_from_config(self.config)
        try:
            info = await IOLoop.current().run_in_executor(
                None, local.artist_info, self.core, self.config, session, uri, db
            )
        except local.NotLocal:
            raise HTTPError(404, reason=f"no local tracks for {uri}")
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(info))


class LocalArtistMatchHandler(_LocalBase):
    """Forget the stored Tidal match of a local artist (e.g. it picked a namesake)."""

    def delete(self):
        local.forget_match(local.db_path_from_config(self.config), self._artist_uri())
        self.set_status(204)


class LocalArtistGroupsHandler(_Base):
    """Local artists that are one artist spelled differently (see local.artist_groups)."""

    async def get(self):
        from tornado.ioloop import IOLoop

        if not local_enabled(self.config):
            raise HTTPError(503, reason="mopidy-local is not enabled")
        db = local.db_path_from_config(self.config)
        groups = await IOLoop.current().run_in_executor(None, local.artist_groups, self.core, db)
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps({"groups": groups}))


class LocalAlbumArtworkHandler(_LocalBase):
    """A local album's images (embedded + folder scans) and its chosen cover."""

    async def get(self):
        from tornado.ioloop import IOLoop

        self._write(await IOLoop.current().run_in_executor(None, self._artwork, self._album_uri()))

    async def put(self):
        from tornado.ioloop import IOLoop

        uri = self._album_uri()
        try:
            url = json.loads(self.request.body or b"{}").get("url")
        except ValueError:
            raise HTTPError(400, reason="body must be JSON")
        info = await IOLoop.current().run_in_executor(None, self._artwork, uri)
        if url not in {image["url"] for image in info["images"]}:
            raise HTTPError(400, reason="'url' must be one of the album's images")
        artwork.choose(self._db(), uri, url)
        self._write({**info, "selected": url})

    def delete(self):
        artwork.forget(self._db(), self._album_uri())
        self.set_status(204)

    def _artwork(self, uri):
        try:
            return artwork.album_artwork(self.core, self.config["local"]["media_dir"], uri, self._db())
        except local.NotLocal:
            raise HTTPError(404, reason=f"no local files for {uri}")

    def _db(self):
        return local.db_path_from_config(self.config)

    def _write(self, info):
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(info))


class LocalArtworkChoicesHandler(_Base):
    """Every local album whose cover was picked: ``{"covers": {album_uri: url}}``."""

    def get(self):
        if not local.available(self.config):
            raise HTTPError(503, reason="mopidy-local media dir or mutagen not available")
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps({"covers": artwork.choices(local.db_path_from_config(self.config))}))


class LocalArtworkFileHandler(_Base):
    """An image file from an album's folder (never outside media_dir, images only)."""

    async def get(self):
        from tornado.ioloop import IOLoop

        if not local.available(self.config):
            raise HTTPError(503, reason="mopidy-local media dir or mutagen not available")
        rel = self.get_query_argument("path", "")
        try:
            data, content_type = await IOLoop.current().run_in_executor(
                None, artwork.read_file, self.config["local"]["media_dir"], rel
            )
        except artwork.ArtworkFileNotFound:
            raise HTTPError(404, reason="no such image")
        self.set_header("Content-Type", content_type)
        self.set_header("Cache-Control", "max-age=86400")
        self.write(data)


def _safe_int(s, default, lo=None, hi=None):
    try:
        v = int(s)
    except (TypeError, ValueError):
        return default
    if lo is not None and v < lo:
        return lo
    if hi is not None and v > hi:
        return hi
    return v

#!/usr/bin/env python3

import os
import shutil
import sqlite3
import tempfile
import threading
import time
import traceback
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Union

import requests
from flask import Flask, g, json, jsonify, request
from flask_apscheduler import APScheduler
from flask_cors import CORS
from werkzeug.exceptions import HTTPException, InternalServerError, NotFound, ServiceUnavailable

import ptn_parser
import symmetry_normalisator
import bot_list
from db_extractor import get_games_from_db, get_ptn
from position_db import PositionDataBase
from tak import OPENING_SWAP, OPENING_DOUBLE_BLACK_STACK
from base_types import BoardSize, NormalizedTpsString, TpsString, TpsSymmetry, color_to_place_from_tps

# Tracks blobs currently being downloaded to avoid duplicate concurrent downloads
_download_locks: dict[str, threading.Lock] = {}
_download_locks_mutex = threading.Lock()

def _get_download_lock(key: str) -> threading.Lock:
    with _download_locks_mutex:
        if key not in _download_locks:
            _download_locks[key] = threading.Lock()
        return _download_locks[key]

# Use /tmp on Cloud Run/App Engine (writable), 'data' locally
IS_CLOUD_RUN = os.environ.get('K_SERVICE') is not None
IS_APP_ENGINE = os.environ.get('GAE_ENV', '').startswith('standard')
IS_CLOUD = IS_CLOUD_RUN or IS_APP_ENGINE
DATA_DIR = os.path.join(tempfile.gettempdir(), 'takexplorer_data') if IS_CLOUD else 'data'
PLAYTAK_GAMES_DB = os.path.join(DATA_DIR, 'games_anon.db')
DB_BUCKET_NAME = os.environ.get('DB_BUCKET_NAME')
BOTS_FILE = os.path.join(DATA_DIR, 'bots.json')
BOTS_BLOB_NAME = 'bots.json'
MAX_GAME_EXAMPLES = 10
MAX_SUGGESTED_MOVES = 20
MAX_PLIES = 10
NUM_PLIES = 12
NUM_GAMES = 100_000
MIN_RATING = 1200

@dataclass
class OpeningsDbConfig:
    min_rating: int
    include_bot_games: bool
    size: BoardSize = BoardSize(6)
    opening: str = OPENING_SWAP

    @property
    def db_file_name(self):
        bots_text = "bots" if self.include_bot_games else "nobots"
        opening_text = "" if self.opening == OPENING_SWAP else "_" + self.opening.replace(" ", "-")
        file_name = f"openings_s{self.size}_{self.min_rating}_{bots_text}{opening_text}.db"
        return os.path.join(DATA_DIR, file_name)

@dataclass
class PlayerInfo:
    name: str
    rating: int

@dataclass
class GameInfo:
    playtak_id: str
    result: str
    white: PlayerInfo
    black: PlayerInfo
    date: str # isoformat utc
    komi: float
    tournament: bool
    next_move: Optional[str] = None

@dataclass
class AnalysisSettings:
    white: Optional[Union[str, list[str]]] = None
    black: Optional[Union[str, list[str]]] = None
    min_rating: int = 0
    max_suggested_moves: int = MAX_SUGGESTED_MOVES
    include_bot_games: bool = False
    komi: Optional[Union[float, list[float]]] = None
    min_date: Optional[str] = None  # ISO-format
    max_date: Optional[str] = None  # ISO-format
    tournament: Optional[bool] = None


@dataclass
class PositionAnalysis:
    config: OpeningsDbConfig # used DB configuration
    settings: AnalysisSettings
    white: int = 0# total white wins,
    black: int = 0# total black wins
    draw: int = 0# total draws,
    moves: list[PlayerInfo] = field(default_factory=list) # explored moves,
    games: list[GameInfo] = field(default_factory=list) # top games


openings_db_configs = [
    # 5x5 first - largest DB (~95MB), takes longest to build, must complete before any timeout
    OpeningsDbConfig(min_rating=1500, include_bot_games=True, size=BoardSize(5)),
    OpeningsDbConfig(min_rating=MIN_RATING, include_bot_games=False, size=BoardSize(6)),
    OpeningsDbConfig(min_rating=1700, include_bot_games=True, size=BoardSize(6)),
    OpeningsDbConfig(min_rating=1200, include_bot_games=True, size=BoardSize(7)),
    OpeningsDbConfig(min_rating=1500, include_bot_games=True, size=BoardSize(8)),
    # Other openings go after the standard ones: clients that do not know about
    # openings only get the standard databases listed (see `/api/v1/databases`),
    # and a database is queried by its index in this list.
    OpeningsDbConfig(min_rating=MIN_RATING, include_bot_games=True, size=BoardSize(5), opening=OPENING_DOUBLE_BLACK_STACK),
    OpeningsDbConfig(min_rating=MIN_RATING, include_bot_games=True, size=BoardSize(6), opening=OPENING_DOUBLE_BLACK_STACK),
]

app = Flask(__name__)
CORS(app, origins=[
    "https://ptn.ninja",
    "https://next.ptn.ninja",
    "https://dev.ptn.ninja",
    "http://localhost:8080",
    "http://localhost:8081",
], supports_credentials=True)
app.config['JSON_SORT_KEYS'] = False
app.config['SCHEDULER_API_ENABLED'] = True

@app.before_request
def before_request():
    """Log request start time for debugging"""
    g.start_time = time.time()
    print(f"[{datetime.utcnow().isoformat()}] {request.method} {request.path} - Request started")

@app.after_request
def after_request(response):
    """Log request completion time"""
    if hasattr(g, 'start_time'):
        elapsed = time.time() - g.start_time
        print(f"[{datetime.utcnow().isoformat()}] {request.method} {request.path} - {response.status_code} in {elapsed:.3f}s")
    return response

@app.errorhandler(504)
def handle_timeout(e):
    """Handle gateway timeout errors"""
    return jsonify({
        "error": "Request timeout",
        "message": "The request took too long to process. This may be due to cold start or large database downloads.",
        "retry_after": 30
    }), 504

scheduler = APScheduler()
scheduler.init_app(app)
scheduler.start()

def datetime_from(isoformat: str):
    return datetime.fromisoformat(isoformat)

def playtak_timestamp_from(isoformat: str) -> int:
    return round(datetime_from(isoformat).timestamp() * 1000, None)

def isoformat_from(playtak_timestamp: int) -> str:
    return datetime.utcfromtimestamp(playtak_timestamp / 1000).isoformat()

def to_symmetric_tps(tps: TpsString) -> tuple[NormalizedTpsString, TpsSymmetry]:
    tps_l = tps.split(' ')
    tps_l[2] = '1'
    tps = ' '.join(tps_l) # type: ignore
    return symmetry_normalisator.get_tps_orientation(tps)


def download_from_cloud_storage(bucket_name: str, blob_name: str, destination: str):
    """Download a file from Cloud Storage to local path"""
    try:
        from google.cloud import storage
        import threading
        import time
        
        print(f"[{datetime.utcnow().isoformat()}] Starting download of {blob_name} from Cloud Storage...")
        start_time = time.time()
        
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_name)
        
        if blob.exists():
            # Create a progress reporter
            def progress_reporter():
                while True:
                    if os.path.exists(destination + '.downloading'):
                        time.sleep(5)
                    else:
                        break
            
            # Download with temporary file name
            temp_destination = destination + '.downloading'
            blob.download_to_filename(temp_destination)
            
            # Rename to final destination
            os.rename(temp_destination, destination)
            
            elapsed = time.time() - start_time
            print(f"[{datetime.utcnow().isoformat()}] Downloaded {blob_name} ({os.path.getsize(destination)/1024/1024:.1f}MB) in {elapsed:.1f}s")
            return True
        else:
            print(f"[ERROR] Blob {blob_name} not found in bucket {bucket_name}")
            return False
    except Exception as e:
        print(f"[ERROR] Failed to download from Cloud Storage: {e}")
        traceback.print_exc()
        return False

SQLITE_MAGIC = b'SQLite format 3\x00'

def fetch_playtak_db(url: str, destination: str):
    """Stream the playtak games database to `destination`, replacing it only once
    the download is complete and looks like an SQLite file."""
    # A name of its own: other code paths write `destination + '.downloading'`
    tmp_path = destination + '.fetching'
    try:
        with requests.get(url, stream=True, timeout=(30, 300)) as response:
            response.raise_for_status()
            with open(tmp_path, 'wb') as output_file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    output_file.write(chunk)
        with open(tmp_path, 'rb') as downloaded:
            if downloaded.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
                raise ValueError(f"{url} did not return an SQLite database")
        os.replace(tmp_path, destination)
    except:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

def download_playtak_db(url: str, destination: str, force: bool = False):
    playtak_db_min_age = timedelta(hours=10)
    if (
        not force
        and os.path.exists(destination)
        and (time.time() - os.stat(destination).st_mtime) <= playtak_db_min_age.total_seconds()
    ):
        print(f"Playtak database already exists and is less than {playtak_db_min_age} old")
        return

    # Playtak is the only source of new games. The copy in Cloud Storage is what
    # the last successful update saw: it speeds up cold starts and is the fallback.
    print("Fetching latest playtak games DB...")
    try:
        fetch_playtak_db(url, destination)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"Cannot fetch playtak games database: {exc!r}")
        if IS_CLOUD and DB_BUCKET_NAME and not os.path.exists(destination):
            download_from_cloud_storage(DB_BUCKET_NAME, 'games_anon.db', destination)
        if not os.path.exists(destination):
            print("No saved games database. exiting.")
            raise Exception("Failed to download playtak games database") from exc # pylint: disable=broad-exception-raised
        print("Using potentially outdated save of games database.")
        return

    if IS_CLOUD and DB_BUCKET_NAME:
        upload_to_cloud_storage(DB_BUCKET_NAME, destination, 'games_anon.db')

def upload_to_cloud_storage(bucket_name: str, source_path: str, blob_name: str):
    """Upload a file to Cloud Storage"""
    try:
        from google.cloud import storage
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_name)
        blob.upload_from_filename(source_path)
        print(f"Uploaded {source_path} to gs://{bucket_name}/{blob_name}")
        return True
    except Exception as e:
        print(f"Error uploading to Cloud Storage: {e}")
        return False

def download_openings_dbs_from_cloud():
    """Download all openings databases from Cloud Storage (for App Engine cold start)"""
    if not DB_BUCKET_NAME:
        return False
    
    all_downloaded = True
    for config in openings_db_configs:
        blob_name = os.path.basename(config.db_file_name)
        if not os.path.exists(config.db_file_name):
            if not download_from_cloud_storage(DB_BUCKET_NAME, blob_name, config.db_file_name):
                all_downloaded = False
    return all_downloaded

def ensure_openings_db_exists(config: OpeningsDbConfig):
    """Lazily download a single openings database if it doesn't exist locally.
    If a download is already in progress, raises ServiceUnavailable so the client retries.
    """
    if os.path.exists(config.db_file_name):
        return True

    if not (IS_CLOUD and DB_BUCKET_NAME):
        return False

    blob_name = os.path.basename(config.db_file_name)
    lock = _get_download_lock(blob_name)
    if not lock.acquire(blocking=False):
        # Another thread is already downloading this DB — tell the client to retry
        raise ServiceUnavailable(description=f"Database {blob_name} is being loaded, please retry in a few seconds.")
    try:
        # Re-check now that we hold the lock (another thread may have finished)
        if os.path.exists(config.db_file_name):
            return True
        return download_from_cloud_storage(DB_BUCKET_NAME, blob_name, config.db_file_name)
    finally:
        lock.release()

def require_openings_db(config: OpeningsDbConfig):
    """Make sure the openings database can be queried, or raise ServiceUnavailable.
    Connecting to a database that is not there would create an empty file in its place.
    """
    if not ensure_openings_db_exists(config):
        blob_name = os.path.basename(config.db_file_name)
        raise ServiceUnavailable(description=f"Database {blob_name} is not available yet.")

def fetch_openings_db_for_update(config: OpeningsDbConfig):
    """Before an update: get the openings database from Cloud Storage if this
    instance does not have it yet. Without it the update would start from an
    empty database and import every game again. Waits for a download in progress.
    """
    if os.path.exists(config.db_file_name) or not (IS_CLOUD and DB_BUCKET_NAME):
        return
    blob_name = os.path.basename(config.db_file_name)
    with _get_download_lock(blob_name):
        if not os.path.exists(config.db_file_name):
            # A database that is not in the bucket either is new and gets built from scratch
            download_from_cloud_storage(DB_BUCKET_NAME, blob_name, config.db_file_name)

def ensure_playtak_db_exists():
    """Lazily download the playtak games database if it doesn't exist locally.
    If a download is already in progress, raises ServiceUnavailable so the client retries.
    """
    if os.path.exists(PLAYTAK_GAMES_DB):
        return True

    if not (IS_CLOUD and DB_BUCKET_NAME):
        return False

    lock = _get_download_lock('games_anon.db')
    if not lock.acquire(blocking=False):
        raise ServiceUnavailable(description="Games database is being loaded, please retry in a few seconds.")
    try:
        if os.path.exists(PLAYTAK_GAMES_DB):
            return True
        return download_from_cloud_storage(DB_BUCKET_NAME, 'games_anon.db', PLAYTAK_GAMES_DB)
    finally:
        lock.release()

# The bot list in memory, and when it was read from BOTS_FILE
_bot_names: list[str] = []
_bot_names_loaded_at = 0.0
BOT_NAMES_MAX_AGE = timedelta(hours=6).total_seconds()

def get_bot_names() -> list[str]:
    """The accounts whose games count as bot games.
    The daily update saves the list; in the cloud another instance may have run
    that update, so the list is read again from Cloud Storage every few hours.
    """
    global _bot_names, _bot_names_loaded_at  # pylint: disable=global-statement
    if _bot_names and time.time() - _bot_names_loaded_at <= BOT_NAMES_MAX_AGE:
        return _bot_names
    if IS_CLOUD and DB_BUCKET_NAME:
        download_from_cloud_storage(DB_BUCKET_NAME, BOTS_BLOB_NAME, BOTS_FILE)
    _bot_names = bot_list.load_bots(BOTS_FILE)
    _bot_names_loaded_at = time.time()
    return _bot_names

def update_bot_list():
    """Fetch the accounts playtak flags as bots and add them to the saved list.
    Names are only ever added: an account that stops being listed keeps its bot games.
    """
    global _bot_names_loaded_at  # pylint: disable=global-statement
    try:
        playtak_bots = bot_list.fetch_playtak_bots()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"Cannot fetch playtak's bot list, keeping the saved one: {exc!r}")
        return
    bots = bot_list.merge_bots(get_bot_names(), playtak_bots)
    bot_list.save_bots(BOTS_FILE, bots)
    _bot_names_loaded_at = 0.0  # read the new list on next use
    print(f"Bot list updated: {len(bots)} bots, {len(playtak_bots)} of them listed by playtak")
    if IS_CLOUD and DB_BUCKET_NAME:
        upload_to_cloud_storage(DB_BUCKET_NAME, BOTS_FILE, BOTS_BLOB_NAME)

def update_openings_db(playtak_db: str, config: OpeningsDbConfig):
    print(f"extracting games from {playtak_db} to {config.db_file_name}")

    # Build into a temp file so readers are never blocked by the write lock.
    # After the build completes, atomically swap the temp file over the live one.
    tmp_path = config.db_file_name + '.building'
    try:
        fetch_openings_db_for_update(config)
        if os.path.exists(config.db_file_name):
            shutil.copy2(config.db_file_name, tmp_path)

        with PositionDataBase(tmp_path) as pos_db:
            games = get_games_from_db(
                db_file=PLAYTAK_GAMES_DB,
                board_size=config.size,
                num_plies=NUM_PLIES,
                num_games=NUM_GAMES,
                min_rating=config.min_rating,
                player_white=None,
                player_black=None,
                start_id=pos_db.max_id,
                exclude_bots=not config.include_bot_games,
                opening=config.opening,
                bot_names=get_bot_names(),
            )

            print("building opening table...")
            ptn_parser.add_games_to_db(games, pos_db, max_plies=MAX_PLIES)
            pos_db.commit()

            print("...done!")

        os.rename(tmp_path, config.db_file_name)
        print(f"Swapped in updated database: {config.db_file_name}")
    except:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    # Upload to Cloud Storage after building (for faster cold starts)
    if DB_BUCKET_NAME:
        blob_name = os.path.basename(config.db_file_name)
        upload_to_cloud_storage(DB_BUCKET_NAME, config.db_file_name, blob_name)

# Only one update may run at a time: updates share their temporary files
_update_lock = threading.Lock()

class UpdateInProgress(Exception):
    pass

def update_databases() -> dict[str, str]:
    """Fetch the playtak games and bring every openings database up to date.
    Returns the outcome per database: "success" or "failed: <reason>".
    """
    if not _update_lock.acquire(blocking=False):
        raise UpdateInProgress()
    try:
        # In the cloud the age of the local file says nothing: it may be a copy
        # from Cloud Storage that a cold start downloaded a moment ago.
        download_playtak_db('https://www.playtak.com/games_anon.db', PLAYTAK_GAMES_DB, force=IS_CLOUD)
        update_bot_list()

        results = {}
        for config in openings_db_configs:
            db_name = os.path.basename(config.db_file_name)
            # A failed build is retried once
            for attempt in (1, 2):
                try:
                    update_openings_db(PLAYTAK_GAMES_DB, config)
                    results[db_name] = "success"
                    break
                except Exception as e:  # pylint: disable=broad-exception-caught
                    print(f"ERROR: Failed to update {db_name} (attempt {attempt}): {e}")
                    traceback.print_exc()
                    results[db_name] = f"failed: {str(e)}"

        successful = sum(1 for outcome in results.values() if outcome == "success")
        print(f"updated {successful}/{len(results)} opening dbs")
        return results
    finally:
        _update_lock.release()

def import_playtak_games():
    try:
        update_databases()
    except UpdateInProgress:
        print("Database update already in progress, skipping")

# Daily import of the playtak database. On Cloud Run an instance only has CPU
# while it serves a request, so Cloud Scheduler calls /api/v1/update-databases
# instead (see setup_scheduler.sh); running both would mean two updates at once.
if not IS_CLOUD:
    scheduler.add_job(
        'import_playtak_games', import_playtak_games,
        trigger='cron', hour='9', minute='10', misfire_grace_time=900,
    )


@app.errorhandler(HTTPException)  # type: ignore
def handle_httpexception(exc: HTTPException):
    """Return JSON instead of HTML for HTTP errors."""
    # start with the correct headers and status code from the error
    response = exc.get_response()

    # replace the body with JSON
    response.data = json.dumps({  # type: ignore
        "code": exc.code,
        "name": exc.name,
        "description": exc.description,
    })

    response.content_type = "application/json"
    return response


@app.errorhandler(Exception)
def handle_exception(exc: Exception):
    """Transform any exception thrown during a request to a 500 with an explanation"""
    print(traceback.format_exc())
    err = InternalServerError(original_exception=exc, description=str(exc))
    return handle_httpexception(err)


@app.route('/', methods=['GET'])
def hello():
    return "hello"

@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint for Cloud Run"""
    return jsonify({
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "version": "1.0"
    }), 200

@app.route('/ready', methods=['GET'])
def ready():
    """Readiness check - verifies critical databases are accessible"""
    try:
        # Check if primary database is accessible
        if os.path.exists(PLAYTAK_GAMES_DB):
            return jsonify({
                "status": "ready",
                "databases_loaded": True
            }), 200
        else:
            # If database doesn't exist, we're still starting up
            return jsonify({
                "status": "starting",
                "databases_loaded": False
            }), 503
    except Exception as e:
        return jsonify({
            "status": "unhealthy",
            "error": str(e)
        }), 503

@app.route('/api/v1/update-databases', methods=['POST'])
def trigger_database_update():
    """HTTP endpoint for Cloud Scheduler to trigger database rebuild.
    This allows scale-to-zero Cloud Run to still receive scheduled updates.
    Runs synchronously - set Cloud Run timeout to 900s (15 min) for this to complete.
    """
    # Verify request is from Cloud Scheduler or has valid OIDC token
    # Cloud Scheduler sets these headers; reject requests without them in production
    if IS_CLOUD and not request.headers.get('X-CloudScheduler'):
        # Also allow requests with valid OIDC token (Authorization header)
        if not request.headers.get('Authorization'):
            return jsonify({"error": "Unauthorized"}), 403
    
    try:
        results = update_databases()
        failed_count = sum(1 for v in results.values() if v != "success")
        return jsonify({
            "status": "success" if failed_count == 0 else "partial",
            "updated": len(results) - failed_count,
            "failed": failed_count,
            "details": results
        }), (200 if failed_count == 0 else 500)
    except UpdateInProgress:
        return jsonify({"status": "busy", "error": "A database update is already in progress"}), 409
    except Exception as e:
        print(f"Database update failed: {e}")
        traceback.print_exc()
        return jsonify({
            "status": "error",
            "error": str(e)
        }), 500

@app.route('/api/v1/databases', methods=['GET'])
def options():
    """The queryable databases, in the order of their `db_id`.
    Only those of the standard opening are listed unless `?openings=all` is given:
    clients from before the `opening` field would mistake the others for standard ones.
    """
    if request.args.get('openings') == 'all':
        return jsonify(openings_db_configs)
    return jsonify([config for config in openings_db_configs if config.opening == OPENING_SWAP])

@app.route('/api/v1/game/<game_id>', methods=['get'])
def get_game(game_id):
    # Lazy load the playtak games database on first access
    ensure_playtak_db_exists()
    
    select_game_sql = "SELECT * FROM games WHERE id=:game_id;"
    with closing(sqlite3.connect(PLAYTAK_GAMES_DB)) as db:
        db.row_factory = sqlite3.Row
        with closing(db.cursor()) as cur:
            cur.execute(select_game_sql, { "game_id": game_id })

            game = dict(cur.fetchone())
            game['ptn'] = get_ptn(game)
            komi = float(game['komi'] or 0) / 2 # correct komi
            game['komi'] = komi

    return jsonify(game)

def get_position_analysis(
    config: OpeningsDbConfig,
    settings: AnalysisSettings,
    tps: TpsString,
) -> PositionAnalysis:
    # Lazy load the openings database on first access
    require_openings_db(config)

    print(f'requested position with white: {settings.white}, black: {settings.black}, min rating: {settings.min_rating}, tps: {tps}')

    player_to_move = color_to_place_from_tps(tps)

    settings.min_rating = max(config.min_rating, settings.min_rating) if settings.min_rating else config.min_rating
    settings.include_bot_games = config.include_bot_games and settings.include_bot_games
    settings.min_date = datetime_from(settings.min_date).isoformat() if settings.min_date else None
    settings.max_date = datetime_from(settings.max_date).isoformat() if settings.max_date else None
    if settings.tournament in [True, False, None]:
        settings.tournament = settings.tournament
    else:
        raise ValueError(f"tournament field is '{settings.tournament}' of type '{type(settings.tournament)}' but should be bool or null")


    # we don't care about move number:
    sym_tps, symmetry = to_symmetric_tps(tps)
    print(f"Searching for player={player_to_move} with", config, settings, "sym_tps=", sym_tps)

    select_results_sql = "SELECT * FROM positions WHERE tps=:sym_tps AND player_to_move=:player_to_move"

    with closing(sqlite3.connect(config.db_file_name)) as db:
        db.row_factory = sqlite3.Row
        with closing(db.cursor()) as cur:
            cur.execute(select_results_sql, {"sym_tps": sym_tps, "player_to_move": player_to_move})

            rows = cur.fetchone()
            if rows is None:
                return PositionAnalysis(config=config, settings=settings)

            rows = dict(rows)
            if rows['moves'] == '':
                position_moves = []
            else:
                position_moves = rows['moves'].split(';')

            moves_list: list[tuple[str, str]] = list(map(lambda x: x.split(','), position_moves))

            # Group stored moves by their orbit under the self-symmetries of
            # the canonical position. Without this, moves that are mirror /
            # rotation equivalents of each other (e.g. `a2` and `b1` from a
            # position with diagonal symmetry, or all four corners from the
            # empty board) show up as separate suggestions scattered across
            # the board instead of a single aggregated suggestion.
            self_symmetries = symmetry_normalisator.get_self_symmetries(
                TpsString(sym_tps)
            )
            move_orbits: dict[str, list[tuple[str, str]]] = {}
            orbit_order: list[str] = []
            for (move, position_id) in moves_list:
                if len(self_symmetries) == 1:
                    canonical_move = move
                else:
                    canonical_move = min(
                        symmetry_normalisator.transform_move(move, g, config.size)
                        for g in self_symmetries
                    )
                if canonical_move not in move_orbits:
                    move_orbits[canonical_move] = []
                    orbit_order.append(canonical_move)
                move_orbits[canonical_move].append((move, position_id))

            explored_position_ids: set[str] = set()
            moves = []

            total_wwins = 0
            total_bwins = 0
            total_draws = 0
            def build_condition(
                field_name: str,
                values: Optional[Union[list[str], list[int], list[float], int, float, str, bool]],
                negate: bool = False,
                variable_name: Optional[str] = None,
            ):
                """
                Returns a partial SQL condition checking that `field_name` equals or is in `values`
                @param variable_name The placeholder-name used in the SQL query. Uses `field_name` if `None`.
                """
                if variable_name is None:
                    variable_name = field_name
                if values == [] or values is None or values == "":  # intentionally allow e.g. `0``
                    return "", {}

                if isinstance(values, list) and len(values) == 1:
                    values = values[0]

                if isinstance(values, list):
                    kv_map = {f'{field_name}{i}':v for i, v in enumerate(values)}
                    field_names = [f":{k}" for k in kv_map.keys()]
                    operator = 'NOT IN' if negate else 'IN'
                    return f"AND games.{field_name} {operator} ({','.join(field_names)})", kv_map

                operator = '!=' if negate else '='
                return f"AND games.{field_name} = :{field_name}", { field_name: values }

            white_str, white_vals = build_condition("white", settings.white)
            black_str, black_vals = build_condition("black", settings.black)
            bot_names = [] if settings.include_bot_games else get_bot_names()
            exclude_bots_white_str, excl_bots_white_vals = build_condition("white", bot_names, True, "excl_white_names")
            exclude_bots_black_str, excl_bots_black_vals = build_condition("black", bot_names, True, "excl_black_names")

            # db stores komi as an integer (double of what it actually is)
            komi_raw: Optional[list[float]] = settings.komi if isinstance(settings.komi, list) \
                else [settings.komi] if settings.komi is not None \
                else None
            komi: Optional[list[int]] = [round(k * 2, None) for k in komi_raw] if komi_raw else None
            komi_str, komi_vals  = build_condition("komi", komi)
            # update `settings` because it's part of the response and thus
            # the one making the response knows, what was actually applied
            settings.komi = [k / 2 for k in komi] if komi else None

            min_date_str = "AND games.date >= :min_date" if settings.min_date else ""
            max_date_str = "AND games.date <= :max_date" if settings.max_date else ""
            tournament_str, tournament_vals = build_condition("tournament", settings.tournament)

            default_query_vars = {
                "player_to_move": player_to_move,
                "min_rating": settings.min_rating,
                "min_date": playtak_timestamp_from(settings.min_date) if settings.min_date else None,
                "max_date": playtak_timestamp_from(settings.max_date) if settings.max_date else None,
                **white_vals,
                **black_vals,
                **excl_bots_white_vals,
                **excl_bots_black_vals,
                **komi_vals,
                **tournament_vals,
            }

            for canonical_move in orbit_order:
                orbit_wwins = 0
                orbit_bwins = 0
                orbit_draws = 0
                orbit_has_games = False

                for (_stored_move, position_id) in move_orbits[canonical_move]:
                    if position_id in explored_position_ids:
                        continue
                    explored_position_ids.add(position_id)

                    # no need to specify player_to_move here, because we're already walking by positions.id
                    select_games_sql = f"""
                        SELECT games.result, count(games.result) AS count
                        FROM game_position_xref, games, positions
                        WHERE game_position_xref.position_id = positions.id
                            AND games.id = game_position_xref.game_id
                            AND positions.id = {position_id}
                            AND games.rating_white >= :min_rating
                            AND games.rating_black >= :min_rating
                            {tournament_str}
                            {min_date_str}
                            {max_date_str}
                            {white_str}
                            {black_str}
                            {exclude_bots_white_str}
                            {exclude_bots_black_str}
                            {komi_str}
                        GROUP BY games.result
                    """
                    cur.execute(select_games_sql, default_query_vars)
                    exe_res = list(cur.fetchall())
                    if len(exe_res) == 0:
                        continue

                    orbit_has_games = True
                    for next_row in map(dict, exe_res):
                        if next_row['result'].startswith('0-'):
                            orbit_bwins += next_row['count']
                        elif next_row['result'].endswith('-0'):
                            orbit_wwins += next_row['count']
                        elif next_row['result'] == '1/2-1/2':
                            orbit_draws += next_row['count']

                if not orbit_has_games:
                    continue

                total_wwins += orbit_wwins
                total_bwins += orbit_bwins
                total_draws += orbit_draws

                display_move = symmetry_normalisator.transposed_transform_move(
                    canonical_move,
                    symmetry,
                    config.size,
                )

                moves.append({"ptn": display_move, "white": orbit_wwins, "black": orbit_bwins, "draw": orbit_draws})

            moves.sort(key=lambda x: x['white']+x['black']+x['draw'], reverse=True)

            position_analysis = PositionAnalysis(
                config = config,
                settings = settings,
                white = total_wwins,
                black = total_bwins,
                draw = total_draws,
                moves = moves[:settings.max_suggested_moves],
                games = [],
            )

            # get top games
            select_games_sql = f"""
                SELECT games.id, games.playtak_id, games.white, games.black, games.result, games.komi, games.rating_white, games.rating_black, games.date, games.tournament,
                    game_position_xref.game_id, game_position_xref.position_id, game_position_xref.next_move,
                    positions.id, positions.tps, (games.rating_white+games.rating_black)/2 AS avg_rating
                FROM game_position_xref, games, positions
                WHERE game_position_xref.position_id=positions.id
                    AND games.id = game_position_xref.game_id
                    AND positions.tps = :sym_tps
                    AND positions.player_to_move = :player_to_move
                    AND games.rating_white >= :min_rating
                    AND games.rating_black >= :min_rating
                    {tournament_str}
                    {min_date_str}
                    {max_date_str}
                    {white_str}
                    {black_str}
                    {exclude_bots_white_str}
                    {exclude_bots_black_str}
                    {komi_str}
                ORDER BY AVG_rating DESC
                LIMIT {MAX_GAME_EXAMPLES};
            """
            cur.execute(select_games_sql, {
                'sym_tps': sym_tps,
                **default_query_vars,
            })
            top_games = cur.fetchall()


            # todo: normalize (rotate) game so that users aren't interrupted in their
            # exploration with suddenly rotated games
            for game in map(dict, top_games):
                # Transform the next_move back to the user's symmetry orientation
                next_move = game.get('next_move')
                if next_move:
                    next_move = symmetry_normalisator.transposed_transform_move(
                        next_move,
                        symmetry,
                        config.size,
                    )
                position_analysis.games.append(GameInfo(
                    playtak_id = game['playtak_id'],
                    result = game['result'],
                    white = PlayerInfo(name=game['white'], rating=game['rating_white']),
                    black = PlayerInfo(name=game['black'], rating=game['rating_black']),
                    komi = float(game['komi'] or 0) / 2,
                    date = isoformat_from(game['date']),
                    tournament=bool(game['tournament']),
                    next_move=next_move,
                ))

            return position_analysis

# for access of specific DB
# not implemented because we use only one DB currently
@app.route('/api/v1/opening/<int:db_id>/<path:tps>', methods=['GET', 'POST'])
def get_position_with_db_id(db_id: int, tps: str):

    if request.is_json and (json_data:=request.json):
        print("json", json_data)
        settings = AnalysisSettings(**json_data)
    else:
        print("no json")
        settings = AnalysisSettings()
    print("SETTINGS", settings)

    if db_id >= len(openings_db_configs):
        raise NotFound("database index out of range, query api/v1/databases for options")
    tps_string = TpsString(tps)
    analysis = get_position_analysis(openings_db_configs[db_id], settings, tps_string)
    return jsonify(analysis)

@app.route('/api/v1/opening/<path:tps>', methods=['POST', 'GET'])
def get_position(tps: str):
    return  get_position_with_db_id(0, tps)


@app.route('/api/v1/players', methods=['GET'])
def get_player_names():
    """
    Returns the list of `white` and `black` player names whose games appear in
    any of the `openings_db_configs`
    """
    white_names = set()
    black_names = set()
    for config in openings_db_configs:
        # Lazy load each openings database; one that has not been built yet has no names
        if not ensure_openings_db_exists(config):
            continue
        with closing(sqlite3.connect(config.db_file_name)) as db:
            db.row_factory = sqlite3.Row
            with closing(db.cursor()) as cur:

                cur.execute("SELECT DISTINCT white AS name from games")
                white_names.update(map(lambda x: x['name'], cur.fetchall()))

                cur.execute("SELECT DISTINCT black AS name from games")
                black_names.update(map(lambda x: x['name'], cur.fetchall()))

    return jsonify({
        'white': sorted(white_names),
        'black': sorted(black_names),
    })

print("sqlite3 version", sqlite3.sqlite_version)

try:
    print("creating data directory...")
    os.makedirs(DATA_DIR, exist_ok=True)
except FileExistsError as e:
    print("data directory already exists")

# On Cloud Run/App Engine, use lazy loading - databases are downloaded on first request
# This makes cold starts much faster (seconds instead of minutes)
if IS_CLOUD and DB_BUCKET_NAME:
    print("Cloud environment detected, databases will be downloaded lazily on first request")
else:
    # Local development: import new games if necessary (or do the initial import) asynchronously
    scheduler.add_job("initial_import", import_playtak_games)

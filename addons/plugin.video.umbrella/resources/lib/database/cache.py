# -*- coding: utf-8 -*-
"""
	Umbrella Add-on
"""

from ast import literal_eval
from hashlib import md5
import json
from re import sub as re_sub
from sqlite3 import dbapi2 as db
from time import time
from resources.lib.modules import control
import sqlite3
import xbmc
import xbmcvfs
import os
import fnmatch
import threading


# SQLite messages that mean the cache.db file itself is damaged. "locked"/"busy"
# are transient and must never be treated as corruption.
_CORRUPT_MARKERS = ('malformed', 'not a database', 'file is encrypted')
_recovery_lock = threading.Lock()
_last_recovery = [0.0]
_RECOVERY_DEBOUNCE = 30 # seconds; many threads hit the same corrupt file at once

# Cached values used to be stored as repr() text and read back with ast.literal_eval,
# which compiles the text as Python source: a large TMDb record took tens of milliseconds
# on a Shield, and one Progress Shows load read hundreds of them. Values that survive JSON
# unchanged are now stored as JSON (decoded in C). They live under a separate key prefix,
# so an older Umbrella never meets a format it cannot read; an old row is converted the
# first time it is read, keeping its date, and the old row is removed.
_JSON_PREFIX = 'json:'
_KEY_PREFIX = 'j:'


def _is_json_safe(obj):
	"""True if obj comes back from JSON with exactly the same types and values."""
	t = type(obj)
	if t is str or t is bool or t is int or obj is None: return True
	if t is float: return obj == obj and obj not in (float('inf'), float('-inf'))
	if t is list: return all(_is_json_safe(x) for x in obj)
	if t is dict: return all(type(k) is str and _is_json_safe(v) for k, v in obj.items())
	return False # tuples, sets, bytes, subclasses and anything else keep repr()


def encode_value(obj):
	if _is_json_safe(obj): return _JSON_PREFIX + json.dumps(obj, separators=(',', ':'))
	return repr(obj)


def decode_value(raw):
	if raw is None: return None
	if raw.startswith(_JSON_PREFIX): return json.loads(raw[len(_JSON_PREFIX):])
	return literal_eval(raw)


def _read_row(key):
	"""The cache row for key, converting a row written by an older version on first read."""
	row = cache_get(_KEY_PREFIX + key)
	if row: return row
	old = cache_get(key)
	if not old: return None
	value = old['value']
	if value is not None:
		try: value = encode_value(literal_eval(value))
		except Exception: return None # unreadable old row: treat as a miss
	cache_insert(_KEY_PREFIX + key, value, date=old['date'], replaces=key)
	return {'key': _KEY_PREFIX + key, 'value': value, 'date': old['date']}


def _is_corrupt_error(exc):
	if not isinstance(exc, db.DatabaseError): return False
	msg = str(exc).lower()
	return any(marker in msg for marker in _CORRUPT_MARKERS)


def _close_quietly(dbcur, dbcon):
	try:
		if dbcur: dbcur.close()
	except: pass
	try:
		if dbcon: dbcon.close()
	except: pass


def _recover_corrupt_cache(exc):
	"""Delete a corrupt cache.db so the next connection creates a fresh one.

	cache.db only holds re-fetchable data, so losing it is safe. The caller must
	close its own connection first (Windows cannot delete an open file). Returns
	True when the file was removed now or by another thread moments ago.
	"""
	from resources.lib.modules import log_utils
	with _recovery_lock:
		if time() - _last_recovery[0] < _RECOVERY_DEBOUNCE: return True
		removed = False
		for path in (control.cacheFile, control.cacheFile + '-journal', control.cacheFile + '-wal', control.cacheFile + '-shm'):
			try:
				if os.path.exists(path):
					os.remove(path)
					if path == control.cacheFile: removed = True
			except Exception as remove_exc:
				log_utils.log('CACHE: could not delete corrupt %s: %s' % (path, remove_exc), level=log_utils.LOGWARNING)
		if removed or not os.path.exists(control.cacheFile):
			_last_recovery[0] = time()
			log_utils.log('CACHE: cache.db was corrupt (%s); deleted it so a fresh cache is created' % exc, level=log_utils.LOGWARNING)
			return True
		return False


def get_coalesced(function, duration, *args):
	"""Share overlapping progress rebuilds across Kodi Python invocations.

	The coordination database is separate from the metadata cache: no metadata
	write lock is held while fetching remote data. Only overlapping callers use
	its result, so normal cache expiration/invalidation still applies.
	"""
	started = time()
	key = _hash_function(function, args)
	if not control.existsPath(control.dataPath): control.makeFile(control.dataPath)
	path = control.cacheFile + '.build-' + _generate_md5(key)
	con = db.connect(path, timeout=0.25)
	try:
		while True:
			try:
				con.execute('BEGIN IMMEDIATE')
				break
			except db.OperationalError as exc:
				if 'locked' not in str(exc).lower() and 'busy' not in str(exc).lower(): raise
				if control.monitor.waitForAbort(0.1): return None
		con.execute('CREATE TABLE IF NOT EXISTS result (id INTEGER PRIMARY KEY, completed REAL, value TEXT)')
		row = con.execute('SELECT completed, value FROM result WHERE id=1').fetchone()
		if row and row[0] >= started:
			return decode_value(row[1])
		result = get(function, duration, *args)
		if result is not None:
			con.execute('INSERT OR REPLACE INTO result VALUES (1, ?, ?)', (time(), encode_value(result)))
		con.commit()
		return result
	finally:
		con.close()


def get(function, duration, *args):
	"""
	:param function: Function to be executed
	:param duration: Duration of validity of cache in hours
	:param args: Optional arguments for the provided function
	"""
	try:
		key = _hash_function(function, args)
		cache_result = _read_row(key)
		if cache_result:
			try: result = decode_value(cache_result['value'])
			except: result = None
			if _is_cache_valid(cache_result['date'], duration):
				return result

		fresh = function(*args) # may need a try-except block for server timeouts

		# The same checks as before, which compared repr() text with '[]', '{}' and 'None'.
		empty_list = type(fresh) is list and not fresh
		if cache_result and (result and len(result) == 1) and empty_list: # fix for syncSeason mark unwatched season when it's the last item remaining
			if isinstance(result[0], str) and result[0].isdigit():
				remove(function, *args)
				return []

		invalid = fresh is None or empty_list or (type(fresh) is dict and not fresh)

		if invalid: # If the cache is old, but we didn't get "fresh_result", return the old cache
			if cache_result: return result
			else: return None # do not cache_insert() None type, sometimes servers just down momentarily
		else:
			fresh_result = encode_value(fresh)
			if '404:NOT FOUND' in fresh_result:
				cache_insert(_KEY_PREFIX + key, None) # cache_insert() "404:NOT FOUND" cases only as None type
				return None
			else: cache_insert(_KEY_PREFIX + key, fresh_result, replaces=key)
			return decode_value(fresh_result) # a copy, as literal_eval(repr()) returned before
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		return None

def _is_cache_valid(cached_time, cache_timeout):
	now = int(time())
	diff = now - cached_time
	return (cache_timeout * 3600) > diff

def timeout(function, *args):
	try:
		key = _hash_function(function, args)
		result = cache_get(_KEY_PREFIX + key) or cache_get(key)
		return int(result['date']) if result else 0
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		return 0

def cache_existing(function, *args):
	try:
		cache_result = _read_row(_hash_function(function, args))
		if cache_result: return decode_value(cache_result['value'])
		else: return None
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		return None

def cache_get(key):
	dbcon = None
	dbcur = None
	try:
		dbcon = get_connection()
		dbcur = get_connection_cursor(dbcon)
		ck_table = dbcur.execute('''SELECT * FROM sqlite_master WHERE type='table' AND name='cache';''').fetchone()
		if not ck_table: return None
		results = dbcur.execute('''SELECT * FROM cache WHERE key=?''', (key,)).fetchone()
		return results
	except Exception as exc:
		if _is_corrupt_error(exc):
			_close_quietly(dbcur, dbcon)
			dbcur = dbcon = None
			_recover_corrupt_cache(exc)
			return None # treat as a cache miss; the caller fetches fresh data
		from resources.lib.modules import log_utils
		log_utils.error()
		return None
	finally:
		_close_quietly(dbcur, dbcon)

def cache_insert(key, value, _retry=True, date=None, replaces=None):
	# replaces: an older-format key for the same entry, deleted in the same transaction.
	dbcon = None
	dbcur = None
	try:
		# Cache persistence is optional: return fetched data promptly when another
		# plugin invocation holds the database, rather than waiting a minute.
		dbcon = get_connection(timeout=0.25)
		dbcur = get_connection_cursor(dbcon)
		now = int(time()) if date is None else int(date)
		dbcur.execute('''CREATE TABLE IF NOT EXISTS cache (key TEXT, value TEXT, date INTEGER, UNIQUE(key));''')
		dbcur.execute('''INSERT OR REPLACE INTO cache Values (?, ?, ?)''', (key, value, now))
		if replaces: dbcur.execute('''DELETE FROM cache WHERE key=?''', (replaces,))
		dbcur.connection.commit()
	except Exception as exc:
		if _is_corrupt_error(exc):
			_close_quietly(dbcur, dbcon)
			dbcur = dbcon = None
			# Retry once against the fresh file so this result is not lost.
			if _recover_corrupt_cache(exc) and _retry: cache_insert(key, value, _retry=False, date=date)
		elif isinstance(exc, db.OperationalError) and ('locked' in str(exc).lower() or 'busy' in str(exc).lower()):
			pass # A contended optional write must not flood the log with tracebacks.
		else:
			from resources.lib.modules import log_utils
			log_utils.error()
	finally:
		_close_quietly(dbcur, dbcon)

def remove(function, *args):
	dbcon = None
	dbcur = None
	try:
		key = _hash_function(function, args)
		if cache_get(_KEY_PREFIX + key) or cache_get(key):
			dbcon = get_connection()
			dbcur = get_connection_cursor(dbcon)
			dbcur.execute('''DELETE FROM cache WHERE key IN (?, ?)''', (_KEY_PREFIX + key, key))
			dbcur.connection.commit()
	except Exception as exc:
		if _is_corrupt_error(exc):
			_close_quietly(dbcur, dbcon)
			dbcur = dbcon = None
			_recover_corrupt_cache(exc) # the entry is gone with the file
		else:
			from resources.lib.modules import log_utils
			log_utils.error()
	_close_quietly(dbcur, dbcon)

def _hash_function(function_instance, *args):
	return _get_function_name(function_instance) + _generate_md5(args)

def _get_function_name(function_instance):
	return re_sub(r'.+\smethod\s|.+function\s|\sat\s.+|\sof\s.+', '', repr(function_instance))

def _generate_md5(*args):
	md5_hash = md5()
	try: [md5_hash.update(str(arg)) for arg in args]
	except: [md5_hash.update(str(arg).encode('utf-8')) for arg in args]
	return str(md5_hash.hexdigest())

def cache_clear(flush_only=False):
	try:
		from resources.lib.modules import trakt_activities
		trakt_activities.invalidate()
	except Exception: pass
	cleared = False
	dbcon = None
	dbcur = None
	try:
		dbcon = get_connection()
		dbcur = get_connection_cursor(dbcon)
		if flush_only:
			dbcur.execute('''DELETE FROM cache''')
			dbcur.connection.commit() # added this for what looks like a 19 bug not found in 18, normal commit is at end
			dbcur.execute('''VACUUM''')
			cleared = True
		else:
			dbcur.execute('''DROP TABLE IF EXISTS cache''')
			dbcur.execute('''VACUUM''')
			dbcur.connection.commit()
			cleared = True
	except Exception as exc:
		if _is_corrupt_error(exc):
			# DROP/VACUUM cannot run on a damaged file; deleting it clears the cache.
			_close_quietly(dbcur, dbcon)
			dbcur = dbcon = None
			with _recovery_lock: _last_recovery[0] = 0.0 # an explicit clear must not be debounced
			cleared = _recover_corrupt_cache(exc)
		else:
			from resources.lib.modules import log_utils
			log_utils.error()
			cleared = False
	finally:
		_close_quietly(dbcur, dbcon)
	return cleared

def clearMovieCache():
	cleared = False
	try:
		if not control.existsPath(control.dataPath): control.makeFile(control.dataPath)
		dbcon = db.connect(control.libCacheSimilar)
		dbcur = dbcon.cursor()
		dbcur.execute('''DROP TABLE IF EXISTS movies''')
		dbcur.connection.commit()
		cleared = True
	except: 
		from resources.lib.modules import log_utils
		log_utils.error()
		cleared = False
	return cleared

def get_connection(timeout=60):
	if not control.existsPath(control.dataPath): control.makeFile(control.dataPath)
	dbcon = db.connect(control.cacheFile, timeout=timeout)
	try:
		dbcon.execute('''PRAGMA page_size = 32768''')
		dbcon.execute('''PRAGMA journal_mode = OFF''')
		dbcon.execute('''PRAGMA synchronous = OFF''')
		dbcon.execute('''PRAGMA temp_store = memory''')
		dbcon.execute('''PRAGMA mmap_size = 30000000000''')
	except:
		dbcon.close()
		raise
	dbcon.row_factory = _dict_factory
	return dbcon

def get_connection_cursor(dbcon):
	dbcur = dbcon.cursor()
	return dbcur

def _dict_factory(cursor, row):
	d = {}
	for idx, col in enumerate(cursor.description): d[col[0]] = row[idx]
	return d

##################
def cache_clear_search():
	cleared = False
	try:
		dbcon = get_connection_search()
		dbcur = dbcon.cursor()
		for t in ('movies', 'tvshow', 'combined', 'collections', 'furk', 'easynews'):
			dbcur.execute('''DROP TABLE IF EXISTS {}'''.format(t))
			dbcur.execute('''VACUUM''')
			dbcur.connection.commit()
			control.refresh()
			cleared = True
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		cleared = False
	finally:
		try: dbcur.close()
		except: pass
		try: dbcon.close()
		except: pass
	return cleared

def cache_clear_SearchPhrase(table, key):
	cleared = False
	try:
		dbcon = get_connection_search()
		dbcur = dbcon.cursor()
		dbcur.execute('''DELETE FROM {} WHERE term=?;'''.format(table), (key,))
		dbcur.connection.commit()
		control.refresh()
		cleared = True
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		cleared = False
	finally:
		try: dbcur.close()
		except: pass
		try: dbcon.close()
		except: pass
	return cleared

def get_connection_search():
	control.makeFile(control.dataPath)
	conn = db.connect(control.searchFile)
	conn.row_factory = _dict_factory
	return conn
#added to clear old artwork
def cache_clear_thumbnails():
	cleared = False
	thumbnailsPath = xbmcvfs.translatePath('special://profile/Thumbnails/')
	databasePath  = xbmcvfs.translatePath('special://profile/Database/')
	addonPath = xbmcvfs.translatePath('special://home/addons')
	try:
		dbcon = sqlite3.connect(databasePath+'/Textures13.db')
		dbcur = dbcon.cursor()
		icon = dbcur.execute("SELECT cachedurl FROM texture WHERE url ='" + addonPath + "/plugin.video.umbrella/icon.png';").fetchone()
		fanart = dbcur.execute("SELECT cachedurl FROM texture WHERE url ='" + addonPath + "/plugin.video.umbrella/fanart.jpg';").fetchone()
		if icon is not None:
			if xbmcvfs.exists(thumbnailsPath + icon[0]):
				xbmcvfs.delete(thumbnailsPath + icon[0])
			dbcur.execute("DELETE FROM texture WHERE url ='" + addonPath + "/plugin.video.umbrella/icon.png';") #delete the icon
		if fanart is not None:
			if xbmcvfs.exists(thumbnailsPath + fanart[0]):
				xbmcvfs.delete(thumbnailsPath + fanart[0])
			dbcur.execute("DELETE FROM texture WHERE url ='" + addonPath + "/plugin.video.umbrella/fanart.jpg';") #delete the fanart
		dbcon.close()
		cleared = True
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		cleared = False
	return cleared

##################
def cache_clear_bookmarks():
	cleared = False
	try:
		dbcon = get_connection_bookmarks()
		dbcur = dbcon.cursor()
		dbcur.execute('''DROP TABLE IF EXISTS bookmark''')
		dbcur.execute('''VACUUM''')
		dbcur.connection.commit()
		cleared = True
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		cleared = False
	finally:
		try: dbcur.close()
		except: pass
		try: dbcon.close()
		except: pass
	return cleared

def cache_clear_bookmark(name, year='0'):
	cleared = False
	try:
		dbcon = get_connection_bookmarks()
		dbcur = dbcon.cursor()
		# idFile = md5()
		# for i in name: idFile.update(str(i))
		# for i in year: idFile.update(str(i))
		# idFile = str(idFile.hexdigest())
		# dbcur.execute("DELETE FROM bookmark WHERE idFile = '%s'" % idFile)
		years = [str(year), str(int(year)+1), str(int(year)-1)]
		dbcur.execute('''DELETE FROM bookmark WHERE Name="%s" AND year IN (%s)''' % (name, ','.join(i for i in years)))
		dbcur.connection.commit()
		control.refresh()
		control.trigger_widget_refresh()
		cleared = True
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		cleared = False
	finally:
		try: dbcur.close()
		except: pass
		try: dbcon.close()
		except: pass
	return cleared

def get_connection_bookmarks():
	control.makeFile(control.dataPath)
	conn = db.connect(control.bookmarksFile)
	conn.row_factory = _dict_factory
	return conn
##################
def clear_local_bookmarks(): # clear all umbrella bookmarks from kodi database
	dbcon = dbcur = None
	try:
		dbcon = db.connect(get_video_database_path())
		dbcur = dbcon.cursor()
		dbcur.execute('''SELECT * FROM files WHERE strFilename LIKE "%plugin.video.umbrella%"''')
		file_ids = [str(i[0]) for i in dbcur.fetchall()]
		if not file_ids: return
		for table in ('bookmark', 'streamdetails', 'files'):
			dbcur.execute('''DELETE FROM {} WHERE idFile IN ({})'''.format(table, ','.join(file_ids)))
		dbcur.connection.commit()
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
	finally:
		try:
			if dbcur: dbcur.close()
			if dbcon: dbcon.close()
		except: pass

def clear_local_bookmark(url): # clear all item specific bookmarks from kodi database
	try:
		dbcon = db.connect(get_video_database_path())
		dbcur = dbcon.cursor()
		dbcur.execute('''SELECT * FROM files WHERE strFilename LIKE "%{}%"'''.format(url))
		file_ids = [str(i[0]) for i in dbcur.fetchall()]
		if not file_ids: return
		for table in ('bookmark', 'streamdetails', 'files'):
			dbcur.execute('''DELETE FROM {} WHERE idFile IN ({})'''.format(table, ','.join(file_ids)))
		dbcur.connection.commit()
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
	finally:
		try: dbcur.close()
		except: pass
		try: dbcon.close()
		except: pass

def get_video_database_path():
	databaseFound = False
	try:
		database_path = control.absPath(control.joinPath(control.dataPath, '..', '..', 'Database', )) # doesn't work with mysql
		# path_db = 'special://profile/Database/%s' % db_name
		def find(pattern, path):
			result = []
			for root, dirs, files in os.walk(path):
				for name in files:
					if fnmatch.fnmatch(name, pattern):
						result.append(os.path.join(root, name))
			return result
		databasefile = find('MyVideos*.db', database_path)
		databasefile.sort(reverse=True)
		database_path_final = databasefile[0]
		#from resources.lib.modules import log_utils
		#log_utils.log('Umbrella MyVideos file path: %s' % str(database_path_final), 1)
		databaseFound = True
	except:
		#from resources.lib.modules import log_utils
		#log_utils.log('Umbrella MyVideos file path exception manual selection needed', 1)
		databaseFound = False
	if databaseFound == False:
		kodi_version = control.getKodiVersion()
		if kodi_version == 17: database_path_final = control.joinPath(database_path, 'MyVideos107.db')
		elif kodi_version == 18: database_path_final = control.joinPath(database_path, 'MyVideos116.db')
		elif kodi_version == 19: database_path_final = control.joinPath(database_path, 'MyVideos119.db')
		elif kodi_version == 20: database_path_final = control.joinPath(database_path, 'MyVideos121.db')
		elif kodi_version == 21: database_path_final = control.joinPath(database_path, 'MyVideos131.db')
	return database_path_final
##################

def clrCache_version_update(clr_providers=False, clr_metacache=False, clr_cache=False, clr_search=False, clr_bookmarks=False):
	try:
		if clr_providers:
			from resources.lib.database import providerscache
			providerscache.cache_clear_providers()
		if clr_metacache:
			from resources.lib.database import metacache
			metacache.cache_clear_meta()
		if clr_cache: cache_clear(flush_only=True)
		if clr_search: cache_clear_search()
		if clr_bookmarks: cache_clear_bookmarks()
		control.notification(message='Forced cache clear for version update complete.')
		from resources.lib.modules import log_utils
		log_utils.log('Forced cache clear for version update complete.', level=log_utils.LOGDEBUG)
	except:
		from resources.lib.modules import log_utils
		log_utils.error()

def update_cache_version():
	versionFile = control.joinPath(control.dataPath, 'cache.v')
	try:
		if not control.existsPath(versionFile):
			f = open(versionFile, 'w')
			f.close()
	except:
		from resources.lib.modules import log_utils
		log_utils.log('Umbrella Addon Data Path Does not Exist. Creating Folder....', __name__, level=log_utils.LOGDEBUG)
		ad_folder = control.transPath('special://profile/addon_data/plugin.video.umbrella')
		control.makeDirs(ad_folder)
	try:
		with open(versionFile, 'r') as fh: oldVersion = fh.read()
	except: oldVersion = '0'
	try:
		curVersion = control.getUmbrellaVersion()
		if oldVersion != curVersion:
			with open(versionFile, 'w') as fh: fh.write(curVersion)
			return oldVersion, True
		else: return oldVersion, False
	except:
		from resources.lib.modules import log_utils
		log_utils.error()
		return oldVersion, False

def get_cache_version():
	versionFile = control.joinPath(control.dataPath, 'cache.v')
	try:
		if not control.existsPath(versionFile):
			f = open(versionFile, 'w')
			f.close()
	except:
		from resources.lib.modules import log_utils
		log_utils.log('Umbrella Addon Data Path Does not Exist. Creating Folder....', __name__, log_utils.LOGDEBUG)
		ad_folder = control.transPath('special://profile/addon_data/plugin.video.umbrella')
		control.makeDirs(ad_folder)
	try:
		with open(versionFile, 'r') as fh: oldVersion = fh.read()
	except: oldVersion = '0'
	return oldVersion

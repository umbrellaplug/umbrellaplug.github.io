# -*- coding: utf-8 -*-
"""
	Umbrella Add-on
	Shared storage for the 'watched' cache table of the sync databases
	(traktsync, simklsync, mdbsync, customtraktsync, floppysync, scrobsync, punchplaysync).

	Values used to be stored as repr() text and read back with ast.literal_eval, which
	compiles the text as Python source and is slow on large progress blobs. Values that
	survive JSON unchanged are now stored as JSON (decoded in C). They live under a
	separate key prefix so an older Umbrella never meets a format it cannot read; an old
	row is converted the first time it is read, keeping its date, and the old row is
	removed. Tuples, sets, int dict keys and the like keep repr().
"""

from ast import literal_eval
import json
from sqlite3 import OperationalError
from time import time

JSON_PREFIX = 'json:'
KEY_PREFIX = 'j:'


def is_json_safe(obj):
	"""True if obj comes back from JSON with exactly the same types and values."""
	t = type(obj)
	if t is str or t is bool or t is int or obj is None: return True
	if t is float: return obj == obj and obj not in (float('inf'), float('-inf'))
	if t is list: return all(is_json_safe(x) for x in obj)
	if t is dict: return all(type(k) is str and is_json_safe(v) for k, v in obj.items())
	return False


def encode_value(obj):
	if obj is None: return None # stored as NULL, as before (404 rows)
	if is_json_safe(obj): return JSON_PREFIX + json.dumps(obj, separators=(',', ':'))
	return repr(obj)


def decode_value(raw):
	if raw is None: return None
	if raw.startswith(JSON_PREFIX): return json.loads(raw[len(JSON_PREFIX):])
	return literal_eval(raw)


def _no_table(exc):
	return 'no such table' in str(exc).lower()


def _open(connect):
	dbcon = connect()
	return dbcon, dbcon.cursor()


def _close(dbcur, dbcon):
	try: dbcur.close()
	except: pass
	try: dbcon.close()
	except: pass


def _rows(dbcur, key):
	"""{'new': (value, date), 'old': (value, date)} for whichever of the two keys exist."""
	found = {}
	for row in dbcur.execute('''SELECT key, value, date FROM watched WHERE key IN (?, ?)''', (KEY_PREFIX + key, key)).fetchall():
		if isinstance(row, dict): k, v, d = row['key'], row['value'], row['date']
		else: k, v, d = row
		found['new' if k == KEY_PREFIX + key else 'old'] = (v, d)
	return found


def read_raw(connect, key):
	"""(stored_text, date) for key, or None. A row from an older version is converted first.

	Both keys exist only if an older Umbrella ran after this one (it never sees 'j:' rows):
	its row is then the newer one, unless it is older than ours."""
	dbcon, dbcur = _open(connect)
	try:
		try: found = _rows(dbcur, key)
		except OperationalError as exc:
			if _no_table(exc): return None
			raise
		new, old = found.get('new'), found.get('old')
		if not old: return new
		if new and (new[1] or 0) > (old[1] or 0):
			dbcur.execute('''DELETE FROM watched WHERE key=?''', (key,))
			dbcon.commit()
			return new
		value, date = old
		if value is not None:
			try: value = encode_value(literal_eval(value))
			except Exception: return new # unreadable old row: fall back to ours, else a miss
		dbcur.execute('''INSERT OR REPLACE INTO watched Values (?, ?, ?)''', (KEY_PREFIX + key, value, date))
		dbcur.execute('''DELETE FROM watched WHERE key=?''', (key,))
		dbcon.commit()
		return value, date
	finally: _close(dbcur, dbcon)


def read(connect, key):
	"""(value, date) for key, or None."""
	row = read_raw(connect, key)
	if row is None: return None
	return decode_value(row[0]), row[1]


def write_encoded(connect, key, encoded):
	dbcon, dbcur = _open(connect)
	try:
		dbcur.execute('''CREATE TABLE IF NOT EXISTS watched (key TEXT, value TEXT, date INTEGER, UNIQUE(key));''')
		dbcur.execute('''INSERT OR REPLACE INTO watched Values (?, ?, ?)''', (KEY_PREFIX + key, encoded, int(time())))
		dbcur.execute('''DELETE FROM watched WHERE key=?''', (key,))
		dbcon.commit()
	finally: _close(dbcur, dbcon)


def write(connect, key, obj):
	write_encoded(connect, key, encode_value(obj))


def write_text(connect, key, text):
	"""Store a value given as repr() text (or None), as older callers pass it."""
	write(connect, key, None if text is None else literal_eval(text))


def delete(connect, key):
	dbcon, dbcur = _open(connect)
	try:
		try: dbcur.execute('''DELETE FROM watched WHERE key IN (?, ?)''', (key, KEY_PREFIX + key))
		except OperationalError as exc:
			if _no_table(exc): return
			raise
		dbcon.commit()
	finally: _close(dbcur, dbcon)


def date(connect, key):
	"""The newest stored date for key, or None. Does not convert or decode the value."""
	dbcon, dbcur = _open(connect)
	try:
		try: found = _rows(dbcur, key)
		except OperationalError as exc:
			if _no_table(exc): return None
			raise
		dates = [row[1] for row in found.values()]
		return max(dates) if dates else None
	finally: _close(dbcur, dbcon)


def legacy_row(connect, key):
	"""The row for key as older code expects it: value as repr() text (or None)."""
	row = read_raw(connect, key)
	if row is None: return None
	value, stamp = row
	if value is not None and value.startswith(JSON_PREFIX): value = repr(decode_value(value))
	return {'key': key, 'value': value, 'date': stamp}

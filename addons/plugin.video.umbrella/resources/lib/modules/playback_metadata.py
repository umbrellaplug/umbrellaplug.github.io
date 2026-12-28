"""Normalize playback metadata without depending on Kodi."""
from json import loads
from urllib.parse import unquote


def loads_meta(value):
	"""Decode stored playback metadata.

	The window property is written with json.dumps, so it is read as plain JSON first.
	URL-decoding it first would turn Kodi's encoded Windows art paths (image://E%3a%5c...)
	into bare backslashes, which are invalid JSON escapes. The older quoted form is still
	accepted as a fallback. Raises ValueError/TypeError/AttributeError when undecodable.
	"""
	try: return loads(value)
	except (ValueError, TypeError): return loads(unquote(value.replace('%22', '\\"')))


def normalize(meta, **fallbacks):
	if isinstance(meta, str):
		try:
			meta = loads(meta)
		except (ValueError, TypeError):
			try:
				meta = loads(unquote(meta))
			except (ValueError, TypeError):
				meta = {}
	result = dict(meta) if isinstance(meta, dict) else {}
	for key, value in fallbacks.items():
		if result.get(key) in (None, '') and value not in (None, ''):
			result[key] = value
	return result

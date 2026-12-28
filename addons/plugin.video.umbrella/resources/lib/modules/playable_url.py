# -*- coding: utf-8 -*-
"""Decide whether a resolved source URL can be handed to Kodi's player.

Debrid services may return opaque download links with no file name, such as AllDebrid's
https://<host>.debrid.it/dl?file=<id> (since 4 Dec 2026). Requiring a video extension in the
URL rejected every such link, so playback failed on every source. A link is now refused only
when it names a file that is not a video (an archive, a web page and so on).
"""
from urllib.parse import urlsplit

# Hosts and add-ons whose playable links never carry a usable extension.
_ALWAYS_PLAYABLE = ('plex.direct:', 'torbox', 'tb-cdn', 'plugin://plugin.video.composite_for_plex')


def playable_url(url, video_extensions=None):
	if not url or not isinstance(url, str): return False
	lowered = url.lower()
	if any(ext in lowered for ext in (video_extensions or ())): return True
	if any(marker in url for marker in _ALWAYS_PLAYABLE): return True
	try: parts = urlsplit(url.split('|', 1)[0])
	except ValueError: return False
	if parts.scheme not in ('http', 'https') or not parts.netloc: return False
	# An opaque link: the last path segment names no file, so only the server knows the type.
	last_segment = parts.path.rstrip('/').rsplit('/', 1)[-1]
	return '.' not in last_segment

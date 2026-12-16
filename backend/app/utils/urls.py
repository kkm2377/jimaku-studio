"""자막 세션 매칭에 사용하는 URL 정규화."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

# Prime Video 는 진입 경로마다 /detail/<ID>/ref=... 꼬리가 달라집니다.
_REF_SEGMENT_RE = re.compile(r"/ref=[^/]*(?:/.*)?$")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_media_url(url: str) -> str:
    """URL을 세션 비교용 식별자로 정규화한다.

    YouTube URL은 영상 ID로 통일한다. 그 외 URL은 쿼리와 프래그먼트를 버리고,
    http/https 차이, 기본 포트, ``www.`` 접두어, 경로 끝 슬래시, Prime Video 의
    ``/ref=...`` 꼬리를 무시한 ``https://host/path`` 형태로 반환한다.
    """
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if not host:
            return url

        if host == "youtube.com" or host.endswith(".youtube.com"):
            video_id = parse_qs(parsed.query).get("v", [""])[0]
            if video_id:
                return f"youtube:{video_id}"

        if host == "youtu.be":
            video_id = parsed.path.strip("/")
            if video_id:
                return f"youtube:{video_id}"

        scheme = "https" if parsed.scheme in _DEFAULT_PORTS else parsed.scheme
        port = parsed.port
        port_part = "" if port is None or port == _DEFAULT_PORTS.get(parsed.scheme) else f":{port}"
        path = _REF_SEGMENT_RE.sub("", parsed.path).rstrip("/")
        return f"{scheme}://{host}{port_part}{path}"
    except Exception:
        return url

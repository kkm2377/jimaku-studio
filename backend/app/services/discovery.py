"""LAN 에서 서버를 찾는 Bonjour(mDNS) 광고.

IP 는 DHCP 로 바뀝니다. 그래서 다른 기기에서 접속할 때마다 IP 를 다시
입력해야 했습니다. Bonjour 로 이름을 광고하면 ``http://jimaku.local:<포트>``
이 계속 그대로 통하고, 재부팅 후에도 설정이 필요 없습니다.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import threading

logger = logging.getLogger(__name__)

SERVICE_NAME = "Jimaku"
SERVICE_TYPE = "_jimaku._tcp.local."
LOCAL_NAME = "jimaku.local"
# DHCP 로 IP 가 바뀌면 광고한 주소가 틀어집니다. 실제로 재부팅 뒤
# 192.168.3.10 으로 광고해 두고 본체는 192.168.3.7 로 바뀌어,
# jimaku.local 이 죽은 주소를 가리킨 적이 있습니다. 그래서 주기적으로
# 확인하고 바뀌었으면 다시 광고합니다.
RECHECK_INTERVAL_SECONDS = 60.0

_zeroconf = None
_advertised = False
_advertised_ip = ""
_lock = threading.Lock()
_monitor_thread = None
_monitor_stop = threading.Event()


def _pick_ip() -> str:
    """LAN 인터페이스의 IPv4 를 찾습니다 (127.0.0.1 은 제외)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # 외부로 패킷을 보내지 않고 라우팅 테이블만 참조합니다.
        probe.connect(("8.8.8.8", 80))
        ip = probe.getsockname()[0]
        return "" if ip.startswith("127.") else ip
    except OSError:
        return ""
    finally:
        probe.close()


def publish() -> bool:
    """Bonjour 로 서버를 광고합니다. 실패해도 서버 기동은 막지 않습니다."""
    with _lock:
        check_and_refresh_locked()
        _ensure_monitor_locked()
        return _advertised


def _advertised_port() -> int:
    """서버가 실제로 쓰는 포트(PORT 설정)를 광고합니다."""
    from ..config import settings

    return int(settings.port)


def _register_locked(ip: str) -> bool:
    """호출자가 _lock 을 잡고 있어야 합니다."""
    global _zeroconf, _advertised, _advertised_ip
    try:
        from zeroconf import ServiceInfo, Zeroconf
    except ImportError:
        logger.info("zeroconf 가 없어 Bonjour 광고를 생략합니다")
        return False
    zc = None
    try:
        info = ServiceInfo(
            SERVICE_TYPE,
            f"{SERVICE_NAME}.{SERVICE_TYPE}",
            addresses=[socket.inet_aton(ip)],
            port=_advertised_port(),
            properties={"path": "/", "name": SERVICE_NAME},
            server=f"{LOCAL_NAME}.",
        )
        # interfaces 를 지정하지 않으면 모든 IPv4 인터페이스를 씁니다.
        # (IPVersion.All 을 넘기면 list 를 요구한다는 오류가 납니다)
        zc = Zeroconf()
        zc.register_service(info, allow_name_change=True)
        _teardown_locked()
        _zeroconf, _advertised, _advertised_ip = zc, True, ip
        logger.info("Bonjour 광고: http://%s:%d (%s)", LOCAL_NAME, _advertised_port(), ip)
        return True
    except Exception as exc:  # pragma: no cover - 환경 의존
        logger.warning("Bonjour 광고 실패(서버는 계속 동작): %s", exc)
        # 감시 스레드가 60초마다 다시 시도하므로 실패한 인스턴스를 닫지 않으면 소켓이 쌓입니다.
        if zc is not None:
            try:
                zc.close()
            except Exception:
                pass
        return False


def check_and_refresh_locked() -> bool:
    """호출자가 _lock 을 잡고 있어야 합니다.

    지금 LAN IP 와 광고한 IP 가 다르면 다시 광고합니다. 네트워크가 늦게
    붙어 시작 때 광고를 못 했어도, 붙는 대로 광고합니다.
    """
    global _advertised
    ip = _pick_ip()
    if not ip:
        if not _advertised:
            logger.info("LAN IP 를 찾지 못해 Bonjour 광고를 생략합니다")
        return False
    if _advertised and ip == _advertised_ip:
        return True
    if _advertised:
        logger.info("LAN IP 변경 감지 (%s → %s) — Bonjour 다시 광고합니다", _advertised_ip, ip)
    return _register_locked(ip)


def check_and_refresh() -> bool:
    """주기 감시와 테스트에서 쓰는 진입점입니다."""
    with _lock:
        return check_and_refresh_locked()


def advertised_ip() -> str:
    """현재 광고 중인 IP 입니다 (없으면 빈 문자열).

    쓰기 요청마다 미들웨어가 부르므로 잠금을 잡지 않습니다. 재광고는 잠금을 쥔 채
    Zeroconf 등록으로 1~2초 막히는데, 그동안 이벤트 루프가 멈추면 안 됩니다.
    광고하지 않는 동안 ``_advertised_ip`` 는 항상 빈 문자열입니다.
    """
    return _advertised_ip


def _teardown_locked() -> None:
    """호출자가 _lock 을 잡고 있어야 합니다."""
    global _zeroconf, _advertised, _advertised_ip
    if _zeroconf is not None:
        try:
            _zeroconf.unregister_all_services()
            _zeroconf.close()
        except Exception:
            pass
    _zeroconf, _advertised, _advertised_ip = None, False, ""


def _monitor_loop() -> None:
    while not _monitor_stop.wait(RECHECK_INTERVAL_SECONDS):
        try:
            check_and_refresh()
        except Exception as exc:
            logger.debug("[Bonjour] 감시 루프 갱신 예외 무시: %s", exc)


def _ensure_monitor_locked() -> None:
    """호출자가 _lock 을 잡고 있어야 합니다."""
    global _monitor_thread
    if _monitor_thread is not None and _monitor_thread.is_alive():
        return
    _monitor_stop.clear()
    _monitor_thread = threading.Thread(
        target=_monitor_loop, name="jimaku-bonjour-monitor", daemon=True,
    )
    _monitor_thread.start()


def unpublish() -> None:
    global _monitor_thread
    _monitor_stop.set()
    with _lock:
        _teardown_locked()
        _monitor_thread = None


async def publish_async() -> None:
    await asyncio.to_thread(publish)

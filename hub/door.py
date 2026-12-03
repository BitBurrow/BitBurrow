import asyncio
import base64
from datetime import datetime as DateTime, timezone as TimeZone
import logging
import importlib.metadata
import ipaddress
import json
import miniupnpc
from nicegui import ui, Event
import os
import pwd
import sqlalchemy
from sqlmodel import Session, select, update
import tempfile
import urllib.parse
import hub.db as db
import hub.net as net
import hub.uif as uif
import hub.util as util

Berror = util.Berror
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)  # will be throttled by handler log level (file, console)
base_upnp_changed = Event[int]()
upnp_discovery_timeouts: dict[int, tuple[DateTime, asyncio.TimerHandle]] = dict()
upnp_watchers = dict()


async def wait_for_capture_ready(
    pcap_path: str, task: asyncio.Task[str], timeout: float = 15.0
) -> None:
    """Wait until tcpdump has written the pcap global header."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if task.done():
            await task
            raise Berror("B70180 tcpdump exited before capture became ready")
        try:
            if os.path.getsize(pcap_path) >= 24:
                return
        except FileNotFoundError:
            pass
        await asyncio.sleep(0.05)
    raise Berror(f"B70181 tcpdump did not become ready within {timeout:g} seconds")


async def upnpc_outbound_discovery_packets(interface: str = 'any') -> bytes:
    """Using tcpdump, capture UPnP discovery (miniupnpc 2.3.3 should be 4 packets, 783 bytes)"""

    def do_upnp_discovery() -> int:
        """Return the number of UPnP devices discovered."""
        upnp = miniupnpc.UPnP()
        upnp.discoverdelay = 2000  # max time in ms to wait for UPnP response
        try:
            discovered_count = upnp.discover()
        except Exception as e:
            if e.args == ('Success',):
                return 0  # miniupnpc quirk raises Exception('Success') for 0 devices
            raise Berror(f"B79051 UPnP discovery failed: {e!r}")
        if not isinstance(discovered_count, int):
            raise Berror(f"B79052 invalid UPnP discovery result: {discovered_count!r}")
        return discovered_count

    os_user = pwd.getpwuid(os.getuid()).pw_name
    with tempfile.TemporaryDirectory() as pcap_dir:
        pcap_path = os.path.join(pcap_dir, 'discovery.pcap')
        args = [
            'sudo',
            'tcpdump',
            f'--relinquish-privileges={os_user}',  # make temp file readable by os_user
            f'--interface={interface}',
            '-n',
            '--packet-buffered',  # write packets directly to the file
            '-w',
            pcap_path,
            'udp and dst port 1900 and (host 239.255.255.250 or ip6 multicast)',
        ]
        stop_event = asyncio.Event()
        tcpdump_task = asyncio.create_task(
            net.run_external_until_event(args, stop_event, stop_delay=1.0)
        )
        discovery_task: asyncio.Task[int] | None = None
        primary_e: BaseException | None = None
        try:
            await wait_for_capture_ready(pcap_path, tcpdump_task)
            discovery_task = asyncio.create_task(asyncio.to_thread(do_upnp_discovery))
            try:
                devices_found = await asyncio.shield(discovery_task)
            except asyncio.CancelledError:
                await discovery_task
                raise
            if devices_found != 0:
                logger.warning(f"B59401 found {devices_found} UPnP devices on hub (should be 0)")
        except BaseException as e:
            primary_e = e
            raise
        finally:
            stop_event.set()
            try:
                await tcpdump_task
            except BaseException as cleanup_e:
                if primary_e is None:
                    raise
                logger.warning(f"B70165 cleanup failed: {primary_e!r}: {cleanup_e!r}")
        try:
            with open(pcap_path, 'rb') as pcap_file:
                pcap = pcap_file.read()
                pcap_len = len(pcap)
                if pcap_len < 50 or pcap_len > 3000:
                    raise Berror(f"B70160 invalid packet capture size: {pcap_len}")
                else:
                    logger.info(f"B25443 UPnP capture successful; pcap file is {pcap_len} bytes")
        except OSError as e:
            raise Berror(f"B70166 could not read pcap file: {e!r}")
        return pcap


async def check_for_new_upnpc_client() -> None:
    path = 'upnp_discovery_pcap'
    try:
        upnp_client_version = importlib.metadata.version('miniupnpc')
        if db.get_blob(path, upnp_client_version) is not None:  # same client version
            return
        logger.info(f"B26320 gathering UPnP discovery packets, UPnP library {upnp_client_version}")
        pcap = await upnpc_outbound_discovery_packets()
        try:
            db.set_blob(path, pcap, upnp_client_version)
        except Berror as e:
            if db.get_blob(path, upnp_client_version) is None:
                raise
            logger.info(f"B70167 UPnP worker conflict: {upnp_client_version}, {e!r}")
    except (Berror, importlib.metadata.PackageNotFoundError, OSError) as e:
        logger.warning(str(e))


###
### UPnP
###


def get_upnp_discovery_task(base_id: int) -> db.BaseTask | None:
    """Return the latest UPnP query, including a queued or unfinished one."""
    with Session(db.engine) as session:
        statement = (
            select(db.BaseTask)
            .where(db.BaseTask.base_id == base_id, db.BaseTask.method == 'discover_upnp')
            .order_by(db.BaseTask.id.desc())
            .limit(1)
        )
        return session.exec(statement).first()


def set_upnp_igd_result(base_id: int, upnp_igd_url: str) -> None:
    """Store a completed UPnP discovery result and its completion time."""
    with Session(db.engine) as session:
        base = session.get(db.Base, base_id)
        if base is None:
            raise Berror(f"B60562 base {base_id} not found")
        base.upnp_igd_url = upnp_igd_url
        base.upnp_igd_date = DateTime.now(TimeZone.utc)
        session.add(base)
        session.commit()


def timeout_upnp_discovery(task_id: int, base_id: int) -> bool:
    """Fail an unfinished UPnP discovery task. Return true iff it was unfinished."""
    now = DateTime.now(TimeZone.utc)
    with Session(db.engine) as session:
        task = session.get(db.BaseTask, task_id)
        if task is None or task.base_id != base_id or task.method != 'discover_upnp':
            raise Berror(f"B60563 invalid UPnP discovery task {task_id}")
        statement = (
            sqlalchemy.update(db.BaseTask)
            .where(db.BaseTask.id == task_id)
            .where(db.BaseTask.base_id == base_id)
            .where(
                db.BaseTask.status.in_(
                    [db.BaseTaskStatus.QUEUED, db.BaseTaskStatus.ASSIGNED],
                ),
            )
            .values(status=db.BaseTaskStatus.FAILED, finished_at=now)
        )
        result = session.exec(statement)
        if result.rowcount != 1:
            session.rollback()
            return False
        newer_query = select(db.BaseTask.id).where(  # two discovery tasks can coexist
            db.BaseTask.base_id == base_id,
            db.BaseTask.method == 'discover_upnp',
            db.BaseTask.id > task_id,
        )
        session.exec(
            update(db.Base)
            .where(db.Base.id == base_id, ~newer_query.exists())
            .values(upnp_igd_url='failed', upnp_igd_date=now)
        )
        session.commit()
        return True


###
### UPnP discovery tasks and results
###


def schedule_upnp_discovery_timeout(task: db.BaseTask, subd: str) -> None:
    if scheduled := upnp_discovery_timeouts.pop(task.id, None):
        scheduled[1].cancel()
    queued = task.status == db.BaseTaskStatus.QUEUED
    started = task.created_at if queued else task.assigned_at or task.created_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=TimeZone.utc)
    seconds = 300 if queued else 600
    age = max(0, (DateTime.now(TimeZone.utc) - started).total_seconds())
    # use stored dates only to recover elapsed time, then wait on the loop's monotonic clock
    timer = asyncio.get_running_loop().call_later(
        max(0, seconds - age), on_upnp_discovery_timeout, task.id, task.base_id, subd, queued
    )
    upnp_discovery_timeouts[task.id] = (task.created_at, timer)


def on_upnp_discovery_timeout(task_id: int, base_id: int, subd: str, queued: bool = False) -> None:
    scheduled = upnp_discovery_timeouts.pop(task_id, None)
    task = db.get_task(task_id)
    if (
        task is None
        or task.base_id != base_id
        or task.method != 'discover_upnp'
        or (scheduled is not None and scheduled[0] != task.created_at)
    ):
        return
    if queued and task.status == db.BaseTaskStatus.ASSIGNED:
        schedule_upnp_discovery_timeout(task, subd)
        return
    if timeout_upnp_discovery(task_id, base_id):
        logger.info(f"B60568 base {subd} UPnP discovery task {task_id} timed out")
        base_upnp_changed.emit(base_id)


def discover_upnp(base: db.Base, *, again: bool = False) -> None:
    """Reuse a pending query or queue discovery, with one timeout shared by all tabs."""
    if base.adopt_state() < 'adopt6e':
        return
    task = get_upnp_discovery_task(base.id)
    if task is None or task.status not in (db.BaseTaskStatus.QUEUED, db.BaseTaskStatus.ASSIGNED):
        if not again and base.upnp_igd_url not in ('', 'untried'):
            return
        try:
            pcap = db.get_blob('upnp_discovery_pcap')
            if not pcap:
                raise Berror("B60561 UPnP discovery packet capture is unavailable")
            task_id = db.enqueue_task(
                base_id=base.id,
                method='discover_upnp',
                args={'pcap': base64.b64encode(pcap).decode('ascii')},
                priority=8,
                dedupe=7,
            )
            task = db.get_task(task_id)
            if task is None:
                return
        except Berror as e:
            logger.warning(str(e))
            set_upnp_igd_result(base.id, 'failed')
            base_upnp_changed.emit(base.id)
            return
    scheduled = upnp_discovery_timeouts.get(task.id)
    if scheduled is None or scheduled[0] != task.created_at:
        schedule_upnp_discovery_timeout(task, base.subd)
    base_upnp_changed.emit(base.id)


def parse_upnp_discovery_result(output: str) -> tuple[str, list[dict[str, str]], int]:
    """Return the selected control URL, valid IGDs, and discovery response count."""

    def canonical_ip(value: str) -> str:
        # '192%2e168%2E1%2e42%eth0.2' → '192.168.1.42'
        # '2001:0DB8:0000:0000:0000:FF00:0018:1234' → '2001:db8::ff00:18:1234'
        value = urllib.parse.unquote(value).split('%', 1)[0]
        return str(ipaddress.ip_address(value))

    result = json.loads(output)
    if not isinstance(result, dict) or not isinstance(result.get('igds'), list):
        raise Berror(f"B04436 invalid result {result}")
    response_count = result.get('response_count', len(result['igds']))
    if type(response_count) is not int or not 0 <= response_count <= 10_000:
        raise Berror(f"B80519 invalid response count {response_count}")
    if gateway := result.get('gateway'):
        gateway = canonical_ip(gateway)
    igds: list[dict[str, str]] = list()
    seen_control_urls: set[str] = set()
    for item in result['igds'][:32]:
        if not isinstance(item, dict):
            continue
        location = item.get('location')
        control_url = item.get('control_url')
        if not isinstance(location, str) or not isinstance(control_url, str):
            continue
        if len(location) > 2048 or len(control_url) > 2048:
            continue
        location_parts = urllib.parse.urlsplit(location)
        control_parts = urllib.parse.urlsplit(control_url)
        if (
            location_parts.scheme not in ('http', 'https')
            or control_parts.scheme not in ('http', 'https')
            or not location_parts.hostname
            or not control_parts.hostname
            or control_parts.username is not None
            or control_parts.password is not None
            or any(ord(c) < 32 for c in location + control_url)
        ):
            continue
        try:
            controller_ip = canonical_ip(control_parts.hostname)
        except ValueError:
            continue
        if control_url in seen_control_urls:
            continue
        seen_control_urls.add(control_url)
        igds.append(
            {
                'location': location,
                'control_url': control_url,
                'controller_ip': controller_ip,
            }
        )
    if not igds:
        return 'unavailable', igds, response_count
    selected = next(
        (igd for igd in igds if gateway and igd['controller_ip'] == gateway),
        igds[0],
    )
    return selected['control_url'], igds, response_count


class UpnpDiscoveryTaskResult:
    def __init__(self, output: str, ok: bool, subd: str, ip: str) -> None:
        self.output = output
        self.ok = ok
        self.upnp_igd_url = 'failed'
        if not ok:
            return
        try:
            self.upnp_igd_url, upnp_igds, responses = parse_upnp_discovery_result(output)
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            self.ok = False
            self.output = f"B60565 invalid UPnP discovery result: {e}"
            return
        e = f"B98223 got {responses} UPnP discovery response{'s' if responses != 1 else ''}"
        logger.info(util.front_berror_code(e, subd, ip))
        for igd in upnp_igds:
            selected = ' (selected)' if igd['control_url'] == self.upnp_igd_url else ''
            e = f"B60566 UPnP IGD control URL: {igd['control_url']}{selected}"
            logger.info(util.front_berror_code(e, subd, ip))

    def finish(self, base) -> None:
        base.upnp_igd_url = self.upnp_igd_url
        base.upnp_igd_date = DateTime.now(TimeZone.utc)


def on_upnp_discovery_finished(task_id: int, base_id: int) -> None:
    if scheduled := upnp_discovery_timeouts.pop(task_id, None):
        scheduled[1].cancel()
    base_upnp_changed.emit(base_id)  # subscribers read only after the result is committed


###
### Setup-page UPnP status
###


def refresh_upnp_animations():
    for base_id in {bid for bid, visible in upnp_watchers.values() if visible()}:
        base_upnp_changed.emit(base_id)


def refresh_upnp_result_ages():
    for base_id in {bid for bid, visible in upnp_watchers.values() if visible(pending=False)}:
        base_upnp_changed.emit(base_id)


class UpnpSetup:
    def __init__(self, client, base, aid, get_messages, is_adopt_tab_open, set_activity_status):
        self.client = client
        self.base = base
        self.aid = aid
        self.get_messages = get_messages
        self.is_adopt_tab_open = is_adopt_tab_open
        self.set_activity_status = set_activity_status
        self.upnp_status_label = None
        self.upnp_pending = False
        upnp_watchers[client.id] = (base.id, self.upnp_status_visible)
        client.on_delete(lambda: upnp_watchers.pop(client.id, None))

    def upnp_result_text(self, current_base: db.Base) -> str:
        result = current_base.upnp_igd_url
        messages = self.get_messages()
        if result in ('', 'untried'):
            return messages['untried']
        available = (
            result.startswith(('http://', 'https://')) and urllib.parse.urlsplit(result).hostname
        )
        if available:
            status = 'available'
        elif result == 'unavailable':  # no UPnP
            status = 'unavailable'
        else:
            status = 'failed'  # UPnP availability unknown
        attempted = current_base.upnp_igd_date
        if attempted.tzinfo is None:
            attempted = attempted.replace(tzinfo=TimeZone.utc)
        d = uif.human_duration(DateTime.now(TimeZone.utc) - attempted, positive_only=True)
        return messages[status].format(duration="just now" if d == '–' else f"{d} ago")

    def on_upnp_status_refresh(self, changed_base_id):
        obj = self.upnp_status_label
        if obj is None or obj.is_deleted or changed_base_id != self.base.id:
            return
        with db.base_by_subd(self.base.subd, self.aid) as current_base:
            if current_base is None:
                self.upnp_pending = False
                self.set_activity_status(obj, "The base router could not be found.", False)
                return
        messages = self.get_messages()
        if current_base.adopt_state() < 'adopt6e':
            self.upnp_pending = False
            self.set_activity_status(obj, messages['not_connected'], False)
            return
        task = get_upnp_discovery_task(self.base.id)
        self.upnp_pending = task is not None and task.status in (
            db.BaseTaskStatus.QUEUED,
            db.BaseTaskStatus.ASSIGNED,
        )
        if self.upnp_pending:
            message = messages['checking']
        else:
            message = self.upnp_result_text(current_base)
        self.set_activity_status(obj, message, self.upnp_pending)

    def door_way(self, value=None):
        methods = {  # must match YAML; search: tag_door_method_list
            'UPnP': db.DoorType.UPNP,
            'Manual': db.DoorType.MANUAL,
            'Replace': db.DoorType.DIRECT,
            'Skip': db.DoorType.NONE,
        }
        with db.base_by_subd(self.base.subd, self.aid) as current_base:
            if current_base is None:
                return None
            if value is not None:
                if value not in methods:
                    logger.error(f"B91554 missing method {value!r}; search: tag_door_method_list")
                    return None  # leave the saved choice unchanged
                current_base.door_way = methods[value]
            return {method: label for label, method in methods.items()}.get(current_base.door_way)

    def check_upnp(self, again=False):
        with db.base_by_subd(self.base.subd, self.aid) as current_base:
            should_discover = current_base is not None and (
                again or current_base.door_way == db.DoorType.UPNP
            )
        if should_discover:
            discover_upnp(current_base, again=again)
        self.on_upnp_status_refresh(self.base.id)

    def set_upnp_status_label(self, obj):
        self.upnp_status_label = obj

    def is_upnp_step_open(self):
        return (
            self.upnp_status_label is not None
            and not self.upnp_status_label.is_deleted
            and self.is_adopt_tab_open()
            and any(
                isinstance(parent, ui.stepper) and parent.value == 'door_upnp'
                for parent in self.upnp_status_label.ancestors()
            )
        )

    def on_upnp_adoption_refresh(self, changed_base_id):
        if changed_base_id == self.base.id and self.is_upnp_step_open():
            self.check_upnp()

    def upnp_status_visible(self, *, pending=True):
        return (
            self.upnp_pending == pending
            and self.client.has_socket_connection
            and self.is_upnp_step_open()
        )

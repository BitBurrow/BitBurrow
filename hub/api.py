import asyncio
import base64
import contextlib
import contextvars
from datetime import datetime as DateTime, timedelta as TimeDelta, timezone as TimeZone
from fastapi import APIRouter, Request, HTTPException, status, Body
from fastapi.responses import Response, PlainTextResponse
from pydantic import BaseModel
import nicegui
import fastapi_jsonrpc as jsonrpc
import hashlib
import ipaddress
import json
import os
import logging
import re
import urllib.parse
from sqlmodel import Field
from starlette.concurrency import run_in_threadpool
import starlette.convertors
from typing import Any
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric import rsa
import hub.db as db
import hub.config as conf
import hub.login_key as lk
import hub.uif as uif
import hub.util as util

Berror = db.Berror
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)  # will be throttled by handler log level (file, console)
active_long_polls = 0
active_long_polls_lock = asyncio.Lock()
base_adoption_changed = nicegui.Event[int]()  # the API and UI must run in the same worker process
base_upnp_changed = nicegui.Event[int]()
upnp_discovery_timeouts: dict[int, tuple[DateTime, asyncio.TimerHandle]] = dict()
adopt5c_code_time_left = nicegui.Event[int]()

adopt5l_route = '/5l/{subd}'  # download adopt5p.sh  (list of adopt stages in class Base())
log_err_route = '/er/{subd}'  # errors from base router
jsonrpc_route = '/api/v1'
router = APIRouter()

###
### adoption endpoints--file downloads (no authentication)
###


@nicegui.app.exception_handler(Berror)
async def handle_berror(request: Request, exc: Berror) -> Response:
    subd = request.path_params.get('subd') or request.query_params.get('subd')
    subd = lk.sanitize_subd(subd) if subd else '(unknown)'
    ip_address = request.client.host if request.client else '(unknown)'
    logger.error(util.front_berror_code(exc, subd, ip_address))
    return Response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        headers={'Cache-Control': 'no-store'},
    )


@router.get(adopt5l_route, response_class=PlainTextResponse)
def get_adopt5l(request: Request, subd: str) -> PlainTextResponse:
    file_path = os.path.join(util.project_root_path, 'hub/adopt5p.sh')
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()
    except FileNotFoundError:
        logger.error(f"B98850 cannot open: {file_path}")
        raise HTTPException(status_code=500, detail="Internal Server Error")
    target_xver, tree = db.get_adopt5l_version(subd)  # exception if subd does not exist
    paths = util.tree_paths(tree)
    script_cver = paths['base.lua'].get('cver')
    dkjson_cver = paths['dkjson.lua'].get('cver')
    hub_url = conf.base_url()
    dkjson_url = f'{hub_url}/{dkjson_cver}/base/dkjson.lua' if dkjson_cver else ''
    ip_address = request.client.host if request.client else '(unknown)'
    content = (
        content.replace('{api_url}', hub_url + jsonrpc_route)
        .replace('{script_url}', f'{hub_url}/{script_cver}/base/base.lua')
        .replace('{dkjson_url}', f'{hub_url}/{dkjson_cver}/base/dkjson.lua')
        .replace('{target_xver}', target_xver)
        .replace('{log_err_route}', hub_url + log_err_route.format(subd=subd))
        .replace('{ott_filename}', db.ott_filename(subd))
        .replace('{subd}', subd)
    )
    logger.info(f"B28592 base {subd} completed adopt5l from {ip_address}")
    return PlainTextResponse(content, headers={'Cache-Control': 'no-store'})


class CverConvertor(starlette.convertors.StringConvertor):
    regex = '[0-9][0-9a-z]{6}'  # good through the year 2659; avoid user paths like '/welcome'


starlette.convertors.register_url_convertor('is_cver', CverConvertor())  # check if it is a cver


@router.get('/{cver:is_cver}/{path:path}')
def get_base_release_file(cver: str, path: str) -> Response:
    if not path.startswith('base/'):
        raise HTTPException(status_code=404)
    content = db.get_blob(path, cver)
    if content is None:
        raise HTTPException(status_code=404)
    return Response(
        content=content,
        media_type='application/json' if path == 'base/tree.json' else 'application/octet-stream',
        headers={'Cache-Control': 'public, max-age=31536000, immutable'},
    )


@router.post(log_err_route)
async def log_error(subd: str, request: Request) -> Response:
    subd = lk.sanitize_subd(subd)
    body_unsafe = await request.body()
    body_text = body_unsafe[:900].decode('utf-8', errors='replace')
    disp = ''.join(c if c.isprintable() and c not in '\r\n\t' else repr(c)[1:-1] for c in body_text)
    if re.match(r'^B[0-9]{5} ', disp):  # begins with a Berror code
        message = f"{disp[0:7]}base {subd} {disp[7:]}"  # front Berror code
        timeout_markers = (
            '504 Gateway Time-out',
            '504 Gateway Timeout',
            'upstream timed out',
            'Operation timed out',
            'Connection timed out',
            'curl: (28)',
        )
        if disp[1:6] == '64445' and any(marker in message for marker in timeout_markers):
            # Berror code 64445 in base.lua is a ping failure of some sort
            db.record_long_poll_timeout(subd)
            return  # already logged above; don't log the "ping rejected: ..."
    else:
        message = f"base {subd} {disp}"
    if message[0] == 'B' and message[1:6] == '20392':
        logger.info(message)  # INFO for base daemon startup message
    elif message[0] == 'B' and message[1:6] == '82691':
        logger.info(message)  # INFO for base "curl failed ..."
    elif message[0] == 'B' and message[1:6] == '84526':
        logger.info(message)  # INFO for base IPv6 issues
    else:
        logger.warning(message)  # other client errors are warnings here
    return Response(status_code=status.HTTP_204_NO_CONTENT)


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
        max(0, seconds - age), timeout_upnp_discovery, task.id, task.base_id, subd, queued
    )
    upnp_discovery_timeouts[task.id] = (task.created_at, timer)


def timeout_upnp_discovery(task_id: int, base_id: int, subd: str, queued: bool = False) -> None:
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
    if db.timeout_upnp_discovery(task_id, base_id):
        logger.info(f"B60568 base {subd} UPnP discovery task {task_id} timed out")
        base_upnp_changed.emit(base_id)


def discover_upnp(base: db.Base, *, again: bool = False) -> None:
    """Reuse a pending query or queue discovery, with one timeout shared by all tabs."""
    if base.adopt_state() < 'adopt6e':
        return
    task = db.get_upnp_discovery_task(base.id)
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
            db.set_upnp_igd_result(base.id, 'failed')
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


###
### JSON-RPC set-up
###

rpc_error_context = contextvars.ContextVar('rpc_error_context')


class BitBurrowEntrypoint(jsonrpc.Entrypoint):
    async def handle_exception(self, exc: Exception) -> dict:
        if isinstance(exc, Berror):
            context = rpc_error_context.get()
            request = context.http_request
            params = context.raw_request.get('params', {})
            subd = params.get('subd') if isinstance(params, dict) else None
            subd = lk.sanitize_subd(subd) if isinstance(subd, str) else '(unknown)'
            ip_address = request.client.host if request.client else '(unknown)'
            logger.error(util.front_berror_code(exc, subd, ip_address))
            # keep the JSON-RPC error envelope while marking the HTTP request as failed
            context.http_response.status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
            context.http_response.headers['Cache-Control'] = 'no-store'
            return jsonrpc.InternalError().get_resp()
        return await super().handle_exception(exc)


@contextlib.asynccontextmanager
async def preserve_rpc_error_context(context):
    # fastapi-jsonrpc clears its own context before calling the exception handler
    token = rpc_error_context.set(context)
    try:
        yield
    finally:
        rpc_error_context.reset(token)


jsonrpc_entrypoint = BitBurrowEntrypoint(jsonrpc_route, middlewares=[preserve_rpc_error_context])
task_result_processors = {'discover_upnp': UpnpDiscoveryTaskResult}


class BaseResult(BaseModel):
    subd: str
    status: str
    task_id: str | None = None
    task_method: str | None = None
    task_args: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: int | None = None


class BaseError(jsonrpc.BaseError):
    MESSAGE = "Error"


###
### JSON-RPC method adopt6c--accept auth_pubkey
###


@jsonrpc_entrypoint.method(errors=[BaseError])
def adopt6c(
    request: Request,
    subd: str = Body(...),
    token: str = Body(...),
    auth_pubkey: str = Body(...),
) -> BaseResult:
    ip = request.client.host if request.client else "(unknown)"
    try:
        # authenticate
        lsid, aid, kind = db.get_account_by_token(token, db.LoginSessionKind.BASE_OTT)
        # verify subd
        base = db.get_base_by_ott_id(lsid)
        if base.subd != subd:
            raise Berror(f"B88940 subd mismatch for OTT {lsid} ({base.subd} != {subd})")
        # validate auth_pubkey before storing it
        try:
            public_key = serialization.load_pem_public_key(auth_pubkey.encode("utf-8"))
        except Exception as e:
            raise Berror(f"B35036 invalid auth_pubkey ({e})")
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise Berror(f"B42858 auth_pubkey is {type(public_key)}; need rsa.RSAPublicKey")
        if public_key.key_size < 2048:
            raise Berror("B99756 auth_pubkey too small")
        # store public keys
        db.store_adopt6c_pubkey(base.id, auth_pubkey)
        loop = nicegui.core.loop  # dispatch UI callbacks from this worker onto the main loop
        if loop is not None:
            loop.call_soon_threadsafe(base_adoption_changed.emit, base.id)
    except (Berror, db.CredentialsError) as e:
        logger.warning(f"{e} (base {subd} at {ip})")
        raise BaseError("B87908 invalid adopt6c request")  # for security, give generic API response
    else:
        logger.info(f"B70924 base {subd} completed adopt6c from {ip}")
    # keep OTT valid until client confirms handshake; search: tag_invalidate_base_ott
    return BaseResult(subd=subd, status="ok")


###
### JSON-RPC method ping--regular check-in from managed router
###

nonce_cache = dict()


def json_string_unescape(value: str) -> str:
    try:
        return json.loads('"' + value + '"')
    except Exception as e:
        raise Berror(f"B23026 invalid quoted string ({e})")


def parse_signature_input(signature_input: str) -> tuple[int, str, str, str]:
    def get_param(params: str, name: str, quoted: bool = False) -> str:
        if quoted:
            match = re.search(rf'(?:^|;){name}="((?:[^"\\]|\\.)*)"(?:;|$)', params)
        else:
            match = re.search(rf'(?:^|;){name}=(\d+)(?:;|$)', params)
        if not match:
            raise Berror(f"B78395 missing {name}")
        return match.group(1)

    prefix = 'sig1=('
    if not signature_input.startswith(prefix):
        raise Berror("B64394 invalid Signature-Input prefix")
    end = signature_input.find(')')
    if end == -1:
        raise Berror("B13246 invalid Signature-Input format")
    expected = '"@method" "@authority" "@target-uri" "content-type" "content-digest" "date"'
    if expected != signature_input[len(prefix) : end]:
        raise Berror("B78346 unexpected covered components")
    params = signature_input[end + 1 :]
    created = int(get_param(params, 'created'))
    keyid = json_string_unescape(get_param(params, 'keyid', quoted=True))
    nonce = json_string_unescape(get_param(params, 'nonce', quoted=True))
    alg = json_string_unescape(get_param(params, 'alg', quoted=True))
    if len(keyid) > 256:
        raise Berror("B22403 keyid too long")
    if not nonce or len(nonce) > 128:
        raise Berror("B22402 invalid nonce")
    return created, keyid, nonce, alg


def parse_signature_header(signature_header: str) -> bytes:
    match = re.fullmatch(r'sig1=:([A-Za-z0-9+/=]+):', signature_header.strip())
    if not match:
        raise Berror("B33176 invalid Signature header")
    try:
        return base64.b64decode(match.group(1), validate=True)
    except Exception as e:
        raise Berror(f"B56110 invalid signature encoding ({e})")


def build_content_digest_header(body: bytes) -> str:
    digest = hashlib.sha256(body).digest()
    digest_b64 = base64.b64encode(digest).decode('ascii')
    return f'sha-256=:{digest_b64}:'


def consume_nonce(nonce: str, now: int, ttl_seconds: int) -> bool:
    expired = [k for k, v in nonce_cache.items() if v < now]
    for k in expired:
        del nonce_cache[k]
    if nonce in nonce_cache:
        return False
    nonce_cache[nonce] = now + ttl_seconds
    return True


def build_signature_base(
    method: str,
    authority: str,
    target_uri: str,
    created: int,
    keyid: str,
    nonce: str,
    alg: str,
    content_digest_header: str,
    date_header: str,
) -> str:
    signature_params = (
        '("@method" "@authority" "@target-uri" "content-type" "content-digest" "date")'
        f';created={created}'
        f';keyid="{keyid}"'
        f';nonce="{nonce}"'
        f';alg="{alg}"'
    )
    return (
        f'"@method": {method.upper()}\n'
        f'"@authority": {authority}\n'
        f'"@target-uri": {target_uri}\n'
        f'"content-type": application/json\n'
        f'"content-digest": {content_digest_header}\n'
        f'"date": {date_header}\n'
        f'"@signature-params": {signature_params}'
    )


def verify_signature_bytes(
    signature: bytes,
    signature_base: str,
    auth_pubkey_pem: str,
    alg: str,
) -> None:
    if alg == 'rsa-pss-sha512':
        hash_alg = hashes.SHA512()
        salt_length = 64
    elif alg == 'rsa-pss-sha256':
        raise Berror("B89126 rsa-pss-sha256 fallback is disabled")
    else:
        raise Berror(f"B17925 unsupported alg {alg}")
    try:
        public_key = serialization.load_pem_public_key(auth_pubkey_pem.encode('utf-8'))
    except Exception as e:
        raise Berror(f"B40573 invalid public key ({e})")
    try:
        public_key.verify(
            signature,
            signature_base.encode('utf-8'),
            padding.PSS(
                mgf=padding.MGF1(hash_alg),
                salt_length=salt_length,
            ),
            hash_alg,
        )
    except InvalidSignature:
        raise Berror("B54338 signature verification failed")
    except Exception as e:
        raise Berror(f"B53361 signature verification error ({e})")


async def verify_signed_request(
    request: Request,
    auth_pubkey_pem: str,
    max_skew: int = 300,  # allowed clock time difference in seconds
    nonce_ttl: int = 600,  # in seconds
) -> dict:
    """Verify that the requester posesses the privkey for auth_pubkey via RFC 9421"""
    body = await request.body()
    try:
        payload = json.loads(body)
    except Exception as e:
        raise Berror(f"B75948 invalid json body ({e})")
    expected_host = re.sub(r'^https?://', '', conf.base_url()).split('/', 1)[0]  # strip site_code
    actual_host = request.headers.get('host', '')
    if actual_host != expected_host:
        raise Berror(f"B70431 {actual_host} != {expected_host}")
    content_type = request.headers.get('content-type', '')
    if content_type.split(';', 1)[0].strip().lower() != 'application/json':
        raise Berror(f"B55664 unexpected Content-Type {content_type}")
    date_header = request.headers.get('date')
    content_digest_header = request.headers.get('content-digest')
    signature_input_header = request.headers.get('signature-input')
    signature_header = request.headers.get('signature')
    if not date_header:
        raise Berror("B70748 missing Date header")
    if not content_digest_header:
        raise Berror("B29725 missing Content-Digest header")
    if not signature_input_header:
        raise Berror("B45919 missing Signature-Input header")
    if not signature_header:
        raise Berror("B59684 missing Signature header")
    expected_content_digest = build_content_digest_header(body)
    if content_digest_header != expected_content_digest:
        raise Berror("B40097 Content-Digest mismatch")
    created, keyid, nonce, alg = parse_signature_input(signature_input_header)
    now = int(DateTime.now(TimeZone.utc).timestamp())
    skew = now - created
    if abs(skew) > max_skew:
        skew_str = uif.human_duration(TimeDelta(seconds=abs(skew)))
        direction = "slow" if skew > 0 else "fast"
        raise Berror(f"B87034 caller clock appears to be {skew_str} {direction}")
    signature = parse_signature_header(signature_header)
    target_uri = conf.base_url() + jsonrpc_route
    signature_base = build_signature_base(
        method=request.method,
        authority=expected_host,
        target_uri=target_uri,
        created=created,
        keyid=keyid,
        nonce=nonce,
        alg=alg,
        content_digest_header=content_digest_header,
        date_header=date_header,
    )
    try:
        verify_signature_bytes(
            signature=signature,
            signature_base=signature_base,
            auth_pubkey_pem=auth_pubkey_pem,
            alg=alg,
        )
    except Exception:
        # enable to debug signature issues (search: tag_rfc9421_signature_debug):
        logger.warning(f'B62913 {signature_base=}')
        raise
    if not consume_nonce(nonce, now, nonce_ttl):  # consume nonce *after* sig verification
        raise Berror("B56057 replayed nonce")
    return payload


@jsonrpc_entrypoint.method(errors=[BaseError])
async def ping(
    request: Request,
    subd: str = Body(...),
    time: str = Body(...),
    telemetry: dict = Body(...),
    request_id: str = Body(...),
) -> BaseResult:
    ip = request.client.host if request.client else "(unknown)"
    ping_now = DateTime.now(TimeZone.utc)
    completed_full_wait = False
    wait_seconds = 25
    with db.base_by_subd(subd) as base:
        try:
            payload = await verify_signed_request(request=request, auth_pubkey_pem=base.auth_pubkey)
            params = payload['params']
            if params.get('subd') != subd:
                raise Berror(f"B33465 subd mismatch: {params.get('subd')} != {subd}")
        except (Berror, db.CredentialsError) as e:
            logger.warning(util.front_berror_code(e, subd, ip))
            raise BaseError("B23086 invalid ping request")  # generic API response for security
        first_ping = base.ott_id is not None or base.last_handshake is None
        if base.ott_id is not None:
            db.log_out(base.ott_id)
            cleared = f"(OTT {base.ott_id} cleared)"
            base.ott_id = None  # search: tag_invalidate_base_ott
            logger.info(f"B51437 base {base.subd} completed adopt6e from {ip} {cleared}")
        base.last_handshake = int(ping_now.timestamp())
        wait_seconds = base.long_poll_probe or base.long_poll_safe
        base_id = base.id
    if first_ping:  # notify only after the authenticated handshake has been committed
        base_adoption_changed.emit(base_id)
    if base.last_endpoint != ip:
        try:
            await run_in_threadpool(db.update_base_endpoint, base_id, ip)
        except Berror as e:
            logger.warning(util.front_berror_code(e, subd, ip))
    try:  # close the outer base transaction before process_ping() reserves the SQLite writer
        await run_in_threadpool(  # don't block; https://fastapi.tiangolo.com/async/#other-utility-functions
            db.process_ping, base_id=base_id, ip=ip, telem_data=telemetry, subd=subd
        )
    except Berror as e:
        logger.warning(util.front_berror_code(e, subd, ip))
    global active_long_polls
    logger.debug(f"B37237 base {subd} at {ip} connect (1 of {active_long_polls+1})")
    async with active_long_polls_lock:
        active_long_polls += 1
    try:
        wait_until = ping_now + TimeDelta(seconds=wait_seconds)
        stale_tasks_check = True
        while True:
            now = DateTime.now(TimeZone.utc)
            if now > wait_until:  # long polling timeout
                completed_full_wait = True
                return BaseResult(subd=subd, status='ok', timeout_seconds=wait_seconds)
            if util.shutdown_event.is_set():  # e.g. ctrl-c
                remaining = round((wait_until - now).total_seconds())
                logger.info(f'B64194 base {subd} long polling canceled ({remaining}s remaining)')
                return BaseResult(subd=subd, status='ok')
            if await request.is_disconnected():
                remaining = round((wait_until - now).total_seconds())
                logger.info(f'B88349 base {subd} connection disconnected ({remaining}s remaining)')
                return BaseResult(subd=subd, status='ok')
            task = db.next_task(base_id, unstale=stale_tasks_check)
            stale_tasks_check = False  # avoid unnecessary DB activity
            if task:
                if task.method == 'discover_upnp':
                    schedule_upnp_discovery_timeout(task, subd)
                    base_upnp_changed.emit(base_id)
                return BaseResult(
                    subd=subd,
                    status='ok',
                    task_id=str(task.id),
                    task_method=task.method,
                    task_args=task.args or dict(),
                    timeout_seconds=wait_seconds,
                )
            await asyncio.sleep(2)
    finally:
        async with active_long_polls_lock:
            active_long_polls -= 1
        if completed_full_wait:
            with db.base_by_subd(subd) as base:
                db.record_long_poll_clean(base)


@jsonrpc_entrypoint.method(errors=[BaseError])
async def task_result(
    request: Request,
    subd: str = Body(...),
    task_id: str = Body(...),
    task_method: str = Body(...),
    ok: bool = Body(...),
    output: str = Body(...),
) -> BaseResult:
    ip = request.client.host if request.client else "(unknown)"
    with db.base_by_subd(subd) as base:
        try:
            payload = await verify_signed_request(request=request, auth_pubkey_pem=base.auth_pubkey)
            params = payload['params']
            if params.get('subd') != subd:
                raise Berror(f"B99725 subd mismatch: {params.get('subd')} != {subd}")
            if params.get('task_id') != task_id:
                raise Berror("B43120 task_id mismatch")
            if params.get('task_method') != task_method:
                raise Berror("B68410 task_method mismatch")
            if len(output) > 20000:
                raise Berror("B32614 task output too large")
            processor_class = task_result_processors.get(task_method)
            processor = processor_class(output, ok, subd, ip) if processor_class else None
            if processor:
                ok = processor.ok
                output = processor.output
            status = db.BaseTaskStatus.DONE if ok else db.BaseTaskStatus.FAILED
            try:
                newly_finished = db.finish_task_result(
                    int(task_id), status, base_id=base.id, method=task_method
                )
            except ValueError:
                raise Berror(f"B72809 invalid task_id: {task_id}")
            if processor and newly_finished:
                latest = (
                    db.get_upnp_discovery_task(base.id) if task_method == 'discover_upnp' else None
                )
                # a timed-out query must not overwrite the result of a newer query
                if task_method != 'discover_upnp' or (
                    latest is not None and latest.id == int(task_id)
                ):
                    processor.finish(base)
            status = 'succeeded' if ok else 'failed'
            e = f"B35214 finished task {task_id} {task_method} {status}: {repr(output[:100])}"
            if ok or (task_method == 'rce' and output.startswith('RCE exited with status ')):
                logger.debug(util.front_berror_code(e, subd, ip))  # success, ignorning exit status
            else:
                logger.info(util.front_berror_code(e, subd, ip))  # RCE itself failed
        except (Berror, db.CredentialsError) as e:
            logger.warning(f"{e} (base {subd} at {ip})")
            raise BaseError("B34089 invalid task_result request")
        # base.telemetry = ...
    if task_method == 'discover_upnp' and newly_finished:
        if scheduled := upnp_discovery_timeouts.pop(int(task_id), None):
            scheduled[1].cancel()
        base_upnp_changed.emit(base.id)  # subscribers read only after the result is committed
    if task_method == 'rce' and newly_finished:
        await util.write_to_pipe(
            int(task_id),
            util.pipe_path(subd, db.get_task(task_id).args['sequence_id']),
            output if ok else f"B08552 task failed: {repr(output[:100])}",
        )
    return BaseResult(subd=subd, status='ok')


@jsonrpc_entrypoint.method(errors=[BaseError])
async def wg(
    request: Request,
    subd: str = Body(...),
    pubkey: str = Body(...),
) -> BaseResult:
    """Store the base's WireGuard key and return its interface and peer configuration."""
    ip = request.client.host if request.client else "(unknown)"
    with db.base_by_subd(subd) as base:
        try:
            payload = await verify_signed_request(request=request, auth_pubkey_pem=base.auth_pubkey)
            params = payload['params']
            if params.get('subd') != subd:
                raise Berror(f"B71924 subd mismatch: {params.get('subd')} != {subd}")
            if params.get('pubkey') != pubkey:
                raise Berror("B21788 pubkey mismatch")
            interface, peers = db.store_wg_pubkey(base.id, pubkey)
            interface.pop('PrivateKey', None)  # never used on base, and causes Berror 27754 if sent
            wg_conf = {'Interface': interface, 'Peers': peers}
        except (Berror, db.CredentialsError) as e:
            logger.warning(f"{e} (base {subd} at {ip})")
            raise BaseError("B80541 invalid wg request")
    return BaseResult(subd=subd, status='ok', task_args=wg_conf)

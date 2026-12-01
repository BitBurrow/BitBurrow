import asyncio
import contextlib
import fastapi_jsonrpc as jsonrpc
from fastapi.staticfiles import StaticFiles
import logging.config
import nicegui
import nicegui.run as nicegui_run
import os
import platformdirs
import re
import select
import signal
import ssl
import sys
import sqlalchemy.exc
from fastapi import responses, Request, HTTPException
from sqlmodel import SQLModel, create_engine, sql
import starlette.routing
import starlette.types
import uvicorn
import hub.logs as logs
import hub.config as conf
import hub.db as db
import hub.net as net
import hub.migrate_db as migrate_db
import hub.util as util
import hub.uif as uif
import hub.pages as pages  # may appear unused, but UI won't work without this
import hub.api as api
import hub.door as door

Berror = util.Berror
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)  # will be throttled by handler log level (file, console)

assert sys.version_info >= (3, 12)
sql.expression.Select.inherit_cache = False  # https://github.com/tiangolo/sqlmodel/issues/189
sql.expression.SelectOfScalar.inherit_cache = False


def app_name():
    return 'bbhub'  # this is just 'hub': os.path.splitext(os.path.basename(__file__))[0]


###
### command-line interface
###


def cli(return_help_text=False):
    import argparse  # https://docs.python.org/3/library/argparse.html

    help_width = 78 if return_help_text else None  # consistent width for README.py
    formatter_class = lambda prog: argparse.HelpFormatter(
        prog,
        max_help_position=33,
        width=help_width,
    )
    parser = argparse.ArgumentParser(
        prog=app_name(),
        formatter_class=formatter_class,
    )
    default_config_file = os.path.join(platformdirs.user_config_dir('bitburrow'), 'config.yaml')
    parser.add_argument(
        "--config-file",
        type=str,
        default=default_config_file,
        help=f"Config file to use (default '{default_config_file}').",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action='append_const',
        const=-1,
        dest="verbose",  # see log_levels for mapping
        help="Decrease verbosity. Can be used multiple times.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action='append_const',
        const=1,
        help="Increase verbosity. Can be used multiple times.",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    p_generate_config = subparsers.add_parser(
        "generate-config",
        help="Create a new config file.",
    )
    subparsers.add_parser(
        "migrate-config",
        help="Migrate an existing config file to the current version. Make a backup "
        "of the current file.",
    )
    subparsers.add_parser(
        "create-admin-account",
        help="Create a new admin account and display its login key. KEEP THIS LOGIN KEY SAFE!",
    )
    subparsers.add_parser(
        "create-invite-code",
        help="Create a new invite and display it. KEEP THIS SAFE!",
    )
    p_enable_wg = subparsers.add_parser(
        'enable-wg',
        help="Queue WireGuard activation for an adopted base router",
    )
    p_enable_wg.add_argument('subd', metavar='SUBD')
    p_rce = subparsers.add_parser('rce', help="Queue signed shell tasks for base routers")
    p_rce.add_argument('filename', metavar='FILE', help="Signed YAML document, or - for stdin")
    p_rce.add_argument('--await-reply', action='store_true', help="Wait for and print task output")
    p_port_forward_script = subparsers.add_parser(
        "port-forward-script",
        help="Print a Bash script for forwarding ports to LXC container",
    )
    p_tls_cert_script = subparsers.add_parser(
        "tls-cert-script",
        help="Print a Bash script for installing and configuring Certbot",
    )
    p_dnsdist_conf = subparsers.add_parser(
        "dnsdist-conf",
        help="Print dnsdist configuration for this hub",
    )
    p_test = subparsers.add_parser(
        "test",
        help="Run internal test TEST.",
    )
    p_test.add_argument(
        "test_name",
        nargs="?",
        default="all",
    )
    p_get_conf = subparsers.add_parser(
        "get-conf",
        help="Retrieve the value for CPATH from config.yaml.",
    )
    p_get_conf.add_argument(
        "cpath",
        nargs="?",
    )
    subparsers.add_parser(
        "serve",
        help="Listen on port(s) specified in the config file.",
    )
    if return_help_text:  # used by README.py
        return parser.format_help()
    return parser.parse_args()


def queue_rce(filename: str, await_reply: bool) -> None:
    if db.engine.url.database in (None, '', ':memory:'):
        raise Berror("B83581 rce requires the daemon's persistent database")
    document = util.read_yaml(filename)
    if not isinstance(document, dict) or document.keys() != {'tasks'}:
        raise Berror("B54093 invalid input document")
    tasks = dict()
    for task in document['tasks']:
        path = util.pipe_path(task['subd'], task['sequence_id'])
        if path in tasks:
            raise Berror(f"B72946 duplicate task {task['subd']}{task['sequence_id']}")
        task['content'].encode('utf-8')
        if '\0' in task['content'] or not re.fullmatch('[0-9a-z]{7}', task['key_id']):
            raise Berror("B72382 invalid content or key_id in signed document")
        task['signature'] = ''.join(task['signature'].split())
        if not task['signature']:
            raise Berror("B61196 missing document signature")
        with db.base_by_subd(task['subd']) as base:
            if not base.auth_pubkey or db.hub_peer_id(base.id) is None:
                raise Berror(f"B56361 base for subd {task['subd']} not found")
            tasks[path] = (base.id, task)
    pipes = dict()
    replies = dict()
    poller = select.poll()
    try:
        if await_reply:
            for stream in (sys.stdout, sys.stderr):
                # watch output hangups for ssh disconnects (stdin EOF is end of YAML input)
                poller.register(stream.fileno(), 0)  # 0 event mask reports errors, hangups, bad fds
            for path, (_, task) in tasks.items():
                os.mkfifo(path, 0o600)
                pipe_stat = util.pipe_stat(path)
                pipes[path] = (None, pipe_stat)
                descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                pipes[path] = (descriptor, pipe_stat)
                if os.fstat(descriptor) != pipe_stat:
                    raise Berror("B58142 reply FIFO changed while opening it")
                replies[descriptor] = (task['subd'], bytearray())
                poller.register(descriptor, select.POLLIN)
        task_ids = set()
        for base_id, task in tasks.values():  # note a DB failure may leave a partial batch queued
            task_ids.add(db.enqueue_task(base_id, 'rce', args=task))
        range = f"{min(task_ids)}-{max(task_ids)}" if len(task_ids) > 1 else str(max(task_ids))
        print(
            f"RCE queued for {' '.join(t['subd'] for _, t in tasks.values())}; task_id {range}",
            file=sys.stderr if await_reply else sys.stdout,
            flush=True,
        )
        while replies:
            ready = poller.poll()
            if any(descriptor not in replies for descriptor, _ in ready):
                raise SystemExit(1)
            for descriptor, _ in ready:
                try:
                    data = os.read(descriptor, 65536)
                except BlockingIOError:
                    continue
                subd, output = replies[descriptor]
                if data:
                    output.extend(data)
                    continue
                sys.stdout.buffer.write(f"### response from base {subd}:\n".encode('utf-8'))
                sys.stdout.buffer.write(output)
                if output and not output.endswith(b'\n'):
                    sys.stdout.buffer.write(b'\n')
                sys.stdout.buffer.flush()
                poller.unregister(descriptor)
                del replies[descriptor]
    except KeyboardInterrupt:
        raise SystemExit(130)
    finally:
        # pause any additional shutdown signals while we remove the reply FIFOs
        signals = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
        try:
            for path, (descriptor, pipe_stat) in pipes.items():
                if descriptor is not None:
                    os.close(descriptor)
                util.unlink_pipe(path, pipe_stat)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


###
### startup and shutdown
###


def eat_engineio_stack_dump(record: logging.LogRecord) -> bool:
    """ Avoid 191 lines of stack dump (KeyError: 'REQUEST_METHOD' in engineio/async_server.py,
    line 238). Reproduce dump (where 1.2.3.4 is the BitBurrow hub behind a reverse proxy) via:
        curl --http1.1 --verbose --max-time 3 --header 'Host: abc.example.org' \
            --header 'Content-Length: 1' --data-binary '.' \
            'http://1.2.3.4:8080/_nicegui_ws/socket.io/?EIO=4&transport=polling'
    Dump can also be reproduced *through* the proxy.
    """
    if not record.exc_info:
        return True
    _, error, tb = record.exc_info
    if isinstance(error, asyncio.CancelledError) and error.args == (
        'Task cancelled, timeout graceful shutdown exceeded',
    ):
        return False  # Uvicorn already logged the shutdown timeout.
    if not isinstance(error, KeyError) or error.args != ('REQUEST_METHOD',):
        return True
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is None:
        return True
    frame = tb.tb_frame
    if (  # match the failing Engine.IO lookup, including its empty request dictionary
        frame.f_globals.get('__name__') != 'engineio.async_server'
        or frame.f_code.co_name != 'handle_request'
        or frame.f_locals.get('environ') != dict()
    ):
        return True
    logger.info("B16162 Engine.IO request failed: missing REQUEST_METHOD")
    return False  # discard the original record and its traceback


def set_logging(args):
    if args.verbose is None:  # no CLI args for log level, so use config setting
        log_index = conf.get('path.log_level')
    else:  # CLI -v and -q override
        log_index = 2 + sum(args.verbose)
    del args.verbose
    log_levels = [
        logging.CRITICAL,  # 0, -qq
        logging.ERROR,  # 1, -q
        logging.WARNING,  # 2, default
        logging.INFO,  # 3, -v
        logging.DEBUG,  # 4, -vv
        logging.DEBUG,  # 5, -vvv; also logs SQL statements
    ]
    log_level_uvicorn_map = {
        0: 'critical',
        1: 'error',
        2: 'warning',
        3: 'info',
        4: 'debug',
        5: 'trace',
    }
    if log_index < 0 or log_index >= len(log_levels):
        raise ValueError("B43857 invalid log level")
    args.console_log_level = log_levels[log_index]
    args.log_level_uvicorn = log_level_uvicorn_map[conf.get('path.log_level_uvicorn')]
    logging.config.dictConfig(logs.logging_config(console_log_level=args.console_log_level))
    logging.captureWarnings(True)
    sql_log_level = logging.INFO if log_index == 5 else logging.WARNING
    logging.getLogger('sqlalchemy.engine').setLevel(sql_log_level)
    logging.getLogger('uvicorn.error').addFilter(eat_engineio_stack_dump)


def safe_kill_processes(original=nicegui_run._kill_processes):
    process_pool = nicegui_run.process_pool
    if getattr(process_pool, '_processes', None) is None:
        return
    original()


nicegui_run._kill_processes = safe_kill_processes  # fixes ctrl-C shutdown hang


async def on_startup():
    if not conf.is_loaded():  # sanity check
        raise Berror(f"B62896 invalid config data in startup_intf()")
    db.on_startup()  # configure WireGuard, etc.


async def on_shutdown():
    db.on_shutdown()


async def watch_tls_cert() -> None:
    """Verify TLS certificate; run at startup"""
    frontend_site = f'{conf.get('frontend.domain')}:{conf.get('frontend.web_port')}'
    iaddr = net.default_listen_address(conf.get('backend.ip'))
    backend_site = f'{iaddr}:{conf.get("backend.web_port")}'
    if conf.get('backend.web_proto') == 'http':  # only check the public-facing domain
        await net.check_tls_cert(frontend_site)
    else:  # otherwise, a valid cert should be at backend.web_port too
        await net.check_tls_cert(frontend_site, backend_site)


async def async_background_tasks():
    a_day = 60 * 60 * 24
    day_count = 0
    while True:
        if day_count == 0:  # first day
            await asyncio.sleep(20)
            db.update_base_cver()  # check for new version of the base daemon
            await asyncio.sleep(15)
            await door.check_for_new_upnpc_client()
            await asyncio.sleep(15)
            await watch_tls_cert()
            await asyncio.sleep(5 * 60)
            db.check_base_test_levels()
        else:  # every other day
            await watch_tls_cert()
        await asyncio.sleep(a_day)
        day_count += 1


async def start_background_tasks():
    asyncio.create_task(async_background_tasks())


server_app = jsonrpc.API(
    on_startup=[on_startup, start_background_tasks],
    on_shutdown=[on_shutdown],
    docs_url=None,
    redoc_url=None,
)


def a_404_handler(berror_code: str):
    async def not_found_handler(request: Request, exc: HTTPException):
        ip = request.client.host if request.client else "(unknown)"
        logger.debug(f"{berror_code} {ip}: {request.method} {request.url.path} not found")
        return responses.PlainTextResponse('Not Found', status_code=404)

    return not_found_handler


# FIXME: rewrite this to monitor conf.get('path.restart_on_change')
# FIXME: perhaps delay restart of there are any active OTTs
# @app.on_event("startup")
# @repeat_every(seconds=60)
# def monitor_tls_cert_file() -> None:
#     """Automatically restart Uvicorn when TLS cert is updated.
#
#     Check every minute. Don't restart if there are active in-bound network connections.
#     """
#     global restarts_remaining
#     if not hasattr(monitor_tls_cert_file, 'call_count'):
#         monitor_tls_cert_file.call_count = 1
#         monitor_tls_cert_file.minutes_waiting = 0
#         return  # do nothing on first run (possible race condition)
#     file_changes = net.has_file_changed(ssl_keyfile, max_items=1)
#     if file_changes:  # our TLS cert file has changed
#         connection_count = len(net.connected_inbound_list(conf.get('backend.web_port')))
#         # if we have no TCP connections (but give up waiting after 24 hours)
#         if connection_count == 0 or monitor_tls_cert_file.minutes_waiting > (60 * 24):
#             # reset 'restart' conditions ...
#             monitor_tls_cert_file.minutes_waiting = 0
#             net.watch_file(ssl_keyfile)
#             del check_tls_cert_daily.call_count
#             del check_tls_cert_at_startup.call_count
#             logger.info(f"B50371 Restarting Uvicorn (TLS cert file has new {file_changes})")
#             time.sleep(1)  # help avoid race condition where ssl_cerfile has not yet been updated
#             restarts_remaining = 1  # so ctrl-C won't exit the 'while' loop around uvicorn.run()
#             us = psutil.Process()
#             children = us.children(recursive=True)
#             # send ctrl-C to our children; seems unnecessary but see https://stackoverflow.com/a/64129180/10590519
#             for child in children:
#                 os.kill(child.pid, signal.SIGINT)
#             # send ctrl-C to ourselves to make uvicorn.run() exit
#             os.kill(us.pid, signal.SIGINT)
#         else:
#             logger.info(
#                 f"B57200 need to restart (TLS cert file has new {file_changes}); waiting for "
#                 f"{connection_count} connections to finish"
#             )
#             monitor_tls_cert_file.minutes_waiting += 1


###
### bbhub (called from pyproject.toml)
###


class UvicornServer(uvicorn.Server):
    def handle_exit(self, sig: int, frame) -> None:
        util.shutdown_event.set()
        super().handle_exit(sig, frame)


class SiteCodeApp:
    """Mount all hub routes together and forward the original app's lifespan unchanged."""

    def __init__(self, app: starlette.types.ASGIApp, prefix: str):
        self.app = app  # also lets NiceGUI find the Uvicorn server through this wrapper
        self.router = starlette.routing.Router(
            routes=[starlette.routing.Mount(prefix or '/', app=app)]
        )

    async def __call__(
        self,
        scope: starlette.types.Scope,
        receive: starlette.types.Receive,
        send: starlette.types.Send,
    ) -> None:
        if scope['type'] not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return
        scope = dict(scope)
        # the configured mount is authoritative; a proxy must not add another URL prefix
        scope['headers'] = [(k, v) for k, v in scope['headers'] if k != b'x-forwarded-prefix']
        await self.router(scope, receive, send)


def entry_point():
    try:
        args = cli()
        if args.command == 'generate-config':
            conf.generate(args.config_file)
            print(f"Config file generated: {args.config_file}")
            sys.exit(0)
        conf.load(args.config_file)
        set_logging(args)  # requires config file be loaded
        # do bbhub commands that don't need the database here, to avoid Berror 36297
        if args.command == 'get-conf':
            value = conf.get(args.cpath)
            if isinstance(value, list):
                for v in value:
                    print(str(v))
            else:
                print(str(value))
            sys.exit(0)
        elif args.command == 'migrate-config':
            conf.save(args.config_file)
            print(f"Config file migrated: {args.config_file}")
            sys.exit(0)
        elif args.command == 'port-forward-script':
            util.port_forward_script()
            sys.exit(0)
        elif args.command == 'tls-cert-script':
            util.tls_cert_script()
            sys.exit(0)
        elif args.command == 'dnsdist-conf':
            util.dnsdist_conf()
            sys.exit(0)
        elif args.command == 'test':
            sys.exit(0 if util.integrity_test_by_id(args.test_name) else 1)
        if db.engine is None:
            db_file = conf.get('path.db')
            if db_file == '-':
                db_file = ':memory:'
            elif not db_file.startswith("/"):  # if relative, use dir of args.config_file
                db_file = os.path.join(os.path.dirname(args.config_file), db_file)
            util.mkdir_r(os.path.dirname(db_file))
            migrate_db.migrate(db_file)
            db.engine = create_engine(f'sqlite:///{db_file}')
            with db.engine.begin() as conn:
                conn.exec_driver_sql('BEGIN IMMEDIATE;')
                has_tables = conn.exec_driver_sql('''SELECT 1 FROM sqlite_master
                    WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1;''').first()
                SQLModel.metadata.create_all(conn)
                if has_tables is None:  # include SQLite schema changes in the transaction
                    conn.exec_driver_sql(f'PRAGMA user_version = {migrate_db.db_schema_version};')
        if args.command == 'create-admin-account':
            login_key = db.new_account(db.AccountKind.ADMIN)
            print(f"Login key for your new {db.AccountKind.ADMIN} (KEEP THIS SAFE!): {login_key}")
            del login_key  # do not store!
            sys.exit(0)
        elif args.command == 'create-invite-code':
            login_key = db.new_account(db.AccountKind.INVITE)
            print(f"Your new {db.AccountKind.INVITE} (KEEP IT SAFE): {login_key}")
            del login_key  # do not store!
            sys.exit(0)
        elif args.command == 'enable-wg':
            if db.engine.url.database in (None, '', ':memory:'):
                raise Berror("B31782 enable-wg requires the daemon's persistent database")
            with db.base_by_subd(args.subd) as base:
                intf_id = db.hub_peer_id(base.id)
                if not base.auth_pubkey or intf_id is None:
                    raise Berror(f"B45396 {args.subd} is not an adopted, managed base")
                if base.platform not in (db.Platform.INIT, db.Platform.SYSTEMD):
                    raise Berror(f"B19358 {args.subd} must report an init or sysd platform")
                base_id = base.id
            # the daemon polls the same database; do not call db.on_startup() here
            db.enqueue_task(base_id, 'enable_wg', dedupe=3)
            addresses = db.get_conf(intf_id)[0]['Address']
            print(f"WireGuard activation queued for {args.subd}; connect via {addresses}")
            sys.exit(0)
        elif args.command == 'rce':
            # to detect ssh disconnects, route interrupts and session shutdown through FIFO cleanup
            for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
                signal.signal(signum, signal.default_int_handler)
            try:
                queue_rce(args.filename, args.await_reply)
            except KeyboardInterrupt:
                raise SystemExit(130)
            except (Berror, db.CredentialsError, OSError, ValueError) as e:
                print(f"B60472 cannot queue RCE: {e}", file=sys.stderr)
                raise SystemExit(1)
            raise SystemExit(0)
        # args.command == 'serve':
        if conf.get('backend.web_proto') == 'https':
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            strong_ciphers = ':'.join(
                [
                    cipher['name']
                    for cipher in ctx.get_ciphers()
                    if cipher['name']
                    not in [
                        # remove ciphers considered weak by https://www.ssllabs.com/
                        # SSL Labs says remaining ciphers still work for Android 4.4.2 and iOS 9
                        'ECDHE-ECDSA-AES256-SHA384',
                        'ECDHE-RSA-AES256-SHA384',
                        'ECDHE-ECDSA-AES128-SHA256',
                        'ECDHE-RSA-AES128-SHA256',
                    ]
                ]
            )
            if conf.get('path.tls_key') == '':  # empty means "use Certbot"
                ssl_keyfile = f'/etc/letsencrypt/live/{conf.get('frontend.domain')}/privkey.pem'
                ssl_certfile = f'/etc/letsencrypt/live/{conf.get('frontend.domain')}/fullchain.pem'
                if net.watch_file(ssl_keyfile) == None or net.watch_file(ssl_certfile) == None:
                    sys.exit(1)
            else:
                ssl_keyfile = conf.get('path.tls_key')
                ssl_certfile = conf.get('path.tls_cert')
            scheme = 'https'
        elif conf.get('backend.web_proto') == 'http':
            strong_ciphers = ''
            ssl_keyfile = None
            ssl_certfile = None
            scheme = 'http'
        else:
            raise Berror(f'B41626 {conf.get('backend.web_proto')=}')
    except Berror as e:
        logger.error(e)
        sys.exit(1)
    except sqlalchemy.exc.OperationalError as e:
        logger.error(f"B14242 DB error (may need to increase db_schema_version): {e}")
        sys.exit(1)
    try:
        version_details = f'{util.app_version()}/{migrate_db.db_schema_version}/{conf.config_fv}'
        k = db.AccountKind
        counts = '/'.join(str(db.account_count(t)) for t in [k.ADMIN, k.MANAGER, k.USER, k.INVITE])
        address_list = net.all_local_ips(conf.get('backend.ip'), ipv6_enclosure='[]')
        logger.info(f"❚ Starting BitBurrow hub")
        logger.info(f"❚   frontend URL: {conf.base_url()}/welcome")
        logger.info(f"❚   version: {util.tree_paths('hub/tree.json')['']['cver']}")
        logger.info(f"❚     details: {version_details}")
        logger.info(f"❚   accounts (admin/manager/user/invite): {counts}")
        for address in address_list:
            logger.info(f"❚   listening on: {scheme}://{address}:{conf.get('backend.web_port')}")
    except sqlalchemy.exc.OperationalError as e:
        logger.error(f"B50313 DB error (may need to increase db_schema_version): {e}")
        sys.exit(1)
    try:
        server_app.mount('/ui', StaticFiles(directory=util.ui_path), name='ui')
        with open(os.path.join(util.ui_path, 'theme.css'), encoding='utf-8') as f:
            nicegui.ui.add_css(uif.prefix_css_urls(f.read()), shared=True)
        server_app.include_router(api.router)
        server_app.bind_entrypoint(api.jsonrpc_entrypoint)
        server_app.add_exception_handler(Berror, api.handle_berror)  # e.g. GET /5l/abcd
        server_app.add_exception_handler(404, a_404_handler("B39369"))  # e.g. GET /ui/f.php
        nicegui.app.add_exception_handler(404, a_404_handler("B26511"))  # e.g. GET /f.php
        nicegui.ui.run_with(
            server_app,
            title='BitBurrow',
            favicon='hub/ui/img/favicon.png',
            dark=None,  # None → follow OS setting for dark mode
        )
        # ui.run_with() already starts and stops NiceGUI; prevent fastapi-jsonrpc from starting
        # ... and stopping it a second time;
        # ... fixes "RuntimeError: cannot reuse already awaited coroutine" at ctrl-C shutdown
        nicegui.app.router.lifespan_context = lambda _: contextlib.nullcontext()
        uvicorn_config = uvicorn.Config(
            SiteCodeApp(server_app, conf.get('frontend.site_code')),
            host=conf.get('backend.ip'),
            port=conf.get('backend.web_port'),
            proxy_headers=True,
            forwarded_allow_ips=(
                '127.0.0.0/8,::1,'  # loopback
                '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,'  # RFC 1918
                'fc00::/7'  # RFC 4193
            ),
            log_level=args.log_level_uvicorn,
            log_config=None,  # retain BitBurrow's logging
            ssl_keyfile=ssl_keyfile,
            ssl_certfile=ssl_certfile,
            ssl_ciphers=strong_ciphers,
            date_header=False,
            server_header=False,
            timeout_graceful_shutdown=5,
        )
        UvicornServer(uvicorn_config).run()
    except KeyboardInterrupt:
        logger.info(f"B23324 KeyboardInterrupt")
        nicegui.app.shutdown()
    except Exception as e:
        logger.exception(f"B22237 Uvicorn error: {e}")
    logger.info(f"B76443 exiting")

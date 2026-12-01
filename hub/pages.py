import asyncio
from datetime import datetime as DateTime, timedelta as TimeDelta, timezone as TimeZone
import fastapi
import json
import logging
import urllib.parse
from fastapi.responses import JSONResponse
from nicegui import app, ui, Client
import hub.api as api
import hub.uif as uif
import hub.db as db
import hub.heatmap as heatmap
import hub.login_key as lk
import hub.auth as auth
import hub.config as conf
import hub.util as util
import hub.csrf as csrf

Berror = util.Berror
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)  # will be throttled by handler log level (file, console)

###
### page: /welcome
###


@ui.page('/welcome')
def welcome(client: Client):
    if auth.is_logged_in(client):
        ui.navigate.to('/home')
        return
    sections = uif.parse_markdown_sections('welcome')
    ui.run_javascript(f"document.title = '{sections[0]}'")
    qparam_invite = client.request.query_params.get('invite')
    uif.render_header(is_logged_in=False)
    idelem = uif.render_content(sections)
    if qparam_invite:
        idelem['invite_code'].set_value(lk.styled_login_key(qparam_invite))

    async def on_continue():
        invite = lk.plain_login_key(idelem['invite_code'].value.upper() or '')
        try:
            aid = db.validate_login_key(invite, allowed_kinds=db.invite)
        except db.CredentialsError as e:
            ui.notify(db.style_login_key_error_message(str(e), db.invite))
            return
        idelem['continue'].disable()
        ui.navigate.to(f'/confirm?invite={invite}')

    async def check_enter(e):
        if e.args.get('key') == 'Enter':
            await on_continue()

    async def on_blur():
        invite = lk.plain_login_key(idelem['invite_code'].value.upper() or '')
        idelem['invite_code'].value = lk.styled_login_key(invite)  # add dashes where needed

    idelem['continue'].on_click(callback=on_continue)
    idelem['invite_code'].on('keydown', check_enter)  # pressing Enter submits form
    idelem['invite_code'].on('blur', on_blur)


###
### page: /confirm
###


@ui.page('/confirm', dependencies=[fastapi.Depends(csrf.require_same_origin)])
def confirm(client: Client):
    if auth.is_logged_in(client):
        ui.navigate.to('/home')
        return
    qparam_invite = client.request.query_params.get('invite')
    if not qparam_invite:  # invite code is required
        ui.navigate.to('/welcome')
        return
    try:  # validate (no other way to confirm that user came via /welcome)
        # same-origin check ('dependencies=...') may be redundant given the check below
        aid = db.validate_login_key(qparam_invite, allowed_kinds=db.invite)
    except db.CredentialsError:  # send them back to /welcome
        ui.navigate.to(f'/welcome?invite={qparam_invite}')
        return
    sections = uif.parse_markdown_sections('confirm')
    ui.run_javascript(f"document.title = '{sections[0]}'")
    uif.render_header(is_logged_in=False)
    with ui.element('form').props('method=post') as form:  # add metadata for password managers
        form.classes('w-full flex flex-col items-start gap-4')
        idelem = uif.render_content(sections)
    # use readonly to avoid password manager offer to generate new password
    lk_element = idelem['login_key']
    lk_element.props('readonly name=password autocomplete=new-password')
    login_key = db.new_account(
        kind=db.AccountKind.NONE,  # in DB but disabled until confirmed
        valid_for=TimeDelta(days=1),  # expire in 1 day if not confirmed
        parent_id=aid,  # id of invite code used
    )
    lk_element.set_value(lk.styled_login_key(login_key))

    # encourage password managers to offer storing lk in password vault; highlight security for user
    idelem['have_written_down'].on_value_change(
        # keep styled version for password manager, matching how login() keeps it
        callback=lambda c: lk_element.props('type=password' if c.value else 'type=text')
    )

    async def on_continue():
        if not idelem['have_written_down'].value:
            ui.notify("Required input is missing")
            return
        idelem['continue'].disable()
        aid = db.update_account(  # validate the new account
            login=login_key,  # find account by 'login' portion only
            kind=db.AccountKind.MANAGER,  # it's now a full login key
            valid_for=TimeDelta(days=10950),
        )
        auth.log_in(aid, idelem['keep_me_logged_in'].value, client.request)

    # a real form (rather than `idelem['continue'].on_click(callback=on_continue)`) is more
    # ... likely to be recognized by password managers
    idelem['continue'].props('type=submit')
    form.on('submit', on_continue, js_handler='(event) => { event.preventDefault(); emit(); }')
    # do not store login_key anywhere


###
### page: /login
###


@ui.page('/login')
def login(client: Client):
    if auth.is_logged_in(client):
        ui.navigate.to('/home')
        return
    sections = uif.parse_markdown_sections('login')
    ui.run_javascript(f"document.title = '{sections[0]}'")
    uif.render_header(is_logged_in=False)
    with ui.element('form').props('method=post') as form:  # add metadata for password managers
        form.classes('w-full flex flex-col items-start gap-4')
        idelem = uif.render_content(sections)
    lk_element = idelem['login_key']
    lk_element.props('type=password name=password autocomplete=current-password')
    ignore_clicks = False  # used during formatting stage

    async def on_continue(v):  # v is value captured at submission (lk_element.value may lag)
        login_key = lk.plain_login_key((v.args or '').upper())
        try:
            aid = db.validate_login_key(login_key, allowed_kinds=db.admin_or_manager)
        except db.CredentialsError as e:
            ui.notify(db.style_login_key_error_message(str(e), db.admin_or_manager))
            return
        auth.log_in(aid, idelem['keep_me_logged_in'].value, client.request)

    async def on_blur():
        login_key = lk.plain_login_key((lk_element.value or '').upper())
        lk_element.value = lk.styled_login_key(login_key)  # add dashes where needed
        # this also helps ensure that the styled version is grabbed by password managers

    async def submit_styled(v):
        nonlocal ignore_clicks
        if ignore_clicks:
            return
        ignore_clicks = True
        try:
            lk_element.value = v.args  # use the DOM value
            await on_blur()
            # set the native value before dispatching submit
            await ui.run_javascript(f'''
                const form = document.getElementById({json.dumps(form.html_id)});
                const input = form.elements.namedItem('password');
                input.value = {json.dumps(lk_element.value)};
                input.dispatchEvent(new Event('input', {{bubbles: true}}));
                form.requestSubmit();
            ''')
        finally:
            ignore_clicks = False

    # a real form (rather than `idelem['continue'].on_click(callback=on_continue)`) is more
    # likely to be recognized by password managers; 'enter' key activates this submit button
    # too; cancel its default action before any submit
    idelem['continue'].props('type=submit')
    idelem['continue'].on(
        'click',
        submit_styled,
        js_handler=f'''(event) => {{
            event.preventDefault();
            const form = document.getElementById({json.dumps(form.html_id)});
            emit(form.elements.namedItem('password').value);
        }}''',
    )
    form.on(
        'submit',
        on_continue,
        js_handler='''(event) => {
            event.preventDefault();
            emit(event.target.elements.namedItem('password').value);
        }''',
    )
    lk_element.on('blur', on_blur)


###
### page: /home
###


@ui.page('/home')
def home(client: Client):
    try:
        lsid, aid, kind = auth.require_login(client)
    except db.CredentialsError:
        return
    sections = uif.parse_markdown_sections('home')
    ui.run_javascript(f"document.title = '{sections[0]}'")
    uif.render_header(is_logged_in=True)
    idelem = uif.render_content(sections)

    def build_rows():
        db.update_wg_show()
        rows = list()
        now = DateTime.now(TimeZone.utc)
        id_to_query = None if kind == db.AccountKind.ADMIN else aid
        for base in db.iter_get_base_by_account_id(aid=id_to_query):
            new_row = {
                'id': base.id,
                'login': base.account.login,
                'name': base.name,
                'subd': base.subd,
                'fqdn': f'{base.subd}.{conf.get('frontend.domain')}' if base.subd else '-',
            }
            if base.last_endpoint:
                new_row['last_ip'] = base.last_endpoint
                last_seen = now - DateTime.fromtimestamp(base.last_handshake, TimeZone.utc)
                if last_seen < TimeDelta(minutes=4):
                    new_row['last_seen'] = "just now"
                else:
                    new_row['last_seen'] = uif.human_duration(last_seen, positive_only=True)
            else:
                new_row['last_ip'] = '-'
                new_row['last_seen'] = "never"
            rows.append(new_row)
        return rows

    cards = build_rows()
    cards_container = ui.column().classes('w-full gap-4')

    def kv_row(key, value):
        with ui.row().classes('w-full justify-between no-wrap'):
            ui.label(key).classes('text-caption text-grey-7')
            ui.label(value).classes('text-caption')

    def render_cards():
        css = 'w-full max-w-xl mx-auto'
        cards_container.clear()
        with cards_container:
            if not cards:  # directions for new users
                with ui.column().classes(
                    'fixed-center w-full max-w-md items-center px-6 text-center'
                ):
                    ui.icon('router', size='3rem', color='primary')
                    ui.label(
                        "You have not yet set up any base routers. "
                        "Use the '+' button below to add one."
                    )
            for card in cards:
                with ui.card().classes(css):
                    with ui.column().classes('min-w-0 gap-0'):
                        ui.label(card['name']).classes('text-subtitle1 font-medium truncate')
                        ui.label(card['fqdn']).classes('text-caption text-grey-7 truncate')
                    # doesn't really improve anything: ui.separator().classes('my-2')
                    with ui.column().classes('w-full gap-1'):
                        if kind == db.AccountKind.ADMIN:
                            kv_row('ID', card['id'])
                            kv_row('LOGIN', card['login'])
                        kv_row('LAST IP', card['last_ip'])
                        kv_row('LAST SEEN', card['last_seen'])
                    heatmap.render_uptime(card['id'])
                    with ui.row().classes('w-full no-wrap items-center justify-end gap-2'):
                        ui.button(
                            'Set up',
                            on_click=lambda c=card: ui.navigate.to(f'/setup/{c['subd']}'),
                        ).props('flat')
                        ui.button(
                            'Delete',
                            on_click=lambda e, c=card: on_delete_card(c, e.sender),
                        ).props('flat color=negative')

    async def on_delete_card(card, button):
        dialog = ui.dialog()
        confirmed = {'value': False}
        with dialog, ui.card():
            if card['last_seen'] != "never":
                warning = f"WARNING: The base router '{card['name']}'"
                if card['last_seen'] != "just now":
                    warning += f" was active {card['last_seen']} ago."
                else:
                    warning += f" is currently active."
                warning += " Are you sure you want to remove the ability to manage this router?"
            else:
                warning = f"Delete the base router '{card['name']}'?"
            ui.label(warning).classes('text-subtitle2')
            ui.label("This cannot be undone.").classes('text-caption text-grey-7')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                ui.button(
                    'Delete',
                    on_click=lambda: (confirmed.__setitem__('value', True), dialog.close()),
                ).props('flat color=negative')
        dialog.open()
        await dialog
        if not confirmed['value']:
            return
        button.disable()
        try:
            db.delete_base(card['id'])
            api.base_adoption_changed.emit(card['id'])
            api.base_upnp_changed.emit(card['id'])
            nonlocal cards
            cards = build_rows()
            render_cards()
        finally:
            if not button.is_deleted:  # re-rendering the cards deletes the original button
                button.enable()

    async def on_add_item() -> None:
        base_name = f'Base {lk.generate_login_key(3)}'
        subd = db.new_base(account_id=aid, is_base=True, name=base_name)
        ui.navigate.to(f'/setup/{subd}')

    render_cards()
    uif.floating_button(icon='add', position='bottom-right').props(
        'aria-label="Set up a base router"'
    ).tooltip('Set up a base router').on_click(on_add_item)


###
### page: /setup
###

adopt6e_frames = '⠃⠆⠒⠰⠤⠆⠇⠖⠲⠴⠦⠇'
adopt6e_frame = 0
adopt6e_watchers = dict()
upnp_watchers = dict()


def refresh_adoption_animations():
    global adopt6e_frame
    adopt6e_frame = (adopt6e_frame + 1) % len(adopt6e_frames)
    # one timer and one emission per base, even with several setup tabs open
    for base_id in {bid for bid, visible in adopt6e_watchers.values() if visible()}:
        api.base_adoption_changed.emit(base_id)
    for base_id in {bid for bid, visible in upnp_watchers.values() if visible()}:
        api.base_upnp_changed.emit(base_id)


def refresh_upnp_result_ages():
    for base_id in {bid for bid, visible in upnp_watchers.values() if visible(pending=False)}:
        api.base_upnp_changed.emit(base_id)


app.timer(1, refresh_adoption_animations, immediate=False)  # animate visible pending setup statuses
app.timer(30, refresh_upnp_result_ages, immediate=False)  # refresh completed checks' relative ages


@app.post('/setup/{subd}/adopt5c_code', dependencies=[fastapi.Depends(csrf.require_same_origin)])
async def setup_adopt5c_code(request: fastapi.Request, subd: str, action: str) -> JSONResponse:
    # CSRF protection for the adopt5c_code without adding it around the entire '/setup' page
    token = request.cookies.get(auth.cookie_name('session'))
    try:
        _, aid, _ = db.get_account_by_token(token, db.LoginSessionKind.COOKIE)
    except db.CredentialsError:
        raise fastapi.HTTPException(401, "Please log in first.") from None
    if action not in ('view', 'issue', 'regenerate'):
        raise fastapi.HTTPException(400, "Invalid request.")
    with db.base_by_subd(subd, aid) as base:
        if base is None:
            raise fastapi.HTTPException(404, "This base router could not be found.")
        ip = request.client.host if request.client else "(unknown)"
        code, ott_id = db.get_adopt5c_code(base.id, api.adopt5l_route, action=action, ip=ip)
    if action != 'view':
        api.base_adoption_changed.emit(base.id)
    return JSONResponse({'code': code, 'ott_id': ott_id}, headers={'Cache-Control': 'no-store'})


@ui.page('/setup/{subd}')
def setup(client: Client, subd: str):
    try:
        lsid, aid, kind = auth.require_login(client)
    except db.CredentialsError:
        return
    with db.base_by_subd(subd, aid) as base:
        if not base:
            sections = uif.parse_markdown_sections('base-not-found')
            if lk.sanitize_subd(subd) != subd:
                subd = ''  # avoid '{{ ' injection and don't show different subd if invalid format
            for i, s in enumerate(sections):
                sections[i] = s.replace('{subd}', subd)
            ui.run_javascript(f"document.title = '{sections[0]}'")
            uif.render_header(is_logged_in=True)
            idelem = uif.render_content(sections)
            return

    def render_add_devices():
        ui.label('Add a device name below:').classes('text-lg font-medium')
        name = ui.input(label='Device name').classes('w-full max-w-xl')

        def on_add_device() -> None:
            v = (name.value or '').strip()
            if not v:
                return
            with device_list:
                with ui.row().classes('items-center gap-3'):
                    ui.icon('devices')
                    ui.label(v).classes('text-base')
            name.value = ''

        ui.button('Add device', on_click=on_add_device)
        ui.separator().classes('w-full max-w-5xl my-6')
        device_list = ui.column().classes('w-full max-w-5xl gap-3')

    def save_name(e) -> None:
        name_field = e.sender
        if name_field.value == base.name:
            return
        name = (name_field.value or '').strip()
        if not 1 <= len(name) <= 70:
            name_field.value = base.name
            ui.notify("Enter a name of 1 to 70 characters.", type='warning')
            return
        if name != base.name:
            with db.base_by_subd(subd, aid) as current_base:
                if current_base is None:
                    ui.notify("This base router could not be found.", type='negative')
                    return
                current_base.name = name
            base.name = name
            ui.notify("Base router name saved.", type='positive')
        name_field.value = name

    def set_base_name(obj) -> None:
        obj.set_value(base.name)
        obj.on('blur', save_name)

    sections = uif.parse_markdown_sections('setup')
    ui.run_javascript(f"document.title = '{sections[0]}'")
    uif.render_header(is_logged_in=True)
    idelem = uif.render_content(sections)
    adopt5c_code_obj = None
    adopt5c_code_ott_id = None
    adopt5c_code_time_label = None
    adopt6e_label = None
    adopt6e_state = None
    adopt5c_code_lock = asyncio.Lock()
    adopt5c_code_url = f'{conf.get('frontend.site_code')}/setup/{base.subd}/adopt5c_code'
    restoring_step = True  # True→rebuilding, use 'view'; False→stepper is built, use 'issue'

    def set_activity_status(obj, message, active):
        frame = adopt6e_frames[adopt6e_frame]
        obj.set_content(message.replace('{spinner}', frame))
        # the browser must detect missing updates without relying on the lost connection
        client.run_javascript(f'''
            await getElement({obj.id})?.$nextTick();
            const status = getHtmlElement({obj.id});
            if (!status) return;
            clearTimeout(status.adoptionTimeout);
            const spinner = status.querySelector('.spinner6e');
            if (spinner) spinner.textContent = '{frame}';
            if ({json.dumps(active)}) {{
                status.adoptionTimeout = setTimeout(() => {{
                    const spinner = status.querySelector('.spinner6e');
                    if (spinner?.getClientRects().length)
                        spinner.textContent = "⠿ (connection lost) ";
                }}, 7000);
            }}
        ''')  # 'disconnected' message after 7 seconds of no events

    async def load_adopt5c_code(obj, action):
        nonlocal adopt5c_code_ott_id
        # serialize this page's reads and rotations; refresh checks for cross-tab revocation
        async with adopt5c_code_lock:
            if obj.is_deleted:
                return
            adopt5c_code_ott_id = None
            url = json.dumps(f'{adopt5c_code_url}?action={action}')
            try:
                result = await client.run_javascript(  # calls setup_adopt5c_code()
                    f'''fetch({url}, {{
                        method: 'POST', mode: 'same-origin',
                        credentials: 'same-origin', redirect: 'error'
                    }}).then(r => r.ok ? r.json() : null).catch(() => null)''',
                    timeout=10,
                )
            except TimeoutError:
                result = None
            if not obj.is_deleted:
                code = result['code'] if result is not None else None
                adopt5c_code_ott_id = result['ott_id'] if result is not None else None
                obj.set_content(code or "(unable to display)")
                if code is not None:
                    adopt5c_code_timer.active = True
                api.adopt5c_code_time_left.emit(base.id)

    def set_adopt5c_code(obj):
        nonlocal adopt5c_code_obj
        adopt5c_code_obj = obj
        # an external link can make the hub page send its own same-origin POST; on a restored step,
        # read the existing code or status; entering the step issues the first code, and the
        # existing "Regenerate" link can recover a missing one
        action = 'view' if restoring_step else 'issue'
        ui.timer(0, lambda: load_adopt5c_code(obj, action), once=True)

    def set_adopt5c_code_time_label(obj):
        nonlocal adopt5c_code_time_label
        adopt5c_code_time_label = obj

    def on_adopt5c_code_time_refresh(changed_base_id):
        obj = adopt5c_code_time_label
        if obj is None or obj.is_deleted or changed_base_id != base.id:
            return
        text = "This code is no longer valid."
        with db.base_by_subd(subd, aid) as current_base:
            if current_base is not None:
                ls = (
                    db.get_login_session_by_id(adopt5c_code_ott_id)
                    if adopt5c_code_ott_id is not None
                    and current_base.ott_id == adopt5c_code_ott_id
                    else None
                )
                if current_base.adopt_state() == 'adopt6e':
                    text = "The code has been used and accepted."
                elif adopt5c_code_ott_id is not None and current_base.ott_id != adopt5c_code_ott_id:
                    if adopt5c_code_obj is not None and not adopt5c_code_obj.is_deleted:
                        adopt5c_code_obj.set_content("(code has been replaced)")
                elif ls is not None and ls.kind == db.LoginSessionKind.BASE_OTT:
                    remaining = ls.valid_until.replace(tzinfo=TimeZone.utc) - DateTime.now(
                        TimeZone.utc
                    )
                    if remaining.total_seconds() > 0:
                        # A still-valid code must not round down to zero seconds.
                        duration = uif.human_duration(max(remaining, TimeDelta(seconds=1)))
                        text = f"This code is valid for {duration}."
        obj.set_content(f'**{text}**')

    async def on_regenerate_adopt5c_code():
        obj = adopt5c_code_obj
        if obj is None:
            return
        with db.base_by_subd(subd, aid) as current_base:
            if current_base is None:
                ui.notify("This base router could not be found.")
                return
        if current_base.adopt_state() >= 'adopt6e':
            # note: if base is up, this is a race because next ping will invalidate the OTT
            # search: tag_invalidate_base_ott
            text = adopt_idelem['dialogs']['adopt5c_regenerate']
            with ui.dialog() as dialog, ui.card().classes('max-w-xl'):
                ui.label(text['message']).classes('text-subtitle2')
                button = lambda key, val: ui.button(text[key], on_click=lambda: dialog.submit(val))
                with ui.row().classes("w-full justify-end gap-2"):
                    button('cancel', False).props('flat')
                    button('confirm', True).props('flat color=negative')
            if not await dialog:
                return
        await load_adopt5c_code(obj, 'regenerate')

    def set_adopt6e_label(obj):
        nonlocal adopt6e_label
        adopt6e_label = obj
        if not restoring_step:
            on_adopt6e_status_refresh(base.id)

    def on_adopt6e_status_refresh(changed_base_id):
        nonlocal adopt6e_state
        obj = adopt6e_label
        if obj is None or obj.is_deleted or changed_base_id != base.id:
            return
        with db.base_by_subd(subd, aid) as updated_base:
            state = updated_base.adopt_state() if updated_base else None
        adopt6e_state = state
        messages = adopt_idelem['messages']['adopt6e_status']
        set_activity_status(
            obj, messages.get(state, messages['missing']), state in ('adopt5a', 'adopt6c')
        )

    def adoption_status_visible():
        return (
            adopt6e_state in ('adopt5a', 'adopt6c')
            and adopt6e_label is not None
            and not adopt6e_label.is_deleted
            and client.has_socket_connection
            and tabs.value == 'adopt'
            and any(
                isinstance(parent, ui.stepper) and parent.value == 'adopt6e'
                for parent in adopt6e_label.ancestors()
            )
        )

    upnp_status_label = None
    upnp_pending = False

    def upnp_result_text(current_base: db.Base) -> str:
        result = current_base.upnp_igd_url
        messages = adopt_idelem['messages']['door_upnp_status']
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

    def on_upnp_status_refresh(changed_base_id):
        nonlocal upnp_pending
        obj = upnp_status_label
        if obj is None or obj.is_deleted or changed_base_id != base.id:
            return
        with db.base_by_subd(subd, aid) as current_base:
            if current_base is None:
                upnp_pending = False
                set_activity_status(obj, "The base router could not be found.", False)
                return
        messages = adopt_idelem['messages']['door_upnp_status']
        if current_base.adopt_state() < 'adopt6e':
            upnp_pending = False
            set_activity_status(obj, messages['not_connected'], False)
            return
        task = db.get_upnp_discovery_task(base.id)
        upnp_pending = task is not None and task.status in (
            db.BaseTaskStatus.QUEUED,
            db.BaseTaskStatus.ASSIGNED,
        )
        if upnp_pending:
            message = messages['checking']
        else:
            message = upnp_result_text(current_base)
        set_activity_status(obj, message, upnp_pending)

    def door_way(value=None):
        methods = {
            'UPnP': db.DoorType.UPNP,
            'Manual': db.DoorType.MANUAL,
            'Swap routers': db.DoorType.DIRECT,
            'Skip': db.DoorType.NONE,
        }
        with db.base_by_subd(subd, aid) as current_base:
            if current_base is None:
                return None
            if value is not None:
                current_base.door_way = methods[value]
            return {method: label for label, method in methods.items()}.get(current_base.door_way)

    def check_upnp(again=False):
        with db.base_by_subd(subd, aid) as current_base:
            should_discover = current_base is not None and (
                again or current_base.door_way == db.DoorType.UPNP
            )
        if should_discover:
            api.discover_upnp(current_base, again=again)
        on_upnp_status_refresh(base.id)

    def set_upnp_status_label(obj):
        nonlocal upnp_status_label
        upnp_status_label = obj

    def is_upnp_step_open():
        return (
            upnp_status_label is not None
            and not upnp_status_label.is_deleted
            and tabs.value == 'adopt'
            and any(
                isinstance(parent, ui.stepper) and parent.value == 'door_upnp'
                for parent in upnp_status_label.ancestors()
            )
        )

    def on_upnp_adoption_refresh(changed_base_id):
        if changed_base_id == base.id and is_upnp_step_open():
            check_upnp()

    def on_adopt_path_change(path):
        db.set_setup_ui_path(base.id, path)
        if is_upnp_step_open():
            check_upnp()

    def on_tab_change(e):
        if e.value == 'adopt' and is_upnp_step_open():
            check_upnp()

    def upnp_status_visible(*, pending=True):
        return upnp_pending == pending and client.has_socket_connection and is_upnp_step_open()

    upnp_watchers[client.id] = (base.id, upnp_status_visible)
    client.on_delete(lambda: upnp_watchers.pop(client.id, None))
    adopt6e_watchers[client.id] = (base.id, adoption_status_visible)
    client.on_delete(lambda: adopt6e_watchers.pop(client.id, None))
    idelem_lambdas = {
        'base_name': set_base_name,
        'adopt5c_code': set_adopt5c_code,
        'adopt5c_code_time': set_adopt5c_code_time_label,
        'adopt6e_status': set_adopt6e_label,
        'door_upnp_status': set_upnp_status_label,
    }
    # subscribe before reading, so a ping during page creation cannot be missed
    api.base_adoption_changed.subscribe(on_adopt6e_status_refresh)
    api.base_adoption_changed.subscribe(on_adopt5c_code_time_refresh)
    api.base_adoption_changed.subscribe(on_upnp_adoption_refresh)
    api.adopt5c_code_time_left.subscribe(on_adopt5c_code_time_refresh)
    api.base_upnp_changed.subscribe(on_upnp_status_refresh)
    adopt5c_code_timer = ui.timer(
        10, lambda: api.adopt5c_code_time_left.emit(base.id), active=False
    )
    with ui.footer(fixed=True, bordered=True).classes('p-0').style(
        'background-color: var(--app-bg); color: inherit; '
        'padding-bottom: env(safe-area-inset-bottom);'
    ):
        with ui.tabs(on_change=on_tab_change).classes('w-full max-w-4xl mx-auto').props(
            'align=justify no-caps active-color=primary indicator-color=primary switch-indicator'
        ) as tabs:
            ui.tab('adopt', label='Set-up', icon='format_list_numbered')
            ui.tab('status', label='Status', icon='monitor_heart')
            ui.tab('settings', label='Settings', icon='settings')
    with ui.tab_panels(tabs, value='adopt').props(
        'animated transition-prev="slide-right" transition-next="slide-left" keep-alive'
    ).classes('w-full'):
        # register the regeneration listener when the panel is built, before the first render;
        # fixes Berror 63275 nicegui: Event listeners changed after initial definition
        with ui.tab_panel('adopt').on(
            'click',
            on_regenerate_adopt5c_code,
            js_handler=(
                '(e) => { const a = e.target.closest("a"); '
                'if (a && a.getAttribute("href") === "#adopt5c_regenerate") '
                '{ e.preventDefault(); emit(); } }'
            ),
        ).on(
            'click',
            lambda: check_upnp(again=True),
            js_handler=(
                '(e) => { const a = e.target.closest("a"); '
                'if (a && a.getAttribute("href") === "#door_upnp_again") '
                '{ e.preventDefault(); emit(); } }'
            ),
        ):
            adopt_idelem = uif.render_stepper(
                'adopt',
                idelem_lambdas,
                initial_path=base.setup_ui_path,
                on_path_change=on_adopt_path_change,
                radio_accessors={'door_method': door_way},
            )
            restoring_step = False
            on_adopt6e_status_refresh(base.id)
            if upnp_status_label is not None:
                check_upnp()
        with ui.tab_panel('status'):
            uif.render_stepper('enable')
            render_add_devices()
        with ui.tab_panel('settings'):
            ui.label('Test settings').classes('text-lg font-medium mt-4')
            with ui.element('div').classes('grid w-full grid-cols-1 gap-4 sm:grid-cols-2'):
                ui.input(label='LAN IP address', value='192.168.8.1')
                ui.input(label='LAN subnet mask', value='255.255.255.0')
                ui.input(label='Wi-Fi network name', value='BitBurrow')
                ui.select(['Auto', '1', '6', '11'], label='2.4 GHz Wi-Fi channel', value='Auto')
                ui.input(label='Primary DNS server')
                ui.number(label='DHCP lease time (hours)', value=12, min=1)
                ui.switch('DHCP server', value=True)
                ui.switch('Guest Wi-Fi')
                ui.switch('IPv6', value=True)
                ui.switch('Automatic firmware updates', value=True)


###
### page: /login_sessions
###


@ui.page('/login_sessions')
def login_sessions(client: Client):
    try:
        lsid, aid, kind = auth.require_login(client)
    except db.CredentialsError:
        return
    sections = uif.parse_markdown_sections('login_sessions')
    ui.run_javascript(f"document.title = '{sections[0]}'")
    uif.render_header(is_logged_in=True)
    idelem = uif.render_content(sections)

    columns = [
        {'name': 'id', 'sortable': True},  # columns[0]
        {'name': 'login', 'sortable': True},  # columns[1]
        {'name': 'device', 'sortable': True},
        {'name': 'ip', 'sortable': True},
        {'name': 'last_activity'},
        {'name': 'valid_for'},
        {'name': 'valid', 'classes': 'hidden', 'headerClasses': 'hidden'},
        {'name': 'current', 'classes': 'hidden', 'headerClasses': 'hidden'},
        {'name': 'action', 'align': 'center'},
    ]
    for c in columns:
        c['label'] = c['name'].replace('_', ' ').upper()
        c['field'] = c['name']
    if kind != db.AccountKind.ADMIN:
        # hide id, login
        columns[0]['classes'] = 'hidden'
        columns[0]['headerClasses'] = 'hidden'
        columns[1]['classes'] = 'hidden'
        columns[1]['headerClasses'] = 'hidden'

    def build_rows(lsid):
        rows = list()
        now = DateTime.now(TimeZone.utc)
        id_to_query = None if kind == db.AccountKind.ADMIN else aid
        for s in db.iter_get_login_session_by_account_id(aid=id_to_query):
            device = uif.human_user_agent(s.user_agent)
            last_activity = uif.human_duration(now - s.last_activity.replace(tzinfo=TimeZone.utc))
            valid = s.valid_until.replace(tzinfo=TimeZone.utc) - now
            valid_for = uif.human_duration(valid, positive_only=True)
            rows.append(
                {
                    'id': s.id,
                    'login': s.account.login,
                    'device': "Current device" if s.id == lsid else device,
                    'ip': s.ip,
                    'last_activity': last_activity,
                    'valid_for': valid_for,
                    'valid': valid.total_seconds() > 0.0,
                    'current': s.id == lsid,
                }
            )
        return rows

    rows = build_rows(lsid)
    table = ui.table(
        columns=columns,
        rows=rows,
        row_key='id',
        column_defaults={'align': 'left'},
    )
    table.add_slot(  # hide 'log out' for not-valid rows and, to avoid confustion, current device
        'body-cell-action',
        '''
            <q-td :props="props">
                <q-btn
                  v-if="props.row.valid && !props.row.current"
                  label="Log out"
                  color="red"
                  @click="() => $parent.$emit('log_out', props.row)"
                  flat
                />
            </q-td>
        ''',
    )
    table.add_slot(  # make 'device' column bold for current device
        'body-cell-device',
        '''
            <q-td :props="props">
                <span :style="props.row.current ? 'font-weight: bold' : ''">
                    {{ props.row.device }}
                </span>
            </q-td>
        ''',
    )

    def on_log_out(e):
        db.log_out(e.args['id'])
        table.rows = build_rows(lsid)
        table.update()
        if e.args['current']:  # keep this in case we decide to allow 'log out' for current device
            ui.notify("You have been logged out.", color='warning')
            ui.timer(3, lambda: ui.navigate.to('/login'), once=True)

    table.on('log_out', on_log_out)

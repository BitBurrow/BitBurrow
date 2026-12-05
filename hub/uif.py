import ast
from datetime import datetime as DateTime, timedelta as TimeDelta, timezone as TimeZone
from nicegui import app, ui, Client
import lxml.html
import tinycss2
import tinycss2.serializer
import os
import re
import logging
import urllib.parse
import yaml
import zoneinfo
import hub.auth as auth
import hub.config as conf
import hub.login_key as lk
import hub.util as util

Berror = util.Berror
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)  # will be throttled by handler log level (file, console)

###
### HTML page set-up
###


def prefix_content_url(url: str, base_path: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if not url or url.startswith(('#', '?')) or parsed.scheme or parsed.netloc:
        return url
    return conf.get('frontend.site_code') + urllib.parse.urljoin(base_path, url)


def prefix_css_tokens(tokens, base_path: str, url_strings: bool = False):
    import_url = False
    for token in tokens:
        if token.type == 'url' or (token.type == 'string' and (import_url or url_strings)):
            token.value = prefix_content_url(token.value, base_path)
            quoted = '"' + tinycss2.serializer.serialize_string_value(token.value) + '"'
            token.representation = f'url({quoted})' if token.type == 'url' else quoted
        elif token.type == 'function':
            prefix_css_tokens(
                token.arguments,
                base_path,
                token.lower_name in ('url', 'image-set', '-webkit-image-set'),
            )
        elif hasattr(token, 'content'):
            prefix_css_tokens(token.content, base_path)
        if token.type not in ('whitespace', 'comment'):
            import_url = token.type == 'at-keyword' and token.lower_value == 'import'


def prefix_css_urls(content: str, base_path: str = '/') -> str:
    """Rewrite CSS URL tokens, including quoted imports and nested functions."""
    if not conf.get('frontend.site_code'):
        return content
    tokens = tinycss2.parse_component_value_list(content)
    prefix_css_tokens(tokens, base_path)
    return tinycss2.serialize(tokens)


def prefix_content_urls(content: str, base_path: str = '/') -> str:
    """Prefix local URLs in raw HTML, which bypasses NiceGUI's URL handling."""
    if not conf.get('frontend.site_code'):
        return content
    element = lxml.html.fragment_fromstring(content, create_parent='div')
    for node, attribute, url, offset in element.iterlinks():
        if attribute is None or attribute == 'style':
            continue  # CSS needs its own parser below.
        value = node.get(attribute)
        node.set(
            attribute,
            value[:offset] + prefix_content_url(url, base_path) + value[offset + len(url) :],
        )
    for node in element.iter():
        if node.tag == 'style' and node.text:
            node.text = prefix_css_urls(node.text, base_path)
        if 'style' in node.attrib:
            node.set('style', prefix_css_urls(node.get('style'), base_path))
    return lxml.html.tostring(element, encoding='unicode')[5:-6]  # remove the temporary div wrapper


def unwrap_markdown_paragraph(content: str) -> str:
    """Remove the wrapper only when the HTML contains a single paragraph."""
    fragment = lxml.html.fragment_fromstring(content, create_parent='div')
    if (
        len(fragment) == 1
        and fragment[0].tag == 'p'
        and not (fragment.text or '').strip()
        and not (fragment[0].tail or '').strip()
    ):
        fragment[0].tail = None
        fragment[0].drop_tag()
        return lxml.html.tostring(fragment, encoding='unicode')[5:-6]
    return content


def markdown(content: str, inline=True):
    """Call ui.markdown() while fixing URLs in markdown for site_code."""
    request = ui.context.client.request
    base_path = request.url.path.removeprefix(request.scope.get('root_path', '')) or '/'
    # the callback rewrites URLs; retain NiceGUI's client-side HTML sanitization too
    s = lambda rendered: prefix_content_urls(
        unwrap_markdown_paragraph(rendered) if inline else rendered, base_path
    )
    return ui.markdown(content, sanitize=s).props('sanitize')


def enable_external_links_new_tab():
    """Add JavaScript to the page to make external links open in a new browser tab."""

    ui.run_javascript(r'''
            (function() {
              if (window.__ng_ext_link_handler_installed) return;
              window.__ng_ext_link_handler_installed = true;
              const handler = (e) => {
                if (e.defaultPrevented || e.button !== 0 || e.metaKey ||
                    e.ctrlKey || e.shiftKey || e.altKey) return;
                const path = e.composedPath ? e.composedPath() : [];
                const a = path.find(n => n && n.tagName === 'A' && n.href);
                if (!a) return;
                try {
                  const hrefAttr = a.getAttribute('href') || '';
                  const url = new URL(a.href, location.href);
                  const isHttp = /^https?:$/i.test(url.protocol);
                  const isInternal = isHttp && (
                    url.origin === location.origin ||
                    hrefAttr.startsWith('/') ||
                    !/^\w+:/.test(hrefAttr)
                  );
                  if (isHttp && !isInternal) {
                    e.preventDefault();
                    e.stopPropagation();
                    if (e.stopImmediatePropagation) e.stopImmediatePropagation();
                    window.open(url.href, '_blank', 'noopener,noreferrer');
                  }
                } catch (_) {}
              };
              document.removeEventListener('click', window.__ng_ext_link_handler, true);
              window.__ng_ext_link_handler = handler;
              document.addEventListener('click', handler, true);
            })();
        ''')


###
### human display utils
###


async def client_timezone(client: Client) -> str:
    """Detect and cache browser timezone name in client.storage."""
    tz_name = client.storage.get('timezone')
    if tz_name:
        return tz_name
    tz_name = await client.run_javascript('return Intl.DateTimeFormat().resolvedOptions().timeZone')
    client.storage['timezone'] = tz_name
    return tz_name


async def format_time(t: DateTime, client: Client) -> str:
    if t.tzinfo is None or t.tzinfo.utcoffset(t) is None:
        t = t.replace(tzinfo=TimeZone.utc)
    tz_name = await client_timezone(client)
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        local_dt = t
    else:
        local_dt = t.astimezone(tz)
    offset = local_dt.utcoffset() or TimeDelta(0)
    total_minutes = int(offset.total_seconds() // 60)
    sign = '+' if total_minutes >= 0 else '-'
    hours, minutes = divmod(abs(total_minutes), 60)
    if minutes:
        utc_part = f'UTC{sign}{hours:02d}:{minutes:02d}'
    else:
        utc_part = f'UTC{sign}{hours}'
    return f'{local_dt:%Y-%m-%d %H:%M} ({utc_part})'


def human_duration(delta: TimeDelta, positive_only=False) -> str:
    """Converts duration into short, human-readable duration, e.g. '30 hours'."""
    if delta is None:
        return '–'
    seconds = int(delta.total_seconds())
    if positive_only and seconds <= 0:
        return '–'
    if seconds < 0:
        sign = '-'
        seconds = abs(seconds)
    else:
        sign = ''
    if seconds < 100:
        value = seconds
        unit = "second"
    elif seconds < 6000:  # 100 minutes
        value = (seconds + 30) // 60  # round to the nearest minute
        unit = "minute"
    elif seconds < 180_000:  # 50 hours
        value = (seconds + 1800) // 3600
        unit = "hour"
    elif seconds < 2_592_000:  # 30 days
        value = (seconds + 43200) // 86400
        unit = "day"
    elif seconds < 6_048_000:  # 10 weeks
        value = (seconds + 302400) // 604800
        unit = "week"
    elif seconds < 51_840_000:  # 20 months
        value = (seconds + 1_296_000) // 2_592_000
        unit = "month"
    else:
        value = (seconds + 15_768_000) // 31_536_000
        unit = "year"
    if value != 1:
        unit += 's'
    return f'{sign}{value} {unit}'


def human_user_agent(ua: str) -> str:
    if not ua:
        return "Unknown device"
    os_name = 'Unknown OS'
    if 'Windows' in ua:
        os_name = 'Windows'
    elif 'Macintosh' in ua or 'Mac OS X' in ua:
        os_name = 'macOS'
    elif 'Linux' in ua and 'Android' not in ua:
        os_name = 'Linux'
    elif 'Android' in ua:
        os_name = 'Android'
    elif 'iPhone' in ua:
        os_name = 'iPhone iOS'
    elif 'iPad' in ua:
        os_name = 'iPad iOS'
    browser = "Browser"
    if 'Edg/' in ua or 'Edge/' in ua:
        browser = 'Edge'
    elif 'Chrome/' in ua and 'Chromium' not in ua:
        browser = 'Chrome'
    elif 'Safari/' in ua and 'Chrome/' not in ua:
        browser = 'Safari'
    elif 'Firefox/' in ua:
        browser = 'Firefox'
    elif 'Chromium' in ua:
        browser = 'Chromium'
    return f'{browser} on {os_name}'


###
### elements that can go in ctags
###


def input(
    placeholder: str = '',
    label: str = '',
    icon: str = None,
    icon_position: str = 'left',
    readonly: bool = False,
    align: str = 'left',
    font_size: str = None,  # e.g. '14px', '1rem'
    show_copy: bool = False,
    max_length: int = None,
    login_key: bool = False,  # enforce login key or invite code entry
    password: bool = False,
):
    def valid_login_key(v: str):
        if lk.has_invalid_chars(v):
            return f"Input character not valid here"
        if len(v) > lk.login_key_len_styled:
            return f"Input too long"
        return None

    # docs: https://nicegui.io/documentation/input
    # names for icons: https://quasar.dev/vue-components/icon/#ionicons
    props = [f'input-class="text-{align}"']
    if readonly:
        props.append('readonly')  # QInput readonly prop
    if max_length:
        props.append(f'maxlength={max_length}')
    classes = ['w-full', 'max-w-xl']
    if login_key:
        props.append('input-class="text-uppercase"')  # capitalize input (.value still mixed case)
        # classes.append('text-uppercase')  # shows "INVITE CODE" rather than "Invite code"
        # or this instead: 'text-transform: uppercase'
    obj = (
        ui.input(
            label=label,
            placeholder=placeholder,
            validation=valid_login_key if login_key else None,
            password=password,
            password_toggle_button=password,
        )
        .props(' '.join(props))
        .classes(' '.join(classes))
    )
    if font_size:
        obj.style(f'font-size: {font_size}')
    if icon:
        with obj.add_slot('prepend' if icon_position == 'left' else 'append'):
            ui.icon(icon).classes('opacity-80')

    def on_copy(o=obj) -> None:
        ui.clipboard.write(o.value or '')
        ui.notify('Copied to clipboard')

    if show_copy:
        with obj.add_slot('append'):
            ui.button('Copy', on_click=on_copy).props('flat dense')
    return obj


def label(text: str, align='left', inline=True):
    return markdown(text, inline=inline).classes(f'w-full text-{align} max-w-xl')


def headline(text: str, align='center'):
    return markdown(text).classes(f'w-full text-{align} text-3xl')


def image(source='', align='left', alt='', width=None):
    # NiceGUI adds the mount prefix to root-relative image URLs.
    img = ui.image(source if '/' in source else f'/ui/img/{source}').props(f'alt={alt}')
    if width:
        if width.endswith('%'):
            img.style(f'width:{width};')
        elif width.replace('.', '', 1).isdigit():
            img.style(f'width:{width}px;')
        else:
            img.style(f'width:{width};')
    if align == 'center':
        img.classes('mx-auto block')
    elif align == 'right':
        img.classes('ml-auto block')
    elif align == 'left':
        img.classes('mr-auto block')
    return img


def button(text='', align='left'):
    cls = {'center': 'mx-auto', 'right': 'ml-auto'}.get(align, '')
    return ui.button(text).classes(cls) if cls else ui.button(text)


def floating_button(icon='', position='bottom-right'):
    ui.add_head_html('''<style>html, body { overflow-x: hidden; }</style>''')
    with ui.page_sticky(position=position, x_offset=18, y_offset=18):
        return ui.button(icon=icon).props('round fab color=primary')


def checkbox(label='', value=False, icon=None):
    row = ui.row().classes('items-center gap-2')
    with row:
        if icon:
            ui.icon(icon).classes('opacity-80')
        return ui.checkbox(label, value=value)


def code_block(text='', language='python'):
    # docs: https://nicegui.io/documentation/code
    # languages from "Short name(s)" column here: https://pygments.org/languages/
    # the classes 'max-w-full overflow-x-auto' make it horizontally scrollable when needed
    return ui.code(content=text, language=language).classes('max-w-full overflow-x-auto')


def comment(text=''):  # for adding author comments within the .md file
    return None


elements_available = {
    'input': input,
    'label': label,
    'headline': headline,
    'image': image,
    'button': button,
    'floating_button': floating_button,
    'checkbox': checkbox,
    'code_block': code_block,
    'comment': comment,
}


###
### process ctags in Markdown files
###


def parse_kwargs(param_str: str):
    """Convert a string, e.g. 'length=2, prefix="fo"', into kwargs safely."""
    tree = ast.parse(f"f({param_str})", mode="exec")
    call = tree.body[0].value
    kwargs = dict()
    for kw in call.keywords:
        kwargs[kw.arg] = ast.literal_eval(kw.value)
    return kwargs


def split_at_ctags(text: str) -> list[str]:
    """Split text at '{{ ... }}' ctags.

    Returns a list of strings where each piece either does not contain '{{ ', or
    it starts with '{{ ' and ends with ' }}'. Raises an exception on unmatched or nested ctags.
    """
    ctags: list[str] = list()
    i = 0
    len_text = len(text)
    while i < len_text:
        start = text.find("{{ ", i)
        if start == -1:  # no more ctags
            if i < len_text:
                ctags.append(text[i:])
            break
        if start > i:  # plain text before the ctag
            ctags.append(text[i:start])
        end = text.find(" }}", start)
        if end == -1:
            raise Berror(f"B04365 unmatched ctag: {text[start:start + 10]}...")
        nested = text.find("{{ ", start + 3, end)
        if nested != -1:
            raise Berror(f"B68301 nested '{{ ... }}' ctags are not allowed: {text[start:end+3]}")
        ctags.append(text[start : end + 3])
        i = end + 3
    return ctags


def render_markdown_with_ctags(md: str, idelem: dict[str, object], within=None, inline=False):
    if not inline and '{{ label(' in md:
        paragraphs = re.split(r'(\n[ \t]*\n)', md)
        for i in range(0, len(paragraphs), 2):
            parts = split_at_ctags(paragraphs[i])
            tags = [part for part in parts if part.startswith('{{ ')]
            if not tags or any(not tag.startswith('{{ label(') for tag in tags):
                continue
            if not any(part.strip() for part in parts if not part.startswith('{{ ')):
                continue  # a standalone label keeps its block layout
            render_markdown_with_ctags(''.join(paragraphs[:i]), idelem, within)
            with within or ui.context.slot:
                paragraph = ui.element('div').classes('w-full')
            render_markdown_with_ctags(paragraphs[i], idelem, paragraph, inline=True)
            render_markdown_with_ctags(''.join(paragraphs[i + 1 :]), idelem, within)
            return
    splits = split_at_ctags(md)
    for split in splits:
        obj = None
        obj_inline = inline
        if inline and split[:1].isspace():
            with within or ui.context.slot:
                ui.label(' ').classes('inline')
        if split.startswith('{{ '):
            # parse ctag, e.g. 'image(source="abc.png", width="50%")'
            m = re.fullmatch(r'\s*([^\d\W]\w*)\(([^\)]*)\)\s*', split[3:-3])
            if not m:
                raise Berror(f"B75468 syntax error in ctag: {split}")
            if m.group(1) not in elements_available:
                raise Berror(f"B50657 unknown element '{m.group(1)}' in: {split}")
            try:
                params = parse_kwargs(m.group(2))
            except (SyntaxError, ValueError, AttributeError, IndexError, TypeError):
                raise Berror(f"B76131 malformed parameters in: {m.group(0)}")
            id = params.get('id', None)
            if id:
                del params['id']  # don't pass to element
            if inline and m.group(1) == 'label':
                obj_inline = params.setdefault('inline', True)
            try:
                if within:
                    with within:
                        obj = (elements_available[m.group(1)])(**params)
                else:
                    obj = (elements_available[m.group(1)])(**params)
            except TypeError as e:
                raise Berror(f"B63098 error in '{m.group(0)}': {e}")
            if id:
                idelem[id] = obj
        else:
            split_bare = split.strip(' \t\r\n')
            if split_bare:  # avoid extra vertical space between elements
                if within:
                    with within:
                        obj = markdown(split_bare, inline=inline)
                else:
                    obj = markdown(split_bare, inline=inline)
                for id in re.findall(r'\[[^]]+\]\(#([a-zA-Z_]\w*)\)', split_bare):
                    idelem[id] = obj  # allow callbacks on inline Markdown links
        if obj_inline and obj is not None:
            obj.classes('inline', remove='w-full max-w-xl')
            if split[-1:].isspace():
                with within or ui.context.slot:
                    ui.label(' ').classes('inline')


def render_expansion(title_md: str, within=None):
    exp_css = 'w-full rounded-xl shadow-sm'
    if within:
        with within:
            e = ui.expansion(icon='chevron_right').props('dense').classes(exp_css)
    else:
        e = ui.expansion(icon='chevron_right').props('dense').classes(exp_css)
    with e.add_slot('header'):
        # using ui.row() with ui.icon() and ui.markdown() split bullet when screen was narrow
        content = f'▶\u2000 **{title_md.lstrip("# \t")}**'  # EN QUAD to force space after bullet
        markdown(content).classes('!m-0 !p-0 text-sm font-base')
    return e


###
### parse Markdown files
###


def parse_markdown_sections(md_page: str):
    md_path = os.path.join(util.ui_path, f'{md_page}.md')
    with open(md_path, 'r', encoding='utf-8') as f:
        md = f.read()
    lines = md.splitlines(keepends=True)
    root = None
    stack = list()
    current_section = None
    buffer = ''
    heading_re = re.compile(r'^(#+)\s+(.*)\s*$')
    for line in lines:
        m = heading_re.match(line)
        if m:
            hashes, title_md = m.groups()
            level = len(hashes)
            title = title_md.lstrip('# \t')
            if buffer and current_section is not None:
                current_section.append(buffer)
            buffer = ''
            if root is None:
                root = [title]
                stack = [(level, root)]
                current_section = root
                continue
            if title == '..':  # special end-of-section marker
                if len(stack) > 1:
                    stack.pop()
                current_section = stack[-1][1]
                continue
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = root if not stack else stack[-1][1]
            new_node = [title]
            parent.append(new_node)
            stack.append((level, new_node))
            current_section = new_node
        else:
            buffer += line
    if buffer and current_section is not None:
        current_section.append(buffer)
    return root


def render_header(is_logged_in: bool):
    enable_external_links_new_tab()
    ui.colors(  # docs: https://nicegui.io/documentation/colors
        primary='#177245',  # our app color, "dark spring green"
        # see also 'theme.css'
    )
    # in dark mode, prevent brief all-white page when switching pages
    ui.add_head_html(r'''
            <meta name="color-scheme" content="dark light">
            <style>
              html, body { background: #ecf2ef; }
              @media (prefers-color-scheme: dark) { html, body { background: #0f1412; } }
            </style>
        ''')
    with ui.header().classes('app-header w-full'):  # top header bar
        with ui.row().classes('w-full items-center no-wrap'):
            logo_icon = ui.image('/ui/img/bitburrow.png').style('width: 4rem; height: auto;')
            logo_icon.on('click', lambda: ui.navigate.to('/home'))
            ui.space()
            menu_icon = (
                ui.icon('menu')
                .classes('cursor-pointer scale-175')
                .style('color: var(--header-fg);')
            )
            # or: ui.button('Menu').props('flat').style('color: var(--app-bg) !important;')
            with ui.menu().props('anchor="top right" self="bottom right"') as menu:
                if is_logged_in:
                    ui.menu_item("Home", lambda: ui.navigate.to('/home'))
                    ui.menu_item("View login sessions", lambda: ui.navigate.to('/login_sessions'))
                    ui.menu_item("About", lambda: ui.navigate.to('/about'))
                    ui.separator()
                    ui.menu_item("Log out", on_click=auth.log_out)
                else:
                    ui.menu_item("About", lambda: ui.navigate.to('/about'))
                    ui.menu_item("Log in", lambda: ui.navigate.to('/login'))
            menu_icon.on('click', lambda e: menu.open())
    # set a maximum width for page content so images on desktop aren't huge
    ui.query('.nicegui-content').classes('w-full max-w-4xl mx-auto text-base lg:text-lg')


def render_content(sections):
    within = list()  # expansion object stack
    within.append(None)  # something for the outer-most level to build on
    idelem: dict[str, object] = dict()  # map each element ID to its actual object
    stack = list()  # the part of the tree that is left to traverse
    stack.append(sections[1:])  # push the list without title
    while len(stack):  # depth-first traversal of sections
        secs = stack.pop()
        for i, sec in enumerate(secs):
            if isinstance(sec, str):
                w = within[-1]  # current expansion object
                render_markdown_with_ctags(sec, idelem, w)
            else:  # sec is a list representing a section header and sections
                assert isinstance(sec[0], str)
                w = within[-1]  # current expansion object
                within.append(render_expansion(sec[0], w))
                stack.append(secs[i + 1 :])  # remainder of current list
                stack.append(sec[1:])  # sublist without title
                break
        else:  # done with secs at this level
            within.pop()
    return idelem


def split_radio_markdown(md: str, step_id: str):
    before_lines = list()
    after_lines = list()
    choices = list()
    chosen = None  # current choice
    found_group = False
    for line in md.splitlines(keepends=True):
        bare_line = line.rstrip('\r\n')
        match = re.fullmatch(r' *\* +\( *\) +\*\*([^*\r\n]+)\*\*(.*)', bare_line)
        if match:
            if found_group and chosen is None:
                raise Berror(f"B42068 multiple radio groups in step {step_id!r}")
            if chosen is not None:
                choices.append(tuple(chosen))
            label = match.group(1).strip()
            if not label:
                raise Berror(f"B90631 empty radio label in step {step_id!r}")
            chosen = [label, match.group(2).rstrip()]
            found_group = True
            continue
        if chosen is not None:
            if bare_line.strip() and line[:1].isspace():
                description = chosen[1].rstrip()
                continuation = bare_line.strip()
                chosen[1] = f'{description} {continuation}' if description else f' {continuation}'
                continue
            choices.append(tuple(chosen))
            chosen = None
        if found_group:
            after_lines.append(line)
        else:
            before_lines.append(line)
    if chosen is not None:
        choices.append(tuple(chosen))
    return ''.join(before_lines), choices, ''.join(after_lines)


def validate_stepper_data(data, yaml_path):
    if not isinstance(data, dict):
        raise Berror(f"B82174 root level must be dict in {yaml_path}")
    if not isinstance(data.get('pre_md'), str):
        raise Berror(f"B82175 'pre_md' must be type str in {yaml_path}")
    if not isinstance(data.get('flows'), list):
        raise Berror(f"B82176 'flows' must be type list in {yaml_path}")
    if len(data['flows']) < 1:
        raise Berror(f"B82177 'flows' must contain at least 1 flow in {yaml_path}")
    flows = data['flows']
    flows_by_id = dict()
    id_map = dict()
    for flow in flows:
        if not isinstance(flow, list) or not flow:
            raise Berror(f"B50427 empty or invalid flow in {yaml_path}")
        for s in flow:
            if not isinstance(s, dict) or not all(
                isinstance(s.get(field), str) for field in ('id', 'title', 'md')
            ):
                raise Berror(f"B26754 invalid step in {yaml_path}")
            step_id = s['id']
            if not step_id or step_id in ('pre_md', 'dialogs', 'messages'):
                raise Berror(f"B85146 invalid id {step_id!r} in {yaml_path}")
            if step_id in id_map:
                raise Berror(f"B33451 duplicate id {step_id!r} in {yaml_path}")
            id_map[step_id] = s
            help_data = s.get('help')
            if help_data is not None and (
                not isinstance(help_data, dict)
                or not all(isinstance(help_data.get(field), str) for field in ('title', 'md'))
            ):
                raise Berror(f"B45317 invalid step help in {yaml_path}")
            before, choices, after = split_radio_markdown(s['md'], step_id)
            s.update(radio_before=before, radio_choices=choices, radio_after=after)
            labels = [label for label, _ in choices]
            if len(labels) != len(set(labels)):
                raise Berror(f"B17350 duplicate radio label in step {step_id!r}")
            ids = s.get('ids', {})
            if 'ids' in s and (
                not isinstance(ids, dict)
                or not ids
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in ids.items())
            ):
                raise Berror(f"B63925 empty or invalid ids mapping in step {step_id!r}")
            if len(ids) == 1:
                if '' not in ids or labels:
                    raise Berror(f"B71269 step {step_id!r} needs one empty key and no radios")
            elif set(labels) != set(ids):
                raise Berror(f"B58641 radio labels do not match ids in step {step_id!r}")
            if len(set(ids.values())) != len(ids):
                raise Berror(f"B41603 duplicate ids target in step {step_id!r}")
        flows_by_id[flow[0]['id']] = flow
    for s in id_map.values():
        for target in s.get('ids', {}).values():
            if target not in flows_by_id:
                raise Berror(f"B29874 target {target!r} in step {s['id']!r} is not a flow start")
    reachable_by_flow = dict()

    def verify_no_step_twice(flow_id, route):
        if flow_id in route:
            route_str = '/'.join(route + [flow_id]) + '/'
            raise Berror(f"B05059 recursive flow route {route_str}")
        if flow_id in reachable_by_flow:
            return reachable_by_flow[flow_id]
        reached = {flow_id}
        for step in flows_by_id[flow_id]:
            alternatives = set()
            for sub_id in step.get('ids', {}).values():
                sub_reached = verify_no_step_twice(sub_id, route + [flow_id])
                repeated = reached & sub_reached
                if repeated:
                    repeated_str = ', '.join(sorted(repeated))
                    raise Berror(
                        f"B05060 flow {flow_id!r}, step {step['id']!r} can repeat "
                        f"previously entered flows: {repeated_str}"
                    )
                alternatives.update(sub_reached)
            # alternative branches may overlap, but later calls must not revisit any of them
            reached.update(alternatives)
        reachable_by_flow[flow_id] = reached
        return reached

    verify_no_step_twice(flows[0][0]['id'], [])
    return data, flows_by_id, id_map


class StepperLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise Berror(f"B19389 duplicate YAML mapping key at line {node.start_mark.line + 1}")
        return mapping


def load_stepper_data(yaml_path: str):
    try:
        with open(yaml_path, 'r', encoding='utf-8') as f:
            data = yaml.load(f, Loader=StepperLoader)
        return validate_stepper_data(data, yaml_path)
    except Berror as e:
        logger.error(str(e))
    except (yaml.YAMLError, OSError, RecursionError) as e:
        logger.error(f"B82173 cannot load setup YAML {yaml_path}: {e}")
        return None


def selected_step_flow(step, selections):
    ids = step.get('ids', {})
    selected = selections.get(step['id'])
    if selected in ids.values():
        return selected
    if step['radio_choices']:
        return ids[step['radio_choices'][0][0]]
    return next(iter(ids.values()), None)


def stepper_routes(flows_by_id, route, selections):
    """Return the valid saved prefix and the full route, without executing step callbacks."""
    displayed = []
    retained = 0
    following_route = True
    pending = [iter(next(iter(flows_by_id.values())))]
    while pending:
        step = next(pending[-1], None)
        if step is None:
            pending.pop()  # return to the step after this flow's caller
            continue
        displayed.append(step['id'])
        if following_route and retained < len(route) and step['id'] == route[retained]:
            retained += 1
        else:
            following_route = False
        target = selected_step_flow(step, selections)
        if target is not None:
            # past branch choices come from the route, including choices skipped via heading clicks
            if following_route and retained < len(route):
                if route[retained] in step['ids'].values():
                    target = route[retained]
            pending.append(iter(flows_by_id[target]))
    return route[:retained], displayed


def render_stepper(
    stage: str,  # which 'setup-*.yaml'
    idelem_lambdas: dict = None,  # element ID → read-only callback(element, YAML data)
    initial_route: list[str] = None,
    selections: dict = None,
    on_route_change=None,
    on_selection_change=None,
    on_step_change=None,  # (step ID, execute_actions); False only during initialization
    stepper_data=None,
):
    """Build and initialize the stepper; return the element map or None if loading fails."""
    if idelem_lambdas is None:
        idelem_lambdas = dict()
    if stepper_data is None:
        yaml_path = os.path.join(util.ui_path, f'setup-{stage}.yaml')
        stepper_data = load_stepper_data(yaml_path)
    if stepper_data is None:
        return None
    data, flows_by_id, id_map = stepper_data
    selections = dict(selections or {})
    initial_route = list(initial_route or [])
    route, projected = stepper_routes(flows_by_id, initial_route, selections)
    if discarded := initial_route[len(route) :]:
        logger.info(f"B50428 discarded invalid setup route suffix: {discarded!r}")
    route = route or projected[:1]
    idelem = {step_id: {} for step_id in id_map}
    idelem.update(pre_md={}, dialogs=data.get('dialogs', {}), messages=data.get('messages', {}))
    done_set_contents = {}
    radios = {}
    next_buttons = {}
    step_elements = {}
    displayed = []
    changing_step = False

    def set_contents(step_id):
        for obj_id, obj in idelem[step_id].items():
            key = (step_id, obj_id)
            callback = idelem_lambdas.get(obj_id)
            if callback is not None and done_set_contents.get(key) is not obj:
                callback(obj, data)
                done_set_contents[key] = obj

    render_markdown_with_ctags(data['pre_md'], idelem['pre_md'], None)
    stepper = ui.stepper(value=route[-1]).props('vertical header-nav').classes('w-full max-w-5xl')

    def save_selection(step_id, target):
        selections[step_id] = target
        if on_selection_change is not None:
            on_selection_change(step_id, target)

    def select_branch(step_id, target):
        if step_id != route[-1]:
            return
        save_selection(step_id, target)
        rebuild_steps()

    def go_to(step_id):
        nonlocal route, changing_step
        if step_id not in displayed:
            logger.warning(f"B74741 unknown step {step_id!r}")
            return
        route = displayed[: displayed.index(step_id) + 1]
        changing_step = True
        try:
            rebuild_steps()
            stepper.set_value(step_id)
        finally:
            changing_step = False
        if on_route_change is not None:
            on_route_change(list(route))
        set_contents(step_id)
        if on_step_change is not None:
            on_step_change(step_id, True)

    def go_back():
        if len(route) > 1:
            go_to(route[-2])
        else:
            if on_route_change is not None:
                on_route_change([])
            ui.navigate.to('/home')

    def go_next():
        step_id = route[-1]
        if step_id in radios:
            save_selection(step_id, radios[step_id].value)
        index = displayed.index(step_id)
        if index + 1 < len(displayed):
            go_to(displayed[index + 1])

    def on_heading_change(e):
        if not changing_step and e.value != route[-1]:
            go_to(e.value)

    def render_step_contents(s):
        step_id = s['id']
        render_markdown_with_ctags(s['radio_before'], idelem[step_id], None)
        if s['radio_choices']:
            choices = {
                s['ids'][label]: f'{label}\n{description}' if description else label
                for label, description in s['radio_choices']
            }
            radio = ui.radio(choices, value=selected_step_flow(s, selections)).classes('w-full')
            radios[step_id] = radio
            radio.on_value_change(lambda e: select_branch(step_id, e.value))
            radio.on(  # clicking the already-selected default records an explicit choice
                'click',
                lambda: select_branch(step_id, radio.value),
                js_handler='(e) => { if (e.target.closest(".q-radio")) emit(); }',
            )
            radio.add_slot(
                'label',
                r'''
                    <span>
                        <strong>{{ props.label.split('\n')[0] }}</strong><template
                            v-if="props.label.includes('\n')"
                        >{{ props.label.slice(props.label.indexOf('\n') + 1) }}</template>
                    </span>
                ''',
            )
        render_markdown_with_ctags(s['radio_after'], idelem[step_id], None)
        if help_data := s.get('help'):
            with render_expansion(help_data['title']):
                render_markdown_with_ctags(help_data['md'], idelem[step_id], None)

    def rebuild_steps():
        nonlocal displayed
        _, projected = stepper_routes(flows_by_id, route, selections)
        common = 0
        while common < min(len(displayed), len(projected)):
            if displayed[common] != projected[common]:
                break
            common += 1
        for step_id in displayed[common:]:
            stepper.remove(step_elements.pop(step_id))
            radios.pop(step_id, None)
            next_buttons.pop(step_id, None)
            idelem[step_id] = {}
        displayed = projected
        with stepper:
            for step_id in displayed[common:]:
                s = id_map[step_id]
                with ui.step(step_id, title=s['title']) as step:
                    step_elements[step_id] = step
                    render_step_contents(s)
                    with ui.stepper_navigation():
                        ui.button('Back', on_click=go_back).props('outline')
                        next_buttons[step_id] = ui.button('Next', on_click=go_next)
        for step_id, button in next_buttons.items():
            button.set_visibility(step_id != displayed[-1])

    stepper.on_value_change(on_heading_change)
    rebuild_steps()

    set_contents('pre_md')
    if on_route_change is not None and route != initial_route:
        on_route_change(list(route))
    set_contents(route[-1])
    if on_step_change is not None:
        on_step_change(route[-1], False)
    return idelem

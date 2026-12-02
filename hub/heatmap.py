from datetime import datetime as DateTime, timedelta as TimeDelta, timezone as TimeZone
import functools
from nicegui import ui
import hub.db as db

cell_size = 0.64  # all dimensions are in rem
gap = 0.2
label_width = 1.4
label_height = 1.0
max_weeks = int((36 - label_width) / (cell_size + gap))  # max-w-xl cards are at most 36rem wide
grid_style = f'gap: {gap}rem; font-size: 0.56rem; line-height: 0.8rem; margin-bottom: 0.4rem'
container_style = 'gap: 0.4rem; font-size: 0.6rem'
uptime_colors = (
    (990, '#16a34a', ">99%"),
    (970, '#84cc16', ">97%"),
    (950, '#eab308', ">95%"),
    (930, '#f97316', ">93%"),
    (-1, '#dc2626', "low"),
)


def grid_width(columns: int) -> str:
    # allow for subpixel rounding when the last column fits exactly
    return f'calc({label_width + columns * (cell_size + gap):g}rem - 0.02px)'


ui.add_css(  # each narrower breakpoint hides one more column from the left
    f'''
    .heatmap-container {{ container: heatmap / inline-size }}
    .heatmap-heading::after {{ content: " · past {max_weeks} weeks" }}
    @container heatmap (width < {grid_width(24)}) {{ .heatmap-hours {{ display: none }} }}
    @container heatmap (width >= {grid_width(24)}) {{ .heatmap-pairs {{ display: none }} }}
    '''
    + ''.join(
        f'@container heatmap (width < {grid_width(n)}) {{'
        f'.heatmap-grid {{ --heatmap-columns: {n - 1} }}'
        f'.heatmap-heading::after {{ content: " · past {n - 1} week{"s" if n > 2 else ""}" }}'
        f'.heatmap-col-{n} {{ display: none }}'
        f'.heatmap-grid:has(.heatmap-col-{n}[aria-pressed=true]) ~ [role=status] '
        '{ visibility: hidden } }'
        for n in range(max_weeks, 1, -1)
    ),
    shared=True,
)


class CellDetails:
    """Pair cell details with a selection that can be dismissed from its card."""

    def __init__(self, dismiss_on: ui.element | None = None):
        self.square: ui.element | None = None
        self.label: ui.label | None = None
        if dismiss_on is not None:
            dismiss_on.on(
                'click.capture',
                self.on_card_click,
                js_handler='''(event) => {
                    const cell = event.target.closest('[data-heatmap-cell]');
                    const active = document.activeElement;
                    if (active?.matches('[data-heatmap-cell]') && active !== cell &&
                        event.currentTarget.contains(active)) active.blur();
                    emit(cell?.getAttribute('data-heatmap-cell') ?? null);
                }''',
            )

    def render_label(self) -> ui.label:
        self.clear()
        self.label = (
            ui.label("")  # could put instructions here, e.g. "Tap a square for more details"
            .classes('w-full min-w-0 whitespace-normal break-words text-caption')
            .style('min-height: 2.5rem')
            .props('role=status aria-live=polite aria-atomic=true')
        )
        return self.label

    def clear(self) -> None:
        if self.square is not None and not self.square.is_deleted:
            self.square.style.pop('box-shadow', None)
            self.square.style.pop('z-index', None)
            self.square.props['aria-pressed'] = 'false'
        self.square = None
        if self.label is not None and not self.label.is_deleted:
            self.label.set_text('')

    def on_card_click(self, e) -> None:
        if self.label is None or e.args != self.label.html_id:
            self.clear()

    def select(self, label: ui.label, e) -> None:
        self.clear()
        self.square = e.sender
        self.square.style('box-shadow: 0 0 0 2px white, 0 0 0 6px #2563eb; z-index: 1')
        self.square.props['aria-pressed'] = 'true'
        self.label = label
        label.set_text(self.square.props['aria-label'])


def render_grid(
    start: DateTime,
    columns: int,
    cell_duration: TimeDelta,
    row_labels,
    column_label,
    sample,
    colors,
    on_select=None,
    show_legend: bool = False,
    details: CellDetails | None = None,
) -> None:
    """Fill [start, end) cells down each UTC column; None samples leave the background blank.
    Samples supply a numeric value and description. Colors have descending, exclusive
    lower bounds and legend labels; the last color also covers values below every bound.
    Tapping or focusing a cell reveals its description; activation also calls on_select.
    """
    start = start.replace(tzinfo=start.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
    rows = len(row_labels)
    if columns < 1 or rows < 1 or cell_duration <= TimeDelta(0) or not colors:
        raise ValueError("Heatmaps need positive dimensions, a positive duration, and colors")
    details = details or CellDetails()
    squares = []
    tracks = f'min({columns}, var(--heatmap-columns, {columns}))'
    with ui.grid(
        columns=f'{label_width}rem repeat({tracks}, {cell_size}rem)',
        rows=f'{label_height}rem repeat({rows}, {cell_size}rem)',
    ).classes('heatmap-grid').style(grid_style):
        for row, label in enumerate(row_labels, 2):
            ui.label(label).style(f'grid-column: 1; grid-row: {row}')
        for column in range(columns):
            # count grid lines from the right so the newest column stays in view
            from_right = columns - column
            position = f'grid-column: {-from_right - 1}'
            column_class = f'heatmap-col-{from_right}'
            column_start = start + column * rows * cell_duration
            if label := column_label(column_start):
                ui.label(label).classes(column_class).style(f'{position}; grid-row: 1')
            for row in range(rows):
                begin = column_start + row * cell_duration
                end = begin + cell_duration
                result = sample(begin, end)
                if result is None:
                    continue
                value, description = result
                color = next((color for bound, color, _ in colors if value > bound), colors[-1][1])
                title = f"{begin:beginning %Y-%m-%d %H:%M} UTC: {description}"
                square = (
                    ui.element('button')
                    .classes(
                        f'{column_class} rounded-sm cursor-pointer focus-visible:outline '
                        'focus-visible:outline-2 focus-visible:outline-offset-2'
                    )
                    .props('type=button')
                    .style(
                        f'{position}; grid-row: {row + 2}; '
                        f'background-color: {color}; padding: 0; border: 0'
                    )
                )
                square.props.update({'title': title, 'aria-label': title})
                squares.append((square, begin))
    if show_legend:
        with ui.row().classes('items-center').style('column-gap: 0.6rem; row-gap: 0.2rem'):
            for _, color, label in colors:
                with ui.row().classes('items-center no-wrap').style(f'gap: {gap}rem'):
                    ui.element('div').classes('rounded-sm').style(
                        f'width: {cell_size * 0.75}rem; height: {cell_size * 0.75}rem; '
                        f'background-color: {color}'
                    )
                    ui.label(label)
    readout = details.render_label()
    select = functools.partial(details.select, readout)  # each day layout has its own readout
    for square, begin in squares:
        square.props.update(
            {
                'aria-controls': readout.html_id,
                'aria-pressed': 'false',
                'data-heatmap-cell': readout.html_id,
            }
        )
        # handle clicks as well as focus: touch browsers need not focus tapped buttons
        square.on('click', select, args=[])
        square.on('focus', select, args=[])
        if on_select:
            square.on('click', lambda _, time=begin: on_select(time), args=[])


def show_day(dialog, title: str, start: DateTime, sample, colors) -> None:
    def render(columns: int) -> None:
        hours_per_column = 1 if columns == 24 else 2
        minutes = 10 * hours_per_column
        step = TimeDelta(minutes=minutes)
        render_grid(
            start,
            columns,
            step,
            [f':{row * minutes % 60:02d}' for row in range(6)],
            lambda time: f'{time:%H}' if time.hour % (2 * hours_per_column) == 0 else '',
            sample,
            colors,
            details=details,
        )

    dialog.clear()
    dialog.props['aria-label'] = f"{title} for {start:%A, %d %B %Y} (UTC)"
    with dialog, ui.card().classes('w-full max-w-xl').style(container_style) as card:
        details = CellDetails(card)
        ui.label(f"{start:%Y-%m-%d} · UTC").classes('text-subtitle2')
        if (result := sample(start, start + TimeDelta(days=1))) is not None:
            ui.label(result[1]).classes('w-full whitespace-normal break-words text-caption')
        with ui.element('div').classes('heatmap-container w-full min-w-0'):
            for columns, layout in [(24, 'heatmap-hours'), (12, 'heatmap-pairs')]:
                with ui.element('div').classes(layout):
                    render(columns)
        ui.button("Close", on_click=dialog.close).props('flat').classes('self-end')
    dialog.open()


def render_calendar(title: str, sample, colors, now: DateTime) -> None:
    """Show a responsive calendar and day dialog for any interval-sampling metric."""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    start = today - TimeDelta(days=(today.weekday() + 1) % 7, weeks=max_weeks - 1)
    with ui.column().classes('heatmap-container w-full min-w-0').style(
        container_style
    ) as container:
        card = next(
            (node for node in container.ancestors() if isinstance(node, ui.card)), container
        )
        details = CellDetails(card)
        dialog = ui.dialog()
        ui.label(title).classes('heatmap-heading')
        with ui.column().classes('w-full min-w-0 gap-0'):
            render_grid(
                start,
                max_weeks,
                TimeDelta(days=1),
                ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"),
                # a month's first Sunday starts the column containing its 7th day
                lambda time: time.strftime('%b') if time.day <= 7 else '',
                sample,
                colors,
                on_select=lambda day: show_day(dialog, title, day, sample, colors),
                show_legend=True,
                details=details,
            )


def render_uptime(base_id: int) -> None:
    now = DateTime.now(TimeZone.utc)
    history = db.UptimeHistory(base_id, now)

    def sample(start: DateTime, end: DateTime) -> tuple[float, str] | None:
        if (result := history.sample(start, end)) is None:
            return None
        value, points = result
        return value, f"{value / 10:g}% uptime"

    render_calendar("Uptime", sample, uptime_colors, now=now)
